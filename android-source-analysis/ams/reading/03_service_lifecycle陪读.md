# Service 生命周期管理 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/03_service_lifecycle/Service生命周期管理.md`](../03_service_lifecycle/Service生命周期管理.md)（原理、对照表、Top10 面试题都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 `startService`/`bindService`/`stopService` 的基本用法与 `onCreate`/`onStartCommand`/`onBind`/`onDestroy` 回调；了解 Binder 与 Handler。**不需要**预先掌握 `ActiveServices`。
> **预计时长**：2.5-3.5 小时（Stage 1 约 30 分钟，Stage 2-4 各 45 分钟，Stage 5 约 30 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。所有行号均为真实 Grep/Read 核实；与专题正文个别行号相差 1-2 行时**以本文为准**（见卡点清单）。

**一句话坐标**：Service 业务已整体从 AMS 下沉到 `ActiveServices`（`mServices`）。读码时抓住两个模型：**双引用模型**（start 计数与 bind 连接数必须同时归零才销毁）与**三件套**（`ConnectionRecord`/`AppBindRecord`/`IntentBindRecord` 各管一个维度）。

**全景时序图**：
```mermaid
sequenceDiagram
    participant App as App 进程 ContextImpl
    participant AMS as AMS
    participant AS as ActiveServices
    participant SR as ServiceRecord
    participant AT as ActivityThread
    participant Intent as IntentBindRecord
    participant Conn as ConnectionRecord
    App->>AMS: startServiceCommon 跨进程 行1889 / 行1894
    AMS->>AS: startServiceLocked 转发 行12741 / 行683
    AS->>SR: bringUpServiceLocked 行4153
    alt 进程存在
        AS->>AT: realStartServiceLocked scheduleCreateService 行4394
    else 进程不存在
        AS->>AMS: startProcessLocked 冷启并挂入 mPendingServices
        AMS-->>AS: 进程 attach 后补投
        AS->>AT: scheduleCreateService 行4394
    end
    AT->>AT: handleCreateService 行4513 service.onCreate 行4551
    AT-->>AS: serviceDoneExecuting 行4555
    AS->>AT: scheduleServiceArgs 行1110
    AT->>AT: handleServiceArgs 行4709 onStartCommand 行4721
    AT-->>AS: 回传 res 行4730
    App->>AMS: bindService 行12860
    AMS->>AS: bindServiceLocked 行12918
    AS->>Intent: 创建 IntentBindRecord 绑定记录
    Note over Intent: requested 保证 onBind 只调一次 行42
    AS->>AT: requestServiceBindingLocked scheduleBindService 行3665
    AT->>AT: handleBindService 行4569 onBind 行4581
    AT-->>AS: publishService 行4582
    AS->>Conn: publishServiceLocked 行3064 遍历连接
    Conn-->>App: conn.connected 触发 onServiceConnected
    App->>AMS: stopService 或 unbindService
    AMS->>AS: stopServiceLocked 行1220 / unbindServiceLocked 行3150
    AS->>AS: 双引用归零 bringDownServiceLocked 行4590
```
**看图要点**：AMS 只做转发壳，业务 owner 是 `ActiveServices`；start 链路是两次独立 Binder 往返（`scheduleCreateService` 走 `onCreate` 并回 `serviceDoneExecuting`，`scheduleServiceArgs` 走 `onStartCommand` 并回传 res），bind 链路靠 `IntentBindRecord.requested` 去重后经 `publishService` 写入 binder 再由 `publishServiceLocked` 遍历 `ConnectionRecord` 回调客户端；最终只有 `startRequested` 与 `connections` 双引用同时归零才进入 `bringDownServiceLocked` 销毁。

---

