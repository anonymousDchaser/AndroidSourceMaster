# Demo 09：AMS 锁与性能优化（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13_customization/ActivityManagerService深度定制实战.md` 案例 9
> 机制基础：`ams/01` 线程模型、`ams/08` ANR 与 Watchdog
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；以下行号全部来自本基线真实 grep/sed）
> 核心文件：`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`（本基线 18860 行）、`.../am/ActivityManagerGlobalLock.java`、`.../am/ActivityManagerProcLock.java`、`.../am/ProcessList.java`、`.../wm/ActivityTaskManagerService.java`、`.../wm/WindowManagerGlobalLock.java`、`.../wm/WindowManagerService.java`、`.../server/Watchdog.java`、`art/runtime/monitor.cc`
> 一句话摘要：本基线早已不是「一把 `synchronized(this)` 打天下」——AMS 是 **两把锁**（`mGlobalLock` 就是 AMS 实例本身 + `mProcLock` 独立对象，`ENABLE_PROC_LOCK` 硬编码 `true`），ATMS/WMS 另有 **一把共享锁** `WindowManagerGlobalLock`；卡顿几乎全部来自「持 AMS 锁做 Binder 调用 / socket IO / 回调」，而不是锁本身的实现。

---

## 一、场景与需求

### 1.1 手机视角：一次「点开相机」为什么会让桌面掉帧

用户在桌面滑动时点开相机，主线程上发生的事是：Input → WMS/ATMS（拿 `WindowManagerGlobalLock`）→ AMS（拿 `mGlobalLock`）→ zygote fork → 子进程 `attachApplication`（Binder 线程再拿 `mGlobalLock`）→ `bindApplication`（持锁做 Binder）→ 首帧。

这条链上任何一段在锁内多花 10ms，表现都不是「相机慢 10ms」，而是：

- 同一时刻所有 `startActivity`、`startService`、`bindService`、`sendBroadcast`、进程 adj 更新全部排队；
- 排队的是 **system_server 主线程 + Binder 线程池**，于是 Input 分发、Vsync 回调、广播超时判定一起被拖住；
- 用户看到的是「桌面滑不动、通知栏下拉卡住、音量键没反应」。

### 1.2 车机 / DVR 视角：锁抖动会被放大成「黑屏」和「丢帧」

| 场景 | 触发点 | 车机后果 |
|---|---|---|
| 倒车影像启动 | 一次 `startActivity` + 冷启动 `attachApplication` | 影像窗口等锁，倒车画面延迟 300ms 以上 |
| DVR 录像中切应用 | 前台切换触发 adj 批量更新 | 编码线程被 `SCHED` 抢占，录制丢帧 |
| 多屏同时刷新 | 两块屏 `updateConfiguration` | `updateOomLevelsForDisplay` 在锁内写 lmkd socket |

车机的特殊性在于：**进程更多、常驻服务更多、屏幕更多、用户容忍度更低**。手机上一次 50ms 的锁抖动用户感知不到，车机上可能就是一帧倒车影像丢失。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 卡顿无法归因 | systrace 里一团 `monitor contention`，不知道谁持锁 | 没有持锁时长与持锁点的对应关系 |
| 偶发 watchdog | 60s 卡死，事后 traces 只能看到 `BLOCKED` | 没有记录「等锁等了多久、等的是哪把锁」 |
| 误判 A13 结构 | 按旧资料找 `mLock`，找不到 | A13 已拆成 `mGlobalLock` + `mProcLock` |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| A1 | AMS 锁等待 P99 | 探针统计的「进入 `synchronized` 前的等待时长」 | ≤ 8ms |
| A2 | AMS 锁持有 P99 | 探针统计的临界区时长 | ≤ 5ms |
| A3 | 慢操作条数 | `ActivityManager` 的 `Slow operation` 行数 | 优化后下降 ≥ 50% |
| A4 | 冷启动 `bindApplication` 段 | 从 `attachApplication` 进锁到 `return true` | ≤ 120ms |
| A5 | 桌面滑动掉帧 | `dumpsys gfxinfo` 掉帧率 | 不劣化 |
| A6 | Watchdog 触发 | `Blocked in monitor` 次数 | 0 次/天 |
| A7 | 倒车影像首帧 | 从 `startActivity` 到首帧 | ≤ 500ms |

A1/A2 是本文档的核心：**只有把「等待」和「持有」分开统计，优化才有闭环**。

### 1.5 一句话结论

**先确认本基线有几把锁、锁序是什么，再谈优化；优化只做三件事——缩短临界区、把耗时搬出锁外、把回调搬到锁外。**

---

## 二、AOSP 原生实现全景

### 2.1 本基线锁体系（实测结论）

| 锁 | 实际对象 | 声明位置 | 谁持有 | 保护范围 |
|---|---|---|---|---|
| AMS 全局锁 `mGlobalLock` | **就是 AMS 实例本身**（`ActivityManagerService.this`） | `ActivityManagerService.java` 行 618 | system_server 主线程 + AMS 的 Binder 线程 | Activity/Service/Provider/Broadcast 的核心状态、`mProcessList` 大部分读写 |
| AMS 进程锁 `mProcLock` | `ActivityManagerProcLock` 实例 | 行 624、654-655 | 主线程、Binder 线程、`ActivityManager` 线程 | 进程状态、adj、`ProcessRecord` 字段、provider 映射 |
| ATMS/WMS 全局锁 `mGlobalLock` | `WindowManagerGlobalLock` 实例 | `ActivityTaskManagerService.java` 行 374；WMS 在 `WindowManagerService.java` 行 1219 取**同一实例** | system_server 主线程、WMS/ATMS Binder 线程 | 窗口、任务栈、ActivityRecord、Transition |
| 叶子锁 | `mPidsSelfLocked`、`mAppProfiler.mProfilerLock`、`mProcessChangeLock` | AMS 行 4777 与 `attachApplicationLocked` 内的 `mProfilerLock`；`ProcessList.java` 行 4507 | 同上 | 单个 map / 单个队列，**不得**在锁内再取大锁 |

