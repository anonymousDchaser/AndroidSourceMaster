# WMS 启动流程 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/01_launch/WMS启动流程与体系结构.md`](../01_launch/WMS启动流程与体系结构.md)（原理、面试答案、模块关系在专题里；本文只回答「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 `SystemServer` 是 `system_server` 进程的引导器；了解 `ServiceManager.addService` 与 `LocalServices` 的区别；知道 `Handler.runWithScissors` 是「投递到目标线程并同步等待」；不需要预先读过 WMS 其它专题。
> **预计时长**：2.5-3 小时（Stage 1 约 25 分钟，Stage 2-4 各 35 分钟，Stage 5 约 30 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。本文所有行号均由作者在本基线用 `grep -n` / `sed -n` 亲自核实，方法与专题正文有 1 行左右差异时以本文为准。

**关键行号速查表**（读码时贴在旁边）：

| 环节 | 类 / 方法 | 核实行号 |
|---|---|---|
| 引导入口 | `SystemServer.main` / `run` / `Looper.loop` | 664 / 777 / 1004 |
| 三段式 | `startBootstrapServices` / `startCoreServices` / `startOtherServices` | 1092 / 1387 / 1455 |
| WMS 启动块 | `StartWindowManagerService` 到 DMS 通知 | 1639-1681 |
| 工厂入口 | `WMS.main` 六参 / 十参 | 1169 / 1182 |
| 同步构造 | `DisplayThread...runWithScissors` | 1189-1192 |
| 构造关键行 | `installLock` / `mGlobalLock` / `mRoot` | 1218 / 1219 / 1261 |
| 依赖装配 | IMS / DMS / AMS / AMSInternal / PMSInternal | 1250 / 1251 / 1313 / 1314 / 1325 |
| 内部发布 | `LocalServices.addService(WindowManagerInternal...)` | 1391 |
| 收尾 | `onInitReady` / `initPolicy` / `addMonitor` | 1429 / 1430 / 1433 |
| 全局锁来源 | ATMS 创建 / 暴露 | 374 / 962 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant DMS as DisplayManagerService
    participant PMS as PackageManagerService
    participant IMS as InputManagerService
    participant WMS as WindowManagerService
    participant ATMS as ActivityTaskManagerService
    SS->>SS: main 行 664 到 run 行 777
    SS->>SS: startBootstrapServices 行 1092
    SS->>DMS: DMS 就绪 行 1237
    SS->>PMS: PMS 就绪 行 1273
    SS->>SS: startCoreServices 行 1387
    SS->>SS: startOtherServices 行 1455
    SS->>IMS: IMS 就绪 行 1626
    SS->>SS: traceBegin StartWindowManagerService 行 1639
    SS->>SS: 推进 PHASE_WAIT_FOR_SENSOR_SERVICE 行 1641
    SS->>WMS: WindowManagerService.main 行 1642
    WMS-->>SS: 返回已构造完成的 wm
    SS->>SS: 注册 WINDOW_SERVICE 行 1644 与 INPUT_SERVICE 行 1646
    SS->>ATMS: setWindowManager wm 行 1651
    SS->>WMS: onInitReady 行 1655
    SS->>IMS: setWindowManagerCallbacks 行 1675
    SS->>IMS: start 行 1676
    SS->>DMS: windowManagerAndInputReady 行 1681
    SS->>SS: Looper.loop 行 1004 永不返回
    Note over SS,ATMS: Stage 6 用 adb service list 与 dumpsys window displays 验证落点
```

**看图要点**：三段式服务启动分段决定了 WMS 只能落在 `startOtherServices`；`main` 内部还会把构造同步投递到 DisplayThread；注册早于 `onInitReady`，最后由 IMS 启动与 DMS 通知收尾。

---

## Stage 1：先定位——WMS 只是 `startOtherServices` 里的一段

**打开**：
- `源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 **664-1005**（只跳读 `main` 664、`run` 777、`Looper.loop` 1004）；
- 同文件 行 **1092、1387、1455**（三个 `startXxxServices` 方法声明）；
- 同文件 行 **1639-1681**（WMS 启动整段）。

**先看什么（带着问题）**：
1. `main` 之后系统服务的启动被切成几段？WMS 落在哪一段？
2. `Looper.loop()`（行 1004）之后，`run()` 里后面的代码还会执行吗？
3. WMS 的创建（行 1642）与注册（行 1644）、回填 AMS（行 1651）、`onInitReady`（行 1655）四件事的先后顺序是什么？
4. 这段代码之前，DMS、PMS、IMS 分别在哪一行已经就绪？

