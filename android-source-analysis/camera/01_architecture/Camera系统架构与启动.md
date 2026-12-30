# Camera 系统架构与启动（功能 01）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/av/camera/cameraserver/main_cameraserver.cpp`、`frameworks/av/services/camera/libcameraservice/CameraService.cpp`、`common/CameraProviderManager.cpp`、`common/Camera2ClientBase.cpp`、`hardware/interfaces/camera/provider/2.4/ICameraProvider.hal`、`device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml`。
> 一句话摘要：相机链路是一条跨五个进程/接口层的长链——App 的 Camera2/NDK 调 `cameraserver` 的 Binder 服务，`CameraService` 再通过 `CameraProviderManager` 枚举 HIDL 2.6（基线运行期）或 AIDL（manifest 已声明 internal/0，但无厂商实现）的 Provider，最终由厂商 HAL 的 `ICameraDeviceSession` 把请求下到驱动与 ISP。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Android 相机栈不是「一个服务」，而是**五层职责链**：

| 层 | 组件 | 进程 | 职责 |
|---|---|---|---|
| 1 | Camera2 Java API / Camera NDK | App 进程 | 面向开发者的枚举、打开、会话、请求、取帧接口 |
| 2 | `ICameraService` Binder 接口 | App ↔ cameraserver | 跨进程门面：连接设备、查询能力、监听状态、手电筒 |
| 3 | `CameraService` + `CameraDeviceClient` | cameraserver | 权限、仲裁、会话生命周期、把 API2 请求翻译成 HAL 请求 |
| 4 | `CameraProviderManager` | cameraserver | 枚举 Provider、打开 HAL 设备、按 HIDL/AIDL 双轨选择传输 |
| 5 | Camera HAL Provider / Device / Session | 厂商 HAL 进程 | 配置流、下发 capture request、回填 capture result 与 buffer |

- 第 1 层的入口是 `CameraManager.openCamera`（`frameworks/base/core/java/android/hardware/camera2/CameraManager.java:825`）。
- 第 2 层的服务注册发生在 `main_cameraserver.cpp:36` 的 `CameraService::instantiate()`。
- 第 3 层的服务初始化发生在 `CameraService::onFirstRef`（`CameraService.cpp:165`）。
- 第 4 层的双轨选择在 `CameraProviderManager::initialize`（`CameraProviderManager.cpp:153`）。
- 第 5 层的 HIDL 契约由 `ICameraProvider.hal`（`hardware/interfaces/camera/provider/2.4/ICameraProvider.hal`）定义，基线 manifest 声明的是 **2.6**。

### 1.2 为什么（Why）——6 个设计要点

1. **进程隔离保稳定**：相机 HAL 与编解码、Sensor 驱动强耦合，任何 HAL 崩溃都不能拖垮 App。因此 `cameraserver` 独立进程（`main_cameraserver.cpp:25` 的 `main`），App 通过 Binder 访问；HAL 进程再由 `CameraProviderManager` 托管。
2. **HAL 版本可演进**：`ICameraProvider.hal:121` 的 `getCameraIdList` 与 `:187` 的 `getCameraDeviceInterface_V3_x` 是跨版本稳定契约；2.6 只在 2.5 之上追加并发查询，不破坏旧接口。源码同时保留 AIDL 目录，是为后续切换到 `android.hardware.camera.provider.ICameraProvider` 留出双轨能力。
3. **枚举与打开分离**：`CameraService::enumerateProviders`（`CameraService.cpp:202`）只在服务启动时枚举一次，之后通过 `ICameraProviderCallback` 收热插拔；App 的 `getCameraIdList` 走缓存，避免每次调用都跨进程问 HAL。
4. **打开前先仲裁**：`CameraService::connectHelper` 在真正 `makeClient` 之前先做 `validateConnectLocked`（调用点 `CameraService.cpp:1791`）与 `handleEvictionsLocked`（调用点 `:1809`），把权限、独占、优先级冲突挡在 HAL 之外。
5. **双轨传输收敛在一个工厂**：`Camera2ClientBase::initializeImpl`（`common/Camera2ClientBase.cpp:97`）根据 `IPCTransport` 在 `HidlCamera3Device`（`:118`）与 `AidlCamera3Device`（`:123`）之间二选一，上层 `Camera3Device` 逻辑不分叉。
6. **能力查询与打开解耦**：`getCameraCharacteristics` 可以在不打开相机的情况下拿到静态能力（`CameraService.cpp:741`），这是相机 App 做流配置、多摄选择的前提，也避免了「先开再问」的资源浪费。

### 1.3 怎么做（How）

一句话：**App 调 `CameraManager.openCamera` → Binder 到 `CameraService::connectDevice` → `connectHelper` 做权限与仲裁 → `makeClient` 造出 `CameraDeviceClient` → `client->initialize` 进入 `Camera2ClientBase` → 按传输类型 new 出 `HidlCamera3Device` 或 `AidlCamera3Device` → `Camera3Device` 通过 `CameraProviderManager` 打开 HAL Session → HAL 回调 `processCaptureResult` 把帧送回**。详见第 2、3、7 章。

### 1.4 五层架构总图

```mermaid
graph TD
    APP["App 进程 Camera2 或 CameraNDK"]
    SVC["cameraserver CameraService"]
    MGR["CameraProviderManager"]
    HIDL["HIDL Provider 2.6"]
    AIDL["AIDL Provider 源码已带"]
    HALDEV["厂商 Camera HAL Device Session"]
    DRV["V4L2 驱动 与 ISP"]
    APP -->|Binder ICameraService| SVC
    SVC --> MGR
    MGR -->|基线运行期| HIDL
    MGR -->|预留双轨| AIDL
    HIDL --> HALDEV
    AIDL --> HALDEV
    HALDEV --> DRV
```

**评述**：图中 `MGR` 是唯一同时认识 HIDL 与 AIDL 的组件。基线 manifest 同时声明了 AIDL v1 `internal/0` 与 HIDL 2.6 `internal/1`，但产品只构建 HIDL 2.6 的厂商实现，`tryToAddAidlProvidersLocked` 找不到可用的 AIDL 服务实现，双轨运行期只走 HIDL；源码路径是完整的，切 AIDL 时不需要改上层。

### 1.5 本基线事实（先对齐口径）

