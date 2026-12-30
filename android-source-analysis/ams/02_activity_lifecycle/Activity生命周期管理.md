# Activity 生命周期管理（功能②）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录
> 核心文件（首次出现给绝对路径，后文用相对路径）：
> - `源码根目录\frameworks\base\core\java\android\app\Activity.java`
> - `源码根目录\frameworks\base\core\java\android\app\Instrumentation.java`
> - `源码根目录\frameworks\base\core\java\android\app\ActivityThread.java`
> - `源码根目录\frameworks\base\core\java\android\app\servertransaction\`（`TransactionExecutor.java`、`TransactionExecutorHelper.java`、`ActivityLifecycleItem.java`、`LaunchActivityItem.java`、`PauseActivityItem.java`、`NewIntentItem.java`）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\`（`ActivityTaskManagerService.java`、`ActivityStarter.java`、`ActivityTaskSupervisor.java`、`TaskFragment.java`、`ActivityRecord.java`、`RootWindowContainer.java`、`ClientLifecycleManager.java`、`ActivityClientController.java`）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java`
>
> 一句话摘要：本版本中 Activity 的**栈管理已完全迁出 AMS**，由 `com.android.server.wm` 包的 ATMS 体系负责；服务端不再逐个 Binder 调用客户端生命周期，而是把一次切换打包成 **ClientTransaction 事务**下发，由客户端 `TransactionExecutor` 用状态机补齐中间态。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Activity 生命周期管理解决的是「**一个界面从启动到销毁，谁来决定、怎么通知、客户端怎么执行**」的问题。本版本的答案与老版本有根本差异：**栈管理已迁出 AMS**，由 `com.android.server.wm` 包的 ATMS 体系负责；服务端不再逐个 Binder 调用客户端生命周期方法，而是把一次切换打包成 **ClientTransaction 事务**下发，客户端用状态机补齐中间态。

### 1.2 为什么（Why）

1. **为什么拆出 ATMS**：Activity 与窗口（WMS）耦合极深（转场动画、多窗口、Configuration、显示区域），迁到 `wm` 包后可与 `DisplayContent`、`WindowContainer` 共用同一把 `mGlobalLock`，避免 AMS 锁与 WMS 锁的跨锁调用与死锁风险（详见 Q5）。
2. **为什么事务化而非逐个 Binder**：旧模型服务端必须精确知道客户端当前处于哪一态，且多条 Binder 调用之间可能乱序或被插队；事务化后服务端只声明「要做哪些回调 + 最终要到哪个状态」，中间态由客户端自算，还获得原子性（一个 Looper message 跑完）与可取消性（Q1）。
3. **为什么中间态计算放客户端**：`onSaveInstanceState` 时机随 API 版本变化（onPause 前 / onStop 前 / onStop 后，见 Q6），把「补齐路径」交给客户端 `TransactionExecutorHelper`，服务端无需关心客户端当前态。
4. **为什么超时保护全在服务端**：客户端可能被卡死，服务端要有兜底——`PAUSE_TIMEOUT=500`、`STOP_TIMEOUT=11s`、`DESTROY_TIMEOUT=10s`（`ActivityRecord.java:420/432/436`），客户端不回话服务端也能往下走。
5. **为什么冷启动要走 AMS 建进程且异步化**：进程创建属于 AMS（`ProcessList`/Zygote），但 ATMS 持锁时不能同步调 AMS（锁序反转风险），所以 `startProcessAsync` 用 `PooledLambda` 抛到 Handler（ATMS 行 4815-4816 注释明写）。

### 1.3 怎么做（How）

一句话：**客户端发起 → ATMS 决策任务与启动模式 → `startSpecificActivity` 分流（热启动直接下发事务 / 冷启动先建进程）→ `ClientLifecycleManager` 组装 ClientTransaction 下发 → 客户端 `TransactionExecutor` 用状态机补齐 → 状态回报 + 服务端超时兜底**。细节见第 2 章（代码）、第 3 章（时序）、第 7 章（模块关系）。

### 1.4 关键设计点与源码证据

**1) AMS 已经不管 Activity 栈了，它只是个转发壳。**
`ActivityManagerService.startActivity`（`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 3183-3188）整个方法体只有一句 `return mActivityTaskManager.startActivity(...)`。真正干活的是 `ActivityTaskManagerService`（`frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java` 行 306 `extends IActivityTaskManager.Stub`）。AMS 在构造时通过 `mAtmInternal = LocalServices.getService(ActivityTaskManagerInternal.class)`（AMS 行 2502）拿到 ATMS 的内部句柄。

**2) 本版本已不存在 `ActivityStack` / `TaskRecord` / `ActivityStackSupervisor`。**
经目录枚举确认：`services/core/java/com/android/server/am/` 与 `.../wm/` 下**都没有** `ActivityStack.java`、`TaskRecord.java`、`ActivityStackSupervisor.java`。对应关系是：

| 网上旧文常写的类/方法 | 本版本真实位置 |
| --- | --- |
| `ActivityStackSupervisor` | `wm/ActivityTaskSupervisor.java`（`realStartActivityLocked` 行 768、`startSpecificActivity` 行 1039） |
| `TaskRecord` | `wm/Task.java`（`affinity` 字段行 332、`rootAffinity` 行 333） |
| `ActivityStack.resumeTopActivityInnerLocked` | `wm/TaskFragment.java` 的 `resumeTopActivity`（行 1118）；旧名只在日志字符串里留了痕迹（行 1460、1464） |
| `ActivityStack.startPausingLocked` | `wm/TaskFragment.java` 的 `startPausing`（行 1552），内部日志仍写 `startPausingLocked`（行 1593） |
| `ActivityRecord`（在 `am` 包） | `wm/ActivityRecord.java` |

**3) 生命周期切换被抽象成「事务」，而不是一串 Binder 调用。**
服务端构造 `ClientTransaction`，往里塞若干**回调项**（callbacks）和**唯一一个终态项**（lifecycle state request），一次 `scheduleTransaction` 下发。见 `wm/ActivityTaskSupervisor.java` 行 902-929：先 `addCallback(LaunchActivityItem...)`，再 `setLifecycleStateRequest(ResumeActivityItem/PauseActivityItem)`，最后 `mService.getLifecycleManager().scheduleTransaction(clientTransaction)`。

**4) 客户端用状态机「补齐」中间态，服务端不需要知道客户端当前处于哪一态。**
`android/app/servertransaction/TransactionExecutorHelper.java` 行 64-117 的 `getLifecyclePath` 会根据 `start`→`finish` 自动生成要走的状态序列，`TransactionExecutor.performLifecycleSequence`（行 205-249）再逐个 `switch` 调用 `handleLaunchActivity` / `handleStartActivity` / `handleResumeActivity` ...。状态常量定义在 `ActivityLifecycleItem.java` 行 43-51（`ON_CREATE=1`、`ON_START=2`、`ON_RESUME=3`、`ON_PAUSE=4`、`ON_STOP=5`、`ON_DESTROY=6`、`ON_RESTART=7`）。

**5) 「先 pause 旧的，再 resume 新的」是硬编码在恢复流程里的。**
`wm/TaskFragment.java` 行 1201-1216：只要 `mResumedActivity != null` 就先 `startPausing`，一旦 `pausing == true` 直接 return，不继续 resume。真正继续 resume 要等客户端回调 `activityPaused` 上来。

**6) 进程存在与否的分流点只有一个。**
`wm/ActivityTaskSupervisor.java` 行 1039-1068 的 `startSpecificActivity`：`wpc != null && wpc.hasThread()` 走 `realStartActivityLocked`（同步下发事务），否则调 `mService.startProcessAsync(...)`（ATMS 行 4808-4824）用 `PooledLambda` 抛到 ATMS 的 Handler，再调 `ActivityManagerInternal::startProcess` —— **这是 ATMS 唯一需要反向依赖 AMS 的地方**，且刻意异步化以避免持 ATMS 锁进 AMS 造成死锁（行 4815-4816 注释明写）。

**7) 超时保护全部在服务端。**
`wm/ActivityRecord.java` 行 420 `PAUSE_TIMEOUT = 500`、行 432 `STOP_TIMEOUT = 11 * 1000`、行 436 `DESTROY_TIMEOUT = 10 * 1000`；`wm/ActivityTaskSupervisor.java` 行 177 `IDLE_TIMEOUT = 10 * 1000 * Build.HW_TIMEOUT_MULTIPLIER`、行 183 `LAUNCH_TIMEOUT` 同值。客户端不回话，服务端也能往下走。

---

## 2. 核心代码剖析

### 2.0 先看一张图：谁在服务端决策，谁在客户端执行

```mermaid
graph TD
    ACT["Activity 调用方"]
    INS["Instrumentation"]
    ATMS["ATMS 决策与任务管理"]
    AS["ActivityStarter"]
    SUP["ActivityTaskSupervisor"]
    AMS["AMS 进程启动"]
    CLM["ClientLifecycleManager"]
    AT["ActivityThread 客户端"]
    TE["TransactionExecutor"]
    WMS["WindowManagerService"]
    ACT -->|execStartActivity| INS
    INS -->|Binder activity_task| ATMS
    ATMS -->|obtainStarter 执行| AS
    AS -->|权限与启动模式决策| SUP
    SUP -->|进程不存在 冷启动| AMS
    SUP -->|组装 ClientTransaction| CLM
    CLM -->|scheduleTransaction| AT
    AT -->|状态机补齐中间态| TE
    TE -->|onCreate 到 onResume| AT
    AT -->|handleResumeActivity addView| WMS
