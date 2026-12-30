# ComposerHAL 与 AIDL HIDL（功能 02）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `sed` 取得。
> 源码基线为 Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。代码片段首行注释用「相对 AOSP 根路径 + 行号区间」，完整绝对路径示例：`源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\ComposerHal.h`。
> 核心文件：`DisplayHardware/ComposerHal.h`、`ComposerHal.cpp`、`AidlComposerHal.h`、`AidlComposerHal.cpp`、`HidlComposerHal.h`、`HidlComposerHal.cpp`、`HWC2.h`、`HWC2.cpp`；接口定义 `hardware/interfaces/graphics/composer/aidl/android/hardware/graphics/composer3/IComposerClient.aidl` 与 `DisplayCommand.aidl`。
> 一句话摘要：`Hwc2::Composer` 是纯虚 HAL 接口，本基线由 `Composer::create` 用 `AServiceManager_isDeclared` 在 AIDL composer3 与 HIDL 2.1-2.4 之间二选一；两轨都把「每帧属性设置」批量攒进命令缓冲，在 validate 与 present 时一次刷出，只是 HIDL 用二进制 FMQ、AIDL 用强类型 DisplayCommand 列表。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

`ComposerHal` 不是某个 HAL 实现，而是 **SF 侧对 Composer HAL 的抽象层**：

- `ComposerHal.h:87` 定义 `class Composer`，`:91` 是纯虚析构，`:89` 声明静态工厂 `create`。
- `AidlComposerHal.h:55` 的 `class AidlComposer final : public Hwc2::Composer` 与 `HidlComposerHal.h` 中的 `HidlComposer` 是两份实现；`ComposerHal.cpp:21-22` 同时 include 两个头。
- `hardware/interfaces/graphics/composer/` 实测目录为 `2.1 2.2 2.3 2.4 aidl`，即 HIDL 四个版本与 AIDL composer3 并存于源码树，**但运行期只加载一条轨道**。
- 上层 `HWC2::Display` 与 `HWC2::Layer`（`HWC2.h:85`、`:317`）是「便捷 C++ 类」，它们把方法转成 `Hwc2::Composer` 的调用；再往上才是 `HWComposer`（专题 01）。

### 1.2 为什么（Why）——6 个设计要点

1. **隔离 HAL 版本差异**：`ComposerHal.h:87` 纯虚接口让 SF 不感知 AIDL/HIDL；`ComposerHal.cpp:28-34` 是唯一选轨点。
2. **统一类型口径**：`ComposerHal.h:71-74` 仍用 `V2_1::Config`、`Display`、`Error`、`Layer` 作为 SF 侧 handle 类型，`:75-79` 用 `V2_4::CommandWriterBase` 等，`:61` 又别名 `V3_0 = aidl composer3`。所以 AIDL 实现里到处是 `translate<int64_t>`（`AidlComposerHal.cpp:330`）。
3. **批处理减少跨进程往返**：`ComposerHal.h:110-115` 的注释明确「重置/显式刷出命令缓冲中的待执行命令」；`AidlComposerHal.h:236-239` 与 `HidlComposerHal.h:355-358` 都写明「多数公有函数只是把命令写进队列，validateDisplay 与 presentDisplay 会调用 execute」。
4. **64KiB 缓冲上限**：`AidlComposerHal.h:245` 与 `HidlComposerHal.h:368` 都是 `kWriterInitialSize = 64 * 1024 / sizeof(uint32_t) - 16`，为读写指针预留空间。
5. **能力可选**：`ComposerHal.h:93-100` 的 `enum class OptionalFeature` 与 `:102` 的 `isSupported` 让 SF 按 HAL 能力走不同分支，避免硬编码。
6. **回调实时性**：`AidlComposerHal.cpp:288` 与 `HidlComposerHal.cpp:262` 都把回调 Binder 设为 `SCHED_FIFO, 2`，保证 hotplug 与 VSync 不被普通调度延迟。

### 1.3 怎么做（How）

一句话：**SF 调 `HWC2::Display` 或 `HWC2::Layer` 的方法 → 落到 `Hwc2::Composer` 纯虚方法 → 选中轨道的 setLayerXxx 只写入 Writer 队列 → validate 或 present 触发 `execute` → HIDL 走 FMQ 二进制命令流、AIDL 走 `DisplayCommand[]` → Reader 解析回包 → SF 拿到 changedCompositionTypes、presentFence、releaseFences**。详见第 2、3、7 章。

### 1.4 抽象层与双轨总图

```mermaid
graph TD
    SF["SurfaceFlinger 与 HWComposer"]
    D["HWC2 Display 与 Layer 便捷类"]
    C["Hwc2 Composer 纯虚接口 行87"]
    A["AidlComposer 行55"]
    H["HidlComposer 实现"]
    W1["ComposerClientWriter 与 Reader"]
    W2["CommandWriterBase 与 CommandReader"]
    AIDL["AIDL composer3 服务"]
    HIDL["HIDL 2.1 至 2.4 服务"]
    SF --> D --> C
    C -->|isDeclared 命中| A --> W1 --> AIDL
    C -->|未声明| H --> W2 --> HIDL
```

**评述**：`HWC2::Composer` 与 `Hwc2::Composer` 是两个东西——前者命名空间 `HWC2` 下是 `ComposerCallback`、`Display`、`Layer`（`HWC2.h:70`、`:85`、`:317`），后者命名空间 `android::Hwc2` 下才是本文的纯虚 HAL 接口（`ComposerHal.h:87`）。**题目里常说的「HWC2::Composer 接口」在本基线应按 `Hwc2::Composer` 理解**，命名差异见 8.1。

### 1.5 命名与概念校正（本基线实测）

| 常见说法 | 本基线实测对象 | 定义位置 |
|---|---|---|
| `HWC2::Composer` 接口 | `android::Hwc2::Composer` 纯虚类 | `ComposerHal.h:87` |
| `CommandEngine` | **本基线不存在同名类**；实际是 `CommandWriter` 与 `CommandReader` | `HidlComposerHal.h:347`、`:77` |
| `setCompositionType` | Composer 层叫 `setLayerCompositionType`；`HWC2::Layer` 层才叫 `setCompositionType` | `ComposerHal.h:188`、`HWC2.h:332` |
| `destroyDisplay` | 接口实际是 `destroyVirtualDisplay`，物理屏走 `disconnectDisplay` | `ComposerHal.h:120`、`HWComposer.cpp:643` |
| 命令引擎回包 | HIDL 是 `CommandReader::parse`；AIDL 是 `CommandResultPayload` 联合 | `HidlComposerHal.cpp:1369`、`CommandResultPayload.aidl:28` |

> 以上「需核实」类旧资料说法，凡本基线源码中不存在的，一律按实测对象描述，不沿用网文结论。

---

## 2. 核心代码剖析

