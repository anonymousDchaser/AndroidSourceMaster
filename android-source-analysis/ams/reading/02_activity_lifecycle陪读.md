# Activity 生命周期管理 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/02_activity_lifecycle/Activity生命周期管理.md`](../02_activity_lifecycle/Activity生命周期管理.md)（原理、Top10 面试题、模块关系图都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 Activity 的 `onCreate/onStart/onResume/onPause/onStop/onDestroy` 回调；了解 Binder 跨进程调用与 Handler 消息机制。**不需要**预先了解 ClientTransaction。
> **预计时长**：3-4 小时（Stage 1 约 30 分钟，Stage 2-4 各 45 分钟，Stage 5 约 40 分钟，Stage 6 约 30 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。所有行号均为真实 Grep/Read 核实；本专题的 ATMS 相关行号与专题正文有偏移（ATMS 行 1232/4808 而非 1223/4760），**以本文为准**，原因见卡点清单。

**一句话坐标**：本版本 Activity 栈管理已完全迁出 AMS，落到 `com.android.server.wm` 包；服务端把一次切换打包成 **ClientTransaction** 下发，客户端 `TransactionExecutor` 用状态机补齐中间态。读码时心中始终画两条边界：**服务端/客户端**、**AMS/ATMS**。

**全景时序图**：
```mermaid
sequenceDiagram
    participant Act as Activity
    participant Inst as Instrumentation
    participant ATMS as ATMS
    participant AS as ActivityStarter
    participant Sup as ActivityTaskSupervisor
    participant CT as ClientTransaction
    participant TE as TransactionExecutor
    participant ACC as ActivityClientController
    Act->>Act: startActivityForResult 行5485
    Act->>Inst: execStartActivity 行5490
    Inst->>Inst: mActivityMonitors 拦截 行1773
    Inst->>ATMS: startActivity 跨进程 activity_task 行1801
    ATMS->>AS: startActivityAsUser Builder 行1232 / 行1252
    AS->>AS: execute 行648 resolveActivity 行669
    AS->>AS: startActivityUnchecked 行1637
    AS->>AS: startActivityInner 行1777 决策 launchMode
    AS->>Sup: 进入 startSpecificActivity
    alt wpc.hasThread 为真 行1045
        Sup->>Sup: realStartActivityLocked 行1047 热启动
    else 进程未 attach
        Sup->>ATMS: startProcessAsync 行1065 / 行4808
        ATMS-->>Sup: 进程 attach 后补发事务
    end
    Sup->>CT: obtain 行902 / addCallback LaunchActivityItem 行907
    Sup->>CT: setLifecycleStateRequest ResumeActivityItem 行926
    Sup->>TE: scheduleTransaction 行929
    TE->>TE: executeCallbacks 行95 / executeLifecycleState 行97
    TE->>Act: performLifecycleSequence 行205 onCreate onStart onResume
    Act-->>ACC: PauseActivityItem postExecute activityPaused 行64
    ACC->>Sup: 推进 resume B 行186
```
**看图要点**：客户端经 `Instrumentation.execStartActivity` 直连 ATMS（服务名 `activity_task`），服务端 `ActivityStarter` 三层递进完成决策后由 `ActivityTaskSupervisor.startSpecificActivity` 做冷热分流；冷热两路最终都汇聚到「一个 `ClientTransaction` 带回调项 `LaunchActivityItem` 与终态项 `ResumeActivityItem`」，客户端 `TransactionExecutor` 用状态机补齐中间态，`PauseActivityItem.postExecute` 回报 `activityPaused` 才允许推进下一个 Activity 的 resume。

---

