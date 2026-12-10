# AMS Demo 08：Watchdog 监控增强（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13_customization/ActivityManagerService深度定制实战.md` 案例 8 ｜ 机制基础：`ams/08` Watchdog
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK + 厂商车机定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`services/core/java/com/android/server/Watchdog.java`、`WatchdogDiagnostics.java`、`services/core/java/com/android/server/am/ActivityManagerService.java`、`services/core/java/com/android/server/wm/WindowManagerService.java`、`services/core/java/com/android/server/power/PowerManagerService.java`、`services/core/java/com/android/server/pm/PackageManagerService.java`、`services/java/com/android/server/SystemServer.java`
> 一句话摘要：Watchdog 只有一个动作——**在 60s 内没有等到任何一个被监控线程/锁的回应，就杀掉 system_server**；所谓「增强」，本质是把「一杀到底」改造成「先抓现场、分级处置」，而不是把超时调大或把监控塞满。

---

## 一、场景与需求

### 1.1 手机视角：Watchdog 是最后一道保险，代价是整机重启

system_server 里跑着 AMS、WMS、PMS、PMS 的锁、PowerManager、InputManager 等几乎所有系统服务。任何一个在 fg 线程上被长期持有的锁，都会让整机「看起来还亮着，实际什么都不响应」。Watchdog 的设计取舍很直接：**宁可杀掉 system_server 让框架重启，也不让用户面对一个永久卡死的系统**。

所以它的代价必须说清楚：

- `Process.killProcess(Process.myPid())`（`Watchdog.java` 行 919）→ system_server 死 → init 重启 zygote → **框架重启**，用户看到开机动画/黑屏数十秒，所有应用进程一起没。
- 若短时间内反复触发，`breakCrashLoop()`（行 1115-1121）会写 `/dev/kmsg_debug` 并 `doSysRq('c')` → **内核 panic，整机真重启**。
- MTK 还加了一条支路：若判定是 SurfaceFlinger hang，则只 `killProcess(pid_sf)`（行 915），连续 3 次以上才 `rebootSystem`（行 905-907）。

### 1.2 车机 / DVR 视角：不允许「重启试试」

| 场景 | 手机做法 | 车机为什么不行 |
|---|---|---|
| 导航卡死 | 重启框架，用户重开 | 高速行驶中黑屏几十秒 |
| 倒车影像链路卡住 | 重启，最多被骂 | 安全件，绝不能中断 |
| DVR 录制中 | 重启，丢一段 | 事故取证窗口丢失 |
| 仪表信息 | 不归 Android 管 | 但中控黑屏仍影响驾驶 |
| 4S 店诊断 | 读 dropbox | 现场已丢，无法复现 |

车机的诉求不是「别杀」，而是**「先抓够现场，再决定杀不杀、杀谁」**。这就必须改 Watchdog 的处置策略，而不是简单调大超时。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 偶发卡死必重启 | 用户投诉「车机自己重启」 | Watchdog 60s 超时直接杀 |
| 现场丢光 | 重启后 dropbox 里只有栈 | dump 时锁持有者信息不足 |
| 调大超时后更糟 | 卡死时间变长，投诉更多 | 只延长了痛苦，没解决处置 |
| 加 monitor 后误报 | 正常慢操作被当成死锁 | monitor 实现里做了 IO 或取新锁 |
| 关键服务卡住无人知 | DVR 队列堵了，系统看起来正常 | 未纳入监控 |
| 日志看不出谁卡 | 只有 `Blocked in monitor X` | 缺「谁持有锁」的对照 |
| `dumpsys watchdog` 无输出 | 命令不存在 | Watchdog 挂在 `system_server_dumper` 下 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| W1 | 误杀率 | 月均 watchdog 触发次数 / 台 | 降 ≥ 50% |
| W2 | 现场完整率 | dropbox `system_server_watchdog` 含锁持有者比例 | ≥ 95% |
| W3 | 记录到处置时延 | 记录后人工/自动处置时间 | ≤ 10 分钟 |
| W4 | 卡死可感知时长 | 用户可感知无响应时长 | 不增加 |
| W5 | 关键服务看护覆盖 | DVR/摄像头队列纳入监控 | 100% |
| W6 | 真死锁仍能恢复 | 注入死锁后系统恢复率 | 100% |
| W7 | 开机不受影响 | `boot_progress_enable_screen` | 不劣化 |
| W8 | 误报率 | record-only 记录中实为慢操作的比例 | ≤ 20% |

W2 与 W8 必须一起看：只记录不杀若误报率高，等于把「重启」换成了「长期半死」。

### 1.5 一句话结论

**Watchdog 的增强不是调参数，而是改处置：先把「谁卡了、卡在哪个锁、谁持有」抓全，再决定杀整机、只记录、还是交给外部看护重启单个业务进程。**

---

## 二、AOSP 原生实现全景

### 2.1 组件地图

```mermaid
graph TD
    WD[Watchdog 线程] --> HC[HandlerChecker 七个]
    HC --> FG[foreground thread 承载 Monitor]
    HC --> MAIN[main thread]
    HC --> UI[ui thread]
    HC --> IO[io thread]
    HC --> DISP[display thread]
    HC --> ANIM[animation thread]
    HC --> SANIM[surface animation thread]
    FG --> MON[AMS WMS PMS PWM 的 monitor]
    WD --> DIAG[WatchdogDiagnostics]
    WD --> AMS[ActivityManagerService dumpStackTraces]
    AMS --> DB[Dropbox system_server_watchdog]
    WD --> CTRL[IActivityController systemNotResponding]
    WD --> KILL[Process.killProcess myPid]
```

