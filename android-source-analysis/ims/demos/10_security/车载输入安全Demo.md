# Demo 10：车载输入安全（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/05_focus_target`、`ims/09_injection_keymap` ｜ 相关：`ims/demos/04_focus_policy`、`ims/demos/09_hotplug`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 一句话摘要：**车载输入安全要回答四个问题：谁能注入、什么状态允许什么输入、输入落到哪块屏、出了事怎么审计。** AOSP 只解决了第一个（`INJECT_EVENTS` 是 `signature`），AAOS 的 `CarUxRestrictions` 解决的是「App 能不能显示」而不是「触摸能不能进分发」，所以行车禁触摸必须自己在 InputDispatcher 补位。本 Demo 给出「权限 + 状态 + 目标 + 审计」四层框架，并明确本基线确实包含并打包了 CarService。

---

## 一、场景与需求

### 1.1 手机：输入安全的默认模型

| 威胁 | AOSP 的答案 | 是否足够 |
|---|---|---|
| 普通 App 模拟点击 | `INJECT_EVENTS` 为 `signature` | 够，第三方装不了 |
| 无障碍服务注入 | 系统签名 + `INJECT_EVENTS` | 够，但有合法注入 |
| 恶意窗口偷按键 | 焦点窗口 + 触摸目标分离 | 够，见 Demo 04 |
| 录屏/截屏偷内容 | WMS `FLAG_SECURE` | 与输入无关 |

手机上的输入安全主要是「权限边界」；车机多了「行驶状态」和「多屏隔离」两个维度。

### 1.2 车机 / DVR：四类特殊需求

| 需求 | 现实场景 | 失败后果 |
|---|---|---|
| 行车中禁止触摸 | 驾驶员在 80km/h 点中控 | 分心，功能安全风险 |
| 主驾屏与副驾屏隔离 | 副驾看电影，主驾看导航 | 触摸/按键串屏 |
| 全局按键权限 | 方向盘 KEYCODE_MEDIA_* | 第三方 App 抢方向盘键 |
| 防注入 | 第三方 App 用 `input tap` 点「同意」 | 权限绕过、误授权 |

### 1.3 痛点：五种「以为防住了」

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 在 App 里丢弃 MotionEvent | 事件仍进分发队列，焦点/统计已变 | 过滤太晚，见 2.4 |
| 用 `CarUxRestrictions` 禁触摸 | 限制生效但触摸照样能点 | 它约束 App 显示，不约束 InputDispatcher |
| 以为 `INJECT_EVENTS` 挡住 shell | `adb shell input tap` 仍生效 | Shell 在 `packages/Shell` 里声明了该权限 |
| 只按 `displayId` 隔离 | 注入 MotionEvent 可伪造 displayId | 注入路径要单独校验 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| S1 | 行车触摸拦截率 | 行驶态下触摸事件被丢弃数 / 总数 | 100% |
| S2 | 停车可用性 | 停车态触摸成功率 | 100% |
| S3 | 按键白名单准确率 | 允许键通过数 / 应通过数 | 100% |
| S4 | 注入拦截率 | 非系统注入被丢弃数 / 总数 | 100% |
| S5 | 跨屏零串扰 | 副驾触摸落到主驾窗口次数 | 0 |
| S6 | 审计完整性 | 每次丢弃都有计数与最近一条原因 | 100% |
| S7 | 回退等价 | 关闭属性后与基线逐项一致 | 100% |
| S8 | 时延增量 | 开/关策略的触摸 P99 差值 | ≤ 0.2ms |

S1 与 S2 必须同时成立：只证明「行车能拦」不够，还要证明「停车能放」，否则就是功能被砍掉。

### 1.5 一句话结论

**权限层用 `INJECT_EVENTS` + `DISABLE_INPUT_DEVICE` 的 `signature` 守住入口；状态层用 `CarDrivingStateManager` 或整车属性给出 driving；目标层用 `displayId` 把主副驾分开；执行层在 `InputDispatcher` 统一清 `POLICY_FLAG_PASS_TO_USER` 并计数。`CarUxRestrictions` 只能作为「哪些屏该受限」的输入，不能当作输入拦截器。**

---

## 二、AOSP 原生实现全景

### 2.1 两条链：正常输入与注入

```mermaid
graph TD
    DEV[触摸屏或方向盘] --> DISP[InputDispatcher enqueueInboundEventLocked]
    INJ[系统应用 injectInputEvent] --> IMS[InputManagerService 权限检查]
    IMS --> NAT[InputDispatcher injectInputEvent 置 INJECTED 与 TRUSTED]
    NAT --> DISP
    DISP --> POL[interceptKey 或 interceptMotion 队列前策略]
    POL --> GATE[PASS_TO_USER 决定丢弃]
    GATE -->|放行| TGT[指针按触摸目标 其余按焦点目标]
    GATE -->|丢弃| DROP[DropReason POLICY 行 816]
    TGT --> APP[窗口 InputChannel]
    DROP --> AUDIT[dumpsys input 与日志]
```

正常输入与注入在 `InputDispatcher` 汇合；**注入多两个标记 `INJECTED|TRUSTED`**，这两个标记决定了策略分支（见 2.4）。

### 2.2 源码点一：Java 鉴权是第一道门

