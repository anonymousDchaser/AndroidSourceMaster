# Demo 02：按键重映射（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/` 输入子系统总链路 ｜ 相关：`ims/demos/01_global_monitor`、`ims/demos/03_touch_filter`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 一句话摘要：**按键重映射只有一个真问题——你的覆盖写在第几层**。改 `.kl` 是改「查表结果」，改 `processKey` 是改「一次事件」，改 `EventHub::mapKey` 尾部是改「映射的最终裁决」（但状态查询走 KL 反查，看不见这层覆盖），改 `PhoneWindowManager` 是改「事件要不要投出去」。选错层，症状不是报错，而是「改了没反应」「只对部分 App 生效」「一改全键盘废」。

---

## 一、场景与需求

### 1.1 车机 / DVR：三类键，三种坑

| 场景 | 硬件事实 | 需求 | 坑在哪 |
|---|---|---|---|
| 方向盘媒体键 | MCU 转 evdev，scanCode 164/163/165 | 按「播放」要出 `MEDIA_PLAY_PAUSE` | 基线 `mtk-kpd.kl` 已映射过，再加一层会套娃 |
| 空调面板 / 车控键 | 落在 `AKEYCODE_AUX_MODE` 305 起的私有段 | 车控 App 要收到，且要支持组合 | 305-329 被 `PhoneWindowManager` 直接吞给 `KeyServiceManager`，App 永远收不到 |
| DVR 录像键 | 自定义 scanCode，无标准标签 | 一键开关录像，不误触系统键 | `.kl` 标签写错会让**整份 KL 不加载**，全键盘失效 |

车机的特殊之处：**键是车身件，映射表是车型配置**。同一份 `libinputreader.so` 要覆盖多个车型，必然需要「运行时换表」，而不是「每个车型编一版」。

### 1.2 手机：外接键盘与手柄

| 诉求 | 谁要 | 关心什么 |
|---|---|---|
| 外接键盘布局适配 | 输入法 / 设置 | 同一物理键在不同布局下出不同字符 |
| 手柄按键映射 | 游戏 / 云游戏 | `BTN_A` 要变成 `BUTTON_A`，且不能影响系统返回键 |
| 无障碍外接开关 | 无障碍服务 | 一个物理键触发一个动作，要求「按一次只出一次」 |

共同约束：**不能改变事件的时间与顺序**。重映射只允许改 `keyCode / flags / metaState` 三个字段。

### 1.3 痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 改了 `.kl` 完全没反应 | 键值一点没变 | 文件名不匹配，或被同名 `.kcm` 抢先命中（`EventHub.cpp` 行 992-999） |
| `.kl` 改完所有键都失灵 | 全键盘失效 | 某行标签写错，`parseKey` 返回 `BAD_VALUE`，整份文件不加载（`KeyLayoutMap.cpp` 行 367-372、行 157） |
| 用 `input keyevent` 验证永远成功 | 怎么改都对 | 该命令直接进 dispatcher，绕过 `EventHub::mapKey` |
| 改了只对部分 App 生效 | 桌面有效、车控 App 无效 | 目标 keyCode 落在 305-329，被厂商分支吞掉（`PhoneWindowManager.java` 行 2751-2757） |
| 组合键按下没反应 | 单键可以，双键不行 | 组合键含 305-329，而厂商分支在组合判定**之前** |

### 1.4 验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| T1 | 映射正确率 | 目标键 100 次按下，观察目标 keyCode 出现次数 | 100% |
| T2 | 单键延迟增量 | 按下到 `notifyKey` 的时间差，覆盖开/关对比 | ≤ 0.1ms |
| T3 | 生效时间 | `setprop` 到第一次生效 | ≤ 300ms，无需重启 |
| T4 | 回退完整性 | 关闭后 keyCode 与出厂逐条一致 | 100% |
| T5 | 不误伤 | 未列入规则的按键 keyCode 不变 | 100% |
| T6 | 查询一致性 | `getKeyCodeState` 对目标键的返回 | `.kl` 方案正确；覆盖方案恒 UNKNOWN，需评估 |
| T7 | 可观测 | `dumpsys input` 能看到规则表与命中计数 | 100% |

T6 最容易被忽略：`EventHub::getKeyCodeState`（行 863-883）不是走 `mapKey`，而是用目标 keyCode 在 KL 里**反查 scanCode**（行 869 `findScanCodesForKey`）。任何在 `mapKey` / `processKey` 里做的覆盖都不会被它看见，目标键的查询状态恒为 `AKEY_STATE_UNKNOWN`。

### 1.5 一句话结论

**要改「表」用 `.kl`（唯一能让事件与查询都正确的一层），要改「一次事件」在 `processKey`，要改「最终裁决」在 `EventHub::mapKey` 尾部，要改「投不投」在 `PhoneWindowManager`。四层不要混用。**

---

## 二、AOSP 原生实现全景

### 2.1 一条键的完整旅程

```mermaid
graph TD
    K["内核 evdev 节点"] --> EH["EventHub getEvents 行 1533"]
    EH --> KI["KeyboardInputMapper process 行 209"]
    KI --> PK["processKey 行 271"]
    PK --> MK["EventHub mapKey 行 985"]
    MK --> KCM["KeyCharacterMap mapKey 行 405"]
    MK --> KL["KeyLayoutMap mapKey 行 160"]
    MK --> RM["tryRemapKey 行 436"]
    PK --> NK["QueuedInputListener notifyKey 行 345"]
    NK --> DK["InputDispatcher dispatchKeyLocked 行 1518"]
    DK --> POL["Policy interceptKeyBeforeDispatching 行 2734"]
    DK --> APP["焦点窗口 onKeyDown"]
    POL --> DROP["返回负值则 dropReason 置 POLICY 行 1593"]
```

读图要点：**扫一次码要过三道表**（KCM → KL → behavior），最后才交给 dispatcher；「投不投」由 policy 决定。四层各有可改点，也各有副作用。

### 2.2 源码点 1：`process` 只做分流，映射在 `processKey`

