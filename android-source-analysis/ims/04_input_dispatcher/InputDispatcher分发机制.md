# InputDispatcher 分发机制（功能 04）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录
> 核心文件：`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`、
> `frameworks/native/services/inputflinger/dispatcher/include/InputDispatcher.h`、
> `frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp`、
> `frameworks/native/libs/input/android/os/IInputConstants.aidl`、`system/libbase/include/android-base/properties.h`。
> 所有行号均来自真实 Grep/Read；只描述本基线读到的实现。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**InputDispatcher 是输入系统的「调度中心」**：它接收 reader 加工好的规范化事件，放入 `mInboundQueue`，逐条取出、做策略过滤、查找目标窗口，写入对应连接的 `outboundQueue`，通过 `InputPublisher` 跨进程发布给 App，并把已发布事件移到 `waitQueue` 等待 ACK；超时未 ACK 则触发 ANR。

它位于 `android::inputdispatcher` 命名空间（InputDispatcherFactory.cpp 行 24），由 `InputManager` 构造（InputManager.cpp 行 63）并启动独立线程（InputDispatcher.cpp 行 616-617）。

### 1.2 为什么（Why）

1. **为什么 inbound / outbound / wait 三级队列**：inbound 是「待处理事件的全局入口」（行 1006-1008），outbound 是「每个连接待发布的事件」（行 3170），wait 是「已发布待 ACK」（行 3434）。三级分离让「找目标」「发布」「等 ACK」三个阶段可以流水线化，且 ANR 只需扫描 waitQueue。
2. **为什么每轮只处理一个 pending 事件**：`mPendingEvent` 字段（行 551）保存当前正在处理的事件，`dispatchOnceInnerLocked`（行 746）每次只取一个（行 800-801），保证事件顺序与 ACK 语义。
3. **为什么用独立 Looper 而非直接 sleep**：构造里 `mLooper = new Looper(false)`（行 586），`dispatchOnce` 末尾 `pollOnce(timeoutMillis)`（行 663）；命令队列（`runCommandsLockedInterruptable`，行 644）可以在 poll 期间插入任务（如焦点变化、配置变更）。
4. **为什么 ANR 检查并入每次循环**：`processAnrsLocked()`（行 650）返回下一次应检查的时间，与 `nextWakeupTime` 取 min（行 651）——不需要额外定时器线程，且能把 ANR 检查精确到某个事件超时时刻。
5. **为什么 App 切换键要抢占**：`APP_SWITCH_TIMEOUT = 500ms`（行 93），HOME/ENDCALL 按下后开始计时（行 1028），到期后丢弃之前的所有 pending 事件（行 883、900），避免卡住的 App 拖慢切 App 体验。
6. **为什么要 `POLICY_FLAG_PASS_TO_USER`**：事件即使被 reader 规范化，也可能被 Java/WMS 策略判定为「不交给 App」（如电源键灭屏）。dispatcher 在 `dispatchOnceInnerLocked` 行 816-817 据此设置 `DropReason::POLICY`。

### 1.3 怎么做（How）

一句话：**`dispatchOnce` 若有命令先跑命令，否则 `dispatchOnceInnerLocked` 从 inbound 取一个事件 → 检查 PASS_TO_USER/STALE/APP_SWITCH 等丢弃条件 → 按类型找目标（触摸走 `findTouchedWindowTargetsLocked`，按键走焦点窗口）→ `dispatchEventLocked` 对每个目标 `prepareDispatchCycleLocked` → `startDispatchCycleLocked` 经 `InputPublisher` 发布并把事件从 outbound 移到 waitQueue 同时登记 ANR 计时 → App 回 ACK 后 `finishDispatchCycleLocked`，超时则 `onAnrLocked`**。

### 1.4 核心结构图

```mermaid
graph TD
    Q["QueuedInputListener flush"]
    IB["mInboundQueue 全局入口"]
    PE["mPendingEvent 当前事件"]
    TT["findTouchedWindowTargetsLocked 行2036"]
    FT["findFocusedWindowTargetsLocked 行1915"]
    DE["dispatchEventLocked 行1799"]
    OB["每个 Connection 的 outboundQueue"]
    SC["startDispatchCycleLocked 行3260"]
    WQ["waitQueue 等待 ACK"]
    AT["mAnrTracker 行3436"]
    ACK["receiveConsumerResponse 行3574"]
    ANR["onAnrLocked 行5849"]
    Q --> IB
    IB --> PE
    PE --> TT
    PE --> FT
    TT --> DE
    FT --> DE
    DE --> OB
    OB --> SC
    SC --> WQ
    WQ --> AT
    ACK --> WQ
    AT --> ANR
```

**知识点评述**：三级队列里只有 `outboundQueue` 与 `waitQueue` 挂在 `Connection` 上（每个 App 窗口一条 InputChannel），`mInboundQueue` 是全局单条。`mAnrTracker`（行 3436 插入）按超时时间排序，`firstTimeout()`（行 715）让 dispatcher 在 `pollOnce` 时精确醒来。

---

## 2. 核心代码剖析

### 2.1 构造：策略配置与自定义 Looper

`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`

```cpp
// 行 545-546：带默认 stale timeout 的委托构造
InputDispatcher::InputDispatcher(const sp<InputDispatcherPolicyInterface>& policy)
      : InputDispatcher(policy, STALE_EVENT_TIMEOUT) {}
// 行 548-595（节选）
InputDispatcher::InputDispatcher(const sp<InputDispatcherPolicyInterface>& policy,
        std::chrono::nanoseconds staleEventTimeout)
      : mPolicy(policy),
        mPendingEvent(nullptr),                                         // 551
        mLastDropReason(DropReason::NOT_DROPPED),
        mIdGenerator(IdGenerator::Source::INPUT_DISPATCHER),
        mMonitorDispatchingTimeout(DEFAULT_INPUT_DISPATCHING_TIMEOUT),   // 557
        mDispatchEnabled(false),
        mDispatchFrozen(false),
        mInputFilterEnabled(false),
        mInTouchMode(kDefaultInTouchMode),
        mMaximumObscuringOpacityForTouch(1.0f),
        mFocusedDisplayId(ADISPLAY_ID_DEFAULT),
        mStaleEventTimeout(staleEventTimeout),                          // 568
        mLatencyAggregator(),
        mLatencyTracker(&mLatencyAggregator) {
    mLooper = new Looper(false);                                        // 586
    mReporter = createInputReporter();                                  // 587
    mWindowInfoListener = new DispatcherWindowListener(*this);          // 589
    SurfaceComposerClient::getDefault()->addWindowInfosListener(mWindowInfoListener); // 590
    policy->getDispatcherConfiguration(&mConfig);                       // 594
}
```

**逐段讲解**：构造把 `mPendingEvent` 置空（行 551）、`mDispatchEnabled = false`（行 558，要等焦点/配置就绪才允许派发），并从 policy 拉取配置（行 594，对应 Java IMS 的 `getDispatcherConfiguration`）。行 589-590 注册 `WindowInfoListener` 到 SurfaceFlinger 侧——**这是本基线窗口信息（焦点窗口/触摸区域）的来源**，dispatcher 不再自己维护窗口栈。行 572-584 还有厂商定制的 `/// M:PerfBoost init`，`dlopen` 动态加载 `PowerHal_TouchBoost`，首次阅读可跳过。

### 2.2 dispatchOnce：一轮循环的骨架

`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`