## Stage 1：鸟瞰——先确认「谁管什么」并建立旧名→新名映射

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 **3184-3197**（`startActivity` 转发壳）；再用文件列表确认 `源码根目录\frameworks\base\services\core\java\com\android\server\wm\` 下的类名；打开 `源码根目录\frameworks\base\services\core\java\com\android\server\wm\TaskFragment.java` 行 **1118**（`resumeTopActivity`）、**1552**（`startPausing`）、**1593**（日志串）、`源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityRecord.java` 行 **420/432/436**。

**先看什么（带着问题）**：为什么在 `am/` 包里怎么也找不到 `ActivityStack`？`startPausingLocked` 这个名字真的存在吗？

**答案要点（读完核对）**：
1. `AMS.startActivity`（行 3184）的方法体只有一句 `return mActivityTaskManager.startActivity(...)`；真正的 Binder 服务端是 `ActivityTaskManagerService extends IActivityTaskManager.Stub`（`wm/ActivityTaskManagerService.java` 行 **306**）。
2. `am/` 下**不存在** `ActivityRecord.java`/`ActivityStack.java`/`TaskRecord.java`/`ActivityStackSupervisor.java`；wm 包下是 `ActivityTaskSupervisor.java` / `Task.java` + `TaskFragment.java` / `ActivityRecord.java`。
3. 映射：`ActivityStackSupervisor` → `ActivityTaskSupervisor`（`realStartActivityLocked` 在行 768，`startSpecificActivity` 在行 1039）；`ActivityStack.resumeTopActivityInnerLocked` → `TaskFragment.resumeTopActivity`（行 1118）；`startPausingLocked` → `TaskFragment.startPausing`（行 1552），旧名只残留在行 1593 的 `setState(PAUSING, "startPausingLocked")` 字符串里。
4. 超时常量都在服务端：行 420 `PAUSE_TIMEOUT = 500`、行 432 `STOP_TIMEOUT = 11 * 1000`、行 436 `DESTROY_TIMEOUT = 10 * 1000`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AMS as AMS
    participant ATMS as ATMS
    participant TF as TaskFragment
    participant Sup as ActivityTaskSupervisor
    participant AR as ActivityRecord
    AMS->>ATMS: startActivity 转发 行3184
    Note over AMS: 方法体只有一句转发
    ATMS->>ATMS: extends IActivityTaskManager.Stub 行306
    TF->>TF: resumeTopActivity 行1118 旧名 resumeTopActivityInnerLocked
    TF->>TF: startPausing 行1552 旧名 startPausingLocked
    TF->>TF: setState PAUSING 日志串 行1593
    Sup->>Sup: realStartActivityLocked 行768
    Sup->>Sup: startSpecificActivity 行1039
    AR->>AR: PAUSE_TIMEOUT 500 行420
    AR->>AR: STOP_TIMEOUT 11000 行432
    AR->>AR: DESTROY_TIMEOUT 10000 行436
```
**看图要点**：`am/` 包下已无 Activity 栈类，`AMS.startActivity`（行 3184）只是转发壳，核心方法都在 `wm` 包的 `TaskFragment` 与 `ActivityTaskSupervisor`，旧名只残留为行 1593 的日志串。

**自测问题**：`startPausingLocked` 在本版本还存在吗？（答：作为方法名不存在，只是 `TaskFragment.java` 行 1593 的 ProtoLog reason；方法名是 `startPausing`，行 1552。）

---

## Stage 2：客户端三跳——为什么 Hook Instrumentation 能拦截所有启动