三条硬事实：**Monitor 全部跑在 fg 线程上串行执行**；**Checker 只回答「有没有按时跑完」，不回答「为什么没跑完」**；**真正落盘的栈来自 AMS 的 `dumpStackTraces`，不是 Watchdog 自己**。

### 2.2 超时全链路时序

```mermaid
sequenceDiagram
    participant WD as Watchdog 线程
    participant HC as HandlerChecker
    participant FG as foreground thread
    participant AMS as ActivityManagerService
    participant DB as Dropbox

    WD->>HC: scheduleCheckLocked 投递到队首
    HC->>FG: postAtFrontOfQueue
    FG-->>HC: 跑完 monitor 置 mCompleted
    Note over WD: 等待 timeout 的一半
    WD->>WD: getCompletionStateLocked 得 WAITED_HALF
    WD->>AMS: dumpStackTraces 只记录 pre_watchdog
    WD->>DB: 写入 system_server_pre_watchdog
    Note over WD: 再等一半 累计 60s
    WD->>WD: getCompletionStateLocked 得 OVERDUE
    WD->>AMS: dumpStackTraces 与 sysrq
    WD->>DB: 写入 system_server_watchdog
    WD->>WD: killProcess myPid
```

关键点：**30s 那次是「半程快照」，不是超时**。很多文档把 30s 说成超时阈值，实际本基线 `DEFAULT_TIMEOUT` 是 60s（行 99），30s 只是 `watchdogTimeoutMillis / 2`（行 762）。

### 2.3 源码点 1：单例、超时常量与四个状态

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java 行 85-105
public class Watchdog implements Dumpable {
    static final String TAG = "Watchdog";

    /** Debug flag. */
    public static final boolean DEBUG = false;

    // Set this to true to use debug default values.
    private static final boolean DB = false;

    // Note 1: Do not lower this value below thirty seconds without tightening the invoke-with
    //         timeout in com.android.internal.os.ZygoteConnection, or wrapped applications
    //         can trigger the watchdog.
    // Note 2: The debug value is already below the wait time in ZygoteConnection. Wrapped
    //         applications may not work with a debug build. CTS will fail.
    private static final long DEFAULT_TIMEOUT = DB ? 10 * 1000 : 60 * 1000;

