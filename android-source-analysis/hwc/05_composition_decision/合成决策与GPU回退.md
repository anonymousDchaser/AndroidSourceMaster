# 合成决策与 GPU 回退（功能 05）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `awk` 取得。
> 源码基线为 Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。代码片段首行注释用「相对 AOSP 根路径 + 行号区间」，完整绝对路径示例：`源码根目录\frameworks\native\services\surfaceflinger\CompositionEngine\src\OutputLayer.cpp`。
> 核心文件：`CompositionEngine/src/Output.cpp`、`OutputLayer.cpp`、`Display.cpp`、`DisplayColorProfile.cpp`、`RenderSurface.cpp`；枚举 `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/Composition.aidl` 与 `2.1/IComposerClient.hal`；HWC 侧 `DisplayHardware/HWC2.cpp`、`AidlComposerHal.cpp`、`HWComposer.cpp`、`HWComposer.h`。
> 一句话摘要：每个 Layer 的 `Composition` 类型由 SF 侧 `writeCompositionTypeToHWC` 经 `setLayerCompositionType` 写进 Writer，HAL 在 validate 后用 `getChangedCompositionTypes` 把叠不了的层改回 `CLIENT`，SF 经 `applyChangedTypesToLayers` 接受并让 RenderEngine 画进 client target；本基线实测**没有 Refresher 类型**，且 SF 侧不数 plane，plane 超限与格式不支持由 HAL 通过 changed 请求回退，只有 secure 层、非法旋转、圆角、dataspace 不支持等由 SF 侧主动强制 Client。

## 1. 功能说明与设计理念
### 1.1 是什么（What）

合成决策回答「这一帧每一层由谁画」。`Hwc2` 契约给每个 Layer 一个 `Composition` 枚举值：SF 先按层属性提出一个**期望类型**写进命令队列，HAL 在 `validateDisplay` 时检查硬件能力，把叠不了的层通过 `getChangedCompositionTypes` 请求改为 `CLIENT`，SF 接受变更后由 GPU 合成，结果放进 client target 再交给 HWC 上屏。

| 层次 | 代表方法 | 定义位置 |
|---|---|---|
| 类型定义 | `enum Composition` 七个值 | `Composition.aidl:24-89`、`IComposerClient.hal:133` |
| SF 期望类型写入 | `writeCompositionTypeToHWC` 与 `setCompositionType` | `OutputLayer.cpp:649-673`、`HWC2.cpp:809-817` |
| HAL 命令写入 | `setLayerCompositionType` | `AidlComposerHal.cpp:707-712`、`ComposerHal.h:188` |
| 决策入口 | `chooseCompositionStrategy` | `Output.cpp:1055`、`Display.cpp:264` |
| 变更应用 | `applyChangedTypesToLayers` 与 `applyDeviceCompositionTypeChange` | `Display.cpp:341-358`、`OutputLayer.cpp:769` |
| GPU 落地 | `composeSurfaces` 与 client target | `Output.cpp:1299`、`HWComposer.cpp:395` |

**本基线实测**：AIDL composer3 的 `Composition`（`Composition.aidl:24-89`）是 `INVALID=0`、`CLIENT=1`、`DEVICE=2`、`SOLID_COLOR=3`、`CURSOR=4`、`SIDEBAND=5`、`DISPLAY_DECORATION=6` 共 **7 个值**；题目常列的 `Refresher` 在本基线**不存在**（实测 `grep -rn 'Refresher\|REFRESHER'` 于 `DisplayHardware/` 与 `hardware/interfaces/graphics/composer/` 均无结果），取而代之的是 `DISPLAY_DECORATION`（`:88`）。详见 1.5 与 8.3。

### 1.2 为什么（Why）——5 个设计要点

1. **能力判定归 HAL、属性归 SF**：`OutputLayer.cpp:649-673` 只写「期望」，真正能否 DEVICE 由 HAL 在 validate 决定；`HWComposer.cpp:479` 把结果取回。
2. **CLIENT 是唯一不可被 HAL 改走的类型**：`Composition.aidl:26-33` 注释明确「The device must not request any composition type changes for layers of this type」，这是 GPU 回退单向性的契约保证。
3. **强制 Client 在 SF 侧就能短路**：`OutputLayer.cpp:309-311` 对 secure 层与 `ROT_INVALID` 直接置 `forceClientComposition`，`:351-354` 加上 dataspace 不支持，避免把这些层白送进 HAL 再被退回。
4. **changed 需要类型合法性校验**：`OutputLayer.cpp:737-762` 的 `detectDisallowedCompositionTypeChange` 只允许 `DEVICE/SOLID_COLOR → CLIENT` 与 `CURSOR/SIDEBAND/DISPLAY_DECORATION → CLIENT 或 DEVICE`，防止 HAL 乱改。
5. **client target 只在有 Client 层时 dequeued**：`Output.cpp:1287` 用 `usesClientComposition || flipClientTarget` 控制，省一次无谓的 buffer 申请。

### 1.3 怎么做（How）

一句话：**`Output::writeCompositionState`（`Output.cpp:793`）逐层调 `OutputLayer::writeStateToHWC` → `writeCompositionTypeToHWC`（`OutputLayer.cpp:649`）用 `setCompositionType` 写期望值 → `prepareFrame`（`Output.cpp:1045`）调 `Display::chooseCompositionStrategy`（`Display.cpp:264`）转发 `getDeviceCompositionChanges` → HAL 回 `changedTypes` → `applyCompositionStrategy`（`Display.cpp:311`）经 `applyChangedTypesToLayers` 改写层状态 → `finishFrame` 里 `dequeueRenderBuffer` 与 `composeSurfaces` 用 RenderEngine 画 client target → `FramebufferSurface` 或 `VirtualDisplaySurface` 把结果 `setClientTarget` 给 HWC → `present`**。详见第 2、3、7 章。

### 1.4 决策与回退总图

```mermaid
graph TD
    L["Layer 属性 secure 与 transform 与 dataspace"]
    W["writeCompositionTypeToHWC 写期望类型 行649"]
    FORCE["SF 侧 forceClientComposition 行309 与 行351"]
    HALC["HAL validate 判定硬件能力"]
    CH["getChangedCompositionTypes 行479"]
    APPLY["applyChangedTypesToLayers 行341"]
    GPU["RenderEngine composeSurfaces 行1299"]
    CT["setClientTarget 行395 与 client target"]
    PRESENT["present 行543"]
    L --> W --> FORCE --> HALC --> CH --> APPLY --> GPU --> CT --> PRESENT
```

**评述**：`FORCE → HALC` 是 SF 侧主动回退，`CH → APPLY` 是 HAL 侧请求回退，两条路径最终都汇到 `GPU`。题目常说的「超出 plane 数」属于后者；**本基线 SF 侧没有任何 plane 计数代码**（实测 `grep -rn 'plane'` 于 `CompositionEngine/src/` 仅 `OutputLayer.cpp:482` 一句 `set plane alpha` 日志），这是 05 最需要先纠正的误解。

### 1.5 命名校正（本基线实测）

| 常见说法 | 本基线实测对象 | 位置 |
|---|---|---|
| `Refresher` 合成类型 | **本版本不存在**；第 6 个值是 `DISPLAY_DECORATION` | `Composition.aidl:88` |
| `setCompositionType` 在 Composer 层 | Composer 层叫 `setLayerCompositionType`；`HWC2::Layer` 层才叫 `setCompositionType` | `ComposerHal.h:188`、`HWC2.cpp:809` |
| SF 侧按 plane 数决定 GPU 回退 | **不存在**；plane 超限由 HAL 经 changedTypes 请求 | `HWComposer.cpp:479`、`Display.cpp:341` |
| SF 侧判定 pixel format 是否支持 | **无显式白名单**；SF 侧只判 dataspace，pixel format 由 HAL 的 clientTargetProperty 指定 | `OutputLayer.cpp:351`、`Display.cpp:383-395` |
| `chooseCompositionStrategy` 在 HWC 里 | 在 compositionengine 的 `Output` 与 `Display` 里，它只是转发到 HWComposer | `Output.cpp:1055`、`Display.cpp:264-309` |

