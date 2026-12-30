# ANR 主线程锁等待深度案例（教学模拟）

> 导航：[总目录](../../../README.md) · [性能调试](../../README.md) · [深度案例](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A（MTK 定制分支），行号由基线源码实测。
> **案例性质**：教学模拟案例。包名、帧号、耗时、dumpsys/perfetto 数值均为构造，用于演示分析方法；命令、字段名、源码路径与行号真实。
> 场景：车机 120Hz 屏幕上，点击「车辆设置」后 5 秒无响应，系统弹出 ANR。
> 联系邮箱：`lzxDchaser@126.com`。

---

## 1. 案例背景与现象

### 1.1 现场描述

| 项 | 值（模拟） |
|---|---|
| 设备 | C 平台车机，Android 13，120Hz |
| 应用 | `com.example.vehicle.settings`（系统应用） |
| 操作 | 冷启动后点击「车辆设置」 |
| 现象 | 点击后 5s 无响应，系统弹 ANR；主线程卡在 `onCreate` |
| 用户影响 | 设置页打不开，需重启应用 |

**复现步骤（模拟）**：

1. `adb shell am force-stop com.example.vehicle.settings`
2. 打开桌面，点击「车辆设置」图标；
3. 约 5s 后出现「应用无响应」对话框；
4. `adb logcat -b events | grep am_anr` 能看到一条 ANR 事件。

### 1.2 先别急着看代码

ANR 不是「主线程慢」的同义词。它可能是：

- 输入分发超时（InputDispatcher 等 App 消费）；
- Service 前台/后台超时；
- Broadcast 超时；
- 主线程等锁、等 Binder、等 IO；
- 系统进程（system_server）被拖住。

**第一步是确认 ANR 类型**，再决定看哪条链。本案例最终落在「输入分发超时 + 主线程等锁」。

```mermaid
graph TD
    TAP["点击图标"]
    INPUT["InputDispatcher 投递事件"]
    APP["App 主线程 onTouch"]
    LOCK["等待 sConfigLock"]
    BG["后台线程持有锁做 SharedPreferences commit"]
    ANR["5s 超时 -> ANR"]
    TAP --> INPUT --> APP --> LOCK
    BG -->|持锁 8s| LOCK
    LOCK -->|超时| ANR
```

---

## 2. 证据采集

### 2.1 必须保留的四类证据

| 证据 | 命令 | 用途 |
|---|---|---|
| ANR 事件 | `adb logcat -b events -v threadtime` | 发生时间、pid、reason |
| ANR 栈 | `adb pull /data/anr/` | 主线程/锁持有者栈 |
| 进程状态 | `adb shell dumpsys activity processes` | 进程状态、adj、last ANR |
| 输入状态 | `adb shell dumpsys input` | 未消费事件、等待队列 |

### 2.2 完整采集脚本

```bash
# 1. 清空并开始抓事件日志
adb logcat -b events -c
adb logcat -b events -v threadtime > anr_events.txt &

# 2. 触发复现（模拟）
adb shell am force-stop com.example.vehicle.settings
adb shell am start -n com.example.vehicle.settings/.MainActivity

# 3. ANR 出现后，抓现场
adb shell dumpsys activity processes > activity_processes.txt
adb shell dumpsys input > input.txt
adb shell dumpsys activity services > services.txt
adb pull /data/anr/ ./anr/

# 4. 需要 CPU/锁时间线时，再抓 Perfetto
adb shell perfetto -o /data/misc/perfetto-traces/anr.perfetto-trace -t 10s \
  -s sched freq idle am wm binder_driver
adb pull /data/misc/perfetto-traces/anr.perfetto-trace
```

> 现场优先保 `/data/anr`：ANR 对话框出现后，系统可能继续写新 trace，旧文件会被裁剪。

### 2.3 先看 EventLog，不要先看代码

`am_anr` 事件格式（`frameworks/base/services/core/java/com/android/server/am/EventLogTags.logtags:17`）：

```
30008 am_anr (User|1|5),(pid|1|5),(Package Name|3),(Flags|1|5),(reason|3)
```

模拟输出：

```text
12-10 10:21:45.118  1000  1234 I am_anr  : [0,18342,com.example.vehicle.settings,95684228,Input dispatching timed out]
```

逐字段：

- `0`：userId；
- `18342`：pid；
- `com.example.vehicle.settings`：进程名；
- `95684228`：ANR flags；
- `Input dispatching timed out`：**输入分发超时**，不是 Service/Broadcast 超时。

这一步把范围从「所有 ANR」缩到「输入链路」。

---

## 3. 系统时间线

### 3.1 从点击到 ANR 的时序

```mermaid
sequenceDiagram
    participant IN as InputDispatcher
    participant APP as App 主线程
    participant BG as 后台线程
    participant AMS as AMS
    IN->>APP: 投递 MotionEvent 超时计时开始
    APP->>APP: onCreate 读取配置
    APP->>BG: 后台线程先拿到 sConfigLock
    BG->>BG: SharedPreferences.commit 同步写盘
    APP->>APP: 主线程等待 sConfigLock
    Note over APP,BG: 主线程被阻塞 5s
    IN->>AMS: inputDispatchingTimedOut
    AMS->>AMS: AnrHelper.appNotResponding
    AMS-->>APP: 收集 /data/anr 栈并弹框
```

### 3.2 EventLog 时间线（模拟）

```text
10:21:40.001  am_proc_start: [0,18342,10086,com.example.vehicle.settings,activity,MainActivity]
10:21:40.350  wm_on_create_called: [18342,com.example.vehicle.settings/.MainActivity]
10:21:40.360  am_anr: [0,18342,com.example.vehicle.settings,95684228,Input dispatching timed out]
10:21:45.370  am_anr: [0,18342,com.example.vehicle.settings,95684228,Input dispatching timed out]
```

> 模拟数据中 `am_anr` 出现两次是为了展示「超时计时」与「真正判 ANR」的差异；真实日志通常只看到一条最终事件。

### 3.3 Perfetto 轨道布局（应看到什么）

```text
Track: com.example.vehicle.settings (18342)
  main [0..5.2s]
    10:21:40.350  Choreographer#doFrame          0.8ms
    10:21:40.355  Activity.onCreate              12.0ms
    10:21:40.370  MonitorContendedEnter         5000ms  <-- 等锁
  BackgroundThread-2 [0..5.2s]
    10:21:40.360  SharedPreferences.commit      8000ms  <-- 持锁写盘
Track: system_server
    10:21:45.360  inputDispatchingTimedOut        0.2ms
```

**读法**：主线程 `MonitorContendedEnter` 与后台线程 `commit` 时间重叠，且主线程等待时长≈ANR 阈值；system_server 侧只有超时回调，没有长时间占用 CPU。这基本排除「系统服务卡住」。

### 3.4 Perfetto SQL 与时间对齐

Perfetto 抓下来后，先用 SQL 把「主线程阻塞」与「后台持锁」筛出来，再与 EventLog 对齐。

```sql
-- 1. 找主线程长时间阻塞
SELECT s.ts, s.dur, s.name, t.name AS thread
FROM slice s JOIN thread_track tt ON s.track_id = tt.id
JOIN thread t ON tt.utid = t.utid
WHERE t.name = 'main' AND s.dur > 1000000000
ORDER BY s.dur DESC;

-- 2. 找后台线程的 SharedPreferences/commit
SELECT s.ts, s.dur, s.name, t.name
FROM slice s JOIN thread_track tt ON s.track_id = tt.id
JOIN thread t ON tt.utid = t.utid
WHERE s.name LIKE '%commit%' OR s.name LIKE '%SharedPreferences%'
ORDER BY s.dur DESC;

-- 3. 看主线程的运行/可运行/不可中断状态
SELECT ts, dur, state
FROM thread_state
WHERE utid = (SELECT utid FROM thread WHERE name = 'main' AND tid = 18342)
ORDER BY ts;
```

**时间对齐**：Perfetto 的 `ts` 是 boottime；EventLog 是 wall clock。抓 trace 时同时记录：

```bash
adb shell 'cat /proc/uptime; date +%s.%N'
```

用「开机秒数 + 抓取时刻」把两边换算到同一时间轴；或者直接用 Perfetto 自带的 `android_log` 数据源，把 `am_anr` 也收进同一条 trace。

**应看到的细节**：

- 主线程 `thread_state` 在 ANR 前 5s 是 `S`（不可中断睡眠）或 `D`，不是 `R`（运行）；
- 后台线程 `commit` slice 覆盖整段，且其 `thread_state` 在 `D`（IO 等待）；
- 主线程没有 Binder 事务 slice，排除跨进程调用；
- system_server 的 `inputDispatchingTimedOut` 只有 0.2ms，说明它只是「判超时」，不是「卡住」。

### 3.5 只有 systrace 没有 Perfetto 时怎么看

老设备或旧工具链只有 `atrace` 输出时，看三样东西：

1. **主线程的 `Running`/`Sleeping` 段**：如果 5s 都是 `Sleeping`，不是 CPU 忙；
2. **`monitor contention` 事件**：ART 会在 systrace 里打 `Lock contention on ...`，直接给锁地址与持锁线程；
3. **`binder transaction` 段**：如果没有，排除 Binder。

```bash
adb shell atrace -t 10 -b 8192 sched freq idle am wm view binder_driver
```

systrace 的 `Lock contention` 与 `/data/anr` 的 `waiting to lock` 能互相印证。

---

## 4. dumpsys 解析

### 4.1 `dumpsys activity processes`（模拟片段）

```text
ProcessRecord{... 18342:com.example.vehicle.settings/u0a123}
  mState=TOP  mAdj=0  mSetAdj=0  mCurProcState=2
  lastActivityTime=10:21:40.350
  anr=true  notResponding=true
  last ANR: 10:21:45.370  reason=Input dispatching timed out
```

| 字段 | 含义 | 本案例判断 |
|---|---|---|
| `mState=TOP` | 前台进程 | 不是后台被杀/冻结 |
| `mAdj=0` | 前台 adj | 不是 OOM 导致 |
| `anr=true` | 已被标记 ANR | 与 EventLog 一致 |
| `reason=Input dispatching timed out` | 输入超时 | 定位到输入链 |

### 4.2 `dumpsys input`（模拟片段）

```text
FocusedApplications:
  com.example.vehicle.settings  pid=18342  hasFocus=true
FocusedWindows:
  com.example.vehicle.settings/com.example.vehicle.settings.MainActivity
PendingEvent:
  MotionEvent ACTION_DOWN  age=5.1s  waitQueue=1
```

`PendingEvent` 的 `age` 是输入分发已经等待的时间；`waitQueue=1` 说明事件还没被 App 消费。**这不是 InputDispatcher 丢事件，而是 App 没处理完。**

### 4.3 `dumpsys activity services`（模拟片段）

```text
Active services:
  com.example.vehicle.settings/.ConfigService  app=ProcessRecord{18342}  isForeground=false
```

用于排除「Service 超时」：本例 Service 没有 `serviceTimeout` 记录。

### 4.4 `dumpsys activity processes` 关键字段全表

| 字段 | 含义 | 异常时的判断 |
|---|---|---|
| `mState` | 进程状态（TOP/FGS/BFG...） | 非 TOP 时要考虑是否被后台限制 |
| `mAdj` | oom_adj | 0 为前台，200+ 为缓存 |
| `mSetAdj` | 上次设置的 adj | 与 mAdj 差异大说明 adj 正在调整 |
| `mCurProcState` | 当前 procState | 与 `mState` 对照 |
| `anr=true` | 已判 ANR | 与 EventLog 对齐 |
| `notResponding=true` | 弹框状态 | 可能已被用户 dismiss |
| `lastActivityTime` | 最近活动时间 | 判断是否刚启动 |
| `crashing` | 正在 crash | 与 ANR 区分 |

### 4.5 还应该抓哪些 dumpsys

| 命令 | 用途 |
|---|---|
| `dumpsys activity processes` | 进程状态、ANR 标记 |
| `dumpsys activity services` | 是否有 Service 超时 |
| `dumpsys activity broadcasts` | 是否有广播超时 |
| `dumpsys input` | 输入是否已投递、PendingEvent.age |
| `dumpsys meminfo <pid>` | 是否内存压力导致换页/卡顿 |
| `dumpsys cpuinfo` | 整机 CPU 是否打满 |
| `dumpsys window` | 焦点窗口是否与 ANR 进程一致 |

> `dumpsys window` 的焦点窗口必须与 `dumpsys input` 的 `FocusedWindows` 一致；不一致时先查窗口焦点，而不是查 ANR。

---

## 5. 日志与栈解析

### 5.1 logcat 关键字（模拟）

```text
10-10 10:21:45.360  1234  1300 E ActivityManager: ANR in com.example.vehicle.settings
10-10 10:21:45.360  1234  1300 E ActivityManager: PID: 18342
10-10 10:21:45.360  1234  1300 E ActivityManager: Reason: Input dispatching timed out
10-10 10:21:45.360  1234  1300 E ActivityManager: Parent: com.example.launcher
10-10 10:21:45.360  1234  1300 E ActivityManager: Load: 4.2 / 3.8 / 3.1
```

`Load` 不高，排除「整机 CPU 打满」；`Parent` 是桌面，说明是点图标启动的 Activity。

### 5.2 `/data/anr/anr_2026-12-10-10-21-45-370`（模拟，节选）

```text
----- pid 18342 at 2026-12-10 10:21:45.360 -----
Cmd line: com.example.vehicle.settings
"main" prio=5 tid=1 Blocked
  | group="main" sCount=1 dsCount=0 flags=1 obj=0x12345678 self=0x7f...
  | sysTid=18342 nice=-10 cgrp=top-app sched=0/0 handle=0x7f...
  | state=S schedstat=( 12345678 87654321 1234 ) utm=12 stm=3 core=2 HZ=100
  | stack=0x7ffc... end=0x7ffd...
  at com.example.vehicle.settings.ConfigStore.get(ConfigStore.java:88)
  - waiting to lock <0x0a1b2c3d> (a java.lang.Object) held by thread 12
  at com.example.vehicle.settings.MainActivity.onCreate(MainActivity.java:41)

"BackgroundThread-2" prio=5 tid=12 Runnable
  | group="main" sCount=1 dsCount=0 flags=1 obj=0x0a1b2c3d self=0x7f...
  at android.app.SharedPreferencesImpl$EditorImpl.commit(SharedPreferencesImpl.java:...)
  at com.example.vehicle.settings.ConfigStore.persist(ConfigStore.java:61)
  - locked <0x0a1b2c3d> (a java.lang.Object)
```

**读法**：

1. `main` 状态是 `Blocked`，不是 `Runnable`，说明不是 CPU 忙，而是在等锁；
2. `waiting to lock ... held by thread 12` 直接指向后台线程；
3. 后台线程在 `SharedPreferences.commit` 里做同步写盘，持有同一把锁；
4. 这把锁是应用自己的 `ConfigStore` 锁，不是系统锁。

### 5.3 为什么不是 Binder 慢？

- 主线程栈没有 `BinderProxy.transact`；
- `dumpsys input` 显示事件已到 App，不是分发器阻塞；
- Perfetto 里 system_server 没有长 slice。

### 5.4 ANR trace 文件命名、裁剪与取证

ANR trace 目录是 `/data/anr`（`ActivityManagerService.java:510`），文件名形如 `anr_2026-12-10-10-21-45-370`。系统会保留最近若干份，`maybePruneOldTraces`（`:3524`）会清理旧文件，所以**现场要第一时间 pull**。

```bash
adb root
adb shell ls -lt /data/anr | head
adb pull /data/anr/anr_2026-12-10-10-21-45-370
```

trace 文件里通常有多进程栈：

- `----- pid 18342 at ... -----`：ANR 进程；
- `----- pid 1234 at ... -----`：system_server；
- `Cmd line:`：进程名；
- `"main" ...`：主线程；
- `held by thread N`：锁持有者线程 id。

**取证顺序**：先看 ANR 进程主线程 → 找 `held by thread` → 找该线程栈 → 看它是否在 IO/Binder/锁 → 再看 system_server 是否也在等同一把锁。

### 5.5 常见误判

| 误判 | 真相 |
|---|---|
| 主线程栈在 `ConfigStore.get`，所以 `get` 慢 | 实际是等锁，慢的是持锁线程 |
| `dumpsys input` 有 PendingEvent，所以 InputDispatcher 卡了 | 事件已投递，是 App 没消费 |
| ANR 一定伴随高 CPU | 锁等待/IO 等待时 CPU 可能很低 |
| 只有主线程栈就够 | 必须看持有者线程，否则无法定位根因 |

---

## 6. 假设与根因

### 6.1 三个假设

| 假设 | 验证方法 | 结果 |
|---|---|---|
| H1 InputDispatcher 卡住 | `dumpsys input` 的 PendingEvent/outbound queue | 事件已投递，等待 App 消费，排除 |
| H2 主线程 CPU 打满 | Perfetto 主线程状态、`top -H` | 主线程 `Blocked`，CPU 不高，排除 |
| H3 主线程等锁 | `/data/anr` 栈的 `waiting to lock` | 命中，锁持有者是后台线程 |

### 6.2 根因

应用在 `MainActivity.onCreate` 里同步读配置，而 `ConfigStore` 用一把对象锁保护「读缓存 + 写 SharedPreferences」；后台线程先拿到锁执行 `commit()`（同步落盘 8s），主线程随后等锁，超过输入分发超时阈值，触发 ANR。

**关键代码（示意，非源码）**：

```java
// 示意：真实项目中的 ConfigStore
public final class ConfigStore {
    private static final Object LOCK = new Object();

    public static String get(String key) {
        synchronized (LOCK) {              // 主线程在这里等
            return sCache.get(key);
        }
    }

    public static void persist() {
        synchronized (LOCK) {              // 后台线程持锁做同步 IO
            sPrefs.edit().putString(...).commit();
        }
    }
}
```

**为什么容易漏**：`get()` 看起来只是读内存，开发者不会想到它会被 `commit()` 拖住；ANR 栈又只显示 `ConfigStore.get`，不看锁持有者线程就会误判为「读配置慢」。

---

## 7. 修复与验证

### 7.1 修复

1. **缩小锁范围**：`persist()` 只在锁内拷贝快照，`commit()` 放到锁外；
2. **主线程不做同步 IO**：改用 `apply()` 或后台串行执行器；
3. **启动路径预加载**：在 `Application.onCreate` 用异步任务预热配置，主线程只读内存快照；
4. **加监控**：`StrictMode` 检测主线程磁盘读写，`Looper` 慢消息日志。

```java
// 修复示意：锁内快照，锁外 IO
public static void persist() {
    Map<String, String> snapshot;
    synchronized (LOCK) {
        snapshot = new HashMap<>(sCache);
    }
    // 锁外写盘
    for (Map.Entry<String, String> e : snapshot.entrySet()) {
        sPrefs.edit().putString(e.getKey(), e.getValue()).apply();
    }
}
```

### 7.2 验证口径

| 指标 | 修复前（模拟） | 修复后（模拟） | 验证方法 |
|---|---|---|---|
| 主线程 `MonitorContendedEnter` | 5000ms | < 5ms | Perfetto |
| `onCreate` 时长 | 5.1s | 80ms | Perfetto/systrace |
| ANR 次数 | 10/10 | 0/10 | 重复点击 10 次 |
| 配置写入 | 同步 commit | apply/后台 | StrictMode 无告警 |

### 7.3 回归项

- 冷启动、热启动各 10 次；
- 低电量/后台限制下配置仍能落盘；
- 多用户切换后配置隔离正确；
- 杀进程后重启配置不丢。

---

## 8. 复盘、预防与延伸问答

### 8.1 复盘清单

1. ANR 先看 `am_anr` 的 reason，确认是输入/Service/Broadcast 哪条链；
2. `/data/anr` 只看主线程不够，必须找 `held by thread N` 的持有者；
3. `dumpsys input` 的 `PendingEvent.age` 能区分「分发器没投」与「App 没消费」；
4. Perfetto 用来证明「CPU 没满、系统没卡」，不是唯一证据；
5. 修复要同时改锁粒度和 IO 模型，不能只把 `commit` 改 `apply` 就结束。

### 8.2 延伸问答

### Q1. ANR 的 5 秒阈值是怎么来的？
**考点**：输入分发超时。
**答案**：InputDispatcher 等待窗口消费事件超过阈值（通常 5s，部分场景按倍率），调用 `inputDispatchingTimedOut`（`ActivityManagerService.java:17981/18003`），再由 `AnrHelper.appNotResponding`（`AnrHelper.java:77`）进入 ANR 流程。

### Q2. 为什么 `dumpsys input` 能区分分发器与 App？
**考点**：PendingEvent。
**答案**：`PendingEvent.age` 表示事件已投递但未被消费的时间；若 age 很大且 `FocusedWindows` 正确，说明 App 没处理，而不是分发器没投。

### Q3. `/data/anr` 里怎么看锁持有者？
**考点**：Java 栈。
**答案**：主线程出现 `waiting to lock <0x...> held by thread 12`，再到同文件找 `"Thread-12"` 的栈和 `locked <0x...>`，即可定位持锁线程与持锁代码。

### Q4. 为什么不能只看主线程栈？
**考点**：锁竞争。
**答案**：主线程栈只显示「在等」，不显示「谁持有」。必须找 `held by thread` 对应的线程栈，否则会把「等锁」误判为「方法本身慢」。

### Q5. `SharedPreferences.commit` 为什么会卡 8 秒？
**考点**：同步 IO。
**答案**：`commit()` 同步写磁盘并等待 fsync；存储慢、文件大、低电量限速时会显著变长。主线程调用直接阻塞，后台线程调用也会持锁影响读路径。

### Q6. 用 `apply()` 就一定不 ANR 吗？
**考点**：锁与 IO 分离。
**答案**：不一定。`apply()` 只是把写盘异步化，内存更新仍在锁内；如果主线程与后台同时读写同一把锁，仍可能等锁。本案例的修复重点是「锁内快照、锁外 IO」。

### Q7. 怎么证明不是系统服务卡住？
**考点**：分层排除。
**答案**：看 Perfetto 的 system_server 轨道是否有长 slice；看 `dumpsys activity processes` 的 `mState/mAdj`；看 `dumpsys input` 是否已投递；三者都正常时，优先怀疑 App 主线程。

### Q8. ANR 弹框前系统做了什么？
**考点**：ANR 流程。
**答案**：AMS 收到超时后，`AnrHelper` 排队、启动 ANR consumer 线程，收集 `/data/anr` 栈（`ActivityManagerService.java:3521`），再回调 `ProcessErrorStateRecord.appNotResponding`（`:254`）弹框。

### Q9. 车机上 ANR 和手机有什么不同？
**考点**：场景差异。
**答案**：车机常见 120Hz、多屏、常电、低温/高温；输入超时与 GPU 合成更敏感，且系统应用共享 UID/权限多，锁竞争更容易跨进程放大。排查仍按「输入→主线程→锁→IO」链路。

### Q10. 如何提前发现这类问题？
**考点**：预防。
**答案**：`StrictMode` 检测主线程 IO；`Looper.setMessageLogging` 记录慢消息；Perfetto 定期采样启动路径；代码评审禁止主线程 `commit()`/大文件读写；对共享锁做「锁内定位、锁外执行」。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「看懂 ANR 栈」推进到「能独立定位锁等待 ANR」：先用 ZPD 定位缺哪块脚手架，再走费曼三轮——第 1 轮去术语讲给门外汉，第 2 轮扛住同事追问与反例，第 3 轮压缩成三句话并迁移到新的 ANR 现场。每轮都标出「卡壳点 → 回看源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | ANR 有多种类型（输入分发、Service、Broadcast）；主线程被阻塞会触发 ANR；`/data/anr` 保存栈 | 不看本文能说出「先看 `am_anr` 的 reason 判断 ANR 类型」 | 答不出先回看 1.2 的 ANR 分类与 2.3 的 `am_anr` 格式 |
| 最近发展区（借力可学会） | 用 `PendingEvent.age` 区分「分发器没投」与「App 没消费」；从 ANR 栈 `waiting to lock` 找到 `held by thread N`；用 Perfetto `MonitorContendedEnter` 对齐持锁线程；「锁内快照、锁外 IO」修复 | 借助 4.2、5.2、3.3 的锚点，能复述「谁等锁、谁持锁、持锁在做什么」 | 先看 5.2 栈片段 → 合上文档口述三要素 → 卡壳处回看对应节 |
| 超出当前区（暂不要求） | ART 监控锁/monitor 内部实现、SharedPreferences 落盘与 fsync 细节、Binder 驱动调度 | 知道它们属于 ART/存储/Binder 实现边界，排查到 `SharedPreferencesImpl$EditorImpl.commit` 与栈帧即可 | 只读到第 5 章栈判读与第 8 章 Q5/Q6；不深入 ART 源码 |

**先行组织者（读前 30 秒）**：把 `ConfigStore` 的那把对象锁想成「工具间唯一一把钥匙」——后台线程拿着钥匙在里面慢慢写盘（`SharedPreferences.commit` 8000ms），主线程只是想进去读一下配置也排在门口；输入事件投到主线程，5 秒没人接，系统就判 ANR。主线程栈只告诉你「我在门口等」，**必须找 `held by thread 12`** 才知道谁拿着钥匙、在屋里干什么。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `EventLogTags.logtags:17` 的 `am_anr` 格式与 `ActivityManagerService.java:17981/18003` 的 `inputDispatchingTimedOut`：ANR 入口。
2. `/data/anr` 栈里的 `waiting to lock <0x0a1b2c3d> ... held by thread 12` 与后台线程 `locked <0x0a1b2c3d>`：锁持有者定位法。
3. `ActivityManagerService.java:510`（`/data/anr` 目录）与 `:3524`（`maybePruneOldTraces`）：现场取证与裁剪。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用「monitor、Binder、ANR」这些词，把「为什么点一下要 5 秒还没反应」讲明白。

**我的 30 秒人话版**：
> 应用里有一间「配置工具间」，只有一把钥匙。后台线程先拿走钥匙，在里面慢慢把配置写到磁盘上，要花 8 秒。这时用户点了设置页，主线程也想进工具间拿配置，只能站在门口等。点击事件送到主线程却 5 秒没人处理，系统就弹「应用无响应」。看主线程的现场照片只知道它在门口等，要找到「谁拿着钥匙」的那条线程记录，才能发现是在写盘拖住了所有人。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 怎么知道是输入超时而不是 Service 超时 | 2.3 节 `am_anr` 的 reason 是 `Input dispatching timed out`；4.3 节 Service 无 `serviceTimeout` 记录 | 先读事件日志的 reason，把范围缩到输入链路 |
| 主线程明明卡在 `ConfigStore.get`，为什么不是 `get` 慢 | 5.2 节 `main` 状态 `Blocked`、`waiting to lock ... held by thread 12`；5.5 节误判表 | 栈顶方法只是「等锁的位置」，根因在持锁线程 `BackgroundThread-2` 的 `commit` |
| 怎么区分「分发器卡」还是「App 没消费」 | 4.2 节 `PendingEvent` 的 `age=5.1s`、`waitQueue=1`；Q2 | 事件已投到 App，是 App 主线程没处理完，不是 InputDispatcher 丢事件 |
| 为什么不是 Binder 慢 | 5.3 节：主线程栈无 `BinderProxy.transact`；Perfetto system_server 只有 0.2ms 的 `inputDispatchingTimedOut`；Q7 | 排除跨进程调用与系统服务卡死，问题在应用自己的锁 |
| 为什么只把 `commit` 改 `apply` 还不够 | Q6：`apply()` 只是把写盘异步化，内存更新仍在锁内，读写同一把锁仍会等锁；7.1 节锁内快照、锁外 IO | 修复要同时改锁粒度与 IO 模型 |

**本轮过关标准**：合上文档，能用「钥匙 + 门口等 + 写盘」讲清三要素（谁等锁、谁持锁、持锁在做什么），并说出「主线程栈不够，要看持有者线程」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 4 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么不能只看 ANR 的主线程栈？
   - **答**：主线程栈只显示「在等」，不显示「谁持有」；必须找 `held by thread` 指向的线程栈，看它是否在 IO/Binder/锁，否则会把「等锁」误判成「方法本身慢」。
   - **源码证据**：5.2 节 `"main" ... Blocked` 与 `held by thread 12`；Q4；5.5 节第一行误判。
2. **追问**：在 `/data/anr` 里具体怎么一步步找到锁持有者？
   - **答**：先看 ANR 进程主线程，取 `waiting to lock <0x0a1b2c3d>` 的 `held by thread 12`；再在同文件找 `"BackgroundThread-2" prio=5 tid=12` 的栈，看到它在 `SharedPreferencesImpl$EditorImpl.commit` 且 `locked <0x0a1b2c3d>`。
   - **源码证据**：5.2 节节选栈；Q3；5.4 节取证顺序「先看 ANR 进程主线程 → 找 `held by thread` → 找该线程栈」。
3. **追问**：怎么证明不是系统服务或 Binder 卡住？
   - **答**：主线程栈没有 `BinderProxy.transact`；`dumpsys input` 显示事件已到 App；Perfetto 里 system_server 没有长 slice，只有 0.2ms 超时回调；`dumpsys activity processes` 的 `mState=TOP`/`mAdj=0` 正常。
   - **源码证据**：5.3 节三点排除；4.1 节进程字段；Q7；3.4 节「system_server 的 `inputDispatchingTimedOut` 只有 0.2ms」。
4. **追问**：`SharedPreferences.commit` 为什么会卡 8 秒？用 `apply()` 就高枕无忧了吗？
   - **答**：`commit()` 同步写盘并等待 fsync，存储慢/文件大/低电量限速时显著变长；`apply()` 只把写盘异步化，内存更新仍在锁内，主线程与后台仍可能争同一把锁，所以修复重点是「锁内快照、锁外 IO」。
   - **源码证据**：Q5、Q6；7.1 节修复示意；3.3 节 Perfetto `SharedPreferences.commit 8000ms`。
5. **追问**：现场 `/data/anr` 文件为什么会丢，该怎么抓？
   - **答**：系统会保留最近若干份，`maybePruneOldTraces`（`:3524`）会清理旧文件；ANR 对话框出现后可能继续写新 trace，所以第一时间 `adb pull /data/anr/`，目录位置在 `ActivityManagerService.java:510`。
   - **源码证据**：5.4 节、2.2 节采集脚本第 3 步；Q8 的 AMS 收集流程。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「ANR 一定伴随高 CPU / 主线程一定在忙」→ 错。本例 `/data/anr` 主线程是 `Blocked`，`Load: 4.2 / 3.8 / 3.1` 不高，锁等待/IO 等待时 CPU 可能很低（5.1 节、5.5 节、6.1 节 H2）。
- **反例 2**：「主线程栈在 `ConfigStore.get`，所以是 `get` 慢」→ 错。`get()` 只是等锁位置，真正慢的是持锁线程的 `SharedPreferences.commit`（5.2 节、5.5 节、6.2 节根因）。
- **反例 3**：「`dumpsys input` 里出现 `PendingEvent`，所以是 InputDispatcher 卡了」→ 错。`PendingEvent` 的 `age` 大且 `FocusedWindows` 正确，说明事件已投递、App 没消费（4.2 节、Q2）。
- **反例 4**：「把主线程里的 `commit()` 改成 `apply()` 就彻底不会 ANR」→ 错。`apply()` 不改变锁内内存更新，读写同一把锁仍可能等锁；7.1 节还要求缩小锁范围、主线程只读快照、启动路径异步预热（Q6、Q10）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `am_anr` 的五个字段或 reason 判断 → 回看 2.3、4.1。
2. 只会念主线程栈，找不到 `held by thread 12` 对应线程 → 回看 5.2、5.4、Q3。
3. 把 `PendingEvent` 当成分发器故障，或忘了用 `dumpsys input` 区分 → 回看 4.2、Q2、8.1 第 3 条。
4. 修复只提 `apply()`，说不出「锁内快照、锁外 IO」→ 回看 7.1、Q6。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一排查框架迁移到其他主线程阻塞 ANR。

**三句话压缩版**：
1. **是什么**：本例 ANR 是输入分发超时 + 主线程等锁——应用自己的对象锁保护「读缓存 + 写 SharedPreferences」，后台线程持锁同步 `commit`，主线程在 `MainActivity.onCreate` 等同一把锁。
2. **怎么走**：`am_anr` 的 `Input dispatching timed out` 定位输入链 → `dumpsys input` 的 `PendingEvent.age=5.1s` 证明事件已到 App 未消费 → `/data/anr` 主线程 `waiting to lock` 指向 `held by thread 12` → 后台线程 `SharedPreferencesImpl$EditorImpl.commit` 持锁 8000ms → Perfetto `MonitorContendedEnter 5000ms` 与 `commit 8000ms` 重叠。
3. **为什么/边界**：修复是缩小锁范围 + 锁内快照、锁外 IO/`apply()` + 主线程不做同步 IO + `StrictMode`/慢消息监控；ART 锁实现、fsync 与 Binder 驱动属边界，排查到栈帧与 3.4 节时间线即可。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左边画时间轴：`InputDispatcher` 投递 → `PendingEvent age=5.1s` → `am_anr`；下面并列 `main` 的 `MonitorContendedEnter 5000ms` 与 `BackgroundThread-2` 的 `commit 8000ms` 两条重叠长条。
- 右边画锁：一个方框写 `LOCK <0x0a1b2c3d>`，两条箭头——`ConfigStore.get`（main，`Blocked`）等锁；`ConfigStore.persist` / `commit`（thread 12，`Runnable`）持锁。
- 底部写修复四步：锁内快照、锁外 IO、主线程不同步 IO、StrictMode/慢消息监控。

**迁移题（换场景仍用同一框架）**：
- 问题：另一个应用在 `BroadcastReceiver.onReceive` 里同步写数据库，随后输入事件也无响应并触发 ANR，如何复用本案例？
- 参考思路：先看 `am_anr`/EventLog 的 reason 确认是哪条链；用 `dumpsys input` 的 `PendingEvent.age` 判断事件是否已到 App；抓 `/data/anr` 找主线程 `waiting to lock` 与 `held by thread N`；再到对应线程栈看是否在同步 IO/锁；最后用 Perfetto 对齐主线程 `MonitorContendedEnter` 与持锁线程耗时。修复同样按「锁内定位、锁外执行」与「主线程不做同步 IO」。
- **参考思路的正确性提示**：本案例所有字段、命令与行号来自第 2～5 章与 Q1-Q10；迁移场景里的 `BroadcastReceiver` 只用于说明「先确认 ANR 类型」的方法，具体 reason 以现场 `am_anr` 为准。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出从 `am_anr` 到锁持有者线程的四步取证链，并标出 `PendingEvent.age`、`waiting to lock`、`held by thread 12`、`SharedPreferences.commit`。
2. 解释为什么「只有主线程栈就能定位根因」是错的，并说出 `dumpsys input` 如何区分分发器与 App。
3. 给定「修复后 ANR 次数 10/10 → 0/10」，用 4 项验证指标说明修复有效（`MonitorContendedEnter`、`onCreate` 时长、重复点击、StrictMode）。

**回到原文补课路径**：
- ANR 类型与 EventLog：回看 1.2、2.1、2.3。
- 时间线与 Perfetto SQL：回看 3.3、3.4、3.5。
- dumpsys 字段：回看 4.1、4.2、4.4、4.5。
- 栈与误判：回看 5.2、5.3、5.4、5.5。
- 根因与修复：回看第 6 章、7.1、7.2、Q3、Q4、Q6。

---

## 附：本案例命令速查

```bash
adb logcat -b events -v threadtime | grep -E "am_anr|am_proc_start"
adb shell dumpsys activity processes | grep -A20 "com.example.vehicle.settings"
adb shell dumpsys input | grep -A10 "PendingEvent"
adb pull /data/anr/
adb shell perfetto -o /data/misc/perfetto-traces/anr.perfetto-trace -t 10s \
  -s sched freq idle am wm binder_driver
```
