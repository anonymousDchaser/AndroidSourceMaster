# validate 与 present 合成流程（功能 04）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `awk` 取得。
> 源码基线为 Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。代码片段首行注释用「相对 AOSP 根路径 + 行号区间」，完整绝对路径示例：`源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`。
> 核心文件：`DisplayHardware/HWComposer.cpp`、`HWComposer.h`、`HWC2.cpp`、`HWC2.h`、`AidlComposerHal.cpp`、`HidlComposerHal.cpp`、`Hal.h`；合成主链 `CompositionEngine/src/Output.cpp`、`CompositionEngine/src/Display.cpp`、`CompositionEngine/src/CompositionEngine.cpp`、`SurfaceFlinger.cpp`；契约 `hardware/interfaces/graphics/composer/2.1/IComposerClient.hal`。
> 一句话摘要：`HWC2::Display` 用 `validate`、`acceptChanges`、`present` 把「协商 → 接受变更并重新验证 → 上屏」三段式落到 `Hwc2::Composer`；本基线 SF 侧入口已迁移为 `getDeviceCompositionChanges` 与 `presentAndGetReleaseFences`，一帧内命令缓冲在 validate 时刷出一次、present 时再刷一次，快路径用 `presentOrValidate` 合并并靠显式 `executeCommands` 补刷。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

一帧画面不是「SF 把层列表丢给 HWC 就直接显示」，而是 **HWC2 契约规定的三段握手**：**validate** 让 HAL 检查层能否硬件叠，叠不了就返回 `HAS_CHANGES` 并列出要改回 `CLIENT` 的层；**acceptChanges / acceptDisplayChanges** 让 SF 读取并应用变更、GPU 重画 client target，再让 HAL 基于新方案**重新验证一次**（`IComposerClient.hal:850-855` 明说等价于「取 changed types → 设回层 → 再调一次 validateDisplay」，即「二次 validate」出处）；**present** 验证通过后上屏，返回 presentFence 与逐层 releaseFence。

| 层次 | 代表方法 | 定义位置 |
|---|---|---|
| HAL 契约 | `VALIDATE_DISPLAY`、`ACCEPT_DISPLAY_CHANGES`、`PRESENT_DISPLAY` | `IComposerClient.hal:836`、`:846`、`:862` |
| HWC2 便捷类 | `Display::validate`、`acceptChanges`、`present` | `HWC2.cpp:539`、`:121`、`:414` |
| Composer 纯虚接口 | `validateDisplay`、`acceptDisplayChanges`、`presentDisplay` | `ComposerHal.h:170`、`:122`、`:149` |
| SF 侧 HWComposer | `getDeviceCompositionChanges`、`presentAndGetReleaseFences` | `HWComposer.cpp:407`、`:516` |

**命名警示**：题目常说的 `HWComposer::validateDisplay` 在本基线**不存在**（实测 `grep -n 'validateDisplay' HWComposer.cpp` 只命中 `:454` 与 `:457` 的 `presentOrValidate` 相关行）。SF 侧真正入口是 `getDeviceCompositionChanges`（`HWComposer.cpp:407`）；`acceptDisplayChanges` 是 Composer 层名字，`HWC2::Display` 层叫 `acceptChanges`（`HWC2.cpp:121`）。

### 1.2 为什么（Why）——6 个设计要点

1. **硬件能力只能问出来**：SF 不知道厂商 HAL 有几个 plane、支持什么格式，唯一询问点 `HWComposer.cpp:470`，结果经 `:479` `getChangedCompositionTypes` 回收。
2. **协商与提交分离省一次 GPU 全屏重画**：只有被改回 `CLIENT` 的层才需 GPU；`HWComposer.cpp:491-493` 把 `DeviceRequestedChanges` 交给 `Display.cpp:311` 的 `applyCompositionStrategy` 才决定 `usesClientComposition`。
3. **命令攒批减少跨进程往返**：`AidlComposerHal.cpp:614-620` 把 validate 追加到 Writer 后一次 `execute()` 刷出，之前所有 `setLayerXxx` 都只写队列（`:710`）。
4. **changed 必须被 accept 才能 present**：`IComposerClient.hal:857-859` 规定 accept 之后「必须可以 present」；`HWComposer.cpp:494` 与 `:543` 严格分处两函数。
5. **fence 保证零拷贝正确**：`HWC2.cpp:423` 包出 presentFence，`:398` 逐层建 releaseFence；`Output.cpp:1646-1649` 在 client 合成时合并 `clientTargetAcquireFence`。
6. **快路径跳过 validate**：`HWComposer.cpp:427-448` 的 `canSkipValidate` 在「无 client 合成且不会过早呈现」时用 `presentOrValidate` 一次完成；命中时 `:464` 置 `validateWasSkipped`，`presentAndGetReleaseFences` 改走 `:526-531` 补刷分支。

### 1.3 怎么做（How）

一句话：**`SurfaceFlinger.cpp:2727` 调 `CompositionEngine::present` → `Output::present`（`Output.cpp:464`）先 `writeCompositionState` 写队列、再 `prepareFrame` → `Display::chooseCompositionStrategy`（`Display.cpp:264`）转发 `getDeviceCompositionChanges`（`HWComposer.cpp:407`）→ validate 或 presentOrValidate 带出 changed 并 `acceptChanges` → SF 应用变更、必要时 GPU 渲染 client target → `postFramebuffer`（`Output.cpp:1612`）经 `Display::presentAndGetFrameFences`（`Display.cpp:398`）调 `presentAndGetReleaseFences` 完成 present 与 fence 回收**。详见第 2、3、7 章。

### 1.4 三段式总图

```mermaid
graph TD
    SF["SurfaceFlinger 与 CompositionEngine present 行2727"]
    WRITE["writeCompositionState 写层属性到 Writer 队列 行793"]
    V["validate 或 presentOrValidate 行470 与 行454"]
    CH["getChangedCompositionTypes 行479"]
    ACC["acceptChanges 行494 内含二次验证"]
    GPU["applyCompositionStrategy 与 GPU 渲染 client target"]
    P["present 行543 与 presentAndGetReleaseFences 行516"]
    F["presentFence 与 releaseFences 行423 与 行398"]
    SF --> WRITE --> V --> CH --> ACC --> GPU --> P --> F
```

**评述**：`WRITE → V` 之间**没有**单独跨进程调用——`AidlComposerHal.cpp:617` 把 validate 追加到同一 Writer，`:620` 的 `execute()` 才把两者一起送出；这是理解 04 的第一关键点。

### 1.5 命名校正（本基线实测）

| 常见说法 | 本基线实测对象 | 位置 |
|---|---|---|
| `HWComposer::validateDisplay` | **不存在**；实际为 `getDeviceCompositionChanges` | `HWComposer.cpp:407`、`HWComposer.h:142` |
| `HWC2::Display::acceptDisplayChanges` | 实际叫 `Display::acceptChanges` | `HWC2.cpp:121`、`ComposerHal.h:122` |
| SF 的 `doComposition` 调用链 | **已迁移**到 `CompositionEngine::present` 与 `Output::present` | `SurfaceFlinger.cpp:2727`、`CompositionEngine.cpp:91` |
| `CommandBuffer` 类 | 本基线无同名类；实际是 Writer 的待执行命令队列 | `AidlComposerHal.cpp:764`、`HidlComposerHal.h:347` |
| 二次 validate 由 SF 再调一次 | 由 `acceptDisplayChanges` 在 HAL 内部重新验证 | `IComposerClient.hal:850-855`、`HWComposer.cpp:494` |

> 无法确认的 HAL 内部实现一律标注「需核实」，不编造。

---

## 2. 核心代码剖析

