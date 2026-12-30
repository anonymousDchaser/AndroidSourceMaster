# InputReader 与事件加工（功能 03）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录
> 核心文件：`frameworks/native/services/inputflinger/reader/InputReader.cpp`、
> `frameworks/native/services/inputflinger/reader/InputDevice.cpp`、
> `frameworks/native/services/inputflinger/reader/mapper/*`、`InputListener.cpp`、
> `frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp`。
> 所有行号均来自真实 Grep/Read。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**InputReader 是「原始事件 → 语义事件」的加工车间。** 它从 EventHub 拿到 `RawEvent`（`type/code/value` 三元组），按设备类型交给不同 `InputMapper`，产出 `NotifyKeyArgs`/`NotifyMotionArgs` 等规范化事件，再经 `QueuedInputListener.flush()` 批量推给下游的 blocker/classifier/dispatcher（01 篇 2.5）。

它由 `createInputReader`（InputReaderFactory.cpp 行 23-26）创建，构造时同时拿到 `EventHub`、`InputReaderPolicyInterface` 和 `InputListenerInterface`（行 25）；本基线的 listener 是 `UnwantedInteractionBlocker`（InputManager.cpp 行 65-66）。

### 1.2 为什么（Why）

1. **为什么需要 mapper 家族**：不同设备（键盘/鼠标/单点触摸/多点触摸/手柄/开关/旋钮/传感器）上报的原始码截然不同，但上层只认 `KeyEvent`/`MotionEvent`。`InputDevice::addEventHubDevice`（InputDevice.cpp 行 144-231）按 `InputDeviceClass` 挂不同 mapper，把差异封装在 reader 层。
2. **为什么要批处理（batch）**：`processEventsLocked`（InputReader.cpp 行 145-181）把**同一设备、同为非合成事件**的连续若干 `RawEvent` 合成一个 batch（行 151-157），传给 mapper 一次性处理，保证一次 `SYN_REPORT` 内的事件原子性。
3. **为什么合成事件与真实事件分流**：`rawEvent->type < EventHubInterface::FIRST_SYNTHETIC_EVENT`（行 149）走 mapper；否则走设备增删（行 163-176）。阈值常量在 EventHub.h 行 239。
4. **为什么要 `QueuedInputListener`**：mapper 产出事件时不能立刻回调 dispatcher——reader 持着 `mLock`，而 dispatcher 可能反过来调 reader 的 `getScanCodeState`。注释（InputReader.cpp 行 136-141）明确说这是为了避免死锁，所以先入队（InputListener.cpp 行 345-353），`loopOnce` 末尾在锁外 `flush()`（行 142）。
5. **为什么 policyFlags 来自键盘布局文件**：`EventHub::mapKey` 的 `*outFlags`（EventHub.cpp 行 1003）来自 `.kl` 文件的 `keyLayoutMap->mapKey`；键盘 mapper 再追加 `POLICY_FLAG_WAKE`（KeyboardInputMapper.cpp 行 344-347）。这些标志最终决定事件是否唤醒屏幕、是否交给 App（JNI cpp 行 1227/1291）。
6. **为什么要按设备 descriptor 复用 InputDevice**：`createDeviceLocked`（行 270-287）先按 descriptor 找已有设备（行 272-275），命中则复用并 `addEventHubDevice`（行 285）。这样同一物理设备的多个 event 节点会被聚合成一个逻辑设备。

### 1.3 怎么做（How）

一句话：**`loopOnce` 取 timeout → `getEvents` 拿 RawEvent → `processEventsLocked` 分流 → 设备增删更新 `mDevices`/mapper → 真实事件 batch 交给 `InputDevice::process` → mapper 规范化并附带 policyFlags → `NotifyXxxArgs` 入队 → 锁外 `flush()` 推给下游**。

### 1.4 架构图

```mermaid
graph TD
    EH["EventHub RawEvent"]
    IR["InputReader loopOnce"]
    PE["processEventsLocked 分流"]
    ID["InputDevice 按设备聚合"]
    IM["InputMapper 家族"]
    Q["QueuedInputListener 入队"]
    FL["flush 锁外推送"]
    BL["UnwantedInteractionBlocker"]
    CL["InputClassifier"]
    DS["InputDispatcher"]
    EH -->|"getEvents 行103"| IR
    IR --> PE
    PE -->|"真实事件 batch 行161"| ID
    ID -->|"for_each_mapper 行405"| IM
    IM -->|"NotifyKey NotifyMotion"| Q
    IR -->|"行142"| FL
    Q --> FL
    FL --> BL
    BL --> CL
    CL --> DS
```

**知识点评述**：注意「设备增删」和「数据事件」在 reader 里走两条完全不同的路：前者只改 `mDevices` 和策略通知（行 132），后者才产出 `NotifyXxxArgs`。`mGeneration`（构造时初始化为 1，行 52）在设备变化时 bump，用来通知 WMS 设备列表变了。

---

## 2. 核心代码剖析

### 2.1 构造与启动：EventHub 被注入

`frameworks/native/services/inputflinger/reader/InputReader.cpp`

```cpp
// 行 43-59：构造
InputReader::InputReader(std::shared_ptr<EventHubInterface> eventHub,
                         const sp<InputReaderPolicyInterface>& policy,
                         InputListenerInterface& listener)
      : mContext(this),
        mEventHub(eventHub),                               // 47
        mPolicy(policy),                                   // 48
        mQueuedListener(listener),                         // 49
        mGlobalMetaState(AMETA_NONE),
        mLedMetaState(AMETA_NONE),
        mGeneration(1),                                    // 52：设备列表版本号
        mNextInputDeviceId(END_RESERVED_ID),
        mDisableVirtualKeysTimeout(LLONG_MIN),
        mNextTimeout(LLONG_MAX),                           // 55
        mConfigurationChangesToRefresh(0) {                // 56
    refreshConfigurationLocked(0);                         // 57：向 policy 取配置
    updateGlobalMetaStateLocked();
}
// 行 63-70：启动
status_t InputReader::start() {
    if (mThread) return ALREADY_EXISTS;
    mThread = std::make_unique<InputThread>(
            "InputReader", [this]() { loopOnce(); }, [this]() { mEventHub->wake(); }); // 67-68
    return OK;
}
```

**逐段讲解**：构造的三个入参分别来自 `createInputReader`（InputReaderFactory.cpp 行 25）：`new EventHub()`、`InputManager` 传下来的 reader policy、以及作为 listener 的 `UnwantedInteractionBlocker`。行 57 `refreshConfigurationLocked(0)` 内部调 `mPolicy->getReaderConfiguration(&mConfig)`（行 340），即向 Java IMS 查询配置——**这是构造期唯一一次 Java→native 配置拉取**。行 67-68 启动线程，唤醒函数直连 EventHub（02 篇 2.6）。

### 2.2 loopOnce：reader 的心跳

`frameworks/native/services/inputflinger/reader/InputReader.cpp`

