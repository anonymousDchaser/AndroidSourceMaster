# HWC 深度定制实战（功能 08）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `nl -ba` 加 `sed` 取得。
> 源码基线为 Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。代码片段首行注释用「相对 AOSP 根路径 + 行号区间」，完整绝对路径示例：`源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`。
> 核心文件：`DisplayHardware/HWComposer.cpp`、`HWC2.cpp`、`AidlComposerHal.cpp`、`PowerAdvisor.cpp`；SF 侧 `SurfaceFlinger.cpp`；合成侧 `CompositionEngine/src/Output.cpp`、`OutputLayer.cpp`、`Display.cpp`。
> 一句话摘要：HWC 定制 = 在「合成决策、VSync 与电源、帧率与能力、热插拔、虚拟屏、secure、观测」七个职责面上找到最小 hook 点，注入产品策略，用属性开关保证可回退；机制基础见本系列 01-07 专题，**配套 Demo 已在 [`hwc/demos/`](../demos/README.md) 全部落地**（10 篇，每篇含可照抄补丁与验证命令）。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

「HWC 深度定制」是在 AOSP 之上按产品需求修改显示链路的能力。与 SF 定制（加层/改窗口属性）不同，HWC 定制的主战场是**策略判定与硬件边界**：改的是「哪些层交给硬件叠、VSync 何时开合、屏是亮是灭、切哪个 config、热插拔要不要认、虚拟屏走不走 GPU」。常见场景覆盖性能功耗（强制 Client、plane 调试、PowerHint 白名单）、多屏投屏（虚拟屏 GPU 路径、热插拔拦截、secure 白名单）、刷新率显示（period 覆盖、帧率白名单、DOZE 覆盖）与可观测性（layer 采样日志）四类。

定制的本质是：**在七个职责面上找到可改的 hook 点，注入产品逻辑，用属性开关 + 最小侵入 + 可回退三件套兜底。**

### 1.2 为什么（Why）——6 个设计要点

1. **为什么改 HWC 而不是改 App**：合成决策、VSync 开关、电源模式作用于**全局**，App 无权限；`OutputLayer.cpp:649` 的 `writeCompositionTypeToHWC` 是每帧每层统一收口点。
2. **为什么必须有开关**：HWC 改动影响全系统显示，一次误判就是黑屏或掉帧；本基线已有 `debug.sf.enable_hwc_vds`（`SurfaceFlinger.cpp:520-523`）这类属性开关范式可复用。
3. **为什么强制 Client 落在 `isClientCompositionForced`**：`OutputLayer.cpp:764-767` 是 SF 侧主动回退的最终判定，`:654` 命中才在 `:656` 覆写 `CLIENT`，改这里不破坏三段式握手（见 `hwc/04_validate_present`）。
4. **为什么别去数 plane**：实测 `CompositionEngine/src/` 无 plane 计数代码（见 `hwc/05_composition_decision`），plane 超限由 HAL 经 `getChangedCompositionTypes`（`HWComposer.cpp:479`）回退；**SF 侧数 plane 属越界**。
5. **为什么热插拔拦在 `shouldIgnoreHotplugConnect`**：`HWComposer.cpp:885-900` 是「认不认这块屏」的唯一闸门，比在 `SurfaceFlinger.cpp:2202` 之后补救更安全，不会留悬空 handle。
6. **为什么观测型定制风险最低**：`Output.cpp:793` 的 `writeCompositionState` 每帧逐层遍历，加日志不改任何判定，是团队第一个练手首选。

### 1.3 怎么做（How）

一句话：**需求归类到七个职责面 → 用第 2 章 hook 总表定位文件与真实行号 → 最小补丁 + 属性开关（默认关）→ `dumpsys` 与 `logcat` 回归 → 多屏与亮灭屏验证**。落地流程在第 3 章，四个完整案例在第 8 章。

### 1.4 定制切入点地图

```mermaid
graph TD
    REQ["HWC 定制需求"]
    REQ --> A["合成决策面"]
    REQ --> B["VSync 与电源面"]
    REQ --> C["帧率与能力面"]
    REQ --> D["热插拔面"]
    REQ --> E["虚拟屏面"]
    REQ --> F["secure 与观测面"]
    A --> A1["强制 Client 与 plane 调试"]
    B --> B1["VSync period 与 PowerHint"]
    C --> C1["帧率白名单与 DOZE 覆盖"]
    D --> D1["热插拔拦截"]
    E --> E1["虚拟屏强制 GPU 路径"]
    F --> F1["secure 白名单与 layer 日志"]
```

**评述**：这张图是定制的「选择器」。**合成决策面与虚拟屏面最高频**；VSync 与电源面风险最高，改错直接影响亮灭屏与功耗，务必先加开关。

### 1.5 Top10 定制场景清单

| # | 定制场景 | 职责面 | 需求来源 | 风险等级 |
|---|---|---|---|---|
| 1 | 强制 Client 合成开关 | 合成决策 | 排查硬件叠合花屏 | 中 |
| 2 | HWC plane 数限制调试 | 合成决策 | 定位回退热点 | 中 |
| 3 | 虚拟屏强制 GPU 路径 | 虚拟屏 | 录屏投屏兼容性 | 中 |
| 4 | VSync 相位与 period 覆盖 | VSync 与电源 | 相位对齐调试 | 高 |
| 5 | secure display 白名单 | secure | DRM 合规 | 高 |
| 6 | 热插拔拦截 | 热插拔 | 车机固定屏序 | 高 |
| 7 | layer 采样日志 | 观测 | 线上卡顿定位 | 低 |
| 8 | PowerHint 场景白名单 | VSync 与电源 | 游戏提频 | 中 |
| 9 | 帧率 config 白名单 | 帧率与能力 | 锁定 60Hz 产品 | 中 |
| 10 | DOZE 能力覆盖 | 帧率与能力 | AOD 强制启用 | 高 |

> 风险等级：**高**＝改错会黑屏或破坏电源时序；**中**＝影响性能或某类显示；**低**＝只加日志不改行为。所有案例必须默认关闭。

---

## 2. 核心代码剖析：hook 点与五个知识点

### 2.1 hook 点总表（行号均已亲自 grep 核实）

| # | 场景 | 文件（相对 AOSP 根） | 方法与真实行号 | 可改内容 | 风险 |
|---|---|---|---|---|---|
| 1 | 强制 Client | `.../surfaceflinger/CompositionEngine/src/OutputLayer.cpp` | `writeCompositionTypeToHWC` 行 649-673、`isClientCompositionForced` 行 764-767 | 覆写期望类型为 CLIENT | 中 |
| 2 | plane 调试 | `.../surfaceflinger/DisplayHardware/HWC2.cpp` | `getChangedCompositionTypes` 行 161-189 | 统计 HAL 回退层 | 中 |
| 3 | 虚拟屏 GPU | `.../surfaceflinger/SurfaceFlinger.cpp` | 行 916-924、`enableHalVirtualDisplays` 行 648-657、行 3519-3528 | 关 HAL 虚拟屏 | 中 |
| 4 | VSync period | `.../surfaceflinger/DisplayHardware/HWComposer.cpp` | `getDisplayVsyncPeriod` 行 333-347、`setVsyncEnabled` 行 372-393 | 覆盖周期或开关 | 高 |
| 5 | secure 白名单 | `.../surfaceflinger/CompositionEngine/src/OutputLayer.cpp` | 行 309-311 的 `isSecure` 判定 | 放宽或收紧回退 | 高 |
| 6 | 热插拔拦截 | `.../surfaceflinger/DisplayHardware/HWComposer.cpp` | `shouldIgnoreHotplugConnect` 行 885-900 | 增加屏数或 ID 过滤 | 高 |
| 7 | layer 采样 | `.../surfaceflinger/CompositionEngine/src/Output.cpp` | `writeCompositionState` 行 793-820、行 851 | 加逐层日志 | 低 |
| 8 | PowerHint | `.../surfaceflinger/DisplayHardware/PowerAdvisor.cpp` | `usePowerHintSession` 行 187、`sendActualWorkDuration` 行 220-232 | 场景白名单 | 中 |
| 9 | 帧率白名单 | `.../surfaceflinger/DisplayHardware/HWComposer.cpp` | `getModes` 行 267-293、`setActiveModeWithConstraints` 行 605-616 | 过滤 configId | 中 |
| 10 | DOZE 覆盖 | `.../surfaceflinger/DisplayHardware/HWComposer.cpp` | `setPowerMode` 行 555-603 | 覆盖 supportsDoze 结果 | 高 |

