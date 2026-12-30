# Layer 与 Display 生命周期（功能 03）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `sed` 取得。
> 源码基线为 Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。代码片段首行注释用「相对 AOSP 根路径 + 行号区间」，完整绝对路径示例：`源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWC2.cpp`。
> 核心文件：`DisplayHardware/ComposerHal.h`、`AidlComposerHal.cpp`、`HidlComposerHal.cpp`、`HWC2.h`、`HWC2.cpp`、`HWComposer.cpp`、`HWComposer.h`、`SurfaceFlinger.cpp`、`DisplayDevice.h`、`Layer.h`。
> 一句话摘要：HWC 侧的 Display 与 Layer 是两串整数 handle，创建与销毁由 `Hwc2::Composer` 的生命周期方法直接同步调用；SF 侧用 `HWC2::Display`、`mDisplayData`、`DisplayDevice` 三层对象把 handle 与 layerStack 关联起来，热插拔只改连接态、真正的清理由 `disconnectDisplay` 在回调后完成。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

HWC 侧的「Display」与「Layer」不是 C++ 业务对象，而是 **HAL 分配的数字句柄**：`ComposerHal.h:72` 与 `:74` 把 `Display`、`Layer` 别名为 HIDL `V2_1` 的类型，`AidlComposerHal.cpp:330` 与 `:358` 用 `translate` 在 AIDL 的 `int64_t` 与它们之间转换。围绕 handle 有四层生命周期：

- **HAL 接口层**：`ComposerHal.h:118-125` 的 `createVirtualDisplay`、`destroyVirtualDisplay`、`createLayer`、`destroyLayer`。
- **实现层**：`AidlComposerHal.cpp:314-370` 与 `HidlComposerHal.cpp:288-354` 分别把调用映射到 AIDL client 或 HIDL client。
- **HWC2 便捷对象层**：`HWC2.cpp:82-118` 的 `Display` 析构、`:127-142` 的 `createLayer`、`:695-718` 的 `Layer::onOwningDisplayDestroyed`。
- **SF 侧容器层**：`HWComposer.cpp:192-236` 的 `allocateVirtualDisplay` 与 `allocatePhysicalDisplay`、`HWComposer.h:468-494` 的 `DisplayData` 与 `mDisplayData`、`SurfaceFlinger.cpp:3316-3377` 的热插拔事务。

### 1.2 为什么（Why）——6 个设计要点

1. **生命周期调用必须立即、不能攒批**：`AidlComposerHal.cpp:320` 与 `:351` 直接调 `mAidlComposerClient`，不像 `setLayerBuffer` 那样写 Writer 队列——handle 必须先存在，后续属性命令才有目标。
2. **bufferSlotCount 与 BufferQueue 对齐**：`AidlComposerHal.h:250` 与 `HidlComposerHal.h:373` 都是 `kMaxLayerBufferCount = BufferQueue::NUM_BUFFER_SLOTS + 1`，`createLayer` 把它传给 HAL（`AidlComposerHal.cpp:352`），让 HAL 知道每层最多缓存多少 buffer slot。
3. **虚拟屏与物理屏销毁路径不同**：`HWC2.cpp:99-108` 的析构分支中，PHYSICAL 只 `setVsyncEnabled(DISABLE)`，VIRTUAL 才 `mComposer.destroyVirtualDisplay(mId)`；物理屏的清理靠 `HWComposer::disconnectDisplay`（`HWComposer.cpp:643`）。
4. **双向映射保证 handle 可翻译**：`HWComposer.cpp:224` 建立 `mPhysicalDisplayIdMap`，`:868-883` 提供正反转换；`Layer.h:157` 的 `ui::LayerStack layerStack` 与 `DisplayDevice.h:327` 同名成员共同决定 Layer 归属哪个 Display。
5. **热插拔先改状态、后做清理**：`HWComposer.cpp:960-983` 的 `onHotplugDisconnect` 只 `setConnected(false)`，注释明确「清理由 `disconnectDisplay` 经 SF 的 onHotplugReceived 回调完成」。
6. **主屏不可拔**：`HWComposer.cpp:962-963` 用 `LOG_ALWAYS_FATAL_IF` 拦住主屏断开，避免 `getPrimaryDisplayId` 崩溃（`:651-656` 注释亦说明）。

### 1.3 怎么做（How）

一句话：**SF 的 Display 事务或虚拟屏请求 → `HWComposer::allocateXxxDisplay` 调 `Composer::createVirtualDisplay` 或登记物理 handle → 构造 `HWC2::impl::Display` 放进 `mDisplayData` → 每新增一个 Layer 调 `Composer::createLayer` 得到 handle 并包装成 `HWC2::impl::Layer` 存进 `mLayers` → 销毁时先 `onLayerDestroyed` 从 mLayers 摘除、再 `destroyLayer`，Display 析构按物理/虚拟走不同分支 → 热插拔经 `onComposerHalHotplug` 入队、`processDisplayHotplugEventsLocked` 消费、`disconnectDisplay` 收尾**。详见第 2、3、7 章。

### 1.4 生命周期总图

```mermaid
graph TD
    REQ["SF Display 事务或虚拟屏请求"]
    ALLOC["HWComposer allocateVirtualDisplay 或 allocatePhysicalDisplay"]
    HALC["Composer createVirtualDisplay 或 createLayer"]
    H2D["HWC2 impl Display 与 Layer"]
    DATA["mDisplayData 与 mLayers"]
    DEST["析构 与 onOwningDisplayDestroyed"]
    HOT["热插拔回调与 disconnectDisplay"]
    REQ --> ALLOC --> HALC --> H2D --> DATA
    DATA --> DEST --> HALC
    HOT --> DATA
```

**评述**：创建是「HAL 先分配 handle，再包 C++ 对象」；销毁反过来「C++ 对象先摘链，再让 HAL 释放 handle」。顺序颠倒就会出现野句柄或重复 destroy。

### 1.5 命名校正（本基线实测）

| 常见说法 | 本基线实测对象 | 行号 |
|---|---|---|
| `destroyDisplay` | `destroyVirtualDisplay` 仅用于虚拟屏；物理屏走 `disconnectDisplay` | `ComposerHal.h:120`、`HWComposer.cpp:643` |
| Layer 由 HAL 直接管理对象 | HAL 只给 `HWLayerId` 数字句柄，C++ 对象在 `HWC2::impl::Layer` | `HWC2.cpp:127-138`、`HWC2.h:366-375` |
| 断开即销毁 | 断开只置 `setConnected false`，清理在后续回调 | `HWComposer.cpp:971-979` |
| `layerStack` 在 HWC 侧 | `layerStack` 是 SF 侧 Layer 与 DisplayDevice 的属性 | `Layer.h:157`、`DisplayDevice.h:327` |

> 旧资料中与实测不一致处一律按本基线源码描述，无法确认的 Java 侧调用点标注「需核实」。

---

## 2. 核心代码剖析

