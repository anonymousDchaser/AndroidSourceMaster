# Demo 08：输入延迟优化（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/10_latency_perf` 输入延迟与性能分析 ｜ 相关：`ims/demos/05_input_anr`、`sf/` 合成链路
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`native/services/inputflinger/reader/EventHub.cpp`、`.../dispatcher/InputDispatcher.cpp`、`.../LatencyTracker.cpp`、`.../LatencyAggregator.cpp`、`.../InputEventTimeline.cpp`、`base/core/java/android/view/ViewRootImpl.java`、`.../Choreographer.java`、`.../FrameMetrics.java`、`native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp`
> 一句话摘要：**「输入延迟」不是一个数，是七段之和**，而且这七段里只有两段归输入子系统管。系统已经把七段埋点做完了（`LatencyTracker` + `LatencyAggregator`），真正难的是**先把「卡在哪一段」测出来**——用 `input tap` 注入测不到、只看平均值看不出、改触摸采样率常常白改。本篇给出可回退的采集/阈值开关与逐段优化清单，并把 60Hz 下的理论下限算清楚。

---

## 一、场景与需求

### 1.1 车机 / DVR：延迟是「手感」，也是「安全」

| 场景 | 现象 | 真实诉求 |
|---|---|---|
| 中控屏点空调 | 手指抬起后按钮才变色 | 触摸到上屏 P95 ≤ 80ms |
| 倒车影像上叠加轨迹线拖动 | 拖动滞后于手指 1~2 指宽 | 拖动跟手，MOVE 段 P95 ≤ 60ms |
| DVR 录像同时导航 | 整体变卡，点击像「粘住」 | 能定位是编码抢占 CPU 还是 App 主线程阻塞 |
| 方向盘按键切歌 | 按键与触摸混用，偶发「没反应」 | 区分「事件没送到」与「送到但没画」 |

车机的特殊性：**DVR 编码、倒车影像、CAN 总线服务会和 UI 抢 CPU**，所以「同一台设备在不同工况下延迟完全不同」是常态，单次数值没有意义，必须按分位数与工况统计。

### 1.2 手机：游戏与高频交互

| 诉求 | 谁在意 | 关心什么 |
|---|---|---|
| 游戏触控跟手 | 游戏/电竞 | MOVE 端到端、采样率与 vsync 相位 |
| 滑动列表 | 所有 App | `CONSUME_TO_FINISH` 与 `CONSUME_TO_GPU_COMPLETE` 的差异 |

手机与车机的差别在于**帧率**：120Hz 下 vsync 周期 8.3ms，两帧就是 16.7ms，同样的 CPU 抖动在 60Hz 上被「藏」进一帧里，在 120Hz 上就露出来了。

### 1.3 痛点：延迟优化的五个常见错误

| 错误做法 | 为什么错 | 后果 |
|---|---|---|
| 用 `adb shell input tap` 测延迟 | 注入事件 `isSynthesized()` 为真，被统计闸门排除（`InputDispatcher.cpp` 行 417-419） | 曲线永远是 0，或只测到 App 侧一段 |
| 只看平均延迟 | 延迟分布长尾，平均掩盖卡顿 | 优化了不痛的地方 |
| 先改触摸采样率 | 采样只占七段里的 ①，且通常 1~8ms | 改了没感知，还增加功耗 |
| 把掉帧当延迟 | 掉帧是「这一帧没上屏」，不是「事件慢」 | 改错模块（该查 SF/HWC 却改 input） |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| L1 | 端到端 P50 | `END_TO_END` 中位数（60Hz 中控） | ≤ 55ms |
| L2 | 端到端 P95 | 同上 | ≤ 80ms |
| L3 | 输入排队段 | `READ_TO_DELIVER` P95 | ≤ 3ms |
| L4 | App 消费段 | `DELIVER_TO_CONSUME` P95 | ≤ 8ms |
| L5 | 合成呈现段 | `GPU_COMPLETE_TO_PRESENT` P95 | ≤ 20ms |
| L6 | 慢事件占比 | `END_TO_END > 200ms` 的事件数 / 总事件数 | ≤ 0.5% |
| L7 | 采集开销 | 开/关 `tracking_disabled` 时 L1 的差值 | ≤ 1ms |

L7 是本文自证清白的一项：**测量必须证明自己没改变被测对象**。

### 1.5 一句话结论

**先用系统自带的七段埋点定位，再用数据决定改哪一段；触摸采样率只影响 ①，`mInboundQueue` 只影响 ②，App 主线程只影响 ③④，vsync 相位与合成只影响 ⑥⑦——改错段等于没改。**

---

## 二、AOSP 原生实现全景

### 2.1 七段链路总图

```mermaid
graph LR
    K[内核 evdev 时间戳] --> R[InputReader 行 1699]
    R --> D[InputDispatcher mInboundQueue]
    D --> A[App 主线程]
    A --> C[Choreographer 行 850]
    C --> G[GPU 绘制]
    G --> S[SurfaceFlinger 合成]
    S --> P[上屏 present]
    R -.->|EVENT_TO_READ| M[七段统计]
    D -.->|READ_TO_DELIVER| M
    A -.->|DELIVER_TO_CONSUME| M
    A -.->|CONSUME_TO_FINISH| M
    G -.->|CONSUME_TO_GPU| M
    S -.->|GPU_TO_PRESENT| M
    P -.->|END_TO_END| M
```

七段里 **① 归驱动/Reader、② 归 Dispatcher、③④ 归 App、⑤⑥ 归图形栈、⑦ 是总和**。这张图决定了排查顺序：先看 ⑦ 是否异常，再看哪一段贡献最大。

### 2.2 源码点 1：两个时间戳，决定了「延迟」从哪算起

