# CameraService 与相机服务（功能 03）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/av/services/camera/libcameraservice/CameraService.cpp`、`CameraService.h`、`common/CameraProviderManager.cpp`、`common/Camera2ClientBase.cpp`、`frameworks/av/camera/aidl/android/hardware/ICameraService.aidl`、`frameworks/av/camera/cameraserver/main_cameraserver.cpp`。
> 一句话摘要：`CameraService` 是相机栈的「前台接待 + 保安 + 调度员」——它把 App 的 `ICameraService` 调用翻译成 HAL 操作，同时在打开前完成权限校验、系统相机可见性过滤、多客户端优先级仲裁，最后把请求交给 `Camera3Device`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

`CameraService` 是运行在 `cameraserver` 进程中的 Binder 服务，实现 `ICameraService` 接口。它的职责可以拆成五块：

| 职责 | 入口 | 说明 |
|---|---|---|
| 服务注册 | `CameraService::instantiate()` | 向 ServiceManager 注册 `media.camera` |
| HAL 枚举 | `CameraService::enumerateProviders()` | 创建并初始化 `CameraProviderManager` |
| 打开设备 | `connectDevice` / `connect` | API2/API1 两个入口，汇入 `connectHelper` |
| 权限与仲裁 | `validateConnectLocked` / `handleEvictionsLocked` | 权限、系统相机可见性、优先级驱逐 |
| 状态与手电筒 | `addListener` / `setTorchMode` | 相机可用性回调、闪光灯控制 |

- 服务启动：`main_cameraserver.cpp:25` 的 `main`，`:36` 的 `CameraService::instantiate()`。
- 服务初始化：`CameraService.cpp:165` 的 `onFirstRef`，`:202` 的 `enumerateProviders`。
- API2 入口：`CameraService.cpp:1675` 的 `connectDevice`。
- 统一实现：`CameraService.cpp:1756` 的 `connectHelper`。

### 1.2 为什么（Why）——6 个设计要点

1. **权限必须服务端校验**：App 可以伪造参数，但 `validateConnectLocked`（`CameraService.cpp:1174`）在服务端用 `checkPermission` 校验 `android.permission.CAMERA`，客户端无法绕过。
2. **系统相机要分级可见**：车机上的 DMS/倒车相机不能给普通 App。`shouldRejectSystemCameraConnection` 与 `SystemCameraKind` 把相机分成 `PUBLIC`、`SYSTEM_ONLY_CAMERA`、`HIDDEN_SECURE_CAMERA`，不同客户端看到不同集合。
3. **单相机独占要有仲裁**：一台相机同时只能给一个客户端（多数 HAL 的实现约束）。`handleEvictionsLocked`（`:1385`）用进程优先级分数决定「谁留下、谁被踢」。
4. **API1 与 API2 共用一套底层**：`connect`（`:1589`）与 `connectDevice`（`:1675`）只是不同模板参数，最终都走 `connectHelper`（`:1756`），避免两套维护。
5. **锁外做耗时操作**：`handleEvictionsLocked` 在真正 `disconnect` 被驱逐客户端前**先释放 `mServiceLock`**（注释在 `:1542`，`unlock` 在 `:1544`），防止在持锁状态下回调/断连导致死锁。这是相机服务里最重要的锁纪律。
6. **状态查询与打开解耦**：`getCameraCharacteristics`（`:741`）、`getCameraInfo`（`:678`）、`addListener`（`:2545`）都不需要打开相机，降低资源占用，也让 App 能在打开前完成能力筛选。

### 1.3 怎么做（How）

一句话：**App 调 `ICameraService.connectDevice` → `CameraService::connectDevice` 做参数归一 → `connectHelper` 取 `mServiceLock` → `validateConnectLocked` 校验权限/设备 → `handleEvictionsLocked` 做优先级仲裁 → `makeClient` 造 `CameraDeviceClient` → `client->initialize` 进入 `Camera2ClientBase` → 由 `CameraProviderManager` 打开 HAL session**。详见第 2 章。

### 1.4 服务内部结构图

```mermaid
graph TD
    BINDER["ICameraService Binder 门面"]
    CS["CameraService"]
    VL["validateConnectLocked 权限校验"]
    EV["handleEvictionsLocked 优先级仲裁"]
    AC["ActiveClientManager 活动客户端表"]
    PM["CameraProviderManager HAL 枚举"]
    CL["CameraDeviceClient 与 Camera2ClientBase"]
    CD["Camera3Device HIDL 或 AIDL"]
    BINDER --> CS
    CS --> VL
    CS --> EV
    EV --> AC
    CS --> PM
    CS --> CL
    CL --> CD
```

**评述**：`ActiveClientManager` 是仲裁的数据基础。它维护「哪个相机被哪个 PID 持有、优先级多少」；`handleEvictionsLocked` 只是基于这张表做决策。平台定制如果要改「谁能抢谁」，改的是优先级策略，不是连接流程。

### 1.5 命名辨析：Camera2Client、CameraDeviceClient、Camera3Device

服务端有三个名字里带 Camera2/Camera3 的类，职责完全不同，混起来就会把「App API」和「HAL3 实现」当成同一层：

| 类 | 文件 | 角色 | 对应 App 侧 |
|---|---|---|---|
| `Camera2Client` | `api1/Camera2Client.cpp:48` | **API1** 兼容客户端（`android.hardware.Camera`） | 旧 Camera API |
| `CameraDeviceClient` | `api2/CameraDeviceClient.cpp:71` | **API2** 客户端（`android.hardware.camera2`） | Camera2 |
| `Camera2ClientBase` | `common/Camera2ClientBase.h:29-30` | 两个客户端的公共模板基类 | 无（服务端内部） |
| `Camera3Device` | `device3/Camera3Device.h:75` | HAL3 设备实现，管请求线程与流 | 无（服务端内部） |

**连接入口也分两条**：

- `CameraService::connect`（`CameraService.cpp:1589`）：API1，参数是 `ICameraClient`，最终造 `Camera2Client`；
- `CameraService::connectDevice`（`:1675`）：API2，参数是 `ICameraDeviceCallbacks`，最终造 `CameraDeviceClient`；
- 两者都走 `connectHelper`（`:1756`）→ `makeClient`（`:940`）→ `client->initialize`。

**在 `initialize` 里才分 HIDL/AIDL**：

```cpp
// frameworks/av/services/camera/libcameraservice/common/Camera2ClientBase.cpp 行 97-123 实测
status_t Camera2ClientBase<TClientBase>::initializeImpl(...) {
    // ...
    switch (providerPtr->getIPCTransport()) {
        case IPCTransport::HIDL:
            mDevice = new HidlCamera3Device(...);      // 行 118
            break;
        case IPCTransport::AIDL:
            mDevice = new AidlCamera3Device(...);      // 行 123
            break;
    }
}
```

