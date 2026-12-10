# Demo 03：触摸过滤（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [IMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ims/` 输入子系统总链路 ｜ 相关：`ims/demos/01_global_monitor`、`ims/demos/02_key_remap`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 一句话摘要：**触摸过滤的难点不在「怎么丢」，而在「在哪一层才看得懂坐标」**。EventHub 只有 `type/code/value`，看不懂屏幕坐标；`TouchInputMapper` 在 `cookPointerData` 之后才把设备坐标换算成屏幕坐标；`InputDispatcher` 只看窗口 `touchableRegion`，而且「哪儿都不命中」时会把事件兜底投给第一个前台窗口。选错层，要么丢不掉，要么把整台设备的触摸一起丢了。

---

## 一、场景与需求

### 1.1 车机 / DVR：误触是安全问题，不是体验问题

| 场景 | 现象 | 真实诉求 |
|---|---|---|
| 倒车影像弹出 | 影像下层的地图被点开、导航被拖动 | 影像显示期间，非影像区域的触摸必须彻底丢弃 |
| 屏幕边缘误触 | 手掌贴边时把状态栏拉下来 | 边缘 20–40px 条带内的触摸不参与手势 |
| 洗车 / 清洁模式 | 擦拭屏幕导致乱点乱滑 | 一键进入「只显示不响应」 |
| 后排屏与前排屏 | 副屏触摸影响主屏 | 过滤必须按 displayId 生效 |

车机的关键差异：**误触的直接后果是车辆状态被改变**（导航退出、音量拉满），所以要求是「丢得干净」而不是「尽量丢」。车机屏幕常年被手指、手套、手掌同时接触，`MT_TOOL_PALM` 又不是每次都会上报——**硬件不上报，系统就得自己判**。

### 1.2 手机：防误触与受限模式

| 诉求 | 谁要 | 关心什么 |
|---|---|---|
| 游戏防误触 | 游戏助手 | 屏蔽边缘条带，但不能影响点击热区 |
| 边缘返回手势 | SystemUI | 边缘区域要留给系统手势，不能给 App |
| 展示机 / 儿童模式 | 零售 / 车机 | 指定区域完全无响应，且不可被 App 绕过 |

共同约束：**过滤必须对「事件」生效，不能只对「某一个窗口」生效**——否则换个前台 App 就漏了。

### 1.3 痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 改 `touchableRegion` 没用 | 禁区外仍然有响应 | 全部窗口都不命中时会兜底投给第一个前台窗口（`InputDispatcher.cpp` 行 2127-2130） |
| 在 EventHub 里按坐标丢 | 丢不准、丢过头 | 那一层只有 `input_event`，没有屏幕坐标语义（`EventHub.cpp` 行 1676-1703） |
| 手掌按上去只取消了「按下的那一指」 | 后续手指仍然误触 | `MT_TOOL_PALM` 只对上报了该 toolType 的 slot 生效（`MultiTouchInputMapper.cpp` 行 273-278） |
| 以为开了 palm rejection | 没效果 | 开关只在 `UnwantedInteractionBlocker` 构造时读一次，默认 `false`（行 61-69、行 311） |
| 中途丢弃导致 App 报错 | `ACTION_POINTER_UP without DOWN` | 只把某指标成 canceled，而它的 DOWN 已经发出去了 |

### 1.4 验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| T1 | 禁区拦截率 | 禁区点击 100 次，App 收到 0 次 DOWN | 100% |
| T2 | 误伤率 | 禁区外 100 次点击正常分发 | 100% |
| T3 | 手势完整性 | 从禁区外滑入禁区，手势不被中断（默认模式） | 100% |
| T4 | 协议合法性 | App 侧无 `POINTER_UP without DOWN` 告警 | 0 条 |
| T5 | 延迟增量 | 触摸 DOWN 到 `notifyMotion` 的 P99 变化 | ≤ 0.1ms |
| T6 | 多屏隔离 | 主屏规则不影响副屏 | 100% |
| T7 | 生效/回退 | `setprop` 到生效 ≤ 300ms；关闭后逐事件一致 | 100% |

T4 是「取消」与「丢弃」两条路的判据：只标 canceled 会留下孤立的 UP，整笔抑制不会。

### 1.5 一句话结论

**要按坐标丢，就必须在 `cookPointerData` 之后、`dispatchTouches` 之前；要复用系统语义，就别自己造状态，直接借 `mCurrentMotionAborted` 的整笔抑制机制。**

---

## 二、AOSP 原生实现全景

### 2.1 一根手指的完整旅程

```mermaid
graph TD
    EV["内核 ABS_MT 事件"] --> EH["EventHub getEvents 行 1533"]
    EH --> MT["MultiTouchInputMapper syncTouch 行 260"]
    MT --> SY["TouchInputMapper sync 行 1480"]
    SY --> CD["cookAndDispatch 行 1624"]
    CD --> CP["cookPointerData 行 2170"]
    CP --> DT["dispatchTouches 行 1992"]
    DT --> UIB["UnwantedInteractionBlocker 行 328"]
    UIB --> CL["InputClassifier"]
    CL --> ID["InputDispatcher"]
    ID --> FT["findTouchedWindowTargetsLocked 行 2036"]
    FT --> WA["windowAcceptsTouchAt 行 475"]
    FT --> FB["兜底给第一个前台窗口 行 2127"]
    WA --> APP["目标窗口"]
```

读图要点：**坐标到 `cookPointerData` 才有意义**（它的注释原文就是 map device coordinates onto display coordinates）；`dispatchTouches` 是最后一个「还看得见完整手势」的地方；再往后到 dispatcher，事件已经按窗口拆开，只能按窗口决定投不投。

### 2.2 源码点 1：`sync` 只在 `SYN_REPORT` 时被调用，一次上报攒成一个 `RawState`