```java
// frameworks/base/services/core/java/com/android/server/input/InputManagerService.java 行 864-927 节选
public boolean injectInputEvent(InputEvent event, int mode) {
    return injectInputEventToTarget(event, mode, Process.INVALID_UID);
}
public boolean injectInputEventToTarget(InputEvent event, int mode, int targetUid) {
    if (!checkCallingPermission(android.Manifest.permission.INJECT_EVENTS,
            "injectInputEvent()", true /*checkInstrumentationSource*/)) {
        throw new SecurityException("Injecting input events requires INJECT_EVENTS"); // 行 873
    }
    // 有权限即视为可注入任意窗口，不校验 targetUid 与 callingUid 的关系
    final int pid = Binder.getCallingPid();
    final long ident = Binder.clearCallingIdentity();
    final boolean injectIntoUid = targetUid != Process.INVALID_UID;
    try {
        result = mNative.injectInputEvent(event, injectIntoUid, targetUid, mode,
                INJECTION_TIMEOUT_MILLIS, WindowManagerPolicy.FLAG_DISABLE_KEY_REPEAT); // 行 890
    } finally {
        Binder.restoreCallingIdentity(ident);
    }
    switch (result) {
        case InputEventInjectionResult.SUCCEEDED: return true;
        case InputEventInjectionResult.TARGET_MISMATCH:
            if (checkCallingPermission(android.Manifest.permission.INJECT_EVENTS,
                    "injectInputEvent-target-mismatch-fallback")) {
                return injectInputEventToTarget(event, mode, Process.INVALID_UID); // 行 913 回退
            }
            throw new IllegalArgumentException("Targeted injection mismatch");
        default: return false;
    }
}
```

`INJECT_EVENTS` 是 `signature`（`frameworks/base/core/res/AndroidManifest.xml` 行 3988-3990），普通第三方 App 拿不到，所以「只允许系统签名应用注入」在 AOSP 里**已经成立**。真正要补的是两个口子：**shell/root** 和 **`TARGET_MISMATCH` 回退**。`packages/Shell/AndroidManifest.xml` 行 161 明确声明了 `INJECT_EVENTS`，所以 `adb shell input tap` 能注入；行 904-914 的回退会在定向注入失败时改成「注入所有窗口」，车机上应评估关闭。

### 2.3 源码点二：Native 入口与队列前策略

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 4228-4314 节选
policyFlags |= POLICY_FLAG_INJECTED | POLICY_FLAG_TRUSTED;            // 行 4228
int32_t resolvedDeviceId = VIRTUAL_KEYBOARD_ID;
if (policyFlags & POLICY_FLAG_FILTERED) {
    resolvedDeviceId = event->getDeviceId();
}
...
if (isKeyEvent) {
    KeyEvent keyEvent;
    initializeKeyEvent(&keyEvent, event);
    if (!(policyFlags & POLICY_FLAG_FILTERED)) {
        mPolicy->interceptKeyBeforeQueueing(&keyEvent, /*byref*/ policyFlags); // 行 4270
    }
    ...
} else {
    if (!(policyFlags & POLICY_FLAG_FILTERED)) {
        mPolicy->interceptMotionBeforeQueueing(displayId, eventTime, /*byref*/ policyFlags); // 行 4309
    }
}
```

所有注入事件都带 `INJECTED|TRUSTED`，设备 id 统一改成 `VIRTUAL_KEYBOARD_ID`（经过 InputFilter 的除外）。这两个标记直接决定 JNI 分支：TRUSTED 让按键走 WMS 的 `interceptKeyBeforeQueueing`；注入触摸因为带 INJECTED，在 JNI 里走 else 分支，**亮屏时直接放行，不问 WMS**。

### 2.4 源码点三：触摸为什么没有策略钩子

```cpp
// frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp 行 1216-1297 节选
void NativeInputManager::interceptKeyBeforeQueueing(const KeyEvent* keyEvent,
        uint32_t& policyFlags) {
    bool interactive = mInteractive.load();
    if (interactive) policyFlags |= POLICY_FLAG_INTERACTIVE;
    if ((policyFlags & POLICY_FLAG_TRUSTED)) {
        jint wmActions = env->CallIntMethod(mServiceObj,
                gServiceClassInfo.interceptKeyBeforeQueueing, keyEventObj, policyFlags); // 行 1234
        handleInterceptActions(wmActions, when, policyFlags);                    // 行 1251
    } else if (interactive) {
        policyFlags |= POLICY_FLAG_PASS_TO_USER;
    }
}

