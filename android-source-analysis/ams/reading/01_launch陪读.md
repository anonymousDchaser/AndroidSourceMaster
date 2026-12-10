# AMS 启动流程 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/01_launch/AMS启动流程.md`](../01_launch/AMS启动流程.md)（原理、面试答案、模块关系都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 `system_server` 是 Zygote fork 的第一个子进程；了解 Binder 服务的基本注册/获取；理解 `SystemService` 生命周期回调（onStart / onBootPhase）的概念。不需要预先掌握 AMS 内部实现。
> **预计时长**：2-3 小时（Stage 1 约 30 分钟，Stage 2-5 各 30-45 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。本文所有行号均为在该基线上真实 Grep/Read 核实的结果；与专题正文个别行号相差 1 行时**以本文为准**（已在卡点清单说明）。

**关键行号速查表**（读码时贴在旁边，防止迷路）：

| 时间点 | 调用方 / 实现方 | 核实行号 |
|---|---|---|
| 准备 | `SystemServer.main` / `run` | 664 / 777 |
| 三段式 | `startBootstrapServices` / `startCoreServices` / `startOtherServices` | 1092 / 975 / 978 |
| 先起 ATMS | `SystemServer` | 1162-1163 |
| 后起 AMS | `Lifecycle.startService` | 1164-1165 |
| 适配器 | `AMS.Lifecycle` / `sAtm` / `onStart` / `onBootPhase` | 2111 / 2113 / 2127 / 2132 |
| 装配 | `AMS` 构造函数 | 2400-2510 |
| 内部通道 | `LocalServices.addService(ActivityManagerInternal...)` | 2544 |
| Binder 通道 | `ServiceManager.addService("activity", this)` | 1887 |
| 就绪 | `systemReady` / `mSystemReady` / `mProcessesReady` | 8219 / 8251 / 8290 |
| 启动 Home | `startHomeOnAllDisplays`（受 config 门控） | 8324 / 8327 |

---

## Stage 1：先鸟瞰——AMS 只是 SystemServer 启动的众多服务之一

**打开**：`源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 **664-1005**（`main` 664、`run` 777、`prepareMainLooper` 881、`createSystemContext` 903、`new SystemServiceManager` 913、三段式调用 972/975/978、`Looper.loop` 1004）。

**先看什么（带着问题）**：只看方法调用，跳过所有 `if`/`try` 分支。问自己：AMS 是在哪一段被启动的？`Looper.loop()` 之后还会回到这里吗？

**答案要点（读完核对）**：
1. 启动顺序是 `startBootstrapServices(t)`（行 972）→ `startCoreServices(t)`（行 975）→ `startOtherServices(t)`（行 978），最后 `Looper.loop()`（行 1004）进入消息循环，永不返回。
2. 准备工作三件事：`Looper.prepareMainLooper()`（行 881）→ `createSystemContext()`（行 903）→ `new SystemServiceManager(mSystemContext)`（行 913）。
3. AMS 在**第一段** `startBootstrapServices`（方法定义在行 1092）中启动，因为几乎所有后续服务都依赖它；WMS 要到 `startOtherServices`（行 1651 `mActivityManagerService.setWindowManager(wm)`）才起来。

**自测问题**：为什么说「AMS 启动」不是一个函数，而是四个时间点？（提示：继续看 Stage 2-5，分别由 SystemServer 在不同阶段调用。）

---

## Stage 2：ATMS 先、AMS 后——本版本架构最关键的一页纸

**打开**：`源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 **1159-1170**；接着打开 `源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 **2111-2151**（`Lifecycle` 全类）。

**先看什么（带着问题）**：为什么先起 ATMS 再把 `atm` 传给 AMS？`Lifecycle` 为什么要用一个 static 字段中转？`SystemServiceManager` 只能反射调用哪个构造函数？

**答案要点（读完核对）**：
1. SystemServer 行 1162-1163 `startService(ActivityTaskManagerService.Lifecycle.class).getService()` 先拿到 `atm`；行 1164-1165 再调 `ActivityManagerService.Lifecycle.startService(mSystemServiceManager, atm)`；行 1166-1167 补塞 `SystemServiceManager` 和 `Installer`；行 1168 `mWindowManagerGlobalLock = atm.getGlobalLock()`——ATMS 与 WMS 共用一把全局锁。
2. `Lifecycle extends SystemService`（AMS 行 2111），持 static 字段 `sAtm`（行 2113）。静态入口 `startService` 先 `sAtm = atm`（行 2122），再让 `SystemServiceManager` 反射构造 `Lifecycle`，构造函数（行 2117）从 `sAtm` 取值 `new ActivityManagerService(context, sAtm)`。
3. 之所以绕这一圈，是因为 `SystemServiceManager.startService` 通过反射调用 `SystemService(Context)` 单参构造，没法传额外参数。
4. `onStart()`（行 2127）调 `mService.start()`；`onBootPhase(int phase)`（行 2132）把阶段写进 `mBootPhase`，并在 500 相位调 `BatteryStats.systemServicesReady()` / `ActiveServices.systemServicesReady()`，550 相位调 `startBroadcastObservers()`（行 2138），600 相位调 `mPackageWatchdog.onPackagesReady()`（行 2140）。

**自测问题**：
- 把 SystemServer 行 1162 和 1164 调换会发生什么？（答：AMS 构造时行 2503 拿 `ActivityTaskManagerInternal` 得到 null，后续 Activity 调用全部 NPE。）
- 为什么旧博客里说的 `ActivityStack` 在这里找不到？（答：栈管理已迁到 `com.android.server.wm` 包，`am/` 下无此类；下一专题展开。）

---

## Stage 3：构造方法——AMS 是一张「子系统装配清单」

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 **2400-2510**（构造函数 `(Context systemContext, ActivityTaskManagerService atm)`）。

**先看什么（带着问题）**：AMS 本体到底干不干活？它创建了哪些子系统对象？哪两处是「拿别人的句柄」而不是 new 自己的东西？

**答案要点（读完核对）**：
1. 职责被拆成独立对象：`mProcessList`（行 2426）、`mOomAdjuster`（行 2431）、前后台广播队列 `mFgBroadcastQueue`/`mBgBroadcastQueue`（行 2451/2453）、`mServices = new ActiveServices(this)`（行 2464）、`mCpHelper`（行 2465）、`mUserController`（行 2488）。**AMS 是协调者，不是干活的人**。
2. 行 2503 `mAtmInternal = LocalServices.getService(ActivityTaskManagerInternal.class)` —— 这是 AMS 委托 Activity 管理的核心句柄，由 ATMS 在 `ActivityTaskManagerService.java` 行 1160 注册。
3. 健壮性收尾：行 2508 `Watchdog.getInstance().addMonitor(this)`、行 2509 `addThread(mHandler)`。
4. 构造方法**只创建线程和对象，不触发任何业务逻辑**；真正干活要等 `start()` 与 `systemReady()`。

**自测问题**：AMS 构造函数签名第二个参数是什么？为什么它必须先被创建？（答：`ActivityTaskManagerService atm`；见 Stage 2 答案要点 1。）

---

## Stage 4：两条发布通道——`start()` 与 `setSystemProcess()`

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 **2539-2550**（`private void start()`）；
- 同文件 行 **1885-1921**（`setSystemProcess()`）；
- `源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 **1327**（调用点）。

