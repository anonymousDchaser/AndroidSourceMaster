# 焦点与窗口目标选择 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/05_focus_target/焦点与窗口目标选择.md`](../05_focus_target/焦点与窗口目标选择.md)（原理、面试答案、模块关系都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：读过 [`04_input_dispatcher陪读.md`](04_input_dispatcher陪读.md)，知道 `dispatchOnce` 如何取出 `mPendingEvent`；知道 `InputWindowInfo` 描述一个窗口「能不能收、收在哪」；知道 `InputTarget` 是「这一颗事件发给谁」的载体。不要求先读懂 `FocusResolver`。
> **预计时长**：3 小时（Stage 1-2 各 25 分钟，Stage 3-4 各 35 分钟，Stage 5 约 40 分钟，Stage 6 约 35 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。全部行号由 `ssh aosp-host "grep -n / sed -n"` 在本基线实测；与专题不一致处集中在文末「卡点清单」。

**一句话先记住**：**按键焦点是一个 token（WMS 提名、native `FocusResolver` 裁决），触摸焦点是一次手势的 `TouchState`（native 独占决定）；两者共用同一张 per-display 的 Z 序窗口表，但按键完全不看坐标，触摸完全不看 token 焦点。**

**关键行号速查表**：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| 按键/触摸分叉 | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` | 1680 / 1698 / 1707-1713 |
| 按键选目标 | 同上 | 1915 / 1921 / 1944-1965 |
| 触摸选目标 | 同上 | 2036 / 2057-2059 / 2086 / 2119-2127 |
| 单点能否接收触摸 | 同上 | 475-493 |
| 前端优先命中 | 同上 | 1107-1134 |
| 窗口信息更新（生产路径） | 同上 | 590 / 6364 / 6382 / 6386 |
| 窗口信息更新（旧入口） | 同上 | 4694-4706 / 4700 / 4704 |
| Z 序表写入 / 焦点复核 | 同上 | 4763 / 4773 / 4775 |
| 焦点变更副作用 | 同上 | 6280-6293（CANCEL 在 6286） |
| 焦点 token 查询 | `.../dispatcher/FocusResolver.cpp` | 41 / 57 / 92 / 141 / 175 |
| 焦点容器 | `.../dispatcher/FocusResolver.h` | 75 / 102 / 106 |
| 触摸容器 | `.../dispatcher/InputDispatcher.h` | 369 / 382 / 400 / 414 |
| `TouchState` / `TouchedWindow` | `.../dispatcher/TouchState.h`、`TouchedWindow.h` | 31-43 / 29-32 |
| 事件账本 | `.../dispatcher/InputState.cpp` | 31 / 45 / 95 / 272 |
| 写入端 | `frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java` | 319 / 324 / 358 / 644-651 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant IMON as InputMonitor
    participant SF as SurfaceFlinger
    participant DISP as InputDispatcher
    participant FR as FocusResolver
    participant EV as 事件源 reader 下游
    participant TS as TouchState
    participant INS as InputState
    IMON->>SF: setInputWindowInfoIfNeeded 写事务 applyChangesToSurface 行 650
    SF->>DISP: onWindowInfosChanged 行 6364
    DISP->>DISP: setInputWindowsLocked 行 6382
    DISP->>DISP: updateWindowHandlesForDisplayLocked 替换 Z 序 行 4763
    DISP->>FR: setInputWindows 焦点复核 行 4773
    DISP->>DISP: 焦点变更副作用 行 4775
    EV->>DISP: 事件进入 dispatchMotionLocked 行 1680
    alt source 属于 POINTER
        DISP->>DISP: findTouchedWindowTargetsLocked 行 2036
        DISP->>TS: 拷贝 tempTouchState 推演 行 2057-2059
        TS-->>DISP: 返回命中窗口
    else 非 POINTER 按键
        DISP->>DISP: findFocusedWindowTargetsLocked 行 1915
        DISP->>FR: getFocusedWindowToken 行 41
        FR-->>DISP: 返回 token 并反查 handle 行 4605-4608
    end
    DISP->>DISP: dispatchEventLocked 准备发布
    alt 焦点离开旧窗口
        DISP->>INS: trackKey 行 45 与 trackMotion 行 95 记账
        DISP->>INS: synthesizeCancelationEvents 行 272
        INS-->>DISP: 返回 CANCEL 事件
        DISP->>DISP: CANCEL_NON_POINTER_EVENTS 行 6284-6286
    end
```
**看图要点**：窗口信息由 `InputMonitor` 写 Surface 事务经 SurfaceFlinger 到达 dispatcher 并刷新 Z 序与焦点；按键焦点由 `FocusResolver` 按 token 裁决，触摸焦点由 `TouchState` 按坐标命中；焦点变化时 `InputState` 账本合成 CANCEL。

