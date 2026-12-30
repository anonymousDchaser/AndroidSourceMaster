# ContentProvider 管理 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/05_contentprovider/ContentProvider管理.md`](../05_contentprovider/ContentProvider管理.md)（原理、面试题、模块关系看专题；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：Binder 基础（`IApplicationThread` 反向 Binder 调用）、AMS 持有 `mService` 全局锁的概念、`ProcessRecord` 大致是什么。
> **预计时长**：约 60–90 分钟（5 个 Stage，Stage 3 建议单独留出 25 分钟）。
> **源码基线**：`源码根目录`（Git Bash 前缀 `/path/to/aosp`）；本文所有行号均在该基线亲自 Grep/Read 核实。
> **一句话路线**：先认清 4 个数据结构 → 跟客户端 `query` 到 AMS → 啃 `getContentProviderImpl` 三分支 → 看两种等待与唤醒 → 看发布、计数与死亡清理。

**全景时序图**：
```mermaid
sequenceDiagram
    participant CR as ContentResolver
    participant AT as ActivityThread
    participant AMS as AMS
    participant CPH as ContentProviderHelper
    participant PM as ProviderMap
    participant CPR as ContentProviderRecord
    participant Conn as ContentProviderConnection
    participant Prov as Provider 进程
    CR->>CR: query 行1203 先 acquireUnstableProvider
    alt DeadObjectException 行1221
        CR->>CR: unstableProviderDied 后 acquireProvider 重试 行1226
    end
    CR->>AT: acquireProvider stable 标记 行3406 / 行3425
    AT->>AT: acquireExistingProvider 本地快路径 行7207
    alt 缓存命中且 isBinderAlive
        AT-->>CR: 零 Binder 直接返回
    else 缓存未命中
        AT->>AT: synchronized key 串行化 行7078
        AT->>AMS: getContentProvider 行7079
        AMS->>CPH: getContentProvider 转发 行6644
        CPH->>CPH: getContentProviderImpl 行158 / 行136
        CPH->>PM: 四张表查询 行184 / 行187
        alt 出口A 已发布
            CPH->>Conn: incProviderCountLocked 行264
            CPH->>CPH: updateOomAdjLocked 失败降级 行270 / 行305
            CPH-->>AT: 返回 holder
        else 出口B 需拉起
            CPH->>Prov: startProcessLocked 或 scheduleInstallProvider 行478 / 行492
            CPH-->>AT: 返回 provider 为 null 的 holder
            AT->>AT: key.mLock.wait READY_TIMEOUT 行7090
            Prov->>CPH: publishContentProviders 行6692
            CPH->>CPR: 写 provider 移出 mLaunchingProviders 行710
            CPH-->>AT: notifyContentProviderPublishStatus 反向通知 行217
            AT->>AT: notifyAll 唤醒调用线程 行1931
        else 出口C canRunHere
            CPH-->>AT: newHolder null true 本地实例化 行241
        end
    end
    CR->>Prov: 正常 query 走 Binder
```
**看图要点**：客户端 `query` 先拿 unstable 代理并在 `DeadObjectException` 时降级重试，`ActivityThread.acquireExistingProvider` 命中缓存则零 Binder；慢路径跨进程到 AMS 只是转发，真正分支在 `ContentProviderHelper.getContentProviderImpl` 三条出口（已发布计数、需拉起建进程、`canRunHere` 本地实例化），冷启动时普通 App 在自己的线程 `key.mLock.wait`，靠 `publishContentProviders` 的双通道唤醒，宿主死亡时 stable 客户端会被连坐杀死、unstable 只收回调。

---

