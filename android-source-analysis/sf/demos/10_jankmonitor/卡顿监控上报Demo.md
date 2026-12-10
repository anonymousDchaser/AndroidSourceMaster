# Demo 10：帧级卡顿监控与上报（FrameTimeline + TimeStats 全链路）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应：`sf/07` 案例 10「厂商级卡顿监控上报（FrameTimeline 扩展）」
> 落地方式：SF 侧 display 帧聚合（C++ 补丁）+ 系统服务解析上报（Java）+ statsd 拉取
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 平台分支）
> 一句话：卡顿监控不是"自己写个 Choreographer 打点"，而是**复用 SF 已有的 FrameTimeline 判定结果**——App 段、SF 段、HWC 段的时间戳和 jank 归因，SF 已经算好了，你要做的是"取出来、算指标、送上去"。

---

## 一、场景与需求

### 1.1 双视角

| 视角 | 真实问题 | 现有手段的不足 |
|---|---|---|
| 手机 | 线上卡顿率、OTA 对比、用户投诉"滑动卡"却复现不了 | Choreographer 只看 App 侧；atrace 不能线上跑；logcat 无结构；缺 jank 归因 |
| 车机 | 仪表 60fps 必须稳，倒车影像首帧要快 | 仪表与中控是两个 Display，指标必须分屏 |
| 车机 | DVR 预览掉帧、回放花屏 | 需要区分 App 段慢还是 SF 段慢 |
| 车机 | 多屏同时合成时偶发卡顿 | 需要 display 帧口径，而不是按 App 图层口径 |

核心诉求一句话：**要知道"哪块屏、哪个 App、哪一类原因、多严重"，并且能在线上长期跑。**

### 1.2 痛点

1. 只有 App 侧 `Choreographer` 打点，看不到 SF/HWC 段，归因不了。
2. 用 `atrace` 抓 trace 很准，但线上不可用（数据量大、需人工分析）。
3. `dumpsys SurfaceFlinger` 输出是文本，没有聚合口径，几百个图层读不完。
4. 各家自己定义"卡顿率"，跨版本不可比。
5. 采样频率、上报体积、隐私合规互相打架；监控代码不小心改了合成行为，反而把设备搞卡。

### 1.3 验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| B1 | 卡顿率准确性 | 与 `dumpsys --frametimeline -jank` 逐帧对账 | 偏差 < 1% |
| B2 | 归因覆盖率 | 能落到 App/SF-CPU/SF-GPU/HAL 之一 | > 95% |
| B3 | 监控开销 | 采集线程 CPU 占用 | < 0.3% |
| B4 | 上报体积 | 单设备单日 | < 200 KB |
| B5 | 采样时延 | 从卡顿发生到本地可见 | ≤ 60 s |
| B6 | 多屏可分 | 按 Display 分别统计 | 支持 |
| B7 | 回退一致性 | 关属性后与原生完全一致 | 100% |

B1 是最关键的一条：**监控自己算的卡顿率必须能和系统原生判定对账**，否则所有结论都不可信。

### 1.4 链路拆解

```mermaid
graph TD
    A["App Choreographer 拿到 vsyncId"]
    A --> B["SurfaceControl setFrameTimelineVsync"]
    B --> C["BLASTBufferQueue 随事务带上"]
    C --> D["SF setFrameTimelineInfo 记录到 Layer"]
    D --> E["SF setSfWakeUp 与 setSfPresent"]
    E --> F["FrameTimeline 判定 JankType"]
    F --> G["TimeStats 累计计数与直方图"]
    G --> H["dumpsys 与 statsd 输出"]
    H --> I["监控服务解析聚合并上报"]
```

后面二、三两章就是把这张图逐段拆开讲。

---

## 二、AOSP 原生实现全景

### 2.1 角色与数据结构

| 结构 | 位置（已核实） | 作用 |
|---|---|---|
| `JankType` 枚举 | `frameworks/native/libs/gui/include/gui/JankInfo.h` 行 22-49 | jank 归因位掩码 |
| `JankClassificationThresholds` | `FrameTimeline/FrameTimeline.h` 行 103-110 | 判定阈值（present 2ms / deadline 0ms / start 2ms） |
| `SurfaceFrame` | `FrameTimeline/FrameTimeline.h` 行 151 | 单个图层的一帧（App 段） |
| `DisplayFrame` | `FrameTimeline/FrameTimeline.h` 行 369 | 一次 vsync 的显示帧（SF 段 + 包含的 SurfaceFrame） |
| `FrameTimeline` | `FrameTimeline/FrameTimeline.h` 行 355 | 环形缓冲 + 判定 + dumpsys + perfetto |
| `TimeStats` | `TimeStats/TimeStats.h` 行 41 | 聚合计数与直方图，statsd 原子数据源 |

**层次关系**：一个 `DisplayFrame` 对应一次 VSync，里面挂若干 `SurfaceFrame`；`DisplayFrame` 判 SF 段 jank，`SurfaceFrame` 判 App 段 jank 并继承 DisplayFrame 的结论。`TimeStats` 是二者的"下游统计器"。

### 2.2 时间戳从哪来

```mermaid
sequenceDiagram
    participant APP as 应用Choreographer
    participant SC as SurfaceControl
    participant BBQ as BLASTBufferQueue
    participant SF as SurfaceFlinger
    participant FT as FrameTimeline

    APP->>SC: doFrame 拿到 vsyncId 与 deadline
    SC->>BBQ: setFrameTimelineVsync 随事务提交
    BBQ->>SF: 事务携带 FrameTimelineInfo
    SF->>FT: setFrameTimelineInfo 记到 Layer
    SF->>FT: setSfWakeUp 与 setSfPresent 记录起止
    FT->>FT: present fence 信号后判定 jank
```

三段时间的语义（源码注释 `FrameTimeline.h` 行 418-422 写得很清楚）：

- `startTime`：SF 醒来处理事务与 buffer 更新的时刻；
- `endTime`：SF 把合成好的帧送给 Display 的时刻；
- `presentTime`：帧真正上屏的时刻（由 present fence 信号时间给出）。

App 侧则通过 `Choreographer.getVsyncId()`（`Choreographer.java` 行 727）与 `getFrameDeadline()`（行 738）拿到预测值；`FrameData` 构造函数（行 1127-1142）把 `VsyncEventData.FrameTimeline` 转成 Java 对象。这条链上任何一环丢了 vsyncId，`PredictionState` 就会是 `None`，该帧**无法判定 jank**（见 2.4）。

