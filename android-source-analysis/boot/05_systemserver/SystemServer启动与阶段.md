# SystemServer 启动与阶段（功能 05）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/base/services/java/com/android/server/SystemServer.java`、`frameworks/base/services/core/java/com/android/server/SystemServiceManager.java`、`SystemService.java`、`SystemServerInitThreadPool.java`、`Watchdog.java`、`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`。
> 一句话摘要：`system_server` 是 Zygote fork 出来的 **Java 系统服务容器**；它按 Bootstrap → Core → Other 三段启动上百个服务，再用六个 `BootPhase` 把「服务可用」逐级通知给所有 `SystemService`，最后在 AMS 的 `systemReady` 里置 `sys.boot_completed=1`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

`system_server` 是一个普通 Java 进程，但它的地位特殊：

- 由 Zygote 通过 `forkSystemServer` 创建（见 `boot/04_zygote`），入口是 `SystemServer.main`（`SystemServer.java:664`）→ `new SystemServer().run()`（`:777`）。
- 它持有 `ActivityManagerService`、`PackageManagerService`、`WindowManagerService`、`InputManagerService` 等核心服务的实例；这些服务通过 Binder 暴露给 App 和系统进程。
- 它崩溃会触发运行时重启（runtime restart）：Zygote 重新 fork 一个 `system_server`，但内核与 init 不重启。

### 1.2 为什么（Why）——6 个设计要点

1. **单进程承载系统服务，降低跨进程成本**：AMS/PKMS/WMS 之间大量同步调用，如果各自独立进程，Binder 往返会把开机时间拉长；放在同一个 `system_server` 里可以直接方法调用。
2. **三段式启动解决依赖环**：Bootstrap 放「没有它后面都起不来」的服务（Watchdog、Installer、ATMS/AMS、PKMS），Core 放基础能力（Battery、UsageStats），Other 放「依赖前面服务」的窗口、网络、SystemUI。
3. **BootPhase 把「启动完成」拆成可订阅的阶段**：`SystemService` 不需要知道别人什么时候起好，只需实现 `onBootPhase`，由 `SystemServiceManager` 按阶段统一回调（`SystemServiceManager.java:279`）。
4. **并行初始化缩短关键路径**：`SystemServerInitThreadPool.submit`（`SystemServerInitThreadPool.java:79`）把 SystemConfig 等不阻塞主链的任务丢到线程池，主线程继续往下走。
5. **Watchdog 尽早启动**：`startBootstrapServices` 第一件事就是 `Watchdog.getInstance().start()`（`SystemServer.java:1097-1099`），保证「早期启动死锁」也能被看门狗抓到。
6. **AMS 是「启动完成」的最终裁决者**：`PHASE_BOOT_COMPLETED` 由 AMS 的 `systemReady` 触发（`ActivityManagerService.java:5238`），随后才置 `sys.boot_completed=1`（`:5268`），避免服务还没好就通知 App。

### 1.3 怎么做（How）

一句话：**Zygote fork 出 `system_server` → `SystemServer.main` 创建实例并 `run` → `createSystemContext` 建系统 Context → `startBootstrapServices` 起 Watchdog/Installer/ATMS/AMS/PKMS → `startCoreServices` 起基础服务 → `startOtherServices` 起 WMS/网络/SystemUI 并逐阶段 `startBootPhase` → AMS `systemReady` 触发 `PHASE_BOOT_COMPLETED` 并置 `sys.boot_completed=1`**。

### 1.4 启动阶段总图

```mermaid
graph TD
    ZYG["Zygote forkSystemServer"]
    MAIN["SystemServer.main 行664"]
    RUN["run 行777"]
    CTX["createSystemContext 行1077"]
    BOOT["startBootstrapServices 行1092"]
    CORE["startCoreServices 行1387"]
    OTHER["startOtherServices 行1455"]
    PHASE["SystemServiceManager.startBootPhase 行279"]
    SR["AMS.systemReady 行2883"]
    DONE["PHASE_BOOT_COMPLETED 与 sys.boot_completed 行5238/5268"]
    ZYG --> MAIN --> RUN --> CTX --> BOOT --> CORE --> OTHER --> PHASE --> SR --> DONE
```

**评述**：图中的 `PHASE` 不是一次调用，而是从 `PHASE_WAIT_FOR_DEFAULT_DISPLAY` 到 `PHASE_BOOT_COMPLETED` 的多次回调；每次回调都会遍历所有已注册的 `SystemService`。

---

## 2. 核心代码剖析

### 2.1 知识点一：main 只做两件事，run 才是启动主体