**评述**：

- `Camera2Client` 的「2」指的是它实现的是 **API1 兼容层**（内部走 Camera2/HAL3 栈），不是「Camera2 API 的客户端」；真正的 Camera2 客户端是 `CameraDeviceClient`。
- 无论 API1 还是 API2，最终都创建 `Camera3Device`，再通过 `ICameraDeviceSession` 调 HAL。**Camera3 不是 App API，是 HAL3 的设备侧实现**。
- 所以「Camera2 和 Camera3 有什么区别」的标准答案是：**一个是 App 侧 Java API，一个是服务端 HAL3 设备实现；API1/API2 是客户端差异，Camera3/HAL3 是服务端与 HAL 的契约**。详见 `02_camera2_app` 的 1.5 节与本章 Q6。

---

## 2. 核心代码剖析

### 2.1 知识点一：服务注册与首次引用

```cpp
// frameworks/av/camera/cameraserver/main_cameraserver.cpp 行 25-42（实测）
int main(int argc __unused, char** argv __unused)
{
    signal(SIGPIPE, SIG_IGN);
    hardware::configureRpcThreadpool(5, /*willjoin*/ false);   // 行 30-31
    sp<ProcessState> proc(ProcessState::self());
    sp<IServiceManager> sm = defaultServiceManager();
    CameraService::instantiate();                              // 行 36
    ProcessState::self()->startThreadPool();
    IPCThreadState::self()->joinThreadPool();
}
```

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 165-200（实测，节选）
void CameraService::onFirstRef()
{
    ALOGI("CameraService process starting");
    BnCameraService::onFirstRef();
    BatteryNotifier& notifier(BatteryNotifier::getInstance());
    notifier.noteResetCamera();
    notifier.noteResetFlashlight();

    status_t res = INVALID_OPERATION;
    res = enumerateProviders();                                // 行 202 起
    if (res == OK) {
        mInitialized = true;
    }
    mUidPolicy = new UidPolicy(this);
    mUidPolicy->registerSelf();
    mSensorPrivacyPolicy = new SensorPrivacyPolicy(this);
    mSensorPrivacyPolicy->registerSelf();
    // ...
}
```

**描述**：`instantiate` 把服务挂到 ServiceManager；第一次被强引用时触发 `onFirstRef`，完成 HAL 枚举与策略注册。`mInitialized` 是总开关：枚举失败时后续 `connectDevice` 会在 `validateConnectLocked` 返回 `ERROR_DISCONNECTED`。

**为什么先枚举再注册策略**：`UidPolicy` 与 `SensorPrivacyPolicy` 会影响相机可用性，必须在 HAL 枚举后立刻建立，否则 App 可能在策略生效前打开相机。

### 2.2 知识点二：Provider 枚举与 HAL 双轨

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 202-235（实测，节选）
status_t CameraService::enumerateProviders() {
    std::vector<std::string> deviceIds;
    {
        Mutex::Autolock l(mServiceLock);
        if (nullptr == mCameraProviderManager.get()) {
            mCameraProviderManager = new CameraProviderManager();
            res = mCameraProviderManager->initialize(this);    // 行 211
            if (res != OK) {
                ALOGE("%s: Unable to initialize camera provider manager: %s (%d)", ...);
                return res;
            }
        }
        mCameraProviderManager->setUpVendorTags();
        if (nullptr == mFlashlight.get()) {
            mFlashlight = new CameraFlashlight(mCameraProviderManager, this);
        }
        res = mFlashlight->findFlashUnits();
    }
    // ...
}
```

```cpp
// frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp 行 153-170（实测）
status_t CameraProviderManager::initialize(wp<StatusListener> listener,
        HidlServiceInteractionProxy* hidlProxy) {
    std::lock_guard<std::mutex> lock(mInterfaceMutex);
    // ...
    auto res = tryToInitAndAddHidlProvidersLocked(hidlProxy);   // 行 162
    if (res != OK) {
        return res;
    }
    res = tryToAddAidlProvidersLocked();                        // 行 167
    IPCThreadState::self()->flushCommands();
    return res;
}
```

**描述**：`CameraProviderManager` 同时支持 HIDL 与 AIDL。枚举顺序是先 HIDL（`:162`）后 AIDL（`:167`）；每个 Provider 的相机 id 会进入 `mUniqueCameraIds` 去重。

**本基线事实**：device manifest 同时声明 AIDL v1 `internal/0` 与 HIDL 2.6 `internal/1`，但产品只构建 HIDL 2.6 的厂商实现，AIDL 分支找不到可用的服务实现，运行期只走 HIDL。源码里的 AIDL 路径是接口预留，不代表当前实际链路。另需注意：manifest 的 HIDL 实例写作 `internal/1`，而 MTK `service.cpp:130` 注册的是 `internal/0`，两者不一致；实际枚举结果以设备上的 `lshal`、`dumpsys media.camera` 为准。

**表：Provider 枚举结果对上层的影响**

| 枚举结果 | 上层表现 |
|---|---|
| 至少一个 Provider 成功 | `mInitialized=true`，`getCameraIdList` 有值 |
| HIDL 成功、AIDL 失败 | 正常运行，只是没有 AIDL 设备 |
| 全部失败 | `mInitialized=false`，打开返回 `ERROR_DISCONNECTED` |

