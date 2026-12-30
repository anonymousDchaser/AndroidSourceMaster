# 进程管理 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/06_process/进程管理.md`](../06_process/进程管理.md)（设计动机、Top10 面试题、模块关系看专题；本文只负责读码路线与提问脚本）
> **前置知识**：`ProcessRecord` 是 AMS 侧的进程记账对象；Binder `linkToDeath` 的基本概念；AMS 持有 `mService` 全局锁与 `mProcLock`。
> **预计时长**：约 70–90 分钟（6 个 Stage，Stage 4 与 Stage 5 建议连读）。
> **源码基线**：`源码根目录`（Git Bash 前缀 `/path/to/aosp`）；所有行号均在该基线亲自 Grep/Read 核实。
> **一句话路线**：认清入口与记录对象 → 读 `startProcessLocked` 的同步/异步分支 → 到 Zygote 的边界 → pid 回填与超时兜底 → attach 收口 → Binder 死亡回调清理。

**全景时序图**：
```mermaid
sequenceDiagram
    participant Comp as ActiveServices 与 BroadcastQueue
    participant AMS as AMS
    participant PL as ProcessList
    participant Zyg as ZygoteProcess
    participant H as mProcStartHandler
    participant AT as ActivityThread
    participant ADR as AppDeathRecipient
    Comp->>AMS: startProcessLocked 调用点 行4290 / 行1901
    AMS->>PL: mProcessList.startProcessLocked 委托 行801 / 行2895
    PL->>PL: setPendingStart true 行1921
    PL->>PL: startSeq 自增并入 mPendingStarts 行1939 / 行1944
    alt FLAG_PROCESS_START_ASYNC 为真 行1946
        PL->>H: post 投递 handleProcessStart 行1949
        H->>PL: 异步执行 startProcess 行1977
    else 同步路径
        PL->>PL: startProcess 行1955
    end
    PL->>Zyg: startProcess 行2201 zygoteSendArgsAndGetResult 行454
    Zyg-->>PL: 返回 pid 整数
    PL->>PL: handleProcessStartedLocked 行2568 setPid 行2631
    PL->>AMS: addPidLocked 登记 mPidsSelfLocked 行944 / 行2651
    PL->>AMS: 埋 PROC_START_TIMEOUT_MSG 行2654
    AT->>AMS: attachApplication mAppThread startSeq 行7632
    AMS->>AMS: attachApplicationLocked 行4766 校验 startUid 与 startSeq
    AMS->>AT: thread.bindApplication 行4992 / 行5008
    AMS->>AMS: 补投 Activity 与 Service 行5061 / 行5071
    AMS->>AMS: removeMessages PROC_START_TIMEOUT_MSG 行4879
    AMS->>ADR: linkToDeath 注册死亡监听 行4847
    ADR->>AMS: binderDied 行1495 appDiedLocked 行1500
    AMS->>AMS: appDiedLocked 行3368 转 handleAppDiedLocked 行3305
    AMS->>AMS: cleanUpApplicationRecordLocked 并 ProcessList.remove
```
**看图要点**：四大组件启动最终都收敛到 `AMS.startProcessLocked` 委托 `ProcessList`，靠 `startSeq` 做对账凭据并分同步/异步两条 fork 路径；pid 回填在 `handleProcessStartedLocked` 写入 `mPidsSelfLocked` 并埋启动超时，`attachApplicationLocked` 用 `startUid` + `startSeq` 认领并注册 `AppDeathRecipient`，进程死亡零轮询由 `binderDied` 回调驱动清理与崩溃限频判定。

---