## Stage 1：建图——AMS 只做转发，`ActiveServices` 做业务

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 **1131**（`mServices` 字段）、**12741**（`mServices.startServiceLocked(...)`）、**12860**（`bindService`）、**12918**（`mServices.bindServiceLocked(...)`）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\am\ActiveServices.java` 行 **683**（`startServiceLocked` 重载）、**2755**（`bindServiceLocked`）；
- `源码根目录\frameworks\base\core\java\android\app\ContextImpl.java` 行 **1862/1868/1889/1894**。

**先看什么（带着问题）**：为什么在 AMS 里搜不到完整的 `startServiceLocked`？`startForegroundService` 与普通 `startService` 在入口处差在哪？

**答案要点（读完核对）**：
1. `ContextImpl.startService`（行 1862）与 `startForegroundService`（行 1868）都转 `startServiceCommon`（行 1889），后者行 1894 跨进程调 AMS；`startForegroundService` 只是把 `requireForeground = true` 透传。
2. AMS 的 `startService`（转发点在行 12741）只做权限/隔离校验后调 `mServices.startServiceLocked(...)`；`bindService`（行 12860）同理转发行 12918。`mServices` 字段声明在行 1131，构造于行 2464 `new ActiveServices(this)`——**组合关系，不是继承**。
3. 业务 owner 是 `ActiveServices`：行 683 是带 `fgRequired` 参数的重载入口，行 2755 是 bind 入口。旧文章的「`AMS.startServiceLocked`」在本版本应理解为 `ActiveServices.startServiceLocked`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as ContextImpl
    participant AMS as AMS
    participant AS as ActiveServices
    App->>App: startService 行1862
    App->>App: startForegroundService 行1868
    App->>App: 汇入 startServiceCommon 行1889
    App->>AMS: 跨进程调用行1894 requireForeground 透传
    AMS->>AMS: 权限与隔离校验
    AMS->>AS: mServices.startServiceLocked 行12741
    AS->>AS: startServiceLocked 重载 行683
    App->>AMS: bindService 行12860
    AMS->>AS: mServices.bindServiceLocked 行12918
    AS->>AS: bindServiceLocked 行2755
    Note over AMS,AS: 组合关系 mServices 字段 行1131 构造于行2464
```
**看图要点**：`ContextImpl` 的 start 与 startForeground 都汇聚到 `startServiceCommon`，AMS 只做校验再由 `mServices` 字段转发给 `ActiveServices`，真正的业务 owner 是 `ActiveServices.startServiceLocked`（行 683）与 `bindServiceLocked`（行 2755）。

**自测问题**：AMS 的 `startService` 方法体里真正执行启动逻辑了吗？（答：没有，只校验后调 `mServices.startServiceLocked`，转发点行 12741。）

---

## Stage 2：实体与三件套——所有「该不该销毁、向谁回传 Binder」都挂在这里

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\` 目录下的
- `ServiceRecord.java` 行 **69**；
- `ConnectionRecord.java` 行 **40**；
- `AppBindRecord.java` 行 **27**；
- `IntentBindRecord.java` 行 **31、42**；
- 回到 `ActiveServices.java` 行 **2909**（`new ConnectionRecord`）、**2956**（`bringUpServiceLocked`）、**3009/3023**（已收到则回调 / 否则 `requestServiceBindingLocked`）。

**先看什么（带着问题）**：`IntentBindRecord.requested` 字段是干什么的？三件套各自对应「一次连接」「一个 App」「一个 Intent」中的哪一个？

**答案要点（读完核对）**：
1. `ServiceRecord`（行 69 `extends Binder implements ComponentName.WithComponentName`）是 AMS 侧对「一个已声明的 Service 组件」的持久化实体，进程重启、绑定关系、重启队列都挂在它上面。
2. 三件套：`ConnectionRecord`（行 40）对应**一次客户端→Service 的连接**，持有 `IServiceConnection conn`；`AppBindRecord`（行 27）对应**某个 App 进程与某 Service 的绑定关系**；`IntentBindRecord`（行 31）按 `Intent.FilterComparison` 区分同一 Service 的不同 Intent，字段 `requested`（行 42）保证**多次 bind 只调一次 `onBind`**。
3. `ActiveServices.bindServiceLocked`（行 2755）创建 `ConnectionRecord` 挂到 `mServiceConnections`（行 2909）；带 `BIND_AUTO_CREATE` 时先 `bringUpServiceLocked`（行 2956）；已运行且 `b.intent.received` 时直接 `c.conn.connected(...)`（行 3009），否则 `requestServiceBindingLocked`（行 3023）。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AS as ActiveServices
    participant SR as ServiceRecord
    participant Conn as ConnectionRecord
    participant AppB as AppBindRecord
    participant Intent as IntentBindRecord
    participant Client as 客户端 Connection
    AS->>AS: bindServiceLocked 行2755
    AS->>Conn: new ConnectionRecord 行2909
    Conn->>Conn: 挂到 mServiceConnections
    alt 带 BIND_AUTO_CREATE
        AS->>SR: bringUpServiceLocked 行2956
    end
    alt 已运行且 b.intent.received
        AS->>Client: c.conn.connected 行3009
    else 尚未收到 onBind
        AS->>Intent: requestServiceBindingLocked 行3023
        Intent->>Intent: requested 去重 行42 只调一次 onBind
        Intent->>AppB: 记录 App 与 Service 绑定关系 行27
    end
    Note over SR: extends Binder 行69 持久化实体
```
**看图要点**：三件套各管一个维度——`ConnectionRecord` 对应一次连接、`AppBindRecord` 对应一个 App 与某 Service、`IntentBindRecord` 按 Intent 区分并用 `requested` 保证同一 Intent 只调一次 `onBind`。

