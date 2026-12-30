# 输入延迟与性能分析 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/10_latency_perf/输入延迟与性能分析.md`](../10_latency_perf/输入延迟与性能分析.md)（七段公式、KLL 草图、观测出口都在专题里；本文负责「按什么顺序打开文件、每段数据从哪来、怎么用一条 trace 亲手算一遍」）
> **前置知识**：读过 [`04_input_dispatcher陪读.md`](04_input_dispatcher陪读.md)；知道 `InputEvent` 有 `eventTime`、应用侧有 `finishInputEvent`；了解 systrace/Perfetto 能把多个进程的 slice 画在同一时间轴；不要求懂 KLL 算法内部。
> **预计时长**：3-3.5 小时（Stage 1-2 各 30 分钟，Stage 3 约 30 分钟，Stage 4 约 45 分钟，Stage 5 约 35 分钟，Stage 6 约 30 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。行号均由 `ssh aosp-host "grep -n / sed -n"` 实测；与专题不一致处见「卡点清单」。

**一句话先记住**：`LatencyTracker` 为每个 `inputEventId` 存一条 `InputEventTimeline`，等事件「成熟」（年龄 > 5000ms × 倍率）后交给 `LatencyAggregator`；后者把端到端延迟拆成七段 KLL 分位数草图，并对 >200ms 的慢事件限频上报。`consumeToFinish` 与 `consumeToGpuComplete` **重叠，不能相加**。

**关键行号速查表**：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| 两级结构 | `.../dispatcher/InputEventTimeline.h` | 40 / 54 / 72-73 / 76 / 88 |
| 完整性判定 | `.../dispatcher/InputEventTimeline.cpp` | 31-32 |
| 成熟阈值 | `.../dispatcher/LatencyTracker.cpp` | 39-45 |
| 三个采集入口 | 同上 | 68 / 85 / 116 |
| 裁剪循环 | 同上 | 148（151 / 158 / 160） |
| 七段公式 | `.../dispatcher/LatencyAggregator.cpp` | 139 / 147-158（160-165） |
| 草图槽位 | `.../dispatcher/LatencyAggregator.h` | 28-36 |
| 图形时间线枚举 | `frameworks/native/include/input/Input.h` | 303-311（305 / 308） |
| 样本上限 / 精度 | `.../dispatcher/LatencyAggregator.cpp` | 43 / 102 |
| 慢事件阈值 / 间隔 | 同上 | 57 / 59 / 208-257 |
| 统计过滤 | `.../dispatcher/InputDispatcher.cpp` | 394-441（418 / 437） |
| 三个埋点 | 同上 | 4112 / 3590 / 5776 |
| dump 出口 | 同上 | 5478-5479 |
| 输入 ATRACE | 同上 | 1682 / 3262-3265 |
| 帧时间线 | `.../surfaceflinger/FrameTimeline/FrameTimeline.cpp` | 19 / 661 / 665 / 684 / 748 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant Dispatcher as InputDispatcher
    participant Tracker as LatencyTracker
    participant Timeline as InputEventTimeline
    participant Aggregator as LatencyAggregator
    participant Sketch as KLL 草图
    participant Statsd as statsd
    participant Frame as FrameTimeline
    participant Obs as Perfetto 与 dump 出口
    Dispatcher ->> Tracker: 4112 trackListener 用最新 eventTime 近似 now
    Tracker ->> Timeline: 按 inputEventId 建或取 InputEventTimeline
    Dispatcher ->> Tracker: 5776 trackFinishedEvent 写 delivery consume finish
    Dispatcher ->> Tracker: 3590 trackGraphicsLatency 写 graphics 时间线
    Timeline -->> Tracker: cpp 31-32 isComplete 要求两组时间线都到齐
    Tracker ->> Tracker: 148 reportAndPruneMatureRecords 取 mEventTimes 最老事件
    alt 最老事件年龄超过 5000ms 乘倍率
        Tracker ->> Aggregator: 上报成熟事件并删除记录
    else 最老不成熟
        Tracker ->> Tracker: 163 直接 return 后面的更不成熟
    end
    Aggregator ->> Aggregator: 139-158 算七段 排除重叠的 consumeToFinish
    Aggregator ->> Sketch: 每个槽位写入 KLL 草图 单位 ns2hus 百微秒 102 inv_eps 100
    alt 达到 20000 样本上限
        Aggregator ->> Aggregator: 130-132 return 不再采样
    end
    Aggregator ->> Statsd: 169 pullData 序列化 14 个草图并 Reset
    alt endToEnd 超过 200ms 且距上次上报满 60s
        Aggregator ->> Statsd: 243-252 上报 SLOW_INPUT_EVENT_REPORTED
    end
    Dispatcher ->> Obs: 5478-5479 拼入 tracker 与 aggregator 的 dump 输出
    Frame ->> Obs: 665 FrameTimelineDataSource 写 Perfetto 的 frame_timeline_event 684
    Dispatcher ->> Obs: 1682 与 3262-3265 ATRACE 输出输入 slice
    Frame ->> Obs: 625 tracePredictions 661 traceActuals 748 Token 预测处 ATRACE_CALL
