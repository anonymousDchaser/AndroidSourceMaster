# 内存与 OOM 管理 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/07_memory_oom/内存与OOM管理.md`](../07_memory_oom/内存与OOM管理.md)（设计权衡、Top10 面试题、模块关系看专题；本文只负责读码路线与提问脚本）
> **前置知识**：`ProcessRecord.mState` 是 oom_adj / procState 的载体；了解 lmkd 是用户态守护进程；知道「数值越大越容易被杀」。
> **预计时长**：约 90–120 分钟（5 个 Stage；Stage 3、Stage 4 各有一次手工演算，务必拿纸笔算完再往下走）。
> **源码基线**：`源码根目录`（Git Bash 前缀 `/path/to/aosp`）；所有行号均在该基线亲自 Grep/Read 核实。
> **一句话路线**：先分清两套值与常量表 → 跟更新入口与 LRU 遍历 → 手工演算 OOM 评分 → 手工演算 minfree 映射并跟到 lmkd → 看内存压力联动。

**全景时序图**：
```mermaid
sequenceDiagram
    participant Ev as 事件源
    participant OA as OomAdjuster
    participant PSR as ProcessStateRecord
    participant PL as ProcessList
    participant LMK as lmkd
    participant LMD as LowMemDetector
    participant AP as AppProfiler
    participant Rank as CacheOomRanker
    Ev->>OA: updateOomAdjLocked 行431
    OA->>OA: updateOomAdjLSP 行438 / performUpdateOomAdjLSP 行454
    OA->>OA: updateOomAdjInnerLSP 倒序遍历 LRU 行754 / 行814
    OA->>OA: computeOomAdjLSP 主链七分支 行1586 到 行1647
    OA->>OA: 可见性修正 行1665 前台服务提升 行1685
    OA->>PSR: 写 mCurAdj 等字段 行74 / 行117
    OA->>OA: 差异检测 getCurAdj 不等于 getSetAdj 行2613
    alt 值发生变化
        OA->>PL: setOomAdj pid uid curAdj 行2614
        PL->>LMK: writeLmkd 4 个 int LMK_PROCPRIO 行1406 / 行1410
        OA->>PSR: setSetAdj curAdj 行2620
    else 值未变化
        Note over OA: 跳过不下发
    end
    OA->>Rank: useOomReranking 为真才重排 行828 / 行256
    OA->>OA: assignCachedAdjIfNecessary 无条件执行 行832
    LMD->>LMD: LowMemThread run 等 PSI 压力事件 行93
    LMD-->>AP: 压力事件驱动 updateLowMemStateLSP 行952
    AP->>Ev: 下发 onTrimMemory 级别 行1021 / 行1037
```
**看图要点**：OOM 管理是「compute 与 apply 分离」：`OomAdjuster` 倒序遍历 LRU，用 `computeOomAdjLSP` 主链七分支加可见性与前台服务修正算出 `mCurAdj`，只在 `mCurAdj != mSetAdj` 时才经 `ProcessList.setOomAdj` 写 lmkd socket，调度组走另一条异步通道；低内存压力由 `LowMemDetector` 的 PSI 驱动 `AppProfiler` 先下发 `onTrimMemory` 让应用释放，杀进程是 lmkd 按 6 档 minfree 映射的最后手段，`CacheOomRanker` 默认关闭而 `assignCachedAdjIfNecessary` 无条件执行。

---

