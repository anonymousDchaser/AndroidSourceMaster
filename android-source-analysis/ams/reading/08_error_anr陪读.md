# 异常处理：ANR 与 Crash · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/08_error_anr/异常处理ANR与Crash.md`](../08_error_anr/异常处理ANR与Crash.md)（设计动机、Top10 面试题、模块关系看专题；本文只负责读码路线与提问脚本）
> **前置知识**：Binder `DeathRecipient`、AMS 主锁概念、`ProcessRecord.mErrorState` 是 ANR/Crash 状态载体；知道「Crash 是应用上报，ANR 是 AMS 判定」。
> **预计时长**：约 100–130 分钟（6 个 Stage；Stage 4/5 是 ANR 核心，建议连读）。
> **源码基线**：`源码根目录`（Git Bash 前缀 `/path/to/aosp`）；所有行号均在该基线亲自 Grep/Read 核实。
> **一句话路线**：先分清三类入口 → Crash 汇流与降级策略 → 四类 ANR 超时源 → AnrHelper 异步队列 → ANR 主函数与 Watchdog 独立链路。

**全景时序图**：

```mermaid
sequenceDiagram
    participant RI as RuntimeInit
    participant NCL as NativeCrashListener
    participant AMS as ActivityManagerService
    participant AE as AppErrors
    participant AS as ActiveServices
    participant AH as AnrHelper
    participant ACT as AnrConsumerThread
    participant PESR as ProcessErrorStateRecord
    participant WD as Watchdog
    RI->>AMS: handleApplicationCrash 行 8574
    NCL->>AMS: handleApplicationCrashInner native_crash 行 88
    AMS->>AE: crashApplication 行 8693
    AE-->>AE: quickCrash 或超上限走 markBadProcess 行 908
    AS->>AH: appNotResponding 行 5780
    AH->>AH: 入队去重 行 82-96
    AH->>ACT: startAnrConsumerIfNeeded 行 100
    ACT->>PESR: appNotResponding 行 146
    PESR->>PESR: dumpStackTraces 行 441
    PESR->>AMS: addErrorToDropBox anr 行 534
    alt isSilentAnr 为真
        PESR->>PESR: killLocked bg anr 行 559
    else 前台 ANR
        PESR->>PESR: SHOW_NOT_RESPONDING_UI_MSG 行 576
    end
    WD->>AMS: monitor 行 16386
    WD->>WD: OVERDUE 处决 行 895
```

**看图要点**：图里其实有两条完全独立的链路——上面是 Crash 的「应用上报 → AMS 汇流 → AppErrors 降级」，下面是 ANR 的「四类超时源 → AnrHelper 异步队列 → ProcessErrorStateRecord 执行体 → 弹框或静默杀」；最底下 Watchdog 监控的是 system_server 自己，杀的是 system_server 而不是应用。

---

## Stage 1：鸟瞰——三类异常的唯一起点

- **打开 1**：`源码根目录\frameworks\base\core\java\com\android\internal\os\RuntimeInit.java` 行 161-192
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\NativeCrashListener.java` 行 45、51、55、77-88、105-137、196、276
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AnrHelper.java` 行 34-36、37、71、77

**先看什么（带着问题）**：
1. Java Crash 的杀进程动作是谁做的？AMS 在这个链路里只负责什么？
2. Native Crash 为什么能复用 Java Crash 的后半段？`CrashInfo` 是真是假？
3. ANR 的起点和前两者最本质的区别是什么？

