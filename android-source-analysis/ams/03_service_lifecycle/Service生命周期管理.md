# Service 生命周期管理（AMS / ActiveServices 源码精读）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：本机 `源码根目录`（AOSP mainline，含 OEM 扩展但核心为 AOSP）
> 阅读定位：`frameworks/base/services/core/java/com/android/server/am/ActiveServices.java`
> 配套文档：`02_activity_lifecycle/Activity生命周期管理.md`（Activity 栈已移交 ATMS）

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

`Service` 是 Android 四大组件中唯一「没有界面、长期运行于后台」的组件。AMS 不直接持有 Service 的实例——它由 `ActiveServices`（`mServices`）统一托管。一个 `Service` 同时可处于 `startService` 启动态和 `bindService` 绑定态，两种生命周期相互独立又相互叠加，这是 Service 与 Activity 最大的不同。

### 1.2 为什么（Why）

1. **为什么 AMS 不直接管 Service**：AMS 只做「进程 / 权限 / OOM / ANR 中枢」，Service 业务下沉到 `ActiveServices`——与 Activity 栈下沉到 ATMS 是同一套架构思想（组合委托，避免 AMS 巨型化）。
2. **为什么 start 与 bind 双态并存**：start 表达「我需要这个服务持续运行」（带重启语义的启动计数），bind 表达「我要用它、还想要它的 Binder」（引用计数）——两种诉求叠加，销毁条件也因此变成「start 计数与 bind 连接数**同时归零**」。
3. **为什么跨进程靠 Binder、跨线程靠 Handler**：服务端决策在 system_server，客户端执行在 App 主线程，`onCreate` 与 `onStartCommand` 是两次独立跨进程往返，与 Activity 的「一次 ClientTransaction 携带多个 LifecycleItem」机制不同。
4. **为什么要超时兜底**：只有客户端 `serviceDoneExecuting` 回传才清除超时（前台 20s / 后台 200s），保证卡死的服务能暴露为 ANR 而非静默悬挂。

### 1.3 怎么做（How）

一句话：**App `startService`/`bindService` → AMS 转发壳 → `ActiveServices` 决策（进程在否两分支）→ 跨进程 `scheduleCreateService`/`scheduleBindService` → App 主线程 `onCreate`/`onBind`/`onStartCommand` → `serviceDoneExecuting`/`publishService` 回传 → start 与 bind 两计数归零时销毁，崩溃进重启队列退避重试**。细节见第 2 章（代码）、第 3 章（时序）、第 7 章（模块关系）。

### 1.4 核心认知

本章先建立三个核心认知：

1. **AMS 不直接管 Service 的业务逻辑**。AMS 收到 `startService` / `bindService` 后，转交给 `ActiveServices`（见 `ActivityManagerService.java:1130` 的 `mServices` 字段）。这与 Activity 栈被移交给 ATMS 是同一套「AMS 做进程与权限中枢，专职模块做业务」的架构思想。
2. **Service 的实体是 `ServiceRecord`**（`ServiceRecord.java:69`），它是 AMS 侧对「一个已声明的 Service 组件」的持久化描述，进程重启、绑定关系都挂在它上面。
3. **跨进程靠 Binder，跨线程靠 Handler**。AMS 侧是 system_server 进程；App 侧反射创建 `Service` 对象、回调 `onCreate/onStartCommand/onBind` 都在 App 主线程 `ActivityThread` 完成，通过 `IApplicationThread` 跨进程调用。

> 旧版网文提示：早期代码里 Service 相关逻辑直接写在 `ActivityManagerService` 中，方法名如 `startServiceLocked` 是 AMS 的成员。本版本这些逻辑已整体下沉到 `com.android.server.am.ActiveServices`，`ActivityManagerService` 只保留转发壳（`ActivityManagerService.java:12729`）。**读旧文章时若看到 `AMS.startServiceLocked`，应理解为 `ActiveServices.startServiceLocked`。**

### 1.5 阅读路线图（按调用顺序）

```
App 侧
  ContextImpl.startService               ContextImpl.java:1862
  ContextImpl.startForegroundService     ContextImpl.java:1868
        │ (跨进程)
        ▼
system_server 侧（AMS 进程）
  ActivityManagerService.startService    ActivityManagerService.java:12704  → 转发
  ActiveServices.startServiceLocked      ActiveServices.java:683
  ActiveServices.startServiceInnerLocked ActiveServices.java:1161
  ActiveServices.bringUpServiceLocked    ActiveServices.java:4153
  ActiveServices.realStartServiceLocked  ActiveServices.java:4353
        │ (跨进程 IApplicationThread)
        ▼
App 侧主线程
  ActivityThread.scheduleCreateService   ActivityThread.java:1077
  ActivityThread.handleCreateService     ActivityThread.java:4513  → onCreate
  ActivityThread.scheduleServiceArgs     ActivityThread.java:1110
  ActivityThread.handleServiceArgs       ActivityThread.java:4709  → onStartCommand
  ActiveServices.serviceDoneExecutingLocked  ActiveServices.java:5045  ← 回传返回值
```

这条链路是全文主线，第 2 章每一节都对应其中一段。bind 链路把 `startServiceLocked` 换成 `bindServiceLocked`（`ActiveServices.java:2755`），并把 `realStartServiceLocked` 后的 `scheduleServiceArgs` 换成 `scheduleBindService`（`ActivityThread.java:1088` → `handleBindService` `ActivityThread.java:4569` → `publishServiceLocked` `ActiveServices.java:3064`）。

---

## 2. 核心代码剖析

### 2.0 先看一张图：start 与 bind 两条链路的服务端/客户端分工

```mermaid
graph TD
    APP["App 进程"]
    AMS["AMS 转发壳"]
    AS["ActiveServices 决策"]
    REC["ServiceRecord 实体"]
    AT["ActivityThread 客户端"]
    SV["Service 实例"]
    CON["ConnectionRecord 三件套"]
    APP -->|startService 或 bindService| AMS
    AMS -->|仅权限校验 转发| AS
    AS -->|维护状态与引用| REC
    AS -->|进程在否两分支| AS
    AS -->|scheduleCreateService 或 scheduleBindService| AT
    AT -->|主线程反射创建| SV
    SV -->|onCreate 到 onStartCommand| AT
    AT -->|serviceDoneExecuting 回传清除超时| AS
    SV -->|onBind 返回 Binder| AT
    AT -->|publishService 回传| AS
    AS -->|IntentBindRecord 去重| CON
    CON -->|conn.connected 回调客户端| APP
```

