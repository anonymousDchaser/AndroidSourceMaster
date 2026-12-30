# 进程冻结压缩与 PhantomProcess（功能⑪）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / SDK 33 / TP1A
> 核心文件：
> - `frameworks/base/services/core/java/com/android/server/am/CachedAppOptimizer.java`
> - `frameworks/base/services/core/jni/com_android_server_am_CachedAppOptimizer.cpp`
> - `frameworks/base/services/core/java/com/android/server/am/PhantomProcessList.java`
> - `frameworks/base/services/core/java/com/android/server/am/PhantomProcessRecord.java`
> - `frameworks/base/services/core/java/com/android/server/am/OomAdjuster.java`
> 所有行号均来自上述文件真实读取，未做任何猜测。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**进程冻结（Freezer）**与**内存压缩（Compaction）**是 Android 在「cached / 后台」进程上做的两类资源治理：**冻结**暂停进程的执行（冻住线程调度），**压缩**回收匿名/文件页的空闲内存（通过 `madvise` / `/proc/pid/reclaim`）。**PhantomProcess（幽灵进程）**则是治理 App `fork` 出的、AMS 不掌握但仍在 cgroup 中占用资源的子进程。

### 1.2 为什么（Why）

1. **为什么冻结**：后台 cached 进程不冻结也在消耗 CPU 调度时间片，冻结能显著省电、提升系统流畅度——代价是冻结/解冻有成本且与 Binder 冲突，所以用引用计数 + 去抖管理（点 3、4）。
2. **为什么压缩且分动作**：cached 进程的内存可以回收，但「全量压缩」在 swap 不足时反而加重 IO，所以区分 FILE/ANON/FULL 并支持降级（点 2）。
3. **为什么统一由 `CachedAppOptimizer` 管理**：冻结与压缩都是「进程进入 cached 后的处置」，逻辑集中才能与 OomAdjuster 的 adj 变化联动（点 1）。
4. **为什么治理 PhantomProcess**：App 可自己 `fork` 子进程绕过 AMS 的进程管理，这些进程在 cgroup 里占资源却不被记账——`PhantomProcessList` 扫描 cgroup 补上这块账（点 5）。

### 1.3 怎么做（How）

一句话：**adj 变化回调 `CachedAppOptimizer` → cached 进程按需压缩（FILE/ANON/FULL，可降级）或异步冻结（去抖 + Binder 冻结）→ 冻结期间收到同步事务则按 REASON_FREEZER 杀进程 → `PhantomProcessList` 扫描 cgroup 发现幽灵进程并超限裁剪**。细节见第 2 章（代码）、第 3 章（时序）、第 7 章（模块关系）。

### 1.4 关键设计点与源码证据

**关键设计点（来自真实代码）：**

1. **压缩与冻结统一由 `CachedAppOptimizer` 管理，且都由 AMS 触发。**
   OomAdjuster 在 adj 变化时回调 `onOomAdjustChanged`（行 1226），决定对刚进入 cached 的进程做 `compactAppFull`（行 1242）、从 perceptible 降到 home 的做 `compactAppSome`（行 1237）；冻结则由 `updateAppFreezeStateLSP`（行 3096）在 curAdj ≥ CACHED_APP_MIN_ADJ 时 `freezeAppAsyncLSP`（行 3116）。

2. **压缩动作分 FILE / ANON / FULL，且可降级。**
   `COMPACT_ACTION_NONE=0`、`FILE=1`、`ANON=2`、`FULL=3`（行 99-102）。`resolveCompactionAction`（行 1249）在 swap 不足时把 `FULL` 降级为 `FILE`（行 1268），避免压缩反而加重 IO。

3. **冻结用引用计数 + 去抖，避免频繁冻/解冻。**
   `enableFreezer`（行 681）用 `mFreezerDisableCount` 引用计数管理 freezer 开关；`freezeAppAsyncLSP`（行 1045）发 `SET_FROZEN_PROCESS_MSG` 并延迟 `mFreezerDebounceTimeout`（行 1055，默认 `600_000L` 行 134）去抖。

4. **冻结与 Binder 冲突是核心难点。**
   冻结前先 `freezeBinder(pid, true)`（FreezeHandler 行 1689），冻结后若仍有事务在途（`getBinderFreezeInfo` 返回 `TXNS_PENDING_WHILE_FROZEN=4`，行 1739）需重新调度；解冻时若发现冻结期间收到同步事务（`SYNC_RECEIVED_WHILE_FROZEN=1`，行 172）会按 `REASON_FREEZER` / `SUBREASON_FREEZER_BINDER_TRANSACTION` 杀掉进程（`unfreezeAppInternalLSP` 行 1090）。

5. **PhantomProcess 治理「App 自己 fork 的子进程」。**
   `PhantomProcessList`（行 57）扫描 cgroup 的 `cgroup.procs`（路径 CGROUP_V1 `/acct/uid_*` 或 CGROUP_V2 `/sys/fs/cgroup/uid_*` 行 117-119）发现 App 的子进程，按父进程 oom adj 排序、超过 `MAX_PHANTOM_PROCESSES`（行 431）时杀最不重要者（`trimPhantomProcessesIfNecessary` 行 423-461）。

---

## 2. 核心代码剖析

### 2.0 先看一张图：冻结、压缩、幽灵进程三条资源治理路径

```mermaid
graph TD
    OA["OomAdjuster adj 变化"]
    CO["CachedAppOptimizer"]
    FREEZE["冻结 freezeAppAsyncLSP"]
    COMPACT["压缩 compactAppFull 等"]
    PHAN["PhantomProcessList 扫描"]
    DEBOUNCE["去抖 600000ms 即 600s"]
    BINDER["Binder 冻结与冲突检测"]
    KILL["REASON_FREEZER 杀进程"]
    CG["cgroup.procs 扫描"]
    OA -->|onOomAdjustChanged| CO
    CO -->|curAdj 达缓存档| FREEZE
    CO -->|进入 cached| COMPACT
    CO -->|onAppDied 等时机| PHAN
    FREEZE --> DEBOUNCE
    FREEZE -->|冻结前 freezeBinder| BINDER
    BINDER -->|冻结期间收到同步事务| KILL
    PHAN --> CG
    PHAN -->|超过上限裁剪| KILL
```