**答案要点（读完核对）**：
1. 三段式：`startBootstrapServices`（行 1092）→ `startCoreServices`（行 1387）→ `startOtherServices`（行 1455），最后 `Looper.loop()`（行 1004）永不返回。WMS 在第三段。
2. 行 1639 `t.traceBegin("StartWindowManagerService")`；行 1641 先推进 `PHASE_WAIT_FOR_SENSOR_SERVICE`（注释在 1640：「WMS needs sensor service ready」）；行 1642-1643 调 `WindowManagerService.main(context, inputManager, !mFirstBoot, mOnlyCore, new PhoneWindowManager(), mActivityManagerService.mActivityTaskManager)`。
3. 顺序不可换：行 1644 注册 `Context.WINDOW_SERVICE`、行 1646 注册 `Context.INPUT_SERVICE`，然后行 1651 `mActivityManagerService.setWindowManager(wm)`，最后行 1655 `wm.onInitReady()`。
4. 前置：DMS 行 1237、PMS 行 1273、IMS 行 1626。这三者都早于 1639，是 WMS 构造能拿到内部接口的硬前提。
5. 收尾：行 1675 `inputManager.setWindowManagerCallbacks(wm.getInputManagerCallback())`、行 1676 `inputManager.start()`、行 1681 `mDisplayManagerService.windowManagerAndInputReady()`。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant DMS as DisplayManagerService
    participant PMS as PackageManagerService
    participant IMS as InputManagerService
    participant WMS as WindowManagerService
    participant ATMS as ActivityTaskManagerService
    SS->>SS: startBootstrapServices 行 1092
    SS->>DMS: DMS 就绪 行 1237
    SS->>PMS: PMS 就绪 行 1273
    SS->>SS: startCoreServices 行 1387
    SS->>SS: startOtherServices 行 1455
    SS->>IMS: IMS 就绪 行 1626
    SS->>SS: traceBegin StartWindowManagerService 行 1639
    SS->>SS: 推进 PHASE_WAIT_FOR_SENSOR_SERVICE 行 1641
    SS->>WMS: WindowManagerService.main 行 1642
    WMS-->>SS: 返回 wm
    SS->>SS: 注册 WINDOW_SERVICE 行 1644 与 INPUT_SERVICE 行 1646
    SS->>ATMS: setWindowManager wm 行 1651
    SS->>WMS: onInitReady 行 1655
    SS->>IMS: setWindowManagerCallbacks 行 1675
    SS->>IMS: start 行 1676
    SS->>DMS: windowManagerAndInputReady 行 1681
```

**看图要点**：WMS 启动四件事的先后顺序不可换——创建、注册、回填 AMS、`onInitReady`，而 DMS/PMS/IMS 都在这段之前就已经就绪。

**自测问题**：
1. 只看 `traceBegin` 名字，能把 WMS 启动拆成几个阶段？（答：Start / SetWindowManagerService / WindowManagerServiceOnInitReady 三段，加上前后 IMS 与 DMS。）
2. WMS 为什么不能放进 `startBootstrapServices`？（答：它的构造直接取 DMS/PMS/ATMS 的内部接口，这几个服务此时还不存在。）

---

## Stage 2：两个 `main`——WMS 不是 `new` 出来的，是被「同步投递」造出来的

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1169-1194**。

**先看什么（带着问题）**：
1. 六参 `main`（行 1169）为什么只做转发？它补了哪四个默认实现？
2. 十参 `main`（行 1182）上的 `@VisibleForTesting` 注释说明了什么用途？
3. 行 1188 为什么用 `WindowManagerService[] wms = new WindowManagerService[1]` 这种单元素数组？
4. `runWithScissors(runnable, 0)` 的第二个参数 0 是什么语义？`main` 返回时构造完成了吗？

**答案要点（读完核对）**：
1. 六参入口（行 1169-1175）把 `DisplayWindowSettingsProvider`、`SurfaceControl.Transaction::new`、`Surface::new`、`SurfaceControl.Builder::new` 四个默认工厂补齐（行 1173-1174），再转十参重载。
2. 十参重载（行 1182-1187）前的注释（行 1177-1180）明确：允许调用方替换工厂，在测试中 stub 掉 native 调用。
3. 单元素数组是绕过 lambda「捕获变量必须 effectively final」的常用写法（行 1188）。
4. 行 1189-1192：`DisplayThread.getHandler().runWithScissors(..., 0)` 把 `new WindowManagerService(...)` 投递到 DisplayThread 并**同步等待**，`0` 表示不限时。因此行 1193 `return wms[0]` 返回的一定是已构造完成的实例。
5. 这意味着 WMS 的构造函数运行在 **DisplayThread**，不是 SystemServer 主线程。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant Six as WMS六参main
    participant Ten as WMS十参main
    participant DT as DisplayThread
    participant WMS as WindowManagerService
    SS->>Six: 六参 main 行 1169
    Six->>Six: 补四个默认工厂 行 1173-1174
    Six->>Ten: 转发十参重载 行 1182
    Ten->>Ten: new WindowManagerService 单元素数组 wms 行 1188
    Ten->>DT: DisplayThread.getHandler 行 1189
    DT->>DT: runWithScissors 延迟 0 同步阻塞
    DT->>WMS: new WindowManagerService 行 1191
    WMS-->>DT: 构造完成
    DT-->>Ten: 同步返回
    Ten-->>SS: 返回 wms 数组首元素 行 1193
    Note over DT,WMS: 构造函数运行在 DisplayThread 而非 SystemServer 主线程
```