**知识点评述（先理解再读码）**：第 2 章 2.1-2.12 沿「入口 → 转发 → 启动/绑定决策 → 跨进程 → 客户端执行 → 回传 → 超时/销毁/重启」这条主链展开。**读代码时抓住两个模型**：一是「**双引用模型**」——start 计数（`startRequested`）与 bind 连接数（`connections`）必须**同时归零**才销毁（2.11），这是 Service 与 Activity 最大的机制差异；二是「**三件套**」——`ConnectionRecord`/`AppBindRecord`/`IntentBindRecord` 各管一个维度（一次连接 / 一个 App / 一个 Intent），`IntentBindRecord.requested` 保证多次 bind 只调一次 `onBind`（2.7-2.8）。另外注意 **start 链路是「创建与参数分两次跨进程」**（2.6），与 Activity 的一次事务化形成对照。

### 2.1 起点：ContextImpl.startService / startForegroundService

App 调用 `context.startService(intent)`，落到 `ContextImpl`：

- `ContextImpl.java:1862` `startService` → `startServiceCommon(service, false, mUser)`
- `ContextImpl.java:1868` `startForegroundService` → `startServiceCommon(service, true, mUser)`
- `ContextImpl.java:1889` `startServiceCommon`：做隐式 Intent 安全检查后，跨进程调用 `ActivityManager.getService().startService(...)`（`ContextImpl.java:1894`）。

关键差异：`startForegroundService` 只是把 `requireForeground = true` 透传下去，最终在 `ActiveServices` 触发「必须在超时内调用 `Service.startForeground`」的契约（`ActiveServices.java:879` 设置 `r.fgRequired = fgRequired`）。

### 2.2 AMS 转发壳

`ActivityManagerService.java:12704` `startService(...)`：先 `enforceNotIsolatedCaller`，再调用 `mServices.startServiceLocked(...)`（`ActivityManagerService.java:12729`）。AMS 在这里只做权限/隔离校验，真正的逻辑在 `ActiveServices`。

### 2.3 ActiveServices.startServiceLocked（前台契约校验）

- `ActiveServices.java:683` 为重载入口（含 `fgRequired` 参数）。
- `ActiveServices.java:742` 起校验前台约束：若 `fgRequired` 且 AppOps 不允许后台启动前台服务，则 `fgRequired = false`（`ActiveServices.java:777`），即放宽而非崩溃（旧版本会直接抛异常，这是演进点）。
- 走到 `startServiceInnerLocked`（`ActiveServices.java:855` 调用，定义于 `ActiveServices.java:1161`）。

`startServiceInnerLocked` 主要做：
1. `bringUpServiceLocked`（`ActiveServices.java:1179`）真正拉起服务；
2. 处理已有 Service 的 `onStartCommand` 重投（`START_REDELIVER_INTENT` 场景）。

### 2.4 bringUpServiceLocked：进程存在性分支

`ActiveServices.java:4153` `bringUpServiceLocked`：

- 若 `r.app != null && r.app.getThread() != null`：进程已存在，直接走 `realStartServiceLocked`（`ActiveServices.java:4233`）。
- 若进程不存在：通过 `mAm.startProcessLocked(...)` 启动进程，并把 `ServiceRecord` 挂到 `mPendingServices`，待 `attachApplication` 时回调 `realStartServiceLocked`（`ActiveServices.java:5133`）。
- 若 `r.fgRequired` 但启动被抑制（如后台限制），会打印 `suppress to start service`（`ActiveServices.java:4275`）。

这与 Activity 的 `startSpecificActivity` 中 `wpc.hasThread()` 分支（`ActivityTaskSupervisor.java:1045`）是同一套「进程在否」判断逻辑。

进程已存在时的真实分支（`ActiveServices.java:4221-4235`）：

```java
if (!isolated) {
    app = mAm.getProcessRecordLocked(procName, r.appInfo.uid);   // 查进程记录
    if (app != null) {
        final IApplicationThread thread = app.getThread();
        if (thread != null) {
            app.addPackage(r.appInfo.packageName, ...);
            realStartServiceLocked(r, app, thread, pid, uidRecord,
                    execInFg, enqueueOomAdj);                    // 直接拉起
            return null;
        }
    }
}
// 走到这里说明进程不存在 → mAm.startProcessLocked(...) 冷启新进程
```

注意 `bringUpServiceLocked` 开头还有两个早退：`r.app != null && r.app.getThread() != null` 时只 `sendServiceArgsLocked`（`ActiveServices.java:4158`，服务已运行，仅补投 start 参数）；`mRestartingServices.contains(r)` 且非重启路径时直接返回（`ActiveServices.java:4162`）。

### 2.5 realStartServiceLocked：跨进程触发 onCreate

`ActiveServices.java:4353` `realStartServiceLocked`：

- `bumpServiceExecutingLocked(r, execInFg, "create", ...)`（`ActiveServices.java:4367`）：抬升进程 executeNesting，并启动 `SERVICE_TIMEOUT` 倒计时（见 2.10）。
- 立即 `mAm.updateOomAdjLocked(app, OOM_ADJ_REASON_START_SERVICE)`（`ActiveServices.java:4373`）：服务创建瞬间就调整 adj，保证前台服务进程不被优先杀。
- `thread.scheduleCreateService(r, r.serviceInfo, ...)`（`ActiveServices.java:4394`）：通过 `IApplicationThread` 跨进程到 App 侧。
- 若 `DeadObjectException`（App 已死），`finally` 中 `scheduleServiceRestartLocked`（`ActiveServices.java:4417`）安排重启。

### 2.6 App 侧：ActivityThread.handleCreateService

