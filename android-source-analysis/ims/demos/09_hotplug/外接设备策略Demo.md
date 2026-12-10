# Demo 09：外接设备策略（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/02_eventhub`、`ims/03_input_reader` ｜ 相关：`ims/demos/02_key_remap`、`ims/demos/10_security`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 一句话摘要：**外接设备策略不是「拦不拦」，而是「在哪一层拦、拦完还剩什么」。** 官方有两条现成通道：`excluded-input-devices.xml` 按名字在 `openDeviceLocked` 静默丢弃，`InputManager.disableInputDevice` 按 deviceId 把设备从 epoll 摘掉。前者设备根本不出现，后者设备出现但不产事件。VID/PID 白名单、强制语言布局、外接触摸降权，必须分别落在 EventHub、KeyMap/IDC、Mapper 三层。

---

## 一、场景与需求

### 1.1 手机：OTG 三件套

| 设备 | 用户预期 | 系统实际关心 |
|---|---|---|
| OTG 键盘 | 插上就能打字，布局正确 | `KEYBOARD/ALPHAKEY` + `.kl` + `.kcm` |
| OTG 鼠标 | 出现指针，滚轮可用 | `CURSOR` + `REL_X/REL_Y` |
| 蓝牙手柄 | 游戏里按键正确 | `JOYSTICK/GAMEPAD` + `BTN_*` |
| 外接触摸屏 | 坐标不偏移 | `TOUCH/TOUCH_MT` + `ABS_MT_POSITION_X/Y` |

手机默认全放行；车机相反，默认要问「这台设备凭什么进来」。

### 1.2 车机 / DVR：四种外接件，四类风险

| 场景 | 硬件事实 | 需求 | 坑在哪 |
|---|---|---|---|
| 后排屏 USB 触摸框 | `BUS_USB`，VID/PID 固定 | 只允许白名单屏 | 官方名单只认名字，改名即绕过 |
| 方向盘 / 空调面板 | MCU 转 evdev，常为内置 `BUS_HOST` | 永远不被误伤 | 按 VID/PID 一刀切会把 0:0 也拦掉 |
| DVR 调试键盘 | 临时 USB 键盘 | 可见，但不许触发全局快捷键 | 只在 App 层过滤，事件仍进分发队列 |
| 游戏手柄 / U 盘 | 乘客娱乐 | 允许手柄，拒绝存储类伪装 HID | 只看 `classes` 不够，要看 bus + VID/PID |

U 盘本身不是输入设备，不会进 EventHub；要防的是带 HID 接口的复合设备被内核枚举出 `eventN`。

### 1.3 痛点：五种「改了却没效果」

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| App 的 `onInputDeviceAdded` 里 return | 设备照样输入 | 监听只有通知语义，没有拒绝语义 |
| 改了 `.kl` 布局没变 | 字符还是英文 | 命中了 `.kcm`，或 IDC 的 `keyboard.layout` 指到别处 |
| 按 VID/PID 拦截不生效 | 有 `deny` 日志，设备仍在 | 拦在 `addDeviceLocked` 之后，事件已入 epoll |
| 白名单把内置键盘也拦了 | 车机按键全废 | 内置设备 vendor/product 常为 `0x0000` |
| `disableInputDevice` 重启又活 | 下次上电设备恢复 | 禁用状态是否持久化取决于 DataStore |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| H1 | 拒绝彻底性 | 黑名单设备插入后 `dumpsys input` 无该设备 | 100% |
| H2 | 内置零误伤 | 策略前后内置键盘 keyCode 逐条一致 | 100% |
| H3 | 生效时延 | 插入到 `deny` 日志 | ≤ 50ms |
| H4 | 布局正确率 | 目标键盘 100 次按键字符正确数 | 100% |
| H5 | 软禁用可逆 | `enableInputDevice` 后事件恢复 | 100% |
| H6 | 通知一致性 | App 收到 ADDED/CHANGED 与 `dumpsys` 一致 | 100% |
| H7 | 可观测 | 规则表、命中数、拒绝原因可从 dump 读出 | 100% |
| H8 | 回退等价 | 关闭属性后与基线完全一致 | 100% |

H2 是安全底线：内置按键是功能安全件，任何外接策略都必须先证明「不碰内置」。

### 1.5 一句话结论

**按名字拒绝用官方 XML；按 deviceId 软禁用用 `disableInputDevice`；按 VID/PID 白名单只能在 `openDeviceLocked` 读到 `EVIOCGID` 之后、`assignDescriptorLocked` 之前做；改语言布局用 IDC 的 `keyboard.layout` 或 `setCurrentKeyboardLayoutForInputDevice`，不要改 `.kl`。**

---

## 二、AOSP 原生实现全景

### 2.1 从内核节点到 App 回调的五层

```mermaid
graph TD
    K[内核 dev input eventN 创建或删除] --> IN[inotify 监听 行 753 与 759]
    IN --> RN[readNotifyLocked 行 2424]
    RN --> OD[openDeviceLocked 行 1932]
    OD --> ID[EVIOCGNAME 与 EVIOCGID 行 1956 与 1983]
    ID --> CFG[loadConfigurationLocked 行 468]
    CFG --> CLS[位掩码分类 行 2054 到 2126]
    CLS --> KM[loadKeyMapLocked 行 499]
    KM --> EP[registerDeviceForEpollLocked 行 2231]
    EP --> AD[addDeviceLocked 行 2341]
    AD --> GE[getEvents 行 1547 合成 DEVICE_ADDED]
    GE --> IR[InputReader addDeviceLocked 行 183]
    IR --> MP[InputDevice addEventHubDevice 行 144]
    MP --> IM[InputManagerService notifyInputDevicesChanged 行 2811]
    IM --> APP[InputDeviceListener 行 1757]
```

五层职责：**发现层**决定设备进不进 EventHub；**配置层**决定读哪份 `.idc/.kl/.kcm`；**装配层**决定装哪些 Mapper；**使能层**决定 epoll 是否收 fd；**通知层**只把结果告诉 App。

### 2.2 发现层：inotify 只监听两个目录

