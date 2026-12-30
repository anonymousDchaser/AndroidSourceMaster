# SurfaceFlinger 总览 · 源码陪读

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[SurfaceFlinger 总览](../01_overview/SurfaceFlinger总览.md)
> 前置知识：Binder 基本用法、进程/线程概念、知道「窗口」和「画布」不是一回事；不需要懂 HWC 内部实现。
> 预计时长：50–70 分钟（含 5 个 Stage 的自测与一次 `dumpsys` 验证）。
> 源码基线：AOSP 源码根目录（Android 13 / TP1A；已核对 `build/make/core/version_defaults.mk` 中 `DEFAULT_PLATFORM_VERSION := TP1A`）。
> 陪读定位：这是「读码路线 + 提问脚本」，专题正文负责讲透原理。下文所有行号均来自本次真实 Grep/Read；厂商定制处单独标注。

---

## 0. 先建立地图：图 ↔ 源码映射

| 原专题的图 | 对应的真实源码锚点 | 看图时要回答的问题 |
|---|---|---|
| 1.4 / 2.0 系统架构图 | `SurfaceFlinger.cpp:5659`（createLayer）、`BufferQueueProducer.cpp:454/882`、`HWComposer.cpp:395`、`WindowState.java:832` | 哪条线流「像素」，哪条线流「属性与节拍」？ |
| 2.2 三阶段 flowchart（commit→composite→present） | `SurfaceFlinger.cpp:2343`、`2630`、`2727`；调度在 `MessageQueue.cpp:56/60` | 「commit 是状态、composite 是绘制、present 是提交」分别在源码哪一行落地？ |
| 2.3 / 3.1 一帧时序图 | `MessageQueue.cpp:39-65` → `SurfaceFlinger.cpp:2630` → `HWComposer.cpp:395-402` | 谁发的第一声令枪？present 到底是独立一步还是在 composite 内部？ |
| 7.1 模块关系图 | `SurfaceFlinger.cpp:4119/4124`（两路连接）、`BufferQueueCore.cpp:120`、`VsyncConfiguration.cpp:119-121` | App 与 SF 各有一路连接，它们共享什么？ |

**先记住三句话**：①App 画内容，SF 只做合成；②BufferQueue 传像素，Transaction 传属性；③一切按 VSync 拍子批量进行。带着这三句话进 Stage 1。

**全景时序图**：
```mermaid
sequenceDiagram
    participant WMS as WindowState Java 行832
    participant SC as SurfaceControl
    participant App as App Choreographer 行752
    participant BQ as BufferQueue
    participant MQ as MessageQueue 行39 到 65
    participant SF as SurfaceFlinger 行2343 2630
    participant HWC as HWComposer 行395
    participant ADB as adb dumpsys
    WMS->>SC: t.setPosition 行833
    SC->>SF: nativeApplyTransaction 行121 行2879
    SF->>SF: createLayer 行5659 优先 createBufferStateLayer 行5673
    App->>BQ: dequeueBuffer 行454
    App->>App: doFrame 行752 执行三类回调
    App->>BQ: queueBuffer 行882 携带 release fence
    BQ-->>SF: 新 buffer 入队
    SF->>MQ: dispatchFrame 行39 置 mFramePending 行40
    Note over MQ: VSync 到达只排一条消息 行43
    MQ->>SF: handleMessage 调用 commit 行56
    alt commit 返回 false 行57
        SF-->>MQ: 直接 return 本帧不合成
    else commit 成功
        MQ->>SF: composite 行60
        SF->>SF: traverseInZOrder 收集 layers 行2662
        SF->>SF: 收集 layersWithQueuedFrames 行2666
        SF->>SF: present 行2727 在 composite 内部
        SF->>HWC: getDeviceCompositionChanges 行407
        alt 存在必须 GPU 合成的图层
            SF->>HWC: setClientTarget 行402
        else 纯 Device 合成
            SF->>HWC: 直接传原始 layer
        end
        SF->>SF: recordFrameDuration 行2733
        MQ->>SF: sample 行61
    end
    ADB->>SF: --list 对应 listLayersLocked 行6155
    ADB->>SF: --timestats 读取计时数据
    SF-->>ADB: 图层名与帧时长分布
```
**看图要点**：这条主干把 WMS 建层、App 绘制、BufferQueue 交回、MessageQueue 调度、commit/composite/present 到 HWC 提交串成一条时间线，注意 present 在 composite 内部且 commit 返回 false 会早退。

