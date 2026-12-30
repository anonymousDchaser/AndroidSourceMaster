# AMS 启动流程（功能①）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录
> 核心文件：
> - `frameworks/base/services/java/com/android/server/SystemServer.java`
> - `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`
> 所有行号均来自上述文件真实读取，未做任何猜测。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**AMS 是如何被启动的？**——本专题回答的是「`system_server` 进程里，Android 最关键的系统服务 `ActivityManagerService` 是怎么从无到有、到对外可用」的完整过程。

AMS 不是被 `new` 出来就完事，而是作为 `system_server` 进程中的「系统服务」之一，由 `SystemServer` 按引导阶段逐步拉起。它采用 Android 标准的 **SystemService 生命周期模式**：用一个内部类 `Lifecycle extends SystemService` 包裹真正的 `ActivityManagerService` 实例，`SystemServiceManager.startService()` 负责构造并回调 `onStart()`。整个启动被拆成**四个被 SystemServer 在不同时刻调用的时间点**：构造 → `start()` → `setSystemProcess()` → `systemReady()`。

### 1.2 为什么（Why）

1. **为什么用 SystemService 生命周期模式**：AMS 需要接入统一的 `SystemServiceManager`，从而获得 boot phase（分阶段启动）回调与统一的 onStart 时机（`SystemService.java` 的 `PHASE_*` 常量，值 100~1000）。直接 `new` 拿不到这些框架能力。
2. **为什么 ATMS 必须先于 AMS**：AMS 构造时就要 `LocalServices.getService(ActivityTaskManagerInternal.class)`（行 2502），该句柄由 ATMS 注册——ATMS 没起来就是 null（详见第 7 章）。
3. **为什么拆四个时间点**：每个时间点对前置条件的要求不同——`start()` 只要 AMS 自己就绪；`setSystemProcess()` 需要 PKMS 已能查询 `android` 包信息；`systemReady()` 需要几乎所有子系统就绪。强行合并会导致前置条件无法满足或启动顺序死锁。
4. **为什么双通道发布**：对外（跨进程 App）走 Binder（`ServiceManager`），对内（同进程系统服务）走 `LocalServices`，避免同进程内频繁 Binder 序列化（详见第 7 章 7.3 第 3 段）。

### 1.3 怎么做（How）

一句话：**SystemServer 分阶段引导 → Lifecycle 适配器构造 AMS → start 发布内部服务 → setSystemProcess 注册 Binder → systemReady 通知各子系统就绪并启动 Home**。四个时间点分别落在 `SystemServer.java` 行 1092（bootstrap）、行 1327、行 2883。细节见第 2 章（代码）、第 3 章（时序）、第 7 章（模块关系）。

### 1.4 关键设计点与源码证据

**AMS 是如何被启动的？**

**关键设计点（来自真实代码）：**

1. **依赖顺序：ATMS 必须先于 AMS 启动。**
   在 `SystemServer.startBootstrapServices()` 中，先启动 `ActivityTaskManagerService`（行 1162-1163），再把它的实例 `atm` 传给 AMS 的启动入口（行 1164-1165）。原因是 AMS 构造时会通过 `LocalServices.getService(ActivityTaskManagerInternal.class)` 拿到 ATMS 的 LocalService 句柄（行 2502），并在后续所有 Activity 操作中委托给 ATMS。

2. **分阶段就绪，而非一步到位。**
   - 构造方法（行 2399）：初始化所有子系统对象（ProcessList、OomAdjuster、BroadcastQueue[4]、ActiveServices、ContentProviderHelper、UserController、BatteryStatsService 等）。
   - `start()`（行 2538）：把 Binder 服务发布到 `ServiceManager`，并向 `LocalServices` 注册 `ActivityManagerInternal`（供 framework 内部其它模块调用）。
   - `setSystemProcess()`（行 1884，由 `SystemServer` 在 1327 调用）：把 AMS 自身以 `"activity"` 名字注册到 `ServiceManager`，并登记 `system` 进程自身的 `ProcessRecord`。
   - `systemReady()`（行 8218，由 `SystemServer` 在 2883 调用）：通知各子系统就绪，清理升级残留进程，最后启动 Home（Launcher）。

3. **双通道发布**：对外（App 进程）走 Binder（`ServiceManager.addService("activity", this)`）；对内（framework 其它服务）走 `LocalServices.addService(ActivityManagerInternal.class, mInternal)`，避免同进程内频繁跨 Binder。

---

## 2. 核心代码剖析

### 2.0 先看一张图：AMS 启动的四个时间点与两条发布通道

```mermaid
graph TD
    SS["SystemServer 引导"]
    T1["时间点1 构造 new ActivityManagerService"]
    T2["时间点2 start 发布内部服务"]
    T3["时间点3 setSystemProcess 注册 Binder"]
    T4["时间点4 systemReady 就绪并启动 Home"]
    SS -->|"startBootstrapServices 行1092"| T1
    T1 -->|"onStart 回调 行2127"| T2
    T2 -->|"SystemServer 行1327"| T3
    T3 -->|"SystemServer 行2883"| T4
    T1 -.->|"装配子系统 ProcessList OomAdjuster 等"| SUB1["子系统集合 行2425-2492"]
    T2 -.->|"ActivityManagerInternal 同进程通道"| SUB2["LocalServices 行2543"]
    T3 -.->|"ServiceManager.addService activity"| SUB3["Binder 跨进程 行1886"]
    T4 -.->|"startHomeOnAllDisplays 行8326"| SUB4["Launcher 首个应用进程"]
```

**知识点评述（先理解再读码）**：第 2 章 2.1-2.6 的六段代码分别落在上面四个时间点上——2.1（SystemServer 侧编排）是「谁在调」，2.2（Lifecycle）是「怎么被框架管理」，2.3（构造）是「零件怎么装」，2.4/2.5（start/setSystemProcess）是「两条通道怎么开」，2.6（systemReady）是「收尾怎么走」。**读代码时心中要有这张图**：每段代码都在回答「此刻是哪个时间点、前置条件是什么、做完后谁接着用」。注意 AMS 本体在时间点 2 的 `start()` 里**并没有**注册到 ServiceManager——那是时间点 3 的事，原因是注册需要 PKMS 已能查询 `android` 包信息（见 2.5 与第 7 章 7.3 第 3 段）。

### 2.0.1 从 init 到 AMS：完整启动链、阶段与依赖

> 本小节补齐「init → Zygote → SystemServer → AMS」的跨进程链。AMS 不是凭空出现的，它在 `SystemServer.startBootstrapServices()` 里被创建，而 SystemServer 又是 Zygote fork 出来的第一个 Java 进程，Zygote 则由 init 按 `init.rc` 拉起。

```mermaid
graph LR
    INIT["init 第二阶段"]
    ZY["Zygote"]
    SS["SystemServer"]
    ATMS["ATMS"]
    AMS["AMS"]
    READY["AMS.systemReady"]
    HOME["Launcher"]
    INIT -->|"init.rc start zygote 行1037"| ZY
    ZY -->|"forkSystemServer Zygote.java:485"| SS
    SS -->|"startBootstrapServices 行1092"| ATMS
    ATMS -->|"行1162-1163 先启动"| AMS
    AMS -->|"行1164-1165 再启动"| READY
    READY -->|"startHomeOnAllDisplays 行8326"| HOME
```

#### 阶段一：init 拉起 Zygote

```text
# system/core/rootdir/init.rc 行 1037-1038（节选）
start zygote
start zygote_secondary
```

- `init` 第二阶段解析 `init.rc`，按 trigger 执行 `start zygote`；`zygote` 是一个 `service`，由 init fork/exec `/system/bin/app_process`。
- 这里只负责「把 Zygote 进程拉起来」，不关心 Java 层怎么初始化。

#### 阶段二：Zygote 初始化并 fork SystemServer

```java
// frameworks/base/cmds/app_process/app_main.cpp 行 173（伪代码化）
int main(int argc, char** argv) {
    AppRuntime runtime;
    runtime.start("com.android.internal.os.ZygoteInit", args);
}

// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java 行 883（节选）
public static void main(String[] argv) {
    preload(bootTimingsTraceLog);                  // 行 164：预加载类和资源
    zygoteServer = new ZygoteServer(true);         // 行 981：建 zygote socket
    if (startSystemServer) {
        forkSystemServer(...);                     // Zygote.java 行 485：fork 出 system_server
    }
    zygoteServer.runSelectLoop(abiList);           // 行 1002：等待 App fork 请求
}
```

- **为什么要先 preload**：Zygote 预加载常用类和资源，后续 fork 出的 App 共享 COW 页，省内存、加快启动。
- **为什么 SystemServer 由 Zygote fork**：它要继承 preload 的运行时与常用类，同时拿到 zygote socket 的 fork 能力。

#### 阶段三：SystemServer 的 Bootstrap 阶段启动 ATMS/AMS

```java
// frameworks/base/services/java/com/android/server/SystemServer.java
public static void main(String[] args) { ... }     // 行 664
private void run() { ... }                         // 行 777
    startBootstrapServices(t);                     // 行 1092：引导阶段
    startCoreServices(t);                          // 行 1387
    startOtherServices(t);                         // 行 1455
```

Bootstrap 阶段内：

```java
// SystemServer.java 行 1159-1167（节选）
ActivityTaskManagerService atm = mSystemServiceManager.startService(
        ActivityTaskManagerService.Lifecycle.class).getService();   // 1162-1163：ATMS 先起
mActivityManagerService = ActivityManagerService.Lifecycle.startService(
        mSystemServiceManager, atm);                                // 1164-1165：AMS 再起，注入 atm
mActivityManagerService.setSystemServiceManager(mSystemServiceManager);
mActivityManagerService.setInstaller(installer);
```

