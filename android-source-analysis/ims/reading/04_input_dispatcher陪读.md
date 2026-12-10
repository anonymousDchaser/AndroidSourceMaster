# InputDispatcher 分发机制 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/04_input_dispatcher/InputDispatcher分发机制.md`](../04_input_dispatcher/InputDispatcher分发机制.md)（队列模型、ANR 算法、面试答案都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：读过 [`03_input_reader陪读.md`](03_input_reader陪读.md)，知道事件从 reader 的 `flush()` 出来；知道 `Connection` 是「一个窗口/监视器一条 InputChannel」的 native 代表；了解 `Looper::pollOnce` 的基本用法。
> **预计时长**：3 小时（Stage 1-2 各 25 分钟，Stage 3-4 各 35 分钟，Stage 5 约 40 分钟，Stage 6 约 40 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。行号全部由 `ssh aosp-host "grep -n / sed -n"` 实地核出；与专题不一致处见「卡点清单」。

**一句话先记住**：dispatcher 是「**三级队列 + 一次 poll**」：`mInboundQueue`（全局待处理）→ 每个 `Connection::outboundQueue`（待发布）→ `Connection::waitQueue`（已发布待 ACK）。ANR 只扫最后一层，超时时间由 `deliveryTime + timeout` 决定，而 `timeout` 默认是 **5000ms × `ro.hw_timeout_multiplier`**。

**关键行号速查表**：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| 默认分发超时 | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` | 86-88 |
| `APP_SWITCH_TIMEOUT` / `STALE_EVENT_TIMEOUT` | 同上 | 93 / 95 |
| 构造（Looper、窗口信息、厂商定制） | 同上 | 548-595（557 / 558 / 568 / 572 / 586 / 589-590 / 594） |
| 线程创建 | 同上 | 612-619 / 616-617 |
| `dispatchOnce` | 同上 | 630（命令 638-640、ANR 650-651、poll 663） |
| `processAnrsLocked` | 同上 | 698（715 / 726 / 728 / 729） |
| `dispatchOnceInnerLocked` | 同上 | 746（取事件 800-801、PASS_TO_USER 行 806-807） |
| 丢弃判定 | 同上 | 816-817 / 819 / 883 / 886-887 / 890 |
| 入队 | 同上 | 1006 / 1008（TRUSTED 断言 1013-1015） |
| `dispatchMotionLocked` | 同上 | 1680（1707-1709 / 1713 / 1741） |
| `findFocusedWindowTargetsLocked` | 同上 | 1915（1949 / 1956 / 1969） |
| `findTouchedWindowTargetsLocked` | 同上 | 2036（2186 / 2193 / 2203-2204） |
| `dispatchEventLocked` | 同上 | 1799（遍历目标 1813-1817） |
| `prepareDispatchCycleLocked` | 同上 | 2933（入 outbound 3170、启动 3023-3024） |
| `startDispatchCycleLocked` | 同上 | 3260（3273-3275 / 3287 / 3333 / 3430-3437） |
| `finishDispatchCycleLocked` | 同上 | 3483（post 命令 3497-3500） |
| ACK 入口 | 同上 | 3574 / 3580 / 3583 |
| `mAnrTracker.erase` | 同上 | 5803 |
| `onAnrLocked` | 同上 | 5849（5855 / 5870 / 5878）/ 5884 |
| `processConnectionUnresponsiveLocked` | 同上 | 5973 / 5990 |
| 队列字段 | `.../dispatcher/Connection.h` | 60 / 64 |
| 全局队列与 tracker | `.../dispatcher/InputDispatcher.h` | 178 / 179 / 528 |
| 5000ms 常量 | `frameworks/native/libs/input/android/os/IInputConstants.aidl` | 26 |
| 倍率函数 | `源码根目录\system\libbase\include\android-base\properties.h` | 100-102 |

---

## Stage 1：构造——Looper、窗口信息源、厂商定制块

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **86-98**、**545-600**；`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcherFactory.cpp` 行 **20-25**。

**先看什么（带着问题）**：
1. `DEFAULT_INPUT_DISPATCHING_TIMEOUT` 由哪两个因子相乘？5000 这个字面量在哪个文件？
2. 构造里为什么 `mDispatchEnabled = false`？谁把它改成 true？
3. `mLooper = new Looper(false)` 的 `false` 是什么含义？
4. 行 589-590 向谁注册了监听器？dispatcher 自己维护窗口栈吗？
5. 行 572-584 那段 `/// M:PerfBoost init` 是 AOSP 的还是厂商的？