```
**看图要点**：采集三个入口把时间线写入 `InputEventTimeline`，事件成熟后由 `LatencyAggregator` 算七段并写入 KLL 草图；慢事件与草图分别经 statsd 上报，`dumpsys input` 只给计数。

---

## Stage 1：两级时间线——一个事件可以有多条连接时间线

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputEventTimeline.h` 行 **28-91**；
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputEventTimeline.cpp` 行 **21-54**。

**先看什么（带着问题）**：
1. 为什么一个 `InputEventTimeline` 里要放一个「以 IBinder 为 key 的 map」？
2. `ConnectionTimeline` 的两组时间线分别是什么？谁写？
3. `isComplete()` 要求什么条件？重复设置同一组会怎样？
4. `InputEventTimeline` 自身保存了哪几个事件级字段？

**答案要点（读完核对）**：
1. `.h` 行 88 `std::unordered_map<sp<IBinder>, ConnectionTimeline, IBinderHash> connectionTimelines`。同一个事件可能同时发给多个窗口/连接，每个接收方一条 `ConnectionTimeline`。
2. dispatch 时间线 = `deliveryTime` / `consumeTime` / `finishTime`；graphics 时间线 = `GPU_COMPLETED_TIME` / `PRESENT_TIME`。dispatch 由 `trackFinishedEvent` 写，graphics 由 `trackGraphicsLatency` 写。
3. `.cpp` 行 31-32 `return mHasDispatchTimeline && mHasGraphicsTimeline`，两组都到齐才完整。`.cpp` 行 37 / 48：重复设置返回 false，调用方会删掉整条连接时间线（判为应用数据不可靠）。
4. `.h` 行 76-80：`isDown`（是否 ACTION_DOWN）、`eventTime`、`readTime`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Timeline as InputEventTimeline
    participant Map as connectionTimelines
    participant Conn as ConnectionTimeline
    participant Disp as trackFinishedEvent
    participant Gfx as trackGraphicsLatency
    Timeline ->> Map: 88 按 IBinder 为 key 的 unordered_map 保存多条连接时间线
    Note over Map: 一个事件发给多个窗口 每个接收方一条 ConnectionTimeline
    Map ->> Conn: 按 token 建 ConnectionTimeline
    Disp ->> Conn: 写 dispatch 时间线 deliveryTime consumeTime finishTime
    Gfx ->> Conn: 写 graphics 时间线 GPU_COMPLETED_TIME 与 PRESENT_TIME
    Conn ->> Conn: cpp 31-32 isComplete 要求两组时间线都到齐
    alt 重复设置同一组时间线
        Conn -->> Conn: cpp 37 与 48 返回 false 调用方删掉整条连接
    else 数据正常
        Conn -->> Timeline: mHasDispatchTimeline 与 mHasGraphicsTimeline 均为真
    end
    Timeline ->> Timeline: 76-80 事件级字段 isDown eventTime readTime
    Note over Timeline: 只回 finish 没回图形时间线则 isComplete 为 false 统计时跳过
```
**看图要点**：一个事件按连接拆成多条 `ConnectionTimeline`，dispatch 与 graphics 两组都到齐才算完整，重复写入判为不可靠并删整条。

**自测问题**：
- 一个事件发给两个窗口，会产生几条 `ConnectionTimeline`？（答：两条，按 token 区分。）
- 应用只回了 finish、没回图形时间线，会怎样？（答：`isComplete()` 为 false，统计时被跳过。）

---

## Stage 2：三个采集入口与成熟裁剪——为什么用「最新 eventTime」当 now

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\LatencyTracker.cpp` 行 **33-46**、**68-141**、**148-166**；
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\LatencyTracker.h` 行 **62-80**；
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **4112**、**3590**、**5776**。

