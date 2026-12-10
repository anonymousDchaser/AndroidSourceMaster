# WMS Demo 05：系统栏定制（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/05` ｜ 输入与手势基础：`wms/07`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK + 厂商车机定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayPolicy.java`、`InsetsPolicy.java`、`InsetsSourceProvider.java`、`InsetsStateController.java`、`Session.java`、`WindowState.java`、`ImmersiveModeConfirmation.java`、`SystemGesturesPointerEventListener.java`、`源码根目录\frameworks\base\core\java\android\view\InsetsController.java`、`WindowLayout.java`、`源码根目录\frameworks\base\services\core\java\com\vendor\config\VendorConfig.java`
> 一句话摘要：系统栏不是「一个 View」，而是 **SystemUI 的窗口 + WMS 的 InsetsSource + 应用侧的 InsetsController** 三方共管；应用调 `hide` 只是「请求」，真正决定栏是否可见的是 `InsetsPolicy` 选出的控制目标与 `InsetsSourceProvider` 的 `mServerVisible && mClientVisible`，而窗口 frame 只认服务端的 insets 可见性——这就是「隐藏了状态栏还被顶开」的全部原因。

---

## 一、场景与需求

### 1.1 手机视角：沉浸与手势

手机上的系统栏定制主要是「看视频/玩游戏时临时隐藏，边缘滑动临时唤出」：应用调 `WindowInsetsController.hide`，用户从边缘上滑出现 transient bar，几秒后自动消失。核心体验是**可逆、可临时唤出**。

### 1.2 车机视角：固定条与防误触

车机正好相反，要的是**不可逆、不可唤出**：

- 中控顶部要一条常驻状态条（时间、信号、空调温度），**不允许被任何应用隐藏**；
- 该条**不允许下拉**出通知中心（驾驶中误触代价高）；
- 仪表屏不要任何系统栏，也不要 transient 闪现；
- 倒车影像要全屏，且滑动边缘不能把状态栏/导航栏拉出来。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 隐藏后仍被顶开 | 调了 `hide`，内容仍从状态栏下方开始 | 应用不是 insets 控制目标，请求被丢弃 |
| 隐藏后一滑又出来 | 全屏画面被 transient bar 打断 | `InsetsPolicy.showTransient` 未屏蔽 |
| 禁用了导航键仍能退出 | 导航栏按钮消失但手势仍可用 | 只改了 `disableFlags`，没改手势策略 |
| 固定条被应用盖住 | 应用全屏后状态条不见了 | 应用成了控制目标，或栏被 `hide` |
| 副屏冒出状态栏 | 仪表屏出现时间/信号 | 该屏 trusted，SystemUI 也 attach 了 |
| 沉浸提示气泡 | 首次全屏弹出「向下滑动查看」 | `ImmersiveModeConfirmation` 未关 |
| 下拉仍能拉出通知 | `DISABLE_EXPAND` 没下发或 SystemUI 未消费 | `mLastDisableFlags` 去重后未变化 |

### 1.4 可量化验收指标

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 应用内容顶部 inset | 固定条模式 = 条高，隐藏模式 = 0 | `dumpsys window` 中窗口 frame 与 InsetsState |
| 固定条可见性 | 100% 时间可见 | 连续切换 20 个应用后截图比对 |
| 下拉成功率 | 0 | 从顶部下滑 20 次，通知中心不得展开 |
| transient 闪现 | 0 次 | 全屏应用边缘滑动 20 次 |
| 导航键误触 | 0 次 | 底部三键区域点击 50 次 |
| 沉浸提示 | 0 次 | 首次进入全屏不弹气泡 |

### 1.5 一句话结论

**系统栏定制不是「把 View 隐藏」，而是「决定谁有权控制 insets」**。控制权在 `InsetsPolicy`，表现层在 SystemUI，布局结果在 `WindowLayout`。三者不统一，就会出现「隐藏了但没完全隐藏」。

---

## 二、AOSP 原生实现全景

### 2.1 角色分层

```mermaid
graph TD
    SUI[SystemUI 状态栏与导航栏窗口] --> DP[DisplayPolicy 识别与布局决策]
    DP --> IP[InsetsPolicy 选择控制目标]
    IP --> ISP[InsetsSourceProvider 维护可见性]
    ISP --> IS[InsetsState 每屏一份源集合]
    IS --> WL[WindowLayout 计算窗口 frame]
    APP[应用 InsetsController] --> SESS[Session.updateRequestedVisibilities]
    SESS --> WS[WindowState.mRequestedVisibilities]
    WS --> IP
    IP --> SUI
```

三个关键认知：

1. **系统栏窗口属于 SystemUI 进程**，WMS 只负责「识别类型、决定层级与可见性、把它算进 insets」。类型常量在 `WindowManager.java` 行 1292（`TYPE_STATUS_BAR`）与行 1451（`TYPE_NAVIGATION_BAR`）。
2. **`InsetsState` 是每屏一份的「源集合」**，不是每个窗口一份。`InsetsStateController` 挂在 `DisplayContent` 上，`DisplayContent` 行 649/1110 持有 `mInsetsPolicy`。
3. **应用侧的 `InsetsController` 与服务端的 `InsetsPolicy` 不是一对一**。多个应用窗口可能同时请求，只有被选为控制目标的那一个生效。

