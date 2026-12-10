# AMS 调试手册（功能 16）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测。
> 核心文件：`ActivityManagerService.java`、`ActivityManagerShellCommand.java`、`ProcessList.java`、`OomAdjuster.java`、`AnrHelper.java`、`AppErrors.java`、`EventLogTags.logtags`。
> 一句话摘要：AMS 调试的核心是**把「进程状态、Activity 状态、ANR/Kill 事件、系统负载」四条证据对齐**；`dumpsys activity` 给当前快照，EventLog 给时间线，`/data/anr` 给现场。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

AMS 管 Activity/Service/广播/Provider/进程/内存优先级/ANR。调试对象不是一个类，而是「状态 + 事件 + 现场」：

- 状态：`dumpsys activity`；
- 事件：EventLog（`am_proc_start`/`am_proc_died`/`am_anr`/`am_kill`/`am_crash`）；
- 现场：`/data/anr/traces.txt`、tombstone、`dumpsys meminfo`。

### 1.2 为什么不能只看 logcat

logcat 是采样，EventLog 是结构化事件；ANR 的 Java 栈在 `/data/anr`，logcat 只有摘要。三者缺一不可。

### 1.3 调试入口地图

```mermaid
graph TD
    S["现象: 卡死/被杀/ANR/起不来"]
    D["dumpsys activity"]
    E["EventLog"]
    A["/data/anr 与 tombstone"]
    M["dumpsys meminfo 与 cpuinfo"]
    S --> D --> E --> A --> M
```

---

## 2. 核心代码剖析

### 2.1 知识点一：`dumpsys activity` 的入口

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 9405 实测
protected void dump(FileDescriptor fd, PrintWriter pw, String[] args) {
    PriorityDump.dump(mPriorityDumper, fd, pw, args);
}
```

`dumpEverything`（行 9409）按顺序输出：constants、OomAdjuster 设置、PendingIntent、广播、Provider、权限、Service、Process、Activity 等。

**常用子命令**：

| 命令 | 用途 |
|---|---|
| `dumpsys activity` | 摘要：当前 Activity/进程 |
| `dumpsys activity activities` | Activity 栈与状态 |
| `dumpsys activity processes` | 进程列表、oom adj、procState |
| `dumpsys activity services` | Service 与连接 |
| `dumpsys activity broadcasts` | 广播队列与历史 |
| `dumpsys activity providers` | Provider 状态 |
| `dumpsys activity anr` | ANR 相关状态（若可用） |
| `dumpsys activity oom` | OOM adj 调试 |
| `dumpsys activity settings` | AMS 配置 |

### 2.2 知识点二：`dumpsys activity processes` 的关键字段

| 字段 | 含义 | 异常判断 |
|---|---|---|
| `Proc #N: adj=... state=...` | 进程优先级/状态 | adj 高但前台 → 优先级算错 |
| `oom: max=... cur=...` | LMK 阈值/当前 | 频繁触顶 → 内存压力 |
| `PERS`/`TOP`/`FG`/`VIS`/`CACHED` | 进程组 | 与业务预期不符 |
| `lastPss`/`lastSwapPss` | 内存 | 泄漏/膨胀 |
| `Activities:` | 进程内 Activity | 与 `dumpsys activity activities` 对齐 |
| `Services:` | 进程内 Service | 前台服务是否超时 |

### 2.3 知识点三：EventLog 是时间线

```text
# frameworks/base/services/core/java/com/android/server/am/EventLogTags.logtags 行 17-56 实测
30008 am_anr (User|1|5),(pid|1|5),(Package Name|3),(Flags|1|5),(reason|3)
30011 am_proc_died (User|1|5),(PID|1|5),(Process Name|3),(OomAdj|1|5),(ProcState|1|5)
30014 am_proc_start (User|1|5),(PID|1|5),(UID|1|5),(Process Name|3),(Type|3),(Component|3)
30023 am_kill (User|1|5),(PID|1|5),(Process Name|3),(OomAdj|1|5),(Reason|3)
30039 am_crash (User|1|5),(PID|1|5),(Process Name|3),(Flags|1|5),(Exception|3),(Message|3),(File|3),(Line|1|5)
```

**读法**：

