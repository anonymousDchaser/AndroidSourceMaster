# SurfaceFlinger 版本演进与 Android 14/15/16 差异（功能 10）

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> **基线说明**：本库所有行号与代码事实以 Android 13（TP1A，MTK 定制分支）实测为准。本文的 Android 14/15/16 内容来自公开 AOSP 文档、AOSP 源码路径与版本发布说明，**不是本基线实测**；新版只给源码路径与 tag，不编造行号，落地前必须在对应版本源码上复核。
>
> 一句话摘要：SurfaceFlinger 在 Android 14/15/16 的主线不是「推翻重写」，而是围绕四条线演进——**省内存（HWC 3.2 bufferSlotsToClear）、省功耗/无级刷新（ARR）、HDR 正确性（tone mapping 与 readback）、前台事务重构（FrontEnd/LayerLifecycleManager）**；普通 App 的出图拓扑仍然是 `Choreographer → RenderThread → BLAST → SF → HWC`，变化集中在 SF 内部与 HAL 契约。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本文不是重复讲一帧怎么合成，而是回答三个问题：

1. 从 Android 13 到 14/15/16，SurfaceFlinger 哪些机制变了？
2. 这些变化解决了什么问题、付出了什么代价？
3. 做系统定制与疑难排障时，应该去新版源码的哪个目录、哪个类继续读？

Android 13 基线的 SF 主链是：

```text
App Choreographer → HWUI/RenderThread → BLAST → BufferQueue
    → SF commit → composite → present
    → HWC validate/present → 面板
```

Android 14/15/16 没有改变这条主链的**进程拓扑**，但改变了 SF 内部的事务模型、刷新率模型、HDR 处理与 HAL 能力契约。

### 1.2 为什么（Why）——四条演进主线

1. **内存**：HWC 与 SF 之间的 per-layer buffer cache 在生产者断开后不释放，长视频/高分辨率场景会堆积 stale buffer。Android 14 用 HWC 3.2 的 `bufferSlotsToClear` 强制清槽。
2. **功耗与流畅**：固定刷新率 + 模式切换的代价高。Android 15 引入 ARR（Adaptive Refresh Rate），让 VSync 周期与刷新率解耦，用离散 VSync 步进代替整模式切换；Android 16 补公开 API。
3. **HDR 正确性**：Ultra HDR 图片进入 UI framebuffer 后，截图/回读必须做本地 tone mapping；Android 15 QPR1 在 SF 内做分块亮度估计 + Reinhard；Android 16 继续走向真正的 HDR 截图与 DPU readback。
4. **事务模型**：传统 `Layer` 对象把「客户端事务」和「服务端状态」揉在一起，难以做批量、快照与一致性校验。FrontEnd 用 `LayerLifecycleManager` / `RequestedLayerState` / `LayerSnapshotBuilder` 把事务收集、状态合并、快照生成拆开；这套类在 Android 14 已出现，Android 15/16 逐步成为主路径。

### 1.3 怎么做（How）

一句话：**先按「HAL 契约 / 事务模型 / 刷新率 / HDR / 内存」五条线判断你的问题属于哪一类，再去对应版本的 AOSP 路径读类；不要拿 Android 13 的行号硬套 14/15/16。**

| 线 | Android 13 基线 | Android 14 | Android 15 | Android 16 |
|---|---|---|---|---|
| HAL 契约 | HWC AIDL composer3 已引入；HIDL 2.1-2.4 兼容 | HWC 3.2 `bufferSlotsToClear` 对 14+ 新设备强制 | ARR 相关 HWC 字段（`vrrConfig` 等） | 继续演进，公开 ARR API |
| 事务模型 | 传统 `Layer` + `setTransactionState` 为主 | FrontEnd 类已存在，逐步使用 | FrontEnd 路径更常态化 | 继续扩展事务过滤/帧目标 |
| 刷新率 | `RefreshRateSelector` + 模式切换 | 逐步引入 per-display frame target | ARR：离散 VSync 步进 | `Surface.setFrameRate` 等公开 API |
| HDR | HDR 视频；截图 tone map 不完美 | Ultra HDR 截图挑战 | 15-QPR1 SF 本地 tone mapping | 真 HDR 截图 / DPU readback |
| 内存/页大小 | 4KB 页为主 | HWC buffer cache 清理 | 16KB 页支持 | 16KB 页进一步强制/普及 |

