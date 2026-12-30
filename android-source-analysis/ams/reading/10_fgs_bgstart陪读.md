# 前台服务与后台启动限制 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/10_fgs_bgstart/前台服务与后台启动限制.md`](../10_fgs_bgstart/前台服务与后台启动限制.md)（设计权衡、Top10 面试题、模块关系看专题；本文只负责读码路线与提问脚本）
> **前置知识**：知道 `startService` / `startForegroundService` 的区别；知道 `ServiceRecord` 是服务端的服务记录；知道 `CompatChanges` 按 uid/targetSdk 灰度。
> **预计时长**：约 120–150 分钟（5 个 Stage；Stage 3、Stage 4 是两条不同的时间闸，务必连续读完再对照）。
> **源码基线**：`源码根目录`（Git Bash 前缀 `/path/to/aosp`）；下列行号均在该基线亲自 Grep/Read 核实。
> **一句话路线**：先记两道时间闸 → 看 `startServiceLocked` 总闸门 → 读四态门禁 → 走 FGS 契约与超时 → 拆分层框架与临时白名单。

**全景时序图**：

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant AS as ActiveServices
    participant AMS as ActivityManagerService
    participant FGS as FgService
    participant AH as AnrHelper
    participant ARC as AppRestrictionController
    Caller->>AS: startServiceLocked 行 683
    AS->>AS: setFgsRestrictionLocked 行 717-718
    AS->>AMS: getAppStartModeLOSP 行 790-791
    AMS-->>AS: 返回 NORMAL 或 DELAYED 或 DISABLED
    alt fgRequired 被拒 行 742-758
        AS-->>Caller: 抛 ForegroundServiceStartNotAllowedException 行 753-754
    else 普通后台门禁 行 785-818
        AS-->>Caller: 静默 null 或返回问号组件名 行 797-816
    end
    AS->>AS: scheduleServiceForegroundTransitionTimeoutLocked 行 5859
    AS->>AS: 发 SERVICE_FOREGROUND_TIMEOUT_MSG 行 5863
    FGS->>AS: startForeground
    AS->>AS: setServiceForegroundInnerLocked 行 1799
    AS->>AS: removeMessages 撤销超时 行 1860-1861
    AS->>AS: serviceForegroundTimeout 行 5784
    AS->>AS: stopServiceLocked 行 5801
    AS->>AH: serviceForegroundTimeoutANR 行 5818
    AS->>AS: serviceForegroundCrash 行 5838
    ARC->>ARC: calcAppRestrictionLevel 行 1740
    Note over AS: 契约超时 30 秒 行 232 与 ANR 延迟 10 秒 行 234
