# 进程冻结压缩与 PhantomProcess · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/11_freezer_phantom/进程冻结压缩与PhantomProcess.md`](../11_freezer_phantom/进程冻结压缩与PhantomProcess.md)（原理、Top10 面试题、模块关系看专题；本文只负责读码路线与提问脚本）
> **前置知识**：知道 `oom_adj` 越大越容易被杀、`CACHED_APP_MIN_ADJ` 是 cached 起点；知道 Binder 同步事务会阻塞调用方；知道 cgroup 可以枚举进程。
> **预计时长**：约 120–150 分钟（5 个 Stage；Stage 4 是面试核心，建议逐行跟一遍）。
> **源码基线**：`源码根目录`（Git Bash 前缀 `/path/to/aosp`）；下列行号均在该基线亲自 Grep/Read 核实。
> **一句话路线**：先分清压缩/冻结/幽灵进程三件事 → 看 adj 触发点 → 走压缩降级 → 走冻结与 Binder 冲突 → 扫 cgroup 看幽灵进程。

**全景时序图**：

```mermaid
sequenceDiagram
    participant OA as OomAdjuster
    participant CAO as CachedAppOptimizer
    participant FH as FreezeHandler
    participant NAT as Native
    participant PPL as PhantomProcessList
    participant PPR as PhantomProcessRecord
    OA->>CAO: onOomAdjustChanged 行 2594
    CAO->>CAO: compactAppFull 行 1242
    CAO->>NAT: JNI 压缩入口 cpp 行 470
    NAT-->>CAO: compactProcess 与 compactProcessProcfs
    OA->>CAO: updateAppFreezeStateLSP 行 3096
    CAO->>CAO: freezeAppAsyncLSP 行 1045
    CAO->>FH: sendMessageDelayed SET_FROZEN_PROCESS_MSG 行 1052-1055
    FH->>CAO: freezeProcess 行 1649
    CAO->>NAT: freezeBinder 行 1689
    NAT-->>CAO: 返回结果
    CAO->>CAO: Process.setProcessFrozen 行 1707
    CAO->>CAO: unfreezeAppInternalLSP 行 1063
    CAO->>NAT: getBinderFreezeInfo 行 1085
    alt SYNC_RECEIVED_WHILE_FROZEN 命中
        CAO->>CAO: app.killLocked 行 1087-1093
    end
    PPL->>PPL: lookForPhantomProcessesLocked 行 136
    PPL->>PPL: trimPhantomProcessesIfNecessary 行 423
    alt 超过 MAX_PHANTOM_PROCESSES 行 431
        PPL->>PPR: killLocked 行 109
    end
```

**看图要点**：压缩与冻结是 `OomAdjuster` 触发、`CachedAppOptimizer` 执行的两段；幽灵进程是完全独立的另一条线，靠 cgroup 扫描补账，不经过 `ProcessRecord` 状态机。

---