---

## Stage 1：先看分叉——同一颗事件为什么走两条路

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **1680-1718**（`dispatchMotionLocked`）、行 **1518 起**（`dispatchKeyLocked`）。

**先看什么（带着问题）**：
1. 分叉判据是「事件类型」还是「事件源」？行 1698 取的是哪个宏？
2. 为什么按键事件不进入触摸命中测试？
3. `injectionResult == PENDING` 时函数返回什么？事件去哪了？
4. 谁在调用 `dispatchMotionLocked`（行 908 附近）？此时是否持有 `mLock`？

**答案要点（读完核对）**：
1. 判据是 **source**，不是 type：行 1698 `isFromSource(entry->source, AINPUT_SOURCE_CLASS_POINTER)`。鼠标/触摸/手写笔都属于 POINTER，走触摸；按键与轨迹球不属，走焦点。
2. 按键没有坐标。行 1710-1713 非 POINTER 时调 `findFocusedWindowTargetsLocked`，内部只查 token（`getFocusedWindowHandleLocked`，行 1921）。
3. 行 1715-1716 返回 `false`，表示「这一轮没处理完」，`mPendingEvent` 保留，`nextWakeupTime` 指向超时点，下一轮再试。
4. 由 `dispatchOnceInnerLocked` 调用（行 908 是 Motion 分支的调用点），此时已持 `mLock`；所以下面所有 `*Locked` 方法都不必自己加锁。

**边界**：本 Stage 全在 **C++ / dispatcher 线程**（`InputDispatcher` 的 native 线程，`start()` 里创建）。从这里往下没有 Java。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant DISP as InputDispatcher
    DISP->>DISP: dispatchOnceInnerLocked 调用 dispatchMotionLocked 行 908
    DISP->>DISP: dispatchMotionLocked 行 1680
    DISP->>DISP: isFromSource 判定 AINPUT_SOURCE_CLASS_POINTER 行 1698
    alt POINTER 鼠标 触摸 手写笔
        DISP->>DISP: findTouchedWindowTargetsLocked 行 1707-1709
    else 非 POINTER 按键 轨迹球
        DISP->>DISP: findFocusedWindowTargetsLocked 行 1710-1713
        DISP->>DISP: getFocusedWindowHandleLocked 只查 token 行 1921
    end
    alt injectionResult 为 PENDING
        DISP-->>DISP: return false 保留 mPendingEvent 行 1715-1716
    end
    Note over DISP: 全程持 mLock 在 dispatcher 线程 无 Java
```
**看图要点**：分叉判据是 `source` 不是事件 `type`——POINTER 类走触摸命中测试，按键与轨迹球只查 token 焦点；`PENDING` 返回 false 让 `mPendingEvent` 留到下一轮。

**自测问题**：
- 触摸笔的悬停（HOVER）走哪条路？（答：POINTER，走 `findTouchedWindowTargetsLocked`。）
- 返回 `false` 和返回 `true` 在 `dispatchOnceInnerLocked` 里分别意味着什么？（答：false=还没完，true=这一颗事件的生命周期结束。）

---

## Stage 2：窗口表从哪来——Java 写 Surface，native 监听

**打开（写入端，Java）**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputMonitor.java` 行 **319-328**、**358**、**644-651**。
**打开（消费端，C++）**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **590**、**6364-6387**、**4714-4776**、**4694-4706**。