```bash
adb logcat -b events -v threadtime | grep -E "am_anr|am_proc_died|am_kill|am_crash|am_proc_start"
```

- `am_kill` 的 Reason 说明谁杀的（LMK、AMS、用户）；
- `am_proc_died` 的 OomAdj/ProcState 是死前优先级；
- `am_anr` 的 reason 是 ANR 类型（Input dispatching timed out、Broadcast of Intent 等）。

### 2.4 知识点四：ANR 现场在 `/data/anr`

```bash
adb root
adb shell ls -l /data/anr/
adb pull /data/anr/traces.txt
adb shell dumpsys activity processes > processes.txt
```

`traces.txt` 里看：

1. `----- pid XXXX at ... -----` 找到目标进程；
2. `"main" prio=... tid=1` 主线程栈；
3. `State: RUNNABLE/BLOCKED/WAITING`；
4. `at ...` 栈顶是否锁/IO/Binder 调用。

**注意**：ANR 时系统可能只 dump 一部分进程；`dalvik.vm.stack-trace-file`/`persist.sys.anr.*` 影响落盘策略。

### 2.5 知识点五：进程被杀先分「谁杀的」

| 来源 | 证据 | 处理方向 |
|---|---|---|
| LMK | `am_kill` Reason 含 `low memory`；`dumpsys meminfo` 紧张 | 降内存/调 minfree |
| AMS 主动 | `am_kill` Reason 含 `stop`/`remove task`/`empty` | 查业务生命周期 |
| 用户 | `am_kill` Reason `user request`/`force stop` | 正常 |
| Crash | `am_crash` + tombstone | 查栈 |
| Watchdog | `Watchdog` 日志 + system_server 重启 | 查阻塞 |

### 2.6 知识点六：FGS/广播超时的证据链

- FGS 超时：`ActiveServices` 日志 + `am_anr` reason 含 `ForegroundServiceDidNotStartInTime`；
- 广播超时：`BroadcastQueue` 日志 + `am_anr` reason 含 `Broadcast of Intent`；
- 两者都不是「App 主线程卡」的唯一解释，要结合 `/data/anr` 主线程栈。

---

## 3. 调试流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant U as 复现问题
    participant E as EventLog
    participant D as dumpsys activity
    participant A as /data/anr
    participant M as meminfo
    U->>E: 先看 am_anr am_kill am_crash 时间线
    U->>D: 再看进程与 Activity 快照
    U->>A: 拉 ANR 现场主线程栈
    U->>M: 看内存与 CPU
    E-->>U: 谁在何时做了什么
    D-->>U: 当前状态
    A-->>U: 卡在哪一行
    M-->>U: 资源是否紧张
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. `dumpsys activity` 最该看哪几段？
**常考厂商**：小米 / OPPO
**考点**：AMS dump
**答案**：
- `activities` 看栈与 `mResumedActivity`；`processes` 看 oom adj/procState；`services` 看 FGS；`broadcasts` 看队列。
- 先看时间线（EventLog）再看快照，避免「快照是恢复后的状态」。
- **加分项**：`dumpsys activity processes` 的 `Proc #` 与 EventLog 的 PID 对齐。

### Q2. ANR 日志在哪里？怎么看？
**常考厂商**：华为 / 字节
**考点**：ANR 现场
**答案**：
- `/data/anr/traces.txt`（或按属性分文件），`am_anr` 只是摘要。
- 找 `"main"` 线程栈，看 `State` 与栈顶；再看锁持有者。
- **加分项**：`dumpsys activity processes` 对照进程状态；`dumpsys meminfo` 排除内存压力。

### Q3. 进程被杀，怎么区分 LMK 和 AMS？
**常考厂商**：vivo / 车厂
**考点**：kill 来源
**答案**：
- `am_kill` 的 Reason：`low memory` 是 LMK；`stop`/`remove task` 是 AMS；`user request` 是用户。
- `am_proc_died` 的 OomAdj/ProcState 是死前状态。
- **加分项**：`dumpsys meminfo` 看当时内存；`/sys/module/lowmemorykiller/parameters/minfree` 看阈值。