- `ActivityThread.java:1077` `scheduleCreateService` 通过 Handler 切到主线程；
- `ActivityThread.java:4513` `handleCreateService`：
  - `packageInfo.getAppFactory().instantiateService(...)`（`ActivityThread.java:4532`）反射创建 `Service` 实例；
  - `service.attach(...)`（`ActivityThread.java:4549`）注入 `Context` 与 `Application`；
  - **`service.onCreate()`**（`ActivityThread.java:4551`）；
  - `mServices.put(data.token, service)`（`ActivityThread.java:4553`）缓存到 `ActivityThread.mServices`；
  - 回调 `ActivityManager.getService().serviceDoneExecuting(...)`（`ActivityThread.java:4555`）通知 AMS「创建完成」，清除 `SERVICE_TIMEOUT`。

> 关键点：`onCreate` 与 `onStartCommand` 是**两个独立跨进程往返**。`onCreate` 只创建实例；随后 AMS 再用 `scheduleServiceArgs`（`ActivityThread.java:1110`）触发 `handleServiceArgs`（`ActivityThread.java:4709`），其中调用 `onStartCommand`（`Service.java` 内部）。这与 Activity 用 `ClientTransaction` 一次性携带多个 LifecycleItem 不同——Service 的启动参数是「事后补投」的。

`handleServiceArgs` 的真实调用（`ActivityThread.java:4720-4731`）：

```java
if (!data.taskRemoved) {
    res = s.onStartCommand(data.args, data.flags, data.startId);  // 调业务
} else {
    s.onTaskRemoved(data.args);                                    // 任务被移除
    res = Service.START_TASK_REMOVED_COMPLETE;
}
QueuedWork.waitToFinish();                                        // 等 SP 落盘
ActivityManager.getService().serviceDoneExecuting(
        data.token, SERVICE_DONE_EXECUTING_START, data.startId, res);  // 回传返回值
```

注意 `serviceDoneExecuting` 把 `onStartCommand` 的返回值 `res` 原样回传 AMS——这正是 2.9 中 `START_STICKY` 等判断的数据来源。每次 `startService` 都会新增一个 `startId`（`ServiceRecord.getLastStartId()` 递增），`onStartCommand` 因此可被多次调用。

### 2.7 bindService：ConnectionRecord 三件套

`ContextImpl.bindService`（`ContextImpl.java:1949`）→ `bindServiceCommon`（`ContextImpl.java:2006`）→ `AMS.bindService`（`ActivityManagerService.java:12848`）→ `mServices.bindServiceLocked`（`ActivityManagerService.java:12906`）。

`ActiveServices.java:2755` `bindServiceLocked` 的核心数据结构：

- `ConnectionRecord`（`ConnectionRecord.java:40`）：一次「客户端 → Service」的绑定连接，持有 `IServiceConnection conn`（客户端的回调桩）、`flags`、所属 `AppBindRecord`。
- `AppBindRecord`（`AppBindRecord.java:27`）：「某个 App 进程」与「某个 Service」的绑定关系，挂在 `ServiceRecord.bindings` 上。
- `IntentBindRecord`（`IntentBindRecord.java:31`）：按 `Intent.FilterComparison` 区分的「同一 Service 的不同 Intent 绑定」，记录 `binder`（Service 发布的 IBinder）、`requested`/`received`/`hasBound`。

创建流程（`ActiveServices.java:2909` `new ConnectionRecord(b, activity, ...)` 把连接挂到 `mServiceConnections`），随后：

- 若带 `BIND_AUTO_CREATE`：`bringUpServiceLocked`（`ActiveServices.java:2956`）先拉起服务；
- 已运行且 `b.intent.received`：直接 `c.conn.connected(...)` 回调客户端（`ActiveServices.java:3009`）；
- 否则 `requestServiceBindingLocked(s, b.intent, ...)`（`ActiveServices.java:3023`）。

### 2.8 requestServiceBindingLocked + onBind + publishService

`ActiveServices.java:3653` `requestServiceBindingLocked`：调 `r.app.getThread().scheduleBindService(...)`（`ActiveServices.java:3665`）。

App 侧 `ActivityThread.java:1088` `scheduleBindService` → `handleBindService`（`ActivityThread.java:4569`）：

```java
if (!data.rebind) {
    IBinder binder = s.onBind(data.intent);                 // 首次绑定
    ActivityManager.getService().publishService(
            data.token, data.intent, binder);               // 回传 IBinder
} else {
    s.onRebind(data.intent);                                // 重绑
    ActivityManager.getService().serviceDoneExecuting(...);
}
```

- 首次绑定调 `service.onBind(data.intent)` 拿到 `IBinder`；
- 通过 `ActivityManager.getService().publishService(...)` 把 `IBinder` 回传 AMS；
- 若 `data.rebind` 为真（客户端先 unbind、`onUnbind` 返回 `true` 且服务仍在），则调 `onRebind` 而非 `onBind`。

`ActiveServices.java:3064` `publishServiceLocked`：把 `binder` 写入 `IntentBindRecord.binder`（`ActiveServices.java:3074`），遍历该 Service 的所有 `ConnectionRecord`，调用 `c.conn.connected(clientComponent, service, false)`（`ActiveServices.java:3097`）把 Binder 交给每个客户端。客户端 `ServiceConnection.onServiceConnected` 正是被这里触发。

### 2.9 onStartCommand 返回值与 stopIfKilled

`handleServiceArgs`（`ActivityThread.java:4709`）调用 `onStartCommand` 后，把返回值通过 `serviceDoneExecuting` 上报。`ActiveServices.java:5045` `serviceDoneExecutingLocked`（type = `SERVICE_DONE_EXECUTING_START`）按返回值设置 `ServiceRecord.stopIfKilled`：

- `START_STICKY` / `START_STICKY_COMPATIBILITY`（`ActiveServices.java:4959`）：`stopIfKilled = false`，进程被杀后 AMS 会重建空 Service；
- `START_NOT_STICKY`（`ActiveServices.java:4966`）：无在途任务时 `stopIfKilled = true`，被杀后不重建；
- `START_REDELIVER_INTENT`（`ActiveServices.java:4976`）：`stopIfKilled = true` 但保留 `StartItem`，重建后重投最后一个 Intent。