**自测问题**：同一 Intent 多次 bind，哪个对象保证 `onBind` 只调一次？（答：`IntentBindRecord.requested`，`IntentBindRecord.java` 行 42。）

---

## Stage 3：start 链路——两次独立跨进程往返

**打开**：
- `ActiveServices.java` 行 **683**（入口）→ **855**（调 `startServiceInnerLocked`）→ **1161**（定义）→ **1179**（调 `bringUpServiceLocked`）→ **4153**（`bringUpServiceLocked`）→ **4233**（调 `realStartServiceLocked`）→ **4353**（`realStartServiceLocked`）→ **4394**（`scheduleCreateService`）、**4367**（`bumpServiceExecutingLocked("create")`）、**4417**（`scheduleServiceRestartLocked`）；
- `源码根目录\frameworks\base\core\java\android\app\ActivityThread.java` 行 **1077**（`scheduleCreateService`）、**4513**（`handleCreateService`）、**4551**（`service.onCreate()`）、**4555**（`serviceDoneExecuting`）；**1110**（`scheduleServiceArgs`）、**4709**（`handleServiceArgs`）、**4721**（`onStartCommand`）、**4730**（回传 `serviceDoneExecuting`）。

**先看什么（带着问题）**：`bringUpServiceLocked` 的进程存在性分支在哪一段？为什么 `onCreate` 与 `onStartCommand` 是两次 Binder 往返而不是一次？

**答案要点（读完核对）**：
1. `bringUpServiceLocked`（行 4153）开头两个早退：服务已运行只 `sendServiceArgsLocked`（行 4158）；在 `mRestartingServices` 且非重启路径直接返回。进程不存在时经 `mAm.startProcessLocked` 冷启，并把 `ServiceRecord` 挂到 `mPendingServices`；进程存在时行 4233 直接 `realStartServiceLocked`。
2. `realStartServiceLocked`（行 4353）先 `bumpServiceExecutingLocked(r, execInFg, "create", ...)`（行 4367）启动超时倒计时，再行 4394 `thread.scheduleCreateService(...)` 跨进程；若 `DeadObjectException`，`finally` 中行 4417 安排重启。
3. App 侧 `handleCreateService`（行 4513）反射创建实例 → `service.attach(...)` → 行 4551 `service.onCreate()` → 缓存到 `mServices` → 行 4555 `serviceDoneExecuting` 清除超时。
4. **创建与参数解耦**：随后 AMS 再用 `scheduleServiceArgs`（行 1110）触发 `handleServiceArgs`（行 4709），行 4721 调 `onStartCommand`，行 4730 把返回值 `res` 原样回传。这与 Activity 用 `ClientTransaction` 一次携带多个 LifecycleItem 形成鲜明对照。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App 进程
    participant AS as ActiveServices
    participant SR as ServiceRecord
    participant AT as ActivityThread
    App->>AS: startServiceLocked 行683
    AS->>AS: startServiceInnerLocked 行855 / 定义行1161
    AS->>AS: bringUpServiceLocked 行1179 / 定义行4153
    alt 服务已运行
        AS->>AS: sendServiceArgsLocked 行4158
    else 进程不存在
        AS->>App: startProcessLocked 冷启
        SR->>SR: 挂入 mPendingServices
    else 进程存在
        AS->>AS: realStartServiceLocked 行4233 / 行4353
    end
    AS->>AS: bumpServiceExecutingLocked create 行4367
    AS->>AT: scheduleCreateService 行4394
    AT->>AT: handleCreateService 行4513
    AT->>AT: service.attach 后 service.onCreate 行4551
    AT-->>AS: serviceDoneExecuting 清超时 行4555
    AS->>AT: scheduleServiceArgs 行1110
    AT->>AT: handleServiceArgs 行4709 onStartCommand 行4721
    AT-->>AS: 回传 res 行4730
    Note over AS,AT: 两次独立 Binder 往返