### 2.2 系统栏窗口的识别

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java 行 1144-1177
            case TYPE_STATUS_BAR:
                mStatusBar = win;
                final TriConsumer<DisplayFrames, WindowContainer, Rect> gestureFrameProvider =
                        (displayFrames, windowContainer, rect) -> {
                            rect.bottom = rect.top + getStatusBarHeight(displayFrames);
                            final DisplayCutout cutout =
                                    displayFrames.mInsetsState.getDisplayCutout();
                            if (cutout != null) {
                                final Rect top = cutout.getBoundingRectTop();
                                if (!top.isEmpty()) {
                                    rect.bottom = Math.max(rect.bottom,
                                            top.bottom + mDisplayCutoutTouchableRegionSize);
                                }
                            }
                        };
                mDisplayContent.setInsetProvider(ITYPE_STATUS_BAR, win, null);
                mDisplayContent.setInsetProvider(
                        ITYPE_TOP_MANDATORY_GESTURES, win, gestureFrameProvider);
                mDisplayContent.setInsetProvider(ITYPE_TOP_TAPPABLE_ELEMENT, win, null);
                mInsetsSourceWindowsExceptIme.add(win);
                break;
            // ... 导航栏同理：mNavigationBar = win，并注册 ITYPE_NAVIGATION_BAR
```

逐段讲：

- **一个系统栏窗口会注册多个 insets 源**。状态栏注册 `ITYPE_STATUS_BAR`、`ITYPE_TOP_MANDATORY_GESTURES`、`ITYPE_TOP_TAPPABLE_ELEMENT` 三个；这意味着「隐藏状态栏」时，只有 `ITYPE_STATUS_BAR` 的可见性变了，两个手势源可能仍然存在。
- **注册即绑定**。`setInsetProvider(type, win, frameProvider)`（`DisplayContent.java` 行 1372-1399）把源与窗口绑死，之后源的位置由 `frameProvider` 计算，不再走窗口自身布局。
- **`mInsetsSourceWindowsExceptIme` 是「非 IME 的源窗口」集合**，遍历窗口时跳过它们，避免重复计算；导航栏的 frame 还会被 `providedInternalInsets` 再收缩，兼容三键与手势导航共存。

### 2.3 布局决策：disableFlags 与沉浸模式

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java 行 2380-2402
        final int displayId = getDisplayId();
        final int disableFlags = win.getDisableFlags();
        final int opaqueAppearance = updateSystemBarsLw(win, disableFlags);
        final WindowState navColorWin = chooseNavigationColorWindowLw(mNavBarColorWindowCandidate,
                mDisplayContent.mInputMethodWindow, mNavigationBarPosition);
        final boolean isNavbarColorManagedByIme =
                navColorWin != null && navColorWin == mDisplayContent.mInputMethodWindow;
        final int appearance = updateLightNavigationBarLw(win.mAttrs.insetsFlags.appearance,
                navColorWin) | opaqueAppearance;
        final int behavior = win.mAttrs.insetsFlags.behavior;
        final String focusedApp = win.mAttrs.packageName;
        final boolean isFullscreen = !win.getRequestedVisibility(ITYPE_STATUS_BAR)
                || !win.getRequestedVisibility(ITYPE_NAVIGATION_BAR);
        final AppearanceRegion[] statusBarAppearanceRegions =
                new AppearanceRegion[mStatusBarAppearanceRegionList.size()];
        mStatusBarAppearanceRegionList.toArray(statusBarAppearanceRegions);
        if (mLastDisableFlags != disableFlags) {
            mLastDisableFlags = disableFlags;
            final String cause = win.toString();
            callStatusBarSafely(statusBar -> statusBar.setDisableFlags(displayId, disableFlags,
                    cause));
        }
```

- **`disableFlags` 来自焦点窗口的 `LayoutParams`**（`win.getDisableFlags()`），不是系统全局配置；系统侧要强制，只能在这里「或」进去。
- **`mLastDisableFlags != disableFlags` 是去重闸门**，值不变就不会下发，所以「改了属性但界面没动」时要先确认这个值确实变了（`DisplayPolicy.java` 行 333 字段、行 2776-2778 dump）。
- **`isFullscreen` 由「请求可见性」推导**，不是由实际可见性推导；这解释了为什么应用「请求隐藏」但服务端仍按可见处理时，逻辑会出现分叉。

`updateSystemBarsLw`（行 2484-2545）再做三件事：把多窗口/自由窗口下的 `mForceShowSystemBars` 置真（行 2495）、调 `getInsetsPolicy().updateBarControlTarget(win)`（行 2496）、在沉浸模式变化时通知 `ImmersiveModeConfirmation`（行 2545）。

### 2.4 insets 请求链：从应用到服务端

