# 一帧显示的完整旅程 · 源码陪读

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[一帧显示的完整旅程](../02_display_pipeline/一帧显示的完整旅程.md)
> 前置知识：已读完 `01_overview陪读.md`，知道「数据链路 vs 控制链路」；了解 Binder 与 native 方法的基本形态。
> 预计时长：70–90 分钟（五个阶段各一次「打开源码 → 对答案 → 自测」）。
> 源码基线：AOSP 源码根目录（Android 13 / TP1A；`build/make/core/version_defaults.mk` 中 `DEFAULT_PLATFORM_VERSION := TP1A`）。
> 陪读定位：只给读码路线与提问脚本，不重述专题原理。行号来自本次真实 Grep/Read；未核实处一律写方法级描述并标注。

---

## 0. 图 ↔ 源码映射（五阶段各自落在哪个文件）

| 原专题的图 | 对应的真实源码锚点 | 读图时带着的问题 |
|---|---|---|
| 1.4 五阶段总览图 | `WindowState.java:832` → `Choreographer.java:752` → `BufferQueueProducer.cpp:454/882` → `MessageQueue.cpp:56/60` → `HWComposer.cpp:395` | 五个阶段分属几个进程？哪一步跨进程？ |
| 2.1 建窗时序图 | `SurfaceControl.java:105/2983/2844` + `SurfaceFlinger.cpp:5659/5673` | SurfaceControl 是像素还是描述？ |
| 2.2 doFrame flowchart | `Choreographer.java:236/243/266/851/859/870` | 三类回调的顺序在源码里是哪几行？ |
| 2.4 / 3.1 SF 三阶段时序 | `MessageQueue.cpp:51-61` + `SurfaceFlinger.cpp:2343/2630/2727` | 「invalidate 攒批」在哪个数据结构上发生？ |
| 2.5 HWC 上屏 flowchart | `HWComposer.cpp:395-405`、`407` | client target 与 device layer 的分流点在哪？ |
| 3.2 槽位状态图 | `BufferQueueConsumer.cpp:78/442` + `BufferQueueProducer.cpp:454/882/1165` | FREE→DEQUEUED→QUEUED→ACQUIRED→FREE 各由谁触发？ |

**贯穿全程的一句话**：App 按 VSync 画进 buffer、交给队列；SF 按 VSync 把攒下的图层一次合成；HWC 在硬件节拍刷新。下面按这条时间线逐段下钻。

**全景时序图**：
```mermaid
sequenceDiagram
    participant WMS as WindowState.java 行832
    participant SC as SurfaceControl.java 行2983
    participant Chrog as Choreographer.java 行752
    participant BQ as BufferQueue
    participant MQ as MessageQueue.cpp 行39 到 65
    participant SF as SurfaceFlinger.cpp 行2343 2630
    participant HWC as HWComposer.cpp 行395
    participant ADB as adb dumpsys
    WMS->>SC: t.setPosition 行833
    SC->>SF: nativeApplyTransaction 行121
    SF->>SF: createLayer 行5659 优先 createBufferStateLayer 行5673
    SF-->>Chrog: VSync 到达 onVsync 行1244
    Chrog->>Chrog: doFrame 行752 INPUT ANIMATION TRAVERSAL 行851 859 870
    Chrog->>BQ: lockCanvas 行456 对应 Surface lock 行2515
    Chrog->>BQ: dequeueBuffer 行454
    Chrog->>BQ: queueBuffer 行882 交回 release fence
    BQ-->>SF: buffer 入队 不立刻合成
    SF->>MQ: dispatchFrame 行39 置 pending 行40
    MQ->>SF: handleMessage commit 行56
    alt commit 返回 false
        MQ->>SF: 行57 直接 return
    else commit 成功
        MQ->>SF: composite 行60
        SF->>SF: traverseInZOrder 行2662 与 layersWithQueuedFrames 行2666
        SF->>SF: present 行2727 在 composite 内
        SF->>HWC: setClientTarget 行395 或直接传 layer
        HWC->>HWC: getDeviceCompositionChanges 行407
        MQ->>SF: sample 行61
    end
    ADB->>SF: --list 与 --timestats
    SF-->>ADB: 图层与 FrameTimeline 分段 行829 842
```
**看图要点**：五个阶段分属 system_server、App、surfaceflinger 与 HAL 三类进程，queueBuffer 只是入队，真正的合成要等 MessageQueue 的 VSync 调度。

