# AMS Demo 05：进程保活（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13` 案例 5 ｜ 机制基础：`ams/07`、`ams/09`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`services/core/java/com/android/server/am/ProcessList.java`、`CachedAppOptimizer.java`、`OomAdjuster.java`、`ActiveServices.java`、`ActivityManagerService.java`、`services/core/java/com/android/server/wm/BackgroundLaunchProcessController.java`、`apex/jobscheduler/service/java/com/android/server/usage/AppStandbyController.java`、`system/memory/lmkd/lmkd.cpp`
> 一句话摘要：Android 13 的保活不是“让进程不死”，而是**在 oom_adj、冻结、FGS、BAL、standby 五道闸门里，让关键进程始终处于“系统愿意为它付内存”的那一档**。

---

## 一、场景与需求

### 1.1 手机视角：消息、导航、录音

用户期望：微信在后台 10 分钟仍能收消息；导航退到后台后继续播报；录音笔锁屏后继续录。系统期望：这些能力必须**可解释、可关闭、可审计**，不能靠“互相拉起”拖垮续航。Android 13 的态度很明确：**允许你声明前台服务，但不允许你偷偷常驻**。

### 1.2 车机 / DVR 视角：熄火后仍要录

车机的要求比手机更硬：熄火后 DVR 还要录 10 到 30 分钟，期间进程不能被 LMKD 杀；倒车、碰撞告警必须秒级响应，进程不能被冻结；行车记录仪属于车辆资产，**不随驾驶员账号切换而停止**；4G 远控模块要长连接，但整车静态电流预算只有几十 mA。

这些都不是普通第三方 App 能拿到的能力，必须走**系统签名 + 白名单 + persistent** 的厂商通道。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 后台被秒杀 | 退出 1 分钟进程就没了 | cached adj 900 以上，LMKD 优先回收 |
| 前台服务被拒 | `startForegroundService` 抛异常 | 后台启动 FGS 被 `mAllowStartForeground=DENIED` |
| 刚拉起就被冻结 | 进程在但 CPU 不跑 | `CachedAppOptimizer` 进入 cached 后冻结 |
| 1 像素失效 | 桌面小窗被系统拦截 | BAL 禁止后台启动 Activity |
| 双进程互相拉起失效 | 两个进程一起被杀 | 同 uid 同 adj，回收时成对 |
| 白名单不生效 | 加了包名仍被杀 | 只改了应用 op，没改 AMS maxAdj |
| 车机切换用户后录像停 | 录像进程消失 | 进程归属被停用户，`forceStopUser` 全杀 |

### 1.4 可量化验收指标

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 后台存活时长 | ≥ 30 分钟 | `am kill` 后不主动操作，每 5 分钟查 `/proc/<pid>` |
| 关键进程 adj | ≤ 200 | `dumpsys activity oom` 的 `curAdj` |
| 冻结次数 | 关键进程 0 次 | `dumpsys activity processes` 的 frozen 字段 |
| FGS 拒绝率 | 0 | `logcat` 中 `startForegroundService not allowed` 计数 |
| 内存增量 | ≤ 30MB | `dumpsys meminfo <pkg>` 的 PSS |
| 待机电流增量 | ≤ 8mA | 灭屏 8 小时电量差反算 |
| 冷启动恢复 | ≤ 2s | 被杀后收到事件到服务可用 |
| 切换用户连续性 | 10 次切换 0 中断 | DVR 文件帧号连续性 |

### 1.5 一句话结论

**在 A13，保活的本质是“争取一个更小的 adj 数字”，不是“躲过系统检测”。** adj 越小，LMKD 越晚杀你；而 adj 由组件状态决定，不由你喊口号决定。

---

## 二、AOSP 原生实现全景

### 2.1 分层
```mermaid
graph TD
    APP[应用进程] --> AMS[ActivityManagerService]
    AMS --> AS[ActiveServices 前台服务限制]
    AMS --> PL[ProcessList oom_adj 与 minfree]
    AMS --> OA[OomAdjuster 计算 adj]
    AMS --> CAO[CachedAppOptimizer 冻结与压缩]
    AMS --> BAL[BackgroundLaunchProcessController 后台启动限制]
    AMS --> SB[AppStandbyController 应用待机分桶]
    PL --> LMKD[lmkd 用户态守护]
    LMKD --> KERNEL[内核 OOM 与 PSI]
    CAO --> KERNEL
```

关键认知：**AMS 只负责“给进程定级”，杀不杀由 lmkd 结合内存压力决定**。所以“改 adj”与“改 minfree”是两条不同的杠杆，详见 Demo 06。