```cpp
// 行 81-143（节选）
void InputReader::loopOnce() {
    int32_t oldGeneration;
    int32_t timeoutMillis;
    bool inputDevicesChanged = false;
    std::vector<InputDeviceInfo> inputDevices;
    { // acquire lock
        std::scoped_lock _l(mLock);                        // 87
        oldGeneration = mGeneration;
        timeoutMillis = -1;
        uint32_t changes = mConfigurationChangesToRefresh;
        if (changes) {
            mConfigurationChangesToRefresh = 0;
            timeoutMillis = 0;                             // 95：有配置变更立即醒来
            refreshConfigurationLocked(changes);           // 96
        } else if (mNextTimeout != LLONG_MAX) {
            nsecs_t now = systemTime(SYSTEM_TIME_MONOTONIC);
            timeoutMillis = toMillisecondTimeoutDelay(now, mNextTimeout); // 99
        }
    } // release lock
    size_t count = mEventHub->getEvents(timeoutMillis, mEventBuffer, EVENT_BUFFER_SIZE); // 103
    { // acquire lock
        std::scoped_lock _l(mLock);
        mReaderIsAliveCondition.notify_all();              // 107：存活报告
        if (count) processEventsLocked(mEventBuffer, count); // 110
        if (mNextTimeout != LLONG_MAX && now >= mNextTimeout) {
            mNextTimeout = LLONG_MAX;
            timeoutExpiredLocked(now);                     // 120
        }
        if (oldGeneration != mGeneration) {
            inputDevicesChanged = true;
            inputDevices = getInputDevicesLocked();        // 126
        }
    } // release lock
    if (inputDevicesChanged) mPolicy->notifyInputDevicesChanged(inputDevices); // 132
    mQueuedListener.flush();                               // 142：必须在锁外
}
```

**逐段讲解**：`loopOnce` 是每次线程循环的一轮。开头持锁（行 87）算出 timeout：有配置变更则为 0（行 95，让 EventHub 立即返回处理变更），否则按 `mNextTimeout` 算（行 99）。`EVENT_BUFFER_SIZE = 256`（InputReader.h 行 173），所以一次最多处理 256 个 RawEvent。行 107 的 `notify_all` 是 `InputManager::monitor()` 的存活依据（01 篇 Q10）。行 132 在锁外通知 Java 设备列表变化。**行 142 的 `flush()` 特意在锁外**——注释 135-141 说 listener 实际是 dispatcher，它可能回调 reader 的 `getScanCodeState`，持锁会死锁。

```mermaid
flowchart TD
    A["loopOnce 行81"] --> B["持锁算 timeout 行87 至 100"]
    B --> C["EventHub getEvents 行103 解锁等待"]
    C --> D["重取锁 行106"]
    D --> E["notify_all 行107"]
    E --> F{"count 大于 0"}
    F -->|是| G["processEventsLocked 行110"]
    F -->|否| H{"mNextTimeout 到期"}
    G --> H
    H -->|是| I["timeoutExpiredLocked 行120"]
    H -->|否| J{"generation 变化"}
    I --> J
    J -->|是| K["notifyInputDevicesChanged 行132 锁外"]
    J -->|否| L["mQueuedListener.flush 行142 锁外"]
    K --> L
```

### 2.3 processEventsLocked：真实事件与合成事件分流

`frameworks/native/services/inputflinger/reader/InputReader.cpp`

```cpp
// 行 145-181
void InputReader::processEventsLocked(const RawEvent* rawEvents, size_t count) {
    for (const RawEvent* rawEvent = rawEvents; count;) {
        int32_t type = rawEvent->type;
        size_t batchSize = 1;
        if (type < EventHubInterface::FIRST_SYNTHETIC_EVENT) {   // 149：真实事件
            int32_t deviceId = rawEvent->deviceId;
            while (batchSize < count) {                          // 151-157：同设备批处理
                if (rawEvent[batchSize].type >= EventHubInterface::FIRST_SYNTHETIC_EVENT ||
                    rawEvent[batchSize].deviceId != deviceId) break;
                batchSize += 1;
            }
            processEventsForDeviceLocked(deviceId, rawEvent, batchSize); // 161
        } else {                                                  // 162：合成事件
            switch (rawEvent->type) {
                case EventHubInterface::DEVICE_ADDED:
                    addDeviceLocked(rawEvent->when, rawEvent->deviceId); break;      // 165
                case EventHubInterface::DEVICE_REMOVED:
                    removeDeviceLocked(rawEvent->when, rawEvent->deviceId); break;   // 168
                case EventHubInterface::FINISHED_DEVICE_SCAN:
                    handleConfigurationChangedLocked(rawEvent->when); break;         // 171
                default: ALOG_ASSERT(false); break;
            }
        }
        count -= batchSize;
        rawEvent += batchSize;
    }
}
```

**逐段讲解**：`FIRST_SYNTHETIC_EVENT = DEVICE_ADDED = 0x10000000`（EventHub.h 行 232/239）是唯一分流依据。真实事件必须同 `deviceId` 才能 batch（行 152-153），且遇到合成事件立即截断（行 152）；batch 交给 `processEventsForDeviceLocked`（行 161）。合成事件三类分别触发设备添加（行 165）、移除（行 168）、配置刷新（行 171）。`FINISHED_DEVICE_SCAN` 到达时说明本轮扫描完成，此时刷新配置。

| 事件类型 | 判定 | 处理函数 | 结果 |
|---|---|---|---|
| 真实事件 | `type < 0x10000000` | `processEventsForDeviceLocked`（行 161） | batch 交给 mapper |
| `DEVICE_ADDED` | `0x10000000` | `addDeviceLocked`（行 165） | 新建/复用 InputDevice |
| `DEVICE_REMOVED` | `0x20000000` | `removeDeviceLocked`（行 168） | 移除设备 |
| `FINISHED_DEVICE_SCAN` | `0x30000000` | `handleConfigurationChangedLocked`（行 171） | 刷新配置 |

### 2.4 设备生命周期：descriptor 复用与 mapper 装配

`frameworks/native/services/inputflinger/reader/InputReader.cpp`

```cpp
// 行 183-190（addDeviceLocked 节选）
void InputReader::addDeviceLocked(nsecs_t when, int32_t eventHubId) {
    if (mDevices.find(eventHubId) != mDevices.end()) {
        ALOGW("Ignoring spurious device added event for eventHubId %d.", eventHubId);
        return;                                                        // 185
    }
    InputDeviceIdentifier identifier = mEventHub->getDeviceIdentifier(eventHubId); // 189
    std::shared_ptr<InputDevice> device = createDeviceLocked(eventHubId, identifier); // 190
    ...
}
// 行 270-287
std::shared_ptr<InputDevice> InputReader::createDeviceLocked(
        int32_t eventHubId, const InputDeviceIdentifier& identifier) {
    auto deviceIt = std::find_if(mDevices.begin(), mDevices.end(), [identifier](auto& devicePair) {
        return devicePair.second->getDescriptor().size() && identifier.descriptor.size() &&
                devicePair.second->getDescriptor() == identifier.descriptor;   // 272-275
    });
    std::shared_ptr<InputDevice> device;
    if (deviceIt != mDevices.end()) {
        device = deviceIt->second;                                     // 279：复用
    } else {
        int32_t deviceId = (eventHubId < END_RESERVED_ID) ? eventHubId : nextInputDeviceIdLocked();
        device = std::make_shared<InputDevice>(&mContext, deviceId, bumpGenerationLocked(),
                                               identifier);            // 282-283
    }
    device->addEventHubDevice(eventHubId);                             // 285：挂 mapper
    return device;
}
```