### 2.1 知识点一：Composer 纯虚接口与命令缓冲契约

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.h 行 104-125 已实测
    virtual bool isSupported(OptionalFeature) const = 0;                          // 行 102 保留位
    virtual std::vector<aidl::android::hardware::graphics::composer3::Capability>
    getCapabilities() = 0;                                                        // 行 104-105
    virtual std::string dumpDebugInfo() = 0;
    virtual void registerCallback(HWC2::ComposerCallback& callback) = 0;          // 行 108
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

**讲解**：这 22 行是两轨都必须实现的「最小契约」。`行 108` 注册回调；`行 112` 与 `行 115` 是命令缓冲的两个开关——前者用于跳帧时丢弃已排队命令，后者显式刷出；`行 117-125` 是 Display 与 Layer 的生命周期方法，注意它们是**立即调用**而非写队列（见 2.6）。其余 `setLayerBuffer`（`:179`）、`setLayerCompositionType`（`:188`）、`validateDisplay`（`:170`）、`presentDisplay`（`:149`）等纯虚方法分布在 `ComposerHal.h:127-227`。

类型口径见 `ComposerHal.h:57-61`（HIDL V2_1 到 V2_4 与 AIDL V3_0 别名）、`:71-79`（`V2_1::Display/Layer/Error` 与 `V2_4::CommandWriterBase/CommandReaderBase`）——**即使走 AIDL，SF 侧 handle 类型仍是 HIDL 2.1 的数值别名**，这就是 `translate` 存在的原因。

| 接口分组 | 代表方法 | 行号 | 是否走命令队列 |
|---|---|---|---|
| 能力与回调 | `getCapabilities`、`registerCallback` | `:104`、`:108` | 否 |
| 队列控制 | `resetCommands`、`executeCommands` | `:112`、`:115` | 本身即队列操作 |
| Display/Layer 生命周期 | `createVirtualDisplay`、`createLayer`、`destroyLayer` | `:118`、`:124`、`:125` | 否，立即调用 |
| 每帧属性 | `setLayerBuffer`、`setLayerCompositionType` | `:179`、`:188` | 是 |

### 2.2 知识点二：Composer::create 是唯一选轨点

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

**讲解**：整个文件仅 36 行。`行 21-22` 让编译期双轨并存；`行 28` 是 `ComposerHal.h:89` 静态工厂的唯一实现；`行 29` 的 `AidlComposer::isDeclared(serviceName)` 是**唯一判定条件**——AIDL 服务在 VINTF/servicemanager 中已声明就走 `:30`，否则 `:33` 回退 HIDL。`serviceName` 由 `SurfaceFlinger.cpp:381` 的 `debug.sf.hwc_service_name` 提供，默认 `default`。

```mermaid
flowchart TD
    START["HWComposer 字符串构造 HWComposer.cpp 行89"]
    CREATE["Composer create 行28"]
    DECL["AidlComposer isDeclared 行29"]
    ASM["AServiceManager_isDeclared AidlComposerHal.cpp 行215"]
    A["make_unique AidlComposer 行30"]
    H["make_unique HidlComposer 行33"]
    AB["fromBinder 与 createClient 行220 与 行227"]
    HB["getService 与 castFrom 行191 与 行197"]
    START --> CREATE --> DECL --> ASM
    ASM -->|已声明| A --> AB
    ASM -->|未声明| H --> HB
```

### 2.3 知识点三：AIDL 轨道的声明判定与绑定

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/AidlComposerHal.cpp 行 205-233 已实测
private:
    HWC2::ComposerCallback& mCallback;                                            // 行 207
};
std::string AidlComposer::instance(const std::string& serviceName) {              // 行 210
    return std::string(AidlIComposer::descriptor) + "/" + serviceName;            // 行 211
}
bool AidlComposer::isDeclared(const std::string& serviceName) {                   // 行 214
    return AServiceManager_isDeclared(instance(serviceName).c_str());             // 行 215
}
AidlComposer::AidlComposer(const std::string& serviceName) {                      // 行 218
    // This only waits if the service is actually declared
    mAidlComposer = AidlIComposer::fromBinder(                                    // 行 220
            ndk::SpAIBinder(AServiceManager_waitForService(instance(serviceName).c_str())));
    if (!mAidlComposer) {
        LOG_ALWAYS_FATAL("Failed to get AIDL composer service");                  // 行 223
        return;
    }
    if (!mAidlComposer->createClient(&mAidlComposerClient).isOk()) {              // 行 227
        LOG_ALWAYS_FATAL("Can't create AidlComposerClient, fallback to HIDL");    // 行 228
        return;
    }
    ALOGI("Loaded AIDL composer3 HAL service");                                  // 行 232
}
```

**讲解**：`行 210-212` 把 `IComposer` 的 AIDL descriptor 与服务名拼成完整实例名；`行 214-216` 用 `AServiceManager_isDeclared` 判定——这是 `Composer::create` 选轨的最终依据。`行 220-221` 用 `AServiceManager_waitForService` 拿 Binder 再 `fromBinder` 得到 `AidlIComposer`；`行 227` 调 `IComposer::createClient`（`IComposer.aidl:36`）得到 `mAidlComposerClient`，后续所有 HAL 调用都经它。

**易错**：`行 228` 日志写 `fallback to HIDL`，但代码是 `LOG_ALWAYS_FATAL`，**不会真回退**；真正回退只在 2.2 的 `isDeclared` 阶段。类声明见 `AidlComposerHal.h:54-59`，Writer/Reader 成员见 `AidlComposerHal.h:251-258`。

| 步骤 | 方法 | 行号 |
|---|---|---|
| 拼实例名 | `AidlComposer::instance` | `:210-212` |
| 判定声明 | `AidlComposer::isDeclared` | `:214-216` |
| 等服务并绑定 | `AServiceManager_waitForService` 与 `fromBinder` | `:220-221` |
| 创建 client | `IComposer::createClient` | `:227` |
| 注册回调 | `AidlComposer::registerCallback` | `:282-294` |

### 2.4 知识点四：HIDL 轨道的 getService 与版本降级

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HidlComposerHal.cpp 行 190-215 已实测
HidlComposer::HidlComposer(const std::string& serviceName) : mWriter(kWriterInitialSize) { // 行 190
    mComposer = V2_1::IComposer::getService(serviceName);                          // 行 191
    if (mComposer == nullptr) {
        LOG_ALWAYS_FATAL("failed to get hwcomposer service");                      // 行 194
    }
    if (sp<IComposer> composer_2_4 = IComposer::castFrom(mComposer)) {            // 行 197
        composer_2_4->createClient_2_4([&](const auto& tmpError, const auto& tmpClient) {
            if (tmpError == V2_4::Error::NONE) {
                mClient = tmpClient;                                               // 行 200
                mClient_2_2 = tmpClient;                                           // 行 201
                mClient_2_3 = tmpClient;                                           // 行 202
                mClient_2_4 = tmpClient;                                           // 行 203
            }
        });
    } else if (sp<V2_3::IComposer> composer_2_3 = V2_3::IComposer::castFrom(mComposer)) { // 行 206
        composer_2_3->createClient_2_3([&](const auto& tmpError, const auto& tmpClient) {
            if (tmpError == Error::NONE) {
                mClient = tmpClient;
                mClient_2_2 = tmpClient;
                mClient_2_3 = tmpClient;                                           // 行 211
            }
        });
    } else {
        mComposer->createClient([&](const auto& tmpError, const auto& tmpClient) { // 行 215
```