### 2.3 源码片段 1：jank 归因枚举

```cpp
// frameworks/native/libs/gui/include/gui/JankInfo.h 行 21-49
// Jank information tracked by SurfaceFlinger(SF) for perfetto tracing and telemetry.
enum JankType {
    // No Jank
    None = 0x0,
    // Jank that occurs in the layers below SurfaceFlinger
    DisplayHAL = 0x1,
    // SF took too long on the CPU
    SurfaceFlingerCpuDeadlineMissed = 0x2,
    // SF took too long on the GPU
    SurfaceFlingerGpuDeadlineMissed = 0x4,
    // Either App or GPU took too long on the frame
    AppDeadlineMissed = 0x8,
    // Vsync predictions have drifted beyond the threshold from the actual HWVsync
    PredictionError = 0x10,
    // Janks caused due to the time SF was scheduled to work on the frame
    // Example: SF woke up too early and latched a buffer resulting in an early present
    SurfaceFlingerScheduling = 0x20,
    // A buffer is said to be stuffed if it was expected to be presented on a vsync but was
    // presented later because the previous buffer was presented in its expected vsync. This
    // usually happens if there is an unexpectedly long frame causing the rest of the buffers
    // to enter a stuffed state.
    BufferStuffing = 0x40,
    // Jank due to unknown reasons.
    Unknown = 0x80,
    // SF is said to be stuffed if the previous frame ran longer than expected resulting in the case
    // where the previous frame was presented in the current frame's expected vsync. This pushes the
    // current frame to the next vsync. The behavior is similar to BufferStuffing.
    SurfaceFlingerStuffing = 0x100,
};
```

这是**位掩码不是互斥枚举**：一帧可以同时是 `AppDeadlineMissed | SurfaceFlingerCpuDeadlineMissed`。所以所有统计代码都必须用 `&` 判断，不能 `==`。

十个值分成三类：

- **谁慢了**：`AppDeadlineMissed`（App/GPU 慢）、`SurfaceFlingerCpuDeadlineMissed`、`SurfaceFlingerGpuDeadlineMissed`、`DisplayHAL`（SF 以下的 HAL 慢）。
- **时间基准错了**：`PredictionError`（vsync 预测漂移）、`SurfaceFlingerScheduling`（SF 醒得太早/太晚）。
- **排队导致的连锁**：`BufferStuffing`、`SurfaceFlingerStuffing`，以及兜底的 `Unknown`。

归因统计的价值就在这里：同样是"卡了一帧"，是 App 画得慢还是 SF 合成慢，优化方向完全相反。

### 2.4 源码片段 2：判定阈值

```cpp
// frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.h 行 103-110
struct JankClassificationThresholds {
    // The various thresholds for App and SF. If the actual timestamp falls within the threshold
    // compared to prediction, we treat it as on time.
    nsecs_t presentThreshold = std::chrono::duration_cast<std::chrono::nanoseconds>(2ms).count();
    nsecs_t deadlineThreshold = std::chrono::duration_cast<std::chrono::nanoseconds>(0ms).count();
    nsecs_t startThreshold = std::chrono::duration_cast<std::chrono::nanoseconds>(2ms).count();
};
```

三个阈值决定了"多晚才算晚"：

- `presentThreshold = 2ms`：实际上屏时间与预测相差超过 2ms，判为 Late/Early Present。2ms 大约是 60Hz 周期（16.67ms）的 1/8，足够容忍测量抖动，又不会漏掉真实偏移。
- `deadlineThreshold = 0ms`：**完成时间只要超过预测 deadline 就算 Late Finish**，没有任何宽容。这是"硬 deadline"语义。
- `startThreshold = 2ms`：SF 开始处理的时刻偏移超过 2ms 才算 Late/Early Start。

**注意 2ms 是硬编码默认值**，通过构造函数可被覆盖（`FrameTimeline` 构造函数行 452 带默认参数 `JankClassificationThresholds thresholds = {}`）。厂商若要放宽，应改这里而不是改判定逻辑。

### 2.5 源码片段 3：App 段判定

```cpp
// frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp 行 497-545
void SurfaceFrame::classifyJankLocked(int32_t displayFrameJankType, const Fps& refreshRate,
                                      nsecs_t& deadlineDelta) {
    if (mActuals.presentTime == Fence::SIGNAL_TIME_INVALID) {
        // Cannot do any classification for invalid present time.
        mJankType = JankType::Unknown;
        deadlineDelta = -1;
        return;
    }

    if (mPredictionState == PredictionState::Expired) {
        // We classify prediction expired as AppDeadlineMissed as the
        // TokenManager::kMaxTokens we store is large enough to account for a
        // reasonable app, so prediction expire would mean a huge scheduling delay.
        mJankType = JankType::AppDeadlineMissed;
        deadlineDelta = -1;
        return;
    }

    if (mPredictionState == PredictionState::None) {
        // Cannot do jank classification on frames that don't have a token.
        return;
    }

    deadlineDelta = mActuals.endTime - mPredictions.endTime;
    const nsecs_t presentDelta = mActuals.presentTime - mPredictions.presentTime;
    const nsecs_t deltaToVsync = refreshRate.getPeriodNsecs() > 0
            ? std::abs(presentDelta) % refreshRate.getPeriodNsecs()
            : 0;

    if (deadlineDelta > mJankClassificationThresholds.deadlineThreshold) {
        mFrameReadyMetadata = FrameReadyMetadata::LateFinish;
    } else {
        mFrameReadyMetadata = FrameReadyMetadata::OnTimeFinish;
    }
```

这段是 App 段的入口，三件事：

1. **presentTime 无效直接 Unknown**。fence 没信号（比如 buffer 被丢弃）就没法判，标 `Unknown` 而不是硬猜。
2. **Prediction 过期按 `AppDeadlineMissed` 处理**。注释给了理由：`TokenManager` 保存 500 个 token（`FrameTimeline.h` 行 352 `kMaxTokens = 500`），能覆盖一个正常 App 的预测窗口；过期说明调度延迟已经大到离谱，所以直接算 App 慢。
3. **没有 token 就 return**。`PredictionState::None` 意味着 App 没带 vsyncId（老版本 App 或自绘 Surface），这类帧**不参与 App 段判定**——这是统计口径必须知道的前提，否则会低估卡顿率。