**先看什么（带着问题）**：
1. `ANR_TIMEOUT` 用的是哪个常量？为什么延迟统计要复用 ANR 超时？
2. `trackListener` 遇到重复 `inputEventId` 时为什么「两条都丢」？
3. `trackFinishedEvent` 与 `trackGraphicsLatency` 各自写哪组时间线？
4. 裁剪循环为什么只看 `mEventTimes.begin()`？
5. 为什么用最新 `eventTime` 而不是真实 `now()`？这是精确值吗？

**答案要点（读完核对）**：
1. 行 39-41 `ANR_TIMEOUT = UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS × HwTimeoutMultiplier()`，与输入 ANR 共用 5000ms 基准。注释（行 33-38）说事件到这个年龄多半已 ANR，ANR 有独立指标，不必再等。
2. 行 73-79：发现重复 id 就 `erase` 掉旧记录并 `eraseByValue`，然后 return。注释说明后续 API 只带 id、不带 eventTime，无法区分哪条是新的，宁可全丢。
3. `trackFinishedEvent`（行 85）写 delivery/consume/finish；`trackGraphicsLatency`（行 116）写 graphics 数组。重复设置分别由行 107 / 134 的 `set*` 返回 false，随后删除整条连接。
4. `mEventTimes` 是按 eventTime 排序的 `multimap`，行 150 取 `begin()` 就是最老事件；最老的不成熟（行 151 为 false）就说明后面的更不成熟，直接 return（行 163）。
5. 注释（行 143-147）坦白这是效率近似：`trackListener` 紧跟事件发生，用新事件的 eventTime 代替 `now()` 可省一次系统调用。它是近似值，不是精确的当前时刻。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Disp as InputDispatcher
    participant Tracker as LatencyTracker
    participant Map as mEventTimes
    participant Timeline as InputEventTimeline
    participant Agg as LatencyAggregator
    Disp ->> Tracker: 4112 trackListener 传入新事件 eventTime
    alt inputEventId 已存在
        Tracker ->> Map: 73-79 erase 旧记录并 eraseByValue 两条都丢
        Tracker -->> Disp: return
    else 新 id
        Tracker ->> Map: 记录 eventTime 到按 eventTime 排序的 multimap
    end
    Disp ->> Tracker: 5776 trackFinishedEvent 或 3590 trackGraphicsLatency
    Tracker ->> Timeline: 85 写 dispatch 时间线 116 写 graphics 时间线
    alt 重复设置返回 false 107 或 134
        Tracker ->> Timeline: 删除整条连接时间线
    end
    Tracker ->> Tracker: 148 reportAndPruneMatureRecords
    Tracker ->> Map: 150 取 begin 最老事件
    alt 最老事件 age 超过 ANR_TIMEOUT 39-41
        Tracker ->> Agg: 上报并删除该事件 151 与 158
    else 最老事件未成熟
        Tracker ->> Tracker: 151 为 false 直接 return 163
    end
    Note over Tracker: 143-147 用新事件 eventTime 当 now 只是效率近似
