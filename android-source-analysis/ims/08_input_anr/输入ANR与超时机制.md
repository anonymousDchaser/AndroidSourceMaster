# 输入ANR与超时机制（功能 08）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **源码基线**：`源码根目录`（本机真实 Android 源码树，含 MTK 平台定制）
>
> **核心文件清单**
>
> | 作用 | 路径（相对 AOSP 源码根目录） |
> | --- | --- |
> | ANR 定时器容器 | `frameworks/native/services/inputflinger/dispatcher/AnrTracker.cpp` / `.h` |
> | 超时判定与回调发起 | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` |
> | 未乘倍率的超时常量 | `frameworks/native/libs/input/android/os/IInputConstants.aidl` |
> | Java 侧已乘倍率镜像 | `frameworks/base/core/java/android/os/InputConstants.java` |
> | Native → Java 回调桥 | `frameworks/base/services/core/java/com/android/server/input/InputManagerService.java` |
> | WMS 回调接收者 | `frameworks/base/services/core/java/com/android/server/wm/InputManagerCallback.java` |
> | token/pid → 进程归属 | `frameworks/base/services/core/java/com/android/server/wm/AnrController.java` |
> | Activity 归属判定 | `frameworks/base/services/core/java/com/android/server/wm/ActivityRecord.java` |
> | ANR 最终入口 | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` |
> | 每进程超时覆盖 | `frameworks/base/services/core/java/com/android/server/wm/WindowProcessController.java` |
>
> **一句话摘要**：输入 ANR 的判定完全在 Native 的 `InputDispatcher`：事件发出时把 `timeoutTime` 塞进 `AnrTracker` 的有序 `multiset`，主循环取最小值唤醒检查；「连接超时未回执」与「有焦点应用但无焦点窗口」两条分支分别经 `mPolicy` 回调 Java，由 `AnrController` 把 token/pid 翻译成 `ProcessRecord`，最终落到 `AMS.inputDispatchingTimedOut` → `AnrHelper.appNotResponding`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

输入 ANR 回答的是：**应用收到输入事件后，为什么超过一定时间没有 `finishInputEvent`，系统如何发现并起诉它**。它是 AMS 四类 ANR（Service / 广播 / 输入 / ContentProvider）中最特殊的一类——**判定者不是 AMS，而是 Native 的 `InputDispatcher`**。

三个独有特征：① 计时起点是「事件投递时刻」（`InputDispatcher.cpp` 行 3273），而非消息入队时刻；② 超时值可逐窗口覆盖（行 741）；③ 有两条独立触发路径——连接无响应（行 698-731）与无焦点窗口（行 672-691、1939-1965）。

### 1.2 为什么（Why）

1. **用 `multiset` 换掉 O(n) 扫描**：`AnrTracker.h` 行 46-55 说明有序集合让 `firstTimeout()` 直接取 `begin()->first`（`AnrTracker.cpp` 行 58-63），插入/删除 O(log n)、取最早 O(1)。
2. **必须允许重复键**：`AnrTracker.h` 行 52-54 指出同连接、同时间戳但不同序列号是可能的，所以不能用 `map`，`erase()` 也只删一个匹配项（`AnrTracker.cpp` 行 34-40）。
3. **超时逐连接计算**：`getDispatchingTimeoutLocked`（行 733-744）优先问 window，monitor 用独立值（行 735-737），只有兜底才用默认值。
4. **无焦点窗口单独计时**：行 1939-1943 注释直言这是 compatibility behavior，Input 并不知道应用是否**应该**有焦点窗口，只能等一段时间再报。
5. **判定必须在 Native**：只有 dispatcher 同时掌握 `waitQueue`、`deliveryTime` 和焦点状态；Java 侧 `AnrController` 类注释（行 43-47）明确它只负责「把 token 翻译成 AMS 能指控的进程」。
6. **超时乘倍率**：`IInputConstants.aidl` 行 23-26 要求乘 `ro.hw_timeout_multiplier`；Native 用 `HwTimeoutMultiplier()`（行 87-88），Java 用 `Build.HW_TIMEOUT_MULTIPLIER`（`InputConstants.java` 行 21-23）。
7. **报 ANR 前复查**：`onAnrLocked` 行 5855-5859 发现 `waitQueue` 已空就不报——policy 可以延长超时，事件可能已完成。

### 1.3 怎么做（How）

一句话：**投递时记录 `timeoutTime` → 插入 `AnrTracker` → 主循环按最早超时唤醒 → 区分两条分支 → 保存现场到 `mLastAnrState` → 经 policy 回调 Java → `AnrController` 翻译归属 → `AMS.inputDispatchingTimedOut` → `AnrHelper.appNotResponding`**。细节见第 2、3、7 章。

### 1.4 输入相关超时常量（实测）

| 常量 | 值 | 文件与行号 | 用途 |
| --- | --- | --- | --- |
| `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS` | `5000` | `IInputConstants.aidl` 行 26 | 未乘倍率基准 |
| `DEFAULT_INPUT_DISPATCHING_TIMEOUT` | `5000 × HwTimeoutMultiplier()` | `InputDispatcher.cpp` 行 86-88 | **输入 ANR 超时** |
| `APP_SWITCH_TIMEOUT` | `500ms`（行 93） | `InputDispatcher.cpp` | 切换应用时处理积压 |
| `STALE_EVENT_TIMEOUT` | `10s × 倍率`（行 95） | `InputDispatcher.cpp` | 陈旧事件 |
| `SLOW_EVENT_PROCESSING_WARNING_TIMEOUT` | `2s`（行 98） | `InputDispatcher.cpp` | 慢处理告警（非 ANR） |
| `SLOW_INTERCEPTION_THRESHOLD` | `50ms`（行 101） | `InputDispatcher.cpp` | 拦截慢告警 |
| `KEY_WAITING_FOR_EVENTS_TIMEOUT` | `500ms`（行 106） | `InputDispatcher.cpp` | 按键等待未处理 motion |
| `INSTRUMENTATION_KEY_DISPATCHING_TIMEOUT_MILLIS` | `60s` | `ActivityTaskManagerService.java` 行 312 | instrumentation 覆盖 |
| `INJECTION_TIMEOUT_MILLIS` | `30s` | `InputManagerService.java` 行 322 | 事件注入（见 `09_`） |

> 面试只答「5 秒」不完整：应说 `5000 × HwTimeoutMultiplier()`，且窗口可覆盖。

---

## 2. 核心代码剖析

### 2.0 总览：输入 ANR 的两条分支

```mermaid
flowchart TD
    A["事件投递 startDispatchCycleLocked"] --> B["计算 timeoutTime 行3275"]
    B --> C["插入 AnrTracker multiset 行3436"]
    C --> D["dispatchOnce 取 firstTimeout 行650"]
    D --> E{"哪条分支到期"}
    E -->|waitQueue 有超时项| F["processAnrsLocked 行698"]
    E -->|无焦点窗口计时到期| G["processNoFocusedWindowAnrLocked 行672"]
    F --> H["onAnrLocked connection 行5849"]
    G --> I["onAnrLocked application 行5884"]
    H --> J["notifyWindowUnresponsive 行5954"]
    I --> K["notifyNoFocusedWindowAnr 行5891"]
    J --> L["Java AnrController 翻译归属"]
    K --> L
    L --> M["AMS inputDispatchingTimedOut 行18003"]
    M --> N["AnrHelper 异步收集"]
```

**知识点评述**：2.1-2.7 沿「常量 → 时间戳 → AnrTracker → 主循环 → 两条分支 → Java 回传」展开。抓住两条分界线：**Native 判定、Java 归属**；**连接超时与无焦点窗口是两套独立计时器**。

### 2.1 超时源头：5000 与倍率乘法

`源码根目录\frameworks\native\libs\input\android\os\IInputConstants.aidl` 行 20-26 + `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 84-101

```cpp
// 行 20-26：IInputConstants.aidl，未乘倍率的输入派发超时
/** @hide */
interface IInputConstants
{
    // This should be multiplied by the value of the system property ro.hw_timeout_multiplier before
    // use. A pre-multiplied constant is available in Java in
    // android.os.InputConstants.DEFAULT_DISPATCHING_TIMEOUT_MILLIS.
    const int UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS = 5000; // 5 seconds
    const int INVALID_BATTERY_CAPACITY = -1;                                  // 行 29
}
// 行 84-101：InputDispatcher.cpp，默认派发超时与旁支常量
// Default input dispatching timeout if there is no focused application or paused window
// from which to determine an appropriate dispatching timeout.
const std::chrono::duration DEFAULT_INPUT_DISPATCHING_TIMEOUT = std::chrono::milliseconds(
        android::os::IInputConstants::UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS *
        HwTimeoutMultiplier());                       // 行 86-88：乘倍率