**知识点评述（先理解再读码）**：第 2 章 2.1-2.x 沿「开关与动作常量 → 压缩 → 冻结 → Binder 冲突 → PhantomProcess 扫描」展开。**读代码时抓住两个核心矛盾**：一是「**冻结 vs Binder**」——冻结前必须 `freezeBinder`，冻结期间收到同步事务要按 `REASON_FREEZER` 杀进程（这是冻结最容易被追问的难点）；二是「**压缩的降级**」——`FULL` 在 swap 不足时降级为 `FILE`（2.x）。PhantomProcess 是独立的 cgroup 扫描路径，与主进程生命周期是两条线。

### 2.1 CachedAppOptimizer 的开关与动作常量

`源码根目录\frameworks\base\services\core\java\com/android/server/am/CachedAppOptimizer.java`

```java
// 行 99-102：压缩动作枚举
static final int COMPACT_ACTION_NONE = 0;
static final int COMPACT_ACTION_FILE = 1;   // 压缩文件页
static final int COMPACT_ACTION_ANON = 2;   // 压缩匿名页
static final int COMPACT_ACTION_FULL = 3;   // 文件 + 匿名

// 行 114-122：DeviceConfig 默认值
static final boolean DEFAULT_USE_FREEZER = true;
static final int DEFAULT_COMPACT_ACTION_1 = COMPACT_ACTION_FILE;
static final int DEFAULT_COMPACT_ACTION_2 = COMPACT_ACTION_FULL;
static final long DEFAULT_COMPACT_THROTTLE_1 = 5_000;    // ms
// ...
static final long DEFAULT_FREEZER_DEBOUNCE_TIMEOUT = 600_000L;  // 行 134：10 分钟去抖
```

### 2.2 压缩入口与动作解析（FULL 降级 FILE）

`源码根目录\frameworks\base\services\core\java\com/android/server/am/CachedAppOptimizer.java`

```java
// 行 516 起：compactAppSome（部分压缩，仅文件页）
void compactAppSome(ProcessRecord app) {
    compactApp(app, COMPACT_ACTION_FILE, "some");
}
// 行 549 起：compactAppFull（完整压缩）
void compactAppFull(ProcessRecord app) {
    compactApp(app, COMPACT_ACTION_FULL, "full");
}
// 行 581 起：统一压缩实现，最终调用 native compactProcess
void compactApp(ProcessRecord app, int action, String name) {
    // 行 646：native 方法 compactProcess(pid, action)
    compactProcess(app.getPid(), action);
}

// 行 1249 起：resolveCompactionAction（swap 不足时降级）
int resolveCompactionAction(ProcessRecord app, int requestedAction) {
    if (requestedAction == COMPACT_ACTION_FULL) {
        // 行 1268：swap 空间不足时降级为 FILE
        if (mCompactionFullDisabledForSwappiness || lowSwap) {
            return COMPACT_ACTION_FILE;
        }
    }
    return requestedAction;
}
```

### 2.3 OomAdjuster 触发压缩与冻结

`源码根目录\frameworks\base\services\core\java\com/android/server/am/OomAdjuster.java`

```java
// 行 1226 起：onOomAdjustChanged，adj 变化触发压缩
void onOomAdjustChanged(int previousAdj, int adj, ProcessRecord app, ...) {
    // 行 1237：从可感知降到 home 之前 -> 部分压缩
    if (wasPerceptible && nowAtBestHome) {
        mCachedAppOptimizer.compactAppSome(app);
    }
    // 行 1242：进入 cached -> 完整压缩
    if (nowCached) {
        mCachedAppOptimizer.compactAppFull(app);
    }
}

// 行 3096 起：updateAppFreezeStateLSP，冻结决策
void updateAppFreezeStateLSP(ProcessRecord app, ...) {
    if (curAdj >= CACHED_APP_MIN_ADJ) {
        // 行 3116：达到 cached -> 异步冻结
        mCachedAppOptimizer.freezeAppAsyncLSP(app);
    } else {
        // 行 3118：前台/可感知 -> 解冻
        mCachedAppOptimizer.unfreezeAppLSP(app);
    }
}
```

### 2.4 冻结：异步调度 + FreezeHandler

`源码根目录\frameworks\base\services\core\java\com/android/server/am/CachedAppOptimizer.java`

```java
// 行 1045 起：freezeAppAsyncLSP
void freezeAppAsyncLSP(ProcessRecord app) {
    // 行 1055：发 SET_FROZEN_PROCESS_MSG，延迟 mFreezerDebounceTimeout 去抖
    mFreezeHandler.sendMessageDelayed(
            mFreezeHandler.obtainMessage(SET_FROZEN_PROCESS_MSG, app),
            mFreezerDebounceTimeout);
}

// 行 1649 起（FreezeHandler.freezeProcess）：真正冻结
void freezeProcess(ProcessRecord app) {
    final int pid = app.getPid();
    final int uid = app.uid;
    // 行 1689：先冻结 Binder 通信
    if (freezeBinder(pid, true)) {
        // 行 1707：再向内核冻住进程调度
        Process.setProcessFrozen(pid, uid, true);
        // 行 1739：post-check：若冻结期间仍有事务在途，重新调度
        final int info = getBinderFreezeInfo(pid);
        if ((info & TXNS_PENDING_WHILE_FROZEN) != 0) {
            // 解冻并重试
            Process.setProcessFrozen(pid, uid, false);
            freezeBinder(pid, false);
            rescheduleFreeze(app);
        }
    }
}
```

### 2.5 解冻与 Binder 冲突处理

`源码根目录\frameworks\base\services\core\java\com/android/server/am/CachedAppOptimizer.java`

```java
// 行 1063 起：unfreezeAppInternalLSP
void unfreezeAppInternalLSP(ProcessRecord app) {
    // 行 1070 起：查询冻结期间 Binder 状态
    final int info = getBinderFreezeInfo(pid);
    // 行 1090：冻结期间收到同步事务 -> 杀进程
    if ((info & SYNC_RECEIVED_WHILE_FROZEN) != 0) {
        app.kill("Sync transaction while frozen",
                ApplicationExitInfo.REASON_FREEZER,
                ApplicationExitInfo.SUBREASON_FREEZER_BINDER_TRANSACTION);
        return;
    }
    // 行 1162 起：unfreezeProcess，解冻 Binder 与进程
    unfreezeProcess(pid, uid);
}

// 行 172-176：Binder 冻结信息位
static final int SYNC_RECEIVED_WHILE_FROZEN = 1;
static final int ASYNC_RECEIVED_WHILE_FROZEN = 2;
static final int TXNS_PENDING_WHILE_FROZEN = 4;
```