```
**看图要点**：三个采集入口分别写 dispatch 与 graphics 时间线；重复 id 宁丢两条；裁剪只看 `mEventTimes.begin` 的最老事件，最老不成熟就整体返回。

**自测问题**：
- 成熟阈值是否乘倍率？（答：是，`5000 × HwTimeoutMultiplier()`。）
- `mEventTimes` 为什么用 `multimap` 而不是 `map`？（答：同一 eventTime 可能有多个事件，且要按时间排序找最老。）

> **裁剪演算**：倍率 1（阈值 5000ms），`mEventTimes = [(1000,A),(3000,B),(7000,C)]`，新事件 `eventTime=6500ms`：A 的 age=5500>5000 成熟、上报并删除；B 的 age=3500<5000，停止。若新事件 `eventTime=9000ms`，A、B 都成熟。

---

## Stage 3：七段公式与可加性——哪五段能相加，哪一段是「旁支」

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\LatencyAggregator.cpp` 行 **128-167**；
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\LatencyAggregator.h` 行 **28-36**；
- `源码根目录\frameworks\native\include\input\Input.h` 行 **303-311**。

**先看什么（带着问题）**：
1. 七段的公式分别是什么？各自从哪个时间点减哪个？
2. `consumeToFinish` 与 `consumeToGpuComplete` 的起点相同吗？能相加吗？
3. 哪五段相加等于 `endToEnd`？
4. `GraphicsTimeline` 只有几项？分别是什么？
5. 为什么统计前要检查 `isComplete()`？

**答案要点（读完核对）**：
1. `eventToRead = readTime - eventTime`（行 139）；`readToDeliver = deliveryTime - readTime`（行 147）；`deliverToConsume = consumeTime - deliveryTime`（行 148-149）；`consumeToFinish = finishTime - consumeTime`（行 150-151）；`consumeToGpuComplete = gpuCompletedTime - consumeTime`（行 152-156）；`gpuCompleteToPresent = presentTime - gpuCompletedTime`（行 157）；`endToEnd = presentTime - eventTime`（行 158）。
2. 都从 `consumeTime` 起算，是两条并行的「应用读取之后」路径，**重叠，不能相加**。
3. `eventToRead + readToDeliver + deliverToConsume + consumeToGpuComplete + gpuCompleteToPresent = endToEnd`。
4. `Input.h` 行 303-311：`GPU_COMPLETED_TIME = 0`、`PRESENT_TIME = 1`、`SIZE = 2`，只有两项。
5. 行 144-146：`isComplete()` 为 false 的连接缺一组时间线，强行算会得到错误差值，所以跳过。

| 草图槽位（`LatencyAggregator.h` 行 28-36） | 语义 | 是否进加性链 |
|---|---|---|
| `EVENT_TO_READ` | 事件发生 → 被读取 | ✓ |
| `READ_TO_DELIVER` | 读取 → 投递 | ✓ |
| `DELIVER_TO_CONSUME` | 投递 → 应用读取 | ✓ |
| `CONSUME_TO_FINISH` | 应用读取 → finish 回调 | ✗ 与 GPU 段重叠 |
| `CONSUME_TO_GPU_COMPLETE` | 应用读取 → GPU 完成 | ✓ |
| `GPU_COMPLETE_TO_PRESENT` | GPU 完成 → 呈现 | ✓ |
| `END_TO_END` | 事件发生 → 呈现 | 等于前五段之和 |

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Agg as LatencyAggregator.cpp
    participant Formula as 七段公式
    participant Add as 加性链
    participant Side as 旁支 consumeToFinish
    Agg ->> Formula: 139 eventToRead 等于 readTime 减 eventTime
    Agg ->> Formula: 147 readToDeliver 等于 deliveryTime 减 readTime
    Agg ->> Formula: 148-149 deliverToConsume 等于 consumeTime 减 deliveryTime
    Agg ->> Formula: 150-151 consumeToFinish 等于 finishTime 减 consumeTime
    Agg ->> Formula: 152-156 consumeToGpuComplete 等于 gpuCompletedTime 减 consumeTime
    Agg ->> Formula: 157 gpuCompleteToPresent 等于 presentTime 减 gpuCompletedTime
    Agg ->> Formula: 158 endToEnd 等于 presentTime 减 eventTime
    Note over Formula: consumeToFinish 与 consumeToGpuComplete 同从 consumeTime 起算 重叠不可相加
    Formula ->> Add: eventToRead 加 readToDeliver 加 deliverToConsume 加 consumeToGpuComplete 加 gpuCompleteToPresent 等于 endToEnd
    Formula ->> Side: consumeToFinish 不进加性链 只是旁支
    Agg ->> Agg: 144-146 先查 isComplete 不完整则跳过
    Note over Agg: Input.h 303-311 GraphicsTimeline 只有 GPU_COMPLETED_TIME 0 与 PRESENT_TIME 1 两项
    Formula ->> Formula: 七段全加会多算 consumeToFinish 比 endToEnd 大
```
**看图要点**：七段都从相邻时间点相减，`consumeToFinish` 与 `consumeToGpuComplete` 起点相同、重叠，加性链只含五段。

**自测问题**：
- 把七段全加起来会得到什么？（答：比 `endToEnd` 多算了 `consumeToFinish`，不是真实端到端。）
- `GPU_COMPLETED_TIME` 和 `PRESENT_TIME` 哪个更晚？（答：present 更晚，`gpuCompleteToPresent` 必须非负。）

---

## Stage 4：用一条真实 trace 手算七段延迟（本路线必做）

**打开**：不需要新源码。用 Stage 3 的公式 + 你手上的 systrace/Perfetto。下面给出「时间点从哪取」与一组**示例数值**（仅用于演算，真实值必须在设备上抓）。

**第一步：从 trace / 日志取 7 个时间点**（单位统一为 ms）：