void NativeInputManager::interceptMotionBeforeQueueing(const int32_t displayId, nsecs_t when,
        uint32_t& policyFlags) {
    bool interactive = mInteractive.load();
    if (interactive) policyFlags |= POLICY_FLAG_INTERACTIVE;
    if ((policyFlags & POLICY_FLAG_TRUSTED) && !(policyFlags & POLICY_FLAG_INJECTED)) {
        if (policyFlags & POLICY_FLAG_INTERACTIVE) {
            policyFlags |= POLICY_FLAG_PASS_TO_USER;                             // 行 1268
        } else {
            jint wmActions = env->CallIntMethod(mServiceObj,
                    gServiceClassInfo.interceptMotionBeforeQueueingNonInteractive,
                    displayId, when, policyFlags);                               // 行 1275
            handleInterceptActions(wmActions, when, policyFlags);
        }
    } else if (interactive) {
        policyFlags |= POLICY_FLAG_PASS_TO_USER;                                 // 行 1283
    }
}
```

这是本文最重要的一段：**亮屏时触摸事件无条件 `PASS_TO_USER`**，WMS 的 `interceptMotionBeforeQueueingNonInteractive` 只在息屏/非交互时被调用（`PhoneWindowManager.java` 行 4274）。所以「行车中禁止触摸」在 AOSP 没有任何现成钩子，`CarUxRestrictions` 也不在 InputDispatcher 里；必须改 native，或在 `InputFilter` 里挡。

### 2.5 源码点四：丢弃判定与注入结果

`InputDispatcher::dispatchOnceInnerLocked` 在行 816-820 做最终判定：`if (!(policyFlags & POLICY_FLAG_PASS_TO_USER)) dropReason = DropReason::POLICY;`。事件仍会被 dequeue，只是不投递；行 1692-1695 把 `POLICY` 丢弃的注入结果记为 `SUCCEEDED`，所以 `injectInputEvent` 返回 true 但 UI 没反应是正常现象。目标选择上，触摸走 `findTouchedWindowTargetsLocked`（行 1707-1709），按键走 `findFocusedWindowTargetsLocked`（行 1712-1713）；定向注入用 `targetUid` 与窗口 `ownerUid` 比对（行 523-539）。

### 2.6 源码点五：AAOS 的行车状态与 UX 限制

```java
// packages/services/Car/service/src/com/android/car/CarDrivingStateService.java 行 411-444 节选
private int inferDrivingStateLocked() {
    if (isVehicleKnownToBeParkedLocked()) {
        return CarDrivingStateEvent.DRIVING_STATE_PARKED;               // 行 430
    }
    if (mLastSpeedTimestamp == NOT_RECEIVED) {
        return CarDrivingStateEvent.DRIVING_STATE_UNKNOWN;
    } else if (mLastSpeed == 0f) {
        return CarDrivingStateEvent.DRIVING_STATE_IDLING;               // 行 437
    } else {
        return CarDrivingStateEvent.DRIVING_STATE_MOVING;               // 行 440
    }
}
```

```java
// packages/services/Car/service/src/com/android/car/CarUxRestrictionsManagerService.java 行 424-438
public CarUxRestrictions getCurrentUxRestrictions(int displayId) {
    CarUxRestrictions restrictions;
    synchronized (mLock) {
        if (mCurrentUxRestrictions == null) { return null; }
        restrictions = mCurrentUxRestrictions.get(getPhysicalPortLocked(displayId)); // 行 431
    }
    if (restrictions == null) {
        return createFullyRestrictedRestrictions();                     // 行 437
    }
    return restrictions;
}
```

`CarDrivingStateEvent` 定义 `PARKED=0 / IDLING=1 / MOVING=2`（行 46-61）；`CarUxRestrictions` 的 `UX_RESTRICTIONS_BASELINE=0`（行 82）、`UX_RESTRICTIONS_FULLY_RESTRICTED`（行 151）、`isRequiresDistractionOptimization`（行 266）描述的是**App 能显示什么**，不是输入事件能不能进分发。`CarUxRestrictionsManagerService` 按**物理端口**维护限制（行 174、431、988），这就是「主驾受限、副驾不受限」的数据基础，但落地仍要自己把它翻译成触摸拦截。

### 2.7 本基线确实包含 CarService

证据链：`service-builtin/Android.bp` 行 28 定义 `CarService`（行 38 `privileged: true`）；`car_product/build/car.mk` 行 197 把 `CarService` 加入 `PRODUCT_PACKAGES`；`device/generic/car/common/car.mk` 行 103 继承 car.mk；`device/mediatek/system/common/device.mk` 行 3963 在 `MSSI_MTK_SPM_AUTOMOTIVE_SUPPORT=yes` 时继承 generic car；`mssi_aiv_64_automotive_armv82/SystemConfig.mk` 行 99 正是 yes；`SystemServer.java` 行 2920-2926 在 `FEATURE_AUTOMOTIVE` 下启动 `CarServiceHelperService`；`device/mediatek/vendor/common/device.mk` 行 3403 打包 Vehicle HAL。

结论：**本基线不是「不含 CarService 的纯 AOSP」，AAOS 组件在源码与产品配置里都存在。** 但运行时能否拿到 `CarDrivingStateManager` 取决于 Vehicle HAL 是否正常、`car_service` 是否完成初始化；因此 Demo 同时提供「CarService 可用时读状态」与「不可用时读整车属性」两条路。

### 2.8 源码点六：CarInputService 的全局键与权限

```java
// packages/services/Car/service/src/com/android/car/CarInputService.java 行 310-345、439-455 节选
public void onKeyEvent(KeyEvent event, @DisplayTypeEnum int targetDisplayType) {
    assignDisplayId(event, targetDisplayType);          // 行 323 按屏类型改写 displayId
    if (mCaptureController.onKeyEvent(targetDisplayType, event)) { // 行 334 先给捕获者
        return;
    }
    mMainDisplayHandler.onKeyEvent(event);              // 行 337 再走默认处理
}

