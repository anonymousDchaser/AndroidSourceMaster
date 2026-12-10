# ActivityManagerService 深度定制实战 Top 10（功能 13）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A
> 面向对象：Android 系统开发工程师（车机、DVR、手机/平板做 AMS 侧定制的场景）
> 说明：与 `sf/07`（SF 定制 Top10）同结构——每个案例含背景 / 定制思路 / 修改内容 / 风险。行号已核实处标注；厂商源码请按方法名对齐。AMS 全部机制见本系列 01-12 专题。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

AMS 定制 = 在「**进程 / 组件生命周期 / 后台限制 / 异常处理 / 多用户 / 启动**」六个职责面上，按产品需求注入策略。与 SF 定制（加层/改属性）不同，AMS 定制主要是**改策略与改时序**：启动顺序、超时值、白名单、保活力度、监控上报。

### 1.2 为什么（Why）

1. **为什么改 AMS 而非 App**：进程保活、后台限制、开机速度、ANR 判定都是系统级策略，App 无法干预；
2. **为什么大多是「策略 + 时序」**：AMS 的核心是「决策」，定制点集中在决策条件（白名单/阈值/超时）与调用时机（启动顺序/延迟）；
3. **为什么风险高**：AMS 是 system_server 的心脏，改动影响所有 App——**必须有开关、可回退、先小流量验证**；
4. **为什么与 SF 定制互补**：SF 管「显示」，AMS 管「进程与生命周期」——车机/平板定制通常两者都要动。

### 1.3 怎么做（How）

一句话：**先归类需求（启动/后台/ANR/多用户/进程/OOM/监控）→ 找决策点（方法内条件）或时序点（调用顺序/延迟）→ 最小改动 + 属性开关 + 回归**。

### 1.4 定制切入点地图

```mermaid
graph TD
    REQ["AMS 定制需求"]
    REQ --> S["启动面"]
    REQ --> B["后台限制面"]
    REQ --> A["ANR 异常面"]
    REQ --> U["多用户面"]
    REQ --> P["进程面"]
    REQ --> M["监控面"]
    S --> S1["SystemServer 启动顺序 延迟"]
    B --> B1["APP_START_MODE 白名单"]
    A --> A1["超时倍率 HW_TIMEOUT_MULTIPLIER"]
    A --> A2["ANR 延迟 厂商接管"]
    U --> U1["headless system user"]
    P --> P1["adj 微调 保活"]
    M --> M1["生命周期 卡死监控"]
```

---

## 2. 核心代码剖析：六个职责面的 hook 点

### 2.1 启动面：SystemServer 与 BootPhase

| hook | 位置 | 定制 |
|---|---|---|
| `startBootstrapServices`/`startOtherServices` | `SystemServer.java`（AMS 系列 01 已详） | 服务并行/延迟启动 |
| BootPhase 推进 | `SystemServiceManager.startBootPhase` | 插桩/加快阶段 |
| `systemReady` | `ActivityManagerService.java` 行 8218 | 延迟加载非关键服务 |

### 2.2 后台限制面

| hook | 位置 | 定制 |
|---|---|---|
| `getAppStartModeLOSP` | `ActiveServices.java`（`ams/03` 已详） | 白名单/差异策略 |
| `AppRestrictionController` | `ams/10` 已详 | 限制等级策略 |
| FGS 契约超时 | `ActivityManagerConstants.java` 行 232 | 调整 30s 超时 |

### 2.3 ANR 异常面

| hook | 位置 | 定制 |
|---|---|---|
| `HW_TIMEOUT_MULTIPLIER` | `Build.java` 行 1226-1227 | 全局超时倍率 |
| `AnrHelper` | `ams/08` 已详 | ANR 延迟/接管 |
| 厂商 `mAnrManager` | MTK 扩展 | ANR Debug Mechanism |

### 2.4 多用户面

| hook | 位置 | 定制 |
|---|---|---|
| `isHeadlessSystemUserMode` | `UserManager.java` 行 2035 | 车机 headless |
| 切换超时 | `UserController.java` 行 149（3000ms） | 调整/优化 |

### 2.5 进程面

| hook | 位置 | 定制 |
|---|---|---|
| adj 计算 | `OomAdjuster.java`（`ams/07` 已详） | 保活微调 |
| minfree 映射 | `ProcessList.java` 行 384-396 | 低内存策略 |
| 缓存进程数 | `ActivityManagerConstants.java` 行 149（32） | 调整 |

