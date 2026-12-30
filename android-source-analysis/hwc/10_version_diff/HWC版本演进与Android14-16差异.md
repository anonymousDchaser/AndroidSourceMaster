# HWC 版本演进与 Android 14/15/16 差异（功能 10）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：**Android 13 / TP1A（MTK 定制分支）**。本文前半部分对 Android 13 的描述来自本基线源码实测；Android 14/15/16 部分基于公开 AOSP 文档、`source.android.com`、`android.googlesource.com` 与设备侧公开证据整理，**不是本基线实测**。
> 重要边界：新版只给**文件路径 + 版本 tag**，**不编造行号**；具体行号/方法签名请用 `android-14.0.0_r*`、`android-15.0.0_r*`、`android-16.0.0_r*` 的源码复核。
> 联系邮箱：`lzxDchaser@126.com`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

HWC（Hardware Composer）是 SurfaceFlinger 之下的**合成执行层**：SF 决定「谁和谁合」，HWC 决定「硬件能不能合、怎么呈现」。版本演进主要发生在四个面：

1. **HAL 接口**：HIDL composer 2.1–2.4 → AIDL `android.hardware.graphics.composer3`。
2. **命令模型**：FMQ 二进制命令流 → 强类型 `DisplayCommand[]` / `CommandResultPayload[]`。
3. **调度模型**：单帧循环 → 每显示 `FrameTargeter`、pacesetter/follower、ARR（自适应刷新率）。
4. **内存/能力**：buffer 缓存清理、HDR 亮度、显示装饰（圆角/挖孔）、boot display config。

### 1.2 为什么版本演进对定制/排障重要

同一个「黑屏/掉帧/回退 GPU」现象，在 Android 13、14、15、16 上的根因可能完全不同：

- Android 14 起，**launching device 必须实现 Composer HAL 3.2**，用 `LayerCommand.bufferSlotsToClear` 清理 buffer 缓存；不实现会浪费显存，甚至在高分辨率视频反复启停时 OOM。
- Android 15 起，**每显示帧目标（FrameTargeter）与 pacesetter/follower** 改变了「谁触发这一帧」；还引入 **ARR**（composer3 v3 的 `VrrConfig`、`notifyExpectedPresent`）。
- Android 16 起，ARR 的 App 侧公开 API（`Display.hasArrSupport` 等）落地，设备侧出现 **composer3 V4** 的 NDK 库；但 AOSP 公开文档对 V4 的差异披露有限，必须按 tag 核实。

### 1.3 怎么做（How）——阅读方法

一句话：**先确认设备跑的是哪条 HAL 轨道（AIDL composer3 / HIDL 2.x），再确认 composer3 的 API version（v2/v3/v4），最后按「调度 → 合成 → 呈现 → 电源」四条线看差异。**

```mermaid
graph TD
    Q["拿到问题设备"] --> V["确认 HWC HAL 轨道与版本"]
    V --> A["AIDL composer3"]
    V --> H["HIDL 2.x 兼容"]
    A --> V2["API version 2/3/4"]
    V2 --> S["调度: FrameTargeter 与 ARR"]
    V2 --> C["合成: validate 与 bufferSlotsToClear"]
    V2 --> P["呈现: present fence 与 expectedPresentTime"]
    V2 --> PW["电源: setPowerMode 与 onVsyncIdle"]
```

### 1.4 版本时间线

```mermaid
timeline
    title HWC 版本演进主线
    Android 13 : AIDL composer3 成为主轨 : HIDL 2.1-2.4 兼容
    Android 14 : launching device 要求 composer3 3.2 : bufferSlotsToClear 清缓存
    Android 15 : 每显示 FrameTargeter : ARR 需要 composer3 v3 : VrrConfig 与 notifyExpectedPresent
    Android 16 : composer3 V4 设备侧出现 : ARR 公开 API 落地 : 每显示帧目标延续
```

### 1.5 基线 vs 新版边界

| 项 | Android 13 本基线 | Android 14/15/16 |
|---|---|---|
| HAL 主轨 | AIDL composer3 + HIDL 兼容 | AIDL composer3 为主，HIDL 逐步退出 |
| 命令模型 | `DisplayCommand[]` | 同左，新增字段/命令 |
| 调度 | 单帧循环 + VSync 配置 | 每显示 FrameTargeter、pacesetter/follower、ARR |
| 内存 | 无强制 buffer 缓存清理 | 14 起 3.2 `bufferSlotsToClear` |
| 行号 | 本基线实测 | **不给行号，只给路径与 tag** |

---

## 2. 核心变化剖析

### 2.1 知识点一：Android 14 的 Composer 3.2 与 buffer 缓存清理

**变化是什么**：Android 14 起，**launching device 必须实现 Composer HAL API 3.2**；核心新增是 `LayerCommand.bufferSlotsToClear`。HAL 收到该字段后，要清掉对应 slot 的 buffer 缓存。

**为什么**：Composer HAL 与 SF 之间有一层 per-layer buffer 缓存，用于减少 fd 传递 IPC。Android 14 之前，`GraphicBufferProducer` 与 SF 的 `GraphicBufferConsumer` 断开（例如 MediaCodec 断开 SurfaceView）时，缓存不会主动清理；高分辨率视频反复启停会积累显存。3.2 让 SF 明确告诉 HAL「这些 slot 可以清」。