| 时间点 | 典型来源（本基线） |
|---|---|
| `eventTime` | 输入事件自带；systrace 里 `dispatchMotionLocked` 之前的输入时间戳 |
| `readTime` | reader 读取时刻；`trackListener` 入参（`InputDispatcher.cpp` 行 4112） |
| `deliveryTime` | `startDispatchCycleLocked` 投递时刻（行 3273） |
| `consumeTime` | 应用 `InputConsumer::consume` 返回、开始处理事件 |
| `finishTime` | 应用 `finishInputEvent`，对应 `trackFinishedEvent`（行 5776） |
| `gpuCompletedTime` | 应用把 buffer 交给 SurfaceFlinger，FrameTimeline `GPU_COMPLETED_TIME` |
| `presentTime` | 帧真正上屏，FrameTimeline `PRESENT_TIME` |

**第二步：示例数值（假设已从 trace 读出）**：

```
eventTime        = 1000.0
readTime         = 1002.0
deliveryTime     = 1003.0
consumeTime      = 1004.0
finishTime       = 1006.0
gpuCompletedTime = 1010.0
presentTime      = 1016.0
```

**第三步：逐段计算**：

| 段 | 算式 | 结果 |
|---|---|---|
| `eventToRead` | 1002.0 - 1000.0 | **2.0ms** |
| `readToDeliver` | 1003.0 - 1002.0 | **1.0ms** |
| `deliverToConsume` | 1004.0 - 1003.0 | **1.0ms** |
| `consumeToFinish` | 1006.0 - 1004.0 | **2.0ms**（旁支） |
| `consumeToGpuComplete` | 1010.0 - 1004.0 | **6.0ms** |
| `gpuCompleteToPresent` | 1016.0 - 1010.0 | **6.0ms** |
| `endToEnd` | 1016.0 - 1000.0 | **16.0ms** |

**第四步：校验**：`2 + 1 + 1 + 6 + 6 = 16` ✓。若把 `consumeToFinish` 也加进去得 18，说明加错了段。

**第五步：换算草图单位**：`ns2hus` 把纳秒转成「百微秒」——2ms = 2,000,000ns → 2,000us → **20 hus**（`LatencyAggregator.cpp` 行 33-35），所以草图里存的是 20 而不是 2000000。

**第六步：对齐 trace**：在 Perfetto 里把输入 slice（`dispatchMotionLocked`，`InputDispatcher.cpp` 行 1682；`startDispatchCycleLocked`，行 3262-3265）与帧 slice（`FrameTimeline`，`FrameTimeline.cpp` 行 661/665）放在同一时间轴，逐段量差值，就能验证上面的手算。真实 trace 里如果 `consumeToGpuComplete` 特别大，问题在应用渲染；如果 `gpuCompleteToPresent` 大，问题在合成/上屏（详见 `sf/06_performance`）。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Trace as Perfetto trace
    participant Points as 7 个时间点
    participant Calc as 七段计算
    participant Sketch as ns2hus 换算
    participant Align as 帧时间线对齐
    Trace ->> Points: 取 eventTime 1000.0 readTime 1002.0 deliveryTime 1003.0
    Trace ->> Points: 取 consumeTime 1004.0 finishTime 1006.0 gpuCompletedTime 1010.0 presentTime 1016.0
    Points ->> Calc: 按 InputDispatcher.cpp 4112 与 3273 与 5776 核对采集点
    Calc ->> Calc: eventToRead 1002 减 1000 得 2.0ms
    Calc ->> Calc: readToDeliver 1003 减 1002 得 1.0ms
    Calc ->> Calc: deliverToConsume 1004 减 1003 得 1.0ms
    Calc ->> Calc: consumeToFinish 1006 减 1004 得 2.0ms 旁支
    Calc ->> Calc: consumeToGpuComplete 1010 减 1004 得 6.0ms
    Calc ->> Calc: gpuCompleteToPresent 1016 减 1010 得 6.0ms
    Calc ->> Calc: endToEnd 1016 减 1000 得 16.0ms
    Calc ->> Calc: 校验 2 加 1 加 1 加 6 加 6 等于 16 加旁支得 18 说明加错
    Calc ->> Sketch: 2ms 转 2000000ns 再转 20 hus 行 33-35
    Calc ->> Align: 用 dispatchMotionLocked 1682 与 startDispatchCycleLocked 3262-3265 对齐帧时间线 661
    Align -->> Trace: 逐段量差值验证手算 consumeToGpuComplete 大看应用渲染 gpuCompleteToPresent 大看合成上屏
