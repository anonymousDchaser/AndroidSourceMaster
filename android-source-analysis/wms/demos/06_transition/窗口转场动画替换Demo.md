# WMS Demo 06：窗口转场动画替换（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/06` ｜ 动画与渲染基础：`wms/08`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK + 厂商车机定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\AppTransition.java`、`AppTransitionController.java`、`SurfaceAnimationRunner.java`、`TransitionController.java`、`Transition.java`、`RemoteAnimationController.java`、`源码根目录\frameworks\base\libs\WindowManager\Shell\src\com\android\wm\shell\transition\Transitions.java`、`DefaultTransitionHandler.java`、`源码根目录\frameworks\base\core\java\android\view\RemoteAnimationAdapter.java`、`源码根目录\frameworks\base\core\java\android\window\TransitionInfo.java`
> 一句话摘要：**本基线 Shell Transitions 代码齐全但默认关闭**（`persist.wm.debug.shell_transit` 默认 false），运行期走旧的 `AppTransition` 链路；因此「车机改纯淡入」的最小改动是拦 `AppTransition.loadAnimation`，而 Shell 版方案要等开关打开后才有意义——两套管线必须分别讲，不能混着改。

---

## 一、场景与需求

### 1.1 手机视角

手机的转场是「体验的一部分」：启动缩放、返回下沉、共享元素。定制诉求通常是「统一风格、可调时长、演示模式慢放」。

### 1.2 车机 / DVR 视角

车机正相反，要的是**快、稳、无花哨**：

- 倒车影像切入必须「瞬间出图」，原生 336ms 的默认时长老老实实等完，驾驶员已经在看后视镜了；
- 第三方 App 自带的缩放/滑动动画在驾驶场景会分散注意力，需要系统侧统一成淡入；
- 仪表屏不能有转场动画，任何「缩放」都会让指针类 UI 看起来抖动；
- DVR 预览切换要可预测，不能因为 App 指定了自定义动画而变慢。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 倒车迟滞 | 切影像要等 300ms 以上 | 走默认 `activityOpenEnterAnimation`，时长不可控 |
| 风格割裂 | 不同 App 动画完全不同 | App 自定义 style 优先于系统默认 |
| 系统改不动 | 改了 anim 资源还有 App 用旧动画 | App 显式 style 覆盖资源 |
| 远程动画劫持 | 某 App 自己画转场，系统设置无效 | `overridePendingAppTransitionRemote` 优先 |
| 改错管线 | 改了 `AppTransition` 但设备开了 Shell 转场 | 两套管线，改的那套没在跑 |
| 关动画后黑屏 | 直接返回 null 导致窗口等待超时 | 动画是转场完成的信号源 |
| 时长设了没用 | 只改了资源没改 leash 动画 | 时长在 `SurfaceAnimationRunner` 另算 |

### 1.4 可量化验收指标

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 冷启动转场时长 | P95 ≤ 150ms | 录屏逐帧，首帧到稳定帧 |
| 动画类型统一率 | 100% | 20 个第三方 App 连续启动，帧序列一致 |
| 远程动画被接管率 | 100% | 带 `ANIM_REMOTE_ANIMATION` 的启动也走系统淡入 |
| 转场期间掉帧 | 0 帧 | `dumpsys SurfaceFlinger --frametimeline` |
| 黑帧/白闪 | 0 次 | 录屏逐帧检查 |
| 时长可配范围 | 0 到 500ms | 属性修改后立即生效 |
| 无动画模式可用 | 是 | 属性置 0ms 后无残留画面 |

### 1.5 一句话结论

**转场定制的第一步不是「写动画」，而是「确认哪套管线在跑」**。A13 同时存在 `AppTransition` 与 Shell `Transitions`，改错一套，所有调参都等于零。

---

## 二、AOSP 原生实现全景

### 2.1 两套管线

```mermaid
graph TD
    APP[应用 startActivity] --> ATMS[ActivityTaskManagerService]
    ATMS --> DC[DisplayContent]
    DC --> OLD[AppTransition 旧管线]
    DC --> TC[TransitionController Shell 管线]
    OLD --> ATC[AppTransitionController]
    ATC --> WC[WindowContainer.applyAnimation]
    WC --> SAR[SurfaceAnimationRunner]
    TC --> TR[Transition 对象]
    TR --> PLAYER[ITransitionPlayer.onTransitionReady]
    PLAYER --> SHELL[Shell Transitions]
    SHELL --> DTH[DefaultTransitionHandler]
    DTH --> SAR
```

两条线最终都落到 Surface 动画执行器，但触发点、动画来源、时长来源完全不同：旧管线在 `AppTransitionController.handleAppTransitionReady`（行 182）由 `AppTransition.loadAnimation`（行 643）取动画；Shell 管线在 `TransitionController.createTransition`（行 122）建 `Transition`，由 `DefaultTransitionHandler.loadAnimation`（行 670）取动画；两者最后都走 `SurfaceAnimationRunner`。

### 2.2 本基线到底跑哪套（结论先行）