**优点/代价**：

- 优点：显著降低图形内存，尤其是 TV/车机这类内存紧张设备。
- 代价：HAL 必须正确实现；实现不对会花屏/黑屏。升级设备可用 `surface_flinger.clear_slots_with_set_layer_buffer=true` 兼容，但 HAL 必须能处理同一层在一个 present 周期内多次 `setLayerBuffer`。

**源码位置（新版）**：

- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/LayerCommand.aidl`
- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/DisplayCommand.aidl`
- `frameworks/native/services/surfaceflinger/DisplayHardware/AidlComposerHal.cpp`
- 版本 tag：`android-14.0.0_r1` 起。

**排障提示**：`dumpsys SurfaceFlinger` 看 layer buffer 数、`/sys/kernel/debug/dma_buf/bufinfo` 看 dma-buf 占用；如果 14 设备显存异常高，先查 HAL 是否真的处理了 `bufferSlotsToClear`（VTS 只验证能收到调用，不验证真的清理）。

### 2.2 知识点二：Android 15 的每显示 FrameTargeter 与 pacesetter/follower

**变化是什么**：Android 15 把「一帧什么时候 present」从单帧循环推进到**每显示帧目标**：SF 的调度器为每个 display 维护 `FrameTargeter`，先确定 pacesetter display 的目标，再决定 follower display 是否加入同一轮；`commit`/`composite` 路径携带 `PhysicalDisplayId` 与 `FrameTargets/FrameTargeters`。

**为什么**：多屏/高刷/ARR 场景下，不同显示器的 present 时间、fence、背压不同；单帧循环无法表达「这块屏这帧先走、那块屏下一帧再走」。

**优点/代价**：

- 优点：多屏/ARR 的帧节奏更准，减少「一块屏等另一块屏」的掉帧。
- 代价：调度复杂度上升；排障不能再假设「所有 display 同一节奏」，要看每显示的 present fence 与 frame target。

**源码位置（新版）**：

- `frameworks/native/services/surfaceflinger/Scheduler/FrameTargeter.cpp` / `.h`（Android 15 新增/重构）
- `frameworks/native/services/surfaceflinger/Scheduler/Scheduler.cpp`（`onFrameSignal` 统一入口）
- `frameworks/native/services/surfaceflinger/Scheduler/FrameTimeline/`
- 版本 tag：`android-15.0.0_r1` 起。

> 说明：FrameTargeter 的类名/职责在公开文档中披露较少，以上路径来自 AOSP tag 与社区分析；落地前请按目标 tag 复核。

### 2.3 知识点三：Android 15 的 ARR 与 composer3 v3

**变化是什么**：ARR（Adaptive Refresh Rate）让显示在**同一个 display mode** 内按离散 VSync 步进调整刷新率，区别于 MRR（切换 display mode）。HWC 侧需要实现 **composer3 API version 3**：

- `DisplayConfiguration.aidl`：`vrrConfig`（非空表示 ARR 开启）、`vsyncPeriod`（ARR 下是 TE 频率）。
- `VrrConfig.aidl`：`minFrameIntervalNs`、`NotifyExpectedPresentConfig`。
- `IComposerClient.notifyExpectedPresent`：提前告诉显示「下一帧什么时候来」，让面板调整 self-refresh。
- `DisplayCommand.frameIntervalNs`：帧间隔提示。
- `IComposerCallback.onVsyncIdle`：VSync 空闲回调。

**为什么**：ARR 要在不切 mode 的前提下省电/跟内容帧率；显示需要提前知道下一帧节奏，否则会频繁唤醒或错过 present。

**优点/代价**：

- 优点：更细的刷新率控制、功耗与流畅度平衡。
- 代价：需要 panel、HWC、SF、App 全链路支持；不能仅凭「LTPO 屏」推断支持，必须看 `hasArrSupport` 与 HWC 能力。

**源码位置（新版）**：

- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/DisplayConfiguration.aidl`
- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/VrrConfig.aidl`
- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/IComposerClient.aidl`
- `frameworks/native/services/surfaceflinger/Scheduler/`（ARR 调度）
- 版本 tag：`android-15.0.0_r1` 起。

### 2.4 知识点四：Android 15 的显示装饰、HDR 亮度与 boot display config

**变化是什么**：

- `Composition.aidl` 新增 `DISPLAY_DECORATION` 合成类型，配套 `getDisplayDecorationSupport` 与 `DisplayDecorationSupport.aidl`，用于圆角/挖孔等硬件装饰。
- `LayerCommand` 增加 per-layer `brightness`；`ClientTargetPropertyWithBrightness.brightness`；`dimmingStage` 控制 RenderEngine 调光阶段。
- boot display config：`BOOT_DISPLAY_CONFIG`、`setBootDisplayConfig`、`clearBootDisplayConfig`、`getPreferredBootDisplayConfig`，让开机阶段提前选定显示配置。

**为什么**：把「装饰、HDR 调光、开机显示配置」从 GPU/驱动私有逻辑上移到 HWC 契约，减少厂商私有分支。

**优点/代价**：标准化、可测试；但 HAL 不实现时 SF 要回退，定制项目要确认 capability 与 fallback。

**源码位置（新版）**：

- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/Composition.aidl`
- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/DisplayDecorationSupport.aidl`
- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/LayerCommand.aidl`
- 版本 tag：`android-15.0.0_r1` 起（部分字段在 14/15 文档中逐步出现，按 tag 核实）。