## Stage 1：地基——两套值、官方总纲与常量表

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\OomAdjuster.md`（与源码同目录，已确认文件存在）
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessStateRecord.java` 行 62、68、74、80、117、135
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java` 行 189-281、347-356

**先看什么（带着问题）**：
1. `OomAdjuster` 到底调几类东西？官方怎么描述「算完再应用」？
2. `mCurAdj` / `mSetAdj` / `mCurProcState` / `mSetProcState` 分别是什么含义？为什么需要「cur/set」成对？
3. adj 常量的正负方向是什么？`UNKNOWN_ADJ` 为什么比 `CACHED_APP_MAX_ADJ` 还大？

**答案要点（读完核对）**：
1. 官方 `OomAdjuster.md` 给出总纲：三类调整对象（Process State / Oom Adj score / Scheduler Group），Android R 起加 Process Capabilities；流程是「找进程 → `compute` → `apply`」；依赖环用 `mAdjSeq` 检测。
2. `ProcessStateRecord`：`mCurRawAdj`（行 62）、`mSetRawAdj`（行 68）、`mCurAdj`（行 74，**public**）、`mSetAdj`（行 80）、`mCurProcState`（行 117）、`mSetProcState`（行 135）。cur = 本次算出的值，set = 上次已下发的值；**只有 `mCurAdj != mSetAdj` 才写内核**，这是去重与减少跨进程写的关键。
3. 常量方向：最稳 `NATIVE_ADJ=-1000`（行 281）、`SYSTEM_ADJ=-900`（行 277）、`PERSISTENT_PROC_ADJ=-800`（行 274）、`FOREGROUND_APP_ADJ=0`（行 266）、`VISIBLE_APP_ADJ=100`（行 256）、`PERCEPTIBLE_APP_ADJ=200`（行 252）、`SERVICE_ADJ=500`（行 229）、`CACHED_APP_MIN_ADJ=900`（行 199）、`CACHED_APP_MAX_ADJ=999`（行 198）、`UNKNOWN_ADJ=1001`（行 194）、`INVALID_ADJ=-10000`（行 189）。
4. `UNKNOWN_ADJ=1001` 是**哨兵值**不是真实档位，`setOomAdj` 遇到它直接 return（行 1401-1402），所以永远进不了内核映射。
5. LMK 协议常量在行 347-356：`LMK_TARGET=0`、`LMK_PROCPRIO=1`、`LMK_PROCREMOVE=2`、`LMK_PROCPURGE=3`、`LMK_SUBSCRIBE=5`、`LMK_PROCKILL=6` 等。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant OA as OomAdjuster
    participant PSR as ProcessStateRecord
    participant PL as ProcessList
    participant LMK as lmkd
    OA->>OA: 三类调整对象 Process State Oom Adj Scheduler Group
    OA->>OA: 找进程 到 compute 到 apply
    OA->>OA: mAdjSeq 检测依赖环
    PSR->>PSR: mCurRawAdj 行62 与 mSetRawAdj 行68
    PSR->>PSR: mCurAdj 行74 public 与 mSetAdj 行80
    PSR->>PSR: mCurProcState 行117 与 mSetProcState 行135
    Note over PSR: 只有 mCurAdj 不等于 mSetAdj 才写内核
    PL->>PL: INVALID_ADJ -10000 行189 / UNKNOWN_ADJ 1001 行194
    PL->>PL: CACHED_APP_MAX_ADJ 999 行198 / CACHED_APP_MIN_ADJ 900 行199
    PL->>PL: SERVICE_ADJ 500 行229 / VISIBLE_APP_ADJ 100 行256
    PL->>PL: NATIVE_ADJ -1000 行281 / SYSTEM_ADJ -900 行277
    PL->>PL: LMK_TARGET 0 到 LMK_PROCKILL 6 行347 到 行356
    PL->>LMK: setOomAdj 遇到 UNKNOWN_ADJ 直接 return 行1401
```
**看图要点**：`mCurAdj` 与 `mSetAdj` 成对存在，只有二者不同才真正下发；adj 越大越危险，`UNKNOWN_ADJ=1001` 是哨兵值而非真实档位。

**自测问题**：
- Q1-1：adj 越大越安全还是越危险？（越大越危险；`CACHED_APP_MAX_ADJ=999` 最易被杀。）
- Q1-2：`dumpsys` 看到的 adj 和 `/proc/<pid>/oom_score_adj` 不一致，一定是 bug 吗？（不一定，可能是「已算未下发」的中间态。）

---