### 2.1 知识点一：生命周期方法在 Composer 接口中的位置

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.h 行 110-125 已实测
    // Reset all pending commands in the command buffer. Useful if you want to
    // skip a frame but have already queued some commands.
    virtual void resetCommands() = 0;                                             // 行 112
    // Explicitly flush all pending commands in the command buffer.
    virtual Error executeCommands() = 0;                                          // 行 115
    virtual uint32_t getMaxVirtualDisplayCount() = 0;                            // 行 117
    virtual Error createVirtualDisplay(uint32_t width, uint32_t height, PixelFormat*,
                                       Display* outDisplay) = 0;                  // 行 118-119
    virtual Error destroyVirtualDisplay(Display display) = 0;                     // 行 120
    virtual Error acceptDisplayChanges(Display display) = 0;                      // 行 122
    virtual Error createLayer(Display display, Layer* outLayer) = 0;              // 行 124
    virtual Error destroyLayer(Display display, Layer layer) = 0;                 // 行 125
```

**讲解**：`行 112-115` 是命令队列控制，`行 117-125` 是 Display/Layer 生命周期。注意 **`createVirtualDisplay` 的 `PixelFormat*` 是输入输出参数**——传期望格式进去，HAL 可能返回实际格式（`AidlComposerHal.cpp:331`）；`Display* outDisplay` 与 `Layer* outLayer` 都是出参。这四个方法在两轨实现里都是**同步立即调用**，与 `:179` 的 `setLayerBuffer`、`:188` 的 `setLayerCompositionType` 走 Writer 队列形成鲜明对比。

| 方法 | 作用 | AIDL 实现 | HIDL 实现 |
|---|---|---|---|
| `createVirtualDisplay` | 分配虚拟屏 handle | `AidlComposerHal.cpp:314` | `HidlComposerHal.cpp:288` |
| `destroyVirtualDisplay` | 释放虚拟屏 handle | `:335` | `:325` |
| `createLayer` | 分配 Layer handle | `:349` | `:336` |
| `destroyLayer` | 释放 Layer handle | `:362` | `:351` |
| `getMaxVirtualDisplayCount` | 能力查询 | `:304` | `:283` |

### 2.2 知识点二：AIDL 虚拟 Display 的创建与销毁

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/AidlComposerHal.cpp 行 314-342 已实测
Error AidlComposer::createVirtualDisplay(uint32_t width, uint32_t height, PixelFormat* format,
                                         Display* outDisplay) {                    // 行 314
    using AidlPixelFormat = aidl::android::hardware::graphics::common::PixelFormat;
    const int32_t bufferSlotCount = 1;                                            // 行 317
    VirtualDisplay virtualDisplay;                                                // 行 318
    const auto status =
            mAidlComposerClient->createVirtualDisplay(static_cast<int32_t>(width),
                                                      static_cast<int32_t>(height),
                                                      static_cast<AidlPixelFormat>(*format),
                                                      bufferSlotCount, &virtualDisplay); // 行 320-323
    if (!status.isOk()) {
        ALOGE("createVirtualDisplay failed %s", status.getDescription().c_str());
        return static_cast<Error>(status.getServiceSpecificError());
    }
    *outDisplay = translate<Display>(virtualDisplay.display);                    // 行 330
    *format = static_cast<PixelFormat>(virtualDisplay.format);                    // 行 331
    return Error::NONE;
}
Error AidlComposer::destroyVirtualDisplay(Display display) {                      // 行 335
    const auto status = mAidlComposerClient->destroyVirtualDisplay(translate<int64_t>(display));
    if (!status.isOk()) {
        ALOGE("destroyVirtualDisplay failed %s", status.getDescription().c_str());
        return static_cast<Error>(status.getServiceSpecificError());
    }
    return Error::NONE;
}
```

**讲解**：`行 317` 虚拟屏的 `bufferSlotCount` 固定为 1（与 Layer 的 `kMaxLayerBufferCount` 不同）；`行 320-323` 调 `IComposerClient::createVirtualDisplay`（定义 `IComposerClient.aidl:133`），返回 `VirtualDisplay` 结构；`行 330-331` 把 AIDL 的 `int64_t` display 与格式 `translate` 回 SF 侧类型。**虚拟屏创建不涉及命令队列**。`行 335-342` 销毁同样直接调 client（`IComposerClient.aidl:158`）。

HIDL 轨在 `HidlComposerHal.cpp:288-323`：若 `mClient_2_2` 存在走 `createVirtualDisplay_2_2`（`:293`），否则退回 `mClient->createVirtualDisplay`（`:308`），并通过 HIDL 回调把 `tmpDisplay` 与 `tmpFormat` 写回出参；销毁在 `:325-328` 用 `unwrapRet` 包装。两轨的差异集中在「出参怎么拿回来」。

```mermaid
flowchart TD
    REQ["HWComposer allocateVirtualDisplay 行192"]
    CHK["尺寸与 mMaxVirtualDisplayDimension 校验 行194 与 行202"]
    HAL["Composer createVirtualDisplay 行211"]
    A["AIDL 返回 VirtualDisplay 结构 行330"]
    H["HIDL 通过回调写回 tmpDisplay 行303"]
    D2["构造 HWC2 impl Display VIRTUAL 行214"]
    DATA["mDisplayData 登记 行217 与 行218"]
    REQ --> CHK --> HAL
    HAL --> A --> D2
    HAL --> H --> D2
    D2 --> DATA
```

### 2.3 知识点三：AIDL Layer 的创建与销毁

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/AidlComposerHal.cpp 行 344-370 已实测
Error AidlComposer::acceptDisplayChanges(Display display) {                       // 行 344
    mWriter.acceptDisplayChanges(translate<int64_t>(display));                     // 行 345
    return Error::NONE;
}
Error AidlComposer::createLayer(Display display, Layer* outLayer) {               // 行 349
    int64_t layer;
    const auto status = mAidlComposerClient->createLayer(translate<int64_t>(display),
                                                         kMaxLayerBufferCount, &layer); // 行 351-352
    if (!status.isOk()) {
        ALOGE("createLayer failed %s", status.getDescription().c_str());
        return static_cast<Error>(status.getServiceSpecificError());
    }
    *outLayer = translate<Layer>(layer);                                         // 行 358
    return Error::NONE;
}
Error AidlComposer::destroyLayer(Display display, Layer layer) {                  // 行 362
    const auto status = mAidlComposerClient->destroyLayer(translate<int64_t>(display),
                                                          translate<int64_t>(layer));
    if (!status.isOk()) {
        ALOGE("destroyLayer failed %s", status.getDescription().c_str());
        return static_cast<Error>(status.getServiceSpecificError());
    }
    return Error::NONE;
}
```

**讲解**：`行 344-347` 是个很好的对照组——`acceptDisplayChanges` 写 Writer 队列，而紧邻的 `createLayer` 与 `destroyLayer` 直接调 client。`行 352` 把 `kMaxLayerBufferCount`（`AidlComposerHal.h:250`）传给 HAL，`行 358` 把 AIDL 的 `int64_t` 转成 `HWC2::Layer` 句柄。接口定义在 `IComposerClient.aidl:109` 与 `:145`。

上层包装在 `HWC2.cpp:127-138`：`Display::createLayer()` 调 `mComposer.createLayer(mId, &layerId)`（`:129`），成功后 `make_shared<impl::Layer>`（`:135`）并 `mLayers.emplace(layerId, layer)`（`:136`）。`HWComposer::createLayer`（`HWComposer.cpp:248-257`）则先查 `mDisplayData[displayId].hwcDisplay` 再调它。

| 层次 | 方法 | 行号 | 产出 |
|---|---|---|---|
| SF 容器 | `HWComposer::createLayer` | `HWComposer.cpp:248-257` | `shared_ptr<HWC2::Layer>` |
| HWC2 便捷类 | `Display::createLayer` | `HWC2.cpp:127-138` | 填入 `mLayers` |
| Composer 接口 | `Composer::createLayer` | `ComposerHal.h:124` | `Layer` handle |
| AIDL 实现 | `AidlComposer::createLayer` | `AidlComposerHal.cpp:349-360` | `int64_t` → translate |
| HIDL 实现 | `HidlComposer::createLayer` | `HidlComposerHal.cpp:336-349` | HIDL 回调拿 `tmpLayer` |

### 2.4 知识点四：Display 与 Layer 的析构链

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 82-118 已实测
Display::~Display() {                                                             // 行 82
    // Note: The calls to onOwningDisplayDestroyed() are allowed (and expected)
    // to call Display::onLayerDestroyed(). As that call removes entries from
    // mLayers, we do not want to have a for loop directly over it here.
    Layers destroyingLayers;                                                      // 行 89
    std::swap(mLayers, destroyingLayers);                                         // 行 90
    for (const auto& [_, weakLayer] : destroyingLayers) {
        if (std::shared_ptr layer = weakLayer.lock()) {
            layer->onOwningDisplayDestroyed();                                     // 行 93
        }
    }
    Error error = Error::NONE;
    const char* msg;
    switch (mType) {                                                              // 行 99
        case DisplayType::PHYSICAL:
            error = setVsyncEnabled(HWC2::Vsync::DISABLE);                         // 行 101
            msg = "disable VSYNC for";
            break;
        case DisplayType::VIRTUAL:
            error = static_cast<Error>(mComposer.destroyVirtualDisplay(mId));      // 行 106
            msg = "destroy virtual";
            break;
        case DisplayType::INVALID: // Used in unit tests.
            break;
    }
    ALOGE_IF(error != Error::NONE, "%s: Failed to %s display %" PRIu64 ": %d", __FUNCTION__, msg,
             mId, static_cast<int32_t>(error));
    ALOGV("Destroyed display %" PRIu64, mId);                                     // 行 117
}
```

