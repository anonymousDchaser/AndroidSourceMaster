# SystemServer 与启动阶段 · 源码陪读

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`boot/05_systemserver/SystemServer启动与阶段.md`](../../05_systemserver/SystemServer启动与阶段.md)
> **前置知识**：知道 system_server 是 zygote fork 的第一个 Java 子进程；了解 `SystemService` 的 `onStart` / `onBootPhase` 回调；知道 AMS/PKMS/WMS 是系统服务。不需要先读 SystemServer 源码。
> **预计时长**：2-2.5 小时（Stage 1 约 25 分钟，Stage 2-5 各 30 分钟）。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）。行号均为基线源码实测。

**关键行号速查表**：

| 时间点 | 调用方 / 实现方 | 核实行号 |
|---|---|---|
| SystemServer 入口 | `frameworks/base/services/java/com/android/server/SystemServer.java` `main` | 664 |
| 主流程 | 同上 `run` | 777 |
| 创建 SystemContext | 同上 `createSystemContext` | 1077 |
| Bootstrap 阶段 | 同上 `startBootstrapServices` | 1092 |
| 启动 ATMS | 同上 | 1162-1163 |
| 启动 AMS | 同上 | 1164-1165 |
| PKMS main | 同上 | 1273 |
| Core 阶段 | 同上 `startCoreServices` | 1387 |
| Other 阶段 | 同上 `startOtherServices` | 1455 |
| WMS 启动 | 同上 | 1642 |
| 启动 SystemUI | 同上 | 3152 / 3286 |
| 默认显示就绪 | 同上 `startBootPhase` | 1242 |
| 系统服务就绪 | 同上 | 2751 |
| AMS 就绪 | 同上 | 2886 |
| 三方 App 可启动 | 同上 | 3015 |
| `SystemServiceManager.startService` | `.../server/SystemServiceManager.java` | 207 / 243 |
| `startBootPhase` | 同上 | 279 |
| 阶段常量 | `.../server/SystemService.java` | 77-121 |
| 启动线程池 | `.../server/SystemServerInitThreadPool.java` | 49 / 79 / 144 |
| Watchdog | `.../server/Watchdog.java` | 85 / 751 |

---

**全景时序图**：

```mermaid
sequenceDiagram
    participant Z as Zygote
    participant SS as SystemServer
    participant SSM as SystemServiceManager
    participant PKMS as PackageManagerService
    participant ATMS as ActivityTaskManagerService
    participant AMS as ActivityManagerService
    participant WMS as WindowManagerService
    participant UI as SystemUI

    Z->>SS: fork 后进入 main 行664
    SS->>SS: run 行777 初始化线程池与 prepareMainLooper
    SS->>SS: createSystemContext 行1077
    SS->>SSM: new SystemServiceManager
    SS->>SSM: startBootstrapServices 行1092
    SSM->>ATMS: startService 行207 启动 行1162
    SSM->>AMS: Lifecycle.startService 传 atm 行1164
    SS->>PKMS: PKMS main 行1273
    SS->>SSM: startCoreServices 行1387
    SS->>SSM: startOtherServices 行1455
    SSM->>WMS: WMS main 行1642 与 onInitReady 行1654
    SS->>SSM: startBootPhase 1242 默认显示就绪
    SS->>SSM: startBootPhase 2751 系统服务就绪
    SS->>SSM: startBootPhase 2886 AMS 就绪
    SS->>UI: 启动 SystemUI 行3152 行3286
    SS->>SSM: startBootPhase 3015 三方 App 可启动
    SS->>SS: Looper.loop 进入消息循环
```

**看图要点**：SystemServer 依次跑 bootstrap、core、other 三段，经 SystemServiceManager 反射构造服务并在各 PHASE 回调 onBootPhase，最后进主线程消息循环。

## Stage 1：main / run / SystemContext

