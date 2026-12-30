# 广播机制 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/04_broadcast/广播机制.md`](../04_broadcast/广播机制.md)（原理、Top10 面试题、模块关系图都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 `sendBroadcast`/`registerReceiver` 的基本用法、动态与静态注册的区别；了解 Binder 与 Handler。**不需要**预先了解 `BroadcastDispatcher`。
> **预计时长**：3-4 小时（Stage 1 约 30 分钟，Stage 2-5 各 40-50 分钟，Stage 6 约 30 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。所有行号均为真实 Grep/Read 核实；与专题正文个别行号相差 1-2 行时**以本文为准**（见卡点清单）。

**一句话坐标**：AMS 把广播拆成四层——`mReceiverResolver`（查找）+ `broadcastIntentLocked`（决策）+ `BroadcastQueue`（并行/串行执行）+ `BroadcastDispatcher`（延后与限流），跨进程投递统一走 `IApplicationThread` 单向 Binder。读码时始终盯住三条线：**两套接收者结构**、**队列选择**、**有序广播靠 `finishReceiver` 回调推进**。

**全景时序图**：
```mermaid
sequenceDiagram
    participant App as 发送方 App
    participant AMS as AMS
    participant Resolver as mReceiverResolver
    participant BQ as BroadcastQueue
    participant Disp as BroadcastDispatcher
    participant AT as ActivityThread
    participant Recv as BroadcastReceiver
    App->>AMS: registerReceiverWithFeature 行13318
    AMS->>AMS: ReceiverList 与 BroadcastFilter 登记 行13481 / 行13540
    AMS->>Resolver: addFilter 动态接收者入表
    App->>AMS: broadcastIntentLocked 行13825
    AMS->>AMS: 加 FLAG_EXCLUDE_STOPPED_PACKAGES 行13850
    AMS->>AMS: collectReceiverComponents 静态现查 PMS 行13622
    AMS->>Resolver: queryIntent 收集动态接收者 行14388
    AMS->>AMS: broadcastQueueForIntent 选队列 行681
    AMS->>BQ: enqueueParallelBroadcastLocked 行14440
    AMS->>BQ: enqueueOrderedBroadcastLocked 行14555
    BQ->>Disp: 有序队列经 getNextBroadcastLocked 行1230
    BQ->>AT: 并行直投 deliverToRegisteredReceiverLocked 行1183
    Disp->>BQ: 有序广播逐个接收者
    BQ->>AT: 派发前做后台限制判定 行1678
    AT->>Recv: handleReceiver 行4319 onReceive 行4372
    Recv-->>AMS: finishReceiver 行14786
    AMS->>BQ: processNextBroadcastLocked 推进
    alt 超时未回执
        BQ->>AMS: broadcastTimeoutLocked 行2078 appNotResponding 行2184
    end
```
**看图要点**：一次 `sendBroadcast` 先收集两套接收者（静态现查 PMS、动态查 `mReceiverResolver`），由 `broadcastQueueForIntent` 选定四条队列之一，随后最多拆成两条 `BroadcastRecord`——动态接收者进并行队列直投不等回调、合并后的记录进有序队列经 `BroadcastDispatcher` 逐个派发并在派发端做隐式广播限制；只有有序队列布置超时并依赖客户端 `finishReceiver` 回执推进，超时才走 `broadcastTimeoutLocked` 报广播 ANR。

---

## Stage 1：鸟瞰——先搞清「有几个池子、几条队列」

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 **529-530**（超时常量）、**664-702**（队列字段与 `broadcastQueueForIntent`）、**1074/1080/1128**（三张表）、**2436-2462**（构造里的队列初始化）；再打开 `源码根目录\frameworks\base\services\core\java\com\android\server\am\BroadcastQueue.java` 行 **104/139/203/241**（类声明、并行容器、超时消息、Dispatcher 实例）。

**先看什么（带着问题）**：动态接收者存在哪？静态接收者存在哪？四条队列分别叫什么、超时多少？`BroadcastQueue` 是抽象类还是有子类？