## Stage 2：更新入口——从事件触发到 LRU 遍历

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\OomAdjuster.java` 行 431-445、454、491、500-522
- **打开 2**：同文件行 754、795-832

**先看什么（带着问题）**：
1. 外部入口 `updateOomAdjLocked` → `updateOomAdjLSP` → `performUpdateOomAdjLSP` 的调用链是什么？
2. `performUpdateOomAdjLSP` 为什么要区分「单进程」和「全体」两条路径？
3. `updateOomAdjInnerLSP` 的遍历方向是什么？为什么从尾部开始？

**答案要点（读完核对）**：
1. 入口链：`updateOomAdjLocked(String)` 行 431 → `updateOomAdjLSP` 行 438 → `performUpdateOomAdjLSP` 行 454 → 行 459 调 `updateOomAdjInnerLSP`。单进程入口在行 500 `performUpdateOomAdjLSP(ProcessRecord, String)`。
2. 单进程路径：行 516 `setContainsCycle(false)`、行 522 `performUpdateOomAdjLSP(app, ...)`（其内部在行 399 调 `computeOomAdjLSP`）；行 526-530 若结果无变化且 `mProcessesInCycle.isEmpty()`（注释行 527 「Force re-compute if there is a cycle」）则提前返回，否则行 547-549 把成环进程加入 `mPendingProcessSet` 做二次扫描。
3. 全体路径 `updateOomAdjInnerLSP` 定义在行 754；行 814-826 从 `numProc-1` **倒序遍历** activeProcesses（LRU 尾 = 最老），对每个非 killed、有 thread 的进程调 `computeOomAdjLSP`（行 819），并用 `retryCycles |= state.containsCycle()`（行 822）记录是否需要二次重算。
4. 行 828-830：只有 `mCacheOomRanker.useOomReranking()` 为真才重排序；随后**无条件** `assignCachedAdjIfNecessary`（行 832，方法定义在行 913）把 cache 进程分配到 900-999 档。
5. `OOM_ADJ_REASON_*` 常量在行 129（`ACTIVITY`）、行 135（`GET_PROVIDER`）等，用于日志归因。

> 行 1498-1504 有 `厂商` 厂商冻结白名单（`mVendorConfig.isFreezeWhitelisted`），AOSP 无——见卡点清单。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Ev as 外部入口
    participant OA as OomAdjuster
    participant PSR as ProcessStateRecord
    participant Rank as CacheOomRanker
    Ev->>OA: updateOomAdjLocked 行431
    OA->>OA: updateOomAdjLSP 行438
    OA->>OA: performUpdateOomAdjLSP 行454
    alt 单进程路径 行500
        OA->>OA: computeOomAdjLSP 行399 计算
        OA->>OA: 无变化且无环提前返回 行526 / 行527
        OA->>OA: 成环进程加入 mPendingProcessSet 行547
    else 全体路径 updateOomAdjInnerLSP 行754
        OA->>PSR: 从 numProc-1 倒序遍历 activeProcesses 行814
        OA->>OA: 逐进程 computeOomAdjLSP 行819
        OA->>OA: retryCycles 记录 containsCycle 行822
    end
    alt useOomReranking 为真 行828
        OA->>Rank: useOomReranking 为真重排序 行828
    else 开关关闭
        Note over OA: 跳过重排序
    end
    OA->>OA: assignCachedAdjIfNecessary 无条件执行 行832
    Note over OA: OOM_ADJ_REASON 常量 行129 / 行135
```
**看图要点**：单进程入口带成环二次扫描，全体路径从 LRU 尾部倒序遍历让最近使用的进程优先拿到更优 adj；`CacheOomRanker` 受开关控制，而 `assignCachedAdjIfNecessary`（行 832）无条件执行。

**自测问题**：
- Q2-1：为什么遍历要从 LRU 尾部向头部？（让最近使用的进程优先拿到更优 adj，越老越容易归为 cached。）
- Q2-2：`assignCachedAdjIfNecessary` 一定执行吗？（是，行 832 无条件调用；`CacheOomRanker` 才受开关控制。）

---