> 相对路径前缀均为 `frameworks/native/services/`，表中用 `...` 省略；完整绝对路径见文首核心文件清单。行号随厂商分支漂移时按方法名检索对齐。

### 2.2 知识点一：强制 Client 合成的唯一落点

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 649-673 已实测
void OutputLayer::writeCompositionTypeToHWC(HWC2::Layer* hwcLayer,
                                            Composition requestedCompositionType,
                                            bool isPeekingThrough, bool skipLayer) {
    auto& outputDependentState = editState();
    if (isClientCompositionForced(isPeekingThrough)) {                      // 行 654 判定
        // If we are forcing client composition, we need to tell the HWC
        requestedCompositionType = Composition::CLIENT;                      // 行 656 覆写
    }
    if (outputDependentState.hwc->hwcCompositionType != requestedCompositionType ||
        (outputDependentState.hwc->layerSkipped && !skipLayer)) {            // 行 662-663 去重
        outputDependentState.hwc->hwcCompositionType = requestedCompositionType;
        if (auto error = hwcLayer->setCompositionType(requestedCompositionType); // 行 666
            error != hal::Error::NONE) {
            ALOGE("[%s] Failed to set composition type %s: %s (%d)", getLayerFE().getDebugName(),
                  to_string(requestedCompositionType).c_str(),
                  to_string(error).c_str(), static_cast<int32_t>(error));
        }
    }
}
// 同文件 行 764-767 已实测
bool OutputLayer::isClientCompositionForced(bool isPeekingThrough) const {
    return getState().forceClientComposition ||
            (!isPeekingThrough && getLayerFE().hasRoundedCorners());          // 行 765-766
}
```

**讲解**：`行 654` 的 `isClientCompositionForced` 命中就把期望类型覆写成 `CLIENT`（`:656`）——这是 SF 侧主动 GPU 回退的**最终落点**，也是「强制 Client 开关」最安全的 hook。`行 662-663` 是优化：类型未变且本层上一帧未 skip 时不重发，所以开关应放在判定函数里而非 `:666` 之后。原生 `forceClientComposition` 的触发条件在同文件 `:302`、`:309-311`、`:351-353`、`:552`（实测 grep 均命中），其中 `:309-311` 的 secure 层与 `ROT_INVALID` 判定正是场景 5 的 hook。前一步是 `Output.cpp:851` 的 `writeStateToHWC`，后一步是 `HWC2.cpp:809-817` 的 `Layer::setCompositionType`。

| 分支 | 落点 | 说明 |
|---|---|---|
| 开关命中 `isClientCompositionForced` | `行 654` 与 `:656` | 覆写为 CLIENT |
| 未命中 | `行 662-663` 与 `:666` | 沿用原生去重并写命令队列 |

**评述**：把开关加在判定函数而非 `setCompositionType` 之后，能复用 `:662-663` 去重且不触碰 `hwc/04_validate_present` 三段式握手——这是案例一「原生缺口」的答案。

### 2.3 知识点二：虚拟屏 HWC 与 GPU 路径的开关

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 916-924 已实测
#ifdef MTK_SF_HWC_VDS_SUPPORT                                                // 行 916
    if (mDefaultUseHWCToComposeVirtualDisplay || mOvlOnlyForWifiDisplay) {
        enableHalVirtualDisplays(true);                                       // 行 918
    }
#else
    if (base::GetBoolProperty("debug.sf.enable_hwc_vds"s, false)) {           // 行 921
        enableHalVirtualDisplays(true);                                      // 行 922
    }
#endif
    // Process any initial hotplug and resulting display changes.
    processDisplayHotplugEventsLocked();                                     // 行 927

// 同文件 行 648-657 已实测
void SurfaceFlinger::enableHalVirtualDisplays(bool enable) {
    auto& generator = mVirtualDisplayIdGenerators.hal;                       // 行 649
    if (!generator && enable) {
        ALOGI("Enabling HAL virtual displays");
        generator.emplace(getHwComposer().getMaxVirtualDisplayCount());       // 行 652
    } else if (generator && !enable) {
        ALOGW_IF(generator->inUse(), "Disabling HAL virtual displays while in use"); // 行 654
        generator.reset();                                                    // 行 655
    }
}
```

**讲解**：`行 916-924` 是 init 期决定「虚拟屏是否交给 HAL 合成」的唯一开关：MTK 分支用 `mDefaultUseHWCToComposeVirtualDisplay`（值来自 `:520-523` 的 `property_get("debug.sf.enable_hwc_vds", value, "1")`），AOSP 分支用 `base::GetBoolProperty`。`enableHalVirtualDisplays(true)`（`:648-657`）才 `emplace` 出 `mVirtualDisplayIdGenerators.hal`；**不调用它，`acquireVirtualDisplay`（`:659`）不从 hal 生成器取 id，虚拟屏自然落到 GPU 路径**（`:3519-3528` 的 `builder.setId(acquireVirtualDisplay(...))` 是分配点）。前一步是 `SurfaceFlinger.cpp:910-911` 创建 HWComposer，后一步是 `processDisplayHotplugEventsLocked`（`:927`）。

| 定制目标 | hook | 效果 | 风险 |
|---|---|---|---|
| 强制 GPU 路径 | `行 921` 属性默认改 false 或跳过 `:918` | 虚拟屏不进 HAL | 中，编码质量变化 |
| 按包名切路径 | `行 3519-3528` 的 `isWFD` 判定 | WFD 单独走 HWC | 中，需同步 `setNextDisplayUsage` |
| 运行时切换 | `行 648` `enableHalVirtualDisplays` | 注意 `:654` 的 inUse 告警 | 中，使用中强关会丢帧 |

**评述**：`行 654` 的 `ALOGW_IF(generator->inUse())` 是原生给出的红线提示——**使用中关闭 HAL 虚拟屏会丢帧**，案例二补丁必须只在 init 期生效。

### 2.4 知识点三：VSync period 与热插拔拦截两个高险 hook

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 333-347 已实测
status_t HWComposer::getDisplayVsyncPeriod(PhysicalDisplayId displayId,
                                           nsecs_t* outVsyncPeriod) const {      // 行 333
    RETURN_IF_INVALID_DISPLAY(displayId, 0);
    if (!isVsyncPeriodSwitchSupported(displayId)) {                            // 行 337 能力闸门
        return INVALID_OPERATION;
    }
    const auto hwcId = *fromPhysicalDisplayId(displayId);
    Hwc2::VsyncPeriodNanos vsyncPeriodNanos = 0;
    auto error =
            static_cast<hal::Error>(mComposer->getDisplayVsyncPeriod(hwcId, &vsyncPeriodNanos)); // 行 343
    RETURN_IF_HWC_ERROR(error, displayId, 0);
    *outVsyncPeriod = static_cast<nsecs_t>(vsyncPeriodNanos);                  // 行 345
    return NO_ERROR;
}

// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 885-900 已实测
bool HWComposer::shouldIgnoreHotplugConnect(hal::HWDisplayId hwcDisplayId,
                                            bool hasDisplayIdentificationData) const { // 行 885
    if (mHasMultiDisplaySupport && !hasDisplayIdentificationData) {
        ALOGE("Ignoring connection of display %" PRIu64 " without identification data", hwcDisplayId);
        return true;                                                            // 行 890
    }
    if (!mHasMultiDisplaySupport && mPhysicalDisplayIdMap.size() == 2) {
        ALOGE("Ignoring connection of tertiary display %" PRIu64, hwcDisplayId); // 行 895
        return true;                                                            // 行 896
    }
    return false;                                                              // 行 899
}
```

**讲解**：`getDisplayVsyncPeriod`（`:333-347`）是「period 覆盖」落点，`行 345` 才把 HAL 实时周期写出；覆盖应在 `:345` 后且**必须保留 `:337` 能力闸门**。`shouldIgnoreHotplugConnect`（`:885-900`）是「热插拔拦截」落点：两条原生规则为多屏下无识别数据（`:890`）、legacy 第三块屏（`:896`）；产品按 ID 白名单拦截最安全是在 `行 899` 的 `return false` 前加分支，因为它比 `onHotplugConnect`（`:902-955`）更早，不会执行 `allocatePhysicalDisplay`（`:955`）。上游 `HWComposer::onHotplug`（`:136-142`），下游 `SurfaceFlinger.cpp:3319`。

| 拦截位置 | 是否已写 `mPhysicalDisplayIdMap` | 事后代价 |
|---|---|---|
| `shouldIgnoreHotplugConnect` 行 885 | 否 | 无，直接丢弃事件 |
| `onHotplugConnect` 行 902 | 可能已写 | 需清理句柄映射 |
| `SurfaceFlinger.cpp:2202` 之后 | 已写 | 还要清 DisplayDeviceState 与 token |

**评述**：拦在 `行 885` 而非 SF 之后，是因为 `行 955` 一旦执行就写 `mPhysicalDisplayIdMap`（`:224`）；事后补救易留悬空句柄（见 `hwc/01_architecture`）。

### 2.5 知识点四：电源四态与能力判定的可改边界

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 555-603 已实测（节选）
status_t HWComposer::setPowerMode(PhysicalDisplayId displayId, hal::PowerMode mode) { // 行 555
    RETURN_IF_INVALID_DISPLAY(displayId, BAD_INDEX);
    if (mode == hal::PowerMode::OFF) {
        setVsyncEnabled(displayId, hal::Vsync::DISABLE);                        // 行 559 强制关 VSync
    }
    const auto& displayData = mDisplayData[displayId];
    auto& hwcDisplay = displayData.hwcDisplay;
    switch (mode) {
        case hal::PowerMode::OFF:                                               // 行 565
        case hal::PowerMode::ON:                                                // 行 566
            { auto error = hwcDisplay->setPowerMode(mode);                        // 行 569
              if (error != hal::Error::NONE) { LOG_HWC_ERROR("setPowerMode", error, displayId); } }
            break;
        case hal::PowerMode::DOZE:                                              // 行 576
        case hal::PowerMode::DOZE_SUSPEND:                                      // 行 577
            {
                bool supportsDoze = false;
                auto error = hwcDisplay->supportsDoze(&supportsDoze);           // 行 581 问能力
                if (!supportsDoze) mode = hal::PowerMode::ON;                    // 行 587 降级
                error = hwcDisplay->setPowerMode(mode);                          // 行 590
            }
            break;
        default: break;                                                         // 行 597-598
    }
    return NO_ERROR;                                                            // 行 602
}
```

**讲解**：场景 10「DOZE 能力覆盖」的 hook 是 `行 587`——原生在 `supportsDoze` 为假时把 `mode` 降级成 `ON`。但**这是全表风险最高的改法**：`行 559` 的 `setVsyncEnabled(DISABLE)` 与 `SurfaceFlinger.cpp:6013` 灭屏顺序是硬约束（见 `hwc/07_vsync_power`），绕过 `supportsDoze` 会让不支持低功耗刷新的面板黑屏。场景 9「帧率 config 白名单」应改在 `getModes`（`:267-293`，`:281-289` 组装 `HWCDisplayMode`），**组装阶段过滤比在 `setActiveModeWithConstraints`（`:605-616`）拦截更安全**，后者已带 `VsyncPeriodChangeConstraints`，拦掉会让 SF 拿不到 `VsyncPeriodChangeTimeline`。

| 定制目标 | 建议 hook | 不建议改 | 原因 |
|---|---|---|---|
| DOZE 覆盖 | `行 587` 加属性分支 | 删 `:581` 能力查询 | 会掩盖真实硬件能力 |
| 帧率白名单 | `getModes` 行 281-289 | `setActiveModeWithConstraints` 行 611 | 缺时间线会让切频卡住 |
| PowerHint 场景 | `PowerAdvisor.cpp:187` | `sendActualWorkDuration` 行 220 | 时长口径不能改 |

**评述**：`PowerAdvisor.h:65-66` 说明它是「考虑系统完整状态的包装器」，场景 8 白名单应加在 `usePowerHintSession`（`PowerAdvisor.cpp:187`），而非改 `SurfaceFlinger.cpp:2405` 的 `sessionEnabled` 缓存（一帧只判一次，改它破坏一致性）。

### 2.6 知识点五：观测型定制的安全落点

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp 行 793-820 已实测
void Output::writeCompositionState(const compositionengine::CompositionRefreshArgs& refreshArgs) {
    ATRACE_CALL();                                                              // 行 794
    ALOGV(__FUNCTION__);                                                         // 行 795
    if (!getState().isEnabled) {
        return;                                                                 // 行 798-799
    }
    editState().earliestPresentTime = refreshArgs.earliestPresentTime;          // 行 801
    editState().previousPresentFence = refreshArgs.previousPresentFence;        // 行 802
    editState().expectedPresentTime = refreshArgs.expectedPresentTime;          // 行 803
    compositionengine::OutputLayer* peekThroughLayer = nullptr;
    sp<GraphicBuffer> previousOverride = nullptr;
    bool includeGeometry = refreshArgs.updatingGeometryThisFrame;               // 行 810
    uint32_t z = 0;
    bool overrideZ = false;
    uint64_t outputLayerHash = 0;
    for (auto* layer : getOutputLayersOrderedByZ()) {                           // 行 814 逐层遍历
        if (layer == peekThroughLayer) {
            peekThroughLayer = nullptr;
            // 行 820 之后：per layer 的 writeStateToHWC 在 行 851
        }
    }
}
```

**讲解**：`writeCompositionState`（`:793-820`）每帧按 Z 序遍历所有 OutputLayer，`:814` 的循环就是场景 7「layer 采样日志」落点，实际写层属性在 `:851` 的 `writeStateToHWC`。加**采样**日志（每 N 帧一次、按属性开关、只输出层名与 `Composition`）完全不碰判定逻辑，风险最低。注意 `:798-799` 的 `isEnabled` 早退——屏未使能时循环根本不进，日志要覆盖「灭屏无层」需另在 `SurfaceFlinger.cpp:6013` 附近加。

| 观测维度 | 取数位置 | 采样建议 |
|---|---|---|
| 层名与 Z 序 | `Output.cpp:814` 循环 | 每 60 帧一次 |
| 合成类型 | `OutputLayer.cpp:664` 状态 | 与层名一起打 |
| 回退层统计 | `HWC2.cpp:161-189` | 只统计 `changedTypes.size()` |
| 帧耗时 | `SurfaceFlinger.cpp:2851-2853` | 复用 PowerHint 口径 |

**评述**：观测日志是**旁路**——采样与输出都在主链之外，`行 851` 的原逻辑保持不变，这也是把观测型定制作为团队第一个练手的原因。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 定制落地的标准流程

```mermaid
flowchart TD
    R["产品需求"] --> C["归类到七个职责面"]
    C --> H["查第 2 章 hook 总表定位文件与行号"]
    H --> P["最小补丁 属性开关默认关"]
    P --> V["dumpsys 与 logcat 验证"]
    V --> G["多屏 亮灭屏 投屏 回归"]
    G -->|有副作用| P
    G -->|通过| S["合入 并在 hwc demos 补配套文档"]
