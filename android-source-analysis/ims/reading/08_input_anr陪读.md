# 输入 ANR 与超时机制 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/08_input_anr/输入ANR与超时机制.md`](../08_input_anr/输入ANR与超时机制.md)（超时设计、两条分支、面试答案都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：读过 [`04_input_dispatcher陪读.md`](04_input_dispatcher陪读.md)，知道三级队列 `mInboundQueue → outboundQueue → waitQueue`；知道 `Connection` 代表一条 InputChannel；了解 Binder/JNI 回调与 AMS 的 ANR 概念即可，不要求读过 `AnrController`。
> **预计时长**：2.5-3 小时（Stage 1-2 各 25 分钟，Stage 3 约 30 分钟，Stage 4 约 25 分钟，Stage 5 约 35 分钟，Stage 6 约 45 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。本文行号全部由 `ssh aosp-host "grep -n / sed -n"` 实地核出；与专题正文个别行号相差 1 行时以本文为准，原因见「卡点清单」。

**一句话先记住**：输入 ANR 的「判定」完全在 Native 的 `InputDispatcher`：事件投递时把 `timeoutTime = deliveryTime + 5000ms × ro.hw_timeout_multiplier` 塞进 `AnrTracker`，主循环取最早超时唤醒；「归属」才回到 Java，经 `InputManagerService → InputManagerCallback → AnrController → ActivityRecord → AMS` 落到 `AnrHelper.appNotResponding`。

**关键行号速查表**（读码时贴在旁边）：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| 未乘倍率超时常量 | `frameworks/native/libs/input/android/os/IInputConstants.aidl` | 26（=5000）、29、35 |
| 默认超时（乘倍率） | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` | 86-88 |
| 旁支超时 | 同上 | 93 / 95 / 98 / 101 / 106 |
| 计时起点写入 | 同上 | 3273 / 3274 / 3275 |
| 逐连接三级取值 | 同上 | 733-744（741 / 743） |
| 插入 tracker | 同上 | 3435-3436 |
| 主循环取最早 | 同上 | 650-651 / 698-731（715 / 726 / 728 / 729） |
| 连接分支上报 | 同上 | 5849-5882（5855 / 5868-5874 / 5876 / 5878） |
| 无焦点窗口分支 | 同上 | 1945-1955 / 672-691 / 5884-5894（5891） |
| 现场快照 | 同上 | 5908-5921 |
| AnrTracker | `.../dispatcher/AnrTracker.cpp` / `.h` | cpp 26 / 34 / 42 / 58 / 65；h 55 |
| Java 回调入口 | `.../server/input/InputManagerService.java` | 2923 / 2929 / 2937 |
| WMS 转发 | `.../server/wm/InputManagerCallback.java` | 45 / 97 / 103 / 109 |
| token 翻译 | `.../server/wm/AnrController.java` | 48 / 63 / 106 / 127 / 129 |
| Activity 归属 | `.../server/wm/ActivityRecord.java` | 6727-6746 |
| AMS 收口 | `.../server/am/ActivityManagerService.java` | 18003-18038（18014 / 18023 / 18033） |
| 倍率函数 | `源码根目录\system\libbase\include\android-base\properties.h` | 100-102 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant Dispatcher as InputDispatcher
    participant Tracker as AnrTracker
    participant Looper as mLooper
    participant Policy as InputManagerService
    participant Callback as InputManagerCallback
    participant Controller as AnrController
    participant AR as ActivityRecord
    participant AMS as ActivityManagerService
    Dispatcher ->> Dispatcher: 3273 startDispatchCycleLocked 写 deliveryTime
    Dispatcher ->> Dispatcher: 733 getDispatchingTimeoutLocked 三级取值
    Dispatcher ->> Tracker: 3436 insert timeoutTime 与 connectionToken
    Dispatcher ->> Dispatcher: 650 dispatchOnce 调 processAnrsLocked
    Tracker -->> Dispatcher: 715 firstTimeout 取最早超时
    Dispatcher ->> Looper: 651 与 663 取 min 后 pollOnce 休眠
    Looper -->> Dispatcher: 到期唤醒 dispatchOnce
    Dispatcher ->> Dispatcher: 726 标记 responsive 为 false 并在 728 eraseToken
    Dispatcher ->> Dispatcher: 5849 onAnrLocked 复查 waitQueue
    alt waitQueue 已空
        Dispatcher ->> Dispatcher: 5855 打印 has recovered 并返回
    else 仍未完成
        Dispatcher ->> Dispatcher: 5908 updateLastAnrStateLocked 写现场快照
        Dispatcher ->> Policy: 5954 postCommandLocked 回调 notifyWindowUnresponsive
    end
    Policy ->> Callback: 2929 把 pid 包成 OptionalInt 后转发 2937
    Callback ->> Controller: 105 notifyWindowUnresponsive
    Controller ->> AR: 106-129 按 token 翻译后通知 不匹配则按 pid
    AR ->> AMS: 6727 inputDispatchingTimedOut 判断 blameActivityProcess
    AMS ->> AMS: 18006 校验 FILTER_EVENTS 并在 18023 查 isAnrDeferrable
    AMS ->> AMS: 18033 mAnrHelper.appNotResponding
    alt 无焦点窗口分支到期
        Dispatcher ->> Dispatcher: 678 与 685 复核焦点 token 与仍无焦点窗口
        Dispatcher ->> Policy: 5891 notifyNoFocusedWindowAnr
    end
```
**看图要点**：判定全在 Native 的 `AnrTracker` 与 `dispatchOnce` 主循环，Java 只负责把 token/pid 翻译成 Activity 与进程归属；两条分支报之前都要复查。