```

**知识点评述（先理解再读码）**：第 2 章 2.1-2.7 沿「客户端 → 服务端决策 → 分流 → 事务下发 → 客户端执行 → 状态回报」这条主链展开。**读代码时心中要有两条边界**：一是**服务端/客户端边界**——服务端只决策与组装（2.2-2.4），客户端只执行与回报（2.5-2.6）；二是**AMS/ATMS 边界**——本专题的 Activity 逻辑全在 ATMS 侧（`wm` 包），AMS 只在冷启动建进程时被反向依赖（2.4）。**特别注意**：客户端连的是 `"activity_task"` 服务的 ATMS（2.1），不是 AMS；AMS 的 `startActivity` 只是老接口的兼容转发壳。

### 2.1 客户端起点：Activity → Instrumentation → ATMS Binder

`源码根目录\frameworks\base\core\java\android\app\Activity.java`

```java
// 行 5485-5497：startActivity 的所有重载最终都汇聚到 startActivityForResult
public void startActivityForResult(@RequiresPermission Intent intent, int requestCode,
        @Nullable Bundle options) {
    if (mParent == null) {                       // 行 5487：非 ActivityGroup 子 Activity
        options = transferSpringboardActivityOptions(options);
        Instrumentation.ActivityResult ar =
            mInstrumentation.execStartActivity(  // 行 5490：交给 Instrumentation，便于测试框架拦截
                this, mMainThread.getApplicationThread(), mToken, this,
                intent, requestCode, options);
        // ... 行 5498-5507：requestCode >= 0 时置 mStartedActivity = true，避免闪烁
    }
}
```

`源码根目录\frameworks\base\core\java\android\app\Instrumentation.java`

```java
// 行 1773-1805：先给 ActivityMonitor 一次拦截机会，再真正跨进程
if (mActivityMonitors != null) { /* 行 1773-1796：am.match 命中且 isBlocking 就返回假结果 */ }
try {
    intent.prepareToLeaveProcess(who);    // 行 1800：跨进程前收敛 Uri 权限
    int result = ActivityTaskManager.getService().startActivity(whoThread,   // 行 1801：连的是 ATMS
            who.getOpPackageName(), who.getAttributionTag(), intent,
            intent.resolveTypeIfNeeded(who.getContentResolver()), token,
            target != null ? target.mEmbeddedID : null, requestCode, 0, null, options);
    checkStartActivityResult(result, intent);   // 行 1805：把负数返回码翻译成异常
} catch (RemoteException e) { /* ... */ }
```

> 注意 `ActivityTaskManager.getService()` —— 客户端**直接连的是 ATMS**（`"activity_task"`），不是 AMS。`AMS.startActivity`（AMS 行 3183）只保留给老的 `IActivityManager` 调用者做兼容转发。

### 2.2 服务端入口：ATMS 组装 ActivityStarter

`源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityTaskManagerService.java`

```java
// 行 1223-1257：私有 startActivityAsUser —— 所有 startActivity 变体的收敛点
private int startActivityAsUser(IApplicationThread caller, String callingPackage, /* ... */
        Bundle bOptions, int userId, boolean validateIncomingUser) {
    assertPackageMatchesCallingUid(callingPackage);   // 行 1227：防伪造包名
    enforceNotIsolatedCaller("startActivityAsUser");  // 行 1228：隔离进程禁止启动 Activity
    // ... 行 1229-1237：SDK Sandbox uid 的额外校验（本版本新增）
    userId = getActivityStartController().checkTargetUser(userId, validateIncomingUser,
            Binder.getCallingPid(), Binder.getCallingUid(), "startActivityAsUser");
    return getActivityStartController().obtainStarter(intent, "startActivityAsUser")
            .setCaller(caller).setCallingPackage(callingPackage)
            .setResolvedType(resolvedType).setResultTo(resultTo)
            .setRequestCode(requestCode).setStartFlags(startFlags)
            .setActivityOptions(bOptions).setUserId(userId)
            .execute();                                // 行 1255：Builder 模式，一次启动一个 Starter
}
```

`startActivity`（行 1189-1196）与 `startActivityAsUser` 公有重载（行 1214-1221）都只是补 userId 后转到这里。

### 2.3 ActivityStarter：execute → executeRequest → startActivityInner

`源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityStarter.java`（类声明在行 150）

```java
// 行 648-702：execute 只做「埋点 + 解析 + 加锁」，真正的权限与决策在 executeRequest
int execute() {
    try {
        if (mRequest.intent != null && mRequest.intent.hasFileDescriptors()) {   // 行 651
            throw new IllegalArgumentException("File descriptors passed in Intent");
        }
        synchronized (mService.mGlobalLock) {
            launchingState = mSupervisor.getActivityMetricsLogger()
                    .notifyActivityLaunching(mRequest.intent, caller, callingUid);  // 行 660：冷启动耗时打点起点
        }
        if (mRequest.activityInfo == null) {
            mRequest.resolveActivity(mSupervisor);      // 行 669：PMS 解析目标组件
        }
        synchronized (mService.mGlobalLock) {
            res = resolveToHeavyWeightSwitcherIfNeeded();   // 行 698
            res = executeRequest(mRequest);                  // 行 702：权限校验 + 创建 ActivityRecord
        }
    } finally { /* ... */ }
}
```

中间一层 `startActivityUnchecked`（行 1637-1673）不做业务决策，只负责：行 1650-1652 按需 `transitionController.createTransition(TRANSIT_OPEN)` 建 Shell 转场；行 1659 `mService.deferWindowLayout()` 冻结 WM 布局、行 1668 `continueWindowLayout()` 解冻，避免启动过程中的中间态闪烁；行 1661 调 `startActivityInner`；行 1670 `postStartActivityProcessing`。`executeRequest`（行 848）调它的位置是行 1216。

```java
// 行 1777-1851 + 1935：startActivityInner —— 启动模式、复用任务、resume 的决策中枢
int startActivityInner(final ActivityRecord r, ActivityRecord sourceRecord, /* ... */) {
    setInitialState(r, options, inTask, inTaskFragment, doResume, startFlags, /* ... */); // 行 1782：读取 launchMode
    computeLaunchingTaskFlags();                       // 行 1785：把 launchMode 折算成 Intent flag
    computeSourceRootTask();
    mIntent.setFlags(mLaunchFlags);                    // 行 1789
    final Task reusedTask = getReusableTask();         // 行 1804：singleTask/singleInstance/NEW_TASK 找可复用任务
    final Task targetTask = reusedTask != null ? reusedTask : computeTargetTask();  // 行 1815
    final boolean newTask = targetTask == null;        // 行 1816
    // ...
    final ActivityRecord targetTaskTop = newTask ? null : targetTask.getTopNonFinishingActivity();
    if (targetTaskTop != null) {
        startResult = recycleTask(targetTask, targetTaskTop, reusedTask, intentGrants);  // 行 1839：复用分支
    } else {
        mAddingToTask = true;                          // 行 1844：新建分支
    }
    startResult = deliverToCurrentTopIfNeeded(topRootTask, intentGrants);  // 行 1851：singleTop 命中走这里
    // ...
    mRootWindowContainer.resumeFocusedTasksTopActivities(     // 行 1935
            mTargetRootTask, mStartActivity, mOptions, mTransientLaunch);
}
```

### 2.4 分流：进程在不在？—— startSpecificActivity

`源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityTaskSupervisor.java`

```java
// 行 1039-1068
void startSpecificActivity(ActivityRecord r, boolean andResume, boolean checkConfig) {
    final WindowProcessController wpc =
            mService.getProcessController(r.processName, r.info.applicationInfo.uid);  // 行 1041
    boolean knownToBeDead = false;
    if (wpc != null && wpc.hasThread()) {          // 行 1045：进程活着且已 attach 过 IApplicationThread
        try {
            realStartActivityLocked(r, wpc, andResume, checkConfig);   // 行 1047：热启动，直接下发事务
            return;
        } catch (RemoteException e) { /* 进程刚死，走下面冷启动 */ }
        knownToBeDead = true;
        mService.mProcessNames.remove(wpc.mName, wpc.mUid);            // 行 1058：清掉僵尸记录
    }
    final boolean isTop = andResume && r.isTopRunningActivity();
    mService.startProcessAsync(r, knownToBeDead, isTop,                // 行 1065：冷启动，请 AMS 建进程
            isTop ? HostingRecord.HOSTING_TYPE_TOP_ACTIVITY : HostingRecord.HOSTING_TYPE_ACTIVITY);
}
```

```java
// 行 902-929：realStartActivityLocked 中真正构造事务的那一段
final ClientTransaction clientTransaction = ClientTransaction.obtain(
        proc.getThread(), r.token);                    // 行 902-903
clientTransaction.addCallback(LaunchActivityItem.obtain(new Intent(r.intent),   // 行 907：回调项
        System.identityHashCode(r), r.info, /* ... */
        r.getSavedState(), r.getPersistentSavedState(),   // 行 914：进程被杀后的状态恢复靠这里
        results, newIntents, r.takeOptions(), isTransitionForward, /* ... */));
