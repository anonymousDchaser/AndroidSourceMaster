# 异常处理：ANR 与 Crash（功能 8）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **源码基线**：`源码根目录`（本机真实 Android 源码树，含 MTK 平台定制）
>
> **核心文件清单**
>
> | 作用 | 路径（相对 AOSP 源码根目录） |
> | --- | --- |
> | AMS 主体（崩溃入口 / dropbox / dumpStackTraces） | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` |
> | Java Crash 策略中枢 | `frameworks/base/services/core/java/com/android/server/am/AppErrors.java` |
> | ANR 异步排队器 | `frameworks/base/services/core/java/com/android/server/am/AnrHelper.java` |
> | ANR 真正的执行体 | `frameworks/base/services/core/java/com/android/server/am/ProcessErrorStateRecord.java` |
> | Native Crash 监听 | `frameworks/base/services/core/java/com/android/server/am/NativeCrashListener.java` |
> | 崩溃/ANR 弹框 | `AppErrorDialog.java`、`AppNotRespondingDialog.java`、`ErrorDialogController.java`、`AppErrorResult.java` |
> | DropBox 限流 | `frameworks/base/services/core/java/com/android/server/am/DropboxRateLimiter.java` |
> | 超时常量 | `ActiveServices.java`、`BroadcastConstants.java`、`ActivityManagerConstants.java`、`frameworks/base/core/java/android/content/ContentResolver.java` |
> | system_server 看门狗 | `frameworks/base/services/core/java/com/android/server/Watchdog.java` |
> | 应用进程崩溃入口 | `frameworks/base/core/java/com/android/internal/os/RuntimeInit.java` |
>
> **一句话摘要**：AMS 把「应用出错」拆成 Java Crash、Native Crash、ANR 三条完全独立的链路，前两条最终汇流到 `handleApplicationCrashInner` → `AppErrors`，第三条走 `AnrHelper` 异步线程 → `ProcessErrorStateRecord.appNotResponding`；而 system_server 自身卡死则由 `Watchdog` 兜底，直接自杀重启。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

异常处理回答的是「**系统如何发现并处置三类『进程异常』：Java Crash、Native Crash、ANR**」的问题。三者检测方式不同（应用自杀前上报 / debuggerd 信号通知 / AMS 定时器判定），但后半段处置高度复用：记录到 DropBox、统计崩溃次数、决定弹不弹框、必要时杀进程。

### 1.2 为什么（Why）

1. **为什么 Crash 的杀进程由应用自己做**：`RuntimeInit` 的 `finally` 无条件 `Process.killProcess` + `System.exit(10)`——AMS 若同步杀会引入「杀的过程中进程又跑了」的竞态，且应用自己知道已不可救药（1.4 设计要点 1）。
2. **为什么 Native Crash 复用 Java Crash 后半段**：native 只是「换个触发源」，dropbox、崩溃计数、弹框逻辑完全一样——复用避免两套实现漂移（设计要点 2）。
3. **为什么 ANR 处理必须异步**：dump 栈要好几秒（20 秒预算），在 AMS 主锁里同步做会拖垮整个 system_server——所以 `appNotResponding` 只入队（设计要点 3）。
4. **为什么要对反复崩溃降级**：不降级就会被一个快速崩溃的应用刷屏弹框，且它本来就没救——`MIN_CRASH_INTERVAL`/`PROCESS_CRASH_COUNT_LIMIT` 判定后直接杀（设计要点 4）。
5. **为什么超时统一乘 `HW_TIMEOUT_MULTIPLIER`**：慢设备（模拟器）需要整体放大所有超时，否则误报 ANR——这是「一个开关全局生效」的设计（设计要点 5）。

### 1.3 怎么做（How）

一句话：**Crash 由应用进程自己上报（Java 走 `RuntimeInit` / Native 走 debuggerd）→ AMS `handleApplicationCrash` 收口 → 统计与降级判定 → 弹框或直接杀；ANR 由 AMS 定时器判定 → `AnrHelper.appNotResponding` 异步入队 → 收集 traces/CPU → DropBox 落盘 → 弹框或杀进程；system_server 自身卡死由 Watchdog 心跳检测并自杀重启**。细节见第 2 章（代码）、第 3 章（时序）、第 7 章（模块关系）。

### 1.4 三类异常必须先分清

| 类型 | 触发者 | 检测方式 | 首个入口 |
| --- | --- | --- | --- |
| **Java Crash** | 应用进程自己 | 未捕获异常走到 `Thread.UncaughtExceptionHandler` | `RuntimeInit.KillApplicationHandler.uncaughtException`，`frameworks/base/core/java/com/android/internal/os/RuntimeInit.java` 行 161 |
| **Native Crash** | 应用进程自己（信号） | debuggerd 捕获 SIGSEGV 等，通过 unix socket 通知 system_server | `NativeCrashListener`，`NativeCrashListener.java` 行 45、114-137 |
| **ANR** | **AMS 自己判定** | AMS 侧起定时器，到点应用还没回话 | `AnrHelper.appNotResponding`，`AnrHelper.java` 行 71、77 |

> 关键区别：Crash 是「应用告诉系统我死了」，**进程一定会退出**；ANR 是「系统认为应用没反应」，**进程当时还活着**，甚至主线程可能根本没卡（见 Q2）。

### 1.5 设计要点

1. **Crash 的杀进程动作由应用自己做，不是 AMS 做**。`RuntimeInit.java` 行 177-192：先同步 Binder 调用 `handleApplicationCrash`，`finally` 里无条件 `Process.killProcess(Process.myPid())` + `System.exit(10)`。AMS 只负责记录与弹框决策。
2. **Native Crash 复用 Java Crash 的后半段**。`NativeCrashListener.java` 行 88 直接调 `mAm.handleApplicationCrashInner("native_crash", ...)`，只是 `eventType` 不同、`exceptionClassName` 被伪造成 `"Native crash"`（行 80）。这样 dropbox、崩溃计数、弹框逻辑全部复用。
3. **ANR 处理被彻底异步化**。`AnrHelper.java` 行 34-36 注释写得很直白：dump 一次栈可能要好几秒（`dumpStackTraces` 内部允许 20 秒预算，见 `ActivityManagerService.java` 行 3665），如果在 AMS 主锁里同步做，整个 system_server 会被拖垮。所以 `appNotResponding` 只做入队（行 97-98），真正的活交给按需创建的 `AnrConsumerThread`（行 104-106、113-163）。
4. **反复崩溃要降级处理，不能无限弹框**。`AppErrors.handleAppCrashLSPB` 行 887-889 用两个条件判定「这个进程没救了」：`MIN_CRASH_INTERVAL` 内再次崩溃（快速崩溃），或者 `PROCESS_CRASH_COUNT_RESET_INTERVAL` 窗口内崩溃次数超 `PROCESS_CRASH_COUNT_LIMIT`。命中后标记 bad process 并直接杀（行 908-929）。
5. **超时值统一乘 `Build.HW_TIMEOUT_MULTIPLIER`**。`frameworks/base/core/java/android/os/Build.java` 行 1226-1227，读 `ro.hw_timeout_multiplier`，默认 1。模拟器等慢设备可整体放大所有超时，避免误报 ANR。**面试时说「Service 超时 20 秒」是不完整的，准确说法是 `20 * 1000 * HW_TIMEOUT_MULTIPLIER`**。
6. **应用 ANR 与 system_server 卡死是两套机制**。前者是 AMS 对别人的超时判定；后者是 `Watchdog` 对自己的心跳检测，超时后 `WATCHDOG KILLING SYSTEM PROCESS` 直接自杀（`Watchdog.java` 行 895-897）。
7. **DropBox 必须限流**。`ActivityManagerService.addErrorToDropBox` 行 9016-9018 先问 `DropboxRateLimiter.shouldRateLimit`，命中直接 return，防止一个疯狂崩溃的应用把 `/data/system/dropbox` 写爆。
8. **本版本含 MTK 定制分支**，读码时要能识别并跳过：`mAmsExt.onNotifyAppCrash`（AMS 行 8684）、`mAnrManager.startAnrDump`（`ProcessErrorStateRecord.java` 行 368-371）、`CtaManager` 权限弹框（`AppErrors.java` 行 1036-1072）、Watchdog 里的 `mSfHang` / `exceptionHang`（`Watchdog.java` 行 811-816、902）。AOSP 原版没有这些。

---

## 2. 核心代码剖析

### 2.0 先看一张图：三类异常如何汇流到 AMS 处置

```mermaid
graph TD
    JC["Java Crash 未捕获异常"]
    NC["Native Crash 信号"]
    ANR["ANR 定时器超时"]
    RUNT["RuntimeInit 上报"]
    DBG["debuggerd 通知"]
    ANR2["AnrHelper 异步入队"]
    AMS["AMS 收口处置"]
    DB["DropBox 记录"]
    COUNT["崩溃计数 降级判定"]
    DIALOG["弹框 或 直接杀进程"]
    JC --> RUNT
    RUNT -->|handleApplicationCrash| AMS
    NC --> DBG
    DBG -->|handleApplicationCrashInner| AMS
    ANR --> ANR2
    ANR2 -->|appNotResponding 入队| AMS
    AMS -->|addErrorToDropBox 限流| DB
    AMS -->|崩溃统计与降级| COUNT
    COUNT -->|弹框或杀| DIALOG
```

**知识点评述（先理解再读码）**：第 2 章 2.1-2.9 沿「三类触发源 → 汇流到 AMS → 统计降级 → 弹框/杀进程」+「ANR 的异步收集（traces/CPU/dropbox）」+「Watchdog 独立心跳」展开。**读代码时抓住两条分界线**：一是「**Crash 与 ANR 的检测方不同**」——Crash 是应用自己/信号驱动，ANR 是 AMS 定时器驱动（2.7 的四类超时）；二是「**ANR 处理必须异步**」——dump 栈耗时长，`appNotResponding` 只入队（2.4）。Watchdog（2.8）是另一条独立链路，别和 ANR 混为一谈。

### 2.1 Java Crash 起点：应用进程自杀前的最后一次 Binder 调用

`源码根目录\frameworks\base\core\java\com\android\internal\os\RuntimeInit.java`

```java
// 行 160-194：KillApplicationHandler.uncaughtException
@Override
public void uncaughtException(Thread t, Throwable e) {
    try {
        ensureLogging(t, e);
        if (mCrashing) return;          // 行 166：防重入，崩溃上报本身崩溃时不死循环
        mCrashing = true;
        if (ActivityThread.currentActivityThread() != null) {
            ActivityThread.currentActivityThread().stopProfiling();  // 行 173：先 flush profiling 缓冲
        }
        // 行 177-178：同步 Binder 进 system_server，把异常信息打包过去
        ActivityManager.getService().handleApplicationCrash(
                mApplicationObject, new ApplicationErrorReport.ParcelableCrashInfo(e));
    } catch (Throwable t2) {
        // ...
    } finally {
        Process.killProcess(Process.myPid());   // 行 191：无论如何都要死
        System.exit(10);                        // 行 192
    }
}
```

要点：`handleApplicationCrash` 是**同步阻塞**调用，AMS 侧的弹框等待（`AppErrorResult.get()`）会把崩溃进程卡在这里，直到用户点掉对话框——这就是「崩溃后进程要过一会儿才真正消失」的原因。

### 2.2 AMS 收口：Java 与 Native 汇流

`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java`

```java
// 行 8573-8580：Binder 入口，仅做 processName 归一
public void handleApplicationCrash(IBinder app,
        ApplicationErrorReport.ParcelableCrashInfo crashInfo) {
    ProcessRecord r = findAppProcess(app, "Crash");
    final String processName = app == null ? "system_server"
            : (r == null ? "unknown" : r.processName);
    handleApplicationCrashInner("crash", r, processName, crashInfo);   // 行 8579
}

