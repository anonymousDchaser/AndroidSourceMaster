# Demo 02：置顶与焦点管控（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/` 窗口层级与输入焦点
> 前置阅读：`wms/demos/01_global_watermark`（层号与输入豁免的基础）
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`.../wm/WindowState.java`、`.../wm/DisplayContent.java`、`.../wm/InputMonitor.java`、`.../wm/WindowManagerService.java`、`.../wm/DisplayPolicy.java`、`.../policy/WindowManagerPolicy.java`、`.../wm/Task.java`、`core/java/android/view/WindowManager.java`
> 一句话摘要：**置顶是「层号」问题，焦点是「候选窗口」问题**——层号由 `mBaseLayer` 与策略表决定，焦点由 `DisplayContent.mCurrentFocus` 与 `InputMonitor` 下发决定；两者可以独立控制，也必须分别验证。

---

## 一、场景与需求

### 1.1 手机视角：防劫持与系统级常驻

| 场景 | 诉求 | 失败表现 |
|---|---|---|
| 支付确认页 | 不能被第三方 overlay 盖住 | 用户看到假界面，输入真密码 |
| 权限弹窗 | 必须在最上层且可点击 | 被悬浮窗遮挡，用户无法授权 |
| 录屏指示 | 常驻但不能抢焦点 | 一加窗，输入法就消失 |
| 系统升级提示 | 高于普通应用、低于锁屏 | 锁屏上弹窗泄露信息 |

手机侧的「置顶」多半是**安全对抗**：既要保证系统窗口压得住第三方，又不能给第三方留「无限置顶」的后门。

### 1.2 车机 / DVR 视角：安全件必须「永远在最前」

| 诉求 | 量化目标 | 原因 |
|---|---|---|
| 倒车影像置顶 | 挂 R 挡 500ms 内可见 | 安全法规与用户体验 |
| ADAS 告警置顶 | 告警出现到可见 ≤ 200ms | 功能安全 |
| 告警可操作 | 焦点在告警窗口 | 方控、语音要能确认 |
| 导航不被盖 | 非安全件不得高于导航 | 驾驶信息优先级 |
| 仪表独立 | 中控置顶不影响仪表 | 多屏各自有焦点 |
| 可回退 | 属性关闭即恢复原生 | 售后与验收 |

车机的矛盾点：**「永远置顶」与「永远拿焦点」不能靠一个开关解决**。层号高只保证可见，焦点还取决于 `canReceiveKeys` 与焦点查找顺序；反过来，焦点在某个窗口也不代表它可见。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 加了 overlay 仍被盖 | 状态栏、锁屏仍在上面 | 层号低于 15 / 17 |
| 置顶窗口拿不到焦点 | 方控无效、语音无响应 | `FLAG_NOT_FOCUSABLE` 或宿主不可获焦 |
| 抢焦点导致输入法异常 | 弹窗一出，键盘消失 | 弹窗可获焦且层级高于 IME |
| 多屏只有一块生效 | 副屏焦点仍在应用 | `mTopFocusedDisplayId` 只指一块屏 |
| 一加窗就全屏卡顿 | 每帧重新布局 | 置顶窗口触发了 `requestLayout` 风暴 |
| 车机开机顺序错 | 告警被导航盖 | 启动时序与层号共同决定 |

### 1.4 验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| T1 | 置顶可见 | 目标窗口在截图最上层 | 100% |
| T2 | 层级正确 | `dumpsys window` 中 `mBaseLayer` | 高于目标对手 |
| T3 | 焦点命中 | `mCurrentFocus` 等于目标窗口 | 100% |
| T4 | 输入可达 | 目标窗口按键/触摸有响应 | 100% |
| T5 | 不误伤 | 非目标应用焦点切换正常 | 0 次异常 |
| T6 | 多屏隔离 | 副屏焦点不受影响 | 100% |
| T7 | 切窗时延 | 告警出现到焦点切换 | ≤ 200ms |
| T8 | 回退 | 属性关闭后行为等价原生 | 完全一致 |

T2 与 T3 必须分开测：层号高不代表焦点在它身上，焦点在它身上也不代表它没被更高层盖住。

### 1.5 一句话结论

**置顶与焦点是两条独立链路**：置顶改 `mBaseLayer` 或窗口类型，焦点改 `DisplayContent.mCurrentFocus` 与 `InputMonitor` 下发；任何「只改一处就以为搞定」的方案，都会在车机上以「看得见但按不动」或「按得动但看不见」的形式翻车。

---

## 二、AOSP 原生实现全景

### 2.1 角色分层

```mermaid
graph TD
    TYPE["窗口类型与权限"] --> POLICY["WindowManagerPolicy 层索引"]
    POLICY --> BASE["WindowState mBaseLayer"]
    BASE --> TREE["DisplayArea 树与 assignChildLayers"]
    TREE --> SF["SurfaceFlinger 合成顺序"]
    VIS["可见性与 canReceiveKeys"] --> FIND["DisplayContent findFocusedWindow"]
    FIND --> CUR["mCurrentFocus"]
    CUR --> IM["InputMonitor updateInputFocusRequest"]
    IM --> DISP["InputDispatcher 焦点窗口"]
    TOP["RootWindowContainer mTopFocusedDisplayId"] --> FIND
```