`deadlineDelta = actualEnd - predictedEnd`，只与 0 比较：大于 0 即 `LateFinish`。

后半段按 Present/Finish 两个维度做四象限判定（`FrameTimeline.cpp` 行 546-600）：Present 准时一律 `None`；Early + OnTimeFinish 时，若 `deltaToVsync` 落在 0 或整周期附近判 `SurfaceFlingerScheduling`，否则判 `PredictionError`；Early + LateFinish 判 `Unknown`；Late Present 且 `mPredictions.endTime <= mLastLatchTime` 判 `BufferStuffing`。

这里有两个很讲究的设计：

- **`deltaToVsync = |presentDelta| % vsyncPeriod`**：把偏移对周期取模。如果余数接近 0 或接近一个周期，说明偏移量恰好是整数个 vsync —— 这是"预测基准错了/整帧错位"，判 `SurfaceFlingerScheduling`；如果余数落在中间，说明是随机抖动，判 `PredictionError`。用 `>` 与 `>=` 的组合覆盖了"刚好卡在周期边界"的浮点误差。
- **Buffer Stuffing 的前置条件**：`mPredictions.endTime <= mLastLatchTime`，即"本帧的预测完成时间早于上一帧被 latch 的时间"——说明本帧本来就是迟到的，只是被上一帧占住了 vsync 位置。这跟我们直觉的"App 慢"不同，所以单独归一类，避免污染 App 归因。

### 2.6 源码片段 4：SF 段判定与 GPU 归因

```cpp
// frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp 行 889-935
void FrameTimeline::DisplayFrame::classifyJank(nsecs_t& deadlineDelta, nsecs_t& deltaToVsync,
                                               nsecs_t previousPresentTime) {
    if (mPredictionState == PredictionState::Expired ||
        mSurfaceFlingerActuals.presentTime == Fence::SIGNAL_TIME_INVALID) {
        // Cannot do jank classification with expired predictions or invalid signal times. Set the
        // deltas to 0 as both negative and positive deltas are used as real values.
        mJankType = JankType::Unknown;
        deadlineDelta = 0;
        deltaToVsync = 0;
        return;
    }

    // Delta between the expected present and the actual present
    const nsecs_t presentDelta =
            mSurfaceFlingerActuals.presentTime - mSurfaceFlingerPredictions.presentTime;
    // Sf actual end time represents the CPU end time. In case of HWC, SF's end time would have
    // included the time for composition. However, for GPU composition, the final end time is max(sf
    // end time, gpu fence time).
    nsecs_t combinedEndTime = mSurfaceFlingerActuals.endTime;
    if (mGpuFence != FenceTime::NO_FENCE) {
        combinedEndTime = std::max(combinedEndTime, mGpuFence->getSignalTime());
    }
    deadlineDelta = combinedEndTime - mSurfaceFlingerPredictions.endTime;
```

这段最关键的一句话在注释里：**"for GPU composition, the final end time is max(sf end time, gpu fence time)"**。

- HWC 合成时，SF 的 `endTime` 已经包含了合成本身，直接用。
- GPU（Client）合成时，SF 把命令交给 GPU 就返回了，真正的完成时刻是 GPU fence 信号时间。所以要取 `max(sfEnd, gpuFenceSignal)`，否则会把"GPU 还在画"误判成准时。

这就是为什么 `SFCpuDeadlineMissed` 与 `SFGpuDeadlineMissed` 能分开：判定时看 `mGpuFence` 是否存在、以及 `endTime - startTime` 是否短于一个 vsync 周期。

```cpp
// frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp 行 990-1004
                    if (mGpuFence != FenceTime::NO_FENCE &&
                        mSurfaceFlingerActuals.endTime - mSurfaceFlingerActuals.startTime <
                                mRefreshRate.getPeriodNsecs()) {
                        // If SF was in GPU composition and the CPU work finished before the vsync
                        // period, classify it as GPU deadline missed.
                        mJankType = JankType::SurfaceFlingerGpuDeadlineMissed;
                    } else {
                        mJankType = JankType::SurfaceFlingerCpuDeadlineMissed;
                    }
```

**CPU/GPU 归因的判据**：有 GPU fence 且 `endTime - startTime < 一个 vsync 周期`，说明 SF 自己的 CPU 工作很快、是 GPU 拖了后腿 → `SFGpuDeadlineMissed`；否则 → `SFCpuDeadlineMissed`。

这个判据有天然局限：一个 vsync 周期内既做 CPU 又等 GPU 时，会被归到 GPU。做归因报表时要注明口径，不要让优化团队互相甩锅。

### 2.7 源码片段 5：TimeStats 的聚合口径

```cpp
// frameworks/native/services/surfaceflinger/TimeStats/TimeStats.cpp 行 768-800
static const constexpr int32_t kValidJankyReason = JankType::DisplayHAL |
        JankType::SurfaceFlingerCpuDeadlineMissed | JankType::SurfaceFlingerGpuDeadlineMissed |
        JankType::AppDeadlineMissed | JankType::PredictionError |
        JankType::SurfaceFlingerScheduling;

template <class T>
static void updateJankPayload(T& t, int32_t reasons) {
    t.jankPayload.totalFrames++;

    if (reasons & kValidJankyReason) {
        t.jankPayload.totalJankyFrames++;
        if ((reasons & JankType::SurfaceFlingerCpuDeadlineMissed) != 0) {
            t.jankPayload.totalSFLongCpu++;
        }
        if ((reasons & JankType::SurfaceFlingerGpuDeadlineMissed) != 0) {
            t.jankPayload.totalSFLongGpu++;
        }
        // ... DisplayHAL / AppDeadlineMissed / PredictionError / SFScheduling 同理

    }
```

**这是官方卡顿率的计算口径，必须照抄**：

1. `totalFrames++` 无条件累加 —— 分母是"参与统计的帧数"，不是"所有帧"。
2. `if (reasons & kValidJankyReason)` 才算 janky —— **注意 `BufferStuffing`、`SurfaceFlingerStuffing`、`Unknown` 不在 `kValidJankyReason` 里**，它们会单独计数但不算进 `totalJankyFrames`。
3. 各类归因用 `&` 独立判断，所以**同帧可被计入多个桶**，各归因之和 ≥ `totalJankyFrames`。做占比时不能用"各类之和 = 100%"的口径。