---

## 2. 核心变化剖析

### 2.1 知识点一：HWC 3.2 的 `bufferSlotsToClear` 解决「缓存不释放」

**变化是什么**：Android 14 起，HWC 与 SF 之间的 per-layer buffer cache 增加 `LayerCommand::bufferSlotsToClear`。当 `GraphicBufferProducer` 与 SF 的 `GraphicBufferConsumer` 断开（例如 MediaCodec 从 SurfaceView 断开）时，SF 可以通知 HWC 清掉该层指定槽位的缓存，而不是等 HWC 自己回收。

**为什么需要**：这个 cache 原本是为了减少 fd/IPC 开销；但生产者断开后，缓存里的 GraphicBuffer 仍然占着内存。高分辨率视频、频繁开关 SurfaceView 的场景会累积 stale buffer，严重时触发 OOM。

**新版怎么落地**：

- 对 **Android 14 起首发**的设备，HWC 必须实现 composer3 3.2，并正确处理 `bufferSlotsToClear`；这是 AOSP 的强制要求。
- 对 **升级**设备，可用兼容属性 `surface_flinger.clear_slots_with_set_layer_buffer=true`，用 1x1 placeholder buffer 替换缓存槽位；代价是 HAL 必须能处理同一 present 周期内对同一层的多次 `setLayerBuffer`。
- 相关路径（新版）：
  - `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/LayerCommand.aidl`
  - `frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.cpp`
  - `frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp`

**优点**：显存/ION 占用显著下降，尤其是「高分辨率视频 + 频繁进出」场景。
**代价**：HAL 必须改；兼容属性可能让部分 HWC 实现崩溃，需要台架验证。
**对定制/排障的影响**：看到「视频退出后内存不降」「SurfaceView 反复创建后 OOM」，先查 HWC 版本与 `bufferSlotsToClear` 是否生效；不要只盯 App 侧 Bitmap。

### 2.2 知识点二：FrontEnd 不是 Android 15 才有的新架构

**变化是什么**：Android 14 的 `frameworks/native/services/surfaceflinger/FrontEnd/` 已经存在 `LayerLifecycleManager`、`RequestedLayerState`、`LayerHierarchyBuilder`、`LayerSnapshotBuilder`、`TransactionHandler` 等类。Android 15/16 的变化是：这套 FrontEnd 路径更常态化、字段/change flag 更完整、与 legacy `Layer` 并存的比例逐步变化。

**它解决什么**：

- 传统 `Layer` 同时承担「客户端事务入口」「服务端状态」「合成快照」三种职责，事务一多就容易出现状态不一致、锁竞争与调试困难。
- FrontEnd 把流程拆成：
  1. `TransactionHandler` 收集事务；
  2. `LayerLifecycleManager::addLayers()` 先注册新层；
  3. `flushTransactions` 做 readiness / timeline / buffer 过滤；
  4. `applyTransactions` 合并到 `RequestedLayerState`；
  5. `LayerHierarchyBuilder` 更新层级；
  6. `LayerSnapshotBuilder` 生成每帧快照；
  7. `CompositionEngine` 用快照合成。

**优点**：事务批量处理、快照一致、层级/可见性可以统一计算；为多显示、多刷新率、事务屏障打基础。
**代价**：legacy `Layer` 仍然存在（buffer latch、release callback、FrameTimeline 还在 legacy 路径），读代码时会出现「两套对象」；版本差异大，不能拿一篇网文套所有版本。

**新版路径**：

- `frameworks/native/services/surfaceflinger/FrontEnd/LayerLifecycleManager.h`
- `frameworks/native/services/surfaceflinger/FrontEnd/RequestedLayerState.h`
- `frameworks/native/services/surfaceflinger/FrontEnd/LayerSnapshotBuilder.h`
- `frameworks/native/services/surfaceflinger/FrontEnd/TransactionHandler.h`

**典型排障案例**：Android 15 曾出现「父层 alpha=0 导致子层一起透明」的壁纸黑屏问题，根因就在 `RequestedLayerState::merge` 与快照的 alpha 继承计算。遇到「层级属性看起来对、合成结果不对」，要同时看 RequestedLayerState 的合并结果与 LayerSnapshot 的最终快照，而不是只看 `dumpsys SurfaceFlinger` 的 legacy 字段。

