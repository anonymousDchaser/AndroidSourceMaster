# Demo 10：生命周期监控上报（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13_customization/ActivityManagerService深度定制实战.md` 案例 10
> 机制基础：`ams/12` AppExitInfo、`ams/01` 启动链路
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号全部来自本基线真实 grep/sed）
> 核心文件：`frameworks/base/services/core/java/com/android/server/wm/ActivityMetricsLogger.java`、`.../wm/ActivityTaskSupervisor.java`、`.../wm/ActivityStarter.java`、`.../wm/ActivityTaskManagerService.java`、`.../am/ActivityManagerService.java`、`.../am/ProcessList.java`、`.../am/AppExitInfoTracker.java`、`frameworks/base/core/java/android/app/ApplicationExitInfo.java`、`frameworks/base/core/java/android/app/IProcessObserver.aidl`、`.../wm/EventLogTags.logtags`
> 一句话摘要：系统侧「无侵入」的秘密不是监听 App，而是**站在 ATMS/AMS 内部已有的打点上再打一次点**——`ActivityMetricsLogger` 给出启动分段与首帧，`ProcessList.noteAppKill` 与 `handleAppDiedLocked` 给出死亡与原因，`AppExitInfoTracker` 提供可回查的历史；App 侧的 `ActivityLifecycleCallbacks` 永远看不到别的进程，也看不到自己被谁杀。

---

## 一、场景与需求

### 1.1 手机视角：厂商到底想知道什么

一款车机/手机上市后，产品与测试最常问的四个问题是：

- 「用户实际打开了哪些应用、冷启动多久？」——需要 **启动耗时分布**，而不是平均帧率。
- 「应用是自己退的、被系统杀的、还是崩溃的？」——需要 **死亡原因**，区分 `REASON_EXIT_SELF / LOW_MEMORY / CRASH / ANR`。
- 「前台停留多久、切后台多久被回收？」——需要 **前后台序列 + 时间戳**。
- 「某个版本上线后启动变慢了吗？」——需要 **可对比的分位数**（P50/P90/P99），不是单次日志。

这四件事的共同点是：**必须跨应用、必须包含系统行为（被杀）、必须能落盘回传**。任何一个纯 App 侧 SDK 都做不到第三点。

### 1.2 车机 / DVR 视角：多应用、多屏、长驻留

| 场景 | 观测诉求 | 为什么 App 侧做不到 |
|---|---|---|
| 倒车影像被切走 | 谁在什么时候把影像 Activity 切到后台 | 影像应用自己的回调看不到「谁抢了前台」 |
| 导航被低内存杀掉 | 是 lmkd 杀的还是 AMS 杀的 | 进程已死，回调没机会执行 |
| DVR 后台录制被停 | 是用户操作还是系统回收 | 需要系统侧的 kill reason |
| 开机自启统计 | 开机阶段各应用首帧时间 | 需要 ATMS 的启动分段 |

车机的特殊性在于：**关键应用被杀是事故，不是体验问题**。事故复盘必须能回答「谁杀的、什么时候、当时前台是谁」，这只能由系统侧记录。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 只有崩溃率，没有存活率 | 应用「消失」但无 crash 记录 | 只采集了 `REASON_CRASH`，漏了 `LOW_MEMORY/SIGNALED` |
| 启动耗时口径不一 | 应用自报 300ms，用户体感 1s | App 侧只统计 `onCreate`，没算 bind/首帧 |
| 无法还原前后台序列 | 只知道「用过」，不知道「用了多久」 | 缺少 visibility 事件 |
| 线上日志缺失 | 出问题时用户已重启 | 只写内存，没有落盘 |
| 隐私合规风险 | 采集了页面内容 | 采集粒度没有收敛到「包名 + 时间」 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| A1 | 启动事件完整率 | 有 `LAUNCH_BEGIN` 必有 `LAUNCH_END` 的比例 | ≥ 98% |
| A2 | 首帧耗时 P90 | `windowsDrawnDelayMs`，冷启动 | 建立基线并可视 |
| A3 | 死亡归因覆盖率 | `PROC_DIED` 中能关联到 reason 的比例 | ≥ 95% |
| A4 | 记录开销 | 单次 `onEvent` 墙钟 | ≤ 20µs |
| A5 | 落盘延迟 | 事件产生到写入文件 | ≤ 2s |
| A6 | 磁盘占用 | 日志目录 | ≤ 64MB 且自动轮转 |
| A7 | 隐私 | 记录字段是否只含包名/类名/时间/原因 | 100% 合规 |

A4 是硬约束：打点位于 ATMS/AMS 大锁内，**超过 100µs 就会出现在 `Slow operation` 里**。

### 1.5 一句话结论

**不要新建一套「App 生命周期监听」，而是在 `ActivityMetricsLogger` 与 `ProcessList` 的既有打点上加一个「只入队」的记录器，落盘与上报全部放到锁外的独立线程。**

---

## 二、AOSP 原生实现全景

### 2.1 六个可观测点（本基线实测）

| 层 | 入口 | 能看到什么 | 权限/代价 | 本基线位置 |
|---|---|---|---|---|
| 应用内 | `Application.ActivityLifecycleCallbacks` | 仅本进程的 Activity 回调 | 无 | App 侧，无系统行号 |
| 应用内 | Jetpack `ProcessLifecycleOwner` | 仅本进程前后台 | 无 | App 侧，基于 `ReportFragment` |
| ATMS 对外 | `registerTaskStackListener` | 任务栈变化、任务移到前台 | 需系统签名，`enforceTaskPermission` | `ActivityTaskManagerService.java` 行 2996-3005 |
| AMS 对外 | `registerProcessObserver` | 前台活动变化、进程死亡 | 需 `REGISTER_PROCESS_OBSERVER` | `ActivityManagerService.java` 行 7433-7441 |
| ATMS 内部 | `ActivityMetricsLogger` | 启动分段、首帧、可见性、bind | 系统内部，无 IPC | `ActivityMetricsLogger.java` 行 567/613/748/764/1090 |
| AMS 内部 | `ProcessList` 与 `AppExitInfoTracker` | 被杀原因、死亡记录、历史退出信息 | 系统内部 | `ProcessList.java` 行 5093/5101；`AppExitInfoTracker.java` 行 283/815 |