public void injectKeyEvent(KeyEvent event, @DisplayTypeEnum int targetDisplayType) {
    if (PackageManager.PERMISSION_GRANTED != mContext.checkCallingOrSelfPermission(
            android.Manifest.permission.INJECT_EVENTS)) { // 行 441
        throw new SecurityException("Injecting KeyEvent requires INJECT_EVENTS permission");
    }
    long token = Binder.clearCallingIdentity();
    try {
        onKeyEvent(event, targetDisplayType);
    } finally {
        Binder.restoreCallingIdentity(token);
    }
}
```

方向盘键的权限模型有两层：**注入**走 `INJECT_EVENTS`（signature）；**捕获**走 `CarInputManager.requestInputEventCapture`（`car-lib/src/android/car/input/CarInputManager.java` 行 287-294），要求 `CAR_MONITOR_INPUT` 或 `MONITOR_INPUT`，其中 `CAR_MONITOR_INPUT` 是 `signature|privileged`（`packages/services/Car/service/AndroidManifest.xml` 行 871-873）。所以普通 App 既不能伪造方向盘键，也不能截获方向盘键；能做的只有在焦点窗口里收到已经路由过来的按键。

### 2.9 注入事件的可信校验

`InputDispatcher::verifyInputEvent`（行 4447-4477）用 HMAC 校验事件是否来自硬件：硬件事件由系统签名，注入事件的 HMAC 是 `INVALID_HMAC`（行 4471-4475），所以返回 null。App 侧 `InputManager.verifyInputEvent`（行 1196）可以把「关键确认按钮」限定为只接受 `verified != null` 的事件；这是防注入的最后一道应用层保险，但它不能替代系统层权限。

### 2.10 端到端时序

```mermaid
sequenceDiagram
    participant APP as 系统应用
    participant IMS as InputManagerService
    participant ID as InputDispatcher
    participant POL as NativeInputManager
    participant WMS as PhoneWindowManager
    participant WIN as 目标窗口
    APP->>IMS: injectInputEvent targetUid
    IMS->>IMS: 检查 INJECT_EVENTS signature
    IMS->>ID: native inject 置 INJECTED 与 TRUSTED
    ID->>POL: interceptKeyBeforeQueueing 仅按键
    POL->>WMS: interceptKeyBeforeQueueing 同步调用
    WMS-->>POL: WM_ACTION_PASS_TO_USER 或 0
    POL-->>ID: 改写 policyFlags
    ID->>ID: 触摸亮屏直接 PASS_TO_USER 不问 WMS
    ID->>ID: 行车策略清 PASS_TO_USER 则 POLICY 丢弃
    ID->>WIN: 放行时按触摸目标或焦点目标投递
    Note over ID,WIN: POLICY 丢弃对注入仍返回 SUCCEEDED
```

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 只允许系统签名注入 | Manifest 行 3988-3990 | `INJECT_EVENTS` 为 signature |
| 按 UID 定向注入 | IMS 行 869-890 | `targetUid` 可选 |
| 拒绝无权限设备操作 | Manifest 行 4876-4878 | `DISABLE_INPUT_DEVICE` signature |
| 按键队列前拦截 | JNI 行 1216-1252 | WMS 可返回 0 丢弃 |
| 触摸目标/焦点目标分离 | `InputDispatcher.cpp` 行 1698-1714 | 隔离的天然基础 |
| 行车状态 | `CarDrivingStateService` 行 411-444 | AAOS 提供 |
| 按屏 UX 限制 | `CarUxRestrictionsManagerService` 行 424-438 | 按物理端口 |
| 注入事件 HMAC 校验 | `InputDispatcher.cpp` 行 4447-4477 | App 可二次确认 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 用 `CarUxRestrictions` 直接拦触摸 | 它约束 App 显示，不接 InputDispatcher | JNI 行 1254-1285 |
| 亮屏时在 WMS 拦触摸 | 触摸路径无策略回调 | JNI 行 1266-1269 |
| 区分「shell 注入」与「系统 App 注入」 | Native 只有 `INJECTED` 标志 | `InputDispatcher.cpp` 行 4228 |
| 在分发层按调用 UID 鉴权 | 分发层拿不到 Binder UID | 需在 IMS 做 |
| 阻止 root 注入 | root 可改属性/内存 | 只能审计与降级 |
| 单靠 App 过滤 MotionEvent 防误触 | 事件已入队，焦点/统计已发生 | 见 2.4 |

### 3.3 为什么边界画在这里

输入安全在 AOSP 里被拆成**权限**与**策略**两件事：权限在 Binder 层（Java），策略在分发层（native）。`INJECT_EVENTS` 只回答「谁能造事件」，不回答「造出来的事件该不该生效」；`CarUxRestrictions` 只回答「App 该显示什么」，不回答「手指按下去该不该进队列」。车机要补的正是中间这层「状态相关的投递策略」，它天然属于产品定制，不属于 AOSP 通用代码。

---

## 四、定制方案设计与选型

### 4.1 拦截层对比

| 方案 | 位置 | 能拦触摸 | 能拦按键 | 能区分显示 | 风险 |
|---|---|---|---|---|---|
| A WMS policy | `PhoneWindowManager` | 否，亮屏无回调 | 是 | 是 | 低，但覆盖不全 |
| B InputDispatcher | 行 816-820 前 | 是 | 是 | 是 | 中，需处理注入 |
| C InputFilter | `FILTER_EVENTS` | 是 | 是 | 是 | 高，单实例、增时延 |
| D App 层 | `onTouchEvent` | 太晚 | 太晚 | 是 | 无效 |

选 **B 为主、A 为辅**：B 在 `dropReason = POLICY` 这一层统一处理触摸、按键、注入与显示；A 只在「方向盘键要不要给 App」这类焦点相关策略上补位。C 只在需要「不改 native、用系统 App 做过滤」时考虑，代价是每事件一次 Binder 回调。

### 4.2 行车状态来源对比

`CarDrivingStateManager` 精度最高，能给出 PARKED/IDLING/MOVING，但依赖 CarService 与 Vehicle HAL；整车 MCU 属性直接反映车身，但依赖厂商协议且可能被篡改；车速信号需要自己定阈值，容易产生策略争议；导航/前台 App 推断只能做体验优化，不能作为安全依据。本 Demo 采用「CarService 优先、属性兜底」：Java reporter 能拿到状态就写属性，拿不到就保留厂商写入的属性；native 只读属性。

### 4.3 选定架构

```mermaid
graph TD
    CAR[CarDrivingStateManager 行 154] --> REP[CarDrivingStateReporter]
    MCU[整车 MCU 属性] --> REP
    REP --> P1[persist.sys.ims.demo.security.driving]
    REP --> P2[persist.sys.ims.demo.security.touch_mask]
    UX[CarUxRestrictionsManager 行 214] --> REP
    P1 --> GUARD[ImsInputGuard 只读快照]
    P2 --> GUARD
    GUARD --> GATE[InputDispatcher 行 818 丢弃判定]
    GATE -->|touch| T[按 displayId 位掩码]
    GATE -->|key| K[按键白名单]
    GATE -->|injected| I[注入开关]
    GATE --> AUD[dumpsys input 计数]