### 2.3 知识点三：ARR 把「刷新率」从模式切换变成 VSync 步进

**Android 13 基线**：SF 用 `RefreshRateSelector` 在离散 display mode 之间选择；切模式要走 `setActiveConfig`/`setActiveConfigWithConstraints`，伴随黑屏/闪烁/延迟。

**Android 15 的 ARR（Adaptive Refresh Rate）**：

- 在**同一个 display mode** 内，通过离散 VSync 步进改变实际呈现节奏，不再每次切 mode。
- HWC composer3 新增/使用：
  - `DisplayConfiguration.vrrConfig`
  - `VrrConfig.minFrameIntervalNs`
  - `NotifyExpectedPresentConfig`
  - `IComposerClient.notifyExpectedPresent`
  - `DisplayCommand.frameIntervalNs`
- SF 侧用 per-display `VsyncSchedule`、`FrameTargeter`、`RefreshRateSelector` 把 App 的 frame rate vote 汇总成目标节奏。

**Android 16 的公开 API**：

- `Display.hasArrSupport()`、`Display.getSuggestedFrameRate()`
- `Surface.setFrameRate()`、`Surface.FrameRateParams`
- `SurfaceControl.Transaction.setFrameRate()`
- `FRAME_RATE_COMPATIBILITY_AT_LEAST`

**优点**：无级/细粒度刷新、降低功耗、减少模式切换 jank；视频 24/25/30fps 可以更贴近内容节奏。
**代价**：HAL 必须支持 VRR/ARR；多显示时 pacesetter/follower 的时序更复杂；App 的 frame rate 只是 vote，不是命令。
**排障影响**：看到「帧率来回跳」「外接屏节奏跟主屏不一致」「视频 24fps 抖动」，先确认 ARR 是否开启、pacesetter 是哪块屏、`dumpsys SurfaceFlinger` 里的 frame rate vote 与 active mode；不要只看 App 的 `setFrameRate`。

### 2.4 知识点四：HDR 截图与 tone mapping 从「亮 UI」走到「分块本地映射」

**Android 14**：Ultra HDR 图片进入 UI framebuffer，截图不能简单裁 HDR 高光；AOSP 的做法是提亮 App UI、裁掉 HDR 高光，属于折中。

**Android 15 QPR1**：SF 增加本地 tone mapping：

1. 把输入切成小块；
2. 每块估算最大亮度（丢弃低亮度值）；
3. 对亮度图做模糊/重采样插值；
4. 用参数化 Reinhard tone mapper 映射到 SDR。

**Android 16**：继续走向真正的 HDR 截图；社区资料提到 Android 16 Beta 2 在 SF 内支持带 gain map 的 HDR PNG 截图（属公开报道，需以正式版源码复核）；Android 16 QPR2 还引入 **productionized DPU readback**，通过 `IComposerClient::getReadbackBufferAttributes` 与 `debug.sf.productionize_readback_screenshot` 做全屏回读，服务关机动画、安全 AI、自动化测试等场景。

**优点**：截图/回读更接近屏幕观感，UI 颜色不被 HDR 高光带偏。
**代价**：tone mapping 有 GPU/CPU 开销；不同 HDR 格式/亮度元数据要分别处理；readback 依赖 DPU 能力。
**排障影响**：截图偏暗/偏亮、HDR 视频区域颜色不对，先区分「屏幕显示正确但截图错」还是「屏幕本身错」；前者查 SF tone mapping/readback，后者查 HWC/HDR metadata。

### 2.5 知识点五：per-display frame target 与 FrameTimeline 的演进

Android 13 的 FrameTimeline 已经能区分 App SurfaceFrame 与 SF DisplayFrame，并给出 jank type。Android 14/15/16 的方向是：

- 每个 display 有自己的 `VsyncSchedule`、`FrameTargeter`、present fence；
- 一个 pacesetter display 决定主节奏，follower display 受约束；
- `FrameTarget` 把「预期 present 时间、pending present fence、背压」纳入调度；
- 多显示/外接屏/虚拟屏场景下，不能假设「主屏的 VSync 就是所有屏的 VSync」。

**排障影响**：多屏掉帧先确认 pacesetter 与各屏 active mode；`dumpsys SurfaceFlinger` 里看 display 级别的 frame target/present fence，而不是只看全局帧率。