| 事实 | 证据 |
|---|---|
| Provider 版本为 HIDL **2.6**，instance 为 `internal/1` | `device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml` |
| 产品包包含 `android.hardware.camera.provider@2.6-service-mediatek` 与 `-impl-mediatek` | `device/mediatek/vendor/common/device-camera.mk` |
| AIDL 已声明 `internal/0`，但产品未构建 AIDL 厂商实现 | `hardware/interfaces/camera/provider/aidl`、`hardware/interfaces/camera/device/aidl` |
| manifest 的 HIDL 实例是 `internal/1`，MTK `service.cpp:130` 注册的是 `internal/0`；实际以 `lshal` 为准 | `manifest_cameraprovider.xml`、`mtkcam3/main/hal/service/service.cpp` |
| 厂商 HAL 实现在 `mtkcam3`，Provider 入口在 `main/hal/entry/hidl/provider/2.6/` | 基线源码树实读 |

> 结论：阅读本文时，**「双轨」是源码能力，不是基线运行态**。不要把 AIDL 当成当前实际链路。

---

## 2. 核心代码剖析

### 2.1 知识点一：cameraserver 进程与 Binder 服务注册

```cpp
// frameworks/av/camera/cameraserver/main_cameraserver.cpp 行 25-42（实测）
int main(int argc __unused, char** argv __unused)
{
    signal(SIGPIPE, SIG_IGN);

    // 行 30-31：为 HIDL 调用准备 5 个线程，cameraserver 既发 HIDL 也收 HIDL
    hardware::configureRpcThreadpool(5, /*willjoin*/ false);

    sp<ProcessState> proc(ProcessState::self());
    sp<IServiceManager> sm = defaultServiceManager();
    ALOGI("ServiceManager: %p", sm.get());
    CameraService::instantiate();              // 行 36：注册 ICameraService
    ALOGI("ServiceManager: %p done instantiate", sm.get());
    ProcessState::self()->startThreadPool();
    IPCThreadState::self()->joinThreadPool();
}
```

**描述**：`CameraService::instantiate()` 是 `BinderService<CameraService>` 的模板方法，作用是把 `CameraService` 以服务名 `media.camera` 注册到 ServiceManager。注册完成后 `joinThreadPool()` 让主线程进入 Binder 循环。

**为什么 5 个 HIDL 线程**：cameraserver 不只是 Binder 服务端，它还要作为 HIDL 客户端调用厂商 Provider；HAL 回调（`processCaptureResult`）也走 HIDL 线程。线程太少会让「请求下发」和「结果回调」互相堵。

```mermaid
sequenceDiagram
    participant Z as init
    participant M as main_cameraserver
    participant SM as ServiceManager
    participant CS as CameraService
    Z->>M: 启动 cameraserver
    M->>M: configureRpcThreadpool 5
    M->>CS: instantiate
    CS->>SM: addService media.camera
    M->>M: startThreadPool 与 joinThreadPool
```

### 2.2 知识点二：CameraService 的第一次引用与服务初始化

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 165-216（实测，节选）
void CameraService::onFirstRef()
{
    ALOGI("CameraService process starting");
    BnCameraService::onFirstRef();

    BatteryNotifier& notifier(BatteryNotifier::getInstance());
    notifier.noteResetCamera();
    notifier.noteResetFlashlight();

    status_t res = INVALID_OPERATION;
    res = enumerateProviders();                 // 行 202 起：枚举所有 Provider
    if (res == OK) {
        mInitialized = true;
    }

    mUidPolicy = new UidPolicy(this);
    mUidPolicy->registerSelf();
    mSensorPrivacyPolicy = new SensorPrivacyPolicy(this);
    mSensorPrivacyPolicy->registerSelf();
    // ...
}

// 行 202 起
status_t CameraService::enumerateProviders() {
    std::vector<std::string> deviceIds;
    {
        Mutex::Autolock l(mServiceLock);
        if (nullptr == mCameraProviderManager.get()) {
            mCameraProviderManager = new CameraProviderManager();
            res = mCameraProviderManager->initialize(this);   // 行 211：初始化 HAL 管理器
            // ...
        }
        mCameraProviderManager->setUpVendorTags();
        mFlashlight = new CameraFlashlight(mCameraProviderManager, this);
        mFlashlight->findFlashUnits();
    }
    // ...
}
```

**描述**：`onFirstRef` 是 `RefBase` 首次被强引用时触发的钩子。`CameraService::instantiate()` 注册服务后，ServiceManager 持有强引用，于是 `onFirstRef` 被调用。它做三件事：初始化 HAL 管理器、注册 UID/Sensor 隐私策略、初始化闪光灯枚举。

**关键时序**：`onFirstRef` 先 `enumerateProviders`，再 `registerSelf`。这保证相机枚举完成前，App 即使拿到服务引用也读不到半初始化状态。`mInitialized` 作为总开关，`getCameraInfo`/`getCameraCharacteristics` 都会先检查它。

### 2.3 知识点三：ProviderManager 双轨枚举

```cpp
// frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp 行 153-170（实测）
status_t CameraProviderManager::initialize(wp<CameraProviderManager::StatusListener> listener,
        HidlServiceInteractionProxy* hidlProxy) {
    std::lock_guard<std::mutex> lock(mInterfaceMutex);
    if (hidlProxy == nullptr) {
        ALOGE("%s: No valid service interaction proxy provided", __FUNCTION__);
        return BAD_VALUE;
    }
    mListener = listener;
    mDeviceState = 0;
    auto res = tryToInitAndAddHidlProvidersLocked(hidlProxy);  // 行 162：先 HIDL
    if (res != OK) {
        return res;
    }
    res = tryToAddAidlProvidersLocked();                       // 行 167：再 AIDL
    IPCThreadState::self()->flushCommands();
    return res;
}
```

**描述**：枚举顺序是**先 HIDL、后 AIDL**。`tryToInitAndAddHidlProvidersLocked`（`:108`）通过 `IServiceManager::getService` 拿到 `android.hardware.camera.provider@2.x::ICameraProvider`；`tryToAddAidlProvidersLocked`（`:133`）通过 AIDL 的 `AServiceManager_getService` 拿 `android.hardware.camera.provider.ICameraProvider`。两者都把结果塞进 `mProviders`。

**为什么先 HIDL**：Android 13 时代仍有大量厂商 HAL 停留在 HIDL；先枚举 HIDL 可以保持旧设备的启动耗时不变，AIDL 只是追加。若某设备两种都声明，`mUniqueCameraIds` 会去重（`CameraProviderManager.cpp:1923` 插入、`:1942` 删除），避免同一逻辑相机出现两次。

```mermaid
flowchart TD
    A["CameraProviderManager.initialize"] --> B["tryToInitAndAddHidlProvidersLocked"]
    B --> C{"HIDL 服务存在"}
    C -->|是| D["注册 ProviderInfo 并收集 cameraId"]
    C -->|否| E["跳过"]
    D --> F["tryToAddAidlProvidersLocked"]
    E --> F
    F --> G{"AIDL 服务存在"}
    G -->|是| H["注册 AIDL ProviderInfo"]
    G -->|否| I["保持仅 HIDL"]
    H --> J["flushCommands"]
    I --> J