## Stage 3：算法实战——`computeOomAdjLSP` 分支判定 + 手工演算 OOM 评分

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\OomAdjuster.java` 行 1458-1505（前置校验）、行 1586-1662（if/else 主链）、行 1665-1675（Activity 修正）、行 1685-1697（前台服务提升）

**先看什么（带着问题）**：
1. 两个前置提前返回分别拦住什么进程？
2. 主链的 if/else 顺序是什么？命中一条后还会继续往下吗？
3. 前台服务为什么是「修正环节」而不是主链的一支？

**答案要点（读完核对）**：
1. 前置 1：行 1462 `mAdjSeq == state.getAdjSeq()`——同轮已算过；若 `getCompletedAdjSeq()` 不同说明成环，行 1469 `setContainsCycle(true)` + 行 1470 加入 `mProcessesInCycle`。前置 2：行 1476 `app.getThread() == null`——进程未 attach，行 1479 置 `CACHED_EMPTY`、行 1480 置 `CACHED_APP_MAX_ADJ=999` 后返回。
2. 主链（命中即停）：① 行 1586 top app + `PROCESS_STATE_TOP` → adj=0 / `top-activity`；② 行 1597 远程动画 → adj=100 / `running-remote-anim`；③ 行 1605 instrumentation → adj=0 / `instrumentation`；④ 行 1614 收广播 → adj=0 / `broadcast`；⑤ 行 1627 执行 Service 回调 → adj=0 / `exec-service`；⑥ 行 1638 `app == topApp` 但未满足① → adj=0 / `top-sleeping`；⑦ 行 1647 其余 → `adj = cachedAdj`、`cch-empty`。
3. 修正环节：行 1665-1675 `computeOomAdjFromActivitiesIfNecessary` 按 Activity 可见性改写 adj/procState；行 1685-1697 若仍有 `psr.hasForegroundServices()` 且 adj 偏大，则提升到 `PERCEPTIBLE_APP_ADJ=200` / `FOREGROUND_SERVICE` / `fg-service`。
4. 行 1498-1504 的厂商冻结白名单命中后会 `setShouldNotFreeze(true)`，影响后续冻结/压缩决策而非直接改 adj。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant OA as OomAdjuster
    participant App as ProcessRecord
    participant AR as ActivityRecord 可见性
    OA->>OA: computeOomAdjLSP 行1458
    alt mAdjSeq 等于 state.getAdjSeq 行1462
        OA->>OA: 检测成环 setContainsCycle true 行1469
        OA->>OA: 加入 mProcessesInCycle 行1470 提前返回
    else app.getThread 为 null 行1476
        OA->>App: 置 CACHED_EMPTY 行1479
        OA->>App: 置 CACHED_APP_MAX_ADJ 999 行1480 返回
    end
    OA->>OA: 主链判定 行1586 到 行1647 命中即停
    alt 行1586 top app
        OA->>App: adj 0 top-activity
    else 行1597 远程动画
        OA->>App: adj 100 running-remote-anim
    else 行1605 instrumentation 或 行1614 收广播 或 行1627 执行 Service 回调
        OA->>App: adj 0
    else 行1638 app 等于 topApp
        OA->>App: adj 0 top-sleeping
    else 行1647 其余
        OA->>App: adj 设为 cachedAdj cch-empty
    end
    OA->>OA: computeOomAdjFromActivitiesIfNecessary 行1665
    alt 仍有前台服务且 adj 大于 200 行1685
        OA->>App: 提升到 PERCEPTIBLE_APP_ADJ 200 fg-service
    end
```
**看图要点**：两道前置提前返回分别拦住同轮已算/成环进程与未 attach 进程；主链七分支命中即停，可见性修正与前台服务提升发生在主链之后，所以已命中 adj 为 0 的进程不会再被 1685 修正。

### 手工演算（拿纸笔算，别只看结论）

给定同一轮重算的 4 个进程，按行 1586→1647 的顺序判定：

| 进程 | 输入场景 | 命中行 | 初判 adj | 后续修正 |
|---|---|---|---|---|
| P1 | `app == topApp` 且 `PROCESS_STATE_CUR_TOP == TOP` | 1586 | 0（top-activity） | 无 |
| P2 | 后台播放音乐，有前台服务通知，未命中①-⑥ | 1647 | cachedAdj | 1685 → **200（fg-service）** |
| P3 | 刚退后台仍有可见 Activity | 1647 | cachedAdj | 1665 可见性修正 → 100 或 200 |
| P4 | 长期不用的空进程 | 1647 | cachedAdj=999 | 832 `assignCachedAdjIfNecessary` 按 LRU 分档 |

**演算结论**：回收顺序 **P4 → P3 → P2 → P1**。P2 从 cached 档被捞回 200，正是「用户感知得到就保住」的设计意图。

**自测问题**：
- Q3-1：一个进程正在执行 Service 回调，同时又有前台服务，最终 adj 是多少？（先命中行 1627 得 0，行 1685 的条件 `adj > 200` 不成立，不再修正，仍为 0。）
- Q3-2：成环进程的 adj 为什么不可靠？（行 1469-1472 提前返回，需要用 `mProcessesInCycle` 二次重算。）

---

## Stage 4：下发内核——差异检测、lmkd 协议 + 手工演算 minfree 映射

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\OomAdjuster.java` 行 2613-2625、2627-2631
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java` 行 1396-1416、1421-1429、1450、1483、384-399

**先看什么（带着问题）**：
1. 什么条件下才真正下发？下发后哪些字段被更新？
2. `setOomAdj` 往 socket 写了几个 int、顺序如何？哪两种情况直接 return？
3. 6 个槽位的 `(adj, minfree)` 映射表怎么读？内存跌破某档时谁进入候选？