**先看什么（带着问题）**：
1. `InputMonitor` 是直接把窗口列表调给 dispatcher 吗？行 650 写到了哪里？
2. dispatcher 怎么知道「窗口信息变了」？行 590 注册的是什么监听器？
3. 生产路径到底进 `onWindowInfosChanged`（6364）还是 `setInputWindows`（4694）？
4. Z 序表在哪一行被整体替换？写入顺序代表前端还是后端？
5. 新窗口列表到达后，为什么必须 `mLooper->wake()`？

**答案要点（读完核对）**：
1. 不是。行 644-651 的 `setInputWindowInfoIfNeeded` 只在 `isChanged()` 时调 `inputWindowHandle.applyChangesToSurface(t, sc)`（行 650），把 input 属性写进 **SurfaceControl 事务**。WMS 从不直接调 native。
2. 行 590 `SurfaceComposerClient::getDefault()->addWindowInfosListener(mWindowInfoListener)`。SurfaceFlinger 汇总所有 Surface 的 input 属性后回调 `DispatcherWindowListener::onWindowInfosChanged`（行 6405-6408）。
3. **本基线生产路径是 6364**：`onWindowInfosChanged` 按 displayId 分组后，行 6382 调 `setInputWindowsLocked`，行 6386 `wake()`。行 4694 的 `setInputWindows` 带 `TODO(b/198444055): Remove setInputWindows from InputDispatcher`（行 4696），全 `frameworks/base` 已无 Java/JNI 调用者，只剩测试在用——按专题的「消费入口 4694」会找错入口，**但两者最终都落到 `setInputWindowsLocked`（4714）**，读 4714 之后的内容不受影响。
4. 行 4763 `updateWindowHandlesForDisplayLocked` 整体替换该屏的 handle 列表；列表顺序即 Z 序，`getWindowHandlesLocked`（`InputDispatcher.h` 行 369）原样返回。**前端在 vector 头部**。
5. 新窗口可能让原本因「无焦点窗口」「无窗口可命中」而 PENDING 的事件立刻可发；不 wake 就要等到下一个超时点，表现为「窗口出来了，按键还要顿一下」。

**边界**：Java 段在 system_server（`InputMonitor` 跑在 WMS 的动画 Handler 上）；跨进程靠 **SurfaceFlinger 事务**，不是 Binder 直调；进 native 后仍在 **dispatcher 线程**（监听器回调线程）里取 `mLock`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IMON as InputMonitor
    participant SC as SurfaceControl 事务
    participant SF as SurfaceFlinger
    participant DISP as InputDispatcher
    participant FR as FocusResolver
    IMON->>IMON: setInputWindowInfoIfNeeded 行 644-651
    alt isChanged 为真
        IMON->>SC: applyChangesToSurface 行 650
    end
    Note over IMON,SF: WMS 从不直接调 native 跨进程靠事务
    SC->>SF: 提交窗口 input 属性
    SF->>DISP: DispatcherWindowListener onWindowInfosChanged 行 6364
    DISP->>DISP: 按 displayId 分组 行 6382
    DISP->>DISP: setInputWindowsLocked 行 4714
    DISP->>DISP: updateWindowHandlesForDisplayLocked 替换 Z 序 行 4763
    DISP->>FR: setInputWindows 焦点复核 行 4773
    DISP->>DISP: mLooper wake 行 6386
    Note over DISP: 旧入口 setInputWindows 行 4694 只剩测试 汇合点 4714
```
**看图要点**：生产路径是 `InputMonitor` 写 Surface 事务 → SurfaceFlinger 汇总 → `onWindowInfosChanged` 6364 → `setInputWindowsLocked` 4714；旧入口 4694 只剩测试，最终都汇合到 4714 之后并 wake 唤醒 dispatcher。

**自测问题**：
- 如果只改 `touchableRegion` 不改 Z 序，会触发焦点复核吗？（答：会，`setInputWindowsLocked` 每次都调 `mFocusResolver.setInputWindows`，行 4773。）
- 行 4694 的函数为什么还留着？（答：测试与兼容入口；生产已改走 WindowInfosListener。）

---

## Stage 3：按键焦点——`FocusResolver` 只认 token

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\FocusResolver.cpp` 行 **41-53**、**57-90**、**92-140**、**141-173**、**175-189**；`FocusResolver.h` 行 **75-106**；`InputDispatcher.cpp` 行 **4605-4608**。