```cpp
// frameworks/native/services/inputflinger/reader/mapper/KeyboardInputMapper.cpp 行 209-234
void KeyboardInputMapper::process(const RawEvent* rawEvent) {
    switch (rawEvent->type) {
        case EV_KEY: {
            int32_t scanCode = rawEvent->code;
            int32_t usageCode = mCurrentHidUsage;
            mCurrentHidUsage = 0;
            if (isKeyboardOrGamepadKey(scanCode)) {
                processKey(rawEvent->when, rawEvent->readTime, rawEvent->value != 0, scanCode,
                           usageCode);
            }
            break;
        }
        case EV_MSC:
            if (rawEvent->code == MSC_SCAN) mCurrentHidUsage = rawEvent->value;
            break;
        case EV_SYN:
            if (rawEvent->code == SYN_REPORT) mCurrentHidUsage = 0;
    }
}
```

三点必须记住：**`EV_MSC / MSC_SCAN` 会把 HID usage 暂存进 `mCurrentHidUsage`**，随后作为 `usageCode` 一路传进 `mapKey`——这决定了「谁优先」（见 2.4）；`isKeyboardOrGamepadKey`（行 236-240）把 `BTN_*` 也放进来，手柄与键盘同路；`EV_SYN` 只清 usage，不做批量提交，键盘的「一次按键」就是两条 `EV_KEY`（value=1/0）。

### 2.3 源码点 2：`processKey` 是唯一一次 `mapKey`，也是「按下表」的维护点

```cpp
// frameworks/native/services/inputflinger/reader/mapper/KeyboardInputMapper.cpp 行 271-311
void KeyboardInputMapper::processKey(nsecs_t when, nsecs_t readTime, bool down, int32_t scanCode,
                                     int32_t usageCode) {
    int32_t keyCode, keyMetaState;
    uint32_t policyFlags;
    if (getDeviceContext().mapKey(scanCode, usageCode, mMetaState, &keyCode, &keyMetaState,
                                  &policyFlags)) {
        keyCode = AKEYCODE_UNKNOWN;
        keyMetaState = mMetaState;
        policyFlags = 0;
    }
    if (down) {
        if (mParameters.orientationAware) keyCode = rotateKeyCode(keyCode, getOrientation());
        ssize_t keyDownIndex = findKeyDown(scanCode);
        if (keyDownIndex >= 0) {
            keyCode = mKeyDowns[keyDownIndex].keyCode;   // 重复键：沿用 DOWN 时的 keyCode
        } else {
            // ... POLICY_FLAG_VIRTUAL 丢弃、POLICY_FLAG_GESTURE 取消触摸，再入 mKeyDowns
        }
        mDownTime = when;
    } else {
        ssize_t keyDownIndex = findKeyDown(scanCode);
        if (keyDownIndex >= 0) {
            keyCode = mKeyDowns[keyDownIndex].keyCode;   // 抬起：同样沿用 DOWN 时的值
            mKeyDowns.erase(mKeyDowns.begin() + keyDownIndex);
        } else {
            ALOGI("Dropping key up from device %s because the key was not down", ...);
            return;
        }
    }
    // ... updateMetaStateIfNeeded、POLICY_FLAG_WAKE、组装 NotifyKeyArgs 并入队
}
```

关键在**重复键与抬起键都复用 DOWN 时记下的 `keyCode`**（行 294、行 317）。含义很硬：**你在 UP 事件里做的映射不生效**，UP 只会去 `mKeyDowns` 里拿旧值；而 `scanCode` 一致才认得出是同一个键。所以任何覆盖都必须「按 scanCode 匹配、对 DOWN/UP 同时生效」，且不能只处理 `value == 1`。

### 2.4 源码点 3：`EventHub::mapKey` 是 KCM 与 KL 的唯一仲裁者

```cpp
// frameworks/native/services/inputflinger/reader/EventHub.cpp 行 985-1014
status_t EventHub::mapKey(int32_t deviceId, int32_t scanCode, int32_t usageCode, int32_t metaState,
                          int32_t* outKeycode, int32_t* outMetaState, uint32_t* outFlags) const {
    std::scoped_lock _l(mLock);
    Device* device = getDeviceLocked(deviceId);
    status_t status = NAME_NOT_FOUND;
    if (device != nullptr) {
        // Check the key character map first.
        const std::shared_ptr<KeyCharacterMap> kcm = device->getKeyCharacterMap();
        if (kcm && !kcm->mapKey(scanCode, usageCode, outKeycode)) {
            *outFlags = 0;
            status = NO_ERROR;
        }
        // Check the key layout next.
        if (status != NO_ERROR && device->keyMap.haveKeyLayout()) {
            if (!device->keyMap.keyLayoutMap->mapKey(scanCode, usageCode, outKeycode, outFlags)) {
                status = NO_ERROR;
            }
        }
        if (status == NO_ERROR) {
            if (kcm) {
                kcm->tryRemapKey(*outKeycode, metaState, outKeycode, outMetaState);
            } else {
                *outMetaState = metaState;
            }
        }
    }
```

三源优先级是**硬顺序**：`.kcm` 先查（行 992-999）→ `.kl` 兜底（行 1002-1006）→ `.kcm` 的 `tryRemapKey` 收尾（行 1008-1014）。所以「我改了 `.kl` 没用」最常见的原因不是路径错，而是**设备有同名 `.kcm` 且里面写了这条 scanCode**。

还有两个藏在细节里的坑。第一，`std::scoped_lock _l(mLock)`（行 987）说明这个函数持 EventHub 锁，任何插进去的工作都会串行化所有 EventHub 调用者。第二，`KeyLayoutMap::getKey`（行 200-214）**先查 usageCode 再查 scanCode**，而 usageCode 来自 2.2 的 `MSC_SCAN`；只要设备上报了 HID usage 且 `.kl` 里有 `usage` 行，你改 `key <scanCode>` 就永远命不中。这就是「同一份 `.kl` 在两台车上表现不同」的根因——两台车的 MCU 上报方式可能一个带 `MSC_SCAN` 一个不带。

顺带一个致命细节：`KeyLayoutMap::parseKey`（行 367-372）遇到未知标签直接 `return BAD_VALUE`，`load`（行 157）在此 `return Errorf("Load KeyLayoutMap failed")`——**整份文件不加载**，`haveKeyLayout()` 为假，该设备所有键回落到 KCM/未知。一个标签拼错 = 整车键盘报废。