**讲解**：`行 89-90` 用 `swap` 把 `mLayers` 换到局部容器再遍历，避免遍历过程中 `onLayerDestroyed` 删元素导致迭代器失效；`行 93` 逐个通知 Layer「所属 Display 要没了」。`行 99-112` 是**物理屏与虚拟屏的分水岭**：PHYSICAL 只关 VSYNC，VIRTUAL 才调 `mComposer.destroyVirtualDisplay(mId)`——物理屏没有 `destroyDisplay` 这类 HAL 调用，清理在 `HWComposer::disconnectDisplay`（`HWComposer.cpp:643-657`）里擦 `mPhysicalDisplayIdMap` 与 `mDisplayData`。

Layer 侧对应 `HWC2.cpp:695-718` 的 `Layer::onOwningDisplayDestroyed`：`行 705` 先 `mDisplay->onLayerDestroyed(mId)`（实现在 `HWC2.cpp:140-142`，即 `mLayers.erase`），`行 710` 再 `mComposer.destroyLayer(mDisplay->getId(), mId)`，`行 717` 把 `mDisplay` 置空防重复。`行 707-709` 注释说明「若 Display 已断开这些调用会返回 error，但仍要调，因为可能有其它销毁原因」。

```mermaid
flowchart TD
    DD["HWC2 Display 析构 行82"]
    SWAP["swap mLayers 行90"]
    EACH["逐个 onOwningDisplayDestroyed 行93"]
    ERASE["onLayerDestroyed 删 mLayers 行140"]
    DL["mComposer destroyLayer 行710"]
    BR["按 mType 分支 行99"]
    PHY["PHYSICAL 仅关 VSYNC 行101"]
    VIR["VIRTUAL destroyVirtualDisplay 行106"]
    DISC["HWComposer disconnectDisplay 行643"]
    DD --> SWAP --> EACH --> ERASE --> DL
    DD --> BR
    BR --> PHY --> DISC
    BR --> VIR
```

### 2.5 知识点五：HWComposer 侧的 Display 分配与断开清理

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 192-236 已实测
bool HWComposer::allocateVirtualDisplay(HalVirtualDisplayId displayId, ui::Size resolution,
                                        ui::PixelFormat* format) {                 // 行 192
    if (!resolution.isValid()) {
        ALOGE("%s: Invalid resolution %dx%d", __func__, resolution.width, resolution.height);
        return false;
    }
    const uint32_t width = static_cast<uint32_t>(resolution.width);
    const uint32_t height = static_cast<uint32_t>(resolution.height);
    if (mMaxVirtualDisplayDimension > 0 &&
        (width > mMaxVirtualDisplayDimension || height > mMaxVirtualDisplayDimension)) { // 行 202
        ALOGE("%s: Resolution %ux%u exceeds maximum dimension %zu", __func__, width, height,
              mMaxVirtualDisplayDimension);
        return false;
    }
    hal::HWDisplayId hwcDisplayId;
    const auto error = static_cast<hal::Error>(
            mComposer->createVirtualDisplay(width, height, format, &hwcDisplayId));  // 行 210-211
    RETURN_IF_HWC_ERROR_FOR("createVirtualDisplay", error, displayId, false);
    auto display = std::make_unique<HWC2::impl::Display>(*mComposer.get(), mCapabilities,
                                                         hwcDisplayId, hal::DisplayType::VIRTUAL); // 行 214-215
    display->setConnected(true);                                                   // 行 216
    auto& displayData = mDisplayData[displayId];                                  // 行 217
    displayData.hwcDisplay = std::move(display);                                  // 行 218
    return true;
}
```

**讲解**：`行 194-207` 做尺寸合法性校验，`mMaxVirtualDisplayDimension` 来自 `HWComposer.cpp:85` 的 sysprop；`行 210-211` 调 Composer 接口拿 handle；`行 214-215` 构造 `HWC2::impl::Display` 并标记 VIRTUAL，`行 216-218` 置连接态并登记进 `mDisplayData`（`HWComposer.h:494`）。物理屏对应 `allocatePhysicalDisplay`（`HWComposer.cpp:222-236`）：`:224` 建 `mPhysicalDisplayIdMap`，`:226-228` 首个屏记为 `mPrimaryHwcDisplayId`，`:232-235` 构造 PHYSICAL 的 `HWC2::impl::Display`。

断开清理由 `HWComposer::disconnectDisplay`（`HWComposer.cpp:643-657`）完成：`:648` 擦 `mPhysicalDisplayIdMap`、`:649` 擦 `mDisplayData`、`:654-656` 若断的是主屏则 `mPrimaryHwcDisplayId.reset()`。注释 `:651-653` 解释「这样 `isHeadless` 返回 false，否则 `getPrimaryDisplayId` 会崩」。

| 场景 | 入口 | 关键成员 |
|---|---|---|
| 虚拟屏创建 | `HWComposer.cpp:192-220` | `mMaxVirtualDisplayDimension`、`mDisplayData` |
| 物理屏登记 | `HWComposer.cpp:222-236` | `mPhysicalDisplayIdMap`、`mPrimaryHwcDisplayId` |
| handle 正查 | `HWComposer.cpp:868-875` | `mPhysicalDisplayIdMap` |
| handle 反查 | `HWComposer.cpp:877-883` | `hwcDisplay->getId` |
| 断开清理 | `HWComposer.cpp:643-657` | 两张表 + 主屏 ID |

### 2.6 知识点六：热插拔事件处理与 layerStack 映射

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 3316-3349 已实测
void SurfaceFlinger::processDisplayHotplugEventsLocked() {                        // 行 3316
    for (const auto& event : mPendingHotplugEvents) {
        std::optional<DisplayIdentificationInfo> info =
                getHwComposer().onHotplug(event.hwcDisplayId, event.connection);   // 行 3319
        if (!info) {
            continue;
        }
        const auto displayId = info->id;
        const auto token = mPhysicalDisplayTokens.get(displayId);                 // 行 3326
        if (event.connection == hal::Connection::CONNECTED) {                     // 行 3328
            auto [supportedModes, activeMode] = loadDisplayModes(displayId);
            mCurrentState.colorMatrixChanged = true;
            if (!token) {
                ALOGV("Creating display %s", to_string(displayId).c_str());        // 行 3334
                DisplayDeviceState state;
                state.physical = {.id = displayId,
                                  .type = getHwComposer().getDisplayConnectionType(displayId),
                                  .hwcDisplayId = event.hwcDisplayId,
                                  .deviceProductInfo = std::move(info->deviceProductInfo),
                                  .supportedModes = std::move(supportedModes),
                                  .activeMode = std::move(activeMode)};
                state.isSecure = true; // All physical displays are currently considered secure.
                state.displayName = std::move(info->name);
                sp<IBinder> token = new BBinder();                                // 行 3346
                mCurrentState.displays.add(token, state);                         // 行 3347
                mPhysicalDisplayTokens.try_emplace(displayId, std::move(token));
                mInterceptor->saveDisplayCreation(state);
```