```

**评述**：「先归类、再定位、再最小补丁」是定制铁律。HWC 改动影响全系统显示，**没有属性开关的补丁不允许合入**。

### 3.2 一帧内定制 hook 的生效时序

```mermaid
sequenceDiagram
    participant APP as App 与 WMS Transaction
    participant O as Output
    participant OL as OutputLayer
    participant H as HWComposer
    participant HAL as Composer HAL
    APP->>O: 提交层属性
    O->>OL: writeStateToHWC 行851
    OL->>OL: isClientCompositionForced 行764 强制 Client 开关在此
    OL->>H: setCompositionType 经 HWC2 行809
    H->>HAL: validate 带全部层属性
    HAL-->>H: getChangedCompositionTypes 行479 plane 回退观测在此
    H->>O: DeviceRequestedChanges 与本帧合成
```

**评述**：合成决策类 hook（场景 1、2、5、7）集中在 `O/OL` 段，电源与 VSync 类（场景 4、8、10）在 `HWComposer.cpp:555-603` 与 `SurfaceFlinger.cpp:5909` 段，热插拔（场景 6）与虚拟屏（场景 3）在 init 与事务段——**任何 hook 都应能在这张图或 1.4 地图上找到位置，找不到说明改错了层**。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 要做「强制 Client 合成」调试开关，改哪一行最安全？
**常考厂商**：华为 / 小米 / OPPO / 字节
**考点**：合成回退收口点
**答案**：改 `OutputLayer.cpp:764-767` 的 `isClientCompositionForced`，让它在属性开时返回 true；`行 654` 命中后 `:656` 覆写 `CLIENT`。不要改 `:666` 之后，因为 `:662-663` 的去重依赖最终类型。
**加分项 / 追问**：「为什么不去数 plane？」→ 实测 `CompositionEngine/src/` 无 plane 计数；plane 超限由 HAL 经 `HWComposer.cpp:479` 回退（见 `hwc/05_composition_decision`）。

### Q2. 虚拟屏强制走 GPU 路径，原生开关在哪？
**常考厂商**：小米 / vivo / 车厂
**考点**：虚拟屏路径
**答案**：`SurfaceFlinger.cpp:916-924`，MTK 分支用 `mDefaultUseHWCToComposeVirtualDisplay`（值来自 `:520-523` 的 `debug.sf.enable_hwc_vds`），AOSP 分支用 `base::GetBoolProperty("debug.sf.enable_hwc_vds"s, false)`（`:921`）。不调 `enableHalVirtualDisplays`（`:648-657`）就不会 emplace 出 hal id 生成器，虚拟屏自然落到 GPU 路径。
**加分项 / 追问**：「能运行时切换吗？」→ 不建议，`行 654` 的 `ALOGW_IF(generator->inUse())` 明确使用中关闭会丢帧。

### Q3. 热插拔拦截应该拦在哪一层，为什么？
**常考厂商**：OPPO / 车厂 / 腾讯
**考点**：句柄生命周期
**答案**：拦在 `HWComposer::shouldIgnoreHotplugConnect`（`HWComposer.cpp:885-900`），在 `行 899` 的 `return false` 前加白名单分支；它比 `onHotplugConnect`（`:902-955`）更早，不会执行 `allocatePhysicalDisplay`（`:955`）写 `mPhysicalDisplayIdMap`。若在 `SurfaceFlinger.cpp:2202` 后补救，要同时清 SF 侧状态与 token。
**加分项 / 追问**：「原生已有哪两条拦截？」→ `:890` 多屏下无识别数据、`:896` legacy 模式第三块屏。

### Q4. VSync period 覆盖改哪里，有什么前置条件？
**常考厂商**：华为 / 字节 / 大疆
**考点**：周期口径
**答案**：`HWComposer::getDisplayVsyncPeriod`（`HWComposer.cpp:333-347`），`行 345` 写出 `*outVsyncPeriod`；覆盖必须在 `:337` 的 `isVsyncPeriodSwitchSupported` 闸门之后。三条周期口径并存：回调第三参（`HWC2.h:73-74`）、本方法、`getModes` 的 `VSYNC_PERIOD` 属性（`:285`）。
**加分项 / 追问**：「改 SF 侧时间戳行不行？」→ 不行，HWC 是 VSync 源头，SF 只是消费者（`SurfaceFlinger.cpp:2159`），见 `hwc/07_vsync_power`。

### Q5. secure 层白名单能放宽 `isSecure` 判定吗？
**常考厂商**：小米 / 车厂 / 快手
**考点**：DRM 合规红线
**答案**：`OutputLayer.cpp:309-311` 在 `isSecure && !outputState.isSecure` 与 `ROT_INVALID` 时置 `forceClientComposition = true`（`:311`）。**不建议放宽**——这是 DRM 内容不进非安全合成的保护；若确需白名单，应只在「非 secure output」分支加带签名校验的包名判定，且保留 `:351-353` 与 `:552` 的其它强制分支。
**加分项 / 追问**：「还有哪些主动强制 Client？」→ `:351-353` dataspace 不支持、`:552` `setColorTransform` 返回 UNSUPPORTED、`:765-766` 圆角。

### Q6. 帧率 config 白名单放在 `setActiveModeWithConstraints` 里拦可以吗？
**常考厂商**：字节 / 荣耀 / 车厂
**考点**：切频时间线完整性
**答案**：不建议。`HWComposer.cpp:605-616` 出参是 `VsyncPeriodChangeTimeline*`，中途拦掉会让 SF 拿不到新周期生效时间；应在 `getModes`（`:267-293`，`:281-289` 组装 `HWCDisplayMode`）阶段过滤 configId，让 SF 一开始就看不到被禁模式。
**加分项 / 追问**：「legacy 回退在哪？」→ `HWC2.cpp:446-455`，不支持切周期时走 `setActiveConfig` 并把 `refreshRequired` 置 true。

### Q7. DOZE 能力覆盖的原生降级点在哪，风险是什么？
**常考厂商**：OPPO / vivo / 车厂
**考点**：电源能力降级
**答案**：`HWComposer::setPowerMode`（`HWComposer.cpp:555-603`）的 `:581` `supportsDoze` 为假时 `:587` 把 `mode` 降级成 `ON` 再 `:590` 下发。强行绕过会让不支持低功耗刷新的面板黑屏；且必须保留 `:559` 的 `setVsyncEnabled(DISABLE)` 与 `SurfaceFlinger.cpp:6013` 的灭屏顺序。
**加分项 / 追问**：「`getDisplayCapabilities` 何时查？」→ `HWC2.cpp:503-507`，首次 `PowerMode::ON` 时 `std::call_once`。

### Q8. PowerHint 场景白名单加在哪一层？
**常考厂商**：华为 / 腾讯 / 车厂
**考点**：功耗回灌边界
**答案**：加在 `PowerAdvisor.cpp:187` 的 `usePowerHintSession()`，它是「综合开关、HAL 支持与会话状态」的判定（`PowerAdvisor.h:65-66`）。不要改 `SurfaceFlinger.cpp:2405` 的 `sessionEnabled` 缓存（一帧只判一次）或 `:2851-2853` 的时长口径。
**加分项 / 追问**：「会话 tid 从哪来？」→ `SurfaceFlinger.cpp:793-802`，`gettid()` 与 `getRenderEngineTid()`，`:800` 调 `startPowerHintSession`。

### Q9. layer 采样日志为什么是最安全的定制？
**常考厂商**：小米 / 美团 / 快手
**考点**：观测型定制
**答案**：`Output.cpp:793-820` 的 `writeCompositionState` 每帧按 Z 序遍历（`:814`），在循环里加节流日志不改任何判定，`:851` 的 `writeStateToHWC` 保持原样。注意 `:798-799` 的 `isEnabled` 早退——灭屏时循环不进。
**加分项 / 追问**：「回退层统计看哪？」→ `HWC2.cpp:161-189` 的 `getChangedCompositionTypes`，只统计数量不打全量。

### Q10. HWC 定制上线前必须满足哪三件套？
**常考厂商**：华为 / 小米 / 车厂 / 字节
**考点**：定制工程规范
**答案**：**最小侵入 + 属性开关（默认关）+ 可回退**。参考本基线现成范式 `debug.sf.enable_hwc_vds`（`SurfaceFlinger.cpp:520-523`、`:921`）；验证用 `dumpsys SurfaceFlinger` 与 `logcat`；回归必须覆盖多屏、亮灭屏、投屏与 secure 内容。
**加分项 / 追问**：「最容易被忽略的回归场景？」→ 亮灭屏瞬间（`SurfaceFlinger.cpp:6013` 先关 VSync 再 `:6015` 下电）与多屏共享锁。

---

## 5. 新手阅读指引

### 第 1 阶段：鸟瞰

#### 第 1 步：先读懂 01-07 再谈定制
- **读什么**：`hwc/01_architecture`、`hwc/04_validate_present`、`hwc/05_composition_decision`、`hwc/07_vsync_power`；本文 1.4 与 1.5。
- **为什么读**：定制是「在理解机制的基础上改」，HWC 是多线程 + 跨进程，盲改会合成死锁。
- **答案要点**：七个职责面；三段式握手不可绕；HWC 是 VSync 源头；plane 数不在 SF 侧。
- **自测**：为什么强制 Client 不能改在 `present` 之后？

#### 第 2 步：用 hook 总表逐个对源码
- **读什么**：本文 2.1 十行总表；`OutputLayer.cpp:649-673`、`:764-767`；`SurfaceFlinger.cpp:916-924`、`:648-657`；`HWComposer.cpp:885-900`。
- **为什么读**：把「场景 → 文件 → 真实行号 → 风险」四列建立肌肉记忆。
- **答案要点**：合成类在 OutputLayer；虚拟屏在 SF init；热插拔在 HWComposer 闸门；电源与 VSync 在 HWComposer 与 SF 联动。
- **自测**：`shouldIgnoreHotplugConnect` 与 `onComposerHalHotplug` 哪个更早？

### 第 2 阶段：主链路

#### 第 3 步：跟一遍一帧内 hook 位置
- **读什么**：本文 3.2 时序图；`Output.cpp:793-820`、`:851`；`HWComposer.cpp:479`；`HWC2.cpp:161-189`。
- **为什么读**：确认每个 hook 在帧循环的哪一段生效。
- **答案要点**：`writeCompositionState` 逐层 → `setCompositionType` → validate → `getChangedCompositionTypes` → present；日志类在旁路。
- **自测**：观测日志为什么不放在 `writeStateToHWC` 内部？

### 第 3 阶段：细节与实战

#### 第 4 步：读四个完整案例的补丁与回退
- **读什么**：本文 8.1-8.4；配套 `hwc/demos/` 的 Demo 文档。
- **为什么读**：案例给出「需求 → 原生缺口 → 方案 → 补丁 → 验证 → 回退」六要素模板。
- **答案要点**：开关默认关；复用去重；init 期改虚拟屏；period 覆盖保留能力闸门；热插拔拦在 `行 899` 之前。
- **自测**：属性开关为什么必须默认关？

### 第 4 阶段：动手验证

```bash
adb shell dumpsys SurfaceFlinger --list
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition|display|HWC"
adb shell logcat -d -s SurfaceFlinger | grep -iE "Ignoring connection of display|Enabling HAL virtual displays"
adb shell getprop debug.sf.enable_hwc_vds
```

- **自测**：把 `debug.sf.enable_hwc_vds` 置 0 重启 SF，观察虚拟屏是否仍走 HAL 路径（`SurfaceFlinger.cpp:921`）。
- **注意**：`dumpsys SurfaceFlinger` 具体参数以设备实测为准；属性改动后需重启 SF 才生效（init 期读取）。

---

## 6. 边界说明

### 深入分析（强耦合的 Native/跨进程环节）

- **HAL 内部能力判定**：`getChangedCompositionTypes`（`HWC2.cpp:161-189`）只回传 HAL 的回退结果，厂商 HAL 内部如何数 plane、判格式属厂商实现与内核驱动边界，**需核实**，不猜测；场景 2 只能在 SF 侧做观测统计。
- **Composer HAL 与 DRM KMS**：`setPowerMode`（`HWComposer.cpp:555-603`）、`setActiveModeWithConstraints`（`:605-616`）之后如何驱动面板属驱动边界，本专题只描述 SF 侧调用点。
- **Java 侧链路**：WMS 的 `setSecure` 与 `setFrameRate`、AMS 显示策略、IMS 输入目标、DisplayPowerController 电源策略均不在本基线 HWC/Native 源码中直接出现，**Java 侧具体调用链需核实**，只给方法级描述，不编造行号。
- **回调线程与锁**：`HWComposer.cpp:380` 的每屏 `vsyncEnabledLock`、`HWC2.h:65-69` 的 hwbinder 线程说明；定制禁止在回调线程内做 I/O 或耗时属性读取。

### 简要说明（弱相关）

- App 侧 SurfaceControl 与 BufferQueue 是层属性源头，见 `hwc/03_layer_display`；虚拟屏输出 buffer 流转见 `hwc/06_virtual_display`；VSync 与电源机制见 `hwc/07_vsync_power`。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 HWC 深度定制实战"]
    OL["OutputLayer 与 Output 合成决策"]
    HWC["HWComposer 电源与帧率与热插拔"]
    SF["SurfaceFlinger 虚拟屏与帧循环"]
    HAL["Composer HAL AIDL 或 HIDL"]
    WMS["WMS 层属性与 setFrameRate"]
    AMS["AMS 与 Activity 显示策略"]
    IMS["InputManagerService 输入分发"]
    DPC["DisplayPowerController 电源策略"]
    PA["PowerAdvisor 与 PowerHint"]
    SELF -->|强制 Client 与 layer 日志| OL
    SELF -->|period 与 setPowerMode 与热插拔| HWC
    SELF -->|虚拟屏 GPU 路径| SF
    OL -->|setCompositionType| HWC
    HWC -->|setPowerMode 与 setVsyncEnabled| HAL
    WMS -->|层属性与帧率请求| SF
    AMS -->|经 WMS 间接影响| WMS
    SF -->|buildWindowInfos 行3951| IMS
    DPC -->|电源模式请求 需核实| SF
    SELF -->|PowerHint 场景白名单| PA
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger | `SurfaceFlinger.cpp:916-924` 虚拟屏开关、`:2202` 热插拔、`:5909` 电源 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 帧循环、Display 事务、虚拟屏 id 分配 |
| CompositionEngine | `OutputLayer.cpp:649-673` 合成类型、`:764-767` 强制判定、`Output.cpp:793` 逐层写入 | `.../surfaceflinger/CompositionEngine/src/OutputLayer.cpp`、`Output.cpp` | 层状态写入、合成策略、观测采样 |
| HWComposer | `HWComposer.cpp:885-900` 热插拔、`:555-603` 电源、`:333-347` 周期 | `.../surfaceflinger/DisplayHardware/HWComposer.cpp` | 硬件能力判定、句柄映射、命令下发 |
| Composer HAL | `AidlComposerHal.cpp:592` 开关、`:985` 切帧率 | `AidlComposerHal.cpp`、`HidlComposerHal.cpp` | 硬件叠合、电源与 config 执行 |
| WindowManagerService | Transaction 设置 secure、圆角、transform、层帧率 | `frameworks/native/libs/gui/SurfaceComposerClient.cpp` | 决定层属性，间接决定 GPU 回退 |
| InputManagerService | `SurfaceFlinger.cpp:3951-3974` `buildWindowInfos` 按 layerStack 归并窗口信息 | `SurfaceFlinger.cpp:3956`、`DisplayDevice.h:117` | 输入目标 display 判定 |
| AMS 与 ATMS | 不直接调用 HWC；经 Activity 显示策略与 WMS 多屏决策间接影响层列表 | 方法级描述，见 7.3 | 组件生命周期与 Activity 落到哪块屏 |

### 7.3 逐模块业务说明

**SurfaceFlinger（宿主与虚拟屏）**：`SurfaceFlinger.cpp:916-924` 决定虚拟屏走不走 HAL，`:648-657` 管 hal id 生成器，`:2202-2221` 接收热插拔并入队。业务边界：SF 管「有哪些 display、怎么编排」，HWC 定制不改它的帧循环调度。

**CompositionEngine 与 OutputLayer（合成决策）**：`Output.cpp:793-851` 逐层写状态，`OutputLayer.cpp:649-673` 写期望类型、`:764-767` 做强制判定，是场景 1、5、7 主战场。业务边界：它决定「写什么命令」，硬件能否叠由 HAL 回答。

**HWComposer 与 Composer HAL（硬件边界）**：`HWComposer.cpp:885-900` 拦热插拔、`:555-603` 电源四态、`:333-347` 周期、`:372-393` VSync 开关；命令经 `AidlComposerHal.cpp:592`、`:985` 下发。业务边界：一切「真实硬件能力」归这一层，定制不得伪造。

**WMS / AMS / IMS（上游与旁路）**：WMS 经 Transaction 设置层属性（`SurfaceComposerClient.cpp`），前台应用经 AMS 与 WMS 反映为帧率需求，IMS 消费 `buildWindowInfos`（`SurfaceFlinger.cpp:3951`）做输入目标判定。**本基线 SF/HWC 源码中无 AMS 与 IMS 直接调用点**，Java 侧链路需核实；多屏定制必须配套验证输入映射。

**DisplayPowerController 与 PowerAdvisor（电源两侧）**：前者是 Java 侧亮灭屏策略（链路**需核实**），后者是 Native 侧合成耗时回灌（`PowerAdvisor.cpp:187`）。业务边界：策略归前者与 `SurfaceFlinger.cpp:5909`，执行归 HWComposer；场景 8 白名单只改「是否启用会话」，不改时长口径。

---

## 8. 教学专家补充（核心要点）

### 8.1 案例一：强制 Client 合成开关

- **需求**：排查某图层硬件叠合花屏，需一键让全系统所有层走 GPU 合成做 A/B 对比。
- **原生缺口**：`OutputLayer.cpp:764-767` 的 `isClientCompositionForced` 只认 `forceClientComposition` 与圆角，没有全局调试开关；逐个改 `:309`、`:351`、`:552` 会漏且难回退。
- **方案**：在 `isClientCompositionForced` 返回值里加属性开关分支，命中即让 `行 654` 覆写 `CLIENT`（`:656`）；复用 `:662-663` 去重，不动三段式握手。
- **补丁样式代码**：
```diff
--- a/frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp
+++ b/frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp
@@ -762,6 +762,9 @@
 bool OutputLayer::isClientCompositionForced(bool isPeekingThrough) const {
+    // 行 764 前：全局调试开关，默认关，仅用于 A/B 对比
+    if (base::GetBoolProperty("debug.sf.force_client_composition"s, false)) {
+        return true;
+    }
     return getState().forceClientComposition ||
             (!isPeekingThrough && getLayerFE().hasRoundedCorners());
 }