所以官方卡顿率 = `totalJankyFrames / totalFrames`。自定义指标若用了别的分母或不同的 jank 集合，就会与系统数据对不上（B1 指标就挂了）。

### 2.8 观测出口

| 出口 | 命令 / 位置 | 特点 |
|---|---|---|
| dumpsys 文本 | `dumpsys SurfaceFlinger --timestats -dump -maxlayers N` | 有计数与直方图，最全 |
| dumpsys 帧明细 | `dumpsys SurfaceFlinger --frametimeline -jank` 或 `-all` | 逐帧，量大 |
| statsd 原子 | atom `10062` 全局、`10063` 按图层 | 结构化，走推送 |
| perfetto | `frametimeline` 数据源 | 离线深度分析 |
| 日志 | `TimeStats` 在 enable 后才累积 | 默认不统计 |

`--frametimeline` 的参数解析在 `FrameTimeline::parseArgs`（`FrameTimeline.cpp` 行 1508-1524），只认 `-jank` 和 `-all`；`--timestats` 的参数解析在 `TimeStats::parseArgs`（行 261-292），只认 `-dump`、`-maxlayers`、`-clear`、`-enable`、`-disable`。**两个命令都不接受"裸参数"**，这是最容易踩的坑。

**环形缓冲**：`FrameTimeline` 只保留最近 `kDefaultMaxDisplayFrames = 64` 个 display 帧（`FrameTimeline.h` 行 505）。也就是说，`--frametimeline` 只能回看 64 帧（60Hz 约 1 秒）。真正的长期数据必须靠 `TimeStats`（累计计数）或 statsd 推送。

---

## 三、原生能力边界

### 3.1 能做

| 能力 | 依据 |
|---|---|
| 逐帧判定 App/SF/HAL 段 jank | `classifyJankLocked` 行 497、`classifyJank` 行 890 |
| 区分 SF CPU / GPU 超时 | 行 1000 的 `mGpuFence` 判据 |
| 累计计数与耗时直方图 | `updateJankPayload` 行 775-800 |
| statsd 结构化上报 | `onPullAtom` 行 246-258，atom 10062/10063 |
| 按 uid/图层/刷新率/gameMode 分桶 | `TimeStatsHelper` 的 `TimeStatsLayer::toString` 行 104-115 |

### 3.2 做不到（含本基线的关键事实）

1. **本基线没有独立的 `JankTracker` 类**。全仓 `grep -rn 'JankTracker'` 在 `frameworks/native` 下无匹配，判定逻辑内联在 `SurfaceFrame::classifyJankLocked` 与 `DisplayFrame::classifyJank`。网上/新版本资料里的 `JankTracker` 若存在，属更高版本或厂商分支，**需核实**。本文一律按本基线的两个函数描述。
2. **不输出 P90/P95**。只有直方图桶（`Histogram::toString` 输出 `%dms=%d`）与计数，百分位要自己从桶累积算。
3. **不保证包名可用**。`TimeStatsLayer::packageName`（`TimeStatsHelper.h` 行 87）可能为空，取决于图层归属与 uid 解析，不能当主键。
4. **没有持久化**。重启清零，`-clear` 也会清零；跨重启对比必须自己落盘。
5. **不能跨进程直接读结构体**。只能走 dumpsys 文本/proto、statsd、perfetto 三条路。
6. **帧明细只留 64 帧**，超过就覆盖；也**不区分"用户可感知"与"技术上超时"**，一帧 `PredictionError` 可能肉眼完全看不出来。

### 3.3 为什么这样设计

判定放在 SF 而不是 App，是因为只有 SF 同时掌握 App 的 vsyncId/deadline、自己的起止时间、HWC 的 present fence，三段时间才能对齐到同一时间轴；用位掩码而非互斥枚举，是因为一帧可能同时"App 慢"且"SF 慢"；用直方图而非百分位，是因为百分位要排序或蓄水池、难做增量，而直方图固定桶、可增量、可序列化；只留 64 帧明细，则是把内存与 dumpsys 耗时控制在可预期范围，长期趋势交给 TimeStats 累计值。

---

## 四、定制方案设计与选型

### 4.1 四种取数方案

| 维度 | A dumpsys 文本解析 | B statsd 拉取 | C SF 内聚合 + vendor dump | D perfetto 离线 |
|---|---|---|---|---|
| 实时性 | 采样周期决定 | 分钟级 | 采样周期决定 | 事后 |
| 数据完整度 | 高（含直方图） | 中（原子字段） | 高 | 最高 |
| 结构化 | 差（要解析文本） | 好 | 中 | 好 |
| 开销 | 中（fork dumpsys） | 低 | 极低 | 高 |
| 需改 AOSP | 否 | 否 | 是 | 否 |
| 线上可用 | 可以 | 推荐 | 推荐 | 不可 |
| 多屏可分 | 要自己拆 | 原子有 display 桶 | 可自定义 | 可以 |

### 4.2 选定：B 为主 + A 兜底 + C 补多屏

- **B（statsd）** 是手机侧的正解：系统已经在 `onPullAtom` 里准备好了 atom 10062/10063，不需要改 SF，功耗与体积都最优。
- **A（dumpsys）** 作为兜底与本地调试手段，也是 B1 对账的唯一途径。
- **C（SF 聚合）** 只在车机这种"必须按 Display 分口径、且 statsd 原子字段不够用"的场景启用，成本是一个文件级原子结构 + 一个 dump 参数。

代价对比：

| 方案 | 开发量 | 每帧开销 | 数据延迟 | 风险 |
|---|---|---|---|---|
| B | 小 | 0（系统已算） | 分钟级 | 原子字段可能被裁剪 |
| A | 小 | 一次 fork + 文本解析 | 采样周期 | dumpsys 慢时影响 SF |
| C | 中 | 3-5 次原子加 | 采样周期 | 改 SF，需严格属性开关 |
| D | 大 | 高 | 事后 | 线上不可用 |

### 4.3 架构

```mermaid
graph TD
    SF["SurfaceFlinger FrameTimeline"]
    TS["TimeStats 累计与直方图"]
    AGG["vendor 聚合 display 帧"]
    DS["dumpsys 文本与 vendor 参数"]
    ST["statsd 原子 10062 与 10063"]
    SVC["JankMonitorService 系统服务"]
    UP["上报通道 文件或网络"]
    DASH["云端看板与告警"]

    SF --> TS
    SF --> AGG
    TS --> DS
    AGG --> DS
    TS --> ST
    DS --> SVC
    ST --> SVC
    SVC --> UP
    UP --> DASH
```