**讲解**：`行 3319` 把事件交给 `HWComposer::onHotplug`（`HWComposer.cpp:134-141` 按 CONNECTED/DISCONNECTED 分发到 `onHotplugConnect` `:902` 与 `onHotplugDisconnect` `:960`）；`行 3326` 按 `displayId` 查已有 token，决定「新建」（`:3333-3349`）还是「重建」（`:3350-3360`）。新建时构造 `DisplayDeviceState` 并生成 BBinder token，`行 3347-3348` 登记到 `mCurrentState.displays` 与 `mPhysicalDisplayTokens`。断开分支在 `:3361-3371` 移除这两处；最终 `:3373` 调 `processDisplayChangesLocked`、`:3376` 清空事件队列。事件入队点在 `SurfaceFlinger.cpp:2202-2221` 的 `onComposerHalHotplug`（`:2213` emplace、`:2217` 主线程立即处理、`:2220` 置 `eDisplayTransactionNeeded`）。

**layerStack 与 handle 的映射**：`Layer.h:157` 有 `ui::LayerStack layerStack`，`DisplayDevice.h:327` 有同名成员、`:329` 有 `layerStackSpaceRect`；`SurfaceFlinger.cpp:3477` 把 `state.layerStack` 应用到 display；`:3816-3852` 遍历 Layer 时用 `layer->getOutputFilter()`（`:3822`）取 layerStack，再用 `display->getCompositionDisplay()->includesLayer(filter)`（`:3828`）找到归属的 Output；`:3951-3974` 的 `buildWindowInfos` 反过来按 `display->getLayerStack()`（`:3956`）归并输入窗口信息。WMS 侧入口是 `Transaction::setLayerStack`（`SurfaceComposerClient.cpp:1278`）与 `setDisplayLayerStack`（`:1979`）。**HWC handle 与 layerStack 是两套独立标识**：前者由 HAL 分配（`HWComposer.cpp:210-211`），后者由 WMS 分配。

| 标识 | 分配者 | 存放位置 | 用途 |
|---|---|---|---|
| `HWDisplayId` | Composer HAL | `mPhysicalDisplayIdMap` `HWComposer.cpp:224` | 调 HAL 的主键 |
| `PhysicalDisplayId` | SF | `DisplayDevice.h:122` getPhysicalId | SF 内部 Display 标识 |
| `ui::LayerStack` | WMS 经 Transaction | `Layer.h:157`、`DisplayDevice.h:327` | 决定 Layer 归属哪个 Display |
| `BBinder token` | SF | `SurfaceFlinger.cpp:3346-3348` | 跨进程引用 Display |

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 Layer 与虚拟 Display 的创建销毁时序

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant D as HWC2 Display
    participant C as Hwc2 Composer
    participant HAL as Composer HAL
    SF->>HWC: allocateVirtualDisplay 行192
    HWC->>C: createVirtualDisplay 行211
    C->>HAL: IComposerClient createVirtualDisplay 行320
    HAL-->>C: VirtualDisplay 结构
    C-->>HWC: HWDisplayId 行330
    HWC->>HWC: make_unique HWC2 impl Display 行214 并登记 mDisplayData 行218
    SF->>HWC: createLayer 行248
    HWC->>D: hwcDisplay createLayer 行251
    D->>C: Composer createLayer 行129
    C->>HAL: IComposerClient createLayer 行351
    HAL-->>C: int64_t layer
    C-->>D: Layer handle 行358
    D->>D: make_shared impl Layer 与 mLayers emplace 行135 与 行136
    D-->>SF: shared_ptr HWC2 Layer
    SF->>D: 对象释放触发 Display 析构 行82
    D->>D: swap mLayers 并逐个 onOwningDisplayDestroyed 行90 与 行93
    D->>HAL: destroyLayer 行710 或 destroyVirtualDisplay 行106
```

**评述**：创建顺序是「HAL handle → HWC2 对象 → SF 容器」，销毁严格反向；`mLayers` 用 `swap` 而非直接遍历，是这段代码最容易被忽略的防迭代器失效设计。

### 3.2 热插拔状态流转

```mermaid
flowchart TD
    NONE["未连接"]
    PEND["事件入队 行2213"]
    CONN["CONNECTED 分支 行3328"]
    NEW["新建 DisplayDeviceState 行3336"]
    RECON["重建已有 display 行3351"]
    DISC["DISCONNECTED 分支 行3361"]
    REMOVE["移除 display 与 token 行3364 与 行3370"]
    CHG["processDisplayChangesLocked 行3373"]
    CLEAN["disconnectDisplay 擦映射 行643"]
    NONE --> PEND --> CONN
    CONN --> NEW --> CHG
    CONN --> RECON --> CHG
    PEND --> DISC --> REMOVE --> CHG
    REMOVE --> CLEAN --> NONE
    CHG --> NONE
