# 同步时钟与 VSync 刷新机制 · 源码陪读

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[同步时钟与 VSync 刷新机制](../03_vsync_sync/同步时钟与VSync刷新机制.md)
> 前置知识：已读完 `01_overview陪读.md`；会用除法算帧间隔；理解「同一时钟、两条连接」的意思。
> 预计时长：80–100 分钟（含末尾三组数值演算任务）。
> 源码基线：AOSP 源码根目录（Android 13 / TP1A；`build/make/core/version_defaults.mk` 默认版本 TP1A）。
> 陪读定位：读码路线 + 提问脚本。所有行号来自本次真实 Grep/Read；厂商定制处单独标注。本基线是 MTK 深度定制分支，`Scheduler/` 下的相位配置含厂商默认值。

---

## 0. 图 ↔ 源码映射（时钟 → 分发 → 两端消费）

| 原专题的图 | 对应的真实源码锚点 | 读图时带着的问题 |
|---|---|---|
| 1.4 VSync 分发架构图 | `DispSyncSource.cpp:162/203-216` → `EventThread.cpp:251/290/393` → `SurfaceFlinger.cpp:4119/4124` | 「两路连接」在源码里是哪两个句柄？ |
| 2.1 Choreographer 工作模型 | `Choreographer.java:163/187/236/243/266/290/752/999/1244` | 一帧的顺序由哪几行固定？ |
| 2.2 16.6ms 帧预算图 | `Choreographer.java:290` + `VsyncConfiguration.cpp:172-177` | 帧预算是怎么算出来的？高刷走哪支？ |
| 2.4 双缓冲 vs 三缓冲 | `BufferQueueCore.cpp:120/121/122/255-262`、`BufferQueueProducer.cpp:454` | 「第三个槽」在源码里对应什么？ |
| 3.1/3.2 两端帧循环 | `MessageQueue.cpp:39-65` + `SurfaceFlinger.cpp:2248/4114` | App 与 SF 各自的「下一拍」在哪订阅？ |
| 7.1 模块关系图 | `EventThread.cpp:236/290/393`、`FrameTimeline.cpp:829/842/890` | 谁记录、谁判定、谁都不改调度？ |

**核心心智模型**：硬件 vsync → `DispSync` 修正 → `EventThread` 分发两路（带相位）→ App 用 Choreographer 画、SF 用 MessageQueue 合成 → `FrameTimeline` 记账。下面按「源 → 分发 → 消费 → 记账」四步走。

---

## Stage 1：时钟源与相位配置——数值都在这里

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\VsyncConfiguration.cpp` 行 119–143、145–170、172–177、181–193、196–230
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlingerProperties.cpp` 行 39–40
  - `源码根目录\frameworks\native\services\surfaceflinger\sysprop\SurfaceFlingerProperties.sysprop` 行 37–41
- **先看什么（带着问题）**：
  1. App 与 SF 的默认相位偏移分别是多少纳秒？
  2. 高刷分支的判定阈值是什么？60Hz / 120Hz 各走哪支？
  3. `sfOffsetToDuration` 与 `appOffsetToDuration` 的计算公式是什么？
  4. 本基线有没有厂商默认值覆盖 AOSP？
- **答案要点（读完核对）**：
  1. 行 120–121：`vsync_event_phase_offset_ns(1000000)` 与 `vsync_sf_event_phase_offset_ns(1000000)`，即 App 与 SF 默认各 **1ms**（1,000,000ns）。sysprop 定义在 `SurfaceFlingerProperties.sysprop` 行 37–41，读取封装在 `SurfaceFlingerProperties.cpp` 行 39–40。
  2. 行 126–127：高刷 late app = 2,000,000ns（2ms）、late sf = 1,000,000ns（1ms）。行 137–138：`phase_offset_threshold_for_next_vsync_ns` 默认 `max()`，即默认不触发 N+2 逻辑。
  3. 行 172–177 `constructOffsets`：`vsyncDuration < 15ms` 走 `getHighFpsOffsets`，否则 `getDefaultOffsets`。60Hz（16.67ms）走 default，120Hz（8.33ms）走 high fps。
  4. 行 181–183：`sfOffsetToDuration = vsyncDuration - sfOffset`；行 185–193：`appOffsetToDuration = vsyncDuration + (sfOffset - appOffset)`，若结果小于 `vsyncDuration` 则再加一次 `vsyncDuration`。行 214–230 用这两个函数组装 early / earlyGpu / late 三组配置。
  5. **厂商定制**：行 139–143 在 `MTK_SF_CTSONGSI_FIX` 下把 `debug.sf.hwc.min.duration` 默认设为 **23,000,000ns（23ms）**，AOSP 分支为 0。这会改变合成工作时长，排查「明明 16.6ms 却更慢」时要先查这里。
