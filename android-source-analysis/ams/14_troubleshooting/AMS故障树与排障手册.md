# AMS 故障树与排障手册（功能 14）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 深度案例库：本文是「症状速查表」；10 个从发现、取证到修复的完整模拟故障复盘见 [perf_debug 深度案例库](../../perf_debug/06_deep_cases/README.md)。

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`ActivityManagerService.java`、`ActivityStarter.java`、`ActivityTaskManagerService.java`、`ActiveServices.java`、`BroadcastQueue.java`、`ContentProviderHelper.java`、`ProcessList.java`、`OomAdjuster.java`、`AnrHelper.java`、`AppErrors.java`、`Watchdog.java`、`CachedAppOptimizer.java`、`AppExitInfoTracker.java`。
> 一句话摘要：AMS 是「进程与组件的决策者」，它的故障很少直接说「我错了」，而是表现为**启动慢、界面不出来、ANR、被杀、广播超时、Provider 卡死**；排障的关键是先用 `dumpsys`、EventLog、`/data/anr`、trace 把证据钉在某一层，再回到 AMS 的决策点。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

AMS 不是单一服务，而是一组协作对象：

- `ActivityManagerService`（`ActivityManagerService.java:474`）：总门面，管进程、ANR、崩溃、OOM adj、服务/广播/Provider 的公共入口。
- `ActivityTaskManagerService`（`ActivityTaskManagerService.java:306`）：Activity/任务栈的实际决策者，AMS 持有它的句柄。
- `ActivityStarter`（`ActivityStarter.java:150`）：一次 `startActivity` 的调度器，`execute`（648）→ `executeRequest`（848）→ `startActivityInner`（1777）。
- `ActiveServices`（`ActiveServices.java:195`）：Service 启动、绑定、前台服务超时。
- `BroadcastQueue`（`BroadcastQueue.java:104`）：广播队列与超时。
- `ContentProviderHelper`（`ContentProviderHelper.java:158`）：Provider 启动与发布等待。
- `ProcessList`（`ProcessList.java:173`）/`OomAdjuster`（`OomAdjuster.java:125`）：进程优先级、OOM adj、杀进程。
- `AnrHelper`（`AnrHelper.java:37`）/`AppErrors`（`AppErrors.java:80`）：ANR 收集、弹框、崩溃处理。
- `Watchdog`（`Watchdog.java:85`）：system_server 卡死监控与重启。

### 1.2 为什么（Why）——为什么需要故障树

1. **AMS 是决策层，不是执行层**：Activity 真正创建在 App 进程，窗口在 WMS，输入在 IMS；AMS 只做「该不该、什么时候、给谁」。
2. **同一症状可能来自四层**：界面不出来的原因可能是 AMS 没拉起进程、WMS 没加窗、SF 没合成、App 自己卡死。
3. **日志跨进程、跨缓冲区**：`logcat`、EventLog、`dumpsys activity`、`/data/anr`、dropbox、trace 各自只覆盖一段。
4. **超时是异步的**：Service 20s/200s、广播 10s/60s、ANR 5s，超时消息由 Handler 投递，现场往往已经过去很久。
5. **厂商定制多**：MTK/车厂的进程保活、冻结、后台限制会改变默认行为，必须用本基线事实校正。

### 1.3 怎么做（How）——五层证据模型

| 层 | 证据 | 能回答什么 |
|---|---|---|
| App 进程 | `logcat`（App tag）、`/data/anr/traces.txt`、tombstone | App 主线程卡在哪、是否崩溃 |
| system_server | `logcat -b system`、`dumpsys activity`、EventLog | AMS 做了什么决策、卡在哪个锁 |
| 内核/低内存 | `dmesg`、`/proc/meminfo`、`lmkd` 日志 | 是否被 LMK 杀、是否内存不足 |
| 图形/窗口 | `dumpsys window`、`dumpsys SurfaceFlinger`、`dumpsys input` | 窗口/ Surface/焦点是否就绪 |
| 系统级 | `dropbox`、`tombstone`、Watchdog 日志、`last_kmsg` | system_server 是否崩溃/重启 |

### 1.4 故障树总图

```mermaid
graph TD
    SYM["症状：启动慢 界面不出 ANR 被杀 广播超时"]
    SYM --> APP["App 层证据 logcat ANR trace"]
    SYM --> SYS["system_server 证据 dumpsys activity EventLog"]
    SYM --> KERN["内核证据 dmesg lmkd meminfo"]
    SYM --> GFX["图形证据 dumpsys window SurfaceFlinger input"]
    APP --> ROOT["定位到具体决策点"]
    SYS --> ROOT
    KERN --> ROOT
    GFX --> ROOT
    ROOT --> FIX["修复 验证 回退"]
```

