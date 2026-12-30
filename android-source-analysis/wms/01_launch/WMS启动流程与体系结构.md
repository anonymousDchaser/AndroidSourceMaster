# WMS 启动流程与体系结构（功能 01）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录（厂商定制基线，非纯净 AOSP）
> 核心文件：
> - `frameworks/base/services/java/com/android/server/SystemServer.java`
> - `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`
> - `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java`
> - `frameworks/base/services/core/java/com/android/server/wm/WindowManagerGlobalLock.java`
> - `frameworks/base/core/java/android/view/WindowManagerGlobal.java`
> 一句话摘要：WMS 不是被简单 `new` 出来的——它由 SystemServer 在 `startOtherServices` 阶段用 `WindowManagerService.main` 在 DisplayThread 上同步构造，注册为 `WINDOW_SERVICE` Binder 服务，并与 ATMS **共用同一把 `WindowManagerGlobalLock`**，随后经 `onInitReady` 完成策略与 Watchdog 接入。
> 所有行号均来自对上述文件的真实 Grep/Read，未凭记忆猜测。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本专题回答：**`system_server` 进程里，WMS 是怎么从无到有、到对外可用的？**

WMS 是窗口体系的「总调度」：它不画像素（像素由 App 绘制、SurfaceFlinger 合成），但决定窗口是否存在、在哪个 Display、排第几层、能否接收输入、Surface 何时创建与销毁。本专题聚焦它的**诞生过程**——SystemServer 调用点、`main` 重载、私有构造、全局锁获取、服务注册、`onInitReady` 收尾。

与 AMS 不同，WMS **不走 `SystemService` 生命周期模式**（没有 `Lifecycle`、没有 `onBootPhase`），而是「静态 `main` 工厂 + 私有构造 + ServiceManager 注册」模式。这是理解它的第一把钥匙。

### 1.2 为什么（Why）
1. **为什么在 DisplayThread 构造**：`main` 用 `DisplayThread.getHandler().runWithScissors(...)`（行 1190）把构造阻塞式投递到 DisplayThread。WMS 状态（Display、Surface 事务）默认在该线程被访问，构造钉在正确线程可避免后续跨线程竞争。
2. **为什么两个 `main` 重载**：行 1169 的 6 参重载补上四个默认工厂（行 1173-1174）；行 1182 的 10 参重载带 `@VisibleForTesting`，可替换工厂 stub 掉 native 调用（注释行 1177-1180）。
3. **为什么与 ATMS 共用全局锁**：WMS 行 1219 `mGlobalLock = atm.getGlobalLock()`；ATMS 行 374 创建锁、行 962 暴露。Activity/Task 与窗口在 `wm` 包内高度交织，共锁从根上消除跨锁死锁（第 6、7 章）。
4. **为什么先 `addService` 再 `onInitReady`**：SystemServer 行 1644 先注册，行 1655 才 `onInitReady()` 做 `initPolicy()`（行 1430）与 Watchdog 注册（行 1433）。`mPolicy` 在构造中只是被赋值（行 1259），要等 AMS 回填（行 1651）后才能完整 init。
5. **为什么依赖 IMS/DMS/PMS 先就绪**：WMS 构造行 1251 取 `DisplayManagerInternal`，行 1313-1325 取 AMS/PMS 内部接口。SystemServer 中 DMS 行 1237、PMS 行 1273、IMS 行 1626 均早于 WMS 的 1642；行 1641 还专门推进 `PHASE_WAIT_FOR_SENSOR_SERVICE`（注释「WMS needs sensor service ready」行 1640）。
6. **为什么空类还要单独建文件**：`WindowManagerGlobalLock.java` 行 8 是空类，注释（行 3-6）说明单独建类是为了让 `frameworks/base/services/core/Android.bp` 中 WM 临界区的 CPU boost 规则有具名类型可匹配。

### 1.3 怎么做（How）

一句话：**备齐 IMS/DMS/PMS/ATMS 与全局锁 → 推进 Sensor 阶段 → `main` 在 DisplayThread 构造 → 注册 `WINDOW_SERVICE` → 回填 AMS → `onInitReady` 初始化策略与 Watchdog → IMS 绑定回调并 start → 通知 DMS。** 详见第 2、3、7 章。

### 1.4 总览图：六个动作（先看图再读码）
```mermaid
flowchart TD
    S0["前置 ATMS IMS DMS PMS 与全局锁"]
    S1["动作1 main 工厂构造 WMS"]
    S2["动作2 注册 WINDOW_SERVICE"]
    S3["动作3 AMS.setWindowManager 回填"]
    S4["动作4 onInitReady 策略与 Watchdog"]
    S5["动作5 IMS 绑定回调并启动"]
    S6["动作6 DMS.windowManagerAndInputReady"]
    S0 -->|SystemServer 行1168 至 1641| S1
    S1 -->|行1642 至 1645| S2
    S2 -->|行1651| S3
    S3 -->|行1655| S4
    S4 -->|行1675 至 1676| S5
    S5 -->|行1681| S6
```

**知识点评述**：这张图把 SystemServer 行 1642-1681 拆成六步。第 2 章 2.1 是动作 1 的调用侧，2.2/2.3/2.4 是其内部（工厂重载 → 构造 → 依赖装配），2.5 是动作 4，2.6 横向贯穿所有动作。注意动作 2 早于动作 4：WMS 对外可见的时刻早于策略初始化完成。

---

## 2. 核心代码剖析

### 2.1 SystemServer 拉起 WMS（调用点与 Binder 注册）

`frameworks/base/services/java/com/android/server/SystemServer.java`
```java
// 行 1639-1656（startOtherServices 内）
t.traceBegin("StartWindowManagerService");
// WMS needs sensor service ready
mSystemServiceManager.startBootPhase(t, SystemService.PHASE_WAIT_FOR_SENSOR_SERVICE); // 1641：Sensor 闸门
wm = WindowManagerService.main(context, inputManager, !mFirstBoot, mOnlyCore,        // 1642：工厂方法
        new PhoneWindowManager(), mActivityManagerService.mActivityTaskManager);      // 1643：策略与 ATMS
ServiceManager.addService(Context.WINDOW_SERVICE, wm, /* allowIsolated= */ false,    // 1644：注册窗口服务
        DUMP_FLAG_PRIORITY_CRITICAL | DUMP_FLAG_PROTO);
ServiceManager.addService(Context.INPUT_SERVICE, inputManager,                       // 1646：注册输入服务
        /* allowIsolated= */ false, DUMP_FLAG_PRIORITY_CRITICAL);
t.traceEnd();
t.traceBegin("SetWindowManagerService");
mActivityManagerService.setWindowManager(wm);                                         // 1651：回填 AMS
t.traceEnd();
t.traceBegin("WindowManagerServiceOnInitReady");
wm.onInitReady();                                                                     // 1655：收尾初始化
t.traceEnd();
```
**逐段讲解**：

- **行 1641**：先推进 `PHASE_WAIT_FOR_SENSOR_SERVICE`，因为 WMS 构造要读传感器/旋转配置（行 1640 注释）。
- **行 1642-1643**：六个实参依次为 context、im、`!mFirstBoot`（作 `showBootMsgs`）、`mOnlyCore`、`new PhoneWindowManager()`、`mActivityManagerService.mActivityTaskManager`。最后一点证明此时 AMS 早已就绪。
- **行 1644-1647**：一次注册两个 Binder 服务，`allowIsolated=false` 表示隔离进程不可获取。
- **行 1651**：AMS 早于 WMS 启动，此刻才回填 WMS 引用，用于后续跨服务协作。
- **行 1655**：`onInitReady()` 才是 WMS 功能完备的节点（见 2.5）。
| 动作 | 行号 | 前置条件 | 完成后状态 |
|---|---|---|---|
| 推进 Sensor 阶段 | 1641 | SensorService 已启动 | 具备传感器能力 |
| 构造 WMS | 1642-1643 | IMS/DMS/PMS/ATMS 就绪 | 对象存在但未对外可见 |
| 注册双服务 | 1644-1647 | 对象已构造 | App 可 `getService("window")` |
| 回填 AMS | 1651 | AMS 与 WMS 均存在 | AMS 持有 WMS 引用 |
| 收尾初始化 | 1655 | 策略已赋值 | 策略 init、Watchdog 完成 |