---

## Stage 1：超时值到底是多少——5000 只是一个「未乘倍率」的基准

**打开**：
- `源码根目录\frameworks\native\libs\input\android\os\IInputConstants.aidl` 行 **20-29**；
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **84-106**；
- `源码根目录\system\libbase\include\android-base\properties.h` 行 **100-102**；
- `源码根目录\frameworks\base\core\java\android\os\InputConstants.java` 行 **20-24**；`源码根目录\frameworks\base\core\java\android\os\Build.java` 行 **1226-1227**。

**先看什么（带着问题）**：
1. AIDL 里这个常量的**准确名字**是什么？值是 5000 还是别的？
2. 注释为什么要求「use 前先乘 `ro.hw_timeout_multiplier`」？
3. Native 的 `HwTimeoutMultiplier()` 读的是哪个属性、默认值多少？
4. Java 侧镜像常量的名字和公式是什么？和 Native 是同一个值吗？
5. `APP_SWITCH_TIMEOUT`、`STALE_EVENT_TIMEOUT` 是不是 ANR 超时？

**答案要点（读完核对）**：
1. 本基线常量名是 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS`（行 26），值 **5000**。**不是** `INPUT_DISPATCHING_TIMEOUT_MILLIS`，按旧名字 grep 会一无所获。
2. 行 23-25 的注释说明这是「未乘倍率」基准，注释还提示 Java 侧有预乘好的 `InputConstants.DEFAULT_DISPATCHING_TIMEOUT_MILLIS`。
3. `HwTimeoutMultiplier()` 在 `properties.h` 行 100-102：`GetIntProperty("ro.hw_timeout_multiplier", 1)`，默认 1。
4. Native 行 86-88：`DEFAULT_INPUT_DISPATCHING_TIMEOUT = milliseconds(5000 × HwTimeoutMultiplier())`；Java 行 21-23：`5000 × Build.HW_TIMEOUT_MULTIPLIER`，而 `HW_TIMEOUT_MULTIPLIER` 在 `Build.java` 行 1226-1227 同样读 `ro.hw_timeout_multiplier`。两边同源。
5. 都不是。行 93 的 `APP_SWITCH_TIMEOUT = 500ms` 用于切换应用时处理积压；行 95 的 `STALE_EVENT_TIMEOUT = 10s × 倍率` 用于丢弃陈旧事件；行 98 的 2s 是慢处理告警；行 101 的 50ms 是拦截回调告警；行 106 的 500ms 是按键等待 motion 的上限。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant AIDL as IInputConstants.aidl
    participant Props as properties.h
    participant Disp as InputDispatcher.cpp
    participant JInput as InputConstants.java
    participant Build as Build.java
    AIDL ->> Disp: 26 UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS 值 5000
    Props ->> Disp: 100-102 HwTimeoutMultiplier 读 ro.hw_timeout_multiplier 默认 1
    Disp ->> Disp: 86-88 5000 乘 HwTimeoutMultiplier 得默认超时
    alt 倍率为 3
        Disp ->> Disp: 默认超时 5000 乘 3 等于 15000ms
    else 倍率为默认 1
        Disp ->> Disp: 默认超时 5000ms
    end
    JInput ->> Build: 1226-1227 读 HW_TIMEOUT_MULTIPLIER
    Build -->> JInput: 同源属性 ro.hw_timeout_multiplier 的值
    JInput ->> JInput: 21-23 5000 乘 Build.HW_TIMEOUT_MULTIPLIER
    Note over Disp, JInput: Native 与 Java 两边同源 默认超时一致
    Disp ->> Disp: 93 APP_SWITCH_TIMEOUT 500ms 用于切换应用 不是 ANR 超时
    Disp ->> Disp: 95 STALE_EVENT_TIMEOUT 10s 乘倍率 与 98 的 2s 慢告警 都不是 ANR 超时
    Disp ->> Disp: 101 的 50ms 拦截告警 与 106 的 500ms 等 motion 上限 也不是 ANR 超时
```
**看图要点**：5000 只是未乘倍率的基准，Native 与 Java 都从 `ro.hw_timeout_multiplier` 取同一个倍率，其余常量是旁支。

