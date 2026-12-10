# Demo 06：事件注入（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/09_injection_keymap` ｜ 机制基础：`ims/04_input_dispatcher`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`core/java/android/hardware/input/InputManager.java`、`services/core/java/com/android/server/input/InputManagerService.java`、`services/core/jni/com_android_server_input_InputManagerService.cpp`、`native/services/inputflinger/dispatcher/InputDispatcher.cpp`、`native/libs/input/android/os/InputEventInjectionSync.aidl`、`core/res/AndroidManifest.xml`、`system/core/rootdir/ueventd.rc`、`native/services/inputflinger/tests/UinputDevice.cpp`
> 一句话摘要：注入有三条完全不同的路——**API 注入**走 `injectInputEvent` 进 dispatcher 的 inbound 队列并按真实事件分发；**uinput** 从内核伪造一个设备，对上层是「真按键」；**测试框架**只是 API 注入的外壳。三者的权限、可信标记、ANR 归因完全不同，混用会踩安全与合规的坑。

---

## 一、场景与需求

### 1.1 手机视角：注入是测试能力，也是攻击面

| 场景 | 诉求 | 失败表现 |
|---|---|---|
| 自动化测试 | 脚本模拟点击/输入 | 事件进不去、时序不稳 |
| 无障碍服务 | 代用户点击 | 被系统拦截或误触其它窗口 |
| 语音助手 | 「点一下确认」 | 注到了后台窗口，造成误操作 |
| 恶意应用 | 伪造支付确认 | **这是必须被拦住的场景** |

安卓把注入设计成**特权能力**：`INJECT_EVENTS` 是 `signature` 级权限（`AndroidManifest.xml` 行 3988-3990），普通应用拿不到。所有定制都必须在这条红线内做。

### 1.2 车机 / DVR 视角：语音点按是刚需，但不能变成万能遥控器

| 诉求 | 量化目标 | 原因 |
|---|---|---|
| 语音「点第二个」 | 从识别结束到点击生效 ≤ 300ms | 驾驶中不能等 |
| 只点当前前台应用 | 注入 100% 命中焦点窗口 | 防误触到仪表/后台 |
| 不能注入锁屏与安全窗 | 锁屏期间注入拒绝率 100% | 防绕过解锁 |
| 全程可审计 | 每次注入一条审计日志 | 事故定责 |
| 可回退 | 属性关闭后无任何注入能力 | 售后与认证 |
| 产线自检 | 每秒可注入 20 次且不丢 | 节拍要求 |

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 自研注入器编译不过 | `InputManager.injectInputEvent` 是 hidden API | 未用反射或未编进 framework |
| 注入返回 false 但无异常 | 目标窗口不可获焦/已消失 | `InputEventInjectionResult` 被吞 |
| 语音点到了后台窗口 | 未指定 `targetUid` | 默认注入「所有窗口」，按焦点分发 |
| 用 uinput 做语音点击 | 需要 `/dev/uinput`，普通应用无权 | `ueventd.rc` 里是 `uhid` 组 0660 |
| 注入导致 ANR 记在应用头上 | 注入事件与真实事件同路径 | 见 2.6 的 ANR 归因 |
| 审计缺失 | 只在应用侧打日志 | 应用可被替换，日志不可信 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| I1 | 注入成功率 | 焦点窗口存在时返回 true 的比例 | ≥ 99.9% |
| I2 | 时延 | 调用到 `WAIT_FOR_RESULT` 返回 | ≤ 50ms（P95） |
| I3 | 命中正确率 | 事件到达预期窗口的比例 | 100% |
| I4 | 越权拦截率 | 非白名单 uid 调用的拒绝比例 | 100% |
| I5 | 审计完整率 | 每次注入都有系统侧日志 | 100% |
| I6 | 锁屏拦截 | 锁屏/安全窗口期间注入成功次数 | 0 |
| I7 | 回退等价 | 属性关闭后 I1-I6 与基线一致 | 100% |

I3 与 I4 是车机的生命线：**点错窗口**比**点不动**严重得多。

---

## 二、AOSP 原生实现全景

### 2.1 三条路的分叉点

```mermaid
graph TD
    APP[应用或系统服务] --> API[InputManager injectInputEvent]
    API --> IMS[InputManagerService 鉴权与超时]
    IMS --> JNI[JNI nativeInjectInputEvent]
    JNI --> DISP[InputDispatcher injectInputEvent]
    DISP --> IB[inbound 队列 按真实事件分发]
    UEV[/dev/uinput 字符设备] --> KER[内核 input 子系统]
    KER --> EH[EventHub 读到新设备]
    EH --> IB
    TEST[Instrumentation 或 UiAutomator] --> API
    IB --> TGT[焦点窗口或触摸目标]
```

两条路最终都汇到 `inbound` 队列，但**进入点不同**：API 注入在用户态直接入队，uinput 要先经过内核与 EventHub 的读取与设备识别。这决定了它们在权限、可信标记、设备 id 上的全部差异。

### 2.2 源码点 1：Java 侧 API 与三种同步模式

```java
// frameworks/base/core/java/android/hardware/input/InputManager.java 行 1140-1157
    @RequiresPermission(Manifest.permission.INJECT_EVENTS)
    public boolean injectInputEvent(InputEvent event, int mode, int targetUid) {
        if (event == null) {
            throw new IllegalArgumentException("event must not be null");
        }
        if (mode != InputEventInjectionSync.NONE
                && mode != InputEventInjectionSync.WAIT_FOR_FINISHED
                && mode != InputEventInjectionSync.WAIT_FOR_RESULT) {
            throw new IllegalArgumentException("mode is invalid");
        }

        try {
            return mIm.injectInputEventToTarget(event, mode, targetUid);
        } catch (RemoteException ex) {
            throw ex.rethrowFromSystemServer();
        }
    }
```