### 2.6 知识点六：16KB 页大小对 SF/Buffer/ HWC 的影响

Android 15 开始支持 16KB 页大小，Android 16 进一步普及/强制。对 SF 的影响主要在：

- GraphicBuffer / gralloc 的映射与对齐必须按页大小对齐；
- HWC 的 buffer handle、stride、尺寸计算不能假设 4KB；
- native 库/ELF 的 `PT_LOAD` 对齐要满足 16KB；
- `mmap` 长度、ION/dma-buf 分配、RenderEngine 的临时 buffer 都要复核。

**路径**：`bionic`、`system/core/init`、`frameworks/native/libs/ui`、`frameworks/native/libs/gui`、`hardware/interfaces/graphics/`，以及 `build/soong` 的 page size 配置。
**排障影响**：16KB 设备上出现「花屏/越界/映射失败」，先查 HAL 与 native 库的页对齐，不要只查 SF 合成逻辑。

### 2.7 知识点七：BLAST/Transaction 主链没有变，但 API 在扩展

Android 13 到 16，普通 View/Compose 窗口的出图链路仍然是 `ViewRootImpl → BLASTBufferQueue → SurfaceFlinger`。变化主要在 API 与调度参数：

- Android 14/API 34 增加 `Surface.clearFrameRate()` 等 frame rate 相关能力；
- Android 16/API 36 增加 `Surface.setFrameRate()`、`Surface.FrameRateParams`、`SurfaceControl.Transaction.setFrameRate()`，并支持 `FRAME_RATE_COMPATIBILITY_AT_LEAST`；
- `SurfaceControl.Transaction` 继续承载 layer 属性、位置、裁剪、alpha、frame rate 等事务；BLAST 仍然是 App 与 SF 之间的主通道。

**为什么重要**：很多「Android 16 显示架构大变」的说法是夸大。对普通 App 来说，BLAST 与 Transaction 的拓扑没变；真正变的是 SF 内部如何合并事务、如何为每个 display 选节奏、如何把 HDR/readback 做正确。

**排障影响**：遇到「设置 frame rate 不生效」，先看 App 是否用了正确的 API（14 的 clear 与 16 的 set 不是一回事），再看 SF 的 `RefreshRateSelector` 是否采纳了这次 vote；不要一上来怀疑 BLAST 坏了。

---

## 3. 执行流程（版本迁移时间线）

```mermaid
graph LR
    A13["Android 13: HWC AIDL composer3 与 FrameTimeline"]
    A14["Android 14: HWC 3.2 bufferSlotsToClear 与 Ultra HDR 截图"]
    A15["Android 15: ARR 与 FrontEnd 常态化 与 15 QPR1 tone mapping"]
    A16["Android 16: 公开 ARR API 与 DPU readback 与 16KB"]
    A13 --> A14 --> A15 --> A16
```

**评述**：这条时间线不是「每年换一套」，而是同一条显示管线的四个优化方向逐步落地。做定制时先确认目标版本支持到哪一步，再决定改 SF、改 HWC 还是改 App。

### 3.1 版本能力对照表

| 能力 | 13 | 14 | 15 | 16 |
|---|---|---|---|---|
| HWC AIDL composer3 | ✅ 引入 | ✅ | ✅ | ✅ |
| HWC 3.2 `bufferSlotsToClear` | ❌ | ✅ 新设备强制 | ✅ | ✅ |
| FrontEnd 类 | ❌/早期 | ✅ 已存在 | ✅ 更常态 | ✅ 继续扩展 |
| ARR（无级刷新） | ❌ | ❌ | ✅ HWC API | ✅ 公开 API |
| SF 本地 tone mapping | ❌ | ❌ | ✅ 15-QPR1 | ✅ |
| 真 HDR 截图 | ❌ | ❌ | 部分 | ✅ 方向 |
| DPU readback | ❌ | ❌ | ❌ | ✅ 16-QPR2 |
| 16KB 页支持 | ❌ | ❌ | ✅ 支持 | ✅ 普及/强制 |