**自测问题**：
- 倍率 3 时默认输入 ANR 超时是多少？（答：5000 × 3 = 15000ms。）
- 为什么说「5 秒」这个答案不完整？（答：还要乘倍率，且窗口可覆盖，见 Stage 2。）

---

## Stage 2：计时起点与「逐连接」取值——同一系统不同窗口超时可能不同

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **3260-3280**（`startDispatchCycleLocked` 写时间戳）；
- 同文件 行 **733-744**（`getDispatchingTimeoutLocked`）；
- 同文件 行 **3429-3438**（事件从 outbound 移到 waitQueue 时插入 tracker）。

**先看什么（带着问题）**：
1. `deliveryTime` 和 `timeoutTime` 分别代表什么时刻？哪个是 ANR 的 deadline？
2. `getDispatchingTimeoutLocked` 有哪三条取值路径？优先级如何？
3. monitor 连接为什么用独立值？
4. 事件是不是一入 `waitQueue` 就无条件插入 `AnrTracker`？
5. 正常 `finishInputEvent` 时谁把这条记录删掉？

**答案要点（读完核对）**：
1. 行 3273 `deliveryTime = currentTime` 是「真正放进通道」的时刻，也是计时起点；行 3275 `timeoutTime = currentTime + timeout` 是最晚必须收到回执的 deadline。
2. 行 733-744 三级：先判 `connection->monitor` → 返回 `mMonitorDispatchingTimeout`（行 735-737）；否则找窗口 → `window->getDispatchingTimeout(DEFAULT_INPUT_DISPATCHING_TIMEOUT)`（行 741）；找不到窗口 → 默认值（行 743）。优先级：monitor > 窗口覆盖 > 默认。
3. monitor 是「监听所有事件」的特殊连接，不属于某个窗口，构造时行 557 已把 `mMonitorDispatchingTimeout` 初始化为默认值，后续可被单独调整。
4. 不是。行 3435 `if (connection->responsive)` 为真才在行 3436 插入。已经 ANR 的连接不再重复登记。
5. `finishDispatchCycleLocked` 里行 5803 调 `mAnrTracker.erase(dispatchEntry->timeoutTime, connectionToken)`；连接被移除时行 5757 用 `eraseToken` 清空该连接全部项。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Disp as InputDispatcher.cpp
    participant Conn as Connection
    participant Window as WindowInfo
    participant Tracker as AnrTracker
    Disp ->> Disp: 3273 startDispatchCycleLocked 写 deliveryTime
    Disp ->> Disp: 733 getDispatchingTimeoutLocked 三级取值
    alt connection.monitor 为真
        Disp ->> Conn: 735-737 返回 mMonitorDispatchingTimeout
    else 找到窗口
        Disp ->> Window: 741 调 getDispatchingTimeout 传默认值
        Window -->> Disp: 返回窗口覆盖的超时值
    else 找不到窗口
        Disp ->> Disp: 743 返回 DEFAULT_INPUT_DISPATCHING_TIMEOUT
    end
    Disp ->> Disp: 3275 timeoutTime 等于 currentTime 加 timeout
    Disp ->> Disp: 3435 事件移入 waitQueue 后判断 connection.responsive
    alt responsive 为真
        Disp ->> Tracker: 3436 插入 timeoutTime 与 connectionToken
    else responsive 为假
        Disp ->> Disp: 不重复登记 已 ANR 的连接
    end
    Note over Disp, Tracker: 正常 finishInputEvent 时 finishDispatchCycleLocked 5803 调 erase
    Tracker -->> Disp: 连接被移除时 5757 eraseToken 清空该连接全部项
