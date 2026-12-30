# AMS 深度定制实战 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/13_customization/ActivityManagerService深度定制实战.md`](../13_customization/ActivityManagerService深度定制实战.md)（案例全文、风险清单、模块关系看专题；本文只负责读码路线与提问脚本）
> **前置知识**：读过 `ams/01`、`ams/03`、`ams/08`、`ams/09`、`ams/10`、`ams/12` 的机制；知道 system_server 是 AMS 的宿主进程；知道改系统代码必须有开关与回退。
> **预计时长**：约 90–120 分钟（5 个 Stage；路线固定为「hook 点表格 → 一个完整案例 → demo 代码 → 护栏 → 举一反三」）。
> **源码基线**：`源码根目录`（Git Bash 前缀 `/path/to/aosp`）；下列行号均在该基线亲自 Grep/Read 核实。
> **一句话路线**：先看六职责面 hook 表 → 只用案例 2 走一遍完整决策 → 对照 `ams/demos/02_bg_whitelist` 找落点偏差 → 补上开关/锁/监控护栏 → 把其余 hook 点逐项映射到源码。

**全景时序图**：

```mermaid
sequenceDiagram
    participant Dev as 开发者
    participant SS as SystemServer
    participant AMS as ActivityManagerService
    participant ARC as AppRestrictionController
    participant BLD as Build
    participant WD as Watchdog
    participant UC as UserController
    participant OA as OomAdjuster
    Dev->>SS: 读六职责面 hook 点表格
    SS->>AMS: mActivityManagerService.systemReady 行 2883
    AMS->>AMS: systemReady 行 8219
    Note over SS: PHASE_THIRD_PARTY_APPS_CAN_START 600 行 112 与 PHASE_BOOT_COMPLETED 1000 行 121
    Dev->>AMS: 案例 2 落点 getAppStartModeLOSP 行 6184
    AMS-->>Dev: 白名单命中返回 APP_START_MODE_NORMAL
    ARC->>ARC: calcAppRestrictionLevel 行 1740 与 applyRestrictionLevel 行 2154
    Dev->>Dev: 对照 demo 落点纠错 改 AMS 不改 ActiveServices
    Dev->>AMS: 核查厂商注入点 mAmsExt 行 771 与 mAnrManager 行 797
    Dev->>BLD: 查 HW_TIMEOUT_MULTIPLIER 行 1226-1227
    BLD-->>WD: 行 779 参与 Watchdog 超时计算
    Dev->>UC: 映射 USER_SWITCH_TIMEOUT_MS 行 149 与屏障 行 1997
    Dev->>OA: 映射冻结白名单 isFreezeWhitelisted 行 1501
    Dev->>Dev: 套护栏 persist.sys.demo. 开关 默认关闭可回退
```

**看图要点**：定制路线固定是「查 hook 点表 → 走案例 2 决策链 → 对照 demo 纠错落点 → 补开关/锁/监控护栏 → 映射其余 hook 点」，所有改动优先复用厂商扩展点并带可回退开关。

---

## Stage 1：先读 hook 点表格——把「需求」翻译成「职责面 + 决策点」