    // These are temporally ordered: larger values as lateness increases
    private static final int COMPLETED = 0;
    private static final int WAITING = 1;
    private static final int WAITED_HALF = 2;
    private static final int OVERDUE = 3;
    private final int TIME_SF_WAIT = 20000;
```

四个状态就是全部判定逻辑：`COMPLETED` 正常、`WAITING` 未到一半、`WAITED_HALF` 已过半、`OVERDUE` 已超时。`TIME_SF_WAIT` 是 MTK 为 SurfaceFlinger 单独加的参数（行 106），对应 2.2 里没画出的 SF 支路。

`DEBUG` 固定为 `false`，这一条后面会用到：**AOSP 自带的 `debug.trigger.watchdog` 测试钩子在 user/userdebug 上不生效**（`ActivityManagerService.java` 行 18718 要求 `Watchdog.DEBUG`）。

### 2.4 源码点 2：HandlerChecker 如何被调度

调度细节在 `scheduleCheckLocked`（行 285-300）：`mMonitorQueue` 延迟合并到 `mMonitors`，且当目标 looper 处于 `isPolling` 且没有 monitor 时直接判 `COMPLETED`（行 291-297），省掉一次上下文切换——**空 monitor 几乎零成本，重量级 monitor 才是风险源**。`HandlerChecker.run`（行 347-360）在 fg 线程串行执行所有 monitor。

注册入口是 `addMonitor` / `addThread`：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java 行 591-610
    public void addMonitor(Monitor monitor) {
        synchronized (mLock) {
            mMonitorChecker.addMonitorLocked(monitor);
        }
    }

    public void addThread(Handler thread) {
        synchronized (mLock) {
            final String name = thread.getLooper().getThread().getName();
            mHandlerCheckers.add(withDefaultTimeout(new HandlerChecker(thread, name)));
        }
    }

    public void addThread(Handler thread, long timeoutMillis) {
        synchronized (mLock) {
            final String name = thread.getLooper().getThread().getName();
            mHandlerCheckers.add(
                    withCustomTimeout(new HandlerChecker(thread, name), timeoutMillis));
        }
    }
```

**`addThread` 的 checker 名字取的是线程名**（行 599、606），这一点对本 Demo 至关重要：后面策略要按名字识别「厂商自己的看护线程」。

`addMonitor` 没有 timeout 参数，**只有 `addThread` 支持自定义超时**——这是 AOSP 唯一开放的「按服务区分超时」能力。

### 2.5 源码点 3：判定只有三行算术

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java 行 315-330
        public int getCompletionStateLocked() {
            if (mCompleted) {
                return COMPLETED;
            } else {
                long latency = SystemClock.uptimeMillis() - mStartTime;
                if (latency < mWaitMax/2) {
                    return WAITING;
                } else if (latency < mWaitMax) {
                    return WAITED_HALF;
                }
            }
            return OVERDUE;
        }
```

设 `mWaitMax = 60s`，则 `mStartTime` 为投递时刻：

| 已等待 | 状态 | 后果 |
|---|---|---|
| 0-30s | `WAITING` | 什么都不做，继续等 |
| 30-60s | `WAITED_HALF` | 打一次栈，写 `pre_watchdog`，**不杀** |
| ≥ 60s | `OVERDUE` | dump + dropbox + kill system_server |

若注册时用 `addThread(handler, 20s)`，则 10s 半程、20s 判死。PMS 就是这么干的：`WATCHDOG_TIMEOUT = 1000*60*15`（`PackageManagerService.java` 行 482），注册在行 1913，理由是包操作本来就慢，不能用 60s 判死。

### 2.6 源码点 4：主循环——等一半、看一次、再等一半

主循环的节奏是 `checkIntervalMillis = watchdogTimeoutMillis / 2`（行 762），即 60s 超时下每 30s 醒一次；每次醒来先按 checker 自己的 timeout 重新 `scheduleCheckLocked`，其中 `customTimeoutMillis().orElse(watchdogTimeoutMillis * Build.HW_TIMEOUT_MULTIPLIER)`（行 778-779）会让模拟器/慢硬件的超时整体放大，判读日志前要先确认设备类型。随后进入状态机：

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java 行 818-848
                    final int waitState = evaluateCheckerCompletionLocked();
                    if (waitState == COMPLETED) {
                        if (exceptionHang != null && waitedHalf) exceptionHang.switchFtrace(4);
                        waitedHalf = false;
                        continue;
                    } else if (waitState == WAITING) {
                        continue;
                    } else if (waitState == WAITED_HALF) {
                        if (!waitedHalf) {
                            Slog.i(TAG, "WAITED_HALF");
                            waitedHalf = true;
                            blockedCheckers = getCheckersWithStateLocked(WAITED_HALF);
                            subject = describeCheckersLocked(blockedCheckers);
                            pids = new ArrayList<>(mInterestingJavaPids);
                            doWaitedHalfDump = true;
                        } else {
                            continue;
                        }
                    } else {
                        // something is overdue!
                        blockedCheckers = getCheckersWithStateLocked(OVERDUE);
                        subject = describeCheckersLocked(blockedCheckers);
                        allowRestart = mAllowRestart;
                        pids = new ArrayList<>(mInterestingJavaPids);
                    }
```

`evaluateCheckerCompletionLocked`（行 671-678）取所有 checker 状态的最大值：**只要有一个 OVERDUE，整机就判死**。`waitedHalf` 是「半程快照只做一次」的闩锁。

### 2.7 源码点 5：杀掉 system_server 的核心 20 行

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java 行 892-921（节选）
            } else if (!allowRestart) {
                Slog.w(TAG, "Restart not allowed: Watchdog is *not* killing the system process");
            } else {
                Slog.w(TAG, "*** WATCHDOG KILLING SYSTEM PROCESS: " + subject);
                WatchdogDiagnostics.diagnoseCheckers(blockedCheckers);
                Slog.w(TAG, "*** GOODBYE!");
                if (!Build.IS_USER && isCrashLoopFound()
                        && !WatchdogProperties.should_ignore_fatal_count().orElse(false)) {
                    breakCrashLoop();
                }
                exceptionHang.WDTMatterJava(330);
                if (mSfHang) {
                    // MTK 支路行 893-915 省略计数判断：超 3 次才 rebootSystem
                    String[] sf = new String[] {"/system/bin/surfaceflinger"};
                    int[] pid_sf = Process.getPidsForCommands(sf);
                    if (pid_sf[0] > 0) {
                        Process.killProcess(pid_sf[0]);
                    }
                } else {
                    Process.killProcess(Process.myPid());
                }
                System.exit(10);
            }
```

四种「不杀」的既有出口，全部在这段里：debugger 连着（行 885-891）、`allowRestart == false`（行 892）、`IActivityController` 要求继续等（行 869-879）、以及 MTK 的 SF 支路（只杀 SF）。**`allowRestart` 是 AOSP 官方提供的「只记录不杀」开关**，由 `am hang` 的 `--allow-restart` 控制（`ActivityManagerService.java` 行 8025），但它是全局的、一次性的。

`System.exit(10)` 是兜底：即使 `killProcess` 被 SELinux 或信号处理挡住，进程也会退出。

### 2.8 源码点 6：现场是怎么落盘的

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java 行 968-1000
        long anrTime = SystemClock.uptimeMillis();
        StringBuilder report = new StringBuilder();
        report.append(MemoryPressureUtil.currentPsiState());
        ProcessCpuTracker processCpuTracker = new ProcessCpuTracker(false);
        StringWriter tracesFileException = new StringWriter();
        final File stack = ActivityManagerService.dumpStackTraces(
                pids, processCpuTracker, new SparseArray<>(), getInterestingNativePids(),
                tracesFileException, subject, criticalEvents);
        // Give some extra time to make sure the stack traces get written.
        // The system's been hanging for a whlie, another second or two won't hurt much.
        SystemClock.sleep(5000);
        processCpuTracker.update();
        report.append(processCpuTracker.printCurrentState(anrTime));
        report.append(tracesFileException.getBuffer());
```