**答案要点（读完核对）**：
1. 行 86-88：`UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS × HwTimeoutMultiplier()`；前者 5000 定义在 `frameworks/native/libs/input/android/os/IInputConstants.aidl` 行 26，后者读 `ro.hw_timeout_multiplier`（`properties.h` 行 100-102）。
2. 行 558 初始为 false。运行期由 `setInputDispatchMode`（4949-4967）写入；入口链是 `InputManagerService.setInputDispatchMode`（`InputManagerService.java` 行 1759-1760）→ JNI `NativeInputManager::setInputDispatchMode`（cpp 行 1003-1004）→ dispatcher。未开启时事件只能以 `DropReason::DISABLED` 丢弃。
3. 参数名是 `allowNonCallbacks`（`utils/Looper.h` 行 234）：`false` 表示**注册 fd 必须带回调**，不允许「无回调的裸 fd」；dispatcher 只用它做 `pollOnce` 与唤醒，不拿它管事件 fd。
4. 行 589-590 `DispatcherWindowListener` 注册到 `SurfaceComposerClient`——**窗口信息（焦点/触摸区域）来自 SurfaceFlinger 汇总**，dispatcher 不自己维护窗口栈。
5. 厂商定制。`dlopen` 加载 `PowerHal_TouchBoost`，属本基线增强，首次阅读整段跳过不影响主链。

**自测问题**：
- `STALE_EVENT_TIMEOUT` 为什么是「10 秒 × 倍率」而不是固定 10 秒？（答：行 95，车厂会整体放大超时容限。）
- 构造里有没有起线程？（答：没有；`start()` 在行 614-617。）

---

## Stage 2：`dispatchOnce`——命令优先，ANR 并入，最后才 poll

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **630-665**。

**先看什么（带着问题）**：
1. 一轮里的执行顺序是什么？为什么「有命令就不派发」？
2. `runCommandsLockedInterruptable()` 返回 true 后为什么把 `nextWakeupTime` 设成 `LONG_LONG_MIN`？
3. ANR 检查为什么不需要单独线程/定时器？
4. `pollOnce` 在锁内还是锁外？为什么？
5. 行 656 的 `mDispatcherEnteredIdle.notify_all()` 给谁看？

**答案要点（读完核对）**：
1. 行 633 持锁 → 634 存活通知 → 638-640 `!haveCommandsLocked()` 才 `dispatchOnceInnerLocked` → 644-645 跑命令 → 650-651 `processAnrsLocked` 并取 min → 663 `pollOnce`。**命令优先**：焦点变化/窗口移除会改变目标查找结果，必须先应用。
2. 让下一轮立刻醒来再跑一遍（命令可能又产生新命令/新事件），不让 poll 睡过头。
3. 行 650 每轮都调 `processAnrsLocked()`，它返回「下次该检查的时刻」；行 651 与派发/命令的唤醒时间取 min，于是 poll 的超时天然就是「最近一个 ANR 到期点」。
4. 锁外。行 658 释放锁后才 `pollOnce`（663），缩短持锁时间，避免 App 回 ACK 写 socket 时被阻塞。
5. 给测试/诊断用：表示当前既无命令也无事件，进入无限等待。

**自测问题**：
- 如果 `processAnrsLocked()` 返回 `LONG_LONG_MIN`，下一轮会怎样？（答：立即唤醒，马上处理 ANR。）
- `mDispatcherIsAlive.notify_all()`（634）与 reader 的同类调用是什么关系？（答：两套并列的 native 存活心跳，`InputManager::monitor` 分别询问。）

---

## Stage 3：取事件与丢弃——`mPendingEvent` 不是队列

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **746-940**、**941-944**、**1006-1035**；`InputDispatcher.h` 行 **176-180**。

**先看什么（带着问题）**：
1. `mPendingEvent` 和 `mInboundQueue` 是什么关系？
2. 队列空时为什么还要尝试「合成按键重复」？
3. 丢弃判定有哪几个来源？各自的触发条件是什么？
4. `isStaleEvent` 比较的是哪个时间字段？
5. 入队时对 KEY 事件有什么硬性断言？app switch 计时在哪里起？