> 无法确认的 HAL 内部 plane 分配与格式判定一律标注「需核实」，不编造。

## 2. 核心代码剖析

### 2.1 知识点一：HWC2 Composition 七个类型与变更许可

```cpp
// hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/Composition.aidl 行 24-89 已实测
enum Composition {
    INVALID = 0,
    /**
     * The client must composite this layer into the client target buffer
     * (provided to the device through setClientTarget).
     * The device must not request any composition type changes for layers
     * of this type.
     */
    CLIENT = 1,                                                                   // 行 33
    /**
     * The device must handle the composition of this layer through a
     * hardware overlay or other similar means.
     * Upon validateDisplay, the device may request a change from this
     * type to CLIENT.
     */
    DEVICE = 2,                                                                   // 行 41
    SOLID_COLOR = 3,                                                              // 行 52
    CURSOR = 4,                                                                   // 行 65
    SIDEBAND = 5,                                                                 // 行 75
    DISPLAY_DECORATION = 6,                                                       // 行 88
}
```

**讲解**：注释就是决策规则表。`CLIENT`（`:26-33`）由 GPU 画进 client target，且**HAL 不得再改它**——所以 GPU 回退是单向的；`DEVICE`（`:34-41`）由硬件 overlay 叠，validate 时可被请求改回 CLIENT；`SOLID_COLOR`（`:42-52`）用 `setLayerColor` 填色，不支持时改 CLIENT；`CURSOR`（`:53-65`）额外支持 `setCursorPosition` 异步移位，可改 DEVICE 或 CLIENT；`SIDEBAND`（`:66-75`）仅 `Capability.SIDEBAND_STREAM` 支持；`DISPLAY_DECORATION`（`:76-88`）是挖孔屏与圆角的抗锯齿装饰层，需 `getDisplayDecorationSupport` 返回有效结构。HIDL 2.1 同名枚举在 `IComposerClient.hal:133-165` 起，取值口径一致。`OutputLayer.cpp:737-755` 的 switch 恰好覆盖这 7 个值，是「本基线没有 Refresher」的旁证。

| 类型 | 值 | 谁画 | HAL 可请求改成 |
|---|---|---|---|
| `INVALID` | 0 | 无 | 无 |
| `CLIENT` | 1 | GPU 进 client target | **不可改** |
| `DEVICE` | 2 | HWC overlay | CLIENT |
| `SOLID_COLOR` | 3 | HWC 填色 | CLIENT |
| `CURSOR` | 4 | HWC 光标层 | DEVICE 或 CLIENT |
| `SIDEBAND` | 5 | HWC 侧带流 | DEVICE 或 CLIENT |
| `DISPLAY_DECORATION` | 6 | HWC 装饰层 | DEVICE 或 CLIENT |

### 2.2 知识点二：chooseCompositionStrategy 是转发而非决策

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/Display.cpp 行 264-323 已实测
bool Display::chooseCompositionStrategy(
        std::optional<android::HWComposer::DeviceRequestedChanges>* outChanges) {
    ATRACE_CALL(); if (mIsDisconnected) return false;                       // 行 268-272
    const auto halDisplayId = HalDisplayId::tryCast(mId);                   // 行 274
    if (!halDisplayId) return false;
// ... 行 276-283：局部 changes 与 hwc 取用
    auto& hwc = getCompositionEngine().getHwComposer();
#ifdef MTK_VDS_EXPECTED_PRESENT_TIME
    if (status_t result = hwc.getDeviceCompositionChanges(*halDisplayId,
            anyLayersRequireClientComposition(), getState().earliestPresentTime,
            getState().previousPresentFence,
            isVirtual() ? getState().expectedPresentTimeForVds : getState().expectedPresentTime,
            outChanges); result != NO_ERROR) { return false; }              // 行 284-289
// ... 行 290-295：MTK 错误日志略
#else
    if (status_t result = hwc.getDeviceCompositionChanges(*halDisplayId,
            anyLayersRequireClientComposition(), getState().earliestPresentTime,
            getState().previousPresentFence, getState().expectedPresentTime, outChanges);
        result != NO_ERROR) { return false; }                              // 行 296-300
// ... 行 301-306：AOSP 错误日志略
#endif
    return true;                                                            // 行 308
}
void Display::applyCompositionStrategy(const std::optional<DeviceRequestedChanges>& changes) { // 行 311
    if (changes) {
        applyChangedTypesToLayers(changes->changedTypes);                   // 行 313
        applyDisplayRequests(changes->displayRequests);
        applyLayerRequestsToLayers(changes->layerRequests);
        applyClientTargetRequests(changes->clientTargetProperty);           // 行 316
    }
    auto& state = editState();
    state.usesClientComposition = anyLayersRequireClientComposition();      // 行 321
    state.usesDeviceComposition = !allLayersRequireClientComposition();     // 行 322
}
```

**讲解**：名字叫 strategy，实际只做两件事——`行 274` 把 SF 的 displayId 转成 HAL handle，`:284` 把「是否有 Client 层」连同时间参数转发给 `HWComposer::getDeviceCompositionChanges`，**决策本身在 HAL**。关键入参 `anyLayersRequireClientComposition()`（`Output.cpp:1765-1769`，`std::any_of` 逐层 `requiresClientComposition()`）正是 `HWComposer.cpp:434` 判定 `frameUsesClientComposition` 的依据：有 Client 层就不能 skipValidate。`行 311-323` 是回包落地：四类 changes 依次应用（`:313-316`），最后由最终层状态反算 `usesClientComposition` 与 `usesDeviceComposition`（`:321-322`）。调用点在 `Output::prepareFrame`（`Output.cpp:1055`），后面 `:1056` `resetCompositionStrategy`、`:1061` `applyCompositionStrategy`、`:1063` `finishPrepareFrame`。

| 步骤 | 方法 | 行号 | 归属 |
|---|---|---|---|
| 触发 | `Output::prepareFrame` | `Output.cpp:1055` | SF |
| 转发 | `Display::chooseCompositionStrategy` | `Display.cpp:264-309` | SF |
| 判定 | `HWComposer::getDeviceCompositionChanges` | `HWComposer.cpp:407` | SF 封装 |
| 能力决策 | HAL validate | 契约 `IComposerClient.hal:840` | HAL |
| 回填 | `Display::applyCompositionStrategy` | `Display.cpp:311-323` | SF |

### 2.3 知识点三：setLayerCompositionType 三层转发

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 649-673 已实测
void OutputLayer::writeCompositionTypeToHWC(HWC2::Layer* hwcLayer,
                                            Composition requestedCompositionType,
                                            bool isPeekingThrough, bool skipLayer) {
    auto& outputDependentState = editState();
    if (isClientCompositionForced(isPeekingThrough)) {                            // 行 654
        // If we are forcing client composition, we need to tell the HWC
        requestedCompositionType = Composition::CLIENT;                          // 行 656
    }
    // Set the requested composition type with the HWC whenever it changes
    if (outputDependentState.hwc->hwcCompositionType != requestedCompositionType ||
        (outputDependentState.hwc->layerSkipped && !skipLayer)) {                // 行 662-663
        outputDependentState.hwc->hwcCompositionType = requestedCompositionType;
        if (auto error = hwcLayer->setCompositionType(requestedCompositionType); // 行 666
            error != hal::Error::NONE) {
            ALOGE("[%s] Failed to set composition type %s: %s (%d)", getLayerFE().getDebugName(),
                  to_string(requestedCompositionType).c_str(),
                  to_string(error).c_str(), static_cast<int32_t>(error));
        }
    }
}

// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 809-817 已实测
Error Layer::setCompositionType(Composition type)                                 // 行 809
{
    if (CC_UNLIKELY(!mDisplay)) {
        return Error::BAD_DISPLAY;
    }
    auto intError = mComposer.setLayerCompositionType(mDisplay->getId(), mId, type); // 行 815
    return static_cast<Error>(intError);
}
```

