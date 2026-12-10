# Demo 02：后台启动白名单（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13_customization/ActivityManagerService深度定制实战.md` 案例 2
> 机制基础：`ams/03` Service 启动、`ams/10` 后台限制
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 Read/grep）
> 核心文件：`services/core/java/com/android/server/wm/ActivityStarter.java`、`services/core/java/com/android/server/wm/BackgroundLaunchProcessController.java`、`services/core/java/com/android/server/wm/BackgroundActivityStartCallback.java`、`services/core/java/com/android/server/wm/ActivityTaskManagerService.java`、`services/core/java/com/android/server/am/ActivityManagerService.java`、`services/core/java/com/android/server/am/ActiveServices.java`
> 一句话摘要：后台启动不是「一个开关」，而是 **Activity 链（BAL）** 与 **Service 链（APP_START_MODE）** 两条独立判定，各自的 allowlist 完全不同；定制前先确认需求落在哪条链上，否则白名单加了也不生效。

---

## 一、场景与需求

### 1.1 车机视角：常驻服务必须能自启

典型车机堆栈：

| 组件 | 进程 | 诉求 | 现状 |
|---|---|---|---|
| 导航 | `com.oem.nav` | 熄火前记住路线，上电后自动恢复导航 | 被 BAL 拦截，Activity 起不来 |
| 语音助手 | `com.oem.voice` | 任意时刻被唤醒词拉起 | 无可见窗口，起 Activity 被 abort |
| T-Box 守护 | `com.oem.tbox` | 远程指令到达后启动诊断页 | 后台 Service 被 `APP_START_MODE_DELAYED` |
| 第三方 | 任意 | 必须严格限制，禁止链式唤醒 | 正常 |

产品语言通常一句话：「这几个应用要能在后台起来，其它不行」。工程上必须拆成两句：**「起 Activity」还是「起 Service」**——两者的源码入口、判定条件、可用白名单都不是一套。

### 1.2 手机视角：厂商 push 与预置应用

手机侧的同类需求是「预置管家/推送服务要能后台自启」。合规做法与车机一致：优先用 `FGS`、`JobScheduler`、`deviceidle` 白名单等官方通道；确实需要「无可见界面直接弹 Activity」时才动 BAL。**ROM 团队最容易犯的错是给第三方 App 加白名单**，这会直接违反 Google 的 CDD 与国内厂商互测规范。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 白名单加了但 Activity 还是起不来 | 日志里仍出现 `Background activity start` | 改的是 Service 链，需求在 BAL 链 |
| 白名单加了 Service 还是 DELAYED | 应用 targetSdk ≥ O，走了 rigid 分支 | `appRestrictedInBackgroundLOSP` 直接返回 `DELAYED_RIGID` |
| 白名单应用被系统杀掉后再也起不来 | 只放行了「启动」，没解决「保活」 | 白名单不等于 adj 提升 |
| 放行后第三方疯狂链式拉起 | 白名单粒度过粗（按 uid） | 一个 uid 多包，或共享 uid |
| 开机阶段白名单不生效 | 开机广播走的是临时白名单窗口 | `mBootTimeTempAllowlistDuration` 只有 20s |
| 车机过检被拒 | 给非系统应用开了后台弹 Activity | 合规问题，不是技术问题 |

### 1.4 验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| P1 | 白名单应用后台起 Activity 成功率 | 1000 次注入，统计 `START_SUCCESS` | ≥ 99.9% |
| P2 | 非白名单应用后台起 Activity 拦截率 | 同上 | 100% |
| P3 | 白名单应用后台起 Service 成功率 | `startService` 返回值 | ≥ 99.9% |
| P4 | 放行时延增量 | 打开白名单前后 `startActivity` P95 | ≤ +2ms |
| P5 | 误放行 | 非白名单包被放行的日志条数 | 0 |
| P6 | 开机后白名单生效时刻 | `boot_completed` 到首次放行 | ≤ 1s |
| P7 | 功耗回归 | 待机电流增量 | ≤ 3mA |

P4 很重要：BAL 判定在 `ActivityStarter` 热路径上，任何 binder / IO / 大循环都会拖慢所有应用启动。

### 1.5 一句话结论

**先分链，再选通道。** 原生已经提供了四种合法放行方式（前台可见、`START_ACTIVITIES_FROM_BACKGROUND` 权限、`deviceidle` 白名单、临时白名单），自定义白名单只应作为「原生通道覆盖不到」的最后一块补丁。

---

## 二、AOSP 原生实现全景

### 2.1 两条链，四个入口

```mermaid
graph TD
    REQ[应用请求后台启动] --> A{目标是 Activity 还是 Service}
    A -->|Activity| BAL[ActivityStarter.shouldAbortBackgroundActivityStart]
    A -->|Service| SMODE[ActivityManagerService.getAppStartModeLOSP]
    A -->|FGS| FGS[ActiveServices 前台服务校验]
    A -->|Provider| CP[ContentProviderHelper]
    BAL --> TOKEN[BackgroundLaunchProcessController token 判定]
    TOKEN --> CB[BackgroundActivityStartCallback]
    SMODE --> AL1[deviceidle 白名单]
    SMODE --> AL2[mBackgroundAppIdAllowlist]
    SMODE --> AL3[AppOps RUN_IN_BACKGROUND]
    FGS --> AL4[FgsTempAllowListItem]
```

四个入口对应四种「后台」语义，不要混：

