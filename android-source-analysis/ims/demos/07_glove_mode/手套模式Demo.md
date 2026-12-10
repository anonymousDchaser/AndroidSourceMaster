# Demo 07：手套模式（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/03_input_reader` 触摸解析 ｜ 相关：`ims/demos/03_touch_filter`、`ims/demos/05_input_anr`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`native/services/inputflinger/reader/mapper/TouchInputMapper.cpp`、`.../MultiTouchInputMapper.cpp`、`.../MultiTouchInputMapper.h`、`.../accumulator/TouchButtonAccumulator.h`、`inputflinger/include/InputReaderBase.h`、`reader/EventHub.cpp`、`native/libs/input/InputDevice.cpp`、`inputflinger/UnwantedInteractionBlocker.cpp`
> 一句话摘要：戴手套点不动，**九成不是「系统不认识手指」，而是第一层就没报点，或者报了点被判成 hover**。Framework 能改的只有「已经形成的原始事件流」——压力/面积换算、hover 判定口径、掌纹过滤开关；它改不了触摸 IC 的报点阈值。所以手套模式是「固件阈值 + IDC 校准 + 判定豁免」三段式，缺一段就会表现为「改了没效果」。

---

## 一、场景与需求

### 1.1 车机：冬季戴手套操作中控屏

| 场景 | 现象 | 真实诉求 |
|---|---|---|
| 北方冬季真皮/毛线手套 | 单指点击无响应，偶尔滑一下才有反应 | 轻触即可识别，不能要求「按压」 |
| 工地/仓储车辆（防割手套） | 指尖厚、接触面积大、压力极低 | 大面积接触不能被当成手掌拒掉 |
| 戴手套 + 屏幕油污 | 报点抖动、坐标跳变 | 不能为了灵敏度把抖动放大成误触 |
| 主屏与副驾屏不同 TP 供应商 | 一屏灵敏、一屏迟钝 | 参数必须按设备独立生效 |
| 出厂/售后 | 现场无法改固件 | 必须留可回退的软件开关 |

车机的特殊约束：**触摸是唯一主交互入口**。手机还能用按键、指纹、语音兜底；中控屏点不动，等于空调、除雾、音乐全部失效，属于安全问题。

### 1.2 手机视角：同一机制的另外两个变体

| 诉求 | 触发条件 | 关心什么 |
|---|---|---|
| 湿手/雨中操作 | 水膜改变电容耦合，压力读数偏低 | 与手套同源：低压力 + 大面积 |
| 冬季户外 | 手套、口罩、围巾同时存在 | 只放宽触摸，不影响防误触 |

机制相同，后果不同：手机是「点了没反应」，车机是「车控失灵」，所以车机的验收口径更严（见 1.4）。

### 1.3 痛点：为什么大部分「手套模式」改完没效果

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 只改 `touch.pressure.scale` | `dumpsys` 里压力变大，点击仍无反应 | scale 作用于**已上报**触点，且晚于 hover 判定（`MultiTouchInputMapper.cpp` 行 318-320 用 raw 值） |
| 改 `touch.size.scale` | 面积变大，判定不变 | 面积只影响 `AXIS_TOUCH_MAJOR`/`getSize()`，不参与「算不算按下」 |
| 以为有 `touch.glove_mode` 属性 | 写进 IDC 无告警、无效果 | 本基线 `parseCalibration`（行 1193-1280）只解析 size/pressure/orientation/distance/coverage |
| 去调 `pointerGestureTapSlop` | 编译通过、运行无变化 | 该族只在 `DeviceMode::POINTER` 使用（行 892-893），触摸屏走 DIRECT |
| 打开算法级 palm rejection 想「提高识别」 | 反而更容易被拒 | `PalmRejector` 的输入特征正是「大面积 + 低压力」（`UnwantedInteractionBlocker.cpp` 行 343-352） |
| 想热生效 | `setprop` 后毫无变化 | `configure()` 只在设备添加/配置变更时跑 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| G1 | 手套点击识别率 | 9 宫格各点 20 次，统计 `ACTION_DOWN` 到达率 | ≥ 98% |
| G2 | 裸手无回归 | 裸手 200 次 | 100%，且压力口径与基线一致 |
| G3 | 误触率 | 手套按压后手掌贴屏 30 次 | 误报 ≤ 1 |
| G4 | hover 误判率 | `getevent` 有压力上报但 App 无 DOWN 的比例 | ≤ 2% |
| G5 | 压力口径自洽 | `dumpsys` 的 `PressureScale × rawMax` 与 `AXIS_PRESSURE.max` 相等 | 100% |
| G6 | 生效时延 | `setprop` 到行为变化 | 重启内生效 |
| G7 | 回退等价 | 属性关闭后 G1-G5 逐项等于基线 | 100% |

G4 是核心指标：**「内核报了、系统没给 App」** 正是 framework 唯一能救回来的一类。

### 1.5 一句话结论

**先分清「没报点」还是「报了但被判 hover」：前者找 TP 固件；后者只需在 `syncTouch` 的 hover 判定里，对「设备已声明按下」的触点豁免 raw pressure 为零这一条，再把压力/面积做一次可回退的增益。**

---

## 二、AOSP 原生实现全景

### 2.1 三层可调点总图

```mermaid
graph TD
    IC[触摸 IC 固件 报点阈值] -->|ABS_MT 事件| EH[EventHub read 行 1678]
    EH --> MT[MultiTouchInputMapper syncTouch 行 260]
    MT --> HV[hover 判定 行 318]
    HV -->|pressure 大于 0| RAW[RawPointerData 触点]
    HV -->|pressure 等于 0| HOV[isHovering 置位]
    RAW --> SY[TouchInputMapper sync 行 1480]
    HOV --> SY
    SY --> CD[cookAndDispatch 行 1624]
    CD --> CP[cookPointerData 行 2170]
    CP --> PS[pressure 乘 mPressureScale 行 2276]
    SZ[size 乘 mSizeScale 行 2260] --> DT
    PS --> DT[dispatchTouches 行 1992]
    DT --> UIB[UnwantedInteractionBlocker 行 343]
    UIB --> APP[目标窗口]
    IDC[IDC 属性 touch.pressure 与 touch.size] --> EH
    CFG[InputReaderConfiguration mConfig] --> CD
```