**选择逻辑**：对外回调（第 3、4 行）零改动但粒度粗；内部打点（第 5、6 行）粒度细且无 IPC，代价是要改 AOSP。本文档选「内部打点为主 + 对外回调兜底」。

### 2.2 一次冷启动的可观测点

```mermaid
sequenceDiagram
    participant APP as 应用进程
    participant AS as ActivityStarter
    participant AML as ActivityMetricsLogger
    participant AMS as ActivityManagerService
    participant PL as ProcessList
    participant REC as 生命周期记录器

    APP->>AS: startActivity 请求
    AS->>AML: notifyActivityLaunching 行 660
    AML->>REC: LAUNCH_BEGIN 入队
    AS->>AML: notifyActivityLaunched 行 732
    AML->>REC: LAUNCH_ACCEPTED 入队
    AMS->>PL: attachApplicationLocked 行 4766
    AMS->>REC: PROC_START 入队
    AML->>AML: notifyStartingWindowDrawn 行 748
    AML->>AML: notifyTransitionStarting 行 764
    AML->>REC: LAUNCH_END 带首帧耗时 行 1090
    AMS->>PL: noteAppKill 行 5101 或 appDied 行 5093
    PL->>REC: KILL 或 PROC_DIED 入队
```

这张图的重点是：**六个打点全部在 system_server 内部**，没有一次额外的跨进程调用；记录器只负责「入队」，真正的写文件发生在 `car-lifecycle` 线程。

### 2.3 源码点 1：启动计时的起点与终点

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityMetricsLogger.java 行 567-598
    LaunchingState notifyActivityLaunching(Intent intent, @Nullable ActivityRecord caller,
            int callingUid) {
        final long transitionStartTimeNs = SystemClock.elapsedRealtimeNanos();
        TransitionInfo existingInfo = null;
        if (callingUid != IGNORE_CALLER) {
            // 若调用方已在一次活跃 transition 的 launched activities 中，则复用之
            for (int i = mTransitionInfoList.size() - 1; i >= 0; i--) {
                final TransitionInfo info = mTransitionInfoList.get(i);
                if (caller != null && info.contains(caller)) { existingInfo = info; break; }
                ...
            }
        }
        if (existingInfo == null) {
            final LaunchingState launchingState = new LaunchingState();
            launchingState.mCurrentTransitionStartTimeNs = transitionStartTimeNs;
            // Only notify the observer for a new launching event.
            launchObserverNotifyIntentStarted(intent, transitionStartTimeNs);
            return launchingState;
        }
        existingInfo.mLaunchingState.mCurrentTransitionStartTimeNs = transitionStartTimeNs;
        return existingInfo.mLaunchingState;
    }
```

三个要点：

1. **起点是 `elapsedRealtimeNanos()`**（行 569），单调时钟，不受用户改时间影响——做耗时统计时必须用这个而不是 `currentTimeMillis`。
2. **`LaunchingState` 会被复用**：如果调用方已在一次活跃的 transition 里，就复用 `existingInfo.mLaunchingState`（行 596），这就是「连续启动被合并」的原因；打点时不能假设一次 start 一定对应一个新 state。
3. **真正的启动入口在 `ActivityStarter`**：行 660 调 `notifyActivityLaunching`、行 732 调 `notifyActivityLaunched`，两处都在持 ATMS 大锁的 `executeRequest` 路径上——这就是 2.5 要讲的锁约束。

`notifyActivityLaunched`（行 613 起）负责判定「是否值得统计」：`launchedActivity == null` 时 `abort`；已可见时 `abort`；否则创建 `TransitionInfo` 并 `startLaunchTrace`。**我们的打点应挂在 `TransitionInfo` 创建成功之后**，否则会把被 aborted 的启动也统计进去。

### 2.4 源码点 2：首帧与「Displayed」日志

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityMetricsLogger.java 行 748-790
    void notifyStartingWindowDrawn(@NonNull ActivityRecord r) {
        final TransitionInfo info = getActiveTransitionInfo(r);
        if (info == null || info.mLoggedStartingWindowDrawn) {
            return;
        }
        info.mLoggedStartingWindowDrawn = true;
        info.mStartingWindowDelayMs = info.calculateDelay(SystemClock.elapsedRealtimeNanos());
    }

    void notifyTransitionStarting(ArrayMap<WindowContainer, Integer> activityToReason) {
        final long timestampNs = SystemClock.elapsedRealtimeNanos();
        for (int index = activityToReason.size() - 1; index >= 0; index--) {
            ...
            info.mCurrentTransitionDelayMs = info.calculateDelay(timestampNs);
            info.mReason = activityToReason.valueAt(index);
            if (info.mIsDrawn) done(false /* abort */, info, "notifyTransitionStarting drawn", timestampNs);
        }
    }
```

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityMetricsLogger.java 行 1090-1111
    private void logAppDisplayed(TransitionInfoSnapshot info) {
        if (info.type != TYPE_TRANSITION_WARM_LAUNCH && info.type != TYPE_TRANSITION_COLD_LAUNCH) {
            return;
        }
        EventLog.writeEvent(WM_ACTIVITY_LAUNCH_TIME,
                info.userId, info.activityRecordIdHashCode, info.launchedActivityShortComponentName,
                info.windowsDrawnDelayMs);
        StringBuilder sb = mStringBuilder;
        sb.setLength(0);
        sb.append("Displayed ");
        sb.append(info.launchedActivityShortComponentName);
        sb.append(": ");
        TimeUtils.formatDuration(info.windowsDrawnDelayMs, sb);
        Log.i(TAG, sb.toString());
        /// M: Boot time profiling @{
        MtkSystemServer.getInstance().addBootEvent(
            "AP_Launch: " + info.launchedActivityShortComponentName +
            " " + info.windowsDrawnDelayMs + "ms");
        /// M: @}
    }
