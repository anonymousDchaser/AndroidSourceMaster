# Demo 05：输入 ANR 定制（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/08_input_anr` ｜ 机制基础：`ams/08` ANR 与 Watchdog ｜ 分工对照：`ams/demos/03_anr`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`native/services/inputflinger/dispatcher/InputDispatcher.cpp`、`.../AnrTracker.cpp`、`.../Connection.h`、`services/core/java/com/android/server/input/InputManagerService.java`、`.../wm/AnrController.java`、`.../wm/ActivityRecord.java`、`.../am/ActivityManagerService.java`、`native/libs/input/android/os/IInputConstants.aidl`
> 一句话摘要：输入 ANR 是**唯一一条从 native 发起的 ANR 链**——`InputDispatcher` 用 `AnrTracker` 记录每条连接最早的超时时刻，到点后 `onAnrLocked` 生成 reason，经 policy 回调穿过 JNI 到 WMS `AnrController`，再由 AMS 走通用的 `AnrHelper` 流程。改超时在 native，改弹框在后处理，两者不能混为一谈。

---

## 一、场景与需求

### 1.1 与 `ams/demos/03` 的分工

两篇文档讲的是**同一条链的两端**，不要重复也不要冲突：

| 文档 | 视角 | 负责回答 |
|---|---|---|
| `ams/demos/03_anr` | AMS 侧后处理 | 四条超时链如何汇入 `AnrHelper`、dump 谁、写哪里、弹不弹、延迟多久 |
| **本文（ims/05）** | InputDispatcher 侧产生 | 超时值从哪来、谁记录、谁判定、reason 怎么拼、「卡在 app」与「事件发不出去」怎么区分、能否只记录不弹 |

所以本文**不重复**讲 `/data/anr` 的裁剪、`AnrController` 的延迟弹框、dropbox 内容；只在必要处给出入口行号并注明「细节见 `ams/demos/03`」。

### 1.2 车机视角：一次输入 ANR 就是一次「挡屏」

| 场景 | 触发 | 后果 |
|---|---|---|
| 导航主线程同步等网络 | 点击后 5s 无 ack | 弹框遮住地图，倒车时可能压住影像 |
| 语音助手启动时读盘 | 首次按键 5s 无 ack | 用户重复唤醒，误以为语音坏了 |
| DVR 主线程持锁做封装 | 方向盘 REC 键超时 | 录像中断，事故取证断档 |
| 转场动画中窗口被 pause | 事件一直 PENDING | 按键「没反应也不弹框」，最难查 |
| SurfaceFlinger 卡住导致窗口没画出来 | 无焦点窗口 | reason 是 `does not have a focused window`，却常被当成应用卡死 |

产品诉求三句话：**别误报、别遮关键画面、出问题要能分清是谁卡**。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 弹框时应用已恢复 | 点「等待」后立刻正常 | `waitQueue.empty()` 的复查只在判定瞬间做一次 |
| 调大倍率后真死锁也被掩盖 | 卡死 15s 才弹 | 倍率是全局静态量，影响所有超时 |
| 分不清是 app 还是 SF | 都表现为「按键没反应」 | 两条判定路径 reason 完全不同 |
| 只改 Java 无效 | 改 `AnrController` 时间没用 | 判定在 native，Java 只做上报 |
| 车机关键键不想弹框 | 弹框打断驾驶 | 需要「只记录不弹」的通道 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| N1 | 输入 ANR 率 | 每千次前台会话的 `am_anr` 中 reason 含 Input 的条数 | ≤ 基线 |
| N2 | 误报率 | 弹框后 5s 内 `inputDispatchingResumed` 的比例 | ≤ 5% |
| N3 | 归因准确率 | reason 分类与 traces 首段栈一致的样本比例 | ≥ 95% |
| N4 | 关键键可用性 | 抑制模式下白名单键的投递成功率 | ≥ 99% |
| N5 | 抑制可观测 | 每次抑制都有一条审计日志 | 100% |
| N6 | 超时判定误差 | 实测弹框时刻与 `DEFAULT×multiplier` 的偏差 | ≤ 200ms |
| N7 | 回退等价 | 属性关闭后 N1-N6 与基线一致 | 100% |

N3 是本文的核心：**归因不准，后面所有优化都是猜**。

---

## 二、AOSP 原生实现全景

### 2.1 从入队到 ANR 的完整链路

```mermaid
graph TD
    DEV[输入设备 EventHub] --> IB[InputDispatcher mInboundQueue]
    IB --> FOC[findFocusedWindowTargetsLocked 选目标]
    FOC -->|无窗口| NOWIN[mNoFocusedWindowTimeoutTime 计时]
    FOC -->|有窗口| PUB[startDispatchCycleLocked publish 事件]
    PUB --> WQ[Connection waitQueue]
    PUB --> AT[AnrTracker insert timeoutTime 与 token]
    WQ -->|app ack| FIN[finishDispatchCycle 移除]
    AT --> PA[processAnrsLocked 每次循环检查]
    PA --> ONANR[onAnrLocked 组装 reason]
    NOWIN --> ONANR2[onAnrLocked application 分支]
    ONANR --> POL[policy notifyWindowUnresponsive 经 JNI]
    ONANR2 --> POL2[policy notifyNoFocusedWindowAnr]
    POL --> WMS[WMS AnrController]
    POL2 --> WMS
    WMS --> AMS[AMS inputDispatchingTimedOut]
    AMS --> HELPER[AnrHelper 串行队列 见 ams demos 03]
```

两条分叉一定要记牢：**走 `waitQueue` 的是「app 收到了但不回」，走 `mNoFocusedWindowTimeoutTime` 的是「根本没有窗口可送」**。

### 2.2 先澄清三个「本基线不存在」