**答案要点（读完核对）**：
1. 三张表：`mRegisteredReceivers`（行 1074，key 是 receiver 的 IBinder）、`mReceiverResolver`（行 1080，`IntentResolver<BroadcastFilter, BroadcastFilter>`）、`mStickyBroadcasts`（行 1128，按 userId 再按 action 分桶）。**动态接收者在 AMS 内存里，静态接收者不缓存**。
2. 四条队列：`mBroadcastQueues = new BroadcastQueue[4]`（行 671），构造于行 2451/2453 等，名字 `foreground`/`background`/`offload_bg`/`offload_fg`；**下标 0 是前台**，dump/遍历优先级最高。
3. 选队列唯一入口 `broadcastQueueForIntent`（行 681）：先判 `FLAG_RECEIVER_OFFLOAD_FOREGROUND` → `FLAG_RECEIVER_OFFLOAD` → `FLAG_RECEIVER_FOREGROUND`（行 701 决定 fg/bg）。超时常量 `BROADCAST_FG_TIMEOUT = 10*1000*HW_MULT`（行 529）、`BROADCAST_BG_TIMEOUT = 60*1000*HW_MULT`（行 530），赋值在行 2436/2440/2444。
4. `BroadcastQueue` 是 `public final class`（行 104），**无子类**；`am/` 目录下**不存在** `BroadcastQueueModernImpl.java`/`BroadcastQueueImpl.java`。本版本是「BroadcastQueue + BroadcastDispatcher 双类架构」，且是 **4 条队列**，不是老网的「单队列」也不是新版的「按进程建队列」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AMS as AMS
    participant RecvMap as mRegisteredReceivers
    participant Resolver as mReceiverResolver
    participant Sticky as mStickyBroadcasts
    participant BQ as BroadcastQueue
    AMS->>RecvMap: 动态接收者登记 行1074
    AMS->>Resolver: IntentResolver 按 Intent 查找 行1080
    AMS->>Sticky: 按 userId 与 action 分桶 行1128
    AMS->>BQ: new BroadcastQueue x4 行671 / 行2436
    Note over BQ: 下标0 前台 foreground background offload_bg offload_fg
    AMS->>AMS: broadcastQueueForIntent 行681
    alt 带 FLAG_RECEIVER_OFFLOAD_FOREGROUND
        AMS-->>BQ: 选 offload_fg
    else 带 FLAG_RECEIVER_OFFLOAD
        AMS-->>BQ: 选 offload_bg
    else 带 FLAG_RECEIVER_FOREGROUND 行701
        AMS-->>BQ: 选 foreground
    else 其余
        AMS-->>BQ: 选 background
    end
    Note over BQ: FG 10s 行529 BG 60s 行530
    Note over BQ: public final class 行104 无子类