### 2.6 监控面

| hook | 位置 | 定制 |
|---|---|---|
| Watchdog monitor | `Watchdog.java` | 死锁检测增强 |
| AppExitInfoTracker | `ams/12` 已详 | 退出原因上报 |
| AMS 消息/锁 | MainHandler/procStart | 性能埋点 |

---

## 3. 执行流程（Mermaid 定制流程图）

```mermaid
flowchart TD
    R["产品需求"] --> C["归类到六面向"]
    C --> H["选 hook 点 决策条件 或 时序"]
    H --> P["最小改动原型"]
    P --> SW["属性开关 默认关"]
    SW --> REG["全量回归 启动 后台 ANR 功耗"]
    REG -->|副作用| C
    REG -->|通过| SHIP["合入 配套监控"]
```

---

## 4. 实战 Top 10：市面上的 AMS 定制案例

### 案例 1：开机速度优化（延迟加载 + 并行化）
- **背景**：车机/电视要求快速进桌面。
- **思路**：把非关键服务（如媒体、网络）从 `startOtherServices` 延迟到 `PHASE_BOOT_COMPLETED` 之后，或并行线程启动。
- **修改**：`SystemServer.java`——把服务注册挪到 `systemReady` 之后的 handler；用 `TimingsTraceAndSlog`（`adb logcat | grep SystemServerTiming`）测每段耗时。
- **风险**：延迟服务若被提前使用会空指针——要保证「用前就绪」或做容错。

### 案例 2：后台启动限制定制（白名单 / 差异策略）
- **背景**：车机允许导航/语音助手后台启动，第三方严格限制。
- **思路**：在 `getAppStartModeLOSP`（`ActiveServices`，`ams/03`）返回前插入白名单判断：命中白名单包返回 `APP_START_MODE_NORMAL`。
- **修改**：AMS 或 `AppRestrictionController` 增加 `getCachedAppStartModeForPackage` 白名单表（XML/属性配置）。
- **风险**：白名单要可动态更新；别误放行恶意应用（加签名校验）。

### 案例 3：ANR 定制（延迟 ANR / 增强信息）
- **背景**：车载环境下偶发网络等待导致 ANR，产品希望「延长判定」或「先降级后弹框」。
- **思路**：①调 `ro.hw_timeout_multiplier`（`Build.java` 行 1226，模拟器/慢设备放大）；②厂商 `mAnrManager` 延迟/接管（MTK 机制，`ams/08` 已述）。
- **修改**：`build.prop` 配倍率；或 `AnrHelper.appNotResponding` 加「可等待名单」。
- **风险**：盲目延长超时会掩盖真死锁——建议「记录 + 延后弹框」而非「不弹」。

### 案例 4：多用户定制（车机 headless + 切换优化）
- **背景**：车机副驾/乘客用户、headless system user。
- **思路**：`isHeadlessSystemUserMode`（`UserManager.java` 行 2035）返回 true 使 system user 无 UI；切换流程经 `UserController` 优化（预加载目标用户、异步停止旧用户）。
- **修改**：`RoSystemProperties.MULTIUSER_HEADLESS_SYSTEM_USER` 配置 + `UserController.switchUser` 流程定制。
- **风险**：headless 下某些依赖 UI 的系统组件要处理；切换并发要防竞态。

### 案例 5：进程保活策略（adj 微调）
- **背景**：车机导航/语音助手不能被杀。
- **思路**：①前台服务（adj=200）——最正规；②`setMaxAdj` 保活（如 `ProcessStateRecord` 设置 maxAdj）；③OomAdjuster 定制（`ams/07`）。
- **修改**：`ActiveServices` 或进程记录中给白名单进程设更低 adj / `PERSISTENT_PROC_ADJ`。
- **风险**：滥用保活会导致内存不足系统卡顿——必须限量、可开关。

### 案例 6：低内存 minfree 调优
- **背景**：车机 4GB 内存，希望多留缓存进程。
- **思路**：`mOomMinFreeLow/High`（`ProcessList.java` 行 390/396）调整，或缓存进程数（`ActivityManagerConstants.java` 行 149）。
- **修改**：按产品内存规格重新映射 minfree 数组。
- **风险**：minfree 太低 → 内存耗尽才杀 → 卡顿；太高 → 误杀。需实测调参（`ams/07` 的算法章节是依据）。