**打开**：`源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 **664-930**。

**先看什么（带着问题）**：`main` 里为什么先 `Looper.prepareMainLooper`？`createSystemContext` 创建了什么？`SystemServiceManager` 是什么时候 new 的？

**答案要点（读完核对）**：
1. `main`（664）先 `SystemServerInitThreadPool`/`Looper.prepareMainLooper`，再 `new SystemServer().run()`。
2. `run`（777）初始化 `SystemServerInitThreadPool`、`createSystemContext`（1077）、`new SystemServiceManager(mSystemContext)`（913 附近），然后依次调用 `startBootstrapServices`（972）、`startCoreServices`（975）、`startOtherServices`（978），最后 `Looper.loop()`。
3. `createSystemContext`（1077）创建 `ActivityThread`、`ContextImpl`、`PackageManager` 等，让系统服务有「系统上下文」。
4. 三段式不是并列：bootstrap 起的是「没有它就起不来别的」的服务（PKMS/AMS/ATMS/Installer），core/other 依赖它们。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant M as SystemServer.main
    participant SP as SystemServerInitThreadPool
    participant LP as Looper
    participant RUN as SystemServer.run
    participant CTX as createSystemContext
    participant SSM as SystemServiceManager

    M->>M: main 行664 初始化线程池与 Looper
    M->>SP: 初始化 SystemServerInitThreadPool
    M->>LP: prepareMainLooper
    M->>RUN: new SystemServer 后调 run 行777
    RUN->>CTX: createSystemContext 行1077
    CTX->>CTX: 创建 ActivityThread ContextImpl PackageManager
    CTX-->>RUN: 系统上下文就绪
    RUN->>SSM: new SystemServiceManager mSystemContext
    RUN->>SSM: startBootstrapServices 行972
    RUN->>SSM: startCoreServices 行975
    RUN->>SSM: startOtherServices 行978
    RUN->>LP: Looper.loop 进入主线程消息循环
```

**看图要点**：main 准备主线程 Looper 后由 run 创建 SystemContext 与 SystemServiceManager，再按 bootstrap/core/other 顺序启动服务并进入 Looper.loop。

**自测问题**：为什么 SystemServer 必须在主线程 `Looper.loop()`？如果它在 `run` 里阻塞，系统会怎样？

---

## Stage 2：Bootstrap——PKMS、ATMS、AMS 的先后

**打开**：`SystemServer.java` 行 **1092-1180**，重点 1123（FileIntegrity）、1130（Installer）、1162-1165（ATMS/AMS）、1273（PKMS）。

**先看什么（带着问题）**：PKMS 和 AMS 谁先？ATMS 为什么先于 AMS？`SystemServiceManager.startService` 怎么反射构造服务？

**答案要点（读完核对）**：
1. Bootstrap 先起 `FileIntegrityService`、`Installer`，再起 `ActivityTaskManagerService`（1162-1163），把 `atm` 传给 `ActivityManagerService.Lifecycle.startService`（1164-1165）。
2. PKMS 的 `main` 在 1273 被调用；它要在 AMS 之前完成包扫描/`systemReady` 的前置，否则 AMS 解析组件会失败。
3. `SystemServiceManager.startService(Class)`（207/243）通过反射调用 `SystemService(Context)` 构造；需要额外参数的（如 AMS 需要 `atm`）用 `Lifecycle.startService` 静态入口中转。
4. `onStart` 在 `startService` 里同步调用；`onBootPhase` 要等 `startBootPhase` 才回调。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant SSM as SystemServiceManager
    participant FI as FileIntegrityService
    participant INS as Installer
    participant ATMS as ActivityTaskManagerService
    participant AMS as ActivityManagerService
    participant PKMS as PackageManagerService

    SS->>SSM: startBootstrapServices 行1092
    SSM->>FI: startService 行1123
    SSM->>INS: startService 行1130
    SSM->>ATMS: startService 行1162
    SSM->>AMS: Lifecycle.startService 传 atm 行1164
    SSM->>SSM: 行207 行243 反射构造 SystemService
    SSM->>AMS: onStart 同步回调
    SS->>PKMS: PKMS main 行1273
    Note over PKMS: 先完成包扫描 否则 AMS 解析组件失败
    SSM-->>AMS: 等 startBootPhase 行279 才回调 onBootPhase
```

**看图要点**：Bootstrap 内按 FileIntegrity、Installer、ATMS、AMS、PKMS 顺序启动，onStart 同步执行而 onBootPhase 要等 startBootPhase 统一回调。

**自测问题**：如果把 PKMS 的 `main` 挪到 AMS 之后，最先崩的是哪一段？（提示：AMS 构造/`systemReady` 会查包。）

---

## Stage 3：Core——不依赖 UI 的统计/调度服务

**打开**：`SystemServer.java` 行 **1387-1455**。

**先看什么（带着问题）**：Core 阶段为什么不需要等显示？BatteryStats/UsageStats 与 AMS 的关系是什么？

**答案要点（读完核对）**：
1. `startCoreServices`（1387）起 `BatteryStatsService`、`UsageStatsService`、`WebViewUpdateService` 等；它们不依赖 WMS/显示。
2. 这些服务为 AMS/PKMS 提供统计/调度数据，所以要在 `startOtherServices` 之前就绪。
3. 它们通常也在 `PHASE_SYSTEM_SERVICES_READY`（500）参与初始化，但构造/`onStart` 更早。
4. 定制时不要把重活塞进 Core 的 `onStart`，否则会推迟整个 `systemReady`。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant SSM as SystemServiceManager
    participant BS as BatteryStatsService
    participant US as UsageStatsService
    participant WV as WebViewUpdateService
    participant AMS as ActivityManagerService

    SS->>SSM: startCoreServices 行1387
    SSM->>BS: startService 启动 BatteryStatsService
    SSM->>US: startService 启动 UsageStatsService
    SSM->>WV: startService 启动 WebViewUpdateService
    BS-->>AMS: 提供统计与调度数据
    US-->>AMS: 提供统计与调度数据
    Note over SS,SSM: 这些服务不依赖 WMS 与显示 需在 startOtherServices 之前就绪
    SSM->>SSM: 后续在 PHASE_SYSTEM_SERVICES_READY 500 参与初始化
```