### 4.4 影响面

| 模块 | 文件 | 改动 | 回归点 |
|---|---|---|---|
| SF 判定 | `FrameTimeline.cpp` | 新增聚合与 dump 分支 | 判定结果不变 |
| 系统服务 | 新增 `JankMonitorService` | 解析与上报 | 无常驻 wakelock |
| dumpsys | `SurfaceFlinger.cpp` | 不加（复用 `parseArgs`） | 命令兼容 |
| statsd | 不改 | 复用 atom | 拉取频率受限 |

**硬约束**：聚合代码只能"读判定结果 + 原子加"，不得改变 `mJankType`、不得加锁、不得在合成线程做 IO。

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 含义 | 默认 | 回退 |
|---|---|---|---|
| `persist.sys.sf.demo.jankmonitor` | 启用 vendor 聚合与监控服务 | `0` | 完全走原生 |
| `persist.sys.sf.demo.jank_interval` | 采样周期（秒） | `60` | 可调 |
| `persist.sys.sf.demo.jank_maxlayers` | 单次 dump 最大图层数 | `10` | 控制体积 |

### 5.2 Java：dumpsys 解析器（可编译）

```java
// frameworks/base/services/core/java/com/android/server/jank/JankStatsParser.java
package com.android.server.jank;

import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 解析 dumpsys SurfaceFlinger --timestats -dump，汇总为设备级口径。
 * 设备级 = 所有图层段求和，与 statsd atom 10062 的口径一致；按图层归因需另行切段。
 */
public final class JankStatsParser {
    /** 字段与 TimeStatsHelper.cpp 行 83-115 的输出键一一对应。 */
    public static final class Snapshot {
        public int total, janky, sfLongCpu, sfLongGpu, sfUnattributed,
                   appUnattributed, sfScheduling, sfPredictionError, appBufferStuffing;
        public int p50Ms, p90Ms;

        public double jankRate() {
            return total <= 0 ? 0d : (double) janky / total;
        }
    }

    private static final Pattern KV = Pattern.compile("^\\s*(\\w+)\\s*=\\s*(-?\\d+)\\s*$");
    private static final Pattern BUCKET = Pattern.compile("(\\d+)ms=(\\d+)");

    private JankStatsParser() {}

    public static Snapshot parse(String dump) {
        Snapshot s = new Snapshot();
        int[] hist = new int[1024];       // 桶上限 1024ms
        boolean wantHist = false;
        boolean hasHist = false;

        for (String line : dump.split("\n")) {
            String t = line.trim();
            if (t.startsWith("present2present histogram")) {
                wantHist = true;
                continue;
            }
            if (wantHist && t.contains("ms=")) {          // 桶形如 16ms=700
                Matcher m = BUCKET.matcher(t);
                while (m.find()) {
                    int b = Integer.parseInt(m.group(1));
                    if (b < hist.length) {
                        hist[b] += Integer.parseInt(m.group(2));
                    }
                }
                wantHist = false;
                hasHist = true;
                continue;
            }
            Matcher kv = KV.matcher(line);
            if (!kv.matches()) {
                continue;
            }
            int v = Integer.parseInt(kv.group(2));
            switch (kv.group(1)) {
                case "totalTimelineFrames": s.total += v; break;
                case "jankyFrames": s.janky += v; break;
                case "sfLongCpuJankyFrames": s.sfLongCpu += v; break;
                case "sfLongGpuJankyFrames": s.sfLongGpu += v; break;
                case "sfUnattributedJankyFrames": s.sfUnattributed += v; break;
                case "appUnattributedJankyFrames": s.appUnattributed += v; break;
                case "sfSchedulingJankyFrames": s.sfScheduling += v; break;
                case "sfPredictionErrorJankyFrames": s.sfPredictionError += v; break;
                case "appBufferStuffingJankyFrames": s.appBufferStuffing += v; break;
                default: break;
            }
        }
        if (hasHist) {
            long sum = 0;
            for (int c : hist) {
                sum += c;
            }
            s.p50Ms = percentile(hist, sum, 0.50);
            s.p90Ms = percentile(hist, sum, 0.90);
        }
        return s;
    }

    private static int percentile(int[] hist, long total, double p) {
        long target = (long) Math.ceil(total * p);
        long acc = 0;
        for (int i = 0; i < hist.length; i++) {
            acc += hist[i];
            if (acc >= target) {
                return i;
            }
        }
        return hist.length - 1;
    }
}
```

1. **键名必须与 C++ 严格一致**：`totalTimelineFrames` 是 jank payload 的分母（行 83），图层段的 `totalFrames`（行 112）是另一个口径，混用会让卡顿率凭空变小。
2. **设备级求和 = 系统全局口径**：`TimeStats` 的全局切片就是各图层累加，与 atom 10062 的字段（`TimeStats.cpp` 行 112-125）对得上；要按图层/包名归因，再用 `layerName =`（行 109）切段。
3. **百分位从桶累积算**，桶值本身就是毫秒（`Histogram::toString` 行 68-77 的 `%dms=%d`）。

### 5.3 Java：监控服务（可编译）