`dumpStackTraces` 是静态方法，会 dump 所有 Java 进程、重点 native 进程（`NATIVESTACKS_OF_INTEREST`，含 surfaceflinger、mediaserver）与 HAL。注意行 978 的 `sleep(5000)`：**dump 完一定等 5 秒**，因为栈是异步写文件的。

落 dropbox 时另起线程 `watchdogWriteToDropbox`，内部走 `mActivity.addErrorToDropBox(...)`（行 993-1008），随后 `join(4000)`。原因：**AMS 可能已经死锁**，同步调用会连 Watchdog 一起卡住。行内注释写「wait up to 2 seconds」而实际 4000ms，是 AOSP 的历史遗留，不必纠结。

落盘 tag 由 AMS 拼接：`processClass(process)` 对 `process == null` 返回 `"system_server"`（`ActivityManagerService.java` 行 8971-8973），再拼 `"_" + eventType`（行 9013），最终得到 `system_server_watchdog` 与 `system_server_pre_watchdog`。

### 2.9 注册方与 monitor 的真实写法

| 服务 | 注册点 | 行号 |
|---|---|---|
| AMS | `addMonitor(this)` + `addThread(mHandler)` | `ActivityManagerService.java` 行 2508-2509 |
| WMS | `addMonitor(this)` | `WindowManagerService.java` 行 1433 |
| PowerManagerService | `addMonitor(this)` + `addThread(mHandler)` | `PowerManagerService.java` 行 1204-1205 |
| PackageManagerService | `addThread(mHandler, 15min)` | `PackageManagerService.java` 行 1913 |

所有 monitor 的实现都是「取一次自己的锁再放开」：AMS 是 `synchronized (this) { }`（`ActivityManagerService.java` 行 16386-16388），WMS 用 `mGlobalLock`（行 7154-7156），PowerManagerService 用 `mLock`（行 4358-4362）。**这就是「加 monitor」的正确姿势：只探测锁，不做业务。** 一旦在 `monitor()` 里做 IO 或取第二把锁，就会自己制造死锁，且因为跑在 fg 线程上，会拖慢所有 monitor。

### 2.10 状态流转

```mermaid
stateDiagram-v2
    [*] --> COMPLETED
    COMPLETED --> WAITING: 投递检查
    WAITING --> COMPLETED: monitor 按时返回
    WAITING --> WAITED_HALF: 超过一半时长
    WAITED_HALF --> COMPLETED: 在下半程返回
    WAITED_HALF --> OVERDUE: 超过全时长
    OVERDUE --> KILLED: 无豁免
    OVERDUE --> RECORDED: allowRestart 为假或厂商策略
    KILLED --> [*]
    RECORDED --> COMPLETED: 下一轮重新调度
```

`RECORDED` 是本 Demo 新增的状态，AOSP 里对应的就是 `!allowRestart` 那条分支。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 依据 | 说明 |
|---|---|---|
| 检测 fg/main/ui/io/display/animation/surface 七个线程 | `Watchdog.java` 行 433-455 | 覆盖系统主要线程 |
| 检测任意服务的锁 | `addMonitor` 行 591 | monitor 里取锁即可 |
| 为单个线程定制超时 | `addThread(handler, timeout)` 行 604 | PMS 用了 15 分钟 |
| 超时后 dump 全量栈 | 行 973 | 含 native 进程 |
| 落 dropbox | 行 993-1008 | tag 可预测 |
| 交给 ActivityController 决定 | 行 869-879 | monkey 用 |
| 抑制重启 | `setAllowRestart` 行 585 | 全局生效 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 只杀某个卡死的服务 | 没有该能力，只能杀整个进程 | 行 919 |
| 超时后先恢复再决定 | 决策点与 kill 在同一段同步代码里 | 行 894-921 |
| 通过 `dumpsys watchdog` 看状态 | 无此服务名，挂在 `system_server_dumper` | `SystemServer.java` 行 1100、909 |
| 看到「谁持有锁」 | dump 的是阻塞线程栈，不含锁持有者链 | `WatchdogDiagnostics.java` 行 71-87 |
| 修改超时低于 30s | `updateWatchdogTimeout` 会夹到 30001ms | 行 542-544 |
| 在 user 版用 `debug.trigger.watchdog` | 需要 `Watchdog.DEBUG` 为真 | 行 91、`AMS` 行 18718 |
| 区分「慢」与「死」 | 只有时间阈值，没有进度信息 | `getCompletionStateLocked` 行 315 |

### 3.3 为什么边界在这里

Watchdog 的定位是 **fail-fast 的保险丝**，不是诊断工具：它必须在「系统已经不可信」的前提下仍然能跑，所以实现上刻意只依赖最少的设施（一个线程、一个锁、栈 dump）。任何「先分析再决定」的复杂逻辑，都可能因为 AMS 锁被持有而根本跑不起来——这也是 dropbox 写入要单独起线程（行 993）的原因。

厂商能改的只有**决策点**（杀/不杀/记录）与**覆盖面**（加 checker），改不了「杀就是杀整机」这个物理事实。

---

## 四、定制方案设计与选型

### 4.1 三种常见做法的真实风险

| 做法 | 表面收益 | 真实风险 | 源码依据 |
|---|---|---|---|
| A. 延长超时 | 误杀变少 | 卡死窗口同步变长；真死锁时用户多等；不解决重启 | `updateWatchdogTimeout` 行 540-547；PMS 15min 行 482 |
| B. 增加 monitor | 覆盖更全 | monitor 在 fg 线程串行执行（行 347-360），重量级实现会拖慢检查并自造死锁 | `addMonitor` 行 591、`run` 行 347 |
| C. 只记录不杀 | 不重启 | 系统可能半死且无人处置，最终仍要人工重启，体验更差 | `!allowRestart` 行 892-893 |