---

## Stage 1：阶段 1——WMS 建窗，SF 才知道有这一层

- **打开哪个文件**：
  - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java` 行 832–833、行 2632
  - `源码根目录\frameworks\base\core\java\android\view\SurfaceControl.java` 行 105、121、132、2844、2879、2983–2985
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp` 行 5659–5673、5742、5778
- **先看什么（带着问题）**：
  1. WMS 侧持有的是画布还是句柄？`mSurfaceControl` 与 `mSurfaceController` 分别是什么角色？
  2. 一次 `setPosition` 从 Java 到 native 经过哪几行？
  3. SF 侧 `createLayer` 优先创建哪类 Layer？
- **答案要点（读完核对）**：
  1. `WindowState.java:832` 判断 `mSurfaceControl != null && isValid()`，行 833 `t.setPosition(mSurfaceControl, ...)`；行 2632 的 `mWinAnimator.mSurfaceController` 是动画器操作同一句柄的入口。**这里没有任何像素**，只有图层描述。
  2. `SurfaceControl.java:2983` `setPosition` → 行 2985 `nativeSetPosition`（声明于行 132）；`apply()` 在行 2844，最终行 2879 `nativeApplyTransaction`（声明于行 121）。一组属性一次 Binder 原子生效。
  3. `SurfaceFlinger.cpp:5659` `createLayer`，行 5673 先试 `createBufferStateLayer`（定义于行 5778）；`createBufferQueueLayer` 定义在行 5742，是另一条路径。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant WMS as WindowState.java
    participant SC as SurfaceControl.java
    participant SF as SurfaceFlinger.cpp
    WMS->>WMS: mSurfaceControl 非空且有效 行832
    WMS->>SC: t.setPosition 行833
    WMS->>SC: 动画器 mSurfaceController 改同一句柄 行2632
    SC->>SC: setPosition 行2983 调 nativeSetPosition 行2985
    SC->>SC: apply 行2844 转 apply boolean 行2879
    SC->>SF: nativeApplyTransaction 声明行121 一次 Binder 原子生效
    SF->>SF: createLayer 行5659
    alt 优先路径
        SF->>SF: createBufferStateLayer 行5673 定义行5778
    else 另一条路径
        SF->>SF: createBufferQueueLayer 行5742
    end
    SF-->>SC: 图层描述更新 不涉及像素
