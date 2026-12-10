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