```
**看图要点**：三张表各管一件事（动态接收者、按 Intent 查过滤器、粘性广播），四条队列由 `broadcastQueueForIntent` 按 offload 与前台 flag 唯一选定，`BroadcastQueue` 是 `final class` 无子类。

**自测问题**：`dumpsys activity broadcasts` 里看到的 "background" 分节，对应源码哪一行？（答：行 2453 附近创建名为 `"background"` 的 `BroadcastQueue`。）

---

## Stage 2：注册链路——从 ContextImpl 到 AMS 的两张表

**打开**：`源码根目录\frameworks\base\core\java\android\app\ContextImpl.java` 行 **1789-1827**（`registerReceiverInternal`）；`AMS.java` 行 **13318**（`registerReceiverWithFeature`）、**13481-13528**（`ReceiverList`/`BroadcastFilter` 登记）；`源码根目录\frameworks\base\services\core\java\com\android\server\am\ReceiverList.java` 行 **36-45/67**（类声明与死亡回调）；`源码根目录\frameworks\base\services\core\java\com\android\server\am\BroadcastFilter.java` 行 **26**（类声明）。

**先看什么（带着问题）**：为什么 `registerReceiver` 能同步拿到一个 Intent 返回值？动态注册为什么随进程死亡自动消失？`ReceiverList` 为什么要重写 `equals`？

**答案要点（读完核对）**：
1. `ContextImpl.registerReceiverInternal`（行 1789）默认用 `mMainThread.getHandler()`（决定 `onReceive` 跑主线程），把 receiver 包成 `IIntentReceiver`，行 1816 跨进程调 `registerReceiverWithFeature`——**这是有返回值的 Binder 调用**，返回值就是匹配到的第一条粘性广播。
2. AMS 侧以 `receiver.asBinder()` 为 key 查 `mRegisteredReceivers`（行 13491），不存在则 `new ReceiverList`（行 13481）并做 1000 上限检查（`MAX_RECEIVERS_ALLOWED_PER_APP`）；过滤器包成 `BroadcastFilter` 后行 13540 `mReceiverResolver.addFilter(getPackageManagerInternal().snapshot(), bf)`。
3. `ReceiverList extends ArrayList<BroadcastFilter>`（行 36）同时实现 `IBinder.DeathRecipient`；`binderDied()`（行 67）把 `linkedToDeath` 置回 false 后直接 `owner.unregisterReceiver(receiver)`（行 69）——**绕回 AMS 的正常注销流程**，这就是动态注册自动消失的根因。
4. 注册表与解析器分工：`mRegisteredReceivers` 按 IBinder 找人以便清理（反查），`mReceiverResolver` 按 Intent 找过滤器以便投递（正查）。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as ContextImpl
    participant AMS as AMS
    participant RL as ReceiverList
    participant BF as BroadcastFilter
    participant Res as mReceiverResolver
    participant PMS as PMS
    App->>App: registerReceiverInternal 行1789
    App->>App: 取 mMainThread.getHandler 包成 IIntentReceiver
    App->>AMS: registerReceiverWithFeature 跨进程有返回值 行1816
    AMS->>AMS: 按 receiver.asBinder 查 mRegisteredReceivers 行13491
    alt 未登记
        AMS->>RL: new ReceiverList 行13481
        Note over RL: 检查 1000 上限 行13484
        AMS->>BF: 包成 BroadcastFilter
        BF->>Res: addFilter 行13540
        Res->>PMS: getPackageManagerInternal snapshot
    else 已登记
        AMS->>AMS: 复用已有 ReceiverList
    end
    AMS-->>App: 返回匹配到的第一条粘性广播
    RL-->>AMS: binderDied 行67 自动注销 receiver
```
**看图要点**：注册是有返回值的 Binder 调用，返回值即首条匹配的粘性广播；`ReceiverList` 实现死亡回调，`binderDied`（行 67）绕回 AMS 正常注销流程，这是动态注册随进程死亡自动消失的根因。

**自测问题**：一个进程能注册无限个 receiver 吗？（答：不能，AMS 行 13484-13485 检查 1000 上限，超了抛 `IllegalStateException`。）

---

## Stage 3：发送链路——`broadcastIntentLocked` 四段式

**打开**：`AMS.java` 行 **13825**（`broadcastIntentLocked` 定义）、**13850/13854**（flag）、**14011-14015**（后台白名单）、**14282-14347**（sticky 写入）、**14359-14397**（接收者收集）、**14407-14556**（分流入队）。

**先看什么（带着问题）**：一次 `sendBroadcast` 最多产生几个 `BroadcastRecord`？无序广播里的静态接收者是并行的吗？为什么行 13838 要加 `FLAG_EXCLUDE_STOPPED_PACKAGES`？