```java
// frameworks/base/services/core/java/com/android/server/wm/Session.java 行 694-704
    @Override
    public void updateRequestedVisibilities(IWindow window, InsetsVisibilities visibilities) {
        synchronized (mService.mGlobalLock) {
            final WindowState windowState = mService.windowForClientLocked(this, window,
                    false /* throwOnError */);
            if (windowState != null) {
                windowState.setRequestedVisibilities(visibilities);
                windowState.getDisplayContent().getInsetsPolicy().onInsetsModified(windowState);
            }
        }
    }
```

客户端侧入口是 `ViewRootInsetsControllerHost.updateRequestedVisibilities`（`ViewRootInsetsControllerHost.java` 行 153-156），它调 `mViewRoot.mWindowSession.updateRequestedVisibilities`；再往上是 `InsetsController.hide`（`InsetsController.java` 行 1010）与 `updateRequestedVisibilities`（行 1434-1452）。

服务端 `InsetsPolicy.onInsetsModified`（行 509-513）只做三件事：

```java
    void onInsetsModified(InsetsControlTarget caller) {
        mStateController.onInsetsModified(caller);
        checkAbortTransient(caller);
        updateBarControlTarget(mFocusedWin);
    }
```

也就是说，**应用的请求只是「更新了 WindowState 上的一个字段」，真正是否生效由 `updateBarControlTarget` 重新选目标后决定**。

### 2.5 控制目标：谁说了算

```java
// frameworks/base/services/core/java/com/android/server/wm/InsetsPolicy.java 行 161-193
    /** Updates the target which can control system bars. */
    void updateBarControlTarget(@Nullable WindowState focusedWin) {
        if (mFocusedWin != focusedWin) {
            abortTransient();
        }
        mFocusedWin = focusedWin;
        final InsetsControlTarget statusControlTarget =
                getStatusControlTarget(focusedWin, false /* fake */);
        final InsetsControlTarget navControlTarget =
                getNavControlTarget(focusedWin, false /* fake */);
        final WindowState notificationShade = mPolicy.getNotificationShade();
        final WindowState topApp = mPolicy.getTopFullscreenOpaqueWindow();
        // ... 省略 onBarControlTargetChanged 的 fake target 计算
        mStatusBar.updateVisibility(statusControlTarget, ITYPE_STATUS_BAR);
        mNavBar.updateVisibility(navControlTarget, ITYPE_NAVIGATION_BAR);
    }
```

`getStatusControlTarget`（行 563-593）的判定顺序决定了「谁有权隐藏状态栏」：

- 有 transient bar 正在显示时，返回 `mDummyControlTarget`（行 565-567）；
- 焦点窗口是通知中心时，返回焦点窗口本身；远程 insets 控制器接管时返回 `mRemoteInsetsControlTarget`；
- **系统栏被强制显示（`areSystemBarsForcedShownLw`）时返回 `null`**，明确不让客户端控制；
- 焦点窗口不是「顶层全屏不透明窗口」且顶层应用隐藏了状态栏时，返回那个顶层应用窗口（行 589-592）；
- 其余情况返回焦点窗口。

**`mDummyControlTarget` 的 `getRequestedVisibility` 走接口默认值 `InsetsState.getDefaultVisibility(type)`**（`InsetsControlTarget.java` 行 45-47），对状态栏/导航栏就是 `true`。所以「把控制目标换成 dummy」等于「把栏钉死为可见，同时骗应用说它仍有控制权」——这是车机固定条最干净的实现点。

### 2.6 可见性的最终计算

```java
// frameworks/base/services/core/java/com/android/server/wm/InsetsSourceProvider.java 行 455-480
    boolean updateClientVisibility(InsetsControlTarget caller) {
        final boolean requestedVisible = caller.getRequestedVisibility(mSource.getType());
        if (caller != mControlTarget || requestedVisible == mClientVisible) {
            return false;
        }
        setClientVisible(requestedVisible);
        return true;
    }

    void onSurfaceTransactionApplied() {
        mIsLeashReadyForDispatching = true;
    }

    void setClientVisible(boolean clientVisible) {
        if (mClientVisible == clientVisible) {
            return;
        }
        mClientVisible = clientVisible;
        if (!mDisplayContent.mLayoutAndAssignWindowLayersScheduled) {
            mDisplayContent.mLayoutAndAssignWindowLayersScheduled = true;
            mDisplayContent.mWmService.mH.obtainMessage(
                    LAYOUT_AND_ASSIGN_WINDOW_LAYERS_IF_NEEDED, mDisplayContent).sendToTarget();
        }
        updateVisibility();
    }
```

配套的 `updateVisibility`（行 493-499）：

```java
    protected void updateVisibility() {
        mSource.setVisible(mServerVisible && (isMirroredSource() || mClientVisible));
        ProtoLog.d(WM_DEBUG_WINDOW_INSETS,
                "InsetsSource updateVisibility for %s, serverVisible: %s clientVisible: %s",
                InsetsState.typeToString(mSource.getType()),
                mServerVisible, mClientVisible);
    }
```

**这两段是「隐藏无效」的第一现场**：`caller != mControlTarget` 直接 `return false`，应用白调。即使调用成功，源是否可见还要与 `mServerVisible` 相与——SystemUI 窗口自己可见时，客户端请求只能让它「不参与 inset」，不能让它消失。

### 2.7 为什么隐藏后窗口仍被顶开