**看图要点**：`main` 返回时构造函数已经同步完成，因为 `runWithScissors` 把构造投递到 DisplayThread 并阻塞等待，单元素数组只是给 lambda 一个可写槽位。

**自测问题**：
1. 把行 1189 的 `runWithScissors` 换成 `post`，会在哪个时刻炸？（答：行 1644 注册时 `wm` 可能还是 null，或者注册了一个未构造完的对象。）
2. 构造期间如果 DisplayThread 正忙，SystemServer 主线程会怎样？（答：阻塞等待，极端情况触发 Watchdog。）

---

## Stage 3：构造函数——一份「依赖装配清单」

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java`
- 行 **1212-1224**（构造开头：锁与模式）；
- 行 **1246-1262**（IMS/DMS/事务/策略/动画器/树根）；
- 行 **1310-1326**（AMS 与 PMS 内部接口）；
- 行 **1388-1396**（对内发布与策略 provider）。

**先看什么（带着问题）**：
1. 构造函数第一行 `installLock(this, INDEX_WINDOW)` 是加锁吗？
2. `mGlobalLock` 是 WMS 自己 `new` 的吗？
3. 哪些依赖走 `LocalServices.getService`，哪些是构造参数？
4. 构造阶段是否创建了 `DisplayContent` 或任何窗口？
5. 行 1391 发布给谁？行 1394 从资源读出来的东西是什么？

**答案要点（读完核对）**：
1. 行 1212 私有构造；行 1218 `installLock(this, INDEX_WINDOW)` 是 `LockGuard` 死锁检测登记，**不是业务锁**；行 1219 `mGlobalLock = atm.getGlobalLock()` 才是与 ATMS 共用的全局锁；行 1220 保存 `mAtmService`。
2. 行 1222 `mIsPc = mContext.getPackageManager().hasSystemFeature(FEATURE_PC)` 是本基线形态分支（PC 模式），不是所有 AOSP 都有。
3. 行 1250 `mInputManager = inputManager`（注释：Must be before createDisplayContentLocked）；行 1251 `mDisplayManagerInternal = LocalServices.getService(DisplayManagerInternal.class)`；行 1257 `mTransaction = mTransactionFactory.get()`；行 1259 `mPolicy = policy`；行 1260 `new WindowAnimator(this)`；行 1261 `mRoot = new RootWindowContainer(this)`。
4. 行 1313 `mActivityManager = ActivityManager.getService()` 是 Binder 代理；行 1314 `mAmInternal`、行 1325 `mPmInternal` 走 `LocalServices`（同进程直调，不走 Binder）。
5. 行 1391 `LocalServices.addService(WindowManagerInternal.class, new LocalService())` 把 WMS 的内部能力发布给同进程服务；行 1394-1395 `mDisplayAreaPolicyProvider = DisplayAreaPolicy.Provider.fromResources(...)` 读取层级策略（Z 序规则的来源）。
6. 构造只建「树根」`mRoot`，不建任何 `DisplayContent`，更不建窗口。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant Lock as LockGuard
    participant ATMS as ActivityTaskManagerService
    participant IMS as InputManagerService
    participant LS as LocalServices
    participant AMS as ActivityManager代理
    participant Root as RootWindowContainer
    WMS->>Lock: installLock this INDEX_WINDOW 行 1218
    WMS->>ATMS: getGlobalLock 行 1219
    ATMS-->>WMS: 返回 mGlobalLock
    WMS->>WMS: 保存 mAtmService 与 mIsPc 行 1220-1222
    WMS->>IMS: 保存 mInputManager 行 1250
    WMS->>LS: getService DisplayManagerInternal 行 1251
    LS-->>WMS: mDisplayManagerInternal
    WMS->>WMS: 取事务 行 1257 保存 mPolicy 行 1259
    WMS->>WMS: new WindowAnimator 行 1260
    WMS->>Root: new RootWindowContainer 行 1261
    WMS->>AMS: ActivityManager.getService 行 1313
    WMS->>LS: getService mAmInternal 行 1314 与 mPmInternal 行 1325
    WMS->>LS: addService WindowManagerInternal 行 1391
    WMS->>WMS: fromResources 读取 DisplayAreaPolicy Provider 行 1394-1395
    Note over WMS: 构造只建树根 mRoot 不建 DisplayContent 与窗口
```