**答案要点（读完核对）**：
1. 行 2613 `if (state.getCurAdj() != state.getSetAdj())` → 行 2614 `ProcessList.setOomAdj(pid, uid, curAdj)` → 行 2620 `setSetAdj(curAdj)` → 行 2622 `uidRec.noteProcAdjChanged()` → 行 2624 `setVerifiedAdj(INVALID_ADJ)`。
2. 调度组是**另一条通道**：行 2627-2631 只在 `getSetSchedGroup() != curSchedGroup` 时更新，且经 `mProcessGroupHandler` 异步写 cgroup（方法级描述，行号见专题第 8 章）。
3. `setOomAdj`（行 1396）：`pid <= 0`（行 1398）或 `amt == UNKNOWN_ADJ`（行 1401）直接返回；否则写 4 个 int：`LMK_PROCPRIO`（行 1406）、pid（1407）、uid（1408）、amt（1409），再 `writeLmkd`（行 1410）；耗时 >250ms 打 `SLOW OOM ADJ`（行 1412-1414）。进程死亡用 `ProcessList.remove` 发 `LMK_PROCREMOVE`（行 1421-1429）。
4. `LmkdConnection` 用 `LocalSocket(SOCKET_SEQPACKET)`（行 253）连 `"lmkd"`（行 255）；`LMKD_REPLY_MAX_SIZE=222`（行 53）。`onLmkdConnect`（行 1450）连接建立时下发 `LMK_TARGET` / `LMK_PROCPURGE` / `LMK_SUBSCRIBE`。
5. 映射表：行 384-387 `mOomAdj = {0, 100, 200, 250, 900, 950}`；行 390-393 `mOomMinFreeLow = {12288, 18432, 24576, 36864, 43008, 49152}` KB；行 396-399 `mOomMinFreeHigh = {73728, 92160, 110592, 129024, 147456, 184320}` KB。行 382 注释明说「OOM killer only supports 6 slots」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant OA as OomAdjuster
    participant PSR as ProcessStateRecord
    participant PL as ProcessList
    participant LMK as lmkd
    OA->>PSR: applyOomAdjLSP 差异检测 行2613
    alt getCurAdj 不等于 getSetAdj
        OA->>PL: setOomAdj pid uid curAdj 行2614
    else 相等
        Note over OA,PL: 跳过不写 socket
    end
    PL->>PL: pid 小于等于 0 行1398 或 amt 等于 UNKNOWN_ADJ 行1401 直接 return
    PL->>PL: 写 4 个 int LMK_PROCPRIO pid uid amt 行1406 到 行1409
    PL->>LMK: writeLmkd 行1410
    Note over PL: 耗时大于 250ms 打 SLOW OOM ADJ 行1412
    OA->>PSR: setSetAdj curAdj 行2620
    OA->>PSR: uidRec.noteProcAdjChanged 行2622 / setVerifiedAdj INVALID_ADJ 行2624
    alt setSchedGroup 不相同 行2627
        OA->>OA: mProcessGroupHandler 异步写 cgroup 行2631
    end
    PL->>LMK: LmkdConnection 连接后 onLmkdConnect 下发 LMK_TARGET 行1450
    PL->>LMK: 进程死亡发 LMK_PROCREMOVE 行1421 / 行1429
    Note over PL: 6 槽位 mOomAdj 行384 到 mOomMinFreeHigh 行399