### 2.10 超时常量（真实值）

| 常量 | 位置 | 值 |
|---|---|---|
| `SERVICE_TIMEOUT` | `ActiveServices.java:209` | `20 * 1000 * HW_TIMEOUT_MULTIPLIER` = **20 秒**（前台） |
| `SERVICE_BACKGROUND_TIMEOUT` | `ActiveServices.java:212` | `SERVICE_TIMEOUT * 10` = **200 秒**（后台） |
| 前台服务转前台超时 | `ActivityManagerConstants.java:232` | `DEFAULT_SERVICE_START_FOREGROUND_TIMEOUT_MS = 30 * 1000` = **30 秒**（可配置） |

`SERVICE_TIMEOUT_MSG`（`ActivityManagerService.java:1508`，值 12）在 `bumpServiceExecutingLocked` 时 `sendMessageDelayed`，`serviceDoneExecutingLocked`（`ActiveServices.java:5063`）里 `removeMessages` 取消。被触发即 ANR（`ActivityManagerService.java:1714`）。

> **重要差异**：旧网文常说「`startForegroundService` 后 5 秒内必须 `startForeground`」。本版本默认 **30 秒**（`mServiceStartForegroundTimeoutMs`，经 `scheduleServiceForegroundTransitionTimeoutLocked` 在 `ActiveServices.java:5867` `sendMessageDelayed`）。超时则抛 ANR 并停止服务（`ActiveServices.java:5805` 注解 `Context.startForegroundService() did not then call Service.startForeground()`）。

### 2.11 停止与销毁：stopServiceLocked / bringDownServiceLocked

`stopService`（`ContextImpl` → `AMS.stopService` → `ActiveServices.stopServiceLocked`，`ActiveServices.java:1248`）只清除 `ServiceRecord.startRequested` 与已投递的 `StartItem`；真正销毁由 `bringDownServiceLocked`（`ActiveServices.java:4590`）完成，它是「引用计数归零」后的统一收尾：

1. 遍历所有 `ConnectionRecord`，置 `cr.serviceDead = true` 并回调 `cr.conn.connected(r.name, null, true)`（`ActiveServices.java:4608`）通知客户端「服务已死」；
2. 对每个 `IntentBindRecord`（`hasBound` 为真）调 `scheduleUnbindService`（`ActiveServices.java:4630`）触发 App 侧 `onUnbind`；
3. 最后通过 `r.app.getThread().scheduleStopService(...)`（在 `bringDownServiceLocked` 后续逻辑，见 `handleStopService` `ActivityThread.java:4745`）触发 `onDestroy`；
4. 若 `r.fgRequired` 在销毁时仍为真（`ActiveServices.java:4644`），说明「前台服务还没弹通知就要被销毁」，会清 `fgRequired`、取消 `SERVICE_FOREGROUND_TIMEOUT_MSG`，甚至发 `SERVICE_FOREGROUND_CRASH_MSG`。

**销毁的充要条件**：`bringDownServiceLocked` 仅在「`startRequested == false` 且 `connections` 为空」时被 `bringDownIfNeededLocked` 调用。这正是 Q1 中「start 后又 bind，仅 stop 不销毁」的底层原因。

### 2.12 重启队列：mRestartingServices 与退避

`ServiceRecord` 崩溃/启动失败后进入 `mRestartingServices`（`ActiveServices.java:269`，`ArrayList`）。`scheduleServiceRestartLocked`（`ActiveServices.java:3690`）按 `nextRestartTime` 做递增退避（首次失败很快，之后指数/线性拉长），并在 `mRestartingServices` 中按时间排序（`ActiveServices.java:3798` 附近的插入逻辑）。系统空闲扫描 `ActiveServices.attachServiceLocked` 等入口会重新 `bringUpServiceLocked`（`ActiveServices.java:5133`）。`stopSelf`/`stopService` 会先 `unscheduleServiceRestartLocked`（`ActiveServices.java:4698`）把它从队列移除，避免「已停服务又被拉起」。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 startService 冷启动时序（Mermaid）

```mermaid
sequenceDiagram
    participant App as App进程
    participant AMS as ActivityManagerService
    participant AS as ActiveServices
    participant AT as ActivityThread
    App->>AMS: startService intent
    AMS->>AS: startServiceLocked
    AS->>AS: bringUpServiceLocked 进程存在否
    alt 进程不存在
        AS->>AMS: startProcessLocked
        Note over AS: attachApplication 后 realStartServiceLocked
    else 进程已存在
        AS->>AS: realStartServiceLocked
    end
    AS->>AT: scheduleCreateService Binder
    AT->>AT: handleCreateService 反射创建
    AT->>AT: service.onCreate
    AT->>AS: serviceDoneExecuting 清除超时
    AS->>AT: scheduleServiceArgs Binder
    AT->>AT: handleServiceArgs onStartCommand
```

### 3.2 bindService 流转（文字说明）

`bindService` → `bindServiceLocked` 创建 `ConnectionRecord` → 若 `BIND_AUTO_CREATE` 先 `bringUpServiceLocked` 拉起 → `requestServiceBindingLocked` 跨进程 `scheduleBindService` → App `onBind` 返回 `IBinder` → `publishServiceLocked` 把 Binder 通过 `ConnectionRecord.conn.connected` 回传给所有客户端 `ServiceConnection.onServiceConnected`。注意：**多次 bind 同一 Service 只触发一次 `onBind`**（由 `IntentBindRecord.requested` 去重，`ActiveServices.java:3061`），rebind 才再调 `onRebind`。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1：startService 后又 bindService，stopService 能销毁服务吗？
**答**：不能立即销毁。`ServiceRecord` 同时维护「start 计数」和「bind 连接数」两类引用。只有当 **既没有 start 请求、也没有 bind 连接** 时，`bringDownServiceLocked`（`ActiveServices.java:4590`）才会真正销毁。`stopServiceLocked`（`ActiveServices.java:1220`）只会清除 start 标记，若存在 `ConnectionRecord` 仍存活，服务继续运行。客户端全部 `unbindService` 后才会走销毁。
**面试官追问**：那种「先 start 再 bind 且不调 stop」的泄漏怎么排查？答：看 `mServices` 中 `ServiceRecord` 的 `bindings` 是否为空、`getLastStartId` 是否归零，用 `dumpsys activity services` 看连接数。