final ActivityLifecycleItem lifecycleItem;
if (andResume) {
    lifecycleItem = ResumeActivityItem.obtain(isTransitionForward);   // 行 922：终态 = RESUMED
} else {
    lifecycleItem = PauseActivityItem.obtain();                       // 行 924：终态 = PAUSED
}
clientTransaction.setLifecycleStateRequest(lifecycleItem);            // 行 926
mService.getLifecycleManager().scheduleTransaction(clientTransaction);// 行 929
```

冷启动分支的落点：ATMS 行 4808-4824 `startProcessAsync`，用 `PooledLambda.obtainMessage(ActivityManagerInternal::startProcess, ...)` 发到 `mH`；进程起来后 `ActivityThread.attach`（`core/java/android/app/ActivityThread.java` 行 7622-7632）调 `mgr.attachApplication(mAppThread, startSeq)`，AMS 在 `attachApplicationLocked` 里回调 `mAtmInternal.attachApplication(...)`（AMS 行 5060）把挂起的 Activity 拉起来，紧接着行 5070 `mServices.attachApplicationLocked(...)` 拉起挂起的 Service。

### 2.5 客户端：TransactionExecutor 的两段式执行

`源码根目录\frameworks\base\core\java\android\app\servertransaction\TransactionExecutor.java`

```java
// 行 69-100：execute —— 先跑所有回调项，再跑唯一的终态项
public void execute(ClientTransaction transaction) {
    final IBinder token = transaction.getActivityToken();
    if (token != null) {
        final ClientTransactionItem destroyItem =
                mTransactionHandler.getActivitiesToBeDestroyed().get(token);
        if (destroyItem != null && mTransactionHandler.getActivityClient(token) == null) {
            Slog.w(TAG, "Skip pre-destroyed transaction:\n" + /* ... */);   // 行 86-88
            return;   // 已被判死刑却还没创建 —— 整个事务作废，避免「先 destroy 后 create」乱序
        }
    }
    executeCallbacks(transaction);        // 行 95
    executeLifecycleState(transaction);   // 行 97
    mPendingActions.clear();
}
```

```java
// 行 215-248：performLifecycleSequence 的 switch —— 状态机落到 ActivityThread 的唯一出口
case ON_CREATE:  mTransactionHandler.handleLaunchActivity(r, mPendingActions, null); break; // 行 216
case ON_START:   mTransactionHandler.handleStartActivity(r, mPendingActions, null);  break; // 行 220
case ON_RESUME:  mTransactionHandler.handleResumeActivity(r, false, r.isForward, /* ... */); break; // 行 224
case ON_PAUSE:   mTransactionHandler.handlePauseActivity(r, false, false, 0, /* ... */);     break; // 行 228
case ON_STOP:    mTransactionHandler.handleStopActivity(r, 0, mPendingActions, false, /* ... */); break; // 行 233
case ON_DESTROY: mTransactionHandler.handleDestroyActivity(r, false, 0, false, /* ... */);   break; // 行 238
case ON_RESTART: mTransactionHandler.performRestartActivity(r, false);               break; // 行 243
default: throw new IllegalArgumentException("Unexpected lifecycle state: " + state);        // 行 246
```

补齐算法本体：`TransactionExecutorHelper.java` 行 64-117。要点：
- `finish >= start` 时逐级 `+1` 走上去（行 84-86）；但 `ON_START → ON_STOP` 是特例，直接跳 `ON_STOP`，**不经过 resume/pause**（行 78-81）。
- `ON_PAUSE → ON_RESUME` 直接一步到 `ON_RESUME`（行 89-91）。
- `start <= ON_STOP && finish >= ON_START` 时先降到 `ON_STOP`，插入 `ON_RESTART`，再升上去（行 92-104）—— 这就是 `onRestart` 的唯一产生处。
- 其余情况先降到 `ON_DESTROY` 再从 `ON_CREATE` 重建（行 105-115），也就是「relaunch」。

### 2.6 服务端收口：客户端状态回报

`源码根目录\frameworks\base\core\java\android\app\servertransaction\PauseActivityItem.java`

```java
// 行 43-65
@Override
public void execute(ClientTransactionHandler client, ActivityClientRecord r,
        PendingTransactionActions pendingActions) {
    client.handlePauseActivity(r, mFinished, mUserLeaving, mConfigChanges, pendingActions,
            "PAUSE_ACTIVITY_ITEM");                       // 行 47：真正调 onPause
}
@Override public int getTargetState() { return ON_PAUSE; } // 行 53-55
@Override
public void postExecute(ClientTransactionHandler client, IBinder token,
        PendingTransactionActions pendingActions) {
    if (mDontReport) return;                              // 行 60
    ActivityClient.getInstance().activityPaused(token);   // 行 64：onPause 走完才回报服务端
}
```

`源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityClientController.java`（行 102 `extends IActivityClientController.Stub`）

```java
// 行 186-200：activityPaused —— 撤销 PAUSE_TIMEOUT，推进 resume 下一个
public void activityPaused(IBinder token) {
    synchronized (mGlobalLock) {
        final ActivityRecord r = ActivityRecord.forTokenLocked(token);   // 行 190：只认 token，不持有客户端对象
        if (r != null) { r.activityPaused(false); }                      // 行 192
    }
}
// 行 143-152：activityIdle —— 客户端 Looper 空闲后才做重活（GC、清理不可见 Activity、真正 onStop）
public void activityIdle(IBinder token, Configuration config, boolean stopProfiling) {
    mTaskSupervisor.activityIdleInternal(r, false /* fromTimeout */,
            false /* processPausingActivities */, config);   // 行 152
}
```

`activityStopped`（行 203-245）额外做一件事：如果该 Activity 处于 `RESTARTING_PROCESS`，会**等它把 `onSaveInstanceState` 的 icicle 传上来之后**才 `killProcess`（行 232-241），保证重启后能恢复状态。客户端上报点在 `PendingTransactionActions.java` 行 143。

### 2.7 onNewIntent 的触发条件

`源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityRecord.java`

```java
// 行 4660-4693
final void deliverNewIntentLocked(int callingUid, Intent intent, NeededUriGrants intentGrants,
        String referrer) {
    final ReferrerIntent rintent = new ReferrerIntent(intent, getFilteredReferrer(referrer));
    boolean unsent = true;
    final boolean isTopActivityWhileSleeping = isTopRunningActivity() && isSleeping();
    if ((mState == RESUMED || mState == PAUSED || isTopActivityWhileSleeping)   // 行 4673：只有可见态才立即投递
            && attachedToProcess()) {
        mAtmService.getLifecycleManager().scheduleTransaction(app.getThread(), token,
                NewIntentItem.obtain(ar, mState == RESUMED));   // 行 4681-4682
        unsent = false;
    }
    if (unsent) { addNewIntentLocked(rintent); }   // 行 4691：暂存，等下次 launch/resume 随事务带过去
}
```

`NewIntentItem.getPostExecutionState()`（`servertransaction/NewIntentItem.java` 行 47-50）返回 `mResume ? ON_RESUME : UNDEFINED` —— 这就是「`onNewIntent` 之后会补一次 `onResume`」的源码依据。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 冷启动主链路

```mermaid
sequenceDiagram
    participant A as Activity 调用方
    participant I as Instrumentation
    participant ATMS as ActivityTaskManagerService
    participant AS as ActivityStarter
    participant SUP as ActivityTaskSupervisor
    participant AMS as ActivityManagerService
    participant CLM as ClientLifecycleManager
    participant AT as ActivityThread 目标进程
    participant TE as TransactionExecutor

    A->>I: execStartActivity 行 5490
    I->>ATMS: startActivity Binder 行 1801
    ATMS->>ATMS: startActivityAsUser 行 1223
    ATMS->>AS: obtainStarter 后 execute 行 1255
    AS->>AS: executeRequest 行 702 权限与解析
    AS->>AS: startActivityInner 行 1777 算任务与启动模式
    AS->>SUP: resumeFocusedTasksTopActivities 行 1935
    SUP->>SUP: startSpecificActivity 行 1039
    alt 进程已存在
        SUP->>CLM: realStartActivityLocked 行 1047 组装事务
        CLM->>AT: scheduleTransaction 行 929
    else 进程不存在
        SUP->>ATMS: startProcessAsync 行 1065
        ATMS->>AMS: ActivityManagerInternal.startProcess 行 4817
        AMS->>AT: Zygote fork 后 ActivityThread.main
        AT->>AMS: attachApplication 行 7632
        AMS->>ATMS: mAtmInternal.attachApplication 行 5060
        ATMS->>CLM: realStartActivityLocked 补发事务
        CLM->>AT: scheduleTransaction
    end
    AT->>TE: H.EXECUTE_TRANSACTION 行 2341
    TE->>AT: 依次补 ON_CREATE 与 ON_START 后执行终态 ON_RESUME
    AT->>ATMS: ActivityClient.activityIdle 行 2402
```

> A 跳 B 的交接顺序：`TaskFragment.resumeTopActivity` 行 1118 发现 `mResumedActivity` 非空 → `startPausing` 行 1552 把 A 置 `PAUSING`（行 1593）→ `schedulePauseActivity` 行 1683 下发 `PauseActivityItem` → 因 `pausing` 为真直接 return（行 1214-1216），**不 resume B** → A 走完 `onPause` 后 `PauseActivityItem.postExecute` 行 64 回报 → `ActivityClientController.activityPaused` 行 192 → 继续 resume B → B 稳定后上报 `activityIdle`（行 143），此时 A 才真正 `onStop`。

### 3.2 客户端状态机

```mermaid
stateDiagram-v2
    [*] --> PRE_ON_CREATE
    PRE_ON_CREATE --> ON_CREATE: handleLaunchActivity
    ON_CREATE --> ON_START: handleStartActivity
    ON_START --> ON_RESUME: handleResumeActivity
    ON_RESUME --> ON_PAUSE: handlePauseActivity
    ON_PAUSE --> ON_RESUME: 直达 无需重走 onStart
    ON_PAUSE --> ON_STOP: handleStopActivity
    ON_START --> ON_STOP: 特例 跳过 resume 与 pause
    ON_STOP --> ON_RESTART: 仅在需要回升时插入
    ON_RESTART --> ON_START: performRestartActivity
    ON_STOP --> ON_DESTROY: handleDestroyActivity
    ON_DESTROY --> [*]
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 为什么 Android 要把 Activity 生命周期做成 ClientTransaction 事务，而不是一个个 Binder 调用？
**常考厂商**：字节跳动 / 小米 / 腾讯
**考点**：事务化设计的动机与实现
**答案**：
- **旧模型的问题**：旧版通过 `H` handler 的 `LAUNCH_ACTIVITY`、`PAUSE_ACTIVITY`、`RESUME_ACTIVITY` 等独立消息下发，服务端必须精确知道客户端当前处于哪一态，且多条 Binder 调用之间可能乱序或被插队。**本版本 `ActivityThread.H` 里已经没有 `LAUNCH_ACTIVITY` 这类常量**，取而代之的是 `EXECUTE_TRANSACTION = 159`（`core/java/android/app/ActivityThread.java` 行 2095，分发在行 2339-2347）。
- **事务化后**：服务端只声明「要做哪些回调 + 最终要到哪个状态」。见 `wm/ActivityTaskSupervisor.java` 行 907 `addCallback(LaunchActivityItem)`、行 926 `setLifecycleStateRequest(lifecycleItem)`。中间态由客户端 `TransactionExecutorHelper.getLifecyclePath`（行 64-117）自己算。
- **原子性**：一次事务在客户端 Looper 的一个 message 里跑完（行 2341 `mTransactionExecutor.execute(transaction)`），期间不会被别的生命周期消息插队。
- **可取消**：`TransactionExecutor.execute` 行 74-90 会检查 `getActivitiesToBeDestroyed()`，对已被判死刑但尚未创建的 token 直接丢弃整个事务，从根上杜绝「onDestroy 早于 onCreate」。
- **对象池复用**：所有 `XxxItem` 都实现 `ObjectPoolItem`，`obtain()`/`recycle()` 复用（`ClientLifecycleManager.scheduleTransaction` 行 48-53 在远程调用后立刻 recycle），降低启动期 GC 压力。

**面试官追问**：「那 `LaunchActivityItem` 是回调项还是终态项？」
答：**回调项**（`addCallback`，行 907）。它继承 `ClientTransactionItem` 而非 `ActivityLifecycleItem`，本身没有 `getTargetState()`。终态是同一事务里 `setLifecycleStateRequest` 塞进去的 `ResumeActivityItem`（行 922）。所以「启动到 onResume」是**一个事务**完成的，不是两次 Binder。

---

### Q2. 启动模式（launchMode）和 taskAffinity 到底在源码哪里生效？
**常考厂商**：华为 / OPPO / 字节跳动 / vivo
**考点**：能不能指出准确的代码位置，而不是背四种模式的定义
**答案**：
- **launchMode 读取点**：`wm/ActivityStarter.java` 行 2404 `setInitialState` 内，行 2433-2439 把 `mLaunchMode` 与 `LAUNCH_SINGLE_INSTANCE` / `LAUNCH_SINGLE_TASK` / `LAUNCH_SINGLE_INSTANCE_PER_TASK` 比对。
- **折算成 Intent flag**：行 2564 `computeLaunchingTaskFlags()`，行 2578 `isLaunchModeOneOf(LAUNCH_SINGLE_INSTANCE, LAUNCH_SINGLE_TASK)` 时强行补 `FLAG_ACTIVITY_NEW_TASK`。所以「singleTask 隐含 NEW_TASK」不是文档说法，是这里写死的。
- **是否复用已有任务**：行 2683 `getReusableTask()`。行 2698-2700 的 `putIntoExistingTask` 条件是 `(NEW_TASK 且非 MULTIPLE_TASK) || singleInstance || singleTask`；行 2704 还要求 `mInTask == null && mStartActivity.resultTo == null`（**这就是为什么 `startActivityForResult` 会让 singleTask 退化**）。
- **singleInstance 走特殊查找**：行 2707-2711 用 `mRootWindowContainer.findActivity(...)` 全局找唯一实例；其它情况行 2719-2720 用 `findTask(...)`。
- **taskAffinity 的实际比较点**：`wm/RootWindowContainer.java` 内部类 `FindTaskResult`（行 301），`init` 在行 314 存入 `mTaskAffinity`，真正比较在 **行 429 `task.rootAffinity.equals(mTaskAffinity)`**。注意优先级：行 412 先比 `task.realActivity` 精确匹配（`mIdealRecord`），匹配不到才退到 affinity 候选（行 434 `mCandidateRecord`）。
- **`Task.affinity` 从哪来**：`wm/Task.java` 行 1011 `affinity = info.taskAffinity;`，行 1016 `rootAffinity = affinity;`（只在根 Activity 时设定，之后不变，见行 333 注释）。