```
- **验证命令**：`adb shell setprop debug.sf.force_client_composition true` 后重启 SF，`adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"` 应只见 client；`adb shell logcat -d | grep -i "Failed to set composition type"` 应无新增错误。
- **回退**：`setprop debug.sf.force_client_composition false` 并重启 SF；属性默认关，不改时行为与原生完全一致。

### 8.2 案例二：虚拟屏强制 GPU 路径

- **需求**：投屏/录屏在部分面板上出现 HAL 虚拟屏黑屏，要求强制虚拟屏走 GPU 合成路径。
- **原生缺口**：`SurfaceFlinger.cpp:916-924` 的 init 期开关在 MTK 分支由 `:520-523` 的 `property_get("debug.sf.enable_hwc_vds", value, "1")` 决定，**默认值为 1**，产品需要反过来默认关。
- **方案**：把 `行 520` 的默认返回值从 `"1"` 改成 `"0"`，使 `enableHalVirtualDisplays(true)`（`:918`）不被调用；`acquireVirtualDisplay`（`:659`）自然落到 GPU 生成器。`行 3519-3528` 的 `mForceWhichHWToComposeVirtualDisplay` 判定保持不变。
- **补丁样式代码**：
```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
@@ -517,7 +517,7 @@
 #ifdef MTK_SF_HWC_VDS_SUPPORT
-    property_get("debug.sf.enable_hwc_vds", value, "1");
+    // 默认关闭 HAL 虚拟屏，强制走 GPU 路径；设 1 可回退原生
+    property_get("debug.sf.enable_hwc_vds", value, "0");
     mDefaultUseHWCToComposeVirtualDisplay = atoi(value) ? true : false;
```
- **验证命令**：`adb shell getprop debug.sf.enable_hwc_vds` 应为 0；`adb shell logcat -d | grep -i "Enabling HAL virtual displays"` 应无输出；`adb shell dumpsys SurfaceFlinger --list` 确认虚拟屏仍可创建。
- **回退**：`setprop debug.sf.enable_hwc_vds 1` 并重启 SF。**不要在运行时调 `enableHalVirtualDisplays(false)`**——`:654` 的 `ALOGW_IF(generator->inUse())` 表明使用中关闭会丢帧。