结论：A 只能作为「已知慢操作」的定点豁免（PMS 已是范例）；B 必须遵守「只取锁不做业务」；C 必须配**升级策略**（记录 N 次后仍杀）与**外部看护**（谁来判断该重启哪个业务进程）。

### 4.2 车机方案对比

| 方案 | 做法 | 可用性 | 风险 | 结论 |
|---|---|---|---|---|
| A. 全局 record-only | 直接 `setAllowRestart(false)` | 高 | 半死系统长期存在，无兜底 | 不采用 |
| B. 关键服务独立看护 + 条件记录 | 厂商线程纳入 checker，仅当「所有 OVERDUE 都是厂商 checker」时记录，且限次 | 高 | 需要准确的服务名单 | 本 Demo |
| C. 缩短超时 + 快速重启 | 把 60s 改 20s | 低 | 误杀激增，车机黑屏更频繁 | 禁止 |
| D. 只杀业务进程 | 期望 Watchdog 杀单个 App | 无 | AOSP 无此能力 | 不可行 |

方案 B 的核心是**「谁的锅谁负责」**：AOSP 核心线程卡住 → 照常杀；厂商看护线程卡住 → 只记录 + 通知外部守护进程重启该业务。

### 4.3 选定架构

```mermaid
graph TD
    WD[Watchdog 主循环] --> EVAL[evaluateCheckerCompletionLocked]
    EVAL -->|存在 OVERDUE| POL[WatchdogExtPolicy]
    POL -->|核心线程卡住| KILL[原逻辑 kill system_server]
    POL -->|全部是厂商 checker 且未超限| REC[落 dropbox 与计数]
    REC --> GUARD[外部守护进程重启业务进程]
    POL -->|记录次数超限| KILL
    KILL --> REBOOT[框架重启 或 崩溃循环真重启]
```

「外部守护进程」可以是 init 里的 native 服务或独立系统 App，它读 dropbox 计数后执行 `am force-stop` 或重启 DVR 进程——**决策权不在 Watchdog，因为 Watchdog 随时可能连自己都跑不动**。

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| Watchdog | 判定分支加一条 | 中 | 属性关闭走原逻辑 |
| 系统稳定性 | 真死锁时可能不重启 | 高 | 限次升级 + 只对厂商 checker 生效 |
| 可观测性 | 新增 dropbox tag | 低 | 独立 tag，不影响原 tag |
| 性能 | 仅超时路径执行 | 无 | 不在正常路径加锁 |
| 升级 | 属性残留 | 低 | 默认关闭，版本化 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.wd` | 0 | 总开关 |
| `persist.sys.ams.demo.wd_record_only` | 1 | 命中厂商 checker 时只记录 |
| `persist.sys.ams.demo.wd_checkers` | 空 | 厂商看护线程名，逗号分隔 |
| `persist.sys.ams.demo.wd_max_record` | 3 | 窗口内最多记录几次，超过则杀 |
| `persist.sys.ams.demo.wd_window_ms` | 600000 | 计数窗口 |

### 5.2 新增 `WatchdogExtPolicy.java`

放 `frameworks/base/services/core/java/com/android/server/WatchdogExtPolicy.java`，与 `Watchdog` 同包。

```java
// frameworks/base/services/core/java/com/android/server/WatchdogExtPolicy.java
package com.android.server;

import android.content.Context;
import android.os.DropBoxManager;
import android.os.SystemClock;
import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.Slog;

import java.util.List;

/**
 * 厂商定制：Watchdog 的分级处置策略。
 * 只做三件事：识别厂商 checker、落现场、限次升级；不改 AOSP 判定算法。
 */
final class WatchdogExtPolicy {
    static final String TAG = "WatchdogExt";
    private static final String DROPBOX_TAG = "vendor_watchdog";
    private static final String PROP_ENABLE = "persist.sys.ams.demo.wd";
    private static final String PROP_RECORD_ONLY = "persist.sys.ams.demo.wd_record_only";
    private static final String PROP_CHECKERS = "persist.sys.ams.demo.wd_checkers";
    private static final String PROP_MAX_RECORD = "persist.sys.ams.demo.wd_max_record";
    private static final String PROP_WINDOW = "persist.sys.ams.demo.wd_window_ms";

    private static volatile Context sContext;
    private static long sWindowStart;
    private static int sRecordCount;

    private WatchdogExtPolicy() {}

    static void init(Context context) {
        sContext = context;
    }

    static boolean enabled() {
        return sContext != null && SystemProperties.getBoolean(PROP_ENABLE, false);
    }

    /** 只有「所有 OVERDUE 的 checker 都是厂商名单里的线程」才允许只记录。 */
    static boolean shouldRecordOnly(List<Watchdog.HandlerChecker> blocked) {
        if (!enabled() || blocked.isEmpty()
                || !SystemProperties.getBoolean(PROP_RECORD_ONLY, true)) {
            return false;
        }
        String list = SystemProperties.get(PROP_CHECKERS, "");
        if (TextUtils.isEmpty(list)) {
            return false;
        }
        final String padded = "," + list.replace(" ", "") + ",";
        for (Watchdog.HandlerChecker hc : blocked) {
            if (!padded.contains("," + hc.getName() + ",")) {
                return false;   // 有 AOSP 核心线程，走原生 kill
            }
        }
        return currentCount() < SystemProperties.getInt(PROP_MAX_RECORD, 3);
    }