读图要点：**IC 最上游、IDC 与 mConfig 在中游、App 最下游**——上游不上报，下游造不出触点；上游报了点但被中游判成 hover，下游同样收不到，两者排查入口完全不同。

### 2.2 源码点 1：设备类型决定后面走哪套参数

```cpp
// frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp 行 418-462（节选）
void TouchInputMapper::configureParameters() {
    if (getDeviceContext().hasInputProperty(INPUT_PROP_DIRECT)) {
        mParameters.deviceType = Parameters::DeviceType::TOUCH_SCREEN;
    } else if (getDeviceContext().hasInputProperty(INPUT_PROP_POINTER)) {
        mParameters.deviceType = Parameters::DeviceType::POINTER;
    }
    // IDC 可覆盖内核推导结果
    String8 deviceTypeString;
    if (getDeviceContext().getConfiguration().tryGetProperty(String8("touch.deviceType"),
                                                             deviceTypeString)) {
        if (deviceTypeString == "touchScreen") {
            mParameters.deviceType = Parameters::DeviceType::TOUCH_SCREEN;
        } else if (deviceTypeString == "touchPad") {
            mParameters.deviceType = Parameters::DeviceType::TOUCH_PAD;
        } else if (deviceTypeString != "default") {
            ALOGW("Invalid value for touch.deviceType: '%s'", deviceTypeString.string());
        }
    }
    mParameters.wake = getDeviceContext().isExternal();   // 行 514
    getDeviceContext().getConfiguration().tryGetProperty(String8("touch.wake"), mParameters.wake);
}
```

这是**所有后续行为的分叉点**。`INPUT_PROP_DIRECT` 决定是不是触摸屏，IDC 的 `touch.deviceType` 可覆盖它。写错大小写不报错，只打一条 `ALOGW` 再落回内核推导值——「IDC 明明写了却没效果」的第一大原因。`touch.wake`（行 511-515）只解决熄屏首次触摸能否唤醒，与识别率是两件事。

### 2.3 源码点 2：IDC 是怎么被读进来的

```cpp
// frameworks/native/services/inputflinger/reader/EventHub.cpp 行 468-486（节选）
void EventHub::Device::loadConfigurationLocked() {
    configurationFile =
            getInputDeviceConfigurationFilePathByDeviceIdentifier(identifier,
                                                                  InputDeviceConfigurationFileType::
                                                                          CONFIGURATION);
    if (configurationFile.empty()) {
        ALOGD("No input device configuration file found for device '%s'.", identifier.name.c_str());
    } else {
        android::base::Result<std::unique_ptr<PropertyMap>> propertyMap =
                PropertyMap::load(configurationFile.c_str());
        if (!propertyMap.ok()) {
            ALOGE("Error loading input device configuration file for device '%s'.",
                  identifier.name.c_str());
        } else {
            configuration = std::move(*propertyMap);
        }
    }
}
```

三点必须记住：**① 文件找不到只打 `ALOGD`**，很容易被过滤掉；**② 解析失败整份退回默认**（不是单条失效）；**③ 调用点在行 2030**，设备 open 期间读一次，运行期改文件不重读。

搜索路径由 `frameworks/native/libs/input/InputDevice.cpp` 的 `getInputDeviceConfigurationFilePathByDeviceIdentifier` 决定（`/vendor/usr/idc`、`/odm/usr/idc`、`/system/usr/idc` 等），文件名优先 `Vendor_%04x_Product_%04x.idc`，再退化到设备名。

### 2.4 源码点 3：校准解析与默认值推导

```cpp
// frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp 行 1211-1233（节选）
    out.haveSizeScale = in.tryGetProperty(String8("touch.size.scale"), out.sizeScale);
    out.haveSizeBias = in.tryGetProperty(String8("touch.size.bias"), out.sizeBias);
    out.haveSizeIsSummed = in.tryGetProperty(String8("touch.size.isSummed"), out.sizeIsSummed);

    // Pressure
    out.pressureCalibration = Calibration::PressureCalibration::DEFAULT;
    String8 pressureCalibrationString;
    if (in.tryGetProperty(String8("touch.pressure.calibration"), pressureCalibrationString)) {
        if (pressureCalibrationString == "none") {
            out.pressureCalibration = Calibration::PressureCalibration::NONE;
        } else if (pressureCalibrationString == "physical") {
            out.pressureCalibration = Calibration::PressureCalibration::PHYSICAL;
        } else if (pressureCalibrationString != "default") {
            ALOGW("Invalid value for touch.pressure.calibration: '%s'",
                  pressureCalibrationString.string());
        }
    }
    out.havePressureScale = in.tryGetProperty(String8("touch.pressure.scale"), out.pressureScale);
```

这是**唯一合法的 IDC 校准入口**。三个 `have*` bool 区分「写了」与「没写」，`resolveCalibration()`（行 1284-1326）据此推默认值：设备有 `ABS_MT_PRESSURE` 时 `pressureCalibration` 默认 `PHYSICAL`（行 1296-1301）；没有就强制 `NONE`，此时 `cookPointerData` 的压力恒为 1（行 2279-2281 的 `default` 分支）。`touch.coverage.calibration`（行 1270-1280）的 `box` 模式会把原始坐标塞进 `AXIS_GENERIC_1..4`（行 245-255），给「整块面板当触摸区」的工业设备用，车机手套场景用不上。

### 2.5 源码点 4：压力与面积怎么换算

```cpp
// frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp 行 736-753（节选）
    // Pressure factors.
    mPressureScale = 0;
    float pressureMax = 1.0;
    if (mCalibration.pressureCalibration == Calibration::PressureCalibration::PHYSICAL ||
        mCalibration.pressureCalibration == Calibration::PressureCalibration::AMPLITUDE) {
        if (mCalibration.havePressureScale) {
            mPressureScale = mCalibration.pressureScale;
            pressureMax = mPressureScale * mRawPointerAxes.pressure.maxValue;
        } else if (mRawPointerAxes.pressure.valid && mRawPointerAxes.pressure.maxValue != 0) {
            mPressureScale = 1.0f / mRawPointerAxes.pressure.maxValue;
        }
    }
    mOrientedRanges.pressure.axis = AMOTION_EVENT_AXIS_PRESSURE;
    mOrientedRanges.pressure.min = 0;
    mOrientedRanges.pressure.max = pressureMax;
```