```cpp
// frameworks/native/services/inputflinger/reader/EventHub.cpp 行 1676-1701（节选）
            if (eventItem.events & EPOLLIN) {
                int32_t readSize =
                        read(device->fd, readBuffer, sizeof(struct input_event) * capacity);
                // ...
                    size_t count = size_t(readSize) / sizeof(struct input_event);
                    for (size_t i = 0; i < count; i++) {
                        struct input_event& iev = readBuffer[i];
                        event->when = processEventTimestamp(iev);
                        event->readTime = systemTime(SYSTEM_TIME_MONOTONIC);
                        event->deviceId = deviceId;
                        event->type = iev.type;
                        event->code = iev.code;
                        event->value = iev.value;
                        event += 1;
                        capacity -= 1;
                    }
```

`when` 来自内核事件自带的时间戳，`readTime` 是用户态读到的时刻，两者之差就是 `EVENT_TO_READ`。`processEventTimestamp`（行 177-194）的注释写明：内核 `evdev.c` 用 `ktime_get_ts()` 打戳，与 `clock_gettime(CLOCK_MONOTONIC)` 同基，所以可以安全相减。**本基线没有 `EventHub::now()` 这个函数**（grep 无结果），取时间统一用 `systemTime(SYSTEM_TIME_MONOTONIC)`——网上大量文章写的「EventHub 的 `now()` 记录到达时间」在本基线无处可改。

推论：如果 TP 驱动没有把硬件时间戳填进 `input_event.time`（填 0），`when` 会退化成 0，`EVENT_TO_READ` 直接爆表——用 `getevent -lt` 看时间列是否合理，是排查「① 段异常大」的第一步。

### 2.3 源码点 2：入队侧的可观测点

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.h 行 179
    std::deque<std::shared_ptr<EventEntry>> mInboundQueue GUARDED_BY(mLock);
```

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.h 行 179
    std::deque<std::shared_ptr<EventEntry>> mInboundQueue GUARDED_BY(mLock);
```

入队发生在 `enqueueInboundEventLocked`（`InputDispatcher.cpp` 行 1005-1010，`push_back` 后写 `publishTime`），队列长度本身就是指标，系统已经埋好：

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 6193-6197
void InputDispatcher::traceInboundQueueLengthLocked() {
    if (ATRACE_ENABLED()) {
        ATRACE_INT("iq", mInboundQueue.size());
    }
}
```
`atrace input` 抓到的 `iq` 计数器就是 `mInboundQueue.size()`。**它长期 > 3 说明 dispatcher 线程被卡住**（典型原因：`mLock` 争用、窗口信息更新风暴、`dump` 正在跑），此时再怎么优化触摸采样率都没用。

`dumpsys input` 里的对应输出（行 5406-5415）：

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 5406-5415（节选）
    if (!mInboundQueue.empty()) {
        dump += StringPrintf(INDENT "InboundQueue: length=%zu\n", mInboundQueue.size());
        for (std::shared_ptr<EventEntry>& entry : mInboundQueue) {
            dump += INDENT2;
            dump += entry->getDescription();
            dump += StringPrintf(", age=%" PRId64 "ms\n", ns2ms(currentTime - entry->eventTime));
        }
    } else {
        dump += INDENT "InboundQueue: <empty>\n";
    }
```

注意 `age` 是**相对 `entry->eventTime`**（内核时间戳）算的，所以 `age` 天然包含 ① 段；而 `READ_TO_DELIVER` 从 `readTime` 起算。两者对不上时，差值就是事件从内核到用户态的滞留。

### 2.4 源码点 3：三处埋点与统计闸门

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 4105-4113
        if (args->id != android::os::IInputConstants::INVALID_INPUT_EVENT_ID &&
            IdGenerator::getSource(args->id) == IdGenerator::Source::INPUT_READER &&
            !mInputFilterEnabled) {
            const bool isDown = args->action == AMOTION_EVENT_ACTION_DOWN;
            mLatencyTracker.trackListener(args->id, isDown, args->eventTime, args->readTime);
        }
