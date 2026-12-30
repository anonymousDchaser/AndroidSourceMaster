# 从 startActivity 到首帧上屏（功能 01）

> 导航：[总目录](../../README.md) · [← 返回上一层](../../README.md)

> 源码基线：Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 源码根目录。
> 核心文件清单（路径均相对 AOSP 源码根目录）：
> - `frameworks/base/core/java/android/app/Activity.java`、`Instrumentation.java`、`ActivityThread.java`
> - `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java`、`ActivityStarter.java`、`ActivityTaskSupervisor.java`、`Task.java`、`TaskDisplayArea.java`、`ActivityRecord.java`、`ActivityMetricsLogger.java`
> - `frameworks/base/core/java/android/view/WindowManagerGlobal.java`、`ViewRootImpl.java`、`Choreographer.java`
> - `frameworks/base/services/core/java/com/android/server/wm/Session.java`、`WindowManagerService.java`、`WindowState.java`、`WindowStateAnimator.java`、`WindowSurfaceController.java`、`InputMonitor.java`
> - `frameworks/base/services/core/java/com/android/server/input/InputManagerService.java`
> - `frameworks/base/core/java/android/graphics/BLASTBufferQueue.java`（实测位于 `frameworks/base/graphics/java/android/graphics/BLASTBufferQueue.java`）
> - `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`Scheduler/MessageQueue.cpp`、`BufferQueueLayer.cpp`、`CompositionEngine/src/CompositionEngine.cpp`、`CompositionEngine/src/Output.cpp`、`DisplayHardware/HWComposer.cpp`
> - `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`、`frameworks/base/core/java/android/window/WindowInfosListener.java`
> 一句话摘要：从 App 进程发出 `startActivity` 到用户真正看见第一帧像素，是一条横跨 **App 进程 → system_server 的 AMS/ATMS、WMS、IMS → surfaceflinger → HWC HAL → kernel 显示驱动** 的调用链，共 8 个阶段、两类跨进程语义（同步 Binder 与异步消息）、三次「等下一拍」的节拍对齐。
> 全部行号来自亲自执行的 `grep -n` 与 `sed -n` 实测；无法确认处写方法级描述并标注「需核实」，不沿用网文结论。
>
> **本基线校正（2026-12-03 实测）**：与常见旧资料相比，本基线有 5 处关键迁移，读本文时按以下事实理解——
> 1. `ActivityStack.java`、`ActivityStackSupervisor.java` **均已不存在**，职责迁移到 `Task.java`（行 229 `class Task extends TaskFragment`）与 `ActivityTaskSupervisor.java`（行 167）；
> 2. Java 侧 `InputManagerService.setInputWindows` 与 `InputMonitor.setInputWindowsLocked` **均已不存在**，输入窗口信息改由 `SurfaceControl.Transaction` 携带，经 SF 的 `WindowInfosListenerInvoker` 广播给 native `InputDispatcher`；
> 3. `SurfaceFlinger.cpp` 已无 `onMessageReceived` 与 `INVALIDATE` 消息循环，帧循环入口在 `Scheduler/MessageQueue.cpp` 行 51-60 的 `Handler::handleMessage`；
> 4. App 侧缓冲生产走 `BLASTBufferQueue`（`ViewRootImpl.java` 行 680/2194），不是旧式 App 直连 `BufferQueue`；
> 5. 首帧耗时字段是 `TransitionInfoSnapshot.windowsDrawnDelayMs`（`ActivityMetricsLogger.java` 行 419/448），**不是**网传的 `ActivityTaskManager.mLaunchStartTime`（本基线实测无此字段）。详见第 6 章。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本专题回答一个 Android Framework 面试与性能分析里最容易被含糊带过的问题：**用户点击图标之后，代码到底走了多远、经过哪几个进程、在哪个时刻才算「看见界面」？**

答案不是「`onCreate` 执行完」，而是一条完整链路：

1. **起点**：App 进程 `Activity.startActivity` → `Instrumentation` → 同步 Binder 到 system_server 的 `ActivityTaskManagerService` → `ActivityStarter.execute`；
2. **任务与栈**：决定复用还是新建 Task，把新的 `ActivityRecord` 挂到 `TaskDisplayArea`；
3. **进程与生命周期**：必要时 Zygote fork，`ActivityThread.main` → `Application`/`Activity.onCreate` → `onResume`；
4. **窗口建立**：`ViewRootImpl` → `WindowManagerGlobal.addView` → `Session.addToDisplayAsUser` → `WMS.addWindow`，创建 `WindowState`、`SurfaceControl`、`InputChannel`；
5. **输入通道打通**：client 端 InputChannel 回传 App，native `InputDispatcher` 建立 Connection，焦点窗口更新；
6. **首帧绘制**：`setView` → `requestLayout` → `scheduleTraversals` → VSync → `performTraversals` → `RenderThread` → 缓冲入队；
7. **上屏合成**：`onFrameAvailable` → SF 帧循环 → `CompositionEngine` 选策略 → HWC `validate`/`present` → Panel；
8. **首帧可见判定**：`relayoutWindow` → `finishDrawingWindow` → `Transaction.show` → 开机动画退出 / `windowsDrawn` 上报 / 耗时统计。

这 8 个阶段分属 **4 个进程 + 1 个 HAL + 内核**：App 进程、`system_server`（AMS/WMS/IMS 三者同进程不同服务）、`surfaceflinger` 进程、HWC HAL 所在进程、kernel 显示与输入驱动。

### 1.2 为什么（Why）

1. **为什么必须跨进程到 system_server**：Activity 与窗口是全局资源，栈顺序、焦点、可见性不能由 App 自己说了算。实测 `Instrumentation.java` 行 2016 通过 `ActivityTaskManager.getService().startActivityAsUser` 发起 Binder，`ActivityTaskManagerService.java` 行 1232 是服务端入口。
2. **为什么栈决策与窗口决策分离**：`ActivityStarter` 只决定「这个 Activity 属于哪个 Task、是否复用」（行 1777 `startActivityInner`），窗口实体要到 `onResume` 之后才由 App 侧 `addView` 触发创建（`WMS.java` 行 1480）。分离让「Activity 已存在但窗口尚未建立」成为合法中间态。
3. **为什么 `onCreate` 完成不等于可见**：`handleResumeActivity`（`ActivityThread.java` 行 4864）里才真正走 `addView`；此后还要经历 VSync、measure/layout/draw、缓冲入队、SF 合成、HWC present、`Transaction.show` 共 6 个环节。详见 2.9 问答二。
4. **为什么输入必须等 InputChannel 注册**：`WMS.java` 行 1713-1716 只在 `outInputChannel != null` 时调用 `win.openInputChannel`，`WindowState.java` 行 2879 才把 client 端 `copyTo` 回 App；`ViewRootImpl.java` 行 1370 才 `new WindowInputEventReceiver`。native `InputDispatcher` 没有 Connection 就无法投递事件，焦点窗口再正确也没用。
5. **为什么绘制与合成必须分两个 VSync 节拍**：App 画完的缓冲要等 SF 的下一个合成周期才被消费，`BufferQueueLayer.cpp` 行 368 的 `onFrameAvailable` 只是登记，真正干活在 `MessageQueue.cpp` 行 51-60。批量合成换来了「多窗口同帧更新只合一次」的功耗收益。
6. **为什么首帧可见判定要由 WMS 收口**：App 只知道自己「画完了」，不知道「有没有被合成、有没有被 show」。`WMS.java` 行 2809 `finishDrawingWindow` → `WindowSurfaceController.java` 行 261 `t.show(mSurfaceControl)` 才是系统认可的可见时刻，随后 `ActivityRecord.java` 行 6467 `onWindowsDrawn` 上报耗时。
7. **为什么 ATMS 与 WMS 共用一把全局锁**：Activity/Task 与窗口在 `wm` 包内高度交织（详见 `wms/01_launch` 专题），`ActivityStarter.java` 行 655 的 `synchronized (mService.mGlobalLock)` 就是证据，避免跨锁死锁。

### 1.3 怎么做（How）

一句话：**App 同步 Binder 请求 → system_server 建栈建记录并拉起进程 → App 主线程走生命周期并 addView → WMS 建窗建通道建焦点 → Choreographer 等 VSync 画一帧 → BLAST 缓冲入队 → SF 帧循环合成 → HWC 刷 Panel → WMS 收 finishDrawing 并 show → AMS 记录 TotalTime**。第 2 章逐阶段给源码，第 3 章给全链路时序，第 7 章给模块协作视图。

### 1.4 模块关系总图与八阶段总览（先看图，再读码）

```mermaid
graph TD
    APP[App 进程]
    AMS[system_server AMS 与 ATMS]
    WMS[system_server WMS]
    IMS[system_server IMS]
    ZYG[Zygote 与 kernel]
    SF[SurfaceFlinger]
    HWC[HWC HAL]
    PANEL[Panel 与 显示驱动]
    APP -->|同步 Binder 发起启动| AMS
    AMS -->|必要时请求 fork| ZYG
    AMS -->|生命周期事务| APP
    APP -->|addView 与 relayout| WMS
    WMS -->|SurfaceControl 与 Transaction| SF
    WMS -->|createInputChannel 与 焦点| IMS
    WMS -->|回传 client 端 InputChannel| APP
    APP -->|BLAST 缓冲入队| SF
    SF -->|validate 与 present| HWC
    HWC -->|硬件刷新| PANEL
    IMS -->|native 注册 Connection| APP
```

**知识点评述**：这张图里最容易被忽略的是「控制链路」和「数据链路」是两条独立的线。控制链路从 App 经 Binder 到 AMS/WMS，再经 `SurfaceControl.Transaction` 到 SF；数据链路是 App 画出的像素经 `BLASTBufferQueue` 直接交给 SF 的 Layer。两条线在 SF 的 `composite`（`SurfaceFlinger.cpp` 行 2630）才汇合。读者务必始终自问「此刻我在哪个进程、这一步是控制还是数据」。

```mermaid
flowchart TD
    P1[阶段1 起点 同步 Binder 到 ATMS]
    P2[阶段2 任务与栈 复用或新建 Task]
    P3[阶段3 进程与生命周期 fork 到 onResume]
    P4[阶段4 窗口建立 WindowState 与 InputChannel]
    P5[阶段5 输入通道打通 焦点与 Connection]
    P6[阶段6 首帧绘制 VSync 与 performTraversals]
    P7[阶段7 上屏合成 CompositionEngine 与 HWC]
    P8[阶段8 首帧可见判定 show 与 windowsDrawn]
    P1 -->|ActivityStarter.execute 行648| P2
    P2 -->|ActivityTaskSupervisor.realStartActivityLocked 行768| P3
    P3 -->|handleResumeActivity 行4864| P4
    P4 -->|openInputChannel 行2869| P5
    P5 -->|scheduleTraversals 行2322| P6
    P6 -->|onFrameAvailable 行368| P7
    P7 -->|finishDrawingWindow 行2809| P8