`EventHub` 构造时 `inotify_init1`（行 690），`/dev/input` 存在就监听它，否则退化为监听 `/dev`（行 694-697）；两条 watch 都是 `IN_DELETE | IN_CREATE`（行 753、759）。inotify fd 与唤醒 pipe 共用同一个 epoll（行 707-722），插拔与输入事件在同一个 `getEvents` 阻塞点。

| 事实 | 行号 | 排查含义 |
|---|---|---|
| 不监听 `IN_ATTRIB` | 753、759 | 节点权限变化不触发重扫 |
| `/dev/input` 不存在时监听 `/dev` | 694-697 | 「第一次插没反应、第二次正常」的来源 |
| `readNotifyLocked` 只处理 CREATE/DELETE | 2424-2470 | 删除走 `closeDeviceByPathLocked` |
| 目录扫描 `scanDirLocked` | 2473-2478 | 开机枚举与 inotify 共用 `openDeviceLocked` |

### 2.3 准入层：openDeviceLocked 的顺序

```cpp
// frameworks/native/services/inputflinger/reader/EventHub.cpp 行 1932-1991 节选
void EventHub::openDeviceLocked(const std::string& devicePath) {
    for (const auto& [deviceId, device] : mDevices) {
        if (device->path == devicePath) { return; }               // 行 1938-1943 去重
    }
    int fd = open(devicePath.c_str(), O_RDWR | O_CLOEXEC | O_NONBLOCK); // 行 1947
    if (fd < 0) { ALOGE("could not open %s", devicePath.c_str()); return; }
    InputDeviceIdentifier identifier;
    if (ioctl(fd, EVIOCGNAME(sizeof(buffer) - 1), &buffer) < 1) {  // 行 1956
        ALOGE("Could not get device name");
    } else { identifier.name = buffer; }
    for (size_t i = 0; i < mExcludedDevices.size(); i++) {        // 行 1964
        if (identifier.name == mExcludedDevices[i]) {
            ALOGI("ignoring event id %s driver %s", devicePath.c_str(), item.c_str());
            close(fd); return;                                    // 行 1971 官方名字黑名单
        }
    }
    struct input_id inputId;
    if (ioctl(fd, EVIOCGID, &inputId)) { close(fd); return; }     // 行 1983
    identifier.bus = inputId.bustype;                             // 行 1988
    identifier.product = inputId.product;
    identifier.vendor = inputId.vendor;
    identifier.version = inputId.version;                         // 行 1991
```

顺序是**去重 → open → 名字 → 官方排除名单 → 驱动版本 → VID/PID → descriptor**。官方名单在行 1964 生效，早于 VID/PID；内容来自 `InputManagerService.getExcludedDeviceNames`（行 3042-3059），解析 `/system/etc/excluded-input-devices.xml` 与 `/vendor/etc/excluded-input-devices.xml`（常量行 157，解析器 `ConfigurationProcessor` 行 37-54）。**它只认 `name`，不认 VID/PID**，这是原生能力的天花板。本基线也没有 `getDeviceInfo` 函数；对应能力是 `getDeviceIdentifier`（行 764-769）与 `getDeviceClasses`（行 770-776）。内置 `mtk-kpd` 的 vendor/product 为 0，任何白名单都必须显式排除。

### 2.4 配置层：idc、kl、kcm 怎么选

```cpp
// frameworks/native/libs/input/Keyboard.cpp 行 48-66 节选
if (deviceConfiguration) {
    String8 keyLayoutName;
    if (deviceConfiguration->tryGetProperty(String8("keyboard.layout"), keyLayoutName)) {
        loadKeyLayout(deviceIdentifier, keyLayoutName.c_str());        // 行 54
    }
    String8 keyCharacterMapName;
    if (deviceConfiguration->tryGetProperty(String8("keyboard.characterMap"),
                                            keyCharacterMapName)) {
        loadKeyCharacterMap(deviceIdentifier, keyCharacterMapName.c_str()); // 行 66
    }
    if (isComplete()) { return OK; }
}
if (probeKeyMap(deviceIdentifier, "")) { return OK; }              // 行 82 按 VID/PID 或名字
if (probeKeyMap(deviceIdentifier, "Generic")) { return OK; }       // 行 88 通用兜底
```

**`.idc` 的 `keyboard.layout` 与 `keyboard.characterMap` 优先级最高**，它把「按 VID/PID 找同名文件」改写成「加载指定名字的 `.kl/.kcm`」。命名顺序是 `Vendor_%04x_Product_%04x_Version_%04x` → `Vendor_%04x_Product_%04x` → 设备名 `getCanonicalName`；搜索根依次是 `/product`、`/system_ext`、`/odm`、`/vendor`、`/apex/com.android.input.config/etc`、`$ANDROID_ROOT`，最后才是 `/data/system/devices/`（`InputDevice.cpp` 行 32-45、55-88、91-126）。

| 想改什么 | 改哪个文件 | 生效时机 | 备注 |
|---|---|---|---|
| 物理键 → keyCode | `.kl` | 设备打开时 | 写错标签整份不加载 |
| keyCode → 字符 | `.kcm` | 设备打开时 | 受 `tryRemapKey` 影响 |
| 指定设备用哪份表 | `.idc` 的 `keyboard.layout` | 设备打开时 | 优先级最高 |
| 运行时换字符表 | KCM overlay | `reloadKeyboardLayouts` 后 | `setCurrentKeyboardLayoutForInputDevice` |

### 2.5 分类层：类别完全由位掩码决定

```cpp
// frameworks/native/services/inputflinger/reader/EventHub.cpp 行 2065-2100 节选
bool haveKeyboardKeys =
        device->keyBitmask.any(0, BTN_MISC) || device->keyBitmask.any(BTN_WHEEL, KEY_MAX + 1);
bool haveGamepadButtons = device->keyBitmask.any(BTN_MISC, BTN_MOUSE) ||
        device->keyBitmask.any(BTN_JOYSTICK, BTN_DIGI);
if (haveKeyboardKeys || haveGamepadButtons) {
    device->classes |= InputDeviceClass::KEYBOARD;                    // 行 2069
}
if (device->keyBitmask.test(BTN_MOUSE) && device->relBitmask.test(REL_X) &&
    device->relBitmask.test(REL_Y)) {
    device->classes |= InputDeviceClass::CURSOR;                      // 行 2076
}
if (device->absBitmask.test(ABS_MT_POSITION_X) &&
    device->absBitmask.test(ABS_MT_POSITION_Y)) {
    if (device->keyBitmask.test(BTN_TOUCH) || !haveGamepadButtons) {
        device->classes |= (InputDeviceClass::TOUCH | InputDeviceClass::TOUCH_MT); // 行 2095
    }
} else if (device->keyBitmask.test(BTN_TOUCH) && device->absBitmask.test(ABS_X) &&
           device->absBitmask.test(ABS_Y)) {
    device->classes |= InputDeviceClass::TOUCH;
}
```