```

### 4.4 影响面

策略在 `mLock` 内、每个事件一次属性快照读（300ms 节流），增量是纳秒级；主要风险是「误拦」：行车时把所有按键都拦掉会让双闪、音量、语音失效，所以按键必须白名单，且默认只拦触摸。`touch_mask` 必须由 reporter 按屏计算，不能 native 自己猜「哪块是主驾」。

---

## 五、完整实现

### 5.1 属性表

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.ims.demo.security.enable` | 0 | 总开关 |
| `persist.sys.ims.demo.security.driving` | 0 | 1 表示行驶态 |
| `persist.sys.ims.demo.security.block_touch` | 1 | 行驶时拦触摸 |
| `persist.sys.ims.demo.security.touch_mask` | 0xFFFFFFFF | 按 displayId 位掩码，1 表示该屏受限 |
| `persist.sys.ims.demo.security.block_key` | 0 | 行驶时拦非白名单按键 |
| `persist.sys.ims.demo.security.key_allow` | `24,25,26` | 音量键白名单，逗号分隔 |
| `persist.sys.ims.demo.security.block_injected` | 0 | 丢弃所有注入事件 |
| `persist.sys.ims.demo.security.allow_a11y_inject` | 1 | 放行无障碍注入 |

### 5.2 新增 `ImsInputGuard.h`

```cpp
// frameworks/native/services/inputflinger/dispatcher/ImsInputGuard.h
#pragma once
#include <cstdint>
#include <string>
#include <vector>
namespace android {
class EventEntry;
class ImsInputGuard {
public:
    static ImsInputGuard& get();
    bool shouldDrop(const EventEntry& entry, int32_t displayId);
    void dump(std::string& out) const;
private:
    ImsInputGuard() = default;
    void refresh() const;
    mutable int64_t mNextCheck{0};
    mutable bool mEnabled{false};
    mutable bool mDriving{false};
    mutable bool mBlockTouch{true};
    mutable bool mBlockKey{false};
    mutable bool mBlockInjected{false};
    mutable bool mAllowA11y{true};
    mutable uint32_t mTouchMask{0xFFFFFFFFu};
    mutable std::vector<int32_t> mKeyAllow;
    mutable uint64_t mTouchBlocked{0};
    mutable uint64_t mKeyBlocked{0};
    mutable uint64_t mInjectedBlocked{0};
};
} // namespace android
```

### 5.3 新增 `ImsInputGuard.cpp`

```cpp
// frameworks/native/services/inputflinger/dispatcher/ImsInputGuard.cpp
#include "ImsInputGuard.h"
#include "Entry.h"
#include <android-base/properties.h>
#include <android-base/stringprintf.h>
#include <utils/Timers.h>
#include <inttypes.h>
#include <stdlib.h>
#include <sstream>
namespace android {
namespace {
constexpr int64_t kRefreshNs = 300 * 1000000LL;   // 300ms 节流
uint32_t parseMask(const std::string& s) {
    return static_cast<uint32_t>(strtoul(s.c_str(), nullptr, 0));
}
std::vector<int32_t> parseKeys(const std::string& s) {
    std::vector<int32_t> out;
    std::stringstream ss(s);
    std::string item;
    while (std::getline(ss, item, ',')) {
        if (!item.empty()) out.push_back(atoi(item.c_str()));
    }
    return out;
}
} // namespace
ImsInputGuard& ImsInputGuard::get() { static ImsInputGuard s; return s; }

void ImsInputGuard::refresh() const {
    const int64_t now = systemTime(SYSTEM_TIME_MONOTONIC);
    if (now < mNextCheck) return;
    mNextCheck = now + kRefreshNs;
    mEnabled = android::base::GetBoolProperty("persist.sys.ims.demo.security.enable", false);
    mDriving = android::base::GetBoolProperty("persist.sys.ims.demo.security.driving", false);
    mBlockTouch = android::base::GetBoolProperty(
            "persist.sys.ims.demo.security.block_touch", true);
    mBlockKey = android::base::GetBoolProperty("persist.sys.ims.demo.security.block_key", false);
    mBlockInjected = android::base::GetBoolProperty(
            "persist.sys.ims.demo.security.block_injected", false);
    mAllowA11y = android::base::GetBoolProperty(
            "persist.sys.ims.demo.security.allow_a11y_inject", true);
    mTouchMask = parseMask(android::base::GetProperty(
            "persist.sys.ims.demo.security.touch_mask", "0xFFFFFFFF"));
    mKeyAllow = parseKeys(android::base::GetProperty(
            "persist.sys.ims.demo.security.key_allow", "24,25,26"));
}

bool ImsInputGuard::shouldDrop(const EventEntry& entry, int32_t displayId) {
    refresh();
    if (!mEnabled) return false;
    const bool injected = (entry.policyFlags & POLICY_FLAG_INJECTED) != 0;
    if (injected && mBlockInjected) {
        const bool a11y = (entry.policyFlags & POLICY_FLAG_INJECTED_FROM_ACCESSIBILITY) != 0;
        if (!(mAllowA11y && a11y)) { mInjectedBlocked++; return true; }
    }
    if (!mDriving) return false;
    if (entry.type == EventEntry::Type::KEY) {
        if (!mBlockKey) return false;
        const int32_t keyCode = static_cast<const KeyEntry&>(entry).keyCode;
        for (int32_t k : mKeyAllow) if (k == keyCode) return false;
        mKeyBlocked++;
        return true;
    }
    if (entry.type == EventEntry::Type::MOTION && mBlockTouch) {
        if (displayId < 0 || displayId >= 32) return false;
        if ((mTouchMask & (1u << displayId)) == 0) return false;   // 该屏不受限
        mTouchBlocked++;
        return true;
    }
    return false;
}

void ImsInputGuard::dump(std::string& out) const {
    refresh();
    out += android::base::StringPrintf(
            "Ims Input Guard: enable=%d driving=%d touch=%d key=%d injected=%d "
            "mask=0x%08x keyBlocked=%" PRIu64 " touchBlocked=%" PRIu64
            " injectedBlocked=%" PRIu64 "\n",
            mEnabled ? 1 : 0, mDriving ? 1 : 0, mBlockTouch ? 1 : 0,
            mBlockKey ? 1 : 0, mBlockInjected ? 1 : 0, mTouchMask,
            mKeyBlocked, mTouchBlocked, mInjectedBlocked);
}
} // namespace android
```

