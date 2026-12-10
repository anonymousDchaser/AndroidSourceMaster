# Demo 03：分屏与小窗策略（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/` 多窗口与窗口容器
> 前置阅读：`wms/demos/02_focus_top`（层级与焦点）、`wms/demos/01_global_watermark`（层号基础）
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`libs/WindowManager/Shell/src/com/android/wm/shell/splitscreen/StageCoordinator.java`、`.../common/split/SplitLayout.java`、`.../common/split/DividerView.java`、`.../common/split/SplitWindowManager.java`、`services/core/java/com/android/server/wm/ActivityTaskManagerService.java`、`.../wm/WindowOrganizerController.java`、`.../wm/WindowContainer.java`
> 一句话摘要：本基线的分屏**已经是 WM Shell 实现**（`com.android.wm.shell.splitscreen`，`StageCoordinator` + `StageTaskListener`），不是旧 `SplitScreen`；车机「固定左右分屏 + 禁止拖动」的正确切入点不在 WMS，而在 Shell 的 `StageCoordinator` 与 `SplitLayout`/`DividerView`。

---

## 一、场景与需求

### 1.1 手机视角：分屏是「可选」，小窗是「临时」

| 场景 | 诉求 | 失败表现 |
|---|---|---|
| 边看视频边聊天 | 上下分屏，比例可调 | 分隔条拖不动，或一拖就退出分屏 |
| 导航 + 音乐 | 左右分屏，主驾侧固定 | 旋转后左右颠倒 |
| 视频小窗 | 画中画可拖动、可关闭 | 小窗被系统栏遮住 |
| 折叠屏 | 展开后自动分屏 | 内外屏切换后 bounds 不更新 |
| 游戏 | 禁止分屏 | 仍被强制 resize，画面拉伸 |

手机侧的核心是「用户可调」：比例、位置、退出都交给手势，系统只负责边界与生命周期。

### 1.2 车机 / DVR 视角：分屏是「固定布局」，不是交互

| 诉求 | 量化目标 | 原因 |
|---|---|---|
| 固定左右分屏 | 左 50% / 右 50%，不可拖动 | 驾驶中不允许精细拖动 |
| 主驾侧固定 | 导航永远在左 | 视线习惯与安全 |
| 禁止退出分屏 | 用户无法把某一侧拖成全屏 | 保证仪表/娱乐同时可见 |
| 旋转后布局不变 | 横屏/竖屏都保持左右 | 车机多为固定横屏 |
| 小窗受限 | 只允许白名单应用开小窗 | 防止遮挡安全信息 |
| 可回退 | 属性关闭恢复可拖动 | 售后与验收 |

车机的关键差异：**分屏不是用户操作的结果，而是系统启动后的默认布局**。所以「禁用分隔条拖动」不是锦上添花，而是必选项。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 改了 WMS 没效果 | 分屏比例仍可拖 | 分屏逻辑在 Shell 进程，不在 system_server |
| 找不到 `SplitScreen.java` | 旧代码搜不到 | A13 已迁移到 `splitscreen` 包 |
| 分隔条拖不动但还能退出 | 拖到边缘仍会 dismiss | 只禁用 handle，没禁用 snap |
| 旋转后比例变了 | 50/50 变成 30/70 | `initDividerPosition` 按旧比例估算 |
| 分屏不出现 | 设备被判定不支持 | `config_supportsSplitScreenMultiWindow` 或最小尺寸 440dp |
| 小窗开不了 | freeform 未启用 | `config_freeformWindowManagement` 为 false |

### 1.4 验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| M1 | 分屏比例 | 两侧 bounds 宽度比 | 50:50 ± 1px |
| M2 | 禁止拖动 | 拖动分隔条后比例 | 不变 |
| M3 | 禁止退出 | 拖到边缘 | 不退出分屏 |
| M4 | 位置固定 | 主驾侧 task 的 stage | 始终 MAIN |
| M5 | 旋转保持 | 旋转 4 次后比例 | 仍 50:50 |
| M6 | 启动时延 | 两个 Task 可见 | ≤ 800ms |
| M7 | 小窗白名单 | 非白名单进 freeform | 拒绝 |
| M8 | 回退 | 属性关闭后可拖动 | 完全恢复 |

M2 与 M3 必须分开测：只把 handle 隐藏，仍可能通过拖分隔条背景触发 snap dismiss。

### 1.5 一句话结论

**A13 的分屏是 Shell 的「舞台」模型，不是 WMS 的「窗口模式」模型**：WMS 只负责容器与 bounds，Shell 的 `StageCoordinator` 决定谁在左、谁在右、分隔条在哪。定制固定分屏，必须改 Shell，改 WMS 只能改 bounds 下限，改不了拖动行为。

---

## 二、AOSP 原生实现全景

### 2.1 先给结论：本基线是 Shell 分屏