**先看什么（带着问题）**：
1. `getFocusedWindowToken`（41）返回的是什么类型？为什么不是窗口对象？
2. 普通焦点请求与条件焦点请求（`request.focusedToken` 非空）差在哪一行？
3. `isTokenFocusable`（141）要求「全部 handle 可聚焦」还是「任一」？为什么？
4. 一个 token 为什么可能对应多个 `WindowInfoHandle`？
5. `updateFocusedWindow`（175）改了哪个成员？

**答案要点（读完核对）**：
1. 返回 `sp<IBinder>`，即 `InputChannel` 的连接 token；容器是 `mFocusedWindowTokenByDisplay`（`FocusResolver.h` 行 102）。token 稳定，窗口 handle 会随 Surface 重建，所以焦点记 token 不记 handle。
2. 行 95 取当前焦点；行 106 起是条件请求：只有 `currentFocus == request.focusedToken` 才继续（行 107-112），且**不写入** `mFocusRequestByDisplay`；普通请求写入 `mFocusRequestByDisplay`（`FocusResolver.h` 行 106）持久化，等窗口变可聚焦时由 `setInputWindows`（行 57-90）补授。
3. 行 141-173：同 token 的 handle 必须**全部**不带 `NOT_FOCUSABLE`（行 155-159），且**至少一个**不带 `NOT_VISIBLE`（行 151-154）。镜像窗口共享 token，若一个能收焦点一个不能，语义无法解释，故要求一致。
4. 镜像/多 Surface 场景：同一 `WindowState` 可能投影出多个 handle，`FocusResolver.h` 行 88-91 有说明。
5. 行 183 改 `mFocusedWindowTokenByDisplay`，返回 `FocusChanges{oldFocus,newFocus,displayId,reason}`（行 175-189）。

**边界**：纯 **C++ / dispatcher 线程**。`InputDispatcher::getFocusedWindowHandleLocked`（4605-4608）只是「token → handle」的一次反查，不做任何裁决。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant DISP as InputDispatcher
    participant FR as FocusResolver
    DISP->>FR: setInputWindows 触发焦点复核 行 57-90
    FR->>FR: getFocusedWindowToken 行 41 返回 sp IBinder
    FR->>FR: isTokenFocusable 检查该 token 的 handle 行 141-173
    Note over FR: 全部 handle 可聚焦 且至少一个不带 NOT_VISIBLE 行 151-159
    alt 普通焦点请求
        FR->>FR: 写入 mFocusRequestByDisplay 持久化 行 106
    else 条件焦点请求 focusedToken 非空
        FR->>FR: 仅 currentFocus 相等时继续 且不持久化 行 106-120
    end
    FR->>FR: updateFocusedWindow 改 mFocusedWindowTokenByDisplay 行 183
    FR-->>DISP: 返回 FocusChanges oldFocus newFocus displayId reason 行 175-189
    Note over DISP: getFocusedWindowHandleLocked 只做 token 反查 行 4605-4608