### 2.5 源码点 4：`tryRemapKey` 之后，policy 才决定「投不投」

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 1579-1606
    // Give the policy a chance to intercept the key.
    if (entry->interceptKeyResult == KeyEntry::INTERCEPT_KEY_RESULT_UNKNOWN) {
        if (entry->policyFlags & POLICY_FLAG_PASS_TO_USER) {
            sp<IBinder> focusedWindowToken =
                    mFocusResolver.getFocusedWindowToken(getTargetDisplayId(*entry));
            auto command = [this, focusedWindowToken, entry]() REQUIRES(mLock) {
                doInterceptKeyBeforeDispatchingCommand(focusedWindowToken, *entry);
            };
            postCommandLocked(std::move(command));
            return false; // wait for the command to run
        } else {
            entry->interceptKeyResult = KeyEntry::INTERCEPT_KEY_RESULT_CONTINUE;
        }
    } else if (entry->interceptKeyResult == KeyEntry::INTERCEPT_KEY_RESULT_SKIP) {
        if (*dropReason == DropReason::NOT_DROPPED) {
            *dropReason = DropReason::POLICY;
        }
    }
    // Clean up if dropping the event.
    if (*dropReason != DropReason::NOT_DROPPED) {
        setInjectionResult(*entry,
                           *dropReason == DropReason::POLICY ? InputEventInjectionResult::SUCCEEDED
                                                             : InputEventInjectionResult::FAILED);
        mReporter->reportDroppedKey(entry->id);
        return true;
    }
```

投递前的最后一道闸是 `mPolicy->interceptKeyBeforeDispatching`，它在 `doInterceptKeyBeforeDispatchingCommand`（行 5924-5947）里被**锁外**调用（行 5929 的 `scoped_unlock`），返回值决定三种结果：**< 0 → `INTERCEPT_KEY_RESULT_SKIP`，随后 `dropReason = POLICY`（行 1593-1596），事件被丢弃**；= 0 → 继续投递；> 0 → `TRY_AGAIN_LATER`，`interceptKeyWakeupTime = now() + delay`，到期再问一次。锁外调用这一点很关键：policy 里做几十毫秒的工作不会卡住 dispatcher，但会被 `SLOW_INTERCEPTION_THRESHOLD` 记一笔日志——这也是组合键能「等 150ms」的实现基础。

### 2.6 `.kl` 到底从哪加载

| 环节 | 依据 | 事实 |
|---|---|---|
| 目录与扩展名 | `InputDevice.cpp` 行 32-45 | `idc/` `keylayout/` `keychars/` 与 `.idc` `.kl` `.kcm` 一一对应 |
| 命名优先级 | 行 55-88 | 先 `Vendor_%04x_Product_%04x_Version_%04x`，再 `Vendor_%04x_Product_%04x`，最后**设备名**（`getCanonicalName` 行 155，非字母数字替换为 `_`） |
| 搜索根 | 行 91-126 | `/product` `/system_ext` `/odm` `/vendor` `/apex/com.android.input.config/etc` `$ANDROID_ROOT`，各拼 `/usr/keylayout/` |
| 用户仓库 | 行 128-140 | `$ANDROID_DATA/system/devices/keylayout/`，即 `/data/system/devices/keylayout/` |
| 实际加载了谁 | `EventHub.cpp` 行 2529-2532 | `dumpsys input` 每设备打印 `KeyLayoutFile: /xxx.kl` |

**这张表里最有用的不是搜索顺序，而是最后一行**：排查「我的 `.kl` 生效了吗」不要猜，直接 `dumpsys input | grep -A2 KeyLayoutFile` 看路径。本基线车机用的是**设备名命名**而非 VID/PID：`device/mediateksample/aosp_64_bsp/mtk-kpd.kl` 由 `device.mk` 行 95 拷到 `system/usr/keylayout/mtk-kpd.kl`，设备名就叫 `mtk-kpd`。

### 2.7 本基线实测：车机键已映射过，私有键被厂商吞掉

`mtk-kpd.kl`（96 行）里已有 `key 115 VOLUME_UP`（行 32）、`key 114 VOLUME_DOWN`（行 33）、`key 164 MEDIA_PLAY_PAUSE`（行 91）、`key 163 MEDIA_NEXT`（行 93）、`key 165 MEDIA_PREVIOUS`（行 94）。也就是说**「方向盘播放键没反应」在本基线不是 KL 没配**，而是别的原因（KCM 抢先、App 没监听、或焦点不在）。本 Demo 的定位因此不是「教你写第一份 `.kl`」，而是「验证 + 覆盖 + 回退」的运行时机制。

更关键的是私有键段。`keycodes.h` 行 781-805 定义了 MTK 车机专用 keyCode：305 `AKEYCODE_AUX_MODE`、311 `BT_ANSWER`、313 `BT_PHONE`、314 `DETC_POWER`、317 `SW_MODE`、320 `SW_UP`、323 `ANDROID_HOME`、324 `CAR_CONTROL`、325 `NAVIGATION`、326 `AIR_CONDITION`、329 `AIR_LOOP_MODE`。而 `PhoneWindowManager.interceptKeyBeforeDispatching` 的第一段就是这个区间：

```java
// frameworks/base/services/core/java/com/android/server/policy/PhoneWindowManager.java 行 2751-2757
/* dfkj:niuz on: Wed, 12 Jun 2024 14:27:34 +0800 */
        KeyServiceManager kManager = (KeyServiceManager) mContext.getSystemService(Context.KEY_SERVICE);
        if (keyCode > 304 && keyCode < 330) {
            kManager.dispatchKeyEvent(event);
            return key_consumed;   // key_consumed == -1，即"已消费"
        }