网上大量文章写的是 A10/A11 甚至 A14/A15 的实现，直接照抄会翻车：

| 常被引用的符号 | 本基线状态 | 本基线实际实现 |
|---|---|---|
| `handleTargetsNotReadyLocked` | **不存在**（grep 无结果） | 拆成 `processAnrsLocked`（行 698）+ `AnrTracker` |
| `mInputDispatchTimeout` 字段 | **不存在** | `DEFAULT_INPUT_DISPATCHING_TIMEOUT`（行 86-88）+ 每窗口 `dispatchingTimeout`（行 733-746） |
| `WAIT_QUEUE_HEAD_NORETURN` | **不存在** | 无此枚举；判定靠 `mAnrTracker.firstTimeout()` |

这不是「版本更新改了名字」，而是**机制换了**：从「每次分发时检查队首是否超时」改成「维护一个按超时时间排序的 multiset，由 `processAnrsLocked` 统一判定」。所以「把 `mInputDispatchTimeout` 调大」这类改法在本基线根本无处可改。

### 2.3 源码点 1：超时值到底是多少

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 84-88
// Default input dispatching timeout if there is no focused application or paused window
// from which to determine an appropriate dispatching timeout.
const std::chrono::duration DEFAULT_INPUT_DISPATCHING_TIMEOUT = std::chrono::milliseconds(
        android::os::IInputConstants::UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS *
        HwTimeoutMultiplier());
```

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 733-746
std::chrono::nanoseconds InputDispatcher::getDispatchingTimeoutLocked(
        const sp<Connection>& connection) {
    if (connection->monitor) {
        return mMonitorDispatchingTimeout;
    }
    const sp<WindowInfoHandle> window =
            getWindowHandleLocked(connection->inputChannel->getConnectionToken());
    if (window != nullptr) {
        return window->getDispatchingTimeout(DEFAULT_INPUT_DISPATCHING_TIMEOUT);
    }
    return DEFAULT_INPUT_DISPATCHING_TIMEOUT;
}
```

三段来源拼出最终值：

1. **基数 5000ms**：`IInputConstants.aidl` 行 26 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS = 5000`；Java 侧同一常量在 `InputConstants.java` 行 21-23。
2. **倍率**：`HwTimeoutMultiplier()` 在 `system/libbase/include/android-base/properties.h` 行 100-102，读 `ro.hw_timeout_multiplier`，默认 1，**只在构造期算一次**。
3. **窗口覆盖**：`window->getDispatchingTimeout(DEFAULT)` 优先用 `WindowInfo.dispatchingTimeout`。WMS 在 `InputMonitor.populateInputWindowHandle` 行 246 用 `w.getInputDispatchingTimeoutMillis()` 写入，所以**每个窗口可以有独立超时**；monitor 连接（`InputMonitor` 的 spy window）走 `mMonitorDispatchingTimeout`（行 557 初始化，行 6428 可改）。

推论：想「只放大输入链路」必须改 `DEFAULT_INPUT_DISPATCHING_TIMEOUT` 或每窗口值；改 `ro.hw_timeout_multiplier` 会同时放大 Service/Broadcast/Provider 与 traces 预算。

### 2.4 源码点 2：超时是被「登记」出来的

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 3270-3280 与 3430-3440
        DispatchEntry* dispatchEntry = connection->outboundQueue.front();
        dispatchEntry->deliveryTime = currentTime;
        const std::chrono::nanoseconds timeout = getDispatchingTimeoutLocked(connection);
        dispatchEntry->timeoutTime = currentTime + timeout.count();
        // ... publishKeyEvent 或 publishMotionEvent，成功后 outboundQueue 转 waitQueue
        connection->outboundQueue.erase(std::remove(connection->outboundQueue.begin(),
                                                    connection->outboundQueue.end(),
                                                    dispatchEntry));
        connection->waitQueue.push_back(dispatchEntry);
        if (connection->responsive) {
            mAnrTracker.insert(dispatchEntry->timeoutTime,
                               connection->inputChannel->getConnectionToken());
        }
```

两个细节决定了排查思路：

- **只有 `responsive == true` 的连接才登记**（行 3435）。一旦被判为 unresponsive，后续事件仍会 publish 到 `waitQueue`，但**不再产生新的超时条目**——所以「同一进程连续 10 次超时只报一条 ANR」是设计，不是丢日志。
- **每个事件一个条目**：`AnrTracker` 是 `std::multiset<std::pair<nsecs_t, sp<IBinder>>>`（`AnrTracker.h` 行 55），允许同连接同时间戳多条。`firstTimeout()`（`AnrTracker.cpp` 行 60-66）取最小值，`firstToken()` 取对应连接。