| 类别 | 判定条件 | 行号 |
|---|---|---|
| KEYBOARD | 有键盘键或手柄键 | 2065-2071 |
| CURSOR | `BTN_MOUSE` + `REL_X/Y` | 2074-2077 |
| ROTARY_ENCODER | IDC `device.type=rotaryEncoder` | 2080-2085 |
| TOUCH / TOUCH_MT | `ABS_MT_POSITION_X/Y` 且 `BTN_TOUCH` 或非手柄 | 2090-2096 |
| JOYSTICK | 手柄键 + 至少一个手柄用途的绝对轴 | 2114-2124 |
| SENSOR / SWITCH / VIBRATOR | 加速度计 / 任意 `EV_SW` / `FF_RUMBLE` | 2127、2131-2135、2139-2141 |
| EXTERNAL | IDC `device.internal=false` 或 USB/BT | 503-512、2221-2223 |

这张表是「怎么识别键盘/鼠标/触摸/手柄」的唯一正确答案：**不看名字，看 `EVIOCGBIT`**。按名字写规则，改名工具就能绕过；按类别写规则，杂牌触摸框也落在 `TOUCH_MT` 里，仍然拦不住「哪一台」。

### 2.6 丢弃层：没有类别就静默离开

`EventHub.cpp` 行 2198-2203 的 `if (classes == 0) { ALOGV("Dropping device"); return; }` 是第二道闸，默认日志级别看不到。`addDeviceLocked`（行 2341-2344）先写 statsd atom `INPUTDEVICE_REGISTERED`，再 `mOpeningDevices.push_back`。因此**准入补丁必须放在 `addDeviceLocked` 之前**，否则统计里会出现「注册成功但实际被拒」的脏数据。

| 检查点 | 行号 | 拒绝后设备是否可见 |
|---|---|---|
| 官方名字名单 | 1964-1971 | 否，close fd |
| 自建 VID/PID 准入 | 1991 之后 | 否，close fd |
| 类别为空 | 2198-2203 | 否，return 但 fd 已泄漏到函数结束前 |
| 不装 Mapper | `InputDevice.cpp` 144-232 | 是，`sources=0` |
| `disableDevice` | 行 2311-2323 | 是，`Enabled: false` |

### 2.7 上报层：三类合成事件与 InputReader 分派

```cpp
// frameworks/native/services/inputflinger/reader/EventHub.cpp 行 1558-1618 节选
for (auto it = mClosingDevices.begin(); it != mClosingDevices.end();) {
    event->type = DEVICE_REMOVED;                                    // 行 1565
    event += 1;
    it = mClosingDevices.erase(it);
    mNeedToSendFinishedDeviceScan = true;                            // 行 1569
}
if (mNeedToScanDevices) {
    mNeedToScanDevices = false;
    scanDevicesLocked();                                             // 行 1576
    mNeedToSendFinishedDeviceScan = true;
}
while (!mOpeningDevices.empty()) {
    event->type = DEVICE_ADDED;                                      // 行 1586
    event += 1;
    mDevices.insert_or_assign(device->id, std::move(device));        // 行 1600
    mNeedToSendFinishedDeviceScan = true;
}
if (mNeedToSendFinishedDeviceScan) {
    event->type = FINISHED_DEVICE_SCAN;                              // 行 1613
    mNeedToSendFinishedDeviceScan = false;
}
```

`InputReader` 在行 164-172 分派：`DEVICE_ADDED → addDeviceLocked`、`DEVICE_REMOVED → removeDeviceLocked`、`FINISHED_DEVICE_SCAN → handleConfigurationChangedLocked`。**三类事件都是延迟上报**：内核变化先入队，下一次 `getEvents` 才吐出来；`FINISHED_DEVICE_SCAN` 是一批变更的结束标记，不是「单设备就绪」。`InputReader::addDeviceLocked`（行 183-225）再用 `isIgnored()` 过滤：`InputDevice.h` 行 72 定义为 `!getMapperCount()`，所以「EventHub 认了、但没装 Mapper」的设备被标记为 `ignored non-input device`。

### 2.8 装配层：Mapper 决定设备「是什么」

```cpp
// frameworks/native/services/inputflinger/reader/InputDevice.cpp 行 195-215 节选
if (keyboardSource != 0) {
    mappers.push_back(std::make_unique<KeyboardInputMapper>(
            *contextPtr, keyboardSource, keyboardType));              // 行 195-197
}
if (classes.test(InputDeviceClass::TOUCH_MT)) {
    mappers.push_back(std::make_unique<MultiTouchInputMapper>(*contextPtr)); // 行 206-207
} else if (classes.test(InputDeviceClass::TOUCH)) {
    mappers.push_back(std::make_unique<SingleTouchInputMapper>(*contextPtr)); // 行 208-210
}
if (classes.test(InputDeviceClass::JOYSTICK)) {
    mappers.push_back(std::make_unique<JoystickInputMapper>(*contextPtr)); // 行 213-215
}
bumpGeneration();                                                    // 行 230
```

**「不装 Mapper」不等于「设备消失」**：设备仍在 `dumpsys input` 的 Event Hub State 里，`Enabled: true`，但 `sources=0`、不产事件、App 仍会收到 `DEVICE_ADDED`。这适合「键盘可以插，但触摸屏不许控车」；要设备彻底不可见，必须用 2.3 的 `close(fd)` 或 3.1 的官方 XML。

### 2.9 通知层与官方软禁用