// End of dfkj:niuz
```

结论三条，全从源码读出：**① 305-329 的键永远不进 App**（返回 -1 → `dropReason = POLICY`）；**② 这段在 `mKeyCombinationManager.isKeyConsumed`（行 2759）之前**，所以含 305-329 的组合键永不触发；**③ 它不区分 DOWN/UP**，两个方向都被吞。厂商 `KeyServiceManager.dispatchKeyEvent`（`frameworks/base/core/java/android/os/key/KeyServiceManager.java` 行 17-28）只是把事件转给 `IKeyService`，真正的处理在厂商服务里。

### 2.8 端到端时序

```mermaid
sequenceDiagram
    participant HW as 方向盘按键
    participant EH as EventHub
    participant KM as KeyboardInputMapper
    participant KL as KeyLayoutMap
    participant ID as InputDispatcher
    participant PW as PhoneWindowManager
    participant APP as 焦点窗口
    HW->>EH: evdev 写入 EV_KEY code 164 value 1
    EH->>KM: RawEvent 数组 按 deviceId 切批
    KM->>KL: mapKey scanCode 164 usageCode 0
    KL-->>KM: keyCode 85 flags 0
    KM->>ID: 记入 mKeyDowns 后 flush
    ID->>PW: interceptKeyBeforeDispatching 锁外调用
    PW-->>ID: 返回 0 或负数
    ID->>APP: dispatchKeyLocked 投递给焦点窗口
    Note over KM,ID: UP 复用 DOWN 的 keyCode UP 上改映射无效
```

最后一行注释是最容易踩的坑：**任何覆盖都必须对 DOWN 与 UP 同时成立**，否则会出现「按下是媒体键、抬起是未知键」的诡异组合。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 依据 | 说明 |
|---|---|---|
| 按设备加载不同表 | `InputDevice.cpp` 行 55-88 | VID/PID/版本/设备名四级 |
| 零代码改映射 | `.kl` + 重开设备 | 不用编 so，产线友好 |
| 覆盖 KCM 的替换键 | `EventHub.cpp` 行 1008-1014 | `tryRemapKey` 是最后一环 |
| 运行时拦截 | `PhoneWindowManager` 行 2734 | 返回负值即丢弃 |
| 组合键 | `KeyCombinationManager` 行 36 | 两键 150ms 窗口 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| `.kl` 运行时热切换 | 只在设备打开时解析 | `InputDevice.cpp` 行 144-198 |
| 一个键映射成「一串事件」 | 映射是一对一 | `KeyLayoutMap::mapKey` 行 160-180 |
| 组合键零延迟 | 最多等 150ms 才确定不成组合 | `KeyCombinationManager.java` 行 54、202-217 |
| 让 305-329 直接进 App | 厂商分支无条件吞 | `PhoneWindowManager.java` 行 2751-2757 |

### 3.3 为什么边界在这里

因为**映射被定义成「查表」，不是「管道」**。`mapKey` 的签名是 `scanCode -> 一个 keyCode + flags`，天然一对一；`KeyboardInputMapper` 又用 `mKeyDowns` 保证 UP 复用 DOWN 的值，天然不容许「一个物理键在不同时刻出不同键」。想突破这两条，只能在 `processKey` 之后自己合成 `notifyKey`，那是「造事件」而不是「重映射」，时序与 `mKeyDowns` 一致性都要自己维护。

---

## 四、定制方案设计与选型

### 4.1 四层覆盖对比

| 方案 | 改哪里 | 生效范围 | 运行时切换 | 风险 | 结论 |
|---|---|---|---|---|---|
| A 改 `.kl` | 配置文件 | 该设备全部键 | 否，需重开设备 | 一处写错整份不加载 | 量产首选 |
| B 改 `processKey` | `KeyboardInputMapper.cpp` 行 277 后 | 事件流 | 是 | 查询走 KL 反查，覆盖键恒 UNKNOWN | 不选 |
| C 改 `EventHub::mapKey` 尾部 | `EventHub.cpp` 行 1014 后 | 事件流（查询仍为 UNKNOWN） | 是 | 持 EventHub 锁，属性读要节流 | **主选** |
| D policy 拦截 | `PhoneWindowManager` 行 2734 | 该 display 的投递 | 是 | 只影响投递，不改 keyCode | 用于「吞键/组合键」 |

选 **A + C + D**：A 是量产基线表（唯一能让「事件」与「查询」都正确的一层），C 是运行时覆盖与车型差异，D 只处理「这个键不该给 App」。B 被否的理由见 T6：它和 C 一样会让查询与事件分裂，而 C 至少对所有 *mapKey 调用者* 一致（含 KCM/KL 的其它入口），B 只覆盖事件流这一条路。

### 4.2 选定架构

```mermaid
graph TD
    CFG["keymap.conf 规则文件"] --> RM["ImsKeyRemap 只读快照"]
    PROP["key_remap.version 属性"] --> RM
    RM --> MK["EventHub mapKey 尾部 行 1014"]
    MK --> EV["事件流 keyCode"]
    KL["mtk-kpd.kl 基线表"] --> MK
    KL --> QS["getKeyCodeState 反查 KL 行 869"]
    DUMP["dumpsys input"] --> RM
    POL["PhoneWindowManager 305-329 分支"] --> SVC["KeyServiceManager"]
```

设计的核心是**一张只读快照表**：读侧（`mapKey`）只做一次 `atomic_load`，写侧（200ms 检查一次）重建整表再原子替换。既满足「运行时切换」，又不在 -8 优先级线程上加锁。

### 4.3 影响面

| 影响面 | 变化 | 风险 | 缓解 |
|---|---|---|---|
| `mapKey` 热路径 | 每次映射多一次原子读 + 最多 32 次整数比较 | 低 | 规模小，暂不需要二分 |
| EventHub 锁 | 覆盖逻辑在 `mLock` 内 | 中 | 属性检查 200ms 节流，文件 IO 只在版本变化时发生 |
| 事件流一致性 | 覆盖对 DOWN/UP 同时生效 | 无 | 按 scanCode 匹配，不看 action |
| 305-329 | 组合键需调整厂商分支顺序 | 中 | 只移动分支，不改逻辑 |

### 4.4 组合键两条路

| 维度 | policy 层 `KeyCombinationManager` | native 层自建 |
|---|---|---|
| 实现量 | 加一条 `TwoKeysCombinationRule` | 改 `processKey`，维护组合态 |
| 延迟 | 单键最多被推迟 150ms | 0 |
| 单键语义 | 完整保留 | 必须等窗口期，否则误吞单键 |
| 305-329 支持 | 需调整厂商分支顺序 | 天然支持 |
| 结论 | **主选** | 仅当延迟不可接受时 |

---

## 五、完整实现

### 5.1 属性与文件规范

| 名字 | 类型 | 默认 | 作用 |
|---|---|---|---|
| `persist.sys.ims.demo.key_remap.enable` | bool | 0 | 总开关 |
| `persist.sys.ims.demo.key_remap.version` | int | 0 | 变更即触发重载 |
| `/data/misc/ims/keymap.conf` | 文件 | 不存在 | 规则表，每行 `scanCode keyCode deviceId`，`#` 注释 |