```
**看图要点**：先从 trace 取 7 个时间点，再按公式逐段相减并用五段加性链校验，最后换算成 hus 并与输入 slice、帧时间线时间轴对照。

**自测问题**：
- 示例里哪一段最大？它对应哪个环节？（答：`consumeToGpuComplete` 与 `gpuCompleteToPresent` 各 6ms，前者应用渲染、后者合成呈现。）
- 如果 trace 里只有 `deliveryTime` 和 `presentTime`，能算出完整的七段吗？（答：不能，至少缺 read/consume/finish，无法拆分。）

---

## Stage 5：统计与慢事件——KLL 草图、20000 样本上限、200ms/60s 限频

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\LatencyAggregator.cpp` 行 **31-43**、**90-107**、**128-167**、**169-257**。

**先看什么（带着问题）**：
1. 为什么要建 14 个 KLL 草图？精度是多少？
2. `MAX_EVENTS_FOR_STATISTICS` 是多少？到了上限会怎样？
3. 慢事件的默认阈值和上报间隔是多少？怎么判？
4. `mLastSlowEventTime` 用的是 `readTime` 还是 `eventTime`？与 elapsed 计算的基准一致吗？
5. `pullData` 拉取后会对草图做什么？

**答案要点（读完核对）**：
1. DOWN 与 MOVE 各 7 个槽位（`SketchIndex::SIZE = 7`），共 14 个；`options.set_inv_eps(100)`（行 102）表示求 1% 精度，而非默认 0.1%。
2. 行 43 `MAX_EVENTS_FOR_STATISTICS = 20000`；行 130-132 达到上限直接 return，不再采样。注释（行 37-42）说序列化 14 个草图约 1ms，太频繁会伤性能。
3. 行 57 默认 200ms，行 59 默认 60000ms；`processSlowEvent`（行 208-257）用 `endToEndLatency = presentTime - eventTime` 与阈值比（行 219-221），未超就跳过；超了再看距上次上报是否满间隔（行 226-227），不满只累加 `mNumSkippedSlowEvents`（行 228）。
4. 行 255 `mLastSlowEventTime = timeline.readTime`，但行 226 的 elapsed 用 `timeline.eventTime - mLastSlowEventTime`——两者基准不同，读码时别想当然。
5. `pullData`（行 169）序列化后对每个草图 `Reset()`（约行 199-202），并把 `mNumSketchEventsProcessed` 清零（行 204），即「拉取即清空」。

> **限频演算**：三个慢事件 endToEnd 分别 250/300/210ms，间隔 10s、5s。第一个上报并把 `mLastSlowEventTime=readTime`；第二个、第三个都因间隔 <60s 被跳过，只累加 `mNumSkippedSlowEvents`。最终 statsd 只看到一条上报，携带「跳过 2 次」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Agg as LatencyAggregator.cpp
    participant Sketch as 14 个 KLL 草图
    participant Statsd as statsd
    participant Flag as input_native_boot flag
    Agg ->> Sketch: 28-36 与 102 DOWN 与 MOVE 各 7 槽位 共 14 个 inv_eps 100
    Agg ->> Agg: 130-132 达到 MAX_EVENTS_FOR_STATISTICS 20000 直接 return
    Agg ->> Agg: 208 processSlowEvent 用 presentTime 减 eventTime 得 endToEndLatency 219-221
    alt endToEnd 超过阈值 200ms
        Agg ->> Agg: 226-227 检查距上次上报是否满 60s
        alt 间隔不足 60s
            Agg ->> Agg: 228 只累加 mNumSkippedSlowEvents
        else 间隔已满
            Agg ->> Statsd: 243-252 上报 SLOW_INPUT_EVENT_REPORTED
            Agg ->> Agg: 255 mLastSlowEventTime 设为 timeline.readTime
        end
    else 未超阈值
        Agg ->> Agg: 跳过慢事件分支
    end
    Agg ->> Flag: 46-75 可由 server configurable flag 覆盖默认值 57 与 59
    Statsd ->> Agg: 169 pullData 拉取草图
    Agg ->> Sketch: 199-202 对每个草图 Reset 并在 204 清零 mNumSketchEventsProcessed
    Agg -->> Statsd: 返回 INPUT_EVENT_LATENCY_SKETCH 14 个草图
    Note over Agg: 226 elapsed 用 timeline.eventTime 减 mLastSlowEventTime 而后者取 readTime 基准不同