**答案要点（读完核对）**：
1. `KillApplicationHandler.uncaughtException` 在行 **161**（不是 160）：行 166 `mCrashing` 防重入、行 173 `stopProfiling`、行 177-178 同步 Binder `handleApplicationCrash`；`finally` 里行 191 `Process.killProcess(myPid())` + 行 192 `System.exit(10)`——**应用自己杀自己**，AMS 只记录与决策。
2. `NativeCrashListener` 行 45 是线程类；socket 路径 `"/data/system/ndebugsocket"`（行 51），读超时 10s（行 55），行 126 `chmod 0777`；`consumeNativeCrashData`（行 196）解析后由 `NativeCrashReporter`（行 276）调 `handleApplicationCrashInner("native_crash", ...)`（行 88）。`CrashInfo` 是**伪造的**：行 80 `exceptionClassName = "Native crash"`、行 81 `exceptionMessage = Os.strsignal(signal)`。
3. ANR 起点是 `AnrHelper.appNotResponding`（行 71 短重载 / 行 77 完整重载），由 **AMS 定时器判定**，进程当时还活着。类注释行 34-36 明说「按需创建独立线程，让调用方不必担心耗时」。
4. 关键区别：Crash = 「应用告诉系统我死了」，进程一定退出；ANR = 「系统认为应用没反应」，进程当时还在。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant RI as RuntimeInit
    participant NCL as NativeCrashListener
    participant REP as NativeCrashReporter
    participant AMS as ActivityManagerService
    participant AH as AnrHelper
    RI->>RI: uncaughtException 行 161
    RI->>RI: mCrashing 防重入 行 166
    RI->>AMS: handleApplicationCrash 行 177-178
    RI->>RI: Process.killProcess 行 191
    NCL->>NCL: 读 /data/system/ndebugsocket 行 51
    NCL->>REP: consumeNativeCrashData 行 196
    REP->>AMS: handleApplicationCrashInner native_crash 行 88
    Note over REP: 伪造 CrashInfo exceptionClassName 为 Native crash 行 80
    AH->>AH: appNotResponding 行 71 或行 77
    AH->>AH: 按需创建独立线程 行 34-36
```

**看图要点**：Java Crash 是 RuntimeInit 自己杀自己、再经 Binder 上报；Native Crash 从 socket 读出来后伪造 CrashInfo 直接汇入 `handleApplicationCrashInner`；ANR 只进入 AnrHelper 的异步线程。

**自测问题**：
- Q1-1：Crash 时是谁调 `killProcess`？（应用自己，RuntimeInit 行 191。）
- Q1-2：Native Crash 走不走 AMS？（走，经 socket 汇入 `handleApplicationCrashInner`，行 88。）

---

## Stage 2：Crash 汇流与降级策略——为什么不弹框

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 8574-8580、8583-8586、8684-8693
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppErrors.java` 行 885-889、898、908-932、942-944、1050-1054、1073-1074
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerConstants.java` 行 183、185-186、493、502、510

**先看什么（带着问题）**：
1. Java 与 Native 在哪一行汇流？为什么 Native 跳过 Binder 入口那层？
2. 「崩太快」与「超崩溃上限」是两个分支还是一个？
3. `MIN_CRASH_INTERVAL` 一个常量被用在哪几处？

**答案要点（读完核对）**：
1. Binder 入口 `handleApplicationCrash` 在行 8574，仅做进程名归一后行 8580 转 `handleApplicationCrashInner("crash", ...)`；Native 直接进 `handleApplicationCrashInner`（行 8586），注释行 8583-8585 解释「需要与 AM 清理生命周期解耦」。汇流后：行 8685 `mAmsExt.onNotifyAppCrash`（MTK）、行 8689 `addErrorToDropBox`、行 8693 `mAppErrors.crashApplication`。
2. 策略核心 `AppErrors`：`tryAgain = app.mServices.incServiceCrashCountLocked(now)`（行 885）；`quickCrash = crashTime != null && now < crashTime + MIN_CRASH_INTERVAL`（行 887-888）；行 889 `if (quickCrash || isProcOverCrashLimitLBp(app, now))`——**一个 `||` 把两种情形合并**。命中后行 908 `markBadProcess`、行 913 `setBad(true)`、行 918-923 `restrictApp`、行 928 `removeProcessLocked`，行 931-932 返回 false 不弹框。persistent 进程在行 898 被豁免。
3. 非命中分支：行 942-944 设 `data.repeating = true`；弹框节流 `shouldThottle`（行 1050-1051）用**同一个** `MIN_CRASH_INTERVAL`；行 1052-1054 还要满足 `canShowErrorDialogs()`、`!crashSilenced`、`!shouldThottle`、`showFirstCrash || showFirstCrashDevOption || data.repeating` 才弹；弹过则行 1074 记时间。
4. 常量：`MIN_CRASH_INTERVAL` 默认 2 分钟（行 183 / 493）、`PROCESS_CRASH_COUNT_RESET_INTERVAL` 默认 12 小时（行 185 / 502）、`PROCESS_CRASH_COUNT_LIMIT` 默认 12 次（行 186 / 510）。
5. 行 1035-1072 的 `CtaManager` / `needShowMtkPermDialog` / `showPermErrorDialog` 是 **MTK 定制**，AOSP 无。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AMS as ActivityManagerService
    participant AE as AppErrors
    participant C as ActivityManagerConstants
    AMS->>AMS: handleApplicationCrash 行 8574
    AMS->>AMS: handleApplicationCrashInner crash 行 8580
    AMS->>AE: crashApplication 行 8693
    AE->>AE: incServiceCrashCountLocked 行 885
    AE->>AE: quickCrash 判断 行 887-888
    alt quickCrash 或 isProcOverCrashLimitLBp 行 889
        AE->>AE: markBadProcess 行 908
        AE->>AE: setBad true 行 913
        AE->>AE: restrictApp 行 918-923
        AE->>AE: removeProcessLocked 行 928
        AE-->>AMS: 返回 false 不弹框 行 931-932
    else 非命中分支
        AE->>AE: data.repeating true 行 942-944
        AE->>AE: shouldThottle 用 MIN_CRASH_INTERVAL 行 1050-1051
        AE->>AMS: 弹错误对话框 行 1052-1054
        AE->>AE: 弹过记时间 行 1074
    end
    Note over AE: persistent 进程在行 898 豁免
    Note over C: MIN_CRASH_INTERVAL 默认 2 分钟 行 183 行 493
```