### 2.2 WMS.main 双重载与 runWithScissors

`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`
```java
// 行 1169-1194（两个 main 重载）
public static WindowManagerService main(final Context context, final InputManagerService im,
        final boolean showBootMsgs, final boolean onlyCore, WindowManagerPolicy policy,
        ActivityTaskManagerService atm) {
    return main(context, im, showBootMsgs, onlyCore, policy, atm,
            new DisplayWindowSettingsProvider(), SurfaceControl.Transaction::new, Surface::new,
            SurfaceControl.Builder::new);                       // 1173-1174：四个默认工厂
}
/**
 * Creates and returns an instance of the WindowManagerService. This call allows the caller
 * to override factories that can be used to stub native calls during test.
 */
@VisibleForTesting
public static WindowManagerService main(final Context context, final InputManagerService im,
        final boolean showBootMsgs, final boolean onlyCore, WindowManagerPolicy policy,
        ActivityTaskManagerService atm, DisplayWindowSettingsProvider
        displayWindowSettingsProvider, Supplier<SurfaceControl.Transaction> transactionFactory,
        Supplier<Surface> surfaceFactory,
        Function<SurfaceSession, SurfaceControl.Builder> surfaceControlFactory) {
    final WindowManagerService[] wms = new WindowManagerService[1];
    DisplayThread.getHandler().runWithScissors(() ->
            wms[0] = new WindowManagerService(context, im, showBootMsgs, onlyCore, policy,
                    atm, displayWindowSettingsProvider, transactionFactory, surfaceFactory,
                    surfaceControlFactory), 0);                 // 1189-1192：同步投递到 DisplayThread
    return wms[0];
}
```
**逐段讲解**：

- **行 1169-1175**：生产入口仅 6 参，其余用默认实现补齐。`DisplayWindowSettingsProvider` 负责显示配置持久化，三个 `Supplier/Function` 是可替换的 native 工厂。
- **行 1181-1187**：`@VisibleForTesting` 重载暴露全部 10 参；注释（行 1177-1180）明确用于替换工厂以 stub native 调用。
- **行 1188**：单元素数组是 Java 绕过「lambda 捕获变量须 effectively final」限制的常用技巧。
- **行 1189-1192**：`runWithScissors(runnable, 0)` 把任务投递到 DisplayThread 并**同步等待**（0 表示无限等）。因此 `main()` 返回时构造必定完成且跑在 DisplayThread 上。
```mermaid
sequenceDiagram
    participant SS as SystemServer 主线程
    participant M as WMS.main 六参重载
    participant M2 as WMS.main 十参重载
    participant DT as DisplayThread
    participant C as WMS 私有构造
    SS->>M: main 行1642
    M->>M2: 补齐四个默认工厂 行1173
    M2->>M2: 创建单元素数组 行1188
    M2->>DT: runWithScissors 行1189
    DT->>C: new WindowManagerService 行1190
    C-->>DT: 构造完成
    DT-->>M2: 唤醒调用线程
    M2-->>SS: 返回实例 行1193
```

### 2.3 构造函数：installLock 与共享全局锁

`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`
```java
// 行 1212-1224（私有构造函数开头）
private WindowManagerService(Context context, InputManagerService inputManager,
        boolean showBootMsgs, boolean onlyCore, WindowManagerPolicy policy,
        ActivityTaskManagerService atm, DisplayWindowSettingsProvider
        displayWindowSettingsProvider, Supplier<SurfaceControl.Transaction> transactionFactory,
        Supplier<Surface> surfaceFactory,
        Function<SurfaceSession, SurfaceControl.Builder> surfaceControlFactory) {
    installLock(this, INDEX_WINDOW);                             // 1218：死锁检测登记
    mGlobalLock = atm.getGlobalLock();                           // 1219：与 ATMS 共用锁
    mAtmService = atm;                                           // 1220：保存 ATMS 引用
    mContext = context;
    mIsPc = mContext.getPackageManager().hasSystemFeature(FEATURE_PC); // 1222：厂商 PC 分支
    mAllowBootMessages = showBootMsgs;
    mOnlyCore = onlyCore;
```
**逐段讲解**：

- **行 1218**：`installLock(this, INDEX_WINDOW)`（import 在行 114）把 WMS 登记进 `LockGuard` 死锁检测体系，`INDEX_WINDOW` 是固定编号。它不是另一把业务锁，而是诊断框架。
- **行 1219**：全篇最关键的一行。`mGlobalLock` 字段声明在行 597（`final WindowManagerGlobalLock mGlobalLock;`），它**不是 WMS new 的**，而是向 ATMS 索取（ATMS 行 374 创建、行 962 暴露）。
- **行 1220**：`mAtmService` 保存 ATMS 引用，后续 WMS 频繁调用 ATMS 能力（如 `DisplayArea.java` 行 100 的 `mWindowOrganizerController`）。
- **行 1222**：`mIsPc` 是本基线厂商/形态分支，通过 `FEATURE_PC` 判断 PC 模式，社区早期 AOSP 无此行。
```mermaid
graph LR
    ATMS["ActivityTaskManagerService 行374 创建"]
    GET["getGlobalLock 行962"]
    SS["SystemServer 字段 行463"]
    WMS["WindowManagerService 字段 行597"]
    LOCK["同一锁对象 行8"]
    ATMS -->|自身持有| LOCK
    ATMS -->|暴露| GET
    GET -->|SystemServer 行1168| SS
    GET -->|WMS 构造 行1219| WMS
    SS -->|指向| LOCK
    WMS -->|指向| LOCK
```

> 图外说明：三处引用（ATMS、SystemServer、WMS）指向**同一个对象**。`WindowManagerGlobalLock` 行 8 是空类，纯作「身份锁」保证 `wm` 包内操作串行化。

### 2.4 构造函数中的跨服务依赖装配

`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`
```java
// 行 1250-1262（构造中段）
mInputManager = inputManager; // Must be before createDisplayContentLocked. // 1250
mDisplayManagerInternal = LocalServices.getService(DisplayManagerInternal.class); // 1251
mPossibleDisplayInfoMapper = new PossibleDisplayInfoMapper(mDisplayManagerInternal);
...
mTransaction = mTransactionFactory.get();                        // 1257：可复用 Surface 事务
mPolicy = policy;                                                // 1259：窗口策略
mAnimator = new WindowAnimator(this);                            // 1260：动画器
mRoot = new RootWindowContainer(this);                           // 1261：窗口层级树根
```
```java
// 行 1313-1325 / 1391-1395（跨服务与发布，节选）
mActivityManager = ActivityManager.getService();                 // 1313：Binder 代理
mAmInternal = LocalServices.getService(ActivityManagerInternal.class); // 1314：同进程内部接口
mPmInternal = LocalServices.getService(PackageManagerInternal.class); // 1325：包管理内部接口
...
LocalServices.addService(WindowManagerInternal.class, new LocalService()); // 1391：对内发布
mDisplayAreaPolicyProvider = DisplayAreaPolicy.Provider.fromResources(      // 1394-1395
        mContext.getResources());
```
**逐段讲解**：