### 2.5 源码点 3：`processAnrsLocked` 是所有输入超时的唯一判定点

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 698-731
nsecs_t InputDispatcher::processAnrsLocked() {
    const nsecs_t currentTime = now();
    nsecs_t nextAnrCheck = LONG_LONG_MAX;
    // Check if we are waiting for a focused window to appear. Raise ANR if waited too long
    if (mNoFocusedWindowTimeoutTime.has_value() && mAwaitedFocusedApplication != nullptr) {
        if (currentTime >= *mNoFocusedWindowTimeoutTime) {
            processNoFocusedWindowAnrLocked();
            mAwaitedFocusedApplication.reset();
            mNoFocusedWindowTimeoutTime = std::nullopt;
            return LONG_LONG_MIN;
        } else {
            nextAnrCheck = *mNoFocusedWindowTimeoutTime;
        }
    }

    // Check if any connection ANRs are due
    nextAnrCheck = std::min(nextAnrCheck, mAnrTracker.firstTimeout());
    if (currentTime < nextAnrCheck) { // most likely scenario
        return nextAnrCheck;
    }

    // If we reached here, we have an unresponsive connection.
    sp<Connection> connection = getConnectionLocked(mAnrTracker.firstToken());
    if (connection == nullptr) {
        ALOGE("Could not find connection for entry %" PRId64, mAnrTracker.firstTimeout());
        return nextAnrCheck;
    }
    connection->responsive = false;
    mAnrTracker.eraseToken(connection->inputChannel->getConnectionToken());
    onAnrLocked(connection);
    return LONG_LONG_MIN;
}
```

它在 `dispatchOnceInnerLocked` 的循环末尾被调用（行 650），返回下一次需要醒来的时刻，用于 `pollOnce` 的超时参数——**没有独立线程、没有定时器，只有事件循环里的一次比较**。

「到点」的语义是 `currentTime >= timeoutTime`，其中 `timeoutTime = publish 时刻 + getDispatchingTimeoutLocked`。所以超时时间点从**事件真正写入 socket 那一刻**开始算，而不是从按键产生算——这也是为什么 `dumpsys` 里 `RecentQueue` 的 `age` 常常大于 reason 里的 `Waited Nms`。

### 2.6 源码点 4：`onAnrLocked` 生成 reason 的全部信息

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 5849-5883
void InputDispatcher::onAnrLocked(const sp<Connection>& connection) {
    if (connection == nullptr) {
        LOG_ALWAYS_FATAL("Caller must check for nullness");
    }
    // Since we are allowing the policy to extend the timeout, maybe the waitQueue
    // is already healthy again. Don't raise ANR in this situation
    if (connection->waitQueue.empty()) {
        ALOGI("Not raising ANR because the connection %s has recovered",
              connection->inputChannel->getName().c_str());
        return;
    }
    // ... oldestEntry 注释：app 基本按序消费事件，最老那条最能代表卡住那一刻
    DispatchEntry* oldestEntry = *connection->waitQueue.begin();
    const nsecs_t currentWait = now() - oldestEntry->deliveryTime;
    std::string reason =
            android::base::StringPrintf("%s is not responding. Waited %" PRId64 "ms for %s",
                                        connection->inputChannel->getName().c_str(),
                                        ns2ms(currentWait),
                                        oldestEntry->eventEntry->getDescription().c_str());
    sp<IBinder> connectionToken = connection->inputChannel->getConnectionToken();
    updateLastAnrStateLocked(getWindowHandleLocked(connectionToken), reason);

    processConnectionUnresponsiveLocked(*connection, std::move(reason));

    // Stop waking up for events on this connection, it is already unresponsive
    cancelEventsForAnrLocked(connection);
}
```

四件事按顺序发生，缺一不可：

1. **复查 `waitQueue.empty()`**（行 5855-5859）：策略层延长了超时、应用恰好恢复时不再报。这是原生原有的误报抑制。
2. **取 `waitQueue.begin()`**（行 5869）：最老那条事件，reason 里会带它的类型描述，例如 `Waited 5001ms for KeyEvent`。
3. **`updateLastAnrStateLocked`**（行 5876）：把当前 dispatch 状态存进 `mLastAnrState`，之后 `dumpsys input` 会打印 `Input Dispatcher State at time of last ANR:`（行 6222-6224）。
4. **`processConnectionUnresponsiveLocked`**（行 5878）→ `sendWindowUnresponsiveCommandLocked`（行 5949-5956）→ `mPolicy->notifyWindowUnresponsive(token, pid, reason)`；随后 `cancelEventsForAnrLocked`（行 5881）合成 CANCEL 事件丢掉积压。

另一条重载 `onAnrLocked(shared_ptr<InputApplicationHandle>)`（行 5884-5894）产出的是 `%s does not have a focused window`，**没有 `Waited Nms`**——这是区分「应用没画窗口」和「应用不消费事件」最快的特征。

### 2.7 源码点 5：无焦点窗口那条支路的入口

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 1941-1980
    if (focusedWindowHandle == nullptr && focusedApplicationHandle != nullptr) {
        if (!mNoFocusedWindowTimeoutTime.has_value()) {
            // We just discovered that there's no focused window. Start the ANR timer
            std::chrono::nanoseconds timeout = focusedApplicationHandle->getDispatchingTimeout(
                    DEFAULT_INPUT_DISPATCHING_TIMEOUT);
            mNoFocusedWindowTimeoutTime = currentTime + timeout.count();
            mAwaitedFocusedApplication = focusedApplicationHandle;
            mAwaitedApplicationDisplayId = displayId;
            ALOGW("Waiting because no window has focus but %s may eventually add a "
                  "window when it finishes starting up. Will wait for %" PRId64 "ms",
                  mAwaitedFocusedApplication->getName().c_str(), millis(timeout));
            *nextWakeupTime = *mNoFocusedWindowTimeoutTime;
            return InputEventInjectionResult::PENDING;
        } else if (currentTime > *mNoFocusedWindowTimeoutTime) {
            // Already raised ANR. Drop the event
            ALOGE("Dropping %s event because there is no focused window",
                  ftl::enum_string(entry.type).c_str());
            return InputEventInjectionResult::FAILED;
        } else {
            // Still waiting for the focused window
            return InputEventInjectionResult::PENDING;
        }
    }