## Stage 1：鸟瞰——入口收敛与记账对象

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 801、2890-2901
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessRecord.java` 行 328-376
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\HostingRecord.java` 行 59-72
- **打开 4**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActiveServices.java` 行 4290；`源码根目录\frameworks\base\services\core\java\com\android\server\am\BroadcastQueue.java` 行 1901

**先看什么（带着问题）**：
1. AMS 自己 fork 进程吗？`mProcessList` 字段在哪一行？
2. 四大组件的启动请求是不是最终汇到同一个方法？
3. `HostingRecord` 的 `HOSTING_TYPE_*` 字符串值，和网文写的完全一样吗？
4. `ProcessRecord` 里的 `mState` / `mServices` / `mProviders` 各管什么？

**答案要点（读完核对）**：
1. AMS 不 fork。字段 `public final ProcessList mProcessList` 在行 **801**（专题里写的 800 是近似值，以本行为准）。`AMS.startProcessLocked` 行 2891-2901 无任何业务逻辑，直接转 `mProcessList.startProcessLocked`（行 2895）。
2. 组件侧调用证据：Service 在 `ActiveServices.java` 行 4290、广播在 `BroadcastQueue.java` 行 1901、Provider 在 `ContentProviderHelper.java` 行 492；Activity 经 ATMS 异步投递后同样落到 `ProcessList`。
3. `HostingRecord` 行 59-72 列出类型常量。**注意本基线真实值**：`HOSTING_TYPE_CONTENT_PROVIDER = "content provider"`（行 63，中间是空格、不是点）、`HOSTING_TYPE_ACTIVITY = "activity"`（行 59）、`HOSTING_TYPE_SERVICE = "service"`（行 69）、`HOSTING_TYPE_TOP_ACTIVITY = "top-activity"`（行 71）。
4. `ProcessRecord` 已组合化：行 328 `mWindowProcessController`、行 333 `mProfile`、行 338 `mServices`、行 343 `mProviders`、行 348 `mReceivers`、行 353 `mErrorState`、行 358 `mState`、行 363 `mOptRecord`；行 370/376 `mPredecessor` / `mSuccessor` 表示进程依赖链。老文里 `app.curAdj` 的写法在本基线不存在，应为 `app.mState.getCurAdj()`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AS as ActiveServices 行4290
    participant BQ as BroadcastQueue 行1901
    participant CPH as ContentProviderHelper 行492
    participant AMS as AMS
    participant PL as ProcessList
    participant PR as ProcessRecord
    participant HR as HostingRecord
    AS->>AMS: startProcessLocked 服务触发
    BQ->>AMS: startProcessLocked 广播触发
    CPH->>AMS: startProcessLocked Provider 触发
    AMS->>PL: mProcessList.startProcessLocked 行2895
    Note over AMS: 字段 mProcessList 行801 不做业务逻辑
    PL->>HR: 记录启动原因
    Note over HR: HOSTING_TYPE_CONTENT_PROVIDER 为 content provider 行63
    Note over HR: HOSTING_TYPE_ACTIVITY 行59 HOSTING_TYPE_SERVICE 行69
    PL->>PR: 创建或复用 ProcessRecord
    PR->>PR: mWindowProcessController 行328 / mProfile 行333
    PR->>PR: mServices 行338 / mProviders 行343
    PR->>PR: mState 行358 / mOptRecord 行363
    PR->>PR: mPredecessor 与 mSuccessor 行370 / 行376
```
**看图要点**：Service、广播、Provider 三处启动请求都汇到 `AMS.startProcessLocked` 再委托 `ProcessList`；`HostingRecord` 的 Provider 类型真实值是带空格的 `content provider`（行 63）。

**自测问题**：
- Q1-1：AMS 的 `startProcessLocked` 里有没有真正 fork？（没有，只是委托。）
- Q1-2：`HOSTING_TYPE_CONTENT_PROVIDER` 的字符串字面量是什么？（`"content provider"`，`HostingRecord.java` 行 63。）

---

## Stage 2：统一入口——同步 / 异步 fork 的分岔