> 表中「✅」表示公开资料中明确出现；具体产品是否启用还取决于 HAL、产品配置与 QPR 版本。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 14 的 HWC 3.2 为什么要加 `bufferSlotsToClear`？
**常考厂商**：小米 / OPPO / 车厂
**考点**：graphics memory 与 HWC/SF buffer cache
**答案**：
- HWC 与 SF 之间有 per-layer buffer cache，用来减少 fd/IPC 开销；生产者断开后缓存不释放会占内存。
- Android 14 起新设备要求 HWC 3.2，SF 通过 `LayerCommand::bufferSlotsToClear` 清槽；升级设备可用 `surface_flinger.clear_slots_with_set_layer_buffer` 兼容。
- 路径：`hardware/interfaces/graphics/composer/aidl/.../LayerCommand.aidl`、`frameworks/native/services/surfaceflinger/DisplayHardware/`。
- **加分项**：清槽不是「越频繁越好」，要结合当前 active slot 与 present 周期，否则会误清正在用的 buffer。

### Q2. FrontEnd / LayerLifecycleManager 是 Android 15 才引入的吗？
**常考厂商**：华为 / 荣耀 / 字节
**考点**：版本归属与源码事实
**答案**：
- 不是。`LayerLifecycleManager`、`RequestedLayerState`、`LayerSnapshotBuilder` 在 Android 14 的 `frameworks/native/services/surfaceflinger/FrontEnd/` 已存在。
- Android 15/16 是「更常态化、字段/过滤更完整、与 legacy Layer 并存」，不是首次引入。
- 读新版源码先看 `FrontEnd/README` 或 `LayerLifecycleManager.h` 的注释，再看 `SurfaceFlinger.cpp` 的调用点。
- **加分项**：不要相信把 FrontEnd 说成 Android 15 首创的网文；以 `android-14.0.0_r1` tag 为准。

### Q3. ARR 和传统刷新率切换有什么区别？
**常考厂商**：OPPO / vivo / 车厂
**考点**：ARR/VRR 与 display mode
**答案**：
- 传统做法是在离散 display mode 之间 `setActiveConfig`，切模式有黑屏/闪烁/延迟。
- ARR 在同一个 mode 内用离散 VSync 步进改变呈现节奏，HWC 侧用 `vrrConfig`、`minFrameIntervalNs`、`notifyExpectedPresent`、`frameIntervalNs`。
- Android 16 补 `Surface.setFrameRate`、`Display.hasArrSupport`、`getSuggestedFrameRate` 等公开 API。
- **加分项**：App 的 frame rate 是 vote，不是命令；SF 还要看 display policy、thermal、power、focus。

### Q4. 为什么 Android 15 的 HDR 截图要本地 tone mapping？
**常考厂商**：小米 / 荣耀
**考点**：Ultra HDR 与截图
**答案**：
- Android 14 的 Ultra HDR 图片直接渲染在 UI framebuffer，截图时不能只裁 HDR 高光，否则 UI 与 HDR 区域亮度关系错。
- Android 15 QPR1 在 SF 内做分块最大亮度估计 + 模糊插值 + Reinhard tone mapping，把 HDR 压到 SDR 同时保住 UI 颜色。
- 路径：`frameworks/native/services/surfaceflinger` 的 tone mapping/RenderEngine 相关实现；`libtonemap` 为共享库。
- **加分项**：屏幕显示正确、截图错，先查 SF tone mapping；屏幕本身错，查 HWC/HDR metadata。

### Q5. Android 16 的 DPU readback 解决什么问题？
**常考厂商**：车厂 / 大疆 / 字节
**考点**：readback 与截图/测试
**答案**：
- 传统截图走 GPU/SF 回读，HDR/ secure/高性能场景受限；DPU readback 通过 HWC 的 `getReadbackBufferAttributes` 从显示控制器回读。
- Android 16 QPR2 引入 productionized DPU readback，用 `debug.sf.productionize_readback_screenshot` 开启，服务关机动画、安全 AI、自动化测试。
- **加分项**：readback 依赖 DPU 能力与 secure 配置，不是所有产品都支持。

### Q6. 多屏场景下为什么「主屏 VSync」不能代表所有屏？
**常考厂商**：车厂 / 华为
**考点**：per-display scheduler
**答案**：
- 现代 SF 每个 display 有自己的 `VsyncSchedule`/`FrameTargeter`；一个 pacesetter display 决定主节奏，follower 受约束。
- 外接屏/虚拟屏的 active mode 与 present fence 可能不同，不能拿主屏周期套所有屏。
- 排障看 `dumpsys SurfaceFlinger` 的 display 级信息与 present fence。
- **加分项**：pacesetter 可以切换（如外接屏插入），`EventThread` 使用的 schedule 也会随之变化。