**答案要点（读完核对）**：
1. `mPendingEvent` 是**当前正在处理的单个事件**（头文件 178），`mInboundQueue` 是全局待处理队列（179）。行 800-801 从队首取一个赋给 `mPendingEvent` 并 `pop_front`。
2. 行 783-792：按住不放的按键需要周期性重复，若没有新事件就现场合成一个，避免重复按键被事件流「饿死」。
3. 五个来源：`POLICY`（无 `PASS_TO_USER`，816-817）、`DISABLED`（819）、`APP_SWITCH`（883/900/916）、`STALE`（886-887/902-903/921-922）、`BLOCKED`（890/906）。另有 `NO_POINTER_CAPTURE` 等特定分支（1429）。
4. 行 941-943：`currentTime - entry.eventTime >= mStaleEventTimeout`，用的是**事件自身的时间戳**，不是入队时间。
5. 行 1013-1015：`LOG_ALWAYS_FATAL_IF((entry.policyFlags & POLICY_FLAG_TRUSTED) == 0)`——KEY 事件必须来自真实设备。行 1028 在 app switch 键抬起时 `mAppSwitchDueTime = eventTime + APP_SWITCH_TIMEOUT`（500ms，行 93）。

**自测问题**：
- STALE 与 ANR 的区别？（答：STALE 在派发前按事件时间丢弃；ANR 在派发后等 ACK 超时。）
- `done == false` 意味着什么？（答：事件还没处理完，例如目标查找返回 PENDING，`mPendingEvent` 保留到下一轮。）

---

## Stage 4：找目标——触摸走命中测试，按键走焦点窗口

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **1680-1745**、**1915-1975**、**2036-2210**。

**先看什么（带着问题）**：
1. `dispatchMotionLocked` 用什么条件二选一？
2. 返回 `PENDING` 时事件去哪了？返回 `TARGET_MISMATCH` 呢？
3. 「有聚焦 App、没有聚焦窗口」为什么要等？等多久？谁在超时后报 ANR？
4. 触摸查找里，哪几类窗口会被跳过？
5. 遮挡检测（occlusion）解决什么问题？

**答案要点（读完核对）**：
1. `isPointerEvent`（1698 附近）：是则 `findTouchedWindowTargetsLocked`（1707-1709），否则 `findFocusedWindowTargetsLocked`（1712-1713）。
2. `PENDING` 直接 `return false`（1715），`mPendingEvent` 保留、`nextWakeupTime` 指向超时点；`TARGET_MISMATCH` 返回 true（1720），事件被丢弃/取消。
3. 行 1944-1956：取 `focusedApplicationHandle->getDispatchingTimeout(DEFAULT_INPUT_DISPATCHING_TIMEOUT)`，设 `mNoFocusedWindowTimeoutTime = currentTime + timeout`，返回 `PENDING`；超时由 `processAnrsLocked`（702-711）调 `processNoFocusedWindowAnrLocked`。窗口出现则行 1969 `resetNoFocusedWindowTimeoutLocked()`。
4. `PAUSE_DISPATCHING`（2186-2189）、连接不响应 `hasResponsiveConnectionLocked`（2193-2197）、遮挡导致的不信任触摸（2203-2204）。
5. 防止恶意/异常窗口盖住别人偷事件：`computeTouchOcclusionInfoLocked` 算出遮挡关系，`isTouchTrustedLocked` 判定是否可信，不可信则跳过该窗口。

**自测问题**：
- 既没有聚焦 App 也没有聚焦窗口时怎么办？（答：1927-1931 直接 `FAILED`，日志说明 drop。）
- 为什么触摸查找要处理「窗口连接不响应」？（提示：卡死的 App 不应继续吞掉触摸，2193-2197。）

---

## Stage 5：dispatch cycle——outbound → 发布 → waitQueue + ANR 登记

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **1799-1826**、**2933-3026**、**3260-3290**、**3424-3442**、**3483-3501**、**3570-3590**、**5790-5812**；`Connection.h` 行 **44-70**。

**先看什么（带着问题）**：
1. 一个事件可能对应几个 `Connection`？循环在哪？
2. `DispatchEntry` 什么时候进 `outboundQueue`？什么时候启动发布？
3. `timeoutTime` 在哪一行计算？这就是 ANR 的起点吗？
4. 发布成功后条目怎么从 outbound 移到 waitQueue？谁登记 ANR？
5. ACK 回来后走哪条命令？`mAnrTracker.erase` 在哪一行？

