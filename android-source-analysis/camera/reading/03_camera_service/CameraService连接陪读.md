# CameraService 连接与仲裁 · 源码陪读

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`camera/03_camera_service/CameraService与相机服务.md`](../../03_camera_service/CameraService与相机服务.md)
> **前置知识**：知道 `cameraserver` 是常驻系统进程、`CameraService` 是它的 Binder 服务；了解 `ICameraService`、`ICameraDeviceCallbacks` 的基本作用；读过「打开相机陪读」。
> **预计时长**：2 小时（Stage 1 约 25 分钟，Stage 2 约 35 分钟，Stage 3 约 40 分钟，Stage 4 约 20 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测。

**关键行号速查表**：

| 环节 | 位置 | 核实行号 |
|---|---|---|
| 服务主函数 | `frameworks/av/camera/cameraserver/main_cameraserver.cpp` | 25 |
| 注册 Binder 服务 | 同上 | 36 |
| 服务启动配置 | `frameworks/av/camera/cameraserver/cameraserver.rc` | 全文 |
| 枚举 Provider | `CameraService::enumerateProviders` | 202-260 |
| ProviderManager 初始化 | `CameraProviderManager::initialize` | 153 |
| 客户端连接 | `CameraService::connect` | 1589-1616 |
| 连接主流程 | `CameraService::connectHelper` | 1756-1993 |
| 连接 HAL 设备 | `CameraService::connectDevice` | 1675 |
| 客户端登记/驱逐 | `mActiveClientManager.addAndEvict` | 1358 |
| 驱逐判定 | `mActiveClientManager.wouldEvict` | 1467 |
| 权限常量 | `sCameraPermission` 等 | 124-133 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant Init as init进程
    participant CS as cameraserver
    participant SM as ServiceManager
    participant PM as CameraProviderManager
    participant ACL as mActiveClientManager
    participant HAL as CameraProvider
    participant App as App进程
    Init->>CS: 拉起 cameraserver
    CS->>CS: main 行25 启动 RPC 与 Binder 线程池
    CS->>SM: CameraService 的 instantiate 注册 media.camera 行36
    CS->>SM: 注册 HidlCameraService 1.0
    CS->>PM: enumerateProviders 行202-260
    PM->>HAL: initialize 行153 枚举 ICameraProvider 实例
    PM->>HAL: getCameraIdList 与 setUpVendorTags
    HAL-->>PM: 返回设备名列表
    PM->>HAL: getCameraDeviceInterface
    HAL-->>PM: 返回设备代理并缓存 DeviceInfo3
    CS->>CS: 经 ICameraServiceListener 通知相机可用性
    App->>CS: connect 行1589-1616
    CS->>CS: connectHelper 行1756-1993 校验权限与相机 ID
    CS->>ACL: addAndEvict 行1358
    alt 策略允许驱逐
        ACL-->>CS: wouldEvict 行1467 预判通过
        CS->>CS: 通知旧客户端断开并等待释放 行1502-1522
    else 不可驱逐
        ACL-->>CS: 返回冲突
        CS-->>App: 返回 ERROR_CAMERA_IN_USE
    end
    CS->>PM: 获取 DeviceInfo3
    CS->>HAL: connectDevice 行1675 调 ICameraDevice.open
    HAL-->>CS: 返回 ICameraDeviceSession
    CS->>CS: 创建 Camera3Device 并登记客户端
    Note over App,CS: App connect 时不再重新发现 provider