**逐段讲解**：`addDeviceLocked` 先按 `eventHubId` 去重（行 184-188），再从 EventHub 取设备标识（行 189）——`getDeviceIdentifier` 在 EventHub.cpp 行 764-768。`createDeviceLocked` 的关键是按 `descriptor` 查找（行 272-275）：命中就复用已有 `InputDevice`（行 279），否则新建并 bump generation（行 282-283）。最后无论新旧都 `addEventHubDevice(eventHubId)`（行 285），把新 event 节点作为子设备挂上。

`frameworks/native/services/inputflinger/reader/InputDevice.cpp` 的 `addEventHubDevice`（行 144-231）是 mapper 装配清单：按 `classes.test(...)` 选择 mapper——`SWITCH`→`SwitchInputMapper`（行 160）、`ROTARY_ENCODER`→`RotaryEncoderInputMapper`（行 165）、`VIBRATOR`→`VibratorInputMapper`（行 170）、键盘源非零→`KeyboardInputMapper`（行 196-197）、`CURSOR`→`CursorInputMapper`（行 202）、`TOUCH_MT`→`MultiTouchInputMapper`（行 207）否则 `TOUCH`→`SingleTouchInputMapper`（行 209）、`JOYSTICK`/`SENSOR`/`EXTERNAL_STYLUS`→对应 mapper（行 214/219/224），末尾 `bumpGeneration()`（行 230）。一个设备可挂多个 mapper；`TOUCH_MT` 与 `TOUCH` 互斥。

| 设备类别（EventHub classes） | 挂载的 Mapper | 行号 |
|---|---|---|
| `SWITCH` | `SwitchInputMapper` | 160 |
| `CURSOR` | `CursorInputMapper` | 202 |
| `TOUCH_MT` / `TOUCH` | `MultiTouchInputMapper` / `SingleTouchInputMapper` | 207 / 209 |
| `KEYBOARD` 等键盘源 | `KeyboardInputMapper` | 196-197 |
| `JOYSTICK` / `SENSOR` / `EXTERNAL_STYLUS` | 对应 mapper | 214 / 219 / 224 |

```mermaid
flowchart TD
    A["DEVICE_ADDED 合成事件"] --> B["addDeviceLocked 行183"]
    B --> C["getDeviceIdentifier 行189"]
    C --> D["createDeviceLocked 行270"]
    D --> E{"descriptor 命中"}
    E -->|是| F["复用 InputDevice 行279"]
    E -->|否| G["new InputDevice 行282"]
    F --> H["addEventHubDevice 行285"]
    G --> H
    H --> I["读 classes 行149"]
    I --> J["挂 Keyboard Cursor MultiTouch 等 mapper 行160 至 224"]
    J --> K["bumpGeneration 行230"]
```

### 2.5 InputDevice::process：逐事件分发与 SYN_DROPPED 恢复

`frameworks/native/services/inputflinger/reader/InputDevice.cpp`

```cpp
// 行 376-411
void InputDevice::process(const RawEvent* rawEvents, size_t count) {
    // 事件必须逐个处理：mapper 可能有必须按接收顺序交错的副作用
    for (const RawEvent* rawEvent = rawEvents; count != 0; rawEvent++) {
        if (mDropUntilNextSync) {                                     // 389
            if (rawEvent->type == EV_SYN && rawEvent->code == SYN_REPORT) {
                mDropUntilNextSync = false;                           // 391：恢复
            } else {
                // 丢弃直到下一个同步事件
            }
        } else if (rawEvent->type == EV_SYN && rawEvent->code == SYN_DROPPED) {
            ALOGI("Detected input event buffer overrun for device %s.", getName().c_str());
            mDropUntilNextSync = true;                                // 402
            reset(rawEvent->when);                                    // 403
        } else {
            for_each_mapper_in_subdevice(rawEvent->deviceId,
                    [rawEvent](InputMapper& mapper) { mapper.process(rawEvent); }); // 405-407
        }
        --count;
    }
}
```

**逐段讲解**：注释 377-381 点明**不能让每个 mapper 批量处理**——例如摇杆移动与手柄按键由不同 mapper 处理，但必须按接收顺序派发。所以这里逐 `RawEvent` 遍历，对每个事件调用该子设备的所有 mapper（行 405-407）。`EV_SYN/SYN_DROPPED`（行 400）表示内核事件缓冲溢出，此时置 `mDropUntilNextSync`（行 402）并 `reset`（行 403），丢弃后续事件直到下一个 `SYN_REPORT`（行 390-391）——这是一种**帧级原子性恢复**：宁可丢一整批，也不处理半包状态。

| RawEvent | 处理分支 | 行号 | 语义 |
|---|---|---|---|
| `EV_SYN / SYN_DROPPED` | 置丢弃标志 + reset | 400-403 | 内核缓冲溢出 |
| 丢弃期间的普通事件 | 静默丢弃 | 389-399 | 等待 `SYN_REPORT` |
| `EV_SYN / SYN_REPORT` | 清除丢弃标志 | 390-391 | 恢复处理 |
| 普通事件 | `for_each_mapper...process` | 405-407 | 交 mapper 加工 |

### 2.6 事件规范化与 PolicyFlags 来源

`frameworks/native/services/inputflinger/reader/mapper/KeyboardInputMapper.cpp`

```cpp
// 行 271-282（节选）
void KeyboardInputMapper::processKey(nsecs_t when, nsecs_t readTime, bool down,
        int32_t scanCode, int32_t usageCode) {
    int32_t keyCode, keyMetaState;
    uint32_t policyFlags;
    if (getDeviceContext().mapKey(scanCode, usageCode, mMetaState,
                                  &keyCode, &keyMetaState, &policyFlags)) { // 277-278
        keyCode = AKEYCODE_UNKNOWN;                                    // 279：映射失败回退
        keyMetaState = mMetaState;
        policyFlags = 0;                                               // 281
    }
    ...
// 行 344-357
    if (down && getDeviceContext().isExternal() && !mParameters.doNotWakeByDefault &&
        !isMediaKey(keyCode)) {
        policyFlags |= POLICY_FLAG_WAKE;                               // 346
    }
    if (mParameters.handlesKeyRepeat) policyFlags |= POLICY_FLAG_DISABLE_KEY_REPEAT; // 350
    NotifyKeyArgs args(getContext()->getNextId(), when, readTime, getDeviceId(), mSource,
                       getDisplayId(), policyFlags,
                       down ? AKEY_EVENT_ACTION_DOWN : AKEY_EVENT_ACTION_UP,
                       AKEY_EVENT_FLAG_FROM_SYSTEM, keyCode, scanCode, keyMetaState, downTime); // 353-356
    getListener().notifyKey(&args);                                    // 357
}
```