**讲解**：`行 190` 构造时即以 `kWriterInitialSize` 初始化命令 Writer；`行 191` 用最基础的 `V2_1::IComposer::getService` 拿服务，取不到就 `:194` FATAL。随后 `行 197`、`:206`、`:214-215` 按 **2.4 → 2.3 → 2.1** 逐级 `castFrom` 降级，并把得到的 client 同时填进 `mClient`、`mClient_2_2`、`mClient_2_3`、`mClient_2_4`（成员声明 `HidlComposerHal.h:360-365`）。后续调用按成员是否为空选择新接口，例如 `HidlComposerHal.cpp:265-268` 的 `registerCallback_2_4` 与 `:883` 的 `executeCommands_2_2`。

| 对比项 | AIDL 轨 | HIDL 轨 |
|---|---|---|
| 服务获取 | `AServiceManager_waitForService` | `V2_1::IComposer::getService` |
| 版本策略 | 单一 composer3 | 2.4/2.3/2.1 逐级降级 |
| client 成员 | 一个 `mAidlComposerClient` | 四个版本成员 |
| 构造行号 | `AidlComposerHal.cpp:218-233` | `HidlComposerHal.cpp:190-215` |

### 2.5 知识点五：命令序列化的两轨实现与 64KiB 缓冲

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HidlComposerHal.h 行 346-375 已实测
private:
    class CommandWriter : public CommandWriterBase {                              // 行 347
    public:
        explicit CommandWriter(uint32_t initialMaxSize) : CommandWriterBase(initialMaxSize) {}
        ~CommandWriter() override {}
    };
    void registerCallback(const sp<IComposerCallback>& callback);
    // Many public functions above simply write a command into the command
    // queue to batch the calls.  validateDisplay and presentDisplay will call
    // this function to execute the command queue.
    Error execute();                                                              // 行 358
    sp<V2_1::IComposer> mComposer;
    sp<V2_1::IComposerClient> mClient;
    sp<V2_2::IComposerClient> mClient_2_2;
    sp<V2_3::IComposerClient> mClient_2_3;
    sp<IComposerClient> mClient_2_4;                                              // 行 365
    // 64KiB minus a small space for metadata such as read/write pointers
    static constexpr size_t kWriterInitialSize = 64 * 1024 / sizeof(uint32_t) - 16; // 行 368
    static const constexpr uint32_t kMaxLayerBufferCount = BufferQueue::NUM_BUFFER_SLOTS + 1;
    CommandWriter mWriter;                                                        // 行 374
    CommandReader mReader;                                                        // 行 375
```

**讲解**：HIDL 轨的 `CommandWriter`（`:347`）继承 `V2_4::CommandWriterBase`（别名见 `HidlComposerHal.h:67`），`CommandReader`（`:77`）继承 `CommandReaderBase`（`:66`）；`行 355-358` 的注释是理解批处理的关键——**多数 setLayerXxx 只是写队列，validate 与 present 才 execute**。`行 368` 的 64KiB 缓冲减去 16 个 uint32 给读写指针留位置；`行 374-375` 是 writer/reader 实例。

AIDL 轨对应物完全不同：`AidlComposerHal.h:37-38` include `ComposerClientReader.h` 与 `ComposerClientWriter.h`，`:49-50` using，`AidlComposerHal.h:251-252` 声明 `ComposerClientWriter mWriter` 与 `ComposerClientReader mReader`，`:245` 同样是 64KiB。命令不再是字节流，而是 `DisplayCommand.aidl:26` 的 parcelable，`:31` 为 `long display`、`:37` 为 `LayerCommand[] layers`、`:143/:170/:177` 为三个布尔标志 `validateDisplay`、`presentDisplay`、`presentOrValidateDisplay`；`LayerCommand.aidl:41` 是 `long layer`、`:70` 是 `@nullable Buffer buffer`。

```mermaid
flowchart TD
    SET["SF 调 setLayerBuffer 与 setLayerCompositionType"]
    W["Writer 队列 64KiB 上限"]
    V["validateDisplay 或 presentDisplay"]
    EX["execute 刷出"]
    HW["HIDL writeQueue 二进制 FMQ"]
    HA["AIDL executeCommands DisplayCommand 数组"]
    RB["HIDL CommandReader parse"]
    RA["AIDL CommandResultPayload 联合"]
    SET --> W --> V --> EX
    EX --> HW --> RB
    EX --> HA --> RA
```

| 维度 | HIDL 轨 | AIDL 轨 |
|---|---|---|
| 写入类 | `CommandWriter` 继承 `CommandWriterBase` | `ComposerClientWriter` |
| 读取类 | `CommandReader` 继承 `CommandReaderBase` | `ComposerClientReader` |
| 传输载体 | FMQ 二进制命令队列 | `DisplayCommand[]` 强类型数组 |
| 回包 | 输出命令队列 + `parse` | `CommandResultPayload` 联合 |
| 关键行号 | `HidlComposerHal.h:347`、`:77`；`:827-905` | `AidlComposerHal.h:251-252`；`AidlComposerHal.cpp:763-801` |

**关于 CommandEngine**：本基线 `DisplayHardware/` 下**不存在**名为 `CommandEngine` 的类（已 `grep -rn CommandWriter|CommandBuffer|CommandEngine` 实测）。社区资料里的「命令引擎」在本基线拆成了写入侧的 `CommandWriter`/`ComposerClientWriter` 与解析侧的 `CommandReader`/`ComposerClientReader`；HIDL 的命令枚举定义在 `hardware/interfaces/graphics/composer/2.4/IComposerClient.hal:62`。

### 2.6 知识点六：命令刷出、解析与 IComposerClient 核心调用

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/AidlComposerHal.cpp 行 763-795 已实测
Error AidlComposer::execute() {                                                    // 行 763
    const auto& commands = mWriter.getPendingCommands();                           // 行 764
    if (commands.empty()) {
        mWriter.reset();
        return Error::NONE;
    }
    { // scope for results
        std::vector<CommandResultPayload> results;                                // 行 771
        auto status = mAidlComposerClient->executeCommands(commands, &results);    // 行 772
        if (!status.isOk()) {
            ALOGE("executeCommands failed %s", status.getDescription().c_str());
            return static_cast<Error>(status.getServiceSpecificError());
        }
        mReader.parse(std::move(results));                                        // 行 778
    }
    const auto commandErrors = mReader.takeErrors();                              // 行 780
    Error error = Error::NONE;
    for (const auto& cmdErr : commandErrors) {
        const auto index = static_cast<size_t>(cmdErr.commandIndex);
        if (index < 0 || index >= commands.size()) {
            ALOGE("invalid command index %zu", index);
            return Error::BAD_PARAMETER;
        }
        const auto& command = commands[index];                                     // 行 789
        if (command.validateDisplay || command.presentDisplay || command.presentOrValidateDisplay) {
            error = translate<Error>(cmdErr.errorCode);                            // 行 791
        } else {
            ALOGW("command '%s' generated error %" PRId32, command.toString().c_str(),
                  cmdErr.errorCode);
        }
    }
    mWriter.reset();                                                              // 行 798
```