```

**看图要点**：`startServiceLocked` 先过 FGS 限制评估与后台门禁，再把契约定时器挂到 30 秒；`startForeground` 成功会撤销超时消息，没兑现则超时后走 `stopServiceLocked` 加 10 秒后的 ANR，另一条 crash 路径来自 `bringDownServiceLocked`。

---

## Stage 1：鸟瞰——常量表与总入口

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerConstants.java` 行 232、234、669、675
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActiveServices.java` 行 217、344、352、683-758
- **打开 3**：同文件行 785-818

**先看什么（带着问题）**：
1. FGS 契约超时和 ANR 延迟分别是多少？定义在哪个类？
2. `startServiceLocked` 里先做 FGS 限制评估还是先做后台门禁？
3. `fgRequired` 被拒时返回 null 还是抛异常，由什么决定？
4. 哪些 FGS 类型的通知不允许延迟显示？

**答案要点（读完核对）**：
1. 两道时间闸：`DEFAULT_SERVICE_START_FOREGROUND_TIMEOUT_MS = 30 * 1000`（行 232）、`DEFAULT_SERVICE_START_FOREGROUND_ANR_DELAY_MS = 10 * 1000`（行 234）；运行时分别由 `mServiceStartForegroundTimeoutMs`（行 669）与 `mServiceStartForegroundAnrDelayMs`（行 675）承载，可被 DeviceConfig 改（行 1492/1499）。**不是 5 秒。**
2. 两个变更 ID：`FGS_BG_START_RESTRICTION_CHANGE_ID = 170668199L`（行 344）、`FGS_START_EXCEPTION_CHANGE_ID = 174041399L`（行 352）。
3. `startServiceLocked`（行 683）：行 717-718 先 `setFgsRestrictionLocked` 评估本次启动；行 728 `bgLaunch = !mAm.isUidActiveLOSP(...)`；行 733-740 严格后台限制时 `forcedStandby = true`。
4. `fgRequired` 被拒分支在行 742-758：`mAllowStartForeground == REASON_DENIED && isBgFgsRestrictionEnabled(r)` 时，行 749 弹受限通知、行 753-754 若变更开启则抛 `ForegroundServiceStartNotAllowedException`，否则行 756 静默 `return null`。
5. **后台门禁**在行 785-818：`forcedStandby || (!r.startRequested && !fgRequired)` 时调 `getAppStartModeLOSP`（行 790-791）；只有 `NORMAL` 放行（行 792），`DELAYED` 或 `forceSilentAbort` 静默返回 null（行 797-800），否则返回 `"?"` 组件名告知后台（行 816）。
6. 立即显示掩码 `FGS_IMMEDIATE_DISPLAY_MASK`（行 217）包含媒体播放/电话/连接设备/投屏。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant AS as ActiveServices
    participant AMS as ActivityManagerService
    participant C as ActivityManagerConstants
    Note over C: 契约超时 30 秒 行 232 与 ANR 延迟 10 秒 行 234
    Caller->>AS: startServiceLocked 行 683
    AS->>AS: setFgsRestrictionLocked 行 717-718
    AS->>AS: bgLaunch 取反 mAm.isUidActiveLOSP 行 728
    AS->>AS: 严格后台限制 forcedStandby true 行 733-740
    alt mAllowStartForeground 为 REASON_DENIED 且限制开启 行 742-758
        AS->>AS: 弹受限通知 行 749
        alt FGS_START_EXCEPTION_CHANGE_ID 开启
            AS-->>Caller: 抛 ForegroundServiceStartNotAllowedException 行 753-754
        else 变更未开启
            AS-->>Caller: 静默 return null 行 756
        end
    else 后台门禁 行 785-818
        AS->>AMS: getAppStartModeLOSP 行 790-791
        alt 返回 NORMAL
            AS->>AS: 放行 行 792
        else DELAYED 或 forceSilentAbort
            AS-->>Caller: 静默 return null 行 797-800
        else 其他受限
            AS-->>Caller: 返回问号组件名 行 816
        end
    end
    Note over AS: FGS_IMMEDIATE_DISPLAY_MASK 行 217 含媒体播放电话连接设备投屏
```

**看图要点**：`fgRequired` 被拒的两种表现由 `FGS_START_EXCEPTION_CHANGE_ID` 决定（抛异常还是静默 null），而后台普通门禁只认 `NORMAL` 放行。

**自测问题**：
- Q1-1：后台普通服务被拒和 FGS 被拒，返回形式有什么不同？（前者 null 或问号组件名；后者可能抛异常）
- Q1-2：30 秒和 10 秒分别是什么？（契约超时与超时后的 ANR 延迟）

---

## Stage 2：四态门禁——`getAppStartModeLOSP`

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 6103、6151、6180、6184-6244
- **打开 2**：`源码根目录\frameworks\base\services\core\java\android\app\ActivityManager.java`（方法级检索 `APP_START_MODE_NORMAL` / `APP_START_MODE_DELAYED` / `APP_START_MODE_DISABLED`）

**先看什么（带着问题）**：
1. 什么条件下才进入限制分支？uid 在前台时走哪条路？
2. instant app（ephemeral）为什么直接 `DISABLED`？
3. `DELAYED` 为什么有时又放行？
4. `appRestrictedInBackgroundLOSP` 与 `appServicesRestrictedInBackgroundLOSP` 的调用区别是什么？