```

### 2.4 知识点四：HAL 契约的最小面

```java
// hardware/interfaces/camera/provider/2.4/ICameraProvider.hal 行 80-121（实测）
setCallback(ICameraProviderCallback callback) generates (Status status);   // 行 80
getVendorTags() generates (Status status, vec<VendorTagSection> sections); // 行 99
getCameraIdList()
    generates (Status status, vec<string> cameraDeviceNames);               // 行 121

// 行 187
getCameraDeviceInterface_V3_x(string cameraDeviceName) generates
    (Status status, android.hardware.camera.device@3.2::ICameraDevice device);
```

**描述**：Provider 只做三件事——上报设备列表、上报厂商 Tag、按名字交出 `ICameraDevice`。真正打开相机、配流、下发请求在 `ICameraDevice` 与 `ICameraDeviceSession`：

- `ICameraDevice.getCameraCharacteristics`（`hardware/interfaces/camera/device/3.2/ICameraDevice.hal:82`）返回静态能力。
- `ICameraDevice.open`（`:175`）传入 `ICameraDeviceCallback`，返回 `ICameraDeviceSession`。
- `ICameraDeviceSession.configureStreams`（`hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal:167`）配流。
- `ICameraDeviceCallback.processCaptureResult`（`hardware/interfaces/camera/device/3.2/ICameraDeviceCallback.hal:36`）回帧。
- 3.7 追加 `configureStreams_3_7`（`hardware/interfaces/camera/device/3.7/ICameraDeviceSession.hal:85`）与 `processCaptureRequest_3_7`（`:122`），支持更细的 buffer 管理。

**表：HIDL 契约与 AIDL 契约对照**

| 能力 | HIDL（基线运行期） | AIDL（源码已带） |
|---|---|---|
| Provider 枚举 | `ICameraProvider.hal:121` | `ICameraProvider.aidl` 的 `getCameraIdList` |
| 回调注册 | `ICameraProvider.hal:80` | `ICameraProvider.aidl` 的 `setCallback` |
| 设备获取 | `ICameraProvider.hal:187` | `ICameraProvider.aidl` 的 `getCameraDeviceInterface` |
| 结果回帧 | `ICameraDeviceCallback.hal:36` | `ICameraDeviceCallback.aidl:69` 的 `notify`、`:151` 的 `processCaptureResult` |
| 传输 | hwbinder + HIDL 序列化 | binder + Stable AIDL |

> 表中 AIDL 行号标注「约」的地方，写作时以实际文件为准；不要直接引用本表当唯一证据。

### 2.5 知识点五：从 App 到 HAL Session 的 open 主链

```java
// frameworks/base/core/java/android/hardware/camera2/CameraManager.java 行 672-704（实测，节选）
private CameraDevice openCameraDeviceUserAsync(String cameraId,
        CameraDevice.StateCallback callback, Executor executor, final int uid,
        final int oomScoreOffset) throws CameraAccessException {
    CameraCharacteristics characteristics = getCameraCharacteristics(cameraId);
    // ...
    CameraDeviceImpl deviceImpl = new CameraDeviceImpl(
            cameraId, callback, executor, characteristics,
            physicalIdsToChars, targetSdkVersion, mContext);
    ICameraDeviceCallbacks callbacks = deviceImpl.getCallbacks();
    ICameraService cameraService = CameraManagerGlobal.get().getCameraService();
    // 行 700：真正跨进程
    cameraUser = cameraService.connectDevice(callbacks, cameraId,
            mContext.getOpPackageName(), mContext.getAttributionTag(), uid,
            oomScoreOffset, mContext.getApplicationInfo().targetSdkVersion);
    // ...
}
```

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1789-1870（实测，节选）
// 行 1791：权限与基本合法性
if(!(ret = validateConnectLocked(cameraId, clientName8,
        /*inout*/clientUid, /*inout*/clientPid, /*out*/originalClientPid)).isOk()) {
    return ret;
}
// 行 1809：独占与驱逐仲裁
if ((err = handleEvictionsLocked(cameraId, originalClientPid, effectiveApiLevel, ...)) != NO_ERROR) {
    // -EBUSY -> ERROR_CAMERA_IN_USE；-EUSERS -> ERROR_MAX_CAMERAS_IN_USE
}
// 行 1852 起：造客户端
if(!(ret = makeClient(this, cameraCb, clientPackageName, systemNativeClient,
        clientFeatureId, cameraId, api1CameraId, facing, orientation,
        clientPid, clientUid, getpid(), deviceVersionAndTransport,
        effectiveApiLevel, overrideForPerfClass, /*out*/&tmp)).isOk()) {
    return ret;
}
client = static_cast<CLIENT*>(tmp.get());
// 行 1865：客户端初始化，进入 Camera2ClientBase
err = client->initialize(mCameraProviderManager, monitorTags);
```

```cpp
// frameworks/av/services/camera/libcameraservice/common/Camera2ClientBase.cpp 行 97-139（实测，节选）
status_t Camera2ClientBase<TClientBase>::initializeImpl(TProviderPtr providerPtr,
        const String8& monitorTags) {
    res = TClientBase::startCameraOps();                 // 行 105：AppOps 记账
    res = providerPtr->getCameraIdIPCTransport(..., &providerTransport);  // 行 110
    switch (providerTransport) {
        case IPCTransport::HIDL:                          // 行 116
            mDevice = new HidlCamera3Device(...);          // 行 118
            break;
        case IPCTransport::AIDL:                          // 行 121
            mDevice = new AidlCamera3Device(...);          // 行 123
            break;
    }
    res = mDevice->initialize(providerPtr, monitorTags);  // 行 137
    res = mDevice->setNotifyCallback(weakThis);           // 行 145
}
```

**描述**：这一段是全链路最容易被面试官追问的地方，三个关键判断点：