```java
// frameworks/base/core/java/android/view/WindowLayout.java 行 74-86
        // Compute bounds restricted by insets
        final Insets insets = state.calculateInsets(windowBounds, attrs.getFitInsetsTypes(),
                attrs.isFitInsetsIgnoringVisibility());
        final @WindowInsets.Side.InsetsSide int sides = attrs.getFitInsetsSides();
        final int left = (sides & WindowInsets.Side.LEFT) != 0 ? insets.left : 0;
        final int top = (sides & WindowInsets.Side.TOP) != 0 ? insets.top : 0;
        final int right = (sides & WindowInsets.Side.RIGHT) != 0 ? insets.right : 0;
        final int bottom = (sides & WindowInsets.Side.BOTTOM) != 0 ? insets.bottom : 0;
        outDisplayFrame.set(windowBounds.left + left, windowBounds.top + top,
                windowBounds.right - right, windowBounds.bottom - bottom);
```

关键在第三个参数：**`attrs.isFitInsetsIgnoringVisibility()`**。默认 false 时，`InsetsState.calculateInsets`（行 332-345）逐个源调 `source.calculateInsets(frame, ignoreVisibility)`，而 `InsetsSource.calculateInsets` 在 `ignoreVisibility == false` 且 `!isVisible()` 时返回 0。

于是链条闭合：

1. 应用请求 hide → `Session` 写入 `WindowState.mRequestedVisibilities`（行 781、875）；
2. `updateBarControlTarget` 若没把应用选为控制目标，`updateClientVisibility` 早退（行 457）；
3. `mClientVisible` 保持 true → `mSource.setVisible(true)`（行 494）；
4. `WindowLayout` 用 `fitInsetsTypes` 计算，源可见 → top inset 非 0 → 窗口 frame 被顶开。

**注意**：`WindowLayout` 这里**没有**使用 `requestedVisibilities`；它在 `DisplayPolicy.layoutWindowLw`（行 1598-1601）虽然传进去了，但只用于 cutout 分支（`WindowLayout.java` 行 133）。这就是「我明明请求隐藏了，布局还是让位」的源码级答案。

### 2.8 手势与沉浸提示

- `mSystemGestures` 在 `DisplayPolicy.java` 行 245 声明、行 452 创建、行 579 `registerPointerEventListener` 注册。它把边缘滑动翻译成 `onSwipeFromTop/Bottom/Left/Right`（`SystemGesturesPointerEventListener.java` 行 198-208），再由 `DisplayPolicy` 调 `InsetsPolicy.showTransient` 把栏临时拉出来。
- `ImmersiveModeConfirmation` 在行 206 声明、行 634 创建，`immersiveModeChangedLw`（行 166）在沉浸模式变化时决定是否弹「向下滑动查看」气泡；调用点在 `DisplayPolicy.updateSystemBarsLw` 行 2545。它受 `confirmed` 设置项控制（行 76、130）。

### 2.9 车机基线已有的能力：insets-policy 屏蔽名单

本基线 `InsetsPolicy` 已经带厂商逻辑：

```java
// frameworks/base/services/core/java/com/android/server/wm/InsetsPolicy.java 行 197-210
    void showTransient(@InternalInsetsType int[] types, boolean isGestureOnSystemBar) {
        // 读取 VendorConfig 的 insets-policy 段配置的屏蔽包名（且配置非空）时，禁止瞬态
        // 系统栏闪现（滑动 / 边缘触摸均不显示），保证全屏画面不被状态栏/导航栏打断。
        if (isBlockedFullscreenPackage()) {
            Log.d(TAG, "Suppress transient bars for blocked fullscreen package: "
                    + (mFocusedWin == null ? "null" : mFocusedWin.mAttrs.packageName));
            return;
        }
```

`isBlockedFullscreenPackage`（行 240-253）先看 `mHasInsetsPolicyPackages`，再查 `VendorConfig.isInsetsPolicyPackage`（`VendorConfig.java` 行 534）。配置来自 `/vendor/etc/vendor_config.xml` 的 `<insets-policy>` 段（行 103、111；解析在行 201、374-379）。**车机「全屏时禁止滑出系统栏」不需要改代码，只要在 vendor 配置里加包名。** 本篇 Demo 在此之上再解决「固定条」与「防下拉」。

### 2.10 端到端时序

```mermaid
sequenceDiagram
    participant APP as 应用进程
    participant VRI as ViewRootInsetsControllerHost
    participant SESS as Session
    participant WS as WindowState
    participant IP as InsetsPolicy
    participant ISP as InsetsSourceProvider
    participant WL as WindowLayout

    APP->>VRI: WindowInsetsController.hide 状态栏
    VRI->>SESS: updateRequestedVisibilities
    SESS->>WS: setRequestedVisibilities
    SESS->>IP: onInsetsModified
    IP->>IP: updateBarControlTarget 重新选目标
    alt 应用是控制目标
        IP->>ISP: updateClientVisibility
        ISP->>ISP: setVisible 为假
        WL-->>APP: frame 不再让位
    else 应用不是控制目标
        IP-->>ISP: 目标未变 请求被丢弃
        WL-->>APP: frame 仍按可见计算
    end
```

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 应用请求隐藏/显示系统栏 | `InsetsController.java` 行 1010、935 | 每窗口独立请求 |
| 系统侧禁用下拉/按键 | `View.java` 行 3940、3995、4007、4030 | 通过 `disableFlags` 下发 |
| 系统侧钉死状态栏可见 | `InsetsPolicy.java` 行 94-121、行 565-567 | dummy 目标默认请求可见 |
| 全屏应用禁止 transient | `InsetsPolicy.java` 行 197-210 | 已有 vendor 名单机制 |