```cpp
// frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp 行 1470-1507
void TouchInputMapper::process(const RawEvent* rawEvent) {
    mCursorButtonAccumulator.process(rawEvent);
    mCursorScrollAccumulator.process(rawEvent);
    mTouchButtonAccumulator.process(rawEvent);

    if (rawEvent->type == EV_SYN && rawEvent->code == SYN_REPORT) {
        sync(rawEvent->when, rawEvent->readTime);
    }
}

void TouchInputMapper::sync(nsecs_t when, nsecs_t readTime) {
    // Push a new state.
    mRawStatesPending.emplace_back();
    RawState& next = mRawStatesPending.back();
    next.clear();
    next.when = when;
    next.readTime = readTime;
    // ... 同步 button / scroll 状态
    syncTouch(when, &next);          // 多指的具体解析在子类

    // The last RawState is the actually second to last, since we just added a new state
    const RawState& last =
            mRawStatesPending.size() == 1 ? mCurrentRawState : mRawStatesPending.rbegin()[1];
    if (!mHavePointerIds) {
        assignPointerIds(last, next);   // 设备没给 tracking id 时才自己分配
    }
```

三个要点：**`SYN_REPORT` 是帧边界**，一次物理上报的所有 `ABS_MT_*` 在 `syncTouch` 里合成一个 `RawState`；**`mRawStatesPending` 是队列不是单变量**（行 1578-1602 才逐个 drain）；**`assignPointerIds` 只在设备不提供 tracking id 时才执行**（行 1505-1507），有 `ABS_MT_TRACKING_ID` 的设备直接拿它当 pointer id——这是后面按 id 过滤的前提。

### 2.3 源码点 2：`MT_TOOL_PALM` 在本基线的真实处理是「取消」，不是「忽略」

```cpp
// frameworks/native/services/inputflinger/reader/mapper/MultiTouchInputMapper.cpp 行 260-285
void MultiTouchInputMapper::syncTouch(nsecs_t when, RawState* outState) {
    size_t inCount = mMultiTouchMotionAccumulator.getSlotCount();
    size_t outCount = 0;
    BitSet32 newPointerIdBits;
    mHavePointerIds = true;

    for (size_t inIndex = 0; inIndex < inCount; inIndex++) {
        const MultiTouchMotionAccumulator::Slot* inSlot =
                mMultiTouchMotionAccumulator.getSlot(inIndex);
        if (!inSlot->isInUse()) {
            continue;
        }
        if (inSlot->getToolType() == AMOTION_EVENT_TOOL_TYPE_PALM) {
            std::optional<int32_t> id = getActiveBitId(*inSlot);
            if (id) {
                outState->rawPointerData.canceledIdBits.markBit(id.value());
            }
            if (DEBUG_POINTERS) {
                ALOGI("Stop processing slot %zu for it received a palm event from device %s",
                      inIndex, getDeviceName().c_str());
            }
            continue;
        }
        // ... 正常 slot 进入 outState->rawPointerData
```

`Slot::getToolType`（行 211-224）把内核的 `MT_TOOL_PALM` 映射成 `AMOTION_EVENT_TOOL_TYPE_PALM`，这里**只把「已经在按的那一指」标进 `canceledIdBits` 并跳过，不生成新的 down**。所以本基线的 palm 处理有两个硬限制：**① 依赖硬件上报 `MT_TOOL_PALM`（需要 `ABS_MT_TOOL_TYPE` 能力）；② 只作用于被标记的 slot**，同一只手掌的其它接触点、以及之后落下但未标 palm 的手指都不受影响。

### 2.4 源码点 3：`cookAndDispatch` 是唯一「坐标已就绪、手势还完整」的位置

```cpp
// frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp 行 1624-1665
void TouchInputMapper::cookAndDispatch(nsecs_t when, nsecs_t readTime) {
    // Always start with a clean state.
    mCurrentCookedState.clear();

    // Apply stylus buttons to current raw state.
    applyExternalStylusButtonState(when);

    // Handle policy on initial down or hover events.
    bool initialDown = mLastRawState.rawPointerData.pointerCount == 0 &&
            mCurrentRawState.rawPointerData.pointerCount != 0;
    uint32_t policyFlags = 0;
    // ... initialDown 时 fadePointer 与 POLICY_FLAG_WAKE

    // Consume raw off-screen touches before cooking pointer data.
    // If touches are consumed, subsequent code will not receive any pointer data.
    if (consumeRawTouches(when, readTime, policyFlags)) {
        mCurrentRawState.rawPointerData.clear();
    }

    // Cook pointer data.  This call populates the mCurrentCookedState.cookedPointerData structure
    // with cooked pointer data that has the same ids and indices as the raw data.
    cookPointerData();               // 设备坐标 -> 屏幕坐标，就在这里完成

    // ... applyExternalStylusTouchState、synthesizeButtonKeys
```

`consumeRawTouches`（行 1648-1651）是系统自带的「整帧丢弃」机制，返回 true 时直接清空 raw 数据——这是**「在 cook 之前丢」的官方先例**。而要按屏幕坐标过滤，只能在 `cookPointerData()`（行 1661）之后动手；此时 `mCurrentCookedState.cookedPointerData` 里每根手指都有 `pointerCoords`（`AMOTION_EVENT_AXIS_X/Y`）与 `toolType`，后续无论走 `dispatchTouches` 还是指针模式，用的都是这份数据。

### 2.5 源码点 4：`dispatchTouches` 用 `canceledIdBits` 合成「取消的抬起」