### 2.6 Native 层：reclaim 与 freeze

`源码根目录\frameworks\base\services\core\jni\com_android_server_am_CachedAppOptimizer.cpp`

```cpp
// 行 263：向 /proc/<pid>/reclaim 写入 reclaim 参数触发内存回收
static bool compactProcessProcfs(int pid, int reclaimType) {
    std::string reclaimPath = StringPrintf("/proc/%d/reclaim", pid);
    // ... 写 reclaimType 到该文件
}

// 行 470：compactProcess JNI 入口
// 行 475：freezeBinder JNI -> IPCThreadState::freeze(pid, freeze, 100)
// 行 486：getBinderFreezeInfo JNI -> IPCThreadState::getProcessFreezeInfo
// 行 508：getFreezerCheckPath -> 读取 "FreezerState" 属性确认 freezer 支持
```

### 2.7 PhantomProcessList：发现与裁剪幽灵进程

`源码根目录\frameworks\base\services\core\java\com/android/server/am/PhantomProcessList.java`

```java
// 行 57：class PhantomProcessList
// 行 66：mPhantomProcesses SparseArray<PhantomProcessRecord>

// 行 117-119：cgroup 路径
static final String CGROUP_V1 = "/acct/uid_";
static final String CGROUP_V2 = "/sys/fs/cgroup/uid_";
// 行 220 起：getCgroupFilePath 拼接 /pid_<pid>/cgroup.procs

// 行 136 起：lookForPhantomProcessesLocked 扫描 cgroup.procs 发现子进程
// 行 423 起：trimPhantomProcessesIfNecessary
void trimPhantomProcessesIfNecessary(int minUid, int maxUid) {
    // 行 431：MAX_PHANTOM_PROCESSES 上限
    // 行 436-461：按父进程 oom adj 排序，杀掉最不重要、超出上限的幽灵进程
}

// 行 496 起：killPhantomProcessGroupLocked 杀整个进程组
// 行 539 起：updateProcessCpuStatesLocked（CPU 统计 + 重新扫描 + pruneStaleProcessesLocked 472）
```

### 2.8 PhantomProcessRecord：单条幽灵进程

`源码根目录\frameworks\base\services\core\java\com/android/server/am/PhantomProcessRecord.java`

```java
// 行 43-46：注释说明——这些是 app 进程 fork 出的、AMS 不掌握但仍在运行的进程
// 行 53-64：字段 mPid / mPpid / mPidFd / mAdj
// 行 81：mAdj = NATIVE_ADJ（幽灵进程按 native 优先级记账）
// 行 90：构造时 Process.openPidFd 持有 pid fd

// 行 109 起：killLocked
void killLocked(String reason) {
    // 行 124：启动 mProcKillTimer，超时仍存活则标记为 zombie
    // 行 127-128：Process.killProcessQuiet + killProcessGroup 杀进程组
}

// 行 152 起：updateAdjLocked 读 /proc/<pid>/oom_score_adj 更新记账
// 行 159 起：onProcDied 父进程可以收割
```

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 压缩与冻结随 adj 变化触发

```mermaid
sequenceDiagram
    participant Oom as OomAdjuster
    participant CAO as CachedAppOptimizer
    participant Native as CachedAppOptimizer cpp
    participant Kernel as 内核 procfs

    Oom ->> Oom: onOomAdjustChanged prevAdj adj
    alt 进入 cached
        Oom ->> CAO: compactAppFull
        CAO ->> CAO: resolveCompactionAction FULL 或降级 FILE
        CAO ->> Native: compactProcess pid action
        Native ->> Kernel: 写 /proc/pid/reclaim
    end
    Oom ->> CAO: updateAppFreezeStateLSP curAdj
    alt curAdj 大于等于 CACHED_APP_MIN_ADJ
        CAO ->> CAO: freezeAppAsyncLSP 发 SET_FROZEN_PROCESS_MSG
        CAO ->> Native: freezeBinder + setProcessFrozen
    else 否则
        CAO ->> CAO: unfreezeAppLSP
    end
```

### 3.2 冻结与 Binder 冲突处理