**讲解**：`行 654` 的 `isClientCompositionForced`（实现 `OutputLayer.cpp:764-767`）一旦命中就把期望类型强制覆写为 `CLIENT`（`:656`）——这是 SF 侧主动 GPU 回退的**最终落点**。`行 662-663` 是优化：只有类型变化或本层上一帧被 skip 时才重发，避免每帧重复写同一条命令。`行 666` 调到 `HWC2::Layer::setCompositionType`（`HWC2.cpp:809-817`），后者 `:815` 转 `mComposer.setLayerCompositionType`。最底层 `AidlComposerHal.cpp:707-712` 只是 `mWriter.setLayerCompositionType(...)` 写队列并返回 `Error::NONE`（`:710-711`），真正提交要等 validate 或 present 的 `execute()`（见 `hwc/04_validate_present`）。`HWC2.h:332` 是便捷类声明，`ComposerHal.h:188` 是纯虚接口声明。

| 层次 | 方法 | 行号 | 动作 |
|---|---|---|---|
| 策略写入 | `OutputLayer::writeCompositionTypeToHWC` | `OutputLayer.cpp:649-673` | 强制 CLIENT 并去重 |
| HWC2 便捷类 | `Layer::setCompositionType` | `HWC2.cpp:809-817` | 转 displayId 与 layerId |
| Composer 接口 | `setLayerCompositionType` | `ComposerHal.h:188` | 纯虚声明 |
| AIDL 实现 | `AidlComposer::setLayerCompositionType` | `AidlComposerHal.cpp:707-712` | 写 Writer 队列 |
| HIDL 实现 | `HidlComposer::setLayerCompositionType` | `HidlComposerHal.cpp:758` | 写 CommandWriter |

### 2.4 知识点四：GPU 回退触发条件（SF 侧主动强制）

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 295-355、545-557、764-767 已实测
    if (includeGeometry) {
        state.forceClientComposition = false;                                     // 行 302 先清零
        state.displayFrame = calculateOutputDisplayFrame();
        state.sourceCrop = calculateOutputSourceCrop(internalDisplayRotationFlags);
        state.bufferTransform = static_cast<Hwc2::Transform>(
                calculateOutputRelativeBufferTransform(internalDisplayRotationFlags)); // 行 306-307
        if ((layerFEState->isSecure && !outputState.isSecure) ||
            (state.bufferTransform & ui::Transform::ROT_INVALID)) {               // 行 309-310
            state.forceClientComposition = true;                                 // 行 311
        }
    }
    state.dataspace = layerFEState->isColorspaceAgnostic &&
                    outputState.targetDataspace != ui::Dataspace::UNKNOWN
            ? outputState.targetDataspace
            : layerFEState->dataspace;                                            // 行 318-321
    // These are evaluated every frame as they can potentially change at any time.
    if (layerFEState->forceClientComposition || !profile.isDataspaceSupported(state.dataspace) ||
        forceClientComposition) {                                                 // 行 351-352
        state.forceClientComposition = true;                                     // 行 353
    }
// ... 行 545-557：setColorTransform 返回 UNSUPPORTED 也强制 Client
    switch (auto error = hwcLayer->setColorTransform(outputIndependentState.colorTransform)) {
        case hal::Error::NONE: break;
        case hal::Error::UNSUPPORTED:
            editState().forceClientComposition = true;                            // 行 552
            break;
    }
bool OutputLayer::isClientCompositionForced(bool isPeekingThrough) const {       // 行 764
    return getState().forceClientComposition ||
            (!isPeekingThrough && getLayerFE().hasRoundedCorners());             // 行 765-766
}
```

**讲解**：这是「本基线 GPU 回退触发条件」的**实测全集**，共 6 类 SF 侧主动强制：① `行 309` secure 层落到非 secure output；② `行 310` `bufferTransform & ROT_INVALID`（非法旋转）；③ `行 351` 前端 `layerFEState->forceClientComposition`；④ `行 351` `!profile.isDataspaceSupported(state.dataspace)`（实现 `DisplayColorProfile.cpp:379`，是 **dataspace 而非 pixel format**）；⑤ `行 351` 调用方传入的 `forceClientComposition` 参数；⑥ `行 552` `setColorTransform` 返回 `UNSUPPORTED`；外加 `行 765-766` 的 `hasRoundedCorners` 圆角。`行 302` 先清零说明这些是逐帧重算的。`isClientCompositionForced` 命中后在 2.3 的 `行 656` 写成 `CLIENT`。Planner 也读这个标志（`planner/Planner.cpp:192`、`CachedSet.cpp:314`）来决定层缓存。

| 触发条件 | 判定位置 | 归因 |
|---|---|---|
| secure 层在非 secure 屏 | `OutputLayer.cpp:309` | SF 主动 |
| transform 含 ROT_INVALID | `OutputLayer.cpp:310` | SF 主动 |
| 前端 forceClientComposition 或入参强制 | `OutputLayer.cpp:351-353` | SF 主动 |
| dataspace 不被 DisplayColorProfile 支持 | `OutputLayer.cpp:351`、`DisplayColorProfile.cpp:379` | SF 主动 |
| setColorTransform 返回 UNSUPPORTED | `OutputLayer.cpp:552` | SF 主动 |
| 非 peekingThrough 且 hasRoundedCorners | `OutputLayer.cpp:765-766` | SF 主动 |
| 超出 HWC plane 数 | `HWComposer.cpp:479` 收 changedTypes | HAL 请求 需核实 |
| 不支持的 pixel format | `Display.cpp:383-395` 收 clientTargetProperty | HAL 建议 需核实 |

```mermaid
flowchart TD
    START["updateCompositionState 每帧重算"]
    CLEAR["forceClientComposition 清零 行302"]
    S["secure 或 ROT_INVALID 行309 与 行310"]
    D["dataspace 不支持 行351"]
    F["前端强制或入参强制 行351"]
    R["hasRoundedCorners 行765"]
    CLIENT["writeCompositionTypeToHWC 写 CLIENT 行656"]
    HAL["HAL validate 再按能力回退"]
    START --> CLEAR
    CLEAR --> S --> CLIENT
    CLEAR --> D --> CLIENT
    CLEAR --> F --> CLIENT
    CLEAR --> R --> CLIENT
    CLIENT --> HAL
