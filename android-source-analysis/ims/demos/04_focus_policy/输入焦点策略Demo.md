# Demo 04：输入焦点策略（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/04_input_dispatcher`、`wms/` 焦点与层级 ｜ 前置：`wms/demos/02_focus_top`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`.../wm/DisplayContent.java`、`.../wm/InputMonitor.java`、`.../wm/WindowState.java`、`.../wm/WindowManagerService.java`、`.../wm/InputWindowHandleWrapper.java`、`native/services/inputflinger/dispatcher/InputDispatcher.cpp`、`.../FocusResolver.cpp`、`.../Connection.h`
> 一句话摘要：**按键焦点是一条「WMS 提名 → 事务下发 → native 复核 → 命中投递」的四段链**；`DisplayContent.mCurrentFocus` 只是第一段，`FocusResolver.isTokenFocusable` 才是最终裁决者。想让某个窗口「永远持有焦点」，必须同时过 WMS 与 native 两道门。

---

## 一、场景与需求

### 1.1 手机视角：焦点就是「谁在吃键」

| 场景 | 现象 | 真正的责任方 |
|---|---|---|
| 悬浮球 / 录屏条弹出 | 输入法收起，键盘打字没反应 | 悬浮窗可获焦且层级高于 IME |
| 权限弹窗出现 | 返回键无效，只能点按钮 | `mCurrentFocus` 已被弹窗拿走 |
| 分屏左右两侧 | 点右边，左边应用仍吃键 | 触摸目标与按键焦点不是同一个概念 |
| 应用首帧未出 | 点击后按键丢一小段 | `focus.mWinAnimator.hasSurface()` 为 false，焦点被清空 |

### 1.2 车机 / DVR 视角：一块屏上一个焦点，但用户有两只手

方向盘、中控旋钮、语音、触摸屏可能同时产生事件，多显示区各自有「当前应用」。

| 诉求 | 量化目标 | 原因 |
|---|---|---|
| 倒车影像弹出时不抢媒体键 | 挂 R 挡后方向盘播放键仍到媒体 App | 安全件要看得见，但不能吃掉娱乐键 |
| 仪表与中控各自有焦点 | 仪表提示不改变中控的按键归属 | 双屏是两个独立驾驶信息区 |
| 告警弹窗必须能确认 | 弹窗出现 200ms 内可被方控选中 | 功能安全要求可操作性 |
| DVR 录像中快捷键不能失效 | 提示框弹出后 REC 键仍有效 | 事故取证不能断档 |

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 加了 `FLAG_NOT_FOCUSABLE` 就收不到键 | 触摸能点，按键全丢 | 该 flag 在 `canReceiveKeys` 里被硬性排除 |
| 强制设置焦点却不生效 | `dumpsys window` 显示新焦点，按键仍去旧窗 | native `isTokenFocusable` 返回 `NOT_VISIBLE` |
| 多屏只有一块能收键 | 副屏窗口置顶也没用 | `config_perDisplayFocusEnabled` 默认为 false |
| 弹窗一出 IME 消失 | 键盘收起，输入中断 | IME 层 13，弹窗层更高且可获焦 |
| 焦点频繁抖动 | `EventLog` 62001 刷屏 | 窗口首帧未出时反复 null → 新焦点 |
| 认为触摸焦点可以单独改 | 改了 `mCurrentFocus` 触摸仍命中别处 | 触摸目标是 native 按坐标现算 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| F1 | 焦点命中率 | `dumpsys input` 的 `FocusedWindows` 与预期一致的比例 | 100% |
| F2 | 按键可达率 | `input keyevent` 后目标 App 收到事件的比例 | 100% |
| F3 | 焦点切换时延 | 目标窗口 add 到 `mCurrentFocus` 变化 | ≤ 200ms |
| F4 | 不误伤 | 非目标应用焦点切换异常次数 | 0 |
| F6 | 触摸不受影响 | 强制按键焦点后触摸命中错误的次数 | 0 |
| F7 | IME 异常率 | 强制焦点期间输入法异常收起次数 | 0 |
| F8 | 回退等价 | 属性关闭后 F1-F7 与基线完全一致 | 100% |

F6 是本文核心指标：**强制按键焦点绝不能改触摸命中**，否则车机上会出现「按在 A 上、事件进 B」。

---

## 二、AOSP 原生实现全景

### 2.1 两条链的总览

```mermaid
graph TD
    TAP[用户手指点击] --> HIT[InputDispatcher findTouchedWindowAtLocked 按坐标命中]
    HIT --> TOUCH[触摸目标 每帧现算]
    CLICK[点击焦点外窗口] --> POL[policy onPointerDownOutsideFocus]
    POL --> WMSF[WMS onPointerDownOutsideFocusLocked]
    WMSF --> TASK[ATMS setFocusedTask]
    TASK --> FIND[DisplayContent updateFocusedWindowLocked]
    FIND --> CUR[mCurrentFocus]
    CUR --> IM[InputMonitor updateInputFocusRequest]
    IM --> TX[SurfaceControl 事务 setFocusedWindow]
    TX --> NAT[InputDispatcher setInputWindows]
    NAT --> FR[FocusResolver isTokenFocusable]
    FR --> KEY[按键目标]
```