**答案要点（读完核对）**：
1. 方法定义在 AMS 行 6184（**不是 ActiveServices**）：行 6186 `isPendingTopUid` 直接 `NORMAL`；行 6193 进入限制分支的条件是 `uidRec == null || alwaysRestrict || forcedStandby || uidRec.isIdle()`；不满足则行 6243 返回 `NORMAL`。
2. 行 6202-6204：ephemeral（instant app）直接 `APP_START_MODE_DISABLED`，完全禁止后台运行。
3. 行 6213-6216：`alwaysRestrict` 为真走 `appRestrictedInBackgroundLOSP`（行 6103），否则走 `appServicesRestrictedInBackgroundLOSP`（行 6151）。
4. 行 6223-6237：`DELAYED` 且 `callingPid` 对应进程不在后台（`!isProcStateBackground`）时，为兼容旧应用返回 `NORMAL`。
5. 调用点在 `ActiveServices.java` 行 790-791；`ActivityManager` 中定义了 `APP_START_MODE_*` 常量，可用 Grep 自行定位（本 Stage 只要求理解四态语义，不背行号）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AS as ActiveServices
    participant AMS as ActivityManagerService
    AS->>AMS: getAppStartModeLOSP 行 6184
    alt isPendingTopUid 行 6186
        AMS-->>AS: 返回 APP_START_MODE_NORMAL
    end
    alt uidRec 为 null 或 alwaysRestrict 或 forcedStandby 或 uidRec.isIdle 行 6193
        alt ephemeral instant app 行 6202-6204
            AMS-->>AS: 返回 APP_START_MODE_DISABLED
        else alwaysRestrict 为真 行 6213-6216
            AMS->>AMS: appRestrictedInBackgroundLOSP 行 6103
        else 其他
            AMS->>AMS: appServicesRestrictedInBackgroundLOSP 行 6151
        end
        alt 结果为 DELAYED 且 callingPid 进程不在后台 行 6223-6237
            AMS-->>AS: 兼容返回 NORMAL
        else
            AMS-->>AS: 返回 DELAYED
        end
    else 不满足限制条件 行 6243
        AMS-->>AS: 返回 NORMAL
    end
    Note over AMS: ActivityManager 定义 APP_START_MODE_ 常量
```

**看图要点**：进入限制分支的总条件是行 6193 的四个或；instant app 直接 `DISABLED`，`DELAYED` 在调用方进程不在后台时会兼容放行成 `NORMAL`。

**自测问题**：
- Q2-1：uid 处于 idle 但发起方在前台，`DELAYED` 会被放行吗？（会，行 6223-6237 的兼容分支）
- Q2-2：`getAppStartModeLOSP` 的定义在哪个文件？（AMS；ActiveServices 只是调用点）

---

## Stage 3：FGS 契约——`startForeground` 的校验链

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActiveServices.java` 行 1799-1882（`setServiceForegroundInnerLocked`）
- **打开 2**：同文件行 217、2258、2280、2308（`mFgsNotificationDeferred`）
- **打开 3**：同文件行 6423-6447（`setFgsRestrictionLocked` 定义）、6482、6722、6802（豁免原因）

**先看什么（带着问题）**：
1. `id == 0` 的分支在哪里？`id != 0` 时依次做哪些校验？
2. `foregroundServiceType` 为什么要校验是 manifest 声明类型的子集？
3. 调用 `startForeground()` 后，超时消息是在哪里撤销的？
4. 哪些豁免原因让 FGS 启动被允许？

**答案要点（读完核对）**：
1. `setServiceForegroundInnerLocked` 定义在行 1799；`id != 0` 分支从行 1801 开始，`notification == null` 直接抛 `IllegalArgumentException`（行 1802-1804）。`id == 0` 走文件后段的停止前台逻辑（方法级描述，按方法内 `else` 分支定位）。
2. instant app 用 `OP_INSTANT_APP_START_FOREGROUND` AppOps 判定（行 1806-1826）；普通 app 且 `targetSdk >= P` 时强制 `FOREGROUND_SERVICE` 权限（行 1828-1832）。
3. 类型校验：行 1834-1839 把 `FOREGROUND_SERVICE_TYPE_MANIFEST` 替换为 manifest 声明值；行 1840-1848 要求 `(foregroundServiceType & manifestType) == foregroundServiceType`，否则抛 `IllegalArgumentException`——防止声明敏感类型却没对应权限。
4. 契约兑现：行 1853-1862 在 `r.fgRequired` 为真时清 `fgRequired` / `fgWaiting` 并 `removeMessages(SERVICE_FOREGROUND_TIMEOUT_MSG, r)`。
5. AppOps `OP_START_FOREGROUND` 校验在行 1867-1882；`MODE_IGNORED` 静默忽略，`default` 抛 `SecurityException`。
6. 通知延迟：`startFgsDeferralTimerLocked`（行 2280）与 `mFgsNotificationDeferred = true`（行 2308）控制；`FGS_IMMEDIATE_DISPLAY_MASK`（行 217）在行 2258 用于豁免延迟。
7. 限制评估方法 `setFgsRestrictionLocked` 定义在行 6423（Stage 1 看到的行 717 只是调用点）；豁免评估见 `shouldAllowFgsWhileInUsePermissionLocked`（行 6482）与 `shouldAllowFgsStartForegroundNoBindingCheckLocked`（行 6722），行 6802 处理 `FAKE_TEMP_ALLOW_LIST_ITEM`。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Caller as 应用进程
    participant AS as ActiveServices
    participant AO as AppOps
    Caller->>AS: startForeground
    AS->>AS: setServiceForegroundInnerLocked 行 1799
    alt id 不等于 0
        alt notification 为 null
            AS-->>Caller: 抛 IllegalArgumentException 行 1802-1804
        end
        AS->>AO: instant app 判定 OP_INSTANT_APP_START_FOREGROUND 行 1806-1826
        AS->>AS: targetSdk 大于等于 P 强制 FOREGROUND_SERVICE 权限 行 1828-1832
        AS->>AS: 替换 FOREGROUND_SERVICE_TYPE_MANIFEST 行 1834-1839
        alt foregroundServiceType 非 manifestType 子集 行 1840-1848
            AS-->>Caller: 抛 IllegalArgumentException
        end
        AS->>AS: 清 fgRequired fgWaiting 并 removeMessages 行 1853-1862
        AS->>AO: OP_START_FOREGROUND 校验 行 1867-1882
        AS->>AS: 检查 FGS_IMMEDIATE_DISPLAY_MASK 行 2258
        AS->>AS: startFgsDeferralTimerLocked 行 2280 置 mFgsNotificationDeferred 行 2308
    else id 等于 0
        AS->>AS: 停止前台逻辑
    end
    Note over AS: 豁免评估 shouldAllowFgsWhileInUsePermissionLocked 行 6482 与 行 6722