---

## Stage 1：找到 SF 的「心跳」——真正调用 commit/composite 的是谁

- **打开哪个文件**：`源码根目录\frameworks\native\services\surfaceflinger\Scheduler\MessageQueue.cpp`
- **行号区间**：行 39–65（`Handler::dispatchFrame` 与 `Handler::handleMessage`）
- **先看什么（带着问题）**：
  1. 一帧内多次 `dispatchFrame`，为什么最终只处理一次？（看 `mFramePending.exchange(true)`）
  2. `handleMessage` 依次调用了 compositor 的哪三个方法？哪一步返回 false 会让整帧直接结束？
  3. `frameTime` 是硬件 VSync 时间戳，还是调用时的系统时间？
- **答案要点（读完核对）**：
  1. 行 39–45：`mFramePending.exchange(true)` 保证同一时刻只排队一个帧消息，`vsyncId` 与 `mExpectedVsyncTime` 被暂存；这是「攒批」的入口，不是丢帧。
  2. 行 51–61：顺序是 `commit`（行 56）→ `composite`（行 60）→ `sample`（行 61）。`commit` 返回 false 时行 57 直接 `return`，本帧不合成——这是「没活不画」的省电分支。
  3. 行 54：`const nsecs_t frameTime = systemTime();` 取的是**当前系统时间**，真正的 vsync 信息通过 `mVsyncId` / `mExpectedVsyncTime` 单独传入（行 41–42）。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App
    participant MQ as MessageQueue.cpp 行39 到 65
    participant SF as SurfaceFlinger
    App->>MQ: dispatchFrame 第1次
    MQ->>MQ: mFramePending.exchange true 行40
    Note over MQ: vsyncId 与 mExpectedVsyncTime 暂存 行41-42
    App->>MQ: dispatchFrame 第2次
    MQ-->>App: pending 已置位 不重复排队 行43
    MQ->>MQ: handleMessage 取 systemTime 行54
    MQ->>SF: commit 行56
    alt commit 返回 false
        MQ->>SF: 行57 直接 return 本帧结束
    else commit 返回 true
        MQ->>SF: composite 行60
        MQ->>SF: sample 行61
    end
    SF-->>MQ: 本帧处理完成
```
**看图要点**：一帧只排一条消息靠行 40 的 pending 标志，真正处理在 handleMessage 行 51 到 61 的 commit、composite、sample 顺序。

- **自测问题**：一帧里 App 连续 queue 了 3 次 buffer，SF 调用几次 `composite`？依据是哪一行？（一次；依据行 40 的 pending 标志与行 43 的单条消息。）

---

## Stage 2：拆开三段——commit / composite / present 各在哪一段源码

- **打开哪个文件**：`源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
- **行号区间**：行 2343–2364（`commit`）、行 2630–2745（`composite`）
- **先看什么（带着问题）**：
  1. `commit` 的返回值决定了什么？它内部除了应用事务，还被厂商插入了什么？
  2. `composite` 从哪里收集 Layer？`layersWithQueuedFrames` 与 `layers` 有什么区别？
  3. 专题里说的「present」在本基线是独立函数吗？还是藏在 `composite` 里？