**评述**：先固定现场，再分层。不要一上来重启设备或清数据，否则证据没了。

---

## 2. 核心代码剖析

### 2.1 知识点一：Activity 启动失败的三段分流

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java 行 648-702、848、1777（实测）
int execute() { ... }                                  // 行 648
private int executeRequest(Request request) { ... }    // 行 848
int startActivityInner(final ActivityRecord r, ...) { ... } // 行 1777
```

**这段在做什么**：`execute` 做权限/调用者校验，`executeRequest` 解析 Intent、找目标、处理 flag，`startActivityInner` 决定任务栈与是否复用。目标进程不存在时，`ActivityTaskManagerService.startProcessAsync`（`ActivityTaskManagerService.java:4808`）异步拉起进程，再由 `attachApplicationLocked`（`ActivityManagerService.java:4766`）绑定。

**常见失败点**：

| 现象 | 证据 | 根因 |
|---|---|---|
| `ActivityNotFoundException` | logcat `ActivityTaskManager` | Intent 无匹配/包不可见 |
| `SecurityException` | logcat + `dumpsys package` | 未导出/权限不足 |
| 一直黑屏 | `dumpsys activity activities` 有 Record 但无 resumed | 进程没起来/绑定超时 |
| 启动到一半返回 | EventLog `am_create_activity` 后无 `am_resume_activity` | 目标 Activity 自己 finish/崩溃 |

### 2.2 知识点二：ANR 的收集与落盘

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 6573-6582（实测）
public void appNotResponding(final String reason) {
    ...
    mAnrHelper.appNotResponding(app, null, app.info, null, null, false, reason); // 行 6582
}

// AnrHelper.java 行 37、77、100
class AnrHelper { ... }                                  // 行 37
void appNotResponding(ProcessRecord anrProcess, ...) { ... } // 行 77
private void startAnrConsumerIfNeeded() { ... }          // 行 100
```

**这段在做什么**：ANR 由 Input/Service/Broadcast 等超时触发，`AnrHelper` 串行消费，抓取各进程栈写入 `/data/anr/`，再由 `AppErrors.handleShowAnrUi`（`AppErrors.java:1095`）决定弹框/杀进程。

**排障要点**：

- `/data/anr/traces.txt` 或 `/data/anr/anr_*` 看主线程栈；
- `dumpsys activity anr` 看最近 ANR 记录；
- EventLog `am_anr` 带 reason 与 PID；
- 如果是 `Input dispatching timed out`，要同时看 IMS 的 focused window。

### 2.3 知识点三：Service/FGS 超时

```java
// ActiveServices.java 行 209-212、675、4153、4353、5733（实测）
static final int SERVICE_TIMEOUT = 20 * 1000 * Build.HW_TIMEOUT_MULTIPLIER; // 行 209
static final int SERVICE_BACKGROUND_TIMEOUT = SERVICE_TIMEOUT * 10;         // 行 212
ComponentName startServiceLocked(...) { ... }                              // 行 675
private String bringUpServiceLocked(...) { ... }                            // 行 4153
private void realStartServiceLocked(...) { ... }                            // 行 4353
void serviceTimeout(ProcessRecord proc) { ... }                             // 行 5733
```

**这段在做什么**：`startServiceLocked` 校验前台服务契约，`bringUpServiceLocked` 判断进程是否存在，`realStartServiceLocked` 跨进程调 `onCreate`，同时投递 `SERVICE_TIMEOUT_MSG`。20s 内没有 `serviceDoneExecuting` 就走 `serviceTimeout`。

**常见失败点**：

- 前台服务没有 `FOREGROUND_SERVICE` 权限或类型不匹配 → 启动即崩；
- `startForeground` 5s/10s 超时 → `Service.startForeground()` 未及时调用；
- 主线程在 `onCreate` 做重活 → 20s 超时 ANR。

### 2.4 知识点四：广播超时

```java
// BroadcastQueue.java 行 104、1145、2078（实测）
public final class BroadcastQueue { ... }                       // 行 104
final void processNextBroadcastLocked(boolean fromMsg, ...) { ... } // 行 1145
final void broadcastTimeoutLocked(boolean fromMsg) { ... }      // 行 2078
```

**这段在做什么**：有序广播逐个派发，每个接收者都要在时限内 `finishReceiver`；超时后 `broadcastTimeoutLocked` 记录 ANR、继续下一个。并行广播不等待，但目标进程不存在时仍要拉起进程。

**排障要点**：

- `dumpsys activity broadcasts` 看队列与超时；
- logcat `BroadcastQueue` 的 `Timeout of broadcast`；
- 常见根因：接收者主线程卡死、`goAsync` 后忘记 `finish`、静态广播拉起大量进程。