1. **权限在 connectHelper 内做**，不在 App 侧。App 只负责在 Manifest 声明 `android.permission.CAMERA`，`validateConnectLocked`（`CameraService.cpp:1174`）会用 `checkPermission` 校验。
2. **独占/驱逐在同一次持锁周期内做**：`handleEvictionsLocked`（`:1385`）会根据客户端优先级决定「踢掉谁」或返回 `-EBUSY`。因此 App 侧看到的 `ERROR_CAMERA_IN_USE` 不是 HAL 报的，而是框架仲裁的结果。
3. **传输类型由 Provider 决定**：`getCameraIdIPCTransport` 返回 HIDL 或 AIDL，`Camera2ClientBase` 据此 new 不同的 `Camera3Device`；这是双轨真正落地的地方，不是上层 Java 分叉。

```mermaid
sequenceDiagram
    participant App as App Camera2
    participant CM as CameraManager
    participant CS as CameraService
    participant PM as CameraProviderManager
    participant HAL as 厂商 HAL
    App->>CM: openCamera cameraId
    CM->>CM: openCameraDeviceUserAsync 行672
    CM->>CS: connectDevice 行700
    CS->>CS: connectHelper 行1756
    CS->>CS: validateConnectLocked 行1174
    CS->>CS: handleEvictionsLocked 行1385
    CS->>CS: makeClient 行1852
    CS->>PM: openSession
    PM->>HAL: ICameraDevice.open
    HAL-->>PM: ICameraDeviceSession
    PM-->>CS: Camera3Device 初始化完成
    CS-->>App: onOpened 回调
```

### 2.6 知识点六：枚举结果的可见性

```cpp
// frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp 行 1849-1945（实测，节选）
CameraProviderManager::ProviderInfo::ProviderInfo(...) {
    // ...
    // 行 1923：把 HAL 上报的 cameraId 插入去重集合
    mUniqueCameraIds.insert(id);
}
// 行 1942：设备移除时从集合删除
mUniqueCameraIds.erase(id);
```

**描述**：`ProviderInfo` 把每个 Provider 的相机 id 收进 `mUniqueCameraIds`。`CameraProviderManager::getCameraDeviceIds()` 遍历所有 Provider 汇总，`CameraService` 再按 `SystemCameraKind` 分成 public / system-only / hidden-secure 三类。App 默认只能看到 public 与有权限的 system-only。

**表：相机可见性分类**

| 类型 | 谁能看到 | 典型场景 |
|---|---|---|
| `PUBLIC` | 所有持有 CAMERA 权限的 App | 后视、前视、外接 USB 相机 |
| `SYSTEM_ONLY_CAMERA` | 持有 `SYSTEM_CAMERA` 的客户端 | 车内监控、DMS |
| `HIDDEN_SECURE_CAMERA` | 仅系统/厂商客户端 | 支付级人脸、DRM 场景 |

> 这一层「可见性」是 C 平台定制最常改的地方：车机上的倒车相机通常要隐藏给普通 App，只暴露给系统相机服务。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant Init as init
    participant Svc as cameraserver
    participant CS as CameraService
    participant PM as CameraProviderManager
    participant PH as HIDL Provider 2.6
    participant App as App
    Init->>Svc: 启动服务
    Svc->>CS: instantiate 行36
    CS->>CS: onFirstRef 行165
    CS->>PM: initialize 行211
    PM->>PH: getCameraIdList 行121
    PH-->>PM: 设备名列表
    PM-->>CS: 枚举完成
    App->>CS: getCameraIdList
    CS-->>App: 可见相机 id
    App->>CS: getCameraCharacteristics
    CS->>PM: getCameraCharacteristics 行358
    PM->>PH: ICameraDevice.getCameraCharacteristics
    PH-->>App: 静态能力
    App->>CS: connectDevice 行700
    CS->>CS: connectHelper 行1756
    CS->>PM: openSession
    PM->>PH: ICameraDevice.open
    PH-->>CS: ICameraDeviceSession
    CS-->>App: onOpened
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 相机为什么要有 cameraserver，而不是让 App 直接调 HAL？

**常考厂商**：华为 / 小米 / OPPO / 字节跳动
**考点**：进程隔离与权限模型
**答案**：
- `cameraserver` 是独立进程，入口 `main_cameraserver.cpp:25`，服务注册在 `:36`。HAL 崩溃只影响 cameraserver，App 通过 Binder 收到 `ERROR_DISCONNECTED` 后可重连。
- 权限在服务端统一校验：`CameraService::validateConnectLocked`（`CameraService.cpp:1174`）用 `checkPermission` 检查 `android.permission.CAMERA`，App 无法绕过。
- 独占与仲裁集中在 `handleEvictionsLocked`（`:1385`），避免多个 App 直接抢 HAL。
- **加分项**：cameraserver 还承担 AppOps 记账（`Camera2ClientBase.cpp:104` 的 `startCameraOps`），用于隐私指示器和后台限制。

### Q2. 相机枚举发生在什么时候？热插拔怎么感知？

**常考厂商**：小米 / 荣耀 / 大疆
**考点**：Provider 枚举与回调
**答案**：
- 服务首次被引用时 `CameraService::onFirstRef`（`CameraService.cpp:165`）调用 `enumerateProviders`（`:202`）。
- `CameraProviderManager::initialize`（`CameraProviderManager.cpp:153`）先 HIDL（`:162`）后 AIDL（`:167`）。
- 热插拔由 `ICameraProviderCallback.cameraDeviceStatusChange`（`hardware/interfaces/camera/provider/2.4/ICameraProviderCallback.hal:47`）上报，`CameraService` 更新状态并通知 `ICameraServiceListener`。
- **追问**：为什么 App 调 `getCameraIdList` 不会每次都跨进程？因为服务端缓存了 `mUniqueCameraIds`，App 侧 `CameraManager` 也缓存了 id 列表（`CameraManager.java:216`）。

### Q3. HIDL 与 AIDL 双轨在相机栈里是怎么选的？