### 案例 7：开机预加载（预热常用应用）
- **背景**：车机希望导航/音乐「秒开」。
- **思路**：`PHASE_BOOT_COMPLETED` 后按白名单预启动常用应用（或预创建进程）。
- **修改**：`systemReady` 末尾或 BootReceiver 里 `startProcess` 预热（配合 `ams/06` 进程启动链路）。
- **风险**：预热占内存与 CPU，反而拖慢开机——只预热 1-2 个高频应用。

### 案例 8：Watchdog / 卡死监控增强
- **背景**：厂商要定位「system_server 卡死」根因。
- **思路**：Watchdog 超时（默认 60s，`Watchdog.java` 行 99）时，dump 各服务锁持有者 + 线程栈到 dropbox。
- **修改**：`Watchdog.java` 扩展 dump 内容（已含线程栈，可加锁序分析）；配合 `ams/08` 的 ANR 链路。
- **风险**：监控增强几乎零行为风险，是低成本高价值定制。

### 案例 9：AMS 性能（锁 / 消息 / Binder）
- **背景**：高频场景（快速启停 App）AMS 主线程成为瓶颈。
- **思路**：①减少 AMS 锁内耗时操作（持锁定位、锁外执行——用户项目的重点准则）；②异步化（如 `startProcessAsync` 模式）；③消息合并。
- **修改**：`ActivityManagerService` 的锁内 I/O/回调迁移；`PooledLambda` 异步化。
- **风险**：重构锁 = 引入死锁/竞态——必须 `LockGuard` 死锁检测 + 双份验证（`ams/08` Watchdog 兜底）。

### 案例 10：生命周期 / 退出监控上报
- **背景**：厂商要线上统计「App 启动耗时、被杀原因、ANR 分布」。
- **思路**：复用 `AppExitInfoTracker`（`ams/12`）数据 + 启动耗时打点，聚合上报（与 `sf/demos/10` 同套路）。
- **修改**：`systemReady`/`appDied`/ANR 处理处打点；`AppExitInfoTracker` 汇总接口；statsd/厂商 agent 上报。
- **风险**：打点频率与隐私合规；观测定制风险最低，建议作为 AMS 定制第一个练手。

---

## 5. 新手定制指引

### 第 1 步：先读 AMS 系列 01-12
- **读什么**：01（启动）、03（Service）、06（进程）、07（OOM）、08（ANR）、10（后台限制）。
- **为什么读**：定制 = 在已理解机制上改策略；直接改看不懂的代码等于盲改。
- **答案要点**：AMS 是决策者，多数定制是「改决策条件」。
- **自测**：改 ANR 超时走哪个常量？（`Build.HW_TIMEOUT_MULTIPLIER`，`Build.java` 行 1226。）

### 第 2 步：从观测定制入手
- **读什么**：案例 8/10 + `ams/12`。
- **答案要点**：Watchdog 扩展 / AppExitInfo 上报，不改行为。
- **自测**：观测定制为什么安全？（只加统计，不改决策。）

### 第 3 步：做一次「白名单」定制
- **读什么**：案例 2 + `ams/03`/`ams/10`。
- **答案要点**：`getAppStartModeLOSP` 前插白名单。
- **自测**：白名单要配什么？（包名 + 签名校验。）

### 第 4 步：动手验证
```bash
adb shell dumpsys activity processes           # 看 adj/进程状态
adb shell dumpsys activity oom                 # 看 OOM 计算
adb shell dumpsys activity services            # 看 Service/白名单生效
adb shell setprop persist.sys.demo.ams_whitelist_enable true   # 属性开关
```

---

## 6. 边界说明

### 深入分析（强耦合环节）
- **锁与并发**：AMS 定制最大风险是锁——`LockGuard`（`LockGuard.java`）死锁检测 + Watchdog 兜底（`ams/08`）。
- **Binder 与 LocalService**：AMS 对外 Binder、对内 LocalService 两通道，定制新增接口要走对通道（`ams/01` Q9）。
- **厂商扩展点**：MTK/OEM 的 `mAmsExt`、`mAnrManager` 是官方预留的定制注入点（`ams/08`/`ams/01` 已注明），优先复用而非硬改主流程。