左边从点击到「谁被提到前台」，右边从 `mCurrentFocus` 到「谁收键」，触摸那条根本不在同一路径上。四段链的承载者依次是：`DisplayContent` 选候选（`mCurrentFocus` 行 528、`updateFocusedWindowLocked` 行 3628）→ `InputMonitor` 写事务（`setInputFocusLw` 行 358、`requestFocus` 行 464）→ `InputDispatcher` 落地列表（`setInputWindows` 行 4694）→ `FocusResolver` 复核（`isTokenFocusable` 行 144-178）。

### 2.2 源码点 1：`FLAG_NOT_FOCUSABLE` 是在这里被排除的

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 3293-3308
    public boolean canReceiveKeys(boolean fromUserTouch) {
        final boolean canReceiveKeys = isVisibleRequestedOrAdding()
                && (mViewVisibility == View.VISIBLE) && !mRemoveOnExit
                && ((mAttrs.flags & WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE) == 0)
                && (mActivityRecord == null || mActivityRecord.windowsAreFocusable(fromUserTouch))
                && canReceiveTouchInput();
        if (!canReceiveKeys) {
            return false;
        }
        // Do not allow untrusted virtual display to receive keys unless user intentionally
        // touches the display.
        return fromUserTouch || getDisplayContent().isOnTop()
                || getDisplayContent().isTrusted();
    }
```

三个高频结论：

1. **`FLAG_NOT_FOCUSABLE` 的窗口为什么拿不到按键**：行 3297 是硬性 `== 0` 判断，置了该 flag `canReceiveKeys()` 恒为 false；它与「可见」「能收触摸」完全解耦——这就是水印、HUD、录屏条「看得见、点得着、吃不到键」的实现方式。
2. **副屏为什么收不到按键**：最后一行要求 `fromUserTouch || isOnTop() || isTrusted()`，副屏通常既不是 top 也不是 trusted。`fromUserTouch=true` 是合法例外，`receiveFocusFromTapOutside()`（行 6304-6306）正是 `canReceiveKeys(true)`；而 `windowsAreFocusable`（行 3298）为 false 时（paused、转场中）整个 Activity 的子窗口都不参与竞争。

### 2.3 源码点 2：`focusable` 的真实来源带多屏开关

```java
// frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java 行 261-272
        int flags = w.mAttrs.flags;
        if (w.mAttrs.isModal()) {
            flags = flags | FLAG_NOT_TOUCH_MODAL;
        }
        inputWindowHandle.setLayoutParamsFlags(flags);
        inputWindowHandle.setInputConfigMasked(
                InputConfigAdapter.getInputConfigFromWindowParams(
                        w.mAttrs.type, flags, w.mAttrs.inputFeatures),
                InputConfigAdapter.getMask());

        final boolean focusable = w.canReceiveKeys()
                && (mService.mPerDisplayFocusEnabled || mDisplayContent.isOnTop());
        inputWindowHandle.setFocusable(focusable);
```

`populateInputWindowHandle`（行 241-322）把 `WindowState` 翻译成 native 能读的 `InputWindowInfo`，行 269-271 决定 `NOT_FOCUSABLE` 这一位：

- **`canReceiveKeys()` 再判一次**：保证下发的 `focusable` 与 WMS 内部认知一致。
- **`mPerDisplayFocusEnabled` 是全局闸门**：本基线 `config_perDisplayFocusEnabled` 默认 **false**（`frameworks/base/core/res/res/values/config.xml` 行 2339），字段在 `WindowManagerService` 行 728 声明、行 1241-1242 从资源读取。含义是**只有顶层显示区的窗口才 focusable**，副屏一律下发 `NOT_FOCUSABLE`。
- **`setFocusable` 是位操作**：`InputWindowHandleWrapper.setFocusable`（行 157-163）只是把 `InputConfig.NOT_FOCUSABLE` 取反写回，`isFocusable`（行 72-74）读同一位。任何在 native 改 focusable 的方案，下一帧就会被覆盖。

### 2.4 源码点 3：WMS 侧只做一次事务提交

```java
// frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java 行 398-467 节选
    private void updateInputFocusRequest(InputConsumerImpl recentsAnimationInputConsumer) {
        final WindowState focus = mDisplayContent.mCurrentFocus;
        // ... recents 动画输入消费者特例与 focusToken 为 null 的处理，此处省略
        final IBinder focusToken = focus != null ? focus.mInputChannelToken : null;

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
        EventLog.writeEvent(LOGTAG_INPUT_FOCUS, "Focus request " + windowName,
                "reason=UpdateInputWindows");
    }