- **打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java` 行 1917-1970，接着行 1977-1985

**先看什么（带着问题）**：
1. `startSeq` 在哪里自增、挂进哪张表？为什么需要它？
2. `FLAG_PROCESS_START_ASYNC` 为真时投给谁？为假时在哪一行同步 fork？
3. 注释里为什么说 `handleProcessStart` **故意不持有 AMS 全局锁**？

**答案要点（读完核对）**：
1. 行 1921 `setPendingStart(true)`；行 1939 `final long startSeq = ++mProcStartSeqCounter`；行 1944 `mPendingStarts.put(startSeq, app)`。`startSeq` 是「对账凭据」：fork 异步、pid 可复用，靠它区分同 pid 是否为同一次启动。
2. 行 1946 判 `mService.mConstants.FLAG_PROCESS_START_ASYNC`（开关定义在 `ActivityManagerConstants.java` 行 471）；为真时行 1949 `mService.mProcStartHandler.post(() -> handleProcessStart(...))`；为假时行 1955 同步 `startProcess(...)`，紧接着行 1959 `handleProcessStartedLocked(...)` 回填。
3. `handleProcessStart` 定义在行 1977，注释行 1972-1976 明确写「doesn't hold the global AM lock intentionally」——避免大量进程并发启动时阻塞 system_server。
4. 异常分支行 1961-1967：捕获 `RuntimeException` 后 `forceStopPackageLocked(..., "start failure")`。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AMS as AMS
    participant PL as ProcessList
    participant H as mProcStartHandler
    participant Map as mPendingStarts
    participant Const as ActivityManagerConstants
    AMS->>PL: startProcessLocked
    PL->>PL: setPendingStart true 行1921
    PL->>PL: startSeq = ++mProcStartSeqCounter 行1939
    PL->>Map: put startSeq app 行1944
    PL->>Const: 读 FLAG_PROCESS_START_ASYNC 行1946 / 行471
    alt FLAG_PROCESS_START_ASYNC 为真
        PL->>H: post handleProcessStart 行1949
        H->>H: 不持 AMS 全局锁 注释行1972
        H->>PL: handleProcessStart 行1977
        PL->>PL: handleProcessStartedLocked 回填 pid
    else 同步路径
        PL->>PL: startProcess 行1955
        PL->>PL: handleProcessStartedLocked 行1959
    end
    alt 捕获 RuntimeException
        PL->>AMS: forceStopPackageLocked start failure 行1961
    end
    Note over Map: fork 异步 pid 可复用 靠 startSeq 对账
```
**看图要点**：`startSeq` 自增后挂入 `mPendingStarts` 作为对账凭据；异步开关为真时 fork 投给不持 AMS 全局锁的 `mProcStartHandler`，pid 回填发生在该线程而非 AMS 主线程。

**自测问题**：
- Q2-1：异步路径下，pid 回填发生在哪个线程？（`mProcStartHandler` 线程，经 `handleProcessStart` → `handleProcessStartedLocked`，不是 AMS 主线程。）
- Q2-2：如果异步 fork 还没回填 pid，应用就 attach 了怎么办？（见 Stage 5，AMS 会从 `mPendingStarts` 取出当场补做回填。）

---