## Stage 1：鸟瞰——先认清四张表与四个结构

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProviderMap.java` 行 56-63
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ContentProviderRecord.java` 行 43、51、61-63、190-225
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ContentProviderConnection.java` 行 44-55

**先看什么（带着问题）**：
1. `ProviderMap` 为什么要维护**四张**表而不是一张？名字索引与类名索引各解决什么问题？
2. `ContentProviderRecord` 里 `provider == null` 与 `launchingApp != null` 分别代表什么状态？两者同时成立意味着什么？
3. `ContentProviderConnection` 为什么有**两个**计数器？哪一个是「你死我也活不了」？

**答案要点（读完核对）**：
1. 行 56/58 是 `mSingletonByName` / `mSingletonByClass`（跨用户单例），行 61/63 是 `mProvidersByNamePerUser` / `mProvidersByClassPerUser`（按 userId 分桶）。一个 Provider 可有多个 authority → 多个名字指向同一 `ContentProviderRecord`；同一类不能实例化两次 → 类名索引去重。
2. `provider`（行 51）是发布后的 Binder 对象，null 即未发布；`launchingApp`（行 63）非空表示进程正在拉起；`mRestartCount`（行 61）上限 `MAX_RETRY_COUNT=3`（行 43）。两者同时成立时，该记录一定在 `mLaunchingProviders` 列表里。
3. `mStableCount`（行 48）/ `mUnstableCount`（行 50）；`waiting`（行 53）、`dead`（行 55）。stable 是强依赖，Provider 宿主死了客户端连坐；unstable 只收通知。
4. `onProviderPublishStatusLocked`（行 190-225）遍历 `connections`，对 `conn.waiting && conn.client != null` 的连接，通过 `thread.notifyContentProviderPublishStatus`（行 217）**反向 Binder** 通知客户端——这是「等待发生在客户端」的桥梁。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant PM as ProviderMap
    participant CPR as ContentProviderRecord
    participant CPC as ContentProviderConnection
    participant Client as 等待客户端
    PM->>PM: mSingletonByName 与 mSingletonByClass 行56 / 行58
    PM->>PM: mProvidersByNamePerUser 与 mProvidersByClassPerUser 行61 / 行63
    Note over PM: 名字索引按 authority 查 类名索引防重复实例化
    CPR->>CPR: provider 行51 为 null 未发布
    CPR->>CPR: launchingApp 行63 非空表示正在拉起
    Note over CPR: mRestartCount 行61 上限 MAX_RETRY_COUNT 3 行43
    CPC->>CPC: mStableCount 行48 与 mUnstableCount 行50
    Note over CPC: stable 强依赖 宿主死客户端连坐
    CPC->>CPC: waiting 行53 与 dead 行55
    CPR->>CPC: onProviderPublishStatusLocked 遍历 connections 行190
    CPC->>Client: thread.notifyContentProviderPublishStatus 行217 反向 Binder
```
**看图要点**：`ProviderMap` 四张表分跨用户单例与按用户分桶、名字与类名两种索引；`ContentProviderRecord.provider` 与 `launchingApp` 区分未发布与拉起中，`ContentProviderConnection` 的两个计数器区分强依赖与弱依赖。

**自测问题**：
- Q1-1：权威一点的判断——`cpr.provider == null` 是不是就等于「进程没起来」？（不是，进程可能已经起来但还没 publish。）
- Q1-2：`MAX_RETRY_COUNT` 是多少、在哪？（3，`ContentProviderRecord.java` 行 43。）

---

## Stage 2：客户端慢路径——从 query 到 Binder 调用

- **打开 1**：`源码根目录\frameworks\base\core\java\android\content\ContentResolver.java` 行 1203-1232、786-795
- **打开 2**：`源码根目录\frameworks\base\core\java\android\app\ContextImpl.java` 行 3395-3438
- **打开 3**：`源码根目录\frameworks\base\core\java\android\app\ActivityThread.java` 行 7207-7234、7062-7123

**先看什么（带着问题）**：
1. `ContentResolver.query` 为什么先拿 unstable，再在异常里换 stable？
2. `acquireProvider` 与 `acquireUnstableProvider` 是不是两条独立实现？
3. `acquireExistingProvider` 命中后为什么完全不走 Binder？谁保证同一 Provider 在客户端只有一个代理？