```

四条结论：

1. **焦点来源唯一**：只读 `mDisplayContent.mCurrentFocus`（行 399）。想改焦点，改上游比改这里可靠。
2. **两道否决**：`hasSurface()` 为 false（首帧未出）或 `isFocusable()` 为 false（下发了 `NOT_FOCUSABLE`）都会把焦点清成 null，用户感知是「点了没反应一下」；`focusToken` 为 null 时还会主动 `removeCurrentInputFocus`，避免按键进旧窗口。
3. **去重**：`focusToken == mInputFocus` 直接 return，所以 `EventLog` 62001 不会每帧刷。
4. **落地方式**：`mInputTransaction.setFocusedWindow`（行 464）是 SurfaceControl 事务，不是旧版 `InputDispatcher.setInputWindows` 全量列表；事务 apply 前 native 拿不到，所以「`dumpsys window` 已变、按键还发旧窗口」是正常瞬态。

`LOGTAG_INPUT_FOCUS = 62001` 在 `WindowManagerService.java` 行 416，是排查焦点最省事的抓手。

### 2.5 源码点 4：native 的最终裁决

```cpp
// frameworks/native/services/inputflinger/dispatcher/FocusResolver.cpp 行 144-178
FocusResolver::Focusability FocusResolver::isTokenFocusable(
        const sp<IBinder>& token, const std::vector<sp<WindowInfoHandle>>& windows) {
    bool allWindowsAreFocusable = true;
    bool visibleWindowFound = false;
    bool windowFound = false;
    for (const sp<WindowInfoHandle>& window : windows) {
        if (window->getToken() != token) {
            continue;
        }
        windowFound = true;
        if (!window->getInfo()->inputConfig.test(gui::WindowInfo::InputConfig::NOT_VISIBLE)) {
            // Check if at least a single window is visible.
            visibleWindowFound = true;
        }
        if (window->getInfo()->inputConfig.test(gui::WindowInfo::InputConfig::NOT_FOCUSABLE)) {
            // Check if all windows with the window token are focusable.
            allWindowsAreFocusable = false;
            break;
        }
    }

    if (!windowFound) {
        return Focusability::NO_WINDOW;
    }
    if (!allWindowsAreFocusable) {
        return Focusability::NOT_FOCUSABLE;
    }
    if (!visibleWindowFound) {
        return Focusability::NOT_VISIBLE;
    }
    return Focusability::OK;
}
```

三种失败原因（`FocusResolver.h` 行 75-81 的枚举）各自对应一类事故：

| 返回 | 含义 | 典型原因 |
|---|---|---|
| `NO_WINDOW` | 这份窗口列表里根本没有该 token | WMS 还没下发、窗口刚删、displayId 传错 |
| `NOT_FOCUSABLE` | 该 token 下有一个窗口带 `NOT_FOCUSABLE` | 应用设了 `FLAG_NOT_FOCUSABLE`，或多窗口共享 token |
| `NOT_VISIBLE` | 该 token 下没有任何窗口可见 | 窗口在后台、`setVisible(false)`、缩放到 0 |

`setFocusedWindow`（行 92-142）还有一处关键行为：**即使请求窗口不可获焦，也会把焦点清成 null 并记下这条 `FocusRequest`**，等窗口变可见后自动补上。注释原文是「remove focus from the current window so that input events can go into a pending queue」——这就是「窗口刚 add 时按键短暂丢失」的另一半原因。

### 2.6 源码点 5：按键投递只用焦点句柄，不碰触摸

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 1915-2004 节选
InputEventInjectionResult InputDispatcher::findFocusedWindowTargetsLocked(
        nsecs_t currentTime, const EventEntry& entry, std::vector<InputTarget>& inputTargets,
        nsecs_t* nextWakeupTime) {
    int32_t displayId = getTargetDisplayId(entry);
    sp<WindowInfoHandle> focusedWindowHandle = getFocusedWindowHandleLocked(displayId);
    std::shared_ptr<InputApplicationHandle> focusedApplicationHandle =
            getValueByKey(mFocusedApplicationHandlesByDisplay, displayId);

    if (focusedWindowHandle == nullptr && focusedApplicationHandle == nullptr) {
        ALOGI("Dropping %s event because there is no focused window or focused application in "
              "display %" PRId32 ".", ftl::enum_string(entry.type).c_str(), displayId);
        return InputEventInjectionResult::FAILED;
    }
    // ... 有 app 无窗口时启动 noFocusedWindow 计时器；注入事件的 targetUid 校验，此处省略

    resetNoFocusedWindowTimeoutLocked();

    if (focusedWindowHandle->getInfo()->inputConfig.test(
                WindowInfo::InputConfig::PAUSE_DISPATCHING)) {
        ALOGI("Waiting because %s is paused", focusedWindowHandle->getName().c_str());
        return InputEventInjectionResult::PENDING;
    }

    if (entry.type == EventEntry::Type::KEY) {
        if (shouldWaitToSendKeyLocked(currentTime, focusedWindowHandle->getName().c_str())) {
            *nextWakeupTime = *mKeyIsWaitingForEventsTimeout;
            return InputEventInjectionResult::PENDING;
        }
    }

    addWindowTargetLocked(focusedWindowHandle,
                          InputTarget::FLAG_FOREGROUND | InputTarget::FLAG_DISPATCH_AS_IS,
                          BitSet32(0), inputTargets);
    return InputEventInjectionResult::SUCCEEDED;
}
```

四个分支：

- **`getFocusedWindowHandleLocked`（行 4605-4608）** 只是 `mFocusResolver.getFocusedWindowToken(displayId)` 加一次窗口表查找，native 没有自己的焦点缓存。
- **两个都为空才丢事件**（行 1928-1934）：有 app 无窗口会进入「等待窗口」计时，最终触发 `%s does not have a focused window` 的 ANR。
- **`PAUSE_DISPATCHING` 返回 `PENDING`**：窗口被 pause 时不投递也不报错，事件一直排队，用户感知是「按键没反应，但也不弹 ANR」。
- **按键必须等前面事件处理完**（行 1988-1998）：`shouldWaitToSendKeyLocked` 最多等 `KEY_WAITING_FOR_EVENTS_TIMEOUT`（行 106，500ms），超时强行发出并打 `Dispatching key to ... even though there are other unprocessed events`。