三个实现决策：**只读快照 300ms 节流**，不在每个事件上做 `property_get`；**按键白名单默认音量键**，避免行车时双闪/语音被误拦；**注入开关与状态解耦**，`block_injected` 不依赖 `driving`，停车时也能防第三方模拟点击。

### 5.4 补丁：InputDispatcher 统一丢弃

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
@@ 行 40 附近 include 区 @@
 #include "InputDispatcher.h"
+#include "ImsInputGuard.h"
@@ 行 816-820 dropReason 赋值之后 @@
     if (!(mPendingEvent->policyFlags & POLICY_FLAG_PASS_TO_USER)) {
         dropReason = DropReason::POLICY;
     } else if (!mDispatchEnabled) {
         dropReason = DropReason::DISABLED;
     }
+    // IMS Demo 10：行车/注入策略。放在目标选择之前，触摸/按键/注入共用一条路径。
+    if (dropReason == DropReason::NOT_DROPPED &&
+        ImsInputGuard::get().shouldDrop(*mPendingEvent,
+                                        getTargetDisplayId(*mPendingEvent))) {
+        dropReason = DropReason::POLICY;
+    }
@@ 行 6216-6225 InputDispatcher::dump 末尾 @@
     if (!mLastAnrState.empty()) {
         dump += "\nInput Dispatcher State at time of last ANR:\n" + mLastAnrState;
     }
+    ImsInputGuard::get().dump(dump);
 }
```

放在 `dropReason` 初步赋值之后、`mNextUnblockedEvent` 之前，能同时覆盖物理事件与注入事件；`getTargetDisplayId` 定义在行 1858，按键取 `KeyEntry.displayId`，触摸取 `MotionEntry.displayId`。**不要把这段放进 `interceptMotionBeforeQueueing`**，因为亮屏时它根本不会调用。

### 5.5 补丁：在 IMS 拒绝 shell/root 注入

```diff
--- a/frameworks/base/services/core/java/com/android/server/input/InputManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/input/InputManagerService.java
@@ 行 873 权限检查通过之后、native 调用之前 @@
         throw new SecurityException("Injecting input events requires the caller ...");
     }
+    // IMS Demo 10：shell/root 也持有 INJECT_EVENTS，可按属性收紧
+    if (android.os.SystemProperties.getBoolean(
+            "persist.sys.ims.demo.security.deny_shell", false)) {
+        final int appId = android.os.UserHandle.getAppId(Binder.getCallingUid());
+        if (appId == Process.SHELL_UID || appId == Process.ROOT_UID) {
+            Slog.w(TAG, "CarInputGuard: deny injection from uid " + Binder.getCallingUid());
+            return false;
+        }
+    }
```

这一段补的是 `INJECT_EVENTS` 的「合法但危险」口子：shell 在 `packages/Shell/AndroidManifest.xml` 行 161 声明了权限，`adb shell input` 因此可用；车机量产应默认关闭 `deny_shell` 以外的调试通道，或只在 eng 版本放开。

### 5.6 Java reporter：把行车状态写进属性

```java
// packages/apps/CarImsDemo/src/com/demo/ims/security/CarDrivingStateReporter.java
package com.demo.ims.security;

import android.car.Car;
import android.car.drivingstate.CarDrivingStateEvent;
import android.car.drivingstate.CarDrivingStateManager;
import android.car.drivingstate.CarUxRestrictions;
import android.car.drivingstate.CarUxRestrictionsManager;
import android.content.Context;
import android.os.SystemProperties;
import android.util.Log;

public final class CarDrivingStateReporter {
    private static final String TAG = "CarInputGuard";
    private static final String P_DRIVING = "persist.sys.ims.demo.security.driving";
    private static final String P_MASK = "persist.sys.ims.demo.security.touch_mask";
    private final Car mCar;
    private CarDrivingStateManager mDriving;
    private CarUxRestrictionsManager mUx;

    public CarDrivingStateReporter(Context context) {
        mCar = Car.createCar(context);
        if (mCar == null) return;
        mDriving = (CarDrivingStateManager) mCar.getCarManager(Car.CAR_DRIVING_STATE_SERVICE);
        mUx = (CarUxRestrictionsManager) mCar.getCarManager(Car.CAR_UX_RESTRICTION_SERVICE);
        if (mDriving != null) {
            mDriving.registerListener(event -> apply(event));
            apply(mDriving.getCurrentCarDrivingState());          // 行 154
        }
    }