**答案要点（读完核对）**：
1. 入口先加 flag：行 13850 `FLAG_EXCLUDE_STOPPED_PACKAGES`（被强停/从未启动的包连查询都不被选中）；行 13854 开机未就绪时强制 `FLAG_RECEIVER_REGISTERED_ONLY`（不拉新进程）；行 14011/14015 命中系统白名单 action 时加 `FLAG_RECEIVER_INCLUDE_BACKGROUND`。
2. 粘性写入 `mStickyBroadcasts`（行 1128）：同 action 且 `filterEquals` 命中则覆盖，否则追加；**粘性不能带接收方权限**（源码直接返回 `BROADCAST_STICKY_CANT_HAVE_PERMISSION`），这是它被废弃的安全根因。
3. 两套接收者分别收集：静态走 `collectReceiverComponents`（行 13622，每次现查 PMS），动态走 `mReceiverResolver.queryIntent`（行 14388/14397）。
4. **分流入队是本阶段最关键的一段**：无序且有动态接收者时，行 14440 `enqueueParallelBroadcastLocked` + 行 14441 `scheduleBroadcastsLocked`，随后把 `registeredReceivers` 置空；行 14555 `enqueueOrderedBroadcastLocked` + 行 14556 把合并后的记录入有序队列。**一次 sendBroadcast 最多 2 条 `BroadcastRecord`：并行给动态、有序给静态**。**无序广播里静态接收者仍然串行执行**，只有动态接收者真并行——这是网文最常见的错误。
5. priority 归并只在有序场景生效（行 14478-14505 一带），无序时 `registeredReceivers` 已置空，归并几乎空转。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as 发送方
    participant AMS as AMS
    participant Sticky as mStickyBroadcasts
    participant PMS as PMS
    participant Res as mReceiverResolver
    participant BQ as BroadcastQueue
    App->>AMS: broadcastIntentLocked 行13825
    AMS->>AMS: 加 FLAG_EXCLUDE_STOPPED_PACKAGES 行13850
    alt 开机未就绪
        AMS->>AMS: 强制 FLAG_RECEIVER_REGISTERED_ONLY 行13854
    end
    alt 粘性广播
        AMS->>Sticky: 写入或覆盖 行14282
        Note over Sticky: 不能带接收方权限
    end
    AMS->>PMS: collectReceiverComponents 静态接收者 行13622
    AMS->>Res: queryIntent 动态接收者 行14388
    alt 无序且有动态接收者
        AMS->>BQ: enqueueParallelBroadcastLocked 行14440
        AMS->>BQ: scheduleBroadcastsLocked 行14441
        AMS->>AMS: registeredReceivers 置空
    end
    AMS->>BQ: enqueueOrderedBroadcastLocked 行14555
    Note over AMS,BQ: 一次发送最多 2 条 BroadcastRecord