```
**看图要点**：默认 200ms 阈值加 60s 间隔限频，被跳过的次数累积在 `mNumSkippedSlowEvents`；`pullData` 拉取即清空草图，`mLastSlowEventTime` 与 elapsed 的基准不同。

**自测问题**：
- 草图里存的值单位是什么？（答：百微秒 hus。）
- 200ms 阈值能改吗？（答：能，`input_native_boot` 下的 server configurable flag 可覆盖，行 46-75。）

---

## Stage 6：过滤与可观测性——数据为什么缺失、去哪儿看

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **394-441**、**5478-5479**、**1682**、**3262-3265**；
- `源码根目录\frameworks\native\services\surfaceflinger\FrameTimeline\FrameTimeline.cpp` 行 **19**、**625-694**、**748**。

**先看什么（带着问题）**：
1. 哪些连接不参与统计？为什么排除手势 monitor？
2. `shouldReportFinishedEvent` 排除了哪几类事件？
3. `LatencyTracker` 自己有 ATRACE 吗？
4. `dumpsys input` 里延迟信息从哪来？
5. FrameTimeline 用哪个 ATRACE tag、往 Perfetto 写什么事件？

**答案要点（读完核对）**：
1. 行 394-405 `shouldReportMetricsForConnection`：`connection.monitor` 排除（monitor 收所有事件会严重扭曲统计）；`!connection.responsive` 排除（ANR 有独立指标）。
2. 行 407-441：被 transmuted（`inputEventId != resolvedEventId`）、id 为 `INVALID_INPUT_EVENT_ID`、`isSynthesized()`（注入事件，行 418）、按键 CANCEL、motion CANCEL/HOVER_EXIT 都排除；最后再过连接检查（行 437）。
3. 没有。`LatencyTracker.cpp` 中没有 ATRACE 调用，它的出口是 dump 与 statsd；systrace 的输入 slice 来自 `InputDispatcher` 的 `ATRACE_CALL()`（行 1682）与 `ATRACE_NAME`（行 3262-3265）。
4. 行 5478-5479 把 `mLatencyTracker.dump(INDENT2)` 与 `mLatencyAggregator.dump(INDENT2)` 拼进 dump。`LatencyTracker::dump`（行 168）输出两个容器大小；`LatencyAggregator::dump`（行 259）输出每个草图的计数/大小与慢事件计数。
5. `FrameTimeline.cpp` 行 19 `#define ATRACE_TAG ATRACE_TAG_GRAPHICS`；行 625 `tracePredictions`、行 661 `traceActuals` 通过 `FrameTimelineDataSource::Trace`（行 665）写 Perfetto `frame_timeline_event`（行 684）；Token 预测处行 748 有 `ATRACE_CALL()`。

| 观测手段 | 入口 | 产出 |
|---|---|---|
| `dumpsys input` | `InputDispatcher.cpp` 行 5478-5479 | 容器大小、草图计数、慢事件计数 |
| statsd pull | `LatencyAggregator.cpp` 行 99-100 / 169 | `INPUT_EVENT_LATENCY_SKETCH`（14 草图） |
| statsd push | `LatencyAggregator.cpp` 行 243-252 | `SLOW_INPUT_EVENT_REPORTED`（>200ms） |
| systrace/Perfetto | `InputDispatcher.cpp` 1682/3262-3265；`FrameTimeline.cpp` 665/748 | 输入 slice + 帧时间线 |

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Disp as InputDispatcher.cpp
    participant Filter as shouldReportFinishedEvent
    participant Tracker as LatencyTracker
    participant Agg as LatencyAggregator.cpp
    participant Dump as dumpsys input
    participant Frame as FrameTimeline.cpp
    participant Perfetto as Perfetto
    Disp ->> Filter: 394-405 先过 shouldReportMetricsForConnection
    alt connection.monitor 或 connection.responsive 为假
        Filter -->> Disp: 排除 不计入统计
    else 连接合格
        Filter ->> Filter: 407-441 排除 transmuted 与 INVALID_INPUT_EVENT_ID 与 isSynthesized 418 与 CANCEL 与 HOVER_EXIT
        Filter ->> Tracker: 437 连接检查通过后交给采集
    end
    Disp ->> Dump: 5478-5479 拼入 mLatencyTracker.dump 与 mLatencyAggregator.dump
    Dump ->> Tracker: 168 输出两个容器大小
    Dump ->> Agg: 259 输出每个草图计数大小与慢事件计数
    Note over Tracker: LatencyTracker.cpp 没有 ATRACE 调用 出口只有 dump 与 statsd
    Disp ->> Perfetto: 1682 ATRACE_CALL 与 3262-3265 ATRACE_NAME 输出输入 slice
    Frame ->> Perfetto: 19 ATRACE_TAG_GRAPHICS 625 tracePredictions 661 traceActuals 665 写 frame_timeline_event 684
    Frame ->> Frame: 748 Token 预测处 ATRACE_CALL
    Agg ->> Perfetto: 99-100 与 169 statsd pull 输出 14 草图也可反序列化
    Note over Dump: dumpsys input 看不到 P99 分位数 只有计数与大小 分位数要拉 statsd 草图