// 行 8585-8693：真正的处理体（Native crash 也走这里，eventType="native_crash"）
void handleApplicationCrashInner(String eventType, ProcessRecord r, String processName,
        ApplicationErrorReport.CrashInfo crashInfo) {
    // ...
    EventLogTags.writeAmCrash(...);                       // 行 8613：写 event log，am_crash
    FrameworkStatsLog.write(FrameworkStatsLog.APP_CRASH_OCCURRED, ...);  // 行 8626
    // ...
    mAmsExt.onNotifyAppCrash(...);                        // 行 8684：MTK 定制，AOSP 无
    addErrorToDropBox(eventType, r, processName, null, null, null, null,
            null, null, crashInfo, ...);                  // 行 8688-8690：落 dropbox
    mAppErrors.crashApplication(r, crashInfo);            // 行 8692：交给策略层
}
```

### 2.3 崩溃策略核心：什么时候不弹框、直接杀

`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppErrors.java`

```java
// 行 860-946（节选）：handleAppCrashLSPB
final boolean quickCrash = crashTime != null
        && now < crashTime + ActivityManagerConstants.MIN_CRASH_INTERVAL;   // 行 887-888
if (quickCrash || isProcOverCrashLimitLBp(app, now)) {                      // 行 889
    Slog.w(TAG, "Process " + processName + " has crashed too many times, killing!"
            + " Reason: " + (quickCrash ? "crashed quickly" : "over process crash limit"));
    EventLog.writeEvent(EventLogTags.AM_PROCESS_CRASHED_TOO_MUCH, userId, processName, uid);
    mService.mAtmInternal.onHandleAppCrash(proc);
    if (!persistent) {                                                      // 行 898
        EventLog.writeEvent(EventLogTags.AM_PROC_BAD, userId, uid, processName);
        markBadProcess(processName, app.uid,
                new BadProcessInfo(now, shortMsg, longMsg, stackTrace));    // 行 908-909
        errState.setBad(true);                                              // 行 913
        // 行 928-929：连同进程内的 Service 一起干掉，不再自动重启
        mService.mProcessList.removeProcessLocked(app, false, tryAgain,
                ApplicationExitInfo.REASON_CRASH, "crash");
        if (!showBackground) return false;   // 行 931-933：返回 false → 调用方不弹框
    }
} else {
    // 行 942-944：非「崩太快」，但在 MIN_CRASH_INTERVAL 内重复崩过 → 弹「重复崩溃」样式
    if (data != null && crashTimePersistent != null
            && now < crashTimePersistent + ActivityManagerConstants.MIN_CRASH_INTERVAL) {
        data.repeating = true;
    }
}
```

**真实常量值**（`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerConstants.java`）：

| 常量 | 默认值 | 行号 | 含义 |
| --- | --- | --- | --- |
| `MIN_CRASH_INTERVAL` | `2 * 60 * 1000`（120 秒） | 行 183 定义默认值 / 行 493 赋值 | 两次崩溃间隔小于此值即判「崩太快」 |
| `PROCESS_CRASH_COUNT_RESET_INTERVAL` | `12 * 60 * 60 * 1000`（12 小时） | 行 185 / 行 502 | 崩溃计数窗口 |
| `PROCESS_CRASH_COUNT_LIMIT` | `12` | 行 186 / 行 510 | 窗口内允许的最大崩溃次数 |

还有一个容易被忽略的**弹框节流**（`AppErrors.java` 行 1050-1051）：
```java
final boolean shouldThottle = crashShowErrorTime != null
        && now < crashShowErrorTime + ActivityManagerConstants.MIN_CRASH_INTERVAL;
```
即使没到「杀」的程度，120 秒内也只弹一次崩溃框（`mProcessCrashShowDialogTimes` 记录时间，行 1074）。

### 2.4 ANR 异步排队：为什么必须异步

`源码根目录\frameworks\base\services\core\java\com\android\server\am\AnrHelper.java`

```java
// 行 77-101：入队即返回，调用方（持 AMS 锁的线程）不阻塞
void appNotResponding(ProcessRecord anrProcess, String activityShortComponentName,
        ApplicationInfo aInfo, String parentShortComponentName,
        WindowProcessController parentProcess, boolean aboveSystem, String annotation) {
    final int incomingPid = anrProcess.mPid;
    synchronized (mAnrRecords) {
        if (incomingPid == 0) return;                       // 行 82-86：zygote 异常，跳过
        if (mProcessingPid == incomingPid) return;          // 行 87-90：同一 pid 正在处理，去重
        for (int i = mAnrRecords.size() - 1; i >= 0; i--) {
            if (mAnrRecords.get(i).mPid == incomingPid) return;  // 行 91-96：已排队，去重
        }
        mAnrRecords.add(new AnrRecord(anrProcess, ...));    // 行 97-98
    }
    startAnrConsumerIfNeeded();                             // 行 100
}