```java
// frameworks/base/services/java/com/android/server/SystemServer.java 行 664-666（实测）
public static void main(String[] args) {
    new SystemServer().run();
}

// 行 777-788（实测，节选）
private void run() {
    TimingsTraceAndSlog t = new TimingsTraceAndSlog();
    try {
        t.traceBegin("InitBeforeStartServices");
        SystemProperties.set(SYSPROP_START_COUNT, String.valueOf(mStartCount));
        SystemProperties.set(SYSPROP_START_ELAPSED, String.valueOf(mRuntimeStartElapsedTime));
        SystemProperties.set(SYSPROP_START_UPTIME, String.valueOf(mRuntimeStartUptime));
        EventLog.writeEvent(EventLogTags.SYSTEM_SERVER_START,
                mStartCount, mRuntimeStartUptime, mRuntimeStartElapsedTime);
        // ...
```

**描述**：`main` 只是创建实例并调 `run`；真正的启动逻辑、计时、系统属性写入都在 `run`。`TimingsTraceAndSlog` 的每个 `traceBegin/traceEnd` 会进入 `system_server` 的 atrace/systrace，是开机耗时分解的第一手数据。

**为什么**：把「进程入口」与「启动编排」分开，便于测试与 runtime restart 复用；`SYSPROP_START_COUNT`、`SYSPROP_START_ELAPSED`、`SYSPROP_START_UPTIME` 是判断「冷启动/运行时重启」和计算开机时长的基础。

**表：启动计时的三个时间源**

| 时间源 | 含义 | 用途 |
|---|---|---|
| `elapsedRealtime` | 含休眠的单调时间 | 统计 `system_server` 生命周期 |
| `uptimeMillis` | 不含休眠 | 统计 CPU 唤醒后的启动耗时 |
| `EventLog SYSTEM_SERVER_START` | 事件日志 | `logcat -b events` / bootstat 对账 |

### 2.2 知识点二：createSystemContext 是「系统进程的 Context」

```java
// SystemServer.java 行 1077-1084（实测）
private void createSystemContext() {
    ActivityThread activityThread = ActivityThread.systemMain();
    mSystemContext = activityThread.getSystemContext();
    mSystemContext.setTheme(DEFAULT_SYSTEM_THEME);

    final Context systemUiContext = activityThread.getSystemUiContext();
    systemUiContext.setTheme(DEFAULT_SYSTEM_THEME);
}
```

**描述**：`ActivityThread.systemMain()` 在 `system_server` 进程里初始化一个「没有 App 的 ActivityThread」，从而拿到 `ContextImpl`、`Resources`、`PackageManager` 等系统 Context。后续所有 `SystemService` 的构造都依赖这个 Context。

**为什么**：系统服务也需要 `Context` 来访问资源、数据库、包信息；但系统进程没有 Activity，不能走普通 App 的 `ActivityThread.main`，因此用 `systemMain` 走一条精简路径。

**易错点**：`createSystemContext` 必须在 `startBootstrapServices` 之前；否则 `SystemService` 构造里拿不到 `Context`。

### 2.3 知识点三：Bootstrap 段决定「系统能不能起来」

```java
// SystemServer.java 行 1092-1107（实测，节选）
private void startBootstrapServices(@NonNull TimingsTraceAndSlog t) {
    t.traceBegin("startBootstrapServices");

    // Start the watchdog as early as possible so we can crash the system server
    // if we deadlock during early boot
    t.traceBegin("StartWatchdog");
    final Watchdog watchdog = Watchdog.getInstance();
    watchdog.start();
    mDumper.addDumpable(watchdog);
    t.traceEnd();

    Slog.i(TAG, "Reading configuration...");
    final String TAG_SYSTEM_CONFIG = "ReadingSystemConfig";
    t.traceBegin(TAG_SYSTEM_CONFIG);
    SystemServerInitThreadPool.submit(SystemConfig::getInstance, TAG_SYSTEM_CONFIG);
    t.traceEnd();
    // ...
```

```java
// SystemServer.java 行 1160-1168（实测，节选）
t.traceBegin("StartActivityManager");
ActivityTaskManagerService atm = mSystemServiceManager.startService(
        ActivityTaskManagerService.Lifecycle.class).getService();
mActivityManagerService = ActivityManagerService.Lifecycle.startService(
        mSystemServiceManager, atm);
mActivityManagerService.setSystemServiceManager(mSystemServiceManager);
mActivityManagerService.setInstaller(installer);
mWindowManagerGlobalLock = atm.getGlobalLock();
t.traceEnd();
```

```java
// SystemServer.java 行 1270-1277（实测，节选）
t.traceBegin("StartPackageManagerService");
try {
    Watchdog.getInstance().pauseWatchingCurrentThread("packagemanagermain");
    Pair<PackageManagerService, IPackageManager> pmsPair = PackageManagerService.main(
            mSystemContext, installer, domainVerificationService,
            mFactoryTestMode != FactoryTest.FACTORY_TEST_OFF, mOnlyCore);
    mPackageManagerService = pmsPair.first;
    // ...
```

**描述**：Bootstrap 段按「Watchdog → SystemConfig（并行）→ ATMS/AMS → DataLoader → Incremental → Power/Thermal → PKMS」推进。ATMS 先于 AMS 创建，因为 AMS 持有 ATMS 的引用；PKMS 在 AMS 之后、WMS 之前，因为 WMS 需要包信息与资源。