```
**看图要点**：静态接收者每次现查 PMS、动态接收者查内存表；分流入队时动态接收者进并行队列后 `registeredReceivers` 置空，合并后的记录进有序队列，所以一次 `sendBroadcast` 最多产生 2 条 `BroadcastRecord`，无序广播里的静态接收者仍是串行执行。

**自测问题**：为什么静态接收者「进程没起来也能被拉起」，而动态接收者不行？（答：静态每次现查 PMS（行 13622），动态只存 AMS 内存且随进程死亡注销（ReceiverList 行 67）。）

---

## Stage 4：队列执行——并行直投与有序逐个

**打开**：`BroadcastQueue.java` 行 **1145-1200**（`processNextBroadcastLocked` 并行段）、**1220-1300**（有序取件与结束）、**1446-1492**（取下一接收者+布置超时+分流）、**1677-1705**（后台限制）、**1861-1926**（拉起进程）、**399-434**（`sendPendingBroadcastsLocked`）。

**先看什么（带着问题）**：有序广播为什么必须等 `finishReceiver`？Android 8.0 隐式广播限制到底在哪一行拦？一条队列能同时挂起几个广播等进程？

**答案要点（读完核对）**：
1. 并行段：行 1160-1186 `while (mParallelBroadcasts.size() > 0)` 一次性 `deliverToRegisteredReceiverLocked`（行 1183）投给所有接收者，行 1186 `addBroadcastToHistoryLocked` 直接归档，**不等回调**——所以并行路径不触发广播 ANR。
2. 有序段：行 1230 `r = mDispatcher.getNextBroadcastLocked(now)` 必须向 Dispatcher 要下一条；行 1446 `int recIdx = r.nextReceiver++` 每次只取一个；行 1478 `setBroadcastTimeoutLocked(timeoutTime)` 布置超时；行 1492 按 `BroadcastFilter`（动态）或 `ResolveInfo`（静态）分流投递。
3. 后台限制**在派发端逐个接收者拦**：行 1678 `getAppStartModeLOSP(...)`，行 1681 判返回值 ≠ `APP_START_MODE_NORMAL`；行 1691-1696 四条件（`FLAG_RECEIVER_EXCLUDE_BACKGROUND` 或 `component==null && package==null && 未带 INCLUDE_BACKGROUND && 非签名权限`）同时满足即「隐式广播」，行 1697 `addBackgroundCheckViolationLocked`、行 1702 `skip = true`。**显式广播（`setPackage`/`setComponent`）不受此限**。
4. 进程不存在时：行 1901 `mService.startProcessLocked(...)` 拉起，`HostingRecord.HOSTING_TYPE_BROADCAST`；行 1924 `mPendingBroadcast = r`。**每条队列同时只允许一个挂起广播**；进程 attach 后 `sendPendingBroadcastsLocked`（行 399）取回并补投。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant BQ as BroadcastQueue
    participant Disp as BroadcastDispatcher
    participant AMS as AMS
    participant AT as App 进程
    participant Proc as ProcessList
    BQ->>BQ: processNextBroadcastLocked 并行段 行1145
    loop mParallelBroadcasts 非空 行1160
        BQ->>AT: deliverToRegisteredReceiverLocked 行1183
        BQ->>BQ: addBroadcastToHistoryLocked 行1186 不等回调
    end
    BQ->>Disp: getNextBroadcastLocked 行1230
    Disp-->>BQ: 返回下一条有序广播
    BQ->>BQ: nextReceiver++ 取一个接收者 行1446
    BQ->>BQ: setBroadcastTimeoutLocked 行1478
    BQ->>AMS: getAppStartModeLOSP 后台限制 行1678
    alt 满足隐式广播四条件 行1691
        BQ->>BQ: addBackgroundCheckViolationLocked 行1697
        BQ->>BQ: skip = true 行1702
    else 正常派发
        alt 进程不存在
            BQ->>Proc: startProcessLocked 行1901
            BQ->>BQ: mPendingBroadcast = r 行1924
        else 进程存在
            BQ->>AT: 派发广播
        end
    end
```
**看图要点**：并行段一次性投递并直接归档、不等回调也不布置超时；有序段逐个接收者取件、布置超时并在派发端做后台限制四条件判定，命中即 `skip = true`（行 1702）；进程不存在时 `mPendingBroadcast = r` 且每条队列同时只允许一个挂起广播。

**自测问题**：`am broadcast -a xxx` 隐式发送静态接收者收不到，加上 `-p 包名` 就收到了——对应哪几行？（答：隐式判定四条件行 1691-1696，`skip = true` 行 1702；加 `-p` 后 `getPackage() != null`，条件不成立。）

---

## Stage 5：回执、Dispatcher 与 ANR——广播的「推进器」在哪