```cpp
// 行 630-664
void InputDispatcher::dispatchOnce() {
    nsecs_t nextWakeupTime = LONG_LONG_MAX;
    { // acquire lock
        std::scoped_lock _l(mLock);                                     // 633
        mDispatcherIsAlive.notify_all();                               // 634：存活报告
        if (!haveCommandsLocked()) {
            dispatchOnceInnerLocked(&nextWakeupTime);                   // 639
        }
        if (runCommandsLockedInterruptable()) {                         // 644
            nextWakeupTime = LONG_LONG_MIN;                             // 645：有命令立即再醒
        }
        const nsecs_t nextAnrCheck = processAnrsLocked();               // 650
        nextWakeupTime = std::min(nextWakeupTime, nextAnrCheck);        // 651
        if (nextWakeupTime == LONG_LONG_MAX) mDispatcherEnteredIdle.notify_all(); // 656
    } // release lock
    nsecs_t currentTime = now();
    int timeoutMillis = toMillisecondTimeoutDelay(currentTime, nextWakeupTime); // 662
    mLooper->pollOnce(timeoutMillis);                                   // 663
}
```

**逐段讲解**：`dispatchOnce` 是线程循环体（InputDispatcher.cpp 行 616-617 传入 `InputThread`）。优先级：**先跑命令**（行 638-640），没有命令才派发事件；命令执行后强制 `nextWakeupTime = LONG_LONG_MIN`（行 645）让下一轮立即处理。ANR 检查并入本轮（行 650），与派发/命令的唤醒时间取 min（行 651）。最后释放锁再 `pollOnce`（行 663）——持锁时间越短，App 回 ACK 写入 socket 时越不容易被阻塞。

```mermaid
flowchart TD
    A["dispatchOnce 行630 持锁"] --> B{"有命令吗"}
    B -->|无| C["dispatchOnceInnerLocked 行639"]
    B -->|有| D["跳过派发"]
    C --> E["runCommandsLockedInterruptable 行644"]
    D --> E
    E --> F{"运行过命令"}
    F -->|是| G["nextWakeupTime 设为立即 行645"]
    F -->|否| H["processAnrsLocked 行650"]
    G --> H
    H --> I["取 min 唤醒时间 行651"]
    I --> J["解锁 pollOnce 行663"]
```

### 2.3 dispatchOnceInnerLocked：取事件与丢弃判定

`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`

```cpp
// 行 774-820（节选）
if (!mPendingEvent) {
    if (mInboundQueue.empty()) {
        // 没有事件时尝试合成按键重复
        if (mKeyRepeatState.lastKeyEntry && currentTime >= mKeyRepeatState.nextRepeatTime)
            mPendingEvent = synthesizeKeyRepeatLocked(currentTime);     // 786
        if (!mPendingEvent) return;                                     // 795
    } else {
        mPendingEvent = mInboundQueue.front();                          // 800
        mInboundQueue.pop_front();                                      // 801
    }
    if (mPendingEvent->policyFlags & POLICY_FLAG_PASS_TO_USER)
        pokeUserActivityLocked(*mPendingEvent);                         // 807
}
bool done = false;
DropReason dropReason = DropReason::NOT_DROPPED;
if (!(mPendingEvent->policyFlags & POLICY_FLAG_PASS_TO_USER))
    dropReason = DropReason::POLICY;                                    // 817
else if (!mDispatchEnabled)
    dropReason = DropReason::DISABLED;                                  // 819
// 行 826-893：按类型分派（KEY 节选）
case EventEntry::Type::KEY: {
    if (isAppSwitchDue) dropReason = DropReason::APP_SWITCH;            // 883
    if (dropReason == DropReason::NOT_DROPPED && isStaleEvent(currentTime, *keyEntry))
        dropReason = DropReason::STALE;                                 // 887
    if (dropReason == DropReason::NOT_DROPPED && mNextUnblockedEvent)
        dropReason = DropReason::BLOCKED;                               // 890
    done = dispatchKeyLocked(currentTime, keyEntry, &dropReason, nextWakeupTime); // 892
    break;
}
// 行 930-938：收尾
if (done) {
    if (dropReason != DropReason::NOT_DROPPED)
        dropInboundEventLocked(*mPendingEvent, dropReason);             // 932
    mLastDropReason = dropReason;
    releasePendingEventLocked();                                        // 936
    *nextWakeupTime = LONG_LONG_MIN;                                    // 937
}
```

**逐段讲解**：`mPendingEvent` 为空时优先从 `mInboundQueue` 取（行 800-801），队列空则尝试合成按键重复（行 786）。行 806-807 只对 `PASS_TO_USER` 事件唤醒用户活动（亮屏）。丢弃判定有四个来源：策略（行 817）、分发禁用（行 819）、App 切换抢占（行 883）、过期（行 887）、阻塞（行 890）。`isStaleEvent`（行 941-943）判定 `currentTime - eventTime >= mStaleEventTimeout`。`done` 为真时统一释放 pending 并强制下一轮立即醒（行 937）。

| DropReason | 触发条件 | 行号 |
|---|---|---|
| `POLICY` | 无 `POLICY_FLAG_PASS_TO_USER` | 816-817 |
| `DISABLED` | `mDispatchEnabled == false` | 818-819 |
| `APP_SWITCH` | HOME/ENDCALL 抢占超时 | 878-884 |
| `STALE` | 事件超过 stale timeout | 886-887 |
| `BLOCKED` | `mNextUnblockedEvent` 存在 | 889-890 |

### 2.4 目标查找：触摸与按键两条路

`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`

```cpp
// 行 1680-1743（dispatchMotionLocked 节选）
if (isPointerEvent) {
    injectionResult = findTouchedWindowTargetsLocked(currentTime, *entry, inputTargets,
            nextWakeupTime, &conflictingPointerActions);                // 1707-1709
} else {
    injectionResult = findFocusedWindowTargetsLocked(currentTime, *entry, inputTargets,
            nextWakeupTime);                                            // 1712-1713
}
if (injectionResult == InputEventInjectionResult::PENDING) return false; // 1715
setInjectionResult(*entry, injectionResult);
if (injectionResult == InputEventInjectionResult::TARGET_MISMATCH) return true; // 1720
if (injectionResult != InputEventInjectionResult::SUCCEEDED) {
    synthesizeCancelationEventsForMonitorsLocked(options);             // 1728
    return true;
}
addGlobalMonitoringTargetsLocked(inputTargets, getTargetDisplayId(*entry)); // 1733
if (conflictingPointerActions)
    synthesizeCancelationEventsForAllConnectionsLocked(options);       // 1739
dispatchEventLocked(currentTime, entry, inputTargets);                  // 1741
```

**逐段讲解**：触摸/指针事件走 `findTouchedWindowTargetsLocked`（行 1708），非触摸（轨迹球等）走 `findFocusedWindowTargetsLocked`（行 1713）。返回值 `PENDING` 表示还要等（如等焦点窗口出现），直接返回 false 让 `mPendingEvent` 保留（行 1715）；`TARGET_MISMATCH`/失败则发取消事件（行 1720-1729）。成功后再加入全局 monitor 目标（行 1733）并调 `dispatchEventLocked`（行 1741）。