- **自测问题**：高刷分支的阈值是 15ms 还是 16.6ms？60Hz 走哪支？（15ms；60Hz 的 16.67ms 走 default。）

---

## Stage 2：分发——DispSyncSource 与 EventThread

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\DispSyncSource.cpp` 行 149–162、172、184、203–216
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\EventThread.cpp` 行 236–251、290、393、496–498
- **先看什么（带着问题）**：
  1. 软件 vsync 的回调是怎么注册到 `DispSyncSource` 的？
  2. `EventThread` 怎么把自己挂到时钟源上？
  3. 没有消费者时，VSync 开关由谁控制？
- **答案要点（读完核对）**：
  1. `DispSyncSource.cpp` 行 149 构造；行 162 用 `std::bind(&DispSyncSource::onVsyncCallback, ...)` 注册回调；行 203 `onVsyncCallback(vsyncTime, targetWakeupTime, readyTime)`，行 216 `callback->onVSyncEvent(targetWakeupTime, {vsyncTime, readyTime})`——注意传的是 **targetWakeupTime + 两个 vsync 数据**，而不是简单一帧时刻。
  2. `EventThread.cpp` 行 236 构造，行 251 `mVSyncSource->setCallback(this)`；行 393 `onVSyncEvent(...)` 是分发起点；行 290 `createEventConnection` 给 App/SF 建连接。
  3. `DispSyncSource.cpp` 行 172 `setVSyncEnabled(bool)`；`EventThread.cpp` 行 496/498 在无连接等场景调用 `setVSyncEnabled(false/true)`——**按需开关**，不是永远开着。
- **自测问题**：`onVSyncEvent` 的时间参数只有「vsync 时刻」吗？（不是，还有 targetWakeupTime 与 readyTime，见 Stage 2 行 216。）

---

## Stage 3：App 侧消费——Choreographer 的帧循环

- **打开哪个文件**：`源码根目录\frameworks\base\core\java\android\view\Choreographer.java`
- **行号区间**：行 163、187、203、236、243、266、286、290、711、752、851、859、870、999、1216、1244
- **先看什么（带着问题）**：
  1. VSync 从接收器到 `doFrame` 经过哪几行？
  2. 一帧内三类回调的顺序在哪几行落地？有没有「没注册就不执行」的分支？
  3. 下一帧是怎么订阅的？不订阅会怎样？
- **答案要点（读完核对）**：
  1. 行 187 持有 `mDisplayEventReceiver`，行 286 构造 `FrameDisplayEventReceiver`；行 1244 `onVsync(...)`；行 711 `obtainMessage(MSG_DO_FRAME)`，常量在行 163，case 在行 1216；`doFrame` 定义于行 752。
  2. 行 851 INPUT、行 859/863 ANIMATION、行 870 TRAVERSAL；常量分别在行 236/243/266。某类回调没注册就不会 `doCallbacks`——**不是每拍都跑满三类**。
  3. 行 999 `scheduleVsyncLocked()` 订阅下一拍；行 699/825/833/982 是若干重订阅场景。不订阅就收不到 VSync，画面静止（省电）。
  4. 行 203 字段 `mFrameIntervalNanos`，行 290 赋值 `1000000000 / getRefreshRate()`——这是下面演算任务的唯一依据。
- **自测问题**：`CALLBACK_TRAVERSAL` 的常量值是多少？它在 INPUT 之前还是之后？（3；之后，见行 266 与行 870。）

---

## Stage 4：SF 侧消费——两路连接与按需使能

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\MessageQueue.cpp` 行 39–65
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp` 行 2248、3134–3135、4114、4119、4123–4124
- **先看什么（带着问题）**：
  1. SF 侧收到 VSync 后第一步做什么？
  2. 哪两个句柄分别服务 App 与 SF？
  3. `setVsyncEnabled(false)` 在哪条路径上被调？