```
**看图要点**：只有 `getCurAdj() != getSetAdj()`（行 2613）才调用 `setOomAdj` 写 lmkd socket，`pid <= 0` 或 `UNKNOWN_ADJ` 直接 return；调度组是经 `mProcessGroupHandler` 异步写 cgroup 的另一条通道，6 槽位 minfree 映射表决定跌破某档时进入候选的 adj 范围。

### 手工演算（用高配设备的 minfreeHigh）

设 free 从 200MB 逐步下降：

| 可用内存 | 跌破档位 | 进入候选的 adj 范围 | 谁最容易被回收 |
|---|---|---|---|
| 200MB | 未跌破任何档（最高档 184320KB≈180MB） | 无 | 不杀 |
| 140MB | 跌破档 4（147456KB≈144MB） | 900-999 | 缓存进程（P4） |
| 100MB | 跌破档 2（110592KB≈108MB） | 200-999 | 可感知及以上（P2 危险） |
| 65MB | 跌破档 0（73728KB≈72MB） | 0-999 | 前台也可能被回收（通常缓存早已杀光） |

**边界说明**：lmkd 是 Native 守护进程，本文只讲数据模型与接口语义；它写 `/proc/<pid>/oom_score_adj` 与选择 victim 的实现不做推测。

**自测问题**：
- Q4-1：`mCurAdj == mSetAdj` 时还会写 socket 吗？（不会，行 2613 直接跳过。）
- Q4-2：内存跌破档 4（高配 144MB）时，adj=200 的前台服务进程会被杀吗？（不会，200 < 900，还没进入候选。）

---

## Stage 5：压力反向联动——onTrimMemory 与缓存重排序

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\LowMemDetector.java` 行 46、72、83、90、93
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppProfiler.java` 行 952、966-968、1021、1037、1066-1070、1131
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java` 行 303、306；`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerConstants.java` 行 149、340、752-757、763
- **打开 4**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\CacheOomRanker.java` 行 39-40、44、61、65、69、256

**先看什么（带着问题）**：
1. 低内存感知靠什么？Java 侧怎么拿到压力事件？
2. 缓存进程与前台进程收到的 trim 级别一样吗？
3. `CacheOomRanker` 默认开吗？三个权重各是多少？

**答案要点（读完核对）**：
1. `LowMemDetector`：`mPressureState = ADJ_MEM_FACTOR_NORMAL`（行 46），`isAvailable()` 行 72，`getMemFactor()` 行 83，native `waitForPressure()` 行 90，`LowMemThread.run()` 行 93 循环等待 PSI 压力事件——**基于内核 PSI，不是单纯看空闲内存**。
2. `AppProfiler.updateLowMemStateLSP`（行 952）在行 966-968 用 `TRIM_CRITICAL_THRESHOLD=3` / `TRIM_LOW_THRESHOLD=5`（`ProcessList.java` 行 303/306）判缓存数量；前台级别在行 1021 设 `TRIM_MEMORY_RUNNING_CRITICAL`；缓存进程从 `TRIM_MEMORY_COMPLETE`（行 1037）逐级降到 `MODERATE`（行 1067）/`BACKGROUND`（行 1070）；UI 隐藏下发 `TRIM_MEMORY_UI_HIDDEN`（行 1131）。
3. 可调参数：`DEFAULT_MAX_CACHED_PROCESSES=32`（行 149）、`MAX_CACHED_PROCESSES=32`（行 340）、`CUR_TRIM_EMPTY_PROCESSES`（行 752）、`CUR_TRIM_CACHED_PROCESSES`（行 756-757）、空进程最长 30 分钟（行 763）。
4. `CacheOomRanker`：开关 `use_oom_re_ranking` 默认 **false**（行 39-40）；`NUMBER_TO_RE_RANK=8`（行 44）、LRU 权重 0.35f（行 61）、USES 权重 0.5f（行 65）、RSS 权重 0.15f（行 69）；重排序入口 `reRankLruCachedAppsLSP`（行 256），由 `OomAdjuster.java` 行 828-830 受开关控制调用。

**自测问题**：
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant LMD as LowMemDetector
    participant AP as AppProfiler
    participant PL as ProcessList
    participant Const as ActivityManagerConstants
    participant Rank as CacheOomRanker
    participant OA as OomAdjuster
    LMD->>LMD: mPressureState 初值 ADJ_MEM_FACTOR_NORMAL 行46
    LMD->>LMD: native waitForPressure 行90
    LMD->>LMD: LowMemThread.run 循环等 PSI 压力事件 行93
    AP->>AP: updateLowMemStateLSP 行952
    AP->>AP: TRIM_CRITICAL_THRESHOLD 3 与 TRIM_LOW_THRESHOLD 5 行966
    AP->>AP: 前台设 TRIM_MEMORY_RUNNING_CRITICAL 行1021
    AP->>AP: 缓存从 TRIM_MEMORY_COMPLETE 降到 MODERATE 行1037 / 行1067
    AP->>AP: UI 隐藏下发 TRIM_MEMORY_UI_HIDDEN 行1131
    Const->>AP: DEFAULT_MAX_CACHED_PROCESSES 32 行149 / 行340
    Const->>AP: CUR_TRIM 系列与空进程 30 分钟 行752 / 行763
    Rank->>Rank: use_oom_re_ranking 默认 false 行39
    Rank->>Rank: NUMBER_TO_RE_RANK 8 行44 权重 0.35 与 0.5 与 0.15 行61 到 行69
    OA->>Rank: 行828 受开关控制调 reRankLruCachedAppsLSP 行256
    Note over LMD,AP: 低内存先 trim 让应用释放 杀是最后手段
```
**看图要点**：低内存感知基于内核 PSI 的 `LowMemThread` 等待，系统第一反应是通过 `updateLowMemStateLSP` 下发不同级别的 `onTrimMemory` 让应用主动释放；`CacheOomRanker` 开关默认 false，缓存进程重排序默认不生效。