### 8.3 案例三：VSync period 覆盖

- **需求**：相位对齐调试时，把上报给 SF 的 `VsyncPeriodNanos` 固定成产品值，验证下游 `VSyncTracker` 行为。
- **原生缺口**：`HWComposer.cpp:333-347` 的 `getDisplayVsyncPeriod` 直接把 HAL 值写到 `*outVsyncPeriod`（`:345`），没有覆盖入口；但 `:337` 有 `isVsyncPeriodSwitchSupported` 能力闸门。
- **方案**：在 `:345` 之后、`return NO_ERROR` 之前加属性覆盖，**保留 `:337` 闸门**（不支持切周期的设备仍返回 `INVALID_OPERATION`），并打 `ALOGW` 标注调试态。只影响 `DisplayDevice::getVsyncPeriodFromHWC`（`DisplayDevice.cpp:243-256`）这一条消费链，不碰硬件时间戳。
- **补丁样式代码**：
```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
@@ -344,6 +344,11 @@
     RETURN_IF_HWC_ERROR(error, displayId, 0);
     *outVsyncPeriod = static_cast<nsecs_t>(vsyncPeriodNanos);   // 行 345
+    const int64_t overrideNanos =
+            base::GetInt64Property("debug.hwc.vsync_period_override"s, 0);
+    if (overrideNanos > 0) {
+        ALOGW("HWC vsync period overridden for debug: %" PRId64, overrideNanos);
+        *outVsyncPeriod = static_cast<nsecs_t>(overrideNanos);
+    }
     return NO_ERROR;
 }
```
- **验证命令**：`adb shell setprop debug.hwc.vsync_period_override 16666666` 后重启 SF，`adb shell dumpsys SurfaceFlinger | grep -iE "refresh rate|vsync period"` 与 `adb shell logcat -d | grep -i "HWC vsync period overridden"` 双重确认。
- **回退**：`setprop debug.hwc.vsync_period_override 0` 并重启 SF；默认 0 时不进覆盖分支。

### 8.4 案例四：热插拔拦截

- **需求**：车机只认固定两块屏，第三块 HDMI 热插拔事件必须忽略，避免 SF 建出多余 DisplayDevice。
- **原生缺口**：`HWComposer.cpp:885-900` 只有两条通用规则（`:890` 无识别数据、`:896` legacy 第三屏），`mHasMultiDisplaySupport` 为真且带识别数据时第三屏会被放行到 `onHotplugConnect`（`:902`）。
- **方案**：在 `行 899` 的 `return false` 之前加「已连接物理屏数 >= 2 则忽略」的属性分支，仿照原生 `:894-897` 的 `mPhysicalDisplayIdMap.size()` 写法；拦在这里不会执行 `allocatePhysicalDisplay`（`:955`）。
- **补丁样式代码**：
```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
@@ -897,5 +897,11 @@
     if (!mHasMultiDisplaySupport && mPhysicalDisplayIdMap.size() == 2) {
         ALOGE("Ignoring connection of tertiary display %" PRIu64, hwcDisplayId);
         return true;
     }
+    // 行 899 前：车机固定双屏，默认关，属性开时忽略第三屏
+    if (base::GetBoolProperty("persist.sys.hwc.max_physical_displays_2"s, false) &&
+        mPhysicalDisplayIdMap.size() >= 2) {
+        ALOGW("Ignoring extra display %" PRIu64 " by product policy", hwcDisplayId);
+        return true;
+    }
     return false;
 }
```
- **验证命令**：`adb shell setprop persist.sys.hwc.max_physical_displays_2 true` 后插第三屏，`adb shell logcat -d | grep -iE "Ignoring connection of display|Ignoring extra display"` 应命中，`adb shell dumpsys SurfaceFlinger --list` 应仍只有两块物理屏。
- **回退**：`setprop persist.sys.hwc.max_physical_displays_2 false` 并重启 SF；属性默认关时行为与原生一致。