```

逐段讲解：

- **三个阶段耗时是分开的**：`mStartingWindowDelayMs`（启动窗口）、`mCurrentTransitionDelayMs`（转场开始）、`windowsDrawnDelayMs`（首帧）。只记最后一个数会丢掉「慢在启动窗口还是慢在转场」。
- **`logAppDisplayed` 只统计冷启动与温启动**（行 1091-1093），热启动/relaunch 不走这里；统计口径必须与它对齐，否则会得到「热启动不计入」的错觉。
- **行 1095 `EventLog.writeEvent(WM_ACTIVITY_LAUNCH_TIME, ...)`** 的证据链完整：`EventLogTags.logtags` 行 24 定义 `30009 wm_activity_launch_time`，所以 `adb logcat -b events` 里能直接看到这条事件。
- **MTK 已经在这里加了 `MtkSystemServer.addBootEvent`**（行 1106-1110）：这说明**「在 `logAppDisplayed` 里加厂商打点」是平台认可的位置**，我们的接线与它同层即可。
- **注意 `Log.i(TAG, ...)` 在锁内执行**（`TAG` 为 `TAG_ATM`，即 `ActivityTaskManager`，见 `ActivityTaskManagerDebugConfig.java` 行 39）。AOSP 自己也在锁内写 logd，所以我们再加「写文件」就一定会放大问题——这是 2.5 的核心。

### 2.5 源码点 3：为什么 hook 只能「入队」

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityMetricsLogger.java 行 852-858
    private void scheduleCheckActivityToBeDrawn(@NonNull ActivityRecord r, long delay) {
        // The activity and its task are passed separately because it is possible that the activity
        // is removed from the task later.
        r.mAtmService.mH.sendMessageDelayed(PooledLambda.obtainMessage(
                ActivityMetricsLogger::checkActivityToBeDrawn, this, r.getTask(), r), delay);
    }
```

`checkActivityToBeDrawn` 的第一行是 `synchronized (mSupervisor.mService.mGlobalLock)`——**延迟消息在 handler 上执行时是没有锁的，所以必须重新加锁**。这条反证极其重要：

- 直接调用 `notifyXxx` 的路径（`ActivityStarter` 行 660/732、`RootWindowContainer` 的转场路径）**已经持 ATMS 大锁**；
- 因此记录器在这些点上**只能做内存入队**，任何 `FileOutputStream.write`、`Log.i`、`Binder` 调用都会直接拉长 ATMS 临界区；
- 正确做法与 `ProcessList.dispatchProcessesChanged`（行 4505-4520）一致：锁内搬数据，锁外做事情。

### 2.6 源码点 4：进程启动与死亡（AMS 侧）

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 5124-5139
        final HostingRecord hostingRecord = app.getHostingRecord();
        String shortAction = getShortAction(hostingRecord.getAction());
        FrameworkStatsLog.write(
                FrameworkStatsLog.PROCESS_START_TIME,
                app.info.uid,
                pid,
                app.info.packageName,
                FrameworkStatsLog.PROCESS_START_TIME__TYPE__COLD,
                app.getStartElapsedTime(),
                (int) (bindApplicationTimeMillis - app.getStartUptime()),
                (int) (SystemClock.uptimeMillis() - app.getStartUptime()),
                hostingRecord.getType(),
                hostingRecord.getName(),
                shortAction,
                HostingRecord.getHostingTypeIdStatsd(hostingRecord.getType()));
        return true;
    }
```

`attachApplicationLocked`（行 4766 起）末尾这段就是「进程启动」的官方打点：`app.getStartUptime()` 是 fork 前记录的时间，所以 `now - startUptime` 就是**进程启动总耗时**。注意它仍在 `mGlobalLock` 内（调用方 `attachApplication` 行 5143-5152 持有），因此这里也只能做 `FrameworkStatsLog.write` 这类快速写入。

死亡侧有两个入口，必须都接：

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 5086-5111
        Watchdog.getInstance().processDied(app.processName, app.getPid());
        ...
        mAppExitInfoTracker.scheduleNoteProcessDied(app);      // 进程已死，记录退出信息
    }

    /** Called by ActivityManagerService when it decides to kill an application process. */
    @GuardedBy("mService")
    void noteAppKill(final ProcessRecord app, final @Reason int reason,
            final @SubReason int subReason, final String msg) {
        ...
        mAppExitInfoTracker.scheduleNoteAppKill(app, reason, subReason, msg);
    }
```

- **`noteAppKill` 是唯一能拿到「AMS 主动杀」与 `reason` 的地方**（`@GuardedBy("mService")`，行 5099），我们在这里打点即可获得 `REASON_LOW_MEMORY` 等归因。
- **`scheduleNoteProcessDied`（行 5093）是「已经死了」的通用入口**，崩溃、自杀、被信号杀都会走这里，但此时 `reason` 只能从退出信息里取。
- 两者都持有 AMS 大锁（`mService`），所以同样是「只入队」。

### 2.7 源码点 5：AppExitInfo 的完整链路