```
**看图要点**：`bringUpServiceLocked` 先处理已运行与冷启两分支，`realStartServiceLocked` 启动超时倒计时后经 `scheduleCreateService` 走到 `onCreate` 并由 `serviceDoneExecuting` 清超时，随后再用 `scheduleServiceArgs` 单独触发 `onStartCommand`，这是与 Activity 单事务最大的差异。

**自测问题**：只有 `startService` 不 `stopSelf`，会触发 `SERVICE_TIMEOUT` ANR 吗？（答：不会，`handleCreateService` 末尾行 4555 已 `serviceDoneExecuting` 清除超时。）

---

## Stage 4：bind 链路——onBind 与 publishService 怎么把 Binder 交回客户端

**打开**：
- `ActiveServices.java` 行 **3653**（`requestServiceBindingLocked`）→ **3665**（`scheduleBindService`）；
- `ActivityThread.java` 行 **1088**（`scheduleBindService`）、**4569**（`handleBindService`）、**4581**（`onBind`）、**4582**（`publishService`）、**4585**（`onRebind`）；
- `ActiveServices.java` 行 **3064**（`publishServiceLocked`）；
- 解绑：`ActiveServices.java` 行 **3150**（`unbindServiceLocked`）。

**先看什么（带着问题）**：`onBind` 与 `onRebind` 分别什么时候调？`publishServiceLocked` 把 Binder 写进了哪个结构？客户端 `onServiceConnected` 是被哪一行触发的？

**答案要点（读完核对）**：
1. `requestServiceBindingLocked`（行 3653）调 `r.app.getThread().scheduleBindService(...)`（行 3665）；进入 App 侧 `handleBindService`（行 4569）：首次绑定行 4581 `s.onBind(data.intent)` 拿 IBinder，行 4582 `publishService(...)` 回传；`data.rebind` 为真时行 4585 调 `onRebind` 而非 `onBind`。
2. `publishServiceLocked`（行 3064）把 binder 写入 `IntentBindRecord.binder`，遍历该 Service 的所有 `ConnectionRecord`，调 `c.conn.connected(...)`——**客户端 `ServiceConnection.onServiceConnected` 正是由这里触发**。
3. `IntentBindRecord.requested`（行 42）去重：同一 `Intent.FilterComparison` 只 `onBind` 一次；不同 Intent 视为不同 `IntentBindRecord`，各自 `onBind` 一次。
4. `unbindServiceLocked`（行 3150）从 `mServiceConnections` 移除连接并递减 `apps` 计数；当 `apps` 为空且 `onUnbind` 返回 `true` 时标记 `doRebind`，下次 bind 走 `requestServiceBindingLocked(..., true)`（行 3020）触发 `onRebind`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AS as ActiveServices
    participant AT as ActivityThread
    participant Intent as IntentBindRecord
    participant Conn as ConnectionRecord
    participant Client as 客户端 ServiceConnection
    AS->>AS: requestServiceBindingLocked 行3653
    AS->>AT: scheduleBindService 行3665
    AT->>AT: handleBindService 行4569
    alt 首次绑定
        AT->>AT: s.onBind data.intent 行4581
    else data.rebind 为真
        AT->>AT: onRebind 行4585
    end
    AT->>AS: publishService 行4582
    AS->>Intent: binder 写入 IntentBindRecord 行3064
    AS->>Conn: 遍历所有 ConnectionRecord
    Conn->>Client: c.conn.connected
    Note over Client: onServiceConnected 由这里触发
    AS->>AS: unbindServiceLocked 行3150
    AS->>Intent: apps 为空且 onUnbind 为真标记 doRebind
```
**看图要点**：客户端 `onServiceConnected` 由 AMS 侧 `publishServiceLocked`（行 3064）遍历 `ConnectionRecord` 调用 `conn.connected` 触发；`onBind` 与 `onRebind` 由 `data.rebind` 分流，`requested` 字段保证同一 Intent 只 `onBind` 一次。

