# 输入焦点与 InputMonitor · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/06_input_focus/输入焦点与InputMonitor.md`](../06_input_focus/输入焦点与InputMonitor.md)（输入链路原理、面试答案、模块关系在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 `InputChannel` 是 App 与 `InputDispatcher` 的事件管道；知道 `SurfaceControl` 是 WMS 给 App 的图层句柄；理解「焦点窗口」在 WMS 里是 `DisplayContent.mCurrentFocus`。不需要读过 InputMonitor。
> **预计时长**：3 小时（Stage 1-2 各 25 分钟，Stage 3-5 各 40 分钟，Stage 6 约 30 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。所有行号均在该基线上实际 `grep -n` / `sed` 核实；与专题不一致处以本文为准。

> **一句话先记住**：**WMS 只决定「按键焦点」（key focus）并生成 `InputWindowInfo`；触摸事件最终落到哪个窗口，由 native `InputDispatcher` 根据这些窗口信息自行命中测试决定。** 本文 Stage 5-6 会把这条边界一行行对上。

**关键行号速查表**：

| 落点 | 文件 | 核实行号 |
|---|---|---|
| 类 / 按键焦点 token / 脏标志 | `InputMonitor.java` | 74 / 78 / 81 |
| 专用输入事务 | 同上 | 95 |
| 置脏 / 异步调度 | 同上 | 319-320 / 324-338 |
| 同步刷新并 merge | 同上 | 346-351 |
| 遍历窗口树 | 同上 | 548 |
| 单窗口填充字段 | 同上 | 241-315 |
| 写入 SurfaceControl | 同上 | 637 / 650 |
| `setInputFocusLw` | 同上 | 358（写 token 463-464） |
| WMS 焦点入口 | `WindowManagerService.java` | 6144 |
| 多屏遍历 / 记录顶层屏 | `RootWindowContainer.java` | 470 / 477 / 498 |
| 找焦点窗口 / 赋值 / 通知无障碍 | `DisplayContent.java` | 3598 / 3660 / 3718 |
| SF 回调窗口信息 | `SurfaceFlinger.cpp` | 3907 |
| native 派发器收窗口列表 | `InputDispatcher.cpp` | 4694 / 4714 / 4773 |

---

## Stage 1：先划边界——InputMonitor 是什么、不是什么

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputMonitor.java` 行 **74-150**。

**先看什么（带着问题）**：
1. `InputMonitor` 是每个 Display 一个，还是全局一个？
2. `mInputFocus` 存的是什么？是窗口对象还是 Binder token？
3. 它有没有保存「触摸目标」？
4. 它的 `Handler` 是谁的？为什么和动画共用？

**答案要点（读完核对）**：
1. 行 74 `final class InputMonitor`；行 89-90 有 `mDisplayId` 与 `mDisplayContent`——**每屏一个实例**，由 `DisplayContent` 持有。
2. 行 78 `private IBinder mInputFocus = null;`，注释写明「for keys and other non-touch events」。它是 `InputChannel` 的 token，不是 `WindowState`。
3. 没有「当前触摸窗口」字段。触摸命中是 `InputDispatcher` 的事；WMS 只提供每个窗口的 `InputWindowInfo`（touchableRegion、flags、layer 等），由 native 计算。
4. 行 96 `mHandler`，行 146 `mHandler = mService.mAnimationHandler`——输入窗口信息随动画 Handler 异步刷新，避免在窗口操作的关键路径上同步做重活。

**自测问题**：
- 为什么 `mInputFocus` 用 `IBinder` 而不是 `WindowState`？（提示：要跨进程交给输入系统，且窗口可能先销毁。）
- 多屏时 `InputMonitor` 怎么区分？（提示：行 89-90。）

---

## Stage 2：异步刷新——三个布尔标志组成的状态机

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputMonitor.java` 行 **319-353**（置脏、调度、立即刷新）。

**先看什么（带着问题）**：
1. `updateInputWindowsLw(false)` 在什么情况下直接返回？
2. 为什么要 `mUpdateInputWindowsPending`？只用 `Needed` 不够吗？
3. `updateInputWindowsImmediately` 和普通路径差在哪？

**答案要点（读完核对）**：
1. 行 319 `setUpdateInputWindowsNeededLw()` 置 `mUpdateInputWindowsNeeded = true`（行 320）。
2. 行 324 `updateInputWindowsLw(boolean force)`：行 325-327 若 `!force && !mUpdateInputWindowsNeeded` 直接 return；行 328 `scheduleUpdateInputWindows()`。
3. 行 331 `scheduleUpdateInputWindows()`：行 332 屏已移除则返回；行 337 `mUpdateInputWindowsPending = true` 去重；行 338 `mHandler.post(mUpdateInputWindows)`。**`Needed` 表示「数据脏了」，`Pending` 表示「已经排进队列」**，两者缺一不可。
4. 行 346 `updateInputWindowsImmediately(SurfaceControl.Transaction t)`：行 348 移除已排队的回调，行 349 置 `mUpdateInputWindowsImmediately`，行 350 直接 `run()`，行 351 `t.merge(mInputTransaction)`——供 `relayout` 等需要「本事务内立刻生效」的场景使用。