### 简要说明（弱相关）
- **AMS 与 SF 联动**：进程状态影响 adj → 影响冻结/合成优先级，跨系列定制要联动（`sf/01`）。
- **SystemUI/设置**：很多「看起来是 AMS 定制」的需求实际在 Settings/SystemUI 层，先确认归属。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: AMS 深度定制"]
    S["启动面 SystemServer"]
    B["后台限制面 ActiveServices"]
    A["ANR 面 AnrHelper"]
    U["多用户面 UserController"]
    P["进程面 OomAdjuster"]
    M["监控面 Watchdog AppExitInfo"]
    SELF --> S
    SELF --> B
    SELF --> A
    SELF --> U
    SELF --> P
    SELF --> M
```

### 7.2 关联模块清单

| 面向 | 核心 hook | 关键文件（相对 AOSP 根） | 详见 |
|---|---|---|---|
| 启动 | SystemServer 启动顺序 | `services/java/com/android/server/SystemServer.java` | ams/01 |
| 后台限制 | `getAppStartModeLOSP` | `.../am/ActiveServices.java` | ams/03/10 |
| ANR | 超时倍率 / `AnrHelper` | `core/java/android/os/Build.java` 行 1226、`.../am/AnrHelper.java` | ams/08 |
| 多用户 | `isHeadlessSystemUserMode` | `core/java/android/os/UserManager.java` 行 2035 | ams/09 |
| 进程 | `OomAdjuster` / minfree | `.../am/OomAdjuster.java`、`ProcessList.java` 行 384-396 | ams/07 |
| 监控 | Watchdog / AppExitInfoTracker | `.../Watchdog.java`、`.../am/AppExitInfoTracker.java` | ams/08/12 |

### 7.3 逐模块业务说明

**SystemServer（启动面）**：定制开机速度的入口（延迟/并行启动）。**业务边界：只管「何时启动」，不管「启动后怎么工作」。**

**ActiveServices / AppRestrictionController（后台限制面）**：后台启动与 FGS 的决策点。**业务边界：决策条件可定制，但执行仍在原链路。**

**AnrHelper / Watchdog（异常与监控面）**：ANR 判定与卡死检测。**业务边界：定制「判定条件/信息增强」，不要弱化兜底。**

**OomAdjuster / ProcessList（进程面）**：adj 与 minfree。**业务边界：调参要基于 `ams/07` 的算法章节，别拍脑袋。**

**与其它专题的衔接**：机制基础见 ams/01-12；显示侧联动见 `sf/` 系列。

---

## 8. 教学专家补充（核心要点）

### 8.1 定制前必问

1. 需求属于六面向哪个？（启动/后台/ANR/多用户/进程/监控）
2. 是改「决策条件」还是改「时序」？
3. 有没有开关与回退？（`persist.sys.demo.xxx`）
4. 功耗/启动时间可测量吗？（`SystemServerTiming`、`dumpsys activity oom`）
5. 会不会影响锁序？（`LockGuard` + Watchdog 兜底）

### 8.2 定制十大坑

1. 锁内做耗时操作 / 2. 白名单没加签名校验 / 3. ANR 无限延长掩盖死锁 / 4. 预加载反而拖慢开机 / 5. 保活导致内存不足卡顿 / 6. minfree 调参没实测 / 7. 延迟启动服务被提前使用 NPE / 8. 定制没开关线上无法回退 / 9. 只测单用户单屏 / 10. 直接改主流程而不用厂商扩展点。

### 8.3 调试命令（本基线真实可用）

```bash
adb shell dumpsys activity processes        # adj/进程
adb shell dumpsys activity oom              # OOM 计算细节
adb shell dumpsys activity services         # Service 状态
adb logcat | grep SystemServerTiming        # 启动耗时
adb logcat -s ActivityManager ActivityTaskManager   # 生命周期/ANR
adb shell dumpsys dropbox --print          # 崩溃/ANR 记录
```

### 8.4 面试/汇报加分思路

- 讲 AMS 定制按「**归类 → hook 点 → 最小修改 → 开关回退 → 锁与回归验证**」五段讲。
- 被问「改 ANR 超时直接改 20s 为 40s 行不行」→ 不行，应调 `ro.hw_timeout_multiplier` 或做「记录+延后弹框」，直接改死值会埋雷。
- 被问「保活怎么做」→ 前台服务（正规）→ 白名单 adj（次之）→ 常驻（最后手段，限量）。

### 8.5 与其它专题衔接

- 启动/后台/ANR/多用户/进程/监控机制：`ams/01`~`ams/12` 对应专题。
- 显示侧联动：`sf/01`~`sf/08`。
- 可落地代码示例风格：`sf/demos/`（AMS 侧可参照其「完整代码 + 集成 + 验证」结构补做）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