```java
// frameworks/base/services/core/java/com/android/server/jank/JankMonitorService.java
package com.android.server.jank;

import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemProperties;
import android.util.Slog;

import java.io.BufferedReader;
import java.io.InputStreamReader;

/** 厂商定制：周期性采集 TimeStats 并回调上报。不持 wakelock，不阻塞主线程。 */
public final class JankMonitorService {
    private static final String TAG = "JankMonitor";
    private static final String PROP_ENABLE = "persist.sys.sf.demo.jankmonitor";
    private static final String PROP_INTERVAL = "persist.sys.sf.demo.jank_interval";
    private static final String PROP_MAXLAYERS = "persist.sys.sf.demo.jank_maxlayers";

    public interface Reporter {
        void onSnapshot(long timestampMs, JankStatsParser.Snapshot snapshot);
    }

    private final Reporter mReporter;
    private HandlerThread mThread;
    private Handler mHandler;

    private final Runnable mTask = new Runnable() {
        @Override
        public void run() {
            try {
                if (SystemProperties.getBoolean(PROP_ENABLE, false)) {
                    mReporter.onSnapshot(System.currentTimeMillis(), collectOnce());
                }
            } catch (Throwable t) {
                Slog.w(TAG, "collect failed", t);
            } finally {
                long sec = Math.max(SystemProperties.getInt(PROP_INTERVAL, 60), 10L);
                mHandler.postDelayed(this, sec * 1000L);   // 下限 10s，避免抢 SF 锁
            }
        }
    };

    public JankMonitorService(Reporter reporter) {
        mReporter = reporter;
    }

    public void start() {
        mThread = new HandlerThread("JankMonitor");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mHandler.post(mTask);
    }

    public void stop() {
        if (mHandler != null) {
            mHandler.removeCallbacksAndMessages(null);
        }
        if (mThread != null) {
            mThread.quitSafely();
        }
    }

    private JankStatsParser.Snapshot collectOnce() throws Exception {
        final int maxLayers = Math.max(1, SystemProperties.getInt(PROP_MAXLAYERS, 10));
        // 必须是 -dump，否则 TimeStats::parseArgs 不输出内容
        final String cmd = "dumpsys SurfaceFlinger --timestats -dump -maxlayers " + maxLayers;
        StringBuilder sb = new StringBuilder();
        Process p = new ProcessBuilder("sh", "-c", cmd).redirectErrorStream(true).start();
        try (BufferedReader br = new BufferedReader(new InputStreamReader(p.getInputStream()))) {
            String line;
            while ((line = br.readLine()) != null) {
                sb.append(line).append('\n');
            }
        } finally {
            p.destroy();
        }
        return JankStatsParser.parse(sb.toString());
    }
}
```

1. **独立 HandlerThread**，绝不在 system_server 主线程 fork dumpsys。
2. **周期下限 10s**：`doDump` 要拿 SF 的 `mStateLock`（1s 超时锁），过频会与合成抢锁。
3. **异常全吞 + 继续调度**：监控挂了不能影响系统。

### 5.4 C++ 补丁：display 帧口径聚合

`TimeStats` 的口径是"按图层"，一个 vsync 里 5 个图层就记 5 次，做"屏幕卡顿率"会偏高。补一个 display 帧口径：

```diff
--- a/frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp
+++ b/frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp
@@ 文件顶部匿名命名空间 @@
+namespace {
+// 厂商定制：display 帧口径聚合，仅观测，不参与判定
+struct VendorJankAgg {
+    std::atomic<uint64_t> total{0};
+    std::atomic<uint64_t> janky{0};
+    std::atomic<uint64_t> appMissed{0};
+    std::atomic<uint64_t> sfCpuMissed{0};
+    std::atomic<uint64_t> sfGpuMissed{0};
+};
+VendorJankAgg gVendorJank;
+} // namespace
+
@@ void FrameTimeline::DisplayFrame::onPresent 行 1014 @@
     for (auto& surfaceFrame : mSurfaceFrames) {
         surfaceFrame->onPresent(signalTime, mJankType, mRefreshRate, deadlineDelta, deltaToVsync);
     }
+    // 厂商定制：persist.sys.sf.demo.jankmonitor 控制，一次性读属性
+    static const bool kVendorEnabled =
+            base::GetBoolProperty("persist.sys.sf.demo.jankmonitor", false);
+    if (kVendorEnabled) {
+        gVendorJank.total.fetch_add(1, std::memory_order_relaxed);
+        if (mJankType != JankType::None) {
+            gVendorJank.janky.fetch_add(1, std::memory_order_relaxed);
+        }
+        if (mJankType & JankType::AppDeadlineMissed) {
+            gVendorJank.appMissed.fetch_add(1, std::memory_order_relaxed);
+        }
+        if (mJankType & JankType::SurfaceFlingerCpuDeadlineMissed) {
+            gVendorJank.sfCpuMissed.fetch_add(1, std::memory_order_relaxed);
+        }
+        if (mJankType & JankType::SurfaceFlingerGpuDeadlineMissed) {
+            gVendorJank.sfGpuMissed.fetch_add(1, std::memory_order_relaxed);
+        }
+    }
 }
@@ FrameTimeline::parseArgs 行 1508 @@
+    if (argsMap.count("-vendor")) {
+        StringAppendF(&result,
+                "VendorJank total=%" PRIu64 " janky=%" PRIu64
+                " app=%" PRIu64 " sfCpu=%" PRIu64 " sfGpu=%" PRIu64 "\n",
+                gVendorJank.total.load(), gVendorJank.janky.load(),
+                gVendorJank.appMissed.load(), gVendorJank.sfCpuMissed.load(),
+                gVendorJank.sfGpuMissed.load());
+    }
```

- **`static const bool`**：属性只在首次进入时读一次，避免每帧 `getprop`。要热更新就改成每次读（成本可接受，libbase 有缓存）。
- **`memory_order_relaxed`**：只做计数，不需要顺序保证，最便宜。
- **放在 `onPresent` 末尾**：此时 `mJankType` 已经由 `classifyJank` 算好（行 1018），读到的就是最终结论。
- **`janky` 用 `!= None`**：与 `TimeStats` 的 `kValidJankyReason` 口径**不同**（后者排除 Stuffing/Unknown）。两套口径并存时要明确标注，否则报表打架。若要与官方对齐，把条件改成 `(mJankType & (AppDeadlineMissed | ...)) != 0`。

dump 命令：

```bash
adb shell dumpsys SurfaceFlinger --frametimeline -vendor
# 预期：VendorJank total=... janky=... app=... sfCpu=... sfGpu=...
```

### 5.5 指标定义与计算

| 指标 | 公式 | 说明 |
|---|---|---|
| 卡顿率 | `jankyFrames / totalTimelineFrames` | 与官方一致，分母只含参与统计的帧 |
| App 归因占比 | `appUnattributed / jankyFrames` | 分子含"App 或 GPU 慢"，不是纯 CPU |
| SF CPU 占比 | `sfLongCpu / jankyFrames` | |
| 严重度 P90 | 直方图累积到 90% 的桶值 | 单位 ms，反映帧间隔分布尾部 |
| 每屏卡顿率 | `VendorJank.janky / VendorJank.total` | display 帧口径，需 5.4 补丁 |

**演算示例**（60Hz，`totalTimelineFrames = 1000`）：