## Stage 1：地基——动作常量、默认值与冲突位

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\CachedAppOptimizer.java` 行 99-108、114-117、134、172-176
- **打开 2**：同文件行 681、768、815-827、1000-1003

**先看什么（带着问题）**：
1. 压缩动作有哪几档？`FULL` 是什么意思？
2. 冻结默认开启吗？去抖默认值到底是多少？
3. 三个 Binder 冻结信息位分别代表什么？
4. `enableFreezer` 为什么用引用计数？`isFreezerSupported` 怎么确认内核支持？

**答案要点（读完核对）**：
1. 动作枚举：`COMPACT_ACTION_NONE=0`（行 99）、`FILE=1`（行 100）、`ANON=2`（行 101）、`FULL=3`（行 102）；另有 flag 位 `FILE_FLAG=1` / `ANON_FLAG=2`（行 107-108）。
2. 默认值：`DEFAULT_USE_FREEZER = true`（行 114）、`DEFAULT_COMPACT_ACTION_2 = FULL`（行 115）、`DEFAULT_COMPACT_ACTION_1 = FILE`（行 116）、`DEFAULT_COMPACT_THROTTLE_1 = 5_000`（行 117）。
3. **去抖默认值 `DEFAULT_FREEZER_DEBOUNCE_TIMEOUT = 600_000L`（行 134），即 10 分钟，不是 600ms**；运行时值在 `mFreezerDebounceTimeout`（行 328），由 DeviceConfig 更新（行 1000-1003）。
4. 冲突位：`SYNC_RECEIVED_WHILE_FROZEN = 1`（行 172）、`ASYNC_RECEIVED_WHILE_FROZEN = 2`（行 173）、`TXNS_PENDING_WHILE_FROZEN = 4`（行 176）。
5. `enableFreezer`（行 681）用引用计数管理开关，避免多使用者互相覆盖；`isFreezerSupported`（行 768）确认内核 freezer 支持；配置更新时行 815-827 会重新 `enableFreezer(true/false)`。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant CAO as CachedAppOptimizer
    participant DC as DeviceConfig
    participant KER as Kernel
    CAO->>CAO: 定义动作枚举 FILE ANON FULL 行 99-102
    Note over CAO: DEFAULT_FREEZER_DEBOUNCE_TIMEOUT 600000 毫秒 行 134
    CAO->>CAO: enableFreezer 引用计数 行 681
    CAO->>KER: isFreezerSupported 确认内核支持 行 768
    KER-->>CAO: 返回内核 freezer 支持结果
    DC->>CAO: 更新 mFreezerDebounceTimeout 行 1000-1003
    CAO->>CAO: 配置更新时重新 enableFreezer 行 815-827
    Note over CAO: 冲突位 SYNC 1 ASYNC 2 TXNS_PENDING 4 行 172-176
```

**看图要点**：去抖默认值是 600000ms 即 10 分钟；`enableFreezer` 用引用计数防多使用者互相覆盖，冲突位是三个互不相同的标志位。

**自测问题**：
- Q1-1：冻结默认去抖是多久？（600000ms = 10 分钟）
- Q1-2：冻结期间收到同步 Binder 事务对应哪个位？（`SYNC_RECEIVED_WHILE_FROZEN = 1`）

---

## Stage 2：触发点——谁让冻结/压缩动起来

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\OomAdjuster.java` 行 2594、2604、2608、2735、3096-3120
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\CachedAppOptimizer.java` 行 1226-1244

**先看什么（带着问题）**：
1. `onOomAdjustChanged` 定义在哪个文件？OomAdjuster 怎么调用它？
2. 什么 adj 区间做部分压缩、什么区间做完整压缩？
3. 冻结条件用的是 `curAdj` 还是 `setAdj`？解冻条件呢？
4. 有哪些豁免条件会跳过冻结？

**答案要点（读完核对）**：
1. **`onOomAdjustChanged` 定义在 `CachedAppOptimizer.java` 行 1226**（不是 OomAdjuster）；OomAdjuster 在行 2594 调用 `mCachedAppOptimizer.onOomAdjustChanged(setAdj, curAdj, app)`，行 2604/2608 另有 persistent/bfgs 压缩入口。
2. `CachedAppOptimizer.onOomAdjustChanged`：行 1229-1232 进程离开 cached 时取消正在进行的压缩；行 1234-1237 从可感知降到 `PREVIOUS_APP_ADJ`/`HOME_APP_ADJ` 做 `compactAppSome(app, false)`；行 1238-1242 从非 cached 进入 `[CACHED_APP_MIN_ADJ, CACHED_APP_MAX_ADJ]` 做 `compactAppFull(app, false)`。**注意这两个方法有 `boolean force` 参数**（定义在行 516/549）。
3. `updateAppFreezeStateLSP`（OomAdjuster 行 3096）：行 3097 未启用 freezer 直接 return；行 3101 `isFreezeExempt` 跳过；行 3107-3109 已冻结且 `shouldNotFreeze` 立即解冻；行 3114-3116 **`curAdj >= CACHED_APP_MIN_ADJ`** 且未冻结时 `freezeAppAsyncLSP`；行 3117-3118 用 **`setAdj < CACHED_APP_MIN_ADJ`** 解冻。冻结看 cur、解冻看 set，别记反。
4. 行 2735 是 `updateAppFreezeStateLSP(app)` 的调用点，说明冻结决策随 adj 更新一起走。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant OA as OomAdjuster
    participant CAO as CachedAppOptimizer
    OA->>CAO: onOomAdjustChanged setAdj curAdj app 行 2594
    alt 进程离开 cached
        CAO->>CAO: 取消正在进行的压缩 行 1229-1232
    end
    alt 可感知降到 PREVIOUS_APP_ADJ 或 HOME_APP_ADJ
        CAO->>CAO: compactAppSome app false 行 1234-1237
    end
    alt 从非 cached 进入 CACHED_APP_MIN_ADJ 到 CACHED_APP_MAX_ADJ
        CAO->>CAO: compactAppFull app false 行 1238-1242
    end
    OA->>OA: updateAppFreezeStateLSP 行 3096
    alt 未启用 freezer
        OA-->>OA: return 行 3097
    end
    OA->>OA: isFreezeExempt 跳过 行 3101
    alt curAdj 大于等于 CACHED_APP_MIN_ADJ 且未冻结 行 3114-3116
        OA->>CAO: freezeAppAsyncLSP 行 2735 调用点
    else setAdj 小于 CACHED_APP_MIN_ADJ 行 3117-3118
        OA->>CAO: 解冻
    end
    Note over OA: 冻结看 curAdj 解冻看 setAdj