```
**看图要点**：monitor、不响应连接、注入与 CANCEL 等事件被过滤掉；可观测性分三路——`dumpsys input` 看计数、statsd 拉草图算分位数、Perfetto 看输入 slice 与帧时间线。

**自测问题**：
- 注入事件的延迟为什么统计不到？（答：`isSynthesized()` 被行 418 排除。）
- `dumpsys input` 能看到 P99 分位数吗？（答：看不到，dump 只给计数/大小；分位数要拉 statsd 草图反序列化。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **七段不能全加**：`consumeToFinish` 与 `consumeToGpuComplete` 都从 `consumeTime` 起算，重叠；加性链只有五段。
2. **成熟阈值不是固定 5 秒**：`5000 × HwTimeoutMultiplier()`（`LatencyTracker.cpp` 行 39-41），与输入 ANR 共用倍率。
3. **`LatencyTracker` 没有 ATRACE**：systrace 的输入 slice 来自 `InputDispatcher`；别在 LatencyTracker 里找 trace 标签。
4. **不是所有事件都进统计**：注入（synthesized）、monitor、不响应连接、CANCEL/HOVER_EXIT、被 transmuted 的都被排除。
5. **慢事件不是每条都报**：200ms 阈值 + 60 秒间隔限频（行 57/59/226-228）。
6. **`mLastSlowEventTime` 用 readTime，elapsed 用 eventTime**：两者基准不同，容易算错间隔。
7. **`isComplete()` 要两组时间线**：只回 finish 不回图形时间线，样本会被跳过，线上样本数因此少于事件数。
8. **`ns2hus` 是百微秒**：2ms 在草图里是 20，不是 2000，也不是 2000000。
9. **拉取即清空**：`pullData` 后草图 `Reset()`，两次拉取之间才是增量。
10. **行号偏移**：专题 `LatencyTracker.cpp` 行 148 是 `reportAndPruneMatureRecords`，本文实测也是 148；`processStatistics` 内部语句相差 1 行属正常，按方法名对齐。

---

## 通关标准

- 能不看代码写出七段公式，并说明哪五段可加、为什么 `consumeToFinish` 不可加。
- 能独立用一条 trace 的 7 个时间点手算出 16ms 的 `endToEnd`，并指出示例中哪段最大、对应哪个环节。
- 能在源码里指出三个采集入口（4112 / 3590 / 5776）、成熟裁剪（148-166）、统计过滤（394-441）。
- 能回答全部自测问题，尤其是「为什么统计不到注入事件」和「`dumpsys input` 为何看不到 P99」。

---

## 回到专题

读完回到 [`输入延迟与性能分析.md`](../10_latency_perf/输入延迟与性能分析.md)：

- 第 1 章「功能说明与设计理念」——对照 Stage 1-2，核对「为什么等成熟」「为什么用 multimap」。
- 第 2 章 2.1-2.6——逐段对照本文 Stage 1-6；2.4 的完整演算与 Stage 4 可互相校验。
- 第 3 章「执行流程」——用时序图复核「采集 → 裁剪 → 七段 → 上报」。
- 第 4 章 Q1/Q2/Q3/Q4/Q7/Q8——重点检验七段公式、成熟判定、排除项、慢事件、图形时间线、systrace 标签。
- 第 8 章 8.3「版本差异」——看 `LatencyTracker`/`LatencyAggregator` 的引入版本与统计口径演进。
- 相邻专题：ANR 见 `ims/08_input_anr`（共用 5000ms 基准），注入过滤见 `ims/09_injection_keymap`，帧预算与合成见 `sf/06_performance`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