```

**知识点评述**：八阶段里只有阶段 1 是从 App 主动发起的同步 Binder；阶段 3 之后 App 侧几乎全部由 system_server 的 `ClientTransaction` 与 SF 的 VSync 反向驱动。阶段 5 与阶段 6 在时间上是并行的两条支线，它们都收敛到阶段 8 的「窗口可见」判定。

---

## 2. 核心代码剖析（八阶段逐段拆解）

### 2.0 全景对照表（阶段 / 关键类 / 线程 / 阻塞点 / 可观测手段）

| 阶段 | 关键类与方法 | 所在线程 | 主要阻塞点 | 可观测手段 |
|---|---|---|---|---|
| 1 起点 | `Activity.startActivity` 行 5912、`Instrumentation.execStartActivity` 行 1984、`ATMS.startActivityAsUser` 行 1232、`ActivityStarter.execute` 行 648 | App 主线程 → system_server Binder 线程 | 同步 Binder 等待、`mGlobalLock` 竞争 | `am start -W`、`logcat ActivityTaskManager` |
| 2 任务与栈 | `ActivityStarter.startActivityInner` 行 1777、`TaskDisplayArea.getOrCreateRootTask` 行 961、`Task` 行 229 | system_server Binder 线程持 `mGlobalLock` | 全局锁串行、Task 复用判定 | `dumpsys activity activities` |
| 3 进程与生命周期 | `ActivityTaskSupervisor.startSpecificActivity` 行 1039、`ActivityThread.main` 行 7895、`performLaunchActivity` 行 3582、`handleResumeActivity` 行 4864 | system_server → App 主线程 | Zygote fork、Application/Activity onCreate 耗时 | `logcat ActivityManager`、`am start -W ThisTime` |
| 4 窗口建立 | `WindowManagerGlobal.addView` 行 304、`Session.addToDisplayAsUser` 行 211、`WMS.addWindow` 行 1480 | App 主线程 → system_server Binder 线程 | 同步 Binder、WindowState 构造 | `dumpsys window windows` |
| 5 输入通道 | `WindowState.openInputChannel` 行 2869、`ViewRootImpl.setView` 行 1370、`InputMonitor.updateInputWindowsImmediately` 行 346 | system_server 与 App 主线程 | 焦点窗口信息合入 Transaction | `dumpsys input`、`dumpsys window` 焦点行 |
| 6 首帧绘制 | `scheduleTraversals` 行 2322、`performTraversals` 行 2771、`BLASTBufferQueue` 行 2194 | App 主线程与 RenderThread | 等 VSync、measure/layout/draw 超时 | `dumpsys gfxinfo 包名`、`atrace gfx view` |
| 7 上屏合成 | `BufferQueueLayer.onFrameAvailable` 行 368、`MessageQueue.handleMessage` 行 51、`SurfaceFlinger.composite` 行 2630、`HWComposer.presentAndGetReleaseFences` 行 516 | surfaceflinger 主线程与 HWC | 等 SF VSync、HWC present fence | `dumpsys SurfaceFlinger --timestats`、FrameTimeline |
| 8 可见判定 | `WMS.finishDrawingWindow` 行 2809、`WindowSurfaceController.showRobustly` 行 251、`ActivityRecord.onWindowsDrawn` 行 6467 | system_server 与 App 主线程 | `READY_TO_SHOW` 到 `HAS_DRAWN` 状态推进 | `am start -W TotalTime`、`dumpsys activity` |

### 2.1 阶段 1：起点，同步 Binder 跨进 system_server

完整绝对路径：`源码根目录\frameworks\base\core\java\android\app\Activity.java`、`源码根目录\frameworks\base\core\java\android\app\Instrumentation.java`、`源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityTaskManagerService.java`、`源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityStarter.java`。

用户调用的 `Activity.startActivity(Intent)` 实测在 `Activity.java` 行 5912；它最终落到 `startActivityForResult`（行 5485），由行 5490 转交 `mInstrumentation.execStartActivity`。Instrumentation 侧实测有 3 个 `execStartActivity` 重载（行 1765、1914、1984），带 `UserHandle user` 的那个（行 1984）里就是跨进程出口：

```java
// Instrumentation.java 行 1984-2018（节选，已核实行号）
public ActivityResult execStartActivity(
        Context who, IBinder contextThread, IBinder token, String resultWho,
        Intent intent, int requestCode, Bundle options, UserHandle user) {
    IApplicationThread whoThread = (IApplicationThread) contextThread;
    // ... ActivityMonitor 拦截逻辑，行 1989-2008
    try {
        intent.migrateExtraStreamToClipData(who);
        intent.prepareToLeaveProcess(who);
        int result = ActivityTaskManager.getService().startActivityAsUser(whoThread,   // 行 2016：同步 Binder 出口
                who.getOpPackageName(), who.getAttributionTag(), intent,
                intent.resolveTypeIfNeeded(who.getContentResolver()), token, resultWho,
                requestCode, 0 /* startFlags */, null /* profilerInfo */, options,
                user.getIdentifier());
        checkStartActivityResult(result, intent);   // 行 1805 同类逻辑：把 START_* 转成异常
    } catch (RemoteException e) {
        throw new RuntimeException("Failure from system", e);
    }
    return null;
}
```

**逐段讲解**：
- **行 2016**：`ActivityTaskManager.getService()` 拿到 `IActivityTaskManager` 代理，这一句就是**同步 Binder 调用**——App 主线程在此阻塞，直到 system_server 返回 `START_*` 结果码。
- **调用前后**：前一步是 `Activity.startActivityForResult`（`Activity.java` 行 5490）；后一步是服务端 `ActivityTaskManagerService.startActivityAsUser`（行 1232）。
- **异常语义**：`checkStartActivityResult` 把服务端的 `START_CLASS_NOT_FOUND`、`START_PERMISSION_DENIED` 等翻译成 App 侧异常，这解释了为什么「Activity 没在 Manifest 注册」会在 `startActivity` 当场抛异常。

服务端入口实测：

```java
// ActivityTaskManagerService.java 行 1232-1258（节选，已核实行号）
private int startActivityAsUser(IApplicationThread caller, String callingPackage,
        @Nullable String callingFeatureId, Intent intent, String resolvedType,
        IBinder resultTo, String resultWho, int requestCode, int startFlags,
        ProfilerInfo profilerInfo, Bundle bOptions, int userId, boolean validateIncomingUser) {
    assertPackageMatchesCallingUid(callingPackage);
    enforceNotIsolatedCaller("startActivityAsUser");
    userId = getActivityStartController().checkTargetUser(userId, validateIncomingUser,
            Binder.getCallingPid(), Binder.getCallingUid(), "startActivityAsUser");
    return getActivityStartController().obtainStarter(intent, "startActivityAsUser")  // 行 1252：取 Starter
            .setCaller(caller)
            .setCallingPackage(callingPackage)
            .setResolvedType(resolvedType)
            .setResultTo(resultTo)
            // ... 其余 setXXX 构造 Request
            .execute();                                                                // 链式末端触发 execute
}
```

**逐段讲解**：`ActivityStartController.obtainStarter`（`ActivityStartController.java` 行 122）从池里取一个 `ActivityStarter`，所有参数塞进 `Request`，最后调 `execute()`。这是典型的「请求对象 + 执行器」模式，避免超长参数列表。

`ActivityStarter.execute` 实测在行 648，它同时是全链路**计时起点**：

```java
// ActivityStarter.java 行 648-672 与 行 695-702（两段节选，已核实行号）
int execute() {
    try {
        if (mRequest.intent != null && mRequest.intent.hasFileDescriptors()) {
            throw new IllegalArgumentException("File descriptors passed in Intent");   // 行 651：拒绝 fd 泄漏
        }
        final LaunchingState launchingState;
        synchronized (mService.mGlobalLock) {                                          // 行 655：全局锁
            final ActivityRecord caller = ActivityRecord.forTokenLocked(mRequest.resultTo);
            final int callingUid = mRequest.realCallingUid == Request.DEFAULT_REAL_CALLING_UID
                    ? Binder.getCallingUid() : mRequest.realCallingUid;
            launchingState = mSupervisor.getActivityMetricsLogger().notifyActivityLaunching(
                    mRequest.intent, caller, callingUid);                              // 行 658：启动计时起点
        }
        if (mRequest.activityInfo == null) {
            mRequest.resolveActivity(mSupervisor);                                    // 行 666：解析组件
        }
        // ... 行 673-694 省略
        // 以下为同一方法行 695-702 的节选，前面还有 clearCallingIdentity 等处理
        res = executeRequest(mRequest);                                               // 行 702：进入请求执行
        // ... 行 703 起省略
    }
}
```

**逐段讲解**：
- **行 658** `notifyActivityLaunching` 是本文「首帧耗时」的**真正起点**，比网传的 `mLaunchStartTime` 更贴近本基线实现；它创建一个 `TransitionInfo`，后续 `ActivityMetricsLogger.java` 行 723 的 `notifyWindowsDrawn` 用 `calculateDelay(timestampNs)` 算出 `windowsDrawnDelayMs`（行 448）。
- **行 655** 的 `mGlobalLock` 说明栈决策全程在 system_server 串行化，这也解释了「大量同时启动会互相等待」。
- **行 702** `executeRequest(mRequest)`（方法定义在行 848）才构造 `ActivityRecord` 并进入 `startActivityUnchecked`（行 1637）→ `startActivityInner`（行 1777）。

```mermaid
sequenceDiagram
    participant A as App 主线程
    participant I as Instrumentation
    participant B as Binder 驱动
    participant S as system_server ATMS
    A->>I: startActivity 行5912
    I->>B: getService 后 startActivityAsUser 行2016
    B->>S: 同步 Binder 唤醒 Binder 线程
    S->>S: obtainStarter 行1252 与 execute 行648
    S->>S: notifyActivityLaunching 行658 记录起点
    S->>S: executeRequest 行848
    S-->>B: 返回 START_SUCCESS
    B-->>A: 同步返回 主线程解除阻塞
```

**知识点评述**：这条链上第 1 次同步 Binder 就到此为止。注意 `execute()` 返回后 App 主线程已恢复，但**目标 Activity 还没被创建**——后续生命周期是 system_server 通过 `IApplicationThread` 异步反向投递的。这是「同步」与「异步」在全链路的第一个分界点。

### 2.2 阶段 2：任务与栈的复用决策与新 ActivityRecord 挂载

`frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java`、`TaskDisplayArea.java`、`Task.java`、`ActivityRecord.java`。

```java
// ActivityStarter.java 行 1852-1875（已核实行号）
if (mTargetRootTask == null) {
    mTargetRootTask = getOrCreateRootTask(mStartActivity, mLaunchFlags, targetTask,
            mOptions);                                                              // 行 1858：决定目标根 Task
}
if (newTask) {
    final Task taskToAffiliate = (mLaunchTaskBehind && mSourceRecord != null)
            ? mSourceRecord.getTask() : null;
    setNewTask(taskToAffiliate);                                                    // 行 1864：新建 Task
} else if (mAddingToTask) {
    addOrReparentStartingActivity(targetTask, "adding to task");                   // 行 1866：复用已有 Task
}
if (!mAvoidMoveToFront && mDoResume) {
    mTargetRootTask.getRootTask().moveToFront("reuseOrNewTask", targetTask);        // 行 1869：把 Task 提前
    // ... 行 1871 起处理 dream 场景
}
// 行 1905：mTargetRootTask.startActivityLocked(mStartActivity, topRootTask, newTask, isTaskSwitch, ...)
```

**逐段讲解**：
- **行 1858**：`getOrCreateRootTask` 把「launchMode / flag / 目标 DisplayArea」翻译成「复用哪个 Task 或新建哪个 Task」。前一步是 `startActivityInner`（行 1777）算出的 `newTask`、`mAddingToTask`、`targetTask` 三个判定。
- **行 1864 / 1866**：二选一——新建 Task 走 `setNewTask`，复用走 `addOrReparentStartingActivity`，这就是 `singleTop`/`singleTask` 等行为在代码里的落点。
- **行 1905**：`startActivityLocked` 把新建的 `ActivityRecord` 作为 child 挂到 Task 上，完成「记录入栈」。后一步交给 `ActivityTaskSupervisor.startSpecificActivity`（行 1039）决定是否要拉起进程。

真正的「创建或复用」逻辑在 `TaskDisplayArea`：

```java
// TaskDisplayArea.java 行 961-990（节选，已核实行号）
Task getOrCreateRootTask(int windowingMode, int activityType, boolean onTop,
        @Nullable Task candidateTask, @Nullable Task sourceTask,
        @Nullable ActivityOptions options, int launchFlags) {
    final int resolvedWindowingMode =
            windowingMode == WINDOWING_MODE_UNDEFINED ? getWindowingMode() : windowingMode;
    if (!alwaysCreateRootTask(resolvedWindowingMode, activityType)) {
        Task rootTask = getRootTask(resolvedWindowingMode, activityType);           // 行 969：先尝试复用
        if (rootTask != null) {
            return rootTask;
        }
    } else if (candidateTask != null) {
        final int position = onTop ? POSITION_TOP : POSITION_BOTTOM;
        final Task launchRootTask = getLaunchRootTask(resolvedWindowingMode, activityType,
                options, sourceTask, launchFlags, candidateTask);
        if (launchRootTask != null) {
            if (candidateTask.getParent() == null) {
                launchRootTask.addChild(candidateTask, position);                    // 行 979：挂载候选 Task
            } else if (candidateTask.getParent() != launchRootTask) {
                candidateTask.reparent(launchRootTask, position);                    // 行 981：改挂
            }
        } else if (candidateTask.getDisplayArea() != this) {
            if (candidateTask.getParent() == null) {
                addChild(candidateTask, position);                                   // 行 985：挂到本 DisplayArea
            } else {
                candidateTask.reparent(this, onTop);
            }
        }
    }
    // ... 行 990 起处理 windowingMode 更新与新建
}
```

**逐段讲解**：`addChild`（`TaskDisplayArea.java` 行 313/334）与 `reparent` 是窗口容器树的通用操作，`Task` 本身是 `TaskFragment` 的子类（行 229）。**本阶段只操作 Java 层的容器树，不碰任何窗口/Surface**——这正是「Activity 已入栈但屏幕还没变化」的原因。

```mermaid
flowchart TD
    REQ[startActivityInner 行1777] --> J1[newTask 判定]
    J1 -->|新建| NT[setNewTask 行1864]
    J1 -->|复用| AT[addOrReparentStartingActivity 行1866]
    NT --> GOC[getOrCreateRootTask 行1858]
    AT --> GOC
    GOC --> DA[TaskDisplayArea 行961 复用或 addChild 行985]
    DA --> MOUNT[startActivityLocked 行1905 挂载 ActivityRecord]
    MOUNT --> NEXT[ActivityTaskSupervisor.startSpecificActivity 行1039]
```

**知识点评述（本基线最重要的迁移之一）**：旧资料常写 `ActivityStack` 与 `ActivityStackSupervisor`。实测 `ls .../wm/ActivityStack.java` 返回 `No such file or directory`，`grep -rn "class ActivityStack"` 全 `services` 目录无结果；实际类是 `Task.java` 行 229 与 `ActivityTaskSupervisor.java` 行 167。因此本阶段所有「栈」的概念在本基线应读作 **Task 与 TaskDisplayArea 组成的 WindowContainer 树**。

### 2.3 阶段 3：进程启动与生命周期直到 onResume

`frameworks/base/services/core/java/com/android/server/wm/ActivityTaskSupervisor.java`、`frameworks/base/core/java/android/app/ActivityThread.java`、`frameworks/base/core/java/android/app/servertransaction/ClientTransaction.java`。

`ActivityTaskSupervisor.startSpecificActivity`（行 1039）判断 `wpc != null && wpc.hasThread()`：进程已存在则直接 `realStartActivityLocked`（行 768）；否则走 `mService.startProcessAsync` 请求 Zygote fork（方法级描述，Zygote 内部实现属 Native 边界，标注「需核实」）。`realStartActivityLocked` 构造 `ClientTransaction` 并加入 `LaunchActivityItem` 与 `ResumeActivityItem`（`ActivityThread.java` 行 4237 `ResumeActivityItem.obtain`），由 `ClientTransaction.java` 行 136 `mClient.scheduleTransaction(this)` 通过 `IApplicationThread` **异步** Binder 投到 App 主线程消息队列。

```java
// ActivityThread.java 行 4864-4890（节选，已核实行号）
public void handleResumeActivity(ActivityClientRecord r, boolean finalStateRequest,
        boolean isForward, String reason) {
    unscheduleGcIdler();
    mSomeActivitiesChanged = true;
    if (!performResumeActivity(r, finalStateRequest, reason)) {   // 行 4873：先真正执行 onResume
        return;
    }
    if (mActivitiesToBeDestroyed.containsKey(r.token)) {
        return;
    }
    final Activity a = r.activity;
    final int forwardBit = isForward
            ? WindowManager.LayoutParams.SOFT_INPUT_IS_FORWARD_NAVIGATION : 0;
    // If the window hasn't yet been added to the window manager,
    // and this guy didn't finish itself or start another activity,
    // then go ahead and add the window.
    boolean willBeVisible = !a.mStartedActivity;                    // 行 4890 附近：决定是否 addView
    if (!willBeVisible) {
        willBeVisible = ActivityClient.getInstance().willActivityBeVisible(
                a.getActivityToken());
    }
    // ... 后续：r.window == null 时取 decorView 走 WindowManagerImpl.addView
}
```

**逐段讲解**：
- **行 4873** 先调 `performResumeActivity`（行 4791），它内部回调 `Activity.onResume`。**注意顺序：onResume 在 addView 之前**。
- **行 4890 起**的注释是理解全链路的关键：只有「窗口尚未添加」且「没有 finish / 没有再启动别的 Activity」时才继续走 `addView`。这句注释直接证明了「`onCreate` 完成 ≠ 界面可见」。
- **前一步**：`handleLaunchActivity`（行 3821）→ `performLaunchActivity`（行 3582，内部 `Application.onCreate`、`Activity.onCreate`、`attach`）；**后一步**：`WindowManagerGlobal.addView`（行 304）。
- **进程入口**：`ActivityThread.main` 实测在行 7895；`handleBindApplication` 在行 2167。Zygote fork 与 `main` 之间的 native 细节不在本文范围（见第 6 章）。

| 生命周期节点 | 实测方法 | 行号 | 触发方式 |
|---|---|---|---|
| 进程入口 | `ActivityThread.main` | 7895 | Zygote fork 后反射调用 |
| Application 创建 | `handleBindApplication` | 2167 | `BindApplication` 消息 |
| Activity 创建与 onCreate | `performLaunchActivity` | 3582 | `LaunchActivityItem` |
| 事务投递 | `ClientTransaction.schedule` | 136 | `IApplicationThread` 异步 Binder |
| onResume | `performResumeActivity` | 4791 | `ResumeActivityItem` |
| 窗口添加决策 | `handleResumeActivity` | 4864 | App 主线程 H 消息 |

### 2.4 阶段 4：窗口建立，WindowState / SurfaceControl / InputChannel 三件套

`frameworks/base/core/java/android/view/WindowManagerGlobal.java`、`ViewRootImpl.java`、`frameworks/base/services/core/java/com/android/server/wm/Session.java`、`WindowManagerService.java`、`WindowState.java`。

```java
// WindowManagerGlobal.java 行 304-332（已核实行号）
public void addView(View view, ViewGroup.LayoutParams params,
        Display display, Window parentWindow, int userId) {
    if (view == null) {
        throw new IllegalArgumentException("view must not be null");
    }
    final WindowManager.LayoutParams wparams = (WindowManager.LayoutParams) params;
    if (parentWindow != null) {
        parentWindow.adjustLayoutParamsForSubWindow(wparams);
    } else {
        final Context context = view.getContext();
        if (context != null
                && (context.getApplicationInfo().flags
                        & ApplicationInfo.FLAG_HARDWARE_ACCELERATED) != 0) {
            wparams.flags |= WindowManager.LayoutParams.FLAG_HARDWARE_ACCELERATED;  // 行 323：决定硬加速
        }
    }
    ViewRootImpl root;
    View panelParentView = null;
    // ... 行 330 起：new ViewRootImpl 并把 view / root / wparams 存入三个全局数组
    //     root.setView(view, wparams, panelParentView, userId)
}
```

**逐段讲解**：`addView` 创建 `ViewRootImpl` 并调 `setView`（`ViewRootImpl.java` 行 1130）。行 323 的 `FLAG_HARDWARE_ACCELERATED` 决定后面是否走 `ThreadedRenderer`/RenderThread，是绘制路径的分叉点。

```java
// Session.java 行 205-220（已核实行号）
return mService.addWindow(this, window, attrs, viewVisibility, displayId,
        UserHandle.getUserId(mUid), requestedVisibilities, outInputChannel, outInsetsState,
        outActiveControls);                                                        // 行 205：旧版 add 入口