Native 回调 `notifyInputDevicesChanged`（`InputManagerService.java` 行 2811-2821）把新设备数组交给 `MSG_DELIVER_INPUT_DEVICES_CHANGED`，`deliverInputDevicesChanged`（行 1036-1076）算出 `deviceId + generation` 列表，再逐个通知 listener。App 侧 `InputManager.onInputDevicesChanged`（行 1466-1512）比对旧表：消失发 REMOVED、generation 变发 CHANGED、新增发 ADDED；详情再用 `getInputDevice`（行 334）查。

| 通道 | 权限 | 语义 | 行号 |
|---|---|---|---|
| `excluded-input-devices.xml` | 无，需写系统分区 | 设备不出现 | IMS 3042-3059 |
| `disableInputDevice` | `DISABLE_INPUT_DEVICE` signature | 设备可见、无事件、可逆 | `InputManager.java` 459、IMS 955-975 |
| `enableInputDevice` | 同上 | 重新注册 epoll | `EventHub.cpp` 2289-2309 |
| `disableDevice` native | 无 | 摘 epoll，fd 保留 | `EventHub.cpp` 2311-2323 |

`disableInputDevice` 之后 App 会收到一次 `CHANGED`，因为 `setEnabled` 会 `bumpGeneration`；不要把它误判成新设备。`DISABLE_INPUT_DEVICE` 是 `signature`（Manifest 行 4876-4878），所以这条通道天生只对系统签名应用开放。

### 2.10 端到端时序

```mermaid
sequenceDiagram
    participant HW as USB 设备
    participant EH as EventHub
    participant IR as InputReader
    participant ID as InputDevice
    participant IMS as InputManagerService
    participant APP as 系统应用
    HW->>EH: 内核创建 dev input eventN
    EH->>EH: inotify IN_CREATE 触发 readNotifyLocked
    EH->>EH: openDeviceLocked 读 name 与 VID PID
    EH->>EH: loadConfigurationLocked 与 loadKeyMapLocked
    EH->>EH: classes 位掩码分类 与 epoll 注册
    EH-->>IR: getEvents 返回 DEVICE_ADDED
    IR->>ID: createDeviceLocked 与 addEventHubDevice
    ID->>ID: 按 classes 装配 Mapper
    IR->>IMS: notifyInputDevicesChanged
    IMS->>APP: onInputDeviceAdded deviceId
    APP->>IMS: getInputDevice deviceId 查详情
    APP->>IMS: disableInputDevice deviceId 可选软禁用
    Note over EH,APP: 要彻底拒绝必须在 openDeviceLocked 内 close fd
```

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 按名字静默拒绝 | `EventHub.cpp` 行 1964-1971 + XML | 设备不进列表，App 无感知 |
| 按 deviceId 软禁用 | `InputManager.java` 行 459、`EventHub.cpp` 行 2311 | 设备可见但无事件，可逆 |
| 按设备选表 | `InputDevice.cpp` 行 55-88 | VID/PID/版本/名字四级 |
| 强制语言布局 | `Keyboard.cpp` 行 52-66 | IDC 的 `keyboard.layout` 优先级最高 |
| 运行时换字符表 | `EventHub.cpp` 行 1300-1307 | KCM overlay `combine` |
| 类别识别 | `EventHub.cpp` 行 2054-2126 | 完全由位掩码决定 |
| 通知 App | `InputManager.java` 行 1757-1812 | 只有观察语义 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 官方 XML 按 VID/PID 过滤 | 解析器只读 `name` | `ConfigurationProcessor.java` 行 37-54 |
| App 侧直接拒绝设备 | 监听接口无返回值 | `InputManager.java` 行 1757-1780 |
| 插拔后自动重读 IDC | 配置只在 `openDeviceLocked` 读一次 | `EventHub.cpp` 行 2030、468-486 |
| 只靠 `classes` 区分「哪一台触摸框」 | 同类设备位掩码相同 | `EventHub.cpp` 行 2090-2096 |
| disable 一定跨重启保持 | 取决于 DataStore 持久化 | `InputManagerService.java` 行 1593-1611 |

### 3.3 为什么边界画在这里

AOSP 把「设备身份」定义成**内核给的只读事实**（name/bus/vendor/product/version/descriptor），把「设备策略」留给产品层。官方只提供两个最保守的旋钮：按名字排除（最不容易误伤）和按 id 软禁用（最可逆）。VID/PID 白名单、按 bus 区分内外置、按类别降权，都不在原生策略模型里，必须改 EventHub 或 Mapper；这不是遗漏，而是**策略属于车型配置，不该进 AOSP 通用代码**。

---

## 四、定制方案设计与选型

### 4.1 四个拦截点对比

| 方案 | 改哪里 | 设备可见性 | 可逆 | 适用 |
|---|---|---|---|---|
| A 官方 XML | `/vendor/etc/excluded-input-devices.xml` | 完全不可见 | 改文件 + 重启 | 按名字封杀杂牌 |
| B EventHub 准入 | `EventHub.cpp` 行 1991 后 | 完全不可见 | 属性开关 | VID/PID 白名单 |
| C Mapper 降权 | `InputDevice.cpp` 行 206-210 | 可见但无触摸 | 属性开关 | 键盘可插、触摸不可控车 |
| D 软禁用 | `InputManager.disableInputDevice` | 可见但无事件 | 立即 `enable` | 运行时临时封禁 |

选 **A + B + D**：A 是产线静态名单，B 是车型 VID/PID 白名单，D 是运行时人工封禁。C 只在「同一台设备既要保留键盘又要砍掉触摸」时使用，因为它会让 `sources` 与 `classes` 不一致，排查成本最高。

### 4.2 匹配维度对比

设备名精度低且可改；VID/PID 精度高，但同芯片多产品会误伤；加 Version 最精确，但版本号常为 0；descriptor 最精确，但插口变化会变。本 Demo 用 **bus + VID/PID + 可选 name** 三条件，并且只对 `BUS_USB/BUS_BLUETOOTH` 生效，从根上避免误伤内置设备。

### 4.3 选定架构