### 2.7 点击一个窗口时焦点到底怎么转移

**触摸本身不改按键焦点**，它只先命中触摸目标；真正的焦点转移是「点击焦点外窗口」触发的策略回调：

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 8621-8646
    private void onPointerDownOutsideFocusLocked(IBinder touchedToken) {
        InputTarget t = getInputTargetFromToken(touchedToken);
        if (t == null || !t.receiveFocusFromTapOutside()) {
            // If the window that received the input event cannot receive keys, don't move the
            // display it's on to the top since that window won't be able to get focus anyway.
            return;
        }
        // ... recents 动画目标窗口特例，此处省略

        if (mFocusedInputTarget != t && mFocusedInputTarget != null) {
            mFocusedInputTarget.handleTapOutsideFocusOutsideSelf();
        }
        t.handleTapOutsideFocusInsideSelf();
    }
```

完整链路（每一跳都已核实）：

1. `InputDispatcher::dispatchPointerDownOutsideFocus`（行 3239，调用点行 3141）在 ACTION_DOWN 时比较焦点 token，不同才回调策略；
2. → JNI `NativeInputManager::onPointerDownOutsideFocus`（`com_android_server_input_InputManagerService.cpp` 行 1381）→ `InputManagerCallback.onPointerDownOutsideFocus`（行 225-228）发消息；
3. → `WindowManagerService.onPointerDownOutsideFocusLocked`（行 8621）→ `WindowState.handleTapOutsideFocusInsideSelf`（行 6315-6325）：非顶层显示区先 `positionChildAt(POSITION_TOP)`，再 `handleTaskFocusChange`；
4. → `handleTaskFocusChange` 末尾 `mAtmService.setFocusedTask(task.mTaskId, touchedActivity)`（行 8667）→ ATMS `setFocusedTask`（行 2012）；
5. → `ActivityRecord` 触达 `mWmService.updateFocusedWindowLocked(...)`（行 4187 / 4395 / 5279）→ `DisplayContent.updateFocusedWindowLocked`（行 3628）赋值 `mCurrentFocus`（行 3660）；
6. → `InputMonitor.setInputFocusLw`（行 358）→ `updateInputWindowsLw`（行 324）→ `updateInputFocusRequest`（行 398）→ `requestFocus`（行 464）→ 事务 apply → native `setInputWindows`（行 4694）→ `FocusResolver.setInputWindows`（行 4773）→ `isTokenFocusable` 复核。

第 3 步的 `receiveFocusFromTapOutside()` 就是 `canReceiveKeys(true)`（行 6304-6306）。所以「点一个 `FLAG_NOT_FOCUSABLE` 的悬浮窗，焦点不会变」——不是 bug，是策略层主动放弃。

### 2.8 多显示区各自有焦点

```mermaid
sequenceDiagram
    participant KEY as 按键设备
    participant ID as InputDispatcher
    participant FR as FocusResolver
    participant IM as InputMonitor
    participant WMS as WindowManagerService

    KEY->>ID: KeyEvent 携带 displayId
    ID->>FR: getFocusedWindowToken displayId
    FR-->>ID: 该屏自己的 token
    WMS->>IM: setInputFocusLw 每屏独立调用
    IM->>ID: setFocusedWindow 带 displayId
    ID->>FR: setInputWindows displayId
    FR->>FR: mFocusedWindowTokenByDisplay 按屏存放