**打开**：
- `源码根目录\frameworks\base\core\java\android\app\ActivityThread.java` 行 **4319-4388**（`handleReceiver`）；
- `源码根目录\frameworks\base\core\java\android\content\BroadcastReceiver.java` 行 **271-289**（`sendFinished`）、**391-393**（`goAsync`）；
- `AMS.java` 行 **14786**（`finishReceiver`）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\am\BroadcastDispatcher.java` 行 **48/172/233/235/237/243/506/814/1087**；
- `BroadcastQueue.java` 行 **2078-2186**（`broadcastTimeoutLocked`）。

**先看什么（带着问题）**：`goAsync` 能随便耗时吗？alarm 广播为什么比普通有序广播先发？广播 ANR 的三道放行门是什么？

**答案要点（读完核对）**：
1. `handleReceiver`（行 4319）行 4351 反射创建 receiver，行 4371 `setPendingResult`，行 4372 `onReceive`，行 4388 未调 `goAsync` 时 `data.finish()` 自动回执；`goAsync`（`BroadcastReceiver.java` 行 391）只是把 `mPendingResult` 置 null（行 393）让自动 finish 落空，**AMS 侧超时计时器照常跑**。
2. AMS `finishReceiver`（行 14786）按 flags 反查队列 → `finishReceiverLocked` → `processNextBroadcastLocked`。`PendingResult` 携带 `mFlags` 就是为让 AMS 用同一套规则反查队列。
3. `BroadcastDispatcher`（行 48）是「有序队列之上的策略层」：三结构 `mOrderedBroadcasts`（行 233）、`mDeferredBroadcasts`（行 235，按 uid 延后）、`mAlarmBroadcasts`（行 237，alarm 优先），外加 `mUser2Deferred`（行 243，按用户分桶的 BOOT_COMPLETED）。取件入口 `getNextBroadcastLocked`（行 814）；alarm 优先来自注册 `InFlightListener`（行 172）并由 `LocalServices.getService(AlarmManagerInternal.class)`（行 506）驱动——**方向是 AlarmManager 推给 Dispatcher，不是 Dispatcher 去查**。
4. 超时三道门：`broadcastTimeoutLocked`（行 2078）先查 `mDispatcher.isEmpty()`（行 2083），再 `!mService.mProcessesReady` 直接 return（行 2090）、`r.timeoutExempt` 直接 return（行 2097），行 2105 计算 `timeoutTime`、行 2115 提前唤醒则滚动续期；真超时才行 2138 打日志、行 2142 `anrCount++`、行 2151 标 `DELIVERY_TIMEOUT`、行 2179 强 finish、行 2181 推进队列，最后行 2184 `mAnrHelper.appNotResponding` 报 ANR。
5. 超时值带 `HW_TIMEOUT_MULTIPLIER`（AMS 行 529/530），`BroadcastConstants.DEFAULT_TIMEOUT`（行 52）只是默认且支持 `Settings.Global` 覆盖（行 166-168），所以 10s/60s 不是硬编码。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AT as ActivityThread
    participant Recv as BroadcastReceiver
    participant PR as PendingResult
    participant AMS as AMS
    participant BQ as BroadcastQueue
    participant Disp as BroadcastDispatcher
    participant Alarm as AlarmManagerInternal
    AT->>Recv: handleReceiver 反射创建 行4319 / 行4351
    AT->>PR: setPendingResult 行4371
    AT->>Recv: onReceive 行4372
    alt 未调 goAsync
        AT->>AMS: data.finish 自动回执 行4388
    else 调 goAsync 行391
        Recv->>PR: mPendingResult 置 null 行393
        Note over PR: AMS 侧超时计时器照常跑
        Recv->>AMS: sendFinished 行271 手动回执
    end
    AMS->>BQ: finishReceiver 行14786 反查队列
    BQ->>BQ: processNextBroadcastLocked 推进
    Alarm->>Disp: InFlightListener 推送 alarm 行172
    Note over Disp: getNextBroadcastLocked 行814 优先取 mAlarmBroadcasts
    BQ->>BQ: broadcastTimeoutLocked 行2078
    alt 命中豁免门
        Note over BQ: 行2083 isEmpty 行2090 未就绪 行2097 timeoutExempt
    else 真超时
        BQ->>AMS: mAnrHelper.appNotResponding 行2184
    end
```
**看图要点**：`goAsync` 只是把 `mPendingResult` 置 null 让自动 finish 落空，服务端超时计时器照常走；`BroadcastDispatcher` 是策略层，alarm 由 `AlarmManager` 推送优先派发；超时判定有三道豁免门，真超时才标 `DELIVERY_TIMEOUT` 并报广播 ANR。