`findFocusedWindowTargetsLocked`（行 1915）遇到「有聚焦 App、无聚焦窗口」（行 1944）时取 `getDispatchingTimeout(DEFAULT_INPUT_DISPATCHING_TIMEOUT)`（行 1947-1948），设 `mNoFocusedWindowTimeoutTime = currentTime + timeout`（行 1949）并返回 `PENDING`（行 1956）；超时由 `processAnrsLocked`（行 702-711）触发 ANR，窗口出现则 `resetNoFocusedWindowTimeoutLocked()`（行 1969）。两者都为空则直接丢弃（行 1927-1931）。

`findTouchedWindowTargetsLocked`（行 2036）的关键检查：跳过 `PAUSE_DISPATCHING` 窗口（行 2186-2189）；`hasResponsiveConnectionLocked`（行 2193）为 false 则跳过该窗口（行 2197）；`computeTouchOcclusionInfoLocked` + `isTouchTrustedLocked`（行 2203-2204）处理遮挡导致的不信任触摸。

| 查找路径 | 入口 | 触发条件 |
|---|---|---|
| `findTouchedWindowTargetsLocked` | 行 2036 | 指针/触摸事件（行 1708） |
| `findFocusedWindowTargetsLocked` | 行 1915 | 非触摸事件（行 1713） |

```mermaid
flowchart TD
    A["dispatchMotionLocked 行1680"] --> B{"isPointerEvent"}
    B -->|是| C["findTouchedWindowTargetsLocked 行2036"]
    B -->|否| D["findFocusedWindowTargetsLocked 行1915"]
    C --> E{"有响应连接 行2193"}
    E -->|否| F["跳过该窗口 行2197"]
    E -->|是| G["遮挡检测 行2203"]
    D --> H{"有聚焦 App 无窗口"}
    H -->|是| I["启动 ANR 计时 行1949 返回 PENDING"]
    H -->|否| G
    G --> J["dispatchEventLocked 行1741"]
```

### 2.5 dispatch cycle：outbound → waitQueue + ANR 登记

`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`

```cpp
// 行 2933-3024（prepareDispatchCycleLocked 节选）
void InputDispatcher::prepareDispatchCycleLocked(nsecs_t currentTime,
        const sp<Connection>& connection, std::shared_ptr<EventEntry> eventEntry,
        const InputTarget& inputTarget) {
    ...
    bool wasEmpty = connection->outboundQueue.empty();                  // 3006
    // 构造 DispatchEntry 并 push_back
    connection->outboundQueue.push_back(dispatchEntry.release());       // 3170
    if (wasEmpty && !connection->outboundQueue.empty())
        startDispatchCycleLocked(currentTime, connection);              // 3023-3024
}
// 行 3260-3276（startDispatchCycleLocked 开头）
void InputDispatcher::startDispatchCycleLocked(nsecs_t currentTime,
        const sp<Connection>& connection) {
    while (connection->status == Connection::Status::NORMAL &&
           !connection->outboundQueue.empty()) {                        // 3271
        DispatchEntry* dispatchEntry = connection->outboundQueue.front();
        dispatchEntry->deliveryTime = currentTime;                      // 3273
        const std::chrono::nanoseconds timeout = getDispatchingTimeoutLocked(connection); // 3274
        dispatchEntry->timeoutTime = currentTime + timeout.count();     // 3275
```

**逐段讲解**：`prepareDispatchCycleLocked` 把事件包装成 `DispatchEntry` 放入该连接的 `outboundQueue`（行 3170）；如果该队列原来为空，说明没有正在进行的 cycle，立即启动（行 3023-3024）。`startDispatchCycleLocked`（行 3260）逐条处理 outbound：记录投递时间（行 3273），算出超时时刻（行 3274-3275）——**这就是 ANR 的起点**。

```cpp
// 行 3286-3295 / 3332-3350：通过 InputPublisher 发布
status = connection->inputPublisher.publishKeyEvent(dispatchEntry->seq,
        dispatchEntry->resolvedEventId, keyEntry.deviceId, keyEntry.source, keyEntry.displayId,
        std::move(hmac), dispatchEntry->resolvedAction, dispatchEntry->resolvedFlags,
        keyEntry.keyCode, keyEntry.scanCode, keyEntry.metaState, keyEntry.repeatCount,
        keyEntry.downTime, keyEntry.eventTime);                         // 3286-3294
...
status = connection->inputPublisher.publishMotionEvent(dispatchEntry->seq, ...,
        motionEntry.pointerCount, motionEntry.pointerProperties, usingCoords); // 3332-3350
// 行 3430-3438：outbound → waitQueue，并登记 ANR
connection->outboundQueue.erase(std::remove(connection->outboundQueue.begin(),
        connection->outboundQueue.end(), dispatchEntry));                // 3430-3432
connection->waitQueue.push_back(dispatchEntry);                          // 3434
if (connection->responsive)
    mAnrTracker.insert(dispatchEntry->timeoutTime,
                       connection->inputChannel->getConnectionToken());  // 3436-3437
```

**逐段讲解**：`InputPublisher::publishKeyEvent`/`publishMotionEvent`（行 3286、3332）把事件写进 InputChannel 的 socket。发布成功后，条目从 `outboundQueue` 删除（行 3430-3432）、移入 `waitQueue`（行 3434），并按 `timeoutTime` 登记到 `mAnrTracker`（行 3436-3437）——只有 responsive 的连接才登记。`getDispatchingTimeoutLocked`（行 733-744）优先取窗口自身的 dispatchingTimeout，否则用 `DEFAULT_INPUT_DISPATCHING_TIMEOUT`。

| 队列/结构 | 行号 | 内容 | 生命周期 |
|---|---|---|---|
| `mInboundQueue` | 1006-1008 | 全局待处理事件 | 入队→被取为 mPendingEvent |
| `outboundQueue` | 3170 | 每连接待发布 | prepare→publish |
| `waitQueue` | 3434 | 已发布待 ACK | publish→ACK 或 ANR |
| `mAnrTracker` | 3436 | 超时时刻→token | insert→ACK 时 erase（行 5803） |

### 2.6 ACK、ANR 判定与超时算法

`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`

```cpp
// 行 3570-3596：App 回包处理
Result<InputPublisher::ConsumerResponse> result =
        connection->inputPublisher.receiveConsumerResponse();           // 3573-3574
if (std::holds_alternative<InputPublisher::Finished>(*result)) {
    const InputPublisher::Finished& finish = std::get<InputPublisher::Finished>(*result);
    finishDispatchCycleLocked(currentTime, connection, finish.seq, finish.handled,
                              finish.consumeTime);                      // 3583-3584
}
// 行 698-731：ANR 检查
nsecs_t InputDispatcher::processAnrsLocked() {
    const nsecs_t currentTime = now();
    nsecs_t nextAnrCheck = LONG_LONG_MAX;
    if (mNoFocusedWindowTimeoutTime.has_value() && mAwaitedFocusedApplication != nullptr) {
        if (currentTime >= *mNoFocusedWindowTimeoutTime) {
            processNoFocusedWindowAnrLocked();                          // 704
            return LONG_LONG_MIN;
        } else nextAnrCheck = *mNoFocusedWindowTimeoutTime;              // 710
    }
    nextAnrCheck = std::min(nextAnrCheck, mAnrTracker.firstTimeout());   // 715
    if (currentTime < nextAnrCheck) return nextAnrCheck;                 // 716-717
    sp<Connection> connection = getConnectionLocked(mAnrTracker.firstToken()); // 721
    connection->responsive = false;                                      // 726
    mAnrTracker.eraseToken(connection->inputChannel->getConnectionToken()); // 728
    onAnrLocked(connection);                                             // 729
    return LONG_LONG_MIN;
}
```