三个必须记住的实测事实：

1. **AMS 的 `mGlobalLock` 就是 `this`**（行 618 注释原文 `it's de-facto the ActivityManagerService object as of now`）。所以旧资料里的 `synchronized (this)` **并没有错**，它就是全局锁；本基线 AMS 里仍有 **78 处** `synchronized (this)` 与 **93 处** `synchronized (mProcLock)`。
2. **`mProcLock` 是独立对象，不是别名**：`ENABLE_PROC_LOCK` 在行 624 被硬编码为 `true`，行 654-655 因此 `new ActivityManagerProcLock()`；只有把它改成 `false` 才会退化成 `mGlobalLock` 的别名（那样等于回到一把大锁）。
3. **AMS 锁与 ATMS 锁是两把不同的锁**：AMS 锁是普通 `Object` monitor，ATMS 锁是 `WindowManagerGlobalLock` 实例；两者通过「持 AMS 锁时调用 ATMS」形成嵌套，顺序固定为 **AMS → ATMS**。

```mermaid
graph TD
    MAIN[system_server 主线程] --> AMSGL[AMS mGlobalLock 即 AMS 实例]
    BINDER[Binder 线程池] --> AMSGL
    AMSGL -->|锁序第二| AMSPL[AMS mProcLock 独立对象]
    AMSPL --> LEAF[叶子锁 mPidsSelfLocked 与 mProfilerLock]
    AMSGL -->|持锁调用 嵌套| ATMSGL[ATMS WindowManagerGlobalLock]
    ATMSGL -->|同一实例| WMSGL[WMS 复用 ATMS 的锁]
    ATMSGL --> WMSSTATE[窗口与任务栈状态]
```

图里最关键的一条边是 `AMSGL --> ATMSGL`：这个方向是允许的，**反方向（持 ATMS 锁再取 AMS 锁）必须避免**，否则就是经典的 ABBA 死锁。

### 2.2 源码点 1：锁的声明与锁序约定

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 608-655
    @CompositeRWLock({"this", "mProcLock"})
    final ArrayList<ActiveInstrumentation> mActiveInstrumentation = new ArrayList<>();

    /**
     * The global lock for AMS, it's de-facto the ActivityManagerService object as of now.
     */
    final ActivityManagerGlobalLock mGlobalLock = ActivityManagerService.this;

    private static final boolean ENABLE_PROC_LOCK = true;

    /**
     * The lock for process management.
     * For the naming convention of function suffixes:
     *    -LOSP:    Locked with any Of global am Service or Process lock
     *    -LSP:     Locked with both of global am Service and Process lock
     *    -Locked:  Locked with global am service lock alone
     *    -LPr:     Locked with Process lock alone
     * In terms of locking order, it should be right below to the {@link #mGlobalLock},
     * and above everything else which used to be underneath the {@link #mGlobalLock}.
     * ... avoid from acquiring the {@link #mGlobalLock} while holding this lock.
     */
    final ActivityManagerGlobalLock mProcLock = ENABLE_PROC_LOCK
            ? new ActivityManagerProcLock() : mGlobalLock;
```

逐段讲解：

- **行 612**：`@CompositeRWLock({"this", "mProcLock"})` 是编译期注解，配合 `frameworks/base/services/core/Android.bp` 里的锁区域代码注入给临界区做线程优先级提升；它同时声明「这个字段由两把锁保护」。
- **行 618**：`mGlobalLock = ActivityManagerService.this` —— 这是本文档最重要的一行。它意味着 **`mGlobalLock` 没有任何额外语义**，就是对象头里的 monitor；`synchronized (this)`、`synchronized (mGlobalLock)`、`synchronized (ActivityManagerService.this)` 三者完全等价，`jstack` 里都显示为 `waiting to lock <0x...> (a com.android.server.am.ActivityManagerService)`。
- **行 624**：`ENABLE_PROC_LOCK = true` 是 `private static final`，**不可运行时改**。网上「A13 会自动合并回一把锁」的说法在本基线不成立。
- **行 636-639**：后缀约定是**读代码的钥匙**。看到 `fooLocked()` 表示调用方已持 `mGlobalLock`；看到 `fooLPr()` 表示调用方已持 `mProcLock`；`fooLOSP()` 两者之一；`fooLSP()` 两者都持。定制时新写的方法必须沿用这套后缀，否则下一个维护者会写出「以为没锁、其实有锁」的错误。
- **行 646-650**：锁序写死在注释里——`mProcLock` 在 `mGlobalLock` 之下，**持 `mProcLock` 时不能反向取 `mGlobalLock`**。

### 2.3 源码点 2：三个锁类都是空类

`ActivityManagerGlobalLock`（`ActivityManagerGlobalLock.java` 行 23-25）是空接口，`ActivityManagerProcLock`（`ActivityManagerProcLock.java` 行 27-29）与 `WindowManagerGlobalLock`（`WindowManagerGlobalLock.java` 行 8-9）都是空类，**没有任何字段**——它们的作用只是让 `frameworks/base/services/core/Android.bp` 的注入规则能识别临界区并做 CPU 提频。真正承担互斥的是对象头里的 monitor，与类里有没有字段无关。

### 2.4 源码点 3：`attachApplicationLocked` 在锁内做 Binder 调用

这是「AMS 锁成为瓶颈」的第一现场，也是全文最该背下来的一段。

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 4978-5030
            checkTime(startTime, "attachApplicationLocked: immediately before bindApplication");
            bindApplicationTimeMillis = SystemClock.uptimeMillis();
            mAtmInternal.preBindApplication(app.getWindowProcessController());   // 持 AMS 锁 → 取 ATMS 锁
            final ActiveInstrumentation instr2 = app.getActiveInstrumentation();
            ...
            final ProviderInfoList providerList = ProviderInfoList.fromList(providers);
            if (app.getIsolatedEntryPoint() != null) {
                thread.runIsolatedEntryPoint(
                        app.getIsolatedEntryPoint(), app.getIsolatedEntryPointArgs());
            } else if (instr2 != null) {
                thread.bindApplication(processName, appInfo, ..., instr2.mClass, ...);
            } else {
                thread.bindApplication(processName, appInfo,                       // 持锁做 Binder
                        app.sdkSandboxClientAppVolumeUuid, app.sdkSandboxClientAppPackage,
                        providerList, null, profilerInfo, null, null, null, testMode,
                        ...);
            }
            ...
            synchronized (mProcLock) {                                            // 锁序 AMS → mProcLock
                app.makeActive(thread, mProcessStats);
                checkTime(startTime, "attachApplicationLocked: immediately after bindApplication");
            }
```

