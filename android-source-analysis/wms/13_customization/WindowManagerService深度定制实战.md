# WindowManagerService 深度定制实战 Top 10（功能 13）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录（Android 13 / TP1A，含 MTK 定制）
> 核心文件：
> - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java`（`addWindow` 行 1480、`relayoutWindow` 行 2333、`updateFocusedWindowLocked` 行 6144）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\Session.java`（`addToDisplayAsUser` 行 211）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\policy\PhoneWindowManager.java`（`checkAddPermission` 行 2517）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayPolicy.java`（`addWindowLw` 行 1139、`adjustWindowParamsLw` 行 916）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputMonitor.java`（`updateInputWindowsLw` 行 324）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DragDropController.java`（`performDrag` 行 97）
> - `源码根目录\frameworks\base\core\java\android\view\WindowManager.java`（`FLAG_SECURE` 行 1876）
> - `源码根目录\frameworks\base\core\java\android\view\SurfaceControl.java`（`setSecure` 行 3391、`setFrameRate` 行 3654）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\AppTransitionController.java`（类声明行 110、`handleAppTransitionReady` 行 182）
> - `源码根目录\frameworks\base\core\java\android\window\DisplayWindowPolicyController.java`（抽象类行 35，已迁移到此路径）
>
> 一句话摘要：WMS 定制 = 在「窗口准入、图层叠放、层级焦点、系统栏、转场动画、输入区域、多屏归属、性能高刷、拖拽、安全」十个职责面上找到最小 hook 点，注入产品策略，并用属性开关保证可回退。机制基础见本系列 01-12 专题；案例可照抄代码见各案例给出的 demo 链接。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

WMS 是 Android 窗口体系的**全局仲裁者**：它决定哪个窗口能加入系统、加在哪块屏、盖在谁上面、谁拿焦点、谁接收触摸、什么时候播放转场动画、哪一个图层是 Secure。所谓「WMS 深度定制」，不是重写窗口管理器，而是在已有决策链上**替换判定条件、插入策略、调整时序**。

定制需求通常来自四类场景：

1. **安全合规**：全局水印、防截屏、敏感窗口隔离；
2. **车机/大屏**：多屏异显、窗口跨屏拖拽、系统栏重排；
3. **交互体验**：置顶与焦点强控、分屏与小窗规则、转场动画替换；
4. **性能功耗**：高刷联动、触摸区域裁剪、输入延迟优化。

与 SF 定制（加层/改属性/调策略）不同，WMS 定制的主战场是**策略与时序**：它持有 `mGlobalLock`，掌管 WindowState 树，最终通过 `SurfaceControl.Transaction` 把决策结果交给 SF 执行。

### 1.2 为什么（Why）

1. **为什么必须改系统层**：水印、防截屏、全局置顶作用于所有 App，App 自己加一层既拿不到跨进程权限，也无法覆盖系统窗口（`PhoneWindowManager.checkAddPermission` 行 2517-2559 对系统类型窗口有独立鉴权）。
2. **为什么入口集中在 `addWindow`**：所有窗口加入都经 `Session.addToDisplayAsUser`（行 211-216）转调 `WindowManagerService.addWindow`（行 1480），这是做「全局准入策略」的单一收口点。
3. **为什么属性变更走 `relayoutWindow`**：窗口运行时改 flag/size/visibility 都进 `relayoutWindow`（行 2333），`FLAG_SECURE` 的动态变化也在这里被同步到图层（行 2459-2460）。
4. **为什么焦点与输入要分开改**：焦点决策在 `WindowManagerService.updateFocusedWindowLocked`（行 6144-6148），输入窗口更新在 `InputMonitor.updateInputWindowsLw`（行 324-329）；只改前者不改后者，会出现「焦点对了但触摸没跟上」。
5. **为什么多屏归属要在 WMS 侧做**：`DisplayWindowPolicyController` 已迁移到 `core/java/android/window/`（行 35），它提供 `canContainActivities` / `canActivityBeLaunched`（行 109/115）等抽象，虚拟屏能放哪些 Activity 属于 WMS 策略，而不是 SF 的图层职责。
6. **为什么必须有开关**：WMS 的每次决策都影响所有窗口，一次误判就是全局黑屏或输入失效——`persist.sys.demo.xxx` 类属性开关是上线前置条件。

### 1.3 怎么做（How）

一句话：**需求归类 → 找到决策点或时序点 → 最小改动 + 属性开关 → 用 `dumpsys window` / `dumpsys input` 回归 → 多屏与横竖屏验证**。详细 hook 点在第 2 章，落地流程在第 3 章，十个案例在第 4 章。

### 1.4 定制切入点地图

```mermaid
graph TD
    REQ["WMS 定制需求"]
    REQ --> A["准入面"]
    REQ --> B["叠层面"]
    REQ --> C["层级焦点面"]
    REQ --> D["系统栏面"]
    REQ --> E["转场面"]
    REQ --> F["输入面"]
    REQ --> G["多屏与分屏面"]
    REQ --> H["性能高刷面"]
    REQ --> I["拖拽面"]
    REQ --> J["安全面"]
    A --> A1["addWindow 与 checkAddPermission"]
    B --> B1["Watermark 与 Transaction setLayer"]
    C --> C1["updateFocusedWindowLocked"]
    D --> D1["DisplayPolicy addWindowLw"]
    E --> E1["AppTransitionController"]
    F --> F1["InputMonitor updateInputWindowsLw"]
    G --> G1["DisplayWindowPolicyController"]
    H --> H1["SurfaceControl setFrameRate"]
    I --> I1["DragDropController performDrag"]
    J --> J1["FLAG_SECURE 与 setSecure"]
```

**知识点评述**：拿到需求先问「它属于哪个面」。**准入面、层级焦点面、叠层面是最高频的三块**——水印、置顶、防截屏都落在这三块；多屏和拖拽是车机项目的主战场。记住一条边界：WMS 负责「决定谁在哪、什么属性」，SF 负责「把决定画出来」，不要越过边界去改合成器。

---

## 2. 核心代码剖析：十个职责面的 hook 点

### 2.0 hook 点总表（行号均已核实）

| # | hook 点 | 文件与行号 | 可改内容 |
|---|---|---|---|
| 1 | `addToDisplayAsUser` | `frameworks/base/services/core/java/com/android/server/wm/Session.java` 行 211-216 | 应用侧加窗口的统一入口，可加包名/进程级准入拦截 |
| 2 | `addWindow` | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` 行 1480-1492 | 全局窗口准入、Display 访问校验、类型白名单 |
| 3 | `checkAddPermission` | `frameworks/base/services/core/java/com/android/server/policy/PhoneWindowManager.java` 行 2517-2559 | 系统窗口类型权限判定，可加车机专属签名白名单 |
| 4 | `relayoutWindow` | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` 行 2333-2377 | 运行时属性/尺寸/可见性变更的统一入口 |
| 5 | `FLAG_SECURE` 同步 | 同上文件行 2459-2460 | 动态切换 Secure 图层属性 |
| 6 | `addWindowLw` | `frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java` 行 1139-1199 | 状态栏/导航栏识别与 inset provider 注册 |
| 7 | `adjustWindowParamsLw` | 同上文件行 916 | 窗口参数归一化，可注入车机专属尺寸/位置约束 |
| 8 | `updateFocusedWindowLocked` | `WindowManagerService.java` 行 6144-6148 | 焦点决策转发点，可加「强制焦点窗口」策略 |
| 9 | `updateInputWindowsLw` | `frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java` 行 324-329 | 输入窗口更新调度，可改更新时机与节流策略 |
| 10 | `handleAppTransitionReady` | `frameworks/base/services/core/java/com/android/server/wm/AppTransitionController.java` 行 182-188 | 转场是否放行的决策点，可替换动画选择逻辑 |
| 11 | `performDrag` | `frameworks/base/services/core/java/com/android/server/wm/DragDropController.java` 行 97-140 | 拖拽发起校验，行 138 标注多屏 TODO，是跨屏拖拽的定制入口 |
| 12 | `setSecure` | `frameworks/base/core/java/android/view/SurfaceControl.java` 行 3391-3399 | Secure 标志真正落到图层的接口 |
| 13 | `setFrameRate` | 同上文件行 3654-3660 | 按窗口/图层设置目标帧率，高刷联动落地点 |
| 14 | `DisplayWindowPolicyController` | `frameworks/base/core/java/android/window/DisplayWindowPolicyController.java` 行 35、98、109-131 | 虚拟屏/副屏能容纳哪些 Activity 与窗口模式 |
| 15 | `Watermark` | `frameworks/base/services/core/java/com/android/server/wm/Watermark.java` 行 57-132、134-143 | AOSP 官方水印实现，可复用其叠层创建方式 |

> 说明：表中相对路径均相对 AOSP 源码根目录；首次出现的完整绝对路径见文首核心文件清单。行号随厂商分支漂移时，请按方法名检索对齐。

### 2.1 准入链：Session → WMS.addWindow → Policy

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 1480-1492
public int addWindow(Session session, IWindow client, LayoutParams attrs, int viewVisibility,
        int displayId, int requestUserId, InsetsVisibilities requestedVisibilities,
        InputChannel outInputChannel, InsetsState outInsetsState,
        InsetsSourceControl[] outActiveControls) {
    Arrays.fill(outActiveControls, null);
    int[] appOp = new int[1];
    final boolean isRoundedCornerOverlay = (attrs.privateFlags
            & PRIVATE_FLAG_IS_ROUNDED_CORNERS_OVERLAY) != 0;
    int res = mPolicy.checkAddPermission(attrs.type, isRoundedCornerOverlay, attrs.packageName,
            appOp);                                   // 行 1488：Policy 先做类型鉴权
    if (res != ADD_OKAY) {
        return res;                                   // 行 1490-1491：不通过就直接拒绝
    }
```