- **答案要点（读完核对）**：
  1. 行 2343 `SurfaceFlinger::commit(...)` 对应 Stage 1 行 56 的调用；行 2360–2364 是 `#ifdef MTK_SF_MSYNC` 包裹的 `mMSyncSfApi->onMessageInvalidate()`——**厂商定制，不是 AOSP 的 invalidate 消息**。
  2. 行 2662–2665 通过 `mDrawingState.traverseInZOrder` 收集 `refreshArgs.layers`；行 2666–2670 单独收集 `mLayersWithQueuedFrames`，即「本帧有新 buffer 的层」，用于优化合成范围。
  3. 行 2727 `mCompositionEngine->present(refreshArgs)` **就在 `composite` 函数体内**，所以本基线的 present 不是独立调用；行 2733 `recordFrameDuration`、行 2735 `onPostComposition` 是收尾。原专题把 present 单列成一段是概念划分，读码时要合并理解。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant MQ as MessageQueue
    participant SF as SurfaceFlinger.cpp
    participant HW as HWComposer
    MQ->>SF: commit 行2343
    SF->>SF: 应用事务 行2343-2359
    opt MTK_SF_MSYNC 行2360-2364
        SF->>SF: onMessageInvalidate 厂商定制
    end
    SF-->>MQ: 返回 commit 结果
    MQ->>SF: composite 行2630
    SF->>SF: mDrawingState.traverseInZOrder 收集 layers 行2662
    SF->>SF: 收集 mLayersWithQueuedFrames 行2666
    SF->>SF: mCompositionEngine present refreshArgs 行2727
    opt 需要 HWC 协商
        SF->>HW: getDeviceCompositionChanges 行407
    end
    SF->>SF: recordFrameDuration 行2733
    SF->>SF: onPostComposition 行2735
```
**看图要点**：commit 在行 2343、composite 在行 2630，而 present 就在 composite 函数体内行 2727，MTK_SF_MSYNC 的 onMessageInvalidate 是厂商定制不是 AOSP 主链。

- **自测问题**：`commit` 返回 false 后，行 2727 会不会执行？为什么？（不会，Stage 1 行 56–58 已经 return。）

---

## Stage 3：谁把 SF 叫醒——两路 VSync 连接与时钟源

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp` 行 4114–4124、行 3134–3135
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\EventThread.cpp` 行 236–251、行 290、行 393
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\DispSyncSource.cpp` 行 149–162、行 203–216
- **先看什么（带着问题）**：
  1. SF 同时持有哪两个连接句柄？分别给谁用？
  2. App 连接与 SF 连接是两套时钟吗？
  3. `setVsyncEnabled(false)` 出现在哪条路径上？
- **答案要点（读完核对）**：
  1. 行 4119 `mAppConnectionHandle`、行 4124 `mSfConnectionHandle`（行 4123 处还挂了 `InterceptVSyncsCallback`）；行 3134/3135 分别统计两路连接数。前者给 App 的 Choreographer，后者驱动 SF 自己的合成。
  2. 不是两套时钟：`DispSyncSource.cpp` 行 162 把 `onVsyncCallback` 注册给同一个 dispatch，行 203–216 收到回调后调用 `callback->onVSyncEvent(...)`；`EventThread.cpp` 行 251 `mVSyncSource->setCallback(this)` 接收后再分发给各连接。相位差由配置决定（见 03 陪读）。
  3. `SurfaceFlinger.cpp` 行 2248 定义 `setVsyncEnabled(bool)`，行 4114 在关屏/无显示路径调用 `setVsyncEnabled(false)`。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant HW as 硬件 VSync
    participant DS as DispSyncSource.cpp
    participant ET as EventThread.cpp
    participant App as App Choreographer
    participant SF as SurfaceFlinger.cpp
    HW->>DS: 硬件 vsync 时钟
    DS->>DS: 行149 构造 行162 注册 onVsyncCallback
    DS->>DS: 行203 onVsyncCallback 收到回调
    ET->>DS: 行251 setCallback this
    DS->>ET: 行216 callback onVSyncEvent
    ET->>App: mAppConnectionHandle 行4119 分发
    ET->>SF: mSfConnectionHandle 行4124 分发
    SF->>SF: 行3134 行3135 统计两路连接数
    SF->>SF: 行4123 挂 InterceptVSyncsCallback
    alt 关屏或无显示路径
        SF->>SF: setVsyncEnabled false 行4114 定义行2248
    end
    ET-->>App: 相位差由 VsyncConfiguration 配置决定 见 03 陪读