```
**看图要点**：建窗阶段走的全是图层描述通道，WindowState 行 832 到 833 与 SurfaceControl 行 2983 到 2985 一路到 native，SF 的 createLayer 行 5659 再按类型分流。

- **自测问题**：改窗口透明度会产生新的 buffer 吗？（不会；走的是 Transaction 属性通道，与像素数据无关。）

---

## Stage 2：阶段 2——App 绘制，Choreographer 的一帧工作模型

- **打开哪个文件**：
  - `源码根目录\frameworks\base\core\java\android\view\Choreographer.java` 行 163、236、243、266、290、711、752、851、859、870、999、1244
  - `源码根目录\frameworks\base\core\java\android\view\Surface.java` 行 456、484、510
  - `源码根目录\frameworks\native\libs\gui\Surface.cpp` 行 2515、2610
- **先看什么（带着问题）**：
  1. VSync 到达后，消息是怎么变成 `doFrame` 的？
  2. `doFrame` 里三类回调的执行顺序由哪几行保证？
  3. Java 的 `lockCanvas` / `unlockCanvasAndPost` 在 native 侧对应什么？
- **答案要点（读完核对）**：
  1. `FrameDisplayEventReceiver.onVsync` 在行 1244；行 711 `mHandler.obtainMessage(MSG_DO_FRAME)`，`MSG_DO_FRAME` 定义在行 163，分发 case 在行 1216；`doFrame` 定义在行 752。
  2. 行 851 `CALLBACK_INPUT`、行 859/863 `CALLBACK_ANIMATION`、行 870 `CALLBACK_TRAVERSAL`；常量分别在行 236/243/266。先输入、再动画、最后布局绘制——这一帧「反映最新输入」。
  3. `Surface.java:456` `lockCanvas`、行 484 `unlockCanvasAndPost`、行 510 `nativeUnlockCanvasAndPost`；native 侧 `Surface.cpp:2515 Surface::lock` 与行 2610 `Surface::unlockAndPost`（后者内部走 queueBuffer，方法级描述，未逐行展开）。
  4. 行 290 `mFrameIntervalNanos = 1000000000 / getRefreshRate()`；60Hz 即约 16.6ms，这是 Stage 2 的帧预算。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant VSync as VSync 分发
    participant Chrog as Choreographer.java
    participant App as App
    participant Surface as Surface.java
    participant Native as Surface.cpp
    VSync->>Chrog: FrameDisplayEventReceiver onVsync 行1244
    Chrog->>Chrog: obtainMessage MSG_DO_FRAME 行711 常量行163
    Chrog->>Chrog: 分发 case 行1216 进入 doFrame 行752
    Chrog->>Chrog: CALLBACK_INPUT 行851
    Chrog->>Chrog: CALLBACK_ANIMATION 行859 和 行863
    Chrog->>Chrog: CALLBACK_TRAVERSAL 行870
    Note over Chrog: 未注册的回调不执行 常量行236 243 266
    alt 绘制走 Canvas
        App->>Surface: lockCanvas 行456
        Surface->>Native: Surface.cpp lock 行2515
        App->>Surface: unlockCanvasAndPost 行484 调 nativeUnlockCanvasAndPost 行510
        Surface->>Native: unlockAndPost 行2610 内部走 queueBuffer
    else 需要下一帧
        Chrog->>Chrog: scheduleVsyncLocked 行999 订阅下一拍
    end
    Chrog->>Chrog: mFrameIntervalNanos 行290 基于 getRefreshRate 行300
```
**看图要点**：doFrame 行 752 内先 INPUT 行 851、再 ANIMATION 行 859、最后 TRAVERSAL 行 870，不订阅行 999 就收不到下一拍 VSync。

- **自测问题**：不主动 request VSync 会怎样？（收不到 onVsync，不执行 doFrame；行 999 `scheduleVsyncLocked` 是下一帧的订阅入口。）

---

## Stage 3：阶段 3——缓冲流转，生产端与消费端各做什么

- **打开哪个文件**：
  - `源码根目录\frameworks\native\libs\gui\BufferQueueProducer.cpp` 行 94、454、882
  - `源码根目录\frameworks\native\libs\gui\BufferQueueConsumer.cpp` 行 78、442
  - `源码根目录\frameworks\native\libs\gui\Surface.cpp` 行 680、1229
- **先看什么（带着问题）**：
  1. 四个操作分别在哪个文件、哪一行？谁生产、谁消费？
  2. `dequeueBuffer` 返回的 fence 表达什么？
  3. `queueBuffer` 之后 SF 立刻合成了吗？