```mermaid
graph TD
    XML[vendor etc excluded-input-devices.xml] --> EH[EventHub mExcludedDevices 行 1964]
    CONF[data misc ims hotplug.conf] --> POL[ImsHotplugPolicy 只读快照]
    PROP[persist.sys.ims.demo.hotplug.enable] --> POL
    POL --> GATE[openDeviceLocked 行 1991 后准入]
    GATE -->|deny| CLOSE[close fd 设备不可见]
    GATE -->|allow| CFG[loadConfigurationLocked 与 KeyMap]
    CFG --> MAP[Mapper 装配 行 195-210]
    POL --> DUMP[dumpsys input 规则与计数]
    APP[系统应用 HotplugPolicyMonitor] --> D[disableInputDevice 软禁用]
    APP --> L[setCurrentKeyboardLayoutForInputDevice]
```

### 4.4 影响面

准入逻辑在 `EventHub` 的 `mLock` 内，每台设备只多一次文件读与最多 32 条规则比较，风险主要在「误伤内置件」：必须显式跳过 `vid==0 && pid==0` 与非 USB/BT。被拒设备不再产生 `DEVICE_ADDED`，所以拒绝计数必须进 dump，不能只依赖 App 日志；KCM overlay 会改变字符映射，只对指定 VID/PID 绑定。

---

## 五、完整实现

### 5.1 属性与规则文件

| 名字 | 类型 | 默认 | 作用 |
|---|---|---|---|
| `persist.sys.ims.demo.hotplug.enable` | bool | 0 | 总开关 |
| `persist.sys.ims.demo.hotplug.mode` | int | 0 | 0 关闭；1 只记录；2 黑名单；3 白名单 |
| `persist.sys.ims.demo.hotplug.log` | bool | 0 | 每次 open 打一行 |
| `/data/misc/ims/hotplug.conf` | 文件 | 不存在 | 每行 `allow|deny vid pid [name]` |

**为什么用文件而不是属性**：一条规则约 20 字节，属性值上限 92 字节（`system_properties.h` 行 41），放不下多车型；多个属性之间也没有原子性。文件 + `enable` 开关把「何时换表」交给读写双方：写侧 `rename` 原子替换，读侧每次 open 重读（插拔频率极低）。

### 5.2 新增 `ImsHotplugPolicy.h` / `.cpp`

```cpp
// frameworks/native/services/inputflinger/reader/ImsHotplugPolicy.h
#pragma once
#include <cstdint>
#include <string>
#include <vector>
namespace android {
struct HotplugRule { bool allow; uint16_t vid; uint16_t pid; std::string name; };
class ImsHotplugPolicy {
public:
    static ImsHotplugPolicy& get();
    bool check(uint16_t bus, uint16_t vid, uint16_t pid, const std::string& name);
    void dump(std::string& out) const;
private:
    ImsHotplugPolicy() = default;
    bool reloadIfNeeded() const;
    static bool parse(const std::string& path, std::vector<HotplugRule>* out);
    mutable int32_t mVersion{-1};
    mutable std::vector<HotplugRule> mRules;
    mutable uint64_t mAllowed{0};
    mutable uint64_t mDenied{0};
};
} // namespace android
```

```cpp
// frameworks/native/services/inputflinger/reader/ImsHotplugPolicy.cpp
#include "ImsHotplugPolicy.h"
#include <android-base/stringprintf.h>
#include <cutils/properties.h>
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
namespace android {
namespace {
constexpr const char* kEnable = "persist.sys.ims.demo.hotplug.enable";
constexpr const char* kMode   = "persist.sys.ims.demo.hotplug.mode";
constexpr const char* kLog    = "persist.sys.ims.demo.hotplug.log";
constexpr const char* kRules  = "/data/misc/ims/hotplug.conf";
constexpr size_t kMaxRules = 32;
} // namespace

ImsHotplugPolicy& ImsHotplugPolicy::get() { static ImsHotplugPolicy s; return s; }

bool ImsHotplugPolicy::reloadIfNeeded() const {
    const int32_t version = property_get_int32(kMode, 0);
    if (version == mVersion) return true;
    std::vector<HotplugRule> rules;
    if (!parse(kRules, &rules)) {
        ALOGE("ImsHotplugPolicy: parse failed, keep previous table");
        return false;
    }
    mRules = std::move(rules);
    mVersion = version;
    ALOGI("ImsHotplugPolicy: mode=%d rules=%zu", version, mRules.size());
    return true;
}

bool ImsHotplugPolicy::check(uint16_t bus, uint16_t vid, uint16_t pid,
                             const std::string& name) {
    if (!property_get_bool(kEnable, false)) return true;
    const int32_t mode = property_get_int32(kMode, 0);
    if (mode == 0) return true;
    reloadIfNeeded();
    if (vid == 0 && pid == 0) return true;            // 内置设备永不参与策略
    if (bus != BUS_USB && bus != BUS_BLUETOOTH) return true;
    bool matched = false;
    bool allow = (mode == 3);                         // 白名单模式默认拒绝
    for (const HotplugRule& r : mRules) {
        if (r.vid != vid || r.pid != pid) continue;
        if (!r.name.empty() && r.name != name) continue;
        matched = true; allow = r.allow; break;
    }
    if (mode == 3 && !matched) allow = false;
    if (allow) mAllowed++; else mDenied++;
    if (property_get_bool(kLog, false)) {
        ALOGI("ImsHotplugPolicy: bus=%04x vid=%04x pid=%04x -> %s",
              bus, vid, pid, allow ? "allow" : "deny");
    }
    return allow;
}

bool ImsHotplugPolicy::parse(const std::string& path, std::vector<HotplugRule>* out) {
    FILE* fp = fopen(path.c_str(), "re");
    if (fp == nullptr) {
        if (errno != ENOENT) ALOGE("cannot open %s: %s", path.c_str(), strerror(errno));
        return true;
    }
    char line[160];
    while (fgets(line, sizeof(line), fp) != nullptr && out->size() < kMaxRules) {
        if (line[0] == '#' || line[0] == '\n') continue;
        char action[16] = {}; unsigned vid = 0, pid = 0; char name[96] = {};
        const int n = sscanf(line, "%15s %x %x %95s", action, &vid, &pid, name);
        if (n < 3 || (strcmp(action, "allow") != 0 && strcmp(action, "deny") != 0)) {
            ALOGE("ImsHotplugPolicy: bad line %s", line);
            continue;
        }
        out->push_back({strcmp(action, "allow") == 0,
                        static_cast<uint16_t>(vid), static_cast<uint16_t>(pid), name});
    }
    fclose(fp);
    return true;
}

void ImsHotplugPolicy::dump(std::string& out) const {
    out += android::base::StringPrintf(
            "Ims Hotplug Policy: mode=%d rules=%zu allowed=%" PRIu64 " denied=%" PRIu64 "\n",
            mVersion, mRules.size(), mAllowed, mDenied);
    for (const HotplugRule& r : mRules) {
        out += android::base::StringPrintf("  %s %04x:%04x %s\n",
                r.allow ? "allow" : "deny", r.vid, r.pid,
                r.name.empty() ? "*" : r.name.c_str());
    }
}
} // namespace android
```