### 3.2 做不到的，以及为什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 让状态栏不占 insets 却仍可点 | `InsetsSourceProvider.java` 行 494 | 可见性与 frame 绑定，除非改为 overlay 层 |
| 应用自己保证不被顶开 | `WindowLayout.java` 行 79 | frame 只认服务端源可见性 |
| 完全不改 SystemUI 就改栏外观 | 系统栏窗口属于 SystemUI | WMS 只管位置与可见性 |
| 只改 `disableFlags` 就阻止手势退出 | `DisplayPolicy.java` 行 2381 | 手势走 `mSystemGestures` 与导航模式 |
| 阻止所有 transient 而不配名单 | `InsetsPolicy.java` 行 199-205 | 原生没有全局开关 |
| 跨屏统一控制 | 每屏独立 InsetsPolicy | 需要逐屏下发 |

### 3.3 为什么边界在这里

系统栏是「**窗口系统与 SystemUI 的契约**」：WMS 决定「这条栏在哪、多高、是否参与 inset」，SystemUI 决定「里面画什么、按钮怎么响应」。应用只能通过 insets 控制器表达意图，不能直接改栏的可见性——这是为了避免任意应用劫持整屏 UI。

因此车机要做「固定条」，正确姿势不是「让应用别隐藏」，而是**在 WMS 层收回控制权**（dummy 目标）+ **在 SystemUI 层禁止展开**（`DISABLE_EXPAND`），两层各管一段契约。

---

## 四、定制方案设计与选型

| 方案 | 做法 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A 应用侧 | `WindowInsetsController.hide` + `BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE` | 零系统改动 | 每个 App 都要改；一滑就回来 | 手机视频类 App |
| B 系统侧 disableFlags | 叠加 `DISABLE_EXPAND` 与导航键位 | 改一处全系统生效 | 栏仍占位；不阻止隐藏 | 防误触 |
| C 固定顶栏 | dummy 控制目标 + `DISABLE_EXPAND` + 固定高度 | 应用无法隐藏、无法下拉 | 永久占顶部空间 | 中控 |
| D 真沉浸 | 隐藏栏 + vendor insets-policy 屏蔽 transient | 画面最大 | 无系统入口，需保留手势退出 | 倒车影像、DVR |

**车机推荐 C + D 组合**：中控用 C，倒车/仪表用 D；两者共用一份属性，按 displayId 与包名切换。

```mermaid
graph TD
    PROP[属性 persist.sys.wms.demo.systembar] --> POLICY[SystemBarPolicy]
    POLICY --> DP[DisplayPolicy 叠加 disableFlags 与固定高度]
    POLICY --> IP[InsetsPolicy 固定模式返回 dummy 目标]
    POLICY --> XML[vendor vendor_config insets-policy]
    DP --> SUI[SystemUI 状态栏 禁止展开]
    IP --> SUI
    XML --> IP
    SUI --> RESULT[固定条 不可隐藏 不可下拉]
```

影响面：

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| 应用布局 | 顶部永久让位一条 | 全屏应用画面变小 | 只在中控 display 生效 |
| 手势 | 顶部下滑被禁用 | 用户无法看通知 | 提供车机自有通知入口 |
| 沉浸提示 | 不再弹出 | 用户不知道可退出 | 车机本就不需要 |
| 多屏 | 逐屏策略 | 副屏误配 | 按 displayId 白名单 |
| SystemUI 升级 | 依赖 `setDisableFlags` 契约 | 厂商改实现会失效 | 固定 AOSP 接口，不改 SystemUI 私有方法 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.wms.demo.systembar` | 0 | 0 关闭；1 固定顶栏；2 全隐藏；3 仅禁导航键 |
| `persist.sys.wms.demo.systembar.display` | 0 | 生效的 displayId，-1 表示全部 |
| `persist.sys.wms.demo.systembar.height` | 0 | 固定条高度 dp，0 表示用原生高度 |

### 5.2 策略类 SystemBarPolicy

放到 `frameworks/base/services/core/java/com/android/server/wm/SystemBarPolicy.java`。

```java
/*
 * 车机系统栏策略。只读属性，不做 IO 与 binder；
 * 可能被 DisplayPolicy 与 InsetsPolicy 在锁内调用。
 */
package com.android.server.wm;

import android.os.SystemProperties;
import android.view.View;

final class SystemBarPolicy {
    private static final String PROP_MODE = "persist.sys.wms.demo.systembar";
    private static final String PROP_DISPLAY = "persist.sys.wms.demo.systembar.display";
    private static final String PROP_HEIGHT = "persist.sys.wms.demo.systembar.height";