- **行 1250**：注释明确「Must be before createDisplayContentLocked」——IMS 赋值顺序受后续 Display 创建逻辑约束。
- **行 1251**：`LocalServices.getService` 是**同进程直接调用**，不走 Binder，故 DMS（SystemServer 行 1237）必须先启动。
- **行 1261**：`mRoot = new RootWindowContainer(this)` 创建整棵窗口容器树的根（`RootWindowContainer.java` 行 169 继承 `WindowContainer<DisplayContent>`），层级细节见专题 03。
- **行 1313 vs 1314**：前者是 Binder 代理风格 API，后者是同进程 `LocalServices` 内部接口，两者并存各有用途。
- **行 1391/1394**：发布 `WindowManagerInternal` 给同进程服务；从资源读取 DisplayArea 层级策略（Z 序规则来源）。

| 依赖 | 获取方式 | WMS 行号 | SystemServer 前置行 |
|---|---|---|---|
| InputManagerService | 构造参数 | 1250 | 1626 创建，1676 启动 |
| DisplayManagerInternal | LocalServices | 1251 | 1237 |
| ActivityManagerService | Binder 代理 | 1313 | bootstrap 阶段 |
| ActivityManagerInternal | LocalServices | 1314 | 同上 |
| PackageManagerInternal | LocalServices | 1325 | 1273 |
| PowerManagerInternal | LocalServices | 1282 | 1187 |
| WindowManagerPolicy | 构造参数 | 1259 | 1643 传入 |

### 2.5 onInitReady：策略初始化与 Watchdog 接入

`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`
```java
// 行 1196-1204（initPolicy 实现）
private void initPolicy() {
    UiThread.getHandler().runWithScissors(new Runnable() {
        @Override
        public void run() {
            WindowManagerPolicyThread.set(Thread.currentThread(), Looper.myLooper()); // 1200
            mPolicy.init(mContext, WindowManagerService.this, WindowManagerService.this); // 1201
        }
    }, 0);
}
```
```java
// 行 1429-1447（onInitReady 全貌，节选厂商分支）
public void onInitReady() {
    initPolicy();                                                // 1430：在 UiThread 初始化策略
    // Add ourself to the Watchdog monitors.
    Watchdog.getInstance().addMonitor(this);                      // 1433：纳入死锁监控
    createWatermark();                                            // 1434：水印图层
    showEmulatorDisplayOverlayIfNeeded();
    /// M: Add for App Resolution Tuner @{
    if (mWmsExt.isAppResolutionTunerSupport()                     // 1437-1440：厂商扩展
            || mWmsExt.isAppResolutionTunerAISupport()) {
        mWmsExt.loadResolutionTunerAppList();
    }
    /// @}
    //@ M: For MSync3.0 hint start
    if (isMsyncOn) {
        mWmsExt.loadMSyncCtrlTable();                             // 1444：厂商 MSync 扩展
    }
    //@ M: For MSync3.0 hint end
}
```
**逐段讲解**：

- **行 1196-1204**：`initPolicy()` 再次 `runWithScissors`，目标换成 UiThread；`WindowManagerPolicyThread.set(...)`（行 1200）登记策略线程与 Looper，随后 `mPolicy.init`（行 1201）才真正完成 `PhoneWindowManager` 初始化。
- **行 1433**：WMS 实现 `Watchdog.Monitor`，Watchdog 定期尝试获取共享全局锁，超时判定死锁并杀 `system_server`。
- **行 1434**：`createWatermark()` 创建水印图层（官方 `Watermark.java` 可作定制基础）。
- **行 1437-1445**：本基线 MTK/整机厂扩展，首次阅读可跳过，但会让行号与社区 AOSP 对不上（见 8.3）。
```mermaid
stateDiagram-v2
    [*] --> 构造中: main 在 DisplayThread 行1190
    构造中 --> 已构造: installLock 与共享锁 行1218 至 1219
    已构造 --> 已注册: addService 行1644
    已注册 --> 已回填: AMS.setWindowManager 行1651
    已回填 --> 策略就绪: onInitReady 调 initPolicy 行1430
    策略就绪 --> 受监控: Watchdog.addMonitor 行1433
    受监控 --> [*]
    note right of 策略就绪
        UiThread.runWithScissors 行1197
        mPolicy.init 行1201
    end note
```

### 2.6 WindowManagerGlobalLock：一个空类的重量

`frameworks/base/services/core/java/com/android/server/wm/WindowManagerGlobalLock.java`
```java
// 行 1-9（全文，类体为空）
package com.android.server.wm;

/**
 * Class that is used to generate an instance of the WM global lock. We are only doing this because
 * we need a class for the pattern used in frameworks/base/services/core/Android.bp for CPU boost
 * in the WM critical section.
 */
public class WindowManagerGlobalLock {
}
```
**逐段讲解**：

- **行 3-6**：类注释交代单独建类的理由——`frameworks/base/services/core/Android.bp` 中针对 WM 临界区的 CPU boost `pattern` 需要一个具名类匹配。
- **行 8**：空类，没有任何字段或方法，只为 `synchronized (mGlobalLock)` 提供不可伪造的对象身份。
- **实读提醒**：锁的持有者是 ATMS（行 374 `new`），WMS 只是借用（行 1219）。看到 `synchronized (mGlobalLock)` 要意识到锁生命周期归 ATMS。
| 维度 | 说明 | 证据 |
|---|---|---|
| 类型定义 | 空类，9 行文件 | `WindowManagerGlobalLock.java` 行 8 |
| 创建者 | ATMS | `ActivityTaskManagerService.java` 行 374 |
| 暴露方法 | `getGlobalLock()` | 同文件 行 962-964 |
| WMS 获取 | 构造赋值 | `WindowManagerService.java` 行 1219 |
| SystemServer 持有 | 字段 `mWindowManagerGlobalLock` | `SystemServer.java` 行 463、1168 |
| 设计目的 | 供 Android.bp 的 CPU boost 匹配 | 锁文件 行 4-6 |

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 从 SystemServer 到 WMS 可用的完整时序
```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant SSM as SystemServiceManager
    participant ATM as ActivityTaskManagerService
    participant DT as DisplayThread
    participant WMS as WindowManagerService
    participant SM as ServiceManager
    participant AMS as ActivityManagerService
    participant IMS as InputManagerService
    participant DMS as DisplayManagerService
    participant WD as Watchdog

    SS->>SSM: startService PMS 行1273
    SS->>SSM: startService DMS 行1237
    SS->>ATM: getGlobalLock 行1168
    SS->>IMS: new InputManagerService 行1626
    SS->>SSM: startBootPhase PHASE_WAIT_FOR_SENSOR_SERVICE 行1641
    SS->>WMS: main 六参重载 行1642
    WMS->>WMS: 补齐默认工厂 行1173
    WMS->>DT: runWithScissors 构造 行1189
    DT->>WMS: installLock 行1218
    DT->>ATM: getGlobalLock 行1219
    DT->>WMS: new RootWindowContainer 行1261
    DT-->>SS: main 返回实例 行1193
    SS->>SM: addService WINDOW_SERVICE wm 行1644
    SS->>SM: addService INPUT_SERVICE inputManager 行1646
    SS->>AMS: setWindowManager wm 行1651
    SS->>WMS: onInitReady 行1655
    WMS->>WMS: initPolicy 在 UiThread 行1197
    WMS->>WD: addMonitor this 行1433
    SS->>IMS: setWindowManagerCallbacks 行1675
    SS->>IMS: start 行1676
    SS->>DMS: windowManagerAndInputReady 行1681
```

