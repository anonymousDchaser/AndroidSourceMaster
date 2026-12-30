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

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 本节把「会敲几条 dumpsys 命令」推进到「能把事件、状态、现场三条证据对齐并说出根因」：先用 ZPD 定位缺口，再用费曼三轮逐层压实；每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
| --- | --- | --- | --- |
| 已会区（独立完成） | 会用 `dumpsys` 看状态、用 `logcat` 看日志；知道 ANR 时要去 `/data/anr` 找栈 | 不看本文能说出「为什么不能只看 logcat」 | 答不出先回 1.2 与 1.3 |
| 最近发展区（借力可学会） | EventLog 五个关键事件号与字段（`am_anr` / `am_proc_died` / `am_proc_start` / `am_kill` / `am_crash`）、`logcat -b events -v threadtime` 读法、`dumpsys activity` 子命令表、`/data/anr` 现场四步读法、进程被杀来源表、FGS / 广播超时证据链、8.7 日志字段解析、8.8 dumpsys 片段、8.10 取证清单 | 能借第 2 章的字段表与命令，对一个现象说出「先敲哪条命令、看哪几个字段」 | 先读 2.1-2.6 与 8.10 → 合上口述 → 卡壳处只回看对应小节 |
| 超出当前区（暂不要求） | `dumpsys activity -a` 全量输出、LMK 内核参数调优、厂商私有扩展、`am hang` / `am watchdog` 等高风险命令的完整后果 | 知道它们属于「诊断工具 / 内核 / 厂商 / 破坏性命令」边界即可 | 读第 6 章与 8.12；工具类看 8.6 的 `perf_debug/02_tools` |

**先行组织者（读前 30 秒）**：把 AMS 调试想成「破案」——EventLog 是时间线（谁在何时干了什么），`dumpsys` 是现场快照（现在什么样），`/data/anr` 是当事人当时的陈述（卡在哪一行），`dumpsys meminfo` / `cpuinfo` 是环境压力记录；先看时间线，再对快照，最后看现场栈。

**本专题 3 个「命令 / 字段锚点」（记住这 3 处，主线就散不了）**：
1. `EventLogTags.logtags` 行 17-56 的五个事件：`30008 am_anr`、`30011 am_proc_died`、`30014 am_proc_start`、`30023 am_kill`、`30039 am_crash`（2.3）。
2. `ActivityManagerService.java` 行 9405 的 `dump` 与行 9409 的 `dumpEverything`：`dumpsys activity` 各子命令的总入口（2.1）。
3. `am_anr` 的 reason 取值（`Input dispatching timed out` / `Broadcast of Intent` / `Service execution` / `ContentProvider publish` / FGS did not start，Q4）与 `am_kill` 的 Reason 取值（`low memory` / `stop` / `remove task` / `user request` / `force stop`，2.5 表）。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借时间线 + 快照 + 现场三步起步）**：不用「结构化事件」这类词，把「查一个系统卡死/被杀问题，为什么不能只盯一种日志」讲明白。

**我的 30 秒人话版**：
> 查系统问题不能只盯普通日志：普通日志是抽样的，事件记录才是完整的时间线，`dumpsys` 给的是此刻的状态，`/data/anr` 给的是当时卡住的函数栈，`dumpsys meminfo` 给的是内存压力。方法是先用事件时间线知道「谁在什么时候干了什么」，再用状态快照核对，最后看现场栈定根因。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
| --- | --- | --- |
| ANR 日志在哪、怎么看 | `/data/anr/traces.txt`（或按属性分文件）与 `am_anr` 摘要（2.4、Q2）；`----- pid XXXX at ... -----`、`"main" prio`、`State: RUNNABLE/BLOCKED/WAITING` | 先按 pid 找到目标进程，看 `"main"` 线程的 State 与栈顶；再用 `dumpsys activity processes` 对照、`dumpsys meminfo` 排除内存压力 |
| 进程被杀是谁干的 | 2.5 来源表：`am_kill` 的 Reason 为 `low memory` 是 LMK，`stop` / `remove task` 是 AMS，`user request` / `force stop` 是用户；`am_crash` + tombstone 是崩溃；`Watchdog` 日志 + system_server 重启（Q3） | 先读 `am_kill` 的 Reason 定责任方，再看 `am_proc_died` 的 OomAdj / ProcState 死前优先级 |
| `dumpsys activity` 该看哪几段 | 2.1 子命令表与 8.8 片段：`activities` 看栈与 `mResumedActivity`、`processes` 看 `Proc #` 与 `oom: cur=`、`services` 看 FGS、`broadcasts` 看队列 | `state=RESUMED` 才是真正可见可交互；`visible=false` 但 `state=RESUMED` 说明可见性/窗口层有问题 |
| system_server 重启怎么找元凶 | Q8：`logcat` 搜 `Watchdog`、`Blocked in`、`*** WATCHDOG KILLING SYSTEM PROCESS`；`/data/anr` 看 system_server 各线程栈 | 常见是锁持有、Binder 阻塞、Handler 消息过长；优先看现场，恢复后的 `dumpsys` 不可靠 |