### 2.5 知识点五：Android 16 的 composer3 V4、ARR 公开 API 与调度延续

**变化是什么**：

- 设备侧出现 `android.hardware.graphics.composer3-V4-ndk.so`（Android 16 Pixel 设备的公开崩溃日志可证），说明 composer3 AIDL 已推进到 **V4**；但 AOSP 公开文档对 V4 的字段级差异披露有限。
- Android 16 把 ARR 的 App 侧能力公开：`Display.hasArrSupport()`（API 36）、`Display.getSuggestedFrameRate()`、`FRAME_RATE_COMPATIBILITY_AT_LEAST` 等。
- 每显示 FrameTargeter / pacesetter-follower 在 Android 15 已引入，Android 16 **延续**，不是首次出现；排障时不要把这些参数误记为 16 新增。

**为什么**：V4 主要是设备侧演进与调试/刷新率指示能力；ARR 公开 API 让 App 能查询与配合，而不是靠厂商私有接口。

**优点/代价**：

- 优点：App 可感知 ARR，帧率策略更透明；V4 给厂商更多调试/扩展空间。
- 代价：V4 的公开资料少，定制项目必须以 `android-16.0.0_r*` 的 AIDL 与 VINTF 为准；不要照抄社区文章的“HWC 3.0/Gralloc 4.0”之类未经证实的说法。

**源码位置（新版）**：

- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/`（V4 的 AIDL 冻结版本在 `aidl_api/.../4/` 下，具体以 tag 为准）
- `frameworks/base/core/java/android/view/Display.java`（`hasArrSupport`、`getSuggestedFrameRate`）
- `frameworks/native/services/surfaceflinger/Scheduler/`（延续 A15 的 FrameTargeter）
- 版本 tag：`android-16.0.0_r1` 起。

### 2.6 知识点六：HIDL → AIDL 的迁移与兼容

**变化是什么**：Android 13 起 AIDL composer3 成为主轨；Android 14/15/16 继续以 AIDL 为主，HIDL composer 2.1–2.4 仅做兼容/旧设备。

**为什么**：AIDL 强类型、版本化、VINTF 稳定；HIDL 的 FMQ 命令流难以表达新增的复杂结构（如 `DisplayCommand[]`、`VrrConfig`）。

**优点/代价**：

- 优点：接口可读、可测、可扩展；`executeCommands` 批处理语义清晰。
- 代价：厂商 HAL 要重写命令层；旧 HIDL 设备不能直接享受 3.2/V4 新能力。

**源码位置**：

- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/IComposer.aidl`
- `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/IComposerClient.aidl`
- `frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.cpp`（选轨）
- `frameworks/native/services/surfaceflinger/DisplayHardware/AidlComposerHal.cpp`
- `frameworks/native/services/surfaceflinger/DisplayHardware/HidlComposerHal.cpp`
- 版本 tag：`android-13.0.0_r*` 起；AIDL 主轨在 14+ 更明显。

### 2.7 知识点七：对 validate/present、合成回退与电源的影响

- **validate**：新增 `bufferSlotsToClear`、`DISPLAY_DECORATION`、HDR brightness 后，HAL 的 validate 结果与回退原因更细；SF 仍按 change 列表把层降为 CLIENT。
- **present**：`expectedPresentTime`、`frameIntervalNs` 让 present 可以流水线化；ARR 下 present 节奏不再固定。
- **合成回退**：装饰层、HDR 调光、ARR 能力都由 HAL capability 决定；HAL 不支持时 SF 回退，排障要先看 capability 再怀疑 GPU。
- **电源**：`onVsyncIdle`、`setPowerMode`、ARR 共同决定息屏/AOD/低功耗；`onVsyncIdle` 让 HAL 在无帧时省电。

---

## 3. 执行流程（版本协商到首帧）

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HAL as HwcHal 与 Composer
    participant V as 厂商 HWC
    participant DPU as DPU 与面板
    SF->>HAL: 初始化并读取 composer3 API version
    HAL->>V: getDisplayCapabilities 与 getDisplayConfigs
    V-->>HAL: capabilities 含 ARR 与 decoration 等
    HAL-->>SF: 能力与 config
    SF->>HAL: validateDisplay 命令缓冲
    HAL->>V: executeCommands DisplayCommand
    V-->>HAL: changedCompositionTypes 与 presentFence
    SF->>HAL: presentDisplay
    HAL->>V: 提交 plane 与 fence
    V->>DPU: 扫描输出
    Note over SF,V: Android 15+ 可能是每显示 FrameTargeter 与 ARR 节奏