**面试官追问**：「singleInstancePerTask 和 singleTask 有什么区别，源码在哪？」
答：`ActivityStarter` 行 2724-2730：即使 affinity 命中了某个 task，只要该 task 的 **root activity 不是目标组件本身**，`intentActivity` 就被置 null，从而新建 task。即 singleInstancePerTask 要求「自己必须是任务栈根」。

---

### Q3. 为什么必须是「A.onPause → B.onCreate/onStart/onResume → A.onStop」，而不是 A 先 onStop？
**常考厂商**：小米 / 荣耀 / 美团
**考点**：生命周期时序的服务端成因
**答案**：
- **onPause 先行是被强制串行化的**：`wm/TaskFragment.java` 行 1201-1205，`resumeTopActivity` 里只要 `mResumedActivity != null` 就 `pausing |= startPausing(...)`；行 1214-1216 一旦 `pausing` 为真立刻 `return`，**不会继续 resume B**。要等客户端 `activityPaused` 回来（`ActivityClientController` 行 186-200 → `r.activityPaused(false)`）才继续。
- **onStop 后置到 idle**：A 的 `onStop` 不在 pause 流程里发，而是等 B 稳定后由客户端上报 `activityIdle`（`ActivityClientController` 行 143-152 → `mTaskSupervisor.activityIdleInternal` 行 1351）时统一处理 `mStoppingActivities`。客户端上报点在 `ActivityThread` 行 2402 `ac.activityIdle(a.token, a.createdConfig, stopProfiling)`，走的是 `Idler`（Looper 空闲回调）。
- **设计意图**：`onPause` 直接决定「新界面多久能画出来」，所以它的超时被设成极短的 `PAUSE_TIMEOUT = 500`（`wm/ActivityRecord.java` 行 420，注释原文：`this is short because it directly impacts the responsiveness of starting the next activity`）；而 `onStop` 允许慢，`STOP_TIMEOUT = 11 * 1000`（行 432）。

**面试官追问**：「有没有例外，A 的 onPause 还没回来 B 就 resume 了？」
答：有。`TaskFragment` 行 1610-1612，若新 Activity 的 `info.flags` 带 `FLAG_RESUME_WHILE_PAUSING`（清单里 `android:resumeWhilePausing="true"`），会走 `pauseImmediately = true`，允许并行。另外 A 若支持 auto-PIP（行 1604-1608 `shouldAutoPip`）会走 `enterPictureInPictureMode` 而不是普通 pause。

---

### Q4. 完整讲一遍冷启动，说清楚 AMS 和 ATMS 各自干了什么。
**常考厂商**：字节跳动 / 腾讯 / 快手
**考点**：跨进程全链路 + 两个 Service 的职责边界
**答案**（按调用顺序，每步给证据）：
1. `Activity.startActivityForResult`（`Activity.java` 行 5485）→ `Instrumentation.execStartActivity`（`Instrumentation.java` 行 1765）→ Binder 到 **ATMS**（行 1801，注意是 `ActivityTaskManager.getService()`）。
2. ATMS `startActivityAsUser` 行 1223 → `obtainStarter(...).execute()` 行 1255。
3. `ActivityStarter.execute` 行 648（行 660 打冷启动第一个埋点）→ `executeRequest` 行 848 → `startActivityUnchecked` 行 1637 → `startActivityInner` 行 1777。
4. 行 1935 `resumeFocusedTasksTopActivities` → 最终到 `ActivityTaskSupervisor.startSpecificActivity` 行 1039。
5. 进程不存在 → 行 1065 `mService.startProcessAsync(...)` → ATMS 行 4817 `PooledLambda.obtainMessage(ActivityManagerInternal::startProcess, ...)`，**这是 ATMS 反向依赖 AMS 的唯一入口**。
6. AMS 侧向 Zygote 请求 fork（Native/socket，见「边界说明」），新进程执行 `ActivityThread.main`（`ActivityThread.java` 行 7895）→ `attach` 行 7622 → 行 7632 `mgr.attachApplication(mAppThread, startSeq)`。
7. AMS `attachApplicationLocked`（`am/ActivityManagerService.java` 行 4765）→ 行 5060 `mAtmInternal.attachApplication(app.getWindowProcessController())` 拉起挂起的 Activity；行 5070 `mServices.attachApplicationLocked(...)` 拉起挂起的 Service；行 5085 `sendPendingBroadcastsLocked(app)` 补发广播。
8. ATMS 回到 `realStartActivityLocked`（行 768）组装事务，行 929 下发。
9. 客户端 `H.EXECUTE_TRANSACTION`（行 2339-2341）→ `TransactionExecutor.execute` → `performLaunchActivity`（行 3582）→ 行 3662 `activity.attach(...)` → 行 3691/3693 `callActivityOnCreate` → 行 3703 `r.setState(ON_CREATE)`。
10. `handleResumeActivity`（行 4864）行 4935 `wm.addView(decor, l)` 把 DecorView 交给 WindowManager，此时才创建 `ViewRootImpl` 并开始真正绘制。

**职责边界一句话**：ATMS 管「Activity/Task/窗口容器」，AMS 管「进程、Service、广播、Provider、oomAdj」。

**面试官追问**：「为什么 `startProcessAsync` 要用 Handler 异步？」
答：ATMS 行 4815-4816 注释写死了原因——`Post message to start process to avoid possible deadlock of calling into AMS with the ATMS lock held`。ATMS 持 `mGlobalLock`，AMS 有自己的 `ActivityManagerGlobalLock`，同步互调会形成锁序反转。

---

### Q5. AMS 为什么要拆出 ATMS？拆完以后 AMS 还剩什么？
**常考厂商**：华为 / 小米 / OPPO
**考点**：架构演进理解
**答案**：
- **证据一：AMS 的 Activity 接口全成了转发壳。** `am/ActivityManagerService.java` 行 3183-3188 `startActivity` 方法体只有一行 `return mActivityTaskManager.startActivity(...)`；行 3191-3197 的 `startActivityWithFeature` 同理。
- **证据二：数据结构整体搬家。** `am/` 目录下**不存在** `ActivityRecord.java` / `ActivityStack.java` / `TaskRecord.java` / `ActivityStackSupervisor.java`；它们在 `wm/` 下分别对应 `ActivityRecord.java` / `Task.java`+`TaskFragment.java` / `ActivityTaskSupervisor.java`。
- **证据三：启动顺序体现依赖方向。** AMS 构造方法（行 2399）签名就是 `ActivityManagerService(Context systemContext, ActivityTaskManagerService atm)`，行 2502 `mAtmInternal = LocalServices.getService(ActivityTaskManagerInternal.class)`。ATMS 必须先起。
- **拆分动机**：Activity 与窗口（WMS）耦合极深（转场动画、多窗口、Configuration、显示区域），放在 `wm` 包可以和 `DisplayContent`、`WindowContainer` 共用同一把 `mGlobalLock`，避免 AMS 锁与 WMS 锁的跨锁调用。
- **AMS 剩下的**：进程管理（`ProcessList`、`OomAdjuster`）、`ActiveServices mServices`（行 1130，构造于行 2463）、广播队列、ContentProvider、UserController、电量与内存统计。

**面试官追问**：「ATMS 和 AMS 是同一个进程吗？怎么互相调用？」
答：同一个 `system_server` 进程。互调不走 Binder，走 `LocalServices` 注册的内部接口：AMS→ATMS 用 `ActivityTaskManagerInternal mAtmInternal`（AMS 行 2502、5060），ATMS→AMS 用 `ActivityManagerInternal mAmInternal`（ATMS 行 356）。

---

### Q6. `onSaveInstanceState` 到底在 onPause 前还是 onStop 后？
**常考厂商**：小米 / vivo / 美团
**考点**：版本差异 + 源码定位
**答案**：三分支，全在 `core/java/android/app/ActivityThread.java`：
- **pre-Honeycomb（API < 11）**：在 `onPause` **之前**。行 5080-5083：`final boolean shouldSaveState = !r.activity.mFinished && r.isPreHoneycomb(); if (shouldSaveState) callActivityOnSaveInstanceState(r);`，随后行 5085 才 `performPauseActivityIfNeeded`。
- **Honeycomb ~ API 27**：在 `onStop` **之前**。行 5229-5237 `callActivityOnStop`：`if (shouldSaveState && isPreP) callActivityOnSaveInstanceState(r);` 然后行 5240 `r.activity.performStop(...)`。
- **API 28 (P) 及以后**：在 `onStop` **之后**。行 5253-5255：`if (shouldSaveState && !isPreP) callActivityOnSaveInstanceState(r);`，此时行 5251 已经 `r.setState(ON_STOP)`。
- 触发条件还要求 `r.state == null`（行 5232），即本轮还没存过。

**面试官追问**：「finish() 掉的 Activity 会不会调 onSaveInstanceState？」
答：不会。行 5232 的条件含 `!r.activity.mFinished`；而 `handlePauseActivity` 行 5075-5077 里 `if (finished) r.activity.mFinished = true;` 会提前把标记打上。

---