### 3.2 三个线程的协作
```mermaid
graph TD
    T1["SystemServer 主线程"]
    T2["DisplayThread"]
    T3["UiThread"]
    T4["Binder 线程池"]
    T1 -->|调用 main 行1642 并阻塞等待| T2
    T2 -->|执行 WMS 构造 行1190| T2
    T2 -->|main 返回 行1193| T1
    T1 -->|调用 onInitReady 行1655| T2
    T2 -->|initPolicy 行1430| T3
    T3 -->|mPolicy.init 行1201| T3
    T4 -->|App 调用 IWindowManager| T2
    T2 -->|synchronized mGlobalLock 串行化| T2
```

**知识点评述**：启动阶段涉及三次线程切换。`main` 用 `runWithScissors` 从 SystemServer 主线程切到 DisplayThread（行 1189）；`initPolicy` 再切到 UiThread（行 1197）。两次都是同步的，所以 SystemServer 行 1642 返回时 WMS 已构造完，行 1655 返回时策略已就绪。运行期 App 的 Binder 调用落在 Binder 线程，但改状态前都要抢 `mGlobalLock`（行 1219）。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. WMS 是怎么启动的？完整讲一遍从 SystemServer 到可用的链路。
**常考厂商**：华为 / 小米 / 字节跳动 / OPPO
**考点**：能否说清「工厂方法 + 双线程切换 + 服务注册 + onInitReady 收尾」。
**答案**：
1. WMS 在 `SystemServer.java` 行 1639 的 `startOtherServices` 阶段启动，行 1641 先推进 `PHASE_WAIT_FOR_SENSOR_SERVICE`（行 1640 注释「WMS needs sensor service ready」）。
2. 行 1642-1643 调 `WindowManagerService.main(context, inputManager, !mFirstBoot, mOnlyCore, new PhoneWindowManager(), mActivityManagerService.mActivityTaskManager)`。
3. 六参 `main`（行 1169）补四个工厂（行 1173）后转十参 `main`（行 1182），后者用 `DisplayThread.getHandler().runWithScissors`（行 1189）同步构造。
4. 构造函数（行 1212）先 `installLock(this, INDEX_WINDOW)`（行 1218），再 `mGlobalLock = atm.getGlobalLock()`（行 1219），装配 IMS/DMS/PMS/AMS（行 1250、1251、1313-1325），并建 `mRoot = new RootWindowContainer(this)`（行 1261）。
5. 行 1644-1647 注册 `WINDOW_SERVICE` 与 `INPUT_SERVICE`；行 1651 `setWindowManager(wm)` 回填 AMS；行 1655 `onInitReady()`。
6. `onInitReady` 调 `initPolicy()`（行 1430，UiThread 上 `mPolicy.init` 行 1201）与 `Watchdog.addMonitor(this)`（行 1433）。
7. 行 1675-1676 IMS 绑定回调并 start；行 1681 通知 DMS。
**加分项 / 追问**：为什么用 `runWithScissors` 而不是 `post`？→ `main()` 必须返回已构造完成的实例给 SystemServer 立即注册；`post` 异步，返回时对象可能还是 null。

### Q2. 为什么 WMS 要和 ATMS 共用一把全局锁？
**常考厂商**：字节跳动 / 华为 / 小米
**考点**：本版本 `wm` 包合并架构的理解。
**答案**：
1. ATMS 行 374 `new WindowManagerGlobalLock()`，行 962-964 提供 `getGlobalLock()`。
2. SystemServer 行 1168 取走一份存进字段（声明行 463）；WMS 构造行 1219 取走另一份（字段声明行 597）。三处指向同一对象。
3. 锁类行 8 是空类，类注释（行 4-6）说明存在理由是给 `Android.bp` 的 CPU boost 提供具名类型。
4. 共用原因：Activity/Task 与窗口高度耦合（`ActivityRecord` 持有 `WindowState`、`Task` 挂在 `DisplayArea` 下）。各用一把锁需嵌套加锁，死锁风险大；共锁从结构上消除。
5. 副作用：锁粒度粗，窗口/Task 操作串行化——这正是要做 CPU boost 的原因。
**加分项 / 追问**：`installLock` 和这把锁冲突吗？→ 不冲突。`installLock(this, INDEX_WINDOW)`（行 1218）是 `LockGuard` 的死锁检测登记，不是业务锁。

### Q3. WMS.main 为什么有两个重载？
**常考厂商**：小米 / OPPO / vivo
**考点**：依赖注入与可测试性。
**答案**：
1. 六参重载（行 1169-1175）是生产入口：SystemServer 行 1642 只传 6 个参数。
2. 内部补四个默认工厂（行 1173-1174）：`DisplayWindowSettingsProvider`、`SurfaceControl.Transaction::new`、`Surface::new`、`SurfaceControl.Builder::new`。
3. 十参重载（行 1182-1187，带 `@VisibleForTesting`）暴露全部参数，让测试替换工厂 stub native 调用（注释行 1177-1180）。
4. 权衡：一个十参入口会让所有生产调用重复传默认值；一个六参入口则无法隔离 native 层。
**加分项 / 追问**：`new WindowManagerService[1]`（行 1188）为什么？→ lambda 要求捕获变量 effectively final，无法直接给局部变量赋值，用单元素数组写回结果。

### Q4. WMS 构造中依赖哪些服务？为什么顺序不能乱？
**常考厂商**：华为 / 小米 / 车厂
**考点**：系统服务依赖图。
**答案**：
1. **ATMS**：构造参数（行 1643），行 1219-1220 取锁与引用。
2. **IMS**：参数传入（SystemServer 行 1626），行 1250 赋值，注释「Must be before createDisplayContentLocked」。
3. **DMS**：行 1251 `LocalServices.getService(DisplayManagerInternal.class)`，SystemServer 行 1237 先启动。
4. **AMS**：行 1313 Binder 代理、行 1314 `ActivityManagerInternal`。
5. **PMS**：行 1325 `PackageManagerInternal`，SystemServer 行 1273 先启动。
6. **PowerManager**：行 1282 `PowerManagerInternal`，SystemServer 行 1187 先启动。
7. `LocalServices.getService` 拿不到返回 null，所以「先依赖、后 WMS」是硬约束；WMS 被安排在 `startOtherServices`（行 1639 起）。
**加分项 / 追问**：AMS 什么时候拿到 WMS？→ SystemServer 行 1651 回填。双向依赖用「后回填」解决。

### Q5. onInitReady 做了什么？为什么不构造完就对外可用？
**常考厂商**：字节跳动 / OPPO / 华为
**考点**：初始化分阶段与策略线程约束。
**答案**：
1. `onInitReady`（行 1429）在 SystemServer 行 1655 被调用。
2. 先 `initPolicy()`（行 1430）：`UiThread.getHandler().runWithScissors`（行 1197）切 UiThread，`WindowManagerPolicyThread.set(...)`（行 1200），`mPolicy.init(...)`（行 1201）。
3. 再 `Watchdog.getInstance().addMonitor(this)`（行 1433）。
4. 再 `createWatermark()`（行 1434）与厂商扩展（行 1437-1445）。
5. 为什么不能放构造函数：`mPolicy` 在构造中只是赋值（行 1259），完整 init 依赖 AMS 回填（行 1651）与策略线程登记。
**加分项 / 追问**：`WindowManagerPolicyThread` 是什么？→ 策略运行的线程上下文，行 1200 把 UiThread 的线程与 Looper 登记进去供策略查询。

### Q6. WMS 的 mGlobalLock 是谁创建的？为什么空类还单独建文件？
**常考厂商**：小米 / 字节跳动 / 车厂
**考点**：细节掌握度。
**答案**：
1. 字段声明 `WindowManagerService.java` 行 597，赋值行 1219 `mGlobalLock = atm.getGlobalLock()`。
2. 锁对象由 ATMS 在 `ActivityTaskManagerService.java` 行 374 创建，行 962-964 暴露。
3. SystemServer 行 1168 也存一份到字段 `mWindowManagerGlobalLock`（声明行 463）。
4. `WindowManagerGlobalLock.java` 行 8 是空类；注释（行 4-6）说明用于 `Android.bp` 的 CPU boost 模式匹配。
5. 它「空」的是状态，不「空」的是身份——`synchronized (mGlobalLock)` 需要全局唯一、不可伪造的对象。
**加分项 / 追问**：为什么不直接用 `new Object()`？→ 具名类型便于构建脚本模式匹配、死锁诊断与代码检索。