```

**评述**：版本差异主要发生在「能力协商」和「命令内容」；调用骨架仍是 validate → present，但参数与调度语义变了。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 14 对 HWC 最重要的要求是什么？
**常考厂商**：小米 / OPPO / 车厂
**考点**：Composer 3.2 与显存
**答案**：
- Launching device 必须实现 Composer HAL **3.2**；核心是 `LayerCommand.bufferSlotsToClear`。
- 目的：清理 per-layer buffer 缓存，降低 dma-buf/显存，尤其是高分辨率视频反复启停。
- 升级设备可用 `surface_flinger.clear_slots_with_set_layer_buffer=true` 兼容，但 HAL 要能处理同一层多次 `setLayerBuffer`。
- **加分项**：VTS 只验证能收到 3.2 调用，不验证真的清理；要自己做功能验证。

### Q2. Android 15 的 FrameTargeter 解决什么问题？
**常考厂商**：华为 / 荣耀 / 车厂
**考点**：多屏/ARR 调度
**答案**：
- 单帧循环无法表达多显示不同 present 时间；FrameTargeter 为每显示维护帧目标。
- pacesetter display 先定目标，follower 决定是否加入同一轮；`commit/composite` 携带 `PhysicalDisplayId` 与 `FrameTargets`。
- 好处：多屏/ARR 帧节奏更准；代价：排障不能假设所有 display 同节奏。
- **加分项**：Android 16 延续该结构，不是 16 首次引入。

### Q3. ARR 和 MRR 有什么区别？
**常考厂商**：三星 / 小米 / OPPO
**考点**：刷新率模型
**答案**：
- MRR 在不同 display mode 之间切换；ARR 在同一个 mode 内按离散 VSync 步进调整。
- ARR 依赖 composer3 v3：`DisplayConfiguration.vrrConfig`、`VrrConfig.minFrameIntervalNs`、`notifyExpectedPresent`。
- App 侧 Android 16 可用 `Display.hasArrSupport` 查询。
- **加分项**：不能凭 LTPO 屏推断支持，必须看 HWC capability 与 `hasArrSupport`。

### Q4. `VrrConfig` 里有什么？为什么需要 `notifyExpectedPresent`？
**常考厂商**：OPPO / vivo
**考点**：ARR 接口
**答案**：
- `minFrameIntervalNs`：支持的最小帧间隔（最高刷新率）；`NotifyExpectedPresentConfig` 配置提前通知。
- `notifyExpectedPresent` 让显示提前知道下一帧时间，调整 self-refresh，避免频繁唤醒或错过 present。
- `DisplayCommand.frameIntervalNs` 给帧间隔提示。
- **加分项**：ARR 下 `vsyncPeriod` 是 TE 频率，不是实际刷新率。

### Q5. Android 15 的 `DISPLAY_DECORATION` 是什么？
**常考厂商**：三星 / 车厂
**考点**：显示装饰
**答案**：
- `Composition.aidl` 新增的合成类型，用于圆角/挖孔等硬件装饰。
- 配套 `getDisplayDecorationSupport` 与 `DisplayDecorationSupport.aidl`。
- HAL 不支持时 SF 回退；定制项目要确认 capability。
- **加分项**：它把装饰从 GPU/驱动私有逻辑上移到 HWC 契约，便于测试。

### Q6. HDR 的 `brightness` 与 `dimmingStage` 解决什么？
**常考厂商**：OPPO / 小米
**考点**：HDR 调光
**答案**：
- `LayerCommand.brightness` 与 `ClientTargetPropertyWithBrightness.brightness` 把 per-layer 亮度交给 HWC。
- `dimmingStage` 控制 RenderEngine 在哪个阶段调光。
- 目的：HDR 亮度映射更准确，减少 GPU 调光开销。
- **加分项**：不同 HAL 版本字段可能不同，按 tag 核实。

### Q7. Android 16 的 composer3 V4 有哪些变化？
**常考厂商**：华为 / 车厂
**考点**：新版本边界
**答案**：
- 设备侧出现 `composer3-V4-ndk.so`（Android 16 Pixel 公开日志可证），说明 V4 已落地。
- AOSP 公开文档对 V4 字段级差异披露有限；可见的新增包括刷新率调试/指示类能力（如 `REFRESH_RATE_INDICATOR`、`onRefreshRateChangedDebug`，以 AIDL 源码为准）。
- 不要照抄社区“HWC 3.0/Gralloc 4.0”之类未证实说法；以 `android-16.0.0_r*` AIDL 与 VINTF 为准。
- **加分项**：V4 是设备侧演进，不改变 SF 的 validate/present 骨架。

### Q8. 为什么多屏/ARR 下不能再用固定 60/120Hz 推断 present 时间？
**常考厂商**：车厂 / 三星
**考点**：调度语义
**答案**：
- Android 15+ 每显示 FrameTargeter，ARR 可在同一 mode 内变频。
- present 时间由 pacesetter、frame target、present fence 共同决定，不是固定周期。
- 排障要看 `dumpsys SurfaceFlinger`、FrameTimeline、perfetto 的每显示 present fence。
- **加分项**：Android 16 延续该结构，不要误判为 16 新增。

### Q9. HWC 版本升级后黑屏/花屏，怎么定位？
**常考厂商**：车厂 / Tier1
**考点**：版本迁移排障
**答案**：
- 先确认 HAL 轨道与 API version（AIDL composer3 v2/v3/v4）。
- 查 capability：ARR、decoration、HDR brightness 是否声明；不支持时要走 fallback。
- 查 validate change 列表与 present fence；`bufferSlotsToClear` 实现错误会导致花屏/显存异常。
- **加分项**：VTS 通过不代表功能正确，必须做真实场景压测。

### Q10. 定制项目如何选择落在 Android 13 还是 14/15/16？
**常考厂商**：车厂 / Tier1
**考点**：版本选型
**答案**：
- Android 13 基线成熟，AIDL composer3 已可用；14 强制 3.2，显存收益明显。
- 15 引入 ARR/FrameTargeter，适合高刷/多屏；16 的 V4 公开资料少，需评估厂商支持。
- 选型看 panel/HWC 能力、VTS 覆盖、厂商 roadmap；不要只看 OS 版本号。
- **加分项**：所有新能力都要有 capability 查询与 fallback。

---

## 5. 新手阅读指引

#### 第 1 步：先确认版本与 HAL 轨道
- **读什么**：`hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/IComposer.aidl`、`IComposerClient.aidl`；设备 `lshal`/VINTF。
- **为什么读**：不知道轨道与版本，后面所有差异都无从谈起。
- **答案要点**：AIDL composer3 是主轨；HIDL 2.x 只兼容。
- **自测问题**：怎么从设备上确认 composer3 的 API version？

#### 第 2 步：读 Android 14 的 3.2 变化
- **读什么**：`LayerCommand.aidl` 的 `bufferSlotsToClear`；`AidlComposerHal.cpp` 的对应处理。
- **为什么读**：这是 14 最影响显存/稳定性的变化。
- **答案要点**：HAL 要清 slot 缓存；升级设备可用属性兼容。
- **自测问题**：VTS 通过是否代表 buffer 真的被清理？

#### 第 3 步：读 Android 15 的调度与 ARR
- **读什么**：`Scheduler/FrameTargeter.*`、`Scheduler.cpp`；`DisplayConfiguration.aidl`、`VrrConfig.aidl`。
- **为什么读**：多屏/高刷问题的根因都在这里。
- **答案要点**：每显示帧目标、pacesetter/follower、ARR composer3 v3。
- **自测问题**：ARR 下 `vsyncPeriod` 表示什么？

#### 第 4 步：读 Android 16 的公开 API 与 V4
- **读什么**：`frameworks/base/core/java/android/view/Display.java` 的 `hasArrSupport`；`android-16.0.0_r*` 的 composer3 AIDL。
- **为什么读**：区分「15 引入」与「16 延续/公开」。
- **答案要点**：16 延续 FrameTargeter；ARR App API 落地；V4 设备侧出现。
- **自测问题**：为什么不能把 FrameTargeter 说成 Android 16 新特性？

#### 动手验证
```bash
adb shell lshal | grep composer
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --latency
adb shell getprop | grep -i arr
adb shell dumpsys display | grep -i refresh
```

---

## 6. 边界说明

**深入分析**：

- Android 13 的 HWC 结构、AIDL/HIDL 选轨、validate/present（见 01/02/04/05）。
- Android 14 的 3.2 bufferSlotsToClear、Android 15 的 FrameTargeter/ARR、Android 16 的公开 API 与 V4 证据。

**简要说明**：

- 厂商 HWC 内部实现、DPU 寄存器、panel 时序只讲接口与排查入口，不展开。
- Android 14/15/16 的源码路径与 tag 来自公开资料，**行号不保证**；请按目标 tag 复核。
- composer3 V4 的字段级差异公开资料有限，文中只写可确认的设备侧证据，不编造。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["HWC 版本演进"]
    SELF --> SF["SurfaceFlinger 调度与合成"]
    SELF --> HWC["HWComposer 与 HwcHal"]
    SELF --> COMP["Composer AIDL/HIDL"]
    SELF --> WMS["WMS 显示与窗口"]
    SELF --> VENDOR["厂商 HWC 与 DPU"]
    SELF --> VTS["VTS 与 FrameTimeline"]
```