### 2.2 oom_adj 等级：ProcessList 的真实常量

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 198-230
    public static final int CACHED_APP_MAX_ADJ = 999;
    public static final int CACHED_APP_MIN_ADJ = 900;

    // This is the oom_adj level that we allow to die first. This cannot be equal to
    // CACHED_APP_MAX_ADJ unless processes are actively being assigned an oom_score_adj of
    // CACHED_APP_MAX_ADJ.
    public static final int CACHED_APP_LMK_FIRST_ADJ = 950;

    // Number of levels we have available for different service connection group importance
    // levels.
    static final int CACHED_APP_IMPORTANCE_LEVELS = 5;

    // The B list of SERVICE_ADJ -- these are the old and decrepit
    // services that aren't as shiny and interesting as the ones in the A list.
    public static final int SERVICE_B_ADJ = 800;

    // This is the process of the previous application that the user was in.
    // This process is kept above other things, because it is very common to
    // switch back to the previous app.  This is important both for recent
    // task switch (toggling between the two top recent apps) as well as normal
    // UI flow such as clicking on a URI in the e-mail app to view in the browser,
    // and then pressing back to return to e-mail.
    public static final int PREVIOUS_APP_ADJ = 700;

    // This is a process holding the home application -- we want to try
    // avoiding killing it, even if it would normally be in the background,
    // because the user interacts with it so much.
    public static final int HOME_APP_ADJ = 600;

    // This is a process holding an application service -- killing it will not
    // have much of an impact as far as the user is concerned.
    public static final int SERVICE_ADJ = 500;
```

继续向下（行 232-274）：

| 常量 | 数值 | 含义 | 典型场景 |
|---|---|---|---|
| `PERCEPTIBLE_APP_ADJ` | 200 | 可感知 | 后台音乐、FGS |
| `VISIBLE_APP_ADJ` | 100 | 可见 | 分屏、被遮挡但仍可见 |
| `PERCEPTIBLE_RECENT_FOREGROUND_APP_ADJ` | 50 | 刚从 TOP 转 FGS | 短时宽限 |
| `FOREGROUND_APP_ADJ` | 0 | 前台 | 当前交互 |
| `PERSISTENT_SERVICE_ADJ` | -700 | 系统绑定服务 | 关键系统服务 |
| `PERSISTENT_PROC_ADJ` | -800 | persistent 进程 | `android:persistent` |
| `SYSTEM_ADJ` | -900 | system_server | 不可杀 |

三条重要结论：

1. **900 是 cached 的门槛**。`CachedAppOptimizer` 的压缩下限与冻结判定都用 `CACHED_APP_MIN_ADJ`（行 124、1661），一旦进入 900 以上，进程既可能被冻结，也可能被 LMKD 回收。
2. **FGS 的 adj 不是 0，而是 200 左右**。它比 cached 安全，但绝非“不死”；在 critical stall 下 lmkd 会把 `min_score_adj` 降到 0（`lmkd.cpp` 行 2870），连可感知应用都可能被杀。
3. **`maxAdj` 是唯一的“下限保护”**。AMS 给 persistent 进程设 `setMaxAdj(PERSISTENT_PROC_ADJ)`（`ActivityManagerService.java` 行 6916、`ProcessList.java` 行 3028），adj 就不会高于 -800。

### 2.3 cached 与 empty：两条回收线

| 回收线 | 触发者 | 依据 | 结果 |
|---|---|---|---|
| 数量上限 | AMS `ActivityManagerConstants` | `MAX_CACHED_PROCESSES` 默认 32，`computeEmptyProcessLimit` 返回一半 | 超过上限主动杀 empty |
| 内存压力 | lmkd | `minfree` 与 PSI | 按 adj 从大到小杀 |
| 冻结 | `CachedAppOptimizer` | adj ≥ 900 且未豁免 | 进程冻结，CPU 不跑 |
| 压缩 | `CachedAppOptimizer` | 进入 cached 或 home/prev 切换 | 压缩堆，降低 RSS |

`ProcessList.computeEmptyProcessLimit`（行 992-994）只有一句 `totalProcessLimit/2`，`ActivityManagerConstants` 行 1134-1136 复制了同样实现。默认 32 个 cached，其中 16 个是 empty；`CUR_TRIM_EMPTY_PROCESSES` 又取一半（行 752），用于决定何时开始 trim。所以“保活”不能只看 minfree：**empty 进程数量超限时，AMS 会主动杀，不需要等内存压力**。

### 2.4 CachedAppOptimizer：冻结比杀更常见

```java
// frameworks/base/services/core/java/com/android/server/am/CachedAppOptimizer.java 行 1226-1244
    @GuardedBy({"mService", "mProcLock"})
    void onOomAdjustChanged(int oldAdj, int newAdj, ProcessRecord app) {
        // Cancel any currently executing compactions
        // if the process moved out of cached state
        if (DefaultProcessDependencies.mPidCompacting == app.mPid && newAdj < oldAdj
                && newAdj < ProcessList.CACHED_APP_MIN_ADJ) {
            cancelCompaction();
        }

        if (oldAdj <= ProcessList.PERCEPTIBLE_APP_ADJ
                && (newAdj == ProcessList.PREVIOUS_APP_ADJ || newAdj == ProcessList.HOME_APP_ADJ)) {
            // Perform a minor compaction when a perceptible app becomes the prev/home app
            compactAppSome(app, false);
        } else if (oldAdj < ProcessList.CACHED_APP_MIN_ADJ
                && newAdj >= ProcessList.CACHED_APP_MIN_ADJ
                && newAdj <= ProcessList.CACHED_APP_MAX_ADJ) {
            // Perform a major compaction when any app enters cached
            compactAppFull(app, false);
        }
    }