| 证据 | 内容 | 结论 |
|---|---|---|
| `WMShellModule.java` 行 73 | `import com.android.wm.shell.splitscreen.SplitScreenController;` | 实际注入的是 `splitscreen` 包 |
| `WMShellModule.java` 行 168-183 | `provideSplitScreenController` 返回 `new SplitScreenController(...)` | Shell 分屏是主路径 |
| `SystemUI/.../wmshell/WMShell.java` 行 69 | `import com.android.wm.shell.splitscreen.SplitScreen;` | SystemUI 只认这个包 |
| `splitscreen/StageCoordinator.java` 行 135 | `class StageCoordinator implements SplitLayout.SplitLayoutHandler` | 舞台协调器存在 |
| `WMShellModule.java` 行 187 | `provideLegacySplitScreen` 仍可注入旧控制器 | 仅兼容/调试，非默认 |
| `stagesplit/StageCoordinator.java` 行 17 | `package com.android.wm.shell.stagesplit;` | 独立包的死代码，无人引用 |

**实测结论：本基线是 Shell 分屏（`splitscreen` 包），不是旧 `SplitScreen`，也不是 `stagesplit`。** `stagesplit` 目录是历史迁移残留：包名独立、无调用方，改它不会生效；`legacysplitscreen` 只在 `ShellCommandHandlerImpl`（行 25 / 42）与 Dagger 的可选注入里出现，不是默认路径。

### 2.2 角色分层

```mermaid
graph TD
    ATMS["ActivityTaskManagerService 能力开关"] --> SHELL["Shell SplitScreenController"]
    SHELL --> COOR["StageCoordinator 舞台协调"]
    COOR --> MAIN["MainStage 主舞台"]
    COOR --> SIDE["SideStage 副舞台"]
    MAIN --> LISTENER["StageTaskListener 根任务监听"]
    SIDE --> LISTENER
    COOR --> LAYOUT["SplitLayout bounds 与 divider 位置"]
    LAYOUT --> VIEW["DividerView 触摸与手势"]
    VIEW --> WIN["SplitWindowManager TYPE_DOCK_DIVIDER"]
    LISTENER --> WCT["WindowContainerTransaction"]
    WCT --> WMS["WMS WindowContainer bounds"]
```

三层职责要分清：ATMS 决定「支不支持」，Shell 决定「怎么摆」，WMS 决定「摆在哪」。车机固定分屏改的是中间层。

### 2.3 端到端时序（进入分屏）

```mermaid
sequenceDiagram
    participant SYS as 系统入口
    participant SSC as SplitScreenController
    participant SC as StageCoordinator
    participant ST as StageTaskListener
    participant WCT as WindowContainerTransaction
    participant WMS as WMS

    SYS->>SSC: startTasks 主任务与副任务
    SSC->>SC: startTasks 传入比例与位置
    SC->>SC: setSideStagePosition
    SC->>SC: mSplitLayout setDivideRatio
    SC->>ST: activate 主舞台
    SC->>WCT: updateWindowBounds
    SC->>WCT: startTask 两次
    WCT->>WMS: applyTransaction 设置 bounds
    WMS-->>ST: onTaskAppeared 回调
    ST-->>SC: 根任务就绪
    SC->>SC: 显示 divider
```

注意 `startTask` 与 `updateWindowBounds` 在同一个 `WindowContainerTransaction` 里提交，保证「启动即分屏」，不会先全屏再缩放。

### 2.4 源码点 1：能力开关在 ATMS，不在 Shell

```java
// frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java 行 877-910
    public void retrieveSettings(ContentResolver resolver) {
        final boolean freeformWindowManagement =
                mContext.getPackageManager().hasSystemFeature(FEATURE_FREEFORM_WINDOW_MANAGEMENT)
                        || Settings.Global.getInt(
                        resolver, DEVELOPMENT_ENABLE_FREEFORM_WINDOWS_SUPPORT, 0) != 0;

        final boolean supportsMultiWindow = ActivityTaskManager.supportsMultiWindow(mContext);
        final boolean supportsPictureInPicture = supportsMultiWindow &&
                mContext.getPackageManager().hasSystemFeature(FEATURE_PICTURE_IN_PICTURE);
        final boolean supportsExpandedPictureInPicture =
                supportsPictureInPicture && mContext.getPackageManager().hasSystemFeature(
                        FEATURE_EXPANDED_PICTURE_IN_PICTURE);
        final boolean supportsSplitScreenMultiWindow =
                ActivityTaskManager.supportsSplitScreenMultiWindow(mContext);
        final boolean supportsMultiDisplay = mContext.getPackageManager()
                .hasSystemFeature(FEATURE_ACTIVITIES_ON_SECONDARY_DISPLAYS);
        final boolean forceRtl = Settings.Global.getInt(resolver, DEVELOPMENT_FORCE_RTL, 0) != 0;
        final boolean forceResizable = Settings.Global.getInt(
                resolver, DEVELOPMENT_FORCE_RESIZABLE_ACTIVITIES, 0) != 0;
        final boolean devEnableNonResizableMultiWindow = Settings.Global.getInt(
                resolver, DEVELOPMENT_ENABLE_NON_RESIZABLE_MULTI_WINDOW, 0) != 0;
        final int supportsNonResizableMultiWindow = mContext.getResources().getInteger(
                com.android.internal.R.integer.config_supportsNonResizableMultiWindow);
        final int respectsActivityMinWidthHeightMultiWindow = mContext.getResources().getInteger(
                com.android.internal.R.integer.config_respectsActivityMinWidthHeightMultiWindow);
        final float minPercentageMultiWindowSupportHeight = mContext.getResources().getFloat(
                com.android.internal.R.dimen.config_minPercentageMultiWindowSupportHeight);
        final float minPercentageMultiWindowSupportWidth = mContext.getResources().getFloat(
                com.android.internal.R.dimen.config_minPercentageMultiWindowSupportWidth);
        final int largeScreenSmallestScreenWidthDp = mContext.getResources().getInteger(
                com.android.internal.R.integer.config_largeScreenSmallestScreenWidthDp);
```