### 2.3 知识点三：连接主链

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1675-1755（实测，节选）
Status CameraService::connectDevice(
        const sp<ICameraDeviceCallbacks>& cameraCb,
        const String16& cameraId, const String16& clientPackageName,
        const std::optional<String16>& clientFeatureId,
        int clientUid, int oomScoreOffset, int targetSdkVersion,
        /*out*/ sp<ICameraDeviceUser>* device) {

    if (CameraServiceProxyWrapper::isCameraDisabled()) {        // 策略禁用
        return STATUS_ERROR(ERROR_DISABLED, "Camera disabled by device policy");
    }
    if (oomScoreOffset > 0 &&
            !hasPermissionsForSystemCamera(callingPid, uid)) {  // 提升优先级需系统权限
        return STATUS_ERROR(ERROR_PERMISSION_DENIED, ...);
    }
    ret = connectHelper<ICameraDeviceCallbacks, CameraDeviceClient>(
            cameraCb, id, /*api1CameraId*/-1, clientPackageNameAdj,
            systemNativeClient, clientFeatureId, clientUid, USE_CALLING_PID,
            API_2, /*shimUpdateOnly*/false, oomScoreOffset, targetSdkVersion,
            /*out*/client);                                     // 行 1731 起
    *device = client;
    // ...
}
```

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1756-1870（实测，节选）
Status CameraService::connectHelper(...) {
    // 行 1791：权限与基本合法性
    if(!(ret = validateConnectLocked(cameraId, clientName8, ...)).isOk()) {
        return ret;
    }
    // 行 1809：优先级仲裁
    if ((err = handleEvictionsLocked(cameraId, originalClientPid, effectiveApiLevel,
            IInterface::asBinder(cameraCb), clientName8, oomScoreOffset,
            systemNativeClient, &clientTmp, &partial)) != NO_ERROR) {
        switch (err) {
            case -ENODEV: return STATUS_ERROR_FMT(ERROR_DISCONNECTED, ...);
            case -EBUSY:  return STATUS_ERROR_FMT(ERROR_CAMERA_IN_USE, ...);
            case -EUSERS: return STATUS_ERROR_FMT(ERROR_MAX_CAMERAS_IN_USE, ...);
        }
    }
    // 行 1852：造客户端
    if(!(ret = makeClient(this, cameraCb, clientPackageName, systemNativeClient,
            clientFeatureId, cameraId, api1CameraId, facing, orientation,
            clientPid, clientUid, getpid(), deviceVersionAndTransport,
            effectiveApiLevel, overrideForPerfClass, /*out*/&tmp)).isOk()) {
        return ret;
    }
    client = static_cast<CLIENT*>(tmp.get());
    // 行 1865：客户端初始化
    err = client->initialize(mCameraProviderManager, monitorTags);
}
```

**描述**：`connectHelper` 是相机服务的「总调度」。它先做同步校验（权限、设备存在、可用性），再做异步/耗时的仲裁（可能踢人），最后创建客户端并初始化 HAL。任何一步失败都会映射成稳定的错误码。

**错误码映射表**

| 内部错误 | 对外错误 | App 侧表现 |
|---|---|---|
| `-ENODEV` | `ERROR_DISCONNECTED` | 相机不存在/被移除 |
| `-EBUSY` | `ERROR_CAMERA_IN_USE` | 被更高优先级占用 |
| `-EUSERS` | `ERROR_MAX_CAMERAS_IN_USE` | 并发路数超限 |
| `PERMISSION_DENIED` | `ERROR_PERMISSION_DENIED` | 无 CAMERA 权限 |
| `-EACCES` | `ERROR_DISABLED` | 设备策略禁用 |

### 2.4 知识点四：权限校验与系统相机可见性

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1174-1218（实测，节选）
Status CameraService::validateConnectLocked(const String8& cameraId,
        const String8& clientName8, int& clientUid, int& clientPid,
        int& originalClientPid) const {
    Status allowed = validateClientPermissionsLocked(cameraId, clientName8,
            clientUid, clientPid, originalClientPid);
    if (!allowed.isOk()) {
        return allowed;
    }
    if (!mInitialized) {
        return STATUS_ERROR_FMT(ERROR_DISCONNECTED, "No camera HAL module available ...");
    }
    if (getCameraState(cameraId) == nullptr) {
        return STATUS_ERROR_FMT(ERROR_DISCONNECTED, "No camera device with ID ...");
    }
    status_t err = checkIfDeviceIsUsable(cameraId);
    // ...
}
```

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1265-1290（实测，节选）
if (shouldRejectSystemCameraConnection(cameraId)) {
    ALOGW("Attempting to connect to system-only camera id %s, connection rejected", ...);
    return STATUS_ERROR_FMT(ERROR_DISCONNECTED, ...);
}
SystemCameraKind deviceKind = SystemCameraKind::PUBLIC;
if (getSystemCameraKind(cameraId, &deviceKind) != OK) { ... }
// 行 1273 起：非系统相机才检查 CAMERA 权限
if (!checkPermission(sCameraPermission, clientPid, clientUid)) {
    return STATUS_ERROR_FMT(ERROR_PERMISSION_DENIED, "No CAMERA permission ...");
}
```

**描述**：权限校验分两层——先查「调用者是否可信任」，再查「目标相机是否对该客户端可见」。`shouldRejectSystemCameraConnection` 会把 `SYSTEM_ONLY_CAMERA` 与 `HIDDEN_SECURE_CAMERA` 对普通客户端隐藏。

**表：三类相机的访问规则**

| 类型 | 普通 App | 持 SYSTEM_CAMERA | cameraserver 自身 |
|---|---|---|---|
| `PUBLIC` | 需 CAMERA 权限 | 可 | 可 |
| `SYSTEM_ONLY_CAMERA` | 拒绝 | 可 | 可 |
| `HIDDEN_SECURE_CAMERA` | 拒绝 | 拒绝（非系统 UID） | 可 |

> 这正是 C 平台定制里「倒车相机不给第三方 App」的实现位置：把相机标成 `SYSTEM_ONLY_CAMERA`，再给车机系统服务授 `SYSTEM_CAMERA` 权限。

### 2.5 知识点五：优先级仲裁与「锁外断连」

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1385-1450（实测，节选）
status_t CameraService::handleEvictionsLocked(...) {
    // API1 特例：同一 Binder 的 MediaRecorder 复用已有 client
    if (effectiveApiLevel == API_1) {
        auto current = mActiveClientManager.get(cameraId);
        if (current != nullptr && current->getValue()->getRemote() == remoteCallback) {
            *client = current->getValue();
            return NO_ERROR;
        }
    }
    // 收集所有活跃客户端 PID 与优先级分数
    std::vector<int> ownerPids(mActiveClientManager.getAllOwners());
    ownerPids.push_back(clientPid);
    ProcessInfoService::getProcessStatesScoresFromPids(..., &priorityScores[0]);
    // 行 1490 起：判断新客户端是否会被驱逐
    auto evicted = mActiveClientManager.wouldEvict(clientDescriptor);
    if (std::find(evicted.begin(), evicted.end(), clientDescriptor) != evicted.end()) {
        return (current != nullptr) ? -EBUSY : -EUSERS;
    }
    // 行 1517 起：记录被驱逐者并通知断开
    for (auto& i : evicted) {
        clientSp->notifyError(ERROR_CAMERA_DISCONNECTED, CaptureResultExtras());
    }
    // 行 1544：先解锁，再真正 disconnect（锁外耗时）
    mServiceLock.unlock();
    // ...
}
```

**描述**：仲裁的核心是 `ClientPriority`——由进程的 oom score、进程状态、相机成本、冲突关系共同决定。新客户端如果优先级低于现有客户端，直接返回 `-EBUSY`；否则把现有客户端标记为「待驱逐」，通知其 `ERROR_CAMERA_DISCONNECTED`。

**锁纪律（重点）**：`handleEvictionsLocked` 在 `mServiceLock` 内完成决策与标记，但在真正 `disconnect` 前 `unlock()`。原因是被驱逐客户端的 `disconnect` 可能回调到 App 或 HAL，耗时且可能反向取锁；持锁断连会造成死锁或长时间阻塞。

```mermaid
flowchart TD
    A["connectHelper 持有 mServiceLock"] --> B["validateConnectLocked"]
    B --> C{"通过"}
    C -->|否| D["返回错误"]
    C -->|是| E["handleEvictionsLocked"]
    E --> F["计算优先级 wouldEvict"]
    F --> G{"新客户端优先级更低"}
    G -->|是| H["返回 EBUSY 或 EUSERS"]
    G -->|否| I["标记被驱逐客户端 并通知断开"]
    I --> J["mServiceLock.unlock"]
    J --> K["锁外执行 disconnect 与 makeClient"]