**打开**：
- `源码根目录\frameworks\base\core\java\android\app\Activity.java` 行 **5485-5497**；
- `源码根目录\frameworks\base\core\java\android\app\Instrumentation.java` 行 **1765-1805**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityTaskManagerService.java` 行 **1232-1255**。

**先看什么（带着问题）**：`startActivity` 的所有重载最终汇聚到哪一行？`Instrumentation` 里的 `mActivityMonitors` 循环为什么是插件化的拦截点？Binder 连的是 `"activity"` 还是 `"activity_task"`？

**答案要点（读完核对）**：
1. 所有 `startActivity` 重载最终进 `startActivityForResult`（`Activity.java` 行 5485），它一定过 `mInstrumentation.execStartActivity`（行 5490）——这是纯 Java 层同进程调用，比替换 Binder 代理稳定，所以是 Hook 首选。
2. `Instrumentation.execStartActivity`（行 1765）先给 `mActivityMonitors` 一次拦截机会（行 1773），再 `intent.prepareToLeaveProcess(who)`（行 1800），最后行 1801 `ActivityTaskManager.getService().startActivity(...)` 跨进程；行 1805 `checkStartActivityResult` 把负数返回码翻译成异常。
3. 注意客户端**直连 ATMS**（服务名 `activity_task`），不是 AMS；AMS 行 3184 只是老接口兼容层。
4. ATMS 的 `startActivityAsUser`（行 1232）用 Builder 模式 `obtainStarter(intent, "startActivityAsUser")...execute()`（行 1252），一次启动一个 `ActivityStarter` 实例。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Act as Activity
    participant Inst as Instrumentation
    participant ATMS as ActivityTaskManagerService
    participant AS as ActivityStarter
    Act->>Act: startActivityForResult 行5485
    Act->>Inst: execStartActivity 行5490
    Inst->>Inst: mActivityMonitors 遍历 行1773
    alt 监控器拦截
        Inst-->>Act: 插件化 Hook 返回结果
    else 放行
        Inst->>Inst: intent.prepareToLeaveProcess 行1800
        Inst->>ATMS: ActivityTaskManager.getService startActivity 行1801
        ATMS->>ATMS: startActivityAsUser 行1232
        ATMS->>AS: obtainStarter execute 行1252
        AS-->>ATMS: 返回启动结果
        ATMS-->>Inst: 返回结果码
        Inst->>Inst: checkStartActivityResult 行1805
    end
```
**看图要点**：所有 `startActivity` 重载都汇聚到 `startActivityForResult`（行 5485），`execStartActivity`（行 1765）的 `mActivityMonitors` 循环是纯 Java 层唯一必经拦截点，之后客户端直连 `activity_task` 而不是 AMS。

**自测问题**：插件化框架为什么 Hook `Instrumentation` 而不是 AMS 的 Binder 代理？（答：行 5490 是唯一必经点，且同进程纯 Java 调用，稳定性高。）

---

## Stage 3：服务端决策中枢——ActivityStarter 的三层递进

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityStarter.java` 行 **648-702**（`execute`）、**1637-1673**（`startActivityUnchecked`）、**1777-1855 + 1935**（`startActivityInner`）；辅助看 `setInitialState` 行 2404、`computeLaunchingTaskFlags` 行 2564、`getReusableTask` 行 2683。

**先看什么（带着问题）**：哪一层做权限校验？哪一层算 launchMode 与任务复用？`newTask` 的判据是哪一行？

**答案要点（读完核对）**：
1. `execute`（行 648）只做埋点（行 660 `notifyActivityLaunching`，冷启动耗时起点）、`resolveActivity`（行 669，PMS 解析）、加 `mGlobalLock`，然后行 702 调 `executeRequest`（定义在行 848）。
2. `startActivityUnchecked`（行 1637，由行 1216 调用）不做业务决策：包一层 Shell 转场、行 1659 `deferWindowLayout()` / 行 1668 `continueWindowLayout()` 冻结/恢复 WM 布局防中间态闪烁，行 1661 转 `startActivityInner`。
3. `startActivityInner`（行 1777）才是决策中枢：`setInitialState`（行 1782）读 launchMode → `computeLaunchingTaskFlags`（行 1785，把 launchMode 折算成 Intent flag，如 singleTask 隐含 NEW_TASK）→ `getReusableTask`（行 1804）→ `recycleTask`（复用分支）或 `mAddingToTask = true`（新建分支）→ `deliverToCurrentTopIfNeeded`（行 1851，singleTop 命中）→ 行 1935 `resumeFocusedTasksTopActivities`。
4. 判据是 `final boolean newTask = targetTask == null;`（紧随行 1815 的 `computeTargetTask` 之后）；`singleTask` 用 `startActivityForResult` 会退化，因为 `putIntoExistingTask` 要求 `resultTo == null`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant ATMS as ATMS
    participant AS as ActivityStarter
    participant PMS as PMS
    ATMS->>AS: execute 行648
    AS->>AS: notifyActivityLaunching 行660
    AS->>PMS: resolveActivity 行669
    PMS-->>AS: 返回目标 Activity 信息
    AS->>AS: 加 mGlobalLock 调 executeRequest 行702 / 行848
    AS->>AS: startActivityUnchecked 行1637
    AS->>AS: deferWindowLayout 冻结 WM 布局 行1659
    AS->>AS: startActivityInner 行1777
    AS->>AS: setInitialState 行1782 读 launchMode
    AS->>AS: computeLaunchingTaskFlags 行1785
    AS->>AS: getReusableTask 行1804
    alt targetTask 非空 复用分支
        AS->>AS: recycleTask 复用任务
    else targetTask 为空 newTask 为真
        AS->>AS: mAddingToTask = true 新建任务
    end
    AS->>AS: deliverToCurrentTopIfNeeded 行1851 singleTop
    AS->>AS: continueWindowLayout 恢复布局 行1668
    AS->>AS: resumeFocusedTasksTopActivities 行1935
```
**看图要点**：`execute` 只做埋点与解析，`startActivityUnchecked` 冻结窗口布局防止中间态闪烁，真正的启动模式决策集中在 `startActivityInner`：`getReusableTask` 后的 `recycleTask` 对应复用分支，`newTask` 为真走 `mAddingToTask = true`，`deliverToCurrentTopIfNeeded` 处理 singleTop。