```

**看图要点**：`onOomAdjustChanged` 定义在 `CachedAppOptimizer`，OomAdjuster 只是调用方；冻结判定用 `curAdj`、解冻用 `setAdj`，方向别记反。

**自测问题**：
- Q2-1：进入 cached 时做哪种压缩？（`compactAppFull`，行 1242）
- Q2-2：冻结判断用 curAdj 还是 setAdj？（curAdj，行 3114）

---

## Stage 3：压缩路径——从 Java 到 `/proc/pid/reclaim`

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\CachedAppOptimizer.java` 行 516、549、574、614、1249-1281、1296、1546、1587-1588
- **打开 2**：`源码根目录\frameworks\base\services\core\jni\com_android_server_am_CachedAppOptimizer.cpp` 行 262-263、346、410-412、470

**先看什么（带着问题）**：
1. `compactAppSome` / `compactAppFull` 最终把什么动作交给 native？
2. `resolveCompactionAction` 的降级条件是什么？
3. `MemCompactionHandler` 在哪里解析最终动作？
4. native 层压缩走哪两条通道？

**答案要点（读完核对）**：
1. Java 入口：`compactAppSome`（行 516）、`compactAppFull`（行 549）、`compactAppPersistent`（行 574）、`compactAppBfgs`（行 614）；先把请求映射到 `COMPACT_PROCESS_*`，再由 `MemCompactionHandler`（行 1296）在行 1546 调 `resolveCompactionAction`，行 1587-1588 按 FULL/ANON 选择后续处理。
2. `resolveCompactionAction`（行 1249）：SOME → FILE（行 1253-1254）；FULL/PERSISTENT/BFGS → FULL（行 1257-1260）；其他 → NONE（行 1262-1263）。**降级**：行 1268-1277 若空闲 swap 百分比低于阈值，FULL 降级为 FILE，避免压缩反而加重 IO。
3. native：`compactProcessProcfs`（cpp 行 262）写 `/proc/<pid>/reclaim`（行 263）；另一条通道是 `compactProcess`（cpp 行 346）的 madvise 路径，行 410-412 在 forced 或 `-ENOSYS` 时回退到 procfs；JNI 入口在 cpp 行 470。
4. 边界：本文只描述 Java 侧调用点与 native 接口作用，**不展开 madvise/reclaim 内核实现**。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant CAO as CachedAppOptimizer
    participant MCH as MemCompactionHandler
    participant NAT as Native
    CAO->>MCH: compactAppSome 行 516 与 compactAppFull 行 549
    Note over CAO: compactAppPersistent 行 574 与 compactAppBfgs 行 614
    MCH->>MCH: resolveCompactionAction 行 1546
    alt SOME
        MCH->>MCH: 映射 FILE 行 1253-1254
    else FULL 或 PERSISTENT 或 BFGS
        MCH->>MCH: 映射 FULL 行 1257-1260
    else 其他
        MCH->>MCH: 映射 NONE 行 1262-1263
    end
    alt 空闲 swap 低于阈值 行 1268-1277
        MCH->>MCH: FULL 降级为 FILE
    end
    MCH->>NAT: compactProcess madvise 路径 cpp 行 346
    alt forced 或返回 ENOSYS 行 410-412
        MCH->>NAT: compactProcessProcfs 写 /proc/pid/reclaim cpp 行 262-263
    end
    Note over MCH: JNI 入口 cpp 行 470
