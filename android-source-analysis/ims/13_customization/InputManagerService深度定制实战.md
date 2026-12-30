# InputManagerService 深度定制实战 Top 10（功能 13）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录（Android 13 / TP1A，含 MTK 定制）
> 核心文件（首次出现给出绝对路径）：
> - `源码根目录\frameworks\native\services\inputflinger\InputManager.cpp`（管线装配行 60-67、启停行 73-89）
> - `源码根目录\frameworks\native\services\inputflinger\reader\InputReader.cpp`（线程行 63-70、循环行 81-143）
> - `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp`（线程行 612-619、PerfBoost 行 572-584 与 1060-1075、ANR 行 5849-5894）
> - `源码根目录\frameworks\native\services\inputflinger\reader\EventHub.cpp`（getEvents 行 1533、epoll_wait 行 1760）
> - `源码根目录\frameworks\native\services\inputflinger\UnwantedInteractionBlocker.cpp`（触摸过滤行 328-354）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\input\InputManagerService.java`（start 行 475、注入行 869、策略回调行 2986-3018）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputManagerCallback.java`（类声明行 45、ANR 回调行 97-106）
> - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\AnrController.java`（类声明行 48、归属翻译行 63-78）
> - `源码根目录\frameworks\base\core\java\android\view\KeyCharacterMap.java`（字符映射行 385）
> - `源码根目录\frameworks\native\libs\input\android\os\IInputConstants.aidl`（超时基准行 26）
> - `源码根目录\frameworks\base\core\jni\android_view_InputChannel.cpp`（通道 JNI 行 143-170）
>
> 一句话摘要：IMS 定制 = 在「采集 / 加工 / 策略 / 分发 / 焦点 / ANR / 通道 / 时延 / 热插拔 / 安全」十个职责面上找到最小 hook 点，注入产品策略，并用属性开关保证可回退。机制基础见本系列 01-10 专题；案例配套 demo 路径按规范给出。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

IMS（InputManagerService）是 Android 输入体系的**Java 门面 + Native 执行管线**。所谓「IMS 深度定制」，不是重写输入系统，而是在既有决策链上**改判定条件、插入过滤阶段、调整时序或替换回调实现**。

定制需求通常来自四类场景：

1. **全局管控**：输入事件审计、注入通道、按键重映射——作用于所有 App，App 自己拿不到系统事件；
2. **车机 / 大屏**：外接设备热插拔、手套模式、焦点强控、多屏输入；
3. **体验优化**：防误触、 palm rejection、输入延迟优化、触摸灵敏度；
4. **稳定性与合规**：输入 ANR 定制、不可信触摸拦截、车载输入安全。

与 WMS 定制（改窗口属性与时序）不同，IMS 定制主战场是**事件流**：事件从 `/dev/input` 进来，经 `EventHub` → `InputReader` → `UnwantedInteractionBlocker` → `InputClassifier` → `InputDispatcher` → `InputChannel` → App。链路中每一段都有明确的单一职责，定制点的选择本质是「在哪一段改代价最小、边界最清楚」。

### 1.2 为什么（Why）

1. **为什么必须改系统层**：全局按键审计与拦截要靠 `InputManagerService.filterInputEvent`（行 2986-2999）或 Native policy，App 侧 `OnTouchListener` 既拿不到系统按键，也无法作用于其它应用。
2. **为什么管线里多了两个阶段**：本基线 `InputManager.cpp` 行 58 明确写出 `InputReader -> UnwantedInteractionBlocker -> InputClassifier -> InputDispatcher`；行 64-65 创建 `InputClassifier` 与 `UnwantedInteractionBlocker`。防误触要改 blocker（行 342-354），不要硬塞进 reader。
3. **为什么旧线程类已不存在**：`InputReaderThread` / `InputDispatcherThread` 在本基线已无实现，只在 `InputManager.h` 行 42 留下一个前向声明；实际是通用 `InputThread` + lambda：`InputReader.cpp` 行 67-68、`InputDispatcher.cpp` 行 616-617。网上流传的「继承 InputReaderThread 改 threadLoop」方案在本基线不适用。
4. **为什么策略要分两层**：高频判定放 Native（`NativeInputManager::interceptKeyBeforeQueueing`，`com_android_server_input_InputManagerService.cpp` 行 1216），需要 WMS/Settings 上下文的判定走 Java 回调（`InputManagerService.java` 行 3003-3018 → `PhoneWindowManager.java` 行 3659）。跨层回调发生在 `dispatchOnceInnerLocked`（行 746）的关键路径上，超过 50ms 会告警（行 101）。
5. **为什么 ANR 判定不在 AMS**：`InputDispatcher` 同时掌握 `waitQueue`、`deliveryTime` 与焦点状态；`onAnrLocked`（行 5849-5882）先复查 `waitQueue` 是否已恢复，再经 policy 回调。`AnrController.java` 行 43-46 的类注释明确它只做 token → 进程的翻译，最终落到 `AMS.inputDispatchingTimedOut`（`ActivityManagerService.java` 行 18003）。
6. **为什么必须带开关**：输入是用户最高频的交互路径，一次误判就是「全局点不动」。所有定制都应带 `persist.sys.demo.xxx` 类属性开关，且默认关闭。
7. **为什么 JNI 文件名不能想当然**：本基线 InputChannel 的 JNI 是 `frameworks/base/core/jni/android_view_InputChannel.cpp`，不是旧资料里的 `com_android_server_input_InputChannel.cpp`；`KeyCharacterMap.java` 在 `core/java/android/view/` 下，也不在 `android/hardware/input/`。

### 1.3 怎么做（How）

一句话：**需求归类 → 找到事件流上的决策点或时序点 → 最小改动 + 属性开关 → `dumpsys input` / `logcat` 回归 → 多设备与横竖屏验证**。详细 hook 点在第 2 章，落地流程在第 3 章，十个案例在第 4 章。

### 1.4 定制切入点地图

```mermaid
graph TD
    REQ["IMS 定制需求"]
    REQ --> A["采集面"]
    REQ --> B["加工面"]
    REQ --> C["策略面"]
    REQ --> D["分发面"]
    REQ --> E["焦点面"]
    REQ --> F["ANR 面"]
    REQ --> G["通道面"]
    REQ --> H["时页面"]
    REQ --> I["热插拔面"]
    REQ --> J["安全面"]
    A --> A1["EventHub getEvents 与 epoll_wait"]
    B --> B1["InputReader processEventsLocked 与 TouchInputMapper"]
    C --> C1["interceptKeyBeforeQueueing 与 KeyCharacterMap"]
    D --> D1["InputDispatcher enqueueInboundEventLocked"]
    E --> E1["InputMonitor setInputFocusLw 与 FocusResolver"]
    F --> F1["onAnrLocked 与 AnrController"]
    G --> G1["InputChannel JNI 与 InputTransport"]
    H --> H1["PerfBoost 与 shouldPruneInboundQueueLocked"]
    I --> I1["openDeviceLocked 与 deliverInputDevicesChanged"]
    J --> J1["BlockUntrustedTouchesMode 与遮挡透明度"]
```

**知识点评述**：拿到需求先问「它落在事件流的哪一段」。**加工面、策略面、分发面是最高频的三块**；热插拔和 ANR 是车机项目的主战场。记住一条边界：reader 负责「把硬件信号变成规范事件」，dispatcher 负责「把事件交给正确的窗口并等 ACK」，不要把窗口决策塞进 reader。

---

## 2. 核心代码剖析：十个职责面的 hook 点

### 2.0 hook 点总表（行号均已亲自核实）

| # | hook 点 | 文件与行号 | 可改内容 |
|---|---|---|---|
| 1 | 管线装配 | `frameworks/native/services/inputflinger/InputManager.cpp` 行 58-67 | 插入自定义过滤阶段、替换 blocker 或 classifier |
| 2 | 通用输入线程 | `InputReader.cpp` 行 63-70、`InputDispatcher.cpp` 行 612-619 | 改线程名、唤醒回调与线程优先级 |
| 3 | 原始事件读取 | `frameworks/native/services/inputflinger/reader/EventHub.cpp` 行 1533-1580、1760 | 设备事件批量读取、epoll 超时策略 |
| 4 | 设备接入与移除 | `EventHub.cpp` 行 1932、2400；`InputReader.cpp` 行 183-192、227 | 热插拔白名单、外接设备策略 |
| 5 | reader 事件分流 | `InputReader.cpp` 行 145-181 | 合成事件与设备事件的分类处理 |
| 6 | 触摸参数校准 | `frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp` 行 418-470、737-747 | 手套模式、压力阈值、方向映射 |
| 7 | 非预期交互拦截 | `frameworks/native/services/inputflinger/UnwantedInteractionBlocker.cpp` 行 328-354、600 | 防误触、手掌抑制、手写笔优先 |
| 8 | 入队前策略拦截 | `frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp` 行 1216-1252 | 全局按键过滤、唤醒策略 |
| 9 | Java 策略回调 | `InputManagerService.java` 行 2986-3018；`PhoneWindowManager.java` 行 2734、3659 | 按键重映射、自定义按键、事件审计 |
| 10 | 事件注入 | `InputManagerService.java` 行 869-895；`InputDispatcher.cpp` 行 4215-4239 | 自动化注入通道、权限与同步模式 |
| 11 | 焦点策略 | `frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java` 行 324-329、358-379；`WindowManagerService.java` 行 6144-6148 | 默认焦点、强制焦点、焦点同步 |
| 12 | 输入 ANR | `InputDispatcher.cpp` 行 5849-5894；`AnrController.java` 行 63-78；`ActivityManagerService.java` 行 18023-18024 | 延迟 ANR、可延后分支、信息增强 |
| 13 | 分发模式开关 | `InputDispatcher.cpp` 行 4949-4965；`InputManagerService.java` 行 1759-1760 | 全局冻结 / 禁用分发 |
| 14 | 触摸安全 | `InputDispatcher.cpp` 行 5059-5071、2821-2825 | 不可信触摸拦截、遮挡透明度阈值 |
| 15 | 时延与丢弃 | `InputDispatcher.cpp` 行 572-584、1060-1075、941-949；`LatencyTracker.cpp` 行 68-85 | PerfBoost、陈旧事件裁剪、时延统计 |

> 说明：表中相对路径均相对 AOSP 源码根目录；首次出现的完整绝对路径见文首核心文件清单。行号随厂商分支漂移时按方法名检索对齐。本基线 `InputConstants` 常量的准确名称是 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS`（`IInputConstants.aidl` 行 26），值为 5000，并非名为 `INPUT_DISPATCHING_TIMEOUT_MILLIS` 的常量。