**自测问题**：`recycleTask` 与 `deliverToCurrentTopIfNeeded` 分别对应哪些启动模式？（答：前者对应 singleTask/clearTop/singleInstance 的任务复用，后者对应 singleTop 在栈顶被复用。）

---

## Stage 4：分流与事务组装——冷/热启动的唯一分岔口

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityTaskSupervisor.java` 行 **1039-1068**（`startSpecificActivity`）、**902-929**（事务组装）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityTaskManagerService.java` 行 **4808-4824**（`startProcessAsync`）；
- `源码根目录\frameworks\base\core\java\android\app\ActivityThread.java` 行 **7622-7632**（`attach`）。

**先看什么（带着问题）**：`hasThread()` 意味着什么？`LaunchActivityItem` 是回调项还是终态项？为什么 `startProcessAsync` 要用 Handler 异步？

**答案要点（读完核对）**：
1. 分流条件只有一行：`wpc != null && wpc.hasThread()`（行 1045）——`hasThread()` 表示进程已 `attachApplication` 过。热启动直接 `realStartActivityLocked`（行 1047）；冷启动走 `mService.startProcessAsync(...)`（行 1065）。
2. 事务组装三步：`ClientTransaction.obtain`（行 902）→ `addCallback(LaunchActivityItem.obtain(...))`（行 907，**回调项**）→ `setLifecycleStateRequest(ResumeActivityItem/PauseActivityItem)`（行 926，**终态项**）→ `scheduleTransaction`（行 929）。**「启动到 onResume」是一个事务完成的，不是两次 Binder**。
3. ATMS `startProcessAsync`（行 4808）用 `PooledLambda.obtainMessage(ActivityManagerInternal::startProcess, ...)` 抛到 `mH`，这是 **ATMS 唯一反向依赖 AMS 的地方**；注释明写原因是避免持 ATMS 锁调 AMS 造成锁序反转死锁。
4. 进程起来后 `ActivityThread.attach`（行 7622）→ 行 7632 `mgr.attachApplication(mAppThread, startSeq)`，AMS 回调 `mAtmInternal.attachApplication` 把挂起 Activity 拉起来，再补发事务。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Sup as ActivityTaskSupervisor
    participant ATMS as ATMS
    participant AMS as AMS
    participant CT as ClientTransaction
    participant AT as ActivityThread
    Sup->>Sup: startSpecificActivity 行1039
    alt wpc != null 且 hasThread 为真 行1045
        Sup->>Sup: realStartActivityLocked 行1047 热启动
    else 冷启动
        Sup->>ATMS: startProcessAsync 行1065
        ATMS->>ATMS: PooledLambda.obtainMessage 行4808
        ATMS->>AMS: mH 异步转 startProcess 避免锁序反转
        AMS-->>ATMS: 进程创建完成
        AT->>AMS: attach 行7622
        AT->>AMS: attachApplication mAppThread startSeq 行7632
        AMS-->>ATMS: attachApplication 拉起挂起 Activity
    end
    Sup->>CT: ClientTransaction.obtain 行902
    Sup->>CT: addCallback LaunchActivityItem 行907
    alt andResume 为真
        Sup->>CT: setLifecycleStateRequest ResumeActivityItem 行926
    else andResume 为假
        Sup->>CT: setLifecycleStateRequest PauseActivityItem 行924 附近
    end
    Sup->>AT: scheduleTransaction 行929