    static final int MODE_OFF = 0;
    static final int MODE_FIXED_TOP = 1;
    static final int MODE_HIDE_ALL = 2;
    static final int MODE_NAV_ONLY = 3;

    private SystemBarPolicy() {}

    static int mode() {
        return SystemProperties.getInt(PROP_MODE, MODE_OFF);
    }

    /** 只对指定屏生效；-1 表示全部屏。 */
    static boolean appliesTo(int displayId) {
        if (mode() == MODE_OFF) {
            return false;
        }
        final int target = SystemProperties.getInt(PROP_DISPLAY, 0);
        return target < 0 || target == displayId;
    }

    static boolean isFixedTopBar(int displayId) {
        return appliesTo(displayId) && mode() == MODE_FIXED_TOP;
    }

    static boolean isHideAll(int displayId) {
        return appliesTo(displayId) && mode() == MODE_HIDE_ALL;
    }

    /**
     * 叠加到 DisplayPolicy 的 disableFlags。
     * 固定条只禁「下拉」；全隐藏额外禁导航键；仅禁导航键模式只动 HOME/BACK/RECENT。
     */
    static int extraDisableFlags(int displayId) {
        if (!appliesTo(displayId)) {
            return 0;
        }
        final int expand = View.STATUS_BAR_DISABLE_EXPAND;
        final int navKeys = View.STATUS_BAR_DISABLE_HOME
                | View.STATUS_BAR_DISABLE_BACK
                | View.STATUS_BAR_DISABLE_RECENT;
        switch (mode()) {
            case MODE_FIXED_TOP:
                return expand;
            case MODE_HIDE_ALL:
                return expand | navKeys
                        | View.STATUS_BAR_DISABLE_NOTIFICATION_ICONS
                        | View.STATUS_BAR_DISABLE_SYSTEM_INFO
                        | View.STATUS_BAR_DISABLE_CLOCK;
            case MODE_NAV_ONLY:
                return navKeys;
            default:
                return 0;
        }
    }

    /** 固定条高度像素；0 表示沿用原生。 */
    static int fixedHeightPx(int displayId) {
        if (!isFixedTopBar(displayId)) {
            return 0;
        }
        final int dp = SystemProperties.getInt(PROP_HEIGHT, 0);
        if (dp <= 0) {
            return 0;
        }
        return (int) (dp * android.util.DisplayMetrics.DENSITY_DEFAULT / 160f);
    }
}
```

### 5.3 DisplayPolicy 补丁：叠加 flags、钉住顶层取值

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java
@@ 行 2381 disableFlags 计算
-        final int disableFlags = win.getDisableFlags();
+        // 厂商定制：叠加系统栏策略；0 时与原生完全一致
+        final int disableFlags = win.getDisableFlags()
+                | SystemBarPolicy.extraDisableFlags(displayId);
@@ 行 1848 topAppHidesStatusBar
     boolean topAppHidesStatusBar() {
+        // 固定条模式：无论应用是否请求隐藏，都认为顶层没有隐藏状态栏，
+        // 这样 mTopIsFullscreen 与旋转动画判定都按「栏可见」处理
+        if (SystemBarPolicy.isFixedTopBar(getDisplayId())) {
+            return false;
+        }
         if (mTopFullscreenOpaqueWindowState == null || mForceShowSystemBars) {
@@ 行 2543 沉浸模式变化
-        boolean newImmersiveMode = isImmersiveMode(win);
+        // 固定条模式下不进入沉浸态，避免弹「向下滑动查看」气泡
+        boolean newImmersiveMode = isImmersiveMode(win)
+                && !SystemBarPolicy.isFixedTopBar(getDisplayId());
```