**逐段讲解**：这是「扫描码 → Android keyCode + policyFlags」的规范化核心。`mapKey` 是 `InputDeviceContext` 的内联函数（InputDevice.h 行 277-281），内部转调 `EventHub::mapKey`（EventHub.cpp 行 985）：先查 KCM（`kcm->mapKey`，行 995，成功时 `*outFlags = 0`，行 996），再查键盘布局 `keyLayoutMap->mapKey(..., outFlags)`（行 1003）——**`POLICY_FLAG_WAKE` 等标志来自 `.kl` 文件**。映射失败（返回非 0）时回退到 `AKEYCODE_UNKNOWN` 且 flags 清零（行 279-281）。行 344-347 对外部键盘的按下事件追加 `POLICY_FLAG_WAKE`，注释 338-343 解释：内部键盘不默认唤醒，防止口袋误触。最后 `NotifyKeyArgs`（行 353-356）把结果打包，`getListener().notifyKey`（行 357）入队。

`frameworks/native/services/inputflinger/InputListener.cpp`

```cpp
// 行 345-353：入队
void QueuedInputListener::notifyKey(const NotifyKeyArgs* args) {
    traceEvent(__func__, args->id);
    mArgsQueue.emplace_back(std::make_unique<NotifyKeyArgs>(*args));    // 347
}
void QueuedInputListener::notifyMotion(const NotifyMotionArgs* args) {
    mArgsQueue.emplace_back(std::make_unique<NotifyMotionArgs>(*args)); // 352
}
// 行 380-385：锁外批量推送
void QueuedInputListener::flush() {
    for (const std::unique_ptr<NotifyArgs>& args : mArgsQueue) {
        args->notify(mInnerListener);                                  // 382
    }
    mArgsQueue.clear();
}
```

**逐段讲解**：mapper 产出的 `NotifyXxxArgs` 被复制进 `mArgsQueue`（行 347/352），不在产出点直接回调。`flush()`（行 380-385）逐个 `args->notify(mInnerListener)`（行 382）推给真正的 listener——本基线是 blocker → classifier → dispatcher。这解决了 2.2 节所述的死锁风险。

**策略边界（Java 回调）**：`POLICY_FLAG_PASS_TO_USER` 不在 reader 里产生，而在 dispatcher 入队前由 `NativeInputManager::interceptKeyBeforeQueueing`（JNI cpp 行 1216-1251）经 JNI 问 Java/WMS 后，`handleInterceptActions`（cpp 行 1288-1297）补上（行 1291）。所以 reader 产出的 policyFlags 是「初级标志」，最终是否交给 App 由策略层决定（04 篇展开）。

```mermaid
sequenceDiagram
    participant M as KeyboardInputMapper
    participant EH as EventHub mapKey
    participant KL as 键盘布局 kl 文件
    participant Q as QueuedInputListener
    participant N as blocker 与 classifier
    participant D as InputDispatcher
    M->>EH: mapKey scanCode 行277
    EH->>KL: keyLayoutMap mapKey outFlags 行1003
    KL-->>EH: keyCode 与 policyFlags
    EH-->>M: 映射结果
    M->>M: 追加 POLICY_FLAG_WAKE 行346
    M->>Q: notifyKey NotifyKeyArgs 行357
    Q->>Q: 入队 行347
    Note over Q,D: loopOnce 锁外 flush 行142
    Q->>N: flush 行382
    N->>D: 规范化事件
```

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 一次触摸事件的完整加工

```mermaid
sequenceDiagram
    participant IR as InputReader 线程
    participant EH as EventHub
    participant PE as processEventsLocked
    participant ID as InputDevice
    participant MM as MultiTouchInputMapper
    participant Q as QueuedInputListener
    participant DS as InputDispatcher

    IR->>EH: getEvents 256 容量 行103
    EH-->>IR: RawEvent 批量
    IR->>PE: processEventsLocked 行110
    PE->>PE: 按 deviceId 组 batch 行151
    PE->>ID: processEventsForDeviceLocked 行161
    ID->>ID: device process 行303
    ID->>MM: for_each_mapper process 行405
    MM->>MM: consumeRawTouches 行1650
    MM->>MM: dispatchTouches 行1713
    MM->>Q: notifyMotion 行350 InputListener
    IR->>Q: flush 行142 锁外
    Q->>DS: notify 行382
```

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. InputReader 是干什么的？它和 EventHub、InputDispatcher 怎么分工？
**常考厂商**：华为 / 小米 / 字节跳动
**考点**：三层职责边界。

**答案**：
1. EventHub 只提供 `RawEvent`（type/code/value 三元组），不管语义。
2. InputReader 把 `RawEvent` 按设备类型交给 mapper，产出 `NotifyKeyArgs`/`NotifyMotionArgs`（KeyboardInputMapper.cpp 行 353-357）。
3. 下游是 `UnwantedInteractionBlocker` → `InputClassifier` → `InputDispatcher`（InputManager.cpp 行 64-66），不是直接到 dispatcher。
4. reader 自己不起独立循环以外的线程，靠 `InputThread` 调 `loopOnce()`（InputReader.cpp 行 67-68）。

**加分项 / 面试官追问**：追问「reader 持锁时为什么不能直接回调 dispatcher？」→ 注释 InputReader.cpp 行 136-141：dispatcher 可能反过来调 reader 的 `getScanCodeState`，持锁会死锁，所以先入队再锁外 flush（行 142）。

### Q2. `loopOnce` 一轮做了什么？
**常考厂商**：字节跳动 / OPPO / 车厂
**考点**：reader 主循环结构。

**答案**：
1. 持锁算 timeout：有配置变更则 0（行 95），否则按 `mNextTimeout`（行 99）。
2. `EventHub::getEvents(timeoutMillis, mEventBuffer, EVENT_BUFFER_SIZE)`（行 103），`EVENT_BUFFER_SIZE = 256`（InputReader.h 行 173）。
3. 持锁 `processEventsLocked`（行 110）、处理超时（行 120）、检测 generation 变化（行 124）。
4. 锁外 `notifyInputDevicesChanged`（行 132）与 `mQueuedListener.flush()`（行 142）。
5. 行 107 `mReaderIsAliveCondition.notify_all()` 供 `InputManager::monitor()` 检查存活。

**加分项 / 面试官追问**：追问「配置变更时 timeout 为什么设 0？」→ 让 EventHub 不要阻塞，立即返回以便 reader 处理新配置（行 92-96）。

### Q3. `processEventsLocked` 怎么分流真实事件与设备事件？
**常考厂商**：所有（高频）
**考点**：`FIRST_SYNTHETIC_EVENT` 阈值与 batch。

**答案**：
1. 判定：`rawEvent->type < EventHubInterface::FIRST_SYNTHETIC_EVENT`（行 149）。
2. 真实事件：按 `deviceId` 组 batch（行 151-157，遇到合成事件或换设备即截断），交 `processEventsForDeviceLocked`（行 161）。
3. 合成事件：`DEVICE_ADDED`/`DEVICE_REMOVED`/`FINISHED_DEVICE_SCAN` 分别走 addDeviceLocked（行 165）/removeDeviceLocked（行 168）/handleConfigurationChangedLocked（行 171）。
4. 阈值常量 `FIRST_SYNTHETIC_EVENT = DEVICE_ADDED = 0x10000000`（EventHub.h 行 232/239）。

