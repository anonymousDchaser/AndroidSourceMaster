# 输入焦点与 InputMonitor（功能⑥）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A
> 核心文件：`frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java`、`WindowManagerService.java`、`RootWindowContainer.java`、`frameworks/base/services/core/java/com/android/server/input/InputManagerService.java`
> 所有行号来自真实 Grep/Read；IMS native / InputDispatcher 内部只描述调用点，并在第 6 章标注边界。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本专题回答：**WMS 维护的窗口树，怎么变成 InputManagerService 能消费的「输入窗口列表」？焦点窗口又是怎么确定的？** 三句话概括：

1. **投影**：每个 `DisplayContent` 持有一个 `InputMonitor`（`DisplayContent.java` 行 1109，04 专题已述），它遍历本屏窗口树，把每个可接收输入的 `WindowState` 变成 `InputWindowInfo` 写到其 Surface 上（`InputMonitor.java` 行 637/650）。
2. **焦点**：`RootWindowContainer.updateFocusedWindowLocked`（行 470）按 Z 序从顶到底找第一个可接收按键的窗口，结果存到 `DisplayContent.mCurrentFocus`；再由 `InputMonitor.setInputFocusLw`（行 358）把焦点 token 写入事务（行 464）。
3. **边界**：WMS 只负责「给哪些窗口、谁是焦点」；把触摸/按键派发给具体窗口是 IMS/InputDispatcher 的事（IMS 入口 `InputManagerService.java` 行 152/696/1732）。

### 1.2 为什么（Why）

1. **为什么 WMS 要做投影**：只有 WMS 知道窗口的 Z-order、可见性、可聚焦性、touchable region（`InputMonitor.java` 行 269-276 设置 focusable/hasWallpaper）。IMS 不认识 WindowState，只认识 `InputWindowInfo`。
2. **为什么用 Surface 承载 InputWindowInfo**：本基线通过 `InputWindowHandle.applyChangesToSurface(t, sc)`（行 650）把输入信息写到 `SurfaceControl` 上，随事务提交，而不是旧版做法里逐个 Binder 调用。这让输入信息与图层属性在同一次提交中生效。
3. **为什么更新要异步 post**：`updateInputWindowsLw`（行 324）只置脏标记并 `scheduleUpdateInputWindows`（行 331）post 到 `mHandler`（行 338，即 `mService.mAnimationHandler`，行 146）。窗口树操作频繁，批量合并到下一帧能避免重复遍历整棵树。
4. **为什么焦点更新与窗口更新分离**：`setInputFocusLw`（行 358）只改 `mInputFocus` 并置脏标记；真正提交在 `UpdateInputWindows` 的 `requestFocus`（行 458-464）中执行——保证焦点与窗口列表在同一批事务里一致。
5. **为什么每屏一个 InputMonitor**：`mDisplayId`（行 89）与 `mDisplayContent`（行 90）是它的字段，焦点与输入窗口列表都是 per-display 的；多屏各有独立焦点。

### 1.3 怎么做（How）

一句话：**WMS 窗口树变化 → `setUpdateInputWindowsNeededLw`（行 319）置脏 → `updateInputWindowsLw`（行 324）post 异步任务 → `UpdateInputForAllWindowsConsumer.updateInputWindows`（行 519）`forAllWindows`（行 548）遍历 → `populateInputWindowHandle`（行 636）填充信息 → `setInputWindowInfoIfNeeded`（行 644）`applyChangesToSurface`（行 650）→ 事务提交后 IMS/InputDispatcher 消费；焦点由 `RootWindowContainer`（行 470）算出，`setInputFocusLw`（行 358）写入 `mInputTransaction`（行 464）**。细节见第 2、3、7 章。

### 1.4 总览图：从窗口树到输入派发

```mermaid
graph LR
    WT["WMS 窗口树 DisplayContent"]
    IM["InputMonitor 每屏投影器"]
    IWH["InputWindowHandle 信息载体"]
    SC["SurfaceControl 输入属性"]
    TR -->|事务提交| IMS
    IMS --> ID
    ID --> APP
```


---

## 2. 核心代码剖析

### 2.1 知识点一：InputMonitor 的状态与异步更新机制

`frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java`

```java
// 行 74-96（类与关键字段，节选）
final class InputMonitor {                                                 // 74
    private final WindowManagerService mService;
    // Current input focus token for keys and other non-touch events.
    private IBinder mInputFocus = null;                                    // 78
    // When true, need to call updateInputWindowsLw().
    private boolean mUpdateInputWindowsNeeded = true;                      // 81
    private boolean mUpdateInputWindowsPending;                            // 82
    private boolean mUpdateInputWindowsImmediately;                        // 83
    private final int mDisplayId;                                          // 89：每屏一个
    private final DisplayContent mDisplayContent;                          // 90
    private boolean mDisplayRemoved;                                       // 91
    private final SurfaceControl.Transaction mInputTransaction;            // 95：专用事务
    private final Handler mHandler;                                        // 96
}
```

```java
// 行 319-340（置脏与调度）
void setUpdateInputWindowsNeededLw() {
    mUpdateInputWindowsNeeded = true;                                      // 320
}
void updateInputWindowsLw(boolean force) {
    if (!force && !mUpdateInputWindowsNeeded) return;                      // 325-327：脏检查
    scheduleUpdateInputWindows();                                          // 328
}
private void scheduleUpdateInputWindows() {
    if (mDisplayRemoved) return;                                           // 332
    if (!mUpdateInputWindowsPending) {
        mUpdateInputWindowsPending = true;                                 // 337：去重
        mHandler.post(mUpdateInputWindows);                                // 338：异步
    }
}
```