```

**看图要点**：动作映射在 `resolveCompactionAction` 完成，swap 不足时 FULL 自动降级成 FILE；native 走 madvise 路径，失败或 forced 时回退到 procfs 的 reclaim。

**自测问题**：
- Q3-1：swap 不足时 FULL 会降级成什么？（FILE，行 1268-1271）
- Q3-2：native 压缩的两条通道是什么？（madvise 与 `/proc/pid/reclaim`）

---

## Stage 4：冻结与解冻——Binder 冲突是核心

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\CachedAppOptimizer.java` 行 1045-1060（`freezeAppAsyncLSP`）、行 1614（FreezeHandler 类）、行 1649-1754（`freezeProcess`）
- **打开 2**：同文件行 1063-1111（`unfreezeAppInternalLSP`）、行 1162（`unfreezeProcess`）
- **打开 3**：`源码根目录\frameworks\base\services\core\jni\com_android_server_am_CachedAppOptimizer.cpp` 行 475、486、508-512

**先看什么（带着问题）**：
1. 异步冻结如何去抖、如何避免重复消息？
2. 真正冻结前为什么先 `freezeBinder`？失败怎么办？
3. 冻结后为什么要再查一次 `TXNS_PENDING_WHILE_FROZEN`？
4. 解冻时收到同步事务为什么直接杀进程？用到的退出原因码是什么？

**答案要点（读完核对）**：
1. `freezeAppAsyncLSP`（行 1045）：行 1047 `isPendingFreeze()` 跳过重复消息；行 1052-1055 `sendMessageDelayed(SET_FROZEN_PROCESS_MSG, DO_FREEZE, 0, app, mFreezerDebounceTimeout)`；行 1056 置 pending 标记。
2. `freezeProcess`（行 1649）：行 1660-1667 再次检查 `curAdj < CACHED_APP_MIN_ADJ` 或 `shouldNotFreeze` 则跳过；**行 1689 `freezeBinder(pid, true)`**，非 0 则 `rescheduleFreeze(proc, "outstanding txns")`（行 1690）而不是硬冻；异常时行 1697 以 `REASON_FREEZER` + `SUBREASON_FREEZER_BINDER_IOCTL` 杀进程。
3. 行 1707 `Process.setProcessFrozen(pid, uid, true)` 真正冻住调度，行 1710-1711 标记 frozen 并加入 `mFrozenProcesses`；行 1737-1743 post-check 若 `TXNS_PENDING_WHILE_FROZEN` 则解冻并重新调度冻结——这是竞态保护。
4. `unfreezeAppInternalLSP`（行 1063）：行 1066-1073 先撤销 pending 冻结消息；行 1085 取 `getBinderFreezeInfo(pid)`；**行 1087-1093** 若有 `SYNC_RECEIVED_WHILE_FROZEN` 则 `app.killLocked("Sync transaction while in frozen state", REASON_FREEZER, SUBREASON_FREEZER_BINDER_TRANSACTION, true)`；行 1096-1099 对 async 事务只打日志；行 1100-1106 查询异常则以 `SUBREASON_FREEZER_BINDER_IOCTL` 杀进程。
5. JNI 边界：cpp 行 475 `freezeBinder`、行 486 `getBinderFreezeInfo`、行 508-512 `getFreezerCheckPath` 读 `FreezerState` 属性；Binder 驱动内部行为不在本文展开。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant OA as OomAdjuster
    participant CAO as CachedAppOptimizer
    participant FH as FreezeHandler
    participant NAT as Native
    OA->>CAO: freezeAppAsyncLSP 行 1045
    alt isPendingFreeze
        CAO-->>OA: 跳过重复消息 行 1047
    end
    CAO->>FH: sendMessageDelayed SET_FROZEN_PROCESS_MSG 行 1052-1055
    FH->>CAO: freezeProcess 行 1649
    alt curAdj 小于 CACHED_APP_MIN_ADJ 或 shouldNotFreeze
        CAO-->>FH: 跳过 行 1660-1667
    end
    CAO->>NAT: freezeBinder pid true 行 1689
    alt 返回非 0
        CAO->>CAO: rescheduleFreeze outstanding txns 行 1690
    else 异常
        CAO->>CAO: 杀进程 SUBREASON_FREEZER_BINDER_IOCTL 行 1697
    else 成功
        CAO->>CAO: Process.setProcessFrozen 行 1707
        CAO->>CAO: 加入 mFrozenProcesses 行 1710-1711
        alt TXNS_PENDING_WHILE_FROZEN 行 1737-1743
            CAO->>CAO: 解冻并重新调度冻结
        end
    end
    Note over CAO: 解冻先撤销消息 行 1066-1073 再 getBinderFreezeInfo 行 1085