### Q2：Service 的 20 秒 / 200 秒 ANR 怎么来的？
**答**：`SERVICE_TIMEOUT = 20*1000`（`ActiveServices.java:209`，前台），`SERVICE_BACKGROUND_TIMEOUT = SERVICE_TIMEOUT*10 = 200s`（`ActiveServices.java:212`，后台）。`bringServiceExecutingLocked` 在 `onCreate`/`onBind`/`onStartCommand` 开始时 `sendMessageDelayed(SERVICE_TIMEOUT_MSG, ...)`，Service 在 `serviceDoneExecutingLocked`（`ActiveServices.java:5063`）移除该消息；若超时未移除即 ANR（`ActivityManagerService.java:1714`）。
**面试官追问**：为什么 bind 一个已运行服务也会触发超时？答：每次 `requestServiceBindingLocked`（`ActiveServices.java:3653`）都 `bumpServiceExecutingLocked("bind")`，只要 `onBind` 没返回就计时。

### Q3：onStartCommand 的 START_STICKY / NOT_STICKY / REDELIVER_INTENT 区别？
**答**：在 `serviceDoneExecutingLocked`（`ActiveServices.java:4957`）按返回值设 `ServiceRecord.stopIfKilled`：`STICKY` 被杀后重建空 Service（`stopIfKilled=false`）；`NOT_STICKY` 无在途任务则不重建；`REDELIVER_INTENT` 重建并重投最后一个 Intent（`ActiveServices.java:4976` 保留 `StartItem`）。
**面试官追问**：重建后的 `onStartCommand` 的 Intent 是什么？答：`STICKY` 拿到 `null`（除非 `onTaskRemoved`），`REDELIVER_INTENT` 拿到原 Intent。

### Q4：bindService 的 flags 如何影响进程优先级？
**答**：`BIND_AUTO_CREATE` 触发 `bringUpServiceLocked` 并抬 adj；`BIND_IMPORTANT`/`BIND_ABOVE_CLIENT`/`BIND_TREAT_LIKE_ACTIVITY` 等会经 `ProcessServiceRecord` 影响 `OomAdjuster`（`ActiveServices.java:2967` `setTreatLikeActivity(true)`），让服务进程比客户端更不易被杀。
**面试官追问**：`BIND_WAIVE_PRIORITY` 有什么用？答：不提升服务进程优先级，避免「绑个服务就把客户端进程顶上去」。

### Q5：Service 所在进程优先级怎么算？
**答**：Service 调用时 `mAm.updateOomAdjLocked(app, OOM_ADJ_REASON_START_SERVICE)`（`ActiveServices.java:4373`）；绑定关系通过 `AppBindRecord`/`ConnectionRecord` 把客户端与服务端进程关联，OOM 计算时把「被重要进程绑定的服务」视为同等重要。前台服务（`isForeground`）进一步锁定为 `FOREGROUND_APP_ADJ` 附近。
**面试官追问**：什么情况 Service 进程会比 UI 进程先死？答：纯后台 `startService` 且未 bind 重要客户端、又非前台服务时，adj 偏高（数值大）易先回收。

### Q6：startForegroundService 为什么有超时，旧文章说 5 秒对吗？
**答**：不对。本版本默认 **30 秒**，常量 `DEFAULT_SERVICE_START_FOREGROUND_TIMEOUT_MS = 30*1000`（`ActivityManagerConstants.java:232`），运行时经 `mServiceStartForegroundTimeoutMs` 在 `scheduleServiceForegroundTransitionTimeoutLocked`（`ActiveServices.java:5867`）`sendMessageDelayed`。超时未调 `startForeground` 即 ANR 并停止服务（`ActiveServices.java:5805`）。
**面试官追问**：`r.fgRequired` 在哪被清除？答：`Service.startForeground` 走到 `setForeground` 时 `r.fgRequired = false`（`ActiveServices.java:1857`），并取消超时消息。

### Q7：多次 bind 同一 Service，onBind 调几次？
**答**：同一 `Intent.FilterComparison` 只调一次 `onBind`。`publishServiceLocked` 中由 `IntentBindRecord.requested` 去重（`ActiveServices.java:3061`）。只有 `doRebind` 为真（客户端先 unbind 再 bind 且服务未销毁）才会再触发 `onRebind`（`ActiveServices.java:3020` `requestServiceBindingLocked(..., true)`）。
**面试官追问**：不同 Intent 呢？答：视为不同 `IntentBindRecord`，各自 `onBind` 一次。

### 2.13 解绑：unbindServiceLocked

客户端 `unbindService` → `AMS.unbindService` → `ActiveServices.unbindServiceLocked`（`ActiveServices.java:3150`）。它先从 `mServiceConnections` 移除该 `ConnectionRecord`，并把对应 `IntentBindRecord` 的 `apps` 计数减一；当某个 `IntentBindRecord` 的 `apps` 为空且服务 `onUnbind` 返回 `true` 时，标记 `doRebind = true`，下次再 bind 同一 Intent 会走 `onRebind`（`ActiveServices.java:3020`）。若解绑后 `connections` 与 `startRequested` 同时归零，才进入 `bringDownServiceLocked`（`ActiveServices.java:4590`）触发 `onUnbind`/`onDestroy`。注意：**多次 bind 同一连接，必须对应相同次数 unbind**，否则 `ConnectionRecord` 残留会导致服务无法销毁（典型泄漏）。

### Q8：Service 进程崩溃会怎样，重启机制是什么？
**答**：`realStartServiceLocked` 的 `finally` 在 `DeadObjectException` 时调 `scheduleServiceRestartLocked`（`ActiveServices.java:4417`）。后者把 `ServiceRecord` 加入 `mRestartingServices`（`ActiveServices.java:269`），按 `nextRestartTime` 递增退避重试（`ActiveServices.java:3690`，间隔见 `mRestartingServices` 排序逻辑 3798 行附近）。`stopSelf` 或 `stopService` 会 `unscheduleServiceRestartLocked` 取消。
**面试官追问**：重启后 Intent 能重投吗？答：取决于 `onStartCommand` 返回值，`REDELIVER_INTENT` 重投，`STICKY` 重建但 Intent 为 null。

