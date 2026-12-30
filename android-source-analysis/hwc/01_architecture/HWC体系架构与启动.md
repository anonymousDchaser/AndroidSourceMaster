# HWC 体系架构与启动（功能 01）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `sed` 取得。
> 源码基线为 Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。代码片段首行注释用「相对 AOSP 根路径 + 行号区间」，完整绝对路径示例：`源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`。
> 核心文件：`SurfaceFlinger.cpp`、`SurfaceFlingerDefaultFactory.cpp`、`DisplayHardware/HWComposer.cpp`、`HWComposer.h`、`ComposerHal.cpp`、`ComposerHal.h`、`AidlComposerHal.cpp`、`HidlComposerHal.cpp`、`HWC2.h`、`DisplayDevice.h`、`CompositionEngine/include/compositionengine/Output.h`。
> 一句话摘要：HWC 是「SF 侧 HWComposer 封装 + Hwc2 Composer 抽象接口 + 独立进程 Composer HAL」三层软件边界；启动时 `Composer::create` 判定 AIDL 或 HIDL，注册回调时 HAL 同步上报物理屏，SF 据此建立 DisplayDevice 与 HWC handle 映射。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

完整链路：**App → BufferQueue → SurfaceFlinger → DisplayDevice 与 compositionengine Output → HWComposer → Hwc2 Composer → Composer HAL → DRM KMS → Panel**。

- **HWComposer** 是 SF 进程内封装，`HWComposer.h:76` 为抽象基类、`:300` 为 `class HWComposer final`，掌管 `mDisplayData`、ID 映射、能力集合与 fence。
- **Hwc2 Composer** 是纯虚 HAL 接口（`ComposerHal.h:87`，`:91` 纯虚析构），SF 对 HAL 的所有调用都经过它。
- **Composer HAL** 是独立进程服务；`ComposerHal.cpp:21-22` 双 include 两套实现头，`hardware/interfaces/graphics/composer/` 实测有 `2.1 2.2 2.3 2.4 aidl` 五个目录。
- **DRM KMS 与 Panel** 属厂商 HAL 与内核驱动，只描述接口作用与上层调用点，见第 6 章。

分工是「策略在上、能力在下」：SF 决定哪些层 GPU 合成、哪些交硬件，HAL 决定硬件能否叠、何时刷。

### 1.2 为什么（Why）——6 个设计要点

1. **硬件叠合省电省带宽**：每帧 `validateDisplay` 与 `presentDisplay` 两次握手（`ComposerHal.h:170-171`、`:149`），Device 层不经 GPU 全屏读写。
2. **能力必须先问后做**：`HWComposer::setCallback`（`HWComposer.cpp:96-105`）第一步 `loadCapabilities()`（`:97`），后者在 `:985-991` 调 `mComposer->getCapabilities()` 填 `mCapabilities`。
3. **HAL 进程隔离**：`ComposerHal.h:87` 纯虚接口 + `ComposerHal.cpp:28-34` 返回 `unique_ptr<Composer>`，SF 只依赖抽象。
4. **双轨兼容**：`ComposerHal.cpp:29-33` 以 `AidlComposer::isDeclared` 为唯一判定，命中 AIDL、否则 HIDL。
5. **初始物理屏靠同步回调**：`HWC2.h:65-69` 注释明确「首次注册 callback 时 `onComposerHalHotplug` 会在调用线程立即被调用」，故 `SurfaceFlinger.cpp:911` 之后 `:927` 就能拿到主屏。
6. **命令批量提交**：`ComposerHal.h:110-115` 定义 `resetCommands` 与 `executeCommands`，多数 `setLayerXxx` 只写队列，validate 与 present 才刷出。

### 1.3 怎么做（How）

一句话：**构造期读 `debug.sf.hwc_service_name` → 工厂创建 impl HWComposer → 委托 `Hwc2::Composer::create` 选轨 → `setCallback` 加载能力并注册回调 → HAL 同步上报主屏 → SF 入队 HotplugEvent 并立即处理 → 建立三层显示对象**。详见第 2、3、7 章。

### 1.4 图形栈架构总图

```mermaid
graph TD
    APP["App 与 SurfaceControl"]
    BQ["BufferQueue 缓冲队列"]
    SF["SurfaceFlinger 合成编排"]
    DD["DisplayDevice 显示设备"]
    CE["compositionengine Output 与 Display"]
    HWC["HWComposer 封装层"]
    CH["Hwc2 Composer 抽象接口"]
    HAL["Composer HAL AIDL 或 HIDL"]
    DRM["DRM KMS 内核显示驱动"]
    PANEL["Panel 屏幕"]
    APP --> BQ --> SF --> DD --> CE --> HWC --> CH --> HAL --> DRM --> PANEL
```

**评述**：`HWC → CH → HAL` 是同进程内两次接口跳转，只有 `HAL → DRM` 是跨进程边界。DisplayData 在 HWComposer，能力协商在 Composer，像素叠合在 HAL——排障时先分清是哪一层。

### 1.5 三层抽象对照

| 层次 | 代表类 | 定义位置 | 负责 |
|---|---|---|---|
| SF 显示设备 | `DisplayDevice` | `DisplayDevice.h:68`、`:269` | `mCompositionDisplay`、layerStack（`:327`）、receivesInput（`:117`） |
| 合成输出 | `Output` 与 `Display` | `Output.h:64`、`Display.h:35`、`impl/Display.h:47` | 输出层列表、`includesLayer`（`Output.h:232`） |
| HWC 句柄 | `HWC2::Display` | `HWC2.h:85`、`:187`、`HWComposer.h:469` | HWDisplayId、mLayers、每层 fence |
| HAL 接口 | `Hwc2::Composer` | `ComposerHal.h:87`、`HWComposer.h:496` | 纯虚方法集合 |

```mermaid
graph LR
    SFD["SF 侧 DisplayDevice"]
    CEO["合成侧 compositionengine Display 继承 Output"]
    HALD["HWC 侧 HWC2 Display 句柄"]
    IDMAP["HalDisplayId 与 HWDisplayId 映射"]
    SFD -->|getCompositionDisplay 行79| CEO
    CEO -->|HWComposer createLayer 行248| HALD
    HALD --> IDMAP
```

**评述**：SF 里「一个 Display」在三处各有一份状态，热插拔要依次处理，漏一层就黑屏或句柄悬空。`DisplayDevice.h:76-77` 还注明必须在主线程销毁，因为它会回调进 HWComposer。

---

## 2. 核心代码剖析

### 2.1 知识点一：SF init 创建并注册 HWComposer

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 900-938 已实测
    mCompositionEngine->setTimeStats(mTimeStats);                                    // 行 909
    mCompositionEngine->setHwComposer(getFactory().createHWComposer(mHwcServiceName)); // 行 910
    mCompositionEngine->getHwComposer().setCallback(*this);                          // 行 911
    ClientCache::getInstance().setRenderEngine(&getRenderEngine());