**常考厂商**：OPPO / vivo / 比亚迪
**考点**：传输选择点
**答案**：
- 枚举阶段 `CameraProviderManager::initialize` 同时尝试 HIDL（`:162`）与 AIDL（`:167`）。
- 打开阶段 `CameraProviderManager::ProviderInfo::DeviceInfo3::getCameraIdIPCTransport` 返回具体传输类型。
- `Camera2ClientBase::initializeImpl`（`common/Camera2ClientBase.cpp:97`）按 `IPCTransport` 分支：HIDL 走 `HidlCamera3Device`（`:118`），AIDL 走 `AidlCamera3Device`（`:123`）。
- 基线 manifest 同时声明 AIDL v1 与 HIDL 2.6，但只构建 HIDL 2.6 厂商实现，因此运行期实际是 HIDL；AIDL 是接口预留。
- **加分项**：两者最终都继承 `Camera3Device`，所以 `configureStreams`/`processCaptureResult` 的上层逻辑不分叉。

### Q4. `connectDevice` 和 `connect` 有什么区别？

**常考厂商**：字节跳动 / 美团
**考点**：API1 与 API2 的入口
**答案**：
- `CameraService::connect`（`CameraService.cpp:1589`）是 **API1** 入口，参数是 `ICameraClient`，返回 `ICamera`。
- `CameraService::connectDevice`（`:1675`）是 **API2** 入口，参数是 `ICameraDeviceCallbacks`，返回 `ICameraDeviceUser`。
- 两者最终都汇入 `connectHelper`（`:1756`），只是模板参数 `CLIENT` 不同。
- **追问**：API1 的 `Camera` 客户端在 API2 时代由 shim 层适配，`effectiveApiLevel` 决定走哪条初始化路径。

### Q5. 相机打开失败 `ERROR_CAMERA_IN_USE` 是谁返回的？

**常考厂商**：华为 / 小米 / 理想汽车
**考点**：仲裁返回值
**答案**：
- 不是 HAL 直接返回，而是 `CameraService::handleEvictionsLocked`（`CameraService.cpp:1385`）返回 `-EBUSY`，`connectHelper` 在 `:1816-1818` 转成 `ERROR_CAMERA_IN_USE`。
- `-EUSERS` 转成 `ERROR_MAX_CAMERAS_IN_USE`，表示并发路数超限。
- `-ENODEV` 转成 `ERROR_DISCONNECTED`，表示设备不存在。
- **加分项**：驱逐策略会保留高优先级客户端（如系统相机、前台应用），踢掉低优先级客户端；这就是「打开相机时其他 App 被断开」的根因。

### Q6. `CameraProviderManager` 为什么需要 `mInterfaceMutex`？

**常考厂商**：OPPO / 荣耀
**考点**：并发与锁
**答案**：
- `initialize` 全程持 `mInterfaceMutex`（`CameraProviderManager.cpp:155`），因为 `mProviders` 会被枚举线程与热插拔回调同时访问。
- 打开/关闭时 `getCameraCharacteristics`（`:358`）也要拿同一把锁，保证「枚举到的设备」与「打开时的设备」一致。
- **追问**：`CameraService` 自己还有 `mServiceLock`，它保护的是服务状态与连接/仲裁流程；`CameraProviderManager` 的 `mInterfaceMutex` 保护 Provider 列表与 HAL 接口。排查死锁时要分别确认两把锁的持有点，不要混为一谈。

### Q7. 相机能力查询为什么不打开相机也能拿到？

**常考厂商**：小米 / vivo
**考点**：静态元数据
**答案**：
- `ICameraDevice.getCameraCharacteristics`（`hardware/interfaces/camera/device/3.2/ICameraDevice.hal:82`）在 `open` 之前就可调用。
- `CameraService::getCameraCharacteristics`（`CameraService.cpp:741`）只做权限与可见性过滤，不触发 `open`。
- 这让 App 可以先读 `SCALER_STREAM_CONFIGURATION_MAP`、`LENS_FACING`（`CameraCharacteristics.java:1604`）再做流配置。
- **加分项**：`getCameraCharacteristics` 对 system-only 相机会隐藏部分字段，普通 App 看到的能力集可能比系统客户端少。

### Q8. 厂商 HAL 的 Provider 最少要实现哪些方法？

**常考厂商**：比亚迪 / 大疆 / 蔚来
**考点**：HAL 契约
**答案**：
- `setCallback`（`ICameraProvider.hal:80`）、`getVendorTags`（`:99`）、`getCameraIdList`（`:121`）、`getCameraDeviceInterface_V3_x`（`:187`）。
- 设备侧要实现 `getCameraCharacteristics`（`ICameraDevice.hal:82`）、`open`（`:175`）、`setTorchMode`（`:142`）。
- 会话侧要实现 `configureStreams`（`ICameraDeviceSession.hal:167`）、`processCaptureRequest`、`flush`、`close`。
- **追问**：如果只实现 `getCameraDeviceInterface_V1_x`（`:184`），会走 API1 shim，不适合新项目。

### Q9. `cameraserver` 挂了会怎样？

**常考厂商**：腾讯 / 阿里
**考点**：服务存活与重连
**答案**：
- App 侧 `CameraManagerGlobal` 持有 `ICameraService` 的 Binder 代理，服务死亡会触发 `binderDied`，后续调用抛 `CameraAccessException`。
- 已打开的 `CameraDeviceImpl` 会收到 `onDisconnected`（`CameraDevice.java` 的 `StateCallback` 回调），App 必须重新 `openCamera`。
- cameraserver 由 init 托管（`cameraserver.rc`），死亡后会被重新拉起。
- **加分项**：重连不是自动的，App 需要在 `onDisconnected` 里重建整条会话，不能只重开 `CameraDevice`。

### Q10. 为什么相机链路里既有 HIDL 线程池又有 Binder 线程池？

**常考厂商**：字节跳动 / 快手
**考点**：线程模型
**答案**：
- `main_cameraserver.cpp:30-31` 配置了 5 个 HIDL 线程，因为 cameraserver 要作为客户端调用厂商 HAL，同时接收 HAL 的 `processCaptureResult` 回调。
- Binder 线程池服务 App 的 `ICameraService` 调用，两者职责不同。
- 如果 HIDL 线程不足，HAL 回调会排队，表现为「预览卡顿但 CPU 不高」。
- **追问**：`Camera3Device` 内部还有自己的 request thread / callback thread，见 04 篇。

---

## 5. 新手阅读指引

### 第 1 步：先把五层架构立起来

- **读什么**：本文 1.1 的表格 + 1.4 架构图。
- **为什么读**：先知道「谁调谁」，后面读代码才不会把 `CameraService` 和 `CameraProviderManager` 混成一个东西。
- **答案要点**：
  1. App 只认识 `CameraManager` 与 `ICameraService`。
  2. `CameraService` 管权限与仲裁，`CameraProviderManager` 管 HAL 枚举。
  3. HAL 的 `ICameraDeviceSession` 才是请求真正下发的地方。