```

**看图要点**：`startForeground` 的校验链依次是 null 通知、权限、manifest 类型子集、AppOps；兑现契约在行 1853-1862 清标记并撤销超时消息。

**自测问题**：
- Q3-1：为什么类型必须是 manifest 声明类型的子集？（隐私：防止声明 camera/mic/location 却没申请权限）
- Q3-2：`startForeground()` 成功后，超时消息怎么被撤销？（行 1860-1861 `removeMessages`）

---

## Stage 4：超时链——别把 ANR 和 Crash 搞混

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActiveServices.java` 行 5859-5868（调度）、行 5784-5820（超时处理）、行 5838-5846（crash）、行 4590 与 4644-4669（`bringDownServiceLocked` 中的 fgRequired 分支）
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 1529、1531、1725-1735

**先看什么（带着问题）**：
1. 超时消息发出时，哪一行设置 `fgWaiting = true`？
2. 超时后是 `bringDownServiceLocked` 还是 `stopServiceLocked`？
3. `SERVICE_FOREGROUND_CRASH_MSG` 到底在哪里入队？
4. `ForegroundServiceDidNotStartInTimeException` 由哪个方法抛出？

**答案要点（读完核对）**：
1. 调度：`scheduleServiceForegroundTransitionTimeoutLocked`（行 5859）在行 5863 发出 `SERVICE_FOREGROUND_TIMEOUT_MSG`，行 5866 置 `r.fgWaiting = true`，行 5867 延迟 `mServiceStartForegroundTimeoutMs`（默认 30s）。
2. 超时：`serviceForegroundTimeout`（行 5784）在行 5787 再确认 `fgRequired && fgWaiting`，行 5800 清 `fgWaiting`，**行 5801 调 `stopServiceLocked(r, false)`**（定义在行 1220）；随后行 5807-5814 发 `SERVICE_FOREGROUND_TIMEOUT_ANR_MSG`，延迟 10s。
3. ANR 消息常量在 AMS 行 1529，crash 消息常量在行 1531；AMS `handleMessage` 行 1725-1735 分别转 `serviceForegroundTimeoutANR`（行 5818 → `AnrHelper.appNotResponding`）与 `serviceForegroundCrash`。
4. **Crash 消息另有来源**：`bringDownServiceLocked`（行 4590）里的 `fgRequired` 分支（行 4644-4669）在行 4662 入队 `SERVICE_FOREGROUND_CRASH_MSG`。也就是说「未兑现契约被强停」时会发 crash 消息，而超时处理的直接动作是 `stopServiceLocked` + ANR 消息。
5. `serviceForegroundCrash`（行 5838-5846）经 `crashApplicationWithTypeWithExtras` 抛出 `ForegroundServiceDidNotStartInTimeException`。
6. 调试时若看到专题里写「bringDownServiceLocked + 延迟 10s 发 crash」，要按本基线纠正为上述两条路径。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AS as ActiveServices
    participant AMS as ActivityManagerService
    participant AH as AnrHelper
    participant Caller as 应用进程
    AS->>AS: scheduleServiceForegroundTransitionTimeoutLocked 行 5859
    AS->>AS: 发 SERVICE_FOREGROUND_TIMEOUT_MSG 行 5863
    AS->>AS: r.fgWaiting true 行 5866
    AMS->>AS: serviceForegroundTimeout 行 5784
    AS->>AS: 再确认 fgRequired 与 fgWaiting 行 5787
    AS->>AS: 清 fgWaiting 行 5800
    AS->>AS: stopServiceLocked r false 行 5801
    AS->>AS: 发 SERVICE_FOREGROUND_TIMEOUT_ANR_MSG 延迟 10 秒 行 5807-5814
    AMS->>AS: serviceForegroundTimeoutANR 行 5818
    AS->>AH: appNotResponding
    alt 未兑现契约被强停
        AS->>AS: bringDownServiceLocked fgRequired 分支 行 4644-4669
        AS->>AMS: 入队 SERVICE_FOREGROUND_CRASH_MSG 行 4662
        AMS->>AS: serviceForegroundCrash 行 5838
        AS-->>Caller: 抛 ForegroundServiceDidNotStartInTimeException 行 5843
    end
    Note over AMS: 消息常量在 AMS 行 1529 与行 1531