```

**评述**：`HWComposer::onHotplugDisconnect`（`HWComposer.cpp:960-983`）只 `setConnected(false)`（`:974`），注释 `:971-979` 明确「清理交给 disconnectDisplay 经 SF 的 onHotplugReceived 回调」，因此状态图里断开路径有两步而非一步。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. HWC 侧 createLayer 和 setLayerBuffer 有什么本质区别？
**常考厂商**：华为 / 小米 / 字节
**考点**：立即调用 vs 命令队列
**答案**：`createLayer`（`AidlComposerHal.cpp:349-360`）直接调 `mAidlComposerClient->createLayer` 并同步拿到 handle（`:358`）；`setLayerBuffer`（`:676-686`）只调 `mWriter.setLayerBuffer`（`:683`）写队列，真正提交在 `AidlComposer::execute`（`:763-772`）。接口层面 `ComposerHal.h:124` 与 `:179` 也是这个分工。
**加分项 / 追问**：「为什么必须这样？」→ 属性命令需要目标 handle 先存在，且攒批能减少跨进程调用。

### Q2. 虚拟 Display 怎么创建，bufferSlotCount 是多少？
**常考厂商**：OPPO / vivo
**考点**：createVirtualDisplay
**答案**：`HWComposer::allocateVirtualDisplay`（`HWComposer.cpp:192-220`）先校验尺寸（`:194`、`:202`），再调 `mComposer->createVirtualDisplay`（`:210-211`）；AIDL 实现 `AidlComposerHal.cpp:314-333` 里 `bufferSlotCount = 1`（`:317`），返回 `VirtualDisplay` 后 `translate` 出 display 与 format（`:330-331`）。
**加分项 / 追问**：「为什么不是 kMaxLayerBufferCount？」→ 虚拟屏只有一个输出缓冲槽，Layer 才需要按 BufferQueue 槽数缓存。

### Q3. 题目说 destroyDisplay，本基线真的有吗？
**常考厂商**：腾讯 / 车厂
**考点**：命名校正
**答案**：**没有同名方法**。Composer 接口是 `destroyVirtualDisplay`（`ComposerHal.h:120`），只用于虚拟屏；物理屏析构不调 HAL 销毁，`HWC2.cpp:99-108` 的 PHYSICAL 分支只 `setVsyncEnabled(DISABLE)`，清理靠 `HWComposer::disconnectDisplay`（`HWComposer.cpp:643-657`）擦映射表。
**加分项 / 追问**：「主屏断开呢？」→ `HWComposer.cpp:962-963` 直接 FATAL，不允许。

### Q4. Layer 销毁顺序为什么是先摘 mLayers 再 destroyLayer？
**常考厂商**：字节 / 荣耀
**考点**：析构安全
**答案**：`HWC2.cpp:82-95` 的 Display 析构用 `std::swap(mLayers, destroyingLayers)`（`:90`）把容器换出再遍历，`:93` 逐个 `onOwningDisplayDestroyed`；后者在 `:705` 调 `mDisplay->onLayerDestroyed(mId)`（实现 `HWC2.cpp:140-142` 的 `mLayers.erase`），`:710` 才 `mComposer.destroyLayer`。注释 `:83-88` 明确这样做是为了避免遍历中删元素导致迭代器失效。
**加分项 / 追问**：「Display 已断开还要调 destroyLayer 吗？」→ 要，`HWC2.cpp:707-709` 注释说明会返回 error 但仍执行，因为可能有其它销毁原因。

### Q5. createLayer 的 bufferSlotCount 传什么？
**常考厂商**：小米 / 快手
**考点**：缓冲槽对齐
**答案**：`AidlComposerHal.cpp:352` 传 `kMaxLayerBufferCount`，定义是 `BufferQueue::NUM_BUFFER_SLOTS + 1`（`AidlComposerHal.h:250`、HIDL 侧 `HidlComposerHal.h:373`），注释说明「与 BufferQueue 最大槽数紧耦合，再为 SF 的 Planner 层缓存多加一个槽」；HIDL 侧 `HidlComposerHal.cpp:338` 同样传它。
**加分项 / 追问**：「为什么加 1？」→ 为 SurfaceFlinger 的 layer caching 特性预留。

### Q6. 物理 Display 与 HWC handle 怎么映射？
**常考厂商**：华为 / 大疆
**考点**：ID 映射
**答案**：`HWComposer::allocatePhysicalDisplay`（`HWComposer.cpp:222-236`）在 `:224` 把 `mPhysicalDisplayIdMap[hwcDisplayId] = displayId`，`:226-228` 首个屏记为 `mPrimaryHwcDisplayId`；正向 `toPhysicalDisplayId`（`:868-875`）查这张表，反向 `fromPhysicalDisplayId`（`:877-883`）从 `mDisplayData[displayId].hwcDisplay->getId()` 取回。
**加分项 / 追问**：「断开何时删映射？」→ `disconnectDisplay`（`:643-657`）的 `:648-649`，并在 `:654-656` 重置主屏 ID。

### Q7. 热插拔事件从 HAL 到 SF 完整走几步？
**常考厂商**：OPPO / 美团 / 车厂
**考点**：事件链
**答案**：`HWC2.h:68-69` 首次注册同步回调 → `SurfaceFlinger::onComposerHalHotplug`（`SurfaceFlinger.cpp:2202-2221`）入队 `mPendingHotplugEvents`（`:2213`）→ 主线程 `:2217` 立即处理 → `processDisplayHotplugEventsLocked`（`:3316-3377`）调 `HWComposer::onHotplug`（`:3319`）→ 按 CONNECTED/DISCONNECTED 建或删 `DisplayDeviceState`（`:3336`/`:3364`）→ `processDisplayChangesLocked`（`:3373`）。
**加分项 / 追问**：「回调在什么线程？」→ 常规 hwbinder 线程，`:2207-2211` 用 `ConditionalLock` 处理首次注册的主线程特例。

### Q8. layerStack 和 HWC handle 是一回事吗？
**常考厂商**：vivo / 荣耀
**考点**：两套标识
**答案**：不是。`ui::LayerStack` 是 SF 侧属性（`Layer.h:157`、`DisplayDevice.h:327`），由 WMS 经 `Transaction::setLayerStack`（`SurfaceComposerClient.cpp:1278`）设置，`SurfaceFlinger.cpp:3822` 用 `getOutputFilter` 与 `:3828` 的 `includesLayer` 决定 Layer 归属；`HWDisplayId` 是 HAL 分配的 handle（`HWComposer.cpp:210-211`），只用于调 HAL。
**加分项 / 追问**：「输入侧怎么用 layerStack？」→ `SurfaceFlinger.cpp:3951-3974` 的 `buildWindowInfos` 按 `display->getLayerStack()` 归并窗口信息。

### Q9. 热插拔断开时为什么只 setConnected false？
**常考厂商**：小米 / 车厂
**考点**：两阶段清理
**答案**：`HWComposer::onHotplugDisconnect`（`HWComposer.cpp:960-983`）在 `:973-975` 只置连接态，`:971-979` 注释说明「Display 稍后由 destroyDisplay 销毁，现在只标记断开；清理由 disconnectDisplay 经 SF 的 onHotplugReceived 回调完成」。这样 SF 的 Display 事务与 HWC 映射清理分两步，避免回调上下文里直接改容器。
**加分项 / 追问**：「disconnectDisplay 具体擦什么？」→ `:648` 擦 `mPhysicalDisplayIdMap`、`:649` 擦 `mDisplayData`、`:654-656` 重置主屏 ID。

### Q10. DisplayDevice 销毁有什么约束？
**常考厂商**：字节 / 车厂
**考点**：线程约束
**答案**：`DisplayDevice.h:76-77` 注释「Must be destroyed on the main thread because it may call into HWComposer」，因为析构链会经 `getCompositionDisplay()`（`:79-81`）与 `HWC2::Display` 走到 `mComposer.destroyVirtualDisplay`（`HWC2.cpp:106`）。`SurfaceFlinger.cpp:3386-3392` 的 `DisplayDeviceCreationArgs` 把 HWComposer 注入其中。
**加分项 / 追问**：「虚拟屏和物理屏析构的 HAL 调用一样吗？」→ 不一样，虚拟屏调 `destroyVirtualDisplay`，物理屏只关 VSYNC。

---

## 5. 新手阅读指引

### 第 1 阶段：鸟瞰

#### 第 1 步：认清 handle 与三层对象
- **读什么**：`ComposerHal.h:71-79`、`:110-125`；`HWComposer.h:468-494`；本文 1.5 校正表。
- **为什么读**：先分清「HAL 数字句柄」与「SF 侧 C++ 对象」两套东西。
- **答案要点**：`Display`/`Layer` 是 V2_1 数值别名；`DisplayData::hwcDisplay` 是 HWC2 Display；`mDisplayData` 按 HalDisplayId 索引。
- **自测**：本基线有没有 `destroyDisplay` 方法？

### 第 2 阶段：创建主链

#### 第 2 步：读 AIDL 侧四个生命周期方法
- **读什么**：`AidlComposerHal.cpp:304-370`；`IComposerClient.aidl:109`、`:133`、`:145`、`:158`、`:397`。
- **为什么读**：两轨里 AIDL 更直白，先建立基准。
- **答案要点**：createVirtualDisplay 返回结构、createLayer 返回 int64、destroy 都是同步调用，acceptDisplayChanges 写队列作对照。
- **自测**：`PixelFormat*` 为什么是输入输出参数？

#### 第 3 步：读 HWC2 Display 与 HWComposer 的包装
- **读什么**：`HWC2.cpp:75-80`、`:121-142`；`HWComposer.cpp:192-236`、`:248-257`。
- **为什么读**：把「handle → C++ 对象 → SF 容器」串起来。
- **答案要点**：`allocateVirtualDisplay` 校验尺寸后拿 handle 再构造 impl Display；`createLayer` 三次转发后 `mLayers.emplace`。
- **自测**：物理屏与虚拟屏的构造参数差在哪？

### 第 3 阶段：销毁与热插拔

#### 第 4 步：读析构链与 disconnectDisplay
- **读什么**：`HWC2.cpp:82-118`、`:140-142`、`:695-718`；`HWComposer.cpp:643-657`、`:960-983`。
- **为什么读**：销毁顺序与两阶段清理是高频考点。
- **答案要点**：swap mLayers 防迭代器失效；PHYSICAL 只关 VSYNC；主屏禁断；断开只置连接态。
- **自测**：为什么 Display 已断开仍要调 `destroyLayer`？

#### 第 5 步：读热插拔事务与 layerStack 映射
- **读什么**：`SurfaceFlinger.cpp:2202-2221`、`:3316-3377`、`:3816-3852`、`:3951-3974`；`Layer.h:157`、`DisplayDevice.h:327-329`。
- **为什么读**：把事件链与「哪个 Layer 上哪块屏」补完。
- **答案要点**：入队 → onHotplug → 新建/重建/移除 → processDisplayChangesLocked；layerStack 由 WMS 设定，与 HWDisplayId 是两套标识。
- **自测**：镜像多屏时输入目标怎么选？

### 第 4 阶段：动手验证

```bash
adb shell logcat -d | grep -iE "Connecting HAL display|Disconnecting HAL display|Creating display|Removing display"
adb shell dumpsys SurfaceFlinger --list
adb shell dumpsys SurfaceFlinger --display-id
```

- **自测**：外接屏拔掉时，日志里先出现 `Disconnecting HAL display`（`SurfaceFlinger.cpp:2205`）还是 `Removing display`（`:3362`）？
- **注意**：`dumpsys SurfaceFlinger` 参数随版本变化，以设备实测为准，不可用时退回全文检索。

---

## 6. 边界说明

### 深入分析（强耦合的 Native/跨进程环节）

- **HAL 服务端如何分配 handle**：`IComposerClient.aidl:109` 的 `long createLayer` 与 `:133` 的 `VirtualDisplay createVirtualDisplay` 之后，服务端如何建硬件 layer、如何与 DRM KMS plane 对应，属厂商 HAL 与内核实现，本专题只描述 SF 侧调用点与出参语义，不猜测内部实现。
- **热插拔事件源头**：`HWComposer.cpp:134-141` 的 `onHotplug` 由 `ComposerCallback` 触发，回调的 Binder 线程与 `SCHED_FIFO, 2`（`AidlComposerHal.cpp:288`、`HidlComposerHal.cpp:262`）属 Binder 机制边界，只描述作用。
- **WMS 到 SF 的 Transaction 链路**：`SurfaceComposerClient.cpp:1278` 与 `:1979` 之后跨进程提交属性的细节属 Binder 事务边界；Java 侧 WMS 调用点**需核实**。
- **IMS 输入窗口信息**：`SurfaceFlinger.cpp:3951-3974` 之后的 InputDispatcher 消费过程属 input 子系统，本专题只给产出点。

### 简要说明（弱相关）

- 每帧 validate 与 present 如何决定层合成方式，见 `sf/05_composition`。
- VSync 与刷新率策略见 `sf/03_vsync_sync`；BufferQueue 与 fence 语义见 `sf/04_buffer_queue`。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 Layer 与 Display 生命周期"]
    SF["SurfaceFlinger Display 事务"]
    WMS["WMS layerStack 与窗口层级"]
    IMS["InputManagerService 输入分发"]
    AMS["AMS 与 Activity 显示策略"]
    HWC["HWComposer 与 HWC2 Display"]
    HAL["Composer HAL AIDL 或 HIDL"]
    SELF -->|热插拔事务 行3316| SF
    SF -->|消费 layerStack 与 Transaction| WMS
    SF -->|buildWindowInfos 行3951| IMS
    WMS -->|经 WMS 间接影响| AMS
    SELF -->|createLayer 与 allocatePhysicalDisplay| HWC
    HWC -->|createLayer 与 destroyLayer| HAL
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger | `SurfaceFlinger.cpp:3316-3377` 热插拔事务、`:3386-3402` DisplayDevice 装配 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | Display 状态机、Layer 归属、帧循环 |
| WindowManagerService | `Transaction::setLayerStack` 与 `setDisplayLayerStack` | `frameworks/native/libs/gui/SurfaceComposerClient.cpp:1278`、`:1979` | 决定 Layer 属于哪块屏 |
| InputManagerService | `buildWindowInfos`（`SurfaceFlinger.cpp:3951-3974`）按 layerStack 归并窗口信息 | `SurfaceFlinger.cpp:3956`、`DisplayDevice.h:117` | 输入目标 display 判定 |
| AMS 与 ATMS | 不直接调用 HWC；经 WMS 多屏策略间接影响 Layer 归属，Java 侧调用点**需核实** | 方法级描述，见 7.3 | Activity 生命周期与显示归属 |
| HWComposer 与 HWC2 | `HWComposer.cpp:192-236`、`:248-257`；`HWC2.cpp:82-142` | `DisplayHardware/HWComposer.cpp`、`HWC2.cpp` | handle 映射、C++ 对象包装、析构 |
| Composer HAL | `ComposerHal.h:118-125` 生命周期接口 | `AidlComposerHal.cpp:314-370`、`HidlComposerHal.cpp:288-354` | 分配与释放硬件 handle |

### 7.3 逐模块业务说明

**SurfaceFlinger（生命周期编排者）**：`SurfaceFlinger.cpp:3316-3377` 把热插拔事件变成 `DisplayDeviceState` 的新建、重建与移除，`:3392` 的 `DisplayDeviceCreationArgs` 完成对象装配；`:3816-3852` 按 `getOutputFilter` 决定 Layer 进哪个 Output。业务边界：SF 管「什么时候建、归哪块屏」，不分配 HAL handle。

**WMS（layerStack 源头）**：通过 `SurfaceComposerClient.cpp:1278` 与 `:1979` 设置 Layer 与 Display 的 layerStack；SF 在 `SurfaceFlinger.cpp:3477` 应用到 display、`:3822-3828` 用于归属过滤。业务边界：WMS 管属性，HWC 只拿到已确定归属的 Layer 列表。

**IMS（输入目标消费者）**：`SurfaceFlinger.cpp:3951-3974` 以 `display->getLayerStack()`（`:3956`）为键归并 `DisplayDevice::InputInfo`，`:3964-3973` 处理镜像多屏的 `receivesInput` 优先级。业务边界：IMS 消费 SF 产出的窗口信息，与 HWC handle 无直接关系。

**AMS 与 ATMS（间接）**：本基线 HWC/SF 生命周期源码中无 AMS 直接调用点；AMS 决定 Activity 与任务栈，落到哪块屏由 WMS 多屏策略表达再经 Transaction 变成 layerStack。**Java 侧调用链需核实**，不编造行号。

**HWComposer 与 Composer HAL（上下游）**：`HWComposer.cpp:192-236` 把 HAL handle 包成 `HWC2::impl::Display` 并登记 `mDisplayData`，`HWC2.cpp:82-142` 负责 C++ 对象析构顺序；HAL 只负责分配与释放 `HWDisplayId` 与 `HWLayerId`。业务边界：句柄归 HAL，对象生命周期归 SF。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点

1. **「有 destroyDisplay」——错**：本基线是 `destroyVirtualDisplay`（`ComposerHal.h:120`）与 `disconnectDisplay`（`HWComposer.cpp:643`）。
2. **「断开即销毁」——错**：`HWComposer.cpp:971-979` 明确只置连接态，清理延后。
3. **「createLayer 走命令队列」——错**：`AidlComposerHal.cpp:351` 直接调 client，只有 setLayerXxx 攒批。
4. **「layerStack 是 HWC 概念」——错**：是 SF 侧属性（`Layer.h:157`、`DisplayDevice.h:327`），由 WMS 设定。
5. **「物理屏析构会调 HAL 销毁」——错**：`HWC2.cpp:100-103` 只关 VSYNC。

### 8.2 调试入口

```bash
adb shell logcat -d | grep -iE "Connecting HAL display|Disconnecting HAL display|Creating display|Removing display"
adb shell logcat -d -s HwcComposer | grep -iE "createLayer failed|createVirtualDisplay failed|destroyLayer"
adb shell dumpsys SurfaceFlinger --list
```

对应源码：`SurfaceFlinger.cpp:2205`、`:3334`、`:3362`、`AidlComposerHal.cpp:354`、`:326`、`HWC2.cpp:712`。

### 8.3 版本差异（本基线现状）

- **AIDL 出参结构化**：`VirtualDisplay`（`AidlComposerHal.cpp:318`）一次带回 display 与 format，HIDL 仍用回调写回 `tmpDisplay`/`tmpFormat`（`HidlComposerHal.cpp:296-305`）。
- **HIDL 保留 2.2 分支**：`createVirtualDisplay_2_2`（`HidlComposerHal.cpp:293`）与 `createVirtualDisplay`（`:308`）并存，AIDL 无版本分支。
- **MTK 定制**：`SurfaceFlinger.cpp:916-924` 的 `MTK_SF_HWC_VDS_SUPPORT` 决定虚拟屏是否交给 HWC 合成；`HWComposer.cpp:128-133` 的 `MTK_SF_UPDATE_DISPLAY_CAP` 影响能力刷新，均不改生命周期主链。

### 8.4 面试陷阱与衔接

- 问「createLayer 与 setLayerBuffer 区别」→ 答「立即调用拿 handle」对「写队列攒批」，并给 `AidlComposerHal.cpp:351` 与 `:683`。
- 问「destroyDisplay」→ 先纠正命名，再答虚拟屏与物理屏两条销毁路径。
- 问「热插拔」→ 答「入队 → onHotplug → 事务 → 两阶段清理」，能引出 `ConditionalLock` 与 `disconnectDisplay` 是加分项。
- 专题衔接：启动与三层抽象见 `hwc/01_architecture`；HAL 接口与命令序列化见 `hwc/02_composer_hal`；合成协商见 `sf/05_composition`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把 Display 与 Layer 生命周期从「记住函数名」练成「讲得出顺序」：先用 ZPD 定位对 handle、三层对象与析构链的掌握程度，再走费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到新场景。每处卡壳都回到本文行号补源码证据。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 C++ 对象有构造与析构，知道资源要在析构时释放 | 能说出「创建与销毁顺序应该相反」 | 答不出回看 1.4 生命周期总图 |
| 最近发展区（借力可学会） | Display/Layer 是 HAL 数字句柄、生命周期方法立即调用不走命令队列、`bufferSlotCount` 与 BufferQueue 对齐、`swap(mLayers)` 析构链、物理屏与虚拟屏销毁分支、热插拔两阶段清理与 layerStack 映射 | 借助 2.1-2.6 的代码锚点，能复述「HAL 分配 handle → 包 `HWC2::impl` 对象 → 存 `mDisplayData`/`mLayers` → 析构先摘链再释放 handle」 | 先看 2.2/2.3/2.4 → 合上文档口述 → 只在不顺处回看对应行号 |
| 超出当前区（暂不要求） | HAL 服务端如何建硬件 layer、DRM KMS plane 对应关系、Binder 线程调度细节 | 知道属于厂商 HAL 与内核边界即可 | 读第 6 章边界说明，不猜测服务端内部 |

**先行组织者（读前 30 秒）**：把 HWC 的 Display 和 Layer 想成「物业发的门牌号」——真正管房子的是 HAL，SF 拿到的只是号码；建房子时先让物业发号，再在 SF 这边建台账；拆房子时先把台账划掉、逐户通知（`onOwningDisplayDestroyed`），最后才让物业注销号码；退租（断开）时只贴「暂停营业」标签，真正清台账是后面的事。

**本专题 3 个代码锚点（记住这 3 处，生命周期就散不了）**：
1. `AidlComposerHal.cpp:349-360` 与 `:362-370`：`createLayer`/`destroyLayer` 直接调 client，与旁边 `:345` 写 Writer 的 `acceptDisplayChanges` 形成对照。
2. `HWC2.cpp:82-118` 的 `Display::~Display()`：`行 90` swap `mLayers`、`行 93` 通知 Layer、`行 99-112` 按物理/虚拟分支。
3. `HWComposer.cpp:643-657` 的 `disconnectDisplay`：擦两表并在 `:654-656` 重置主屏 ID。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 handle、Composer、BufferQueue 这些词，讲清「一块屏和它上面的每一层是怎么建出来又怎么拆掉的」。

**我的 30 秒人话版**：
> 底层显示服务给每块屏、每一层发一个数字编号，SF 自己不造这些编号。要建一块虚拟屏或一层画面，SF 立刻让底层发号，拿到号后在本地登记：屏记在设备账本里，层记在这块屏的层列表里。拆掉时顺序反过来——先把层从列表里摘掉、通知每个层「你所属的屏没了」，再让底层注销编号。物理屏和虚拟屏收尾不一样：虚拟屏要通知底层销毁，物理屏只关一下同步信号；物理屏断开也只是先记「断开」，真正清账等后面统一做。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么造层不能像设属性那样攒着一起发 | `AidlComposerHal.cpp:351` 直接调 `mAidlComposerClient->createLayer`，而 `:345` 的 `acceptDisplayChanges` 只写 Writer | 属性命令需要目标 handle 先存在，所以生命周期方法必须立即同步调用 |
| 层能缓存多少块画布由谁定 | `AidlComposerHal.cpp:352` 传 `kMaxLayerBufferCount`（`AidlComposerHal.h:250`、`HidlComposerHal.h:373` 为 `BufferQueue::NUM_BUFFER_SLOTS + 1`） | 与 BufferQueue 最大槽数对齐，多出的 1 个给 layer caching 预留 |
| 为什么析构里要 swap 一份局部容器 | `HWC2.cpp:89-93` 先 `std::swap(mLayers, destroyingLayers)` 再遍历调 `onOwningDisplayDestroyed` | 回调里会 `mLayers.erase`，直接遍历会迭代器失效 |

**本轮过关标准**：合上文档，能用「发号 + 台账 + 先摘链后注销 + 物理虚拟两分支」讲清创建与销毁，并说出「为什么断开不等于销毁」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：本基线到底有没有 `destroyDisplay` 这个方法？
   - **答**：没有同名方法。HAL 接口只有 `destroyVirtualDisplay` 管虚拟屏；物理屏析构不调 HAL 销毁，清理走 `HWComposer::disconnectDisplay`。
   - **源码证据**：`ComposerHal.h:120`、`HWC2.cpp:99-108` 的 PHYSICAL 分支只 `setVsyncEnabled(DISABLE)`、`HWComposer.cpp:643-657`。
2. **追问**：Layer 销毁为什么先 `onLayerDestroyed` 再 `destroyLayer`，反过来不行吗？
   - **答**：先摘 `mLayers` 再让 HAL 释放，避免回调中以「仍在表里」的层去访问已释放 handle；`HWC2.cpp:707-709` 还说明 Display 已断开时仍要调 `destroyLayer`。
   - **源码证据**：`HWC2.cpp:705` 调 `mDisplay->onLayerDestroyed(mId)`（实现 `HWC2.cpp:140-142` 的 `mLayers.erase`），`行 710` 才调 `mComposer.destroyLayer`。
3. **追问**：`layerStack` 和 HWC 的 `HWDisplayId` 是同一套标识吗？
   - **答**：不是。`layerStack` 是 SF 侧属性，由 WMS 经 Transaction 设置，用来决定 Layer 归属哪块屏；`HWDisplayId` 是 HAL 分配的号码，只用于调 HAL。
   - **源码证据**：`Layer.h:157`、`DisplayDevice.h:327`、`SurfaceFlinger.cpp:3822` 与 `:3828` 的 `includesLayer`、`HWComposer.cpp:210-211`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「断开连接就立刻销毁 Display」→ 错。`HWComposer.cpp:960-983` 的 `onHotplugDisconnect` 只 `setConnected(false)`，清理延后到 SF 回调。
- **反例 2**：「`createLayer` 也走命令队列」→ 错。`AidlComposerHal.cpp:351` 直接调 client，只有 setLayerXxx 攒批。
- **反例 3**：「主屏也能断开后重建」→ 错。`HWComposer.cpp:962-963` 对主屏 `LOG_ALWAYS_FATAL_IF`。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 把创建顺序说成「先建 C++ 对象再找 HAL 要号」→ 回看 1.4 与 2.2。
2. 说不出物理屏与虚拟屏析构分支的差异 → 回看 2.4 与 `HWC2.cpp:99-112`。
3. 解释不了 `bufferSlotCount` 为什么是 `NUM_BUFFER_SLOTS + 1` → 回看 Q5 与 `AidlComposerHal.h:250`。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清生命周期，并能把「HAL 发号、对象析构只收尾」的职责划分迁移到虚拟屏与物理屏两条路径的对比。

**三句话压缩版**：
1. **是什么**：HWC 侧 Display 与 Layer 是 HAL 分配的数字句柄，SF 用 `HWC2::Display`/`HWC2::Layer` 包成对象并存进 `mDisplayData` 与 `mLayers`。
2. **怎么走**：创建时 `HWComposer.cpp:192-236` 调 `createVirtualDisplay` 或登记物理 handle，`createLayer` 经 `HWC2.cpp:127-138` 入表；销毁时 `HWC2.cpp:82-118` 先 swap 并逐个 `onOwningDisplayDestroyed`（`行 93`），虚拟屏 `行 106` 调 `destroyVirtualDisplay`，物理屏 `行 101` 只关 VSYNC 并由 `disconnectDisplay` 清表。
3. **为什么/边界**：生命周期立即调用保证 handle 先存在；析构反向摘链防野句柄；HAL 服务端分配与驱动映射属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左边画 `Composer HAL` 发号口，箭头指向 `HWC2::impl::Display`（标 `行 214`）与 `impl::Layer`（标 `HWC2.cpp:135`），再把两者放进 `mDisplayData`/`mLayers` 大框；右边画析构箭头：`~Display`（`行 82`）→ `swap mLayers`（`行 90`）→ `onOwningDisplayDestroyed`（`行 93`）→ `destroyLayer`（`行 710`）→ 分叉「PHYSICAL 关 VSYNC（`行 101`）/ VIRTUAL destroyVirtualDisplay（`行 106`）」→ `disconnectDisplay`（`HWComposer.cpp:643`）；底部补一条热插拔箭头：入队 `行 2213` → `processDisplayHotplugEventsLocked`（`行 3316`）→ 新建/重建/移除 → `行 3373`。

**迁移题（换场景仍用同一框架）**：
- 问题：虚拟屏与物理屏都走 `HWC2::impl::Display`，为什么销毁路径差这么多？把同一「谁分配、谁释放」框架用到两者对比。
- 参考思路：虚拟屏由 SF 主动请求创建、HAL 专门有 `destroyVirtualDisplay` 对称释放（`AidlComposerHal.cpp:314-342`）；物理屏由热插拔事件推上来，HAL 没有销毁物理屏的接口，SF 只能在断开后擦映射表（`HWComposer.cpp:648-649`），因此析构只关 VSYNC。
- **参考思路的正确性提示**：该结论基于本基线源码实测，跨基线时需核实是否存在新的物理屏销毁接口。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「HAL 发号 → 对象入表 → 析构摘链 → 释放 handle」全链并标出 `行 90`、`行 93`、`行 106`。
2. 解释热插拔断开为什么要「先置连接态、后清映射表」两步。
3. 给定「外接屏退出后句柄仍被访问导致崩溃」，从销毁顺序、`mPhysicalDisplayIdMap` 清理、主屏保护三方面给出排查顺序。

**回到原文补课路径**：
- 创建主链：回看 2.1-2.3 与第 3 章时序图。
- 析构与断开：回看 2.4、2.5。
- 热插拔与 layerStack：回看 2.6。
- 面试巩固：回看第 4 章 Q1-Q10 与第 8 章易错点；上下游读 `hwc/01_architecture`、`hwc/02_composer_hal`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