#ifdef MTK_SF_HWC_VDS_SUPPORT                                                       // 行 916
    if (mDefaultUseHWCToComposeVirtualDisplay || mOvlOnlyForWifiDisplay) {
        enableHalVirtualDisplays(true);
    }
#else
    if (base::GetBoolProperty("debug.sf.enable_hwc_vds"s, false)) {
        enableHalVirtualDisplays(true);
    }
#endif
    // Process any initial hotplug and resulting display changes.
    processDisplayHotplugEventsLocked();                                             // 行 927
    const auto display = getDefaultDisplayDeviceLocked();
    LOG_ALWAYS_FATAL_IF(!display, "Missing primary display after registering composer callback."); // 行 929
    const auto displayId = display->getPhysicalId();
    LOG_ALWAYS_FATAL_IF(!getHwComposer().isConnected(displayId),
                        "Primary display is disconnected.");                          // 行 931-932
    mDrawingState = mCurrentState;
    initializeDisplays();                                                            // 行 938
```

**讲解**：`行 910` 是唯一装配入口，把 HAL 加载推迟到工厂；`行 911` 把 SF 作为 `HWC2::ComposerCallback` 注册，注册动作同步触发主屏上报；`行 927` 消费初始事件；`行 929-932` 两条 `LOG_ALWAYS_FATAL_IF` 强校验主屏存在且已连接，说明 SF 不允许无主屏启动。`行 916-924` 是本基线 MTK 定制点：定义 `MTK_SF_HWC_VDS_SUPPORT` 时用厂商开关决定 HWC 是否合成虚拟屏，否则退回 AOSP 属性。前一步是 RenderEngine 初始化，后一步 `initializeDisplays`（`行 938`）。

```mermaid
flowchart TD
    INIT["SurfaceFlinger init 行900"]
    CREATE["createHWComposer 行910"]
    CB["setCallback 行911"]
    CAP["loadCapabilities 与 loadLayerMetadataSupport"]
    HOT["HAL 同步上报主屏 CONNECTED"]
    PROC["processDisplayHotplugEventsLocked 行927"]
    CHECK["主屏强校验 行929 与 行931"]
    DISP["initializeDisplays 行938"]
    INIT --> CREATE --> CB --> CAP --> HOT --> PROC --> CHECK --> DISP
```

### 2.2 知识点二：工厂与委托构造

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlingerDefaultFactory.cpp 行 44-51 已实测
namespace android::surfaceflinger {
DefaultFactory::~DefaultFactory() = default;
std::unique_ptr<HWComposer> DefaultFactory::createHWComposer(const std::string& serviceName) { // 行 49
    return std::make_unique<android::impl::HWComposer>(serviceName);                        // 行 50
}
} // namespace

// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 83-94 已实测
HWComposer::HWComposer(std::unique_ptr<Hwc2::Composer> composer)                              // 行 83
      : mComposer(std::move(composer)),
        mMaxVirtualDisplayDimension(static_cast<size_t>(sysprop::max_virtual_display_dimension(0))),
        mUpdateDeviceProductInfoOnHotplugReconnect(
                sysprop::update_device_product_info_on_hotplug_reconnect(false)) {}
HWComposer::HWComposer(const std::string& composerServiceName)                               // 行 89
      : HWComposer(Hwc2::Composer::create(composerServiceName)) {}                          // 行 90
HWComposer::~HWComposer() {
    mDisplayData.clear();                                                                   // 行 93
}
```

**讲解**：`SurfaceFlingerFactory.h:75` 声明纯虚工厂接口，`DefaultFactory.cpp:49-51` 只做 `make_unique<android::impl::HWComposer>`；返回基类指针而实际对象是 `HWComposer.h:300` 的 final 实现。`HWComposer.cpp:89-90` 是委托构造，把服务名直接交给 `Hwc2::Composer::create`；`行 83` 的实体构造接收已建好的 Composer，并从 sysprop 读虚拟屏最大尺寸与热插拔重连策略。析构 `行 93` 只清 `mDisplayData`，`mComposer` 由 unique_ptr 自动释放。

**服务名实测**：`SurfaceFlinger.cpp:381` 为 `mHwcServiceName(base::GetProperty("debug.sf.hwc_service_name"s, "default"s))`，`:387` 打印 `Using HWComposer service`。构造期读取，改属性需重启 SF。

| 环节 | 类/方法 | 行号 |
|---|---|---|
| 属性读取 | `SurfaceFlinger` 初始化列表 | `SurfaceFlinger.cpp:381` |
| 工厂接口 | `createHWComposer` | `SurfaceFlingerFactory.h:75` |
| 默认实现 | `DefaultFactory::createHWComposer` | `SurfaceFlingerDefaultFactory.cpp:49-51` |
| 委托构造 | `HWComposer` 字符串版 | `HWComposer.cpp:89-90` |
| 实体构造 | `HWComposer` unique_ptr 版 | `HWComposer.cpp:83-87` |

### 2.3 知识点三：AIDL 与 HIDL 加载判定的唯一现场

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.cpp 行 16-36 已实测
#undef LOG_TAG                                                                    // 行 17
#define LOG_TAG "HwcComposer"
#define ATRACE_TAG ATRACE_TAG_GRAPHICS
#include "AidlComposerHal.h"                                                      // 行 21
#include "HidlComposerHal.h"                                                      // 行 22
namespace android::Hwc2 {                                                         // 行 24
Composer::~Composer() = default;                                                  // 行 26
std::unique_ptr<Composer> Composer::create(const std::string& serviceName) {       // 行 28
    if (AidlComposer::isDeclared(serviceName)) {                                  // 行 29
        return std::make_unique<AidlComposer>(serviceName);                        // 行 30
    }
    return std::make_unique<HidlComposer>(serviceName);                            // 行 33
}
} // namespace android::Hwc2                                                      // 行 36
```

**讲解**：这个文件只有 36 行，却是双轨架构的核心。`行 21-22` 保证编译期双轨并存；`行 28` 是 `ComposerHal.h:89` 静态工厂的唯一实现；`行 29` 询问 servicemanager「AIDL composer3 实例是否已声明」，命中 `:30` 构造 `AidlComposer`，否则 `:33` 构造 `HidlComposer`。**运行期只选一条轨道**。

判定细节：`AidlComposerHal.cpp:210-216` 拼出 `AidlIComposer::descriptor + "/" + serviceName` 并调 `AServiceManager_isDeclared`；命中后 `:218-233` 用 `AServiceManager_waitForService` 与 `IComposer::fromBinder` 拿服务，`:227` 调 `createClient`，`:232` 打印 `Loaded AIDL composer3 HAL service`。未命中则 `HidlComposerHal.cpp:190-215` 走 `V2_1::IComposer::getService` 并按 2.4 / 2.3 / 2.1 逐级 `castFrom`。

| 判定 | 构造对象 | 绑定方式 | 行号 |
|---|---|---|---|
| AIDL 已声明 | `AidlComposer` | AServiceManager 与 Binder NDK | `ComposerHal.cpp:30`、`AidlComposerHal.cpp:214-233` |
| 未声明 | `HidlComposer` | getService 与 castFrom | `ComposerHal.cpp:33`、`HidlComposerHal.cpp:190-215` |

```mermaid
flowchart TD
    START["HWComposer 字符串构造 行89"]
    CREATE["Hwc2 Composer create 行28"]
    DECL["AidlComposer isDeclared 行29"]
    ASM["AServiceManager_isDeclared 行215"]
    AIDL["make_unique AidlComposer 行30"]
    HIDL["make_unique HidlComposer 行33"]
    AC["fromBinder 与 createClient 行220 与 行227"]
    HC["getService 与 castFrom 行191 与 行197"]
    START --> CREATE --> DECL --> ASM
    ASM -->|已声明| AIDL --> AC
    ASM -->|未声明| HIDL --> HC