```
**看图要点**：计时起点是 `deliveryTime` 不是 `eventTime`；超时按连接取 monitor、窗口覆盖、默认三级之一，且只有 `responsive` 连接才登记。

**自测问题**：
- `deliveryTime` 与事件本身的 `eventTime` 是同一个吗？（答：不是，前者是投递时刻，后者是硬件事件发生时刻。）
- 如果窗口覆盖返回 8000ms，而默认是 5000ms，这个窗口的 ANR 超时是多少？（答：8000ms，取窗口值。）

---

## Stage 3：AnrTracker 与主循环——ANR 不是独立线程在轮询

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\AnrTracker.h` 行 **40-56**；
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\AnrTracker.cpp` 行 **26-70**；
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **648-663**、**698-731**。

**先看什么（带着问题）**：
1. 容器为什么是 `multiset<pair<nsecs_t, sp<IBinder>>>` 而不是 `map`？
2. 集合为空时 `firstTimeout()` 返回什么？主循环怎么处理这个值？
3. `dispatchOnce` 是如何把「ANR 唤醒时间」并进 `pollOnce` 的？
4. `processAnrsLocked` 里两条计时源谁先判？
5. 到期后做了哪三件事才调用 `onAnrLocked`？

**答案要点（读完核对）**：
1. `.h` 行 55 是 `std::multiset<std::pair<nsecs_t, sp<IBinder>>>`。注释（行 46-54）说明同连接、同时间戳但不同序列号可能并存，`map` 会拒绝重复 key；有序集合让取最早是 O(1)。
2. cpp 行 59-60 空集合返回 `std::numeric_limits<nsecs_t>::max()`；主循环行 651 用 `std::min` 合并，最大值自然被忽略。
3. 行 650 `nextAnrCheck = processAnrsLocked()`，行 651 `nextWakeupTime = std::min(nextWakeupTime, nextAnrCheck)`，行 663 `mLooper->pollOnce(timeoutMillis)`。ANR 检查复用 dispatcher 自己的 looper 休眠，没有额外线程。
4. 行 702-711 先判无焦点窗口计时；行 715 再与 `mAnrTracker.firstTimeout()` 取 min。无焦点窗口分支到期会直接返回 `LONG_LONG_MIN`（行 707），要求立即再跑一轮。
5. 行 721 按 `firstToken()` 找连接；行 726 `connection->responsive = false`；行 728 `eraseToken` 移除该连接全部项；行 729 `onAnrLocked(connection)`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Disp as InputDispatcher.cpp
    participant Tracker as AnrTracker
    participant Looper as mLooper
    Disp ->> Tracker: cpp 59-60 firstTimeout 空集合返回 numeric_limits max
    Disp ->> Disp: 650 processAnrsLocked 先判无焦点窗口 702-711
    alt 无焦点窗口到期
        Disp ->> Disp: 707 返回 LONG_LONG_MIN 要求立即再跑一轮
    else 尚未到期
        Disp ->> Tracker: 715 与 mAnrTracker.firstTimeout 取 min
    end
    Disp ->> Disp: 651 nextWakeupTime 用 std min 合并
    Disp ->> Looper: 663 pollOnce timeoutMillis 休眠
    Note over Disp, Looper: ANR 检查复用 dispatcher 自己的 looper 没有额外线程
    Looper -->> Disp: 唤醒后进入 dispatchOnce
    Disp ->> Tracker: 721 按 firstToken 找连接
    Disp ->> Disp: 726 connection.responsive 置 false
    Disp ->> Tracker: 728 eraseToken 移除该连接全部项
    Disp ->> Disp: 729 onAnrLocked connection
    Note over Tracker: h 55 容器为 multiset 同连接同时间戳可并存 insert 与 erase 为 O log n eraseToken 为 O n
```
**看图要点**：`AnrTracker` 不另起线程，最早超时并进 `pollOnce` 的唤醒时间；到期后先标记 `responsive=false`、清项，再 `onAnrLocked`。