- **自测问题**：`getCameraCharacteristics` 会打开相机吗？答案：不会。

### 第 2 步：跟一遍服务启动

- **读什么**：`frameworks/av/camera/cameraserver/main_cameraserver.cpp` 行 25-42；`CameraService.cpp` 行 165-235。
- **为什么读**：启动顺序决定了「为什么 App 第一次调 `getCameraIdList` 就能拿到结果」。
- **答案要点**：
  1. `instantiate` 注册服务。
  2. `onFirstRef` 触发枚举。
  3. `enumerateProviders` 创建 `CameraProviderManager` 并 `initialize`。
- **自测问题**：枚举失败时 `mInitialized` 是什么？答案：保持 false，后续调用返回 `ERROR_DISCONNECTED` 类错误。

### 第 3 步：跟一遍 open 主链

- **读什么**：`CameraManager.java` 行 672-704；`CameraService.cpp` 行 1756-1870；`Camera2ClientBase.cpp` 行 97-141。
- **为什么读**：这是面试与排障最高频的链路。
- **答案要点**：
  1. 权限在 `validateConnectLocked`。
  2. 仲裁在 `handleEvictionsLocked`。
  3. 传输选择在 `initializeImpl` 的 `switch`。
- **自测问题**：`ERROR_CAMERA_IN_USE` 是 HAL 返回的吗？答案：不是，是 `handleEvictionsLocked`。

### 第 4 步：动手验证

```bash
# 看当前相机服务与设备
adb shell dumpsys media.camera | head -80

# 看 Provider 声明
adb shell dumpsys media.camera | grep -i "provider\|device"

# 看相机相关日志
adb logcat -s CameraService CameraProviderManager Camera3Device
```

**观察点**：`dumpsys media.camera` 开头会打印 `Number of camera devices` 与每个 id 的映射；如果这里为空，先查 HAL 服务是否起来，而不是查 App。

---

## 6. 边界说明

**深入分析**：
- HIDL/AIDL 的序列化与线程模型：本文只讲到「谁调用谁」与接口行号；具体 `hidl_vec`、FMQ、Stable AIDL 的内存拷贝细节见 HAL 专题（04 篇）。
- `Camera3Device` 的请求队列与 buffer 管理：见 07 篇数据流。

**简要说明**：
- V4L2 驱动、ISP 固件、Sensor 上电时序属于厂商 HAL 内部，本文不猜测实现。
- `cameraserver` 的 SELinux 策略、`media.camera` 服务名权限，属于平台定制范畴，排障时用 `dmesg | grep avc` 辅助定位。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    CAM["Camera 系统"]
    CAM --> APP["App 进程 Camera2 与 NDK"]
    CAM --> CS["cameraserver"]
    CAM --> PM["CameraProviderManager"]
    CAM --> HAL["厂商 Camera HAL"]
    CAM --> MEDIA["MediaCodec 与 MediaRecorder"]
    CAM --> SF["SurfaceFlinger"]
    CAM --> PERM["Permission 与 AppOps"]
    CAM --> SE["SELinux 与 init"]
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件(相对 AOSP 根) | 处理的主要业务 |
|---|---|---|---|
| App 进程 | `ICameraService.connectDevice`、`ICameraDeviceUser` | `CameraManager.java`、`CameraDeviceImpl.java` | 枚举、打开、会话、请求、取帧 |
| CameraProviderManager | `initialize`、`openSession` | `common/CameraProviderManager.cpp` | HAL 枚举、HIDL/AIDL 双轨、设备打开 |
| 厂商 HAL | `ICameraProvider`、`ICameraDeviceSession` | `hardware/interfaces/camera/**`、`mtkcam3/**` | 配流、请求下发、结果回填 |
| MediaCodec/MediaRecorder | 接收相机 `Surface` | `MediaCodec.java:2308`、`MediaRecorder.java:221` | 录像、硬编码 |
| SurfaceFlinger | 预览 `Surface` 上屏 | `SurfaceView.java:302` | 预览显示、合成 |
| Permission/AppOps | `checkPermission`、`startCameraOps` | `CameraService.cpp:1174`、`Camera2ClientBase.cpp:104` | 权限、隐私指示、后台限制 |
| SELinux/init | 服务域、设备节点 | `cameraserver.rc`、`sepolicy` | 服务拉起、节点访问控制 |

### 7.3 逐模块业务说明

**App 进程**：只负责「表达意图」——要哪个相机、什么流、什么请求。它不直接碰 HAL，所有资源申请都通过 `ICameraService`。App 侧的 `CameraDeviceImpl` 是 Binder 代理，真正的状态机在 cameraserver。

**CameraProviderManager**：cameraserver 内部的「HAL 路由器」。它把 HIDL 与 AIDL 的差异收敛掉，对上层只暴露 `ProviderInfo` 与 `DeviceInfo3`。平台定制如果要加一个虚拟相机，通常是在这一层注册一个新的 Provider。

**厂商 HAL**：负责「把请求变成硬件动作」。`configureStreams` 决定 ISP 输出几路、什么格式；`processCaptureRequest` 把 3A 参数写进 sensor/ISP；`processCaptureResult` 把 buffer 与元数据回填。HAL 不关心 App 是谁，只认 session。

**MediaCodec/MediaRecorder**：相机只是「生产者」，编码器是「消费者」。录像时 `MediaRecorder.getSurface`（`MediaRecorder.java:221`）把编码器输入 Surface 交给相机会话，帧不经过 App 内存，直接进编码器。

**SurfaceFlinger**：预览时相机输出到 `SurfaceView` 的 Surface，SF 负责合成上屏。相机链路只保证「帧按时到 BufferQueue」，上屏延迟由 SF/HWC 决定。

**Permission/AppOps**：`validateConnectLocked` 与 `startCameraOps` 是两道闸门——前者决定「能不能开」，后者决定「开了是否被记录、是否被后台策略限制」。