这张图要记住两条竖线：左边是「画在哪」，右边是「谁收键」。两条线只在 `WindowState` 这个对象上交汇，彼此没有因果关系。

### 2.2 端到端时序（一次焦点切换）

```mermaid
sequenceDiagram
    participant APP as 目标应用
    participant WMS as WindowManagerService
    participant DC as DisplayContent
    participant IM as InputMonitor
    participant ID as InputDispatcher

    APP->>WMS: relayout 或 addWindow
    WMS->>DC: requestLayout 与 updateFocusedWindowLocked
    DC->>DC: findFocusedWindow 自顶向下扫描
    DC->>DC: 命中 canReceiveKeys 的窗口
    DC->>DC: mCurrentFocus 赋值
    DC->>IM: setInputFocusLw
    IM->>IM: updateInputWindowsLw
    IM->>IM: updateInputFocusRequest
    IM->>ID: setFocusedWindow 提交事务
    ID-->>APP: 按键事件送达
```

关键点：`mCurrentFocus` 在 WMS 内部先变，`InputDispatcher` 的焦点后变；两者之间隔着一次 SurfaceControl 事务。所以「dumpsys window 已经显示新焦点，但按键还发给旧窗口」是正常的瞬态。

### 2.3 源码点 1：层索引表决定「谁能盖谁」

```java
// frameworks/base/services/core/java/com/android/server/policy/WindowManagerPolicy.java 行 506-538
        if (type >= FIRST_APPLICATION_WINDOW && type <= LAST_APPLICATION_WINDOW) {
            return APPLICATION_LAYER;
        }

        switch (type) {
            case TYPE_WALLPAPER:
                // wallpaper is at the bottom, though the window manager may move it.
                return  1;
            case TYPE_PRESENTATION:
            case TYPE_PRIVATE_PRESENTATION:
            case TYPE_DOCK_DIVIDER:
            case TYPE_QS_DIALOG:
            case TYPE_PHONE:
                return  3;
            case TYPE_SEARCH_BAR:
                return  4;
            case TYPE_INPUT_CONSUMER:
                return  5;
            case TYPE_SYSTEM_DIALOG:
                return  6;
            case TYPE_TOAST:
                // toasts and the plugged-in battery thing
                return  7;
            case TYPE_PRIORITY_PHONE:
                // SIM errors and unlock.  Not sure if this really should be in a high layer.
                return  8;
            case TYPE_SYSTEM_ALERT:
                // like the ANR / app crashed dialogs
                return  canAddInternalSystemWindow ? 12 : 9;
            case TYPE_APPLICATION_OVERLAY:
                return  11;
```

后续 case（同一函数，行 536-600）继续给出：`TYPE_INPUT_METHOD` 13、`TYPE_INPUT_METHOD_DIALOG` 14、`TYPE_STATUS_BAR` 15、`TYPE_STATUS_BAR_ADDITIONAL` 16、`TYPE_NOTIFICATION_SHADE` 17、`TYPE_KEYGUARD_DIALOG` 19、`TYPE_SYSTEM_OVERLAY` 23、`TYPE_NAVIGATION_BAR` 24、`TYPE_SYSTEM_ERROR` 27、`TYPE_ACCESSIBILITY_OVERLAY` 31、`TYPE_SECURE_SYSTEM_OVERLAY` 33。

这张表的三个含义：

1. **`APPLICATION_LAYER = 2`**（`WindowManagerPolicyConstants.java` 行 191），所以所有应用窗口都在 21000，谁在上只看 `Task` 顺序与 `mSubLayer`。
2. **`TYPE_APPLICATION_OVERLAY` 只有 11**，低于状态栏 15、锁屏 17、输入法 13。第三方 overlay 想「盖住一切」在类型层面就不成立。
3. **`TYPE_SYSTEM_ALERT` 分两种层号**：有 `INTERNAL_SYSTEM_WINDOW` 时 12，没有时 9。这也是「系统 App 的弹窗比第三方高」的根因。

### 2.4 源码点 2：`mBaseLayer` 与 `mSubLayer`

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 1194-1216
        if (mAttrs.type >= FIRST_SUB_WINDOW && mAttrs.type <= LAST_SUB_WINDOW) {
            // The multiplier here is to reserve space for multiple
            // windows in the same type layer.
            mBaseLayer = mPolicy.getWindowLayerLw(parentWindow)
                    * TYPE_LAYER_MULTIPLIER + TYPE_LAYER_OFFSET;
            mSubLayer = mPolicy.getSubWindowLayerFromTypeLw(a.type);
            mIsChildWindow = true;

            mLayoutAttached = mAttrs.type !=
                    WindowManager.LayoutParams.TYPE_APPLICATION_ATTACHED_DIALOG;
            mIsImWindow = parentWindow.mAttrs.type == TYPE_INPUT_METHOD
                    || parentWindow.mAttrs.type == TYPE_INPUT_METHOD_DIALOG;
            mIsWallpaper = parentWindow.mAttrs.type == TYPE_WALLPAPER;
        } else {
            // The multiplier here is to reserve space for multiple
            // windows in the same type layer.
            mBaseLayer = mPolicy.getWindowLayerLw(this)
                    * TYPE_LAYER_MULTIPLIER + TYPE_LAYER_OFFSET;
            mSubLayer = 0;
            mIsChildWindow = false;
            mLayoutAttached = false;
            mIsImWindow = mAttrs.type == TYPE_INPUT_METHOD
                    || mAttrs.type == TYPE_INPUT_METHOD_DIALOG;
            mIsWallpaper = mAttrs.type == TYPE_WALLPAPER;
        }