```
**看图要点**：App 与 SF 是同一 DispSyncSource 时钟上的两条连接，两个句柄分别在行 4119 与行 4124，不是两套时钟。

- **自测问题**：把窗口透明度从 0.5 改成 0.8，会新增一路 VSync 连接吗？（不会；属性走 Transaction，连接是启动时建立的固定两路。）

---

## Stage 4：图层从哪来——WMS → SurfaceControl → SF Layer

- **打开哪个文件**：
  - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java` 行 832–833、行 2632
  - `源码根目录\frameworks\base\core\java\android\view\SurfaceControl.java` 行 105、121、132、2844、2983–2985
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp` 行 5659–5673、5742、5778、3492
- **先看什么（带着问题）**：
  1. WMS 侧到底持有的是什么对象？它碰像素吗？
  2. `Transaction.apply()` 最终落到哪个 native 方法？
  3. SF 侧创建 Layer 时，优先走哪一种实现？
- **答案要点（读完核对）**：
  1. `WindowState.java` 行 832 检查 `mSurfaceControl` 有效性，行 833 `t.setPosition(mSurfaceControl, ...)`；行 2632 的 `mWinAnimator.mSurfaceController` 是动画器操作同一句柄的入口。这里只有「描述」，没有像素。
  2. `SurfaceControl.java` 行 2983 `setPosition` → 行 2985 `nativeSetPosition`；行 2844 `apply()` → 行 2876/2879 `apply(boolean)` → `nativeApplyTransaction`（行 121）。属性是一批原子生效的。
  3. `SurfaceFlinger.cpp` 行 5659 `createLayer`，行 5673 优先 `createBufferStateLayer`（定义于行 5778）；`createBufferQueueLayer` 在行 5742 保留为另一条路径。显示设备的挂接在行 3492 `processDisplayAdded`。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant WMS as WindowState.java
    participant SC as SurfaceControl.java
    participant Trans as Transaction
    participant SF as SurfaceFlinger.cpp
    participant Layer as Layer 子类
    WMS->>WMS: 检查 mSurfaceControl 有效 行832
    WMS->>Trans: t.setPosition 行833
    WMS->>Trans: 动画器 mSurfaceController 改同一句柄 行2632
    SC->>SC: setPosition 行2983 调 nativeSetPosition 行2985
    SC->>Trans: apply 行2844 转 apply boolean 行2879
    Trans->>SF: nativeApplyTransaction 声明行121 原子生效
    SF->>SF: createLayer 行5659
    alt 优先路径
        SF->>Layer: createBufferStateLayer 行5673 定义行5778
    else 另一条路径
        SF->>Layer: createBufferQueueLayer 行5742
    end
    SF->>SF: processDisplayAdded 行3492 挂接显示设备
    SF-->>Trans: 图层描述生效 不涉及像素
```
**看图要点**：WMS 只持有并修改图层描述，属性经 Transaction 行 2844 与 nativeApplyTransaction 行 121 原子生效，SF 侧 createLayer 行 5659 优先走 createBufferStateLayer 行 5673。

- **自测问题**：为什么属性必须打包成 Transaction 一次生效？（一帧是快照，位置与透明度若分两次生效会看到中间态。）

---

## Stage 5：合成结果交给谁——HWC 调用点

- **打开哪个文件**：`源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`
- **行号区间**：行 395–405、行 407–412
- **先看什么（带着问题）**：
  1. `setClientTarget` 把哪些信息交给 HAL？
  2. 它什么时候被调用——是所有图层都走 GPU 吗？
  3. 合成方案协商在哪个方法里？