## Stage 3：边界——进程参数如何交给 Zygote

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java` 行 2201-2215、2307
- **打开 2**：`源码根目录\frameworks\base\core\java\android\os\Process.java` 行 662、719
- **打开 3**：`源码根目录\frameworks\base\core\java\android\os\ZygoteProcess.java` 行 377、454、497-510

**先看什么（带着问题）**：
1. `startProcess` 组装了哪些参数？哪一行切换 app zygote？
2. Java 侧到底有没有 `fork()` 调用？socket 写完之后拿回来的是什么？
3. 这一段的 Native 细节应该读到什么程度？

**答案要点（读完核对）**：
1. `ProcessList.startProcess` 在行 2201，组装 uid / gids / `runtimeFlags` / `mountExternal` / `seInfo` / `requiredAbi` / `instructionSet` / `invokeWith` 等；行 2307 `createAppZygoteForProcessIfNeeded(app)`（定义在行 2117）为 isolated / webview 场景换专属 zygote。
2. `Process.java` 行 662 是单例 `public static final ZygoteProcess ZYGOTE_PROCESS`，行 719 的 `Process.start` 转发给它；`ZygoteProcess.start` 在行 377，内部 `zygoteSendArgsAndGetResult`（行 454）把参数写成「argc + 换行分隔字符串」，再由 `attemptZygoteSendArgsAndGetResult`（行 497）从输入流读回 **pid 这个整数**。
3. **边界说明**：system_server 全程没有 `fork()` 调用；specialize（换 uid/gid、seinfo、nice name）发生在 Zygote 子进程。按规范，本文只描述接口作用与调用点，不猜测 `Zygote.forkAndSpecialize` / `nativeForkAndSpecialize` 内部实现。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant PL as ProcessList
    participant Proc as Process
    participant ZP as ZygoteProcess
    participant Zyg as Zygote 子进程
    PL->>PL: startProcess 组装 uid gids runtimeFlags 行2201
    PL->>PL: createAppZygoteForProcessIfNeeded 行2307
    PL->>Proc: Process.start 转发 行719
    Note over Proc: ZYGOTE_PROCESS 单例 行662
    Proc->>ZP: ZygoteProcess.start 行377
    ZP->>ZP: zygoteSendArgsAndGetResult 行454
    ZP->>Zyg: 通过 socket 写参数
    Zyg-->>ZP: 返回 pid 整数
    ZP->>ZP: attemptZygoteSendArgsAndGetResult 行497
    ZP-->>PL: 从输入流读回 pid 整数
    Note over PL,Zyg: system_server 全程没有 fork 调用
```
**看图要点**：Java 侧只负责组装参数、通过 Zygote socket 写「argc + 换行分隔字符串」并读回 pid 这个整数，specialize 与 `fork()` 都发生在 Zygote 子进程内，`HostingRecord` 只做 AMS 侧记账不会传给 Zygote。

**自测问题**：
- Q3-1：「AMS fork 出应用进程」这句话错在哪？（Java 侧只写 socket、读 pid，`fork()` 在 Zygote 进程内。）
- Q3-2：进程启动的「原因」信息会传给 Zygote 吗？（不会；`HostingRecord` 是 AMS 侧记账，Zygote 只认参数。）

---

## Stage 4：pid 回填、mPidsSelfLocked 与超时兜底

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java` 行 2568-2662
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 944、965、517、526、1762、4677
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\UidRecord.java` 行 39、45、75、81

**先看什么（带着问题）**：
1. pid 在哪一行写回 `ProcessRecord`？写回前有哪些合法性校验？
2. `mPidsSelfLocked` 是什么结构？谁写入、谁删除？
3. 超时消息什么时候埋、埋多久？到点后调谁？