三个实现决策：**内置设备先行放行**，避免 `0:0` 被白名单误杀；**解析失败保留旧表**，写坏文件不能把整车输入废掉；**只对 USB/BT 生效**，因为 MCU 转出来的内置设备可能也是 `BUS_HOST`。

### 5.3 补丁：EventHub 准入

```diff
--- a/frameworks/native/services/inputflinger/reader/EventHub.cpp
+++ b/frameworks/native/services/inputflinger/reader/EventHub.cpp
@@ 行 40-43 include 区 @@
 #include <cutils/properties.h>
+#include "ImsHotplugPolicy.h"
@@ 行 1991 之后，identifier 四个字段已赋值、assignDescriptorLocked 之前 @@
     identifier.version = inputId.version;
+
+    // IMS Demo 09：VID/PID 准入。放在 descriptor 与 epoll 之前，拒绝成本最低。
+    if (!ImsHotplugPolicy::get().check(identifier.bus, identifier.vendor,
+                                       identifier.product, identifier.name)) {
+        ALOGI("HotplugDemo: deny path=%s name=%s id=%04x:%04x",
+              devicePath.c_str(), identifier.name.c_str(),
+              identifier.vendor, identifier.product);
+        close(fd);
+        return;
+    }
 
     // Get device physical location.
```

拒绝后**不会**产生 `DEVICE_ADDED`，也不会有 statsd atom，App 完全无感。若希望「拒绝但可观测」，把 `close(fd); return;` 换成 `device->disable()` 并继续注册，代价是设备会出现在列表里。规则表挂进 `dumpsys input` 只需在 `EventHub::dump` 末尾（行 2545-2549，release lock 之后）加一行 `ImsHotplugPolicy::get().dump(dump);`，因为 `dumpsys input` 第一段就是 `EventHub::dump`（`InputReader::dump` 行 803）。

### 5.4 Java 侧：监听 + 软禁用 + 布局绑定

```java
// packages/apps/CarImsDemo/src/com/demo/ims/hotplug/HotplugPolicyMonitor.java
// 需要 platform_apis，因为 disableInputDevice 与 IInputManager 均为 @hide
package com.demo.ims.hotplug;

import android.content.Context;
import android.hardware.input.InputManager;
import android.hardware.input.IInputManager;
import android.os.Handler;
import android.os.Looper;
import android.os.ServiceManager;
import android.os.SystemProperties;
import android.util.Log;
import android.view.InputDevice;

public final class HotplugPolicyMonitor implements InputManager.InputDeviceListener {
    private static final String TAG = "HotplugDemo";
    private final InputManager mIm;
    private final IInputManager mImm;

    public HotplugPolicyMonitor(Context context) {
        mIm = (InputManager) context.getSystemService(Context.INPUT_SERVICE);
        mImm = IInputManager.Stub.asInterface(ServiceManager.getService(Context.INPUT_SERVICE));
    }

    public void register() {
        mIm.registerInputDeviceListener(this, new Handler(Looper.getMainLooper())); // 行 478
    }

    @Override
    public void onInputDeviceAdded(int deviceId) {
        InputDevice dev = mIm.getInputDevice(deviceId);            // 行 334
        if (dev == null) return;
        Log.i(TAG, "ADDED id=" + deviceId + " name=" + dev.getName()
                + " vid=" + Integer.toHexString(dev.getVendorId())
                + " pid=" + Integer.toHexString(dev.getProductId())
                + " external=" + dev.isExternal()
                + " keyboard=" + dev.getKeyboardType());
        if (shouldDisable(dev)) {
            mIm.disableInputDevice(deviceId);                      // 行 459
            Log.w(TAG, "disabled device " + deviceId);
        }
        bindLayout(dev);
    }

    private boolean shouldDisable(InputDevice dev) {
        return SystemProperties.getBoolean("persist.sys.ims.demo.hotplug.soft_disable", false)
                && dev.isExternal()
                && dev.supportsSource(InputDevice.SOURCE_TOUCHSCREEN)
                && !SystemProperties.get("persist.sys.ims.demo.hotplug.touch_whitelist", "")
                        .contains(String.format("%04x:%04x", dev.getVendorId(), dev.getProductId()));
    }

    private void bindLayout(InputDevice dev) {
        if (!dev.isExternal() || dev.getKeyboardType() != InputDevice.KEYBOARD_TYPE_ALPHABETIC) {
            return;
        }
        String descriptor = SystemProperties.get("persist.sys.ims.demo.hotplug.layout", "");
        if (descriptor.isEmpty()) return;
        try {
            mImm.setCurrentKeyboardLayoutForInputDevice(dev.getIdentifier(), descriptor);
            Log.i(TAG, "layout " + descriptor + " -> " + dev.getDescriptor());
        } catch (Exception e) {
            Log.e(TAG, "bindLayout failed", e);
        }
    }

    @Override public void onInputDeviceRemoved(int deviceId) { Log.i(TAG, "REMOVED " + deviceId); }
    @Override public void onInputDeviceChanged(int deviceId) { Log.i(TAG, "CHANGED " + deviceId); }
}
```

三个注意点：`dev.getIdentifier()` 返回 `InputDeviceIdentifier`，是 `@hide` 类型，必须 `platform_apis: true`；`setCurrentKeyboardLayoutForInputDevice` 需要 `SET_KEYBOARD_LAYOUT`（`signature`，Manifest 行 4505-4506）；`disableInputDevice` 之后 `onInputDeviceChanged` 会来一次，因为 `setEnabled` 会 `bumpGeneration`。

### 5.5 布局生效链：改 IDC 要重插，改 KCM overlay 不用