**为什么不把规则直接塞属性**：属性值上限 `PROP_VALUE_MAX = 92`（`bionic/libc/include/sys/system_properties.h` 行 41），`system_property_set.cpp` 行 270 对非 `ro.` 属性超长直接 `return -1`。一条规则约 10 字节，属性最多放 8 条；更麻烦的是四个属性之间**没有原子性**，读侧可能看到「enable=1 但 scan_code 还是旧值」。改用「文件 + version」把原子性交给读者：整份读完再一次性换快照。

### 5.2 新增 `ImsKeyRemap.h`

放 `frameworks/native/services/inputflinger/reader/ImsKeyRemap.h`，与 `EventHub.cpp` 同目录，同目录 quoted include 在本文件里已是惯例。

```cpp
// frameworks/native/services/inputflinger/reader/ImsKeyRemap.h
#pragma once
#include <utils/Timers.h>
#include <atomic>
#include <memory>
#include <mutex>
#include <string>
#include <vector>
namespace android {
// scanCode -> keyCode 的覆盖规则；deviceId 为 -1 表示不区分设备。
struct KeyRemapRule { int32_t scanCode; int32_t keyCode; int32_t deviceId; };
class ImsKeyRemap {
public:
    static ImsKeyRemap& get();
    bool apply(int32_t deviceId, int32_t scanCode, int32_t* keyCode, uint32_t* flags) const;
    void dump(std::string& out) const;
private:
    ImsKeyRemap() = default;
    void maybeReload() const;
    static bool parseFile(const std::string& path, std::vector<KeyRemapRule>* out);
    mutable std::atomic<std::shared_ptr<const std::vector<KeyRemapRule>>> mTable{nullptr};
    mutable std::atomic<int32_t> mVersion{-1};
    mutable std::atomic<nsecs_t> mNextCheck{0};
    mutable std::mutex mReloadLock;
    mutable std::atomic<uint64_t> mHits{0};
};
} // namespace android
```

### 5.3 新增 `ImsKeyRemap.cpp`

```cpp
// frameworks/native/services/inputflinger/reader/ImsKeyRemap.cpp
#include "ImsKeyRemap.h"
#include <android-base/stringprintf.h>
#include <cutils/properties.h>
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
namespace android {
namespace {
constexpr const char* kEnableProp = "persist.sys.ims.demo.key_remap.enable";
constexpr const char* kVersionProp = "persist.sys.ims.demo.key_remap.version";
constexpr const char* kRulesPath = "/data/misc/ims/keymap.conf";
constexpr nsecs_t kCheckInterval = 200 * 1000000LL;   // 200ms 节流
constexpr size_t kMaxRules = 32;
} // namespace
ImsKeyRemap& ImsKeyRemap::get() { static ImsKeyRemap sInstance; return sInstance; }

bool ImsKeyRemap::apply(int32_t deviceId, int32_t scanCode, int32_t* keyCode,
                        uint32_t* flags) const {
    maybeReload();
    const auto table = mTable.load(std::memory_order_acquire);
    if (table == nullptr) return false;
    for (const KeyRemapRule& rule : *table) {
        if (rule.scanCode != scanCode) continue;
        if (rule.deviceId >= 0 && rule.deviceId != deviceId) continue;
        *keyCode = rule.keyCode;
        *flags = 0;             // 覆盖后的键不再继承原 key 的 KL flag
        mHits.fetch_add(1, std::memory_order_relaxed);
        return true;
    }
    return false;
}

void ImsKeyRemap::maybeReload() const {
    if (systemTime(SYSTEM_TIME_MONOTONIC) < mNextCheck.load(std::memory_order_relaxed)) return;
    std::scoped_lock _l(mReloadLock);        // 200ms 节流，锁内二次确认
    mNextCheck.store(systemTime(SYSTEM_TIME_MONOTONIC) + kCheckInterval,
                     std::memory_order_relaxed);
    const bool enabled = property_get_bool(kEnableProp, false);
    const int32_t version = enabled ? property_get_int32(kVersionProp, 0) : 0;
    if (version == mVersion.load(std::memory_order_relaxed)) return;
    std::vector<KeyRemapRule> rules;
    if (enabled && !parseFile(kRulesPath, &rules)) {
        ALOGE("ImsKeyRemap: parse %s failed, keep previous table", kRulesPath);
        return;                 // 解析失败保留旧表：写坏文件不能把按键全废
    }
    mTable.store(std::make_shared<const std::vector<KeyRemapRule>>(std::move(rules)),
                 std::memory_order_release);
    mVersion.store(version, std::memory_order_relaxed);
    ALOGI("ImsKeyRemap: reload ver=%d enabled=%d", version, enabled ? 1 : 0);
}

bool ImsKeyRemap::parseFile(const std::string& path, std::vector<KeyRemapRule>* out) {
    FILE* fp = fopen(path.c_str(), "re");
    if (fp == nullptr) {        // 文件缺失等于"无规则"，不是错误；其它 errno 才告警
        if (errno != ENOENT) ALOGE("cannot open %s: %s", path.c_str(), strerror(errno));
        return true;
    }
    char line[128];
    while (fgets(line, sizeof(line), fp) != nullptr && out->size() < kMaxRules) {
        int32_t scan = -1, key = -1, dev = -1;
        if (line[0] == '#' || line[0] == '\n') continue;
        if (sscanf(line, "%d %d %d", &scan, &key, &dev) < 2 || key <= 0) {
            ALOGE("ImsKeyRemap: bad line %s", line);
            continue;           // 单行错误只跳过，不整表失败
        }
        out->push_back({scan, key, dev});
    }
    fclose(fp);
    return true;
}

void ImsKeyRemap::dump(std::string& out) const {
    const auto table = mTable.load(std::memory_order_acquire);
    out += android::base::StringPrintf("Ims Key Remap: ver=%d rules=%zu hits=%" PRIu64 "\n",
                                       mVersion.load(), table ? table->size() : 0, mHits.load());
    if (table == nullptr) return;
    for (const KeyRemapRule& r : *table) {
        out += android::base::StringPrintf("  scan=%d -> key=%d dev=%d\n", r.scanCode,
                                           r.keyCode, r.deviceId);
    }
}
} // namespace android
```