**自测问题**：
- Q5-1：低内存时系统第一反应是杀进程吗？（不是，先 `onTrimMemory` 让应用主动释放；杀是最后手段。）
- Q5-2：本基线缓存进程重排序默认生效吗？（不，`use_oom_re_ranking` 默认 false，走 `assignCachedAdjIfNecessary` 平铺 900-999。）

---

## 卡点清单（最容易看漏 / 看错）

1. **两套值别混**：`mCurAdj`（下轮打算下发）与 `mSetAdj`（上轮已下发）成对；procState 决定后台限制，不写内核。面试高频陷阱。
2. **分支顺序即优先级**：行 1586→1647 命中即停；前台服务（行 1685）是**之后**的修正，不是主链分支，别背成「第 8 种状态」。
3. **`UNKNOWN_ADJ=1001` 不下发**：`setOomAdj` 行 1401-1402 直接 return，它比 `CACHED_APP_MAX_ADJ=999` 大只是哨兵设计。
4. **厂商定制**：`OomAdjuster.java` 行 1498-1504 的 `厂商` 冻结白名单（`mVendorConfig.isFreezeWhitelisted`）；AOSP 原版没有，跨基线对照会偏移。
5. **lmkd 不是内核**：AMS 只写 socket（`ProcessList.java` 行 1410）；`/proc/<pid>/oom_score_adj` 由 lmkd 写、内核 lowmemorykiller 据此选 victim。本文不推测 Native 内部实现。
6. **调度组异步**：adj 与 schedGroup 两条独立下发通道，`dumpsys` 抓到不一致可能是正常瞬态。
7. **`assignCachedAdjIfNecessary` 无条件执行**（行 832）；`CacheOomRanker` 才是可选的（行 828）。
8. **边界说明**：`mCachedAppOptimizer`（冻结/压缩）见 `ams/11_freezer_phantom`；进程死亡与 `ProcessList.remove` 见 `ams/06_process`；ANR 主动杀进程与内存回收是两条路径，见 `ams/08_error_anr`。

---

## 通关标准

- [ ] 能不看稿讲出主链：事件 → `updateOomAdjLocked` → `updateOomAdjInnerLSP` 遍历 LRU → `computeOomAdjLSP` 分支判定 → `applyOomAdjLSP` 差异检测 → `setOomAdj` → lmkd socket。
- [ ] 能指出关键分支：行 1462（成环）、行 1476（未 attach）、行 1586-1647（主链七分支）、行 2613（差异下发）。
- [ ] 能**独立手工演算**两组数：给定进程场景算出 adj；给定 free 值算出进入候选的 adj 范围。
- [ ] 能回答全部 9 个自测问题。

---

## 回到专题

| 回看内容 | 专题章节锚点 |
| --- | --- |
| 两套值 / 6 槽位 / compute-apply 分离的设计动机 | `../07_memory_oom/内存与OOM管理.md#1-功能说明与设计理念` |
| 常量表、分支决策表、minfree 映射、算法演算的完整版 | `../07_memory_oom/内存与OOM管理.md#2-核心代码剖析` |
| 计算与下发时序图 / 两套值状态图 | `../07_memory_oom/内存与OOM管理.md#3-执行流程mermaid` |
| Q1 两套值、Q2 档位、Q3 计算、Q4 环、Q5 下发、Q8 Ranker | `../07_memory_oom/内存与OOM管理.md#4-大厂面试题-top-10-与源码级答案` |
| `dumpsys activity oom` / `cat /proc/<pid>/oom_score_adj` | `../07_memory_oom/内存与OOM管理.md#5-新手阅读指引`、`#8-教学专家补充核心要点` |
| lmkd / PSI / 内核边界 | `../07_memory_oom/内存与OOM管理.md#6-边界说明` |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