    private void apply(CarDrivingStateEvent event) {
        final boolean driving = event != null
                && event.eventValue != CarDrivingStateEvent.DRIVING_STATE_PARKED
                && event.eventValue != CarDrivingStateEvent.DRIVING_STATE_UNKNOWN;
        SystemProperties.set(P_DRIVING, driving ? "1" : "0");
        if (!driving) {
            SystemProperties.set(P_MASK, "0");
            return;
        }
        // 主驾屏受限、副驾屏放行：mask 由 UX 限制与 displayId 共同决定
        int mask = 0;
        if (mUx != null) {
            CarUxRestrictions ux = mUx.getCurrentCarUxRestrictions();   // 行 214
            if (ux != null && ux.isRequiresDistractionOptimization()) {
                mask |= 1;          // display 0 主驾受限
            }
        } else {
            mask = 1;              // 拿不到 UX 时只拦主驾
        }
        SystemProperties.set(P_MASK, Integer.toString(mask));
        Log.i(TAG, "driving=" + driving + " mask=" + mask);
    }
}
```

这段的取舍是：**CarService 可用就听 `CarDrivingStateManager`（行 154），不可用就保留 MCU 写入的属性**；`touch_mask` 只设主驾位（`1 << 0`），副驾位保持 0，就实现了「主驾禁触摸、副驾可触摸」的隔离。真实车型应把 `displayId` 与 `CarOccupantZoneService.getDisplayIdForDriver`（行 538）对齐，不能假设主驾一定是 0。

### 5.7 审计口径

审计必须能回答「为什么这条事件没生效」。`dumpsys input` 的 `Ims Input Guard` 段给出 `enable/driving/touch/key/injected/mask` 与 `touchBlocked/keyBlocked/injectedBlocked` 三个计数；`logcat -s CarInputGuard` 给出 shell 注入拒绝记录。两者时间对齐即可复盘：计数增长说明策略命中，计数不动说明事件没走到 `shouldDrop` 或属性未生效。

---

## 六、集成与编译

| 改动 | 编进哪个模块 | 依据 |
|---|---|---|
| `dispatcher/InputDispatcher.cpp`、`ImsInputGuard.cpp` | `libinputdispatcher.so` | `dispatcher/Android.bp` 行 32-39、80 |
| `InputManagerService.java` | `services.jar` | 随 `m services` |
| `CarDrivingStateReporter.java` | 系统 App apk | `platform_apis: true`，依赖 `android.car` |

```bash
cd /path/to/aosp && source build/envsetup.sh && lunch full_aosp_64_bsp-userdebug
m libinputdispatcher services -j32 && mmma packages/apps/CarImsDemo
adb root && adb remount
adb push out/target/product/aosp_64_bsp/system/lib64/libinputdispatcher.so /system/lib64/
adb push out/target/product/aosp_64_bsp/system/framework/services.jar /system/framework/
adb shell rm -rf /system/framework/oat/arm64/services.*
adb shell stop && adb shell start
```

必须重启：`InputDispatcher` 在 system_server 内，`libinputdispatcher.so` 已映射；`services.jar` 还涉及 oat 缓存。SELinux 给 `persist.sys.ims.demo.security.` 定属性类型，并允许 `system_app` 写、`system_server` 读。

---

## 七、验证方法

### 7.1 先确认基线

```bash
adb shell getprop ro.build.type
adb shell dumpsys car_service --services 2>/dev/null | head -20   # CarService 是否在跑
adb shell dumpsys input | grep -A6 "Input Dispatcher State"
adb shell settings get secure enabled_accessibility_services
```

`dumpsys car_service` 不存在或为空，说明 CarService 没起来，此时 reporter 应回落到属性；不要把「CarService 编译进来」误判为「运行时一定可用」。

### 7.2 模拟行驶并验证触摸

```bash
adb shell setprop persist.sys.ims.demo.security.enable 1
adb shell setprop persist.sys.ims.demo.security.driving 1
adb shell setprop persist.sys.ims.demo.security.block_touch 1
adb shell setprop persist.sys.ims.demo.security.touch_mask 1
adb shell input tap 500 500          # 主驾屏，应无效
adb shell input tap 1500 500         # 若副驾 displayId 为 1，mask 为 1 时应生效
adb shell dumpsys input | grep -A2 "Ims Input Guard"
adb logcat -s CarInputGuard
```

**预期现象**：主驾触摸无 UI 反应，`touchBlocked` 递增；副驾触摸正常。`adb shell input` 本身返回 0，因为 `POLICY` 丢弃对注入仍记 `SUCCEEDED`（`InputDispatcher.cpp` 行 1692-1695），**不能只看命令返回值**。

### 7.3 验证按键白名单与注入

```bash
adb shell setprop persist.sys.ims.demo.security.block_key 1
adb shell setprop persist.sys.ims.demo.security.key_allow 24,25,26
adb shell input keyevent 24          # 音量加，应通过
adb shell input keyevent 4           # 返回键，应被拦
adb shell dumpsys input | grep -A2 "Ims Input Guard"