**自测问题**：
- 连续 100 次 `setUpdateInputWindowsNeededLw()` 会 post 100 次吗？（提示：行 337 的去重。）
- `force=true` 的典型调用点在哪？（提示：`relayout` 创建 Surface 异常、窗口增删的收尾。）

---

## Stage 3：投影——把窗口树变成一串 InputWindowInfo

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputMonitor.java` 行 **519-560**（`updateInputWindows`）、行 **561-640**（`accept` 回调）。

**先看什么（带着问题）**：
1. 遍历方向是从顶到底还是从底到顶？为什么？
2. 没有 `InputChannel` 的窗口会怎样？有 Surface 但不可触摸的窗口呢？
3. 正在拖拽时，遍历过程中额外做了什么？
4. 输入消费者（PIP / 壁纸 / Recents）在哪里被加进来？

**答案要点（读完核对）**：
1. 行 548 `mDisplayContent.forAllWindows(this, true /* traverseTopToBottom */)`——从 Z 序顶到底遍历，先遇到的窗口优先。
2. `accept` 中：`w.mInputChannelToken == null || w.mRemoved || !w.canReceiveTouchInput()` 时，若仍有 Surface，则走 `populateOverlayInputInfo` + `setInputWindowInfoIfNeeded`（行 563-570），让该图层不接收事件但仍参与遮挡计算；没有 Surface 则直接跳过。
3. 行 627 `if (mInDrag && w.isVisible() && w.getDisplayContent().isDefaultDisplay)` 调 `mDragDropController.sendDragStartedIfNeededLocked(w)`——拖拽期间保证潜在落点收到 `DRAG_STARTED`。
4. 行 533 `resetInputConsumers(mInputTransaction)` 先清空；行 544 起按需 `show` Recents 消费者（PIP 在行 603 附近，壁纸消费者在行 616）；行 549 `updateInputFocusRequest(...)`；行 552 `mDisplayContent.getPendingTransaction().merge(mInputTransaction)`，随后 `scheduleAnimation()`。
5. 行 636 `populateInputWindowHandle(...)` 填字段，行 637 `setInputWindowInfoIfNeeded(mInputTransaction, surfaceControl, handle)` 写给 Surface。

**自测问题**：
- 一个 `FLAG_NOT_TOUCHABLE` 的窗口还会出现在输入窗口列表里吗？为什么？（提示：用于遮挡/可信覆盖层判定。）
- 为什么遍历要「从顶到底」？（提示：焦点/命中优先看顶层。）

---

## Stage 4：字段从哪来——populateInputWindowHandle 逐项对照

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputMonitor.java` 行 **241-315**（填充）、行 **644-695**（写 Surface 与 trusted overlay）。

**先看什么（带着问题）**：
1. `InputWindowInfo` 里哪些字段直接来自 `WindowManager.LayoutParams`？
2. `focusable` 是怎么算的？为什么还要看「是否在顶层屏」？
3. `touchableRegion` 什么时候用窗口自己的区域，什么时候用裁剪？
4. 「可信覆盖层」为什么要单独标记？

**答案要点（读完核对）**：
1. 行 241 入口；行 252 `setName(w.getName())`；行 264 `setInputConfigMasked(...)` 由窗口 type/flags/inputFeatures 经 `InputConfigAdapter` 转成输入配置；行 311 `setTouchableRegionCrop(...)`。
2. 行 269-271：`focusable = w.canReceiveKeys() && (mService.mPerDisplayFocusEnabled || mDisplayContent.isOnTop())`。**能接收按键 ≠ 一定是焦点**；还要么开启 per-display focus，要么本屏就是顶层屏。
3. 行 284 起判断 Task 形态：TaskOrganizer 管理的非全屏任务用 `useSurfaceBoundsAsTouchRegion = true`（触摸区域跟随 Surface 裁剪）；否则若 `cropWindowsToRootTaskBounds()`，用 RootTask 的 SurfaceControl 作为 crop。行 313-315：不替换区域时，`w.getSurfaceTouchableRegion(mTmpRegion, attrs)` 后 `setTouchableRegion`。
4. 行 687 `setTrustedOverlayInputInfo(...)` 与行 693 `setTrustedOverlay(true)`：可信覆盖层（如无障碍放大镜）可以接收事件但不参与普通遮挡，必须显式标记，否则会被当成恶意遮挡。
5. 行 644 `setInputWindowInfoIfNeeded` 内部最终调行 650 `inputWindowHandle.applyChangesToSurface(t, sc)`——**WMS 的交付物是「挂在 SurfaceControl 上的窗口信息」**。