- **答案要点（读完核对）**：
  1. 生产者：`BufferQueueProducer.cpp:454 dequeueBuffer`、行 882 `queueBuffer`；消费者：`BufferQueueConsumer.cpp:78 acquireBuffer`、行 442 `releaseBuffer`。`Surface.cpp:680/1229` 是 App 侧 ANativeWindow 封装的同名入口。
  2. `Surface.cpp:748` 的 `received null Fence` 告警提示 dequeue 返回 fence 是常态；该 fence 决定「这块 buffer 何时可真正开始写」（专题 04 展开 Fence 语义）。
  3. 没有。`queueBuffer` 只是让 buffer 进入队列；真正合成要等 Stage 4 的 VSync 调度。这也是「一帧延迟」的来源。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App
    participant Prod as BufferQueueProducer.cpp
    participant Cons as BufferQueueConsumer.cpp
    participant Surface as Surface.cpp
    App->>Prod: dequeueBuffer 行454
    Prod-->>App: 返回 slot 与 fence
    App->>Prod: queueBuffer 行882 交回 buffer
    Prod-->>Cons: 入队等待消费
    Cons->>Cons: acquireBuffer 行78 取帧 并等待 fence 就绪
    Cons-->>App: 归还后 releaseBuffer 行442
    Note over Prod: Surface.cpp 680 和 1229 是 ANativeWindow 同名封装
    App->>Surface: lockCanvas 行456 对应 Surface.cpp lock 行2515
    Surface->>Prod: queue 经 unlockAndPost 行2610
    Note over App: queueBuffer 之后不立刻合成 要等 Stage4 的 VSync 调度
```
**看图要点**：dequeueBuffer 行 454 与 queueBuffer 行 882 是生产者操作，acquireBuffer 行 78 与 releaseBuffer 行 442 是消费者操作，另一侧 Surface.cpp 行 680 与 1229 只是同名封装。

- **自测问题**：`acquireBuffer` 属于生产者还是消费者？它之后为什么要 `releaseBuffer`？（消费者；不归还会耗尽槽位，生产者无缓冲可写。）

---

## Stage 4：阶段 4——SF 合成，通知与干活为什么要分两步

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\MessageQueue.cpp` 行 39–65
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp` 行 2343、2630、2662–2670、2727
- **先看什么（带着问题）**：
  1. 「有 buffer 来了」与「该干活了」在源码里是同一步吗？
  2. `commit` 失败时会发生什么？
  3. present 到底在哪一行？
- **答案要点（读完核对）**：
  1. 不是。`MessageQueue.cpp:39-45 dispatchFrame` 只置 pending 标志并暂存 `vsyncId`；行 51–65 `handleMessage` 才是真正处理：行 56 `commit` → 行 60 `composite` → 行 61 `sample`。
  2. `SurfaceFlinger.cpp:2343 commit` 返回 false 时，`MessageQueue.cpp:56-58` 直接 return，本帧不合成。
  3. `SurfaceFlinger.cpp:2727 mCompositionEngine->present(refreshArgs)`，位于 `composite`（行 2630）内部。原专题把 present 单列为阶段是概念划分，读码时记住它仍在 composite 里。
  4. 行 2662–2670 显示本帧收集的图层集合：`layers` 来自 Z 序遍历，`layersWithQueuedFrames` 只含有新帧的层。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App
    participant MQ as MessageQueue.cpp
    participant SF as SurfaceFlinger.cpp
    App->>MQ: queueBuffer 行882 触发通知
    MQ->>MQ: dispatchFrame 行39 只置 pending 行40 暂存 vsyncId
    MQ->>MQ: handleMessage 行51 行54 取 systemTime
    MQ->>SF: commit 行56 调 SurfaceFlinger commit 行2343
    alt commit 返回 false
        MQ->>SF: 行57 到 58 直接 return 本帧不合成
    else commit 成功
        MQ->>SF: composite 行60 调 行2630
        SF->>SF: traverseInZOrder 收集 layers 行2662
        SF->>SF: 收集 layersWithQueuedFrames 行2666
        SF->>SF: present 行2727 在 composite 内
        MQ->>SF: sample 行61
    end
```
**看图要点**：dispatchFrame 行 39 到 45 只负责攒批并通知，commit 行 56 返回 false 时行 57 到 58 早退，否则才在 composite 行 60 内收集层并 present 行 2727。

- **自测问题**：一帧内 App 提交三次 buffer，SF `composite` 几次？（一次；`MessageQueue.cpp:40` 的 pending 标志保证单条消息。）

---

## Stage 5：阶段 5——HWC 上屏，client target 与 device layer 的分流