@Override
public int addToDisplayAsUser(IWindow window, WindowManager.LayoutParams attrs,
        int viewVisibility, int displayId, int userId, InsetsVisibilities requestedVisibilities,
        InputChannel outInputChannel, InsetsState outInsetsState,
        InsetsSourceControl[] outActiveControls) {                                 // 行 211：本基线实际入口
    return mService.addWindow(this, window, attrs, viewVisibility, displayId, userId,
            requestedVisibilities, outInputChannel, outInsetsState, outActiveControls); // 行 215
}
```

**逐段讲解**：`Session` 是每个 App 一个的 Binder 对象（`IWindowSession`），`addToDisplayAsUser` 是**第 2 次同步 Binder**。`outInputChannel` 是「输出型参数」——WMS 在里面填好 client 端，Binder 返回时带回 App，这是阶段 5 的前提。

`ViewRootImpl.setView` 实测在 `ViewRootImpl.java` 行 1130，其中行 1229 先 `requestLayout()`，行 1252 才 `addToDisplayAsUser`。服务端：

```java
// WindowManagerService.java 行 1708-1722（已核实行号）
res = displayPolicy.validateAddingWindowLw(attrs, callingPid, callingUid);
if (res != ADD_OKAY) {
    return res;
}
final boolean openInputChannels = (outInputChannel != null
        && (attrs.inputFeatures & INPUT_FEATURE_NO_INPUT_CHANNEL) == 0);        // 行 1713：是否要输入通道
if  (openInputChannels) {
    win.openInputChannel(outInputChannel);                                        // 行 1716：创建并回传通道
}
// ... 行 1719 起：toast 窗口隐藏策略
```

**逐段讲解**：`WMS.addWindow` 实测在行 1480；行 1685 `new WindowState(...)`，行 1830 `win.attach()`，行 1831 `mWindowMap.put(client.asBinder(), win)`。`SurfaceControl` 由 `mSurfaceControlFactory`（行 1088，默认值在行 1174 为 `SurfaceControl.Builder::new`）产生，最终在 SF 侧对应一个 Layer。`WindowStateAnimator` 由 `WindowState.java` 行 1229 `new WindowStateAnimator(this)` 创建并保存在行 660 的 `mWinAnimator`。

**关键顺序**：`new WindowState`（1685）→ `openInputChannel`（1716）→ `attach`（1830）→ 返回 `outInputChannel`。三个实体（WindowState、SurfaceControl、InputChannel）在同一次 `addWindow` 调用里一并建立。

### 2.5 阶段 5：输入通道打通与焦点窗口更新

`frameworks/base/services/core/java/com/android/server/wm/WindowState.java`、`InputMonitor.java`、`frameworks/base/core/java/android/view/ViewRootImpl.java`、`frameworks/base/services/core/java/com/android/server/input/InputManagerService.java`。

```java
// WindowState.java 行 2869-2892（已核实行号）
void openInputChannel(InputChannel outInputChannel) {
    if (mInputChannel != null) {
        throw new IllegalStateException("Window already has an input channel.");
    }
    String name = getName();
    mInputChannel = mWmService.mInputManager.createInputChannel(name);          // 行 2874：server 端
    mInputChannelToken = mInputChannel.getToken();                              // 行 2875：token 作为身份
    mInputWindowHandle.setToken(mInputChannelToken);                             // 行 2876：窗口句柄绑定
    mWmService.mInputToWindowMap.put(mInputChannelToken, this);                  // 行 2877：token 到窗口映射
    if (outInputChannel != null) {
        mInputChannel.copyTo(outInputChannel);                                   // 行 2879：client 端回传 App
    } else {
        mDeadWindowEventReceiver = new DeadWindowEventReceiver(mInputChannel);   // 行 2884：窗口已死的兜底
    }
}
```

**逐段讲解**：
- **行 2874** `InputManagerService.createInputChannel`（实测 `InputManagerService.java` 行 784，内部 `mNative.createInputChannel(name)`）创建一对 socket 通道，server 端留给 native `InputDispatcher`，client 端通过行 2879 的 `copyTo` 写进 `outInputChannel`。
- **行 2875-2877** 的 `mInputChannelToken` 是全链路的身份标识：后面的焦点设置（`InputMonitor.java` 行 464）、`WMS.java` 行 9037 的 `t.setFocusedWindow(...)` 都用它。
- **App 侧接收**：`ViewRootImpl.java` 行 1360-1378 在 `setView` 里判断 `inputChannel != null` 后执行行 1370 `mInputEventReceiver = new WindowInputEventReceiver(inputChannel, Looper.myLooper())`；类定义在行 9234 `final class WindowInputEventReceiver extends InputEventReceiver`，行 9235 构造。到这一步 App 主线程的 Looper 才具备接收输入事件的能力。

焦点窗口更新走的是 **Transaction 合并**，不是旧 API：

```java
// InputMonitor.java 行 346-352 与 行 458-467（已核实行号）
void updateInputWindowsImmediately(SurfaceControl.Transaction t) {
    mHandler.removeCallbacks(mUpdateInputWindows);
    mUpdateInputWindowsImmediately = true;
    mUpdateInputWindows.run();
    mUpdateInputWindowsImmediately = false;
    t.merge(mInputTransaction);                    // 行 350：把输入窗口信息合入显示事务
}
// ...
private void requestFocus(IBinder focusToken, String windowName) {
    if (focusToken == mInputFocus) {
        return;
    }
    mInputFocus = focusToken;
    mInputTransaction.setFocusedWindow(mInputFocus, windowName, mDisplayId);  // 行 464：焦点进 Transaction
    EventLog.writeEvent(LOGTAG_INPUT_FOCUS, "Focus request " + windowName,
            "reason=UpdateInputWindows");
}
```

**逐段讲解**：`updateInputWindowsLw`（行 324）、`setInputFocusLw`（行 358）、`setFocusedAppLw`（行 472）仍然在 `InputMonitor`，但**焦点与窗口句柄不再通过 `IMS.setInputWindows` 单独下发**，而是随 `SurfaceControl.Transaction` 一起提交给 SF。实测 `grep -rn "setInputWindows" frameworks/base/services/core/java/com/android/server/` 只命中两处**注释**（`InputMonitor.java` 行 156、`PhoneWindowManager.java` 行 4118），Java 侧 API 已不存在。

```mermaid
sequenceDiagram
    participant W as WMS system_server
    participant I as IMS system_server
    participant A as App 主线程
    participant S as SurfaceFlinger
    participant D as native InputDispatcher
    W->>I: createInputChannel 行784
    I->>D: native 注册 Connection 方法级 需核实
    W->>A: outInputChannel 回传 行2879
    A->>A: new WindowInputEventReceiver 行1370
    W->>W: InputMonitor.setInputFocusLw 行358
    W->>S: Transaction 携带 setFocusedWindow 行464
    S->>D: WindowInfosListenerInvoker 广播 行3907
    D->>A: 此后触摸事件沿 Connection 投递
```

**知识点评述**：为什么输入事件必须等 InputChannel 注册完才能到达？因为 native `InputDispatcher` 分发时按「焦点窗口 token → 已注册 Connection → socket fd」逐级查找。通道未 `copyTo` 回 App、App 未构造 `WindowInputEventReceiver`、SF 未把窗口信息广播给 Dispatcher，三者任一缺失都会导致事件被丢弃或落到旧焦点窗口。这也解释了冷启动初期「点了一下没反应」的典型现象。

**本基线核实结论**：`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` 行 590 为 `SurfaceComposerClient::getDefault()->addWindowInfosListener(mWindowInfoListener)`；`InputDispatcher.h` 行 349 定义 `class DispatcherWindowListener : public gui::WindowInfosListener`；`SurfaceFlinger.cpp` 行 3907 为 `mWindowInfosListenerInvoker->windowInfosChanged(...)`，行 8681 为 `addWindowInfosListener`。Java 侧 `frameworks/base/core/java/android/window/WindowInfosListener.java` 存在，`AccessibilityWindowsPopulator.java` 行 53 继承它。**即：旧的 Java `setInputWindows` 通道已被「WMS 写 Transaction → SF 广播 WindowInfos → InputDispatcher 监听」取代**（详见第 6 章）。

### 2.6 阶段 6：首帧绘制，VSync 到缓冲入队

`frameworks/base/core/java/android/view/ViewRootImpl.java`、`Choreographer.java`、`frameworks/base/graphics/java/android/graphics/BLASTBufferQueue.java`。

```java
// ViewRootImpl.java 行 2322-2342（已核实行号）
void scheduleTraversals() {
    if (!mTraversalScheduled) {
        mTraversalScheduled = true;
        mTraversalBarrier = mHandler.getLooper().getQueue().postSyncBarrier();  // 行 2326：同步屏障
        mChoreographer.postCallback(
                Choreographer.CALLBACK_TRAVERSAL, mTraversalRunnable, null);    // 行 2333：挂到下一帧
        notifyRendererOfFramePending();
        pokeDrawLockIfNeeded();
    }
}
void unscheduleTraversals() {
    if (mTraversalScheduled) {
        mTraversalScheduled = false;
        mHandler.getLooper().getQueue().removeSyncBarrier(mTraversalBarrier);
        mChoreographer.removeCallbacks(
                Choreographer.CALLBACK_TRAVERSAL, mTraversalRunnable, null);
    }
}
```

**逐段讲解**：
- **行 2326** `postSyncBarrier` 挡住主线程同步消息，保证遍历优先执行；**行 2333** 把 `mTraversalRunnable` 注册成 `CALLBACK_TRAVERSAL`（`Choreographer.java` 行 266 定义为 3）。
- **VSync 来源链**：HWC 硬件 VSync 中断 → `HWComposer::onVsync`（`HWComposer.cpp` 行 152，由行 106 `mComposer->registerCallback(callback)` 注册）→ `SurfaceFlinger::onComposerHalVsync`（`SurfaceFlinger.cpp` 行 2159）→ SF 的 Scheduler 采样 → App 侧 `FrameDisplayEventReceiver`（`Choreographer.java` 行 187/285/286）收到 `onVsync` → `scheduleVsyncLocked`（行 699）→ `doFrame`（行 752）→ 执行 TRAVERSAL 回调 → `doTraversal`（`ViewRootImpl.java` 行 2352）。**App 侧 VSync 与 SF 侧 VSync 的具体相位与 EventThread 分发路径属 Scheduler 边界，标注「需核实」**（`Scheduler/EventThread.cpp` 实测存在，行 176 `registerDisplayEventConnection`）。
- **后一步**：`performTraversals`（行 2771）里 `measureHierarchy`（行 2919/2959）→ `performLayout`（行 3408）→ `performDraw`（行 3627/4395）→ 行 4723 `mAttachInfo.mThreadedRenderer.draw(...)`，由 RenderThread 通过 HWUI 真正光栅化。

**本基线缓冲路径的迁移**：`ViewRootImpl.java` 行 680 声明 `private BLASTBufferQueue mBlastBufferQueue`；行 2177 `updateBlastSurfaceIfNeeded`；行 2194 `mBlastBufferQueue = new BLASTBufferQueue(mTag, mSurfaceControl, ...)`；行 2197 `createSurface()`；行 1615 `mAttachInfo.mThreadedRenderer.setBlastBufferQueue(mBlastBufferQueue)`。即 App 不再直接持有传统 `BufferQueue` 生产者句柄，而是由 `BLASTBufferQueue` 把「缓冲 + Transaction」打包后跨进程提交给 SF。行 678 的 `mSurfaceControl = new SurfaceControl()` 是它绑定的图层句柄。

```mermaid
stateDiagram-v2
    [*] --> 已添加窗口: addToDisplayAsUser 行1252 返回
    已添加窗口 --> 等待遍历: requestLayout 行1970 与 scheduleTraversals 行2322
    等待遍历 --> 等待VSync: postSyncBarrier 与 postCallback 行2333
    等待VSync --> 执行遍历: doFrame 行752 触发 doTraversal 行2352
    执行遍历 --> 绘制完成: performTraversals 行2771 与 performDraw 行4395
    绘制完成 --> 缓冲入队: BLASTBufferQueue 行2194 提交
    缓冲入队 --> 等待合成: BufferQueueLayer.onFrameAvailable 行368
    等待合成 --> [*]: SF 帧循环消费