**逐段讲解**：App 通过 InputChannel 回 `Finished` 消息（行 3580-3584），`finishDispatchCycleLocked` 最终经 `doDispatchCycleFinishedCommand`（行 5761）把条目从 waitQueue 删除并从 `mAnrTracker.erase`（行 5803）。`processAnrsLocked` 每轮被 `dispatchOnce` 调用（行 650）：先检查「无焦点窗口」ANR（行 702-711），再取 `mAnrTracker.firstTimeout()`（行 715），未到期则作为下次唤醒时间（行 716-717），到期则标记连接不响应（行 726）并 `onAnrLocked`（行 729）。`onAnrLocked(connection)`（行 5849-5882）会再次确认 waitQueue 非空（行 5855），取最老条目构造 reason（行 5868-5874），调 `mPolicy->notifyWindowUnresponsive`（JNI cpp 行 845）。

**ANR 超时算法（可演算）**：

```
 DEFAULT_INPUT_DISPATCHING_TIMEOUT
   = UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS × HwTimeoutMultiplier()
   = 5000 ms × ro.hw_timeout_multiplier（默认 1）
   = 5000 ms（默认）                                    // InputDispatcher.cpp 行 86-88

 timeoutTime = deliveryTime + timeout                   // 行 3273-3275
 某事件 deliveryTime = 10000 ms，ro.hw_timeout_multiplier = 1
   → timeoutTime = 10000 + 5000 = 15000 ms
 若 15000 ms 前收到 Finished → mAnrTracker.erase，无 ANR
 若 currentTime >= 15000 ms → processAnrsLocked 触发 onAnrLocked
 若 ro.hw_timeout_multiplier = 2 → timeoutTime = 20000 ms（车厂常放大）
```

| 常量 | 值 | 定义位置 |
|---|---|---|
| `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS` | 5000 | `IInputConstants.aidl` 行 26 |
| `HwTimeoutMultiplier()` | `GetIntProperty("ro.hw_timeout_multiplier", 1)` | `system/libbase/include/android-base/properties.h` 行 100-102 |
| `APP_SWITCH_TIMEOUT` | 500 ms | InputDispatcher.cpp 行 93 |
| `STALE_EVENT_TIMEOUT` | 10 s × multiplier | InputDispatcher.cpp 行 95 |
| `SLOW_EVENT_PROCESSING_WARNING_TIMEOUT` | 2 s | InputDispatcher.cpp 行 98 |

```mermaid
sequenceDiagram
    participant DS as InputDispatcher
    participant IQ as mInboundQueue
    participant OQ as outboundQueue
    participant WQ as waitQueue
    participant AT as mAnrTracker
    participant APP as App InputChannel
    DS->>IQ: enqueueInboundEventLocked 行1008
    DS->>IQ: pop_front 成为 mPendingEvent 行800
    DS->>OQ: prepareDispatchCycle 行3170
    DS->>DS: startDispatchCycle 算 timeoutTime 行3275
    DS->>APP: publishKeyEvent 行3286
    DS->>WQ: push_back 行3434
    DS->>AT: insert timeoutTime 行3436
    alt App 及时 ACK
        APP-->>DS: Finished 行3580
        DS->>WQ: finishDispatchCycle 行3583
        DS->>AT: erase 行5803
    else 超时未 ACK
        DS->>AT: firstTimeout 到期 行715
        DS->>DS: responsive false 行726
        DS->>DS: onAnrLocked 行729
    end
```

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 一次按键从入队到 ACK

```mermaid
sequenceDiagram
    participant RD as InputReader 线程
    participant IB as mInboundQueue
    participant DT as InputDispatcher 线程
    participant NIM as NativeInputManager
    participant W as 目标窗口
    participant Q as waitQueue

    RD->>IB: flush 推入 NotifyKeyArgs
    IB->>IB: enqueueInboundEventLocked 行1008
    DT->>DT: dispatchOnce 行630
    DT->>IB: pop_front 行800
    DT->>DT: 检查 PASS_TO_USER 与 STALE 行816 886
    DT->>DT: dispatchKeyLocked 行892
    DT->>DT: findFocusedWindowTargetsLocked 行1915
    DT->>DT: dispatchEventLocked 行1799
    DT->>DT: prepareDispatchCycleLocked 行2933
    DT->>W: publishKeyEvent 行3286
    DT->>Q: 移入 waitQueue 行3434
    W-->>DT: Finished 行3580
    DT->>DT: finishDispatchCycleLocked 行3583
    Note over DT: mAnrTracker.erase 行5803
```

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. InputDispatcher 的核心职责是什么？
**常考厂商**：所有（基础必问）
**考点**：队列模型与三级缓冲。

**答案**：
1. 从 `mInboundQueue`（行 1006-1008）取事件，按类型做丢弃判定（行 816-820）与目标查找（行 1707-1713）。
2. 为每个目标连接构造 `DispatchEntry` 放入 `outboundQueue`（行 3170），再经 `InputPublisher` 发布（行 3286/3332）。
3. 发布后移入 `waitQueue`（行 3434）并登记 `mAnrTracker`（行 3436）。
4. 收到 `Finished`（行 3580）则完成 cycle；超时则 `onAnrLocked`（行 729）。
5. 每轮 `dispatchOnce`（行 630）把命令、派发、ANR 检查统一调度，`pollOnce` 等待（行 663）。

**加分项 / 面试官追问**：追问「为什么要三级队列？」→ 让「找目标」「发布」「等 ACK」解耦；ANR 只需扫 waitQueue，不必扫全局队列。

### Q2. `dispatchOnce` 一轮里做了哪几件事？顺序如何？
**常考厂商**：字节跳动 / 小米 / OPPO
**考点**：命令优先于派发。

**答案**：
1. 持锁（行 633），`mDispatcherIsAlive.notify_all()`（行 634）。
2. `haveCommandsLocked()` 为假才 `dispatchOnceInnerLocked`（行 638-640）——**命令优先**。
3. `runCommandsLockedInterruptable()`（行 644），执行过则 `nextWakeupTime = LONG_LONG_MIN`（行 645）。
4. `processAnrsLocked()`（行 650），与 `nextWakeupTime` 取 min（行 651）。
5. 解锁后 `mLooper->pollOnce(timeoutMillis)`（行 663）。

**加分项 / 面试官追问**：追问「为什么命令优先？」→ 焦点变化、窗口移除等命令会改变目标查找结果；先跑命令再用最新状态派发，避免把事件发给已失效窗口。

### Q3. 事件在什么情况下会被丢弃？
**常考厂商**：字节跳动 / 华为 / 小米
**考点**：DropReason 分类。

**答案**：
1. `POLICY`：无 `POLICY_FLAG_PASS_TO_USER`（行 816-817），该标志由 JNI 策略回调补上（cpp 行 1291）。
2. `DISABLED`：`mDispatchEnabled == false`（行 818-819）。
3. `APP_SWITCH`：HOME/ENDCALL 抢占超时（行 878-884，`APP_SWITCH_TIMEOUT = 500ms` 行 93）。
4. `STALE`：`currentTime - eventTime >= mStaleEventTimeout`（行 886-887、941-943；超时 10s × multiplier，行 95）。
5. `BLOCKED`：`mNextUnblockedEvent` 存在（行 889-890）。
6. 丢弃时统一 `dropInboundEventLocked`（行 932）。