```
**看图要点**：`FocusResolver` 只认 token——容器记在 `mFocusedWindowTokenByDisplay`，`isTokenFocusable` 要求同 token 的 handle 全部可聚焦且至少一个可见，条件请求不持久化，普通请求写入 `mFocusRequestByDisplay`。

**自测问题**：
- 窗口全部不可见时 `Focusability` 返回什么？（答：`NOT_VISIBLE`，行 168。）
- 焦点变化后谁负责给旧窗口补 CANCEL？（答：`onFocusChangedLocked`，Stage 6。）

---

## Stage 4：触摸命中——touchable region 怎么被查

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **475-493**（`windowAcceptsTouchAt`）、行 **1107-1134**（`findTouchedWindowAtLocked`）；`InputDispatcher.h` 行 **369-370**。

**先看什么（带着问题）**：
1. 四个过滤条件的先后顺序是什么？为什么这么排？
2. `NOT_TOUCHABLE` 在什么情况下仍然放行？
3. region 是谁算的？native 在这里做了哪些计算？
4. 为什么要跳过 `isSpy()` 窗口？
5. `WATCH_OUTSIDE_TOUCH` 在命中失败时起什么作用？

**答案要点（读完核对）**：
1. 顺序：displayId 与 `NOT_VISIBLE`（行 478-481）→ `NOT_TOUCHABLE`/手写笔例外（行 482-485）→ `touchableRegionContainsPoint`（行 486-488）→ true（行 492）。前两个是常数级判断，region 包含测试最贵，放最后。
2. 行 482 `windowCanInterceptTouch = isStylus && windowInfo.interceptsStylus()`；手写笔拦截窗口即使标了 `NOT_TOUCHABLE` 也能收。
3. region 由 **WMS 填进 `InputWindowInfo`**（写入端 `InputMonitor.java` 行 644-651 随事务提交），native 只调 `touchableRegionContainsPoint`（行 486），不做几何运算。
4. spy 窗口（如无障碍/测试）只观察不抢事件，行 1123 `!info.isSpy() && ...` 显式排除。
5. 行 1127-1131：窗口虽没被命中，但标了 `WATCH_OUTSIDE_TOUCH` 时，会以 `FLAG_DISPATCH_AS_OUTSIDE` 登记进 `TouchState`，让它知道「手指在窗口外按下了」。

**边界**：C++ / dispatcher 线程；输入只有 `WindowInfo` 与整数坐标。

**演算示例**：Z 序表 `[Dialog(100,100-300,300), Activity(0,0-1080,2400), SpyOverlay]`，触点 `(200,200)` → Dialog 命中返回；触点 `(500,500)` → Dialog 不命中且未标 outside → Activity 命中；若 Dialog 标了 `WATCH_OUTSIDE_TOUCH`，`(500,500)` 会先把 Dialog 记为 outside，再让 Activity 当主目标。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant DISP as InputDispatcher
    DISP->>DISP: findTouchedWindowTargetsLocked 行 2036
    loop 按 Z 序从前往后
        DISP->>DISP: getWindowHandlesLocked 前端在头部 行 369
        DISP->>DISP: windowAcceptsTouchAt 行 475
        alt displayId 不符或 NOT_VISIBLE
            DISP->>DISP: 跳过 行 478-481
        else NOT_TOUCHABLE 且非手写笔拦截
            DISP->>DISP: 跳过 行 482-485
        else touchableRegionContainsPoint 命中
            DISP-->>DISP: 返回该窗口 行 486-488
        end
    end
    Note over DISP: region 由 WMS 填进 InputWindowInfo native 只做包含判断
    Note over DISP: spy 窗口被显式排除 行 1123
    opt WATCH_OUTSIDE_TOUCH
        DISP->>DISP: 登记 FLAG_DISPATCH_AS_OUTSIDE 进 TouchState 行 1127-1131
    end
```
**看图要点**：命中从 Z 序前端开始，依次过滤 displayId/`NOT_VISIBLE`、`NOT_TOUCHABLE`（手写笔拦截例外）、region 包含；spy 窗口跳过，未命中但标 `WATCH_OUTSIDE_TOUCH` 的窗口仍会被记录为 outside。

**自测问题**：
- `NOT_VISIBLE` 与 `NOT_TOUCHABLE` 哪个先判？为什么？（答：先 `NOT_VISIBLE`，行 478，不可见窗口连 region 都不该看。）
- 倒序遍历 Z 序表会怎样？（答：下层全屏 Activity 抢走 Dialog 的触摸。）

---