```

**看图要点**：`cameraserver` 启动时先注册服务、在 `enumerateProviders` 里把 provider 与设备信息枚举完并通知可用性；App `connect` 时不再重新发现设备，只做权限、状态与占用检查，冲突时由 `mActiveClientManager` 预判驱逐、通知旧客户端等待释放，仲裁通过后经 `connectDevice` 打开 HAL 并创建 `Camera3Device`。

---

## Stage 1：`cameraserver` 是怎么起来的

**打开**：`frameworks/av/camera/cameraserver/main_cameraserver.cpp` 行 **25-45**；`frameworks/av/camera/cameraserver/cameraserver.rc` 全文。

**先看什么（带着问题）**：`main` 里为什么先 `CameraService::instantiate()` 再 `ProcessState::self()->startThreadPool()`？`cameraserver.rc` 里的 `ioprio rt 4` 与 `task_profiles` 说明了什么？

**答案要点（读完核对）**：

1. 行 25 是 `main`，行 31 先 `configureRpcThreadpool(5, false)` 给 HIDL 调用留线程，行 36 调 `CameraService::instantiate()` 把服务注册到 ServiceManager，服务名是 `media.camera`。
2. 行 38 `ProcessState::self()->startThreadPool()` 让 cameraserver 具备多线程 Binder 处理能力，行 39 `joinThreadPool()` 让主线程常驻；相机回调与请求并发都依赖线程池。
3. `cameraserver.rc` 把进程用户设为 `cameraserver`，组包含 `camera`、`audio`、`input`、`drmrpc`；`ioprio rt 4` 与 `CameraServiceCapacity` 是实时性保障。
4. `main` 最后调用 `joinThreadPool()`，进程常驻；崩溃后由 init 重新拉起。
5. 服务端还会注册 `android.frameworks.cameraservice.service@1.0`（`HidlCameraService`），供 hidl 客户端查询相机服务状态。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Init as init进程
    participant CS as cameraserver
    participant SM as ServiceManager
    participant HB as HIDL客户端
    Init->>CS: 按 cameraserver.rc 拉起进程
    CS->>CS: main 行25 configureRpcThreadpool 5 预留给 HIDL
    CS->>SM: CameraService 的 instantiate 行36 注册 media.camera
    CS->>SM: 注册 HidlCameraService 1.0
    CS->>CS: ProcessState startThreadPool 行38
    CS->>CS: joinThreadPool 行39 主线程常驻
    HB->>SM: 查询相机服务状态
    SM-->>HB: 指向 cameraserver
    alt 进程崩溃
        Init->>CS: 重新拉起 cameraserver
    end
    Note over Init,CS: cameraserver.rc 配置 user cameraserver 与 ioprio rt 4
```

**看图要点**：`main` 先 `configureRpcThreadpool` 预留给 HIDL 线程、再 `instantiate` 注册 `media.camera` 与 `HidlCameraService`，最后 `startThreadPool` 与 `joinThreadPool` 让进程常驻，崩溃由 init 拉起。

**自测问题**：
- 为什么相机服务要独立进程，而不是放在 `system_server`？
- `cameraserver` 被杀后，App 侧会收到什么回调？

---

## Stage 2：初始化与 Provider 枚举

**打开**：`frameworks/av/services/camera/libcameraservice/CameraService.cpp` 行 **202-260**（`enumerateProviders`）；`frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp` 行 **153-260**（`initialize`）。

**先看什么（带着问题）**：`enumerateProviders` 为什么在 `mServiceLock` 里做？`CameraProviderManager::initialize` 如何发现 HIDL/AIDL provider？`setUpVendorTags` 为什么必须在第一次 `get_camera_info` 之前？

**答案要点（读完核对）**：

1. `enumerateProviders` 在行 204 加 `mServiceLock`，行 208 创建 `CameraProviderManager`，行 211 调 `initialize(this)`。
2. `CameraProviderManager::initialize`（行 153）通过 `ServiceManager` 枚举 `android.hardware.camera.provider.ICameraProvider/*` 实例；本基线 manifest 声明的是 HIDL 2.6 的 `internal/1`。
3. 对每个 provider，`ProviderInfo` 调 `getCameraIdList` 拿设备列表，再 `getCameraDeviceInterface` 拿设备代理；设备信息缓存进 `DeviceInfo3`。
4. `setUpVendorTags` 必须在第一次 `get_camera_info` 前完成，因为 HAL 可能在 `get_camera_info` 里注册厂商 tag。
5. 枚举完成后，`CameraService` 通过 `ICameraServiceListener` 把「相机可用/不可用」通知给已注册的客户端。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant CS as CameraService
    participant PM as CameraProviderManager
    participant PI as ProviderInfo
    participant HAL as CameraProvider
    participant SM as ServiceManager
    CS->>CS: enumerateProviders 行204 加 mServiceLock
    CS->>PM: 行208 创建 CameraProviderManager
    CS->>PM: 行211 调 initialize 行153
    PM->>SM: 枚举 ICameraProvider 实例
    SM-->>PM: 返回 provider 实例列表
    PM->>PI: 为每个 provider 建 ProviderInfo
    PI->>HAL: getCameraIdList
    HAL-->>PI: 返回设备列表
    PI->>HAL: getCameraDeviceInterface
    HAL-->>PI: 返回设备代理 缓存 DeviceInfo3
    PM->>HAL: setUpVendorTags 先于第一次 get_camera_info
    CS->>CS: 经 ICameraServiceListener 通知可用性
    Note over CS,HAL: 本基线 manifest 声明 HIDL 2.6 internal/1