三个实现决策：**解析失败保留旧表**（不回退到空表），把规则写错比没有规则危险得多；**单行错误只跳过**，不让一条格式错误废掉整份文件——这与 AOSP 的 `.kl` 行为正相反，是刻意差异；**`mHits` 原子计数**，`dumpsys` 里能直接区分「规则加载了但没命中」与「根本没加载」。

### 5.4 补丁：`EventHub::mapKey` 尾部

```diff
--- a/frameworks/native/services/inputflinger/reader/EventHub.cpp
+++ b/frameworks/native/services/inputflinger/reader/EventHub.cpp
@@ 行 40-43 include 区 @@
 #include "InputDevice.h"
+#include "ImsKeyRemap.h"
@@ 行 1014 与行 1017 之间（tryRemapKey 之后、错误兜底之前） @@
             }
         }
 
+        // IMS Demo 02：最终裁决。用 scanCode 匹配，不受 KCM/KL 命中顺序影响。
+        if (status == NO_ERROR) {
+            int32_t remapped = *outKeycode;
+            if (ImsKeyRemap::get().apply(deviceId, scanCode, &remapped, outFlags)) {
+                ALOGI("imsDemo remap dev=%d scan=%d %d->%d", deviceId, scanCode,
+                      *outKeycode, remapped);
+                *outKeycode = remapped;
+            }
+        }
+
     if (status != NO_ERROR) {
         *outKeycode = 0;
         *outFlags = 0;
         *outMetaState = metaState;
     }
```

为什么必须放在 `tryRemapKey` 之后：`.kcm` 的 behavior 会把 keyCode 换成 `replacementKeyCode`（`KeyCharacterMap.cpp` 行 444-445），在它之前写会被再改一遍；而用 scanCode 匹配，又不受前面几道表命中与否的影响。

### 5.5 补丁：把规则表挂进 `dumpsys input`

`EventHub::dump`（行 2500）是 `dumpsys input` 的第一段（`InputReader::dump` 行 806 直接调它），在函数 `return` 前加一行即可，无需新增 dump 入口：

```diff
@@ 行 2499 EventHub::dump 末尾、release lock 之后 @@
     } // release lock
+    ImsKeyRemap::get().dump(dump);   // IMS Demo 02：规则表与命中数
 }
```

### 5.6 Java 侧：配置类

放 `vendor/car/apps/ImsDemo/src/com/car/ims/demo/ImsKeyRemapConfig.java`，需要平台签名或 system UID。

```java
package com.car.ims.demo;
import android.os.SystemProperties;
import android.util.Slog;
import java.io.File; import java.io.FileOutputStream; import java.io.IOException;
/** IMS Demo 02：规则写文件，属性只做版本触发。 */
public final class ImsKeyRemapConfig {
    private static final String TAG = "ImsKeyRemapConfig";
    private static final String ENABLE = "persist.sys.ims.demo.key_remap.enable";
    private static final String VERSION = "persist.sys.ims.demo.key_remap.version";
    private static final String RULES = "/data/misc/ims/keymap.conf";

    private ImsKeyRemapConfig() {}

    /** 整表替换：先写临时文件再 rename，native 侧永远读不到半截文件。 */
    public static boolean apply(String rules) {
        File tmp = new File(RULES + ".tmp"), dst = new File(RULES);
        try {
            if (!tmp.getParentFile().exists() && !tmp.getParentFile().mkdirs()) return false;
            FileOutputStream fos = new FileOutputStream(tmp);
            fos.write(rules.getBytes("UTF-8"));
            fos.getFD().sync();
            fos.close();
        } catch (IOException e) {
            Slog.e(TAG, "write failed", e);
            return false;
        }
        if (!tmp.renameTo(dst)) { Slog.e(TAG, "rename failed"); return false; }
        SystemProperties.set(VERSION, Integer.toString(SystemProperties.getInt(VERSION, 0) + 1));
        SystemProperties.set(ENABLE, "1");
        return true;
    }

    /** 只关开关：native 下一次 200ms 检查即回到基线 KL 行为。 */
    public static void disable() { SystemProperties.set(ENABLE, "0"); }
}
```

`renameTo` 在同一文件系统内是原子的，这是「读侧永远看到完整文件」的前提；跨分区 rename 会退化成拷贝，所以临时文件必须放同目录。

### 5.7 车机按键组合触发

**policy 层（推荐）**：在 `PhoneWindowManager.initKeyCombinationRules`（行 2136）追加一条规则，语义与系统自带的「音量下 + 电源 = 截图」（行 2142-2154）完全一致。下例省略了 `preCondition()`，实际应返回 `config_carDvrComboEnabled` 资源开关，只在整车启用。

```java
// frameworks/base/services/core/java/com/android/server/policy/PhoneWindowManager.java 行 2136 内追加
        mKeyCombinationManager.addRule(
                new TwoKeysCombinationRule(KEYCODE_MEDIA_PLAY_PAUSE, KEYCODE_MEDIA_NEXT) {
                    @Override
                    void execute() {           // 组合成立：发广播给 DVR App
                        Intent i = new Intent("com.car.ims.action.DVR_TOGGLE_RECORD");
                        i.setPackage("com.car.dvr");
                        mContext.sendBroadcastAsUser(i, UserHandle.ALL);
                    }
                    @Override
                    void cancel() { }          // 未成立时两个单键照常投递，无需补偿
                });
```

机制是源码级的：`interceptKey`（`KeyCombinationManager.java` 行 124）在第一个键 DOWN 时把命中规则记进 `mActiveRules`，第二个键在 `COMBINE_KEY_DELAY_MILLIS = 150`（行 54）窗口内按下才 `execute`（行 171-183）；同时 `getKeyInterceptTimeout`（行 202-217）返回绝对时间，`PhoneWindowManager` 行 2765-2768 换算成延迟返回给 dispatcher，落到 2.5 描述的 `TRY_AGAIN_LATER`。**代价是第一个键最多晚 150ms 到达 App**，车机上必须评估这个延迟对单击手感的影响。