**逐段讲解**：

- **行 78**：`mInputFocus` 是按键类事件的焦点 token（IBinder），可为 null。触摸焦点由 native 层决定，不在这里。
- **行 81-83**：三个标志构成状态机——`Needed`（脏）、`Pending`（已 post）、`Immediately`（同步执行，行 346-352 用）。
- **行 89-90**：每屏独立 ID 与 DisplayContent 引用，印证 per-display。

| 字段 | 行号 | 作用 |
|---|---|---|
| `mInputFocus` | 78 | 按键类事件焦点 token |
| `mUpdateInputWindowsNeeded` | 81 | 脏标记 |
| `mUpdateInputWindowsPending` | 82 | 已 post 标记，去重 |
| `mDisplayId` / `mDisplayContent` | 89/90 | 每屏归属 |
| `mInputTransaction` | 95 | 专用事务，与动画工厂同源 |
| `mHandler` | 96 | 指向 mAnimationHandler（行 146） |

### 2.2 知识点二：updateInputWindows 遍历窗口树并投影

`frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java`

```java
// 行 519-548（UpdateInputForAllWindowsConsumer.updateInputWindows，节选）
private void updateInputWindows(boolean inDrag) {
    Trace.traceBegin(TRACE_TAG_WINDOW_MANAGER, "updateInputWindows");      // 520
    mPipInputConsumer = getInputConsumer(INPUT_CONSUMER_PIP);               // 522
    mWallpaperInputConsumer = getInputConsumer(INPUT_CONSUMER_WALLPAPER);   // 523
    mRecentsAnimationInputConsumer = getInputConsumer(INPUT_CONSUMER_RECENTS_ANIMATION); // 524
    mAddPipInputConsumerHandle = mPipInputConsumer != null;                // 526
    mAddWallpaperInputConsumerHandle = mWallpaperInputConsumer != null;    // 527
    mAddRecentsAnimationInputConsumerHandle = mRecentsAnimationInputConsumer != null;
    mDisableWallpaperTouchEvents = false;
    mInDrag = inDrag;                                                      // 531
    resetInputConsumers(mInputTransaction);                                // 533
    ...
    mDisplayContent.forAllWindows(this, true /* traverseTopToBottom */);   // 548：从顶到底遍历
}
```

```java
// 行 559-573、635-639（accept 对每个窗口）
@Override
public void accept(WindowState w) {
    final InputWindowHandleWrapper inputWindowHandle = w.mInputWindowHandle; // 561
    if (w.mInputChannelToken == null || w.mRemoved || !w.canReceiveTouchInput()) {
        if (w.mWinAnimator.hasSurface()) {
            populateOverlayInputInfo(inputWindowHandle, w);                // 566：置为不可接收
            setInputWindowInfoIfNeeded(mInputTransaction,
                    w.mWinAnimator.mSurfaceController.mSurfaceControl,
                    inputWindowHandle);                                    // 567-568
            return;
        }
        return;
    }
    ...
    if (w.mWinAnimator.hasSurface()) {
        populateInputWindowHandle(inputWindowHandle, w);                   // 636：填充信息
        setInputWindowInfoIfNeeded(mInputTransaction,
                w.mWinAnimator.mSurfaceController.mSurfaceControl,
                inputWindowHandle);                                        // 637-638
    }
}
```

**逐段讲解**：

- **行 520**：`Trace.traceBegin("updateInputWindows")` 是调试锚点，systrace 中可搜到。
- **行 522-528**：取出三种特殊 input consumer（PIP、wallpaper、recents animation）——它们是「虚拟输入窗口」，插入到窗口树特定位置以消费触摸。
- **行 533**：`resetInputConsumers(mInputTransaction)` 重置上一轮的 consumer 状态，准备重新放置。

```mermaid
flowchart TD
    U1["UpdateInputWindows Runnable 行113"]
    U2["updateInputWindows 行519"]
    U3["取三种 input consumer 行522 至 524"]
    U4["resetInputConsumers 行533"]
    U1 --> U2 --> U3 --> U4 --> U5 --> U6
    U6 -->|否| U7 --> U9
    U6 -->|是| U8 --> U9
```

### 2.3 知识点三：InputWindowInfo 字段从哪来

`frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java`

```java
// 行 248-281（populateInputWindowHandle，节选）
inputWindowHandle.setTouchOcclusionMode(w.getTouchOcclusionMode());        // 248
inputWindowHandle.setPaused(w.mActivityRecord != null && w.mActivityRecord.paused); // 249
inputWindowHandle.setWindowToken(w.mClient);                              // 250
inputWindowHandle.setName(w.getName());                                   // 252
int flags = w.mAttrs.flags;
if (w.mAttrs.isModal()) {
    flags = flags | FLAG_NOT_TOUCH_MODAL;                                  // 261：限制模态窗口触摸区
}
inputWindowHandle.setLayoutParamsFlags(flags);                            // 263
inputWindowHandle.setInputConfigMasked(
        InputConfigAdapter.getInputConfigFromWindowParams(
                w.mAttrs.type, flags, w.mAttrs.inputFeatures),            // 265-266
        InputConfigAdapter.getMask());
final boolean focusable = w.canReceiveKeys()
        && (mService.mPerDisplayFocusEnabled || mDisplayContent.isOnTop()); // 269-270
inputWindowHandle.setFocusable(focusable);                                // 271
final boolean hasWallpaper = mDisplayContent.mWallpaperController.isWallpaperTarget(w)
        && !mService.mPolicy.isKeyguardShowing() && !mDisableWallpaperTouchEvents; // 273-275
inputWindowHandle.setHasWallpaper(hasWallpaper);                          // 276
inputWindowHandle.setSurfaceInset(w.mAttrs.surfaceInsets.left);           // 281
```

