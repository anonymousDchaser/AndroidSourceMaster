# 流畅性与掉帧 Top10 案例（功能 03）

> 导航：[总目录](../../README.md) · [性能调试](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`Choreographer.java`、`Scheduler/MessageQueue.cpp`、`SurfaceFlinger.cpp`、`FrameTimeline/FrameTimeline.cpp`、`HWComposer.cpp`、`HWC2.cpp`、`BufferQueueProducer.cpp`、`BufferQueueConsumer.cpp`。
> 一句话摘要：掉帧不是一个「点」的问题，而是「App 生产 → BufferQueue → SF latch/合成 → HWC present → 面板」这条流水线上某一拍没赶上 deadline；分析时必须用 WinScope 看结构、用 Systrace/Perfetto 看时间线、用 dumpsys/logcat 看状态，三者缺一不可。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

「流畅性」在系统里可以量化成一句话：**每一帧是否在 expected present time 之前完成生产、合成与提交**。只要有一拍超时，就会表现为：

- **jank**：某一帧晚到，画面停顿一拍；
- **掉帧**：连续多拍没新帧，SF 重复合成旧帧；
- **卡顿**：主线程/渲染线程被阻塞，连 jank 都来不及产生；
- **转场不丝滑**：动画/Transition 被打断或丢帧。

本专题用 10 个真实案例，把「现象 → 三工具证据 → 根因 → 处理」串起来。

### 1.2 为什么（Why）——为什么必须三工具联合

1. **WinScope 看「结构」**：窗口层级、Layer、Transaction、Transition、Surface 的父子关系；它回答「谁盖住谁、谁没提交」。
2. **Systrace/Perfetto 看「时间」**：VSync、Choreographer、RenderThread、SF commit/composite、HWC present 的时间线；它回答「哪一拍超了」。
3. **dumpsys/logcat 看「状态」**：buffer 槽位、fence、合成类型、display power、错误码；它回答「为什么超」。

单用任何一个都会误判：WinScope 看到 Layer 在，但不知道它有没有 buffer；Perfetto 看到 SF 慢，但不知道是 App 没 queue 还是 HWC 没 present；dumpsys 看到 fence 没 signal，但不知道是哪条流水线。

### 1.3 怎么做（How）

固定五步：

1. **复现并打标**：记录操作序列、时间点、Surface 名、包名。
2. **抓三份证据**：WinScope（`wm tracing`）、Perfetto/atrace、`dumpsys`/logcat。
3. **对齐时间轴**：用 VSync id / frame timeline token 把 App 帧、SF 帧、HWC present 对齐。
4. **判断责任层**：App、BufferQueue、SF、HWC、显示驱动、系统资源。
5. **修复并复测**：同一操作序列、同一指标，前后对比。

### 1.4 分析流程总图

```mermaid
graph TD
    SYM["用户感知卡顿/掉帧"]
    REPRO["固定操作与时间点"]
    CAP["WinScope 与 Perfetto 与 dumpsys"]
    ALIGN["按 VSync 与 frame token 对齐"]
    LAYER["判断责任层"]
    APP["App 主线程与渲染线程"]
    BQ["BufferQueue 与 fence"]
    SF["SF commit 与 composite"]
    HWC["HWC validate 与 present"]
    SYS["CPU IO 热 与调度"]
    FIX["修复与同口径复测"]
    SYM --> REPRO --> CAP --> ALIGN --> LAYER
    LAYER --> APP
    LAYER --> BQ
    LAYER --> SF
    LAYER --> HWC
    LAYER --> SYS
    APP --> FIX
    BQ --> FIX
    SF --> FIX
    HWC --> FIX
    SYS --> FIX
```

**评述**：这张图的顺序不能反。先抓证据再判断层，避免「一上来就换 HWC」或「一上来就说是 App 卡」。

---

## 2. 核心代码剖析

### 2.1 知识点一：Choreographer 是一帧的「节拍器」

```java
// frameworks/base/core/java/android/view/Choreographer.java 行 752-833（实测，节选）
void doFrame(long frameTimeNanos, int frame, DisplayEventReceiver.VsyncEventData vsyncEventData) {
    // ...
    doCallbacks(Choreographer.CALLBACK_INPUT, frameTimeNanos);       // 输入优先
    doCallbacks(Choreographer.CALLBACK_ANIMATION, frameTimeNanos);   // 动画
    doCallbacks(Choreographer.CALLBACK_INSETS_ANIMATION, frameTimeNanos);
    doCallbacks(Choreographer.CALLBACK_TRAVERSAL, frameTimeNanos);   // measure/layout/draw
    doCallbacks(Choreographer.CALLBACK_COMMIT, frameTimeNanos);      // 提交
}
```

**描述**：VSync 到来后，Choreographer 按固定顺序回调输入、动画、遍历、提交。任何一段超时，都会挤压后面的阶段；`mFrameIntervalNanos`（`:290`）是帧预算（60Hz = 16.6ms）。

**排障用法**：Perfetto 里看 `Choreographer#doFrame` 的 slice 长度；如果 `doFrame` 本身超预算，先查主线程；如果 `doFrame` 很短但 `RenderThread` 长，查 GPU/绘制。

### 2.2 知识点二：SF 的 commit/composite 在 MessageQueue

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/MessageQueue.cpp 行 51-61（实测）
void MessageQueue::Handler::handleMessage(const Message&) {
    mFramePending.store(false);
    const nsecs_t frameTime = systemTime();
    auto& compositor = mQueue.mCompositor;
    if (!compositor.commit(frameTime, mVsyncId, mExpectedVsyncTime)) {   // 行 56
        return;
    }
    compositor.composite(frameTime, mVsyncId);                            // 行 60
    compositor.sample();                                                  // 行 61
}
```

**描述**：VSync 到达后，SF 先 `commit` 应用事务，再 `composite`，再 `sample`。`SurfaceFlinger::composite` 在 `SurfaceFlinger.cpp:2630`，`commitTransactions` 在 `:3226`。

**本基线校正**：`SurfaceFlinger.cpp:2362` 是 MTK `MSYNC` 钩子，不是 AOSP 帧循环入口；不要在这里下结论。

### 2.3 知识点三：BufferQueue 的背压与槽位

```cpp
// frameworks/native/libs/gui/BufferQueueProducer.cpp 行 454 / 882（实测）
status_t BufferQueueProducer::dequeueBuffer(int* outSlot, sp<android::Fence>* outFence, ...);
status_t BufferQueueProducer::queueBuffer(int slot, const QueueBufferInput& input, ...);
// frameworks/native/libs/gui/BufferQueueConsumer.cpp 行 78 / 442（实测）
status_t BufferQueueConsumer::acquireBuffer(BufferItem* outBuffer, nsecs_t expectedPresentTime);
status_t BufferQueueConsumer::releaseBuffer(int slot, uint64_t frameNumber, ...);
```

**描述**：生产者 `dequeue` 拿空槽 → 填内容 → `queue`；消费者 `acquire` → 用完 `release`。槽位有限，消费者不 release，生产者就会卡在 `dequeue`。

**排障用法**：如果 Perfetto 显示 App 的 `dequeueBuffer` 很长，先看 SF 是否 latch/release；如果 SF 也卡在 `acquireBuffer`，看 HWC present/fence。

### 2.4 知识点四：HWC 的 validate/present 决定「硬件能不能合」

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 543 / 417（实测）
auto intError = mComposer.validateDisplay(mId, expectedPresentTime, &numTypes, &numRequests); // 行 543
auto intError = mComposer.presentDisplay(mId, &presentFenceFd);                               // 行 417
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 516（实测）
status_t HWComposer::presentAndGetReleaseFences(...);
```

**描述**：`validateDisplay` 让 HWC 决定哪些 layer 走 device 合成、哪些回退 client；`presentDisplay` 提交并返回 present fence；`presentAndGetReleaseFences` 收集 release fence。

**排障用法**：如果 `dumpsys SurfaceFlinger` 显示大量 CLIENT 合成，且 GPU 时间高，说明 HWC 拒绝；查 layer 数量、格式、缩放、secure、plane 数量。

### 2.5 知识点五：FrameTimeline 把「一帧」拆成可比较的段

`frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp` 记录每帧的 `frame timeline token`、expected present time、actual present time、jank type。Perfetto 里可以直接看 `FrameTimeline` 轨道，把 App 的 `doFrame`、SF 的 `composite`、HWC 的 `present` 对齐到同一个 token。

**排障用法**：先看 jank type：
- `AppDeadlineMissed`：App 没按时生产；
- `SurfaceFlingerDeadlineMissed`：SF 合成慢；
- `DisplayDeadlineMissed`：HWC/显示链路慢；
- `PredictionError`：VSync 预测偏差。

### 2.6 知识点六：动画打断依赖 Transition 状态机

```java
// frameworks/base/services/core/java/com/android/server/wm/TransitionController.java 行 59-122（实测）
class TransitionController {
    private final ArrayList<Transition> mPlayingTransitions = new ArrayList<>(); // 行 90
    Transition createTransition(int type) { return createTransition(type, 0); }  // 行 122
}
// frameworks/base/services/core/java/com/android/server/wm/Transition.java 行 100-641（实测）
class Transition extends Binder implements BLASTSyncEngine.TransactionReadyListener { // 行 100
    private @TransitionState int mState = STATE_PENDING;                                // 行 184
    void finishTransition() { ... }                                                     // 行 481
    void abort() { ... }                                                                // 行 619
    public void onTransactionReady(int syncId, SurfaceControl.Transaction transaction) { ... } // 行 641
}
```

**描述**：新动画到来时，`TransitionController` 会把新 Transition 放进 `mPlayingTransitions`；旧 Transition 可能被 finish 或 abort。打断不丝滑，通常是旧 Transition 没正确收尾/新 Transition 没等到 transaction ready。

**排障用法**：WinScope 的 Transition 轨道看 `mState`（PENDING/COLLECTING/STARTED/PLAYING/ABORT）；Perfetto 看 `Transition` slice 与 `SurfaceControl` transaction 的提交时间。

### 2.7 知识点七：三工具取证的先后顺序与产物

| 顺序 | 工具 | 抓什么 | 产物 | 回答的问题 |
|---|---|---|---|---|
| 1 | dumpsys/logcat | 当前状态、错误码、buffer 槽位 | 文本快照 | 有没有明显异常 |
| 2 | WinScope | 窗口/Layer/Transaction/Transition 结构 | `wm_trace.winscope` | 谁盖住谁、谁没提交 |
| 3 | Perfetto/atrace | VSync、doFrame、queue、composite、present 时间线 | `perfetto-trace` | 哪一拍超了 |
| 4 | 复查 dumpsys | 修复前后同口径 | 对比表 | 是否真的好了 |

**为什么要先 dumpsys 再抓 trace**：dumpsys 几秒就能排除「display 关了/窗口没加/buffer 为空」这类结构性问题；否则抓了 10 秒 trace 才发现 Layer 根本不存在，浪费时间。

### 2.8 知识点八：常见 jank 类型判定表

| jank 类型 | 典型证据 | 第一嫌疑 | 处理方向 |
|---|---|---|---|
| AppDeadlineMissed | `Choreographer#doFrame` 超预算 | 主线程/布局/IO | 异步、减少层级、避免主线程阻塞 |
| SurfaceFlingerDeadlineMissed | `composite` 超预算 | Layer 过多、GPU 合成 | 减少 Layer、查 HWC 回退 |
| DisplayDeadlineMissed | `presentDisplay` 超预算 | HWC/面板/DSI | 查 HWC 日志、present fence |
| PredictionError | VSync 预测偏差 | 帧率切换、ARR | 稳定帧率、检查 VSync 配置 |
| BufferStuffing | `dequeueBuffer` 等待 | 槽位耗尽/消费者慢 | 查 release、降低生产速率 |

---

## 3. 执行流程与分析决策（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as App 主线程与渲染线程
    participant BQ as BufferQueue
    participant SF as SurfaceFlinger
    participant HWC as HWC
    participant PANEL as 面板
    APP->>BQ: dequeue 与绘制 与 queue
    BQ-->>SF: acquireBuffer 与 release fence
    SF->>SF: commit 与 composite
    SF->>HWC: validate 与 present
    HWC-->>PANEL: present fence 与扫描
    PANEL-->>APP: VSync 下一拍
    Note over APP,SF: 任何一段超过 expected present time 即 jank
```

**读法**：把 Perfetto 的 `Choreographer#doFrame`、`DrawFrame`、`queueBuffer`、`composite`、`presentDisplay` 五段对齐到同一 VSync；哪段最长，责任层就在哪。

---

## 4. 典型故障 Top 10 与排查答案

### Q1. 列表滑动掉帧，怎么判断是 App 还是 SF？
**常考厂商**：小米 / OPPO / 字节
**考点**：掉帧归因
**答案**：
- WinScope：看目标 Layer 是否每帧都有新 buffer、Transaction 是否连续。
- Perfetto：`Choreographer#doFrame` 与 `RenderThread` 是否超 16.6ms；`queueBuffer` 是否规律。
- dumpsys：`dumpsys gfxinfo <包名> framestats` 看 App 帧耗时；`dumpsys SurfaceFlinger --latency <Surface>` 看 present 间隔。
- 根因：`doFrame` 长 → App 主线程；`RenderThread` 长 → GPU/绘制；两者都短但 present 间隔大 → SF/HWC。
- 处理：App 侧减少布局/绘制、避免主线程 IO；系统侧查合成回退与 VSync。
- 验证：同列表同速度，jank 率与 P90 帧耗时下降。

### Q2. 转场动画卡顿，WinScope 和 Perfetto 各看什么？
**常考厂商**：华为 / 荣耀
**考点**：Transition 与动画
**答案**：
- WinScope：看 Transition 轨道、参与窗口、`mState`、Transaction 提交顺序。
- Perfetto：看 `Transition` slice、`SurfaceControl` transaction、`applyTransaction`、SF commit/composite。
- dumpsys：`dumpsys window` 看窗口可见性；`dumpsys SurfaceFlinger` 看 Layer 与合成类型。
- 根因：动画期间每帧新建 Layer/频繁改层级、Transaction 等待、HWC 回退。
- 处理：复用 Layer、减少事务、避免动画期间 relayout；必要时预创建。
- 验证：转场 P90 帧耗时与 jank 数。

### Q3. 快速返回/多任务切换时动画被打断，为什么不丝滑？
**常考厂商**：OPPO / vivo
**考点**：Transition 打断
**答案**：
- WinScope：看旧 Transition 是否 `ABORT`、新 Transition 是否从头开始、窗口是否闪回。
- Perfetto：看 `Transition.finishTransition`/`abort` 与 `onTransactionReady` 的时间差。
- dumpsys：`dumpsys window` 看窗口是否短暂不可见；`dumpsys activity transitions` 看队列。
- 根因：旧动画未收尾、新动画等待 transaction ready、窗口可见性抖动。
- 处理：保证 `finishTransition`/`abort` 路径清理；避免在动画中销毁/重建 Surface。
- 验证：连续快速返回 20 次，无闪黑/闪白。

### Q4. 冷启动首帧慢，怎么拆？
**常考厂商**：字节 / 美团
**考点**：启动到首帧
**答案**：
- Perfetto：看 `bindApplication`、`ActivityStart`、`Choreographer#doFrame`、`DrawFrame`、`queueBuffer`、`composite`。
- WinScope：看 starting window 是否及时移除、目标窗口是否 ready。
- dumpsys：`dumpsys activity start-info`/`dumpsys gfxinfo` 看启动耗时。
- 根因：Application 初始化、布局层级过深、首帧解码/网络、PKMS 扫描/dexopt。
- 处理：延迟初始化、异步布局、预加载、减少首屏 View 数。
- 验证：`am start -W` 与首帧时间。

### Q5. 点击有反馈但画面慢半拍，输入延迟怎么定位？
**常考厂商**：游戏厂 / 车厂
**考点**：input → render → present
**答案**：
- Perfetto：`InputDispatcher` → `deliverInputEvent` → `Choreographer#doFrame` → `queueBuffer` → `composite` → `present`。
- WinScope：看焦点窗口与 InputChannel 是否正确。
- dumpsys：`dumpsys input` 看 dispatch 时间；`dumpsys SurfaceFlinger --latency` 看 present。
- 根因：输入线程排队、主线程忙、动画延迟、VSync 相位。
- 处理：减少主线程阻塞、提高输入优先级、避免点击后等网络再刷新。
- 验证：input-to-present 的 P90 延迟。

### Q6. GPU 合成回退导致掉帧，怎么证明？
**常考厂商**：MTK / 高通
**考点**：合成策略
**答案**：
- dumpsys：`dumpsys SurfaceFlinger` 看 composition type（DEVICE/CLIENT）；`--timestats` 看 GPU 时间。
- Perfetto：看 `GPU completion`、`RenderEngine`、`composite` 时长。
- WinScope：看 Layer 数、格式、缩放、secure 属性。
- 根因：plane 不足、格式不支持、缩放超限、secure/DRM。
- 处理：减少 Layer、合并/裁剪、避免动画期间改格式；必要时调整 HWC 能力。
- 验证：CLIENT 层数下降、GPU 时间下降、jank 下降。

### Q7. VSync 相位/帧率切换导致周期性卡顿？
**常考厂商**：游戏厂 / 车厂
**考点**：VSync 与 Scheduler
**答案**：
- dumpsys：`dumpsys SurfaceFlinger` 看 vsync period、config、phase。
- Perfetto：看 VSync 与 `composite` 的对齐、`FrameTimeline` 的 prediction error。
- WinScope：看帧率切换时 Layer 的 frame rate。
- 根因：App/SF 相位偏移、VRR/ARR 切换、多屏 VSync 不同。
- 处理：统一帧率、避免频繁切 mode、检查 `VsyncConfiguration`。
- 验证：切换场景下 jank 周期性消失。

### Q8. 三缓冲/背压导致「越滑越卡」？
**常考厂商**：字节 / 车厂
**考点**：BufferQueue 槽位
**答案**：
- dumpsys：`dumpsys SurfaceFlinger` 看 buffer 状态、槽位占用。
- Perfetto：看 `dequeueBuffer` 等待、`queueBuffer` 间隔、`acquireBuffer`/`releaseBuffer`。
- WinScope：看 Layer 是否持续有 buffer。
- 根因：消费者 release 慢、生产者过快、槽位耗尽。
- 处理：降低生产速率、及时 release、避免多次 queue。
- 验证：`dequeueBuffer` 等待时间下降。

### Q9. 后台任务抢 CPU/IO，前台掉帧？
**常考厂商**：车厂 / 方案商
**考点**：系统资源
**答案**：
- Perfetto：看 CPU 频率、runqueue、`sched_switch`、IO 等待；前台线程是否被挤。
- dumpsys：`dumpsys cpuinfo`、`dumpsys meminfo`、`dumpsys activity processes`。
- WinScope：看前台 Layer 是否仍按时 queue（排除 App 自身）。
- 根因：后台编译/扫描/下载/日志刷屏、CPU 热降频。
- 处理：限制后台、调整 cgroup/优先级、降低日志。
- 验证：前台 jank 与 CPU 占用同步下降。

### Q10. 热降频/功耗墙导致长时间使用后卡顿？
**常考厂商**：手机厂 / 车厂
**考点**：热与功耗
**答案**：
- Perfetto：看 CPU/GPU 频率、温度 counter（若有）、帧耗时随时间变化。
- dumpsys：`dumpsys thermalservice`、`dumpsys power`。
- WinScope：看 Layer 是否仍按时提交（排除 App 逻辑）。
- 根因：持续高负载、HWC 回退、屏幕亮度、充电。
- 处理：降帧率/分辨率、减少 GPU 合成、优化算法、散热策略。
- 验证：30 分钟压测后 jank 曲线。

---

## 5. 新手阅读指引

#### 第 1 步：先建立「一帧」的时间轴
- **读什么**：本文 1.1、2.1、2.2；`sf/02_display_pipeline`。
- **为什么读**：不知道 deadline 就无法判断谁慢。
- **答案要点**：VSync → Choreographer → queue → SF commit/composite → HWC present。
- **自测问题**：`doFrame` 很短但画面还是卡，可能卡在哪？

#### 第 2 步：学会抓三份证据
- **读什么**：`perf_debug/02_tools`、本文第 3 章。
- **为什么读**：没有证据的优化都是猜。
- **答案要点**：WinScope 结构、Perfetto 时间、dumpsys 状态。
- **自测问题**：WinScope 里 Layer 存在，能说明它有新帧吗？

#### 第 3 步：按案例练手
- **读什么**：本文 Q1-Q10。
- **为什么读**：每个案例都是一条完整的证据链。
- **答案要点**：先分层、再定位、最后同口径复测。
- **自测问题**：Q6 里如何证明是 HWC 回退而不是 App 慢？

#### 动手验证
```bash
adb shell wm tracing start
adb shell atrace -t 10 -b 8192 gfx view wm am sched freq idle binder_driver
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell dumpsys gfxinfo <包名> framestats
adb shell wm tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope
```

---

## 6. 边界说明

**深入分析**：
- Choreographer/SF/HWC/BufferQueue/FrameTimeline 的时间线与状态。

**简要说明**：
- GPU 驱动内部、面板时序、厂商 HWC 实现只讲观测点，不展开厂商代码。
- 热/功耗策略与具体 SoC 相关，文中给通用方法。

**明确不做**：
- 不把某个案例的根因套到所有项目；必须用同设备同操作复测。
- 不编造性能数字；所有指标以实测为准。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    APP["App 主线程与 RenderThread"]
    CH["Choreographer"]
    BQ["BufferQueue"]
    SF["SurfaceFlinger"]
    HWC["HWC"]
    PANEL["面板"]
    SYS["CPU GPU 热 与调度"]
    APP --> CH --> BQ --> SF --> HWC --> PANEL
    SYS -.-> APP
    SYS -.-> SF
    SYS -.-> HWC
```

| 关联模块 | 交互点 | 关键类/文件 | 处理业务 |
|---|---|---|---|
| App | doFrame、绘制、queue | `Choreographer.java`、`ViewRootImpl` | 生产帧 |
| BufferQueue | 槽位、fence | `BufferQueueProducer/Consumer.cpp` | 帧传递与背压 |
| SF | commit/composite | `MessageQueue.cpp`、`SurfaceFlinger.cpp` | 合成 |
| HWC | validate/present | `HWC2.cpp`、`HWComposer.cpp` | 硬件合成与上屏 |
| 系统资源 | CPU/GPU/热 | `sched`、`thermalservice` | 影响所有层 |

---

## 8. 教学专家补充

### 8.1 易错点

1. **把「SF 重复合成」当成 SF 掉帧**：App 没 queue 新帧时，SF 只能重复旧帧。
2. **只看 `doFrame`**：RenderThread、GPU、HWC 都可能慢。
3. **不看 expected present time**：同样 16ms，早到和晚到意义不同。
4. **在动画中看层级**：动画期间层级会临时变化，动画结束后再看。

### 8.2 调试入口

```bash
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell dumpsys SurfaceFlinger --timestats
adb shell dumpsys gfxinfo <包名> framestats
adb shell wm tracing start / stop
adb shell wm logging enable-text WM_DEBUG_STARTING_WINDOW
```

### 8.3 版本差异

Android 14/15/16 的 ARR/FrameTargeter、HWC composer3、16KB 等变化见 `sf/10_version_diff` 与 `hwc/10_version_diff`；工具命令与 trace tag 以目标版本为准。

### 8.4 指标口径（复测必须一致）

| 指标 | 口径 | 工具 | 注意 |
|---|---|---|---|
| jank 率 | jank 帧 / 总帧 | FrameTimeline、gfxinfo | 同场景同分辨率 |
| P90 帧耗时 | 90% 帧不超过的耗时 | gfxinfo framestats | 不要只看平均 |
| input-to-present | 输入到上屏 | Perfetto | 含排队与合成 |
| dropped frames | SF 重复合成次数 | `--latency` | 区分 App/SF |
| GPU 时间 | RenderEngine/GPU completion | Perfetto | 与 CLIENT 合成关联 |

### 8.5 面试陷阱

- **陷阱**：「掉帧就是 SF 的锅」。正确回答：先用 FrameTimeline 分 App/SF/Display。
- **陷阱**：「三缓冲一定更流畅」。正确回答：三缓冲增加延迟，背压时也会卡。
- **高分思路**：先讲一帧时间轴，再讲三工具证据，最后讲同口径复测。

### 8.6 一句话总结

掉帧分析 = **时间轴对齐 + 责任层判断 + 同口径复测**。没有时间轴的优化是猜测，没有复测的修复是自我安慰。

### 8.7 延伸阅读

- 工具命令与 WinScope 用法：`perf_debug/02_tools`。
- 显示异常案例：`perf_debug/04_display_cases`。
- 名词解释：`perf_debug/05_glossary`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 本节不新增案例，而是把「看过 10 个案例」变成「能独立判责」：先用最近发展区（ZPD）定位缺的脚手架，再做费曼三轮——第 1 轮讲给门外汉、第 2 轮讲给同事扛追问、第 3 轮讲给面试官并迁移到新场景。每轮都要能落到「源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 屏幕按 VSync 刷新；App 画、SF 合、HWC 送屏；掉帧就是某拍没赶上 | 不看本文能说出「一帧从生产到上屏要过哪几段」 | 答不出先补 1.1 与 `sf/02_display_pipeline` |
| 最近发展区（借力可学会） | `Choreographer#doFrame` 的固定回调顺序、SF `commit`/`composite`/`sample`、BufferQueue 四步与背压、HWC `validateDisplay`/`presentDisplay`、FrameTimeline 的 jank 类型、`Transition` 打断状态机、三工具取证顺序、指标口径 | 借 2.1-2.8 的源码锚点与第 3 章时间轴，能对任意一帧标出五段耗时并判断责任层 | 先看 2.1/2.2 → 合上文档口述「一帧五段」→ 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | GPU 驱动内部、面板时序、厂商 HWC 实现、具体 SoC 的热与功耗策略 | 知道它们是观测点之外的边界即可 | 读第 6 章边界说明；后续看 `hwc/` 与 `sf/10_version_diff` |

**先行组织者（读前 30 秒）**：把一帧想成一条流水线：App 主线程按 `Choreographer#doFrame` 的节拍依次跑输入、动画、遍历、提交；画好的帧经 `queueBuffer` 交给 SF；SF 在 VSync 到达时先 `commit` 再 `composite`；HWC 用 `validateDisplay` 决定谁来合、`presentDisplay` 送出。任何一段超过 `expected present time`，FrameTimeline 就把它记成一次 jank。

**本专题 3 个源码锚点（记住这 3 处，判责就有依据）**：
1. `Choreographer.java:752-833` 的 `doFrame`：按 `CALLBACK_INPUT` → `CALLBACK_ANIMATION` → `CALLBACK_TRAVERSAL` → `CALLBACK_COMMIT` 顺序回调；`:290` 的 `mFrameIntervalNanos` 是帧预算。
2. `Scheduler/MessageQueue.cpp:51-61`：`commit`（行 56）→ `composite`（行 60）→ `sample`（行 61），这是 SF 每拍的主循环。
3. `HWC2.cpp:543` / `:417`：`validateDisplay` 决定 device/client 合成，`presentDisplay` 提交并返回 present fence。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `BufferQueue`、`FrameTimeline`、`fence` 这些词，把「为什么会掉帧、怎么知道是谁慢」讲明白。

**我的 30 秒人话版**：
> 屏幕每 16.6 毫秒就要换一张图（60Hz）。一张图要先由 App 画好、交给系统仓库暂存、再由合成器拼成整屏、最后送进屏幕。这几步是一条流水线，哪一步慢过了节拍，屏幕就只好把上一张再显示一次，看起来就是卡一下。判断谁慢，要看同一拍里每一段用了多久：App 画图那段长了就是 App 的锅，拼合那段长了就是合成器的锅，送屏那段长了就是显示链路的锅。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| App 一拍里到底按什么顺序干活 | `Choreographer.java:752-833` 的 `doFrame` 依次回调 `CALLBACK_INPUT`、`CALLBACK_ANIMATION`、`CALLBACK_TRAVERSAL`、`CALLBACK_COMMIT` | 任何一段超时都会挤压后面的阶段，先看 `doFrame` 内部切片 |
| 仓库为什么会卡住 App | `BufferQueueProducer.cpp:454/882` 的 `dequeueBuffer`/`queueBuffer` 与 `BufferQueueConsumer.cpp:78/442` 的 `acquireBuffer`/`releaseBuffer`（2.3 节） | 槽位有限，消费者不 release，生产者就卡在 `dequeueBuffer` |
| 怎么区分 App 慢、合成慢还是显示慢 | `FrameTimeline/FrameTimeline.cpp` 记录每帧的 token 与 jank type：`AppDeadlineMissed`/`SurfaceFlingerDeadlineMissed`/`DisplayDeadlineMissed`（2.5 节） | 先看 jank 类型，再回到对应的线程切片 |

**本轮过关标准**：合上文档，能用「流水线五段」讲清 App → 仓库 → 合成 → 送屏，并说出「为什么 SF 重复合成不一定是 SF 的错」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：只看 `doFrame` 超过 16.6ms，就能说是 App 的锅吗？
   - **答**：不一定。`doFrame` 包含 input/animation/traversal/commit，要展开看内部是哪段长；如果长在 `onBind`/布局/IO 才是 App 主线程，如果短但 RenderThread `DrawFrame` 长，则查 GPU/绘制。
   - **源码证据**：`Choreographer.java:752-833`（2.1 节）、Q1、8.1 节易错点 2。
2. **追问**：SF 的 `composite` 在 `SurfaceFlinger.cpp:2630`，`MessageQueue.cpp:57-61` 的行循环怎么配合？本基线里 `SurfaceFlinger.cpp:2362` 能当帧循环入口吗？
   - **答**：不能。`MessageQueue::Handler::handleMessage` 先在行 56 调 `commit`，行 60 调 `composite`，行 61 调 `sample`；`SurfaceFlinger.cpp:2362` 是 MTK 的 `MSYNC` 钩子，不是 AOSP 帧循环入口，不要在这里下结论。
   - **源码证据**：`Scheduler/MessageQueue.cpp:51-61`、`SurfaceFlinger.cpp:2630`、`:3226`、2.2 节「本基线校正」。
3. **追问**：怎么证明是 HWC 回退 client 合成导致的掉帧？
   - **答**：`dumpsys SurfaceFlinger` 看 composition type（DEVICE/CLIENT）与 `--timestats` 的 GPU 时间；Perfetto 看 `GPU completion`/`RenderEngine`/`composite`；WinScope 看 Layer 的数量、格式、缩放、secure。根因是 plane 不足、格式不支持、缩放超限或 secure/DRM。
   - **源码证据**：`HWC2.cpp:543` 的 `validateDisplay`、`HWC2.cpp:417` 的 `presentDisplay`、`HWComposer.cpp:516` 的 `presentAndGetReleaseFences`、2.4 节、Q6。
4. **追问**：三缓冲/背压为什么会出现「越滑越卡」？
   - **答**：生产者过快或消费者 `release` 慢，槽位耗尽后 `dequeueBuffer` 阻塞，App 主线程被卡在取槽上；要用 `dumpsys SurfaceFlinger` 看槽位、Perfetto 看 `dequeueBuffer` 等待与 `acquireBuffer`/`releaseBuffer`。
   - **源码证据**：`BufferQueueProducer.cpp:454/882`、`BufferQueueConsumer.cpp:78/442`、2.3 节、Q8。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「掉帧就是 SF 的锅」→ 错。先用 FrameTimeline 分 App/SF/Display；App 没 queue 新帧时 SF 只能重复合成旧帧（8.1、8.5）。
- **反例 2**：「三缓冲一定更流畅」→ 错。三缓冲增加延迟，背压时也会卡（8.5 节面试陷阱、Q8）。
- **反例 3**：「同样 16ms 的帧耗时，早到和晚到一样」→ 错。要对照 `expected present time` 看是否赶在 deadline 前（8.1 节易错点 3）。
- **反例 4**：「在动画播放中看层级就能判断层级错乱」→ 错。动画期间层级会临时变化，应在动画结束后再看（8.1 节易错点 4）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `doFrame` 到 `present` 的五段（`doFrame`、`DrawFrame`、`queueBuffer`、`composite`、`presentDisplay`）→ 回看第 3 章读法、2.1-2.5。
2. 把 `FrameTimeline` 的四种 jank type 与责任层对应错 → 回看 2.5、2.8。
3. 复测时换了场景或口径还说「好了」→ 回看 8.4 指标口径表与第 1.3 节第 5 步。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一判责框架迁移到「转场卡顿」或「冷启动首帧慢」等新场景。

**三句话压缩版**：
1. **是什么**：流畅性就是每一帧在 `expected present time` 前完成「App 生产 → `queueBuffer` → SF `commit`/`composite` → HWC `presentDisplay`」；任何一拍超时即 jank。
2. **怎么走**：VSync 到来 → `Choreographer#doFrame`（`Choreographer.java:752-833`）→ `DrawFrame` → `queueBuffer` → SF 在 `MessageQueue.cpp:56/60` 先 `commit` 后 `composite` → HWC `validateDisplay`/`presentDisplay` → 面板；`FrameTimeline` 用 token 把各段对齐并判 jank type。
3. **为什么/边界**：责任层由 jank type 与最长 slice 决定；GPU 驱动、面板时序、厂商 HWC 属观测边界；修复必须同口径复测（8.4 指标口径）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 从左到右画五个方框：`App main`（内含 `doFrame` 的 INPUT/ANIMATION/TRAVERSAL/COMMIT 分段）→ `BufferQueue`（画 `dequeue 454`/`queue 882` 与 `acquire 78`/`release 442`）→ `SF`（`MessageQueue` 的 `commit 56` → `composite 60` → `sample 61`）→ `HWC`（`validateDisplay 543` → `presentDisplay 417`）→ `Panel`；在整条线上方画一条 VSync 节拍线，在任一超时处画红色竖线标出对应 jank type。

**迁移题（换场景仍用同一框架）**：
- 问题：快速返回时转场动画被打断、卡顿，如何沿用同一判责框架？
- 参考思路：同——仍按「App 生产 / BufferQueue / SF / HWC / 系统资源」分层，用 WinScope 看 Transition 状态（`mState`）、Perfetto 看 `Transition` slice 与 App 主线程、dumpsys 看窗口可见性与 `dumpsys activity transitions`；不同——这里多了一层「旧动画是否 `abort`、新动画是否等 `onTransactionReady`」的判定，见 2.6 节 `Transition.java:481/619/641`。
- **参考思路的正确性提示**：`TransitionController.java:90` 的 `mPlayingTransitions` 与 `Transition.java:184` 的 `mState` 是本文引用的锚点；具体 merge/finish 行为以目标版本源码为准（8.3 节版本差异）。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「一帧五段」时间轴并标出 `doFrame`、`DrawFrame`、`composite`、`presentDisplay` 对应的源码位置与关键行。
2. 解释 `AppDeadlineMissed`/`SurfaceFlingerDeadlineMissed`/`DisplayDeadlineMissed` 各自的第一嫌疑与下一步取命令，并说出一种容易误判的情况。
3. 给定「列表滑动掉帧」，按第 1.3 节五步写出取证顺序与「同口径复测」要固定的指标（jank 率、P90 帧耗时、dropped frames）。

**回到原文补课路径**：
- 一帧时间轴与核心代码：回看 2.1-2.5、第 3 章读法。
- 打断与 Transition：回看 2.6、Q3。
- 三工具取证：回看 2.7、第 5 章与 `perf_debug/02_tools`。
- 案例与口径：回看第 4 章 Q1-Q10、8.4 指标口径表、8.5 面试陷阱。