```

这是**唯一登记时间线的入口**，三个条件缺一不可：有合法 id、id 来源是 `INPUT_READER`（即真实硬件）、没有开启 `mInputFilterEnabled`。第二个条件解释了为什么注入事件、无障碍注入、`input` 命令都统计不到。

另外两处补齐时间线：`finishDispatchCycleLocked` 里 `trackFinishedEvent`（行 5776-5778，给出 `deliveryTime / consumeTime / finishTime`），`handleReceiveCallback` 里 `trackGraphicsLatency`（行 3586-3592，接收 App 回传的 graphics timeline）。

闸门在行 394-441，三条排除各有用意：**monitor 连接**（手势监控收全部事件，会污染统计，行 397-399）、**不响应连接**（ANR 另有指标，行 400-403）、**合成事件**（`eventEntry.isSynthesized()`，行 417-419），此外 CANCEL 与 HOVER_EXIT 也被排除（行 428-431）。这三条解释了「我明明点了很多下，曲线却没数据」的三种可能。

### 2.5 源码点 4：七段公式与单位

```cpp
// frameworks/native/services/inputflinger/dispatcher/LatencyAggregator.h 行 28-37
enum SketchIndex : size_t {
    EVENT_TO_READ = 0,
    READ_TO_DELIVER = 1,
    DELIVER_TO_CONSUME = 2,
    CONSUME_TO_FINISH = 3,
    CONSUME_TO_GPU_COMPLETE = 4,
    GPU_COMPLETE_TO_PRESENT = 5,
    END_TO_END = 6, // EVENT_TO_PRESENT
    SIZE = 7,       // Must be last
};
```

```cpp
// frameworks/native/services/inputflinger/dispatcher/LatencyAggregator.cpp 行 139-158（节选）
    const nsecs_t eventToRead = timeline.readTime - timeline.eventTime;
    sketches[SketchIndex::EVENT_TO_READ]->Add(ns2hus(eventToRead));
    for (const auto& [connectionToken, connectionTimeline] : timeline.connectionTimelines) {
        if (!connectionTimeline.isComplete()) {
            continue;
        }
        const nsecs_t readToDeliver = connectionTimeline.deliveryTime - timeline.readTime;
        const nsecs_t deliverToConsume = connectionTimeline.consumeTime - connectionTimeline.deliveryTime;
        const nsecs_t consumeToFinish = connectionTimeline.finishTime - connectionTimeline.consumeTime;
        const nsecs_t gpuCompletedTime = connectionTimeline.graphicsTimeline[GraphicsTimeline::GPU_COMPLETED_TIME];
        const nsecs_t presentTime = connectionTimeline.graphicsTimeline[GraphicsTimeline::PRESENT_TIME];
        const nsecs_t consumeToGpuComplete = gpuCompletedTime - connectionTimeline.consumeTime;
        const nsecs_t gpuCompleteToPresent = presentTime - gpuCompletedTime;
        const nsecs_t endToEnd = presentTime - timeline.eventTime;
```

三个必须讲清的点：

1. **④ 与 ⑤ 并行**：`CONSUME_TO_FINISH`（App 处理完回执）与 `CONSUME_TO_GPU_COMPLETE`（GPU 画完）都从 `consumeTime` 起算，**不能相加**。⑦ 独立算 `presentTime - eventTime`，不是把 ①~⑥ 求和。
2. **只有 `isComplete()` 的连接才计入**（`InputEventTimeline.cpp` 行 31-33，要求 dispatch 与 graphics 两段都到齐）。App 只回 `finishInputEvent` 而不回 graphics timeline，这条事件就被跳过——这是第三方 App 数据缺失的头号原因。
3. **单位是「百微秒」**：`ns2hus(nanos) = ns2us(nanos)/100`（行 33-35），存进 KLL 草图是为了省空间，dump 出来要 ×100µs 才是真实值。

**演算示例**（单位 ms，一次真实触摸）：

| 时间点 | 值 | 段 |
|---|---|---|
| eventTime | 100 | — |
| readTime | 104 | ① EVENT_TO_READ = 4 |
| deliveryTime | 108 | ② READ_TO_DELIVER = 4 |
| consumeTime | 115 | ③ DELIVER_TO_CONSUME = 7 |
| finishTime | 118 | ④ CONSUME_TO_FINISH = 3 |
| gpuCompletedTime | 125 | ⑤ CONSUME_TO_GPU = 10 |
| presentTime | 133 | ⑥ GPU_TO_PRESENT = 8 |

⑦ = 33ms；而 ①+②+③+④ = 18ms，差 15ms 正是「从 consume 到 present 之间与 ④ 并行的图形支路」。排查时 ③ 异常 → App 主线程；⑥ 异常 → 合成/呈现。

### 2.6 源码点 5：graphics timeline 是怎么回到 native 的

```java
// frameworks/base/core/java/android/view/ViewRootImpl.java 行 9330-9351（节选）
            final long presentTime = data[FrameMetrics.Index.DISPLAY_PRESENT_TIME];
            if (presentTime <= 0) {
                // Present time is not available for this frame. ...
                return;
            }
            final long gpuCompletedTime = data[FrameMetrics.Index.GPU_COMPLETED];
            if (mInputEventReceiver == null) {
                return;
            }
            if (gpuCompletedTime >= presentTime) {
                // ... gpuCompletedTime ahead of presentTime
                return;
            }
            mInputEventReceiver.reportTimeline(inputEventId, gpuCompletedTime, presentTime);
```

这是 ⑤⑥ 段的数据来源：App 通过 `HardwareRendererObserver` 拿到每帧的 `FrameMetrics`，取出 `GPU_COMPLETED` 与 `DISPLAY_PRESENT_TIME`，再由 `InputEventReceiver.reportTimeline` 经 socket 回传 dispatcher（对应 2.4 的 `trackGraphicsLatency`）。

两个「不给数据」的分支要注意：`presentTime <= 0`（该设备/该帧没有呈现时间，常见于虚拟屏或部分 HWC）与 `gpuCompletedTime >= presentTime`（时间倒挂，源码注释里挂着一个 TODO）。**遇到「七段里 ⑤⑥ 永远是 0」，先查这两条，而不是怀疑 App 没上报。**

### 2.7 源码点 6：为什么 atrace 里搜不到 input_to_frame

```cpp
// frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp 行 311-313
      : mToken(frameTimelineInfo.vsyncId),
        mInputEventId(frameTimelineInfo.inputEventId),
```

```cpp
// frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp 行 728-731
/**
 * TODO(b/178637512): add inputEventId to the perfetto trace.
 */
void SurfaceFrame::trace(int64_t displayFrameToken, nsecs_t monoBootOffset) const {
```

本基线 **`SurfaceFlinger` 里没有 `input_to_frame` 这个 trace 点**（对整个 `surfaceflinger/` grep 无结果）。`SurfaceFrame` 内部持有 `mInputEventId` 用于 FrameTimeline 归因，但 perfetto trace 还没把它打出来（源码 TODO 仍在），所以 atrace 上做「输入 → 帧」只能靠**时间对齐**：把 `input` 类目的 dispatch slice 与 `gfx` 类目的 `Choreographer#doFrame`、`DrawFrame`、`BufferTX` 摆在同一时间轴人工判断。精确归因走 FrameTimeline / `dumpsys SurfaceFlinger --timestats`，或按 2.6 的口径自己埋点。

### 2.8 源码点 7：App 侧的两个可观测阶段

```java
// frameworks/base/core/java/android/view/ViewRootImpl.java 行 9191-9196
            mChoreographer.postCallback(Choreographer.CALLBACK_INPUT,
                    mConsumedBatchedInputRunnable, null);
```

```java
// frameworks/base/core/java/android/view/Choreographer.java 行 845-852
            mFrameInfo.markInputHandlingStart();
            doCallbacks(Choreographer.CALLBACK_INPUT, frameData, frameIntervalNanos);
```

输入在 App 侧分两步：`WindowInputEventReceiver.onInputEvent`（`ViewRootImpl.java` 行 9240）收到事件后**立即** `doProcessInputEvents`（行 9054）处理 DOWN；MOVE 则可能被 batch（`scheduleConsumeBatchedInput`，行 9188-9196），攒到下一个 vsync 才在 `CALLBACK_INPUT` 阶段一次性消费。

这解释了一个常见现象：**DOWN 很跟手，MOVE 却「一跳一跳」**——不是延迟大，是 MOVE 被对齐到了 vsync。`Choreographer.java` 行 236 定义 `CALLBACK_INPUT = 0`，行 850 的 `markInputHandlingStart` 是 HWUI `FrameInfo` 的输入起点标记，与 `FrameMetrics.Index.HANDLE_INPUT_START`（`FrameMetrics.java` 行 240，`@hide`）对应。

### 2.9 60Hz 下的理论最小延迟

设 60Hz，vsync 周期 T = 16.67ms，触摸 IC 采样周期 Ts = 8.33ms（120Hz）：

| 段 | 理论最小 | 典型 | 说明 |
|---|---|---|---|
| 触摸采样到报点 | 0 | 4.2（均值 Ts/2） | 手指落下时刻与采样相位随机 |
| ① 内核到 Reader | 0.2 | 0.5~1.5 | epoll 唤醒 + read |
| ② Reader 到 deliver | 0.2 | 0.5~1.0 | 队列 + socket |
| ③④⑤ App 消费到 GPU 完成 | 3 | 5~15 | 主线程空闲 + 一帧内画完 |
| ⑥ SF 合成 + present | 16.67 | 16.7~33.3 | SF 自己的一个 vsync 等待 |
| ⑦ 合计 | **≈ 2T = 33.3ms** | **35~50ms** | 见下方两帧解释 |

把这六项相加会得到约 20ms，但**实测下限是 2T ≈ 33.3ms**，差的那一帧来自流水线：App 只能在 vsync N 之后开始画（画完要等 SF 的下一次 latch），SF 在 vsync N+1 latch 并合成，最早在 N+2 呈现（双缓冲、单 SF 流水）。也就是说 ①~⑤ 与 ⑥ 不是简单串行相加，**中间必然夹着一次「等 vsync」**。

由此得到三条反直觉结论：

- 把触摸采样率从 120Hz 提到 240Hz，只把「均值 4.2ms」压到 2.1ms，**端到端只改善 2ms**，用户几乎察觉不到；
- 真正的大头是 ⑥ 的 16.7~33.3ms，**它由 vsync 与合成流水决定，不由输入子系统决定**；
- 想突破 2T 只能走「预测/低延迟模式」（游戏模式、`Choreographer` 的 vsync 相位偏移、SF 的 early present），属于图形栈范畴。

### 2.10 端到端时序

```mermaid
sequenceDiagram
    participant TP as 触摸屏与内核
    participant EH as EventHub
    participant ID as InputDispatcher
    participant APP as App 主线程
    participant SF as SurfaceFlinger
    TP->>EH: input_event 带内核时间戳 when
    EH->>EH: readTime 取 systemTime 行 1700
    EH->>ID: notifyMotion 带 eventTime 与 readTime
    ID->>ID: trackListener 行 4112 建时间线
    ID->>ID: enqueueInboundQueue 行 1008
    ID->>APP: publish 写 socket
    APP->>APP: onInputEvent 行 9240
    APP->>ID: finishInputEvent 带 consumeTime
    APP->>APP: Choreographer CALLBACK_INPUT 行 851
    APP->>SF: queueBuffer 带 FrameTimelineInfo
    SF->>SF: 合成并 present
    APP->>ID: reportTimeline 回传 gpuCompleted 与 present
    ID->>ID: LatencyAggregator 七段计算
```

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 依据 | 说明 |
|---|---|---|
| 七段耗时统计 | `LatencyAggregator.cpp` 行 128-162 | 真实硬件事件，按 down/move 分开 |
| 时间线完整性校验 | `InputEventTimeline.cpp` 行 31-37 | 两段齐全才算 |
| 慢事件上报 statsd | `LatencyAggregator.cpp` 行 243-252 | 九字段，含跳过计数 |
| 队列长度实时 trace | `InputDispatcher.cpp` 行 6193-6197 | `iq` 计数器 |
| 队列积压可 dump | 行 5406-5415 | `InboundQueue length` 与 `age` |
| 帧分段指标 | `FrameMetrics.java` 行 240-256 | input/draw/gpu/present 索引 |
| SF 帧统计 | `SurfaceFlinger.cpp` 行 6080/6085 | `--latency` / `--timestats` |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 统计注入事件 | `isSynthesized()` 与 id 来源过滤 | `InputDispatcher.cpp` 行 4106-4108、417-419 |
| 统计手势 monitor | 会污染统计 | 行 397-399 |
| 得到 App 内部细分 | 只有 consume/finish 两个点 | `trackFinishedEvent` 行 5776 |
| 在 atrace 直接看 input-to-frame | trace 未输出 `inputEventId` | `FrameTimeline.cpp` 行 729 TODO |
| 改阈值后立即生效 | 阈值是函数内 `static` | `LatencyAggregator.cpp` 行 209-211 |
| 统计无焦点/被冻结期间的事件 | 事件根本没 publish | 见 `ims/demos/05_input_anr` |

### 3.3 为什么边界在这里

延迟统计必须在**同时持有 socket 状态与时间戳的地方**做——也就是 `InputDispatcher` 线程。跨进程去问 App「你什么时候处理完的」既慢又不可信，所以 AOSP 让 App **主动回传** `consumeTime` 与 graphics timeline（`InputEventReceiver.finishInputEvent` / `reportTimeline`），dispatcher 只做拼装。这条边界决定了：**更细的 App 内部耗时只能由 App 自己埋点**，系统侧最多给到 ③ 与 ④ 两个端点；而 ①②⑥ 是 App 无法观测的，二者必须配合使用。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：三种测量手段

| 方案 | 手段 | 能回答 | 局限 |
|---|---|---|---|
| A App 自测 | `getEventTime` 与 `SystemClock.uptimeMillis` 差值；`FrameMetrics` 监听 | 用户感知延迟、App 内部段 | 分不清排队与渲染，且不含系统段 |
| B 系统七段 | `LatencyTracker` + `LatencyAggregator` + statsd/dump | 卡在 ①②③⑥ 哪一段 | 只覆盖真实硬件事件 |
| C atrace/FrameTimeline | `atrace input gfx view`、`--timestats` | 时间轴对齐、找抖动来源 | 需人工对齐，粒度粗 |

三者关系：**B 定位段，C 定位因，A 验证用户感受**。只做其中一个都会得出片面结论。

### 4.2 方案对比二：优化手段的性价比

| 手段 | 影响段 | 典型收益 | 代价 | 结论 |
|---|---|---|---|---|
| 提高触摸采样率 | ① | 2~4ms | 功耗、TP 噪声 | 收益最小，最后做 |
| 降 `mInboundQueue` 积压 | ② | 0~50ms（异常时） | 需查锁争用/窗口风暴 | **异常时收益最大** |
| App 主线程减负 | ③④ | 5~100ms | 业务改造 | **最常见瓶颈** |
| vsync 相位/帧率匹配 | ⑥ | 0~16.7ms | 需图形栈配合 | 收益大但改动深 |
| SF 合成减负（层数/遮挡） | ⑥ | 0~16.7ms | 需 UI 改造 | 车机多屏时优先 |

结论：**先测再改，且优先改 ③④ 与 ⑥**；① 几乎永远排在最后。

### 4.3 选定架构

```mermaid
graph TD
    P1[persist.sys.ims.demo.latency.enable] --> TH[慢事件阈值覆盖]
    P2[persist.sys.ims.demo.latency.slow_threshold_ms] --> TH
    P3[persist.sys.ims.demo.latency.slow_interval_ms] --> TH
    P4[persist.sys.ims.demo.latency.tracking_disabled] --> GATE[埋点总开关]
    TH --> AGG[LatencyAggregator]
    GATE --> ID[InputDispatcher 三处埋点]
    AGG --> DUMP[dumpsys input 草图计数]
    AGG --> STATS[statsd 慢事件九字段]
    APP[App 探针] --> CMP[交叉验证]
    DUMP --> CMP
    STATS --> CMP
```

设计原则：**只加「观测口径」与「开关」，不改分发行为**。分发路径上任何改动都会改变被测对象，测量就失去意义。

### 4.4 影响面分析

| 影响面 | 变化 | 风险 | 缓解 |
|---|---|---|---|
| 分发热路径 | 关闭采集时多一次属性读 | 极低 | 属性读走缓存，或只在建时间线处判断 |
| 阈值 | 可被现场改成 120ms | 中 | 只影响上报频率，不影响行为 |
| 统计口径 | 关闭采集后无数据 | 中 | 默认开启，仅在 A/B 时关闭 |
| 回退 | 属性归零 | 无 | 见第九章 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.ims.demo.latency.enable` | 0 | 阈值覆盖总开关 |
| `persist.sys.ims.demo.latency.slow_threshold_ms` | 0 | 慢事件阈值，0 表示用原生 200ms |
| `persist.sys.ims.demo.latency.slow_interval_ms` | 0 | 上报间隔，0 表示用原生 60s |
| `persist.sys.ims.demo.latency.tracking_disabled` | 0 | 1 = 停用三处埋点，用于 A/B |

### 5.2 App 侧探针（可编译，平台签名）

```java
package com.car.ims.demo;

import android.app.Activity;
import android.os.Bundle;
import android.os.SystemClock;
import android.util.Log;
import android.view.FrameMetrics;
import android.view.MotionEvent;
import android.view.Window;

/**
 * IMS Demo 08：感知延迟探针。
 * 1) MotionEvent 的 eventTime 与当前 uptime 求「用户感知延迟」；
 * 2) FrameMetrics 取每帧的输入处理起点、绘制起点、上屏时刻。
 * FrameMetrics.Index 带 @hide，需按平台 API 编译（车机自研 App 通常已是 platform 签名）。
 */
public class LatencyProbeActivity extends Activity {
    private static final String TAG = "ImsLatencyProbe";
    private long mDownEventTime = -1;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().addOnFrameMetricsAvailableListener(
                new Window.OnFrameMetricsAvailableListener() {
                    @Override
                    public void onFrameMetricsAvailable(Window w, FrameMetrics m, int dropped) {
                        final long inputStart = m.getMetric(FrameMetrics.Index.HANDLE_INPUT_START);
                        final long drawStart = m.getMetric(FrameMetrics.Index.DRAW_START);
                        final long present = m.getMetric(FrameMetrics.Index.DISPLAY_PRESENT_TIME);
                        if (present <= 0) return;   // 与 ViewRootImpl 行 9330 的判断一致
                        Log.i(TAG, "inputToDraw=" + (drawStart - inputStart) / 1000000
                                + "ms drawToPresent=" + (present - drawStart) / 1000000
                                + "ms dropped=" + dropped);
                    }
                }, null);
    }

    @Override
    public boolean dispatchTouchEvent(MotionEvent ev) {
        final long perceived = SystemClock.uptimeMillis() - ev.getEventTime();
        switch (ev.getActionMasked()) {
            case MotionEvent.ACTION_DOWN:
                mDownEventTime = ev.getEventTime();
                Log.i(TAG, "DOWN perceivedMs=" + perceived);
                break;
            case MotionEvent.ACTION_MOVE:
                if (perceived > 100) Log.w(TAG, "MOVE perceivedMs=" + perceived);
                break;
            case MotionEvent.ACTION_UP:
                Log.i(TAG, "UP gestureMs=" + (ev.getEventTime() - mDownEventTime)
                        + " perceivedMs=" + perceived);
                break;
            default:
                break;
        }
        return super.dispatchTouchEvent(ev);
    }
}
```

`perceived` **包含系统排队与 App 主线程等待**，不等于七段里任何一段，它的用途是触发对照：一旦飙升，立刻看 `dumpsys input` 里是哪一段同步飙升。

### 5.3 系统侧补丁一：慢事件阈值可配（可回退）

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/LatencyAggregator.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/LatencyAggregator.cpp
@@ 行 22-26 include 区 @@
+#include <android-base/properties.h>
@@ 行 61-68 getSlowEventMinReportingLatency 开头 @@
 static std::chrono::milliseconds getSlowEventMinReportingLatency() {
+    // IMS Demo 08：现场调阈值用，默认 0 表示完全走原生 server flag
+    if (android::base::GetBoolProperty("persist.sys.ims.demo.latency.enable", false)) {
+        const int32_t ms = android::base::GetIntProperty<int32_t>(
+                "persist.sys.ims.demo.latency.slow_threshold_ms", 0);
+        if (ms > 0) {
+            return std::chrono::milliseconds(ms);
+        }
+    }
     std::string millis = server_configurable_flags::
@@ 行 69-76 getSlowEventMinReportingInterval 开头 @@
 static std::chrono::milliseconds getSlowEventMinReportingInterval() {
+    if (android::base::GetBoolProperty("persist.sys.ims.demo.latency.enable", false)) {
+        const int32_t ms = android::base::GetIntProperty<int32_t>(
+                "persist.sys.ims.demo.latency.slow_interval_ms", 0);
+        if (ms > 0) {
+            return std::chrono::milliseconds(ms);
+        }
+    }
     std::string millis = server_configurable_flags::
```

为什么放在这两个函数里：`processSlowEvent` 的阈值是**函数内 `static`**（行 209-211），只在首次调用时求值。改这两个 `get*` 函数不影响求值时机，仍然需要重启进程——这点必须在验收时说明，否则现场会以为「属性没生效」。

### 5.4 系统侧补丁二：埋点总开关（用于 A/B）

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
@@ 行 4105-4113 trackListener 调用处 @@
-        if (args->id != android::os::IInputConstants::INVALID_INPUT_EVENT_ID &&
+        if (!trackingDisabled() &&
+            args->id != android::os::IInputConstants::INVALID_INPUT_EVENT_ID &&
             IdGenerator::getSource(args->id) == IdGenerator::Source::INPUT_READER &&
             !mInputFilterEnabled) {
@@ 行 5774-5779 trackFinishedEvent 调用处 @@
-    if (shouldReportFinishedEvent(*dispatchEntry, *connection)) {
+    if (!trackingDisabled() && shouldReportFinishedEvent(*dispatchEntry, *connection)) {
@@ 行 3586-3592 trackGraphicsLatency 调用处 @@
-                if (shouldReportMetricsForConnection(*connection)) {
+                if (!trackingDisabled() && shouldReportMetricsForConnection(*connection)) {
```

配套工具函数放在同文件匿名命名空间（`InputDispatcher.cpp` 已 include `<android-base/properties.h>`），实现只有一行 `android::base::GetBoolProperty("persist.sys.ims.demo.latency.tracking_disabled", false)`——读属性走 property 缓存，只在打点时调用，不在分发主循环里轮询。

三处必须**同时**生效：只关 `trackListener` 会留下「有 finish 无 listener」的孤立记录，`LatencyTracker` 里直接查不到时间线，反而看不出问题。

### 5.5 系统侧补丁三（可选）：入队侧统计

如果需要区分「Reader 慢」与「Dispatcher 慢」，可在入队处加一条固定阈值告警：

```diff
@@ 行 1005-1010 enqueueInboundEventLocked @@
     bool needWake = mInboundQueue.empty();
     mInboundQueue.push_back(std::move(newEntry));
     EventEntry& entry = *(mInboundQueue.back());
     entry.publishTime = now();
+    // IMS Demo 08：队列积压超过 8 条时告警一次，用于定位 dispatcher 卡顿
+    if (mInboundQueue.size() > 8 && android::base::GetBoolProperty(
+                "persist.sys.ims.demo.latency.enable", false)) {
+        ALOGW("imsDemo inboundQueue size=%zu", mInboundQueue.size());
+    }
```

阈值 8 的依据：60Hz 下正常队列长度在 0~2 之间抖动（`iq` trace 可验证），持续 > 8 意味着积压超过一帧以上。

### 5.6 优化清单：按段给动作

| 段 | 观测证据 | 优化动作 | 注意 |
|---|---|---|---|
| ① 采样 | `EVENT_TO_READ` P95 偏大且 `getevent -lt` 时间戳正常 | 提高 TP 采样率、减少驱动批处理 | 收益 2~4ms，功耗上升 |
| ② 排队 | `iq` 持续 > 3、`InboundQueue age` 增长 | 查 `mLock` 争用、窗口信息刷新频率、`dumpsys` 并发 | 车机上常见于 WMS 卡顿连带 |
| ③ 消费 | `DELIVER_TO_CONSUME` P95 > 8ms | App 主线程减负：避免同步 IO、锁、布局抖动 | 最有效，需业务配合 |
| ④⑤ 处理与 GPU | `CONSUME_TO_FINISH` 或 `CONSUME_TO_GPU` 偏大 | 主线程减负；降过度绘制、减少层数 | 两者同源但并行 |
| ⑥ 合成 | `GPU_COMPLETE_TO_PRESENT` 接近 16.7ms 的整数倍 | 减少合成层、检查 HWC 是否走 GPU 合成、vsync 相位 | 收益最大但改动最深 |
| ⑦ 总 | `END_TO_END` 长尾 | 先看哪一段贡献最大，再动手 | 严禁无数据改动 |

---

## 六、集成与编译

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品>-userdebug
m libinputflinger -j32                  # 5.3 / 5.4 / 5.5

adb root && adb remount
adb push out/target/product/<产品>/system/lib64/libinputflinger.so /system/lib64/
adb install -r LatencyProbe.apk
adb shell stop && adb shell start      # inputflinger 在 system_server 内，必须重启进程
```

两个集成要点：

1. **so 归属要看清**：`LatencyTracker.cpp` / `LatencyAggregator.cpp`（`dispatcher/Android.bp` 行 44-45）编进静态库 `libinputdispatcher`（行 80），再被 `libinputflinger.so` 的 `static_libs` 链进去（`Android.bp` 行 97、115-117）。所以只编 `libinputflinger` 即可，不要顺手推 `libinputreader`。
2. **属性域与生效时机**：`libinputflinger` 在 `system_server` 内，`persist.sys.ims.demo.*` 需在 `property_contexts` 中归入 `system_prop`；阈值是函数内 static，替换 so 后必须 `stop && start`，热改属性无效（见 5.3）。

---

## 七、验证方法

### 7.1 先确认「能采到数据」

```bash
# 真实手指触摸（不要用 input tap），然后看草图计数是否增长
adb shell dumpsys input | grep -A6 "LatencyAggregator"
adb shell dumpsys input | grep -A3 "LatencyTracker"
```

预期：`mNumSketchEventsProcessed` 随触摸增长，`mDownSketches[i]->num_values` 在 0 号（`EVENT_TO_READ`）与 6 号（`END_TO_END`）逐步增加。**`num_values` 是样本数不是耗时**，耗时中位数要靠 statsd 拉取。

### 7.2 拉取真正的分位数

```bash
adb shell cmd stats pull-source 70033    # INPUT_EVENT_LATENCY_SKETCH，atom id 以本机 dumpsys 为准
adb logcat -b events | grep slow_input_event
```

若现场无法用 statsd，退而求其次：把阈值降到 120ms、间隔降到 10s，读 `logcat -b events` 里的慢事件九字段，用「慢事件样本」推断长尾。

### 7.3 队列与线程侧

```bash
adb shell atrace input gfx view sched -t 5      # 看 iq 计数器与 dispatch slice
adb shell dumpsys input | grep -E "InboundQueue|PendingEvent|DispatchFrozen"
```

判据：`iq` 长期 > 3、`InboundQueue length` > 3 且 `age` 递增 → ② 段问题；`iq` 正常但 `DELIVER_TO_CONSUME` 大 → ③ 段问题。

### 7.4 图形侧

```bash
adb shell dumpsys SurfaceFlinger --latency            # 提交到上屏的三元组，用来单独框出 ⑥
adb shell dumpsys SurfaceFlinger --timestats -dump    # 帧统计与 jank 归因
adb logcat -s ImsLatencyProbe                         # App 侧 inputToDraw 与 drawToPresent
```

### 7.5 数据口径与 A/B

A/B 用 `tracking_disabled`：置 1 后 `stop && start`，重复真实触摸再比较 L1/L7，最后置回 0。

| 指标 | 采集方式 | 判定 |
|---|---|---|
| L1/L2 | `END_TO_END` 中位数/P95 | 需 statsd 或慢事件样本 |
| L3 | `mDownSketches[1]` 样本增长 + 队列 dump | 结合 `iq` |
| L4 | App 探针 `perceivedMs` 与 ③ 对照 | 差值稳定说明口径正确 |
| L6 | 慢事件条数 / 总事件数 | 总事件数用 `mNumSketchEventsProcessed` |
| L7 | 开/关 `tracking_disabled` 的 L1 差值 | ≤ 1ms |

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 草图计数一直是 0 | 用了 `input tap`；或连接是 monitor / 不响应 | `dumpsys input` 看 `mNumSketchEventsProcessed` | 用真实触摸；核对 `InputDispatcher.cpp` 行 394-441 |
| 只有 ① 有数据，后面全 0 | App 没回 graphics timeline | `dumpsys input` 看对应连接是否有 finish 无 graphics | 查 `presentTime <= 0` 与 gpu/present 倒挂（`ViewRootImpl.java` 行 9330-9343） |
| 改了阈值不生效 | 阈值是函数内 static，进程未重启 | `logcat` 看是否重新读属性 | `stop && start` |
| `END_TO_END` 大但各段都小 | ⑦ 与 ①~⑥ 定义不同，④⑤ 并行 | 对照 2.5 的演算表 | 按段看，不要求和 |
| `iq` 高但 App 侧不慢 | dispatcher 线程被锁或窗口信息风暴 | atrace 看 `dispatchOnce` 耗时 | 查 WMS 侧窗口刷新频率 |
| atrace 找不到 input-to-frame | 本基线 trace 未带 inputEventId | `FrameTimeline.cpp` 行 729 TODO | 用时间轴人工对齐或 `--timestats` |
| 车机某工况才卡 | DVR 编码 / 倒车影像抢 CPU | 分工况采集，按分位数比较 | 调 CPU 亲和/优先级，不在 input 层改 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 测量本身改变延迟 | 中 | 时间线 map 与草图有内存/CPU 开销 | `tracking_disabled` 做 A/B，L7 ≤ 1ms |
| 阈值过低导致 statsd 风暴 | 中 | 现场把 200ms 改成 20ms | 下限建议 80ms，间隔 ≥ 5s |
| 误把掉帧当输入延迟 | 中 | 改错模块，浪费时间 | 先看 `dropCountSinceLastInvocation` 与 SF 统计 |
| 只优化 ① 掩盖真问题 | 中 | 采样率收益仅 2~4ms | 以 ③⑥ 为主攻方向 |
| 重启进程影响行车 | 高 | `stop && start` 会重启 system_server | 只在 P 档/驻车时操作 |

回退：

```bash
# 一级：关闭全部覆盖，回到原生阈值与采集行为
adb shell setprop persist.sys.ims.demo.latency.enable 0
adb shell setprop persist.sys.ims.demo.latency.tracking_disabled 0
adb shell stop && adb shell start

# 验证：应恢复 200ms 阈值与三处埋点全开
adb shell dumpsys input | grep -A3 LatencyTracker
# 二级：还原 so
adb push <原版>/libinputflinger.so /system/lib64/ && adb shell stop && adb shell start
```

硬要求：`enable=0` 时两个 `get*` 函数第一分支不进入，返回值与原生逐字段一致；`tracking_disabled=0` 时三处 `if` 恒真，**不改变任何分发行为**。

---

## 十、延伸问答

### Q1：为什么七段里 ④ 和 ⑤ 不能相加？

**考点**：是否真的读过 `LatencyAggregator`。

**答案**：
- `CONSUME_TO_FINISH = finishTime - consumeTime`（`LatencyAggregator.cpp` 行 150-151），`CONSUME_TO_GPU_COMPLETE = gpuCompletedTime - consumeTime`（行 156），二者同起点、并行。
- `END_TO_END = presentTime - eventTime`（行 158）独立计算。用 ①~⑥ 求和会重复计入 consume 到 present 的区间。
- **加分项**：④ 反映「App 回执有多快」，⑤ 反映「GPU 画完有多快」，前者正常后者大 = 渲染重；两者都大 = 主线程堵。

### Q2：`mInboundQueue` 多长算异常？

**考点**：是否会看 `iq`。

**答案**：
- 正常 60Hz 下 `iq` 在 0~2 抖动（`InputDispatcher.cpp` 行 6195-6197 的 `ATRACE_INT`）；持续 > 3 且 `InboundQueue age` 递增，说明 dispatcher 线程被卡。
- 常见原因：`mLock` 争用、窗口信息批量更新、`dumpsys input` 并发执行、WMS 卡顿连带。
- **加分项**：`age` 从 `eventTime`（内核时间戳）算，天然包含 ①，所以「age 大但 ① 小」说明积压在 ②。

### Q3：60Hz 下输入延迟的理论下限是多少？怎么算？

**考点**：能否把数字说清。

**答案**：
- 至少跨两个 vsync：App 在 vsync N 之后绘制，SF 在 N+1 合成，N+2 呈现，故下限约 2T = 33.3ms，再加 2~4ms 处理，工程下限 35~40ms。
- 采样只占 0~8.3ms（120Hz 均值 4.2ms），把它翻倍带来的收益不到 2ms。
- **加分项**：想低于 2T 只能改图形栈（预测、相位偏移、early present），或在游戏模式降低合成延迟。

### Q4：`input tap` 为什么测不到延迟？

**考点**：是否读过统计闸门。

**答案**：
- 注入事件 `isSynthesized()` 为真，`shouldReportFinishedEvent` 直接返回 false（`InputDispatcher.cpp` 行 417-419）；`trackListener` 还要求 id 来源是 `INPUT_READER`（行 4106-4107）。
- 所以既没有时间线，也不会有结束事件，草图为 0。
- **加分项**：这与 ANR 统计同源——注入事件不产生真实 ANR，见 `ims/demos/05_input_anr` 的判定矩阵。

### Q5：为什么 atrace 里没有 input-to-frame，怎么补？

**考点**：本基线现状与替代方案。

**答案**：
- `SurfaceFrame` 内部有 `mInputEventId`（`FrameTimeline.cpp` 行 313），但 perfetto trace 尚未输出它，源码里 TODO 仍在（行 729）。
- 替代：① 用 `input` 与 `gfx` 两个类目的时间轴人工对齐；② 用 `LatencyAggregator` 的七段（它已经用 `inputEventId` 关联了 present）；③ 用 `dumpsys SurfaceFlinger --timestats` 看 jank 归因。
- **加分项**：七段里的 ⑥ 已经等价于「GPU 完成到上屏」，比 trace 对齐更准，只是没有逐帧明细。

### Q6：车机上「DVR 录像时触摸变卡」该怎么归因？

**考点**：能否把方法论落到具体工况。

**答案**：
- 先按工况分别采集（录像开/关），比较 `END_TO_END` 的 P95，而不是平均值。
- 若 ③ 飙升 → App 主线程被 CPU 抢占（编码线程优先级过高），查调度与 cgroup；若 ⑥ 飙升 → GPU/合成被抢占，查 SF 与 HWC；若 ② 飙升 → `iq` 增长，查 dispatcher 锁。
- **加分项**：input 层能做的只有「不加额外开销」；真正的隔离要靠 CPU 亲和、`setpriority`、cgroup 与 GPU 频率策略，属于系统调优而非输入定制。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
