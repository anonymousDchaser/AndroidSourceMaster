# 应用退出追踪 AppExitInfo · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/12_exitinfo/应用退出追踪AppExitInfo.md`](../12_exitinfo/应用退出追踪AppExitInfo.md)（原理、Top10 面试题、模块关系看专题；本文只负责读码路线与提问脚本）
> **前置知识**：知道 `ProcessRecord` 代表一个应用进程；知道 `ApplicationExitInfo` 是应用可查询的退出记录载体；知道 `Handler` 可以把工作切到后台线程。
> **预计时长**：约 90–120 分钟（5 个 Stage；Stage 2、Stage 3 是全链路核心）。
> **源码基线**：`源码根目录`（Git Bash 前缀 `/path/to/aosp`）；下列行号均在该基线亲自 Grep/Read 核实。
> **一句话路线**：先认写入口与读入口 → 走死亡事件的多源交叉校验 → 看新增/合并与 pid 复用防御 → 看 KillHandler 线程模型 → 看落盘、回载与常量表。

**全景时序图**：

```mermaid
sequenceDiagram
    participant PL as ProcessList
    participant AET as AppExitInfoTracker
    participant KH as KillHandler
    participant ZS as ZygoteSource
    participant LS as LmkdSource
    participant AMS as ActivityManagerService
    PL->>AET: scheduleNoteProcessDied 行 5093
    PL->>AET: scheduleNoteAppKill 行 5111 或行 5131
    AET->>KH: MSG_PROC_DIED 4103 或 MSG_APP_KILL 4104
    KH->>AET: handleNoteProcessDiedLocked 行 1629
    AET->>LS: remove pid realUid 行 381-384
    AET->>ZS: remove pid realUid 行 381-384
    alt lmkd 命中 行 391-393
        AET->>AET: updateExistingExitInfoRecordLocked REASON_LOW_MEMORY
    else zygote 命中 行 394-395
        AET->>AET: 传退出 status
    else 都没有
        AET->>AET: scheduleLogToStatsdLocked 行 397
    end
    AET->>AET: addExitInfoLocked 行 425
    AET->>AET: isFresh 校验 行 455
    AET->>AET: schedulePersistProcessExitInfo 30 分钟 行 757
    AET->>AET: AtomicFile 写 proto 行 722
    AMS->>AET: getHistoricalProcessExitReasons 行 9256
    AET-->>AMS: getExitInfo 行 526
    AMS->>AMS: collectTombstones 补 native tombstone 行 9287
```

**看图要点**：写入口是 ProcessList 的死亡与主动杀，经 KillHandler 异步落到 `AppExitInfoTracker` 做多源交叉校验与合并，内存 `mData` 定时落盘，读入口是 AMS 的 `getHistoricalProcessExitReasons`。

---

## Stage 1：闭环两端——谁写、谁读

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java` 行 5081、5093、5111、5131
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java` 行 98、104、175、211、217、250、266、272、283-309
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 9256-9291

**先看什么（带着问题）**：
1. 进程真正死亡时，是谁把事件交给 Tracker？
2. AMS 主动杀进程时，记录原因的调用点在哪里？
3. 应用查询接口在 AMS 的哪一行？它拒绝什么 userId？
4. `mAppExitInfoLoaded` 这个门闩有什么作用？