模式常量在 `InputManager.java` 行 225 / 235-236 / 244-245，值与 `InputEventInjectionSync.aidl` 行 27 / 32 / 35 一一对应：

| 模式 | 值 | 语义 | 车机用途 |
|---|---|---|---|
| `NONE` | 0 | 入队即返回成功，不关心结果（`InputDispatcher.cpp` 行 4393-4394） | 高频自检 |
| `WAIT_FOR_RESULT` | 1 | 等到「系统是否接受」确定（行 4396-4413） | 语音点击，确认已受理 |
| `WAIT_FOR_FINISHED` | 2 | 再等 `pendingForegroundDispatches == 0`（行 4415-4434） | 产线「按下必须响应」 |

`targetUid` 是本文最关键的参数：传 `Process.INVALID_UID` 表示**不限定**，事件按当前焦点正常分发；指定 uid 时若焦点窗口不属于该 uid，会返回 `TARGET_MISMATCH`，IMS 在调用方有权限时会降级为「注入所有窗口」并打警告（行 906-919）。

### 2.3 源码点 2：IMS 只做鉴权、校验与结果翻译

```java
// frameworks/base/services/core/java/com/android/server/input/InputManagerService.java 行 869-893
    @Override // Binder call
    public boolean injectInputEventToTarget(InputEvent event, int mode, int targetUid) {
        if (!checkCallingPermission(android.Manifest.permission.INJECT_EVENTS,
                "injectInputEvent()", true /*checkInstrumentationSource*/)) {
            throw new SecurityException(
                    "Injecting input events requires the caller (or the source of the "
                            + "instrumentation, if any) to have the INJECT_EVENTS permission.");
        }
        // We are not checking if targetUid matches the callingUid, since having the permission
        // already means you can inject into any window.
        Objects.requireNonNull(event, "event must not be null");
        if (mode != InputEventInjectionSync.NONE
                && mode != InputEventInjectionSync.WAIT_FOR_FINISHED
                && mode != InputEventInjectionSync.WAIT_FOR_RESULT) {
            throw new IllegalArgumentException("mode is invalid");
        }

        final int pid = Binder.getCallingPid();
        final long ident = Binder.clearCallingIdentity();
        final boolean injectIntoUid = targetUid != Process.INVALID_UID;
        final int result;
        try {
            result = mNative.injectInputEvent(event, injectIntoUid,
                    targetUid, mode, INJECTION_TIMEOUT_MILLIS,
                    WindowManagerPolicy.FLAG_DISABLE_KEY_REPEAT);
        } finally {
            Binder.restoreCallingIdentity(ident);
        }
```

三个必须知道的细节：

1. **`INJECTION_TIMEOUT_MILLIS = 30 * 1000`**（行 322），是 Binder 侧等待上限，与输入 ANR 的 5s 完全无关。`WAIT_FOR_FINISHED` 下若应用 35s 不处理，返回 `TIMED_OUT` 并 `return false`（行 920-922）。
2. **`checkCallingPermission` 有同进程短路**：`Binder.getCallingPid() == Process.myPid()` 直接返回 true（行 2756-2758）。**这意味着 system_server 内部调用注入不需要任何权限**——这是设计给系统服务用的合法通道，也是「语音助手正确落点」的依据。
3. **`checkInstrumentationSource`**（行 2764-2782）：Instrumentation 场景下，即使调用进程本身没有权限，只要 instrumentation 的源有权限也放行，这是测试框架能工作的原因。