- **打开 1**：专题 `ams/13` 的 `## 2. 核心代码剖析：六个职责面的 hook 点`（表格，先完整读一遍，不要跳）
- **打开 2**：`源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 1092、1387、1455、2883
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 8219（`systemReady`）
- **打开 4**：`源码根目录\frameworks\base\services\core\java\com\android\server\SystemService.java` 行 112、121

**先看什么（带着问题）**：
1. 六个职责面分别是什么？同一个需求可能落进几个面？
2. 表格里写的每个 hook，是「决策条件」还是「时序点」？
3. `systemReady` 到底在 AMS 的哪一行？由谁调用？
4. BootPhase 常量定义在哪里、最后一个阶段是什么？

**答案要点（读完核对）**：
1. 六面：启动面、后台限制面、ANR 异常面、多用户面、进程面、监控面。绝大多数定制是「改决策条件（白名单/阈值/超时）」或「改时序（调用顺序/延迟）」。
2. 启动面落点：`SystemServer.startBootstrapServices`（行 1092）、`startCoreServices`（行 1387）、`startOtherServices`（行 1455），`mActivityManagerService.systemReady(...)` 在行 2883；AMS 侧 `systemReady` 定义在行 8219（专题表格写 8218，按源码纠正）。
3. BootPhase：`PHASE_THIRD_PARTY_APPS_CAN_START = 600`（SystemService 行 112）、`PHASE_BOOT_COMPLETED = 1000`（行 121）；SystemServer 中 `startBootPhase` 的推进点见行 2747 / 2751 / 2838 / 2886 / 3015。
4. 读表时要带着「这个 hook 改动后影响谁」的问题：启动面影响所有服务，后台面影响所有 App，进程面影响 LMK 行为，风险从高到低不同。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Dev as 开发者
    participant SS as SystemServer
    participant AMS as ActivityManagerService
    participant SVC as SystemService
    Dev->>SS: startBootstrapServices 行 1092
    SS->>SS: startCoreServices 行 1387
    SS->>SS: startOtherServices 行 1455
    SS->>AMS: mActivityManagerService.systemReady 行 2883
    AMS->>AMS: systemReady 行 8219
    SS->>SVC: startBootPhase 行 2747 行 2751 行 2838 行 2886 行 3015
    SVC-->>SS: PHASE_THIRD_PARTY_APPS_CAN_START 600 行 112
    SVC-->>SS: PHASE_BOOT_COMPLETED 1000 行 121
    Note over Dev: 六职责面 启动 后台限制 ANR 异常 多用户 进程 监控
```

**看图要点**：启动面的 hook 分散在 SystemServer 的三个启动阶段与 `systemReady`，BootPhase 常量来自 `SystemService`，读表时要判断每个 hook 是决策条件还是时序点。

**自测问题**：
- Q1-1：`systemReady` 定义在 AMS 哪一行？（8219）
- Q1-2：`PHASE_BOOT_COMPLETED` 的数值是多少？（1000）

---

## Stage 2：再读一个完整案例——案例 2「后台启动白名单」

- **打开 1**：专题 `ams/13` 的 `## 4. 实战 Top 10` → `### 案例 2：后台启动限制定制（白名单 / 差异策略）`（完整读背景/思路/修改/风险四段）
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActiveServices.java` 行 683、717-718、728-740、785-818（`startServiceLocked` 调用链）
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 6184-6244（`getAppStartModeLOSP` 定义）
- **打开 4**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppRestrictionController.java` 行 195、1740、1808、2154

**先看什么（带着问题）**：
1. 案例 2 到底要改哪个方法的哪个返回值？
2. 白名单判断应该插在「调用方」还是「被调方」？为什么？
3. `APP_START_MODE_NORMAL` / `DELAYED` / `DISABLED` 的返回语义分别是什么？
4. 如果只放行 Service，后台启动 Activity 会跟着放行吗？