**答案要点（读完核对）**：
1. 死亡入口：`ProcessList.noteProcessDiedLocked`（行 5081）→ 行 5093 `mAppExitInfoTracker.scheduleNoteProcessDied(app)`。
2. 主动杀入口：`ProcessList` 行 5111 / 5131 调 `scheduleNoteAppKill`；方法定义在 `AppExitInfoTracker` 行 295（带 `ProcessRecord`）与行 311（带 pid/uid），**不是 AMS 的方法**。
3. 查询入口：AMS `getHistoricalProcessExitReasons`（行 9256）；行 9258 拒绝 isolated caller；行 9261-9262 拒绝 `USER_ALL` / `USER_CURRENT`；行 9276 对指定包做 `enforceDumpPermissionForPackage`；行 9279 / 9285 转 `getExitInfo`，行 9281 / 9287 再 `collectTombstones` 补 native tombstone。
4. 门闩：`mAppExitInfoLoaded`（行 175）；`scheduleNoteProcessDied` 行 288、`scheduleNoteAppKill` 行 297 在加载完成前直接 return——开机回载期间的死亡事件不记录，避免被空数据覆盖。
5. 内存容器 `mData`（行 164，ProcessMap），落盘文件 `mProcExitInfoFile`（行 200，由行 121 `procexitstore` + 行 124 `procexitinfo` 拼出，行 266 构造）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant PL as ProcessList
    participant AET as AppExitInfoTracker
    participant AMS as ActivityManagerService
    PL->>PL: noteProcessDiedLocked 行 5081
    PL->>AET: scheduleNoteProcessDied 行 5093
    PL->>AET: scheduleNoteAppKill 行 5111 或行 5131
    alt mAppExitInfoLoaded 为 false
        AET-->>PL: 直接 return 行 288 行 297
    else 已加载完成
        AET->>AET: 写入 mData ProcessMap 行 164
    end
    AMS->>AET: getHistoricalProcessExitReasons 行 9256
    alt isolated caller
        AMS-->>AMS: 拒绝 行 9258
    end
    alt userId 为 USER_ALL 或 USER_CURRENT
        AMS-->>AMS: 拒绝 行 9261-9262
    end
    AMS->>AET: getExitInfo 行 9279
    AET-->>AMS: 返回 ParceledListSlice 行 9290
    AMS->>AMS: collectTombstones 补 native tombstone 行 9287
    Note over AET: 落盘文件由 procexitstore 与 procexitinfo 拼接 行 121 行 124
```

**看图要点**：写入口与读入口分别落在 `ProcessList` 和 AMS；`mAppExitInfoLoaded` 门闩让开机回载前的死亡事件直接丢弃，查询入口会拒绝 isolated caller 与伪 userId。

**自测问题**：
- Q1-1：应用查询退出历史的 Binder 入口在哪？（AMS 行 9256）
- Q1-2：未加载完成时进程死亡会记录吗？（不会，行 288/297 直接 return）

---

## Stage 2：死亡主流程——多源交叉校验

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java` 行 370-400（`handleNoteProcessDiedLocked`）、行 405-422（`handleNoteAppKillLocked`）
- **打开 2**：同文件行 339-351（lmkd/zygote 监听器 → 消息）

**先看什么（带着问题）**：
1. zygote 和 lmkd 两个外部源分别提供什么信息？
2. 两者同时有数据时谁优先？都没有时走什么分支？
3. `handleNoteAppKillLocked` 和死亡事件的处理有什么不同？
4. 为什么处理完要 `remove` 外部源数据？