```

**知识点评述**：`scheduleTraversals` 只是「预约」，真正干活必须等 VSync——这是全链路第 1 个「等下一拍」。冷启动里 `onCreate`/`onResume` 恰好错过一拍 VSync，就会多等约 16.7ms（60Hz）。图中每个箭头都对应一个实测方法，读者可用 `atrace gfx view` 逐段对照。

### 2.7 阶段 7：上屏合成，从 onFrameAvailable 到 HWC present

`frameworks/native/services/surfaceflinger/BufferQueueLayer.cpp`、`Scheduler/MessageQueue.cpp`、`SurfaceFlinger.cpp`、`CompositionEngine/src/CompositionEngine.cpp`、`CompositionEngine/src/Output.cpp`、`DisplayHardware/HWComposer.cpp`。

```cpp
// BufferQueueLayer.cpp 行 368-390（节选，已核实行号）
void BufferQueueLayer::onFrameAvailable(const BufferItem& item) {
    const int32_t layerId = getSequence();
    const uint64_t bufferId = item.mGraphicBuffer->getId();
    mFlinger->mFrameTracer->traceTimestamp(layerId, bufferId, item.mFrameNumber, systemTime(),
                                           FrameTracer::FrameEvent::QUEUE);          // 行 371：记录入队时刻
    ATRACE_CALL();
    {
        const nsecs_t presentTime = item.mIsAutoTimestamp ? 0 : item.mTimestamp;
        using LayerUpdateType = scheduler::LayerHistory::LayerUpdateType;
        mFlinger->mScheduler->recordLayerHistory(this, presentTime, LayerUpdateType::Buffer);
        Mutex::Autolock lock(mQueueItemLock);
        if (item.mFrameNumber == 1) {
            mLastFrameNumberReceived = 0;
        }
        // ... 行 388 起：把 BufferItem 压入内部队列
    }
}
```

**逐段讲解**：`onFrameAvailable` 由 `ContentsChangedListener::onFrameAvailable`（行 545，行 548 转发）触发。它**只登记不合成**：记 FrameTracer 时间戳、记 LayerHistory、把缓冲压进队列。实测 `grep -rn "signalLayerUpdate" frameworks/native/services/surfaceflinger/` 无任何结果，`SurfaceFlinger.cpp` 中也不存在 `onMessageReceived` 与 `INVALIDATE` 宏——旧资料的「invalidate → MessageQueue → refresh」链条在本基线已改写。

真正的帧循环入口：

```cpp
// Scheduler/MessageQueue.cpp 行 39-62（已核实行号）
void MessageQueue::Handler::dispatchFrame(int64_t vsyncId, nsecs_t expectedVsyncTime) {
    if (!mFramePending.exchange(true)) {
        mVsyncId = vsyncId;
        mExpectedVsyncTime = expectedVsyncTime;
        mQueue.mLooper->sendMessage(this, Message());    // 行 44：投一条消息而非立即合成
    }
}
void MessageQueue::Handler::handleMessage(const Message&) {
    mFramePending.store(false);
    const nsecs_t frameTime = systemTime();
    auto& compositor = mQueue.mCompositor;
    if (!compositor.commit(frameTime, mVsyncId, mExpectedVsyncTime)) {   // 行 56：应用事务
        return;
    }
    compositor.composite(frameTime, mVsyncId);                            // 行 60：合成
    compositor.sample();
#ifdef MTK_SF_DEBUG_SUPPORT
```

**逐段讲解**：`dispatchFrame`（行 39）由 VSync 回调触发，只 `sendMessage`；`handleMessage`（行 51）才在 SF 主线程 `commit` → `composite` → `sample`。`compositor` 即 `SurfaceFlinger`，其 `composite` 实测在 `SurfaceFlinger.cpp` 行 2630，内部行 2727 调 `mCompositionEngine->present(refreshArgs)`。`CompositionEngine.cpp` 行 91 的 `present` 先 `preComposition`，再逐个 `output->prepare(...)`，最后逐个 `output->present(...)`（实测片段中还有 `#ifdef MTK_MIRROR_SUPPORT` 的 `prePresent` 钩子，是本分支 MTK 定制证据）。

合成策略与 HWC 交互（均实测）：

| 环节 | 实测方法 | 文件与行号 |
|---|---|---|
| 选择合成策略 | `Output::chooseCompositionStrategy` | `Output.cpp` 行 1055、1066、1079 |
| 提交输出到 HWC | `Output::present` | `Output.cpp` 行 464 |
| 取 present fence | `Output::presentAndGetFrameFences` | `Output.cpp` 行 1705 |
| HWC 协商每图层 | `HWComposer::getDeviceCompositionChanges` | `HWComposer.cpp` 行 407 |
| 设置 GPU 合成目标 | `HWComposer::setClientTarget` | `HWComposer.cpp` 行 395 |
| 提交刷新 | `HWComposer::presentAndGetReleaseFences` | `HWComposer.cpp` 行 516 |
| VSync 回调 | `HWComposer::onVsync` | `HWComposer.cpp` 行 152 |

```mermaid
flowchart TD
    BQ[BLASTBufferQueue 提交缓冲] --> OFA[BufferQueueLayer.onFrameAvailable 行368]
    OFA --> LH[recordLayerHistory 登记 不立即合成]
    HWCVS[HWC 硬件 VSync 行152] --> SFVS[onComposerHalVsync 行2159]
    SFVS --> DISP[MessageQueue.dispatchFrame 行39]
    DISP --> HANDLE[Handler.handleMessage 行51 commit 与 composite]
    LH --> HANDLE
    HANDLE --> CE[CompositionEngine.present 行91]
    CE --> CHOOSE[Output.chooseCompositionStrategy 行1055]
    CHOOSE -->|硬件可叠合| DEV[Device 合成]
    CHOOSE -->|需 GPU| CLIENT[Client 合成 与 setClientTarget 行395]
    DEV --> VAL[HWC validate 行407]
    CLIENT --> VAL
    VAL --> PRES[HWC present 行516]
    PRES --> PANEL[刷新 Panel]
```

**知识点评述**：`onFrameAvailable` 与 `handleMessage` 之间隔着「等下一次 SF VSync」，这是全链路第 2 个「等下一拍」。HWC 侧 `validate` 决定每层走 Device 还是 Client，`present` 把最终帧交给显示硬件；HAL/驱动内部叠合与 Panel 时序属边界，不猜测（第 6 章）。

### 2.8 阶段 8：首帧可见判定与耗时上报

`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`、`WindowStateAnimator.java`、`WindowSurfaceController.java`、`ActivityRecord.java`、`ActivityMetricsLogger.java`、`frameworks/base/services/core/java/com/android/server/am/ActivityManagerShellCommand.java`。

App 画完首帧后通过 `IWindowSession.finishDrawing` 回调 WMS（这也是同步 Binder）：

```java
// WindowManagerService.java 行 2809-2831（已核实行号）
void finishDrawingWindow(Session session, IWindow client,
        @Nullable SurfaceControl.Transaction postDrawTransaction, int seqId) {
    if (postDrawTransaction != null) {
        postDrawTransaction.sanitize();
    }
    final long origId = Binder.clearCallingIdentity();
    try {
        synchronized (mGlobalLock) {
            WindowState win = windowForClientLocked(session, client, false);
            ProtoLog.d(WM_DEBUG_ADD_REMOVE, "finishDrawingWindow: %s mDrawState=%s",
                    win, (win != null ? win.mWinAnimator.drawStateToString() : "null"));
            if (win != null && win.finishDrawing(postDrawTransaction, seqId)) {   // 行 2822：推进绘制状态
                if (win.hasWallpaper()) {
                    win.getDisplayContent().pendingLayoutChanges |=
                            WindowManagerPolicy.FINISH_LAYOUT_REDO_WALLPAPER;
                }
                win.setDisplayLayoutNeeded();
                mWindowPlacerLocked.requestTraversal();                            // 行 2828：请求下一轮布局
            }
        }
    } finally {
        Binder.restoreCallingIdentity(origId);
    }
}
```

**逐段讲解**：参数 `postDrawTransaction` 是 App 侧随首帧一起提交的显示事务，WMS 在 `mGlobalLock` 内合并执行。`relayoutWindow` 实测在 `WMS.java` 行 2333，其中行 2352 取 `win.mWinAnimator`，行 2558 `winAnimator.mSurfaceController.getSurfaceControl(outSurfaceControl)`——即窗口真正拿到可用 Surface 的时刻。

状态推进链：

```java
// WindowStateAnimator.java 行 263-280（已核实行号）
boolean commitFinishDrawingLocked() {
    if (mDrawState != COMMIT_DRAW_PENDING && mDrawState != READY_TO_SHOW) {
        return false;
    }
    mDrawState = READY_TO_SHOW;                                    // 行 272：等待 show
    boolean result = false;
    final ActivityRecord activity = mWin.mActivityRecord;
    if (activity == null || activity.canShowWindows()
            || mWin.mAttrs.type == TYPE_APPLICATION_STARTING) {
        result = mWin.performShowLocked();                         // 行 279：真正 show
    }
    return result;
}
```

**逐段讲解**：`WindowState.performShowLocked` 实测在 `WindowState.java` 行 4745，行 4774 有 `mDrawState=HAS_DRAWN` 日志；`onSurfaceShownChanged` 在行 3698。真正的「显示」动作在 `WindowSurfaceController.java` 行 251 `showRobustly(SurfaceControl.Transaction t)`，其中 **行 261 `t.show(mSurfaceControl)`**——这就是本基线「`SurfaceControl.Transaction.show`」的确凿位置（旧资料常写成 `WindowStateAnimator` 直接 show，本基线由 `WindowSurfaceController` 封装）。

**开机动画退出**：`WMS.java` 行 655 `mBootAnimationStopped`、行 3728 `enableScreenAfterBoot`、行 3795 `performEnableScreen`，行 3828 有 `Waited %dms for all windows to be drawn` 日志——系统在等所有窗口 drawn 后才允许关掉 bootanimation，这是首帧可见的系统级闸门。

耗时上报：

```java
// ActivityRecord.java 行 6467-6483（节选，已核实行号）
private void onWindowsDrawn(long timestampNs) {
    final TransitionInfoSnapshot info = mTaskSupervisor
            .getActivityMetricsLogger().notifyWindowsDrawn(this, timestampNs);    // 行 6468：算耗时
    final boolean validInfo = info != null;
    final int windowsDrawnDelayMs = validInfo ? info.windowsDrawnDelayMs : INVALID_DELAY;
    final @WaitResult.LaunchState int launchState =
            validInfo ? info.getLaunchState() : WaitResult.LAUNCH_STATE_UNKNOWN;
    if (validInfo || this == getDisplayArea().topRunningActivity()) {
        mTaskSupervisor.reportActivityLaunched(false /* timeout */, this,
                windowsDrawnDelayMs, launchState);                                // 行 6477：通知 WaitResult
    }
    finishLaunchTickingLocked();
    if (task != null) {
        task.setHasBeenVisible(true);
    }
}
```

**逐段讲解**：`ActivityRecord.java` 行 6617 以 `SystemClock.elapsedRealtimeNanos()` 触发 `onWindowsDrawn`；行 652/6404 的 `firstWindowDrawn` 是 dumpsys 里可见的标志位。`ActivityMetricsLogger.java` 行 723 `notifyWindowsDrawn` 里行 731 `info.mWindowsDrawnDelayMs = info.calculateDelay(timestampNs)`、行 734 构造 `TransitionInfoSnapshot`（行 419 定义 `windowsDrawnDelayMs`，行 448 赋值），行 1090 `logAppDisplayed` 打出 `Displayed` 日志（行 1104 `TimeUtils.formatDuration`）。起点就是 2.1 提到的 `ActivityStarter.java` 行 658 `notifyActivityLaunching`。

`am start -W` 的输出实测在 `ActivityManagerShellCommand.java`：行 689 `pw.println("TotalTime: " + result.totalTime)`、行 691 `WaitTime`。**首帧耗时的三段口径**：`ThisTime`（本次 Activity）、`TotalTime`（含进程启动等一系列，`result.totalTime`）、`WaitTime`（`endTime-startTime`，含 `am` 命令自身开销）。

```mermaid
stateDiagram-v2
    [*] --> DRAW_PENDING: addWindow 行1480
    DRAW_PENDING --> COMMIT_DRAW_PENDING: relayoutWindow 行2333 分配 Surface
    COMMIT_DRAW_PENDING --> READY_TO_SHOW: finishDrawingWindow 行2809 与 commitFinishDrawingLocked 行263
    READY_TO_SHOW --> HAS_DRAWN: performShowLocked 行4745 与 t.show 行261
    HAS_DRAWN --> 窗口可见: onWindowsDrawn 行6467 与 windowsDrawnDelayMs 行448
    窗口可见 --> [*]: performEnableScreen 行3795 退出开机动画
```

### 2.9 贯通性五问（同步/异步、可见性、卡顿定位、输入前置、冷热启动）

#### 问答一：链上哪些步骤是同步 Binder，哪些是异步消息，各在哪个线程

| 交互 | 语义 | 发起线程 | 接收线程 | 实测证据 |
|---|---|---|---|---|
| App → ATMS `startActivityAsUser` | **同步 Binder** | App 主线程 | system_server Binder 线程 | `Instrumentation.java` 行 2016、`ATMS.java` 行 1232 |
| ATMS → App `scheduleTransaction` | **异步 Binder + Handler 消息** | system_server 线程 | App 主线程 H | `ClientTransaction.java` 行 136、`ActivityThread.java` 行 1858 |
| App → WMS `addToDisplayAsUser` | **同步 Binder** | App 主线程 | system_server Binder 线程 | `Session.java` 行 211/215 |
| App → WMS `relayoutWindow` / `finishDrawing` | **同步 Binder** | App 主线程 | system_server Binder 线程 | `WMS.java` 行 2333/2809 |
| WMS → SF `SurfaceControl.Transaction` | **异步事务**，随帧生效 | system_server `mGlobalLock` 内 | SF 主线程 commit | `InputMonitor.java` 行 350、`WindowSurfaceController.java` 行 261 |
| App → SF 缓冲提交 | **异步**，无 Binder 阻塞 | App 主线程与 RenderThread | SF 帧循环 | `ViewRootImpl.java` 行 2194、`BufferQueueLayer.cpp` 行 368 |
| HWC → SF VSync | **异步回调** | HAL 回调线程 | SF 主线程 MessageQueue | `HWComposer.cpp` 行 152、`MessageQueue.cpp` 行 39 |
| Zygote fork | **异步**，socket 请求 | system_server | 新 App 进程 | 方法级描述，标注「需核实」 |

**结论**：整条链只有 3 处会让 App 主线程同步阻塞（startActivity、addView、relayout/finishDrawing），其余全靠消息队列、VSync 回调与事务批量推进。这也是「启动耗时大头往往不在 Binder 等待，而在等 VSync 与等绘制」的原因。

#### 问答二：为什么 onCreate 完成不等于用户看到界面

`onCreate` 结束（`performLaunchActivity`，`ActivityThread.java` 行 3582）时，系统只完成了：Activity 对象创建、`attach`、Application/Instrumentation 绑定、DecorView 构造。**后面还差 6 步**：

1. `onResume`（`performResumeActivity` 行 4791）与 `handleResumeActivity` 行 4864 的 addView 决策；
2. `WindowManagerGlobal.addView` 行 304 → WMS `addWindow` 行 1480 建立 WindowState/SurfaceControl/InputChannel；
3. `scheduleTraversals` 行 2322 预约并**等待下一次 VSync**；
4. `performTraversals` 行 2771 的 measure/layout/draw 与 RenderThread 光栅化；
5. `BLASTBufferQueue` 行 2194 入队 → SF `onFrameAvailable` 行 368 → **等待下一次 SF VSync** → `MessageQueue.handleMessage` 行 51 → `CompositeEngine.present` 行 91 → HWC `presentAndGetReleaseFences` 行 516；
6. `finishDrawingWindow` 行 2809 → `commitFinishDrawingLocked` 行 263 → `t.show` 行 261 → `onWindowsDrawn` 行 6467。

只有第 6 步完成，`am start -W` 的 `TotalTime` 才被记录。中间的两次 VSync 等待是固有延迟（60Hz 下各约 16.7ms，最坏叠加 2 帧）。

#### 问答三：首帧卡顿该从哪几段分别定位，各用什么命令

| 分段 | 对应源码 | 推荐命令 | 判读要点 |
|---|---|---|---|
| AMS 栈构建 | `ActivityStarter.execute` 行 648、`startActivityInner` 行 1777 | `adb shell dumpsys activity activities`、`logcat -s ActivityTaskManager` | 看 `mGlobalLock` 持锁时长与 Task 复用是否符合预期 |
| 进程启动 | `ActivityTaskSupervisor.startSpecificActivity` 行 1039、`ActivityThread.main` 行 7895 | `am start -W`、`logcat -s ActivityManager` 的 `Start proc` | `ThisTime` 与 `TotalTime` 差值大 = fork/Application 慢 |
| 窗口创建 | `WMS.addWindow` 行 1480、`openInputChannel` 行 2869 | `adb shell dumpsys window windows`、`dumpsys input` | 窗口是否已 add、InputChannel 是否建立、焦点是否指向新窗口 |
| 绘制 | `scheduleTraversals` 行 2322、`performTraversals` 行 2771 | `adb shell dumpsys gfxinfo 包名`、`adb shell atrace gfx view sched -t 5` | 首帧 `Draw`/`Measure`/`Layout` 段是否超 16.7ms |
| 合成 | `BufferQueueLayer.onFrameAvailable` 行 368、`MessageQueue.handleMessage` 行 51 | `adb shell dumpsys SurfaceFlinger --timestats`、`--list` | SF 侧 commit/composite 耗时、图层数是否过多 |
| HWC present | `HWComposer.presentAndGetReleaseFences` 行 516 | `adb shell dumpsys SurfaceFlinger` 合成策略段、FrameTimeline 数据 | present fence 等待长 = 驱动/面板侧慢；FrameTimeline 精确读取命令标注「需核实」 |

> 分段口诀：先用 `am start -W` 看总耗时，再用 `atrace` 把时间轴切成「AMS 段 / 进程段 / WMS 段 / App 绘制段 / SF 段」，最后用 `dumpsys` 对齐各自状态。**不要一上来就调 App 的布局**——冷启动慢常常在进程与首帧等待上。

#### 问答四：输入事件为什么必须等 InputChannel 注册完才能到这个 Activity

见 2.5。三个必要条件缺一不可：WMS 侧 `createInputChannel`（行 2874）建立 server 端与 token；`copyTo(outInputChannel)`（行 2879）把 client 端回传且 App 构造 `WindowInputEventReceiver`（行 1370）；焦点窗口信息经 `SurfaceControl.Transaction`（`InputMonitor.java` 行 464）随 SF 的 `WindowInfosListenerInvoker`（`SurfaceFlinger.cpp` 行 3907）广播给 native `InputDispatcher`（`InputDispatcher.cpp` 行 590 注册监听）。`InputDispatcher` 按「焦点 token → Connection → socket」投递，任一环缺失事件就到不了新 Activity。

#### 问答五：冷启动与热启动在这条链上的分叉点

| 阶段 | 冷启动 | 热启动 | 分叉点源码 |
|---|---|---|---|
| 2 栈决策 | 新建 Task/ActivityRecord | 复用已有 Task，可能仅 `moveToFront` | `ActivityStarter.java` 行 1864/1869、`TaskDisplayArea.java` 行 969 |
| 3 进程 | Zygote fork + `ActivityThread.main` + Application.onCreate | **跳过**，进程已存在 | `ActivityTaskSupervisor.startSpecificActivity` 行 1039 的 `wpc.hasThread` 判定 |
| 3 生命周期 | 完整 onCreate→onStart→onResume | 通常只 onRestart→onStart→onResume，或仅 onResume | `ActivityThread.java` 行 3582/4791 |
| 4 窗口 | 新建 WindowState / SurfaceControl / InputChannel | 窗口可能未销毁，只走 relayout 与 show | `WMS.java` 行 1480 与行 2333 |
| 6/7 首帧 | 必须完整画一帧并合成 | 若 Surface 未丢失，可能只重放上一帧缓冲 | `ViewRootImpl.java` 行 2177 `updateBlastSurfaceIfNeeded` |

**结论**：分叉点集中在**阶段 2 的 Task 复用判定**与**阶段 3 的 `startSpecificActivity` 进程存在性判定**；阶段 6/7 是否重画取决于窗口/Surface 是否被销毁。因此热启动优化重点是「保活进程 + 保活 Surface」，冷启动优化重点是「缩短 fork/Application 与首帧绘制」。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 全链路时序图（App / AMS / WMS / IMS / SF / HWC / kernel）

```mermaid
sequenceDiagram
    participant APP as App 进程
    participant AMS as system_server AMS
    participant WMS as system_server WMS
    participant IMS as system_server IMS
    participant SF as SurfaceFlinger
    participant HWC as HWC HAL
    participant KER as kernel
    APP->>APP: Activity.startActivity 行5912
    APP->>APP: Instrumentation.execStartActivity 行1984
    APP->>AMS: 同步 Binder startActivityAsUser 行2016
    AMS->>AMS: ActivityStarter.execute 行648 记录启动起点
    AMS->>AMS: executeRequest 行848 与 startActivityInner 行1777
    AMS->>WMS: getOrCreateRootTask 行961 复用或新建 Task
    WMS-->>AMS: 返回目标 Task 与挂载 ActivityRecord 行1905
    AMS->>KER: 请求 Zygote fork 新进程 方法级 需核实
    KER-->>APP: ActivityThread.main 行7895
    APP->>APP: Application 与 Activity.onCreate 行3582
    AMS->>APP: 异步投递 ClientTransaction 行136
    APP->>APP: performResumeActivity 行4791 与 handleResumeActivity 行4864
    APP->>WMS: 同步 Binder WindowManagerGlobal.addView 行304
    WMS->>WMS: Session.addToDisplayAsUser 行211
    WMS->>WMS: addWindow 行1480 创建 WindowState 行1685
    WMS->>SF: SurfaceControl 与 Layer 建立 行1174
    WMS->>IMS: createInputChannel 行784
    IMS->>KER: native InputDispatcher 注册 Connection 方法级 需核实
    WMS-->>APP: outInputChannel 回传 client 端 行2879
    APP->>APP: new WindowInputEventReceiver 行1370
    WMS->>SF: Transaction 携带 setFocusedWindow 行464
    SF->>IMS: WindowInfosListenerInvoker 广播 行3907
    APP->>APP: requestLayout 行1970 与 scheduleTraversals 行2322
    HWC->>KER: 硬件 VSync 中断 行152
    KER->>SF: onComposerHalVsync 行2159
    SF->>APP: App 侧 VSync 经 EventThread 分发 方法级 需核实
    APP->>APP: performTraversals 行2771 measure layout draw
    APP->>SF: BLASTBufferQueue 提交首帧缓冲 行2194
    SF->>SF: BufferQueueLayer.onFrameAvailable 行368
    SF->>SF: MessageQueue.handleMessage 行51 commit 与 composite
    SF->>HWC: CompositionEngine.present 行91 与 validate 行407
    HWC->>KER: presentAndGetReleaseFences 行516 送 Panel
    APP->>WMS: relayoutWindow 行2333 与 finishDrawingWindow 行2809
    WMS->>SF: SurfaceControl.Transaction.show 行261
    WMS->>AMS: ActivityRecord.onWindowsDrawn 行6467
    AMS->>AMS: notifyWindowsDrawn 记录 windowsDrawnDelayMs 行723
    WMS->>WMS: performEnableScreen 退出开机动画 行3795
    Note over APP,KER: 至此用户才真正看见第一帧像素
```

> **participant 命名说明**：`system_server AMS` 是本专题对 AMS 与 ATMS 的合称；本基线实际服务端类是 `ActivityTaskManagerService`（`startActivityAsUser` 行 1232），WMS/IMS 与它同处 `system_server` 但为不同 Binder 服务。全文 39 条消息覆盖 8 个阶段，已逐行自检：所有标签仅含中文、英文、数字、点号、下划线与空格，不含括号、方括号、花括号、尖括号、分号、井号、引号与反引号。

### 3.2 跨模块数据流向图

```mermaid
flowchart LR
    subgraph APPG[App 进程]
        A1[startActivity]
        A2[ActivityRecord 生命周期]
        A3[ViewRootImpl 与 View 树]
        A4[BLASTBufferQueue 缓冲生产]
    end
    subgraph SYSG[system_server]
        S1[AMS 与 ATMS 栈决策]
        S2[WMS 窗口与 SurfaceControl]
        S3[IMS 输入通道与焦点]
    end
    subgraph SFG[surfaceflinger]
        F1[Layer 与 BufferQueueLayer]
        F2[MessageQueue 帧循环]
        F3[CompositionEngine 合成]
    end
    A1 -->|同步 Binder 请求| S1
    S1 -->|ClientTransaction 异步| A2
    A2 -->|addView 同步 Binder| S2
    S2 -->|createInputChannel| S3
    S2 -->|Transaction 图层属性| F1
    S3 -->|WindowInfos 广播| F2
    S3 -->|client 端 InputChannel 回传| A3
    A3 -->|绘制命令| A4
    A4 -->|缓冲与事务| F1
    F1 -->|onFrameAvailable| F2
    F2 -->|commit 与 composite| F3
    F3 -->|validate 与 present| HWC[HWC HAL]
    HWC -->|硬件刷新| PANEL[Panel]
    S1 -.->|Zygote fork 请求| KER[kernel]
    KER -.->|新进程| A2
```

**知识点评述**：这张图把「控制流」与「数据流」画在同一张图里：实线为主链路，虚线为进程创建支线。注意 `WindowInfos 广播` 与 `缓冲与事务` 是两条互不依赖的入口，最终都在 SF 帧循环汇合；这正是「输入焦点先就绪、像素后到达」却不互相阻塞的结构基础。

### 3.3 首帧缓冲与窗口状态流转图

```mermaid
stateDiagram-v2
    [*] --> 无窗口: startActivity 已返回
    无窗口 --> 窗口已建: addWindow 行1480
    窗口已建 --> DRAW_PENDING: 分配 Surface 行2558
    DRAW_PENDING --> 缓冲生产中: performTraversals 行2771
    缓冲生产中 --> 队列中: BLAST 提交 行2194
    队列中 --> 合成中: onFrameAvailable 行368 与 handleMessage 行51
    合成中 --> 已上屏: HWC present 行516
    已上屏 --> READY_TO_SHOW: finishDrawingWindow 行2809
    READY_TO_SHOW --> HAS_DRAWN: t.show 行261 与 performShowLocked 行4745
    HAS_DRAWN --> [*]: onWindowsDrawn 行6467
```

**知识点评述**：把 2.6 的绘制状态图与 2.8 的窗口状态图并起来看，会发现「缓冲已上屏」与「窗口 HAS_DRAWN」是两条独立推进的状态机——前者属于 SF 数据面，后者属于 WMS 控制面。系统认定「首帧可见」要求两者都到达终态，这就是 `finishDrawingWindow` 必须由 App 回调 WMS 的原因。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 完整讲一遍从 startActivity 到首帧上屏经过哪些模块
**常考厂商**：字节 / 华为 / 小米（必问）
**考点**：全链路与职责边界
**答案**：8 阶段——App `Activity.startActivity`（`Activity.java` 行 5912）→ `Instrumentation.execStartActivity`（行 1984）→ 同步 Binder 到 `ActivityTaskManagerService.startActivityAsUser`（行 1232）→ `ActivityStarter.execute`（行 648）与 `startActivityInner`（行 1777）建栈 → `ActivityTaskSupervisor.startSpecificActivity`（行 1039）拉进程 → `ActivityThread.handleResumeActivity`（行 4864）触发 addView → `WMS.addWindow`（行 1480）建 WindowState/SurfaceControl/InputChannel → `ViewRootImpl.scheduleTraversals`（行 2322）等 VSync 画帧 → `BLASTBufferQueue`（行 2194）入队 → `BufferQueueLayer.onFrameAvailable`（行 368）与 `MessageQueue.handleMessage`（行 51）合成 → `HWComposer.presentAndGetReleaseFences`（行 516）上屏 → `WMS.finishDrawingWindow`（行 2809）与 `ActivityRecord.onWindowsDrawn`（行 6467）收口。
**加分项 / 追问**：哪几步是同步 Binder？→ 只有 `startActivity`、`addView`、`relayout/finishDrawing` 三处，`scheduleTransaction` 是异步 Binder + Handler 消息。

### Q2. 本基线里 ActivityStack 还在吗？栈到底由谁管
**常考厂商**：OPPO / vivo / 荣耀
**考点**：版本演进辨识
**答案**：**不在**。实测 `ls .../wm/ActivityStack.java` 返回 `No such file or directory`，`grep -rn "class ActivityStack" frameworks/base/services/` 无结果；`ActivityStackSupervisor.java` 同样不存在。本基线由 `Task.java` 行 229 `class Task extends TaskFragment`、`TaskDisplayArea.java` 行 961 `getOrCreateRootTask`、`ActivityTaskSupervisor.java` 行 167 承担栈与调度职责。
**加分项 / 追问**：那 `startActivityInner` 里怎么复用栈？→ `ActivityStarter.java` 行 1864 `setNewTask` 与行 1866 `addOrReparentStartingActivity` 二选一，`TaskDisplayArea.java` 行 969 `getRootTask` 先尝试复用。

### Q3. onCreate 完成是不是就代表用户看到界面了
**常考厂商**：腾讯 / 阿里 / 美团
**考点**：生命周期与绘制解耦
**答案**：不是。`onCreate` 在 `ActivityThread.performLaunchActivity`（行 3582）结束；此后还要 `performResumeActivity`（行 4791）、`handleResumeActivity`（行 4864）走 addView、`WMS.addWindow`（行 1480）建窗、`scheduleTraversals`（行 2322）等 VSync、`performTraversals`（行 2771）绘制、SF 合成（`MessageQueue.cpp` 行 51）、HWC present（`HWComposer.cpp` 行 516）、`finishDrawingWindow`（`WMS.java` 行 2809）与 `t.show`（`WindowSurfaceController.java` 行 261）。`onWindowsDrawn`（`ActivityRecord.java` 行 6467）才是系统认定的可见时刻。
**加分项 / 追问**：中间有几次等 VSync？→ 至少两次，App 绘制前一次、SF 合成前一次，60Hz 下最坏叠加约 33ms。

### Q4. WMS.addWindow 一次调用到底创建了哪些东西
**常考厂商**：小米 / 字节
**考点**：窗口三件套
**答案**：`WMS.java` 行 1480 入口，行 1685 `new WindowState`，行 1713-1716 判定并调用 `win.openInputChannel(outInputChannel)`，行 1830 `win.attach()`，行 1831 `mWindowMap.put`。`SurfaceControl` 经行 1088/1174 的 `mSurfaceControlFactory` 产生并对应 SF Layer；`WindowStateAnimator` 由 `WindowState.java` 行 1229 创建、行 660 `mWinAnimator` 持有。
**加分项 / 追问**：InputChannel 的 client 端怎么回 App？→ `WindowState.java` 行 2879 `mInputChannel.copyTo(outInputChannel)` 写输出型 Binder 参数，`ViewRootImpl.java` 行 1370 再构造 `WindowInputEventReceiver`。

### Q5. 输入焦点是怎么从 WMS 传到 native InputDispatcher 的
**常考厂商**：华为 / 大疆 / 车厂
**考点**：本基线输入架构迁移
**答案**：**不再走 `IMS.setInputWindows`**。实测 Java 侧该方法不存在（仅 `InputMonitor.java` 行 156、`PhoneWindowManager.java` 行 4118 两处注释提及）。本基线由 `InputMonitor.java` 行 464 `mInputTransaction.setFocusedWindow(...)` 写入 `SurfaceControl.Transaction`，行 350 `t.merge(mInputTransaction)` 合入显示事务；SF 侧 `SurfaceFlinger.cpp` 行 3907 `mWindowInfosListenerInvoker->windowInfosChanged(...)` 广播，native `InputDispatcher.cpp` 行 590 `addWindowInfosListener(mWindowInfoListener)`、`InputDispatcher.h` 行 349 `DispatcherWindowListener` 接收。
**加分项 / 追问**：`setInputWindows` 在 native 还留着吗？→ 仅在 `inputflinger/tests/InputDispatcher_test.cpp` 的测试用例里作为内部方法出现，生产路径已改为监听回调驱动。

### Q6. Choreographer 的 VSync 源头是 HWC 吗
**常考厂商**：OPPO / 荣耀
**考点**：VSync 全链路
**答案**：源头是 HWC 硬件 VSync 中断：`HWComposer.cpp` 行 106 `registerCallback` 注册、行 152 `onVsync` 接收，`SurfaceFlinger.cpp` 行 2159 `onComposerHalVsync` 进入 SF；App 侧 `Choreographer.java` 行 151 `USE_VSYNC`、行 187/285/286 `FrameDisplayEventReceiver`、行 699 `scheduleVsyncLocked`、行 752 `doFrame` 订阅 SF 分发的 VSync。中间的 Scheduler 采样与 `EventThread` 相位（`Scheduler/EventThread.cpp` 行 176）属边界，具体相位标注「需核实」。
**加分项 / 追问**：App 和 SF 的 VSync 是同一个吗？→ 同源但不同相位，SF 侧有偏移让 App 画完的缓冲赶上合成窗口。

### Q7. 本基线 App 是怎么把首帧缓冲交给 SF 的
**常考厂商**：字节 / 快手
**考点**：BLAST 迁移
**答案**：走 `BLASTBufferQueue`。实测 `ViewRootImpl.java` 行 680 声明 `mBlastBufferQueue`，行 1615 `setBlastBufferQueue`，行 2177 `updateBlastSurfaceIfNeeded`，行 2194 `new BLASTBufferQueue(mTag, mSurfaceControl, ...)`，行 2197 `createSurface()`；文件实际位于 `frameworks/base/graphics/java/android/graphics/BLASTBufferQueue.java`。SF 侧 `BufferQueueLayer.cpp` 行 368 `onFrameAvailable` 接收，由行 545/548 的 `ContentsChangedListener` 转发。
**加分项 / 追问**：`onFrameAvailable` 里会立刻合成吗？→ 不会，只记 FrameTracer 时间戳与 `recordLayerHistory`，真正的合成在 `MessageQueue.cpp` 行 51-60。

### Q8. SurfaceFlinger 的帧循环入口在哪，onMessageReceived 还在吗
**常考厂商**：小米 / vivo
**考点**：SF 架构演进
**答案**：**`onMessageReceived` 与 `INVALIDATE` 消息已不存在**（实测 `SurfaceFlinger.cpp` 中 grep 无结果，`signalLayerUpdate` 全 SF 目录亦无结果）。本基线入口是 `Scheduler/MessageQueue.cpp` 行 39 `dispatchFrame` → 行 51 `Handler::handleMessage` → 行 56 `compositor.commit` → 行 60 `compositor.composite` → `sample`；`SurfaceFlinger::composite` 定义在 `SurfaceFlinger.cpp` 行 2630，行 2727 调 `mCompositionEngine->present(refreshArgs)`（`CompositionEngine.cpp` 行 91）。
**加分项 / 追问**：`SurfaceFlinger.cpp` 行 4238 的 `invalidateLayerStack` 是什么？→ 处理脏区域失效，不是旧版的消息循环 invalidate，别混淆。

### Q9. 首帧可见由谁判定，TotalTime 从哪来
**常考厂商**：腾讯 / 美团 / 车厂
**考点**：耗时统计口径
**答案**：App 画完调 `WMS.finishDrawingWindow`（行 2809）→ `WindowStateAnimator.commitFinishDrawingLocked`（行 263）推进到 `READY_TO_SHOW` → `WindowState.performShowLocked`（行 4745）→ `WindowSurfaceController.showRobustly`（行 251）中行 261 `t.show(mSurfaceControl)` → `ActivityRecord.onWindowsDrawn`（行 6467）→ `ActivityMetricsLogger.notifyWindowsDrawn`（行 723）算 `info.calculateDelay(timestampNs)`，结果落在 `TransitionInfoSnapshot.windowsDrawnDelayMs`（行 419/448）。`am start -W` 的 `TotalTime` 实测打印于 `ActivityManagerShellCommand.java` 行 689。计时起点是 `ActivityStarter.java` 行 658 `notifyActivityLaunching`。
**加分项 / 追问**：网传的 `mLaunchStartTime` 呢？→ 本基线 `ActivityMetricsLogger.java` 实测无该字段，别在面试里背错。

### Q10. 首帧卡顿怎么分段定位
**常考厂商**：字节 / 快手 / 大疆
**考点**：性能定位方法论
**答案**：按 6 段切——AMS 栈构建（`dumpsys activity activities`）、进程启动（`am start -W` 的 ThisTime/TotalTime 差值、`logcat ActivityManager` 的 `Start proc`）、窗口创建（`dumpsys window windows`、`dumpsys input`）、绘制（`dumpsys gfxinfo 包名`、`atrace gfx view`）、合成（`dumpsys SurfaceFlinger --timestats`）、HWC present（合成策略与 FrameTimeline，精确读取命令标注「需核实」）。对应源码见 2.9 问答三表格。
**加分项 / 追问**：`TotalTime` 很大但 `ThisTime` 很小说明什么？→ 时间花在进程启动或前一个 Activity 的 pause，不在目标 Activity 自身绘制。

---

## 5. 新手阅读指引

### 阶段一：先鸟瞰（建立进程与阶段坐标系）

#### 第 1 步：读本文 1.4 与 3.1
- **读什么**：1.4 两张总览图、3.1 全链路时序图。
- **为什么读**：先记住「8 个阶段、4 个进程、3 次同步 Binder、2 次等 VSync」，再逐段深入不会迷路。
- **答案要点**：阶段 1/2 在 system_server 决策；阶段 3/4/6 在 App 主线程；阶段 7 在 SF；阶段 8 回到 system_server 收口。
- **自测问题**：`addView` 是在 `onCreate` 里执行的吗？（不是，在 `handleResumeActivity` 行 4864 之后。）

#### 第 2 步：读本文 2.0 全景对照表
- **读什么**：2.0 表的「线程」与「阻塞点」两列。
- **为什么读**：分清同步与异步是理解启动耗时分布的前提。
- **答案要点**：App 主线程只在 3 处同步阻塞。
- **自测问题**：`scheduleTransaction` 会不会让 App 主线程同步等待？（不会，它只是投递消息。）

### 阶段二：跟主链路（按 8 阶段顺序读码）

#### 第 3 步：起点与栈决策
- **读什么**：`Instrumentation.java` 行 1984-2018、`ActivityTaskManagerService.java` 行 1232-1258、`ActivityStarter.java` 行 648-712 与行 1852-1875、`TaskDisplayArea.java` 行 961-990。
- **为什么读**：这段决定「谁在调、请求怎么组装、栈怎么复用」。
- **答案要点**：1）行 2016 是第一次同步 Binder；2）行 658 是耗时计时起点；3）行 1864/1866 是新建与复用的分叉；4）`ActivityStack` 在本基线不存在。
- **自测问题**：`getOrCreateRootTask` 先做什么？（`TaskDisplayArea.java` 行 969 先尝试复用已有 rootTask。）

#### 第 4 步：生命周期到窗口建立
- **读什么**：`ActivityThread.java` 行 4864-4900、`WindowManagerGlobal.java` 行 304-332、`Session.java` 行 205-220、`WMS.java` 行 1708-1722 与 1685/1830/1831。
- **为什么读**：这是「Activity 变成窗口」的转折点。
- **答案要点**：1）`onResume` 早于 `addView`；2）`outInputChannel` 是输出型参数；3）WindowState、SurfaceControl、InputChannel 在同一次 `addWindow` 里建立。
- **自测问题**：`addToDisplayAsUser` 是同步还是异步？（同步 Binder。）

#### 第 5 步：输入通道与焦点
- **读什么**：`WindowState.java` 行 2869-2892、`ViewRootImpl.java` 行 1360-1378、`InputMonitor.java` 行 346-352 与 458-467、`InputDispatcher.cpp` 行 590、`SurfaceFlinger.cpp` 行 3907。
- **为什么读**：理解「为什么输入框要等窗口真正就绪才能响应」。
- **答案要点**：token 是身份；焦点随 Transaction 走；`WindowInfosListener` 取代旧 `setInputWindows`。
- **自测问题**：焦点设好了但 InputChannel 没回传，能收到按键吗？（不能，Dispatcher 找不到 Connection。）

### 阶段三：抠细节（绘制、合成、可见）

#### 第 6 步：绘制与合成
- **读什么**：`ViewRootImpl.java` 行 2322-2342 与 2771/3408/4395、`Choreographer.java` 行 448/699/752、`MessageQueue.cpp` 行 39-62、`SurfaceFlinger.cpp` 行 2630-2660、`CompositionEngine.cpp` 行 91-118、`HWComposer.cpp` 行 395/407/516。
- **为什么读**：两个 VSync 节拍与批量合成是首帧延迟的主要来源。
- **答案要点**：1）`postSyncBarrier` 保证遍历优先；2）`onFrameAvailable` 只登记不合成；3）`handleMessage` 才是 SF 帧循环；4）`validate` 决定 Device/Client 策略。
- **自测问题**：App 一帧内提交 3 次缓冲，SF 合成几次？（一次，攒批。）

#### 第 7 步：可见判定与耗时
- **读什么**：`WMS.java` 行 2809-2831、`WindowStateAnimator.java` 行 263-280、`WindowSurfaceController.java` 行 251-261、`ActivityRecord.java` 行 6467-6483、`ActivityMetricsLogger.java` 行 723-740、`ActivityManagerShellCommand.java` 行 680-695。
- **为什么读**：把「画完」与「可见」两个概念彻底分开。
- **答案要点**：`READY_TO_SHOW` → `HAS_DRAWN` 是 WMS 控制面状态机；`t.show` 才是系统认可的 show；`windowsDrawnDelayMs` 是 TotalTime 的真实来源。
- **自测问题**：`performEnableScreen` 在等什么？（`WMS.java` 行 3828 日志表明在等所有窗口 drawn，然后才允许退出开机动画。）

### 阶段四：动手验证

```bash
# 1 总耗时与分段口径
adb shell am start -W -n 包名/Activity全名
# 2 栈与 ActivityRecord 状态
adb shell dumpsys activity activities | grep -iE "ResumedActivity|firstWindowDrawn| Hist"
# 3 窗口与 Surface 是否建立
adb shell dumpsys window windows | grep -iE "Window #|mSurface|mDrawState"
# 4 焦点与输入通道
adb shell dumpsys input | grep -iE "FocusedWindow|FocusedApplication"
adb shell dumpsys window | grep -iE "mCurrentFocus|mFocusedApp"
# 5 App 绘制段
adb shell dumpsys gfxinfo 包名
adb shell atrace gfx view wm sched -t 5
# 6 SF 合成段
adb shell dumpsys SurfaceFlinger --list
adb shell dumpsys SurfaceFlinger --timestats
# 7 事件日志里的 Displayed 与启动计时
adb logcat -s ActivityTaskManager ActivityManager WindowManager | grep -iE "Displayed|Start proc|finishDrawing"
```

- **自测问题**：冷启动时 `dumpsys activity activities` 里 `firstWindowDrawn=false` 持续很久，最可能卡在哪几段？（进程启动、等 VSync、`finishDrawingWindow` 未回调。）

---

## 6. 边界说明

### 深入分析（强耦合的跨进程 / Native 环节，只给调用点与作用）

1. **Zygote fork 与 Native 进程创建**：`ActivityTaskSupervisor.startSpecificActivity`（`ActivityTaskSupervisor.java` 行 1039）在进程不存在时走 `mService.startProcessAsync`（方法级描述），经 Zygote socket fork 后反射调 `ActivityThread.main`（行 7895）。fork 内部的 namespace、资源继承与 `ProcessList` 打分逻辑不在本文范围，**内部实现标注「需核实」**。
2. **native InputDispatcher 的 Connection 注册**：`InputManagerService.createInputChannel`（`InputManagerService.java` 行 784）只暴露 Java 入口，内部 `mNative.createInputChannel` 与 `InputDispatcher` 的 `Connection`/socket fd 管理在 `frameworks/native/services/inputflinger/`，本文只描述接口作用，**不猜测内部实现**。可确认的是 `InputDispatcher.cpp` 行 590 通过 `addWindowInfosListener` 接收窗口信息。
3. **Composer HAL 与 Panel 刷新**：`HWComposer.cpp` 行 395 `setClientTarget`、行 407 `getDeviceCompositionChanges`、行 516 `presentAndGetReleaseFences` 是已核实的调用点；`validate`/`present` 的硬件叠合决策、Panel 时序、fence 语义在 HAL/驱动侧，**属边界，不展开**。
4. **Scheduler / VSync 相位**：`HWComposer::onVsync`（行 152）→ `SurfaceFlinger::onComposerHalVsync`（行 2159）→ `MessageQueue::dispatchFrame`（行 39）这一条已核实；App 侧 `Choreographer` 与 SF 侧 `EventThread` 之间的采样、相位偏移（`VsyncConfiguration`）**标注「需核实」**，仅给出 `Choreographer.java` 行 285/286 的订阅点。
5. **FrameTimeline 首帧数据**：`FrameTimeline/FrameTimeline.h` 行 279/355 定义 `FrameTimeline`、行 460 `addSurfaceFrame` 已核实存在，但本文**未亲自核实**取首帧数据的具体 `dumpsys`/perfetto 命令，统一标注「需核实」，只把它作为可观测手段列出（见 4 Q10、5 阶段四）。
6. **Gralloc 与缓冲内存**：`BLASTBufferQueue` / `BufferQueueLayer` 背后 buffer 的分配与格式协商在 Gralloc HAL，本文只关心「缓冲何时入队、何时被消费」。

### 简要说明（弱相关，一句话带过）

- **Skia/HWUI 光栅化细节**：`ViewRootImpl.java` 行 4723 `mThreadedRenderer.draw` 之后的渲染管线不在本文范围。
- **多 Display / 分屏 / 折叠屏**：`TaskDisplayArea.java` 行 961 的 `windowingMode` 分支会改变 Task 决策，本文以单屏冷启动主链路为准。
- **StartingWindow 与转场动画**：会先显示预览窗口，`ActivityRecord.java` 行 1194 `mStartingData` 相关逻辑略过；它影响「用户看到的第一帧」但不改变本文 8 阶段骨架。

### 本基线已迁移 / 差异 API 清单（逐条已亲自核实）

| 旧资料写法 | 本基线实测现状 | 核实证据 |
|---|---|---|
| `ActivityStack` / `ActivityStackSupervisor` | 均不存在，改为 `Task` 与 `ActivityTaskSupervisor` | `ls` 返回 No such file；`Task.java` 行 229、`ActivityTaskSupervisor.java` 行 167 |
| `IMS.setInputWindows` / `InputMonitor.setInputWindowsLocked` | Java 侧不存在，改为 Transaction + `WindowInfosListener` | `grep -rn setInputWindows` 仅命中注释；`InputMonitor.java` 行 464、`InputDispatcher.cpp` 行 590、`SurfaceFlinger.cpp` 行 3907 |
| `SurfaceFlinger.onMessageReceived` / `INVALIDATE` / `signalLayerUpdate` | 均不存在，帧循环改为 `MessageQueue.Handler.handleMessage` | `SurfaceFlinger.cpp` 与全 SF 目录 grep 无结果；`MessageQueue.cpp` 行 51-60 |
| App 直连 `BufferQueue` dequeue/queue | 改为 `BLASTBufferQueue` | `ViewRootImpl.java` 行 680/2194/2197 |
| `ActivityTaskManager.mLaunchStartTime` | 不存在，改为 `TransitionInfoSnapshot.windowsDrawnDelayMs` | `ActivityMetricsLogger.java` 行 419/448/723 |
| `BufferQueue` 的 `onFrameAvailable` 在 SF.cpp | 实际在 `BufferQueueLayer.cpp` 行 368 | `grep -rn onFrameAvailable` 实测 |

### 厂商定制痕迹（本分支为 MTK 定制）

实测到多个 MTK 宏与定制注释，说明本基线并非纯净 AOSP，性能结论不能照搬社区数据：`CompositionEngine.cpp` 行 91-118 的 `#ifdef MTK_MIRROR_SUPPORT`（`prePresent` 钩子）、`SurfaceFlinger.cpp` 行 2630 附近的 `MTK_SF_WATCHDOG_SUPPORT` 与 `MTK_SF_HWC_VDS_SUPPORT`（虚拟显示优先处理）、`MessageQueue.cpp` 行 62 附近的 `MTK_SF_DEBUG_SUPPORT`、`ActivityRecord.java` 行 6484 附近的 `dfkj:niuz` 厂商注释、`ViewRootImpl.java` 行 954 的 `useSfChoreographer` 分支。这些只作为「本基线存在厂商扩展」的证据，不推断其行为。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF[本模块 从 startActivity 到首帧上屏]
    AMS[AMS 与 ATMS 栈决策与生命周期编排]
    WMS[WMS 窗口 SurfaceControl 与焦点]
    IMS[IMS 输入通道与 InputDispatcher]
    ZYG[Zygote 与 kernel 进程创建]
    SF[SurfaceFlinger Layer 与合成]
    HWC[HWC HAL 与 Panel]
    APP[App 进程 ViewRootImpl 与 BLASTBufferQueue]
    METRIC[ActivityMetricsLogger 与 FrameTimeline]
    SELF -->|同步 Binder 发起启动| AMS
    SELF -->|必要时请求 fork| ZYG
    SELF -->|addView 与 finishDrawing| WMS
    SELF -->|createInputChannel 与 WindowInfos| IMS
    SELF -->|缓冲与 Transaction| SF
    SF -->|validate 与 present| HWC
    AMS -->|ClientTransaction 异步| APP
    WMS -->|client 端 InputChannel 回传| APP
    APP -->|首帧像素| SF
    AMS -->|windowsDrawn 上报| METRIC
    WMS -->|显示事务| SF
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| AMS 与 ATMS | 接收 startActivity、决定 Task、编排生命周期、记录耗时 | `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java`、`ActivityStarter.java`、`ActivityTaskSupervisor.java`、`ActivityMetricsLogger.java` | 组件解析、栈复用、进程启动决策、启动指标（行 1232/648/1039/723） |
| WMS | 建窗、分配 SurfaceControl、回传 InputChannel、判定 drawn | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`、`WindowState.java`、`WindowStateAnimator.java`、`WindowSurfaceController.java` | 窗口层级、Surface 生命周期、绘制状态机（行 1480/2869/263/261） |
| IMS | 创建 InputChannel、焦点窗口信息、native 分发 | `frameworks/base/services/core/java/com/android/server/input/InputManagerService.java`、`.../wm/InputMonitor.java`、`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` | 通道管理、焦点同步、事件分发（行 784/464/590） |
| SurfaceFlinger | 接收 Transaction 与缓冲、帧循环合成、广播 WindowInfos | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`Scheduler/MessageQueue.cpp`、`BufferQueueLayer.cpp`、`CompositionEngine/` | Layer 管理、commit/composite/present（行 2630/51/368/91） |
| HWC HAL | 提供 VSync 源、协商合成策略、刷新 Panel | `frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp` | VSync 回调、validate/present（行 152/407/516） |
| Zygote 与 kernel | fork 新 App 进程、显示与输入驱动 | 方法级描述，标注「需核实」 | 进程孵化、VSync 中断、Panel 刷新 |
| App 进程 | 生命周期、View 树绘制、BLAST 缓冲生产 | `frameworks/base/core/java/android/app/ActivityThread.java`、`android/view/ViewRootImpl.java`、`android/graphics/BLASTBufferQueue.java` | onCreate/onResume、measure/layout/draw、缓冲入队（行 4864/2771/2194） |

### 7.3 逐模块业务说明

**AMS 与 ATMS（编排者）**：接收 App 的同步 Binder 请求，完成组件解析、权限校验、Task 复用决策与 `ActivityRecord` 挂载，并在必要时请求 Zygote fork。**业务边界**：它只决定「启动谁、属于哪个 Task、进程是否存在」，不创建任何窗口、不碰任何像素；生命周期通过 `ClientTransaction` 异步交给 App 自己执行（`ClientTransaction.java` 行 136）。

**WMS（窗口与可见性裁判）**：`addWindow` 一次性产出 WindowState / SurfaceControl / InputChannel，随后用 `relayoutWindow`（行 2333）分配 Surface、`finishDrawingWindow`（行 2809）收口绘制状态，`performEnableScreen`（行 3795）决定何时退出开机动画。**业务边界**：WMS 管「窗口长什么样、在哪一层、算不算 drawn」，不画像素、不合成缓冲；图层属性通过 `SurfaceControl.Transaction` 交给 SF 执行。

**IMS（输入通道与焦点）**：`createInputChannel`（行 784）产出通道对，`InputMonitor`（行 346/358/464）把焦点与窗口句柄合入 Transaction，native `InputDispatcher` 通过 `WindowInfosListener`（`InputDispatcher.cpp` 行 590）拿到窗口信息后按 token 投递事件。**业务边界**：IMS 管「事件往哪送」，不关心窗口内容，也不参与绘制或合成。

**SurfaceFlinger（合成执行者）**：`BufferQueueLayer::onFrameAvailable`（行 368）登记缓冲，`MessageQueue::Handler::handleMessage`（行 51）在 VSync 驱动下 `commit` → `composite`，`CompositionEngine::present`（行 91）选策略并调 `Output::present`（行 464），最后经 HWComposer 提交。**业务边界**：SF 管「把哪些层按什么属性合成成一帧」；同时它还是 `WindowInfosListenerInvoker`（行 3907）的广播源，把 WMS 的窗口信息转给 InputDispatcher。

**HWC HAL 与 Panel（硬件呈现者与节拍源）**：`HWComposer::onVsync`（行 152）既是 VSync 源，`getDeviceCompositionChanges`（行 407）与 `presentAndGetReleaseFences`（行 516）是提交与刷新的调用点。**业务边界**：HWC 管「硬件怎么叠、什么时候刷」，其内部实现属 HAL/驱动，不在本文推断范围。

**App 进程（内容与缓冲生产者）**：`ActivityThread.handleResumeActivity`（行 4864）触发 addView，`ViewRootImpl`（行 2322/2771）完成遍历与绘制，`BLASTBufferQueue`（行 2194）把首帧缓冲交出去。**业务边界**：App 只负责「画出自己的内容并回调 finishDrawing」，什么时候真正上屏由 WMS 与 SF 决定。

**与其它专题的衔接**：ATMS/WMS 启动与共锁见 `ams/01_launch`、`wms/01_launch`；VSync 相位与帧预算见 `sf/03_vsync_sync`；缓冲与三缓冲见 `sf/04_buffer_queue`；合成策略与 HWC 细节见 `sf/05_composition`；一帧显示全链路见 `sf/02_display_pipeline`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「ATMS 是 AMS 的一部分」——表述要精确**：本基线 `ActivityTaskManagerService` 是独立 Binder 服务，与 `ActivityManagerService` 同处 `system_server` 且共用 `mGlobalLock`（`ActivityStarter.java` 行 655）。面试里说「AMS 收到 startActivity」可以，但追到源码必须落到 `ActivityTaskManagerService.java` 行 1232。
2. **「onCreate 完就可见」——最常见的错**：见 2.9 问答二，中间还差 6 步、2 次等 VSync。
3. **「addView 是异步的」——错**：`Session.addToDisplayAsUser`（行 211）是同步 Binder，App 主线程会阻塞到 WMS 返回 `outInputChannel`。
4. **「onFrameAvailable 会立刻合成」——错**：`BufferQueueLayer.cpp` 行 368 只登记，真正合成在 `MessageQueue.cpp` 行 51，中间隔着 SF 的 VSync。
5. **「Surface 就是 SurfaceControl」——不同**：`ViewRootImpl.java` 行 678 的 `mSurfaceControl` 是图层控制句柄，行 2197 `BLASTBufferQueue.createSurface()` 产出的 `Surface` 才是缓冲生产者入口。
6. **「本基线还有 ActivityStack / setInputWindows / onMessageReceived」——全错**：详见第 6 章迁移清单，这三点是最容易被旧博客带偏的地方。
7. **「TotalTime 等于首帧绘制耗时」——不精确**：它从 `notifyActivityLaunching`（`ActivityStarter.java` 行 658）算到 `notifyWindowsDrawn`（`ActivityMetricsLogger.java` 行 723），包含栈构建、进程启动、窗口建立、两次 VSync 等待与合成，是「系统认定可见」的端到端时间。

### 8.2 调试入口（本基线可用）

```bash
# 端到端耗时与三段口径
adb shell am start -W -n 包名/Activity全名
# 栈 / 窗口 / 焦点 三件套
adb shell dumpsys activity activities
adb shell dumpsys window windows
adb shell dumpsys input
# App 绘制段与 SF 合成段
adb shell dumpsys gfxinfo 包名
adb shell dumpsys SurfaceFlinger --timestats
adb shell atrace gfx view wm sched -t 5
# 关键事件日志
adb logcat -s ActivityTaskManager ActivityManager WindowManager SurfaceFlinger
```

> 排障顺序建议：**先看 `Displayed` 与 `TotalTime` 定分段 → 再 `dumpsys` 确认窗口/焦点状态 → 最后 `atrace` 对齐时间轴**。若 `TotalTime` 大而 `dumpsys window` 里 `mDrawState` 长期停在 `DRAW_PENDING`，优先查 App 是否回调了 `finishDrawing`；若停在 `READY_TO_SHOW`，优先查 `performShowLocked`/`t.show` 与开机动画闸门（`performEnableScreen` 行 3795）。

### 8.3 版本差异速查（本基线现状）

- **Android 10→11**：`ActivityStack` 被 `Task` 取代，本基线彻底无 `ActivityStack.java`。
- **Android 12**：`BLASTBufferQueue` 成为默认缓冲路径；`FrameTimeline` 引入为掉帧统计基础（`FrameTimeline/FrameTimeline.h` 行 279）。
- **Android 12→13**：输入窗口信息从 `IMS.setInputWindows` 迁移到 `SurfaceControl.Transaction` + `WindowInfosListener`（`InputMonitor.java` 行 464、`SurfaceFlinger.cpp` 行 3907、`InputDispatcher.cpp` 行 590）。
- **Android 12→13**：SF 旧 `onMessageReceived(INVALIDATE/REFRESH)` 消息循环被 `MessageQueue::Handler::handleMessage` 的 `commit`/`composite` 直调取代（`MessageQueue.cpp` 行 51-60）。
- **厂商定制**：本分支含 `MTK_MIRROR_SUPPORT`、`MTK_SF_WATCHDOG_SUPPORT`、`MTK_SF_HWC_VDS_SUPPORT`、`MTK_SF_DEBUG_SUPPORT` 等宏，性能数据需以实测为准。

### 8.4 面试陷阱与高分回答思路

- 问「全链路」→ 先报 8 阶段 + 4 进程，再点出 3 次同步 Binder 与 2 次等 VSync，最后落到 `onWindowsDrawn` 收口，缺一不可。
- 问「为什么冷启动慢」→ 不要只答布局复杂，要按 2.9 问答三的 6 段切，并指出分叉点在 `startSpecificActivity` 行 1039。
- 问「输入为什么没反应」→ 顺着 `openInputChannel`（行 2869）→ `copyTo`（行 2879）→ `WindowInputEventReceiver`（行 1370）→ `WindowInfosListener`（行 590）四步排查，比泛泛说「焦点没设置」高一个层级。
- 问「首帧耗时字段」→ 明确本基线是 `windowsDrawnDelayMs`（行 419/448），能当场指出网传 `mLaunchStartTime` 不存在，是明显的加分项。

### 8.5 通关标准

能不看本文画出 3.1 的时序骨架；能在源码里指出 `notifyActivityLaunching`（行 658）与 `notifyWindowsDrawn`（行 723）这对计时首尾；能说清 `setInputWindows`、`ActivityStack`、`onMessageReceived` 在本基线的迁移去向；能用 `am start -W`、`dumpsys`、`atrace` 把一次冷启动切成 6 段并给出每段的证据路径——达到这四条，就算真正贯通了 AMS/WMS/IMS/SF/HWC 五大模块。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读懂八阶段链路」推进到「能压缩、能迁移、能对着面试官讲」：先用 ZPD 定位自己站在哪一格，再走费曼三轮——第 1 轮去术语讲给门外汉，第 2 轮扛住同事追问与反例，第 3 轮压缩成三句话并迁移到热启动/转场等新场景。每轮都标出「卡壳点 → 回看源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Activity 生命周期；`startActivity` 要跨进程到 system_server；`onCreate` 结束不等于用户看见界面 | 不看本文能说出「App/AMS/WMS/IMS/SF/HWC 大致谁负责什么」 | 答不出先回看 1.1、1.4 的模块关系总图与八阶段总览 |
| 最近发展区（借力可学会） | 八阶段逐段调用链；3 次同步 Binder（`startActivity`、`addView`、`relayout/finishDrawing`）；2 次等 VSync（App 绘制前、SF 合成前）；控制面/数据面两条线；阶段 8 `finishDrawingWindow` → `t.show` → `onWindowsDrawn` 的可见判定与 `windowsDrawnDelayMs` 耗时口径 | 借助 2.0 全景表、3.1 时序图与 2.9 五问，能复述一帧从点击到 `HAS_DRAWN` 经过哪些进程与阻塞点 | 先看 2.0 表与 3.1 图 → 合上文档口述八阶段 → 只卡壳处回看对应 `2.x` 源码证据 |
| 超出当前区（暂不要求） | Zygote fork 内部实现、native InputDispatcher 的 Connection/socket 管理、Scheduler 采样与 VSync 相位、HWC/驱动与 Panel 时序、FrameTimeline 精确读取命令 | 知道第 6 章已把它们标为边界/「需核实」，不要求读 native 实现或修改 | 只读到第 6 章边界说明与 8.2 调试入口；答题时明确说「属边界，不展开」 |

**先行组织者（读前 30 秒）**：把一次启动想成「下订单到出厂检验」——点图标是下订单（App 同步 Binder 进 ATMS）；调度中心排产（Task 复用/新建）；工厂开线（Zygote/进程与 `onCreate`/`onResume`）；建工位与传送带（`WMS.addWindow` 一次建出 WindowState/SurfaceControl/InputChannel）；等第一拍节拍器加工（App VSync 与 `performTraversals`）→ 送总装（BLAST 入队 → SF 帧循环）→ 等总装节拍（SF VSync → `MessageQueue.handleMessage`）→ 质检贴合格证（`finishDrawingWindow` → `t.show`）→ 记工时（`onWindowsDrawn` 与 `TotalTime`）。全流程只有 3 次「打电话等对方说完」，其余靠消息队列、VSync 与异步事务推进。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `Instrumentation.java` 行 2016 的 `ActivityTaskManager.getService().startActivityAsUser(...)`、`ActivityTaskManagerService.java` 行 1232、`ActivityStarter.java` 行 648 的 `execute` 与行 658 的 `notifyActivityLaunching`：链路起点与计时起点。
2. `WindowManagerService.java` 行 1480 的 `addWindow`、`WindowState.java` 行 2869 的 `openInputChannel` 与行 2879 的 `copyTo`：窗口三件套建立与输入通道回传。
3. `WindowManagerService.java` 行 2809 的 `finishDrawingWindow`、`WindowSurfaceController.java` 行 261 的 `t.show(mSurfaceControl)`、`ActivityRecord.java` 行 6467 的 `onWindowsDrawn`：首帧可见判定收口。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用「Binder、VSync、BLASTBufferQueue」这些词，把「点一下图标到看见画面，系统到底做了多少事」讲明白。

**我的 30 秒人话版**：
> 点图标只是向系统调度中心下了个订单。调度中心先决定这个页面放进哪个任务栈，再让手机里的「进程工厂」把应用进程开起来。应用醒来后先走生命周期，但这时还没画面；它要向窗口管家申请一个工位（窗口）、一块画布和一条对讲机（输入通道）。然后等节拍器响第一拍，开始量尺寸、排版、把内容画到画布上；画好的画布交给合成员，合成员也要等自己的节拍器响，才把这一帧交给屏幕。最后应用告诉窗口管家「我画好了」，窗口管家正式把窗口点亮，系统才记下这一步的耗时——从下订单到正式点亮，就是 `TotalTime`。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| `onCreate` 完成为什么还不算看见界面 | 2.9 问答二：`performLaunchActivity`（`ActivityThread.java` 行 3582）后还差 `onResume`、addView、等 VSync、绘制、SF 合成、`finishDrawingWindow` 共 6 步 | `onCreate` 只完成对象创建；真正可见要等 `onWindowsDrawn`（行 6467） |
| 为什么全链路只有 3 次同步阻塞 | 2.9 问答一表：`startActivityAsUser`（`Instrumentation.java` 行 2016）、`addToDisplayAsUser`（`Session.java` 行 211/215）、`relayoutWindow`/`finishDrawing`（`WMS.java` 行 2333/2809）；其余是 `scheduleTransaction` 异步、Transaction 异步、BLAST 缓冲异步、VSync 回调 | App 主线程只在三处同步等 system_server；耗时大头往往在等 VSync 与绘制 |
| 为什么有两拍 VSync | 2.6 节 `scheduleTraversals` 行 2322 等 App VSync；2.7 节 `BufferQueueLayer.onFrameAvailable` 行 368 只登记，等 SF VSync 后在 `MessageQueue.handleMessage` 行 51 合成；2.9 问答二 | 第 1 拍是 App 动手画，第 2 拍是 SF 取画合成；60Hz 下各约 16.7ms |
| 首帧耗时从哪里算到哪里 | `ActivityStarter.java` 行 658 `notifyActivityLaunching` 起，到 `ActivityMetricsLogger.java` 行 723 `notifyWindowsDrawn` 算 `windowsDrawnDelayMs`（行 419/448）；`am start -W` 打印 `TotalTime`（`ActivityManagerShellCommand.java` 行 689） | 不是网传的 `mLaunchStartTime`（本基线无此字段），是从排队到系统认定可见的端到端 |
| 输入为什么必须等通道建立 | 2.5 节：`WindowState.openInputChannel` 行 2874 建通道、行 2879 `copyTo` 回传、`ViewRootImpl.java` 行 1370 建 `WindowInputEventReceiver`；焦点经 `InputMonitor.java` 行 464 进 Transaction、`SurfaceFlinger.cpp` 行 3907 广播、`InputDispatcher.cpp` 行 590 监听 | 焦点正确但通道/广播任一环缺失，事件就到不了新页面 |

**本轮过关标准**：合上文档，能用「下订单 → 排产 → 开线 → 建工位与传送带 → 两拍节拍器 → 质检点亮 → 记工时」讲清八个阶段，并说出「3 次同步 Binder、2 次等 VSync、`onCreate` 不等于可见」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 5 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：本基线里 `ActivityStack` 还在吗？栈到底由谁管？
   - **答**：不在。`ActivityStack.java` 与 `ActivityStackSupervisor.java` 均已不存在；栈与调度职责由 `Task.java` 行 229 `class Task extends TaskFragment`、`TaskDisplayArea.java` 行 961 `getOrCreateRootTask`、`ActivityTaskSupervisor.java` 行 167 承担。
   - **源码证据**：1.1 本基线校正第 1 条；2.2 节；6 章迁移清单；Q2。
2. **追问**：输入焦点是怎么从 WMS 传到 native InputDispatcher 的？
   - **答**：不再走 `IMS.setInputWindows`（Java 侧已不存在，只剩注释）。本基线由 `InputMonitor.java` 行 464 的 `mInputTransaction.setFocusedWindow(...)` 写入 `SurfaceControl.Transaction`，行 350 `t.merge(mInputTransaction)` 合入显示事务；SF 在 `SurfaceFlinger.cpp` 行 3907 `mWindowInfosListenerInvoker->windowInfosChanged(...)` 广播，native `InputDispatcher.cpp` 行 590 `addWindowInfosListener(mWindowInfoListener)` 监听。
   - **源码证据**：2.5 节本基线核实结论；6 章迁移清单；Q5。
3. **追问**：`onFrameAvailable` 会立刻合成吗？SF 帧循环入口还是 `onMessageReceived` 吗？
   - **答**：不会。`BufferQueueLayer.cpp` 行 368 的 `onFrameAvailable` 只记 FrameTracer 时间戳、记 LayerHistory、把缓冲压入队列；真正合成在 `Scheduler/MessageQueue.cpp` 行 51 `Handler::handleMessage`：行 56 `compositor.commit`、行 60 `compositor.composite`。`onMessageReceived` 与 `INVALIDATE` 在本基线已无。
   - **源码证据**：2.7 节；Q7、Q8；6 章迁移清单。
4. **追问**：`onCreate` 完成是不是就代表用户看到界面了？中间有几次等 VSync？
   - **答**：不是。`onCreate` 结束于 `ActivityThread.performLaunchActivity`（行 3582），后面还要 `performResumeActivity`（行 4791）、`handleResumeActivity`（行 4864）走 addView、`WMS.addWindow`（行 1480）建窗、`scheduleTraversals`（行 2322）等 VSync、`performTraversals`（行 2771）绘制、SF 合成（`MessageQueue.cpp` 行 51）、HWC present（`HWComposer.cpp` 行 516）、`finishDrawingWindow`（行 2809）与 `t.show`（`WindowSurfaceController.java` 行 261）；至少 2 次等 VSync，60Hz 下最坏叠加约 33ms。
   - **源码证据**：2.9 问答二；Q3；8.1 第 2 条。
5. **追问**：`am start -W` 的 `TotalTime` 很大但 `ThisTime` 很小，说明什么？首帧卡顿怎么分段定位？
   - **答**：时间花在进程启动或前一个 Activity 的 pause，不在目标 Activity 自身绘制。定位按 2.9 问答三 6 段切：AMS 栈构建（`dumpsys activity activities`）、进程启动（`am start -W` 的 ThisTime/TotalTime 差值）、窗口创建（`dumpsys window windows`/`dumpsys input`）、绘制（`dumpsys gfxinfo 包名`/`atrace gfx view`）、合成（`dumpsys SurfaceFlinger --timestats`）、HWC present（合成策略/FrameTimeline，精确读取命令标注「需核实」）。
   - **源码证据**：Q10；2.9 问答三表；5 阶段四命令块；8.2 排障顺序。
6. **追问**：首帧可见由谁判定，`windowsDrawnDelayMs` 从哪来？
   - **答**：App 画完调 `WMS.finishDrawingWindow`（行 2809）→ `WindowStateAnimator.commitFinishDrawingLocked`（行 263）推进到 `READY_TO_SHOW` → `WindowState.performShowLocked`（行 4745）→ `WindowSurfaceController.showRobustly`（行 251）中行 261 `t.show(mSurfaceControl)` → `ActivityRecord.onWindowsDrawn`（行 6467）→ `ActivityMetricsLogger.notifyWindowsDrawn`（行 723）算 `calculateDelay`，结果落 `TransitionInfoSnapshot.windowsDrawnDelayMs`（行 419/448）；起点是 `ActivityStarter.java` 行 658。
   - **源码证据**：2.8 节；Q9；1.1 本基线校正第 5 条。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`onCreate` 完就可见」→ 错。后面还差 6 步、2 次等 VSync，`onWindowsDrawn`（`ActivityRecord.java` 行 6467）才被系统认定为可见（2.9 问答二、Q3、8.1）。
- **反例 2**：「`addView` 是异步的」→ 错。`Session.addToDisplayAsUser`（行 211）是同步 Binder，App 主线程会阻塞到 WMS 返回 `outInputChannel`（8.1 第 3 条、2.4 节）。
- **反例 3**：「本基线还有 `ActivityStack`、`setInputWindows`、`onMessageReceived`」→ 全错。第 6 章迁移清单逐条实测：`ActivityStack` 不存在、`setInputWindows` 仅命中注释、`onMessageReceived`/`INVALIDATE` 已无。
- **反例 4**：「`onFrameAvailable` 会立刻合成」或「只等一次 VSync」→ 错。`BufferQueueLayer.cpp` 行 368 只登记，真正合成在 `MessageQueue.cpp` 行 51，中间隔着 SF VSync；全链路 2 次等 VSync（2.7 节、3.1 图、8.1 第 4 条）。
- **反例 5**：「`TotalTime` 等于首帧绘制耗时」→ 不精确。它从 `notifyActivityLaunching`（行 658）算到 `notifyWindowsDrawn`（行 723），包含栈构建、进程启动、窗口建立、两次 VSync 等待与合成，是端到端时间（8.1 第 7 条、Q9）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「AMS 启动 Activity、WMS 画窗口」，说不出 8 阶段与 3 次同步 Binder → 回看 1.4、2.0、2.9 问答一。
2. 把「`onCreate` 完成」「`draw` 完成」「`t.show`」混成一个时刻 → 回看 2.9 问答二、2.8 节、Q3。
3. 说不出本基线三处迁移（`ActivityStack`→`Task`、`setInputWindows`→Transaction + `WindowInfosListener`、`onMessageReceived`→`MessageQueue.handleMessage`）→ 回看第 6 章迁移清单与 Q2/Q5/Q8。
4. 说不出 `TotalTime` 起点 `notifyActivityLaunching` 行 658 与终点 `notifyWindowsDrawn` 行 723 → 回看 2.1、2.8、Q9。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一八阶段框架迁移到热启动、带转场动画的启动等场景。

**三句话压缩版**：
1. **是什么**：从 `startActivity` 到首帧上屏是横跨 App 进程、system_server（AMS/ATMS、WMS、IMS）、surfaceflinger、HWC HAL 与内核显示驱动的 8 阶段链路，只有 3 处同步 Binder、2 次等 VSync。
2. **怎么走**：`Activity.startActivity` 行 5912 → `Instrumentation.execStartActivity` 行 1984/2016 同步 Binder → `ActivityTaskManagerService.startActivityAsUser` 行 1232 → `ActivityStarter.execute` 行 648/658 记录起点并建 Task → `ActivityTaskSupervisor.startSpecificActivity` 行 1039 拉进程 → `ActivityThread.handleResumeActivity` 行 4864 → `WindowManagerGlobal.addView` 行 304 → `WMS.addWindow` 行 1480 建三件套 → `openInputChannel` 行 2869/2879 回传通道、焦点经 `InputMonitor` 行 464 → `scheduleTraversals` 行 2322 → `performTraversals` 行 2771 → `BLASTBufferQueue` 行 2194 → `BufferQueueLayer.onFrameAvailable` 行 368 → `MessageQueue.handleMessage` 行 51 → `HWComposer.presentAndGetReleaseFences` 行 516 → `finishDrawingWindow` 行 2809 → `t.show` 行 261 → `onWindowsDrawn` 行 6467。
3. **为什么/边界**：`onCreate` 不等于可见，系统以 `HAS_DRAWN` 与 `t.show` 收口，耗时字段是本基线的 `windowsDrawnDelayMs`（行 419/448）而非网传的 `mLaunchStartTime`；Zygote/InputDispatcher native/Scheduler 相位/HWC 与 FrameTimeline 精确命令属边界，按第 6 章标注「需核实」，不猜测。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部画 4 个进程方框：App、system_server（AMS/ATMS + WMS + IMS）、surfaceflinger、HWC/内核。
- 从左到右画 8 个阶段编号：① `startActivity` 行 5912/2016 同步 Binder ② `execute` 行 648/658 与 Task 复用 ③ `handleResumeActivity` 行 4864 与 `onCreate`/`onResume` ④ `addWindow` 行 1480 建 WindowState/SurfaceControl/InputChannel ⑤ `openInputChannel` 行 2869/2879 + `InputMonitor` 行 464 + `InputDispatcher` 行 590 ⑥ `scheduleTraversals` 行 2322 等 App VSync + `performTraversals` 行 2771 + BLAST 行 2194 ⑦ `onFrameAvailable` 行 368 等 SF VSync + `handleMessage` 行 51 + HWC 行 516 ⑧ `finishDrawingWindow` 行 2809 + `t.show` 行 261 + `onWindowsDrawn` 行 6467。
- 在 ①④⑧ 处标「同步 Binder」（⑧含 `relayoutWindow` 行 2333），在 ⑥⑦ 处标「等 VSync」；画两条线：控制面（Binder/Transaction）与数据面（BLAST 缓冲），在 SF `composite` 行 2630 汇合。
- 右侧写耗时首尾：`notifyActivityLaunching` 行 658 → `notifyWindowsDrawn` 行 723 → `windowsDrawnDelayMs` 行 419/448；底部写 `am start -W` 行 689/691 的 ThisTime/TotalTime/WaitTime。

**迁移题（换场景仍用同一框架）**：
- 问题：同一个 App 第二次启动（热启动）明显更快，请用本文八阶段框架说明热启动在哪些阶段跳过或简化。
- 参考思路：按 2.9 问答五的分叉表：阶段 2 栈决策可能复用已有 Task，仅 `moveToFront`（`ActivityStarter.java` 行 1864/1869、`TaskDisplayArea.java` 行 969）；阶段 3 进程已存在，`ActivityTaskSupervisor.startSpecificActivity` 行 1039 的 `wpc.hasThread()` 为真，跳过 Zygote fork 与 `ActivityThread.main`（行 7895），生命周期通常只走 `onRestart`→`onStart`→`onResume`；阶段 4 窗口可能未销毁，只走 `relayoutWindow`（行 2333）与 show；阶段 6/7 若 Surface 未丢，可能只重放上一帧（`ViewRootImpl.java` 行 2177 `updateBlastSurfaceIfNeeded`）。优化重点：热启动保活进程 + 保活 Surface，冷启动缩短 fork/Application 与首帧绘制。
- **参考思路的正确性提示**：分叉点行号来自 2.9 问答五与 2.3/2.4/2.6；热启动具体是否重画取决于现场窗口/Surface 状态，答题时以 `dumpsys activity activities`、`am start -W` 与 `dumpsys window windows` 的实际输出为准。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出 3.1 的八阶段时序骨架，标出 3 次同步 Binder 与 2 次等 VSync，并写出每阶段一个实测方法行号（如 `Instrumentation.java` 行 2016、`WMS.java` 行 1480、`MessageQueue.cpp` 行 51）。
2. 解释 `onCreate` 完成与 `onWindowsDrawn`（行 6467）之间差的 6 步，以及 `windowsDrawnDelayMs`（行 419/448）的计时首尾。
3. 说出本基线三处迁移（`ActivityStack`→`Task`、`setInputWindows`→Transaction + `WindowInfosListener`、`onMessageReceived`→`MessageQueue.handleMessage`），并解释 `TotalTime` 大而 `ThisTime` 小说明什么。

**回到原文补课路径**：
- 总体框架与八阶段：回看 1.1、1.4、2.0、第 3 章 3.1。
- 阶段 1-3（启动与生命周期）：回看 2.1、2.2、2.3、2.9 问答五。
- 阶段 4-5（窗口与输入）：回看 2.4、2.5、Q4、Q5。
- 阶段 6-7（绘制与合成）：回看 2.6、2.7、Q6、Q7、Q8。
- 阶段 8 与耗时口径：回看 2.8、Q9、Q10、4 章末尾。
- 迁移清单与边界：回看第 6 章迁移清单、8.1 易错点、8.2 调试入口、8.4 面试陷阱。