### 2.1 管线装配：从两条线程到四段过滤

```cpp
// frameworks/native/services/inputflinger/InputManager.cpp 行 56-67
/**
 * The event flow is via the "InputListener" interface, as follows:
 * InputReader -> UnwantedInteractionBlocker -> InputClassifier -> InputDispatcher
 */
InputManager::InputManager(
        const sp<InputReaderPolicyInterface>& readerPolicy,
        const sp<InputDispatcherPolicyInterface>& dispatcherPolicy) {
    mDispatcher = createInputDispatcher(dispatcherPolicy);       // 行 63：先建分发器
    mClassifier = std::make_unique<InputClassifier>(*mDispatcher); // 行 64
    mBlocker = std::make_unique<UnwantedInteractionBlocker>(*mClassifier); // 行 65
    mReader = createInputReader(readerPolicy, *mBlocker);        // 行 66：reader 指向 blocker
}
```

**描述**：构造顺序决定了事件流方向——reader 产出后先经过 blocker 做非预期交互过滤（手掌、手写笔优先），再经 classifier 做手势分类，最后到 dispatcher。启动顺序相反：`InputManager::start`（行 73-89）先启 dispatcher（行 74）再启 reader（行 80），reader 启动失败会回滚停掉 dispatcher（行 84）。两条线程都不是旧资料里的专用线程类：`InputReader.cpp` 行 67-68 用 `InputThread("InputReader", [this]{ loopOnce(); }, ...)`，`InputDispatcher.cpp` 行 616-617 用 `InputThread("InputDispatcher", [this]{ dispatchOnce(); }, ...)`。**前一步是 SystemServer 调 IMS.start（`InputManagerService.java` 行 475），后一步是 reader 的 `loopOnce`（`InputReader.cpp` 行 81）。**

```mermaid
graph LR
    DEV["内核 /dev/input"] --> EH["EventHub getEvents"]
    EH --> IR["InputReader loopOnce"]
    IR --> BLK["UnwantedInteractionBlocker"]
    BLK --> CLS["InputClassifier"]
    CLS --> ID["InputDispatcher 入队"]
    ID --> CH["InputChannel"]
    CH --> APP["应用主线程"]
```

### 2.2 采集面：EventHub 与设备热插拔

```cpp
// frameworks/native/services/inputflinger/reader/EventHub.cpp 行 1533-1568
size_t EventHub::getEvents(int timeoutMillis, RawEvent* buffer, size_t bufferSize) {
    ALOG_ASSERT(bufferSize >= 1);
    std::scoped_lock _l(mLock);
    struct input_event readBuffer[bufferSize];
    RawEvent* event = buffer;
    size_t capacity = bufferSize;
    bool awoken = false;
    for (;;) {
        nsecs_t now = systemTime(SYSTEM_TIME_MONOTONIC);
        if (mNeedToReopenDevices) {                    // 行 1547：配置变更触发重开
            mNeedToReopenDevices = false;
            closeAllDevicesLocked();
            mNeedToScanDevices = true;
            break;
        }
        for (auto it = mClosingDevices.begin(); it != mClosingDevices.end();) {
            std::unique_ptr<Device> device = std::move(*it);
            event->when = now;
            event->deviceId = (device->id == mBuiltInKeyboardId)
                    ? ReservedInputDeviceId::BUILT_IN_KEYBOARD_ID : device->id;
            event->type = DEVICE_REMOVED;              // 行 1565：拔除合成事件
            event += 1;
```

**描述**：`getEvents` 同时处理三类输入——设备插拔的合成事件（`DEVICE_ADDED` 行 1586 / `DEVICE_REMOVED` 行 1565）、真实驱动事件（行 1622 起的 `mPendingEventIndex` 循环）、以及唤醒与超时（行 1760 `epoll_wait(mEpollFd, mPendingEventItems, EPOLL_MAX_EVENTS, timeoutMillis)`）。设备打开在 `openDeviceLocked`（行 1932），关闭在 `closeDeviceLocked`（行 2400）。`InputReader` 侧由 `processEventsLocked`（行 145-181）按事件类型分流：`DEVICE_ADDED` → `addDeviceLocked`（行 183-192），`DEVICE_REMOVED` → `removeDeviceLocked`（行 227），原始事件 → `processEventsForDeviceLocked`（行 289）。**前一步是内核 uevent / epoll 唤醒，后一步是 `mQueuedListener.flush()`（行 142）把事件送给 blocker。**

| 热插拔 hook | 位置 | 可改内容 |
|---|---|---|
| `openDeviceLocked` | `EventHub.cpp` 行 1932 | 外接设备准入、vid/pid 白名单 |
| `closeDeviceLocked` | `EventHub.cpp` 行 2400 | 拔除时延、残留事件处理 |
| `addDeviceLocked` | `InputReader.cpp` 行 183-192 | 跳过指定设备、强制 `.idc` 配置 |
| `deliverInputDevicesChanged` | `InputManagerService.java` 行 1036-1077 | Java 层设备变化通知与键盘布局检查 |

### 2.3 加工面：触摸过滤与手套模式落点

```cpp
// frameworks/native/services/inputflinger/UnwantedInteractionBlocker.cpp 行 328-354
void UnwantedInteractionBlocker::notifyMotion(const NotifyMotionArgs* args) {
    { // acquire lock
        std::scoped_lock lock(mLock);
        const std::vector<NotifyMotionArgs> processedArgs =
                mPreferStylusOverTouchBlocker.processMotion(*args); // 行 332：手写笔优先
        for (const NotifyMotionArgs& loopArgs : processedArgs) {
            notifyMotionLocked(&loopArgs);
        }
    } // release lock
    mQueuedListener.flush();                            // 行 339：锁外投递
}

void UnwantedInteractionBlocker::notifyMotionLocked(const NotifyMotionArgs* args) {
    auto it = mPalmRejectors.find(args->deviceId);
    const bool sendToPalmRejector = it != mPalmRejectors.end()
            && isFromTouchscreen(args->source);          // 行 344：仅触摸屏
    if (!sendToPalmRejector) {
        mQueuedListener.notifyMotion(args);              // 行 346：直通
        return;
    }
    std::vector<NotifyMotionArgs> processedArgs = it->second.processMotion(*args); // 行 350
    for (const NotifyMotionArgs& loopArgs : processedArgs) {
        mQueuedListener.notifyMotion(&loopArgs);
    }
}
```

**描述**：这是本基线做「触摸过滤 / 防误触」的正确位置。`mPalmRejectors` 在 `notifyInputDevicesChanged`（行 393-424）按设备信息创建，是否启用由构造参数 `mEnablePalmRejection`（行 396-399）决定，具体实现是 `PalmRejector::processMotion`（行 600）。若要扩展成产品级过滤（例如戴手套时提高接触面积阈值），有两个真实落点：① `TouchInputMapper::configureParameters`（行 418-470）读取 `.idc` 的 `touch.gestureMode` / `touch.deviceType` / `touch.wake`；② 压力缩放 `mPressureScale`（行 737-747），其来源是 `touch.pressure.scale`（行 1236）。**边界说明：本基线源码中没有 `glove` 字样，手套模式不是现成开关，必须自建属性 + 阈值逻辑。**

```mermaid
flowchart TD
    M["NotifyMotionArgs 进入 blocker"] --> S["手写笔优先过滤"]
    S --> J["是否触摸屏且有 PalmRejector"]
    J -->|否| P["直通 classifier"]
    J -->|是| R["PalmRejector processMotion"]
    R --> O["输出剔除误触后的事件流"]
    O --> P
```