**加分项 / 面试官追问**：追问「为什么要 batch？」→ 保证一个 `SYN_REPORT` 周期内的事件一起交给 mapper，维持事件原子性（参看 `InputDevice::process` 的 SYN_DROPPED 恢复，行 400-403）。

### Q4. 一个物理设备有多个 event 节点怎么办？
**常考厂商**：小米 / OPPO / 车厂
**考点**：descriptor 复用机制。

**答案**：
1. `createDeviceLocked`（行 270-287）按 `descriptor` 在 `mDevices` 里查找（行 272-275）。
2. 命中则复用已有 `InputDevice`（行 279），否则新建并 `bumpGenerationLocked()`（行 282-283）。
3. 无论新旧都调 `device->addEventHubDevice(eventHubId)`（行 285），把新节点作为子设备挂上。
4. `InputDevice::addEventHubDevice`（InputDevice.cpp 行 144-231）为每个子设备建 `InputDeviceContext` 并按 classes 挂 mapper。

**加分项 / 面试官追问**：追问「descriptor 从哪来？」→ `EventHub::assignDescriptorLocked`（EventHub.cpp 行 2010），基于总线/厂商/产品/版本/唯一 ID 生成。

### Q5. InputMapper 家族有哪些？怎么决定挂哪个？
**常考厂商**：字节跳动 / 华为 / 小米
**考点**：mapper 装配清单。

**答案**：
1. 依据 `InputDevice::addEventHubDevice`（InputDevice.cpp 行 144-231）里的 `classes.test(...)`：
   - `SWITCH` → `SwitchInputMapper`（行 160）
   - `ROTARY_ENCODER` → `RotaryEncoderInputMapper`（行 165）
   - `VIBRATOR` → `VibratorInputMapper`（行 170）
   - 键盘源非零 → `KeyboardInputMapper`（行 196-197）
   - `CURSOR` → `CursorInputMapper`（行 202）
   - `TOUCH_MT` → `MultiTouchInputMapper`（行 207），否则 `TOUCH` → `SingleTouchInputMapper`（行 209）
   - `JOYSTICK`/`SENSOR`/`EXTERNAL_STYLUS` → 对应 mapper（行 214/219/224）
2. `classes` 来自 EventHub 的 `getDeviceClasses`（行 149），源头是 `EVIOCGBIT` 位掩码（02 篇）。
3. 一个设备可挂多个 mapper，末尾 `bumpGeneration()`（行 230）。

**加分项 / 面试官追问**：追问「TOUCH_MT 和 TOUCH 会同时挂吗？」→ 不会，`else if` 互斥（行 206-210）。

### Q6. `SYN_DROPPED` 是什么？reader 怎么处理？
**常考厂商**：车厂 / 大疆 / 小米
**考点**：内核缓冲溢出恢复。

**答案**：
1. `InputDevice::process`（InputDevice.cpp 行 376-411）遇到 `EV_SYN/SYN_DROPPED`（行 400）说明内核事件缓冲溢出。
2. 置 `mDropUntilNextSync = true`（行 402）并 `reset(when)`（行 403）。
3. 之后的普通事件被静默丢弃（行 389-399），直到遇到 `EV_SYN/SYN_REPORT`（行 390-391）清除标志。
4. 这是一种帧级恢复：宁可丢一整批，也不处理半包状态。

**加分项 / 面试官追问**：追问「为什么按事件逐个处理而不是 mapper 批量？」→ 注释 377-381：摇杆移动与手柄按键由不同 mapper 处理但必须保持接收顺序。

### Q7. `policyFlags` 从哪来？
**常考厂商**：字节跳动 / 华为 / 小米
**考点**：策略标志的产生层级，容易与 Java 策略混淆。

**答案**：
1. `KeyboardInputMapper::processKey`（行 271-282）调 `getDeviceContext().mapKey(..., &policyFlags)`（行 277-278），该函数是 InputDevice.h 行 277-281 的内联包装，转调 `EventHub::mapKey`（EventHub.cpp 行 985）。
2. `EventHub::mapKey` 先查 KCM（行 995，成功则 `*outFlags = 0`，行 996），再查键盘布局 `keyLayoutMap->mapKey(..., outFlags)`（行 1003）——**唤醒等标志来自 `.kl` 文件**。
3. 映射失败时 `policyFlags = 0`（行 281）。
4. 外部键盘按下追加 `POLICY_FLAG_WAKE`（行 344-347）；`handlesKeyRepeat` 追加 `POLICY_FLAG_DISABLE_KEY_REPEAT`（行 349-351）。
5. `POLICY_FLAG_PASS_TO_USER` 不在此处产生，而由 dispatcher 入队前的 JNI 策略回调补上（cpp 行 1291）。

**加分项 / 面试官追问**：追问「为什么内部键盘不默认唤醒？」→ 注释 338-343：防止手机放口袋里误触唤醒。

### Q8. `QueuedInputListener.flush()` 为什么必须在锁外？
**常考厂商**：字节跳动 / OPPO / 腾讯
**考点**：死锁规避。

**答案**：
1. `loopOnce` 在持有 `mLock` 时调 `processEventsLocked`（行 106-110），mapper 产出事件调 `getListener().notifyKey`（KeyboardInputMapper.cpp 行 357）。
2. `QueuedInputListener::notifyKey`（InputListener.cpp 行 345-348）只是 `mArgsQueue.emplace_back`（行 347），不做回调。
3. `loopOnce` 在释放锁后才 `mQueuedListener.flush()`（行 142）。
4. `flush()`（InputListener.cpp 行 380-385）逐个 `args->notify(mInnerListener)`（行 382）。
5. 注释 InputReader.cpp 行 135-141：listener 实际是 dispatcher，它可能回调 reader 的 `getScanCodeState`，持锁会死锁。

**加分项 / 面试官追问**：追问「`mInnerListener` 在本基线是谁？」→ `UnwantedInteractionBlocker`（InputManager.cpp 行 65-66），再往下是 `InputClassifier`、`InputDispatcher`。

### Q9. `mGeneration` 有什么用？
**常考厂商**：小米 / 华为
**考点**：设备列表变更通知。

**答案**：
1. 构造时初始化为 1（InputReader.cpp 行 52）。
2. 设备添加/移除时 `bumpGenerationLocked()`（行 282）或 `InputDevice::bumpGeneration()`（InputDevice.cpp 行 230）。
3. `loopOnce` 记录 `oldGeneration`（行 89），处理完事件后比较（行 124），变化则 `getInputDevicesLocked()`（行 126）并 `mPolicy->notifyInputDevicesChanged`（行 132）。
4. 经 JNI（cpp 行 718）回调 Java IMS，最终通知 WMS 更新设备列表。

**加分项 / 面试官追问**：追问「为什么不让 mapper 直接通知？」→ 设备变化与事件处理在同一把锁内，generation 比较是低成本的一致性检查，避免每次 add/remove 都跨 JNI。

### Q10. 怎么验证 reader 的加工结果？
**常考厂商**：所有（综合）
**考点**：调试入口。