**答案要点（读完核对）**：
1. `query`（行 1203）先 `acquireUnstableProvider`，`DeadObjectException`（行 1221）时 `unstableProviderDied`（行 1225）+ `acquireProvider`（行 1226）重试。目的：弱依赖不把调用方进程一起拖死。
2. 走**同一个** `ActivityThread.acquireProvider`。`ContextImpl.ApplicationContentResolver` 行 3406-3409 传 `stable=true`，行 3425-3428 传 `stable=false`；`resolveUserIdFromAuthority`（行 3447）从 `userId@authority` 前缀解析 userId。
3. `acquireExistingProvider`（行 7207）在 `synchronized(mProviderMap)` 内查 `ProviderClientRecord`（行 7210-7213），`isBinderAlive()`（行 7218）本地判断对端存活，命中则 `incProviderRefLocked`（行 7231）后直接返回——**最高频快路径，零 Binder**。
4. 慢路径 `acquireProvider`（行 7062）：先查缓存（行 7064），再 `getGetProviderKey` 取唯一 key（行 7076），`synchronized(key)`（行 7078）串行化同 authority 的并发请求，然后 Binder `getContentProvider`（行 7079）。
5. 两个超时常量在 `ContentResolver.java`：PUBLISH=10s×倍率（行 786-787），READY=PUBLISH+10s×倍率（行 794-795）。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant CR as ContentResolver
    participant Impl as ContextImpl
    participant AT as ActivityThread
    participant AMS as AMS
    CR->>CR: query 行1203 先 acquireUnstableProvider
    CR->>Impl: acquireUnstableProvider 传 stable 为 false 行3425
    alt DeadObjectException 行1221
        CR->>CR: unstableProviderDied 行1225
        CR->>Impl: acquireProvider 传 stable 为 true 行3406
    end
    Impl->>Impl: resolveUserIdFromAuthority 解析 userId 前缀 行3447
    Impl->>AT: 同一 ActivityThread.acquireProvider 入口
    AT->>AT: acquireExistingProvider 行7207
    alt 命中且 isBinderAlive 行7218
        AT->>AT: incProviderRefLocked 行7231
        AT-->>Impl: 直接返回零 Binder
    else 未命中
        AT->>AT: getGetProviderKey 行7076 / synchronized key 行7078
        AT->>AMS: Binder getContentProvider 行7079
        AMS-->>AT: 返回 holder
        AT-->>Impl: 返回 provider 代理
    end
    Note over CR: PUBLISH 10s 行786 READY 20s 行794
```
**看图要点**：stable 与 unstable 共用同一个 `ActivityThread.acquireProvider` 入口，仅靠参数区分（行 3409 与行 3428）；`acquireExistingProvider` 命中存活代理时零 Binder 返回，慢路径才按 authority key 串行化后跨进程请求 AMS。

**自测问题**：
- Q2-1：客户端命中缓存时，还会调用 AMS 吗？为什么？（不会，`acquireExistingProvider` 直接返回。）
- Q2-2：stable 与 unstable 的分歧点在哪一行、哪个参数？（`ContextImpl.java` 行 3409 的 `true` 与行 3428 的 `false`。）

---

## Stage 3：心脏——`getContentProviderImpl` 的三条出口

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 6639-6644、6692-6720
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ContentProviderHelper.java` 行 113-138、158-314、316-529

**先看什么（带着问题）**：
1. AMS 里还找得到 `getContentProviderImpl` 吗？找不到的话它去哪了？
2. 方法开头查了两张表、判了 `providerRunning`，为什么还要判 `isKilled()` 而不是只看 `proc == null`？
3. 三条出口分别在哪几行？「已运行」分支里 `updateOomAdjLocked` 失败后做了什么？
4. 分支 B 里「进程已存在但没装 Provider」和「进程不存在」分别走哪条路？MTK 定制在哪？