算完的结果被写进 `mCurrentCookedState.cookedPointerData.pointerCoords`（按 `AMOTION_EVENT_AXIS_PRESSURE`、`AMOTION_EVENT_AXIS_TOUCH_MAJOR` 等 axis 存 float），这也是 App 侧 `PointerCoords` 的唯一来源。面积在同文件的 `initializeSizeRanges`（行 631-656）：`mSizeScale = 1 / touchMajor.maxValue`（没有 major 就用 `toolMajor`），`AXIS_TOUCH_MAJOR.max` 取**屏幕对角线像素** `hypotf(mDisplayWidth, mDisplayHeight)`，不是 raw 值。

两个细节决定 App 侧口径：

1. **压力归一化后最大值不一定是 1.0**。没写 `touch.pressure.scale` 时 `pressureMax = 1.0`；写了之后 `pressureMax = scale × rawMax`。所以增益一旦做成 `scale × 2`，`AXIS_PRESSURE.max` 就变成 2.0，App 必须用 `getMotionRange` 读 max，不能硬编码。
2. **`getSize()` 是 0~1 的归一化面积，`getTouchMajor()` 才是像素**。

范围最终经 `InputDeviceInfo::addMotionRange`（`frameworks/native/libs/input/InputDevice.cpp` 行 229-236）进入设备信息，App 侧 `getMotionRange`（同文件行 215-227）按 axis + source 精确查找：`isFromSource` 是源掩码匹配，所以触摸屏与触控板可以各有独立压力范围——多模复合 HID（车机常见）必须按 source 查。

### 2.6 源码点 5：本基线真正卡住手套的那一行

```cpp
// frameworks/native/services/inputflinger/reader/mapper/MultiTouchInputMapper.cpp 行 300-322（节选）
        RawPointerData::Pointer& outPointer = outState->rawPointerData.pointers[outCount];
        outPointer.x = inSlot->getX();
        outPointer.y = inSlot->getY();
        outPointer.pressure = inSlot->getPressure();
        outPointer.toolType = inSlot->getToolType();
        if (outPointer.toolType == AMOTION_EVENT_TOOL_TYPE_UNKNOWN) {
            outPointer.toolType = mTouchButtonAccumulator.getToolType();
            if (outPointer.toolType == AMOTION_EVENT_TOOL_TYPE_UNKNOWN) {
                outPointer.toolType = AMOTION_EVENT_TOOL_TYPE_FINGER;
            }
        }
        bool isHovering = mTouchButtonAccumulator.getToolType() != AMOTION_EVENT_TOOL_TYPE_MOUSE &&
                (mTouchButtonAccumulator.isHovering() ||
                 (mRawPointerAxes.pressure.valid && inSlot->getPressure() <= 0));
        outPointer.isHovering = isHovering;
```

条件是「**设备上报了压力轴** 且 **本 slot 原始压力 ≤ 0**」，则触点被标 `isHovering`。hover 的触点不进 `touchingIdBits`，`cookAndDispatch` 认为「没有手指按下」，`dispatchTouches` 最多发一条 hover exit，App 永远收不到 `ACTION_DOWN`。

关键事实：**这里用的是 `inSlot->getPressure()` 原始值，早于 `cookPointerData`**。IDC 的 `touch.pressure.scale` 再大也救不了它——你放大的是行 2276 的 `in.pressure * mPressureScale`，判定早在 `syncTouch` 完成。

手套恰好命中这个模式：介质厚 → 电容变化小 → 固件把压力算成 0（或只在超过阈值时给非零值），但 `ABS_MT_TRACKING_ID`、`ABS_MT_POSITION_X/Y` 正常上报。`getevent -l` 能看到「有坐标、有 tracking id、压力为 0」，而 App 一片安静。

### 2.7 源码点 6：slop 家族的真实字段名与适用范围

`mConfig` 的类型是 `InputReaderConfiguration`（`inputflinger/include/InputReaderBase.h` 行 152 起），手势相关字段声明在行 217-280、默认值在行 289-311：

| 真实字段名 | 默认值 | 行号 | 作用 |
|---|---|---|---|
| `pointerGesturesEnabled` | true | 217 / 297 | 指针手势总开关 |
| `pointerGestureQuietInterval` | 100 ms | 222 / 298 | 手势切换静默期 |
| `pointerGestureDragMinSwitchSpeed` | 50 px/s | 227 / 299 | 多指拖拽跟随哪根手指（`TouchInputMapper.cpp` 行 2878） |
| `pointerGestureTapInterval` | 150 ms | 231 / 300 | down 到 up 视为 tap 的时限 |
| `pointerGestureTapDragInterval` | 150 ms | 240 | 上次 up 到下次 down 视为 tap-drag 的时限 |
| `pointerGestureTapSlop` | 10 px | 244 / 302 | tap 允许位移（行 2949、3018） |
| `pointerGestureMultitouchSettleInterval` | 100 ms | 249 | 多指落定时间 |
| `pointerGestureMultitouchMinDistance` | 15 px | 253 / 304 | 进入 SWIPE/FREEFORM 的最小位移 |

**本基线不存在 `touchingSlop` / `hoveringSlop` / `touchMoveThreshold`**（对整个 `inputflinger/reader` grep 无结果）。工程上说的「触摸 slop」对应上表这一族，且**只在 POINTER 分支生效**：

```cpp
// frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp 行 892-893
    if (mParameters.deviceType == Parameters::DeviceType::POINTER &&
        mConfig.pointerGesturesEnabled && !mConfig.pointerCaptureRequest.enable) {
        mSource = AINPUT_SOURCE_MOUSE;
        mDeviceMode = DeviceMode::POINTER;
```

`preparePointerGestures` 的唯一调用点是行 2487，在 POINTER 分支内；触摸屏走 DIRECT，`pointerGestureTapSlop` 对它**完全无效**。这比背参数名更值钱：很多「调 slop 解决手套」的网文，在触摸屏上从头到尾都是空转。