**答案**：
1. `adb shell dumpsys input` 的 `Input Reader State` 段列出每个 `InputDevice`、它的 classes、sources 与 mapper 状态。
2. `adb shell dumpsys input | grep -A20 "Input Reader State"` 只看 reader 段。
3. `adb shell getevent /dev/input/eventX` 看原始 `type/code/value`（对应 02 篇 RawEvent），与 dumpsys 里的 keyCode 对照。
4. `adb logcat -s InputReader` 看 reader 日志（需 DEBUG_RAW_EVENTS 打开，行 158/383）。
5. `adb shell dumpsys input | grep "Generation"` 看设备 generation 是否随插拔变化。

**加分项 / 面试官追问**：追问「dumpsys 里能看到 policyFlags 吗？」→ 主要在 dispatcher 的 `Last ANR state` 与事件描述里；reader 侧只在 debug 日志中输出原始事件。

---

## 5. 新手阅读指引

### 阶段一：鸟瞰（30 分钟）

#### 第 1 步：先认清 reader 的输入与输出
- **读什么**：`InputReader.h` 行 173-174（`EVENT_BUFFER_SIZE = 256`、`mEventBuffer`）；本文 1.4 架构图。
- **为什么读**：先明确「输入是 RawEvent 数组，输出是 NotifyXxxArgs 队列」，再读代码不会迷路。
- **答案要点**：一次最多 256 个 RawEvent；输出经 QueuedInputListener 批量推送；下游依次是 blocker/classifier/dispatcher。
- **自测问题**：reader 直接调 dispatcher 吗？（答：不直接，经 blocker/classifier，InputManager.cpp 行 64-66。）

#### 第 2 步：定位 loopOnce
- **读什么**：`InputReader.cpp` 行 81-143。
- **为什么读**：这是 reader 唯一的主循环，所有其它方法都由它触发。
- **答案要点**：持锁算 timeout（87-100）→ getEvents（103）→ processEventsLocked（110）→ 锁外通知与 flush（132/142）。
- **自测问题**：flush 为什么在锁外？（答：避免 dispatcher 回调 reader 造成死锁，注释 135-141。）

### 阶段二：跟一次事件加工（1 小时）

#### 第 3 步：分流与 batch
- **读什么**：`InputReader.cpp` 行 145-181（processEventsLocked）。
- **为什么读**：这是真实事件与设备事件的唯一分岔口。
- **答案要点**：`FIRST_SYNTHETIC_EVENT` 阈值（149）；同设备 batch（151-157）；三类合成事件处理（165/168/171）。
- **自测问题**：`FINISHED_DEVICE_SCAN` 做什么？（答：`handleConfigurationChangedLocked`，行 171。）

#### 第 4 步：设备装配与 mapper 家族
- **读什么**：`InputReader.cpp` 行 270-287；`InputDevice.cpp` 行 144-231。
- **为什么读**：理解「classes → mapper」的装配清单，这是后续所有按键/触摸语义的来源。
- **答案要点**：descriptor 复用（行 272-279）；`addEventHubDevice`（行 285）；按 classes 挂 mapper（InputDevice.cpp 行 160-224）；`bumpGeneration`（行 230）。
- **自测问题**：多点触摸和单点触摸会同时挂吗？（答：不会，`else if`，行 206-210。）

### 阶段三：细节与边界（1 小时）

#### 第 5 步：规范化与 policyFlags
- **读什么**：`KeyboardInputMapper.cpp` 行 271-282、344-357；`EventHub.cpp` 行 985-1014；`InputListener.cpp` 行 345-353、380-385。
- **为什么读**：这是「扫描码 → keyCode + 标志 → 队列」的完整链路。
- **答案要点**：mapKey 出参 policyFlags（行 277）；`.kl` 文件来源（EventHub.cpp 行 1003）；WAKE 追加（行 346）；notifyKey 入队（行 357）；flush 锁外推送（InputListener.cpp 行 382）。
- **自测问题**：`PASS_TO_USER` 在 reader 里产生吗？（答：不，由 JNI 策略回调补上，cpp 行 1291。）

### 阶段四：动手验证（30 分钟）

```bash
# 1. 看 reader 状态：设备列表、classes、mapper（对应 dump 行2500 之后的 Input Reader State）
adb shell dumpsys input | sed -n '/Input Reader State/,/Input Dispatcher State/p'
# 2. 看原始事件三元组，对照 RawEvent 的 type/code/value
adb shell getevent /dev/input/event0
# 3. 看设备的 kl/kcm 配置（policyFlags 来源，EventHub.cpp 行1003）
adb shell dumpsys input | grep -iE "KeyLayoutFile|KeyCharacterMapFile"
# 4. 看设备 generation 是否随插拔变化
adb shell dumpsys input | grep -i "Generation"
```

**观察重点**：`getevent` 输出的 `type/code/value` 是 mapper 的输入；`dumpsys input` 里的 keyCode 描述是 mapper 的输出。两者对照最能理解「规范化」的含义。

---

## 6. 边界说明

### 深入分析（强耦合的 Native 环节）
- **JNI 策略回调**：`notifyInputDevicesChanged`（行 132）经 JNI cpp 行 718 回调 Java IMS；`POLICY_FLAG_PASS_TO_USER` 由 cpp 行 1291 补上。本文只描述调用点，Java/WMS 如何决策属 05 篇。
- **`InputReaderPolicyInterface`**：配置来自 `mPolicy->getReaderConfiguration`（行 340），实现者是 `NativeInputManager`（JNI cpp 行 252）；实际值来自 Java IMS 的 Settings 观察者（01 篇 Q6）。
- **mapper 内部算法**：触摸坐标校准、手势识别等属各 mapper 文件（TouchInputMapper.cpp 等），本文只给入口，不展开算法。

### 简要说明（弱相关）
- **EventHub 的 fd 管理**：epoll/inotify 见 02 篇；dispatcher 队列与 ANR 见 04 篇。
- **V4L 触摸视频**：`TouchVideoDevice` 相关事件由 EventHub 单独处理（02 篇边界）。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 InputReader"]
    EH["EventHub"]
    ID["InputDevice 与 Mapper"]
    Q["QueuedInputListener"]
    BL["UnwantedInteractionBlocker"]
    NIM["NativeInputManager JNI"]
    IMSJ["Java IMS"]
    DS["InputDispatcher"]
    EH -->|"RawEvent 行103"| SELF
    SELF -->|"classes 决定 mapper 行149"| ID
    ID -->|"NotifyArgs 行357"| Q
    SELF -->|"flush 行142"| Q
    Q --> BL
    BL -->|"经 classifier"| DS
    SELF -->|"getReaderConfiguration 行340"| NIM
    SELF -->|"notifyInputDevicesChanged 行132"| NIM
    NIM --> IMSJ
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件(相对 AOSP 根) | 处理的主要业务 |
|---|---|---|---|
| EventHub | `getEvents` 提供 RawEvent | `frameworks/native/services/inputflinger/reader/EventHub.cpp` | 设备节点、epoll、原始事件 |
| InputDevice / Mapper | 按 classes 装配，接收逐事件 process | `frameworks/native/services/inputflinger/reader/InputDevice.cpp` | 按键映射、触摸坐标、语义化 |
| QueuedInputListener | 入队与锁外 flush | `frameworks/native/services/inputflinger/InputListener.cpp` | 死锁规避与批量推送 |
| NativeInputManager | 配置查询与设备通知的 JNI 边界 | `frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp` | 策略回调、Java 配置 |
| UnwantedInteractionBlocker / InputClassifier | 下游 listener | `frameworks/native/services/inputflinger/InputManager.cpp` | 误触抑制、手势分类 |