```cpp
// frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp 行 2022-2048
        BitSet32 upIdBits(lastIdBits.value & ~currentIdBits.value);
        BitSet32 downIdBits(currentIdBits.value & ~lastIdBits.value);
        BitSet32 moveIdBits(lastIdBits.value & currentIdBits.value);
        BitSet32 dispatchedIdBits(lastIdBits.value);
        // ... updateMovedPointers
        // Dispatch pointer up events.
        while (!upIdBits.isEmpty()) {
            uint32_t upId = upIdBits.clearFirstMarkedBit();
            bool isCanceled = mCurrentCookedState.cookedPointerData.canceledIdBits.hasBit(upId);
            if (isCanceled) {
                ALOGI("Canceling pointer %d for the palm event was detected.", upId);
            }
            dispatchMotion(when, readTime, policyFlags, mSource, AMOTION_EVENT_ACTION_POINTER_UP, 0,
                           isCanceled ? AMOTION_EVENT_FLAG_CANCELED : 0, metaState, buttonState, 0,
                           mLastCookedState.cookedPointerData.pointerProperties,
                           mLastCookedState.cookedPointerData.pointerCoords,
                           mLastCookedState.cookedPointerData.idToIndex, dispatchedIdBits, upId,
                           mOrientedXPrecision, mOrientedYPrecision, mDownTime);
            dispatchedIdBits.clearBit(upId);
            mCurrentCookedState.cookedPointerData.canceledIdBits.clearBit(upId);
        }
```

注意这里的因果关系：`canceledIdBits` **只在「某指消失（up）」时才被消费**，生成一条带 `AMOTION_EVENT_FLAG_CANCELED` 的 `ACTION_POINTER_UP`。这就是为什么「把 palm 指标 canceled」不会凭空多出一条 CANCEL——它只是把那一指的抬起标成取消。反过来说，如果在 DOWN 的瞬间就把手指标 canceled 又让它继续存在，App 就会收到一条「没有 DOWN 的 UP」。

### 2.6 源码点 5：dispatcher 的命中测试与「兜底」

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 475-490
bool windowAcceptsTouchAt(const WindowInfo& windowInfo, int32_t displayId, int32_t x, int32_t y,
                          bool isStylus) {
    const auto inputConfig = windowInfo.inputConfig;
    if (windowInfo.displayId != displayId ||
        inputConfig.test(WindowInfo::InputConfig::NOT_VISIBLE)) {
        return false;
    }
    const bool windowCanInterceptTouch = isStylus && windowInfo.interceptsStylus();
    if (inputConfig.test(WindowInfo::InputConfig::NOT_TOUCHABLE) && !windowCanInterceptTouch) {
        return false;
    }
    if (!windowInfo.touchableRegionContainsPoint(x, y)) {
        return false;
    }
    return true;
}
```

这段只回答「这个窗口在这个点上收不收触摸」，三个条件缺一不可。真正的坑在调用它的地方：

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 2119-2130
        newTouchedWindowHandle = findTouchedWindowAtLocked(displayId, x, y, &tempTouchState,
                                                           isStylus, isDown /*addOutsideTargets*/);
        // Handle the case where we did not find a window.
        if (newTouchedWindowHandle == nullptr) {
            ALOGD("No new touched window at (%" PRId32 ", %" PRId32 ") in display %" PRId32, x, y,
                  displayId);
            // Try to assign the pointer to the first foreground window we find, if there is one.
            newTouchedWindowHandle = tempTouchState.getFirstForegroundWindowHandle();
        }
```

**「哪个窗口都不命中」不等于「事件被丢弃」**：这里会把指针兜底给第一个前台窗口。这正是「我明明把禁区从 touchableRegion 里挖掉了，为什么还有人响应」的答案。只有连兜底都没有（`newTouchedWindows` 为空，行 2171-2175 打 `Dropping event because there is no touchable window`）时才真的丢。

### 2.7 本基线 palm rejection 实测结论

| 层次 | 实现位置 | 触发条件 | 本基线现状 |
|---|---|---|---|
| 硬件级 | `MultiTouchInputMapper.cpp` 行 273-278 + `TouchInputMapper.cpp` 行 2033-2048 | 内核上报 `MT_TOOL_PALM` | **有**，但只处理被标记的 slot |
| 算法级 | `UnwantedInteractionBlocker.cpp` 行 202-354 | `input_native_boot/palm_rejection_enabled` 为 true | **默认关闭**，且构造时只读一次（行 311） |

算法级的实现要点（均来自源码）：`isPalmRejectionEnabled`（行 61-69）读的是 server configurable flag，不是 `persist` 属性；`createPalmFilterDeviceInfo`（行 202-248）要求设备具备 `AXIS_X`、`AXIS_Y`、`TOUCH_MAJOR`，缺一个就 `ALOGW` 并禁用；`notifyMotionLocked`（行 342-354）只把触摸屏来源的 motion 送进 `mPalmRejectors`；命中后由自由函数 `cancelSuppressedPointers`（行 258-308）对被抑制的指针发 cancel。

结论：**本基线 `TouchInputMapper` 只有基础的 `MT_TOOL_PALM` 处理，没有算法级 palm rejection；算法级实现在 `UnwantedInteractionBlocker`，需要显式开启并重启。**

### 2.8 端到端时序

```mermaid
sequenceDiagram
    participant HW as 触摸屏
    participant EH as EventHub
    participant TP as TouchInputMapper
    participant UIB as UnwantedInteractionBlocker
    participant ID as InputDispatcher
    participant APP as 目标窗口
    HW->>EH: ABS_MT_POSITION_X 与 SYN_REPORT
    EH->>TP: RawEvent 批
    TP->>TP: sync 攒 RawState
    TP->>TP: cookPointerData 换算屏幕坐标
    TP->>TP: dispatchTouches 生成 MotionEvent
    TP->>UIB: notifyMotion
    UIB->>ID: 透传或 palm 抑制后透传
    ID->>ID: findTouchedWindowTargetsLocked 命中测试
    ID->>APP: 投递 ACTION_DOWN 或 POINTER_DOWN
    Note over ID,APP: 全部窗口不命中时兜底给第一个前台窗口
```