**SELinux/init**：cameraserver 的域必须能访问 HAL 的 hwbinder 服务与 `/dev/video*` 节点；权限缺失的典型现象是 `dmesg` 里 `avc: denied`，而不是 App 报错。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 `CameraService` 当成 HAL 实现**：`CameraService` 只是 Binder 门面与仲裁器，真正的 HAL 在厂商进程。看到 `CameraService.cpp` 里有 `configureStreams` 字样，不要以为它在配流。
2. **把 AIDL 当成基线运行态**：源码有 AIDL 目录、manifest 也声明了 AIDL `internal/0`，都不代表厂商实现了 AIDL provider。判断运行态要看 manifest 声明、产品包与 `lshal` 里是否真有可用的 AIDL 服务。
3. **混淆 `connect` 与 `connectDevice`**：前者 API1，后者 API2；新项目只看 `connectDevice`。
4. **以为 `getCameraIdList` 每次都会问 HAL**：服务端有缓存，热插拔靠回调更新。

### 8.2 调试入口

```bash
# 服务是否起来
adb shell service list | grep media.camera
adb shell dumpsys media.camera

# HAL 服务（HIDL）
adb shell lshal | grep camera

# 关键日志
adb logcat -s CameraService CameraProviderManager Camera3Device HidlCameraProvider
```

### 8.3 版本差异

- Android 13 的 AOSP 已带 AIDL camera provider 接口，但多数厂商仍以 HIDL 2.6/2.7 交付；切 AIDL 的收益主要是去掉 hwbinder 与 HIDL 序列化开销，上层 API 不变。
- `CameraProviderManager::initialize` 的双轨顺序（先 HIDL 后 AIDL）是 Android 13 的实现；更早版本没有 AIDL 分支。
- 3.7 的 `processCaptureRequest_3_7` 与 `configureStreams_3_7` 增加了 buffer 管理能力；本基线 Provider 声明为 2.6，具体 device session 版本由 provider 返回的 `ICameraDevice` 决定，不能仅凭 provider 版本断言 3.7 不走。

### 8.4 面试陷阱

- **陷阱**：「相机打开失败一定是 HAL 问题」。正确回答：先看 `handleEvictionsLocked` 的返回值，`ERROR_CAMERA_IN_USE` 是框架仲裁，不是 HAL。
- **陷阱**：「AIDL 比 HIDL 快所以一定用 AIDL」。正确回答：要看厂商 HAL 是否实现、产品是否构建；基线的运行态仍是 HIDL。
- **高分思路**：把「枚举 → 能力 → 打开 → 配流 → 请求 → 回帧」六段串起来，每段指出一个真实行号，比背概念更有说服力。

### 8.5 与其他专题的衔接

- App 侧完整接入：见 02 篇《Camera2 应用层接入》。
- CameraService 的权限与仲裁细节：见 03 篇《CameraService 与相机服务》。
- HAL 接口与厂商实现：见 04 篇《Camera HAL3 与 Provider 接入》。
- 帧数据如何从 HAL 回到 App：见 07 篇《数据流与 Buffer 管理》。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读会」变成「讲得出」：先用 ZPD 判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Binder 跨进程调用、Android 服务进程概念、相机 App 调用系统能力 | 不看本文能说出「为什么相机有独立服务进程」 | 答不出先补 Binder 基础；否则直接进入 1.1 五层表 |
| 最近发展区（借力可学会） | 五层职责链、`onFirstRef` 触发枚举、Provider 双轨选择、`connectHelper` 三步仲裁、HIDL 契约最小面 | 借助 2.1-2.5 代码锚点，能复述「枚举 → 能力 → 打开 → 配流」四段主链 | 先看 2.3/2.5 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | 厂商 `mtkcam3` 内部实现、V4L2/ISP 上电时序、SELinux 策略编写、AIDL 序列化内存拷贝 | 知道它们属于厂商 HAL、内核与平台定制边界即可，不要求能改 | 读第 6 章边界说明；后续看 04 篇与 HAL 专题 |

**先行组织者（读前 30 秒）**：把相机链路想成「办事大厅」——App 是办事人，`cameraserver` 是窗口（查权限、排队仲裁），`CameraProviderManager` 是内部通讯录（认识 HIDL/AIDL 两套外线），厂商 HAL 是后台车间（真正干活）；窗口只转办、不生产。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `main_cameraserver.cpp` 行 36 的 `CameraService::instantiate()`：服务以 `media.camera` 注册进 ServiceManager。
2. `CameraService.cpp` 行 165 的 `onFirstRef` 与行 202 的 `enumerateProviders`：首次引用即完成 HAL 枚举。
3. `Camera2ClientBase.cpp` 行 97 的 `initializeImpl`：按 `IPCTransport` 在 `HidlCamera3Device`（行 118）与 `AidlCamera3Device`（行 123）之间二选一。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 HIDL、AIDL、Binder 这些词，把「App 拍一张照片要走哪几个窗口」讲明白。

**我的 30 秒人话版**：
> 手机里管相机的不是某个 App，而是一个常驻的「相机办事处」。App 想拍照先去办事处登记排队，办事处检查你有没有拍照许可、有没有别人占着、谁该让位；排上了，办事处再把请求交给真正控制镜头的「厂商车间」，车间把画面送回来。所以「相机被别人占着」多半是办事处排队时拒绝了，不是镜头坏了。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 办事处什么时候开张、名单哪来 | `main_cameraserver.cpp` 行 36 注册服务；`CameraService.cpp` 行 165 `onFirstRef` 调行 202 `enumerateProviders`（2.1、2.2 节） | 服务第一次被系统引用时就把所有相机名单列好，之后靠热插拔回调更新 |
| 办事处的「通讯录」怎么认识两种车间 | `CameraProviderManager.cpp` 行 153 `initialize` 先调行 162 HIDL、再调行 167 AIDL（2.3 节） | 通讯录先找旧式车间（HIDL），再找新式车间（AIDL），基线只构建了 HIDL 2.6 实现 |
| 排队被拒是谁的意思 | `CameraService.cpp` 行 1791 `validateConnectLocked` 与行 1809 `handleEvictionsLocked`（2.5 节） | 拒单是办事处自己判断的，和车间无关 |
| 为什么不开机也能问「能拍多大」 | `CameraService.cpp` 行 741 `getCameraCharacteristics`（1.2 节） | 登记表上静态能力先查，不用等车间开工 |

**本轮过关标准**：合上文档，能用「办事处 + 通讯录 + 车间」讲清一次 open 的全过程，并说出「打开失败先查排队拒绝而不是先怪 HAL」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：既然源码里 AIDL 目录是完整的，为什么基线运行期仍只走 HIDL？
   - **答**：双轨是源码能力；manifest 虽声明了 AIDL `internal/0`，但产品包只构建了 HIDL 2.6 名下的 `-service-mediatek` 与 `-impl-mediatek`，`tryToAddAidlProvidersLocked`（行 167）找不到可用实现；且 manifest 的 HIDL 实例是 `internal/1`、MTK `service.cpp:130` 注册 `internal/0`，实际要以 `lshal` 为准。
   - **源码证据**：1.5 节事实表；2.3 节 `CameraProviderManager.cpp` 行 153-170。
