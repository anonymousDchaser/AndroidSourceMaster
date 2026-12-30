# 内存与 OOM 管理（功能 7）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / SDK 33 / TP1A
> 核心文件：
> - `源码根目录\frameworks\base\services\core\java\com\android\server\am\OomAdjuster.java`
> - `源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java`
> - `源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessStateRecord.java`
> - `源码根目录\frameworks\base\services\core\java\com\android\server\am\LmkdConnection.java`
> - `源码根目录\frameworks\base\services\core\java\com\android\server\am\LowMemDetector.java`
> - `源码根目录\frameworks\base\services\core\java\com\android\server\am\CacheOomRanker.java`
> - `源码根目录\frameworks\base\services\core\java\com\android\server\am\AppProfiler.java`
> - `源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerConstants.java`
>
> 一句话摘要：AMS 用 `OomAdjuster` 为每个进程算出 `oom_adj`（杀进程优先级）与 `procState`（进程状态）两套独立值，`oom_adj` 经 lmkd socket 下发内核供 lowmemorykiller 决策；本篇先引官方 `OomAdjuster.md` 设计，再逐层剖析常量、计算、下发与内存压力联动。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

内存与 OOM 管理解决的是「**Android 同时运行几百个进程，内存不够时如何保证核心体验不崩**」的问题。AMS 侧的职责有三个：

- 为每个进程算出一个「可杀性优先级」`oom_adj` 和一个「当前在干什么」的 `procState`（`OomAdjuster.computeOomAdjLSP`，`OomAdjuster.java:1458`）；
- 把 `oom_adj` 经 lmkd 下发给内核（`ProcessList.setOomAdj`，`ProcessList.java:1396`），由内核 lowmemorykiller 在内存紧张时按优先级回收；
- 在内存压力升高时向应用发 `onTrimMemory`（`AppProfiler.updateLowMemStateLSP`，`AppProfiler.java:952`），让应用先主动释放。

一句话：**它管的是「进程的生死优先级」和「内存紧张的预警与联动」**，是 AMS 进程模型（第 6 篇）之上的「资源裁判」。

### 1.2 为什么（Why）

这套设计不是拍脑袋，而是被几个硬约束逼出来的：

1. **内核能力受限 → 必须分档**：OOM killer 只支持 6 个槽位（`ProcessList.java:378` 注释明说 "only supports 6 slots"），而系统里进程状态远多于 6 种，所以必须先算出一个粗粒度档位 `oom_adj` 再映射成 6 档下发给内核。
2. **关注点不同 → 两套值**：「该杀谁」是优先级排序问题（粗、给内核），「能干嘛」是策略问题（细、给后台限制/冻结等框架逻辑用）。合并成一套会让两边的逻辑互相污染，所以 `oom_adj` 与 `procState` 同源不同用（详见第 2.0 节）。
3. **减少抖动 → compute/apply 分离**：批量重算完再一次性下发，且只在 `mCurAdj != mSetAdj` 时写 lmkd socket（`OomAdjuster.java:2613`），避免每次小事件都触发一次跨进程写。
4. **避免无限递归 → 依赖图 + 序列号**：client/server 跨进程依赖可能成环（A 绑 B、B 又绑 A），用全局 `mAdjSeq` 标记已算进程并 `setContainsCycle` 检测（`OomAdjuster.java:1462-1470`）。
5. **稳定优先 → 提前预警而非坐等崩溃**：用内核 PSI（Pressure Stall Information）提前感知内存压力（`LowMemDetector.java:90`），先 `onTrimMemory` 让应用自愿释放，暴力杀进程是最后手段。

### 1.3 怎么做（How）

一句话：**事件驱动 → compute 算两套值 → apply 差异下发 → 内存压力反向联动**。

事件（Activity 启动 / Service 绑定 / Provider 获取等）触发 `updateOomAdjLocked`（`OomAdjuster.java:431`）→ 遍历 LRU 逐个 `computeOomAdjLSP`（`OomAdjuster.java:1458`）→ `applyOomAdjLSP` 仅在有变化时 `setOomAdj` 下发 lmkd（`OomAdjuster.java:2613`）→ 低内存时 `LowMemDetector`（PSI）与 `AppProfiler` 联动下发 `TRIM_MEMORY_*`。细节见第 2 章（算法）、第 3 章（时序）、第 7 章（模块关系）。

### 1.4 设计要点与源码证据

> **官方设计摘要（来自同目录 `OomAdjuster.md`，已通读）**：`OomAdjuster` 的核心职责是调整三类东西——**Process State（进程状态）、Oom Adj score（oom 分值）、Scheduler Group（调度组）**。Android R 起引入 **Process Capabilities**（进程能力位，如能否访问相机/麦克风）。更新时机在「activity 启动 / service 绑定 / provider 获取」等高频场景被调用。计算流程为「找到目标进程 → `computeOomAdjLSP` 计算 → `applyOomAdjLSP` 应用」。curAdj 为中间计算值，初始为 `PROCESS_STATE_CACHED_EMPTY`；R 起优化为「只重算依赖图可达的进程」。cached 进程的 adj 按 bucket 分组（isolated 单独处理）。存在依赖环时用全局 `mAdjSeq` 检测，`setContainsCycle` 标记，最多重试 10 次（实际 2-3 次）。

1. **oom_adj 与 procState 是两套独立机制**
   - `oom_adj`（存于 `ProcessStateRecord.mCurAdj`，`ProcessStateRecord.java:74`）是「该杀谁」的优先级，数值越小越重要，最终写进内核 `/proc/<pid>/oom_score_adj` 供 lowmemorykiller 参考。
   - `procState`（存于 `mCurProcState`，`ProcessStateRecord.java:117`，取值 `ActivityManager.PROCESS_STATE_*`）描述「进程在干什么」，决定后台限制（如后台位置、后台启动）。两者计算同源但用途不同。

2. **adj 常量体系是固定分档**
   `ProcessList` 用一系列 `*_ADJ` 常量定义优先级档位（见第 2.1 节完整表）：`NATIVE_ADJ=-1000` 最稳，`SYSTEM_ADJ=-900`，`FOREGROUND_APP_ADJ=0`，`CACHED_APP_MIN_ADJ=900`、`CACHED_APP_MAX_ADJ=999` 最易被杀。

3. **计算与下发分离（compute / apply）**
   `computeOomAdjLSP` 只算不写；`applyOomAdjLSP` 才真正调用 `ProcessList.setOomAdj`（`OomAdjuster.java:2614`）把 `mCurAdj` 下发给 lmkd。这样可批量重算后一次性应用，减少与内核交互。

4. **依赖图 + 全局序列号避免重复/环**
   `computeOomAdjLSP` 用 `mAdjSeq` 标记已算进程（`OomAdjuster.java:1462`）；client→server 跨进程依赖形成环时用 `setContainsCycle` 标记并加入 `mProcessesInCycle`，最多重试 10 次（行 1462-1473）。

5. **内存压力联动：LowMemDetector + AppProfiler**
   低内存时 `LowMemDetector`（基于 PSI）或 `AppProfiler.updateLowMemStateLSP` 计算 `memFactor`，对前台/缓存进程下发 `TRIM_MEMORY_*`，并可能提升杀进程力度。

6. **缓存进程重排序：CacheOomRanker（默认关闭）**
   `CacheOomRanker` 按 LRU / 使用次数 / RSS 加权对 lru cached apps 重新排序（`CacheOomRanker.java:256`），由 `use_oom_re_ranking` 开关控制（默认 false，`CacheOomRanker.java:40`）。

---

## 2. 核心代码剖析

### 2.0 算法是怎么算出来的（先看图，再读码）

本小节回答三个问题：**一个进程进来走哪条分支得多少 adj**、**怎么算**、**内核怎么用 adj 杀进程**。

#### 2.0.1 分支决策图：进程状态 → adj 档位

```mermaid
flowchart TD
    Start["updateOomAdjLocked 事件触发"] --> Inner["updateOomAdjInnerLSP 遍历 LRU"]
    Inner --> Top{"是否前台 top 应用"}
    Top -->|是| A0["adj=0 top-activity"]
    Top -->|否| Anim{"是否播放远程动画"}
    Anim -->|是| A100["adj=100 running-remote-anim"]
    Anim -->|否| Inst{"是否被 Instrumentation 测试"}
    Inst -->|是| A0b["adj=0 instrumentation"]
    Inst -->|否| Bc{"是否正在收广播"}
    Bc -->|是| A0c["adj=0 broadcast"]
    Bc -->|否| Svc{"是否正在执行 Service 回调"}
    Svc -->|是| A0d["adj=0 exec-service"]
    Svc -->|否| Sleep{"是否休眠中的 top"}
    Sleep -->|是| A0e["adj=0 top-sleeping"]
    Sleep -->|否| Cached["暂定 cachedAdj 即 900-999 档"]
    A0 --> Raise{"后续修正"}
    A100 --> Raise
    A0b --> Raise
    A0c --> Raise
    A0d --> Raise
    A0e --> Raise
    Raise -->|有前台服务| Fg["提升 adj=200 fg-service"]
    Raise -->|按 Activity 可见性| Vis["可见 adj=100 可感知 adj=200"]
    Cached --> Assign["assignCachedAdjIfNecessary 按 LRU 分到 900-999"]
    Fg --> Apply["applyOomAdjLSP 差异下发"]
    Vis --> Apply
    Assign --> Apply
```