**答案要点（读完核对）**：
1. `handleProcessStartedLocked`（行 2568）先 `mPendingStarts.remove(expectedStartSeq)`（行 2570），再 `isProcStartValidLocked`（行 2571）；失败则 `killProcessQuiet` + `killProcessGroup`（行 2577-2578）并记 `SUBREASON_INVALID_START`（行 2580）。
2. 成功路径：行 2630-2634 在 `synchronized(mProcLock)` 内 `app.setPid(pid)`（**行 2631**）、`setUsingWrapper`、`setPendingStart(false)`；行 2641 检查 pid 是否被旧进程占用（`oldApp != null && !app.isolated` 才清理）；行 2651 `mService.addPidLocked(app)`；行 2654-2657 发 `PROC_START_TIMEOUT_MSG`。
3. `addPidLocked` 在 `ActivityManagerService.java` 行 **944**、`removePidLocked` 在行 **965**（专题写的 943/964 有 1 行偏移，以本行为准）。`mPidsSelfLocked` 是 `SparseArray<ProcessRecord>`，attach 时用 `mPidsSelfLocked.get(pid)` 反查（行 4777）。
4. 超时常量：`PROC_START_TIMEOUT = 10 * 1000 * HW_TIMEOUT_MULTIPLIER`（行 517），带 wrapper `PROC_START_TIMEOUT_WITH_WRAPPER = 1200*1000`（行 526）。消息处理在行 1762 `case PROC_START_TIMEOUT_MSG`，调用 `handleProcessStartOrKillTimeoutLocked`（定义在行 4677）。
5. 行 2598-2605 的 `/// M: Boot time profiling @{}` 是 **MTK 定制**（`sMtkSystemServerIns.addBootEvent`），AOSP 无。
6. 同一 UID 多进程由 `UidRecord`（行 39）聚合，字段 `mCurProcState`（行 45）、`mIdle`（行 75）、`mNumProcs`（行 81）。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant PL as ProcessList
    participant AMS as AMS
    participant PR as ProcessRecord
    participant Map as mPendingStarts
    participant H as AMS Handler
    participant UR as UidRecord
    PL->>Map: handleProcessStartedLocked remove 行2570
    PL->>PL: isProcStartValidLocked 校验 行2571
    alt 校验失败
        PL->>PL: killProcessQuiet 与 killProcessGroup 行2577
        Note over PL: 记 SUBREASON_INVALID_START 行2580
    else 校验通过
        PL->>PR: synchronized mProcLock setPid pid 行2630 / 行2631
        PL->>PR: setPendingStart false 行2634
        PL->>PR: 清理 pid 被旧进程占用 行2641
        PL->>AMS: addPidLocked 写入 mPidsSelfLocked 行2651 / 行944
        PL->>H: 发 PROC_START_TIMEOUT_MSG 行2654
        Note over H: 超时 10s 行517 带 wrapper 1200s 行526
    end
    alt 到点未 attach
        H->>AMS: PROC_START_TIMEOUT_MSG 行1762
        AMS->>AMS: handleProcessStartOrKillTimeoutLocked 行4677
    end
    UR->>UR: mCurProcState 行45 / mIdle 行75 / mNumProcs 行81