### 2.5 知识点五：进程被杀与 OOM adj

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 384-401（实测）
private final int[] mOomAdj = new int[] { ... };          // 行 384
private final int[] mOomMinFreeLow = new int[] { ... };   // 行 390
private final int[] mOomMinFreeHigh = new int[] { ... };  // 行 396
private final int[] mOomMinFree = new int[mOomAdj.length]; // 行 401

// OomAdjuster.java 行 125、399、424
public class OomAdjuster { ... }                          // 行 125
computeOomAdjLSP(app, cachedAdj, topApp, false, now, ...); // 行 399
return applyOomAdjLSP(app, false, now, ...);               // 行 424
```

**这段在做什么**：`computeOomAdjLSP` 按组件状态算 adj，`applyOomAdjLSP` 写回进程；`ProcessList` 用六档 minfree 与 adj 决定 LMK 杀谁。车厂改保活/白名单，本质是改 adj 或 minfree。

**排障要点**：

- `dumpsys activity processes | grep -E "adj|oom"` 看目标进程 adj；
- `dmesg | grep -i lmkd` 看是否被 LMK 杀；
- `dumpsys meminfo` 看内存压力；
- 不要只看 `oom_adj`，本基线是 `mOomAdj` 六档。

### 2.6 知识点六：Provider 启动死锁

```java
// ContentProviderHelper.java 行 100、158、318（实测）
private final ArrayList<ContentProviderRecord> mLaunchingProviders = new ArrayList<>(); // 行 100
private ContentProviderHolder getContentProviderImpl(...) { ... } // 行 158
checkTime(startTime, "getContentProviderImpl: before resolveContentProvider"); // 行 318
```

**这段在做什么**：Provider 未启动时，AMS 解析 provider、拉起目标进程，并把请求挂进 `mLaunchingProviders` 等待 `publishProvider`。如果目标进程启动时又反向依赖调用方，就可能死锁。

**排障要点**：

- `dumpsys activity providers` 看 `mLaunchingProviders` 与 publishing；
- ANR trace 里常见 `ContentProvider` 等待；
- 根因多为「Application.onCreate 里跨进程调用另一个 Provider」。

### 2.7 知识点七：system_server Watchdog

```java
// frameworks/base/services/core/java/com/android/server/Watchdog.java 行 85、751、662（实测）
public class Watchdog implements Dumpable { ... }  // 行 85
private void run() { ... }                         // 行 751
void rebootSystem(String reason) { ... }           // 行 662
```

**这段在做什么**：Watchdog 定期检查 system_server 的 Monitor 锁；超时先 dump 各线程栈，再 kill/reboot。日志里出现 `WATCHDOG KILLING SYSTEM PROCESS` 就是它。

**排障要点**：

- `logcat -b system | grep Watchdog`；
- `/data/anr/` 或 `dropbox` 里的 watchdog 记录；
- 看被卡住的锁与持锁线程，不要只看被杀进程。

### 2.8 知识点八：冻结、Phantom 与 ExitInfo

```java
// CachedAppOptimizer.java 行 61、717、1045（实测）
public final class CachedAppOptimizer { ... }       // 行 61
freezeAppAsyncLSP(process);                         // 行 717
void freezeAppAsyncLSP(ProcessRecord app) { ... }   // 行 1045

// AppExitInfoTracker.java 行 98
public final class AppExitInfoTracker { ... }       // 行 98
```

**这段在做什么**：缓存进程被冻结（cgroup freezer）以省电；PhantomProcess 由系统托管；ExitInfo 记录进程死亡原因。车厂「后台保活/不被冻结」的定制都落在这里。

**排障要点**：

- `dumpsys activity processes | grep -i frozen`；
- `dumpsys activity exit-info <包名>`；
- 被冻结的进程不响应 Binder，表现为「调用超时」而不是崩溃。

### 2.9 知识点九：EventLog 关键事件速查

`logcat -b events` 是 AMS 排障的「时间线」，比普通 logcat 更完整、更少噪声。常用 tag：

| EventLog tag | 含义 | 排障用途 |
|---|---|---|
| `am_proc_start` | 进程启动 | 确认 AMS 是否拉起目标进程 |
| `am_proc_died` | 进程死亡 | 区分正常退出/被杀 |
| `am_kill` | AMS 主动杀进程 | 看 reason 与 adj |
| `am_anr` | ANR | 看 reason、PID、超时类型 |
| `am_crash` | 崩溃 | 看异常类型与进程 |
| `am_create_activity` | Activity 创建 | 启动链起点 |
| `am_resume_activity` | Activity resumed | 判断是否真正显示 |
| `am_destroy_activity` | Activity 销毁 | 生命周期排查 |
| `am_freeze` / `am_unfreeze` | 冻结/解冻 | 后台无响应排查 |
| `am_low_memory` | 低内存 | 与 LMK 时间对齐 |

**用法**：先按时间窗口过滤（`-T`/`-t`），再把 `am_anr`/`am_kill` 与 `dumpsys` 快照对齐；不要只看 App 自己的 logcat。

---

## 3. 执行流程（排障决策 Mermaid）

```mermaid
sequenceDiagram
    participant U as 用户/测试
    participant D as dumpsys/EventLog
    participant L as logcat/ANR
    participant A as AMS 决策点
    participant K as 内核/lmkd
    U->>D: 复现并立即抓 dumpsys activity
    D-->>U: 组件/进程/队列/adj 快照
    U->>L: 抓 system 与 App 日志
    L-->>U: ANR/异常/超时关键字
    U->>A: 对照 ActivityStarter/ActiveServices/BroadcastQueue
    A-->>U: 定位到具体分支
    U->>K: 查 dmesg lmkd meminfo
    K-->>U: 排除/确认被杀