**为什么**：这些服务互相依赖，且都是「没有它后面起不来」的强依赖；`SystemServerInitThreadPool` 只用于不阻塞主链的 SystemConfig，不能把 AMS/PKMS 这种有顺序依赖的服务丢进去。

**表：Bootstrap 段关键顺序**

| 顺序 | 服务 | 行号 | 为什么在这个位置 |
|---|---|---|---|
| 1 | Watchdog | 1097-1099 | 越早越好，抓早期死锁 |
| 2 | SystemConfig | 1106 | 并行读配置，不阻塞主链 |
| 3 | ATMS | 1162-1163 | AMS 依赖它的 global lock |
| 4 | AMS | 1164-1166 | 进程/组件管理的基础 |
| 5 | PKMS | 1273 | WMS 与后续服务需要包信息 |
| 6 | WMS | 1642 | 依赖 AMS/输入/显示 |

### 2.4 知识点四：Core 段是「基础能力」

```java
// SystemServer.java 行 1387-1398（实测，节选）
private void startCoreServices(@NonNull TimingsTraceAndSlog t) {
    t.traceBegin("startCoreServices");
    t.traceBegin("StartSystemConfigService");
    mSystemServiceManager.startService(SystemConfigService.class);
    t.traceEnd();

    t.traceBegin("StartBatteryService");
    mSystemServiceManager.startService(BatteryService.class);
    t.traceEnd();
    // ...
```

**描述**：Core 段放 Battery、UsageStats、WebViewUpdate 等「不参与启动关键路径，但很多服务要用」的基础能力。它们通常不阻塞开机，但必须在 Other 段之前注册。

**为什么**：把「必须尽早」与「必须存在」分开；Core 段服务可以按需延迟初始化，减少 Bootstrap 段的压力。

### 2.5 知识点五：Other 段起 WMS/SystemUI，并推进 BootPhase

```java
// SystemServer.java 行 1639-1648（实测，节选）
t.traceBegin("StartWindowManagerService");
mSystemServiceManager.startBootPhase(t, SystemService.PHASE_WAIT_FOR_SENSOR_SERVICE);
wm = WindowManagerService.main(context, inputManager, !mFirstBoot, mOnlyCore,
        new PhoneWindowManager(), mActivityManagerService.mActivityTaskManager);
ServiceManager.addService(Context.WINDOW_SERVICE, wm, /* allowIsolated= */ false,
        DUMP_FLAG_PRIORITY_CRITICAL | DUMP_FLAG_PROTO);
ServiceManager.addService(Context.INPUT_SERVICE, inputManager,
        /* allowIsolated= */ false, DUMP_FLAG_PRIORITY_CRITICAL);
t.traceEnd();
```

```java
// SystemServer.java 行 2883 与 3152（实测，节选）
mActivityManagerService.systemReady(() -> {
    // ...
});
// ...
startSystemUi(context, windowManagerF);
```

**描述**：Other 段是启动的「长尾」：WMS、Input、网络、SystemUI 都在这里。`startBootPhase` 在关键节点推进，例如 WMS 前先等 sensor service；`AMS.systemReady` 里再触发 `PHASE_BOOT_COMPLETED`。

**为什么**：这些服务依赖前面所有基础服务，且启动耗时长；把它们放 Other 段可以让 Bootstrap/Core 的关键路径更短。

### 2.6 知识点六：BootPhase 是「启动完成」的订阅机制

```java
// frameworks/base/services/core/java/com/android/server/SystemService.java 行 77-121（实测，节选）
public static final int PHASE_WAIT_FOR_DEFAULT_DISPLAY = 100;
public static final int PHASE_LOCK_SETTINGS_READY = 480;
public static final int PHASE_SYSTEM_SERVICES_READY = 500;
public static final int PHASE_ACTIVITY_MANAGER_READY = 550;
public static final int PHASE_THIRD_PARTY_APPS_CAN_START = 600;
public static final int PHASE_BOOT_COMPLETED = 1000;
```

```java
// frameworks/base/services/core/java/com/android/server/SystemServiceManager.java 行 279-313（实测，节选）
public void startBootPhase(@NonNull TimingsTraceAndSlog t, int phase) {
    if (phase <= mCurrentPhase) {
        throw new IllegalArgumentException("Next phase must be larger than previous");
    }
    mCurrentPhase = phase;
    Slog.i(TAG, "Starting phase " + mCurrentPhase);
    for (int i = 0; i < serviceLen; i++) {
        final SystemService service = mServices.get(i);
        service.onBootPhase(mCurrentPhase);
    }
    if (phase == SystemService.PHASE_BOOT_COMPLETED) {
        final long totalBootTime = SystemClock.uptimeMillis() - mRuntimeStartUptime;
        t.logDuration("TotalBootTime", totalBootTime);
        SystemServerInitThreadPool.shutdown();
    }
}
```