**先看什么（带着问题）**：为什么 `start()` 里不注册 AMS 本体？`ServiceManager.addService("activity", this)` 和 `LocalServices.addService(ActivityManagerInternal.class, mInternal)` 分别给谁用？

**答案要点（读完核对）**：
1. `start()`（行 2539）：行 2540 附近 publish `BatteryStats`/`AppOps`/`ProcessStats` 等子服务；行 2544 `LocalServices.addService(ActivityManagerInternal.class, mInternal)`——**同进程**通道；行 2547 回调 `mActivityTaskManager.onActivityManagerInternalAdded()` 解决 AMS↔ATMS 双向依赖（ATMS 起得早，拿不到 AMS 的内部接口，此时被通知再去取）。
2. `setSystemProcess()`（SystemServer 行 1327 调用）：行 1887 `ServiceManager.addService(Context.ACTIVITY_SERVICE, this, ...)`——AMS 本体作为 `"activity"` Binder 服务正式上线，供**跨进程 App** 使用；行 1908 为 `system_server` 自己创建 `ProcessRecord`（标记 persistent、`SYSTEM_ADJ`）。
3. 分开的原因：注册 Binder 需要 PKMS 查询 `android` 包的 `ApplicationInfo`（SystemServer 行 1273 `PackageManagerService.main` 在前），而 `start()` 在构造完立刻执行，那时 PKMS 尚未就绪。
4. 行 1900 `mAnrManager.AddAnrManagerService()`、行 1902 `mAmsExt.addDuraSpeedService()`、行 1930 `CtaManagerFactory...addAutoBootService(...)` 是本基线厂商定制钩子，首次阅读可跳过。

**自测问题**：`service list | grep activity` 能看到服务，是哪一行代码生效的结果？App 侧 `ActivityManager.getService()` 拿到的代理又对应哪一行？（答：行 1887；行 1887 注册的 `"activity"` 服务。）

---

## Stage 5：收尾——`systemReady()` 与第一个应用进程

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 **8219-8345**（重点跳看 8245-8251、8290、8324-8327、8344）；调用点在 `SystemServer.java` 行 **2883**。

**先看什么（带着问题）**：`mSystemReady` 和 `mProcessesReady` 为什么要两个标志？Launcher 为什么不能更早启动？Home 启动是否无条件？

**答案要点（读完核对）**：
1. 三段式：行 8245 `mActivityTaskManager.onSystemReady()`、行 8247 `mUserController.onSystemReady()`、行 8249 `mProcessList.onSystemReady()`、行 8250 `mAppRestrictionController.onSystemReady()`，最后行 8251 `mSystemReady = true`。
2. 清理升级残留进程后，行 8290 `mProcessesReady = true`——此后才允许创建应用进程。
3. 行 8324 读 `config_startHomeFirstOnBoot`，命中才执行行 8327 `mAtmInternal.startHomeOnAllDisplays(mUserController.getCurrentUserId(), "systemReady")`。**Home 启动受 config 门控，不是无条件**。
4. 行 8344 `goingCallback.run()` 回调 SystemServer 继续后续流程。
5. 顺序不可颠倒：8290 必须早于 8327，否则进程创建会被拒绝。