**答案要点（读完核对）**：
1. 本基线 AMS 的 `getContentProvider`（行 6639-6644）只做 trace/权限壳，转发 `mCpHelper.getContentProvider`（行 6644）；`publishContentProviders`（行 6692）同理转发（行 6720）。**实现在 `ContentProviderHelper.java`**，老网文说在 AMS 里找，本基线找不到。
2. CPH 的 `getContentProvider`（行 113）做 sdk sandbox 警告（行 116-122）后转 `getContentProviderImpl`（行 136）。整个分支判定在 `synchronized(mService)`（行 166）内。
3. 跨用户查找：行 184 先按 userId 查，行 187-188 退到 USER_SYSTEM，只有 `isSingleton && isValidSingletonCall`（行 192-195）才复用，否则行 208 置 null；Clone Profile 重定向在行 198-206。
4. 出口 A（已发布，行 230-314）：`providerRunning = !cpr.proc.isKilled()`（行 216）；行 218-227 处理「AM 已 kill、`appDiedLocked` 未跑」的 `dyingProc` 空窗期；行 233 `canRunHere` 命中时返回 `provider=null` 的 holder 让客户端自己 new（行 241-244）；行 264 `incProviderCountLocked`、行 270 `updateOomAdjLocked` 顺带二次确认存活，失败则行 297 回滚计数、行 305 降级到分支 B。
5. 出口 B（需拉起，行 316-529）：行 319 PMS `resolveContentProvider` → 行 374 类名索引查重 → 行 405 建记录 → 行 415 二次 `canRunHere` → 行 431-437 线性查 `mLaunchingProviders` 去重 → 行 440-513 才真正启动：进程已存在走 `scheduleInstallProvider`（行 478），否则 `startProcessLocked + HOSTING_TYPE_CONTENT_PROVIDER`（行 492-497）；行 454 `setPackageStoppedState(false)` 解除强停；行 485-491 是 **MTK DuraSpeed 拦截**（`mAmsExt.onReadyToStartComponent` 返回 `"skipped"` 则置 `proc=null`）；行 508-509 登记 `launchingApp` 并入队。
6. 出口 C（`canRunHere` 本地实例化）：行 233-245 与行 415-421 两处，返回 `newHolder(null, true)`，不建连接。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AT as 客户端
    participant AMS as AMS
    participant CPH as ContentProviderHelper
    participant PMS as PMS
    participant CPR as ContentProviderRecord
    participant Proc as Provider 进程
    AT->>AMS: getContentProvider 行6639
    AMS->>CPH: mCpHelper.getContentProvider 转发 行6644
    CPH->>CPH: getContentProviderImpl 行136 / synchronized mService 行166
    CPH->>CPH: 跨用户查找与 Clone Profile 重定向 行184 / 行198
    CPH->>CPH: providerRunning 判 cpr.proc.isKilled 行216
    alt 出口A 已发布 行230
        CPH->>CPH: canRunHere 命中返回 provider 为 null 行233 / 行241
        CPH->>CPH: incProviderCountLocked 行264
        CPH->>CPH: updateOomAdjLocked 失败回滚并降级 行270 / 行290 / 行305
    else 出口B 需拉起 行316
        CPH->>PMS: resolveContentProvider 行319
        CPH->>CPR: 类名索引查重 行374 / 建记录 行405
        CPH->>CPH: mLaunchingProviders 线性去重 行431 / 行434
        CPH->>CPH: setPackageStoppedState false 行454
        alt 进程已存在
            CPH->>Proc: scheduleInstallProvider 行478
        else 进程不存在
            CPH->>Proc: startProcessLocked HOSTING_TYPE_CONTENT_PROVIDER 行492
        end
        Note over CPH: MTK DuraSpeed 返回 skipped 则置 proc 为 null 行485
        CPH->>CPR: 登记 launchingApp 入队 行508
    else 出口C canRunHere 本地实例化
        CPH->>AT: newHolder null true 不建连接 行241 / 行415
    end
```
**看图要点**：AMS 只是转发壳，三出口判定全在 `ContentProviderHelper.getContentProviderImpl`：已发布分支靠 `updateOomAdjLocked` 二次确认存活、失败会回滚计数并降级重走分支 B；需拉起分支用 `mLaunchingProviders` 身份比较去重，进程存在走 `scheduleInstallProvider`、不存在才 `startProcessLocked`。

**自测问题**：
- Q3-1：`updateOomAdjLocked` 返回 false 后，代码为什么把 `providerRunning` 置 false？（行 290-307，进程可能刚死，降级去重拉。）
- Q3-2：多个调用方同时首次访问同一 Provider，靠哪行防止重复拉进程？（行 434 的 `mLaunchingProviders.get(i) == cpr` 身份比较。）

---

## Stage 4：两种等待、两条唤醒通道

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ContentProviderHelper.java` 行 535-605
- **打开 2**：`源码根目录\frameworks\base\services\core\java\android\app\ActivityThread.java` 行 7083-7098、1924-1934
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 1867-1871

**先看什么（带着问题）**：
1. `caller != null`（普通 App）时，AMS 的 Binder 线程会挂住 20 秒吗？
2. 客户端在哪里 `wait`？谁 `notifyAll`？
3. `caller == null`（外部调用者，如 adb `content`）为什么必须先退出 `synchronized(mService)` 才能等？