// 行 130-151：消费线程，逐条串行处理
public void run() {
    AnrRecord r;
    while ((r = next()) != null) {
        final int currentPid = r.mApp.mPid;
        if (currentPid != r.mPid) continue;                 // 行 135-140：进程已重启/已死，丢弃
        final long startTime = SystemClock.uptimeMillis();
        final long reportLatency = startTime - r.mTimestamp;
        // 行 145：排队超过 1 分钟，信息已过期 → 降级为只 dump 自己
        final boolean onlyDumpSelf = reportLatency > EXPIRED_REPORT_TIME_MS;
        r.appNotResponding(onlyDumpSelf);                   // 行 146
    }
    mRunning.set(false);                                    // 行 153
}
```

**本版本 AnrHelper 常量**：`EXPIRED_REPORT_TIME_MS = 1 分钟`（行 45）、`CONSECUTIVE_ANR_TIME_MS = 2 分钟`（行 50，两次 ANR 间隔小于它则触发 Binder heavy hitter 采样，行 165-169）。

### 2.5 ANR 执行体：收集 pid → dump → CPU → dropbox → 弹框

`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessErrorStateRecord.java`

```java
// 行 254-356（节选）：appNotResponding 的前半段
void appNotResponding(String activityShortComponentName, ApplicationInfo aInfo,
        String parentShortComponentName, WindowProcessController parentProcess,
        boolean aboveSystem, String annotation, boolean onlyDumpSelf) {
    ArrayList<Integer> firstPids = new ArrayList<>(5);       // 行 257：必 dump
    SparseArray<Boolean> lastPids = new SparseArray<>(20);   // 行 258：候选，按 CPU 排序后择优
    // ...
    isSilentAnr = isSilentAnr();                             // 行 276：后台 ANR 判定
    synchronized (mService) {
        if (mService.mAtmInternal.isShuttingDown()) return;  // 行 282-284：关机中不报 ANR
        else if (isNotResponding()) return;                  // 行 285-287：已在 ANR，去重
        else if (isCrashing()) return;                       // 行 288-290：正在崩溃，让 Crash 流程走
        else if (mApp.isKilledByAm() || mApp.isKilled()) return;  // 行 291-296
        setNotResponding(true);                              // 行 302
        EventLog.writeEvent(EventLogTags.AM_ANR, ...);       // 行 306：am_anr 事件
        firstPids.add(pid);                                  // 行 326：第一个永远是 ANR 进程自己
        if (!isSilentAnr && !onlyDumpSelf) {                 // 行 329
            if (parentPid != pid) firstPids.add(parentPid);  // 行 334：父进程
            if (MY_PID != pid && MY_PID != parentPid) firstPids.add(MY_PID);  // 行 336：system_server
            mService.mProcessList.forEachLruProcessesLOSP(false, r -> {
                if (r.isPersistent()) firstPids.add(myPid);              // 行 343-344：persistent 进程
                else if (r.mServices.isTreatedLikeActivity()) firstPids.add(myPid);  // 行 346-347：疑似输入法
                else lastPids.put(myPid, Boolean.TRUE);                  // 行 350
            });
        }
    }
```

```java
// 行 411-463（节选）：真正 dump
ProcessCpuTracker processCpuTracker = new ProcessCpuTracker(true);       // 行 411
String[] nativeProcs = isSilentAnr || onlyDumpSelf ? /* 仅自身命中时 */ : NATIVE_STACKS_OF_INTEREST;  // 行 414-424
int[] pids = nativeProcs == null ? null : Process.getPidsForCommands(nativeProcs);  // 行 426
File tracesFile = ActivityManagerService.dumpStackTraces(firstPids,
        isSilentAnr ? null : processCpuTracker,      // 行 442：后台 ANR 不做 CPU 排序，省 0.5 秒
        isSilentAnr ? null : lastPids,
        nativePids, tracesFileException, offsets, annotation, criticalEventLog);  // 行 441-443
if (isMonitorCpuUsage()) {
    mService.updateCpuStatsNow();                    // 行 446
    mService.mAppProfiler.printCurrentCpuState(report, anrTime);  // 行 447
}
if (tracesFile == null) {
    Process.sendSignal(pid, Process.SIGNAL_QUIT);    // 行 458：兜底，SIGQUIT 让 ART 自己打栈
}
```

```java
// 行 534-580（节选）：落 dropbox → 后台 ANR 直接杀 → 前台 ANR 弹框
mService.addErrorToDropBox("anr", mApp, mApp.processName, activityShortComponentName,
        parentShortComponentName, parentPr, null, report.toString(), tracesFile,
        null, new Float(loadingProgress), incrementalMetrics, errorId);   // 行 534-536
// ...
if (isSilentAnr() && !mApp.isDebugging()) {
    mApp.killLocked("bg anr", ApplicationExitInfo.REASON_ANR, true);      // 行 559-561：静默杀
    return;
}
makeAppNotRespondingLSP(...);                                             // 行 566
Message msg = Message.obtain();
msg.what = ActivityManagerService.SHOW_NOT_RESPONDING_UI_MSG;             // 行 576
msg.obj = new AppNotRespondingDialog.Data(mApp, aInfo, aboveSystem);
mService.mUiHandler.sendMessageDelayed(msg, anrDialogDelayMs);            // 行 579
```

`isSilentAnr()` 定义在行 645-647：`!getShowBackground() && !isInterestingForBackgroundTraces()`——**这就是「后台应用 ANR 不弹框、直接被杀」的源码依据**。

### 2.6 traces 文件怎么来的

`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java`

```java
// 行 3485-3564（节选）：dumpStackTraces
if (processCpuTracker != null) {
    processCpuTracker.init();
    Thread.sleep(200);                       // 行 3498：采样 200ms
    processCpuTracker.update();
    for (int i = 0; i < N && extraPids.size() < 5; i++) {   // 行 3507：最多再取 5 个高 CPU 进程
        if (lastPids.indexOfKey(stats.pid) >= 0) extraPids.add(stats.pid);
    }
}
final File tracesDir = new File(ANR_TRACE_DIR);   // 行 3520，ANR_TRACE_DIR = "/data/anr"（行 509）
maybePruneOldTraces(tracesDir);                   // 行 3523：清理旧文件
tracesFile = createAnrDumpFile(tracesDir);        // 行 3530
// 行 3540-3552：先写 Subject 头 + CriticalEventLog 段
Pair<Long, Long> offsets = dumpStackTraces(
        tracesFile.getAbsolutePath(), firstPids, nativePids, extraPids);  // 行 3554-3555

// 行 3569-3577：文件名规则
static final String ANR_FILE_PREFIX = "anr_";
sAnrFileDateFormat = new SimpleDateFormat("yyyy-MM-dd-HH-mm-ss-SSS");     // 行 3573
final File anrFile = new File(tracesDir, ANR_FILE_PREFIX + formattedDate);// 行 3577

// 行 3664-3665：总预算
// We must complete all stack dumps within 20 seconds.
long remainingTime = 20 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;
```

**结论**：本版本 traces 文件是 `/data/anr/anr_yyyy-MM-dd-HH-mm-ss-SSS`（**不是**老版本的单一 `/data/anr/traces.txt`）。

### 2.7 四类 ANR 触发源与真实超时值（全部实测行号）

先把「四大组件 → 谁会产生 ANR」对齐：

| 组件/场景 | 是否直接产生 ANR | 超时默认值 | 判定位置 | 关键差异 |
|---|---|---|---|---|
| Activity（输入） | 是（Input ANR） | 5s × 倍率 | `InputDispatcher` 判定，回调 AMS `inputDispatchingTimedOut` | 本质是「窗口不消费输入」，不是 Activity 类自己计时 |
| Service | 是 | 前台 20s / 后台 200s × 倍率 | `ActiveServices.serviceTimeout` | 等 `serviceDoneExecuting` 回执；超时先 ANR，不直接杀 |
| Broadcast | 是（仅有序） | 前台 10s / 后台 60s × 倍率 | `BroadcastQueue.broadcastTimeoutLocked` | 只有有序广播等 `finishReceiver`；并行广播不产生广播 ANR |
| ContentProvider | 间接 | publish 10s；调用方等待 = publish + 10s | `ContentProviderHelper` | Provider 发布超时**直接杀进程**；调用方等不到才 ANR |

> 记忆口诀：**Activity 看输入、Service 看回执、Broadcast 看有序、Provider 先杀后 ANR**。

#### (1) Service 超时

`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActiveServices.java`

```java
// 行 208-212：常量
static final int SERVICE_TIMEOUT = 20 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;   // 行 209
static final int SERVICE_BACKGROUND_TIMEOUT = SERVICE_TIMEOUT * 10;           // 行 212

// 行 5733-5782：serviceTimeout（由 AMS.SERVICE_TIMEOUT_MSG 触发，AMS 行 1714）
void serviceTimeout(ProcessRecord proc) {
    synchronized (mAm) {
        if (proc.isDebugging()) return;                       // 行 5736-5739：调试中豁免
        final long maxTime = now -
                (psr.shouldExecServicesFg() ? SERVICE_TIMEOUT : SERVICE_BACKGROUND_TIMEOUT);  // 行 5745-5746
        // 行 5749-5758：找出 executingStart 早于 maxTime 的那个 ServiceRecord
        if (timeout != null && mAm.mProcessList.isInLruListLOSP(proc)) {
            anrMessage = "executing service " + timeout.shortInstanceName;    // 行 5769
        } else {
            // 行 5771-5775：还没到点，把消息顺延
        }
    }
    if (anrMessage != null) {
        mAm.mAnrHelper.appNotResponding(proc, anrMessage);    // 行 5779-5781
    }
}
```
定时器投递点：`scheduleServiceTimeoutLocked`，行 5848-5857。

#### (2) 广播超时

常量在 AMS 而非 BroadcastConstants：

```java
// ActivityManagerService.java 行 527-529
// How long we allow a receiver to run before giving up on it.
static final int BROADCAST_FG_TIMEOUT = 10 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;
static final int BROADCAST_BG_TIMEOUT = 60 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;

// 行 2433-2443：注入到各队列的 BroadcastConstants
foreConstants.TIMEOUT = BROADCAST_FG_TIMEOUT;     // 行 2435
backConstants.TIMEOUT = BROADCAST_BG_TIMEOUT;     // 行 2439
offloadConstants.TIMEOUT = BROADCAST_BG_TIMEOUT;  // 行 2443
```

`BroadcastConstants.java` 行 52 的 `DEFAULT_TIMEOUT = 10_000 * Build.HW_TIMEOUT_MULTIPLIER` 只是**兜底默认值**，实际总被 AMS 覆盖；字段 `public long TIMEOUT` 在行 104。**本版本没有名为 `BROADCAST_FG_TIMEOUT` / `BROADCAST_BG_TIMEOUT` 的字段定义在 BroadcastConstants 里，它们在 AMS 中。**

```java
// BroadcastQueue.java 行 2078-2186（节选）
final void broadcastTimeoutLocked(boolean fromMsg) {
    if (fromMsg) {
        if (!mService.mProcessesReady) return;         // 行 2090-2094：开机早期不判超时
        if (r.timeoutExempt) return;                   // 行 2097-2103：豁免广播
        long timeoutTime = r.receiverTime + mConstants.TIMEOUT;   // 行 2105
        if (timeoutTime > now) { setBroadcastTimeoutLocked(timeoutTime); return; }  // 行 2106-2117
    }
    final boolean debugging = (r.curApp != null && r.curApp.isDebugging());  // 行 2136
    // 行 2179-2181：先把这个广播强制结束，继续跑下一个，不能卡住整条队列
    finishReceiverLocked(r, ...);
    scheduleBroadcastsLocked();
    if (!debugging && anrMessage != null) {
        mService.mAnrHelper.appNotResponding(app, anrMessage);    // 行 2183-2185
    }
}
```

#### (3) 输入事件超时

Java 侧只是回调终点，判定在 Native：

```java
// ActivityManagerService.java 行 17991-18026（节选）：inputDispatchingTimedOut
annotation = "Input dispatching timed out (" + reason + ")";   // 行 18002
if (proc.isDebugging()) return false;                          // 行 18007-18009
if (mAnrManager.isAnrDeferrable()) return false;               // 行 18011-18012：MTK 定制
mAnrHelper.appNotResponding(proc, activityShortComponentName, aInfo,
        parentShortComponentName, parentProcess, aboveSystem, annotation);  // 行 18021-18022
```

超时值（Native 常量，Java 侧有镜像）：
- `源码根目录\frameworks\native\libs\input\android\os\IInputConstants.aidl` 行 26：`const int UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS = 5000; // 5 seconds`
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 86-88：`DEFAULT_INPUT_DISPATCHING_TIMEOUT = UNMULTIPLIED_... * HwTimeoutMultiplier()`
- Java 镜像：`源码根目录\frameworks\base\core\java\android\os\InputConstants.java` 行 21-22 `DEFAULT_DISPATCHING_TIMEOUT_MILLIS`

**即输入事件 ANR 是 5 秒 × multiplier，而且窗口可以自定义（`InputDispatcher.cpp` 行 741 `window->getDispatchingTimeout(...)`）。**

#### (4) ContentProvider 发布超时

```java
// ContentResolver.java（源码根目录\frameworks\base\core\java\android\content\ContentResolver.java）行 786-787
public static final int CONTENT_PROVIDER_PUBLISH_TIMEOUT_MILLIS =
        10 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;
// 行 794-795：等待 provider 就绪的时间 = publish + 10 秒
public static final int CONTENT_PROVIDER_READY_TIMEOUT_MILLIS =
        CONTENT_PROVIDER_PUBLISH_TIMEOUT_MILLIS + 10 * 1000 * Build.HW_TIMEOUT_MULTIPLIER;

// ActivityManagerService.java 行 4885-4890：attach 时投递定时器
if (providers != null && mCpHelper.checkAppInLaunchingProvidersLocked(app)) {
    Message msg = mHandler.obtainMessage(CONTENT_PROVIDER_PUBLISH_TIMEOUT_MSG);
    msg.obj = app;
    mHandler.sendMessageDelayed(msg, ContentResolver.CONTENT_PROVIDER_PUBLISH_TIMEOUT_MILLIS);
}
```

注意：**发布超时不走 ANR，而是直接杀进程**：

```java
// ContentProviderHelper.java 行 1159-1165
void processContentProviderPublishTimedOutLocked(ProcessRecord app) {
    cleanupAppInLaunchingProvidersLocked(app, true);
    mService.mProcessList.removeProcessLocked(app, false, true,
            ApplicationExitInfo.REASON_INITIALIZATION_FAILURE,
            ApplicationExitInfo.SUBREASON_UNKNOWN,
            "timeout publishing content providers");
}
```

真正产生 ANR 的是**调用方等 provider 响应超时**：`ContentProviderHelper.appNotRespondingViaProvider` 行 908-929，末尾 `mService.mAnrHelper.appNotResponding(host, "ContentProvider not responding")`（行 929）。

### 2.8 Watchdog：system_server 自己卡死

`源码根目录\frameworks\base\services\core\java\com\android\server\Watchdog.java`

```java
// 行 99：真实超时值
private static final long DEFAULT_TIMEOUT = DB ? 10 * 1000 : 60 * 1000;   // DB=false（行 92）→ 60 秒
// 行 193：可被 Settings.Global.WATCHDOG_TIMEOUT_MILLIS 覆盖（行 517）
private volatile long mWatchdogTimeoutMillis = DEFAULT_TIMEOUT;

// 行 315-327：四态判定
public int getCompletionStateLocked() {
    if (mCompleted) return COMPLETED;
    long latency = SystemClock.uptimeMillis() - mStartTime;
    if (latency < mWaitMax / 2) return WAITING;
    else if (latency < mWaitMax) return WAITED_HALF;   // 半超时：只 dump 不杀
    return OVERDUE;                                    // 全超时：杀
}

// 行 762：每半个周期检查一次
final long checkIntervalMillis = watchdogTimeoutMillis / 2;

// 行 892-897：处决
} else if (!allowRestart) {
    Slog.w(TAG, "Restart not allowed: Watchdog is *not* killing the system process");
} else {
    Slog.w(TAG, "*** WATCHDOG KILLING SYSTEM PROCESS: " + subject);
    WatchdogDiagnostics.diagnoseCheckers(blockedCheckers);
    Slog.w(TAG, "*** GOODBYE!");
```

AMS 注册为被监控对象：`ActivityManagerService.java` 行 2507-2508

```java
Watchdog.getInstance().addMonitor(this);      // 行 2507：检查 AMS 主锁
Watchdog.getInstance().addThread(mHandler);   // 行 2508：检查 AMS Handler 线程
```

被检查的 `monitor()` 实现（`ActivityManagerService.java` 行 16374-16376）就是一行空同步块——**能拿到锁就算活着**：

```java
public void monitor() {
    synchronized (this) { }
}
```

Watchdog 落 dropbox 的 tag：半超时 `"pre_watchdog"`（行 947），全超时 `"watchdog"`（行 950）。

### 2.9 DropBox 限流

`源码根目录\frameworks\base\services\core\java\com\android\server\am\DropboxRateLimiter.java`

```java
// 行 32-36
private static final long RATE_LIMIT_BUFFER_DURATION = 10 * DateUtils.MINUTE_IN_MILLIS;  // 10 分钟窗口
private static final long RATE_LIMIT_BUFFER_EXPIRY = 3 * RATE_LIMIT_BUFFER_DURATION;     // 30 分钟清理
private static final int RATE_LIMIT_ALLOWED_ENTRIES = 6;                                 // 每窗口 6 条

// 行 59-85（节选）：按 eventType + processName 分桶
public RateLimitResult shouldRateLimit(String eventType, String processName) {
    if (now - errRecord.getStartTime() > RATE_LIMIT_BUFFER_DURATION) { /* 行 73：重置计数 */ }
    if (errRecord.getCount() > RATE_LIMIT_ALLOWED_ENTRIES) { /* 行 81：拒绝 */ }
}
```

调用点：`ActivityManagerService.addErrorToDropBox` 行 9016-9018，被限流时**直接 return，dropbox 里根本不会有这条记录**（但被丢弃的条数会在下一条记录的 header 里体现，行 9068 `sb.append(rateLimitResult.createHeader())`）。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 Java Crash 主链路

```mermaid
sequenceDiagram
    participant APP as 应用主线程
    participant RI as RuntimeInit KillApplicationHandler
    participant AMS as ActivityManagerService
    participant AE as AppErrors
    participant DBOX as DropBoxManager
    participant UI as AppErrorDialog

    APP->>RI: 抛出未捕获异常
    RI->>RI: mCrashing 置位 防重入
    RI->>RI: stopProfiling 刷缓冲
    RI->>AMS: handleApplicationCrash 同步 Binder
    AMS->>AMS: handleApplicationCrashInner
    AMS->>AMS: EventLog am_crash 与 FrameworkStatsLog
    AMS->>DBOX: addErrorToDropBox 先过限流
    AMS->>AE: crashApplication
    AE->>AE: crashApplicationInner
    AE->>AE: makeAppCrashingLocked
    AE->>AE: handleAppCrashLSPB 判定崩太快或超次数
    alt 崩太快或超崩溃上限
        AE->>AE: markBadProcess 与 removeProcessLocked
        AE-->>AMS: 返回 不弹框
    else 正常
        AE->>UI: SHOW_ERROR_UI_MSG 弹框
        UI-->>AE: AppErrorResult 用户选择
        AE->>AE: FORCE_QUIT 或 RESTART 或 MUTE
    end
    AMS-->>RI: Binder 返回
    RI->>APP: killProcess 与 System.exit 10
```

### 3.2 ANR 主链路

```mermaid
sequenceDiagram
    participant SRC as 四类触发源
    participant AH as AnrHelper
    participant TH as AnrConsumerThread
    participant PESR as ProcessErrorStateRecord
    participant AMSD as AMS dumpStackTraces
    participant FS as data anr 目录
    participant UI as AppNotRespondingDialog

    SRC->>AH: appNotResponding 携带 annotation
    AH->>AH: 去重 同 pid 正在处理或已排队则丢弃
    AH->>AH: mAnrRecords 入队
    AH->>TH: startAnrConsumerIfNeeded
    Note over AH,TH: 入队即返回 不占用 AMS 锁
    TH->>TH: 校验 pid 未变
    TH->>TH: 排队超过一分钟则 onlyDumpSelf
    TH->>PESR: appNotResponding
    PESR->>PESR: 关机中或已 ANR 或崩溃中则直接返回
    PESR->>PESR: setNotResponding 与 EventLog am_anr
    PESR->>PESR: 组装 firstPids 与 lastPids
    PESR->>AMSD: dumpStackTraces
    AMSD->>AMSD: ProcessCpuTracker 采样 200 毫秒
    AMSD->>FS: 创建 anr_ 时间戳 文件
    AMSD-->>PESR: 返回 tracesFile 与 offsets
    PESR->>PESR: updateCpuStatsNow 与 printCurrentCpuState
    PESR->>PESR: addErrorToDropBox anr
    alt isSilentAnr 后台 ANR
        PESR->>PESR: killLocked bg anr 静默杀
    else 前台 ANR
        PESR->>UI: SHOW_NOT_RESPONDING_UI_MSG
    end
```

### 3.3 Watchdog 状态流转

```mermaid
stateDiagram-v2
    [*] --> COMPLETED
    COMPLETED --> WAITING: 发起新一轮检查
    WAITING --> COMPLETED: monitor 或 handler 及时返回
    WAITING --> WAITED_HALF: 耗时超过 mWaitMax 的一半
    WAITED_HALF --> COMPLETED: 恢复
    WAITED_HALF --> OVERDUE: 耗时超过 mWaitMax
    WAITED_HALF --> WAITED_HALF: 已 dump 过 继续等
    OVERDUE --> KILL: 杀掉 system_server 触发软重启
    KILL --> [*]
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. ANR 有哪几类触发源？各自超时是多少？说出常量所在文件和行号

**常考厂商**：字节跳动 / 小米 / OPPO / 华为
**考点**：能否脱离网文，给出本版本源码里的真实常量位置。

**答案**：

| 类型 | 超时值 | 常量位置 |
| --- | --- | --- |
| Service 前台 | `20 * 1000 * HW_TIMEOUT_MULTIPLIER` | `ActiveServices.java` 行 209 `SERVICE_TIMEOUT` |
| Service 后台 | 前台值 × 10（默认 200 秒） | `ActiveServices.java` 行 212 `SERVICE_BACKGROUND_TIMEOUT` |
| 广播前台 | `10 * 1000 * HW_TIMEOUT_MULTIPLIER` | `ActivityManagerService.java` 行 528 `BROADCAST_FG_TIMEOUT` |
| 广播后台 | `60 * 1000 * HW_TIMEOUT_MULTIPLIER` | `ActivityManagerService.java` 行 529 `BROADCAST_BG_TIMEOUT` |
| 输入事件 | `5000 * HwTimeoutMultiplier` | `frameworks/native/libs/input/android/os/IInputConstants.aidl` 行 26 |
| ContentProvider 发布 | `10 * 1000 * HW_TIMEOUT_MULTIPLIER` | `ContentResolver.java` 行 786-787 |

- 触发点分别是：`ActiveServices.serviceTimeout` 行 5733；`BroadcastQueue.broadcastTimeoutLocked` 行 2078；`AMS.inputDispatchingTimedOut` 行 17991；`ContentProviderHelper.appNotRespondingViaProvider` 行 908。
- **加分项**：主动补一句「所有值都乘 `Build.HW_TIMEOUT_MULTIPLIER`（`Build.java` 行 1226，读 `ro.hw_timeout_multiplier`），所以模拟器上不是 20 秒」。
- **面试官追问**：「广播那两个常量不是在 BroadcastConstants 里吗？」→ 答：`BroadcastConstants.java` 行 52 只有兜底的 `DEFAULT_TIMEOUT`，实际值在 AMS 构造函数行 2435/2439/2443 注入到 `foreConstants.TIMEOUT` / `backConstants.TIMEOUT`。

### Q2. 发生 ANR 时主线程一定卡住了吗？

**常考厂商**：字节跳动 / 腾讯 / 快手
**考点**：能否区分「超时」与「阻塞」。

**答案**：
- **不一定**。ANR 的判定标准是「在 AMS 起的定时器到点前，指定动作没完成」，不是「主线程处于 BLOCKED 状态」。
- 反例一：广播 `onReceive` 内部同步等了一个慢 Binder 调用返回，主线程是 `Native` 状态在等，不是死锁。
- 反例二：消息队列前面积压了大量小任务，每个都很快，但排队总时长超过 `mConstants.TIMEOUT`（`BroadcastQueue.java` 行 2105）。
- 反例三：`isSilentAnr()`（`ProcessErrorStateRecord.java` 行 645-647）成立的后台 ANR，很多是因为进程被冻结/被降优先级抢不到 CPU。`appNotResponding` 行 391 会往 info 里写 `Frozen: ` 就是为这个场景准备的。
- **加分项**：traces 文件里 ANR 进程主线程如果显示 `Runnable` 或 `Native`，恰恰说明它没被锁住，要去看 CPU 负载段（`printCurrentLoad`，行 448）而不是死盯栈。
- **面试官追问**：「那怎么证明是 CPU 抢占？」→ 答：看 `dumpStackTraces` 之外 `mService.mAppProfiler.printCurrentCpuState`（行 447）输出的 CPU 占用榜，以及 `MemoryPressureUtil.currentPsiState()`（行 410）的 PSI 数据。

### Q3. traces 文件是怎么生成的？在哪？会 dump 哪些进程？

**常考厂商**：小米 / vivo / 荣耀
**考点**：定位线上 ANR 的基本功。

**答案**：
- 路径：`ANR_TRACE_DIR = "/data/anr"`（`AMS.java` 行 509），文件名 `anr_` + `yyyy-MM-dd-HH-mm-ss-SSS`（行 3569、3573、3577）。**本版本不是单一 `traces.txt`，每次 ANR 一个新文件**，旧文件由 `maybePruneOldTraces`（行 3523、3603 判断超过 1 天或数量超限）清理。
- dump 名单分三档（`ProcessErrorStateRecord.java` 行 326-355）：
  1. `firstPids`：ANR 进程自己（行 326）→ 父进程（行 334）→ `system_server`（行 336）→ 所有 persistent 进程（行 343-344）→ 疑似输入法进程（行 346-347）。**这一档全 dump**。
  2. `lastPids`：其余 LRU 进程（行 350），先跑 `ProcessCpuTracker` 采样 200ms（`AMS.java` 行 3496-3502），**只取 CPU 占用最高的至多 5 个**（行 3507）。
  3. `nativePids`：`Watchdog.NATIVE_STACKS_OF_INTEREST`（`Watchdog.java` 行 115-133，含 surfaceflinger、mediaserver、netd 等）。
- 总时间预算 20 秒（`AMS.java` 行 3664-3665）。
- **加分项**：`dumpStackTraces` 返回 `offsets`（行 3556-3562），只把「第一个 pid」那段区间给 `AppExitInfoTracker.scheduleLogAnrTrace`（`ProcessErrorStateRecord.java` 行 461-462），因为应用只能看自己的栈，看不到别人的。
- **面试官追问**：「后台 ANR 的 traces 为什么很短？」→ 答：`isSilentAnr` 为 true 时行 442-443 传的 `processCpuTracker` 和 `lastPids` 都是 null，即不采 CPU、不 dump 其他应用。

### Q4. 为什么有的 ANR / Crash 不弹框？

**常考厂商**：OPPO / vivo / 小米
**考点**：策略常量记忆是否精确。

**答案**：
- **ANR 不弹框**：`isSilentAnr()`（`ProcessErrorStateRecord.java` 行 645-647）成立 → 行 559-561 直接 `killLocked("bg anr", REASON_ANR)`，连 UI 消息都不发。此外 `AppErrors.handleShowAnrUi` 行 1120 若 `canShowErrorDialogs()` 为 false（如锁屏/关机中），走行 1144-1149 直接 `killAppAtUsersRequest`。
- **Crash 不弹框**（三条独立路径）：
  1. 崩太快：`now < crashTime + MIN_CRASH_INTERVAL`（`AppErrors.java` 行 887-888，`MIN_CRASH_INTERVAL` = 120 秒，`ActivityManagerConstants.java` 行 183）→ 行 931-933 返回 false。
  2. 崩溃超限：12 小时内超过 12 次（`ActivityManagerConstants.java` 行 185-186）→ 同上分支。
  3. 弹框节流：`shouldThottle`（`AppErrors.java` 行 1050-1051），120 秒内已弹过一次就不再弹。
- 另外还有 `SHOW_FIRST_CRASH_DIALOG` / `SHOW_FIRST_CRASH_DIALOG_DEV_OPTION` 开关（行 1037-1045）：默认关闭时，**第一次崩溃不弹框**，只有 `data.repeating` 为 true（重复崩溃，行 942-944）才弹。
- **加分项**：`AppErrorDialog.DISMISS_TIMEOUT = 1000 * 60 * 5`（`AppErrorDialog.java` 行 57），弹框 5 分钟无人理会自动消失。
- **面试官追问**：「用户点了『关闭应用』之后呢？」→ 答：`AppErrors.crashApplicationInner` 行 656 `result.get()` 拿到 `FORCE_QUIT`（行 685），走 `removeProcessLocked`；`TIMEOUT`/`CANCEL` 会被行 660-662 归一为 `FORCE_QUIT`。

### Q5. ANR 与 Watchdog 的本质区别？

**常考厂商**：华为 / 小米 / 车厂
**考点**：能否分清「监控别人」与「监控自己」。

**答案**：

| 维度 | 应用 ANR | Watchdog |
| --- | --- | --- |
| 监控对象 | 应用进程 | system_server 自身 |
| 判定者 | AMS / InputDispatcher | `Watchdog` 线程（`Watchdog.java` 行 424 名为 `watchdog`） |
| 判定依据 | 特定动作超时（service/broadcast/input/provider） | `monitor()` 拿不到锁 或 Handler 消息不返回 |
| 超时值 | 5s / 10s / 20s / 60s 等（见 Q1） | `DEFAULT_TIMEOUT = 60 * 1000`（`Watchdog.java` 行 99），检查周期 = 超时/2（行 762） |
| 后果 | 弹框或杀应用进程 | 杀 system_server → 整机软重启（行 895-897） |
| 分级 | 无 | 有：`WAITED_HALF` 只 dump 落 `pre_watchdog`（行 947），`OVERDUE` 才杀并落 `watchdog`（行 950） |

- AMS 是 Watchdog 的**被监控者**：`AMS.java` 行 2507 `addMonitor(this)`、行 2508 `addThread(mHandler)`；被检查的方法是 `AMS.monitor()` 行 16374-16376，仅 `synchronized (this) { }`。
- **加分项**：ANR 处理**故意不持 AMS 锁做重活**（`addErrorToDropBox` 行 9004-9005 注释明确写「must never acquire the AMS lock, otherwise the watchdog may be prevented from resetting the system」），否则会连锁触发 Watchdog。
- **面试官追问**：「Watchdog 半超时那次 dump 有什么用？」→ 答：`logWatchog(true, ...)`（行 928、942-948）落 `pre_watchdog` tag，保留卡死开始时的现场；等真到 OVERDUE 时现场往往已经变化。

### Q6. 为什么本版本 ANR 要走 AnrHelper 异步队列？

**常考厂商**：字节跳动 / 腾讯 / 美团
**考点**：架构演进理解，而不是背旧版流程。

**答案**：
- 旧写法是在 AMS 里同步调 `appNotResponding`。本版本改成 `AnrHelper`（`AnrHelper.java` 行 34-36 类注释：「An independent thread will be created on demand so the caller can report the ANR without worrying about taking long time」）。
- 耗时来源：`dumpStackTraces` 的 CPU 采样 sleep 200ms（`AMS.java` 行 3498）+ 逐个进程 dump（总预算 20 秒，行 3665）+ `updateCpuStatsNow` 两次（`ProcessErrorStateRecord.java` 行 270、446）。同步做会长时间占用调用线程，而调用方常常是 AMS handler 线程。
- 队列还带三重保护：同 pid 正在处理跳过（行 87-90）、同 pid 已排队跳过（行 91-96）、pid 已变化丢弃（行 135-140）。
- 过期降级：排队超过 `EXPIRED_REPORT_TIME_MS`（1 分钟，行 45）时 `onlyDumpSelf = true`（行 145），只 dump 自己，避免雪崩时越 dump 越慢。
- **加分项**：连续 ANR（间隔 < `CONSECUTIVE_ANR_TIME_MS` 2 分钟，行 50、167）会触发 `scheduleBinderHeavyHitterAutoSampler`（行 168），自动开 Binder 热点采样。
- **面试官追问**：「异步了会不会导致 traces 不准？」→ 答：会，所以才有 `reportLatency` 计算和 `onlyDumpSelf` 降级；日志里也会打印 `Completed ANR of xxx in Nms, latency Mms`（行 148-150），排查时先看这个 latency。

### Q7. 应用崩溃后，它里面的 START_STICKY Service 会重启吗？

**常考厂商**：小米 / OPPO / 荣耀
**考点**：崩溃与 Service 重启策略的耦合点。

**答案**：
- 正常情况会。`AppErrors.handleAppCrashLSPB` 行 885 `boolean tryAgain = app.mServices.incServiceCrashCountLocked(now)`，`tryAgain` 表示「允许再试一次」，行 928 传给 `removeProcessLocked(app, false, tryAgain, REASON_CRASH, "crash")` 的第三参 `allowRestart`。
- 命中「崩太快 / 超崩溃上限」时（行 889），注释行 925-927 说得很清楚：「Don't let services in this process be restarted and potentially annoy the user repeatedly」——进程被 `markBadProcess`（行 908）、`setBad(true)`（行 913），并被 `AppStandbyInternal.restrictApp`（行 918-923）加限制。
- 重启节奏常量在 `ActivityManagerConstants.java`：`SERVICE_RESTART_DURATION` 默认 1 秒（行 169 / 436）、`SERVICE_RESTART_DURATION_FACTOR` 默认 4（行 171 / 444，指数退避）、`SERVICE_MIN_RESTART_TIME_BETWEEN` 默认 10 秒（行 172 / 449）。
- **加分项**：`ProcessServiceRecord.java` 行 499 用 `now > sr.restartTime + MIN_CRASH_INTERVAL` 判断是否重置崩溃计数——即服务稳定运行 2 分钟以上，之前的崩溃次数不再累计。
- **面试官追问**：「用户在弹框点 RESTART 呢？」→ 答：`AppErrors.java` 行 669-684，先 `removeProcessLocked`，再 `startActivityFromRecents(taskId, ...)`，走的是 Activity 恢复，不是 Service 重启。

### Q8. DropBox 在异常处理中的作用？为什么要限流？

**常考厂商**：华为 / 小米 / 大疆
**考点**：日志基础设施理解。

**答案**：
- 作用：把 crash / anr / wtf / watchdog 的完整现场（进程头信息、Build 指纹、Subject、ErrorId、traces 文件内容）落到 `/data/system/dropbox`，供 `bugreport` 和厂商日志系统抓取。
- tag 组成：`processClass(process) + "_" + eventType`（`AMS.java` 行 9012），所以会看到 `data_app_crash`、`system_server_anr`、`system_app_wtf` 等。ANR 的 eventType 是 `"anr"`（`ProcessErrorStateRecord.java` 行 534），Native crash 是 `"native_crash"`（`NativeCrashListener.java` 行 88），Watchdog 是 `"watchdog"` / `"pre_watchdog"`（`Watchdog.java` 行 947、950）。
- 限流：`DropboxRateLimiter`，按 `eventType + processName` 分桶，10 分钟窗口内最多 6 条（`DropboxRateLimiter.java` 行 32、36），超出直接丢（`AMS.java` 行 9016-9018）。30 分钟无新事件清理桶（行 34、99）。
- 被丢弃的数量不会静默消失：行 9068 `sb.append(rateLimitResult.createHeader())` 把「自限流生效以来丢了多少条」写进下一条成功记录的头部。
- **加分项**：`addErrorToDropBox` 开头行 9004-9005 的注释是重点——「**绝不能持有 AMS 锁**，否则会挡住 Watchdog 复位系统」。真正的 I/O 在 worker 线程做（行 9071 注释）。
- **面试官追问**：「dropbox 没记录是不是就没崩溃？」→ 答：不是。行 9008 `ServiceManager.getService(DROPBOX_SERVICE) == null` 早退、行 9013 `!dbox.isTagEnabled(dropboxTag)` 早退、行 9018 限流早退，三种情况都不写但异常确实发生了，此时要看 `logcat` 里的 `am_crash` / `am_anr` event log。

### Q9. Native Crash 和 Java Crash 在系统侧的处理差异？

**常考厂商**：字节跳动 / 大疆 / 车厂
**考点**：跨语言异常链路。

**答案**：
- **上报通道不同**：Java Crash 由应用主动 Binder 调 `AMS.handleApplicationCrash`（`RuntimeInit.java` 行 177）；Native Crash 由 debuggerd 写 unix domain socket，system_server 侧 `NativeCrashListener` 线程 accept（`NativeCrashListener.java` 行 114-137），socket 路径 `"/data/system/ndebugsocket"`（行 51），读超时 10 秒（行 55 `SOCKET_TIMEOUT_MILLIS`）。
- **进入 AMS 的方法不同**：Native 直接进 `handleApplicationCrashInner`（行 88），**跳过 `handleApplicationCrash` 这层 Binder 入口**。类注释行 8582-8584 解释了原因：Native crash 需要与 AM 的清理生命周期解耦。
- **CrashInfo 是伪造的**（行 79-85）：`exceptionClassName = "Native crash"`、`exceptionMessage = Os.strsignal(signal)`、`throwFileName/ClassName/MethodName` 全是 `"unknown"`，`stackTrace` 塞的是 debuggerd 的文本报告。
- **退出原因分类不同**：`AppErrors.crashApplicationInner` 行 595-600 靠 `"Native crash".equals(crashInfo.exceptionClassName)` 判断，写入 `REASON_CRASH_NATIVE` 而非 `REASON_CRASH`。
- **共同点**：从 `handleApplicationCrashInner` 起完全相同——dropbox、崩溃计数、bad process、弹框全走一套。
- **加分项**：Native crash 的详细 tombstone 在 `/data/tombstones`，由 debuggerd 写，**不在 AMS 职责范围**。
- **面试官追问**：「NativeCrashListener 什么时候启动？」→ 答：`AMS.java` 行 1986 `final NativeCrashListener ncl = new NativeCrashListener(this);` 在系统 ready 阶段创建并 start。

### Q10. 如何用这些源码知识定位一个线上 ANR？

**常考厂商**：字节跳动 / 快手 / 美团 / 腾讯
**考点**：从源码到实战的转化能力。

**答案**（按顺序）：
1. **先看 annotation 定类型**。dropbox `anr` 记录或 logcat 的 `am_anr` 里带 `Reason:`（`ProcessErrorStateRecord.java` 行 381-383）。`executing service X` → Service 超时（`ActiveServices.java` 行 5769）；`Broadcast of Intent{...}` → 广播（`BroadcastQueue.java` 行 2171）；`Input dispatching timed out` → 输入（`AMS.java` 行 18000-18002）；`ContentProvider not responding` → provider（`ContentProviderHelper.java` 行 929）。类型决定了「多久没干完」，也就框定了要查的时间窗。
2. **看 `Frozen:` 字段**（行 391）。为 true 说明进程被冻结，多半是后台调度问题，不是业务代码慢。
3. **看 latency**。logcat `AnrHelper` 打印 `Completed ANR of xxx in Nms, latency Mms`（`AnrHelper.java` 行 148-150）。latency 大说明当时 ANR 排队严重，traces 可能已失真（超过 1 分钟会 `onlyDumpSelf`，行 145）。
4. **看 traces**：`/data/anr/anr_<时间戳>`（`AMS.java` 行 3577）。第一段就是 ANR 进程（`firstPids` 第 0 位，`ProcessErrorStateRecord.java` 行 326）。主线程 `BLOCKED` → 找持锁者；`Native`/`Runnable` → 转 3、5 步。
5. **看 CPU 段**：`printCurrentLoad` 与 `printCurrentCpuState`（行 447-448）以及 PSI（行 410）。总负载高 → 系统性问题；单个进程 100%+ → 找那个进程。
6. **看是不是被别人拖累**：`firstPids` 里有 `system_server`（行 336），如果 system_server 主线程也卡在某个锁上，那应用只是受害者。
7. **加分项**：`ErrorId`（行 388-389、`TraceErrorLogger`）可以把 dropbox 记录、Perfetto trace、`ANR_OCCURRED` atom 三方关联起来，是本版本新增的排查抓手。
- **面试官追问**：「traces 里没有你的进程怎么办？」→ 答：说明是后台 ANR（`isSilentAnr`）或 `onlyDumpSelf`，此时 dropbox 里内容极简；改用 `ApplicationExitInfo`（`REASON_ANR`）+ `AppExitInfoTracker.scheduleLogAnrTrace`（行 461-462）保存的那一小段自身 trace。

---

## 5. 新手阅读指引

### 阶段一：鸟瞰——先分清三条链路

#### 第 1 步：确认三个入口长什么样
- **读什么**：
  - `frameworks/base/core/java/com/android/internal/os/RuntimeInit.java` 行 160-194
  - `frameworks/base/services/core/java/com/android/server/am/NativeCrashListener.java` 行 64-94
  - `frameworks/base/services/core/java/com/android/server/am/AnrHelper.java` 行 71-101
- **为什么读**：这三段是三类异常的唯一起点，读完就不会再把 Crash 和 ANR 混为一谈。
- **答案要点**：
  1. Java Crash 由应用自己上报，且上报完自己 `killProcess` + `System.exit(10)`（行 191-192）。
  2. Native Crash 由 `NativeCrashListener` 从 socket 收到后新起 `NativeCrashReporter` 线程调 `handleApplicationCrashInner`（行 88），`exceptionClassName` 被写成 `"Native crash"`（行 80）。
  3. ANR 完全由 AMS 主动判定，`appNotResponding` 只做入队（行 97-100），不做任何耗时操作。
- **自测问题**：Crash 时是谁杀的进程？ANR 时进程还活着吗？

#### 第 2 步：找到四类 ANR 的定时器投递点
- **读什么**：`ActiveServices.java` 行 5848-5857、`BroadcastQueue.java` 行 2060-2076、`ActivityManagerService.java` 行 4885-4890、行 17991-18026
- **为什么读**：ANR 不是「检测出来的」，是「定时器到点」。看懂投递点才知道计时从哪一刻开始。
- **答案要点**：
  1. Service：`scheduleServiceTimeoutLocked` 在服务开始执行时投递 `SERVICE_TIMEOUT_MSG`，延时按前后台取 `SERVICE_TIMEOUT`(20s) 或 `SERVICE_BACKGROUND_TIMEOUT`(200s)。
  2. 广播：每派发一个 receiver 前设置 `BROADCAST_TIMEOUT_MSG`，超时基准是 `r.receiverTime + mConstants.TIMEOUT`（行 2105）。
  3. Provider：在 `attachApplicationLocked` 里投递 `CONTENT_PROVIDER_PUBLISH_TIMEOUT_MSG`（AMS 行 4886-4889）。
  4. 输入：Java 侧没有定时器，是 Native `InputDispatcher` 回调上来的。
- **自测问题**：为什么广播超时消息不是每个 receiver 结束后 remove 再重设？（提示：看行 2107-2110 的注释，是「先设一个再往后顺延」）

### 阶段二：主链路——把 ANR 从入队走到弹框

#### 第 3 步：AnrHelper 的三重去重与降级
- **读什么**：`AnrHelper.java` 行 40-50（常量）、行 77-101（入队）、行 113-163（消费线程）
- **为什么读**：这是本版本相对老版本最大的结构变化，面试高频。
- **答案要点**：
  1. 去重三处：`mProcessingPid == incomingPid`（行 87）、队列里已有同 pid（行 91-96）、消费时 pid 已变（行 135-140）。
  2. `EXPIRED_REPORT_TIME_MS = 1 分钟`（行 45）→ 超时排队则 `onlyDumpSelf`（行 145）。
  3. 消费线程按需创建、跑完自动退出（行 104-106、153）。
- **自测问题**：为什么要单起线程而不是丢给 AMS 的 handler？

#### 第 4 步：ProcessErrorStateRecord.appNotResponding 的完整顺序
- **读什么**：`ProcessErrorStateRecord.java` 行 254-356、行 409-463、行 532-582、行 645-647
- **为什么读**：这是 ANR 的「主函数」，dump 名单、CPU 统计、dropbox、弹框全在这一个方法里。
- **答案要点**：
  1. 五个提前返回条件（行 282-296）：关机中、已 ANR、正在崩溃、已被 AM 杀、已死。
  2. `firstPids` 顺序固定：自己 → 父进程 → system_server → persistent → 疑似 IME（行 326-348）；其余进 `lastPids` 靠 CPU 排序择优。
  3. `isSilentAnr()`（行 645-647）是分水岭：为 true 时不采 CPU、不 dump 他人（行 442-443），dropbox 后直接 `killLocked("bg anr")`（行 559-561）。
  4. 前台 ANR 才发 `SHOW_NOT_RESPONDING_UI_MSG`（行 576-579），且可被 `AnrController` 延迟（行 397-406）。
- **自测问题**：`isSilentAnr` 为 true 时，用户会看到什么？（答案：什么都看不到，应用直接消失）

#### 第 5 步：Crash 的策略常量
- **读什么**：`AppErrors.java` 行 860-946、行 1030-1085；`ActivityManagerConstants.java` 行 183-186、行 493-510
- **为什么读**：「为什么这次崩溃没弹框」的全部答案都在这里。
- **答案要点**：
  1. `MIN_CRASH_INTERVAL` = 120 秒，同时用于「崩太快判定」（行 887）、「repeating 标记」（行 943）、「弹框节流」（行 1051）三处，**一个常量三种用途**。
  2. `PROCESS_CRASH_COUNT_LIMIT` = 12，窗口 `PROCESS_CRASH_COUNT_RESET_INTERVAL` = 12 小时。
  3. 命中后：`markBadProcess` + `setBad(true)` + `restrictApp` + `removeProcessLocked`（行 908-929）。
  4. persistent 进程豁免（行 898 的 `if (!persistent)`），因为系统关键进程必须一直跑。
- **自测问题**：连续崩溃 13 次和 2 分钟内崩 2 次，走的是同一个分支吗？（答案：是，行 889 的 `||`）

### 阶段三：细节——Watchdog 与 DropBox

#### 第 6 步：Watchdog 的四态与自杀
- **读什么**：`Watchdog.java` 行 88-133、行 315-327、行 755-770、行 790-897、行 928-966；`ActivityManagerService.java` 行 2507-2508、行 16374-16376
- **为什么读**：面试常把它和 ANR 混问，且它是「手机莫名重启到开机动画」的根因。
- **答案要点**：
  1. `DEFAULT_TIMEOUT = 60 * 1000`（行 99），检查周期 = 超时 / 2（行 762）。
  2. 四态 `COMPLETED / WAITING / WAITED_HALF / OVERDUE`（行 102-105，判定在行 315-327）。
  3. `WAITED_HALF` 只 dump 落 `pre_watchdog`（行 859-863、947）；`OVERDUE` 才杀（行 894-897）。
  4. AMS 的 `monitor()` 就是一行空同步块（行 16374-16376）——**能拿到锁 = 活着**。
  5. 调试器连接时不杀（行 885-891）。
- **自测问题**：Watchdog 杀的是哪个进程？杀完手机会怎样？（答案：system_server；软重启，不是彻底关机）

#### 第 7 步：DropBox 落盘与限流
- **读什么**：`ActivityManagerService.java` 行 8997-9070；`DropboxRateLimiter.java` 行 28-100
- **为什么读**：线上问题分析的数据来源就是它。
- **答案要点**：
  1. tag = `processClass(process) + "_" + eventType`（行 9012）。
  2. 三处早退：服务未就绪（行 9008）、tag 未启用（行 9013）、限流（行 9018）。
  3. 限流参数：10 分钟 / 6 条（`DropboxRateLimiter.java` 行 32、36）。
  4. **绝不能持 AMS 锁**（行 9004-9005 注释），否则挡住 Watchdog。
- **自测问题**：为什么 `addErrorToDropBox` 特意在注释里强调不能拿 AMS 锁？

### 阶段四：动手验证

以下命令在真机（已 `adb root` 或有权限的工程机）上验证，均对应本版本源码里确实存在的实现：

```bash
# 1) 查看最近一次 ANR 的摘要（对应 ActivityTaskManagerService.DUMP_LASTANR_CMD，行 331）
adb shell dumpsys activity lastanr

# 2) 查看最近一次 ANR 的 traces 内容（DUMP_LASTANR_TRACES_CMD，行 332）
adb shell dumpsys activity lastanr-traces

# 3) 查看 AppErrors 记录的崩溃时间表与 bad process（对应 AppErrors.dumpLPr，行 243）
adb shell dumpsys activity processes | grep -A 20 "Process crash"

# 4) 查看当前生效的 AMS 常量（含 min_crash_interval / process_crash_count_limit，
#    对应 ActivityManagerConstants.dump 行 1730-1735）
adb shell dumpsys activity settings

# 5) 列出 ANR traces 文件，验证命名规则 anr_yyyy-MM-dd-HH-mm-ss-SSS
adb shell ls -l /data/anr

# 6) 抓 event log，观察 am_crash / am_anr / am_proc_bad / watchdog
adb logcat -b events | grep -E "am_anr|am_crash|am_proc_bad|am_process_crashed_too_much|watchdog"

# 7) 抓 AnrHelper 的异步处理耗时日志（对应 AnrHelper.java 行 148-150）
adb logcat -s ActivityManager:* AnrHelper:*

# 8) 完整包（dropbox + traces + logcat 一次性打包）
adb bugreport ./bugreport.zip

# 9) 主动制造一次崩溃验证链路（会杀掉目标进程）
adb shell am crash <包名>
```

> 提示：第 9 条 `am crash` 对应 `AppErrors.crashApplication(int uid, int initialPid, ...)` 那一族重载（`AppErrors.java` 行 523、534 有对应的保护包名校验日志），系统关键包会被拒绝。

---

## 6. 边界说明

### 6.1 深入分析（与本功能强耦合）

- **debuggerd → NativeCrashListener（Native 跨进程）**：本文只描述接口作用。socket 路径 `"/data/system/ndebugsocket"`（`NativeCrashListener.java` 行 51）由 system_server 创建并 `chmod 0777`（行 123-126），debuggerd 在捕获致命信号后连上来投递崩溃报告；`consumeNativeCrashData`（行 196）解析后构造 `CrashInfo` 并 `handleApplicationCrashInner`（行 88）。**debuggerd 内部如何抓寄存器、解 ELF 符号、写 tombstone，属于 `system/core/debuggerd`，本文不做推测。**
- **InputDispatcher → AMS（Native 跨进程）**：ANR 判定完全在 Native 完成。`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` 行 86-88 定义默认超时，行 741-743 允许每个窗口自定义，超时后通过 `mPolicy->notifyNoFocusedWindowAnr`（行 5891）/ `notifyWindowUnresponsive`（行 5954）回调到 Java 层，最终抵达 `AMS.inputDispatchingTimedOut`（行 17991）。**AnrTracker 的具体计时数据结构（`AnrTracker.cpp`）不在本文展开。**
- **dumpStackTraces → ART / tombstoned（Native）**：`Debug.dumpJavaBacktraceToFileTimeout`（`AMS.java` 行 3625）与 `Debug.dumpNativeBacktraceToFileTimeout`（行 3643）是 JNI 接口，实际由 tombstoned 拦截 FD 并由目标进程的 ART SignalCatcher 线程写出。**Java 侧只需知道：失败时会退化为 native backtrace（行 3641-3646），再失败就发 `SIGQUIT`（`ProcessErrorStateRecord.java` 行 458）。**

### 6.2 简要说明（弱相关）

- **`PackageWatchdog`**：崩溃与 ANR 都会通知它（`AppErrors.java` 行 591-592、行 1153-1154），用于「同一包反复出问题就回滚 mainline 模块」，属于独立的 rollback 体系，不在本文范围。
- **`AppExitInfoTracker`**：负责把退出原因持久化供 `ActivityManager.getHistoricalProcessExitReasons` 查询，ANR 场景只在行 461-462 被调用一次保存 trace 片段。
- **`CriticalEventLog`**：在 ANR 与 Watchdog 前抓取「关键事件环形日志」并写入 traces 文件头（`ProcessErrorStateRecord.java` 行 360-364、`Watchdog.java` 行 933-934），是辅助定位工具。
- **`TraceErrorLogger`**：生成 `ErrorId` 并注入 Perfetto trace（`ProcessErrorStateRecord.java` 行 309-316），用于把多源日志关联。
- **MTK 平台定制**：`mAnrManager`（ANR Debug Mechanism，可延迟/接管 ANR，见 `AMS.java` 行 1716-1718、`ProcessErrorStateRecord.java` 行 368-371）、`mAmsExt.onNotifyAppCrash`（`AMS.java` 行 8684）、`CtaManager` 权限弹框（`AppErrors.java` 行 1036-1072）、Watchdog 的 SurfaceFlinger 卡死检测 `mSfHang` / `TIME_SF_WAIT = 20000`（`Watchdog.java` 行 106、811-816）。**这些在 AOSP 原版中不存在，跨版本讨论时需注明。**

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: 异常处理 ANR与Crash"]
    RUNT["RuntimeInit 应用自杀前上报"]
    DBG["debuggerd 与 NativeCrashListener"]
    ATMS["ActivityTaskManagerService 输入事件"]
    AS["ActiveServices 服务超时"]
    BQ["BroadcastQueue 广播超时"]
    CP["ContentProvider publish 超时"]
    ANR["AnrHelper 异步入队与收集"]
    WD["Watchdog 系统心跳"]
    DB["DropBox 落盘"]
    SELF -->|Java Crash 上报| RUNT
    SELF -->|Native Crash 通知| DBG
    SELF -->|Input 超时来源| ATMS
    SELF -->|Service 超时来源| AS
    SELF -->|Broadcast 超时来源| BQ
    SELF -->|Provider 超时来源| CP
    SELF -->|异步收集 traces| ANR
    SELF -->|system_server 卡死检测| WD
    SELF -->|错误记录限流| DB
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| RuntimeInit | Java Crash 的 `uncaughtException` 上报 | frameworks/base/core/java/com/android/internal/os/RuntimeInit.java | 应用自杀前最后一次 Binder 调用 |
| debuggerd / NativeCrashListener | Native Crash 信号通知 | .../am/NativeCrashListener.java | SIGSEGV 等信号的捕获与转发 |
| ActivityTaskManagerService | Input 事件 ANR 判定（5s×倍率） | .../wm/ActivityTaskManagerService.java | Input 超时来源 |
| ActiveServices | Service 启动/绑定超时（20s/200s） | .../am/ActiveServices.java | Service ANR 来源 |
| BroadcastQueue | 广播分发超时（fg 10s / bg 60s） | .../am/BroadcastQueue.java | 广播 ANR 来源 |
| ContentProviderHelper | publish 超时（10s×倍率） | .../am/ContentProviderHelper.java | Provider ANR 来源 |
| AnrHelper | 异步入队 + traces 收集 | .../am/AnrHelper.java | ANR 诊断执行体 |
| Watchdog | system_server 心跳与自杀重启 | frameworks/base/services/core/java/com/android/server/Watchdog.java | 系统服务死锁检测 |
| DropBoxManager | 错误日志落盘与限流 | frameworks/base/core/java/android/os/DropBoxManager.java | 崩溃/ANR 记录持久化 |

### 7.3 逐模块业务说明

**RuntimeInit + debuggerd（触发源上报方）**：Java Crash 由 `RuntimeInit.KillApplicationHandler.uncaughtException`（`RuntimeInit.java:161`）在应用自杀前同步上报 `handleApplicationCrash`，`finally` 里才 `killProcess`（行 177-192）；Native Crash 由 debuggerd 捕获信号后经 unix socket 通知 `NativeCrashListener`（行 45、114-137），再复用 Java Crash 的后半段（行 88）。**业务边界：上报方只负责「报」，处置策略全在 AMS。**

**ActiveServices / BroadcastQueue / ActivityTaskManagerService / ContentProviderHelper（四类超时来源）**：ANR 不是单一检测点——Service 超时（20s/200s，`ActiveServices.java:209/212`）、广播超时（fg 10s / bg 60s）、Input 超时（5s×倍率）、Provider publish 超时（10s×倍率）分别由各自模块的定时器触发，统一汇聚到 `AnrHelper.appNotResponding`（`AnrHelper.java:71`）。**业务边界：各模块管「自己的超时判定」，ANR 的收集与处置归本模块统一负责。**

**AnrHelper（异步执行体）**：`appNotResponding` 只入队（行 97-98），真正的 traces/CPU 收集由 `AnrConsumerThread` 执行（行 104-163）——因为 dump 一次要好几秒（20 秒预算，`ActivityManagerService.java:3665`），不能阻塞 AMS 主线程。**这是「异步化保 system_server 流畅」的典型范例。**

**Watchdog（独立心跳）**：与 ANR 完全不同的链路——Watchdog 定期 `monitor()` 尝试拿各服务锁，超时（默认 60s）判定 system_server 卡死，`WATCHDOG KILLING SYSTEM PROCESS` 自杀触发软重启（`Watchdog.java:895-897`）。**业务边界：ANR 管「应用没反应」，Watchdog 管「系统服务死锁」。**

**DropBoxManager（落盘与限流）**：所有错误经 `addErrorToDropBox`（`ActivityManagerService.java:9016-9018`）落盘，`DropboxRateLimiter.shouldRateLimit` 限流防写爆。

**与其它专题的衔接**：四类超时来源分别见 `ams/03_service_lifecycle`、`ams/04_broadcast`、`ams/02_activity_lifecycle`、`ams/05_contentprovider`；退出原因持久化见 `ams/12_exitinfo`；杀进程路径见 `ams/06_process`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「ANR 一定是主线程卡死」——不一定**：ANR 判定是「超时没回话」，主线程可能没卡（比如 CPU 被抢、系统负载高）。看 traces 才能定性（Q2）。
2. **「Service 超时是 20 秒」——不完整**：准确是 `20 * 1000 * Build.HW_TIMEOUT_MULTIPLIER`（默认 1），模拟器等慢设备可放大（`Build.java:1226-1227`）。
3. **「杀崩溃进程是 AMS 干的」——Crash 场景是应用自己杀**：`RuntimeInit` 的 `finally` 里 `Process.killProcess`（行 177-192），AMS 只记录与决策。
4. **「前台服务 5 秒没 startForeground 就 ANR」——本版本 30 秒**：见 `ams/03_service_lifecycle` 第 8.1 节，别混记。

### 8.2 调试命令（本基线真实可用）

```bash
# 最近崩溃/ANR 事件
adb shell dumpsys dropbox --print
# 只看 ANR 的 traces（文件在设备上）
adb shell ls /data/anr/
adb pull /data/anr/traces.txt
# 主动触发一次 ANR（跑主线程死循环）
adb shell "while true; do :; done"   # 配合单独进程
# 查看 Watchdog 是否曾自杀
adb logcat -d | grep -E "WATCHDOG KILLING|Watchdog"
# 查看应用是否被系统以 ANR/Crash 名义杀过
adb shell dumpsys activity processes | grep -iE "anr|crash|died"
```

### 8.3 版本差异（本基线现状）

- **ANR 从同步改异步**：现代版本 `AnrHelper` 彻底异步化（入队 + `AnrConsumerThread`），旧版是在 AMS 主锁里同步 dump。
- **BroadcastQueueModernImpl**：新版广播可能走 `BroadcastQueueModernImpl`（部分厂商/版本），超时判定与旧 `BroadcastQueue` 并存，排查时注意区分。
- **本基线含 MTK 定制**：`mAnrManager`（可延迟/接管 ANR）、`mAmsExt.onNotifyAppCrash`、Watchdog 的 `mSfHang` 检测——AOSP 原版没有，跨版本讨论必须注明。

### 8.4 面试陷阱速查

- 问「四类 ANR 超时值」→ Service 20s/200s、Broadcast 10s/60s、Input 5s、CP publish 10s，全部 × `HW_TIMEOUT_MULTIPLIER`（默认 1）。
- 问「为什么 ANR dump 要异步」→ 一次 dump 要好几秒（20s 预算），同步会拖垮 system_server。
- 问「Watchdog 和 ANR 的区别」→ ANR 管应用没反应，Watchdog 管系统服务死锁后自杀软重启。
- 问「DropBox 为什么限流」→ 防止疯狂崩溃的应用写爆 `/data/system/dropbox`。

### 8.5 与其它专题衔接

- 四类超时来源：`ams/03_service_lifecycle`、`ams/04_broadcast`、`ams/02_activity_lifecycle`、`ams/05_contentprovider`。
- 退出原因持久化与查询：`ams/12_exitinfo`。
- 进程被杀/自杀的回收路径：`ams/06_process`。
- 低内存杀进程与 ANR 是两条不同路径：`ams/07_memory_oom`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 本节把「看得懂三类异常」推进到「讲得出、判得准」：先用 ZPD 判断自己缺哪块脚手架，再用费曼三轮把 Java Crash / Native Crash / ANR / Watchdog 四条链路讲成自己的话；每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
| --- | --- | --- | --- |
| 已会区（独立完成） | 知道 ANR 会弹「应用无响应」、Crash 会闪退；知道主线程卡住会 ANR | 不看本文能说出「Crash 与 ANR 的检测方有什么不同」 | 答不出先回 1.4 的三行对照表 |
| 最近发展区（借力可学会） | 三个入口类、`handleApplicationCrashInner` 汇流、`AnrHelper` 异步入队与三重去重、`ProcessErrorStateRecord.appNotResponding` 的 dump 名单、四类超时常量与倍率、`/data/anr/anr_*` 命名、`isSilentAnr()` 静默杀分水岭 | 合上文档能画出「Crash 上报 → AMS 记录/弹框」与「超时 → 入队 → dump → 弹框/静默杀」两条线 | 先读 2.1-2.7 → 合上口述 → 只在卡壳处回看对应小节 |
| 超出当前区（暂不要求） | debuggerd/tombstone 内部实现、Watchdog 自杀后的重启恢复、MTK `mAmsExt` 与 `mAnrManager` 细节 | 知道它们分属「Native 调试器 / 系统兜底 / 厂商定制」边界即可 | 读第 6 章边界说明与 8.3；厂商扩展另查厂商源码 |

**先行组织者（读前 30 秒）**：把三类异常想成「三个报警器」——Crash 是应用自己按的报警器（按完自己先退出），ANR 是系统给应用掐的秒表（到点没回话就记一笔），Watchdog 是 system_server 给自己绑的心跳带（自己不动就自杀重启）。先分清谁在报警、谁在计时，再看后半段处置。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `RuntimeInit.java` 行 177-178 的 `handleApplicationCrash` 与行 191-192 的 `Process.killProcess` + `System.exit(10)`：Crash 由应用自己上报、自己杀自己。
2. `AnrHelper.java` 行 97-98 只做入队、行 100 调 `startAnrConsumerIfNeeded`：ANR 处理必须异步，消费线程在行 113-163。
3. `ProcessErrorStateRecord.java` 行 326 的 `firstPids.add(pid)` 与行 645-647 的 `isSilentAnr()`：dump 名单与静默杀的分水岭。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借 3 个锚点起步）**：不使用 Binder 事务、DropBox 细节这类词，把「应用出事后系统怎么发现、怎么记、怎么决定弹不弹框」讲明白。

**我的 30 秒人话版**：
> 应用会出三种事：自己崩了、被系统判成「不吭声」、系统自己卡死。前两种都先写一份现场记录（DropBox 和 traces 文件），再决定是弹框问用户、还是直接杀掉；第三种由 system_server 自己的心跳带发现，超时就直接重启。关键是：崩溃是应用自己上报后自杀，ANR 是系统掐表到点后由后台线程去收现场。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
| --- | --- | --- |
| 崩溃时到底是谁杀进程 | `RuntimeInit.java` 行 191-192 在 `finally` 里无条件 `Process.killProcess` + `System.exit(10)`；AMS 只在行 8692 调 `crashApplication` 做记录与弹框决策 | 杀进程的是应用自己；AMS 的 Binder 调用会卡在弹框等待上，所以进程「过一会儿」才消失 |
| ANR 为什么拖不垮 system_server | `AnrHelper.java` 行 34-36 注释说明 dump 一次栈可能好几秒、预算 20 秒；行 97-98 只入队 | 入队立即返回，真正的 dump 交给 `AnrConsumerThread`（行 104-106） |
| 四个超时到底是哪四个 | `ActiveServices.java` 行 209/212、`ActivityManagerService.java` 行 527-529、`IInputConstants.aidl` 行 26、`ContentResolver.java` 行 786-787 | Service 20s/200s、有序广播 10s/60s、输入 5s、Provider publish 10s，且都要乘 `Build.HW_TIMEOUT_MULTIPLIER`（`Build.java` 行 1226-1227） |
| traces 文件叫什么 | `ActivityManagerService.java` 行 509 的 `ANR_TRACE_DIR`、行 3569 的 `ANR_FILE_PREFIX`、行 3573 的时间格式、行 3577 拼出文件名 | 本版本每次 ANR 生成一个新文件 `/data/anr/anr_yyyy-MM-dd-HH-mm-ss-SSS`，不是单一 `traces.txt` |

**本轮过关标准**：合上文档，能用「报警器 + 秒表 + 心跳带」说出三类异常各自的检测方与处置终点，并写出四类超时的常量文件。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 4 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 Java Crash 的杀进程不放在 AMS 里做？
   - **答**：若 AMS 同步杀，杀的过程中进程可能再跑；且应用自己才知道已不可救药。`RuntimeInit` 同步调完 `handleApplicationCrash` 后，在 `finally` 里无条件自杀。
   - **源码证据**：`RuntimeInit.java` 行 177-178 与行 191-192；1.5 设计要点 1。
2. **追问**：Native Crash 没有走 Java 异常，怎么复用后半段？
   - **答**：`NativeCrashListener` 收到 debuggerd 的信号通知后，直接调 `mAm.handleApplicationCrashInner("native_crash", ...)`，并把 `exceptionClassName` 伪造成 `"Native crash"`，于是 dropbox、计数、弹框全部复用。
   - **源码证据**：`NativeCrashListener.java` 行 88 的调用、行 80 的伪造类名；`ActivityManagerService.java` 行 8613 写 `am_crash` 事件。
3. **追问**：ANR 的 traces 会 dump 哪些进程？后台 ANR 为什么很短？
   - **答**：`firstPids` 固定顺序为 ANR 进程自己、父进程、system_server、persistent 进程、疑似输入法；其余进 `lastPids`，经 `ProcessCpuTracker` 采样 200ms 后只取 CPU 最高的至多 5 个。后台 ANR 时 `isSilentAnr()` 为真，行 442-443 把 `processCpuTracker` 与 `lastPids` 都传 null。
   - **源码证据**：`ProcessErrorStateRecord.java` 行 326-347、行 442-443、行 645-647；`ActivityManagerService.java` 行 3498、行 3507、行 3664-3665。
4. **追问**：为什么反复崩溃的进程不再弹框？
   - **答**：`AppErrors.handleAppCrashLSPB` 用两个条件判「没救了」：120 秒内再次崩溃（`quickCrash`），或 12 小时窗口内崩溃次数超过 12 次；命中后标记 bad process 并移除进程，返回 false 让调用方不弹框。另有 120 秒弹框节流 `shouldThottle`。
   - **源码证据**：`AppErrors.java` 行 887-889、行 898-933 的 `markBadProcess` / `removeProcessLocked`、行 1050-1051 的 `shouldThottle`；`ActivityManagerConstants.java` 行 183/185/186。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「ANR 一定是主线程卡死」→ 不一定。Q2 给了三个反例：慢 Binder 调用让主线程停在 Native、消息队列积压超时、后台进程被冻结或抢不到 CPU；后者 `appNotResponding` 行 391 会写 `Frozen:` 信息。
- **反例 2**：「所有广播都会产生广播 ANR」→ 只有有序广播等 `finishReceiver`，并行广播不产生广播 ANR（2.7 表）。
- **反例 3**：「Provider 超时也弹 ANR 框」→ Provider 发布超时直接杀进程，调用方等不到才 ANR（口诀「Provider 先杀后 ANR」）。
- **反例 4**：「ANR 一定弹框」→ `isSilentAnr()` 成立时行 559-561 直接 `killLocked("bg anr", ...)`；`AppErrors.handleShowAnrUi` 行 1120 在 `canShowErrorDialogs()` 为 false 时也会直接杀掉。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 Crash 与 ANR 的检测方是谁 → 回看 1.4。
2. 只会说「ANR 是异步的」，但说不出 `AnrHelper.java` 行 97-98 与 `EXPIRED_REPORT_TIME_MS`（行 45）→ 回看 2.4 与第 5 章第 3 步。
3. 四类超时混记、不知道广播常量其实在 `ActivityManagerService.java` 行 527-529 而非 `BroadcastConstants` → 回看 2.7 与 Q1。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把「检测方 → 收口 → 处置」框架迁移到其他异常场景。

**三句话压缩版**：
1. **是什么**：异常处理分四条独立链路——Java Crash 由应用上报、Native Crash 由 debuggerd 通知后汇流、ANR 由 AMS 定时器判定、Watchdog 监控 system_server 自身。
2. **怎么走**：Crash 经 `RuntimeInit.java` 行 177-178 进 `handleApplicationCrashInner` 行 8585 → `addErrorToDropBox` 行 8688-8690 → `AppErrors.crashApplication` 行 8692；ANR 经 `AnrHelper.appNotResponding` 行 77 入队 → 消费线程 → `ProcessErrorStateRecord` dump → dropbox 行 534-536 → 静默杀或发 `SHOW_NOT_RESPONDING_UI_MSG`（行 576）。
3. **为什么/边界**：ANR 异步是因为 dump 有 20 秒预算（行 3664-3665），同步会拖垮 system_server；所有超时乘 `HW_TIMEOUT_MULTIPLIER`；DropBox 有限流（行 9016-9018）；Watchdog 超时走 `WATCHDOG KILLING SYSTEM PROCESS`（`Watchdog.java` 行 895-897）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左列画三个方框：`RuntimeInit` 行 161（Java）、`NativeCrashListener` 行 88（Native）、`AnrHelper` 行 77（ANR）→ 中间一个方框 `handleApplicationCrashInner` 行 8585 / `ProcessErrorStateRecord` → 右列三个出口：DropBox、崩溃计数降级、弹框/杀进程 → 下方单画一条 `Watchdog` 到「自杀重启」的独立箭头。

**迁移题（换场景仍用同一框架）**：
- 问题：低内存杀进程（lmkd）是否也走本专题的 ANR/Crash 处置链？
- 参考思路：不同——lmkd/AMS 杀进程走 `removeProcessLocked` 一类回收路径，退出原因由 `ams/12_exitinfo` 的 `REASON_LOW_MEMORY` 记录，不经过 `handleApplicationCrashInner` 也不经过 `AnrHelper`。本文只在 8.5 指出「低内存杀进程与 ANR 是两条不同路径」，具体退出原因链路需看 `ams/12_exitinfo`，行号不在本专题范围。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出三类异常的首个入口类与行号，并说出每个入口之后第一个做的动作。
2. 解释「为什么 ANR 处理必须异步」，并说出 `AnrHelper` 三重去重分别在哪（行 87、行 91-96、行 135-140）。
3. 给定「后台应用被报 ANR 且没有弹框」，用 `isSilentAnr()`、`AppErrors.handleShowAnrUi` 行 1120 与弹框定时 `SHOW_NOT_RESPONDING_UI_MSG` 行 576 给出判断顺序。

**回到原文补课路径**：
- 三类入口与汇流：回看 2.1-2.3。
- ANR 异步与 dump：回看 2.4-2.6。
- 四类超时：回看 2.7 与 Q1。
- 策略/弹框/限流：回看 Q4、Q5 与 8.4；系统侧兜底看 2.8 的 Watchdog。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