```

**实测结论**：题目列的「超出 plane 数 / transform / 不支持 pixel format / secure 层」中，只有 **secure 层** 与 **ROT_INVALID transform** 在 SF 侧有显式代码；plane 数与 pixel format 由厂商 HAL 在 validate 时判定，经 `HWComposer.cpp:479` 的 `getChangedCompositionTypes` 回退；pixel format 还会通过 `Display.cpp:383-395` 的 `applyClientTargetRequests` 反向指定给 client target。

### 2.5 知识点五：validate 返回 changed 的处理

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/Display.cpp 行 341-365 与 OutputLayer.cpp 行 727-782 已实测
void Display::applyChangedTypesToLayers(const ChangedTypes& changedTypes) { // 行 341
    if (changedTypes.empty()) return;                                      // 行 342-344
    for (auto* layer : getOutputLayersOrderedByZ()) {
        auto hwcLayer = layer->getHwcLayer();
        if (!hwcLayer) continue;
        if (auto it = changedTypes.find(hwcLayer); it != changedTypes.end()) { // 行 352
            layer->applyDeviceCompositionTypeChange(
                    static_cast<aidl::android::hardware::graphics::composer3::Composition>(
                            it->second));                                  // 行 353-355
        }
    }
}
void Display::applyDisplayRequests(const DisplayRequests& displayRequests) { // 行 360
    auto& state = editState();
    state.flipClientTarget = (static_cast<uint32_t>(displayRequests) &
                              static_cast<uint32_t>(hal::DisplayRequest::FLIP_CLIENT_TARGET)) != 0; // 行 362-363
    // Note: HWC2::DisplayRequest::WriteClientTargetToOutput is currently ignored.
}
// ... 行 366-380：layerRequests 与 clientTargetProperty 应用略
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 727-782 已实测
// ... 行 737-762：detectDisallowedCompositionTypeChange 的 switch 略
void OutputLayer::applyDeviceCompositionTypeChange(Composition compositionType) { // 行 769
    auto& state = editState();
    LOG_FATAL_IF(!state.hwc);
    auto& hwcState = *state.hwc;
    if (!hwcState.layerSkipped) {
        detectDisallowedCompositionTypeChange(hwcState.hwcCompositionType, compositionType); // 行 778
    }
    hwcState.hwcCompositionType = compositionType;                         // 行 781
}
bool OutputLayer::requiresClientComposition() const {                       // 行 727
    const auto& state = getState();
    return !state.hwc || state.hwc->hwcCompositionType == Composition::CLIENT; // 行 729
}
```

**讲解**：`行 341-358` 把 HAL 的 `changedTypes`（以 `HWC2::Layer*` 为键）按 Z 序逐个匹配到 OutputLayer，`:353-355` 转成 AIDL `Composition` 后调 `applyDeviceCompositionTypeChange`。后者（`OutputLayer.cpp:769-782`）先用 `detectDisallowedCompositionTypeChange`（`:737-762`）校验合法性——`DEVICE/SOLID_COLOR` 只允许改 CLIENT，`CURSOR/SIDEBAND/DISPLAY_DECORATION` 允许改 CLIENT 或 DEVICE，非法会 `:758-760` 打 `ALOGE`；`:781` 才真正写回 `hwcState.hwcCompositionType`。`行 727-730` 的 `requiresClientComposition` 只看两件事：无 hwc 状态，或类型等于 `CLIENT`，这正是 2.2 里 `anyLayersRequireClientComposition` 的判定源。`行 360-365` 单独处理 `FLIP_CLIENT_TARGET` 显示请求，注释明确 `WriteClientTargetToOutput` 在本基线被忽略。

| 回包项 | 应用方法 | 合法性校验 | 行号 |
|---|---|---|---|
| changedTypes | `applyChangedTypesToLayers` | `detectDisallowedCompositionTypeChange` | `Display.cpp:341`、`OutputLayer.cpp:737` |
| displayRequests | `applyDisplayRequests` | 仅取 FLIP_CLIENT_TARGET | `Display.cpp:360-365` |
| layerRequests | `applyLayerRequestsToLayers` | 逐层匹配 hwcLayer | `Display.cpp:367-380` |
| clientTargetProperty | `applyClientTargetRequests` | dataspace 为 UNKNOWN 则跳过 | `Display.cpp:383-388` |

**评述**：`Hal.h:75-77` 的 `hasChangesError` 让 `HAS_CHANGES` 不算失败，SF 才走到这里；若 HAL 返回 0 changes，`行 342-344` 直接 return，`applyCompositionStrategy` 仍会按最终状态重算 `usesClientComposition`（`Display.cpp:321`）。

### 2.6 知识点六：RenderEngine 与 client target 的关系

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp 行 1280-1297、1612-1624、1646-1649 已实测
bool Output::dequeueRenderBuffer(base::unique_fd* bufferFence,
                                 std::shared_ptr<renderengine::ExternalTexture>* tex) {
    const auto& outputState = getState();
    // If we aren't doing client composition on this output, but do have a
    // flipClientTarget request for this frame on this output, we still need to
    // dequeue a buffer.
    if (outputState.usesClientComposition || outputState.flipClientTarget) {     // 行 1287
        *tex = mRenderSurface->dequeueBuffer(bufferFence);                       // 行 1288
        if (*tex == nullptr) {
            ALOGW("Dequeuing buffer for display [%s] failed, bailing out of "
                  "client composition for this frame", mName.c_str());
            return false;
        }
    }
    return true;
}
void Output::postFramebuffer() {                                                 // 行 1612
    if (!getState().isEnabled) {
        return;
    }
    auto& outputState = editState();
    outputState.dirtyRegion.clear();
    mRenderSurface->flip();                                                       // 行 1622
    auto frame = presentAndGetFrameFences();                                     // 行 1624
    // ... 逐层取 releaseFence，client 合成本帧还要 merge
    if (outputState.usesClientComposition) {
        releaseFence =
                Fence::merge("LayerRelease", releaseFence, frame.clientTargetAcquireFence); // 行 1647-1648
    }
}
```

**讲解**：client target 就是 GPU 的输出缓冲：`行 1287` 只有 `usesClientComposition`（由 `Display.cpp:321` 算出）或 `flipClientTarget` 为真才 `dequeueBuffer`（`:1288`），拿不到就 `:1290-1293` 打 `ALOGW` 放弃本帧 client 合成。真正的 GPU 绘制在 `composeSurfaces`（`Output.cpp:1299`，由 `finishFrame` 于 `:1167` 或 `prepareFrameAsync` 于 `:1092` 调用），它调 RenderEngine 把所有 `requiresClientComposition()` 的层画进这块 buffer。随后 `postFramebuffer` 的 `行 1622` `mRenderSurface->flip()` 把 buffer 交出去，物理屏由 `FramebufferSurface::nextBuffer`（`FramebufferSurface.cpp:168`）调 `mHwc.setClientTarget`，虚拟屏由 `VirtualDisplaySurface::advanceFrame`（`VirtualDisplaySurface.cpp:267`）调同一个 `HWComposer::setClientTarget`（`HWComposer.cpp:395-405`）→ `HWC2.cpp:460-468` 的 `Display::setClientTarget`（`:465`）。`行 1647-1648` 把 `clientTargetAcquireFence` 并入 releaseFence，保证 GPU 读完前 buffer 不被释放。

| 环节 | 方法 | 行号 | 作用 |
|---|---|---|---|
| 是否需要 client target | `dequeueRenderBuffer` | `Output.cpp:1280-1297` | 按 usesClientComposition 决定是否 dequeue |
| GPU 绘制 | `composeSurfaces` | `Output.cpp:1299`、`RenderSurface.cpp:154` | RenderEngine 画 CLIENT 层 |
| 提交缓冲 | `flip` 与 `queueBuffer` | `Output.cpp:1622`、`RenderSurface.cpp:264`、`:205` | 交还给 DisplaySurface |
| 交给 HWC | `setClientTarget` | `HWComposer.cpp:395`、`HWC2.cpp:460` | 设置 HWC framebuffer target |
| 释放保护 | `Fence::merge` | `Output.cpp:1647-1648` | 合并 clientTargetAcquireFence |

## 3. 执行流程（Mermaid 时序图）

### 3.1 合成决策与 GPU 回退主链路

```mermaid
sequenceDiagram
    participant O as Output
    participant OL as OutputLayer
    participant D as compositionengine Display
    participant H as HWComposer
    participant HAL as Composer HAL
    participant RE as RenderEngine
    participant DS as DisplaySurface
    O->>OL: writeStateToHWC 行851
    OL->>H: setCompositionType 行666 写期望值
    O->>D: chooseCompositionStrategy 行1055
    D->>H: getDeviceCompositionChanges 行284
    H->>HAL: validate 带全部层属性
    HAL-->>H: changedTypes 请求改回 CLIENT
    H-->>D: DeviceRequestedChanges 行491
    D->>OL: applyDeviceCompositionTypeChange 行353
    D->>O: usesClientComposition 行321
    O->>RE: composeSurfaces 行1299 画 client target
    O->>DS: flip 行1622 与 setClientTarget 行395
    O->>H: present 行543