**答案要点（读完核对）**：
1. 普通 App（行 535-564）：`synchronized(cpr)` 内只检查 `cpr.provider == null` / `launchingApp == null`，然后埋 `WAIT_FOR_CONTENT_PROVIDER_TIMEOUT_MSG`（行 554-558，延时 READY 超时），**行 564 立刻 `return cpr.newHolder(conn, false)`**——holder.provider 可能为 null，AMS 不阻塞。
2. 客户端（行 7083-7098）识别 `holder.provider == null && !holder.mLocal` 后，`key.mLock.wait(READY_TIMEOUT)`（行 7090）阻塞**调用方自己的线程**；超时后行 7094-7097 把 holder 置 null。
3. 唤醒链：`publishContentProviders` → `onProviderPublishStatusLocked`（`ContentProviderRecord.java` 行 217）→ `ActivityThread.notifyContentProviderPublishStatus` 行 1924-1934 → `key.mHolder = holder`（行 1930）+ `key.mLock.notifyAll()`（行 1931）。
4. 定时器到点：`ActivityManagerService.java` 行 1867-1871 取 `msg.obj` 调 `onProviderPublishStatusLocked(false)`，同样走反向通知，客户端拿到失败 holder 后返回 null。
5. 外部调用者（行 568-605）：**已退出 `synchronized(mService)`（行 566 闭合）** 才在 `cpr.wait(wait)`（行 593）；否则 20 秒占死 AMS 全局锁，watchdog 必报。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AT as ActivityThread
    participant AMS as AMS
    participant CPH as ContentProviderHelper
    participant CPR as ContentProviderRecord
    participant Timer as AMS 延时消息
    AT->>AT: acquireProvider wait key.mLock.wait READY_TIMEOUT 行7090
    Note over AT: 阻塞调用方自己的线程 不是 AMS Binder 线程
    AMS->>CPH: 普通 App 分支 行535 / 行564
    CPH->>CPR: synchronized cpr 检查 provider 与 launchingApp
    CPH->>Timer: 埋 WAIT_FOR_CONTENT_PROVIDER_TIMEOUT_MSG 行554
    CPH-->>AT: 立刻 return newHolder conn false 行564
    alt 外部调用者 caller 为 null 行568
        CPH->>CPH: 退出 synchronized mService 行566
        CPH->>CPR: cpr.wait 行593
    end
    alt 正常发布唤醒
        CPH->>CPR: onProviderPublishStatusLocked 行689 / 行713
        CPR->>AT: notifyContentProviderPublishStatus 行217
        AT->>AT: key.mHolder = holder 行1930 / notifyAll 行1931
    else 超时唤醒
        Timer->>AMS: 行1867 取 msg.obj
        AMS->>CPR: onProviderPublishStatusLocked false
        CPR-->>AT: 反向通知失败 holder
    end
    AT->>AT: 超时把 holder 置 null 行7094
```
**看图要点**：普通 App 的 AMS Binder 线程不阻塞，立刻返回可能为 null 的 holder，由客户端自己 `key.mLock.wait`；外部调用者先退出 `synchronized(mService)`（行 566）才 `cpr.wait`，否则会占死 AMS 全局锁触发 watchdog。

**自测问题**：
- Q4-1：普通 App 等 Provider 时，被占住的是谁的线程？（调用方 App 自己的线程，不是 AMS Binder 线程。）
- Q4-2：外部调用者同步等待的循环出口有哪两个？（`launchingApp == null` 返回 null；`provider != null` 正常跳出；超时 `timedOut=true`。）

---

## Stage 5：发布、计数与死亡清理

- **打开 1**：`源码根目录\frameworks\base\core\java\android\app\ActivityThread.java` 行 7032-7055、7470-7534、7596、288、7315
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ContentProviderHelper.java` 行 645-734、1368-1437、1706-1787、1159-1165
- **打开 3**：`源码根目录\frameworks\base\core\java\android\content\ContentProvider.java` 行 2420-2453

**先看什么（带着问题）**：
1. Provider 的 `onCreate` 与 `Application.onCreate` 谁先？夹在中间的是哪个方法？
2. `publishContentProviders` 为什么要 `split(";")`？行 712/713 两条唤醒分别给谁？
3. stable / unstable 在死亡时分别发生什么？谁被杀、谁只收回调？
4. `releaseProvider` 后进程会立刻回收吗？两层延迟各是多久？