**看图要点**：一个 `||` 把「崩太快」和「超崩溃上限」合并成同一条降级分支；非命中分支走到弹框前还要过同一个 `MIN_CRASH_INTERVAL` 节流。

**自测问题**：
- Q2-1：2 分钟内崩 2 次与 12 小时内崩 13 次，走同一个分支吗？（是，行 889 的 `||`。）
- Q2-2：为什么 persistent 进程不被标记 bad？（行 898 `if (!persistent)`，系统关键进程必须持续运行。）

---

## Stage 3：四类 ANR 触发源与真实超时

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActiveServices.java` 行 209、212、5733、5736、5769、5780、5848
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\BroadcastQueue.java` 行 2063、2078、2090、2097、2105、2115、2179-2184；`源码根目录\frameworks\base\services\core\java\com\android\server\am\BroadcastConstants.java` 行 52、104
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 529-530、18003-18034；`源码根目录\frameworks\native\libs\input\android\os\IInputConstants.aidl` 行 26；`源码根目录\frameworks\base\core\java\android\os\Build.java` 行 1226-1227
- **打开 4**：`源码根目录\frameworks\base\core\java\android\content\ContentResolver.java` 行 786-787、794-795；`源码根目录\frameworks\base\services\core\java\com\android\server\am\ContentProviderHelper.java` 行 908-929、1159-1165

**先看什么（带着问题）**：
1. Service / 广播 / 输入 / Provider 四类超时，各自的常量写在哪个文件？
2. 「Service 超时 20 秒」这句话为什么不准确？
3. Provider **发布超时**与 Provider **响应超时**是不是一回事？