三个开关共同决定最终能力（行 925-941）：

1. `supportsMultiWindow`：`ActivityTaskManager.supportsMultiWindow`（`core/java/android/app/ActivityTaskManager.java` 行 246）要求非 lowRam 且 `config_supportsMultiWindow` 为 true。
2. `supportsSplitScreenMultiWindow`：同文件行 263，额外要求屏幕短边对应 dp 不小于 `DEFAULT_MINIMAL_SPLIT_SCREEN_DISPLAY_SIZE_DP = 440`（行 128），且 `config_supportsSplitScreenMultiWindow` 为 true。
3. `freeformWindowManagement`：`FEATURE_FREEFORM_WINDOW_MANAGEMENT` 或 `Settings.Global.DEVELOPMENT_ENABLE_FREEFORM_WINDOWS_SUPPORT`。

最终 `mSupportsSplitScreenMultiWindow`（字段行 573）只有在 `supportsMultiWindow` 与任一多窗口形态同时成立时才为 true（行 933-941），否则全部置 false。

本基线 `config_freeformWindowManagement` 在 `core/res/res/values/config.xml` 行 3640 为 **false**，所以小窗默认不可用，必须改资源或打开开发选项。

### 2.5 源码点 2：`StageCoordinator.startTasks` 如何摆两半

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/splitscreen/StageCoordinator.java 行 362-385
    void startTasks(int mainTaskId, @Nullable Bundle mainOptions, int sideTaskId,
            @Nullable Bundle sideOptions, @SplitPosition int sidePosition, float splitRatio,
            @Nullable RemoteTransition remoteTransition) {
        final WindowContainerTransaction wct = new WindowContainerTransaction();
        mainOptions = mainOptions != null ? mainOptions : new Bundle();
        sideOptions = sideOptions != null ? sideOptions : new Bundle();
        setSideStagePosition(sidePosition, wct);

        mSplitLayout.setDivideRatio(splitRatio);
        // Build a request WCT that will launch both apps such that task 0 is on the main stage
        // while task 1 is on the side stage.
        mMainStage.activate(wct, false /* reparent */);
        updateWindowBounds(mSplitLayout, wct);
        wct.reorder(mRootTaskInfo.token, true);

        // Make sure the launch options will put tasks in the corresponding split roots
        addActivityOptions(mainOptions, mMainStage);
        addActivityOptions(sideOptions, mSideStage);

        // Add task launch requests
        wct.startTask(mainTaskId, mainOptions);
        wct.startTask(sideTaskId, sideOptions);

        mSplitTransitions.startEnterTransition(
                TRANSIT_SPLIT_SCREEN_PAIR_OPEN, wct, remoteTransition, this);
    }
```

这一段的顺序不能乱：

1. `setSideStagePosition` 先定左右/上下，再算 bounds。
2. `mSplitLayout.setDivideRatio(splitRatio)` 把比例写进 `SplitLayout`，随后 `updateWindowBounds` 才把两侧 bounds 填进 `wct`。
3. `mMainStage.activate` 先激活主舞台，保证主任务有根容器。
4. 两次 `startTask` 与 bounds 在同一个事务里提交，避免闪一下全屏。

同文件行 389 起的 `startTasksWithLegacyTransition` 在行 482 也调用 `setDivideRatio`，所以固定比例两处都要覆盖。

### 2.6 源码点 3：`SplitLayout` 才是比例与 bounds 的真源

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/common/split/SplitLayout.java 行 356-382
    void updateDivideBounds(int position) {
        updateBounds(position);
        mSplitLayoutHandler.onLayoutSizeChanging(this);
    }

    void setDividePosition(int position, boolean applyLayoutChange) {
        mDividePosition = position;
        updateBounds(mDividePosition);
        if (applyLayoutChange) {
            mSplitLayoutHandler.onLayoutSizeChanged(this);
        }
    }

    /** Updates divide position and split bounds base on the ratio within root bounds. */
    public void setDivideRatio(float ratio) {
        final int position = isLandscape()
                ? mRootBounds.left + (int) (mRootBounds.width() * ratio)
                : mRootBounds.top + (int) (mRootBounds.height() * ratio);
        final DividerSnapAlgorithm.SnapTarget snapTarget =
                mDividerSnapAlgorithm.calculateNonDismissingSnapTarget(position);
        setDividePosition(snapTarget.position, false /* applyLayoutChange */);
    }

    /** Resets divider position. */
    public void resetDividerPosition() {
        mDividePosition = mDividerSnapAlgorithm.getMiddleTarget().position;
        updateBounds(mDividePosition);
        mWinToken1 = null;
        mWinToken2 = null;
        mWinBounds1.setEmpty();
        mWinBounds2.setEmpty();
    }
```

