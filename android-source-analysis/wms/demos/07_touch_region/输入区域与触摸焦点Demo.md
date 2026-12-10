# Demo 07：输入区域与触摸焦点（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/07` 输入区域与手势分发
> 前置阅读：`wms/demos/02_focus_top`（按键焦点）、`wms/demos/01_global_watermark`（trusted overlay）
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK + 厂商车机定制分支；行号均来自本基线真实 `grep`/`sed`）
> 核心文件：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java`、`InputMonitor.java`、`InputWindowHandleWrapper.java`、`InputConfigAdapter.java`、`WindowManagerService.java`、`源码根目录\frameworks\base\core\java\android\view\WindowManager.java`、`ViewTreeObserver.java`、`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp`、`源码根目录\frameworks\native\services\surfaceflinger\Layer.cpp`
> 一句话摘要：**WMS 只负责「描述」窗口的可触摸区域，命中测试在 `InputDispatcher::findTouchedWindowAtLocked`**；区域由 `mTouchableInsets` 与 `isModal` 决定，坐标由 SF 从 surface 系换算到 display 系；`FLAG_NOT_TOUCH_MODAL` 根本不进 `inputConfig`，它改的是区域大小——这是「outside 收不到」「透明却点得到」的根源。

---

## 一、场景与需求

### 1.1 手机视角：穿透与边缘手势

| 场景 | 诉求 | 失败表现 |
|---|---|---|
| 悬浮球 | 只响应球体本身，周围透给桌面 | 球周围一圈死区，桌面滑不动 |
| 引导蒙层 | 高亮区可点，其余穿透 | 蒙层挡死，只能杀进程 |
| 弹窗 | 点窗外关闭弹窗 | 点窗外被吃掉，关不掉 |
| 手势导航 | 底部侧滑不被应用截走 | 全屏后退不出去 |
| 输入法 | 键盘外触摸落回应用 | 键盘弹出后上半屏点不动 |

手机侧的核心矛盾：**「画了多大」和「能收多大」不是一回事**。View 的绘制边界、窗口 frame、TouchableRegion 是三个独立概念。

### 1.2 车机 / DVR 视角：盲操与安全隔离

| 诉求 | 量化目标 | 原因 |
|---|---|---|
| 媒体条盲操 | 40dp 控件，120dp 高都能点中 | 驾驶中手指定位精度低 |
| 空调旋钮 | 只吃圆内，圆外透给导航 | 旋钮密集，误触代价高 |
| 倒车影像 | 影像期间底层地图 0 次误触 | 安全件优先 |
| HUD / 水印 | 不计入「应用被遮挡」判定 | 避免上层误判遮挡 |
| 副屏悬浮按钮 | 只在形状内响应 | 副屏常驻不能挡导航 |
| 可回退 | 属性关闭后等价原生 | 产线与售后验收 |

车机的矛盾更尖锐：**热区要放大，但不能挡住下层**。放大热区改 `touchableRegion`，不挡下层改 `InputConfig.TRUSTED_OVERLAY`，两者不是同一个字段。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 透明浮层挡住一切 | 视觉空的，点击全被吃 | region 默认等于 frame，alpha 不参与命中 |
| 设了 NOT_TOUCH_MODAL 仍收不到 outside | `ACTION_OUTSIDE` 不来 | `WATCH_OUTSIDE_TOUCH` 是另一个 flag，且只发 DOWN |
| 加了 NOT_FOCUSABLE 后点击穿透 | 弹窗点外面点到桌面 | `isModal` 要求两个 flag 都没设 |
| 自设 region 后热区偏移 | 整体平移了一个状态栏高度 | 传的是 surface 坐标，不是屏幕坐标 |
| trusted 后仍挡下层 | 下层仍报遮挡 | 只设 flag 没清 region |
| 状态栏某段要点到底层 | 车机顶部条想透传 | 本基线已有 `click_exclude_area` 属性 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| T1 | 热区命中 | 目标点 `input tap`，窗口收到 DOWN | 20 点全中 |
| T2 | 热区不越界 | 热区外 10px 点击，窗口 0 事件 | 0 次误命中 |
| T3 | 下传可达 | 热区外点击落到下层 | 100% |
| T4 | outside 送达 | DOWN 时收到 `ACTION_OUTSIDE` | 1 次/gesture |
| T5 | 遮挡判定 | 底层窗口不被 trusted overlay 标记 | 0 次 |
| T6 | 回退 | 属性 0 后 `dumpsys input` 与基线一致 | 文本级一致 |

T1/T2 必须分开测：最常见的翻车是「该点的点到了，不该点的也点到了」。

### 1.5 一句话结论

触摸焦点不是 WMS 决定的，**WMS 只是描述**。改命中结果改 `touchableRegion`，改遮挡语义改 `TRUSTED_OVERLAY`；两条路都从 `InputMonitor.populateInputWindowHandle` 出口，改这里最省事也最好验证。

---

## 二、AOSP 原生实现全景

### 2.1 角色分层

```mermaid
graph TD
    LP[LayoutParams flags 与 inputFeatures] --> AD[InputConfigAdapter 映射]
    AD --> IC[InputConfig 位掩码]
    WS[WindowState 计算触摸区域] --> IM[InputMonitor 填充 InputWindowHandle]
    IC --> IM
    IM --> WR[InputWindowHandleWrapper 脏标记]
    WR --> SC[SurfaceControl 事务 setInputWindowInfo]
    SC --> SF[SurfaceFlinger Layer setInputInfo]
    SF --> TR[换算到 display 坐标]
    TR --> IDF[InputFlinger 窗口表]
    IDF --> DISP[InputDispatcher 命中测试]
    DISP --> OCC[遮挡检测 canBeObscuredBy]