#### 2.0.2 分支决策表（什么情况走什么分支，行号已核实）

| 判定顺序 | 进程状态 | adj | procState | setAdjType | 源码位置 OomAdjuster.java |
|---|---|---|---|---|---|
| 1 | 前台 top 应用 | 0 | TOP | top-activity | 行 1583-1592 |
| 2 | 正在播放远程动画 | 100 | TOP | running-remote-anim | 行 1595-1600 |
| 3 | 被 Instrumentation 测试中 | 0 | FOREGROUND_SERVICE | instrumentation | 行 1603-1608 |
| 4 | 正在接收广播 | 0 | RECEIVER | broadcast | 行 1610-1617 |
| 5 | 正在执行 Service 回调 | 0 | SERVICE | exec-service | 行 1619-1625 |
| 6 | 休眠中的 top | 0 | TOP | top-sleeping | 行 1627-1633 |
| 7 | 都不是（暂定空进程） | cachedAdj | CACHED_EMPTY | cch-empty | 行 1635-1644 |
| 8 | 有 Activity 时按可见性修正 | 0/100/200… | 随可见性变化 | 见 Activity 回调 | 行 1655-1666 |
| 9 | 有前台服务时提升 | 200 | FOREGROUND_SERVICE | fg-service | 行 1685-1697 |

> 判定顺序即源码 `if / else if` 顺序：**命中即停**，不会继续往下走；最后两层（8/9）是「初步判定之后」的修正环节。

#### 2.0.3 手工演算示例（把表用起来）

假设同一时刻有 4 个进程需要重算 adj：

| 进程 | 场景 | 命中分支 | 计算结果 |
|---|---|---|---|
| P1 | 用户正在操作 | 分支 1 | adj=0，procState=TOP，schedGroup=TOP_APP |
| P2 | 后台播放音乐（前台服务） | 分支 7 → 分支 9 | 提升 adj=200，procState=FOREGROUND_SERVICE，setAdjType=fg-service |
| P3 | 刚切后台、仍有 Activity | 分支 7 → 行 1655 活动修正 → 分配档 | 按 LRU 位置分到 900-999（较新→900 附近） |
| P4 | 长期不用的空进程 | 分支 7 | cached → LRU 最老 → 999 |

**结论**：内存回收顺序 **P4 最先、P3 其次、P2 再次、P1 最后**——这就是「adj 越大越容易被杀」的具体体现。P2 只因为「用户感知得到」（有前台服务通知）就从 999 档被捞回 200 档，正是设计意图：**保住用户感知得到的东西**。

#### 2.0.4 内核侧怎么用 adj 杀进程（minfree 映射算法）

`LMK_TARGET` 协议把 6 对 `(minfree, adj)` 下发给 lmkd（`ProcessList.java:347`，`onLmkdConnect` 行 1450）。真实数组（`ProcessList.java:384-396` 已核实）：

| 槽位 | adj（mOomAdj） | minfreeLow（KB，低配 <512MB） | minfreeHigh（KB，高配 ~1GB+） |
|---|---|---|---|
| 0 | 0 前台 | 12288 | 73728 |
| 1 | 100 可见 | 18432 | 92160 |
| 2 | 200 可感知 | 24576 | 110592 |
| 3 | 250 低可感知 | 36864 | 129024 |
| 4 | 900 缓存起点 | 43008 | 147456 |
| 5 | 950 lmk 首个缓存档 | 49152 | 184320 |

**决策模型**（lmkd 为 Native 进程，此处只讲数据模型与接口语义，实现细节见第 6 章边界）：可用内存每跌破一档 `minfree`，对应 `adj` 及更高（更易杀）的进程即进入可回收候选集，优先回收 adj 最大的进程。直觉记忆：**minfree 档位越靠前（阈值越低）→ 内存越紧张 → 可回收范围越大**。

- 例（高配设备）：free 从 200MB 降到 130MB——跌破档 4（147456KB≈144MB）→ 只回收缓存进程（adj 900-999）。
- 再降到 90MB——跌破档 1（92160KB）→ 可感知级（adj 200-250）也进入候选。
- 跌破 70MB（档 0 的 73728KB）→ 内存极紧，可见/前台级也危险（通常此时缓存早已被杀光）。

> 补充：`UNKNOWN_ADJ=1001` 是哨兵值，`setOomAdj` 遇到直接返回不下发（`ProcessList.java:1401`），所以 1001 永远进不了上面的映射。

### 2.1 ProcessList 的 adj 常量完整数值表

下表数值与行号均来自本版本 `ProcessList.java` 真实读取：

| 常量 | 值 | 行号 | 含义 |
|------|-----|------|------|
| `INVALID_ADJ` | -10000 | 189 | 无效/未设置 |
| `NATIVE_ADJ` | -1000 | 281 | native 进程 |
| `SYSTEM_ADJ` | -900 | 277 | system 进程 |
| `PERSISTENT_PROC_ADJ` | -800 | 274 | 持久进程 |
| `PERSISTENT_SERVICE_ADJ` | -700 | 270 | 持久服务 |
| `FOREGROUND_APP_ADJ` | 0 | 266 | 前台应用 |
| `PERCEPTIBLE_RECENT_FOREGROUND_APP_ADJ` | 50 | 262 | 近期前台可感知 |
| `VISIBLE_APP_ADJ` | 100 | 256 | 可见 |
| `PERCEPTIBLE_APP_ADJ` | 200 | 252 | 可感知（如前台服务） |
| `PERCEPTIBLE_MEDIUM_APP_ADJ` | 225 | 247 | 中等可感知 |
| `PERCEPTIBLE_LOW_APP_ADJ` | 250 | 242 | 低可感知 |
| `BACKUP_APP_ADJ` | 300 | 238 | 备份 |
| `HEAVY_WEIGHT_APP_ADJ` | 400 | 234 | 重量级 |
| `SERVICE_ADJ` | 500 | 229 | 服务 |
| `HOME_APP_ADJ` | 600 | 225 | 桌面 |
| `PREVIOUS_APP_ADJ` | 700 | 220 | 上一个应用 |
| `SERVICE_B_ADJ` | 800 | 212 | B 列表服务 |
| `CACHED_APP_LMK_FIRST_ADJ` | 950 | 204 | lmk 首个缓存档 |
| `CACHED_APP_MIN_ADJ` | 900 | 199 | 缓存最小 |
| `CACHED_APP_MAX_ADJ` | 999 | 198 | 缓存最大（最易被杀） |
| `UNKNOWN_ADJ` | 1001 | 194 | 未知（不可下发） |

> 注：`UNKNOWN_ADJ=1001` 大于 `CACHED_APP_MAX_ADJ=999`，`setOomAdj` 遇到 `UNKNOWN_ADJ` 直接返回不下发（`ProcessList.java:1401-1402`）。

`ProcessList` 还定义 `mOomAdj` 数组（`ProcessList.java:384`）与 `mOomMinFreeLow`/`mOomMinFreeHigh`（行 390/396），把 adj 档位映射到各档空闲内存阈值，经 lmkd `LMK_TARGET` 下发。

### 2.2 更新入口：updateOomAdjLocked → updateOomAdjLSP → performUpdateOomAdjLSP

```java
// OomAdjuster.java 行 431-471（节选）
void updateOomAdjLocked(String reason) {              // 行 431：外部调用入口（包锁）
    updateOomAdjLSP(reason);                          // 行 438
}
void updateOomAdjLSP(String reason) {                 // 行 438
    performUpdateOomAdjLSP(reason);                   // 行 454
}
void updateOomAdjLocked(ProcessRecord app, String reason) {  // 行 471：单进程入口
    updateOomAdjLSP(app, reason);                    // 行 478
}
void updateOomAdjLSP(ProcessRecord app, String reason) {     // 行 478
    performUpdateOomAdjLSP(app, reason);              // 行 500
}
```

`OOM_ADJ_REASON_*` 常量（`OomAdjuster.java:127-140`，如 ACTIVITY/START_RECEIVER/BIND_SERVICE/GET_PROVIDER/UI_VISIBILITY）标记本次更新的触发原因，用于调试与统计。

### 2.3 计算主干：updateOomAdjInnerLSP → computeOomAdjLSP

`performUpdateOomAdjLSP` 最终调用 `updateOomAdjInnerLSP`，其中循环计算所有进程：

```java
// OomAdjuster.java 行 754-832（节选）
boolean updateOomAdjInnerLSP(...) {
    // ...
    for (int i = mProcessList.getLruSize() - 1; i >= 0; i--) {
        ProcessRecord app = mProcessList.getLruProcesses().get(i);
        // ...
        computeOomAdjLSP(app, cachedAdj, topApp, doingAll, now, false, true);  // 行 814-826
    }
    // 可选：缓存进程按 LRU/uses/RSS 重排序
    mCacheOomRanker.reRankLruCachedAppsLSP(...);       // 行 828
    assignCachedAdjIfNecessary(...);                  // 行 832/912：把 cached 进程分配到 900-999 档
    // ...
}
```