**答案要点（读完核对）**：
1. 实例化：`installContentProviders` 行 7032-7055 → `installProvider` 行 7470 → 行 7522 `instantiateProvider` → 行 7534 `attachInfo` → `ContentProvider.attachInfo`（行 2420-2453）中行 2451 同步调 `onCreate`。`handleBindApplication` 的固定顺序是行 6792 `makeApplicationInner` → 行 6816 `installContentProviders` → 行 6831 `callApplicationOnCreate`，故 **Provider onCreate 早于 Application.onCreate、晚于 attachBaseContext**。
2. 发布：CPH 行 682-685 按 `;` 拆 authority 逐个 `putProviderByName`，全部指向同一 dst；行 689-690 移出 `mLaunchingProviders`，行 697-700 撤销两个超时消息；行 710-713 写 `provider`、设进程、`notifyAll()`（外部等待者）与 `onProviderPublishStatusLocked(true)`（App 客户端）——**两条并列唤醒通道**。
3. 计数：AMS 侧 `incProviderCountLocked`（行 1368）在行 1379-1383 复用已有 conn，行 1388 新建；`decProviderCountLocked`（行 1415）行 1423 判 `totalRefCount() > 1`，行 1427-1432 `postDelayed(..., 5*1000)` 延 5 秒。客户端侧 `ProviderRefCount`（`ActivityThread.java` 行 5151），`CONTENT_PROVIDER_RETAIN_TIME = 1000`（行 288），延迟在行 7315；自发布 Provider 用 `new ProviderRefCount(holder, client, 1000, 1000)`（行 7596）永不释放。
4. 死亡清理：`removeDyingProviderLocked`（行 1706）四段：① 行 1708-1712 重试超限强制 always；② 行 1714-1735 `launchingApp=null` + `notifyAll` + 摘索引（带 `==cpr` 身份校验）；③ 行 1738-1779 遍历连接：行 1751 `stableCount()>0` → 行 1755 `killLocked(REASON_DEPENDENCY_DIED)`（排除 persistent 与 MY_PID），否则行 1765 `unstableProviderDied`；④ 行 1781-1785 出队并清 `mRestartCount`。
5. 发布超时：`processContentProviderPublishTimedOutLocked`（行 1159-1165）直接 `removeProcessLocked(..., "timeout publishing content providers")`——**杀进程**，与 READY 超时（只返回 null）不同。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AMS as AMS
    participant CPH as ContentProviderHelper
    participant Proc as Provider 进程
    participant AT as ActivityThread
    participant CP as ContentProvider
    participant Client as 客户端
    Proc->>AT: handleBindApplication 行6792 / 行6816 / 行6831
    AT->>AT: installContentProviders 行7032 / installProvider 行7470
    AT->>CP: instantiateProvider 行7522 / attachInfo 行7534
    CP->>CP: ContentProvider.attachInfo 同步调 onCreate 行2451
    Note over CP: Provider onCreate 早于 Application.onCreate
    AT->>AMS: publishContentProviders 行6692
    AMS->>CPH: 转发 行6720
    CPH->>CPH: 按分号拆 authority 逐个 putProviderByName 行682
    CPH->>CPH: 移出 mLaunchingProviders 撤销超时 行689 / 行697
    CPH->>CPH: notifyAll 与 onProviderPublishStatusLocked true 行710 / 行713
    CPH->>CPH: incProviderCountLocked 行1368 / decProviderCountLocked 行1415
    CPH->>CPH: totalRefCount 大于 1 时 postDelayed 5 秒 行1427
    alt 宿主死亡清理
        CPH->>CPH: removeDyingProviderLocked 行1706
        alt stableCount 大于 0 行1751
            CPH->>Proc: killLocked REASON_DEPENDENCY_DIED 行1755
        else 只有 unstable
            CPH->>Client: unstableProviderDied 行1765
        end
    else 发布超时
        CPH->>Proc: removeProcessLocked timeout publishing 行1159
    end