**自测问题**：客户端 bind 两次却只 unbind 一次，会发生什么？（答：`ConnectionRecord` 残留，连接计数不为零，服务永不销毁——典型泄漏。）

---

## Stage 5：稳定性——超时常量、返回值与重启队列

**打开**：
- `ActiveServices.java` 行 **209**（`SERVICE_TIMEOUT`）、**212**（`SERVICE_BACKGROUND_TIMEOUT`）、**3586**（`bumpServiceExecutingLocked` 定义）、**4949/5045**（`serviceDoneExecutingLocked`）、**4958-4976**（`START_*` 分支）、**5063**（`removeMessages`）、**269**（`mRestartingServices`）、**3690**（`scheduleServiceRestartLocked`）、**4064**（`unscheduleServiceRestartLocked`）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerConstants.java` 行 **232**（`DEFAULT_SERVICE_START_FOREGROUND_TIMEOUT_MS`）、**669**（`mServiceStartForegroundTimeoutMs`）；
- `AMS.java` 行 **1509**（`SERVICE_TIMEOUT_MSG = 12`）。

**先看什么（带着问题）**：20s/200s 是怎么算出来的？前台服务转前台的超时真是 5 秒吗？`onStartCommand` 返回值如何变成「被杀重建策略」？

**答案要点（读完核对）**：
1. 前台 `SERVICE_TIMEOUT = 20 * 1000 * HW_TIMEOUT_MULTIPLIER`（行 209），后台 `SERVICE_BACKGROUND_TIMEOUT = SERVICE_TIMEOUT * 10`（行 212，即 200 秒）；`bumpServiceExecutingLocked`（行 3586） `sendMessageDelayed(SERVICE_TIMEOUT_MSG)`，`serviceDoneExecutingLocked` 行 5063 `removeMessages` 取消，超时未取消即 ANR。
2. 前台服务转前台超时**不是 5 秒**：`ActivityManagerConstants.java` 行 232 `DEFAULT_SERVICE_START_FOREGROUND_TIMEOUT_MS = 30 * 1000`，经行 669 的 `mServiceStartForegroundTimeoutMs` 可配置；`scheduleServiceForegroundTransitionTimeoutLocked` 在 `ActiveServices.java` 行 5859。
3. `serviceDoneExecutingLocked`（行 4949/5045）按 `onStartCommand` 返回值设 `ServiceRecord.stopIfKilled`：`START_STICKY`（行 4959）→ 被杀后重建空 Service（Intent 为 null，代码不判空会 NPE）；`START_NOT_STICKY`（行 4966）→ 不重建；`START_REDELIVER_INTENT`（行 4976）→ 重建并重投最后一个 Intent。
4. 崩溃/启动失败进 `mRestartingServices`（行 269），`scheduleServiceRestartLocked`（行 3690）按 `nextRestartTime` 递增退避；`stopSelf`/`stopService` 先 `unscheduleServiceRestartLocked`（行 4064）从队列移除，避免「已停服务又被拉起」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AS as ActiveServices
    participant SR as ServiceRecord
    participant H as AMS Handler 消息12
    participant Const as ActivityManagerConstants
    participant Q as mRestartingServices
    AS->>H: bumpServiceExecutingLocked 行3586 sendMessageDelayed
    Note over AS,H: SERVICE_TIMEOUT 20s 行209 后台 200s 行212
    alt 超时前回调
        AS->>H: serviceDoneExecutingLocked removeMessages 行5063
        AS->>SR: 按返回值设 stopIfKilled 行4958
        Note over SR: START_STICKY 行4959 重建空 Service
        Note over SR: START_NOT_STICKY 行4966 不重建
        Note over SR: START_REDELIVER_INTENT 行4976 重投 Intent
    else 超时未取消
        H->>AS: SERVICE_TIMEOUT_MSG 触发 ANR
    end
    Const->>AS: mServiceStartForegroundTimeoutMs 默认 30s 行232 / 行669
    AS->>Q: scheduleServiceRestartLocked 行3690 退避入队
    Note over Q: 声明于行269 按 nextRestartTime 递增退避
    AS->>Q: unscheduleServiceRestartLocked 行4064 停止时移除
```
**看图要点**：前台超时 20s、后台 200s，`bumpServiceExecutingLocked` 埋消息、`serviceDoneExecutingLocked` 在行 5063 撤销，超时未取消才 ANR；`onStartCommand` 返回值决定重建策略，前台服务转前台上限是 30s 可配置而非 5 秒。