最后一行是 03 篇最值钱的一句话：它解释了「为什么你的区域配置看起来没生效」。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 依据 | 说明 |
|---|---|---|
| 整帧丢弃 | `consumeRawTouches` 行 1648-1651 | 官方先例，cook 之前清 raw 数据 |
| 单指标取消 | `canceledIdBits` 行 2033-2048 | 与 palm 同一机制，协议合法 |
| 整笔手势抑制 | `abortTouches` 行 1977-1990 + `mCurrentMotionAborted` 行 1709-1721 | 发一次 CANCEL 后静默到全部抬起 |
| 按窗口限定区域 | `windowAcceptsTouchAt` 行 475-490 | 只影响该窗口 |
| 硬件 palm | `MultiTouchInputMapper` 行 273-278 | 依赖 `ABS_MT_TOOL_TYPE` |
| 算法 palm | `UnwantedInteractionBlocker` 行 202-354 | 需开 flag 且具备三个 axis |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 在 EventHub 按坐标过滤 | 那一层没有屏幕坐标 | `EventHub.cpp` 行 1676-1703 |
| 只靠 `touchableRegion` 屏蔽禁区 | 无命中会兜底给前台窗口 | `InputDispatcher.cpp` 行 2127-2130 |
| dispatcher 只丢「一根手指」 | 命中测试是整笔 MotionEvent 粒度 | 行 2036-2170 单次决策 |
| 无 `MT_TOOL_PALM` 时靠硬件拒手掌 | 内核没报就无从判断 | `Slot::getToolType` 行 211-224 |
| 运行时开关算法 palm | 构造时读一次 flag | 行 311、314-315 |

### 3.3 为什么边界在这里

因为**触摸是「状态流」而不是「消息流」**。一个手势由 DOWN、若干 MOVE、UP 组成，任何一层想丢，都必须保证「丢得对称」：要么整笔都不发，要么发出一对合法的 DOWN/CANCEL。EventHub 层看得见事件但看不见坐标，dispatcher 层看得见坐标但已经把事件拆成「按窗口的目标列表」，只有 `TouchInputMapper` 同时具备「屏幕坐标 + 完整手势 + 单指粒度」——这就是本 Demo 选它的原因。

---

## 四、定制方案设计与选型

### 4.1 三个切入点对比

| 方案 | 切入点 | 能按坐标 | 粒度 | 风险 | 结论 |
|---|---|---|---|---|---|
| A EventHub 丢弃 | `getEvents` 循环内 | 否 | 整设备 / 整类事件 | 会把同一设备的按键、其它轴一起丢 | 仅用于「整设备禁用」 |
| B `TouchInputMapper` 过滤 | `cookAndDispatch` 行 1661 之后 | 是 | 单指 / 整笔手势 | 需处理手势状态 | **主选** |
| C `InputDispatcher` 拦截 | `findTouchedWindowTargetsLocked` 行 2119 前 | 是 | 整笔 MotionEvent | 无法只丢一指，影响面大 | 仅用于封堵或改写目标 |
| D 只改 `touchableRegion` | WMS 侧 | 是 | 单窗口 | 兜底机制会漏 | 不单独使用 |

**A 不可用的证据**：`EventHub` 的循环里只有 `struct input_event`（`type/code/value`），`deviceId` 甚至被重映射过（行 1692）；要到 `TouchInputMapper` 才有 `mViewport`（`TouchInputMapper.h` 行 430）才能把原始轴值换算成屏幕像素。想在 A 层判断「左下角 200×200 不许点」，必须自己重做一遍标定与旋转，等于把 `cookPointerData` 抄一遍。

### 4.2 选定架构

```mermaid
graph TD
    CFG["touch_block.conf 区域表"] --> FLT["ImsTouchFilter 只读快照"]
    PROP["touch_filter.version 属性"] --> FLT
    FLT --> CD["cookAndDispatch 行 1661 之后"]
    CD --> AB["置 mCurrentMotionAborted 整笔抑制"]
    CD --> DT["dispatchTouches 正常投递"]
    FLT --> DUMP["dumpsys input 展示规则与命中数"]
    PALM["palm_rejection_enabled 算法级"] --> UIB["UnwantedInteractionBlocker"]
```

设计要点：过滤发生在 `cookPointerData` 之后，**只做一个布尔判断**，命中就把 `mCurrentMotionAborted` 置起（复用 AOSP 已有机制），不新增事件合成逻辑；规则表读法与 Demo 02 完全一致（文件 + version 属性 + 200ms 节流）。

### 4.3 影响面

| 影响面 | 变化 | 风险 | 缓解 |
|---|---|---|---|
| 触摸热路径 | 每帧一次原子读 + 每指 4 次比较 | 低 | 快照表，区域数 ≤ 8 |
| 手势语义 | 首指落禁区时整笔静默 | 中 | 只拦「新起手势」，滑入不拦 |
| 多指 | 后落的手指一并静默 | 低 | 与「整笔」语义一致 |
| 多屏 | 按 displayId 匹配 | 低 | 规则可只对某屏生效 |
| 调试成本 | App 侧看不到任何事件 | 中 | `dumpsys` 暴露命中计数 |

### 4.4 「取消」与「丢弃」两条路

| 维度 | 标 `canceledIdBits` | 整笔静默（`mCurrentMotionAborted`） |
|---|---|---|
| App 看到什么 | 先 DOWN，再一条带 `FLAG_CANCELED` 的 UP | 什么都看不到 |
| 协议合法性 | 合法，但部分 App 会打日志 | 最干净 |
| 适用 | 手势进行中「这一指作废」（palm） | 手势一开始就不该发生（禁区） |
| 结论 | 用于「半路作废」 | **用于「禁区」** |

---

## 五、完整实现

### 5.1 规则格式

| 名字 | 类型 | 默认 | 作用 |
|---|---|---|---|
| `persist.sys.ims.demo.touch_filter.enable` | bool | 0 | 总开关 |
| `persist.sys.ims.demo.touch_filter.version` | int | 0 | 变更触发重载 |
| `/data/misc/ims/touch_block.conf` | 文件 | 不存在 | 每行 `x1 y1 x2 y2 displayId`，`#` 注释 |