**答案要点（读完核对）**：
1. 目标：`getAppStartModeLOSP` 返回 `NORMAL` 才放行。定义位于 **AMS 行 6184**；`ActiveServices.startServiceLocked` 行 790-791 是调用点，行 792 判断 `!= NORMAL` 进入拒绝分支。
2. 插入点应在被调用的 AMS 方法内（行 6184 开头或行 6193 限制分支前），命中白名单直接返回 `APP_START_MODE_NORMAL`；这样所有调用方（包括 bind/其他路径）统一生效。
3. AMS 行 6193 是进入限制分支的总条件（`uidRec == null || alwaysRestrict || forcedStandby || uidRec.isIdle()`）；行 6202-6204 instant app 直接 `DISABLED`；行 6213-6216 才去算 `appRestrictedInBackgroundLOSP` / `appServicesRestrictedInBackgroundLOSP`；行 6223-6237 有 `DELAYED` 兼容放行。
4. 分层框架另有 `AppRestrictionController`（行 195）的 `calcAppRestrictionLevel`（行 1740）/ `calcAppRestrictionLevelFromTackers`（行 1808）/ `applyRestrictionLevel`（行 2154）——白名单应明确「绕过四态门禁」还是「降低 restriction level」，两者不是一回事。
5. 后台启动 Activity 走 `ActivityStarter.shouldAbortBackgroundActivityStart` 独立判定，改 Service 门禁不会自动放行 Activity。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant AS as ActiveServices
    participant AMS as ActivityManagerService
    participant ARC as AppRestrictionController
    Caller->>AS: startServiceLocked 行 683
    AS->>AMS: getAppStartModeLOSP 行 790-791
    AMS->>AMS: 白名单插入点 行 6184 开头或行 6193 之前
    alt 命中白名单
        AMS-->>AS: APP_START_MODE_NORMAL
    else 未命中
        AMS->>AMS: 判断 uidRec 为 null 或 alwaysRestrict 或 forcedStandby 或 uidRec.isIdle 行 6193
        AMS->>AMS: instant app 返回 DISABLED 行 6202-6204
        AMS->>AMS: appRestrictedInBackgroundLOSP 或 appServicesRestrictedInBackgroundLOSP 行 6213-6216
        AMS->>AMS: DELAYED 兼容放行 行 6223-6237
    end
    AS->>AS: 行 792 判断不等于 NORMAL 进拒绝分支
    Note over AS: 后台 Activity 走 ActivityStarter.shouldAbortBackgroundActivityStart 独立判定
    ARC->>ARC: calcAppRestrictionLevel 行 1740 与 applyRestrictionLevel 行 2154
```

**看图要点**：白名单要插在 AMS 的 `getAppStartModeLOSP` 方法内而不是调用方 `ActiveServices`，并且要分清「绕过四态门禁」和「降低 restriction level」是两条路径。

**自测问题**：
- Q2-1：案例 2 的白名单插在哪个文件哪个方法？（AMS `getAppStartModeLOSP`，行 6184）
- Q2-2：只放行 Service 会让后台 Activity 也放行吗？（不会，另一条链）

---

## Stage 3：再对照 demo 代码——照抄前先纠错

- **打开 1**：`D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\ams\demos\02_bg_whitelist\后台启动白名单Demo.md`（全文，重点看第 2 节 diff 与第 4 节坑表）
- **打开 2**：回看 Stage 2 的 AMS 行 6184 与 ActiveServices 行 790
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 427、429-435、771、797（厂商注入点）

**先看什么（带着问题）**：
1. demo 的 diff 头写的是哪个文件？与 Stage 2 核实的落点一致吗？
2. demo 里的属性名和验证命令是什么？可回退吗？
3. 厂商扩展点在本基线真实存在吗？优先改主流程还是复用扩展点？
4. demo 的「坑与对策」里哪一条与本基线源码强相关？

**答案要点（读完核对）**：
1. **demo 的 diff 头写的是 `ActiveServices.java`，但本基线 `getAppStartModeLOSP` 定义在 AMS 行 6184**；ActiveServices 行 790 只是调用点。照抄前必须把落点改到 AMS，否则补丁无处可插——这是本 Stage 最重要的纠错。
2. demo 用 `persist.sys.demo.ams_whitelist`（逗号分隔包名）做白名单配置，验证命令含 `adb shell setprop ...` 与 `am start-foreground-service`，并给出「加签名校验」的完整做法；属性开关保证可回退。
3. 本基线确实有厂商注入点：AMS 行 427 导入 `VendorConfig`，行 429-435 导入 MTK `AmsExt` / `AnrManager` / `MtkSystemServer`，字段在行 771（`mAmsExt`）与行 797（`mAnrManager`）。**优先复用扩展点，不要硬改主流程**。
4. demo 坑表里的「只放行 Service 没放行 Activity」与本基线一致（见 Stage 2 Q2-2）；「白名单被滥用」对应源码里的签名校验建议。
5. 回到案例 2 的风险段：白名单要可动态更新、加签名校验，避免误放行恶意应用——与 demo 第 4 节一一对应。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Dev as 开发者
    participant DOC as Demo文档
    participant AS as ActiveServices
    participant AMS as ActivityManagerService
    participant SH as adb shell
    Dev->>DOC: 读 diff 头 ActiveServices.java
    DOC-->>Dev: 落点与 AMS 行 6184 不一致
    Dev->>AS: 回看调用点行 790 只是调用
    Dev->>AMS: 纠正落点 getAppStartModeLOSP 行 6184
    Dev->>AMS: 检查厂商注入点 VendorConfig 行 427 与 AmsExt 行 429-435
    AMS-->>Dev: 字段 mAmsExt 行 771 与 mAnrManager 行 797
    Dev->>DOC: 读配置 persist.sys.demo.ams_whitelist
    Dev->>SH: adb shell setprop
    SH->>Dev: am start-foreground-service 验证
    Dev->>Dev: 对照坑表 只放行 Service 没放行 Activity
    Note over Dev: 优先复用厂商扩展点 不要硬改主流程
```