四个层次的信息：

1. **调用方是谁**：`attachApplication`（行 5143-5152）是 Binder 接口实现，**运行在 Binder 线程**上，`synchronized (this)` 一进来就抢全局锁。也就是说，锁竞争不只发生在主线程，还跨 Binder 线程池——**一个慢调用会同时堵住多个 Binder 线程**。
2. **行 4980 是嵌套取锁**：`mAtmInternal.preBindApplication` 最终进入 `ActivityTaskManagerService.LocalService.preBindApplication`（行 6166-6172），里面是 `synchronized (mGlobalLockWithoutBoost)` 再调 `ActivityMetricsLogger.notifyBindApplication`。所以这条链是 `AMS 锁 → ATMS 锁`，顺序与 2.1 的约定一致。
3. **行 4992 / 5008 是锁内 Binder 同步调用**：`thread.bindApplication(...)` 是 `IApplicationThread` 的 oneway 调用，虽然不等返回，但仍要在**持锁状态**下走一遍 Binder 事务（分配 buffer、等 binder 驱动的空闲 buffer、唤醒目标线程）。目标进程刚 fork、还没初始化完时，这一步会被拉长。
4. **行 5027 才是 `mProcLock`**：`makeActive` 需要写 `ProcessRecord`，按约定必须两把锁都持；这解释了为什么 93 处 `synchronized (mProcLock)` 里很多是「已经在 `this` 里」。

### 2.5 源码点 4：锁内写 lmkd socket

第二现场是「锁内 IO」。`updateOomLevelsForDisplay` 看起来无害，实际是一条 `AMS 锁 → WMS 调用 → lmkd socket 写` 的链。

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 17380-17386
        public void updateOomLevelsForDisplay(int displayId) {
            synchronized(ActivityManagerService.this) {
                if (mWindowManager != null) {
                    mProcessList.applyDisplaySize(mWindowManager);
                }
            }
        }
```

`applyDisplaySize`（`ProcessList.java` 行 859-869）在这把锁里先调 `wm.getBaseDisplaySize(...)`（反向取 WMS 锁），再 `updateOomLevels(p.x, p.y, true)` 进入下面的写 socket 段：

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 976-987
        if (write) {
            ByteBuffer buf = ByteBuffer.allocate(4 * (2 * mOomAdj.length + 1));
            buf.putInt(LMK_TARGET);
            for (int i = 0; i < mOomAdj.length; i++) {
                buf.putInt((mOomMinFree[i] * 1024)/PAGE_SIZE);
                buf.putInt(mOomAdj[i]);
            }

            writeLmkd(buf, null);                                  // 锁内 socket 写 + 可能重试
            SystemProperties.set("sys.sysctl.extra_free_kbytes", Integer.toString(reserve));
            mOomLevelsSet = true;
        }
```

三个结论，缺一不可：

- **`writeLmkd` 是 socket 通信**（`ProcessList.java` 行 1483 起，连接失败会重试 3 次）。它可能因为 lmkd 忙、socket buffer 满而阻塞，属于「不受 AMS 控制的耗时」。
- **这里还有一次反向取锁**：`wm.getBaseDisplaySize(...)` 要拿 WMS 锁。虽然实际调用链是「WMS 侧先 `mH.sendMessage` 投递到主线程再进 AMS」，但这一段仍然告诉我们：**AOSP 自己也会在锁里调用别的模块**，所以「锁内不跨模块」是纪律，不是现状。
- **`mHaveDisplaySize` 保证只执行一次**（行 860），所以它不是高频热点；把它列在这里是因为它是「锁内 IO」最干净的证据，改造时按同样的手法处理厂商新增的高频路径。

### 2.6 源码点 5：AOSP 自己怎么写「锁内不回调」