**为什么放在 Bootstrap 阶段**：

1. AMS/ATMS 是「组件与进程」的总入口，后面大量服务（WMS、PKMS 的部分回调、Power、UserManager 等）都依赖它；
2. ATMS 必须先于 AMS：AMS 构造时要通过 `LocalServices` 拿到 ATMS 句柄，后续 Activity 操作全部委托给 ATMS；
3. 此阶段只做「构造 + start」，真正的 Binder 注册（`setSystemProcess`）要等 PKMS 能查询 `android` 包信息，放在后面的时间点。

**前后依赖**：

| 依赖 | 作用 | 时机 |
|---|---|---|
| `Installer` | 与 installd 通信，建数据目录/dexopt | Bootstrap 内先启动 |
| `ActivityTaskManagerService` | Activity/Task 决策 | AMS 之前 |
| `PackageManagerService` | `setSystemProcess` 需要包信息 | AMS 构造后、注册前 |
| `UserManagerService` / 权限 | 多用户与权限校验 | `systemReady` 前 |
| `WindowManagerService` | Activity 窗口真正添加 | `startOtherServices` 阶段 |

#### 阶段四：AMS 的四个时间点与 boot phase

| 时间点 | 做什么 | 关键行 |
|---|---|---|
| 构造 | 装配 ProcessList/OomAdjuster/AnrHelper 等，拿 ATMS 句柄 | `AMS.java:149` |
| `start()` | 发布 `ActivityManagerInternal` 等内部服务 | `SystemServer:1092` 内 |
| `setSystemProcess()` | 注册 Binder `"activity"`，登记 system 进程 | `SystemServer:1327` |
| `systemReady()` | 各子系统就绪、清理升级残留、启动 Home | `AMS:8218`、`SystemServer:2883`、`startHome:8326` |

Boot phase 的关键节点：

- `PHASE_SYSTEM_SERVICES_READY = 500`：核心系统服务就绪；
- `PHASE_ACTIVITY_MANAGER_READY = 550`：AMS 可用，Activity 可以启动；
- `PHASE_THIRD_PARTY_APPS_CAN_START = 600`：第三方 App 可以启动；
- `PHASE_BOOT_COMPLETED = 1000`：开机完成。

> 读源码时先问三个问题：**现在在哪个阶段？这个阶段的前置依赖是什么？做完之后谁接着用？** 这三问能解释绝大多数「为什么服务启动顺序不能乱」。

### 2.1 SystemServer 启动 AMS（含 ATMS 先行）

`frameworks/base/services/java/com/android/server/SystemServer.java`

```java
// 行 1159-1167（startBootstrapServices 内）
// Activity manager runs the show.
t.traceBegin("StartActivityManager");
// TODO: Might need to move after migration to WM.
ActivityTaskManagerService atm = mSystemServiceManager.startService(
        ActivityTaskManagerService.Lifecycle.class).getService();          // 1162-1163：先启动 ATMS
mActivityManagerService = ActivityManagerService.Lifecycle.startService(
        mSystemServiceManager, atm);                                      // 1164-1165：再启动 AMS，传入 atm
mActivityManagerService.setSystemServiceManager(mSystemServiceManager);    // 1166
mActivityManagerService.setInstaller(installer);                          // 1167
```

`frameworks/base/services/java/com/android/server/SystemServer.java`

```java
// 行 1327：AMS 注册到 ServiceManager 并登记 system 进程
mActivityManagerService.setSystemProcess();
...
// 行 2883：系统就绪，启动各服务回调（含 home）
mActivityManagerService.systemReady(() -> { ... });
```

### 2.2 AMS.Lifecycle（SystemService 模式）

`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`

```java
// 行 2110-2151
public static final class Lifecycle extends SystemService {
    private final ActivityManagerService mService;
    private static ActivityTaskManagerService sAtm;

    public Lifecycle(Context context) {
        super(context);
        mService = new ActivityManagerService(context, sAtm);   // 2116：真正构造 AMS，sAtm 已在前面赋值
    }

    // 静态入口：先记下游的 atm，再委托 SystemServiceManager 启动
    public static ActivityManagerService startService(
            SystemServiceManager ssm, ActivityTaskManagerService atm) {
        sAtm = atm;                                              // 2121
        return ssm.startService(ActivityManagerService.Lifecycle.class).getService(); // 2122
    }

    @Override
    public void onStart() {
        mService.start();                                        // 2127：发布 Binder/Local 服务
    }

    @Override
    public void onBootPhase(int phase) {
        mService.mBootPhase = phase;
        if (phase == PHASE_SYSTEM_SERVICES_READY) {
            mService.mBatteryStatsService.systemServicesReady();
            mService.mServices.systemServicesReady();
        } else if (phase == PHASE_ACTIVITY_MANAGER_READY) {
            mService.startBroadcastObservers();
        } else if (phase == PHASE_THIRD_PARTY_APPS_CAN_START) {
            mService.mPackageWatchdog.onPackagesReady();
        }
    }
}
```

### 2.3 AMS 构造（子系统初始化 + 获取 ATMS 句柄）

`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`

```java
// 行 2399-2430（节选关键初始化）
public ActivityManagerService(Context systemContext, ActivityTaskManagerService atm) {
    LockGuard.installLock(this, LockGuard.INDEX_ACTIVITY);
    mInjector = new Injector(systemContext);
    mContext = systemContext;
    ...
    mProcessList = mInjector.getProcessList(this);               // 2425：进程管理
    mProcessList.init(this, activeUids, mPlatformCompat);
    mOomAdjuster = new OomAdjuster(this, mProcessList, activeUids); // 2430：OOM 调整
    ...
    mFgBroadcastQueue = new BroadcastQueue(...);                 // 2450：前台广播队列
    mBgBroadcastQueue = new BroadcastQueue(...);                 // 2452：后台广播队列
    ...
    mBroadcastQueues[0] = mFgBroadcastQueue;                     // 2458
    ...
    mServices = new ActiveServices(this);                        // 2463：Service 管理
    mCpHelper = new ContentProviderHelper(this, true);           // 2464：Provider 管理
    ...
    mUserController = new UserController(this);                  // 2487：多用户
    ...

    // 行 2499-2502：持有 ATMS 的 LocalService 句柄，这是 AMS 委托 Activity 管理的核心
    mActivityTaskManager = atm;
    mActivityTaskManager.initialize(mIntentFirewall, mPendingIntentController,
            DisplayThread.get().getLooper());
    mAtmInternal = LocalServices.getService(ActivityTaskManagerInternal.class); // 2502
}
```

### 2.4 AMS.start()（发布服务）

```java
// 行 2538-2554
private void start() {
    mBatteryStatsService.publish();                              // 2539
    mAppOpsService.publish();                                    // 2540
    mProcessStats.publish();                                     // 2541
    LocalServices.addService(ActivityManagerInternal.class, mInternal); // 2543：对内发布 LocalService
    LocalManagerRegistry.addManager(ActivityManagerLocal.class,
            (ActivityManagerLocal) mInternal);                   // 2544-2545
    mActivityTaskManager.onActivityManagerInternalAdded();        // 2546：通知 ATMS AMS 已就绪
    mPendingIntentController.onActivityManagerInternalAdded();    // 2547
    mAppProfiler.onActivityManagerInternalAdded();               // 2548
}
```

### 2.5 AMS.setSystemProcess()（注册到 ServiceManager）

```java
// 行 1884-1921（节选）
public void setSystemProcess() {
    try {
        ServiceManager.addService(Context.ACTIVITY_SERVICE, this, /* allowIsolated= */ true,
                DUMP_FLAG_PRIORITY_CRITICAL | DUMP_FLAG_PRIORITY_NORMAL | DUMP_FLAG_PROTO); // 1886：对外注册 "activity"
        ServiceManager.addService(ProcessStats.SERVICE_NAME, mProcessStats);                 // 1888
        ServiceManager.addService("meminfo", new MemBinder(this), ...);                      // 1889
        ServiceManager.addService("gfxinfo", new GraphicsBinder(this));                     // 1891
        ServiceManager.addService("permission", new PermissionController(this));             // 1894
        ServiceManager.addService("processinfo", new ProcessInfoService(this));              // 1895
        ServiceManager.addService("cacheinfo", new CacheBinder(this));                      // 1896
        ...
        // 把 system_server 自身登记为一个 persistent 进程
        ProcessRecord app = mProcessList.newProcessRecordLocked(info, info.processName,
                false, 0, false, 0, null,
                new HostingRecord(HostingRecord.HOSTING_TYPE_SYSTEM)); // 1907
        app.setPersistent(true);                                  // 1914
        app.setPid(MY_PID);                                       // 1915
        app.mState.setMaxAdj(ProcessList.SYSTEM_ADJ);             // 1916
        app.makeActive(mSystemThread.getApplicationThread(), mProcessStats); // 1917
        addPidLocked(app);                                        // 1919
        updateLruProcessLocked(app, false, null);                 // 1920
        updateOomAdjLocked(OomAdjuster.OOM_ADJ_REASON_NONE);      // 1921
    } catch (PackageManager.NameNotFoundException e) { ... }
}
```

### 2.6 AMS.systemReady()（各子系统就绪 + 启动 Home）