**本轮过关标准**：合上文档，能说出「事件 / 状态 / 现场」三类证据各用什么命令拿、`am_kill` 的 Reason 怎么分责任人、`/data/anr` 的四步读法。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 5 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：EventLog 与 logcat 的时间基准不一样，怎么对齐？PID 能当进程身份吗？
   - **答**：8.9 第 5 条指出 EventLog 用 uptime，logcat 用现实时间，要换算后再对齐；8.7 的注意与 8.9 第 2 条指出 EventLog 的 PID 会复用，跨时间对齐要用「时间 + 进程名 + UID」，不能只看 PID。
   - **源码证据**：8.7 的「注意」、8.9 第 2 与第 5 条；2.3 的事件字段表。
2. **追问**：`dumpsys activity processes` 里的 adj 与 `am_proc_died` 的 OomAdj 为什么不一定一样？
   - **答**：`dumpsys` 是当前快照，`am_proc_died` 是死前优先级；且 OomAdjuster 的计算依赖 Activity / Service / Provider / 广播，要看 `Proc #` 的 `adj` 与 `state` 并与业务状态一起看，不要只盯数值（Q5）。
   - **源码证据**：2.2 字段表（`Proc #N: adj=... state=...`、`oom: max=... cur=...`）、Q5、第 5 章第 2 步自测。
3. **追问**：`am_anr` 的 reason 有哪些？拿到 reason 之后还要看什么？
   - **答**：常见 reason 有 `Input dispatching timed out`、`Broadcast of Intent`、`Service execution`、`ContentProvider publish`、FGS did not start（Q4）；不同 reason 指向不同证据：输入看 InputDispatcher 与 `dumpsys input` 的 `FocusedWindow`（8.1 案例一），广播看 `BroadcastQueue` 与 `dumpsys activity broadcasts`，Service 看 `ActiveServices`。reason 只是入口，最终仍要看 `/data/anr` 主线程栈。
   - **源码证据**：Q4、2.5、2.6、8.1 案例一。
4. **追问**：FGS 超时与广播超时的证据链怎么分别追？
   - **答**：FGS 超时看 `ActiveServices` 日志与 `am_anr` 的 reason 含 `ForegroundServiceDidNotStartInTime`；广播超时看 `BroadcastQueue` 日志与 `am_anr` 的 reason 含 `Broadcast of Intent`。两者都不是「主线程卡」的唯一解释，要结合 `/data/anr` 主线程栈（2.6），并注意 FGS 超时可能是 Android 14+ 类型/权限更严（Q6）。
   - **源码证据**：2.6 知识点六、Q6、8.3 案例三的三组命令。
5. **追问**：哪些命令高风险？调试后怎么回退验收？
   - **答**：Q10：`am force-stop` / `am kill` 会杀进程，量产慎用；`am hang` / `am watchdog` 会制造故障；`dumpsys activity -a` 输出巨大，先重定向。8.11 的流程是固定最小复现、打开 EventLog、一次只改一个变量、用 `am force-stop`/恢复属性回退，同一操作重复 10 次验收。
   - **源码证据**：Q10、8.11 步骤与 8.12 开关表。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`am_anr` 就是根因」→ 错，它只是 ANR 类型，根因在 `/data/anr` 主线程栈（8.9 第 1 条、8.5 第 1 条）。