```

**易错**：`AidlComposerHal.cpp:228` 在 `createClient` 失败时打印 `fallback to HIDL`，但该分支用 `LOG_ALWAYS_FATAL`，**并不真回退**；真正回退只在 `isDeclared` 阶段。

### 2.4 知识点四：setCallback 与初始物理 Display 枚举

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 96-105 已实测
void HWComposer::setCallback(HWC2::ComposerCallback& callback) {                    // 行 96
    loadCapabilities();                                                             // 行 97
    loadLayerMetadataSupport();                                                     // 行 98
    if (mRegisteredCallback) {
        ALOGW("Callback already registered. Ignored extra registration attempt.");
        return;
    }
    mRegisteredCallback = true;                                                     // 行 102
    mComposer->registerCallback(callback);                                          // 行 105
}

// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.h 行 65-82 已实测
// These callback functions will generally be called on a hwbinder thread, but
// when first registering the callback the onComposerHalHotplug() function will  // 行 68
// immediately be called on the thread calling registerCallback().              // 行 69
struct ComposerCallback {                                                          // 行 70
    virtual void onComposerHalHotplug(hal::HWDisplayId, hal::Connection) = 0;      // 行 71
    virtual void onComposerHalRefresh(hal::HWDisplayId) = 0;                       // 行 72
    virtual void onComposerHalVsync(hal::HWDisplayId, int64_t timestamp,
                                    std::optional<hal::VsyncPeriodNanos>) = 0;      // 行 73-74
    virtual void onComposerHalSeamlessPossible(hal::HWDisplayId) = 0;              // 行 77
    virtual void onComposerHalVsyncIdle(hal::HWDisplayId) = 0;                     // 行 78
};
```

**讲解**：`行 97-98` 先加载能力与通用 Layer 元数据支持，保证回调到来时 `mCapabilities` 已就绪；`行 102` 用 `mRegisteredCallback`（`HWComposer.h:499`）防重入；`行 105` 把 SF 传下去。关键是 `HWC2.h:68-69`：**首次注册时 hotplug 回调会在调用线程同步触发**，这就是「启动时如何枚举物理 Display」的答案——SF 不主动查屏幕列表，是 HAL 推上来。

SF 接收点 `SurfaceFlinger.cpp:2202-2221`：`行 2211` 用 `ConditionalLock` 区分主线程与 hwbinder 线程，`行 2213` 压入 `mPendingHotplugEvents`，主线程上 `行 2217` 立即 `processDisplayHotplugEventsLocked()`，`行 2220` 置 `eDisplayTransactionNeeded`。

| 事件 | 回调 | SF 接收点 | 线程 |
|---|---|---|---|
| 首次注册主屏 | `onComposerHalHotplug` | `SurfaceFlinger.cpp:2202` | 与注册同线程，同步 |
| 后续热插拔 | 同上 | 同上 | 通常 hwbinder 线程 |
| VSync | `onComposerHalVsync` | `SurfaceFlinger.cpp:2159` | hwbinder 线程 |
| 刷新请求 | `onComposerHalRefresh` | `SurfaceFlinger.cpp:2238` | hwbinder 线程 |

### 2.5 知识点五：物理屏枚举与 ID 映射

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 222-236 已实测
void HWComposer::allocatePhysicalDisplay(hal::HWDisplayId hwcDisplayId,
                                         PhysicalDisplayId displayId) {          // 行 222
    mPhysicalDisplayIdMap[hwcDisplayId] = displayId;                             // 行 224
    if (!mPrimaryHwcDisplayId) {
        mPrimaryHwcDisplayId = hwcDisplayId;                                     // 行 227
    }
    auto& displayData = mDisplayData[displayId];                                 // 行 230
    auto newDisplay =
            std::make_unique<HWC2::impl::Display>(*mComposer.get(), mCapabilities, hwcDisplayId,
                                                  hal::DisplayType::PHYSICAL);     // 行 232-233
    newDisplay->setConnected(true);                                               // 行 234
    displayData.hwcDisplay = std::move(newDisplay);                               // 行 235
}

// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 868-883 已实测
std::optional<PhysicalDisplayId> HWComposer::toPhysicalDisplayId(
        hal::HWDisplayId hwcDisplayId) const {                                    // 行 868
    if (const auto it = mPhysicalDisplayIdMap.find(hwcDisplayId);
        it != mPhysicalDisplayIdMap.end()) {
        return it->second;                                                        // 行 872
    }
    return {};
}
std::optional<hal::HWDisplayId> HWComposer::fromPhysicalDisplayId(
        PhysicalDisplayId displayId) const {                                      // 行 877
    if (const auto it = mDisplayData.find(displayId); it != mDisplayData.end()) {
        return it->second.hwcDisplay->getId();                                    // 行 880
    }
    return {};
}
```

**讲解**：`行 224` 登记 HAL handle 与 SF ID 的双向关系，`行 227` 规定「首个上报的屏即主屏」；`行 232-233` 构造 `HWC2::impl::Display`（构造签名见 `HWC2.h:187-191`：Composer 引用、能力集合、handle、DisplayType），`行 234` 置连接态，`行 235` 放入 `mDisplayData`。正反转换是后续所有 HAL 调用与 SF display 之间的唯一入口。`DisplayData` 完整定义见 `HWComposer.h:468-482`（`hwcDisplay` :469、`lastPresentFence` :470、`releaseFences` :471、`validateWasSkipped` :473、`presentError` :474、`lastHwVsync` :481），容器在 `HWComposer.h:494`。

```mermaid
graph LR
    HALID["HAL 侧 HWDisplayId"]
    MAP["mPhysicalDisplayIdMap 行224"]
    SFID["SF 侧 PhysicalDisplayId"]
    DATA["mDisplayData 行494"]
    HWCD["HWC2 impl Display 行232"]
    PRIM["mPrimaryHwcDisplayId 行227"]
    HALID --> MAP --> SFID --> DATA --> HWCD
    MAP --> PRIM
    HWCD -->|getId 行880| HALID