### 2.4 策略面：按键拦截与按键重映射

```cpp
// frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp 行 1216-1246
void NativeInputManager::interceptKeyBeforeQueueing(const KeyEvent* keyEvent,
        uint32_t& policyFlags) {
    ATRACE_CALL();
    bool interactive = mInteractive.load();
    if (interactive) {
        policyFlags |= POLICY_FLAG_INTERACTIVE;          // 行 1225
    }
    if ((policyFlags & POLICY_FLAG_TRUSTED)) {           // 行 1227：只拦可信事件
        nsecs_t when = keyEvent->getEventTime();
        JNIEnv* env = jniEnv();
        jobject keyEventObj = android_view_KeyEvent_fromNative(env, keyEvent);
        jint wmActions;
        if (keyEventObj) {
            wmActions = env->CallIntMethod(mServiceObj,
                    gServiceClassInfo.interceptKeyBeforeQueueing,
                    keyEventObj, policyFlags);            // 行 1233-1235：回调 Java
            if (checkAndClearExceptionFromCallback(env, "interceptKeyBeforeQueueing")) {
                wmActions = 0;
            }
            android_view_KeyEvent_recycle(env, keyEventObj);
            env->DeleteLocalRef(keyEventObj);
        }
        handleInterceptActions(wmActions, when, /*byref*/ policyFlags); // 行 1246
```

**描述**：入队前拦截是全局按键策略的第一道门。`policyFlags |= POLICY_FLAG_TRUSTED` 才回调 Java（`InputManagerService.java` 行 3003-3004 → `mWindowManagerCallbacks`），最终由 `PhoneWindowManager.interceptKeyBeforeQueueing`（行 3659）决定是否 `PASS_TO_USER`。分发前还有第二道门：`doInterceptKeyBeforeDispatchingCommand`（`InputDispatcher.cpp` 行 5924-5945）在**释放锁后**调用 policy（行 5929-5932），返回负值 SKIP、0 CONTINUE、正值 TRY_AGAIN_LATER。按键字符映射则是另一条链：`KeyCharacterMap.get(keyCode, metaState)`（`frameworks/base/core/java/android/view/KeyCharacterMap.java` 行 385）和 `getDisplayLabel`（行 494）。**注意本基线 `KeyCharacterMap.java` 在 `core/java/android/view/`，不在 `android/hardware/input/`。**

| 定制目标 | hook 点 | 说明 |
|---|---|---|
| 全局按键拦截 | `NativeInputManager::interceptKeyBeforeQueueing` 行 1216 | Native 侧，高频、低成本 |
| 系统键重映射 | `PhoneWindowManager.interceptKeyBeforeQueueing` 行 3659 | Java 侧，可用 WMS 状态 |
| 分发前延迟 | `InputDispatcher.cpp` 行 5924-5945 | 返回正负值控制 SKIP 或重试 |
| 字符映射 | `KeyCharacterMap.java` 行 385、494 | `.kcm` 文件在 native 侧解析 |