**看图要点**：构造函数是一份依赖装配清单——先登记锁与借用全局锁，再取内部服务、建树根、发布 `WindowManagerInternal`，但只建根不建屏与窗口。

**自测问题**：
1. `LocalServices.getService` 拿不到会返回什么？为什么这决定了启动顺序不能乱？（答：返回 null；后续使用处直接 NPE。）
2. `mRoot` 创建后立刻有子节点吗？（答：没有，`DisplayContent` 要等 DMS 的 `onDisplayAdded`，见专题 04。）

---

## Stage 4：`onInitReady`——为什么构造完还不算「可用」

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1429-1446**（`onInitReady`）；
- 同文件 行 **1196-1204**（`initPolicy`）。

**先看什么（带着问题）**：
1. `onInitReady` 第一件事为什么是切到 UiThread？
2. `mPolicy.init(...)` 为什么不能放在构造函数里？
3. `Watchdog.addMonitor(this)` 监控的到底是什么？
4. 行 1437-1445 那两段 `mWmsExt` 代码属于主链路吗？

**答案要点（读完核对）**：
1. 行 1429 `onInitReady()`；行 1430 `initPolicy()`。
2. `initPolicy`（行 1196-1204）用 `UiThread.getHandler().runWithScissors`（行 1197）切线程；行 1200 `WindowManagerPolicyThread.set(Thread.currentThread(), Looper.myLooper())` 登记策略线程；行 1201 `mPolicy.init(mContext, this, this)` 才真正初始化 `PhoneWindowManager`。
3. 行 1433 `Watchdog.getInstance().addMonitor(this)`：WMS 实现 `Watchdog.Monitor`，Watchdog 周期性抢 `mGlobalLock`，超时即判定死锁。
4. 行 1434 `createWatermark()` 建水印图层；行 1435 `showEmulatorDisplayOverlayIfNeeded()`。
5. 行 1437-1440 的 App Resolution Tuner 与行 1442-1445 的 MSync 3.0 都是本基线 MTK/OEM 扩展，首次阅读可跳过，但会让行号与社区文章错位。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer主线程
    participant WMS as WindowManagerService
    participant Ui as UiThread
    participant Policy as PhoneWindowManager
    participant WD as Watchdog
    SS->>WMS: onInitReady 行 1429
    WMS->>WMS: initPolicy 行 1430
    WMS->>Ui: UiThread.getHandler 行 1197
    Ui->>Ui: runWithScissors 切线程
    Ui->>Ui: WindowManagerPolicyThread.set 行 1200
    Ui->>Policy: mPolicy.init 行 1201
    Policy-->>Ui: 初始化完成
    Ui-->>WMS: 同步返回
    WMS->>WD: addMonitor this 行 1433
    WMS->>WMS: createWatermark 行 1434
    WMS->>WMS: showEmulatorDisplayOverlayIfNeeded 行 1435
    Note over WMS: 行 1437-1445 的 OEM 扩展首次阅读可跳过
```

**看图要点**：`onInitReady` 先用 UiThread 的 `runWithScissors` 把 `mPolicy.init` 切到策略线程执行，再登记 Watchdog 与创建水印，构造完并不等于可用。

**自测问题**：
1. 两次 `runWithScissors`（1189 与 1197）分别把哪个动作放到哪个线程？（答：构造到 DisplayThread；`mPolicy.init` 到 UiThread。）
2. 如果在构造函数里调 `mPolicy.init` 会缺什么？（答：AMS 还没回填 WMS（行 1651），策略线程也未登记。）

---

## Stage 5：全局锁的三个引用——本版本最容易答错的一题

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityTaskManagerService.java` 行 **374**、行 **960-966**；
- `源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 **463**、行 **1168**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **597**、行 **1219**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerGlobalLock.java` 全文（1-9 行）。