**自测问题**：
- `insert`/`erase` 与 `eraseToken` 的复杂度分别是什么？（答：O(log n) 与 O(n)。）
- 如果 `firstTimeout()` 返回最大值，`pollOnce` 会怎样？（答：`std::min` 后仍是原唤醒时间，不会因 ANR 提前醒。）

---

## Stage 4：手工演算一次超时时刻（本路线必做）

**打开**：不需要新文件，只用 Stage 1-3 的公式与行号。建议在纸上画一条时间轴。

**公式**：
```
timeout(connection) = monitor ? mMonitorDispatchingTimeout
                    : window   ? window->getDispatchingTimeout(5000ms × mult)
                    : 5000ms × mult
deadline = deliveryTime + timeout(connection)
```

**演算 A（默认值）**：`ro.hw_timeout_multiplier = 2`。
- 基准 = 5000 × 2 = **10000ms**（行 86-88）。
- 事件在 `deliveryTime = 1,000ms` 投递（行 3273），窗口无覆盖。
- `timeoutTime = 1,000 + 10,000 = 11,000ms`（行 3275）。
- 若应用在 `10,500ms` 调 `finishInputEvent`，行 5803 `erase` 掉，**不报 ANR**。
- 若到 `11,000ms` 仍未回执，行 715 取到最早超时，行 726-729 标记并上报。

**演算 B（窗口覆盖）**：同一倍率 2，但该窗口 `getDispatchingTimeout` 返回 **8000ms**（行 741）。
- 事件在 `deliveryTime = 2,000ms` 投递。
- `timeoutTime = 2,000 + 8,000 = 10,000ms`。
- 同系统另一窗口仍按 10000ms 基准算，deadline 会不同——这就是「逐连接计算」的直接体现。

**演算 C（无焦点窗口，独立计时器）**：
- `t = 1,500ms` 发现「有焦点应用、无焦点窗口」，应用覆盖超时 5000ms（行 1947-1949）→ `mNoFocusedWindowTimeoutTime = 6,500ms`。
- `t = 3,000ms` 用户切到另一应用：到期时行 678 发现焦点应用 token 已变 → 放弃上报。
- 若 `t = 5,500ms` 窗口出现并 `resetNoFocusedWindowTimeoutLocked`（行 1843-1850）→ 计时清空，同样不报。

**倍率速查**：

| 倍率 `ro.hw_timeout_multiplier` | 默认基准 | 常见场景 |
|---|---|---|
| 1 | 5000ms | 常规真机 |
| 2 | 10000ms | 慢设备 / 调试 |
| 3 | 15000ms | 模拟器 |

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Timeline as 时间轴
    participant Formula as 超时公式
    participant Tracker as AnrTracker
    participant App as 应用
    Timeline ->> Formula: 演算 A 取 ro.hw_timeout_multiplier 等于 2
    Formula ->> Formula: 基准 5000 乘 2 等于 10000ms 行 86-88
    Timeline ->> Formula: deliveryTime 等于 1000ms 且窗口无覆盖
    Formula ->> Formula: timeoutTime 等于 1000 加 10000 等于 11000ms 行 3275
    alt 应用在 10500ms 调 finishInputEvent
        App ->> Tracker: finishDispatchCycleLocked 5803 erase 掉记录
        Tracker -->> Formula: 不报 ANR
    else 到 11000ms 仍未回执
        Tracker ->> Formula: 715 取到最早超时 726-729 标记并上报
    end
    Timeline ->> Formula: 演算 B 窗口覆盖返回 8000ms 且 deliveryTime 等于 2000ms
    Formula ->> Timeline: 741 取窗口值 得 timeoutTime 等于 10000ms
    Timeline ->> Formula: 演算 C t 等于 1500ms 有焦点应用无焦点窗口 覆盖 5000ms
    Formula ->> Timeline: 1947-1949 得到期 6500ms 切应用或窗口出现即清空
    Formula ->> Formula: 倍率速查 1 得 5000ms 2 得 10000ms 3 得 15000ms