**看图要点**：对照 demo 的第一件事就是纠错——diff 头写的 `ActiveServices.java` 是调用点，真正的修改落点在 AMS 行 6184；验证靠属性开关加 `am start-foreground-service`。

**自测问题**：
- Q3-1：demo 的落点错误是什么？（把 `getAppStartModeLOSP` 写到 ActiveServices，实际在 AMS 行 6184）
- Q3-2：本基线有哪些厂商扩展字段？（`mAmsExt` 行 771、`mAnrManager` 行 797）

---

## Stage 4：补护栏——开关、锁、监控与超时

- **打开 1**：`源码根目录\frameworks\base\core\java\android\os\Build.java` 行 1226-1227
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AnrHelper.java` 行 37、71、77
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\Watchdog.java` 行 99、193、779
- **打开 4**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 429-435、797、1717

**先看什么（带着问题）**：
1. 改 ANR 超时为什么不直接改死值？官方倍率常量在哪？
2. Watchdog 默认多久？倍率在哪参与计算？
3. MTK 的 `mAnrManager` 在AMS 里介入了哪些消息？
4. 「属性开关 + 可回退」为什么是定制第一原则？

**答案要点（读完核对）**：
1. `Build.HW_TIMEOUT_MULTIPLIER = SystemProperties.getInt("ro.hw_timeout_multiplier", 1)`（行 1226-1227）——调倍率而不是把某个 20s 改成 40s。
2. `AnrHelper`（行 37）的 `appNotResponding` 重载在行 71 / 77；`Watchdog.DEFAULT_TIMEOUT = 60 * 1000`（行 99，debug 版 10s），当前值 `mWatchdogTimeoutMillis`（行 193），行 779 用 `Build.HW_TIMEOUT_MULTIPLIER` 参与计算。
3. 本基线 AMS 行 1717 `mAnrManager.delayMessage(mHandler, msg, SERVICE_TIMEOUT_MSG, ...)`——厂商 ANR 机制确实会拦截超时消息；行 1764 对 `PROC_START_TIMEOUT_MSG` 同理。定制 ANR 时先看这些扩展点。
4. 任何白名单/时序改动都要带 `persist.sys.demo.*` 开关、默认值关闭、可在线回退；否则出问题只能靠改代码回滚。
5. 锁原则：不要在 AMS 锁内做 I/O 或跨进程回调；先定位持锁范围，再把耗时操作移到锁外（方法级准则，具体锁见 `ActivityManagerGlobalLock` / `mProcLock`）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Dev as 开发者
    participant BLD as Build
    participant AH as AnrHelper
    participant WD as Watchdog
    participant AMS as ActivityManagerService
    Dev->>BLD: 查 HW_TIMEOUT_MULTIPLIER 行 1226-1227
    Note over BLD: 调 ro.hw_timeout_multiplier 而不是改死值
    Dev->>AH: appNotResponding 行 71 行 77
    Dev->>WD: DEFAULT_TIMEOUT 60 秒 行 99 与 mWatchdogTimeoutMillis 行 193
    WD->>BLD: 行 779 用 Build.HW_TIMEOUT_MULTIPLIER 参与计算
    Dev->>AMS: 查 mAnrManager.delayMessage 行 1717
    AMS->>AMS: 拦截 SERVICE_TIMEOUT_MSG 行 1717 与 PROC_START_TIMEOUT_MSG 行 1764
    Dev->>Dev: 加 persist.sys.demo. 开关 默认关闭可在线回退
    Dev->>Dev: 锁原则 锁内不做 I O 与跨进程回调
    Note over Dev: 修改后回归多用户 多屏 低内存