### Q7. 16KB 页大小为什么会打出花屏/映射失败？
**常考厂商**：车厂 / 芯片厂
**考点**：页对齐与 gralloc/HWC
**答案**：
- GraphicBuffer/gralloc 的 mmap、stride、尺寸、ION/dma-buf 分配都可能假设 4KB；16KB 设备上必须按页对齐。
- native 库 ELF 的 `PT_LOAD` 对齐也要满足 16KB，否则加载/映射失败。
- 路径：`bionic`、`frameworks/native/libs/ui`、`libs/gui`、`hardware/interfaces/graphics/`。
- **加分项**：先查 HAL 与 native 库，不要一上来改 SF 合成。

### Q8. 为什么 Android 14 的 `Surface.clearFrameRate` 和 Android 16 的 `Surface.setFrameRate` 不是一回事？
**常考厂商**：字节 / 快手
**考点**：frame rate API 演进
**答案**：
- Android 14 的 `Surface.clearFrameRate()` 是清理/重置已有 frame rate 选择；Android 16 的 `Surface.setFrameRate()` 与 `Surface.FrameRateParams` 才是更完整的设置 API。
- Android 16 还加 `Display.hasArrSupport`、`getSuggestedFrameRate`、`SurfaceControl.Transaction.setFrameRate`。
- **加分项**：设置 frame rate 不等于一定生效，最终由 SF 的 RefreshRateSelector 与 display policy 决定。

### Q9. 为什么「dumpsys SurfaceFlinger 看到层都在」但屏幕还是黑？
**常考厂商**：小米 / 车厂
**考点**：排障分层
**答案**：
- `dumpsys` 的 layer 列表只说明 SF 有对象，不说明 buffer latch、合成类型、present fence 都正常。
- 按「App 是否出帧 → BufferQueue 是否有 queued buffer → SF 是否 latch → HWC validate/present 是否成功 → 面板是否亮」逐层查。
- 新版还要看 FrontEnd snapshot、per-display frame target、HDR/secure 状态。
- **加分项**：黑屏问题先固定证据（timestamps、fence、present 返回值），不要直接改合成策略。

### Q10. 做 SF 定制时，怎么避免「照着 Android 13 的文章改 15/16」踩坑？
**常考厂商**：车厂 / Tier1
**考点**：版本迁移方法
**答案**：
- 先确认目标 tag（`android-14.0.0_r*` / `15` / `16`），用 `git log`/`git diff` 对比类路径与接口。
- 重点看 `FrontEnd/`、`Scheduler/`、`DisplayHardware/`、`hardware/interfaces/graphics/composer/aidl/` 是否改名/搬家。
- 新版只信 AOSP 源码与官方文档，不信用 AI 生成的「Gralloc 4.0/HWC 3.0 接管 Z-order」等假消息。
- **加分项**：所有定制加属性开关与回退；先用 `dumpsys`/perfetto 证明问题在哪一层，再改代码。

---

## 5. 新手阅读指引