```

四层职责：**策略层**（`WindowState` 算 Region，surface 坐标）→ **描述层**（`InputMonitor` 填 Handle，走事务）→ **几何层**（SF 换算到 display 坐标）→ **决策层**（`InputDispatcher` 自前向后找第一个接受的窗口）。

### 2.2 flag 到 InputConfig：只有三个 flag 真的进来

映射表定义在 `InputConfigAdapter.java` 行 72-84 的 `LAYOUT_PARAM_FLAG_TO_CONFIG_MAP`，共四项：`FLAG_NOT_TOUCHABLE → NOT_TOUCHABLE`、`FLAG_SPLIT_TOUCH → PREVENT_SPLITTING`（`inverted = true`，即反相）、`FLAG_WATCH_OUTSIDE_TOUCH → WATCH_OUTSIDE_TOUCH`、`FLAG_SLIPPERY → SLIPPERY`。行 69-71 的注释明确写着 `FLAG_NOT_FOCUSABLE is not handled by this adapter, and must be handled explicitly`。转换由 `applyMapping`（行 119-128）完成，判断式是 `flagSet != mInverted`。

| 字段 | 进 inputConfig | 真正影响什么 |
|---|---|---|
| `FLAG_NOT_TOUCHABLE`（`WindowManager.java` 行 1791） | 是 → `NOT_TOUCHABLE` | 整窗不接触摸 |
| `FLAG_WATCH_OUTSIDE_TOUCH`（行 1933） | 是 → `WATCH_OUTSIDE_TOUCH` | 命中循环额外塞一个 outside 目标 |
| `FLAG_SPLIT_TOUCH`（默认不设） | 是（反相）→ `PREVENT_SPLITTING` | 不设则多指不分窗，设了才允许分给不同窗口 |
| `FLAG_NOT_TOUCH_MODAL`（行 1798） | **否** | 只经 `isModal()` 改 region 大小，见 2.5 |
| `FLAG_NOT_FOCUSABLE`（行 1732） | 否（注释明说手工处理） | 只影响按键焦点，且间接让窗口变非模态 |
| `inputFeatures` 的 `INPUT_FEATURE_SPY` | 是 → `SPY` | 影子窗口，不抢焦点但复制事件 |

「`FLAG_NOT_TOUCH_MODAL` 不在表里」不是漏写，而是它根本不是输入配置，而是**区域形状**。

### 2.3 触摸区域的四种模式

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 3835-3865
    /** Get the touchable region in global coordinates. */
    void getTouchableRegion(Region outRegion) {
        final Rect frame = mWindowFrames.mFrame;
        switch (mTouchableInsets) {
            default:
            case TOUCHABLE_INSETS_FRAME:
                outRegion.set(frame);
                break;
            case TOUCHABLE_INSETS_CONTENT:
                applyInsets(outRegion, frame, mGivenContentInsets);
                break;
            case TOUCHABLE_INSETS_VISIBLE:
                applyInsets(outRegion, frame, mGivenVisibleInsets);
                break;
            case TOUCHABLE_INSETS_REGION: {
                outRegion.set(mGivenTouchableRegion);
                if (frame.left != 0 || frame.top != 0) {
                    outRegion.translate(frame.left, frame.top);
                }
                break;
            }
        }
        // ... 本基线厂商定制：状态栏点击透传区，行 3856-3862
        if (mAttrs.type ==  TYPE_STATUS_BAR && mExcludeArea != null) {
            outRegion.op(mExcludeArea, Region.Op.DIFFERENCE);
        }
        cropRegionToRootTaskBoundsIfNeeded(outRegion);
        subtractTouchExcludeRegionIfNeeded(outRegion);
    }
```

`mTouchableInsets` 的四种取值（`ViewTreeObserver.InternalInsetsInfo` 行 249-271）：`FRAME` 整窗、`CONTENT` 内容区、`VISIBLE` 可见区、`REGION` 客户端自定。默认 `FRAME`（`WindowState.java` 行 474），所以**刚创建、什么都没设的窗口，整个 frame 都可点**，包括视觉上完全透明的部分。这是「透明还能点」的第一层答案。