```

**看图要点**：`freezeBinder` 返回非 0 时只重新调度冻结而不硬冻，冻结完成后还要 post-check 一次 `TXNS_PENDING_WHILE_FROZEN`；解冻时命中 `SYNC_RECEIVED_WHILE_FROZEN` 会直接 `killLocked`。

**自测问题**：
- Q4-1：冻结前 `freezeBinder` 返回非 0 会怎样？（重新调度冻结，不立即冻进程）
- Q4-2：解冻时杀进程用的 SUBREASON 是什么？（`SUBREASON_FREEZER_BINDER_TRANSACTION`；ioctl 异常则是 `..._IOCTL`）

---

## Stage 5：PhantomProcess——扫描 cgroup 与超限裁剪

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\PhantomProcessList.java` 行 57、115-125、136-170、220、277、423-461、472、496、539-561
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\PhantomProcessRecord.java` 行 47、81、90、109、124-135、151、159
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerConstants.java` 行 184、247、791、1648-1651

**先看什么（带着问题）**：
1. 幽灵进程和普通 `ProcessRecord` 的本质区别是什么？
2. cgroup v1/v2 路径怎么拼？扫描入口在哪？
3. 上限常量定义在哪里？默认值多少？
4. 裁剪时按什么排序？杀谁？

**答案要点（读完核对）**：
1. `PhantomProcessList`（行 57）扫描 App fork 出的、AMS 没有 `ProcessRecord` 的子进程；`PhantomProcessRecord`（行 47）在构造时以 `NATIVE_ADJ` 记账（行 81），并通过 `Process.openPidFd(pid, 0)`（行 90）持有 pid fd。
2. cgroup 路径：`CGROUP_V1=0` / `CGROUP_V2=1` 是**整型版本标识**（行 115-116），字符串前缀数组在行 117-119（`/acct/uid_`、`/sys/fs/cgroup/uid_`），另有 `/pid_`（行 121）与 `/cgroup.procs`（行 122）；`getCgroupFilePath` 在行 220。
3. 扫描入口 `lookForPhantomProcessesLocked`（行 136）遍历 `mPidsSelfLocked`，逐进程调用重载（行 152）；`appZygote` 进程跳过（行 153-156）。
4. `trimPhantomProcessesIfNecessary`（行 423）：受 `mSystemReady` 与 feature flag 控制（行 424-427）；上限 `mService.mConstants.MAX_PHANTOM_PROCESSES`（行 431），常量定义在 `ActivityManagerConstants` 行 791、默认 32（行 184），可通过 DeviceConfig `max_phantom_processes`（行 247、1648-1651）改。按父进程 `curAdj` 排序（行 436-455），adj 大者先被杀（行 457-460）。
5. `PhantomProcessRecord.killLocked`（行 109）带 `mProcKillTimer`（行 124-135）超时兜底；`updateAdjLocked`（行 151）读 `/proc/<pid>/oom_score_adj`；`onProcDied`（行 159）负责收割。
6. `updateProcessCpuStatesLocked`（行 539）会重新扫描（行 545）并 `pruneStaleProcessesLocked`（行 561）；`onAppDied`（行 277）处理父进程死亡。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant PPL as PhantomProcessList
    participant PPR as PhantomProcessRecord
    participant C as ActivityManagerConstants
    PPL->>PPL: lookForPhantomProcessesLocked 行 136
    PPL->>PPL: 遍历 mPidsSelfLocked 逐进程重载 行 152
    alt appZygote 进程 行 153-156
        PPL->>PPL: 跳过
    end
    PPR->>PPR: 构造以 NATIVE_ADJ 记账 行 81
    PPR->>PPR: Process.openPidFd 行 90
    PPL->>PPL: trimPhantomProcessesIfNecessary 行 423
    PPL->>C: 读 MAX_PHANTOM_PROCESSES 行 431
    alt 超过上限 行 431
        PPL->>PPL: 按父进程 curAdj 排序 行 436-455
        PPL->>PPR: killLocked 行 109 与 mProcKillTimer 行 124-135
    end
    PPR->>PPR: updateAdjLocked 读 oom_score_adj 行 151
    PPR->>PPL: onProcDied 收割 行 159
    PPL->>PPL: updateProcessCpuStatesLocked 重新扫描 行 539-545
    Note over C: 默认 32 行 184 可 DeviceConfig max_phantom_processes 修改 行 247