| 环节 | 位置 | 作用 |
|---|---|---|
| 记录 | `AppExitInfoTracker.scheduleNoteProcessDied`（行 283） | 把死亡事件投递到内部队列 |
| 落库 | `AppExitInfoTracker.handleNoteProcessDiedLocked`（行 370） | 合并到 `ApplicationExitInfo` 记录 |
| 查询 | `AppExitInfoTracker.getExitInfo`（行 526） | 按包/uid 过滤 |
| 转储 | `AppExitInfoTracker.dumpHistoryProcessExitInfo`（行 815） | `dumpsys activity exit-info` 的数据源 |
| 对外 | `ActivityManagerService.getHistoricalProcessExitReasons`（行 9256） | App 通过 `ActivityManager` 查询自己的历史 |

原因常量定义在 `ApplicationExitInfo.java`：`REASON_EXIT_SELF`（行 74）、`REASON_SIGNALED`（行 81）、`REASON_LOW_MEMORY`（行 98）、`REASON_CRASH`（行 103）、`REASON_CRASH_NATIVE`（行 108）、`REASON_ANR`（行 113）。

三个工程结论：

1. **`getHistoricalProcessExitReasons` 是「事后补全」的最佳工具**：记录器只存 `pkg/pid/时间`，上报前用它补 `reason`，避免在锁内做重活。
2. **`dumpsys activity exit-info <pkg>` 可直接验证**（`ActivityManagerShellCommand.java` 行 3419 的帮助文本即为此命令）。
3. **原因不是「实时可得」的**：`noteAppKill` 有 `reason`，但 `scheduleNoteProcessDied` 没有；两条链必须都接，否则「被 lmkd 杀」会缺归因。

### 2.8 源码点 6：对外回调（零改动方案）

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java 行 2996-3005
    public void registerTaskStackListener(ITaskStackListener listener) {
        enforceTaskPermission("registerTaskStackListener()");
        mTaskChangeNotificationController.registerTaskStackListener(listener);
    }

    public void unregisterTaskStackListener(ITaskStackListener listener) {
        enforceTaskPermission("unregisterTaskStackListener()");
        mTaskChangeNotificationController.unregisterTaskStackListener(listener);
    }
```

- `registerTaskStackListener` 由 `enforceTaskPermission` 校验（行 2997），只有系统签名的常驻服务能用；回调实现在 `TaskChangeNotificationController`（行 286 注册）。
- 它能拿到 `onTaskMovedToFront`、`onTaskCreated` 等**任务级**事件，但拿不到「Activity 首帧耗时」。

进程级回调在 AMS：

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 7433-7441
    public void registerProcessObserver(IProcessObserver observer) {
        enforceCallingPermission(
                android.Manifest.permission.REGISTER_PROCESS_OBSERVER,
                "registerProcessObserver()");
        mProcessList.registerProcessObserver(observer);
    }
```

`IProcessObserver.aidl` 行 20-23 定义了三个回调：`onForegroundActivitiesChanged`、`onForegroundServicesChanged`、`onProcessDied`。**这是唯一不改 AOSP 就能拿到「跨应用前后台 + 死亡」的官方接口**，缺点是没有启动分段，且回调是 `oneway`（只保证不等待返回）。

### 2.9 为什么「系统侧无侵入」成立，App 侧不成立

| 维度 | App 侧（`ActivityLifecycleCallbacks`） | 系统侧（本文方案） |
|---|---|---|
| 覆盖范围 | 只有自己进程 | 所有应用、所有用户 |
| 被杀 | 收不到（进程已死） | `noteAppKill` 有 reason |
| 首帧 | 只能自己打点，口径不一 | `windowsDrawnDelayMs` 统一口径 |
| 权限 | 无 | 系统签名 / 平台签名 |
| 改动 | 每个 App 都要集成 SDK | 只改 system_server，App 零改动 |

结论：**「无侵入」指的是对 App 无侵入，不是对系统无改动**。真正的成本在 system_server 侧，收益是数据完整且口径统一。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 启动分段耗时 | `ActivityMetricsLogger.java` 行 748/764/1090 | 启动窗口、转场、首帧三段时间 |
| 启动事件落 EventLog | 行 1095 + `EventLogTags.logtags` 行 24 | `wm_activity_launch_time` |
| 被杀原因 | `ProcessList.java` 行 5101 | `reason/subReason` 直接可用 |
| 历史退出信息 | `AMS.java` 行 9256、`AppExitInfoTracker.java` 行 526 | 支持按包/uid 查询 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 不改系统就拿到首帧耗时 | `windowsDrawnDelayMs` 只在 ATMS 内部 | `ActivityMetricsLogger.java` 行 1090 |
| 在锁内直接写文件 | 打点位于 ATMS/AMS 大锁内 | 2.5、2.6 |
| 实时拿到「谁杀的」 | `scheduleNoteProcessDied` 无 reason | 行 5093 |
| 拿到应用内页面（Activity 内容） | 系统只看到组件名 | 设计边界 |
| 拿到已重启前的内存数据 | 进程死亡即丢失 | 只能靠落盘 |

### 3.3 为什么边界在这里

系统侧的生命周期观测是**「调度视角」**：它知道谁被启动、谁被切走、谁被杀，但**不知道应用内部在做什么**。这个边界是刻意的——AMS/ATMS 只关心状态机，不关心业务语义。

因此定制策略是：**在调度视角上做到极致（完整、可归因、可落盘），应用内部行为交给 App 自己的埋点**，两者用 `包名 + 时间戳` 关联。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：数据源

| 方案 | 数据完整度 | 改动量 | 性能开销 | 适用 |
|---|---|---|---|---|
| A. App 侧 SDK | 低（无被杀、无跨应用） | 每个 App 集成 | 低 | 应用自身分析 |
| B. 对外回调（TaskStackListener + ProcessObserver） | 中（无首帧） | 零 AOSP 改动 | 低（IPC 回调） | 快速上线 |
| C. 内部打点（MetricsLogger + ProcessList） | 高 | 中（改 4 处） | 极低（同进程） | 本文首选 |
| D. 只读 `AppExitInfo` 历史 | 中（只有死亡） | 零 | 极低 | 事后归因 |