**自测问题**：
- 同一个 App 的两个窗口，`focusable` 可能一个 true 一个 false 吗？依据是什么？（提示：行 269 的 `canReceiveKeys`。）
- 为什么 `touchableRegion` 不总是窗口矩形？（提示：分会话、裁剪、缩放。）

---

## Stage 5：焦点怎么算——三层调用链

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **6144-6150**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\RootWindowContainer.java` 行 **470-505**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java` 行 **3598-3725**。

**先看什么（带着问题）**：
1. WMS 自己算焦点吗？
2. 多屏时谁决定「顶层屏」？这个结果还会通知谁？
3. 单屏内怎么从窗口树挑出 `mCurrentFocus`？
4. 焦点变化后，哪一行把结果同步给 `InputMonitor`？

**答案要点（读完核对）**：
1. 行 6144 `WMS.updateFocusedWindowLocked` 只是薄封装：打 trace `wmUpdateFocus` 后委托 `mRoot.updateFocusedWindowLocked(...)`。
2. 行 470 `RootWindowContainer.updateFocusedWindowLocked` 从 `mChildren` 末尾往前遍历（行 474），行 477 读每屏的 `dc.mCurrentFocus`，行 484 记录第一个非空的屏为 `topFocusedDisplayId`；行 498 `mInputManager.setFocusedDisplay(...)`，行 500 同步给无障碍控制器。
3. 行 3598 `DisplayContent.findFocusedWindowIfNeeded(...)`：行 3599-3601 在未开启 per-display focus 且已有顶层屏时返回 null；否则行 3603 `findFocusedWindow()` 用 `forAllWindows(mFindFocusedWindow, true)` 从顶到底找第一个满足条件的窗口。
4. 行 3628 `updateFocusedWindowLocked`：行 3630 先算 `newFocus`，行 3631 与 `mCurrentFocus` 相同则直接返回 false；否则行 3660 `mCurrentFocus = newFocus`，行 3662-3670 清 ANR 统计集合并解除 `paused`。
5. 行 3689 `getInputMonitor().setInputFocusLw(newFocus, updateInputWindows)` 把焦点交给输入模块；行 3718 `accessibilityController.onWindowFocusChangedNot(getDisplayId())` 通知无障碍。

**自测问题**：
- 焦点窗口一定是可见窗口吗？（提示：谓词 `mFindFocusedWindow` 行 743 先要求 `canReceiveKeys()`，行 753 起还有 IME 子窗口、IME dialog 的附加排除条件。）
- IME 窗口变化为什么会触发重新找焦点？（提示：行 3635-3649 的 `mInputMethodWindow` 分支。）

---

## Stage 6：写入与边界——WMS 到此为止，剩下交给 native

**打开**：
- `InputMonitor.java` 行 **358-470**（`setInputFocusLw` / `requestFocus`）；
- `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp` 行 **3907**；
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **4694 / 4714 / 4773**。

**先看什么（带着问题）**：
1. `setInputFocusLw` 在什么情况下把焦点置空？
2. 真正写入 native 的调用是哪一行？
3. WMS 有没有直接调用 `InputDispatcher`？中间经过谁？
4. `FocusResolver` 和 WMS 的 `mCurrentFocus` 是什么关系？

**答案要点（读完核对）**：
1. 行 358 入口；行 361 取 `newWindow.mInputChannelToken`；行 363 与 `mInputFocus` 相同则返回去重。
2. 行 444 / 451 两处 `mInputFocus = null`：窗口为 null，或窗口没有 Surface / 不可 focusable（行 448 判定）。
3. 行 463-464 `mInputFocus = focusToken; mInputTransaction.setFocusedWindow(mInputFocus, windowName, mDisplayId);`——焦点写入的是**输入事务**，随 SurfaceControl 提交。
4. 提交后由 SurfaceFlinger 汇总窗口信息，行 3907 `mWindowInfosListenerInvoker->windowInfosChanged(...)` 通知监听者；native `InputDispatcher` 在行 4694 `setInputWindows(...)`、行 4714 `setInputWindowsLocked(...)` 更新窗口列表，行 4773 `mFocusResolver.setInputWindows(displayId, windowHandles)` 让 native 焦点解析器重建按键焦点。
5. **边界**：WMS 负责「谁是按键焦点」以及每个窗口的可触摸属性；**触摸命中、手势拆分、事件分发目标由 `InputDispatcher` 决定**。排查「点击没反应」时，WMS 侧只能证明窗口信息是否正确，不能直接得出触摸目标。