```
**看图要点**：deadline 恒等于 `deliveryTime` 加逐连接 timeout；同一系统不同窗口可算出不同 deadline，无焦点窗口另有独立计时器。

**自测问题**：
- 倍率 3、窗口无覆盖、`deliveryTime = 700ms`，deadline 是多少？（答：700 + 15000 = 15700ms。）
- 为什么「已到 deadline」不等于「一定报 ANR」？（答：还有 Stage 5 的复查与二次确认。）

---

## Stage 5：两条上报分支与现场快照——报之前还要复查

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **5849-5894**（两个 `onAnrLocked` 重载）；
- 同文件 行 **5908-5921**（`updateLastAnrStateLocked` 写快照）、**5949-5956**（`sendWindowUnresponsiveCommandLocked`）、**5973-5990**（连接 → pid）；
- 同文件 行 **1939-1965**（无焦点窗口启动）、**672-691**（到期二次确认）、**1843-1850**（reset）。

**先看什么（带着问题）**：
1. 连接分支在报 ANR 前为什么先看 `waitQueue.empty()`？
2. `reason` 里的 `Waited Nms` 中 N 怎么算？为什么取 `waitQueue` 最早 entry？
3. 「Input Dispatcher State at time of last ANR」是实时状态还是快照？
4. 无焦点窗口分支到期后做了哪两次复核？
5. 两条分支分别回调 policy 的哪个方法？

**答案要点（读完核对）**：
1. 行 5855-5859：`waitQueue.empty()` 就打印「has recovered」并返回。注释（行 5853-5854）说明 policy 可能延长过超时，事件可能在计时与检查之间完成了。
2. 行 5868 取 `waitQueue.begin()`，行 5869 `currentWait = now() - oldestEntry->deliveryTime`，行 5870-5874 拼进 reason。注释（行 5860-5867）解释：窗口超时值可能中途变化，但应用通常线性处理事件，报最早的最有意义。
3. 是快照。行 5908 起先清空 `mLastAnrState`，写 `ANR` / `Time` / `Reason` / `Window`，再 `dumpDispatchStateLocked` 追加完整状态；`dumpsys input` 只是把这份快照输出来。
4. 行 678 核对焦点应用 token 是否仍是当初等待的那个；行 685-689 核对是否仍无焦点窗口。任一不满足就放弃（行 682 / 688）。
5. 连接分支经 `processConnectionUnresponsiveLocked`（行 5973）→ `sendWindowUnresponsiveCommandLocked`（行 5949）→ `mPolicy->notifyWindowUnresponsive`（行 5954）；无焦点窗口分支行 5891 `mPolicy->notifyNoFocusedWindowAnr`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Disp as InputDispatcher.cpp
    participant WaitQ as waitQueue
    participant State as mLastAnrState
    participant Policy as InputPolicy
    Disp ->> Disp: 5849 onAnrLocked 进入连接分支
    alt waitQueue 为空
        Disp ->> Disp: 5855-5859 打印 has recovered 并 return
    else waitQueue 非空
        Disp ->> WaitQ: 5868 取 begin 最早 entry
        Disp ->> Disp: 5869 currentWait 等于 now 减 deliveryTime 拼进 reason
        Disp ->> State: 5908-5921 清空后写 ANR Time Reason Window 并追加完整状态
        Disp ->> Disp: 5973 processConnectionUnresponsiveLocked 到 5949 连接转 pid
        Disp ->> Policy: 5954 postCommandLocked 回调 notifyWindowUnresponsive
    end
    alt 无焦点窗口分支到期
        Disp ->> Disp: 678 复核焦点应用 token 与 685 复核仍无焦点窗口
        Disp ->> Policy: 5891 notifyNoFocusedWindowAnr
    end
    Note over State: dumpsys input 只输出这份快照 不是命令执行时的实时状态
    Note over Policy: 两条分支都在 scoped_unlock 后回调 避免持锁跨进程
```
**看图要点**：报告前先复查能否恢复；连接分支取 `waitQueue` 最早 entry 算等待时长并写快照；两类回调都放到解锁之后。