**自测问题**：为什么 `mSystemReady`（行 8251）≠ `mProcessesReady`（行 8290）？（答：中间隔着升级残留进程清理，AMS 就绪不等于可以创建进程。）第一个真正被 fork 的应用进程是谁触发的？（答：行 8327 启动 Home，ATMS 发现进程不存在再请求 AMS 建进程。）

---

## Stage 6：动手验证——把源码和运行时对上号

**打开**：不需要新源码文件；用 `adb` 观察 Stage 2/4/5 的落点。

**先看什么（带着问题）**：`setSystemProcess` 创建的 `ProcessRecord` 在 dump 里长什么样？四个时间点分别在日志里留下什么痕迹？

**答案要点（读完核对）**：
```bash
adb shell service list | grep -w activity        # 对应 AMS 行 1887
adb shell dumpsys activity processes | grep -iA3 "ProcessRecord.*system"  # 对应行 1908
adb shell dumpsys activity activities             # 看 Launcher 是否作为首个 Activity 存在
adb logcat -d | grep -iE "SystemServerTiming|System now ready|Boot completed"
adb shell getprop sys.boot_completed
```
观察重点：`dumpsys activity processes` 里 system 进程那条应带 persistent 与 `SYSTEM_ADJ` 标志，正是行 1908-1921 的产物。

**自测问题**：`dumpsys activity processes` 里看不到 system 进程的 `ProcessRecord`，最可能是哪一步没走到？（答：`setSystemProcess()`，即 SystemServer 行 1327 未执行或行 1908 抛异常。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **行号 1 行偏移**：专题正文按「方法名所在行」给出 1884/2399/2502/2538/8218/8289 等，本文 Grep 核实的实现行分别是 **1885/2400/2503/2539/8219/8290**；`startHomeOnAllDisplays` 专题第 6 章写 8326，实际核实为 **8327**。以本文为准，不要因对不上而怀疑读错文件。
2. **AMS 已不管理 Activity 栈**：`am/` 目录下**不存在** `ActivityRecord.java`/`ActivityStack.java`/`TaskRecord.java`，都已迁到 `com.android.server.wm`。按老博客找类必然落空。
3. **`start()` 不注册 AMS 本体**：这是最反直觉的一点；注册推迟到 `setSystemProcess()`，原因是 PKMS 依赖。
4. **Home 启动有 config 门控**：行 8324 的 `config_startHomeFirstOnBoot` 包裹了行 8327，本基线不是无条件启动。
5. **厂商定制穿插在主流程**：`setSystemProcess` 内行 1900/1902/1930 三处 OEM 钩子（ANRManager / DuraSpeed / CtaManager），会让你和社区 AOSP 文章的行号对不上，但不改变主启动语义。
6. **开机动画退出不在 AMS**：本基线由 `wm` 包 `ActivityRecord.onWindowsDrawn` 处理（专题第 8.3 节已核实），AMS 只负责把 Home 拉起。
7. **两个 Watchdog 动作别混**：`Watchdog.start()` 由 SystemServer 早期调用（行 1099 附近），`watchdog.init()` 在行 1336（AMS 注册成系统进程之后），AMS 自己只调 `addMonitor`/`addThread`（行 2508/2509）。

---

## 通关标准

- 能用自己的话讲出主链：**SystemServer 三段式 → ATMS 先起 → Lifecycle 构造 AMS → start 发布内部服务 → setSystemProcess 注册 Binder → systemReady 通知子系统并启动 Home**。
- 能在源码里指出关键分支：ATMS/AMS 顺序（SystemServer 行 1162-1165）、`sAtm` 中转（AMS 行 2113/2122）、两条发布通道（行 2544 vs 行 1887）、Home config 门控（行 8324）。
- 能回答本文全部自测问题，尤其是「两个 Ready 标志的区别」和「为什么 `start()` 不注册本体」。
- 能独立完成 Stage 6 的 adb 验证，并说明 dump 里 system 进程那条的源码出处。

---

## 回到专题

读完之后回到 [`AMS启动流程.md`](../01_launch/AMS启动流程.md) 对应章节，把路线串成原理：

- 第 1 章「功能说明与设计理念」——核对四个时间点的设计动机。
- 第 2 章「核心代码剖析」2.1-2.6——逐段对照本文 Stage 2-5 的代码。
- 第 3 章「执行流程」——用时序图复核你脑中的调用顺序，注意 boot phase 状态图。
- 第 4 章「大厂面试题 Top 10」——重点看 Q1/Q2/Q5/Q6/Q10，检验能否用源码行号作答。
- 第 6 章「边界说明」——确认 Zygote/Binder/Watchdog 的职责边界。
- 第 7 章「模块关系图」与第 8 章「教学专家补充」——回看版本差异（8.3）与厂商定制（8.3 末段），它们解释了行号为何与网文不同。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