**加分项 / 面试官追问**：追问「STALE 和 ANR 有什么区别？」→ STALE 是事件本身太旧（入队太久），在派发前丢弃；ANR 是已发布的事件等待 App ACK 超时，会报给 Java 层。

### Q4. 触摸事件是怎么找到目标窗口的？
**常考厂商**：所有（高频）
**考点**：findTouchedWindowTargetsLocked 与响应性检查。

**答案**：
1. `dispatchMotionLocked`（行 1680）判断 `isPointerEvent`（行 1698），是则调 `findTouchedWindowTargetsLocked`（行 1708），否则调 `findFocusedWindowTargetsLocked`（行 1713）。
2. 新手势（DOWN/SCROLL/HOVER）时重置 `tempTouchState`（行 2074-2091）。
3. 按坐标找窗口，逐个检查 `PAUSE_DISPATCHING`（行 2186-2189）与 `hasResponsiveConnectionLocked`（行 2193），不响应则跳过（行 2197）。
4. 做遮挡检测 `isTouchTrustedLocked`（行 2204）。
5. 成功后加全局 monitor（行 1733）并 `dispatchEventLocked`（行 1741）。

**加分项 / 面试官追问**：追问「App 卡住时会把触摸发给它吗？」→ 不会，`hasResponsiveConnectionLocked` 为 false 就跳过（行 2193-2197）；这也是 `shouldPruneInboundQueueLocked`（行 949-1004）丢弃积压事件的原因。

### Q5. 「有聚焦 App 但没有聚焦窗口」为什么会触发 ANR？
**常考厂商**：华为 / 小米 / 车厂
**考点**：启动过渡态的兼容行为。

**答案**：
1. `findFocusedWindowTargetsLocked`（行 1915）发现 `focusedWindowHandle == nullptr` 但 `focusedApplicationHandle != nullptr`（行 1944）。
2. 首次发现时取 `getDispatchingTimeout(DEFAULT_INPUT_DISPATCHING_TIMEOUT)`（行 1947-1948），设 `mNoFocusedWindowTimeoutTime = currentTime + timeout`（行 1949）。
3. 事件返回 `PENDING`（行 1956），`nextWakeupTime` 指向该时刻（行 1955）。
4. `processAnrsLocked`（行 702-711）到点后 `processNoFocusedWindowAnrLocked()`（行 704），后者做最终状态检查（行 672-691）确认仍无焦点窗口才 `onAnrLocked(mAwaitedFocusedApplication)`（行 690）。
5. 若窗口出现则 `resetNoFocusedWindowTimeoutLocked()`（行 1969）。

**加分项 / 面试官追问**：追问「为什么只在有 App 没窗口时才等？」→ 注释 1939-1943：App 启动中可能稍后添加窗口；既没 App 又没窗口就直接丢弃（行 1927-1931）。

### Q6. dispatch cycle 是什么？outbound 和 waitQueue 怎么流转？
**常考厂商**：字节跳动 / OPPO / 腾讯
**考点**：发布与 ACK 的生命周期。

**答案**：
1. `prepareDispatchCycleLocked`（行 2933）构造 `DispatchEntry` 放入 `outboundQueue`（行 3170）；队列原为空则 `startDispatchCycleLocked`（行 3023-3024）。
2. `startDispatchCycleLocked`（行 3260）逐条处理：记录 `deliveryTime`（行 3273）、算 `timeoutTime = currentTime + timeout`（行 3274-3275）。
3. `InputPublisher::publishKeyEvent`/`publishMotionEvent`（行 3286/3332）写入 InputChannel。
4. 发布成功后从 `outboundQueue` 删除（行 3430-3432）、移入 `waitQueue`（行 3434）、`mAnrTracker.insert`（行 3436）。
5. App 回 `Finished`（行 3580）→ `finishDispatchCycleLocked`（行 3583）→ 从 waitQueue 删除并从 `mAnrTracker.erase`（行 5803）。

**加分项 / 面试官追问**：追问「一个事件能同时发给多个窗口吗？」→ 能，`dispatchEventLocked`（行 1799）遍历 `inputTargets`（含全局 monitor），每个目标一个 cycle。

### Q7. ANR 超时 5 秒是怎么算出来的？
**常考厂商**：华为 / 小米 / 车厂 / 大疆
**考点**：超时倍率算法（可演算）。

**答案**：
1. `DEFAULT_INPUT_DISPATCHING_TIMEOUT = UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS × HwTimeoutMultiplier()`（行 86-88）。
2. `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS = 5000`（`IInputConstants.aidl` 行 26）。
3. `HwTimeoutMultiplier()` 读取系统属性 `ro.hw_timeout_multiplier`，默认 1（`system/libbase/include/android-base/properties.h` 行 100-102）。
4. 默认 5000 ms；若属性设为 2，则 10000 ms。`getDispatchingTimeoutLocked`（行 733-744）优先用窗口自身的 timeout，monitor 连接用 `mMonitorDispatchingTimeout`（行 557）。
5. `timeoutTime = deliveryTime + timeout`（行 3275），`mAnrTracker.firstTimeout()`（行 715）决定下次检查时刻。
6. `STALE_EVENT_TIMEOUT = 10s × multiplier`（行 95），`APP_SWITCH_TIMEOUT = 500ms`（行 93）。

**加分项 / 面试官追问**：追问「为什么车厂要改倍率？」→ 车机/大屏输入延迟更敏感或 App 启动更慢，`ro.hw_timeout_multiplier` 可统一放大 ANR 容限，避免误报。

### Q8. `mAnrTracker` 如何工作？
**常考厂商**：字节跳动 / 小米
**考点**：超时跟踪的数据结构与生命周期。

**答案**：
1. 事件发布后 `mAnrTracker.insert(dispatchEntry->timeoutTime, token)`（行 3436-3437），仅 responsive 连接登记。
2. `dispatchOnce` 每轮调 `processAnrsLocked`（行 650），取 `firstTimeout()`（行 715）与 `nextWakeupTime` 取 min。
3. 未到期直接返回（行 716-717），无需额外定时器。
4. 到期取 `firstToken()` 找连接（行 721），置 `responsive = false`（行 726）、`eraseToken`（行 728）、`onAnrLocked`（行 729）。
5. ACK 到达时 `mAnrTracker.erase(timeoutTime, token)`（行 5803）。

**加分项 / 面试官追问**：追问「`onAnrLocked(connection)` 为什么还要检查 waitQueue？」→ 注释 5853-5854：策略可能扩展过超时，期间 App 已恢复；(行 5855) 若 waitQueue 已空则不报 ANR。

### Q9. `POLICY_FLAG_TRUSTED` / `PASS_TO_USER` 分别代表什么？
**常考厂商**：华为 / 字节跳动
**考点**：事件可信度与策略放行的区别。

**答案**：
1. `TRUSTED` 表示事件来自真实设备而非注入；`enqueueInboundEventLocked` 对 KEY 事件断言必须有它（行 1013-1015）。Reader 侧的按键重复合成也要求 trusted（行 1523）。
2. `PASS_TO_USER` 表示策略允许交给 App；缺失时 `dispatchOnceInnerLocked` 置 `DropReason::POLICY`（行 816-817）。
3. 该标志由 JNI `NativeInputManager::interceptKeyBeforeQueueing`（cpp 行 1216-1251）经 JNI 问 Java/WMS 后，`handleInterceptActions`（cpp 行 1288-1297）设置；untrusted 事件在 interactive 时直接放行（cpp 行 1248-1250）。
4. reader 产出的 policyFlags 来自 `.kl` 文件（03 篇 Q7），是「初级标志」。

