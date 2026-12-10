# Demo 01：全局输入事件监控（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/` 输入子系统总链路 ｜ 前置：`ims/demos/02_key_remap`、`ims/demos/03_touch_filter`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 一句话摘要：**全局监控的难点是「选层」而不是「打点」**——InputReader 旁路看得最早（evdev 原始码）、InputDispatcher 打点看得最准（带 `dropReason`，能区分「没来」与「来了被丢」）、官方 monitor 通道最安全但只看得到「已判定要投递」的事件。选错层，代价不是慢一点，而是关键时刻没有证据或直接掉帧。

---

## 一、场景与需求

### 1.1 车机 / DVR：按键丢一次，投诉一次

| 场景 | 现象 | 排查困境 |
|---|---|---|
| 方向盘「音量+」偶发无响应 | 按 10 次成功 9 次 | 分不清是 MCU 没上报、驱动没上报，还是上层丢了 |
| 方控「语音」唤醒失败 | 语音助手不弹 | 日志里没有任何痕迹 |
| 倒车影像期触摸穿透 | 影像下层地图被点开 | 需要事件 + 焦点 + 时间三者对齐 |
| 中控偶发连点 | 一次点击触发两次 | 需要重复 DOWN 的来源设备与 scanCode |
| 售后要复现 | 「昨天按了没反应」 | 现场已消失，只能靠长期低开销记录 |

与手机最大的差别：**输入设备是车身件**。方向盘按键经 CAN/MCU 转成 evdev，每一跳都可能丢，丢了 App 只表现成「没响应」，没有任何栈可看。所以诉求不是「打印日志」，而是**可长期开启、可回溯、可对账的事件账本**。

### 1.2 手机：三种诉求，一个约束

| 诉求 | 谁要 | 关心什么 |
|---|---|---|
| 输入统计 / 热力图 | 体验团队 | 只要触摸坐标，可采样，绝不能不均 |
| 无障碍与系统手势 | SystemUI | 需要「不抢焦点」的只读副本 |
| 线上归因 | 稳定性团队 | 事件是否到达、是否被丢、丢因是什么 |

三者共同约束：**不能改变事件内容与投递目标**。需要「改写」的需求不该做成监控，应做过滤/拦截（见 `03_touch_filter`）。

### 1.3 痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 只打日志，量一大就掉帧 | 开日志后滑动卡顿 | 在 nice -8 的输入线程里同步写 logd |
| 只能看到「已投递」的事件 | App 没收到时日志也没有 | 监控点在 `dispatchEventLocked` 之后 |
| 看不到「为什么没投递」 | 有事件、没下文 | 没记 `dropReason`（`InputDispatcher.cpp` 行 928-934） |
| 以为手势监控能拿按键 | 只收到 MotionEvent | `monitorGestureInput` 造的是 spy window，只收指针 |
| 进程重启后证据全丢 | 复现时缓冲已清空 | 只在内存里环，没落盘 |
| 多屏只监控到主屏 | 副屏全无 | 通道是 per-display 的（`InputDispatcher.h` 行 272） |

### 1.4 验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| T1 | 按键覆盖率 | 记录条数 ÷ `getevent` 的 `EV_KEY` 条数 | ≥ 99.9%（同窗口） |
| T2 | 时延增量 | perfetto 中 reader/dispatcher slice P99 变化 | ≤ 0.2ms |
| T3 | 掉帧影响 | `dumpsys gfxinfo` jank 率变化 | ≤ 1% |
| T4 | 证据完整性 | 崩溃前已落盘窗口 | ≤ 2s |
| T5 | 存储占用 | 每小时写入 | ≤ 1MB/h，总量 ≤ 8MB |
| T6 | 零行为改变 | 关闭时事件流字节级一致 | 100% |
| T7 | 可回溯性 | 任意按键可定位 deviceId + scanCode + dropReason | 100% |
| T8 | 回退 | 关闭后 `dumpsys input` 无新增段 | 完全一致 |

T6 是硬约束：关闭时热路径除两次原子读外不允许有任何差异。

### 1.5 一句话结论

**要低延迟看原始事件就进 InputReader，要解释「为什么没到 App」就进 `dropReason` 处，要零侵入就只用 monitor 通道并接受看不到被丢事件。**

---

## 二、AOSP 原生实现全景

### 2.1 三条路径看得到什么

```mermaid
graph TD
    DEV["evdev 节点"] --> EH["EventHub getEvents 行 1533"]
    EH --> PA["路径 A 旁路 loopOnce 行 103"]
    EH --> PL["processEventsLocked 行 145"]
    PL --> Q["QueuedInputListener 入队 行 345"]
    Q --> FL["flush 行 380"]
    FL --> ENQ["InputDispatcher 入队"]
    ENQ --> PC["路径 C 打点 行 746"]
    ENQ --> DK["dispatchKeyLocked 行 1518"]
    ENQ --> DM["dispatchMotionLocked 行 1680"]
    DK --> PB["路径 B monitor 投递 行 2677"]
    DM --> PB
    PB --> MON["Global monitor 通道 行 5566"]
    DK --> APP["焦点窗口"]
    DM --> APP2["命中窗口"]
```

- **A 看得到「硬件给了什么」**：`RawEvent` 只有 `type/code/value`，还没 KL 映射，能追 scanCode。
- **B 看得到「系统决定投递什么」**：已是 `KeyEntry`/`MotionEntry`，但**被 drop 的看不到**。
- **C 看得到「为什么没投递」**：`dropReason` 在这里定型（行 928-934），是唯一能回答「事件来了 App 没收到」的位置。

### 2.2 源码点 1：主循环只有 60 行，却决定了延迟下限