**逐段讲解**：

- **行 248-252**：设置遮挡模式、paused 状态、window token（`w.mClient` 即 App 的 Binder 句柄）与名字——这四项决定 IMS 如何把事件路由回 App。
- **行 259-267**：`flags` 来自 `w.mAttrs.flags`；对 modal 窗口强制加 `FLAG_NOT_TOUCH_MODAL`（行 261），注释行 254-258 说明：把触摸区限制在 task 内，避免分屏时 dialog 抢到另一半屏的触摸。
- **行 264-267**：`InputConfigAdapter.getInputConfigFromWindowParams(type, flags, inputFeatures)` 把窗口参数转成 `InputConfig` 位掩码——这是 WMS 与 IMS 对「窗口能收什么输入」的约定。

```mermaid
graph LR
    WS["WindowState 属性"]
    F["flags 与 isModal 行259 至 263"]
    C["InputConfig 掩码 行264 至 267"]
    FO["focusable 判定 行269 至 271"]
    WP["hasWallpaper 行273 至 276"]
    IW["InputWindowInfo 字段集合"]
    WS --> F --> IW
    WS --> C --> IW
    WS --> FO --> IW
    WS --> WP --> IW
```

### 2.4 知识点四：信息如何写到 Surface——applyChangesToSurface

`frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java`

```java
// 行 644-652（setInputWindowInfoIfNeeded）
static void setInputWindowInfoIfNeeded(SurfaceControl.Transaction t, SurfaceControl sc,
        InputWindowHandleWrapper inputWindowHandle) {
    if (DEBUG_INPUT) {
        Slog.d(TAG_WM, "Update InputWindowHandle: " + inputWindowHandle); // 647
    }
    if (inputWindowHandle.isChanged()) {                                 // 649：变更检测
        inputWindowHandle.applyChangesToSurface(t, sc);                  // 650：写到 Surface
    }
}
```

```java
// 行 687-696（setTrustedOverlayInputInfo：不可触摸的可信覆盖层）
static void setTrustedOverlayInputInfo(SurfaceControl sc, SurfaceControl.Transaction t,
        int displayId, String name) {
    final InputWindowHandleWrapper inputWindowHandle = new InputWindowHandleWrapper(
            new InputWindowHandle(null /* inputApplicationHandle */, displayId));  // 689-690
    inputWindowHandle.setName(name);                                     // 691
    inputWindowHandle.setLayoutParamsType(TYPE_SECURE_SYSTEM_OVERLAY);   // 692
    inputWindowHandle.setTrustedOverlay(true);                           // 693
    populateOverlayInputInfo(inputWindowHandle);                         // 694
    setInputWindowInfoIfNeeded(t, sc, inputWindowHandle);                // 695
}
```

**逐段讲解**：

- **行 649 `isChanged()`**：只对发生变化的 handle 写事务——这是性能优化，避免每帧全量重写所有窗口的输入属性。
- **行 650 `applyChangesToSurface(t, sc)`**：把 `InputWindowHandle` 的字段作为 `SurfaceControl` 的 input 属性写入事务 `t`。**本基线输入信息通过 Surface 传递**，不靠独立 Binder 批量推送。
- **行 687-696**：`setTrustedOverlayInputInfo` 给可信覆盖层（如 Watermark）生成 InputInfo。注释行 681-685：它没有 input channel、不可触摸，用途是**让 InputDispatcher 不把系统全局覆盖层算作遮挡下方应用的图层**。

```mermaid
sequenceDiagram
    participant IM as InputMonitor
    participant IWH as InputWindowHandleWrapper
    participant TR as mInputTransaction
    participant SC as SurfaceControl
    participant ID as InputDispatcher
    IM->>IWH: isChanged 行649
    IWH-->>IM: 有变更
    IM->>IWH: applyChangesToSurface t sc 行650
    IWH->>TR: 写入 input 属性
    TR->>SC: 随事务提交
    SC->>ID: InputDispatcher 读取新 input 信息
```

### 2.5 知识点五：焦点计算——从窗口树到 mCurrentFocus

`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`

```java
// 行 6144-6149（WMS 委托入口）
boolean updateFocusedWindowLocked(int mode, boolean updateInputWindows) {
    Trace.traceBegin(TRACE_TAG_WINDOW_MANAGER, "wmUpdateFocus");           // 6145
    boolean changed = mRoot.updateFocusedWindowLocked(mode, updateInputWindows); // 6146
    Trace.traceEnd(TRACE_TAG_WINDOW_MANAGER);                              // 6147
    return changed;
}
```

`frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java`