**自测问题**：
- 连接已恢复但 tracker 已到期，会发生什么？（答：行 5855 复查直接 return，不报。）
- 现场快照与 `/data/anr` traces 是同一份数据吗？（答：不是，快照是 dispatcher 状态，traces 是 Java 栈。）

---

## Stage 6：Java 回传链——Native 只负责「发现」，Java 负责「归谁」

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\input\InputManagerService.java` 行 **2918-2942**、**3287-3330**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputManagerCallback.java` 行 **45-112**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\AnrController.java` 行 **48-78**、**106-143**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityRecord.java` 行 **6727-6746**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 **18003-18038**。

**先看什么（带着问题）**：
1. `InputManagerService.notifyWindowUnresponsive` 把 pid 包装成什么类型？为什么？
2. `InputManagerCallback` 做判断吗？它属于哪个包？
3. `AnrController` 如何把 token 翻译成「该骂哪个进程」？找不到 Activity 时怎么办？
4. `ActivityRecord.inputDispatchingTimedOut` 在什么情况下按窗口 pid 上报？
5. AMS 最终做了哪几件事？本基线哪一行是 MTK 定制？

**答案要点（读完核对）**：
1. 行 2929-2933 把 `pid` 包成 `OptionalInt.of(pid)`（无效则 `OptionalInt.empty()`）再交给 `mWindowManagerCallbacks`，让「pid 未知」与「pid 为 0」区分开。
2. 不判断，只转发。行 45 声明 `final class InputManagerCallback implements InputManagerService.WindowManagerCallbacks`，位于 `com.android.server.wm` 包；行 105 直接调 `mService.mAnrController.notifyWindowUnresponsive(...)`。
3. 类注释（行 43-47）说明职责是 token/pid → `ProcessRecord`。行 106-129：`getInputTargetFromToken` 找 `WindowState`/`pid`；`windowState.mInputChannelToken == inputToken` 时取 `mActivityRecord`，否则按 pid 上报（行 129）。
4. `ActivityRecord` 行 6734-6736 判断 `blameActivityProcess`：Activity 有进程且（`app.getPid() == windowPid` 或 `windowPid == INVALID_PID`）才归 Activity 进程；否则走行 6745 的按 pid 通用入口。
5. AMS 行 18006 校验 `FILTER_EVENTS` 权限；行 18012-18014 拼 annotation；行 18019 调试中直接返回；行 18023-18024 是 **MTK 定制** `mAnrManager.isAnrDeferrable()`，可延后；行 18033 交 `mAnrHelper.appNotResponding`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IMS as InputManagerService
    participant Callback as InputManagerCallback
    participant Controller as AnrController
    participant AR as ActivityRecord
    participant AMS as ActivityManagerService
    participant Helper as AnrHelper
    IMS ->> IMS: 2923 notifyWindowUnresponsive 并在 2929 把 pid 包装为 OptionalInt
    IMS ->> Callback: 2937 经 mWindowManagerCallbacks 转发
    Callback ->> Controller: 105 notifyWindowUnresponsive 只转发不判断
    Controller ->> Controller: 106-129 getInputTargetFromToken 查 WindowState 与 pid
    alt windowState.mInputChannelToken 等于 inputToken
        Controller ->> AR: 取 mActivityRecord 按 Activity 上报
    else token 不匹配
        Controller ->> AR: 129 按窗口 pid 上报
    end
    AR ->> AR: 6734-6736 判断 blameActivityProcess 与 windowPid
    alt 归 Activity 进程
        AR ->> AMS: 6727 inputDispatchingTimedOut
    else 嵌入窗口按 pid
        AR ->> AMS: 6745 按 pid 通用入口
    end
    AMS ->> AMS: 18006 校验 FILTER_EVENTS 并在 18012-18014 拼 annotation
    alt isAnrDeferrable 为真
        AMS ->> AMS: 18023-18024 MTK 定制 延后处理
    end
    AMS ->> Helper: 18033 mAnrHelper.appNotResponding