### Q9：AMS 不管 Activity 栈了，Service 呢？
**答**：AMS 也不再「直接」管 Service 业务，而是委托 `ActiveServices`（`mServices`，`ActivityManagerService.java:1130`）。AMS 只做进程、权限、OOM、ANR 中枢；`ActiveServices` 持有全部 `ServiceRecord`、绑定关系、重启队列。这与 Activity 栈下沉到 `com.android.server.wm`（ATMS）是同一架构演进：AMS 瘦身为「进程与生命周期门面」，专职模块做业务。
**面试官追问**：`ActivityManagerService` 里还能搜到 `startServiceLocked` 吗？答：搜不到，那是 `ActiveServices` 的方法，AMS 仅 `mServices.startServiceLocked` 转发（`ActivityManagerService.java:12729`）。`mServices` 本身在 AMS 构造时 `new ActiveServices(this)` 初始化（`ActivityManagerService.java:2463`），二者是组合关系而非继承，因此 AMS 无法「拥有」Service 的具体逻辑，只能委托。

### Q10：Service 的 onCreate 与 onStartCommand 跨进程次数？
**答**：两次独立 Binder 往返。`scheduleCreateService`（`ActivityThread.java:1077`）走 `onCreate`；之后 AMS 单独 `scheduleServiceArgs`（`ActivityThread.java:1110`）走 `handleServiceArgs`→`onStartCommand`。一次 `startService` 至少两次跨进程。对比 Activity 用 `ClientTransaction` 携带 `LaunchActivityItem + ResumeActivityItem` 一次往返完成启动，Service 的「启动参数事后补投」是设计差异。
**面试官追问**：为什么不在创建时一并传参？答：start 请求在 `bringUpServiceLocked` 时可能服务已运行，需把「新一次 start 的 Intent」追加到 `DeliveredStart` 列表（`ActiveServices.java:4435` 注 `pending arguments, then fake up one`），与创建解耦更灵活。

---

## 5. 新手阅读指引

### 第 1 步：建立「AMS 只做转发，ActiveServices 做业务」的地图
- **读什么**：`ActivityManagerService.java:12704` `startService`、`ActivityManagerService.java:12848` `bindService`，看它们如何一两行转给 `mServices`。
- **为什么读**：避免像读旧源码那样在 AMS 里找 `startServiceLocked` 的完整实现——本版本它已迁到 `ActiveServices.java:683`。
- **答案要点**：AMS = 进程/权限/ANR 中枢；`ActiveServices` = Service 全生命周期业务 owner。
- **自测**：AMS 的 `startService` 方法体里真正执行启动逻辑了吗？答：没有，只校验后调 `mServices.startServiceLocked`。

### 第 2 步：抓住 ServiceRecord 与三件套
- **读什么**：`ServiceRecord.java:69`、`ConnectionRecord.java:40`、`AppBindRecord.java:27`、`IntentBindRecord.java:31`。
- **为什么读**：所有「是否该销毁」「向谁回传 Binder」「如何重启」都挂在它们身上。
- **答案要点**：`ServiceRecord` 是实体；`IntentBindRecord` 按 Intent 去重 `onBind`；`ConnectionRecord` 对应一次客户端连接。
- **自测**：同一 Intent 多次 bind，哪个对象保证 `onBind` 只调一次？答：`IntentBindRecord.requested`（`ActiveServices.java:3061`）。

### 第 3 步：跟一遍 start→onCreate→onStartCommand 的两次跨进程
- **读什么**：`ActiveServices.java:4394` → `ActivityThread.java:4513`（`onCreate`）→ `ActivityThread.java:1110` → `ActivityThread.java:4709`（`onStartCommand`）。
- **为什么读**：理解「创建」与「启动参数」解耦，以及 `serviceDoneExecuting` 如何清除超时。
- **答案要点**：`onCreate` 一次；`onStartCommand` 每次 start 一次；各自跨进程。
- **自测**：只有 `startService` 不 `stopSelf`，会触发 `SERVICE_TIMEOUT` ANR 吗？答：不会，`handleCreateService` 末尾已 `serviceDoneExecuting` 清除（`ActivityThread.java:4555`）。

### 第 4 步：搞懂超时与重启
- **读什么**：`ActiveServices.java:209/212`（20s/200s）、`ActivityManagerConstants.java:232`（前台 30s）、`ActiveServices.java:3690` `scheduleServiceRestartLocked`、`mRestartingServices`（`ActiveServices.java:269`）。
- **为什么读**：这是 Service 稳定性与 ANR 排查的命门。
- **答案要点**：前台 20s / 后台 200s 是 `onCreate/onBind/onStartCommand` 的完成时限；前台服务转前台 30s；崩溃进 `mRestartingServices` 退避重试。
- **自测**：`stopService` 后还会重启吗？答：会先 `unscheduleServiceRestartLocked` 取消（`ActiveServices.java:4698`）。

### 第 5 步：把 onStartCommand 返回值当成「被杀重建策略开关」
- **读什么**：`ActiveServices.java:4957` 的 `switch (res)`，对照 `Service.START_*` 四个常量。
- **为什么读**：这是面试高频点，也是线上「服务被杀后莫名重启/不重启」的根因。
- **答案要点**：`STICKY` → 重建且 Intent 为 null；`NOT_STICKY` → 不重建；`REDELIVER_INTENT` → 重建且重投最后一个 Intent；`START_TASK_REMOVED_COMPLETE` → 仅 `onTaskRemoved` 路径。
- **自测**：想让「下载服务」被杀后自动续传该用哪个？答：`START_REDELIVER_INTENT`，因 `ServiceRecord` 保留了 `StartItem`（`ActiveServices.java:4980`）。

---

## 6. 边界说明