```

**评述**：顺序不能反。先抓快照，再看日志，最后才改代码。

---

## 4. 典型故障 Top 10 与排查答案

### Q1. 点击图标后一直黑屏，怎么定位？
**现象**：桌面点击无响应或黑屏。
**证据**：`dumpsys activity activities | grep -E "mResumedActivity|topResumedActivity"`、`dumpsys activity processes`、logcat `ActivityTaskManager`。
**根因**：目标进程没起来、`bindApplication` 超时、Activity 在 `onCreate` 卡死、WMS 没加窗。
**处理**：先看有没有 `ActivityRecord`；有 Record 无 resumed → 查进程；有进程无窗口 → 转 WMS。

### Q2. ANR 日志在哪里，怎么看？
**现象**：弹「应用无响应」。
**证据**：`/data/anr/traces.txt`、`/data/anr/anr_*`、`dumpsys activity anr`、EventLog `am_anr`。
**根因**：主线程等锁/IO/Binder、Input 分发超时、Service/广播超时。
**处理**：看主线程栈顶与锁持有者；Input 超时要同时看 focused window。

### Q3. Service 启动报 `ForegroundServiceDidNotStartInTimeException`？
**现象**：前台服务启动后崩溃。
**证据**：logcat `ActivityManager`、`dumpsys activity services`。
**根因**：`startForeground` 未在时限内调用，或通知渠道/权限不合法。
**处理**：检查 `startForeground` 调用时机、`FOREGROUND_SERVICE_*` 权限与类型。

### Q4. 广播接收者没收到，怎么查？
**现象**：`sendBroadcast` 后无回调。
**证据**：`dumpsys activity broadcasts`、logcat `BroadcastQueue`。
**根因**：静态注册被包可见性过滤、进程被冻结、接收者超时被跳过、权限不匹配。
**处理**：看队列是否有该广播；看目标包是否被停止/冻结；看 `BroadcastFilter` 权限。

### Q5. 进程总是被杀，是 LMK 还是 AMS？
**现象**：后台进程频繁消失。
**证据**：`dmesg | grep lmkd`、`dumpsys activity processes`、`dumpsys meminfo`。
**根因**：adj 过低、minfree 触发 LMK、厂商保活策略、内存泄漏。
**处理**：先确认杀进程者；LMK 看 minfree/adj，AMS 看 `killAppProcessLocked`。

### Q6. Provider 启动卡死/ANR 怎么查？
**现象**：跨进程 Provider 调用卡住。
**证据**：`dumpsys activity providers`、ANR trace、`mLaunchingProviders`。
**根因**：目标进程启动时反向依赖调用方、Provider `onCreate` 做重活、publish 超时。
**处理**：拆掉启动期跨进程依赖；Provider 初始化异步化。

### Q7. system_server Watchdog 重启，怎么找元凶？
**现象**：设备重启，日志有 `WATCHDOG KILLING SYSTEM PROCESS`。
**证据**：`logcat -b system`、`dropbox`、Watchdog dump。
**根因**：system_server 某把锁被长时间持有、Binder 调用卡死、SF/IMS 卡住。
**处理**：看 Watchdog dump 的持锁线程与等待链，不要只看被杀进程。

### Q8. 应用被冻结后 Binder 调用超时？
**现象**：后台 App 调用无响应，但进程还在。
**证据**：`dumpsys activity processes | grep -i frozen`、`dumpsys activity exit-info`。
**根因**：cgroup freezer 冻结、App 进入 cached、厂商省电策略。
**处理**：把关键服务提为前台服务/加白名单；确认是否被冻结而非崩溃。

### Q9. 多用户下 App 启动失败？
**现象**：切换用户后 App 不可用。
**证据**：`pm list packages --user <id>`、`dumpsys activity processes --user <id>`。
**根因**：包未安装到该用户、用户未解锁、组件在该用户被禁用。
**处理**：确认 per-user 安装状态与 `PackageUserState`，再查 AMS 的 user 启动流程。

### Q10. 怎么证明不是 AMS 的问题？
**现象**：业务方认定 AMS 卡住。
**证据**：AMS 线程栈、`dumpsys activity` 时间戳、EventLog、trace。
**根因**：可能是 App/WMS/SF/IMS/内核。
**处理**：给出「AMS 在何时做了什么决策」的链路证据；若 AMS 在等 Binder/WMS/SF，明确下游。

---

## 5. 新手阅读指引

#### 第 1 步：先建立五层证据模型
- **读什么**：本文 1.3、1.4。
- **为什么读**：决定你先抓什么，而不是盲目重启。
- **答案要点**：App/system_server/内核/图形/系统级各看什么。
- **自测问题**：黑屏但进程存在，先看哪两层？

#### 第 2 步：读 Activity 启动三段
- **读什么**：`ActivityStarter.java:648/848/1777`、`ActivityTaskManagerService.java:4808`、`ActivityManagerService.java:4766`。
- **为什么读**：启动失败的分流都在这。
- **答案要点**：execute 校验、executeRequest 解析、startActivityInner 定栈、startProcessAsync 拉进程。
- **自测问题**：`ActivityRecord` 存在但没有 resumed，说明卡在哪？

#### 第 3 步：读超时与 ANR
- **读什么**：`ActiveServices.java:209/5733`、`BroadcastQueue.java:2078`、`AnrHelper.java:37/77`、`AppErrors.java:1095`。
- **为什么读**：ANR 是 AMS 排障最高频的现场。
- **答案要点**：20s/200s、10s/60s、ANR 落盘与弹框。
- **自测问题**：`/data/anr` 没有新文件，可能是什么原因？

#### 第 4 步：读进程与内存
- **读什么**：`ProcessList.java:384-401`、`OomAdjuster.java:399/424`、`CachedAppOptimizer.java:1045`。
- **为什么读**：被杀/冻结/保活都在这。
- **答案要点**：adj 六档、minfree、freezer。
- **自测问题**：进程消失但无 tombstone，先查什么？

#### 动手验证
```bash
adb shell dumpsys activity activities
adb shell dumpsys activity processes
adb shell dumpsys activity services
adb shell dumpsys activity broadcasts
adb shell dumpsys activity providers
adb shell dumpsys activity anr
adb logcat -b system -s ActivityManager ActivityTaskManager BroadcastQueue
adb shell cat /data/anr/traces.txt
```

---

## 6. 边界说明

**深入分析**：Activity/Service/广播/Provider 的 AMS 决策、ANR 收集、OOM adj、Watchdog、冻结。

**简要说明**：WMS 的窗口层级与 SF 合成只在「界面不出」的交叉场景点到；IMS 的输入分发只看 focused window 与 ANR 相关性；LMK 内核策略只讲现象，不展开内核实现。

**明确不做**：不把厂商私有保活/冻结策略当 AOSP 事实；不声称某个 `dumpsys` 字段在所有基线一致。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["AMS 故障树"]
    SELF --> ATMS["ATMS 与 ActivityStarter"]
    SELF --> SVC["ActiveServices"]
    SELF --> BC["BroadcastQueue"]
    SELF --> CP["ContentProviderHelper"]
    SELF --> PROC["ProcessList 与 OomAdjuster"]
    SELF --> ANR["AnrHelper 与 AppErrors"]
    SELF --> WD["Watchdog"]
    SELF --> WMS["WMS 窗口"]
    SELF --> IMS["IMS 输入"]
    SELF --> PKMS["PKMS 包与权限"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| ATMS | Activity 启动/任务栈 | `ActivityStarter.java:648/848/1777` | 启动分流 |
| ActiveServices | Service 生命周期 | `ActiveServices.java:675/4153/4353` | 启动/绑定/超时 |
| BroadcastQueue | 广播派发 | `BroadcastQueue.java:1145/2078` | 队列与超时 |
| ContentProviderHelper | Provider 发布 | `ContentProviderHelper.java:158` | 启动/等待 |
| ProcessList/OomAdjuster | 进程优先级 | `ProcessList.java:384-401`、`OomAdjuster.java:399/424` | adj/minfree |
| WMS/IMS | 窗口/输入 | `WindowManagerService`、`InputDispatcher` | 界面/焦点 |
| PKMS | 包/权限 | `PackageManagerService` | 组件可见性 |

---

## 8. 教学专家补充

### 8.1 易错点

1. **把「黑屏」都归给 AMS**：进程在、窗口在、Surface 在，可能只是 SF 没合成。
2. **只看 logcat 不看 EventLog**：`am_anr`、`am_proc_died`、`am_kill` 在 EventLog 更完整。
3. **把 `oom_adj` 当唯一指标**：本基线是 `mOomAdj` 六档 + minfree + freezer。
4. **ANR 只看主线程**：Binder 线程池耗尽、锁持有者、Input 分发都可能。
5. **重启设备再查**：现场丢了，`/data/anr` 和 dropbox 可能被覆盖。

### 8.2 调试入口

```bash
adb shell dumpsys activity
adb shell dumpsys activity processes
adb shell dumpsys activity services
adb shell dumpsys activity broadcasts
adb shell dumpsys activity providers
adb shell dumpsys activity anr
adb shell dumpsys activity exit-info <包名>
adb shell dumpsys meminfo <包名>
adb logcat -b events | grep -E "am_anr|am_proc_died|am_kill|am_crash"
adb shell cat /data/anr/traces.txt
```

### 8.3 版本差异

- Android 13 的 Activity 启动主体在 `ActivityTaskManagerService`/`ActivityStarter`（`server/wm/`），不在旧版 `server/am/`。
- `AnrHelper` 是 Android 11+ 的串行 ANR 消费者；旧版直接在主线程处理。
- `CachedAppOptimizer` 的 freezer 在 Android 11+ 才成熟；车厂定制可能改写默认策略。
- `AppExitInfoTracker` 是 Android 11+ 的 ExitInfo 数据源。

### 8.4 面试陷阱

- **陷阱**：「ANR 就是主线程卡住」——还可能是 Input/Service/Broadcast 超时或 Binder 阻塞。
- **陷阱**：「进程被杀就是 LMK」——也可能是 AMS 的 `killAppProcessLocked`、厂商保活、崩溃。
- **高分思路**：先给「层 → 证据 → 决策点」三段，再给一条真实 `dumpsys` 输出，最后说怎么验证修复。

### 8.5 与其他专题的衔接

- Activity 生命周期细节见 `ams/02_activity_lifecycle`。
- Service/FGS 见 `ams/03_service_lifecycle`、`ams/10_fgs_bgstart`。
- 广播/Provider 见 `ams/04_broadcast`、`ams/05_contentprovider`。
- 进程/OOM/ANR 见 `ams/06_process`、`ams/07_memory_oom`、`ams/08_error_anr`。
- 冻结/ExitInfo 见 `ams/11_freezer_phantom`、`ams/12_exitinfo`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 本节把「背过一些 dumpsys 命令」推进到「能用五层证据模型定位到某个决策点」：先用 ZPD 定位缺口，再用费曼三轮逐层压实；每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
| --- | --- | --- | --- |
| 已会区（独立完成） | 会用 `dumpsys activity` 与 `logcat` 看进程和 Activity；遇黑屏/ANR 知道先抓日志再动手 | 不看本文能说出「为什么不能一上手就重启设备」 | 答不出先回 1.2 与 1.4 评述 |
| 最近发展区（借力可学会） | 五层证据模型、Activity 启动三段（`execute` / `executeRequest` / `startActivityInner`）、`startProcessAsync` 与 `attachApplicationLocked`、Service 20s/200s 与 `serviceTimeout`、ANR 落盘链路（`AnrHelper` + `/data/anr` + EventLog）、`dumpsys activity` 各子命令与 `am_anr` / `am_kill` 字段 | 能借 2.1-2.4 的锚点，对一个症状说出「先抓哪层证据、再对照哪个决策点」 | 先读第 1.3 与 2.1-2.4 → 合上口述 → 卡壳处只回看对应小节 |
| 超出当前区（暂不要求） | WMS / SF / IMS 内部排障、lmkd 内核参数调优、厂商定制差异（8.5 已给衔接） | 知道它们属于「图形 / 内核 / 厂商」边界即可 | 读第 6 章与 8.5；各专题见 `ams/02`、`ams/07`、`sf/` |

**先行组织者（读前 30 秒）**：把排障想成「五层楼验尸」——App 层、system_server 层、内核层、图形层、系统级各有一份证据；先固定现场再分层，永远从「事件时间线」倒推到「决策点」；一重启或清数据，`/data/anr` 和 dropbox 可能被覆盖，证据就没了。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `ActivityStarter.java` 行 648 的 `execute` → 行 848 的 `executeRequest` → 行 1777 的 `startActivityInner`：Activity 启动三段分流。
2. `ActiveServices.java` 行 209 / 212 的 20s / 200s 超时与行 5733 的 `serviceTimeout`。
3. `AnrHelper.java` 行 77 的 `appNotResponding` 与 `ActivityManagerService.java` 行 6582 的入口转发；`AppErrors.java` 行 1095 的 `handleShowAnrUi` 决定弹框/杀进程。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借五层证据模型起步）**：不用 Binder、adj 这些词，把「应用起不来/卡死/被杀，怎么不靠猜就能找到是哪一层的锅」讲明白。

**我的 30 秒人话版**：
> 系统里应用起不来、卡死、被杀，表面看都一样，其实分属不同层：可能是决定层没把进程拉起来，可能是窗口没加上，可能是画面没合成，也可能是内存不够被杀。排查就是先抓现场（当前状态、事件时间线、现场栈），按应用、系统服务、内核、图形、系统五层一一对照，把证据钉到某一层的某个决定点。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
| --- | --- | --- |
| 黑屏但进程在，先看哪 | `dumpsys activity activities` 的 `mResumedActivity` / `topResumedActivity`；`ActivityStarter.java` 行 648 / 848 / 1777 三段 | 有 `ActivityRecord` 无 resumed → 查进程（`startProcessAsync` ATMS 行 4808、`attachApplicationLocked` AMS 行 4766）；有进程无窗口 → 转 WMS |
| ANR 日志在哪、怎么看 | `/data/anr/traces.txt` 或 `/data/anr/anr_*`、`dumpsys activity anr`、EventLog `am_anr`；`AnrHelper.java` 行 37 / 77 / 100 | 入队后串行消费抓栈，`AppErrors.handleShowAnrUi` 行 1095 决定弹框或杀；`am_anr` 只是摘要 |
| 进程被杀是 LMK 还是 AMS | `dmesg` 过滤 `lmkd`、`dumpsys activity processes`、`dumpsys meminfo` | 先确认杀进程者；LMK 看 minfree/adj，AMS 看 `killAppProcessLocked`（Q5） |
| 系统自己倒了怎么办 | `logcat -b system`、dropbox、Watchdog dump；关键字 `WATCHDOG KILLING SYSTEM PROCESS` | 看 Watchdog dump 的持锁线程与等待链，不要只看被杀进程（Q7） |

**本轮过关标准**：合上文档，能说出五层证据各看什么、Activity 启动三段的三个方法名、四类超时/ANR 证据各在哪个文件。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 6 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么顺序必须是「先抓快照、再看日志、最后改代码」？
   - **答**：第 3 章评述明确说顺序不能反；快照是故障后不可重现的状态，重启或清数据会丢失现场，且 `AppErrors.handleShowAnrUi` 之后状态可能已变化。
   - **源码证据**：第 3 章评述与 1.3 五层证据模型；8.1 第 5 条「重启设备再查」。
2. **追问**：Service 超时与 FGS 超时怎么区分？
   - **答**：Service 超时看 `ActiveServices.java` 行 209 / 212 的 20s / 200s 与 `serviceTimeout` 行 5733；FGS 启动超时是 `ForegroundServiceDidNotStartInTimeException`，查 `startForeground` 是否按时调用与通知渠道/权限是否合法（Q3）。
   - **源码证据**：`ActiveServices.java` 行 209、行 212、行 5733；Q3；2.3 节。
3. **追问**：Provider 卡死为什么是「先杀后 ANR」？
   - **答**：Provider 启动时反向依赖调用方或 `onCreate` 做重活会导致 publish 超时；排查看 `dumpsys activity providers`、`mLaunchingProviders` 与 ANR trace，处理方向是拆掉启动期跨进程依赖、初始化异步化。
   - **源码证据**：Q6 的证据与处理；1.1 对 `ContentProviderHelper`（`ContentProviderHelper.java:158`）的职责界定。
4. **追问**：怎么证明「不是 AMS 的锅」？
   - **答**：给出「AMS 在何时做了什么决策」的链路证据：AMS 线程栈、`dumpsys activity` 时间戳、EventLog、trace；若 AMS 在等 Binder / WMS / SF，就明确下游。
   - **源码证据**：Q10 的证据与处理；8.4 高分思路「层 → 证据 → 决策点」。
5. **追问**：多用户下 App 起不来要查什么？
   - **答**：`pm list packages --user <id>` 与 `dumpsys activity processes --user <id>`；确认包是否安装到该用户、用户是否已解锁、组件是否在该用户被禁用，再看 AMS 的 user 启动流程。
   - **源码证据**：Q9；8.5 的多用户衔接（`ams/09_multiuser`）。
6. **追问**：冻结导致的 Binder 调用超时怎么识别？
   - **答**：`dumpsys activity processes` 过滤 `frozen`、`dumpsys activity exit-info`；根因是 cgroup freezer 冻结、App 进入 cached 或被省电策略冻结；处理是提前台服务或加白名单，先确认是被冻结而非崩溃。
   - **源码证据**：Q8；8.5 指向 `ams/11_freezer_phantom`、`ams/12_exitinfo`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「黑屏一定是 AMS 没拉起进程」→ 也可能是 Activity 在 `onCreate` 卡死或 WMS 没加窗；8.1 第 1 条还补了 SF 没合成的可能（Q1）。
- **反例 2**：「进程消失就是 LMK 杀的」→ 也可能是 AMS 的 `killAppProcessLocked`、厂商保活或崩溃（8.4 面试陷阱；Q5）。
- **反例 3**：「ANR 就是主线程卡住」→ 还可能是 Input / Service / Broadcast 超时或 Binder 阻塞（8.4 面试陷阱）；Q2 的 `Input dispatching timed out` 要同时看 focused window。
- **反例 4**：「只看 logcat 就够了」→ 错，`am_anr`、`am_proc_died`、`am_kill` 在 EventLog 更完整（8.1 第 2 条）。
- **反例 5**：「重启后再查也一样」→ 错，现场丢了，`/data/anr` 和 dropbox 可能被覆盖（8.1 第 5 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出五层证据各看什么、先抓哪层 → 回看 1.3 与 1.4。
2. 分不清 `ActivityStarter.java` 行 648 / 848 / 1777 各自做什么 → 回看 2.1 与 第 5 章第 2 步。
3. 只会说「ANR 看 trace」，说不出 `AnrHelper.java` 行 77 与 `/data/anr` 的关系 → 回看 2.2 与 Q2。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 AMS 排障，并能把「层 → 证据 → 决策点」迁移到任意一个启动慢/ANR/被杀类故障。

**三句话压缩版**：
1. **是什么**：AMS 是决策层，故障表现为启动慢、界面不出、ANR、被杀、广播超时、Provider 卡死，排障核心是先用 `dumpsys`、EventLog、`/data/anr`、trace 把证据钉在某一层。
2. **怎么走**：先抓 `dumpsys activity` 快照与 EventLog 时间线 → 对照 `ActivityStarter` 三段（行 648 / 848 / 1777）与 `ActiveServices` 超时（行 209 / 212、行 5733）→ 看 `/data/anr` 主线程栈与 `am_anr` / `am_kill` 的 reason → 再用 `dmesg`、`dumpsys meminfo` 排除内核/内存。
3. **为什么/边界**：顺序不能反（先快照再日志再代码）；同一症状可能来自 App / system_server / 内核 / 图形四层；厂商定制会改变默认行为，需用本基线事实校正（1.2 第 5 条）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左侧画四个症状方框（黑屏/启动慢、ANR、被杀、广播超时）→ 中间一列五层证据（App、system_server、内核、图形、系统级）→ 右侧写决策点：`ActivityStarter` 行 648/848/1777、`ActiveServices.java` 行 5733、`AnrHelper.java` 行 77、`AppErrors.java` 行 1095；底部写取证顺序：`logcat -b events` → `dumpsys activity` → `/data/anr` → `dumpsys meminfo`。

**迁移题（换场景仍用同一框架）**：
- 问题：现象是「后台进程频繁被杀」，按「层 → 证据 → 决策点」怎么给出排查方案？
- 参考思路：先看 EventLog 的 `am_kill` reason 与 `am_proc_died` 的死前 adj：`low memory` 指向 lmkd（`dmesg | grep lmkd`、`dumpsys meminfo` 与 minfree），`stop` / `empty` 指向 AMS 生命周期，`am_crash` 指向崩溃；再看 `dumpsys activity processes` 的 `adj` 与 `dumpsys activity exit-info <包名>`（8.2 命令）。处理方向不要盲目提 adj（8.2 案例二结论：降内存 / 调 minfree / 修生命周期）。冻结类原因见 `ams/11_freezer_phantom`。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档画出五层证据模型与四类症状的对照，并说出每层一条命令。
2. 说明 `ActivityStarter.java` 三段（行 648 / 848 / 1777）与 `startProcessAsync`（ATMS 行 4808）、`attachApplicationLocked`（AMS 行 4766）在启动失败分流中的作用。
3. 给定「黑屏 + 有 `ActivityRecord` 无 resumed」，按第 2 章 2.1 的失败点表与第 4 章 Q1 给出定位顺序。

**回到原文补课路径**：
- 证据模型与故障树：回看 1.3-1.4。
- 启动三段与失败点：回看 2.1、第 5 章第 2 步、Q1。
- ANR / Service / Provider：回看 2.2-2.3 与 Q2、Q3、Q6。
- 进程 / 内存 / 冻结 / 多用户：回看 Q5、Q8、Q9、Q10 与第 5 章第 4 步。
- 易错点与陷阱：回看 8.1、8.4。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