### Q7. `runWithScissors` 是什么语义？WMS 启动用了几次？
**常考厂商**：华为 / OPPO / 腾讯
**考点**：Handler 同步投递。
**答案**：
1. `Handler.runWithScissors(Runnable, timeout)` 投递任务到目标线程并**阻塞调用线程直到执行完**，timeout=0 表示无限等。
2. WMS 启动用了两次：
   - `main` 行 1189：SystemServer 主线程 → DisplayThread 构造 WMS（行 1190）。
   - `initPolicy` 行 1197：DisplayThread → UiThread 执行 `mPolicy.init`（行 1201）。
3. 两次都同步，所以行 1642 返回时构造已完，行 1655 返回时策略已就绪。
4. 名字形象：调用线程把自己「绑」在目标线程上等待，完成后剪断。
**加分项 / 追问**：目标线程卡死会怎样？→ timeout=0 无限等待，SystemServer 主线程阻塞，最终 Watchdog 判定死锁并重启 `system_server`。

### Q8. WMS 注册了哪些 Binder 服务？名字是什么？
**常考厂商**：基础必问
**考点**：Binder 服务注册与发现。
**答案**：
1. SystemServer 行 1644-1645：`ServiceManager.addService(Context.WINDOW_SERVICE, wm, false, ...)`，名字 `"window"`，服务端是 WMS（类声明 `WindowManagerService.java` 行 359 `extends IWindowManager.Stub`）。
2. 行 1646-1647：`ServiceManager.addService(Context.INPUT_SERVICE, inputManager, false, ...)`，名字 `"input"`。
3. 两者 `allowIsolated=false`，隔离进程不可获取。
4. App 侧经 `WindowManagerGlobal.getWindowManagerService()` 拿代理，`getWindowSession()`（行 177）调 `openSession(...)`（行 186）拿会话（专题 02）。
5. 对内，构造行 1391 `LocalServices.addService(WindowManagerInternal.class, new LocalService())` 发布内部接口。
**加分项 / 追问**：`cmd window` 走哪条路？→ ServiceManager 找到 `"window"` 后调用 WMS 的 `onShellCommand`（行 1207-1209）。

### Q9. WMS 构造中为什么创建 `RootWindowContainer`？它是什么？
**常考厂商**：小米 / OPPO / 荣耀
**考点**：窗口层级树入口，衔接专题 03。
**答案**：
1. `WindowManagerService.java` 行 1261 `mRoot = new RootWindowContainer(this)`。
2. `RootWindowContainer.java` 行 169：`class RootWindowContainer extends WindowContainer<DisplayContent>`，是整棵容器树的根，子节点是各 `DisplayContent`。
3. `WindowContainer.java` 行 134：`class WindowContainer<E extends WindowContainer> extends ConfigurationContainer<E>`，公共基类含 `mParent`（行 148）、`mChildren`（行 175）。
4. 构造阶段只建树根；Display 添加时挂 `DisplayContent`，窗口添加时再挂 `WindowToken`/`DisplayArea`（专题 03）。
5. 价值：统一层级遍历、可见性计算、配置分发、Z 序比较（`compareTo` 行 2349）与 Surface 事务下发。
**加分项 / 追问**：`mRoot` 和 `DisplayContent` 什么关系？→ 父子。`DisplayContent.java` 行 263 `class DisplayContent extends RootDisplayArea`。

### Q10. 本基线 WMS 启动有哪些厂商定制？排查要注意什么？
**常考厂商**：华为 / 小米 / 车厂（MTK 平台）
**考点**：区分 AOSP 通用结论与本基线实际代码。
**答案**：
1. 构造行 1222 多了 `mIsPc = ...hasSystemFeature(FEATURE_PC)` 分支。
2. `onInitReady` 行 1437-1440 有 `mWmsExt.isAppResolutionTunerSupport()` / `loadResolutionTunerAppList()`；行 1442-1445 有 `if (isMsyncOn) mWmsExt.loadMSyncCtrlTable()`。
3. `WindowState.attach()` 行 1298-1307 也有 MSync 的 `mMaxFPS` 设置。
4. `WindowManagerService.addWindow` 行 1792-1828 插入了「应用切换检测」逻辑，把 `from=xxx,to=yyy,event=window_added` 写进 `Settings.System`（键 `KEY_WINDOW_SWITCH_INFO`，行 1817-1823），标准 AOSP 没有。
5. **排查建议**：行号与网文对不上先怀疑厂商扩展；以 `dumpsys window` 与 `logcat` 实际输出为准。
**加分项 / 追问**：厂商扩展影响主链路吗？→ 不改变三步主语义，但增加耗时与失败点（如 `mWmsExt` 未初始化）；开机耗时优化要单独打点。

---

## 5. 新手阅读指引

### 阶段一：鸟瞰——定位 WMS 在开机流程中的位置（20 分钟）