`mDividePosition` 是字段（行 104），`setDivideRatio` 会把比例换算成像素位置，再经 `DividerSnapAlgorithm.calculateNonDismissingSnapTarget` 吸附到合法停靠点。**所以「设 0.5」不等于「精确 50%」**，还要看 snap 算法有没有中间目标；`resetDividerPosition` 用的就是 `getMiddleTarget()`。

### 2.7 源码点 4：分隔条是可拖动窗口，类型是 `TYPE_DOCK_DIVIDER`

```java
// frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/common/split/SplitWindowManager.java 行 116-130
        final Rect dividerBounds = splitLayout.getDividerBounds();
        WindowManager.LayoutParams lp = new WindowManager.LayoutParams(
                dividerBounds.width(), dividerBounds.height(), TYPE_DOCK_DIVIDER,
                FLAG_NOT_FOCUSABLE | FLAG_NOT_TOUCH_MODAL | FLAG_WATCH_OUTSIDE_TOUCH
                        | FLAG_SPLIT_TOUCH | FLAG_SLIPPERY,
                PixelFormat.TRANSLUCENT);
        lp.token = new Binder();
        lp.setTitle(mWindowName);
        lp.privateFlags |= PRIVATE_FLAG_NO_MOVE_ANIMATION | PRIVATE_FLAG_TRUSTED_OVERLAY;
        mViewHost.setView(mDividerView, lp);
        mDividerView.setup(splitLayout, this, mViewHost, insetsState);
    }
```

`TYPE_DOCK_DIVIDER = FIRST_SYSTEM_WINDOW + 34 = 2034`（`core/java/android/view/WindowManager.java` 行 1535），在策略表里层索引为 3（`WindowManagerPolicy.java` 行 516-521），高于应用层 2、低于 `TYPE_APPLICATION_OVERLAY` 11。

它有 `FLAG_NOT_FOCUSABLE`，所以永远不抢焦点；有 `PRIVATE_FLAG_TRUSTED_OVERLAY`，所以不参与遮挡判定；`FLAG_SLIPPERY` 让手指滑出分隔条后事件仍归它。拖动逻辑在 `DividerView.onTouch`（行 267 起）：`ACTION_MOVE` 时 `mSplitLayout.updateDivideBounds(position)`，松手后走 snap 与 fling。