### 2.5 分发面：入队、目标选择与事件注入

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 4215-4239
InputEventInjectionResult InputDispatcher::injectInputEvent(const InputEvent* event,
                                                            std::optional<int32_t> targetUid,
                                                            InputEventInjectionSync syncMode,
                                                            std::chrono::milliseconds timeout,
                                                            uint32_t policyFlags) {
    nsecs_t endTime = now() + std::chrono::duration_cast<std::chrono::nanoseconds>(timeout).count();
    policyFlags |= POLICY_FLAG_INJECTED | POLICY_FLAG_TRUSTED;   // 行 4228：注入也是可信
    // For all injected events, set device id = VIRTUAL_KEYBOARD_ID...
    int32_t resolvedDeviceId = VIRTUAL_KEYBOARD_ID;              // 行 4236
    if (policyFlags & POLICY_FLAG_FILTERED) {
        resolvedDeviceId = event->getDeviceId();                 // 行 4238：过滤过的保留原 id
    }
    std::queue<std::unique_ptr<EventEntry>> injectedEntries;
```

**描述**：Java 入口 `InputManagerService.injectInputEventToTarget`（行 869-895）先校验 `INJECT_EVENTS` 权限（行 870-875），再校验三种同步模式（行 879-883），最后经 JNI 调到这里（行 890-892）。注入事件打上 `POLICY_FLAG_INJECTED | POLICY_FLAG_TRUSTED`（行 4228），因此不会被当成不可信触摸丢弃。正常硬件事件走 `enqueueInboundEventLocked`（行 1006），按键目标由 `findFocusedWindowTargetsLocked`（行 1915）决定，触摸目标由 `findTouchedWindowTargetsLocked`（行 2036）决定。**前一步是 reader 或注入 API，后一步是 `prepareDispatchCycleLocked`（行 2933）→ `startDispatchCycleLocked`（行 3260）。**

### 2.6 焦点面：视觉焦点与输入焦点必须同步

```java
// frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java 行 358-379
void setInputFocusLw(WindowState newWindow, boolean updateInputWindows) {
    ProtoLog.v(WM_DEBUG_FOCUS_LIGHT, "Input focus has changed to %s display=%d",
            newWindow, mDisplayId);
    final IBinder focus = newWindow != null ? newWindow.mInputChannelToken : null;
    if (focus == mInputFocus) {
        return;                                          // 行 363：无变化直接返回
    }
    if (newWindow != null && newWindow.canReceiveKeys()) {
        newWindow.mToken.paused = false;                  // 行 368：显示即恢复分发
    }
    setUpdateInputWindowsNeededLw();
    if (updateInputWindows) {
        updateInputWindowsLw(false /*force*/);           // 行 374
    }
}
```

**描述**：`updateInputWindowsLw`（行 324-329）只是调度器，真正的请求在 `requestFocus`（行 457-464）通过 `mInputTransaction.setFocusedWindow`（`SurfaceControl.java` 行 3675）下传；Native 侧由 `InputDispatcher::setFocusedWindow`（行 6267-6271）交给 `FocusResolver::setFocusedWindow`（`FocusResolver.cpp` 行 92）。WMS 的视觉焦点入口是 `WindowManagerService.updateFocusedWindowLocked`（行 6144-6148）。可触摸区域在 `InputWindowHandle.setTouchableRegion`（`InputMonitor.java` 行 315）与 `setTouchableRegionCrop`（行 311）。**只改视觉焦点不改输入焦点，会出现「看得见点不动」。**

```mermaid
sequenceDiagram
    participant W as WindowManagerService
    participant M as InputMonitor
    participant T as SurfaceControl Transaction
    participant D as InputDispatcher
    participant F as FocusResolver
    W->>M: setInputFocusLw
    M->>M: 比较 mInputFocus
    M->>T: setFocusedWindow
    T->>D: 提交焦点请求
    D->>F: setFocusedWindow
    F-->>D: 返回 FocusChanges
    M->>M: updateInputWindowsLw
```

### 2.7 ANR 面：从 native 判定到厂商可延后分支

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 5849-5882
void InputDispatcher::onAnrLocked(const sp<Connection>& connection) {
    if (connection == nullptr) {
        LOG_ALWAYS_FATAL("Caller must check for nullness");
    }
    if (connection->waitQueue.empty()) {                // 行 5855：报 ANR 前复查
        ALOGI("Not raising ANR because the connection %s has recovered",
              connection->inputChannel->getName().c_str());
        return;
    }
    DispatchEntry* oldestEntry = *connection->waitQueue.begin();
    const nsecs_t currentWait = now() - oldestEntry->deliveryTime;
    std::string reason = android::base::StringPrintf("%s is not responding. Waited %" PRId64 "ms for %s",
            connection->inputChannel->getName().c_str(), ns2ms(currentWait),
            oldestEntry->eventEntry->getDescription().c_str());   // 行 5870-5874
    sp<IBinder> connectionToken = connection->inputChannel->getConnectionToken();
    updateLastAnrStateLocked(getWindowHandleLocked(connectionToken), reason);
    processConnectionUnresponsiveLocked(*connection, std::move(reason));
    cancelEventsForAnrLocked(connection);                // 行 5881
}
```

**描述**：超时基准是 `DEFAULT_INPUT_DISPATCHING_TIMEOUT = 5000 × HwTimeoutMultiplier()`（`InputDispatcher.cpp` 行 86-88），常量定义在 `IInputConstants.aidl` 行 26；具体连接可经 `getDispatchingTimeoutLocked`（行 733-744）逐窗口覆盖。无焦点窗口走另一分支 `onAnrLocked(application)`（行 5884-5894），经 `mPolicy->notifyNoFocusedWindowAnr`（行 5891）回调。Java 侧桥梁是 `InputManagerCallback.notifyNoFocusedWindowAnr`（`InputManagerCallback.java` 行 97-100）与 `notifyWindowUnresponsive`（行 103-106），再由 `AnrController.notifyAppUnresponsive`（`AnrController.java` 行 63-78）翻译为 `ActivityRecord`，最终进入 `AMS.inputDispatchingTimedOut`（`ActivityManagerService.java` 行 18003-18038）。**本基线厂商分支：`ActivityManagerService.java` 行 18023-18024 的 `mAnrManager.isAnrDeferrable()` 可直接返回 false 延后 ANR，定制应优先复用该扩展点，而不是改死超时值。**

```mermaid
flowchart TD
    T["事件发布进入 waitQueue"] --> U["AnrTracker 登记 timeoutTime"]
    U --> C["dispatchOnce 取最早超时"]
    C --> R["onAnrLocked 复查 waitQueue"]
    R -->|已恢复| E["取消 ANR"]
    R -->|仍阻塞| P["processConnectionUnresponsiveLocked"]
    P --> J["NativeInputManager 回调 Java"]
    J --> A["AnrController 翻译 token"]
    A --> M["AMS inputDispatchingTimedOut"]
    M --> D["厂商 isAnrDeferrable 分支"]
    D --> H["AnrHelper appNotResponding"]
```

### 2.8 通道面与安全面：JNI 边界与不可信触摸

```cpp
// frameworks/base/core/jni/android_view_InputChannel.cpp 行 143-170
static jlongArray android_view_InputChannel_nativeOpenInputChannelPair(JNIEnv* env,
        jclass clazz, jstring nameObj) {
    const char* nameChars = env->GetStringUTFChars(nameObj, NULL);
    std::string name = nameChars;
    env->ReleaseStringUTFChars(nameObj, nameChars);
    sp<InputChannel> serverChannel;
    sp<InputChannel> clientChannel;
    status_t result = InputChannel::openInputChannelPair(name, serverChannel, clientChannel);
    // ...
    outArray[0] = android_view_InputChannel_createInputChannel(env, std::move(serverChannel)); // 行 165
    outArray[1] = android_view_InputChannel_createInputChannel(env, std::move(clientChannel)); // 行 170
```

**描述**：Java `InputChannel.openInputChannelPair`（`core/java/android/view/InputChannel.java` 行 109）最终落到这个 JNI；真正跨进程读写是 `InputTransport.cpp` 的 `InputChannel::sendMessage`（行 388）与 `receiveMessage`（行 427），发布与消费分别是 `InputPublisher::publishMotionEvent`（行 566）与 `InputConsumer::consume`（行 770）。**JNI 文件名是本基线差异点，不要引用旧资料的 `com_android_server_input_InputChannel.cpp`。** 安全侧的两个开关：`InputDispatcher::setBlockUntrustedTouchesMode`（行 5069-5071，判定在行 2201-2212）与 `setMaximumObscuringOpacityForTouch`（行 5059-5066，判定在行 2821-2825），Java 入口分别是 `InputManagerService.java` 行 1939-1941 与 1963。

### 2.9 时页面：PerfBoost、陈旧事件与时延统计

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 1060-1075
/// M:PerfBoost enable/disable @{
MotionEntry& motionEntry = static_cast<MotionEntry&>(entry);
switch (motionEntry.action) {
    case AMOTION_EVENT_ACTION_DOWN: {
        if (powerTouchBoost)
            powerTouchBoost(1);                    // 行 1065：按下触发 boost
        break;
    }
    case AMOTION_EVENT_ACTION_UP:
    case AMOTION_EVENT_ACTION_CANCEL: {
        if (powerTouchBoost)
            powerTouchBoost(0);                    // 行 1071：抬起取消 boost
        break;
    }
}
/// @}
```

**描述**：本基线 MTK 定制在构造函数中 `dlopen(LIB_FULL_NAME)` 并 `dlsym(PowerHal_TouchBoost)`（行 572-584），在 `enqueueInboundEventLocked`（行 1006）的 MOTION 分支按 ACTION_DOWN / UP / CANCEL 开关 boost。做输入延迟优化时这是现成的厂商注入点，不要重复实现。另外两处真实落点：`isStaleEvent`（行 941-943）与 `shouldPruneInboundQueueLocked`（行 949）裁剪积压事件；`LatencyTracker::trackListener`（`LatencyTracker.cpp` 行 68）与 `trackFinishedEvent`（行 85）负责打点，`dumpsys input` 可以看到聚合结果。

---

## 3. 执行流程（Mermaid 定制流程图）

### 3.1 需求落地标准流程

```mermaid
flowchart TD
    R["产品需求"] --> C["归类到十个职责面"]
    C --> H["选 hook 点 决策条件 或 时序"]
    H --> P["最小改动原型"]
    P --> SW["属性开关 默认关"]
    SW --> REG["回归 多设备 横竖屏 输入法 功耗"]
    REG -->|有副作用| C
    REG -->|通过| SHIP["合入 并配套 dumpsys 扩展"]
```

### 3.2 一次触摸从内核到应用的关键时序

```mermaid
sequenceDiagram
    participant K as 内核设备节点
    participant E as EventHub
    participant R as InputReader
    participant B as UnwantedInteractionBlocker
    participant D as InputDispatcher
    participant C as InputChannel
    participant A as 应用主线程
    K->>E: 驱动事件写入
    E->>R: getEvents 返回 RawEvent
    R->>R: processEventsLocked 分类
    R->>B: notifyMotion
    B->>B: 手写笔优先与手掌抑制
    B->>D: InputClassifier 转发
    D->>D: enqueueInboundEventLocked 与 PerfBoost
    D->>D: findTouchedWindowTargetsLocked
    D->>C: InputPublisher publishMotionEvent
    C->>A: Looper 回调
    A->>D: finishInputEvent
```

**知识点评述**：第一张图管「怎么改」，第二张图管「改在哪」。任何 hook 都应能在第二张图上找到位置；找不到，说明改错了层。

---

## 4. 实战 Top 10：市面上的 IMS 定制案例

> 每个案例含：背景 / 定制思路 / 修改内容 / 风险与注意。行号已核实处直接给出；厂商分支按方法名对齐。Demo 文档路径按规范给出。

### 案例 1：全局输入事件监控与审计

- **背景**：政企 / 车机要求记录所有按键与触摸的来源、时间戳与目标窗口，App 侧无法跨进程采集。
- **定制思路**：「策略面 + 分发面」——用 `InputManagerService.filterInputEvent`（行 2986-2999）做 Java 侧旁路审计，配合 `NativeInputManager::interceptKeyBeforeQueueing`（JNI cpp 行 1216）采集高频按键；需要目标窗口信息时在 `findTouchedWindowTargetsLocked`（`InputDispatcher.cpp` 行 2036）附近打点。
- **修改内容**：① `filterInputEvent` 中把事件摘要写入环形缓冲，返回 `true` 保证事件继续分发；② 属性 `persist.sys.demo.ims_audit.enable` 默认关；③ `dumpsys input` 扩展段落输出审计计数；④ 高频路径只做轻量拷贝，落盘放到 `mHandler`。
- **风险与注意**：`filterInputEvent` 在分发关键路径，同步 I/O 会直接卡输入；必须采样而非全量；审计内容涉及隐私，需脱敏。
- **Demo**：[全局输入事件监控Demo.md](../demos/01_global_monitor/全局输入事件监控Demo.md)

### 案例 2：按键重映射与自定义按键

- **背景**：车机旋钮 / 方向盘按键上报的是厂商 scanCode，需要映射为系统 KEYCODE；或要把物理键重定义为语音唤醒。
- **定制思路**：「策略面」——两层并用：底层 `.kl` 做 scanCode → keyCode（`KeyCharacterMap.java` 行 385 负责 keyCode → 字符，行 494 取显示标签）；系统层在 `PhoneWindowManager.interceptKeyBeforeQueueing`（行 3659）按 `event.getScanCode()` 重写动作。
- **修改内容**：① 新增 / 替换 `.kl`、`.kcm` 并放在设备 `.idc` 指定路径；② 在 `InputManagerService.interceptKeyBeforeQueueing`（行 3003-3004）前插入重映射分支；③ 需要分发前拦截时用 `InputDispatcher.cpp` 行 5924-5945 的 delay 语义；④ 属性 `persist.sys.demo.key_remap.enable` 控制。
- **风险与注意**：重映射 HOME / BACK 会影响系统导航；`interceptKeyBeforeQueueing` 回调超过 50ms 会触发 `SLOW_INTERCEPTION_THRESHOLD` 告警；改 `.kl` 后需 `reloadKeyboardLayouts`（`InputManagerService.java` 行 568-572）生效。
- **Demo**：[按键重映射Demo.md](../demos/02_key_remap/按键重映射Demo.md)

### 案例 3：触摸过滤与防误触

- **背景**：车载触屏边缘误触、手掌误触、手写笔与手指同时接触造成跳点。
- **定制思路**：「加工面」——改 `UnwantedInteractionBlocker`，而不是改应用触摸监听。手写笔优先在行 332，手掌抑制在 `notifyMotionLocked`（行 342-354），滤器实例在 `notifyInputDevicesChanged`（行 393-424）按设备创建。
- **修改内容**：① 在 `notifyMotionLocked` 增加基于坐标边缘与接触面积的过滤分支；② 用 `property_get_bool` 读取 `persist.sys.demo.touch_filter.enable`，默认关；③ 需要设备级差异时读 `.idc` 的 `touch.deviceType`（`TouchInputMapper.cpp` 行 457-470）；④ 过滤结果通过 `dump`（行 426）暴露计数。
- **风险与注意**：过度过滤会让真实点击丢失；过滤必须成对处理 DOWN / UP，否则留下卡住的指针；多指与手写笔并发必须回归。
- **Demo**：[触摸过滤Demo.md](../demos/03_touch_filter/触摸过滤Demo.md)

### 案例 4：焦点策略与默认焦点

- **背景**：车机开机后默认聚焦导航； voice 面板弹出时要求强制焦点；旋钮焦点与触摸焦点必须一致。
- **定制思路**：「焦点面」——同时改视觉焦点与输入焦点。视觉侧 `WindowManagerService.updateFocusedWindowLocked`（行 6144-6148），输入侧 `InputMonitor.setInputFocusLw`（行 358-379）与 `requestFocus`（行 457-464），Native 落点在 `InputDispatcher::setFocusedWindow`（行 6267）。
- **修改内容**：① 在 `setInputFocusLw` 入口按白名单 token 覆盖 `newWindow`；② 通过 `mInputTransaction.setFocusedWindow`（`SurfaceControl.java` 行 3675）同步下去；③ 用 `persist.sys.demo.focus.enable` 控制；④ `dumpsys input` 核对 focused window token。
- **风险与注意**：强控焦点会打断输入法与锁屏；`mInputFocus` 比较（行 363）会导致相同 token 不再通知，定制要避免绕过该判断；焦点应用可用 `InputManagerService.setFocusedApplication`（行 1732-1733）单独设置。
- **Demo**：[输入焦点策略Demo.md](../demos/04_focus_policy/输入焦点策略Demo.md)

### 案例 5：输入 ANR 定制

- **背景**：车机冷启动或慢速外设导致偶发输入 ANR，产品希望「先记录、延后弹框」而非直接杀进程。
- **定制思路**：「ANR 面」——不直接改死超时值，而是优先复用厂商分支：`ActivityManagerService.java` 行 18023-18024 的 `mAnrManager.isAnrDeferrable()`；Native 侧 `onAnrLocked`（`InputDispatcher.cpp` 行 5849-5882）做信息增强。
- **修改内容**：① 在 `isAnrDeferrable` 关联逻辑中增加 `persist.sys.demo.anr_defer.enable` 与场景白名单；② 在 `reason` 字符串（行 5870-5874）附加窗口名与事件描述；③ `AnrController.notifyAppUnresponsive`（行 63-78）预 dump 逻辑保持不变；④ 超时倍率只通过 `ro.hw_timeout_multiplier` 调整，基准见 `IInputConstants.aidl` 行 26。
- **风险与注意**：无限延后 ANR 会掩盖真死锁；`waitQueue` 复查（行 5855-5859）必须保留；`InputManagerCallback` 已在 `wm` 目录（行 45），不要按旧资料去 `input` 目录找。
- **Demo**：[输入ANR定制Demo.md](../demos/05_input_anr/输入ANR定制Demo.md)

### 案例 6：事件注入与自动化测试通道

- **背景**：产线测试与自动化脚本需要注入按键 / 触摸，且要确认应用已处理完。
- **定制思路**：「分发面」——复用 `InputManagerService.injectInputEventToTarget`（行 869-895）与三种同步模式，必要时为测试工具开放受限白名单，而不是绕过 `INJECT_EVENTS` 权限。
- **修改内容**：① 保留权限校验（行 870-875）与模式校验（行 879-883）；② 在 `mNative.injectInputEvent`（行 890-892）前记录来源 uid / pid；③ 同步模式选 `WAIT_FOR_FINISHED` 做断言；④ 对外提供 `dumpsys input` 注入计数；⑤ 属性 `persist.sys.demo.inject.enable` 控制测试通道。
- **风险与注意**：注入事件被标记为 `POLICY_FLAG_TRUSTED`（`InputDispatcher.cpp` 行 4228），一旦权限放开就是全局伪造入口；30 秒注入超时不要随意延长；注入 deviceId 默认是虚拟键盘（行 4236），会影响依赖真实设备 id 的逻辑。
- **Demo**：[事件注入Demo.md](../demos/06_injection/事件注入Demo.md)

### 案例 7：手套模式与触摸灵敏度

- **背景**：工业 / 车载场景用户戴手套操作，轻触不上报，需要提高灵敏度；摘掉手套后要恢复。
- **定制思路**：「加工面」——本基线**没有** `glove` 现成开关（已全目录 Grep 确认），必须自建：用 `.idc` 的 `touch.pressure.scale`（`TouchInputMapper.cpp` 行 1236）配合 `mPressureScale`（行 737-747）调整压力换算，并在 `configureParameters`（行 418-470）读取属性切换档位。
- **修改内容**：① 新增 `persist.sys.demo.glove.mode` 属性观察者；② 在 `configureParameters` 中按模式覆盖 `touch.gestureMode` 与压力标定；③ 通过 `reloadKeyboardLayouts` / 设备重配路径触发 `configure`（行 349）生效；④ `dumpParameters`（行 518）输出当前档位便于回归。
- **风险与注意**：压力阈值过低会让手掌误触暴增，必须与案例 3 的 blocker 联合调；属性切换后需要重新配置设备，不能只改变量；不同屏供应商的原始压力范围不同，阈值必须按硬件标定。
- **Demo**：[手套模式Demo.md](../demos/07_glove_mode/手套模式Demo.md)

### 案例 8：输入延迟优化

- **背景**：车机导航拖拽地图有明显跟手延迟，要求端到端时延可测、可优化。
- **定制思路**：「时页面」——复用本基线已有的 MTK PerfBoost（`InputDispatcher.cpp` 行 572-584 初始化、行 1060-1075 触发），配合陈旧事件裁剪（行 941-949）与 `LatencyTracker`（`LatencyTracker.cpp` 行 68、85、116、148）观测。
- **修改内容**：① 在 ACTION_DOWN 时确认 `powerTouchBoost(1)` 已被调用，UP / CANCEL 时恢复（行 1065 / 1071）；② 调整 `mStaleEventTimeout` 构造参数（行 568）裁剪积压事件；③ `dumpsys input` 抓取 latency 聚合结果作为基线；④ 属性 `persist.sys.demo.latency.enable` 控制增强逻辑。
- **风险与注意**：boost 过频繁会增加功耗与发热；裁剪过度会丢手势轨迹；真正的渲染时延还要看 Choreographer / SF，IMS 只能优化投递段（详见本系列 10 专题）。
- **Demo**：[输入延迟优化Demo.md](../demos/08_latency/输入延迟优化Demo.md)

### 案例 9：外接设备热插拔策略

- **背景**：车机只允许白名单外接键鼠 / 手柄；拔出设备后不能有残留焦点或幽灵指针。
- **定制思路**：「热插拔面」——在 `EventHub::openDeviceLocked`（行 1932）做 vid/pid 准入，在 `InputReader::addDeviceLocked`（行 183-192）做 reader 侧二次过滤，Java 侧用 `deliverInputDevicesChanged`（`InputManagerService.java` 行 1036-1077）通知应用层。
- **修改内容**：① 读取 `.idc` 与属性 `persist.sys.demo.hotplug.enable` 决定是否放行；② 拒绝时在 `openDeviceLocked` 直接关闭 fd，避免产生 `DEVICE_ADDED`（行 1586）；③ 拔除后检查 `removeDeviceLocked`（行 227）清理指针状态；④ `dumpsys input` 核对设备列表。
- **风险与注意**：拒绝设备也可能触发唤醒 / 键盘布局通知，要同时处理 `mTempFullKeyboards`（行 1062-1069）；热插拔回调发生在 reader 线程与 handler 线程，跨线程状态要加锁；误拦内置触摸屏会导致整机无输入。
- **Demo**：[外接设备策略Demo.md](../demos/09_hotplug/外接设备策略Demo.md)

### 案例 10：车载输入安全

- **背景**：车机要拦截伪造触摸、覆盖层透明劫持，并对敏感输入做来源校验。
- **定制思路**：「安全面」——使用已有的不可信触摸机制：`InputDispatcher::setBlockUntrustedTouchesMode`（行 5069-5071，判定行 2201-2212）与 `setMaximumObscuringOpacityForTouch`（行 5059-5066，判定行 2821-2825）；Java 入口在 `InputManagerService.java` 行 1939-1941 与 1963。覆盖层要调 `InputMonitor.setTrustedOverlayInputInfo`（行 687）。
- **修改内容**：① 通过 Settings / 属性将模式设为 `BLOCK`，并收紧遮挡透明度阈值；② 对敏感窗口在 `findTouchedWindowTargetsLocked`（行 2036）增加来源校验；③ 自绘叠层必须声明 trusted overlay，避免吞掉输入；④ 属性 `persist.sys.demo.input_security.enable` 控制。
- **风险与注意**：阈值过低会让正常半透明浮层无法接收触摸；`Display.FLAG_SECURE` 与输入安全是两套语义；注入事件因 `POLICY_FLAG_TRUSTED` 会绕过不可信触摸判定，必须单独审计注入权限。
- **Demo**：[车载输入安全Demo.md](../demos/10_security/车载输入安全Demo.md)

---

## 5. 新手定制指引

### 第 1 步：先读 IMS 系列 01-10

- **读什么**：`ims/01`（启动与线程）、`ims/02`（EventHub）、`ims/03`（InputReader）、`ims/04`（分发）、`ims/05`（焦点）、`ims/06`（通道）、`ims/08`（ANR）、`ims/10`（时延）。
- **为什么读**：定制是在理解机制的基础上改策略；直接改看不懂的代码等于盲改。
- **答案要点**：一切事件都经 `InputReader -> UnwantedInteractionBlocker -> InputClassifier -> InputDispatcher`；TS 线程是通用 `InputThread` + lambda，不再是旧线程类；ANR 判定在 Native。
- **自测**：本基线两条输入线程分别是用什么类创建的？（`InputReader.cpp` 行 67-68 与 `InputDispatcher.cpp` 行 616-617 的 `InputThread`。）

### 第 2 步：从观测型定制入手

- **读什么**：案例 1 与 `ims/04` 的 `dumpsys input` 部分。
- **为什么读**：观测类改动不改核心决策，风险最低，适合第一个练手。
- **答案要点**：先在 `filterInputEvent`（行 2986）加计数与开关，确认 hook 点真的会被走到，再改行为。
- **自测**：审计为什么不能同步落盘？（在分发关键路径，会造成输入卡顿。）

### 第 3 步：做一次「加工面 + 策略面」定制

- **读什么**：第 2.3、2.4 节 + 案例 3、案例 2。
- **为什么读**：这两块覆盖了 IMS 定制最高频的范式——「过滤事件」与「改写事件」。
- **答案要点**：触摸过滤改 `UnwantedInteractionBlocker::notifyMotionLocked`（行 342）；按键改写走 `PhoneWindowManager.interceptKeyBeforeQueueing`（行 3659）。
- **自测**：手套模式在本基线有现成开关吗？（没有，已 Grep 确认，必须自建 `.idc` + 属性逻辑。）

### 第 4 步：动手验证

```bash
adb shell dumpsys input                         # 设备、窗口、焦点、ANR 与时延
adb shell dumpsys input --dumpState             # 详细状态，按本机支持情况使用
adb shell getprop persist.sys.demo.ims_audit.enable
adb shell setprop persist.sys.demo.ims_audit.enable true
adb shell input keyevent 3                      # 注入 HOME，验证注入通道
adb logcat -s InputManagerService InputDispatcher   # 关键日志 tag
```

---

## 6. 边界说明

### 深入分析（强耦合环节）

- **MS lock 与 ANR 检查**：`InputDispatcher` 的 `mLock` 保护 inbound / outbound / wait 队列；`doInterceptKeyBeforeDispatchingCommand`（行 5924-5937）刻意 `scoped_unlock` 后才回调 Java，避免持锁跨进程。定制时不要把 Java 回调搬回锁内。
- **JNI 回调开销**：`interceptKeyBeforeQueueing`（JNI cpp 行 1216-1246）每次按键都跨 Java / Native 边界；`SLOW_INTERCEPTION_THRESHOLD`（`InputDispatcher.cpp` 行 101，50ms）是硬告警线。
- **ANR 归属链**：`InputDispatcher.onAnrLocked`（行 5849）→ `InputManagerCallback`（行 97-106）→ `AnrController`（行 63-78）→ `AMS.inputDispatchingTimedOut`（行 18003）→ `AnrHelper`。厂商 `isAnrDeferrable`（`ActivityManagerService.java` 行 18023-18024）是官方扩展点。
- **跨进程通道**：`InputChannel` 的 JNI 在 `android_view_InputChannel.cpp`（行 143-170），消息收发在 `InputTransport.cpp`（行 388 / 427）；socketpair 内核细节不在本专题展开。
- **触摸坐标换算**：依赖 `DisplayViewport` 同步（`InputManagerService.java` 行 582-587），多屏定制时先确认 viewport 是否正确。

### 简要说明（弱相关）

- **驱动与内核事件**：`/dev/input` 节点的 uevent 与 evdev 协议由内核负责，本专题只从 `EventHub.getEvents`（行 1533）开始。
- **应用侧 ViewRootImpl**：事件到达 App 后的分发见 `ims/07`；本专题止于 `InputConsumer::consume`（`InputTransport.cpp` 行 770）。
- **渲染时延**：Choreographer 与 SF 属于显示链路，IMS 只能优化投递段（详见 `ims/10` 与 `sf/` 系列）。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: IMS 深度定制"]
    EH["EventHub 设备采集"]
    IR["InputReader 事件加工"]
    BLK["UnwantedInteractionBlocker"]
    CLS["InputClassifier"]
    ID["InputDispatcher 分发"]
    IMS["InputManagerService Java 门面"]
    NIM["NativeInputManager JNI 策略"]
    WMS["WindowManagerService 与 InputMonitor"]
    ANRC["AnrController 归属翻译"]
    AMS["ActivityManagerService ANR 入口"]
    CH["InputChannel 与 InputTransport"]
    APP["应用主线程"]
    SELF --> EH
    EH --> IR
    IR --> BLK
    BLK --> CLS
    CLS --> ID
    SELF --> IMS
    IMS --> NIM
    NIM -->|策略回调| ID
    SELF --> WMS
    WMS -->|窗口与焦点| ID
    ID --> ANRC
    ANRC --> AMS
    ID --> CH
    CH --> APP
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类 / 文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| EventHub | `getEvents` 行 1533、`openDeviceLocked` 行 1932 | `native/services/inputflinger/reader/EventHub.cpp` | 设备节点扫描、原始事件与插拔 |
| InputReader | `loopOnce` 行 81、`processEventsLocked` 行 145 | `native/services/inputflinger/reader/InputReader.cpp` | 事件规范化、设备配置 |
| UnwantedInteractionBlocker | `notifyMotion` 行 328 | `native/services/inputflinger/UnwantedInteractionBlocker.cpp` | 手掌抑制、手写笔优先 |
| InputDispatcher | `enqueueInboundEventLocked` 行 1006、`onAnrLocked` 行 5849 | `native/services/inputflinger/dispatcher/InputDispatcher.cpp` | 目标选择、ACK、ANR 判定 |
| InputManagerService | `start` 行 475、`filterInputEvent` 行 2986 | `services/core/java/com/android/server/input/InputManagerService.java` | Binder 门面、设置项、策略回调 |
| InputManagerCallback | ANR 回调行 97-106 | `services/core/java/com/android/server/wm/InputManagerCallback.java` | WMS 侧输入回调接收 |
| AnrController | `notifyAppUnresponsive` 行 63 | `services/core/java/com/android/server/wm/AnrController.java` | token 到进程的归属翻译 |
| ActivityManagerService | `inputDispatchingTimedOut` 行 18003 | `services/core/java/com/android/server/am/ActivityManagerService.java` | ANR 弹框与进程处置 |
| InputChannel | JNI 行 143-170、收发行 388 / 427 | `core/jni/android_view_InputChannel.cpp`、`native/libs/input/InputTransport.cpp` | 跨进程事件通道 |

### 7.3 逐模块业务说明

**EventHub（采集面）**：把内核 evdev 事件转成 `RawEvent`，并合成设备插拔事件。**业务边界：只管读，不管语义；设备能不能用的是 reader 与 policy 的职责。**

**InputReader 与触摸 mapper（加工面）**：按设备配置把原始坐标、压力、按键码规范化，输出 `NotifyMotionArgs` / `NotifyKeyArgs`。**业务边界：不做窗口决策；手套模式这类灵敏度调整落在 `.idc` 与 `configureParameters`（行 418）。**

**UnwantedInteractionBlocker 与 InputClassifier（过滤面）**：前者剔除非预期交互（行 342-354），后者做手势分类并转发。**业务边界：不修改事件目标，只决定事件流中哪些指针保留。**

**InputDispatcher（分发面）**：入队、找目标、发布、等 ACK、判 ANR。**业务边界：它知道 token 与窗口 handle，但不知道 Activity 属于哪个进程；归属交给 `AnrController`。**

**InputManagerService / NativeInputManager（策略面）**：Java 门面管理设置项与权限，`NativeInputManager` 把 policy 回调转成 Java 调用。**业务边界：高频判定留在 Native，需要 WMS 上下文的判定才跨 JNI。**

**WMS / AMS（决策与处置面）**：`InputMonitor` 提供窗口列表与焦点；`AnrController` 翻译归属；`AMS` 负责最终处置。**业务边界：输入系统负责「发现」ANR，AMS 负责「起诉」ANR。**

**与其它专题的衔接**：机制基础见 `ims/01`~`ims/10`；ANR 全链路见 `ims/08`；通道细节见 `ims/06`；时延与性能见 `ims/10`。

---

## 8. 教学专家补充（核心要点）

### 8.1 定制前必问的五个问题

1. 需求属于哪个面？（用 1.4 的地图定位。）
2. 是改「事件内容」还是改「路由决策」？（前者在 reader / blocker，后者在 dispatcher / WMS。）
3. 有没有开关与回退？（`persist.sys.demo.xxx` 是标配。）
4. 会不会碰到分发关键路径？（`filterInputEvent` 与 policy 回调超过 50ms 就会告警。）
5. 多设备 / 横竖屏 / 输入法 / 锁屏场景验证了吗？（多数线上问题出在这四类场景。）

### 8.2 定制十大坑

1. 沿用已被删除的 `InputReaderThread` / `InputDispatcherThread` 方案 / 2. 把触摸过滤写进 App 层 / 3. 只改视觉焦点不同步输入焦点 / 4. 无限延长输入 ANR 掩盖死锁 / 5. 审计同步 I/O 卡住分发 / 6. 手套阈值过低引发手掌误触 / 7. 注入事件绕过 `INJECT_EVENTS` 鉴权 / 8. 引用旧 JNI 文件名 `com_android_server_input_InputChannel.cpp` / 9. 在 `KeyCharacterMap` 旧路径找文件 / 10. 定制不带开关线上无法回退。

### 8.3 调试命令（本基线真实可用）

```bash
adb shell dumpsys input                          # 设备、窗口、焦点、ANR 与时延
adb shell dumpsys input --dumpState              # 更详细的状态输出
adb shell input keyevent 3                       # 注入 HOME 键
adb shell input tap 300 800                      # 注入触摸
adb shell getprop persist.sys.demo.touch_filter.enable
adb shell setprop persist.sys.demo.touch_filter.enable true
adb logcat -s InputManagerService InputDispatcher InputReader
adb logcat | grep -i "PerfBoost\|not responding"
```

### 8.4 面试 / 汇报加分思路

- 讲 IMS 定制按「**归类 → hook 点 → 最小修改 → 开关回退 → 关键路径与回归**」五段讲，比直接说「我改了哪行」更有架构感。
- 被问「本基线两条输入线程怎么实现」→ 直接答通用 `InputThread` + lambda（`InputReader.cpp` 行 67-68、`InputDispatcher.cpp` 行 616-617），旧线程类只剩 `InputManager.h` 行 42 的前向声明。
- 被问「reader 和 dispatcher 之间有什么」→ 答 `UnwantedInteractionBlocker` 与 `InputClassifier`（`InputManager.cpp` 行 64-65），防误触要改 blocker 的 `notifyMotionLocked`（行 342）。
- 被问「输入 ANR 超时多少」→ 答 5000ms × `HwTimeoutMultiplier()`（`InputDispatcher.cpp` 行 86-88），基准常量在 `IInputConstants.aidl` 行 26，本基线名称是 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS`；Java 侧还有厂商 `isAnrDeferrable`（`ActivityManagerService.java` 行 18023-18024）。
- 被问「JNI InputChannel 在哪个文件」→ `frameworks/base/core/jni/android_view_InputChannel.cpp`（行 143-170），旧文件名不成立。
- 被问「KeyCharacterMap 在哪」→ `frameworks/base/core/java/android/view/KeyCharacterMap.java`（行 385），不在 `android/hardware/input/`。

### 8.5 与其它专题衔接

- 启动与线程模型：`ims/01`；设备与 EventHub：`ims/02`；事件加工：`ims/03`。
- 分发与焦点：`ims/04`、`ims/05`；通道与应用接收：`ims/06`、`ims/07`。
- ANR 与注入：`ims/08`、`ims/09`；时延与性能：`ims/10`。
- 窗口侧焦点与输入区域：`wms/13`；显示侧时延与高刷：`sf/` 系列。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把十个案例再念一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | IMS 事件主线 `InputReader` → `InputDispatcher` → `InputChannel`；会用 `dumpsys input`；知道改系统要带开关 | 不看本文能说出「定制 IMS 是在事件流上找最小 hook 点，不是重写输入系统」 | 答不出先补 `ims/01`~`ims/10` 的机制专题 |
| 最近发展区（借力可学会） | 十个职责面与 2.0 的 15 个 hook 点、管线四段装配顺序、blocker 触摸过滤落点、Native/Java 两层策略、视觉焦点与输入焦点同步、ANR 厂商延后分支、注入权限与 `TRUSTED`、不可信触摸、PerfBoost、热插拔准入、属性开关与回归 | 借助 2.1-2.9 的文件行号锚点，能把一个需求归到职责面并给出 1 个主 hook 点 + 开关 + 验证命令 | 先看 1.4 地图与 2.0 总表 → 合上文档口述 3 个面 → 只卡壳处回看对应节 |
| 超出当前区（暂不要求） | `InputDispatcher::mLock` 保护队列的内部细节、socketpair 内核实现、App 侧 `ViewRootImpl` 分发、渲染时延与 SF 合成 | 知道它们分别属于锁设计/内核/应用/SF 边界即可 | 读第 6 章边界说明与 `ims/07`、`sf/` 系列 |

**先行组织者（读前 30 秒）**：把 IMS 定制想成「在一条输水管道上装阀门」——先看需求落在哪一段（采集/加工/策略/分发/焦点/ANR/通道/时延/热插拔/安全十个面），再选一个最小 hook 点和决策条件，装上带默认关闭开关的阀门，最后用 `dumpsys input` 与 `logcat` 回归。找不到落点的需求，说明改错层了。

**本专题 3 个代码锚点（记住这 3 处，定制地图就散不了）**：
1. `InputManager.cpp` 行 58-67 的四段装配：`InputReader -> UnwantedInteractionBlocker -> InputClassifier -> InputDispatcher`，构造时行 63-66 依次创建。
2. `UnwantedInteractionBlocker.cpp` 行 328-354 的 `notifyMotion` / `notifyMotionLocked`：防误触与手写笔优先的正确落点。
3. `InputDispatcher.cpp` 行 1060-1075 的 MTK `powerTouchBoost`：`ACTION_DOWN` 行 1065 开 boost、`ACTION_UP`/`CANCEL` 行 1071 关 boost。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借锚点起步）**：不用 hook、JNI、policy 这些词，把「厂商怎么在不破坏安卓输入的前提下改一个策略」讲明白。

**我的 30 秒人话版**：
> 安卓处理一次触摸，像一条流水线：先把硬件信号读成规范事件，中间筛掉误触、给手势分类，再决定交给哪个窗口并等应用回话。厂商想加自己的规则，不是把整条流水线拆掉重造，而是在合适工位加一道带开关的小工序：比如防误触就加在筛选那道工位，按键重映射就加在按键策略那道工位，输入卡顿优化就复用已经有的性能提升开关。开关默认关，出问题能一键退回。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 本基线管线到底经过哪几段 | `InputManager.cpp` 行 56-67 注释与构造：`InputReader -> UnwantedInteractionBlocker -> InputClassifier -> InputDispatcher`，行 64-65 创建 `mClassifier` / `mBlocker` | 防误触要改 blocker（行 342-354），不要硬塞进 reader |
| 输入线程还能继承旧线程类吗 | `InputReader.cpp` 行 67-68、`InputDispatcher.cpp` 行 616-617 都是通用 `InputThread` + lambda；`InputReaderThread` 等只在 `InputManager.h` 行 42 有前向声明 | 网上「继承 `InputReaderThread` 改 threadLoop」方案在本基线不适用 |
| 手套模式有现成开关吗 | `TouchInputMapper::configureParameters` 行 418-470 读 `.idc`，压力缩放 `mPressureScale` 行 737-747 来自 `touch.pressure.scale` 行 1236；本基线源码没有 `glove` 字样 | 必须自建属性 + 阈值逻辑，并在 `configureParameters` 里切换 |
| 焦点改了为什么还是点不动 | `InputMonitor.setInputFocusLw` 行 358-379 管输入焦点，`requestFocus` 行 457-464 经 `setFocusedWindow` 下传，Native 落点 `InputDispatcher::setFocusedWindow` 行 6267；`WindowManagerService.updateFocusedWindowLocked` 行 6144-6148 是视觉焦点 | 只改视觉焦点不同步输入焦点会「看得见点不动」 |
| 输入 ANR 能改死超时吗 | 超时基准 `DEFAULT_INPUT_DISPATCHING_TIMEOUT = 5000 × HwTimeoutMultiplier()`（`InputDispatcher.cpp` 行 86-88）；厂商分支 `ActivityManagerService.java` 行 18023-18024 的 `mAnrManager.isAnrDeferrable()` | 优先复用厂商延后扩展点，不要改死超时值 |

**本轮过关标准**：合上文档，能画出四段管线并说出「防误触、按键重映射、输入 ANR 延后、输入延迟优化」各落在哪个职责面与哪个文件，且每个方案都说得出开关和回归命令。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么策略判定要分 Native 和 Java 两层？回调超过 50ms 会怎样？
   - **答**：高频判定放 Native（`NativeInputManager::interceptKeyBeforeQueueing`，`com_android_server_input_InputManagerService.cpp` 行 1216-1252），需要 WMS/Settings 上下文的走 Java（`InputManagerService.java` 行 3003-3018 → `PhoneWindowManager.java` 行 3659）；跨层回调发生在关键路径上，超过 `SLOW_INTERCEPTION_THRESHOLD` 50ms（`InputDispatcher.cpp` 行 101）会告警。
   - **源码证据**：2.4 的拦截链与第 6 章「MS lock 与 ANR 检查」；`com_android_server_input_InputManagerService.cpp` 行 1216-1246。
2. **追问**：触摸过滤为什么改 `UnwantedInteractionBlocker`，而不改 reader 或 App 层？
   - **答**：管线里 blocker 位于 reader 与 classifier 之间（`InputManager.cpp` 行 58），职责就是非预期交互过滤：`mPreferStylusOverTouchBlocker.processMotion`（行 332）与 `mPalmRejectors`（`notifyMotionLocked` 行 342-354）；reader 负责把硬件信号变成规范事件，App 层拿不到全局跨应用事件。
   - **源码证据**：2.1、2.3、案例 3；`UnwantedInteractionBlocker.cpp` 行 328-354。
3. **追问**：注入事件为什么会绕过不可信触摸判定？放开注入权限有什么风险？
   - **答**：注入事件在 `InputDispatcher::injectInputEvent` 行 4228 被打上 `POLICY_FLAG_INJECTED | POLICY_FLAG_TRUSTED`，因此不会被当成不可信触摸丢弃；安全面的 `setBlockUntrustedTouchesMode`（行 5069-5071）与 `setMaximumObscuringOpacityForTouch`（行 5059-5066）判定也管不到它，所以必须保留 `INJECT_EVENTS` 权限校验（`InputManagerService.java` 行 870-875）。
   - **源码证据**：2.5、2.8、案例 6 与案例 10；`InputDispatcher.cpp` 行 4215-4239、5059-5071。
4. **追问**：输入 ANR 定制为什么不能靠无限延后或拉长超时？
   - **答**：无限延后 ANR 会掩盖真死锁；`waitQueue` 复查（`InputDispatcher.cpp` 行 5855-5859）必须保留；优先复用 `isAnrDeferrable()`（`ActivityManagerService.java` 行 18023-18024），超时倍率只通过 `ro.hw_timeout_multiplier` 调整。
   - **源码证据**：2.7、案例 5、第 6 章 ANR 归属链；`InputDispatcher.cpp` 行 5849-5882。
5. **追问**：审计型定制为什么不能同步写文件？还有哪些定制会踩性能坑？
   - **答**：`filterInputEvent`（`InputManagerService.java` 行 2986-2999）在分发关键路径，同步 I/O 会直接卡输入；应只做轻量拷贝、落盘放 `mHandler`、采样而非全量。类似地 `doInterceptKeyBeforeDispatchingCommand`（`InputDispatcher.cpp` 行 5924-5945）刻意解锁后才回调 Java，定制不要把回调搬回锁内；PerfBoost 过频繁会增加功耗与发热，陈旧事件裁剪过度会丢手势轨迹。
   - **源码证据**：案例 1、案例 8、第 6 章「MS lock 与 ANR 检查」；`InputDispatcher.cpp` 行 5924-5937、572-584。
6. **追问**：输入延迟优化能直接复用哪些本基线已有能力？
   - **答**：复用 MTK PerfBoost（初始化行 572-584，`ACTION_DOWN`/`UP`/`CANCEL` 在行 1060-1075 开关 `powerTouchBoost`）、陈旧事件裁剪 `isStaleEvent`（行 941-943）与 `shouldPruneInboundQueueLocked`（行 949），并用 `LatencyTracker`（`LatencyTracker.cpp` 行 68、85、116、148）观测；渲染时延还要看 Choreographer / SF。
   - **源码证据**：2.9、案例 8；`InputDispatcher.cpp` 行 572-584、941-949、1060-1075。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「继承 `InputReaderThread` / `InputDispatcherThread` 改 `threadLoop`」→ 本基线无这两个实现，只有 `InputThread` + lambda（`InputReader.cpp` 行 67-68、`InputDispatcher.cpp` 行 616-617）。
- **反例 2**：「手套模式有现成开关」→ 本基线源码没有 `glove` 字样，已全目录确认，必须自建属性 + `.idc` 压力阈值逻辑。
- **反例 3**：「InputChannel 的 JNI 在 `com_android_server_input_InputChannel.cpp`」→ 错，本基线在 `frameworks/base/core/jni/android_view_InputChannel.cpp` 行 143-170，收发在 `InputTransport.cpp` 行 388 / 427。
- **反例 4**：「`KeyCharacterMap.java` 在 `android/hardware/input/`」→ 错，在 `frameworks/base/core/java/android/view/KeyCharacterMap.java`（行 385、494）。
- **反例 5**：「只改视觉焦点就能切走输入」→ 错，必须同时走 `setInputFocusLw` 行 358-379 与 `requestFocus` 行 457-464 同步输入焦点。
- **反例 6**：「定制不带开关，出问题再回滚代码」→ 线上无法即时回退；所有定制都应有 `persist.sys.demo.*` 类属性开关且默认关闭。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出本基线管线四段的顺序与 `InputManager.cpp` 行 64-65 创建的两个阶段 → 回看 2.1 与 1.4 地图。
2. 能背十个面却说不出任意一个面的文件行号与风险 → 回看 2.0 总表与第 4 章对应案例。
3. 把「视觉焦点 / 输入焦点」「reader / dispatcher」「Native policy / Java policy」的职责边界说反 → 回看 2.4、2.6、第 7.3 节。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 IMS 定制方法论，并能把「归类 → hook 点 → 最小改动 → 属性开关 → 回归」迁移到任何系统层定制需求。

**三句话压缩版**：
1. **是什么**：IMS 定制 = 在「采集 / 加工 / 策略 / 分发 / 焦点 / ANR / 通道 / 时延 / 热插拔 / 安全」十个职责面上找到最小 hook 点，注入产品策略并用属性开关保证可回退。
2. **怎么走**：需求先归到 1.4 地图的某个面 → 选决策点或时序点（2.0 总表）→ 最小改动原型 → 加 `persist.sys.demo.*` 开关默认关 → `dumpsys input` / `logcat` 回归多设备、横竖屏、输入法、锁屏。
3. **为什么/边界**：reader 管「规范事件」、dispatcher 管「交给正确窗口并等 ACK」、WMS/AMS 管「窗口决策与处置」；关键路径上不能做耗时操作；驱动、App 分发、渲染/SF 属于边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部画十面地图 → 左边画四段管线 `InputReader -> UnwantedInteractionBlocker -> InputClassifier -> InputDispatcher`（标 `InputManager.cpp` 行 58-67）→ 右边画三个落点：防误触 `notifyMotionLocked` 行 342、按键策略 `interceptKeyBeforeQueueing` 行 1216 / 行 3659、ANR 延后 `isAnrDeferrable` 行 18023 → 底部画五步流程「归类 → hook → 最小改动 → 开关 → 回归」。

**迁移题（换场景仍用同一框架）**：
- 问题：把「按键重映射」的方案迁移到「触摸边缘防误触」，哪些步骤相同、哪些必须换？
- 参考思路：同——都要先归类职责面、选 hook 点、加属性开关、做 `dumpsys input`/`logcat` 回归；不同——按键属策略面（`.kl` / `interceptKeyBeforeQueueing`），触摸属加工面（`UnwantedInteractionBlocker` 行 342-354）；触摸过滤必须成对处理 DOWN / UP 否则留下卡住的指针，还要回归多指与手写笔并发，按键则要回归 HOME/BACK 等系统键与 `reloadKeyboardLayouts`（`InputManagerService.java` 行 568-572）。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出管线四段的顺序、`InputManager.cpp` 行 64-65 创建的对象，以及一次触摸在 3.2 时序图里的 6 个关键节点。
2. 给定三个需求「全局按键审计」「手掌误触过滤」「输入 ANR 先记录后弹框」，分别给出职责面、hook 点文件行号、开关与主要风险。
3. 说出本基线三个「旧资料会写错」的事实：输入线程实现、InputChannel JNI 路径、`KeyCharacterMap` 路径，并解释来源。

**回到原文补课路径**：
- 管线与线程模型：回看 2.1、2.2、8.4。
- 加工/策略/分发面：回看 2.3、2.4、2.5、案例 1-3、案例 6。
- 焦点/ANR/通道/安全/时延面：回看 2.6、2.7、2.8、2.9、案例 4、5、8、10。
- 定制流程与坑：回看第 3 章、第 6 章、第 8 章与 `ims/01`~`ims/10`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