**讲解**：`行 764` 取出待提交命令；空则直接 reset。`行 771-772` 调 `IComposerClient::executeCommands`（`IComposerClient.aidl:167` 定义为 `CommandResultPayload[] executeCommands(in DisplayCommand[] commands)`），`行 778` 把回包交给 `ComposerClientReader::parse`。`行 780-796` 是错误处理策略：**只有 validate/present/presentOrValidate 三类命令的错误会升级为返回 Error，其它属性命令出错只打 ALOGW**；`行 798` 清空队列。HIDL 侧对应 `HidlComposer::execute`（`HidlComposerHal.cpp:827-905`）：`:832` `mWriter.writeQueue` 序列化、`:839` `setInputCommandQueue`、`:861` `getOutputCommandQueue`、`:875-876` `mReader.readQueue` 与 `parse`、`:883` 或 `:885` 调 `executeCommands_2_2` 或 `executeCommands`，`:894-903` 同样只对三类命令升级错误。

HIDL 解析分发实测在 `HidlComposerHal.cpp:1369-1420` 的 `CommandReader::parse`，按 `IComposerClient::Command` 分发到 8 个 `parseXxx`：`parseSelectDisplay`（`:1422`）、`parseSetError`（`:1432`）、`parseSetChangedCompositionTypes`（`:1445`）、`parseSetDisplayRequests`（`:1468`）、`parseSetPresentFence`（`:1492`）、`parseSetReleaseFences`（`:1505`）、`parseSetPresentOrValidateDisplayResult`（`:1527`）、`parseSetClientTargetProperty`（`:1535`）。AIDL 回包结构是 `CommandResultPayload.aidl:28` 的 union，字段含 `error`（`:32`）、`changedCompositionTypes`（`:41`）、`displayRequest`（`:51`）、`presentFence`（`:61`）、`releaseFences`（`:78`）。

| IComposerClient 调用 | AIDL 实现 | AIDL 定义 | 是否写队列 |
|---|---|---|---|
| `createLayer` | `AidlComposerHal.cpp:349-360` | `IComposerClient.aidl:109` | 否，立即调用 |
| `destroyLayer` | `:362-370` | `:145` | 否 |
| `createVirtualDisplay` | `:314-333` | `:133` | 否 |
| `destroyVirtualDisplay` | `:335-342` | `:158` | 否 |
| `executeCommands` | `:763-801` | `:167` | 刷出队列 |
| `setLayerBuffer` | `:676-686` | `LayerCommand.aidl:70` 字段 | 是，`mWriter.setLayerBuffer` |
| `setLayerCompositionType` | `:707-712` | `LayerCommand` 字段 | 是，`:710` |

**注意命名**：用户常说的 `setCompositionType` 在 Composer 层实际叫 `setLayerCompositionType`（`ComposerHal.h:188`、`AidlComposerHal.cpp:707`、`HidlComposerHal.cpp:758`）；`HWC2::Layer` 层的同名概念才叫 `setCompositionType`（`HWC2.h:332-333`）。`setLayerBuffer`（`AidlComposerHal.cpp:683`）把 `GraphicBuffer` 的 native handle 与 acquireFence 一起写进 Writer。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 一帧内的命令攒批与刷出

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant DD as HWC2 Display 与 Layer
    participant C as Hwc2 Composer
    participant W as Writer 命令队列
    participant HAL as Composer HAL
    participant R as Reader 回包解析
    SF->>DD: 设置层属性 createLayer 与 setLayerBuffer
    DD->>C: setLayerBuffer 与 setLayerCompositionType
    C->>W: mWriter 写入命令 行683 与 行710
    SF->>DD: validateDisplay 行539
    DD->>C: validateDisplay 行543
    C->>C: execute 行763 或 行827
    C->>W: getPendingCommands 行764
    W->>HAL: executeCommands 行772 或 writeQueue 行832
    HAL-->>R: CommandResultPayload 或 输出命令队列
    R->>R: parse 行778 或 行876
    R-->>C: changedCompositionTypes 与 displayRequest
    C-->>SF: 调整合成方案 必要时 acceptDisplayChanges
    SF->>DD: presentDisplay 行414
    DD->>C: presentDisplay 行417
    C->>HAL: 再次 execute 提交
    HAL-->>R: presentFence 与 releaseFences
    R-->>SF: 释放缓冲
```

**评述**：`validate` 与 `present` 各自可能触发一次 execute，但共享同一个 Writer；`AidlComposerHal.h:236-239` 与 `HidlComposerHal.h:355-358` 的注释就是这张图的文字版。

### 3.2 双轨选轨与错误升级路径

```mermaid
flowchart TD
    START["Composer create 行28"]
    DECL["isDeclared 行29"]
    AW["AIDL Writer 与 Reader"]
    HW["HIDL Writer 与 Reader"]
    EXA["AidlComposer execute 行763"]
    EXH["HidlComposer execute 行827"]
    ERRA["command.validateDisplay 或 presentDisplay 行790"]
    ERRH["VALIDATE_DISPLAY 或 PRESENT_DISPLAY 行900"]
    UP["升级为返回 Error"]
    WARN["其它命令仅 ALOGW"]
    START --> DECL
    DECL -->|已声明| AW --> EXA --> ERRA
    DECL -->|未声明| HW --> EXH --> ERRH
    ERRA --> UP
    ERRH --> UP
    ERRA --> WARN
    ERRH --> WARN