**答案要点（读完核对）**：
1. `handleNoteProcessDiedLocked`（行 370）：行 377-378 先按包名/uid/pid 找已有记录；行 381-384 分别从 `mAppExitInfoSourceZygote`（行 211）与 `mAppExitInfoSourceLmkd`（行 217）`remove(pid, realUid)`；行 385 清理 isolated uid 映射。
2. 合并优先级：行 391-393 lmkd 命中 → `updateExistingExitInfoRecordLocked(info, null, REASON_LOW_MEMORY)`；否则行 394-395 zygote 命中 → 传退出 status；都没有则行 397 `scheduleLogToStatsdLocked(info, false)`。
3. `handleNoteAppKillLocked`（行 407）：AMS 主动杀的信息更权威，行 414-420 **直接覆盖**已有记录的 reason/subReason/status/timestamp/description，行 421 立即上报 statsd。
4. 外部源数据通过监听器投递：lmkd 回调在行 339-346 发 `MSG_LMKD_PROC_KILLED`，zygote 子进程退出在行 351 发 `MSG_CHILD_PROC_DIED`。
5. `remove` 是消费语义：同一 pid 的补充信息只取一次，避免后续 pid 复用时误用旧状态。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant LS as LmkdSource
    participant ZS as ZygoteSource
    participant KH as KillHandler
    participant AET as AppExitInfoTracker
    LS->>KH: lmkd 回调发 MSG_LMKD_PROC_KILLED 行 339-346
    ZS->>KH: 子进程退出发 MSG_CHILD_PROC_DIED 行 351
    AET->>KH: MSG_PROC_DIED 行 1610
    KH->>AET: handleNoteProcessDiedLocked 行 370
    AET->>AET: 按包名 uid pid 找已有记录 行 377-378
    AET->>ZS: remove pid realUid 行 381-384
    AET->>LS: remove pid realUid 行 381-384
    AET->>AET: 清理 isolated uid 映射 行 385
    alt lmkd 命中
        AET->>AET: updateExistingExitInfoRecordLocked REASON_LOW_MEMORY 行 391-393
    else zygote 命中
        AET->>AET: 传退出 status 行 394-395
    else 都没有
        AET->>AET: scheduleLogToStatsdLocked info false 行 397
    end
    KH->>AET: handleNoteAppKillLocked 行 1637
    AET->>AET: 覆盖 reason subReason status timestamp description 行 414-420
    AET->>AET: 立即上报 statsd 行 421
```

**看图要点**：死亡事件同时消费 zygote 与 lmkd 两个外部源，lmkd 优先；AMS 主动杀的 `handleNoteAppKillLocked` 更权威，直接覆盖已有记录并立即上报。

**自测问题**：
- Q2-1：lmkd 和 zygote 都有数据时听谁的？（lmkd 优先，行 391-393）
- Q2-2：AMS 主动杀进程为什么可以覆盖已有记录？（主动原因更精确，行 414-420）

---

## Stage 3：新增与合并——`isFresh` 防 pid 复用

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java` 行 425-447（`addExitInfoLocked`）、行 453-482（`updateExistingExitInfoRecordLocked`）
- **打开 2**：`源码根目录\frameworks\base\core\java\android\app\ApplicationExitInfo.java` 行 65-162（`REASON_*`）、行 170-417（`SUBREASON_*`）

**先看什么（带着问题）**：
1. isolated uid 在新增记录时怎么处理？
2. `updateExistingExitInfoRecordLocked` 为什么要先 `isFresh`？
3. zygote 的 status 怎么转成 `REASON_EXIT_SELF` / `REASON_SIGNALED`？
4. 冻结冲突对应的 REASON / SUBREASON 常量在哪？