### 2.1 知识点一：SF 侧入口 getDeviceCompositionChanges 与 skipValidate 判定

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 407-448 已实测
status_t HWComposer::getDeviceCompositionChanges(                                  // 行 407
        HalDisplayId displayId, bool frameUsesClientComposition,
        std::chrono::steady_clock::time_point earliestPresentTime,
        const std::shared_ptr<FenceTime>& previousPresentFence, nsecs_t expectedPresentTime,
        std::optional<android::HWComposer::DeviceRequestedChanges>* outChanges) {
    ATRACE_CALL();
    RETURN_IF_INVALID_DISPLAY(displayId, BAD_INDEX);
    auto& displayData = mDisplayData[displayId];                                   // 行 416
    auto& hwcDisplay = displayData.hwcDisplay;
    if (!hwcDisplay->isConnected()) {
        return NO_ERROR;
    }
    uint32_t numTypes = 0;                                                         // 行 422
    uint32_t numRequests = 0;
    // 1. no early present  2. no client composition
    const bool canSkipValidate = [&] {                                             // 行 432
        if (frameUsesClientComposition) {
            return false;                                                          // 行 435
        }
        if (mComposer->isSupported(Hwc2::Composer::OptionalFeature::ExpectedPresentTime)) {
            return true;                                                           // 行 441
        }
        return std::chrono::steady_clock::now() >= earliestPresentTime ||         // 行 446
                previousPresentFence->getSignalTime() == Fence::SIGNAL_TIME_PENDING;
    }();
```

**讲解**：函数名就是答案——它拿的不是「validate 结果」而是「设备请求了哪些变更」。`行 432-448` 的 lambda 给出 skipValidate 两前提：**有 client 合成时一定不能跳**（`:435`，client target 还没渲染），其余只要 HAL 支持 `ExpectedPresentTime`（`:440-441`）或已过最早呈现时刻（`:446-447`）就能跳。前一步是 `Display::chooseCompositionStrategy`（`Display.cpp:264-309`），后一步是 `:450` 置 `validateWasSkipped = false` 进快/慢分支。`Display.cpp:282-289` 的 `MTK_VDS_EXPECTED_PRESENT_TIME` 只给虚拟屏换 `expectedPresentTimeForVds`，不改判定。

```mermaid
flowchart TD
    IN["getDeviceCompositionChanges 行407"]
    C1["frameUsesClientComposition 行434"]
    NO["走慢路径 validate 行470"]
    C2["支持 ExpectedPresentTime 行440"]
    C3["已过 earliestPresentTime 行446"]
    YES["走快路径 presentOrValidate 行454"]
    IN --> C1
    C1 -->|是| NO
    C1 -->|否| C2
    C2 -->|是| YES
    C2 -->|否| C3
    C3 -->|是| YES
    C3 -->|否| NO
```

### 2.2 知识点二：HWC2::Display 四个便捷方法

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 121-125、414-425、539-552 已实测
Error Display::acceptChanges()                                                     // 行 121
{
    auto intError = mComposer.acceptDisplayChanges(mId);                          // 行 123
    return static_cast<Error>(intError);
}
Error Display::present(sp<Fence>* outPresentFence)                                // 行 414
{
    int32_t presentFenceFd = -1;
    auto intError = mComposer.presentDisplay(mId, &presentFenceFd);              // 行 417
    auto error = static_cast<Error>(intError);
    if (error != Error::NONE) {
        return error;
    }
    *outPresentFence = new Fence(presentFenceFd);                                // 行 423
    return Error::NONE;
}
Error Display::validate(nsecs_t expectedPresentTime, uint32_t* outNumTypes,      // 行 539
                        uint32_t* outNumRequests) {
    uint32_t numTypes = 0;
    uint32_t numRequests = 0;
    auto intError = mComposer.validateDisplay(mId, expectedPresentTime, &numTypes, &numRequests); // 行 543
    auto error = static_cast<Error>(intError);
    if (error != Error::NONE && !hasChangesError(error)) {                        // 行 545
        return error;
    }
    *outNumTypes = numTypes;
    *outNumRequests = numRequests;
    return error;
}
```

**讲解**：三个方法都是转调 `mComposer` 的薄包装，语义各异。`行 543` 的 validate 只带回 `numTypes` 与 `numRequests`，内容要另取；`行 545` 用 `hasChangesError`（`Hal.h:75-77`，判 `ERROR_HAS_CHANGES`）**把 changed 视为成功**，这是三段式能继续的前提。`行 417` 拿回 fd、`行 423` 包成 `Fence`；`行 121-124` 的 acceptChanges 只有一行转调。第四个 `presentOrValidate`（`HWC2.cpp:554-576`）用 `state` 区分结果：`:567` 的 `state == 1` 表示 present 直接成功只取 fence，`:571` 的 `state == 0` 表示 present 没成但 validate 已跑、只取数量并回落慢路径。纯虚声明在 `HWC2.h:101`、`:134`、`:146`、`:148`。

| 方法 | Composer 层对应 | 出参 | changed 算成功 | 行号 |
|---|---|---|---|---|
| `validate` | `validateDisplay` | numTypes 与 numRequests | 是，`hasChangesError` 放行 | `HWC2.cpp:539-552` |
| `acceptChanges` | `acceptDisplayChanges` | 无 | 不适用 | `HWC2.cpp:121-125` |
| `present` | `presentDisplay` | presentFence | 否 | `HWC2.cpp:414-425` |
| `presentOrValidate` | `presentOrValidateDisplay` | state 加 fence 或 num | 是 | `HWC2.cpp:554-576` |

### 2.3 知识点三：CommandBuffer 在 validate 前后如何 flush

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/AidlComposerHal.cpp 行 344-347、518-530、614-628 已实测
Error AidlComposer::acceptDisplayChanges(Display display) {                       // 行 344
    mWriter.acceptDisplayChanges(translate<int64_t>(display));                    // 行 345
    return Error::NONE;                                                           // 只写队列，不 execute
}
Error AidlComposer::presentDisplay(Display display, int* outPresentFence) {       // 行 518
    ATRACE_NAME("HwcPresentDisplay");
    mWriter.presentDisplay(translate<int64_t>(display));                          // 行 520
    Error error = execute();                                                      // 行 522 刷出
    if (error != Error::NONE) {
        return error;
    }
    auto fence = mReader.takePresentFence(translate<int64_t>(display));           // 行 527
    *outPresentFence = fence.get();
}
Error AidlComposer::validateDisplay(Display display, nsecs_t expectedPresentTime, // 行 614
                                    uint32_t* outNumTypes, uint32_t* outNumRequests) {
    ATRACE_NAME("HwcValidateDisplay");
    mWriter.validateDisplay(translate<int64_t>(display),                          // 行 617 追加到同一队列
                            ClockMonotonicTimestamp{expectedPresentTime});
    Error error = execute();                                                      // 行 620 一次性刷出
    if (error != Error::NONE) {
        return error;
    }
    mReader.hasChanges(translate<int64_t>(display), outNumTypes, outNumRequests); // 行 625 取回数量
    return Error::NONE;
}
```

**讲解**：这是 04 最易问错的一段。`行 617` 把 validate **追加**到 Writer，此前 `Output::writeCompositionState`（`Output.cpp:793-860`）产生的 `setLayerBuffer`、`setLayerCompositionType` 等（`AidlComposerHal.cpp:683`、`:710`）都还在同一队列；`行 620` 的 `execute()`（`:763`）才把「全部层属性 + validate」一次送给 HAL，**validate 之前根本没有单独 flush**。`行 625` 用 `mReader.hasChanges` 取数量。`行 345` 的 acceptDisplayChanges 是例外——**只写队列不 execute**，要等 `行 520-522` 的 presentDisplay 把「accept + present」再刷一次。HIDL 轨对称：`HidlComposerHal.cpp:330-332` 写 accept、`:549-554` present 时 execute、`:634-640` validate 时 execute。

```mermaid
sequenceDiagram
    participant O as Output
    participant W as ComposerClientWriter 命令队列
    participant C as Hwc2 Composer
    participant HAL as Composer HAL
    participant R as ComposerClientReader 回包
    O->>W: setLayerBuffer 与 setLayerCompositionType 行683 与 行710
    O->>C: validateDisplay 行614
    C->>W: 追加 validateDisplay 行617 并 execute 行620
    W->>HAL: 一次送出层属性与 validate
    HAL-->>R: changedCompositionTypes 与 displayRequest
    R-->>C: hasChanges 取 numTypes 与 numRequests 行625
    O->>C: acceptDisplayChanges 行344
    C->>W: 只写队列 行345 不送出
    O->>C: presentDisplay 行518
    C->>W: 追加 presentDisplay 行520 并 execute 行522
    W->>HAL: 一次送出 accept 与 present
    HAL-->>R: presentFence 与 releaseFences
```

**评述**：一帧典型**两次 execute**——validate 一次、present 一次。`HWComposer.cpp:526-529` 的 `mComposer->executeCommands()` 是第三种情况：skipValidate 快路径里 `presentOrValidate` 已把 present 做完，后面不再有 presentDisplay 带出队列，必须显式补刷一次，否则 accept 与残留属性命令滞留到下一帧。

### 2.4 知识点四：changed / client target / release fences 三类语义

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 477-495 已实测
    android::HWComposer::DeviceRequestedChanges::ChangedTypes changedTypes;
    changedTypes.reserve(numTypes);
    error = hwcDisplay->getChangedCompositionTypes(&changedTypes);                // 行 479
    RETURN_IF_HWC_ERROR_FOR("getChangedCompositionTypes", error, displayId, BAD_INDEX);
    auto displayRequests = static_cast<hal::DisplayRequest>(0);
    android::HWComposer::DeviceRequestedChanges::LayerRequests layerRequests;
    layerRequests.reserve(numRequests);
    error = hwcDisplay->getRequests(&displayRequests, &layerRequests);            // 行 485
    RETURN_IF_HWC_ERROR_FOR("getRequests", error, displayId, BAD_INDEX);
    DeviceRequestedChanges::ClientTargetProperty clientTargetProperty;
    error = hwcDisplay->getClientTargetProperty(&clientTargetProperty);           // 行 489
    outChanges->emplace(DeviceRequestedChanges{std::move(changedTypes), std::move(displayRequests),
                                               std::move(layerRequests),
                                               std::move(clientTargetProperty)}); // 行 491-493
    error = hwcDisplay->acceptChanges();                                          // 行 494
    RETURN_IF_HWC_ERROR_FOR("acceptChanges", error, displayId, BAD_INDEX);
    return NO_ERROR;
```

**讲解**：`行 479` 的 `getChangedCompositionTypes`（实现 `HWC2.cpp:161-189`，`:176` 用 `getLayerById` 把 layerId 换成 `HWC2::Layer*`、`:181` emplace、`:183-185` 找不到就打 `ALOGE` 跳过）是排障最常看的日志。`行 485` 的 `getRequests`（`HWC2.cpp:253-282`）取 `DisplayRequest` 与逐层 `LayerRequest`。`行 489` 的 `getClientTargetProperty`（`HWC2.cpp:622-627`）取 HAL 建议的 dataspace 与 pixelFormat，由 `Display.cpp:383-395` 写回 RenderSurface。四样打包进 `outChanges`（`:491-493`，结构 `HWComposer.h:78-91`），`:494` 立即 accept 完成闭环。

| 回包项 | 取出方法 | 结构字段 | 消费方 |
|---|---|---|---|
| changedTypes | `HWC2.cpp:161-189` | `HWComposer.h:87` | `Display.cpp:341-358` |
| displayRequests | `HWC2.cpp:253-282` | `HWComposer.h:88` | `Display.cpp:360-365` |
| layerRequests | 同上 | `HWComposer.h:89` | `Display.cpp:367-380` |
| clientTargetProperty | `HWC2.cpp:622-627` | `HWComposer.h:90` | `Display.cpp:383-395` |
| presentFence | `HWC2.cpp:414-425` | `HWComposer.h:470` | `HWComposer.cpp:500-503` |
| releaseFences | `HWC2.cpp:383-412` | `HWComposer.h:471` | `HWComposer.cpp:505-514` |

**fence 语义**：presentFence 表示「这一帧已上屏、上一帧 buffer 可释放」，由 `HWC2.cpp:423` 包装；releaseFences 是**逐层**的「我已不再读这个 buffer」，实现 `HWC2.cpp:383-412`（`:398` 逐个 `new Fence`，`:401-406` 遇无效 layer 会 close 剩余 fd 防泄漏）。`Output::postFramebuffer`（`Output.cpp:1628-1649`）若本帧有 client 合成，还要 `Fence::merge` 合并 `clientTargetAcquireFence`（`:1646-1648`），因为 GPU 读过而 HWC 没读的 buffer 不会自带 HWC release fence。

**评述**：`IComposerClient.hal:857-859` 明确「validate 返回 0 changes 时 accept 也须成功但无其它效果」，所以「无 changed」分支仍要走一次 accept，SF 侧不做条件跳过。

### 2.5 知识点五：为什么需要二次 validate

```cpp
// hardware/interfaces/graphics/composer/2.1/IComposerClient.hal 行 836-874 已实测
      * VALIDATE_DISPLAY has this pseudo prototype                                // 行 836
      *   validateDisplay();
      * Instructs the device to inspect all of the layer state and determine if  // 行 840
      * there are any composition type changes necessary before presenting the
      * display. Permitted changes are described in the definition of
      * Composition above.
      * ACCEPT_DISPLAY_CHANGES has this pseudo prototype                         // 行 846
      *   acceptDisplayChanges();
      * Accepts the changes required by the device from the previous             // 行 850
      * validateDisplay call (which may be queried using
      * getChangedCompositionTypes) and revalidates the display. This function  // 行 852
      * is equivalent to requesting the changed types from
      * getChangedCompositionTypes, setting those types on the corresponding
      * layers, and then calling validateDisplay again.                          // 行 855
      * After this call it must be valid to present this display. Calling this  // 行 857
      * after validateDisplay returns 0 changes must succeed with NONE, but
      * must have no other effect.
      * PRESENT_DISPLAY has this pseudo prototype                                // 行 862
      *   presentDisplay();
      * Prior to calling this function, the display must be successfully        // 行 869
      * validated with validateDisplay.
```

**讲解**：这是「二次 validate」最权威的出处，不是推断。`行 840-843`：第一次 validate 只「检查层状态、决定是否需要改 compositionType」，**不保证结果可 present**。`行 850-855`：一旦 HAL 请求 changed types，SF 必须把 CLIENT 层交给 GPU 重画 client target，然后 `acceptDisplayChanges`——契约原文说它「revalidates the display」，等价于「取 changed types → 设回层 → **再调一次 validateDisplay**」。`行 857` 规定 accept 之后必须可 present，`行 869` 反过来要求 present 前必须成功验证。落到本基线：SF 侧**只显式调一次** `hwcDisplay->validate`（`HWComposer.cpp:470`），第二次验证藏在 `行 494` 的 `acceptChanges()` 里由 HAL 完成（`HWC2.cpp:123` 转 `Composer::acceptDisplayChanges`）。`Hal.h:75-77` 的 `hasChangesError` 让第一次的 `HAS_CHANGES` 不算失败，流程才能走到 accept。**常见误解**是「SF 会在代码里再写一遍 validateDisplay」——实测没有。`IComposerClient.hal:903-913` 还有豁免：只改 `setLayerBuffer` 且 buffer 属性没变可不重新 validate，正是 `:427-448` 快路径的契约依据。

```mermaid
flowchart TD
    V1["第一次 validate 行470"]
    HAS["hasChangesError 放行 行473 与 Hal h 行75"]
    READ["读取 changedTypes 行479"]
    APPLY["applyChangedTypesToLayers 与 GPU 渲染 client target"]
    ACC["acceptChanges 行494"]
    V2["HAL 内部重新验证 IComposerClient hal 行852"]
    OK["契约保证可 present 行857"]
    P["present 行543"]
    V1 --> HAS --> READ --> APPLY --> ACC --> V2 --> OK --> P
```

### 2.6 知识点六：与 SF 合成主链对齐（本基线已无 doComposition）

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 2727 已实测
    const auto presentTime = systemTime();
    mCompositionEngine->present(refreshArgs);                                     // 行 2727

// frameworks/native/services/surfaceflinger/CompositionEngine/src/CompositionEngine.cpp 行 91-117 已实测
void CompositionEngine::present(CompositionRefreshArgs& args) {                   // 行 91
    preComposition(args);
    {
        LayerFESet latchedLayers;
        for (const auto& output : args.outputs) {
            output->prepare(args, latchedLayers);                                 // 行 104
        }
    }
    updateLayerStateFromFE(args);
    for (const auto& output : args.outputs) {
        output->present(args);                                                    // 行 115
    }
}

// frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp 行 476-495 已实测
    planComposition();                                                            // 行 478
    writeCompositionState(refreshArgs);                                           // 行 479
    setColorTransform(refreshArgs);
    beginFrame();
    if (canPredictCompositionStrategy(refreshArgs)) {
        result = prepareFrameAsync(refreshArgs);                                  // 行 487
    } else {
        prepareFrame();                                                           // 行 489
    }
    finishFrame(refreshArgs, std::move(result));                                  // 行 493
    postFramebuffer();                                                            // 行 494
```

**讲解**：本基线 `SurfaceFlinger.cpp` 中**没有** `doComposition` 或 `doDisplayComposition`（实测 `grep -rn` 全目录仅 `MtkCeDebug.cpp:74` 一句调试注释）。旧链已拆成 `行 2727` → `CompositionEngine.cpp:91-117` 两轮 output 循环（`:104` prepare、`:115` present）→ `Output::present`（`Output.cpp:464-496`）。**关键顺序**：`行 479` 的 `writeCompositionState` 在 `行 489` 的 `prepareFrame` **之前**，因为层属性必须先写进 Writer，`prepareFrame`（`Output.cpp:1045-1064`）里 `:1055` 的 `chooseCompositionStrategy` 才能带完整状态去 validate。`行 493` `finishFrame` 完成 GPU 渲染，`行 494` `postFramebuffer`（`Output.cpp:1612`）里 `:1624` 调 `presentAndGetFrameFences`，后者（`Display.cpp:398-425`）在 `:407` 调 `presentAndGetReleaseFences` 完成第三段。`Output.cpp:485-490` 的 `canPredictCompositionStrategy` 命中时走 `:1072` 的 `prepareFrameAsync`，把 `chooseCompositionStrategy` 丢到 `mHwComposerAsyncWorker`（`:1066-1069`）并行、用上一帧 changes 预测渲染，不改三段式语义。

| 旧说法 | 本基线对应步骤 | 行号 |
|---|---|---|
| `doComposition` 入口 | `mCompositionEngine->present` | `SurfaceFlinger.cpp:2727` |
| 先 prepare 各 display | 第一轮 output 循环 | `CompositionEngine.cpp:104` |
| 再逐 display 合成 | 第二轮 output 循环调 `Output::present` | `CompositionEngine.cpp:115` |
| `doDisplayComposition` 写层属性 | `writeCompositionState` | `Output.cpp:479`、`:793-860` |
| `doComposition` 的 validate | `prepareFrame` 内 `chooseCompositionStrategy` | `Output.cpp:1055`、`Display.cpp:264` |
| `postFramebuffer` | `postFramebuffer` 加 `presentAndGetFrameFences` | `Output.cpp:1612`、`Display.cpp:398` |

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 一帧三段式主链路

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant O as Output
    participant D as compositionengine Display
    participant H as HWComposer
    participant C as Hwc2 Composer
    participant HAL as Composer HAL
    SF->>CE: present 行2727
    CE->>O: present 行115
    O->>O: writeCompositionState 行479 写层属性队列
    O->>O: prepareFrame 行489
    O->>D: chooseCompositionStrategy 行1055
    D->>H: getDeviceCompositionChanges 行284
    H->>C: validate 行470
    C->>HAL: execute 送出层属性与 validate 行620
    HAL-->>H: numTypes 与 numRequests
    H->>H: getChangedCompositionTypes 行479
    H->>C: acceptChanges 行494 只写队列
    H-->>D: DeviceRequestedChanges
    D->>O: applyCompositionStrategy 行311
    O->>O: finishFrame 与 GPU 渲染 client target 行493
    O->>O: postFramebuffer 行494
    D->>H: presentAndGetReleaseFences 行407
    H->>C: present 行543
    C->>HAL: execute 送出 accept 与 present 行522
    HAL-->>H: presentFence 与 releaseFences
    H->>H: getReleaseFences 行547
    H-->>O: FrameFences 行424
```

**评述**：`acceptChanges` 写在队列里却横跨了「GPU 渲染」这一大段，直到 `presentDisplay` 的 execute 才真正送出——这是时序图里最反直觉、也是面试高频追问的一点。


---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. HWC2 一帧为什么要 validate、accept、present 三步，不能合成一步？
**常考厂商**：华为 / 小米 / 字节 / OPPO
**考点**：三段式契约
**答案**：`IComposerClient.hal:840-843` 规定 validate 只「检查层状态并决定是否需要改 compositionType」，不保证可 present；`:850-855` 的 accept 会「revalidates the display」，等价于取 changed types 设回层后再调一次 validate；`:857` 规定 accept 之后必须可 present、`:869` 规定 present 前必须成功验证。本基线落点 `HWComposer.cpp:470` validate、`:494` acceptChanges、`:543` present，分处 `getDeviceCompositionChanges` 与 `presentAndGetReleaseFences` 两函数。
**加分项 / 追问**：「SF 真的调了两次 validate 吗？」→ 没有，`HWComposer.cpp` 里 `validate` 只在 `:470` 出现一次，第二次由 HAL 在 `acceptDisplayChanges` 内部完成。

### Q2. 题目说 HWComposer::validateDisplay，本基线有吗？
**常考厂商**：OPPO / 车厂 / 腾讯
**考点**：命名校正
**答案**：**没有**。实测 `grep -n 'validateDisplay' HWComposer.cpp` 只命中 `:454` 与 `:457` 的 `presentOrValidate` 相关行；SF 侧真实入口是 `getDeviceCompositionChanges`（`HWComposer.cpp:407`，声明 `HWComposer.h:142` 与 `:330`）。`validateDisplay` 在 Composer 层（`HWC2.cpp:543` 转调）与 AIDL 实现层（`AidlComposerHal.cpp:614`）才存在。
**加分项 / 追问**：「那 doComposition 呢？」→ 也已迁移，`SurfaceFlinger.cpp:2727` 是 `mCompositionEngine->present`，`Output::present` 在 `Output.cpp:464`。

### Q3. CommandBuffer 在 validate 前后各刷几次？
**常考厂商**：字节 / 小米 / 荣耀
**考点**：命令攒批时序
**答案**：validate **之前不刷**。`Output.cpp:479` 把层属性写进 Writer（`AidlComposerHal.cpp:683`、`:710`），`AidlComposer::validateDisplay`（`:614-628`）在 `:617` 追加 validate 命令、`:620` 一次 `execute()` 全送出。随后 `acceptDisplayChanges`（`:344-347`）只写队列不 execute，直到 `presentDisplay`（`:518-522`）第二次 `execute()` 才把 accept 与 present 一起送出。典型一帧两次 execute。
**加分项 / 追问**：「有第三次吗？」→ 有，`HWComposer.cpp:526-529` 在 skipValidate 快路径里显式 `mComposer->executeCommands()` 补刷，因后面不再有 presentDisplay 带出队列。

### Q4. validate 返回 HAS_CHANGES 为什么不算失败？
**常考厂商**：小米 / vivo / 快手
**考点**：错误码语义
**答案**：`Hal.h:75-77` 的 `hasChangesError` 判 `ERROR_HAS_CHANGES`；`HWC2.cpp:545` 与 `:563` 都写 `if (error != Error::NONE && !hasChangesError(error)) return error` 放行，`HWComposer.cpp:473` 同样用 `if (!hasChangesError(error))` 包住错误检查。changed 是**协商信号**而非错误，流程要继续走到 `:479` 取变更、`:494` accept。
**加分项 / 追问**：「哪些命令错误会升级？」→ `AidlComposerHal.cpp:790` 只升级 validate、present、presentOrValidate 三类，其它属性命令只 `ALOGW`。

### Q5. changedTypes 从哪来、怎么变成 C++ 对象？
**常考厂商**：华为 / 大疆 / 车厂
**考点**：回包解析
**答案**：`HWComposer.cpp:479` 调 `HWC2.cpp:161-189` 的 `getChangedCompositionTypes`；`:164-165` 从 `mComposer.getChangedCompositionTypes` 拿 `layerIds` 与 `types` 两数组，`:176` 用 `getLayerById` 把 layerId 换成 `HWC2::Layer*`，`:181` emplace 进 map；找不到时 `:183-185` 打 `ALOGE` 跳过。结构体是 `HWComposer.h:79-81` 的 `DeviceRequestedChanges::ChangedTypes`。
**加分项 / 追问**：「谁消费它？」→ `Display::applyChangedTypesToLayers`（`Display.cpp:341-358`）逐个 layer 调 `applyDeviceCompositionTypeChange`（`OutputLayer.cpp:769`）。

### Q6. client target 是什么，谁负责设置？
**常考厂商**：OPPO / 字节 / 美团
**考点**：GPU 合成结果落地
**答案**：client target 是 GPU 把所有 CLIENT 层合成后的 buffer。`HWComposer.cpp:489` 的 `getClientTargetProperty`（`HWC2.cpp:622-627`）取 HAL 建议的 dataspace 与 pixelFormat，由 `Display.cpp:383-395` 写回 RenderSurface；真正交给 HWC 的是 `HWComposer::setClientTarget`（`HWComposer.cpp:395-405`）→ `HWC2.cpp:460-468` 的 `Display::setClientTarget`（`:465` 转 `mComposer.setClientTarget`）。物理屏由 `FramebufferSurface::nextBuffer`（`FramebufferSurface.cpp:168`）触发，虚拟屏由 `VirtualDisplaySurface::advanceFrame`（`VirtualDisplaySurface.cpp:267`）触发，详见 `hwc/06_virtual_display`。
**加分项 / 追问**：「FLIP_CLIENT_TARGET 请求干什么？」→ `Display.cpp:360-365` 存进 `state.flipClientTarget`，`Output.cpp:1287` 即使无 client 合成也会 `dequeueBuffer` 保证 HWC 有新 buffer。

### Q7. presentFence 与 releaseFences 区别？
**常考厂商**：荣耀 / 车厂 / 腾讯
**考点**：fence 语义
**答案**：`presentFence` 是整帧的，由 `HWC2.cpp:414-425` 的 `present` 从 `presentFenceFd` 包成 `Fence`（`:423`），存 `HWComposer.h:470` 的 `lastPresentFence`，由 `HWComposer.cpp:500-503` `getPresentFence` 读取。`releaseFences` 是逐层的，`HWC2.cpp:383-412` 把 fd 数组按 `getLayerById` 建成 map（`:398`），存 `HWComposer.h:471`，由 `HWComposer.cpp:505-514` `getLayerReleaseFence` 按 layer 查。
**加分项 / 追问**：「client 合成层为什么还要 merge？」→ `Output.cpp:1646-1649`，GPU 读过而 HWC 没读的 buffer 没有 HWC release fence，须合并 `clientTargetAcquireFence` 才能安全释放。

### Q8. presentOrValidate 的 state 两个取值分别代表什么？
**常考厂商**：小米 / vivo / 车厂
**考点**：快路径
**答案**：`HWC2.cpp:554-576`：`state == 1`（`:567`）表示 present 直接成功，只把 `presentFenceFd` 包成 Fence；`state == 0`（`:571`）表示 present 没成但 validate 已跑，只回填 numTypes 与 numRequests。上层 `HWComposer.cpp:459-467` 对 `state == 1` 立即取 releaseFences、置 `validateWasSkipped = true` 并 return；`:468` 注释说明 `state == 0` 落回慢路径共用 `:477-497` 变更处理。
**加分项 / 追问**：「何时能走快路径？」→ `HWComposer.cpp:432-448`，无 client 合成且不会过早呈现。

### Q9. 为什么 acceptDisplayChanges 不立即 execute？
**常考厂商**：字节 / 华为 / OPPO
**考点**：攒批动机
**答案**：`AidlComposerHal.cpp:344-347` 只 `mWriter.acceptDisplayChanges(...)` 就返回 `Error::NONE`，HIDL 侧 `HidlComposerHal.cpp:330-332` 同样只写队列。它后面必然紧跟 `presentDisplay`（`AidlComposerHal.cpp:518-522`）的 `execute()`，两者合并成一次 IPC；单独 execute 会让一帧多一次跨进程调用。
**加分项 / 追问**：「谁保证后面一定有 execute？」→ 正常帧 `presentAndGetReleaseFences` 走 `HWComposer.cpp:543`；skipValidate 快路径由 `:528` 的显式 `executeCommands` 兜底。

### Q10. 一帧里 SF 哪些步骤在 validate 之前、哪些在之后？
**常考厂商**：华为 / 小米 / 车厂
**考点**：主链时序
**答案**：之前：`Output::present`（`Output.cpp:464`）里 `updateColorProfile`、`updateCompositionState`、`planComposition`（`:478`）、`writeCompositionState`（`:479`）、`setColorTransform`、`beginFrame`（`:482`）。之中：`prepareFrame`（`:489` → `:1055` → `Display.cpp:284` → `HWComposer.cpp:470`）。之后：`applyCompositionStrategy`（`Display.cpp:311`）、`finishFrame` 的 GPU 渲染（`Output.cpp:493`）、`postFramebuffer`（`:494` → `Display.cpp:407` → `HWComposer.cpp:543`）。
**加分项 / 追问**：「策略预测会改顺序吗？」→ 不改，`Output.cpp:1072` 的 `prepareFrameAsync` 只是把 `chooseCompositionStrategy` 并行化并用上一帧 changes 预测渲染。

---

## 5. 新手阅读指引

### 第 1 阶段：鸟瞰

#### 第 1 步：先背下三段式的契约原文
- **读什么**：`IComposerClient.hal` 行 828-874；本文 1.4 与 1.5。
- **为什么读**：只有契约层能解释「为什么 accept 内部还要重新验证」，只看 SF 代码会以为漏了一次 validate。
- **答案要点**：① validate 只检查、不保证可 present；② accept 等价于取 changed 设回层再 validate；③ present 前必须成功验证；④ 只改 `setLayerBuffer` 可豁免（`:903-913`）。
- **自测**：`HWComposer.cpp` 里显式出现了几次 `validate` 调用？


### 第 2 阶段：主链路

#### 第 2 步：从 getDeviceCompositionChanges 跟到 validate 与 changed
- **读什么**：`HWComposer.cpp:407-498`；`HWC2.cpp:539-552`、`:161-189`、`:253-282`、`:622-627`；`Hal.h:75-77`。
- **为什么读**：这一段就是 SF 侧完整的「协商」实现。
- **答案要点**：skipValidate 判定 → validate 或 presentOrValidate → `hasChangesError` 放行 → 取四类回包 → emplace 进 outChanges → acceptChanges。`numTypes` 只是数量，内容另取。
- **自测**：`getChangedCompositionTypes` 找不到 layer 时会怎样？

#### 第 3 步：跟一遍命令队列的两次 flush
- **读什么**：`AidlComposerHal.cpp:344-347`、`:518-530`、`:614-628`、`:763-801`；`HidlComposerHal.cpp:330-332`、`:549-554`、`:634-640`、`:827`；`Output.cpp:793-860`。
- **为什么读**：把「写队列 → execute → 回包 → 再写队列 → 再 execute」闭环走通。
- **答案要点**：validate 前无 flush；validate 与层属性一起刷；accept 只写不刷；present 时二次刷；skipValidate 快路径有 `:528` 的第三次显式补刷。
- **自测**：若把 `acceptDisplayChanges` 改成内部 `execute()`，一帧会多几次 IPC？

### 第 3 阶段：细节与 fence

#### 第 4 步：读 presentAndGetReleaseFences 与 fence 回收
- **读什么**：`HWComposer.cpp:500-553`；`HWC2.cpp:383-425`、`:460-468`；`Display.cpp:398-425`；`Output.cpp:1612-1660`、`:1280-1297`。
- **为什么读**：第三段和 fence 语义都在这里。
- **答案要点**：`validateWasSkipped` 分支只补 execute；正常分支 `present` 加 `getReleaseFences`；`postFramebuffer` 逐层取 fence 并在 client 合成时 merge；`dequeueBuffer` 受 `usesClientComposition || flipClientTarget` 控制。
- **自测**：为什么 GPU 读过的 layer 需要 `Fence::merge`？


### 第 4 阶段：动手验证

```bash
adb shell dumpsys SurfaceFlinger --display-id
adb shell logcat -d -s HwcComposer | grep -iE "executeCommands failed|HwcValidateDisplay|HwcPresentDisplay"
adb shell logcat -d | grep -iE "getChangedCompositionTypes|error posting framebuffer"
```

- **自测**：`HWComposer.cpp:472` 的 `SkipValidate failed` 是 `ALOGV` 默认不输出；要抓「一帧刷了几次」应用 atrace 的 `HwcValidateDisplay`（`AidlComposerHal.cpp:616`）与 `HwcPresentDisplay`（`:519`）两个 trace 点。

---

## 6. 边界说明

### 深入分析（强耦合的 Native/跨进程环节）

- **HAL 内部如何 validate 与重新验证**：`IComposerClient.hal:840-859` 只规定契约语义，厂商 HAL 如何数 plane、判格式、在 `acceptDisplayChanges` 内部重新验证，属厂商实现与内核驱动边界。本专题只描述 SF 侧调用点、出参与契约要求，**HAL 内部实现需核实**，不猜测。
- **CommandBuffer / FMQ 传输机制**：`AidlComposerHal.cpp:763-801` 的 `executeCommands` 与 `HidlComposerHal.cpp:827` 的 `writeQueue`、`readQueue` 属 Binder/FMQ 传输边界；同步细节见 `hwc/02_composer_hal`，本文只关心「何时刷」。
- **fence 内核语义**：`Fence::merge`（`Output.cpp:1648`）、`Fence::SIGNAL_TIME_PENDING`（`HWComposer.cpp:447`）背后的 sync_file 与 dma_fence 属内核边界，本文只讲 SF 侧使用点。
- **GPU 渲染与 RenderEngine**：`Output.cpp:493` 的 `finishFrame` 与 `composeSurfaces`（`:1299`）内部如何调 RenderEngine 逐层绘制属 `sf/05_composition`，本文只说明其结果以 client target 形式经 `HWComposer::setClientTarget`（`:395`）交给 HWC。

### 简要说明（弱相关）

- 虚拟屏输出 buffer 与 sink 流转见 `hwc/06_virtual_display`；合成类型与 GPU 回退判定见 `hwc/05_composition_decision`。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 validate 与 present 合成流程"]
    SF["SurfaceFlinger 帧循环与 present 行2727"]
    CE["CompositionEngine 与 Output 主链"]
    WMS["WMS 窗口属性与 Transaction"]
    IMS["InputManagerService 输入分发"]
    AMS["AMS 与 Activity 显示策略"]
    RE["RenderEngine 与 client target"]
    HAL["Composer HAL AIDL 或 HIDL"]
    SELF -->|被 chooseCompositionStrategy 调用 行284| CE
    CE -->|由 SF present 驱动 行115| SF
    SF -->|消费 WMS 提交的层属性| WMS
    SF -->|buildWindowInfos 行3951| IMS
    WMS -->|经 WMS 间接影响| AMS
    SELF -->|changed 触发 GPU 合成| RE
    SELF -->|executeCommands 与 fence 回包| HAL
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger | `SurfaceFlinger.cpp:2727` 调 `mCompositionEngine->present`；`:2739` `postFrame` | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | VSync 调度、帧循环、帧统计与 postComposition |
| CompositionEngine | `CompositionEngine.cpp:91-117` 两轮 output 循环；`Output.cpp:464-496` 主链 | `frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp` | 层状态写入、合成策略、GPU 渲染、postFramebuffer |
| WindowManagerService | Transaction 设置层属性与 layerStack | `frameworks/native/libs/gui/SurfaceComposerClient.cpp:1278`、`:1979` | 窗口属性，最终变成 setLayerXxx 进入 Writer |
| InputManagerService | `SurfaceFlinger.cpp:3951-3974` `buildWindowInfos` 按 layerStack 归并窗口信息 | `SurfaceFlinger.cpp:3956`、`DisplayDevice.h:117` | 输入目标 display 判定 |
| AMS 与 ATMS | 不直接调用 HWC；经 Activity 显示策略与 WMS 多屏决策间接影响层列表，Java 侧调用点**需核实** | 方法级描述，见 7.3 | 组件生命周期与 Activity 落到哪块屏 |
| Composer HAL | `AidlComposerHal.cpp:614` validate 与 `:518` present 两次 execute；回包 changed 与 fence | `AidlComposerHal.cpp`、`HidlComposerHal.cpp` | 硬件能力判定、二次验证、上屏与 fence 产出 |

### 7.3 逐模块业务说明

**SurfaceFlinger（帧循环宿主）**：`SurfaceFlinger.cpp:2725` 记 `presentTime`，`:2727` 把 `refreshArgs` 交给 CompositionEngine，`:2733` 记时长、`:2735` 让 Scheduler 判断是否再排一帧、`:2739-2740` 做 `postFrame` 与 `postComposition`。业务边界：SF 管「何时合成、合成哪些 output」，不感知 validate 三段式与命令队列。

**CompositionEngine 与 Output（三段式编排者）**：`CompositionEngine.cpp:104` 先 prepare 所有 output、`:115` 再逐个 present；`Output.cpp:479` 写层属性、`:489` prepareFrame 触发 validate、`:493` GPU 渲染、`:494` postFramebuffer 触发 present。业务边界：它决定「写什么命令、何时应用 changed、是否 GPU 合成」，HWC 只回答「能不能叠」。

**WMS（层属性源头）**：通过 `SurfaceComposerClient.cpp:1278` `setLayerStack` 与 `:1979` `setDisplayLayerStack` 设属性，SF 在 `SurfaceFlinger.cpp:3816-3852` 分派 Layer 到 Output，最终由 `Output.cpp:793-860` 变成 Writer 命令。业务边界：WMS 不感知 validate 结果，也不感知 GPU 回退。

**IMS（输入侧消费者）**：`SurfaceFlinger.cpp:3951-3974` 以 `display->getLayerStack()`（`:3956`）为键归并 `DisplayDevice::InputInfo`，`:3964-3973` 处理镜像多屏 `receivesInput` 优先级。业务边界：IMS 消费 SF 产出的窗口信息，与三段式无直接关系，但共用同一份 layerStack 状态。

**AMS 与 ATMS（间接）**：本基线 SF/HWC 源码中没有 AMS 直接调用点；AMS 管 Activity 与任务栈，落到哪块屏由 WMS 多屏策略表达再经 Transaction 变成层列表。**Java 侧具体调用链需核实**，不编造行号。

**RenderEngine 与 Composer HAL（上下游）**：changed 出现后 RenderEngine 把 CLIENT 层画进 client target（`Output.cpp:1299`），`HWComposer.cpp:395-405` 把它设进 HWC；HAL 在 `AidlComposerHal.cpp:620` 与 `:522` 两次 `execute()` 分别完成验证与呈现，并回送 changed、presentFence、releaseFences。业务边界：GPU 只产出像素，HAL 只判定能力与上屏，策略归 CompositionEngine。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点

1. **「本基线有 `HWComposer::validateDisplay`」——错**：实测是 `getDeviceCompositionChanges`（`HWComposer.cpp:407`），`validateDisplay` 只在 Composer 与 AIDL 实现层。
2. **「SF 会再调一次 validate 完成二次验证」——错**：`HWComposer.cpp` 里 `validate` 只在 `:470` 一次，第二次由 `acceptDisplayChanges` 在 HAL 内部完成（`IComposerClient.hal:852-855`）。
3. **「validate 之前会先 flush 一次层属性」——错**：层属性与 validate 在同一 Writer，`:620` 一次 execute 全送出。
4. **「`HAS_CHANGES` 是错误」——错**：`Hal.h:75-77` 与 `HWC2.cpp:545` 明确放行，它是协商信号。
5. **「`acceptDisplayChanges` 立即跨进程」——错**：`AidlComposerHal.cpp:344-347` 只写队列，等 present 时一起刷。

### 8.2 调试入口

```bash
adb shell logcat -d -s HwcComposer | grep -iE "executeCommands failed|Loaded AIDL composer3 HAL service"
adb shell logcat -d | grep -iE "getChangedCompositionTypes|error posting framebuffer|error latching next FramebufferSurface buffer"
adb shell dumpsys SurfaceFlinger --timestats
```

- `getChangedCompositionTypes: invalid layer` 对应 `HWC2.cpp:183`，出现即说明 HAL 回了 SF 侧不认识的 layerId；`error posting framebuffer` 对应 `FramebufferSurface.cpp:170`，是 client target 设置失败落点。

### 8.3 版本差异（本基线现状）

- **入口改名**：SF 侧收敛为 `getDeviceCompositionChanges`（`HWComposer.cpp:407`），返回 `std::optional<DeviceRequestedChanges>`（`HWComposer.h:78-91`）而非布尔值；老资料里的 `HWComposer::validateDisplay` 不成立。
- **doComposition 已拆**：`SurfaceFlinger.cpp:2727` → `CompositionEngine.cpp:91` → `Output.cpp:464`，且新增 `canPredictCompositionStrategy`（`Output.cpp:485`）与 `prepareFrameAsync`（`:1072`）并行优化。
- **presentOrValidate 快路径**：`HWC2.cpp:554-576` 与 `HWComposer.cpp:427-467` 是 2.3 之后的能力，`DisplayData::validateWasSkipped` 与 `presentError`（`HWComposer.h:473-474`）是配套状态。
- **MTK 定制**：`Display.cpp:282-289` 的 `MTK_VDS_EXPECTED_PRESENT_TIME` 给虚拟屏单独传 expectedPresentTime；`Output.cpp:1650-1660` 的 `MTK_AOSP_DISPLAY_BUGFIX` 把 `prevClientAcqFence` 并入 releaseFence；`CompositionEngine.cpp:109-113` 多一轮 `prePresent`。均不改三段式主链。

### 8.4 面试陷阱与衔接

- 问「三段式」→ 必须先引 `IComposerClient.hal:840-859` 契约原文，再落 `HWComposer.cpp:470`、`:494`、`:543`，只背概念不给证据失分。
- 问「二次 validate」→ 答「SF 只调一次，第二次藏在 acceptDisplayChanges 里」，能引出 `hasChangesError`（`Hal.h:75`）是加分项。
- 问「命令什么时候刷」→ 答「validate 前不刷、validate 一次、present 一次、skipValidate 快路径补一次」，并给 `AidlComposerHal.cpp:620`、`:522`、`HWComposer.cpp:528`。
- 专题衔接：抽象层与命令序列化见 `hwc/02_composer_hal`；Display 与 Layer 生命周期见 `hwc/03_layer_display`；合成类型与 GPU 回退见 `hwc/05_composition_decision`；client target 与虚拟屏 buffer 流转见 `hwc/06_virtual_display`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把 validate/present 三段式从「背下三个函数」练成「讲得出时序」：先用 ZPD 定位对协商、攒批与 fence 的掌握程度，再走费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到新场景。每处卡壳都回到本文行号补源码证据。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道屏幕一帧要由若干层叠加而成，知道 GPU 与显示硬件都能合成 | 能说出「为什么有的层交 GPU、有的层交硬件」 | 答不出回看 1.1 三段握手概述 |
| 最近发展区（借力可学会） | validate 只协商不保证上屏、`hasChangesError` 放行 `HAS_CHANGES`、accept 内含二次验证、validate/present 两次 execute、skipValidate 快路径与 `presentOrValidate` 的 state、changed 四类回包与 present/release fence | 借助 2.1-2.6 的代码锚点，能复述「写层属性 → validate 协商 → 取 changed → accept → GPU 渲染 → present 回 fence」 | 先看 2.1/2.2/2.3 → 合上文档口述 → 只在不顺处回看对应行号 |
| 超出当前区（暂不要求） | HAL 内部如何数 plane、判格式并重新验证、FMQ 同步细节、fence 的内核 dma_fence 实现 | 知道属于 HAL 与内核边界即可 | 读第 6 章边界说明，不猜测服务端内部 |

**先行组织者（读前 30 秒）**：把一帧上屏想成「装修验收」——先把所有装修指令写好装信封（写层属性），再交给验收员查能不能按硬件方案落地（validate）；查不行的房间要改回由施工队（GPU）重做，签一份变更确认（accept）后等于自动复验一次；全部通过才正式交付（present），并给每个房间发「可以撤走旧材料」的条子（releaseFence）。

**本专题 3 个代码锚点（记住这 3 处，三段式就散不了）**：
1. `HWComposer.cpp:407-498`：`getDeviceCompositionChanges` 里的 skipValidate 判定（`行 432-448`）、validate（`行 470`）、取 changed 与 `acceptChanges`（`行 494`）。
2. `AidlComposerHal.cpp:614-620` 与 `:518-522`：validate 追加到同一 Writer 后一次 execute；accept 只写队列、等 present 时一起刷。
3. `IComposerClient.hal:850-855`：accept 等价于「取 changed → 设回层 → 再调一次 validateDisplay」的契约原文。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 composition type、client target、fence 这些词，讲清「一帧画面为什么要经过协商、接受、上屏三步」。

**我的 30 秒人话版**：
> SF 每帧先把每层的位置、颜色、用哪块画布写成一份指令单，但先不急着发出。它把指令单和「请检查这样叠行不行」一起递给底层显示服务，一次就送完。服务检查后可能说「有几层我叠不了，得改由 GPU 先合成」；SF 把这句「要改」当成正常回话而不是报错，然后逐个应用这些变更，并告诉服务「就按新方案来」——这一步同时等于让对方按新方案再检查一遍。接下来 GPU 把需要合成的层画成一张大图，SF 再让服务「正式显示」，拿到一个表示「已经上屏」的信号条，以及每层「这个画布我不再读了」的信号条，画布才能安全释放。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「请检查这样叠行不行」为什么和指令一起送、不单独发 | `AidlComposerHal.cpp:617` 把 validate 追加到 Writer，`:620` 一次 `execute()` 全送出 | validate 之前没有单独 flush，层属性和 validate 同批跨进程 |
| 「要我改」为什么不算失败 | `Hal.h:75-77` 的 `hasChangesError` 判 `ERROR_HAS_CHANGES`，`HWC2.cpp:545` 放行 | changed 是协商信号，流程要继续走到取变更与 accept |
| 为什么 SF 只调一次 validate 却要「复验」 | `HWComposer.cpp:470` 只调一次，`IComposerClient.hal:850-855` 说 accept 会重新验证 | 第二次验证藏在 `acceptDisplayChanges` 内部由 HAL 完成 |

**本轮过关标准**：合上文档，能用「指令单 + 一次送检 + 改方案 + GPU 重画 + 正式交付 + 信号条」讲清一帧，并说出「为什么 accept 之后才 GPU 渲染、present 之后才释放旧画布」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：validate 之后 accept，SF 代码里是不是又调了一次 validate？
   - **答**：没有。`HWComposer.cpp` 中 `validate` 只在 `行 470` 出现一次；第二次由 HAL 在 `acceptDisplayChanges` 内部完成，契约原文说它「revalidates the display」。
   - **源码证据**：`HWComposer.cpp:470`、`HWComposer.cpp:494`、`IComposerClient.hal:850-855`、`HWC2.cpp:121-124`。
2. **追问**：一帧到底 execute 几次？skipValidate 快路径有什么额外动作？
   - **答**：典型两次——validate 时 `AidlComposerHal.cpp:620`、present 时 `:522`；accept 只写队列不刷（`:344-347`）。快路径 `presentOrValidate` 已把 present 做完，须由 `HWComposer.cpp:526-529` 显式 `executeCommands()` 补刷一次，否则 accept 与残留命令滞留到下一帧。
   - **源码证据**：`AidlComposerHal.cpp:614-628`、`:518-522`、`:344-347`、`HWComposer.cpp:526-529`。
3. **追问**：`presentOrValidate` 的 `state == 1` 和 `state == 0` 分别意味着什么？
   - **答**：`state == 1` 表示 present 直接成功，只取 fence 并置 `validateWasSkipped = true`；`state == 0` 表示 present 没成但 validate 已跑，只回填 numTypes 与 numRequests 并落回慢路径。
   - **源码证据**：`HWC2.cpp:554-576` 的 `:567` 与 `:571`、`HWComposer.cpp:459-467`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「本基线有 `HWComposer::validateDisplay`」→ 错。SF 侧入口是 `getDeviceCompositionChanges`（`HWComposer.cpp:407`），`validateDisplay` 在 Composer 与 AIDL 实现层（`HWC2.cpp:543`、`AidlComposerHal.cpp:614`）。
- **反例 2**：「validate 返回 `HAS_CHANGES` 是错误要打回重来」→ 错。`Hal.h:75-77` 与 `HWC2.cpp:545` 明确放行，它是正常协商。
- **反例 3**：「`acceptDisplayChanges` 立刻跨进程」→ 错。`AidlComposerHal.cpp:344-347` 只写队列，等 present 一起刷出。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 把一帧 execute 次数说成一次或漏掉快路径补刷 → 回看 2.3 与 Q3。
2. 说不出 `changedTypes`/`displayRequests`/`layerRequests`/`clientTargetProperty` 四类回包 → 回看 2.4。
3. 解释不了 client 合成层为什么还要 `Fence::merge` → 回看 2.4 与 Q7、`Output.cpp:1646-1649`。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清三段式，并能把「先协商、再按变更重做、最后提交」的框架迁移到任意「能力协商 + 提交」类流程。

**三句话压缩版**：
1. **是什么**：validate/present 是 HWC2 契约规定的三段握手——validate 协商、accept 应用变更并复验、present 上屏回 fence。
2. **怎么走**：`Output.cpp:479` 写层属性 → `Output.cpp:489` prepareFrame 进 `getDeviceCompositionChanges`（`HWComposer.cpp:407`）→ `行 470` validate 与属性一次 execute → `行 479` 取 changed → `行 494` accept → GPU 渲染 → `Output.cpp:494` postFramebuffer → `HWComposer.cpp:543` present 第二次 execute。
3. **为什么/边界**：验证与提交分离避免无谓 GPU 全屏重画；accept 内部复验省掉显式第二次 validate；HAL 内部实现与 fence 内核语义属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左侧 `Output` 方框，先画写队列 `writeCompositionState`（`Output.cpp:479`）→ 箭头到 `getDeviceCompositionChanges`（`HWComposer.cpp:407`）→ 分叉判断「有 client 合成？/支持 ExpectedPresentTime？」→ 慢路径 `validate 行 470`（标「execute 1 行 620」）/ 快路径 `presentOrValidate 行 454` → 取 changed `行 479` → `acceptChanges 行 494`（标「只写队列，不 execute」）→ 向右画 `applyCompositionStrategy`、GPU 渲染 client target → `postFramebuffer`（`Output.cpp:494`）→ `present 行 543`（标「execute 2 行 522」）→ 输出两条箭头：`presentFence`（`HWC2.cpp:423`）与逐层 `releaseFences`（`：398`）；快路径下方补一条虚线「显式 `executeCommands`（`行 528`）」。

**迁移题（换场景仍用同一框架）**：
- 问题：把「validate → accept → present」的协商框架迁移到一块虚拟屏上，哪些步骤会变、哪些不变？
- 参考思路：不变的是三段语义与两次 execute 结构；变化在 skipValidate 判定中的 `expectedPresentTime`（`Display.cpp:282-289` 的 `MTK_VDS_EXPECTED_PRESENT_TIME` 给虚拟屏单独传值）以及 client target 的来源（物理屏走 `FramebufferSurface::nextBuffer`，虚拟屏走 `VirtualDisplaySurface::advanceFrame`）。
- **参考思路的正确性提示**：此迁移只基于本文第 6 章与 Q6 引用，虚拟屏 buffer 细节需回 `hwc/06_virtual_display` 核实。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出一次慢路径与一次快路径的时序，并标出两次（快路径含补刷则三次）execute 的位置。
2. 解释「为什么 acceptDisplayChanges 不立即 execute 也不会丢命令」。
3. 给定「画面出现一帧旧内容后跳变」，从 validate 结果、GPU 渲染、presentFence/releaseFence 回收三方面给出排查顺序。

**回到原文补课路径**：
- 三段式契约：回看 1.1、2.5 与 `IComposerClient.hal:836-874`。
- SF 侧入口与 skipValidate：回看 2.1、2.2。
- 命令刷出与回包：回看 2.3、2.4 与第 3 章时序图。
- 面试巩固：回看第 4 章 Q1-Q10 与第 8 章易错点；上下游读 `hwc/02_composer_hal`、`hwc/05_composition_decision`、`hwc/06_virtual_display`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