**加分项 / 面试官追问**：追问「注入事件能触发 ANR 吗？」→ 注入事件走相同的 outbound/waitQueue/ANR 流程（行 4207 等 `enqueueInboundEventLocked` 调用点），但缺少 TRUSTED 会受策略限制。

### Q10. 怎么定位输入 ANR？
**常考厂商**：所有（综合）
**考点**：调试方法论。

**答案**：
1. `adb shell dumpsys input` 的 `Input Dispatcher State` 段看 `mInboundQueue`、`waitQueue` 长度与 `Last ANR state`（由 `updateLastAnrStateLocked`，行 5876/5887 写入）。
2. 日志关注 `onAnrLocked` 构造的 reason（行 5870-5874）：`%s is not responding. Waited %dms for %s`，能直接看出等了哪个事件多久。
3. 确认 `ro.hw_timeout_multiplier`（`adb shell getprop ro.hw_timeout_multiplier`），换算实际超时。
4. `adb shell dumpsys input | grep -i "is not responding"` 查历史 ANR。
5. 区分「无焦点窗口 ANR」（行 5884-5894，reason 是 `does not have a focused window`）与「连接无响应 ANR」（行 5849）。

**加分项 / 面试官追问**：追问「waitQueue 很长一定是 ANR 吗？」→ 不一定；只有最老条目超过 `timeoutTime` 才触发（行 715）。长队列说明 App 处理慢，可能尚未超时。

---

## 5. 新手阅读指引

### 阶段一：鸟瞰（30 分钟）

#### 第 1 步：认清三级队列
- **读什么**：本文 1.4 结构图；`InputDispatcher.cpp` 行 1006-1008（inbound 入队）、3170（outbound 入队）、3434（waitQueue 入队）。
- **为什么读**：三级队列是 dispatcher 全部设计的骨架。
- **答案要点**：inbound 全局单条；outbound/waitQueue 每连接一条；ANR 只扫 waitQueue。
- **自测问题**：ANR 计时登记在哪一步？（答：发布后移入 waitQueue 时，行 3436。）

#### 第 2 步：定位 dispatchOnce
- **读什么**：`InputDispatcher.cpp` 行 630-664。
- **为什么读**：这是 dispatcher 线程每轮循环的入口。
- **答案要点**：命令优先于派发（行 638-640）；ANR 检查并入循环（行 650）；解锁后 pollOnce（行 663）。
- **自测问题**：为什么命令优先？（答：焦点/窗口变化要先生效。）

### 阶段二：跟一次事件走完（1 小时）

#### 第 3 步：取事件与丢弃判定
- **读什么**：`InputDispatcher.cpp` 行 774-938、941-943。
- **为什么读**：理解 `mPendingEvent` 与五类 DropReason。
- **答案要点**：从 inbound pop_front（行 800-801）；策略/禁用/抢占/过期/阻塞五种丢弃（行 816-890）；done 后释放（行 936）。
- **自测问题**：STALE 和 ANR 的区别？（答：前者派发前丢弃，后者派发后等 ACK 超时。）

#### 第 4 步：目标查找与 dispatch cycle
- **读什么**：行 1680-1743、1915-1966、2933-3024、3260-3276、3430-3438。
- **为什么读**：这是「事件发给谁、怎么发、何时算 ANR」的完整链路。
- **答案要点**：触摸/按键两条查找路（行 1708/1713）；无焦点窗口计时（行 1949）；publish（行 3286）；outbound→waitQueue + ANR 登记（行 3434/3436）。
- **自测问题**：`timeoutTime` 在哪算？（答：行 3275，`deliveryTime + timeout`。）

### 阶段三：ANR 与验证（1 小时）

#### 第 5 步：ANR 触发与超时算法
- **读什么**：行 698-731、733-744、5849-5894；`IInputConstants.aidl` 行 26；`properties.h` 行 100-102。
- **为什么读**：这是输入 ANR 的判定源头与倍率算法。
- **答案要点**：`processAnrsLocked` 每轮检查（行 650）；默认 5000 ms × ro.hw_timeout_multiplier；到期标记不响应并 `onAnrLocked`（行 726/729）；两类 ANR reason（行 5870/5885）。
- **自测问题**：倍率为 2 时默认超时多少？（答：10000 ms。）

### 阶段四：动手验证（30 分钟）

```bash
# 1. 看 dispatcher 全量状态：队列长度、ANR 历史
adb shell dumpsys input | sed -n '/Input Dispatcher State/,$p'
# 2. 只看 ANR 历史
adb shell dumpsys input | grep -i "not responding"
# 3. 看超时倍率属性（对应 HwTimeoutMultiplier properties.h 行100）
adb shell getprop ro.hw_timeout_multiplier
# 4. 制造一次输入 ANR 后抓取日志（对应 onAnrLocked reason 行5870）
```

**观察重点**：`dumpsys input` 的 `Last ANR state` 段由 `updateLastAnrStateLocked`（行 5896 起）写入，能直接对照 `onAnrLocked` 构造的 reason（行 5870-5874）。

---

## 6. 边界说明

### 深入分析（强耦合的 Native 环节）
- **InputChannel / InputPublisher**：`publishKeyEvent`（行 3286）与 `receiveConsumerResponse`（行 3574）通过 InputChannel socket 与 App 通信；socket 内部与 Binder 传递 fd 的机制属 `ims/06_input_channel`，本文只列调用点。
- **Java 策略回调**：`notifyWindowUnresponsive`（JNI cpp 行 845）与 `notifyNoFocusedWindowAnr`（cpp 行 826）把 ANR 报给 Java IMS；Java 侧如何弹窗/记账属 `ims/08_input_anr`。
- **窗口信息来源**：行 589-590 向 `SurfaceComposerClient` 注册 `WindowInfoListener`；窗口栈/焦点归属 WMS，本文只描述 dispatcher 消费这些信息。

### 简要说明（弱相关）
- **按键重复合成**：`synthesizeKeyRepeatLocked`（行 786）与 `mConfig.keyRepeatTimeout`（行 1543）属按键行为，展开见 `ims/09_injection_keymap`。
- **延迟统计**：`mLatencyTracker`（行 569、3589）属性能专题 `ims/10_latency_perf`。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 InputDispatcher"]
    RD["InputReader 与过滤链"]
    ICH["InputChannel App 连接"]
    NIM["NativeInputManager JNI"]
    WMS["WindowManagerService"]
    SF["SurfaceComposerClient 窗口信息"]
    JIMS["Java IMS 与 ANR 处理"]
    RD -->|"规范化事件 行1741"| SELF
    SELF -->|"publishKeyEvent 行3286"| ICH
    ICH -->|"Finished 行3580"| SELF
    SELF -->|"策略回调"| NIM
    NIM --> JIMS
    SELF -->|"焦点与窗口信息 行589"| SF
    SF --> WMS
    SELF -->|"ANR 通知 cpp 行845"| JIMS
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件(相对 AOSP 根) | 处理的主要业务 |
|---|---|---|---|
| InputReader / blocker / classifier | 接收规范化事件 | `frameworks/native/services/inputflinger/reader/InputReader.cpp` | 事件加工与过滤 |
| InputChannel / App | `publishXxx` 与 `Finished` | `frameworks/native/libs/input/InputTransport.cpp` | 跨进程事件传输与 ACK |
| NativeInputManager（JNI） | 策略回调与 ANR 通知 | `frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp` | Java↔native 桥 |
| WindowManagerService | 焦点窗口、触摸区域、超时配置 | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 窗口管理与焦点 |
| SurfaceComposerClient | `WindowInfoListener`（行 589-590） | `frameworks/native/services/surfaceflinger/` | 窗口信息同步 |
| Java IMS / ANR 处理 | `notifyWindowUnresponsive`（cpp 行 845） | `frameworks/base/services/core/java/com/android/server/input/InputManagerService.java` | ANR 上报与 UI |