### Q4. `am_anr` 的 reason 有哪些？
**常考厂商**：OPPO / 美团
**考点**：ANR 分类
**答案**：
- Input dispatching timed out、Broadcast of Intent、Service execution、ContentProvider publish、FGS did not start。
- 不同 reason 对应不同超时/证据：输入看 InputDispatcher，广播看 BroadcastQueue，Service 看 ActiveServices。
- **加分项**：reason 只是入口，最终仍要看主线程栈。

### Q5. `dumpsys activity processes` 的 adj/procState 怎么读？
**常考厂商**：Google / 腾讯
**考点**：进程优先级
**答案**：
- adj 越小越重要；procState 表示进程状态（TOP/FG/VIS/CACHED）。
- `PERS`/`TOP` 与业务预期不符，先查 Activity/Service 状态。
- **加分项**：`OomAdjuster` 的计算依赖 Activity/Service/Provider/广播，别只看 adj 数值。

### Q6. FGS 超时怎么定位？
**常考厂商**：车厂 / 荣耀
**考点**：前台服务
**答案**：
- `am_anr` reason 含 `ForegroundServiceDidNotStartInTime`；`ActiveServices` 日志给服务名。
- 查 `startForeground` 是否在超时内调用、通知渠道是否合法。
- **加分项**：Android 14+ FGS 类型/权限更严，见 `ams/15_version_diff`。

### Q7. 广播没收到怎么查？
**常考厂商**：小米 / 比亚迪
**考点**：广播队列
**答案**：
- `dumpsys activity broadcasts` 看队列、历史、接收者；
- EventLog `am_broadcast_*`（若可用）看派发；
- 检查静态注册/动态注册、exported、权限、后台限制。
- **加分项**：有序广播/并行广播的队列不同。

### Q8. system_server Watchdog 重启怎么找元凶？
**常考厂商**：华为 / 车厂
**考点**：Watchdog
**答案**：
- logcat 搜 `Watchdog`、`Blocked in`、`*** WATCHDOG KILLING SYSTEM PROCESS`；
- `/data/anr` 看 system_server 各线程栈；
- 常见：锁持有、Binder 阻塞、Handler 消息过长。
- **加分项**：`dumpsys activity` 恢复后状态不可靠，优先看现场。

### Q9. `dumpsys meminfo` 与 AMS 的关系？
**常考厂商**：OPPO / 快手
**考点**：内存与 OOM
**答案**：
- meminfo 给 PSS/swap；AMS 的 OomAdjuster 用 adj/procState 决策。
- 内存紧张时 LMK 杀进程，AMS 收到 `am_proc_died`。
- **加分项**：Java heap 与 native/graphics 要分开看。

### Q10. 调试 AMS 有哪些高风险命令？
**常考厂商**：车厂 / Tier1
**考点**：防误操作
**答案**：
- `am force-stop`/`am kill` 会杀进程，量产慎用；
- `am hang`/`am watchdog` 会制造故障；
- `dumpsys activity -a` 输出巨大，先重定向。
- **加分项**：所有调试命令记录回退/恢复方式。

---

## 5. 新手阅读指引

#### 第 1 步：先看 EventLog 时间线
- **读什么**：`adb logcat -b events | grep am_`。
- **为什么读**：先知道「谁在什么时候做了什么」。
- **答案要点**：`am_anr`/`am_kill`/`am_crash`/`am_proc_died` 是四个关键事件。
- **自测问题**：`am_kill` 的 Reason 有哪几类？

#### 第 2 步：再看 dumpsys 快照
- **读什么**：`dumpsys activity activities/processes/services/broadcasts`。
- **为什么读**：确认当前状态与事件是否对得上。
- **答案要点**：adj/procState、Activity 栈、FGS、广播队列。
- **自测问题**：`Proc #` 的 adj 与 `am_proc_died` 的 OomAdj 为什么不总是一样？

#### 第 3 步：最后看 ANR 现场
- **读什么**：`/data/anr/traces.txt` 的 `"main"` 线程。
- **为什么读**：ANR 的根因在栈里。
- **答案要点**：State + 栈顶 + 锁持有者。
- **自测问题**：主线程 WAITING 在 Binder 调用，下一步查什么？

