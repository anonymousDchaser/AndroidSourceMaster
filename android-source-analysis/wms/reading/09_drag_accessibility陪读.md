# 拖拽手势与无障碍窗口 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/09_drag_accessibility/拖拽手势与无障碍窗口.md`](../09_drag_accessibility/拖拽手势与无障碍窗口.md)（拖拽状态机、无障碍窗口观察原理在专题里；本文给读码路线与自测脚本）
> **前置知识**：知道 `IWindowSession` 是 App 与 WMS 的窗口会话接口；知道 `InputChannel` + `InputEventReceiver` 的事件接收模型；了解 `View.startDragAndDrop` 会带一个「拖影 Surface」。不需要读过 DragState。
> **预计时长**：3 小时（Stage 1-2 各 30 分钟，Stage 3-4 各 40 分钟，Stage 5 约 35 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。行号均来自实际 `grep -n` / `sed`。

**关键行号速查表**：

| 落点 | 文件 | 核实行号 |
|---|---|---|
| Binder 入口 | `Session.java` | 325（转发 334） |
| 拖拽总入口 | `DragDropController.java` | 97 |
| 超时常量 | 同上 | 48 / 49 |
| 创建 DragState | 同上 | 150 |
| 无障碍分支 | 同上 | 188-196 |
| DragState 类 / 构造 | `DragState.java` | 76 / 146 |
| 输入拦截层 | 同上 | 163-184 / 348-380 |
| 拖拽层 type | 同上 | 366 |
| 结束清理 | 同上 | 567 |
| 无障碍控制器 | `AccessibilityController.java` | 123 / 356 |
| 无障碍窗口填充 | `AccessibilityWindowsPopulator.java` | 53 / 146 / 527 |
| 焦点变化触发 | `DisplayContent.java` | 3718 |

---

## Stage 1：Binder 入口——App 调 startDragAndDrop 之后第一站

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\Session.java` 行 **320-345**。

**先看什么（带着问题）**：
1. `performDrag` 的入参里，哪一个是「拖影图层」？
2. 在清 Binder 身份之前，先做了什么校验？
3. `Session` 自己做拖拽逻辑吗？真正入口在哪？
4. 为什么返回的是 `IBinder` 而不是 boolean？

**答案要点（读完核对）**：
1. 行 325 方法签名：`SurfaceControl surface` 就是 App 侧创建的拖影图层；后面还有 `touchX/touchY`、`thumbCenterX/thumbCenterY` 与 `ClipData`。
2. 行 328-331：先 `validateAndResolveDragMimeTypeExtras(data, callingUid, callingPid, mPackageName)` 解析/校验 ClipData（含 URI 权限），再 `validateDragFlags(flags)`；这两步在 `Binder.clearCallingIdentity()` 之前，保证用的是调用者身份。
3. 行 334 `return mDragDropController.performDrag(mPid, mUid, window, flags, surface, ...)`——`Session` 只做入口校验与身份切换。
4. 返回 `IBinder` 是本次拖拽的 token；后续 `reportDropResult` / `cancelDragAndDrop` 靠它配对，防止旧拖拽的回调误伤新拖拽。

**自测问题**：
- 为什么 MIME/URI 校验必须在清身份之前？（提示：要用调用者的 uid/pid 判权限。）
- 传错 token 的 `reportDropResult` 会怎样？（提示：Stage 2 的 token 比对。）

---

## Stage 2：DragDropController.performDrag——五道门禁与一次状态创建

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DragDropController.java` 行 **40-70**、行 **97-210**。

**先看什么（带着问题）**：
1. 普通拖拽和无障碍拖拽的超时各是多少？
2. `performDrag` 在什么情况下直接返回 null？
3. `mCallback.prePerformDrag` 是谁的钩子？失败会怎样？
4. 拖影的初始 alpha 由什么决定？
5. DragState 创建后，输入通道在哪一行注册？