选 **C 为主，B 兜底，D 补全归因**：C 拿全量序列，B 用于 C 打点失效时的降级，D 用于上报前补 reason。

### 4.2 方案对比二：上报通道

| 通道 | 时效 | 成本 | 风险 | 结论 |
|---|---|---|---|---|
| 写文件 + 厂商 agent 拉取 | 分钟级 | 低 | 磁盘占用 | 首选 |
| 直接 statsd | 秒级 | 中 | 需 atoms 评审 | 平台级再考虑 |
| logcat 解析 | 实时 | 低 | 日志会被冲掉 | 仅调试 |
| Binder 直传云端服务 | 秒级 | 高 | 锁内/唤醒风险 | 不推荐 |

### 4.3 选定架构

```mermaid
graph TD
    HOOK1[ActivityMetricsLogger 六个打点] --> REC[ActivityLifecycleReporter 入队]
    HOOK2[AMS attach 与 died 打点] --> REC
    HOOK3[ProcessList noteAppKill] --> REC
    REC --> Q[有界队列 1024]
    Q --> W[car-lifecycle 单写线程]
    W --> F[car_lifecycle 文件 轮转 4 份]
    F --> UP[厂商 agent 上报]
    EXIT[AppExitInfoTracker 历史] --> UP
    UP --> CLOUD[云端 去标识化]
```

关键：**只允许 `HOOK -> REC` 这一段发生在锁内**，后面全部在锁外。

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| ATMS 热路径 | 4 处入队调用 | 低（20µs 级） | 属性关闭时零开销 |
| AMS 热路径 | 2 处入队调用 | 低 | 同上 |
| 磁盘 | 每分钟若干 KB | 中 | 轮转 4 份 × 8MB |
| 隐私 | 包名/类名 | 高 | 只存包名与时间，可选哈希 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.lifecycle` | 0 | 总开关，类初始化读一次 |
| `persist.sys.ams.demo.lifecycle_dir` | `/data/system/car_lifecycle` | 落盘目录 |
| `persist.sys.ams.demo.lifecycle_keep` | 4 | 保留文件份数（上报 agent 读取） |
| `persist.sys.ams.demo.lifecycle_bytes` | 8388608 | 单文件上限（上报 agent 读取） |
| `persist.sys.ams.demo.lifecycle_hash` | 0 | 包名是否哈希后落盘 |
| `persist.sys.ams.demo.lifecycle_vis` | 1 | 是否记录可见性事件 |

### 5.2 `ActivityLifecycleReporter.java`（可编译）

放置：`frameworks/base/services/core/java/com/android/server/wm/ActivityLifecycleReporter.java`（必须是 `public`，AMS 与 ProcessList 也要调用）。

```java
package com.android.server.wm;

import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemProperties;
import android.util.Slog;

import java.io.BufferedWriter;
import java.io.File;
import java.io.FileWriter;
import java.util.concurrent.ArrayBlockingQueue;

/**
 * 厂商定制：系统侧生命周期记录器。
 * 所有 onEvent 都在持 ATMS 大锁或 AMS 大锁的路径上被调用，
 * 因此这里只做「构造小对象 + 入队」，绝不 IO、绝不阻塞、绝不跨进程。
 */
public final class ActivityLifecycleReporter {
    public static final int LAUNCH_BEGIN = 1;
    public static final int LAUNCH_END = 2;
    public static final int VISIBLE = 3;
    public static final int PROC_START = 4;
    public static final int PROC_DIED = 5;
    public static final int KILL = 6;

    private static final String TAG = "CarLifecycle";
    private static final boolean ENABLED =
            SystemProperties.getBoolean("persist.sys.ams.demo.lifecycle", false);
    private static final boolean HASH =
            SystemProperties.getBoolean("persist.sys.ams.demo.lifecycle_hash", false);
    private static final boolean LOG_VIS =
            SystemProperties.getBoolean("persist.sys.ams.demo.lifecycle_vis", true);
    private static final int CAPACITY = 1024;

    private static final ActivityLifecycleReporter sInstance = new ActivityLifecycleReporter();

    public static ActivityLifecycleReporter get() {
        return sInstance;
    }

    private final ArrayBlockingQueue<Event> mQueue = new ArrayBlockingQueue<>(CAPACITY);
    private HandlerThread mThread;
    private long mDropped;

    private ActivityLifecycleReporter() {}

    /** 在 systemReady 之后调用一次；早于此时的事件直接丢弃。 */
    public void start() {
        if (!ENABLED || mThread != null) return;
        mThread = new HandlerThread("car-lifecycle");
        mThread.start();
        new Handler(mThread.getLooper()).post(this::loop);
    }

    /** 锁内调用：只有一次对象分配与一次 offer。 */
    public void onEvent(int type, String pkg, String cls, int uid, long costMs, int reason) {
        if (!ENABLED) return;
        if (type == VISIBLE && !LOG_VIS) return;
        if (!mQueue.offer(new Event(type, pkg, cls, uid, costMs, reason,
                System.currentTimeMillis()))) {
            mDropped++;
        }
    }

    public long getDropped() {
        return mDropped;
    }

    private void loop() {
        final File dir = new File(SystemProperties.get("persist.sys.ams.demo.lifecycle_dir",
                "/data/system/car_lifecycle"));
        if (!dir.exists() && !dir.mkdirs()) {
            Slog.w(TAG, "cannot create " + dir);
            return;
        }
        File out = new File(dir, "lifecycle-" + System.currentTimeMillis() + ".tsv");
        try (BufferedWriter w = new BufferedWriter(new FileWriter(out, true))) {
            while (true) {
                Event e = mQueue.take();
                w.write(e.toLine(HASH));
                w.write('\n');
                if (mQueue.isEmpty()) {
                    w.flush();
                }
            }
        } catch (Throwable t) {
            Slog.w(TAG, "writer stopped, dropped=" + mDropped, t);
        }
    }