### 2.8 源码点 5：bounds 最终落到 `WindowContainer`

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowContainer.java 行 3366-3380
    void updateSurfacePosition(Transaction t) {
        if (mSurfaceControl == null || mSurfaceAnimator.hasLeash() || mSurfaceFreezer.hasLeash()) {
            return;
        }

        getRelativePosition(mTmpPos);
        final int deltaRotation = getRelativeDisplayRotation();
        if (mTmpPos.equals(mLastSurfacePosition) && deltaRotation == mLastDeltaRotation) {
            return;
        }

        t.setPosition(mSurfaceControl, mTmpPos.x, mTmpPos.y);
        // set first, since we don't want rotation included in this (for now).
        mLastSurfacePosition.set(mTmpPos.x, mTmpPos.y);
```

`mLastSurfacePosition` 定义在 `WindowContainer.java` 行 227，不在 `ActivityRecord` 上——这点常被网文写错。它是「上一次提交给 SurfaceFlinger 的位置」，用于去重：位置与旋转都没变就直接 return，避免每帧重复 `setPosition`。分屏切换时两侧 `Task` 的 bounds 变了，`getRelativePosition` 得到新值，才会真正提交。

`WindowContainer.getBounds()` 继承自 `ConfigurationContainer.java` 行 291，取的是 `mFullConfiguration.windowConfiguration` 的 bounds；Shell 通过 `WindowContainerTransaction.setBounds` 改的就是它。

---

## 三、原生能力边界

### 3.1 能做到的

- 通过 `SplitScreenController.startTasks` 以指定比例进入分屏（`StageCoordinator.java` 行 362）。
- 通过 `setSideStagePosition` 指定主/副舞台在左还是右（行 367 调用）。
- 通过 `setDivideRatio` 设置任意合法比例，snap 算法会吸附（`SplitLayout.java` 行 370）。
- 通过 `mInteractive` 关闭分隔条触摸（`DividerView.java` 行 363），并隐藏 handle（行 367）。
- 通过 `config_freeformWindowManagement` 与 `FEATURE_FREEFORM_WINDOW_MANAGEMENT` 打开自由窗口。

### 3.2 做不到的

- **纯资源/属性无法固定比例**：比例由 Shell 运行期 `setDivideRatio` 决定，没有对应 config。
- **纯 WMS 改动无法禁止拖动**：拖动在 SystemUI 进程的 `DividerView` 里。
- **`setInteractive(false)` 不会移除分隔条**：只是不响应触摸，视觉上仍有一条（`SplitWindowManager` 仍会创建窗口）。
- **无法绕过最小尺寸**：`supportsSplitScreenMultiWindow` 对短边 440dp 有硬要求（`ActivityTaskManager.java` 行 128）。
- **无法用旧 `SplitScreen` 类名**：本基线已迁移，`stagesplit` 是死代码。

### 3.3 为什么边界在这里

A13 把「多窗口的编排」整体上移到 WM Shell（SystemUI 进程），WMS 只保留「容器与 bounds」的底层能力。这是为了把频繁变化的交互策略（手势、动画、分屏比例）与 system_server 的稳定性解耦。代价是：**任何「布局策略」类定制都必须改 Shell 并随 SystemUI 升级**；WMS 侧只能做 bounds 下限、窗口模式合法性这类「硬约束」。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：固定分屏的实现位置

| 方案 | 做法 | 能固定比例 | 能禁拖动 | 风险 | 结论 |
|---|---|---|---|---|---|
| A 只改 WMS | 在 `WindowOrganizerController` 钳 bounds | 部分 | 否 | 与 Shell 事务打架 | 不选 |
| B 改 Shell 比例 | `StageCoordinator.startTasks` 强制 ratio | 是 | 否 | 旋转后可能被重置 | 需配合 C |
| C 改 Shell 手势 | `DividerView` 禁用触摸 + `SplitLayout` 锁位置 | 是 | 是 | 需处理退出与旋转 | **车机首选** |
| D 换 Launcher 布局 | 两个常驻 Activity 各占一半 | 是 | 是 | 不是真分屏，任务栈不可切换 | 仅固定展示 |

### 4.2 方案对比二：小窗策略

| 方案 | 做法 | 适用 | 风险 |
|---|---|---|---|
| A 打开 freeform | 改 `config_freeformWindowManagement` + feature | 调试/开发 | 用户可随意开窗 |
| B 白名单 freeform | 在 `WindowOrganizerController` 拦截 | 车机 | 需维护白名单 |
| C 禁用小窗 | 保持 false + 不支持 PINNED | 安全优先 | 失去 PiP |

车机若只允许 DVR 预览小窗，选 B；纯安全场景选 C。

### 4.3 选定架构

```mermaid
graph TD
    PROP["属性 persist.sys.wms.demo.fixed_split"] --> POLICY["FixedSplitPolicy"]
    POLICY --> RATIO["StageCoordinator 强制比例"]
    POLICY --> POS["StageCoordinator 固定副舞台位置"]
    POLICY --> DRAG["SplitLayout 禁用 divider 拖动"]
    POLICY --> ROT["SplitLayout 旋转后重置为中间"]
    RATIO --> BOUNDS["两侧 bounds 50 比 50"]
    POS --> BOUNDS
    DRAG --> FIXED["用户不可改变布局"]
    ROT --> FIXED
```

设计原则：**比例、位置、手势三处同时锁**。只锁比例，用户仍能拖；只锁手势，旋转后 `initDividerPosition` 仍可能按旧比例重算。

### 4.4 影响面分析

| 影响面 | 变化 | 风险 |
|---|---|---|
| Shell | 新增策略类与 3 处补丁 | 中，需随 SystemUI 升级 |
| WMS | 不改 | 低 |
| 输入 | divider 不再收触摸 | 低，但用户无法调整 |
| 多屏 | 策略按 display 生效 | 中，需确认 displayId |
| 退出分屏 | 需保留系统强制退出通道 | 高，否则无法恢复单应用 |
| 回退 | 属性关闭后可拖动 | 无 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.wms.demo.fixed_split` | false | 总开关 |
| `persist.sys.wms.demo.split_ratio` | 50 | 主舞台占比，10 - 90 |
| `persist.sys.wms.demo.split_fixed_left` | true | true 表示主舞台在左 |
| `persist.sys.wms.demo.split_allow_drag` | false | 是否允许拖动 divider |

### 5.2 新增 `FixedSplitPolicy.java`（Shell 内）

```java
// 文件：frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/common/split/FixedSplitPolicy.java
package com.android.wm.shell.common.split;

import android.os.SystemProperties;

/** 车机固定分屏策略：比例、位置、是否允许拖动，默认全部关闭。 */
public final class FixedSplitPolicy {
    public static boolean enabled() {
        return SystemProperties.getBoolean("persist.sys.wms.demo.fixed_split", false);
    }

    /** 返回 0 到 1 的比例；未启用时原样返回调用方给的值。 */
    public static float ratio(float fallback) {
        if (!enabled()) return fallback;
        int pct = SystemProperties.getInt("persist.sys.wms.demo.split_ratio", 50);
        pct = Math.max(10, Math.min(90, pct));
        return pct / 100f;
    }

    public static boolean allowDrag() {
        return SystemProperties.getBoolean("persist.sys.wms.demo.split_allow_drag", false);
    }

    public static boolean mainStageLeft() {
        return SystemProperties.getBoolean("persist.sys.wms.demo.split_fixed_left", true);
    }
}
```

### 5.3 补丁一：`StageCoordinator` 强制比例与位置

```diff
--- a/frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/splitscreen/StageCoordinator.java
+++ b/frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/splitscreen/StageCoordinator.java
@@ 行 362 startTasks @@
     void startTasks(int mainTaskId, @Nullable Bundle mainOptions, int sideTaskId,
             @Nullable Bundle sideOptions, @SplitPosition int sidePosition, float splitRatio,
             @Nullable RemoteTransition remoteTransition) {
         final WindowContainerTransaction wct = new WindowContainerTransaction();
+        // 厂商定制：车机固定分屏，位置与比例都由属性决定
+        if (FixedSplitPolicy.enabled()) {
+            sidePosition = FixedSplitPolicy.mainStageLeft()
+                    ? SPLIT_POSITION_BOTTOM_OR_RIGHT : SPLIT_POSITION_TOP_OR_LEFT;
+            splitRatio = FixedSplitPolicy.ratio(splitRatio);
+        }
         mainOptions = mainOptions != null ? mainOptions : new Bundle();
@@ 行 389 方法内 482 处同样处理 @@
         sideOptions = sideOptions != null ? sideOptions : new Bundle();
+        if (FixedSplitPolicy.enabled()) {
+            sidePosition = FixedSplitPolicy.mainStageLeft()
+                    ? SPLIT_POSITION_BOTTOM_OR_RIGHT : SPLIT_POSITION_TOP_OR_LEFT;
+            splitRatio = FixedSplitPolicy.ratio(splitRatio);
+        }
         setSideStagePosition(sidePosition, wct);
```

`SPLIT_POSITION_BOTTOM_OR_RIGHT` 与 `SPLIT_POSITION_TOP_OR_LEFT` 是 Shell 内部常量，已由 `StageCoordinator.java` 行 34-35 静态导入；`mSideStagePosition` 默认就是 `SPLIT_POSITION_BOTTOM_OR_RIGHT`（行 151），表示副舞台在右/下。补丁还需在 `StageCoordinator` 顶部加 `import com.android.wm.shell.common.split.FixedSplitPolicy;`。

### 5.4 补丁二：`SplitLayout` 锁位置与旋转

```diff
--- a/frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/common/split/SplitLayout.java
+++ b/frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/common/split/SplitLayout.java
@@ 行 260 initDividerPosition @@
     private void initDividerPosition(Rect oldBounds) {
+        // 厂商定制：固定分屏时永远回到中间，不按旧比例估算
+        if (FixedSplitPolicy.enabled()) {
+            mDividePosition = mDividerSnapAlgorithm.getMiddleTarget().position;
+            updateBounds(mDividePosition);
+            return;
+        }
         final float snapRatio = (float) mDividePosition
@@ 行 298 init @@
         mSplitWindowManager.init(this, mInsetsState);
+        if (FixedSplitPolicy.enabled() && !FixedSplitPolicy.allowDrag()) {
+            // 关闭触摸并隐藏 handle，见 DividerView 行 363-367
+            ((DividerView) mSplitWindowManager.getDividerView()).setInteractive(false);
+        }
         mDisplayImeController.addPositionProcessor(mImePositionProcessor);
@@ 行 319 update @@
         mSplitWindowManager.release(t);
         mImePositionProcessor.reset();
         mSplitWindowManager.init(this, mInsetsState);
+        if (FixedSplitPolicy.enabled() && !FixedSplitPolicy.allowDrag()) {
+            ((DividerView) mSplitWindowManager.getDividerView()).setInteractive(false);
+        }
```

`getDividerView()` 返回 `View`（`SplitWindowManager.java` 行 174），实际类型是 `DividerView`，需要强转：`((DividerView) mSplitWindowManager.getDividerView()).setInteractive(false);`。`setInteractive` 在 `DividerView.java` 行 363，内部把 `mInteractive` 置 false 并把 handle 设为 `INVISIBLE`（行 367）。

### 5.5 补丁三：防止 snap dismiss

`DividerView.onTouch` 第一行就是 `if (mSplitLayout == null || !mInteractive) return false;`（行 268），所以 `setInteractive(false)` 已经同时禁用了拖动与 snap dismiss。若只想禁拖动、保留点击行为，则不能走这条路，必须在 `onTouch` 的 `ACTION_MOVE` 分支前加 `if (!FixedSplitPolicy.allowDrag()) return false;`，让车机完全接管，不进入拖动与 fling。

位置放在 `DividerView.java` 行 268 之后最稳妥，避免影响双击回调的注册。

### 5.6 小窗（freeform）启用步骤

1. `core/res/res/values/config.xml` 行 3640 的 `config_freeformWindowManagement` 改为 true（或产品 overlay）。
2. 声明 `android.software.freeform_window_management` feature（`ActivityTaskManagerService.java` 行 878-881）。
3. 需要调试时打开 `Settings.Global.DEVELOPMENT_ENABLE_FREEFORM_WINDOWS_SUPPORT`。
4. 若只允许白名单，参考 `WindowOrganizerController.java` 行 556 的 `container.setWindowingMode(windowingMode)`，在调用前拦截。

---

## 六、集成与编译

### 6.1 编译 Shell

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品名>-userdebug
m WindowManager-Shell -j32
m SystemUI -j32
```

`WindowManager-Shell` 模块名见 `libs/WindowManager/Shell/Android.bp` 行 116。

### 6.2 部署

```bash
adb root && adb remount
adb push out/target/product/<产品>/system/framework/SystemUI.apk /system/priv-app/SystemUI/
adb reboot
```

若 Shell 以独立 jar 形式存在，还需推送对应产物；以产品实际分区为准。

### 6.3 打开与回退

```bash
adb shell setprop persist.sys.wms.demo.fixed_split true
adb shell setprop persist.sys.wms.demo.split_ratio 50
adb shell setprop persist.sys.wms.demo.split_fixed_left true
adb shell setprop persist.sys.wms.demo.split_allow_drag false
adb reboot
```

回退只需 `fixed_split false` 并重启 SystemUI（或重启整机）。

---

## 七、验证方法

### 7.1 确认分屏形态

```bash
adb shell dumpsys activity activities | grep -iE "split|windowingMode|bounds" | head -40
adb shell dumpsys window displays | grep -iE "mDisplayId|mBounds|split" | head -30
```

### 7.2 比例与拖动

```bash
# 取两侧 Task 的 bounds，算宽度比
adb shell dumpsys activity activities | grep -E "taskId|bounds" | head -30

# 模拟拖动分隔条：固定模式下比例应不变
adb shell input swipe 540 1200 540 400 300
adb shell dumpsys activity activities | grep -E "bounds" | head -10
```

### 7.3 旋转

```bash
adb shell settings put system user_rotation 1
adb shell dumpsys activity activities | grep -E "bounds|windowingMode" | head -20
adb shell settings put system user_rotation 0
```

### 7.4 数据口径

M1 用两侧 `bounds.width()` 相除，误差 ≤ 1px；M2 拖动前后比值不变；M3 把分隔条拖到边缘后 `dumpsys` 仍有两个 stage；M5 旋转 4 次后仍 50:50；M6 用 `logcat` 中 `startTasks` 到两侧 `onTaskAppeared` 的时间差；M8 关闭属性后重复 M2，必须可拖动。

---

## 八、排错表

| 现象 | 根因 | 对策 |
|---|---|---|
| 改 WMS 没效果 | 分屏在 Shell | 改 `StageCoordinator` / `SplitLayout` |
| 改了 `stagesplit` 没效果 | 该包是死代码 | 改 `splitscreen` 包 |
| 比例设了不是 50 | snap 算法吸附 | 用 `getMiddleTarget` 或调 `split_ratio` |
| 旋转后比例变了 | `initDividerPosition` 按旧比例估算 | 打 5.4 的补丁 |
| 分隔条还能拖 | 只改了比例，没禁触摸 | `setInteractive(false)` |
| 拖到边缘退出分屏 | snap dismiss 未禁 | 同上，`onTouch` 直接 return |
| 分屏根本不出现 | 能力开关 false | 查 440dp 与 `config_supportsSplitScreenMultiWindow` |
| 小窗开不了 | freeform 未启用 | 改 `config_freeformWindowManagement` |
| 副屏不生效 | 策略用了默认 display | 按 `DisplayContent` 限定 |
| 回退后仍固定 | 属性未生效或未重启 | `setprop` 后重启 SystemUI |

---

## 九、风险与回退

| 风险 | 说明 | 缓解 |
|---|---|---|
| 用户无法退出分屏 | 禁拖动同时禁了 dismiss | 保留系统强制退出接口或车控信号 |
| 旋转布局错乱 | 只锁了初始位置 | 同时改 `initDividerPosition` |
| Shell 升级冲突 | A14 可能再改包结构 | 补丁集中在 `FixedSplitPolicy` 三处 |
| 多屏串扰 | 全局属性对所有 display 生效 | 属性按 displayId 细分 |
| freeform 滥用 | 打开后所有应用可开小窗 | 加白名单拦截 |
| 回退不彻底 | SystemUI 未重启 | 回退脚本带 `am force-stop com.android.systemui` |

```bash
adb shell setprop persist.sys.wms.demo.fixed_split false
adb shell am force-stop com.android.systemui
adb shell dumpsys activity activities | grep -E "bounds"   # 应恢复可拖动
```

---

## 十、延伸问答

### Q1：本基线到底是 Shell 分屏还是旧 `SplitScreen`？怎么一眼判断？

**考点**：版本迁移与代码定位。

**答案**：
- 看 `WMShellModule.java` 行 73 的 import 与行 168 的 `provideSplitScreenController`：返回 `com.android.wm.shell.splitscreen.SplitScreenController`。
- 看 `SystemUI/.../wmshell/WMShell.java` 行 69：只 import `com.android.wm.shell.splitscreen.SplitScreen`。
- `legacysplitscreen` 仍存在，但只被 `ShellCommandHandlerImpl` 行 25 / 42 引用，不是主路径。
- `stagesplit` 是独立包（行 17），无调用方，属于死代码。
- 加分项：判断「哪套在跑」不要看目录名，要看 Dagger 注入与 SystemUI 的 import。

### Q2：为什么固定分屏必须改 Shell 而不能只改 WMS？

**考点**：职责边界。

**答案**：
- 比例由 `StageCoordinator.startTasks` 的 `splitRatio` 参数决定（行 369），位置由 `setSideStagePosition` 决定（行 366）。
- 拖动由 `DividerView.onTouch`（行 267）处理，divider 是 `TYPE_DOCK_DIVIDER` 窗口（`SplitWindowManager.java` 行 121），在 SystemUI 进程。
- WMS 只接收 `WindowContainerTransaction` 的 bounds，`WindowContainer.updateSurfacePosition`（行 3366）只负责提交位置。
- 所以在 WMS 钳 bounds 只能「拖完再拉回」，会抖动；正确做法是在 Shell 源头锁。
- 加分项：`WindowOrganizerController.java` 行 556 的 `setWindowingMode` 是「模式」入口，不是「比例」入口。

### Q3：`setInteractive(false)` 到底做了什么？为什么能禁止退出分屏？

**考点**：`DividerView` 的状态机。

**答案**：
- `DividerView.java` 行 363-367：`mInteractive = interactive`，并把 handle 设为 `VISIBLE` / `INVISIBLE`。
- `onTouch` 行 268：`if (mSplitLayout == null || !mInteractive) return false;`，直接不处理任何手势。
- 拖动、fling、snap dismiss 全部在 `onTouch` 内部（行 270-300），所以一次禁用等于全部禁用。
- 加分项：分隔条窗口本身仍在（`SplitWindowManager` 仍建 `TYPE_DOCK_DIVIDER`），只是不响应触摸；若想连视觉一起去掉，还要改 `SplitLayout` 的 `mDividerSize`。

### Q4：为什么设了 0.5 还不是精确 50%？

**考点**：`DividerSnapAlgorithm`。

**答案**：
- `SplitLayout.setDivideRatio`（行 370-378）先把比例换成像素位置，再调 `calculateNonDismissingSnapTarget`。
- snap 算法会把位置吸附到最近的合法停靠点（中间、两端、dismiss 目标），所以结果取决于当前 bounds 与最小尺寸。
- `resetDividerPosition`（行 381）直接用 `getMiddleTarget().position`，这是「精确中间」的可靠写法。
- 加分项：在车机上建议用 `getMiddleTarget` 而不是 `0.5`，避免不同分辨率下 snap 目标不一致。

### Q5：多窗口能力开关在哪？为什么有些车机分屏打不开？

**考点**：`retrieveSettings` 与资源开关。

**答案**：
- `ActivityTaskManagerService.retrieveSettings`（行 877）汇总 `supportsMultiWindow`、`supportsSplitScreenMultiWindow`、`freeformWindowManagement` 等。
- `supportsSplitScreenMultiWindow` 要求短边 ≥ 440dp（`ActivityTaskManager.java` 行 128 / 269）且 `config_supportsSplitScreenMultiWindow` 为 true。
- 最终 `mSupportsSplitScreenMultiWindow`（行 573）在行 933-941 赋值；任一条件不满足就全置 false。
- 加分项：`config_freeformWindowManagement` 默认 false（`config.xml` 行 3640），所以「分屏能开、小窗不能开」是正常的。

### Q6：车机要「固定左右分屏 + 禁止拖动 + 旋转不变」，最小改动集是什么？

**考点**：综合落地。

**答案**：
- 比例与位置：`StageCoordinator.startTasks`（行 362）与 `startTasksWithLegacyTransition`（行 389 起，比例在 482）强制 `splitRatio` 与 `sidePosition`。
- 拖动：`SplitLayout.init` / `update`（行 298 / 319）之后 `setInteractive(false)`。
- 旋转：`SplitLayout.initDividerPosition`（行 260）直接用 `getMiddleTarget`。
- 退出：保留车控或系统的强制退出通道，不能只靠手势。
- 加分项：三处补丁都要放在 `FixedSplitPolicy.enabled()` 分支内，默认关闭，保证可回退。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