| 入口 | 管什么 | 判定返回值 | 失败表现 |
|---|---|---|---|
| `shouldAbortBackgroundActivityStart` | 后台**起 Activity** | true 表示 abort | `START_ABORTED`，调用方收到 cancel |
| `getAppStartModeLOSP` | 后台**起 Service** | `APP_START_MODE_*` | `DELAYED` 延迟、`DISABLED` 直接拒 |
| FGS 校验 | 后台**转前台服务** | 抛异常 / 拒绝 | `ForegroundServiceStartNotAllowedException` |
| Provider 发布 | 进程 attach 后发布 Provider | 超时杀进程 | `timeout publishing content providers` |

本 Demo 只处理前两条；后两条在排错表里给出定位方法。

### 2.2 BAL 端到端时序

```mermaid
sequenceDiagram
    participant APP as 调用方应用
    participant AS as ActivityStarter
    participant WPC as WindowProcessController
    participant BLPC as BackgroundLaunchProcessController
    participant CB as BackgroundActivityStartCallback
    participant ATMS as ActivityTaskManagerService
    participant AMS as ActivityManagerService

    APP->>AS: startActivity 经 binder 到 system_server
    AS->>AS: 权限与 Intent 防火墙检查
    AS->>AS: shouldAbortBackgroundActivityStart
    AS->>ATMS: getBalAppSwitchesState
    AS->>AMS: hasActiveVisibleWindow 与 UID procState
    AS->>WPC: areBackgroundActivityStartsAllowed
    WPC->>BLPC: 宽限期 可见任务 绑定关系 token
    BLPC->>CB: isActivityStartAllowed 携带 tokens
    CB-->>BLPC: true 或 false
    BLPC-->>WPC: 是否允许
    WPC-->>AS: 是否允许
    AS-->>APP: START_ABORTED 或继续启动
```

注意：`BackgroundActivityStartCallback` 在本基线**只有一个注册者**——通知服务的 trampoline（`NotificationManagerService.java` 行 2205）。也就是说，AOSP 并没有给「按包名放行」留官方回调，这正是要改 `ActivityStarter` 的原因。

### 2.3 源码点 1：BAL 的唯一调用点与返回值语义

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java 行 1026-1038
        boolean restrictedBgActivity = false;
        if (!abort) {
            try {
                Trace.traceBegin(Trace.TRACE_TAG_WINDOW_MANAGER,
                        "shouldAbortBackgroundActivityStart");
                restrictedBgActivity = shouldAbortBackgroundActivityStart(callingUid,
                        callingPid, callingPackage, realCallingUid, realCallingPid, callerApp,
                        request.originatingPendingIntent, request.allowBackgroundActivityStart,
                        intent, checkedOptions);
            } finally {
                Trace.traceEnd(Trace.TRACE_TAG_WINDOW_MANAGER);
            }
        }
```

三个关键点：

1. **返回 true 才 abort**，方法名容易看反；
2. **`restrictedBgActivity` 会被继续使用**，不只是日志标记：

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java 行 1209-1214
        WindowProcessController homeProcess = mService.mHomeProcess;
        boolean isHomeProcess = homeProcess != null
                && aInfo.applicationInfo.uid == homeProcess.mUid;
        if (!restrictedBgActivity && !isHomeProcess) {
            mService.resumeAppSwitches();
        }
```

被判定为「受限后台启动」时，**不会 `resumeAppSwitches`**，即不会把这次启动当作「用户主动切换应用」来解除 app switch 限制。这是防止后台应用借启动「洗白」自己的关键设计。

3. **它在 `startActivityUnchecked` 之前**，所以 abort 时任务栈、ActivityRecord 都还没创建，回滚成本极低。