**描述**：应用进程通过 `Session.addToDisplayAsUser`（行 211-216）把请求转给 `addWindow`；`addWindow` 第一件事就是让 `WindowManagerPolicy` 判定类型权限，随后才进入 `mGlobalLock`，做 Display 存在性检查（行 1505-1511）与 `hasAccess` 校验（行 1512-1518）。**前一步是 Binder 调用，后一步是 `WindowState` 创建与层级分配**。定制全局准入策略时，最安全的位置是 `checkAddPermission` 返回前或 `addWindow` 的 `res != ADD_OKAY` 分支。

| 校验点 | 行号 | 返回值 | 定制含义 |
|---|---|---|---|
| `checkAddPermission` | 1488-1492 | `ADD_PERMISSION_DENIED` | 系统窗口类型权限不足 |
| `getDisplayContentOrCreate` | 1505-1511 | `ADD_INVALID_DISPLAY` | 目标屏不存在 |
| `displayContent.hasAccess` | 1512-1518 | `ADD_INVALID_DISPLAY` | 无该屏访问权 |
| `mWindowMap.containsKey` | 1520-1523 | `ADD_DUPLICATE_ADD` | 重复添加 |
| Presentation 类型校验 | 1540-1552 | `ADD_INVALID_DISPLAY` | 私有屏/公开演示屏不匹配 |

**知识点评述**：这张表就是「拒绝原因速查表」。线上遇到窗口加不上，先 `adb shell dumpsys window` 看窗口是否出现，再对照返回值定位是权限、Display 还是重复添加——比盲目加日志快得多。