```

**看图要点**：改超时优先调官方倍率 `HW_TIMEOUT_MULTIPLIER` 或走厂商 `mAnrManager` 延后拦截，不要改死值；任何改动都要配开关、守住锁原则。

**自测问题**：
- Q4-1：改 ANR 超时的正确姿势是什么？（调 `ro.hw_timeout_multiplier` 或「记录 + 延后弹框」，不改死值）
- Q4-2：Watchdog 默认超时是多少？（60s；debug 版 10s）

---

## Stage 5：举一反三——把剩余 hook 点映射到源码

- **打开 1**：多用户面 `源码根目录\frameworks\base\core\java\android\os\UserManager.java` 行 2035；`源码根目录\frameworks\base\services\core\java\com\android\server\am\UserController.java` 行 149、1808、1951、1964、1997
- **打开 2**：进程面 `源码根目录\frameworks\base\services\core\java\com\android\server\am\OomAdjuster.java` 行 2594、3096、1498-1504；`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessStateRecord.java` 行 466
- **打开 3**：进程面 `源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java` 行 390、396；`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerConstants.java` 行 149、184、791、232
- **打开 4**：监控面 `源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java` 行 98、526、757

**先看什么（带着问题）**：
1. 每个 hook 点改的是「决策条件」还是「阈值/时序」？
2. 哪些常量是 DeviceConfig 动态可配，哪些是写死的资源值？
3. 车机冻结白名单在本基线的真实落点在哪里？
4. 监控面定制为什么风险最低？

**答案要点（读完核对）**：
1. 多用户面：headless 开关 `UserManager.isHeadlessSystemUserMode`（行 2035）；切换超时 `USER_SWITCH_TIMEOUT_MS = 3000`（UserController 行 149）；屏障计数 `AtomicInteger`（行 1964）与归零推进（行 1997）。改超时只影响告警，不会让卡住的观察者自动结束。
2. 进程面：adj 变化入口 `OomAdjuster` 行 2594，冻结决策行 3096；`ProcessStateRecord.setMaxAdj`（行 466）是保活微调点；minfree 数组 `mOomMinFreeLow`（ProcessList 行 390）/ `mOomMinFreeHigh`（行 396）；缓存进程上限 `DEFAULT_MAX_CACHED_PROCESSES = 32`（ActivityManagerConstants 行 149）。
3. **本基线厂商冻结白名单**：`OomAdjuster.java` 行 1498-1504 通过 `mVendorConfig.isFreezeWhitelisted(app.processName)`（行 1501）把指定包设为 `shouldNotFreeze`——这是车机定制的真实范例，比新写一套判定更稳妥。
4. 幽灵进程上限 `MAX_PHANTOM_PROCESSES` 默认 32（ActivityManagerConstants 行 184、字段行 791），可 DeviceConfig 改；FGS 契约超时行 232 同理。
5. 监控面：`AppExitInfoTracker`（行 98）的查询 `getExitInfo`（行 526）与落盘 `schedulePersistProcessExitInfo`（行 757）可直接复用做数据上报——只加统计、不改决策，风险最低。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Dev as 开发者
    participant UM as UserManager
    participant UC as UserController
    participant OA as OomAdjuster
    participant PL as ProcessList
    participant C as ActivityManagerConstants
    participant AET as AppExitInfoTracker
    Dev->>UM: 查 isHeadlessSystemUserMode 行 2035
    Dev->>UC: 查 USER_SWITCH_TIMEOUT_MS 3000 行 149
    Dev->>UC: 查屏障 AtomicInteger 行 1964 与归零 行 1997
    Dev->>OA: 查 adj 入口 行 2594 与冻结决策 行 3096
    Dev->>OA: 查 mVendorConfig.isFreezeWhitelisted 行 1501
    Dev->>PL: 查 mOomMinFreeLow 行 390 与 mOomMinFreeHigh 行 396
    Dev->>C: 查 DEFAULT_MAX_CACHED_PROCESSES 32 行 149 与 MAX_PHANTOM_PROCESSES 行 184 行 791
    Dev->>AET: 查 getExitInfo 行 526 与 schedulePersistProcessExitInfo 行 757
    AET-->>Dev: 只加统计不改决策 风险最低
    Note over Dev: 每个 hook 点判断改决策条件还是改阈值或时序
```