**答案要点（读完核对）**：
1. `addExitInfoLocked`（行 425）：行 426-428 加载未完成时跳过；行 431 复制 raw；行 434-439 把 isolated uid 映射回真实 uid；行 440-442 对包列表逐个 `addExitInfoInnerLocked`；行 444 触发 `schedulePersistProcessExitInfo(false)`。
2. `updateExistingExitInfoRecordLocked`（行 453）：行 455 `if (info == null || !isFresh(info.getTimestamp())) return`——防止 pid 被复用后把旧事件状态写进新记录。
3. status 解析：行 461-464 `WIFEXITED` → `REASON_EXIT_SELF` + `WEXITSTATUS`；行 465-473 `WIFSIGNALED` 时，若原 reason 是 UNKNOWN 则设 `REASON_SIGNALED` + `WTERMSIG`，若原 reason 是 `REASON_CRASH_NATIVE` 则只补 status。
4. reason 参数（如低内存）在行 475-480 直接覆盖，且 `REASON_LOW_MEMORY` 会立即上报 statsd。
5. 常量表：`REASON_UNKNOWN=0`（行 65）、`REASON_EXIT_SELF=1`（74）、`REASON_SIGNALED=2`（81）、`REASON_LOW_MEMORY=3`（98）、`REASON_CRASH=4`（103）、`REASON_CRASH_NATIVE=5`（108）、`REASON_ANR=6`（113）、`REASON_FREEZER=14`（162）；`SUBREASON_TOO_MANY_CACHED=2`（188）、`SUBREASON_FREEZER_BINDER_IOCTL=19`（351）、`SUBREASON_FREEZER_BINDER_TRANSACTION=20`（361）、`SUBREASON_FORCE_STOP=21`（371）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant AET as AppExitInfoTracker
    participant CT as AppExitInfoContainer
    Caller->>AET: addExitInfoLocked 行 425
    alt 加载未完成
        AET-->>Caller: 跳过 行 426-428
    end
    AET->>AET: 复制 raw 行 431
    AET->>AET: isolated uid 映射回真实 uid 行 434-439
    AET->>CT: 逐个 addExitInfoInnerLocked 行 440-442
    AET->>AET: schedulePersistProcessExitInfo false 行 444
    Caller->>AET: updateExistingExitInfoRecordLocked 行 453
    alt info 为 null 或非 isFresh timestamp 行 455
        AET-->>Caller: 直接不更新
    end
    alt WIFEXITED 行 461-464
        AET->>AET: REASON_EXIT_SELF 加 WEXITSTATUS
    else WIFSIGNALED 行 465-473
        AET->>AET: 原 reason UNKNOWN 则 REASON_SIGNALED 加 WTERMSIG
        AET->>AET: 原 reason 为 REASON_CRASH_NATIVE 则只补 status
    end
    alt reason 参数为 REASON_LOW_MEMORY 行 475-480
        AET->>AET: 覆盖 reason 并立即上报 statsd
    end
    Note over AET: REASON_FREEZER 14 与 SUBREASON_FREEZER_BINDER_TRANSACTION 20 行 162 行 361
```

**看图要点**：新增走 `addExitInfoLocked` 并做 isolated uid 回映射；合并前必须过 `isFresh` 门禁，否则 pid 复用会把旧事件写进新记录。

**自测问题**：
- Q3-1：`isFresh` 不通过时会发生什么？（直接不更新，行 455-457）
- Q3-2：冻结期间收到同步事务被杀，开发者应看到哪对常量？（`REASON_FREEZER=14` + `SUBREASON_FREEZER_BINDER_TRANSACTION=20`）

---

## Stage 4：线程模型——KillHandler

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java` 行 1607-1655
- **打开 2**：同文件行 866-875（statsd 去抖）、行 104（落盘间隔）

**先看什么（带着问题）**：
1. KillHandler 有哪五类消息？各自对应什么事件？
2. `MSG_PROC_DIED` 和 `MSG_APP_KILL` 分别转到哪个方法？
3. 为什么死亡事件不直接在 AMS 主线程处理？
4. statsd 上报有什么节流？