`computeOomAdjLSP` 的核心分支（节选）：

```java
// OomAdjuster.java 行 1458-1485（节选）
private boolean computeOomAdjLSP(ProcessRecord app, int cachedAdj, ProcessRecord topApp,
        boolean doingAll, long now, boolean cycleReEval, boolean computeClients) {
    final ProcessStateRecord state = app.mState;
    if (mAdjSeq == state.getAdjSeq()) {               // 行 1462：已算过，依赖环检测
        if (state.getAdjSeq() == state.getCompletedAdjSeq()) return false;
        state.setContainsCycle(true);                 // 行 1469：标记环
        mProcessesInCycle.add(app);                   // 行 1470
        return false;
    }
    if (app.getThread() == null) {                    // 行 1476：进程未 attach
        state.setCurProcState(PROCESS_STATE_CACHED_EMPTY);  // 行 1479
        state.setCurAdj(ProcessList.CACHED_APP_MAX_ADJ);    // 行 1480
        return false;
    }
    // ... top-activity / broadcast / exec-service / top-sleeping / empty-cached 分支
    // 前台服务可提升至 PERCEPTIBLE_APP_ADJ（行 1685-1697）
}
```

计算过程中对「top activity」「broadcast」「executing service」「top sleeping」分别赋不同 adj（行 1586-1662），foreground-service 会被提升到 `PERCEPTIBLE_APP_ADJ`（行 1685-1697）。

### 2.4 ProcessStateRecord：mCurAdj / mSetAdj / mCurProcState

```java
// ProcessStateRecord.java 行 62-135（节选，真实字段）
private int mCurRawAdj = ProcessList.INVALID_ADJ;     // 行 62：原始计算 adj
private int mSetRawAdj = ProcessList.INVALID_ADJ;     // 行 68
public int mCurAdj = ProcessList.INVALID_ADJ;         // 行 74：本次计算得到的 adj
private int mSetAdj = ProcessList.INVALID_ADJ;        // 行 80：上次已下发的 adj
private int mCurProcState = PROCESS_STATE_NONEXISTENT;// 行 117：当前进程状态
private int mSetProcState = PROCESS_STATE_NONEXISTENT;// 行 135：上次已下发的进程状态
```

- `mCurAdj` 是「下次打算下发的」，`mSetAdj` 是「上次已下发的」；`applyOomAdjLSP` 中仅当 `mCurAdj != mSetAdj` 才真正写内核（见 2.5）。

### 2.5 下发内核：applyOomAdjLSP → ProcessList.setOomAdj → lmkd socket

```java
// OomAdjuster.java 行 2613-2624（节选）
if (state.getCurAdj() != state.getSetAdj()) {          // 行 2613：有变化才下发
    ProcessList.setOomAdj(app.getPid(), app.uid, state.getCurAdj());  // 行 2614
    state.setSetAdj(state.getCurAdj());                // 行 2620：更新已下发值
    if (uidRec != null) {
        uidRec.noteProcAdjChanged();                   // 行 2622：通知 UidRecord
    }
    state.setVerifiedAdj(ProcessList.INVALID_ADJ);     // 行 2624
}
```

`setOomAdj` 把 `LMK_PROCPRIO` 命令写入 lmkd：

```java
// ProcessList.java 行 1396-1416（节选）
public static void setOomAdj(int pid, int uid, int amt) {
    if (pid <= 0) return;                              // 行 1398
    if (amt == UNKNOWN_ADJ) return;                    // 行 1401：UNKNOWN 不下发
    ByteBuffer buf = ByteBuffer.allocate(4 * 4);
    buf.putInt(LMK_PROCPRIO);                          // 行 1406：协议命令
    buf.putInt(pid);                                   // 行 1407
    buf.putInt(uid);                                   // 行 1408
    buf.putInt(amt);                                   // 行 1409：adj 值
    writeLmkd(buf, null);                              // 行 1410：写入 lmkd socket
}
```

进程移除时 `ProcessList.remove(pid)` 发 `LMK_PROCREMOVE`（`ProcessList.java:1421-1429`）。

### 2.5.1 LMKD 侧：分类、阈值、事件与算法

> Java 侧只负责「算出 adj 并下发」；真正的「什么时候杀、杀谁」在 native 的 `lmkd`。本小节把两边的契约补齐。

#### 两套分类先分清

**（1）进程侧：adj 档位（该杀谁）**

| 档位 | 典型 adj | 含义 |
|---|---|---|
| native | -1000 | native 进程，最不该杀 |
| system | -900 | system 进程 |
| persistent | -800 | 常驻进程 |
| foreground | 0 | 前台 |
| visible | 100 | 可见 |
| perceptible | 200 | 可感知 |
| service | 500 | 服务 |
| cached | 900-999 | 缓存，最容易被杀 |

**（2）LMKD 侧：内存压力等级（什么时候杀）**

`lmkd.cpp` 定义三级：`VMPRESS_LEVEL_LOW`、`VMPRESS_LEVEL_MEDIUM`、`VMPRESS_LEVEL_CRITICAL`（行 170-175）。两种触发源：

- **vmpressure**（内核 memory cgroup 压力事件）；
- **PSI**（Pressure Stall Information，`some` / `full`）。

本基线 PSI 默认阈值（`lmkd.cpp:220-224`）：

| 等级 | 触发类型 | 默认阈值 |
|---|---|---|
| low | PSI_SOME | 70ms / 1s |
| medium | PSI_SOME | 100ms / 1s |
| critical | PSI_FULL | 70ms / 1s |

低内存设备另有 `psi_partial_stall_ms` / `psi_complete_stall_ms` 覆盖（`DEF_PARTIAL_STALL_LOWRAM=200`、`DEF_COMPLETE_STALL=700`，行 156-159、3768-3771）。实际值以 `ro.lmk.*` 与设备配置为准。

#### 阈值 → 事件

1. **LMK_TARGET**：Java 启动时把 6 对 `(minfree, adj)` 下发给 lmkd（`ProcessList.java:347`、`onLmkdConnect:1450`），即第 2.0.4 节的 6 槽表。
2. **内存跌破某一档 minfree**：lmkd 把「adj ≥ 该档」的进程加入候选，优先杀 adj 最大的。
3. **PSI/vmpressure 升级**：
   - low：先回收缓存，尽量不杀；
   - medium：允许杀 cached（adj 900+）；
   - critical：扩大候选范围，必要时杀 service/perceptible。
4. **LMK_KILL_OCCURRED**：lmkd 杀进程后通过 socket 通知 Java（`LMK_KILL_OCCURRED=8`），AMS 据此记录 `REASON_LOW_MEMORY`，进入 ExitInfo。

#### 算法骨架（伪代码）

```text
on_pressure_event(level):
    min_adj = level_oomadj[level]
    while (free_memory < target_for_level):
        victim = find_and_kill_process(min_adj)
        if victim == null: break
        kill_one_process(victim)
        notify_java(LMK_KILL_OCCURRED, victim)
```

对应源码：

- `lmkd.cpp:3789 main` → `update_props()`（3740）读取 `ro.lmk.*`；
- `lmkd.cpp:2874 / 3106` 在压力事件中调用 `find_and_kill_process(...)`；
- `find_and_kill_process`（2433）扫描 `/proc`，按 `oom_score_adj` 选受害者；
- `kill_one_process`（2325）执行 kill，并处理 pidfd/per-app memcg；
- `level_oomadj[VMPRESS_LEVEL_COUNT]`（193）保存每个压力等级对应的最小 adj。

#### 与 Java 的完整契约

```text
Java OomAdjuster 算出 mCurAdj
  → ProcessList.setOomAdj(pid, uid, adj)        // ProcessList.java:1396
  → socket 写 LMK_PROCPRIO
lmkd 维护 pid→adj 表，按 minfree/PSI 选择受害者
  → kill(pid)
  → socket 回 LMK_KILL_OCCURRED
AMS AppExitInfoTracker 记录 REASON_LOW_MEMORY
```

**排障提示**：

- `dumpsys activity processes` 看 `oom adj` / `procState`；
- `dumpsys meminfo` 看各档内存；
- `getprop ro.lmk.*` 看阈值；
- `logcat -b events | grep lmk` 看 kill 事件；
- 进程被杀但 adj 很高，先确认是 LMKD 还是 AMS 主动杀（`am_kill` / ExitInfo reason）。

### 2.6 LmkdConnection 协议常量

`LmkdConnection` 通过 `LocalSocket`（`SOCKET_SEQPACKET`，地址 `"lmkd"`，`LmkdConnection.java:254-256`）与用户态 lmkd 守护进程通信。协议命令常量（本版本真实行号）：

```java
// ProcessList.java 行 347-356（节选）
/* LMK_TARGET */     int LMK_TARGET = 0;       // 行 347：下发 adj<->minfree 映射
/* LMK_PROCPRIO */   int LMK_PROCPRIO = 1;     // 行 348：设置某进程 oom_adj
/* LMK_PROCREMOVE */ int LMK_PROCREMOVE = 2;   // 行 349：移除进程登记
/* LMK_PROCPURGE */  int LMK_PROCPURGE = 3;    // 行 350
/* LMK_GETKILLCNT */ int LMK_GETKILLCNT = 4;   // 行 351
/* LMK_SUBSCRIBE */  int LMK_SUBSCRIBE = 5;    // 行 352：订阅 kill 事件
/* LMK_PROCKILL */   int LMK_PROCKILL = 6;     // 行 353
/* LMK_UPDATE_PROPS */ int LMK_UPDATE_PROPS = 7;// 行 354
/* LMK_KILL_OCCURRED */ int LMK_KILL_OCCURRED = 8;// 行 355
/* LMK_STATE_CHANGED */ int LMK_STATE_CHANGED = 9;// 行 356
```