**自测问题**：无序广播会触发广播 ANR 吗？（答：不会。并行路径不调 `setBroadcastTimeoutLocked`（行 1478 仅在有序分支）；动态接收者卡主线程会引发其它类型 ANR，但不是广播 ANR。）

---

## Stage 6：动手验证——亲手复现隐式广播限制

**打开**：不需要新源码；用 adb 观察 Stage 1/3/4 的落点。

**先看什么（带着问题）**：广播进了哪条队列？是否被后台限制 skip？超时日志长什么样？

**答案要点（读完核对）**：
```bash
adb shell dumpsys activity broadcasts                # 四条队列节名，对应行 2451-2457
adb shell dumpsys activity broadcasts history        # 只看历史
adb shell dumpsys activity broadcast-stats           # 独立命令，找慢接收者
adb shell am broadcast -a android.intent.action.MY_TEST          # 隐式：静态接收者应被 skip
adb shell am broadcast -a android.intent.action.MY_TEST -p 包名  # 显式：应能收到
adb logcat -s BroadcastQueue
adb logcat | grep "Background execution not allowed"  # 对应行 1699
adb logcat | grep "Timeout of broadcast"               # 对应行 2138
```
排查顺序：先看 `dumpsys activity broadcasts` 的**四条队列节名**确认进哪条队列 → 再看 `history` 确认是否派发过 → 最后用 `broadcast-stats` 找慢接收者。**队列选错**（漏加/误加 `FLAG_RECEIVER_FOREGROUND` 导致 60s 预期变 10s）是实际项目里最常见的一类问题。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant AMS as AMS
    participant BQ as BroadcastQueue
    participant Log as logcat
    ADB->>AMS: dumpsys activity broadcasts 看四条队列节名
    AMS-->>ADB: 对应行2451-2457
    ADB->>AMS: dumpsys activity broadcasts history 看是否派发
    AMS-->>ADB: 返回派发历史
    ADB->>AMS: dumpsys activity broadcast-stats 找慢接收者
    AMS-->>ADB: 返回慢接收者统计
    ADB->>AMS: am broadcast -a MY_TEST 隐式
    AMS-->>BQ: 静态接收者被 skip 行1702
    ADB->>AMS: am broadcast -a MY_TEST -p 包名 显式
    AMS-->>ADB: 显式广播应能收到 行1691 条件不成立
    ADB->>Log: logcat -s BroadcastQueue
    Log-->>ADB: Background execution not allowed 对应行1699
    Log-->>ADB: Timeout of broadcast 对应行2138
    Note over ADB: 排查顺序 队列节名 到 history 到 broadcast-stats