**答案要点（读完核对）**：
1. Service：`SERVICE_TIMEOUT = 20 * 1000 * HW_TIMEOUT_MULTIPLIER`（行 209）、`SERVICE_BACKGROUND_TIMEOUT = ×10`（行 212）；`serviceTimeout`（行 5733）调试中豁免（行 5736），anrMessage 格式 `"executing service " + shortInstanceName`（行 5769），行 5780 交 `mAnrHelper`；定时器投递 `scheduleServiceTimeoutLocked`（行 5848）。
2. 广播：常量在 **AMS** 而非 BroadcastConstants——`BROADCAST_FG_TIMEOUT = 10s×倍率`（AMS 行 529）、`BROADCAST_BG_TIMEOUT = 60s×倍率`（行 530），注入到队列的 `mConstants.TIMEOUT`；`BroadcastConstants.java` 行 52 只是兜底 `DEFAULT_TIMEOUT`，字段 `TIMEOUT` 在行 104。判定 `broadcastTimeoutLocked`（行 2078）：开机早期跳过（行 2090）、豁免广播（行 2097）、超时基准 `r.receiverTime + mConstants.TIMEOUT`（行 2105），到点先 `finishReceiverLocked` + `scheduleBroadcastsLocked`（行 2179-2181）再报 ANR（行 2184）。
3. 输入：Java 侧只是终点 `AMS.inputDispatchingTimedOut`（行 18003），annotation 在行 18012/18014，调试豁免行 18019，MTK `mAnrManager.isAnrDeferrable()` 行 18023，最终行 18033 `mAnrHelper.appNotResponding`。判定在 Native：默认 5s（`IInputConstants.aidl` 行 26），乘 `HwTimeoutMultiplier`。
4. 倍率：`Build.HW_TIMEOUT_MULTIPLIER = SystemProperties.getInt("ro.hw_timeout_multiplier", 1)`（行 1226-1227）——**所有超时都乘它**，模拟器上不是 20 秒。
5. Provider：PUBLISH 超时 10s×倍率（`ContentResolver.java` 行 786-787）→ `processContentProviderPublishTimedOutLocked`（CPH 行 1159-1165）**直接移除进程**；READY 超时 = PUBLISH+10s（行 794-795）；真正产生 ANR 的是**调用方等 provider 响应超时**：`appNotRespondingViaProvider`（行 908）末尾行 929 `mAnrHelper.appNotResponding(host, "ContentProvider not responding")`。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AS as ActiveServices
    participant BQ as BroadcastQueue
    participant AMS as ActivityManagerService
    participant CPH as ContentProviderHelper
    participant AH as AnrHelper
    participant ID as InputDispatcher
    AS->>AS: serviceTimeout 行 5733
    AS->>AH: executing service 行 5780
    AS->>AS: scheduleServiceTimeoutLocked 行 5848
    BQ->>BQ: broadcastTimeoutLocked 行 2078
    BQ->>BQ: finishReceiverLocked 与 scheduleBroadcastsLocked 行 2179-2181
    BQ->>AH: appNotResponding 行 2184
    ID->>AMS: inputDispatchingTimedOut 行 18003
    AMS->>AH: appNotResponding 行 18033
    CPH->>CPH: processContentProviderPublishTimedOutLocked 直接移除进程 行 1159-1165
    CPH->>AH: appNotResponding ContentProvider not responding 行 929
    Note over AMS: 超时都乘 Build.HW_TIMEOUT_MULTIPLIER 行 1226-1227
```

**看图要点**：四类超时源最后全部汇到 `AnrHelper.appNotResponding`，但 Provider 的 PUBLISH 超时是直接移除进程、不报 ANR，别和响应超时混在一起。

**自测问题**：
- Q3-1：广播超时常量到底定义在哪个文件？（AMS 行 529/530；`BroadcastConstants.java` 只有兜底默认。）
- Q3-2：Provider 10 秒没 publish，会报 ANR 吗？（不会，直接杀进程，CPH 行 1159-1165。）

---

## Stage 4：AnrHelper——三重去重、异步队列与过期降级

- **打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AnrHelper.java` 行 45、50、77-101、103-106、130-160、165-168

**先看什么（带着问题）**：
1. `appNotResponding` 为什么要「只入队」？
2. 哪三处去重？排队过久会发生什么？
3. 消费线程何时创建、何时退出？

**答案要点（读完核对）**：
1. 入队（行 77-101）：`incomingPid == 0` 跳过（行 82-86）；`mProcessingPid == incomingPid` 跳过（行 87-90）；队列已有同 pid 跳过（行 91-96）；然后行 97-98 `mAnrRecords.add`，行 100 `startAnrConsumerIfNeeded`。整个过程只持 `mAnrRecords` 短锁，**不做 dump**。
2. 消费线程行 103-106 按需 `new AnrConsumerThread().start()`；`run()` 在行 130-160：先 `scheduleBinderHeavyHitterAutoSamplerIfNecessary()`（行 133），pid 已变丢弃（行 135-140），`reportLatency = startTime - r.mTimestamp`（行 144），超过 `EXPIRED_REPORT_TIME_MS=1 分钟`（行 45）则 `onlyDumpSelf=true`（行 145），行 146 调真正的执行体；日志 `Completed ANR ... latency ...`（行 148-150）；行 153-160 复位状态并按需再起线程。
3. 连续 ANR：`CONSECUTIVE_ANR_TIME_MS=2 分钟`（行 50），行 167 判定后行 168 自动开 Binder heavy hitter 采样。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Caller as 超时源
    participant AH as AnrHelper
    participant ACT as AnrConsumerThread
    Caller->>AH: appNotResponding 行 77
    AH->>AH: incomingPid 等于 0 跳过 行 82-86
    AH->>AH: mProcessingPid 相同跳过 行 87-90
    AH->>AH: 队列已有同 pid 跳过 行 91-96
    AH->>AH: mAnrRecords.add 行 97-98
    AH->>ACT: startAnrConsumerIfNeeded 行 100
    AH->>ACT: new AnrConsumerThread start 行 103-106
    loop 消费队列
        ACT->>ACT: reportLatency 行 144
        alt latency 超过 EXPIRED_REPORT_TIME_MS
            ACT->>ACT: onlyDumpSelf true 行 145
        end
        ACT->>ACT: 调真正的执行体 行 146
    end
    ACT->>ACT: 复位状态并按需再起线程 行 153-160
    Note over AH: CONSECUTIVE_ANR_TIME_MS 连续 ANR 开采样 行 167-168