坐标是**屏幕像素**（与 `cookedPointerData.pointerCoords` 同域），不是设备原始轴值；`displayId` 用 `-1` 表示所有屏。规则最多 8 条（热路径上线性比较，超过就该上区间树，本 Demo 不做）。

### 5.2 新增 `ImsTouchFilter.h`

```cpp
// frameworks/native/services/inputflinger/include/ImsTouchFilter.h
#pragma once
#include <utils/Timers.h>
#include <atomic>
#include <memory>
#include <mutex>
#include <string>
#include <vector>
namespace android {
struct TouchBlockRect { float left, top, right, bottom; int32_t displayId; };
class ImsTouchFilter {
public:
    static ImsTouchFilter& get();
    // 首指是否落在禁区；命中则整笔手势应当被抑制。
    bool shouldBlockFirstPointer(int32_t displayId, float x, float y) const;
    void noteBlocked();
    void dump(std::string& out) const;
private:
    ImsTouchFilter() = default;
    void maybeReload() const;
    static bool parseFile(const std::string& path, std::vector<TouchBlockRect>* out);
    mutable std::atomic<std::shared_ptr<const std::vector<TouchBlockRect>>> mRects{nullptr};
    mutable std::atomic<int32_t> mVersion{-1};
    mutable std::atomic<nsecs_t> mNextCheck{0};
    mutable std::mutex mReloadLock;
    mutable std::atomic<uint64_t> mBlocked{0};
};
} // namespace android
```

### 5.3 新增 `ImsTouchFilter.cpp`

```cpp
// frameworks/native/services/inputflinger/ImsTouchFilter.cpp
#include "ImsTouchFilter.h"
#include <android-base/stringprintf.h>
#include <cutils/properties.h>
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
namespace android {
namespace {
constexpr const char* kEnableProp = "persist.sys.ims.demo.touch_filter.enable";
constexpr const char* kVersionProp = "persist.sys.ims.demo.touch_filter.version";
constexpr const char* kRectsPath = "/data/misc/ims/touch_block.conf";
constexpr nsecs_t kCheckInterval = 200 * 1000000LL;
constexpr size_t kMaxRects = 8;
} // namespace

ImsTouchFilter& ImsTouchFilter::get() { static ImsTouchFilter s; return s; }

bool ImsTouchFilter::shouldBlockFirstPointer(int32_t displayId, float x, float y) const {
    maybeReload();
    const auto rects = mRects.load(std::memory_order_acquire);
    if (rects == nullptr) return false;
    for (const TouchBlockRect& r : *rects) {
        if (r.displayId >= 0 && r.displayId != displayId) continue;
        if (x >= r.left && x <= r.right && y >= r.top && y <= r.bottom) return true;
    }
    return false;
}

void ImsTouchFilter::maybeReload() const {
    if (systemTime(SYSTEM_TIME_MONOTONIC) < mNextCheck.load(std::memory_order_relaxed)) return;
    std::scoped_lock _l(mReloadLock);
    mNextCheck.store(systemTime(SYSTEM_TIME_MONOTONIC) + kCheckInterval,
                     std::memory_order_relaxed);
    const bool enabled = property_get_bool(kEnableProp, false);
    const int32_t version = enabled ? property_get_int32(kVersionProp, 0) : 0;
    if (version == mVersion.load(std::memory_order_relaxed)) return;
    std::vector<TouchBlockRect> rects;
    if (enabled && !parseFile(kRectsPath, &rects)) {
        ALOGE("ImsTouchFilter: parse %s failed, keep previous table", kRectsPath);
        return;                      // 解析失败保留旧表
    }
    mRects.store(std::make_shared<const std::vector<TouchBlockRect>>(std::move(rects)),
                 std::memory_order_release);
    mVersion.store(version, std::memory_order_relaxed);
    ALOGI("ImsTouchFilter: reload ver=%d rects=%zu", version, mRects.load()->size());
}

bool ImsTouchFilter::parseFile(const std::string& path, std::vector<TouchBlockRect>* out) {
    FILE* fp = fopen(path.c_str(), "re");
    if (fp == nullptr) {
        if (errno != ENOENT) ALOGE("cannot open %s: %s", path.c_str(), strerror(errno));
        return true;                 // 文件缺失 = 无规则
    }
    char line[160];
    while (fgets(line, sizeof(line), fp) != nullptr && out->size() < kMaxRects) {
        float x1 = 0, y1 = 0, x2 = 0, y2 = 0;
        int32_t displayId = -1;
        if (line[0] == '#' || line[0] == '\n') continue;
        if (sscanf(line, "%f %f %f %f %d", &x1, &y1, &x2, &y2, &displayId) < 4) {
            ALOGE("ImsTouchFilter: bad line %s", line);
            continue;                // 单行错误只跳过
        }
        out->push_back({std::min(x1, x2), std::min(y1, y2), std::max(x1, x2), std::max(y1, y2),
                        displayId});
    }
    fclose(fp);
    return true;
}

void ImsTouchFilter::noteBlocked() { mBlocked.fetch_add(1, std::memory_order_relaxed); }

void ImsTouchFilter::dump(std::string& out) const {
    const auto rects = mRects.load(std::memory_order_acquire);
    out += android::base::StringPrintf("Ims Touch Filter: ver=%d rects=%zu blocked=%" PRIu64 "\n",
                                       mVersion.load(), rects ? rects->size() : 0,
                                       mBlocked.load());
    if (rects == nullptr) return;
    for (const TouchBlockRect& r : *rects) {
        out += android::base::StringPrintf("  [%0.0f,%0.0f - %0.0f,%0.0f] display=%d\n", r.left,
                                           r.top, r.right, r.bottom, r.displayId);
    }
}
} // namespace android
```