```

这段说明两件事：

- **进入 cached 的瞬间会做 full compaction**，不是“等你闲下来”。
- **从 cached 回到前台会取消压缩**，避免卡顿。

冻结在 `freezeProcess`（行 1649-1685）：

```java
// frameworks/base/services/core/java/com/android/server/am/CachedAppOptimizer.java 行 1649-1680
        private void freezeProcess(final ProcessRecord proc) {
            int pid = proc.getPid(); // Unlocked intentionally
            final String name = proc.processName;
            final long unfrozenDuration;
            final boolean frozen;
            final ProcessCachedOptimizerRecord opt = proc.mOptRecord;

            opt.setPendingFreeze(false);

            synchronized (mProcLock) {
                pid = proc.getPid();
                if (proc.mState.getCurAdj() < ProcessList.CACHED_APP_MIN_ADJ
                        || opt.shouldNotFreeze()) {
                    if (DEBUG_FREEZER) {
                        Slog.d(TAG_AM, "Skipping freeze for process " + pid
                                + " " + name + " curAdj = " + proc.mState.getCurAdj()
                                + ", shouldNotFreeze = " + opt.shouldNotFreeze());
                    }
                    return;
                }

                if (mFreezerOverride) {
                    opt.setFreezerOverride(true);
                    Slog.d(TAG_AM, "Skipping freeze for process " + pid
                            + " " + name + " curAdj = " + proc.mState.getCurAdj()
                            + "(override)");
                    return;
                }

                if (pid == 0 || opt.isFrozen()) {
                    // Already frozen or not a real process, either one being
                    // launched or one being killed
                    return;
                }

                Slog.d(TAG_AM, "freezing " + pid + " " + name);

                // Freeze binder interface before the process, to flush any
                // transactions that might be pending.
```

三个硬条件：**adj ≥ 900**、**`shouldNotFreeze()` 为 false**、**没有 freezer override**。厂商保活如果只把进程“留着”但没把 adj 拉下来，进程会被冻住——看起来活着，实际收不到消息。

| 维度 | 冻结 | 压缩 |
|---|---|---|
| 触发 | adj ≥ 900 | 进入 cached 或 home/prev |
| 效果 | CPU 停跑、binder 事务挂起 | 堆压缩、RSS 下降 |
| 恢复 | 有事务或被唤醒时解冻 | 不可逆，需要重新分配 |
| 对保活影响 | 消息延迟、心跳超时 | 短暂卡顿 |

### 2.5 FGS 限制：后台不能随便起前台服务

```java
// frameworks/base/services/core/java/com/android/server/am/ActiveServices.java 行 744-756
            if (r.mAllowStartForeground == REASON_DENIED && isBgFgsRestrictionEnabled(r)) {
                String msg = "startForegroundService() not allowed due to "
                        + "mAllowStartForeground false: service "
                        + r.shortInstanceName;
                Slog.w(TAG, msg);
                showFgsBgRestrictedNotificationLocked(r);
                logFGSStateChangeLocked(r,
                        FrameworkStatsLog.FOREGROUND_SERVICE_STATE_CHANGED__STATE__DENIED,
                        0, FGS_STOP_REASON_UNKNOWN);
                if (CompatChanges.isChangeEnabled(FGS_START_EXCEPTION_CHANGE_ID, callingUid)) {
                    throw new ForegroundServiceStartNotAllowedException(msg);
                }
                return null;
            }
```

这段是 A13 保活失败最常见的一条日志。判定来源在 `setFgsRestrictionLocked`（行 6423-6441）：

- 只有 `mAllowStartForeground` 被置为允许，才会放行；
- 允许与否由 `shouldAllowFgsWhileInUsePermissionLocked` 与 `shouldAllowFgsStartForegroundWithBindingCheckLocked` 决定；
- `isBgFgsRestrictionEnabled`（行 6895-6902）还叠加 `mFlagFgsStartRestrictionEnabled` 与 targetSdk 兼容性开关。

结论：**后台进程想靠 `startForegroundService` 续命，必须满足“有可见 Activity、有前台绑定、有临时白名单、或系统豁免”之一**。

### 2.6 BAL：1 像素 Activity 为什么会失效

```java
// frameworks/base/services/core/java/com/android/server/wm/BackgroundLaunchProcessController.java 行 112-135 节选
        // 省略每个分支里的 DEBUG_ACTIVITY_STARTS 日志
        // Allow if the caller has an activity in any foreground task.
        if (hasActivityInVisibleTask
                && (appSwitchState == APP_SWITCH_ALLOW || appSwitchState == APP_SWITCH_FG_ONLY)) {
            return true;
        }
        // Allow if the caller is bound by a UID that's currently foreground.
        if (isBoundByForegroundUid()) {
            return true;
        }
        // Allow if the flag was explicitly set.
        if (isBackgroundStartAllowedByToken(uid, packageName, isCheckingForFgsStart)) {
            return true;
        }
        // ... 后续仍有调用方权限与 appSwitch 状态校验
```

入口是 `areBackgroundActivityStartsAllowed`（行 76）。1 像素 Activity 的本质是“后台进程启动一个不可见 Activity 来抬高 adj”，A13 直接在这层拦住：没有可见任务、没有前台绑定、没有 token，就不允许启动。

即使侥幸启动，1 像素窗口也不是 `VISIBLE`，adj 仍然会回到 cached；**这条路在 A13 已经不具备工程价值**。

### 2.7 AppStandby：不杀你，但限制你

`AppStandbyController` 位于 `frameworks/base/apex/jobscheduler/service/java/com/android/server/usage/AppStandbyController.java`，桶顺序在行 208-212：

| 桶 | 含义 | 对保活的影响 |
|---|---|---|
| `ACTIVE` | 正在使用 | job/alarm 基本不受限 |
| `WORKING_SET` | 近期使用 | 轻度限制 |
| `FREQUENT` | 常用 | 明显限制 |
| `RARE` | 少用 | 严格限制 |
| `RESTRICTED` | 受限 | 几乎只能被动响应 |

`getAppStandbyBucket` 在行 1554-1562，最终读 `AppIdleHistory` 的历史桶。它不会直接杀进程，但会限制 JobScheduler、Alarm、网络；**很多“保活失效”其实是 standby 把唤醒通道掐了**。

### 2.8 后台限制总表

| 闸门 | 判定点 | 源码依据 | 失败表现 |
|---|---|---|---|
| 后台 op | `OP_RUN_ANY_IN_BACKGROUND` | `ActivityManagerService.isBackgroundRestrictedNoCheck` 行 6805-6810 | FGS 受限、广播收不到 |
| FGS 启动 | `mAllowStartForeground` | `ActiveServices.java` 行 744-756 | 抛 `ForegroundServiceStartNotAllowedException` |
| 后台 Activity | `areBackgroundActivityStartsAllowed` | `BackgroundLaunchProcessController.java` 行 76 | 启动被静默拦截 |
| 冻结 | adj ≥ 900 | `CachedAppOptimizer.java` 行 1661 | 进程在但不跑 |
| 杀进程 | minfree 与 PSI | `lmkd.cpp` 行 2874 | 进程消失 |
| 待机分桶 | bucket | `AppStandbyController.java` 行 1554 | 任务/闹钟延迟 |

### 2.9 FGS 被拒的时序

```mermaid
sequenceDiagram
    participant APP as 后台应用
    participant AS as ActiveServices
    participant SR as ServiceRecord
    participant AMS as ActivityManagerService

    APP->>AS: startForegroundService
    AS->>SR: setFgsRestrictionLocked
    SR->>SR: mAllowStartForeground 初始为 DENIED
    AS->>AS: shouldAllowFgsWhileInUsePermissionLocked
    AS->>AS: shouldAllowFgsStartForegroundWithBindingCheckLocked
    alt 无可见 Activity 且无绑定且无白名单
        AS->>SR: 保持 DENIED
        AS-->>APP: 抛 ForegroundServiceStartNotAllowedException
        AS->>AMS: 记录 DENIED 与通知
    else 有豁免
        AS->>SR: 置为允许原因码
        AS-->>APP: 允许 startForeground
    end
```

### 2.10 从 cached 到被杀

```mermaid
stateDiagram-v2
    [*] --> FOREGROUND
    FOREGROUND --> SERVICE: 退到后台但有服务
    SERVICE --> CACHED: 服务结束且无可见组件
    CACHED --> FROZEN: adj 达到 900
    FROZEN --> CACHED: 收到事务或唤醒
    CACHED --> KILLED: lmkd 选择该 adj
    FROZEN --> KILLED: 内存临界且被选中
    KILLED --> [*]
```

### 2.11 A13 已失效的常见手段

| 手段 | 为什么失效 | 源码依据 | 结论 |
|---|---|---|---|
| 1 像素 Activity | 后台启动 Activity 被 BAL 拦截 | `BackgroundLaunchProcessController.java` 行 76、112-135 | 不可用 |
| 播放无声音频 | 仍需 FGS 且受后台 FGS 限制，通知暴露 | `ActiveServices.java` 行 744-756 | 不可靠，音频策略需核实 |
| 双进程守护 | 同 uid，两个进程同为 cached，回收时成对 | `ProcessList` 按 uid 建 ProcessRecord，lmkd 按 adj 杀 | 无效 |
| 互相拉起 | 后台启动受限，且会被判定恶意 | `BackgroundLaunchProcessController` 行 76 | 无效且违规 |
| 定时 Job 唤醒 | standby 分桶限制配额 | `AppStandbyController.java` 行 1554 | 只能降频 |
| `START_STICKY` 硬扛 | 重启仍受 FGS 与 standby 约束，force-stop 后不重启 | `ActiveServices` 与 AMS 停止状态 | 只能兜底 |
| native 守护进程 | 不属于 AMS，受 init/SELinux 与看门狗约束 | 边界外 | 需系统集成 |

### 2.12 合规常驻四件套

1. **前台服务**：有真实业务、有通知、有正确类型。
2. **系统白名单**：`ActivityManagerService.backgroundAllowlistUid`（行 6812）只允许 system uid 调用；FGS 启动白名单判定在 `isAllowlistedForFgsStartLOSP`（行 6270）。
3. **persistent 系统应用**：`PERSISTENT_MASK` 命中时 `setMaxAdj(PERSISTENT_PROC_ADJ)`（`ActivityManagerService.java` 行 6916）。
4. **厂商签名权限**：自定义 signature 权限，服务导出时校验调用方 uid。

四者关系：签名决定“谁有资格”，白名单决定“谁被放行”，FGS 把 adj 降到 200 左右，persistent 把 adj 锁到 -800。少任何一环，都只能做到“晚死”，做不到“稳定存活”。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 自定义 adj 下限 | `ProcessList.java` 行 3028、`AMS` 行 6916 | `setMaxAdj` |
| 冻结/解冻 cached 进程 | `CachedAppOptimizer.java` 行 1649 | 系统自动 |
| 限制后台 FGS | `ActiveServices.java` 行 744 | 可被白名单豁免 |
| 限制后台 Activity | `BackgroundLaunchProcessController.java` 行 76 | 可被 token 豁免 |
| 按 uid 全量杀 | `UserController.forceStopUser` 行 1288 | 切换用户时 |
| persistent 进程保护 | `AMS` 行 6916 | 仅系统应用 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 让第三方 App 永久不死 | 没有白名单就没有 maxAdj 保护 | `ProcessList` 默认 adj 由组件决定 |
| 绕过 FGS 通知 | `startForeground` 必须带通知 | `ActiveServices` 行 744 起 |
| 阻止 critical stall 被杀 | `min_score_adj` 可降到 0 | `lmkd.cpp` 行 2870 |
| 让被冻结进程实时收消息 | 冻结即停 CPU | `CachedAppOptimizer` 行 1661 |
| 跨用户保留业务进程 | stop 用户按 uid 全杀 | `UserController` 行 1288 |
| 用 native 进程替应用保活 | 进程模型与权限模型不同 | AMS 边界外 |

### 3.3 为什么边界在这里

Android 的资源模型是“**谁在前台谁优先**”。如果允许任意应用通过声明常驻，内存与功耗会迅速失控；所以系统把“常驻”做成特权：persistent 需要系统签名，白名单需要 system uid，FGS 需要真实业务与通知。

车机要突破这个边界，正确姿势不是“找漏洞”，而是“**把关键服务变成系统服务**”：独立进程、系统签名、persistent、白名单，四者齐全。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：保活强度

| 方案 | 做法 | 强度 | 风险 | 适用 |
|---|---|---|---|---|
| A. 纯应用 FGS | 前台服务 + 通知 | 中 | 后台起不来、被冻结 | 普通 App |
| B. 白名单 + maxAdj | AMS 给指定包设下限 | 高 | 误配导致不可杀 | 车机关键服务 |
| C. persistent 系统应用 | `android:persistent=true` | 极高 | 内存常驻、崩溃重启循环 | 系统核心 |
| D. 双进程 / native | 多进程或守护进程 | 低到中 | 违规、维护成本高 | 不推荐 |

### 4.2 方案对比二：白名单实现位置

| 位置 | 改动 | 覆盖面 | 风险 |
|---|---|---|---|
| `ActiveServices.isBgFgsRestrictionEnabled` | 豁免 FGS 限制 | 只影响 FGS 启动 | 低 |
| `ProcessList.newProcessRecordLocked` | 设置 `maxAdj` | 影响该进程全生命周期 | 中 |
| `ActivityManagerService.backgroundAllowlistUid` | 复用系统白名单 | 影响后台 op | 中 |
| `OomAdjuster` | 改 adj 计算 | 影响所有进程 | 高 |

选 **B + 第一项组合**：先让 FGS 起得来，再给进程 adj 下限。两处都按包名白名单，属性可关。

### 4.3 选定架构

```mermaid
graph TD
    SVC[VendorKeepAliveService] --> FGS[startForeground 带通知]
    FGS --> AS[ActiveServices 豁免判定]
    AS --> POL[KeepAlivePolicy 包名与签名]
    POL -->|允许| PASS[放行 FGS]
    PASS --> PL[ProcessList 设置 maxAdj]
    PL --> OOM[OOMAdjuster 计算 adj]
    OOM --> LMKD[lmkd 决策]
    POL -->|拒绝| DENY[按原生拒绝]
```

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| 内存 | 关键进程常驻 | 不可回收，挤占 cached | 限制包数量 ≤ 3 |
| 功耗 | 长连接与唤醒 | 待机电流上升 | 限制唤醒频率，灭屏降频 |
| 稳定性 | maxAdj 过低 | 内存临界时也不杀，可能触发内核 OOM | 只给真正关键的服务 |
| 安全 | 白名单被伪造 | 任意应用常驻 | 校验签名与 uid |
| 升级 | 属性残留 | OTA 后仍生效 | 版本化配置，默认关闭 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.keepalive` | 0 | 总开关 |
| `persist.sys.ams.demo.keepalive_pkgs` | 空 | 白名单包名，逗号分隔 |
| `persist.sys.ams.demo.keepalive_adj` | -700 | 白名单进程 maxAdj |
| `persist.sys.ams.demo.keepalive_fgs` | 0 | 是否豁免后台 FGS 限制 |
| `persist.sys.ams.demo.keepalive_trace` | 0 | 日志追踪 |

### 5.2 应用侧：合规前台服务

```java
// 文件：packages/apps/VendorKeepAlive/src/com/vendor/keepalive/VendorKeepAliveService.java
package com.vendor.keepalive;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.IBinder;

public final class VendorKeepAliveService extends Service {
    private static final String CHANNEL_ID = "vendor_keepalive";
    private static final int NOTIFICATION_ID = 1001;

    @Override
    public void onCreate() {
        super.onCreate();
        NotificationManager nm = getSystemService(NotificationManager.class);
        NotificationChannel channel = new NotificationChannel(
                CHANNEL_ID, "车辆服务", NotificationManager.IMPORTANCE_LOW);
        nm.createNotificationChannel(channel);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        Notification notification = new Notification.Builder(this, CHANNEL_ID)
                .setContentTitle("车辆服务运行中")
                .setContentText("录像与远控保持连接")
                .setSmallIcon(android.R.drawable.stat_sys_upload)
                .build();
        // 类型必须与业务一致，否则会被系统判定为滥用
        startForeground(NOTIFICATION_ID, notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE);
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
```

Manifest 关键项：

```xml
<uses-permission android:name="android.permission.FOREGROUND_SERVICE" />
<uses-permission android:name="android.permission.RECEIVE_BOOT_COMPLETED" />

<service
    android:name=".VendorKeepAliveService"
    android:exported="false"
    android:persistent="true"
    android:directBootAware="true" />
```

`android:persistent` 只有在系统分区且平台签名时才生效；普通安装的 APK 写这个属性无效。

### 5.3 系统侧：白名单与签名校验

```java
// 文件：frameworks/base/services/core/java/com/android/server/am/KeepAlivePolicy.java
package com.android.server.am;

import android.content.pm.PackageManager;
import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.Slog;

/** 厂商定制：保活白名单。只读属性，禁止 IO，异常不外抛。 */
final class KeepAlivePolicy {
    private static final String TAG = "KeepAlivePolicy";
    private static final String PROP_ENABLE = "persist.sys.ams.demo.keepalive";
    private static final String PROP_PKGS = "persist.sys.ams.demo.keepalive_pkgs";
    private static final String PROP_ADJ = "persist.sys.ams.demo.keepalive_adj";
    private static final String PROP_FGS = "persist.sys.ams.demo.keepalive_fgs";

    private KeepAlivePolicy() {}

    static boolean enabled() {
        return SystemProperties.getBoolean(PROP_ENABLE, false);
    }

    static boolean fgsExemptEnabled() {
        return enabled() && SystemProperties.getBoolean(PROP_FGS, false);
    }

    static int maxAdj() {
        int value = SystemProperties.getInt(PROP_ADJ, ProcessList.PERSISTENT_SERVICE_ADJ);
        // 不允许比 persistent 还低，避免配置错误导致不可杀
        return Math.max(ProcessList.PERSISTENT_PROC_ADJ, Math.min(0, value));
    }

    /** 包名命中且签名匹配平台，才允许常驻。 */
    static boolean shouldPin(String packageName, int uid, PackageManager pm) {
        if (!enabled() || TextUtils.isEmpty(packageName) || pm == null) {
            return false;
        }
        try {
            if (pm.checkSignatures(uid, android.os.Process.SYSTEM_UID)
                    != PackageManager.SIGNATURE_MATCH) {
                return false;
            }
            for (String p : SystemProperties.get(PROP_PKGS, "").split(",")) {
                if (packageName.equals(p.trim())) {
                    return true;
                }
            }
        } catch (Throwable t) {
            Slog.w(TAG, "shouldPin failed, fallback false", t);
        }
        return false;
    }
}
```

签名校验是必须的：只按包名白名单，任何应用改个包名就能常驻。

### 5.4 ProcessList 补丁：给白名单进程 adj 下限

```diff
--- a/frameworks/base/services/core/java/com/android/server/am/ProcessList.java
+++ b/frameworks/base/services/core/java/com/android/server/am/ProcessList.java
@@ newProcessRecordLocked 行 2979
         final ProcessRecord r = new ProcessRecord(mService, info, proc, uid,
                 sdkSandboxClientAppPackage,
                 hostingRecord.getDefiningUid(), hostingRecord.getDefiningProcessName());
         final ProcessStateRecord state = r.mState;
 
+        // 厂商定制：白名单进程设置 adj 下限，防止被冻结与回收
+        if (!isolated && KeepAlivePolicy.shouldPin(
+                info.packageName, uid, mService.mContext.getPackageManager())) {
+            state.setMaxAdj(KeepAlivePolicy.maxAdj());
+        }
+
         if (!mService.mBooted && !mService.mBooting
                 && userId == UserHandle.USER_SYSTEM
                 && (info.flags & PERSISTENT_MASK) == PERSISTENT_MASK) {
```

注意：`maxAdj` 只保证 adj 不高于该值，**不保证进程有组件**。如果服务被停止，进程仍可能进入 empty 状态，只是 adj 被钉住；这会阻止 LMKD 回收，属于“强保活”，必须限制包数量。

### 5.5 ActiveServices 补丁：FGS 豁免

```diff
--- a/frameworks/base/services/core/java/com/android/server/am/ActiveServices.java
+++ b/frameworks/base/services/core/java/com/android/server/am/ActiveServices.java
@@ isBgFgsRestrictionEnabled 行 6895
     private boolean isBgFgsRestrictionEnabled(ServiceRecord r) {
+        // 厂商定制：白名单包不参与后台 FGS 限制
+        if (KeepAlivePolicy.fgsExemptEnabled()
+                && KeepAlivePolicy.shouldPin(r.packageName, r.appInfo.uid,
+                        mAm.mContext.getPackageManager())) {
+            return false;
+        }
         return mAm.mConstants.mFlagFgsStartRestrictionEnabled
                 && CompatChanges.isChangeEnabled(FGS_BG_START_RESTRICTION_CHANGE_ID, r.appInfo.uid)
                 && (!mAm.mConstants.mFgsStartRestrictionCheckCallerTargetSdk
```

只关“后台启动限制”，不动 FGS 通知与类型校验，避免把滥用口子开得太大。

### 5.6 车机 DVR 的常驻组合

| 层 | 做法 | 目的 |
|---|---|---|
| 进程 | 独立进程 + 独立 uid | 与业务用户解耦 |
| 服务 | FGS 类型 mediaProjection 或 connectedDevice | 合法前台 |
| 系统 | persistent + 白名单 + maxAdj | 不被冻结与回收 |
| 用户 | 放在 system user | 不随驾驶员切换停止 |
| 监控 | 独立 watchdog 进程 | 服务崩溃后拉起 |

录像服务不要与 UI 同进程：UI 崩溃会连带录像；也不要把录像放在乘客用户下，否则乘客下车即停录。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/am/KeepAlivePolicy.java` | 新增 | 白名单与签名校验 |
| `.../server/am/ProcessList.java` | 修改 | maxAdj 注入 |
| `.../server/am/ActiveServices.java` | 修改 | FGS 豁免 |
| `packages/apps/VendorKeepAlive` | 新增应用 | 前台服务 |

```bash
source build/envsetup.sh
lunch aosp-userdebug
m services -j16
mmma packages/apps/VendorKeepAlive -j16
adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb push out/target/product/aosp/system/priv-app/VendorKeepAlive/VendorKeepAlive.apk \
         /system/priv-app/VendorKeepAlive/VendorKeepAlive.apk
adb reboot
```

SELinux：`persist.sys.ams.demo.keepalive*` 需要 `system_server` 的 `set_prop` 权限；应用侧读取属性也需要对应 `get_prop`。

---

## 七、验证方法

### 7.1 adj 与冻结状态

```bash
adb shell dumpsys activity oom | grep -A2 com.vendor.keepalive
adb shell dumpsys activity processes | grep -A20 com.vendor.keepalive
adb shell cat /proc/$(adb shell pidof com.vendor.keepalive)/oom_score_adj
```

预期：`curAdj` 不高于配置的 `keepalive_adj`；`frozen=false`；`oom_score_adj` 与 `curAdj` 同量级。

### 7.2 FGS 是否被拒

```bash
adb shell am force-stop com.vendor.keepalive
adb shell am start-foreground-service -n com.vendor.keepalive/.VendorKeepAliveService
adb logcat -s ActivityManager | grep -i "startForegroundService"
```

预期：没有 `not allowed due to mAllowStartForeground false`；`dumpsys activity service` 显示服务为 foreground。

### 7.3 抗杀验证

```bash
adb shell am kill com.vendor.keepalive
adb shell pidof com.vendor.keepalive
adb shell am force-stop com.vendor.keepalive
adb shell pidof com.vendor.keepalive
```

口径：`am kill` 只杀可杀进程，白名单进程应存活；`am force-stop` 是用户级强制停止，任何保活都不应复活（复活即违规）。

### 7.4 内存、功耗与 lmkd

```bash
adb shell dumpsys meminfo com.vendor.keepalive
adb shell dumpsys batterystats --reset
adb shell dumpsys activity lmk
adb shell getprop sys.lmk.minfree_levels
```

口径：PSS 增量 ≤ 30MB；灭屏 8 小时后电量差反算待机电流 ≤ 8mA；`dumpsys activity lmk` 中各 adj 段计数可见，白名单进程所在 adj 段计数为 0。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 服务起不来 | 后台 FGS 被拒 | logcat 搜 `mAllowStartForeground false` | 开 `keepalive_fgs` 或让应用先有可见界面 |
| 进程在但收不到消息 | 被冻结 | `dumpsys activity processes` 看 frozen | 降 adj，检查是否进入 cached |
| 进程仍被杀 | 白名单未命中或签名不符 | `logcat -s KeepAlivePolicy` | 核对包名与平台签名 |
| maxAdj 不生效 | 进程已创建后改属性 | 重启应用进程 | 属性变更后 force-stop 再拉起 |
| 开机不自启 | 未处理 direct boot | `dumpsys activity processes` | 加 `directBootAware` 与 BOOT_COMPLETED |
| 切换用户后消失 | 进程归属被停用户 | `dumpsys user` 与 uid | 移到 system user |
| 待机耗电高 | 心跳过频 | batterystats 唤醒次数 | 降频、合并唤醒 |
| 内存临界整机卡死 | maxAdj 设得过低且包太多 | `dumpsys meminfo`、内核日志 | 限制白名单数量，提高 maxAdj |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 不可杀进程 | 高 | maxAdj 过低会阻止回收 | 只给 ≤ 3 个包，adj 不低于 -700 |
| 内核 OOM | 高 | 用户态不杀，内核可能整机崩 | 保留 minfree 兜底，监控 PSI |
| 白名单滥用 | 高 | 第三方伪造包名 | 强制签名校验 |
| 功耗超标 | 中 | 长连接常驻 | 灭屏降频、批量唤醒 |
| 升级残留 | 中 | 属性跨 OTA | 版本化配置，默认关闭 |
| 兼容性 | 中 | 不同项目 FGS 策略不同 | 按 SKU 配置 |

回退步骤：

```bash
adb shell setprop persist.sys.ams.demo.keepalive 0
adb shell setprop persist.sys.ams.demo.keepalive_fgs 0
adb shell setprop persist.sys.ams.demo.keepalive_pkgs ""
adb shell am force-stop com.vendor.keepalive
adb reboot
```

属性为 0 时，`shouldPin` 直接返回 false，`isBgFgsRestrictionEnabled` 走原生逻辑，行为与未定制一致。

---

## 十、延伸问答

### Q1：A13 里 FGS 的 adj 是多少？为什么有 FGS 还会被杀？

**考点**：adj 与回收。

**答案**：

- FGS 进程处于可感知档，常量是 `PERCEPTIBLE_APP_ADJ=200`（`ProcessList.java` 行 252），不是 0。
- LMKD 在 critical stall 时会把 `min_score_adj` 降到 0（`lmkd.cpp` 行 2870），此时连可感知应用都可能被选中。
- 加分项：FGS 只保证“比 cached 晚死”，不保证“不死”；真正的不死靠 `maxAdj`。

### Q2：为什么 1 像素 Activity 在 A13 失效？

**考点**：BAL。

**答案**：

- 后台启动 Activity 的统一入口是 `areBackgroundActivityStartsAllowed`（`BackgroundLaunchProcessController.java` 行 76）。
- 放行条件只有可见任务、前台 uid 绑定、token、特权等（行 112-135）。
- 1 像素窗口不构成可见任务，启动被拦；即使成功也不进入 `VISIBLE`，adj 仍会回落到 cached。

### Q3：双进程守护为什么也没用？

**考点**：进程模型。

**答案**：

- 同一 uid 的两个进程在 `ProcessList` 里是两条 ProcessRecord，但 adj 由各自组件决定。
- 没有组件时都进入 cached（≥ 900），LMKD 按 adj 选择，先杀一个再杀另一个，不存在“互相保活”。
- 加分项：互相拉起还会触发后台启动限制，属于明确的违规模式。

### Q4：persistent 和 FGS 有什么本质区别？

**考点**：特权模型。

**答案**：

- `persistent` 是系统应用特权：`PERSISTENT_MASK` 命中后 `setMaxAdj(PERSISTENT_PROC_ADJ)`（`AMS` 行 6916），adj 锁到 -800。
- FGS 是应用可声明的前台状态，adj 约 200，且受后台启动限制（`ActiveServices` 行 744）。
- persistent 需要系统分区与平台签名，FGS 不需要；两者可以叠加。

### Q5：车机关键服务应该怎么放？

**考点**：多用户与常驻组合。

**答案**：

- 放在 system user 或独立系统 uid，避免 `forceStopUser` 按 uid 全杀（`UserController` 行 1288）。
- 叠加 persistent、白名单、maxAdj、FGS 四件套。
- 用独立 watchdog 进程监控，但 watchdog 本身也必须是系统应用，否则会被一起冻结。

---

> **与其它文档的衔接**：minfree 与 lmkd 决策链见 `demos/06_minfree`；多用户切换与进程归属见 `demos/04_multiuser`；OOM 计算与 `OomAdjuster` 细节见 `ams/07`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