**先看什么（带着问题）**：
1. 锁对象是谁 `new` 的？谁只是「借用」？
2. 一共有几处引用指向同一个对象？
3. `WindowManagerGlobalLock` 类体为空，为什么还要单独建文件？
4. 为什么不让 WMS 自己 `new Object()`？

**答案要点（读完核对）**：
1. 行 374 `final WindowManagerGlobalLock mGlobalLock = new WindowManagerGlobalLock();` —— 持有者是 ATMS；行 962 `public WindowManagerGlobalLock getGlobalLock()` 暴露。
2. 三处引用：ATMS（374）、SystemServer 字段 `mWindowManagerGlobalLock`（声明 463，赋值 1168）、WMS 字段（声明 597，赋值 1219）。
3. 锁文件行 8 `public class WindowManagerGlobalLock { }` 是空类；注释行 3-6 说明单独建类是为了让 `frameworks/base/services/core/Android.bp` 中 WM 临界区的 CPU boost 规则有具名类型可匹配。
4. 空的是状态，不空的是「身份」：`synchronized (mGlobalLock)` 需要一个全局唯一、不可伪造的对象；具名类型还便于代码检索与死锁诊断。
5. 共锁的动机：Activity/Task 与窗口在 `wm` 包内高度耦合，各用一把锁会产生嵌套加锁与死锁风险。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ATMS as ActivityTaskManagerService
    participant SS as SystemServer
    participant WMS as WindowManagerService
    participant Lock as WindowManagerGlobalLock
    ATMS->>Lock: new WindowManagerGlobalLock 行 374
    SS->>ATMS: getGlobalLock 行 962
    ATMS-->>SS: 返回同一锁对象
    SS->>SS: mWindowManagerGlobalLock 声明 行 463 赋值 行 1168
    SS->>WMS: 构造传 mActivityTaskManager
    WMS->>ATMS: getGlobalLock 行 1219
    ATMS-->>WMS: 返回同一锁对象
    WMS->>WMS: mGlobalLock 声明 行 597 赋值 行 1219
    Note over Lock: 空类行 8 让 CPU boost 规则有具名类型可匹配
    Note over ATMS,WMS: ATMS 与 WMS 共用一把锁 而不是各 new 一把
```

**看图要点**：锁对象由 ATMS 创建，SystemServer 与 WMS 只是借用同一实例，空类 `WindowManagerGlobalLock` 的存在是为了让 CPU boost 规则能匹配具名类型。

**自测问题**：
1. AMS 与 WMS 共用这把锁吗？（答：不。是 ATMS 与 WMS 共用。）
2. 只删掉 WMS 行 1219 会发生什么？（答：`mGlobalLock` 为 null，所有 `synchronized` 直接 NPE。）

---

## Stage 6：动手验证——把源码和运行时对上号

**打开**：不需要新源码；用 `adb` 验证 Stage 1-5 的落点。

**先看什么（带着问题）**：
1. `service list` 里能不能同时看到 `window` 与 `input`？分别对应哪一行注册？
2. `dumpsys window displays` 打印的 `DisplayArea`/`WindowToken` 名字，能否对上 `mRoot`？
3. 启动日志里的 `StartWindowManagerService` 打点出现在什么时候？

**答案要点（读完核对）**：
```bash
adb shell service list | grep -E "window|input"          # 对应 SystemServer 行 1644 / 1646
adb shell dumpsys window displays                        # 对应 mRoot（WMS 行 1261）与 DisplayContent（专题 04）
adb shell dumpsys window > wms.txt                       # WMS 顶层状态
adb shell cmd window --help                              # 对应 WMS 的 onShellCommand
adb logcat -d | grep -i "StartWindowManagerService"      # 对应 SystemServer 行 1639
adb logcat -d | grep -iE "WATCHDOG|watchdog"             # 对应 WMS 行 1433
```
1. `window` 服务的注册点是 SystemServer 行 1644，`input` 是行 1646。
2. `dumpsys window displays` 的输出结构就是 `mRoot` → `DisplayContent` → `DisplayArea` 的树，和专题 03/04 对得上。
3. 日志打点出现在 `startOtherServices` 中后段，说明启动顺序在 DMS/PMS/IMS 之后。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant adb as adb shell
    participant Svc as ServiceManager
    participant WMS as WindowManagerService
    participant Log as logcat
    adb->>Svc: service list grep window input
    Svc-->>adb: window 对应行 1644 input 对应行 1646
    adb->>WMS: dumpsys window displays
    WMS->>WMS: 从 mRoot 行 1261 遍历 DisplayContent
    WMS-->>adb: DisplayContent 与 DisplayArea 与 WindowToken 树
    adb->>WMS: dumpsys window 写入 wms.txt
    adb->>WMS: cmd window --help 走 onShellCommand
    adb->>Log: logcat grep StartWindowManagerService
    Log-->>adb: 打点对应 SystemServer 行 1639
    adb->>Log: logcat grep watchdog
    Log-->>adb: 对应 WMS 行 1433
```