```
**看图要点**：`OptionalInt` 区分 pid 未知与 pid 为 0；`AnrController` 先按 token 找 Activity，不匹配再按 pid；AMS 末尾的 `isAnrDeferrable` 是 MTK 分支。

**自测问题**：
- 嵌入窗口（另一个进程往本 Activity 加窗）超时，会骂 Activity 进程还是窗口进程？（答：按窗口 pid 走行 129。）
- AOSP 原版有 `isAnrDeferrable` 吗？（答：没有，是本基线厂商分支。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **常量名陷阱**：本基线是 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS`（`IInputConstants.aidl` 行 26，值 5000）。不要写、也不要搜 `INPUT_DISPATCHING_TIMEOUT_MILLIS`。
2. **5000 不是最终值**：有效超时是 `5000 × ro.hw_timeout_multiplier`（行 86-88），窗口还可覆盖（行 741），monitor 另有一套（行 735-737）。
3. **判定不在 AMS**：Native 掌握 `waitQueue`/`deliveryTime`/焦点句柄；AMS 只是回调终点。别把「AMS 的 5 秒」当输入 ANR 的源头。
4. **两套独立计时器**：`mAnrTracker`（multiset）与 `mNoFocusedWindowTimeoutTime`（optional）互不替代；无焦点窗口分支还有 token + 仍无窗口的双重复核（行 678 / 685）。
5. **last ANR 是快照**：`updateLastAnrStateLocked`（行 5908-5921）在 ANR 时拍下，`dumpsys input` 才输出；不是命令执行时的实时状态。
6. **InputManagerCallback 在 `wm/` 包**（行 45），不在 `input/`。按旧路径查找会扑空。
7. **回调节奏**：两条分支都用 `postCommandLocked` 在 `scoped_unlock` 后回调（行 5889-5893、5952-5956），避免持锁跨进程；定制时不要把 Java 回调搬回锁内。
8. **MTK 分支**：`ActivityManagerService.java` 行 18023-18024 的 `isAnrDeferrable()` 是本基线新增，AOSP 没有；跨版本对比必须注明。
9. **旁支不是 ANR**：`APP_SWITCH_TIMEOUT`（500ms，行 93）、`STALE_EVENT_TIMEOUT`（10s×倍率，行 95）、`SLOW_EVENT_PROCESSING_WARNING_TIMEOUT`（2s，行 98）都不是输入 ANR 超时。
10. **行号 1 行偏移**：专题正文按方法名给行号，本文按实际语句给；例如 `onAnrLocked` 专题写 5849、本文实测方法定义也在 5849，但内部语句相差 1-2 行，属正常，读码以方法名对齐即可。

---

## 通关标准

- 能用自己的话讲完整链：**投递写 `timeoutTime` → 插入 `AnrTracker` → `dispatchOnce` 取最早 → 到期标记 `responsive=false` → `onAnrLocked` 复查 → policy 回调 → `AnrController` 翻译 → `ActivityRecord` 归属 → `AMS.inputDispatchingTimedOut` → `AnrHelper`**。
- 能在源码里指出四个关键分支：三级超时取值（733-744）、两条计时源（702-715）、连接恢复复查（5855）、无焦点窗口双重复核（678/685）。
- 能独立完成 Stage 4 的三种演算，并解释「为什么 deadline 到了还可能不报」。
- 能回答全部自测问题，尤其是「常量准确名字」和「MTK 分支在哪一行」。

---

## 回到专题

读完回到 [`输入ANR与超时机制.md`](../08_input_anr/输入ANR与超时机制.md)：

- 第 1 章「功能说明与设计理念」——对照 Stage 1-3，核对「为什么用 multiset」「为什么判定在 Native」。
- 第 2 章 2.1-2.7——逐段对照本文 Stage 1-6 的真实行号；2.4 的演算可与 Stage 4 互相校验。
- 第 3 章「执行流程」——用时序图复核「连接无响应」与「无焦点窗口」两条线。
- 第 4 章 Q1/Q2/Q3/Q4/Q10——检验能否不看答案说出常量名、multiset 理由、两条分支、防误报检查。
- 第 8 章 8.3「版本差异」——重点看 `AnrController`、`InputManagerCallback` 包名、MTK `isAnrDeferrable`。
- 相邻专题：事件派发见 `ims/04_input_dispatcher`，应用回执见 `ims/07_app_receive`，延迟统计复用本超时基准见 `ims/10_latency_perf`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