    private static final class Event {
        final int type, uid, reason;
        final String pkg, cls;
        final long costMs, wallMs;

        Event(int type, String pkg, String cls, int uid, long costMs, int reason, long wallMs) {
            this.type = type; this.pkg = pkg; this.cls = cls; this.uid = uid;
            this.costMs = costMs; this.reason = reason; this.wallMs = wallMs;
        }

        String toLine(boolean hash) {
            String p = pkg == null ? "-" : (hash ? Integer.toHexString(pkg.hashCode()) : pkg);
            return wallMs + "\t" + type + "\t" + p + "\t" + (cls == null ? "-" : cls)
                    + "\t" + uid + "\t" + costMs + "\t" + reason;
        }
    }
}
```

设计要点（每一条都对应一个真实的坑）：

1. **`ENABLED` 是 `static final`**：热路径只付一次判断；代价是开关要重启 `system_server`，与 Demo 09 一致。
2. **`ArrayBlockingQueue` + `offer`**：队列满时丢弃并计数（`getDropped`），绝不阻塞持锁线程。**这是本方案唯一允许的「丢数据」场景，且必须可观测**。
3. **事件对象只含基本类型与两个字符串引用**：不再拼接字符串（拼接会在锁内分配大对象，增加 GC 压力）。
4. **写文件在 `car-lifecycle` 线程**：`take()` 阻塞等待，队列空时批量 `flush()`，减少磁盘写次数。
5. **轮转与清理交给上报 agent**：`system_server` 只负责顺序追加，避免在系统进程里做目录遍历与删除（`keep/bytes` 两个属性由 agent 读取）。
6. **哈希只做「可选脱敏」**：`persist.sys.ams.demo.lifecycle_hash=1` 时用 `Integer.toHexString(hashCode())`，能保留「同一包名可关联」但不可逆（生产环境应换成带盐的 HMAC）。

### 5.3 事件字段与样例

| 字段 | 类型 | 含义 |
|---|---|---|
| `wallMs` | long | `currentTimeMillis`，用于跨进程对齐 |
| `type` | int | 1 启动开始 / 2 启动完成 / 3 可见性 / 4 进程启动 / 5 进程死亡 / 6 被杀 |
| `pkg` | string | 包名（或哈希） |
| `cls` | string | 组件短名，进程级事件为 `-` |
| `uid` | int | uid，用于区分多用户 |
| `costMs` | long | 启动耗时或进程启动耗时 |
| `reason` | int | `ApplicationExitInfo.REASON_*`，无则 0 |

样例（一次冷启动 + 一次被杀）：

```text
1750000000123	1	com.oem.nav	com.oem.nav.MainActivity	10123	0	0
1750000000456	4	com.oem.nav	-	10123	812	0
1750000000701	2	com.oem.nav	com.oem.nav.MainActivity	10123	578	0
1750000000800	3	com.oem.nav	com.oem.nav.MainActivity	10123	0	1
1750000060000	6	com.oem.nav	-	10123	0	3
```

第 5 行的 `reason=3` 即 `REASON_LOW_MEMORY`（`ApplicationExitInfo.java` 行 98），说明是 lmkd 杀的，不是用户退出。

### 5.4 打点接线（四处位置，六次调用）

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java
@@ 行 660  notifyActivityLaunching 之后
+                ActivityLifecycleReporter.get().onEvent(
+                        ActivityLifecycleReporter.LAUNCH_BEGIN,
+                        mStartActivity.packageName, mStartActivity.shortComponentName,
+                        mStartActivity.info.applicationInfo.uid, 0, 0);
@@ 行 732  notifyActivityLaunched 之后
+                ActivityLifecycleReporter.get().onEvent(
+                        ActivityLifecycleReporter.LAUNCH_END,
+                        mStartActivity.packageName, mStartActivity.shortComponentName,
+                        mStartActivity.info.applicationInfo.uid, 0, res);
```

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/ActivityMetricsLogger.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/ActivityMetricsLogger.java
@@ 行 1095  logAppDisplayed 写 EventLog 之前
+        ActivityLifecycleReporter.get().onEvent(ActivityLifecycleReporter.LAUNCH_END,
+                info.packageName, info.launchedActivityShortComponentName, -1,
+                info.windowsDrawnDelayMs, 0);
@@ 行 830  notifyVisibilityChanged 内
+        ActivityLifecycleReporter.get().onEvent(ActivityLifecycleReporter.VISIBLE,
+                r.packageName, r.shortComponentName, r.info.applicationInfo.uid, 0,
+                r.mVisibleRequested ? 1 : 0);
```

注意字段名：`TransitionInfoSnapshot` 里是 `packageName`（行 407）、`userId`（行 421）、`windowsDrawnDelayMs`（行 419），**没有** `launchedActivityPackageName`，也**没有** `uid`；所以上面 uid 传 `-1`，由上报侧按包名补全。写 hook 前先核对字段，是本库最容易被忽略的一步。

```diff
--- a/frameworks/base/services/core/java/com/android/server/am/ProcessList.java
+++ b/frameworks/base/services/core/java/com/android/server/am/ProcessList.java
@@ 行 5093  scheduleNoteProcessDied 之前
+        ActivityLifecycleReporter.get().onEvent(ActivityLifecycleReporter.PROC_DIED,
+                app.processName, null, app.info != null ? app.info.uid : -1, 0,
+                app.mErrorState.isCrashing() ? 1 : 0);
@@ 行 5101  noteAppKill 内
+        ActivityLifecycleReporter.get().onEvent(ActivityLifecycleReporter.KILL,
+                app.processName, null, app.info != null ? app.info.uid : -1, 0, reason);
```

四个位置的选择理由：

- **`ActivityStarter` 行 660/732**：启动的「请求」与「受理」两端，能算出 `startActivity` 到 `TransitionInfo` 建立的耗时，且覆盖「从最近任务启动」之外的所有路径。
- **`logAppDisplayed` 行 1090**：首帧耗时的唯一权威来源，且与 AOSP/MTK 自己的打点同层。
- **`notifyVisibilityChanged` 行 823**：前后台序列的来源，`r.mVisibleRequested` 为 false 即切后台。
- **`ProcessList` 行 5093/5101**：死亡与杀因的两个唯一入口。

`ProcessList` 属于 `com.android.server.am`，调用前需 `import com.android.server.wm.ActivityLifecycleReporter;`（该类声明为 `public`），这也是它必须放在 `wm` 包而不是 `am` 包的原因。

AMS 侧不必再插桩：`attachApplicationLocked` 的 `FrameworkStatsLog.write(PROCESS_START_TIME, ...)`（行 5126-5138）已经包含启动耗时，必要时在同处补一行 `PROC_START` 事件即可。

### 5.5 上报与隐私

```java
// 厂商 agent（独立进程）：把文件转成上报批次，补全 reason 后再上传
File[] files = new File("/data/system/car_lifecycle").listFiles();
for (File f : files) {
    // 1) 读 TSV，按 pkg 聚合启动 P50/P90/P99
    // 2) 对 PROC_DIED 且 reason 为 0 的记录，用 getHistoricalProcessExitReasons 补全
    // 3) 去标识化：uid 换成设备内序号，包名可选 HMAC
    // 4) 上传成功后删除已消费文件
}
```

补全 reason 的官方接口是 `ActivityManager.getHistoricalProcessExitReasons`（AMS 侧实现 `ActivityManagerService.java` 行 9256），返回 `ApplicationExitInfo` 列表，`getReason()` 即 2.7 表中的常量。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../wm/ActivityLifecycleReporter.java` | 新增 | 记录器，`public` 供 am 包调用 |
| `.../wm/ActivityStarter.java` | 修改 | 启动两端打点（行 660/732） |
| `.../wm/ActivityMetricsLogger.java` | 修改 | 首帧与可见性打点（行 1090/823） |
| `.../am/ProcessList.java` | 修改 | 死亡与杀因打点（行 5093/5101） |
| `.../am/ActivityManagerService.java` | 修改 | `systemReady` 里调用 `start()` |