另一处常被误引的是 `mPointerGesture.currentVelocity`——本基线 `PointerGesture`（`TouchInputMapper.h` 行 552）里存的是 `VelocityTracker velocityTracker`（行 681），取速度必须走 `mPointerGesture.velocityTracker.getVelocity(id, &vx, &vy)`（`TouchInputMapper.cpp` 行 2882，在行 2878-2886 的「多指拖拽选最快手指」循环里使用）。速度每帧由 `addMovement` 喂入（行 2769），只服务「多指拖拽选哪根手指」与 POINTER 手势识别，**不参与触点有效性判定**。连起来看：`mConfig` 里没有一个参数是给触摸屏「放宽识别」的——DIRECT 模式下「手指在不在屏上」由内核与设备决定，framework 不做二次判定，所以正确落点是 `mCalibration`（IDC）与 `syncTouch` 的 hover 口径（补丁）。

### 2.8 源码点 7：BTN_TOUCH 是被忽略的那份证据

```cpp
// frameworks/native/services/inputflinger/reader/mapper/accumulator/TouchButtonAccumulator.h 行 28-46（节选）
class TouchButtonAccumulator {
public:
    uint32_t getButtonState() const;
    int32_t getToolType() const;
    bool isToolActive() const;   // BTN_TOUCH 或 BTN_TOOL_* 已按下
    bool isHovering() const;     // BTN_TOOL_FINGER 置而 BTN_TOUCH 未置
    bool hasStylus() const;

private:
    bool mHaveBtnTouch;
    bool mBtnTouch;
    // ... 其余 BTN_TOOL_* 位
};
```

`process` 在 `TouchInputMapper::process`（行 1470-1478）里逐事件喂入，`sync` 时并入 `RawState::buttonState`（行 1491）。它提供两条与手套强相关的信号：`isToolActive()` = 设备自报「按下」（BTN_TOUCH 或 BTN_TOOL_*），`isHovering()` = `BTN_TOOL_FINGER` 置而 `BTN_TOUCH` 未置。

这段代码的价值：**它给了我们一个不依赖压力值的「按下证据」**。当 TP 明明上报 `BTN_TOUCH=1` 却因压力为 0 被判 hover，`isToolActive()` 正是被忽略的真相，补丁以它为依据。

### 2.9 端到端时序

```mermaid
sequenceDiagram
    participant IC as 触摸 IC 与内核
    participant EH as EventHub
    participant MT as MultiTouchInputMapper
    participant TP as TouchInputMapper
    participant APP as 目标窗口
    IC->>EH: ABS_MT_POSITION 与 ABS_MT_PRESSURE 与 SYN_REPORT
    EH->>MT: RawEvent 带 when 与 readTime
    MT->>MT: syncTouch 行 260 填 slot
    MT->>MT: hover 判定 行 318 看原始 pressure
    alt pressure 大于 0 或 BTN_TOUCH 置位
        MT->>TP: 进入 touchingIdBits
        TP->>TP: cookPointerData 行 2170 换算压力与面积
        TP->>APP: notifyMotion ACTION_DOWN
    else pressure 等于 0
        MT->>TP: 仅 hover 状态
        TP->>APP: 不发 DOWN 只发 HOVER_MOVE 或 HOVER_EXIT
    end
```

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 依据 | 说明 |
|---|---|---|
| 改压力数值口径 | `TouchInputMapper.cpp` 行 737-748、2276 | IDC `touch.pressure.scale` |
| 改面积口径 | 行 631-647、2256-2260 | `touch.size.scale` / `bias` / `isSummed` |
| 关闭压力参与 hover 判定 | `MultiTouchInputMapper.cpp` 行 318-320 | 需补丁，原生无开关 |
| 关闭算法级掌纹过滤 | `UnwantedInteractionBlocker.cpp` 行 61-69、311 | server flag，构造期读一次 |
| 暴露压力/面积范围 | `InputDevice.cpp` 行 215-236 | `getMotionRange` 按 axis+source |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 让不报点的 TP 报点 | framework 拿不到电容原始值 | `EventHub.cpp` 行 1699 只搬 `input_event` |
| 用 scale 救回 pressure=0 | hover 判定用 raw 值，早于 scale | `MultiTouchInputMapper.cpp` 行 318-320 |
| 用 slop 提升触摸屏识别 | 仅 POINTER 分支使用 | 行 892-893、2487 |
| 运行期热改校准 | configure 只在设备添加/配置变更时跑 | `EventHub.cpp` 行 2030 |
| App 层补偿 | 收不到 DOWN，没有可补偿的事件 | 同上 |
| 用 `getSize()` 判「是不是手套」 | 手套与手掌面积分布重叠 | 无可靠阈值 |

### 3.3 为什么边界画在这里

电容触摸的「有没有手指」是模拟量到数字量的第一次判决，只有 IC 固件掌握信噪比、基线电容、屏蔽层状态。内核传上来的已是「判决结果 + 量化值」，framework 只能做线性换算，无权推翻判决。

正确分工：**IC 负责「报不报」，framework 负责「报上来怎么解释」，App 负责「解释结果怎么用」**。这也是本 Demo 与 `ims/demos/03_touch_filter` 的根本区别：过滤是「有事件但不该给」，手套是「该有事件但没给」，方向相反。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：三个层次的切入点

| 方案 | 切入点 | 能解决 | 代价 | 结论 |
|---|---|---|---|---|
| A 纯 IDC 校准 | `touch.pressure.*` / `touch.size.*` | 压力偏小、面积口径不对 | 零代码、可远程下发 | **基础项，必做** |
| B hover 口径豁免 | `MultiTouchInputMapper.cpp` 行 318-320 | pressure=0 被判 hover（G4） | 改 so、需重启 | **核心补丁** |
| C TP 固件阈值 | IC 标定工具 / 驱动参数 | 完全不报点 | 需厂商配合、按项目标定 | B 无效时必做 |
| D 掌纹开关调整 | `UnwantedInteractionBlocker.cpp` | 大面积被拒 | 全局降低防误触 | 仅在确认被 palm 拒时开 |

### 4.2 方案对比二：B 的三种写法