`.idc` 的 `keyboard.layout` 只在 `KeyMap::load` 时读（`Keyboard.cpp` 行 52-66），改完必须重插或重启；`setCurrentKeyboardLayoutForInputDevice`（IMS 行 1593-1611）会发 `MSG_RELOAD_KEYBOARD_LAYOUTS`（行 1609），经 JNI `nativeReloadKeyboardLayouts` 请求 `CHANGE_KEYBOARD_LAYOUTS`（JNI 行 2088-2093），再走 `InputDevice::configure` 的 overlay 分支（`InputDevice.cpp` 行 269-283），最终由 `EventHub::setKeyboardLayoutOverlay` 的 `keyCharacterMap->combine`（`EventHub.cpp` 行 1300-1307）合并到现有 KCM。**它不会重新打开设备，也不重读 `.idc`**；要整体换 `.kl` 只能重插或重启，因为 `KeyMap::load` 只在设备构造与 `loadKeyMapLocked` 时执行（行 499-501、2160）。

---

## 六、集成与编译

| 改动 | 编进哪个模块 | 依据 |
|---|---|---|
| `reader/EventHub.cpp`、`ImsHotplugPolicy.cpp` | `libinputreader.so` | `reader/Android.bp` 行 35-37、85-90 |
| `HotplugPolicyMonitor.java` | 系统 App apk | `platform_apis: true` |
| `excluded-input-devices.xml` | 无需编译 | 放 `/vendor/etc/` 或 `/system/etc/` |
| `.idc/.kl/.kcm` | 无需编译 | `PRODUCT_COPY_FILES` 到 `/vendor/usr/...` |

```bash
cd /path/to/aosp && source build/envsetup.sh && lunch full_aosp_64_bsp-userdebug
m libinputreader -j32 && mmma packages/apps/CarImsDemo
adb root && adb remount
adb push out/target/product/aosp_64_bsp/system/lib64/libinputreader.so /system/lib64/
adb install -r out/target/product/aosp_64_bsp/system/app/CarImsDemo/CarImsDemo.apk
adb shell stop && adb shell start
```

**必须 `stop && start`**：`EventHub` 在 system_server 内，`libinputreader.so` 已映射，push 覆盖不会热加载；只改 XML 或 IDC 也要重启输入栈。SELinux 两处：`property_contexts` 给 `persist.sys.ims.demo.hotplug.` 定类型；`file_contexts` 给 `/data/misc/ims(/.*)?` 定类型并允许 `system_server` 读写。漏掉文件上下文时 `fopen` 返回 null，日志只有一行 `avc denied`。

---

## 七、验证方法

### 7.1 先建立基线

```bash
adb shell dumpsys input | grep -E "Device [0-9]+:|Classes:|Identifier:|KeyLayoutFile|KeyCharacterMapFile"
adb shell getevent -il | grep -E "add device|name:|vendor|product|bus"
adb shell cat /vendor/etc/excluded-input-devices.xml 2>/dev/null
adb logcat -s EventHub | grep "ignoring event id"
```

判据：`Identifier: bus=0x..., vendor=0x..., product=0x...` 必须与 `getevent -il` 一致；`KeyLayoutFile` 必须指向预期文件，若指向 `Generic.kl`，说明 VID/PID 与名字都没命中。

### 7.2 开策略并插拔

```bash
adb shell "mkdir -p /data/misc/ims && printf 'allow 1234 5678 MyTouch\n' > /data/misc/ims/hotplug.conf"
adb shell setprop persist.sys.ims.demo.hotplug.enable 1
adb shell setprop persist.sys.ims.demo.hotplug.mode 3
adb shell setprop persist.sys.ims.demo.hotplug.log 1
adb logcat -s EventHub | grep HotplugDemo
adb shell dumpsys input | sed -n '/Ims Hotplug Policy/,/^$/p'
```

**预期现象**：白名单命中时出现 `allow` 日志，设备正常出现；未命中时出现 `deny path=... name=... id=...`，`dumpsys input` 无该设备，`getevent` 仍能看到内核节点（内核枚举与 EventHub 无关）。`denied` 计数必须随每次插入递增。

### 7.3 软禁用与布局

```bash
adb shell setprop persist.sys.ims.demo.hotplug.soft_disable true
adb shell dumpsys input | grep -A8 "Device .*Touch"     # Enabled 变 false
adb shell getevent -lt /dev/input/eventN                # 应该没有任何事件
```

布局验证不要只看 `KeyCharacterMapFile` 就结束，要实际按键：外接键盘按 `A`，`getevent` 看 `code`，App 看字符。若 `KeyCharacterMapFile` 已变但字符没变，说明 overlay 没 merge 成功，检查 `getKeyboardLayoutOverlay` 是否返回两元素数组（`InputManagerService.java` 行 3226-3254）。

### 7.4 数据口径

H1 看 `dumpsys input` 是否还有黑名单设备；H2 用策略前后内置键盘逐键 keyCode 对比；H3 取 `logcat` 时间戳差；H5 看 `disable` 后 `getevent` 是否为 0、`enable` 后是否恢复；H7 读 `dumpsys` 的 `Ims Hotplug Policy` 段，确认 rules 与 denied 同步增长。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 插拔后 App 收不到 ADDED | 被准入拒绝，或类别为空 | `logcat -s EventHub` 看 `deny` 与 `Dropping device` | 先关 `enable` 复测；再核对 VID/PID |
| 规则写了但不生效 | `mode` 没切到 2/3，或 `enable` 为 0 | `dumpsys input` 的 `mode=` 与 `rules=` | 先设 `enable=1`、`mode=3` |
| 内置键盘被误伤 | 白名单把 `0:0` 也拦了 | `getevent -il` 的 vendor/product | 代码已放行 `vid==0 && pid==0` |
| VID/PID 对不上 | 十六进制大小写或前导零 | `dumpsys` 与 `getevent` 逐位比对 | 统一 `%04x` 小写 |
| 改了 `.idc` 没变化 | 配置只在设备打开时读 | `dumpsys` 的 `ConfigurationFile` | 重插或重启；运行时用 KCM overlay |
| `.kl` 改了整键盘废 | 标签拼错，整份文件不加载 | `logcat` 搜 `Expected key code label` | 改回正确标签，同 scanCode 不能重复 |
| `disableInputDevice` 抛异常 | 调用方无 `DISABLE_INPUT_DEVICE` | 看 `avc` 与异常堆栈 | 系统签名 + manifest 声明 |
| `dumpsys` 有设备但无触摸 | Mapper 被降权，或 `classes` 无 TOUCH | 看 `Classes:` 与 `sources=` | 关 `block_external_touch`；查位掩码 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 白名单误伤内置件 | 高 | 车机自身按键/触摸失效 | 强制跳过 `vid==0 && pid==0` 与非 USB/BT |
| 规则文件写坏 | 高 | 解析失败导致策略异常 | 解析失败保留旧表；单行错误只跳过 |
| 拒绝过于彻底 | 中 | 售后诊断键盘也插不进去 | 保留 `mode=1` 只记录；预留调试口 |
| 软禁用不可逆 | 中 | 设备一直不可用 | `enableInputDevice` 立即恢复，不落盘 |
| 布局 overlay 冲突 | 中 | 与厂商布局 APK 抢同一设备 | 只对指定 VID/PID 绑定，启动打印生效表 |
| 版本漂移 | 中 | 升级后行号/接口变化 | 补丁夹在 `EVIOCGID` 与 `assignDescriptorLocked` 之间 |