```

这段解释了「应用的图标在、窗口没出来」的全部现象：

- 计时器是**单例**（`mNoFocusedWindowTimeoutTime`，`InputDispatcher.h` 行 478），同一时刻只能等一个应用；
- 起算点是「第一条需要焦点的事件到达」，不是应用启动时刻；
- 到点后由 `processNoFocusedWindowAnrLocked`（行 668-693）再确认一次「焦点应用没变且仍无窗口」才报，避免误伤；
- 之后事件直接 `FAILED` 丢弃，直到窗口出现。

同一函数里还有两个「不发也不报」的分支：`PAUSE_DISPATCHING`（行 1976-1980）返回 `PENDING`，以及按键串行等待（行 1988-1998，最多等 `KEY_WAITING_FOR_EVENTS_TIMEOUT`）。它们**不产生 ANR**，是本 Demo 判定矩阵的关键。

### 2.8 端到端时序：一次「app 不 ack」的 ANR

```mermaid
sequenceDiagram
    participant APP as 应用主线程
    participant ID as InputDispatcher
    participant AT as AnrTracker
    participant POL as NativeInputManager
    participant WMS as WMS AnrController
    participant AMS as ActivityManagerService

    ID->>APP: publishKeyEvent 写入 socket
    ID->>AT: insert timeoutTime 与 token
    Note over APP: 主线程阻塞 超过 5s
    ID->>ID: processAnrsLocked 发现到点
    ID->>ID: connection responsive 置 false
    ID->>AT: eraseToken
    ID->>ID: onAnrLocked 组装 reason
    ID->>POL: notifyWindowUnresponsive token pid reason
    POL->>WMS: notifyWindowUnresponsive 经 JNI
    WMS->>WMS: getInputTargetFromToken 找 WindowState
    WMS->>AMS: inputDispatchingTimedOut reason pid
    AMS->>AMS: 拼 annotation 并判断 MTK 可延迟
```

### 2.9 Java 段只做三件事：找窗口、拼 annotation、交给 AMS

`InputManagerService` 行 2929-2934 把 native 回调转成 `mWindowManagerCallbacks.notifyWindowUnresponsive`；`wm/AnrController` 行 106-134 用 `getInputTargetFromToken` 找到 `WindowState`，取 `mActivityRecord` 作为责任方、`isWindowAboveSystem` 作为层级；`ActivityRecord.inputDispatchingTimedOut`（行 6727-6755）若窗口属于该 Activity 就 blame 它，否则按 pid 走通用重载；最后 `ActivityManagerService` 行 18012-18014 拼出 `Input dispatching timed out (<reason>)`，并在行 18022-18024 留了 MTK `isAnrDeferrable()` 的旁路。

`ActivityRecord.inputDispatchingTimedOut` 的返回值语义要记清：**返回 true 表示已按 ANR 处理，输入可以放弃**；返回 false 表示「再等等」。这个返回值一路回到 `wm/AnrController`，但本基线 `notifyWindowUnresponsive` 并未把它透传回 native，所以「策略层延长超时」在这条路上是单向的。

### 2.10 两种「卡」的判定矩阵

| 观察点 | app 没 ack | 事件发不出去 |
|---|---|---|
| `dumpsys input` 的 `InboundQueue` | 空或很短 | 持续增长，`age` 越来越大 |
| `dumpsys input` 的 `RecentQueue` | 有事件且 `age` 增长 | 空 |
| reason 形态 | `Window xxx is unresponsive. Waited 5001ms for KeyEvent` | `xxx does not have a focused window`，无 `Waited` |
| 焦点状态 | `FocusedWindows` 有值 | `<none>`，或 `FocusedApplications` 有值但无窗口 |
| `DispatchFrozen` | false | 若为 true 则完全不发也不报 |
| traces 首段 | 目标应用 `main` 阻塞在业务代码 | 应用 `main` 空闲，问题在 WMS/SF |
| 恢复手段 | 杀应用即恢复 | 杀应用无效，需查窗口是否画出来 |

`Connection.responsive`（`Connection.h` 行 59）是这条状态机的唯一开关：publish 后进 `waitQueue`，收到 `finished` 回执才出队；`processAnrsLocked` 到点把它置 false 并 `eraseToken`，`cancelEventsForAnrLocked` 再合成 CANCEL 清空积压。它只影响「是否继续登记超时」，不影响事件是否继续发送。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 单独放大输入超时 | 行 86-88 | 改 `DEFAULT_INPUT_DISPATCHING_TIMEOUT` |
| 为单个窗口设超时 | 行 733-746 | `WindowInfo.dispatchingTimeout` |
| 区分两类超时 | 行 5871-5874 与行 5886 | reason 带不带 `Waited` |
| 超时后自动清积压 | 行 5881 + 行 1828-1843 | 合成 CANCEL |
| 留存现场 | `mLastAnrState` 行 5876、行 6222 | dumpsys 可见 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 只对某类按键放宽超时 | 超时按「连接」登记，不区分事件类型 | 行 3436 只传 timeoutTime 与 token |
| 在 Java 层改判定时间 | 判定完全在 native | 行 698-731 |
| 让 `PAUSE_DISPATCHING` 的卡顿产生 ANR | 根本不 publish，不登记 | 行 1976-1980 |
| 一次只报一个进程的多窗口 | `processAnrsLocked` 每次只取 `firstToken()` | 行 721-730 |
| 运行时改倍率 | `HwTimeoutMultiplier` 构造期求值 | 行 86-88、`properties.h` 行 100-102 |

### 3.3 为什么边界画在这里

超时判定必须在**唯一持有 `waitQueue` 与 socket 状态的地方**做，也就是 InputDispatcher 线程；跨进程去问 AMS「这个应用还活着吗」既慢又会引入锁序问题。因此 AOSP 把「什么时候算超时」留在 native，把「超时后怎么办」交给 policy → WMS → AMS。这条边界决定了：**任何不改变「事件是否被消费」的优化，都只能做在上报侧**；而「什么时候判定」只能改 native 常量或窗口声明。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：放宽超时的手段

| 方案 | 做法 | 影响面 | 风险 | 结论 |
|---|---|---|---|---|
| A 全局倍率 | `ro.hw_timeout_multiplier=2` | 输入/广播/Service/Provider + dump 预算 | 全系统变慢，掩盖死锁 | 低端 SKU 兜底 |
| B 输入专属倍率 | 只乘 `DEFAULT_INPUT_DISPATCHING_TIMEOUT` | 仅输入 | 窗口自带超时时无效 | **推荐** |
| C 每窗口超时 | 改 WMS 写入的 `dispatchingTimeout` | 单窗口 | 需逐窗口配置 | 特殊窗口用 |
| D 改 Java 上报 | 延迟 `AnrController` | 仅弹框时机 | 判定没变，治标 | 配合 B 使用 |

### 4.2 方案对比二：关键键「只记录不弹」

| 方案 | 做法 | 优点 | 风险 |
|---|---|---|---|
| A AMS 侧拦截 | 改 `inputDispatchingTimedOut` | 简单 | 与 MTK `isAnrDeferrable` 打架，见 `ams/demos/03` |
| B native 抑制 | `onAnrLocked` 内按按键白名单跳过上报 | 最早、最省 | 必须配套升级机制，否则真死锁静默 |
| C WMS 侧丢弃 | `AnrController` 不转 AMS | 改动小 | reason 已生成，仍会 cancel 事件 |
| D 只改弹框 | 延迟/不弹 | 保留 traces | 不解决「挡屏」以外的诉求 |

选 **B + 升级兜底**：只有 native 能在「已确认是白名单按键」时决定不惊动上层，同时用「连续抑制 N 次即放行」保证真死锁仍会报。

### 4.3 选定架构

```mermaid
graph TD
    PROP[persist.sys.ims.demo.anr 系列属性] --> MUL[输入专属倍率]
    PROP --> SUPPRESS[关键键抑制器]
    MUL --> DEF[DEFAULT_INPUT_DISPATCHING_TIMEOUT]
    DEF --> JUDGE[processAnrsLocked 判定]
    SUPPRESS --> ONANR[onAnrLocked 分流]
    JUDGE --> ONANR
    ONANR -->|白名单按键 且未超限| AUDIT[审计日志 并 drop 事件]
    ONANR -->|其它| UP[WMS AnrController 与 AMS]
    AUDIT --> RATE[连续计数 达上限放行]
    RATE --> UP