```
**看图要点**：`Provider.onCreate` 在 `attachInfo`（行 2451）中同步执行，早于 `Application.onCreate`；发布时按分号拆 authority 并同时走 `notifyAll` 与反向 Binder 两条并列唤醒通道；死亡清理时 stable 客户端被 `killLocked` 连坐、unstable 只收 `unstableProviderDied`，而发布超时直接杀进程，与 READY 超时只返回 null 后果不同。

**自测问题**：
- Q5-1：为什么系统 Provider（如 Settings）从不释放？（行 7596 初值 1000/1000；AMS 侧 `noReleaseNeeded`。）
- Q5-2：Provider 宿主进程死了，持 unstable 的客户端会被杀吗？（不会，只收 `unstableProviderDied`，行 1765。）

---

## 卡点清单（最容易看漏 / 看错）

1. **找错文件**：`getContentProviderImpl` 不在 `ActivityManagerService.java`，在 `ContentProviderHelper.java` 行 158；AMS 行 6639-6644 只是转发壳。
2. **网文误导**：「调用方 Binder 线程在 AMS 里 `cpr.wait()`」只对 `caller == null` 的外部调用者成立（行 573-605）。普通 App 是客户端 `key.mLock.wait`（`ActivityThread.java` 行 7090）。
3. **658/718/719 行的 MTK 定制**：`publishContentProviders` 行 653-657 的 `/// M: Fix NullPointerException @{` 注释块、`getContentProviderImpl` 行 484-491 的 DuraSpeed `onReadyToStartComponent`——AOSP 原版没有，跨基线对照行号会偏移。
4. **`isKilled()` 而非 `proc == null``（行 216）**： kill 已发出但 `appDiedLocked` 未跑的空窗期，靠 `dyingProc`（行 223-227）强制重建记录（行 382）。
5. **`updateOomAdjLocked` 失败会降级**（行 290-307）：不是简单返回 null，而是回滚计数后当场重走分支 B，容易漏读。
6. **两条超时后果不同**：PUBLISH 10s（行 786-787）→ 杀进程（CPH 行 1159）；READY 默认 20s（行 794-795）→ 客户端 `acquireProvider` 返回 null。别混为一谈。
7. **两套计数独立**：客户端 `ProviderRefCount` 只在 0→1 / 1→0 边沿跨进程上报；AMS `ContentProviderConnection` 才是 stable/unstable 真账本。
8. **边界说明**：Zygote fork 细节属 `ams/06_process`；oom_adj 计算属 `ams/07_memory_oom`；Provider ANR 上报（`appNotRespondingViaProvider` 行 908-929）属 `ams/08_error_anr`，本文只认调用点不展开。

---

## 通关标准

- [ ] 能不看稿讲出主链：`ContentResolver.query` → `ActivityThread.acquireProvider` → AMS 转发 → CPH `getContentProviderImpl` 三分支 → 拉进程 → `publishContentProviders` → 双向唤醒 → 计数持有。
- [ ] 能在源码里**指出**三处关键分支：行 230（已运行）、行 316（需拉起）、行 233/415（`canRunHere`）。
- [ ] 能回答全部 8 个自测问题，尤其是「等待发生在谁身上」与「两种超时的后果差异」。
- [ ] 能说清 `dumpsys activity providers` 里 `mLaunchingProviders` 那一栏为什么是判断「卡在冷启动」的关键。

---

## 回到专题

按下列章节锚点回看专题正文（原理与面试答案以专题为准）：

| 回看内容 | 专题章节锚点 |
| --- | --- |
| 为什么这样设计 / 两级索引 / 三出口 | `../05_contentprovider/ContentProvider管理.md#1-功能说明与设计理念` |
| 代码逐段讲解（本文各 Stage 的原理版） | `../05_contentprovider/ContentProvider管理.md#2-核心代码剖析` |
| 主链路时序图 / 状态流转图 | `../05_contentprovider/ContentProvider管理.md#3-执行流程mermaid` |
| Q1 onCreate 顺序、Q2 三分支、Q6 等待点、Q7 超时、Q10 死亡清理 | `../05_contentprovider/ContentProvider管理.md#4-大厂面试题-top-10-与源码级答案` |
| 验证命令 `dumpsys activity providers` 等 | `../05_contentprovider/ContentProvider管理.md#5-新手阅读指引` |
| 跨模块边界 / 版本差异 | `../05_contentprovider/ContentProvider管理.md#6-边界说明`、`#8-教学专家补充核心要点` |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