```

**看图要点**：`appNotResponding` 只入队、只持短锁，真正耗时的 dump 全部搬到按需创建的 `AnrConsumerThread`；排队超过 1 分钟会自动降级成 `onlyDumpSelf`。

**自测问题**：
- Q4-1：为什么 ANR 不直接丢给 AMS 的 handler 做？（dump 栈要好几秒、总预算 20 秒，同步做会占死 system_server。）
- Q4-2：雪崩时大量 ANR 排队，traces 为什么可能失真？（latency 超 1 分钟会 `onlyDumpSelf`，AnrHelper 行 145。）

---

## Stage 5：ANR 执行体与 traces 文件

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessErrorStateRecord.java` 行 254-356、411-458、534-579、645-647
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 3486、3521、3555、3569-3578、3666
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 8998-9019、9069、9074；`源码根目录\frameworks\base\services\core\java\com\android\server\am\DropboxRateLimiter.java` 行 32、34、36、59、73、81、99

**先看什么（带着问题）**：
1. `appNotResponding` 的五个提前返回条件是什么？
2. dump 名单分几档？后台 ANR 为什么 traces 很短？
3. traces 文件叫什么、放在哪？DropBox 为什么可能被限流掉？

**答案要点（读完核对）**：
1. 主函数 `appNotResponding`（行 254）建 `firstPids`（行 257）与 `lastPids`（行 258）；行 276 判 `isSilentAnr()`；五个提前返回：关机中（行 282-284）、已 ANR（行 285-287）、正在崩溃（行 288-290）、已被 AM 杀（行 291-293）、已死（行 294-296）；行 302 `setNotResponding(true)`，行 306 写 `AM_ANR` event log。
2. 名单：`firstPids` 依次是 ANR 进程自己（行 326）→ 父进程（行 334）→ `system_server`（行 336）→ persistent（行 343-344）→ 疑似 IME（行 346-347）；其余进 `lastPids`（行 350）。`isSilentAnr()`（行 645-647）= `!getShowBackground() && !isInterestingForBackgroundTraces()`，为 true 时行 441-443 不采 CPU、不 dump 他人。
3. dump：`ProcessCpuTracker`（行 411）、native 进程列表（行 416-423）、`dumpStackTraces`（行 441）、CPU 状态（行 447）/ 负载（行 448）、PSI（行 410）；兜底行 458 `Process.sendSignal(pid, SIGNAL_QUIT)`。
4. 落盘与处置：行 534 `addErrorToDropBox("anr", ...)`；后台静默 ANR 行 559-561 `killLocked("bg anr", REASON_ANR)`；前台才行走 576 `SHOW_NOT_RESPONDING_UI_MSG` + 行 579 `sendMessageDelayed(...)`。
5. 文件：`ANR_TRACE_DIR = "/data/anr"`（AMS 行 510）；`ANR_FILE_PREFIX = "anr_"`（行 3570）+ 时间戳格式（行 3574）+ 文件名（行 3578）；总预算 `20 * 1000 * HW_TIMEOUT_MULTIPLIER`（行 3666）。**不是单一 traces.txt**。
6. DropBox：`addErrorToDropBox`（行 8998）注释行 9005-9006 强调**绝不能持 AMS 锁**，否则挡住 Watchdog；三处早退：服务未就绪（行 9009）、tag 未启用（行 9014）、限流（行 9018-9019）；被丢条数写进下一条头（行 9069）；I/O 在独立 worker 线程（行 9074）。限流参数：10 分钟窗口（RateLimiter 行 32）、最多 6 条（行 36）、30 分钟清桶（行 34/99）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AH as AnrHelper
    participant PESR as ProcessErrorStateRecord
    participant AMS as ActivityManagerService
    participant DB as DropBox
    participant RL as DropboxRateLimiter
    AH->>PESR: appNotResponding 行 254
    PESR->>PESR: 判 isSilentAnr 行 276
    alt 关机中或已 ANR 或正在崩溃或已被杀或已死 行 282-296
        PESR-->>AH: 五个提前返回
    end
    PESR->>PESR: setNotResponding true 行 302
    PESR->>PESR: 写 AM_ANR event log 行 306
    PESR->>PESR: 组装 firstPids 与 lastPids 行 326-350
    PESR->>PESR: dumpStackTraces 行 441
    PESR->>AMS: addErrorToDropBox anr 行 534
    AMS->>DB: addErrorToDropBox 行 8998
    DB->>RL: 限流检查 行 9018-9019
    alt isSilentAnr 为真
        PESR->>PESR: killLocked bg anr 行 559-561
    else 前台 ANR
        PESR->>AMS: SHOW_NOT_RESPONDING_UI_MSG 行 576
    end
    Note over AMS: ANR_TRACE_DIR /data/anr 与总预算 20 秒 行 510 行 3666