```java
// 行 8218-8326（节选）
public void systemReady(final Runnable goingCallback, @NonNull TimingsTraceAndSlog t) {
    ...
    synchronized(this) {
        if (mSystemReady) { ... return; }
        mLocalDeviceIdleController = LocalServices.getService(DeviceIdleInternal.class);
        mActivityTaskManager.onSystemReady();                    // 8244：通知 ATMS
        mUserController.onSystemReady();                          // 8246：多用户就绪
        mAppOpsService.systemReady();                             // 8247
        mProcessList.onSystemReady();                             // 8248
        mAppRestrictionController.onSystemReady();                // 8249
        mSystemReady = true;                                     // 8250
    }
    ...
    // 清理升级残留进程后标记进程可启动
    mProcessesReady = true;                                      // 8289
    ...
    // 启动 Home（Launcher），先于其它第三方应用
    mAtmInternal.startHomeOnAllDisplays(mUserController.getCurrentUserId(), "systemReady"); // 8326
    ...
    if (goingCallback != null) goingCallback.run();               // 8343
}
```

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant SSM as SystemServiceManager
    participant L as AMS.Lifecycle
    participant AMS as ActivityManagerService
    participant ATM as ActivityTaskManagerService
    participant SM as ServiceManager

    SS->>SSM: startBootstrapServices 行1092
    SSM->>ATM: startService ATMS.Lifecycle 行1162
    SSM->>L: startService AMS.Lifecycle 传入 atm 行1164
    L->>AMS: new ActivityManagerService ctx sAtm 行2117
    L->>AMS: onStart 调 start 行2127 至 2128
    AMS->>SM: publish BatteryStats AppOps ProcessStats 行2539
    AMS->>SSM: LocalServices.addService ActivityManagerInternal 行2543
    AMS->>ATM: onActivityManagerInternalAdded 行2546
    SS->>AMS: setSystemProcess 行1327
    AMS->>SM: addService activity this 行1886
    AMS->>AMS: 登记 system 进程 ProcessRecord 行1907 至 1921
    Note over SS: 继续启动其它依赖 AMS 的服务 如 WMS 与 PMS
    SS->>AMS: systemReady goingCallback 行2883
    AMS->>ATM: onSystemReady 行8244
    AMS->>AMS: mSystemReady 与 mProcessesReady 置位 行8250 与 行8289
    AMS->>ATM: startHomeOnAllDisplays 行8326
```

### 3.2 启动阶段（Boot Phase）推进

AMS 不只在启动时被调用一次，它还通过 `Lifecycle.onBootPhase`（行 2132）参与 `SystemServiceManager` 的分阶段推进。

```mermaid
stateDiagram-v2
    [*] --> 构造: Lifecycle 构造 行2117
    构造 --> onStart: start 发布 Binder 与 LocalService 行2538
    onStart --> P500: PHASE_SYSTEM_SERVICES_READY 值500
    P500 --> P550: PHASE_ACTIVITY_MANAGER_READY 值550
    P550 --> P600: PHASE_THIRD_PARTY_APPS_CAN_START 值600
    P600 --> P1000: PHASE_BOOT_COMPLETED 值1000
    P1000 --> [*]

    note right of P500
        行2135 BatteryStats systemServicesReady
        行2136 ActiveServices systemServicesReady
    end note
    note right of P550
        行2138 startBroadcastObservers
    end note
    note right of P600
        行2140 PackageWatchdog onPackagesReady
        第三方应用此后才允许启动
    end note
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. AMS 是怎么被启动的？说一下从开机到 AMS 可用的完整链路。

**常考厂商**：华为 / 小米 / 字节跳动 / OPPO
**考点**：能否说清 SystemServer 的分阶段引导，而不是只背「SystemServer 启动 AMS」。

**答案**：

1. Zygote fork 出 `system_server` 进程，执行 `SystemServer.main()`（`SystemServer.java` 行 664）→ `run()`（行 777）。
2. `run()` 内先做基础准备：`Looper.prepareMainLooper()`（行 881）、`createSystemContext()`（行 903）、`new SystemServiceManager(mSystemContext)`（行 913）。
3. 然后分三阶段启动服务：`startBootstrapServices(t)`（行 972）、`startCoreServices(t)`（行 975）、`startOtherServices(t)`（行 978），最后 `Looper.loop()`（行 1004）进入消息循环。
4. **AMS 属于第一阶段**（`startBootstrapServices`，行 1092），因为后面几乎所有服务都依赖它。
5. 具体启动：行 1162-1163 先起 ATMS，行 1164-1165 `ActivityManagerService.Lifecycle.startService(mSystemServiceManager, atm)` 起 AMS。
6. `Lifecycle` 构造（行 2115-2118）里 `new ActivityManagerService(context, sAtm)`，构造方法（行 2399-2528）装配全部子系统；`onStart()`（行 2127-2128）调 `start()`（行 2538）发布服务。
7. 之后 `setSystemProcess()`（行 1327 调用，实现在行 1884）注册到 ServiceManager，`systemReady()`（行 2883 调用，实现在行 8218）宣告就绪并启动 Launcher。

**加分项 / 面试官追问**：
- 追问「为什么分三阶段？」→ 依赖顺序。bootstrap 是「其它服务的前提」（AMS/PMS/PowerManager），core 是「基础能力」，other 是「大量业务服务」。分阶段可以让 `SystemServiceManager` 用 boot phase 机制在中间插入同步点。
- 追问「AMS 挂了会怎样？」→ `system_server` 崩溃，Zygote 会检测到并触发整个 framework 重启（俗称「软重启」），表现为手机回到开机动画但不重启内核。

### Q2. 为什么 ATMS 必须先于 AMS 启动？

**常考厂商**：字节跳动 / 小米 / 华为
**考点**：本版本 AMS/ATMS 拆分架构的理解，是区分「读过新源码」和「只看过老博客」的分水岭。

**答案**：

1. 顺序在 `SystemServer.startBootstrapServices` 里写死：行 1162-1163 起 ATMS 并拿到 `atm` 实例，行 1164-1165 把 `atm` 作为参数传给 AMS 的启动入口。
2. 原因是 **AMS 构造时就要用 ATMS**：行 2502 `mAtmInternal = LocalServices.getService(ActivityTaskManagerInternal.class)`。这个 LocalService 是 ATMS 启动时注册的，ATMS 没起来就拿到 null。
3. 传递方式有个细节：`Lifecycle` 用了一个 **static 字段 `sAtm`**（行 2113）中转。`startService`（行 2120-2124）先 `sAtm = atm`（行 2122），再让 `SystemServiceManager` 反射构造 `Lifecycle`，构造函数（行 2117）从 `sAtm` 取值。
4. 为什么要这么绕：`SystemServiceManager.startService` 通过反射调用 `SystemService(Context)` 单参构造，没法传额外参数，所以只能用静态变量中转。这是一处务实但不优雅的工程妥协。
5. 深层原因：本版本 Activity 栈管理已从 `am` 包迁到 `com.android.server.wm`，`am/` 目录下**已不存在** `ActivityRecord`/`ActivityStack`/`TaskRecord`。AMS 只保留进程、Service、广播、Provider 管理，Activity 相关全部委托 ATMS。

**加分项 / 面试官追问**：
- 追问「那 AMS.startActivity 干什么了？」→ 行 3183 的 `startActivity` 只是个 Binder 入口，内部直接转 `mAtmInternal`，属于历史 API 的兼容层。
- 追问「为什么要拆？」→ AMS 曾是上万行的巨型类，Activity 栈与窗口管理和 WMS 高度耦合却和进程管理关系不大。拆到 wm 包后可以和 WMS 共用 `mWindowManagerGlobalLock`（SystemServer 行 1168 `atm.getGlobalLock()`），减少两把锁之间的跨锁调用与死锁风险。

### Q3. `Lifecycle` 这个内部类有什么用？为什么不直接 `new AMS()`？

**常考厂商**：小米 / OPPO / vivo
**考点**：SystemService 框架的理解。

**答案**：

1. `Lifecycle extends SystemService`（行 2111），是 AMS 接入 `SystemServiceManager` 统一生命周期管理的适配器。
2. 直接 `new` 拿不到三样东西：
   - **统一的 onStart 时机**：行 2127-2129 `onStart()` 里调 `mService.start()`。
   - **boot phase 回调**：行 2132-2142 `onBootPhase(int phase)`，让 AMS 能在系统启动的不同阶段做不同的事。
   - **用户事件回调**：行 2144-2147 `onUserStopped`，用户停止时清理 BatteryStats。
3. `mBootPhase` 字段（行 2133 赋值）被 AMS 内部用来判断「现在能不能做某件事」，例如第三方应用是否允许启动。
4. `getService()`（行 2149-2151）把真正的 AMS 实例暴露给 SystemServer，后者拿去调 `setSystemProcess`、`systemReady` 等。

**加分项 / 面试官追问**：
- 追问「boot phase 有哪些？」→ 定义在 `SystemService.java`：`PHASE_WAIT_FOR_DEFAULT_DISPLAY=100`（行 77）、`PHASE_WAIT_FOR_SENSOR_SERVICE=200`（行 85）、`PHASE_LOCK_SETTINGS_READY=480`（行 90）、`PHASE_SYSTEM_SERVICES_READY=500`（行 96）、`PHASE_DEVICE_SPECIFIC_SERVICES_READY=520`（行 101）、`PHASE_ACTIVITY_MANAGER_READY=550`（行 106）、`PHASE_THIRD_PARTY_APPS_CAN_START=600`（行 112）、`PHASE_BOOT_COMPLETED=1000`（行 121）。数值递增，方便插入新阶段。