三个设计取舍：**坐标用 `float`**，因为 `pointerCoords` 本来就是 float，转 int 会引入半像素误差；**规则归一化成 `left/top/right/bottom`**，写反了也不出错；**`noteBlocked` 单独计数**，`dumpsys` 里能区分「规则加载了但没命中」与「根本没加载」，与 Demo 02 的 `hits` 同理。

### 5.4 补丁：在 `cookAndDispatch` 里做整笔抑制

只改一个函数，不动头文件——因为复用已有的 `mCurrentMotionAborted`（`TouchInputMapper.h` 行 398）。

```diff
--- a/frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp
+++ b/frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp
@@ 行 40-45 include 区 @@
 #include "TouchInputMapper.h"
+#include "ImsTouchFilter.h"
@@ 行 1661 cookPointerData 之后、applyExternalStylusTouchState 之前 @@
     cookPointerData();
 
+    // IMS Demo 03：首指落在禁区时整笔静默。复用 mCurrentMotionAborted：
+    // 置起后行 1709 的 dispatch 段被整段跳过，直到 pointerCount 归零才在行 1719 复位。
+    // 前置条件「上次没有任何手指按住」保证只拦新起手势，滑入禁区不打断手势。
+    if (!mCurrentMotionAborted &&
+        mLastRawState.rawPointerData.touchingIdBits.isEmpty() &&
+        !mCurrentCookedState.cookedPointerData.touchingIdBits.isEmpty()) {
+        const uint32_t firstId =
+                mCurrentCookedState.cookedPointerData.touchingIdBits.firstMarkedBit();
+        const auto& coords = mCurrentCookedState.cookedPointerData.pointerCoordsForId(firstId);
+        if (ImsTouchFilter::get().shouldBlockFirstPointer(
+                    mViewport.displayId, coords.getAxisValue(AMOTION_EVENT_AXIS_X),
+                    coords.getAxisValue(AMOTION_EVENT_AXIS_Y))) {
+            ImsTouchFilter::get().noteBlocked();
+            mCurrentMotionAborted = true;
+        }
+    }
+
     // Apply stylus pressure to current cooked state.
     applyExternalStylusTouchState(when);
```

为什么要「上次无手指」这个前置条件：`mLastRawState` 在按住期间一直非空，若每次 cook 都判断，从区外滑进禁区的手势会在中途被掐断（违反 T3）。加上它，语义就精确成「新起手势的首个落点」。

为什么置 `mCurrentMotionAborted` 就够：`cookAndDispatch` 的 DIRECT 分支是 `if (!mCurrentMotionAborted) { updateTouchSpots(); ... dispatchTouches(...); }`（行 1709-1715），跳过 dispatch 等于一个事件都不发；复位在行 1717-1720，条件是 `pointerCount == 0`，所以整笔手势期间持续静默，手指全抬起后自动恢复。**没有新增状态机，没有伪造 CANCEL，App 侧什么也看不到。**

### 5.5 可选补丁：dispatcher 侧兜底封堵

若不想动 reader（例如只给某个 display 做「全屏禁止触摸」），可以在命中测试前直接判掉。注意它是**整笔 MotionEvent 粒度**的：

```diff
--- a/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
+++ b/frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp
@@ 行 40-45 include 区 @@
 #include "InputDispatcherInterface.h"
+#include "ImsTouchFilter.h"   // 头文件在 inputflinger/include，随 libinputflinger_base 导出
@@ 行 2116-2119 计算 x y 之后、findTouchedWindowAtLocked 之前 @@
         const bool isDown = maskedAction == AMOTION_EVENT_ACTION_DOWN;
         const bool isStylus = isPointerFromStylus(entry, pointerIndex);
+        // IMS Demo 03：整笔 MotionEvent 粒度的硬封堵，无法只丢一指。
+        if (ImsTouchFilter::get().shouldBlockFirstPointer(displayId, x, y)) {
+            injectionResult = InputEventInjectionResult::FAILED;
+            goto Failed;
+        }
         newTouchedWindowHandle = findTouchedWindowAtLocked(displayId, x, y, &tempTouchState,
```

代价是 `dumpsys input` 的 `RecentQueue` 里会多一条 FAILED 记录，且 `dropReason` 只能记成 `POLICY`，排查时容易被误认为「被 policy 吃了」，所以只在确实需要「绕开 reader」时才用。

**同一位置的另一种用法是「改写目标」而不是丢弃**：不置 `FAILED`，而是把 `newTouchedWindowHandle` 直接换成指定的遮挡窗口（与行 2129 的 `getFirstForegroundWindowHandle` 同类），触摸继续正常投递，只是收件人变成「拦截者」。适合需要「吃掉但有反馈」的场景（例如误触时给一次振动），代价是要多维护一个常驻透明窗口，且它的 `touchableRegion` 必须覆盖全屏。

### 5.6 Java 侧：规则下发

```java
package com.car.ims.demo;
import android.os.SystemProperties;
import java.io.File; import java.io.FileOutputStream; import java.io.IOException;
/** IMS Demo 03：禁区规则下发。坐标是屏幕像素。 */
public final class ImsTouchFilterConfig {
    private static final String ENABLE = "persist.sys.ims.demo.touch_filter.enable";
    private static final String VERSION = "persist.sys.ims.demo.touch_filter.version";
    private static final String RULES = "/data/misc/ims/touch_block.conf";

    private ImsTouchFilterConfig() {}

    /** 例：rules = "0 2200 1080 2400 0\n" 表示主屏底部 200px 禁区。 */
    public static boolean apply(String rules) {
        File tmp = new File(RULES + ".tmp"), dst = new File(RULES);
        try {
            if (!tmp.getParentFile().exists() && !tmp.getParentFile().mkdirs()) return false;
            FileOutputStream fos = new FileOutputStream(tmp);
            fos.write(rules.getBytes("UTF-8"));
            fos.getFD().sync();
            fos.close();
        } catch (IOException e) { return false; }
        if (!tmp.renameTo(dst)) return false;
        SystemProperties.set(VERSION, Integer.toString(SystemProperties.getInt(VERSION, 0) + 1));
        SystemProperties.set(ENABLE, "1");
        return true;
    }

    public static void disable() { SystemProperties.set(ENABLE, "0"); }
}
```