### 8.5 定制红线清单

1. **不得伪造硬件 VSync 时间戳**：`HWComposer.cpp:152-182` 的 `onVsync` 是源头去重点，改它会污染 `VSyncTracker`；案例三只覆盖周期查询，不碰 `timestamp`。
2. **不得绕过三段式握手**：`acceptChanges`（`HWComposer.cpp:494`）与 `present`（`:543`）分处两函数，强制 Client 只能改期望类型（案例一）。
3. **不得删除 `:337` / `:581` 的能力闸门**：`isVsyncPeriodSwitchSupported` 与 `supportsDoze` 是硬件真实能力，删了会在不支持的设备上黑屏。
4. **不得破坏灭屏顺序**：`SurfaceFlinger.cpp:6013` 先关 VSync、`:6015` 才下电；`HWComposer.cpp:559` 的二次保证必须保留。
5. **不得放宽 `:309-311` 的 secure 判定**：DRM 合规红线，白名单必须带签名校验且保留 `:351-353` 与 `:552` 的其它强制分支。
6. **不得在主屏 FATAL 路径上做拦截**：`SurfaceFlinger.cpp:929-932` 强校验主屏存在且已连接。
7. **不得在 hwbinder 回调线程做属性读取与 I/O**：`HWC2.h:65-69` 说明回调线程特性，属性读取应在 init 或主线程完成。
8. **不得改 fence 语义**：`presentFence` 与 `releaseFences`（见 `hwc/04_validate_present`）不可合并或丢弃。
9. **属性开关必须默认关**：参考 `debug.sf.enable_hwc_vds`（`SurfaceFlinger.cpp:520-523`、`:921`），线上可一键回退。
10. **不得只做单屏验证**：多屏、亮灭屏、投屏、secure 内容四类场景必须全回归。

### 8.6 与 hwc/demos 的对应关系

**配套 Demo 已在 [`hwc/demos/`](../demos/README.md) 全部落地**，每个案例一份独立文档，固定 10 章（场景需求、原生全景、能力边界、方案选型、完整实现、集成编译、验证方法、排错表、风险回退、延伸问答），含完整可照抄补丁与属性开关。索引见 [`demos/README`](../demos/README.md)。

| 案例 | Demo 文档 |
|---|---|
| 案例一 强制 Client 合成开关 | [01 force_client](../demos/01_force_client/强制Client合成开关Demo.md) |
| 案例二 虚拟屏强制 GPU 路径 | [02 virtual_display_gpu](../demos/02_virtual_display_gpu/虚拟屏强制GPU路径Demo.md) |
| 案例三 VSync period 覆盖 | [03 vsync_period_override](../demos/03_vsync_period_override/VSync周期覆盖Demo.md) |
| 案例四 热插拔拦截 | [04 hotplug_filter](../demos/04_hotplug_filter/热插拔拦截Demo.md) |
| 场景 2 plane 数限制调试 | [05 plane_debug](../demos/05_plane_debug/plane回退观测Demo.md) |
| 场景 5 secure 白名单 | [06 secure_whitelist](../demos/06_secure_whitelist/secure显示白名单Demo.md) |
| 场景 7 layer 采样日志 | [07 layer_sampling](../demos/07_layer_sampling/layer采样日志Demo.md) |
| 场景 8 PowerHint 白名单 | [08 powerhint_scene](../demos/08_powerhint_scene/PowerHint场景白名单Demo.md) |
| 场景 9 帧率 config 白名单 | [09 refresh_whitelist](../demos/09_refresh_whitelist/帧率config白名单Demo.md) |
| 场景 10 DOZE 能力覆盖 | [10 doze_override](../demos/10_doze_override/DOZE能力覆盖Demo.md) |

### 8.7 调试命令与面试加分思路

```bash
adb shell dumpsys SurfaceFlinger --list
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition|display|HWC"
adb shell logcat -d -s SurfaceFlinger | grep -iE "Ignoring connection of display|Enabling HAL virtual displays"
adb shell getprop debug.sf.enable_hwc_vds
```

- 讲定制方案按「**归类 → hook 点 → 最小补丁 → 属性开关 → 测量验证 → 回退**」六段讲，比直接说「改了哪行」更有架构感；被问「为什么改 SF/HWC 不改 App」→ 全局性 + 权限 + 杠杆最高。
- 被问「强制 Client 为什么不加在 present 后」→ `OutputLayer.cpp:662-663` 去重与 `:656` 覆写顺序决定必须改判定函数；被问「风险」→ 黑屏/掉帧/DRM + 默认关开关 + 多屏回归。
- 专题衔接：机制基础 `hwc/01`~`hwc/07`；SF 侧定制见 `sf/07_customization`；窗口侧定制见 `wms/13_customization`；实战代码见 `hwc/demos/`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「找 hook 点、加开关、可回退」的定制方法论从「背场景清单」练成「讲得出取舍」：先用 ZPD 定位对职责面、hook 位置与风险边界的掌握程度，再走费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到新需求。每处卡壳都回到本文行号补源码证据。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道改动要有开关、默认关闭、能回退 | 能说出「为什么全局显示链路不能裸改」 | 答不出回看 1.2 与 3.1 流程 |
| 最近发展区（借力可学会） | 七个职责面定位、最小 hook 点选择（判定函数而非写命令处、`shouldIgnoreHotplugConnect` 而非事后补救、`getModes` 而非切频处、`usePowerHintSession` 而非时长口径）、双保险与红线清单 | 借助 2.1-2.6 与第 8 章案例，能对一个新需求说出「改哪个文件哪一行、为什么不是旁边那行、风险与回退」 | 先看 2.1/2.2/2.4 → 合上文档复述一个案例 → 只在不顺处回看对应行号 |
| 超出当前区（暂不要求） | HAL 内部 plane 与格式能力判定、DRM 合规审计细节、厂商私有接口与签名校验实现 | 知道属于厂商 HAL、合规与安全边界即可 | 读第 6 章边界说明，不猜测服务端内部 |

**先行组织者（读前 30 秒）**：把 HWC 定制想成「给高速路上的汽车装一个可拆的辅助驾驶开关」——先判断需求属于七个路口（合成、VSync、帧率、热插拔、虚拟屏、secure、观测）中的哪一个；再到最靠近路口又不干扰主路的地方装开关（越早拦截越省后续清理）；开关默认关闭，随时能拆回去；装完必须跑多屏、亮灭屏、投屏、secure 四类路况回归。

**本专题 3 个代码锚点（记住这 3 处，定制取点就散不了）**：
1. `OutputLayer.cpp:764-767` 的 `isClientCompositionForced` 与 `:654-656` 的覆写：强制 Client 唯一安全落点。
2. `HWComposer.cpp:885-900` 的 `shouldIgnoreHotplugConnect`：热插拔拦截必须在 `行 899` 之前、`allocatePhysicalDisplay`（`:955`）之前。
3. `HWComposer.cpp:555-603` 的 `setPowerMode`：`行 559` 先关 VSync、`行 581` 问 `supportsDoze`、`行 587` 降级，改电源必须尊重这些既有顺序。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 hook、Composition、VSync 这些词，讲清「为什么改系统显示行为要这样改」。