### Q4. AMS 在各个 boot phase 分别做了什么？

**常考厂商**：华为 / 小米 / 车厂
**考点**：细节掌握度，能答出来说明真读过代码。

**答案**：

`Lifecycle.onBootPhase`（行 2132-2142）只关心三个阶段：

1. `PHASE_SYSTEM_SERVICES_READY`（值 500）：
   - 行 2135 `mBatteryStatsService.systemServicesReady()`
   - 行 2136 `mServices.systemServicesReady()`（ActiveServices，即 Service 子系统就绪）
2. `PHASE_ACTIVITY_MANAGER_READY`（值 550）：
   - 行 2138 `startBroadcastObservers()` —— 广播观察者此时才启动
3. `PHASE_THIRD_PARTY_APPS_CAN_START`（值 600）：
   - 行 2140 `mPackageWatchdog.onPackagesReady()` —— 包看门狗就绪，此后第三方应用才允许启动

另外每次回调都会先 `mService.mBootPhase = phase`（行 2133），把当前阶段记录到 AMS 字段供内部判断。

**加分项 / 面试官追问**：
- 追问「为什么广播观察者要等到 550？」→ 550 表示 AMS 自身已完全就绪。太早启动观察者，广播子系统的依赖（如 AppOps、PMS）可能还没准备好。

### Q5. `start()` 和 `setSystemProcess()` 分别干什么？为什么要分开？

**常考厂商**：字节跳动 / 华为 / 小米
**考点**：Binder 服务发布与 LocalService 两条通道的区别。

**答案**：

1. **`start()`（行 2538）** 由 `onStart()` 触发，做的是「让别人能找到我」：
   - 行 2539 附近发布 `BatteryStats`、`AppOps`、`ProcessStats` 等子服务到 ServiceManager
   - 行 2543 `LocalServices.addService(ActivityManagerInternal.class, mInternal)`
   - 行 2546 `mActivityTaskManager.onActivityManagerInternalAdded()` 通知 ATMS「AMS 的内部接口可用了」
2. **`setSystemProcess()`（行 1884，SystemServer 在行 1327 调用）** 做的是「登记我自己」：
   - 行 1886 `ServiceManager.addService("activity", this, ...)` —— AMS 本体作为 `Context.ACTIVITY_SERVICE` 的 Binder 服务端上线
   - 行 1907-1921 为 `system_server` 进程自身创建 `ProcessRecord`，标记为 persistent、`SYSTEM_ADJ`
3. **为什么分开**：`start()` 在 AMS 构造完立刻执行；`setSystemProcess()` 需要 PMS 已就绪（要查询 `android` 这个包的 `ApplicationInfo`），所以要等 SystemServer 把 PMS 起来之后再调。
4. **两条通道的意义**：
   - Binder 通道（`ServiceManager`）给**跨进程**的 App 用，App 侧 `ActivityManager.getService()` 拿代理。
   - LocalService 通道（`LocalServices`）给**同进程**的其它系统服务用，直接方法调用，避免同进程内走 Binder 的序列化开销。

**加分项 / 面试官追问**：
- 追问「为什么 system_server 自己也要有 ProcessRecord？」→ 因为 AMS 的进程管理、OOM 调整、组件调度全部以 `ProcessRecord` 为单位。system 进程里也跑组件（如系统 Provider），不登记的话这些逻辑会空指针。它被标为 persistent + `SYSTEM_ADJ`，保证永远不被 LMK 杀。

### Q6. `systemReady()` 做了什么？为什么 Launcher 在这里才启动？

**常考厂商**：小米 / OPPO / 华为 / 车厂
**考点**：开机流程的收尾环节，也是「开机慢」优化的切入点。

**答案**：

1. `systemReady()`（行 8218，SystemServer 在行 2883 调用）分三段：
   - **通知各子系统就绪**（行 8244-8250）：`mActivityTaskManager.onSystemReady()`（8244）、`mUserController.onSystemReady()`（8246）、`mAppOpsService.systemReady()`（8247）、`mProcessList.onSystemReady()`（8248）、`mAppRestrictionController.onSystemReady()`（8249），最后 `mSystemReady = true`（8250）。
   - **清理升级残留进程**，然后 `mProcessesReady = true`（行 8289）—— 此后才允许启动应用进程。
   - **启动 Home**：行 8326 `mAtmInternal.startHomeOnAllDisplays(mUserController.getCurrentUserId(), "systemReady")`，最后 `goingCallback.run()`（行 8343）。
2. **为什么 Launcher 在这里**：Launcher 是第一个第三方（或系统预置）应用进程。启动它需要 AMS 能创建进程、能调度 Activity、能查询包信息 —— 这些前提直到 `systemReady` 才全部满足。
3. 顺序上 `mProcessesReady = true`（8289）必须早于 `startHomeOnAllDisplays`（8326），否则进程创建会被拒绝。

**加分项 / 面试官追问**：
- 追问「开机慢怎么优化？」→ 用 `TimingsTraceAndSlog`（`systemReady` 的第二个参数）打点，`adb logcat | grep SystemServerTiming` 可以看到每个阶段耗时；重点看 `startOtherServices` 里各服务的启动耗时，以及 `systemReady` 到 Launcher 首帧的间隔。
- 追问「`mSystemReady` 和 `mProcessesReady` 有什么区别？」→ 前者表示 AMS 及其子系统就绪（8250），后者表示可以创建应用进程（8289）。中间隔着升级残留进程的清理，所以是两个标志位而不是一个。

### Q7. AMS 是怎么对外提供服务的？App 调 `startActivity` 是怎么到 AMS 的？

**常考厂商**：所有厂商（基础必问）
**考点**：Binder 服务的注册与获取。

**答案**：

1. AMS `extends IActivityManager.Stub`（行 473），本身就是一个 Binder 服务端实现。
2. 注册：`setSystemProcess()` 行 1886 `ServiceManager.addService("activity", this, ...)`，名字是字符串 `"activity"`。
3. App 侧获取：`ActivityManager.getService()` 内部通过 `ServiceManager.getService("activity")` 拿到 `IBinder`，再 `IActivityManager.Stub.asInterface()` 转成代理。本版本用了 `Singleton` 缓存，只查一次。
4. 调用链：`Activity.startActivity` → `Instrumentation.execStartActivity` → `ActivityTaskManager.getService().startActivity(...)`（本版本 Activity 相关走 ATMS 的 `IActivityTaskManager`）→ Binder 跨进程 → system_server 侧 ATMS 处理。
5. AMS 自己的 `startActivity`（行 3183）保留为兼容入口，内部转 `mAtmInternal`。

**加分项 / 面试官追问**：
- 追问「ServiceManager 自己怎么找到？」→ ServiceManager 的 Binder handle 固定为 0，是 Binder 驱动约定的特殊值，不需要查询。这属于 Native Binder 机制，见边界说明。

### Q8. AMS 构造函数里做了什么？为什么要开两个线程？

**常考厂商**：字节跳动 / 华为 / 小米
**考点**：AMS 的线程模型，很多人只知道有 handler 不知道有几条线程。

**答案**：

1. 构造方法（行 2399-2528）本质是一张**子系统装配清单**：`ProcessList`（2425）、`OomAdjuster`（2430）、`BroadcastQueue` ×4（2450-2461）、`ActiveServices`（2463）、`ContentProviderHelper`（2464）、`AppErrors`（2466）、`BatteryStatsService`（2472）、`ProcessStatsService`（2481）、`AppOpsService`（2483）、`UserController`（2487）、`AppRestrictionController`（2492）等。
2. **两条专用线程**：
   - `mHandlerThread` / MainHandler（行 2410-2413）：AMS 的主工作线程，处理绝大多数异步消息。注意它**不是** system_server 的主线程。
   - `procStart` 专用线程（行 2416-2419）：专门处理进程启动。因为 fork 进程涉及与 Zygote 的 socket 通信，可能阻塞，单独一条线程避免拖慢 MainHandler。
3. 锁：行 2400 使用 `LockGuard.INDEX_ACTIVITY` 注册 AMS 的锁，便于死锁检测。
4. 末尾行 2507 `Watchdog.getInstance().addMonitor(this)` 把 AMS 注册为看门狗监控对象。

**加分项 / 面试官追问**：
- 追问「为什么进程启动要单独线程？」→ Zygote fork 走的是 socket 请求-应答，对端处理慢或卡住时会阻塞调用线程。如果占用 MainHandler，会导致所有 AMS 异步任务停摆。拆出去后最坏情况只影响进程启动。
- 追问「Watchdog 监控 AMS 什么？」→ `addMonitor(this)` 意味着 AMS 实现了 `Watchdog.Monitor` 接口，Watchdog 会定期调用它的 `monitor()` 方法尝试获取 AMS 的锁。拿不到锁说明 AMS 死锁，Watchdog 会重启 system_server。

### Q9. `mAtmInternal`、`ActivityManagerInternal` 这类 `*Internal` 接口是什么设计？

**常考厂商**：华为 / 字节跳动 / 小米
**考点**：framework 内部通信机制，考察架构视野。

**答案**：