1. **AMS 与 ActiveServices 的职责边界**：AMS 仅做权限/隔离/进程/OOM/ANR 中枢，`ActiveServices` 才是 Service 业务 owner。旧文章把 `startServiceLocked` 当 AMS 方法在本版本不成立。
2. **与 Activity 栈的对照**：Activity 栈已移交 `com.android.server.wm`（ATMS），用 `ClientTransaction` 一次性携带多个 `LifecycleItem`；Service 的 `onCreate` 与 `onStartCommand` 是两次独立 Binder 往返，启动参数「事后补投」，二者机制不同，不要混淆。
3. **旧类名/方法名差异**：
   - 旧文「AMS.startServiceLocked」→ 本版本 `ActiveServices.startServiceLocked`（`ActiveServices.java:683`）。
   - 旧文常说前台服务超时 5 秒 → 本版本默认 **30 秒**（`ActivityManagerConstants.java:232`）。
   - `ActivityStack`/`TaskRecord` 在 Service 侧无对应，Service 的「栈」概念是 `mServiceConnections`/`bindings` 映射，非 Activity 的 Task/Stack。
4. **OEM 扩展（非 AOSP）**：部分厂商在 `ActiveServices` 注入 `mAmsExt` 之类的钩子做后台启动限制/白名单，本文以 AOSP 主线为准；遇到 `suppress to start service` 等日志（`ActiveServices.java:4275`）可能是 OEM 定制逻辑。
5. **前台服务类型与权限**：Android 12+ 前台服务需声明 `foregroundServiceType` 及对应权限（如定位、麦克风），属 AndroidManifest/框架权限层，不在本文 Service 生命周期主干范围内，但会直接影响 `setForeground` 是否被拒（`ActiveServices.java:1876` 等）。

### 6.1 Service 与 Activity 生命周期机制对照表

| 维度 | Activity（ATMS） | Service（ActiveServices） |
|---|---|---|
| 业务 owner | `com.android.server.wm`（ATMS） | `ActiveServices`（`mServices`） |
| 实体记录 | `ActivityRecord` | `ServiceRecord` |
| 启动跨进程 | 一次 `ClientTransaction` 携带多个 `LifecycleItem` | `onCreate` 与 `onStartCommand` 两次独立 Binder 往返 |
| 进程不存在 | `startProcessAsync`（`ActivityTaskSupervisor.java:1065`） | `startProcessLocked`（`bringUpServiceLocked` 内） |
| 超时 | `PAUSE/STOP/DESTROY_TIMEOUT`（`ActivityRecord.java:420` 起） | 前台 20s / 后台 200s（`ActiveServices.java:209/212`） |
| 绑定关系 | `ActivityClientController` 回传生命周期事件 | `ConnectionRecord`/`AppBindRecord`/`IntentBindRecord` 三件套 |
| 销毁条件 | Task 出栈 / `finish` | start 计数与 bind 连接数同时归零 |

> 对照表用于快速回答「为什么 Service 比 Activity 难缠」：Activity 由栈统一管理、一次性事务驱动；Service 是「start + bind 双引用 + 重启队列」的组合状态机。

---

## 附录：一句话速记

- **AMS 不干活，ActiveServices 干**：`AMS.startService`（`ActivityManagerService.java:12704`）只是转发壳。
- **进程在否两分支**：`bringUpServiceLocked`（`ActiveServices.java:4153`）存在则 `realStartServiceLocked`，不存在则冷启进程。
- **onCreate 与 onStartCommand 是两次跨进程**：前者 `scheduleCreateService`（`ActivityThread.java:1077`），后者 `scheduleServiceArgs`（`ActivityThread.java:1110`）。
- **三件套管绑定**：`ConnectionRecord` 一次连接、`AppBindRecord` 一个 App、`IntentBindRecord` 一个 Intent，后者 `requested` 去重 `onBind`。
- **销毁看两计数**：`startRequested` 与 `connections` 同时归零才 `bringDownServiceLocked`。
- **超时**：前台 20s / 后台 200s（`ActiveServices.java:209/212`）；前台服务转前台 **30s**（非旧文 5s，`ActivityManagerConstants.java:232`）。
- **重启队列**：崩溃进 `mRestartingServices`（`ActiveServices.java:269`）退避重试，`stopSelf` 会取消。
- **返回值即重建策略**：`STICKY`/`NOT_STICKY`/`REDELIVER_INTENT` 决定进程被杀后行为（`ActiveServices.java:4957`）。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: Service 生命周期管理"]
    AMS["ActivityManagerService 进程与权限中枢"]
    PL["ProcessList 进程启动"]
    OA["OomAdjuster 前台服务提权"]
    PKMS["PackageManagerService 组件解析"]
    AT["ActivityThread 客户端执行"]
    ARC["AppRestrictionController 后台限制"]
    FC["ForegroundService 前台服务类型"]
    ANR["AnrHelper 超时与ANR"]
    SELF -->|转发壳 权限校验| AMS
    SELF -->|进程不存在时请求| PL
    SELF -->|启动瞬间调 adj| OA
    SELF -->|查询 ServiceInfo| PKMS
    SELF -->|scheduleCreateService 等| AT
    SELF -->|fgRequired 契约校验| ARC
    SELF -->|前台服务类型与权限| FC
    SELF -->|SERVICE_TIMEOUT 触发| ANR
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| ActivityManagerService | `startService`/`bindService`/`stopService` 转发壳 + 权限/隔离校验 | frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java | 进程/权限/OOM/ANR 中枢，Service 业务的唯一入口 |
| ProcessList | `bringUpServiceLocked` 进程不存在时经 `mAm.startProcessLocked` 冷启 | .../am/ProcessList.java | 进程 fork 与启动参数 |
| OomAdjuster | `realStartServiceLocked` 调 `updateOomAdjLocked(START_SERVICE)`；绑定关系影响 adj | .../am/OomAdjuster.java | 前台服务/被重要进程绑定时的 adj 提升 |
| PackageManagerService | 查询 `ServiceInfo`、解析 Intent 目标组件 | .../pm/PackageManagerService.java | 组件解析与权限 |
| ActivityThread | `scheduleCreateService`/`scheduleServiceArgs`/`scheduleBindService` 到主线程执行 | frameworks/base/core/java/android/app/ActivityThread.java | 反射创建 Service、回调生命周期、回传结果 |
| AppRestrictionController | `fgRequired` 后台启动前台服务的限制判定 | .../am/AppRestrictionController.java | 前台服务后台启动限制（详见 10） |
| AnrHelper | `SERVICE_TIMEOUT`/`SERVICE_BACKGROUND_TIMEOUT` 超时上报 | .../am/AnrHelper.java | Service ANR 检测与 traces |