| 关联模块 | 交互点 | 关键路径 | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger | 调度/validate/present | `frameworks/native/services/surfaceflinger/` | 合成决策与帧调度 |
| HWComposer/HwcHal | 选轨、能力、命令 | `DisplayHardware/` | HAL 抽象与命令缓冲 |
| Composer AIDL | 接口/版本 | `hardware/interfaces/graphics/composer/aidl/` | 强类型命令与能力 |
| WMS | 显示/窗口 | `services/core/java/com/android/server/wm/` | 窗口层级与显示策略 |
| 厂商 HWC/DPU | 硬件合成 | vendor 目录 | plane 合成与扫描输出 |
| VTS/FrameTimeline | 测试/观测 | `hardware/interfaces/graphics/composer/aidl/vts/` | 版本兼容与掉帧分析 |

**逐模块说明**：

- **SF**：版本差异最终落到调度与合成；14 的缓存清理、15 的 FrameTargeter 都改变 SF 行为。
- **HWComposer/HwcHal**：负责选 AIDL/HIDL 与版本协商；升级时先改这里。
- **Composer AIDL**：新字段/命令的权威定义；排障先看 AIDL 再怀疑厂商。
- **WMS**：多屏/窗口策略影响 HWC 的层与显示组合。
- **厂商 HWC/DPU**：能力与实现差异最大；VTS 通过不代表真实场景正确。
- **VTS/FrameTimeline**：验证版本兼容与掉帧归因。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 Android 15 的 FrameTargeter 说成 Android 16 新特性**：15 已引入，16 延续。
2. **把 ARR 当成 MRR**：ARR 在同一 mode 内变频；MRR 切 mode。
3. **只看 OS 版本判断 ARR**：必须看 HWC capability 与 `hasArrSupport`。
4. **认为 VTS 通过就万事大吉**：3.2 的 buffer 清理 VTS 不验证真实清理。
5. **照抄社区“HWC 3.0/Gralloc 4.0”说法**：未证实，按 AOSP tag 核实。