1. `*Internal` 是**同进程内的服务接口**，通过 `LocalServices` 注册和获取，不走 Binder。
2. 注册：`start()` 行 2543 `LocalServices.addService(ActivityManagerInternal.class, mInternal)`。
3. 获取：AMS 构造行 2502 `mAtmInternal = LocalServices.getService(ActivityTaskManagerInternal.class)`。
4. **为什么需要它**：system_server 里有几十个服务，彼此调用极其频繁。如果都走 Binder，即使是同进程也要经历 Parcel 序列化、驱动往返，开销巨大且没有意义。`LocalServices` 本质是一个 `ArrayMap<Class, Object>`，取出来直接方法调用。
5. **和 Binder 接口的分工**：`IActivityManager`（Binder）是给 App 的公开契约，方法要做完整权限校验；`ActivityManagerInternal` 是给系统服务的内部契约，可以暴露更多能力、跳过部分校验。
6. 顺序依赖：`LocalServices.getService` 拿不到就是 null，所以注册顺序即启动顺序 —— 这也是 ATMS 必须先于 AMS 启动的根本约束。

**加分项 / 面试官追问**：
- 追问「`onActivityManagerInternalAdded()`（行 2546）为什么需要？」→ ATMS 启动时 AMS 还没注册 `ActivityManagerInternal`，所以 ATMS 拿不到。AMS 在 `start()` 里注册完之后主动回调通知 ATMS，让它此时再去取。这是解决双向依赖的典型手法。

### Q10. system_server 和 Zygote 是什么关系？AMS 启动时会 fork 应用进程吗？

**常考厂商**：所有厂商（基础必问）
**考点**：进程模型，也是很多人容易把 AMS 启动和应用进程启动混为一谈的地方。

**答案**：

1. `system_server` 是 Zygote fork 出的**第一个**子进程，之后所有应用进程也都由 Zygote fork。
2. **AMS 的启动流程本身不 fork 任何应用进程**。本文分析的整条链路（构造 → start → setSystemProcess → systemReady）全部在 system_server 进程内完成。
3. `setSystemProcess()` 行 1907-1921 里创建的 `ProcessRecord` 是给 **system_server 自己**的，不是新进程。它被标为 persistent、`SYSTEM_ADJ`。
4. 第一次真正 fork 应用进程发生在 `systemReady` 末尾 —— 行 8326 `startHomeOnAllDisplays` 触发 Launcher 启动，ATMS 发现目标进程不存在，回头请求 AMS 创建，由 `ProcessList` 经 `android.os.Process.ZYGOTE_PROCESS`（AMS import static 行 83）与 Zygote 通信 fork。
5. 所以时间线是：Zygote → system_server → AMS 就绪 → Launcher 进程（第一个应用进程）。

**加分项 / 面试官追问**：
- 追问「为什么用 fork 而不是新建进程？」→ Zygote 预加载了 framework 类和资源，fork 出来的子进程通过写时复制（COW）共享这些内存，既省内存又省启动时间。详见「进程管理」篇。
- 追问「system_server 挂了和应用挂了有什么区别？」→ 应用挂了只影响自己；system_server 挂了整个 framework 重启，所有应用进程被杀。这也是 Watchdog 存在的意义。

---

## 5. 新手阅读指引

AMS 启动流程的坑在于：**它横跨两个文件、四个时间点，且中间穿插了大量与启动无关的代码**。硬着头皮从头读 `ActivityManagerService.java`（近万行）必然放弃。按下面三个阶段走。

### 阶段一：先看骨架，别看细节（30 分钟）

#### 第 1 步：SystemServer 的三段式

- **读什么**：`源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 777-1005（`run()` 方法），**只看方法调用，跳过所有 if/try**
- **为什么读**：先建立「AMS 只是 SystemServer 启动的众多服务之一」这个坐标系。很多人一上来就扎进 AMS，结果不知道它在整个开机流程的什么位置。
- **答案要点**（带着结论去对照）：
  1. `Looper.prepareMainLooper()`（行 881）→ `createSystemContext()`（行 903）→ `new SystemServiceManager(...)`（行 913）是准备工作。
  2. 三段式：`startBootstrapServices(t)`（行 972）→ `startCoreServices(t)`（行 975）→ `startOtherServices(t)`（行 978）。
  3. 最后 `Looper.loop()`（行 1004），system_server 主线程进入消息循环，永不返回。
  4. AMS 在**第一段** `startBootstrapServices`（行 1092）里启动，因为它是其它服务的前提。
- **自测问题**：WMS 在哪一段启动？（答：`startOtherServices`，行 1651 附近有 `mActivityManagerService.setWindowManager(wm)`，说明 WMS 起来后要回头告诉 AMS）

#### 第 2 步：ATMS 先、AMS 后

- **读什么**：`SystemServer.java` 行 1159-1170（就这十几行）
- **为什么读**：这是本版本架构最关键的十几行，理解它就理解了「为什么网上老文章讲的 AMS 里找不到 ActivityStack」。
- **答案要点**：
  1. 行 1162-1163 先起 ATMS，拿到 `atm` 实例。
  2. 行 1164-1165 起 AMS，把 `atm` 传进去。
  3. 行 1166-1167 给 AMS 塞 `SystemServiceManager` 和 `Installer`。
  4. 行 1168 `mWindowManagerGlobalLock = atm.getGlobalLock()` —— ATMS 和 WMS 共用一把全局锁。
- **自测问题**：如果把 1162 和 1164 两行调换会怎样？（答：AMS 构造时行 2502 `LocalServices.getService(ActivityTaskManagerInternal.class)` 拿到 null，后续所有 Activity 相关调用直接 NPE）

### 阶段二：跟着四个时间点走一遍（1-2 小时）

AMS 的启动不是一个函数，是**四个被 SystemServer 在不同时刻调用的入口**。按顺序读，每个只读核心几十行。

#### 第 3 步：时间点一 —— 构造

- **读什么**：`ActivityManagerService.java` 行 2111-2151（Lifecycle 全类）+ 行 2399-2528（构造方法）
- **为什么读**：Lifecycle 解释「怎么被创建」，构造方法解释「AMS 由哪些零件组成」。构造方法这 130 行是全篇性价比最高的部分 —— 它等于一份 AMS 的功能目录。
- **答案要点**：
  1. `Lifecycle extends SystemService`（行 2111），用 static `sAtm`（行 2113）中转 ATMS 实例，因为 `SystemServiceManager` 只能反射调用单参构造。
  2. `onStart()`（行 2127）→ `mService.start()`；`onBootPhase()`（行 2132）处理三个阶段。
  3. 构造方法把每个职责 new 成一个独立对象：ProcessList（2425）、OomAdjuster（2430）、BroadcastQueue×4（2450-2461）、ActiveServices（2463）、ContentProviderHelper（2464）、AppErrors（2466）、UserController（2487）……**AMS 本体是协调者，不是干活的人**。
  4. 两条专用线程：MainHandler（2410-2413）、procStart（2416-2419）。
  5. 行 2502 拿 `mAtmInternal`，行 2507 注册 Watchdog。
- **自测问题**：AMS 构造方法里有没有启动任何线程去做业务？（答：没有，只创建线程和对象，不触发任何业务逻辑。真正干活要等 `start()` 和 `systemReady()`）

#### 第 4 步：时间点二 —— start()

- **读什么**：`ActivityManagerService.java` 行 2538-2550
- **为什么读**：这是「AMS 对外可见」的时刻，理解 Binder 和 LocalService 两条通道。
- **答案要点**：
  1. 行 2539 附近发布 BatteryStats / AppOps / ProcessStats 到 ServiceManager。
  2. 行 2543 `LocalServices.addService(ActivityManagerInternal.class, mInternal)` —— 同进程通道。
  3. 行 2546 回调 `mActivityTaskManager.onActivityManagerInternalAdded()`，解决 AMS 与 ATMS 的双向依赖。
  4. **注意 AMS 本体此时还没注册到 ServiceManager**，那是下一步 `setSystemProcess` 的事。
- **自测问题**：为什么 AMS 本体不在 `start()` 里注册？（答：注册需要 PMS 查询 `android` 包的 ApplicationInfo，此时 PMS 还没起来）

#### 第 5 步：时间点三 —— setSystemProcess()

- **读什么**：`ActivityManagerService.java` 行 1884-1930（SystemServer 侧调用点在行 1327）
- **为什么读**：理解「system_server 进程自己也是一个被 AMS 管理的进程」。
- **答案要点**：
  1. 行 1886 `ServiceManager.addService("activity", this, ...)` —— AMS 正式上线，App 从此能拿到它。
  2. 行 1907-1921 给 system_server 自己创建 `ProcessRecord`，标记 persistent、`SYSTEM_ADJ`。
  3. 为什么需要：AMS 的进程管理、OOM 调整、组件调度都以 ProcessRecord 为单位，system 进程里也跑组件，不登记会出问题。
- **自测问题**：`"activity"` 这个字符串在哪还会用到？（答：App 侧 `ServiceManager.getService("activity")`，以及 `adb shell dumpsys activity` 的服务名）

#### 第 6 步：时间点四 —— systemReady()

- **读什么**：`ActivityManagerService.java` 行 8218-8350（跳着看，重点 8244-8250、8289、8326、8343）
- **为什么读**：这是开机流程的收尾，也是「开机耗时优化」的主战场。
- **答案要点**：
  1. 行 8244-8250：逐个通知子系统就绪，最后 `mSystemReady = true`。
  2. 行 8289：`mProcessesReady = true`，此后才允许创建应用进程。
  3. 行 8326：`startHomeOnAllDisplays` 启动 Launcher —— **第一个应用进程由此诞生**。
  4. 行 8343：`goingCallback.run()` 回调 SystemServer 继续后续流程。
  5. 顺序不可颠倒：8289 必须早于 8326。
- **自测问题**：`mSystemReady` 和 `mProcessesReady` 为什么是两个标志？（答：中间隔着升级残留进程的清理，AMS 就绪 ≠ 可以创建进程）

### 阶段三：动手验证（30 分钟）

```bash
# 1. 看 system_server 的启动耗时打点（TimingsTraceAndSlog 的输出）
adb logcat -d | grep -i "SystemServerTiming"