adb shell setprop persist.sys.ims.demo.security.block_injected 1
adb shell input keyevent 3           # HOME，注入被拦
adb shell dumpsys input | grep injectedBlocked
```

若 `block_injected=1` 后连真实硬件键也没了，说明策略误把非注入事件判成注入，检查 `POLICY_FLAG_INJECTED_FROM_ACCESSIBILITY` 与 `entry.policyFlags` 的来源。

### 7.4 数据口径

S1 用「行驶态下触摸 100 次，UI 响应 0 次且 `touchBlocked` 增 100」；S2 用「停车态 100 次全部成功」；S3 用白名单键逐个按；S4 用 `adb shell input` 与系统 App 注入各 20 次；S5 用副驾 `displayId` 注入坐标，确认主驾窗口无 `MotionEvent`；S8 用 perfetto 比较 dispatcher slice 的 P99，增量 ≤ 0.2ms。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 行车触摸仍生效 | 策略没进 `dispatchOnceInnerLocked`，或 `driving` 为 0 | `dumpsys input` 的 `Ims Input Guard` 段 | 确认属性与补丁位置在 816-820 之后 |
| 停车也不能触摸 | `touch_mask` 没清零 | 看 `mask=` | reporter 在 PARKED 时写 0 |
| 按键全被拦 | `block_key=1` 且白名单为空 | 看 `keyBlocked` 增长 | 设 `key_allow=24,25,26` |
| `inject` 返回 true 但无效果 | `POLICY` 丢弃仍记 SUCCEEDED | 看 `touchBlocked/injectedBlocked` | 这是预期，不要以返回值为准 |
| `block_injected` 后无障碍失效 | `allow_a11y_inject=0` | 看无障碍服务是否注入 | 设回 1，只拦普通注入 |
| CarService 状态读不到 | `car_service` 未起或 Vehicle HAL 异常 | `dumpsys car_service` | 回落 MCU 属性；不要把 CarService 当唯一来源 |
| 副驾触摸落到主驾 | `displayId` 与物理口映射错 | `dumpsys input` 的 displayId、`CarOccupantZoneService` 行 538 | 用 `getDisplayIdForDriver` 对齐 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 行车误拦安全键 | 高 | 双闪/语音/音量失效 | 按键白名单，默认只拦触摸 |
| 主副驾掩码写错 | 高 | 副驾被锁或主驾放开 | reporter 用物理口映射，启动打印 mask |
| 注入全拦导致无障碍失效 | 中 | 视障用户无法操作 | 默认放行 accessibility 注入 |
| 与车厂既有策略叠加 | 中 | 两套规则冲突 | 单设备只启用一套，启动打印生效策略 |
| 属性被第三方篡改 | 中 | 需系统签名才能写 persist | SELinux property_contexts |

回退：`setprop persist.sys.ims.demo.security.enable 0` 立即恢复；`block_touch/block_key/block_injected` 全设 0；彻底移除则还原 `libinputdispatcher.so` 与 `services.jar` 后 `stop && start`。`enable=0` 时 `shouldDrop` 第一行返回 false，不产生任何计数与日志。

---

## 十、延伸问答

### Q1：为什么不能在 `CarUxRestrictions` 回调里禁触摸？

**考点**：UX 限制的作用域。

- `CarUxRestrictions` 描述的是「App 能否显示需要分心的内容」，由 `CarUxRestrictionsManagerService` 按物理端口下发（行 424-438）；它没有任何 InputDispatcher 调用点。
- 触摸在亮屏时无条件 `PASS_TO_USER`（JNI 行 1268），根本不经过 WMS 的 motion policy；`interceptMotionBeforeQueueingNonInteractive` 只在非交互态调用（`PhoneWindowManager.java` 行 4274）。
- **加分项**：AAOS 的「行车限制」主要是 Activity/App 层（DistractionOptimization），输入层要自己补；这正是本 Demo 存在的原因。

### Q2：为什么把丢弃点选在 `dropReason` 赋值之后？

**考点**：统一入口与注入语义。

- 行 816-820 是**所有事件**（物理 + 注入）进入目标选择前的唯一汇合点；在这里把 `NOT_DROPPED` 改成 `POLICY`，触摸、按键、注入共用一条路径，不用改 `findTouched/findFocused`。
- 行 1692-1695 会把 `POLICY` 丢弃的注入结果记为 `SUCCEEDED`，这是 AOSP 的既有语义；验收必须看 dump 计数，不能看 `inject` 返回值。
- **加分项**：不要放在 `enqueueInboundEventLocked`，那里还没有 `policyFlags` 的最终值；也不要放在 `interceptMotionBeforeQueueing`，亮屏不回调。

### Q3：主驾与副驾的输入隔离靠什么？

**考点**：displayId 与触摸目标。

- 触摸目标由 `findTouchedWindowTargetsLocked`（行 1707-1709）按坐标与窗口的 display 计算，窗口本身属于某个 display；正常触摸天然不会跨屏。
- 风险在注入：`MotionEvent.obtain` 可以指定任意 `displayId`，系统 App 能把触摸注入副驾；所以策略必须按 `getTargetDisplayId` 做位掩码，而不是只信任来源。
- **加分项**：`CarOccupantZoneService.getDisplayIdForDriver`（行 538）给出「驾驶员屏」的权威映射，reporter 应用它生成 `touch_mask`，不要硬编码 0。

### Q4：方向盘键的权限到底怎么控？

**考点**：注入与捕获是两套权限。

- 注入：`CarInputService.injectKeyEvent`（行 439-455）检查 `INJECT_EVENTS`；普通 App 没有。
- 捕获：`CarInputManager.requestInputEventCapture`（`CarInputManager.java` 行 287-294）要求 `CAR_MONITOR_INPUT`（`signature|privileged`，service Manifest 行 871-873）或 `MONITOR_INPUT`；普通 App 也拿不到。
- 默认路径：`CarInputService.onKeyEvent`（行 310-337）先给捕获者，再走 `mMainDisplayHandler`，最后按 `displayId` 投递；第三方只能在焦点窗口里收到已经路由的键。
- **加分项**：如果车厂把方向盘键映射到 305-329 私有段，还会被 `PhoneWindowManager` 行 2751-2757 无条件交给 `KeyServiceManager` 并 `return -1`，App 永远收不到；这时要改的是厂商分支顺序，不是权限。

---

> **衔接**：注入接口与按键映射细节见 `ims/demos/02_key_remap`；焦点目标见 `ims/demos/04_focus_policy`；外接设备准入见 `ims/demos/09_hotplug`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