**描述**：`SystemServiceManager` 维护 `mServices` 列表与 `mCurrentPhase`；每次 `startBootPhase` 遍历所有服务回调 `onBootPhase`。阶段必须单调递增，重复或回退会抛异常。

**为什么**：服务之间不需要互相持有引用；AMS 在合适时机推进阶段，所有服务按自己的逻辑响应。`PHASE_BOOT_COMPLETED` 后关闭 `SystemServerInitThreadPool`，防止后台任务继续拖慢启动。

**图**：

```mermaid
stateDiagram-v2
    [*] --> WAIT_DISPLAY: PHASE_WAIT_FOR_DEFAULT_DISPLAY 100
    WAIT_DISPLAY --> LOCK_READY: PHASE_LOCK_SETTINGS_READY 480
    LOCK_READY --> SYS_READY: PHASE_SYSTEM_SERVICES_READY 500
    SYS_READY --> AMS_READY: PHASE_ACTIVITY_MANAGER_READY 550
    AMS_READY --> APPS_CAN_START: PHASE_THIRD_PARTY_APPS_CAN_START 600
    APPS_CAN_START --> BOOT_DONE: PHASE_BOOT_COMPLETED 1000
```

### 2.7 知识点七：AMS systemReady 才置 boot_completed

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 5238 与 5268（实测，节选）
mSystemServiceManager.startBootPhase(t, SystemService.PHASE_BOOT_COMPLETED);
// ...
SystemProperties.set("sys.boot_completed", "1");
```

**描述**：`PHASE_BOOT_COMPLETED` 先回调所有服务，再置 `sys.boot_completed=1`；顺序不能反，否则 App 可能在服务未就绪时收到 `BOOT_COMPLETED` 广播。

**为什么**：`sys.boot_completed` 是 init、App、测试框架判断「开机完成」的公共信号；必须等 AMS 把 Home、广播、服务都准备好。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant ZYG as Zygote
    participant SS as SystemServer
    participant SSM as SystemServiceManager
    participant AMS as ActivityManagerService
    participant PKMS as PackageManagerService
    participant WMS as WindowManagerService
    ZYG->>SS: forkSystemServer 后执行 main
    SS->>SS: run 与 createSystemContext
    SS->>SSM: startBootstrapServices
    SSM->>AMS: startService ATMS 与 AMS
    SS->>PKMS: PackageManagerService.main
    SS->>SSM: startCoreServices
    SS->>SSM: startOtherServices
    SSM->>WMS: WindowManagerService.main
    SS->>AMS: systemReady
    AMS->>SSM: startBootPhase PHASE_BOOT_COMPLETED
    AMS->>AMS: set sys.boot_completed 1
```

**评述**：图中 Zygote 只负责 fork；`system_server` 内部是「顺序 + 阶段回调」的混合模型，顺序保证依赖，阶段保证解耦。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. system_server 是怎么起来的？
**常考厂商**：小米 / OPPO / 华为
**考点**：Zygote fork 与 SystemServer 入口
**答案**：
- Zygote 解析到 `--start-system-server` 后，在 `ZygoteInit.main` 里调 `forkSystemServer`（`ZygoteInit.java:987-988`）。
- 子进程执行 `SystemServer.main`（`SystemServer.java:664`）→ `new SystemServer().run()`（`:777`）。
- **加分项**：`system_server` 崩溃只触发 runtime restart，不重启内核；`sys.boot_completed` 可用来区分冷启动与运行时重启。

### Q2. SystemServer 为什么分 Bootstrap/Core/Other 三段？
**常考厂商**：字节 / 阿里
**考点**：服务依赖排序
**答案**：
- Bootstrap：Watchdog、SystemConfig、ATMS/AMS、PKMS 等「没有它后面起不来」的服务（`SystemServer.java:1092`）。
- Core：Battery、UsageStats 等基础能力（`:1387`）。
- Other：WMS、Input、网络、SystemUI 等长尾服务（`:1455`）。
- **加分项**：三段不是按「重要性」分，而是按「依赖顺序 + 是否阻塞关键路径」分。

### Q3. SystemService 的 onBootPhase 是谁调的？
**常考厂商**：vivo / 荣耀
**考点**：BootPhase 机制
**答案**：
- `SystemServiceManager.startBootPhase`（`SystemServiceManager.java:279`）遍历 `mServices`，逐个调 `service.onBootPhase(phase)`。
- 阶段常量在 `SystemService.java:77-121`，从 100 到 1000 单调递增。
- **加分项**：阶段回退会抛 `IllegalArgumentException`；`PHASE_BOOT_COMPLETED` 后关闭 `SystemServerInitThreadPool`。