# 2. 看 AMS 是否已注册为 Binder 服务
adb shell service list | grep -w activity

# 3. dump AMS 全量状态（很长，建议重定向到文件）
adb shell dumpsys activity > ams.txt

# 4. 只看 AMS 管理的进程列表，找 system 进程的 ProcessRecord
adb shell dumpsys activity processes | grep -i "system"

# 5. 抓一次开机日志，观察四个时间点
adb reboot
adb wait-for-device
adb logcat -d | grep -E "ActivityManager|SystemServer" | head -60
# 重点找："Boot completed"、"System now ready"、"Start proc" 这几类日志
```

**观察重点**：`dumpsys activity processes` 输出里 system 进程那条记录，能直接看到 `setSystemProcess` 行 1907-1921 创建的那个 `ProcessRecord` 的实际内容（adj 值、persistent 标志），是把源码和运行时对上号最快的方式。

---

## 6. 边界说明

- **进程孵化（Zygote）**：本启动流程**并不 fork 任何应用进程**。`system` 进程是 `system_server` 本身（在 `setSystemProcess` 中登记为 `SYSTEM_ADJ` 的 persistent 进程）。真正 fork 应用进程发生在后续 `startActivity` / `attachApplication` 时，由 `ProcessList` 经 `android.os.Process.ZYGOTE_PROCESS` 与 Zygote 通信完成（属「进程管理」功能，此处不展开 Native 实现）。
- **Binder 驱动**：`ServiceManager.addService("activity", this)` 依赖 Binder 机制，AMS 由此成为 `Context.ACTIVITY_SERVICE` 对应的 Binder 服务端；App 通过 `ServiceManager.getService("activity")` 拿到 `IActivityManager` 代理。Binder 驱动内部的 handle/reference 映射属 Native 层，本分析不猜测其内部。
- **ATMS/WMS 协作**：AMS 与 ATMS 在同一进程（`system_server`），通过 `LocalServices`（直接方法调用）通信；ATMS 再跨进程（Binder）与 `WindowManagerService` 协作。AMS 本身不直接与 WMS 建立 Binder 通道，而是经 ATMS 中转。
- **Watchdog**：构造末尾 `Watchdog.getInstance().addMonitor(this)`（行 2507）把 AMS 注册为看门狗监控对象，属于系统健壮性边界，不影响主启动链路。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    AMS["AMS 启动流程 本模块"]
    SS["SystemServer 引导器"]
    ATMS["ActivityTaskManagerService"]
    PKMS["PackageManagerService"]
    ZY["Zygote 与 ZygoteInit"]
    WD["Watchdog 看门狗"]
    BA["Native init 与 bootanim"]

    SS -->|按阶段构造并回调 Lifecycle| AMS
    SS -->|先启动 ATMS 再把实例作为构造参数传入| ATMS
    ATMS -->|注册 ActivityTaskManagerInternal 供 AMS 委托 Activity 管理| AMS
    AMS -->|查询 android 包信息与组件权限| PKMS
    AMS -->|经 ProcessList 请求 fork 应用进程| ZY
    AMS -->|构造末尾注册 Monitor 与主线程 Handler| WD
    AMS -->|启动 Home 首帧绘制后触发关闭开机动画| BA
    ZY -->|fork 出 system_server 进程后执行 SystemServer main| SS
```

> 图外说明：Zygote 与 AMS 是双向关系——先由 Zygote fork 出 `system_server`（AMS 所在进程），后期 AMS 又反过来请求 Zygote fork 应用进程。关闭开机动画在本基线并非由 AMS 直接完成，而是应用窗口首帧绘制后在 `wm` 包内触发，AMS 只负责把 Home 启动起来（见 7.3 第 6 段）。

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件(相对 AOSP 根) | 处理的主要业务 |
|---|---|---|---|
| SystemServer | 在 `startBootstrapServices` 分阶段构造 AMS、调用 `setSystemProcess`/`systemReady`，并推进 boot phase | `frameworks/base/services/java/com/android/server/SystemServer.java` | 系统服务引导编排、启动顺序与阶段同步点 |
| ActivityTaskManagerService (ATMS) | 启动顺序先于 AMS，AMS 构造时取其 `ActivityTaskManagerInternal`，`start()`/`systemReady()` 回调它 | `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java` | Activity/Task 栈管理、Home 启动、与 WMS 共享全局锁 |
| PackageManagerService (PKMS) | `setSystemProcess` 查询 `android` 包 `ApplicationInfo`；运行期经 `PackageManagerInternal` 查组件/权限 | `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java` | 包/组件/权限解析、`ApplicationInfo` 供给 |
| Zygote / ZygoteInit | 先 fork 出 `system_server`；后期 AMS 经 `ProcessList` 走 `Process.start` 请求 fork 应用进程 | `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java`、`frameworks/base/services/core/java/com/android/server/am/ProcessList.java` | 进程孵化、COW 预加载共享、system_server 与应用进程创建 |
| Watchdog | SystemServer 早期 `start()`、AMS 就绪后 `init()`；AMS 构造末尾 `addMonitor`/`addThread` 注册自身 | `frameworks/base/services/core/java/com/android/server/Watchdog.java` | 死锁监控、超时后杀 `system_server` 触发软重启 |
| Native init / bootanim | AMS `systemReady` 启动 Home，窗口首帧后由 `wm` 包设置 `service.bootanim.exit` 并通知 SurfaceFlinger | `frameworks/base/services/core/java/com/android/server/wm/ActivityRecord.java`、`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 开机动画退出、屏幕点亮、`BOOT_COMPLETED` 收尾 |

### 7.3 逐模块业务说明

**1. SystemServer —— 谁在编排 AMS 的启动。**
本模块所有「时间点」都由 SystemServer 主动调用，AMS 自身不决定何时被拉起。SystemServer 在 `startBootstrapServices` 内先起 Watchdog（`frameworks/base/services/java/com/android/server/SystemServer.java` 行 1097 至 1100），再起 ATMS 与 AMS（行 1162 至 1165），随后 `setSystemProcess`（行 1327）、`watchdog.init`（行 1336），最后在 `startOtherServices` 阶段调 `systemReady`（行 2883）。**业务边界**：启动顺序、阶段同步点、各服务依赖关系归 SystemServer 编排；AMS 只在被调用时把自己的子系统装配好并宣告就绪。boot phase 的推进也由 SystemServer 通过 `SystemServiceManager.startBootPhase` 驱动，AMS 只是被动接收 `onBootPhase` 回调。

**2. ActivityTaskManagerService (ATMS) —— Activity 管理的真正归属。**
本模块把「Activity/Task 栈管理」整体交给 ATMS。AMS 构造时通过 `LocalServices.getService(ActivityTaskManagerInternal.class)` 拿到句柄（第 6 章已述），而该句柄由 ATMS 在自己的 `start()` 里注册（`frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java` 行 1151 `LocalServices.addService(ActivityTaskManagerInternal.class, mInternal)`，`Lifecycle.onStart` 在行 1163 至 1166）。AMS 在 `start()` 里回调 `onActivityManagerInternalAdded()`（同文件 行 986）解决双向依赖，在 `systemReady()` 里回调 `onSystemReady()`（同文件 行 842），并最终经 `mAtmInternal.startHomeOnAllDisplays`（`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 8327；ATMS 侧实现在 `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java` 行 5938）启动 Home。**业务边界**：进程、Service、广播、Provider 归 AMS；Activity/Task/窗口协作归 ATMS。两者同进程，用直接方法调用而非 Binder。

**3. PackageManagerService (PKMS) —— 组件与权限的数据源。**
本模块不解析包，只消费包信息。`setSystemProcess` 里 `mContext.getPackageManager().getApplicationInfo("android", ...)`（`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 1903 至 1904）取到 system 进程要登记的 `ApplicationInfo`，这一步要求 PKMS 已就绪——所以 SystemServer 把 `PackageManagerService.main`（`frameworks/base/services/java/com/android/server/SystemServer.java` 行 1273）放在 `setSystemProcess`（同文件 行 1327）之前。运行期 AMS 通过 `getPackageManagerInternal()`（`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 6545，内部走 `LocalServices.getService(PackageManagerInternal.class)`，字段声明在行 1563）查询组件与权限。**业务边界**：包扫描、四大组件解析、权限授予归 PKMS；AMS 只按需查询并据此做进程/组件决策。

**4. Zygote / ZygoteInit —— 进程孵化的执行方。**
Zygote 与本模块是双向关系。启动前：Zygote 经 `ZygoteInit.forkSystemServer`（`frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` 行 727，实际 fork 在行 814 `Zygote.forkSystemServer`）fork 出 `system_server`，再由 `handleSystemServerProcess`（同文件 行 549）进入 `SystemServer.main`；`ZygoteInit.main`（同文件 行 883）里 `preload`（行 954）预加载 framework 类与资源，调用 `forkSystemServer`（行 988）之后 `runSelectLoop`（行 1002）常驻等待后续 fork 请求。启动后：AMS 本身**不 fork 应用进程**，真正 fork 由 `ProcessList.startProcess`（`frameworks/base/services/core/java/com/android/server/am/ProcessList.java` 行 2201）内的 `Process.start(entryPoint, ...)`（同文件 行 2322，`entryPoint` 取 `android.app.ActivityThread`，见行 1895）发起，落到 `Process.ZYGOTE_PROCESS`（AMS import static 行 83）与 Zygote 通信。**业务边界**：进程 fork、COW 内存共享属 Zygote/Native；AMS 只提供进程参数与时机决策。