**动手验证**：
```bash
adb shell dumpsys input | grep -iA5 "FocusedWindow\|FocusedApplication"
adb shell dumpsys window windows | grep -i "mCurrentFocus\|mFocusedApp"
adb shell dumpsys input | grep -i "TouchStates\|Windows"
```
- `dumpsys window` 的 `mCurrentFocus` 对应 `DisplayContent.mCurrentFocus`（行 528 字段、行 3660 赋值）。
- `dumpsys input` 的 `FocusedWindow` 对应 native `FocusResolver` 的结果；两者不一致时，优先怀疑窗口信息未刷新（Stage 2 的 `Pending`）。

**自测问题**：
- `dumpsys window` 有焦点、`dumpsys input` 没有，可能是哪一步没完成？（提示：事务未提交 / `updateInputWindowsLw` 未跑。）
- 为什么「WMS 焦点窗口」和「触摸落点窗口」可以不是同一个？（提示：`FLAG_NOT_FOCUSABLE` 但可触摸的窗口。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **触摸目标不是 WMS 选的（必记）**：WMS 只产出 `InputWindowInfo`（Stage 4），触摸命中由 native `InputDispatcher` 完成。任何「WMS 把触摸分给某窗口」的说法都不准确。
2. **`mInputFocus` 只是按键焦点 token**：行 78 注释写明 non-touch；不要把它当「当前交互窗口」。
3. **`focusable` 是算出来的**：行 269-271 同时要求 `canReceiveKeys()` 与「本屏在顶层（或开启 per-display focus）」。窗口可见 ≠ 可聚焦。
4. **刷新是异步的**：`updateInputWindowsLw` 只置脏 + post（行 324-338），真正执行在 Handler；需要同帧生效必须走 `updateInputWindowsImmediately`（行 346-351）。
5. **交付物挂在 SurfaceControl 上**：行 650 `applyChangesToSurface`；窗口信息不是 WMS 逐条 Binder 给 InputManager，而是由 SF 汇总后通知 native。唯一的例外是焦点屏切换：`RootWindowContainer` 行 498 会调 `mInputManager.setFocusedDisplay(...)`。
6. **每屏一份**：`InputMonitor` 由 `DisplayContent` 持有（行 89-90），焦点也是 per-display（行 3598-3601 的 `mPerDisplayFocusEnabled` 分支）。
7. **本基线字段包装类**：`InputWindowHandle` 被 `InputWindowHandleWrapper` 包了一层（行 561），比较/脏检查在 wrapper 内做；直接改 `InputWindowHandle` 字段可能不触发提交。
8. **拖拽是特例**：拖拽期间 `mInDrag` 会额外广播 `DRAG_STARTED`（Stage 3 第 3 点），且拖拽层有自己的输入窗口（见 09 专题）。
9. **本基线的包装层**：`w.mInputWindowHandle` 是 `InputWindowHandleWrapper`（行 561），字段填充走 `populateInputWindowHandle`（行 241），提交走 `applyChangesToSurface`（行 650）。按旧文章直接改 `InputWindowHandle` 字段，可能绕过 wrapper 的脏检查而不生效。

---

## 通关标准

- 能讲出主链：**窗口树变化 → `setUpdateInputWindowsNeededLw` → 异步 `updateInputWindows` → `accept` 逐窗口 `populateInputWindowHandle` → 写 SurfaceControl → SF 汇总 → native `InputDispatcher.setInputWindows` → `FocusResolver`**。
- 能指出关键分支：脏检查（行 325）、`Pending` 去重（行 337）、`focusable` 计算（行 269）、焦点置空（行 444/451）、per-display（行 3598）。
- 能明确回答：「WMS 决定按键焦点，触摸目标由 native InputDispatcher 决定」，并说出证据行号。
- 能完成 Stage 6 的 `dumpsys window` / `dumpsys input` 对照。

---

## 回到专题

读完回到 [`输入焦点与InputMonitor.md`](../06_input_focus/输入焦点与InputMonitor.md)：

- 第 1.4 节「从窗口树到输入派发」——用 Stage 1/3 的边界重画一遍。
- 第 2.1-2.6 节——逐段对照 Stage 2-5；注意专题 2.5 的流程图把「`mCurrentFocus` 赋值」标在行 477，实际 477 是 `RootWindowContainer` 读取该字段，赋值在 `DisplayContent` 行 3660。
- 第 3.1 节时序图——核对「addWindow → 焦点更新 → 输入刷新」的顺序。
- 第 4 章 Q1/Q3/Q4/Q10——重点检验「WMS 与 IMS 分工」「异步原因」「焦点算法」「点击无反应定位」。
- 第 6 章「边界说明」——确认 native `InputDispatcher` 的职责边界。
- 第 8.3 节「版本差异」——对照本文卡点 7（Wrapper）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