```

`mBaseLayer` 与 `mSubLayer` 都是 `final`（行 322-323），在构造期一次算定：

| 字段 | 含义 | 变化时机 |
|---|---|---|
| `mBaseLayer` | 主层号，`层索引 * 10000 + 1000` | 窗口创建时，之后不变 |
| `mSubLayer` | 子窗口相对层，可正可负 | 子窗口创建时 |

子窗口排序用 `mSubLayer` 比较（行 762-763），同层窗口插入顺序用 `mBaseLayer` 比较（`WindowToken.java` 行 281）。**这意味着运行期想「提权」只能改类型重建窗口，改属性无效**——因为 `mBaseLayer` 是 final。

### 2.5 源码点 3：`assignChildLayers` 决定子窗口的相对层

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 5864-5894
    public void assignChildLayers(Transaction t) {
        // The surface of the main window might be preserved. So the child window on top of the main
        // window should be also on top of the preserved surface.
        int layer = PRESERVED_SURFACE_LAYER + 1;
        for (int i = 0; i < mChildren.size(); i++) {
            final WindowState w = mChildren.get(i);

            // APPLICATION_MEDIA_OVERLAY needs to go above APPLICATION_MEDIA
            // while they both need to go below the main window. However, the
            // relative layering of multiple APPLICATION_MEDIA/OVERLAY has never
            // been defined and so we can use static layers and leave it that way.
            if (w.mAttrs.type == TYPE_APPLICATION_MEDIA) {
                if (mWinAnimator.hasSurface()) {
                    w.assignRelativeLayer(t, mWinAnimator.mSurfaceController.mSurfaceControl, -2);
                } else {
                    w.assignLayer(t, -2);
                }
            } else if (w.mAttrs.type == TYPE_APPLICATION_MEDIA_OVERLAY) {
                if (mWinAnimator.hasSurface()) {
                    w.assignRelativeLayer(t, mWinAnimator.mSurfaceController.mSurfaceControl, -1);
                } else {
                    w.assignLayer(t, -1);
                }
            } else {
                w.assignLayer(t, layer);
            }
            w.assignChildLayers(t);
            layer++;
        }
    }
```

这段解释了一个常见疑问：**为什么给主窗口加 `SurfaceView` 后，`SurfaceView` 会盖住同应用的普通 View，却盖不住别的应用**。`SurfaceView` 是子窗口，`assignChildLayers` 从 `PRESERVED_SURFACE_LAYER + 1` 开始逐个 +1，它的层号是相对主窗口的，出了这个窗口的 `SurfaceControl` 子树就不再生效。

`assignLayer` 本身只改 SurfaceControl 的层（`WindowContainer.java` 行 2462-2472），并且在转场动画期间会直接 return（行 2465），所以「动画中改层无效」也是预期行为。