| 写法 | 做法 | 风险 | 适用 |
|---|---|---|---|
| B1 全设备豁免 | 手套模式下不判 `pressure <= 0` | 悬浮手势失效 | 中控屏、无 hover 需求 |
| B2 双条件豁免 | 仅当 `isToolActive()` 为真时豁免 | 保留真 hover | **推荐** |
| B3 阈值豁免 | `getPressure() <= k` 也算按下（k 可配） | k 过大把噪声当触点 | 需现场标定 |

B2 语义最自洽：**设备自己说「我按下了」，只是压力算成了 0**——那就信设备。B3 会引入「1~k 也算按下」，噪声大的车机上容易连成虚假滑动。

### 4.3 选定架构

```mermaid
graph TD
    PROP[persist.sys.ims.demo.glove_mode] --> HV[hover 豁免 B2]
    PROP --> GAIN[压力与面积增益]
    PROP --> PALM[掌纹抑制旁路]
    IDC[vendor 分区 IDC 校准] --> CAL[mCalibration]
    CAL --> CP[cookPointerData]
    HV --> CP
    GAIN --> CP
    CP --> APP[App 与 MotionEvent]
    PALM --> UIB[UnwantedInteractionBlocker]
    DUMP[dumpsys input 展示开关状态] --> PROP
```

设计要点：**三个补丁共用同一属性、默认全关**；IDC 视为设备固有属性，不走开关——它只改数值口径，不影响是否报点，风险最低。

### 4.4 影响面分析

| 影响面 | 变化 | 风险 | 缓解 |
|---|---|---|---|
| 触摸热路径 | 每 slot 多一次 bool 判断 | 极低 | `syncTouch` 内无锁无分配 |
| hover 语义 | 手套模式下退化 | 中 | B2 保留真 hover |
| 压力范围 | `AXIS_PRESSURE.max` 可能变 2.0 | 中 | 文档化 + App 按 range 归一化 |
| 多设备 | 属性是全局的 | 低 | IDC 按设备；差异大时做 per-device 属性 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.ims.demo.glove_mode` | 0 | 总开关，控制 5.3/5.4/5.5 |
| `persist.sys.ims.demo.glove_gain` | 2 | 压力/面积增益，1 表示不改 |
| `persist.sys.ims.demo.glove_palm_bypass` | 0 | 单独控制掌纹旁路，便于分项验收 |

`libinputreader` 跑在 `system_server` 内，属 system 上下文，需在 `system/sepolicy/private/property_contexts` 增加 `persist.sys.ims.demo. u:object_r:system_prop:s0`。

### 5.2 IDC 配置（零代码，先做这一步）

```bash
adb shell dumpsys input | grep -i -B2 -A6 "Touch Input Mapper"
adb shell getevent -il /dev/input/eventN | grep -E "ABS_MT_PRESSURE|ABS_MT_TOUCH_MAJOR|INPUT_PROP_DIRECT"
```

有 `ABS_MT_PRESSURE` 且 max 非 0 才谈得上压力口径；没有这一轴，`pressureCalibration` 会被推成 `NONE`，App 看到的压力恒为 1，只剩「hover 豁免」与「面积」两条路。

```ini
# /vendor/usr/idc/Vendor_XXXX_Product_XXXX.idc  文件名必须与 dumpsys 的 Vendor/Product 一致
device.internal = 1
touch.deviceType = touchScreen        # 必须，否则 DIRECT 模式不成立（TouchInputMapper.cpp 行 457-459）
touch.orientationAware = 1
touch.wake = 1                        # 车机熄屏首次触摸要能唤醒（行 511-515）
touch.size.calibration = geometric
touch.size.scale = 1.0                # TP 的 touch_major 偏小时可放大到 1.5
touch.pressure.calibration = physical # 不写 touch.pressure.scale 时默认 1/rawMax，上限 1.0
```

**为什么不在这里硬编码 `touch.pressure.scale = 0.0078`**：它会让 `AXIS_PRESSURE.max = 0.0078 × 255 ≈ 1.99`，而不同 TP 的 rawMax 可能是 255/1023/4095，一份 IDC 跨机型就失真。增益交给 5.4 动态算，IDC 只保证语义正确。

### 5.3 补丁一：hover 判定豁免（核心）

```diff
--- a/frameworks/native/services/inputflinger/reader/mapper/MultiTouchInputMapper.cpp
+++ b/frameworks/native/services/inputflinger/reader/mapper/MultiTouchInputMapper.cpp
@@ 行 20 include 区 @@
 #include "MultiTouchInputMapper.h"
+#include <android-base/properties.h>
@@ 行 316-321 hover 判定 @@
-        bool isHovering = mTouchButtonAccumulator.getToolType() != AMOTION_EVENT_TOOL_TYPE_MOUSE &&
-                (mTouchButtonAccumulator.isHovering() ||
-                 (mRawPointerAxes.pressure.valid && inSlot->getPressure() <= 0));
+        // IMS Demo 07：设备已用 BTN_TOUCH 声明按下，就不再拿原始压力为 0 推翻它
+        //（压力 0 只是介质厚导致的量化结果）。属性为 0 时表达式与原生完全等价。
+        const bool gloveMode =
+                android::base::GetBoolProperty("persist.sys.ims.demo.glove_mode", false);
+        const bool gloveTrustsButton = gloveMode && mTouchButtonAccumulator.isToolActive();
+        bool isHovering = mTouchButtonAccumulator.getToolType() != AMOTION_EVENT_TOOL_TYPE_MOUSE &&
+                (mTouchButtonAccumulator.isHovering() ||
+                 (!gloveTrustsButton && mRawPointerAxes.pressure.valid &&
+                  inSlot->getPressure() <= 0));
         outPointer.isHovering = isHovering;
```

为什么用 `isToolActive()` 而不是压力阈值：它的定义就是设备上报的按下状态（`TouchButtonAccumulator.h` 行 39），不依赖压力轴的量化精度。**这是唯一一个「设备说按了，系统却用另一个量否掉」的场景**，豁免它语义自洽。

为什么不下调阈值：`<= 0` 改成 `<= 2` 看似更激进，但会把「手指悬停 2mm」的读数也当按下，车机上表现为「没碰屏就跳一下」。B2 的双条件正好挡住它。

副作用检查：豁免后该指进入 `touchingIdBits`，`consumeRawTouches`（行 1861）与 `dispatchTouches`（行 1992）走正常触摸路径，App 收到完整 DOWN/MOVE/UP。**没有伪造事件，只是修正分类。**

### 5.4 补丁二：压力与面积可回退增益

```diff
--- a/frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp
+++ b/frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp
@@ 行 44 include 区 @@
 #include "TouchInputMapper.h"