**答案要点（读完核对）**：
1. 多个（含全局 monitor）。行 1813-1817 遍历 `inputTargets`，每个目标一条 `prepareDispatchCycleLocked`。
2. 行 3170 `connection->outboundQueue.push_back(...)`；行 3006 记录 `wasEmpty`，3023-3024 若原来为空立即 `startDispatchCycleLocked`。
3. 行 3273 `deliveryTime = currentTime`，3274-3275 `timeoutTime = currentTime + getDispatchingTimeoutLocked(connection)`。**是**，waitQueue 之后就是按这个时刻判超时。
4. 行 3430-3432 从 outbound 删除，3434 `waitQueue.push_back`，3436-3437 只有 `connection->responsive` 才 `mAnrTracker.insert(timeoutTime, token)`。
5. App 回 `Finished`（3574/3580）→ `finishDispatchCycleLocked`（3583）→ post 命令（3497-3500）→ `doDispatchCycleFinishedCommand`（5761）里 5803 `mAnrTracker.erase(...)`。

**自测问题**：
- `getDispatchingTimeoutLocked` 优先用谁的 timeout？（答：monitor 连接用 `mMonitorDispatchingTimeout`（557/736），窗口用窗口自身的 timeout，否则默认值。）
- 一个事件发给了 3 个目标，ACK 是 3 次还是 1 次？（答：每个 Connection 各自一次；`waitQueue` 与 tracker 都是按连接维护。）

---

## Stage 6：ANR 判定——native 三段 + Java 侧多出的 AnrController

**打开（native）**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **698-731**、**5849-5896**、**5973-5991**。

**打开（JNI→Java）**：`源码根目录\frameworks\base\services\core\jni\com_android_server_input_InputManagerService.cpp` 行 **831-848**；`源码根目录\frameworks\base\services\core\java\com\android\server\input\InputManagerService.java` 行 **2923-2933**；`源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputManagerCallback.java` 行 **96-111**；`源码根目录\frameworks\base\services\core\java\com\android\server\wm\AnrController.java` 行 **63 / 88 / 106**。

**先看什么（带着问题）**：
1. `processAnrsLocked` 一轮检查几类 ANR？返回值的含义是什么？
2. `onAnrLocked(connection)` 为什么先看 `waitQueue` 是否为空？
3. ANR 的 reason 字符串在哪一行拼？包含哪些信息？
4. native 到 Java 这一跳，最终是谁真正「报 ANR」？
5. 本基线 Java 侧多出的 `AnrController` 在哪一环？它把 token 翻译成了什么？

**答案要点（读完核对）**：
1. 两类：**无焦点窗口**（702-711）与**连接 ACK 超时**（715-729）。返回「下次应检查的时刻」；命中则返回 `LONG_LONG_MIN` 让下一轮立刻醒。
2. 行 5855 注释：策略可能延长过超时，期间 App 已恢复；waitQueue 空则说明已经健康，不报 ANR。
3. 行 5870-5874：`"%s is not responding. Waited %" PRId64 "ms for %s"`，三要素是 channel 名、已等待毫秒、最老条目的 `getDescription()`。
4. native 侧 `onAnrLocked` → `processConnectionUnresponsiveLocked`（5973）→ `sendWindowUnresponsiveCommandLocked`（5990）→ policy 回调 → JNI `notifyWindowUnresponsive`（831，`CallVoidMethod` 在 845）→ Java `InputManagerService.notifyWindowUnresponsive`（2929）→ `mWindowManagerCallbacks.notifyWindowUnresponsive`（2931）。
5. 再往下是 `InputManagerCallback.notifyWindowUnresponsive`（103-105）→ `AnrController.notifyWindowUnresponsive`（88，私有重载 106）——**这一层在 `com/android/server/wm`**，负责把 input token 翻成 `WindowState`/`ActivityRecord`/pid，最后 `activity.inputDispatchingTimedOut(reason, pid)`（127），非 Activity 窗口则走 `mAmInternal.inputDispatchingTimedOut`（129）。`notifyAppUnresponsive`（63）对应「无焦点窗口」那类。

**超时算式（可演算）**：

```
DEFAULT_INPUT_DISPATCHING_TIMEOUT = 5000ms × ro.hw_timeout_multiplier
某事件 deliveryTime = 10_000ms，倍率 = 1
  → timeoutTime = 15_000ms
  15_000ms 前收到 Finished → mAnrTracker.erase（5803），不报 ANR
  到点未 ACK → processAnrsLocked 取 firstTimeout（715）→ responsive=false（726）→ onAnrLocked（729）
倍率 = 2 → timeoutTime = 20_000ms
```

**动手验证**：