```

### 2.6 知识点六：客户端初始化与 Camera3Device 创建

```cpp
// frameworks/av/services/camera/libcameraservice/common/Camera2ClientBase.cpp 行 97-141（实测，节选）
status_t Camera2ClientBase<TClientBase>::initializeImpl(TProviderPtr providerPtr,
        const String8& monitorTags) {
    res = TClientBase::startCameraOps();                       // 行 105：AppOps 记账
    if (res != OK) return res;

    IPCTransport providerTransport = IPCTransport::INVALID;
    res = providerPtr->getCameraIdIPCTransport(mCameraIdStr.string(), &providerTransport);
    switch (providerTransport) {
        case IPCTransport::HIDL:
            mDevice = new HidlCamera3Device(mCameraIdStr, ...); // 行 118
            break;
        case IPCTransport::AIDL:
            mDevice = new AidlCamera3Device(mCameraIdStr, ...); // 行 123
            break;
    }
    res = mDevice->initialize(providerPtr, monitorTags);        // 行 137
    res = mDevice->setNotifyCallback(weakThis);                 // 行 145
}
```

**描述**：`CameraService::connectHelper` 在 `:1865` 调用 `client->initialize`，最终落到这里。`startCameraOps` 做 AppOps 记账（隐私指示、后台限制）；`getCameraIdIPCTransport` 决定 HIDL/AIDL；`Camera3Device::initialize` 通过 `CameraProviderManager` 打开 HAL session。

**为什么 AppOps 在初始化阶段**：相机是敏感资源，`startCameraOps` 失败（例如后台被限制）时必须在打开 HAL 前返回，避免「HAL 已开但 App 无权用」的中间态。

### 2.7 知识点七：状态监听、手电筒与 dumpsys

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 2545-2600（实测，节选）
Status CameraService::addListener(const sp<ICameraServiceListener>& listener, ...) {
    return addListenerHelper(listener, ...);
}

Status CameraService::addListenerHelper(...) {
    if (listener == nullptr) {
        return STATUS_ERROR(ERROR_ILLEGAL_ARGUMENT, "Null listener given to addListener");
    }
    bool openCloseCallbackAllowed = checkPermission(
            sCameraOpenCloseListenerPermission, clientPid, clientUid, false);
    Mutex::Autolock lock(mServiceLock);
    {
        Mutex::Autolock lock(mStatusListenerLock);
        // 去重：同一 Binder 不能重复注册
        for (const auto &it : mListenerList) {
            if (IInterface::asBinder(it->getListener()) == IInterface::asBinder(listener)) {
                return STATUS_ERROR(ERROR_ALREADY_EXISTS, "Listener already registered");
            }
        }
        sp<ServiceListener> serviceListener = new ServiceListener(this, listener, ...);
        serviceListener->initialize(isProcessLocalTest);
        mListenerList.emplace_back(serviceListener);
        mUidPolicy->registerMonitorUid(clientUid);
    }
    // 收集当前相机状态并过滤系统相机
    // ...
}
```

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 2202-2240（实测，节选）
Status CameraService::setTorchMode(const String16& cameraId, bool enabled,
        const sp<IBinder>& clientBinder) {
    Mutex::Autolock lock(mServiceLock);
    if (enabled && clientBinder == nullptr) {
        return STATUS_ERROR(ERROR_ILLEGAL_ARGUMENT, "Torch client Binder is null");
    }
    if (shouldRejectSystemCameraConnection(id)) { ... }
    auto state = getCameraState(id);
    if (state == nullptr) {
        return STATUS_ERROR(ERROR_ILLEGAL_ARGUMENT, "not valid camera ID");
    }
    // 行 2238 起：状态必须是 PRESENT 或 NOT_AVAILABLE 才能切手电筒
}
```

**描述**：`addListener` 返回当前所有可见相机的状态快照，并注册后续变化；`ServiceListener` 持有客户端 Binder 的死亡通知，客户端进程死亡会自动移除监听。`setTorchMode` 只允许对「存在且有闪光灯」的相机操作，且同样受系统相机可见性约束。

**dumpsys 调试**：

```bash
adb shell dumpsys media.camera
```

`CameraService::dump`（`CameraService.cpp:4349`）会打印：

- `Number of camera devices`、`Number of normal camera devices`、`Number of public camera devices visible to API1`。
- 每个 device id 的映射。
- 当前活跃客户端、打开的流、手电筒状态。
- 未初始化时打印 `!! No camera HAL available !!`。

**表：dumpsys 关键字段与含义**

| 字段 | 含义 | 排障价值 |
|---|---|---|
| `Number of camera devices` | HAL 上报总数 | 为 0 说明 Provider/HAL 没起来 |
| `Device N maps to` | 逻辑 id 映射 | 确认 App 用的 id 是否存在 |
| `Active clients` | 当前持有者 | 判断是否被别的进程占用 |
| `Torch status` | 闪光灯状态 | 手电筒打不开时看 |

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant App as App
    participant CS as CameraService
    participant VL as validateConnectLocked
    participant EV as handleEvictionsLocked
    participant ACM as ActiveClientManager
    participant PM as CameraProviderManager
    participant HAL as Camera HAL
    App->>CS: connectDevice 行1675
    CS->>CS: connectHelper 行1756
    CS->>VL: 权限与设备校验 行1174
    VL-->>CS: OK
    CS->>EV: 优先级仲裁 行1385
    EV->>ACM: wouldEvict
    ACM-->>EV: 驱逐列表
    EV-->>CS: 允许或 EBUSY
    CS->>CS: makeClient 行1852
    CS->>CS: client initialize 行1865
    CS->>PM: getCameraIdIPCTransport
    PM-->>CS: HIDL 或 AIDL
    CS->>HAL: openSession
    HAL-->>CS: session ready
    CS-->>App: onOpened
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. CameraService 在相机栈里到底负责什么？

**常考厂商**：华为 / 小米 / OPPO
**考点**：服务职责
**答案**：
- 它是 `ICameraService` 的实现，运行在 `cameraserver` 进程（`main_cameraserver.cpp:25`、`:36`）。
- 负责 HAL 枚举（`enumerateProviders`，`CameraService.cpp:202`）、打开设备（`connectDevice`，`:1675`）、权限校验（`validateConnectLocked`，`:1174`）、优先级仲裁（`handleEvictionsLocked`，`:1385`）、状态监听（`addListener`，`:2545`）。
- 它**不实现** HAL 的 `configureStreams`/`processCaptureRequest`，这些在 `Camera3Device` 与厂商 HAL。
- **加分项**：`CameraService` 还是 AppOps 的记账点，`Camera2ClientBase.cpp:104` 的 `startCameraOps` 会记录相机使用。

### Q2. 相机打开时权限是在哪里校验的？

**常考厂商**：小米 / 荣耀 / 理想汽车
**考点**：权限路径
**答案**：
- `CameraService::validateConnectLocked`（`CameraService.cpp:1174`）先调 `validateClientPermissionsLocked`，再校验设备存在与可用。
- 普通相机要求 `android.permission.CAMERA`（`:1273` 的 `checkPermission`）。
- 系统相机使用 `SYSTEM_CAMERA` 权限，通过 `hasPermissionsForSystemCamera`（`:641`）判断。
- 客户端进程死亡由 `ServiceListener` 的 `linkToDeath` 清理，避免权限残留。
- **追问**：`openCameraForUid` 可以指定 UID，但只有受信任的调用者（如 system_server）才能转发，否则被 `isTrustedCallingUid` 拒绝。

### Q3. `ERROR_CAMERA_IN_USE` 和 `ERROR_MAX_CAMERAS_IN_USE` 有什么区别？

**常考厂商**：OPPO / 比亚迪
**考点**：仲裁错误码
**答案**：
- `ERROR_CAMERA_IN_USE` 对应 `-EBUSY`：目标相机已被更高优先级客户端占用，且新客户端抢不过。
- `ERROR_MAX_CAMERAS_IN_USE` 对应 `-EUSERS`：不是单台冲突，而是同时打开的相机路数超限。
- 两者都来自 `handleEvictionsLocked` 的返回值，映射在 `connectHelper` 的 `:1813-1822`。
- **加分项**：`-EUSERS` 常见于多摄并发场景，需要查 HAL 的并发能力（`getConcurrentStreamingCameraIds`）。

### Q4. 相机服务如何决定踢掉哪个客户端？

**常考厂商**：华为 / 字节跳动
**考点**：优先级仲裁
**答案**：
- `handleEvictionsLocked`（`CameraService.cpp:1385`）收集所有活跃客户端的 PID，通过 `ProcessInfoService.getProcessStatesScoresFromPids` 拿 oom score 与进程状态。
- 与相机成本、冲突关系一起构成 `ClientPriority`。
- `mActiveClientManager.wouldEvict` 算出会被驱逐的客户端；如果新客户端自己也在驱逐列表里，直接拒绝。
- **追问**：前台相机 App 通常优先级高于后台；系统相机可通过 `oomScoreOffset` 提升优先级，但需要 `SYSTEM_CAMERA` 权限。

### Q5. 为什么 `handleEvictionsLocked` 要先解锁再 disconnect？

**常考厂商**：腾讯 / 阿里 / 美团
**考点**：锁纪律
**答案**：
- `disconnect` 会回调客户端与 HAL，可能触发 Binder 重入或耗时操作。
- 持 `mServiceLock` 做这些事会阻塞其他连接请求，严重时死锁。
- 代码在 `:1544` 先 `mServiceLock.unlock()`，再执行真正的 `disconnect`，属于「锁内定位、锁外执行」模式。
- **加分项**：`mServiceLockWrapper` 还配合条件变量控制并发连接数，解锁不等于放弃互斥，只是缩小临界区。

### Q6. API1 的 `connect` 和 API2 的 `connectDevice` 有什么不同？

**常考厂商**：小米 / vivo
**考点**：两套入口
**答案**：
- `connect`（`CameraService.cpp:1589`）参数是 `ICameraClient`，返回 `ICamera`，对应 `android.hardware.Camera`。
- `connectDevice`（`:1675`）参数是 `ICameraDeviceCallbacks`，返回 `ICameraDeviceUser`，对应 Camera2。
- 两者都调用 `connectHelper`（`:1756`），区别在模板参数与 `effectiveApiLevel`。
- **追问**：API1 的 MediaRecorder 场景会复用同一个 Binder 的已有 client（`handleEvictionsLocked` 开头的特例），避免自己踢自己。

### Q7. 相机状态监听是怎么实现的？

**常考厂商**：OPPO / 荣耀
**考点**：监听器
**答案**：
- `addListener`（`CameraService.cpp:2545`）→ `addListenerHelper`（`:2556`）创建 `ServiceListener` 并加入 `mListenerList`。
- `ServiceListener` 通过 `linkToDeath` 监听客户端 Binder 死亡，死亡后自动移除。
- 注册时立即返回当前所有可见相机的状态快照（`CameraStatus[]`），后续变化通过回调推送。
- **加分项**：普通监听者看不到系统相机；只有 vendor listener 或持 `SYSTEM_CAMERA` 的客户端能看到全部。

### Q8. 手电筒为什么要单独一个接口？

**常考厂商**：vivo / 传音
**考点**：Torch 模式
**答案**：
- 手电筒不需要打开相机设备，否则会占用整条相机链路。
- `setTorchMode`（`CameraService.cpp:2202`）直接通过 HAL 的 `setTorchMode` 控制闪光灯，返回的是「手电筒状态」而不是相机 session。
- 实现上要求相机状态为 `PRESENT`/`NOT_AVAILABLE`，且相机有闪光灯单元。
- **追问**：手电筒与相机同时使用时可能冲突，`handleEvictionsLocked` 之外还有 `CameraFlashlight::prepareDeviceOpen` 做协调。

### Q9. `dumpsys media.camera` 能看出什么？

**常考厂商**：字节跳动 / 大疆
**考点**：调试
**答案**：
- `CameraService::dump`（`CameraService.cpp:4349`）打印设备总数、id 映射、活跃客户端、流配置、手电筒状态。
- 如果开头是 `!! No camera HAL available !!`，说明 `mInitialized=false`，问题在 Provider/HAL，不在 App。
- 如果设备数正常但 App 打不开，看 `Active clients` 是否被其他进程占用。
- **加分项**：配合 `adb shell lshal | grep camera` 确认 HIDL 服务是否注册。

### Q10. 相机服务崩溃后 App 会怎样？

**常考厂商**：华为 / 腾讯
**考点**：服务存活
**答案**：
- App 侧 `CameraManagerGlobal` 持有 `ICameraService` 代理，服务死亡会触发 `binderDied`。
- 已打开的 `CameraDeviceImpl` 收到 `onDisconnected`（`CameraDevice.java` 的 `StateCallback`），App 必须重建。
- `cameraserver` 由 init 托管，会被重新拉起；但重新拉起后 HAL 需要重新枚举，首次打开会变慢。
- **加分项**：不要把 `onDisconnected` 当成普通错误重试；它是「会话已死」，必须 `close` 后重新 `openCamera`。

---

## 5. 新手阅读指引

### 第 1 步：先看服务怎么起来

- **读什么**：`main_cameraserver.cpp` 行 25-42；`CameraService.cpp` 行 165-235。
- **为什么读**：不理解启动顺序，就无法解释「为什么第一次 `getCameraIdList` 有值」。
- **答案要点**：
  1. `instantiate` 注册 `media.camera`。
  2. `onFirstRef` 触发枚举。
  3. `enumerateProviders` 创建 `CameraProviderManager`。
- **自测问题**：`mInitialized` 什么时候为 false？答案：Provider 枚举失败时。

### 第 2 步：跟一遍连接链

- **读什么**：`CameraService.cpp` 行 1675-1870。
- **为什么读**：这是所有相机打开问题的必经之路。
- **答案要点**：
  1. 参数归一与策略检查在 `connectDevice`。
  2. 权限在 `validateConnectLocked`。
  3. 仲裁在 `handleEvictionsLocked`。
  4. 造客户端在 `makeClient`，初始化在 `client->initialize`。
- **自测问题**：`ERROR_CAMERA_IN_USE` 对应哪个内部错误？答案：`-EBUSY`。

### 第 3 步：读权限与仲裁

- **读什么**：`CameraService.cpp` 行 1174-1300、1385-1560。
- **为什么读**：车机项目最常见的定制就是「谁能看哪个相机」「谁能抢过谁」。
- **答案要点**：
  1. 三类相机可见性。
  2. `ClientPriority` 由 oom score、进程状态、相机成本、冲突关系构成。
  3. 锁外断连。
- **自测问题**：普通 App 能看到 `SYSTEM_ONLY_CAMERA` 吗？答案：不能。

### 第 4 步：动手验证

```bash
adb shell dumpsys media.camera | head -80
adb shell lshal | grep camera
adb logcat -s CameraService CameraProviderManager
```

**观察点**：`dumpsys` 的 `Active clients` 能直接告诉你「相机被谁占着」；`lshal` 能确认 HAL Provider 是否注册。

---

## 6. 边界说明

**深入分析**：
- `Camera3Device` 的请求队列、buffer 管理、HAL 回调处理，见 04 篇与 07 篇。
- `CameraProviderManager` 的 AIDL/HIDL 双轨细节，见 04 篇。

**简要说明**：
- `resource_policy` 的优先级算法实现属于框架内部策略，本文只讲输入与决策结果，不展开系数计算。
- `UidPolicy`、`SensorPrivacyPolicy`、`CameraServiceProxy` 属于隐私与功耗策略，本文只提调用点。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    CS["CameraService"]
    CS --> PM["CameraProviderManager"]
    CS --> ACM["ActiveClientManager"]
    CS --> FL["CameraFlashlight"]
    CS --> UP["UidPolicy 与 SensorPrivacyPolicy"]
    CS --> CD["CameraDeviceClient"]
    CD --> C3["Camera3Device"]
    C3 --> HAL["厂商 HAL"]
    CS --> APP["App 进程"]
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| CameraProviderManager | `initialize`、`openSession` | `common/CameraProviderManager.cpp` | HAL 枚举与设备打开 |
| ActiveClientManager | 活跃客户端表 | `CameraService.cpp:1385` | 占用关系与优先级 |
| UidPolicy/SensorPrivacyPolicy | `registerSelf`、监听 UID | `CameraService.cpp:191-197` | 隐私与后台限制 |
| CameraFlashlight | `findFlashUnits`、`prepareDeviceOpen` | `CameraFlashlight.cpp` | 闪光灯/手电筒协调 |
| CameraDeviceClient | `initialize` | `common/Camera2ClientBase.cpp:97` | API2 客户端 |
| Camera3Device | HAL 会话 | `device3/Camera3Device.cpp` | 配流与请求 |
| App | `ICameraService` | `ICameraService.aidl:70/92/106/138/174` | 连接、状态、手电筒 |

### 7.3 逐模块业务说明

**CameraProviderManager**：CameraService 与 HAL 之间的唯一桥梁。它负责枚举、打开 session、查询能力；CameraService 不直接碰 HIDL/AIDL。

**ActiveClientManager**：维护「相机 id → 客户端」的映射与优先级。`handleEvictionsLocked` 的所有决策都基于这张表；它不负责断连，只负责算。

**UidPolicy/SensorPrivacyPolicy**：决定某 UID 是否被允许使用相机（例如后台限制、隐私开关）。它们在 `onFirstRef` 注册，在每次连接时被查询。

**CameraFlashlight**：闪光灯是相机的「共享外设」，打开相机前需要它协调手电筒占用；`prepareDeviceOpen` 是连接链里容易被忽略的一步。

**CameraDeviceClient**：API2 的客户端封装，继承 `Camera2ClientBase`，在 `initialize` 时创建 `Camera3Device`。

**Camera3Device**：真正与 HAL 对话的对象；`configureStreams`、`processCaptureRequest`、`processCaptureResult` 都在这里。

**App**：通过 `ICameraService` 的 `connectDevice`、`addListener`、`setTorchMode` 等接口与 CameraService 交互；App 不直接访问 HAL。

---

## 8. 教学专家补充

### 8.1 易错点

1. **以为 `CameraService` 会配流**：配流在 `Camera3Device` 与 HAL，`CameraService` 只做连接与仲裁。
2. **忽略 `handleEvictionsLocked` 的锁外断连**：这是框架刻意设计的锁纪律，照抄「持锁断连」会死锁。
3. **把 `ERROR_CAMERA_IN_USE` 当成 HAL 错误**：它是框架仲裁结果，HAL 根本没被调用。
4. **忘记 `addListener` 的可见性过滤**：普通监听者拿不到系统相机状态，不是 bug。
5. **以为 AIDL 一定启用**：基线 manifest 虽声明 AIDL v1，但产品只构建 HIDL 2.6 厂商实现，AIDL 是接口预留。

### 8.2 调试入口

```bash
adb shell dumpsys media.camera
adb shell lshal | grep camera
adb logcat -s CameraService CameraProviderManager Camera3Device
adb shell dumpsys media.camera | grep -i "active\|client\|torch"
```

### 8.3 版本差异

- Android 13 的 `connectDevice` 与 `connect` 已完全分离，API1 走 shim；更早版本两者耦合更紧。
- AIDL camera provider 在 Android 13 源码中已存在，但多数厂商仍交付 HIDL 2.6/2.7；迁移节奏取决于 HAL 供应商。
- `CameraServiceProxyWrapper` 与 `SensorPrivacyPolicy` 是 Android 12+ 的隐私增强，老版本没有。

### 8.4 面试陷阱

- **陷阱**：「相机被占用时应该不断重试」。正确回答：先看 `dumpsys` 谁占着，再判断是优先级问题还是 HAL 卡死；盲目重试会让系统更卡。
- **陷阱**：「`setTorchMode` 需要打开相机」。正确回答：不需要，它走独立 HAL 接口。
- **高分思路**：把「连接 → 校验 → 仲裁 → 建客户端 → 开 HAL」五段说清，每段给出错误码与源码行号。

### 8.5 与其他专题的衔接

- App 侧如何调用这些接口：见 02 篇《Camera2 应用层接入》。
- HAL 如何实现 session：见 04 篇《Camera HAL3 与 Provider 接入》。
- 帧如何回传：见 07 篇《数据流与 Buffer 管理》。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读会」变成「讲得出」：先用 ZPD 判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Android 权限模型、Binder 服务、进程优先级/oom score 的基本概念 | 不看本文能说出「为什么相机权限必须在服务端校验」 | 答不出先补权限与 Binder 基础；否则直接进入 1.1 五块职责 |
| 最近发展区（借力可学会） | 连接主链、权限与系统相机可见性、优先级仲裁、锁外断连、客户端初始化分流、错误码映射 | 借助 2.3-2.6 代码锚点，能复述「连接 → 校验 → 仲裁 → 建客户端 → 开 HAL」五段并说出各段错误码 | 先看 2.3/2.5 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | `resource_policy` 优先级系数算法、`Camera3Device` 请求队列与 buffer 管理、厂商 HAL 实现 | 知道它们属于策略算法、设备层与 HAL 边界即可 | 读第 6 章边界说明；后续看 04 篇与 07 篇 |

**先行组织者（读前 30 秒）**：把 `CameraService` 想成「银行大堂经理」——取号前先验身份（权限），再看这台窗口机子有没有被占（状态表），如果占的人优先级低就请他让位（仲裁），但让位要先松开手里的登记本再去做（锁外断连），最后才把新客户领进机房（`makeClient` → `initialize` → HAL session）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `CameraService.cpp` 行 1756 的 `connectHelper`：所有连接的总调度，内含行 1791 `validateConnectLocked`、行 1809 `handleEvictionsLocked`、行 1852 `makeClient`、行 1865 `client->initialize`。
2. `CameraService.cpp` 行 1385 的 `handleEvictionsLocked` 与行 1544 的 `mServiceLock.unlock()`：决策在锁内、断连在锁外。
3. `Camera2ClientBase.cpp` 行 97 的 `initializeImpl`：行 105 `startCameraOps`，再按 `IPCTransport` 选 `HidlCamera3Device`（行 118）或 `AidlCamera3Device`（行 123）。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Binder、HAL、IPC 这些词，把「相机为什么会被别的 App 抢走、系统怎么决定谁能用」讲明白。

**我的 30 秒人话版**：
> 相机是手机里只有一台的「稀缺设备」。系统设了一个常驻窗口统一发号，谁要用都得先过三关：第一关看有没有资格（权限、这台相机是不是只给系统用）；第二关看现在有没有人占着，占的人是谁、急不急（前台比后台急、系统相机比别人急）；第三关如果新来的更重要，就把原来的人请出去，再把设备交给新来的。把原来的人请出去这件事比较慢，所以要先把窗口的登记本合上再办，别让别人干等。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 资格关具体查什么 | `CameraService.cpp` 行 1174 `validateConnectLocked`：先 `validateClientPermissionsLocked`，再查 `mInitialized` 与 `getCameraState`（2.4 节） | 资格关既查调用者，也查设备是否存在、是否已枚举好（`mInitialized`） |
| 只给系统用的相机怎么拦 | 行 1265-1290：`shouldRejectSystemCameraConnection` 拦 `SYSTEM_ONLY_CAMERA`/`HIDDEN_SECURE_CAMERA`，普通相机才查 `CAMERA` 权限（2.4 节） | 相机分公开、系统专用、隐藏安全三类，普通 App 连名字都拿不到 |
| 谁更急由什么决定 | 行 1385 `handleEvictionsLocked` 收集 `ownerPids` 与 `ProcessInfoService::getProcessStatesScoresFromPids`，配合相机成本、冲突关系构成 `ClientPriority`（2.5 节） | 优先级是综合分，不是单纯看谁先来 |
| 为什么被拒时报「正在使用」而不是「没权限」 | 行 1809 调用点返回 `-EBUSY` → 行 1813-1822 映射 `ERROR_CAMERA_IN_USE`；`-EUSERS` → `ERROR_MAX_CAMERAS_IN_USE`（2.3 节） | 被拒有两种：单台被占（`-EBUSY`）和并发路数满（`-EUSERS`） |

**本轮过关标准**：合上文档，能用「窗口三关 + 让位先合登记本」讲清一次 `connectDevice` 的完整过程，并说出两种错误码的区别。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`handleEvictionsLocked` 明明持着 `mServiceLock`，为什么还要先 `unlock()` 再去 `disconnect`？
   - **答**：`disconnect` 会回调客户端与 HAL，可能触发 Binder 重入或耗时操作；持锁执行会阻塞其他连接、严重时死锁。代码在行 1544 先解锁再断连，是「锁内定位、锁外执行」（2.5 节、Q5），`mServiceLockWrapper` 还配合条件变量控制并发连接数，解锁只是缩小临界区。
   - **源码证据**：行 1385-1560 的 `handleEvictionsLocked`；1.2 节第 5 点（注释在行 1542，`unlock` 在行 1544）。
2. **追问**：`ERROR_CAMERA_IN_USE` 和 `ERROR_MAX_CAMERAS_IN_USE` 都是仲裁失败，区别在哪？
   - **答**：`-EBUSY` 表示目标相机被更高优先级客户端占用且抢不过，映射 `ERROR_CAMERA_IN_USE`；`-EUSERS` 表示不是单台冲突，而是同时打开的相机路数超限，映射 `ERROR_MAX_CAMERAS_IN_USE`（2.3 节错误码映射表、Q3）。两者都来自 `wouldEvict` 结果，但前者伴随 `current != nullptr`。
   - **源码证据**：行 1490 起 `wouldEvict` 判断；`connectHelper` 行 1813-1822 映射。
3. **追问**：`addListener` 注册后为什么普通 App 看不到所有相机状态？
   - **答**：`addListenerHelper`（行 2556）真正加入 `mListenerList`，但收集状态快照时会按可见性过滤系统相机；只有 vendor listener 或持 `SYSTEM_CAMERA` 的客户端能看到全部（2.7 节、Q7）。`ServiceListener` 通过 `linkToDeath` 在客户端进程死亡后自动移除，避免残留。
   - **源码证据**：`CameraService.cpp:2545` 的 `addListener`；8.1 节第 4 条。
4. **追问**：`CameraService` 会执行 `configureStreams` 配流吗？
   - **答**：不会。它只做连接、权限、仲裁与状态；配流在 `Camera3Device` 与厂商 HAL 的 `ICameraDeviceSession`。`Camera2ClientBase.initializeImpl` 行 105 先 `startCameraOps` 记账，再在行 137 `mDevice->initialize` 打开 HAL session（2.6 节、Q1）。
   - **源码证据**：1.1 节职责表；8.1 节第 1 条。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`ERROR_CAMERA_IN_USE` 是 HAL 返回的错误」→ 错。它是 `handleEvictionsLocked` 仲裁结果，HAL 根本还没被调用（8.1 节第 3 条、Q3）。
- **反例 2**：「`setTorchMode` 必须先打开相机」→ 错。`setTorchMode`（行 2202）走独立 HAL 接口，只要求相机状态为 `PRESENT`/`NOT_AVAILABLE` 且有闪光灯，不占整条相机链路（2.7 节、Q8）。
- **反例 3**：「`CameraService::connect` 是 Camera2 的入口」→ 错。`connect`（行 1589）是 API1 入口造 `Camera2Client`（`api1/Camera2Client.cpp:48`），`connectDevice`（行 1675）才是 API2 入口造 `CameraDeviceClient`（`api2/CameraDeviceClient.cpp:71`）；两者汇入 `connectHelper` 行 1756（1.5 节、Q6）。
- **反例 4**：「因为源码有 AIDL 分支，所以运行期一定走 AIDL」→ 错。基线产品只构建 HIDL 2.6 厂商实现，AIDL 是接口预留（2.2 节、8.1 节第 5 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「权限校验 + 仲裁」，说不出行 1174 / 1385 / 1852 / 1865 的先后 → 回看 2.3-2.6。
2. 把 `Camera2Client`、`CameraDeviceClient`、`Camera3Device` 三者混为一谈 → 回看 1.5 节。
3. 说不出锁外断连的原因，或把 `-EBUSY` 与 `-EUSERS` 的映射说反 → 回看 2.5 节、2.3 节错误码表、Q5。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把「门面服务 + 权限 + 仲裁 + 锁外耗时」的框架迁移到其他独占硬件资源服务。

**三句话压缩版**：
1. **是什么**：`CameraService` 是 `cameraserver` 中实现 `ICameraService` 的门面，负责注册、HAL 枚举、连接、权限、仲裁、状态与手电筒，不负责配流。
2. **怎么走**：`instantiate` 行 36 → `onFirstRef` 行 165 调 `enumerateProviders` 行 202（`initialize` 行 211）→ `connectDevice` 行 1675 → `connectHelper` 行 1756：`validateConnectLocked` 行 1791 → `handleEvictionsLocked` 行 1809（`unlock` 行 1544）→ `makeClient` 行 1852 → `client->initialize` 行 1865 → `initializeImpl` 行 97 选 HIDL/AIDL 设备。
3. **为什么/边界**：权限服务端化、可见性分级、优先级仲裁、锁外断连；策略系数算法与 `Camera3Device` 请求队列属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画一条竖线从上到下：`connectDevice` 1675 → `connectHelper` 1756 → 三个并排方框「校验 1174 / 仲裁 1385 / 造客户端 1852」→ `initialize` 1865 → `initializeImpl` 97 → HIDL（118 实线）/ AIDL（123 虚线）；在「仲裁」旁标 `mServiceLock` 并画一条穿过它的解锁箭头 `1544` 指向 `disconnect`；右侧列出错误码：`-EBUSY → ERROR_CAMERA_IN_USE`、`-EUSERS → MAX_CAMERAS_IN_USE`、`-ENODEV → DISCONNECTED`。

**迁移题（换场景仍用同一框架）**：
- 问题：把相机服务换成「麦克风 / 定位」这类独占资源服务，哪些机制可直接复用、哪些要改？
- 参考思路：复用「Binder 门面 + 服务端权限 + 可见性分级 + 优先级仲裁 + 锁外通知/断开」；差异在于资源性质（麦克风流可多路共享、相机多为单客户端独占）导致仲裁输入与错误码不同。答题时以本文行号为准，其他服务的具体实现不在本文基线内。
- **参考思路的正确性提示**：其他服务的仲裁算法与错误码未在本文基线核实，答题时只给框架级描述。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出 `connectHelper` 内部五段流程并标出行 1791 / 1809 / 1852 / 1865。
2. 解释「为什么 `handleEvictionsLocked` 必须在行 1544 解锁」，并说出不解锁会触发什么风险。
3. 给定「App 打开相机报 `ERROR_CAMERA_IN_USE`」，用 `dumpsys media.camera` 的 `Active clients` 与优先级判断给出三步排查法。

**回到原文补课路径**：
- 服务启动与枚举：回看 2.1、2.2 与 5 节第 1 步。
- 连接链与错误码：回看 2.3 与 5 节第 2 步。
- 权限、可见性、仲裁与锁纪律：回看 2.4、2.5 与 Q2-Q5。
- 客户端初始化与调试：回看 2.6、2.7、8.2 节；App 侧见 02 篇，HAL 见 04 篇。

---

> 本文行号均来自基线源码树实测；不同基线可能存在偏移，请以本机源码为准。
> 反馈与勘误：lzxDchaser@126.com

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