**答案要点（读完核对）**：
1. 消息常量：`MSG_LMKD_PROC_KILLED=4101`（行 1608）、`MSG_CHILD_PROC_DIED=4102`（行 1609）、`MSG_PROC_DIED=4103`（行 1610）、`MSG_APP_KILL=4104`（行 1611）、`MSG_STATSD_LOG=4105`（行 1612）。
2. `handleMessage`：行 1621-1623 lmkd 事件喂 `mAppExitInfoSourceLmkd.onProcDied`；行 1625-1627 zygote 事件喂 `mAppExitInfoSourceZygote.onProcDied`；行 1629 `MSG_PROC_DIED` → `handleNoteProcessDiedLocked`；行 1637 `MSG_APP_KILL` → `handleNoteAppKillLocked`；行 1645 `MSG_STATSD_LOG` → `performLogToStatsdLocked`。
3. 死亡处理涉及外部源查询、proto 落盘与 statsd 上报，放后台线程避免阻塞 system_server 主线程。
4. `scheduleLogToStatsdLocked`（行 866）按 `APP_EXIT_INFO_STATSD_LOG_DEBOUNCE` 去抖（行 875），`immediate=true` 时先移除已有消息（行 871）；落盘间隔 `APP_EXIT_INFO_PERSIST_INTERVAL = 30 分钟`（行 104）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AET as AppExitInfoTracker
    participant KH as KillHandler
    participant LS as LmkdSource
    participant ZS as ZygoteSource
    AET->>KH: MSG_LMKD_PROC_KILLED 4101 行 1608
    AET->>KH: MSG_CHILD_PROC_DIED 4102 行 1609
    AET->>KH: MSG_PROC_DIED 4103 行 1610
    AET->>KH: MSG_APP_KILL 4104 行 1611
    AET->>KH: MSG_STATSD_LOG 4105 行 1612
    KH->>LS: onProcDied 行 1621-1623
    KH->>ZS: onProcDied 行 1625-1627
    KH->>AET: handleNoteProcessDiedLocked 行 1629
    KH->>AET: handleNoteAppKillLocked 行 1637
    KH->>AET: performLogToStatsdLocked 行 1645
    alt scheduleLogToStatsdLocked immediate 为 true
        AET->>KH: 先移除已有消息 行 871
    end
    AET->>KH: 按 APP_EXIT_INFO_STATSD_LOG_DEBOUNCE 去抖 行 875
    Note over AET: 落盘间隔 APP_EXIT_INFO_PERSIST_INTERVAL 30 分钟 行 104
```

**看图要点**：五类消息在 `KillHandler` 分派，死亡处理放后台线程避免阻塞主线程；statsd 上报有去抖，落盘间隔 30 分钟。

**自测问题**：
- Q4-1：`MSG_CHILD_PROC_DIED` 喂给哪个源？（`mAppExitInfoSourceZygote`，行 1626）
- Q4-2：statsd 上报会每次都发吗？（不会，有去抖，行 871-875）

---

## Stage 5：持久化、回载与查询核心

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java` 行 651-689（回载）、行 721-742（写盘）、行 757-765（调度写盘）、行 526-567（查询）
- **打开 2**：AMS 行 9920（`dumpsys activity exit-info` 的 dump 分发）

**先看什么（带着问题）**：
1. 开机回载失败/文件不可读时怎么处理？
2. 写盘用的文件包装类是什么？
3. 查询快路径和慢路径分别怎么走？
4. 保留上限在哪里体现？

**答案要点（读完核对）**：
1. `loadExistingProcessExitInfo`（行 651）：行 652 文件不可读时直接 `mAppExitInfoLoaded.set(true)` 返回；否则行 659 `AtomicFile` 读 proto；行 689 标记加载完成。
2. `persistProcessExitInfo`（行 721）：行 722 `new AtomicFile(mProcExitInfoFile)`，遍历 `mData` 写 proto；`schedulePersistProcessExitInfo`（行 757）行 764-765 用 `IoThread.getHandler().postDelayed`，`immediately=true` 延迟 0，否则 30 分钟。
3. `getExitInfo`（行 526）：指定包名走快路径行 534-537（`mData.get(packageName, filterUid)` → `getExitInfoLocked`）；未指定包名走慢路径行 538-561，遍历所有包、按时间戳倒序排序（行 552-553）、按 `maxNum` 截断（行 555-560）。
4. 每包保留条数由 container 裁剪（方法级描述，见 `AppExitInfoTracker` 内 `AppExitInfoContainer`），默认上限对应 `config_app_exit_info_history_list_size=16`（配置资源，按方法名/资源名检索即可）。
5. 调试入口：`adb shell dumpsys activity exit-info <包名>` 对应 AMS 行 9920 的 dump 分发。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AET as AppExitInfoTracker
    participant AF as AtomicFile
    participant IO as IoThread
    participant Caller as 调用方
    participant AMS as ActivityManagerService
    AET->>AET: loadExistingProcessExitInfo 行 651
    alt 文件不可读
        AET->>AET: mAppExitInfoLoaded.set true 返回 行 652
    else 文件可读
        AET->>AF: 读 proto 行 659
        AET->>AET: 标记加载完成 行 689
    end
    AET->>IO: postDelayed 行 764-765
    IO->>AET: persistProcessExitInfo 行 721
    AET->>AF: 写 mData 为 proto 行 722
    Caller->>AET: getExitInfo 行 526
    alt 指定包名 行 534-537
        AET->>AET: mData.get 后 getExitInfoLocked 快路径
    else 未指定包名 行 538-561
        AET->>AET: 遍历所有包按时间戳倒序 行 552-553
        AET->>AET: 按 maxNum 截断 行 555-560
    end
    AMS->>AET: dumpsys activity exit-info 行 9920