```

native 是真正的 per-display：`mFocusedWindowTokenByDisplay`、`mFocusedApplicationHandlesByDisplay`（行 4859 / 4874-4887）都是 map。但 WMS 侧有一道全局闸门：`mPerDisplayFocusEnabled`（行 728）来自 `config_perDisplayFocusEnabled`（行 1241-1242，本基线 **false**）；为 false 时 `InputMonitor` 行 270 只放行顶层显示区的窗口，`DisplayContent.findFocusedWindowIfNeeded`（行 3598-3600）同样直接返回 null。

所以车机「双屏各自有焦点」的正确做法是：**overlay 该 bool 为 true，再让每块屏的顶层窗口自己竞争**。只改 native 无效，因为下发的 `focusable` 位已经是 0。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 让窗口成为焦点候选 | `canReceiveKeys` 行 3293-3308 | 清 `FLAG_NOT_FOCUSABLE` + 可见 |
| 多屏各自焦点 | 行 2339 + 行 270 | 需改 resource overlay |
| 拒绝不可见/不可获焦 token | `isTokenFocusable` 行 144-178 | native 强校验 |
| 焦点可追溯 | `LOGTAG_INPUT_FOCUS` 行 416、`FocusResolver::dump` 行 205-217 | 62001 与 dumpsys 双向可查 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 纯 API 保证「永远持有焦点」 | 焦点是「自顶向下第一个可收键窗口」 | `findFocusedWindowIfNeeded` 行 3598-3600 |
| 让 `FLAG_NOT_FOCUSABLE` 的窗口收按键 | 行 3297 硬性排除 | 同左 |
| 改焦点不改触摸 | 触摸走 `findTouchedWindowTargetsLocked`，与焦点无关 | `InputDispatcher.cpp` 行 2036 起 |
| 只改 WMS 就必然生效 | native 二次校验 | `isTokenFocusable` 行 144-178 |

### 3.3 为什么边界画在这里

焦点本质是**安全边界**：谁能收按键，谁就能触发支付、确认、解锁。AOSP 因此做成「WMS 提名 + native 复核」的双人签字，并刻意不提供「应用声明优先级」的接口：类型系统与 Activity 栈负责「谁更重要」，flag 负责「谁愿意要」，应用无法单方面绕过。车机要「永远焦点」只能做系统侧策略，且必须同时处理两层。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：在哪一层强制

| 方案 | 做法 | 生效点 | 风险 | 结论 |
|---|---|---|---|---|
| A 改 WMS 候选 | 在 `updateFocusedWindowLocked` 里替换 `newFocus` | 行 3629-3630 | 中，绕过自顶向下排序 | **推荐** |
| B native 放行 | 在 `isTokenFocusable` 对白名单返回 `OK` | 行 144 | 高，可能让不可见窗口吃键 | 仅兜底 |
| C 改 `requestFocus` | 在 `InputMonitor` 里换 token | 行 464 | 高，`mCurrentFocus` 与 native 分叉 | 不推荐 |
| D 应用侧 flag | 清 `FLAG_NOT_FOCUSABLE`、提层 | 行 3297 | 低，但不可控 | 基础要求 |

选 **D + A 为主，B 只做受控兜底**。C 明确不做：`mCurrentFocus` 与 `mInputFocus` 一旦分叉，`dumpsys window` 会骗人。

### 4.2 方案对比二：白名单匹配维度

| 维度 | 精度 | 稳定性 | 风险 |
|---|---|---|---|
| 包名 | 中 | 高 | 同包多窗口会误伤（主界面 + 弹窗） |
| 窗口 title | 高 | 中（改名即失效） | 需与 App 约定 |
| 包名 + title | 最高 | 中 | 推荐用于安全件 |

### 4.3 选定架构

```mermaid
graph TD
    PROP[persist.sys.ims.demo.focus_mode] --> LOCK[ImsDemoFocusLock]
    PROP2[focus_pkg 与 focus_title] --> LOCK
    LOCK --> FORCE[DisplayContent 替换 newFocus]
    FORCE --> CUR[mCurrentFocus 正常更新]
    CUR --> IM[InputMonitor 原生下发链路不变]
    IM --> NAT[native FocusResolver 正常复核]
    LOCK --> LOG[焦点变化打点]
    NAT --> OBS[findFocusedWindowTargetsLocked 只读日志]
```

核心思想：**只改「提名」不改「下发」**，这样 `mCurrentFocus`、`mInputFocus`、`FocusResolver` 三者始终一致，三份视图可互相印证。

### 4.4 影响面分析

| 影响面 | 变化 | 风险 | 缓解 |
|---|---|---|---|
| 焦点排序 | 白名单窗口优先于更上层窗口 | 中，可能抢走 IME / 弹窗 | 白名单仅限安全件；强制期间不弹输入框 |
| 触摸 | 完全不变 | 无 | 不碰 `findTouchedWindowAtLocked` |
| native | 仅日志；mode 3 才改判定 | 高（mode 3） | mode 3 默认关闭且需非空 title |
| 多屏 | 按 `DisplayContent` 逐个生效 | 低 | 每屏独立判断 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.ims.demo.focus_mode` | 0 | 0 关闭；1 仅打点；2 WMS 强制候选；3 WMS 强制 + native 放行 |
| `persist.sys.ims.demo.focus_pkg` | 空 | 目标包名，逗号分隔 |
| `persist.sys.ims.demo.focus_title` | 空 | 目标窗口 title，逗号分隔；为空表示不限制 |
| `persist.sys.ims.demo.focus_native_log` | 0 | 1 打开 native 侧按键目标只读日志 |
| `persist.sys.ims.demo.focus_keep_ms` | 0 | 大于 0 时强制仅在首次锁定后的这段时间内生效 |

### 5.2 新增 `ImsDemoFocusLock.java`（可编译）

放在 `frameworks/base/services/core/java/com/android/server/wm/ImsDemoFocusLock.java`，与 `InputMonitor` 同包。