```

**看图要点**：`ProcessErrorStateRecord.appNotResponding` 先过五个提前返回条件，再 dump、落 DropBox；后台静默 ANR 只 kill 不弹框，前台才发 `SHOW_NOT_RESPONDING_UI_MSG`。

**自测问题**：
- Q5-1：后台应用 ANR 时用户会看到什么？（什么都看不到，应用被静默杀，行 559-561。）
- Q5-2：dropbox 里没有 ANR 记录，是不是说明没发生 ANR？（不是，可能 tag 未启用、服务未就绪或限流，行 9009/9014/9018。）

---

## Stage 6：Watchdog——system_server 自己卡死

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\Watchdog.java` 行 92、99、103-105、115、193、315-327、424、517、762、857、895-897、947、950
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 2508-2509、16386

**先看什么（带着问题）**：
1. Watchdog 监控的是谁？和 ANR 的判定者有什么不同？
2. 四态如何流转？半超时和全超时的后果一样吗？
3. 为什么说「能拿到 AMS 锁就算活着」？

**答案要点（读完核对）**：
1. `DB = false`（行 92）→ `DEFAULT_TIMEOUT = 60 * 1000`（行 99），可被 `Settings.Global.WATCHDOG_TIMEOUT_MILLIS` 覆盖（行 517）；检查线程行 424 名为 "watchdog"；检查周期 = 超时/2（行 762）。
2. 四态 `COMPLETED / WAITING / WAITED_HALF / OVERDUE`（行 103-105 附近），判定在 `getCompletionStateLocked`（行 315-327）：`latency < mWaitMax/2` → WAITING；`< mWaitMax` → WAITED_HALF；否则 OVERDUE。半超时只 dump 落 `pre_watchdog`（行 947），全超时才杀并落 `watchdog`（行 950）。
3. 处决日志行 895 `*** WATCHDOG KILLING SYSTEM PROCESS`、行 897 `*** GOODBYE!`；杀的是 system_server，触发整机软重启。`allowRestart=false` 时不杀（行 893）。
4. AMS 注册为被监控者：`addMonitor(this)`（行 2508）、`addThread(mHandler)`（行 2509）；`monitor()` 实现在行 16386，只是一行 `synchronized (this) { }`——**拿得到锁 = 活着**。
5. 厂商定制：`TIME_SF_WAIT = 20000`（行 106）、`mSfHang`（行 190、765、811-816）是 SurfaceFlinger 卡死检测，AOSP 原版没有。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AMS as ActivityManagerService
    participant WD as Watchdog
    participant TH as watchdog 检查线程
    AMS->>WD: addMonitor this 行 2508
    AMS->>WD: addThread mHandler 行 2509
    loop 检查周期为超时的一半 行 762
        WD->>TH: 触发检查
        TH->>AMS: monitor 行 16386
        TH->>WD: getCompletionStateLocked 行 315-327
        alt latency 小于 mWaitMax/2
            WD-->>TH: WAITING
        else latency 小于 mWaitMax
            WD->>WD: WAITED_HALF 落 pre_watchdog 行 947
        else 超过 mWaitMax
            WD->>WD: OVERDUE 落 watchdog 行 950
            WD->>AMS: WATCHDOG KILLING SYSTEM PROCESS 行 895
        end
    end
    Note over WD: DEFAULT_TIMEOUT 60 秒 行 99 可被 WATCHDOG_TIMEOUT_MILLIS 覆盖 行 517