```

**评述**：`setCompositionType` 与 `setClientTarget` 都只是写命令队列，真正跨进程分别在 validate 与 present 的 `execute()`；GPU 绘制夹在两者之间，这就是 05 的时序骨架。

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. HWC2 的 Composition 有哪几种，本基线有什么差异？
**常考厂商**：华为 / 小米 / 字节 / OPPO
**考点**：枚举口径
**答案**：`Composition.aidl:24-89` 共 7 个值：`INVALID=0`、`CLIENT=1`、`DEVICE=2`、`SOLID_COLOR=3`、`CURSOR=4`、`SIDEBAND=5`、`DISPLAY_DECORATION=6`。`CLIENT` 由 GPU 画进 client target 且 `:30-31` 明确「device must not request any composition type changes」；`DEVICE` 可被请求改回 CLIENT（`:39`）；`DISPLAY_DECORATION` 是挖孔屏圆角装饰层（`:76-88`）。HIDL 口径见 `IComposerClient.hal:133`。
**加分项 / 追问**：「有 Refresher 吗？」→ **本基线没有**，实测 `grep -rn 'Refresher\|REFRESHER'` 于相关目录无结果；`OutputLayer.cpp:739-754` 的 switch 只覆盖这 7 个值可作旁证。

### Q2. 为什么 CLIENT 类型不能被 HAL 改走？
**常考厂商**：字节 / 荣耀 / 车厂
**考点**：回退单向性
**答案**：`Composition.aidl:26-33` 注释规定 CLIENT 层由 client 合成进 client target，且「The device must not request any composition type changes for layers of this type」。反过来 `CURSOR`（`:60-61`）却允许改 DEVICE 或 CLIENT。SF 侧 `OutputLayer.cpp:737-755` 的 `detectDisallowedCompositionTypeChange` 从 `INVALID`/`CLIENT` 出发一律返回 false，即不认为任何变更合法；`:778` 在应用前调用它校验。
**加分项 / 追问**：「若 HAL 违规改了会怎样？」→ `:757-761` 只打 `ALOGE` 记录，`:781` 仍会写回，属容错而非强拦。

### Q3. chooseCompositionStrategy 到底在哪决策？
**常考厂商**：OPPO / vivo / 腾讯
**考点**：策略归属
**答案**：`Output.cpp:1055` 调 `Display::chooseCompositionStrategy`（`Display.cpp:264-309`），它只做 `HalDisplayId::tryCast`（`:274`）与转发 `hwc.getDeviceCompositionChanges(...)`（`:284`），把 `anyLayersRequireClientComposition()`（`Output.cpp:1765-1769`）当入参。**决策在 HAL 的 validate**。回包由 `Display::applyCompositionStrategy`（`:311-323`）应用并反算 `usesClientComposition`（`:321`）。
**加分项 / 追问**：「那个入参影响什么？」→ 它成为 `HWComposer.cpp:434` 的 `frameUsesClientComposition`，有 Client 层就禁止 skipValidate。

### Q4. setLayerCompositionType 与 setCompositionType 有什么区别？
**常考厂商**：小米 / 快手 / 车厂
**考点**：命名分层
**答案**：`OutputLayer.cpp:649-673` 的 `writeCompositionTypeToHWC` 在 `:666` 调 `HWC2::Layer::setCompositionType`（`HWC2.cpp:809-817`），后者 `:815` 转 `mComposer.setLayerCompositionType`（纯虚声明 `ComposerHal.h:188`），AIDL 实现 `AidlComposerHal.cpp:707-712` 只是 `mWriter.setLayerCompositionType(...)`（`:710`）写队列。`ComposerHal.h` 层叫 `setLayerCompositionType`，`HWC2.h:332` 层才叫 `setCompositionType`。
**加分项 / 追问**：「什么时候真正发给 HAL？」→ validate 或 present 的 `execute()`（`AidlComposerHal.cpp:620`、`:522`），见 `hwc/04_validate_present`。

### Q5. GPU 回退在 SF 侧有哪些显式触发条件？
**常考厂商**：华为 / 字节 / 大疆 / 车厂
**考点**：实测触发全集
**答案**：`OutputLayer.cpp` 共 6 类：① `:309` secure 层落到非 secure output；② `:310` `bufferTransform & ROT_INVALID`；③ `:351` 前端 `forceClientComposition`；④ `:351` `!profile.isDataspaceSupported(state.dataspace)`（实现 `DisplayColorProfile.cpp:379`）；⑤ `:351` 入参 `forceClientComposition`；⑥ `:552` `setColorTransform` 返回 `UNSUPPORTED`；另加 `:765-766` `hasRoundedCorners`。命中后 `:302` 的清零逻辑说明逐帧重算，`isClientCompositionForced`（`:764`）在 `writeCompositionTypeToHWC:656` 覆写为 `CLIENT`。
**加分项 / 追问**：「有 pixel format 白名单吗？」→ **没有**，SF 侧只判 dataspace；pixel format 由 HAL 通过 `clientTargetProperty`（`Display.cpp:383-395`）指定。

### Q6. 超出 HWC plane 数是谁判定的？
**常考厂商**：小米 / OPPO / 车厂
**考点**：边界澄清
**答案**：**不是 SF**。实测 `grep -rn 'plane'` 于 `CompositionEngine/src/` 只有 `OutputLayer.cpp:482` 的 `set plane alpha` 日志，无任何 plane 计数或上限比对。plane 数属厂商 HAL 能力，HAL 在 validate 时把叠不下的 `DEVICE` 层经 `getChangedCompositionTypes`（`HWComposer.cpp:479`）请求改为 CLIENT，SF 在 `Display.cpp:341-358` 接受。**HAL 内部如何分配 plane 需核实**，本专题不猜测。
**加分项 / 追问**：「那 SF 为什么要传 anyLayersRequireClientComposition？」→ 只用于 `HWComposer.cpp:434` 决定能否 skipValidate，与 plane 数无关。

### Q7. validate 返回 changed 之后 SF 怎么处理？
**常考厂商**：荣耀 / vivo / 美团
**考点**：变更应用链
**答案**：`HWComposer.cpp:477-495` 把四类回包塞进 `DeviceRequestedChanges`（结构 `HWComposer.h:78-91`）；`Display::applyCompositionStrategy`（`Display.cpp:311-317`）依次调 `applyChangedTypesToLayers`（`:341-358`）、`applyDisplayRequests`（`:360-365`）、`applyLayerRequestsToLayers`、`:316` 的 `applyClientTargetRequests`。前者按 Z 序匹配 `HWC2::Layer*` 后调 `OutputLayer::applyDeviceCompositionTypeChange`（`:769-782`），其中 `:778` 先跑 `detectDisallowedCompositionTypeChange`（`:737-762`）校验，`:781` 写回 `hwcCompositionType`。
**加分项 / 追问**：「0 changes 时还跑吗？」→ `applyChangedTypesToLayers:342-344` 直接 return，但 `applyCompositionStrategy:321-322` 仍按最终状态重算两个 uses 标志。

### Q8. requiresClientComposition 判定的依据是什么？
**常考厂商**：字节 / 车厂 / 腾讯
**考点**：状态读取
**答案**：`OutputLayer.cpp:727-730`：`return !state.hwc || state.hwc->hwcCompositionType == Composition::CLIENT;`。即无 HWC 状态、或最终类型等于 CLIENT。这个 `hwcCompositionType` 由 `writeCompositionTypeToHWC:664` 写期望值、由 `applyDeviceCompositionTypeChange:781` 写 HAL 回退后的值。上层 `Output::anyLayersRequireClientComposition`（`Output.cpp:1765-1769`）用 `std::any_of` 聚合，`allLayersRequireClientComposition`（`Display.cpp:335-339`）用 `std::all_of`。
**加分项 / 追问**：「usesDeviceComposition 怎么算？」→ `Display.cpp:322`，`!allLayersRequireClientComposition()`，即只要有一层能硬件叠就为真。

### Q9. client target 与 RenderEngine 是什么关系？
**常考厂商**：华为 / 小米 / 大疆
**考点**：GPU 结果落地
**答案**：client target 是 RenderEngine 的输出 buffer。`Output.cpp:1287` 按 `usesClientComposition || flipClientTarget` 决定 `dequeueBuffer`（`:1288`），`composeSurfaces`（`Output.cpp:1299`）用 RenderEngine 画 CLIENT 层；`postFramebuffer`（`:1612`）在 `:1622` `flip()` 后由 `FramebufferSurface.cpp:168` 或 `VirtualDisplaySurface.cpp:267` 调 `HWComposer::setClientTarget`（`HWComposer.cpp:395-405`）→ `HWC2.cpp:460-468`。`:1647-1648` 把 `clientTargetAcquireFence` 并入 releaseFence。
**加分项 / 追问**：「没有 Client 层还要 dequeue 吗？」→ 通常不用，但 `flipClientTarget` 请求为真时 `Output.cpp:1287` 仍会 dequeue。

### Q10. FLIP_CLIENT_TARGET 请求怎么处理，有什么被忽略？
**常考厂商**：OPPO / 车厂
**考点**：displayRequest
**答案**：`Display.cpp:360-365` 的 `applyDisplayRequests` 把 `displayRequests & FLIP_CLIENT_TARGET` 存进 `state.flipClientTarget`（`:362-363`），`Output.cpp:1287` 用它保证即使无 client 合成也 dequeue 一块新 buffer。注释 `Display.cpp:364` 明确 `WriteClientTargetToOutput is currently ignored`，即本基线不处理该请求。
**加分项 / 追问**：「LayerRequest 呢？」→ 由 `Display.cpp:367-380` 的 `applyLayerRequestsToLayers` 逐层调 `OutputLayer::applyDeviceLayerRequest`（`OutputLayer.cpp:789`），如 `clearClientTarget`（`OutputLayer.cpp:786`）。

## 5. 新手阅读指引

### 第 1 阶段：鸟瞰

#### 第 1 步：先认清枚举与本基线差异
- **读什么**：`Composition.aidl` 行 19-89；`IComposerClient.hal` 行 133-165；`OutputLayer.cpp:737-755`；本文 1.1 与 1.5。
- **为什么读**：题目里的 `Refresher`、SF 数 plane 等说法都与本基线不符，不先校正会全盘错。
- **答案要点**：① 7 个值含 `DISPLAY_DECORATION`；② `CLIENT` 不可被 HAL 改；③ 无 `Refresher`；④ SF 侧无 plane 计数。
- **自测**：`SOLID_COLOR` 与 `CURSOR` 各允许被改成哪些类型？

### 第 2 阶段：主链路

#### 第 2 步：跟期望类型从 OutputLayer 到 Writer
- **读什么**：`OutputLayer.cpp` 行 649-673；`HWC2.cpp` 行 809-817；`AidlComposerHal.cpp` 行 707-712；按顺序对照本文 2.3。
- **为什么读**：确认 SF 写的只是期望类型，命令先留在 Writer，真正提交在 04 篇的 execute。
- **答案要点**：① `isClientCompositionForced` 命中就覆写 CLIENT；② 类型未变且未从 skipped 恢复时不重发；③ Composer 层方法名是 `setLayerCompositionType`。
- **自测**：类型没变时还会重发 `setCompositionType` 吗？答案：不会，见 `OutputLayer.cpp:662-663`。

### 第 3 阶段：细节与落地

#### 第 3 步：读回退触发条件与 client target 落地
- **读什么**：`OutputLayer.cpp` 行 295-355、行 545-557、行 764-767；`Display.cpp` 行 383-395；`Output.cpp` 行 1280-1297、行 1612-1649；`FramebufferSurface.cpp` 行 118-168。
- **为什么读**：补齐「哪些条件触发 → GPU 画到哪 → 怎么交给 HWC」。
- **答案要点**：① SF 侧 6 类主动强制加圆角；② plane 与 pixel format 归 HAL；③ dequeueRenderBuffer 只在 usesClientComposition 或 flipClientTarget 时取 buffer；④ flip 后由 DisplaySurface 调 setClientTarget。
- **自测**：没有 Client 层但 FLIP_CLIENT_TARGET 为真时，是否仍 dequeue？答案：是，见 `Output.cpp:1287`。

### 第 4 阶段：动手验证

#### 第 4 步：用 logcat 与 dumpsys 验证回退
- **读什么**：`OutputLayer.cpp:758`、`OutputLayer.cpp:666`、`Output.cpp:1290`；本文 8.2；按顺序在设备上抓日志再看 dumpsys。
- **为什么读**：日志关键字能把源码分支和真机行为对上。
- **答案要点**：① `Invalid device requested composition type change` 对应非法 changed；② `Failed to set composition type` 对应写类型失败；③ `Dequeuing buffer for display` 对应 client target 申请失败。
- **自测**：`Invalid device requested composition type change` 出现说明什么？答案：HAL 回了契约不允许的类型变更。

```bash
adb shell logcat -d | grep -iE "Invalid device requested composition type change|Failed to set composition type|Dequeuing buffer for display"
adb shell dumpsys SurfaceFlinger --displays
```

## 6. 边界说明

### 深入分析（强耦合的 Native/跨进程环节）

- **HAL 内部 plane 分配与格式判定**：`CompositionEngine/src/` 无 plane 计数与 pixel format 白名单（实测 grep），能力判定在厂商 HAL 的 validate 内部，经 `getChangedCompositionTypes` 与 `clientTargetProperty` 表达。本专题只描述 SF 侧调用点与回包消费，**HAL 内部实现需核实**，不猜测。
- **RenderEngine 逐层绘制**：`Output.cpp:1299` 的 `composeSurfaces` 之后如何调 GLES、处理几何与色彩变换，属渲染引擎边界，见 `sf/05_composition`，本文只关心结果是一块 client target。
- **CommandBuffer 提交时机**：`AidlComposerHal.cpp:710` 只写 Writer，`execute()` 见 `hwc/04_validate_present`；本文不重复传输机制。
- **fence 内核语义**：`Output.cpp:1648` 的 `Fence::merge` 背后 sync_file 属内核边界，只描述作用。

### 简要说明（弱相关）

- 虚拟屏输出 buffer 与 sink 流转见 `hwc/06_virtual_display`；VSync 与 `expectedPresentTime` 见 `sf/03_vsync_sync`；BufferQueue 槽位见 `sf/04_buffer_queue`。

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 合成决策与 GPU 回退"]
    SF["SurfaceFlinger 帧循环与 present 行2727"]
    CE["CompositionEngine Output 与 Display"]
    WMS["WMS 窗口属性与 Transaction"]
    IMS["InputManagerService 输入分发"]
    AMS["AMS 与 Activity 显示策略"]
    RE["RenderEngine 与 client target"]
    HAL["Composer HAL AIDL 或 HIDL"]
    SELF -->|由 Output prepareFrame 驱动 行1045| CE
    CE -->|由 SF present 驱动 行115| SF
    SF -->|消费 WMS 提交的层属性| WMS
    SF -->|buildWindowInfos 行3951| IMS
    WMS -->|经 WMS 间接影响| AMS
    SELF -->|CLIENT 层交给 GPU| RE
    SELF -->|setLayerCompositionType 与 changedTypes| HAL
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger | `SurfaceFlinger.cpp:2727` 驱动 `CompositionEngine::present` | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | VSync 调度、帧循环、Display 事务 |
| WindowManagerService | Transaction 设置 secure、圆角、transform、dataspace 等层属性 | `frameworks/native/libs/gui/SurfaceComposerClient.cpp:1278`、`:1979` | 决定层属性，间接决定 GPU 回退 |
| InputManagerService | `SurfaceFlinger.cpp:3951-3974` `buildWindowInfos` 按 layerStack 归并窗口信息 | `SurfaceFlinger.cpp:3956`、`DisplayDevice.h:117` | 输入目标 display 判定 |
| AMS 与 ATMS | 不直接调用 HWC；经 Activity 显示策略与 WMS 多屏决策间接影响层列表，Java 侧调用点**需核实** | 方法级描述，见 7.3 | 组件生命周期与 Activity 落到哪块屏 |
| Composer HAL | `AidlComposerHal.cpp:710` 写类型命令；validate 回 changedTypes | `AidlComposerHal.cpp`、`HidlComposerHal.cpp` | 硬件能力判定、回退请求、clientTargetProperty |

### 7.3 逐模块业务说明

**SurfaceFlinger（宿主）**：`SurfaceFlinger.cpp:2727` 把 `refreshArgs` 交给 CompositionEngine，`CompositionEngine.cpp:104` 与 `:115` 两轮循环分别 prepare 与 present。业务边界：SF 管「何时合成哪些 output」，不感知某个层的 `Composition` 值。

**CompositionEngine（决策编排）**：`Output.cpp:793-860` 逐层写状态、`:1045-1064` 触发策略与回填、`:311-323` 反算 uses 标志、`:1287` 与 `:1299` 决定 GPU 工作。业务边界：它编排「写期望 → 收 changed → 应用」，不判定硬件能否叠。

**WMS（层属性源头）**：`SurfaceComposerClient.cpp:1278` 等 Transaction 设置 secure 标记、圆角、变换与 layerStack，这些正是 `OutputLayer.cpp:309-351` 的回退输入。业务边界：WMS 不读 `Composition` 枚举，也不感知 GPU 回退。

**IMS（输入侧消费者）**：`SurfaceFlinger.cpp:3951-3974` 以 `getLayerStack()`（`:3956`）为键归并 `DisplayDevice::InputInfo`，`:3964-3973` 处理镜像多屏 `receivesInput`。业务边界：与合成类型无关，共用同一份 display 状态。

**AMS 与 ATMS（间接）**：本基线 HWC/SF 源码中无 AMS 直接调用点；AMS 决定 Activity 与任务栈，落到哪块屏由 WMS 多屏策略表达再经 Transaction 变成层列表与属性。**Java 侧具体调用链需核实**，不编造行号。

## 8. 教学专家补充（核心要点）

### 8.1 易错点

1. **「本基线有 `Refresher` 类型」——错**：`Composition.aidl:24-89` 是 7 值枚举，第 6 个是 `DISPLAY_DECORATION`（`:88`）。
2. **「SF 按 plane 数决定 GPU 回退」——错**：`CompositionEngine/src/` 无 plane 计数，plane 超限由 HAL 经 changedTypes 回退。
3. **「SF 判 pixel format 是否支持」——错**：SF 侧只有 `isDataspaceSupported`（`OutputLayer.cpp:351`、`DisplayColorProfile.cpp:379`），pixel format 由 `Display.cpp:383-395` 按 HAL 建议设置。
4. **「`CLIENT` 也能被 HAL 改成 DEVICE」——错**：`Composition.aidl:30-31` 明确禁止。
5. **「虚拟屏输出与物理屏 client target 完全同路」——错**：物理屏走 `FramebufferSurface.cpp:168`，虚拟屏还要 `VirtualDisplaySurface.cpp:258` 设置 output buffer；详见 `hwc/06_virtual_display`。

### 8.2 调试入口

```bash
adb shell logcat -d | grep -iE "Invalid device requested composition type change|Failed to set composition type|Dequeuing buffer for display"
adb shell dumpsys SurfaceFlinger --displays
```

### 8.3 版本差异（本基线现状）

- **枚举第 6 值改名**：composer3 AIDL 用 `DISPLAY_DECORATION`（`Composition.aidl:88`）取代旧资料中的 `Refresher`；`getDisplayDecorationSupport`（`HWC2.cpp:629-634`）是配套能力查询。

### 8.4 面试陷阱与衔接

- 问「GPU 回退触发条件」→ 先分「SF 侧 6 类显式」与「HAL 侧经 changedTypes」，并明确 plane 数与 pixel format 不在 SF 侧。
- 问「presentFence 与 releaseFences 区别」→ 回到 `hwc/04_validate_present`，前者整帧后者逐层，别把 clientTargetAcquireFence 混成 releaseFences。


---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「谁画这一层」的决策链从「背枚举值」练成「讲得出责任边界」：先用 ZPD 定位对 Composition 类型、SF 侧强制回退与 HAL changed 回退的掌握程度，再走费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到新场景。每处卡壳都回到本文行号补源码证据。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道一帧由多层叠加，知道 GPU 与显示硬件都能完成叠加 | 能说出「交给 GPU 合成和交给硬件叠加各是什么意思」 | 答不出回看 1.1 |
| 最近发展区（借力可学会） | Composition 七个类型与变更许可、SF 只写期望类型、HAL 在 validate 判定能力、六类 SF 侧强制 Client 条件、`applyChangedTypesToLayers` 合法性校验、client target 落地与 fence 合并 | 借助 2.1-2.6 的代码锚点，能复述「写期望 → HAL 回 changed → 合法性校验 → 改写层状态 → GPU 画 client target → setClientTarget」 | 先看 2.1/2.3/2.4 → 合上文档口述 → 只在不顺处回看对应行号 |
| 超出当前区（暂不要求） | HAL 内部 plane 分配算法、pixel format 能力判定、RenderEngine 逐层绘制细节 | 知道属于厂商 HAL 与 RenderEngine 边界即可 | 读第 6 章边界说明，不猜测服务端内部 |

**先行组织者（读前 30 秒）**：把合成决策想成「餐厅分菜」——SF 先按菜品特点写一份「建议这道菜给硬件窗口做还是给中央厨房做」的单子；硬件窗口（HAL）验菜时说哪些做不了，便把那些改回中央厨房（GPU）做；有几种情况 SF 自己就知道硬件肯定做不了（安全层、非法旋转、色彩空间不支持、圆角、变换不支持），于是直接写中央厨房，免得白送一趟。

**本专题 3 个代码锚点（记住这 3 处，回退主线就散不了）**：
1. `OutputLayer.cpp:649-673` 的 `writeCompositionTypeToHWC`：`行 656` 强制覆写 `CLIENT`，`行 666` 调 `setCompositionType`。
2. `Display.cpp:341-358` 的 `applyChangedTypesToLayers` 与 `OutputLayer.cpp:769-782` 的 `applyDeviceCompositionTypeChange`：changed 落地与 `detectDisallowedCompositionTypeChange` 校验。
3. `Output.cpp:1287` 与 `:1299`：只在 `usesClientComposition || flipClientTarget` 时 dequeue，RenderEngine 在 `composeSurfaces` 画 client target。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 overlay、plane、client target 这些词，讲清「每层画面到底由谁画，画不了怎么办」。

**我的 30 秒人话版**：
> 一帧里有好多层画面，有的可以由显示硬件直接叠出来，有的必须由 GPU 先合成一张大图再交给硬件显示。SF 先给每层写一个「打算让谁画」的建议值，但并不自己判断硬件行不行。等硬件服务检查时说「这几层我叠不了，你改成 GPU 画」，SF 会先核对这个改动是否合乎规矩，再把层状态改成 GPU 画。然后 GPU 把需要它画的层合成到一张大图里，SF 把这张大图交给硬件服务，最后一起显示。另外有些情况 SF 一开始就知道硬件肯定不行——比如安全内容放到不安全屏幕、旋转角度非法、色彩空间不支持、有圆角装饰——就不送检查，直接让 GPU 画。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么 SF 不能直接把所有层都交给 GPU | `Output.cpp:1287` 只在需要时才 dequeue client target，`Composition.aidl:26-33` 说明硬件叠合可省 GPU 全屏读写 | 硬件能叠的层交 GPU 会多一次全屏合成与带宽消耗 |
| 硬件乱改类型怎么办 | `OutputLayer.cpp:737-762` 的 `detectDisallowedCompositionTypeChange`，`行 758` 打 `ALOGE` | SF 会按契约校验 changed 合法性，`DEVICE/SOLID_COLOR` 只允许改 `CLIENT` |
| 为什么 SF 侧没有 plane 数量代码 | 本文 1.4 与 Q6 实测 `CompositionEngine/src/` 无 plane 计数，`HWComposer.cpp:479` 收 changedTypes | plane 是否够用属厂商 HAL 能力，SF 只能通过 changed 得知结果 |

**本轮过关标准**：合上文档，能用「建议值 + 硬件退回 + 合法性校验 + GPU 大图 + 主动强制」讲清决策过程，并说出「哪类层 HAL 不允许再改走」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`chooseCompositionStrategy` 名字叫策略，策略到底在 SF 还是在 HAL？
   - **答**：决策在 HAL 的 validate；`chooseCompositionStrategy` 只做 displayId 转换与转发 `getDeviceCompositionChanges`，回包由 `applyCompositionStrategy` 应用并反算两个 uses 标志。
   - **源码证据**：`Display.cpp:264-309` 的 `行 284` 转发、`Display.cpp:311-323` 的 `行 321-322`、`HWComposer.cpp:407`。
2. **追问**：`Composition.aidl` 的七个值里，哪些能被 HAL 改？`CLIENT` 能不能被改走？
   - **答**：`CLIENT` 不可被改（`Composition.aidl:30-31` 明文禁止）；`DEVICE`/`SOLID_COLOR` 只能被改成 `CLIENT`；`CURSOR`/`SIDEBAND`/`DISPLAY_DECORATION` 可改 `DEVICE` 或 `CLIENT`。
   - **源码证据**：`Composition.aidl:24-89`、`OutputLayer.cpp:737-755` 的 switch、`OutputLayer.cpp:778` 的应用前校验。
3. **追问**：本基线到底有没有 `Refresher`？第 6 个类型是什么？
   - **答**：没有 `Refresher`；第七个值是 `DISPLAY_DECORATION`，对应挖孔屏与圆角装饰层，配套能力查询 `getDisplayDecorationSupport`。
   - **源码证据**：`Composition.aidl:88`、`HWC2.cpp:629-634`、8.3 节实测 grep 结论。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「SF 按 plane 数决定 GPU 回退」→ 错。SF 侧无 plane 计数（Q6），plane 超限由 HAL 经 `getChangedCompositionTypes`（`HWComposer.cpp:479`）请求。
- **反例 2**：「SF 判 pixel format 是否支持」→ 错。SF 侧只判 `isDataspaceSupported`（`OutputLayer.cpp:351`、`DisplayColorProfile.cpp:379`），pixel format 由 HAL 的 `clientTargetProperty` 指定（`Display.cpp:383-395`）。
- **反例 3**：「虚拟屏与物理屏 client target 完全同路」→ 错。物理屏走 `FramebufferSurface.cpp:168`，虚拟屏走 `VirtualDisplaySurface.cpp:267` 还要设置 output buffer（8.1 节）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 把 `writeCompositionTypeToHWC` 说成「直接通知 HAL 提交」→ 回看 2.3 与 `AidlComposerHal.cpp:707-712` 的写队列事实。
2. 说不出 SF 侧主动强制的六类条件加圆角 → 回看 2.4 与 Q5。
3. 解释不了 `requiresClientComposition` 的依据 → 回看 2.5 与 `OutputLayer.cpp:727-730`。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清决策与回退，并能把「SF 给建议、HAL 做能力判定、SF 校验并应用」的框架迁移到其它能力协商场景。

**三句话压缩版**：
1. **是什么**：合成决策回答每层由 GPU 还是硬件画，SF 写 `Composition` 期望值，HAL 在 validate 时用 changed 请求把叠不了的层改回 `CLIENT`。
2. **怎么走**：`OutputLayer.cpp:649-673` 写期望（`行 666`）→ `Display.cpp:264` 转发 `getDeviceCompositionChanges` → `HWComposer.cpp:479` 收 changed → `Display.cpp:341-358` 逐个应用并经 `OutputLayer.cpp:778` 校验 → `Output.cpp:1299` GPU 画 client target → `Output.cpp:1622` flip 后 setClientTarget → present。
3. **为什么/边界**：CLIENT 不可被 HAL 改走保证单向回退；SF 侧 6 类条件提前强制避免白送；plane 数与 pixel format 归 HAL；HAL 内部实现属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左侧写 `OutputLayer` 方框，画两个入口箭头：上面「`forceClientComposition` 判定（`行 302` 清零 → `行 309` secure/ROT_INVALID、`行 351` dataspace/前端强制、`行 552` colorTransform UNSUPPORTED、`行 765` 圆角）」，下面「默认期望值」；两条汇入 `writeCompositionTypeToHWC`（标 `行 656` 覆写 CLIENT、`行 666` setCompositionType、`AidlComposerHal.cpp:710` 写队列）→ 箭头到 `HAL validate` → 回箭头 `changedTypes`（`HWComposer.cpp:479`）→ 校验框 `detectDisallowedCompositionTypeChange 行 778` → 改写 `hwcCompositionType 行 781` → 右侧 `requiresClientComposition 行 729` → GPU `composeSurfaces 行 1299` → `dequeueRenderBuffer 行 1287` 判断 → `postFramebuffer 行 1622` → `present`。

**迁移题（换场景仍用同一框架）**：
- 问题：把「SF 提议 → HAL 拒绝并给原因 → SF 校验后接受」的框架迁移到「某层色彩变换不被支持」这一场景，走的是哪条路径？
- 参考思路：这是 SF 侧主动强制路径——`setColorTransform` 返回 `UNSUPPORTED` 时 `OutputLayer.cpp:552` 置 `forceClientComposition = true`，随后 `writeCompositionTypeToHWC` 的 `行 654` 覆写为 `CLIENT`，不依赖 HAL changed；但最终仍要由 HAL 校验变化合法性（`行 778`）。
- **参考思路的正确性提示**：该路径依据本文 2.4 实测，若 HAL 同时返回 changed，合法性校验同样生效。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「SF 主动强制」与「HAL changed 回退」两条路径，并标出 `行 656`、`行 479`、`行 781`。
2. 解释为什么 CLIENT 层不能被 HAL 改走，并说出 changed 合法性校验允许哪些变更。
3. 给定「某层始终被 GPU 合成导致功耗高」，从 SF 主动强制条件、dataspace/colorTransform 日志、HAL changed 三方面给出排查顺序。

**回到原文补课路径**：
- 枚举与许可：回看 2.1 与 1.1、1.5。
- 策略转发与期望写入：回看 2.2、2.3。
- 回退触发与 changed 落地：回看 2.4、2.5、2.6。
- 面试巩固：回看第 4 章 Q1-Q10 与第 8 章易错点；上下游读 `hwc/04_validate_present`、`hwc/06_virtual_display`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