- **答案要点（读完核对）**：
  1. 行 395–397 签名含 `slot`、`acquireFence`、`target`、`dataspace`；行 402 直接委托 `hwcDisplay->setClientTarget(slot, target, acquireFence, dataspace)`，行 403 检查 HAL 返回值。
  2. 只在存在必须 GPU 合成的图层时才需要 client target（概念来自专题 2.5）；纯 Device 合成时 SF 传原始 layer 给 HWC。
  3. 行 407 `getDeviceCompositionChanges(...)` 是方案协商的封装；HWC 内部如何叠合、如何刷新属 HAL/驱动边界，本陪读不展开。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HWC as HWComposer.cpp
    participant Disp as hwcDisplay
    participant HAL as HWC HAL
    participant GPU as GPU RenderEngine
    SF->>HWC: setClientTarget 行395 传 slot acquireFence target dataspace
    HWC->>Disp: setClientTarget slot target acquireFence dataspace 行402
    Disp-->>HWC: 返回 HAL 结果
    HWC->>HWC: 行403 检查返回值
    alt 存在必须 GPU 合成的图层
        GPU->>SF: 产出 client target 与 acquireFence
        SF->>HWC: 按行395 签名提交 client target
    else 纯 Device 合成
        SF->>HWC: 传原始 layer 不需要 client target
    end
    SF->>HWC: getDeviceCompositionChanges 行407 封装方案协商
    HWC-->>SF: 返回合成方案
    Note over HWC: 内部叠合与刷新属 HAL 驱动边界 本陪读不展开
```
**看图要点**：setClientTarget 行 395 只在存在必须 GPU 合成的图层时使用，行 402 直接委托 hwcDisplay，方案协商封装在行 407。

- **自测问题**：`setClientTarget` 的 `acquireFence` 表达什么语义？（GPU 合成结果何时可读，HWC 需等它就绪。）

---

## Stage 6：动手验证——把地图落到本机的图层树

- **打开哪个文件**：无需再打开源码，改用设备命令对照 Stage 1–5 的结论。
- **行号区间**：对照 `SurfaceFlinger.cpp` 行 5659（createLayer）、行 2630（composite）、`HWComposer.cpp` 行 395（setClientTarget）。
- **先看什么（带着问题）**：
  1. 打开一个 App 后，`--list` 里是否每个可见窗口都有一个 Layer？
  2. `--timestats` 里的帧时长分布能否对应 Stage 2 行 2733 的 `recordFrameDuration`？
  3. 关屏或静止时，logcat 里能否看到 VSync 关闭相关日志（对应行 2248/4114）？
- **答案要点（读完核对）**：
  1. `adb shell dumpsys SurfaceFlinger --list` 列出图层名，可对应 Stage 4 创建的 Layer。
  2. `adb shell dumpsys SurfaceFlinger --timestats` 是 FrameTimeline 的 dumpsys 出口之一，数据由行 2733 的计时与 `FrameTimeline.cpp:842 setSfPresent` 汇总。
  3. `adb logcat -s SurfaceFlinger` 过滤 `vsync|refresh` 观察开关；看不到时以源码分支为准，不要假设厂商一定打开日志。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant SF as SurfaceFlinger
    participant TL as FrameTimeline
    participant Log as adb logcat
    ADB->>SF: dumpsys SurfaceFlinger --list
    SF->>SF: listLayersLocked 对照 createLayer 行5659
    SF-->>ADB: 图层名列表 对应 Stage4 创建的 Layer
    ADB->>SF: dumpsys SurfaceFlinger --timestats
    SF->>SF: recordFrameDuration 行2733 计时数据
    SF->>TL: FrameTimeline.cpp 行842 setSfPresent 汇总
    TL-->>SF: 帧时长分布
    SF-->>ADB: --timestats 帧分布输出
    ADB->>ADB: dumpsys SurfaceFlinger grep refresh rate vsync
    ADB->>Log: adb logcat -s SurfaceFlinger
    alt 关屏或静止路径
        Log-->>ADB: vsync 关闭相关日志 行2248 行4114
    else 无相关日志
        Log-->>ADB: 以源码分支为准 不假设厂商打开日志
    end
    ADB->>ADB: 对照 composite 行2630 与 setClientTarget 行395
```
**看图要点**：验证图把每条 dumpsys 命令对应到 SF 侧的出口方法与行号，Layer 常驻但静止时没有新 buffer 触发合成。

- **自测问题**：静止画面时 `--list` 里的 Layer 会消失吗？（不会，Layer 仍在，只是没有新 buffer 触发合成。）