### Q7. 进程被系统杀掉后再回来，Activity 状态是怎么恢复的？
**常考厂商**：华为 / 荣耀 / 快手
**考点**：icicle 的存放位置与传递路径
**答案**：
- **保存**：客户端 `callActivityOnSaveInstanceState`（`ActivityThread.java` 行 5848-5856）把 Bundle 存进 `r.state`，随后通过 `PendingTransactionActions` 行 143 `ActivityClient.getInstance().activityStopped(...)` 上报服务端。
- **服务端落库**：`wm/ActivityClientController.java` 行 203-227 `activityStopped(token, icicle, persistentState, description)` → 行 227 `r.activityStopped(icicle, persistentState, description)`，Bundle 保存在 `ActivityRecord` 里（进程死了 `ActivityRecord` 仍在 ATMS 中存活，这是能恢复的根本原因）。
- **回传**：重建时 `wm/ActivityTaskSupervisor.java` 行 914 把 `r.getSavedState(), r.getPersistentSavedState()` 塞进 `LaunchActivityItem`。
- **客户端还原**：`ActivityThread.performLaunchActivity` 行 3690-3693，`r.isPersistable()` 决定调 `callActivityOnCreate(activity, r.state, r.persistentState)` 还是 `callActivityOnCreate(activity, r.state)`。
- **特殊保障**：`ActivityClientController` 行 232-241，如果是 `RESTARTING_PROCESS` 触发的重启，会先收到 icicle 再 `killProcess`，注释明写「in order to let the foreground activity can be restarted with its saved state」。

**面试官追问**：「为什么 `onSaveInstanceState` 里不能放大对象？」
答：`ActivityTaskSupervisor.java` 行 892 有 `logIfTransactionTooLarge(r.intent, r.getSavedState())` —— Bundle 要经 Binder 事务传输，超出 Binder buffer（默认 1MB 每进程）会抛 `TransactionTooLargeException`。

---

### Q8. Activity 和 Window / ViewRootImpl 是在哪一步接上的？
**常考厂商**：字节跳动 / 腾讯 / 大疆
**考点**：视图体系与生命周期的衔接点
**答案**：
- **Window 的创建**在 `Activity.attach` 里（由 `ActivityThread.performLaunchActivity` 行 3662-3666 调用），此时只有 `PhoneWindow`，**没有 ViewRootImpl**。
- `onCreate` 里 `setContentView` 只是把布局塞进 `DecorView` 的 content 容器，**依然没有 ViewRootImpl，界面不可见**。
- **真正接上是在 `handleResumeActivity`**（`ActivityThread.java` 行 4864）：行 4873 先 `performResumeActivity`（走完 `onResume`），行 4902-4908 取 `r.window = r.activity.getWindow()`、`decor = r.window.getDecorView()`，并先 `decor.setVisibility(View.INVISIBLE)`；行 4916 设 `l.type = TYPE_BASE_APPLICATION`；**行 4932-4935 `if (a.mVisibleFromClient) { a.mWindowAdded = true; wm.addView(decor, l); }`** —— `WindowManagerImpl.addView` 内部才 new 出 `ViewRootImpl` 并 `setView`，从此开始 measure/layout/draw。
- 所以「onResume 时界面还没画出来」这个结论有源码依据：`addView` 在 `performResumeActivity` **之后**。
- 复用窗口的场景（`r.mPreserveWindow`）走行 4920-4931 的 `impl.notifyChildRebuilt()` 而不重新 `addView`。

**面试官追问**：「那第一帧什么时候算完成？」
答：`addView` 后由 `ViewRootImpl` 走 Choreographer 的 doFrame；服务端侧的完成信号是 `ActivityMetricsLogger`（起点在 `ActivityStarter.execute` 行 660 `notifyActivityLaunching`），最终打出 `Displayed` 日志。

---

### Q9. `onNewIntent` 什么时候一定会调，什么时候不会？
**常考厂商**：小米 / OPPO / 美团
**考点**：deliverNewIntent 的分支条件
**答案**：
- **前提**：必须走到复用分支。触发点有三处，都在 `wm/ActivityStarter.java`：行 2226（`deliverToCurrentTopIfNeeded` 内，即 singleTop 命中栈顶）、行 2277 / 2309 / 2329（`recycleTask` 内，clearTop、singleTask 复用等）。全部收敛到行 2888 `deliverNewIntent(...)` → 行 2894 `activity.deliverNewIntentLocked(...)`。
- **投递时机分两种**（`wm/ActivityRecord.java` 行 4660-4693）：
  - 目标处于 `RESUMED` 或 `PAUSED`，或「设备休眠且它是栈顶」，且进程还在 —— **立即**下发 `NewIntentItem`（行 4681-4682）。
  - 否则 `unsent` 为真，走行 4691 `addNewIntentLocked(rintent)` **暂存**，等下次启动/恢复时随事务带过去（`ActivityTaskSupervisor` 行 915 的 `newIntents` 参数，或 `TaskFragment` 行 1435-1438 resume 时 `addCallback(NewIntentItem...)`）。
- **`onNewIntent` 后会不会补 `onResume`**：看 `NewIntentItem.getPostExecutionState()`（行 48-49）`return mResume ? ON_RESUME : UNDEFINED`。`mResume` 在行 4682 传的是 `mState == RESUMED`。所以**原本就是 RESUMED 的 Activity，收到 onNewIntent 后会再走一遍 onResume**（因为 `TransactionExecutor.executeCallbacks` 行 142-147 会为 `postExecutionState != UNDEFINED` 的回调项 `cycleToPath`）。
- **不会调的情况**：新建实例（走 `onCreate` 而非 `onNewIntent`）；`standard` 模式且未命中复用条件。

**面试官追问**：「singleTop 的 Activity 用 `startActivityForResult` 启动自己，还会走 onNewIntent 吗？」
答：不会走复用。`ActivityStarter` 行 2704 `putIntoExistingTask &= mInTask == null && mStartActivity.resultTo == null;` —— `resultTo` 非空直接放弃复用已有任务；`deliverToCurrentTopIfNeeded`（行 2191）内部也有 result 相关排除逻辑。

---

### Q10. Activity 泄漏时，AMS/ATMS 侧持有引用吗？dumpsys 为什么能看到已 finish 的 Activity？
**常考厂商**：字节跳动 / 快手 / 腾讯
**考点**：服务端与客户端两套记录的区别
**答案**：
- **服务端持有的是 `ActivityRecord`（`wm/ActivityRecord.java`），不是你的 `Activity` 对象**。跨进程只传 `IBinder token`（`ActivityRecord.forTokenLocked(token)`，见 `ActivityClientController` 行 148、190），所以**服务端不可能造成应用侧 Activity 泄漏**。
- **客户端持有点**：`ActivityThread.performLaunchActivity` 行 3636-3638 `synchronized (mResourcesManager) { mActivities.put(r.token, r); }`，行 3689 `r.activity = activity`。`mActivities` 是进程内的强引用表，**正常在 `handleDestroyActivity`（行 5510）里移除**。如果你的静态变量/单例/Handler 持有 Activity，`mActivities` 移除了也没用。
- **`mActivitiesToBeDestroyed`**：`TransactionExecutor.execute` 行 74-76 用到，记录「已请求 destroy 但事务尚未跑完」的 token，也是短生命周期。
- **dumpsys 能看到 finishing 的 Activity**：因为 `ActivityRecord` 在 `Task` 里要等 `activityDestroyed`（`ActivityClientController` 行 248）回报或 `DESTROY_TIMEOUT = 10 * 1000`（`ActivityRecord` 行 436）到期后才彻底移除。
- **排查手段**：`adb shell dumpsys activity activities` 看 `ActivityRecord` 数量是否只增不减；应用侧用 LeakCanary 看 `mActivities` 之外的引用链。

**面试官追问**：「那 `Context` 泄漏和 `Activity` 泄漏在源码上有什么区别？」
答：`Activity` 本身就是 `ContextWrapper`，它的 `mBase` 是 `ContextImpl`（`ActivityThread.performLaunchActivity` 行 3661 `appContext.setOuterContext(activity)` 建立了 `ContextImpl → Activity` 的反向引用）。所以持有一个 Activity 的 `ContextImpl` 等价于持有 Activity，这是 `getApplicationContext()` 被反复强调的原因。

---

## 5. 新手阅读指引

### 阶段一：先鸟瞰，确认「谁管什么」

#### 第 1 步：确认 AMS 已经不管 Activity，并建立「旧名 → 新名」映射
- **读什么**：`am/ActivityManagerService.java` 行 3183-3197；`ls` 一下 `am/` 目录；`wm/TaskFragment.java` 行 1118（`resumeTopActivity`）、行 1552（`startPausing`）、行 1460 与 1593 的日志字符串。
- **为什么读**：网上 90% 的 AMS 文章基于 Android 8/9，会让你在 `am` 包里找 `ActivityStack`，找不到会怀疑人生；而 `TaskFragment` 里旧方法名只残留在日志串里，最容易误判。
- **答案要点**：
  1. `AMS.startActivity` 方法体只有一行转发到 `mActivityTaskManager.startActivity(...)`；真正的 Binder 服务端是 `ActivityTaskManagerService`（行 306）。
  2. `am/` 目录下没有 `ActivityRecord.java`、`ActivityStack.java`、`TaskRecord.java`、`ActivityStackSupervisor.java`。
  3. 映射：`ActivityStack` → `Task` + `TaskFragment`（resume/pause 在后者）；`ActivityStackSupervisor` → `ActivityTaskSupervisor`；`TaskRecord` → `Task`（`affinity` 在行 332-333）。
  4. AMS 通过行 2502 的 `mAtmInternal` 调 ATMS；ATMS 通过 `mAmInternal`（行 356）反向调 AMS。
- **自测问题**：`startPausingLocked` 在本版本还存在吗？（答：作为方法名不存在，只作为 `ProtoLog` 的 reason 字符串出现在 `TaskFragment.java` 行 1593；方法名是 `startPausing`，行 1552。）

### 阶段二：跟主链路走一遍

#### 第 3 步：客户端到服务端的三跳
- **读什么**：`core/java/android/app/Activity.java` 行 5485-5497 → `core/java/android/app/Instrumentation.java` 行 1765-1810 → `wm/ActivityTaskManagerService.java` 行 1189-1257。
- **为什么读**：搞清楚「为什么 Hook `Instrumentation` 能拦截所有 Activity 启动」，以及 Binder 到底连的是哪个服务。
- **答案要点**：
  1. 所有 `startActivity` 重载最终都进 `startActivityForResult`（行 5485），而它一定过 `mInstrumentation.execStartActivity`（行 5490）。
  2. `Instrumentation` 行 1773-1796 的 `mActivityMonitors` 循环是测试框架（和插件化 Hook）的拦截点。
  3. 行 1801 用的是 `ActivityTaskManager.getService()`，服务名是 `activity_task`，不是 `activity`。
  4. ATMS 行 1243-1255 用 Builder 模式 `obtainStarter(...).setXxx(...).execute()`，一次启动一个 `ActivityStarter` 实例（可复用池）。
- **自测问题**：为什么插件化框架都 Hook `Instrumentation` 而不是 Hook `AMS` 的 Binder 代理？（答：因为行 5490 是唯一必经点，且是纯 Java 层同进程调用，比替换 Binder 代理稳定。）