+#include <android-base/properties.h>
@@ 行 736-748 压力系数 @@
     // Pressure factors.
     mPressureScale = 0;
     float pressureMax = 1.0;
+    // IMS Demo 07：增益默认为 1；同时作用到 pressureMax，保证 range 与换算比例自洽
+    const bool gloveMode = android::base::GetBoolProperty(
+            "persist.sys.ims.demo.glove_mode", false);
+    const int32_t rawGain = android::base::GetIntProperty<int32_t>(
+            "persist.sys.ims.demo.glove_gain", 2);
+    const float gloveGain = (gloveMode && rawGain > 0) ? static_cast<float>(rawGain) : 1.0f;
     if (mCalibration.pressureCalibration == Calibration::PressureCalibration::PHYSICAL ||
         mCalibration.pressureCalibration == Calibration::PressureCalibration::AMPLITUDE) {
         if (mCalibration.havePressureScale) {
-            mPressureScale = mCalibration.pressureScale;
+            mPressureScale = mCalibration.pressureScale * gloveGain;
             pressureMax = mPressureScale * mRawPointerAxes.pressure.maxValue;
         } else if (mRawPointerAxes.pressure.valid && mRawPointerAxes.pressure.maxValue != 0) {
-            mPressureScale = 1.0f / mRawPointerAxes.pressure.maxValue;
+            mPressureScale = gloveGain / mRawPointerAxes.pressure.maxValue;
+            pressureMax = mPressureScale * mRawPointerAxes.pressure.maxValue;
         }
     }
```

面积增益加在 `initializeSizeRanges`（行 631-647）末尾，只放大 size 系数、不动 `touchMajor.max`（它属于显示域的对角线像素）：

```diff
@@ 行 645-648 size 系数 @@
     } else {
         mSizeScale = 0.0f;
     }
+    if (mSizeScale > 0.0f && android::base::GetBoolProperty(
+                "persist.sys.ims.demo.glove_mode", false)) {
+        mSizeScale *= 1.5f;   // IMS Demo 07：手套面积放大，App 阈值不必重标
+    }
```

**演算示例**（raw pressure = 30，rawMax = 255，无 IDC scale）：

| 状态 | `mPressureScale` | 上报 pressure | `AXIS_PRESSURE.max` |
|---|---|---|---|
| 原生 | 1/255 ≈ 0.00392 | 30 × 0.00392 = 0.118 | 1.0 |
| 手套 gain=2 | 2/255 ≈ 0.00784 | 0.235 | 2.0 |
| 手套 gain=3 | 3/255 ≈ 0.01176 | 0.353 | 3.0 |

gain 上限建议 3：再大 App 的「轻按/重按」分级会全部落到最高档。

### 5.5 补丁三：掌纹抑制旁路（可选）

```diff
--- a/frameworks/native/services/inputflinger/UnwantedInteractionBlocker.cpp
+++ b/frameworks/native/services/inputflinger/UnwantedInteractionBlocker.cpp
@@ 行 20 include 区 @@
 #include "UnwantedInteractionBlocker.h"
+#include <android-base/properties.h>
@@ 行 61-69 isPalmRejectionEnabled @@
 static bool isPalmRejectionEnabled() {
+    // IMS Demo 07：手套的大接触面最容易被 PalmRejector 判成手掌；
+    // 单独用 glove_palm_bypass 控制，便于与 gain 分项验收
+    if (android::base::GetBoolProperty(
+                "persist.sys.ims.demo.glove_palm_bypass", false)) {
+        return false;
+    }
     std::string value = toLower(
             server_configurable_flags::GetServerConfigurableFlag(INPUT_NATIVE_BOOT,
                                                                  PALM_REJECTION_ENABLED, "false"));
```

依据：`isPalmRejectionEnabled`（行 61-69）只在构造期调用一次（行 311 的初始化列表）；`mEnablePalmRejection` 为 false 时 `configure()` 直接返回（行 396），不会创建任何 `PalmRejector`。这是总闸级改法，代价是失去全部算法级防误触——若车机同时要防手掌，别开它，B2 已经解决了主因。

### 5.6 Java 侧：可编译开关面板

```java
package com.car.ims.demo;

import android.app.Activity;
import android.os.Bundle;
import android.os.SystemProperties;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

/** IMS Demo 07：手套模式开关。需系统签名（写 persist.sys.*）。只写属性，不参与判定。 */
public class GloveModeActivity extends Activity {
    private static final String PROP_MODE = "persist.sys.ims.demo.glove_mode";
    private static final String PROP_GAIN = "persist.sys.ims.demo.glove_gain";
    private static final String PROP_PALM = "persist.sys.ims.demo.glove_palm_bypass";
    private TextView mStatus;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        mStatus = new TextView(this);
        root.addView(mStatus);
        root.addView(button("手套模式 gain=2", "2"));
        root.addView(button("手套模式 gain=3", "3"));
        root.addView(button("关闭并回退", "0"));
        setContentView(root);
        refresh();
    }

    private Button button(String text, String gain) {
        Button b = new Button(this);
        b.setText(text);
        b.setOnClickListener(new View.OnClickListener() {
            @Override public void onClick(View v) {
                final boolean enable = !"0".equals(gain);
                SystemProperties.set(PROP_GAIN, enable ? gain : "1");
                SystemProperties.set(PROP_MODE, enable ? "1" : "0");
                if (!enable) SystemProperties.set(PROP_PALM, "0");
                refresh();
            }
        });
        return b;
    }

    private void refresh() {
        mStatus.setText("glove_mode=" + SystemProperties.get(PROP_MODE, "0")
                + " gain=" + SystemProperties.get(PROP_GAIN, "1")
                + "\n改动需重启 inputflinger（整机重启最稳）");
    }
}
```

adb 等价命令：`setprop persist.sys.ims.demo.glove_gain 2` → `setprop persist.sys.ims.demo.glove_mode 1` → `reboot`。

### 5.7 必须有固件配合的那一段

以下**不在 AOSP 源码里**，各家 TP 供应商实现不同，必须按具体 IC（Goodix、FocalTech、Synaptics、Novatek 等）的标定工具核实：

| 项 | 通常叫什么 | 作用 | 备注 |
|---|---|---|---|
| 手套模式开关与报点阈值 | glove mode / touch threshold | IC 内切换一套报点阈值，电容变化超过多少算按下 | 靠固件配合，部分 IC 需重烧 |
| 压力/信号量化 | pressure mapping / z 值映射 | 决定 `ABS_MT_PRESSURE` 输出，直接决定 5.3 是否被触发 | 需与固件同版本标定 |

判断「要不要找固件」只看 `getevent`：没有 `ABS_MT_TRACKING_ID`/坐标 → 固件没识别；有坐标但 `BTN_TOUCH` 不置 → 调 IC 按下条件；有 `BTN_TOUCH` 但压力为 0 → 正是 5.3 的目标场景。

---

## 六、集成与编译

| 改动 | 编进哪个模块 | 依据 |
|---|---|---|
| `MultiTouchInputMapper.cpp`（5.3） | `libinputreader.so` | `reader/Android.bp` 行 86 |
| `TouchInputMapper.cpp`（5.4） | `libinputreader.so` | 同上 |
| `UnwantedInteractionBlocker.cpp`（5.5） | `libinputflinger.so` | `Android.bp` 行 53-61 的 `libinputflinger_sources`，模块在行 97 |
| `GloveModeActivity.java` | 车机 App apk | 独立 `Android.bp` |
| IDC 文件 | 不进 so，跟 vendor 分区 | `PRODUCT_COPY_FILES` |

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品>-userdebug
m libinputreader libinputflinger -j32

adb root && adb remount
adb push out/target/product/<产品>/system/lib64/libinputreader.so       /system/lib64/
adb push out/target/product/<产品>/system/lib64/libinputflinger.so      /system/lib64/
adb push device/<厂商>/<产品>/idc/Vendor_XXXX_Product_XXXX.idc /vendor/usr/idc/
adb reboot
```