    /** 记录现场：只写 dropbox 与控制台，不取任何 AMS 锁。 */
    static void recordTimeout(List<Watchdog.HandlerChecker> blocked, String subject) {
        currentCount();
        sRecordCount++;
        StringBuilder sb = new StringBuilder(512);
        sb.append("time=").append(SystemClock.elapsedRealtime())
                .append(" subject=").append(subject)
                .append(" count=").append(sRecordCount).append('\n');
        for (Watchdog.HandlerChecker hc : blocked) {
            sb.append("checker=").append(hc.getName())
                    .append(" thread=").append(hc.getThread().getName())
                    .append(" state=").append(hc.getCompletionStateLocked()).append('\n');
        }
        Slog.w(TAG, "record only, not killing: " + sb);
        try {
            DropBoxManager dbox = sContext.getSystemService(DropBoxManager.class);
            if (dbox != null && dbox.isTagEnabled(DROPBOX_TAG)) {
                dbox.addText(DROPBOX_TAG, sb.toString());
            }
        } catch (Throwable t) {
            Slog.e(TAG, "dropbox write failed", t);
        }
    }

    static String dumpState() {
        return "WatchdogExt enabled=" + enabled() + " records=" + sRecordCount
                + " checkers=" + SystemProperties.get(PROP_CHECKERS, "");
    }