**让 305-329 也能参与组合**：把厂商分支从行 2751-2757 挪到组合判定之后（行 2769 之后），逻辑一字不改。

```diff
@@ 行 2751-2757 整段删除，原样插入到行 2769 之后、switch 之前 @@
+        // IMS Demo 02：车控键先让组合键规则看到，再交给厂商 KeyService。
         KeyServiceManager kManager = (KeyServiceManager) mContext.getSystemService(Context.KEY_SERVICE);
         if (keyCode > 304 && keyCode < 330) {
             kManager.dispatchKeyEvent(event);
             return key_consumed;
         }
```

移动后的行为变化必须知道：305-329 从此会走完 `interceptKeyBeforeDispatching` 前半部分（含 `mModifierShortcutManager` 与组合键超时判定），**仍不投递给 App**（分支依旧 `return key_consumed`），但多了一次 policy 判定开销，长按重复事件也会逐条经过。

---

## 六、集成与编译

| 改动文件 | 编进哪个库 | 依据 |
|---|---|---|
| `reader/EventHub.cpp`、`reader/ImsKeyRemap.cpp` | `libinputreader.so` | `reader/Android.bp` 行 38-64 的 `libinputreader_sources`（`EventHub.cpp` 在行 40），模块在行 84-86 |
| `PhoneWindowManager.java` | `services.jar` | 随 `m services` |
| `ImsKeyRemapConfig.java` | 车机 App 的 apk | `mmm vendor/car/apps/ImsDemo` |
| `.kl` 文件 | 无需编译 | `device.mk` 行 95 的 `PRODUCT_COPY_FILES` |

```bash
cd /path/to/aosp && source build/envsetup.sh && lunch <车机产品>-userdebug
m libinputreader services -j32
adb root && adb remount
adb push out/target/product/<产品>/system/lib64/libinputreader.so /system/lib64/
adb push out/target/product/<产品>/system/framework/services.jar     /system/framework/
adb shell stop && adb shell start
```

**必须重启，不能只 push**：`EventHub.cpp` 在 `libinputreader.so` 里，而输入主链路跑在 system_server（`com_android_server_input_InputManagerService.cpp` 行 424 的 `new InputManager(...)`，`services/core/jni/Android.bp` 行 124-125 把该 so 链进 `libandroid_servers`），映射已建立，替换文件不会热加载。只改 `.kl` 时同样要 `stop && start`（`InputReader` 重新打开设备才重新解析），最省事的验证是拔插一次 USB 键盘——车机没有可拔插的口，就老实重启。

SELinux 两处：`property_contexts` 把 `persist.sys.ims.demo.key_remap.` 映射到自定义类型（可与 Demo 01 共用）；`file_contexts` 给 `/data/misc/ims(/.*)?` 定类型并允许 `system_server` 读写。漏掉文件上下文的典型现象是 `fopen` 返回 null、日志只有一行 `avc denied`，所以 5.3 对 `ENOENT` 之外的所有 `errno` 都打了 `ALOGE`。

---

## 七、验证方法

### 7.1 先确认「基线是什么」

```bash
adb shell dumpsys input | grep -B4 -A2 "KeyLayoutFile"     # 每个设备实际加载了哪个 .kl
adb shell dumpsys input | grep -i "KeyCharacterMapFile"    # 有 .kcm 就有优先级问题
adb shell getevent -il | grep -A8 mtk-kpd                  # vendor/product/name 三个命名依据
```

判据：`KeyLayoutFile:` 后面必须是你期望的路径。若指向 `Generic.kl`，说明按 VID/PID/名字都没匹配上——按 2.6 的表逐级对照，不要瞎猜。

### 7.2 抓真实 scanCode

```bash
adb shell getevent -c 20 -l /dev/input/eventN              # 按一下方向盘键，看 EV_KEY 的 code 与 value
```

`code` 即 scanCode，`value 1` 按下、`0` 抬起、`2` 重复。**重复事件也必须被规则覆盖**，否则长按会中途变回原键。

### 7.3 覆盖与观察

```bash
adb shell "mkdir -p /data/misc/ims && printf '164 85 -1\n163 87 -1\n' > /data/misc/ims/keymap.conf"
adb shell setprop persist.sys.ims.demo.key_remap.enable 1
adb shell setprop persist.sys.ims.demo.key_remap.version 1
adb shell dumpsys input | sed -n '/Ims Key Remap/,/^$/p'   # enabled 与 rules 是否正确
adb logcat -s EventHub | grep imsDemo                      # 命中时会打印 164 85->85 这类日志
```

`hits` 的增长是「规则真的被走到」的唯一证据；`hits` 不动而 `rules` 正确，说明 scanCode 或 deviceId 不对。

### 7.4 三个必须知道的验证陷阱

**陷阱一：`adb shell input keyevent 85` 完全绕过 `EventHub::mapKey`。** 它把已解析好的 keyCode 直接注入 dispatcher，不管你怎么改 `.kl` 或属性都「成功」——用它验证映射等于没验证。必须用实体键或 `sendevent`。

**陷阱二：`sendevent` 要成对发。** 只发 DOWN 会让 `mKeyDowns` 残留，下一次 UP 因「找不到 DOWN」被丢弃（`KeyboardInputMapper.cpp` 行 319-324 的 `Dropping key up`）。最小序列是 `EV_KEY down`、`EV_SYN`、`EV_KEY up`、`EV_SYN` 四行。