```
**看图要点**：隐式与显式广播的对照实验对应行 1691-1696 的四条件与行 1702 的 `skip = true`；排查时先看 `dumpsys activity broadcasts` 确认进哪条队列，再看 history 是否派发，最后用 `broadcast-stats` 定位慢接收者。

**自测问题**：为什么 `addBackgroundCheckViolationLocked` 打了日志但广播没派发？（答：行 1697 记违规后行 1702 `skip = true`，该接收者被跳过；这正是 Android 8.0 隐式广播限制的落点。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **行号偏移**：专题正文写 `mRegisteredReceivers` 行 1073 / `mStickyBroadcasts` 行 1127 / `broadcastIntentLocked` 行 13813 / `finishReceiver` 行 14774，本文核实为 **1074 / 1128 / 13825 / 14786**；入队行专题 2.5 写 14428/14543，实际核实为 **14440 / 14555**（专题 7.3.1 用的也是 14440/14555）。以本文为准。
2. **「无序广播 = 全部并行」是错的**：只有动态接收者进并行队列（行 14440），静态接收者合并进有序记录（行 14555）串行执行。
3. **广播 ANR 只在有序队列**：`setBroadcastTimeoutLocked`（行 1478）仅在有序分支布置；并行路径行 1186 直接归档。
4. **`BroadcastQueueModernImpl` 不存在**：已全仓 `find` 确认只有 `BroadcastQueue.java`（`final class`）与 `BroadcastDispatcher.java`；「按进程建队列」是更高版本，别把不同版本结论混在一句话里。
5. **不是单队列而是四条**：`mBroadcastQueues = new BroadcastQueue[4]`（行 671），下标 0 前台；`offload` 队列的 `SLOW_TIME` 设为 `Integer.MAX_VALUE`（构造附近），不做慢接收者告警。
6. **有序队列已搬进 Dispatcher**：AMS 侧不再持有 `mOrderedBroadcasts`；`mParallelBroadcasts` 仍在 `BroadcastQueue.java` 行 139。
7. **后台限制不在发送端**：在 `BroadcastQueue.processNextBroadcastLocked` 行 1678-1704 逐接收者判断；发送端只有 `FLAG_EXCLUDE_STOPPED_PACKAGES`（行 13850）这种粗粒度过滤。
8. **超时非硬编码**：`HW_TIMEOUT_MULTIPLIER` + `Settings.Global` 覆盖 + 行 2090/2097 两道豁免门，照搬「10 秒必 ANR」会被追问翻车。
9. **ATMS 耦合点被误传**：本基线 `BroadcastQueue.java` 全文**不引用** `mAtmInternal`；广播与 ATMS 的真实耦合集中在 `broadcastIntentLocked` 的系统广播特判（如行 14273 `checkCanCloseSystemDialogs`）。后台启动限制由 AMS 自己的 `getAppStartModeLOSP` 完成，与 ATMS 无关。
10. **`ACTION_CLOSE_SYSTEM_DIALOGS` 被拦截后返回成功**（行 14276 附近 `BROADCAST_SUCCESS`），发送方感知不到被拦——冷门但能区分「读过源码」与「背过流程图」。

---

## 通关标准

- 能用自己的话讲出主链：**发送方 `sendBroadcast` → AMS `broadcastIntentLocked` 收集/决策 → `broadcastQueueForIntent` 选队列入队 → `BroadcastQueue.processNextBroadcastLocked` 并行直投 / 有序逐个 → `finishReceiver` 回执推进 → 超时则 `broadcastTimeoutLocked` 报 ANR**。
- 能在源码里指出关键分支：队列选择（行 681）、并行/有序拆分（行 14440 / 14555）、隐式广播判定（行 1691-1696）、进程拉起与挂起（行 1901 / 1924）、ANR 出口（行 2184）。
- 能回答本文全部自测问题，尤其能说清「最多 2 条 BroadcastRecord」「无序广播静态接收者串行」「goAsync 不免超时」。
- 能独立完成 Stage 6 的隐式/显式广播对照实验，并解释日志对应哪几行源码。

---

## 回到专题

读完之后回到 [`广播机制.md`](../04_broadcast/广播机制.md) 对应章节，把路线串成原理：

- 第 1 章「功能说明与设计理念」——核对「为什么动态/静态用两套结构」「为什么后台限制在派发端拦」。
- 第 2 章「核心代码剖析」2.1-2.9——逐段对照本文 Stage 2-5，重点看 2.5（分流入队）与 2.9（超时与 ANR）。
- 第 3 章「执行流程」——用主链路时序图与 `BroadcastRecord` 状态图复核你脑中的顺序。
- 第 4 章「大厂面试题 Top 10」——重点看 Q2/Q3/Q4/Q8/Q10，检验能否用源码行号作答。
- 第 6 章「边界说明」——确认进程启动、oom_adj、ANR 上报、Binder 单次事务的边界。
- 第 8 章「教学专家补充」——回看四个高频误解（8.1）、版本差异表（8.3）与面试陷阱（8.4），它们解释了行号为何与网文不同。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