### 2.4 源码点 2：方法开头的「无条件放行」名单

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java 行 1282-1300
        // don't abort for the most important UIDs
        final int callingAppId = UserHandle.getAppId(callingUid);
        final boolean useCallingUidState =
                originatingPendingIntent == null || checkedOptions == null
                        || !checkedOptions.getIgnorePendingIntentCreatorForegroundState();
        if (useCallingUidState) {
            if (callingUid == Process.ROOT_UID || callingAppId == Process.SYSTEM_UID
                    || callingAppId == Process.NFC_UID) {
                if (DEBUG_ACTIVITY_STARTS) {
                    Slog.d(TAG,
                            "Activity start allowed for important callingUid (" + callingUid + ")");
                }
                return false;
            }

            // Always allow home application to start activities.
            if (isHomeApp(callingUid, callingPackage)) {
```

这段决定了「谁天生免疫」：root、system uid、NFC、Home、当前输入法（后续 `imeWindow` 分支）。**厂商白名单应该插在这个名单之后、业务判定之前**——插在方法最开头会连 `useCallingUidState` 的 PendingIntent 语义一起绕过，风险更大。

### 2.5 源码点 3：可见性、app switch 与 callerApp 三级判定

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java 行 1316-1341
        // This is used to block background activity launch even if the app is still
        // visible to user after user clicking home button.
        final int appSwitchState = mService.getBalAppSwitchesState();

        // don't abort if the callingUid has a visible window or is a persistent system process
        final int callingUidProcState = mService.mActiveUids.getUidState(callingUid);
        final boolean callingUidHasAnyVisibleWindow = mService.hasActiveVisibleWindow(callingUid);
        final boolean isCallingUidForeground = callingUidHasAnyVisibleWindow
                || callingUidProcState == ActivityManager.PROCESS_STATE_TOP
                || callingUidProcState == ActivityManager.PROCESS_STATE_BOUND_TOP;
        final boolean isCallingUidPersistentSystemProcess =
                callingUidProcState <= ActivityManager.PROCESS_STATE_PERSISTENT_UI;

        // Normal apps with visible app window will be allowed to start activity if app switching
        // is allowed, or apps like live wallpaper with non app visible window will be allowed.
        final boolean appSwitchAllowedOrFg =
                appSwitchState == APP_SWITCH_ALLOW || appSwitchState == APP_SWITCH_FG_ONLY;
        final boolean allowCallingUidStartActivity =
                ((appSwitchAllowedOrFg || mService.mActiveUids.hasNonAppVisibleWindow(callingUid))
                && callingUidHasAnyVisibleWindow)
                || isCallingUidPersistentSystemProcess;
        if (useCallingUidState && allowCallingUidStartActivity) {
```

`appSwitchState` 的三个取值定义在 `ActivityTaskManagerService.java` 行 498-504：

| 值 | 常量 | 含义 |
|---|---|---|
| 0 | `APP_SWITCH_DISALLOW` | 完全禁止切换（如锁屏、关机流程） |
| 1 | `APP_SWITCH_FG_ONLY` | 只允许前台应用发起的切换 |
| 2 | `APP_SWITCH_ALLOW` | 允许（默认值，行 492） |

再往下才是 `callerApp` 级别判定（行 1480-1507）：先查原始调用进程的 `areBackgroundActivityStartsAllowed`，再遍历同 UID 的其它进程，任意一个满足即放行。**同 UID 任一进程满足即可**，这是「一个白名单包的所有进程一起被放行」的源码依据，也是多进程应用（UI 进程 + 常驻 service 进程）能被放行的原因。

### 2.6 源码点 4：token 级放行与官方回调

```java
// frameworks/base/services/core/java/com/android/server/wm/BackgroundLaunchProcessController.java 行 150-170
    private boolean isBackgroundStartAllowedByToken(int uid, String packageName,
            boolean isCheckingForFgsStart) {
        synchronized (this) {
            if (mBackgroundActivityStartTokens == null
                    || mBackgroundActivityStartTokens.isEmpty()) {
                return false;
            }
            if (isCheckingForFgsStart) {
                // BG-FGS-start only checks if there is a token.
                return true;
            }

            if (mBackgroundActivityStartCallback == null) {
                // We have tokens but no callback to decide => allow.
                return true;
            }
            // The callback will decide.
            return mBackgroundActivityStartCallback.isActivityStartAllowed(
                    mBackgroundActivityStartTokens.values(), uid, packageName);
        }
    }
```

语义：调用方进程持有「系统发给它的 token」（例如通知 trampoline 的 PendingIntent 来源），就默认允许——**没有回调时直接放行**。这不是漏洞，而是设计：token 本身已经证明了「有系统组件替它背书」。

`BackgroundActivityStartCallback` 的接口注释（`BackgroundActivityStartCallback.java` 行 32-36）明确写着：

```java
     * This will be called holding the WM and local lock, don't do anything costly or invoke AM/WM
     * methods here directly.
```

**这句话就是「不要在 BAL 热路径调 binder」的官方警告**，也是本 Demo 的白名单实现只查内存缓存的依据。

### 2.7 源码点 5：Service 链的判定与原生白名单

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 6184-6204
    @GuardedBy(anyOf = {"this", "mProcLock"})
    int getAppStartModeLOSP(int uid, String packageName, int packageTargetSdk,
            int callingPid, boolean alwaysRestrict, boolean disabledOnly, boolean forcedStandby) {
        if (mInternal.isPendingTopUid(uid)) {
            return ActivityManager.APP_START_MODE_NORMAL;
        }
        UidRecord uidRec = mProcessList.getUidRecordLOSP(uid);
        if (DEBUG_BACKGROUND_CHECK) Slog.d(TAG, "checkAllowBackground: uid=" + uid + " pkg="
                + packageName + " rec=" + uidRec + " always=" + alwaysRestrict + " idle="
                + (uidRec != null ? uidRec.isIdle() : false));
        if (uidRec == null || alwaysRestrict || forcedStandby || uidRec.isIdle()) {
            boolean ephemeral;
            if (uidRec == null) {
                ephemeral = getPackageManagerInternal().isPackageEphemeral(
                        UserHandle.getUserId(uid), packageName);
            } else {
                ephemeral = uidRec.isEphemeral();
            }

            if (ephemeral) {
                // We are hard-core about ephemeral apps not running in the background.
                return ActivityManager.APP_START_MODE_DISABLED;
```

**注意：本基线该方法在 `ActivityManagerService` 内，不在 `ActiveServices`**（旧文档的写法已过时）。`ActiveServices.java` 行 1289 只是调用方：

```java
                    if (mAm.getAppStartModeLOSP(service.appInfo.uid, service.packageName,
```

继续看白名单判定：

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 6250-6258
    boolean isOnDeviceIdleAllowlistLOSP(int uid, boolean allowExceptIdleToo) {
        final int appId = UserHandle.getAppId(uid);

        final int[] allowlist = allowExceptIdleToo
                ? mDeviceIdleExceptIdleAllowlist
                : mDeviceIdleAllowlist;

        return Arrays.binarySearch(allowlist, appId) >= 0
                || Arrays.binarySearch(mDeviceIdleTempAllowlist, appId) >= 0
                || mPendingTempAllowlist.get(uid) != null;
    }
```

这就是「电源白名单 + 临时白名单」的合并查询，三个数组来源不同：

| 数组 | 来源 | 设置方式 | 生命周期 |
|---|---|---|---|
| `mDeviceIdleAllowlist` | DeviceIdleController | `dumpsys deviceidle whitelist +pkg` | 持久化 |
| `mDeviceIdleExceptIdleAllowlist` | 同上，含 `except-idle` | 同上 | 持久化 |
| `mDeviceIdleTempAllowlist` | 临时加白 | 系统内部 / `tempAllowlistUidLocked` | 到期失效 |
| `mPendingTempAllowlist` | 待生效的临时白名单 | 内部 | 短时 |

另一个原生白名单是 `mBackgroundAppIdAllowlist`（行 819 初始只有 `BLUETOOTH_UID`），通过公开 API `backgroundAllowlistUid`（行 6812-6829）追加：只允许 `SYSTEM_UID` 调用，内部用数组拷贝把 appId 加进去，并同时持有 `this` 与 `mProcLock` 两把锁。**这是最被低估的「合规白名单」**：它只影响 **Service 链**（`uidOnBackgroundAllowlistLOSP`，行 6162 → 行 6776）。如果需求只是「常驻服务能自启」，用它就够了，不用改一行 `ActivityStarter`。

### 2.8 澄清：「Bal」不是 BalancedPowerMode

很多资料把 `getBalAppSwitchesState` 解释成「均衡功耗模式」，这是错的。本基线里：

- `ActivityTaskManagerService.java` 行 2273 的 `getBalAppSwitchesState()` 返回 `mAppSwitchesState`；
- 常量是 `APP_SWITCH_DISALLOW` / `APP_SWITCH_FG_ONLY` / `APP_SWITCH_ALLOW`（行 498-504）；
- **BAL = Background Activity Launch**，即「后台启动 Activity 限制」，与电源模式无关。

并且本基线 `grep -rn 'BalancedPowerMode' frameworks/base` 无任何结果——**该类在 Android 13 基线不存在**，网文里的 `Bal` 说法不可沿用。这个纠正很重要，因为「BalancedPowerMode」会把人引到 `PowerManagerService`，而真正的判定在 `ActivityStarter`。

### 2.9 AppOps 与 `isBackgroundRestricted`

应用侧调用 `ActivityManager.isBackgroundRestricted()` 时走的是另一条更简单的路：

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 6794-6807
    @VisibleForTesting
    public boolean isBackgroundRestrictedNoCheck(final int uid, final String packageName) {
        final int mode = getAppOpsManager().checkOpNoThrow(AppOpsManager.OP_RUN_ANY_IN_BACKGROUND,
                uid, packageName);
        return mode != AppOpsManager.MODE_ALLOWED;
    }
```

它只看 `OP_RUN_ANY_IN_BACKGROUND` 这一个 AppOps。**这意味着：只改 `getAppStartModeLOSP` 而不改这里，会出现「服务能起，但 App 自检说自己在受限状态」的不一致**，某些应用会因此主动降级。做白名单时要决定是否同步放行这里。

最终 abort 发生在 `ActivityStarter.java` 行 1508-1509：日志 tag 是 `ActivityTaskManager`，关键字 `Background activity start [callingPackage:`。这行是排查「为什么没起来」的第一现场，包含 `appSwitchState`、`callingUidProcState`、`callerApp`、`inVisibleTask` 等全套判据。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 按 UID 放行 Service 链 | `backgroundAllowlistUid` 行 6812 | 官方 API，仅 system uid |
| 按 UID 放行电源限制 | `isOnDeviceIdleAllowlistLOSP` 行 6250 | `deviceidle whitelist` 命令 |
| 按权限放行 Activity | `START_ACTIVITIES_FROM_BACKGROUND` 检查，行 1425-1433 | signature 级权限 |
| 按可见性放行 | 行 1316-1341 | 有可见窗口即放行 |
| 按 token 放行 | `isBackgroundStartAllowedByToken` 行 150-170 | PendingIntent 来源背书 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 不改代码就「按包名」放行 BAL | 官方回调只服务通知 trampoline | `NotificationManagerService.java` 行 2205 |
| 让白名单应用永久存活 | 白名单只管「能不能启动」，不管 adj | 见 `05_process_keepalive` |
| 绕过设备管理策略 | `DevicePolicyManager` 的限制优先级更高 | 不在本链路 |
| 让后台应用拿到前台优先级 | procState 仍由 OomAdjuster 计算 | 见 `ams/07` |
| 跨用户放行 | 判定基于当前 userId 的 uid | 行 6789-6795 |
| 在 `shouldAbort` 里做 binder 查询 | 官方注释明确禁止 | `BackgroundActivityStartCallback.java` 行 32-36 |

### 3.3 为什么边界在这里

`ActivityStarter` 的 BAL 判定发生在 **窗口系统的全局锁内**，一次 `startActivity` 会同步走完所有判定。任何「查 PKMS 签名」「读配置文件」「查数据库」的动作都会直接变成所有应用启动的延迟。AOSP 因此把可扩展点设计成：

- **token + callback**：让系统组件在「已经持有 token」的前提下表态，callback 里只能做内存判断；
- **UID 数组**：`mBackgroundAppIdAllowlist`、`mDeviceIdleAllowlist` 都是排好序的 `int[]`，用二分查找，O(log n)；
- **AppOps**：把「是否允许后台」外置成可配置的策略位。

所以正确的定制姿势是 **「把白名单预加载成内存结构 + 在判定点做一次字符串/整数比较」**，而不是在判定点查配置。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：放行通道

| 方案 | 覆盖链 | 改动量 | 合规性 | 适用 |
|---|---|---|---|---|
| A. `backgroundAllowlistUid` | 仅 Service | 0（调用官方 API） | 高 | 常驻服务自启 |
| B. `deviceidle whitelist` | Service + 电源 | 0（命令/配置） | 高 | 需要长期免限制 |
| C. `START_ACTIVITIES_FROM_BACKGROUND` 权限 | 仅 Activity | 0（签名配置） | 最高 | 系统级应用 |
| D. 改 `ActivityStarter` 白名单 | Activity BAL | 小（1 方法） | 中，需签名校验 | 车机特定包 |
| E. 改 `getAppStartModeLOSP` 白名单 | Service | 小（1 方法） | 中 | A 不够用时 |

选 **A/B/C 优先，D/E 兜底**。理由：A/B/C 是官方认可的「有理由的例外」，过检和升级都安全；D/E 是私有策略，必须配签名校验与灰度。

### 4.2 方案对比二：白名单配置源

| 配置源 | 生效速度 | 读取成本 | 安全性 | 适用 |
|---|---|---|---|---|
| 系统属性（逗号分隔） | `setprop` 立即 | 一次 `SystemProperties.get` + split | 中，需 SELinux 保护 | 调试、小规模 |
| `/system/etc/` XML | 重启生效 | 启动时解析一次，内存查表 | 高，只读分区 | 量产 |
| 硬编码 `ro.` 属性 | 编译期固定 | 零 | 最高 | 固定 SKU |

选 **属性（调试）+ XML（量产）双轨**，本 Demo 给属性版完整实现，XML 版在 5.6 说明扩展点。

### 4.3 选定架构

```mermaid
graph TD
    CFG[白名单配置 属性或 XML] --> POLICY[BackgroundStartPolicy 内存表]
    POLICY --> AS[ActivityStarter BAL 判定]
    POLICY --> SM[getAppStartModeLOSP Service 判定]
    POLICY --> OP[isBackgroundRestricted 一致性]
    OFFICIAL[原生通道 deviceidle 权限 FGS] --> SYS[系统服务侧调用]
    SYS --> AMS[AMS 原生白名单]
    AS --> RESULT[放行或 START_ABORTED]
    SM --> RESULT2[APP_START_MODE_NORMAL 或 DELAYED]
    LOG[统一日志 BgStartPolicy] --> METRIC[成功率与误放行统计]
    AS --> LOG
    SM --> LOG
```

原则：**一份策略、两处判定、一处日志**。策略表只解析一次，判定点只做查表，日志统一带包名与调用链标记，便于统计 P1-P5。

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| ActivityStarter | 方法开头加 3 行 | 热路径变慢 | 只查内存 `ArraySet`，无锁无 IO |
| AMS `getAppStartModeLOSP` | 加 3 行 | 影响所有 Service 启动 | 属性关闭时零成本 |
| `isBackgroundRestricted` | 加 3 行 | 应用自检结果变化 | 单独属性控制，默认关 |
| 安全 | 白名单被第三方利用 | 高 | 仅 system 分区配置 + 签名校验 |
| 功耗 | 后台启动增多 | 中 | 白名单限量（≤ 5 个包） |
| 过检 | 非系统应用后台弹 Activity | 高 | 白名单只允许预置应用 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.bg_allow` | 0 | 总开关 |
| `persist.sys.ams.demo.bg_allow_pkgs` | 空 | 逗号分隔包名 |
| `persist.sys.ams.demo.bg_allow_activity` | 1 | 是否放行 BAL |
| `persist.sys.ams.demo.bg_allow_service` | 1 | 是否放行 Service |
| `persist.sys.ams.demo.bg_allow_appops` | 0 | 是否同步放行 `isBackgroundRestricted` |
| `persist.sys.ams.demo.bg_allow_log` | 0 | 放行日志 |

### 5.2 新增 `BackgroundStartPolicy.java`（可编译）

放在 `frameworks/base/services/core/java/com/android/server/wm/BackgroundStartPolicy.java`，与 `ActivityStarter` 同包，便于 `ActivityStarter` 直接调用；`am` 包引用它只需 import。

```java
// frameworks/base/services/core/java/com/android/server/wm/BackgroundStartPolicy.java
package com.android.server.wm;

import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.ArraySet;
import android.util.Slog;

import java.util.Collections;
import java.util.Set;

/**
 * 厂商定制：后台启动白名单。
 * 约束：可能被 WMS 全局锁内调用，禁止 IO / binder / 加锁 / 抛异常。
 */
public final class BackgroundStartPolicy {
    private static final String TAG = "BgStartPolicy";
    private static final String PROP_ENABLE = "persist.sys.ams.demo.bg_allow";
    private static final String PROP_PKGS = "persist.sys.ams.demo.bg_allow_pkgs";
    private static final String PROP_ACTIVITY = "persist.sys.ams.demo.bg_allow_activity";
    private static final String PROP_SERVICE = "persist.sys.ams.demo.bg_allow_service";
    private static final String PROP_APP_OPS = "persist.sys.ams.demo.bg_allow_appops";
    private static final String PROP_LOG = "persist.sys.ams.demo.bg_allow_log";

    /** 缓存原始字符串，避免每次 setprop 后表不更新。 */
    private static volatile String sCachedRaw = "";
    private static volatile Set<String> sCachedPkgs = Collections.emptySet();

    private BackgroundStartPolicy() {}

    public static boolean enabled() {
        return SystemProperties.getBoolean(PROP_ENABLE, false);
    }

    public static boolean allowActivity(String pkg) {
        return allow(pkg, PROP_ACTIVITY, true);
    }

    public static boolean allowService(String pkg) {
        return allow(pkg, PROP_SERVICE, true);
    }

    public static boolean allowAppOps(String pkg) {
        return allow(pkg, PROP_APP_OPS, false);
    }

    private static boolean allow(String pkg, String prop, boolean defValue) {
        return enabled() && SystemProperties.getBoolean(prop, defValue) && isAllowlisted(pkg);
    }

    /** 查表：比较原始属性串，变化时重建表；典型 5 个包，contains 为 O(1)。 */
    private static boolean isAllowlisted(String pkg) {
        if (TextUtils.isEmpty(pkg)) {
            return false;
        }
        final String raw = SystemProperties.get(PROP_PKGS, "");
        if (!raw.equals(sCachedRaw)) {
            ArraySet<String> set = new ArraySet<>();
            if (!TextUtils.isEmpty(raw)) {
                for (String p : raw.split(",")) {
                    String t = p.trim();
                    if (!t.isEmpty()) {
                        set.add(t);
                    }
                }
            }
            sCachedPkgs = set;
            sCachedRaw = raw;
        }
        return sCachedPkgs.contains(pkg);
    }

    /** 统一日志：便于统计放行次数与误放行。 */
    public static void log(String chain, String pkg, int uid) {
        if (SystemProperties.getBoolean(PROP_LOG, false)) {
            Slog.i(TAG, "allow " + chain + " pkg=" + pkg + " uid=" + uid);
        }
    }
}
```

设计说明：

1. **不用 `synchronized`**：`sCachedPkgs` 是 `volatile` 引用，写入时整体替换，读者要么看到旧表要么看到新表，不会看到半构建的表。
2. **缓存失效靠字符串比较**：`SystemProperties.get` 本身是内存读，成本可接受；只有属性变化时才 `split`。
3. **异常兜底**：`split` 与 `ArraySet` 不会抛业务异常；即使抛 `Throwable`，也应在调用点吞掉（见 5.3 的写法），保证窗口系统不被拖垮。

### 5.3 ActivityStarter 补丁

插在「重要 UID 放行」之后、`useCallingUidState` 的 PendingIntent 语义之前是不可行的（会绕过 PendingIntent 判定），正确位置是 **方法体最开头、计算 `useCallingUidState` 之前**，但必须先判空 `callingPackage`：

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java
@@ -1278,6 +1278,16 @@
     boolean shouldAbortBackgroundActivityStart(int callingUid, int callingPid,
             final String callingPackage, int realCallingUid, int realCallingPid,
             WindowProcessController callerApp, PendingIntentRecord originatingPendingIntent,
             boolean allowBackgroundActivityStart, Intent intent, ActivityOptions checkedOptions) {
+        // 厂商定制：后台启动 Activity 白名单（persist.sys.ams.demo.bg_allow 控制）
+        // 位置：重要 UID 判定之前，但仅对显式配置的包生效，且必须无异常抛出
+        try {
+            if (BackgroundStartPolicy.allowActivity(callingPackage)) {
+                BackgroundStartPolicy.log("activity", callingPackage, callingUid);
+                return false;   // false 表示「不 abort」
+            }
+        } catch (Throwable t) {
+            // 白名单失败必须退回原生判定，绝不能击穿 BAL 链路
+        }
         // don't abort for the most important UIDs
         final int callingAppId = UserHandle.getAppId(callingUid);
```

为什么允许放在最前面：`callingPackage` 是调用方显式传入的包名，白名单只信任系统预置的包；且 `return false` 的语义是「放行」，与后续逻辑不冲突。若担心 PendingIntent 语义，可把这段移到行 1300 之后（Home/IME 判定之后），代价是多算几个布尔值。

### 5.4 AMS 补丁：Service 链

```diff
--- a/frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java
@@ -6184,6 +6184,12 @@
     int getAppStartModeLOSP(int uid, String packageName, int packageTargetSdk,
             int callingPid, boolean alwaysRestrict, boolean disabledOnly, boolean forcedStandby) {
         if (mInternal.isPendingTopUid(uid)) {
             return ActivityManager.APP_START_MODE_NORMAL;
         }
+        // 厂商定制：Service 链白名单（persist.sys.ams.demo.bg_allow 控制）
+        if (com.android.server.wm.BackgroundStartPolicy.allowService(packageName)) {
+            com.android.server.wm.BackgroundStartPolicy.log("service", packageName, uid);
+            return ActivityManager.APP_START_MODE_NORMAL;
+        }
         UidRecord uidRec = mProcessList.getUidRecordLOSP(uid);
```

注意 `@GuardedBy(anyOf = {"this", "mProcLock"})`：该方法在 AMS 锁或 proc 锁内被调用，白名单实现必须无锁无 IO——`BackgroundStartPolicy` 满足。

### 5.5 量产增强：内存表来自只读配置

属性版适合调试，量产应改为「开机读一次 XML（`/system/etc/ams_bg_allow.xml`），写入同一份内存表」。三条硬约束：只读 system 分区；解析失败整表为空（fail-closed）；加载后判定点只查内存。签名校验在加载阶段做一次（`PackageManagerInternal.getPackageUid` + `GET_SIGNING_CERTIFICATES`），不要放在 `shouldAbort` 里。

### 5.6 合规做法：能用原生就别改代码

| 需求 | 推荐做法 | 命令 |
|---|---|---|
| 常驻服务后台自启 | 官方白名单 API | 在系统服务里调 `ActivityManagerInternal.backgroundAllowlistUid(uid)` |
| 免 Doze 限制 | deviceidle 白名单 | `adb shell dumpsys deviceidle whitelist +com.oem.nav` |
| 后台弹 Activity（系统应用） | 申请权限 | `START_ACTIVITIES_FROM_BACKGROUND`（signature） |
| 长时任务 | 前台服务 + type | `startForeground(id, notification, FOREGROUND_SERVICE_TYPE_*)` |
| 定时任务 | JobScheduler / WorkManager | 不触发 BAL |
| 临时放行 | temp allowlist | 系统内部 `tempAllowlistUidLocked`（行 16025） |

对车机的建议：**先确认这五条能覆盖多少需求**。实测经验是「常驻服务自启」用 `backgroundAllowlistUid` + `deviceidle` 就能解决 80%，只有「无界面直接弹 Activity」才必须改 `ActivityStarter`。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/wm/BackgroundStartPolicy.java` | 新增 | 白名单策略与缓存 |
| `.../server/wm/ActivityStarter.java` | 修改 | BAL 判定注入 |
| `.../server/am/ActivityManagerService.java` | 修改 | Service 链与 AppOps 注入 |

```bash
source build/envsetup.sh
lunch aosp-userdebug
m services -j16
adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot
```

SELinux：`persist.sys.ams.demo.bg_allow*` 需给 `system_server` 的 `set_prop` 权限，否则 `setprop` 静默失败：

```bash
adb shell setprop persist.sys.ams.demo.bg_allow 1
adb shell getprop persist.sys.ams.demo.bg_allow     # 空 → 被拒
adb logcat -b all | grep avc | grep ams.demo
```

常见编译错误：`cannot find symbol BackgroundStartPolicy` 说明文件不在 `wm/` 或包名不符；`ArraySet is not public` 说明导错包，必须是 `android.util.ArraySet`。

---

## 七、验证方法

### 7.1 复现「被拦截」

```bash
# 目标应用退到后台（按 Home），再让它自己起 Activity
adb shell am start -n com.oem.nav/.MainActivity
adb shell input keyevent KEYCODE_HOME
adb shell am start -n com.oem.nav/.TestActivity
# 预期：失败，日志有 Background activity start
adb logcat -s ActivityTaskManager | grep "Background activity start"
```

### 7.2 打开白名单后复测

```bash
adb shell setprop persist.sys.ams.demo.bg_allow 1
adb shell setprop persist.sys.ams.demo.bg_allow_pkgs "com.oem.nav,com.oem.voice"
adb shell setprop persist.sys.ams.demo.bg_allow_log 1

adb shell am start -n com.oem.nav/.MainActivity
adb shell input keyevent KEYCODE_HOME
adb shell am start -n com.oem.nav/.TestActivity
# 预期：成功；日志出现 BgStartPolicy: allow activity pkg=com.oem.nav
adb logcat -s BgStartPolicy
```

### 7.3 验证「没误放行」

```bash
adb shell setprop persist.sys.ams.demo.bg_allow_pkgs "com.oem.nav"
# 用非白名单包做同样操作，预期仍被拦截
adb shell am start -n com.example.other/.TestActivity
adb logcat -s ActivityTaskManager | grep "Background activity start"
```

### 7.4 验证 Service 链

```bash
# targetSdk >= O 的应用，后台起 Service 默认会被 DELAYED
adb shell am start-foreground-service -n com.oem.tbox/.SyncService
adb logcat -s ActivityManager | grep -iE "start service|background"
# 打开白名单后再试，预期直接 START_SUCCESS
adb shell dumpsys activity services com.oem.tbox | grep -E "ServiceRecord|startRequested"
```

### 7.5 看原生白名单是否生效

```bash
adb shell dumpsys deviceidle whitelist
adb shell dumpsys activity settings | grep -iE "background|allowlist"
adb shell appops get com.oem.nav RUN_ANY_IN_BACKGROUND
```

时延回归（P4）：冷启动 20 次取 `am start -W` 的 `TotalTime` P95，开关前后差值 ≤ 2ms。若超出，说明判定点出现了非预期开销（如在热路径读 `Settings`）。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 加了白名单 Activity 仍被拦 | 只改了 Service 链 | 看日志是 `Background activity start` 还是 `APP_START_MODE` | 补 5.3 的 ActivityStarter 注入 |
| Service 仍 DELAYED | 应用 targetSdk ≥ O 且走了 rigid 分支 | `dumpsys package <pkg> \| grep targetSdk` | 确认白名单命中（打日志）或改用 `backgroundAllowlistUid` |
| `setprop` 后无效果 | SELinux 拒绝 | `logcat -b all \| grep avc` | 补 sepolicy，或改用 `ro.` 属性 |
| 白名单包全放行但子进程仍被拦 | 子进程包名不同（`:remote`） | `ps -A \| grep <pkg>`；日志看 `callingPackage` | 把子进程包名也加入清单，或改按 uid 判定 |
| 开机阶段白名单不生效 | 判定早于属性加载 | 日志时间戳对比 `boot_progress_ams_ready` | 量产用 XML 在 `systemReady` 前加载 |
| 应用自检说受限 | 未同步 `isBackgroundRestricted` | `appops get <pkg> RUN_ANY_IN_BACKGROUND` | 打开 `bg_allow_appops` |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 白名单被第三方利用 | 高 | 属性可被有权限的进程修改 | 量产改 XML + 签名校验；属性名不公开 |
| BAL 热路径变慢 | 中 | 每次 startActivity 多一次查表 | 只查 `ArraySet`，无 IO；P4 卡 2ms |
| 放行后链式唤醒 | 中 | 白名单应用拉起其它应用 | 只放行「目标包」，不放行「它拉起的包」 |
| 掩盖真实限制问题 | 中 | 白名单排查时误判为「系统 bug」 | 日志必须带 `BgStartPolicy` 前缀 |

回退：

```bash
# 1) 关闭全部开关（立即生效）
adb shell setprop persist.sys.ams.demo.bg_allow 0
adb shell setprop persist.sys.ams.demo.bg_allow_pkgs ""
adb shell setprop persist.sys.ams.demo.bg_allow_log 0

# 2) 验证：行为与原生一致
adb shell am start -n com.oem.nav/.TestActivity   # 应重新被拦截
adb logcat -s ActivityTaskManager | grep "Background activity start"

# 3) 彻底回退
adb push <原版>/services.jar /system/framework/ && adb reboot
```

硬要求：属性为 0 时，`allowActivity` / `allowService` 第一行返回 false，`ActivityStarter` 与 `getAppStartModeLOSP` 的行为与原生逐字节一致。

---

## 十、延伸问答

### Q1：为什么「给应用加白名单」有时 Activity 能起、有时不能？

**考点**：两条链的区分。

**答案**：

- Activity 走 `ActivityStarter.shouldAbortBackgroundActivityStart`（行 1278），Service 走 `ActivityManagerService.getAppStartModeLOSP`（行 6184），两者判定条件与白名单完全不同。
- 只改 `getAppStartModeLOSP` 时，Service 能起，但 Service 里再 `startActivity` 仍会被 BAL 拦。
- 只改 `ActivityStarter` 时，Activity 能起，但目标进程若没起来，先触发的 `startService` 仍可能被 DELAYED。

**加分项**：`ActiveServices.java` 行 1289 只是 `getAppStartModeLOSP` 的调用方，方法本体在 AMS——旧资料写「在 ActiveServices 里改」已经过时。

### Q2：`Bal` 是什么？它和功耗模式有关系吗？

**考点**：是否被网文误导。

**答案**：

- 本基线 `getBalAppSwitchesState`（`ActivityTaskManagerService.java` 行 2273）返回 `mAppSwitchesState`，取值是 `APP_SWITCH_DISALLOW/FG_ONLY/ALLOW`（行 498-504）。
- BAL = Background Activity Launch，与 `PowerManagerService` 无关。
- `grep -rn 'BalancedPowerMode' frameworks/base` 在本基线**无结果**，该类不存在。

**加分项**：`restrictedBgActivity` 为 true 时不会 `resumeAppSwitches`（`ActivityStarter.java` 行 1212），这是 BAL 与 app switch 状态机的耦合点。

### Q3：`backgroundAllowlistUid` 和 `deviceidle whitelist` 有什么区别？

**考点**：是否读过两套白名单。

**答案**：

- `backgroundAllowlistUid`（AMS 行 6812）把 appId 加进 `mBackgroundAppIdAllowlist`，只影响 `uidOnBackgroundAllowlistLOSP`（行 6162/6776），即 **Service 链**。
- `deviceidle whitelist` 进的是 `mDeviceIdleAllowlist`，被 `isOnDeviceIdleAllowlistLOSP`（行 6250）查询，同时影响 **Doze 与 Service 链**（行 6171）。
- 两者都是 `int[]` + 二分/线性查找，成本极低；都只允许 system uid 或有权限的 shell 修改。

**加分项**：`mBackgroundAppIdAllowlist` 默认只有 `BLUETOOTH_UID`（行 819-821），说明 AOSP 对「非持久应用的后台放行」极其克制。

### Q4：车机要求「语音助手随时能被唤醒并弹界面」，合规方案是什么？

**考点**：综合选型。

**答案**：

- 首选：语音助手自身是系统预置应用，申请 `START_ACTIVITIES_FROM_BACKGROUND` 权限（`ActivityStarter.java` 行 1425-1433 检查），零代码改动。
- 次选：若权限拿不到，用 `deviceidle whitelist` + `backgroundAllowlistUid` 解决「服务常在」，再由服务发 `PendingIntent`（token 路径，行 150-170）拉起界面。
- 兜底：才改 `ActivityStarter` 白名单，且必须配签名校验与灰度。
- 验收：P2（非白名单拦截率 100%）与 P5（误放行 0）必须同时满足。

**加分项**：`START_ACTIVITIES_FROM_BACKGROUND` 是 signature 级权限，第三方拿不到，这也是它能作为「合规通道」的原因。

---

> **与其它文档的衔接**：Service 启动与 `APP_START_MODE` 的完整语义见 `ams/03`；后台限制的分级与 `AppRestrictionController` 见 `ams/10`；白名单放行后的保活见 `05_process_keepalive`；开机阶段白名单窗口见 `01_boot_opt`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