### 8.2 调试入口

```bash
adb shell lshal | grep -i composer
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --latency
adb shell dumpsys SurfaceFlinger --timestats
adb shell dumpsys display
adb shell getprop | grep -i -E "arr|refresh"
```

### 8.3 新版源码位置索引

| 主题 | 路径 | 版本 tag |
|---|---|---|
| Composer AIDL 接口 | `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/IComposerClient.aidl` | `android-13.0.0_r*` 起 |
| 命令/结果 | `.../composer3/DisplayCommand.aidl`、`LayerCommand.aidl`、`CommandResultPayload.aidl` | 13+ |
| Android 14 3.2 | `.../LayerCommand.aidl` 的 `bufferSlotsToClear` | `android-14.0.0_r*` |
| Android 15 ARR | `.../DisplayConfiguration.aidl`、`VrrConfig.aidl`、`IComposerClient.aidl` | `android-15.0.0_r*` |
| Android 15 装饰 | `.../Composition.aidl`、`DisplayDecorationSupport.aidl` | `android-15.0.0_r*` |
| Android 16 V4 | `.../composer3/` 与 `aidl_api/.../4/` | `android-16.0.0_r*` |
| SF 选轨 | `frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.cpp` | 13+ |
| SF 调度 | `frameworks/native/services/surfaceflinger/Scheduler/FrameTargeter.*` | `android-15.0.0_r*` |
| ARR 公开 API | `frameworks/base/core/java/android/view/Display.java` | `android-16.0.0_r*` |

> 通用访问方式：`https://cs.android.com/android/platform/superproject/+/<tag>:<path>`；把 `<tag>` 换成 `android-14.0.0_r1`、`android-15.0.0_r1`、`android-16.0.0_r1` 即可对照。

### 8.4 参考来源

- AOSP：AIDL for Hardware Composer HAL，`https://source.android.com/docs/core/graphics/aidl-hwc`
- AOSP：Reduce graphics memory consumption，`https://source.android.com/docs/core/graphics/reduce-consumption`
- AOSP：Adaptive refresh rate，`https://source.android.com/docs/core/graphics/arr`
- Android Developers：Adaptive refresh rate，`https://developer.android.com/develop/ui/views/animations/adaptive-refresh-rate`
- AOSP 源码：`https://android.googlesource.com/platform/hardware/interfaces/+/refs/tags/android-15.0.0_r1/graphics/composer/`
- 设备侧证据：Android 16 Pixel composer3 V4 NDK 库（公开崩溃日志），仅作“V4 已存在”的旁证，不作为字段差异依据。

### 8.5 与其他专题的衔接

- HWC 基础：`hwc/01`–`hwc/08`。
- 排障：`hwc/09_troubleshooting`。
- SF 调度：`sf/03_vsync_sync`、`sf/05_composition`。
- 多屏/显示：`wms/10_multiuser_display`、`sf/06_performance`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把版本演进从「背年份与特性名」练成「讲得出边界与复核方法」：先用 ZPD 定位对 13 基线与 14/15/16 变化的掌握程度，再走费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到新版本排障。每处卡壳都回到本文路径、tag 与源码证据核对。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 Android 每年发新版本，知道 HWC 是硬件合成层 | 能说出「版本差异为什么会影响黑屏与掉帧」 | 答不出回看 1.2 |
| 最近发展区（借力可学会） | AIDL composer3 主轨与 HIDL 兼容、Android 14 的 3.2 与 `bufferSlotsToClear`、Android 15 的 `FrameTargeter` 与 ARR v3、Android 16 的 ARR 公开 API 与 composer3 V4、行号边界与 tag 复核方法 | 借助 2.1-2.7 与 8.3 的路径与 tag，能按「调度 → 合成 → 呈现 → 电源」复述每个版本的变化与代价 | 先看 1.4、1.5 与 2.1/2.2/2.3 → 合上文档口述 → 只在不顺处回看路径与 tag |
| 超出当前区（暂不要求） | 厂商 HWC 内部实现、DPU 寄存器、panel 时序、composer3 V4 字段级差异 | 知道 V4 公开资料有限、以 AIDL 与 VINTF 为准即可 | 读第 6 章边界与 8.4 参考来源，按 tag 复核 |