```

**评述**：两轨的错误策略一致——只有决定「这一帧能不能上屏」的三类命令出错才向 SF 返回 Error，普通属性命令失败只记日志，避免一帧因为某个无效 metadata 整体失败。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. ComposerHal 抽象层解决什么问题？
**常考厂商**：华为 / 小米 / 字节
**考点**：架构抽象
**答案**：`ComposerHal.h:87` 定义纯虚 `class Composer`（`:91` 纯虚析构、`:89` 静态工厂），让 SF 只依赖抽象；`ComposerHal.cpp:28-34` 在启动时决定具体实现。上层 `HWC2::Display` 与 `Layer`（`HWC2.h:85`、`:317`）转成对它的调用，下层 AIDL/HIDL 差异被完全屏蔽。
**加分项 / 追问**：「两轨同时编译会不会同时运行？」→ 不会，`ComposerHal.cpp:29-33` 运行期二选一。

### Q2. 本基线 AIDL/HIDL 的判定条件是什么？
**常考厂商**：OPPO / vivo / 车厂
**考点**：选轨逻辑
**答案**：`ComposerHal.cpp:29` 的 `AidlComposer::isDeclared(serviceName)`；实现在 `AidlComposerHal.cpp:214-216`，拼出 `AidlIComposer::descriptor + "/" + serviceName`（`:210-212`）后调 `AServiceManager_isDeclared`。命中 `:30` 走 AIDL，否则 `:33` 走 HIDL。
**加分项 / 追问**：「createClient 失败会回退吗？」→ 不会，`AidlComposerHal.cpp:228` 只是日志措辞，代码是 `LOG_ALWAYS_FATAL`。

### Q3. AIDL 与 HIDL 在命令序列化上最大的区别？
**常考厂商**：字节 / 大疆 / 车厂
**考点**：FMQ 对强类型数组
**答案**：HIDL 用 `CommandWriterBase` 把命令写成二进制命令队列，经 FMQ 传输（`HidlComposerHal.cpp:832` `writeQueue`、`:839` `setInputCommandQueue`、`:875` `readQueue`）；AIDL 用 `ComposerClientWriter` 攒 `DisplayCommand[]`，一次 `executeCommands`（`AidlComposerHal.cpp:772`、`IComposerClient.aidl:167`），回包是 `CommandResultPayload` 联合（`CommandResultPayload.aidl:28`）。
**加分项 / 追问**：「为什么 AIDL 不需要 FMQ？」→ AIDL 的 parcelable 本身可批量传递命令数组，无需额外共享内存队列。

### Q4. 为什么多数 setLayerXxx 不立即生效？
**常考厂商**：小米 / 荣耀
**考点**：批处理动机
**答案**：`ComposerHal.h:110-115` 定义 `resetCommands` 与 `executeCommands`；`AidlComposerHal.h:236-239` 与 `HidlComposerHal.h:355-358` 注释写明「多数公有函数只是把命令写进队列，validateDisplay 与 presentDisplay 会调 execute」。这样一帧只需 1-2 次跨进程调用。
**加分项 / 追问**：「哪些调用是立即的？」→ `createLayer`、`destroyLayer`、`createVirtualDisplay`、`destroyVirtualDisplay`（`AidlComposerHal.cpp:314-370`）直接调 client，不写队列。

### Q5. 64KiB 缓冲上限在哪，为什么要减 16？
**常考厂商**：OPPO / 快手
**考点**：缓冲设计
**答案**：`AidlComposerHal.h:245` 与 `HidlComposerHal.h:367-368` 均为 `64 * 1024 / sizeof(uint32_t) - 16`，注释说明「64KiB 减去读写指针等元数据的小空间」。Writer 超限时会走 `HidlComposerHal.cpp:832-835` 的 `NO_RESOURCES` 分支。
**加分项 / 追问**：「writeQueue 失败怎么办？」→ `HidlComposerHal.cpp:833-834` reset 后返回 `Error::NO_RESOURCES`。

### Q6. CommandEngine 这个类在哪？
**常考厂商**：腾讯 / 美团
**考点**：命名校正
**答案**：**本基线 `DisplayHardware/` 下不存在名为 `CommandEngine` 的类**（已实测 grep）。实际由两对类承担：HIDL 的 `CommandWriter`（`HidlComposerHal.h:347`）与 `CommandReader`（`:77`），AIDL 的 `ComposerClientWriter` 与 `ComposerClientReader`（`AidlComposerHal.h:49-50`、`:251-252`）。解析分发见 `HidlComposerHal.cpp:1369-1420`。
**加分项 / 追问**：「HIDL 命令枚举在哪定义？」→ `hardware/interfaces/graphics/composer/2.4/IComposerClient.hal:62`。

### Q7. createLayer 与 destroyLayer 在两轨分别怎么调？
**常考厂商**：华为 / vivo
**考点**：生命周期调用
**答案**：AIDL 在 `AidlComposerHal.cpp:349-360` 调 `mAidlComposerClient->createLayer(display, kMaxLayerBufferCount, &layer)`（`:351-352`），`:362-370` 调 `destroyLayer`；HIDL 在 `HidlComposerHal.cpp:336-349` 用 `mClient->createLayer` 加 HIDL 回调，`:351-354` 用 `destroyLayer` 并 `unwrapRet`。接口定义在 `IComposerClient.aidl:109` 与 `:145`。
**加分项 / 追问**：「bufferSlotCount 传多少？」→ `kMaxLayerBufferCount = BufferQueue::NUM_BUFFER_SLOTS + 1`（`AidlComposerHal.h:250`）。

### Q8. setLayerBuffer 和 setLayerCompositionType 到底做了什么？
**常考厂商**：字节 / 小米
**考点**：命令写入
**答案**：`AidlComposerHal.cpp:676-686` 取出 `buffer->getNativeBuffer()->handle` 后调 `mWriter.setLayerBuffer(display, layer, slot, handle, acquireFence)`（`:683`）；`:707-712` 调 `mWriter.setLayerCompositionType`（`:710`）。两者都只返回 `Error::NONE`，真正提交在 `execute`（`:763`）。HIDL 同名方法在 `HidlComposerHal.cpp:692` 与 `:758`。
**加分项 / 追问**：「Composer 层方法名是什么？」→ `setLayerCompositionType`（`ComposerHal.h:188`），`HWC2::Layer` 层才叫 `setCompositionType`（`HWC2.h:332`）。

### Q9. execute 里命令错误怎么处理？
**常考厂商**：荣耀 / 车厂
**考点**：错误策略
**答案**：AIDL 在 `AidlComposerHal.cpp:780-796` 遍历 `mReader.takeErrors()`，只有当 `command.validateDisplay || command.presentDisplay || command.presentOrValidateDisplay`（`:790`）时才把 `cmdErr.errorCode` 升级为返回 Error（`:791`），其它只 `ALOGW`（`:793`）。HIDL 在 `HidlComposerHal.cpp:894-905` 用 `mWriter.getCommand(cmdErr.location)` 还原命令，同样只升级 VALIDATE/PRESENT/PRESENT_OR_VALIDATE。
**加分项 / 追问**：「为什么要区别对待？」→ 属性命令失败不应让整帧失败，但决定上屏的命令失败必须让 SF 知道。

### Q10. registerCallback 两轨有什么共同点？
**常考厂商**：腾讯 / OPPO
**考点**：回调实时性
**答案**：AIDL 在 `AidlComposerHal.cpp:282-294` 用 `AidlIComposerCallbackWrapper`（`:287`）并 `AIBinder_setMinSchedulerPolicy(..., SCHED_FIFO, 2)`（`:288`），`:290` 调 `mAidlComposerClient->registerCallback`；HIDL 在 `HidlComposerHal.cpp:261-273` 用 `setMinSchedulerPolicy(callback, SCHED_FIFO, 2)`（`:262`），按 `mClient_2_4` 是否存在选 `registerCallback_2_4` 或 `registerCallback`（`:265-268`）。
**加分项 / 追问**：「首次注册会发生什么？」→ `HWC2.h:68-69` 说明 hotplug 回调在调用线程同步触发，这是启动时枚举主屏的来源。

---

## 5. 新手阅读指引

### 第 1 阶段：鸟瞰

#### 第 1 步：先认清抽象与命名
- **读什么**：`ComposerHal.h:17-90`、`HWC2.h:65-103`；本文 1.5 校正表。
- **为什么读**：`HWC2::Composer` 与 `Hwc2::Composer`、`CommandEngine` 与 `CommandReader` 是最容易混淆的两组名字。
- **答案要点**：纯虚接口是 `android::Hwc2::Composer`；`HWC2` 命名空间下是 Callback/Display/Layer；本基线无 `CommandEngine` 类。
- **自测**：`setCompositionType` 与 `setLayerCompositionType` 分别属于哪一层？

### 第 2 阶段：选轨主链

#### 第 2 步：读 Composer::create 与两轨构造
- **读什么**：`ComposerHal.cpp:16-36`；`AidlComposerHal.cpp:205-233`；`HidlComposerHal.cpp:190-215`。
- **为什么读**：三段代码合起来就是完整的 HAL 加载路径。
- **答案要点**：`isDeclared` → AIDL `waitForService` + `createClient`，或 HIDL `getService` + 2.4/2.3/2.1 降级。
- **自测**：`debug.sf.hwc_service_name` 能否用来强制切到 HIDL？

### 第 3 阶段：命令机制

#### 第 3 步：读 Writer/Reader 定义与 64KiB
- **读什么**：`HidlComposerHal.h:66-77`、`:340-376`；`AidlComposerHal.h:32-50`、`:235-260`；`DisplayCommand.aidl:26-37`、`:143-177`。
- **为什么读**：搞懂「攒批」的载体在两轨里长得完全不同。
- **答案要点**：HIDL 是二进制 FMQ + CommandWriterBase；AIDL 是 `DisplayCommand[]` + ComposerClientWriter；两者都是 64KiB 上限。
- **自测**：`validateDisplay` 在 AIDL 里是方法还是 DisplayCommand 的布尔字段？

#### 第 4 步：跟一遍 execute 与 parse
- **读什么**：`AidlComposerHal.cpp:763-801`；`HidlComposerHal.cpp:827-905`、`:1369-1420`；`CommandResultPayload.aidl:28-78`。
- **为什么读**：把「写入 → 刷出 → 回包 → 错误升级」闭环走通。
- **答案要点**：`getPendingCommands` → `executeCommands` → `parse` → `takeErrors` → 三类命令才升级 Error → reset。
- **自测**：某个 metadata 命令失败会让整帧返回错误吗？

### 第 4 阶段：动手验证

```bash
adb shell logcat -d -s HwcComposer | grep -iE "Loaded AIDL composer3 HAL service|failed to get hwcomposer service"
adb shell lshal | grep -i composer
adb shell dumpsys SurfaceFlinger --list
```

- **自测**：若 AIDL 服务未声明，日志里应出现 HIDL 轨的哪条日志？（`HidlComposerHal.cpp:194` 的 `failed to get hwcomposer service` 只在服务本身取不到时出现；正常回退不会打这条。）
- **注意**：`lshal` 输出格式随版本变化，以设备实测为准。

---

## 6. 边界说明

### 深入分析（强耦合的 Native/跨进程环节）

- **HAL 服务端实现**：`IComposerClient::executeCommands`（`IComposerClient.aidl:167`）之后，HAL 如何把命令映射到硬件 layer、如何驱动 DRM KMS，属厂商实现。本专题只描述 SF 侧写入与回包解析，不猜测服务端内部。
- **FMQ 机制**：`HidlComposerHal.cpp:832-886` 的 `writeQueue`、`setInputCommandQueue`、`getOutputCommandQueue`、`readQueue` 属 HIDL Fast Message Queue 边界；共享内存队列的同步细节不在本专题展开。
- **Binder 调度策略**：`AidlComposerHal.cpp:288` 与 `HidlComposerHal.cpp:262` 的 `SCHED_FIFO, 2` 只描述作用，线程池实现属 Binder 机制边界。
- **HWC2::Display 与 Layer 便捷类**：`HWC2.cpp:121-142`、`:414-425`、`:539-570` 是本专题的上层调用者，其内部状态机见专题 03。

### 简要说明（弱相关）

- 合成策略与 validate 结果如何改变 client target，见 `sf/05_composition`。
- VSync 与刷新率由回调进入 Scheduler，见 `sf/03_vsync_sync`。
- 缓冲与 fence 语义见 `sf/04_buffer_queue`。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 ComposerHAL 与 AIDL HIDL"]
    SF["SurfaceFlinger 与 HWComposer"]
    WMS["WMS 窗口属性与 Transaction"]
    IMS["InputManagerService 输入分发"]
    AMS["AMS 与 Activity 显示策略"]
    CE["compositionengine 合成输出"]
    AIDL["AIDL composer3 服务"]
    HIDL["HIDL 2.1 至 2.4 服务"]
    SELF -->|被 createHWComposer 加载| SF
    SF -->|消费 WMS 提交的层属性| WMS
    SF -->|buildWindowInfos 行3951| IMS
    WMS -->|经 WMS 间接影响| AMS
    SELF -->|提供 Display 与 Layer 能力| CE
    SELF -->|isDeclared 命中| AIDL
    SELF -->|未声明回退| HIDL
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger 与 HWComposer | `SurfaceFlinger.cpp:910` 创建，`HWComposer.cpp:89-90` 委托 `Composer::create` | `frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.cpp` | 合成编排、调用 Composer 接口 |
| WindowManagerService | 通过 Transaction 提交窗口属性与 layerStack；接口 `SurfaceComposerClient.h:505`、`:635` | `frameworks/native/libs/gui/SurfaceComposerClient.cpp:1278`、`:1979` | 决定层属性，最终变成 setLayerXxx 命令 |
| InputManagerService | `SurfaceFlinger.cpp:3951-3974` 的 `buildWindowInfos` 按 layerStack 归并窗口信息 | `SurfaceFlinger.cpp:3951`、`DisplayDevice.h:117` | 输入目标 display 判定 |
| AMS 与 ATMS | 不直接调用 Composer HAL；经 WMS 多屏策略间接影响层属性，Java 侧调用点**需核实** | 方法级描述，见 7.3 | Activity 生命周期与显示归属 |
| compositionengine | 消费 `getChangedCompositionTypes` 与 displayRequest 决定合成方案 | `CompositionEngine/include/compositionengine/Output.h:64` | 输出层列表与合成策略 |
| Composer HAL 服务 | `executeCommands` 与回调注册 | `IComposerClient.aidl:167`、`IComposer.aidl:36` | 硬件叠合、能力上报、热插拔 |

### 7.3 逐模块业务说明

**SurfaceFlinger 与 HWComposer（直接上游）**：`SurfaceFlinger.cpp:910-911` 完成加载与回调注册，`HWComposer.cpp:248-257` 的 `createLayer` 经 `HWC2::Display::createLayer`（`HWC2.cpp:127-138`）落到 `Composer::createLayer`。业务边界：SF 决定「提交什么命令」，ComposerHal 决定「命令怎么序列化、走哪条 IPC」。

**WMS（层属性的源头）**：WMS 用 `Transaction::setLayerStack`（`SurfaceComposerClient.cpp:1278`）等设置属性，SF 在 `SurfaceFlinger.cpp:3816-3852` 按 `getOutputFilter` 把 Layer 分派到 Output，最终变成 `setLayerBuffer`、`setLayerZOrder` 等命令写进 Writer。业务边界：WMS 管属性，不感知命令队列。

**IMS（输入侧消费者）**：`SurfaceFlinger.cpp:3951-3974` 以 `display->getLayerStack()` 为键归并 `DisplayDevice::InputInfo`，`:3964-3973` 处理镜像多屏的 `receivesInput` 优先级。业务边界：IMS 消费 SF 产出的窗口信息，与 HAL 命令队列无直接关系。

**AMS 与 ATMS（间接）**：本基线 ComposerHal 相关源码中没有 AMS 调用点；AMS 通过 Activity 显示策略影响 WMS 的多屏决策，再间接决定 Layer 归属。**Java 侧调用链需核实**，不编造行号。

**compositionengine 与 Composer HAL（上下游）**：`Output.h:64` 的输出层列表是命令的输入来源，`CommandResultPayload.aidl:41` 的 `changedCompositionTypes` 与 `:51` 的 `displayRequest` 是回包，SF 据此可能调 `acceptDisplayChanges`（`ComposerHal.h:122`）。两轨都只负责传输，不决定合成策略。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与命名陷阱

1. **`HWC2::Composer` 不是 HAL 接口**：`HWC2` 命名空间下是 `ComposerCallback`（`HWC2.h:70`）、`Display`（`:85`）、`Layer`（`:317`）；HAL 接口是 `android::Hwc2::Composer`（`ComposerHal.h:87`）。
2. **本基线无 `CommandEngine` 类**：实际是 `CommandWriter`/`CommandReader` 与 `ComposerClientWriter`/`ComposerClientReader`，实测 grep 已确认。
3. **`setCompositionType` 层级混淆**：Composer 层为 `setLayerCompositionType`（`ComposerHal.h:188`），`HWC2::Layer` 层为 `setCompositionType`（`HWC2.h:332`）。
4. **`createClient` 失败不回退 HIDL**：`AidlComposerHal.cpp:228` 只是日志措辞。
5. **「双轨并发」是误解**：`ComposerHal.cpp:29-33` 运行期二选一。

### 8.2 调试入口

```bash
adb shell logcat -d -s HwcComposer | grep -iE "Loaded AIDL composer3 HAL service|hwcomposer service|executeCommands failed"
adb shell lshal | grep -i composer
adb shell dumpsys SurfaceFlinger --timestats
```

对应源码：`AidlComposerHal.cpp:232`、`HidlComposerHal.cpp:194`、`AidlComposerHal.cpp:774`、`HidlComposerHal.cpp:890`。

### 8.3 版本差异（本基线现状）

- **`ComposerHal.cpp` 极简化**：整个工厂只有 36 行，双轨判定收敛到 `isDeclared` 一处；老资料里的 `loadHwcModule` 与 `hw_get_module` 式加载在本基线 SF 侧不存在。
- **AIDL 命令改为强类型**：`DisplayCommand.aidl:26` 的 parcelable 取代 HIDL 的 `IComposerClient::Command` 二进制流（`IComposerClient.hal:62`），回包是 `CommandResultPayload` union。
- **HIDL 保留版本降级**：`HidlComposerHal.cpp:197-215` 的 2.4/2.3/2.1 三级 castFrom，是兼容老厂商 HAL 的关键。
- **MTK 定制**：`AidlComposerHal.h:229-233` 与 `AidlComposerHal.cpp:670-674` 有 `setExpectedPresentTime` 占位实现，`HWC2.h:357-359` 有对应纯虚方法，属 `MTK_SF_NOTIFY_EXPECTED_PRESENT_TIME` 分支。

### 8.4 面试陷阱与衔接

- 问「AIDL/HIDL 怎么选」→ 必须先给 `ComposerHal.cpp:29`，再答 `AServiceManager_isDeclared`（`AidlComposerHal.cpp:215`）。
- 问「命令怎么攒批」→ 答 Writer 队列 + 64KiB + validate/present 触发 execute，并补两轨载体差异。
- 问「CommandEngine 在哪」→ 直接答「本基线不存在，实际是四组 Writer/Reader 类」，比硬背类名得分高。
- 专题衔接：启动与三层抽象见 `hwc/01_architecture`；Display 与 Layer 生命周期、热插拔见 `hwc/03_layer_display`；合成协商见 `sf/05_composition`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把 ComposerHAL 从「看过类名」练成「讲得出机制」：先用 ZPD 定位对双轨与命令缓冲的掌握程度，再走费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到新场景。每处卡壳都回到本文行号补源码证据。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 HAL 是硬件抽象层，知道 SF 通过接口向底层发命令 | 能说出「为什么 SF 不直接调驱动」 | 答不出回看 1.1 与 1.2 |
| 最近发展区（借力可学会） | `Composer::create` 唯一选轨、AIDL 声明判定与绑定、HIDL 2.4/2.3/2.1 降级、Writer/Reader 攒批与 64KiB 上限、execute 错误升级策略 | 借助 2.1-2.6 的代码锚点，能复述「setLayerXxx 写队列 → validate/present 触发 execute → parse 回包 → 三类命令才升级 Error」 | 先看 2.2/2.3/2.5 → 合上文档口述 → 只在不顺处回看对应行号 |
| 超出当前区（暂不要求） | HAL 服务端如何映射硬件 layer、FMQ 共享内存同步细节、Binder 线程池实现 | 知道属于 HAL 服务端与内核/Binder 边界即可 | 读第 6 章边界说明，不猜测服务端内部 |

**先行组织者（读前 30 秒）**：把 ComposerHAL 想成「翻译公司的两个前台」——AIDL 是新前台、HIDL 是旧前台，SF 进门先问新前台在不在（`isDeclared`）；不管走哪个前台，平时说的每句话都先记在便签本上（Writer 队列），直到要「审核」或「上映」（validate/present）才一次性交给后台，后台回一张结果单（Reader 解析）。

**本专题 3 个代码锚点（记住这 3 处，双轨与批处理就散不了）**：
1. `ComposerHal.cpp:28-34`：`Composer::create` 用 `AidlComposer::isDeclared(serviceName)` 完成运行期二选一。
2. `AidlComposerHal.cpp:763-801` 的 `execute()` 与 `HidlComposerHal.cpp:827-905` 的 `execute`：两轨的攒批刷出与错误升级。
3. `HidlComposerHal.h:368` 与 `AidlComposerHal.h:245`：两轨一致采用的 64KiB 命令缓冲上限。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 FMQ、parcelable、Binder 这些词，讲清「SF 怎么跟底层显示服务对话」以及「为什么改一个属性不会立刻跨进程」。

**我的 30 秒人话版**：
> SF 要给底层显示服务交代一帧画面怎么叠，但底层可能有两套新旧接口。SF 启动时先看新接口在不在，在就用新的，不在才用旧的。选定之后，SF 每次设置某一层的位置、颜色、用哪块画布，都先写进一本便签本，并不马上送出去；等要问「这样叠行不行」或者「开始显示」时，才把整本便签一次交过去。对方处理完回一张结果单，SF 再看单子上有没有决定这一帧能不能显示的报错，普通小错只记个日志。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「新接口在不在」到底怎么问 | `AidlComposerHal.cpp:214-216` 调 `AServiceManager_isDeclared`，实例名由 `:210-212` 拼 `descriptor + "/" + serviceName` | 判定条件是 servicemanager 中 AIDL composer3 实例是否已声明，不是磁盘上有没有库 |
| 便签本有多大、写满了怎么办 | `HidlComposerHal.h:368` 与 `AidlComposerHal.h:245` 的 `64 * 1024 / sizeof(uint32_t) - 16` | 两轨都是 64KiB 上限，减 16 个 uint32 留给读写指针等元数据 |
| 普通属性命令出错会不会让整帧失败 | `AidlComposerHal.cpp:790-791` 只对 validate/present/presentOrValidate 升级错误，其它 `ALOGW` | 只有决定「这帧能不能上屏」的三类命令错误才返回给 SF |

**本轮过关标准**：合上文档，能用「两个前台 + 便签本 + 一次交单 + 结果单」讲清一帧的命令流转，并说出「为什么大多数 setLayerXxx 不会立刻生效」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的命名与边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：HIDL 轨拿服务时为什么要从 2.4、2.3 到 2.1 逐级 `castFrom`？
   - **答**：先用最基础的 `V2_1::IComposer::getService` 拿到服务，再按 2.4 → 2.3 → 2.1 逐级降级，并把 client 填进多个版本成员，后续按成员是否为空选新接口。
   - **源码证据**：`HidlComposerHal.cpp:190-215` 的 `行 197`、`行 206`、`行 215`，以及 `HidlComposerHal.cpp:265-268` 的 `registerCallback_2_4` 分支。
2. **追问**：`CommandEngine` 这个类在源码哪里？
   - **答**：本基线不存在同名类；命令引擎被拆成写入侧与解析侧两对类——HIDL 的 `CommandWriter`/`CommandReader`，AIDL 的 `ComposerClientWriter`/`ComposerClientReader`。
   - **源码证据**：`HidlComposerHal.h:347`、`:77`；`AidlComposerHal.h:49-50`、`:251-252`；2.5 节的实测 grep 说明。
3. **追问**：`setCompositionType` 和 `setLayerCompositionType` 是同一个方法吗？
   - **答**：不是。Composer 层叫 `setLayerCompositionType`，`HWC2::Layer` 便捷类层才叫 `setCompositionType`。
   - **源码证据**：`ComposerHal.h:188`、`AidlComposerHal.cpp:707-712`、`HWC2.h:332-333`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`HWC2::Composer` 就是 HAL 接口」→ 错。`HWC2` 命名空间下是 `ComposerCallback`、`Display`、`Layer`（`HWC2.h:70`、`:85`、`:317`），HAL 接口是 `android::Hwc2::Composer`（`ComposerHal.h:87`）。
- **反例 2**：「`createClient` 失败会回退 HIDL」→ 错。`AidlComposerHal.cpp:228` 只是日志措辞，代码是 `LOG_ALWAYS_FATAL`。
- **反例 3**：「双轨同时编译就会同时运行」→ 错。`ComposerHal.cpp:29-33` 运行期二选一，同一时刻只有一条轨道在工作。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `ComposerHal.cpp:29` 的判定条件与 `AidlComposerHal.cpp:215` 的实现 → 回看 2.2 与 2.3。
2. 把 64KiB 缓冲说成 HIDL 独有 → 回看 2.5 的对比表与 `AidlComposerHal.h:245`。
3. 解释不了「为什么只有 validate/present 的报错会返回给 SF」→ 回看 2.6 与 3.2。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清双轨与命令批处理，并能把「先声明判定再选实现、命令攒批再刷出」的框架迁移到其他 HAL 场景。

**三句话压缩版**：
1. **是什么**：`Hwc2::Composer` 是 SF 侧纯虚 HAL 接口（`ComposerHal.h:87`），下挂 `AidlComposer` 与 `HidlComposer` 两份实现，运行期二选一。
2. **怎么走**：`ComposerHal.cpp:29` 用 `isDeclared` 选轨 → setLayerXxx 只写 Writer 队列 → validate/present 触发 `AidlComposerHal.cpp:763` 或 `HidlComposerHal.cpp:827` 的 execute → Reader 解析回包 → 三类命令错误升级。
3. **为什么/边界**：攒批把一帧跨进程次数压到 1-2 次；64KiB 上限约束单帧命令量；HAL 服务端与 FMQ 同步属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 先画 `Hwc2::Composer` 方框，向下分叉 `AidlComposer`（左）与 `HidlComposer`（右），分叉口标 `isDeclared` 行 29 → 两侧各画「Writer 队列（64KiB）」→ 汇入「validate / present 触发 execute」→ 再分叉回包：AIDL 的 `DisplayCommand[]` + `CommandResultPayload` 与 HIDL 的 FMQ 二进制流 + `CommandReader::parse` → 右侧画一个判断框「validate/present/presentOrValidate？」→ 是则返回 Error，否则 `ALOGW`。

**迁移题（换场景仍用同一框架）**：
- 问题：如果某厂商同时提供 HIDL 2.4 与 AIDL composer3，一条新的 HAL 应如何兼顾新旧设备？请用本文的双轨框架给出思路。
- 参考思路：编译期双 include（`ComposerHal.cpp:21-22`）保留两套实现，运行期用「声明判定」选轨；新轨用强类型 parcelable 批量调用，旧轨保留版本 `castFrom` 降级；上层只依赖纯虚接口 `ComposerHal.h:87`，不感知差异。
- **参考思路的正确性提示**：本文只实测了 composer 的双轨机制，其他 HAL 是否采用同一写法不能直接照搬，答题时应说明这是机制层面的迁移。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「选轨 → 写队列 → execute → parse → 错误升级」主链，并标出 `行 29`、`行 763`、`行 790`。
2. 解释 AIDL 与 HIDL 在命令载体上的差异，并说出 64KiB 与减 16 的原因。
3. 给定「某层属性设置后没生效」，从 Writer 队列、execute 触发点、错误升级策略三方面给出排查顺序。

**回到原文补课路径**：
- 选轨与绑定：回看 2.2、2.3、2.4。
- 命令缓冲与刷出：回看 2.5、2.6 与第 3 章时序图。
- 命名陷阱：回看 1.5 与 8.1。
- 面试巩固：回看第 4 章 Q1-Q10；上下游读 `hwc/01_architecture`、`hwc/03_layer_display`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