`onLmkdConnect`（`ProcessList.java:1450`）在连接建立时下发 `LMK_TARGET` / `LMK_PROCPURGE` / `LMK_SUBSCRIBE`。`LMKD_REPLY_MAX_SIZE=222`（`LmkdConnection.java:53`）。

### 2.7 低内存感知：LowMemDetector

```java
// LowMemDetector.java 行 46-90（节选）
int mPressureState = ADJ_MEM_FACTOR_NORMAL;            // 行 46：默认正常
boolean isAvailable() { ... }                          // 行 72：PSI 是否可用
int getMemFactor() { ... }                             // 行 83：返回 ADJ_MEM_FACTOR_*
native void init();                                    // 行 89
native int waitForPressure();                          // 行 90：native 阻塞等待 PSI 压力事件
// LowMemThread.run() 行 93：循环 waitForPressure，更新 mPressureState
```

`LowMemDetector` 基于内核 PSI（Pressure Stall Information）native 监听内存压力，输出 `ADJ_MEM_FACTOR_*` 供 `AppProfiler` 决策。

### 2.8 缓存重排序：CacheOomRanker（默认关闭）

```java
// CacheOomRanker.java 行 39-69（节选，真实默认值）
String KEY_USE_OOM_RE_RANKING = "use_oom_re_ranking"; // 行 39
boolean DEFAULT_USE_OOM_RE_RANKING = false;            // 行 40：默认关闭
int KEY_OOM_RE_RANKING_NUMBER_TO_RE_RANK = ...;        // 默认 8（行 44）
int KEY_OOM_RE_RANKING_PRESERVE_TOP_N_APPS = ...;      // 默认 3（行 49）
float KEY_OOM_RE_RANKING_LRU_WEIGHT = 0.35f;           // 行 61
float USES_WEIGHT = 0.5f;                              // 行 65
float RSS_WEIGHT = 0.15f;                              // 行 69
// reRankLruCachedAppsLSP 行 256：按 LRU/uses/RSS 加权重排序
```

`useOomReranking` 在 `OomAdjuster.updateOomAdjInnerLSP` 中调用（行 828），默认 false，故本版本走经典 `assignCachedAdjIfNecessary` 分配 900-999 档。

### 2.9 内存压力下发：AppProfiler.updateLowMemStateLSP

```java
// AppProfiler.java 行 952（节选）
void updateLowMemStateLSP(int numCached, int numEmpty, int numTrimming) {
    // 优先用 LowMemDetector.getMemFactor()，否则按 numCached/numEmpty 阈值算 memFactor
    // TRIM_CRITICAL_THRESHOLD=3 / TRIM_LOW_THRESHOLD=5（ProcessList.java 303/306）
    // 缓存进程下发 TRIM_MEMORY_COMPLETE -> MODERATE -> BACKGROUND（行 1057-1073）
    // 前台进程下发 fgTrimLevel（行 1097）
    // trimMemoryUiHiddenIfNecessaryLSP 下发 TRIM_MEMORY_UI_HIDDEN（行 1125/1131）
}
```

`TRIM_MEMORY_*` 级别（`RUNNING_CRITICAL` 行 1021 / `RUNNING_LOW` 行 1024 / `RUNNING_MODERATE` 行 1027）经 `scheduleTrimMemory` 下发到应用，触发 `onTrimMemory` 释放资源。

### 2.10 可调参数：ActivityManagerConstants

```java
// ActivityManagerConstants.java（节选，真实数值）
int DEFAULT_MAX_CACHED_PROCESSES = 32;                 // 行 149
int MAX_CACHED_PROCESSES = 32;                         // 行 340：最大缓存进程数
long DEFAULT_MAX_EMPTY_TIME_MILLIS = 30 * 60 * 1000;   // 行 763：空进程最长存活 30 分钟
int CUR_TRIM_EMPTY_PROCESSES = computeEmptyProcessLimit(MAX_CACHED_PROCESSES) / 2;   // 行 752
int CUR_TRIM_CACHED_PROCESSES = (MAX_CACHED_PROCESSES - computeEmptyProcessLimit(...)) / 3; // 行 756
boolean FLAG_PROCESS_START_ASYNC = ...;               // 行 471：异步启动开关
// OOMADJ_UPDATE_QUICK 行 812：快速更新模式开关
```

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 oom_adj 计算与下发主链路

```mermaid
sequenceDiagram
    participant Trigger as 组件/AMS
    participant Oom as OomAdjuster
    participant Calc as computeOomAdjLSP
    participant State as ProcessStateRecord
    participant Apply as applyOomAdjLSP
    participant PL as ProcessList
    participant Lmkd as lmkd socket

    Trigger->>Oom: updateOomAdjLocked reason
    Oom->>Calc: updateOomAdjInnerLSP 遍历 LRU
    loop 每个进程
        Calc->>State: 算 mCurAdj / mCurProcState
        Calc->>State: mAdjSeq 标记 防环
    end
    Oom->>Apply: 逐进程 applyOomAdjLSP
    Apply->>State: 读 mCurAdj 对比 mSetAdj
    alt 有变化
        Apply->>PL: setOomAdj pid uid adj
        PL->>Lmkd: LMK_PROCPRIO pid uid amt
    end
```

### 3.2 oom_adj 与 procState 是两套值