**先行组织者（读前 30 秒）**：把版本演进想成「一条流水线每年的升级公告」——Android 13 已经换成新式接口并保留旧接口兼容；14 要求新设备必须会「用完的画布缓存要清掉」；15 让每块屏各自排帧并支持不切模式变频；16 把这套变频能力开放给 App 并出现设备侧 V4 库。看任何新版结论都先问「文件路径 + 版本 tag 是什么」，不凭记忆写行号。

**本专题 3 个代码锚点（记住这 3 处，版本主线就散不了）**：
1. `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/LayerCommand.aidl` 的 `bufferSlotsToClear`：Android 14 起 3.2 的核心字段。
2. `frameworks/native/services/surfaceflinger/Scheduler/FrameTargeter.cpp` 与 `Scheduler.cpp` 的 `onFrameSignal`：Android 15 每显示帧目标入口。
3. `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/DisplayConfiguration.aidl` 的 `vrrConfig` 与 `VrrConfig.aidl` 的 `minFrameIntervalNs`：ARR 的接口证据。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借路径与 tag 起步）**：不用 AIDL、dma-buf、Arr 这些词，讲清「每个版本到底改了什么、为什么和排障有关」。

**我的 30 秒人话版**：
> 画面合成接口这几年换成了新的一套，但旧的还留着兼容。Android 14 要求新设备必须会把「已经用不上的画布缓存」清掉，否则反复播高分辨率视频会越占越多内存。Android 15 让每块屏幕各自安排什么时候出下一帧，而且屏幕可以在不换显示模式的情况下调节刷新率；这要求底层接口升级到第 3 版，还要能提前告诉屏幕下一帧什么时候来。Android 16 把这套刷新率能力开放给 App 查询，并且设备上出现了第 4 版接口库，但公开资料里字段变化很少，必须以对应版本的源码为准。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 14 的缓存清理为什么要 HAL 配合 | `LayerCommand.aidl` 的 `bufferSlotsToClear`，升级设备兼容属性 `surface_flinger.clear_slots_with_set_layer_buffer=true` | 清理动作由 HAL 执行，属性只是让 SF 在该层多次 `setLayerBuffer` 时也能工作 |
| 15 的每显示排帧和单帧循环差在哪 | 《HWC版本演进与Android14-16差异》2.2 节：`FrameTargeter`、pacesetter/follower、`commit`/`composite` 携带 `PhysicalDisplayId` 与 `FrameTargets` | 不同屏的 present 时间、fence 与背压不同，单帧循环表达不了 |
| 16 的 V4 为什么不能照抄社区说法 | 8.3 节路径表与 8.4 参考来源，设备侧证据为 `composer3-V4-ndk.so` | 公开文档对 V4 字段级差异披露有限，必须以 `android-16.0.0_r*` 的 AIDL 与 VINTF 为准 |

**本轮过关标准**：合上文档，能用「清缓存 / 每屏排帧 / 不切模式变频 / 开放给 App」讲清 14、15、16 三个版本的关键词，并说出「新版结论为什么要给路径与 tag」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易记错的版本边界。

**追问脚本（先自己答，再对照路径与 tag）**：
1. **追问**：ARR 和 MRR 有什么本质区别？怎么判断一台设备支持 ARR？
   - **答**：MRR 在不同 display mode 之间切换；ARR 在同一个 mode 内按离散 VSync 步进调整。不能用 LTPO 屏推断支持，必须看 HWC capability 与 `Display.hasArrSupport()`。
   - **源码证据**：2.3 节、Q3、`DisplayConfiguration.aidl` 的 `vrrConfig`、`VrrConfig.aidl`、Android 16 的 `Display.java`（`hasArrSupport`、`getSuggestedFrameRate`）。
2. **追问**：Android 14 的 `bufferSlotsToClear` 为什么 VTS 通过也不代表功能正确？
   - **答**：VTS 只验证 HAL 能收到 3.2 调用，不验证真的清理；需要用真实高分辨率视频反复启停并观察 dma-buf 占用与显存。
   - **源码证据**：2.1 节排障提示、Q1、`LayerCommand.aidl` 与 `AidlComposerHal.cpp`、`/sys/kernel/debug/dma_buf/bufinfo`。
3. **追问**：`FrameTargeter` 是 Android 16 才引入的吗？安卓 15 还有哪些显示装饰与调光变化？
   - **答**：不是，Android 15 已引入，16 延续；15 还新增 `DISPLAY_DECORATION` 合成类型、per-layer `brightness` 与 `dimmingStage`、boot display config 接口。
   - **源码证据**：2.2 节与 8.1 节第 1 条；`Composition.aidl`、`DisplayDecorationSupport.aidl`、`LayerCommand.aidl`、`ClientTargetPropertyWithBrightness.brightness`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「把 Android 15 的 `FrameTargeter` 说成 Android 16 新特性」→ 错。15 已引入，16 延续（8.1 节第 1 条）。