```java
package com.android.server.wm;

import android.os.SystemClock;
import android.os.SystemProperties;
import android.util.ArraySet;
import android.util.Slog;

/** IMS Demo 04：车机按键焦点锁定。只影响 WMS 提名的候选窗口，不改触摸命中，默认关闭。 */
final class ImsDemoFocusLock {
    private static final String TAG = "ImsDemoFocusLock";
    private static final String PROP_MODE = "persist.sys.ims.demo.focus_mode";
    private static final String PROP_PKG = "persist.sys.ims.demo.focus_pkg";
    private static final String PROP_TITLE = "persist.sys.ims.demo.focus_title";
    private static final String PROP_KEEP_MS = "persist.sys.ims.demo.focus_keep_ms";

    private final ArraySet<String> mPkgs = new ArraySet<>();
    private final ArraySet<String> mTitles = new ArraySet<>();
    private String mRawPkg;
    private String mRawTitle;
    private long mLockedAt;

    int mode() {
        return SystemProperties.getInt(PROP_MODE, 0);
    }

    private static void parse(ArraySet<String> out, String raw) {
        out.clear();
        for (String s : raw.split(",")) {
            final String t = s.trim();
            if (!t.isEmpty()) {
                out.add(t);
            }
        }
    }

    private void refresh() {
        final String pkg = SystemProperties.get(PROP_PKG, "");
        if (!pkg.equals(mRawPkg)) {
            mRawPkg = pkg;
            parse(mPkgs, pkg);
        }
        final String title = SystemProperties.get(PROP_TITLE, "");
        if (!title.equals(mRawTitle)) {
            mRawTitle = title;
            parse(mTitles, title);
        }
    }

    private boolean inWhitelist(WindowState w) {
        if (w == null || w.getAttrs() == null || !mPkgs.contains(w.getOwningPackage())) {
            return false;
        }
        if (mTitles.isEmpty()) {
            return true;
        }
        final CharSequence title = w.getAttrs().getTitle();
        return title != null && mTitles.contains(title.toString());
    }

    /** mode 大于等于 2 时返回强制窗口；返回 null 表示交回原生。 */
    WindowState forcedWindow(DisplayContent dc) {
        if (mode() < 2 || mPkgs.isEmpty()) {
            return null;
        }
        refresh();
        final long keepMs = SystemProperties.getLong(PROP_KEEP_MS, 0L);
        if (keepMs > 0 && mLockedAt != 0
                && SystemClock.uptimeMillis() - mLockedAt > keepMs) {
            return null;
        }
        final WindowState[] out = new WindowState[1];
        // WindowContainer.forAllWindows(Consumer, boolean) 行 1629
        dc.forAllWindows(w -> {
            if (out[0] == null && inWhitelist(w) && w.canReceiveKeys()
                    && w.mInputWindowHandle != null && w.mInputWindowHandle.isFocusable()) {
                out[0] = w;
            }
        }, true /* traverseTopToBottom */);
        if (out[0] == null) {
            return null;
        }
        if (mLockedAt == 0) {
            mLockedAt = SystemClock.uptimeMillis();
        }
        Slog.i(TAG, "force key focus to " + out[0].getName());
        return out[0];
    }

    void logFocusChange(WindowState newWindow) {
        if (mode() != 0) {
            Slog.i(TAG, "keyFocusChange win="
                    + (newWindow != null ? newWindow.getName() : "null"));
        }
    }
}
```

两个设计取舍：**用 `canReceiveKeys()` 而不是自己拼条件**（与 `WindowState` 行 3293-3308 保持单一事实来源）；**再查一次 `mInputWindowHandle.isFocusable()`**（这个位才是下发给 native 的真实值，`InputWindowHandleWrapper` 行 72-74）。策略对象不持有 `WindowManagerService`，避免在 `mGlobalLock` 之外再引入一把锁。

### 5.3 补丁一：WMS 持有策略对象

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
@@ 行 726-730 字段区 @@
     boolean mPerDisplayFocusEnabled;
+    // IMS Demo 04：按键焦点策略对象，默认关闭（persist.sys.ims.demo.focus_mode）
+    final ImsDemoFocusLock mFocusLock = new ImsDemoFocusLock();
```

### 5.4 补丁二：替换候选窗口

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java
@@ 行 3628-3632 updateFocusedWindowLocked 开头 @@
     boolean updateFocusedWindowLocked(int mode, boolean updateInputWindows,
             int topFocusedDisplayId) {
         WindowState newFocus = findFocusedWindowIfNeeded(topFocusedDisplayId);
+        // IMS Demo 04：白名单窗口优先。只改候选，不改下发链路。
+        // native 仍会经 FocusResolver.isTokenFocusable 复核，不可获焦则自动回落。
+        final WindowState forced = mWmService.mFocusLock.forcedWindow(this);
+        if (forced != null) {
+            newFocus = forced;
+        }
         if (mCurrentFocus == newFocus) {
             return false;
         }
```

放在 `findFocusedWindowIfNeeded` 之后、相等判断之前：复用原生「每屏一次」的调用频率，也不影响 IME 重算分支（IME 变化会再次调用 `findFocusedWindowIfNeeded` 覆盖 `newFocus`，我们的替换在下一次焦点更新时重新生效）。

### 5.5 补丁三：焦点变化打点

```diff
@@ 行 358-362 setInputFocusLw 开头 @@
     void setInputFocusLw(WindowState newWindow, boolean updateInputWindows) {
+        // IMS Demo 04：仅打点，不改变行为。
+        mService.mFocusLock.logFocusChange(newWindow);
         ProtoLog.v(WM_DEBUG_FOCUS_LIGHT, "Input focus has changed to %s display=%d",
                 newWindow, mDisplayId);
```

### 5.6 补丁四：native 只读观测与可选放行

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
@@ 行 1921-1928 findFocusedWindowTargetsLocked @@
     sp<WindowInfoHandle> focusedWindowHandle = getFocusedWindowHandleLocked(displayId);
+    // IMS Demo 04：只读对比日志，核对 WMS 写入是否被 native 接受
+    if (property_get_bool("persist.sys.ims.demo.focus_native_log", 0)) {
+        ALOGI("imsDemo keyTarget type=%d focused=%s",
+              ftl::enum_string(entry.type).c_str(),
+              focusedWindowHandle != nullptr ? focusedWindowHandle->getName().c_str() : "null");
+    }
     std::shared_ptr<InputApplicationHandle> focusedApplicationHandle =
             getValueByKey(mFocusedApplicationHandlesByDisplay, displayId);