**看图要点**：Core 阶段启动的统计类服务不依赖 UI，为 AMS/PKMS 提供数据，构造和 onStart 早于 startOtherServices。

**自测问题**：为什么 BatteryStats 要在 AMS `systemReady` 之前启动？

---

## Stage 4：Other——WMS、SystemUI 与显示相关服务

**打开**：`SystemServer.java` 行 **1455-1700**，重点 1642（WMS）、1654（WMS onInitReady）、3152/3286（SystemUI）。

**先看什么（带着问题）**：WMS 为什么在 Other 阶段？SystemUI 为什么要等 `PHASE_SYSTEM_SERVICES_READY`？SF 是在这里启动的吗？

**答案要点（读完核对）**：
1. `startOtherServices`（1455）起 WMS（1642）、InputManager、DisplayManager、WindowManager 相关服务；WMS 依赖 AMS/ATMS 的 `ActivityTaskManagerInternal`。
2. `WMS.main`（1642）创建 WMS，`onInitReady`（1654）完成初始化；真正的窗口添加要等 App/SystemUI。
3. SystemUI 在 3152/3286 启动，通常在 `PHASE_SYSTEM_SERVICES_READY` 之后，因为它要拿 WMS/AMS 的稳定接口。
4. **SF 不是 SystemServer 启动的**：SurfaceFlinger 是 native 服务，由 init 在更早的 `class_start core`/`start surfaceflinger` 拉起；SystemServer 只是通过 `SurfaceComposerClient` 连它。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant WMS as WMS
    participant IM as InputManager
    participant DM as DisplayManager
    participant UI as SystemUI
    participant SF as SurfaceFlinger

    SS->>SS: startOtherServices 行1455
    SS->>WMS: WMS main 行1642
    WMS->>WMS: onInitReady 行1654
    SS->>IM: 启动 InputManager
    SS->>DM: 启动 DisplayManager
    Note over WMS: 依赖 AMS 与 ATMS 的 ActivityTaskManagerInternal
    SS->>UI: PHASE_SYSTEM_SERVICES_READY 后启动 SystemUI 行3152 行3286
    Note over SF: 由 init 在 class_start core 更早拉起 不是 SystemServer 启动
    SS->>SF: 通过 SurfaceComposerClient 连接
```

**看图要点**：WMS 在 Other 阶段启动并依赖 AMS/ATMS，SystemUI 等 PHASE_SYSTEM_SERVICES_READY 之后启动；SurfaceFlinger 是 init 更早拉起的 native 服务。

**自测问题**：为什么 `dumpsys SurfaceFlinger` 在 `system_server` 还没 ready 时就能用？

---

## Stage 5：Boot Phase——谁能开始干活

**打开**：`SystemServer.java` 行 **1242、2747-2751、2838、2886、3015**；`SystemService.java` 行 **77-121**；`SystemServiceManager.java` 行 **279**。

**先看什么（带着问题）**：`PHASE_*` 的数值顺序是什么？`onBootPhase` 与 `systemReady` 是什么关系？为什么有些服务在 500 才能用？

**答案要点（读完核对）**：
1. 阶段常量：`WAIT_FOR_DEFAULT_DISPLAY=100`、`LOCK_SETTINGS_READY=480`、`SYSTEM_SERVICES_READY=500`、`ACTIVITY_MANAGER_READY=550`、`THIRD_PARTY_APPS_CAN_START=600`、`BOOT_COMPLETED=1000`（`SystemService.java:77-121`）。
2. `SystemServiceManager.startBootPhase`（279）遍历所有服务，回调 `onBootPhase(phase)`；服务按阶段做「延迟初始化」。
3. `AMS.systemReady` 在 `PHASE_ACTIVITY_MANAGER_READY`（550）附近完成，随后 `PHASE_THIRD_PARTY_APPS_CAN_START`（600）才允许三方 App 启动。
4. `PHASE_BOOT_COMPLETED`（1000）触发 `BOOT_COMPLETED` 广播；`BootReceiver`/App 的启动逻辑从这里开始。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SSM as SystemServiceManager
    participant SVC as SystemService 实现
    participant AMS as ActivityManagerService
    participant RM as 三方 App
    participant BR as BootReceiver

    SSM->>SVC: startBootPhase 行279 遍历所有服务
    Note over SSM: 阶段常量见 SystemService 行77 到 121
    SSM->>SVC: onBootPhase 常量 WAIT_FOR_DEFAULT_DISPLAY 100
    SSM->>SVC: onBootPhase 常量 LOCK_SETTINGS_READY 480
    SSM->>SVC: onBootPhase 常量 SYSTEM_SERVICES_READY 500
    SSM->>AMS: onBootPhase 常量 ACTIVITY_MANAGER_READY 550
    AMS-->>AMS: systemReady 完成
    SSM->>SVC: onBootPhase 常量 THIRD_PARTY_APPS_CAN_START 600
    SSM->>RM: 允许三方 App 启动
    SSM->>SVC: onBootPhase 常量 BOOT_COMPLETED 1000
    BR->>BR: 接收 BOOT_COMPLETED 广播
```