## Stage 5：触摸焦点——`TouchState` 才是「这次手势发给谁」

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\TouchState.h` 行 **31-58**、`TouchedWindow.h` 行 **29-33**；`InputDispatcher.cpp` 行 **2036-2135**。

**先看什么（带着问题）**：
1. 为什么先把 `mTouchStatesByDisplay[displayId]` 拷进 `tempTouchState`，而不是原地改？
2. `newGesture` 由哪几个 action 触发？触发后做了什么？
3. 鼠标事件用哪个坐标？触摸事件用哪个？
4. 没命中任何窗口时，行 2127 的兜底是什么？
5. MOVE 事件会重新做命中测试吗？

**答案要点（读完核对）**：
1. 行 2057-2059：安全考量——注入合法性（`verifyTargetedInjection`）校验通过前，只在副本上推演；失败就丢弃副本，真状态不受污染。
2. 行 2070-2071：`DOWN`、`SCROLL`、三种 HOVER。行 2086 `tempTouchState.reset()` 后重新填 `down/deviceId/source/displayId`。
3. 行 2109-2113 鼠标用 `entry.xCursorPosition/yCursorPosition`；否则用 `pointerCoords[pointerIndex].getAxisValue(AXIS_X/Y)`（行 2114-2115）。
4. 行 2127 `tempTouchState.getFirstForegroundWindowHandle()`：只从**当前 touch state 已有**的窗口里挑第一个前台窗口，不是全局任意窗口。
5. 不会。只有 `newGesture` 或 split 的 `POINTER_DOWN`（行 2103）才重新命中；其余 MOVE/UP 沿用 `TouchState.windows` 里的 `TouchedWindow`（`TouchState.h` 行 43）。这就是「手指滑出按钮再松手，按钮仍收到 UP」。

**边界**：C++ / dispatcher 线程。`TouchedWindow` 三个字段（`TouchedWindow.h` 行 30-32）就是「窗口 + 标志 + 指针集合」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant DISP as InputDispatcher
    participant TS as TouchState
    DISP->>TS: 拷贝 mTouchStatesByDisplay 到 tempTouchState 行 2057-2059
    alt newGesture DOWN SCROLL HOVER 行 2070-2071
        DISP->>TS: tempTouchState reset 并填 down deviceId source displayId 行 2086
        DISP->>DISP: findTouchedWindowAtLocked 重新命中
    else MOVE 或 UP
        Note over TS: 沿用 windows 中已有 TouchedWindow 行 43 不重新命中
    end
    alt 鼠标事件
        DISP->>DISP: 用 xCursorPosition yCursorPosition 行 2109-2113
    else 触摸事件
        DISP->>DISP: 用 pointerCoords 的 AXIS_X 与 AXIS_Y 行 2114-2115
    end
    alt 未命中任何窗口
        DISP->>TS: getFirstForegroundWindowHandle 兜底 行 2127
    end
    DISP->>TS: 校验通过后覆盖真实 mTouchStatesByDisplay
    Note over DISP,TS: 校验失败则丢弃副本 真状态不受污染 行 2057-2059
```
**看图要点**：触摸焦点是 `TouchState`——先拷副本推演，只有 `newGesture` 才 reset 并重新命中，MOVE/UP 沿用已有 `TouchedWindow`；鼠标用光标坐标、触摸用 pointerCoords，未命中走已有前台窗口兜底。

**自测问题**：
- `TouchState.deviceId` 与 `displayId` 的作用？（答：拒绝其它设备、其它屏的并发手势，行 36-41。）
- `FLAG_SPLIT` 时 `pointerIds` 有意义吗？（答：有，`TouchedWindow.h` 行 32 注释，多指可分给不同窗口。）

---

## Stage 6：按键目标与「善后」——`InputState` 为什么要合成 CANCEL

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **1915-2000**、**6280-6293**；`InputState.cpp` 行 **31 / 45 / 95 / 272**。

**先看什么（带着问题）**：
1. 「有焦点应用、无焦点窗口」时，按键是立刻丢还是等？等多久？
2. `PAUSE_DISPATCHING` 返回什么？和 ANR 计时是不是一回事？
3. 按键为什么要等所有前序事件完成（行 1983-1999 注释）？
4. 焦点离开旧窗口时，行 6286 合成的是哪类 CANCEL？为什么不是 pointer？
5. `InputState` 记录的是「已发出」还是「已 ACK」？