两个编译期坑：**① 两个 so 分属不同模块**——`libinputreader`（`reader/Android.bp` 行 86）装 mapper，`libinputflinger`（`Android.bp` 行 97，源列表在行 53-61）装 `UnwantedInteractionBlocker`（`InputManager.cpp` 行 63 装配，早于 reader 调用链），只编一个就只生效一半；**② ABI 一致性**——`libinputreader.so` 与 `libinputflinger.so` 共享 `InputReaderBase.h` 布局，只替换一个且头文件有改动会崩（表现为开机 input 全挂），本 Demo 刻意不改头文件。

---

## 七、验证方法

### 7.1 先看「有没有报点」

```bash
adb shell getevent -il /dev/input/eventN | grep -E "ABS_MT_PRESSURE|ABS_MT_TOUCH_MAJOR|INPUT_PROP_DIRECT"
adb shell getevent -lt /dev/input/eventN     # 戴手套点击，看坐标、tracking id、压力是否同时出现
```

判定：有 tracking id 与坐标、pressure=0 → 5.3 的靶子；有坐标但 `BTN_TOUCH=0` → 固件按下条件；什么都没有 → 固件阈值。**注意 `getevent` 是唯一能区分这两类原因的入口，先跑它再改代码。**

### 7.2 看 framework 口径

```bash
# 压力/面积系数（行 277-278 输出）、模式、校准解析结果
adb shell dumpsys input | sed -n '/Touch Input Mapper/,/^$/p' | grep -E "PressureScale|SizeScale|mode -"
adb shell dumpsys input | sed -n '/Calibration:/,/Translation and Scaling/p'
adb shell dumpsys input | grep -A12 "Motion Range" | grep -i pressure   # App 看到的范围
```

判据：`PressureScale` 应与 5.4 演算一致（gain=2 时 2/rawMax）；`mode - DIRECT` 说明走触摸屏分支，若为 `mode - POINTER` 则 `touch.deviceType` 写错或 `INPUT_PROP_DIRECT` 缺失。事件是否真送到 App，用 `adb shell atrace input view -t 5` 看 deliver slice，配合 App 侧 DOWN 计数与 `dumpsys input | grep mEnablePalmRejection` 一起看。

### 7.3 数据口径

| 指标 | 采集方式 | 判定 |
|---|---|---|
| G1 | 9 宫格 × 20 次，App 计 DOWN | ≥ 98% |
| G2 | 裸手 200 次 | 100%，`PressureScale` 与基线一致 |
| G3 | 手掌贴屏 30 次 | 误报 ≤ 1 |
| G4 | `BTN_TOUCH=1 且 pressure=0` 次数 vs App DOWN 次数 | 差值 ≤ 2% |
| G5 | `PressureScale × rawMax` vs `Motion Range` max | 必须相等（最实用的一项：一眼看出「增益写进 scale 却忘了同步 pressureMax」） |
| G7 | 属性全 0 后重跑 | 与基线逐项一致 |

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| IDC 改了完全没反应 | 文件名 VID/PID 不匹配或放错分区 | `logcat \| grep "No input device configuration file"` | 按 dumpsys 的 Vendor/Product 命名，优先 `/vendor/usr/idc/` |
| PressureScale 变了但点击仍无反应 | 卡在 hover 判定，scale 在后一步 | `getevent` 看 pressure 是否为 0；`dumpsys` 看 `mode -` | 打 5.3 补丁，别继续加 gain |
| 开了反而误触变多 | 5.5 关了掌纹，或 gain 过大 | 分别关 `glove_palm_bypass` 与调小 gain 复测 | 只保留 5.3 |
| `mode - POINTER` | `touch.deviceType` 拼错或内核无 `INPUT_PROP_DIRECT` | `dumpsys input` 的模式行 | 改 `touchScreen`；查内核属性 |
| 调 `pointerGestureTapSlop` 无效 | 该参数只对 POINTER 生效 | 看 `mode -` | 放弃这条路，用 5.3/5.4 |
| 压力 max 变 2.0 导致 App 异常 | App 硬编码 0-1 | `getMotionRange(AXIS_PRESSURE).getMax()` | App 按 range 归一化，或只上 5.3 |
| 属性还在但行为没变 | 只替换了一个 so | 对比两个 so 时间戳 | 两个都推，重启整机 |
| 开机后 input 全挂 | 只换 reader，与 dispatcher so ABI 不匹配 | `logcat \| grep inputflinger` | 回退原 so，成对替换 |
| 悬浮预览功能失效 | 用了 B1 全设备豁免 | 手指悬停不接触复现 | 改 B2 双条件 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| hover 语义被破坏 | 中 | B1 会把真 hover 当按下 | 只上 B2；中控屏本不用 hover |
| 大面积误触 | 中 | 关掌纹 + 放大面积叠加 | `glove_palm_bypass` 默认 0，分项验收 |
| App 压力口径错乱 | 中 | `AXIS_PRESSURE.max` 变化 | 文档化 + App 读 range；gain ≤ 3 |
| 触摸完全失效 | 高 | 补丁写错导致全部判 hover 或全被豁免 | 物理按键退路 + 属性默认 0 |