```

**看图要点**：本基线超时路径是 `serviceForegroundTimeout` 行 5801 调 `stopServiceLocked` 再延迟 10 秒发 ANR 消息；`SERVICE_FOREGROUND_CRASH_MSG` 由 `bringDownServiceLocked` 行 4662 入队，是另一条路径。

**自测问题**：
- Q4-1：30 秒超时后等 10 秒，会发生什么？（触发 ANR，`AnrHelper.appNotResponding`）
- Q4-2：`SERVICE_FOREGROUND_CRASH_MSG` 是谁入队的？（`bringDownServiceLocked` 的 fgRequired 分支，行 4662）

---

## Stage 5：分层框架与临时白名单

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppRestrictionController.java` 行 195、1523、1740、1808、2154、3098-3102
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppFGSTracker.java` 行 781、792、799、824、829、834、839、939
- **打开 3**：`源码根目录\frameworks\base\core\java\android\app\ActivityManager.java` 行 982-1035（`RESTRICTION_LEVEL_*`）
- **打开 4**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 1251、1279、1282、6270、15988-16018、16025-16048

**先看什么（带着问题）**：
1. 为什么说限制是「分层框架」而不是散装 if？
2. 长时后台 FGS 的默认阈值是多少？哪些类型更短？
3. `RESTRICTION_LEVEL_*` 的取值范围是什么？谁取最大值？
4. PendingIntent 间接启动靠什么放行？

**答案要点（读完核对）**：
1. `AppRestrictionController`（行 195）在 `initAppStateTrackers`（行 1523，实现在行 3098）注册 `AppFGSTracker`（行 3102）等多个 tracker；`calcAppRestrictionLevel`（行 1740）→ `calcAppRestrictionLevelFromTackers`（行 1808）取最大等级 → `applyRestrictionLevel`（行 2154）落地。
2. `ActivityManager` 中等级值：UNRESTRICTED=10（行 982）、EXEMPTED=20（行 992）、ADAPTIVE_BUCKET=30（行 1004）、RESTRICTED_BUCKET=40（行 1012）、BACKGROUND_RESTRICTED=50（行 1020）、HIBERNATION=60（行 1028）、MAX=100（行 1035）。
3. `AppFGSTracker.AppFGSPolicy`（行 781）：`KEY_BG_FGS_LONG_RUNNING_WINDOW`（行 792，默认 `ONE_DAY` 行 824）、`KEY_BG_FGS_LONG_RUNNING_THRESHOLD`（行 799，默认 `20 * ONE_HOUR` 行 829）、媒体播放 `4 * ONE_HOUR`（行 834）、定位 `4 * ONE_HOUR`（行 839）；超限走 `onLongRunningFgs`（行 939）。
4. 临时白名单：`mPendingTempAllowlist`（AMS 行 1251）、`mFgsStartTempAllowList`（行 1279）、`FAKE_TEMP_ALLOW_LIST_ITEM`（行 1282）；`isAllowlistedForFgsStartLOSP`（行 6270）查询；`tempAllowlistForPendingIntentLocked`（行 15988）在行 16018 调 `tempAllowlistUidLocked`（定义行 16025），另有 `pushTempAllowlist`（行 16048）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ARC as AppRestrictionController
    participant FGS as AppFGSTracker
    participant AMS as ActivityManagerService
    participant Caller as 调用方
    ARC->>ARC: initAppStateTrackers 行 1523
    ARC->>FGS: 注册 tracker 行 3102
    ARC->>ARC: calcAppRestrictionLevel 行 1740
    ARC->>FGS: calcAppRestrictionLevelFromTackers 取最大等级 行 1808
    FGS->>FGS: KEY_BG_FGS_LONG_RUNNING_THRESHOLD 默认 20 小时 行 799 行 829
    FGS->>FGS: 媒体播放与定位各 4 小时 行 834 行 839
    FGS->>ARC: 超限 onLongRunningFgs 行 939
    ARC->>ARC: applyRestrictionLevel 行 2154
    Caller->>AMS: tempAllowlistForPendingIntentLocked 行 15988
    AMS->>AMS: tempAllowlistUidLocked 行 16018 行 16025
    AMS->>AMS: isAllowlistedForFgsStartLOSP 查询 行 6270
    Note over ARC: RESTRICTION_LEVEL_ 取值 10 到 100 行 982-1035
```