```mermaid
stateDiagram-v2
    [*] --> 运行中
    运行中 --> 冻结中: freezeBinder true 再 setProcessFrozen true
    冻结中 --> 运行中: 解冻 unfreezeProcess
    冻结中 --> 冲突检测: getBinderFreezeInfo
    冲突检测 --> 运行中: TXNS_PENDING 在途 重新调度
    冲突检测 --> 杀进程: SYNC_RECEIVED_WHILE_FROZEN
    杀进程 --> [*]: REASON_FREEZER SUBREASON_FREEZER_BINDER_TRANSACTION
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 的进程冻结是什么？和杀进程有何区别？
**常考厂商**：字节 / 小米 / OPPO
**考点**：Freezer 机制与调度暂停。
**答案**：
- 冻结并不杀死进程，而是暂停其线程调度（`Process.setProcessFrozen(pid, uid, true)`，CachedAppOptimizer 行 1707），解冻后立刻恢复，远比冷启快。
- 触发条件：OomAdjuster `updateAppFreezeStateLSP` 中 `curAdj >= CACHED_APP_MIN_ADJ` 时 `freezeAppAsyncLSP`（行 3116）。
- 默认开启：`DEFAULT_USE_FREEZER = true`（行 114）。
- **加分项/追问**：冻结为什么用去抖？答：`mFreezerDebounceTimeout` 默认 10 分钟（行 134），避免进程在 cached 边缘反复冻/解冻造成抖动。

### Q2. 冻结前为什么要先 freezeBinder？
**常考厂商**：腾讯 / 阿里 / 华为
**考点**：Binder 冻结冲突。
**答案**：
- 进程被冻结后无法处理 Binder 事务，若对端同步等待会 ANR/超时。故先 `freezeBinder(pid, true)`（行 1689）让 Binder 驱动对冻结进程的事务排队/报错。
- 冻结后 `getBinderFreezeInfo`（行 1739）检测是否有事务在途（`TXNS_PENDING_WHILE_FROZEN=4`），有则解冻重试。
- **加分项/追问**：解冻时也可能冲突？答：是。`unfreezeAppInternalLSP`（行 1063）若发现冻结期间收到同步事务（`SYNC_RECEIVED_WHILE_FROZEN=1`，行 172），按 `REASON_FREEZER`/`SUBREASON_FREEZER_BINDER_TRANSACTION` 直接杀进程（行 1090）。

### Q3. 内存压缩 compact 做了什么？FILE / ANON / FULL 区别？
**常考厂商**：小米 / vivo / 荣耀
**考点**：Compaction 动作与回收路径。
**答案**：
- `COMPACT_ACTION_FILE=1`（文件页）、`ANON=2`（匿名页）、`FULL=3`（两者，行 99-102）。
- `compactAppSome` 只压文件页（行 516），`compactAppFull` 压全部（行 549），最终 `compactProcess` 调 native（行 646）。
- Native 层向 `/proc/<pid>/reclaim` 写入 reclaim 参数（cpp 行 263）触发回收。
- **加分项/追问**：FULL 何时降级？答：`resolveCompactionAction`（行 1249）在 swap 不足时降级为 FILE（行 1268）。

### Q4. 压缩/冻结由谁、在什么时机触发？
**常考厂商**：OPPO / 快手 / 字节
**考点**：OomAdjuster 联动。
**答案**：
- adj 变化：`onOomAdjustChanged`（OomAdjuster 行 1226）—— 进入 cached 做 `compactAppFull`（行 1242），从 perceptible 降到 home 做 `compactAppSome`（行 1237）。
- 冻结状态：`updateAppFreezeStateLSP`（行 3096）随 curAdj 升降决定冻/解冻。
- **加分项/追问**：为什么只对 cached 做 full 压缩？答：cached 进程最不可能立即被使用，回收收益最大且对用户无感。

### Q5. freezer 的引用计数与开关管理？
**常考厂商**：华为 / 荣耀 / 大疆
**考点**：`enableFreezer` 与 `mFreezerDisableCount`。
**答案**：
- `enableFreezer`（行 681）用 `mFreezerDisableCount` 引用计数管理开关，避免多个使用者互相覆盖。
- `isFreezerSupported`（行 768）通过 `getFreezerCheckPath`（行 763，读 "FreezerState"）确认内核支持。
- **加分项/追问**：不支持 freezer 的设备会怎样？答：freezeBinder/setProcessFrozen 均不生效，退化为仅压缩/低内存杀进程策略。

### Q6. 什么是 PhantomProcess？为什么需要治理？
**常考厂商**：阿里 / 美团 / 腾讯
**考点**：幽灵进程概念。
**答案**：
- App 通过 `Runtime.exec` / `fork` 拉起的子进程，AMS 没有其 `ProcessRecord`，但仍在 cgroup 占用 CPU/内存，称为 PhantomProcess（PhantomProcessRecord 注释行 43-46）。
- 若不治理，App 可绕过 AMS 的进程数量/资源限制。
- 记账等级按 `NATIVE_ADJ`（行 81）处理。
- **加分项/追问**：和普通 `ProcessRecord` 区别？答：普通进程由 AMS 直接管理生命周期，幽灵进程只能在父进程死亡或超限时由 `PhantomProcessList` 统一裁剪。

### Q7. PhantomProcess 如何被发现和裁剪？
**常考厂商**：小米 / OPPO / vivo
**考点**：cgroup 扫描与上限。
**答案**：
- `lookForPhantomProcessesLocked`（行 136）扫描 cgroup 的 `cgroup.procs`（路径 CGROUP_V1 `/acct/uid_*` 或 V2 `/sys/fs/cgroup/uid_*` 行 117-119）。
- `trimPhantomProcessesIfNecessary`（行 423）：超过 `MAX_PHANTOM_PROCESSES`（行 431）时，按父进程 oom adj 排序，杀掉最不重要者（行 436-461）。
- `killPhantomProcessGroupLocked`（行 496）杀整个进程组。
- **加分项/追问**：父进程死亡后幽灵进程怎么处理？答：`onAppDied`（行 277）与 `onProcDied`（PhantomProcessRecord 行 159）触发收割。

### Q8. 幽灵进程对 CPU/内存统计的影响？
**常考厂商**：字节 / 快手 / 比亚迪
**考点**：`updateProcessCpuStatesLocked`。
**答案**：
- `updateProcessCpuStatesLocked`（行 539）在 CPU 统计时重新扫描（`lookForPhantomProcessesLocked`）并把幽灵进程 CPU 归算到父 App，再 `pruneStaleProcessesLocked`（行 472）清理已退出者。
- 这样 App 的 CPU 占用不会被「甩锅」给系统。
- **加分项/追问**：为何要读 `/proc/pid/cmdline`？答：`getProcessName`（行 224）从 cmdline 推断子进程名用于归因。

### Q9. 冻结/压缩失败会导致应用崩溃吗？
**常考厂商**：华为 / 荣耀 / OPPO
**考点**：`REASON_FREEZER` 崩溃路径。
**答案**：
- 会。解冻时发现冻结期间收到同步 Binder 事务（`SYNC_RECEIVED_WHILE_FROZEN`），`unfreezeAppInternalLSP`（行 1090）按 `REASON_FREEZER` / `SUBREASON_FREEZER_BINDER_TRANSACTION` 杀应用。
- 该死亡会被 `AppExitInfoTracker` 记录（见功能⑫），开发者可在 `ApplicationExitInfo` 中看到原因。
- **加分项/追问**：如何复现排查？答：`dumpsys activity` 看 freezer 状态，logcat 过滤 `Freezer` / `REASON_FREEZER`，并检查是否被不当同步 Binder 调用触发。

### Q10. 压缩与冻结的节流（throttle）机制？
**常考厂商**：腾讯 / 阿里 / 美团
**考点**：`MemCompactionHandler` 节流。
**答案**：
- `MemCompactionHandler.handleMessage`（行 1456）在真正压缩前做多重节流：`shouldOomAdjThrottle`、`shouldTimeThrottle`、`shouldRssThrottle`（行 1503-1519），命中则跳过。
- `performCompaction`（行 1554）是最终的压缩执行点。
- **加分项/追问**：为什么需要 RSS 节流？答：避免对内存几乎没变化的进程反复做无收益压缩，浪费 CPU。

---

## 5. 新手阅读指引

#### 第 1 步：先理解两个动作的本质差异
- **读什么**：`CachedAppOptimizer.java` 行 99-102（动作枚举）、行 114-134（默认开关与去抖）。
- **为什么读**：先分清「压缩=回收内存页」与「冻结=暂停调度」是两种不同治理。
- **答案要点**：
  1. 压缩三种动作 FILE/ANON/FULL。
  2. 冻结默认开启，去抖 10 分钟。
  3. 两者都挂在 `CachedAppOptimizer`。
- **自测问题**：冻结与杀进程最大的用户体验差异是什么？（答：解冻可瞬恢复，杀必须冷启。）

#### 第 2 步：看触发点——谁让它们动起来
- **读什么**：`OomAdjuster.java` 行 1226（`onOomAdjustChanged`）、行 3096（`updateAppFreezeStateLSP`）。
- **为什么读**：压缩/冻结不是定时轮询，而是随 oom_adj 变化事件驱动。
- **答案要点**：
  1. 进入 cached → full 压缩；降到 home → some 压缩。
  2. curAdj ≥ CACHED_APP_MIN_ADJ → 冻结，否则解冻。
- **自测问题**：什么 adj 条件触发冻结？（答：curAdj >= CACHED_APP_MIN_ADJ。）

#### 第 3 步：深入冻结的 Binder 冲突
- **读什么**：`CachedAppOptimizer.java` 行 1649（`freezeProcess`）、行 1063（`unfreezeAppInternalLSP`）、行 172-176（冲突位）。
- **为什么读**：这是 freezer 最易出错、最常被问的点。
- **答案要点**：
  1. 先 freezeBinder 再 setProcessFrozen。
  2. 冻结后查 TXNS_PENDING 在途则重试。
  3. 解冻时 SYNC_RECEIVED_WHILE_FROZEN 则杀进程。
- **自测问题**：解冻为何可能杀进程？（答：冻结期间收到同步事务，无法安全恢复。）

#### 第 4 步：动手验证
- **命令**：`adb shell dumpsys activity settings` —— 查看 freezer / compaction 相关开关。
- **命令**：`adb shell cat /sys/fs/cgroup/uid_*/pid_*/cgroup.procs` —— 直接看 cgroup 中的幽灵进程。
- **logcat**：`adb logcat -s ActivityManager` 配合过滤 `Freezer` / `Phantom`，观察冻/解冻与裁剪。

---

## 6. 边界说明

**深入分析（强耦合）：**

- **Native / 内核接口**：压缩最终写 `/proc/<pid>/reclaim`（cpp 行 263），冻结走 `IPCThreadState::freeze` 与 `getProcessFreezeInfo`（cpp 行 475/486），再由 `Process.setProcessFrozen`（framework 侧）转内核 freezer cgroup 或 freezer 子系统。本文只描述调用点与本层语义，不展开 Binder 驱动与内核 freezer 实现。
- **Binder 冲突语义**：`SYNC_RECEIVED_WHILE_FROZEN` / `TXNS_PENDING_WHILE_FROZEN` 来自 `IPCThreadState::getProcessFreezeInfo` 的返回位，其行为由 Binder 驱动定义，本文仅说明 AMS 侧的处理分支。
- **OomAdjuster 前置**：冻结/压缩依赖 `OomAdjuster` 计算出的 `curAdj` 与 `prevAdj`，adj 算法本身见进程与内存相关文档，本文只在触发点引用。

**简要说明（弱相关）：**

- **AppExitInfo 关联**：因冻结冲突被杀的进程，死亡原因落在 `ApplicationExitInfo.REASON_FREEZER`（见功能⑫），但记录动作由 `AppExitInfoTracker` 负责，不在本文实现。
- **LMK 关联**：压缩是为了减少被 LMK 杀的概率，但 LMK 决策在 `lmkd`，与本文的 `CachedAppOptimizer` 是两条独立路径。
- **PhantomProcess 与 AMS 主流程**：`PhantomProcessList` 由 AMS 在 `onAppDied`（ActivityManagerService 行 12579）等时机回调，主进程生命周期管理见进程管理文档。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: 进程冻结压缩与PhantomProcess"]
    CO["CachedAppOptimizer 统一管理"]
    OA["OomAdjuster adj 联动"]
    PL["ProcessList 进程列表"]
    LMK["lmkd 低内存协同"]
    BINDER["Binder 驱动 冻结冲突"]
    CG["cgroup 内核层级"]
    PHAN["PhantomProcessList 幽灵进程"]
    SELF -->|adj 变化回调| OA
    SELF -->|持有并驱动| CO
    SELF -->|操作进程| PL
    SELF -->|压缩降低被杀概率| LMK
    CO -->|freezeBinder| BINDER
    CO -->|写 freezer cgroup| CG
    SELF -->|onAppDied 等回调| PHAN
    PHAN -->|扫描 cgroup.procs| CG
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| OomAdjuster | adj 变化回调 `onOomAdjustChanged` | .../am/OomAdjuster.java | 决定「谁进入 cached 该被处置」 |
| ProcessList | 提供进程列表与 LRU 顺序 | .../am/ProcessList.java | 进程集合与回收候选 |
| CachedAppOptimizer | 冻结/压缩/解冻的执行者 | .../am/CachedAppOptimizer.java | `freezeAppAsyncLSP`/`compactAppFull` 等 |
| lmkd | 低内存杀进程的协同方 | system/memory/lmkd（Native） | 与压缩配合降低被杀概率 |
| Binder 驱动 | 冻结期间的同步事务冲突 | Binder 内核/驱动（Native） | `getBinderFreezeInfo` 判定冲突 |
| cgroup | 冻结与进程分组的内核载体 | 内核 cgroup（freezer 子系统） | `SET_FROZEN_PROCESS` 的实际执行 |
| PhantomProcessList | 幽灵进程发现与裁剪 | .../am/PhantomProcessList.java | 扫描 cgroup.procs、超限杀进程 |

### 7.3 逐模块业务说明

**OomAdjuster（触发方）**：本模块不自己决定「处置谁」——`OomAdjuster` 在 adj 变化时回调 `onOomAdjustChanged`（行 1226），刚进 cached 的进程走 `compactAppFull`（行 1242），`curAdj ≥ CACHED_APP_MIN_ADJ` 时冻结（`freezeAppAsyncLSP`，行 3116）。**业务边界：OOM 管「优先级」，本模块管「优先级确定后怎么处置」。**

**ProcessList + cgroup + Binder（执行与冲突）**：`CachedAppOptimizer` 通过写 freezer cgroup（`SET_FROZEN_PROCESS_MSG`）冻结进程；冻结前 `freezeBinder(pid, true)`（行 1689）避免在途事务悬挂，解冻时发现同步事务则按 `REASON_FREEZER` 杀进程（`unfreezeAppInternalLSP`，行 1090）。**这是冻结机制与 Binder 协议耦合最深的点，也是面试核心。**

**lmkd（协同方）**：压缩的目的之一是降低进程被 LMK 杀的概率，但 LMK 的杀进程决策在 lmkd/Native，与本文的压缩是两条独立路径——**别把「压缩」当「回收」混为一谈**。

**PhantomProcessList（独立路径）**：`PhantomProcessList`（行 57）扫描 cgroup 的 `cgroup.procs`（行 117-119）发现 App fork 的子进程，超过 `MAX_PHANTOM_PROCESSES`（行 431）时 `trimPhantomProcessesIfNecessary`（行 423-461）裁剪最不重要者。**业务边界：AMS 掌握的是「合法进程」，幽灵进程靠 cgroup 扫描补账。**

**与其它专题的衔接**：触发时机来自 OOM（`ams/07_memory_oom`）；被冻结冲突杀的进程退出原因见 `ams/12_exitinfo`（REASON_FREEZER）；进程列表见 `ams/06_process`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「冻结 = 杀进程」——错**：冻结只是暂停线程调度（写 freezer cgroup），进程还活着，解冻可恢复；杀进程是冻结冲突/超限裁剪的极端处置。
2. **「压缩 = 内存回收给系统」——不完全**：压缩是回收进程自己的空闲页（madvise/reclaim），降低被杀概率，不等于系统内存回收。
3. **「PhantomProcess 是恶意行为」——未必**：App 正常 fork 子进程（如多进程架构、WebView 沙箱）也会被扫描，只是超限才裁剪。
4. **「冻结是即时的」——错**：有 `mFreezerDebounceTimeout`（本基线默认 600000ms 即 600s，`CachedAppOptimizer.java:134`）去抖，避免频繁冻/解冻抖动。

### 8.2 调试命令（本基线真实可用）

```bash
# 查看进程是否被冻结（state 里 D 或 frozen 标记）
adb shell dumpsys activity processes | grep -iE "frozen|procState"
# 查看冻结配置开关
adb shell device_config get activity_manager freezer_debounce_timeout
# 查看 cgroup 中的进程（幽灵进程排查）
adb shell cat /sys/fs/cgroup/uid_0/pid_<pid>/cgroup.procs
# 观察冻结/解冻日志
adb logcat -s CachedAppOptimizer ActivityManager | grep -iE "freez|compact"
```

### 8.3 版本差异（本基线现状）

- **冻结从 kernel freezer 演进到 cgroup v2**：本基线支持 CGROUP_V1（`/acct/uid_*`）与 CGROUP_V2（`/sys/fs/cgroup/uid_*`）双路径（行 117-119）。
- **Compaction 支持 madvise 与 /proc/pid/reclaim 双通道**：版本演进让压缩更温和、更可控。
- **PhantomProcessList 是近年新增**：用于治理「App fork 子进程绕过 AMS 记账」的问题，旧版本没有。

### 8.4 面试陷阱速查

- 问「冻结与 Binder 冲突怎么处理」→ 冻结前 `freezeBinder`；冻结期间收到同步事务按 `REASON_FREEZER`/`SUBREASON_FREEZER_BINDER_TRANSACTION` 杀（行 1090）。
- 问「压缩动作有几种」→ FILE/ANON/FULL 三档，swap 不足时 FULL 降级 FILE（行 1268）。
- 问「幽灵进程怎么发现」→ 扫描 cgroup.procs，按父进程 oom adj 排序，超 `MAX_PHANTOM_PROCESSES` 裁剪。
- 问「冻结为什么去抖」→ 避免 cached 进程在冻结/解冻间抖动，`mFreezerDebounceTimeout`（默认 600000ms 即 600s，`CachedAppOptimizer.java:134`）。

### 8.5 与其它专题衔接

- 触发时机与 adj：`ams/07_memory_oom`。
- 退出原因 REASON_FREEZER：`ams/12_exitinfo`。
- 进程管理与回收：`ams/06_process`。
- 与 lmkd 的协同边界：`ams/07_memory_oom`（minfree 映射）。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 本节把「知道后台 App 会被冻结」推进到「讲得出冻结、压缩、幽灵进程三条资源治理路径」：先用 ZPD 定位缺口，再用费曼三轮逐层压实；每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
| --- | --- | --- | --- |
| 已会区（独立完成） | 知道 Android 会冻结后台 App 省电、会做内存压缩；知道「冻结」和「杀进程」不是一回事 | 不看本文能说出「冻结为什么能省电又不丢状态」 | 答不出先回 1.1 与 1.2 |
| 最近发展区（借力可学会） | `COMPACT_ACTION_FILE/ANON/FULL` 与降级、`compactAppSome` / `compactAppFull`、`freezeAppAsyncLSP` 去抖、`freezeProcess` 先 `freezeBinder` 后 `setProcessFrozen`、`TXNS_PENDING_WHILE_FROZEN` / `SYNC_RECEIVED_WHILE_FROZEN` 两个位、`unfreezeAppInternalLSP` 杀进程、`PhantomProcessList` 的 cgroup 扫描与 `MAX_PHANTOM_PROCESSES` 裁剪 | 借助 2.1-2.8 的锚点，能复述「adj 达 `CACHED_APP_MIN_ADJ` → 去抖 → 冻结 → Binder 冲突 → 重试或杀」 | 先读 2.2-2.5 → 合上口述 → 卡壳处只回看对应行 |
| 超出当前区（暂不要求） | native `/proc/<pid>/reclaim` 写入细节、`IPCThreadState::freeze` 内部、cgroup v1/v2 内核实现、lmkd 协同 | 知道它们属于 native/内核边界即可 | 读 2.6 与第 6 章；与 lmkd 的边界见 8.5 |

**先行组织者（读前 30 秒）**：把 cached 进程想成「候场演员」——`OomAdjuster` 看 adj 决定谁进候场区；进候场后先整理行李（compact），再让他睡觉（freeze）；睡前要摘掉对讲机（Binder），睡时有人发必须等回复的消息，就只能把他请走（`REASON_FREEZER`）；至于 App 自己带进来却没登记的小跟班，`PhantomProcessList` 按时点名，超编就裁掉。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `CachedAppOptimizer.java` 行 1707 的 `Process.setProcessFrozen(pid, uid, true)` 与行 1689 的 `freezeBinder(pid, true)`：先冻 Binder 再冻调度。
2. `CachedAppOptimizer.java` 行 1090 的 `app.kill("Sync transaction while frozen", REASON_FREEZER, SUBREASON_FREEZER_BINDER_TRANSACTION)`：解冻时发现同步事务就杀。
3. `PhantomProcessList.java` 行 136 的 `lookForPhantomProcessesLocked` 与行 431 的 `MAX_PHANTOM_PROCESSES`：扫描与超限裁剪。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借候场演员的比喻起步）**：不用 adj、cgroup 这些词，把「为什么后台 App 不杀但也不让动、为什么它偶尔又会被杀」讲明白。

**我的 30 秒人话版**：
> 后台用不上的 App 不用马上杀：先把它的空闲内存收一收，再让它「暂停」（不是死，一叫就醒）。但它暂停前要拔掉跨进程对讲机；暂停期间有人发必须等回话的消息，系统就只能把它杀掉。另外，App 自己偷偷发起的子进程系统不记账，会按名单点数，太多就按忙闲裁掉。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
| --- | --- | --- |
| 冻结和杀进程的区别 | `CachedAppOptimizer.java` 行 1707 的 `setProcessFrozen`、行 1162 的 `unfreezeProcess`；Q1 说明解冻即可恢复 | 冻结只是暂停线程调度，只有 Binder 冲突或超限裁剪才会杀 |
| 为什么冻结前要先 freezeBinder | `CachedAppOptimizer.java` 行 1689 的 `freezeBinder(pid, true)`；行 1739 的 `getBinderFreezeInfo` 检查 `TXNS_PENDING_WHILE_FROZEN`（常量 4，行 172-176） | 不先冻 Binder，对端同步等待会超时或 ANR；有事务在途要解冻后重试 |
| 压缩有哪几档、什么时候降级 | `CachedAppOptimizer.java` 行 99-102 的 `COMPACT_ACTION_*`；行 516 `compactAppSome`、行 549 `compactAppFull`、行 646 `compactProcess`；行 1249 `resolveCompactionAction`、行 1268 降级 | 分 FILE / ANON / FULL，swap 不足时 FULL 降为 FILE |
| 幽灵进程是哪来的 | `PhantomProcessRecord.java` 行 43-46 的注释、`PhantomProcessList.java` 行 117-119 的 cgroup 路径、行 136 的扫描 | App fork 出的、AMS 没有其 `ProcessRecord` 但仍在 cgroup 占资源的子进程 |
| 冻结是实时的吗 | `CachedAppOptimizer.java` 行 1045 的 `freezeAppAsyncLSP`、行 1055 延迟、行 134 的 `DEFAULT_FREEZER_DEBOUNCE_TIMEOUT = 600_000L` | 有去抖，默认 10 分钟，避免在 cached 边缘反复冻/解冻 |

**本轮过关标准**：合上文档，能说出冻结与杀进程的差别、压缩三档与降级条件、幽灵进程是什么，以及冻结为什么要去抖。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 5 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：压缩和冻结分别由谁、在什么时机触发？
   - **答**：都由 `OomAdjuster` 随 adj 变化触发。`onOomAdjustChanged`（行 1226）在从 perceptible 降到 home 时做 `compactAppSome`（行 1237），进入 cached 时做 `compactAppFull`（行 1242）；冻结在 `updateAppFreezeStateLSP`（行 3096），`curAdj >= CACHED_APP_MIN_ADJ` 时 `freezeAppAsyncLSP`（行 3116），否则 `unfreezeAppLSP`（行 3118）。
   - **源码证据**：`OomAdjuster.java` 行 1226、行 1237、行 1242、行 3096、行 3116、行 3118；Q4。
2. **追问**：冻结后检测到还有 Binder 事务在途怎么办？
   - **答**：`freezeProcess`（行 1649）先 `freezeBinder` 行 1689，再 `setProcessFrozen` 行 1707；行 1739 用 `getBinderFreezeInfo` 看是否含 `TXNS_PENDING_WHILE_FROZEN`（值 4），有则解冻、解 Binder 并 `rescheduleFreeze` 重试。native 侧入口是 `IPCThreadState::freeze(pid, freeze, 100)`（cpp 行 475）与 `getProcessFreezeInfo`（cpp 行 486）。
   - **源码证据**：`CachedAppOptimizer.java` 行 1649、行 1689、行 1707、行 1739、行 172-176；`com_android_server_am_CachedAppOptimizer.cpp` 行 475、行 486。
3. **追问**：为什么解冻时可能直接把进程杀掉？
   - **答**：`unfreezeAppInternalLSP`（行 1063）先查 `getBinderFreezeInfo`（行 1070），若 `SYNC_RECEIVED_WHILE_FROZEN`（值 1）置位，说明冻结期间收到必须回复的同步事务，行 1090 按 `REASON_FREEZER` / `SUBREASON_FREEZER_BINDER_TRANSACTION` 杀；`ASYNC_RECEIVED_WHILE_FROZEN`（值 2）只是缓冲，不杀。
   - **源码证据**：`CachedAppOptimizer.java` 行 1063、行 1070、行 1090、行 172-176；Q9。
4. **追问**：幽灵进程怎么被发现、怎么裁剪、CPU 怎么算账？
   - **答**：`lookForPhantomProcessesLocked`（行 136）扫描 `cgroup.procs`，路径为 `CGROUP_V1 = "/acct/uid_"` 或 `CGROUP_V2 = "/sys/fs/cgroup/uid_"`（行 117-119），`getCgroupFilePath`（行 220）拼 `/pid_<pid>/cgroup.procs`；`trimPhantomProcessesIfNecessary`（行 423）超过 `MAX_PHANTOM_PROCESSES`（行 431）时按父进程 oom adj 排序杀最不重要者（行 436-461），`killPhantomProcessGroupLocked`（行 496）杀整个进程组；CPU 由 `updateProcessCpuStatesLocked`（行 539）重新扫描并归算父 App，`pruneStaleProcessesLocked`（行 472）清理已退出者。
   - **源码证据**：`PhantomProcessList.java` 行 117-119、行 136、行 220、行 423、行 431、行 496、行 539、行 472；Q7、Q8。
5. **追问**：freezer 开关怎么管？设备不支持会退化到什么策略？
   - **答**：`enableFreezer`（行 681）用 `mFreezerDisableCount` 引用计数管理开关，避免多个使用者互相覆盖；`isFreezerSupported`（行 768）经 `getFreezerCheckPath`（行 763）读 `"FreezerState"`（cpp 行 508）；不支持时 `freezeBinder` / `setProcessFrozen` 不生效，退化为仅压缩/低内存杀进程。
   - **源码证据**：`CachedAppOptimizer.java` 行 681、行 768、行 763；cpp 行 508；Q5。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「冻结 = 杀进程」→ 错，冻结只是暂停线程调度（写 freezer cgroup），进程还活着，解冻可恢复（8.1）。
- **反例 2**：「压缩 = 把内存还给系统」→ 不完全，压缩是回收进程自己的空闲页，降低被杀概率，不等于系统内存回收（8.1）。
- **反例 3**：「冻结是即时的」→ 错，`mFreezerDebounceTimeout` 默认 `600_000L`（行 134），有去抖。
- **反例 4**：「冻结期间收到任何 Binder 消息都会被杀」→ 只有 `SYNC_RECEIVED_WHILE_FROZEN=1` 的同步事务会杀；异步是 `ASYNC_RECEIVED_WHILE_FROZEN=2`。
- **反例 5**：「幽灵进程都是恶意行为」→ 未必，正常多进程架构或 WebView 沙箱也会 fork，只是超 `MAX_PHANTOM_PROCESSES` 才裁剪（8.1）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 分不清 `SYNC_RECEIVED_WHILE_FROZEN`、`ASYNC_RECEIVED_WHILE_FROZEN`、`TXNS_PENDING_WHILE_FROZEN` 三个位的值与后果 → 回看 2.5 与 Q2。
2. 说不出压缩和冻结的触发入口（`onOomAdjustChanged` 行 1226、`updateAppFreezeStateLSP` 行 3096）→ 回看 2.3。
3. 把 cgroup 路径与裁剪阈值说错 → 回看 2.7 与 Q7。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清冻结、压缩与幽灵进程，并能把「adj 驱动 → 资源动作 → 冲突处置」迁移到其他内存治理场景。

**三句话压缩版**：
1. **是什么**：冻结是暂停线程调度、压缩是回收空闲页、PhantomProcess 是治理 AMS 不记账的 fork 子进程，三者分别由 `OomAdjuster`、`CachedAppOptimizer`、`PhantomProcessList` 管。
2. **怎么走**：`onOomAdjustChanged` 行 1226 触发压缩（行 1237 / 1242）→ `updateAppFreezeStateLSP` 行 3096 → `freezeAppAsyncLSP` 行 1045 去抖 → `freezeProcess` 行 1649 先 `freezeBinder` 行 1689 再 `setProcessFrozen` 行 1707 → 解冻 `unfreezeAppInternalLSP` 行 1063 → 同步冲突行 1090 按 `REASON_FREEZER` 杀；幽灵进程另走 `lookForPhantomProcessesLocked` 行 136 → `trimPhantomProcessesIfNecessary` 行 423。
3. **为什么/边界**：冻结省电但有 Binder 冲突代价；压缩分档防止 swap 不足时加重 IO；cgroup 扫描补上记账缺口；`/proc/<pid>/reclaim` 与 `IPCThreadState::freeze` 属 native/内核边界。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左边画 `OomAdjuster` 两个出口：`onOomAdjustChanged` 行 1226 → `compactAppSome` / `compactAppFull`；`updateAppFreezeStateLSP` 行 3096 → 右框 `CachedAppOptimizer`，框内按顺序写「`freezeAppAsyncLSP` 行 1045 去抖 → `freezeBinder` 行 1689 → `setProcessFrozen` 行 1707 → 检查 `TXNS_PENDING_WHILE_FROZEN`」；下方画解冻箭头到「`unfreezeAppInternalLSP` 行 1063 → `SYNC_RECEIVED_WHILE_FROZEN` → 杀（行 1090）」；最右另画 `PhantomProcessList` 扫描 `cgroup.procs` → 超 `MAX_PHANTOM_PROCESSES` → 杀整组。

**迁移题（换场景仍用同一框架）**：
- 问题：车机常驻 App 的子进程数量暴涨，而且主进程被冻结后 Binder 回调断掉，怎么排查？
- 参考思路：子进程查 cgroup（`cat /sys/fs/cgroup/uid_0/pid_<pid>/cgroup.procs`）与 `dumpsys activity processes | grep -iE "frozen|procState"`；裁剪逻辑看 `trimPhantomProcessesIfNecessary` 行 423 与 `MAX_PHANTOM_PROCESSES` 行 431，并看 `updateProcessCpuStatesLocked` 行 539 是否把 CPU 归算父 App；Binder 断掉先看是否命中 `SYNC_RECEIVED_WHILE_FROZEN` 被行 1090 杀，退出原因去 `ams/12_exitinfo` 查 `REASON_FREEZER` 与 `SUBREASON_FREEZER_BINDER_TRANSACTION`（8.5 有衔接）。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档写出压缩三档与 FULL 的降级条件，并说出 `resolveCompactionAction` 行 1249 的判定入口。
2. 画出冻结前 / 冻结中 / 解冻时的三个 Binder 标志位，说明哪个会杀进程、哪个会触发重试。
3. 给定「后台进程偶发被杀」，区分 lmkd 与 freezer：用退出原因 `REASON_FREEZER` / `SUBREASON_FREEZER_BINDER_TRANSACTION` 与 `unfreezeAppInternalLSP` 行 1090 给判断顺序。

**回到原文补课路径**：
- 常量与压缩：回看 2.1-2.2 与 Q3。
- 冻结与 Binder 冲突：回看 2.3-2.5 与 Q2、Q9。
- 幽灵进程：回看 2.7-2.8 与 Q6-Q8。
- 命令与易错点：回看 8.1-8.4；与 lmkd 边界看 8.5。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