### 2.4 源码点 3：dispatcher 给事件打上「注入」烙印

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 4215-4238
InputEventInjectionResult InputDispatcher::injectInputEvent(const InputEvent* event,
                                                            std::optional<int32_t> targetUid,
                                                            InputEventInjectionSync syncMode,
                                                            std::chrono::milliseconds timeout,
                                                            uint32_t policyFlags) {
    nsecs_t endTime = now() + std::chrono::duration_cast<std::chrono::nanoseconds>(timeout).count();

    policyFlags |= POLICY_FLAG_INJECTED | POLICY_FLAG_TRUSTED;

    // For all injected events, set device id = VIRTUAL_KEYBOARD_ID. The only exception is events
    // that have gone through the InputFilter. ...
    int32_t resolvedDeviceId = VIRTUAL_KEYBOARD_ID;
    if (policyFlags & POLICY_FLAG_FILTERED) {
        resolvedDeviceId = event->getDeviceId();
    }
```

这两行决定了注入事件的身份，也决定了它和后文的每一个差异：

- **`POLICY_FLAG_INJECTED`**：事件不是用户产生，可被策略识别（例如某些安全场景拒绝）。
- **`POLICY_FLAG_TRUSTED`**：**直接绕过不可信触摸过滤**。这是「注入能点在遮挡层上」的原因，也是安全审计必须盯住它的原因。
- **`deviceId = VIRTUAL_KEYBOARD_ID`**：注入事件在应用侧看到的设备永远是虚拟键盘（除非经 InputFilter 转发），所以「按 deviceId 判断是不是真人操作」是不可靠的。

### 2.5 源码点 4：入队与三态等待

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 4370-4400
    InjectionState* injectionState = new InjectionState(targetUid);
    if (syncMode == InputEventInjectionSync::NONE) {
        injectionState->injectionIsAsync = true;
    }

    injectionState->refCount += 1;
    injectedEntries.back()->injectionState = injectionState;

    bool needWake = false;
    while (!injectedEntries.empty()) {
        needWake |= enqueueInboundEventLocked(std::move(injectedEntries.front()));
        injectedEntries.pop();
    }

    mLock.unlock();

    if (needWake) {
        mLooper->wake();
    }

    InputEventInjectionResult injectionResult;
    { // acquire lock
        std::unique_lock _l(mLock);

        if (syncMode == InputEventInjectionSync::NONE) {
            injectionResult = InputEventInjectionResult::SUCCEEDED;
        } else {
            for (;;) {
                injectionResult = injectionState->injectionResult;
                if (injectionResult != InputEventInjectionResult::PENDING) {
                    break;
                }

                nsecs_t remainingTimeout = endTime - now();
                if (remainingTimeout <= 0) {
                    injectionResult = InputEventInjectionResult::TIMED_OUT;
                    break;
                }

                mInjectionResultAvailable.wait_for(_l, std::chrono::nanoseconds(remainingTimeout));
            }
```

流程三段：**构造 `InjectionState`**（行 4370，携带 `targetUid` 挂到事件上，`NONE` 直接标 async）→ **入队**（行 4378-4381，`enqueueInboundEventLocked` 与真实事件共用 `mInboundQueue`（`InputDispatcher.h` 行 179）并唤醒 looper，**从这里开始注入事件与真按键没有区别**）→ **同步等待**（行 4390-4413，在 `mInjectionResultAvailable` 上等 `injectionResult != PENDING`，超时转 `TIMED_OUT`；`WAIT_FOR_FINISHED` 再等 `pendingForegroundDispatches` 归零，行 4415-4434）。

`targetUid` 的校验发生在选目标时：`verifyTargetedInjection`（行 523）在 `findFocusedWindowTargetsLocked`（行 1972）与触摸路径（行 2131 起）都会被调用，不匹配就返回 `TARGET_MISMATCH`。

### 2.6 源码点 5：注入事件会不会触发 ANR 统计

会，而且记在**被注入的那个应用**头上。注入事件入的是同一个 `mInboundQueue`，之后 `startDispatchCycleLocked` 照常 publish 并写 `waitQueue`、`mAnrTracker.insert`（行 3436），应用不 ack 时 `processAnrsLocked` 到点触发 `onAnrLocked`（行 5849），reason 形如 `Window xxx is not responding. Waited 5001ms for KeyEvent`；整个链路不检查 `POLICY_FLAG_INJECTED`。所以「用注入做健康检查」必须注意：**目标应用卡住时，自检脚本自己会把应用打成 ANR**，产线自检建议用 `NONE` 模式、不注入会阻塞的按键，或先确认应用响应正常。

### 2.7 源码点 6：另一条路——uinput 伪造设备

```cpp
// frameworks/native/services/inputflinger/tests/UinputDevice.cpp 行 35-58
void UinputDevice::init() {
    mDeviceFd = android::base::unique_fd(open("/dev/uinput", O_WRONLY | O_NONBLOCK | O_CLOEXEC));
    if (mDeviceFd < 0) {
        FAIL() << "Can't open /dev/uinput :" << strerror(errno);
    }

    struct uinput_user_dev device = {};
    strlcpy(device.name, mName, UINPUT_MAX_NAME_SIZE);
    device.id.bustype = BUS_USB;
    device.id.vendor = 0x01;
    device.id.product = 0x01;
    device.id.version = 1;

    ASSERT_NO_FATAL_FAILURE(configureDevice(mDeviceFd, &device));

    if (write(mDeviceFd, &device, sizeof(device)) < 0) {
        FAIL() << "Could not write uinput_user_dev struct into uinput file descriptor: "
               << strerror(errno);
    }

    if (ioctl(mDeviceFd, UI_DEV_CREATE)) {
        FAIL() << "Error in ioctl : UI_DEV_CREATE: " << strerror(errno);
    }
}
```

这是本基线源码树里**真实存在的 uinput 用法**（inputflinger 自己的测试工具）。事件通过 `injectEvent(type, code, value)`（行 60-74）直接 `write` 进设备节点。三个关键事实：

1. **权限由设备节点决定**：`/dev/uinput` 在 `system/core/rootdir/ueventd.rc` 行 55 是 `0660 uhid uhid`，普通应用与 `shell` 都打不开，只有 `uhid` 组（HAL 级）能写。所以「App 用 uinput 模拟点击」在权限模型上就不成立。
2. **对上层是「真设备」**：EventHub 会把它当成新插入的输入设备，`deviceId` 是真实的，`policyFlags` 不带 `POLICY_FLAG_INJECTED`，因此**不会绕过不可信触摸过滤**，也不会被注入审计识别。
3. **内核侧实现不在本基线源码树内**：`~/aosp/kernel-5.15` 只有 `Android.mk` 与 `emt1512bwq0/bwq1` 预编译目录，没有 `drivers/input`；uinput 驱动的具体实现**需核实**（标准 Linux 为 `drivers/input/misc/uinput.c`），本文只描述接口行为，不猜测内部。

### 2.8 源码点 7：测试框架只是 API 注入的外壳

```java
// frameworks/base/core/java/android/app/Instrumentation.java 行 1097-1118
    public void sendKeySync(KeyEvent event) {
        validateNotAppThread();
        // ... 补全 downTime/eventTime/source
        KeyEvent newEvent = new KeyEvent(event);
        newEvent.setTime(downTime, eventTime);
        newEvent.setSource(source);
        newEvent.setFlags(event.getFlags() | KeyEvent.FLAG_FROM_SYSTEM);
        InputManager.getInstance().injectInputEvent(newEvent,
                InputManager.INJECT_INPUT_EVENT_MODE_WAIT_FOR_FINISH);
    }
```

`UiAutomation.injectInputEvent`（行 751-779）则通过 `mUiAutomationConnection.injectInputEvent(event, sync, waitForAnimations)` 转发到持有 shell 身份的一端，最终仍落到 `InputManager.injectInputEvent`（转发实现**需核实**，但调用点已核实）。

`adb shell input` 在本基线已经不是 Java 命令：`frameworks/base/cmds/input/Android.bp` 里是 `sh_binary`，脚本内容只有 `cmd input "$@"`，真正实现是 `services/core/java/com/android/server/input/InputShellCommand.java`，它在行 112 / 181 / 533 三处调用 `InputManager.getInstance().injectInputEvent(...)`——按键用 `WAIT_FOR_FINISH`，组合键用 `ASYNC`。shell 之所以有权限，是因为 `frameworks/base/packages/Shell/AndroidManifest.xml` 行 161 声明了 `INJECT_EVENTS`。

### 2.9 三条路的对比

| 维度 | `injectInputEvent` | uinput 虚拟设备 | Instrumentation / UiAutomator |
|---|---|---|---|
| 权限 | `INJECT_EVENTS`（signature）或同进程 | `/dev/uinput` 0660 `uhid` | 外壳身份（shell / instrumentation） |
| 事件身份 | `POLICY_FLAG_INJECTED \| TRUSTED`，`VIRTUAL_KEYBOARD_ID` | 真实设备 id，无注入标记 | 同 API 注入 |
| 是否绕过不可信触摸过滤 | 是 | 否 | 是 |
| 是否计入 ANR | 是，记在目标应用 | 是，同真实设备 | 是 |
| 可被 InputFilter 观察 | 可以 | 可以 | 可以 |
| 典型用途 | 语音点按、产线自检 | HAL/驱动自测、故障注入 | 自动化测试 |

### 2.10 端到端时序

```mermaid
sequenceDiagram
    participant APP as 调用方
    participant IM as InputManager
    participant IMS as InputManagerService
    participant JNI as nativeInjectInputEvent
    participant ID as InputDispatcher
    participant WIN as 目标窗口

    APP->>IM: injectInputEvent event mode targetUid
    IM->>IMS: injectInputEventToTarget Binder 调用
    IMS->>IMS: checkCallingPermission INJECT_EVENTS
    IMS->>JNI: injectInputEvent 带 timeout 30000ms
    JNI->>ID: injectInputEvent 带 syncMode
    ID->>ID: 打 POLICY_FLAG_INJECTED 与 TRUSTED
    ID->>ID: enqueueInboundEventLocked
    ID->>WIN: 按焦点或触摸命中分发
    WIN-->>ID: finished 回执
    ID-->>IMS: injectionResult
    IMS-->>APP: true 或 false
```

---

## 三、原生能力边界

### 3.1 能做到的

原生能做六件事，其中前四项在应用处理器可达范围内：应用/系统服务注入（`InputManager.java` 行 1140，需 `INJECT_EVENTS` 或同进程）；三档同步语义（aidl 行 27/32/35，异步、等受理、等处理完）；限定目标 uid（行 1140 + `verifyTargetedInjection` 行 523，防误注到其它窗口）；注入被当作真实事件（行 4228 打标记、行 4378 入队，因而参与焦点、ANR、InputFilter）；内核级伪造设备（`ueventd.rc` 行 55 + `UinputDevice.cpp` 行 36-57，需 `uhid` 组）；只观察不注入（`MONITOR_INPUT` 行 6273-6274，spy window 看得到但改不了）。

### 3.2 做不到的

普通应用注入（权限 signature，`AndroidManifest.xml` 行 3988-3990）；注入时伪造真实设备 id（行 4236 强制改 `VIRTUAL_KEYBOARD_ID`）；用注入绕过锁屏（锁屏窗口无焦点，走正常分发即被丢弃）；应用自建 uinput 设备（`ueventd.rc` 行 55 限 `uhid` 组）；注入不计入 ANR（行 3436、行 5849，与真实事件同路径）；用注入伪装用户操作过合规认证（行 4228 的 `POLICY_FLAG_INJECTED` 可被策略识别）。

### 3.3 为什么边界画在这里

注入的本质是**把「用户意图」和「程序意图」混在一条管线上**。AOSP 的处理是：允许特权方注入，但**永远打标记**（`INJECTED`）、**固定设备身份**（虚拟键盘）、**走同一条分发与超时逻辑**。这样安全策略可以事后识别、ANR 归因不会错乱、不可信触摸过滤不会被无声绕过。uinput 之所以被排除在应用之外，是因为它绕过了整个标记体系——一旦开放，任何应用都能伪装成物理键盘。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：语音点按的实现路径

| 方案 | 做法 | 权限门槛 | 可审计 | 风险 | 结论 |
|---|---|---|---|---|---|
| A 系统服务内注入 | system_server 内调 `injectInputEvent` | 同进程免鉴权 | 可 | 中，等于开了后门 | **推荐** |
| B 平台签名 App 注入 | 声明 `INJECT_EVENTS` | 平台签名 | 弱，应用可替换 | 中 | 仅配合 A 用 |
| C uinput | 伪造设备 | `uhid` 组 | 不可 | 高 | 不用于产品 |
| D 无障碍服务 | `performAction` | 无障碍授权 | 可 | 低但能力受限 | 兜底 |

选 **A 为主，D 为兜底**；B 只在系统服务不可达时临时用；C 明确不用于量产语音功能。

### 4.2 方案对比二：系统侧闸门放在哪

| 位置 | 能校验什么 | 改动量 | 风险 |
|---|---|---|---|
| `InputManagerService.injectInputEventToTarget` | 调用 uid、频率、焦点存在性 | 小 | 低，所有注入统一收口 |
| `InputDispatcher.injectInputEvent` | 事件内容、目标 uid | 中 | 中，native 侧拿不到调用者 |
| 语音应用自身 | 业务语义 | 0 | 高，可被绕过 |

选 **IMS 收口**：它是所有注入的必经点，且能拿到 `Binder.getCallingUid()`。

### 4.3 选定架构

```mermaid
graph TD
    VOICE[语音助手] -->|Binder| SVC[CarVoiceService 系统服务]
    SVC --> GUARD[CarInjectPolicy 校验]
    GUARD -->|通过| API[InputManager injectInputEvent]
    GUARD -->|拒绝| DROP[记录并返回 false]
    API --> IMS[InputManagerService]
    IMS --> AUDIT[系统侧审计日志]
    IMS --> DISP[InputDispatcher]
    PROP[persist.sys.ims.demo.inject 属性] --> GUARD
```

### 4.4 影响面分析

安全面新增一个注入入口（高风险，靠 uid 白名单 + 频率限制 + 锁屏拒绝缓解）；输入分发不变（不碰 dispatcher）；ANR 面注入可能引发目标应用 ANR（中风险，只用 `WAIT_FOR_RESULT` 且限频）；性能面每次多一次权限检查与属性读取（低风险，属性按值缓存，见 5.2）；回退面属性关闭即拒绝一切注入（见第九章）。

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.ims.demo.inject.enable` | 0 | 1 开启系统侧注入闸门 |
| `persist.sys.ims.demo.inject.uids` | 空 | 允许注入的 uid，逗号分隔 |
| `persist.sys.ims.demo.inject.rate` | 10 | 每秒最多注入次数 |
| `persist.sys.ims.demo.inject.require_focus` | 1 | 1 表示无焦点窗口时拒绝 |
| `persist.sys.ims.demo.inject.audit` | 1 | 1 表示每次注入都记日志 |

### 5.2 新增 `CarInjectPolicy.java`（可编译）

放在 `frameworks/base/services/core/java/com/android/server/input/CarInjectPolicy.java`，被 `InputManagerService` 调用。

```java
package com.android.server.input;

import android.os.SystemClock;
import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.Slog;

import java.util.Arrays;
import java.util.HashSet;
import java.util.Set;

/** IMS Demo 06：系统侧注入闸门。默认关闭，关闭时完全等价原生。 */
final class CarInjectPolicy {
    private static final String TAG = "CarInject";
    private static final String PROP_ENABLE = "persist.sys.ims.demo.inject.enable";
    private static final String PROP_UIDS = "persist.sys.ims.demo.inject.uids";
    private static final String PROP_RATE = "persist.sys.ims.demo.inject.rate";
    private static final String PROP_FOCUS = "persist.sys.ims.demo.inject.require_focus";
    private static final String PROP_AUDIT = "persist.sys.ims.demo.inject.audit";

    private String mRawUids = "";
    private Set<String> mUids = new HashSet<>();
    private long mWindowStart;
    private int mWindowCount;
    private long mLastRejectLogAt;

    /** 返回 null 表示放行，否则返回拒绝原因（同时写入审计日志）。 */
    String check(int callingUid, boolean hasFocusedWindow) {
        if (!SystemProperties.getBoolean(PROP_ENABLE, false)) {
            return null; // 未启用：完全交回原生
        }
        refreshUids();
        if (!mUids.contains(String.valueOf(callingUid))) {
            return reject(callingUid, "uid not allowed");
        }
        if (SystemProperties.getBoolean(PROP_FOCUS, true) && !hasFocusedWindow) {
            return reject(callingUid, "no focused window");
        }
        final int rate = Math.max(1, SystemProperties.getInt(PROP_RATE, 10));
        final long now = SystemClock.uptimeMillis();
        if (now - mWindowStart >= 1000) {
            mWindowStart = now;
            mWindowCount = 0;
        }
        if (++mWindowCount > rate) {
            return reject(callingUid, "rate limit " + rate + "/s");
        }
        if (SystemProperties.getBoolean(PROP_AUDIT, true)) {
            Slog.i(TAG, "inject allowed uid=" + callingUid + " n=" + mWindowCount);
        }
        return null;
    }

    private String reject(int uid, String why) {
        final long now = SystemClock.uptimeMillis();
        if (now - mLastRejectLogAt > 1000) {
            mLastRejectLogAt = now;
            Slog.w(TAG, "inject denied uid=" + uid + " reason=" + why);
        }
        return why;
    }

    private void refreshUids() {
        final String raw = SystemProperties.get(PROP_UIDS, "");
        if (raw.equals(mRawUids)) {
            return;
        }
        mRawUids = raw;
        mUids = new HashSet<>();
        if (TextUtils.isEmpty(raw)) {
            return;
        }
        mUids.addAll(Arrays.asList(raw.split(",")));
    }
}
```

设计要点：

1. **默认关闭且第一行返回 null**：关闭时零开销、零行为变化，满足 I7 回退等价。
2. **`require_focus` 默认 1**：无焦点窗口时注入必然 `FAILED`（dispatcher 会丢事件），提前拒绝能省一次跨进程调用，也能防止「盲注」。
3. **频率用滑动窗口的简化版（秒桶）**：实现简单、无锁外状态；`mWindowCount` 只在 IMS 的 Binder 线程池里被访问，但严格来说多线程会有竞争，量产应改为 `AtomicInteger` 或加锁——注释里写明这一点比假装线程安全更重要。
4. **拒绝日志限流**：`mLastRejectLogAt` 每秒最多一条，防止恶意调用打爆日志。

### 5.3 补丁一：IMS 收口

```diff
--- a/frameworks/base/services/core/java/com/android/server/input/InputManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/input/InputManagerService.java
@@ 行 869-883 injectInputEventToTarget 鉴权之后 @@
         if (mode != InputEventInjectionSync.NONE
                 && mode != InputEventInjectionSync.WAIT_FOR_FINISHED
                 && mode != InputEventInjectionSync.WAIT_FOR_RESULT) {
             throw new IllegalArgumentException("mode is invalid");
         }
+        // IMS Demo 06：系统侧注入闸门（persist.sys.ims.demo.inject.enable 控制）
+        // 未启用时 check 返回 null，行为与原生完全一致
+        final String denied = mCarInjectPolicy.check(
+                Binder.getCallingUid(), hasFocusedWindowForInjection());
+        if (denied != null) {
+            Slog.w(TAG, "Inject denied for uid=" + Binder.getCallingUid() + ": " + denied);
+            return false;
+        }

         final int pid = Binder.getCallingPid();
```

配套的 `hasFocusedWindowForInjection` 走 `WindowManagerInternal` 的公开内部接口：

```java
// 同文件，新增私有方法
    private boolean hasFocusedWindowForInjection() {
        final WindowManagerInternal wmi = LocalServices.getService(WindowManagerInternal.class);
        // WindowManagerInternal.java 行 435 getFocusedWindowToken
        return wmi != null && wmi.getFocusedWindowToken() != null;
    }
```

以及类成员：`private final CarInjectPolicy mCarInjectPolicy = new CarInjectPolicy();`

**为什么不用 `InputDispatcher` 侧拦**：dispatcher 只能看到事件与目标，拿不到调用者的 uid；而「谁在注入」恰恰是合规审计最重要的一列。

### 5.4 补丁二：native 侧审计（可选，只读）

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
@@ 行 4226-4232 @@
     nsecs_t endTime = now() + std::chrono::duration_cast<std::chrono::nanoseconds>(timeout).count();
 
     policyFlags |= POLICY_FLAG_INJECTED | POLICY_FLAG_TRUSTED;
+    // IMS Demo 06：只读审计，记录真正进入 dispatcher 的注入事件
+    if (property_get_bool("persist.sys.ims.demo.inject.audit", false)) {
+        ALOGI("imsDemo inject type=%d sync=%d timeout=%lldms targetUid=%d",
+              event->getType(), syncMode, (long long)timeout.count(),
+              targetUid ? *targetUid : -1);
+    }
```

这段能证明「IMS 放行」与「dispatcher 实际收到」是否一致——如果 IMS 日志有、这里没有，说明事件在 JNI 之前就失败了。

### 5.5 语音助手侧调用示例（可编译）

```java
// 平台签名应用，或运行在 system_server 内的服务
public final class VoiceTapClient {
    /** 只点当前焦点窗口，等系统确认受理；返回 false 时不要重试风暴。 */
    public static boolean tap(float x, float y, int targetUid) {
        final long now = SystemClock.uptimeMillis();
        final MotionEvent down = MotionEvent.obtain(now, now, MotionEvent.ACTION_DOWN,
                x, y, 1.0f, 20f, 0, 1f, 1f, 0, 0,
                InputDevice.SOURCE_TOUCHSCREEN, 0);
        final MotionEvent up = MotionEvent.obtain(now, now + 40, MotionEvent.ACTION_UP,
                x, y, 0f, 20f, 0, 1f, 1f, 0, 0,
                InputDevice.SOURCE_TOUCHSCREEN, 0);
        boolean ok = false;
        try {
            ok = InputManager.getInstance().injectInputEvent(down,
                    InputManager.INJECT_INPUT_EVENT_MODE_WAIT_FOR_RESULT, targetUid)
                    && InputManager.getInstance().injectInputEvent(up,
                    InputManager.INJECT_INPUT_EVENT_MODE_WAIT_FOR_RESULT, targetUid);
        } finally {
            down.recycle();
            up.recycle();
        }
        return ok;
    }
}
```

三个约束必须写进设计文档：**`targetUid` 必须传焦点窗口的 ownerUid**（否则可能注到别的窗口）；**只用 `WAIT_FOR_RESULT`**（`WAIT_FOR_FINISHED` 会把语音响应拖到几百毫秒）；**down/up 必须成对**（只注入 down 会留下悬挂触点，后续真实触摸会被当成多指）。

### 5.6 为什么不用 uinput 做语音点按

即使把设备节点权限放开给语音服务，仍有三条不可接受：**无法审计**（无 `POLICY_FLAG_INJECTED`，系统分不清真人按键与程序伪造）；**绕不过不可信触摸过滤**（它是真设备，会被遮挡层规则拦住，车机上更不稳定）；**设备生命周期复杂**（创建/销毁触发 EventHub 重新扫描，抖动时短暂丢真实设备事件）。结论：uinput 只用于测试与 HAL 自测，产品功能走 5.3 的系统侧闸门。

---

## 六、集成与编译

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品名>-userdebug

# 5.2 与 5.3：framework services
m services -j16
# 5.4：可选，仅审计
m libinputflinger -j16

adb root && adb remount
adb push out/target/product/<产品>/system/framework/services.jar /system/framework/
adb shell rm -rf /system/framework/oat/arm64/services.*
adb push out/target/product/<产品>/system/lib64/libinputflinger.so /system/lib64/
adb shell stop && adb start
```

厂商适配点：

- `CarInjectPolicy` 与 `InputManagerService` 同包，包可见即可；若车厂把 IMS 定制到 vendor，需同步平移 5.3 的调用点；
- 需要 `import android.view.WindowManagerInternal;` 与 `com.android.server.LocalServices`（IMS 已依赖 `LocalServices`，无需改 `Android.bp`）；
- 语音服务的 uid 通常是固定的系统 uid，务必用 `adb shell dumpsys package <pkg> | grep userId` 核实后再写进 `inject.uids`。

---

## 七、验证方法

### 7.1 先确认原生三条路可用

```bash
# shell 有 INJECT_EVENTS，可直接验证 API 注入链路
adb shell input keyevent 26
adb shell input tap 500 500

# 看 dispatcher 是否收到（需先开 5.4 的审计）
adb logcat -s InputDispatcher | grep "imsDemo inject"
```

### 7.2 验证闸门

```bash
adb shell setprop persist.sys.ims.demo.inject.enable 1
adb shell setprop persist.sys.ims.demo.inject.uids "2000"      # shell
adb shell setprop persist.sys.ims.demo.inject.rate 3
adb logcat -s CarInject | grep inject

# 4 次连续注入，第 4 次应被限流
adb shell input keyevent 26; adb shell input keyevent 26
adb shell input keyevent 26; adb shell input keyevent 26
```

预期：前 3 次 `inject allowed`，第 4 次 `inject denied ... rate limit 3/s`，且 `input keyevent` 返回后无事件送达。

### 7.3 验证锁屏/无焦点拦截

```bash
adb shell input keyevent 26          # 熄屏
adb shell dumpsys input | grep -A2 "FocusedWindows"   # 应为 <none>
adb shell input keyevent 26          # 应被 no focused window 拒绝
```

### 7.4 数据口径

I1 取 `input keyevent` 返回码加目标 App 日志，成功率须为 1；I2 取注入前后 `SystemClock.uptimeMillis` 差，P95 ≤ 50ms；I3 比对目标 App 收到的 `KeyEvent`/`MotionEvent` 与预期窗口；I4 数 `CarInject inject denied` 条数，非白名单 uid 必须全拒；I5 比对 `inject allowed` 与 dispatcher 审计是否一一对应；I6 在锁屏期间查 `FocusedWindows` 与拒绝日志，成功注入次数须为 0。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| `SecurityException: requires INJECT_EVENTS` | 调用方无权限 | 看 uid 与被调进程 | 平台签名、或改走系统服务 |
| 返回 false 但无异常 | `TARGET_MISMATCH` / `FAILED` / `TIMED_OUT` 被吞 | 开 `InputDispatcher` 日志看 `injectInputEvent - Finished with result` | 检查 `targetUid` 与焦点是否一致 |
| 注入成功但界面无反应 | 焦点窗口 `PAUSE_DISPATCHING` | `dumpsys input` 看窗口 `inputConfig` | 等转场结束再注入 |
| 第 N 次开始全部失败 | 触发 `inject.rate` 限流 | `logcat -s CarInject` | 调整 `rate` 或降低重试频率 |
| 锁屏时注入被拒 | `require_focus=1` 且无焦点窗口 | `dumpsys input` 的 `FocusedWindows` | 属预期，不要放开 |
| 编译报找不到 `WindowManagerInternal` | 未 import 或不在 system_server 编译域 | 编译错误行号 | 加 import，确认在 `services` 模块 |
| `adb shell input` 无效果 | 无焦点 / 被闸门拦 | `logcat -s CarInject` | 先点亮屏幕并确认焦点 |
| 注入导致目标应用 ANR | 注入事件走真实分发 | `am_anr` 的 reason | 改用 `WAIT_FOR_RESULT` 并降频 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 后门被滥用 | 高 | 任何拿到白名单 uid 的进程都能注入 | uid 白名单最小化 + 频率限制 + 审计 |
| 注入到错误窗口 | 高 | 未指定 `targetUid` | 强制传焦点窗口 ownerUid |
| 锁屏绕过 | 高 | 若放开 `require_focus` | 保持默认 1，并单独校验 keyguard |
| ANR 归因错乱 | 中 | 注入事件记在目标应用 | 审计日志里标注注入来源 |
| uinput 误用 | 高 | 无注入标记、可伪装物理键 | 产品禁止使用，仅测试 |
| 属性误配 | 中 | `uids` 写错导致全拒或全放 | 启动时打印生效配置 |

回退：

```bash
# 1) 立即关闭闸门（此后注入回到原生行为，仍受 INJECT_EVENTS 限制）
adb shell setprop persist.sys.ims.demo.inject.enable 0
adb shell setprop persist.sys.ims.demo.inject.audit 0

# 2) 确认：非白名单 uid 与白名单 uid 的注入结果应一致（都按原生权限判断）
adb logcat -s CarInject     # 应无输出

# 3) 彻底回退
adb push <原版>/services.jar /system/framework/ && adb reboot
```

硬要求：`enable` 为 0 时 `check` 第一行返回 null，`InputManagerService` 不产生任何额外日志与分支，**行为与原生逐字节一致**。

---

## 十、延伸问答

### Q1：`INJECT_EVENTS` 和 `INJECT_INPUT_EVENT` 有什么区别？

**考点**：是否分得清「权限」与「模式常量」。

**答案**：
- `INJECT_EVENTS` 是**权限**，`protectionLevel="signature"`（`AndroidManifest.xml` 行 3988-3990），决定「谁能注入」。
- 没有名为 `INJECT_INPUT_EVENT` 的权限。容易混淆的是 `InputManager.INJECT_INPUT_EVENT_MODE_ASYNC` / `..._WAIT_FOR_RESULT` / `..._WAIT_FOR_FINISH`（`InputManager.java` 行 225 / 235 / 244），它们是**同步模式常量**，决定「等到哪一步返回」。
- 另一条容易混的是 `MONITOR_INPUT`（行 6273-6274，`signature|recents`），它给 spy window 用，只能**观察**事件流，不能修改或注入。
- **加分项**：`checkCallingPermission` 有同进程短路（`InputManagerService` 行 2756-2758），所以 system_server 内部注入既不需要 `INJECT_EVENTS`，也不需要任何声明——这是「把闸门放在系统服务里」的合法性来源。

### Q2：注入的事件会被当成真实用户操作吗？

**考点**：事件标记体系。

**答案**：
- 是也不是。它走同一条分发路径（`enqueueInboundEventLocked`，行 4378），因此**参与焦点、超时、InputFilter**；但它带 `POLICY_FLAG_INJECTED`（行 4228），策略层可识别。
- 设备 id 被强制改为 `VIRTUAL_KEYBOARD_ID`（行 4236），应用侧无法用它冒充物理键盘。
- `POLICY_FLAG_TRUSTED` 让它**绕过不可信触摸过滤**，所以「能点在遮挡层上」是它的特性，也是风险点。
- **加分项**：正因为带标记，「用注入通过 CTS 的用户操作校验」是行不通的；反过来，任何「判断是否真人操作」的逻辑不能只看事件是否存在，必须看 `FLAG_INJECTED`。

### Q3：uinput 和 `injectInputEvent` 到底差在哪？

**考点**：用户态注入 vs 内核设备。

**答案**：
- 权限：`/dev/uinput` 是 `0660 uhid uhid`（`ueventd.rc` 行 55），普通应用与 shell 都打不开；API 注入只需 `INJECT_EVENTS`。
- 身份：uinput 事件对上层是真实设备（真实 deviceId、无注入标记），API 注入固定虚拟键盘 + `INJECTED|TRUSTED`。
- 审计：uinput 无法从事件本身区分真伪；API 注入可被系统日志完整记录。
- 生命周期：uinput 创建/销毁设备会触发 EventHub 重新扫描，抖动时会短暂影响真实设备；API 注入无此问题。
- **加分项**：uinput 的正确用途是「给输入子系统造一个可控的输入源」做测试，`UinputDevice.cpp` 就是 inputflinger 自己的测试工具；不要拿它做产品功能。

### Q4：语音助手点按怎么做才合规？

**考点**：系统侧收口 + 最小权限。

**答案**：
- **落点在 system_server**：`Binder.getCallingPid() == Process.myPid()` 时 `checkCallingPermission` 直接放行（行 2756-2758），不需要给语音应用授 `INJECT_EVENTS`。
- **闸门放 IMS**：它能看到调用 uid（5.3），是唯一能对「谁在注入」做校验的位置；dispatcher 只看得到事件。
- **必须传 `targetUid`**：否则事件会按焦点分发到任意窗口，车机上可能点到仪表。
- **只用 `WAIT_FOR_RESULT`**：`WAIT_FOR_FINISHED` 要等应用处理完，语音场景时延不可接受。
- **加分项**：注入事件会参与 ANR 统计（行 3436），所以「用注入做健康检查」要先确认应用响应，否则自检脚本会把应用打成 ANR。

### Q5：怎么证明一次注入真的到达了目标窗口？

**考点**：三层证据链。

**答案**：
- 第一层：`InputManager.injectInputEvent` 返回值。只有 `WAIT_FOR_RESULT` 及以上才有意义，`NONE` 永远返回 true（行 4393-4394）。
- 第二层：IMS 侧日志（5.3 的 `inject allowed`）与 dispatcher 侧日志（5.4 的 `imsDemo inject`）成对出现，说明事件确实进了 `inbound`。
- 第三层：目标应用侧打点或 `dumpsys input` 的 `RecentQueue` 里出现该事件（`dumpDispatchStateLocked` 行 5380-5390 输出 `RecentQueue`），说明已分发。
- `TARGET_MISMATCH` 说明 `targetUid` 与焦点窗口不一致（`verifyTargetedInjection` 行 523），这是「注入成功但点错窗口」的唯一可靠信号。
- **加分项**：如果三层都有、界面仍无反应，查窗口是否 `PAUSE_DISPATCHING`（`findFocusedWindowTargetsLocked` 行 1976-1980）——事件被排队而不是被丢弃。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