调用时机很关键：**倒车影像的 onShow 里 `apply`，onHide 里 `disable`**。不要用「每次点击都写文件」的方式，那会把 200ms 的重载节流打穿。

### 5.7 算法级 palm：本基线怎么打开

```bash
adb shell device_config put input_native_boot palm_rejection_enabled true
adb shell stop && adb shell start          # flag 只在 UnwantedInteractionBlocker 构造时读一次
adb shell dumpsys input | grep -A6 "Palm"
```

三条前置条件缺一不可：设备必须有 `AXIS_X`、`AXIS_Y`、`TOUCH_MAJOR`（`UnwantedInteractionBlocker.cpp` 行 202-248 会逐个检查并 `ALOGW` 说明缺哪个）；来源必须是 touchscreen（行 344 的 `isFromTouchscreen`）；必须是 motion（`notifyKey` 不经过它）。设备缺 `TOUCH_MAJOR` 时只能靠 5.4 的区域方案 + 硬件 `MT_TOOL_PALM` 兜底。

---

## 六、集成与编译

| 改动文件 | 编进哪个库 | 依据 |
|---|---|---|
| `ImsTouchFilter.cpp`（新增，放 `inputflinger/` 根目录；头文件放 `inputflinger/include/`） | `libinputflinger_base.so` | `Android.bp` 行 136-143 的 `libinputflinger_base_sources`，模块在行 162-165；`include/` 由行 131-133 导出 |
| `reader/mapper/TouchInputMapper.cpp`（5.4） | `libinputreader.so` | `reader/Android.bp` 行 38-64，模块在行 84-86 |
| `dispatcher/InputDispatcher.cpp`（若用 5.5） | `libinputflinger.so` | `dispatcher/Android.bp` 行 77-80，链进 `Android.bp` 行 96-97 |
| `ImsTouchFilterConfig.java` | 车机 App 的 apk | `mmm vendor/car/apps/ImsDemo` |

**过滤器为什么必须编进 `libinputflinger_base.so` 而不是 reader**：reader 与 dispatcher 是两个独立 so，5.4 在 reader 里调 `ImsTouchFilter::get()`，5.5 在 dispatcher 里也调它；只有 base 库同时被三方链接（`reader/Android.bp` 行 97、`dispatcher/Android.bp` 行 89、`Android.bp` 行 97）。放进 reader 会让 dispatcher 链接期报 `undefined reference`，放进两边各编一份则会出现**两张互不同步的快照表**，规则改了只有一半生效。

```bash
cd /path/to/aosp && source build/envsetup.sh && lunch <车机产品>-userdebug
m libinputflinger_base libinputreader libinputflinger -j32
adb root && adb remount
adb push out/target/product/<产品>/system/lib64/libinputflinger_base.so /system/lib64/
adb push out/target/product/<产品>/system/lib64/libinputreader.so       /system/lib64/
adb push out/target/product/<产品>/system/lib64/libinputflinger.so      /system/lib64/  # 用了 5.5 才需要
adb shell stop && adb shell start
```

触摸链路同样跑在 system_server 里（`InputManager.cpp` 行 56-59 的注释写明流水线 `InputReader -> UnwantedInteractionBlocker -> InputClassifier -> InputDispatcher`，行 60-67 装配），所以**替换 so 必须重启**。

---

## 七、验证方法

### 7.1 看设备与坐标范围

```bash
adb shell getevent -il | grep -A12 "touch"                     # 确认有 ABS_MT_POSITION_X/Y 与 ABS_MT_TOOL_TYPE
adb shell getevent -c 30 -l /dev/input/eventN                  # 按一下屏幕，看原始轴值范围
adb shell dumpsys input | sed -n '/Touch Input Mapper/,/^$/p'  # 看 viewport 与 raw 轴范围
```

判据：`ABS_MT_TOOL_TYPE` 存在才有硬件 palm 的可能；没有它就只能靠区域过滤或算法级。

### 7.2 验证过滤

```bash
adb shell "mkdir -p /data/misc/ims && printf '0 2200 1080 2400 0\n' > /data/misc/ims/touch_block.conf"
adb shell setprop persist.sys.ims.demo.touch_filter.enable 1
adb shell setprop persist.sys.ims.demo.touch_filter.version 1
adb shell dumpsys input | sed -n '/Ims Touch Filter/,/^$/p'
adb logcat -s ImsTouchFilter
```

`blocked` 只在**首指落禁区**时增长；在禁区里持续滑动不会继续增长（整笔已在抑制态）。这正是判断「抑制态生效」而不是「每次都在丢」的依据。

### 7.3 三个验证陷阱

**陷阱一：`adb shell input tap` 绕过 TouchInputMapper。** 它直接注入 dispatcher，5.4 的过滤对它无效——只能验证 5.5。必须用手指或 `sendevent`。

**陷阱二：`sendevent` 少发 `SYN_REPORT` 就永远不出事件。** `TouchInputMapper::process` 只在 `EV_SYN + SYN_REPORT` 时调 `sync`（行 1476-1478），少这一条等于白写。