**我的 30 秒人话版**：
> 手机里「谁负责画画面、什么时候刷新、屏幕亮还是灭、接几块屏」这些都归系统显示服务管，App 改不了。产品要调整这些行为时，不能随便改主流程，要找到「做决定的那一步」加一个小开关：默认关，开了才按产品逻辑走，关了就完全不碰原行为。开关越靠前越好，比如不想接第三块屏，就在「认不认这块屏」的判断里拦掉，而不是等系统已经登记完再去删记录；开关也不能跨过硬件能力检查，比如硬件不支持息屏低功耗就别硬开。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 强制 GPU 画为什么改判定函数不改写命令处 | `OutputLayer.cpp:764-767` 判定，`:654` 命中后 `:656` 覆写，`:662-663` 有类型未变去重 | 改判定函数能复用去重，也不绕 `accept`/`present` 三段式握手 |
| 不想接第三块屏为什么不能等进系统后再删 | `HWComposer.cpp:885-900` 拦截在 `:899` 前；`:955` 的 `allocatePhysicalDisplay` 会写 `mPhysicalDisplayIdMap` | 越早拦越不留下句柄映射与 DisplayDevice 状态要清 |
| 为什么帧率白名单不改切频函数 | `HWComposer.cpp:605-616` 要返回 `VsyncPeriodChangeTimeline`，拦掉 SF 拿不到时间线 | 应在 `getModes`（`:267-293`）组装 `HWCDisplayMode` 时过滤 |

**本轮过关标准**：合上文档，能对「强制全系统 GPU 合成」和「忽略第三块屏」两个需求说出「改哪、为何不改旁边、怎么回退」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易改错的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：强制 Client 的开关为什么不能加在 `isClientCompositionForced` 之外、比如 `:666` 调 `setCompositionType` 之前？
   - **答**：`行 662-663` 的去重判断依赖最终类型；改在判定函数里命中后 `行 656` 覆写 `CLIENT`，后续去重与写命令逻辑都不变，也不触碰三段式握手。
   - **源码证据**：`OutputLayer.cpp:649-673`、`:654`、`:656`、`:662-663`、`:764-767`。
2. **追问**：帧率白名单和 DOZE 覆盖都是电源/帧率面，为什么一个建议改 `getModes`、一个挂在 `行 587`，而不是各自在出口拦截？
   - **答**：帧率白名单在 `getModes` 组装阶段过滤，SF 一开始就看不到被禁模式，避免在 `setActiveModeWithConstraints`（`行 611`）拦掉导致缺 `VsyncPeriodChangeTimeline`；DOZE 只能挂在 `setPowerMode` 的 `行 587` 降级点，且必须保留 `行 581` 能力查询与 `行 559` 的关 VSync。
   - **源码证据**：`HWComposer.cpp:267-293` 的 `:281-289`、`:605-616` 的 `:611`、`:555-603` 的 `:559`/`:581`/`:587`、2.5 节对比表。
3. **追问**：PowerHint 场景白名单能不能直接改 `SurfaceFlinger.cpp:2405` 的 `sessionEnabled`？
   - **答**：不行。那是整帧只判一次的缓存，改它破坏一致性；应改 `PowerAdvisor.cpp:187` 的 `usePowerHintSession()`，它综合开关、HAL 支持与会话状态。
   - **源码证据**：`PowerAdvisor.cpp:187`、`SurfaceFlinger.cpp:2405`、2.5 节评述与 Q8。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「强制 Client 直接改 `:666` 之前最好」→ 错。应改 `isClientCompositionForced`，否则可能绕过 `:662-663` 去重并操作最终状态。
- **反例 2**：「虚拟屏可以在运行时调 `enableHalVirtualDisplays(false)` 切换」→ 错。`SurfaceFlinger.cpp:654` 的 `ALOGW_IF(generator->inUse())` 表明使用中关闭会丢帧。
- **反例 3**：「secure 层可以随随便便放宽 `isSecure` 判定」→ 错。`OutputLayer.cpp:309-311` 是 DRM 内容不进非安全合成的保护，白名单必须带签名校验并保留其它强制分支。
- **反例 4**：「热插拔事后在 SF 侧删掉就行」→ 错。`HWComposer.cpp:955` 已写 `mPhysicalDisplayIdMap`，事后还要清 DisplayDeviceState 与 token，拦在 `行 899` 前最安全。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出每个场景的 hook 方法与行号 → 回看 2.1 hook 总表。
2. 把「硬件能力闸门」当作可删的「多余判断」 → 回看 8.5 红线清单第 3 条与 2.4。
3. 方案没有「属性开关默认关 + 回退方式 + 四类回归」 → 回看 3.1 流程与 Q10。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清定制方法，并能把「归类 → 找最靠前的判定点 → 最小补丁 + 开关 + 验证回退」迁移到任何一个新需求。

**三句话压缩版**：
1. **是什么**：HWC 定制是在七个职责面上找最小 hook 点注入产品策略，用「最小侵入 + 属性开关默认关 + 可回退」兜底。
2. **怎么走**：需求归类到职责面 → 查 hook 总表定位（如强制 Client 改 `OutputLayer.cpp:764-767`、热插拔拦在 `HWComposer.cpp:885-900`、虚拟屏开关在 `SurfaceFlinger.cpp:916-924`）→ 最小补丁 → `dumpsys`/`logcat` 验证 → 多屏、亮灭屏、投屏、secure 回归。
3. **为什么/边界**：全局显示链路风险高所以默认关；越早的判定点越省后续清理；硬件能力闸门与灭屏顺序不能绕；HAL 内部能力与 DRM 合规属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 中间画一条「一帧时间轴」：`Output.cpp:814` 逐层循环 → `OutputLayer.cpp:654` 强制判定（旁注 `行 764`）→ `OutputLayer.cpp:666` 写期望 → HAL validate → `HWC2.cpp:161-189` 收 changed；时间轴旁画两个旁路边框：「观测日志 `Output.cpp:814`、`行 851`」「PowerHint `PowerAdvisor.cpp:187`」；左边画 init/事务区：「虚拟屏开关 `SurfaceFlinger.cpp:916-924`」「热插拔闸门 `HWComposer.cpp:885` 早于 `:955`」；右边画电源区：「`setPowerMode`：`行 559` 关 VSync → `行 581` supportsDoze → `行 587` 降级」；底部写六个字「归类、定位、开关、验证、回归、回退」（对应 Q10 三件套）。

**迁移题（换场景仍用同一框架）**：
- 问题：新需求是「某车型固定只支持 60Hz，禁止切到其他刷新率」，请用本文框架给出完整方案（含 hook 点、开关、验证与回退）。
- 参考思路：归类到「帧率与能力面」；参考案例三与场景 9，在 `HWComposer.cpp:267-293` 的 `getModes` 组装 `HWCDisplayMode`（`行 281-289`）阶段过滤掉非 60Hz 配置，使 SF 一开始看不到；用属性开关默认关并打日志；验证用 `dumpsys SurfaceFlinger` 看刷新率与 `logcat`；回退关闭属性并重启 SF；不要改 `setActiveModeWithConstraints`（`:611`）以免破坏 `VsyncPeriodChangeTimeline`。
- **参考思路的正确性提示**：具体属性名与过滤结构需对照 8.1-8.4 补丁样式；跨厂商分支时行号按方法名重新对齐。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，给出「强制 Client」与「热插拔拦截」两个方案的 hook 文件与行号，并说明为什么不选相邻位置。
2. 解释为什么「删掉 `supportsDoze` 查询」或「在 `setActiveModeWithConstraints` 里拦 config」会出问题。
3. 给定「录屏出现 HAL 虚拟屏黑屏」，按「归类 → hook → 补丁 → 验证 → 回退」六段写出一页方案。

**回到原文补课路径**：
- 职责面与场景清单：回看 1.4、1.5。
- hook 点与取舍：回看 2.1-2.6。
- 案例与红线：回看第 8 章 8.1-8.5 与 8.7。
- 机制基础：回看 `hwc/01_architecture` 至 `hwc/07_vsync_power`；实战补丁见 `hwc/demos/`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