### 7.3 逐模块业务说明

**1. InputReader 与过滤链 —— 上游生产者。** reader 的 `flush()`（InputReader.cpp 行 142）经 blocker/classifier 调 `notifyKey`/`notifyMotion`，最终进入 `enqueueInboundEventLocked`（行 1006）。**业务边界**：reader 负责语义化，dispatcher 负责投递；dispatcher 不解析坐标来源。

**2. InputChannel / App —— 投递与 ACK 对端。** dispatcher 用 `InputPublisher::publishKeyEvent`（行 3286）写事件，App 回 `Finished`（行 3580）。**业务边界**：App 侧的事件消费（`InputEventReceiver`）属 `ims/07_app_receive`；dispatcher 只管发布与等 ACK。

**3. NativeInputManager（JNI）—— 策略与 ANR 桥。** 入队前 `interceptKeyBeforeQueueing`（cpp 行 1216）决定 `PASS_TO_USER`；ANR 时 `notifyWindowUnresponsive`（cpp 行 845）报给 Java。**业务边界**：策略判定归 Java/WMS；dispatcher 只执行判定结果。

**4. WindowManagerService —— 目标信息源。** `getFocusedWindowHandleLocked`（行 1921）与 `findTouchedWindowTargetsLocked`（行 2036）依赖窗口信息；行 589-590 从 SurfaceComposerClient 订阅。**业务边界**：窗口布局、焦点归属归 WMS；dispatcher 只按给定信息选择目标并检测响应性。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点
1. **「ANR 一定是 App 主线程卡死」——不一定**：无焦点窗口 ANR（行 5884）是启动过渡态问题；连接无响应 ANR（行 5849）才是 ACK 超时。
2. **`mPendingEvent` 不是队列**：它是当前正在处理的单个事件（行 551），队列是 `mInboundQueue`。
3. **「发布后事件就没了」——错**：发布后移入 `waitQueue`（行 3434）并登记 ANR（行 3436），直到 ACK。
4. **`STALE` ≠ `ANR`**：STALE 在派发前按事件时间判定（行 941-943）；ANR 在派发后按 ACK 超时判定（行 715）。
5. **`POLICY_FLAG_PASS_TO_USER` 不是 reader 设的**：由 JNI 策略回调补上（cpp 行 1291）。

### 8.2 调试命令
```bash
adb shell dumpsys input | sed -n '/Input Dispatcher State/,$p'
adb shell getprop ro.hw_timeout_multiplier
```

### 8.3 版本差异（本基线现状）
- `InputDispatcher` 位于 `android::inputdispatcher` 命名空间（InputDispatcherFactory.cpp 行 24）。
- 构造里通过 `SurfaceComposerClient::addWindowInfosListener`（行 589-590）获取窗口信息，老博客常见「dispatcher 自己维护窗口列表」的描述需更新。
- 厂商定制：`InputDispatcher.cpp` 行 572-584 的 `/// M:PerfBoost init` 用 `dlopen` 加载 `PowerHal_TouchBoost`。

### 8.4 面试陷阱
- 问「ANR 5 秒怎么来」→ 必须答 `5000ms × ro.hw_timeout_multiplier`（行 86-88 + properties.h 行 100-102），只答「5 秒」不够。
- 问「事件怎么找窗口」→ 要分清触摸走 `findTouchedWindowTargetsLocked`（行 2036）、按键走 `findFocusedWindowTargetsLocked`（行 1915）。
- 问「dispatchOnce 顺序」→ 命令优先于派发（行 638-640），ANR 检查并入循环（行 650）。

### 8.5 与其它专题衔接

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 队列/生产者-消费者基本概念、线程与 Looper/poll 的基本直觉、App 收到事件要回执 | 不看本文能说出「事件要发给窗口，发完要等 App 回话」 | 答不出先补 `ims/06_input_channel` 的收发模型 |
| 最近发展区（借力可学会） | 三级队列（inbound/outbound/waitQueue）、`dispatchOnce` 顺序、五类 DropReason、触摸/按键两条查找路径、dispatch cycle 与 ANR 登记、ACK 与 `processAnrsLocked`、超时倍率算法 | 借助 2.2-2.6 的代码锚点，能复述「取事件 → 判定丢弃 → 找目标 → 发布 → 等 ACK/超时」 | 先看 2.2/2.3/2.5 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | `InputChannel` socket 内部（06 篇）、WMS 窗口栈与焦点归属（05 篇）、延迟统计（10 篇）、按键重复合成（09 篇） | 知道它们属于相邻专题边界即可 | 读第 6 章边界说明；按需跳转对应专题 |

**先行组织者（读前 30 秒）**：把 InputDispatcher 想成「派件总台」——所有快递先堆在总仓（`mInboundQueue`），总台每次只拿一件（`mPendingEvent`），先判断能不能送（`PASS_TO_USER`/过期/切 App 等），再查收件人（触摸按坐标找窗口，按键按焦点窗口）；确定后放到该窗口的待发架（`outboundQueue`），真正发出去就挪到「已发出等签收」架（`waitQueue`）并开始计时（`mAnrTracker`），签收（FINISHED）就销账，超时就报 ANR。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. 三级队列入队行：`mInboundQueue` 行 1006-1008 → 取出 800-801 → `outboundQueue` 行 3170 → `waitQueue` 行 3434。
2. `startDispatchCycleLocked` 行 3260-3276：`deliveryTime`（3273）与 `timeoutTime`（3275，`currentTime + timeout`），发布在行 3286 / 3332。
3. `processAnrsLocked` 行 698-731：`firstTimeout`（715）→ `responsive = false`（726）→ `onAnrLocked`（729）；ACK 走行 3580 → 行 5803 erase。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 inbound、outbound、ACK、ANR 这些词，把「一次点击/按键怎么被送到对的窗口、卡住怎么办」讲明白。

**我的 30 秒人话版**：
> 有个派件总台（InputDispatcher），所有待送事件先排总仓，总台每次只拿一件：先看这件是不是被规则禁止派送、是不是太旧了、是不是该给「回桌面」这种急事先让路；再看收件人是谁——按键盘看「现在谁有焦点」，点屏幕看「手指落在哪个最上层窗口」。定好收件人，把件放进该窗口的待发架，真正发出去后就挪到「等签收」架并按下计时器；对方及时回「收到」就销掉，超时没回就报「它没响应」（ANR）。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么总台先处理命令再派件 | 行 638-640 `haveCommandsLocked()` 为假才 `dispatchOnceInnerLocked`；行 644-645 跑过命令后 `nextWakeupTime = LONG_LONG_MIN` | 焦点/窗口变化要先跑完命令，再用最新状态派件（Q2） |
| 「等签收会计时」从哪开始 | 行 3273-3275 记录 `deliveryTime` 并算 `timeoutTime`；行 3434 移入 `waitQueue`、行 3436 登记 `mAnrTracker` | 计时起点是真正发布时，不是入总仓时（2.5 节） |
| 事件太旧和被 App 卡住是一回事吗 | 行 941-943 `isStaleEvent` 派发前判定；行 715 `firstTimeout` 派发后等 ACK | STALE 是派发前丢弃，ANR 是派发后等 ACK 超时（8.1 节） |
| 触摸和按键怎么找收件人 | 行 1708 `findTouchedWindowTargetsLocked`；行 1713 `findFocusedWindowTargetsLocked` | 触摸按坐标命中，按键按焦点窗口（2.4 节） |
| 超时 5 秒怎么算 | 行 86-88 × `IInputConstants.aidl` 行 26 × `properties.h` 行 100-102 | 5000 ms 乘 `ro.hw_timeout_multiplier`，默认倍率 1；车厂可放大（Q7） |