```cpp
// frameworks/native/services/inputflinger/reader/InputReader.cpp 行 81-143
void InputReader::loopOnce() {
    int32_t oldGeneration;
    int32_t timeoutMillis;
    bool inputDevicesChanged = false;
    std::vector<InputDeviceInfo> inputDevices;
    { // acquire lock
        std::scoped_lock _l(mLock);
        oldGeneration = mGeneration;
        timeoutMillis = -1;
        // ... 配置变化时 timeoutMillis 置 0；有 mNextTimeout 时按截止时间算超时
    } // release lock

    size_t count = mEventHub->getEvents(timeoutMillis, mEventBuffer, EVENT_BUFFER_SIZE);

    { // acquire lock
        std::scoped_lock _l(mLock);
        mReaderIsAliveCondition.notify_all();
        if (count) {
            processEventsLocked(mEventBuffer, count);
        }
        // ... 处理 mNextTimeout 到期；mGeneration 变化则重采设备列表
    } // release lock

    // ... 设备变化时回调 mPolicy->notifyInputDevicesChanged
    mQueuedListener.flush();   // 锁外下发，见本函数末尾注释
}
```

四个要点：`getEvents` 在锁外调（行 103 在 `release lock` 之后），这是路径 A 唯一的「安全插入窗口」，不持 `mLock` 就不会与 `getScanCodeState` 互相阻塞；它阻塞等事件（`timeoutMillis = -1`），所以 A 路径的观测时机就是硬件唤醒的瞬间，延迟最低；`processEventsLocked` 在锁内（行 109-111），在这里加日志会拉长持锁时间，进而拉长所有查询路径；`flush` 在锁外（行 142；行 134-141 的注释写明：listener 会回调 InputReader，持锁会死锁）。

线程优先级必须同时建立：`InputThread.cpp` 行 45 用 `ANDROID_PRIORITY_URGENT_DISPLAY` 启动 reader/dispatcher，该常量在 `system/core/include/system/graphics.h` 行 58 为 `-8`。**在这两个线程里做阻塞 IO，等于用显示级优先级抢 IO**——这就是「开日志就掉帧」的机制解释。

### 2.3 源码点 2：EventHub 是内核事件进用户态的唯一入口

```cpp
// frameworks/native/services/inputflinger/reader/EventHub.cpp 行 1676-1700
            // This must be an input event
            if (eventItem.events & EPOLLIN) {
                int32_t readSize =
                        read(device->fd, readBuffer, sizeof(struct input_event) * capacity);
                if (readSize == 0 || (readSize < 0 && errno == ENODEV)) {
                    // ... 设备已被移除，closeDeviceLocked 并置 deviceChanged
                } else if (readSize < 0) {
                    // ... EAGAIN / EINTR 之外才告警
                } else if ((readSize % sizeof(struct input_event)) != 0) {
                    ALOGE("could not get event (wrong size: %d)", readSize);
                } else {
                    int32_t deviceId = device->id == mBuiltInKeyboardId ? 0 : device->id;
                    size_t count = size_t(readSize) / sizeof(struct input_event);
                    for (size_t i = 0; i < count; i++) {
                        struct input_event& iev = readBuffer[i];
                        event->when = processEventTimestamp(iev);
```

三个细节：

1. **一次 `read` 可能拿到多条 `input_event`**（行 1697 计算 `count`），按「事件条数」打点必须累加 `count`，不能按调用次数。
2. **`deviceId` 有一次重映射**（行 1692）：内置键盘改 0，其它保留 EventHub id。记的是这个值，与 `getevent -l` 的节点名不是一一对应，要拿 `dumpsys input` 的 `Devices` 段对账。
3. **`processEventTimestamp` 修正时间戳**（行 1700）。要与 MCU 对时，必须用这个 `when`，不是 `systemTime`。

顺带记住 `processEventsLocked`（`InputReader.cpp` 行 145-186）的批处理规则：它按 `deviceId` 把连续同设备事件切成一批（行 153-159），整批交给 `processEventsForDeviceLocked`（行 161 → 行 289）。所以按设备过滤的最小单元是 `deviceId`；而「一次手势多少个事件」的边界是 `SYN_REPORT`，要到 `TouchInputMapper::process` 行 1475-1477 才被消费。

### 2.4 源码点 3：dispatchOnce 一端锁内跑完，另一端锁外才睡

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 630-663
void InputDispatcher::dispatchOnce() {
    nsecs_t nextWakeupTime = LONG_LONG_MAX;
    { // acquire lock
        std::scoped_lock _l(mLock);
        mDispatcherIsAlive.notify_all();
        // Run a dispatch loop if there are no pending commands.
        if (!haveCommandsLocked()) {
            dispatchOnceInnerLocked(&nextWakeupTime);
        }
        if (runCommandsLockedInterruptable()) {
            nextWakeupTime = LONG_LONG_MIN;
        }
        // If we are still waiting for ack on some events, check if an app is anr'ing.
        const nsecs_t nextAnrCheck = processAnrsLocked();
        nextWakeupTime = std::min(nextWakeupTime, nextAnrCheck);
        if (nextWakeupTime == LONG_LONG_MAX) {
            mDispatcherEnteredIdle.notify_all();
        }
    } // release lock
    nsecs_t currentTime = now();
    int32_t timeoutMillis = toMillisecondTimeoutDelay(currentTime, nextWakeupTime);
    mLooper->pollOnce(timeoutMillis);
}
```

四个结论：一次只处理一个事件（`mPendingEvent` 是单个），打点成本按事件数线性增长而非按帧；`processAnrsLocked` 也在同一把锁（行 650），锁内做 IO 会推迟 ANR 检测，这是最不能接受的副作用；锁外只做 `pollOnce`（行 663），所以「异步线程 + 无锁环」是唯一不拖慢分发的落盘方式；空闲信号只在这里发（行 657），想「空闲批量刷盘」应挂 `waitForIdle`（行 6245 附近）而不是自造节拍。

### 2.5 源码点 4：`dropReason` 在这里定型，这是「事件去哪了」的唯一答案

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 876-894
        case EventEntry::Type::KEY: {
            std::shared_ptr<KeyEntry> keyEntry = std::static_pointer_cast<KeyEntry>(mPendingEvent);
            if (isAppSwitchDue) {
                if (isAppSwitchKeyEvent(*keyEntry)) {
                    resetPendingAppSwitchLocked(true);
                    isAppSwitchDue = false;
                } else if (dropReason == DropReason::NOT_DROPPED) {
                    dropReason = DropReason::APP_SWITCH;
                }
            }
            if (dropReason == DropReason::NOT_DROPPED && isStaleEvent(currentTime, *keyEntry)) {
                dropReason = DropReason::STALE;
            }
            if (dropReason == DropReason::NOT_DROPPED && mNextUnblockedEvent) {
                dropReason = DropReason::BLOCKED;
            }
            done = dispatchKeyLocked(currentTime, keyEntry, &dropReason, nextWakeupTime);
            break;
        }
        // ... MOTION 分支同理：APP_SWITCH、STALE、BLOCKED 依次判定后调 dispatchMotionLocked
```