**陷阱三：`.kl` 改完必须重启。** `.kl` 在设备打开时解析一次；属性改动由我们自己做，所以 200ms 生效，两者别混。T1 用「按 100 次 + `hits` 差值」核对；T2 用 perfetto 的 `input` 轨道比较 reader 线程 slice 的 P99，增量须 ≤ 0.1ms；T5 先按 7.1 抓一遍全部键作为基线，开覆盖后再抓一遍，除规则内的键外逐字节一致。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 改了 `.kl` 完全没变 | 文件名不匹配 / 放错分区 | `dumpsys input \| grep KeyLayoutFile` | 按 2.6 命名，放 `/vendor/usr/keylayout/` 或改设备名 |
| `.kl` 改完所有键都失灵 | 标签拼错或 scanCode 重复，整份文件加载失败 | `logcat \| grep "Expected key code label"` / `"Duplicate entry"` | 改回正确标签；同一 scanCode 不能出现两次 |
| `.kl` 生效但某个键仍是旧值 | 该设备有 `.kcm` 且写了这条 scanCode | `dumpsys input \| grep KeyCharacterMapFile` | 用 5.4 的 mapKey 覆盖，优先级更高 |
| 属性开关写了 keyCode 不变 | `version` 没递增 / `enable` 为 0 | `dumpsys input \| sed -n '/Ims Key Remap/,/^$/p'` | 先递增 `version` 再开 `enable`，等够 200ms |
| `rules=0` 但文件有内容 | 规则行少于两列，或路径不对 | `logcat \| grep ImsKeyRemap` | 用 `scanCode keyCode [deviceId]` 格式 |
| `hits` 不增长 | `deviceId` 过滤掉了 | 看 2.1 里 deviceId 的来源 | 先设 `-1` 验证通路，再按需收窄 |
| 手柄按键全乱 | 手柄走 `BTN_*`，需要另一份 `.kl` 或 `usage` 行 | `getevent -il` 看是否有 `MSC_SCAN` | 按 usageCode 写 `key` 行 |
| 目标 keyCode 是 305-329，App 收不到 | 厂商分支无条件吞 | `logcat -s KeyServiceManager` | 见 5.7 的分支下移补丁 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 规则写错导致键位错乱 | 高 | 车主感知强烈 | 文件原子写 + 解析失败保留旧表 |
| 整份 `.kl` 不加载 | 高 | 全键盘失效 | 改完必须 `dumpsys` 看 `KeyLayoutFile` |
| 305-329 分支下移引入回归 | 中 | 车控键行为变化 | 只移动不改逻辑，特性开关默认关 |
| 组合键 150ms 延迟 | 中 | 单击手感变差 | 只对参与组合的键生效，规则控制在 2 条内 |
| 属性被三方 App 篡改 | 中 | 需系统签名才能写 `persist.sys.*` | 配 SELinux `property_contexts` |
| 与厂商 KeyService 冲突 | 中 | 同一键两边都想处理 | 我们只改 keyCode，不抢投递 |

回退三步：`setprop persist.sys.ims.demo.key_remap.enable 0`（≤300ms 生效，无需重启）→ `rm /data/misc/ims/keymap.conf` → 彻底移除则还原 `libinputreader.so` 与 `services.jar` 后 `stop && start`。

---

## 十、延伸问答

### Q1：为什么不能在 `KeyboardInputMapper::processKey` 里覆盖 keyCode？

**考点**：`mapKey` 的调用者不止一个。

- `processKey` 只影响**事件流**；`getKeyCodeState`（`EventHub.cpp` 行 863-883）是用目标 keyCode 在 KL 里反查 scanCode（行 869），于是「事件说按下了目标键，查询说不知道」。长按判定、`isLongPress`、无障碍服务都依赖查询一致性。
- **加分项**：`processKey` 里还有 `rotateKeyCode`（行 287），覆盖放在它之前会被再改一次；放在 `mapKey` 尾部则完全避开这类二次加工。

### Q2：`tryRemapKey` 是什么，为什么覆盖要放在它之后？

**考点**：KCM 的 behavior 表。

- `KeyCharacterMap::tryRemapKey`（行 436-469）按 `metaState` 查 `Behavior`，命中就把 keyCode 换成 `replacementKeyCode`（行 444-445）并清掉相关修饰位，典型用途是 `Ctrl + 某键` 映射成另一个键。
- 放它之后是因为我们做「最终裁决」：`outKeycode` 已过 KCM → KL → behavior 三道，再改不会被谁覆盖；而用 scanCode 匹配又不受前面命中与否影响。

### Q3：为什么规则放文件而不是属性？

**考点**：`PROP_VALUE_MAX` 与原子性。

- `PROP_VALUE_MAX = 92`（`system_properties.h` 行 41），`system_property_set.cpp` 行 270 对非 `ro.` 超长直接 `return -1`，装不下多车型的几十条规则。
- 更关键的是**多属性没有原子性**：读侧可能在 `enable=1` 与参数更新之间读到旧值。文件 + `version` 把「何时换表」交给读者，写侧用 `rename` 保证读者永远看到完整文件。

### Q4：305-329 为什么 App 收不到？改了映射还有用吗？

**考点**：`interceptKeyBeforeDispatching` 的执行顺序。

- `PhoneWindowManager` 行 2751-2757 无条件把该区间交给 `KeyServiceManager` 并 `return -1`，dispatcher 侧 `delay < 0` → `SKIP` → `dropReason = POLICY`（行 1593-1596），事件根本不进入焦点窗口查找。
- 所以「把 scanCode 映射到 324 `CAR_CONTROL`，再指望 App 收到」无效：映射生效了，但事件在 policy 层被吞。要么让厂商 KeyService 转发，要么按 5.7 调整分支顺序。

### Q5：组合键为什么要等 150ms，能不能不等？

**考点**：`KeyCombinationManager` 与 dispatcher 的推迟机制。

- `COMBINE_KEY_DELAY_MILLIS = 150`（行 54）是「两键间隔上限」；`getKeyInterceptTimeout`（行 202-217）返回 `按下时间 + 延迟`，`PhoneWindowManager` 行 2765-2768 换算后返回给 dispatcher，dispatcher 设 `TRY_AGAIN_LATER`，到点再问一次。
- 不等的唯一办法是在 native 层自己判组合（第一个键先压住不发），但那等价于「参与组合的键都要等窗口期」，延迟并没有消失，只是从 policy 挪到 reader，还破坏了单键语义。

---

> **衔接**：映射结果的全局观测见 `ims/demos/01_global_monitor`；触摸侧区域过滤见 `ims/demos/03_touch_filter`；dispatch 之后的焦点归属见 `wms/demos/02_focus_top`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
