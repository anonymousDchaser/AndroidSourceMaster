# Demo 03：ANR 定制（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13_customization/ActivityManagerService深度定制实战.md` 案例 3
> 机制基础：`ams/08` ANR 与 Watchdog
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 Read/grep）
> 核心文件：`native/services/inputflinger/dispatcher/InputDispatcher.cpp`、`services/core/java/com/android/server/am/ActivityManagerService.java`、`services/core/java/com/android/server/am/AnrHelper.java`、`services/core/java/com/android/server/am/ProcessErrorStateRecord.java`、`services/core/java/com/android/server/am/AppErrors.java`、`services/core/java/com/android/server/am/ActiveServices.java`、`services/core/java/com/android/server/am/BroadcastQueue.java`、`core/java/android/app/AnrController.java`
> 一句话摘要：ANR 不是「App 卡了」这一件事，而是 **四条互不相同的超时链**（输入 / 广播 / 服务 / Provider）在超时后汇入 **同一个 `AnrHelper` 串行队列**，再由 `ProcessErrorStateRecord` 统一 dump traces、写 dropbox、弹框；定制必须分清「改哪条超时」和「改哪一段后处理」。

---

## 一、场景与需求

### 1.1 车机视角：一次 ANR 就是一次黑屏

车机的 ANR 与手机体验不同，后果更重：

| 场景 | 触发 | 后果 |
|---|---|---|
| 导航主线程等待网络 | 输入 5s 无响应 | 弹框遮住地图，倒车时可能遮住影像 |
| 语音助手启动时磁盘 IO 卡住 | Service 20s 超时 | 语音无响应，用户重复唤醒 |
| DVR 录制线程持有锁 | 广播接收者 10s 超时 | 录制丢帧，事故取证断档 |
| 系统开机阶段某应用 Provider 初始化慢 | Provider 10s 超时 | 进程直接被杀，功能缺失 |
| system_server 自身被 binder 卡住 | 多应用同时 ANR | 整机卡死，只能重启 |

产品诉求通常三句话：**别误报、别遮关键画面、出问题要能查到根因**。这三句话分别对应「延迟弹框」「ANR 时抑制弹窗」「增强采集」。手机侧的典型问题则是「一瞬间卡顿就弹框」（用户点「等待」后应用其实已恢复），以及线上反馈「手机卡了」但拿不到 traces。

### 1.2 业务痛点与验收指标

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 弹框时应用已恢复 | 用户点「等待」后立刻正常 | `appNotResponding` 一旦置位不会自动清除 |
| 调大超时后真死锁也被掩盖 | 卡死 40s 才弹框 | `ro.hw_timeout_multiplier` 是全局倍率 |
| traces 里只有 App，没有现场 | 看不出是不是 system_server 卡 | 只 dump 了 firstPids，未看 native/CPU |
| ANR 文件被冲掉 | 复现时 `/data/anr` 里已没有 | 只保留最近 64 个（可配） |
| 延迟窗口内进程被自杀 | 窗口期被 `isSilentAnr` 杀掉 | 后台 ANR 直接 kill，不弹框 |

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| A1 | ANR 率 | 每千次启动的 `am_anr` 条数 | ≤ 基线 |
| A2 | 误报弹框率 | 弹框后 5s 内进程恢复的比例 | ≤ 5% |
| A3 | traces 完整率 | 含 `Subject` + 目标进程栈 + CPU 段 | ≥ 99% |
| A4 | 采集耗时 | `dumpStackTraces` 墙钟 | ≤ 20s（源码上限） |
| A5 | 上报时延 | ANR 到摘要落盘 | ≤ 3s |
| A6 | 关键画面遮挡 | 倒车/告警场景弹框次数 | 0 |
| A7 | 延迟窗口内恢复识别 | 恢复后仍弹框次数 | 0 |

A7 是「延迟弹框」是否做对的核心指标：只延迟不复查，等于把误报推迟 8 秒，用户感知更差。

### 1.3 一句话结论

**ANR 定制要分层：超时值只影响「什么时候判定」，后处理才决定「弹不弹、采什么、报给谁」。** 先做后处理（低风险、可观测），再考虑动超时。

---

## 二、AOSP 原生实现全景

### 2.1 四条超时链，一个汇聚点

| 链路 | 超时值 | 常量位置 | 超时后入口 |
|---|---|---|---|
| 输入分发 | 5s × 倍率 | `InputConstants.java` 行 21-22 | `InputDispatcher::onAnrLocked` |
| 广播接收者 | 10s × 倍率 | `BroadcastConstants.java` 行 52 | `BroadcastQueue.broadcastTimeoutLocked` |
| Service 执行 | 前台 20s / 后台 200s | `ActiveServices.java` 行 209、212 | `ActiveServices.serviceTimeout` |
| ContentProvider 发布 | 10s × 倍率 | `ContentResolver.java` 行 786-787 | `ContentProviderHelper.processContentProviderPublishTimedOutLocked` |

倍率来自 `Build.HW_TIMEOUT_MULTIPLIER`（`core/java/android/os/Build.java` 行 1226-1227），它就是一个 `SystemProperties.getInt("ro.hw_timeout_multiplier", 1)` 的静态常量——**只在开机时读一次**，改 `setprop` 必须重启才生效。

四条链最终都调用 `mAnrHelper.appNotResponding(...)`（`ActiveServices.java` 行 5780、`BroadcastQueue.java` 行 2184、`ActivityManagerService.java` 行 18033），进入同一个串行队列——**这是「多个应用同时 ANR 会排队」的源码原因**。

```mermaid
graph TD
    IN[InputDispatcher 5s] --> DISP[InputDispatcher.onAnrLocked]
    DISP --> AMS[AMS.inputDispatchingTimedOut]
    BC[BroadcastQueue 10s] --> BAB[appNotResponding]
    SV[ActiveServices 20s 或 200s] --> BAB
    CP[Provider 10s] --> KILL[直接杀进程]
    AMS --> BAB
    BAB --> AH[AnrHelper 串行队列]
    AH --> PER[ProcessErrorStateRecord.appNotResponding]
    PER --> TR[dumpStackTraces 写 /data/anr]
    PER --> DB[addErrorToDropBox]
    PER --> DLG[AppNotRespondingDialog]
```

### 2.2 端到端时序

```mermaid
sequenceDiagram
    participant APP as 应用主线程
    participant ID as InputDispatcher
    participant AMS as ActivityManagerService
    participant AH as AnrHelper
    participant PER as ProcessErrorStateRecord
    participant TK as tombstoned
    participant UI as AppErrors 与 弹框

    APP->>ID: 输入事件未被 ack 超过 5s
    ID->>ID: onAnrLocked 组装 reason
    ID->>AMS: inputDispatchingTimedOut 携带 pid 与 reason
    AMS->>AMS: 权限校验 调试判断 MTK 可延迟判断
    AMS->>AH: appNotResponding 入队
    AH->>AH: 去重 按 pid 串行消费
    AH->>PER: appNotResponding
    PER->>PER: 组装 firstPids 含 system_server
    PER->>TK: dumpStackTraces 写 /data/anr
    PER->>PER: addErrorToDropBox 与 scheduleLogAnrTrace
    PER->>UI: makeAppNotResponding 并发 SHOW_NOT_RESPONDING_UI_MSG
    UI->>UI: 延迟窗口结束后决定弹框或取消
```