**自测问题**：想让「下载服务」被杀后自动续传该用哪个返回值？（答：`START_REDELIVER_INTENT`，行 4976，因保留了 `StartItem`。）

---

## Stage 6：停止与销毁——双引用归零才真正干掉服务

**打开**：`ActiveServices.java` 行 **1220/1248**（`stopServiceLocked`）、**4590**（`bringDownServiceLocked`）、**4587**（调用点）；`源码根目录\frameworks\base\core\java\android\app\ActivityThread.java` 行 **4745**（`handleStopService`）。

**先看什么（带着问题）**：为什么「先 start 再 bind，只调 stopService」服务不会销毁？销毁前客户端会收到什么通知？

**答案要点（读完核对）**：
1. `stopServiceLocked`（行 1248，内部重载行 1220）只清除 `ServiceRecord.startRequested` 与已投递的 `StartItem`，**不直接销毁**。
2. 真正销毁由 `bringDownServiceLocked`（行 4590，调用点行 4587）完成，且只在 `startRequested == false` 且 `connections` 为空时被 `bringDownIfNeededLocked` 调用——这就是**双引用模型**的落点。
3. 销毁时：遍历 `ConnectionRecord` 置 `serviceDead = true` 并 `conn.connected(name, null, true)` 通知客户端「服务已死」；对 `hasBound` 的 `IntentBindRecord` 调 `scheduleUnbindService` 触发 `onUnbind`；最后 `scheduleStopService` 触发 `onDestroy`（客户端 `handleStopService` 行 4745）。
4. 验证命令：
```bash
adb shell dumpsys activity services            # 看所有 ServiceRecord、连接数、startId、fgRequired
adb shell dumpsys activity services <包名>     # 只看某个包
adb shell dumpsys activity foreground-services # Android 11+ 前台服务列表
adb shell am start-foreground-service -n 包名/.服务名  # 观察 30s 后 ANR 日志
adb logcat -s ActivityManager | grep -iE "Service|ANR in"
```

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as 调用方
    participant AS as ActiveServices
    participant SR as ServiceRecord
    participant AT as ActivityThread
    participant Client as 客户端 Connection
    participant ADB as adb shell
    App->>AS: stopServiceLocked 行1220 / 行1248
    AS->>SR: 清除 startRequested 与 StartItem 不直接销毁
    AS->>AS: 检查连接与启动双引用
    alt startRequested 为假且 connections 为空
        AS->>AS: bringDownServiceLocked 行4590 / 行4587
        AS->>Client: serviceDead 为真 conn.connected null 通知服务已死
        AS->>AT: scheduleUnbindService 触发 onUnbind
        AS->>AT: scheduleStopService 触发 onDestroy
        AT->>AT: handleStopService 行4745
    else 仍有连接
        Note over AS: 双引用未归零 服务继续存活
    end
    ADB->>AS: dumpsys activity services 与 foreground-services
    ADB->>ADB: am start-foreground-service 观察 30s 后 ANR 日志
    ADB->>ADB: logcat -s ActivityManager 过滤 Service 与 ANR