**答案要点（读完核对）**：
1. 等。行 1944-1956：首次发现时用 `focusedApplicationHandle->getDispatchingTimeout(DEFAULT_INPUT_DISPATCHING_TIMEOUT)` 设 `mNoFocusedWindowTimeoutTime`，返回 `PENDING`；行 1957-1961 超时后返回 `FAILED` 丢弃。超时判定在 `processAnrsLocked`，见 04 陪读 Stage 6。
2. 行 1977-1981 返回 `PENDING`，不算 ANR：窗口明确说「先别发」，不是应用不响应。
3. 行 1983-1999：点按钮可能弹新窗口，紧接着的按键必须发给**新**窗口，所以按键要串行化到所有前序事件之后。
4. 行 6284-6286：`CANCEL_NON_POINTER_EVENTS, "focus left window"`。触摸有 `TouchState` 自己的取消路径（窗口移除时 `CANCEL_POINTER_EVENTS`，行 4792-4793），不归焦点变更管。
5. 记录「已 publish」的 key/motion（`trackKey` 行 45、`trackMotion` 行 95）；`isNeutral`（行 31）判断账本是否为空；`synthesizeCancelationEvents`（行 272）按账本补 CANCEL。

**边界**：C++ / dispatcher 线程；CANCEL 也是普通事件，最终仍经 `InputPublisher` 写 socket（见 06）。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant DISP as InputDispatcher
    participant INSS as InputState
    participant APP as 旧焦点窗口
    DISP->>DISP: findFocusedWindowTargetsLocked 行 1915
    alt 有聚焦 App 无聚焦窗口
        DISP->>DISP: 设 mNoFocusedWindowTimeoutTime 返回 PENDING 行 1944-1956
        alt 超时
            DISP-->>DISP: 返回 FAILED 丢弃 行 1957-1961
        end
    else 窗口 PAUSE_DISPATCHING
        DISP-->>DISP: 返回 PENDING 不算 ANR 行 1977-1981
    else 无聚焦 App 且无窗口
        DISP-->>DISP: 返回 FAILED 行 1927-1932
    else 正常有焦点窗口
        DISP->>DISP: 等所有前序事件完成 行 1983-1999
        DISP->>INSS: trackKey 行 45 与 trackMotion 行 95 记录已发布
    end
    DISP->>DISP: onFocusChangedLocked 处理焦点变更 行 6280-6293
    DISP->>INSS: synthesizeCancelationEvents 行 272
    INSS-->>DISP: 返回合成 CANCEL 事件
    DISP->>DISP: CANCEL_NON_POINTER_EVENTS 原因 focus left window 行 6284-6286
    DISP->>APP: 经 InputPublisher 写 socket 发送 CANCEL