#### 第 4 步：ActivityStarter 的三层递进
- **读什么**：`wm/ActivityStarter.java` 行 648-702（execute）、行 1637-1673（startActivityUnchecked）、行 1777-1855 与 1935（startActivityInner）。
- **为什么读**：这是整个 Activity 启动最难也最值钱的一段，所有启动模式问题都在这里落地。
- **答案要点**：
  1. `execute`（行 648）负责埋点（行 660）、`resolveActivity`（行 669）、加 `mGlobalLock`，然后调 `executeRequest`（行 702）。
  2. `startActivityUnchecked`（行 1637）只负责包一层 Shell 转场（行 1650）和 `deferWindowLayout` / `continueWindowLayout`（行 1659 / 1668）。
  3. `startActivityInner`（行 1777）才是决策中枢：`setInitialState`（1782）→ `computeLaunchingTaskFlags`（1785）→ `getReusableTask`（1804）→ `recycleTask`（1839）或 `mAddingToTask = true`（1844）→ `deliverToCurrentTopIfNeeded`（1851）→ `resumeFocusedTasksTopActivities`（1935）。
  4. 判断「新建任务」的那一行是 1816：`final boolean newTask = targetTask == null;`。
- **自测问题**：`recycleTask` 和 `deliverToCurrentTopIfNeeded` 分别对应哪些启动模式？（答：前者对应 singleTask / clearTop / singleInstance 的任务复用，后者对应 singleTop 在栈顶被复用。）

#### 第 5 步：进程分流与事务组装
- **读什么**：`wm/ActivityTaskSupervisor.java` 行 1039-1068、行 901-929；`wm/ActivityTaskManagerService.java` 行 4808-4824。
- **为什么读**：这是「冷启动 vs 热启动」在源码里的唯一分岔口。
- **答案要点**：
  1. 分流条件就一行：行 1045 `if (wpc != null && wpc.hasThread())`。`hasThread()` 表示进程已经 `attachApplication` 过。
  2. 热启动直接 `realStartActivityLocked`（行 1047）；冷启动 `startProcessAsync`（行 1065）。
  3. 事务组装三步：`ClientTransaction.obtain`（行 902）、`addCallback(LaunchActivityItem)`（行 907）、`setLifecycleStateRequest(ResumeActivityItem 或 PauseActivityItem)`（行 922/924/926），最后 `scheduleTransaction`（行 929）。
  4. `startProcessAsync` 用 Handler 异步的原因写在行 4815-4816 注释里：避免持 ATMS 锁调 AMS 死锁。
- **自测问题**：`andResume` 为 false 时终态是什么？（答：`PauseActivityItem`，行 924，即「创建但不可见」，典型场景是后台任务里预热的 Activity。）

### 阶段三：抠客户端状态机细节

#### 第 6 步：TransactionExecutor 怎么补齐中间态
- **读什么**：`core/java/android/app/servertransaction/TransactionExecutor.java` 行 69-100、行 104-149、行 205-249；`TransactionExecutorHelper.java` 行 64-117；`ActivityLifecycleItem.java` 行 43-51。
- **为什么读**：理解「为什么服务端只发一个 ResumeActivityItem，客户端却依次走了 onCreate/onStart/onResume」。
- **答案要点**：
  1. 状态是**有序整数**：`ON_CREATE=1 < ON_START=2 < ON_RESUME=3 < ON_PAUSE=4 < ON_STOP=5 < ON_DESTROY=6`，`ON_RESTART=7` 是中间态（`ActivityLifecycleItem.java` 行 43-51）。
  2. `getLifecyclePath` 升序时逐级 +1（Helper 行 84-86）；降序不能直接倒着走，要么走 `ON_RESTART` 分支（行 92-104），要么 destroy 后重建（行 105-115）。
  3. 两个硬编码特例：`ON_START → ON_STOP` 直接跳（行 78-81）；`ON_PAUSE → ON_RESUME` 直接跳（行 89-91）。
  4. `execute` 分两段：`executeCallbacks`（行 95）跑所有回调项，`executeLifecycleState`（行 97）跑终态项；终态项前会先 `cycleToPath(..., excludeLastState=true)`（行 173），把最后一跳留给带参数的终态项自己执行（行 176）。
- **自测问题**：为什么 `onRestart` 只在「从 STOP 回到 START 及以上」时出现？（答：`getLifecyclePath` 行 100 是全源码中唯一往序列里 `add(ON_RESTART)` 的地方，且只在 `start <= ON_STOP && finish >= ON_START` 分支里。）

#### 第 7 步：状态回报与超时
- **读什么**：`servertransaction/PauseActivityItem.java` 行 43-65；`wm/ActivityClientController.java` 行 143-245；`wm/ActivityRecord.java` 行 417-436。
- **为什么读**：搞清楚服务端如何知道客户端「做完了」，以及做不完会怎样。
- **答案要点**：
  1. 回报发生在 `postExecute` 而不是 `execute`（`PauseActivityItem` 行 58-65），即 `onPause` 真正执行完才回报。
  2. `activityPaused`（行 186）撤销 pause 超时并推进 resume；`activityStopped`（行 203）带上 icicle；`activityIdle`（行 143）在客户端 Looper 空闲时上报，是 `onStop` 与资源清理的触发点。
  3. 超时数值：`PAUSE_TIMEOUT = 500`（行 420）、`STOP_TIMEOUT = 11 * 1000`（行 432）、`DESTROY_TIMEOUT = 10 * 1000`（行 436）、`IDLE_TIMEOUT = 10 * 1000 * HW_TIMEOUT_MULTIPLIER`（`ActivityTaskSupervisor.java` 行 177）。
  4. `STOP_TIMEOUT` 注释（行 425-431）说明它被刻意设成比 ANR 超时早 1 秒，好让问题以 ANR 形式暴露而不是 Surface 丢失。
- **自测问题**：`onPause` 里写死循环 3 秒会发生什么？（答：超过 `PAUSE_TIMEOUT = 500` 服务端会强行认为 pause 完成继续 resume 新 Activity，用户观感是「点了没反应然后突然跳过去」，但不一定 ANR。）

### 阶段四：动手验证

- `adb shell dumpsys activity activities` —— 看 `Task` / `ActivityRecord` 层级、`state=RESUMED/PAUSED/STOPPED`、`affinity`。改 `launchMode` 前后各 dump 一次做 diff，对照第 4 步的 `getReusableTask`。
- `adb shell dumpsys activity top` —— 只看栈顶 Activity 详情；`adb shell dumpsys activity processes` —— 看进程与 oomAdj，验证第 5 步的分流。
- `adb shell am start -W -n 包名/.类名` —— 打印 `ThisTime` / `TotalTime` / `WaitTime`，数据源正是 `ActivityStarter.execute` 行 660 的 `notifyActivityLaunching` 埋点。
- `adb shell am start -f 0x10000000 -n 包名/.类名` —— 手动加 `FLAG_ACTIVITY_NEW_TASK`，对照 `computeLaunchingTaskFlags`（行 2564）。
- `adb logcat -s ActivityTaskManager ActivityManager` —— 观察 `START u0 {...}` 与 `Displayed ...`。

---

## 6. 边界说明

### 深入分析（与本功能强耦合）

1. **Binder 跨进程与事务回收**：`Instrumentation` 行 1801 与 `ClientLifecycleManager` 行 47 `transaction.schedule()` 都是 Binder 调用。`ClientLifecycleManager.scheduleTransaction` 行 48-53 有个易忽略的判断：只有 `!(client instanceof Binder)`（真跨进程）才 `recycle()`；若目标就在 `system_server` 内，事务对象会被同步执行的客户端继续使用，提前回收会清空数据。
2. **事务大小受 Binder buffer 限制**：`ActivityTaskSupervisor` 行 892 `logIfTransactionTooLarge(r.intent, r.getSavedState())`。`Intent` extras 与 `savedInstanceState` 共用同一个事务，共享每进程约 1MB 的 Binder 缓冲区。
3. **窗口层衔接**：`ActivityThread.handleResumeActivity` 行 4935 `wm.addView(decor, l)` 是 Activity 与 WindowManager 的唯一衔接点，`ViewRootImpl` 的创建、`Surface` 申请、与 WMS 的 `IWindowSession` 通信均由此开始。本文只描述调用点，不展开 WMS。
4. **ATMS 与 AMS 的锁模型**：ATMS 用 `mGlobalLock`（与 WMS 共用），AMS 用自己的锁；互调一律走 `LocalServices` 的 Internal 接口，且 ATMS→AMS 方向刻意异步化（ATMS 行 4817 `PooledLambda` + `mH`）。

### 简要说明（弱相关，只点到为止）

- **Zygote fork**：AMS `startProcess` 通过 socket 请求 Zygote fork。属 Native/IPC 细节，本文只标注它是冷启动第 6 步。
- **PackageManagerService**：`ActivityStarter.execute` 行 669 `mRequest.resolveActivity(mSupervisor)` 走 PMS 解析出 `ActivityInfo`；本文只用其结果（`applicationInfo.uid`、`info.taskAffinity`）。
- **SurfaceFlinger / Choreographer**：第一帧上屏由它们负责，不在本文范围。
- **Shell 转场**：`ActivityStarter` 行 1649-1657 创建 `Transition`，动画实际由 SystemUI 的 Shell 进程播放。
- **厂商定制**：本份源码含 MTK 与 OEM 注入点，如 `wm/TaskFragment.java` 行 1207-1212 的 `mAtmService.mAmsExt.onBeforeActivitySwitch(...)`、`wm/ActivityClientController.java` 行 157-159 与 193-195 的 `mAmsExt` 回调、`ActivityThread.handleResumeActivity` 行 4909-4918 的屏保窗口类型定制。**这些不是 AOSP 原生逻辑**，面试作答时不要引用。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: Activity 生命周期管理"]
    ATMS["ATMS 决策与任务管理"]
    AS["ActivityStarter 启动决策"]
    SUP["ActivityTaskSupervisor 协调"]
    CLM["ClientLifecycleManager 事务投递"]
    AMS["ActivityManagerService 进程启动"]
    WMS["WindowManagerService 窗口与 Surface"]
    PKMS["PackageManagerService 组件解析"]
    AT["ActivityThread 客户端执行"]
    INS["Instrumentation 客户端拦截"]
    ATMS -->|持有并调用| AS
    AS -->|协调任务与窗口| SUP
    SUP -->|组装 ClientTransaction| CLM
    SUP -->|进程不存在时请求| AMS
    ATMS -->|共享 mGlobalLock| WMS
    AS -->|resolveActivity 查询| PKMS
    CLM -->|scheduleTransaction Binder| AT
    ACT2["Activity 调用方"] -->|execStartActivity| INS
    INS -->|Binder activity_task| ATMS
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| ActivityTaskManagerService | Activity 栈/任务/窗口容器的总入口；AMS 已把 Activity 全权委托给它 | frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java | 启动入口、`mGlobalLock`、与 WMS 协作 |
| ActivityStarter | 启动模式、任务复用、权限校验的决策中枢 | .../wm/ActivityStarter.java | `execute` → `executeRequest` → `startActivityInner` 决策链 |
| ActivityTaskSupervisor | 跨组件协调：进程分流、事务组装、状态回报收口 | .../wm/ActivityTaskSupervisor.java | `startSpecificActivity`、`realStartActivityLocked` |
| ClientLifecycleManager | 事务对象池与下发通道 | .../wm/ClientLifecycleManager.java | `scheduleTransaction`、obtain/recycle 池 |
| ActivityManagerService | 冷启动建进程的唯一反向依赖点 | .../am/ActivityManagerService.java | `attachApplicationLocked`、进程创建 |
| WindowManagerService | 窗口 token、Surface、ViewRootImpl 衔接 | .../wm/WindowManagerService.java | `addView` 后的窗口管理 |
| PackageManagerService | Intent 解析、ActivityInfo/权限查询 | .../pm/PackageManagerService.java | `resolveActivity` 提供组件信息 |
| ActivityThread / TransactionExecutor | 客户端执行生命周期事务 | frameworks/base/core/java/android/app/ActivityThread.java、.../servertransaction/TransactionExecutor.java | 状态机补齐、生命周期方法调用 |