constexpr nsecs_t APP_SWITCH_TIMEOUT = 500 * 1000000LL; // 0.5sec 行 93
const std::chrono::duration STALE_EVENT_TIMEOUT = std::chrono::seconds(10) * HwTimeoutMultiplier(); // 行 95
constexpr nsecs_t SLOW_EVENT_PROCESSING_WARNING_TIMEOUT = 2000 * 1000000LL; // 2sec 行 98
constexpr std::chrono::milliseconds SLOW_INTERCEPTION_THRESHOLD = 50ms;    // 行 101
```

**逐段讲解**：AIDL 的 5000 是原始值，注释明确要求乘 `ro.hw_timeout_multiplier`；Native 在文件顶部乘好存成 `DEFAULT_INPUT_DISPATCHING_TIMEOUT`，后续 fallback 都引用它。Java 侧 `InputConstants.java` 行 21-23 做同样乘法，供 AMS 查询。

| 倍率 | 默认 ANR 超时 | 场景 |
| --- | --- | --- |
| 1 | 5000 ms | 常规真机 |
| 2 | 10000 ms | 慢设备 |
| 3 | 15000 ms | 模拟器 |

> **演算**：`timeout = 5000 × HwTimeoutMultiplier()`。倍率 3 → 15000ms。若窗口覆盖返回 8000ms，则该窗口实际超时是 8000ms——这解释了同一系统不同窗口 ANR 时间可能不同。

### 2.2 时间戳写入：投递时刻 + 逐连接超时

`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp`

```cpp
// 行 3271-3276：startDispatchCycleLocked 投递前写时间戳
while (connection->status == Connection::Status::NORMAL && !connection->outboundQueue.empty()) {
    DispatchEntry* dispatchEntry = connection->outboundQueue.front();
    dispatchEntry->deliveryTime = currentTime;                       // 行 3273：计时起点
    const std::chrono::nanoseconds timeout = getDispatchingTimeoutLocked(connection);  // 行 3274
    dispatchEntry->timeoutTime = currentTime + timeout.count();      // 行 3275：deadline
```

```cpp
// 行 733-744：超时值三级取值
std::chrono::nanoseconds InputDispatcher::getDispatchingTimeoutLocked(
        const sp<Connection>& connection) {
    if (connection->monitor) {
        return mMonitorDispatchingTimeout;       // 行 735-737：monitor 独立值
    }
    const sp<WindowInfoHandle> window =
            getWindowHandleLocked(connection->inputChannel->getConnectionToken());
    if (window != nullptr) {
        return window->getDispatchingTimeout(DEFAULT_INPUT_DISPATCHING_TIMEOUT);  // 行 741：覆盖
    }
    return DEFAULT_INPUT_DISPATCHING_TIMEOUT;    // 行 743：兜底
}
```

**逐段讲解**：第一段是 ANR 计时的唯一写入点：`deliveryTime` 记「真正放进通道的时刻」，`timeoutTime` 是「最晚必须收到 finish 的时刻」。第二段说明超时不固定：monitor 用 `mMonitorDispatchingTimeout`（构造时行 557 也赋默认值），窗口可覆盖，拿不到窗口才用默认值。事件从 `outboundQueue` 移到 `waitQueue` 时才插入 tracker（行 3429-3438），且仅当 `connection->responsive` 为真（行 3435）。

| connection | 取值来源 | 行号 |
| --- | --- | --- |
| monitor | `mMonitorDispatchingTimeout` | 735-737 |
| 普通窗口 | `window->getDispatchingTimeout(...)` | 738-742 |
| 无窗口 | 默认值 | 743 |

> **演算**：`currentTime = 1,000,000,000ns`，窗口覆盖 8000ms → `timeoutTime = 1,008,000,000ns`。若到该时刻 `waitQueue` 仍有此 entry，即命中 ANR。

### 2.3 AnrTracker：O(1) 找下一个超时

`源码根目录\frameworks\native\services\inputflinger\dispatcher\AnrTracker.h`

```cpp
// 行 45-55：为什么用 multiset
private:
    // Optimization: use a multiset to keep track of the event timeouts. When an event is sent
    // to the InputConsumer, we add an entry to this structure. We look at the smallest value to
    // determine if any of the connections is unresponsive, and to determine when we should wake
    // next for the future ANR check.
    // We must use a multi-set, because it is plausible (although highly unlikely) to have entries
    // from the same connection and same timestamp, but different sequence numbers.
    std::multiset<std::pair<nsecs_t /*timeoutTime*/, sp<IBinder> /*connectionToken*/>> mAnrTimeouts;
```

`源码根目录\frameworks\native\services\inputflinger\dispatcher\AnrTracker.cpp`

```cpp
// 行 26-67：插入、删除、按 token 全删、取最早
void AnrTracker::insert(nsecs_t timeoutTime, sp<IBinder> token) {
    mAnrTimeouts.insert(std::make_pair(timeoutTime, std::move(token)));
}
/**
 * Erase a single entry only. If there are multiple duplicate entries
 * (same time, same connection), then only remove one of them.
 */
void AnrTracker::erase(nsecs_t timeoutTime, const sp<IBinder>& token) {
    auto pair = std::make_pair(timeoutTime, token);
    auto it = mAnrTimeouts.find(pair);
    if (it != mAnrTimeouts.end()) {
        mAnrTimeouts.erase(it);
    }
}
void AnrTracker::eraseToken(const sp<IBinder>& token) {
    for (auto it = mAnrTimeouts.begin(); it != mAnrTimeouts.end();) {
        if (it->second == token) {
            it = mAnrTimeouts.erase(it);
        } else {
            ++it;
        }
    }
}
nsecs_t AnrTracker::firstTimeout() const {
    if (mAnrTimeouts.empty()) {
        return std::numeric_limits<nsecs_t>::max();   // 空时 LONG_LONG_MAX
    }
    return mAnrTimeouts.begin()->first;               // O(1)
}
const sp<IBinder>& AnrTracker::firstToken() const {
    return mAnrTimeouts.begin()->second;
}
```

**逐段讲解**：容器按 `pair<timeoutTime, token>` 字典序排列，时间小的在前。`insert` 打包插入；`erase` 只删 `find` 到的一个元素，正是为兼容重复项；`eraseToken`（行 42-50）遍历删掉某连接的全部项。`firstTimeout()` 空时返回 `numeric_limits<nsecs_t>::max()`，让主循环的 `std::min` 自然忽略它。

| 操作 | 复杂度 | 行号 |
| --- | --- | --- |
| `insert` / `erase` | O(log n) | 26-28 / 34-40 |
| `eraseToken` | O(n) | 42-50 |
| `firstTimeout` / `firstToken` | O(1) | 58-67 |

> **集合演算**：插入 `(1000,A)`、`(1500,B)`、`(1200,A)` → 排序 `[(1000,A),(1200,A),(1500,B)]`。① `firstTimeout()=1000`、`firstToken()=A`；② `erase(1000,A)` → 最早变 1200；③ `eraseToken(A)` → 最早变 1500；④ `clear()` → 返回 `LONG_LONG_MAX`。

### 2.4 主循环判定：processAnrsLocked

`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp`

```cpp
// 行 648-663：dispatchOnce 把 ANR 检查并入唤醒时间
const nsecs_t nextAnrCheck = processAnrsLocked();        // 行 650
nextWakeupTime = std::min(nextWakeupTime, nextAnrCheck);  // 行 651
nsecs_t currentTime = now();
int timeoutMillis = toMillisecondTimeoutDelay(currentTime, nextWakeupTime);
mLooper->pollOnce(timeoutMillis);                        // 行 663
```

```cpp
// 行 698-730：processAnrsLocked 主体（节选）
nsecs_t InputDispatcher::processAnrsLocked() {
    const nsecs_t currentTime = now();
    nsecs_t nextAnrCheck = LONG_LONG_MAX;
    if (mNoFocusedWindowTimeoutTime.has_value() && mAwaitedFocusedApplication != nullptr) {
        if (currentTime >= *mNoFocusedWindowTimeoutTime) {
            processNoFocusedWindowAnrLocked();           // 行 704
            mAwaitedFocusedApplication.reset();
            mNoFocusedWindowTimeoutTime = std::nullopt;
            return LONG_LONG_MIN;                        // 立即再跑一轮
        } else { nextAnrCheck = *mNoFocusedWindowTimeoutTime; }
    }
    nextAnrCheck = std::min(nextAnrCheck, mAnrTracker.firstTimeout());  // 行 715
    if (currentTime < nextAnrCheck) { return nextAnrCheck; }             // 行 716-718
    sp<Connection> connection = getConnectionLocked(mAnrTracker.firstToken());  // 行 721
    if (connection == nullptr) { return nextAnrCheck; }
    connection->responsive = false;                                      // 行 726
    mAnrTracker.eraseToken(connection->inputChannel->getConnectionToken());  // 行 728
    onAnrLocked(connection);                                              // 行 729
    return LONG_LONG_MIN;
}
```

**逐段讲解**：ANR 检查不是独立线程轮询，而是复用 dispatcher 主 looper 的休眠时间：每次循环取 ANR 唤醒时间与原唤醒时间的 `std::min`（行 650-651）。函数内先处理优先级更高的无焦点窗口计时（行 702-712），再取两个计时源更早者（行 715）。到期后按 `firstToken()` 找连接、标记 `responsive=false`、移除该连接所有项、调用 `onAnrLocked`。

| 步骤 | 动作 | 行号 |
| --- | --- | --- |
| 1 | 无焦点窗口计时优先判断 | 702-712 |
| 2 | 与 `firstTimeout()` 取 min | 715 |
| 3 | 未到期则原样返回 | 716-718 |
| 4 | 到期则标记 + 移除 + 上报 | 721-729 |

### 2.5 分支一：连接无响应 onAnrLocked(connection)

`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp`

```cpp
// 行 5849-5882：连接超时的最终判定
void InputDispatcher::onAnrLocked(const sp<Connection>& connection) {
    if (connection == nullptr) { LOG_ALWAYS_FATAL("Caller must check for nullness"); }
    // Since we are allowing the policy to extend the timeout, maybe the waitQueue
    // is already healthy again. Don't raise ANR in this situation
    if (connection->waitQueue.empty()) {                 // 行 5855：恢复复查
        ALOGI("Not raising ANR because the connection %s has recovered", ...);
        return;
    }
    DispatchEntry* oldestEntry = *connection->waitQueue.begin();   // 行 5868
    const nsecs_t currentWait = now() - oldestEntry->deliveryTime; // 行 5869
    std::string reason = android::base::StringPrintf(
            "%s is not responding. Waited %" PRId64 "ms for %s", ...);  // 行 5870-5874
    updateLastAnrStateLocked(getWindowHandleLocked(connectionToken), reason);  // 行 5876
    processConnectionUnresponsiveLocked(*connection, std::move(reason));       // 行 5878
    cancelEventsForAnrLocked(connection);                                       // 行 5881
}
```

```cpp
// 行 5973-5991：连接 → token 或 pid
if (connection.monitor) {
    pid = findMonitorPidByTokenLocked(connectionToken);       // 行 5980
} else {
    const sp<WindowInfoHandle> handle = getWindowHandleLocked(connectionToken);
    if (handle != nullptr) { pid = handle->getInfo()->ownerPid; }  // 行 5987
}
sendWindowUnresponsiveCommandLocked(connectionToken, pid, std::move(reason));  // 行 5990
```

**逐段讲解**：先做恢复复查（行 5855-5859）；再取 `waitQueue` 最早 entry 算 `currentWait`。注释（行 5860-5867）解释为何报最早的：窗口超时可能中途改变，但应用通常线性处理事件，报最早的更有意义。随后保存现场、把连接转成 `token + pid`、用 `CANCEL_ALL_EVENTS` 合成取消事件（行 1828-1841），但**不断开连接**——等 `unregisterInputChannel` 走正常清理。现场保存 `updateLastAnrStateLocked`（行 5908-5921）写 `ANR` / `Time` / `Reason` / `Window` 四行后 `dumpDispatchStateLocked`，`dumpsys input` 在行 6222-6224 输出该快照。

| 步骤 | 方法 | 行号 |
| --- | --- | --- |
| 复查 | `waitQueue.empty()` | 5855 |
| 算等待 | `now - deliveryTime` | 5869 |
| 存现场 | `updateLastAnrStateLocked` | 5876 / 5908 |
| 找 pid | `processConnectionUnresponsiveLocked` | 5973-5991 |
| 取消事件 | `cancelEventsForAnrLocked` | 5881 / 1828 |

### 2.6 分支二：无焦点窗口（独立计时器）

`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp`

```cpp
// 行 1939-1956：发现「有焦点应用但无焦点窗口」时启动计时
// Compatibility behavior: raise ANR if there is a focused application, but no focused window.
if (focusedWindowHandle == nullptr && focusedApplicationHandle != nullptr) {
    if (!mNoFocusedWindowTimeoutTime.has_value()) {
        std::chrono::nanoseconds timeout = focusedApplicationHandle->getDispatchingTimeout(
                DEFAULT_INPUT_DISPATCHING_TIMEOUT);       // 行 1947-1948
        mNoFocusedWindowTimeoutTime = currentTime + timeout.count();  // 行 1949
        mAwaitedFocusedApplication = focusedApplicationHandle;
        mAwaitedApplicationDisplayId = displayId;
        *nextWakeupTime = *mNoFocusedWindowTimeoutTime;    // 行 1955
        return InputEventInjectionResult::PENDING;
```

```cpp
// 行 672-691：到期后的二次确认
void InputDispatcher::processNoFocusedWindowAnrLocked() {
    auto focusedApplication = getValueByKey(mFocusedApplicationHandlesByDisplay,
                                           mAwaitedApplicationDisplayId);
    if (focusedApplication == nullptr ||
        focusedApplication->getApplicationToken() !=
                mAwaitedFocusedApplication->getApplicationToken()) {
        return;                                            // 行 682：焦点应用已变
    }
    if (getFocusedWindowHandleLocked(mAwaitedApplicationDisplayId) != nullptr) {
        return;                                            // 行 688：已有焦点窗口
    }
    onAnrLocked(mAwaitedFocusedApplication);               // 行 690
}
```

**逐段讲解**：第一段启动时条件严格（无窗口 + 有焦点应用），超时也可被应用覆盖，并把 `nextWakeupTime` 直接设为该时刻。第二段做双重复核：焦点应用 token 必须还是当初等待的（行 676-683），且仍无焦点窗口（行 685-689）。`resetNoFocusedWindowTimeoutLocked`（行 1843-1851）在正常获得焦点时清计时。两个 onAnrLocked 重载分别走 `notifyWindowUnresponsive`（行 5954）和 `notifyNoFocusedWindowAnr`（行 5891）。

| 维度 | 连接无响应 | 无焦点窗口 |
| --- | --- | --- |
| 容器 | `mAnrTracker` multiset | `mNoFocusedWindowTimeoutTime` optional |
| 起点 | 投递时刻（3275） | 发现无窗口时刻（1949） |
| 复查 | `waitQueue` 非空（5855） | token 未变 + 仍无窗口（676-689） |
| 回调 | `notifyWindowUnresponsive` | `notifyNoFocusedWindowAnr` |

> **时间线演算**：`t=1000ms` 发现无焦点窗口、覆盖超时 5000ms → deadline 6000ms；`t=3000ms` 用户切到另一应用 → 到期时 token 不同，行 682 放弃；若 `t=5500ms` 窗口出现并 reset → 计时清空，不产生 ANR。

### 2.7 Java 回传链：policy → AnrController → AMS

`源码根目录\frameworks\base\services\core\java\com\android\server\input\InputManagerService.java`

```java
// 行 2923-2939：Native 回调进入 Java 的第一站
private void notifyNoFocusedWindowAnr(InputApplicationHandle inputApplicationHandle) {
    mWindowManagerCallbacks.notifyNoFocusedWindowAnr(inputApplicationHandle);   // 行 2924
}
private void notifyWindowUnresponsive(IBinder token, int pid, boolean isPidValid,
        String reason) {
    mWindowManagerCallbacks.notifyWindowUnresponsive(token,
            isPidValid ? OptionalInt.of(pid) : OptionalInt.empty(), reason);    // 行 2931-2933
}
private void notifyWindowResponsive(IBinder token, int pid, boolean isPidValid) {
    mWindowManagerCallbacks.notifyWindowResponsive(token,
            isPidValid ? OptionalInt.of(pid) : OptionalInt.empty());            // 行 2937-2939
}
```

`源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputManagerCallback.java`

```java
// 行 45、97-111：WMS 侧接收者，只做转发
final class InputManagerCallback implements InputManagerService.WindowManagerCallbacks {
    public void notifyNoFocusedWindowAnr(@NonNull InputApplicationHandle applicationHandle) {
        mService.mAnrController.notifyAppUnresponsive(
                applicationHandle, "Application does not have a focused window");  // 行 98-99
    }
    public void notifyWindowUnresponsive(@NonNull IBinder token, @NonNull OptionalInt pid,
            @NonNull String reason) {
        mService.mAnrController.notifyWindowUnresponsive(token, pid, reason);      // 行 105
    }
}
```

`源码根目录\frameworks\base\services\core\java\com\android\server\wm\AnrController.java`

```java
// 行 43-47、63-78：职责与无焦点窗口归属
// Translates input channel tokens and app tokens to ProcessRecords and PIDs that AMS can use to
// blame unresponsive apps. This class also handles dumping WMS state when an app becomes
// unresponsive.
void notifyAppUnresponsive(InputApplicationHandle applicationHandle, String reason) {
    preDumpIfLockTooSlow();
    final ActivityRecord activity;
    synchronized (mService.mGlobalLock) {
        activity = ActivityRecord.forTokenLocked(applicationHandle.token);         // 行 67
        if (activity == null) { ... return; }
        dumpAnrStateLocked(activity, null, reason);                                 // 行 74
        mUnresponsiveAppByDisplay.put(activity.getDisplayId(), activity);
    }
    activity.inputDispatchingTimedOut(reason, INVALID_PID);                         // 行 77
}
```

```java
// 行 106-132：带 token 的窗口 ANR；定位不到 Activity 就按 pid 上报
InputTarget target = mService.getInputTargetFromToken(inputToken);                 // 行 112
if (target == null) { return false; }
WindowState windowState = target.getWindowState();
pid = target.getPid();                                                              // 行 117
activity = (windowState.mInputChannelToken == inputToken)
        ? windowState.mActivityRecord : null;                                       // 行 120-121
if (activity != null) { activity.inputDispatchingTimedOut(reason, pid); }            // 行 127
else { mService.mAmInternal.inputDispatchingTimedOut(pid, aboveSystem, reason); }    // 行 129
```

`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java`

```java
// 行 18003-18038：最终入口
boolean inputDispatchingTimedOut(ProcessRecord proc, String activityShortComponentName, ...) {
    if (checkCallingPermission(FILTER_EVENTS) != PackageManager.PERMISSION_GRANTED) {
        throw new SecurityException("Requires permission " + FILTER_EVENTS);        // 行 18006
    }
    final String annotation = (reason == null) ? "Input dispatching timed out"
            : "Input dispatching timed out (" + reason + ")";                       // 行 18012-18014
    if (proc != null) {
        synchronized (this) {
            if (proc.isDebugging()) { return false; }                               // 行 18019
            if (mAnrManager.isAnrDeferrable()) return false;                        // 行 18023：MTK
        }
        mAnrHelper.appNotResponding(proc, activityShortComponentName, aInfo,
                parentShortComponentName, parentProcess, aboveSystem, annotation);  // 行 18033
    }
    return true;
}
```

**逐段讲解**：`InputManagerService` 把 pid 包成 `OptionalInt` 后交给 `mWindowManagerCallbacks`；真正的实现 `InputManagerCallback` 只转发、无决策。`AnrController` 才是翻译层：把 input token 转成 `WindowState` / `ActivityRecord` / `pid`（行 112-129），定位不到时按 pid 上报并保守设 `aboveSystem=true`（行 137-144）。`ActivityRecord.inputDispatchingTimedOut`（行 6727-6748）决定归 Activity 进程还是窗口 pid；AMS 加 annotation 后交 `AnrHelper` 异步处理。

| 层级 | 类 | 职责 | 行号 |
| --- | --- | --- | --- |
| 1 | `InputManagerService` | Native 回调入口 | 2923-2939 |
| 2 | `InputManagerCallback` | 纯转发 | 97-111 |
| 3 | `AnrController` | token → ActivityRecord / pid | 63-78、106-144 |
| 4 | `ActivityRecord` | 归哪个进程 | 6727-6748 |
| 5 | `AMS` | annotation + AnrHelper | 18003-18038 |

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 主线：连接无响应 ANR

```mermaid
sequenceDiagram
    participant ID as InputDispatcher
    participant AT as AnrTracker
    participant POL as InputManagerService策略回调
    participant ICB as InputManagerCallback
    participant ANRC as AnrController
    participant AMS as ActivityManagerService
    participant AH as AnrHelper
    ID->>ID: startDispatchCycleLocked 行3260
    ID->>ID: timeoutTime 等于 currentTime 加 timeout 行3275
    ID->>AT: insert timeoutTime 与 token 行3436
    ID->>ID: dispatchOnce 调 processAnrsLocked 行650
    AT-->>ID: firstTimeout 与 firstToken 行715
    alt 当前时间未到
        ID->>ID: pollOnce 睡到最早超时
    else 已超时
        ID->>ID: responsive 置 false 行726
        ID->>AT: eraseToken 行728
        ID->>ID: onAnrLocked 行5849
        ID->>ID: waitQueue 非空复查 行5855
        ID->>ID: 保存 mLastAnrState 行5876
        ID->>POL: notifyWindowUnresponsive 行5954
        POL->>ICB: WindowManagerCallbacks 转发 行2931
        ICB->>ANRC: notifyWindowUnresponsive 行105
        ANRC->>ANRC: token 转 WindowState 与 pid 行112
        ANRC->>AMS: inputDispatchingTimedOut 行129
        AMS->>AMS: annotation 加前缀 行18014
        AMS->>AH: appNotResponding 行18033
    end
```

### 3.2 支线：无焦点窗口 ANR

```mermaid
sequenceDiagram
    participant ID as InputDispatcher
    participant POL as InputManagerService策略回调
    participant ANRC as AnrController
    participant AR as ActivityRecord
    participant AMS as ActivityManagerService
    ID->>ID: findFocusedWindowTargetsLocked 行1915
    ID->>ID: 发现无窗口但有焦点应用 行1944
    ID->>ID: mNoFocusedWindowTimeoutTime 等于 now 加 timeout 行1949
    ID->>ID: 返回 PENDING 行1956
    loop 直到到期或被重置
        ID->>ID: processAnrsLocked 行702
    end
    alt 焦点应用已变或已有窗口
        ID->>ID: 放弃上报 行682 或 行688
    else 仍无窗口
        ID->>ID: processNoFocusedWindowAnrLocked 行672
        ID->>POL: notifyNoFocusedWindowAnr 行5891
        POL->>ANRC: notifyAppUnresponsive 行98
        ANRC->>ANRC: forTokenLocked 找 ActivityRecord 行67
        ANRC->>AR: inputDispatchingTimedOut 行77
        AR->>AMS: 带 shortComponentName 的重载 行6739
        AMS->>AMS: mAnrHelper.appNotResponding
    end
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 输入事件 ANR 的超时是多少？常量在哪？受什么影响？

**常考厂商**：字节跳动 / 小米 / OPPO / 华为
**考点**：「未乘倍率 + 乘倍率 + 可覆盖」三层答案。

**答案**：
- 基准 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS = 5000`（`IInputConstants.aidl` 行 26）。
- Native `InputDispatcher.cpp` 行 86-88：`5000 × HwTimeoutMultiplier()`；Java 镜像 `InputConstants.java` 行 21-23：`5000 × Build.HW_TIMEOUT_MULTIPLIER`。
- **可覆盖**：`getDispatchingTimeoutLocked` 行 733-744 优先用窗口覆盖值（行 741），monitor 用独立值（行 736）；instrumentation 下 Java 侧 60 秒（`ActivityTaskManagerService.java` 行 312）。
- **加分项**：主动说「不是全局固定值，是逐 connection 计算的」。
- **面试官追问**：「`APP_SWITCH_TIMEOUT` 也是 ANR 超时吗？」→ 不是，它是行 93 的 0.5 秒，用于切换应用时处理积压事件。

### Q2. AnrTracker 为什么用 multiset？换成 map 会怎样？

**常考厂商**：字节跳动 / 腾讯 / 美团
**考点**：数据结构选择与边界条件。

**答案**：
- `AnrTracker.h` 行 46-55：有序集合让 `firstTimeout()` 取 `begin()->first`（`AnrTracker.cpp` 行 58-63）即可决定 looper 何时醒来。
- 必须用 `multiset` 因为同连接、同时间戳、不同序列号可能并存（h 行 52-54）；`map` 会拒绝重复 key。
- `erase()` 只删一个（cpp 行 34-40），`eraseToken()` 删全部（行 42-50）。
- **加分项**：空集合 `firstTimeout()` 返回 `LONG_LONG_MAX`（行 60），主循环 `std::min`（`InputDispatcher.cpp` 行 715）自然忽略它。
- **面试官追问**：复杂度？→ `insert`/`erase` O(log n)，`eraseToken` O(n)，取最早 O(1)。

### Q3. 输入 ANR 有几条触发分支？分别怎么回到 Java？

**常考厂商**：小米 / OPPO / vivo / 车厂
**考点**：两条分支区分。

**答案**：
- 连接超时：`processAnrsLocked` 行 715-729 → `onAnrLocked(connection)` 行 5849 → `processConnectionUnresponsiveLocked` 行 5973 → `notifyWindowUnresponsive` 行 5954。
- 无焦点窗口：行 1944-1956 启动 `mNoFocusedWindowTimeoutTime` → 行 702-711 → `processNoFocusedWindowAnrLocked` 行 672 → `onAnrLocked(application)` 行 5884 → `notifyNoFocusedWindowAnr` 行 5891。
- Java 统一经 `InputManagerService`（2923-2939）→ `InputManagerCallback`（97-111）→ `AnrController`（63-132）。
- **加分项**：回调经 `postCommandLocked` 在 `scoped_unlock` 解锁后执行（行 5889-5893、5952-5956），避免持锁跨进程。
- **面试官追问**：无焦点窗口的 reason？→ `"does not have a focused window"`（行 5886），Java 侧变成 `"Application does not have a focused window"`（行 99）。

### Q4. 报 ANR 前做了哪些「防误报」检查？

**常考厂商**：字节跳动 / 华为 / 小米
**考点**：恢复复查与二次确认。

**答案**：
1. `waitQueue.empty()` 复查（行 5855-5859），policy 可能延长过超时。
2. 无焦点窗口分支检查焦点应用 token 是否未变（行 676-683）。
3. 同时检查是否仍无焦点窗口（行 685-689）。
4. 已报过后行 1957-1961 丢弃后续事件。
5. Java 侧 `forTokenLocked` 找不到 `ActivityRecord` 也丢弃（`AnrController.java` 行 68-72）。
- **加分项**：`resetNoFocusedWindowTimeoutLocked`（行 1843-1851）是主要取消路径。
- **面试官追问**：为什么这么多复查？→ ANR 判定是异步的，从计时到检查之间状态可能已变；误报会错误杀应用，代价高。

### Q5. `dumpsys input` 的 "Input Dispatcher State at time of last ANR" 怎么来的？

**常考厂商**：小米 / vivo / 荣耀
**考点**：现场保存机制。

**答案**：
- `updateLastAnrStateLocked`（行 5908-5921）先 `mLastAnrState.clear()`，写 `ANR` / `Time` / `Reason` / `Window`（行 5917-5920），再 `dumpDispatchStateLocked` 追加完整状态。
- 两条分支都调用：连接分支行 5876，无焦点窗口分支行 5887。
- dump 时行 6222-6224 输出标题再拼快照。
- **加分项**：这是**快照**，不是命令执行时的实时状态，要跟 `/data/anr` traces 时间戳对齐。
- **面试官追问**：reason 含什么？→ `"通道名 is not responding. Waited Nms for 事件描述"`（行 5870-5874），`N = now - oldestEntry->deliveryTime`（行 5869）。

### Q6. 为什么判定放 Native，而不是像 Service/广播那样放 AMS？

**常考厂商**：字节跳动 / 腾讯 / 车厂
**考点**：架构分层。

**答案**：
- 判定所需事实都在 Native：`waitQueue`、`deliveryTime`、`connectionToken`、焦点句柄（行 3434-3437、1939-1951），AMS 拿不到。
- Java 侧 `AnrController` 类注释（行 43-47）明确只做「token → ProcessRecord」翻译。
- 回传链：行 5891/5954 → `InputManagerService`（2923-2939）→ `InputManagerCallback`（97-111）→ `AnrController`（63-132）→ `ActivityRecord`（6727-6748）→ `AMS`（18003-18038）。
- **加分项**：归属不明时按 pid 上报并强制 `aboveSystem=true`（`AnrController.java` 行 137-144），是保守策略。
- **面试官追问**：谁弹框？→ 仍是 `AnrHelper` → `ProcessErrorStateRecord`，见 `ams/08_error_anr`。

### Q7. AnrController 的 pre-dump 是什么？为什么单独做？

**常考厂商**：华为 / 小米 / 车厂
**考点**：ANR 证据时效性。

**答案**：
- `preDumpIfLockTooSlow`（行 214-278）仅 `Build.IS_DEBUGGABLE` 时启用（行 215-217）。
- 两线程分别尝试拿 WMS 与 AMS 锁（行 225-226），`latch.await` 等 1 秒（行 52、251）；超时先 dump system_server 与 SF（行 258-274），文件名加 `_pre`（行 276）。
- 20 秒内不重复（`PRE_DUMP_MIN_INTERVAL_MS`，行 50、219）。
- **加分项**：原因见注释（行 207-213）——等真正 dump 时现场可能已变，pre-dump 抢在阻塞症状消失前留现场。
- **面试官追问**：为什么 WMS 拿锁快就不 dump SF？→ WMS 是 SF 主要客户端，WMS 健康时 SF 栈通常不重要（行 242-246）。

### Q8. 事件已处理完但连接仍被标记 ANR，可能吗？

**常考厂商**：字节跳动 / OPPO / 腾讯
**考点**：竞态与兜底。

**答案**：
- 可能：行 721 按 token 找不到连接时行 722-725 记 error 返回；更常见的是 policy 延长超时后事件已完成。
- 防误报：行 5855-5859 复查；正常完成时 `mAnrTracker.erase`（行 5803）、连接移除时 `eraseToken`（行 5757）。
- `cancelEventsForAnrLocked`（行 1828-1841）合成取消但**不断开连接**，等 `unregisterInputChannel` 走正常清理（注释行 1829-1833）。
- **加分项**：`notifyWindowResponsive` → `inputDispatchingResumed(pid)`（`AnrController.java` 行 179、187），`onFocusChanged`（行 196-205）也会触发，让 AMS 撤销 ANR 状态。

### Q9. 按键派发前为什么要等 500ms？

**常考厂商**：小米 / OPPO / 荣耀
**考点**：`AnrTracker` 的非 ANR 用途。

**答案**：
- `KEY_WAITING_FOR_EVENTS_TIMEOUT = 500ms`（行 106）。`shouldWaitToSendKeyLocked`（行 1885-1913）：`mAnrTracker` 非空时启动/延续计时（行 1893-1899、1903-1905），超时后打印告警并放行（行 1909-1912）。
- 注释（行 103-105）说明目的：用户点了打开新窗口的按钮时，给新窗口时间处理完之前 motion，好让按键派给新窗口。
- **加分项**：这说明 `AnrTracker` 是「未回执事件集合」的通用结构，`empty()` 被用于派发节流。
- **面试官追问**：会延长 ANR 判定吗？→ 不会，ANR 计时按各自 `timeoutTime` 独立进行。

### Q10. 线上收到 "Input dispatching timed out" 怎么定位？

**常考厂商**：字节跳动 / 快手 / 美团 / 车厂
**考点**：源码到实战。

**答案**：
1. **看 annotation**：行 18012-18014 拼出前缀；reason 含 `"is not responding. Waited Nms"` → 连接分支；含 `"does not have a focused window"` → 无焦点窗口分支。
2. **看等待时长**：`N = now - oldestEntry->deliveryTime`（行 5869）；N 远大于 5000×倍率说明上报本身被延迟。
3. **看现场快照**：`dumpsys input` 的 "at time of last ANR"（行 6222-6224），重点看 `waitQueue` 与 `Window`。
4. **看 traces**：最终走 `AnrHelper.appNotResponding`，见 `ams/08_error_anr`。
5. **看 instrumentation**：`WindowProcessController.java` 行 1111-1116 把超时放宽到 60 秒。
6. **看 MTK 定制**：`AMS.java` 行 18023-18024 的 `isAnrDeferrable()` 可提前返回，AOSP 原版无。
- **加分项**：对比 `*_pre` traces（`AnrController.java` 行 276）与正式 traces，可判断现场是否在 dump 前已恢复。
- **面试官追问**：没有 last ANR 段怎么办？→ 可能在行 682/688 复查中放弃，或被 MTK 分支拦截，应查 `WindowManager` / `InputDispatcher` 日志。

---

## 5. 新手阅读指引

### 阶段一：鸟瞰——两个计时源

#### 第 1 步：超时常量与倍率
- **读什么**：`IInputConstants.aidl` 行 20-26；`InputDispatcher.cpp` 行 84-106；`InputConstants.java` 行 20-24。
- **为什么读**：搞清「未乘倍率 / 已乘倍率 / 可覆盖」三层，后面才不乱。
- **答案要点**：① 基准 5000ms（aidl 行 26）；② Native 乘倍率（cpp 行 87-88），Java 乘 `Build.HW_TIMEOUT_MULTIPLIER`；③ `APP_SWITCH_TIMEOUT` 等是旁支。
- **自测问题**：倍率 3 时默认 ANR 超时多少？（15000ms。）

#### 第 2 步：计时起点
- **读什么**：`InputDispatcher.cpp` 行 3260-3276、733-744、3429-3439。
- **为什么读**：定义了「从何时计时、取哪个值、放哪」。
- **答案要点**：① `deliveryTime`（3273）+ `timeoutTime`（3275）；② monitor → window → 默认（735-743）；③ 只有 `responsive` 为真才插入（3435）。
- **自测问题**：`responsive == false` 时还插入吗？（不插入。）

### 阶段二：主链路

#### 第 3 步：AnrTracker 数据结构
- **读什么**：`AnrTracker.h` 行 26-56；`AnrTracker.cpp` 行 21-73。
- **为什么读**：「何时醒来检查」的答案，面试高频。
- **答案要点**：① `multiset<pair<timeoutTime, token>>`；② 空返回 `LONG_LONG_MAX`；③ `erase` 删一个、`eraseToken` 删全部。
- **自测问题**：为什么不能用 `map`？（同连接同时间戳会有多项。）

#### 第 4 步：主循环唤醒
- **读什么**：`InputDispatcher.cpp` 行 640-664、666-731。
- **为什么读**：理解「ANR 不是独立线程轮询，而是复用 looper 唤醒时间」。
- **答案要点**：① `nextAnrCheck` 与原时间取 min（650-651）；② 无焦点窗口优先（702-712）；③ 到期后标记 + 移除 + 上报（726-729）。
- **自测问题**：空 tracker 对主循环有什么影响？（返回最大值，`std::min` 忽略。）

#### 第 5 步：两条分支与现场
- **读什么**：`InputDispatcher.cpp` 行 5849-5894、5908-5921、1939-1965。
- **为什么读**：上报前最后一道闸 + 现场证据。
- **答案要点**：① `waitQueue.empty()` 复查（5855）；② reason 含 `Waited Nms`（5870-5874）；③ 现场写 `mLastAnrState`（5917-5921）；④ 无焦点窗口双重复核（676-689）。
- **自测问题**："at time of last ANR" 是实时 dump 吗？（不是，是快照。）

### 阶段三：Java 翻译层

#### 第 6 步：完整回传链
- **读什么**：`InputManagerService.java` 2923-2939；`InputManagerCallback.java` 97-111；`AnrController.java` 43-78、106-144；`ActivityRecord.java` 6727-6748；`ActivityManagerService.java` 18003-18038。
- **为什么读**：面试常问「Native 怎么把 ANR 交给 AMS」。
- **答案要点**：① pid 包成 `OptionalInt`；② Callback 只转发；③ `getInputTargetFromToken` 定位窗口（112-121）；④ AMS 加 annotation 交 AnrHelper。
- **自测问题**：嵌入窗口 ANR 归谁？（按 pid 上报，行 129。）

#### 第 7 步：pre-dump 与恢复
- **读什么**：`AnrController.java` 49-52、152-188、214-278。
- **为什么读**：解释「ANR 证据为何有时在有时不在」。
- **答案要点**：① 仅 debuggable 启用；② 1 秒拿锁超时就 dump（251、258-274）；③ `notifyWindowResponsive` → `inputDispatchingResumed`（179、187）。
- **自测问题**：pre-dump 最小间隔？（20 秒，行 50。）

### 阶段四：动手验证

```bash
# InputDispatcher 状态与 last ANR 快照
adb shell dumpsys input
# ANR 摘要与 traces
adb shell dumpsys activity lastanr
adb shell dumpsys activity lastanr-traces
# event log 的 am_anr（含 annotation）
adb logcat -b events | grep am_anr
# 关键日志标签
adb logcat -s InputDispatcher:* WindowManager:* AnrController:*
# 倍率与 ANR 文件
adb shell getprop ro.hw_timeout_multiplier
adb shell ls -l /data/anr
```

---

## 6. 边界说明

### 6.1 深入分析（强耦合）

- **Native → policy → Java 跨进程回调**：`InputDispatcher.cpp` 行 5889-5893、5952-5956 通过 `postCommandLocked` 在解锁后调用 `mPolicy`；`InputManagerService.java` 行 2923-2939 接收并包装 `OptionalInt`。`WindowManagerCallbacks` 接口在 `InputManagerService.java` 行 3310、3319、3328。**Binder 序列化细节不在本文展开。**
- **窗口覆盖超时**：行 741 调用 `WindowInfoHandle::getDispatchingTimeout`，其内部来源属 WMS 职责；**本文只确认「可覆盖」的接口事实与优先级**，不推测内部实现。
- **Java 侧 ANR 收集**：`AMS.inputDispatchingTimedOut`（18003-18038）之后的 traces/CPU/dropbox/弹框与 Service/广播 ANR 完全共用，详见 `ams/08_error_anr`。
- **MTK 定制**：`AMS.java` 行 18023-18024 的 `mAnrManager.isAnrDeferrable()` 可让输入 ANR 提前返回；**AOSP 原版没有**，跨版本讨论必须注明。

### 6.2 简要说明（弱相关）

- `AnrController.preDumpIfLockTooSlow` 的 SF dump（行 261-263）只用于诊断，不参与判定。
- `shouldWaitToSendKeyLocked`（行 1885-1913）复用 `mAnrTracker.empty()` 做派发节流。
- `LatencyAggregator.cpp` 行 33-46 明确 ANR 后事件视为 mature 并停止等待，延迟统计见 `10_latency_perf`。
- 注入超时 `INJECTION_TIMEOUT_MILLIS = 30s`（`InputManagerService.java` 行 322）与 ANR 无关，见 `09_injection_keymap`。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: 输入ANR与超时机制"]
    ID["InputDispatcher 判定与计时"]
    AT["AnrTracker 有序 multiset"]
    IMS["InputManagerService Java 回调入口"]
    ICB["InputManagerCallback 转发"]
    ANRC["AnrController token 转 进程"]
    AR["ActivityRecord 归属判定"]
    AMS["ActivityManagerService ANR 收口"]
    WPC["WindowProcessController 超时覆盖"]
    AH["AnrHelper 异步收集"]
    SELF -->|Native 计时与判定| ID
    ID -->|最早超时查询| AT
    ID -->|策略回调| IMS
    IMS -->|WindowManagerCallbacks| ICB
    ICB -->|转发| ANRC
    ANRC -->|Activity 归属| AR
    AR -->|ANR 入口| AMS
    ANRC -->|pid 直接上报| AMS
    AMS -->|异步 traces 收集| AH
    WPC -->|instrumentation 超时| AMS
```

### 7.2 关联模块清单

| 关联模块 | 交互点 | 关键类/文件（相对 AOSP 根） | 主要业务 |
| --- | --- | --- | --- |
| InputDispatcher | 计时、判定、现场保存 | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` | 派发与 ANR 判定 |
| AnrTracker | 最早超时查询与删除 | `.../dispatcher/AnrTracker.cpp` / `.h` | 未回执事件超时集合 |
| InputManagerService | Native 回调入口 | `frameworks/base/services/core/java/com/android/server/input/InputManagerService.java` | 桥接 Java |
| InputManagerCallback | WMS 侧转发 | `frameworks/base/services/core/java/com/android/server/wm/InputManagerCallback.java` | 无决策转发 |
| AnrController | token/pid → ProcessRecord | `frameworks/base/services/core/java/com/android/server/wm/AnrController.java` | 归属翻译、WMS dump、pre-dump |
| ActivityRecord | 决定归哪个进程 | `frameworks/base/services/core/java/com/android/server/wm/ActivityRecord.java` | 生命周期与归属 |
| AMS | 最终 ANR 入口 | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` | annotation、权限、AnrHelper |
| WindowProcessController | instrumentation 覆盖 | `frameworks/base/services/core/java/com/android/server/wm/WindowProcessController.java` | 每进程超时查询 |
| AnrHelper | 异步收集 traces/CPU | `frameworks/base/services/core/java/com/android/server/am/AnrHelper.java` | ANR 诊断执行体 |

### 7.3 逐模块业务说明

**InputDispatcher + AnrTracker（判定方）**：事件投递时把 `timeoutTime` 写入 `DispatchEntry`（3273-3275）并插入 `multiset`（3436）；主循环用 `processAnrsLocked`（698-731）取最早超时决定唤醒时机。**业务边界：判定完全在 Native，Java 不参与「是否超时」决策。**

**InputManagerService + InputManagerCallback（回传通道）**：Native 经 `mPolicy` 进入 IMS（2923-2939），后者把 pid 包成 `OptionalInt` 交给 callback；`InputManagerCallback`（97-111）只转发。**业务边界：不含归属判断，纯跨层桥梁。**

**AnrController（翻译层）**：类注释（43-47）明确把 input token / app token 翻译成 AMS 可指控的 `ProcessRecord`；有 token 时优先定位 `WindowState` / `ActivityRecord`（112-129），定位不到按 pid 上报并设 `aboveSystem=true`（137-144）。**业务边界：判断「是谁」，不判断「是不是 ANR」。**

**ActivityRecord + AMS（收口）**：`ActivityRecord`（6727-6748）决定归 Activity 进程还是窗口 pid；AMS（18003-18038）做权限、拼 annotation、识别 instrumentation/MTK 分支后交 `AnrHelper`。**业务边界：AMS 只做编排处置，判定数据来自 Native。**

**与其它专题衔接**：事件读取与派发见 `ims/03_read_dispatch`；焦点与目标选择见 `ims/05_focus_target`；输入通道见 `ims/06_input_channel`；应用接收与 finish 见 `ims/07_app_receive`；统一 ANR 处置见 `ams/08_error_anr`；延迟统计见 `10_latency_perf`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「输入 ANR 固定 5 秒」——不完整**：准确是 `5000 × HwTimeoutMultiplier()`（行 86-88），窗口可覆盖（行 741），instrumentation 下 Java 侧 60 秒（`ActivityTaskManagerService.java` 行 312）。
2. **「由 AMS 定时器触发」——错**：判定完全在 Native，AMS 只是回调终点。
3. **「ANR 一定报出来」——不一定**：有 `waitQueue.empty()` 复查（5855）、无焦点窗口双重复核（676-689）、`AnrController` 丢弃分支（68-72）。
4. **「`APP_SWITCH_TIMEOUT` 是按键 ANR 超时」——不是**：是行 93 的 0.5 秒，用于切换应用。
5. **「last ANR 现场实时生成」——不是**：是 ANR 时保存的快照（5908-5921），dump 时才输出（6222-6224）。

### 8.2 调试命令（本基线真实可用）

```bash
adb shell dumpsys input                      # InputDispatcher 状态与 last ANR 快照
adb shell dumpsys activity lastanr           # ANR 摘要
adb shell dumpsys activity lastanr-traces    # ANR traces 内容
adb logcat -s InputDispatcher:* WindowManager:* AnrController:*
adb logcat -b events | grep am_anr           # annotation 在这里
adb shell getprop ro.hw_timeout_multiplier   # 倍率
adb shell ls -l /data/anr                    # ANR 文件列表
```

### 8.3 版本差异（本基线现状）

- 本基线使用 `AnrController`（`.../wm/AnrController.java` 行 48），参数已是 `OptionalInt pid`（行 88）；旧版本直接由 IMS 调 AMS。
- `InputManagerCallback` 在 `com/android/server/wm/` 包（行 45），**不在** `com/android/server/input/` 下——按旧路径查找会扑空。
- `AnrTracker` 是 2020 年引入（文件头版权行 2），更早版本用 `mDispatchingTimeoutTime` 等字段直接算。
- 本基线含 MTK 定制：`AMS.java` 行 18023-18024 的 `isAnrDeferrable()`，AOSP 原版无。

### 8.4 面试陷阱速查

- 问超时 → `5000 × HwTimeoutMultiplier()`，再补「逐窗口可覆盖」。
- 问 multiset → O(1) 取最早 + 允许重复键 + 空返回 `LONG_LONG_MAX`。
- 问两条分支 → 连接无响应 vs 无焦点窗口，计时器 `mAnrTracker` vs `mNoFocusedWindowTimeoutTime`。
- 问现场 → `dumpsys input` 的 "at time of last ANR"（快照，5917-5921）。
- 问 token 转进程 → `AnrController`（43-47、106-132）。

### 8.5 与其它专题衔接

ANR 统一处置见 `ams/08_error_anr`；事件读取派发见 `ims/03_read_dispatch`；焦点与目标见 `ims/05_focus_target`；输入通道见 `ims/06_input_channel`；应用接收见 `ims/07_app_receive`；注入与按键映射见 `09_injection_keymap`；延迟统计见 `10_latency_perf`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把超时原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 系统有 ANR 机制；App 主线程卡住会超时；`/data/anr` 存 traces | 不看本文能说出「为什么应用不响应会被系统发现」 | 答不出先补 `ams/08_error_anr` 的 ANR 总览 |
| 最近发展区（借力可学会） | `AnrTracker` 有序 `multiset`、投递时刻写 `timeoutTime`、`processAnrsLocked` 主循环、连接超时与无焦点窗口两条分支、`AnrController` token 转进程 | 借助 2.1-2.7 的代码锚点，能复述一次超时从 `startDispatchCycleLocked` 到 `AMS.inputDispatchingTimedOut` 的完整路径 | 先看 2.1/2.2 → 合上文档口述两条分支 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | `WindowInfoHandle::getDispatchingTimeout` 内部实现、`AnrHelper` 的 traces/CPU/dropbox 收集细节、MTK `isAnrDeferrable` 的业务规则 | 知道它们属于 WMS 覆盖/AMS 处置边界即可，不要求能改 | 读第 6 章边界说明与 `ams/08_error_anr` |

**先行组织者（读前 30 秒）**：把输入 ANR 想成「快递签收超时」——`InputDispatcher` 寄出事件时在 `DispatchEntry` 上写下「最晚签收时刻」（`timeoutTime` 行 3275），并把这个时刻登记进按时间排序的 `AnrTracker`；主循环每次睡觉前看一眼最早到期的快递，到期仍没人签收（`waitQueue` 非空）就报 ANR，然后由 Java 侧查「收件人是谁」。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `InputDispatcher.cpp` 行 3273-3275 的 `deliveryTime` 与 `timeoutTime`：计时起点与 deadline。
2. `AnrTracker.h` 行 46-55 的 `std::multiset<std::pair<nsecs_t, sp<IBinder>>>` 与 `firstTimeout()` 行 58-63：O(1) 取最早超时。
3. `InputDispatcher.cpp` 行 5849 的 `onAnrLocked(connection)` 与行 5855 的 `waitQueue.empty()` 复查：上报前最后一道闸。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `multiset`、`Binder`、`policyFlags` 这些词，把「系统怎么发现一个 App 收事件后迟迟不处理」讲明白。

**我的 30 秒人话版**：
> 系统把触摸事件交给某个应用时，会顺手记下「现在几点、最晚几点必须回话」。这个登记本按时间排队，系统每次空闲前先看最早的截止时间，到点了应用还没回话，就认定它不响应。还有另一种情况：系统知道应该有个窗口接事件，却迟迟找不到窗口，等一会儿也会报不响应。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「最晚几点必须回话」怎么算 | `getDispatchingTimeoutLocked` 行 733-744：monitor → 窗口覆盖行 741 → 默认行 743；默认值是 `5000 × HwTimeoutMultiplier()`（行 86-88） | 超时不是全局固定 5 秒，是逐连接计算、可被窗口覆盖 |
| 为什么要用「按时间排队的登记本」 | `AnrTracker.h` 行 46-55 与 `AnrTracker.cpp` 行 58-63：`firstTimeout()` 取 `begin()->first` | 取最早一项是 O(1)，所以主循环可以直接睡到那个时刻 |
| 登记了但应用其实已经处理完怎么办 | `onAnrLocked` 行 5855-5859 的 `waitQueue.empty()` 复查；正常完成时 `mAnrTracker.erase` 行 5803 | 上报前会复查，已经恢复就不报，避免误杀 |
| 找不到窗口为什么也算 ANR | 行 1939-1956 启动 `mNoFocusedWindowTimeoutTime`；`processNoFocusedWindowAnrLocked` 行 672-691 二次确认 | 「有焦点应用但无焦点窗口」是独立计时器，和连接超时不是一回事 |

**本轮过关标准**：合上文档，能用「快递登记本 + 截止时间 + 签收」讲清连接超时分支，并说出另一条「找不到收件窗口」的独立计时路径。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`AnrTracker` 为什么必须用 `multiset`，换成 `map` 会怎样？
   - **答**：同连接、同时间戳、不同序列号可能并存（`AnrTracker.h` 行 52-54），`map` 拒绝重复键；`erase()` 只删一个匹配项（`AnrTracker.cpp` 行 34-40），`eraseToken()` 删该连接全部项（行 42-50）。
   - **源码证据**：`AnrTracker.h` 行 46-55；`AnrTracker.cpp` 行 26-67。
2. **追问**：超时时间是全局常量吗？窗口能不能自己定？
   - **答**：不是。`getDispatchingTimeoutLocked` 行 733-744 三级取值：monitor 用 `mMonitorDispatchingTimeout`（行 735-737），普通窗口用 `window->getDispatchingTimeout(DEFAULT_INPUT_DISPATCHING_TIMEOUT)`（行 741），无窗口兜底默认值（行 743）。
   - **源码证据**：`InputDispatcher.cpp` 行 733-744、86-88；`IInputConstants.aidl` 行 26 的 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS = 5000`。
3. **追问**：为什么 ANR 判定在 Native，不在 AMS？Native 报给 AMS 时怎么知道是哪个进程？
   - **答**：判定需要的 `waitQueue`、`deliveryTime`、焦点句柄都在 Native；Java 侧 `AnrController` 类注释（行 43-47）明确只做 token/pid → `ProcessRecord` 翻译，经 `InputManagerService` 行 2923-2939 → `InputManagerCallback` 行 97-111 → `AnrController` 行 63-132 → `ActivityRecord` 行 6727-6748 → `AMS.inputDispatchingTimedOut` 行 18003-18038。
   - **源码证据**：`AnrController.java` 行 43-47、106-132；`ActivityManagerService.java` 行 18003-18038。
4. **追问**：`dumpsys input` 里的 "at time of last ANR" 是实时状态吗？
   - **答**：不是，是 ANR 发生时 `updateLastAnrStateLocked`（行 5908-5921）保存的快照，写 `ANR` / `Time` / `Reason` / `Window` 后再追加 `dumpDispatchStateLocked`，dump 时行 6222-6224 输出，需与 `/data/anr` 时间戳对齐。
   - **源码证据**：`InputDispatcher.cpp` 行 5876、5908-5921、6222-6224。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「输入 ANR 就是 5 秒」→ 不完整。实际是 `5000 × HwTimeoutMultiplier()`（行 86-88），窗口可覆盖（行 741），instrumentation 下 Java 侧放宽到 60 秒（`ActivityTaskManagerService.java` 行 312）。
- **反例 2**：「`APP_SWITCH_TIMEOUT` 也是 ANR 超时」→ 不是，它是行 93 的 500ms，用于切换应用时处理积压事件；`KEY_WAITING_FOR_EVENTS_TIMEOUT = 500ms`（行 106）则是 `shouldWaitToSendKeyLocked` 行 1885-1913 的派发节流。
- **反例 3**：「到点一定报 ANR」→ 不一定：`waitQueue.empty()` 复查（行 5855）、无焦点窗口 token 复核（行 676-683）、Java 侧 `forTokenLocked` 丢弃（`AnrController.java` 行 68-72）、MTK `isAnrDeferrable()`（`AMS.java` 行 18023-18024）都可能让上报不发生。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只能说「5 秒超时」，说不出 `timeoutTime` 行 3275 与 `AnrTracker` 行 3436 → 回看 2.1、2.2、2.3。
2. 把连接无响应与无焦点窗口混成一个计时器 → 回看 2.4、2.6 的对比表。
3. 说不出 `AnrController` 在哪一步把 token 翻成进程 → 回看 2.7 与 3.1 时序图。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清输入 ANR，并能把「投递登记 → 最早超时唤醒 → 复查上报 → 翻译归属」迁移到别的超时判定场景。

**三句话压缩版**：
1. **是什么**：输入 ANR 是「事件投递后未在超时内 `finish`」或「有焦点应用但无焦点窗口」时，由 Native `InputDispatcher` 判定、经 policy 回调 Java 最终落到 AMS 的超时机制。
2. **怎么走**：`startDispatchCycleLocked` 行 3275 写 `timeoutTime` → 行 3436 插入 `AnrTracker` → `dispatchOnce` 行 650 取 `firstTimeout` 决定唤醒 → `processAnrsLocked` 行 698 到期 → `onAnrLocked` 行 5849 / 5884 → `InputManagerService` 行 2923-2939 → `AnrController` → `AMS.inputDispatchingTimedOut` 行 18003 → `AnrHelper.appNotResponding` 行 18033。
3. **为什么/边界**：判定放 Native 是因为 `waitQueue`、`deliveryTime`、焦点都在那里；Java 只翻译归属；超时= `5000 × HwTimeoutMultiplier()` 且逐窗口可覆盖；`APP_SWITCH_TIMEOUT`、`INJECTION_TIMEOUT_MILLIS` 不是 ANR 超时。

**口述版板书（不看源码，在纸上按顺序画）**：
- 中间画 `InputDispatcher`，左侧写「投递：`deliveryTime` 行 3273 / `timeoutTime` 行 3275 → `AnrTracker` 行 3436」，右侧画两条出口：`onAnrLocked(connection)` 行 5849 与 `processNoFocusedWindowAnrLocked` 行 672 → `onAnrLocked(application)` 行 5884；下方画 Java 链 `InputManagerService` → `InputManagerCallback` → `AnrController` → `AMS`，并在 `AnrTracker` 旁标「`multiset`，取最早 O(1)」。

**迁移题（换场景仍用同一框架）**：
- 问题：`LatencyTracker` 也用「年龄超过 `ANR_TIMEOUT`」裁剪事件，与输入 ANR 的超时判定有何同与不同？
- 参考思路：同——都复用 `5000 × HwTimeoutMultiplier()`（见 `10_latency_perf`）；不同——ANR 是「未收到 `finish` 即上报」，延迟统计是「等事件成熟后算分段并进 KLL 草图」，且 ANR 后 `LatencyAggregator` 停止等待、ANR 不被算进延迟样本。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「连接超时」分支从 `timeoutTime` 到 `AMS.inputDispatchingTimedOut` 的 5 个关键节点并标出行号。
2. 解释 `AnrTracker` 为什么用 `multiset`、空集合 `firstTimeout()` 返回什么、对主循环有什么影响。
3. 给定一条 `"Input dispatching timed out (...)"`，说明如何凭 annotation 区分两条分支，并列出取证命令 `dumpsys input`、`adb shell dumpsys activity lastanr`、`adb shell getprop ro.hw_timeout_multiplier`。

**回到原文补课路径**：
- 常量与计时：回看 2.1、2.2 与 1.4 表。
- 数据结构与主循环：回看 2.3、2.4。
- 两条分支与现场：回看 2.5、2.6、Q4、Q5。
- Java 回传与 pre-dump：回看 2.7、Q6、Q7；统一 ANR 处置见 `ams/08_error_anr`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