**看图要点**：onBootPhase 按 PHASE_* 数值从小到大统一回调，AMS.systemReady 对应 ACTIVITY_MANAGER_READY，之后才放行三方 App 与 BOOT_COMPLETED。

**自测问题**：一个服务在 `onStart` 里就去拿 `ActivityManagerInternal`，为什么可能拿到 null？应该改到哪个阶段？

---

## Stage 6：并发与看门狗

**打开**：`SystemServerInitThreadPool.java` 行 **49/79/144**；`Watchdog.java` 行 **85/751**；`SystemServer.java` 行 **778/971**。

**先看什么（带着问题）**：哪些任务可以并行？`SystemServerInitThreadPool` 什么时候 shutdown？Watchdog 监控什么？

**答案要点（读完核对）**：
1. `SystemServerInitThreadPool`（49）提供 `submit(Runnable, description)`（79），在 bootstrap/core 阶段并行做「不依赖主线程顺序」的初始化；`shutdown`（144）后不再接受任务。
2. `SystemServer` 用 `TimingsTraceAndSlog`（778/971）给每个阶段打 trace，`perfetto`/`systrace` 能看到 `startBootstrapServices` 等切片。
3. `Watchdog`（85）在 `run`（751）里周期检查 `Monitor`；system_server 主线程卡住超过阈值会杀进程/重启。
4. 并行化的前提是「任务之间没有顺序依赖」；把有依赖的任务丢进线程池会造成偶发空指针/初始化顺序 bug。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant POOL as SystemServerInitThreadPool
    participant T as TimingsTraceAndSlog
    participant WD as Watchdog
    participant MT as 主线程

    SS->>POOL: 初始化线程池 行49
    SS->>POOL: submit 行79 无依赖初始化任务
    POOL-->>SS: 并行执行完成
    SS->>T: 行778 行971 给各阶段打 trace
    SS->>POOL: startOtherServices 之前 shutdown 行144
    WD->>WD: Watchdog 行85 run 行751 周期检查 Monitor
    WD->>MT: 检查主线程是否卡住超过阈值
    alt 超时
        WD->>SS: 杀进程并重启 system_server
    else 正常
        WD->>WD: 继续周期监控
    end
```

**看图要点**：SystemServerInitThreadPool 只并行无顺序依赖任务，startOtherServices 之前 shutdown；Watchdog 周期检查 Monitor 超时会杀进程重启。

**自测问题**：为什么 `SystemServerInitThreadPool` 要在 `startOtherServices` 之前 shutdown？

---

## 卡点清单

1. **SF 不是 SystemServer 起的**：它在 init 阶段更早启动，SystemServer 只是连它。
2. **三段式有依赖**：bootstrap（PKMS/AMS/ATMS）→ core（统计）→ other（WMS/UI）。
3. **`onStart` ≠ 可用**：业务可用要等对应 `PHASE_*`。
4. **`SystemServiceManager` 反射构造只支持单参**：需要额外参数的用 `Lifecycle` 静态入口。
5. **并行初始化有顺序风险**：只并行无依赖任务。
6. 本基线 MTK 会在 SystemServer 里插入厂商服务/阶段；看 `sMtkSystemServerIns` 与厂商 `SystemService`。

## 通关标准

- 能画出 `main → run → createSystemContext → bootstrap → core → other → Looper.loop` 的主链。
- 能说出 PKMS/ATMS/AMS/WMS 各自在哪个阶段启动。
- 能解释 `PHASE_*` 与 `systemReady` 的关系。
- 能回答本文 6 个自测问题。

## 回到专题

回看 [`boot/05_systemserver/SystemServer启动与阶段.md`](../../05_systemserver/SystemServer启动与阶段.md) 的「2. 核心代码剖析」；再读 [`boot/06_boot_optimization/开机优化详解.md`](../../06_boot_optimization/开机优化详解.md) 把这些阶段映射到开机时间。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