**看图要点**：用 `service list` 验证注册行、用 `dumpsys window displays` 对上 `mRoot` 树、用 `logcat` 验证启动打点与 Watchdog 登记，把源码落点和运行时输出一一对应。

**自测问题**：
1. `dumpsys window` 能跑起来但 `service list` 没有 `window`，最可能是哪一步没走到？（答：行 1644 未执行或抛异常。）
2. 为什么 `dumpsys window` 不需要 App 权限也能看？（答：走 `cmd window`/shell 身份，`allowIsolated=false` 只限制隔离进程。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **方法声明行 vs 调用行**：`startOtherServices` 声明在行 **1455**，WMS 的调用块在行 **1639-1681**；专题里说「行 1639 起」指的是调用块，不要以为方法从 1639 开始。
2. **WMS 没有 `Lifecycle`**：它不走 `SystemService` 生命周期，没有 `onBootPhase`；模式是「静态 `main` 工厂 + 私有构造 + `ServiceManager.addService`」。
3. **注册早于初始化**：行 1644 注册，行 1655 才 `onInitReady`；对外可见 ≠ 策略就绪。
4. **锁不是 WMS 创建的**：ATMS 行 374 创建，WMS 行 1219 借用，SystemServer 行 1168 另存一份。
5. **`installLock` 不是业务锁**：它只是 `LockGuard` 死锁检测登记。
6. **构造跑在 DisplayThread**：`main` 返回前已经同步等待构造完成（行 1189-1192）。
7. **本基线厂商扩展**：行 1222 `mIsPc`；`onInitReady` 行 1437-1445 的 App Resolution Tuner / MSync；对照社区 AOSP 时行号会错位，不影响主链。
8. **`WindowState.attach` 也有 OEM 段**：行 1298-1307 的 MSync `mMaxFPS`，读专题 02/03 时先跳过。

---

## 通关标准

- 能用自己的话讲出主链：**SystemServer 三段式 → 行 1641 推进 Sensor 阶段 → 行 1642 `main` 在 DisplayThread 同步构造 → 行 1644 注册 `window` → 行 1651 回填 AMS → 行 1655 `onInitReady` → 行 1675-1681 启动 IMS 并通知 DMS**。
- 能在源码里指出关键分支：六参/十参 `main`（1169/1182）、`runWithScissors`（1189）、构造里的锁（1219）与树根（1261）、`initPolicy` 的线程切换（1197）、Watchdog（1433）。
- 能回答本文全部自测问题，尤其是「`main` 返回时构造是否完成」和「锁是谁创建的」。
- 能独立完成 Stage 6 的 adb 验证，并把 `dumpsys window displays` 的输出对上源码里的树根。

---

## 回到专题

读完后回到 [`WMS启动流程与体系结构.md`](../01_launch/WMS启动流程与体系结构.md) 对应章节，把路线串成原理：

- 第 1 章「功能说明与设计理念」——对照六个动作的总览图，确认「注册早于初始化」的设计动机。
- 第 2 章 2.1-2.6——按 Stage 1-5 的顺序逐段复核：调用点 → 工厂 → 构造 → 依赖 → `onInitReady` → 全局锁。
- 第 3 章「执行流程」——用时序图复核三个线程的切换点（SystemServer / DisplayThread / UiThread）。
- 第 4 章 Q1/Q2/Q3/Q6/Q7——检验能否不看书说出对应行号。
- 第 6 章「边界说明」——确认 SurfaceFlinger、Binder 驱动、Watchdog 的职责边界。
- 第 8 章 8.3「版本差异」——解释为什么本基线的行号与网文对不上。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