```

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/FocusResolver.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/FocusResolver.cpp
@@ 文件头 include 区 @@
+#include <cutils/properties.h>
@@ 行 144-150 isTokenFocusable 循环开头 @@
     for (const sp<WindowInfoHandle>& window : windows) {
         if (window->getToken() != token) {
             continue;
         }
+        // IMS Demo 04：mode 为 3 才放行，且 title 白名单非空
+        const char* title = property_get("persist.sys.ims.demo.focus_title", "");
+        if (property_get_int32("persist.sys.ims.demo.focus_mode", 0) >= 3 &&
+            title[0] != '\0' && window->getName().find(title) != std::string::npos) {
+            ALOGW("imsDemo bypass focusability check for %s", window->getName().c_str());
+            return Focusability::OK;
+        }
         windowFound = true;
```

mode 3 的风险必须写清楚：**它把 native 的安全校验对指定窗口关掉了**，窗口不可见也可能吃键，表现为「按键进了后台窗口」。因此默认 0，只在「厂商大改了 WMS、无法安全插入 5.4」时临时启用，并单独签字。

---

## 六、集成与编译

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品名>-userdebug
m services -j16            # ImsDemoFocusLock + DisplayContent + InputMonitor + WMS
m libinputflinger -j16     # 仅日志；mode 3 才动判定

adb root && adb remount
adb push out/target/product/<产品>/system/framework/services.jar /system/framework/
adb shell rm -rf /system/framework/oat/arm64/services.*
adb shell rm -rf /system/framework/arm64/services.art
adb push out/target/product/<产品>/system/lib64/libinputflinger.so /system/lib64/
adb shell stop && adb shell start
```

厂商适配点：

- 本基线 `InputMonitor` 在 `frameworks/base/services/core/java/com/android/server/wm/`，若车厂把输入监控搬到 vendor 目录，需同步平移 5.2 与 5.4；
- SELinux：`system_server` 写 `persist.sys.ims.demo.focus_*` 需 `property_service` 授权，自定义域要补 `sepolicy`；若车厂已有「导航中禁止焦点切换」，mode 2 应作兜底而非叠加。

---

## 七、验证方法

### 7.1 先看原生焦点，再开策略

```bash
# 1) 基线：mode 0 时焦点应随点击自由切换
adb shell setprop persist.sys.ims.demo.focus_mode 0
adb shell dumpsys window | grep -E "mCurrentFocus|mFocusedApp"
adb shell dumpsys input | grep -A3 -i "FocusedWindows"

# 2) 只打点：EventLog 62001 与 Slog 应逐条对应
adb shell setprop persist.sys.ims.demo.focus_mode 1
adb logcat -s ImsDemoFocusLock
adb logcat -b events | grep 62001