**5. Watchdog —— 启动链路的健壮性护栏。**
本模块把「死活检测」交给 Watchdog。SystemServer 早期 `Watchdog.getInstance().start()`（`frameworks/base/services/java/com/android/server/SystemServer.java` 行 1098 至 1099；实现见 `frameworks/base/services/core/java/com/android/server/Watchdog.java` 行 415 与行 474）先让看门狗线程跑起来；AMS 就绪后 `watchdog.init(mSystemContext, mActivityManagerService)`（`SystemServer.java` 行 1336，实现见 `Watchdog.java` 行 483）注册重启广播接收器。AMS 构造末尾 `Watchdog.getInstance().addMonitor(this)`（`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 2508，实现见 `Watchdog.java` 行 591）与 `addThread(mHandler)`（AMS 行 2509，实现见 `Watchdog.java` 行 597）把自身锁与主 Handler 纳入监控。默认超时 `DEFAULT_TIMEOUT`（`Watchdog.java` 行 99，非 debug 构建为 60 秒）内拿不到锁即判定卡死，最终 `Process.killProcess(Process.myPid())`（`Watchdog.java` 行 919）杀掉 `system_server` 触发软重启。**业务边界**：卡死判定与杀进程归 Watchdog；AMS 只负责把可被监控的锁与线程注册进去，并保证 `monitor()` 能被正常调用。

**6. Native init / bootanim —— 开机动画退出的收尾。**
本模块的职责止于「把 Home 启动起来」，开机动画的关闭发生在窗口首帧之后、由 `wm` 包触发，而非 AMS 直接完成。本基线里，`ActivityRecord.onWindowsDrawn` 在真实 Home 首帧绘制后执行 `SystemProperties.set("service.bootanim.exit", "1")` 并直接向 `SurfaceFlinger` 发 `BOOT_FINISHED` 事务（`frameworks/base/services/core/java/com/android/server/wm/ActivityRecord.java` 行 6487 至 6488）。另一侧，`WindowManagerService.performEnableScreen`（`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` 行 3795）在点亮屏幕后回调 AMS 的 `bootAnimationComplete()`（`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 5359），后者置位 `mBootAnimationComplete` 并按需调用 `finishBooting()`（同文件 行 5186），内部 `ZYGOTE_PROCESS.bootCompleted()`（行 5200）通知 ART 运行时，并推进 `PHASE_BOOT_COMPLETED`（行 5238）完成收尾。**业务边界**：动画帧、屏幕点亮、SurfaceFlinger 交互属 Native 与 `wm`；AMS 只做「进程与广播层面的启动完成」标记与阶段推进。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

- **「AMS 启动时会拉起应用进程」——错。** 整条链路（构造 → `start` → `setSystemProcess` → `systemReady`）都在 `system_server` 进程内完成。第一个应用进程要到 `systemReady` 末尾启动 Home 时才由 Zygote fork（见 7.3 第 4 段）。
- **「关闭开机动画是 AMS 干的」——不准确。** AMS 只负责启动 Home；本基线的 `service.bootanim.exit` 设置在 `wm` 包的 `ActivityRecord.onWindowsDrawn`（行 6487 至 6488），触发条件是真实 Home 的首帧绘制完成。
- **「AMS 里能找到 ActivityStack」——版本已变。** 本基线 Activity 栈已迁到 `com.android.server.wm`，`am/` 目录下不存在 `ActivityRecord`/`ActivityStack`，按老博客找类必然落空。
- **`mSystemReady` ≠ `mProcessesReady`。** 前者表示 AMS 子系统就绪，后者表示可以创建应用进程，中间隔着升级残留进程的清理，两者顺序不可颠倒。
- **`Watchdog.start()` 与 `Watchdog.init()` 是两件事。** `start()`（`SystemServer.java` 行 1099）在 AMS 之前就调用，让看门狗尽早覆盖早期引导；`init()`（行 1336）必须等 AMS 注册成系统进程后才能调，因为它要 `registerReceiver`。

### 8.2 可用调试命令

```bash
# 观察四个时间点与阶段耗时（TimingsTraceAndSlog 打点）
adb logcat -d | grep -iE "SystemServerTiming|Boot completed|System now ready"

# 确认 AMS 已作为 Binder 服务上线（对应 setSystemProcess 行 1887）
adb shell service list | grep -w activity

# 看 system 进程的 ProcessRecord（对应 setSystemProcess 行 1908 至 1922，应为 persistent 且 SYSTEM_ADJ）
adb shell dumpsys activity processes | grep -iA3 "ProcessRecord.*system"

# 只看 AMS 顶层概览，避免全量 dump 过长
adb shell dumpsys activity activities
adb shell dumpsys activity services

# 手动退出开机动画，用于验证 service.bootanim.exit 这条路径
adb shell setprop service.bootanim.exit 1

# 查看启动完成标志
adb shell getprop sys.boot_completed
adb shell getprop service.bootanim.exit
```

### 8.3 版本差异（本基线现状）