```

**看图要点**：回载与写盘都走 `AtomicFile`，写盘经 `IoThread` 延迟调度；查询按是否指定包名分快慢两条路径，慢路径按时间戳倒序后按 `maxNum` 截断。

**自测问题**：
- Q5-1：未指定包名查询时结果按什么排序？（时间戳倒序，行 552-553）
- Q5-2：落盘文件被包装成什么类？（`AtomicFile`，行 659/722）

---

## 卡点清单（最容易看漏/看错）

1. **AMS 查询入口是行 9256 不是 9255**；行 9261-9262 明确拒绝 `USER_ALL`/`USER_CURRENT`，别拿伪 userId 直接查。
2. **`scheduleNoteAppKill` 不在 AMS**：定义在 Tracker 行 295/311，调用点在 ProcessList 行 5111/5131。
3. **合并方法有 `isFresh` 门禁**（行 455），pid 复用场景下不写旧状态——这是「为什么我的崩溃被归错类」的第一排查点。
4. **lmkd 优先于 zygote**（行 391-395），且 lmkd 会立即上报 statsd（行 477-478）。
5. **Native 边界**：zygote/lmkd 的数据经 `AppExitInfoExternalSource` 上报，本文只看 AMS 侧 `remove` 消费；`NativeTombstoneManager.collectTombstones` 读 `/data/tombstones`，属独立子系统。
6. **厂商定制提示**：本基线 AMS 在行 429-435 / 771 / 797 有 MTK 的 `AmsExt`、`AnrManager` 注入点；但退出原因记录主链仍在 `AppExitInfoTracker`，不要在厂商扩展里找 REASON 常量。
7. **查询返回的是 `ParceledListSlice`**（AMS 行 9290），应用侧拿到的是 `List<ApplicationExitInfo>`。

---

## 通关标准

- 能讲出主链：进程死亡/主动杀 → `scheduleNoteProcessDied`/`scheduleNoteAppKill` → KillHandler → 多源交叉校验 → 新增/合并 → 内存 `mData` → 30 分钟落盘 → 应用查询。
- 能在源码里指出三个关键分支：lmkd 优先（391-393）、`isFresh` 防御（455）、快/慢查询路径（534 vs 538-561）。
- 能回答全部 10 道自测题，并说清 `REASON_FREEZER` 与 `SUBREASON_FREEZER_BINDER_TRANSACTION` 的跨专题来源。

---

## 回到专题

- 回看设计要点：专题 `## 1. 功能说明与设计理念`（1.4 五个设计点）
- 回看代码剖析：专题 `## 2. 核心代码剖析`（2.1 入口、2.2 交叉校验、2.3 合并、2.4 持久化、2.7 常量全表）
- 回看时序图：专题 `## 3. 执行流程`（3.1 死亡到落盘）
- 回看面试答案：专题 `## 4. 大厂面试题 Top 10`（Q1/Q2/Q5/Q10）
- 回看跨模块衔接：专题 `## 7. 模块关系图与关联模块业务`（7.3 逐模块业务说明）

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