- `jankyFrames = 30` → 卡顿率 3.0%；
- `sfLongCpu = 12`、`sfLongGpu = 6`、`appUnattributed = 15`、`sfPredictionError = 2`；
- 注意 12+6+15+2 = 35 > 30，说明有 5 帧被同时计入两类（位掩码特性），**不能拿占比之和当 100%**；
- `present2present` 直方图累积：16ms 桶 700 帧、17ms 桶 200 帧、33ms 桶 80 帧、50ms 桶 20 帧。总数 1000，90% 分位目标 900 → 700+200 = 900，落在 17ms 桶 → P90 = 17ms。
- 解读：P90 17ms 说明 90% 的帧还在 60Hz 预算内，但 33ms 桶有 80 帧（掉两帧），属于"偶发但明显"的卡顿，应重点看这 80 帧的归因。

### 5.6 上报链路

| 通道 | 频率 | 载荷 | 适用 |
|---|---|---|---|
| 文件轮转 | 60s | 每图层 Snapshot 的 CSV 行 | 车机本地诊断 |
| statsd 推送 | 系统决定 | atom 10062/10063 | 手机线上 |
| 厂商 agent | 60s 批量 | 聚合 JSON | 已有 agent 的项目 |

上报必须做的三件事：**按 uid 去标识化**（不要把包名明文长期存储）、**只传聚合值**（不要传逐帧时间戳）、**采样而非全量**（60s 一次、只传 Top N 图层）。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/jank/JankStatsParser.java` | 新增 | 文本解析（纯 Java） |
| `.../server/jank/JankMonitorService.java` | 新增 | 采样与回调 |
| `frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp` | 修改 | vendor 聚合 |

Java 文件放在 `com.android.server.jank` 包，随 `services.jar` 编译；若放在独立系统 App，需要在 `Android.bp` 加 `platform_apis: true` 与 `privileged: true`。

```bash
m services                                  # Java
m surfaceflinger                            # C++
adb root && adb remount
adb push out/target/product/<device>/system/framework/services.jar /system/framework/
adb push out/target/product/<device>/system/bin/surfaceflinger /system/bin/
adb reboot
adb shell setprop persist.sys.sf.demo.jankmonitor 1
adb shell setprop persist.sys.sf.demo.jank_interval 60
```

**SELinux**：`persist.sys.sf.demo.*` 需给 `surfaceflinger` 与 `system_server` 加 `set_prop`；`JankMonitorService` fork `dumpsys` 需要 `domain_auto_trans` 或直接用 `dumpstate` 域执行。

---

## 七、验证方法

```bash
# 1) 确认 TimeStats 有数据（必须先 -dump）
adb shell dumpsys SurfaceFlinger --timestats -dump -maxlayers 3 | head -30
# 预期：出现 totalTimelineFrames = / jankyFrames = / sfLongCpuJankyFrames = 等行

# 2) 逐帧对账（环形缓冲 64 帧，只够看 1 秒左右）
adb shell dumpsys SurfaceFlinger --frametimeline -jank
# 预期：只列出 janky 的帧，含 "Jank Type : App Deadline Missed" 等文本

# 3) vendor 聚合
adb shell dumpsys SurfaceFlinger --frametimeline -vendor
# 预期：VendorJank total=... janky=...

# 4) 制造一次 App 卡顿：主线程 sleep 200ms 后滑动
#    预期 jankyFrames 增加，且 appUnattributedJankyFrames 同步增加

# 5) trace 佐证
adb shell atrace -t 5 -b 16384 gfx view sched freq > /data/local/tmp/t.txt
# 预期：能看到 doFrame 跨多个 vsync，SurfaceFlinger 段正常

# 6) 清零后再测
adb shell dumpsys SurfaceFlinger --timestats -clear
```

| 指标 | 数据源 | 口径 |
|---|---|---|
| B1 准确性 | `--timestats -dump` 的 `jankyFrames` vs `--frametimeline -jank` 计数 | 同一时间窗内对比，允许 ±1 帧误差 |
| B3 开销 | `top -H -p $(pidof system_server)` 看 JankMonitor 线程 | 采样瞬间峰值，非均值 |
| B4 体积 | 上报文件大小 / 天 | 只算聚合载荷 |
| B5 时延 | 卡顿发生时刻 vs 上报时间戳 | 采样周期 + 解析耗时 |

**注意 `--frametimeline` 的窗口只有 64 帧**（`kDefaultMaxDisplayFrames`）。对账时必须在卡顿发生后 1 秒内抓，否则数据已被覆盖——这是很多人"对不上账"的真实原因。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| `--timestats` 输出为空 | 缺 `-dump` 参数 | 对照 `TimeStats::parseArgs` 行 261 | 命令补 `-dump` |
| `--frametimeline` 无输出 | 缺 `-jank` / `-all` | 对照 `FrameTimeline.cpp` 行 1512-1524 | 补参数 |
| 卡顿率明显偏低 | 大量帧 `PredictionState::None`（无 vsyncId） | `--frametimeline -all` 看 Prediction 列 | 确认 App 走 Choreographer 标准路径 |
| 自算卡顿率与系统差很多 | 分母用了 `totalFrames` 而非 `totalTimelineFrames` | 对比解析键名 | 改解析器（5.2） |
| 各归因占比之和超 100% | 位掩码可多重命中 | 检查是否按 `&` 独立计数 | 报表注明口径，不做归一化 |
| 采样时 SF 卡顿 | dumpsys 频率过高抢锁 | `atrace` 看 `doDump` 耗时 | 周期 ≥ 10s，减小 `-maxlayers` |
| 图纸层维度全为 0 | `packageName` 为空 | `--timestats -dump` 看该字段 | 改用 uid + layerName 做主键 |
| vendor 计数一直不涨 | 属性在进程启动后才置位 | `static const` 只读一次 | 重启 SF 或改成每帧读取 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 采样抢 SF 锁 | 中 | `doDump` 有 1s 超时锁 | 周期 ≥ 10s，`-maxlayers` 限制 |
| 解析器随版本漂移 | 中 | 文本格式变则解析失效 | 解析失败返回空，不抛异常；加版本断言 |
| 隐私合规 | 高 | 包名/uid 属个人信息 | 去标识化，只存哈希 |
| 上报放大功耗 | 中 | 频繁唤醒 | 批量 + 对齐系统唤醒 |
| vendor 聚合与官方口径不一致 | 中 | 两套分母 | 报表标注，或统一到 `kValidJankyReason` |
| 改 SF 引入回归 | 高 | 合成线程 crash 会黑屏 | 只做原子加，属性开关包裹 |

```bash
# 回退（立即生效）
adb shell setprop persist.sys.sf.demo.jankmonitor 0
adb shell setprop persist.sys.sf.demo.jank_interval 60
adb shell getprop persist.sys.sf.demo.jankmonitor   # 预期 0
adb shell dumpsys SurfaceFlinger --frametimeline -jank
# 预期：与原生一致（vendor 计数不再增长，判定结果不变）