```
**看图要点**：按键目标有焦点 App 无焦点窗口时先等并设超时，`PAUSE_DISPATCHING` 返回 PENDING 不算 ANR；焦点离开旧窗口由 `onFocusChangedLocked` 触发 `InputState` 按已发布账本合成 `CANCEL_NON_POINTER_EVENTS`。

**自测问题**：
- 没有焦点应用也没有焦点窗口时？（答：行 1927-1932 直接 `FAILED`，日志说明 drop。）
- `trackKey` 返回 false 意味着什么？（答：状态不一致，这一颗不该投递——`InputState.h` 行 46 注释。）

---

## 卡点清单（最容易看漏 / 看错）

1. **生产环境的窗口信息入口不是 4694**。本基线是 SurfaceFlinger → `WindowInfosListener`（`InputDispatcher.cpp` 行 590）→ `onWindowInfosChanged`（6364）→ `setInputWindowsLocked`（6382）。行 4694 的 `setInputWindows` 已标 TODO，只剩测试调用。两者汇合点在 **4714**，从 4714 往下读不会错。
2. **WMS 不直接调 native**。写入端只写 `SurfaceControl.Transaction`（`InputMonitor.java` 行 650），跨进程边界是 SurfaceFlinger。
3. **按键焦点记 token，不记窗口**（`FocusResolver.h` 行 102）。`getFocusedWindowHandleLocked`（4605）只是反查。
4. **条件焦点请求不持久化**（`FocusResolver.cpp` 行 106-120），普通请求才进 `mFocusRequestByDisplay`。
5. **触摸焦点与按键焦点是两套状态**：`InputDispatcher.h` 行 400 vs `FocusResolver.h` 行 102，互不同步。
6. **MOVE 不重新命中**：只有 `newGesture`（行 2070-2071）才 reset 并重新 `findTouchedWindowAtLocked`。
7. **`NOT_TOUCHABLE` 有手写笔例外**（行 482），别背成绝对拒绝。
8. **CANCEL 分两类**：焦点变更用 `CANCEL_NON_POINTER_EVENTS`（6284），窗口移除/触摸中断用 `CANCEL_POINTER_EVENTS`（4792）。
9. **`setInputWindowsLocked` 的入参顺序决定 Z 序**，不是按 id 排序，也不做二次排序。
10. **无焦点窗口的等待不等于 ANR**：`mNoFocusedWindowTimeoutTime` 到期只是丢事件，真正报 ANR 在 `processAnrsLocked`。

---

## 通关标准

- 能画出两条路：**`dispatchMotionLocked` 按 source 分叉 → POINTER 走 2036（坐标+region）／非 POINTER 走 1915（token 焦点）**，并说清两者都不看对方的判据。
- 能指出写入端到消费端的三个边界：**Java `InputMonitor` 写事务 → SurfaceFlinger 汇总 → native `onWindowInfosChanged`（6364）→ `setInputWindowsLocked`（4714）**。
- 能背出 `Focusability` 四种结果及其条件（`FocusResolver.cpp` 行 141-173）。
- 能解释「手指滑出按钮仍收到 UP」：`TouchState.windows` + `TouchedWindow`（`TouchState.h` 行 43）。
- 能回答「焦点变化后旧窗口为什么会收到 CANCEL」：`onFocusChangedLocked`（6280）→ `InputState::synthesizeCancelationEvents`（272）。
- 能回答 `dumpsys input` 里 `FocusedWindows` 与 `TouchStates` 分别来自哪个容器。

**动手验证**：

```bash
adb shell dumpsys input | sed -n '/Input Dispatcher State/,$p'   # 焦点窗口 + touch state
adb shell dumpsys window windows | grep -i -A3 "touchable"       # WMS 侧 region 与 inputConfig
adb shell input keyevent KEYCODE_TAB                            # 观察焦点迁移
adb shell input tap 200 200                                     # 触发命中测试
adb shell atrace input --time=5                                 # findTouchedWindowTargetsLocked 的 ATRACE_CALL
```

---

## 回到专题

读完回到 [`焦点与窗口目标选择.md`](../05_focus_target/焦点与窗口目标选择.md)：

- 第 1.1 节「消费入口」——请以本文卡点 1 为准：**4694 是旧入口，生产走 6364**；其余「两条选目标的路」「两套状态」仍然成立。
- 第 2.1 节 `setInputWindows`——把 4694-4776 当作「汇合后的公共逻辑」读，重点关注 4763（Z 序）、4773（焦点复核）、4775（副作用）。
- 第 2.2-2.3 节——对应本文 Stage 3-4，逐行核对 `Focusability` 与 `windowAcceptsTouchAt`。
- 第 2.4 节 `TouchState`——对应 Stage 5，重点看「拷贝副本」与「不重算 MOVE」。
- 第 2.5-2.6 节——对应 Stage 6；CANCEL 的两类选项以本文卡点 8 为准。
- 第 4 章 Q1/Q6/Q7——用 Stage 1、3、5 的行号复述答案，Q7 的 `6284-6287` 实际是 `6284-6286`。
- 第 8.3 节版本差异——补一条：**窗口信息入口已迁移到 WindowInfosListener**。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