```

### 4.4 影响面分析

| 影响面 | 变化 | 风险 | 缓解 |
|---|---|---|---|
| 判定时间 | 乘数放大 | 真死锁晚发现 | 上限 3 倍 |
| 事件丢弃 | 抑制时 cancel 积压 | 按键丢失 | 只对白名单键，且计数 |
| AMS 流程 | 不变 | 无 | 抑制时根本不进 AMS |
| 回退 | 属性归零 | 无 | 见第九章 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.ims.demo.anr.multiplier` | 1 | 输入专属倍率，建议 1-3 |
| `persist.sys.ims.demo.anr.key_only_log` | 0 | 1 开启「关键键只记录」 |
| `persist.sys.ims.demo.anr.key_whitelist` | 空 | 键值列表，如 `85,126,127` |
| `persist.sys.ims.demo.anr.key_limit` | 3 | 连续抑制次数上限，达到后放行 ANR |

### 5.2 新增 `CarInputAnrLog.java`（可编译）

放在 `frameworks/base/services/core/java/com/android/server/wm/CarInputAnrLog.java`，被 `AnrController` 调用。它只做归因与限流，不改任何流程。

```java
package com.android.server.wm;

import android.os.SystemProperties;
import android.util.Slog;

/** IMS Demo 05：输入 ANR 归因与限流。纯观测，不改变是否 ANR。 */
final class CarInputAnrLog {
    static final int KIND_APP_NOT_ACK = 0;
    static final int KIND_NO_FOCUSED_WINDOW = 1;
    static final int KIND_UNKNOWN = 2;

    private static final String TAG = "CarInputAnr";
    private static final String PROP_ENABLE = "persist.sys.ims.demo.anr.key_only_log";

    static int classify(String reason) {
        if (reason == null) {
            return KIND_UNKNOWN;
        }
        if (reason.contains("does not have a focused window")) {
            return KIND_NO_FOCUSED_WINDOW;
        }
        // native 的 reason 形如 Window xxx is not responding. Waited 5001ms for KeyEvent
        if (reason.contains("is not responding") && reason.contains("Waited")) {
            return KIND_APP_NOT_ACK;
        }
        return KIND_UNKNOWN;
    }

    /** 由 AnrController 调用；频率由 native 侧「一次性抑制」保证，不会刷屏。 */
    void onUnresponsive(int pid, String windowName, String reason) {
        if (!SystemProperties.getBoolean(PROP_ENABLE, false)) {
            return;
        }
        Slog.w(TAG, "inputAnr pid=" + pid + " win=" + windowName
                + " kind=" + classify(reason) + " reason=" + reason);
    }
}
```

**为什么先用「字符串分类」而不是结构化字段**：native 的 reason 由 `StringPrintf` 拼成（行 5871-5874），是目前唯一能跨 JNI 携带的上下文；分类函数只做 `contains`，不解析数字，避免 native 文案微调后失效。

### 5.3 补丁一：接入归因（WMS）

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/AnrController.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/AnrController.java
@@ 行 106-120 notifyWindowUnresponsive 内 @@
             WindowState windowState = target.getWindowState();
             pid = target.getPid();
+            // IMS Demo 05：归因与限流，只在属性开启时输出
+            mCarInputAnrLog.onUnresponsive(pid, windowState.getName(), reason);
             activity = (windowState.mInputChannelToken == inputToken)
                     ? windowState.mActivityRecord : null;