#### 动手验证
```bash
adb logcat -b events -v threadtime > events.txt
adb shell dumpsys activity processes > processes.txt
adb shell dumpsys meminfo > meminfo.txt
adb pull /data/anr/traces.txt
```

---

## 6. 边界说明

**深入分析**：
- `dumpsys activity` 子命令、EventLog 事件、ANR 现场、进程优先级。

**简要说明**：
- LMK 内核参数只讲作用，不展开内核实现。
- 厂商私有 AMS 扩展只给排查入口。
- 新版 AMS 差异见 `ams/15_version_diff`。

**明确不做**：
- 不把 `dumpsys activity -a` 全量贴进问题单。
- 不在量产机执行 `am hang`/`am watchdog`。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["AMS 调试"]
    SELF --> P["ProcessList 与 OomAdjuster"]
    SELF --> A["ATMS Activity 栈"]
    SELF --> S["ActiveServices FGS"]
    SELF --> B["BroadcastQueue"]
    SELF --> W["Watchdog"]
    SELF --> M["LMK 与 meminfo"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理业务 |
|---|---|---|---|
| ProcessList | 进程创建/死亡/adj | `ProcessList.java`、`OomAdjuster.java` | 进程与优先级 |
| ATMS | Activity 栈 | `ActivityTaskManagerService.java`、`Task.java` | Activity 生命周期 |
| ActiveServices | Service/FGS | `ActiveServices.java` | 服务与超时 |
| BroadcastQueue | 广播派发 | `BroadcastQueue.java` | 广播队列 |
| Watchdog | system_server 监控 | `Watchdog.java` | 卡死检测 |

---

## 8. 教学专家补充

### 8.1 案例一：ANR「Input dispatching timed out」

**取证**：
```bash
adb logcat -b events | grep am_anr
adb pull /data/anr/traces.txt
adb shell dumpsys input | grep -A20 "FocusedWindow"
```

**判断**：`am_anr` reason 是输入超时；`traces.txt` 主线程栈若在锁/IO，则是 App 卡；若主线程空闲但输入队列堆积，查 InputDispatcher/窗口焦点。

**处理**：按栈修 App 或按焦点修 WMS；不要只加大 ANR 超时。

### 8.2 案例二：后台进程频繁被杀

**取证**：
```bash
adb logcat -b events | grep -E "am_kill|am_proc_died"
adb shell dumpsys activity processes | grep -A10 "Proc #"
adb shell dumpsys meminfo
```

**判断**：`am_kill` Reason `low memory` + meminfo 紧张 → LMK；Reason `stop`/`empty` → AMS 生命周期；`am_crash` → 崩溃。

**处理**：降内存/调 minfree/修生命周期；不要盲目提 adj。

### 8.3 案例三：FGS 启动超时

**取证**：
```bash
adb logcat -b events | grep am_anr
adb logcat -s ActivityManager | grep -i foreground
adb shell dumpsys activity services | grep -A15 <包名>
```

**判断**：`ForegroundServiceDidNotStartInTimeException`；查 `startForeground` 是否在 5s/10s 内、通知是否合法、FGS 类型是否匹配。

**处理**：按超时链修；Android 14+ 注意 FGS 类型/权限。

### 8.4 命令速查表

| 目的 | 命令 |
|---|---|
| Activity 栈 | `dumpsys activity activities` |
| 进程 | `dumpsys activity processes` |
| Service | `dumpsys activity services` |
| 广播 | `dumpsys activity broadcasts` |
| Provider | `dumpsys activity providers` |
| ANR | `/data/anr/traces.txt` |
| 事件 | `logcat -b events` |
| 内存 | `dumpsys meminfo` |
| CPU | `dumpsys cpuinfo` |

### 8.5 易错点

1. **只看 logcat 不看 EventLog**：漏掉结构化事件。
2. **只看 dumpsys 不看时间线**：快照可能是恢复后的状态。
3. **把 `am_kill` 都当 LMK**：Reason 不同，责任方不同。
4. **ANR 只加超时**：不修根因会复发。
5. **`dumpsys -a` 贴全文**：先提取关键段。

### 8.6 与其他专题的衔接

- Activity/进程/ANR：`ams/01`、`ams/06`、`ams/08`。
- 故障树：`ams/14_troubleshooting`。
- 工具：`perf_debug/02_tools`。
- 新版差异：`ams/15_version_diff`。

### 8.7 关键日志字段解析

| 事件 | 字段 | 读法 |
|---|---|---|
| `am_proc_start` | User/PID/UID/ProcessName/Type/Component | Type=top/fg/service/cached；Component 是启动它的组件 |
| `am_proc_died` | User/PID/ProcessName/OomAdj/ProcState | 死前 adj/procState，判断是否被 LMK/AMS 杀 |
| `am_anr` | User/PID/Package/Flags/Reason | Reason 是 ANR 类型，不是根因 |
| `am_kill` | User/PID/ProcessName/OomAdj/Reason | Reason 决定责任方 |
| `am_crash` | User/PID/ProcessName/Flags/Exception/Message/File/Line | 直接给崩溃点 |

**注意**：EventLog 的 PID 会复用，跨时间对齐时要用「时间 + 进程名 + UID」，不能只看 PID。

### 8.8 dumpsys 片段解析

```text
ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)
  Display #0 (activities from top to bottom):
    * Task{...}
      mResumedActivity: ActivityRecord{... u0 com.example/.MainActivity}
      * Hist #0: ActivityRecord{...}
        state=RESUMED stopped=false visible=true
```

- `mResumedActivity` 是当前前台 Activity；
- `state=RESUMED` 才是真正可见可交互；
- `visible=false` 但 `state=RESUMED` 说明可见性/窗口层有问题。

```text
Proc # 0: fore  T/A/TOP  LCMN  t: 0 12345:com.example/u0a123
    oom: max=1001 cur=0
    lastPss=...
```

- `fore`/`T/A/TOP` 是调度组/状态；
- `oom: cur=0` 是当前 adj；
- `lastPss` 是内存。

### 8.9 常见误判

1. **把 `am_anr` 当根因**：它只是类型，根因在主线程栈。
2. **把 PID 当进程身份**：PID 会复用。
3. **把 `dumpsys` 当前状态当故障现场**：进程可能已重启。
4. **只看 adj 不看 procState**：两者要一起看。
5. **忽略 EventLog 时间基准**：EventLog 用 uptime，logcat 用现实时间，换算后再对齐。

### 8.10 现场取证清单

| 顺序 | 取证项 | 命令/文件 | 目的 |
|---|---|---|---|
| 1 | 事件时间线 | `logcat -b events` | 谁在何时 ANR/被杀/崩溃 |
| 2 | 进程快照 | `dumpsys activity processes` | adj/procState/内存 |
| 3 | Activity 栈 | `dumpsys activity activities` | 前台与可见性 |
| 4 | Service/FGS | `dumpsys activity services` | 超时/前台状态 |
| 5 | 广播队列 | `dumpsys activity broadcasts` | 派发/积压 |
| 6 | ANR 现场 | `/data/anr/traces.txt` | 主线程栈 |
| 7 | 内存 | `dumpsys meminfo` | LMK 压力 |
| 8 | CPU | `dumpsys cpuinfo` | 系统负载 |

> 取证顺序建议从「事件」到「现场」：先知道发生了什么，再看当时的栈与资源；不要用故障后的快照倒推故障前状态。

### 8.11 最小复现与回退

1. **最小复现**：固定单进程/单 Activity，关闭无关后台，记录操作时间点。
2. **打开证据**：EventLog 常开；需要时再开 ANR 详细日志。
3. **一次只改一个变量**：先改业务，再改系统参数；否则无法归因。
4. **回退**：`am force-stop`、恢复属性、清空 `dumpsys activity` 的临时设置。
5. **验收**：同一操作重复 10 次，确认 ANR/被杀不再出现。

### 8.12 常用开关

| 开关 | 作用 | 风险 |
|---|---|---|
| `ro.hw_timeout_multiplier` | ANR/超时倍率 | 只用于调试，量产不能改 |
| `persist.sys.anr.*` | ANR 落盘策略 | 版本/厂商差异，需确认 |
| `log.tag.ActivityManager` | AMS 日志级别 | DEBUG 有开销 |
| `log.tag.ActivityTaskManager` | ATMS 日志级别 | 同上 |
| `dumpsys activity settings` | 查看 AMS 配置 | 只读 |