2. **追问**：`ERROR_CAMERA_IN_USE` 是 HAL 返回的吗？
   - **答**：不是。`handleEvictionsLocked`（行 1809 调用点，定义见 `CameraService.cpp:1385`）仲裁失败返回 `-EBUSY`，`connectHelper` 在行 1816-1818 转成该错误；`-EUSERS` 转 `ERROR_MAX_CAMERAS_IN_USE`。
   - **源码证据**：2.5 节代码段；Q5。
3. **追问**：`getCameraCharacteristics` 会打开相机吗？打开前能拿到哪些能力？
   - **答**：不会。`CameraService.cpp:741` 只做权限与可见性过滤，`ICameraDevice.getCameraCharacteristics`（`ICameraDevice.hal:82`）在 `open` 前即可调用，静态元数据如 `SCALER_STREAM_CONFIGURATION_MAP`、`LENS_FACING` 由此得到。
   - **源码证据**：1.2 节第 6 点；Q7；`ICameraProvider.hal:121` 与 `ICameraDevice.hal:82`。
4. **追问**：`connect` 和 `connectDevice` 都汇入 `connectHelper`（行 1756），那差别在哪？
   - **答**：`connect`（行 1589）是 API1 入口，参数 `ICameraClient`、返回 `ICamera`；`connectDevice`（行 1675）是 API2 入口，参数 `ICameraDeviceCallbacks`、返回 `ICameraDeviceUser`，仅模板参数 `CLIENT` 不同。
   - **源码证据**：Q4；2.5 节主链。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「manifest 声明了 AIDL，就说明运行时用 AIDL」→ 错。声明不等于构建，也不等于可用实现；基线运行态是 HIDL 2.6（1.5 节、8.1 节）。
- **反例 2**：「`CameraService` 里出现 `configureStreams` 字样就是在配流」→ 错。它是 Binder 门面和仲裁器，配流在厂商 HAL 的 `ICameraDeviceSession.configureStreams`（`ICameraDeviceSession.hal:167`），见 8.1 节第 1 条。
- **反例 3**：「`getCameraIdList` 每次都跨进程问 HAL」→ 错。服务端枚举一次后缓存于 `mUniqueCameraIds`（`CameraProviderManager.cpp:1923` 插入、`:1942` 删除），App 侧 `CameraManager` 也有缓存，热插拔靠 `ICameraProviderCallback.hal:47` 上报（Q2）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「App 调服务」，说不出 `main_cameraserver.cpp:36` 与 `CameraService.cpp:165` → 回看 2.1、2.2。
2. 把 HIDL 与 AIDL 的枚举顺序说反，或把 AIDL 当成运行态 → 回看 2.3、1.5 节与 8.1 节。
3. 说不出「权限 `validateConnectLocked`、仲裁 `handleEvictionsLocked`、造客户端 `makeClient` 行 1852」三段的先后 → 回看 2.5 节与 Q5。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把「服务门面 + 管理器 + 契约层」的框架迁移到其他服务的启动链路。

**三句话压缩版**：
1. **是什么**：Android 相机是五层职责链，`CameraService` 管权限与仲裁，`CameraProviderManager` 管 HAL 枚举与双轨，厂商 HAL 的 `ICameraDeviceSession` 才真正下发请求。
2. **怎么走**：`instantiate` 行 36 注册服务 → `onFirstRef` 行 165 调 `enumerateProviders` 行 202 → App `connectDevice` → `connectHelper` 行 1756 做 `validateConnectLocked` 行 1791 与 `handleEvictionsLocked` 行 1809 → `makeClient` 行 1852 → `initializeImpl` 行 97 选 `HidlCamera3Device`/`AidlCamera3Device` → HAL Session。
3. **为什么/边界**：进程隔离保稳定、枚举与打开分离、仲裁在框架内完成；AIDL 是源码能力不是基线运行态；厂商 `mtkcam3`、V4L2/ISP、SELinux 属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部五个方框：App（`CameraManager.openCamera`）→ `cameraserver`（`CameraService` + `CameraProviderManager`）→ HIDL Provider 2.6（实线）/ AIDL Provider（虚线，标「源码预留」）→ 厂商 HAL Device/Session → V4L2/ISP → 在 `CameraService` 方框里竖排三格：权限 1791、仲裁 1809、造客户端 1852 → 在 `CameraProviderManager` 框旁标「两把锁：`mServiceLock` 与 `mInterfaceMutex`」。

**迁移题（换场景仍用同一框架）**：
- 问题：把本文的「服务门面 → 管理器枚举 → 双轨契约」与 SurfaceFlinger 或 MediaCodec 服务的启动做类比，哪些设计是跨服务复用的？
- 参考思路：服务进程在 `main` 中 `instantiate` 后由 `onFirstRef` 完成一次性初始化；门面只做权限/仲裁；能力查询与资源打开分离；版本契约按「先旧后新再候选」方式枚举并去重。答题时以本文行号为准，其他服务只做机制类比，不引用未核行号。
- **参考思路的正确性提示**：跨服务类比的实现在本文基线未核，答题时只给设计模式描述。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出五层架构图并标出 `main_cameraserver.cpp:36`、`CameraService.cpp:202`、`Camera2ClientBase.cpp:97`。
2. 解释 `ERROR_CAMERA_IN_USE` 的完整产生路径，以及为什么它能在没有 HAL 参与时发生。
3. 给定「`dumpsys media.camera` 为空」，按「服务是否存在 → Provider 是否起来 → manifest/产品包」顺序给出排查步骤。

**回到原文补课路径**：
- 服务启动：回看 2.1、2.2 与 5 节第 2 步。
- 双轨枚举与契约：回看 2.3、2.4 与 8.3 节。
- open 主链与仲裁：回看 2.5 与 Q4、Q5。
- 周边与调试：回看第 6、7 章；App 接入见 02 篇，HAL 细节见 04 篇。

---

> 本文行号均来自基线源码树实测；若你的代码基线不同，请先确认 Provider 版本与 manifest 声明，再对照行号。
> 反馈与勘误：lzxDchaser@126.com

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