```
**看图要点**：冷热启动唯一分岔是 `wpc != null && wpc.hasThread()`（行 1045）；`startProcessAsync` 是 ATMS 唯一反向依赖 AMS 之处，用 Handler 异步避免锁序反转死锁；事务一次带回调项 `LaunchActivityItem`（行 907）与终态项（行 926），启动到 onResume 只发一次 Binder。

**自测问题**：`andResume` 为 false 时终态是什么？（答：`PauseActivityItem`，即「创建但不可见」；对应行 924 附近的 else 分支。）

---

## Stage 5：客户端状态机——一个 ResumeActivityItem 怎么走完 onCreate/onStart/onResume

**打开**：
- `源码根目录\frameworks\base\core\java\android\app\servertransaction\TransactionExecutor.java` 行 **69-100**（`execute`）、**104-149**（`executeCallbacks`）、**152-204**（`executeLifecycleState`/`cycleToPath`）、**205-249**（`performLifecycleSequence`）；
- `源码根目录\frameworks\base\core\java\android\app\servertransaction\TransactionExecutorHelper.java` 行 **64-117**（`getLifecyclePath`）；
- `源码根目录\frameworks\base\core\java\android\app\servertransaction\ActivityLifecycleItem.java` 行 **45-51**；
- `源码根目录\frameworks\base\core\java\android\app\ActivityThread.java` 行 **2095**、**2339-2347**。

**先看什么（带着问题）**：状态是字符串还是整数？`onRestart` 在哪里被插进序列？两个硬编码特例是什么？为什么服务端只发一个终态项，客户端却走三个回调？

**答案要点（读完核对）**：
1. 状态是有序整数：`ON_CREATE=1`（行 45）< `ON_START=2` < `ON_RESUME=3` < `ON_PAUSE=4` < `ON_STOP=5` < `ON_DESTROY=6`，`ON_RESTART=7`（行 51）是中间态。
2. `execute`（行 69）分两段：行 95 `executeCallbacks` 跑所有回调项，行 97 `executeLifecycleState` 跑终态项；行 75 还会检查 `getActivitiesToBeDestroyed()`，对「已判死刑但还没创建」的 token 直接丢弃整个事务，杜绝「先 destroy 后 create」。
3. `getLifecyclePath`（行 64）升序逐级 +1；两个特例：`ON_START → ON_STOP` 直接跳（不经过 resume/pause）、`ON_PAUSE → ON_RESUME` 直接跳；`onRestart` 的唯一产生处是行 100 `mLifecycleSequence.add(ON_RESTART)`，仅在 `start <= ON_STOP && finish >= ON_START` 分支。
4. `performLifecycleSequence`（行 205）的 switch 是落到 `ActivityThread` 的唯一出口：行 216 `handleLaunchActivity`、行 224 `handleResumeActivity`、行 238 `handleDestroyActivity` 等。
5. 客户端入口是 `H.EXECUTE_TRANSACTION = 159`（行 2095），分发在行 2339-2341 `mTransactionExecutor.execute(transaction)`——一个 Looper message 跑完，具有原子性。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AT as ActivityThread
    participant H as H Handler
    participant TE as TransactionExecutor
    participant Helper as TransactionExecutorHelper
    participant Act as Activity
    AT->>H: H.EXECUTE_TRANSACTION 159 行2095
    H->>TE: execute transaction 行2339
    TE->>TE: 检查 getActivitiesToBeDestroyed 行75
    TE->>TE: executeCallbacks 行95
    TE->>TE: executeLifecycleState 行97
    TE->>Helper: getLifecyclePath 行64
    Helper-->>TE: 返回升序状态序列
    Note over Helper: ON_RESTART 唯一加入点 行100
    TE->>TE: performLifecycleSequence 行205
    TE->>AT: handleLaunchActivity 行216
    TE->>AT: handleResumeActivity 行224
    TE->>AT: handleDestroyActivity 行238
    Note over Act: ON_CREATE 1 到 ON_DESTROY 6 行45 到 行51
```
**看图要点**：服务端只下发一个终态项，客户端 `TransactionExecutor.execute` 在同一 Looper message 内先跑回调项再按 `getLifecyclePath` 升序补齐中间回调；`onRestart` 全源码唯一加入点在第 100 行，`ON_START` 到 `ON_STOP` 与 `ON_PAUSE` 到 `ON_RESUME` 有直接跳转特例。