# 3) WMS 强制
adb shell setprop persist.sys.ims.demo.focus_mode 2
adb shell setprop persist.sys.ims.demo.focus_pkg com.example.car.Media
adb shell setprop persist.sys.ims.demo.focus_title "MediaMain"
adb logcat -s ImsDemoFocusLock | grep "force key focus"
```

### 7.2 交叉验证三份视图与触摸分离

```bash
adb shell dumpsys window | grep mCurrentFocus                    # WMS 视角
adb shell dumpsys input | grep -A4 -i "FocusedWindows"           # native 视角
adb shell dumpsys input | grep -A4 -i "FocusRequests"            # native 的拒绝原因
adb shell setprop persist.sys.ims.demo.focus_native_log 1
adb logcat -s InputDispatcher | grep "imsDemo keyTarget"         # 实际投递
adb shell input tap 960 300            # 点一个非白名单窗口
adb shell input keyevent 85            # AKEYCODE_MEDIA_PLAY_PAUSE
adb shell dumpsys input | grep -A6 -i "TouchStatesByDisplay"
```

三份视图必须指向同一窗口名；若 `dumpsys window` 已变而 `dumpsys input` 没变，说明事务未 apply 或 native 拒绝（看 `FocusRequests` 的 `result=`）。同时 `keyTarget` 应仍是白名单窗口、触摸状态挂在被点的窗口上，这就是 F6 的证据。

### 7.3 数据口径

| 指标 | 采集方式 | 判定 |
|---|---|---|
| F1 | `dumpsys input` 的 `FocusedWindows` 窗口名 | 与 `focus_title` 完全一致 |
| F2 | 目标 App 内打点 / `logcat` 收到 `KeyEvent` | 每次按键都有 |
| F4 | 非白名单 App 焦点切换日志 | 无异常 `force key focus` |
| F8 | 关闭属性后重复 7.1 第 1 步 | 与基线完全一致 |

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 没有 `force key focus` 日志 | 属性未生效 / 包名为空 / mode 小于 2 | `getprop` 三个属性 | 补齐 `focus_pkg`，确认 mode ≥ 2 |
| 有日志但焦点没变 | 窗口 `canReceiveKeys` 为 false | 看 title 是否匹配、窗口是否可见 | 清 `FLAG_NOT_FOCUSABLE` |
| 焦点变了但按键不到 App | native 拒绝：`NOT_VISIBLE` / `NOT_FOCUSABLE` | `FocusRequests` 的 `result=` | 检查可见性与 `isFocusable()` |
| 副屏强制无效 | `config_perDisplayFocusEnabled` 为 false | `dumpsys window` 看 per-display 字段 | overlay 该 bool 并重启 |
| 强制后输入法消失 | 白名单窗口可获焦且层级高于 IME | `dumpsys window` 看层号 | 用 `focus_keep_ms` 自限时 |
| 触摸进了错误窗口 | 误改了 native 命中 | 对比 `keyTarget` 与 `TouchStatesByDisplay` | 回退 mode 3，只留 WMS 补丁 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 抢走系统弹窗焦点 | 高 | 白名单压过权限/ANR 弹窗 | 弹窗出现时临时降 mode |
| IME 异常 | 中 | 强制期间输入框不可用 | `focus_keep_ms` + 监控输入法状态 |
| native 放行副作用 | 高 | mode 3 关掉安全校验 | 默认关闭，title 必须非空 |
| 双策略冲突 | 中 | 与车厂既有焦点锁叠加 | 单设备只启用一套，启动打印生效策略 |
| 版本漂移 | 中 | 升级后方法签名变化 | 补丁夹在方法首尾，减少上下文依赖 |

回退：

```bash
adb shell setprop persist.sys.ims.demo.focus_mode 0
adb shell setprop persist.sys.ims.demo.focus_native_log 0
adb shell setprop persist.sys.ims.demo.focus_pkg ""
adb shell setprop persist.sys.ims.demo.focus_title ""
adb shell dumpsys window | grep mCurrentFocus     # 焦点应随点击自由切换
adb push <原版>/services.jar /system/framework/ && adb reboot
```

硬要求：mode 为 0 时 `forcedWindow` 第一行返回 null，`logFocusChange` 第一行 return，**不产生任何遍历、日志与行为变化**。

---

## 十、延伸问答

### Q1：`mCurrentFocus` 变了，为什么按键还发给旧窗口？

**考点**：事务异步与 native 复核。

**答案**：
- `updateFocusedWindowLocked`（行 3628）先改 `mCurrentFocus`（行 3660），随后 `requestFocus`（行 464）写的只是 `mInputTransaction`，要等 SurfaceControl 事务 apply 才到 native。
- native 收到 `setInputWindows`（行 4694）后才 `mFocusResolver.setInputWindows`（行 4773）更新 `mFocusedWindowTokenByDisplay`，所以毫秒级不一致正常；持续不一致则是 native 拒绝，查 `FocusRequests` 的 `result=`。
- **加分项**：`updateInputFocusRequest` 行 447-453 在 `hasSurface()` 为 false 时直接把 `mInputFocus` 置 null，让「窗口刚 add 时按键丢失」成为确定性行为。

### Q2：车机双屏，怎么让两块屏各自有焦点？

**考点**：per-display focus 的两个开关。

**答案**：
- WMS 侧：`mPerDisplayFocusEnabled`（行 728）来自 `config_perDisplayFocusEnabled`（行 2339，本基线 false）；为 false 时 `InputMonitor` 行 270 只让顶层显示区的窗口 focusable。
- native 侧本来就是 per-display：`mFocusedWindowTokenByDisplay`、`mFocusedApplicationHandlesByDisplay`（行 4859 / 4884）都按 displayId 存。
- 正确做法：overlay 该 bool 为 true，并确认副屏 `isTrusted()`，否则 `canReceiveKeys` 最后一行（行 3303-3305）仍否决；`canReceiveKeys(true)`（行 6304）是绕过 `isOnTop` 的合法通道，所以「点一下副屏就能收键」常常可用。

### Q3：想让某个窗口「永远持有焦点」，最大的风险是什么？

**考点**：焦点即安全边界。

**答案**：
- 风险一：**盖住安全弹窗**，权限弹窗、ANR 弹窗、锁屏都拿不到按键；风险二：**输入法失效**，IME 层 13，强制窗口层级不当会让输入框无法输入。
- 风险三：**WMS 与 native 分叉**，只改 `requestFocus` 会让 `dumpsys` 骗人。正确姿势是只替换候选（5.4）、保留 native 复核、加 `focus_keep_ms`、白名单用双条件。
- **加分项**：`FocusResolver.setFocusedWindow`（行 92-142）在请求不可获焦时会清空当前焦点并挂起 `FocusRequest`，锁焦期间窗口重建会出现一次真空期，验收必须覆盖。

### Q4：怎么证明「焦点」和「触摸目标」是两个独立概念？

**考点**：是否读过两条判定函数。

**答案**：
- 按键：`findFocusedWindowTargetsLocked`（行 1915-2008）只查 `getFocusedWindowHandleLocked`（行 4605-4608）；触摸：`findTouchedWindowTargetsLocked`（行 2036 起）按坐标调用 `findTouchedWindowAtLocked`，依据 frame、touchableRegion、layer。
- 两者共用同一份窗口列表（`setInputWindows` 下发），但没有任何交叉引用。
- 实测：开 `focus_native_log`，先 `input tap` 到窗口 A，再 `input keyevent`，`keyTarget` 与 `TouchStatesByDisplay` 会指向不同窗口。
- **加分项**：`dispatchPointerDownOutsideFocus`（行 3239）只负责「点击后把焦点迁过去」，它本身不改触摸目标——触摸目标在这个 DOWN 事件里已经确定了。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