```

### 2.6 知识点六：三层对象在 setupNewDisplayDeviceInternal 装配

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 3386-3402 已实测
sp<DisplayDevice> SurfaceFlinger::setupNewDisplayDeviceInternal(                   // 行 3386
        const wp<IBinder>& displayToken,
        std::shared_ptr<compositionengine::Display> compositionDisplay,
        const DisplayDeviceState& state,
        const sp<compositionengine::DisplaySurface>& displaySurface,
        const sp<IGraphicBufferProducer>& producer) {
    DisplayDeviceCreationArgs creationArgs(this, getHwComposer(), displayToken, compositionDisplay); // 行 3392
    creationArgs.sequenceId = state.sequenceId;
    creationArgs.isSecure = state.isSecure;
    creationArgs.displaySurface = displaySurface;
    creationArgs.hasWideColorGamut = false;
    creationArgs.supportedPerFrameMetadata = 0;
    if (const auto& physical = state.physical) {                                  // 行 3399
        creationArgs.connectionType = physical->type;                              // 行 3400
        creationArgs.supportedModes = physical->supportedModes;
        creationArgs.activeModeId = physical->activeMode->getId();                 // 行 3402
```

**讲解**：`行 3392` 一行把四个世界缝在一起：`this`、`getHwComposer()`（定义在 `SurfaceFlinger.cpp:728-729`，转发 `mCompositionEngine->getHwComposer()`）、`displayToken`、`compositionDisplay`。可见 `DisplayDevice` 不是 HWC 对象别名，而是「SF 状态 + 合成输出 + HWComposer 引用」的容器。`行 3399-3402` 仅物理屏填充连接类型、模式与 activeMode；虚拟屏走 `行 3434-3436` 的 HalDisplayId 分支取 HDR 能力。前一步是 `SurfaceFlinger.cpp:3316-3377` 生成 `DisplayDeviceState`（`:3336-3347`），后一步是 `DisplayDevice` 构造与 `mDisplays` 登记。

| 对象 | 角色 | 定义 |
|---|---|---|
| `DisplayDevice` | 返回值，SF 显示设备 | `DisplayDevice.h:68` |
| `compositionengine::Display` | 入参 compositionDisplay | `Display.h:35`、`impl/Display.h:47` |
| `HWComposer` | 经 getHwComposer 注入 args | `HWComposer.h:300` |
| `displayToken` | 对应 mPhysicalDisplayTokens | `SurfaceFlinger.cpp:3346-3348` |

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 启动主链路

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant SF as SurfaceFlinger
    participant FAC as DefaultFactory
    participant HWC as HWComposer
    participant CR as Hwc2 Composer
    participant IMPL as AidlComposer 或 HidlComposer
    participant HAL as Composer HAL
    SS->>SF: init 行900
    SF->>SF: 读取 debug.sf.hwc_service_name 行381
    SF->>FAC: createHWComposer 行910
    FAC->>HWC: make_unique impl HWComposer 行50
    HWC->>CR: Composer create 行90 委托
    CR->>CR: isDeclared 判定 行29
    CR->>IMPL: 构造选中轨道 行30 或 行33
    IMPL->>HAL: waitForService 或 getService 并 createClient
    HAL-->>IMPL: IComposerClient 句柄
    IMPL-->>HWC: unique_ptr Composer
    SF->>HWC: setCallback 行911
    HWC->>HWC: loadCapabilities 行97
    HWC->>HAL: registerCallback 行105
    HAL-->>SF: onComposerHalHotplug CONNECTED 同步上报
    SF->>SF: mPendingHotplugEvents 入队 行2213
    SF->>SF: processDisplayHotplugEventsLocked 行927
    SF->>HWC: onHotplug 行3319
    HWC->>HWC: allocatePhysicalDisplay 行955
    SF->>SF: setupNewDisplayDeviceInternal 行3386
    SF->>SF: initializeDisplays 行938
```

**评述**：最容易看错的是「回调早于主屏校验」——`registerCallback` 在 HAL 侧同步触发 hotplug，SF 先入队，`行 927` 才统一消费，所以 `行 929` 的 FATAL 校验的是「回调有没有把主屏报上来」。

### 3.2 热插拔状态流转

```mermaid
flowchart TD
    NONE["尚未上报"]
    PEND["mPendingHotplugEvents 入队 行2213"]
    CONN["CONNECTED 分支 行3328"]
    DD["创建 DisplayDeviceState 行3336"]
    RECONN["已有 token 走重建分支 行3351"]
    DISC["DISCONNECTED 分支 行3361"]
    REMOVE["移除 display 与 token 行3364 与 行3370"]
    CHG["processDisplayChangesLocked 行3373"]
    NONE --> PEND
    PEND --> CONN --> DD --> CHG
    CONN --> RECONN --> CHG
    PEND --> DISC --> REMOVE --> CHG
    CHG --> NONE