### 2.6 源码点 4：焦点查找是「自顶向下第一个能收键的窗口」

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java 行 3628-3668
    boolean updateFocusedWindowLocked(int mode, boolean updateInputWindows,
            int topFocusedDisplayId) {
        WindowState newFocus = findFocusedWindowIfNeeded(topFocusedDisplayId);
        if (mCurrentFocus == newFocus) {
            return false;
        }
        // ... IME 窗口变化时 computeImeTarget 重算，并在必要时 assignWindowLayers
        // ... 若 IME 层叠目标变化，会再次调用 findFocusedWindowIfNeeded

        ProtoLog.d(WM_DEBUG_FOCUS_LIGHT, "Changing focus from %s to %s displayId=%d Callers=%s",
                mCurrentFocus, newFocus, getDisplayId(), Debug.getCallers(4));

        Slog.w(TAG_WM, "Changing focus from " + mCurrentFocus + " to " + newFocus
                + " displayId=" + getDisplayId() + " Callers=" + Debug.getCallers(4));

        final WindowState oldFocus = mCurrentFocus;
        mCurrentFocus = newFocus;

        if (newFocus != null) {
            mWinAddedSinceNullFocus.clear();
            mWinRemovedSinceNullFocus.clear();

            if (newFocus.canReceiveKeys()) {
                // Displaying a window implicitly causes dispatching to be unpaused.
                newFocus.mToken.paused = false;
            }
        }
```

三个要点：

1. `findFocusedWindowIfNeeded`（行 3598-3601）与 `findFocusedWindow`（行 3603-3613）只在 `mPerDisplayFocusEnabled` 或 `topFocusedDisplayId == INVALID_DISPLAY` 时真正找；否则返回 null。这是多屏焦点隔离的开关。
2. 找的方法就是 `forAllWindows(mFindFocusedWindow, true)`（行 3606），自顶向下，第一个返回 true 的窗口胜出。
3. IME 变化会**重算一次**（行 3649），因为输入法窗口可能改变层级目标。

`mFindFocusedWindow`（行 737 起）的第一道门槛是 `canReceiveKeys()`；对非 Activity 窗口没有额外拒绝分支，所以系统级 overlay 只要可收键、层级够高，就能成为 `mCurrentFocus`。

### 2.7 源码点 5：焦点如何下发给 InputDispatcher

```java
// frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java 行 420-465
        final IBinder focusToken = focus != null ? focus.mInputChannelToken : null;
        if (focusToken == null) {
            // ... recents 动画输入消费者持有焦点时直接 return，此处省略
            if (mDisplayContent.mFocusedApp != null && mInputFocus != null) {
                ProtoLog.v(WM_DEBUG_FOCUS_LIGHT, "App %s is focused,"
                        + " but the window is not ready. Start a transaction to remove focus from"
                        + " the window of non-focused apps.",
                        mDisplayContent.mFocusedApp.getName());
                EventLog.writeEvent(LOGTAG_INPUT_FOCUS, "Requesting to set focus to null window",
                        "reason=UpdateInputWindows");
                mInputTransaction.removeCurrentInputFocus(mDisplayId);
            }
            mInputFocus = null;
            return;
        }

        if (!focus.mWinAnimator.hasSurface() || !focus.mInputWindowHandle.isFocusable()) {
            ProtoLog.v(WM_DEBUG_FOCUS_LIGHT, "Focus not requested for window=%s"
                    + " because it has no surface or is not focusable.", focus);
            mInputFocus = null;
            return;
        }

        requestFocus(focusToken, focus.getName());
    }

    private void requestFocus(IBinder focusToken, String windowName) {
        if (focusToken == mInputFocus) {
            return;
        }

        mInputFocus = focusToken;
        mInputTransaction.setFocusedWindow(mInputFocus, windowName, mDisplayId);
```

这条链的入口是 `updateInputFocusRequest`（行 398），它取的是 `mDisplayContent.mCurrentFocus`（行 399）。也就是说：**WMS 先决定 `mCurrentFocus`，InputMonitor 只是执行者**。想改焦点，改 `mCurrentFocus` 的来源（`findFocusedWindow`）比改 `InputMonitor` 更有效。

两个容易踩的坑：

- `focus.mWinAnimator.hasSurface()` 为 false 时不会请求焦点。窗口刚 add、首帧未出时，焦点会被清空。
- `setFocusedWindow` 走的是 `mInputTransaction`（SurfaceControl 事务），不是旧的 `InputDispatcher.setInputWindows` 全量列表。

> **A13 版本核实**：本基线 `WindowManagerService.java` 中**没有** `mFocusedWindow` 字段，焦点是 per-display 的 `DisplayContent.mCurrentFocus`（行 528）与 `mFocusedApp`（行 535）；顶层屏由 `RootWindowContainer.mTopFocusedDisplayId`（行 209）记录。`WindowInfosListener` 在本基线只被 `AccessibilityWindowsPopulator`（行 53）继承，用于**读取**窗口信息，不是 WMS 下发输入焦点的写路径；写路径是 `InputMonitor.setInputWindowInfoIfNeeded`（行 644）。网文说「A13 焦点全走 WindowInfosListener」不准确。

### 2.8 `mTopFocusedDisplayId` 与多屏焦点

`RootWindowContainer` 记录当前顶层焦点屏：

```java
// frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java 行 496-507
        if (mTopFocusedDisplayId != topFocusedDisplayId) {
            mTopFocusedDisplayId = topFocusedDisplayId;
            ...
        }
        final DisplayContent dc = getDisplayContent(mTopFocusedDisplayId);
```

字段定义在行 209：`private int mTopFocusedDisplayId = INVALID_DISPLAY;`。多屏车机里，只有「顶层焦点屏」的窗口能通过 `canReceiveKeys` 的最后一道判断（`WindowState.java` 行 3303-3305：`fromUserTouch || display.isOnTop() || display.isTrusted()`）。所以「副屏置顶窗口拿不到按键」通常不是层号问题，而是它不在顶层焦点屏。

### 2.9 原生 `alwaysOnTop` 的真实边界

`ActivityOptions.setTaskAlwaysOnTop`（`core/java/android/app/ActivityOptions.java` 行 1699）确实存在，但它不是「万能置顶」。`Task.onConfigurationChangedInner`（`Task.java` 行 2008-2015）只做一件事：在 alwaysOnTop 状态变化时 `taskDisplayArea.positionChildAt(POSITION_TOP, this, false)`；注释明确写着「always on top is only on when the root task is freeform or pinned」。也就是说，**分屏、全屏任务不适用**；任务内部排序由 `getAdjustedChildPosition`（行 2529-2532）把非 always-on-top 子任务压到下面，但这也只在同一 `Task` 内生效，压不过状态栏。

---

## 三、原生能力边界

### 3.1 能做到的

- 用类型表内的系统类型获得高于应用、高于状态栏的层号（安全类里最高是 `TYPE_SECURE_SYSTEM_OVERLAY` 33；35 是 `TYPE_POINTER` 鼠标指针，不用于内容显示）。
- 用 `FLAG_NOT_FOCUSABLE` 的清除让窗口成为焦点候选；车机系统 App 可稳定获得按键。
- 用 `TYPE_SYSTEM_ALERT` + `INTERNAL_SYSTEM_WINDOW` 把弹窗放到 12 层，高于第三方 overlay 的 11。
- 用 `alwaysOnTop` 让 freeform/pinned 任务在其父容器内保持最上。
- 用 `mTopFocusedDisplayId` 控制哪块屏接收按键。

### 3.2 做不到的

- **纯 API 无法保证「任何情况下都拿焦点」**：锁屏、系统错误弹窗、`TYPE_SECURE_SYSTEM_OVERLAY` 都可能抢走；`mCurrentFocus` 始终是「自顶向下第一个能收键的窗口」。
- **纯 API 无法让应用窗口盖住状态栏**：应用层恒为 2。
- **`alwaysOnTop` 不能跨窗口体系**：只在 freeform/pinned 任务内生效（`Task.java` 行 2010）。
- **改属性无法改层号**：`mBaseLayer` 是 final，运行期只能重建窗口。
- **多屏不能共享焦点**：一块屏的 `mCurrentFocus` 与顶层屏判定是分开的。

### 3.3 为什么边界在这里

层号是「类型 → 层索引」的静态映射（`getWindowLayerFromTypeLw`，行 500-600），没有「按包名」分支；焦点是「可见性 + flag + 顶层屏」的布尔与，没有「业务优先级」。AOSP 把「谁更重要」交给类型系统与 Activity 栈，而不是交给应用声明。因此车机的「永远置顶 + 永远焦点」必须做**系统侧策略**，不能指望 App 自己声明。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：置顶手段

| 方案 | 做法 | 层号上限 | 风险 | 结论 |
|---|---|---|---|---|
| A 换高类型 | 用 `TYPE_SYSTEM_ERROR` / `TYPE_SECURE_SYSTEM_OVERLAY` | 27 / 33 | 需签名权限，可能盖住锁屏 | 安全件可用 |
| B 改策略表 | 在 `PhoneWindowManager.getWindowLayerLw` 为指定包返回高索引 | 可到 max | 影响全局，需重建窗口 | 车机定制首选 |
| C Surface 叠加 | 挂 Display Overlays | 最高 | 只可见、不收键 | 仅提示类 |
| D alwaysOnTop | `ActivityOptions.setTaskAlwaysOnTop` | 任务内 | 仅 freeform/pinned | 小窗场景 |

### 4.2 方案对比二：焦点手段

| 方案 | 做法 | 生效点 | 风险 |
|---|---|---|---|
| A flag 纪律 | 清除 `FLAG_NOT_FOCUSABLE` | `canReceiveKeys` 行 3293 | 仍可能被更高层抢 |
| B 强制候选 | patch `findFocusedWindow` 返回指定窗口 | `DisplayContent.java` 行 3603 | 可能绕过敏捷与 IME 逻辑 |
| C 拒绝他人 | 在 `mFindFocusedWindow` 中跳过非白名单 | 行 737 | 容易误伤系统窗口 |
| D 改 InputMonitor | 拦截 `requestFocus` | 行 458 | 只改下发，不改 `mCurrentFocus`，会不一致 |

选 **B + A**：A 保证窗口「有资格」，B 保证「有资格时优先」。D 不选，因为 `mCurrentFocus` 与 `mInputFocus` 会分叉，dumpsys 与真实按键对不上。

### 4.3 选定架构

```mermaid
graph TD
    PROP["属性 persist.sys.wms.demo.focus_mode"] --> POL["WmsFocusPolicy"]
    POL --> LAYER["PhoneWindowManager getWindowLayerLw 提层"]
    POL --> FIND["DisplayContent findFocusedWindow 强制候选"]
    FIND --> CUR["mCurrentFocus"]
    CUR --> IM["InputMonitor 正常下发"]
    POL --> WHITE["包名与窗口名白名单"]
    WHITE --> LAYER
    WHITE --> FIND
```

### 4.4 影响面分析

| 影响面 | 变化 | 风险 |
|---|---|---|
| 层级 | 目标窗口层号提升到 max-1 | 高，可能盖住锁屏/错误弹窗 |
| 焦点 | 目标窗口优先成为 `mCurrentFocus` | 高，可能打断 IME |
| 输入 | 仍走原生下发，只是候选变了 | 中 |
| 多屏 | 策略按 display 生效 | 低 |
| 回退 | 属性关闭后等价原生 | 无 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.wms.demo.focus_mode` | 0 | 0 关闭，1 仅提层，2 提层 + 强制焦点 |
| `persist.sys.wms.demo.focus_pkg` | 空 | 目标包名，逗号分隔 |
| `persist.sys.wms.demo.focus_title` | 空 | 目标窗口 title，逗号分隔 |
| `persist.sys.wms.demo.focus_max_layer` | 34 | 提层后的层索引，默认 34 |

### 5.2 新增 `WmsFocusPolicy.java`

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/WmsFocusPolicy.java
package com.android.server.wm;

import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.ArraySet;
import android.util.Slog;

/** 车机置顶与焦点策略：按包名与窗口名白名单，默认关闭。public 供 policy 包调用。 */
public final class WmsFocusPolicy {
    private static final String TAG = "WmsFocusPolicy";
    private final ArraySet<String> mPkgs = new ArraySet<>();
    private final ArraySet<String> mTitles = new ArraySet<>();
    private String mRawPkg;
    private String mRawTitle;

    public int mode() {
        return SystemProperties.getInt("persist.sys.wms.demo.focus_mode", 0);
    }

    public int layerFor() {
        return SystemProperties.getInt("persist.sys.wms.demo.focus_max_layer", 34);
    }

    private void refresh() {
        String pkg = SystemProperties.get("persist.sys.wms.demo.focus_pkg", "");
        String title = SystemProperties.get("persist.sys.wms.demo.focus_title", "");
        if (!pkg.equals(mRawPkg)) {
            mRawPkg = pkg;
            mPkgs.clear();
            for (String s : pkg.split(",")) if (!TextUtils.isEmpty(s.trim())) mPkgs.add(s.trim());
        }
        if (!title.equals(mRawTitle)) {
            mRawTitle = title;
            mTitles.clear();
            for (String s : title.split(",")) if (!TextUtils.isEmpty(s.trim())) mTitles.add(s.trim());
        }
    }

    /** 只对白名单窗口提层，且只在 mode 大于 0 时生效。 */
    public boolean shouldElevate(WindowState w) {
        if (mode() <= 0 || w == null) return false;
        refresh();
        if (mPkgs.contains(w.getOwningPackage())) return true;
        return w.getAttrs().getTitle() != null && mTitles.contains(w.getAttrs().getTitle().toString());
    }

    /** 只在 mode 等于 2 时强制焦点，且窗口必须可收键。 */
    public WindowState forcedWindow(DisplayContent dc) {
        if (mode() < 2) return null;
        refresh();
        final WindowState[] out = new WindowState[1];
        dc.forAllWindows(w -> {
            if (out[0] == null && w.canReceiveKeys() && shouldElevate(w)) out[0] = w;
        }, true /* traverseTopToBottom */);
        if (out[0] != null) Slog.d(TAG, "force focus to " + out[0]);
        return out[0];
    }
}
```

`getOwningPackage`（`WindowState.java` 行 1392）与 `canReceiveKeys`（行 3276）都是已核实 API；`forAllWindows(Consumer, boolean)` 来自 `WindowContainer.java` 行 1629。

### 5.3 补丁一：提层（`PhoneWindowManager`）

```diff
--- a/frameworks/base/services/core/java/com/android/server/policy/PhoneWindowManager.java
+++ b/frameworks/base/services/core/java/com/android/server/policy/PhoneWindowManager.java
@@ 类内新增字段 @@
+    private final com.android.server.wm.WmsFocusPolicy mFocusPolicy =
+            new com.android.server.wm.WmsFocusPolicy();
@@ 覆盖接口默认实现 @@
+    @Override
+    public int getWindowLayerLw(com.android.server.wm.WindowState win) {
+        if (mFocusPolicy.shouldElevate(win)) {
+            return Math.min(mFocusPolicy.layerFor(), getMaxWindowLayer() - 1);
+        }
+        return WindowManagerPolicy.super.getWindowLayerLw(win);
+    }
```

为什么必须覆盖 `getWindowLayerLw` 而不是直接改 `mBaseLayer`：后者是 final（`WindowState.java` 行 322），只能构造期赋值；而 `getWindowLayerLw` 恰好是构造期调用的（行 1212）。属性必须在窗口 add 之前设好，否则已存在的窗口不会变层。

`getMaxWindowLayer()` 在 `WindowManagerPolicy.java` 行 618-620，默认返回 36；它的注释要求「max 必须高于 `getWindowLayerFromTypeLw` 能返回的最大值」，所以补丁用 `getMaxWindowLayer() - 1 = 35` 作为上限。

### 5.4 补丁二：强制焦点（`DisplayContent`）

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java
@@ 行 3603 findFocusedWindow 内 @@
     WindowState findFocusedWindow() {
         mTmpWindow = null;
 
         forAllWindows(mFindFocusedWindow, true /* traverseTopToBottom */);
 
+        // 厂商定制：车机安全件优先。仅 mode=2 且白名单窗口可收键时生效
+        final WindowState forced = mWmService.mFocusPolicy.forcedWindow(this);
+        if (forced != null) {
+            return forced;
+        }
         if (mTmpWindow == null) {
```

这比改 `InputMonitor` 更安全：`mCurrentFocus` 与 `mInputFocus` 仍然一致，`dumpsys window` 与真实按键不会分叉。代价是绕过了「自顶向下第一个可收键」的排序，必须确保白名单足够窄。

### 5.5 补丁三：WMS 持有策略对象

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
@@ 行 642 字段区 @@
     Watermark mWatermark;
+    final WmsFocusPolicy mFocusPolicy = new WmsFocusPolicy();
```

`WmsFocusPolicy` 与 `WindowManagerService` 同包，包可见即可；`DisplayContent` 通过 `mWmService.mFocusPolicy` 访问。

### 5.6 车机「关键窗口永远置顶 + 永远拿焦点」的落地顺序

1. 开机时由 SystemUI 或车控服务先 `setprop` 白名单（在目标窗口 add 之前）。
2. 目标窗口用 `TYPE_SYSTEM_ALERT`（系统签名）或普通应用窗口 + 提层补丁；不要用 `TYPE_APPLICATION_OVERLAY`，因为层号与权限都不占优。
3. 清除 `FLAG_NOT_FOCUSABLE`，保留 `FLAG_NOT_TOUCH_MODAL` 视需求而定；若窗口是全屏安全提示，通常不需要 `NOT_TOUCH_MODAL`。
4. 挂 R 挡时先 `addView`，再 `setprop` 切 mode；退出时先降 mode 再 `removeView`，避免「白名单还在但窗口没了」的悬空判定。
5. 多屏场景把策略限定到目标 `displayId`，不要用全局 `mCurrentFocus` 判断。

---

## 六、集成与编译

### 6.1 编译

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品名>-userdebug
m framework-services -j32
adb root && adb remount
adb push out/target/product/<产品>/system/framework/services.jar /system/framework/
adb reboot
```

### 6.2 打开

```bash
adb shell setprop persist.sys.wms.demo.focus_mode 2
adb shell setprop persist.sys.wms.demo.focus_pkg "com.example.adas"
adb shell setprop persist.sys.wms.demo.focus_title "AdasWarning"
adb shell setprop persist.sys.wms.demo.focus_max_layer 34
# 属性在下次 addWindow 时生效；已存在窗口需重建或重启
```

### 6.3 回退

```bash
adb shell setprop persist.sys.wms.demo.focus_mode 0
adb reboot
```

---

## 七、验证方法

### 7.1 层级

```bash
adb shell dumpsys window windows | grep -E "Window\{|mBaseLayer|mAttrs" | head -60
# 预期：目标窗口 mBaseLayer = 34*10000+1000 = 341000
```

### 7.2 焦点

```bash
adb shell dumpsys window | grep -E "mCurrentFocus|mFocusedApp|mTopFocusedDisplayId"
adb shell dumpsys input | grep -iE "FocusedWindow|focus" | head -20
```

### 7.3 行为

```bash
# 目标窗口出现后，按键应送达它
adb shell input keyevent KEYCODE_DPAD_CENTER
adb logcat -s WmsFocusPolicy:D WindowManager:W | grep -i "force focus"
```

### 7.4 数据口径

T1 用截图判断最上层；T2 读 `mBaseLayer`；T3 读 `mCurrentFocus`；T4 用 `input keyevent` 看目标应用日志；T7 用 `logcat` 时间戳算「addView 到 force focus」的差值；T8 关闭属性后重复以上四项，必须与基线完全一致。

---

## 八、排错表

| 现象 | 根因 | 对策 |
|---|---|---|
| 层号没变 | 属性在窗口 add 之后才设 | 先 `setprop` 再创建窗口，或重启 |
| 目标窗口盖不住锁屏 | 层索引 34 仍低于 keyguard 生命周期控制 | 不要盖锁屏；锁屏是独立显示状态 |
| 焦点仍在应用 | `findFocusedWindow` 补丁未生效 | 确认 `mWmService.mFocusPolicy` 非空、mode=2 |
| 焦点被 IME 抢走 | IME 层 13 且可收键 | 目标窗口层号高于 IME，或临时隐藏 IME |
| 副屏不生效 | `mTopFocusedDisplayId` 不在副屏 | 用 `fromUserTouch` 或把副屏设为 trusted |
| 加了窗口后全屏卡顿 | 每帧触发 layout | 检查是否频繁改 LayoutParams 尺寸 |
| 白名单误伤 | 包名匹配到系统组件 | 同时用 title 精确匹配 |
| 回退后仍置顶 | 窗口未重建 | 杀掉目标进程或重启 |

---

## 九、风险与回退

| 风险 | 说明 | 缓解 |
|---|---|---|
| 盖住安全件 | 提层过高会盖住倒车影像 | 白名单只给 ADAS，倒车用更高优先级 |
| 抢焦点导致 IME 异常 | 安全窗全屏且可获焦 | 仅告警期间生效，退出立即降 mode |
| 多屏串扰 | 全局 `mCurrentFocus` 误判 | 策略按 `DisplayContent` 限定 |
| 与厂商定制冲突 | MTK 可能改 `PhoneWindowManager` | 补丁放在文件末尾，保留原有分支 |
| OTA 覆盖 | 属性保留但代码还原 | 纳入厂商 framework 分支 |
| 回退不彻底 | 已存在窗口仍是高 layer | 重启或重建目标窗口 |

```bash
adb shell setprop persist.sys.wms.demo.focus_mode 0
adb reboot
adb shell dumpsys window | grep -E "mCurrentFocus|mBaseLayer"   # 与基线对比
```

---

## 十、延伸问答

### Q1：为什么 `mBaseLayer` 是 final？运行期能不能提权？

**考点**：窗口层级的生命周期。

**答案**：
- `mBaseLayer` 与 `mSubLayer` 在 `WindowState.java` 行 322-323 声明为 final，构造期在行 1199 / 1212 赋值。
- 它由「策略层索引 × 10000 + 1000」算出，策略层索引来自 `getWindowLayerLw`（`WindowManagerPolicy.java` 行 446）。
- 运行期改属性不会改已存在窗口的层；要提权只能重建窗口，或在策略层覆盖 `getWindowLayerLw` 并在窗口 add 前生效。
- 加分项：`assignLayer`（`WindowContainer.java` 行 2462）虽然能改 SurfaceControl 层，但转场动画期间会直接 return（行 2465），不能作为稳定提权手段。

### Q2：`mCurrentFocus` 与 InputDispatcher 的焦点为什么可能短暂不一致？

**考点**：WMS 与 Input 的两次提交。

**答案**：
- `DisplayContent.updateFocusedWindowLocked`（行 3628）先改 `mCurrentFocus`，再调 `InputMonitor.setInputFocusLw`（行 3689）。
- `InputMonitor.updateInputFocusRequest`（行 398）把焦点写进 `mInputTransaction`，`requestFocus`（行 458）调 `setFocusedWindow`（行 464）。
- 事务提交到 InputDispatcher 有延迟，所以 `dumpsys window` 已变、按键还发给旧窗口是正常瞬态。
- 加分项：`focus.mWinAnimator.hasSurface()` 为 false 时直接清空焦点（行 448-452），这是「窗口刚加、首帧未出时按键丢失」的根因。

### Q3：系统级 overlay 为什么能拿到焦点？这不危险吗？

**考点**：`canReceiveKeys` 与焦点查找顺序。

**答案**：
- `canReceiveKeys`（行 3293）只检查可见、`FLAG_NOT_FOCUSABLE` 未设、宿主可获焦、可接收触摸；不检查窗口是不是 Activity。
- `mFindFocusedWindow`（行 737）自顶向下找第一个满足条件的窗口，对 `activity == null` 没有额外拒绝，所以高层 overlay 只要可收键就能成为 `mCurrentFocus`。
- 危险在于第三方 overlay 若清了 `FLAG_NOT_FOCUSABLE`，会抢走输入法、方控；AOSP 通过 `TYPE_APPLICATION_OVERLAY` 层号 11 低于 IME 13 来降低风险，但系统签名应用仍可越级。
- 加分项：`DisplayPolicy.adjustWindowParamsLw`（行 918-923）只对 `TYPE_SYSTEM_OVERLAY` 强制补 flag，overlay 不在保护范围。

### Q4：车机多屏，为什么副屏置顶窗口收不到按键？

**考点**：`mTopFocusedDisplayId` 与 `isOnTop`。

**答案**：
- `WindowState.canReceiveKeys` 最后一行要求 `fromUserTouch || display.isOnTop() || display.isTrusted()`（行 3303-3305）。
- 顶层焦点屏由 `RootWindowContainer.mTopFocusedDisplayId`（行 209）决定；副屏不在顶层时，普通按键不会给它。
- 解决办法是让用户先触摸副屏（`fromUserTouch` 为 true），或把副屏标记为 trusted。
- 加分项：`findFocusedWindowIfNeeded`（行 3598）在 `mPerDisplayFocusEnabled` 为 false 时可能直接返回 null，多屏定制要确认这个开关。

### Q5：`alwaysOnTop` 为什么在分屏里不生效？

**考点**：`Task` 的窗口模式约束。

**答案**：
- `Task.java` 行 2010 的注释明确：always on top 只在 root task 是 freeform 或 pinned 时有效。
- 生效方式是 `positionChildAt(POSITION_TOP, ...)`（行 2013），只调整同一 `TaskDisplayArea` 内的顺序。
- 分屏任务在 `StageCoordinator` 管理下由 Shell 决定 bounds 与层级，`alwaysOnTop` 不参与。
- 加分项：`getAdjustedChildPosition`（行 2529-2532）只把非 always-on-top 子任务压到下面，压不过状态栏，也压不过其他 display 的窗口。

### Q6：如果既要置顶又要不抢焦点，怎么做？

**考点**：层号与 flag 解耦。

**答案**：
- 层号走 `getWindowLayerLw` 提层，保证可见；flag 设 `FLAG_NOT_FOCUSABLE`，保证不进入焦点候选。
- 但 `FLAG_NOT_FOCUSABLE` 会让窗口收不到按键；若需要「可见但按键穿透」，还要设 `FLAG_NOT_TOUCHABLE`。
- 若要「可见 + 可点击但不抢焦点」，设 `FLAG_NOT_FOCUSABLE` 但不设 `FLAG_NOT_TOUCHABLE`，触摸仍可命中。
- 加分项：这类窗口的 `canReceiveKeys` 为 false，`mCurrentFocus` 不会变，因此不会打断 IME 与方控；这也是水印与 HUD 的通用做法。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