    private static int currentCount() {
        long now = SystemClock.elapsedRealtime();
        long window = SystemProperties.getInt(PROP_WINDOW, 600000);
        if (sWindowStart == 0 || now - sWindowStart > window) {
            sWindowStart = now;
            sRecordCount = 0;
        }
        return sRecordCount;
    }
}
```

### 5.3 `Watchdog.java` 三处补丁

```diff
--- a/frameworks/base/services/core/java/com/android/server/Watchdog.java
+++ b/frameworks/base/services/core/java/com/android/server/Watchdog.java
@@ init 行 483 @@
     public void init(Context context, ActivityManagerService activity) {
         mActivity = activity;
+        WatchdogExtPolicy.init(context);
         context.registerReceiver(new RebootRequestReceiver(),

@@ run 行 892 @@
             } else if (!allowRestart) {
                 Slog.w(TAG, "Restart not allowed: Watchdog is *not* killing the system process");
+            } else if (!mSfHang && WatchdogExtPolicy.shouldRecordOnly(blockedCheckers)) {
+                // 厂商定制：全部是厂商 checker 且未超限，只抓现场不杀
+                WatchdogExtPolicy.recordTimeout(blockedCheckers, subject);
             } else {
                 Slog.w(TAG, "*** WATCHDOG KILLING SYSTEM PROCESS: " + subject);

@@ dump 行 1125 @@
     public void dump(@NonNull PrintWriter pw, @Nullable String[] args) {
         pw.print("WatchdogTimeoutMillis=");
         pw.println(mWatchdogTimeoutMillis);
+        pw.println(WatchdogExtPolicy.dumpState());
     }
```

三个约束必须遵守：

1. **必须在 `!mSfHang` 前提下**，否则 SF 支路会被误判成厂商线程。
2. 分支只加在既有的 if/else 链末尾，**不改变 AOSP 任何判定**。
3. `recordTimeout` 里只有 dropbox 与日志，**不取 AMS 锁、不做业务**——此时系统可能已经死锁。

### 5.4 关键服务独立看护

```java
// frameworks/base/services/core/java/com/android/server/VendorCriticalWatch.java
package com.android.server;

import android.os.Handler;
import android.os.HandlerThread;
import android.os.Process;
import android.os.SystemClock;
import android.util.Slog;

/** DVR 关键队列看护：把业务串行队列挂到独立线程，纳入 Watchdog。 */
public final class VendorCriticalWatch implements Runnable {
    private static final String TAG = "DvrCritical";
    private static final long TIMEOUT_MS = 20_000L;
    private final Handler mHandler;
    private final Object mBizLock = new Object();

    public VendorCriticalWatch() {
        HandlerThread t = new HandlerThread("dvr-critical", Process.THREAD_PRIORITY_DEFAULT);
        t.start();
        mHandler = new Handler(t.getLooper());
        // 行 604：唯一支持按服务定制超时的入口；checker 名即线程名 dvr-critical
        Watchdog.getInstance().addThread(mHandler, TIMEOUT_MS);
        mHandler.post(this);
    }

    @Override
    public void run() {
        long begin = SystemClock.uptimeMillis();
        synchronized (mBizLock) {
            // 真正的水印/写盘工作放在这里；一旦卡住，checker 就会 OVERDUE
        }
        long cost = SystemClock.uptimeMillis() - begin;
        if (cost > 2000) {
            Slog.w(TAG, "critical work slow: " + cost + "ms");
        }
        mHandler.postDelayed(this, 2000);
    }
}
```

设计要点：**看护的是「自己线程的队列是否被及时处理」**，因为 `addThread` 检测的正是目标 Handler 能否按时执行。把 DVR 的写盘/水印工作放进同一个 handler，一旦 IO 或 binder 卡住，`dvr-critical` 就会在 10s 半程、20s 全超时被标记。属性 `wd_checkers` 配置为 `dvr-critical` 即可命中 5.2 的策略。

### 5.5 逐段说明与处置决策

1. **`init` 段**：只存 Context，供 dropbox 使用；不读属性、不注册任何东西，保证开机零成本。
2. **`shouldRecordOnly` 段**：四个条件全部满足才记录——总开关开、允许记录、名单非空、**所有** OVERDUE 都是厂商 checker，且未超限。任一 AOSP 线程在列则立刻回落到原生 kill，这是「安全兜底」。
3. **`recordTimeout` 段**：只拼字符串 + 写 dropbox，异常全吞。此时 AMS 锁可能被持有，任何取锁操作都可能让 Watchdog 自己卡死。
4. **`dump` 段**：把计数暴露到 `system_server_dumper`，便于 `dumpsys` 排查。
5. **`VendorCriticalWatch`**：`addThread` 的 checker 名等于线程名，所以名单里写 `dvr-critical` 而不是类名。

处置决策（可照抄成运维规则）：

```text
if 存在 AOSP 核心 checker OVERDUE      -> 立即 kill，走原生重启
else if 记录次数 < max_record          -> 只记录 + 通知外部守护
else                                   -> kill，避免半死状态长期存在
```

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/WatchdogExtPolicy.java` | 新增 | 分级处置策略 |
| `.../server/VendorCriticalWatch.java` | 新增 | 关键服务看护样例 |
| `.../server/Watchdog.java` | 修改 | 三处补丁 |

```bash
source build/envsetup.sh
lunch aosp-userdebug
m services -j16
adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot
```

SELinux：`system_server` 写 dropbox 需要 `dropbox` 相关权限（原生已有）；读 `persist.sys.ams.demo.*` 需要 `get_prop`。

```bash
adb shell getprop persist.sys.ams.demo.wd
adb logcat -b all | grep avc | grep ams.demo
```

---

## 七、验证方法

### 7.1 先看基线状态

```bash
adb shell dumpsys system_server_dumper --list | grep -i watchdog
adb shell dumpsys system_server_dumper --name com.android.server.Watchdog
```

本基线的 `dump` 只输出 `WatchdogTimeoutMillis`（`Watchdog.java` 行 1125-1128），打完补丁后会多一行 `WatchdogExt ...`。注意**没有 `dumpsys watchdog` 这个服务**，Watchdog 由 `SystemServer` 行 1100 注册进 `system_server_dumper`。

### 7.2 制造一次超时

```bash
adb shell am hang          # 持有 AMS 锁，60s 后触发
adb logcat -s Watchdog     # 观察 WAITED_HALF 与 KILLING
```

`am hang` 走 `ActivityManagerService.hang`（行 8001），需要 `SET_ACTIVITY_WATCHER`（行 8002），并会把 `allowRestart` 设为参数值（行 8025）。**不要加 `--allow-restart` 以外的参数**，否则默认不重启，看起来像「没触发」。

`debug.trigger.watchdog` 这条路在本基线不可用：`maybeTriggerWatchdog`（行 18716）要求 `Watchdog.DEBUG` 为真，而行 91 把它写死为 `false`。

### 7.3 验证「只记录不杀」

```bash
adb shell setprop persist.sys.ams.demo.wd 1
adb shell setprop persist.sys.ams.demo.wd_checkers "dvr-critical"
adb shell setprop persist.sys.ams.demo.wd_max_record 3
adb logcat -s WatchdogExt
adb shell dumpsys dropbox --print vendor_watchdog | head -40
```

预期：日志出现 `record only, not killing`，dropbox 有 `vendor_watchdog` 条目，且**系统没有重启**（`adb shell uptime` 连续）。

### 7.4 验证限次升级

把 `wd_max_record` 改成 0，再触发一次：应回落到原生 `*** WATCHDOG KILLING SYSTEM PROCESS`，随后 `system_server` 重启。这是「只记录不杀」必须有的兜底。

### 7.5 数据口径

- 触发次数：`adb logcat -b events -d | grep 2802`（`watchdog` 事件，定义在 `am/EventLogTags.logtags` 行 101）。
- 现场完整性：`dumpsys dropbox --print system_server_watchdog` 是否包含 `Blocked in monitor` 与 `Blocked in handler`（`Watchdog.java` 行 331-337）。
- 是否真重启：`adb shell getprop ro.boottime.zygote` 变化即框架重启；`Last reboot reason` 变化才是整机重启。
- 记录计数：`dumpsys system_server_dumper --name com.android.server.Watchdog | grep WatchdogExt`。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 看不到 `WatchdogExt` 日志 | 属性未生效 / 未命中名单 | `getprop \| grep ams.demo` | 核对开关与线程名 |
| 命中名单仍被杀 | 名单里混入 AOSP 线程 | 看 `subject` 里的 checker 名 | 只保留厂商线程名 |
| 只记录后系统卡死不动 | 半死状态无人处置 | `uptime`、`dumpsys activity` | 配外部守护；降低 `max_record` |
| dropbox 无 `vendor_watchdog` | tag 未启用 / 写入异常 | `dumpsys dropbox --print`、`logcat -s WatchdogExt` | 检查 `isTagEnabled` 与异常日志 |
| `am hang` 无反应 | 权限不足或未持锁 | `logcat -s ActivityManager` | 用 `adb root`，确认 `hang` 返回 |
| 改超时不生效 | 低于 30s 被夹 | `dumpsys system_server_dumper` | 设 ≥ 31000ms |
| 误报多 | monitor 里做了 IO | 看 `Blocked in monitor` 的类 | 改成只取锁 |
| 开机变慢 | 新 checker 在开机期频繁调度 | `boot_progress_enable_screen` | 延迟注册或提高超时 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 真死锁不重启 | 高 | 系统长期半死 | 限次升级 + 外部守护 |
| 名单配置错误 | 高 | 核心线程被误判为厂商 | 名单白名单化，代码内二次校验 |
| 记录时二次卡死 | 中 | 记录路径取锁 | 只写 dropbox，不取 AMS 锁 |
| dropbox 膨胀 | 低 | 频繁记录 | 限次 + 窗口 |
| 误报 | 中 | 慢操作被当死锁 | 调整 checker 超时与业务阈值 |
| 升级残留 | 低 | 属性跨 OTA | 默认关闭，版本化 |

回退：

```bash
adb shell setprop persist.sys.ams.demo.wd 0
adb reboot
adb shell dumpsys system_server_dumper --name com.android.server.Watchdog
```

属性为 0 时 `shouldRecordOnly` 第一行就返回 false，Watchdog 行为与原生完全一致。

---

## 十、延伸问答

### Q1：Watchdog 的超时到底是 30s 还是 60s？

**考点**：是否读过 `run` 与 `getCompletionStateLocked`。

- `DEFAULT_TIMEOUT` 是 60s（`Watchdog.java` 行 99），可以通过 `Settings.Global.WATCHDOG_TIMEOUT_MILLIS` 调整（行 515、531）。
- 30s 来自 `checkIntervalMillis = watchdogTimeoutMillis / 2`（行 762），是「半程快照」的时间点：只 dump、写 `pre_watchdog`，不杀。
- 真正判死与 kill 在 `OVERDUE` 分支（行 842-848、894-921）。

**加分项**：`updateWatchdogTimeout` 会把小于等于 30000ms 的值夹到 30001ms（行 542-544），因为要大于 `ZygoteConnectionConstants.WRAPPED_PID_TIMEOUT_MILLIS`（30s）。

### Q2：Watchdog 超时后系统发生了什么？为什么用户看到的是重启？

**考点**：处置链路。

- 先 `dumpStackTraces`（行 973）+ `sleep(5000)`，再异步写 dropbox（行 993-1008）。
- 未被豁免时 `Process.killProcess(Process.myPid())`（行 919）+ `System.exit(10)`（行 921）。
- system_server 死亡导致 init 重启 zygote，**框架重启**，所有应用一起退出；若短时间内重复触发，`breakCrashLoop`（行 1115-1121）走 sysrq `c`，变成内核 panic 的真重启。

**加分项**：MTK 的 SF 支路只杀 `surfaceflinger`（行 915），连续超过 3 次才 `rebootSystem`（行 905-907），这是厂商对「SF 卡死」的定点处置。

### Q3：把超时从 60s 调到 120s 有什么问题？

**考点**：权衡意识。

- 阈值抬高后，真正的死锁要多等一倍时间才恢复，用户感知的「死机」时长同步翻倍。
- 它不改变「杀整机」这个结果，只改变时间点，属于把问题往后推。
- 正确做法是定点豁免：像 PMS 那样给已知慢操作单独设 15 分钟（`PackageManagerService.java` 行 482、1913），而不是全局调大。

**加分项**：全局调大还会让 `pre_watchdog` 的半程快照变晚，故障现场的时间分辨率下降。

### Q4：多加几个 monitor 有什么风险？

**考点**：是否理解 fg 线程模型。

- 所有 monitor 在 fg 线程上串行执行（`HandlerChecker.run` 行 347-360），任何一个慢都会拖慢后面的检查。
- 在 `monitor()` 里做 IO 或取第二把锁，会自己制造死锁或误报；AOSP 的写法一律是 `synchronized (lock) { }`（AMS 行 16386、WMS 行 7154、PWM 行 4358）。
- 正确做法是把业务队列挂到独立 HandlerThread，用 `addThread(handler, timeout)`（行 604）看护。

**加分项**：`scheduleCheckLocked` 对「无 monitor 且队列 polling」的 looper 直接判 COMPLETED（行 291-297），所以空 checker 几乎零成本，重量级 monitor 才是风险源。

### Q5：为什么「只记录不杀」必须配升级策略？

**考点**：可用性 vs 正确性。

- 只记录后系统可能处于「UI 不响应但没重启」的半死状态，用户无法自救，体验比快速重启更差。
- 因此要有窗口计数与上限（本 Demo 的 `wd_max_record`）：超过上限回落到原生 kill，保证最终能恢复。
- 还要有外部守护进程消费 dropbox，重启具体业务进程，做到「谁的锅谁负责」。

**加分项**：AOSP 已提供 `setAllowRestart(false)`（行 585），但它是全局且一次性的；按 checker 粒度区分才是车机需要的形态。

---

> **与其它文档的衔接**：ANR 与卡死判定见 `demos/03_anr`；开机阶段监控见 `demos/01_boot_opt`；进程被杀与恢复见 `demos/05_process_keepalive`；Watchdog 基础机制见 `ams/08`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