**自测问题**：为什么 `onRestart` 只在「从 STOP 回到 START 及以上」时出现？（答：行 100 是全源码唯一 `add(ON_RESTART)` 处，且只在上述条件分支。）

---

## Stage 6：回报、超时与验证——服务端怎么知道客户端做完了

**打开**：
- `源码根目录\frameworks\base\core\java\android\app\servertransaction\PauseActivityItem.java` 行 **44-65**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityClientController.java` 行 **143-245**（`activityIdle`/`activityPaused`/`activityStopped`）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\TaskFragment.java` 行 **1201-1216**；
- `源码根目录\frameworks\base\core\java\android\app\servertransaction\NewIntentItem.java` 行 **48**。

**先看什么（带着问题）**：回报发生在 `execute` 还是 `postExecute`？为什么 A.onPause 没回来 B 就不能 resume？`onNewIntent` 之后什么时候才补 `onResume`？

**答案要点（读完核对）**：
1. `PauseActivityItem.execute`（行 44）调 `handlePauseActivity`；`postExecute`（行 58）才调 `ActivityClient.getInstance().activityPaused(token)`（行 64）——**onPause 真正执行完才回报**。
2. `ActivityClientController` 行 186 `activityPaused` 撤销超时并推进 resume；行 143 `activityIdle` 在客户端 Looper 空闲时上报，是 `onStop` 与资源清理的触发点；行 203 `activityStopped` 带上 icicle（进程被杀后状态恢复的数据来源）。
3. `TaskFragment.resumeTopActivity` 行 1203 只要 `mResumedActivity != null` 就 `startPausing`；行 1214-1216 一旦 `pausing` 为真立刻 return，**不 resume B**，必须等客户端 `activityPaused` 回来。
4. `NewIntentItem.getPostExecutionState()`（行 48）返回 `mResume ? ON_RESUME : UNDEFINED`——只有原本处于 RESUMED 才补一次 `onResume`。
5. 验证命令：
```bash
adb shell dumpsys activity activities          # 看 Task/ActivityRecord 层级、state、affinity
adb shell dumpsys activity top                 # 只看栈顶
adb shell am start -W -n 包名/.类名            # 打印 ThisTime/TotalTime/WaitTime
adb shell am start -f 0x10000000 -n 包名/.类名 # 手动加 NEW_TASK，对照 computeLaunchingTaskFlags
adb logcat -s ActivityTaskManager ActivityManager
```

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App 主线程
    participant PAI as PauseActivityItem
    participant ACC as ActivityClientController
    participant TF as TaskFragment
    participant ADB as adb shell
    App->>PAI: execute 调 handlePauseActivity 行44
    PAI->>PAI: postExecute 行58
    PAI->>ACC: ActivityClient.getInstance activityPaused 行64
    ACC->>ACC: 撤销超时并推进 resume 行186
    ACC->>TF: 推进后续 resume
    TF->>TF: resumeTopActivity 行1203 mResumedActivity 非空
    TF->>TF: startPausing 后 pausing 为真直接 return 行1214
    App->>ACC: activityIdle 行143
    App->>ACC: activityStopped 带 icicle 行203
    Note over PAI,ACC: onPause 真正执行完才回报
    ADB->>TF: dumpsys activity activities 与 top
    ADB->>ADB: am start -W 打印 ThisTime TotalTime WaitTime
    ADB->>ADB: am start -f 0x10000000 对照 computeLaunchingTaskFlags
    ADB->>ADB: logcat -s ActivityTaskManager ActivityManager