回退：

```bash
# 一级：关补丁
adb shell setprop persist.sys.ims.demo.glove_mode 0
adb shell setprop persist.sys.ims.demo.glove_palm_bypass 0
adb shell setprop persist.sys.ims.demo.glove_gain 1 && adb reboot
# 二级：移除 IDC
adb shell rm /vendor/usr/idc/Vendor_XXXX_Product_XXXX.idc && adb reboot
# 三级：还原 so（libinputreader 与 libinputflinger 成对替换）
adb push <原版>/libinputreader.so /system/lib64/ && adb push <原版>/libinputflinger.so /system/lib64/ && adb reboot
```

硬要求：`glove_mode=0` 时 `gloveTrustsButton` 恒 false、`gloveGain` 恒 1.0，**表达式与原生完全等价**，不产生额外日志与开销。这条要写进验收脚本，否则「回退」只是口头承诺。

---

## 十、延伸问答

### Q1：为什么改 `touch.pressure.scale` 救不回「压力为 0」的手套？

**考点**：是否真的读懂了处理顺序。

**答案**：
- `scale` 生效在 `cookPointerData`（`TouchInputMapper.cpp` 行 2170 调用、行 2276 计算）；而「算不算按下」的判定在更早的 `syncTouch`（`MultiTouchInputMapper.cpp` 行 260、318-320），用的是 `inSlot->getPressure() <= 0`。
- **0 乘任何系数还是 0**，那条判定也根本不看 `mPressureScale`。scale 只能让「已按下」的触点压力变大，这也是 5.4 必须同步改 `pressureMax` 的原因——否则 App 按 0~1 归一化会溢出到 1.0 以上，表现成「一碰就是满压力」。

### Q2：本基线的 slop 参数叫什么？能用来做手套吗？

**考点**：是否被网文带偏。

**答案**：
- 本基线**没有** `touchingSlop` / `hoveringSlop` / `touchMoveThreshold`。真实字段是 `pointerGestureTapSlop`（10px，`InputReaderBase.h` 行 244 / 302）、`pointerGestureDragMinSwitchSpeed`（50px/s，行 227 / 299）、`pointerGestureMultitouchMinDistance`（15px，行 253 / 304）、`pointerGestureTapInterval`（150ms，行 231 / 300）。
- 它们只在 `DeviceMode::POINTER` 分支使用（`TouchInputMapper.cpp` 行 892-893 定模式，行 2487 调用 `preparePointerGestures`）。触摸屏是 DIRECT，**一个都不参与触摸判定**。
- **加分项**：`mPointerGesture.currentVelocity` 在本基线也不存在，速度走 `mPointerGesture.velocityTracker.getVelocity()`（行 2882）。

### Q3：手套该在哪一层解决？怎么判断？

**考点**：分层归因能力。

**答案**：
- 三层：IC 固件（报不报点）→ InputReader（算不算触摸、压力面积怎么换算）→ App（怎么用）。
- 判断只看 `getevent -lt`：无 tracking id/坐标 → 固件；有坐标有 `BTN_TOUCH` 但 `pressure=0` 且 App 无 DOWN → InputReader（5.3）；App 收到 DOWN 但嫌「不够用力」→ 校准（5.4/IDC）。
- **加分项**：App 层永远无解，hover 的触点根本不会产生 `ACTION_DOWN`。

### Q4：为什么 hover 豁免要用 `BTN_TOUCH` 而不是压力阈值？

**考点**：语义层面的思考。

**答案**：
- `isToolActive()` 来自设备上报的 `BTN_TOUCH`/`BTN_TOOL_*`（`TouchButtonAccumulator.h` 行 28-45），是**设备自己的按下意图**；压力是量化值，受介质、温漂、标定影响。
- 两者冲突时（BTN_TOUCH=1、压力=0），信任「意图」比信任「量」更稳。用阈值（`<= 2`）会把真实悬停也算按下，车机上表现为「没碰屏就跳」。
- **加分项**：豁免必须保留原生 `getToolType() != MOUSE` 的前置条件，否则鼠标 hover 语义被破坏。

### Q5：为什么补丁要改两个 so？和触摸过滤能同时开吗？

**考点**：模块划分与 ABI、两个 Demo 的关系。

**答案**：
- `MultiTouchInputMapper.cpp` / `TouchInputMapper.cpp` 编进 `libinputreader.so`（`reader/Android.bp` 行 86）；`UnwantedInteractionBlocker.cpp` 编进 `libinputflinger.so`（`Android.bp` 行 53-61、97）。两者在 `InputManager` 构造时按 `InputReader → UnwantedInteractionBlocker → InputClassifier → InputDispatcher` 装配（`InputManager.cpp` 行 56-67），是独立 so，只编一个就只生效一半。
- 与 `ims/demos/03` 的过滤方向相反：过滤是「有事件但不该给」（在 `cookAndDispatch` 之后按坐标丢，复用 `mCurrentMotionAborted`），手套是「该有事件但没给」（在 `syncTouch` 救回）。作用点不同，可以同时开。
- **加分项**：`libinputreader.so` 与 `libinputflinger.so` 共享 `InputReaderBase.h` 布局，只换一个且头文件改动会 ABI 崩；叠加手套后更多触点进入 `touchingIdBits`，禁区误触概率上升，验收要把 G3 与 03 篇的 T1 一起跑。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