```
**看图要点**：`handleProcessStartedLocked` 先移除 pending 再做合法性校验，失败直接 kill 并记 `SUBREASON_INVALID_START`，成功才在 `mProcLock` 内 `setPid`（行 2631）、登记 `mPidsSelfLocked` 并埋启动超时消息。

**自测问题**：
- Q4-1：pid 在哪一行写回 ProcessRecord？（`ProcessList.java` 行 2631。）
- Q4-2：普通启动和带 wrapper 启动的超时分别是多少？（10s×倍率 与 1200s，行 517/526。）

---

## Stage 5：attach 收口——认领、绑定、补投组件

- **打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 4766-4879、4992、5008、5061、5071、5119

**先看什么（带着问题）**：
1. `attachApplicationLocked` 凭什么认领这个 pid？发现 pid 被别人占用时怎么处理？
2. 「应用 attach 比 pid 回填还快」这条竞态在哪几行兜底？
3. attach 成功后依次做了哪些事？启动超时什么时候撤销？

**答案要点（读完核对）**：
1. 行 4777 `app = mPidsSelfLocked.get(pid)`；行 4779 校验 `getStartUid()` 与 `getStartSeq()`，不匹配则走行 4794-4797 `cleanUpApplicationRecordLocked` + `removePidLocked`，并留下 SafetyNet 埋点 `EventLog.writeEvent(0x534e4554, "131105245", ...)`（行 4792）。
2. 竞态兜底：行 4805-4813 当 `app == null && startSeq > 0` 时，从 `mProcessList.mPendingStarts.get(startSeq)` 取出 pending，并**当场补做** `handleProcessStartedLocked(pending, pid, ..., true)`（行 4809）。
3. 行 4836-4838：若 `app.getThread() != null`，说明记录还挂着上一个进程的 Binder，先 `handleAppDiedLocked` 清理再重绑。
4. 行 4847-4850 创建 `AppDeathRecipient` 并 `thread.asBinder().linkToDeath(adr, 0)`——死亡监听的注册点。失败时行 4853 以 `HOSTING_TYPE_LINK_FAIL` 重启。
5. 行 4862-4864 把 adj 重置为 `INVALID_ADJ`；行 **4879** `mHandler.removeMessages(PROC_START_TIMEOUT_MSG, app)` 撤销启动超时；行 4882-4890 预建 Provider 记录并埋 publish 超时（详见 `ams/05_contentprovider`）。
6. 后续收尾：行 4992 / 5008 `thread.bindApplication`、行 5061 `mAtmInternal.attachApplication` 补投 Activity、行 5071 `mServices.attachApplicationLocked` 补投 Service、行 5119 `updateOomAdjLocked(app, OOM_ADJ_REASON_PROCESS_BEGIN)`。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AT as ActivityThread
    participant AMS as AMS
    participant Map as mPendingStarts
    participant PL as ProcessList
    participant AR as AppDeathRecipient
    participant ATMS as ATMS
    participant AS as ActiveServices
    AT->>AMS: attachApplication mAppThread startSeq 行7632
    AMS->>AMS: attachApplicationLocked 行4766
    AMS->>AMS: mPidsSelfLocked.get pid 行4777
    AMS->>AMS: 校验 getStartUid 与 getStartSeq 行4779
    alt 不匹配
        AMS->>AMS: cleanUpApplicationRecordLocked 与 removePidLocked 行4794
        Note over AMS: 留 SafetyNet 埋点 行4792
    else app 为 null 且 startSeq 大于 0 行4805
        AMS->>Map: get startSeq 取 pending
        AMS->>PL: 当场补做 handleProcessStartedLocked 行4809
    end
    alt app.getThread 非空 行4836
        AMS->>AMS: 先 handleAppDiedLocked 清理再重绑
    end
    AMS->>AR: new AppDeathRecipient 并 linkToDeath 行4847
    AMS->>AMS: adj 重置 INVALID_ADJ 行4862
    AMS->>AMS: removeMessages PROC_START_TIMEOUT_MSG 行4879
    AMS->>AT: thread.bindApplication 行4992 / 行5008
    AMS->>ATMS: attachApplication 补投 Activity 行5061
    AMS->>AS: attachApplicationLocked 补投 Service 行5071
    AMS->>AMS: updateOomAdjLocked 行5119
```
**看图要点**：认领靠 `mPidsSelfLocked.get(pid)` 加 `startUid`/`startSeq` 双重校验；若 attach 快于 pid 回填，行 4805-4813 会从 `mPendingStarts` 取出并当场补做 `handleProcessStartedLocked`（行 4809），随后注册 `AppDeathRecipient`、撤销启动超时并补投 Activity 与 Service。

**自测问题**：
- Q5-1：为什么要同时校验 `startUid` 和 `startSeq`？（pid 可复用，单看 pid 会认错进程。）
- Q5-2：`attachApplicationLocked` 里为什么会调用 `handleAppDiedLocked`？（进程重启复用记录时，旧 Binder 还挂着，见行 4836-4838。）

---

## Stage 6：死亡链——Binder 回调到清理与降级判定

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 1479-1503、3368-3423、3305-3319
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppErrors.java` 行 887-889、986、928-932
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerConstants.java` 行 183、185-186、493、502、510

**先看什么（带着问题）**：
1. 死亡感知靠轮询还是回调？回调入口在哪几行？
2. `appDiedLocked` 有几个重载？签名与专题里写的一样吗？
3. 「崩了就自动重启」对不对？有哪两道闸门？