回退三步：`setprop persist.sys.ims.demo.hotplug.enable 0`（下一次 open 即恢复）→ `rm /data/misc/ims/hotplug.conf` → 还原 `libinputreader.so` 后 `stop && start`。若用了官方 XML，删文件并重启即可，不需要重新编译。

---

## 十、延伸问答

### Q1：为什么 App 的 `InputDeviceListener` 不能拒绝设备？

**考点**：监听语义 vs 策略语义。

- `InputManager.InputDeviceListener` 只有三个 `void` 回调（`InputManager.java` 行 1757-1780），没有返回值；设备列表在 `InputManagerService.deliverInputDevicesChanged`（行 1036-1076）里已经生成，App 只是被动接收 `deviceId`。
- 能拒绝的只有三处：`EventHub::openDeviceLocked` 的 `close(fd)`（行 1947-1971）、`InputDevice::addEventHubDevice` 不装 Mapper（行 144-232）、`EventHub::disableDevice` 摘 epoll（行 2311-2323）。
- **加分项**：`disableInputDevice` 需要 `DISABLE_INPUT_DEVICE`（`signature`，Manifest 行 4876-4878），所以「系统 App 能软禁用」不等于「普通 App 能拒绝」。

### Q2：官方 `excluded-input-devices.xml` 为什么只支持 name？

**考点**：解析器与兼容性。

- `ConfigurationProcessor.processExcludedDeviceNames` 只读 `device` 节点的 `name` 属性（行 37-54）；`EventHub` 也在 `EVIOCGNAME` 之后、`EVIOCGID` 之前用它（行 1964-1971），此时还没有 VID/PID。
- 设计意图是「按驱动名屏蔽已知有问题的节点」，名字由驱动决定，比 VID/PID 更稳定；但它也确实挡不住改名。
- **加分项**：要扩展 VID/PID，最小改动是把解析结果从 `vector<string>` 换成 `struct {name, vid, pid}`，同步改 `EventHub::setExcludedDevices` 与 `openDeviceLocked`；这比在 open 里读自定义文件更符合 AOSP 结构，但改动面更大。

### Q3：为什么 `classes` 为空就丢弃，而 `isIgnored` 又是另一道过滤？

**考点**：两层过滤的职责不同。

- `EventHub` 的 `classes==0`（行 2198-2203）表示「内核能力上就不是输入设备」，连 fd 都不该留；`InputReader` 的 `isIgnored()`（`InputDevice.h` 行 72）表示「是输入设备，但没有装任何 Mapper」，设备保留在列表，只是不产事件。
- 前者不可见于 `dumpsys`，后者可见但 `sources=0`；排查时要先分清是哪一层。
- **加分项**：`isIgnored()` 只看 Mapper 数量，不看 `classes`；所以「只装 SwitchInputMapper 的设备」不会被忽略，但也不会产生触摸。

### Q4：外接键盘怎么做到「固定中文布局」？

**考点**：IDC 与 KCM overlay 两条路。

- 静态：在 `/vendor/usr/idc/Vendor_XXXX_Product_XXXX.idc` 写 `keyboard.layout` 与 `keyboard.characterMap`（`Keyboard.cpp` 行 52-66），设备打开时优先加载；改完要重插或重启。
- 动态：`setCurrentKeyboardLayoutForInputDevice`（IMS 行 1593-1611）→ `MSG_RELOAD_KEYBOARD_LAYOUTS` → `CHANGE_KEYBOARD_LAYOUTS` → `getKeyboardLayoutOverlay`（JNI 行 728-755）→ `setKeyboardLayoutOverlay`（`EventHub.cpp` 行 1300-1307）`combine` 到现有 KCM，立即生效。
- **加分项**：动态接口需要 `SET_KEYBOARD_LAYOUT`（`signature`，Manifest 行 4505-4506），且布局描述符必须由声明 `ACTION_QUERY_KEYBOARD_LAYOUTS` 的 APK 提供（IMS 行 1437-1473）；没有布局 APK 时只能走 IDC。

### Q5：为什么白名单必须排除 `vendor==0 && product==0`？

**考点**：内置设备的标识。

- 很多 MCU/矩阵键盘走平台总线，`EVIOCGID` 返回 `vendor=0, product=0`；`getInputDeviceConfigurationFilePathByDeviceIdentifier` 也因此跳过 VID/PID 分支，回落到设备名（`InputDevice.cpp` 行 55-88）。
- 如果白名单只写「不在列表就拒绝」，这些设备会被全部误杀，表现为「方向盘、空调键全没了」。
- **加分项**：更稳的条件是 `bus == BUS_USB || bus == BUS_BLUETOOTH` 才参与策略；`BUS_HOST/BUS_I8042/BUS_VIRTUAL` 一律放行。

---

> **衔接**：按键映射与 `.kl` 的细节见 `ims/demos/02_key_remap`；注入与行车安全见 `ims/demos/10_security`；设备事件进入分发后的焦点归属见 `ims/demos/04_focus_policy`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