### 7.3 逐模块业务说明

**ActivityTaskManagerService + ActivityStarter（服务端决策层）**：ATMS 是本模块的「大脑」，但它不亲自做决策——`startActivityAsUser`（行 1223）用 Builder 模式 `obtainStarter(...).execute()`（行 1255）把一次启动交给一个 `ActivityStarter` 实例。`ActivityStarter` 负责权限校验（`executeRequest`，行 702）、启动模式与任务复用（`startActivityInner`，行 1777）。**业务边界：ATMS 管「启动策略」，具体怎么算任务/复用由 ActivityStarter 承担。**

**ActivityTaskSupervisor + ClientLifecycleManager（协调与投递层）**：`ActivityTaskSupervisor` 是服务端的「调度员」——`startSpecificActivity`（行 1039）决定热/冷启动分流；`realStartActivityLocked`（行 902-929）组装 `ClientTransaction`（回调项 + 终态项）。`ClientLifecycleManager` 只负责「发出去」：`scheduleTransaction`（行 47）走 Binder，同进程则不 recycle（行 48-53）。**业务边界：Supervisor 管「组装什么」，LifecycleManager 管「怎么发」。**

**ActivityManagerService（进程启动方）**：本模块只在冷启动时反向依赖 AMS——`startProcessAsync`（ATMS 行 4808-4824）用 `PooledLambda` 异步调 `ActivityManagerInternal::startProcess`，进程起来后 `attachApplication` 回调 `mAtmInternal.attachApplication`（AMS 行 5060）把挂起的 Activity 拉起来。**业务边界：AMS 管「进程生老病死」，ATMS 管「Activity 怎么跑」；且 ATMS→AMS 必须异步以避免持锁死锁（行 4815-4816 注释）。**

**WindowManagerService（窗口层）**：`handleResumeActivity`（ActivityThread 行 4864）行 4935 `wm.addView(decor, l)` 是本模块与 WMS 的唯一衔接点，此后才创建 `ViewRootImpl` 开始绘制。ATMS 与 WMS 共用 `mGlobalLock`。**业务边界：Activity 状态机归本模块，窗口/Surface 生命周期归 WMS。**

**PackageManagerService 与 Instrumentation（两端配角）**：服务端 PKMS 提供 `resolveActivity`（`ActivityStarter` 行 669）的组件解析；客户端 `Instrumentation.execStartActivity`（行 5490）是测试框架与插件化的统一拦截点。

**与其它专题的衔接**：冷启动建进程详见 `ams/06_process`；`systemReady` 启动 Home 详见 `ams/01_launch`；`onNewIntent` 涉及广播/后台限制详见 `ams/04_broadcast` 与 `ams/10_fgs_bgstart`；ANR 相关见 `ams/08_error_anr`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「AMS 管 Activity 生命周期」——本版本已不成立**：`am/` 目录下没有 `ActivityRecord`/`ActivityStack`/`TaskRecord`，全在 `wm/` 包。按老博客找类必然落空。
2. **「onNewIntent 之后一定补 onResume」——有条件**：只有原本是 `RESUMED` 才补（`NewIntentItem.getPostExecutionState` 行 48-49 返回 `mResume ? ON_RESUME : UNDEFINED`）。`PAUSED` 态收到则返回 `UNDEFINED`。
3. **「onSaveInstanceState 在 onStop 之后」——只对 API 28+**：`ActivityThread` 行 5080（pre-H）、行 5229（H~P）、行 5253（P+）三处分支，面试答「一律在 onStop 后」会被追问翻车。
4. **服务端不持有你的 Activity 对象**：只持有 `ActivityRecord` 与 `IBinder token`，所以「AMS 侧造成 Activity 泄漏」是伪命题；泄漏点全在客户端（`ActivityThread.mActivities` 强引用表 + 你的静态引用）。
5. **`onPause` 超时极短（500ms）是有意为之**：它直接影响新界面出帧速度（`ActivityRecord.java:420` 注释），不是随便定的数。

### 8.2 调试命令（本基线真实可用）

```bash
# 看 Task / ActivityRecord 层级与 state、affinity
adb shell dumpsys activity activities
# 只看栈顶 Activity
adb shell dumpsys activity top
# 冷启动耗时（数据源是 ActivityStarter.execute 行 660 的埋点）
adb shell am start -W -n 包名/.类名
# 手动加 NEW_TASK flag 对照 computeLaunchingTaskFlags
adb shell am start -f 0x10000000 -n 包名/.类名
# 观察启动与 Displayed 日志
adb logcat -s ActivityTaskManager ActivityManager
```

### 8.3 版本差异（本基线现状）

- **Android 10+ 事务化**：`ActivityThread.H` 已无 `LAUNCH_ACTIVITY`/`RESUME_ACTIVITY` 消息常量，统一走 `EXECUTE_TRANSACTION=159`（行 2095）。
- **Android 10 拆分 ATMS**：本基线已拆分，`startActivity` 客户端直连 `"activity_task"`。
- **Android 13 新增**：SDK Sandbox uid 校验（ATMS 行 1229-1237）、`singleInstancePerTask` 启动模式（`ActivityStarter` 行 2724-2730）。
- **本基线含厂商定制**：`mAmsExt` 回调穿插在 `TaskFragment`、`ActivityClientController`、`handleResumeActivity` 中，非 AOSP 原生，对照社区文章时需剔除。

### 8.4 面试陷阱速查

- 问「冷启动谁建进程」→ 答 ATMS 经 `ActivityManagerInternal::startProcess` 异步请求 AMS，强调异步原因（锁序）是加分项。
- 问「事务里 LaunchActivityItem 是回调还是终态」→ 回调项（`addCallback` 行 907），终态是 `ResumeActivityItem`（行 922），一个事务完成「create→resume」。
- 问「为什么 A.onPause 没回来 B 不 resume」→ `TaskFragment.resumeTopActivity` 行 1214-1216 `pausing` 为真直接 return，除非 `resumeWhilePausing`（行 1610-1612）。
- 问「singleTask 用 startActivityForResult 会怎样」→ 行 2704 `putIntoExistingTask &= resultTo == null`，`resultTo` 非空直接不复用，即「退化」。

### 8.5 与其它专题衔接

- 冷启动 Zygote fork 与 `attachApplication`：详见 `ams/06_process`。
- `systemReady` 中 Home 启动与 ATMS 依赖：详见 `ams/01_launch`。
- 后台启动限制对启动路径的影响：详见 `ams/10_fgs_bgstart`。
- ANR 中 Input 超时与生命周期超时的关系：详见 `ams/08_error_anr`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Activity 六个生命周期回调的基本概念；Activity 由系统管理、由栈组织 | 不看本文能说出「onCreate→onStart→onResume→onPause→onStop→onDestroy」的大致顺序 | 答不出先补 1.1 与 1.2 |
| 最近发展区（借力可学会） | `ClientTransaction` 事务模型（回调项 + 终态项）、ATMS 管栈而 AMS 只管进程、`TransactionExecutor` 客户端状态机补齐、`startSpecificActivity` 冷热分流、`activityPaused`/`activityIdle`/`activityStopped` 回报与超时 | 借助 2.1-2.7 的代码锚点与 3.1 时序图，能复述一次冷启动和一次 A→B 切换的完整往返 | 先看 2.0 的图 → 合上文档口述主链 → 只卡壳处回看对应小节与行号 |
| 超出当前区（暂不要求） | `ViewRootImpl` 的 measure/layout/draw、WMS 与 SurfaceFlinger 首帧合成、Zygote fork 的 Native 实现、厂商 `mAmsExt` 定制钩子 | 知道它们属于 WMS/Choreographer/Zygote 边界即可，不要求能改 | 读第 6 章边界说明；后续看 `ams/06_process` 与 WMS 专题 |

**先行组织者（读前 30 秒）**：把一次生命周期切换想成「写流程单」——服务端（ATMS）是导演，不逐条喊口令，而是写一张单子交给演员自己的执行者：单子上写「要做哪些动作」（回调项）和「最终停在哪个动作」（终态项），执行者按状态机自己补齐中间动作；演员做完回报，导演手里还有一张超时表兜底。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `ActivityTaskSupervisor.java` 行 902-929：组事务——行 907 `addCallback(LaunchActivityItem...)`、行 926 `setLifecycleStateRequest`、行 929 `scheduleTransaction`。
2. `ActivityTaskSupervisor.java` 行 1045 `if (wpc != null && wpc.hasThread())` 与行 1065 `startProcessAsync`：热/冷启动的唯一分流口。
3. `TransactionExecutorHelper.java` 行 64-117 的 `getLifecyclePath` 与 `ActivityLifecycleItem.java` 行 43-51 的状态常量（`ON_CREATE=1` 到 `ON_RESTART=7`）。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Binder、`ClientTransaction`、状态机这些词，把「点开一个新页面时，旧页面和新页面怎么按顺序换场」讲明白。