- **打开哪个文件**：`源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp` 行 395–405、407–412
- **先看什么（带着问题）**：
  1. `setClientTarget` 交给 HAL 的四个参数是什么？
  2. 什么时候不需要 client target？
  3. 合成方案协商的入口叫什么？
- **答案要点（读完核对）**：
  1. 行 395–397：`displayId`、`slot`、`acquireFence`、`target`、`dataspace`；行 402 调用 `hwcDisplay->setClientTarget(slot, target, acquireFence, dataspace)`。
  2. 全部图层都能由硬件叠合（Device 合成）时，SF 传原始 layer，不需要 GPU 合成目标。`setClientTarget` 仅在存在必须 GPU 合成的图层时使用。
  3. 行 407 `getDeviceCompositionChanges(...)` 封装了与 HWC 的方案协商；HWC 内部叠合与刷新时序属 HAL/驱动边界，本陪读不猜测。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HWC as HWComposer.cpp
    participant HAL as HWC HAL
    participant GPU as GPU RenderEngine
    SF->>HWC: setClientTarget displayId slot acquireFence target dataspace 行395
    HWC->>HAL: hwcDisplay setClientTarget slot target acquireFence dataspace 行402
    HAL-->>HWC: 返回结果
    HWC->>HWC: 行403 检查返回值
    alt 全部图层可由硬件叠合 Device 合成
        SF->>HWC: 传原始 layer 不需要 client target
    else 存在必须 GPU 合成的图层
        GPU->>SF: 产出 client target 与 acquireFence
        SF->>HWC: 提交 client target 行395
    end
    SF->>HWC: getDeviceCompositionChanges 行407 封装方案协商
    HWC-->>SF: 返回合成方案
    Note over HWC: 内部叠合与刷新属 HAL 驱动边界 本陪读不猜测
```
**看图要点**：setClientTarget 行 395 只在必须 GPU 合成的图层场景使用，行 402 直接委托 hwcDisplay 并由行 403 检查返回值，方案协商在行 407。

- **自测问题**：`acquireFence` 在这里保护谁？（保护 HWC 读取 client target 的时机，避免读到尚未完成的 GPU 写入。）

---

## Stage 6：串起来验证——一次 dumpsys 走查五阶段

- **打开哪个文件**：不再开源码，用命令对照 Stage 1–5 的锚点。
- **行号区间**：`SurfaceFlinger.cpp:5659`（建层）、`Choreographer.java:752`（绘制）、`BufferQueueProducer.cpp:882`（交回）、`MessageQueue.cpp:56`（合成）、`HWComposer.cpp:395`（上屏）。
- **先看什么（带着问题）**：
  1. 打开 App 滚动列表，`--list` 里窗口 Layer 是否仍在？
  2. `--timestats` 与 `gfxinfo` 的数值变化能否对应「App 段」与「SF 段」？
  3. 合成策略是 client 还是 device？
- **答案要点（读完核对）**：
  1. Layer 常驻，变化的是槽位状态与队列内容，不是 Layer 的创建销毁。
  2. `dumpsys gfxinfo <包名>` 看 App 侧 janky；`dumpsys SurfaceFlinger --timestats` 看 SF 侧分段。分段数据来自 `FrameTimeline.cpp:829/842` 的登记。
  3. `dumpsys SurfaceFlinger | grep -iE "client composition|device composition"` 查看当前策略。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant SF as SurfaceFlinger
    participant TL as FrameTimeline.cpp
    ADB->>SF: dumpsys SurfaceFlinger --list
    SF-->>ADB: 常驻窗口 Layer 名 对应 createLayer 行5659
    ADB->>SF: dumpsys SurfaceFlinger --timestats
    SF->>TL: FrameTimeline.cpp 行829 行842 登记分段
    TL-->>ADB: SF 侧分段数据
    ADB->>ADB: dumpsys gfxinfo 包名 看 App 侧 janky
    ADB->>SF: dumpsys SurfaceFlinger grep client composition 或 device composition
    SF-->>ADB: 当前合成策略
    ADB->>ADB: adb shell atrace gfx view sched freq idle --time 5
    ADB->>SF: dumpsys SurfaceFlinger --layer 窗口名
    Note over ADB: 滚动时观察槽状态随 queueBuffer 流转 对应行882
```
**看图要点**：一次 dumpsys 走查把 --list、--timestats、gfxinfo 分别对应到建层行 5659、FrameTimeline 行 829 与 842 以及 App 侧 janky 统计。