### Q4. AMS 和 ATMS 谁先启动？
**常考厂商**：小米 / 比亚迪
**考点**：AMS/ATMS 关系
**答案**：
- ATMS 先：`ActivityTaskManagerService.Lifecycle` 先 `startService`（`SystemServer.java:1162-1163`）。
- AMS 后：`ActivityManagerService.Lifecycle.startService` 持有 ATMS 引用（`:1164-1165`）。
- **加分项**：`mWindowManagerGlobalLock = atm.getGlobalLock()`（`:1168`），AMS 与 WMS 共用同一把全局锁。

### Q5. PKMS 在哪个阶段启动？为什么在 AMS 之后？
**常考厂商**：OPPO / 腾讯
**考点**：PKMS 启动位置
**答案**：
- Bootstrap 段，AMS 之后、WMS 之前：`PackageManagerService.main`（`SystemServer.java:1273`）。
- AMS 需要包信息来管理进程/组件；WMS 需要包信息解析窗口主题与权限。
- **加分项**：PKMS 启动时 Watchdog 会 `pauseWatchingCurrentThread("packagemanagermain")`（`:1272`），避免扫描耗时误触发看门狗。

### Q6. SystemServer 启动慢，怎么定位？
**常考厂商**：字节 / 快手
**考点**：TimingsTraceAndSlog 与 boot_progress
**答案**：
- `SystemServer.run` 用 `TimingsTraceAndSlog` 包住每个阶段（`SystemServer.java:778`），atrace/systrace 可看到 `startBootstrapServices`、`StartPackageManagerService` 等区间。
- `logcat -b events | grep boot_progress` 看 `boot_progress_system_run`、`boot_progress_pms_*`、`boot_progress_ams_ready`。
- **加分项**：`adb shell bootstat` 可打印已记录的启动事件；`perfboot.py` 是 init 侧的事件列表。

### Q7. PHASE_BOOT_COMPLETED 与 sys.boot_completed 谁先？
**常考厂商**：华为 / 传音
**考点**：开机完成信号
**答案**：
- 先 `startBootPhase(PHASE_BOOT_COMPLETED)`（`ActivityManagerService.java:5238`），再 `SystemProperties.set("sys.boot_completed","1")`（`:5268`）。
- 顺序反了会让 App 在服务未就绪时收到 `BOOT_COMPLETED`。
- **加分项**：`dev.bootcomplete` 是另一个兼容属性，加密进度场景下可能延后。

### Q8. SystemServer 死锁了会怎样？
**常考厂商**：小米 / 美团
**考点**：Watchdog
**答案**：
- `Watchdog` 在 Bootstrap 第一件事启动（`SystemServer.java:1097-1099`），周期性检查 monitor。
- 超时会 dump 线程栈并 kill `system_server`，触发 runtime restart。
- **加分项**：`/data/anr` 与 `logcat -b crash` 是定位死锁的第一手材料。

### Q9. SystemServerInitThreadPool 能放哪些任务？
**常考厂商**：阿里 / 大疆
**考点**：并行初始化
**答案**：
- 只放「不阻塞主链、不依赖后续服务」的任务，例如 `SystemConfig::getInstance`（`SystemServer.java:1106`）。
- 池上限与关闭时机在 `SystemServerInitThreadPool.java:49/79/144`；`PHASE_BOOT_COMPLETED` 后 `shutdown`。
- **加分项**：把 AMS/PKMS 丢进去会破坏依赖顺序，导致空指针或启动失败。

### Q10. 怎么判断是冷启动还是 system_server 重启？
**常考厂商**：OPPO / 车厂
**考点**：启动类型判断
**答案**：
- `SystemServer` 构造里读 `sys.boot_completed`：已为 1 说明是 runtime restart（`SystemServer.java:685`）。
- `SYSPROP_START_COUNT` 递增；`EventLog SYSTEM_SERVER_START` 记录次数。
- **加分项**：冷启动看 `boot_progress_start`，runtime restart 没有内核/init 阶段事件。

---

## 5. 新手阅读指引

#### 第 1 步：先看入口与三段
- **读什么**：`SystemServer.java:664-666`、`:777-788`、`:1092`、`:1387`、`:1455`。
- **为什么读**：建立「main → run → 三段」的骨架。
- **答案要点**：main 只创建实例；run 负责计时与编排；三段按依赖排序。
- **自测问题**：为什么 Watchdog 要在 Bootstrap 第一件事启动？

#### 第 2 步：跟一次 ATMS/AMS/PKMS 启动
- **读什么**：`:1160-1168`、`:1270-1277`、`:1639-1648`。
- **为什么读**：这是开机关键路径的核心。
- **答案要点**：ATMS 先于 AMS；PKMS 在 AMS 后；WMS 在 Other 段。
- **自测问题**：为什么 PKMS 启动时要暂停 Watchdog？