```

**看图要点**：`monitor` 只做一次 `synchronized (this)` 空块，拿得到 AMS 锁就算活着；半超时只 dump，全超时才处决 system_server 并触发软重启。

**自测问题**：
- Q6-1：Watchdog 杀的是哪个进程？后果是什么？（system_server；软重启到开机动画。）
- Q6-2：`addErrorToDropBox` 为什么要写「绝不能持 AMS 锁」的注释？（持锁会挡住 Watchdog 复位系统，行 9005-9006。）

---

## 卡点清单（最容易看漏 / 看错）

1. **行号偏移**：`RuntimeInit.uncaughtException` 是行 161 不是 160；AMS `handleApplicationCrash` 行 8574、`handleApplicationCrashInner` 行 8586、`addErrorToDropBox` 行 8998、`monitor()` 行 16386；traces 预算常量在行 3666；文件名规则行 3570/3574/3578。原专题个别行号有 1–4 行偏移，以本文核实值为准。
2. **`BroadcastConstants.java` 没有 FG/BG 常量**：只有兜底 `DEFAULT_TIMEOUT`（行 52）和字段 `TIMEOUT`（行 104）；真实值在 AMS 行 529/530。
3. **两套 Provider 超时别混**：publish 10s → 杀进程（CPH 行 1159）；等调用方响应超时 → ANR（CPH 行 929）。
4. **`MIN_CRASH_INTERVAL` 一常量三用**：崩太快判定（AppErrors 行 888）、repeating 标记（行 942-944）、弹框节流（行 1051）。
5. **厂商定制要跳过**：AppErrors 行 1035-1072 `CtaManager`、AMS 行 8685 `mAmsExt`、行 18023 `mAnrManager`、Watchdog 行 106/190/811-816 `mSfHang` —— AOSP 无，跨基线对照会偏移。
6. **边界说明**：debuggerd 抓信号/tombstone、InputDispatcher 的 `AnrTracker`、tombstoned 写栈都属 Native 层，本文只认调用点（`NativeCrashListener.java` 行 51/196、`AMS.java` 行 18003/3656）；实现不做推测。
7. **`am crash` 与 `dumpsys activity lastanr`**：后者对应 `ActivityTaskManagerService.java` 行 331/332 的命令常量，不是 AMS 自己解析。

---

## 通关标准

- [ ] 能不看稿讲出两条主链：Java/Native Crash → `handleApplicationCrashInner` → AppErrors 降级判定 → dropbox/弹框/杀；ANR 触发源 → `AnrHelper` 入队 → `ProcessErrorStateRecord.appNotResponding` → dump/CPU/dropbox → 弹框或静默杀。
- [ ] 能指出关键分支：AppErrors 行 889（`||` 合并判定）、AnrHelper 行 87-96（去重）、ProcessErrorStateRecord 行 645-647（isSilentAnr）、Watchdog 行 895-897（处决）。
- [ ] 能说出四类 ANR 超时值与常量所在文件（含倍率 `Build.java` 行 1226-1227）。
- [ ] 能回答全部 12 个自测问题，并区分 ANR 与 Watchdog。

---

## 回到专题

| 回看内容 | 专题章节锚点 |
| --- | --- |
| 三类异常的设计动机与 `HW_TIMEOUT_MULTIPLIER` | `../08_error_anr/异常处理ANR与Crash.md#1-功能说明与设计理念` |
| 逐段代码（Crash 汇流、AnrHelper、ANR 主函数、Watchdog） | `../08_error_anr/异常处理ANR与Crash.md#2-核心代码剖析` |
| 三条时序图与 Watchdog 状态流转 | `../08_error_anr/异常处理ANR与Crash.md#3-执行流程mermaid` |
| Q1 超时值、Q3 traces、Q4 不弹框、Q5 Watchdog 区别、Q10 定位线上 ANR | `../08_error_anr/异常处理ANR与Crash.md#4-大厂面试题-top-10-与源码级答案` |
| `dumpsys activity lastanr` / `/data/anr` / `logcat -b events` | `../08_error_anr/异常处理ANR与Crash.md#5-新手阅读指引`、`#8-教学专家补充核心要点` |
| debuggerd / InputDispatcher / tombstoned 边界 | `../08_error_anr/异常处理ANR与Crash.md#6-边界说明` |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