「事件没到 App」至少有五种互不相同的原因：

| `dropReason` | 触发条件 | 现场特征 |
|---|---|---|
| `POLICY` | 无 `PASS_TO_USER`（行 816-818） | 被 PWMS 提前消费 |
| `DISABLED` | `mDispatchEnabled` 为假（行 818-820） | 熄屏/切用户/关机 |
| `APP_SWITCH` | Home/EndCall 后清空在途（行 877-884） | 切应用瞬间连点丢失 |
| `STALE` | `eventTime` 超时（行 886-888） | 前一个应用卡顿、队列积压 |
| `BLOCKED` | `mNextUnblockedEvent` 非空（行 889-891） | 有事件正等某窗口解阻 |

离开这个函数后只剩 `mLastDropReason` 一个值（行 929-934）。所以监控插在 `dispatchEventLocked` 里永远拿不到这些信息——这是路径 C 不可替代的源码依据。

### 2.6 源码点 5：官方 monitor 是一条 per-display、可回压的旁路

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 5537-5566
Result<std::unique_ptr<InputChannel>> InputDispatcher::createInputMonitor(int32_t displayId,
                                                                          const std::string& name,
                                                                          int32_t pid) {
    std::shared_ptr<InputChannel> serverChannel;
    std::unique_ptr<InputChannel> clientChannel;
    status_t result = openInputChannelPair(name, serverChannel, clientChannel);
    if (result) return base::Error(result) << "Failed to open input channel pair: " << name;
    { // acquire lock
        std::scoped_lock _l(mLock);
        if (displayId < 0) {
            return base::Error(BAD_VALUE) << "Attempted to create input monitor with name " << name
                                          << " without a specified display.";
        }
        sp<Connection> connection = new Connection(serverChannel, true /*monitor*/, mIdGenerator);
        const sp<IBinder>& token = serverChannel->getConnectionToken();
        const int fd = serverChannel->getFd();
        mConnectionsByToken.emplace(token, connection);
        std::function<int(int events)> callback =
                std::bind(&InputDispatcher::handleReceiveCallback, this, std::placeholders::_1, token);
        mGlobalMonitorsByDisplay[displayId].emplace_back(serverChannel, pid);
```

四个结论：`Connection(serverChannel, true /*monitor*/, ...)`（行 5555）说明 monitor 走同一套 Connection 机制，所以**必须 ack**；`mGlobalMonitorsByDisplay` 是 per-display（行 5566；字段在 `InputDispatcher.h` 行 272），副屏没建通道就一条也收不到；投递前由 `selectResponsiveMonitorsLocked`（行 2014-2033）过滤 `responsive == false` 的 monitor，并打 `Unresponsive monitor ... will not get the new gesture`；投递目标是 `FLAG_DISPATCH_AS_IS`（行 2686），原样副本，不做坐标变换、不合并。

两个源码级盲区：**按键只有在找到焦点窗口后才投递**——`dispatchKeyLocked` 行 1611-1618 中 `injectionResult != SUCCEEDED` 直接 return，`addGlobalMonitoringTargetsLocked` 在行 1622 才执行；**非指针类 motion 不经过 monitor**——`isPointerEvent` 为假的走 `findFocusedWindowTargetsLocked`（行 1703-1706），而 monitor 投递在行 1733，只覆盖指针分支。

### 2.7 Java 入口的三个反直觉结论

```java
// frameworks/base/services/core/java/com/android/server/input/InputManagerService.java 行 696-704
    public InputChannel monitorInput(String inputChannelName, int displayId) {
        Objects.requireNonNull(inputChannelName, "inputChannelName not be null");
        if (displayId < Display.DEFAULT_DISPLAY) {
            throw new IllegalArgumentException("displayId must >= 0.");
        }
        return mNative.createInputMonitor(displayId, inputChannelName, Binder.getCallingPid());
    }
```

**结论一：`monitorInput` 不是 AIDL 方法，也没有权限检查。** `IInputManager.aidl` 只声明了 `monitorGestureInput`（行 119-120）；全树唯一 `monitorInput` 调用方是 `DisplayContent.java` 行 1067（给 `PointerEventDispatcher` 建通道）。它只能在 system_server 内调，`Binder.getCallingPid()` 拿到的是自己，所以天然不校验权限。

**结论二：`monitorGestureInput`（行 753-779）走 spy window，不是 global monitor。** 它检查 `MONITOR_INPUT` 后调 `createSpyWindowGestureMonitor`（行 707），把通道塞进 `mInputMonitors` 并建成 spy 窗口，事件由 `findTouchedSpyWindowsAtLocked`（行 1136-1155）按命中收集。**只拿指针**，拿不到按键，也拿不到被 drop 的触摸。`MONITOR_INPUT` 在 `frameworks/base/core/res/AndroidManifest.xml` 行 6273-6274 声明为 `signature|recents`，三方 App 拿不到。

**结论三：`PointerEventDispatcher` 会二次过滤掉按键。** 即使通道收到了按键，消费端只处理 `MotionEvent`：

```java
// frameworks/base/services/core/java/com/android/server/wm/PointerEventDispatcher.java 行 39-58
    @Override
    public void onInputEvent(InputEvent event) {
        try {
            if (event instanceof MotionEvent
                    && (event.getSource() & InputDevice.SOURCE_CLASS_POINTER) != 0) {
                // ... 复制 mListenersArray 后逐个回调 onPointerEvent
            }
        } finally { finishInputEvent(event, false); }
    }
```

想顺便记按键，必须自己写 `InputEventReceiver` 子类。

### 2.8 端到端时序

```mermaid
sequenceDiagram
    participant HW as 车身按键与触摸屏
    participant EH as EventHub
    participant IR as InputReader
    participant ID as InputDispatcher
    participant MON as Global monitor 通道
    participant APP as 焦点窗口

    HW->>EH: evdev 写入 /dev/input/eventN
    EH->>IR: getEvents 返回 RawEvent 数组
    IR->>IR: processEventsLocked 按设备切批
    IR->>IR: KeyboardInputMapper 映射 scanCode 到 keyCode
    IR->>ID: flush 批量下发 NotifyKeyArgs
    ID->>ID: dispatchOnceInnerLocked 取一个事件
    ID->>ID: 计算 dropReason
    ID->>ID: dispatchKeyLocked 找焦点窗口
    ID->>MON: addGlobalMonitoringTargetsLocked 投递副本
    ID->>APP: dispatchEventLocked 投递原始事件
    MON-->>ID: finishInputEvent 回 ack
    Note over ID,MON: 未 ack 的 monitor 会被判 unresponsive 并跳过
```

最容易忽略的是最后一行：monitor 是**双向**的。收到副本必须 `finishInputEvent`，否则被 `selectResponsiveMonitorsLocked` 剔掉，而你在 App 侧只看到「日志突然变少」，没有任何报错。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 依据 | 说明 |
|---|---|---|
| 拿到全部按键与触摸副本 | `InputDispatcher.cpp` 行 1622、1733 | 两条分发路径都投递 |
| 全 display 覆盖 | 行 5566 | 每屏一条通道，互不影响 |
| 不响应自动降级 | 行 2014-2033 | 只丢副本，不阻塞真实分发 |
| 只读不改目标 | 行 2686 | 与真实投递解耦 |
| 区分「没来」与「被丢」 | 行 928-934 | 只有 dispatcher 打点能做 |
| 拿到原始 scanCode | `EventHub.cpp` 行 1700 前后 | 与 MCU 对账的可信来源 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| App 直接调 `monitorInput` | 不在 AIDL，只能 system_server 内调 | `IInputManager.aidl` 行 119-120；`DisplayContent.java` 行 1067 |
| monitor 看到无焦点时的按键 | `dispatchKeyLocked` 提前 return | 行 1611-1622 |
| `monitorGestureInput` 拿按键 | 它是 spy window，只收指针 | 行 707；行 1136 |
| 监控保证证据不丢 | 内存队列 + 无 fsync | 需自行落盘，见 5.2 |
| 观测「App 收到后怎么处理」 | 观测点在分发前 | 只能 App 侧埋点 |
| 零成本 | 至少一次写 fd 或一次原子写 | 见 7.4 |

### 3.3 为什么边界在这里

InputFlinger 的设计目标只有一条：**尽快、按正确目标送出事件**。监控是顺带的，所以 monitor 通道被设计成「可丢」（行 2014-2033），分发入口不做持久化（它在 -8 线程上），权限上只开放 `monitorGestureInput`（`signature|recents`），因为「看到全部输入」等价于「能记录密码」。结论：**监控必须自己承担落盘与限流，系统不会兜底**。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：观测层

| 方案 | 做法 | 收益 | 风险 | 结论 |
|---|---|---|---|---|
| A 只做 Reader 旁路 | `loopOnce` 后打点 | 延迟最低、能看原始码 | -8 线程上做日志，直接掉帧 | 仅调试 |
| B 只用 monitor 通道 | `monitorInput` + Receiver | 零侵入、可长期开 | 看不到被丢事件、看不到无焦点按键 | 长期观测 |
| C dispatcher 打点 | 行 911 前记录 | 有 `dropReason`，证据完整 | 需自己控成本 | **主选** |
| D C + 异步落盘 | 无锁环 + 独立线程 | 崩溃后可回溯 | 多一线程、多一份存储 | **主选** |

选 **C + D**，A 只作硬件对账的临时开关。落盘方式上，`ALOGI`（每条，可能阻塞）、同步写文件（每条，抖动最大）都不可接受；**内存环 + 2s 批量写**是唯一兼顾完整性与成本的方案，代价是崩溃最多丢 2s。

### 4.2 选定架构

```mermaid
graph TD
    KEY["dispatchOnceInnerLocked 行 911 之前"] --> REC["ImsKeyRecorder record 无锁写"]
    REC --> RING["环形缓冲 8192 条 约 256KB"]
    RING --> WRT["writer 线程 每 2s drain"]
    WRT --> FILE["/data/misc/ims/keylog.txt"]
    WRT --> ROT["超过 1MB 轮转为 .1"]
    RING --> DUMP["dumpsys input 导出"]
    PROP["persist.sys.ims.demo.global_monitor.enable"] --> WRT
    MON["monitorInput 通道"] --> JAVA["CarInputMonitor 系统内观测"]
```

### 4.3 影响面

| 影响面 | 变化 | 风险 | 缓解 |
|---|---|---|---|
| dispatcher 热路径 | 每按键 2 次原子读 + 32 字节拷贝 | 低 | 关闭时首行 return |
| 内存 | 256KB 常驻 | 低 | 环大小可配 |
| 存储 | ≤ 1MB/h | 中 | 轮转 + 总量上限 |
| SELinux | 新增 `/data/misc/ims` 写 | 中 | 补 `file_contexts`，否则静默失败 |
| 线程 | 新增 1 个 writer | 低 | `BACKGROUND` 优先级 |
| 厂商定制 | `InputDispatcher.cpp` 有 `/// M:PerfBoost`（行 48-50） | 低 | 补丁不覆盖厂商段 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ims.demo.global_monitor.enable` | 0 | 总开关（native 环 + Java 通道） |
| `persist.sys.ims.demo.global_monitor.ring` | 8192 | 环容量，必须是 2 的幂 |
| `persist.sys.ims.demo.global_monitor.path` | `/data/misc/ims/keylog.txt` | 落盘路径 |
| `persist.sys.ims.demo.global_monitor.max_bytes` | 1048576 | 单文件上限 |
| `persist.sys.ims.demo.global_monitor.java` | 0 | 是否启动 Java 观测 |
| `persist.sys.ims.demo.global_monitor.sample` | 1 | Java 侧抽样 |
| `persist.sys.ims.demo.global_monitor.raw` | 0 | 路径 A 旁路（危险，仅调试） |

### 5.2 新增 `ImsKeyRecorder.h`（header-only）

放 `frameworks/native/services/inputflinger/dispatcher/ImsKeyRecorder.h`。header-only 为了不改 filegroup；`InputDispatcher.cpp` 行 41-43 已有 `#include "Connection.h"` 这类同目录引用，说明同目录 quoted include 可用。

```cpp
// frameworks/native/services/inputflinger/dispatcher/ImsKeyRecorder.h
#pragma once
#include <android-base/properties.h>
#include <atomic>
#include <chrono>
#include <mutex>
#include <string>
#include <thread>
namespace android {
// 车机故障复现：单生产者（InputDispatcher）无锁环 + 独立落盘线程；生产端不加锁不做 IO，满了就丢。
class ImsKeyRecorder {
public:
    static constexpr uint64_t CAPACITY = 8192;   // 2 的幂，改大小必须同步改掩码
    struct Record {
        int64_t eventTime; int32_t deviceId; int32_t action;   int32_t keyCode;
        int32_t scanCode;  int32_t displayId; int32_t policyFlags; int32_t dropReason;
    };
    static ImsKeyRecorder& get() { static ImsKeyRecorder s; return s; }
    void record(const Record& r) noexcept {
        if (!mEnabled.load(std::memory_order_relaxed)) return;   // 关闭时只有这一次读
        const uint64_t head = mHead.load(std::memory_order_relaxed);
        const uint64_t tail = mTail.load(std::memory_order_acquire);
        if (head - tail >= CAPACITY) { mDropped.fetch_add(1, std::memory_order_relaxed); return; }
        mRing[head & (CAPACITY - 1)] = r;
        mHead.store(head + 1, std::memory_order_release);
    }
    void dump(std::string& out) const;
private:
    ImsKeyRecorder() : mWriter([this] { writerLoop(); }) {}
    ~ImsKeyRecorder() { mStop.store(true); if (mWriter.joinable()) mWriter.join(); }
    void writerLoop();
    Record mRing[CAPACITY];
    std::atomic<uint64_t> mHead{0}, mTail{0}, mDropped{0};
    std::atomic<bool> mEnabled{false}, mStop{false};
    mutable std::mutex mDumpLock;
    std::thread mWriter;
};
} // namespace android
```

三个设计点：`mEnabled` 由 writer 线程刷新，热路径只读一个 atomic（属性读取虽走共享内存，但在 600 events/s 下仍是不必要的开销）；满了就丢、绝不等待，监控的价值是「有证据」而不是「一条不少」，让生产者等消费者是这类设计的经典错误；`Record` 是 32 字节 POD，8192 条 = 256KB，对上 4.3 的预算。

### 5.3 补丁一：`InputDispatcher.cpp` 记录、导出、落盘

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
@@ 行 41-43 include 区 @@
 #include "Connection.h"
 #include "DebugConfig.h"
+#include "ImsKeyRecorder.h"   // IMS Demo 01：车机按键账本
 #include "InputDispatcher.h"
@@ 行 909-928 switch 结束之后、if done 之前 @@
             done = dispatchMotionLocked(currentTime, motionEntry, &dropReason, nextWakeupTime);
             break;
         }
     }
 