### 2.2 动态属性链：relayoutWindow 与 FLAG_SECURE 同步

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 2333-2345
public int relayoutWindow(Session session, IWindow client, LayoutParams attrs,
        int requestedWidth, int requestedHeight, int viewVisibility, int flags,
        ClientWindowFrames outFrames, MergedConfiguration mergedConfiguration,
        SurfaceControl outSurfaceControl, InsetsState outInsetsState,
        InsetsSourceControl[] outActiveControls, Bundle outSyncIdBundle) {
    Arrays.fill(outActiveControls, null);
    int result = 0;
    boolean configChanged = false;
    final long origId = Binder.clearCallingIdentity();
    synchronized (mGlobalLock) {                      // 行 2344：全局锁内处理
        final WindowState win = windowForClientLocked(session, client, false);
```

```java
// 同文件行 2459-2460：flag 变化时同步到图层
if ((flagChanges & FLAG_SECURE) != 0 && winAnimator.mSurfaceController != null) {
    winAnimator.mSurfaceController.setSecure(win.isSecureLocked());
}
```

**描述**：`relayoutWindow` 是窗口运行期的「总闸门」：行 2361 调 `displayPolicy.adjustWindowParamsLw` 归一化参数，行 2371-2376 禁止运行中改 type，行 2459-2460 把 `FLAG_SECURE` 变化同步到图层。`WindowManager.LayoutParams.FLAG_SECURE` 定义在 `WindowManager.java` 行 1876（`0x00002000`），`WindowState.isSecureLocked` 在 `WindowState.java` 行 2144，最终由 `WindowSurfaceController.setSecure`（行 210）包装 `SurfaceControl.Transaction.setSecure`（`SurfaceControl.java` 行 3391-3399）落到 SF。**前一步是 App 调 `View` 的 flag 变更，后一步是合成器拿到 secure 属性**。

```mermaid
flowchart TD
    APP["App 修改 LayoutParams flags"] --> SESSION["Session updateLayout"]
    SESSION --> RELAYOUT["WMS relayoutWindow"]
    RELAYOUT --> DIFF["计算 flagChanges"]
    DIFF -->|SECURE 位变化| SURFACE["WindowSurfaceController setSecure"]
    SURFACE --> TX["SurfaceControl Transaction setSecure"]
    TX --> SF["SF 图层标记 SECURE"]
    DIFF -->|其他 flag| LAYOUT["继续布局与 inset 计算"]
```

**知识点评述**：**防截屏的成败就在最后一公里**。只给 App 设置 `FLAG_SECURE` 而不经过这条链（比如直接改 Java 字段），图层不会变 secure，截屏工具照样能拿到像素。demo 里验证时一定要抓 `dumpsys window` 里的窗口 flag 与图层的 secure 属性两边。

### 2.3 叠层面：AOSP 官方 Watermark 的可复用骨架

```java
// frameworks/base/services/core/java/com/android/server/wm/Watermark.java 行 113-127
SurfaceControl ctrl = null;
try {
    ctrl = dc.makeOverlay()                           // 行 115：DisplayContent 创建 overlay
            .setName(TITLE)
            .setBLASTLayer()
            .setFormat(PixelFormat.TRANSLUCENT)
            .setCallsite(TITLE)
            .build();
    t.setLayer(ctrl, WindowManagerPolicyConstants.WATERMARK_LAYER)
            .setPosition(ctrl, 0, 0)
            .show(ctrl);                              // 行 121-123：设层级与位置并显示
    // Ensure we aren't considered as obscuring for Input purposes.
    InputMonitor.setTrustedOverlayInputInfo(ctrl, t, dc.getDisplayId(), TITLE);
} catch (OutOfResourcesException e) {
}
```

**描述**：官方 `Watermark` 类（`Watermark.java` 行 39）用 `DisplayContent.makeOverlay()` 建层，`WATERMARK_LAYER` 常量定义在 `core/java/android/view/WindowManagerPolicyConstants.java` 行 244（值为 `TYPE_LAYER_MULTIPLIER * 100`），并通过 `InputMonitor.setTrustedOverlayInputInfo`（行 687）声明「不遮挡输入」。绘制走 `BLASTBufferQueue`，`positionSurface`（行 134-141）随屏幕尺寸变化更新 buffer。定制动态水印时，继承这个骨架改文字生成与刷新频率即可。

| 定制项 | 修改位置 | 注意点 |
|---|---|---|
| 水印文字 | 构造函数行 65-79 的 token 解码逻辑 | 官方用 hex 编码，可改为属性/时间/随机码 |
| 刷新频率 | `drawIfNeeded` 行 143 | 默认按需重绘；动态内容建议 1fps 节流 |
| 层级 | 行 121 `WATERMARK_LAYER` | 不要盲目用 `Integer.MAX_VALUE`，会压过系统关键层 |
| 触摸 | 行 125 `setTrustedOverlayInputInfo` | 缺了这句水印层可能吃掉全屏触摸 |

### 2.4 系统栏面：DisplayPolicy.addWindowLw

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayPolicy.java 行 1139-1161
void addWindowLw(WindowState win, WindowManager.LayoutParams attrs) {
    switch (attrs.type) {
        case TYPE_NOTIFICATION_SHADE:
            mNotificationShade = win;
            break;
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
```

**描述**：`addWindowLw` 按窗口类型登记系统栏：状态栏登记为 `ITYPE_STATUS_BAR` / `ITYPE_TOP_MANDATORY_GESTURES` / `ITYPE_TOP_TAPPABLE_ELEMENT` 的 inset provider（行 1159-1163），导航栏分支在行 1165 起登记底部与左右手势区。**前一步是 `addWindow` 创建完 `WindowState`，后一步是 `DisplayContent` 的 inset 计算**。车机要隐藏/重排系统栏，优先改这里的 `setInsetProvider` 注册与 `getStatusBarHeight` 来源，而不是改 App 的 `SYSTEM_UI_FLAG`。

| 系统栏类型 | 登记项 | 可定制效果 |
|---|---|---|
| `TYPE_STATUS_BAR` | `ITYPE_STATUS_BAR` 等 3 项 | 状态栏高度、手势区、刘海触摸区 |
| `TYPE_NAVIGATION_BAR` | 底部/左右手势 inset | 导航栏隐藏、手势宽窄、车机硬按键映射 |
| `TYPE_NOTIFICATION_SHADE` | `mNotificationShade` | 下拉阴影的层级引用 |

### 2.5 焦点面：updateFocusedWindowLocked 与输入焦点分离

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 6144-6149
boolean updateFocusedWindowLocked(int mode, boolean updateInputWindows) {
    Trace.traceBegin(TRACE_TAG_WINDOW_MANAGER, "wmUpdateFocus");
    boolean changed = mRoot.updateFocusedWindowLocked(mode, updateInputWindows);
    Trace.traceEnd(TRACE_TAG_WINDOW_MANAGER);
    return changed;
}
```

```java
// frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java 行 358-364
void setInputFocusLw(WindowState newWindow, boolean updateInputWindows) {
    ProtoLog.v(WM_DEBUG_FOCUS_LIGHT, "Input focus has changed to %s display=%d",
            newWindow, mDisplayId);
    final IBinder focus = newWindow != null ? newWindow.mInputChannelToken : null;
    if (focus == mInputFocus) {
        return;
    }
```

**描述**：WMS 的焦点决策最终委托给 `RootWindowContainer.updateFocusedWindowLocked`（行 6146），输入焦点则由 `InputMonitor.setInputFocusLw`（行 358）同步到 `InputDispatcher`。`relayoutWindow` 中也会因 flag 变化触发（`focusMayChange`，行 2452-2454）。**定制「强制焦点」必须同时考虑两条链**：只改窗口焦点，输入 focus token 不变，会出现视觉高亮与触摸接收方不一致。

```mermaid
sequenceDiagram
    participant C as 客户端
    participant S as Session
    participant W as WindowManagerService
    participant R as RootWindowContainer
    participant I as InputMonitor
    C->>S: relayout 请求
    S->>W: updateViewVisibility
    W->>W: 计算 focusMayChange
    W->>R: updateFocusedWindowLocked
    R-->>W: changed
    W->>I: setInputFocusLw
    I->>I: 更新 InputFocus token
    W->>I: updateInputWindowsLw
```

### 2.6 输入面：updateInputWindowsLw 与可触摸区域

```java
// frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java 行 324-329
void updateInputWindowsLw(boolean force) {
    if (!force && !mUpdateInputWindowsNeeded) {
        return;
    }
    scheduleUpdateInputWindows();                     // 行 328：投递到 mHandler 异步合并
}
```

同文件行 311-315 给 `InputWindowHandle` 设置裁剪区与可触摸区域：

```java
inputWindowHandle.setTouchableRegionCrop(touchableRegionCrop);
// ...
inputWindowHandle.setTouchableRegion(mTmpRegion);     // 行 315：真正决定「哪里能点」
```

**描述**：`updateInputWindowsLw` 只是「调度器」，`scheduleUpdateInputWindows`（行 331-340）把更新 post 到 `mHandler`，避免每次布局都同步重建输入窗口列表；紧急场景可用 `updateInputWindowsImmediately`（行 346-352）在同一事务里立即合并。触摸区域由 `setTouchableRegion` 落到 `InputWindowHandle`，最终交给 `InputDispatcher`。**定制触摸穿透、异形屏手势区时，改的是 `mTmpRegion` 的生成逻辑，而不是焦点逻辑。**

| 定制目标 | hook 点 | 风险 |
|---|---|---|
| 输入更新节流 | `updateInputWindowsLw` 行 324 | 节流过度导致触摸落到旧窗口 |
| 立即生效 | `updateInputWindowsImmediately` 行 346 | 同步执行会拉长 relayout 耗时 |
| 触摸区域裁剪 | `setTouchableRegionCrop` 行 311 | 裁剪错误会让控件点不到 |
| 叠层不吞触摸 | `setTrustedOverlayInputInfo` 行 687 | 漏加会让水印层吃掉输入 |

### 2.7 转场面：AppTransitionController 的放行与替换

```java
// frameworks/base/services/core/java/com/android/server/wm/AppTransitionController.java 行 182-189
void handleAppTransitionReady() {
    mTempTransitionReasons.clear();
    if (!transitionGoodToGo(mDisplayContent.mOpeningApps, mTempTransitionReasons)
            || !transitionGoodToGo(mDisplayContent.mChangingContainers, mTempTransitionReasons)
            || !transitionGoodToGoForTaskFragments()) {
        return;                                       // 行 187：未就绪直接不放行
    }
    Trace.traceBegin(Trace.TRACE_TAG_WINDOW_MANAGER, "AppTransitionReady");
```

**描述**：类声明在行 110，构造函数在行 134-138；`handleAppTransitionReady` 是转场放行的总入口：先 `transitionGoodToGo` 三个集合，再走 `Transition` 动画选择。要在系统层替换动画，可用 WMS 的 `overridePendingAppTransitionRemote`（`WindowManagerService.java` 行 3117-3133），它先校验 `CONTROL_REMOTE_APP_TRANSITION_ANIMATIONS` 权限（行 3119-3123），再按 displayId 找到 `DisplayContent` 覆盖动画（行 3125-3133）；多缩略图路径在行 3101-3113。

```mermaid
stateDiagram-v2
    [*] --> 收集窗口
    收集窗口 --> 就绪判定: transitionGoodToGo
    就绪判定 --> 收集窗口: 未就绪
    就绪判定 --> 动画选择: 全部通过
    动画选择 --> 远程动画: overridePendingAppTransitionRemote
    动画选择 --> 默认动画: 无覆盖
    远程动画 --> 播放
    默认动画 --> 播放
    播放 --> [*]
```

### 2.8 多屏与分屏面：DisplayWindowPolicyController

```java
// frameworks/base/core/java/android/window/DisplayWindowPolicyController.java 行 35、98、109-117
public abstract class DisplayWindowPolicyController {
    // ...
    public final void setSupportedWindowingModes(Set<Integer> supportedWindowingModes) {
        synchronized (mSupportedWindowingModes) {
            mSupportedWindowingModes.clear();
            mSupportedWindowingModes.addAll(supportedWindowingModes);
        }
    }
    public abstract boolean canContainActivities(@NonNull List<ActivityInfo> activities,
            @WindowConfiguration.WindowingMode int windowingMode);
    public abstract boolean canActivityBeLaunched(@NonNull ActivityInfo activityInfo,
            @WindowConfiguration.WindowingMode int windowingMode, int launchingFromDisplayId,
            boolean isNewTask);
```

**描述**：本基线里旧的 `DisplayWindowPolicy` 已迁移为 `android.window.DisplayWindowPolicyController`，路径是 `frameworks/base/core/java/android/window/DisplayWindowPolicyController.java`（行 35），不要沿用旧包名。默认只支持全屏模式（行 60-64），可通过 `setSupportedWindowingModes`（行 98）放开分屏/小窗；`canContainActivities`（行 109）和 `canActivityBeLaunched`（行 115）决定副屏能放什么。WMS 侧的辅助类是 `DisplayWindowPolicyControllerHelper`（同 wm 目录）。**业务边界：这里决定「哪些 Activity 可以出现在虚拟屏」，至于窗口显示在哪个 DisplayArea，由 `DisplayAreaPolicy.DefaultProvider`（`DisplayAreaPolicy.java` 行 95）与 `DisplayAreaPolicyBuilder`（行 145）负责。**

### 2.9 拖拽面：performDrag 的多屏缺口

```java
// frameworks/base/services/core/java/com/android/server/wm/DragDropController.java 行 97-107
IBinder performDrag(int callerPid, int callerUid, IWindow window, int flags,
        SurfaceControl surface, int touchSource, float touchX, float touchY,
        float thumbCenterX, float thumbCenterY, ClipData data) {
    // ...
    final IBinder dragToken = new Binder();
    final boolean callbackResult = mCallback.get().prePerformDrag(window, dragToken,
            touchSource, touchX, touchY, thumbCenterX, thumbCenterY, data);
```

同文件行 138 明确标注：`// !!! TODO(multi-display): support other displays`，行 140 取的是 `callingWin.getDisplayContent()`。

**描述**：`performDrag` 先走 `IDragDropCallback.prePerformDrag`（行 106-107，可被厂商扩展拒绝），持 `mGlobalLock` 校验请求窗口能否接收触摸（行 121-126），然后**只使用发起窗口所在的 DisplayContent**（行 140）。这就是车机跨屏拖拽必须自己补的原因：AOSP 基线在此处没有跨屏投放逻辑。定制点在 `prePerformDrag` 回调与 `DragState` 的投放目标判定。

### 2.10 安全与高刷面：两条落地到图层的链

| 定制 | 入口 | 落地点 | 关键行号 |
|---|---|---|---|
| 防截屏 | `FLAG_SECURE` | `SurfaceControl.Transaction.setSecure` | `WindowManager.java` 1876 → `WMS.java` 2459 → `SurfaceControl.java` 3391 |
| 高刷联动 | 窗口帧率策略 | `SurfaceControl.Transaction.setFrameRate` | `SurfaceControl.java` 3654-3660 |
| 帧率优先级 | 图层优先级 | `setFrameRateSelectionPriority` | `SurfaceControl.java` 2939 |
| 截屏抓取 | `captureDisplay` | `DisplayContent` 行 4815 | 安全层需在此被排除 |

**描述**：`WindowManager.FLAG_SECURE` 是 Java 侧声明，`SurfaceControl.Transaction.setSecure`（`SurfaceControl.java` 行 3391-3399）才是 SF 认识的图层属性；`setFrameRate`（行 3654-3660）把帧率与兼容策略下传给 native（行 3659）。**高刷联动的正确姿势是「窗口策略 → 图层帧率 → SF 决策」三段式**，不要直接改面板刷新率——面板切频由驱动负责，WMS 只能提出请求。

---

## 3. 执行流程（Mermaid 定制流程图）

### 3.1 需求落地标准流程

```mermaid
flowchart TD
    R["产品需求"] --> C["归类到十个职责面"]
    C --> H["选 hook 点 决策条件 或 时序"]
    H --> P["最小改动原型"]
    P --> SW["属性开关 默认关"]
    SW --> REG["回归 多屏 横竖屏 输入 功耗"]
    REG -->|有副作用| C
    REG -->|通过| SHIP["合入 并配套 dumpsys 扩展"]
```

### 3.2 窗口准入到图层的关键时序

```mermaid
sequenceDiagram
    participant A as 应用进程
    participant S as Session
    participant W as WindowManagerService
    participant P as PhoneWindowManager
    participant D as DisplayPolicy
    participant F as SurfaceFlinger
    A->>S: addToDisplayAsUser
    S->>W: addWindow
    W->>P: checkAddPermission
    P-->>W: ADD_OKAY 或 拒绝
    W->>W: 校验 Display 与 hasAccess
    W->>D: addWindowLw 登记系统栏
    A->>W: relayoutWindow
    W->>W: 计算 flagChanges
    W->>F: Transaction setSecure setFrameRate
```

**知识点评述**：这两张图合起来就是定制的工作流：**第一张管「怎么改」，第二张管「改在哪」**。任何 hook 都应该能在第二张图上找到位置；找不到，说明改错了层。

---

## 4. 实战 Top 10：市面上的 WMS 定制案例

> 每个案例含：背景 / 定制思路 / 修改内容 / 风险与注意。行号已核实处直接给出；厂商分支请按方法名对齐。案例配套 Demo 文档路径按规范给出。

### 案例 1：全局窗口水印与自定义叠层

- **背景**：政企/车机设备要求所有界面叠加水印（工号、时间、随机码），防止拍照泄露；App 侧实现无法覆盖系统窗口。
- **定制思路**：走「叠层面」——复用 `Watermark.java` 的 `DisplayContent.makeOverlay()` + `BLASTBufferQueue` 骨架（`Watermark.java` 行 57-132），把静态 hex 文字换成动态内容，按 1fps 节流重绘。
- **修改内容**：① 在 `Watermark` 构造函数后接入属性 `persist.sys.demo.watermark.enable`；② 文字生成改为读取属性/时间；③ 行 121 仍用 `WATERMARK_LAYER`（`WindowManagerPolicyConstants.java` 行 244），不要盲目 `MAX_VALUE`；④ 保留行 125 `setTrustedOverlayInputInfo` 避免吞触摸；⑤ 每块 Display 一个水印层（`positionSurface` 行 134）。
- **风险与注意**：全屏层会挡输入；重绘过频拖慢帧率；多屏漏建层会出现「副屏没水印」。
- **Demo**：[全局窗口水印Demo.md](../demos/01_global_watermark/全局窗口水印Demo.md)

### 案例 2：窗口置顶与焦点管控

- **背景**：车机导航/语音助手必须压过普通应用，且返回桌面后仍保持输入焦点。
- **定制思路**：「层级焦点面」——在 `WMS.addWindow`（行 1480）按包名提升 layer，并在 `updateFocusedWindowLocked`（行 6144-6148）注入强制焦点策略；输入焦点通过 `InputMonitor.setInputFocusLw`（行 358）同步。
- **修改内容**：① `addWindow` 中对白名单包名设置更高 layer（走 `WindowStateAnimator` 的层级计算）；② `updateFocusedWindowLocked` 前插入白名单分支返回目标窗口；③ 用属性 `persist.sys.demo.top.enable` 控制；④ 校验 `checkAddPermission`（`PhoneWindowManager.java` 行 2517）防止被第三方伪造类型。
- **风险与注意**：强制焦点会打断输入法/锁屏；白名单必须带签名校验；忘记同步输入焦点会造成「看得见点不动」。
- **Demo**：[置顶与焦点管控Demo.md](../demos/02_focus_top/置顶与焦点管控Demo.md)

### 案例 3：分屏与小窗策略定制

- **背景**：车机/平板要求指定应用禁止分屏、指定应用强制小窗；虚拟屏支持的窗口模式由产品定义。
- **定制思路**：「多屏与分屏面」——`DisplayWindowPolicyController.setSupportedWindowingModes`（行 98）放开模式，`canContainActivities`（行 109）/ `canActivityBeLaunched`（行 115）按包名过滤；WMS 侧 `DisplayAreaPolicy.DefaultProvider`（`DisplayAreaPolicy.java` 行 95）决定落在哪个 DisplayArea。
- **修改内容**：① 继承 `DisplayWindowPolicyController`（行 35）实现包名白名单；② 用属性配置支持的窗口模式集合；③ `DisplayAreaPolicyBuilder`（行 145）注册自定义层级规则；④ 通过 `dumpsys window containers` 验证。
- **风险与注意**：与 ATMS 的分屏规则冲突时以 WMS 的 DisplayArea 约束为准；旧类名 `DisplayWindowPolicy` 已迁移，勿沿用。
- **Demo**：[分屏与小窗策略Demo.md](../demos/03_multitask/分屏与小窗策略Demo.md)

### 案例 4：多屏异显窗口归属策略

- **背景**：中控、仪表、副驾屏内容必须隔离；仪表屏不能出现娱乐 App。
- **定制思路**：「多屏归属面」——在 `addWindow` 的 Display 校验处（`WMS.java` 行 1505-1518）扩展归属策略，并用 `DisplayWindowPolicyController.canContainActivities`（行 109）做应用级过滤。
- **修改内容**：① `getDisplayContentOrCreate`（行 1505）后追加 DisplayId → 允许包名映射；② 拒绝时返回 `ADD_INVALID_DISPLAY`（行 1510/1517）保持语义一致；③ `DisplayWindowPolicyControllerHelper`（wm 目录）同步策略；④ 属性 `persist.sys.demo.multidisplay.enable` 控制。
- **风险与注意**：`TYPE_PRESENTATION` / `TYPE_PRIVATE_PRESENTATION` 有独立校验（行 1540-1552），别漏改；多屏 shared lock 上做耗时映射会拖慢整个 WMS。
- **Demo**：[多屏异显窗口策略Demo.md](../demos/04_multidisplay/多屏异显窗口策略Demo.md)

### 案例 5：系统栏与状态栏定制

- **背景**：车机无状态栏、只保留虚拟导航栏；或需要把状态栏高度改成产品定义值。
- **定制思路**：「系统栏面」——`DisplayPolicy.addWindowLw`（行 1139）在 `TYPE_STATUS_BAR` 分支（行 1144-1164）控制 inset provider 的注册，`TYPE_NAVIGATION_BAR` 分支（行 1165 起）控制手势区。
- **修改内容**：① 用属性决定是否调用 `setInsetProvider(ITYPE_STATUS_BAR, ...)`；② 修改 `getStatusBarHeight`（行 1148）来源为产品配置；③ `adjustWindowParamsLw`（行 916）中归一化系统栏尺寸；④ `dumpsys window displays` 验证 inset。
- **风险与注意**：inset 移除后刘海/手势区会与内容重叠；第三方 App 依赖 `SYSTEM_UI_FLAG_FULLSCREEN`，需回归。
- **Demo**：[系统栏定制Demo.md](../demos/05_systembar/系统栏定制Demo.md)

### 案例 6：窗口转场动画替换

- **背景**：车机要求统一淡入淡出，去掉系统默认的 scale/滑入动画，降低动画掉帧。
- **定制思路**：「转场面」——在 `AppTransitionController.handleAppTransitionReady`（行 182-188）的 `transitionGoodToGo` 之后替换动画选择；对外可用 WMS 的 `overridePendingAppTransitionRemote`（行 3117-3133）注入远程动画。
- **修改内容**：① 新增 `RemoteAnimationAdapter` 并校验 `CONTROL_REMOTE_APP_TRANSITION_ANIMATIONS`（行 3119）；② 按 displayId 定位 `DisplayContent`（行 3125）；③ 多行缩略图场景用 `overridePendingAppTransitionMultiThumbFuture`（行 3101-3113）；④ 属性开关控制是否启用。
- **风险与注意**：远程动画未及时结束会卡住 `transitionGoodToGo`；锁屏/来电等转场要排除；多屏要逐屏调用。
- **Demo**：[窗口转场动画替换Demo.md](../demos/06_transition/窗口转场动画替换Demo.md)

### 案例 7：输入区域与触摸焦点定制

- **背景**：异形屏边缘误触、悬浮窗需要「看得见但点不到」、车机旋钮焦点与触摸焦点不一致。
- **定制思路**：「输入面」——`InputMonitor.updateInputWindowsLw`（行 324-329）控制更新时机，`setTouchableRegion`（行 315）与 `setTouchableRegionCrop`（行 311）控制可点区域，`setInputFocusLw`（行 358）同步焦点。
- **修改内容**：① 在系统叠层创建时调 `InputMonitor.setTrustedOverlayInputInfo`（行 687）；② 按产品安全区裁剪 `mTmpRegion`；③ 偶发输入不更新时用 `updateInputWindowsImmediately`（行 346）在同一事务合并；④ 属性 `persist.sys.demo.touch_region.enable` 控制。
- **风险与注意**：裁剪过度会让按钮点不到；异步 post 改同步会拉长 relayout；必须 `dumpsys input` 验证窗口 handle。
- **Demo**：[输入区域与触摸焦点Demo.md](../demos/07_touch_region/输入区域与触摸焦点Demo.md)

### 案例 8：窗口性能与高刷联动

- **背景**：导航地图需要 60fps、视频窗口 30fps、仪表 30fps 稳定低刷；静止时降频省电。
- **定制思路**：「性能高刷面」——走「窗口策略 → 图层帧率 → SF 决策」三段式，用 `SurfaceControl.Transaction.setFrameRate`（`SurfaceControl.java` 行 3654-3660）与 `setFrameRateSelectionPriority`（行 2939）。
- **修改内容**：① 在 `relayoutWindow`（`WMS.java` 行 2333）之后按窗口类型计算目标帧率；② `setFrameRate` 传入 `compatibility` 与 `changeFrameRateStrategy`（行 3656-3659）；③ 采用滞后策略：连续 N 帧稳定才降频；④ 属性 `persist.sys.demo.refresh.enable` 控制。
- **风险与注意**：Panels 切频会闪一下，频繁切换更耗电；WMS 只能请求，实际切频由 SF/驱动决定（详见 `sf/07` 与 `sf/demos/08`）。
- **Demo**：[窗口性能与高刷联动Demo.md](../demos/08_perf_refresh/窗口性能与高刷联动Demo.md)

### 案例 9：跨屏拖拽与车机手势

- **背景**：中控拖起卡片投放到副驾屏，或把手势映射成跨屏窗口移动。
- **定制思路**：「拖拽面」——`DragDropController.performDrag`（行 97-140）行 138 明确有 `TODO(multi-display)`，行 140 只取发起屏的 DisplayContent；必须在 callback 与投放判定里补上目标屏。
- **修改内容**：① 扩展 `IDragDropCallback.prePerformDrag`（行 106-107）接收目标 DisplayId；② 在 `DragState` 的投放分支按目标屏解析窗口；③ `mGlobalLock` 内只做轻量判定，跨屏事务在锁外准备；④ 属性 `persist.sys.demo.cross_drag.enable` 控制。
- **风险与注意**：拖拽图标层要跨 layerStack，否则另一屏看不到；跨屏输入坐标要换算；AOSP 基线无现成跨屏实现，务必自测多指与中断。
- **Demo**：[跨屏拖拽Demo.md](../demos/09_cross_display_drag/跨屏拖拽Demo.md)

### 案例 10：窗口安全与防截屏

- **背景**：银行/车机支付页面禁止截屏、录屏与投屏抓取；同时要给合规审计留痕。
- **定制思路**：「安全面」——`FLAG_SECURE`（`WindowManager.java` 行 1876）→ `WMS.relayoutWindow` 同步（行 2459-2460）→ `WindowSurfaceController.setSecure`（行 210）→ `SurfaceControl.Transaction.setSecure`（行 3391-3399）；同时关注 `DisplayContent.captureDisplay`（行 4815）的抓取路径。
- **修改内容**：① 在 `addWindow`（行 1480）对白名单包强制 `FLAG_SECURE`；② flag 变化时走既有 setSecure 链，不要绕过；③ 截屏抓取处排除 secure 层；④ 属性 `persist.sys.demo.secure.enable` 控制。
- **风险与注意**：`Display.FLAG_SECURE` 与 `WindowManager.LayoutParams.FLAG_SECURE` 位值与语义不同； secure 层无法做部分特效；必须验证投屏（见本系列 12 专题）与三指截屏两条路径。
- **Demo**：[窗口安全与防截屏Demo.md](../demos/10_security/窗口安全与防截屏Demo.md)

---

## 5. 新手定制指引

### 第 1 步：先读 WMS 系列 01-12

- **读什么**：`wms/01`（WMS 启动）、`wms/02`（加窗口）、`wms/05`（动画）、`wms/06`（输入焦点）、`wms/10`（多屏）、`wms/12`（投屏与安全）。
- **为什么读**：定制是在理解机制的基础上改策略；直接改看不懂的代码等于盲改。
- **答案要点**：一切窗口都经 `addWindow`；一切运行期属性变更都经 `relayoutWindow`；一切图层最终经 `Transaction` 交给 SF。
- **自测**：防截屏的最后一公里是哪个方法？（`SurfaceControl.Transaction.setSecure`，`SurfaceControl.java` 行 3391。）

### 第 2 步：从观测型定制入手

- **读什么**：案例 10 的 `dumpsys` 验证部分 + `wms/12`。
- **为什么读**：观测/开关类改动不改核心决策，风险最低，适合第一个练手。
- **答案要点**：先加属性开关与日志，确认 hook 点真会被走到，再改行为。
- **自测**：为什么先加开关？（线上可回退，灰度可对比。）

### 第 3 步：做一次「准入 + 叠层」定制

- **读什么**：第 2.1、2.3 节 + 案例 1、案例 2。
- **为什么读**：这两块覆盖了 WMS 定制最高频的范式——「拦截决策」与「加一层」。
- **答案要点**：`checkAddPermission`（`PhoneWindowManager.java` 行 2517）做准入；`DisplayContent.makeOverlay()`（`Watermark.java` 行 115）做叠层。
- **自测**：水印层为什么要调 `setTrustedOverlayInputInfo`？（避免被判定为遮挡输入。）

### 第 4 步：动手验证

```bash
adb shell dumpsys window                       # 窗口列表与 flag
adb shell dumpsys window displays              # Display 与 inset 状态
adb shell dumpsys window containers            # DisplayArea 归属
adb shell dumpsys input                        # 输入窗口与焦点
adb shell dumpsys activity activities          # 窗口所属 Activity 与转场状态
adb shell setprop persist.sys.demo.watermark.enable true   # 属性开关
```

---

## 6. 边界说明

### 深入分析（强耦合环节）

- **`mGlobalLock` 与死锁**：WMS 的 `addWindow`（行 1500）、`relayoutWindow`（行 2344）、`performDrag`（行 109）都在全局锁内。锁内禁止做 I/O、Binder 回调或跨屏策略的重计算——先把决策算好，进锁只提交结果。
- **WMS → SF 的提交边界**：`SurfaceControl.Transaction`（`setSecure` 行 3391、`setFrameRate` 行 3654、`setLayer` 行 3068）是 WMS 与 SF 的分界；WMS 只提交属性，合成与渲染由 SF 负责（`sf/` 系列）。
- **输入链路**：`InputMonitor`（行 324/358/687）把窗口与焦点送给 `InputDispatcher`；WMS 之外的输入分发细节见 Input 专题，本系列只讲调用点与策略。
- **Secure 与投屏**：`FLAG_SECURE` 的窗口不会进入非安全 VirtualDisplay；`DisplayContent.captureDisplay`（行 4815）是截屏抓取点，DRM/TEE 解密不在 WMS 职责内（见 `wms/12`）。

### 简要说明（弱相关）

- **ATMS 与 Task 组织**：分屏/小窗的 Task 层级由 ATMS 决定，WMS 只负责 DisplayArea 归属与窗口显示；跨模块定制要两边对齐。
- **SystemUI**：状态栏/导航栏的**绘制内容**在 SystemUI，`DisplayPolicy.addWindowLw`（行 1139）只管窗口登记与 inset，不要把 UI 定制误投到 WMS。
- **面板刷新率**：由 SF 与驱动决定，WMS 的 `setFrameRate` 是请求不是保证。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: WMS 深度定制"]
    SESSION["Session 窗口入口"]
    POLICY["PhoneWindowManager 准入"]
    DISPLAYPOLICY["DisplayPolicy 系统栏"]
    INPUT["InputMonitor 输入窗口"]
    TRANSITION["AppTransitionController 转场"]
    DRAG["DragDropController 拖拽"]
    SURFACE["SurfaceControl Transaction"]
    SF["SurfaceFlinger"]
    DMS["DisplayManagerService 多屏"]
    ATMS["ActivityTaskManagerService 任务"]
    SELF --> SESSION
    SELF --> POLICY
    SELF --> DISPLAYPOLICY
    SELF --> INPUT
    SELF --> TRANSITION
    SELF --> DRAG
    SELF --> SURFACE
    SURFACE -->|图层属性| SF
    SELF -->|DisplayId 与归属| DMS
    SELF -->|Task 与窗口模式| ATMS
    INPUT -->|焦点与触摸| SYSUI["SystemUI 输入反馈"]
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| Session / Binder | `addToDisplayAsUser` 行 211 | `services/core/java/com/android/server/wm/Session.java` | 跨进程窗口请求入口 |
| WindowManagerPolicy | `checkAddPermission` 行 2517 | `services/core/java/com/android/server/policy/PhoneWindowManager.java` | 系统窗口类型鉴权 |
| DisplayPolicy | `addWindowLw` 行 1139 | `services/core/java/com/android/server/wm/DisplayPolicy.java` | 系统栏登记与 inset 提供 |
| InputMonitor | `updateInputWindowsLw` 行 324 | `services/core/java/com/android/server/wm/InputMonitor.java` | 输入窗口与焦点同步 |
| AppTransitionController | `handleAppTransitionReady` 行 182 | `services/core/java/com/android/server/wm/AppTransitionController.java` | 转场放行与动画选择 |
| DragDropController | `performDrag` 行 97 | `services/core/java/com/android/server/wm/DragDropController.java` | 拖拽发起与投放 |
| SurfaceFlinger | `Transaction.setSecure` 行 3391 | `core/java/android/view/SurfaceControl.java` | 图层属性落地与合成 |
| DisplayManagerService | DisplayId 与虚拟屏归属 | `services/core/java/com/android/server/display/DisplayManagerService.java` | 显示设备注册与权限 |
| ActivityTaskManagerService | Task 与窗口模式 | `services/core/java/com/android/server/wm/ActivityTaskManagerService.java` | 任务栈与分屏规则 |

### 7.3 逐模块业务说明

**Session / Binder（入口面）**：把 App 的 `IWindow` 请求转成 WMS 调用。**业务边界：只做转发与身份传递，不做策略决策。**

**PhoneWindowManager（准入面）**：决定某个 type 的窗口能不能加。**业务边界：管「类型权限」，不管「窗口放在哪」；车机定制优先改这里而不是改 App。**

**DisplayPolicy（系统栏面）**：识别状态栏/导航栏并注册 inset provider。**业务边界：管「系统栏作为窗口的身份与占位」，SystemUI 负责画内容。**

**InputMonitor（输入面）**：把 WindowState 转成 InputWindowHandle 并同步焦点。**业务边界：管「窗口的输入属性」，InputDispatcher 管「事件分发」。**

**AppTransitionController / DragDropController（交互面）**：前者管转场是否放行与动画选择，后者管拖拽生命周期。**业务边界：AOSP 的拖拽在行 138 明确缺多屏支持，跨屏属于定制范围。**

**SurfaceControl / SurfaceFlinger（落地面）**：WMS 通过 `Transaction` 提交层级、Secure、帧率等属性。**业务边界：WMS 决定属性，SF 决定怎么合成，面板切频由驱动决定。**

**与其它专题的衔接**：机制基础见 `wms/01`~`wms/12`；显示侧联动见 `sf/01`~`sf/08`；投屏安全见 `wms/12` 与 `sf/demos/10`。

---

## 8. 教学专家补充（核心要点）

### 8.1 定制前必问的五个问题

1. 需求属于哪个面？（用 1.4 的地图定位。）
2. 是改「决策条件」还是改「时序」？（前者改判断，后者改调用顺序/延迟。）
3. 有没有开关与回退？（`persist.sys.demo.xxx` 是标配。）
4. 会不会碰到 `mGlobalLock`？（锁内只提交结果，不做耗时操作。）
5. 多屏/横竖屏/输入法/锁屏场景验证了吗？（多数线上问题出在这四类场景。）

### 8.2 定制十大坑

1. 水印层吞触摸 / 2. 强制焦点不同步输入焦点 / 3. 白名单没带签名校验 / 4. 绕过 `relayoutWindow` 直接改 flag / 5. 分屏策略只改 WMS 不改 ATMS / 6. 系统栏 inset 移除导致内容重叠 / 7. 转场动画未结束卡住放行 / 8. 高刷频繁切换闪烁 / 9. 跨屏拖拽漏换 layerStack / 10. 定制没开关线上无法回退。

### 8.3 调试命令（本基线真实可用）

```bash
adb shell dumpsys window                        # 窗口与 flag
adb shell dumpsys window displays               # Display 与 inset
adb shell dumpsys window containers             # DisplayArea 归属
adb shell dumpsys input                         # 输入窗口与焦点
adb shell dumpsys activity activities           # Activity 与转场
adb shell dumpsys SurfaceFlinger --list         # 图层列表，确认水印层
adb logcat -s WindowManager                     # WMS 日志
adb shell getprop persist.sys.demo.watermark.enable
```

### 8.4 面试/汇报加分思路

- 讲 WMS 定制按「**归类 → hook 点 → 最小修改 → 开关回退 → 锁与回归**」五段讲，比直接说「我改了哪行」更有架构感。
- 被问「防截屏怎么做」→ 不要只答 `FLAG_SECURE`；要答完整链：`WindowManager.java` 行 1876 → `WMS.java` 行 2459 → `SurfaceControl.java` 行 3391，并指出 `Display.FLAG_SECURE` 是另一套语义。
- 被问「水印为什么要 `setTrustedOverlayInputInfo`」→ 因为叠层默认可能被判定为遮挡输入（`Watermark.java` 行 125）。
- 被问「跨屏拖拽为什么难」→ 直接引用 `DragDropController.java` 行 138 的 `TODO(multi-display)`：基线只取发起屏 DisplayContent（行 140），没有跨屏投放。
- 被问「本基线 `DisplayWindowPolicy` 在哪」→ 已迁移为 `android.window.DisplayWindowPolicyController`（`core/java/android/window/DisplayWindowPolicyController.java` 行 35），旧路径不存在。

### 8.5 与其它专题衔接

- 窗口加入/层级/生命周期：`wms/01`~`wms/04`。
- 动画与输入焦点：`wms/05`、`wms/06`。
- 系统窗口与多屏安全：`wms/08`、`wms/10`、`wms/12`。
- 显示侧联动与图层属性：`sf/01`~`sf/08`；高刷与防截屏的 SF 侧实现见 `sf/demos/08`、`sf/demos/10`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把 WMS 定制案例再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 WMS 管窗口、有系统窗口与应用窗口；知道 App 可设窗口 flag | 不看本文能说出「定制 WMS = 在已有决策链上改判定条件或时序，而不是重写 WMS」 | 答不出先补 `wms/01`~`wms/06` 的窗口加入、层级、输入焦点 |
| 最近发展区（借力可学会） | 十个职责面与 15 个 hook 点、`addWindow` 准入链、`relayoutWindow` + `FLAG_SECURE` 同步、`Watermark` 骨架、`DisplayPolicy.addWindowLw`、`InputMonitor` 两段式、`DisplayWindowPolicyController` 迁移、跨屏拖拽缺口、属性开关与回退 | 借助 2.0 总表与 2.1-2.10 节，能给定需求定位到「面 → hook 点 → 修改内容 → 风险」 | 先看 1.4 地图与 2.0 总表 → 选一个案例照抄骨架 → 只卡壳处回看对应小节 |
| 超出当前区（暂不要求） | `Android.bp` CPU boost 注入、SF 合成与面板切频实现、ATMS 任务组织、SystemUI 绘制内容 | 知道它们属构建/SF/ATMS/SystemUI 边界即可，不要求能改 | 读第 6 章边界说明；后续看 `sf/01`~`sf/08` 与 `wms/10_multiuser_display` |

**先行组织者（读前 30 秒）**：把 WMS 定制想成「给一栋大楼改配电箱」：先看需求落在哪个用电区（十个职责面），再找那个区里最小的开关（hook 点），改完必须装一个可回退的总闸（属性开关），最后按楼层逐项验收（多屏、横竖屏、输入、功耗）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `Session.addToDisplayAsUser` 行 211-216 → `WindowManagerService.addWindow` 行 1480 → `checkAddPermission` 行 1488-1492：所有窗口加入的单一收口。
2. `relayoutWindow` 行 2333/2344 持锁 + 行 2459-2460 `FLAG_SECURE` 同步 + `SurfaceControl.java` 行 3391 `setSecure`：运行期属性改动的总闸与落地。
3. `SurfaceControl.java` 行 3654-3660 `setFrameRate` 与行 2939 `setFrameRateSelectionPriority`：高刷联动的「窗口策略 → 图层帧率 → SF 决策」三段式。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `WindowState`、`Transaction`、`DisplayArea` 这些词，把「给 Android 系统窗口加一个定制功能要改哪里、怎么保证不出事」讲明白。

**我的 30 秒人话版**：
> 系统里有个总管管着所有窗口：谁能不能进来、进来放哪、盖在谁上面、谁拿焦点、触摸给谁、切换时播什么动画、能不能截屏。加定制不是把总管换掉，而是看你的需求属于哪一类，找到那一类里做决定的那一小步，在那里加一个判断或插一段逻辑。因为这一步影响所有窗口，所以必须配一个开关能一键关掉，改完还要用系统自带的诊断命令逐项检查多屏、横竖屏、触摸和耗电。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「谁能不能进来」在哪改 | `Session.addToDisplayAsUser` 行 211-216 → `addWindow` 行 1480 → `checkAddPermission` 行 1488-1492；`PhoneWindowManager.checkAddPermission` 行 2517-2559 | 准入链拒绝原因表：行 1488/1505/1512/1520/1540 各有返回码 |
| 「运行中属性变了怎么办」 | `relayoutWindow` 行 2333-2377；行 2361 调 `adjustWindowParamsLw`；行 2371-2376 禁止运行中改 type；行 2459-2460 同步 secure | 所有运行期 flag/size/visibility 变更统一经 `relayoutWindow`，`FLAG_SECURE` 变化走既有 setSecure 链 |
| 「水印这种加一层怎么做」 | `Watermark.java` 行 57-132：行 115 `dc.makeOverlay()`、行 121 `setLayer(ctrl, WATERMARK_LAYER)`、行 125 `setTrustedOverlayInputInfo`、行 134-143 `positionSurface`；`WindowManagerPolicyConstants.java` 行 244 | 复用官方 overlay + BLAST 骨架，保留不遮挡输入声明，层级不要用 `Integer.MAX_VALUE` |
| 「焦点改了为什么点不动」 | `updateFocusedWindowLocked` 行 6144-6148 委托 `RootWindowContainer`；`InputMonitor.setInputFocusLw` 行 358-364 同步输入焦点 | 焦点有两条链：窗口焦点与输入 focus token 必须同时改 |
| 「多屏能放什么 App」 | `DisplayWindowPolicyController.java` 行 35、98 `setSupportedWindowingModes`、109 `canContainActivities`、115 `canActivityBeLaunched`；`DisplayAreaPolicy.java` 行 95/145 | 基线里旧类名已迁移为 `android.window.DisplayWindowPolicyController`，窗口落在哪个 DisplayArea 由 `DisplayAreaPolicy` 决定 |

**本轮过关标准**：合上文档，能拿到任意一条定制需求，用「属于哪个面 → 改哪个 hook → 怎么回退 → 怎么回归」四步说清思路，并至少举出 3 个案例的 hook 行号。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：防截屏为什么「只改 Java flag」不够？
   - **答**：`WindowManager.LayoutParams.FLAG_SECURE`（`WindowManager.java` 行 1876，`0x00002000`）只是意图；要经 `relayoutWindow` 行 2459-2460 调 `WindowSurfaceController.setSecure`（行 210），最终由 `SurfaceControl.java` 行 3391-3399 把图层属性交给 SF 才生效。
   - **源码证据**：2.2 节、2.10 表、案例 10；`Display.FLAG_SECURE` 是另一套语义。
2. **追问**：`InputMonitor.updateInputWindowsLw` 为什么不是立即生效？改了节流会怎样？
   - **答**：行 328 调 `scheduleUpdateInputWindows` 投递到 `mHandler` 异步合并，避免每次布局同步重建输入窗口列表；紧急时用 `updateInputWindowsImmediately`（行 346-352）在同一事务合并；节流过度会导致触摸落到旧窗口，强行同步会拉长 relayout。
   - **源码证据**：`InputMonitor.java` 行 324-329/346-352；2.6 表。
3. **追问**：跨屏拖拽为什么基线不支持？要补哪几处？
   - **答**：`DragDropController.performDrag` 行 138 有跨屏缺口注释，行 140 只取发起窗口的 `callingWin.getDisplayContent()`；需在 `prePerformDrag`（行 106-107）扩展目标屏、在 `DragState` 投放判定按目标屏解析窗口，并在 `mGlobalLock` 内只做轻量判定。
   - **源码证据**：2.9 节、案例 9、8.4 汇报思路。
4. **追问**：自定义水印为什么必须调 `setTrustedOverlayInputInfo`？层级能用 `MAX_VALUE` 吗？
   - **答**：缺了行 125 的声明，叠层可能被判定为遮挡输入而吃掉全屏触摸；行 121 用 `WATERMARK_LAYER`（`WindowManagerPolicyConstants.java` 行 244），不要盲目 `Integer.MAX_VALUE` 压过系统关键层。
   - **源码证据**：`Watermark.java` 行 113-127；2.3 节定制项表。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「防截屏就是加 `FLAG_SECURE`」→ 不完整，漏了 relayout 同步（行 2459）到 `setSecure`（行 3391）的落地链。
- **反例 2**：「强制焦点只改 `updateFocusedWindowLocked` 就行」→ 错，输入焦点还需 `InputMonitor.setInputFocusLw`（行 358）同步，否则「看得见点不动」。
- **反例 3**：「系统栏就是 WMS 画出来的」→ 错，`DisplayPolicy.addWindowLw`（行 1139）只管窗口登记与 inset，绘制在 SystemUI。
- **反例 4**：「高刷改 WMS 就能决定面板刷新率」→ 错，`setFrameRate`（行 3654-3660）只是请求，切频由 SF 与驱动决定。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 拿到需求说不出属于十个职责面的哪一个 → 回看 1.4 地图与 2.0 总表。
2. 只说「改 `addWindow`」却给不出前面的 `checkAddPermission`（行 1488）和策略鉴权（`PhoneWindowManager` 行 2517）→ 回看 2.1、案例 2。
3. 没提属性开关（如 `persist.sys.demo.watermark.enable`）与锁内耗时风险 → 回看 3.1 流程图、8.1、8.2。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一套「归类 → hook → 开关 → 回归」方法迁移到新的定制需求。

**三句话压缩版**：
1. **是什么**：WMS 定制是在准入、叠层、层级焦点、系统栏、转场、输入、多屏分屏、性能高刷、拖拽、安全十个职责面上找最小 hook 点注入产品策略。
2. **怎么走**：窗口加入经 `Session.addToDisplayAsUser`（行 211）→ `addWindow`（行 1480）→ `checkAddPermission`（行 1488）；运行期属性走 `relayoutWindow`（行 2333）→ `SurfaceControl.Transaction`（行 3391/3654）；输入焦点经 `InputMonitor`（行 324/358）；多屏经 `DisplayWindowPolicyController`（行 35/109/115）。
3. **为什么/边界**：WMS 决定属性与策略、SF 负责合成、SystemUI 负责绘制、ATMS 管任务栈；任何定制都必须带开关、护住 `mGlobalLock`、并做多屏/横竖屏/输入/功耗回归。

**口述版板书（不看源码，在纸上按顺序画）**：
- 先画一条横轴分五段：`Session 行211` → `WMS addWindow 行1480` → `relayout 行2333` → `InputMonitor 行324` → `SurfaceControl 行3391/3654` → `SF`；在 `addWindow` 下挂 `checkAddPermission 行1488` 与 `PhoneWindowManager 行2517`；在 `relayout` 下挂 `FLAG_SECURE 行2459`；在 `InputMonitor` 旁挂 `setInputFocusLw 行358` 与 `setTouchableRegion 行315`。
- 再在右侧画十个面的小方框，逐个连到横轴对应点（准入→addWindow、叠层→`Watermark 行115`、系统栏→`DisplayPolicy 行1139`、转场→`AppTransitionController 行182`、拖拽→`DragDropController 行97`、多屏→`DisplayWindowPolicyController 行35`）；底部画一条 `属性开关 → 回归 dumpsys → 合入` 的闭环。

**迁移题（换场景仍用同一框架）**：
- 问题：产品要求「车机副驾屏只允许某签名 App 显示，且禁止截屏」，用本专题方法给出改动位置清单。
- 参考思路：准入面在 `addWindow` 行 1505-1518 追加 DisplayId→包名映射，并配合 `DisplayWindowPolicyController.canContainActivities`（行 109）过滤，拒绝时返回 `ADD_INVALID_DISPLAY`（行 1510/1517，参考 2.1 拒绝原因表）；安全面在 `addWindow`/`relayoutWindow` 强制 `FLAG_SECURE` 并走 `setSecure`（行 3391）既有链；用属性开关 `persist.sys.demo.watermark.enable` 控制；用 `dumpsys window displays`、`dumpsys window containers` 与 `dumpsys input` 回归。
- **参考思路的正确性提示**：具体签名白名单与副屏 DisplayId 映射属产品实现，需结合目标设备代码与本文 2.1/2.10 锚点核实。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「加窗 → 改属性 → 输入 → 图层」主链并标出行 211/1480/1488/2333/2459/3391。
2. 任选两个案例，说出各自属于哪个职责面、hook 点行号、风险与属性开关名。
3. 解释为什么水印层要 `setTrustedOverlayInputInfo`（行 125）、为什么跨屏拖拽要自己补（行 138/140）、为什么强制焦点要同步输入焦点（行 358）。

**回到原文补课路径**：
- 职责面地图与总表：回看 1.4、2.0。
- 准入/属性/叠层/系统栏：回看 2.1-2.4。
- 焦点/输入/转场：回看 2.5-2.7。
- 多屏/拖拽/安全高刷：回看 2.8-2.10。
- 案例与坑：回看第 4 章、8.1、8.2；调试验证回看 5 阶段四、8.3；基础机制见 `wms/01`~`wms/12`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