### 5.4 InsetsPolicy 补丁：收回控制权

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/InsetsPolicy.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/InsetsPolicy.java
@@ 行 563 getStatusControlTarget
     private @Nullable InsetsControlTarget getStatusControlTarget(@Nullable WindowState focusedWin,
             boolean fake) {
         if (!fake && isShowingTransientTypes(Type.statusBars())) {
             return mDummyControlTarget;
         }
+        // 厂商定制：固定顶栏时把控制权交给 dummy。
+        // dummy 的 getRequestedVisibility 返回默认可见，等于「钉死可见 + 骗应用仍有控制权」。
+        if (!fake && SystemBarPolicy.isFixedTopBar(mDisplayContent.getDisplayId())) {
+            return mDummyControlTarget;
+        }
         final WindowState notificationShade = mPolicy.getNotificationShade();
```

为什么选这里而不是改 `InsetsSourceProvider`：

- `getStatusControlTarget` 是「谁有权控制」的唯一出口，改这里不影响导航栏；
- dummy 目标自带 `notifyInsetsControlChanged` 的 alpha 控制（行 96-120），栏不会闪；
- 不碰 `mServerVisible`，SystemUI 窗口本身的生命周期不受影响。

### 5.5 固定条高度

原生高度由 `getStatusBarHeight`（`DisplayPolicy.java` 行 1379-1388）决定：取 `mStatusBar` 的 `LayoutParams.height`，再与 `displayCutoutSafe.top` 取大值。

**最稳的做法是改资源 `config_statusBarHeight`，而不是运行期改返回值**：高度变化会触发所有窗口 relayout，运行期改容易与转屏、分屏竞态。若必须运行期覆盖，在 `getStatusBarHeight` 返回前插入 `SystemBarPolicy.fixedHeightPx(getDisplayId())`，并在返回后触发一次 `DisplayContent` 重新布局，否则会出现「insets 变了、SystemUI 窗口没变」。

### 5.6 厂商配置：禁止 transient

`/vendor/etc/vendor_config.xml`：

```xml
<vendor-config>
    <insets-policy>
        <package name="com.example.nav" />
        <package name="com.example.dvr" />
    </insets-policy>
</vendor-config>
```

命中名单的应用在前台时，`InsetsPolicy.showTransient` 直接 return（行 199-205），边缘滑动不会拉出栏。这是本基线已实现的能力，**不需要改代码**，只需产线写入配置。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/wm/SystemBarPolicy.java` | 新增 | 属性与掩码计算 |
| `.../server/wm/DisplayPolicy.java` | 修改 | 叠加 flags、固定顶层取值、跳过沉浸 |
| `.../server/wm/InsetsPolicy.java` | 修改 | 固定模式返回 dummy 目标 |
| `/vendor/etc/vendor_config.xml` | 修改 | insets-policy 名单 |

```bash
cd /path/to/aosp
source build/envsetup.sh && lunch aosp-userdebug
m services -j16

adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb push vendor/etc/vendor_config.xml /vendor/etc/
adb reboot
```

打开固定条：

```bash
adb shell setprop persist.sys.wms.demo.systembar 1
adb shell setprop persist.sys.wms.demo.systembar.display 0
adb shell setprop persist.sys.wms.demo.systembar.height 48
adb shell stop && adb shell start
```

SELinux：`setprop` 需要 `system_server` 的 `set_prop` 权限；vendor 配置读取需要 `system_server` 对 `/vendor/etc/vendor_config.xml` 的 `r_file_perms`。

---

## 七、验证方法

### 7.1 开关与掩码

```bash
adb shell getprop persist.sys.wms.demo.systembar
adb shell dumpsys window displays | grep -E "mLastDisableFlags|mStatusBar|mNavigationBar"
adb logcat -s SystemBarPolicy
```

预期：`mLastDisableFlags=0x10000`（只有 `DISABLE_EXPAND`）；`mStatusBar` 非空；导航栏存在但按键被禁。

掩码对照（`View.java` 行 3940-4030）：`DISABLE_EXPAND=0x00010000`、`HOME=0x00200000`、`BACK=0x00400000`、`CLOCK=0x00800000`、`RECENT=0x01000000`。

### 7.2 insets 源与控制目标

```bash
adb shell dumpsys window displays | grep -A30 "WindowInsetsStateController"
adb shell dumpsys window displays | grep -A10 "Control map:"
adb shell dumpsys window displays | grep -A10 "InsetsSourceProviders:"
```

预期：`Control map:` 中 `ITYPE_STATUS_BAR ->` 指向 dummy 目标（固定条模式），而非前台应用窗口；`InsetsSourceProviders` 中状态栏源 `visible=true`、`serverVisible=true`。

口径：dump 头来自 `InsetsStateController.dump`（行 370-382），字段含义与 `InsetsSourceProvider.updateVisibility` 的日志（行 494-498）一致。

### 7.3 行为验证

```bash
# 1) 下拉：从顶部下滑，通知中心不得展开
adb shell input swipe 540 5 540 900 300

# 2) 全屏应用：启动一个全屏 App，截图看顶部是否仍有固定条
adb shell am start -n com.example.nav/.MainActivity
adb exec-out screencap -p > /tmp/shot.png

# 3) 沉浸提示：清掉 confirmed 后进全屏，不应弹气泡
adb shell settings put secure immersive_mode_confirmations none

# 4) 导航键：点击底部三键区域，不应触发 HOME/BACK
adb shell input tap 540 1900
```

预期：下拉无反应；截图顶部固定条完整；无气泡；点击底部无跳转。

副屏归属用 `adb shell dumpsys window displays | grep -E "Display: mDisplayId|mStatusBar"` 核对：只有配置的 displayId 段有 `mStatusBar`。若副屏也出现，属 SystemUI 未按 display 过滤，不在本篇范围。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 应用内容仍从栏下开始 | 应用不是控制目标，请求被丢弃 | `Control map` 看 `ITYPE_STATUS_BAR` 指向谁 | 固定条模式属预期；要真隐藏用 MODE_HIDE_ALL |
| 隐藏后一滑又出来 | 未配 insets-policy 名单 | `logcat` 搜 `Suppress transient` | 在 vendor xml 加包名 |
| 下拉仍能展开 | `mLastDisableFlags` 没变或 SystemUI 未消费 | `dumpsys` 看掩码 | 确认 `DISABLE_EXPAND` 已入掩码并重启 framework |
| 固定条被应用盖住 | 应用成了控制目标 | `Control map` | 确认 5.4 补丁命中该 display |
| 固定条高度不对 | 只改了 insets 没改窗口高度 | `dumpsys` 看 status bar frame | 改 `config_statusBarHeight` 或同步 relayout |
| 沉浸气泡仍弹 | `isImmersiveMode` 仍为真 | `logcat` 搜 `ImmersiveModeConfirmation` | 应用 5.3 第三处补丁 |
| 副屏也出现栏 | SystemUI attach 了该 display | `dumpsys window displays` | SystemUI 侧按 display 过滤 |
| 导航键禁用但手势仍退出 | 只改了 flags | 手动滑动测试 | 需同时改导航模式或手势策略 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 永久占位 | 中 | 全屏应用画面变小 | 仅中控生效，仪表/倒车用 MODE_HIDE_ALL |
| 通知不可达 | 高 | 禁下拉后用户看不到通知 | 提供车机自有通知入口或物理按键 |
| 控制权误收回 | 高 | 所有应用都无法隐藏栏 | 只在指定 displayId 生效，默认 -1 不启用 |
| 属性残留 | 中 | persist 跨重启 | 回退脚本显式置 0 |

```bash
adb shell setprop persist.sys.wms.demo.systembar 0
adb shell setprop persist.sys.wms.demo.systembar.height 0
adb shell stop && adb shell start
```

回退必须做到「不改代码也能关」：`SystemBarPolicy.appliesTo` 在 mode 为 0 时返回 false，三处补丁全部退化为原生分支。

---

## 十、延伸问答

### Q1：应用调了 `hide`，为什么窗口还是被状态栏顶开？

**考点**：insets 请求与消费。

**答案**：

- `hide` 只写 `WindowState.mRequestedVisibilities`（`Session.java` 行 696-704、`WindowState.java` 行 875）；
- `InsetsSourceProvider.updateClientVisibility` 要求 `caller == mControlTarget` 才生效（行 455-458），否则直接丢弃；
- 窗口 frame 由 `WindowLayout` 行 79 用 `fitInsetsTypes` 与服务端源可见性计算，**不看 requestedVisibilities**。

**加分项**：所以「应用隐藏无效」有两种：请求被丢、或请求生效但源仍 `mServerVisible`。

### Q2：`mServerVisible` 与 `mClientVisible` 有什么区别？

**考点**：双层可见性。

**答案**：

- `mServerVisible` 由 WMS/SystemUI 侧决定（窗口是否真的可见）；
- `mClientVisible` 由控制目标的请求决定；
- 最终 `mSource.setVisible(mServerVisible && (isMirroredSource() || mClientVisible))`（`InsetsSourceProvider.java` 行 493-494）。

**加分项**：镜像源（如副屏镜像主屏）忽略 client 请求，因为源与另一块屏共享。

### Q3：车机要把状态栏做成「顶部固定条 + 不可下拉」，最小改动是什么？

**考点**：固定条实现。

**答案**：

- `getStatusControlTarget` 在固定模式返回 `mDummyControlTarget`（`InsetsPolicy.java` 行 563-567 之后），应用无法隐藏；
- `disableFlags` 叠加 `STATUS_BAR_DISABLE_EXPAND`（`View.java` 行 3940），SystemUI 不展开通知中心；
- `topAppHidesStatusBar` 返回 false（`DisplayPolicy.java` 行 1848），旋转与全屏判定按「栏可见」处理。

**加分项**：dummy 的 `getRequestedVisibility` 默认返回 `InsetsState.getDefaultVisibility`（`InsetsControlTarget.java` 行 45-47），所以栏一定可见。

### Q4：为什么「隐藏状态栏」之后，边缘一滑又出来了？

**考点**：transient bar。

**答案**：

- `mSystemGestures` 把顶部下滑翻译成 `onSwipeFromTop`（`SystemGesturesPointerEventListener.java` 行 198-208）；
- `DisplayPolicy` 调 `InsetsPolicy.showTransient`，把栏临时显示（`InsetsPolicy.java` 行 197）；
- 本基线已有 `insets-policy` 名单，命中时直接 return（行 199-205）。

**加分项**：名单来自 `/vendor/etc/vendor_config.xml`，是产线可配的，不需要改代码。

### Q5：多屏车机怎么让仪表屏完全没有系统栏？

**考点**：多屏 + 装饰。

**答案**：

- 窗口层：Provider 里对该屏不建装饰区（`DisplayAreaPolicy.java` 行 110-113 的 `isTrusted` 分支）；
- SystemUI 层：按 display 过滤，不 attach 状态栏/导航栏；
- 策略层：`SystemBarPolicy` 的 `display` 属性按屏下发不同模式；
- 验证层：`dumpsys window displays` 每屏窗口列表 + `Control map`。

**加分项**：只做 WMS 不做 SystemUI，会出现「没有 insets 源但有窗口」的半成品状态，表现为栏在但内容不避让。

---

> **与其它文档的衔接**：多屏任务归属见 `wms/demos/04_multidisplay`；转场与 remote animation 见 `wms/demos/06_transition`；输入区域与手势分发见 `wms/demos/07_touch_region`；SystemUI 侧实现不在本篇范围。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