+    // IMS Demo 01：只记 KEY，必须在 dropReason 定型之后、releasePendingEventLocked 之前。
+    // 关闭时 record 首行 return；此处不取锁、不分配、不做 IO。
+    if (mPendingEvent->type == EventEntry::Type::KEY) {
+        const KeyEntry& ke = static_cast<const KeyEntry&>(*mPendingEvent);
+        ImsKeyRecorder::Record rec{};
+        rec.eventTime = ke.eventTime;  rec.deviceId = ke.deviceId;
+        rec.action = ke.action;        rec.keyCode = ke.keyCode;
+        rec.scanCode = ke.scanCode;    rec.displayId = ke.displayId;
+        rec.policyFlags = static_cast<int32_t>(ke.policyFlags);
+        rec.dropReason  = static_cast<int32_t>(dropReason);
+        ImsKeyRecorder::get().record(rec);
+    }
     if (done) {
@@ 行 6222 dumpDispatchStateLocked 之后 @@
     dump += "Input Dispatcher State:\n";
     dumpDispatchStateLocked(dump);
+
+    // IMS Demo 01：把内存环导出到 dumpsys input
+    ImsKeyRecorder::get().dump(dump);
```

**为什么放在 `if (done)` 之前而不是 `dispatchKeyLocked` 内**：`dispatchKeyLocked` 有「等 policy 结果」的早退路径（行 1568-1593），会把事件放回队列下一轮再处理；只有 `done == true` 时 `dropReason` 才是终值。

`dump` 与 `writerLoop` 放同目录新 `.cpp`，需加入 `dispatcher/Android.bp` 行 32-52 的 `libinputdispatcher_sources`（该库是静态库，见行 77-80）：

```cpp
// frameworks/native/services/inputflinger/dispatcher/ImsKeyRecorder.cpp
void ImsKeyRecorder::writerLoop() {
    int waited = 0;
    char buf[16 * 1024];
    while (!mStop.load(std::memory_order_relaxed)) {
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
        if (++waited < 20) continue;           // 每 2s 一轮：刷新开关 + 批量落盘
        waited = 0;
        mEnabled.store(android::base::GetBoolProperty(
                "persist.sys.ims.demo.global_monitor.enable", false),
                std::memory_order_relaxed);
        const int n = drain(buf, sizeof(buf));  // 一次最多 200 条拼文本
        if (n > 0) appendToFile(buf, n);        // fopen "ae" + 单次 fwrite + fclose
    }
}
void ImsKeyRecorder::dump(std::string& out) const {   // 加锁取 head/tail，打印 count/dropped/enabled
    std::lock_guard<std::mutex> _l(mDumpLock);
    const uint64_t head = mHead.load(std::memory_order_acquire);
    out += StringPrintf("\nIms Key Recorder: count=%" PRIu64 " dropped=%" PRIu64 " enabled=%d\n",
                        head - mTail.load(std::memory_order_acquire), mDropped.load(),
                        mEnabled.load() ? 1 : 0);
    // 再遍历最近 64 条，按下面格式逐行输出：
    //   t=eventTime dev=.. act=.. key=.. scan=.. disp=.. pol=0x.. drop=..
}
```

落盘要点：**不要 `fsync`**。2s 一次 fsync 会把成本抬到毫秒级抖动；车机掉电场景我们接受丢 2s。轮转按 `max_bytes` 检查，超过就 `rename` 成 `.1`（只保留一份旧文件）。

### 5.4 补丁二：InputReader 旁路（可选，仅硬件对账）

```diff
--- a/frameworks/native/services/inputflinger/reader/InputReader.cpp
+++ b/frameworks/native/services/inputflinger/reader/InputReader.cpp
@@ 行 20 include 区 @@
 #include <android-base/stringprintf.h>
+#include <android-base/properties.h>
@@ 行 103 getEvents 之后、行 105 加锁之前 @@
     size_t count = mEventHub->getEvents(timeoutMillis, mEventBuffer, EVENT_BUFFER_SIZE);
 
+    // IMS Demo 01 路径 A：不持锁、只打点，用于确认硬件是否上报。
+    if (count && android::base::GetBoolProperty(
+                         "persist.sys.ims.demo.global_monitor.raw", false)) {
+        static uint64_t sSeq = 0;
+        for (size_t i = 0; i < count; i++) {
+            const RawEvent& e = mEventBuffer[i];
+            if (e.type == EV_KEY && (sSeq++ % 32) == 0) {
+                ALOGI("imsDemo raw dev=%d code=%d value=%d", e.deviceId, e.code, e.value);
+            }
+        }
+    }
     { // acquire lock
```

风险写在代码旁：这段在 -8 优先级、每次唤醒遍历 `count`，`sample=32` 是底线；验证完必须关掉。

### 5.5 Java 侧：system_server 内全量观测（含按键）

```java
// frameworks/base/services/core/java/com/android/server/input/CarInputMonitor.java
package com.android.server.input;
import android.os.Handler; import android.os.HandlerThread; import android.os.SystemProperties;
import android.util.Slog; import android.view.Display; import android.view.InputChannel;
import android.view.InputEvent; import android.view.InputEventReceiver;
import android.view.KeyEvent; import android.view.MotionEvent;
/** 复用 InputManagerService.monitorInput 的 global monitor 通道。
 *  通道是 per-display 的；不 ack 会被判 unresponsive 并从投递列表剔除。 */
final class CarInputMonitor {
    private static final String TAG = "CarInputMonitor";
    private static final String PROP = "persist.sys.ims.demo.global_monitor";
    private final InputManagerService mService;
    private HandlerThread mThread; private InputChannel mChannel;
    private Receiver mReceiver;    private long mSeq;
    CarInputMonitor(InputManagerService service) { mService = service; }
    void start() {
        if (!SystemProperties.getBoolean(PROP + ".java", false) || mReceiver != null) return;
        mThread = new HandlerThread("CarInputMonitor");
        mThread.start();
        mChannel = mService.monitorInput("CarInputMonitor", Display.DEFAULT_DISPLAY);
        mReceiver = new Receiver(mChannel, new Handler(mThread.getLooper()));
        Slog.i(TAG, "monitor started, channel=" + mChannel.getName());
    }
    void stop() {   // 顺序不能反：先停接收，再关通道，最后退线程
        if (mReceiver != null) { mReceiver.dispose(); mReceiver = null; }
        if (mChannel != null) { mChannel.dispose(); mChannel = null; }
        if (mThread != null) { mThread.quitSafely(); mThread = null; }
    }
    private final class Receiver extends InputEventReceiver {
        Receiver(InputChannel channel, Handler handler) { super(channel, handler.getLooper()); }
        @Override public void onInputEvent(InputEvent event) {
            try {
                final int sample = Math.max(1, SystemProperties.getInt(PROP + ".sample", 1));
                if (sample > 1 && (mSeq++ % sample) != 0) return;
                if (event instanceof KeyEvent) {
                    final KeyEvent ke = (KeyEvent) event;
                    Slog.i(TAG, "key act=" + ke.getAction() + " code=" + ke.getKeyCode()
                            + " scan=" + ke.getScanCode() + " dev=" + ke.getDeviceId());
                } else if (event instanceof MotionEvent) {
                    final MotionEvent me = (MotionEvent) event;
                    Slog.i(TAG, "motion act=" + me.getActionMasked() + " x=" + me.getX()
                            + " y=" + me.getY() + " ptrs=" + me.getPointerCount());
                }
            } finally {
                finishInputEvent(event, false);   // 必须 ack，否则被 selectResponsiveMonitorsLocked 剔除
            }
        }
    }
}
```

注册点只有一处，`InputManagerService.systemRunning`（行 508）：

```diff
--- a/frameworks/base/services/core/java/com/android/server/input/InputManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/input/InputManagerService.java
@@ 行 508 systemRunning 开头 @@
     public void systemRunning() {
         if (DEBUG) { Slog.d(TAG, "System ready."); }
+        // IMS Demo 01：按属性启动全局输入观测
+        mCarInputMonitor = new CarInputMonitor(this);
+        mCarInputMonitor.start();
         mNotificationManager = (NotificationManager)mContext.getSystemService(
```

字段声明加在类字段区：`private CarInputMonitor mCarInputMonitor;`。属性为 0 时 `start()` 首行返回，**不建线程、不建通道**。

落地顺序：量产出厂只开 native 环（`enable=1`、`java=0`、`sample=4`）；售后复现临时 `java=1` 拉实时流并配合 `logcat -b events | grep 62001` 对齐焦点；硬件对账临时 `raw=1`；关闭时以 `dumpsys input` 显示 `enabled=0` 且文件不再增长为准。

---

## 六、集成与编译

本基线把 inputflinger 拆成 4 个库，**改的文件与要 push 的 so 不是一一对应**：

| 改动文件 | 编进哪个库 | 依据 |
|---|---|---|
| `dispatcher/InputDispatcher.cpp`、`dispatcher/ImsKeyRecorder.cpp` | `libinputflinger.so`（经静态库 `libinputdispatcher` 链接） | `Android.bp` 行 96-97、115-116；`dispatcher/Android.bp` 行 77-80 |
| `reader/InputReader.cpp` | `libinputreader.so` | `reader/Android.bp` 行 84-86 |
| `InputListener.cpp`（如在 flush 打点） | `libinputflinger_base.so` | `Android.bp` 行 57-63、161-162 |
| `InputManagerService.java`、`CarInputMonitor.java` | `services.jar` | 随 `m services` 编译 |

```bash
cd /path/to/aosp && source build/envsetup.sh && lunch <车机产品>-userdebug
m libinputflinger libinputreader libinputflinger_base services -j32
adb root && adb remount
adb push out/target/product/<产品>/system/lib64/libinputflinger.so      /system/lib64/
adb push out/target/product/<产品>/system/lib64/libinputreader.so       /system/lib64/
adb push out/target/product/<产品>/system/lib64/libinputflinger_base.so /system/lib64/
adb push out/target/product/<产品>/system/framework/services.jar        /system/framework/
adb shell stop && adb shell start
```

**要重启「inputflinger」吗**：要，但本基线输入主链路跑在 system_server 里——`com_android_server_input_InputManagerService.cpp` 行 424 在 `NativeInputManager` 构造时 `new InputManager(...)`，`frameworks/base/services/core/jni/Android.bp` 行 124-125 把 `libinputflinger`、`libinputflinger_base` 链进 `libandroid_servers`。所以 .so 已被映射，**替换文件不会热加载，必须 `stop && start` 或重启**。源码树里另有独立服务入口 `host/inputflinger.rc` 行 1，排查时以 `adb shell ps -A | grep inputflinger` 与 `dumpsys input` 线程名为准。

SELinux 三处缺一不可：`file_contexts` 里 `/data/misc/ims(/.*)? u:object_r:ims_demo_data_file:s0`；`system_server.te` 里允许对该目录 `create_dir_perms`、对文件 `create_file_perms`；`property_contexts` 里把 `persist.sys.ims.demo.global_monitor.` 映射到 `ims_demo_prop`。漏掉 `file_contexts` 的典型现象是**没有任何报错、文件永不出现**（`fopen` 返回 null 被静默吞掉），所以实现里必须 `ALOGE("cannot open %s: %s", path, strerror(errno))` 打一次。

---

## 七、验证方法

```bash
adb shell setprop persist.sys.ims.demo.global_monitor.enable 1
adb shell setprop persist.sys.ims.demo.global_monitor.java 1
adb shell stop && adb shell start

adb logcat -s CarInputMonitor                     # Java 通道
adb shell input keyevent 85                       # 注入事件应立即可见

adb shell getevent -il | grep -A6 mtk-kpd         # 确认真实设备的 name 与节点
adb shell getevent -c 20 -l /dev/input/eventN     # 按方向盘键，看 EV_KEY 的 code

adb shell dumpsys input | sed -n '/Ims Key Recorder/,/^$/p'
adb shell ls -l /data/misc/ims/ && adb shell head -5 /data/misc/ims/keylog.txt
```

`input keyevent` 注入的事件**不经过 EventHub**（直接进 dispatcher），所以能验证 5.3 与 5.5，**不能**验证 5.4 的 reader 旁路，也不能验证 KL 映射（那是 Demo 02）。判据：`drop=0` 为 `NOT_DROPPED`；`2` 是 `STALE`、`3` 是 `BLOCKED` 时说明事件到了被系统丢了，转 ANR 流程。

T2 用 perfetto 抓 `input` + `sched`，比较 reader/dispatcher slice 的 P99，增量须 ≤ 0.2ms；T3 用 `dumpsys gfxinfo <pkg> framestats` 对比 jank 率，相对变化须 ≤ 1%；T5 用 `du -h /data/misc/ims` 跑 1 小时，须 ≤ 1MB；T6 关闭后连按 200 次，`dumpsys` 无该段且 `logcat` 无输出；T1 必须**同窗口**对账——先后台 `getevent -c 1000 > /tmp/gev.txt`，再按 1000 次键，最后比条数，覆盖率 ≥ 99.9%。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| `dumpsys input` 无 `Ims Key Recorder` 段 | 补丁没进 `libinputflinger.so`，或 dump 插入点被厂商段覆盖 | `adb shell strings /system/lib64/libinputflinger.so \| grep "Ims Key Recorder"` | 重新 `m libinputflinger`，确认 push 的是 `libinputflinger.so` |
| 有 `count` 但不增长 | `enable` 为 0，或 writer 还没刷新开关（最长 2s） | 看 `enabled=` 字段 | 打开属性后等 2s，必要时重启 |
| 有记录但 App 没收到 | `drop` 非 0 | 对照 2.5 的表 | `STALE`/`BLOCKED` 查应用卡顿；`POLICY` 查 PWMS |
| 完全没有按键记录 | keyCode 落在 305-329，被 `PhoneWindowManager` 行 2750-2756 交给 `KeyServiceManager` | `logcat -s KeyServiceManager` | 换 keyCode 区间，见 Demo 02 |
| 落盘文件为空 | SELinux 拒绝或目录不存在 | `adb logcat \| grep avc` | 补 `file_contexts` 与 `mkdirs` |
| 文件增长过快 | 触摸也在记，或 `sample=1` | `du -h` 对比 | 本 Demo 只记 KEY；触摸用 Java 侧 `sample` |
| `Global monitors` 为空 | `java=0` 或 `monitorInput` 抛异常 | `logcat -s CarInputMonitor` | 确认 `systemRunning` 执行过，displayId ≥ 0 |
| 观测一段后 monitor 静默丢事件 | 没 ack 被判 unresponsive | `dumpsys input` 搜 `Unresponsive monitor` | `finishInputEvent` 放 `finally` |
| 副屏收不到 | 只给 display 0 建了通道 | 数 `Global monitors on display` 有几行 | 每个 displayId 各建一条 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| reader 线程被日志拖慢 | 高 | -8 上任何阻塞都掉帧 | 路径 A 默认关，`sample` ≥ 32 |
| 环占内存 | 低 | 8192 × 32B = 256KB | 静态分配、可配 |
| 存储写满 | 中 | 长期开启 | 1MB 轮转 + 总量上限 |
| 隐私投诉 | 高 | 记录全部按键 | 只记 KEY 不记字符；出厂默认关；过合规 |
| SELinux 静默失败 | 中 | 文件不生成且无报错 | `ALOGE` + dump 暴露错误 |
| 与厂商 KeyService 冲突 | 中 | 305-329 被接管 | 监控只读不改，天然不冲突 |
| OTA 覆盖 | 中 | 属性留、代码还原 | 纳入厂商 framework 分支 |

```bash
adb shell setprop persist.sys.ims.demo.global_monitor.enable 0   # ≤ 2s 生效
adb shell setprop persist.sys.ims.demo.global_monitor.java 0
adb shell setprop persist.sys.ims.demo.global_monitor.raw 0
adb shell dumpsys input | grep -c "Ims Key Recorder"             # 0 或 enabled=0；彻底回退还原三个 so 与 services.jar 后重启
```

硬要求：属性为 0 时 `record()` 首行 return、`start()` 首行 return，不产生线程、文件、日志。

---

## 十、延伸问答

### Q1：为什么不能在 `QueuedInputListener::flush` 里做全局监控？

**考点**：观测点语义。

- `flush`（`InputListener.cpp` 行 380-385）只是逐个 `args->notify(mInnerListener)` 后 `clear()`，事件**还没进 dispatcher**，既没有 `dropReason`，也还没有「能否投递」的结论（行 928-934 才有）；而它在 InputReader 线程、锁外（`InputReader.cpp` 行 128-140 注释说明这是防死锁），打点等于给 reader 加负载。
- **加分项**：`flush` 能看到「一次唤醒批量产生了多少事件」，适合判断触摸上报频率是否异常，但不适合做证据链。

### Q2：`monitorInput` 和 `monitorGestureInput` 差在哪？

**考点**：是否读过 AIDL 与 `createSpyWindowGestureMonitor`。

- `monitorInput`（行 696）**不在 AIDL**，唯一调用方是 `DisplayContent.java` 行 1067（给 `PointerEventDispatcher` 建通道），没有权限校验，因为只能 system_server 调；`monitorGestureInput`（行 753）在 AIDL 里（行 119-120），要 `MONITOR_INPUT`（`signature|recents`），造 spy window（行 707），只收指针。
- **加分项**：global monitor 能收按键（行 1622），但只在找到焦点窗口之后；spy window 永远收不到按键。

### Q3：监控副本为什么会被静默丢弃？

**考点**：`selectResponsiveMonitorsLocked`。

- `addGlobalMonitoringTargetsLocked`（行 2677-2692）投递前先过滤，`responsive == false` 被剔掉并打 `Unresponsive monitor ...`（行 2014-2033）；`responsive` 由 ack 决定，收到副本必须 `finishInputEvent`，长期不 ack 即判不响应。
- **加分项**：这正是「监控不该影响主链路」的设计；客户端在 `onInputEvent` 里只能入队，不能做重活。

### Q4：多屏车机怎么保证副屏也被监控？

**考点**：`mGlobalMonitorsByDisplay` 结构。

- 它是 `map<int32_t, vector<Monitor>>`（`InputDispatcher.h` 行 272），key 是 displayId；`addGlobalMonitoringTargetsLocked` 用 `getTargetDisplayId(*entry)` 查表（行 1622、1733），display 1 没建通道就一条也收不到，必须每屏各调一次 `monitorInput`。
- **加分项**：`dumpsys input` 按 `Global monitors on display %d` 分行打印（行 5371-5378），数行数即知覆盖几个屏。

### Q5：为什么落盘要用独立线程？

**考点**：线程优先级与锁。

- `InputThread.cpp` 行 45 用 `ANDROID_PRIORITY_URGENT_DISPLAY`（`graphics.h` 行 58 = -8）启动 dispatcher；`dispatchOnce` 的整个处理都在 `mLock` 内（行 632-660），锁内写文件会把单次处理从微秒拉到毫秒，推迟后续事件与 `processAnrsLocked`（行 650）。
- **加分项**：即使用独立线程，也要「无锁环 + 满了就丢」，否则生产者仍会被消费者拖住。

---

> **衔接**：按键映射与 `.kl` 加载见 `ims/demos/02_key_remap`；触摸命中与区域过滤见 `ims/demos/03_touch_filter`；`drop=STALE` 之后的 ANR 流程见 `ams/08_error_anr` 与 `ams/demos/03_anr`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