**答案要点（读完核对）**：
1. `AppDeathRecipient` 类定义在行 1479，`binderDied()` 在行 1495，内部 `appDiedLocked(mApp, mPid, mAppThread, true, null)`（行 1500）——**驱动断连自动回调，零轮询**。
2. 两个重载：`appDiedLocked(ProcessRecord, String reason)` 行 **3363**；`appDiedLocked(ProcessRecord, int pid, IApplicationThread, boolean fromBinderDied, String reason)` 行 **3368**（比专题描述多了 `reason` 参数，务必按源码记）。行 3375 校验 `mPidsSelfLocked.get(pid) == app`，行 3390 `killProcessGroup`，行 3423 转 `handleAppDiedLocked`。
3. `handleAppDiedLocked` 行 3305：`cleanUpApplicationRecordLocked` 得到 `kept`，行 3314-3319 在不保留且非重启时 `removeLruProcessLocked` + `ProcessList.remove(pid)`（通知 lmkd 摘除）。行 **3310-3312** `mAmsExt.onNotifyAppCrash` 是 MTK 定制。
4. 重启闸门一：`quickCrash = crashTime != null && now < crashTime + MIN_CRASH_INTERVAL`（`AppErrors.java` 行 887-888）；闸门二：`isProcOverCrashLimitLBp`（行 986，在行 889 与前者用 `||` 相连）。命中后行 908 `markBadProcess`、行 913 `setBad(true)`、行 928 `removeProcessLocked`，行 931-932 返回 false 不弹框。persistent 进程在行 898 被豁免。
5. 常量：`MIN_CRASH_INTERVAL` 默认 2 分钟（行 183 / 493）、`PROCESS_CRASH_COUNT_RESET_INTERVAL` 默认 12 小时（行 185 / 502）、`PROCESS_CRASH_COUNT_LIMIT` 默认 12 次（行 186 / 510）。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App 进程 Binder
    participant ADR as AppDeathRecipient
    participant AMS as AMS
    participant AE as AppErrors
    participant Const as ActivityManagerConstants
    participant PL as ProcessList
    App-->>ADR: Binder 断连
    ADR->>AMS: binderDied 行1495 / appDiedLocked 行1500
    AMS->>AMS: appDiedLocked 重载 行3368
    AMS->>AMS: 校验 mPidsSelfLocked.get pid 等于 app 行3375
    AMS->>AMS: killProcessGroup 行3390 后转 handleAppDiedLocked 行3423 / 行3305
    AMS->>AMS: cleanUpApplicationRecordLocked 得 kept
    alt 不保留且非重启
        AMS->>AMS: removeLruProcessLocked 行3314
        AMS->>PL: ProcessList.remove pid 通知 lmkd 摘除 行3317
    end
    AMS->>AE: 处理崩溃重启判定
    AE->>AE: quickCrash 闸门 行887
    AE->>AE: isProcOverCrashLimitLBp 闸门 行986 / 行889
    Const->>AE: MIN_CRASH_INTERVAL 2 分钟 行183
    Const->>AE: CRASH_COUNT_LIMIT 12 次 行186
    alt 命中任一闸门且非 persistent
        AE->>AE: markBadProcess 行908 / setBad true 行913
        AE->>AE: removeProcessLocked 行928 返回 false 不弹框 行931
    else 未命中
        AE->>AMS: 走正常崩溃处理与重启
    end