### 2.3 源码点 1：InputDispatcher 的 reason 字符串决定了排查方向

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 5849-5879
void InputDispatcher::onAnrLocked(const sp<Connection>& connection) {
    // Since we are allowing the policy to extend the timeout, maybe the waitQueue
    // is already healthy again. Don't raise ANR in this situation
    if (connection->waitQueue.empty()) {
        ALOGI("Not raising ANR because the connection %s has recovered",
              connection->inputChannel->getName().c_str());
        return;
    }
    // 取最老的 entry：应用基本按序消费事件，它最能代表「卡住那一刻」的现场
    DispatchEntry* oldestEntry = *connection->waitQueue.begin();
    const nsecs_t currentWait = now() - oldestEntry->deliveryTime;
    std::string reason =
            android::base::StringPrintf("%s is not responding. Waited %" PRId64 "ms for %s",
                                        connection->inputChannel->getName().c_str(),
                                        ns2ms(currentWait),
                                        oldestEntry->eventEntry->getDescription().c_str());
    sp<IBinder> connectionToken = connection->inputChannel->getConnectionToken();
    updateLastAnrStateLocked(getWindowHandleLocked(connectionToken), reason);
    processConnectionUnresponsiveLocked(*connection, std::move(reason));
```

三个细节：

1. **`waitQueue.empty()` 直接返回**（行 5855-5859）：策略层延长了超时、应用恰好恢复时，不报 ANR。这是原生已经做的一次「误报抑制」。
2. **reason 里带 `Waited Nms for <事件>`**（行 5871-5874）：能直接看出「卡在哪个输入事件上」，例如 `Waited 5001ms for KeyEvent`。
3. **`oldestEntry` 不一定是最早的**（注释说明）：当窗口超时变化时，新事件可能先超时；取最老那条是为了给出「最可能被卡住」的现场。

另一条重载 `onAnrLocked(shared_ptr<InputApplicationHandle>)`（行 5883-5891）产出的是 `%s does not have a focused window`：说明**应用根本没画出可获焦的窗口**，通常不是主线程死循环，而是启动阶段卡在 inflate / 数据库 / 首帧，排查方向完全不同。

### 2.4 源码点 2：AMS 的入口只做三件事

入口 `AMS.inputDispatchingTimedOut(int pid, boolean aboveSystem, String reason)`（行 17981-17997）只做三件事：`checkCallingPermission(FILTER_EVENTS)` 校验调用方；在 `mPidsSelfLocked` 里按 pid 找到 `ProcessRecord`；用 `proc.getInputDispatchingTimeoutMillis()` 或 `DEFAULT_DISPATCHING_TIMEOUT_MILLIS` 算出 `timeoutMillis`，然后转调七参重载。

注意返回值语义：**返回 0 表示「已按 ANR 处理，输入可以放弃」；返回非 0 表示「再等这么久」**。InputDispatcher 会根据这个值决定是否重新计时，这是「策略层可以延长超时」的接口。

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 18010-18035
        final String annotation;
        if (reason == null) {
            annotation = "Input dispatching timed out";
        } else {
            annotation = "Input dispatching timed out (" + reason + ")";
        }

        if (proc != null) {
            synchronized (this) {
                if (proc.isDebugging()) {
                    return false;
                }
                /// M: ANR Debug Mechanism @{
                if (mAnrManager.isAnrDeferrable())
                    return false; /// @}
                if (proc.getActiveInstrumentation() != null) {
                    Bundle info = new Bundle();
                    info.putString("shortMsg", "keyDispatchingTimedOut");
                    info.putString("longMsg", annotation);
                    finishInstrumentationLocked(proc, Activity.RESULT_CANCELED, info);
                    return true;
                }
            }
            mAnrHelper.appNotResponding(proc, activityShortComponentName, aInfo,
                    parentShortComponentName, parentProcess, aboveSystem, annotation);
        }
```

四个判断，决定了「哪些 ANR 根本不成立」：

1. **调试中不 ANR**（行 18019-18021）：断点停住不算卡死；
2. **MTK 的 `mAnrManager.isAnrDeferrable()`**（行 18022-18024）：厂商已经内置了「可延迟」判断，返回 true 直接不处理——**这是 MTK 定制 ANR 的既有入口，我们的方案不能与它冲突**；
3. **Instrumentation 场景**走取消而非 ANR（行 18025-18031）；其余才进 `AnrHelper`。

`annotation` 会被拼成 `Input dispatching timed out (<原始 reason>)`，最终出现在 traces 的 `Subject:` 与 logcat 的 `Reason:` 里。

### 2.5 源码点 3：AnrHelper 是串行队列，不是并发处理

`AnrHelper.appNotResponding(ProcessRecord, String annotation)`（行 71-101）把六参调用补空后转成七参重载，真正的入队逻辑是三层去重：`incomingPid == 0`（zygote 没回 pid 的极端情况）、`mProcessingPid == incomingPid`（正在处理同一进程）、倒序遍历 `mAnrRecords` 发现同 pid 已排队。三条命中都只打一行 `Slog.i` 就 return，最后才 `mAnrRecords.add(new AnrRecord(...))` 并 `startAnrConsumerIfNeeded()`。

**这解释了「为什么连续触发 10 次输入超时只有一条 ANR」**——不是系统丢了，而是被去重了。

消费端是单线程 `AnrConsumerThread`（行 130-150）：`next()` 取队首 → 校验 `mApp.mPid` 是否仍等于入队时的 `mPid`（进程重启则跳过）→ 计算 `reportLatency = now - r.mTimestamp` → 超过 `EXPIRED_REPORT_TIME_MS` 则 `onlyDumpSelf = true`。

两个工程结论：

- **`EXPIRED_REPORT_TIME_MS` 是 1 分钟**（`AnrHelper.java` 行 45），排队超过 1 分钟的 ANR 只 dump 自己，因为现场已经不可信；`CONSECUTIVE_ANR_TIME_MS` 是 2 分钟（行 50），用于判定「连续 ANR」并触发 binder 热点采样（行 133）；
- **ANR 处理本身会加剧卡顿**：dump 一个进程要几百毫秒到数秒，多个 ANR 排队时后面的会「越排越旧」。所以「批量 ANR」场景下，第一条的 traces 才是有效证据。

### 2.6 源码点 4：dump 谁、写哪里、写什么

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessErrorStateRecord.java 行 330-355
                int parentPid = pid;
                if (parentProcess != null && parentProcess.getPid() > 0) {
                    parentPid = parentProcess.getPid();
                }
                if (parentPid != pid) firstPids.add(parentPid);

                if (MY_PID != pid && MY_PID != parentPid) firstPids.add(MY_PID);

                final int ppid = parentPid;
                mService.mProcessList.forEachLruProcessesLOSP(false, r -> {
                    if (r != null && r.getThread() != null) {
                        int myPid = r.getPid();
                        if (myPid > 0 && myPid != pid && myPid != ppid && myPid != MY_PID) {
                            if (r.isPersistent()) {
                                firstPids.add(myPid);      // 常驻进程先 dump
                            } else if (r.mServices.isTreatedLikeActivity()) {
                                firstPids.add(myPid);      // 疑似 IME
                            } else {
                                lastPids.put(myPid, Boolean.TRUE);
                            }
                        }
                    }
                });
```

**关键点：`firstPids` 里会加入 `MY_PID`，即 system_server 自己（行 336）**。这是判断「是不是 system_server 卡住」的源码依据——traces 里一定有一段 `system_server` 的栈。

dump 顺序是：ANR 进程 → 父进程 → system_server → 常驻进程 / IME → 其它 LRU 进程（放 `lastPids`，按 CPU 取前 5）。因此 **traces 文件里第一个 `----- pid` 段就是被 ANR 的应用**（行 3680 的 `firstPid` 逻辑也基于此计算 offset）。

dump 的执行体是 `ActivityManagerService.dumpStackTraces`（行 3656 起）。三个可核实的常量与判断：

- **总预算 `remainingTime = 20 * 1000 * Build.HW_TIMEOUT_MULTIPLIER`**（行 3666）。打开 `ro.hw_timeout_multiplier=2` 后这个预算也变成 40 秒——这会显著拉长 ANR 卡顿时间，是「放大超时」方案的隐性代价；
- **`firstPid = i == 0 && MY_PID != pid`**（行 3680）：只有第一个且不是 system_server 的 pid，才会被记录 `firstPidStart`，用于事后告诉应用「你自己的栈在哪一段」；
- 每个 pid 调 `dumpJavaTracesTombstoned(pid, tracesFile, remainingTime)`（行 3688），超时则由 tombstoned 侧截断，并打印 `Aborting stack trace dump ... deadline exceeded`。

文件路径与命名：`ANR_TRACE_DIR = "/data/anr"`（行 510），前缀常量 `ANR_FILE_PREFIX = "anr_"`，文件名由 `SimpleDateFormat("yyyy-MM-dd-HH-mm-ss-SSS")` 拼出（行 3570-3585），创建后 `setPermissions(0777)`。保留策略由 `tombstoned.max_anr_count`（默认 64，行 3599）与「超过 1 天」共同决定（行 3595 起）。**这就是「复现时 traces 没了」的原因**：不是没生成，而是被裁剪。

### 2.7 源码点 5：dropbox、退出信息与弹框

`ProcessErrorStateRecord.appNotResponding` 在 dump 完成后有两条旁路（行 532-550）：一是 `addErrorToDropBox("anr", mApp, mApp.processName, ..., report.toString(), tracesFile, ...)` 写 dropbox，`dumpsys dropbox --print` 能看到完整 report 与 traces 文件名；二是 `getWindowProcessController().appNotResponding(info, killCb, serviceTimeoutCb)`，`killCb` 里是 `killLocked("anr", REASON_ANR, true)`，`serviceTimeoutCb` 里是 `mServices.scheduleServiceTimeoutLocked(mApp)`，返回 true 表示已处理、直接 return。

继续看弹框（同一文件行 552-580）：先 `noteProcessAnr` 记录电量统计，然后 `isSilentAnr() && !isDebugging()` 时直接 `killLocked("bg anr", REASON_ANR)` 并 return；否则在 `mProcLock` 内 `makeAppNotRespondingLSP(...)` 置位、`mDialogController.setAnrController(anrController)` 挂控制器，最后 `mUiHandler.sendMessageDelayed(msg, anrDialogDelayMs)` 发出 `SHOW_NOT_RESPONDING_UI_MSG`。

三个重要事实：

1. **后台 ANR 直接杀，不弹框**（行 559-561）。所以「后台应用 ANR 看不到弹框」是设计，不是 bug；
2. **`mDialogController.setAnrController(anrController)`**（行 568）：把官方延迟控制器挂到该进程的错误状态上；
3. **`sendMessageDelayed(msg, anrDialogDelayMs)`**（行 579）：**AOSP 本身就有延迟机制**，`anrDialogDelayMs` 来自 `AnrController.getAnrDelayMillis`（见 2.9），默认 0。

这意味着：**不需要修改 `AppErrors` 或自己写 Handler 去延迟弹框**，官方已经留好了口子。旧 Demo 里「在 `appNotResponding` 里 `scheduleAnrDialog` 再 return」的写法是重复造轮子，且会绕过 `mNotResponding` 状态管理。

### 2.8 源码点 6：另外三条链的超时处理

**广播**（`BroadcastQueue.broadcastTimeoutLocked`，行 2078-2110）：先清 `mPendingBroadcastTimeoutMessage`；`mDispatcher` 为空或 `getActiveBroadcastLocked() == null` 直接返回；算出 `timeoutTime = r.receiverTime + mConstants.TIMEOUT`，未到期则重排下一条消息。

两个提前返回值得记住：**`!mService.mProcessesReady` 时直接 return**（行 2088-2092）——开机阶段不判广播超时，这解释了「开机时广播卡住十几秒却没有 ANR」；**`r.timeoutExempt` 为真时 return**（行 2095-2100）——显式豁免的广播（如开机广播）不参与超时统计。

超时后组装 `anrMessage`，最终 `mService.mAnrHelper.appNotResponding(app, anrMessage)`（行 2183-2185），与输入链汇合到同一队列。

**Service**（`ActiveServices.serviceTimeout`，行 5733 起）：跳过 `proc.isDebugging()`；`numberOfExecutingServices() == 0` 或 `getThread() == null` 直接返回；用 `now - (shouldExecServicesFg() ? SERVICE_TIMEOUT : SERVICE_BACKGROUND_TIMEOUT)` 算出 `maxTime`，倒序遍历 `executingServiceAt(i)` 找第一个 `executingStart < maxTime` 的 ServiceRecord；**只有 `mAm.mProcessList.isInLruListLOSP(proc)` 为真才判超时**（行 5759）——已经被移出 LRU 的进程（正在被杀）不再判 ANR。

**Provider**：`ActivityManagerService` 在 `checkAppInLaunchingProvidersLocked` 为真时，`sendMessageDelayed(CONTENT_PROVIDER_PUBLISH_TIMEOUT_MSG, CONTENT_PROVIDER_PUBLISH_TIMEOUT_MILLIS)`（行 4886-4890）。它**不进 `AnrHelper`**，而是由 `ContentProviderHelper.processContentProviderPublishTimedOutLocked`（行 1159-1165）先 `cleanupAppInLaunchingProvidersLocked`，再 `removeProcessLocked(app, false, true, REASON_INITIALIZATION_FAILURE, SUBREASON_UNKNOWN, "timeout publishing content providers")`。

所以「Provider 超时」在 logcat 里是 `timeout publishing content providers`，**没有 ANR 弹框、没有 `/data/anr` 文件**，排查时容易误判为「应用闪退」。

### 2.9 官方延迟弹框机制：`android.app.AnrController`

```java
// frameworks/base/core/java/android/app/AnrController.java 行 23-51  仅保留方法签名
public interface AnrController {
    /** 返回该包的弹框延迟毫秒数；只有确实期望延迟时才返回正数 */
    long getAnrDelayMillis(String packageName, int uid);

    /** 延迟开始时回调，可在此展示「正在恢复」的进度 UI */
    void onAnrDelayStarted(String packageName, int uid);

    /** 延迟结束时回调；返回 true 弹框，false 取消弹框 */
    boolean onAnrDelayCompleted(String packageName, int uid);
}
```

三个方法和 `AnrController` 的注释就是本文档最关键的发现：**不需要修改 `AppErrors` 或自己写 Handler 去延迟弹框**，官方已经留好了口子（`sendMessageDelayed(msg, anrDialogDelayMs)`）；旧写法「在 `appNotResponding` 里自己 `scheduleAnrDialog` 再 return」是重复造轮子，还会绕过 `mNotResponding` 状态管理。

注册与选择逻辑在 `ActivityTaskManagerService.getAnrController`（行 2296-2319）：在 `mGlobalLock` 内复制一份 `mAnrController` 列表（**锁内只做拷贝，不回调**），出锁后逐个调 `getAnrDelayMillis(packageName, uid)`，只在 `delayMs > 0` 时记录最大值及对应控制器并返回。**「多个控制器取最大延迟」**（行 2312-2318）意味着多个厂商模块可以各自注册、互不覆盖；返回 0 = 不参与竞争。

注意区分同名类：`com.android.server.wm.AnrController`（行 48，负责输入 ANR 的预 dump 与 WMS 状态转储）与 `android.app.AnrController`（负责弹框延迟）**是两个完全不同的类**。这是本专题最容易混的点。

### 2.10 ANR 日志里到底有什么

一次 ANR 会产生五类产物：

| 产物 | 位置 | 内容 | 用途 |
|---|---|---|---|
| 主日志 | `logcat` tag `ActivityManager` | `ANR in <pkg>`、`PID`、`Reason`、`Frozen`、CPU 负载、traces 路径 | 快速定位 |
| 事件日志 | `logcat -b events`，`am_anr` | userId、pid、进程名、flags、reason | 统计与聚类 |
| traces 文件 | `/data/anr/anr_<时间戳>` | 多进程 Java 栈 + native 栈 + CPU | 根因分析 |
| dropbox | `dumpsys dropbox`，tag `anr` | 完整 report + traces 引用 | 事后取证 |
| 退出信息 | `dumpsys activity exit-info` | `REASON_ANR` 与 traces 偏移 | 线上归因 |

traces 文件的结构（由 `dumpStackTraces` 逐 pid 追加）：

```text
Subject: Input dispatching timed out (...)
<critical event log>
----- pid 12345 at 2026-01-01 10:00:00.123 -----
Cmd line: com.oem.nav
... 每个线程一段，main 线程带 at ... 栈 ...
----- end 12345 -----
----- pid 1234 at ... -----  Cmd line: system_server  ...
```

### 2.11 怎么区分「App 主线程卡住」与「system_server 卡住」

| 判据 | App 卡住 | system_server 卡住 |
|---|---|---|
| ANR 数量 | 单应用、单进程 | 短时间内多个应用同时 ANR |
| traces 首段 | 目标应用 `main` 为 `RUNNABLE`/`BLOCKED`，栈在业务代码 | system_server `main` 为 `BLOCKED`/`WAITING`，栈在 AMS/WMS |
| `Reason` | `Input dispatching timed out ... Waited 5001ms` | 多条不同 reason，或 `executing service` 混杂 |
| Watchdog | 不触发 | 60s 级卡死打印 `Watchdog` 与 `Blocked in handler` |
| 恢复 | 杀应用即恢复 | 杀应用无效，必须重启 |

代码依据：`firstPids.add(MY_PID)`（`ProcessErrorStateRecord.java` 行 336）保证 system_server 栈一定被 dump；`AnrHelper` 的 `CONSECUTIVE_ANR_TIME_MS` 为 2 分钟（行 50），连续 ANR 会额外触发 `scheduleBinderHeavyHitterAutoSampler`（行 133），这是判断「binder 热点」的线索。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 全局放大超时 | `Build.java` 行 1226-1227 | `ro.hw_timeout_multiplier` |
| 延迟弹框且可取消 | `AnrController.java` 行 35-50 | 官方接口，带 `onAnrDelayCompleted` |
| 多控制器共存 | `ActivityTaskManagerService.java` 行 2312-2318 | 取最大延迟 |
| 抑制后台 ANR 弹框 | `ProcessErrorStateRecord.java` 行 559-561 | 原生就是杀掉 |
| 完整 traces | `ActivityManagerService.java` 行 3656-3700 | Java + native + CPU |
| dropbox 取证 / 最近 Service 现场 | 行 534-536、`ActiveServices.java` 行 5919 | 带 report 与 traces 引用；`mLastAnrDump` 会打印在 dumpsys |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 让已经置位的 ANR 自动消失 | `mNotResponding` 只有显式 reset 才清除 | `ProcessErrorStateRecord.java` 行 172-178 |
| 只放大「网络类」超时 | 倍率是全局静态常量 | `Build.java` 行 1226 |
| 在 ANR 路径做长时间 IO | dump 预算 20s，超时即放弃 | 行 3666、3692-3696 |
| Provider 超时弹框 | 直接杀进程，不进 AnrHelper | `ContentProviderHelper.java` 行 1159-1165 |
| 保证 traces 永久保留 / 区分卡锁与卡 IO | 64 个 + 1 天裁剪；只能看栈与 CPU | 行 3595-3605；需 Watchdog、binder 采样补充 |

### 3.3 为什么边界在这里

ANR 的设计目标是 **「尽快把控制权还给用户」**，不是「精确诊断」：dump 有硬预算（20s），超时就放弃，宁可少信息也不能让系统卡更久；后台 ANR 直接杀，因为用户看不见，弹框没有意义；Provider 超时直接杀，因为进程还没 attach 完成，弹框没有承载者；延迟弹框必须由「知道业务上下文」的模块决定，所以做成 `AnrController` 回调而不是 AMS 内置策略。

定制的正确姿势：**在「后处理」上加观测与策略，不要改 dump 预算与去重逻辑**。

---

## 四、定制方案设计与选型

### 4.1 方案对比

| 方案 | 做法 | 收益 | 风险 | 适用 |
|---|---|---|---|---|
| A. 放大超时倍率 | `ro.hw_timeout_multiplier=2` | 减少慢设备误报 | 真死锁也晚发现，dump 预算同步变长 | 低端车机 |
| B. 官方延迟弹框 | 注册 `AnrController` | 消除「瞬间卡顿」误报 | 窗口内进程可能被杀 | 导航/语音 |
| C. 增强采集 | ANR 时复制摘要到可上报目录 | 可诊断性大幅提升 | 占用存储，需限流 | 全部 |
| D. 厂商接管 | MTK `mAnrManager` | 与平台一致 | 不透明，升级易冲突 | MTK 平台 |
| E. 自写延迟逻辑 | 改 `AppErrors` 加 Handler | 看似灵活 | 绕过 `mNotResponding` 状态机 | 不推荐 |

选 **B + C 为主，A 仅作兜底，D 只做兼容**。E 明确不做：`ProcessErrorStateRecord.java` 行 579 已经有 `sendMessageDelayed(msg, anrDialogDelayMs)`，没有理由再写一套。

### 4.2 方案对比二：采集落点

| 落点 | 成本 | 可上报 | 风险 |
|---|---|---|---|
| 原 traces 文件 | 0 | 需 root | 会被裁剪 |
| dropbox | 0 | 需系统权限 | 条目多，解析麻烦 |
| 复制摘要到 `/data/anr` | 低 | 需 root/系统服务 | 磁盘占用 |
| 直接写 logcat | 最低 | 可随日志上报 | 大栈会截断 |
| 上传到车机日志分区 | 中 | 是 | 需要 IO 预算 |

选 **「摘要落盘 + 关键行打 logcat」**：摘要控制在 64KB 内（含 Subject、Reason、目标进程 main 线程栈），既能上报又不拖慢 ANR 处理。

### 4.3 选定架构

```mermaid
graph TD
    TIMEOUT[四条超时链] --> AH[AnrHelper]
    AH --> PER[ProcessErrorStateRecord]
    PER --> TR[traces 落盘]
    PER --> COL[CarAnrCollector 摘要]
    COL --> FILE[car_anr 文件]
    COL --> LOG[logcat CarAnr]
    PER --> CTRL[CarAnrController 延迟弹框]
    CTRL -->|恢复| CANCEL[取消弹框]
    CTRL -->|仍无响应| DIALOG[弹出 ANR 对话框]
    FILE --> UP[车机日志上报]
    LOG --> UP
```

核心：**采集与弹框解耦**。采集必须永远执行（只要有属性开关），弹框只在白名单包上延迟。

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| AMS / ProcessErrorStateRecord | 注册 3 行 + 采集 1 行 | 中，ANR 路径 | 属性关闭不注册；collector 全 catch 且限 64KB |
| 弹框时机 | 白名单包延迟 8s | 用户可能觉得「卡了没提示」 | 只对车机关键包，且带进度提示 |
| 磁盘 / 超时倍率 | 每次 ANR 一个摘要；build.prop | 写满；全局影响 | 只保留 10 个；默认 1，仅低端 SKU 设 2 |
| MTK 机制 | `isAnrDeferrable` 可能提前返回 | 与我们的延迟叠加 | 属性互斥检查，日志标注 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.anr_delay` | 0 | 启用延迟弹框 |
| `persist.sys.ams.demo.anr_delay_pkgs` | 空 | 需要延迟的包名，逗号分隔 |
| `persist.sys.ams.demo.anr_delay_ms` | 8000 | 延迟时长 |
| `persist.sys.ams.demo.anr_collect` | 0 | 启用增强采集 |
| `persist.sys.ams.demo.anr_collect_dir` | `/data/anr` | 摘要目录 |
| `persist.sys.ams.demo.anr_collect_keep` / `_bytes` | 10 / 65536 | 保留份数 / 单份上限 |

### 5.2 `CarAnrController.java`（可编译）

放在 `frameworks/base/services/core/java/com/android/server/am/CarAnrController.java`。

```java
// frameworks/base/services/core/java/com/android/server/am/CarAnrController.java
package com.android.server.am;
import android.app.AnrController;
import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.ArraySet;
import android.util.Slog;
import android.util.SparseArray;
import com.android.internal.app.ProcessMap;
/**
 * 厂商定制：按包名延迟 ANR 弹框，并在窗口结束时复查是否已恢复。
 * onAnrDelayCompleted 由 AppErrors.handleShowAnrUi 在持有 mProcLock 时调用，
 * 因此只能用 LOSP 接口，禁止 synchronized(mService)，否则违反锁序。
 */
public final class CarAnrController implements AnrController {
    private static final String TAG = "CarAnr";
    private static final String PROP_ENABLE = "persist.sys.ams.demo.anr_delay";
    private static final String PROP_PKGS = "persist.sys.ams.demo.anr_delay_pkgs";
    private static final String PROP_DELAY = "persist.sys.ams.demo.anr_delay_ms";
    private final ActivityManagerService mService;
    private String mCachedRaw = "";
    private ArraySet<String> mCachedPkgs = new ArraySet<>();
    public CarAnrController(ActivityManagerService service) {
        mService = service;
    }
    @Override
    public long getAnrDelayMillis(String packageName, int uid) {
        if (!SystemProperties.getBoolean(PROP_ENABLE, false) || !isTarget(packageName)) {
            return 0;   // 0 表示不参与竞争，交回原生逻辑
        }
        return Math.max(1000, SystemProperties.getInt(PROP_DELAY, 8000));
    }
    @Override
    public void onAnrDelayStarted(String packageName, int uid) {
        // 适合显示「正在恢复」的轻量提示；不要做 IO
        Slog.i(TAG, "ANR delay started pkg=" + packageName + " uid=" + uid);
    }
    @Override
    public boolean onAnrDelayCompleted(String packageName, int uid) {
        if (!SystemProperties.getBoolean(PROP_ENABLE, false) || !isTarget(packageName)) {
            return true;
        }
        if (!hasUnresponsiveProcess(uid)) {
            Slog.i(TAG, "recovered within delay, cancel dialog pkg=" + packageName);
            return false;   // 已恢复，取消弹框
        }
        Slog.i(TAG, "still unresponsive, show dialog pkg=" + packageName);
        return true;
    }
    /** 调用点已持有 mProcLock：只遍历内存表，不加锁、不做 IO。进程名不一定等于包名，按 uid 匹配。 */
    private boolean hasUnresponsiveProcess(int uid) {
        final ProcessMap<ProcessRecord> map = mService.mProcessList.getProcessNamesLOSP();
        for (int i = map.getMap().size() - 1; i >= 0; i--) {
            SparseArray<ProcessRecord> procs = map.getMap().valueAt(i);
            ProcessRecord p = procs.get(uid);
            if (p != null && p.mErrorState.isNotResponding()) {
                return true;
            }
        }
        return false;
    }
    private boolean isTarget(String pkg) {
        if (TextUtils.isEmpty(pkg)) {
            return false;
        }
        final String raw = SystemProperties.get(PROP_PKGS, "");
        if (!raw.equals(mCachedRaw)) {
            ArraySet<String> set = new ArraySet<>();
            for (String s : raw.split(",")) {
                String t = s.trim();
                if (!t.isEmpty()) {
                    set.add(t);
                }
            }
            mCachedPkgs = set;
            mCachedRaw = raw;
        }
        return mCachedPkgs.contains(pkg);
    }
}
```

逐段说明（3 条关键设计）：

1. **`getAnrDelayMillis` 返回 0 是「不参与」**：`ATMS.getAnrController` 只会选延迟 > 0 的控制器（行 2313），返回 0 等价于不存在；`onAnrDelayCompleted` 返回 false 时，`AppErrors.handleShowAnrUi` 会 `setNotResponding(false)` 并清空弹框（行 1128-1137），这就是「恢复后不弹」的正确路径。
2. **按 uid 匹配而非进程名**：`:remote` 进程名不等于包名，`ProcessMap.get(name, uid)` 需要名字，按 uid 遍历更稳。
3. **不加 `synchronized(mService)`**：调用点持有 `mProcLock`，AMS 内部锁序普遍是 `mService` → `mProcLock`，反向取锁会死锁。

### 5.3 `CarAnrCollector.java`（可编译）

```java
// frameworks/base/services/core/java/com/android/server/am/CarAnrCollector.java
package com.android.server.am;
import android.os.SystemProperties;
import android.util.Slog;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.*;
/** 厂商定制：ANR 时把 traces 的关键部分复制成可上报的小文件。不抛异常、限大小、限份数、可属性关闭。 */
final class CarAnrCollector {
    private static final String TAG = "CarAnr";
    private static final String PROP_ENABLE = "persist.sys.ams.demo.anr_collect";
    private static final String PROP_DIR = "persist.sys.ams.demo.anr_collect_dir";
    private static final String PROP_KEEP = "persist.sys.ams.demo.anr_collect_keep";
    private static final String PROP_BYTES = "persist.sys.ams.demo.anr_collect_bytes";
    private static final String PREFIX = "car_anr_";
    private CarAnrCollector() {}
    static void onAnr(ProcessRecord app, File tracesFile, String annotation) {
        if (!SystemProperties.getBoolean(PROP_ENABLE, false) || tracesFile == null) {
            return;
        }
        try {
            File dir = new File(SystemProperties.get(PROP_DIR, "/data/anr"));
            if (!dir.exists() && !dir.mkdirs()) {
                Slog.w(TAG, "cannot create dir " + dir);
                return;
            }
            String ts = new SimpleDateFormat("yyyyMMdd-HHmmss-SSS", Locale.US).format(new Date());
            File out = new File(dir, PREFIX + ts + ".txt");
            int maxBytes = Math.max(4096, SystemProperties.getInt(PROP_BYTES, 64 * 1024));
            writeSummary(app, tracesFile, annotation, out, maxBytes);
            Slog.w(TAG, "collected " + out.getAbsolutePath() + " size=" + out.length());
            prune(dir, Math.max(1, SystemProperties.getInt(PROP_KEEP, 10)));
        } catch (Throwable t) {
            // ANR 链路中绝不能抛出：采集失败只记录，不影响后续弹框
            Slog.w(TAG, "collect failed", t);
        }
    }
    private static void writeSummary(ProcessRecord app, File tracesFile, String annotation,
            File out, int maxBytes) throws Exception {
        try (BufferedWriter w = new BufferedWriter(new OutputStreamWriter(
                     new FileOutputStream(out), StandardCharsets.UTF_8));
             BufferedReader r = new BufferedReader(new InputStreamReader(
                     new FileInputStream(tracesFile), StandardCharsets.UTF_8))) {
            w.write("pkg=" + (app.info != null ? app.info.packageName : "?")
                    + " pid=" + app.getPid()
                    + " uid=" + (app.info != null ? app.info.uid : -1) + "\n");
            w.write("reason=" + annotation + "\n--- traces head ---\n");
            int written = 0;
            String line;
            while ((line = r.readLine()) != null) {
                w.write(line);
                w.write('\n');
                written += line.length() + 1;
                if (written >= maxBytes) {
                    w.write("--- truncated ---\n");
                    break;
                }
            }
        }
    }
    private static void prune(File dir, int keep) {
        File[] files = dir.listFiles((d, name) -> name.startsWith(PREFIX));
        if (files == null || files.length <= keep) {
            return;
        }
        Arrays.sort(files, Comparator.comparingLong(File::lastModified).reversed());
        for (int i = keep; i < files.length; i++) {
            if (!files[i].delete()) {
                Slog.w(TAG, "failed to delete " + files[i]);
            }
        }
    }
}
```

设计要点：**只复制头部**（traces 的第一个 pid 段就是被 ANR 的应用，64KB 足够覆盖 `Subject` + `main` 栈）；**`catch (Throwable)` 包住全部**（这段代码跑在 ANR 处理线程，抛异常会让 `AnrConsumerThread` 退出，后续 ANR 全部丢失）；**按时间倒序裁剪**（保留最近 N 份）；**目录可配**（车机可指到 `/data/vendor/car_log/anr`，由车机日志服务统一上报）。

### 5.4 AMS 补丁：注册控制器

```diff
@@ -8242,6 +8242,11 @@   ActivityManagerService.java
             mActivityTaskManager.onSystemReady();
+            // 厂商定制：注册车机 ANR 延迟弹框控制器（persist.sys.ams.demo.anr_delay 控制）
+            if (SystemProperties.getBoolean("persist.sys.ams.demo.anr_delay", false)) {
+                mActivityTaskManager.registerAnrController(new CarAnrController(this));
+            }
             mUserController.onSystemReady();
```

`mSystemReady` 的同步块保证只执行一次（行 8231-8251），不会重复注册。

### 5.5 采集钩子：ProcessErrorStateRecord

```diff
@@ -532,6 +532,9 @@   ProcessErrorStateRecord.java
         mService.addErrorToDropBox("anr", mApp, mApp.processName, activityShortComponentName,
                 parentShortComponentName, parentPr, null, report.toString(), tracesFile,
                 null, new Float(loadingProgress), incrementalMetrics, errorId);
+        // 厂商定制：车机 ANR 增强采集（persist.sys.ams.demo.anr_collect 控制）
+        // 内部全量 catch，且限 64KB，不得影响后续弹框流程
+        CarAnrCollector.onAnr(mApp, tracesFile, annotation);
         if (mApp.getWindowProcessController().appNotResponding(info.toString(),
```

位置选择理由：在 `addErrorToDropBox` 之后、`appNotResponding` 之前——此时 traces 已写完（`dumpStackTraces` 在行 441），且还没进入弹框/杀进程分支，能保证「无论后续弹不弹，采集都完成」。

### 5.6 超时倍率（兜底，非主方案）与 MTK 共存

```bash
adb root && adb shell setprop ro.hw_timeout_multiplier 2   # 临时生效，重启失效
# 固化：device/<vendor>/<product>/system.prop 里写 ro.hw_timeout_multiplier=2
```

**代价必须讲清**：Input 5s → 10s（用户多等 5s 才看到弹框）、Service 20s → 40s、**traces dump 预算 20s → 40s**（`ActivityManagerService.java` 行 3666），ANR 卡顿时间同步翻倍。因此只建议在「CPU 慢、IO 慢」的低端车机 SKU 上使用，且必须配合 5.3 的采集，否则等于把问题藏起来。

MTK 在 `inputDispatchingTimedOut` 里插了 `mAnrManager.isAnrDeferrable()`（行 18022-18024）、在 `ProcessErrorStateRecord` 里插了 `mAnrManager.startAnrDump(...)`（行 365-371）。两者的优先级都在我们的钩子之前：`isAnrDeferrable` 返回 true 时 AMS 直接不处理，我们的延迟根本不会生效；`startAnrDump` 返回 true 时接管 dump 与后续，我们的采集钩子不会执行。**建议同一台设备只启用一套**；若必须共存，在 `getAnrDelayMillis` 里先查 MTK 的 deferrable 状态，避免「双重延迟」导致 ANR 十几秒不弹框。

---

## 六、集成与编译

新增 `.../server/am/CarAnrController.java`（延迟弹框控制器）与 `.../server/am/CarAnrCollector.java`（摘要采集），修改 `ActivityManagerService.java`（注册控制器）与 `ProcessErrorStateRecord.java`（采集钩子）。都在 `com.android.server.am` 包内，随 `services.jar` 编译，不需要改 `Android.bp`。

```bash
source build/envsetup.sh && lunch aosp-userdebug
m services -j16

adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot

# 打开开关
adb shell setprop persist.sys.ams.demo.anr_delay 1
adb shell setprop persist.sys.ams.demo.anr_delay_pkgs "com.oem.nav,com.oem.voice"
adb shell setprop persist.sys.ams.demo.anr_collect 1
```

SELinux：`persist.sys.ams.demo.anr_*` 需要 `system_server` 写权限；`/data/anr` 已由 system_server 拥有（`createAnrDumpFile` 设 0777，行 3581），自定义目录需补 `file_contexts` 与 `sepolicy`。

---

## 七、验证方法

### 7.1 制造一次输入 ANR

最可靠的方式是让应用主线程真的卡住（在测试 App 里加一个按钮执行 `Thread.sleep(15000)`），而不是用 `am hang`——后者挂在 system_server 侧，现象不同：

```bash
adb shell am start -n com.oem.nav/.AnrTestActivity
adb shell input tap 540 960      # 点击触发主线程 sleep
adb logcat -b events -v time | grep am_anr      # 5s 后出现
adb logcat -s ActivityManager | grep -E "ANR in|Reason:"
```

`am hang` 仍可用于验证 `inputDispatchingTimedOut` 链路本身（`ActivityManagerShellCommand.java` 行 265 有 `hang` 子命令）：`adb shell am hang --allow-restart`。

### 7.2 验证延迟弹框、采集与 traces 完整度

```bash
adb shell setprop persist.sys.ams.demo.anr_delay 1
adb shell setprop persist.sys.ams.demo.anr_delay_pkgs "com.oem.nav"
adb shell setprop persist.sys.ams.demo.anr_delay_ms 8000
adb shell setprop persist.sys.ams.demo.anr_collect 1
adb logcat -s CarAnr                             # 复现后观察
adb shell ls -l /data/anr | grep car_anr ; adb shell head -40 /data/anr/car_anr_*.txt
adb shell "grep -c '^----- pid' /data/anr/anr_*"                 # 段数应 ≥ 2
adb shell "grep -n 'Cmd line: system_server' /data/anr/anr_*"
adb shell dumpsys activity services | grep -B3 -A30 "Timeout executing service"
adb logcat -b system -d | grep -iE "Watchdog|Blocked in handler"
```

预期日志（三选一，取决于是否在窗口内恢复）：

```text
CarAnr: ANR delay started pkg=com.oem.nav uid=10123
CarAnr: recovered within delay, cancel dialog pkg=com.oem.nav   # 8s 内恢复
CarAnr: still unresponsive, show dialog pkg=com.oem.nav         # 未恢复
CarAnr: collected /data/anr/car_anr_20260101-100000-123.txt size=18342
```

判据：A7 —— 恢复后**不出现弹框**（录屏逐帧确认）；A6 —— 摘要文件 ≤ 64KB，头部含 `pkg`/`pid`/`reason` 与 traces 的 `Subject:`；A3 —— 第一个 `----- pid` 段是被 ANR 的应用，且必有 `system_server` 段。若 system_server 的 `main` 停在 AMS/WMS 同步块上、同时有多条 `am_anr`，按 system_server 卡死处理（见 2.11 表）。

dropbox 与退出信息：`adb shell dumpsys dropbox --print | grep -A20 "anr"`、`adb shell dumpsys activity exit-info com.oem.nav | grep -E "reason|ANR|timestamp"`。`scheduleLogAnrTrace`（`ProcessErrorStateRecord.java` 行 461-462）会把 traces 的偏移写进退出信息，可用它反查「这次退出对应哪份 traces」。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 延迟开关开了但弹框仍立刻出现 | 包名不匹配 / 控制器未注册 | `logcat -s CarAnr` 看有无 delay started；`getprop` 看属性 | 修正包名；确认 `systemReady` 执行过 |
| 恢复后仍弹框 | `onAnrDelayCompleted` 返回 true | 看 `hasUnresponsiveProcess` 结果 | 检查是否按 uid 匹配；确认属性未被关 |
| 后台应用 ANR 无弹框 | 原生 `isSilentAnr` 直接杀 | `logcat` 有 `bg anr` | 设计如此；需要弹框就把应用转前台 |
| traces 里没有 system_server | dump 预算耗尽，提前退出 | `logcat -s ActivityManager` 看 `deadline exceeded` | 减小 dump 范围或提升 IO 性能 |
| `/data/anr` 文件被删 | 超过 64 份或超过 1 天 | `getprop tombstoned.max_anr_count` | 调大保留数；用 5.3 摘要长期留存 |
| Provider 超时没有 ANR 记录 | 走的是直接杀进程分支 | `logcat` 搜 `timeout publishing content providers` | 不要按 ANR 排查，按启动失败排查 |
| 采集文件为空 | traces 未生成（`tracesFile == null`） | `logcat` 看 `dumpStackTraces` 是否失败 | 检查 tombstoned 是否正常；确认不是 silent ANR |
| 与 MTK 延迟叠加 | `isAnrDeferrable` 与自定义同时生效 | 看 `mAnrManager` 相关日志 | 只启用一套；或做互斥判断 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 延迟期用户以为死机 | 中 | 8s 无任何反馈 | `onAnrDelayStarted` 显示轻量提示 |
| 采集拖慢 ANR 处理 | 中 | 复制 64KB 也要 IO | 只复制头部，且 catch 全包 |
| 掩盖真实卡死 | 高 | 延迟 + 放大超时叠加 | 延迟窗口结束必须复查，仍无响应要弹 |
| 锁序死锁 | 高 | 在 `mProcLock` 内取 `mService` | 只用 LOSP 接口，见 5.2 注释 |
| MTK 冲突 / 磁盘写满 | 中 | 双套 ANR 机制；限 10 份 × 64KB | 单设备只启用一套；按时间裁剪 |

回退：

```bash
# 1) 关闭延迟与采集（立即生效，不产生任何文件与行为变化）
adb shell setprop persist.sys.ams.demo.anr_delay 0
adb shell setprop persist.sys.ams.demo.anr_collect 0
adb shell setprop persist.sys.ams.demo.anr_delay_pkgs ""

# 2) 恢复超时倍率（若改过）：需重启；固化值从 system.prop 移除
adb shell setprop ro.hw_timeout_multiplier 1
adb shell ls /data/anr | grep car_anr      # 应无新增；弹框立即出现即已回到原生

# 3) 彻底回退
adb push <原版>/services.jar /system/framework/ && adb reboot
```

硬要求：属性为 0 时 `getAnrDelayMillis` 返回 0（控制器等于不存在），`onAnr` 第一行 return，**不产生任何文件、日志与行为变化**。

---

## 十、延伸问答

### Q1：ANR 的 5 秒是怎么算出来的？改了倍率会影响什么？

**考点**：超时常量与倍率传播。

- 输入超时是 `InputConstants.DEFAULT_DISPATCHING_TIMEOUT_MILLIS`（`InputConstants.java` 行 21-22），底层是 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS × Build.HW_TIMEOUT_MULTIPLIER`；倍率读 `ro.hw_timeout_multiplier`，默认 1（`Build.java` 行 1226-1227）。
- 倍率同时影响：输入 5s、广播 10s（`BroadcastConstants.java` 行 52）、Service 20s/200s（`ActiveServices.java` 行 209/212）、Provider 10s（`ContentResolver.java` 行 786），以及 **traces dump 预算 20s**（`ActivityManagerService.java` 行 3666）。
- **加分项**：倍率是 `static final`，只能开机生效；`setprop` 后必须重启，这也是「临时调参」经常不生效的原因。

### Q2：为什么后台应用 ANR 没有弹框？

**考点**：是否读过 `isSilentAnr`。

- `ProcessErrorStateRecord.appNotResponding` 在 `isSilentAnr() && !isDebugging()` 时直接 `killLocked("bg anr", REASON_ANR)`（行 559-561）；后台判定来自 `ProcessRecord` 的进程状态（不可见、无前台服务等）。设计原因：用户看不见的进程弹框没有意义，还会打断当前前台应用。
- **加分项**：「后台 ANR 率高」在用户侧表现为「应用莫名消失」，要看 `dumpsys activity exit-info` 的 `REASON_ANR`，而不是等弹框。

### Q3：AOSP 已经有延迟弹框机制，为什么还有人去改 `AppErrors`？

**考点**：是否发现官方接口。

- `android.app.AnrController`（行 23-51）提供三个回调，`ProcessErrorStateRecord` 行 579 已用它算出的 `anrDialogDelayMs` 做 `sendMessageDelayed`——延迟能力是原生的，不需要自己写 Handler。
- 改 `AppErrors` 会绕过 `mNotResponding` 状态与 `ErrorDialogController` 的去重/清理逻辑（`AppErrors.java` 行 1106-1110 有 `hasAnrDialogs` 检查），容易出现「弹两个框」或「取消后状态不复位」。
- **加分项**：多个 controller 注册时取最大延迟（`ActivityTaskManagerService.java` 行 2312-2318），各厂商模块可以独立注册、互不覆盖。

### Q4：怎么判断这次 ANR 是应用卡住还是 system_server 卡住？

**考点**：traces 结构与判据。

- `ProcessErrorStateRecord` 组装 `firstPids` 时加入 `MY_PID`（行 336），所以 traces 里一定有 `Cmd line: system_server` 段。system_server 卡死：`main` 线程 `BLOCKED` 在 AMS/WMS 同步方法上、同一时段多个应用 `am_anr`、杀应用无效；应用卡死：单进程、栈在业务代码、system_server 栈正常。
- **加分项**：traces 里 system_server 段缺失时，先看 `logcat` 有无 `Aborting stack trace dump ... deadline exceeded`（行 3693-3695），那是 20s 预算耗尽而非「没卡」。

### Q5：`/data/anr` 里的文件为什么「刚复现就没了」？Provider 超时为什么不算 ANR？

**考点**：裁剪策略与四条链的差异。

- 保留策略：`ANR_TRACE_DIR = /data/anr`（行 510），文件名 `anr_<yyyy-MM-dd-HH-mm-ss-SSS>`（行 3570-3578），`maybePruneOldTraces` 删除「超过 `tombstoned.max_anr_count` 份（默认 64）」或「超过 1 天」的文件（行 3595-3605）；dump 失败时 `tracesFile` 为 null（行 456-458），连文件都没有。
- Provider：发布超时走 `CONTENT_PROVIDER_PUBLISH_TIMEOUT_MSG`（`ActivityManagerService.java` 行 4887-4890），由 `ContentProviderHelper.processContentProviderPublishTimedOutLocked` 直接 `removeProcessLocked`（行 1159-1165），**不进 `AnrHelper`**，所以没有 traces、没有弹框，logcat 关键字是 `timeout publishing content providers`，退出原因 `REASON_INITIALIZATION_FAILURE`。
- **加分项**：5.3 的摘要采集正是为了绕开裁剪——只留关键头部，按自己的份数策略长期留存。

---

> **与其它文档的衔接**：ANR 的完整机制与 Watchdog 见 `ams/08`；后台 ANR 与进程状态的关系见 `ams/07`；开机阶段广播不判超时的原因见 `01_boot_opt`；ANR 后的保活与进程重启见 `05_process_keepalive`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