```

**看图要点**：`enumerateProviders` 持锁创建 `CameraProviderManager` 并调 `initialize`，后者枚举 provider 实例、取设备列表与代理并缓存 `DeviceInfo3`，`setUpVendorTags` 必须在首次 `get_camera_info` 前完成。

**自测问题**：
- 新增一个 provider（例如 AVB 摄像头）需要让 `CameraProviderManager` 发现什么？
- 为什么 `initialize` 失败会让 cameraserver 直接报 `ERROR_DISCONNECTED`？

---

## Stage 3：`connectHelper` 的仲裁逻辑

**打开**：`frameworks/av/services/camera/libcameraservice/CameraService.cpp` 行 **1589-1616**（`connect`）、行 **1756-1993**（`connectHelper`）；重点看行 **1358**、**1467**、**1502-1522**。

**先看什么（带着问题）**：客户端优先级从哪里来？`addAndEvict` 与 `wouldEvict` 的区别是什么？什么时候会打印 `evicting conflicting client`？

**答案要点（读完核对）**：

1. `connect` 做参数校验与 API1/API2 分流，核心逻辑在 `connectHelper`。
2. `connectHelper` 先校验相机 ID、调用者权限（`sCameraPermission` 等，行 124-133）、设备状态，再构造 `ClientDescriptor`。
3. 行 1358 `mActiveClientManager.addAndEvict(clientDescriptor)` 尝试登记新客户端；如果策略允许，旧客户端会被标记驱逐。
4. 行 1467 `wouldEvict` 用于预判；行 1502-1522 处理「已有客户端」与「驱逐」分支，日志 `evicting conflicting client` 就在这一段。
5. 驱逐不是立刻杀进程，而是通过 `ICameraServiceListener`/`ICameraDeviceCallbacks` 通知旧客户端断开，并等待其释放；超时后服务端强制清理。
6. 仲裁通过后，`connectDevice`（行 1675）向 `CameraProviderManager` 取 `DeviceInfo3`，调用 HAL `open`，创建 `Camera3Device`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App进程
    participant CS as CameraService
    participant ACL as mActiveClientManager
    participant PM as CameraProviderManager
    participant HAL as CameraHAL
    App->>CS: connect 行1589-1616
    CS->>CS: connectHelper 行1756 校验相机 ID 与 sCameraPermission 行124-133
    CS->>CS: 构造 ClientDescriptor
    CS->>ACL: addAndEvict 行1358 尝试登记新客户端
    alt wouldEvict 行1467 判定可驱逐
        CS->>CS: 行1502-1522 打印 evicting conflicting client
        CS->>CS: 经回调通知旧客户端断开并等待释放
        Note over CS,ACL: 超时后服务端强制清理
    else 不可驱逐
        CS-->>App: 返回 ERROR_CAMERA_IN_USE
    end
    CS->>PM: 获取 DeviceInfo3
    PM-->>CS: 返回 DeviceInfo3
    CS->>HAL: connectDevice 行1675 调 ICameraDevice.open
    HAL-->>CS: 返回 ICameraDeviceSession
    CS->>CS: 创建 Camera3Device
```

**看图要点**：`connect` 分流进 `connectHelper` 做 ID 与权限校验，`addAndEvict` 与 `wouldEvict` 决定是打印 `evicting conflicting client` 并通知等待旧客户端，还是直接返回 `ERROR_CAMERA_IN_USE`；通过后 `connectDevice` 取 `DeviceInfo3` 并打开 HAL。

**自测问题**：
- 系统相机与普通 App 同时打开同一颗相机，谁会被驱逐？依据是什么？
- 为什么驱逐要「先通知再等待」，而不是直接断开 Binder？

---

## Stage 4：权限、调试与验证

**打开**：`CameraService.cpp` 行 **124-133**（权限常量）、行 **641-643**（`hasPermissionsForSystemCamera`）；`CameraService.h` 行 **69**（类定义）。

**先看什么（带着问题）**：`CAMERA`、`SYSTEM_CAMERA`、`MANAGE_CAMERA` 三个权限分别保护什么？`dumpsys media.camera` 输出里哪些字段能证明「谁持有相机」？

**答案要点（读完核对）**：