**陷阱三：`dumpsys input` 的 `Touch States` 段是「已 cook」的坐标。** 拿它跟 `getevent` 的原始轴值对比会差一个换算系数，对账要用同一层的数据。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 禁区仍然有响应 | 规则没加载，或坐标写成原始轴值 | `dumpsys input \| sed -n '/Ims Touch Filter/,/^$/p'` | 用屏幕像素；确认 `rects` 非 0 |
| 整个屏幕都没反应 | 规则覆盖全屏，或抑制态未复位 | 看 `blocked` 是否暴涨 | 修正矩形；抬起手指应自动恢复 |
| 滑入禁区手势被掐断 | 判断条件写成「每次 cook 都判」 | 复现：从区外滑入 | 必须加「上次无手指按住」前置条件 |
| `touchableRegion` 改了没用 | 全部窗口不命中时兜底给前台窗口 | `logcat \| grep "No new touched window"` | 用 5.4 或 5.5，不要只改 region |
| palm 不生效 | 设备没上报 `MT_TOOL_PALM` | `getevent -l` 找 `ABS_MT_TOOL_TYPE` | 改用区域方案或打开算法级 |
| 算法级 palm 开了没用 | 设置了但没重启 | `dumpsys input` 看 blocker 段 | `stop && start`，flag 只读一次 |
| 编译报 `undefined reference` | 新 cpp 没加进 bp，或放错库 | 链接错误里的符号名 | 加进 `libinputflinger_base_sources` |
| 副屏规则误伤主屏 | `displayId` 写成 -1 | 看 dump 里的 `display=` | 改成具体 displayId |
| App 报 `POINTER_UP without DOWN` | 用了「标 canceled」而非整笔抑制 | App 侧日志 | 换成 `mCurrentMotionAborted` 方案 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 规则写错导致全屏无响应 | 高 | 车机等于黑屏 | 规则 ≤ 8 条 + `blocked` 告警 + 物理键强制 `disable` |
| 抑制态不复位 | 高 | 触摸永久失效 | 复位走 AOSP 原有路径（`pointerCount == 0`），不新增分支 |
| 误伤滑动手势 | 中 | 用户感知明显 | 只拦新起手势，滑入不拦（T3） |
| 与 palm 逻辑叠加 | 中 | 双重 cancel | 两条路互斥：palm 走 canceled，禁区走静默 |
| reader 热路径开销 | 低 | 每帧一次原子读 | 200ms 节流 + 区域上限 |
| 属性被篡改 | 中 | 需系统签名 | SELinux `property_contexts` |

回退：`setprop persist.sys.ims.demo.touch_filter.enable 0`（≤300ms 生效）→ `rm /data/misc/ims/touch_block.conf` → 彻底移除则还原 `libinputreader.so` 后 `stop && start`。**必须留一条不依赖触摸的物理退路**（建议复用 Demo 02 的组合键），否则规则写错会导致设备无法操作——这是本 Demo 唯一的高危项。

---

## 十、延伸问答

### Q1：为什么不能在 `EventHub` 里按坐标过滤触摸？

**考点**：分层与坐标语义。

- `EventHub::getEvents` 只处理 `struct input_event`（`type/code/value`），`deviceId` 还被重映射过（行 1692）；原始 `ABS_MT_POSITION_X` 是设备轴值，需要 `mRawPointerAxes` 的范围与 `mViewport` 的方向缩放才能变成屏幕像素，这些都在 `TouchInputMapper` 里（`TouchInputMapper.h` 行 317、430）。
- **加分项**：同一设备可能同时是「触摸 + 按键」，整类丢会连按键一起丢。

### Q2：为什么「把禁区从 touchableRegion 里挖掉」不生效？

**考点**：`findTouchedWindowTargetsLocked` 的兜底。

- `windowAcceptsTouchAt`（行 475-490）确实会因为 `touchableRegionContainsPoint` 失败而返回 false，但当**所有窗口都不命中**时，行 2127-2130 会 `getFirstForegroundWindowHandle()` 把指针兜给第一个前台窗口。
- 只有连兜底都没有（`newTouchedWindows` 为空，行 2171-2175）才真的 drop。所以「挖洞」只对「洞外还有别的窗口」有效。

### Q3：`canceledIdBits` 和 `ACTION_CANCEL` 有什么区别？

**考点**：单指取消与整笔取消。

- `canceledIdBits` 只影响**抬起**那一指：`dispatchTouches` 在 `upIdBits` 循环里查它，命中就给 `ACTION_POINTER_UP` 带上 `AMOTION_EVENT_FLAG_CANCELED`（行 2033-2040），不会凭空产生一条 Cancel。
- `abortTouches`（行 1977-1990）发的是 `AMOTION_EVENT_ACTION_CANCEL`，并把 `mCurrentMotionAborted` 置起，后续 dispatch 整段跳过直到全部抬起。前者是「这一指作废」，后者是「整笔作废」。

### Q4：本基线到底有没有 palm rejection？

**考点**：是否真的读了两处代码。

- 有「硬件级」的一半：`MultiTouchInputMapper::syncTouch`（行 273-278）把 `MT_TOOL_PALM` 的 slot 标进 `canceledIdBits`，`dispatchTouches` 再把它变成带 `FLAG_CANCELED` 的 UP，日志是 `Canceling pointer %d for the palm event was detected.`
- 没有「算法级」的默认行为：算法实现在 `UnwantedInteractionBlocker`（行 202-354），由 server flag `input_native_boot/palm_rejection_enabled` 控制，默认 `false`，且只在构造时读一次（行 311）。

### Q5：过滤放在 reader 里，为什么不会影响「其它 display」？

**考点**：`mViewport.displayId` 与 `getTargetDisplayId`。

- `TouchInputMapper` 是**按设备**创建的，每个设备有自己的 `mViewport`（`TouchInputMapper.h` 行 430），`mViewport.displayId` 就是它绑定的屏幕；规则里比对 `displayId` 即可只对某屏生效。
- **加分项**：dispatcher 侧的 `entry.displayId` 来自事件本身（`NotifyMotionArgs` 构造时传入 `mViewport.displayId`，行 1756），两层用的是同一个值，所以 5.4 与 5.5 可以共存。

---

> **衔接**：触摸事件的全局观测见 `ims/demos/01_global_monitor`；把物理键映射成「一键退出清洁模式」见 `ims/demos/02_key_remap`；窗口命中之后的层级与焦点问题见 `wms/demos/02_focus_top`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../../14_debugging/IMS调试手册.md)。