**本轮过关标准**：合上文档，能用「总仓 → 判定 → 收件人 → 待发架 → 等签收 + 计时」讲清一次派件，并说出「为什么命令优先于派发」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么要有 inbound / outbound / wait 三级队列，不能一条队列走到底？
   - **答**：三级分离让「找目标」「发布」「等 ACK」流水线化，ANR 只需扫 `waitQueue` 并查 `mAnrTracker`，不必扫全局队列。
   - **源码证据**：行 1006-1008 入总仓、行 3170 入 outbound、行 3434 入 waitQueue、行 3436 登记 ANR（Q1）。
2. **追问**：事件在什么情况下会被丢掉？分别对应哪些 DropReason？
   - **答**：没有 `PASS_TO_USER` 是 `POLICY`；分发禁用是 `DISABLED`；HOME/ENDCALL 抢占超时是 `APP_SWITCH`；超过 stale timeout 是 `STALE`；存在 `mNextUnblockedEvent` 是 `BLOCKED`。
   - **源码证据**：行 816-817 / 818-819 / 883 / 887 / 890；统一收尾在行 932 `dropInboundEventLocked`（Q3）。
3. **追问**：「有聚焦 App 但没有聚焦窗口」为什么不是直接丢，而是等？
   - **答**：App 启动中可能稍后添加窗口，所以首次发现时设 `mNoFocusedWindowTimeoutTime` 并返回 `PENDING`，窗口出现则重置计时，超时由 `processAnrsLocked` 触发无焦点窗口 ANR。
   - **源码证据**：行 1944-1956 计时与 PENDING；行 1969 `resetNoFocusedWindowTimeoutLocked`；行 702-711 与 Q5。
4. **追问**：`dispatchOnceInnerLocked` 里"取一个事件"之后，一次派发可能发给多个目标吗？
   - **答**：会。`dispatchMotionLocked` 成功后加全局 monitor 目标，再调 `dispatchEventLocked` 对每个目标分别 prepare/start cycle。
   - **源码证据**：行 1733 `addGlobalMonitoringTargetsLocked`、行 1741 `dispatchEventLocked`；Q6 追问。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「ANR 一定是 App 主线程卡死」→ 不一定。有无焦点窗口 ANR（行 5884）与连接无响应 ANR（行 5849）两类（8.1 节）。
- **反例 2**：「`mPendingEvent` 是一个队列」→ 错。它是当前正在处理的单个事件字段（行 551），队列是 `mInboundQueue`（8.1 节）。
- **反例 3**：「发布后事件就没了」→ 错。发布后从 outbound 删除（3430-3432）并移入 `waitQueue`（3434）、登记 ANR（3436），直到 ACK。
- **反例 4**：「STALE 和 ANR 是一回事」→ 错。STALE 在派发前按事件时间判定（941-943），ANR 在派发后按 ACK 超时判定（715）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出三级队列及各级入队/出队行号，也讲不出 `mPendingEvent` 的含义 → 回看 2.2、2.3、1.4、Q1。
2. 把 `dispatchOnce` 顺序讲成「先派发后命令」，或说不出五类 DropReason → 回看 2.2、2.3、Q2、Q3。
3. 说不出 `timeoutTime` 的计算、倍率来源或两类 ANR 的区分 → 回看 2.5、2.6、Q7、Q8、Q10。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一「三级队列 + 超时登记 + ACK 销账」框架迁移到其他请求-响应系统（如 RPC 超时模型）。

**三句话压缩版**：
1. **是什么**：InputDispatcher 是输入调度中心，把规范化事件从全局 `mInboundQueue` 经目标查找、发布、等 ACK，最终交给窗口并负责 ANR 判定。
2. **怎么走**：`dispatchOnce` 行 630-664（命令优先 638-640、ANR 检查 650）→ 取事件 800-801、丢弃判定 816-890 → 触摸 1708 / 按键 1713 找目标 → `dispatchEventLocked` 1741 → prepare 2933 / 3170 → start 3260 发布 3286/3332 → 移入 waitQueue 3434、登记 3436 → `Finished` 3580 → 行 5803 erase；超时走 715 → 726 → 729。
3. **为什么/边界**：三级队列让各阶段解耦、命令优先保证状态最新、ANR 并入主循环免额外定时器；通道 socket 属 06 篇，窗口归属属 05 篇，ANR 上报 Java 经 JNI cpp 行 845。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左边画 `mInboundQueue`（1006-1008）→ 箭头到 `mPendingEvent`（800-801）→ 中间画菱形「丢弃判定」（标 POLICY 817、DISABLED 819、APP_SWITCH 883、STALE 887、BLOCKED 890）→ 分两路：触摸 `findTouchedWindowTargetsLocked 2036`、按键 `findFocusedWindowTargetsLocked 1915` → 汇到 `dispatchEventLocked 1741` → 每连接 `outboundQueue 3170` → `startDispatchCycleLocked 3260`（标 `timeoutTime 3275`、`publish 3286`）→ `waitQueue 3434` + `mAnrTracker 3436` → 两个出口：`Finished 3580` → `erase 5803`；超时 `715` → `726` → `onAnrLocked 729`。旁边补 `processAnrsLocked 698-731` 挂在 `dispatchOnce 650`。

**迁移题（换场景仍用同一框架）**：
- 问题：把 InputDispatcher 的「三段队列 + 超时登记 + ACK 销账」迁移到网络 RPC 超时模型，结构上如何对应？
- 参考思路：同——请求入全局队列（inbound）、找不到目标/被策略拒绝则丢弃、发到连接待发队列后转入 wait 队列并登记超时、收到响应销账、超时报错；不同——RPC 的超时对象是网络往返，dispatcher 还对「无焦点窗口」这类目标侧过渡态单独计时（1949）。
- **参考思路的正确性提示**：RPC 为本专题之外的结构类比，不引用其具体 API；dispatcher 侧只以本文行号为准。

**最终通关自测（3 题，全部能答才算学会）**：
1. 画出三级队列、五类 DropReason 及对应行号。
2. 给定 `ro.hw_timeout_multiplier = 2`、`deliveryTime = 10000 ms`，演算 `timeoutTime`，并说明到期后走哪几行。
3. 解释「有聚焦应用无焦点窗口」为何是 PENDING + 计时，以及窗口出现时的恢复入口。

**回到原文补课路径**：
- 主循环与丢弃：回看 2.2、2.3、Q2、Q3。
- 目标查找：回看 2.4、Q4、Q5；dispatch cycle 与 ANR 回看 2.5、2.6、Q6-Q10。
- 上下游衔接：`ims/05_focus_target`、`ims/06_input_channel`、`ims/07_app_receive`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