**看图要点**：限制是分层框架——多个 tracker 各自算等级、取最大值后落地；临时白名单在 AMS 一侧给 PendingIntent 间接启动放行。

**自测问题**：
- Q5-1：`RESTRICTION_LEVEL_HIBERNATION` 的数值是多少？（60）
- Q5-2：后台 FGS 默认多久算「长时」？（20 小时；媒体播放/定位 4 小时）

---

## 卡点清单（最容易看漏/看错）

1. **两道时间闸不要混**：契约超时 30s（ActivityManagerConstants 行 232），超时后的 ANR 延迟 10s（行 234）。
2. **超时路径本基线已变化**：专题里写的 `bringDownServiceLocked` + `SERVICE_FOREGROUND_CRASH_MSG` 不准确；本基线是 `serviceForegroundTimeout` 行 5801 `stopServiceLocked` + 行 5808 ANR 消息，crash 消息由 `bringDownServiceLocked` 行 4662 入队。
3. **方法定义位置别找错**：`getAppStartModeLOSP` 定义在 AMS 行 6184，ActiveServices 行 790 只是调用；`setFgsRestrictionLocked` 定义在 ActiveServices 行 6423，行 717 只是调用。
4. **`tempAllowlistUidLocked` 签名不同**：本基线在 AMS 行 16025，签名是 `(targetUid, duration, reasonCode, reason, type, callingUid)`，与专题里列举的长参数版本不同——按方法名对齐，不要照抄参数列表。
5. **厂商定制注入点真实存在**：AMS 行 429-435 导入 `AmsExt` / `AnrManager` / `MtkSystemServer`，字段 `mAmsExt`（行 771）、`mAnrManager`（行 797）；`ActiveServices.java` 行 4268-4276 有 DuraSpeed 抑制服务启动的厂商分支（`persist.vendor.duraspeed.support`）。对比 AOSP 时这些位置会不一样。
6. **Native 边界**：`OP_START_FOREGROUND` 的 AppOps 判定、`CompatChanges.isChangeEnabled` 的灰度逻辑只在调用点说明，不展开内部实现。
7. **Activity 是另一条链**：后台启动 Activity 由 `ActivityStarter.shouldAbortBackgroundActivityStart` 单独判定，不在本文主线。

---

## 通关标准

- 能讲出主链：`startServiceLocked` → `setFgsRestrictionLocked` → `getAppStartModeLOSP` 四态门禁 → 契约定时器 → `startForeground` 校验/撤销 → 超时后 ANR/crash。
- 能在源码里指出三个关键分支：FGS 被拒抛异常还是静默（行 753-756）、`DELAYED` 兼容放行（AMS 行 6223-6237）、冻结期间/受限时的豁免（行 6482/6722）。
- 能回答全部 10 道自测题，并说清 30s/10s、ANR/crash 两条路径的区别。

---

## 回到专题

- 回看设计要点：专题 `## 1. 功能说明与设计理念`（1.4 五个设计点）
- 回看代码剖析：专题 `## 2. 核心代码剖析`（2.1 总闸门、2.2 四态、2.4 超时、2.5 豁免）
- 回看时序图：专题 `## 3. 执行流程`（3.1 后台门禁、3.2 契约超时）
- 回看面试答案：专题 `## 4. 大厂面试题 Top 10`（Q1/Q2/Q3/Q7）
- 回看易错点：专题 `## 8. 教学专家补充`（8.1 易错点，注意以本文卡点清单为准）

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