```

**看图要点**：幽灵进程靠 cgroup 扫描补账，上限 32 来自 `ActivityManagerConstants`；裁剪按父进程 `curAdj` 排序，adj 大的先杀。

**自测问题**：
- Q5-1：`MAX_PHANTOM_PROCESSES` 默认值是多少、定义在哪？（32，ActivityManagerConstants 行 184）
- Q5-2：裁剪时优先杀掉哪类幽灵进程？（父进程 curAdj 最大的）

---

## 卡点清单（最容易看漏/看错）

1. **去抖值是 600000ms 不是 600ms**：`DEFAULT_FREEZER_DEBOUNCE_TIMEOUT = 600_000L`（行 134）。专题 8.1 里的「600ms」是笔误，按源码纠正。
2. **方法归属别找错**：`onOomAdjustChanged` 在 `CachedAppOptimizer`（行 1226），OomAdjuster 只是调用方（行 2594）；`compactAppSome/Full` 都带 `boolean force` 参数。
3. **冻结看 curAdj、解冻看 setAdj**：OomAdjuster 行 3114 vs 行 3117。
4. **杀进程方法是 `app.killLocked`**（行 1090 等），不是 `app.kill`。
5. **常量位置**：`MAX_PHANTOM_PROCESSES` 在 `ActivityManagerConstants`（行 791/184），`PhantomProcessList` 行 431 只是使用点；`CGROUP_V1/V2` 是 int 不是字符串。
6. **本基线有厂商冻结白名单**：`OomAdjuster.java` 行 1498-1504 有 `//Tony ... vendor freeze whitelist`，通过 `mVendorConfig.isFreezeWhitelisted(app.processName)`（行 1501）把指定包设为 `shouldNotFreeze`，即使退到 cached 也不冻；对应 config 类在 AMS 行 427 导入。对比 AOSP 时这块是差异点。
7. **Native 边界**：`/proc/pid/reclaim`、`IPCThreadState::freeze`、`getProcessFreezeInfo`、内核 freezer cgroup 只讲调用点与语义，不猜实现。
8. **两条独立路径**：压缩/冻结针对 AMS 已知的 `ProcessRecord`；幽灵进程靠 cgroup 扫描补账，别把它们当成同一套状态机。

---

## 通关标准

- 能讲出主链：adj 变化 → `onOomAdjustChanged` 压缩（`FULL` 可降级 `FILE`）→ `updateAppFreezeStateLSP` → `freezeAppAsyncLSP` 去抖 → `freezeBinder` + `setProcessFrozen` → 解冻冲突检查；另一条线是 cgroup 扫描 → 排序 → 超限裁剪。
- 能在源码里指出三个关键分支：压缩降级（1268-1271）、冻结 post-check 重新调度（1737-1743）、解冻同步事务杀进程（1087-1093）。
- 能回答全部 10 道自测题，并解释「冻结不等于杀进程」「幽灵进程不是恶意进程的同义词」。

---

## 回到专题

- 回看设计要点：专题 `## 1. 功能说明与设计理念`（1.4 五个设计点）
- 回看代码剖析：专题 `## 2. 核心代码剖析`（2.2 压缩降级、2.4 冻结调度、2.5 Binder 冲突、2.7 Phantom 扫描）
- 回看时序图：专题 `## 3. 执行流程`（3.1 触发、3.2 冲突状态图）
- 回看面试答案：专题 `## 4. 大厂面试题 Top 10`（Q1/Q2/Q3/Q6/Q7）
- 回看易错点：专题 `## 8. 教学专家补充`（8.1 易错点，去抖时长以本文为准）

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