#### 第 1 步：先确认版本与主链有没有变
- **读什么**：`frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`Scheduler/`、`DisplayHardware/` 的目录结构；对比 13/14/15/16 tag。
- **为什么读**：先判断是「主链变了」还是「内部实现变了」，避免一上来就钻细节。
- **答案要点**：App → BLAST → SF → HWC 的进程拓扑基本不变；变的是 SF 内部事务模型、刷新率与 HAL 契约。
- **自测问题**：Android 14 的 HWC 3.2 新增了哪个字段？FrontEnd 最早出现在哪个版本？

#### 第 2 步：读 FrontEnd 的五个类
- **读什么**：`FrontEnd/LayerLifecycleManager.h`、`RequestedLayerState.h`、`LayerSnapshotBuilder.h`、`TransactionHandler.h`，以及 `SurfaceFlinger.cpp` 的调用点。
- **为什么读**：这是 14/15/16 事务模型的核心；不懂它，就看不懂「为什么层属性对了但合成不对」。
- **答案要点**：事务收集 → 生命周期注册 → 合并 → 层级 → 快照 → 合成；legacy Layer 仍负责 buffer latch。
- **自测问题**：`RequestedLayerState::merge` 合并的是什么？快照在什么时候生成？

#### 第 3 步：读 ARR 与 Scheduler
- **读什么**：`Scheduler/RefreshRateSelector.cpp`、`Scheduler/FrameTargeter.cpp`、`Scheduler/VsyncSchedule.cpp`；HWC 侧 `DisplayConfiguration.vrrConfig`、`VrrConfig`。
- **为什么读**：ARR 是 Android 15 最重要的显示变化，涉及功耗、流畅与多屏。
- **答案要点**：VSync 周期与刷新率解耦；App frame rate 是 vote；pacesetter 决定主节奏。
- **自测问题**：ARR 与 MRR 的区别？为什么外接屏会影响主屏节奏？

#### 第 4 步：读 HDR/内存/页大小
- **读什么**：`frameworks/native/services/surfaceflinger` 的 tone mapping/RenderEngine；`LayerCommand.aidl` 的 `bufferSlotsToClear`；16KB 页文档与 gralloc/HWC 路径。
- **为什么读**：这三类问题最容易被误判成「SF 合成 bug」。
- **答案要点**：HDR 截图先分屏幕/截图；内存先查 HWC buffer cache；16KB 先查 HAL/native 对齐。
- **自测问题**：Ultra HDR 截图为什么要分块估亮度？`bufferSlotsToClear` 清的是哪里的缓存？

#### 动手验证
```bash
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --latency <layer>
adb shell dumpsys SurfaceFlinger --timestats -dump
adb shell getprop | grep -E "surface_flinger|debug.sf"
adb shell lshal | grep composer
```

---

## 6. 边界说明

**深入分析**：
- HWC AIDL composer3/3.2 的 `bufferSlotsToClear`、FrontEnd 事务模型、ARR 的 HWC/SF 接口、HDR tone mapping/readback、16KB 页对 graphics 的影响。

**简要说明**：
- HWC 厂商实现、DPU 固件、面板时序、Secure/DRM 的具体实现只讲接口与排障入口，不猜测内部。
- Android 16 QPR2 的 DPU readback 与 16 Beta 的 HDR 截图属公开资料，具体行为以正式版源码为准。

**明确不做**：
- 不给 Android 14/15/16 编造行号；新版只给路径与 tag。
- 不把 FrontEnd 说成 Android 15 首创；不引用「Gralloc 4.0/HWC 3.0 接管 Z-order」等未经证实的说法。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["SurfaceFlinger 版本演进"]
    SELF --> HWC["HWC Composer HAL"]
    SELF --> WMS["WMS 窗口与 Layer"]
    SELF --> APP["App Choreographer 与 BLAST"]
    SELF --> FT["FrameTimeline 与性能"]
    SELF --> GR["Gralloc 与 BufferQueue"]
    SELF --> HDR["HDR 与 tone mapping"]
```

| 关联模块 | 交互点 | 关键类/文件 | 版本变化关注点 |
|---|---|---|---|
| HWC Composer HAL | validate/present、buffer cache、ARR | `hardware/interfaces/graphics/composer/aidl/...` | 3.2 `bufferSlotsToClear`、`vrrConfig` |
| WMS | Layer 创建/属性、窗口层级 | `frameworks/base/services/core/java/com/android/server/wm/` | FrontEnd 快照与 WMS 事务一致性 |
| App/Choreographer | VSync、BLAST、frame rate | `frameworks/base/core/java/android/view/` | `Surface.setFrameRate`（16） |
| FrameTimeline | 帧分段、jank 判定 | `frameworks/native/services/surfaceflinger/FrameTimeline/` | per-display frame target |
| Gralloc/BufferQueue | buffer 分配、fence | `frameworks/native/libs/gui/`、`hardware/interfaces/graphics/` | 16KB 页对齐、buffer cache |
| HDR | tone mapping、readback | `frameworks/native/services/surfaceflinger`、`libtonemap` | 14 Ultra HDR、15 QPR1、16 readback |