| 判定项 | 源码证据 | 实测结论 |
|---|---|---|
| Shell 类是否存在 | `Transitions.java` 行 71 `public class Transitions` | 存在 |
| Shell 默认开关 | `Transitions.java` 行 75-76，`SystemProperties.getBoolean("persist.wm.debug.shell_transit", false)` | **默认 false** |
| WMS 侧同名判定 | `WindowManagerService.java` 行 421 常量、行 426-427 `sEnableShellTransitions` | 同样默认 false |
| 运行期是否启用 | `TransitionController.java` 行 184-186 `return mTransitionPlayer != null` | 只有注册了 player 才算启用 |
| 旧管线是否创建 | `DisplayContent.java` 行 1058、1061 无条件 `new AppTransition` 与 `new AppTransitionController` | 默认走旧管线 |

**结论：本基线（Android 13 / TP1A，MTK + 厂商）默认运行旧 `AppTransition`；Shell Transitions 只是「代码在、开关关」。** 因此本篇的落地补丁以旧链路为主，Shell 补丁作为开关打开后的配套，二者用同一份属性，避免切换基线时再改一轮。

补充：`TransitionController.createTransition` 在行 133-135 有 `if (mTransitionPlayer == null) throw new IllegalStateException("Shell Transitions not enabled")`，说明「没注册 player 就绝不可能走 Shell」，这也解释了为什么只改 Shell 代码在本基线看不到任何效果。

### 2.3 旧链路的动画入口

```java
// frameworks/base/services/core/java/com/android/server/wm/AppTransition.java 行 643-672
    Animation loadAnimation(LayoutParams lp, int transit, boolean enter, int uiMode,
            int orientation, Rect frame, Rect displayFrame, Rect insets,
            @Nullable Rect surfaceInsets, @Nullable Rect stableInsets, boolean isVoiceInteraction,
            boolean freeform, WindowContainer container) {

        if (mNextAppTransitionOverrideRequested
                && (container.canCustomizeAppTransition() || mOverrideTaskTransition)) {
            mNextAppTransitionType = NEXT_TRANSIT_TYPE_CUSTOM;
        }

        Animation a;
        if (isKeyguardGoingAwayTransitOld(transit) && enter) {
            a = mTransitionAnimation.loadKeyguardExitAnimation(mNextAppTransitionFlags,
                    transit == TRANSIT_OLD_KEYGUARD_GOING_AWAY_ON_WALLPAPER);
        } else if (transit == TRANSIT_OLD_KEYGUARD_OCCLUDE) {
            a = null;
        } else if (transit == TRANSIT_OLD_KEYGUARD_UNOCCLUDE && !enter) {
            a = mTransitionAnimation.loadKeyguardUnoccludeAnimation();
        } else if (transit == TRANSIT_OLD_CRASHING_ACTIVITY_CLOSE) {
            a = null;
        // ... keyguard 与 voice 分支省略，均为系统强控制场景
```

逐段讲：

- **`mNextAppTransitionOverrideRequested` 在最前面**（行 649-652），它把 `mNextAppTransitionType` 改成 `NEXT_TRANSIT_TYPE_CUSTOM`。这意味着 **App 通过 `overridePendingTransition` 指定的动画优先级高于后面的默认分支**，也是「改资源无效」的原因之一。
- **keyguard / voice / relaunch 分支在自定义之前**，这些是系统强控制场景，定制时不要拦。
- **真正的默认分支在后面**（`NEXT_TRANSIT_TYPE_CUSTOM`、`ANIM_CUSTOM`、`ANIM_FROM_STYLE`、最后按 `transit` 走 `loadAnimationAttr`），本 Demo 的 hook 放在方法最前面，用属性决定是否直接返回淡入，避开所有分支。
- **返回 null 不等于「无动画」**。`AppTransitionController` 之后仍要走 `applyAnimations`，null 会让该容器没有动画适配器，转场完成信号可能延迟到超时，表现为「黑一下再出现」。

### 2.4 动画如何落到 Surface

```java
// frameworks/base/services/core/java/com/android/server/wm/AppTransitionController.java 行 834-853
    private void applyAnimations(ArraySet<WindowContainer> wcs, ArraySet<ActivityRecord> apps,
            @TransitionOldType int transit, boolean visible, LayoutParams animLp,
            boolean voiceInteraction) {
        final int wcsCount = wcs.size();
        for (int i = 0; i < wcsCount; i++) {
            final WindowContainer wc = wcs.valueAt(i);
            // 动画目标可能被提升到更高层级，需要逐个通知后代 ActivityRecord
            final ArrayList<ActivityRecord> transitioningDescendants = new ArrayList<>();
            for (int j = 0; j < apps.size(); ++j) {
                final ActivityRecord app = apps.valueAt(j);
                if (app.isDescendantOf(wc)) {
                    transitioningDescendants.add(app);
                }
            }
            wc.applyAnimation(animLp, transit, visible, voiceInteraction, transitioningDescendants);
        }
    }
```

这段是「按容器批量套动画」：对每个需要动画的 `WindowContainer`，把它的后代 Activity 收集起来，调 `applyAnimation`。

