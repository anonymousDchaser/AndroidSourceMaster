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

## 附：本案例命令速查

```bash
adb logcat -b events -v threadtime | grep -E "am_anr|am_proc_start"
adb shell dumpsys activity processes | grep -A20 "com.example.vehicle.settings"
adb shell dumpsys input | grep -A10 "PendingEvent"
adb pull /data/anr/
adb shell perfetto -o /data/misc/perfetto-traces/anr.perfetto-trace -t 10s \
  -s sched freq idle am wm binder_driver
```