然后必须翻译成 surface 坐标：

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 2981-3007
    void getSurfaceTouchableRegion(Region region, WindowManager.LayoutParams attrs) {
        final boolean modal = attrs.isModal();
        if (modal) {
            if (mActivityRecord != null) {
                // Limit the outer touch to the activity root task region.
                updateRegionForModalActivityWindow(region);
            } else {
                // ... 无 Activity 的模态窗口，给一个远大于屏幕的矩形
                getDisplayContent().getBounds(mTmpRect);
                final int dw = mTmpRect.width();
                final int dh = mTmpRect.height();
                region.set(-dw, -dh, dw + dw, dh + dh);
            }
            subtractTouchExcludeRegionIfNeeded(region);
        } else {
            // Not modal
            getTouchableRegion(region);
        }

        // Translate to surface based coordinates.
        final Rect frame = mWindowFrames.mFrame;
        if (frame.left != 0 || frame.top != 0) {
            region.translate(-frame.left, -frame.top);
        }
```

三个高频 bug 都在这里：模态窗口的 region **不是自己的 frame**（是 activity root task 或屏幕四倍大）；非模态窗口 region 就是 frame，窗外点自动落到下层；`InputWindowInfo.touchableRegion` 是 **surface 坐标**，自己塞 region 时忘了减 `frame.left/top` 就会整体偏移。行 3022-3024 还有 `mInvGlobalScale` 的缩放补偿。

### 2.4 三个坐标空间

| 空间 | 谁在用 | 原点 | 证据 |
|---|---|---|---|
| frame 全局坐标 | `getTouchableRegion` 返回值 | 屏幕左上 | `WindowState.java` 行 3835 注释 |
| surface 局部坐标 | `InputWindowInfo.touchableRegion` | 窗口 surface 左上 | 行 3005-3007 |
| display 坐标 | `InputDispatcher` 的 x/y | 显示屏左上 | `Layer.cpp` 行 2387-2389 |

SF 在 `Layer.cpp` 行 2386-2389 做最后一步：注释写明 `The touchable region is specified in the input coordinate space. Change it to display space`，代码是 `info.touchableRegion = transformTouchableRegionSafely(inputToDisplay, ...)`。`inputToDisplay` 由 `layerToDisplay * inputToLayer` 得来（行 2382-2383），逆变换写进 `info.transform` 供事件回传反算。所以同一个 Region 在 WMS 和 `dumpsys input` 里数值不同是正常的，验证必须用后者。

### 2.5 `isModal` 的真相：两个 flag 的或

```java
// frameworks/base/core/java/android/view/WindowManager.java 行 4935-4943
        /**
         * True if the window should consume all pointer events itself, regardless of whether they
         * are inside of the window. If the window is modal, its touchable region will expand to the
         * size of its task.
         * @hide
         */
        public boolean isModal() {
            return (flags & (FLAG_NOT_TOUCH_MODAL | FLAG_NOT_FOCUSABLE)) == 0;
        }
```

- **模态 = 既没设 `NOT_TOUCH_MODAL`，也没设 `NOT_FOCUSABLE`**。给 Dialog 加 `FLAG_NOT_FOCUSABLE` 让它不抢输入法，会**顺带**变非模态，窗外点击立刻穿透——这是「加完 NOT_FOCUSABLE 弹窗就点穿了」的根因。
- 模态语义完全由 region 实现（2.3 的 `updateRegionForModalActivityWindow`），没有任何 `inputConfig` 位叫 MODAL。想「模态但热区小」只能用 `TOUCHABLE_INSETS_REGION`。

这也解释了为什么「点弹窗外关闭」在模态对话框上表现为「事件仍由弹窗接收、由应用自己判断点在窗外」，而不是「事件落到了下层窗口」。

### 2.6 从 WMS 到 Surface：一次事务

```java
// frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java 行 305-318
        inputWindowHandle.setReplaceTouchableRegionWithCrop(useSurfaceBoundsAsTouchRegion);
        inputWindowHandle.setTouchableRegionCrop(touchableRegionCrop);

        if (!useSurfaceBoundsAsTouchRegion) {
            w.getSurfaceTouchableRegion(mTmpRegion, w.mAttrs);
            inputWindowHandle.setTouchableRegion(mTmpRegion);
        }
    }
```

`setTouchableRegion` 只在 `useSurfaceBoundsAsTouchRegion == false` 时调用；为 true 时 region 由 SF 用 crop 图层的屏幕边界反算（`Layer.cpp` 行 2506-2510）。所以**分屏/自由窗口下在 WMS 里设 region 会被 crop 覆盖**，必须同时 `setReplaceTouchableRegionWithCrop(false)` + `setTouchableRegionCrop(null)`。

下发是「脏标记 + 事务」：任何 wrapper setter 值不同才置位（`InputWindowHandleWrapper.java` 行 141-155），`setInputWindowInfoIfNeeded`（`InputMonitor.java` 行 644-652）判 `isChanged()` 后调 `applyChangesToSurface`（wrapper 行 63-66）→ `t.setInputWindowInfo(sc, mHandle)`（`SurfaceControl.java` 行 3112）→ `SurfaceComposerClient::Transaction::setInputWindowInfo`（行 1708-1717）→ `Layer::setInputInfo`（`Layer.cpp` 行 2114-2118）→ 置 `mInputInfoChanged` → 下一次合成前 `buildWindowInfos` + `windowInfosChanged` 把**整表**推给 InputFlinger（`SurfaceFlinger.cpp` 行 3891-3908）。这是「推」模型，WMS 不直接调 InputDispatcher。

### 2.7 命中测试：自前向后第一个「接受」的窗口

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 1107-1133
sp<WindowInfoHandle> InputDispatcher::findTouchedWindowAtLocked(int32_t displayId, int32_t x,
                                                                int32_t y, TouchState* touchState,
                                                                bool isStylus,
                                                                bool addOutsideTargets,
                                                                bool ignoreDragWindow) {
    // ... 省略 touchState 空指针校验，行 1114-1116
    // Traverse windows from front to back to find touched window.
    const auto& windowHandles = getWindowHandlesLocked(displayId);
    for (const sp<WindowInfoHandle>& windowHandle : windowHandles) {
        if (ignoreDragWindow && haveSameToken(windowHandle, mDragState->dragWindow)) {
            continue;
        }

        const WindowInfo& info = *windowHandle->getInfo();
        if (!info.isSpy() && windowAcceptsTouchAt(info, displayId, x, y, isStylus)) {
            return windowHandle;
        }

        if (addOutsideTargets &&
            info.inputConfig.test(WindowInfo::InputConfig::WATCH_OUTSIDE_TOUCH)) {
            touchState->addOrUpdateWindow(windowHandle, InputTarget::FLAG_DISPATCH_AS_OUTSIDE,
                                          BitSet32(0));
        }
    }
    return nullptr;
}
```