```
**看图要点**：`stopServiceLocked` 只清 `startRequested` 与 `StartItem`，真正销毁由双引用同时归零后的 `bringDownServiceLocked`（行 4590）完成，销毁时先通知客户端服务已死、再 `onUnbind`、最后 `onDestroy`。

**自测问题**：`stopService` 后服务还会被重启吗？（答：不会，`stopService` 路径会先 `unscheduleServiceRestartLocked`（行 4064）把 `ServiceRecord` 从 `mRestartingServices` 移除。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **旧方法名已搬家**：旧文 `AMS.startServiceLocked` 在本版本是 `ActiveServices.startServiceLocked`（行 683），AMS 只剩转发（行 12741）。同理 `bindServiceLocked` 在行 2755，不在 AMS。
2. **行号微偏移**：专题正文的 `serviceDoneExecutingLocked` 写 5045（那是**私有重载**），公开重载实际在行 4949；`startServiceCommon` 写 1889 ✓，但 `ContextImpl.startService` 转发点在行 1864（正文写 1862 是方法声明行）。以本文核实值为准。
3. **前台服务超时是 30 秒不是 5 秒**：`ActivityManagerConstants.java` 行 232，且可配置（行 669）；背旧答案会被追问翻车。
4. **STICKY 重建时 Intent 为 null**：`START_STICKY`（行 4959）重建空 Service，`onStartCommand` 收到 null，代码里没判空会 NPE。
5. **双引用模型是 Service 与 Activity 最大差异**：`startRequested` 与 `connections` 必须**同时归零**才销毁（行 4590）；Activity 由 Task 出栈/finish 单一路径管理。
6. **两次 Binder 往返别记成一次**：`scheduleCreateService`（行 4394 / ActivityThread 行 1077）走 `onCreate`；`scheduleServiceArgs`（行 1110）走 `onStartCommand`。Activity 才是一次 `ClientTransaction` 带多个 LifecycleItem。
7. **厂商定制**：`suppress to start service` 日志（行 4275）可能来自 OEM 后台限制钩子，非 AOSP 主线；`mAmsExt` 之类注入同理，排查时别误判为标准逻辑。
8. **前台服务类型权限**：Android 12+ 需声明 `foregroundServiceType` 与对应权限，否则 `setForeground` 被拒（`ActiveServices.java` 行 1876 附近），属权限层而非生命周期主干。

---

## 通关标准

- 能用自己的话讲出主链：**App `startService`/`bindService` → `ContextImpl` → AMS 转发壳 → `ActiveServices` 决策（进程在否两分支）→ `scheduleCreateService`/`scheduleBindService` → App 主线程 `onCreate`/`onBind`/`onStartCommand` → `serviceDoneExecuting`/`publishService` 回传 → 双引用归零后 `bringDownServiceLocked` 销毁**。
- 能在源码里指出关键分支：进程存在性判断（`bringUpServiceLocked` 行 4153/4233）、`onBind` 去重（`IntentBindRecord.requested` 行 42）、返回值策略（`serviceDoneExecutingLocked` 行 4959/4966/4976）、双引用销毁（行 4590）。
- 能回答本文全部自测问题，尤其能解释「先 start 再 bind 只 stop 不销毁」与「前台服务 30 秒」。
- 能独立完成 Stage 6 的 `dumpsys activity services` 验证，并说出输出中的连接数/startId 对应源码哪一行。

---

## 回到专题

读完之后回到 [`Service生命周期管理.md`](../03_service_lifecycle/Service生命周期管理.md) 对应章节，把路线串成原理：

- 第 1 章「功能说明与设计理念」——核对「为什么 AMS 不直接管 Service」「为什么 start 与 bind 双态并存」。
- 第 1.5 节「阅读路线图」——把本文 Stage 1-4 与那张调用顺序图逐行对照。
- 第 2 章「核心代码剖析」2.1-2.13——逐段核对，重点看 2.11（停止与销毁）与 2.12（重启队列）。
- 第 4 章「大厂面试题 Top 10」——重点看 Q1/Q2/Q3/Q7/Q10，检验能否用源码行号作答。
- 第 6.1 节「Service 与 Activity 生命周期机制对照表」——用本文 Stage 3/Stage 4 的结论回头验证「两次 Binder vs 一次事务」。
- 第 8 章「教学专家补充」——回看版本差异（8.3）与厂商定制提示（8.3 末段）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