### 7.3 逐模块业务说明

**ActivityManagerService（转发壳 / 权限门面）**：本模块的业务入口全部经 AMS 转发——`startService`（`ActivityManagerService.java:12704`）只做 `enforceNotIsolatedCaller` 后调 `mServices.startServiceLocked`（行 12729），`bindService` 同理（行 12848 → 12906）。**业务边界：AMS 管「能不能调」，`ActiveServices` 管「怎么执行」。** 这与 Activity 走 ATMS、AMS 只管进程是同一架构。

**ProcessList + OomAdjuster（进程与优先级联动）**：`bringUpServiceLocked`（`ActiveServices.java:4153`）进程不存在时经 `mAm.startProcessLocked` 冷启；`realStartServiceLocked`（行 4353）启动瞬间调 `updateOomAdjLocked(OOM_ADJ_REASON_START_SERVICE)`（行 4373）抬 adj。**业务边界：进程生老病死归 ProcessList/OOM 体系（详见 06/07），Service 只消费「进程在否」的结论。** 绑定关系（`BIND_IMPORTANT` 等 flags）也会反向影响 adj（2.7/2.12）。

**ActivityThread（客户端执行方）**：所有 Service 生命周期方法在 App 主线程执行——`handleCreateService`（`ActivityThread.java:4513`）反射创建并 `onCreate`，`handleServiceArgs`（行 4709）调 `onStartCommand`，`handleBindService`（行 4569）调 `onBind` 并回传 Binder。**业务边界：服务端只决策，客户端只执行，中间是两次独立 Binder 往返。**

**PackageManagerService / AppRestrictionController / AnrHelper（配角但关键）**：PKMS 提供 `ServiceInfo` 解析；`AppRestrictionController` 决定 `fgRequired` 能否成立（后台启动前台服务限制，详见 10）；`AnrHelper` 在超时（前台 20s / 后台 200s）时走 ANR 流程（详见 08）。

**与其它专题的衔接**：进程启动详见 `ams/06_process`；前台服务限制与后台启动限制详见 `ams/10_fgs_bgstart`；ANR 处理链路详见 `ams/08_error_anr`；OOM 提权详见 `ams/07_memory_oom`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「前台服务 5 秒必须 startForeground」——本版本是 30 秒**：`DEFAULT_SERVICE_START_FOREGROUND_TIMEOUT_MS = 30*1000`（`ActivityManagerConstants.java:232`），且可配置。背旧答案（5s）会被追问翻车。
2. **「stopService 就能销毁服务」——不成立**：必须 start 计数与 bind 连接数**同时归零**才 `bringDownServiceLocked`（2.11）。先 start 再 bind 只调 stop，服务会继续运行——这是线上「服务杀不掉」最常见的原因。
3. **「onStartCommand 的 Intent 每次都有值」——STICKY 重建时是 null**：`START_STICKY` 时进程被杀后重建，`onStartCommand` 收到 null Intent（`ActiveServices.java:4959`），代码里没判空会 NPE。
4. **多次 bind 必须多次 unbind**：`ConnectionRecord` 按连接计数，bind 两次只 unbind 一次会残留连接，导致服务永不销毁（典型泄漏，2.13）。

### 8.2 调试命令（本基线真实可用）

```bash
# 看所有 ServiceRecord 与连接、startId、fgRequired
adb shell dumpsys activity services
# 只看某个包的服务
adb shell dumpsys activity services <包名>
# 前台服务列表（Android 11+）
adb shell dumpsys activity foreground-services
# 手动启动前台服务测试超时（观察 30s 后 ANR 日志）
adb shell am start-foreground-service -n 包名/.服务名
# 观察 Service 生命周期日志
adb logcat -s ActivityManager | grep -iE "Service|ANR in"
```

### 8.3 版本差异（本基线现状）

- **服务逻辑从 AMS 下沉到 ActiveServices**：旧版 `AMS.startServiceLocked` 在本版本是 `ActiveServices.startServiceLocked`（`ActiveServices.java:683`），AMS 只剩转发壳（`ActivityManagerService.java:12729`）。
- **前台服务超时从旧版 5s 变为 30s**：且支持配置（`mServiceStartForegroundTimeoutMs`）。
- **Android 12+ 前台服务类型**：需声明 `foregroundServiceType` 与对应权限，否则 `setForeground` 被拒（`ActiveServices.java:1876` 附近）。
- **本基线含 OEM 钩子**：如 `suppress to start service` 日志（`ActiveServices.java:4275`）可能来自厂商后台限制定制，非 AOSP 主线。

### 8.4 面试陷阱速查

- 问「start 又 bind，stop 后服务销毁吗」→ 不销毁，两计数归零才 `bringDownServiceLocked`。
- 问「Service 20s/200s ANR 怎么来的」→ `SERVICE_TIMEOUT`（`ActiveServices.java:209`，前台）×10 后台（行 212），`serviceDoneExecuting` 清除（行 5063）。
- 问「多次 bind 同一 Service，onBind 调几次」→ 同一 Intent 一次（`IntentBindRecord.requested` 去重，`ActiveServices.java:3061`）；rebind 走 `onRebind`。
- 问「下载服务被杀后想自动续传用哪个返回值」→ `START_REDELIVER_INTENT`（`ActiveServices.java:4976` 保留 `StartItem` 重投）。

### 8.5 与其它专题衔接

- 进程启动与 attach 流程：详见 `ams/06_process`。
- 前台服务与后台启动限制：详见 `ams/10_fgs_bgstart`。
- Service ANR 的 traces 抓取与弹窗：详见 `ams/08_error_anr`。
- 前台服务的 adj 提权机制：详见 `ams/07_memory_oom`。
- 与 Activity 事务化机制的对照：详见 `ams/02_activity_lifecycle`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