- **反例 2**：「ARR 就是 MRR」→ 错。ARR 同一 mode 内变频，MRR 切 mode。
- **反例 3**：「只看 OS 版本判断 ARR」→ 错。必须看 HWC capability 与 `hasArrSupport`。
- **反例 4**：「照抄社区 HWC 3.0/Gralloc 4.0 说法」→ 错。未证实，按 AOSP tag 核实。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 Android 14/15/16 各自的第一关键词与源码路径 → 回看 1.4、1.5 与 8.3。
2. 把 ARR 的 `vsyncPeriod` 当成实际刷新率 → 回看 2.3 与 Q4（ARR 下它是 TE 频率）。
3. 给新版结论时编造行号或不标 tag → 回看文首「重要边界」与 8.3 版本 tag 表。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清版本演进，并能把「先确认版本与轨道，再按四线看差异，最后按 tag 复核」的框架迁移到新版本排障。

**三句话压缩版**：
1. **是什么**：HWC 版本演进发生在 HAL 接口（HIDL → AIDL composer3）、命令模型（FMQ → `DisplayCommand[]`）、调度模型（单帧循环 → 每显示 `FrameTargeter` 与 ARR）、内存与能力四个面。
2. **怎么走**：Android 14 起 launching device 必须 3.2 并用 `bufferSlotsToClear` 清缓存 → Android 15 引入 `FrameTargeter`/pacesetter-follower 与 ARR（composer3 v3 的 `VrrConfig`、`notifyExpectedPresent`、`onVsyncIdle`）及 `DISPLAY_DECORATION`/HDR 亮度 → Android 16 出现 composer3 V4 设备库并公开 `hasArrSupport` 等 App API。
3. **为什么/边界**：新能力以 capability 与 fallback 为准，VTS 通过不代表正确；新版结论只给路径与 tag，不给行号；厂商实现与 DPU 属边界之外。

**口述版板书（不看源码，在纸上按时间轴画）**：
- 横轴画四条带：`13` 标「AIDL composer3 主轨 + HIDL 2.x 兼容」→ `14` 标「3.2：`LayerCommand.bufferSlotsToClear` + 兼容属性」→ `15` 标「`FrameTargeter.cpp`、pacesetter/follower、ARR v3：`DisplayConfiguration.aidl` 的 `vrrConfig`、`VrrConfig.aidl` 的 `minFrameIntervalNs`、`notifyExpectedPresent`、`DisplayCommand.frameIntervalNs`、`onVsyncIdle`；`Composition.aidl` 的 `DISPLAY_DECORATION`、`brightness`、`dimmingStage`」→ `16` 标「`composer3-V4-ndk.so`、`Display.java` 的 `hasArrSupport`/`getSuggestedFrameRate`、`FRAME_RATE_COMPATIBILITY_AT_LEAST`」；时间轴下方画四列切面：调度、合成、呈现、电源；右上角写「路径 + tag，行号不保证」；底部写 `android-14.0.0_r1`、`android-15.0.0_r1`、`android-16.0.0_r1` 三个复核锚点。

**迁移题（换场景仍用同一框架）**：
- 问题：一台 Android 16 设备出现「高刷场景掉帧、显存异常」，请用本文框架给出排查方向（含要确认的接口与命令）。
- 参考思路：先确认 HAL 轨道与 composer3 API version（AIDL v2/v3/v4）；再确认 capability：ARR（`hasArrSupport`）、`DISPLAY_DECORATION`、HDR brightness 是否声明，不支持时走 fallback；调度看每显示 present fence 与 frame target（不再用固定 60/120Hz 推断）；显存查 `bufferSlotsToClear` 是否真的清理；命令用 `lshal | grep -i composer`、`dumpsys SurfaceFlinger`、`--latency`、`--timestats`、`dumpsys display`。
- **参考思路的正确性提示**：Android 16 的 V4 字段级差异公开资料有限，最终以 `android-16.0.0_r*` 的 AIDL 与 VINTF 为准（Q9）。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，说出 Android 14/15/16 各自最关键的新增结构或接口，并各给一个文件路径与版本 tag。
2. 解释 ARR 与 MRR 的区别，并说出 `notifyExpectedPresent` 的作用与 `vsyncPeriod` 在 ARR 下的含义。
3. 给定「升级 Android 15 后多屏掉帧」，从 HAL 轨道与版本、每显示帧目标、capability 与 fallback 三方面给出排查顺序。

**回到原文补课路径**：
- 版本主线与边界：回看 1.4、1.5。
- 14/15/16 变化：回看 2.1-2.6。
- 对 validate/present 与电源的影响：回看 2.7。
- 路径与来源：回看 8.3、8.4；排障衔接 `hwc/09_troubleshooting`，调度细节见 `sf/03_vsync_sync`。

---

## 附：一句话速记

**Android 14 看 3.2 与 bufferSlotsToClear，Android 15 看 FrameTargeter 与 ARR v3，Android 16 看 ARR 公开 API 与 composer3 V4；所有新版结论以 AOSP tag 复核为准，不把 15 的特性误记成 16。**

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