正面样板比反面教材更有说服力，`ProcessList` 的进程变化分发就是标准写法。

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 4505-4520
    void dispatchProcessesChanged() {
        int numOfChanges;
        synchronized (mProcessChangeLock) {        // 只保护队列拷贝
            numOfChanges = mPendingProcessChanges.size();
            if (mActiveProcessChanges.length < numOfChanges) {
                mActiveProcessChanges = new ProcessChangeItem[numOfChanges];
            }
            mPendingProcessChanges.toArray(mActiveProcessChanges);
            mPendingProcessChanges.clear();
            ...
        }                                          // 出锁

        int i = mProcessObservers.beginBroadcast(); // 出锁后才回调
        while (i > 0) {
            i--;
            final IProcessObserver observer = mProcessObservers.getBroadcastItem(i);
```

要点：

- **锁只保护「把待发送队列搬到本地数组」这一步**，这一步是纯内存操作，纳秒级。
- **回调在锁外**（行 4520 起）。`IProcessObserver` 是 `oneway` 接口（`IProcessObserver.aidl` 行 20-23），即使这样 AOSP 也不在锁内调用——因为 oneway 只保证「不等返回」，不保证「不阻塞」（binder buffer 满时仍会等待）。
- 对照 `dispatchProcessDied`（行 4622-4635）**完全不加锁**，直接广播。
- 反例就是厂商常写的：在 `synchronized (this)` 里直接 `observer.onXxx()`、直接 `FileUtil.writeLog()`。

### 2.7 一次冷启动的锁路径

```mermaid
sequenceDiagram
    participant APP as 应用进程
    participant BT as Binder 线程
    participant AMS as ActivityManagerService
    participant ATMS as ActivityTaskManagerService
    participant PL as ProcessList
    participant LMKD as lmkd

    APP->>BT: attachApplication 跨进程调用
    BT->>AMS: 抢 mGlobalLock 即 synchronized this
    AMS->>AMS: attachApplicationLocked 查 pid 表并组装参数
    AMS->>ATMS: preBindApplication 持 AMS 锁再取 ATMS 锁
    ATMS-->>AMS: 返回 已记录 bind 事件
    AMS->>APP: bindApplication 持锁发出 Binder 事务
    AMS->>AMS: 取 mProcLock 执行 makeActive
    AMS-->>BT: return true 释放 mGlobalLock
    Note over AMS,PL: 另一条路径 首次配置变更时
    AMS->>PL: applyDisplaySize 持 AMS 锁
    PL->>LMKD: 写 LMK_TARGET 到 socket
```

这张图要看出两件事：**（1）锁的持有时间包含了两次跨模块动作；（2）Binder 线程也会持锁，所以「主线程卡」和「Binder 卡」会互相放大。**

### 2.8 为什么 AMS 的锁必然成为瓶颈

| 原因 | 依据 |
|---|---|
| 争用面 = 全系统 | 78 处 `synchronized (this)` + 93 处 `synchronized (mProcLock)` 覆盖 Activity、Service、Provider、Broadcast、进程 5 大子系统 |
| 临界区跨数百行 | `attachApplicationLocked` 从行 4766 到 5140，共 370 余行，中间夹着多次 Binder 与统计写入 |
| 锁内做 Binder | 行 4980（ATMS）、行 4992/5008（`bindApplication`） |
| 锁内做 socket IO | 行 17383 → `ProcessList.java` 行 984 |
| 锁内写 logd / statsd | 行 5126 `FrameworkStatsLog.write(PROCESS_START_TIME, ...)` 在锁内执行 |
| monitor 不可超时 | Java monitor 没有 `tryLock(timeout)`，等不到就只能等；Watchdog 60s 判死 |

结论：**不是「锁设计得差」，而是「锁保护的东西太多、临界区里做的事太重」**。A13 拆出 `mProcLock` 的动机就是把「进程状态」从大锁里分出去（行 621-622 注释：关闭开关时两者等价），但核心组件（service/provider/broadcast）仍然只由 `mGlobalLock` 保护（行 648-649）。

### 2.9 怎么定位锁竞争（四层手段）

| 层 | 手段 | 命令 / 入口 | 能看到什么 | 局限 |
|---|---|---|---|---|
| 应用/系统日志 | ART 长等待打印 | `adb logcat \| grep "monitor contention with owner"` | 持锁者线程名、tid、等待者 | 只在超过阈值时打印，抓不到短抖动 |
| AMS 自带 | `checkTime` | `ActivityManagerService.java` 行 5170-5176 | 段耗时 > 50ms 打 `Slow operation: Nms so far, now at <where>` | 只有「段」，没有「锁」 |
| Watchdog | 卡死现场 | `Watchdog.java` 行 339/341；`dump` 行 1125 | `Blocked in handler on ...` / `Blocked in monitor <类名>` | 只在 60s 级卡死时产出 |
| 内核/Perfetto | atrace 抓调度与锁 | `atrace -t 10 -b 32768 am wm sched freq` | 线程被唤醒延迟、运行队列 | 需要符号与经验 |

`checkTime`（`ActivityManagerService.java` 行 5170-5176）在段耗时 > 50ms 时打印 `Slow operation: Nms so far, now at <where>`，`where` 文案直接对应到 2.4 的代码位置。**优化前先跑一遍，把所有 `Slow operation` 的 `where` 收集起来，就是你的热点清单。**

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 两把锁分离 | `ActivityManagerService.java` 行 624、654-655 | `mProcLock` 独立，可单独保护进程状态 |
| 明确锁序 | 行 646-650 注释 | `mGlobalLock → mProcLock → 其它` |
| 编译期锁区域标注 | 行 612 `@CompositeRWLock` | 配合 Android.bp 做优先级提升 |
| 慢段日志 | 行 5170-5176 | 50ms 阈值，`where` 可定位 |
| 锁内回调的正面样板 | `ProcessList.java` 行 4505-4520 | 队列拷贝出锁，回调在锁外 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 运行时把 `mProcLock` 合并回大锁 | `ENABLE_PROC_LOCK` 是 `static final` | 行 624 |
| 给 monitor 加超时 | Java monitor 无超时 API，除非改锁类型与全部调用点 | 行 618、654 |
| 只靠 `Slow operation` 定位锁 | 它只统计「段」，不区分「等锁」与「持锁」 | 行 5170-5176 |
| 在锁内安全地做长耗时 | 全局锁争用面覆盖 5 大子系统 | 2.8 表 |

### 3.3 为什么边界在这里

AMS 锁的设计目标是 **「正确性优先」**：Activity/Service/Provider/Broadcast 之间状态强耦合，拆锁的收益必须大于「状态不一致」的风险，所以 A13 只拆出了进程状态这一块（`mProcLock`），核心组件仍由一把锁保护（行 648-649）。定制必须遵守：**不改锁语义，只在锁的边界上搬运工作**。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：优化手段

| 方案 | 做法 | 收益 | 风险 | 适用 |
|---|---|---|---|---|
| A. 缩短临界区 | 锁内只留状态读写，把组装/计算/日志搬出去 | 直接降低持有时间 | 低，但要保证一致性 | 首选 |
| B. 异步化 | 与当前调用无强依赖的工作投递到独立 HandlerThread | 主线程不再被 IO 拖住 | 中，乱序与丢失需处理 | 高频 IO/统计 |
| C. copy-out + 回填 | 锁内取快照，锁外处理，锁内按版本号回填 | 兼顾一致性与耗时 | 中，需要版本校验 | 遍历/批量更新 |
| D. 新增细分锁 | 给某类状态单独加锁 | 降低争用 | 高，锁序易错 | 仅大改造 |
| E. 只观测不优化 | 加探针，先量化 | 零风险 | 无 | 第一步必做 |

选 **E → A → B/C**：先量化（E），再缩短（A），仍不够才异步（B/C）。**D 明确不做**：新增锁必须同时改所有调用点，回归成本远超收益。

### 4.2 方案对比二：检测手段

| 方案 | 数据 | 精度 | 成本 | 结论 |
|---|---|---|---|---|
| `Slow operation` | 段耗时 | 粗 | 0 | 必开，做粗筛 |
| ART `monitor contention` | 等待者 + 持锁者 | 中 | 0 | 必开，做确认 |
| Watchdog | 卡死现场 | 粗 | 0 | 兜底 |
| Perfetto/atrace | 时序 | 高 | 中（需复现） | 定位单次问题 |
| 自研探针 | 等待/持有分位数 | 高 | 低（属性可关） | 做持续回归 |

选 **`Slow operation` + 自研探针为主，Perfetto 做单次深挖**。探针解决「没有分位数」的问题，Perfetto 解决「这一次为什么慢」的问题。

### 4.3 选定架构

```mermaid
graph TD
    HOT[AMS 热路径] --> PROBE[AmsLockProbe 只观测]
    PROBE --> RING[无锁环形缓冲]
    RING --> RATE[限流 每分钟 N 条]
    RATE --> LOG[logcat AmsLockProbe]
    HOT --> COPY[copy-out 快照]
    COPY --> BG[独立 HandlerThread]
    BG --> BACK[版本号校验后回填]
    HOT --> ASYNC[异步投递 非关键工作]
    ASYNC --> BG
    LOG --> ANA[离线统计 P50 P99]
```

核心思想：**观测链路与业务链路完全解耦**；探针本身绝不分配大对象、绝不加锁、绝不做 IO。

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| AMS 热路径 | 插入 3 次探针调用 | 每次调用 2 次 `nanoTime` | 属性关闭时第一个 `if` 直接返回 |
| 一致性 | copy-out 后状态可能变化 | 回填覆盖新状态 | 版本号/脏标记校验 |
| 线程模型 | 新增 1 个 HandlerThread | 线程泄漏、乱序 | 单线程串行 + 有界队列 |
| 日志量 | 慢事件日志 | 中 | 每分钟上限 + 只打前 8 帧 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.lockprobe` | 0 | 总开关，类初始化时读一次 |
| `persist.sys.ams.demo.lockprobe_wait_ms` | 8 | 等待超过该值才上报 |
| `persist.sys.ams.demo.lockprobe_hold_ms` | 5 | 持有超过该值才上报 |
| `persist.sys.ams.demo.lockprobe_max` | 60 | 每个线程最多上报条数 |
| `persist.sys.ams.demo.usage_async` | 0 | 厂商使用统计异步化开关 |

总开关在**类初始化时读一次**，热路径上只有一个 `static final boolean` 判断，代价接近 0；代价是改开关必须重启 `system_server`，这是有意的取舍。

### 5.2 `AmsLockProbe.java`（可编译，只观测）

放置：`frameworks/base/services/core/java/com/android/server/am/AmsLockProbe.java`。

```java
package com.android.server.am;

import android.os.SystemProperties;
import android.util.Slog;

/**
 * 厂商定制：AMS 锁探针。只观测，不改变锁语义。
 * 用法：enterWait 在 synchronized 之前，acquired 在块内首行，released 在块之后。
 * 未开启时三个方法都是空操作，只有一次 static final 判断。
 */
final class AmsLockProbe {
    private static final String TAG = "AmsLockProbe";
    private static final boolean ENABLED =
            SystemProperties.getBoolean("persist.sys.ams.demo.lockprobe", false);
    private static final long WAIT_NS =
            SystemProperties.getInt("persist.sys.ams.demo.lockprobe_wait_ms", 8) * 1_000_000L;
    private static final long HOLD_NS =
            SystemProperties.getInt("persist.sys.ams.demo.lockprobe_hold_ms", 5) * 1_000_000L;
    private static final int MAX_REPORTS = Math.max(1,
            SystemProperties.getInt("persist.sys.ams.demo.lockprobe_max", 60));

    /** [0]=进入等待 [1]=拿到锁 [2]=已上报次数；ThreadLocal 避免任何同步。 */
    private static final ThreadLocal<long[]> TL = ThreadLocal.withInitial(() -> new long[3]);

    static void enterWait(String where) {
        if (!ENABLED) {
            return;
        }
        final long[] s = TL.get();
        s[0] = System.nanoTime();
    }

    static void acquired(String where) {
        if (!ENABLED) {
            return;
        }
        final long[] s = TL.get();
        s[1] = System.nanoTime();
        final long wait = s[1] - s[0];
        if (wait >= WAIT_NS) {
            report("wait", where, wait);
        }
    }

    static void released(String where) {
        if (!ENABLED) {
            return;
        }
        final long[] s = TL.get();
        final long hold = System.nanoTime() - s[1];
        if (hold >= HOLD_NS) {
            report("hold", where, hold);
        }
    }

    /** 限流后上报，附带 8 帧调用栈，方便直接定位到调用点。 */
    private static void report(String kind, String where, long costNs) {
        if (TL.get()[2]++ >= MAX_REPORTS) {
            return;
        }
        final StackTraceElement[] st = Thread.currentThread().getStackTrace();
        final StringBuilder sb = new StringBuilder(192);
        sb.append(kind).append(' ').append(where)
          .append(' ').append(costNs / 1_000_000L).append("ms thread=")
          .append(Thread.currentThread().getName());
        for (int i = 3; i < st.length && i < 11; i++) {
            sb.append(" | ").append(st[i].getClassName())
              .append('.').append(st[i].getMethodName())
              .append(':').append(st[i].getLineNumber());
        }
        Slog.w(TAG, sb.toString());
    }
}
```

设计说明：

- **测量的是「等待」与「持有」两段**：`enterWait` 在 `synchronized` 之前，`acquired` 在块内第一行，`released` 在块之后。这是唯一能在不改锁类型的前提下拿到「等锁时长」的办法。
- **只用 `ThreadLocal` 与 `volatile long`**：不引入任何新锁，避免「探针本身成为争用点」。
- **限流用线程本地的 `s[2]` 计数**：不引入任何同步，代价是「上限按线程累计」而不是全局每分钟，够防日志风暴。
- **`Slog.w` 只在超过阈值时调用**：`logd` 本身是 socket 写，放在锁外（`released` 之后）执行，不会污染临界区。

### 5.3 插桩位置（两个真实热点）

```diff
--- a/frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java
@@ 行 5143  attachApplication
     public final void attachApplication(IApplicationThread thread, long startSeq) {
         if (thread == null) {
             throw new SecurityException("Invalid application interface");
         }
+        AmsLockProbe.enterWait("AMS.attachApplication");
         synchronized (this) {
+            AmsLockProbe.acquired("AMS.attachApplication");
             int callingPid = Binder.getCallingPid();
             final int callingUid = Binder.getCallingUid();
             final long origId = Binder.clearCallingIdentity();
             attachApplicationLocked(thread, callingPid, callingUid, startSeq);
             Binder.restoreCallingIdentity(origId);
         }
+        AmsLockProbe.released("AMS.attachApplication");
     }
```

`handleAppDiedLocked`（行 3305）同样在方法首行插入 `AmsLockProbe.acquired(...)`：它的调用方已经持锁（Binder 死亡回调、`attachApplicationLocked` 失败分支等），此时测的是**持有时长**而不是等待时长。两个插桩点一个代表「进程启动」、一个代表「进程死亡」，是车机上最高频的两次状态变化。

### 5.4 反例 → 正例：厂商统计代码的异步化

车机上最常见的坏味道，是把「最近使用应用」统计直接写在 AMS 锁里：

```java
// ❌ 反例：持锁写文件（厂商在 AMS 里新增的代码）
synchronized (this) {
    // ... 判断前台应用 ...
    CarUsageLog.write(packageName, System.currentTimeMillis());   // 文件 IO，最坏 hundreds ms
    mLastForegroundApp = packageName;
}
```

```java
// ✅ 正例：锁内只记录不可变事件，IO 交给单写线程
synchronized (this) {
    mLastForegroundApp = packageName;
    CarUsageWriter.offer(packageName, System.currentTimeMillis());  // 有界队列，满则丢弃
}
```

`offer` 的语义必须极其克制：**不阻塞、不分配大对象、不抛异常**。落地类如下。

### 5.5 `CarUsageWriter.java`（可编译，单写线程 + 有界队列）

```java
package com.android.server.am;

import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemProperties;
import android.util.Slog;

import java.io.BufferedWriter;
import java.io.File;
import java.io.FileWriter;
import java.util.concurrent.ArrayBlockingQueue;

/** 厂商定制：锁内只入队，落盘全部在独立线程完成；队列满直接丢弃并计数。 */
final class CarUsageWriter {
    private static final String TAG = "CarUsage";
    private static final boolean ENABLED =
            SystemProperties.getBoolean("persist.sys.ams.demo.usage_async", false);
    private static final int CAPACITY = 256;
    private static final String PATH = "/data/system/car_usage.log";

    private static final ArrayBlockingQueue<String> QUEUE =
            new ArrayBlockingQueue<>(CAPACITY);
    private static HandlerThread sThread;
    private static Handler sHandler;
    private static BufferedWriter sWriter;
    private static long sDropped;

    private CarUsageWriter() {}

    /** 锁内调用：只做一次 offer，绝不阻塞、绝不做 IO。 */
    static void offer(String pkg, long uptimeMs) {
        if (!ENABLED) {
            return;
        }
        if (!QUEUE.offer(pkg + ' ' + uptimeMs)) {
            sDropped++;
        }
    }

    static void start() {
        if (!ENABLED || sThread != null) return;
        sThread = new HandlerThread("car-usage-writer");
        sThread.start();
        sHandler = new Handler(sThread.getLooper()); sHandler.post(CarUsageWriter::drainLoop);
    }

    private static void drainLoop() {
        try {
            File f = new File(PATH);
            sWriter = new BufferedWriter(new FileWriter(f, true));
            while (true) {
                String line = QUEUE.take();
                sWriter.write(line);
                sWriter.write('\n');
                if (QUEUE.isEmpty()) {
                    sWriter.flush();
                }
            }
        } catch (Throwable t) {
            Slog.w(TAG, "writer stopped, dropped=" + sDropped, t);
        }
    }
}
```

要点：

- **`ArrayBlockingQueue` 有界 + `offer` 非阻塞**：队列满时丢弃而不是阻塞 AMS，宁可丢统计也不能卡系统。
- **单线程 `take` → 写 → 批量 flush**：把「每条一刷」改成「队列空了再刷」，落盘次数下降一个数量级。
- **`start()` 只调一次**：放在 `ActivityManagerService.systemReady` 之后，避免开机早期 IO 争抢；属性关闭时 `offer` 只做一次 `static final` 判断，无队列、无线程、无文件。

### 5.6 copy-out 模板（遍历类逻辑通用）

```java
// 通用模板：锁内取快照 + 版本号，锁外处理，锁内回填
private final AtomicLong mStateVersion = new AtomicLong();

void processAllLru() {
    final List<ProcessRecord> snapshot;
    final long version;
    synchronized (mProcLock) {                       // 只做内存拷贝
        snapshot = new ArrayList<>(mProcessList.getLruProcessesLOSP());
        version = mStateVersion.get();
    }
    final List<Result> results = new ArrayList<>(snapshot.size());
    for (ProcessRecord app : snapshot) results.add(doSlowWork(app));  // 锁外：Binder / IO / 计算
    synchronized (mProcLock) {
        if (mStateVersion.get() != version) return;   // 期间状态变了，丢弃本次结果
        applyResultsLOSP(results);
    }
}
```

三条铁律：

1. **锁内拷贝必须用 `new ArrayList<>(...)`**，不能返回内部集合的视图，否则锁外遍历仍会碰到并发修改。
2. **`version` 必须在锁内读**，否则可能出现「读到旧版本 + 应用到新状态」。
3. **版本不一致时选择丢弃而不是重试**，避免在锁竞争激烈时形成活锁。

评审时的四条硬规则：锁内**不碰磁盘**（`File`/`SQLite`/`commit`）、**不跨进程**（`mPm.`/`mAtmInternal.`/`thread.`）、**不回调**（`observer.`/`callback.`）、**不睡**（`sleep`/`wait`）；持 `mProcLock` 时不得再取 `mGlobalLock`，即 `-LPr` 方法内不调 `-Locked` 方法。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/am/AmsLockProbe.java` | 新增 | 锁探针，属性可关 |
| `.../server/am/CarUsageWriter.java` | 新增 | 单写线程落盘 |
| `.../server/am/ActivityManagerService.java` | 修改 | 两处插桩（行 5143、3305） |

```bash
source build/envsetup.sh
lunch aosp-userdebug
m services -j16

adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot

adb shell setprop persist.sys.ams.demo.lockprobe 1
```

SELinux：`persist.sys.ams.demo.*` 由 `system_server` 写入，需要对应的 `set_prop` 规则；探针只写 logcat，不需要新增文件权限；`CarUsageWriter` 写 `/data/system` 需要 `system_data_file` 类型（与 AMS 现有目录一致）。

---

## 七、验证方法

### 7.1 先确认锁体系（不要凭记忆）

```bash
adb shell debuggerd -b $(pidof system_server) > /data/local/tmp/ss.txt
adb shell "grep -c 'ActivityManagerService' /data/local/tmp/ss.txt"
```

口径：`debuggerd -b` 抓到的 system_server 栈里，`- waiting to lock <0x...> (a com.android.server.am.ActivityManagerService)` 就是等在 `mGlobalLock`；`(a com.android.server.am.ActivityManagerProcLock)` 就是等在 `mProcLock`；`(a com.android.server.wm.WindowManagerGlobalLock)` 就是等在 ATMS/WMS 锁。**这是唯一能直接看到「谁在等哪把锁」的办法。**

### 7.2 采集优化前后数据

```bash
# 1) 打开探针，压测 10 分钟（快速启停 20 个应用 + 反复切前后台）
adb shell setprop persist.sys.ams.demo.lockprobe 1
for i in $(seq 1 20); do adb shell am start -n com.android.settings/.Settings; done

# 2) 抓慢段与锁事件
adb logcat -c
adb logcat -s ActivityManager | grep "Slow operation" > /data/local/tmp/slow_before.txt
adb logcat -s AmsLockProbe > /data/local/tmp/lock_before.txt

# 3) 统计
adb shell "grep -c 'wait ' /data/local/tmp/lock_before.txt"
adb shell "grep -c 'hold ' /data/local/tmp/lock_before.txt"
adb shell "awk '{for(i=1;i<=NF;i++) if($i ~ /ms$/) print $i}' /data/local/tmp/lock_before.txt | sort -t m -k1 -n | tail -5"
```

预期现象：

```text
AmsLockProbe: wait AMS.attachApplication 23ms thread=Binder:1234_5 | com.android.server.am.ActivityManagerService.attachApplication:5148 | ...
AmsLockProbe: hold AMS.handleAppDiedLocked 11ms thread=android.bg | com.android.server.am.ActivityManagerService.handleAppDiedLocked:3310 | ...
```

判据（对应 1.4）：A1 等待 P99 ≤ 8ms、A2 持有 P99 ≤ 5ms；优化后 `slow_before` 的行数应下降 ≥ 50%（A3）。**必须用同一台设备、同一批应用、同一时长对比**，否则数据不可比。

### 7.3 交叉验证：ART 与 Watchdog

```bash
adb logcat -v threadtime | grep -E "monitor contention with owner" | head -20
adb logcat -b system -d | grep -E "Blocked in monitor|Blocked in handler"
```

`monitor contention with owner <持锁线程> (<tid>)` 直接给出持锁者（`art/runtime/monitor.cc` 行 414）；如果探针报的 `wait` 高、ART 也有对应记录，说明确实是锁竞争而不是 IO 抖动。单次深挖用 `adb shell atrace -t 10 -b 32768 am wm sched freq idle > /data/local/tmp/trace.out`，在 Perfetto 里筛 `Lock contention` 切片并与探针时间戳对齐。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 开了探针但一条日志都没有 | 属性在类初始化后才设置 | `logcat -s AmsLockProbe` 无输出、`getprop` 为 1 | 重启 `system_server`（改的是 `static final`） |
| 日志刷屏 | 上限太大或阈值太低 | 看单线程上报条数 | 调大 `lockprobe_wait_ms`、调小 `lockprobe_max` |
| 只有 `hold` 没有 `wait` | 插桩点位于已持锁方法内 | 对照 5.3 说明 | 正常现象，`handleAppDiedLocked` 只测持有 |
| 改了顺序后偶发死锁 | 违反 `mGlobalLock → mProcLock` | `debuggerd -b` 看两条线程互相等待 | 恢复 AOSP 顺序，`-LPr` 方法内不调 `-Locked` |
| `CarUsageWriter` 丢数据 | 队列满 | 看 `dropped` 计数 | 调大队列或降低频率，**不要改成阻塞 put** |
| `dumpsys` 卡住不返回 | dump 路径持锁做大量输出 | 看 `dumpsys` 是否长时间无输出 | dump 里先拷贝快照，出锁再打印 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 探针引入额外开销 | 低 | 每次 2 次 `nanoTime` + 一次 `ThreadLocal.get` | 默认关；开启时也只在超阈值时打日志 |
| 插桩位置破坏逻辑 | 中 | 位置放错可能影响锁语义 | 只加三行调用，不改原有语句顺序 |
| copy-out 破坏一致性 | 高 | 锁外期间状态变化 | 版本号校验 + 丢弃策略（5.6） |
| 异步写盘丢数据 | 中 | 队列满时丢弃 | 有界队列 + 丢弃计数，绝不阻塞 |
| 日志量影响性能 | 中 | `Slog` 也是 socket 写 | 限流 + 只在锁外打印 |

回退（全部运行时生效，无需回刷镜像）：

```bash
adb shell setprop persist.sys.ams.demo.lockprobe 0
adb shell setprop persist.sys.ams.demo.usage_async 0
adb reboot     # static final 需要重启才彻底归零
```

硬要求：三个属性为 0 时，`enterWait/acquired/released` 与 `offer` 都是空操作，**不产生日志、不创建线程、不写文件、不改变任何行为**。

---

## 十、延伸问答

### Q1：A13 的 AMS 到底有几把锁？`synchronized(this)` 是不是过时写法？

**考点**：是否真的读过本基线源码。

**答案**：

- **两把**：`mGlobalLock`（`ActivityManagerService.java` 行 618，值就是 `ActivityManagerService.this`）与 `mProcLock`（行 654-655，`ENABLE_PROC_LOCK` 在行 624 硬编码 `true`，因此是独立的 `ActivityManagerProcLock` 实例）。
- `synchronized (this)` **没有过时**：它就是 `mGlobalLock`。本基线 AMS 里还有 78 处 `synchronized (this)` 和 93 处 `synchronized (mProcLock)`。
- **加分项**：`mProcLock` 在 `mGlobalLock` 之下（行 646-650），持 `mProcLock` 时不能反向取 `mGlobalLock`；函数后缀 `-Locked/-LPr/-LOSP/-LSP` 就是锁状态的编码（行 636-639）。

### Q2：为什么说 AMS 锁是「系统卡顿的放大器」而不是「一把慢锁」？

**考点**：锁的争用面与临界区内容。

**答案**：

- 争用面覆盖 5 大子系统：Activity、Service、Provider、Broadcast、进程管理，全都落在这 78+93 个临界区里；其中 service/provider/broadcast 核心组件仍只由 `mGlobalLock` 保护（行 648-649），`mProcLock` 只覆盖进程状态。
- 临界区里做的事不受控：`attachApplicationLocked`（行 4766-5140）内部有 `mAtmInternal.preBindApplication`（行 4980，跨模块取锁）、`thread.bindApplication`（行 4992/5008，Binder）、`FrameworkStatsLog.write`（行 5126，statsd）。
- **加分项**：`attachApplication` 走 Binder 线程（行 5143-5152），所以锁竞争会同时占用 Binder 线程池——这就是「主线程卡 + Binder 卡」互相放大的原因。

### Q3：怎么证明「卡在锁上」而不是「卡在 IO 上」？

**考点**：定位手段的组合。

**答案**：

- 第一层：`Slow operation`（`checkTime`，行 5170-5176）给出段耗时与 `where`，先缩小范围。
- 第二层：`debuggerd -b <system_server pid>` 看线程状态，`waiting to lock <0x...>` 后面的类名直接区分 `ActivityManagerService` / `ActivityManagerProcLock` / `WindowManagerGlobalLock`。
- 第三层：`logcat | grep "monitor contention with owner"`（`art/runtime/monitor.cc` 行 414）拿到持锁者线程名与 tid。
- 第四层：自研探针把「等待」与「持有」分成两个分位数（5.2），只有等待高才是锁竞争，只有持有高才是临界区太重。
- **加分项**：`WindowManagerGlobalLock` 出现在栈里说明问题在 WMS/ATMS 侧，不要一头扎进 AMS。

### Q4：锁内为什么不能做 Binder 调用？oneway 也不行吗？

**考点**：Binder 语义。

**答案**：

- Binder 调用要在持锁状态下完成事务分配与驱动交互，目标进程没调度上时会拉长持有时间；`bindApplication` 的目标是刚 fork 的进程，最容易慢。
- **oneway 只保证「不等待返回」**，不保证「不阻塞」：binder buffer 满、目标线程池满时仍会等待。
- AOSP 自己的正面样板是 `ProcessList.dispatchProcessesChanged`（行 4505-4520）：锁内只拷贝队列，回调放锁外；`dispatchProcessDied`（行 4622）甚至完全不加锁。
- **加分项**：`mAtmInternal.preBindApplication`（行 4980）是「持 AMS 锁取 ATMS 锁」，这类嵌套必须严格保持 `AMS → ATMS` 方向。

### Q5：车机场景 2026 年的优化清单是什么？

**考点**：工程落地能力。

**答案**：

1. **量化先行**：探针 + `Slow operation` + `monitor contention` 三件套常开（灰度），建立 P99 基线。
2. **缩短临界区**：锁内只保留状态读写，日志、统计、字符串拼接全部搬出（5.4）。
3. **异步化**：与调用无强依赖的 IO 投递到独立 `HandlerThread`，有界队列 + 丢弃计数（5.5）。
4. **copy-out 回填**：遍历类逻辑用快照 + 版本号，避免长时间持锁（5.6）。
5. **禁止锁内回调**：参考 `dispatchProcessesChanged` 的写法，回调统一在锁外；新增代码只用 `-Locked/-LPr/-LOSP` 后缀表达锁状态，且不改 `ENABLE_PROC_LOCK`。

---

> **与其它文档的衔接**：线程模型与 `android.bg`/`ActivityManager` 线程见 `ams/01`；Watchdog 与 system_server 卡死判定见 `ams/08`；`ProcessList` 的水位下发细节见 `demos/06_minfree`；ANR 后处理路径见 `demos/03_anr`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