```bash
source build/envsetup.sh
lunch aosp-userdebug
m services -j16

adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot
adb shell setprop persist.sys.ams.demo.lifecycle 1
adb reboot
```

SELinux：记录器写 `/data/system/car_lifecycle`，需要 `system_server` 对该目录的 `create_file` 权限；若沿用 `/data/system` 的 `system_data_file` 类型可直接复用，否则补 `file_contexts` 与 `sepolicy`。上报 agent 读取该目录需要 `r_dir_file` 授权。

---

## 七、验证方法

### 7.1 验证打点是否生效

```bash
adb shell setprop persist.sys.ams.demo.lifecycle 1
adb shell am start -n com.oem.nav/.MainActivity
adb shell ls -l /data/system/car_lifecycle
adb shell "tail -20 /data/system/car_lifecycle/lifecycle-*.tsv"
```

预期：出现 `type=1`、`type=2`（带 `costMs`）、`type=3`，冷启动还会有 `type=4`（`costMs` 约等于进程启动耗时）。

### 7.2 验证被杀归因

```bash
adb shell am force-stop com.oem.nav
adb shell "tail -5 /data/system/car_lifecycle/lifecycle-*.tsv"    # type=6 且 reason 非 0
adb shell dumpsys activity exit-info com.oem.nav
```

口径：`type=6` 的 `reason` 应与 `dumpsys activity exit-info` 中的 `reason=` 一致；`force-stop` 通常是 `REASON_USER_REQUESTED`（`ApplicationExitInfo.java` 行 137），lmkd 杀是 `reason=3`。

### 7.3 验证与 AOSP 打点一致

```bash
adb logcat -b events -v time | grep wm_activity_launch_time
adb logcat -s ActivityTaskManager | grep "Displayed"
```

`Displayed com.oem.nav/.MainActivity: +578ms` 中的数值应与 TSV 里 `type=2` 的 `costMs` 完全一致（同源 `windowsDrawnDelayMs`）。**不一致说明挂错了位置（例如挂到了 `notifyActivityLaunched` 而不是 `logAppDisplayed`）。**

### 7.4 验证开销与丢失

```bash
adb logcat -s ActivityManager | grep "Slow operation" | grep -i lifecycle
adb shell "grep -c . /data/system/car_lifecycle/lifecycle-*.tsv"
```

口径：A4 —— 若 `Slow operation` 出现与 lifecycle 相关的 `where`，说明入队路径做了额外工作；A1 —— 统计 `type=1` 与 `type=2` 的条数比，正常应接近 1:1（被 aborted 的启动只有 `1`）。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 目录为空 | 属性在类初始化后才设 | `getprop` 为 1 但无文件 | 重启 `system_server` |
| 只有 `type=1` 没有 `type=2` | 挂在 `notifyActivityLaunched` 而非 `logAppDisplayed` | 对照 5.4 | 改挂 `logAppDisplayed` 行 1090 |
| `costMs` 与 `Displayed` 不一致 | 统计口径不同（热启动不走 `logAppDisplayed`） | 2.4 说明 | 按 `info.type` 过滤 `COLD/WARM` |
| 被杀记录 `reason=0` | 只挂了 `scheduleNoteProcessDied` | 看是否有 `type=6` | 补 `noteAppKill`（行 5101） |
| 事件丢失多 | 队列满 | `getDropped()` | 提高容量或降频，**不要改成阻塞** |
| 文件不轮转 | `keep/bytes` 只被 agent 读取 | `ls` 看份数 | 检查 agent 是否运行 |
| `dumpsys` 中找不到包 | 用户维度不对 | `dumpsys activity exit-info --user 0 pkg` | 指定用户 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 拖慢 ATMS 临界区 | 高 | 打点在锁内 | 只入队；A4 ≤ 20µs；`Slow operation` 监控 |
| 磁盘写满 | 中 | 事件量随使用增长 | 4 份 × 8MB 轮转 |
| 隐私合规 | 高 | 包名可识别用户行为 | 只存包名/类名/时间；可选哈希 |
| 事件丢失 | 中 | 队列满或进程重启 | 丢弃计数 + 上报侧校验 A1 |
| 与 MTK 打点冲突 | 低 | `logAppDisplayed` 已有 `addBootEvent` | 追加而非替换，互不影响 |