```
**看图要点**：回报发生在 `PauseActivityItem.postExecute`（行 58）而非 `execute`，`TaskFragment` 行 1214-1216 在 `pausing` 为真时直接 return，所以 A 的 `activityPaused` 没回来 B 就不能 resume，超过 `PAUSE_TIMEOUT = 500`（行 420）服务端才强行推进。

**自测问题**：`onPause` 里写死循环 3 秒会发生什么？（答：超过 `PAUSE_TIMEOUT = 500`（ActivityRecord 行 420），服务端强行认为 pause 完成继续 resume B，用户观感是「点了没反应然后突然跳过去」，不一定 ANR。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **行号偏移**：专题正文写 ATMS `startActivityAsUser` 行 1223、`startProcessAsync` 行 4760，本文核实为 **1232 / 4808**；`TransactionExecutorHelper.getLifecyclePath` 核实为 **64**，`ActivityLifecycleItem.ON_CREATE` 为 **45**（专题写 43）。以本文为准。
2. **旧名只在日志串里**：`startPausingLocked`、`resumeTopActivityInnerLocked` 作为方法名已不存在，只在 `TaskFragment.java` 行 1593 等日志/ProtoLog reason 中出现——用 Grep 搜到字符串不等于方法还在。
3. **AMS 的 `startActivity` 是空壳**：行 3184 方法体只有一句转发；不要在这里找权限校验或启动模式逻辑。
4. **`LaunchActivityItem` 是回调项不是终态项**：终态是同一事务里的 `ResumeActivityItem`（行 926），别把「启动到 onResume」误认为两次 Binder。
5. **无序/有序之外还有「A 先 pause」的硬约束**：`TaskFragment` 行 1214-1216 直接 return，很多人以为 resume 会并行推进，实际被串行化；例外是 `resumeWhilePausing` / auto-PIP。
6. **`onSaveInstanceState` 时机按 API 分三段**：在 `ActivityThread` 里分别有 pre-Honeycomb、H~P、P+ 三处分支，别背「一律在 onStop 后」。
7. **服务端不持有你的 Activity 对象**：只持有 `ActivityRecord` 与 `IBinder token`；`dumpsys` 能看到 finishing 的 Activity 是因为 `ActivityRecord` 要等 `activityDestroyed` 或 `DESTROY_TIMEOUT`（行 436）到期才移除。
8. **厂商定制**：`TaskFragment.java` 行 1209 的 `mAtmService.mAmsExt.onBeforeActivitySwitch(...)`、`ActivityRecord.java` 行 3466 同类回调、`ActivityClientController` 里的 `mAmsExt` 均为 OEM 注入，非 AOSP 原生，答题时不要引用。

---

## 通关标准

- 能用自己的话讲出主链：**客户端 `Activity.startActivityForResult` → `Instrumentation.execStartActivity` → ATMS `startActivityAsUser` → `ActivityStarter.execute/startActivityInner` 决策 → `ActivityTaskSupervisor.startSpecificActivity` 冷热分流 → `ClientTransaction` 下发 → `TransactionExecutor` 状态机补齐 → `ActivityClientController` 回报**。
- 能在源码里指出关键分支：冷热分流（Supervisor 行 1045）、事务组装（行 907/926）、`onRestart` 唯一插入点（Helper 行 100）、A 先 pause 的串行化（TaskFragment 行 1214-1216）。
- 能回答本文全部自测问题，尤其能区分「回调项 vs 终态项」与「服务端不持有 Activity 对象」。
- 能独立完成 Stage 6 的 `dumpsys`/`am start -W` 验证，并解释输出对应哪几行源码。

---

## 回到专题

读完之后回到 [`Activity生命周期管理.md`](../02_activity_lifecycle/Activity生命周期管理.md) 对应章节，把路线串成原理：

- 第 1 章「功能说明与设计理念」——核对「为什么拆出 ATMS」「为什么事务化」的权衡。
- 第 2 章「核心代码剖析」2.1-2.7——逐段对照本文 Stage 2-6，尤其是旧名→新名映射表。
- 第 3 章「执行流程」——用冷启动时序图与客户端状态图复核你脑中的顺序。
- 第 4 章「大厂面试题 Top 10」——重点看 Q1/Q2/Q3/Q4/Q6/Q9，检验能否用源码行号作答。
- 第 6 章「边界说明」——确认 Binder 事务大小、WMS 衔接、厂商定制的边界。
- 第 8 章「教学专家补充」——回看版本差异（8.3）与面试陷阱（8.4），它们解释了为何 ATMS 行号与网文不同。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