```java
// 行 470-486（多屏焦点遍历，节选）
boolean updateFocusedWindowLocked(int mode, boolean updateInputWindows) {
    mTopFocusedAppByProcess.clear();                                      // 471
    boolean changed = false;
    int topFocusedDisplayId = INVALID_DISPLAY;                            // 473
    for (int i = mChildren.size() - 1; i >= 0; --i) {                     // 474：从顶屏往下
        final DisplayContent dc = mChildren.get(i);
        changed |= dc.updateFocusedWindowLocked(mode, updateInputWindows,
                topFocusedDisplayId);                                     // 476
        final WindowState newFocus = dc.mCurrentFocus;                    // 477
        if (newFocus != null) {
            final int pidOfNewFocus = newFocus.mSession.mPid;              // 479
            if (mTopFocusedAppByProcess.get(pidOfNewFocus) == null) {
                mTopFocusedAppByProcess.put(pidOfNewFocus, newFocus.mActivityRecord); // 481
            }
            if (topFocusedDisplayId == INVALID_DISPLAY) {
                topFocusedDisplayId = dc.getDisplayId();                  // 484：记录最顶聚焦屏
            }
        }
        ...
    }
}
```

**逐段讲解**：

- **行 6144-6149**：WMS 的 `updateFocusedWindowLocked` 只是薄封装，打 trace `wmUpdateFocus`（行 6145）后委托 `mRoot`（行 6146）。systrace 里搜 `wmUpdateFocus` 可定位焦点计算耗时。
- **行 474**：`mChildren` 是各 `DisplayContent`，**从末尾往前遍历**（i 从 size-1 到 0）——列表末尾即 Z 序顶层。
- **行 476**：每屏调 `DisplayContent.updateFocusedWindowLocked(mode, updateInputWindows, topFocusedDisplayId)`，把「更顶层的屏 ID」传下去，让副屏知道上面还有屏。

```mermaid
flowchart TD
    F1["addWindow 中 canReceiveKeys 行1902"]
    F2["WMS updateFocusedWindowLocked 行6144"]
    F3["RWC 遍历各屏 行474"]
    F4["DisplayContent 算出 mCurrentFocus 行477"]
    F5["记录 topFocusedDisplayId 行484"]
    F6["focusChanged 为 true 行1905"]
    F7["InputMonitor setInputFocusLw 行1919"]
    F8["InputMonitor updateInputWindowsLw 行1922"]
    F1 --> F2 --> F3 --> F4 --> F5 --> F6 --> F7 --> F8
```

### 2.6 知识点六：焦点写入与 IMS 通信边界

`frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java`

```java
// 行 358-378（setInputFocusLw）
void setInputFocusLw(WindowState newWindow, boolean updateInputWindows) {
    ProtoLog.v(WM_DEBUG_FOCUS_LIGHT, "Input focus has changed to %s display=%d",
            newWindow, mDisplayId);                                       // 359-360
    final IBinder focus = newWindow != null ? newWindow.mInputChannelToken : null; // 361
    if (focus == mInputFocus) return;                                     // 362-364：无变化返回
    if (newWindow != null && newWindow.canReceiveKeys()) {
        newWindow.mToken.paused = false;                                  // 370：隐式恢复派发
    }
    setUpdateInputWindowsNeededLw();                                      // 373：置脏
    if (updateInputWindows) updateInputWindowsLw(false);                  // 375-377
}
// 行 458-468（requestFocus：真正写入）
private void requestFocus(IBinder focusToken, String windowName) {
    if (focusToken == mInputFocus) return;
    mInputFocus = focusToken;                                             // 463
    mInputTransaction.setFocusedWindow(mInputFocus, windowName, mDisplayId); // 464
    EventLog.writeEvent(LOGTAG_INPUT_FOCUS, "Focus request " + windowName,
            "reason=UpdateInputWindows");                                 // 465-466
}
// 行 470-474（setFocusedAppLw）
void setFocusedAppLw(ActivityRecord newApp) {
    mService.mInputManager.setFocusedApplication(mDisplayId,
            newApp != null ? newApp.getInputApplicationHandle(true) : null); // 472-473
}
```

`frameworks/base/services/core/java/com/android/server/input/InputManagerService.java`

```java
// 行 152/188/696-703/1732-1733（IMS 侧调用点，仅列接口）
public class InputManagerService extends IInputManager.Stub {             // 152
    private final NativeInputManagerService mNative;                      // 188
    public InputChannel monitorInput(String inputChannelName, int displayId) {
        ...
        return mNative.createInputMonitor(displayId, inputChannelName, Binder.getCallingPid()); // 703
    }
    public void setFocusedApplication(int displayId, InputApplicationHandle application) {
        mNative.setFocusedApplication(displayId, application);            // 1733
    }
}
```

**逐段讲解**：

- **行 361**：焦点 token 取 `newWindow.mInputChannelToken`——它是窗口输入通道的 Binder 句柄，IMS 用它标识目标。
- **行 362-364**：token 没变直接返回，避免重复提交。
- **行 370**：注释行 367-369——显示一个窗口隐式恢复派发（防止有人 pause 后忘记 resume）。

| WMS 侧 | 行号 | IMS 侧 | 行号 |
|---|---|---|---|
| `setFocusedAppLw` | 470 | `setFocusedApplication` → `mNative.setFocusedApplication` | 1732 / 1733 |
| `DisplayContent` 构造 | 1109（04 专题） | `monitorInput` → `mNative.createInputMonitor` | 696 / 703 |
| `onDisplayRemoved` | 150-159 | `setDisplayViewports` → `mNative.setDisplayViewports` | 582 / 587 |

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant IM as InputMonitor
    participant TR as mInputTransaction
    participant IMS as InputManagerService
    TR->>IMS: 事务提交
    WMS->>IMS: setFocusedApplication 行472
    IMS->>N: mNative.setFocusedApplication 行1733