- **自测问题**：滚动时槽状态会变化吗？（会；有 `queueBuffer` 才有流转，静止画面槽状态稳定。）

```bash
adb shell dumpsys SurfaceFlinger --list
adb shell dumpsys SurfaceFlinger --layer <窗口名>
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"
adb shell dumpsys gfxinfo <包名>
adb shell atrace gfx view sched freq idle --time=5
```

---

## 卡点清单（本基线最容易看漏 / 看错的点）

1. **原专题多处把 `SurfaceFlinger.cpp:2709/2718` 当作 `onMessageRefresh`**——实测这两行是 `#ifdef MTK_SF_MSYNC` 内的 `MSyncTester` 与 `mMSyncSfApi->onMessageRefresh`（行 2706–2721），属 MTK 厂商扩展。全目录 Grep 未发现 AOSP 同名方法；**真正调度入口是 `MessageQueue.cpp:56/60`**。
2. **行 2362 同理**：它在 `#ifdef MTK_SF_MSYNC`（行 2360–2364）内，不是标准 invalidate 消息。
3. **present 在 composite 内**（行 2727），不要在不同文件里找独立 `presentDisplay` 调用；HAL 侧的 `presentDisplay` 由 CompositionEngine 经 ComposerHal 间接调用（方法级描述）。
4. **`scheduleCommit` 被 `MTK_SF_STYLUS` 包裹**（行 2100–2136），含触控笔专属 `scheduleFrameImmediate` 分支，不属于通用链路。
5. **两路 VSync 是同一时钟的两条连接**：`SurfaceFlinger.cpp:4119/4124`；相位差机制见 `03_vsync_sync陪读.md`，不要理解为两套信号。
6. **`ViewRootImpl.draw` → Skia/HWUI 光栅化**这一段本次未逐行核实，按方法级描述理解即可：它只决定「画什么进 buffer」，不决定「何时合成」。
7. **Layer 创建优先 `BufferStateLayer`**（行 5673），`BufferQueueLayer`（行 5742）是另一条路径。
8. **`WindowState.java:2632` 的 `mSurfaceController` 与 `mSurfaceControl` 指向同一图层句柄**，动画器通过它改属性，不走 App 绘制。

---

## 通关标准

- 能按时间顺序讲出五阶段，并标出每阶段的**进程归属**（system_server / App / surfaceflinger+HAL）。
- 能在源码里指出关键分支：`MessageQueue.cpp:56-58` 的早退、SurfaceFlinger 建层分流（行 5673/5742）、HWC 的 client target 入口（行 395）。
- 能回答全部 6 个 Stage 自测问题，特别是「queueBuffer 后不会立刻合成」。
- 能用 `dumpsys SurfaceFlinger --list` / `--timestats` 与 `gfxinfo` 把源码里的「App 段」和「SF 段」对上号。

---

## 回到专题

- 1.1/1.2 五阶段与为什么 → Stage 1–5 总览
- 1.4 五阶段总览图 / 3.1 完整时序图 → 本文第 0 节、Stage 6
- 2.1 WMS 建窗 → Stage 1
- 2.2 Choreographer 绘制 → Stage 2
- 2.3 BufferQueue 流转 → Stage 3（详见 `04_buffer_queue陪读.md`）
- 2.4 SF 合成三阶段 → Stage 4
- 2.5 HWC 上屏 → Stage 5
- 5 新手阅读指引第 1–4 步 → Stage 0、Stage 2、Stage 4、Stage 6
- 6 边界说明 / 7 模块关系图 → Stage 5 与卡点清单第 3、5 条

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