```

**评述**：`SurfaceFlinger.cpp:3333` 按 token 是否存在分「新建」与「重建」，最终都汇到 `行 3373`；断开路径只删 `mCurrentState.displays` 与 `mPhysicalDisplayTokens`（`:3364-3370`），HWC 侧清理由 `HWComposer::disconnectDisplay`（`HWComposer.cpp:643-657`）在后续回调完成。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. HWC 在图形栈哪一层，与 SF 的边界在哪？
**常考厂商**：华为 / 小米 / OPPO / 字节
**考点**：架构分层
**答案**：链路 App → BufferQueue → SF → DisplayDevice → compositionengine Output → HWComposer → Hwc2 Composer → Composer HAL → DRM KMS → Panel。边界就是纯虚类 `Hwc2::Composer`（`ComposerHal.h:87`，纯虚析构 `:91`）；SF 侧封装是 `HWComposer`（`HWComposer.h:76` 抽象、`:300` 实现），持有 `mComposer`（`HWComposer.h:496`）；`DisplayData`（`HWComposer.h:468-482`）在 SF 侧，像素叠合在 HAL 侧。
**加分项 / 追问**：「HWC 是一个进程吗？」→ Composer HAL 是独立服务进程，HWComposer 只是 SF 进程内 C++ 对象。

### Q2. SF 启动时 HWComposer 在哪创建？
**常考厂商**：小米 / vivo / 荣耀
**考点**：启动入口
**答案**：`SurfaceFlinger.cpp:910` 的 `mCompositionEngine->setHwComposer(getFactory().createHWComposer(mHwcServiceName))`，`:911` 紧接 `setCallback(*this)`；服务名来自 `:381` 的 `debug.sf.hwc_service_name`，默认 `default`，`:387` 打印日志。
**加分项 / 追问**：「为何立刻校验主屏？」→ `:927` 处理初始热插拔，`:929-932` 两条 `LOG_ALWAYS_FATAL_IF` 保证主屏存在且已连接。

### Q3. 本基线 AIDL 与 HIDL 判定在哪、怎么判？
**常考厂商**：OPPO / 字节 / 车厂
**考点**：HAL 双轨
**答案**：唯一判定点 `ComposerHal.cpp:28-34` 的 `Hwc2::Composer::create`：`:29` 调 `AidlComposer::isDeclared(serviceName)`，命中 `:30` 构造 `AidlComposer`，否则 `:33` 构造 `HidlComposer`。`isDeclared` 实现在 `AidlComposerHal.cpp:214-216`，即 `AServiceManager_isDeclared(AidlIComposer::descriptor + "/" + serviceName)`。
**加分项 / 追问**：「2.4 和 aidl 目录都在，是否同时跑？」→ 否，运行期二选一，编译期双轨由 `ComposerHal.cpp:21-22` 双 include 保证。

### Q4. debug.sf.hwc_service_name 有什么用，何时生效？
**常考厂商**：vivo / 大疆
**考点**：服务实例选择
**答案**：`SurfaceFlinger.cpp:381` 在构造初始化列表读取，默认 `default`；一路传到 `Composer::create`（`ComposerHal.cpp:28`）与实现构造（`AidlComposerHal.cpp:210-212` 拼实例名、`HidlComposerHal.cpp:191` 传给 `getService`）。构造期读取，改属性需重启 SF。
**加分项 / 追问**：「能切回 HIDL 吗？」→ 不能，它只换实例名；是否走 HIDL 由 AIDL 实例是否被声明决定。

### Q5. 为什么注册 callback 后就有物理 Display，SF 没主动查询？
**常考厂商**：华为 / 腾讯
**考点**：热插拔同步回调
**答案**：`HWC2.h:65-69` 注释明确首次 `registerCallback` 时 `onComposerHalHotplug` 在调用线程同步触发；`HWComposer.cpp:105` 完成注册，SF 在 `SurfaceFlinger.cpp:2202-2221` 入队（`:2213`），主线程 `:2217` 立即处理，`:927` 统一消费。
**加分项 / 追问**：「回调在什么线程？」→ 常规 hwbinder 线程，`SurfaceFlinger.cpp:2207-2211` 用 `ConditionalLock` 处理「首次主屏注册已在主线程且持锁」的特例。

### Q6. HWComposer 为什么有两个构造函数？
**常考厂商**：小米 / 美团
**考点**：委托构造与可测试性
**答案**：`HWComposer.cpp:83` 接收 `unique_ptr<Hwc2::Composer>` 是实体构造，初始化 `mComposer` 与两个 sysprop；`:89-90` 接收服务名，是委托构造，转 `Hwc2::Composer::create`。前者便于单测注入 mock，后者是生产路径。析构 `:92-94` 只 `mDisplayData.clear()`。
**加分项 / 追问**：「mComposer 谁释放？」→ unique_ptr 自动释放，无需手写。

### Q7. DisplayData 存了什么，为何按 HalDisplayId 索引？
**常考厂商**：OPPO / 快手
**考点**：SF 侧 HWC 状态
**答案**：`HWComposer.h:468-482` 定义 `hwcDisplay`（`:469`）、`lastPresentFence`（`:470`）、`releaseFences`（`:471`）、`validateWasSkipped`（`:473`）、`presentError`（`:474`）、`vsyncEnabled`（`:479`）、`lastHwVsync`（`:481`）；容器是 `HWComposer.h:494` 的 `unordered_map<HalDisplayId, DisplayData>`，因为 HAL 调用都以 Display handle 为主键。
**加分项 / 追问**：「validateWasSkipped 谁读？」→ `HWComposer.cpp:427-472` 的 skipValidate 逻辑与 `:516-530` 的 presentAndGetReleaseFences。

### Q8. DisplayDevice、compositionengine Display、HWC2 Display 什么关系？
**常考厂商**：华为 / 字节 / 车厂
**考点**：三层抽象
**答案**：`DisplayDevice`（`DisplayDevice.h:68`）经 `getCompositionDisplay()`（`:79-81`）持有 `compositionengine::Display`（`Display.h:35` 继承 `Output.h:64` 的 Output）；`HWComposer.h:469` 的 `hwcDisplay` 才是 `HWC2::Display`（`HWC2.h:85` 抽象、`:187` 实现）。装配现场 `SurfaceFlinger.cpp:3392`。
**加分项 / 追问**：「销毁顺序有坑吗？」→ 有，`DisplayDevice.h:76-77` 注明必须主线程销毁，因为会回调进 HWComposer。

### Q9. HWDisplayId 与 PhysicalDisplayId 怎么转换？
**常考厂商**：荣耀 / vivo
**考点**：句柄映射
**答案**：正向 `HWComposer::toPhysicalDisplayId`（`HWComposer.cpp:868-875`）查 `mPhysicalDisplayIdMap`；反向 `fromPhysicalDisplayId`（`:877-883`）从 `hwcDisplay->getId()` 取回。映射在 `allocatePhysicalDisplay`（`:222-236`）的 `:224` 建立，首屏在 `:226-228` 记为 `mPrimaryHwcDisplayId`。
**加分项 / 追问**：「断开何时删？」→ `disconnectDisplay`（`HWComposer.cpp:643-657`）的 `:648-649` 擦除两容器、`:654-656` 重置主屏 ID。

### Q10. 为什么主屏不允许断开？
**常考厂商**：小米 / 车厂
**考点**：稳定性约束
**答案**：`HWComposer::onHotplugDisconnect`（`HWComposer.cpp:960-983`）在 `:962-963` 用 `LOG_ALWAYS_FATAL_IF(hwcDisplayId == mPrimaryHwcDisplayId, "Primary display cannot be disconnected.")` 拦住。断开路径只 `setConnected(false)`（`:973-975`），真正清理由 `disconnectDisplay` 经 SF 的 onHotplugReceived 完成。
**加分项 / 追问**：「外部屏断开呢？」→ `SurfaceFlinger.cpp:3361-3371` 移除状态与 token，`dispatchDisplayHotplugEvent`（`:3379-3384`）通知 Scheduler。

---

## 5. 新手阅读指引

### 第 1 阶段：鸟瞰

#### 第 1 步：分清三层抽象与双轨现状
- **读什么**：本文 1.4 与 1.5；`HWComposer.h:76`、`:300`、`:468-499`；`ComposerHal.cpp:16-36`。
- **为什么读**：先建立坐标系，否则后面行号会串。
- **答案要点**：① HWComposer 在 SF 进程；② Hwc2 Composer 是纯虚接口；③ DisplayData 的 hwcDisplay 才是 HWC2 Display；④ 编译期双轨、运行期二选一。
- **自测**：`DisplayDevice` 与 `HWC2::Display` 是同一个对象吗？

### 第 2 阶段：主链路

#### 第 2 步：从 SF init 跟到 Composer 工厂
- **读什么**：`SurfaceFlinger.cpp:380-387`、`:900-940`；`SurfaceFlingerFactory.h:75`；`SurfaceFlingerDefaultFactory.cpp:44-51`；`HWComposer.cpp:83-94`。
- **为什么读**：启动唯一主线，四个文件一气呵成。
- **答案要点**：属性 → 工厂 → impl HWComposer → 委托构造 → `Composer::create` → 选轨。
- **自测**：`mHwcServiceName` 默认值是什么、读取几次？

#### 第 3 步：跟踪回调注册与初始主屏上报
- **读什么**：`HWComposer.cpp:96-105`；`HWC2.h:65-82`；`SurfaceFlinger.cpp:2202-2221`、`:926-938`。
- **为什么读**：搞懂「没有主动查询，屏幕从哪来」。
- **答案要点**：注册即同步回调 → 入队 → 主线程立即处理 → 主屏 FATAL 校验。
- **自测**：`ConditionalLock` 为何只对非主线程加锁？

### 第 3 阶段：细节与映射

#### 第 4 步：读枚举、映射与三层装配
- **读什么**：`HWComposer.cpp:222-236`、`:868-883`、`:902-983`；`SurfaceFlinger.cpp:3316-3377`、`:3386-3402`；`DisplayDevice.h:68-81`、`:269`。
- **为什么读**：热插拔分支与对象装配都落在这几段。
- **答案要点**：首屏为主屏；generalized 与 legacy 模式由 `shouldIgnoreHotplugConnect`（`:885-900`）决定；主屏禁断；`DisplayDeviceCreationArgs` 一次注入四个对象。
- **自测**：正向与反向 ID 转换查的是同一张表吗？

### 第 4 阶段：动手验证

```bash
adb shell logcat -d -s SurfaceFlinger | grep -i "Using HWComposer service"
adb shell logcat -d -s HwcComposer | grep -iE "Loaded AIDL composer3 HAL service|hwcomposer service"
adb shell dumpsys SurfaceFlinger --list
adb shell lshal | grep -i composer
```

- **自测**：把 `debug.sf.hwc_service_name` 改成不存在的实例名再重启 SF，会先出现哪条 FATAL？（AIDL 轨 `AidlComposerHal.cpp:223` 或 HIDL 轨 `HidlComposerHal.cpp:194`。）
- **注意**：`dumpsys SurfaceFlinger` 的具体参数在不同版本可能不同，以设备实测为准，不可用时退回全文检索。

---

## 6. 边界说明

### 深入分析（强耦合的 Native/跨进程环节）

- **Composer HAL 进程内部**：AIDL `IComposer::createClient`（`IComposer.aidl:36`）与 HIDL `V2_1::IComposer::getService`（`HidlComposerHal.cpp:191`）之后，服务端如何建 client、管硬件 layer、驱动 DRM KMS，属厂商 HAL 与内核实现。本专题只描述 SF 侧调用点与返回值语义，不猜测内部实现。
- **DRM KMS 与 Panel**：从 Composer HAL 到内核驱动、DSI/DP 与 Panel 的刷新时序属驱动层边界，本基线 `hardware/interfaces/graphics/composer/` 只给接口定义，具体实现在厂商分支，**需核实**后另开专题。
- **回调线程与锁**：`HWC2.h:65-69` 说明回调一般在 hwbinder 线程，`SurfaceFlinger.cpp:2207-2211` 用 `ConditionalLock` 处理首次注册特例；`SCHED_FIFO` 设置（`AidlComposerHal.cpp:288`、`HidlComposerHal.cpp:262`）属 Binder 机制边界，只描述作用。
- **RenderEngine 与 CompositionEngine**：`SurfaceFlinger.cpp:900` 的 RenderEngine 创建与合成引擎逐层绘制属 `sf/05_composition`，本专题只讲 HWC 边界。

### 简要说明（弱相关）

- App 侧 SurfaceControl 与 BufferQueue 是 HWC 的输入来源，见 `sf/04_buffer_queue`。
- VSync 相位与刷新率策略（`SurfaceFlinger.cpp:2159` 之后的 Scheduler）见 `sf/03_vsync_sync`。
- HDR 与色彩管理：`SurfaceFlinger.cpp:3420-3436` 只把 HAL 能力填进 creationArgs，管线不展开。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 HWC 体系架构与启动"]
    SF["SurfaceFlinger 合成编排与 init"]
    WMS["WMS 窗口层级与显示策略"]
    IMS["InputManagerService 输入分发"]
    AMS["AMS 与 Activity 显示策略"]
    CE["compositionengine Output 与 Display"]
    HAL["Composer HAL AIDL 或 HIDL"]
    DRM["DRM KMS 与 Panel 驱动"]
    SELF -->|被 init 创建 行910| SF
    SF -->|提交窗口属性与 layerStack| WMS
    SF -->|buildWindowInfos 行3951| IMS
    WMS -->|经 WMS 间接影响| AMS
    SELF -->|DisplayDeviceCreationArgs 行3392| CE
    SELF -->|Composer create 行28| HAL
    HAL -->|驱动刷新| DRM
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger | `SurfaceFlinger.cpp:910` 创建、`:911` 注册回调、`:927` 初始热插拔 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 合成编排、Display 事务、帧循环 |
| WindowManagerService | Transaction 设置窗口层级与 `ui::LayerStack`；接口 `SurfaceComposerClient.h:505` 与 `:635` | `frameworks/native/libs/gui/SurfaceComposerClient.cpp:1278`、`:1979` | 窗口属性、多屏策略、layerStack 分配 |
| InputManagerService | `buildWindowInfos`（`SurfaceFlinger.cpp:3951-3974`）按 `getLayerStack` 与 `getInputInfo` 生成窗口信息 | `SurfaceFlinger.cpp:3951`、`DisplayDevice.h:117` | 触摸输入目标 display 判定 |
| AMS 与 ATMS | 不直接调用 HWC；经 Activity 显示策略与 WMS 多屏决策间接影响 layerStack，Java 侧调用点**需核实** | 方法级描述，见 7.3 | 组件生命周期、Activity 落到哪块屏 |
| compositionengine | `DisplayDeviceCreationArgs`（`SurfaceFlinger.cpp:3392`）注入 Display | `Output.h:64`、`Display.h:35` | 输出层列表、投影、合成策略 |
| Composer HAL | `Composer::create`（`ComposerHal.cpp:28`）选中轨道 | `AidlComposerHal.cpp`、`HidlComposerHal.cpp` | 能力上报、硬件叠合、热插拔事件源 |

### 7.3 逐模块业务说明

**SurfaceFlinger（宿主）**：`SurfaceFlinger.cpp:910-911` 是唯一装配点，`:728-729` 的 `getHwComposer` 把访问收敛到 `mCompositionEngine->getHwComposer()`。业务边界：SF 管「有哪些层、怎么排、何时提交」，不管硬件能否叠。

**WMS（layerStack 源头）**：通过 `Transaction::setLayerStack`（`SurfaceComposerClient.cpp:1278`）与 `setDisplayLayerStack`（`:1979`）设置归属；SF 侧 `SurfaceFlinger.cpp:3477` 应用 `state.layerStack`，`:3816-3852` 用 `layer->getOutputFilter()` 与 `includesLayer` 决定 Layer 进哪个 Output。业务边界：WMS 管「哪个窗口属于哪块屏」，HWC 不参与。

**IMS（输入目标消费者）**：`SurfaceFlinger.cpp:3951-3974` 的 `buildWindowInfos` 以 `display->getLayerStack()`（`:3956`）为键归并 `DisplayDevice::InputInfo`（`:3957`），`:3964-3973` 处理多屏镜像同一 layerStack 时的 `receivesInput` 优先级；判定入口 `DisplayDevice.h:117`。业务边界：IMS 消费 SF 产出的窗口信息，不直接读 HWC。

**AMS 与 ATMS（间接）**：本基线 SF/HWC 源码中没有 AMS 直接调用点；AMS 管 Activity 与任务栈，落到哪块屏由 WMS 多屏策略表达再经 Transaction 变成 layerStack。**Java 侧具体调用链需核实**，不编造行号。

**compositionengine 与 Composer HAL（上下游）**：前者是 SF 内部合成输出抽象（`Output.h:64`、`Display.h:35`），后者是独立进程的能力与呈现服务，二者通过 `HWComposer`（`HWComposer.h:300`）与 `Hwc2::Composer`（`ComposerHal.h:87`）衔接，互不越界。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点

1. **「HWC 是一块硬件」——错**：本文讨论的是三层软件边界，真正叠合硬件在 HAL/驱动侧。
2. **「AIDL 和 HIDL 同时运行」——错**：`ComposerHal.cpp:29-33` 运行期二选一。
3. **「createClient 失败会回退 HIDL」——错**：`AidlComposerHal.cpp:228` 只是日志措辞，代码用 `LOG_ALWAYS_FATAL`。
4. **「SF 主动查询屏幕列表」——错**：靠 `registerCallback` 时的同步 hotplug（`HWC2.h:68-69`）。
5. **「DisplayDevice 就是 HWC Display」——错**：中间还有 compositionengine Display，`SurfaceFlinger.cpp:3392` 是证据。
6. **「主屏也能热拔」——错**：`HWComposer.cpp:962-963` 直接 FATAL。

### 8.2 调试入口

```bash
adb shell logcat -d -s SurfaceFlinger | grep -i "Using HWComposer service"
adb shell logcat -d -s HwcComposer | grep -iE "Loaded AIDL composer3 HAL service|failed to get hwcomposer service"
adb shell logcat -d | grep -iE "Connecting HAL display|Disconnecting HAL display|Switching to .* multi-display mode"
adb shell dumpsys SurfaceFlinger --list
```

对应源码：`SurfaceFlinger.cpp:387`、`AidlComposerHal.cpp:232`、`SurfaceFlinger.cpp:2205`、`HWComposer.cpp:926`。

### 8.3 版本差异（本基线现状）

- **双轨并存**：`hardware/interfaces/graphics/composer/` 实测 `2.1 2.2 2.3 2.4 aidl`，默认优先 AIDL composer3，HIDL 回退；老资料「只有 HWC2」在本基线不成立。
- **CompositionEngine 已拆分**：`Output.h:64` 与 `Display.h:35` 独立成目录，不再是 SF 主体内部类。
- **类型别名混用**：`ComposerHal.h:57-61` 同时别名 HIDL V2_1 到 V2_4 与 `V3_0 = aidl composer3`，但 `Display`/`Layer`/`Error` 仍取 `V2_1`（`:71-74`），因此 AIDL 实现里到处是 `translate<int64_t>`。
- **MTK 定制**：`SurfaceFlinger.cpp:916-924` 虚拟屏开关、`HWComposer.cpp:128-133` 能力更新、`SurfaceFlinger.cpp:388-395` CPU 策略均为附加分支，不改主链。

### 8.4 面试陷阱与衔接

- 问「HWC 怎么加载」→ 必须答「属性 → DefaultFactory → 委托构造 → `Composer::create` → `isDeclared` → 二选一」，只答「加载 HAL so」太旧。
- 问「AIDL/HIDL 区别」→ 先给判定行号，再答绑定方式（`AServiceManager_waitForService` 对 `IComposer::getService`），最后补「运行期二选一」。
- 问「主屏怎么来的」→ 答同步回调 + 事件队列 + FATAL 校验，能引出 `ConditionalLock` 是加分项。
- 专题衔接：HAL 接口与命令序列化见 `hwc/02_composer_hal`；Display 与 Layer 生命周期见 `hwc/03_layer_display`；合成策略见 `sf/05_composition`；缓冲输入见 `sf/04_buffer_queue`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读过」变成「讲得出」：先用 ZPD 判断需要哪块脚手架，再用费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到面试场景。每处卡壳都回到本文行号补源码证据。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 App 绘图经 BufferQueue 进 SF，知道 SF 负责合成 | 不看本文能说出「谁画图、谁合成、谁把画面刷到屏」 | 答不出回看 1.1 完整链路 |
| 最近发展区（借力可学会） | SF init 装配 HWComposer（`行 910`）、AIDL/HIDL 二选一（`ComposerHal.cpp:29-33`）、注册回调同步上报主屏（`HWC2.h:65-69`）、HWDisplayId 与 PhysicalDisplayId 映射 | 借助 2.1-2.6 的代码锚点，能复述「读属性 → 工厂 → 选轨 → 注册回调 → 初始热插拔 → 建 DisplayDevice」 | 先看 2.1/2.2/2.3 → 合上文档口述 → 只在不顺处回看对应行号 |
| 超出当前区（暂不要求） | Composer HAL 进程内部实现、DRM KMS 与 Panel 驱动、Binder 调度细节 | 知道属于 HAL 与内核边界即可 | 读第 6 章边界说明，后续另开厂商 HAL 专题 |

**先行组织者（读前 30 秒）**：把 SF 启动想成「开显示店」——先看招牌找哪家物流（`debug.sf.hwc_service_name`），再决定走 AIDL 还是 HIDL 两条通道，签合同时对方顺手把现有屏幕清单交上来（同步热插拔），店长清点后给每块屏建工位（DisplayDevice）。

**本专题 3 个代码锚点（记住这 3 处，启动主链就散不了）**：
1. `SurfaceFlinger.cpp:910-911`：`createHWComposer` 紧接 `setCallback`，唯一装配入口。
2. `ComposerHal.cpp:28-34`：`Composer::create` 用 `AidlComposer::isDeclared` 做 AIDL/HIDL 唯一判定。
3. `HWComposer.cpp:222-236`：`allocatePhysicalDisplay` 登记 `mPhysicalDisplayIdMap` 并标记 `mPrimaryHwcDisplayId`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 AIDL、HIDL、hwbinder 这些词，讲清「SF 启动时怎么找到显示服务、怎么知道有几块屏」。

**我的 30 秒人话版**：
> 负责拼画面的合成进程 SF 起床后，先去设置里查一个服务名，然后按这个名字去找底层的显示服务；系统可能提供新旧两套接口，SF 先问新的那套在不在，在就走新的，不在才走旧的。找到之后，SF 跟对方签一个通知协议，对方签完立刻把「现在接着一块主屏」的消息递过来。SF 把消息放进收件盒，回头统一处理，并给这块主屏建一份自己的档案；要是签完协议还没收到主屏消息，SF 直接报错退出。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| SF 为什么不自己查「有几块屏」 | `HWC2.h:65-69` 注释与 `HWComposer.cpp:105` 的 `registerCallback` | 首次注册回调时，HAL 会在调用线程同步回调 `onComposerHalHotplug`，屏是推上来的 |
| 服务名从哪来、改了什么时候生效 | `SurfaceFlinger.cpp:381` 的 `mHwcServiceName`，默认 `default`，`:387` 打印日志 | 构造期读属性，改完必须重启 SF 才生效 |
| 没收到主屏为什么直接崩溃 | `SurfaceFlinger.cpp:929-932` 两条 `LOG_ALWAYS_FATAL_IF` | SF 不允许无主屏启动，FATAL 校验的是「回调有没有把主屏报上来」 |

**本轮过关标准**：合上文档，能用「服务名 + 新旧两套接口 + 签协议即上报 + 收件盒 + 主屏档案」讲清启动过程，并说出「为什么回调可能早于主屏校验」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 AIDL/HIDL 二选一放在 `Composer::create` 运行期，而不是编译期就定死？
   - **答**：编译期两套实现同时 include，运行期按 servicemanager 里 AIDL composer3 实例是否声明来选，同一条 SF 镜像可适配不同设备。
   - **源码证据**：`ComposerHal.cpp:21-22` 双 include、`:29-33` 判定分支、`AidlComposerHal.cpp:214-216` 的 `AServiceManager_isDeclared`。
2. **追问**：`AidlComposerHal.cpp:228` 日志写着 `fallback to HIDL`，是不是 AIDL 失败会自动降级？
   - **答**：不会，该分支是 `LOG_ALWAYS_FATAL`；真正的回退只发生在 `isDeclared` 阶段（2.3 节易错）。
   - **源码证据**：`ComposerHal.cpp:29-33`、`AidlComposerHal.cpp:228`。
3. **追问**：`DisplayDevice` 和 HWC 的 Display 是同一个对象吗？中间还夹着什么？
   - **答**：不是。`DisplayDevice` 是 SF 显示设备，经 `getCompositionDisplay()` 持有 compositionengine 的 Display，`HWComposer.h:469` 的 `hwcDisplay` 才是 `HWC2::Display`。
   - **源码证据**：`SurfaceFlinger.cpp:3392` 的 `DisplayDeviceCreationArgs`、`DisplayDevice.h:68`、`HWC2.h:187`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「HWC 是一块硬件」→ 错。本文讲的是 SF 侧 `HWComposer`、纯虚 `Hwc2::Composer`、独立进程 Composer HAL 三层软件边界，像素叠合在 HAL/驱动侧（8.1 节）。
- **反例 2**：「createClient 失败会回退 HIDL」→ 错。`AidlComposerHal.cpp:228` 只是日志措辞，代码直接 FATAL。
- **反例 3**：「主屏也能热拔」→ 错。`HWComposer.cpp:962-963` 对 `mPrimaryHwcDisplayId` 断开直接 `LOG_ALWAYS_FATAL_IF`。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `行 910`、`行 911`、`行 927` 的先后顺序 → 回看 2.1 与 3.1。
2. 把 `DisplayDevice` 与 `HWC2::Display` 当成同一个东西 → 回看 1.5 与 2.6。
3. 解释不了 `HWDisplayId` 与 `PhysicalDisplayId` 如何互转 → 回看 2.5 与 `HWComposer.cpp:868-883`。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清启动，并能把同一套「属性 → 工厂 → 选轨 → 回调」思路迁移到其他 HAL 加载问题。

**三句话压缩版**：
1. **是什么**：HWC 是 `HWComposer` 封装、`Hwc2::Composer` 纯虚接口与独立进程 Composer HAL 三层边界。
2. **怎么走**：`SurfaceFlinger.cpp:381` 读服务名 → `行 910` 工厂创建 → `ComposerHal.cpp:29` 选轨 → `行 911` 注册回调同步上报主屏 → `行 927` 处理初始热插拔 → `行 938` `initializeDisplays`。
3. **为什么/边界**：同步回调省去主动查询；主屏缺失直接 FATAL；HAL 内部与 DRM 驱动属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 先画 `SurfaceFlinger` 方框，标 `行 910` 箭头指向 `HWComposer`（`HWComposer.h:300`）→ `Hwc2::Composer`（`ComposerHal.h:87`）→ 分叉出 `AidlComposer` 与 `HidlComposer` → 由 `onComposerHalHotplug` 画一条回流箭头到 `mPendingHotplugEvents` 队列（`行 2213`）→ 再接 `processDisplayHotplugEventsLocked`（`行 927`）→ 产出 `DisplayDevice` 与 `mDisplayData` 两张表 → 右侧补 `toPhysicalDisplayId`/`fromPhysicalDisplayId`（`HWComposer.cpp:868-883`）双向箭头。

**迁移题（换场景仍用同一框架）**：
- 问题：把 `debug.sf.hwc_service_name` 改成自定义实例名后重启，启动链路哪几步受影响？
- 参考思路：`SurfaceFlinger.cpp:381` 读到的值变化 → `Composer::create` 收到新 serviceName → AIDL 轨用 `descriptor + "/" + serviceName` 询问，未声明则转 HIDL 轨 → 两轨都找不到时分别在 `AidlComposerHal.cpp:223` 或 `HidlComposerHal.cpp:194` FATAL；`setCallback` 之后主链不变。
- **参考思路的正确性提示**：该属性在构造期读取、需重启 SF 才生效（2.2 节）；HIDL 轨行号来自第 5 阶段自测说明，属本文已有引用。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出从 `行 910` 到 `行 938` 的启动主链，并标出 AIDL/HIDL 判定点。
2. 解释「为什么 SF 不主动查询也能拿到主屏」，并说出 `mPrimaryHwcDisplayId` 在哪一行赋值。
3. 给定「启动即 Missing primary display」，结合 `HwcComposer` 日志与 `lshal | grep -i composer` 给出排查顺序。

**回到原文补课路径**：
- 启动主链：回看第 2 章 2.1-2.3。
- 回调注册与物理屏枚举：回看 2.4 与 2.5。
- 三层对象装配：回看 1.5 与 2.6。
- 面试巩固：回看第 4 章 Q1-Q10 与第 8 章易错点。
- 上下游衔接：读 `hwc/02_composer_hal` 与 `hwc/03_layer_display`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