**我的 30 秒人话版**：
> 手机里页面像舞台上的演员：新演员上台前，旧演员要先鞠躬退到台边（`onPause`）。导演（ATMS）不一个个喊口令，而是写一张流程单：上面写「要做哪些动作」和「最后停在哪个动作」，一次性交给演员自己的执行者。执行者按规则把中间缺的动作补齐——比如单子写「直接站到舞台中央（`onResume`）」，它会先把「亮相（`onStart`）」「登台（`onCreate`）」补上。流程单一次跑完不会被插队；如果这个演员已被判下场但还没登台，整张单子作废。演员没到场，导演就找人事（AMS）先招人（建进程）。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 只写「最后站到舞台中央」，怎么保证前面的动作都做了 | `getLifecyclePath`（`TransactionExecutorHelper.java` 行 64-117）按有序整数逐级 `+1`；`TransactionExecutor.performLifecycleSequence` 行 205-249 用 `switch` 落到 `handleLaunchActivity`/`handleStartActivity`/`handleResumeActivity` | 状态是有序整数（`ActivityLifecycleItem.java` 行 43-51），服务端只给目标态，客户端算路径 |
| 旧演员没退场，新演员怎么不能直接上 | `TaskFragment.resumeTopActivity` 行 1214-1216 一旦 `pausing` 为真直接 `return`；等 `PauseActivityItem.postExecute` 行 64 回报 `activityPaused`（`ActivityClientController` 行 192）才继续 | 不是靠「等」，是服务端在 pause 未回报前根本不发 B 的 resume |
| 旧演员为什么退场后还留在台上 | `onStop` 延迟到客户端 Looper 空闲时上报 `activityIdle`（`ActivityClientController` 行 143-152），由 `mTaskSupervisor.activityIdleInternal` 统一处理 `mStoppingActivities` | `onPause` 决定新界面多久能出来，`onStop` 后置到新界面稳定之后 |

**本轮过关标准**：合上文档，能用「流程单 + 补齐动作」讲清一次冷启动和一次 A→B 切换，并说出「谁决定（ATMS）、谁执行（客户端 `TransactionExecutor`）、谁回报（`activityPaused`/`activityIdle`）」三者的分工。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么要把生命周期做成 `ClientTransaction` 事务，而不是一个个 Binder 调用？
   - **答**：旧模型服务端必须精确知道客户端当前处于哪一态，且多条 Binder 调用可能乱序或被插队；事务化后服务端只声明「回调项 + 终态项」，中间态由客户端 `getLifecyclePath` 自算；一次事务在客户端 Looper 的一个 message 里跑完（`ActivityThread` 行 2341 `mTransactionExecutor.execute(transaction)`），获得原子性；`TransactionExecutor.execute` 行 74-90 对已被判死刑但尚未创建的 token 直接丢弃整个事务，获得可取消性。本基线 `ActivityThread.H` 已无 `LAUNCH_ACTIVITY` 之类常量，统一是 `EXECUTE_TRANSACTION = 159`（行 2095）。
   - **源码证据**：`ActivityTaskSupervisor.java` 行 902-929；`TransactionExecutor.java` 行 69-100、行 205-249；`ActivityThread.java` 行 2095。
2. **追问**：冷启动时进程由谁创建？ATMS 持着锁直接调 AMS 行不行？
   - **答**：`startSpecificActivity` 行 1045 判断 `wpc != null && wpc.hasThread()`：成立走 `realStartActivityLocked` 行 1047 直接下发事务；否则行 1065 `startProcessAsync`。ATMS 侧用 `PooledLambda` 抛到 Handler 异步调 `ActivityManagerInternal::startProcess`（ATMS 行 4808-4824），行 4815-4816 注释明写是为了避免持 ATMS 的 `mGlobalLock` 调进 AMS 造成死锁。进程起来后 `ActivityThread.attach` 行 7622-7632 调 `attachApplication`，AMS `attachApplicationLocked` 行 5060 再回调 `mAtmInternal.attachApplication` 拉起挂起的 Activity。
   - **源码证据**：`ActivityTaskSupervisor.java` 行 1039-1068；`ActivityTaskManagerService.java` 行 4808-4824；`ActivityManagerService.java` 行 5060。
3. **追问**：`LaunchActivityItem` 是回调项还是终态项？一个事务能完成「create 到 resume」吗？
   - **答**：是**回调项**（行 907 `addCallback(LaunchActivityItem...)`），它继承 `ClientTransactionItem`、本身没有 `getTargetState()`；终态项是同事务里 `setLifecycleStateRequest` 塞进去的 `ResumeActivityItem`（行 922，`andResume` 为假时是 `PauseActivityItem` 行 924）。所以「启动到 onResume」是**一个事务**，不是两次 Binder。
   - **源码证据**：`ActivityTaskSupervisor.java` 行 907、行 922-929；Q1 面试官追问答。
4. **追问**：`onNewIntent` 之后一定会补一次 `onResume` 吗？
   - **答**：有条件。`NewIntentItem.getPostExecutionState()`（`NewIntentItem.java` 行 47-50）返回 `mResume ? ON_RESUME : UNDEFINED`，而 `mResume` 在 `ActivityRecord` 行 4682 传的是 `mState == RESUMED`；原本是 `RESUMED` 才补，`PAUSED` 态收到返回 `UNDEFINED`。
   - **源码证据**：`ActivityRecord.java` 行 4660-4693；`TransactionExecutor.executeCallbacks` 行 142-147 对 `postExecutionState != UNDEFINED` 的回调项做 `cycleToPath`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「AMS 管 Activity 生命周期」→ 本版本不成立。`am/` 目录下没有 `ActivityRecord`/`ActivityStack`/`TaskRecord`，全在 `wm/` 包；`AMS.startActivity`（AMS 行 3183-3188）方法体只有一句转发 `mActivityTaskManager`（1.4、8.1）。
- **反例 2**：「A 的 `onPause` 回来后 A 立刻 `onStop`」→ 错。`onStop` 要等 B 稳定后客户端上报 `activityIdle`（行 143）才处理，且 `STOP_TIMEOUT` 被刻意设成比 ANR 超时早 1 秒（`ActivityRecord.java` 行 425-432）。
- **反例 3**：「`onSaveInstanceState` 一律在 `onStop` 之后」→ 只对 API 28+。`ActivityThread.java` 行 5080（pre-H）、行 5229（H~P）、行 5253（P+）三处分支（Q6、8.1）。
- **反例 4**：「singleTask 用 `startActivityForResult` 照样复用任务」→ 错。`ActivityStarter.java` 行 2704 `putIntoExistingTask &= mInTask == null && mStartActivity.resultTo == null`，`resultTo` 非空直接放弃复用（Q2、Q9）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `ActivityTaskSupervisor.java` 行 902-929 与 `TransactionExecutorHelper.getLifecyclePath` 行 64-117 的配合 → 回看 2.4、2.5、Q1。
2. 把 `startSpecificActivity` 行 1045 的分流说成「AMS 决定」，或讲不出 `startProcessAsync` 为什么要异步 → 回看 2.4、Q4。
3. 把 `activityPaused`（行 192）、`activityStopped`（行 203-245）、`activityIdle`（行 143-152）三个回报的职责混为一谈 → 回看 2.6、第 5 章第 7 步。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一框架迁移到 `onNewIntent`、配置变更 relaunch 等复用同一事务机制的场景。

**三句话压缩版**：
1. **是什么**：本基线 Activity 栈归 `wm` 包的 ATMS；一次生命周期切换是服务端组装的 `ClientTransaction`（回调项 + 唯一终态项），由客户端 `TransactionExecutor` 用状态机补齐执行。
2. **怎么走**：`Activity.startActivityForResult` 行 5485 → `Instrumentation.execStartActivity` 行 1801 连 `activity_task` → ATMS `startActivityAsUser` 行 1223 → `ActivityStarter` 行 648/1777 → `startSpecificActivity` 行 1039 分流（`hasThread` 行 1045 走 `realStartActivityLocked`，否则 `startProcessAsync` 行 1065）→ `scheduleTransaction` 行 929 → 客户端 `getLifecyclePath` 行 64-117 补齐 → 回报 `activityPaused` 行 192 / `activityIdle` 行 143。
3. **为什么/边界**：事务化换来原子性、可取消与「中间态客户端自算」；ATMS 与 WMS 共用 `mGlobalLock`，ATMS→AMS 必须异步（ATMS 行 4815-4816）；服务端超时兜底 `PAUSE_TIMEOUT = 500`、`STOP_TIMEOUT = 11 * 1000`、`DESTROY_TIMEOUT = 10 * 1000`；WMS 绘制、Zygote fork、厂商 `mAmsExt` 属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左边画客户端（`Activity` → `Instrumentation` 行 1801），右边画服务端（ATMS → `ActivityStarter` → `ActivityTaskSupervisor` → `ClientLifecycleManager`）；顶部一条向右箭头标「startActivity Binder」，中间一条向左箭头标「scheduleTransaction 行 929」；在中间箭头下方画一个方框 `ClientTransaction`，拆成两格「回调项 addCallback 行 907」「终态项 setLifecycleStateRequest 行 926」；左下画 `TransactionExecutor` → `getLifecyclePath` 行 64-117 → `ON_CREATE → ON_START → ON_RESUME`；底部画三条向上回报箭头 `activityPaused` 行 192、`activityStopped` 行 203、`activityIdle` 行 143；右下角标超时 500 / 11s / 10s。

**迁移题（换场景仍用同一框架）**：
- 问题：配置变更导致 Activity 重建（relaunch），以及栈顶复用时的 `onNewIntent`，分别是怎么复用「事务 + 客户端状态机」这套机制的？
- 参考思路：同——都走 `ClientTransaction` 下发，客户端由 `TransactionExecutor` 执行；不同——`onNewIntent` 用 `NewIntentItem.getPostExecutionState`（行 47-50）返回 `ON_RESUME`/`UNDEFINED` 决定是否补 resume；relaunch 由 `getLifecyclePath` 行 105-115 先降到 `ON_DESTROY` 再从 `ON_CREATE` 重建。
- **参考思路的正确性提示**：`TransactionExecutor.executeCallbacks` 行 142-147 对 `postExecutionState != UNDEFINED` 的回调项执行 `cycleToPath`；relaunch 的分支位于 `TransactionExecutorHelper.java` 行 105-115，答题时以 2.5 节描述为准。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出 `ClientTransaction` 的回调项与终态项两格，标出 `ActivityTaskSupervisor.java` 行 907 / 926 / 929 与 `ActivityLifecycleItem.java` 行 43-51 的七个状态常量。
2. 解释 A→B 切换为何是「A.onPause → B 创建并 resume → A.onStop」，标出 `TaskFragment` 行 1214-1216、`ActivityClientController` 行 192 与行 143。
3. 给定「点开新页面后迟迟不跳转，日志显示 A 的 onPause 卡住」，说出 `PAUSE_TIMEOUT = 500`（`ActivityRecord.java` 行 420）与 `PauseActivityItem.postExecute` 行 64 回报的关系，并给出排查顺序。

**回到原文补课路径**：
- 启动链路（客户端 → ATMS → ActivityStarter）：回看 2.1-2.3 与第 5 章第 3、4 步。
- 分流、事务组装与客户端执行：回看 2.4-2.5 与 Q1、Q4。
- 状态回报、超时与边界：回看 2.6、第 6 章、Q3、Q6、Q9。
- 冷启动建进程展开见 `ams/06_process`，Home 启动见 `ams/01_launch`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