「接受」只有四条件（`InputDispatcher.cpp` 行 475-490）：同一 displayId、非 `NOT_VISIBLE`、没设 `NOT_TOUCHABLE`（stylus 拦截除外）、`touchableRegionContainsPoint` 为真。**没有 alpha 判断，没有透明像素判断**。`NOT_VISIBLE` 由 SF 按 `canReceiveInput()` 设置（`Layer.cpp` 行 2494、2549-2551），只看 `isHiddenByPolicy()`，**与是否提交过 buffer 无关**——为了兼容「首帧未出也能点」。

### 2.8 遮挡检测：trusted overlay 在哪一行被放过

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 2699-2724
static bool canBeObscuredBy(const sp<WindowInfoHandle>& windowHandle,
                            const sp<WindowInfoHandle>& otherHandle) {
    // Compare by token so cloned layers aren't counted
    if (haveSameToken(windowHandle, otherHandle)) {
        return false;
    }
    auto info = windowHandle->getInfo();
    auto otherInfo = otherHandle->getInfo();
    if (otherInfo->inputConfig.test(WindowInfo::InputConfig::NOT_VISIBLE)) {
        return false;
    } else if (otherInfo->alpha == 0 &&
               otherInfo->inputConfig.test(WindowInfo::InputConfig::NOT_TOUCHABLE)) {
        // ... alpha 为 0 且不可触摸，等同于不可见
        return false;
    } else if (info->ownerUid == otherInfo->ownerUid) {
        // If ownerUid is the same we don't generate occlusion events as there
        // is no security boundary within an uid.
        return false;
    } else if (otherInfo->inputConfig.test(gui::WindowInfo::InputConfig::TRUSTED_OVERLAY)) {
        return false;
    } else if (otherInfo->displayId != info->displayId) {
```

五条「不算遮挡」：同 token（clone）、不可见、`alpha==0 且 NOT_TOUCHABLE`、同 uid、`TRUSTED_OVERLAY`。最后一条是**单向**的：只影响遮挡报告，不影响 2.7 的命中。trusted overlay 若 region 覆盖该点照样吃掉事件——这就是水印必须 trusted + `FLAG_NOT_TOUCHABLE` 的原因（`InputMonitor.setTrustedOverlayInputInfo` 行 687-696 内部同时 `clearTouchableRegion`）。

本基线还有一处强制：`DisplayPolicy.adjustWindowParamsLw` 对 `TYPE_SYSTEM_OVERLAY` / `TYPE_SECURE_SYSTEM_OVERLAY` 补 `FLAG_NOT_FOCUSABLE | FLAG_NOT_TOUCHABLE`（行 918-923），对 `TYPE_TOAST` 补 `FLAG_NOT_TOUCHABLE`（行 947）。所以「给 toast 加热区」在更早的地方就被钉死了。

### 2.9 三个经典疑问的源码答案

| 疑问 | 答案 | 证据 |
|---|---|---|
| 透明区域为什么能点到 | 命中只看 region，默认 region = 整个 frame；alpha 只出现在遮挡判定，且必须同时 `NOT_TOUCHABLE` 才被忽略 | `WindowState.java` 行 474、3836-3840；`InputDispatcher.cpp` 行 475-490 |
| outside 为什么收不到 | ①没设 `FLAG_WATCH_OUTSIDE_TOUCH`；②只有 DOWN 时 `addOutsideTargets` 为真；③窗口在被命中窗口之下时循环已 return；④模态窗口 region 覆盖全屏，不存在「外面」 | `InputDispatcher.cpp` 行 1128-1132、2118-2119 |
| trusted 为什么不挡下层 | `canBeObscuredBy` 对 `TRUSTED_OVERLAY` 返回 false，遮挡事件不产生；命中判定不看这个位 | `InputDispatcher.cpp` 行 2722-2723 |

### 2.10 端到端时序

```mermaid
sequenceDiagram
    participant APP as 应用进程
    participant VRI as ViewRootImpl
    participant WMS as WindowManagerService
    participant WS as WindowState
    participant IM as InputMonitor
    participant SF as SurfaceFlinger
    participant ID as InputDispatcher

    APP->>VRI: OnComputeInternalInsets 给出 Region
    VRI->>WMS: setInsets 携带 touchableInsets 与 Region
    WMS->>WS: 写入 mGivenTouchableRegion 与 mTouchableInsets
    WMS->>IM: updateInputWindowsLw 强制刷新
    IM->>WS: getSurfaceTouchableRegion 得到 surface 坐标
    IM->>SF: setInputWindowInfo 事务
    SF->>SF: Layer 换算到 display 坐标
    SF->>ID: windowInfosChanged 推送整表
    ID->>ID: findTouchedWindowAtLocked 自前向后
    ID-->>APP: 送达 DOWN 与后续 MOVE UP
```

本基线已有一段同类实现：`WindowState` 读 `persist.sys.vendor.statusbar.click_exclude_area`（`left,top,right,bottom`，行 1255-1280），在 `getTouchableRegion` 末尾用 `Region.Op.DIFFERENCE` 抠掉（行 3856-3862）。**这是本篇的范式来源**：属性描述一块矩形、在 region 计算末端做集合运算、默认关闭。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 任意形状热区 | `TOUCHABLE_INSETS_REGION`（`ViewTreeObserver.java` 行 271）+ `getTouchableRegion` 行 3849-3856 | 客户端给 Region，WMS 只做平移裁剪 |
| 整窗不接触摸 | `NOT_TOUCHABLE`（`InputDispatcher.cpp` 行 483-486） | 最彻底 |
| 窗外点击穿透 | 设 `FLAG_NOT_TOUCH_MODAL` → 非模态 → region = frame | 见 2.5 |
| 收到 outside 通知 | `FLAG_WATCH_OUTSIDE_TOUCH`（行 1933） | 只给一次 DOWN |
| 不参与遮挡 | `TRUSTED_OVERLAY`（`InputMonitor.java` 行 687-696） | 需系统权限 |
| 影子窗口 | `INPUT_FEATURE_SPY`（`InputConfigAdapter.java` 行 55-59） | 不抢焦点，复制事件 |

### 3.2 做不到的，以及为什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 只靠 alpha 做到「看得见不吃触摸」 | `InputDispatcher.cpp` 行 475-490 | 命中不看 alpha，必须 `FLAG_NOT_TOUCHABLE` |
| 用 NOT_TOUCH_MODAL 收完整 outside 手势 | 行 1933 注释 | 只派发一次 DOWN 的 `ACTION_OUTSIDE` |
| 给 toast 加热区 | `DisplayPolicy.java` 行 947 | `TYPE_TOAST` 被强制不可触摸 |
| 分屏窗口直接改 region | `InputMonitor.java` 行 305-315 | `useSurfaceBoundsAsTouchRegion` 为真时 region 由 crop 决定 |
| trusted overlay 同时不吃触摸 | `InputDispatcher.cpp` 行 2722 与 483 | 两个独立位，必须都设 |
| 应用改别人窗口的 region | `Session.setInsets`（`Session.java` 行 283） | 输入区域是窗口私有属性 |

### 3.3 为什么边界画在这里

「能吃多大范围的触摸」是**安全属性**，决定谁能偷走用户点击。AOSP 拆成两层：客户端只能声明自己的 region（`Session.setInsets` 绑定到自己窗口），只有系统侧才能决定窗口是否可触摸、是否 trusted（`DisplayPolicy` 强制 flag、`InputMonitor.setTrustedOverlayInputInfo` 需系统签名）。所以「悬浮按钮只响应圆内」正确姿势是应用自己声明 region；只有「给第三方应用强加热区」才需要进 WMS 打补丁。

---

## 四、定制方案设计与选型

### 4.1 改热区的手段

| 方案 | 做法 | 生效层级 | 优点 | 缺点 |
|---|---|---|---|---|
| A 客户端 region | `OnComputeInternalInsetsListener` + `TOUCHABLE_INSETS_REGION` | 单窗口 | 零系统改动，最安全 | 需系统 App 或 hidden API |
| B 改窗口尺寸 | 窗口做成按钮大小 | 布局层 | 简单 | 只能是矩形，影响布局动画 |
| C WMS 改 region | `populateInputWindowHandle` 末尾覆盖 | 全局 | 对任意窗口生效 | 需改 framework，风险高 |
| D 改 crop | `touchableRegionCrop` 指到小 surface | SF 层 | 跟随动画变换 | 语义隐晦，难调试 |

选 **A 为主、C 为兜底**：能改应用就不碰系统，只有「不能改应用」才用 C，并且必须带属性开关。

### 4.2 屏蔽触摸的手段

| 方案 | 做法 | 命中结果 | 副作用 |
|---|---|---|---|
| A `FLAG_NOT_TOUCHABLE` | 应用侧设 flag | 整窗不接 | 自己也收不到 |
| B 清空 region | `clearTouchableRegion` | 整窗不接 | 可在 WMS 动态开关 |
| C 上层拦截 | `TYPE_INPUT_CONSUMER` 窗口 | 事件被消费 | 需新建窗口与通道 |
| D 空 region + trusted | 两者组合 | 不接也不挡 | 适合水印 HUD |

选 **B + D**：`clearTouchableRegion` 与 `setTrustedOverlay` 正交，组合起来正好是「看不见、点不到、不挡人」。

### 4.3 选定架构

```mermaid
graph TD
    PROP[属性 touch.mode] --> POL[TouchRegionPolicy]
    PROP2[属性 touch.pkg 与 touch.inset] --> POL
    POL --> IMH[InputMonitor 末尾覆盖]
    IMH --> REG[Region 集合运算]
    REG --> WR[InputWindowHandleWrapper]
    WR --> SF[SurfaceFlinger 坐标换算]
    APP[应用 OnComputeInternalInsets] --> WMS[WindowManagerService setInsets]
    WMS --> IMH
```

### 4.4 影响面

| 影响面 | 变化 | 风险 | 缓解 |
|---|---|---|---|
| 命中范围 | 目标窗口热区被改写 | 高，可能吃掉下层点击 | 只对白名单包生效 |
| 按键焦点 | 不变 | 无 | 不碰 `setInputFocusLw` |
| 遮挡判定 | 仅 mode 4 改 trusted | 中，可能漏报遮挡 | 与不可触摸配对 |
| 多屏 | region 单位是该屏 surface 坐标 | 低 | 校验 frame 归属屏 |
| 性能 | 每次遍历多一次 Region 运算 | 低 | 微秒级 |
| 回退 | mode 0 完全走原生 | 无 | 默认 0 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.wms.demo.touch.mode` | 0 | 0 关闭；1 放大；2 圆形；3 屏蔽；4 trusted |
| `persist.sys.wms.demo.touch.pkg` | 空 | 目标包名，逗号分隔；空表示全部 |
| `persist.sys.wms.demo.touch.inset` | 24 | 放大像素；圆形模式下作为半径 |

### 5.2 策略类 `TouchRegionPolicy.java`

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/TouchRegionPolicy.java
package com.android.server.wm;

import android.graphics.Path;
import android.graphics.Rect;
import android.graphics.Region;
import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.ArraySet;
import android.util.Slog;

/**
 * 车机触摸区域策略：放大 / 圆形 / 屏蔽 / trusted。
 * 只在 InputMonitor.populateInputWindowHandle 末尾调用，默认关闭。
 * 传入 region 必须是 surface 坐标，换算在 buildExpandedRegion 内完成。
 */
public final class TouchRegionPolicy {
    private static final String TAG = "TouchRegionPolicy";
    private static final String PROP_MODE = "persist.sys.wms.demo.touch.mode";
    private static final String PROP_PKG = "persist.sys.wms.demo.touch.pkg";
    private static final String PROP_INSET = "persist.sys.wms.demo.touch.inset";
    private final ArraySet<String> mPkgs = new ArraySet<>();
    private String mRawPkg;

    private int mode() {
        return SystemProperties.getInt(PROP_MODE, 0);
    }

    private int inset() {
        return SystemProperties.getInt(PROP_INSET, 24);
    }

    private boolean matches(WindowState w) {
        final String raw = SystemProperties.get(PROP_PKG, "");
        if (!raw.equals(mRawPkg)) {
            mRawPkg = raw;
            mPkgs.clear();
            for (String s : raw.split(",")) {
                if (!TextUtils.isEmpty(s.trim())) mPkgs.add(s.trim());
            }
        }
        return mPkgs.isEmpty() || mPkgs.contains(w.getOwningPackage());
    }

    /** 返回 true 表示本策略接管了该窗口的触摸区域。 */
    boolean apply(InputWindowHandleWrapper handle, WindowState w) {
        final int mode = mode();
        if (mode == 0 || handle == null || w == null || !matches(w)) {
            return false;
        }
        // 先取消 crop 覆盖，否则 SF 会用 crop 边界重算 region
        handle.setReplaceTouchableRegionWithCrop(false);
        handle.setTouchableRegionCrop(null);
        switch (mode) {
            case 1: {
                final Region r = buildExpandedRegion(w);
                if (r != null) handle.setTouchableRegion(r);
                break;
            }
            case 2: {
                final Region r = buildCircleRegion(w);
                if (r != null) handle.setTouchableRegion(r);
                break;
            }
            case 3:
                handle.clearTouchableRegion();
                break;
            case 4:
                // trusted 只影响遮挡判定，不影响命中；要同时屏蔽请配合 mode 3
                handle.setTrustedOverlay(true);
                break;
            default:
                return false;
        }
        Slog.i(TAG, "mode=" + mode + " win=" + w.getName());
        return true;
    }

    /** 全局 frame 放大后裁剪到屏幕内，再换算到 surface 坐标。 */
    private Region buildExpandedRegion(WindowState w) {
        final Rect f = w.getFrame();
        if (f == null || f.isEmpty()) return null;
        final Rect d = new Rect();
        w.getDisplayContent().getBounds(d);
        final int g = inset();
        final Rect out = new Rect(f.left - g, f.top - g, f.right + g, f.bottom + g);
        if (!out.intersect(d)) return null;   // 不允许越出显示屏
        out.offset(-f.left, -f.top);          // 全局坐标 -> surface 坐标
        return new Region(out);
    }

    /** 以窗口中心为圆心构造圆形 region，用于旋钮与悬浮按钮。 */
    private Region buildCircleRegion(WindowState w) {
        final Rect f = w.getFrame();
        if (f == null || f.isEmpty()) return null;
        final int radius = Math.max(1, Math.min(inset(), Math.min(f.width(), f.height()) / 2));
        final Path path = new Path();
        path.addCircle(f.width() / 2f, f.height() / 2f, radius, Path.Direction.CW);
        final Region out = new Region();
        if (!out.setPath(path, new Region(0, 0, f.width(), f.height()))) return null;
        return out;                            // 已是 surface 坐标
    }
}
```

- `w.getFrame()`（`WindowState.java` 行 1520）返回全局坐标，`buildExpandedRegion` 最后 `offset(-f.left, -f.top)`，与 `getSurfaceTouchableRegion` 行 3005-3007 一致。
- `buildCircleRegion` 用窗口自身宽高做圆心与裁剪，天然是 surface 坐标，不用平移。
- `Path` + `Region.setPath`（`Region.java` 行 117）是标准做法，`Region` 构造器在行 81。
- wrapper 的 setter 只在值真的变了时置 `mChanged`（`InputWindowHandleWrapper.java` 行 55、141-155），所以 region 没变就不会有事务。

### 5.3 补丁一：`InputMonitor.populateInputWindowHandle` 末尾

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java
@@ 行 310-317 populateInputWindowHandle 末尾 @@
         if (!useSurfaceBoundsAsTouchRegion) {
             w.getSurfaceTouchableRegion(mTmpRegion, w.mAttrs);
             inputWindowHandle.setTouchableRegion(mTmpRegion);
         }
+        // 厂商定制：属性开关接管触摸区域，必须在原生计算之后覆盖
+        mTouchRegionPolicy.apply(inputWindowHandle, w);
     }
@@ 字段区 @@
     private final WindowManagerService mService;
+    private final TouchRegionPolicy mTouchRegionPolicy = new TouchRegionPolicy();
```

放在末尾而不是开头：要覆盖 `getSurfaceTouchableRegion` 算好的 `mTmpRegion`，以及 `setReplaceTouchableRegionWithCrop` / `setTouchableRegionCrop` 的 crop 策略。放开头会被后两者覆盖。属性变更本身不会触发遍历，改完要触发一次 relayout（切焦点、旋转、`setInsets`）才会重算。

### 5.4 应用侧：悬浮按钮只响应自己的形状

系统 App 直接用 `OnComputeInternalInsets`，不必改 framework：

```java
// 应用侧：悬浮按钮窗口内的根 View
final ViewTreeObserver.OnComputeInternalInsetsListener listener = info -> {
    final int cx = button.getLeft() + button.getWidth() / 2;
    final int cy = button.getTop() + button.getHeight() / 2;
    final int radius = Math.max(button.getWidth(), button.getHeight()) / 2;
    final Path path = new Path();
    path.addCircle(cx, cy, radius, Path.Direction.CW);
    final Region region = new Region();
    // clip 用窗口大小；坐标系相对窗口 frame 原点（ViewTreeObserver.java 行 241）
    region.setPath(path, new Region(0, 0, root.getWidth(), root.getHeight()));
    info.touchableRegion.set(region);
    info.setTouchableInsets(ViewTreeObserver.InternalInsetsInfo.TOUCHABLE_INSETS_REGION);
};
button.getViewTreeObserver().addOnComputeInternalInsetsListener(listener);
```

三条纪律：region 坐标相对 frame 原点（`ViewTreeObserver.java` 行 241）；必须 `setTouchableInsets(TOUCHABLE_INSETS_REGION)`，否则 region 被忽略；窗口本身仍要 `FLAG_NOT_TOUCH_MODAL`，否则模态会覆盖 region（见 2.5）。

这条路径走 `ViewRootImpl` 的 `setInsets`（行 3523-3524）→ `Session.setInsets`（行 283）→ `WindowManagerService.setInsetsWindow`（行 2258-2284），行 2284 强制 `updateInputWindowsLw(true)`，所以**立即生效**，不用等下一次布局。

### 5.5 车机落地顺序

1. 先在应用侧用 `OnComputeInternalInsets` 做形状，确认 `dumpsys input` 的 region 与预期一致；
2. 只有「不能改应用」的第三方窗口才用 WMS 策略；
3. 倒车影像：先 `mode 3` 屏蔽地图，再显示影像窗口；退出时先关影像再 `mode 0`，避免「地图被屏蔽且影像未出」的黑洞；
4. trusted 场景必须同时确认「不吃触摸」：`FLAG_NOT_TOUCHABLE` 或 `mode 3`；
5. 多屏按 displayId 校验，不要用全局坐标系直接算。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/wm/TouchRegionPolicy.java` | 新增 | 四种模式的 region 计算 |
| `.../server/wm/InputMonitor.java` | 修改 | 字段 + 末尾调用 + 强制刷新 |
| 应用侧 | 可选 | `OnComputeInternalInsets` 形状热区 |

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品名>-userdebug
m services -j32
adb root && adb remount
adb push out/target/product/<产品>/system/framework/services.jar /system/framework/
adb shell rm -rf /system/framework/oat/arm64/services.*
adb reboot
```

`persist.sys.` 前缀的属性 `system_server` 默认可读；若改用 `vendor.` 前缀需补 sepolicy。

---

## 七、验证方法

### 7.1 输入窗口表

```bash
adb shell dumpsys input | grep -A3 -E "name='<目标窗口名>'" | head -20
# 关注 inputConfig=  frame=[l,t][r,b]  touchableRegion=
```

预期：mode 1 的 `touchableRegion` 比 `frame` 大一圈；mode 2 是一串逼近圆的矩形；mode 3 的 region 为空；mode 4 的 `inputConfig` 含 `TRUSTED_OVERLAY`。格式来自 `InputDispatcher::dump`（行 5339-5362），位名来自 `WindowInfo::InputConfig`（`WindowInfo.h` 行 138-175）。

### 7.2 dumpsys window 对照

```bash
adb shell dumpsys window windows | grep -E "Window\{|mFrame=" | head -40
adb shell dumpsys window windows | grep -i "mTouchableInsets\|mGivenTouchableRegion"
```

`dumpsys window` 打的是 WMS 原始值（`WindowState.java` 行 4461-4465），全局坐标；`dumpsys input` 是 SF 换算后的 display 坐标。两者对照可快速区分「region 没算对」与「坐标换算错了」。

### 7.3 行为验证

```bash
adb shell input tap <cx> <cy>        # 热区中心应命中
adb shell input tap <cx> <cy-40>     # 热区外应落到下层
adb shell input swipe 500 900 500 300 400   # 连续滑动确认无死区
adb shell input tap 10 10            # 设了 WATCH_OUTSIDE_TOUCH 时应收到 ACTION_OUTSIDE
```

### 7.4 数据口径

T1/T2 以「应用是否收到 DOWN」为准，不看截图；T4 只统计 DOWN 触发的 `ACTION_OUTSIDE`，MOVE 不应出现；T5 在应用侧读 `MotionEvent.FLAG_WINDOW_IS_OBSCURED`；T6 关闭属性后重新 dump，与基线逐行比对。

---

## 八、排错表

| 现象 | 根因 | 对策 |
|---|---|---|
| 热区整体偏移一个状态栏高度 | region 用全局坐标传给了 surface 系 | 减 `frame.left/top`，见 5.2 |
| 放大无效 | `useSurfaceBoundsAsTouchRegion` 为真，crop 覆盖 region | 先 `setReplaceTouchableRegionWithCrop(false)` + `setTouchableRegionCrop(null)` |
| 点热区没反应 | 窗口设了 `FLAG_NOT_TOUCHABLE` 或被 `DisplayPolicy` 强制 | `dumpsys input` 看 `inputConfig` 是否含 `NOT_TOUCHABLE` |
| 点热区穿透到下层 | 窗口 `NOT_VISIBLE`（未显示或被 policy 隐藏） | 查 `canReceiveInput` 对应的可见性 |
| `ACTION_OUTSIDE` 只来一次 | 原生只对 DOWN 派发 | 属预期，不要等 MOVE |
| 弹窗点外面直接点到桌面 | 设了 `FLAG_NOT_FOCUSABLE`，`isModal` 变 false | 保留模态，改用 region 缩小 |
| 改完属性不生效 | 没有触发窗口遍历 | 切焦点/旋转/`setInsets` 触发一次，或重启 framework |
| trusted 后底层仍报遮挡 | 只设 trusted，region 仍在 | 同时 `FLAG_NOT_TOUCHABLE` 或 mode 3 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 吃掉下层点击 | 高 | 放大后覆盖邻接控件 | 白名单 + 放大值不超过 24px |
| 误屏蔽导航 | 高 | mode 3 作用到系统窗口 | 包名精确匹配，禁止空包名配 mode 3 |
| 遮挡漏报 | 中 | trusted 让应用以为没被挡 | 只给真正的系统覆盖层 |
| 圆角热区不一致 | 低 | 视觉圆与 region 圆不同心 | 共用同一套圆心半径 |
| 属性残留 | 中 | persist 跨重启 | 回退脚本显式置 0 |

```bash
adb shell setprop persist.sys.wms.demo.touch.mode 0
adb shell setprop persist.sys.wms.demo.touch.pkg ""
adb reboot
adb shell dumpsys input | grep -c "touchableRegion"   # 与基线对比
```

---

## 十、延伸问答

### Q1：`FLAG_NOT_TOUCH_MODAL` 做了什么？为什么不在 `InputConfigAdapter` 里？

**考点**：flag 与区域的关系。

**答案**：

- 它不进 `inputConfig`，`LAYOUT_PARAM_FLAG_TO_CONFIG_MAP`（行 72-84）里没有它；
- 它让 `isModal()` 返回 false（`WindowManager.java` 行 4940-4943），于是 `getSurfaceTouchableRegion`（`WindowState.java` 行 2982）走 `getTouchableRegion`，region = 自己 frame；
- 模态时 region 扩到 activity root task 或屏幕四倍（行 2985-2998），「窗外」不存在。

**加分项**：`FLAG_NOT_FOCUSABLE` 也能让 `isModal` 变 false，这是「加个 NOT_FOCUSABLE 结果点击穿透」的根因，常被误判成 WMS bug。

### Q2：为什么透明区域还能点到？怎么让它点不到？

**考点**：命中判定依据。

**答案**：

- `windowAcceptsTouchAt`（`InputDispatcher.cpp` 行 475-490）只看 displayId、`NOT_VISIBLE`、`NOT_TOUCHABLE`、region 是否含该点，**不看 alpha**；
- 默认 `mTouchableInsets = TOUCHABLE_INSETS_FRAME`（`WindowState.java` 行 474），整个 frame 都可点；
- 想不可点用 `FLAG_NOT_TOUCHABLE`（映射见 `InputConfigAdapter.java` 行 74-75），或在 WMS 里 `clearTouchableRegion`。

**加分项**：alpha 只在 `canBeObscuredBy`（行 2709-2717）出现，且必须 `alpha==0` 且 `NOT_TOUCHABLE` 才算不可见；`DisplayPolicy` 还会把带 `NOT_TOUCHABLE` 的 system alert 窗口 alpha 压到 0.8（`InputManager.DEFAULT_MAXIMUM_OBSCURING_OPACITY_FOR_TOUCH`，行 200），那是兼容旧应用的做法。

### Q3：`ACTION_OUTSIDE` 为什么收不到？为什么只有一次？

**考点**：outside 的派发条件。

**答案**：

- 必须设 `FLAG_WATCH_OUTSIDE_TOUCH`（`WindowManager.java` 行 1933）→ `WATCH_OUTSIDE_TOUCH`（`InputConfigAdapter.java` 行 80-81）；
- 只有 `ACTION_DOWN` 时 `addOutsideTargets` 为真（`InputDispatcher.cpp` 行 2118-2119 传 `isDown`），后续 MOVE/UP 不补发；
- 窗口必须在被命中窗口之上，因为命中后直接 `return`（行 1123-1126），下面的窗口来不及进 outside 列表。

**加分项**：模态窗口永远收不到 outside，因为 region 覆盖全屏，任何点都在「里面」。

### Q4：trusted overlay 能替代 `FLAG_NOT_TOUCHABLE` 吗？

**考点**：遮挡与命中的正交性。

**答案**：

- trusted 只让 `canBeObscuredBy` 返回 false（`InputDispatcher.cpp` 行 2722-2723），不产生遮挡事件；
- 它不改变 `windowAcceptsTouchAt`，窗口仍会命中并吃掉事件；
- 水印类窗口要「不挡也不吃」，必须 trusted + `FLAG_NOT_TOUCHABLE`（`InputMonitor.setTrustedOverlayInputInfo` 行 687-696 同时 `clearTouchableRegion`）。

**加分项**：trusted 会从父图层继承（`Layer.cpp` 行 2517-2522），给子 surface 单独 trusted 不一定生效。

### Q5：车机悬浮按钮「只响应圆内」，两条路怎么选？

**考点**：region 的两种来源。

**答案**：

- 应用侧：`OnComputeInternalInsetsListener` + `TOUCHABLE_INSETS_REGION`（`ViewTreeObserver.java` 行 271），region 用 `Path.addCircle` + `Region.setPath`（`Region.java` 行 117），坐标相对 frame 原点，零风险且立即生效（`setInsetsWindow` 行 2284 强制刷新）；
- 系统侧：在 `InputMonitor.populateInputWindowHandle` 末尾改 wrapper（本篇 5.3），适合不能改应用的场景。

**加分项**：Region 是整数矩形集合，圆会被栅格化，半径小于 8px 时视觉与命中明显不一致；多屏下 `getFrame()` 是该窗口所在屏的逻辑坐标，而 region 是 surface 坐标，跨屏拖动必须每帧重算。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