- **答案要点（读完核对）**：
  1. `MessageQueue.cpp:39-45 dispatchFrame` 暂存 `vsyncId` / `expectedVsyncTime` 并置 pending；行 51–65 `handleMessage` 顺序执行 `commit`（56）→ `composite`（60）→ `sample`（61）。
  2. `SurfaceFlinger.cpp:4119 mAppConnectionHandle`、`4124 mSfConnectionHandle`；行 3134/3135 分别统计两路连接数；行 4123 挂 `InterceptVSyncsCallback`。
  3. 行 2248 `setVsyncEnabled(bool enabled)` 定义；行 4114 在无显示/关屏路径调用 `setVsyncEnabled(false)`。与 App 侧「按需订阅」是同一个省电思想的两面。
- **自测问题**：两路连接会导致「多等一帧」吗？（不会无谓多等；相位差由 Stage 1 的配置决定，目标是让 App 画完赶上 SF 合成窗口。）

---

## Stage 5：记账与掉帧判定——FrameTimeline

- **打开哪个文件**：`源码根目录\frameworks\native\services\surfaceflinger\FrameTimeline\FrameTimeline.cpp`
- **行号区间**：行 767、778、829、835、842、858、878、882、886、890、1014、1132、1197、1491、1501、1509
- **先看什么（带着问题）**：
  1. 一帧的「App 段」与「SF 段」分别由哪两个方法登记？
  2. jank 的分类入口叫什么？late / early 判定在哪？
  3. dumpsys 出口是哪个方法？
- **答案要点（读完核对）**：
  1. 行 829 `addSurfaceFrame`（App 侧提交）、行 835 `setSfWakeUp`、行 842 `setSfPresent`；`DisplayFrame` 侧行 858 `onSfWakeUp`、行 878/882 `setActualStartTime/EndTime`、行 886 `setGpuFence`、行 1014 `onPresent`。
  2. 行 890 `classifyJank(...)` 是分类入口；行 1132 `isPresentLate`、行 1197 `isPresentEarly` 是早晚判定（本基线 `isPresentLate` 的函数名与参数列表之间有厂商插入的空格，Grep 时注意）。
  3. 行 1491 `dumpAll`、行 1501 `dumpJank`、行 1509 `parseArgs`；对应 `dumpsys SurfaceFlinger --timestats` 的输出。
  4. 构造函数在行 767，`onBootFinished` 在行 778——FrameTimeline 不是每帧 new 出来的。
- **自测问题**：FrameTimeline 会改调度吗？（不会；它只记录与判定，行 829/842/890 都是记账/分类。）

---

## 数值演算任务（必须自己做一遍）

### 任务 A：16.6ms 帧预算

依据 `Choreographer.java:290`：`mFrameIntervalNanos = (long)(1000000000 / getRefreshRate())`（整数除法，向下取整）。

| 刷新率 | 计算式 | 结果（ns） | 结果（ms） |
|---|---|---|---|
| 30Hz | 1000000000 / 30 | 33,333,333 | 33.33 |
| 60Hz | 1000000000 / 60 | 16,666,666 | 16.67 |
| 90Hz | 1000000000 / 90 | 11,111,111 | 11.11 |
| 120Hz | 1000000000 / 120 | 8,333,333 | 8.33 |

**演算题**：某 App 在 60Hz 上 `doFrame` 用掉 14ms，剩余预算多少？换到 90Hz 呢？
**答案**：60Hz 剩 2.67ms；90Hz 预算只有 11.11ms，14ms 已超支 2.89ms → 这一帧赶不上合成窗口。结论：**同一份代码在高刷上更容易掉帧**。

### 任务 B：相位偏移

依据 `VsyncConfiguration.cpp:120-121`（默认 1ms/1ms）、126–127（高刷 late app 2ms、late sf 1ms）、181–193 两个公式、214–230 三组配置。

令 `vsyncDuration = 16.67ms`（60Hz）：

1. `sfOffsetToDuration(1ms, 16.67ms) = 16.67 - 1 = 15.67ms`。
2. `appOffsetToDuration(appOffset=1ms, sfOffset=1ms, 16.67ms) = 16.67 + (1 - 1) = 16.67ms`；不小于 `vsyncDuration`，不再加一次。
3. 把 `debug.sf.early_app_phase_offset_ns` 设为 3ms（行 124 读该属性），其他不变：`appOffsetToDuration = 16.67 + (1 - 3) = 14.67ms`；**14.67 < 16.67**，按行 188–190 再加一次 `vsyncDuration` → **31.34ms**。这说明 early/late 配置改变的是「目标第几拍」，不能只看单个 offset 数值下结论。
4. 高刷判定：120Hz 时 `vsyncDuration = 8.33ms < 15ms` → 走 `getHighFpsOffsets`（行 173–175）；60Hz 走 `getDefaultOffsets`。