#### 第 1 步：SystemServer 里搜 WMS 关键词
- **读什么**：`源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 1639-1681，只看 `traceBegin` 与方法调用。
- **为什么读**：建立「WMS 是 `startOtherServices` 众多服务之一」的坐标系。
- **答案要点**：
  1. WMS 在 other 阶段（不是 bootstrap），依赖 IMS/DMS/PMS/ATMS。
  2. 行 1641 推进 Sensor 阶段；行 1642 `main(...)` 创建实例。
  3. 行 1644/1646 注册 `window` 与 `input`；行 1651 回填 AMS；行 1655 `onInitReady()`。
  4. 行 1675-1676 IMS 绑定回调并 start；行 1681 通知 DMS。
- **自测问题**：WMS 与 AMS 谁先启动？（AMS 先，bootstrap 阶段；WMS 起来后行 1651 才回填 AMS。）

#### 第 2 步：认识三个关键文件
- **读什么**：`WindowManagerService.java` 行 359/591/597；`ActivityTaskManagerService.java` 行 374/962；`WindowManagerGlobalLock.java` 全文。
- **为什么读**：「WMS 是什么、管什么、用什么锁」的最小答案集。
- **答案要点**：
  1. WMS `extends IWindowManager.Stub`（行 359），自身是 Binder 服务端。
  2. `mWindowMap`（行 591）是 `IWindow IBinder → WindowState` 映射。
  3. 全局锁由 ATMS 创建（行 374），WMS 借用（行 1219）。
- **自测问题**：WMS 自己 new 过锁吗？（没有，只 `installLock` 登记 + 从 ATMS 取锁。）

### 阶段二：主链路——factory → 构造 → 收尾（1 小时）

#### 第 3 步：两个 main 重载
- **读什么**：`WindowManagerService.java` 行 1169-1194。
- **为什么读**：理解「WMS 怎么被造出来」与线程切换点。
- **答案要点**：六参重载补四个工厂（行 1173-1174）；十参重载带 `@VisibleForTesting`（行 1182）；行 1188 单元素数组绕过 lambda 限制；行 1189 `runWithScissors` 同步构造。
- **自测问题**：`main()` 返回时 WMS 一定构造完吗？（一定，`runWithScissors` 阻塞。）

#### 第 4 步：构造函数拆三段读
- **读什么**：`WindowManagerService.java` 行 1212-1224、1250-1262、1313-1325、1391-1404。
- **为什么读**：构造函数是一份「WMS 依赖清单」。
- **答案要点**：行 1218/1219 锁；行 1250 IMS 顺序、1251 DMS、1261 树根；行 1313 Binder 代理 vs 1314 LocalService；行 1391 发布内部接口、1394 读取层级策略。
- **自测问题**：构造函数里创建窗口了吗？（没有，只建树根 `mRoot`。）

#### 第 5 步：onInitReady 与 initPolicy
- **读什么**：`WindowManagerService.java` 行 1429-1447 与 1196-1204。
- **为什么读**：「WMS 何时真正功能完备」的答案。
- **答案要点**：行 1430 → 1197 切 UiThread → 1201 `mPolicy.init`；行 1433 Watchdog；行 1434 水印；行 1437-1445 厂商扩展可跳过。
- **自测问题**：为什么 `mPolicy.init` 不在构造函数？（依赖 AMS 回填行 1651 与策略线程登记。）

### 阶段三：细节——全局锁（30 分钟）

#### 第 6 步：追踪一把锁的三个引用
- **读什么**：`ActivityTaskManagerService.java` 行 374/962；`SystemServer.java` 行 463/1168；`WindowManagerService.java` 行 597/1219；锁文件行 8。
- **为什么读**：本版本架构最容易答错的一题。
- **答案要点**：ATMS 创建、SystemServer 与 WMS 各取引用；锁类为空但类型身份供 CPU boost；AMS 不共用。
- **自测问题**：WMS 自己 new 一把锁会怎样？（跨模块操作要嵌套加两把锁，死锁风险大增。）

### 阶段四：动手验证（30 分钟）

```bash
# 确认 WMS 与 IMS 已注册（对应 SystemServer 行1644/1646）
adb shell service list | grep -E "window|input"
# 看 WMS 顶层状态
adb shell dumpsys window > wms.txt
# 看 Display 与窗口层级树（衔接专题 03）
adb shell dumpsys window displays
# 看 shell 命令支持（对应 onShellCommand 行1207）
adb shell cmd window --help
# 抓启动打点
adb logcat -d | grep -i "StartWindowManagerService"
# 看 Watchdog 记录（对应行1433）
adb logcat -d | grep -iE "WATCHDOG|watchdog"
```

**观察重点**：`dumpsys window` 输出中的 `DisplayArea`/`WindowToken` 名字，能与 2.4 的 `mRoot`（行 1261）对上号，是把源码与运行时连起来的最快方式。

---

## 6. 边界说明

### 深入分析（强耦合的跨进程 / Native 环节）

- **SurfaceFlinger 交互**：WMS 构造通过 `mTransactionFactory`（行 1257）拿 `SurfaceControl.Transaction`，后续图层属性经它提交。SF 侧 commit/composite/present 属 Native 层，详见 `sf/02_display_pipeline`。
- **Binder 驱动**：`addService("window", wm)`（行 1644）依赖 Binder；App 侧 `WindowManagerGlobal.getWindowManagerService()` 拿代理。驱动内部 handle/reference 映射属 Native，不猜测。
- **CPU boost / Android.bp**：`WindowManagerGlobalLock` 的空类设计（行 8）服务于 `frameworks/base/services/core/Android.bp` 的 CPU boost 模式，本文只说明类型身份作用，不展开 boost 参数。
- **Watchdog**：`addMonitor(this)`（行 1433）意味着 WMS 实现 `Watchdog.Monitor`，拿不到共享锁即判死锁杀 `system_server`；具体超时属健壮性边界。

### 简要说明（弱相关）

- **PhoneWindowManager**：`new PhoneWindowManager()`（行 1643）是 `WindowManagerPolicy` 实现，负责按键/状态栏策略；本文只当构造参数（见 `wms/08_system_windows`）。
- **InputManagerService 内部**：行 1626 创建、1675-1676 绑定并 start，EventHub/Reader 线程属 Input 子系统（见 `wms/06_input_focus`）。
- **DisplayManagerService 内部**：行 1237 启动、1681 收通知，Display 添加流程见 `wms/04_display_content`。
- **水印图层**：`createWatermark()`（行 1434）有官方 `Watermark.java`，属可定制点（见 `wms/08_system_windows`）。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图
```mermaid
graph TD
    SELF["本模块 WMS 启动流程"]
    SS["SystemServer 引导器"]
    ATM["ActivityTaskManagerService"]
    IMS["InputManagerService"]
    DMS["DisplayManagerService"]
    PMS["PackageManagerService"]
    AMS["ActivityManagerService"]
    SM["ServiceManager"]
    WD["Watchdog 看门狗"]
    SF["SurfaceFlinger 合成侧"]
    UI["UiThread 策略线程"]
    DT["DisplayThread 构造线程"]

    SS -->|行1642 调用 main| SELF
    SS -->|行1168 取走全局锁| ATM
    SS -->|行1626 创建 行1676 启动| IMS
    SS -->|行1237 启动 行1681 通知| DMS
    ATM -->|行374 创建锁 行962 暴露| SELF
    DT -->|runWithScissors 行1189| SELF
    SELF -->|行1644 注册 window| SM
    SELF -->|行1646 注册 input| IMS
    SELF -->|行1651 被 AMS 回填| AMS
    SELF -->|行1430 initPolicy| UI
    SELF -->|行1433 注册 Monitor| WD
    SELF -->|行1251 取 DisplayManagerInternal| DMS
    SELF -->|行1325 取 PackageManagerInternal| PMS
    SELF -->|行1257 Transaction| SF
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件(相对 AOSP 根) | 处理的主要业务 |
|---|---|---|---|
| SystemServer | 调 `main`、注册服务、回填 AMS、调 `onInitReady` | `frameworks/base/services/java/com/android/server/SystemServer.java` | 服务引导编排、启动顺序与 boot phase |
| ActivityTaskManagerService | 构造参数传入；WMS 取全局锁与 `mAtmService` | `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java` | Activity/Task 栈管理、全局锁持有者 |
| InputManagerService | 构造参数；行 1675 绑定回调、1676 启动 | `frameworks/base/services/core/java/com/android/server/input/InputManagerService.java` | 输入采集、InputChannel 创建（`WindowState.java` 行 2874） |
| DisplayManagerService | WMS 取 `DisplayManagerInternal`；行 1681 收通知 | `frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java` | Display 发现、显示配置 |
| PackageManagerService | WMS 行 1325 取 `PackageManagerInternal` | `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java` | 包/组件/权限信息 |
| ActivityManagerService | 行 1651 回填 WMS；WMS 行 1314 取内部接口 | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` | 进程/Service/广播/Provider 管理 |
| Watchdog | 行 1433 WMS 注册为 Monitor | `frameworks/base/services/core/java/com/android/server/Watchdog.java` | 死锁监控、软重启 |
| SurfaceFlinger | WMS 通过 Transaction 提交图层属性 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 图层合成与上屏（Native 边界） |

### 7.3 逐模块业务说明

**1. SystemServer —— 谁在编排 WMS 的启动。** 所有「时间点」都由 SystemServer 主动调用：先创建 IMS（行 1626）、推进 Sensor 阶段（1641）、调 `main`（1642）、注册双服务（1644/1646）、回填 AMS（1651）、调 `onInitReady`（1655）、启动 IMS（1676）并通知 DMS（1681）。**业务边界**：启动顺序、阶段同步点、服务注册归 SystemServer；WMS 只在被调用时完成装配与初始化。

**2. ActivityTaskManagerService (ATMS) —— 全局锁持有者与协作方。** ATMS 在 `ActivityTaskManagerService.java` 行 374 创建锁、行 962 暴露；WMS 行 1219 取用，SystemServer 行 1168 存一份。WMS 行 1220 保存 `mAtmService`，行 1392 用它创建 `EmbeddedWindowController`。**业务边界**：Activity/Task 栈归 ATMS，窗口层级与 Surface 归 WMS；同进程、共锁、直接调用。

**3. InputManagerService (IMS) —— 输入通道提供方。** WMS 把 IMS 作为参数接收（行 1250），运行期 `WindowState.openInputChannel`（`WindowState.java` 行 2869）调 `createInputChannel(name)`（行 2874）为窗口建通道；启动收尾 SystemServer 行 1675 把 `wm.getInputManagerCallback()`（WMS 行 1449-1451）交给 IMS。**业务边界**：事件采集归 IMS；WMS 只决定是否可接收输入、何时建/销毁通道。

**4. DisplayManagerService (DMS) —— 显示设备与配置数据源。** WMS 行 1251 取 `DisplayManagerInternal`，行 1252 建 `PossibleDisplayInfoMapper`；SystemServer 行 1237 先启动 DMS，行 1681 回调 `windowManagerAndInputReady()`。**业务边界**：Display 发现/连接/模式切换归 DMS；WMS 负责把窗口挂到对应 Display 并算层级。

**5. PackageManagerService (PMS) —— 权限与组件信息源。** WMS 行 1325 取 `PackageManagerInternal`；`addWindow` 行 1834-1835 用它判断包是否被暂停。SystemServer 行 1273 先启动。**业务边界**：包扫描、权限授予归 PMS；WMS 只查询并据此做窗口决策（如 `Session.java` 行 136-137 的权限检查）。

**6. Watchdog 与 SurfaceFlinger —— 护栏与合成执行方。** Watchdog 侧：`onInitReady` 行 1433 注册 Monitor，定期抢共享锁，超时杀进程。SF 侧：WMS 行 1257 拿 `Transaction`，窗口属性批量提交。**业务边界**：卡死判定归 Watchdog，像素合成归 SF；WMS 只负责注册监控与提交属性。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

- **「WMS 有 Lifecycle」——错。** WMS 是静态 `main` 工厂 + 私有构造 + 手动 `addService`，没有 `Lifecycle`/`onBootPhase`（对比 AMS）。
- **「WMS 自己 new 全局锁」——错。** ATMS 行 374 创建，WMS 行 1219 借用，SystemServer 行 1168 也存一份。
- **「空类没用」——不准确。** 行 8 无字段/方法，但注释（行 4-6）说明它为 `Android.bp` CPU boost 提供具名类型，且作为 `synchronized` 身份。
- **「构造完就完全可用」——不准确。** `mPolicy.init`（行 1201）要等 `onInitReady`（行 1655）且切 UiThread。
- **「`addService` 在 `onInitReady` 之后」——错。** 顺序相反（行 1644 → 1655），中间靠 SystemServer 顺序执行避免竞态。

### 8.2 可用调试命令

```bash
adb shell service list | grep -E "window|input"       # 对应行1644/1646
adb shell dumpsys window > wms.txt                   # WMS 顶层状态
adb shell dumpsys window displays                    # 层级树，衔接专题03
adb shell cmd window --help                          # 对应 onShellCommand 行1207
adb logcat -d | grep -i "StartWindowManagerService"  # 启动打点
adb logcat -d | grep -iE "WATCHDOG|watchdog"         # 对应行1433 监控
adb shell settings get system KEY_WINDOW_SWITCH_INFO  # 定制埋点，行1817-1823
```

### 8.3 版本差异（本基线现状）

- **厂商扩展标记明显**：构造行 1222 `mIsPc`；`onInitReady` 行 1437-1445 `mWmsExt` 分辨率调谐与 MSync 3.0；`WindowState.attach` 行 1298-1307 的 MSync `mMaxFPS`。社区 AOSP 文章看不到这些行。
- **`addWindow` 插入应用切换检测**：行 1792-1828 比较新窗口与焦点窗口包名，写 `Settings.System` 的 `KEY_WINDOW_SWITCH_INFO`（行 1817-1823），标准 AOSP 没有。
- **全局锁类型化**：`WindowManagerGlobalLock` 的 `Android.bp` CPU boost 用途在早期 AOSP 不存在，本基线已具备。
- **WMS 仍注册 `INPUT_SERVICE`**：行 1646 明确注册 `Context.INPUT_SERVICE`，排查输入服务获取问题要认准这里。

### 8.4 面试陷阱

- 问「WMS 怎么启动」→ 必答 DisplayThread 与 `runWithScissors`（行 1189），只答 SystemServer 不够。
- 问「WMS 和 ATMS 的锁」→ 必答 ATMS 创建（行 374）、WMS 借用（行 1219）、SystemServer 也存一份（行 1168）。
- 问 `main` 为何两重载 → `@VisibleForTesting` + 工厂替换（行 1182、1177-1180）。
- 问 `onInitReady` 为何存在 → 策略初始化依赖 AMS 回填（行 1651）并切 UiThread（行 1197）。
- 问「依赖哪些服务」→ 六项 + SystemServer 前置行号（1626/1237/1273/1168/bootstrap/1187）。
- 问「`runWithScissors` 卡死」→ timeout=0 无限等待，Watchdog 最终软重启。

### 8.5 与其它专题衔接

- 窗口添加全链路（`setView` → `IWindowSession` → `Session.addToDisplayAsUser` → `addWindow`）：`wms/02_window_add`。
- `WindowContainer` 树、`WindowToken`、`WindowState`、`DisplayArea` 与 Z 序：`wms/03_window_hierarchy`。
- Display 添加与 `DisplayContent`：`wms/04_display_content`。
- 输入焦点与 InputChannel：`wms/06_input_focus`。
- 图层属性提交与 SF 合成：`sf/02_display_pipeline`。
- AMS 启动与 `Lifecycle` 对比：`ams/01_launch`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读懂 WMS 启动」变成「讲得出」：先用 ZPD 判断缺哪块脚手架，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮扛同事追问、第 3 轮讲给面试官并迁移到「服务启动」类新场景。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 Android 有 SystemServer 拉起系统服务；知道 WMS 管窗口、SurfaceFlinger 管合成 | 不看本文能说出「系统服务一般在 SystemServer 里启动并被 ServiceManager 注册」 | 答不出先补 `ams/01_launch` 的服务启动阶段 |
| 最近发展区（借力可学会） | `startOtherServices` 六步调用点、`main` 双重载与 `runWithScissors`、私有构造里的 `installLock` 与共享 `mGlobalLock`、`onInitReady` 的 `initPolicy`/Watchdog | 借助 2.1-2.5 代码锚点，能按行号复述「构造 → 注册 → 回填 AMS → 收尾」并说出线程切换 | 先看 2.1 → 关文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | `Android.bp` CPU boost 具体参数、Watchdog 超时阈值、Binder 驱动内部 handle 映射、`mWmsExt` 厂商扩展内部实现 | 知道属于构建/驱动/厂商扩展边界即可，不要求改 | 读第 6 章边界说明；后续看 `wms/16_debugging` 调试手册 |

**先行组织者（读前 30 秒）**：把 WMS 想成一家「后厨」——SystemServer 是店长，先把食材（IMS/DMS/PMS）备齐，再把厨师（WMS）叫进专属灶台间（DisplayThread）关起门造好，挂上招牌（`addService`），再让收银台（AMS）认人（`setWindowManager`），最后开灶前统一培训（`onInitReady` 的 `initPolicy`）。

**本专题 3 个代码锚点（记住这 3 处，启动主链就散不了）**：
1. `SystemServer.java` 行 1642 的 `WindowManagerService.main(...)` 与行 1644 的 `addService(Context.WINDOW_SERVICE, wm, ...)`：构造与对外可见的先后。
2. `WindowManagerService.java` 行 1189 的 `DisplayThread.getHandler().runWithScissors(...)`：同步投递到 DisplayThread。
3. `WindowManagerService.java` 行 1219 的 `mGlobalLock = atm.getGlobalLock()` 与行 1430 的 `initPolicy()`：共锁与收尾。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `Binder`、`LocalServices`、`Watchdog` 这些词，讲清「WMS 怎么被造出来、什么时候算能干活」。

**我的 30 秒人话版**：
> 开机时有个总管（SystemServer），它按顺序先把管输入、管屏幕、管安装包的几个部门开好。轮到窗口部门（WMS），它把窗口部门的负责人叫进一间固定的办公室（DisplayThread）当场成立，成立完立刻在服务大厅挂号（`addService`），再告诉已经上班的考勤部门（AMS）「窗口负责人是这位」。最后等领导回来，才把具体工作守则（`PhoneWindowManager`）念完（`onInitReady`），并挂到督察（Watchdog）名下。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「为什么非要关进固定办公室」 | `main` 行 1189 `runWithScissors` 把构造投到 DisplayThread（2.2 节） | WMS 状态默认在 DisplayThread 访问，构造也在该线程可避免后续跨线程竞争，且同步等待保证返回即构造完成 |
| 「先挂号再念工作守则」为什么 | SystemServer 行 1644 `addService` 早于行 1655 `onInitReady`；`mPolicy` 构造里只是赋值（行 1259） | `mPolicy.init` 依赖 AMS 回填（行 1651）和 UiThread 上下文（行 1200），只能放到收尾阶段 |
| 「一把大锁」是谁的 | `mGlobalLock = atm.getGlobalLock()` 行 1219；ATMS 行 374 创建 | 锁归 ATMS，WMS 与 SystemServer（行 1168）都只是借同一把，用来串行化 Activity/Task 与窗口操作 |

**本轮过关标准**：合上文档，能用「总管 → 固定办公室 → 大厅挂号 → 通知考勤 → 念守则」讲清六步顺序，并说出「为什么 `addService` 在 `onInitReady` 之前」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 4 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`main` 为什么有两个重载？直接用十参不行吗？
   - **答**：六参（行 1169）是生产入口，内部补四个默认工厂（行 1173-1174）；十参（行 1182）带 `@VisibleForTesting`，用于替换工厂 stub native 调用。
   - **源码证据**：`WindowManagerService.java` 行 1169-1194 与注释行 1177-1180。
2. **追问**：`runWithScissors` 里为什么要用 `new WindowManagerService[1]`？
   - **答**：lambda 要求捕获变量 effectively final，局部变量不能在 lambda 里赋值，单元素数组是写回结果的固定技巧（行 1188）。
   - **源码证据**：第 2.2 节、Q3 追问。
3. **追问**：构造里为什么依赖顺序不能乱？AMS 和 WMS 互相依赖怎么解？
   - **答**：`LocalServices.getService` 拿不到返回 null，所以 DMS 行 1237、PMS 行 1273 必须先于 WMS；AMS 先于 WMS，WMS 起来后由 SystemServer 行 1651 `setWindowManager(wm)` 回填。
   - **源码证据**：行 1251、行 1313-1325 与 2.4 依赖表。
4. **追问**：`installLock`（行 1218）和 `mGlobalLock` 是一回事吗？
   - **答**：不是。`installLock(this, INDEX_WINDOW)` 是 `LockGuard` 死锁检测登记，不是业务锁；`mGlobalLock` 才是与 ATMS 共用的业务锁。
   - **源码证据**：第 2.3 节、Q2 追问。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「WMS 像 AMS 一样走 `SystemService` 生命周期」→ 错。WMS 是静态 `main` 工厂 + 私有构造 + 手动 `addService`，没有 `Lifecycle`/`onBootPhase`（8.1 节）。
- **反例 2**：「构造完就完全可用」→ 错。`mPolicy.init` 在 `onInitReady` 里切 UiThread 才执行（行 1197、1201），且依赖 AMS 回填（行 1651）。
- **反例 3**：「`WindowManagerGlobalLock` 是空类所以没用」→ 错。空类提供 `synchronized` 的唯一身份，并为 `Android.bp` 的 CPU boost 提供具名类型（行 4-6、行 8）。
- **反例 4**：「`addService` 在 `onInitReady` 之后」→ 顺序相反（行 1644 → 1655），中间靠 SystemServer 串行执行避免竞态。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「SystemServer 启动 WMS」，说不出 DisplayThread 与 `runWithScissors`（行 1189）→ 回看 2.2、Q7。
2. 把 `installLock` 与 `mGlobalLock` 说混，或说出 WMS 自己 new 锁 → 回看 2.3、2.6、Q2、Q6。
3. 解释不了 `onInitReady` 为何不能并进构造函数 → 回看 2.5、Q5。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用三句话 + 一张手绘板书讲清启动链，并能迁移到「其他系统服务怎么起」的问题。

**三句话压缩版**：
1. **是什么**：WMS 是 `system_server` 里由 `main` 工厂在 DisplayThread 上同步构造、注册为 `WINDOW_SERVICE` 的 Binder 服务，与 ATMS 共用 `WindowManagerGlobalLock`。
2. **怎么走**：SystemServer 行 1641 过 Sensor 闸门 → 行 1642 `main`（六参补工厂行 1173 → 十参 `runWithScissors` 行 1189 → 构造行 1218-1261）→ 行 1644 注册 → 行 1651 回填 AMS → 行 1655 `onInitReady`（`initPolicy` 行 1430、Watchdog 行 1433）。
3. **为什么/边界**：在正确线程构造、延后策略初始化、共享全局锁消除跨锁死锁；厂商扩展（行 1222、1437-1445）会改变行号但不改主语义。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部画 SystemServer 时间轴：1641（Sensor）→ 1642（main）→ 1644（addService）→ 1651（setWindowManager）→ 1655（onInitReady）。
- 在 1642 旁向下拉一条线到 DisplayThread 框，写「runWithScissors 1189 → 构造 1190 → installLock 1218 / getGlobalLock 1219 / new RootWindowContainer 1261」。
- 在 1655 旁再拉一条线到 UiThread，写「initPolicy 1430 → mPolicy.init 1201」。
- 右侧把 ATMS 画成锁的所有者，连线到 WMS 的 `mGlobalLock`（1219）与 SystemServer（1168）。

**迁移题（换场景仍用同一框架）**：
- 问题：如果让你排查「WMS 启动后窗口服务已注册，但策略相关行为异常」，该从哪几步下手？
- 参考思路：先确认构造与注册是否完成（`service list | grep window`、`dumpsys window`、日志 `StartWindowManagerService`），再看 `onInitReady` 的 `initPolicy` 是否切到 UiThread 并执行 `mPolicy.init`（行 1197/1201），最后检查 AMS 回填（行 1651）与厂商 `mWmsExt` 分支（行 1437-1445）是否耗时或失败。
- **参考思路的正确性提示**：具体故障需以实测日志与 dumpsys 为准，本文行号只对应本基线。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，按行号说出从 `PHASE_WAIT_FOR_SENSOR_SERVICE`（行 1641）到 `onInitReady`（行 1655）的六步与三个线程。
2. 解释 `mGlobalLock` 的创建者与借用者，并区分 `installLock` 的作用。
3. 给定「WMS 构造卡死」现象，用两次 `runWithScissors`、DisplayThread/UiThread 与 Watchdog（行 1433）给出排查顺序。

**回到原文补课路径**：
- 调用点与六步：回看 2.1、第 3 章 3.1。
- 工厂/构造/依赖：回看 2.2-2.4、第 4 章 Q1/Q3/Q4。
- 收尾与全局锁：回看 2.5-2.6、Q2/Q5/Q6。
- 边界与调试：回看第 6、8 章；衔接 `wms/02_window_add`、`wms/04_display_content`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