```mermaid
stateDiagram-v2
    [*] --> Compute: computeOomAdjLSP
    Compute --> AdjSet: 写入 mCurAdj 档位 900-999 等
    Compute --> StateSet: 写入 mCurProcState PROCESS_STATE_*
    AdjSet --> Apply: applyOomAdjLSP 下发内核 oom_score_adj
    StateSet --> Limit: 决定后台限制如后台位置
    Apply --> [*]
    Limit --> [*]
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. oom_adj 和 procState 是一回事吗？
**常考厂商**：字节 / 小米 / OPPO / 腾讯
**考点**：两套机制的本质区别。
**答案**：
- 不是。`oom_adj` 存于 `ProcessStateRecord.mCurAdj`（`ProcessStateRecord.java:74`），决定 lowmemorykiller「先杀谁」，写入 `/proc/<pid>/oom_score_adj`。
- `procState` 存于 `mCurProcState`（`ProcessStateRecord.java:117`），取值 `ActivityManager.PROCESS_STATE_*`，决定「后台限制力度」（如后台能否拿位置、能否后台启动）。
- 两者都在 `computeOomAdjLSP` 同一次计算，但用途与下发路径不同：adj 经 `setOomAdj` 下发 lmkd；procState 主要用于 AMS 内部后台策略与 `WindowProcessController`。
**加分项 / 面试官追问**：为什么说「同一 adj 可能对应多个 procState」？——adj 是优先级分档（900-999 都算 cached），procState 更细（CACHED_EMPTY / CACHED_ACTIVITY 等）。

### Q2. oom_adj 的取值有哪些档位？哪个最容易被杀？
**常考厂商**：小米 / OPPO / vivo
**考点**：adj 常量体系。
**答案**：
- 最稳 `NATIVE_ADJ=-1000`（`ProcessList.java:281`），`SYSTEM_ADJ=-900`（行 277），`FOREGROUND_APP_ADJ=0`（行 266）。
- 缓存区间 `CACHED_APP_MIN_ADJ=900`（行 199）到 `CACHED_APP_MAX_ADJ=999`（行 198），`UNKNOWN_ADJ=1001`（行 194）表示未设置、不下发。
- 数值越大越易被 lowmemorykiller 杀；`CACHED_APP_MAX_ADJ=999` 最易被杀。
**加分项 / 面试官追问**：为什么 `UNKNOWN_ADJ=1001` 大于 999？——它是「哨兵值」而非真实档位，`setOomAdj` 遇到直接 return（`ProcessList.java:1401`）。

### Q3. OomAdjuster 是怎么算出每个进程的 adj 的？
**常考厂商**：字节 / 阿里 / 美团
**考点**：computeOomAdjLSP 计算流程。
**答案**：
- 入口 `updateOomAdjLocked`（`OomAdjuster.java:431`）→ `updateOomAdjLSP`（行 438）→ `performUpdateOomAdjLSP`（行 454）→ `updateOomAdjInnerLSP`（行 754）。
- `updateOomAdjInnerLSP` 遍历 LRU 列表对每进程调 `computeOomAdjLSP`（行 814-826），按进程角色（top activity / 可见 / 前台服务 / 缓存）赋 adj（行 1586-1697）。
- 仅当 `mCurAdj != mSetAdj` 时 `applyOomAdjLSP` 才下发（`OomAdjuster.java:2613`）。
**加分项 / 面试官追问**：为什么遍历顺序从 LRU 尾部（最老）向前？——优先给最近使用的进程更优 adj，越老越靠后越可能被归为 cached。

### Q4. 为什么计算时要检测「环」（cycle）？怎么处理？
**常考厂商**：华为 / 腾讯
**考点**：依赖图与 mAdjSeq。
**答案**：
- client 与 server 可能互相依赖（A 用 B 的 service，B 又用 A 的），形成跨进程依赖环。
- `computeOomAdjLSP` 用全局 `mAdjSeq` 标记已算进程（`OomAdjuster.java:1462`）；若再遇到同一 `mAdjSeq` 且未完成，说明成环，调 `setContainsCycle(true)` 并加入 `mProcessesInCycle`（行 1469-1470）。
- 成环进程 adj 暂不可靠，最多重试 10 次（实际 2-3 次）重算（`OomAdjuster.md` 官方说明）。
**加分项 / 面试官追问**：环里进程的 adj 会不会错误？——会先保守处理，重算阶段再修正，避免无限递归。

### Q5. adj 是怎么真正写进内核的？
**常考厂商**：OPPO / vivo / 小米
**考点**：lmkd 协议。
**答案**：
- `applyOomAdjLSP` 调 `ProcessList.setOomAdj(pid, uid, adj)`（`OomAdjuster.java:2614`）。
- `setOomAdj` 组装 `LMK_PROCPRIO` + pid + uid + amt 四个 int，写入 lmkd socket（`ProcessList.java:1396-1410`）。
- `LmkdConnection` 用 `LocalSocket(SOCKET_SEQPACKET)` 连接 `"lmkd"`（`LmkdConnection.java:254-256`）；lmkd 再写 `/proc/<pid>/oom_score_adj`。
- 进程死亡时 `ProcessList.remove(pid)` 发 `LMK_PROCREMOVE`（行 1421）。
**加分项 / 面试官追问**：为什么用 socket 而不是直接写文件？——由独立 lmkd 守护进程统一管控策略与{minfree,adj}映射，AMS 不直接操作内核文件，解耦。

### Q6. LMK_TARGET 命令是干什么的？
**常考厂商**：字节 / 大疆
**考点**：oom 阈值映射下发。
**答案**：
- `LMK_TARGET=0`（`ProcessList.java:347`）用于把「adj 档位 → 对应空闲内存阈值」映射表下发给 lmkd。
- 映射来自 `mOomAdj` 数组（`ProcessList.java:384`）与 `mOomMinFreeLow`/`mOomMinFreeHigh`（行 390/396），在 `onLmkdConnect`（行 1450）连接建立时下发。
- 当系统可用内存低于某档阈值，lmkd 按对应 adj 杀进程。
**加分项 / 面试官追问**：这些阈值能改吗？——可通过 `ActivityManagerConstants` 与 `sys.rmi.*` 等配置影响，但本版本直接来源是 `ProcessList` 的 `mOomMinFree*` 数组。

### Q7. 低内存时系统除了杀进程还会做什么？
**常考厂商**：阿里 / 美团 / 快手
**考点**：内存压力联动与 onTrimMemory。
**答案**：
- `LowMemDetector` 基于 PSI 监听内存压力，输出 `ADJ_MEM_FACTOR_*`（`LowMemDetector.java:46/83/90`）。
- `AppProfiler.updateLowMemStateLSP`（行 952）据此计算 `memFactor`，对前台/缓存进程下发 `TRIM_MEMORY_*`（RUNNING_CRITICAL 行 1021 / LOW 行 1024 / MODERATE 行 1027），触发应用 `onTrimMemory` 释放资源。
- 缓存进程从 `TRIM_MEMORY_COMPLETE` 到 `BACKGROUND` 逐级降级（行 1057-1073）。
**加分项 / 面试官追问**：PSI 是什么？——Pressure Stall Information，内核提供的 CPU/IO/内存压力指标，比单纯空闲内存更精确反映「卡顿」。

### Q8. CacheOomRanker 是做什么的？默认开吗？
**常考厂商**：腾讯 / 小米
**考点**：缓存进程重排序特性。
**答案**：
- `CacheOomRanker.reRankLruCachedAppsLSP`（行 256）按 LRU / 使用次数（USES_WEIGHT=0.5f）/ RSS（RSS_WEIGHT=0.15f）加权，对 lru cached apps 重新排序，使更该保留的进程获得更优 adj。
- 由 `use_oom_re_ranking` 开关控制，默认 **false**（`CacheOomRanker.java:40`）。
- 默认关闭时走经典 `assignCachedAdjIfNecessary` 把 cached 进程平铺到 900-999 档（`OomAdjuster.java:832/912`）。
**加分项 / 面试官追问**：为什么要加 RSS 权重？——避免只按 LRU 误杀「占用大但刚用过」的重要缓存进程。

### Q9. MAX_CACHED_PROCESSES 是多少？空进程能活多久？
**常考厂商**：OPPO / vivo / 比亚迪（车厂）
**考点**：AMS 可调参数。
**答案**：
- `MAX_CACHED_PROCESSES = 32` 默认（`ActivityManagerConstants.java:340`，来源 `DEFAULT_MAX_CACHED_PROCESSES=32` 行 149）。
- 空进程最长存活 `DEFAULT_MAX_EMPTY_TIME_MILLIS = 30*60*1000`（30 分钟，行 763）。
- `CUR_TRIM_EMPTY_PROCESSES = computeEmptyProcessLimit(MAX_CACHED_PROCESSES)/2`（行 752），`CUR_TRIM_CACHED_PROCESSES = (MAX_CACHED_PROCESSES - ...)/3`（行 756），控制 trim 触发阈值。
**加分项 / 面试官追问**：超过 32 个缓存进程会怎样？——LRU 最老的进程被标记为可杀，低内存时优先回收。

### Q10. 怎么实时查看某个进程的 oom_adj？
**常考厂商**：字节 / 小米 / 腾讯 / 阿里
**考点**：动手验证与理论联系实际。
**答案**：
- `cat /proc/<pid>/oom_score_adj`：内核实际值，应与 `ProcessStateRecord.mCurAdj` 一致（经 `setOomAdj` 下发）。
- `adb shell dumpsys activity oom`：查看 AMS 内各进程 adj / procState 计算细节。
- `adb shell dumpsys activity processes`：查看所有 `ProcessRecord` 的 pid、adj、state。
- `adb shell am watch-apps <pkg>` 等可观察 adj 随前后台切换变化。
**加分项 / 面试官追问**：为什么 `dumpsys` 看到的 adj 有时和 `/proc` 不一致？——`mCurAdj` 已算但 `applyOomAdjLSP` 还没下发（或值未变未下发），属正常中间态。

---

## 5. 新手阅读指引

#### 第 1 步：先读官方设计文档 OomAdjuster.md
- **读什么**：`frameworks/base/services/core/java/com/android/server/am/OomAdjuster.md`（与源码同目录）。
- **为什么读**：官方用一段话把「调什么（Process State / Oom Adj / Sched Group）、何时调、怎么算、依赖环处理」讲清，是总纲。
- **答案要点**：
  1. 三要素 + Process Capabilities（Android R 起）。
  2. 计算流程「找进程 → compute → apply」，curAdj 为中间值。
  3. `mAdjSeq` 检测环，最多重试 10 次（实际 2-3 次）。
- **自测问题**：OomAdjuster 到底调了几类东西？（三类：进程状态、oom 分值、调度组。）

#### 第 2 步：背下 adj 常量表
- **读什么**：`ProcessList.java:189-281`（第 2.1 节表格对应行）。
- **为什么读**：所有 adj 计算都落到这些档位，是后续阅读的地基。
- **答案要点**：
  1. 越小越重要：NATIVE(-1000) < SYSTEM(-900) < FOREGROUND(0) < ... < CACHED(900~999)。
  2. `UNKNOWN_ADJ=1001` 是哨兵值，不下发。
- **自测问题**：前台应用和缓存应用的 adj 分别是多少？（0 与 900-999。）

#### 第 3 步：跟计算与下发主链路
- **读什么**：`OomAdjuster.java:431-500`（入口）、`:754-832`（`updateOomAdjInnerLSP`）、`:1458-1485`（`computeOomAdjLSP`）、`:2613-2624`（`applyOomAdjLSP` → `setOomAdj`）、`ProcessList.java:1396-1416`（`setOomAdj`）。
- **为什么读**：这是「算出来 → 写内核」的端到端闭环。
- **答案要点**：
  1. `computeOomAdjLSP` 只算，写 `mCurAdj`/`mCurProcState`；`applyOomAdjLSP` 仅在 `mCurAdj != mSetAdj` 时调 `setOomAdj`。
  2. `setOomAdj` 发 `LMK_PROCPRIO` 到 lmkd socket，最终写 `/proc/<pid>/oom_score_adj`。
- **自测问题**：为什么有些进程算完 adj 却没下发？（`mCurAdj == mSetAdj` 时跳过，`OomAdjuster.java:2613`。）

#### 第 4 步：动手验证
- **读什么/用什么**：
  - `adb shell cat /proc/<pid>/oom_score_adj`：核对 adj 真实值。
  - `adb shell dumpsys activity oom`：看 AMS 内 adj / procState 计算。
  - `adb shell dumpsys activity processes | grep -E "pid=|adj="`：批量看进程 adj。
  - 前后台切换应用，重复 dump 观察 adj 变化（前台→0，退到后台→逐步升到 900+）。
- **答案要点**：dump 的 `adj` 应与常量表档位对应，`oom_score_adj` 文件值应一致。
- **自测问题**：把一个应用切到后台再打开另一个吃内存的 App，它的 `oom_score_adj` 会变高吗？（会，从 0 升向 900+。）

---

## 6. 边界说明

### 深入分析（强耦合 Native / 跨进程环节）
- **lmkd 守护进程**：`LmkdConnection` 通过 `LocalSocket(SOCKET_SEQPACKET)` 连接 `"lmkd"`（`LmkdConnection.java:254-256`），协议命令 `LMK_*`（`ProcessList.java:347-356`）。AMS 只负责把 adj 告诉 lmkd，真正的「何时杀、杀谁」由 lmkd + 内核 lowmemorykiller 决策，AMS 不直接 kill（除自身超时清理）。
- **内核 oom_score_adj**：`/proc/<pid>/oom_score_adj` 由 lmkd 写入，内核在内存紧张时据此选择 victim。AMS 侧仅保证值被正确下发。
- **PSI 监听**：`LowMemDetector` 的 native `waitForPressure`（`LowMemDetector.java:90`）阻塞等待内核 PSI 事件，属 Native 层，本文只描述其接口与调用点，不展开实现。
- **进程死亡清理**：见第 6 篇 `appDiedLocked` → `handleAppDiedLocked`，死亡后 `ProcessList.remove` 发 `LMK_PROCREMOVE`（`ProcessList.java:1421`）通知 lmkd 摘除登记。

### 简要说明（弱相关）
- **调度组 Sched Group**：`applyOomAdjLSP` 同时设置 `setSchedGroup`（`OomAdjuster.java:2627-2631`），影响 CPU 调度优先级，属调度范畴。
- **进程压缩/冻结**：`mCachedAppOptimizer`（compact/freeze）在 adj 变化时触发（`OomAdjuster.java:2590-2609`），可单独深入。
- **CacheOomRanker 默认关闭**：本版本走经典分配，重排序特性需开启 `use_oom_re_ranking` 才生效。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: 内存与OOM管理"]
    AMS["ActivityManagerService 组件事件"]
    ATMS["ActivityTaskManagerService 可见性"]
    PSR["ProcessStateRecord 状态存储"]
    PL["ProcessList 常量与下发"]
    LMK["lmkd 守护进程"]
    LMD["LowMemDetector PSI 感知"]
    AP["AppProfiler onTrimMemory"]
    CORE["内核 lowmemorykiller"]
    AMS -->|触发 updateOomAdj| SELF
    ATMS -->|提供 top/visible| SELF
    SELF -->|读写 adj/procState| PSR
    SELF -->|setOomAdj 下发| PL
    PL -->|LMK_PROCPRIO| LMK
    LMK -->|写 oom_score_adj| CORE
    LMD -->|ADJ_MEM_FACTOR| AP
    AP -->|TRIM_MEMORY 回调| AMS
    SELF -->|低内存联动| LMD
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| ActivityManagerService | 组件/进程事件触发 `updateOomAdjLocked` | frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java | 生命周期编排、进程增删、OOM 更新总入口；只做编排不下内核 |
| ActivityTaskManagerService | 提供 top/visible/perceptible 状态 | .../wm/ActivityTaskManagerService.java、WindowProcessController | 决定进程可见性，是 adj 计算的最重要输入之一 |
| ProcessStateRecord | 保存 mCurAdj / mSetAdj / mCurProcState | .../am/ProcessStateRecord.java | adj/procState 读写与「有变化才下发」的去重 |
| ProcessList | 常量、setOomAdj、minfree 数组 | .../am/ProcessList.java | 把 adj 编码为 LMK 协议并写 lmkd socket |
| lmkd（Native） | LMK_TARGET / LMK_PROCPRIO / LMK_PROCREMOVE 协议 | system/memory/lmkd（Native 守护进程） | 维护 minfree 映射、实际选择并杀进程（边界，见第 6 章） |
| LowMemDetector | PSI 内存压力感知 | .../am/LowMemDetector.java | 输出 ADJ_MEM_FACTOR_* 供 memFactor 决策 |
| AppProfiler | 计算 memFactor、下发 TRIM_MEMORY_* | .../am/AppProfiler.java | 触发应用 onTrimMemory 主动释放 |
| 内核 lowmemorykiller | /proc/pid/oom_score_adj | 内核驱动（Native） | 内存紧张时按 adj 回收进程（边界） |

### 7.3 逐模块业务说明

**ActivityManagerService（触发方 / 编排方）**：AMS 自己并不参与「算 adj」的细节，它只负责在合适的时机发起重算——Activity 启动、Service 绑定/启动、Provider 获取、进程 attach 等都会调用 `updateOomAdjLocked`（`OomAdjuster.java:431`），并持有 `OomAdjuster` 实例。**业务边界：AMS 管「何时算」，OomAdjuster 管「怎么算」。**

**ActivityTaskManagerService（可见性输入）**：adj 计算最关键的输入是「这个进程在前台还是后台、有没有可见 Activity」。这些信息由 ATMS 侧的 `WindowProcessController` / `ActivityRecord` 维护，`computeOomAdjLSP` 通过活动回调 `computeOomAdjFromActivitiesIfNecessary`（`OomAdjuster.java:1655`）获取。**业务边界：ATMS 管「窗口/活动状态」，OOM 模块只消费它的结论。**

**ProcessList + lmkd（下发链路）**：`ProcessList.setOomAdj`（`ProcessList.java:1396`）是 Java 侧唯一真正写内核的通道：组装 `LMK_PROCPRIO` 协议包写入 lmkd socket（`LmkdConnection`，`LmkdConnection.java:254-256`）。**业务边界：AMS 只保证「值正确送达」，何时杀、杀谁由 lmkd + 内核决策，AMS 不直接 kill（除自身超时清理）。** 连接建立时还会下发 `LMK_TARGET`（minfree 映射）与 `LMK_SUBSCRIBE`（订阅 kill 事件，用于第 12 篇退出追踪）。

**LowMemDetector + AppProfiler（压力反向联动）**：内存压力不是单向的「算完就完」。`LowMemDetector` 通过 native `waitForPressure`（`LowMemDetector.java:90`）阻塞等待内核 PSI 事件；`AppProfiler.updateLowMemStateLSP`（`AppProfiler.java:952`）据此算 `memFactor`，向应用下发 `TRIM_MEMORY_*`，并联动调整缓存进程 trim 阈值。**业务边界：杀进程是底线手段，先让应用自己释放。**

**与其它专题的衔接**：与第 6 篇（进程管理）共享 `ProcessRecord`/LRU；第 11 篇的冻结/压缩（`mCachedAppOptimizer`）在 adj 变化时触发（`OomAdjuster.java:2590-2609`）；第 8 篇 ANR 杀进程与第 12 篇退出追踪（`LMK_PROCKILL` 事件）都建立在「进程可能被系统回收」这一事实上。

---

## 8. 教学专家补充（核心要点）

### 易错点 / 常见误解

1. **`mCurAdj` ≠ `mSetAdj` 不是 bug**：`mCurAdj` 是「下次打算下发的」，`mSetAdj` 是「上次已下发的」。`dumpsys` 看到的 adj 与 `/proc/<pid>/oom_score_adj` 不一致时，往往是「已算未下发」的中间态（`OomAdjuster.java:2613` 只有变化才下发）——面试答这个点会非常加分。
2. **oom_adj 不是内存占用**：它是「优先级分档」，900-999 之间任何值都算缓存进程，不代表进程吃了多少内存。`CacheOomRanker`（默认关）引入 RSS 权重才是「按占用微调排序」的尝试（`CacheOomRanker.java:65-69`）。
3. **AMS 不直接杀内存进程**：常规内存回收路径是「AMS 算 adj → lmkd → 内核 lowmemorykiller 杀」。AMS 侧的 `ProcessList.remove` 只发 `LMK_PROCREMOVE` 摘除登记（`ProcessList.java:1421`）。

### 调试入口（本基线真实可用）

- `adb shell cat /proc/<pid>/oom_score_adj`：内核实际值。
- `adb shell dumpsys activity oom`：AMS 内 adj/procState 计算细节与 memFactor。
- `adb shell dumpsys activity processes | grep -E "adj=|procState"`：批量看进程状态。
- `adb shell am watch-apps <pkg>`：观察 adj 随前后台切换的变化。
- `logcat -s ActivityManager`：`OOM_ADJ` / `Making top` / `Making empty` 等计算日志（`reportOomAdjMessageLocked`）。

### 版本差异（本基线 源码根目录 为 Android 13 / TP1A 现状）

- 老版本是内核 lowmemorykiller 驱动直接读 `oom_adj`；现版本是 **lmkd 用户态守护进程**通过 socket 协议与内核交互，AMS 只与 lmkd 通信。
- Android R 起新增 **Process Capabilities**（进程能力位，`OomAdjuster.md` 官方说明），与 adj/procState 并列计算。
- `CacheOomRanker`、`LowMemDetector`（PSI）等是近几版陆续引入的特性，面试时区分「经典路径 vs 增强路径」是加分点。

### 面试陷阱与高分思路

- **陷阱**：被问「adj 是怎么算的」只背常量表 → 一定要讲分支判定顺序 + compute/apply 分离 + 有变化才下发，三者缺一不可。
- **陷阱**：被问「低内存系统做了什么」只答「杀进程」→ 要先讲 `onTrimMemory` 主动释放、再讲 lmkd 按 minfree 分档回收，杀进程是最后手段。
- **高分思路**：结合第 6/11/12 篇讲「adj 变化 → 冻结/压缩 → 退出追踪」的完整闭环，体现系统观。

### 与其它专题衔接

- 详见 `ams/06_process`：ProcessRecord / LRU / attachApplication（adj 计算的前置）。
- 详见 `ams/11_freezer_phantom`：`mCachedAppOptimizer` 在 adj 变化时冻结/压缩。
- 详见 `ams/12_exitinfo`：`LMK_PROCKILL` / 进程被杀原因记录。
- 详见 `ams/08_error_anr`：AMS 主动杀进程（ANR 等）与内存回收是两条不同路径。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Android 会保留一些「缓存进程」加快下次启动；`oom_adj` 数值越大越容易被杀；进程分前台 / 后台 / 缓存 | 不看本文能说出「内存不够时系统优先杀不重要的后台进程」 | 答不出先补 1.1 与 1.2 |
| 最近发展区（借力可学会） | `oom_adj` 与 `procState` 两套值同源不同用、adj 常量分档与 900-999 缓存区间、9 层分支判定（命中即停 + 修正）、compute/apply 分离与 `mCurAdj`/`mSetAdj` 差异下发、`mAdjSeq` 环检测、`LMK_PROCPRIO`/`LMK_TARGET`/`LMK_KILL_OCCURRED` 协议、6 槽 minfree 映射、`LowMemDetector` PSI → `AppProfiler` → `onTrimMemory`、`CacheOomRanker` 默认关、32 个缓存进程 / 30 分钟空进程 | 借助 2.0-2.10 的代码锚点与 3.1 时序图，能复述一次「事件 → compute → apply → lmkd → 内核」的完整链路 | 先看 2.0 的分支决策表与 2.1 常量表 → 合上文档口述主链 → 只卡壳处回看对应小节与行号 |
| 超出当前区（暂不要求） | lmkd 扫描 `/proc` 与 `pidfd`/per-app memcg 的实现细节、内核 lowmemorykiller 选择 victim 的算法、PSI 的 native 监听实现、调度组 cgroup 与进程冻结 | 知道它们属于 lmkd/Native/内核/调度边界即可，不要求能改 | 读第 6 章与 2.5.1；后续看 `ams/11_freezer_phantom`、`ams/12_exitinfo` |

**先行组织者（读前 30 秒）**：把系统想成医院分诊：每个进程是病人，`OomAdjuster` 是分诊护士，先按「当前在做什么」（前台 top / 广播 / 服务回调 / 休眠 top / 都不是）初判等级，再按「有没有可见 Activity、有没有前台服务」修正，得出一个号码牌——**adj 越大越不急、越先被放弃，越小越重要**。护士先把所有号码算好（compute），只有号码比上次真正变了才通知急救中心（apply 差异下发）。护士怕两个病人互为家属绕圈（依赖环），用当天的叫号序号 `mAdjSeq` 标记谁已经算过，绕圈最多重试 10 次。真正的「放弃谁」由急救中心 lmkd 按 6 行「剩余床位低于多少就放弃到哪个号」的表（`LMK_TARGET`）决定；还没到放弃的地步时，先广播「准备节约」（`onTrimMemory`）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `OomAdjuster.java:1458` 的 `computeOomAdjLSP` 与 2.0.2 表的 9 层分支（行 1583-1697），以及行 1462 的 `mAdjSeq` 与行 1469 的 `setContainsCycle`。
2. `OomAdjuster.java:2613-2624` 的 `applyOomAdjLSP` 差异下发 → `ProcessList.java:1396-1416` 的 `setOomAdj` 写 `LMK_PROCPRIO`（行 1406）。
3. `ProcessList.java:347` 的 `LMK_TARGET` 与行 384-396 的 `mOomAdj`/`mOomMinFreeLow`/`mOomMinFreeHigh`；`AppProfiler.java:952` 的 `updateLowMemStateLSP`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 lmkd、socket、`procState` 这些词，把「内存不够时系统凭什么决定先关谁」讲明白。

**我的 30 秒人话版**：
> 手机同时开着的应用很多，内存不够时要先挑不重要的关掉。系统会给每个应用进程挂一个号码牌：号码越小越重要（正在屏幕上用的最小），号码越大越可以先关（用完放在后台的最容易被关）。这个号码不是拍脑袋给的：先看它「现在在干什么」——是不是正在前台显示、是不是在收广播、是不是在跑服务，再按有没有看得见的内容修正。所有号码先算好，只有号码真变了才去通知负责关人的急救中心。急救中心手里有一张表：剩余内存跌破哪一档，就关到哪个号码为止，优先关号码最大的。还没到关人的程度时，系统会先提醒应用自己清理（`onTrimMemory`）。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么号码牌之外还有「进程状态」 | 1.4 点 1 / Q1：`mCurAdj` 在 `ProcessStateRecord.java:74`，决定先杀谁、经 `setOomAdj` 下发 lmkd；`mCurProcState` 在行 117，取值 `ActivityManager.PROCESS_STATE_*`，决定后台限制力度 | 两套值同一次 `computeOomAdjLSP` 算出，但用途与下发路径不同 |
| 为什么算出来不立刻通知 | 2.4：`mCurAdj` 是「下次打算下发的」、`mSetAdj`（行 80）是「上次已下发的」；`applyOomAdjLSP` 行 2613 仅当 `mCurAdj != mSetAdj` 才 `setOomAdj` | 差异下发，减少跨进程写；`dumpsys` 与 `/proc` 不一致多为「已算未下发」 |
| 为什么「不关人」时还要发通知 | `LowMemDetector.java` 行 46/83/90 输出 `ADJ_MEM_FACTOR_*` → `AppProfiler.updateLowMemStateLSP`（行 952）下发 `TRIM_MEMORY_*`（RUNNING_CRITICAL 行 1021 / LOW 行 1024 / MODERATE 行 1027） | 先让应用 `onTrimMemory` 主动释放，杀进程是最后手段（Q7） |

**本轮过关标准**：合上文档，能用「分诊牌 + 差异下发 + 急救中心 6 行表 + 先预警后放弃」讲清主链，并说出「adj 越大越容易被杀」以及「AMS 不直接执行常规内存回收」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`oom_adj` 和 `procState` 是一回事吗？
   - **答**：不是。`oom_adj` 存于 `ProcessStateRecord.mCurAdj`（`ProcessStateRecord.java:74`），决定 lowmemorykiller 先杀谁，最终写进 `/proc/<pid>/oom_score_adj`；`procState` 存于 `mCurProcState`（行 117），取值 `ActivityManager.PROCESS_STATE_*`，决定后台限制力度（如后台能否拿位置、能否后台启动）。两者在 `computeOomAdjLSP` 同一次计算，但用途与下发路径不同：adj 经 `setOomAdj` 下发 lmkd，procState 用于 AMS 内部后台策略与 `WindowProcessController`。同一 adj 可对应多个 procState（900-999 都算 cached，procState 更细，如 `CACHED_EMPTY` 与 `CACHED_ACTIVITY`）。
   - **源码证据**：1.4 点 1、3.2 节、Q1。
2. **追问**：为什么计算时要检测「环」？怎么处理？
   - **答**：client 与 server 可能互相依赖（A 用 B 的 service，B 又用 A 的），形成跨进程依赖环。`computeOomAdjLSP` 用全局 `mAdjSeq` 标记已算进程（`OomAdjuster.java:1462`）；若再遇到同一 `mAdjSeq` 且未完成，说明成环，调 `setContainsCycle(true)` 并加入 `mProcessesInCycle`（行 1469-1470）。成环进程 adj 暂不可靠，最多重试 10 次（实际 2-3 次）重算（`OomAdjuster.md` 官方说明）。
   - **源码证据**：1.4 点 4、Q4。
3. **追问**：adj 是怎么真正写进内核的？为什么用 socket 而不是直接写文件？
   - **答**：`applyOomAdjLSP` 行 2614 调 `ProcessList.setOomAdj(pid, uid, adj)`；`setOomAdj`（`ProcessList.java` 行 1396-1416）组装 `LMK_PROCPRIO`（行 1406）+ pid + uid + amt 四个 int 写入 lmkd socket（行 1410 `writeLmkd`）。`LmkdConnection` 用 `LocalSocket(SOCKET_SEQPACKET)` 连接 `"lmkd"`（`LmkdConnection.java` 行 254-256），lmkd 再写 `/proc/<pid>/oom_score_adj`；进程移除时 `ProcessList.remove(pid)` 发 `LMK_PROCREMOVE`（`ProcessList.java` 行 1421）。用 socket 是因为由独立 lmkd 统一管控策略与 `{minfree, adj}` 映射，AMS 不直接操作内核文件，解耦（Q5）。另外 `UNKNOWN_ADJ=1001` 在行 1401 直接 return 不下发。
   - **源码证据**：2.5 节、2.5.1 节、2.6 节、Q5。
4. **追问**：`LMK_TARGET` 是干什么的？6 个槽位的 minfree 怎么理解？
   - **答**：`LMK_TARGET = 0`（`ProcessList.java` 行 347）把「adj 档位 → 对应空闲内存阈值」映射下发给 lmkd，数据来自 `mOomAdj`（行 384）与 `mOomMinFreeLow`/`mOomMinFreeHigh`（行 390/396），在 `onLmkdConnect`（行 1450）连接建立时下发（Q6）。6 对 `(minfree, adj)` 见 2.0.4 表（0/100/200/250/900/950 档，低配与高配两套 KB 值）。可用内存每跌破一档 minfree，对应 adj 及更高（更易杀）的进程进入候选集，优先回收 adj 最大的进程。
   - **源码证据**：2.0.4 节、2.1 节、2.6 节、Q6。
5. **追问**：低内存时系统除了杀进程还会做什么？`CacheOomRanker` 默认开吗？
   - **答**：`LowMemDetector` 基于内核 PSI 监听内存压力，输出 `ADJ_MEM_FACTOR_*`（`LowMemDetector.java` 行 46/83/90）；`AppProfiler.updateLowMemStateLSP`（行 952）据此计算 `memFactor`，对前台/缓存进程下发 `TRIM_MEMORY_*`（`RUNNING_CRITICAL` 行 1021 / `RUNNING_LOW` 行 1024 / `RUNNING_MODERATE` 行 1027），缓存进程从 `TRIM_MEMORY_COMPLETE` 到 `BACKGROUND` 逐级降级（行 1057-1073），触发应用 `onTrimMemory` 释放资源（Q7）。`CacheOomRanker` 的 `reRankLruCachedAppsLSP`（行 256）按 LRU（0.35f 行 61）/ uses（0.5f 行 65）/ RSS（0.15f 行 69）加权重排，由 `use_oom_re_ranking`（行 39）控制，**默认 false**（行 40）；默认关闭时走经典 `assignCachedAdjIfNecessary`（`OomAdjuster.java` 行 832/912）把 cached 进程平铺到 900-999 档（Q8）。
   - **源码证据**：2.7-2.9 节、Q7、Q8。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`dumpsys` 看到的 adj 和 `/proc` 不一致就是 bug」→ 往往是「已算未下发」的中间态，`OomAdjuster.java` 行 2613 只有变化才下发（8.1 第 1 条、Q10）。
- **反例 2**：「oom_adj 就是内存占用」→ 错，它是优先级分档，900-999 之间任何值都算缓存进程；`CacheOomRanker`（默认关）引入 RSS 权重才是「按占用微调排序」的尝试（8.1 第 2 条、2.8）。
- **反例 3**：「AMS 直接杀内存进程」→ 常规路径是「AMS 算 adj → lmkd → 内核 lowmemorykiller 杀」；AMS 侧的 `ProcessList.remove` 只发 `LMK_PROCREMOVE` 摘除登记（`ProcessList.java` 行 1421，8.1 第 3 条、第 6 章）。
- **反例 4**：「`UNKNOWN_ADJ=1001` 也参与 minfree 映射」→ 不会，`setOomAdj` 遇到直接 return 不下发（`ProcessList.java` 行 1401-1402）（2.0.4、2.1）。
- **反例 5**：「缓存进程一定被平铺到 900-999」→ 仅在 `CacheOomRanker` 默认关闭时如此；开启 `use_oom_re_ranking` 才走重排序（2.8、第 6 章简要说明）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 compute/apply 分离与「有变化才下发」→ 回看 1.4 点 3、2.4、2.5、Q3。
2. 把 `oom_adj` 与 `procState` 混成一套，或说不出各自的下发路径 → 回看 1.4 点 1、3.2 节、Q1。
3. 说不出 lmkd 契约（`LMK_PROCPRIO` / `LMK_TARGET` / `LMK_KILL_OCCURRED`）与「AMS 不直接杀」→ 回看 2.5.1、2.6、Q5、Q6、第 6 章。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把「优先级分档 + 差异下发 + 第三方执行者」迁移到 adj 不变化类排障场景。

**三句话压缩版**：
1. **是什么**：AMS 用 `OomAdjuster` 为每个进程同源算出 `oom_adj`（杀谁，经 lmkd 下发）与 `procState`（后台策略）两套值，并借 `LowMemDetector`/`AppProfiler` 提前预警。
2. **怎么走**：事件 → `updateOomAdjLocked`（行 431）→ `updateOomAdjInnerLSP`（行 754）遍历 LRU（行 814-826）逐进程 `computeOomAdjLSP`（行 1458）按 9 层分支（行 1583-1697）赋 `mCurAdj`/`mCurProcState` → 环检测 `mAdjSeq`（行 1462）→ `assignCachedAdjIfNecessary`（行 832/912）→ `applyOomAdjLSP`（行 2613）差异才 `setOomAdj`（`ProcessList.java` 行 1396）→ `LMK_PROCPRIO` 写 lmkd socket → lmkd 按 `LMK_TARGET`（行 347）的 6 槽 minfree 选受害者 → `LMK_KILL_OCCURRED`（行 355）回 AMS 记 `REASON_LOW_MEMORY`。
3. **为什么/边界**：内核只支持 6 个槽位所以必须先分档；两套值关注点不同；compute/apply 分离减少与内核交互；`mAdjSeq` 防环；PSI 提前 `onTrimMemory` 而非坐等崩溃；杀进程由 lmkd + 内核决定；lmkd.cpp 内部、内核 victim 选择、PSI native、调度组与冻结属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 中间画 `OomAdjuster` 方框：入口 `updateOomAdjLocked`（431）→ `updateOomAdjInnerLSP`（754，循环 814-826）→ `computeOomAdjLSP`（1458）；旁边竖排 9 层分支顺序「1583 → 1595 → 1603 → 1610 → 1619 → 1627 → 1635」，再接修正「1655 可见性 / 1685 前台服务」，并标「1462 防环、1469 setContainsCycle」；右侧画 `ProcessStateRecord` 两格「`mCurAdj` 74」「`mCurProcState` 117」与「`mSetAdj` 80」；向下箭头标「2613 差异才发」→ `ProcessList.setOomAdj`（1396）→ `LMK_PROCPRIO`（1406）→ lmkd socket；左下角写 `LMK_TARGET`（347）+ 6 槽 minfree 表（384-396）；右下角写 `LMK_KILL_OCCURRED`（355）→ `REASON_LOW_MEMORY`；上方支路「`LowMemDetector` 90（PSI）→ `AppProfiler` 952 → `TRIM_MEMORY_*`（1021/1024/1027）→ `onTrimMemory`」；角标 `CacheOomRanker` 默认 false（40）。

**迁移题（换场景仍用同一框架）**：
- 问题：线上发现「某个应用切到后台后 `oom_score_adj` 迟迟不升高」，怎么用本专题框架排查？
- 参考思路：同——先确认 `updateOomAdjLocked` 是否被触发、`computeOomAdjLSP` 命中了哪一层（行 1583-1697）、以及 `mCurAdj` 与 `mSetAdj` 是否不同（行 2613）；不同——可能被前台服务修正到 `PERCEPTIBLE_APP_ADJ = 200`（行 1685-1697）或被 Activity 可见性修正（行 1655-1666），也可能只是已算未下发（`mCurAdj` 与 `/proc` 不一致，8.1 第 1 条）。验证用 `dumpsys activity oom` / `dumpsys activity processes` 与 `/proc/<pid>/oom_score_adj` 交叉比对（Q10、第 4 步）。
- **参考思路的正确性提示**：分支精确行号以 2.0.2 表格为准，本题只引该表给出的范围。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出 9 层分支判定顺序，标出 `OomAdjuster.java` 行 1458 / 1583-1697 / 2613 与 `ProcessList.java` 行 1396 / 1406。
2. 解释「同一 adj 可能对应多个 procState」，并说出 `mCurAdj` 与 `mSetAdj` 的区别以及不下发条件（行 2613）。
3. 给定「某缓存进程被杀但 adj 只有 900」，按 `LMK_TARGET` 6 槽表（行 384-396）→ lmkd PSI 三级（2.5.1）→ `LMK_KILL_OCCURRED`（行 355）给出排查顺序，并举出 `dumpsys` 与 `/proc` 不一致的一种正常原因。

**回到原文补课路径**：
- 官方总纲：回看第 5 章第 1 步与 `OomAdjuster.md` 摘要。
- 常量表与分支表：回看 2.0.2、2.1、第 5 章第 2 步、Q2。
- 计算与下发：回看 2.2-2.5、Q3、Q5、第 5 章第 3 步。
- 依赖环与 lmkd 契约：回看 1.4 点 4、2.0.4、2.5.1、2.6、Q4、Q6。
- 压力联动与参数：回看 2.7-2.10、Q7、Q8、Q9。
- 边界与版本差异：回看第 6 章、第 8 章；衔接 `ams/06_process`、`ams/11_freezer_phantom`、`ams/12_exitinfo`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