```bash
adb shell dumpsys SurfaceFlinger --list
adb shell dumpsys SurfaceFlinger --timestats
adb shell dumpsys SurfaceFlinger | grep -iE "refresh rate|vsync"
adb logcat -s SurfaceFlinger
```

---

## 卡点清单（本基线最容易看漏 / 看错的点）

1. **原专题的「行 2362 onMessageInvalidate」「行 2709/2718 onMessageRefresh」是 MTK MSync 厂商代码**（`SurfaceFlinger.cpp` 行 2360–2364、2706–2721）。全目录 Grep `onMessageRefresh|onMessageInvalidate` 只命中 `SurfaceFlinger.cpp` 与 `mediatek/MSync/MSyncSfApi.*`、`MSyncTester.*`——**本基线不存在 AOSP 同名的 `SurfaceFlinger::onMessageRefresh` 方法**，真正的调度入口是 `MessageQueue.cpp:56/60`。
2. **`scheduleCommit` 整体被 `#ifdef MTK_SF_STYLUS` 包住**（`SurfaceFlinger.cpp` 行 2100–2136），其中还有 `scheduleFrameImmediate` 的触控笔分支。读 AOSP 通用流程时不要把它当成标准实现。
3. **present 不是独立阶段**：本基线在 `composite()` 内部行 2727 调用 `mCompositionEngine->present`。专题的「三阶段」是概念划分。
4. **另有厂商宏改变时间戳与工作时长**：行 2702–2704 `MTK_VDS_EXPECTED_PRESENT_TIME`；`VsyncConfiguration.cpp` 行 139–143 在 `MTK_SF_CTSONGSI_FIX` 下把 `hwc.min.duration` 默认设为 23ms（AOSP 分支为 0）。
5. **Layer 类型优先 `BufferStateLayer`**：行 5673 先尝试它，失败/不满足才走 `createBufferQueueLayer`（行 5742）——别把「一个窗口对应一个 BufferQueueLayer」当硬性结论。
6. **行号可能随厂商分支变化**：本清单行号只对 `源码根目录` 有效；换分支后先 Grep 方法名再对行号。
7. **「SF 负责绘制」是常见误解**：SF 只合成，内容由 App 的 Skia/HWUI/Vulkan 画进 buffer。
8. **`frameTime` 不等于 vsync 时间**：`MessageQueue.cpp:54` 取 `systemTime()`，vsync 的精确时间信息在 `mExpectedVsyncTime`（行 42）里单独传递，混淆会误判帧预算起点。
9. **两路 VSync 是「两条连接、一个时钟」**：`SurfaceFlinger.cpp:4119/4124` 的两个句柄来自同一 `DispSyncSource`（`DispSyncSource.cpp:162/216`），相位差由 `VsyncConfiguration.cpp:119-121` 决定，不是两套硬件信号。

---

## 通关标准

- 能用自己的话讲出主链：**VSync → MessageQueue.handleMessage → commit → composite（内含 present）→ HWC**。
- 能在源码里指出关键分支：`commit` 返回 false 的早退（行 56–58）、两路连接句柄（行 4119/4124）、Layer 类型分流（行 5673/5742）。
- 能回答全部 5 个 Stage 自测问题，并说明「为什么 2362/2709 不能当作 AOSP 主链」。
- 能做一次验证：`adb shell dumpsys SurfaceFlinger --list` 找到自己 App 的 Layer，再 `adb shell dumpsys SurfaceFlinger --timestats` 看帧分布。

---

## 回到专题

- 1.1/1.2 是什么/为什么 → Stage 1、Stage 2
- 1.4 核心类地图与 2.0 架构图 → 本文第 0 节、Stage 3–5
- 2.1 消息循环 / 2.2 三阶段 → Stage 1、Stage 2
- 2.3 与 Choreographer 呼应 / 3.1 总时序 → Stage 3（详见 `03_vsync_sync陪读.md`）
- 5 新手阅读指引第 2–3 步 → Stage 1、Stage 2
- 6 边界说明 / 7 模块关系图 → Stage 5 与卡点清单第 1、4 条

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