@@ 行 48 类成员区 @@
+    private final CarInputAnrLog mCarInputAnrLog = new CarInputAnrLog();
```

### 5.4 补丁二：输入专属倍率（native）

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
@@ 行 84-88 默认超时定义 @@
+// 厂商定制：只放大输入链路，默认 1 表示完全等价原生（可回退）
+static int inputAnrDemoMultiplier() {
+    return android::base::GetIntProperty<int>("persist.sys.ims.demo.anr.multiplier", 1);
+}
 const std::chrono::duration DEFAULT_INPUT_DISPATCHING_TIMEOUT = std::chrono::milliseconds(
         android::os::IInputConstants::UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS *
-        HwTimeoutMultiplier());
+        HwTimeoutMultiplier() * inputAnrDemoMultiplier());
```

`GetIntProperty<T>` 在 `properties.h` 行 42 已核实，`InputDispatcher.cpp` 开头已 include `android-base/properties.h`，无需新增头文件。倍率上限建议 3：再大用户会觉得「按了没反应」。

### 5.5 补丁三：关键键只记录不弹（native）

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
@@ 行 5849-5883 onAnrLocked 内 @@
 void InputDispatcher::onAnrLocked(const sp<Connection>& connection) {
     if (connection == nullptr) {
         LOG_ALWAYS_FATAL("Caller must check for nullness");
     }
     if (connection->waitQueue.empty()) {
         ALOGI("Not raising ANR because the connection %s has recovered",
               connection->inputChannel->getName().c_str());
         return;
     }
     DispatchEntry* oldestEntry = *connection->waitQueue.begin();
+    // 厂商定制：白名单按键超时只记录、不惊动上层；连续超限后自动放行
+    if (shouldSuppressInputAnrLocked(*oldestEntry,
+                                     connection->inputChannel->getName().c_str())) {
+        ALOGW("imsDemo suppress input ANR for %s keyCode=%d waited=%" PRId64 "ms",
+              connection->inputChannel->getName().c_str(),
+              static_cast<const KeyEntry&>(*oldestEntry->eventEntry).keyCode,
+              ns2ms(now() - oldestEntry->deliveryTime));
+        cancelEventsForAnrLocked(connection);
+        // 重新武装：让后续事件继续参与超时判定，避免真死锁静默
+        connection->responsive = true;
+        return;
+    }
     const nsecs_t currentWait = now() - oldestEntry->deliveryTime;
```

配套的判定函数放在同一文件的匿名命名空间，逻辑只有三条：

```cpp
// 伪代码，实际放在 InputDispatcher.cpp 的 static 区，紧邻 DEFAULT_INPUT_DISPATCHING_TIMEOUT
static bool shouldSuppressInputAnrLocked(const DispatchEntry& entry, const char* name) {
    // 开关关闭直接放行
    if (!android::base::GetBoolProperty("persist.sys.ims.demo.anr.key_only_log", false)) {
        return false;
    }
    // 只处理按键，触摸一律放行
    if (entry.eventEntry->type != EventEntry::Type::KEY) {
        return false;
    }
    const int32_t keyCode = static_cast<const KeyEntry&>(*entry.eventEntry).keyCode;
    const std::string list = android::base::GetProperty(
            "persist.sys.ims.demo.anr.key_whitelist", "");
    if (("," + list + ",").find("," + std::to_string(keyCode) + ",") == std::string::npos) {
        return false;
    }
    // 连续抑制达到上限后放行一次，保证真死锁最终仍会 ANR
    static int32_t sSuppressed = 0;
    const int32_t limit = android::base::GetIntProperty<int>(
            "persist.sys.ims.demo.anr.key_limit", 3);
    if (++sSuppressed > limit) {
        sSuppressed = 0;
        ALOGW("imsDemo suppression limit reached, escalating for %s", name);
        return false;
    }
    return true;
}
```

三个必须讲清的设计点：

1. **`connection->responsive = true` 是「重新武装」**：`processAnrsLocked` 已经把它置 false 并 `eraseToken`（行 727-729），若不复位，后续事件永远不会再登记超时（行 3435 的 `if (connection->responsive)`），真死锁就彻底静默了。
2. **必须先 `cancelEventsForAnrLocked`**：否则 `waitQueue` 里那条最老事件永远不消失，下一次判定立刻又命中同一条，形成「每帧抑制一次」的日志风暴。
3. **计数是进程内静态量**：`sSuppressed` 不区分连接，多窗口同时超时会共享配额。这在车机上可接受（同一时刻通常只有一个关键键场景），但必须在文档里写明，避免验收时误解。

### 5.6 可选：仅放大特定窗口

如果只想给「媒体主界面」放宽，改 WMS 写入端更精准：

```diff
@@ 行 246 populateInputWindowHandle @@
-        inputWindowHandle.setDispatchingTimeoutMillis(w.getInputDispatchingTimeoutMillis());
+        // IMS Demo 05：指定包名的窗口使用放大后的超时
+        final int base = w.getInputDispatchingTimeoutMillis();
+        inputWindowHandle.setDispatchingTimeoutMillis(
+                "com.example.car.Media".equals(w.getOwningPackage())
+                        ? base * SystemProperties.getInt("persist.sys.ims.demo.anr.multiplier", 1)
+                        : base);
```

这条路径的好处是不碰 native 常量，缺点是**必须保证窗口每次 relayout 都重新下发**（`populateInputWindowHandle` 本来就每次全量重写），且对 monitor/spy 窗口无效（走 `mMonitorDispatchingTimeout`）。

---

## 六、集成与编译

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品名>-userdebug
m libinputflinger -j16     # 5.4 与 5.5
m services -j16            # 5.2 与 5.3

adb root && adb remount
adb push out/target/product/<产品>/system/lib64/libinputflinger.so /system/lib64/
adb push out/target/product/<产品>/system/framework/services.jar /system/framework/
adb shell rm -rf /system/framework/oat/arm64/services.*
adb shell stop && adb shell start
```

厂商适配点：

- `libinputflinger.so` 被 `system_server` 加载，`stop/start` 即可生效，不必整机重启；属性写入需要 `system_server` 的 `property_service` 权限，`persist.sys.ims.demo.*` 一般已由 `system_prop` 覆盖；
- MTK 分支在 `InputDispatcher.cpp` 行 48-50 有 `PerfBoost` 定制，打补丁时只动 5.4 与 5.5 两处，避免上下文冲突。

---

## 七、验证方法

### 7.1 先看基线，再放大

```bash
adb shell setprop persist.sys.ims.demo.anr.multiplier 1
adb shell am start -n com.example.anrdemo/.BlockActivity
adb shell input tap 540 960
adb logcat -b events -v time | grep am_anr
adb logcat -s ActivityManager | grep -E "ANR in|Reason:"
```

预期 reason：`Input dispatching timed out (Window{...} is not responding. Waited 5001ms for KeyEvent)`。

### 7.2 判定「是谁卡」

```bash
# 看是否有积压：InboundQueue 增长说明发不出去，RecentQueue 增长说明 app 不回
adb shell dumpsys input | grep -A3 -E "InboundQueue|RecentQueue|PendingEvent"
adb shell dumpsys input | grep -E "DispatchEnabled|DispatchFrozen|FocusedDisplayId"
# 看焦点
adb shell dumpsys input | grep -A3 -E "FocusedApplications|FocusedWindows"
# 上一次 ANR 的现场快照
adb shell dumpsys input | sed -n '/Input Dispatcher State at time of last ANR/,+25p'
```

口径：`InboundQueue` 有积压且 `RecentQueue` 为空 → 发不出去（查无焦点 / `DispatchFrozen` / `PAUSE_DISPATCHING`）；`RecentQueue` 有事件且 `age` 增长 → 已发出未回执（app 侧问题）。**本基线 `dumpsys input` 不打印 `waitQueue` 长度**（`dumpDispatchStateLocked` 行 5268-5420 只输出上述字段），所以不要按「waitQueue 长度」写验收脚本。

### 7.3 验证倍率与抑制

```bash
adb shell setprop persist.sys.ims.demo.anr.multiplier 3
adb shell dumpsys input | grep -A2 "FocusedApplications"   # dispatchingTimeout 应为 15000ms
adb shell setprop persist.sys.ims.demo.anr.key_only_log 1
adb shell setprop persist.sys.ims.demo.anr.key_whitelist "85"
adb shell setprop persist.sys.ims.demo.anr.key_limit 3

# 触发媒体键超时：应看到 4 条 suppress 日志后第 5 次放行
adb logcat -s InputDispatcher | grep -E "imsDemo suppress|imsDemo suppression limit"
adb logcat -s CarInputAnr | grep inputAnr
```

预期：前 3 次只有 `imsDemo suppress input ANR`，第 4 次出现 `suppression limit reached, escalating`，随后 `ActivityManager: ANR in ...` 照常出现。这就是 N5 与「不静默」的双重证据。

### 7.4 数据口径

| 指标 | 采集方式 | 判定 |
|---|---|---|
| N2 | `am_anr` 后 5s 内是否有 `inputDispatchingResumed` | 有则计为误报 |
| N3 | `CarInputAnr` 的 `kind=` 与 traces 首段 | 必须一致 |
| N4 | 抑制期间白名单键是否仍被目标 App 收到 | 逐次统计 |
| N5 | `imsDemo suppress` 条数与 `CarInputAnr inputAnr` 条数 | 应一一对应 |
| N6 | `am_anr` 时间戳减点击时间戳 | 与 `5000×multiplier` 偏差 ≤ 200ms |

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 改了 Java 延迟没效果 | 判定在 native | 看 `am_anr` 时间戳是否等于 5s | 改 5.4 或 5.6 |
| 倍率设了但 `dispatchingTimeout` 没变 | 窗口自带超时覆盖了默认值 | `dumpsys input` 看窗口的 `dispatchingTimeout=` | 用 5.6 改窗口值 |
| 抑制了但按键彻底丢失 | `cancelEventsForAnrLocked` 丢掉了积压 | 看 `Canceling events for ... unresponsive` | 属预期；需要保按键就降低抑制范围 |
| 抑制只有一次，后续没日志 | 未复位 `responsive` | 看是否出现 `Not raising ANR because ... recovered` | 确认 5.5 的 `responsive = true` 已加 |
| reason 是 `does not have a focused window` | 走的是无焦点支路，不是 app 卡 | 看 `FocusedWindows` 是否为 `<none>` | 查窗口是否画出、SF 是否卡住 |
| 事件既不投递也不 ANR | `PAUSE_DISPATCHING` 或 `DispatchFrozen` | `dumpsys input` 的 `DispatchFrozen`、窗口 `inputConfig` | 查转场/暂停状态，不要按 ANR 排查 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 掩盖真死锁 | 高 | 倍率 × 抑制叠加 | 倍率 ≤ 3，抑制有上限且必复位 |
| 关键键被丢弃 | 中 | 抑制时 cancel 积压 | 白名单只放真正关键的键 |
| 日志风暴 | 中 | 抑制后队列未清会反复命中 | `cancelEventsForAnrLocked` 清空积压，一次超时只记一条 |
| 白名单配错 | 中 | 非关键键也被抑制 | 只配 `85,126,127` 这类媒体键，验收时逐键核对 |
| 与 MTK 延后叠加 | 中 | `isAnrDeferrable` 已提前返回 | 同设备只启用一套，日志标注 |

回退：

```bash
# 1) 立即回到原生判定与原生上报
adb shell setprop persist.sys.ims.demo.anr.multiplier 1
adb shell setprop persist.sys.ims.demo.anr.key_only_log 0

# 2) 确认：连续制造 8s 阻塞应恢复 5s 弹框
adb logcat -s InputDispatcher | grep imsDemo     # 应无输出
adb logcat -b events | grep am_anr

# 3) 彻底回退
adb push <原版>/libinputflinger.so /system/lib64/ && adb shell stop && adb shell start
```

硬要求：倍率为 1 时 `DEFAULT_INPUT_DISPATCHING_TIMEOUT` 与原生完全一致（乘 1 不改变类型与精度）；`key_only_log` 为 0 时 `shouldSuppressInputAnrLocked` 第一行返回 false，**不产生任何日志、不丢任何事件**。

---

## 十、延伸问答

### Q1：输入 ANR 的 5 秒是怎么算出来的？能不能只放大输入？

**考点**：超时来源与覆盖顺序。

**答案**：
- 基数 5000ms 来自 `IInputConstants.aidl` 行 26，乘 `HwTimeoutMultiplier()`（`properties.h` 行 100-102，读 `ro.hw_timeout_multiplier`，默认 1），构成 `DEFAULT_INPUT_DISPATCHING_TIMEOUT`（`InputDispatcher.cpp` 行 86-88）。
- 真正生效的值还要过 `getDispatchingTimeoutLocked`（行 733-746）：monitor 连接用 `mMonitorDispatchingTimeout`，普通窗口优先用 `WindowInfo.dispatchingTimeout`，都没有才回落到默认值。
- 只放大输入就改这个常量（5.4），不要动 `ro.hw_timeout_multiplier`——后者会同时放大广播与 Service 超时以及 traces dump 预算。**加分项**：`HwTimeoutMultiplier` 在构造期求值，`setprop` 必须重启进程才生效。

### Q2：`mInputDispatchTimeout` 和 `handleTargetsNotReadyLocked` 在这个版本还有吗？

**考点**：是否真的读过本基线代码。

**答案**：
- 都没有。`grep` 全目录无结果，说明本基线（A13 / TP1A）已把「分发时检查队首超时」换成「`AnrTracker` 记录 + `processAnrsLocked` 统一判定」。
- 现在的入口是 `processAnrsLocked`（行 698-731），数据是 `mAnrTracker`（`InputDispatcher.h` 行 528，类型 `std::multiset`，`AnrTracker.h` 行 55）。
- 同理，`WAIT_QUEUE_HEAD_NORETURN` 这类枚举也不存在。**加分项**：「多条连接同时超时」时 `processAnrsLocked` 一次只处理 `firstToken()` 一条，其余等下一轮循环。

### Q3：怎么区分「应用没及时 ack」和「SurfaceFlinger 卡住导致事件发不出去」？

**考点**：两条判定支路。

**答案**：
- app 未 ack：事件已经 publish，走 `waitQueue` 与 `AnrTracker`，reason 形如 `Window xxx is not responding. Waited 5001ms for KeyEvent`（行 5871-5874）。
- 事件发不出：`dumpsys input` 的 `InboundQueue` 持续增长而 `RecentQueue` 为空；若连焦点都没有，会走 `mNoFocusedWindowTimeoutTime`，reason 是 `xxx does not have a focused window`（行 5886），**没有 `Waited`**。
- 还有一种最阴的：焦点窗口带 `PAUSE_DISPATCHING`，`findFocusedWindowTargetsLocked` 返回 `PENDING`（行 1976-1980），既不投递也不 ANR，只能看窗口 `inputConfig` 与 `DispatchFrozen`。**加分项**：SF 卡死往往连带 WMS 卡在 `mGlobalLock`，表现为多个应用同时无响应且 `dumpsys input` 本身卡住。

### Q4：为什么「关键键只记录不弹」必须做升级机制？

**考点**：抑制的副作用。

**答案**：
- `processAnrsLocked` 在判定后会把 `connection->responsive` 置 false 并 `eraseToken`（行 727-729）；`startDispatchCycleLocked` 只在 `responsive` 为 true 时 `mAnrTracker.insert`（行 3435-3438）。
- 所以抑制后若不复位，**后续事件永远不会再登记超时**，真死锁将彻底静默——这比误报危险得多。
- 5.5 的做法是：`cancelEventsForAnrLocked` 清空积压 + `responsive = true` 重新武装 + 静态计数达到上限后放行一次。
- **加分项**：`cancelEventsForAnrLocked`（行 1828-1843）只合成 CANCEL 并丢弃，不断连接；真正的断链发生在应用被 AMS 杀掉后 channel 移除时，所以抑制模式不会留下僵尸连接。

### Q5：输入 ANR 的 traces 里为什么一定能看到 system_server？

**考点**：与 AMS 侧的衔接。

**答案**：
- 输入超时最终会走到 `AMS.inputDispatchingTimedOut`（行 18001-18036），再进入 `AnrHelper` 的统一流程；组装 `firstPids` 时会加入 `MY_PID`，细节与行号见 `ams/demos/03_anr`。
- 所以「想确认是不是 system_server 卡住」不需要额外埋点：直接看 traces 里 `Cmd line: system_server` 段的 `main` 是否 `BLOCKED` 在 AMS/WMS 同步方法上。
- 输入侧的额外线索是 `mLastAnrState`（行 5876、行 6222）：`dumpsys input` 的 `Input Dispatcher State at time of last ANR` 保留超时瞬间的 `DispatchFrozen`、焦点与窗口表。**加分项**：reason 为 `does not have a focused window` 时先怀疑窗口没画出来，而不是主线程死锁。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