- **反例 2**：「两次事件 PID 一样就是同一进程」→ 错，PID 会复用（8.9 第 2 条）。
- **反例 3**：「`dumpsys` 看到的就是故障现场」→ 错，进程可能已重启，快照是恢复后的状态（8.9 第 3 条、8.5 第 2 条）。
- **反例 4**：「只看 adj 就行」→ 错，要 adj 与 `procState` 一起看（8.9 第 4 条）。
- **反例 5**：「所有 `am_kill` 都是 LMK 干的」→ 错，Reason 不同责任方不同（8.5 第 3 条、2.5 表）。
- **反例 6**：「ANR 只加大超时就能好」→ 错，不修根因会复发（8.5 第 4 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 记不住 5 个 EventLog 事件号与字段含义 → 回看 2.3 与 8.7。
2. 不知道 EventLog 用 uptime、不知道 PID 会复用 → 回看 8.7 注意与 8.9。
3. 说不出先 EventLog 后 dumpsys 再 `/data/anr` 的取证顺序 → 回看第 3 章时序与 8.10 清单。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 AMS 调试，并能把「事件时间线 → 状态快照 → 现场栈 → 资源」迁移到任意一次线上/线下故障取证。

**三句话压缩版**：
1. **是什么**：AMS 调试是把「状态（`dumpsys activity`）+ 事件（EventLog）+ 现场（`/data/anr`、tombstone、`dumpsys meminfo`）」三条证据对齐。
2. **怎么走**：先 `logcat -b events -v threadtime` 看 `am_anr` / `am_kill` / `am_crash` / `am_proc_died` 时间线（事件号 30008 / 30011 / 30014 / 30023 / 30039，行 17-56）→ 再看 `dumpsys activity` 各子命令快照（`dump` 行 9405 与 `dumpEverything` 行 9409）→ 最后拉 `/data/anr` 的 `"main"` 线程栈与 `dumpsys meminfo`。
3. **为什么/边界**：logcat 是采样、EventLog 是结构化事件、ANR 栈只在 `/data/anr`；PID 会复用、时间基准不同；高风险命令要留回退；厂商私有扩展只给排查入口（第 6 章）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画三条竖线：左「事件 `logcat -b events`：30008 / 30011 / 30014 / 30023 / 30039」→ 中「状态 `dumpsys activity activities/processes/services/broadcasts`」→ 右「现场 `/data/anr/traces.txt` 的 `"main"` + `dumpsys meminfo`」；底部写取证顺序 1-8（8.10 清单）：事件时间线 → 进程快照 → Activity 栈 → Service/FGS → 广播队列 → ANR 现场 → 内存 → CPU。

**迁移题（换场景仍用同一框架）**：
- 问题：线上报「应用卡死弹 ANR」，只有截图没有日志，怎么还原？
- 参考思路：先 `adb logcat -b events -v threadtime` 过滤 `am_anr` 拿 User / PID / Package / Flags / Reason；按 Reason 分流——`Input dispatching timed out` 看 `dumpsys input` 的 `FocusedWindow`（8.1 案例一），`Broadcast of Intent` 看 `dumpsys activity broadcasts`，`Service execution` 看 `dumpsys activity services`，FGS 看 `ActiveServices` 日志与 `ForegroundServiceDidNotStartInTime`（2.6）；再拉 `/data/anr/traces.txt` 的 `"main"` 线程看 State 与栈顶，对照 `dumpsys activity processes` 的 adj/procState 与 `dumpsys meminfo`。注意 PID 复用要用「时间 + 进程名 + UID」对齐（8.7）；现场若已被覆盖，按 8.11 做最小复现，不要只加超时（8.5 第 4 条）。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档写出五个 EventLog 事件号与字段含义。
2. 说明 `am_kill` 的 Reason 各对应谁杀的，并说出 `/data/anr` 的四步读法。
3. 给定「FGS 启动后崩溃」，按 8.3 案例三的三组命令给出取证顺序。

**回到原文补课路径**：
- 调试入口与字段：回看 2.1-2.5、8.7、8.8。
- 现场与证据链：回看 2.4、2.6、第 3 章时序。
- 命令与开关：回看 8.4 命令速查表、8.10 取证清单、8.12 开关表。
- 误判与流程：回看 8.5、8.9、8.11。