1. `sCameraPermission`（`android.permission.CAMERA`）是普通 App 打开相机的基础权限。
2. `sSystemCameraPermission`（`android.permission.SYSTEM_CAMERA`）用于系统相机/特权场景；`hasPermissionsForSystemCamera` 做组合判断。
3. `sManageCameraPermission`（`android.permission.MANAGE_CAMERA`）用于管理相机状态、注入、手电筒等。
4. `dumpsys media.camera` 的 `Active Camera Clients` 段列出 PID、package、camera ID、状态；`Camera module API version` 段能看出当前 provider 是 2.6。
5. 复现权限问题：撤掉 `CAMERA` 权限后打开相机，服务端返回 `PERMISSION_DENIED`，App 收到 `SecurityException`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SHELL as adb shell
    participant DUMP as dumpsys media.camera
    participant CS as CameraService
    participant PGM as PackageManager
    participant App as 测试App
    SHELL->>DUMP: 查询 Active Camera Clients 与 Camera module API version
    DUMP->>CS: 读取客户端登记与 provider 版本
    CS-->>DUMP: 返回 PID package camera ID 与状态
    App->>CS: 持 CAMERA 权限发起 openCamera
    CS->>PGM: hasPermissionsForSystemCamera 行641-643 检查权限
    PGM-->>CS: 返回授权结果
    alt 有权限
        CS-->>App: 进入 connectHelper 继续打开
    else 没有 CAMERA 权限
        CS-->>App: 返回 PERMISSION_DENIED 转为 SecurityException
    end
    Note over CS,PGM: SYSTEM_CAMERA 与 MANAGE_CAMERA 对应特权场景
```

**看图要点**：`dumpsys media.camera` 的 Active Camera Clients 证明谁持有相机，权限检查落在服务端 `hasPermissionsForSystemCamera` 行 641-643，撤掉 `CAMERA` 权限后返回 `PERMISSION_DENIED` 并转为 `SecurityException`。

**自测问题**：
- 为什么 `cameraserver` 要以独立用户运行，而不是 root？
- `dumpsys media.camera` 里看不到某个 client，可能是哪些原因？

### 权限矩阵

| 权限 | 常量位置 | 典型持有者 | 保护的能力 |
|---|---|---|---|
| `android.permission.CAMERA` | `CameraService.cpp:126` | 普通拍照/录像 App | 打开相机、创建会话 |
| `android.permission.SYSTEM_CAMERA` | `CameraService.cpp:127` | 系统相机、车机倒车 | 系统级相机访问 |
| `android.permission.MANAGE_CAMERA` | `CameraService.cpp:125` | 系统设置、相机管理 | `cameraserver` shell 命令、客户端状态管理、注入类调试 |
| `android.permission.DUMP` | `CameraService.cpp:124` | shell/system | `dumpsys media.camera` |

### `cameraserver` 与 `system_server` 的边界

| 能力 | `cameraserver` | `system_server` |
|---|---|---|
| 相机设备枚举 | 负责 | 不直接参与 |
| 客户端权限检查 | 负责 | 提供 PackageManager 查询 |
| 相机占用仲裁 | 负责 | 不参与 |
| App 进程生命周期 | 不参与 | AMS 负责 |
| 相机策略注入 | 读 `CameraServiceProxy` | 系统服务提供策略 |
| 手电筒状态 | 负责 | 通知上层 |

**边界要点**：`cameraserver` 只关心「相机资源」，不关心 App 是否在前台；前台/后台限制由 App 侧与系统策略共同保证，最终仍落到 `connectHelper` 的检查。

**卡点清单**：

- `CameraService::initialize` 不是公开方法名，实际初始化在构造/`onFirstRef` 与 `enumerateProviders` 中；搜 `enumerateProviders` 更可靠。
- `connect` 有多个重载，行 1589 只是 API2 相关的一个；搜 `CameraService::connect(` 看全部。
- `mActiveClientManager` 的驱逐是「策略 + 通知 + 等待」，不要理解成直接 kill。
- 本基线 manifest 同时声明 AIDL v1 `internal/0` 与 HIDL 2.6 `internal/1`，而 mtkcam3 注册的是 HIDL 2.6 `internal/0`；三者不一致，必须用 `lshal`/`dumpsys media.camera` 确认实际生效的 provider。

**通关标准**：

- 能画出 cameraserver 启动 → enumerateProviders → connect → 仲裁 → connectDevice → HAL open 的链路。
- 能解释三个权限的边界与一个驱逐场景。
- 能用 `dumpsys media.camera` 证明当前谁持有相机、provider 版本是多少。

**回到专题**：看 [`camera/03_camera_service/CameraService与相机服务.md`](../../03_camera_service/CameraService与相机服务.md) 的「2. 核心代码剖析」与「3. 执行流程」；再对照 [`camera/04_camera_hal/CameraHAL3与Provider接入.md`](../../04_camera_hal/CameraHAL3与Provider接入.md) 看 `connectDevice` 之后的 HAL 侧。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