- **Home 启动被 config 门控。** 本基线 `mAtmInternal.startHomeOnAllDisplays`（`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 8327）被 `config_startHomeFirstOnBoot` 判断包裹（行 8323 至 8329），并非无条件调用。第 6 章按主链路简述，实际行为以该配置为准。
- **WMS 的开机动画退出路径被整段注释。** 标准 AOSP 在 `WindowManagerService.performEnableScreen`（`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` 行 3795）里设置 `service.bootanim.exit` 并给 SurfaceFlinger 发 `BOOT_FINISHED`，但本基线该段被注释掉（行 3833 至 3859），改由 `ActivityRecord.onWindowsDrawn`（行 6487 至 6488）承担，且带有 `FallbackHome` 过滤。排查开机动画问题时必须认准这条厂商定制路径，照搬 AOSP 结论会误判。
- **`addMonitor` 的精确行号。** 本基线 `Watchdog.getInstance().addMonitor(this)` 实际在 `ActivityManagerService.java` 行 2508，`addThread(mHandler)` 在行 2509。第 6 章边界说明写的行 2507 为邻近近似值，以此处为准。
- **厂商定制钩子穿插在主流程中。** `setSystemProcess` 内含 MTK 与整机厂扩展：`mAnrManager.AddAnrManagerService()`（行 1900）、`mAmsExt.addDuraSpeedService()`（行 1902）、`CtaManagerFactory ... addAutoBootService`（行 1930）。首次阅读可整体跳过，它们不改变主启动语义，但会让行号与社区 AOSP 文章对不上。

### 8.4 面试陷阱

- **问「AMS 和 ATMS 谁先启动」时会追问「实例怎么传进去」。** 答不出 `Lifecycle` 用 static `sAtm` 中转（因为 `SystemServiceManager` 只能反射调用 `SystemService(Context)` 单参构造）就会露怯。
- **问「Launcher 什么时候起」时会追问「为什么不能更早」。** 关键是创建进程、调度 Activity、查询包信息三项前提要到 `systemReady` 才齐备，且 `mProcessesReady`（行 8289）必须先于启动 Home。
- **问「AMS 挂了会怎样」。** 答 Watchdog 超时后 `Process.killProcess(Process.myPid())`（`Watchdog.java` 行 919）杀掉 `system_server`，Zygote 侧感知后 framework 软重启，表现为回到开机动画但内核不重启。
- **问「`start()` 里为什么不注册 AMS 本体」。** 答注册需要向 PKMS 查询 `android` 包的 `ApplicationInfo`，此时 PKMS 尚未启动，所以推迟到 `setSystemProcess`。
- **问「为什么进程启动要单独一条线程」。** 答 Zygote fork 走 socket 请求应答会阻塞，占用 MainHandler 会让 AMS 全部异步任务停摆。

### 8.5 与其它专题衔接

- 进程 fork 的完整链路、COW 共享与 `attachApplication`：详见 `ams/06_process`（对应 `ProcessList.startProcess` 与 `Process.start` 的展开）。
- Activity 启动完整链路、Home 拉起与 ATMS/WMS 协作：详见 `ams/02_activity_lifecycle`。
- 广播观察者为何等到 `PHASE_ACTIVITY_MANAGER_READY`（值 550）才启动：详见 `ams/04_broadcast`。
- Service 子系统在 `PHASE_SYSTEM_SERVICES_READY`（值 500）的 `systemServicesReady` 回调：详见 `ams/03_service_lifecycle`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Android 开机流程、Zygote 与 SystemServer 的基本概念、SystemService 生命周期模式 | 不看本文能说出「AMS 是 system_server 里的一个系统服务，由 SystemServer 分阶段拉起」 | 答不出先补 1.1 与 2.0.1 阶段一、二 |
| 最近发展区（借力可学会） | 四个时间点（构造 → `start()` → `setSystemProcess()` → `systemReady()`）、ATMS 先行、双通道发布（Binder 与 `LocalServices`）、boot phase 回调、`Lifecycle` 适配器 | 借助 2.1-2.6 的代码锚点与第 3 章时序图，能复述「谁在什么时候调哪一个入口」 | 先看 2.0 的图 → 合上文档口述四个时间点 → 只卡壳处回看对应小节与行号 |
| 超出当前区（暂不要求） | Binder 驱动 handle 映射、Zygote COW 内存共享细节、bootanim 与 SurfaceFlinger 首帧交互 | 知道它们属于 Native/Zygote/`wm` 边界即可，不要求能改 | 读第 6 章边界说明；后续看 `ams/06_process` 与 7.3 第 6 段 |

**先行组织者（读前 30 秒）**：把 AMS 想成一个「总调度室」：它不是推开门就开张，而是先装修（构造时装配子系统）、再装内部对讲机（`LocalServices`）、再把对外的总机号码报给总台（`ServiceManager` 注册 `"activity"`）、最后宣布正式营业并请第一位客人 Launcher 进门（`systemReady` 启动 Home）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `SystemServer.java` 行 1162-1165：ATMS 先起、AMS 再起并把 `atm` 传入。
2. `ActivityManagerService.java` 行 2115-2118 的 `Lifecycle` 构造与行 2127 的 `onStart()`：四个时间点的入口。
3. `ActivityManagerService.java` 行 1886 的 `ServiceManager.addService(Context.ACTIVITY_SERVICE, this, ...)` 与行 8326 的 `startHomeOnAllDisplays`：上线与收尾。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Binder、`LocalServices`、boot phase 这些词，把「开机时管理所有应用的总管家怎么上岗」讲明白。

**我的 30 秒人话版**：
> 手机开机后，先有一个「孵化器」进程（Zygote）生出一个负责管理的大管家进程（system_server）。大管家里有很多部门，其中最重要的叫 AMS。它上岗分四步：先把部门和人手配齐（构造），再装好内部对讲机（`start()` 发布内部服务），接着把对外的电话号码报到总机（`setSystemProcess()` 注册 `"activity"`），最后宣布正式营业，并在确认能派车派人之后，第一个去把桌面（Launcher）请出来。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么要先起 ATMS 再起 AMS | `SystemServer.java` 行 1162-1165；AMS 构造行 2502 `LocalServices.getService(ActivityTaskManagerInternal.class)` | 不是顺序偏好：AMS 构造时就要拿 ATMS 的句柄，拿不到就是 null |
| 为什么「装对讲机」和「报电话号码」要分开 | `start()` 行 2543 发布 `ActivityManagerInternal`；`setSystemProcess()` 行 1886 才注册 `"activity"`，且行 1903-1904 要查 `android` 包信息 | 对内的 `LocalServices` 可以先开，对外的 Binder 注册要等 PKMS 能查包信息 |
| 为什么请桌面之前要等一下 | `mSystemReady = true`（行 8250）与 `mProcessesReady = true`（行 8289）是两个标志，`startHomeOnAllDisplays` 在行 8326 | 中间隔着升级残留进程清理，能「就绪」不等于能「创建应用进程」 |

**本轮过关标准**：合上文档，能用「孵化器 → 大管家四步上岗 → 请出桌面」讲清主链，并说出「为什么 ATMS 必须先于 AMS」这一条硬依赖。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`Lifecycle` 有什么用，为什么不直接 `new ActivityManagerService()`？
   - **答**：`Lifecycle extends SystemService`（行 2111）是接入 `SystemServiceManager` 统一生命周期的适配器；它给 AMS 带来统一的 `onStart()` 时机（行 2127 调 `mService.start()`）、`onBootPhase(int phase)` 回调（行 2132，记录到 `mBootPhase` 行 2133）以及 `getService()` 暴露实例（行 2149-2151）。直接 new 拿不到这些框架能力。
   - **源码证据**：`ActivityManagerService.java` 行 2110-2151 的 `Lifecycle` 全类；行 2135-2140 的三个 phase 分支。
2. **追问**：ATMS 实例是怎么传进 `Lifecycle` 的构造函数？为什么不直接传参？
   - **答**：`SystemServiceManager.startService` 只能反射调用 `SystemService(Context)` 单参构造，所以 `Lifecycle` 用 static 字段 `sAtm`（行 2113）中转：`startService`（行 2120-2124）先给 `sAtm` 赋值，再反射构造，构造函数（行 2117）从 `sAtm` 取值。这是一个务实但不优雅的妥协。
   - **源码证据**：行 2113、行 2117、行 2121；SystemServer 侧调用在 `SystemServer.java` 行 1164-1165。
3. **追问**：AMS 构造里就有两条线程，它们是干什么的？
   - **答**：一是 `mHandlerThread`/MainHandler（行 2410-2413），处理绝大多数异步消息，注意它**不是** system_server 主线程；二是 `procStart` 专用线程（行 2416-2419），处理与 Zygote 的 socket 通信，可能阻塞，单独成线程避免拖慢 MainHandler。
   - **源码证据**：行 2410-2419；Q8 答案第 2 点。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「AMS 启动流程会拉起应用进程」→ 错。整条链路都在 `system_server` 进程内完成，`setSystemProcess` 行 1907 创建的 `ProcessRecord` 是给 system_server 自己登记的（persistent、`SYSTEM_ADJ`，行 1914-1916），第一个应用进程是行 8326 启动 Home 时才由 Zygote fork（8.1、Q10）。
- **反例 2**：「关闭开机动画是 AMS 干的」→ 不准确。本基线 `service.bootanim.exit` 是在 `wm` 包的 `ActivityRecord.onWindowsDrawn`（行 6487-6488）设置，AMS 的 `bootAnimationComplete()`（行 5359）只做进程与广播层面的收尾（7.3 第 6 段、8.1）。
- **反例 3**：「`mSystemReady` 和 `mProcessesReady` 是一回事」→ 错。两者是不同标志（行 8250 / 行 8289），中间隔着升级残留进程清理，且前者必须先于后者、后者必须先于行 8326（Q6、8.1）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「SystemServer 启动 AMS」，说不出 `SystemServer.java` 行 1162-1165 与 AMS 行 2502 的依赖 → 回看 2.1、2.3。
2. 把 `start()` 与 `setSystemProcess()` 的职责说反，说不清 `"activity"` 为何不在 `start()` 注册 → 回看 2.4、2.5、Q5。
3. 说不出 `onBootPhase` 三个关键阶段的动作，或把 `mSystemReady` / `mProcessesReady` 混为一谈 → 回看 2.2、Q4、Q6。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一框架迁移到「服务分阶段上线」的任意系统服务。

**三句话压缩版**：
1. **是什么**：AMS 是 `system_server` 中的系统服务，通过 `Lifecycle` 适配器接入 `SystemServiceManager`，分四个时间点完成上岗。
2. **怎么走**：`SystemServer.startBootstrapServices` 行 1162-1165 先起 ATMS 再起 AMS → 构造（行 2399）装配子系统并取 ATMS 句柄（行 2502）→ `start()`（行 2538）发布 `ActivityManagerInternal` → `setSystemProcess()`（行 1884）注册 `"activity"` 并登记自身 `ProcessRecord` → `systemReady()`（行 8218）通知子系统、置 `mProcessesReady` 并启动 Home。
3. **为什么/边界**：拆四个时间点是因为前置条件不同（`start()` 只要自己、`setSystemProcess()` 要 PKMS、`systemReady()` 要几乎全部子系统）；双通道（Binder 给 App、`LocalServices` 给同进程系统服务）避免同进程走 Binder 序列化；Zygote/Binder 驱动/`wm` 首帧属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 先画时间轴四个方框：构造（2399）→ `start`（2538）→ `setSystemProcess`（1884）→ `systemReady`（8218）→ 在构造前补一条箭头：Zygote fork system_server → SystemServer 行 1092 → 先 ATMS（1162-1163）再 AMS（1164-1165）→ 在 `start` 上标「LocalServices 2543」、在 `setSystemProcess` 上标「ServiceManager 1886 + ProcessRecord 1907」、在 `systemReady` 上标「mProcessesReady 8289 → Home 8326」→ 最后在时间轴下方画三个 boot phase 节点 500 / 550 / 600。

**迁移题（换场景仍用同一框架）**：
- 问题：如果让你分析另一个系统服务（如 WMS）的启动，怎么复用这套四时间点框架？
- 参考思路：同——都是 `SystemService`/`Lifecycle` 模式，找「谁构造、谁 `onStart` 发布、谁注册 Binder、谁在 boot phase 收到 `systemServicesReady`」；不同——WMS 在 `startOtherServices` 阶段启动，且起来后还要回头通知 AMS。
- **参考思路的正确性提示**：WMS 的精确行号本文只给了「行 1651 附近」（第 5 章阶段一第 1 步自测题），答题时以第 5 章原文为准，不要外推为精确行号。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出四个时间点 + 两条发布通道，并标出 `SystemServer.java` 行 1162-1165、AMS 行 1886 / 2543 / 8326。
2. 解释「为什么 AMS 本体不在 `start()` 注册到 `ServiceManager`」，并说出 `Lifecycle` 为何要用 static `sAtm`。
3. 给定「开机后 Launcher 起不来」，按 `mSystemReady`（行 8250）→ `mProcessesReady`（行 8289）→ `startHomeOnAllDisplays`（行 8326）的先后顺序列出排查点。

**回到原文补课路径**：
- 启动链与阶段：回看 2.0.1 阶段一至四。
- 四个时间点代码：回看 2.1-2.6 与 Q5、Q6。
- 依赖与面试陷阱：回看 Q2、Q3、Q9、8.4。
- 边界与版本差异：回看第 6 章、8.3；进程 fork 展开见 `ams/06_process`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