#### 第 3 步：读 BootPhase
- **读什么**：`SystemService.java:77-121`、`SystemServiceManager.java:279-313`、`ActivityManagerService.java:5238/5268`。
- **为什么读**：理解「服务如何知道开机到哪一步」。
- **答案要点**：阶段单调递增；遍历所有服务；BOOT_COMPLETED 后置 `sys.boot_completed`。
- **自测问题**：阶段回退会发生什么？

#### 动手验证
```bash
adb logcat -b events | grep -E "boot_progress|system_server"
adb shell getprop sys.boot_completed
adb shell dumpsys activity | head -40
adb shell bootstat
```

---

## 6. 边界说明

**深入分析**：
- SystemServer 三段启动、BootPhase 机制、AMS/PKMS/WMS 的启动顺序、Watchdog 与 SystemServerInitThreadPool。

**简要说明**：
- 各具体 `SystemService` 的内部实现不在本文展开，分别见 AMS/WMS/PKMS/Camera 专题。
- Zygote fork 细节见 `boot/04_zygote`；init 细节见 `boot/02_init`。

**明确不做**：
- 不猜测厂商 `SystemServer` 私有扩展（如 MTK 的 `sMtkSystemServerIns`）的内部实现；只标注调用点。
- 不把 `system_server` 当成「内核启动」的一部分；它只是用户态服务容器。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["SystemServer"]
    SELF --> ZYG["Zygote"]
    SELF --> INIT["init"]
    SELF --> SSM["SystemServiceManager"]
    SELF --> AMS["AMS 与 ATMS"]
    SELF --> PKMS["PKMS"]
    SELF --> WMS["WMS 与 Input"]
    SELF --> WD["Watchdog"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| Zygote | fork 出 system_server | `ZygoteInit.forkSystemServer` | 创建进程、继承预加载资源 |
| init | 启动 zygote 服务、属性触发 | `init.rc`、`init.zygote64_32.rc` | 进程拉起与属性 |
| SystemServiceManager | 注册与阶段回调 | `SystemServiceManager.java` | 服务生命周期编排 |
| AMS/ATMS | 进程/组件/Home | `ActivityManagerService.java` | 系统运行与 App 启动 |
| PKMS | 包信息 | `PackageManagerService.java` | 包扫描/安装/权限 |
| WMS/Input | 窗口与输入 | `WindowManagerService.java` | 显示与交互 |
| Watchdog | 死锁检测 | `Watchdog.java` | 超时 dump 与重启 |

**逐模块业务说明**：
- **Zygote**：只负责 fork，不参与 SystemServer 内部编排；`system_server` 的 Java 代码在子进程里跑。
- **init**：通过 `init.rc` 的 `start zygote` 拉起 Zygote；`sys.boot_completed` 等属性可触发 init 动作。
- **SystemServiceManager**：持有所有 `SystemService`，负责 `startService` 与 `startBootPhase`。
- **AMS/ATMS**：系统运行的核心；`systemReady` 是开机完成的最后一道闸。
- **PKMS**：包与权限的权威；启动扫描直接影响开机时长。
- **WMS/Input**：窗口与输入；依赖 AMS/PKMS，启动在 Other 段。
- **Watchdog**：独立线程，监控 system_server 死锁。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 system_server 当成 init 的一部分**：它是 Zygote fork 的 Java 进程，init 只负责拉起 Zygote。
2. **以为所有服务都在 Bootstrap 起**：WMS/Input/SystemUI 在 Other 段，PKMS 在 Bootstrap 后段。
3. **把 `PHASE_BOOT_COMPLETED` 与 `sys.boot_completed` 混为一谈**：前者是服务回调，后者是全局属性；顺序是先回调再置属性。
4. **在 SystemServerInitThreadPool 里放有顺序依赖的任务**：会破坏启动顺序。
5. **忽略 runtime restart**：`sys.boot_completed` 已为 1 时，`system_server` 重启不会重新走内核/init。

### 8.2 调试入口

```bash
adb logcat -b events | grep -E "boot_progress|system_server"
adb logcat -s SystemServer Watchdog ActivityManager
adb shell getprop | grep -E "sys.boot_completed|init.svc.zygote|ro.boottime"
adb shell dumpsys activity processes | head -60
adb shell bootstat
```

### 8.3 版本差异

- Android 13 的 `SystemServer` 已拆出 `SystemServerInitThreadPool`、`TimingsTraceAndSlog`；老版本用 `SystemServerTiming`。
- `PHASE_*` 常量在本基线为 100/480/500/550/600/1000；不同版本可能增减阶段。
- MTK 基线有 `sMtkSystemServerIns` 等私有打点，跨项目需复核。

### 8.4 面试陷阱

- **陷阱**：「system_server 崩了会重启手机」——只 runtime restart，不重启内核。
- **陷阱**：「AMS 先于 ATMS」——ATMS 先，AMS 持有 ATMS 引用。
- **高分思路**：把「Zygote fork → 三段启动 → BootPhase → AMS systemReady → boot_completed」串成一条线，每段给一个真实行号。

### 8.5 与其他专题的衔接

- Zygote 细节：`boot/04_zygote`。
- init：`boot/02_init`。
- AMS 启动：`ams/01_launch`。
- PKMS 扫描：`pkm/03_scan`。
- WMS 启动：`wms/01_launch`。
- 开机优化：`boot/06_boot_optimization`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把 SystemServer 的启动步骤再列一遍，而是把「知道它分三段」变成「能讲清依赖顺序与 BootPhase 订阅机制」：先用 ZPD 找到缺失的脚手架，再用费曼三轮——第 1 轮讲给门外汉，第 2 轮扛同事追问，第 3 轮讲给面试官并迁移到「开机慢 / system_server 重启」场景。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Java 进程与 Context 的概念；系统服务是 Java 对象；服务需要「启动顺序」 | 不看本文能说出「为什么有些服务必须等别的服务先起来」 | 答不出先补 `boot/01_overview` 的 system_server 阶段 |
| 最近发展区（借力可学会） | `main` 与 `run` 的分工、`createSystemContext`、Bootstrap/Core/Other 三段与关键顺序（Watchdog → SystemConfig → ATMS/AMS → PKMS → WMS）、六个 `BootPhase`、`SystemServiceManager.startBootPhase`、AMS `systemReady` 与 `sys.boot_completed`、Watchdog 与并行线程池 | 借助 2.1-2.7 锚点，能复述「谁先谁后、为什么、谁回调谁」 | 先看 1.4 图 → 合上文档口述 → 卡壳处回看对应行 |
| 超出当前区（暂不要求） | 各具体 `SystemService` 的内部实现（AMS/WMS/PKMS 细节）、厂商私有扩展（如 MTK 的 `sMtkSystemServerIns`） | 知道它们属于各自专题与厂商代码即可 | 读第 6 章边界说明；后续看 `boot/06_boot_optimization` 与 `ams/01_launch` |

**先行组织者（读前 30 秒）**：把 SystemServer 想成「开公司」——先请保安（Watchdog）并让行政去读制度（SystemConfig，可并行），再把核心业务部门（ATMS、AMS、PKMS）按依赖建起来，接着开基础部门（Core 段），最后开对外窗口与前台（Other 段）；每到一个里程碑，就在公告栏广播一次「公司开到第几步了」（`startBootPhase`），最后由 AMS 宣布开业（`sys.boot_completed=1`）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `frameworks/base/services/java/com/android/server/SystemServer.java` 行 664 的 `main`、行 777 的 `run`、行 1092 `startBootstrapServices`、行 1387 `startCoreServices`、行 1455 `startOtherServices`。
2. `frameworks/base/services/core/java/com/android/server/SystemServiceManager.java` 行 279-313 的 `startBootPhase`：遍历 `mServices` 逐个回调 `onBootPhase`，`PHASE_BOOT_COMPLETED` 后关闭 `SystemServerInitThreadPool`（行 311）。
3. `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 5238 的 `startBootPhase(PHASE_BOOT_COMPLETED)` 与行 5268 的 `SystemProperties.set("sys.boot_completed", "1")`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Binder、BootPhase、Watchdog 这些词，讲清「系统总管为什么不能一口气把所有部门都开起来」。

**我的 30 秒人话版**：
> 系统总管是一个大 Java 程序，它要拉起一百多个部门。部门之间互相依赖：管包的部门要先知道有哪些 App，管窗口的部门要先知道包和权限，所以只能按顺序分三批开工——先建不可缺的核心部门，再建基础部门，最后建窗口、网络、界面这些长尾部门。每开一批，总管就在公告栏上写「现在到第几步」，需要知道进度的部门自己去听；等所有部门都好了，才宣布「系统启动完成」。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 系统总管是谁拉起来的 | `ZygoteInit.java:987-988` 调 `forkSystemServer`、`Zygote.java:485`（Q1、2.1 节） | 它是 zygote 在 `--start-system-server` 下 fork 的 Java 子进程，不是 init 直接起的 |
| 为什么 Watchdog 要第一个启动 | `SystemServer.java:1097-1099`、Q8（2.3 节） | 越早越好，早期启动万一死锁也能被看门狗抓到并 dump 线程栈 |
| 公告栏上的「第几步」是什么 | `SystemService.java:77-121` 的六个 `PHASE_*`、`SystemServiceManager.java:279-313`（2.6 节） | 那是 `BootPhase` 常量，服务实现 `onBootPhase` 后按阶段统一被回调，不需要互相持有引用 |

**本轮过关标准**：合上文档，能用「保安 + 三批部门 + 公告栏 + 开业」讲清 SystemServer 的启动模型，并说出「为什么 ATMS 在 AMS 之前、PKMS 在 AMS 之后」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲错的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 ATMS 必须先于 AMS 启动？
   - **答**：AMS 持有 ATMS 的引用，并且要拿 ATMS 的全局锁（`mWindowManagerGlobalLock = atm.getGlobalLock()`）；所以先 `startService` 出 ATMS，再启动持有它的 AMS。
   - **源码证据**：2.3 节、Q4；`SystemServer.java:1160-1168`。
2. **追问**：PKMS 启动时为什么 Watchdog 要暂停盯当前线程？
   - **答**：PKMS 启动要扫描包、解析 Manifest、校验签名，耗时很长；`pauseWatchingCurrentThread("packagemanagermain")` 避免这段正常的长耗时被误判为死锁。
   - **源码证据**：2.3 节、Q5；`SystemServer.java:1270-1277`。
3. **追问**：`PHASE_BOOT_COMPLETED` 和 `sys.boot_completed=1` 谁先，顺序能反吗？
   - **答**：先 `startBootPhase(PHASE_BOOT_COMPLETED)` 回调所有服务，再 `SystemProperties.set("sys.boot_completed", "1")`；顺序反了，App 可能在服务未就绪时收到 `BOOT_COMPLETED` 广播。
   - **源码证据**：2.7 节、Q7；`ActivityManagerService.java:5238/5268`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「system_server 崩溃会重启手机」→ 错。只会触发 runtime restart，由 zygote 重新 fork 一个 system_server，内核与 init 不重启（8.4 节、1.1 节）。
- **反例 2**：「AMS 先于 ATMS」→ 错。ATMS 先创建，AMS 持有 ATMS 引用（8.4 节、Q4）。
- **反例 3**：「所有服务都在 Bootstrap 段启动」→ 错。WMS/Input/SystemUI 在 Other 段，PKMS 在 Bootstrap 后段（8.1 节、2.3 表）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出三段各自的入口行与代表服务 → 回看 2.3-2.5、Q2。
2. 解释不了「`startBootPhase` 只调一次」的误解 → 回看 1.4 评述、2.6、Q3。
3. 分不清「runtime restart」与「冷启动」的现象 → 回看 Q10、8.1 节第 5 条。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 SystemServer，并能把同一框架迁移到「判断是冷启动还是 system_server 重启」。

**三句话压缩版**：
1. **是什么**：system_server 是 zygote fork 出来的 Java 系统服务容器，按 Bootstrap → Core → Other 三段启动上百个服务，并用 `BootPhase` 逐级通知所有 `SystemService`。
2. **怎么走**：`SystemServer.main`（664）→ `run`（777）→ `createSystemContext`（1077）→ Bootstrap（1092，Watchdog 1097、SystemConfig 1106、ATMS/AMS 1160-1168、PKMS 1273）→ Core（1387）→ Other（1455，WMS 1642、SystemUI 3152）→ `startBootPhase`（`SystemServiceManager.java:279`）→ AMS `systemReady`（2883）→ `PHASE_BOOT_COMPLETED`（5238）→ `sys.boot_completed=1`（5268）。
3. **为什么/边界**：三段解决依赖环，阶段回调解耦服务；具体服务实现与厂商扩展属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部写 `Zygote forkSystemServer`，下面一柱三个方框：`Bootstrap 1092`（在框内写 Watchdog 1097 → SystemConfig 1106 → ATMS/AMS 1160 → PKMS 1273）、`Core 1387`、`Other 1455`（写 WMS 1642、SystemUI 3152）；右侧画一条竖轴，标 100 → 480 → 500 → 550 → 600 → 1000 六个刻度（`SystemService.java:77-121`）；最底部写 `AMS.systemReady 2883 → startBootPhase 5238 → set sys.boot_completed 5268`。

**迁移题（换场景仍用同一框架）**：
- 问题：设备中台「系统界面卡死、随后自动恢复」，怎么判断是冷启动重启还是 system_server 的 runtime restart？
- 参考思路：`SystemServer` 构造里读 `sys.boot_completed`，已为 1 说明是 runtime restart（`SystemServer.java:685`）；看 `SYSPROP_START_COUNT` 是否递增、`EventLog SYSTEM_SERVER_START` 是否再记一次；冷启动会有 `boot_progress_start` 与内核 / init 阶段事件，runtime restart 没有内核 / init 阶段事件。
- **参考思路的正确性提示**：判据来自 Q10、2.1 节与 1.2 节故障隔离说明。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出三段入口、关键服务顺序与六个 `BootPhase` 刻度。
2. 解释为什么「ATMS 先于 AMS、PKMS 在 AMS 后、WMS 在 Other 段」，并各给一个行号。
3. 给定「`sys.boot_completed` 迟迟不置 1」，按 `boot_progress_system_run`、三段启动、BootPhase、AMS `systemReady` 写出定位顺序。

**回到原文补课路径**：
- 入口与三段：回看 2.1-2.5、1.4 图。
- BootPhase 与 systemReady：回看 2.6、2.7、Q3、Q7。
- 调试与版本差异：回看 8.2、8.3；`boot/04_zygote`、`boot/06_boot_optimization`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../12_debugging/Boot调试手册.md)。