### 7.3 逐模块业务说明

**1. EventHub —— 上游数据源。** reader 在 `loopOnce`（行 103）主动拉 `RawEvent`。**业务边界**：EventHub 不解释语义；reader 不碰 fd 与驱动。

**2. InputDevice 与 Mapper —— 语义转换执行者。** `addEventHubDevice`（InputDevice.cpp 行 144-231）按 classes 挂 mapper；`process`（行 376-411）逐事件分发。**业务边界**：reader 负责调度与 batch，mapper 负责具体设备的坐标/按键语义；reader 不关心某个 keyCode 怎么算出来。

**3. QueuedInputListener —— 死锁隔离层。** 入队在 mapper 调用点（InputListener.cpp 行 347），推送在 reader 锁外（InputReader.cpp 行 142）。**业务边界**：只做缓冲与转发，不做任何事件转换。

**4. NativeInputManager —— 策略边界。** reader 构造与配置刷新时 `mPolicy->getReaderConfiguration`（行 340），设备变化时 `notifyInputDevicesChanged`（行 132）。**业务边界**：配置值来自 Java IMS/Settings；reader 只消费，不读 Settings。

**5. UnwantedInteractionBlocker / InputClassifier —— 下游过滤。** 本基线 reader 的 listener 是 blocker（InputManager.cpp 行 65-66）。**业务边界**：误触抑制与手势分类在 reader 之外完成，reader 产出的是已规范化但未过滤的事件。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点
1. **「reader 直接把事件给 dispatcher」——本基线不成立。** 中间有 blocker 与 classifier（InputManager.cpp 行 64-66）。
2. **「`PASS_TO_USER` 由 mapper 设置」——错。** 由 dispatcher 入队前的 JNI 策略回调补上（cpp 行 1291）。
3. **「触摸和按键走同一个 mapper」——错。** 按 classes 挂不同 mapper（InputDevice.cpp 行 160-224）。
4. **`SYN_DROPPED` 不是错误事件，而是恢复信号**：丢到下一个 `SYN_REPORT`（InputDevice.cpp 行 390-403）。
5. **`mGeneration` 不是设备 ID**：它是设备列表版本号（InputReader.cpp 行 52）。

### 8.2 调试命令
```bash
adb shell dumpsys input | sed -n '/Input Reader State/,/Input Dispatcher State/p'
adb shell getevent /dev/input/event0
adb shell dumpsys input | grep -iE "KeyLayoutFile|KeyCharacterMapFile"
adb shell dumpsys input | grep -i "Generation"
```

### 8.3 版本差异（本基线现状）
- 下游多两级 blocker/classifier（InputManager.cpp 行 64-65），`InputReader` 的 listener 不再是 dispatcher。
- `RawEvent` 有 `readTime` 字段（EventHub.h 行 59），老博客里常见六字段版本需更新。
- mapper 家族新增 `RotaryEncoderInputMapper`、`ExternalStylusInputMapper`（InputDevice.cpp 行 165/224）。

### 8.4 面试陷阱
- 问「事件怎么从驱动到 App」→ reader 这一环必须答出 batch + mapper + 锁外 flush，只说「reader 读事件」会被追问。
- 问「policyFlags 来源」→ 要分清 `.kl` 文件（EventHub.cpp 行 1003）与 Java 策略（cpp 行 1291）两个层级。
- 问「为什么 flush 在锁外」→ 死锁规避（InputReader.cpp 行 135-141）。

### 8.5 与其它专题衔接
- EventHub 与 RawEvent 来源：`ims/02_eventhub`；dispatcher 队列与 ANR：`ims/04_input_dispatcher`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | `RawEvent` 的 `type/code/value` 三元组、队列与缓冲的基本概念、锁与死锁的基本直觉 | 不看本文能说出「原始事件和语义事件不是一回事」 | 答不出先补 02 篇 `RawEvent` 契约（`EventHub.h` 行 52-64） |
| 最近发展区（借力可学会） | `loopOnce` 主循环、真实/合成事件分流与 batch、descriptor 复用与 mapper 装配、`InputDevice::process` 逐事件与 `SYN_DROPPED` 恢复、policyFlags 两层来源、`QueuedInputListener` 锁外 flush | 借助 2.1-2.6 的代码锚点，能复述「RawEvent → mapper → NotifyArgs → flush」的加工链 | 先看 2.2/2.3/2.4 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | 各 mapper 内部算法（触摸坐标校准、手势）、`.kl`/`.kcm` 解析细节、Java/WMS 策略如何判定 `PASS_TO_USER` | 知道它们属于 mapper 实现、EventHub 或 04 篇边界即可 | 读第 6 章边界说明；后续看 `ims/04_input_dispatcher` |

**先行组织者（读前 30 秒）**：把 InputReader 想成「翻译车间」——EventHub 送来一堆原文（原始码），车间按设备类型分给对应的翻译（mapper）；键盘翻译把扫描码译成 keyCode 并贴好「是否唤醒」便签（policyFlags），触摸翻译把坐标译成触摸事件；译好的稿件先放进收件盘（`QueuedInputListener`），等车间放下锁后再统一送出（`flush`）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `InputReader.cpp` 行 103 / 110 / 142：`loopOnce` 的 `getEvents` → `processEventsLocked` → 锁外 `flush()`。
2. `InputReader.cpp` 行 272-285：`createDeviceLocked` 按 descriptor 复用（272-275/279），再 `addEventHubDevice` 挂 mapper（285）。
3. `InputDevice.cpp` 行 376-411 与 `KeyboardInputMapper.cpp` 行 353-357：逐事件 `mapper.process`（405-407）、`NotifyKeyArgs` 入队（357）。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 mapper、descriptor、policyFlags 这些词，把「原始码怎么变成 App 能懂的事件」讲明白。

**我的 30 秒人话版**：
> 门卫（EventHub）送来的纸条只写了「几号、什么码、值多少」（原始三元组），机器看不懂。翻译车间（InputReader）先看纸条来自哪种设备，分给对应的翻译：键盘翻译查字典把码翻成「字母 A / 电源键」，还在纸条边上贴便签「这个键要不要点亮屏幕」；触摸翻译把坐标整理成点击事件。车间干活时锁着门，所以先把译好的稿件放进收件盘，下班开门时再一次性送出去（`flush`）。设备插拔的通知也混在纸条里，车间顺手把名单更新。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么翻译完不立刻送出去 | `InputReader.cpp` 行 135-141 注释 + 行 142 `mQueuedListener.flush()`；`InputListener.cpp` 行 345-353 入队 | 车间持锁时下游可能反过来查询状态，持锁回调会死锁，所以先入队、锁外再推 |
| 同一物理设备的多个节点怎么算一个 | `InputReader.cpp` 行 272-275 按 descriptor 查找、行 279 复用、行 285 `addEventHubDevice` | 多个 event 节点可以挂到同一个逻辑 `InputDevice` 下（Q4） |
| `SYN_DROPPED` 是什么 | `InputDevice.cpp` 行 400-403 置 `mDropUntilNextSync` 并 `reset`，行 389-391 等下一个 `SYN_REPORT` | 它不是错误事件，而是内核缓冲溢出的恢复信号：丢到下一个同步点再继续 |
| 「是否交给 App」是谁决定的 | `InputReader.cpp` 里不产生；cpp 行 1291 `handleInterceptActions` 补 `POLICY_FLAG_PASS_TO_USER` | 车间的 policyFlags 只是初级标志，最终放行由 dispatcher 入队前的 Java 策略回调决定 |