```

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 窗口添加触发的焦点与输入更新

```mermaid
sequenceDiagram
    participant APP as App 进程
    participant WMS as WindowManagerService
    participant RWC as RootWindowContainer
    participant DC as DisplayContent
    IM->>TR: setInputWindowInfoIfNeeded 行637
    IM->>TR: setFocusedWindow 行464
    TR->>IMS: 事务提交后 IMS 消费
```

> **注意**：`updateInputWindowsLw`（行 1922）只是 post 异步任务（行 338），真正的遍历与写入发生在 `mHandler` 下一轮；这与 addWindow 的同步流程解耦，避免一次 addWindow 触发整棵树同步遍历。

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. WMS 和 IMS 在输入链路上怎么分工？

**常考厂商**：华为 / 小米 / 字节跳动 / OPPO
**考点**：职责边界，避免把 InputDispatcher 说成 WMS 的一部分。

**答案**：

1. WMS 管「窗口信息」：通过每屏 `InputMonitor`（`InputMonitor.java` 行 74，`DisplayContent.java` 行 1109 创建）遍历窗口树，填充 `InputWindowHandle`（行 636）。
2. IMS 管「事件派发」：`InputManagerService`（行 152）是 Binder 服务端，`mNative`（行 188）桥接 native 的 InputDispatcher。
3. 接口边界：焦点应用经 `setFocusedApplication`（行 1732）→ `mNative.setFocusedApplication`（行 1733）；输入通道经 `monitorInput`（行 696）→ `mNative.createInputMonitor`（行 703）。

**加分项 / 追问**：触摸焦点和按键焦点一样吗？不一样。按键焦点由 WMS 的 `mInputFocus`（行 78）决定；触摸焦点由 native InputDispatcher 根据 touchable region 和 Z 序决定（注释行 126-128：只有 native 才知道当前 touch focus）。

### Q2. InputMonitor 怎么把窗口树投影成 InputWindowInfo？

**常考厂商**：字节跳动 / 小米 / 华为
**考点**：投影流程与关键方法。

**答案**：

1. `updateInputWindows(boolean inDrag)`（行 519）先取三种 input consumer（PIP/wallpaper/recents，行 522-524）并 `resetInputConsumers`（行 533）。
2. `mDisplayContent.forAllWindows(this, true)`（行 548）从顶到底遍历整棵窗口树。
3. `accept(WindowState w)`（行 559）：不可接收触摸的窗口用 `populateOverlayInputInfo`（行 566）置为不可接收但保留遮挡信息；正常窗口 `populateInputWindowHandle`（行 636）填充字段。

**加分项 / 追问**：为什么用 `forAllWindows(this, true)` 且 traverseTopToBottom？输入窗口列表的 Z 序必须与显示顺序一致，否则 IMS 的命中测试会错。

### Q3. updateInputWindowsLw 为什么是异步的？

**常考厂商**：小米 / OPPO / 腾讯
**考点**：性能考量与去重机制。

**答案**：

1. `updateInputWindowsLw(force)`（行 324）非 force 且非脏时直接返回（行 325-327）。
2. `scheduleUpdateInputWindows`（行 331）用 `mUpdateInputWindowsPending`（行 82）去重，只 `mHandler.post(mUpdateInputWindows)` 一次（行 338）。
3. `mHandler` 是 `mService.mAnimationHandler`（行 146），与动画共用线程。

**加分项 / 追问**：为什么 addWindow 里先置脏（行 1899）再统一更新（行 1922）？addWindow 流程里先算焦点、再设焦点、最后更新，集中一次 post 避免多次遍历。

### Q4. 焦点窗口是怎么算出来的？

**常考厂商**：所有厂商（高频）
**考点**：多屏焦点遍历与 mCurrentFocus。

**答案**：

1. WMS 入口 `updateFocusedWindowLocked(mode, updateInputWindows)`（行 6144）打 trace `wmUpdateFocus`（行 6145）后委托 `mRoot`（行 6146）。
2. `RootWindowContainer.updateFocusedWindowLocked`（行 470）从 `mChildren` 末尾往前遍历各 `DisplayContent`（行 474），末尾即 Z 序顶层。
3. 每屏调 `dc.updateFocusedWindowLocked(mode, updateInputWindows, topFocusedDisplayId)`（行 476），把更顶层的屏 ID 传下去。

**加分项 / 追问**：多屏时按键给谁？由 `topFocusedDisplayId`（行 473/484）决定最顶聚焦屏，按键事件发到该屏的焦点窗口；`mPerDisplayFocusEnabled`（行 269）可让各屏独立聚焦。

### Q5. setInputFocusLw 和 requestFocus 有什么区别？

**常考厂商**：字节跳动 / 华为 / 小米
**考点**：焦点「声明」与「提交」的分离。

**答案**：

1. `setInputFocusLw(newWindow, updateInputWindows)`（行 358）是**声明**：取 `newWindow.mInputChannelToken`（行 361），与 `mInputFocus` 比较（行 362），无变化返回；然后 `newWindow.mToken.paused = false`（行 370）隐式恢复派发，并 `setUpdateInputWindowsNeededLw()`（行 373）置脏。
2. `requestFocus(focusToken, windowName)`（行 458）是**提交**：`mInputFocus = focusToken`（行 463）后 `mInputTransaction.setFocusedWindow(mInputFocus, windowName, mDisplayId)`（行 464）写事务，并写 `EventLog`（行 465）。
3. `setInputFocusLw` 参数 `updateInputWindows` 为 true 时才立即调 `updateInputWindowsLw(false)`（行 375-377）；addWindow 传 false（行 1919-1920）。

**加分项 / 追问**：`requestFocus` 在哪被调用？在 `UpdateInputWindows` 的焦点处理阶段（行 455 附近），由 `updateInputWindows` 流程统一触发。

### Q6. 输入信息为什么写到 SurfaceControl 上？

**常考厂商**：华为 / OPPO / 车厂
**考点**：本基线架构演进，区分新旧实现。

**答案**：

1. `setInputWindowInfoIfNeeded`（行 644）检查 `inputWindowHandle.isChanged()`（行 649），有变更才 `applyChangesToSurface(t, sc)`（行 650）。
2. `t` 是 `mInputTransaction`（行 95，创建于行 145），`sc` 是窗口的 `mSurfaceController.mSurfaceControl`（行 568/638）。
3. 输入属性随 `SurfaceControl.Transaction` 提交，与图层属性同批生效，避免两路状态不一致。

**加分项 / 追问**：`isChanged()` 的意义？输入属性变更频繁但多数窗口每帧不变，变更检测避免全量重写，降低 Binder/事务开销。

### Q7. trusted overlay 的 InputInfo 是干什么的？

**常考厂商**：小米 / 字节跳动 / 华为
**考点**：遮挡检测的特殊处理。

**答案**：

1. `setTrustedOverlayInputInfo(sc, t, displayId, name)`（行 687）为可信覆盖层（如 Watermark）生成 InputInfo。
2. 设置 `TYPE_SECURE_SYSTEM_OVERLAY`（行 692）与 `setTrustedOverlay(true)`（行 693）。
3. `populateOverlayInputInfo`（行 663）把它重置为「永不接收输入」：`setDispatchingTimeoutMillis(0)`（行 664，注释「It should never receive input」）、`setFocusable(false)`（行 665）、`setToken(null)`（行 667）、`FLAG_NOT_TOUCHABLE` + `INPUT_FEATURE_NO_INPUT_CHANNEL`（行 674-675）、清空 touchable region（行 677）。

**加分项 / 追问**：不设置会怎样？Watermark 等全局覆盖层会被 InputDispatcher 计为遮挡，导致下方应用的触摸被误判为「被遮挡」而丢弃。

### Q8. InputMonitor 为什么要区分 per-display？

**常考厂商**：车厂 / 华为 / 小米
**考点**：多屏输入边界。

**答案**：

1. `InputMonitor` 持 `mDisplayId`（行 89）与 `mDisplayContent`（行 90），每屏一个（`DisplayContent.java` 行 1109 创建）。
2. `mInputFocus`（行 78）与 `mInputTransaction`（行 95）都是 per-display 的。
3. `setFocusedWindow(..., mDisplayId)`（行 464）与 `setFocusedApplication(mDisplayId, ...)`（行 472）都带 displayId 参数。

**加分项 / 追问**：外接屏拔掉后触摸事件会怎样？该屏 InputMonitor 失效（`mDisplayRemoved`，行 159），`syncInputWindows().apply()`（行 155）确保待提交信息完成，`mInputManager.onDisplayRemoved`（行 157）清理 IMS 侧状态。

### Q9. 系统里的三种 InputConsumer 是什么？怎么处理？

**常考厂商**：小米 / OPPO / 字节跳动
**考点**：虚拟输入窗口与特殊场景。

**答案**：

1. `updateInputWindows`（行 519）取三种 consumer：PIP（行 522）、wallpaper（行 523）、recents animation（行 524），并用布尔标记 `mAddPipInputConsumerHandle` 等（行 526-528）。
2. 它们不是普通窗口，而是**插入窗口树特定位置的虚拟输入窗口**，用于消费特定区域的触摸。
3. recents：`shouldApplyInputConsumer`（行 580-581）时 `updateInputConsumerForApp`（行 583），`reparent` 到 `targetDA`（行 588）并 `show(..., MAX_VALUE - 2)`（行 589）。

**加分项 / 追问**：为什么 PIP consumer 层级是 MAX_VALUE - 1？保证画中画窗口的触摸优先级高于普通窗口，但低于 recents（MAX_VALUE - 2 ... 实际 recents 用 MAX_VALUE-2，PIP 用 MAX_VALUE-1，PIP 更高）。

### Q10. 怎么定位「点击没反应」是 WMS 还是 IMS 的问题？

**常考厂商**：字节跳动 / 快手 / 车厂
**考点**：调试思路与源码锚点。

**答案**：

1. 先确认窗口是否在输入列表里：`InputMonitor.accept`（行 559）是否走到 `populateInputWindowHandle`（行 636）——若 `mInputChannelToken == null` 或 `!canReceiveTouchInput()`（行 562），窗口被置为不可接收（行 566）。
2. 看 focusable：`setFocusable(focusable)`（行 271），条件 `w.canReceiveKeys() && (mPerDisplayFocusEnabled || mDisplayContent.isOnTop())`（行 269-270）。
3. 看焦点：`mInputFocus`（行 78）与 `requestFocus`（行 458）是否写入；`dumpsys input` 可看 IMS 侧窗口列表与焦点。

**加分项 / 追问**：`dumpsys input` 里窗口的 `focusable=false` 可能是什么原因？窗口不在顶层显示（行 270 `mDisplayContent.isOnTop()` 为 false）或 `canReceiveKeys()` 为 false（如 FLAG_NOT_FOCUSABLE）。

---

## 5. 新手阅读指引

### 阶段一：建立坐标系（30 分钟）

#### 第 1 步：分清 WMS 与 IMS

- **读什么**：本文 1.4 图 + `InputMonitor.java` 行 74-96、`InputManagerService.java` 行 152/188/696/1732。
- **答案要点**：① 一个 WMS 对多个 InputMonitor（每屏一个，行 89）；② IMS 是 Binder 服务端（行 152）；③ 输入信息经 Surface 事务（行 650）传递。

#### 第 2 步：认识三大状态标志

- **读什么**：`InputMonitor.java` 行 78/81-83/95/146。
- **答案要点**：`mInputFocus`（78）、`Needed`（81）、`Pending`（82）、`Immediately`（83）；事务来自工厂（145），handler 是 mAnimationHandler（146）。

### 阶段二：跟一次输入窗口更新（1-2 小时）

#### 第 3 步：投影流程

- **读什么**：`InputMonitor.java` 行 519-548、559-640。
- **答案要点**：① 取三种 consumer（522-524）；② `forAllWindows`（548）顶到底遍历；③ `accept`（559）分流；④ `populateInputWindowHandle`（636）填字段；⑤ `setInputWindowInfoIfNeeded`（637）写事务。

#### 第 4 步：字段来源

- **读什么**：`InputMonitor.java` 行 248-281。
- **答案要点**：window token（250）、flags + modal 处理（259-263）、InputConfig（264-267）、focusable（269-271）、hasWallpaper（273-276）。

### 阶段三：跟进焦点计算（1 小时）

#### 第 5 步：从 addWindow 到 mCurrentFocus

- **读什么**：`WindowManagerService.java` 行 1899-1922、6144-6149；`RootWindowContainer.java` 行 470-486。
- **答案要点**：① 置脏（1899）；② `updateFocusedWindowLocked`（1904/6144）；③ RWC 遍历（474）；④ `mCurrentFocus`（477）；⑤ `setInputFocusLw`（1919）；⑥ `updateInputWindowsLw`（1922）。

#### 第 6 步：焦点提交

- **读什么**：`InputMonitor.java` 行 358-378、458-474；`InputManagerService.java` 行 1732-1733。
- **答案要点**：① `setInputFocusLw` 声明（358）；② `requestFocus` 写事务（464）；③ `setFocusedAppLw` 走 IMS Binder（472）→ native（IMS 行 1733）。

### 阶段四：动手验证（30 分钟）

```bash
adb shell dumpsys input                         # IMS 侧输入窗口列表与焦点
adb shell dumpsys window windows                # WMS 侧窗口状态
adb shell dumpsys window policy                 # 策略与 focusable 规则
adb shell input keyevent KEYCODE_TAB            # 手动切换焦点观察
adb shell atrace input wm --time=5              # 抓 updateInputWindows 与 wmUpdateFocus
```

**观察重点**：`dumpsys input` 里每个窗口的 `focusable`、`InputConfig`、`touchable region`，直接对应 `populateInputWindowHandle`（行 248-281）填的字段；trace 里 `updateInputWindows`（行 520）和 `wmUpdateFocus`（行 6145）是两条关键时间线。

---

## 6. 边界说明

### 深入分析（强耦合的跨进程/Native 环节）

- **InputManagerService 与 native**：`InputManagerService`（行 152）通过 `mNative`（行 188）桥接 native 层。`monitorInput`（行 696）→ `mNative.createInputMonitor`（行 703）、`setFocusedApplication`（行 1732）→ `mNative.setFocusedApplication`（行 1733）、`setDisplayViewports`（行 582）→ `mNative.setDisplayViewports`（行 587）均为核实过的调用点。**native InputDispatcher 内部实现（命中测试、ANR、事件队列）不在本文范围**。
- **InputDispatcher::setInputWindows**：`InputMonitor.java` 行 156 注释明确 `syncInputWindows().apply()`（行 155）会直接调用它。本文只描述触发点与作用，不猜测 native 内部。
- **InputWindowHandle.applyChangesToSurface**：行 650 的方法定义在 `InputWindowHandleWrapper`（`frameworks/base/services/core/java/com/android/server/input/` 相关文件），负责把输入字段写入 `SurfaceControl.Transaction`，本文只核实其调用点。
- **触摸焦点**：由 native InputDispatcher 依据 touchable region 与 Z 序决定（`InputMonitor.java` 行 126-128 注释）；WMS 只决定按键焦点（`mInputFocus`，行 78）。

### 简要说明（弱相关）

- **InputConsumerImpl**：PIP/wallpaper/recents 三种虚拟输入窗口（行 522-524），其 `show`/`reparent`/`layout` 方法属 consumer 实现细节，本文只描述调用点。
- **Drag & Drop**：`mInDrag`（行 531）与 `sendDragStartedIfNeededLocked`（行 628）属拖拽专题，仅说明其挂载点。
- **按键拦截**：`mKeyInterceptionInfoForToken`（行 632）属按键拦截专题。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 输入焦点与 InputMonitor"]
    WMS["WindowManagerService"]
    RWC["RootWindowContainer"]
    DC["DisplayContent"]
    SELF -->|setFocusedApplication 行472| IMS
    IMS -->|mNative 桥接 行188| N
    SF -->|输入属性随事务提交| N
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| WindowManagerService | addWindow 触发焦点与输入更新 | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 窗口添加、焦点委托（行 1899/1919/1922/6144） |
| RootWindowContainer | 多屏焦点遍历与最顶聚焦屏 | `frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java` | updateFocusedWindowLocked（行 470） |
| DisplayContent | 窗口树遍历源、持有 InputMonitor | `frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java` | forAllWindows（行 548）、构造时创建 monitor（行 1109） |
| WindowState | 提供输入字段与 mInputWindowHandle | `frameworks/base/services/core/java/com/android/server/wm/WindowState.java` | canReceiveKeys、mInputChannelToken（行 561） |
| InputManagerService | 聚焦应用、创建输入通道、显示移除 | `frameworks/base/services/core/java/com/android/server/input/InputManagerService.java` | setFocusedApplication（行 1732）、monitorInput（行 696） |
| SurfaceFlinger | 承载 InputWindowInfo 的 Surface 属性 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 事务提交与图层属性（sf 系列） |
| Native InputDispatcher | 命中测试与事件派发 | `frameworks/native/services/inputflinger/` | 输入窗口消费与 ANR（边界） |

### 7.3 逐模块业务说明

**1. WindowManagerService —— 触发者。** addWindow 流程里先 `setUpdateInputWindowsNeededLw`（行 1899）置脏，再 `updateFocusedWindowLocked`（行 1904 → 6144）算焦点，`focusChanged` 时 `setInputFocusLw`（行 1919），最后 `updateInputWindowsLw`（行 1922）统一刷新。**边界**：WMS 只编排时机与顺序，不遍历窗口树、不决定事件派发。

**2. RootWindowContainer —— 多屏焦点协调者。** `updateFocusedWindowLocked`（行 470）从顶层屏往下遍历（行 474），让每屏 `DisplayContent` 计算自己的 `mCurrentFocus`（行 476/477），并确定全局最顶聚焦屏（行 484）。**边界**：它只协调跨屏焦点归属，屏内「谁可聚焦」由 `DisplayContent`/`WindowState` 判定。

**3. DisplayContent 与 WindowState —— 数据源。** DisplayContent 提供 `forAllWindows`（行 548）遍历能力，并在构造时创建 InputMonitor（行 1109）；每个 `WindowState` 自带 `mInputWindowHandle`（行 561）与 `mInputChannelToken`（行 361），是投影的数据源。**边界**：它们提供信息，不负责写入或派发。

**4. InputManagerService —— 跨进程边界。** 聚焦应用经 `setFocusedApplication`（行 1732）→ `mNative.setFocusedApplication`（行 1733）；输入通道经 `monitorInput`（行 696）→ `mNative.createInputMonitor`（行 703）；显示移除经 `onDisplayRemoved`（行 157）。**边界**：IMS 管 native 侧的输入系统与事件派发，WMS 只通过接口告知「窗口信息」与「焦点」。

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

- **「触摸焦点也是 WMS 定的」——错。** WMS 定按键焦点（`mInputFocus`，行 78）；触摸焦点由 native InputDispatcher 按 touchable region 与 Z 序决定（行 126-128 注释）。
- **「输入信息靠 Binder 批量推送」——本基线不成立。** 通过 `applyChangesToSurface`（行 650）写到 Surface 随事务提交；只有 `syncInputWindows`（行 155）会间接触发 `InputDispatcher::setInputWindows`（注释行 156）。
- **「updateInputWindowsLw 同步遍历」——错。** 它只 post 异步任务（行 338）；同步通道是 `updateInputWindowsImmediately`（行 346）。
- **「InputMonitor 是全局单例」——错。** 每屏一个（行 89/90），由 DisplayContent 构造（行 1109）。

### 8.2 可用调试命令

```bash
adb shell dumpsys input                         # IMS 侧窗口列表与焦点
adb shell dumpsys window windows                # WMS 侧窗口状态
adb shell dumpsys window policy                 # 策略与 focusable 规则
adb shell input keyevent KEYCODE_TAB            # 切换焦点
adb shell atrace input wm --time=5              # updateInputWindows 与 wmUpdateFocus
adb logcat -d | grep -i "Focus request"         # 对应 EventLog 行465
```

### 8.3 版本差异（本基线现状）

- **InputWindowInfo 经 Surface 传递**：`applyChangesToSurface`（行 650）+ `syncInputWindows`（行 155），与老资料「WMS 调 `setInputWindows` 传 WindowHandle 数组」不同；native 侧最终仍由 `InputDispatcher::setInputWindows` 消费（行 156 注释）。
- **`mPerDisplayFocusEnabled`**（行 269）：本基线支持 per-display focus 开关，影响 focusable 判定。
- **三种 InputConsumer 并存**：PIP/wallpaper/recents（行 522-524），recents 与 shell transition 关联（注释行 105-111）。
- **厂商定制**：`InputMonitor.java` 无显著 MTK 标记，但 `WindowManagerService` 侧焦点与输入逻辑可能被整机厂扩展，排查时注意行号漂移。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