```bash
adb shell getprop ro.hw_timeout_multiplier                                   # 行 86-88 的第二个因子
adb shell dumpsys input | sed -n '/Input Dispatcher State/,$p'               # 队列长度 + Last ANR state
adb shell dumpsys input | grep -i "not responding"                           # reason 来自 5870
adb shell dumpsys input | grep -iE "FocusedWindow|FocusedApplication"        # 对照 Stage 4
```

**自测问题**：
- `waitQueue` 很长但没有超过 `timeoutTime`，会报 ANR 吗？（答：不会；只有最早的超时点到期才触发，715。）
- 为什么本基线要在 WMS 加一层 `AnrController`？（提示：native 只认 `IBinder` token，Java 侧要定位到进程/Activity 才能记 ANR。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **`mPendingEvent` 不是队列**：它是当前事件（头文件 178）；队列是 `mInboundQueue`（179）。
2. **三级队列有两级挂在 `Connection` 上**：`outboundQueue`（`Connection.h` 60）与 `waitQueue`（64）；只有 `mInboundQueue` 是全局。
3. **ANR 只在 waitQueue 上判**：发布之后才登记 tracker（3436），ACK 时 erase（5803）；派发前的是 STALE。
4. **`PASS_TO_USER` 不是这里设的**：它由 JNI 策略回调在入队前补（`InputDispatcher.cpp` 816-817 只是在缺失时丢弃）。
5. **本基线 ANR 通知多一跳**：`onAnrLocked` 不直接调 policy，而是 `processConnectionUnresponsiveLocked`（5973）→ `sendWindowUnresponsiveCommandLocked`（5990）。按老代码找 `mPolicy->notifyWindowUnresponsive` 的调用点会对不上。
6. **Java 侧还有 `AnrController`**（`com/android/server/wm/AnrController.java`）：IMS → `InputManagerCallback` → `AnrController`，不是 IMS 直接报 AMS。
7. **窗口信息来自 SurfaceFlinger**：589-590 注册 `WindowInfoListener`，不是 dispatcher 自己维护窗口列表。
8. **5000ms 的常量名**：`IInputConstants.aidl` 行 26 是 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS`，**没有** `INPUT_DISPATCHING_TIMEOUT_MILLIS` 这个名字。
9. **头文件路径**：本基线 `InputDispatcher.h` 在 `frameworks/native/services/inputflinger/dispatcher/` 根目录，**不在** `dispatcher/include/`；该 `include/` 子目录放的是 `InputDispatcherInterface.h`/`InputDispatcherPolicyInterface.h`/`InputDispatcherFactory.h` 等接口与配置头。按专题页首写的 `include/InputDispatcher.h` 会打不开。
10. **厂商定制块**：572-584 的 `/// M:PerfBoost init` 是机型增强，与主链无关。

---

## 通关标准

- 能讲出主链：**入队 `enqueueInboundEventLocked` → `dispatchOnce` 取 pending → 五类丢弃判定 → 触摸/按键两条目标查找 → `dispatchEventLocked` 逐目标 → `prepareDispatchCycleLocked` 入 outbound → `startDispatchCycleLocked` 发布并移入 waitQueue + 登记 ANR → ACK 后 erase，超时则 `onAnrLocked`**。
- 能指出关键分支：816-817（POLICY）、883（APP_SWITCH）、886-887（STALE）、1949（无焦点窗口计时）、3275（timeoutTime）、3434/3436（waitQueue + tracker）、5870（reason）。
- 能完整背出 ANR 链路：native onAnr → `processConnectionUnresponsiveLocked` → JNI 831 → IMS 2929 → `InputManagerCallback` 103 → `AnrController` 88 → `inputDispatchingTimedOut`。
- 能算出「倍率 2 → 10s」这类换算，并说清 STALE 与 ANR 的区别。

---

## 回到专题

读完回到 [`InputDispatcher分发机制.md`](../04_input_dispatcher/InputDispatcher分发机制.md)：

- 第 1.2 节六条「为什么」——用 Stage 2-5 的行号逐条验证三级队列与命令优先。
- 第 2.1-2.6 节——按 Stage 顺序重读；2.6 的 ANR 段请以本文 Stage 6 的「多一跳」为准。
- 第 3.1 节时序图——对照 Stage 5 的六个动作（入队/取/查/发布/移队列/ACK）。
- 第 4 章 Q3/Q5/Q6/Q7/Q8——重点检验丢弃分类、无焦点窗口 ANR、cycle、超时算法、tracker。
- 第 6 章「边界说明」——确认 InputChannel 与 Java ANR 处理的归属。
- 第 8.3 节「版本差异」——与本文卡点 5/6/8/9 对照。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