**本轮过关标准**：合上文档，能用「多种设备 → 不同翻译 → 收件盘 → 锁外送出」讲清加工链路，并说出「为什么不直接回调 dispatcher」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么不能把一批原始事件整体交给每个 mapper 批量处理？
   - **答**：注释点明 mapper 可能有必须按接收顺序交错的副作用（如摇杆移动与手柄按键由不同 mapper 处理），所以逐个 `RawEvent` 遍历，对每个事件调用该子设备的所有 mapper。
   - **源码证据**：`InputDevice.cpp` 行 377-381 注释、行 405-407 `for_each_mapper_in_subdevice` 逐事件调用（Q6）。
2. **追问**：为什么要按 `deviceId` 把连续真实事件组成 batch？遇到合成事件怎么办？
   - **答**：把同一设备、同为非合成事件的连续事件一次性交给 mapper，保证一次同步周期内事件的原子性；遇到合成事件或换设备立即截断。
   - **源码证据**：`InputReader.cpp` 行 149 阈值判断、行 151-157 batch 截断条件、行 161 调用（Q3）。
3. **追问**：设备增删怎么通知 Java 层？为什么不每次 add/remove 都跨 JNI？
   - **答**：用 `mGeneration` 做设备列表版本号；设备变化时 bump，`loopOnce` 比较 generation 变化后取设备列表并在锁外通知 policy。
   - **源码证据**：`InputReader.cpp` 行 52 初始化、行 89 记录旧值、行 124-126 比较、行 132 锁外 `notifyInputDevicesChanged`；JNI cpp 行 718（Q9）。
4. **追问**：`policyFlags` 到底从哪来？
   - **答**：初级标志来自 `mapKey` 查键盘布局 `.kl` 文件；键盘 mapper 再追加 `POLICY_FLAG_WAKE` 或 `POLICY_FLAG_DISABLE_KEY_REPEAT`；`PASS_TO_USER` 由 JNI 策略回调补上。
   - **源码证据**：`KeyboardInputMapper.cpp` 行 277-278 / 279-281；`EventHub.cpp` 行 985 / 995 / 1003；行 346 / 350；cpp 行 1291（Q7）。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「reader 直接把事件给 dispatcher」→ 本基线不成立。中间还有 `UnwantedInteractionBlocker` 与 `InputClassifier`（`InputManager.cpp` 行 64-66；8.1 节）。
- **反例 2**：「`PASS_TO_USER` 由 mapper 设置」→ 错。它在 dispatcher 入队前由 JNI 策略回调补上（cpp 行 1291；8.1 节）。
- **反例 3**：「`mGeneration` 是设备 ID」→ 错。它是设备列表版本号（`InputReader.cpp` 行 52；Q9）。
- **反例 4**：「多点触摸与单点触摸会同时挂」→ 不会，按 classes 选择是 `else if` 互斥（`InputDevice.cpp` 行 206-210；Q5）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `loopOnce` 的持锁算 timeout → `getEvents` → `processEventsLocked` → 锁外 `flush` 四步与行号 → 回看 2.2、Q2、Q8。
2. 说不出 descriptor 复用与 mapper 由 `classes` 决定的装配逻辑 → 回看 2.4、Q4、Q5。
3. 把 policyFlags 全归给 `.kl` 文件或全归给 Java 策略，分不清两层 → 回看 2.6、Q7。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一「按类型路由 + 规范化 + 缓冲 + 锁外投递」框架迁移到新增设备类型的扩展场景。

**三句话压缩版**：
1. **是什么**：InputReader 是把 `RawEvent` 经 `InputMapper` 规范化为 `NotifyKeyArgs`/`NotifyMotionArgs` 的加工车间，向下游（本基线是 blocker/classifier/dispatcher）交付。
2. **怎么走**：`loopOnce` 行 81-143：持锁算 timeout（87-99）→ `getEvents`（103）→ `processEventsLocked`（110，真实/合成分流 149）→ `InputDevice::process`（405-407）→ mapper 产出 `NotifyKeyArgs` 入队（`InputListener.cpp` 行 347）→ 锁外 `flush`（行 142/382）。
3. **为什么/边界**：batch 保原子性、锁外 flush 防死锁、mapper 按 `classes` 装配；`PASS_TO_USER` 留给策略层，mapper 内部算法与 EventHub 的 fd 管理在边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左侧画 `EventHub` → 中间画 `InputReader::loopOnce`，按顺序标 `timeout 87-99`、`getEvents 103`、`processEventsLocked 110`、`flush 142`（画在锁框外）→ 在 `processEventsLocked` 处画两条分支：真实事件（149）→ `InputDevice::process 405` → 各 mapper（`KeyboardInputMapper` 277 查 `.kl`、346 追加 WAKE、357 入队）；合成事件（165/168/171）→ `addDeviceLocked` / `removeDeviceLocked` / `handleConfigurationChangedLocked` → 右侧画 `QueuedInputListener`（347）→ `flush 382` → `blocker → classifier → dispatcher`。

**迁移题（换场景仍用同一框架）**：
- 问题：如果要新增一种输入设备类型（例如旋钮），需要改哪几层？
- 参考思路：同——先让 EventHub 通过 `EVIOCGBIT` 位掩码给出 `classes`（02 篇 2.5），再在 `InputDevice::addEventHubDevice` 的 classes 分支里挂对应 mapper（如已有 `RotaryEncoderInputMapper`，行 165 附近），由 mapper 产出 `NotifyXxxArgs` 走同一条入队/flush 链；不同——具体语义换算在 mapper 内部，不需要改 `loopOnce` 主循环。
- **参考思路的正确性提示**：新增设备类别以 `InputDevice.cpp` 行 144-231 与 EventHub classes 判定为准，具体行号需按实际分支核对。

**最终通关自测（3 题，全部能答才算学会）**：
1. 默写 `loopOnce` 与 `processEventsLocked` 的关键行号，并说明哪一步必须在锁外。
2. 解释 descriptor 复用（行 272-285）与 `SYN_DROPPED` 恢复（行 400-403）各自解决什么问题。
3. 区分 `.kl` 文件 policyFlags 与 JNI `PASS_TO_USER` 两层来源，各举一行证据。

**回到原文补课路径**：
- 主循环与分流：回看 2.1-2.3、Q2、Q3、Q8。
- 设备装配与 mapper：回看 2.4、2.5、Q4、Q5、Q6。
- 规范化与回执上游：回看 2.6、Q7；下游 dispatcher 见 `ims/04_input_dispatcher`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