**演算题**：若厂商把 `vendor.debug.sf.hwc.min.duration` 设为 23ms（行 140），而帧预算只有 16.67ms，HWC 工作时长与帧预算的差值是多少？
**答案**：23 - 16.67 = **6.33ms**，意味着 HWC 侧预留时间超过一帧预算，需结合具体配置的 early/late 目标拍数分析，不能简单认定「一定掉帧」。

### 任务 C：三缓冲能吸收多少波动

依据 `BufferQueueCore.cpp:120/121/122`（槽数上限 64，`mMaxAcquiredBufferCount=1`，`mMaxDequeuedBufferCount=1`）与 `255-262`（实际可用槽数按公式收紧）。

**演算题**：60Hz 下 App 某帧因 GC 卡顿耗时 30ms，问：理论上跨几帧？三缓冲能否吸收？
**答案**：30 / 16.67 ≈ **1.8 → 约 2 帧**。三缓冲只吸收「偶发、单帧级」波动；连续 2 帧超预算时，第三个槽也会被占满，仍然丢帧。代价是正常波动下帧延迟最多 +1 帧（约 16.67ms）。

---

## 卡点清单（本基线最容易看漏 / 看错的点）

1. **`SurfaceFlinger.cpp:2709/2718` 不是 AOSP 的 `onMessageRefresh`**：实测是 MTK MSync 钩子（行 2706–2721）。本基线 Grep `onMessageRefresh` 只命中 SF.cpp 与 `mediatek/MSync/*`；真正帧循环在 `MessageQueue.cpp:56/60`。
2. **相位数值有厂商覆盖**：行 139–143 的 `MTK_SF_CTSONGSI_FIX` 把 HWC 最短工作时长默认设为 23ms，AOSP 分支是 0。讨论「16.6ms 预算」时必须同时看这一项。
3. **默认 App 与 SF offset 都是 1ms**（行 120–121），不是常见的「App 5ms / SF 1ms」旧资料说法；以本基线为准。
4. **`isPresentLate` 函数名带空格**（`FrameTimeline.cpp:1132`），Grep 用 `isPresentLate` 关键字而不是精确签名。
5. **两类省电别混淆**：App 靠 `scheduleVsyncLocked`（行 999）按需订阅，SF 靠 `setVsyncEnabled`（行 2248/4114）按需使能。
6. **高刷判定阈值是 15ms**（行 173），不是 16.67ms；90Hz 的 11.11ms 也走 high fps 分支。
7. **`onVSyncEvent` 参数不是单一时间戳**（`DispSyncSource.cpp:216`），含 targetWakeupTime 与 readyTime；照旧资料只讲「vsync 时间」会漏掉唤醒调度信息。
8. **FrameTimeline 不参与调度**，只记账；不要把它当成「掉帧修复机制」。

---

## 通关标准

- 能讲出完整时钟链：**硬件 vsync → DispSyncSource → EventThread 两路 → Choreographer / MessageQueue → FrameTimeline**。
- 能在源码里指出关键分支：`constructOffsets` 的 15ms 分流（行 172–177）、`commit` 早退（`MessageQueue.cpp:56-58`）、`setVsyncEnabled(false)`（行 4114）。
- 能**独立算出**：60/90/120Hz 帧预算；1ms/1ms 与 early 3ms 两种相位下的 workDuration；30ms GC 卡顿跨几帧。
- 能回答全部 5 个 Stage 自测问题与 3 组演算题。
- 能用 `dumpsys SurfaceFlinger | grep -iE "refresh rate|vsync"`、`--timestats`、`dumpsys gfxinfo <包名>` 验证自己的推算。

---

## 回到专题

- 1.1/1.2 VSync 作用与设计理念 → Stage 1–4
- 1.4 分发架构图 → 本文第 0 节、Stage 2
- 2.1 Choreographer 工作模型 / 2.2 帧预算 → Stage 3、演算任务 A
- 2.3 SF 工作流 / 2.5 FrameTimeline → Stage 4、Stage 5
- 2.4 三缓冲 → 演算任务 C（槽位细节见 `04_buffer_queue陪读.md`）
- 3.1/3.2/3.3 时序图 → Stage 2–4
- 5 新手阅读指引第 1–4 步 → Stage 1、Stage 3、演算任务、通关标准
- 6 边界说明 / 7 模块关系图 → Stage 1 的厂商覆盖项、Stage 2 的分发边界

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