- **动画单位是 WindowContainer，不是 Activity**。所以同一个 Task 里的多个 Activity 只会动一次，不会叠加。
- **`transitioningDescendants` 用于回调**。动画结束后要逐个通知 ActivityRecord，否则会出现「动画完了但 Activity 认为还在转场」。
- **`applyAnimation` 最终走 `applyAnimationUnchecked`（`WindowContainer.java` 行 2997）**，里面构造 `AnimationAdapter` 并交给 `SurfaceAnimator`。

时长在这里不是最终值，真正落地在：

```java
// frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimationRunner.java 行 265-274
    private void startAnimationLocked(RunningAnimation a) {
        final ValueAnimator anim = mAnimatorFactory.makeAnimator();

        // Animation length is already expected to be scaled.
        anim.overrideDurationScale(1.0f);
        anim.setDuration(a.mAnimSpec.getDuration());
        anim.addUpdateListener(animation -> {
            synchronized (mCancelLock) {
                if (!a.mCancelled) {
                    final long duration = anim.getDuration();
```

`overrideDurationScale(1.0f)` 是「动画缩放已在外部算过」的标记，`mAnimSpec.getDuration()` 是最终毫秒数。**改这里能统一所有 leash 动画的时长，但改不了 `Animation` 自身的插值曲线**，所以「纯淡入」仍要在 `loadAnimation` 里换动画对象。

### 2.5 旧链路的远程动画

- 应用侧入口是 `ActivityOptions.makeRemoteAnimation`（`ActivityOptions.java` 行 1105-1111），它把 `RemoteAnimationAdapter` 塞进 Bundle 并设 `mAnimationType = ANIM_REMOTE_ANIMATION`。
- 服务端在 `AppTransitionController` 行 694-695 取 `mDisplayContent.mAppTransition.getRemoteAnimationController()`；一旦非空，动画由 App 的 runner 驱动（`RemoteAnimationController` 行 163 调 `onAnimationStart`）。
- **`RemoteAnimationRunner` 在本基线不是独立类**。全量 grep `class RemoteAnimationRunner` 无结果；实际是 AIDL 接口 `IRemoteAnimationRunner.aidl`，由 `RemoteAnimationAdapter` 持有（`RemoteAnimationAdapter.java` 行 51、53、74-81、103-104）。网上说的「继承 RemoteAnimationRunner」在本基线不成立，只能实现 `IRemoteAnimationRunner.Stub` 或使用 Shell 的 `RemoteTransition`。

### 2.6 Shell 链路的创建与播放

```java
// frameworks/base/services/core/java/com/android/server/wm/TransitionController.java 行 122-152
    @NonNull
    Transition createTransition(int type) {
        return createTransition(type, 0 /* flags */);
    }

    @NonNull
    private Transition createTransition(@WindowManager.TransitionType int type,
            @WindowManager.TransitionFlags int flags) {
        if (mTransitionPlayer == null) {
            throw new IllegalStateException("Shell Transitions not enabled");
        }
        if (mCollectingTransition != null) {
            throw new IllegalStateException("Simultaneous transition collection not supported"
                    + " yet. Use {@link #createPendingTransition} for explicit queueing.");
        }
        Transition transit = new Transition(type, flags, this, mAtm.mWindowManager.mSyncEngine);
        moveToCollecting(transit);
        return transit;
    }

    /** Starts Collecting */
    void moveToCollecting(@NonNull Transition transition) {
        mCollectingTransition = transition;
        // 变更类转场响应时间要求更短，超时值不同
        final long timeoutMs =
                transition.mType == TRANSIT_CHANGE ? CHANGE_TIMEOUT_MS : DEFAULT_TIMEOUT_MS;
        mCollectingTransition.startCollecting(timeoutMs);
        dispatchLegacyAppTransitionPending();
    }
```

三个要点：

- **`mTransitionPlayer == null` 直接抛异常**（行 133-135）。这行是「Shell 没启用」的硬证据，也是定制时最容易踩的坑。
- **同一时刻只允许一个 collecting transition**（行 136-139）。所以「启动 + 旋转」「启动 + 分屏」会被合并或排队，不能并发。
- **超时按类型区分**：`TRANSIT_CHANGE` 用 `CHANGE_TIMEOUT_MS`，其余用 `DEFAULT_TIMEOUT_MS`（行 151-152）。改时长不能超过这个上限，否则转场会被强制结束。

就绪后由 `Transition` 回调 player：

```java
// frameworks/base/services/core/java/com/android/server/wm/Transition.java 行 760-762
                ProtoLog.v(ProtoLogGroup.WM_DEBUG_WINDOW_TRANSITIONS,
                        "Calling onTransitionReady: %s", info);
                mController.getTransitionPlayer().onTransitionReady(
```