回退：

```bash
adb shell setprop persist.sys.ams.demo.lifecycle 0
adb shell rm -rf /data/system/car_lifecycle
adb reboot
```

属性为 0 时 `onEvent` 第一行返回，**不分配对象、不入队、不建线程、不写文件**；目录可保留，不影响系统。

---

## 十、延伸问答

### Q1：系统侧怎么在不改 App 的前提下拿到所有应用的生命周期？

**考点**：是否知道 ATMS/AMS 内部打点。

**答案**：

- 启动分段来自 `ActivityMetricsLogger`：`notifyActivityLaunching`（行 567，入口 `ActivityStarter` 行 660）、`notifyStartingWindowDrawn`（行 748）、`notifyTransitionStarting`（行 764）、`logAppDisplayed`（行 1090，首帧）。
- 进程启停来自 AMS/ProcessList：`attachApplicationLocked`（行 4766，末尾有 `PROCESS_START_TIME` 统计）、`noteAppKill`（行 5101）、`scheduleNoteProcessDied`（行 5093）。
- 归因来自 `AppExitInfoTracker`（行 283/370/526）与 `getHistoricalProcessExitReasons`（AMS 行 9256）。
- **加分项**：这些点全部在 system_server 内，**没有一次额外 Binder**；对外接口 `registerTaskStackListener`（ATMS 行 2996）与 `registerProcessObserver`（AMS 行 7433）只能拿到粗粒度事件，拿不到首帧。

### Q2：为什么不能在 `notifyActivityLaunched` 里直接写文件？

**考点**：锁与临界区。

**答案**：

- 该方法的调用方在 ATMS 大锁内（`ActivityStarter` 行 732 位于 `executeRequest` 同步路径）；`ActivityMetricsLogger` 自己的延迟回调都要重新 `synchronized (mGlobalLock)`（行 852-858），反证直接调用点已持锁。
- 锁内写文件会拉长 ATMS 临界区，直接影响所有 `startActivity`、转场与输入分发；AOSP 自己也只在锁内写 logd（行 1105），且那是 `Log.i` 而非磁盘。
- **加分项**：正确写法是「锁内构造事件并入队，锁外单线程写盘」，与 `ProcessList.dispatchProcessesChanged`（行 4505-4520）思路一致。

### Q3：`REASON_LOW_MEMORY` 和「被 AMS 杀」怎么区分？

**考点**：死亡链路的两个入口。

**答案**：

- `ProcessList.noteAppKill`（行 5101）在 AMS 主动杀时调用，带 `reason/subReason`，直接记录即可。
- lmkd 杀进程走的是内核信号，AMS 事后通过 `scheduleNoteProcessDied`（行 5093）记录，`reason` 由 `AppExitInfoTracker` 归因；`ApplicationExitInfo.REASON_LOW_MEMORY` 定义在行 98。
- **加分项**：`REASON_SIGNALED`（行 81）表示被信号杀死但原因未知，需要结合 `getStatus()` 与 `/proc/vmstat` 才能区分 OOM 与其它信号；`dumpsys activity exit-info <pkg>`（帮助文本行 3419）可直接看到归因结果。

### Q4：只用 `registerProcessObserver` 能做到什么程度？

**考点**：对外接口的边界。

**答案**：

- `IProcessObserver`（`IProcessObserver.aidl` 行 20-23）提供 `onForegroundActivitiesChanged`、`onForegroundServicesChanged`、`onProcessDied`，能覆盖「前后台 + 死亡」，且**零 AOSP 改动**。
- 拿不到：启动分段、首帧耗时、被杀的 `reason`、开机阶段的启动顺序。
- **加分项**：这些回调原生就是 `oneway`，且是在 `RemoteCallbackList.beginBroadcast()` 之后逐条调用（`ProcessList.java` 行 4520、4622），不会在锁内阻塞；但**回调里做重活会拖慢 AMS 的派发线程**，仍需异步。

### Q5：数据要上报云端，怎么保证隐私合规又不丢分析价值？

**考点**：工程与合规。

**答案**：

- 字段收敛到「包名 + 组件名 + uid + 时间 + 原因 + 耗时」，**不采集页面内容、不采集输入、不采集账号**。
- 包名可配置为 `Integer.toHexString(hashCode())`（5.2 的 `HASH` 开关）或带盐 HMAC，保留「同包可关联」但不可逆。
- 上报侧按设备维度聚合（P50/P90/P99、次数、原因分布），**不上传逐条明细**；明细只在本地保留 4 份 × 8MB。
- **加分项**：`uid` 在不同设备上不可比，应转换为「设备内应用序号」；时间用 `currentTimeMillis` 便于跨进程对齐，耗时用单调时钟（`elapsedRealtimeNanos`，行 569）计算。

---

> **与其它文档的衔接**：AppExitInfo 的完整机制见 `ams/12`；启动链路与 `ActivityStarter` 的分流见 `ams/02`；打点的锁约束与探针见 `demos/09_perf`；进程保活与被杀后的恢复见 `demos/05_process_keepalive`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