**逐模块业务说明**：
- **HWC**：从「accept/reject 合成」扩展到「buffer cache 清理、ARR 节奏、readback」；SF 的很多新能力依赖 HAL 先实现。
- **WMS**：继续负责 Layer 的创建与属性，但 FrontEnd 让事务与快照分离，WMS 侧的事务顺序问题更容易暴露。
- **App**：出图拓扑不变；Android 16 的 `Surface.setFrameRate` 让 App 能表达节奏，但仍受 SF 策略约束。
- **FrameTimeline**：从「全局帧」走向「per-display frame target」，多屏排障必须按 display 看。
- **Gralloc/BufferQueue**：16KB 页与 buffer cache 让「内存/对齐」成为 SF 排障的独立维度。
- **HDR**：从「显示正确」走向「截图/回读也正确」，tone mapping 与 readback 成为 SF 的内部职责。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 FrontEnd 当成 Android 15 新架构**：`LayerLifecycleManager`/`RequestedLayerState` 在 Android 14 已存在；15/16 是常态化与扩展。
2. **把 ARR 当成「App 设多少就刷多少」**：frame rate 是 vote，SF 还要看 display policy、thermal、power、focus。
3. **把 HWC 3.2 当成「所有设备都必须」**：只对 Android 14 起首发的设备强制；升级设备可走兼容属性。
4. **把 HDR 截图问题和屏幕显示问题混在一起**：先分「屏幕对不对」与「截图对不对」。
5. **拿 Android 13 的行号套 15/16**：类可能搬家、字段可能改；新版只信 tag 与源码。

### 8.2 调试入口

```bash
# SF 全局与 layer
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --latency <layer>
adb shell dumpsys SurfaceFlinger --timestats -dump

# HWC/Composer
adb shell lshal | grep composer
adb shell dumpsys SurfaceFlinger | grep -i hwc

# 属性
adb shell getprop | grep -E "surface_flinger|debug.sf|ro.surface_flinger"

# 16KB
adb shell getconf PAGE_SIZE
```

### 8.3 版本差异速记

- **14**：HWC 3.2 清 buffer cache；Ultra HDR 截图折中；FrontEnd 类已存在。
- **15**：ARR（HWC VRR 字段）；FrontEnd 更常态；15-QPR1 本地 tone mapping；16KB 支持。
- **16**：公开 ARR API（`Surface.setFrameRate` 等）；DPU readback（QPR2）；真 HDR 截图方向；16KB 普及。

### 8.4 面试陷阱

- **陷阱**：「Android 15 才引入 FrontEnd」——错，14 已有。
- **陷阱**：「ARR 就是可变刷新率 VRR」——相关但不等价；ARR 强调同一 mode 内离散 VSync 步进。
- **陷阱**：「HWC 3.2 只是版本号」——它带来 `bufferSlotsToClear` 的内存语义。
- **高分思路**：先讲「主链没变」，再讲「四条演进线」，每条给一个路径/接口与一个排障场景。

### 8.5 与其他专题的衔接

- 一帧主链：`sf/02_display_pipeline`。
- VSync/FrameTimeline：`sf/03_vsync_sync`、`sf/06_performance`。
- BufferQueue/Gralloc：`sf/04_buffer_queue`。
- 合成与 HWC：`sf/05_composition`、`hwc/02_composer_hal`。
- 定制：`sf/07_customization`、`sf/08_practice`。
- 排障：`sf/09_troubleshooting`。

---

## 参考来源

- AOSP：AIDL for HWC，`https://source.android.com/docs/core/graphics/aidl-hwc`
- AOSP：Reduce graphics memory consumption，`https://source.android.com/docs/core/graphics/reduce-consumption`
- AOSP：Adaptive Refresh Rate，`https://source.android.com/docs/core/graphics/arr`
- AOSP：HDR in Android screenshots，`https://source.android.com/docs/core/graphics/hdr-screenshots`
- AOSP：Productionized DPU readback，`https://source.android.com/docs/core/graphics/productionized-dpu-readback`
- AOSP：16 KB page size，`https://source.android.com/docs/core/architecture/16kb-page-size/16kb`
- AOSP 源码：`frameworks/native/services/surfaceflinger/FrontEnd/LayerLifecycleManager.h`（`android.googlesource.com`）
- 二手参考（仅用于版本线索，需以 AOSP tag 复核）：Gracker `android-internals-wiki` 的 SurfaceFlinger FrontEnd/Scheduler 章节；Android Authority 关于 Android 16 HDR 截图的报道。

> 再次强调：本文 Android 14/15/16 内容为公开资料整理，不是本基线实测；落地前请用目标 tag 的源码与官方文档复核。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