Shell 侧接收：

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/Transitions.java 行 363-395
    void onTransitionReady(@NonNull IBinder transitionToken, @NonNull TransitionInfo info,
            @NonNull SurfaceControl.Transaction t, @NonNull SurfaceControl.Transaction finishT) {
        ProtoLog.v(ShellProtoLogGroup.WM_SHELL_TRANSITIONS, "onTransitionReady %s: %s",
                transitionToken, info);
        final int activeIdx = findActiveTransition(transitionToken);
        if (activeIdx < 0) {
            throw new IllegalStateException("Got transitionReady for non-active transition "
                    + transitionToken + ". expecting one of "
                    + Arrays.toString(mActiveTransitions.stream().map(
                            activeTransition -> activeTransition.mToken).toArray()));
        }
        if (!info.getRootLeash().isValid()) {
            // Invalid root-leash implies that the transition is empty/no-op, so just do
            // housekeeping and return.
            ProtoLog.v(ShellProtoLogGroup.WM_SHELL_TRANSITIONS, "Invalid root leash (%s): %s",
                    transitionToken, info);
            t.apply();
            onAbort(transitionToken);
            return;
        }

        // ... 省略「仅 2 个 change 且为启动窗口转移」的直接结束分支
        final ActiveTransition active = mActiveTransitions.get(activeIdx);
        active.mInfo = info;
        active.mStartT = t;
```

- **无效 root leash 直接 abort**（行 374-381），这是「转场空跑」的最常见原因；
- **starting window 转移的特例直接结束**（行 386-407），不进入动画；
- 之后 `playTransition` 选 handler，`startAnimation` 调 `handler.startAnimation`（行 438-441）。

### 2.7 Shell 的默认动画

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/DefaultTransitionHandler.java 行 670-704
    @Nullable
    private Animation loadAnimation(TransitionInfo info, TransitionInfo.Change change,
            int wallpaperTransit) {
        Animation a = null;

        final int type = info.getType();
        final int flags = info.getFlags();
        final int changeMode = change.getMode();
        final int changeFlags = change.getFlags();
        final boolean isOpeningType = Transitions.isOpeningType(type);
        final boolean enter = Transitions.isOpeningType(changeMode);
        final boolean isTask = change.getTaskInfo() != null;
        final TransitionInfo.AnimationOptions options = info.getAnimationOptions();
        final int overrideType = options != null ? options.getType() : ANIM_NONE;
        final boolean canCustomContainer = isTask ? !sDisableCustomTaskAnimationProperty : true;
        final Rect endBounds = Transitions.isClosingType(changeMode)
                ? mRotator.getEndBoundsInStartRotation(change)
                : change.getEndAbsBounds();

        if (info.isKeyguardGoingAway()) {
            a = mTransitionAnimation.loadKeyguardExitAnimation(flags,
                    (changeFlags & FLAG_SHOW_WALLPAPER) != 0);
        } else if (type == TRANSIT_KEYGUARD_UNOCCLUDE) {
            a = mTransitionAnimation.loadKeyguardUnoccludeAnimation();
        } else if ((changeFlags & FLAG_IS_VOICE_INTERACTION) != 0) {
            // ... 语音交互分支省略
        } else if (changeMode == TRANSIT_CHANGE) {
            // In the absence of a specific adapter, we just want to keep everything stationary.
            a = new AlphaAnimation(1.f, 1.f);
            a.setDuration(TransitionAnimation.DEFAULT_APP_TRANSITION_DURATION);
        } else if (type == TRANSIT_RELAUNCH) {
            a = mTransitionAnimation.createRelaunchAnimation(endBounds, mInsets, endBounds);
        } else if (overrideType == ANIM_CUSTOM
                && (canCustomContainer || options.getOverrideTaskTransition())) {
            a = mTransitionAnimation.loadAnimationRes(options.getPackageName(), enter
                    ? options.getEnterResId() : options.getExitResId());
```

要点：

- **`TransitionInfo` 的 `type` 描述「整场转场」，`change.getMode()` 描述「单个容器的方向」**。判断「进入」要用 `Transitions.isOpeningType(changeMode)`，不是 `type`。
- **`TRANSIT_CHANGE` 用 `AlphaAnimation(1,1)`**（行 701-703），即「静止不动」，这不是无动画，而是「保持不动 336ms」。
- **`ANIM_CUSTOM` 仍然优先**（行 705-708）。所以 Shell 下想统一风格，也要在方法最前面拦。
- 最后按 `animAttr` 走 `loadDefaultAnimationAttr`（行 786-790），资源仍来自 framework。

### 2.8 TransitionInfo 的类型与标志

`TransitionInfo.java` 行 66-73 定义六种 type：`TRANSIT_NONE`、`TRANSIT_OPEN`、`TRANSIT_CLOSE`、`TRANSIT_TO_FRONT`、`TRANSIT_TO_BACK`、`TRANSIT_CHANGE`；标志位在行 78-91：`FLAG_NONE`、`FLAG_SHOW_WALLPAPER`、`FLAG_IS_WALLPAPER`、`FLAG_TRANSLUCENT`、`FLAG_STARTING_WINDOW_TRANSFER_RECIPIENT`。

这些标志决定动画分支：`FLAG_TRANSLUCENT` 决定走 activity 还是 task 的动画属性；`FLAG_SHOW_WALLPAPER` 换壁纸专用动画；`FLAG_IS_WALLPAPER` 表示该 change 本身就是壁纸；`FLAG_STARTING_WINDOW_TRANSFER_RECIPIENT` 接收启动窗口，通常不单独做动画。

### 2.9 两套远程动画接口的差别

- 旧 `RemoteAnimationAdapter`（行 51）+ `IRemoteAnimationRunner.aidl`：`onAnimationStart` 给 `RemoteAnimationTarget` 数组，经 `ActivityOptions.makeRemoteAnimation`（行 1105）注册，作用域是一次启动，本基线可用。
- Shell `RemoteTransition`（行 33）：`ITransitionPlayer` 给 `TransitionInfo`，经 `Transitions.registerRemote`（行 763-768）按 filter 长期接管，本基线不可用（Shell 默认关）。

**关键差异**：`RemoteAnimationTarget` 是「每个窗口一个 target，自己算位置」，`TransitionInfo` 是「整场转场的快照，含 change 列表与 leash」；后者适合做「统一转场」，前者适合「单个 App 自定义」。

### 2.10 Shell 转场时序（开关打开后）

```mermaid
sequenceDiagram
    participant APP as 应用
    participant ATMS as ActivityTaskManagerService
    participant TC as TransitionController
    participant TR as Transition
    participant SH as Shell Transitions
    participant DTH as DefaultTransitionHandler
    participant SF as SurfaceFlinger

    APP->>ATMS: startActivity
    ATMS->>TC: createTransition OPEN
    TC->>TR: startCollecting 收集参与者
    ATMS->>TR: setReady
    TR->>SH: ITransitionPlayer.onTransitionReady
    SH->>SH: 选 handler 合并同 token
    SH->>DTH: startAnimation
    DTH->>DTH: loadAnimation 逐 change
    DTH->>SF: 提交 leash 动画事务
    SF-->>APP: 动画结束回调
```

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 统一替换默认动画 | `AppTransition.java` 行 643 | 一处拦截覆盖所有默认分支 |
| 统一改 leash 时长 | `SurfaceAnimationRunner.java` 行 270 | 影响所有 Surface 动画 |
| 接管 App 自定义动画 | `AppTransition.java` 行 649-652 之前插入 | 必须在最前面 |
| Shell 侧统一动画 | `DefaultTransitionHandler.java` 行 670 | 开关打开后生效 |

### 3.2 做不到的，以及为什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 不改代码就让所有 App 无动画 | `AppTransition.java` 行 649 | App 自定义 style 优先 |
| 用 Shell 补丁影响本基线 | `TransitionController.java` 行 133-135 | player 未注册，走不到 |
| 无动画且不黑帧 | `AppTransitionController.java` 行 834 | 动画是完成信号，返回 null 会等超时 |
| 单改资源覆盖 App 动画 | `AppTransition.java` 行 651 | `NEXT_TRANSIT_TYPE_CUSTOM` 优先 |
| 转场时长无限拉长 | `TransitionController.java` 行 151-152 | 有 `DEFAULT_TIMEOUT_MS` 上限 |

### 3.3 为什么边界在这里

转场是「**窗口可见性变更的同步协议**」，不是纯视觉装饰：SystemUI 要等它结束才收启动窗口，Input 要等它结束才切焦点，Activity 要等它结束才上报 `fullyDrawn`。所以：

- 不能简单「返回 null 就不动」，否则协议没有完成信号；
- 不能无上限拉长，否则会触发超时并 abort；
- 不能让 App 完全接管，否则系统无法保证一致性。

定制的正确姿势是「**换动画内容，不换协议**」：仍然返回一个有时长的 `Animation`，只是把内容换成淡入。

---

## 四、定制方案设计与选型

### 4.1 单点方案对比

| 方案 | 做法 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A 资源 overlay | 替换 `activity_open_enter.xml` | 零 Java 改动，可编译期开关 | App 自定义 style 不受控 | 快速验证 |
| B 旧链路 hook | 拦 `AppTransition.loadAnimation` | 覆盖全部默认分支，可属性开关 | 只管旧管线 | 本基线首选 |
| C Shell hook | 拦 `DefaultTransitionHandler.loadAnimation` | 未来基线可用 | 本基线不生效 | 升级后 |
| D 远程接管 | `RemoteTransition` / `RemoteAnimationAdapter` | 可做复杂动效 | 需要权限，App 主导 | SystemUI 级定制 |

### 4.2 实施组合对比

| 组合 | 旧链路 | Shell | 远程动画 | 改动量 | 适用 |
|---|---|---|---|---|---|
| 只 B | 覆盖 | 不覆盖 | 不覆盖 | 小 | 本基线 |
| B + C | 覆盖 | 覆盖 | 不覆盖 | 中 | 双基线共用代码 |
| B + C + D | 覆盖 | 覆盖 | 覆盖 | 大 | 需要接管 SystemUI |

**选 B + C**：同一份属性与策略类，B 在当前基线生效，C 为后续升级预留；A 只作为快速验证，D 默认不开启（避免与 App 冲突）。

```mermaid
graph TD
    PROP[属性 persist.sys.wms.demo.transition] --> POLICY[TransitionPolicy]
    POLICY --> OLD[AppTransition.loadAnimation 前置拦截]
    POLICY --> DUR[SurfaceAnimationRunner 时长覆盖]
    POLICY --> SHELL[DefaultTransitionHandler.loadAnimation 前置拦截]
    POLICY --> RES[资源 overlay 可选]
    OLD --> RESULT[统一淡入 时长可控]
    SHELL --> RESULT
    DUR --> RESULT
```

影响面：

- **启动体验**：所有默认动画变淡入，品牌动效丢失；用属性按 SKU 关闭。
- **时长**：统一覆盖后过长会被转场超时 abort；硬上限 500ms。
- **App 自定义**：默认分支被覆盖，少数依赖动效表达层级的 App 会「变平」；保留 relaunch/keyguard。
- **远程动画**：旧链路可被接管，默认关闭；开启后需回归 SystemUI。
- **性能**：纯 alpha 比缩放更省 GPU，无额外过度绘制。

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.wms.demo.transition` | 0 | 0 关闭；1 纯淡入；2 无动画（0ms）；3 自定义时长淡入 |
| `persist.sys.wms.demo.transition.duration` | 120 | 淡入时长毫秒，0 表示用动画自身时长 |
| `persist.sys.wms.demo.transition.remote` | 0 | 是否接管远程动画 |

### 5.2 策略类 TransitionPolicy

放到 `frameworks/base/services/core/java/com/android/server/wm/TransitionPolicy.java`。

```java
/*
 * 车机转场策略：统一淡入 + 时长覆盖。
 * 只读属性；可能被 SurfaceAnimationRunner 在动画线程调用，禁止 IO。
 */
package com.android.server.wm;

import android.os.SystemProperties;

final class TransitionPolicy {
    static final int MODE_OFF = 0;
    static final int MODE_FADE = 1;
    static final int MODE_NONE = 2;
    static final int MODE_FADE_CUSTOM = 3;

    private TransitionPolicy() {}

    static int mode() {
        return SystemProperties.getInt("persist.sys.wms.demo.transition", MODE_OFF);
    }

    static boolean enabled() {
        return mode() != MODE_OFF;
    }

    /** 0 表示不覆盖，沿用动画自身时长。 */
    static long durationMs(long fallback) {
        if (mode() != MODE_FADE && mode() != MODE_FADE_CUSTOM && mode() != MODE_NONE) {
            return fallback;
        }
        if (mode() == MODE_NONE) {
            return 0;
        }
        final int ms = SystemProperties.getInt("persist.sys.wms.demo.transition.duration", 120);
        if (ms <= 0) {
            return fallback;
        }
        // 硬上限 500ms，避免超过转场超时
        return Math.min(500, ms);
    }

    static boolean takeOverRemote() {
        return enabled()
                && SystemProperties.getBoolean("persist.sys.wms.demo.transition.remote", false);
    }
}
```

### 5.3 旧链路补丁：纯淡入

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/AppTransition.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/AppTransition.java
@@ 行 643 loadAnimation 方法开头
     Animation loadAnimation(LayoutParams lp, int transit, boolean enter, int uiMode,
             int orientation, Rect frame, Rect displayFrame, Rect insets,
             @Nullable Rect surfaceInsets, @Nullable Rect stableInsets, boolean isVoiceInteraction,
             boolean freeform, WindowContainer container) {
+        // 厂商定制：统一淡入。必须在 mNextAppTransitionOverrideRequested 之前，
+        // 否则 App 自定义 style 会把这里覆盖掉。
+        // 仍然返回有 duration 的 Animation，保证转场完成协议不被破坏。
+        final int demoMode = TransitionPolicy.mode();
+        if (demoMode == TransitionPolicy.MODE_FADE
+                || demoMode == TransitionPolicy.MODE_NONE
+                || demoMode == TransitionPolicy.MODE_FADE_CUSTOM) {
+            final Animation fade = new AlphaAnimation(enter ? 0f : 1f, enter ? 1f : 0f);
+            fade.setDuration(TransitionPolicy.durationMs(150));
+            fade.setInterpolator(new android.view.animation.LinearInterpolator());
+            return fade;
+        }
 
         if (mNextAppTransitionOverrideRequested
```

为什么用 `AlphaAnimation` 而不是 `fade_in` 资源：

- **资源可能被厂商裁剪**，直接 new 对象没有资源依赖；
- **插值器可控**，车机用线性最稳，不会出现「先快后慢」的突兀；
- **时长可控**，不受 `Animation` 自身 XML 约束。

注意 `MODE_NONE` 返回 `duration=0` 的 alpha，而不是 `null`：**必须有对象**，否则 `applyAnimations` 收不到完成回调。

### 5.4 时长补丁：覆盖 leash 动画

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimationRunner.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/SurfaceAnimationRunner.java
@@ 行 265-270 startAnimationLocked
     private void startAnimationLocked(RunningAnimation a) {
         final ValueAnimator anim = mAnimatorFactory.makeAnimator();
 
         // Animation length is already expected to be scaled.
         anim.overrideDurationScale(1.0f);
-        anim.setDuration(a.mAnimSpec.getDuration());
+        // 厂商定制：时长统一覆盖；MODE_OFF 时与原生完全一致
+        anim.setDuration(TransitionPolicy.durationMs(a.mAnimSpec.getDuration()));
```

这一处覆盖的是「Surface 动画」的实际时长，包括转场、窗口动画、部分 SystemUI 动画。**它不改插值曲线**，所以必须与 5.3 配合使用。

### 5.5 Shell 链路补丁（升级后启用）

```diff
--- a/frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/DefaultTransitionHandler.java
+++ b/frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/DefaultTransitionHandler.java
@@ 行 670 loadAnimation 方法开头
     @Nullable
     private Animation loadAnimation(TransitionInfo info, TransitionInfo.Change change,
             int wallpaperTransit) {
+        // 厂商定制：Shell 版纯淡入。默认关闭，只有在 shell_transit 打开后才执行。
+        // 保留 keyguard 与 voice 分支，避免破坏锁屏与语音交互。
+        if (TransitionPolicy.enabled() && !info.isKeyguardGoingAway()
+                && (change.getFlags() & FLAG_IS_VOICE_INTERACTION) == 0) {
+            final boolean enter = Transitions.isOpeningType(change.getMode());
+            final Animation fade = new AlphaAnimation(enter ? 0f : 1f, enter ? 1f : 0f);
+            fade.setDuration(TransitionPolicy.durationMs(150));
+            fade.setInterpolator(new android.view.animation.LinearInterpolator());
+            return fade;
+        }
         Animation a = null;
```

Shell 下的 `TransitionPolicy` 需要跨模块可见：把类放到 `frameworks/base/core/java/com/android/server/wm/` 不行（包不同），实际做法是放到 `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/common/` 并复制策略逻辑，或通过 `SystemProperties` 直接读。**不要为了复用一个小类去改模块依赖图**。

### 5.6 资源 overlay（快速验证）

`vendor/<vendor>/overlay/frameworks/base/core/res/res/anim/activity_open_enter.xml`：

```xml
<set xmlns:android="http://schemas.android.com/apk/res/android"
    android:shareInterpolator="false">
    <alpha
        android:fromAlpha="0.0"
        android:toAlpha="1.0"
        android:interpolator="@interpolator/linear"
        android:duration="120" />
</set>
```

`activity_open_exit.xml` 把 `fromAlpha/toAlpha` 反过来即可。overlay 只影响没有显式 style 的 App，适合验证，不适合量产。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/wm/TransitionPolicy.java` | 新增 | 属性与时长策略 |
| `.../server/wm/AppTransition.java` | 修改 | 纯淡入前置返回 |
| `.../server/wm/SurfaceAnimationRunner.java` | 修改 | 时长覆盖 |
| `Shell/.../DefaultTransitionHandler.java` | 修改 | Shell 版（可选） |
| `vendor/<vendor>/overlay/.../anim/*.xml` | 新增 | 快速验证 |

```bash
cd /path/to/aosp
source build/envsetup.sh && lunch aosp-userdebug
m services -j16

adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb shell rm -rf /system/framework/oat/arm64/services.*
adb shell rm -rf /system/framework/arm64/services.art
adb reboot

# 打开纯淡入（重启 framework 后生效）
adb shell setprop persist.sys.wms.demo.transition 1
adb shell setprop persist.sys.wms.demo.transition.duration 120
adb shell stop && adb shell start
```

如果产品已打开 Shell 转场（`persist.wm.debug.shell_transit=true`），需要同时编 Shell 模块：`m WMShell -j16`，并把 `SystemUI` 一并替换。

---

## 七、验证方法

### 7.1 先确认走哪套管线

```bash
adb shell getprop persist.wm.debug.shell_transit
adb logcat -s ShellTransitions
adb dumpsys window | grep -iE "AppTransition|TransitionController"
```

预期：本基线 `shell_transit` 为空或 false；`logcat -s ShellTransitions` 无输出；`dumpsys window` 能看到 `AppTransition` 段。若 `ShellTransitions` 有大量日志，说明产品打开了开关，此时 5.3 的补丁不生效，必须用 5.5。

### 7.2 动画时长与类型

```bash
# 固定动画缩放，排除开发者选项干扰
adb shell settings put global window_animation_scale 1
adb shell settings put global transition_animation_scale 1
adb shell settings put global animator_duration_scale 1

adb shell am start -n com.example.a/.MainActivity
adb shell am start -n com.example.b/.MainActivity
adb shell screenrecord --time-limit 5 /sdcard/trans.mp4
```

预期：两次启动的转场都是淡入，无明显缩放/位移；逐帧统计时长接近 120ms。

### 7.3 远程动画与无动画模式

`adb logcat -s TransitionPolicy` 配合 `adb shell dumpsys window | grep -i "ANIM_REMOTE"`：`transition.remote=0` 时远程动画仍由 App 驱动，置 1 后系统淡入生效。无动画模式用 `setprop persist.sys.wms.demo.transition 2` 后重启 framework，预期切换瞬间完成且无黑帧；若出现黑帧，检查是否把 `Animation` 返回成了 null。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 设了属性动画没变 | 设备开了 Shell 转场，改的是旧链路 | `getprop persist.wm.debug.shell_transit` | 用 5.5 的 Shell 补丁 |
| 只有部分 App 变了 | App 显式 style 或远程动画 | `logcat` 看 `NEXT_TRANSIT_TYPE_CUSTOM` | 把 hook 放在方法最前面 |
| 时长设了没变 | 只改了 `Animation`，leash 仍用原时长 | 抓 `SurfaceAnimationRunner` 日志 | 同时应用 5.4 |
| 无动画后黑一帧 | 返回 null 导致完成信号丢失 | 看 `mAppTransition` 是否卡住 | 返回 duration 0 的 alpha |
| 转场被强制结束 | 时长超过 `DEFAULT_TIMEOUT_MS` | `logcat` 搜 `timeout` | 时长 ≤ 500ms |
| 锁屏动画异常 | 拦了 keyguard 分支 | 锁屏解锁测试 | 保留 keyguard 判断 |
| 开机卡动画 | services.odex 未更新 | `logcat` | 删 oat 与 art 后重启 |
| Shell 补丁编译失败 | 包可见性不足 | 编译日志 | 在 Shell 模块内复制策略类 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 品牌动效丢失 | 中 | 所有默认动画被替换 | 属性可关，按产品/SKU 配置 |
| 转场协议被破坏 | 高 | 返回 null 或时长 0 处理不当 | 始终返回 Animation 对象 |
| 与远程动画冲突 | 中 | 接管了 App 自己的动效 | 默认不接管，单独属性 |
| 时长超时 | 中 | 拉长到超时被 abort | 硬上限 500ms |

```bash
adb shell setprop persist.sys.wms.demo.transition 0
adb shell setprop persist.sys.wms.demo.transition.duration 0
adb shell stop && adb shell start
```

回退必须做到「不改代码也能关」：`TransitionPolicy.enabled()` 为 false 时，5.3/5.4/5.5 三处补丁全部走原生分支。

---

## 十、延伸问答

### Q1：本基线到底跑 Shell Transitions 还是 AppTransition？

**考点**：基线判定。

**答案**：

- Shell 类存在（`Transitions.java` 行 71），但开关默认 false（行 75-76，`persist.wm.debug.shell_transit`）；
- WMS 侧 `sEnableShellTransitions` 同样默认 false（`WindowManagerService.java` 行 426-427）；
- 运行期判据是 `mTransitionPlayer != null`（`TransitionController.java` 行 184-186），没注册 player 就抛异常（行 133-135）；
- 旧管线在 `DisplayContent` 行 1058、1061 无条件创建。

**加分项**：所以「改 AppTransition 没效果」先别怀疑代码，先 `getprop`。

### Q2：`TransitionInfo` 的 type 与 change 的 mode 有什么区别？

**考点**：Shell 转场模型。

**答案**：

- `info.getType()` 描述整场转场的语义（OPEN/CLOSE/TO_FRONT/TO_BACK/CHANGE）；
- `change.getMode()`（`TransitionInfo.java` 行 484）描述单个容器的方向；
- 判断「是否进入」要用 `Transitions.isOpeningType(change.getMode())`，不能用 type。

**加分项**：一场 `TRANSIT_OPEN` 里可能既有 OPEN 的 change，也有 CLOSE 的 change（旧页面退出）。

### Q3：`RemoteAnimationAdapter` 与 `RemoteAnimationRunner` 是什么关系？

**考点**：远程动画接口。

**答案**：

- 本基线**没有** `RemoteAnimationRunner` 这个类（全量 grep 无结果）；
- 真正存在的是 AIDL 接口 `IRemoteAnimationRunner`，`RemoteAnimationAdapter` 持有它（`RemoteAnimationAdapter.java` 行 51-53、74-81）；
- 服务端通过 `getRunner().onAnimationStart(...)` 回调（`RemoteAnimationController.java` 行 163）。

**加分项**：Shell 时代的对应物是 `RemoteTransition`（`RemoteTransition.java` 行 33）与 `ITransitionPlayer`，不是 `RemoteAnimationRunner`。

### Q4：为什么「返回 null」不能实现无动画？

**考点**：转场完成协议。

**答案**：

- 动画是 `WindowContainer` 完成转场的信号，`AppTransitionController.applyAnimations`（行 834）依赖动画适配器触发 `onAnimationFinished`；
- 返回 null 会让该容器没有适配器，转场等待超时后才结束；
- 正确做法是返回 `duration=0` 的 alpha，让协议立即完成。

**加分项**：`SurfaceAnimationRunner` 行 270 仍会 setDuration(0)，`ValueAnimator` 会立刻回调结束。

### Q5：车机「去动画、改纯淡入」的最小改动是什么？

**考点**：落地。

**答案**：

- 只改 `AppTransition.loadAnimation`，在最前面按属性返回 `AlphaAnimation`；
- 时长用 `SurfaceAnimationRunner` 覆盖，上限 500ms；
- 保留 keyguard/voice/relaunch 分支；
- 不接管远程动画，除非产品明确要求。

**加分项**：如果产品已开 Shell 转场，同一份属性要同时打到 `DefaultTransitionHandler.loadAnimation`，否则只改一半。

---

> **与其它文档的衔接**：多屏任务归属见 `wms/demos/04_multidisplay`；系统栏与 insets 见 `wms/demos/05_systembar`；Surface 动画执行与帧调度见 `wms/demos/08_perf_refresh`；Shell 转场的完整状态机见 SF/WM Shell 专题。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