```
**看图要点**：死亡感知零轮询，完全靠 Binder 死亡回调驱动（`AppDeathRecipient.binderDied` 行 1495 → `appDiedLocked` 行 3368 → `handleAppDiedLocked` 行 3305）；重启前置两道闸门用 `||` 相连（2 分钟内崩溃与 12 小时限次），persistent 进程豁免，命中即 `markBadProcess` 且返回 false 不弹框。

**自测问题**：
- Q6-1：进程被 LMK 杀掉和自己在 `binderDied` 上有什么区别？（信号源相同，都是 Binder 断连；归因靠 `ApplicationExitInfo`，不靠回调本身。）
- Q6-2：2 分钟内崩 2 次和 12 小时内崩 13 次，走的是同一个分支吗？（是，行 889 的 `||`。）

---

## 卡点清单（最容易看漏 / 看错）

1. **行号偏移**：`mProcessList` 是行 801 不是 800；`addPidLocked`/`removePidLocked` 是 944/965 不是 943/964；`startProcessLocked` 委托是行 2895 不是 2894；`handleAppDiedLocked` 是行 3305，`appDiedLocked` 重载在 3363/3368（且多一个 `reason` 参数）。
2. **字符串值陷阱**：`HOSTING_TYPE_CONTENT_PROVIDER` 的真实值是 `"content provider"`（空格），不是网文常见的 `"content.provider"`（`HostingRecord.java` 行 63）。
3. **异步回填竞态**：`attachApplicationLocked` 行 4805-4813 会**当场补做** pid 回填；只读 `handleProcessStartedLocked` 会漏掉这条路径。
4. **`isProcessAlive` 与 `startSeq` 双重校验**：行 4779 的 `getStartUid()` + `getStartSeq()` 与行 4792 的 SafetyNet 埋点不要跳过。
5. **厂商定制**：`ProcessList.java` 行 2598-2605（MTK boot profiling）、`ActivityManagerService.java` 行 3310-3312（`onNotifyAppCrash`）、行 3410-3413（`DuraSpeed onAppProcessDied`）、行 1764（`mAnrManager.delayMessage`）——AOSP 原版没有，跨基线对照会偏移。
6. **两条独立下发通道**：adj 经 `ProcessList.setOomAdj`（行 1396）给 lmkd；调度组经 `OomAdjuster` 的 `mProcessGroupHandler` 异步写 cgroup。两者时效不同，dump 到不一致属正常瞬态。
7. **边界说明**：Zygote fork、lmkd 内核 kill、debuggerd 采集属 Native 层，本文只认调用点（`ProcessList.java` 行 2201/2307、`ZygoteProcess.java` 行 377、`ProcessList.remove`）；实现细节属 `ams/07_memory_oom` 与 `ams/08_error_anr`。

---

## 通关标准

- [ ] 能不看稿讲出主链：组件触发 → `AMS.startProcessLocked` → `ProcessList.startProcessLocked`（startSeq + mPendingStarts）→ 同步/异步 `startProcess` → Zygote socket 拿 pid → `handleProcessStartedLocked` 回填与登记 → `attachApplicationLocked` 认领与绑定 → `binderDied` → `appDiedLocked` → `handleAppDiedLocked`。
- [ ] 能在源码里指出关键分支：行 1946（异步判定）、行 2631（pid 回填）、行 4809（竞态补回填）、行 1500（死亡回调）。
- [ ] 能回答全部 9 个自测问题。
- [ ] 能说清「AMS 不 fork、不直接杀内存进程」两条职责边界。

---

## 回到专题

| 回看内容 | 专题章节锚点 |
| --- | --- |
| 统一入口 / HostingRecord / 组合式 ProcessRecord | `../06_process/进程管理.md#1-功能说明与设计理念` |
| 启动、fork、pid 回填、死亡的逐段代码 | `../06_process/进程管理.md#2-核心代码剖析` |
| 创建时序与死亡状态流转图 | `../06_process/进程管理.md#3-执行流程mermaid` |
| Q1 创建链路、Q3 超时兜底、Q5 死亡感知、Q8 mPidsSelfLocked | `../06_process/进程管理.md#4-大厂面试题-top-10-与源码级答案` |
| `dumpsys activity processes` / `am kill` / `am force-stop` | `../06_process/进程管理.md#5-新手阅读指引`、`#8-教学专家补充核心要点` |
| Zygote / lmkd / debuggerd 边界 | `../06_process/进程管理.md#6-边界说明` |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