**答案要点（读完核对）**：
1. 行 48 `DRAG_TIMEOUT_MS = 5000`（拖影移除兜底）；行 49 `A11Y_DRAG_TIMEOUT_DEFAULT_MS = 60000`（无障碍默认），实际还会经 `getRecommendedTimeoutMillis` 调整（行 193-195）。
2. 行 97 入口；行 106 `mCallback.get().prePerformDrag(...)`，为 false 直接返回 null（行 110-113）；行 116 `dragDropActiveLocked()` 已有拖拽则拒绝；行 121-124 取 `callingWin`，为 null 或 `!canReceiveTouchInput()` 拒绝；行 140 `displayContent == null` 拒绝。
3. 行 72 `mCallback` 是 `AtomicReference<IDragDropCallback>`，行 88 `registerCallback(...)` 可替换；注册入口是 `WindowManagerService` 行 8079-8080 的 `registerDragDropControllerCallback(...)`，供测试/SystemUI 等替换拖拽行为（如定制拖影动画、落点判定）。
4. 行 145-146：`DRAG_FLAG_OPAQUE` 未设置时 alpha 为 `DRAG_SHADOW_ALPHA_TRANSPARENT`，否则 1；创建后行 181 `transaction.setAlpha(surfaceControl, mDragState.mOriginalAlpha)`。
5. 行 150 `mDragState = new DragState(...)`；行 162 `mCallback.get().registerInputChannel(mDragState, display, mService.mInputManager, ...)` 建立拖拽输入通道；行 184 `mDragState.updateDragSurfaceLocked(true, touchX, touchY)` 把拖影移到手指位置。

**自测问题**：
- 拖拽进行中再发起一次拖拽，会走到哪一行被拒？（提示：行 116。）
- `prePerformDrag` 返回 false 与 `callingWin == null` 的失败语义有何不同？（提示：一个是被定制逻辑拒绝，一个是窗口已不可用。）

---

## Stage 3：DragState 与输入拦截——拖影是 App 的，输入层是 WMS 的

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DragState.java` 行 **76-200**；
- 同文件 行 **348-385**（`InputInterceptor`）。

**先看什么（带着问题）**：
1. `DragState` 是自己创建拖影 Surface 吗？
2. `mInputSurface` 是什么？为什么要单独建一个覆盖全屏的输入层？
3. 拖拽窗口的 type、layer、可聚焦性、触摸区域分别是什么？
4. 为什么拖拽窗口「可聚焦」却「触摸区域为空」？

**答案要点（读完核对）**：
1. 不是。行 146 构造器接收调用方传入的 `SurfaceControl surface`，赋给 `mSurfaceControl`；WMS 只移动/改 alpha/结束时 reparent 或让渡，不负责画拖影内容。
2. 行 163-170 `showInputSurface()` 用 `makeSurfaceBuilder(...).setContainerLayer().setName("Drag and Drop Input Consumer").setParent(mDisplayContent.getOverlayLayer())` 创建 `mInputSurface`；行 181-184 `show` + `setInputWindowInfo` + `setLayer(Integer.MAX_VALUE)` + `setCrop` 到全屏，并用 `syncInputWindows().apply(true)` 保证输入信息先于触摸转移生效。
3. 行 348 `class InputInterceptor`；行 366 `mDragWindowHandle.layoutParamsType = TYPE_DRAG`；type 对应的策略层是 30（`WindowManagerPolicy` 行 587-590）。
4. 行 375 `inputConfig = InputConfig.PREVENT_SPLITTING`，注释说明保持 focusable 以便拖拽期间消费按键（例如 ESC 取消拖拽）；行 378 `touchableRegion.setEmpty()`——**触摸不落在拖拽窗口上，而由拖拽输入通道单独接收**。

**自测问题**：
- 拖影内容由谁绘制？（提示：App 传入的 SurfaceControl。）
- 拖拽时为什么普通 App 收不到触摸？（提示：输入通道被 `registerInputChannel` 接管 + 触摸区域转移。）

---

## Stage 4：结束与清理——endDragLocked 只做决策，closeLocked 才真清理

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DragState.java` 行 **196-282**（`closeLocked`）、行 **567-578**（`endDragLocked`）、行 **580-594**（`cancelDragLocked`）。

**先看什么（带着问题）**：
1. `endDragLocked` 一定会走到清理吗？什么情况下它只是启动返回动画？
2. 真正向窗口发 `ACTION_DRAG_ENDED` 的是哪个方法？
3. 拖影一定要销毁吗？什么情况下「让渡」给目标/源？
4. 为什么让渡拖影后还要发一个 5 秒超时消息？