**看图要点**：剩余 hook 点逐一映射到真实源码位置，先判断是决策条件还是阈值/时序，再优先复用已有扩展点与动态配置；监控面只加统计风险最低。

**自测问题**：
- Q5-1：车机冻结白名单在本基线通过哪个类判定？（`VendorConfig`，OomAdjuster 行 1501）
- Q5-2：缓存进程数默认值是多少、定义在哪？（32，ActivityManagerConstants 行 149）

---

## 卡点清单（最容易看漏/看错）

1. **案例 2 的方法在 AMS 不在 ActiveServices**：`getAppStartModeLOSP` 定义行 6184，调用点行 790；demo diff 头写错，照抄前纠正。
2. **AMS `systemReady` 是行 8219**，专题表格的 8218 有偏差。
3. **厂商源码痕迹真实存在**：AMS 行 427（厂商 config）、429-435（MTK 导入）、771/797（扩展字段）、1717/1764（ANR 消息拦截）、OomAdjuster 行 1498-1504（冻结白名单）。定制优先复用，不要另起炉灶。
4. **`tempAllowlistUidLocked` 签名与本基线不同**（AMS 行 16025）——跨专题参考代码时按方法名对齐，勿照抄参数。
5. **混淆「绕过门禁」与「降低限制等级」**：前者改 `getAppStartModeLOSP` 返回值，后者改 `AppRestrictionController` 的 `RESTRICTION_LEVEL_*`，两条路径。
6. **不要弱化兜底**：ANR 无限延长会掩盖真死锁；Watchdog 超时和锁检测必须保留。
7. **Demo 库是配套产物**：`ams/demos/02_bg_whitelist/后台启动白名单Demo.md` 给出完整 diff + 验证 + 排错表；本文不复制其内容，只负责带你走到「能判断这段代码该放哪」的位置。
8. **改动影响面**：启动面 hooks 影响全系统，后台面影响所有 App，进程面影响 LMK 与功耗；回归必须覆盖多用户、多屏、低内存三类场景。

---

## 通关标准

- 能按固定顺序讲出本次陪读路线：hook 点表格 → 案例 2 完整决策链 → demo 代码对照与落点纠错 → 开关/锁/监控护栏 → 其余 hook 点映射。
- 能在源码里指出三个关键落点：`getAppStartModeLOSP`（AMS 行 6184）、厂商扩展点（AMS 行 771/797）、冻结白名单（OomAdjuster 行 1501）。
- 能回答全部 10 道自测题，并对任意新需求说出「归哪个面 → 改决策还是改时序 → 开关怎么设 → 怎么回归」。

---

## 回到专题

- 回看 hook 点表格：专题 `## 2. 核心代码剖析：六个职责面的 hook 点`
- 回看完整案例：专题 `## 4. 实战 Top 10` → 案例 2（其余案例按 Stage 5 的映射自行展开）
- 回看定制指引：专题 `## 5. 新手定制指引`（四步走）
- 回看风险与边界：专题 `## 6. 边界说明`、`## 8. 教学专家补充`（8.2 定制十大坑）
- 回看 demo：`ams/demos/02_bg_whitelist/后台启动白名单Demo.md`（完整代码、集成、验证、排错）

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