# 彻底回退
adb push <原版>/services.jar /system/framework/
adb push <原版>/surfaceflinger /system/bin/
adb reboot
```

回退的判定标准只有一个：**关掉属性后，`--timestats -dump` 的所有计数与原生版本逐字段一致**。不一致说明补丁改到了判定逻辑，必须重做。

---

## 十、延伸问答

### Q1. FrameTimeline 的三个时间戳分别是什么？谁提供？
**考点**：数据来源。
**答案**：
- `startTime` 是 SF 醒来处理事务与 buffer 更新的时刻，`endTime` 是 SF 把合成帧送给 Display 的时刻，`presentTime` 是帧真正上屏的时刻（`FrameTimeline.h` 行 418-422 注释）。
- App 侧提供 vsyncId 与 deadline：`Choreographer.getVsyncId()`（行 727）、`getFrameDeadline()`（行 738），经 `SurfaceControl.setFrameTimelineVsync`（行 4025）随事务传到 `BLASTBufferQueue`（行 649），再到 SF 的 `setFrameTimelineInfo`（行 8464-8478）。
- SF 侧在 `onMessageInvalidate` 里调 `setSfWakeUp`（行 2548），在 present 阶段调 `setSfPresent`（行 3022），后者把 fence 存进 `mPendingPresentFences`。
- 追问：presentTime 从哪来？present fence 的 `getSignalTime()`（`FrameTimeline.cpp` 行 1396-1399）。

### Q2. 卡顿到底是 App 慢还是 SF 慢，源码怎么区分？
**考点**：归因判据。
**答案**：
- App 段：`SurfaceFrame::classifyJankLocked`（行 497）用 `deadlineDelta = actualEnd - predictedEnd` 判 Late Finish，再结合 present 早晚。Late Finish + Late Present → `AppDeadlineMissed`。
- SF 段：`DisplayFrame::classifyJank`（行 890）用 `combinedEndTime = max(sfEnd, gpuFenceSignal)` 与预测比。
- CPU/GPU 分开的判据在行 1000：有 GPU fence 且 `endTime - startTime < 一个 vsync 周期` → `SurfaceFlingerGpuDeadlineMissed`，否则 `SurfaceFlingerCpuDeadlineMissed`。
- 加分项：这个判据在"CPU 与 GPU 同时吃满一个周期"时会误判成 GPU，报表要注明。

### Q3. 为什么官方的卡顿率和你自己算的不一样？
**考点**：口径。
**答案**：
- 官方分母是 `totalTimelineFrames`（`TimeStatsHelper.cpp` 行 83），不是图层段的 `totalFrames`（行 112）。
- 官方分子只算 `kValidJankyReason` 里的六类（`TimeStats.cpp` 行 769-773），**`BufferStuffing`、`SurfaceFlingerStuffing`、`Unknown` 不计入**。
- 归因各桶用 `&` 独立累加，同帧可进多桶，所以"各归因之和"大于等于 `jankyFrames`，占比不能归一到 100%。
- 追问：`PredictionState::None` 的帧压根不参与判定（行 517-521），会稀释卡顿率。

### Q4. 为什么 `--frametimeline` 只能看到一两秒的数据？
**考点**：环形缓冲。
**答案**：
- `FrameTimeline` 只保留 `kDefaultMaxDisplayFrames = 64` 个 display 帧（`FrameTimeline.h` 行 505），`finalizeCurrentDisplayFrame` 里超出就弹旧的。
- 60Hz 下 64 帧 ≈ 1.07 秒；120Hz 下更短。
- 所以长期趋势必须用 `TimeStats` 的累计计数（重启清零）或 statsd 原子，明细只能用于"刚刚那次卡顿"的现场取证。
- 加分项：`setMaxDisplayFrames` 可通过 dumpsys 后门调到 `MAX_ALLOWED_DISPLAY_FRAMES = 2048`（`SurfaceFlinger.h` 行 575 附近），但会占内存，线上不要开。

### Q5. 车机多屏场景怎么保证指标不串屏？
**考点**：display 维度。
**答案**：
- 原生 `TimeStats` 的 key 是 `refreshRate + renderRate + gameMode` 加图层，**不含 displayId**，多屏同刷新率时会混在一起。
- 两个办法：一是用 5.4 的补丁，在 `DisplayFrame::onPresent` 里按 display 聚合（`DisplayFrame` 本身带 `mToken`，可关联到 display）；二是用 perfetto 按 display 拆分。
- 关键是**先确认 `--displays` 里各屏的刷新率与 layerStack**，再决定分桶键，否则会把仪表和中控的数据混着看。
- 加分项：车机仪表通常独立 DisplayDevice 独立合成，卡顿率应单列，不能与中控取平均。

### Q6. 为什么本基线找不到 `JankTracker` 类？
**考点**：版本差异与查证习惯。
**答案**：
- 本基线（Android 13 MTK 分支）在 `frameworks/native` 下 `grep -rn 'JankTracker'` 无匹配，判定逻辑内联在 `FrameTimeline.cpp` 的 `classifyJankLocked`（行 497）与 `classifyJank`（行 890）。
- 网上把 `JankTracker` 说成 SF 的核心类，多半来自更高版本或厂商重构分支；这类信息**必须回源码核实**，否则行号与类名全会错。
- 正确姿势：先 `grep -rn 'enum class JankType'` 找到 `JankInfo.h`，再从 `jankTypeBitmaskToString`（行 105）反查谁设置了 `mJankType`，就能定位到真正的判定函数。

---

> **与其它文档的衔接**：VSync 与帧预算的基础见 `sf/03`；合成路径与 HWC/GPU 分流见 `sf/02`；观测类定制的整体定位见 `sf/07` 案例 10。本文只负责"卡顿数据从哪来、怎么算、怎么送出去"这一段。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