**答案要点（读完核对）**：
1. 行 567 `endDragLocked()`：行 568-570 若已有 `mAnimator` 直接返回；行 571-575 若拖拽未被消费、且不是无障碍拖拽、且不让渡给源，则 `mAnimator = createReturnAnimationLocked()` 并返回——**等返回动画结束才调 `closeLocked`**；否则行 577 直接 `closeLocked()`。
2. 行 196 `closeLocked()` 才是清理主体：行 230-250 区间对 `mNotifiedWindows` 逐个 `dispatchDragEvent(ACTION_DRAG_ENDED)`，未消费时把坐标回传源窗口。
3. 行 255-257 先 `mTransaction.remove(mInputSurface).apply()`；行 259-267 处理 `mSurfaceControl`：行 260 判断 `mRelinquishDragSurfaceToDropTarget` 与 `relinquishDragSurfaceToDragSource()`，都为 false 时行 261 `reparent(..., null)` 摘出窗口树，否则让渡；行 280 `onDragStateClosedLocked(this)` 让控制器清空 `mDragState`。
4. 行 263-264 让渡时 `sendTimeoutMessage(MSG_REMOVE_DRAG_SURFACE_TIMEOUT, mSurfaceControl, DRAG_TIMEOUT_MS)`——接收方不处理时 5 秒后兜底移除，避免拖影永久停留。

**自测问题**：
- `mDragState` 什么时候变 null？（提示：`closeLocked` 行 280 的 `onDragStateClosedLocked`。）
- 一次「拖拽未消费」的结束，为什么可能先播返回动画再清理？（提示：行 571-575。）

---

## Stage 5：无障碍——窗口信息从哪来、焦点变化怎么通知

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\AccessibilityController.java` 行 **123-160**、行 **350-380**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\AccessibilityWindowsPopulator.java` 行 **53-70**、行 **140-160**、行 **520-545**；
- `DisplayContent.java` 行 **3718**。

**先看什么（带着问题）**：
1. `AccessibilityController` 是「窗口树镜像」还是「输入窗口镜像」？
2. 无障碍窗口列表的数据源是什么？多久更新一次？
3. 焦点变化如何触发无障碍重新计算？
4. 无障碍拖拽与普通拖拽在 WMS 的差异在哪一行？

**答案要点（读完核对）**：
1. 行 123 `final class AccessibilityController`；行 145 `mAccessibilityWindowsPopulator`，行 152 `new AccessibilityWindowsPopulator(mService, this)`——它不直接遍历窗口树，而是消费输入系统产出的窗口信息。
2. `AccessibilityWindowsPopulator` 行 53 `extends WindowInfosListener`；行 146 `onWindowInfosChanged(InputWindowHandle[] windowHandles, ...)` 接收 SF 汇总的窗口列表；行 151 `onWindowInfosChangedInternal(...)` 做增量比对；行 527 `notifyWindowsChanged(...)`，行 531 `mAccessibilityController.performComputeChangedWindowsNot(...)` 回调控制器。
3. 行 3718 `accessibilityController.onWindowFocusChangedNot(getDisplayId())` 在焦点更新末尾触发；`AccessibilityController` 行 356 收到后，找到该屏的 `WindowsForAccessibilityObserver`，行 370-371 调 `performComputeChangedWindows(false)`；行 375 再补初始化未初始化的 observer。
4. 无障碍拖拽：`DragDropController` 行 188-196，注释 `Skip surface logic for a drag triggered by an AccessibilityAction`——不建拖影/不注册输入通道，直接 `broadcastDragStartedLocked`，并用 `getRecommendedTimeoutMillis(A11Y_DRAG_TIMEOUT_DEFAULT_MS, FLAG_CONTENT_CONTROLS)` 设置结束超时。

**自测问题**：
- 为什么无障碍窗口信息会受「输入窗口」影响，而不是纯窗口树？（提示：Populator 继承 `WindowInfosListener`，数据来自 `InputWindowHandle[]`。）
- 焦点没变但窗口移动了，无障碍会更新吗？（提示：窗口信息变化也走 `onWindowInfosChanged`。）

---

## Stage 6：动手验证

**打开**：无需新文件。

**先看什么（带着问题）**：拖拽进行中，`dumpsys window` 能看到什么？无障碍开关与窗口列表怎么查？拖拽结束后 `Drag and Drop Input Consumer` 图层还在，说明哪一步没走完？

**答案要点（读完核对）**：
```bash
adb shell dumpsys window windows | grep -iE "Drag|mCurrentFocus|mFocusedApp"
adb shell dumpsys input | grep -iA8 "drag"          # 拖拽输入通道/窗口
adb shell settings get secure enabled_accessibility_services
adb shell settings get secure accessibility_enabled
adb shell dumpsys accessibility | head -60
```
- 拖拽中应能看到 `Drag and Drop Input Consumer` 图层（`DragState` 行 164 的 name）与 `TYPE_DRAG` 窗口信息。
- `dumpsys input` 里拖拽通道存在，说明 Stage 2 行 162 的 `registerInputChannel` 成功。
- 无障碍窗口列表为空时，先确认服务已启用，再看 `AccessibilityWindowsPopulator` 是否注册了监听（`AccessibilityController` 行 219/238 区间）。

**自测问题**：`dumpsys window` 有拖拽图层但触摸无反应，优先查哪一步？（提示：输入通道注册 / `syncInputWindows`。）拖拽结束后输入层仍在，最可能是哪个清理分支没执行？（提示：`endDragLocked` 行 255-257。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **拖影不是 WMS 画的**：`DragState` 构造接收 App 传入的 `SurfaceControl`（行 146），WMS 只做位置/alpha/让渡。把「拖影创建」算到 WMS 头上是常见错误。
2. **两个 Surface 分工不同**：`mSurfaceControl` 是可见拖影（App 的），`mInputSurface` 是全屏输入拦截层（WMS 的，行 163-184），后者 layer 为 `Integer.MAX_VALUE`。
3. **拖拽窗口 focusable 但不可触摸**：行 375 保持焦点以消费按键，行 378 清空 touchableRegion；不要把「可聚焦」误读成「可点击」。
4. **拖拽超时有两个数**：普通 `DRAG_TIMEOUT_MS=5000`（行 48）用于移除让渡后的拖影；无障碍默认 60000（行 49），且会被 `getRecommendedTimeoutMillis` 调整（行 193-195）。
5. **无障碍拖拽是另一条分支**：行 188-196 明确跳过 surface 逻辑；不要拿普通拖拽的 Stage 3/4 套无障碍。
6. **`DragState` 是「一次拖拽一个」**：`DragDropController.mDragState`（行 64）单引用，新拖拽先过 `dragDropActiveLocked()`（行 116）。
7. **无障碍窗口数据源是输入窗口**：`AccessibilityWindowsPopulator extends WindowInfosListener`（行 53），从 `InputWindowHandle[]` 还原窗口，不是直接读 `RootWindowContainer`。
8. **可替换的回调**：`IDragDropCallback`（行 72/88，注册入口 WMS 行 8079-8080）可替换 `prePerformDrag`/`registerInputChannel`/`postPerformDrag` 等；本基线若被定制，拖影动画与落点判定可能与 AOSP 不同，读到时先确认 callback 实现。

---

## 通关标准

- 能讲出主链：**Session.performDrag 校验 → DragDropController 五道门禁 → new DragState（持有 App 拖影）→ registerInputChannel + 建全屏输入层 → 逐帧 updateDragSurface → endDragLocked 广播 DRAG_ENDED → 销毁或让渡拖影**。
- 能指出关键分支：拒绝条件（行 106/116/121/140）、无障碍分支（行 188-196）、拖拽窗口配置（行 366/375/378）、结束让渡（行 268-285）。
- 能讲清无障碍链：**焦点变化（DC 3718）→ AccessibilityController（356）→ WindowsForAccessibilityObserver / Populator（53/146/527）→ 无障碍服务**。
- 能完成 Stage 6 的 dump 对照。

---

## 回到专题

读完回到 [`拖拽手势与无障碍窗口.md`](../09_drag_accessibility/拖拽手势与无障碍窗口.md)：

- 第 1.4 节「拖拽与无障碍对象总图」——用 Stage 2/3/5 的实际类补全箭头。
- 第 2.1-2.5 节——逐段对照 Stage 1-4；重点核对 `DragState` 的双 Surface 与结束让渡。
- 第 2.6 节「AccessibilityController」——对照 Stage 5 的数据源（`WindowInfosListener`）。
- 第 3.1/3.2 节时序图——核对「输入通道注册」与「无障碍窗口更新」两条链。
- 第 4 章 Q1-Q10——重点用 Q2（为什么 App 收不到触摸）、Q4（无障碍拖拽差异）、Q6（焦点通知）自测。
- 第 6 章「边界说明」——确认 InputDispatcher / SurfaceFlinger 的职责边界。
- 第 8.3 节「版本差异」——对照本文卡点 8（callback 定制）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
