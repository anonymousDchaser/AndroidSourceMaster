# Camera HAL3 与 Provider 接入（功能 04）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由基线源码树实测 `grep -n` 与带行号 `sed` 取得，路径均相对 AOSP 根目录。
> 核心文件：`hardware/interfaces/camera/provider/2.4/ICameraProvider.hal`、`2.6/ICameraProvider.hal`、`hardware/interfaces/camera/device/3.2/ICameraDevice.hal`、`3.2/ICameraDeviceSession.hal`、`3.2/ICameraDeviceCallback.hal`、`3.7/ICameraDeviceSession.hal`、`hardware/interfaces/camera/provider/aidl/.../ICameraProvider.aidl`、`hardware/interfaces/camera/device/aidl/.../ICameraDevice.aidl`、`.../ICameraDeviceSession.aidl`、`.../ICameraDeviceCallback.aidl`；厂商侧 `vendor/mediatek/proprietary/hardware/mtkcam3/main/hal/entry/hidl/provider/2.6/HidlCameraProvider.cpp`、`.../device/3.x/HidlCameraDeviceSession.cpp`。
> 一句话摘要：Camera HAL3 不是「一个函数」，而是 **provider → device → session → callback** 四层契约；框架只认接口版本与 buffer/fence/metadata 约定，不认厂商实现。谁要把一路新数据源（例如车载 AVB 摄像头）接进 Android 相机栈，本质上就是实现这套契约。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Camera HAL3 是 `cameraserver` 与厂商相机实现之间的**跨进程契约**，分四层：

- **Provider**：进程级入口，负责枚举相机、上报热插拔、按名字返回 device 接口。HIDL 见 `hardware/interfaces/camera/provider/2.4/ICameraProvider.hal:80-187`；AIDL 见 `hardware/interfaces/camera/provider/aidl/android/hardware/camera/provider/ICameraProvider.aidl:85-147`。
- **Device**：单个相机的静态能力与打开入口。`ICameraDevice.getCameraCharacteristics()` 在 HIDL 3.2 的 `hardware/interfaces/camera/device/3.2/ICameraDevice.hal:82`，`open()` 在 `:175`。
- **Session**：一次「流配置 + 请求流」的生命周期。`configureStreams` 在 `hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal:167`，`processCaptureRequest` 在 `:245`，`flush` 在 `:393`，`close` 在 `:406`。
- **Callback**：HAL 把每帧结果异步回给框架。`processCaptureResult` 在 `hardware/interfaces/camera/device/3.2/ICameraDeviceCallback.hal:113`，`notify` 在 `:152`。

一句话：**Provider 管「有哪些相机」，Device 管「这台相机能干什么」，Session 管「这次出哪些流、怎么出」，Callback 管「出完了怎么交」**。

### 1.2 为什么（Why）——6 个设计要点

1. **版本可协商，接口只增不改**：HIDL 用 `ICameraProvider extends @2.5::ICameraProvider` 逐版叠加；本基线声明 2.6（`device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml:13`），2.6 新增并发流查询（`hardware/interfaces/camera/provider/2.6/ICameraProvider.hal:101`、`:149`）与物理相机可用性回调，老方法全部继承。AIDL 侧同样用 `@VintfStability` 固定版本（`ICameraProvider.aidl:34`）。
2. **Provider 与 Device 分离**：Provider 常驻、轻量，只做枚举与热插拔；Device 才持有硬件。这样相机未打开时不需要上电，`getCameraCharacteristics` 也能读静态能力。
3. **Session 独占流配置**：`configureStreams` 一次性把输入/输出流、格式、尺寸、usage、buffer 数谈定（3.2 `:167`），之后 `processCaptureRequest` 只换参数不换流。避免每帧重新协商，是低延迟的前提。
4. **Buffer 由框架分配、HAL 填充**：`StreamBuffer.buffer` 是 `native_handle_t`（gralloc 句柄），HAL 不能自己 new 一块内存糊弄；acquire/release fence 负责跨进程同步。这样零拷贝链路才能成立。
5. **元数据与图像分离**：`CaptureResult` 只带 3A、时间戳、传感器参数等 metadata，图像在 `StreamBuffer` 里；两者可以不同时机返回，`processCaptureResult` 允许拆多次调用（3.2 `:113` 注释）。
6. **错误走 notify，不走返回值**：`processCaptureRequest` 只表示「收下了」，真正的丢帧、超时、设备错误用 `notify` 的 `ERROR_*` 上报（3.2 `:152`）。框架据此决定重试还是关流。

### 1.3 怎么做（How）

一次完整握手：

**cameraserver 启动 → 枚举 provider → 拿 device 接口 → open 得到 session → configureStreams 谈流 → processCaptureRequest 下发 → HAL 填 buffer → processCaptureResult 回帧 → 框架把 buffer 交给消费者（Surface/ImageReader）**。

厂商要接新硬件，只需实现 Provider/Device/Session 三件套，并把服务注册进 VINTF manifest 与 init。框架侧 `CameraProviderManager` 会按 manifest 声明的名字去 `ServiceManager` 找服务，找不到就跳过。

### 1.4 四层契约全景

```mermaid
graph TD
    CS["cameraserver 的 CameraService"]
    PM["CameraProviderManager"]
    P["ICameraProvider 进程级"]
    D["ICameraDevice 单相机"]
    S["ICameraDeviceSession 会话"]
    CB["ICameraDeviceCallback 回调"]
    HW["Sensor ISP 或 AVB 接收端"]
    CS --> PM
    PM -->|枚举 与 热插拔| P
    P -->|按名字返回| D
    D -->|open 后得到| S
    S -->|configureStreams| HW
    S -->|processCaptureRequest| HW
    HW -->|填 buffer 与 metadata| CB
    CB -->|processCaptureResult| CS
```

**评述**：箭头方向要记牢——**请求向下、结果向上**。`ICameraDeviceCallback` 是 HAL 反向调用框架的接口，不是框架调 HAL；很多初学者把 `processCaptureResult` 当成框架主动拉帧，实际是 HAL 推帧。

### 1.5 本基线差异（实测）

| 项目 | 实测结果 | 证据 |
|---|---|---|
| manifest 声明 | **同时声明 AIDL v1 `internal/0` 与 HIDL 2.6 `internal/1`** | `device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml:2-18` |
| 产品实际构建 | 只构建 HIDL 2.6 的 mediatek service/impl | `device/mediatek/vendor/common/device-camera.mk:12-13` |
| AIDL provider 实现 | 源码树未见 `hardware/interfaces/camera/provider/aidl/default`，也未搜到 AIDL provider service 构建项 | `ls` 实测目录只有 `vts/android/aidl_api` |
| 运行期实际路径 | HIDL 2.6 → `camerahalserver` → mtkcam3 | `.../mtkcam3/main/hal/service/camerahalserver.rc:1` |
| 实例名不一致 | manifest 声明 HIDL `internal/1`，mtkcam3 `service.cpp:130` 注册的是 `internal/0`；实际以 `lshal` / `dumpsys media.camera` 为准 | `manifest_cameraprovider.xml:10-18`、`service.cpp:130` |
| AIDL 接口代码 | 接口与 NDK backend 已随 AOSP 提供，可直接用于新平台迁移 | `hardware/interfaces/camera/device/aidl/...` 目录存在 |

> 结论：**本基线是「HIDL 2.6 实跑 + AIDL 接口预留」的过渡形态**。写新 provider 时，若目标平台已切 AIDL，按 AIDL 契约实现即可；否则照 HIDL 2.6 实现。不要把 manifest 里的 AIDL 声明误当成「AIDL 已经在跑」。

---

## 2. 核心代码剖析

### 2.1 知识点一：Provider 的枚举与设备接口获取

```cpp
// frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp 行 153-172（框架侧入口，已实测）
status_t CameraProviderManager::initialize(wp<CameraProviderManager::StatusListener> listener,
        HidlServiceInteractionProxy* hidlProxy) {
    std::lock_guard<std::mutex> lock(mInterfaceMutex);
    if (hidlProxy == nullptr) {
        ALOGE("%s: No valid service interaction proxy provided", __FUNCTION__);
        return BAD_VALUE;
    }
    mListener = listener;
    mDeviceState = 0;
    auto res = tryToInitAndAddHidlProvidersLocked(hidlProxy);
    if (res != OK) {
        // Logging done in called function;
        return res;
    }
    res = tryToAddAidlProvidersLocked();          // 行 167：AIDL provider 也会尝试枚举
    IPCThreadState::self()->flushCommands();
    return res;
}
```

```java
// hardware/interfaces/camera/provider/2.4/ICameraProvider.hal 行 80-187（HAL 侧契约）
setCallback(ICameraProviderCallback callback) generates (Status status);   // 行 80
getVendorTags() generates (Status status, vec<VendorTagSection> sections); // 行 99
getCameraIdList()                                                          // 行 121
    generates (Status status, vec<string> cameraDeviceNames);
getCameraDeviceInterface_V3_x(string cameraDeviceName) generates           // 行 187
    (Status status, android.hardware.camera.device@3.2::ICameraDevice device);
```

- **这段在做什么**：框架启动时先 `setCallback` 注册热插拔回调，再 `getCameraIdList` 拿相机名，最后按名字 `getCameraDeviceInterface_V3_x` 拿 device binder。
- **为什么这么设计**：Provider 不需要知道 Device 什么时候被 open；它只保证「名字 → binder」的映射稳定。热插拔通过 `ICameraProviderCallback.cameraDeviceStatusChange`（`hardware/interfaces/camera/provider/2.4/ICameraProviderCallback.hal:47`）异步通知。
- **前后接谁**：上接 `CameraProviderManager::initialize`，下接 `ICameraDevice.getCameraCharacteristics`。AIDL 版本对应 `ICameraProvider.aidl:85`（setCallback）、`:119`（getCameraIdList）、`:147`（getCameraDeviceInterface）。

**设备接口不是打开设备**：`getCameraDeviceInterface_V3_x` 只返回 binder，真正上电在 `ICameraDevice.open()`（3.2 `:175`）。这样框架可以先读能力、再决定是否打开。

| 动作 | HIDL 2.6 | AIDL v1 |
|---|---|---|
| 注册回调 | `setCallback` 行 80 | `setCallback` 行 85 |
| 枚举相机 | `getCameraIdList` 行 121 | `getCameraIdList` 行 119 |
| 拿设备接口 | `getCameraDeviceInterface_V3_x` 行 187 | `getCameraDeviceInterface` 行 147 |
| 热插拔回调 | `cameraDeviceStatusChange` 行 47 | `ICameraProviderCallback` 同名方法 |
| 并发流查询 | `getConcurrentStreamingCameraIds` 行 101 | 同版本接口提供 |

### 2.2 知识点二：Device open 与 Session 的诞生

```cpp
// hardware/interfaces/camera/device/3.2/ICameraDevice.hal 行 82-175
getCameraCharacteristics() generates (Status status, CameraMetadata cameraCharacteristics); // 行 82
setTorchMode(TorchMode mode) generates (Status status);                                      // 行 142
open(ICameraDeviceCallback callback) generates (Status status, ICameraDeviceSession session); // 行 175
```

- **这段在做什么**：`open` 把框架的 callback binder 交给 HAL，HAL 返回一个新的 session binder。从此这台相机的所有请求/结果都走 session + callback。
- **为什么 callback 在 open 时绑定**：一个 device 可以先后开多个 session（关闭旧 session 再开新的），但 callback 是设备级的，避免每个 session 重复注册。
- **关键约束**：`open` 成功后，HAL 必须保证 `ICameraDeviceSession.close()` 之前不释放硬件；再次 `open` 同一台相机应返回「已打开」错误，而不是悄悄复用。

```mermaid
sequenceDiagram
    participant FW as CameraService
    participant PR as ICameraProvider
    participant DV as ICameraDevice
    participant SS as ICameraDeviceSession
    FW->>PR: getCameraIdList
    PR-->>FW: cameraDeviceNames
    FW->>PR: getCameraDeviceInterface_V3_x
    PR-->>FW: ICameraDevice binder
    FW->>DV: getCameraCharacteristics
    DV-->>FW: static metadata
    FW->>DV: open callback
    DV-->>FW: ICameraDeviceSession binder
    FW->>SS: configureStreams
    SS-->>FW: HalStream 与 buffer 要求
    FW->>SS: processCaptureRequest
    SS-->>FW: processCaptureResult 与 notify
```

### 2.3 知识点三：configureStreams 谈的是「流 + buffer + usage」

```cpp
// hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal 行 167-169（已实测）
configureStreams(StreamConfiguration requestedConfiguration)
        generates (Status status,
                HalStreamConfiguration halConfiguration);
```

```cpp
// hardware/interfaces/camera/device/3.7/ICameraDeviceSession.hal 行 85-86（3.7 扩展，已实测）
configureStreams_3_7(StreamConfiguration requestedConfiguration)
    generates (Status status, @3.6::HalStreamConfiguration halConfiguration);
```

- **请求里有什么**：每条 `Stream` 带 id、格式（PRIVATE/YUV/JPEG/RAW）、宽高、方向、usage、rotation、`physicalCameraId`；`StreamConfiguration` 还带 `operationMode`（NORMAL/HIGH_SPEED/...）。
- **HAL 回什么**：`halConfiguration` 里的 `HalStream` 会修正 `overrideFormat`、`maxBuffers`、`numBuffers`、`usage`、`dataSpace`。框架必须按 HAL 回的 buffer 数分配，不能硬编码 3。
- **为什么 3.7 要加 `_3_7`**：3.4 之后引入 `StreamBuffer` 的 `buffer_id` 与离线 session，3.7 又扩展了 buffer 管理语义；HIDL 用版本后缀保证老 HAL 不受影响。
- **AIDL 对应**：`hardware/interfaces/camera/device/aidl/android/hardware/camera/device/ICameraDeviceSession.aidl:154`，返回值是 `HalStream[]`，语义与 HIDL 一致。

| 字段 | 谁填 | 含义 | 常见坑 |
|---|---|---|---|
| `format` | 框架请求 | 像素格式 | PRIVATE 是厂商自定义，不能按 NV21 解读 |
| `usage` | 框架请求 | gralloc 用途位 | 少了 GPU_SAMPLED_IMAGE 会导致 GPU 采样失败 |
| `maxBuffers` | HAL 回填 | 该流最多缓存几帧 | 框架按此分配，写小了会丢帧 |
| `overrideFormat` | HAL 回填 | 实际内部格式 | PRIVATE 流常见，App 不可见 |
| `buffer_id` | 3.4+ | 共享 buffer 标识 | 3.4 之前没有，迁移时要判版本 |

### 2.4 知识点四：processCaptureRequest 是「收下」不是「拍完」

```cpp
// hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal 行 245-247（已实测）
processCaptureRequest(vec<CaptureRequest> requests,
        vec<BufferCache> cachesToRemove)
        generates (Status status, uint32_t numRequestProcessed);
```

- **语义**：HAL 返回 `numRequestProcessed` 表示「这一批我收下了几条」。返回 OK 不代表图像已经产生，真正完成在 `processCaptureResult`。
- **批处理**：一次可以传多条 request，HAL 可以全部收下、部分收下或拒绝。框架根据 `numRequestProcessed` 决定剩余请求是否重发。
- **cachesToRemove**：3.2 之后允许 HAL 缓存 buffer 映射；框架不再复用时通过这个字段通知 HAL 解除缓存，防止 fd 泄漏。
- **3.7 扩展**：`processCaptureRequest_3_7`（`hardware/interfaces/camera/device/3.7/ICameraDeviceSession.hal:122`）增加离线 session 与更细的 buffer 语义；AIDL 对应 `ICameraDeviceSession.aidl:478`。

**HAL 侧典型实现顺序**：

1. 校验 request 的 stream id 是否都在本次 session 的配置里；
2. 从 `StreamBuffer` 取出 acquire fence，等它 signal（或直接交给硬件等）；
3. 把 3A/ISP 参数写寄存器，启动曝光；
4. 曝光完成、buffer 写完后，带 release fence 调 `processCaptureResult`；
5. 如果出错，先 `notify(ERROR_REQUEST)`，再按需 `processCaptureResult` 交回空 buffer。

### 2.5 知识点五：processCaptureResult 与 notify 的分工

```cpp
// hardware/interfaces/camera/device/3.2/ICameraDeviceCallback.hal 行 113-152
processCaptureResult(vec<CaptureResult> results); // 行 113
notify(vec<NotifyMsg> msgs);                      // 行 152
```

- **`processCaptureResult` 交什么**：`frame_number`、`result`（metadata）、`output_buffers`（每条流的 buffer + release fence + status）、`input_buffer`（reprocess 时）。
- **`notify` 交什么**：`ERROR_DEVICE`、`ERROR_REQUEST`、`ERROR_BUFFER`、`SHUTTER`。其中 `SHUTTER` 带曝光开始时间戳，是帧率统计与 AE 调试的关键。
- **允许拆包**：一帧的 metadata 与 buffer 可以分两次 `processCaptureResult` 返回；框架按 `frame_number` 聚合。这给低延迟「先出 metadata 再出图」留下了空间。
- **AIDL 对应**：`ICameraDeviceCallback.aidl:69`（notify）、`:151`（processCaptureResult）。

### 2.6 知识点六：MTK 厂商 HAL 的落点（本基线）

```cpp
// vendor/mediatek/proprietary/hardware/mtkcam3/main/hal/entry/hidl/provider/2.6/HidlCameraProvider.cpp 行 300-442
setCallback(const ::android::sp<V2_4::ICameraProviderCallback>& callback) // 行 300
getVendorTags(getVendorTags_cb _hidl_cb)                                  // 行 353
getCameraIdList(getCameraIdList_cb _hidl_cb)                              // 行 365
getCameraDeviceInterface(...)                                             // 行 400
getCameraDeviceInterface_V1_x(...)                                        // 行 424
getCameraDeviceInterface_V3_x(...)                                        // 行 438
```

```cpp
// vendor/mediatek/proprietary/hardware/mtkcam3/main/hal/entry/hidl/device/3.x/HidlCameraDeviceSession.cpp 行 333-648
configureStreams_3_5(...)        // 行 333
configureStreams_3_6(...)        // 行 374
processCaptureRequest(...)       // 行 444
processCaptureRequest_3_4(...)   // 行 507
flush()                          // 行 618
close()                          // 行 639
```

- **provider 实现**：`HidlCameraProvider` 继承 `V2_6::ICameraProvider`，把请求转给 MTK 内部的 `mManager`（`setCallbacks` 在行 344）。
- **session 实现**：`HidlCameraDeviceSession` 把 HIDL 类型转成 MTK 内部 `CaptureRequest`，再调 `mSession->processCaptureRequest`（行 495、551）。
- **服务进程**：`camerahalserver` 由 init 拉起（`.../mtkcam3/main/hal/service/camerahalserver.rc:1-7`），运行用户 `cameraserver`，`task_profiles CameraServiceCapacity`。
- **为什么值得读**：这是「一个真实厂商如何实现 HAL3 契约」的最佳样本；新增 AVB provider 时，类型转换、buffer 处理、错误码映射都可以照抄这套结构。

### 2.7 知识点七：新增一个 Provider 要改哪些文件

以新增 `external/avb` 这一路相机为例（假设独立进程）：

| 步骤 | 文件 | 改什么 |
|---|---|---|
| 1 | 新建 `vendor/<平台>/hardware/camera/avb/provider/Android.bp` | `cc_binary` 或 `cc_library`，链接 `android.hardware.camera.provider@2.6`、`android.hardware.camera.device@3.2` |
| 2 | 新建 `AvbCameraProvider.cpp` | 实现 `ICameraProvider`：`setCallback` / `getCameraIdList` / `getCameraDeviceInterface` |
| 3 | 新建 `AvbCameraDevice.cpp` | 实现 `ICameraDevice`：`getCameraCharacteristics` / `open` / `setTorchMode` |
| 4 | 新建 `AvbCameraSession.cpp` | 实现 `ICameraDeviceSession`：`configureStreams` / `processCaptureRequest` / `flush` / `close` |
| 5 | 新建 `avb-camera-provider.rc` | `service avb-camera-provider /vendor/bin/hw/avb-camera-provider`，`class hal`，用户 `cameraserver` |
| 6 | 修改设备 manifest | 增加 `<hal format="hidl"><name>android.hardware.camera.provider</name><version>2.6</version><instance>external/0</instance>` |
| 7 | 修改 `device.mk` | `PRODUCT_PACKAGES += avb-camera-provider` |
| 8 | 修改 sepolicy | 给新进程 `hal_camera_server` 域、`camera_device` 访问、AVB socket/字符设备权限 |
| 9 | 验证 | `adb shell lshal | grep camera`、`dumpsys media.camera`、`adb shell cmd media.camera ...` |

> 关键：**不要改 `hardware/interfaces/camera` 下的 AOSP 接口**。新增 provider 是「实现已有接口」，不是「改接口」；接口一改，CTS/VTS 与框架兼容性全断。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as App 或 CameraService 客户端
    participant CS as CameraService
    participant PM as CameraProviderManager
    participant PR as ICameraProvider
    participant DV as ICameraDevice
    participant SS as ICameraDeviceSession
    participant HAL as 厂商 HAL 实现
    APP->>CS: openCamera
    CS->>PM: getCameraCharacteristics
    PM->>PR: getCameraDeviceInterface_V3_x
    PR-->>PM: ICameraDevice
    PM->>DV: getCameraCharacteristics
    DV-->>PM: static metadata
    CS->>DV: open callback
    DV-->>CS: ICameraDeviceSession
    CS->>SS: configureStreams
    SS-->>CS: HalStream 列表
    CS->>SS: processCaptureRequest
    SS->>HAL: 写寄存器 启动曝光
    HAL-->>SS: 曝光完成 buffer 就绪
    SS-->>CS: processCaptureResult
    SS-->>CS: notify SHUTTER
    CS-->>APP: onCaptureCompleted 或 ImageReader 回调
```

**读图要点**：

1. `getCameraCharacteristics` 调用两次是正常的：一次在 ProviderManager 选设备时，一次在 CameraService 缓存能力时。
2. `configureStreams` 只发生一次（除非换流），`processCaptureRequest` 每帧都发生。
3. `notify SHUTTER` 与 `processCaptureResult` 的顺序不固定；框架按 `frame_number` 聚合。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Camera HAL3 的四层接口分别负责什么？
**常考厂商**：小米 / OPPO / 比亚迪 / 大疆
**考点**：Provider/Device/Session/Callback 的职责边界
**答案**：
- Provider：枚举相机、热插拔、按名字返回 device（`ICameraProvider.hal:121`、`:187`）。
- Device：静态能力与打开入口（`ICameraDevice.hal:82`、`:175`）。
- Session：流配置与请求生命周期（`ICameraDeviceSession.hal:167`、`:245`）。
- Callback：结果与错误异步上报（`ICameraDeviceCallback.hal:113`、`:152`）。
- **加分项**：Provider 常驻但不上电，Device open 才上电，这是为了省电与快速枚举。

### Q2. 为什么 `processCaptureRequest` 返回 OK 不代表拍照成功？
**常考厂商**：华为 / 荣耀 / 蔚来
**考点**：异步请求语义
**答案**：
- 返回的是 `numRequestProcessed`，只表示 HAL 收下了几条（3.2 `:245`）。
- 真正的完成在 `processCaptureResult`（3.2 `:113`）；错误在 `notify`（3.2 `:152`）。
- **追问**：如果只收下一部分怎么办？框架按 `numRequestProcessed` 重发剩余请求，不会假定全部成功。

### Q3. `configureStreams` 里 HAL 为什么要回填 `HalStream`？
**常考厂商**：OPPO / vivo / 理想
**考点**：buffer 数量与格式由谁决定
**答案**：
- 框架提出「我要什么流」，HAL 回「我实际能给你什么」：`overrideFormat`、`maxBuffers`、`usage`、`dataSpace`。
- 框架必须按 HAL 回填的 `maxBuffers` 分配，硬编码 3 会在高帧率/慢消费者场景丢帧。
- **加分项**：PRIVATE 流的 `overrideFormat` 是厂商内部格式，App 不能按 NV21 解读。

### Q4. HIDL 3.7 的 `configureStreams_3_7` 与 3.2 有什么区别？
**常考厂商**：小米 / 字节
**考点**：HAL 版本演进
**答案**：
- 3.7 在 3.6 基础上扩展 buffer 管理与离线 session 语义（`ICameraDeviceSession.hal:85`）。
- 老 HAL 只需实现 3.2；框架按 `getInterfaceVersion` 选择调用哪个后缀。
- **追问**：为什么不用一个函数加参数？HIDL 的版本化方法保证二进制兼容，避免老 HAL 重编。

### Q5. AIDL Camera HAL 与 HIDL 的最大区别是什么？
**常考厂商**：华为 / 小米 / 车厂
**考点**：AIDL/HIDL 迁移
**答案**：
- 传输层：HIDL 走 hwbinder + FMQ；AIDL 走 binder + `@VintfStability` 稳定 ABI。
- 类型：AIDL 用 `StreamBuffer`/`HalStream`/`CaptureResult` 强类型 parcelable（`ICameraDeviceSession.aidl:154`）。
- 本基线：manifest 同时声明 AIDL v1 与 HIDL 2.6，但只构建 HIDL 2.6（`manifest_cameraprovider.xml:2-18`、`device-camera.mk:12-13`）。
- **加分项**：迁移不是改接口名，而是把 `hidl_vec`/`hidl_handle` 换成 `List`/`NativeHandle`，并重做 VTS。

### Q6. 相机 HAL 的 buffer 是谁分配的？为什么不能自己 malloc？
**常考厂商**：比亚迪 / 大疆 / 蔚来
**考点**：gralloc 与零拷贝
**答案**：
- 框架按 `HalStream.maxBuffers` 通过 gralloc 分配，把 `native_handle_t` 放进 `StreamBuffer.buffer`。
- HAL 自己 malloc 会导致消费者（Surface/ImageReader/编码器）无法零拷贝，还可能跨进程 fd 失效。
- **追问**：fence 怎么用？HAL 等 acquire fence 再写，写完给 release fence，消费者等 release fence 再读。

### Q7. 相机热插拔是怎么上报的？
**常考厂商**：理想 / 小鹏 / 小米
**考点**：Provider callback
**答案**：
- `ICameraProviderCallback.cameraDeviceStatusChange`（2.4 `:47`）上报 `PRESENT/ENUMERATED/NOT_PRESENT`。
- 框架更新 `CameraManager` 的可用列表，再触发 `onCameraAvailable/onCameraUnavailable`（`CameraManager.java:1153`、`:1168`）。
- **加分项**：外部相机（USB/AVB）必须走热插拔，不能只在 `getCameraIdList` 里静态列出。

### Q8. 一个 Provider 能枚举多路相机吗？并发怎么表达？
**常考厂商**：高通 / 联发科 / 车厂
**考点**：多摄与并发
**答案**：
- 能。`getCameraIdList` 返回多个名字，每个名字对应一个 `ICameraDevice`。
- 2.6 新增 `getConcurrentStreamingCameraIds`（2.6 `:101`）与 `isConcurrentStreamCombinationSupported`（2.6 `:149`），显式声明哪几路能同时出流。
- **追问**：逻辑多摄怎么表示？一个 logical camera + 多个 physical id，`getPhysicalCameraIds()`（`CameraCharacteristics.java:698`）。

### Q9. 如果 HAL 进程崩溃，框架怎么感知？
**常考厂商**：华为 / 荣耀 / 车企
**考点**：死亡通知与恢复
**答案**：
- binder 死亡会触发 `linkToDeath` 回调，`CameraProviderManager` 把该 provider 标记为不可用。
- 已打开的 session 收到 `ERROR_DEVICE`（`ICameraDeviceCallback.hal:152`），框架回调 App 的 `onDisconnected`。
- **加分项**：provider 重启后要重新 `setCallback` 并重发 `cameraDeviceStatusChange`，否则框架不会重新枚举。

### Q10. 新增一路 AVB 相机，最小改动集是什么？
**常考厂商**：车厂 / Tier1
**考点**：HAL 接入工程化
**答案**：
- 实现 Provider/Device/Session 三件套 + callback；
- 注册 init.rc、VINTF manifest、`PRODUCT_PACKAGES`、sepolicy；
- 用 `lshal`、`dumpsys media.camera`、`vts` 验证。
- **加分项**：不要改 AOSP 接口；不要把 AVB 帧直接塞给 App 绕过 HAL，否则 Camera2/CTS 全部失效。

---

## 5. 新手阅读指引

### 第 1 步：先看接口，不看实现
- **读什么**：`hardware/interfaces/camera/provider/2.4/ICameraProvider.hal` 行 60-190；`hardware/interfaces/camera/device/3.2/ICameraDevice.hal` 行 54-180；`ICameraDeviceSession.hal` 行 67-410。
- **为什么读**：先把四层契约的「方法名 + 参数 + 返回」建立肌肉记忆，再看厂商实现就不会迷路。
- **答案要点**：Provider 枚举、Device 开流、Session 配置/请求、Callback 回结果。
- **自测问题**：`open()` 返回的是什么？`configureStreams()` 返回的 `HalStream` 里哪个字段决定 buffer 数？

### 第 2 步：跟一遍框架侧调用链
- **读什么**：`frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp` 行 153；`CameraService.cpp` 行 741、1589、1675、1756。
- **为什么读**：看清 cameraserver 如何把 App 的 `openCamera` 翻译成 HAL 调用。
- **答案要点**：`CameraService::connect` 负责权限/冲突检查，`connectDevice` 才真正 open。
- **自测问题**：同一个相机被两个 App 打开时，哪一层拒绝？拒绝码是什么？

### 第 3 步：读一个真实厂商实现
- **读什么**：`vendor/mediatek/proprietary/hardware/mtkcam3/main/hal/entry/hidl/provider/2.6/HidlCameraProvider.cpp` 行 300-442；`.../device/3.x/HidlCameraDeviceSession.cpp` 行 333-648。
- **为什么读**：这是「契约怎么落到硬件」的完整样本，包含 HIDL 类型转换、错误码映射、buffer 处理。
- **答案要点**：provider 只是转发；session 才是真正干活的地方；`processCaptureRequest` 内部会调 MTK 的 `mSession`。
- **自测问题**：MTK 的 `processCaptureRequest` 返回的 `numRequestProcessed` 是怎么算的？

### 第 4 步：动手验证
- **命令**：`adb shell lshal | grep camera`、`adb shell dumpsys media.camera`、`adb shell cmd media.camera help`、`adb shell cat /vendor/etc/vintf/manifest.xml | grep -A5 camera`。
- **看什么**：provider 实例名、版本、当前打开的 client、每路流的配置。
- **自测问题**：`dumpsys media.camera` 里哪个字段能看出当前是 HIDL 还是 AIDL provider？

---

## 6. 边界说明

**深入分析**：
- Provider/Device/Session/Callback 四层契约与版本演进；
- `configureStreams` 的 buffer/format/usage 协商；
- `processCaptureRequest` 的异步语义与 `processCaptureResult` 的拆包；
- MTK 厂商 HAL 的入口与类型转换。

**简要说明**：
- ISP/3A 算法内部实现不在本文范围；本文只讲契约与数据怎么进出。
- AVB/TSN 协议栈细节见专题 06；本文只讲「如何把 AVB 接成 Camera HAL」。
- `CameraService` 的权限模型（`android.permission.CAMERA`、AppOps）只点到为止，详见专题 03。

**边界提醒**：HAL 接口是 **VINTF 稳定 ABI**，任何字段增删都要走版本升级；不要为了一个项目改 `hardware/interfaces/camera`，否则 CTS/VTS 与 GMS 认证都会受影响。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    HAL["Camera HAL3 契约层"]
    CS["CameraService"]
    PM["CameraProviderManager"]
    CAM["Camera2 与 CameraNDK"]
    APP["App 与相机应用"]
    VINTF["VINTF manifest 与 init"]
    SEP["SELinux 与权限"]
    HW["Sensor ISP 或 AVB 接收端"]
    HAL --> CS
    CS --> PM
    CS --> CAM
    CAM --> APP
    HAL --> VINTF
    HAL --> SEP
    HAL --> HW
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| CameraService | 调 Provider/Device/Session | `frameworks/av/services/camera/libcameraservice/CameraService.cpp:1589` | 权限、冲突、连接管理 |
| CameraProviderManager | 枚举 provider、拿 device | `.../common/CameraProviderManager.cpp:153` | 服务发现、能力缓存 |
| Camera2 / NDK | 把 App 请求翻译成 session 调用 | `frameworks/base/core/java/android/hardware/camera2/`、`frameworks/av/camera/ndk/` | API 封装、回调分发 |
| VINTF / init | 声明并拉起 provider 服务 | `device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml`、`.../camerahalserver.rc` | 服务注册、进程生命周期 |
| SELinux | 给 provider 进程与设备节点授权 | `device/mediatek/sepolicy/` | 访问控制 |
| 硬件/AVB | 提供真实帧与时间戳 | 厂商驱动、AVB 协议栈 | 采集、曝光、传输 |

### 7.3 逐模块业务说明

**CameraService**：它不关心厂商是谁，只关心「这个 client 有没有权限、这台相机有没有被别人占用」。`connect` 系列函数（`CameraService.cpp:1589`、`:1675`、`:1756`）做的是准入与冲突裁决；真正 open 之后，它把 session binder 交给上层。

**CameraProviderManager**：它是「服务发现 + 能力缓存」层。启动时枚举所有 `android.hardware.camera.provider` 实例，按 manifest 的 `internal/external` 分类；`getCameraCharacteristics` 会缓存静态 metadata，避免每次都跨进程。

**Camera2 / NDK**：它们把 App 的「预览/拍照/录像」翻译成 `createCaptureRequest` + `setRepeatingRequest`。NDK 只是换了一套 C 接口，底层仍然调 CameraService，不存在「绕过 HAL」这回事。

**VINTF / init**：manifest 决定「框架能不能发现你」，init.rc 决定「进程起不起来」。两者缺一，`lshal` 里看不到，CameraService 也不会枚举。

**SELinux**：相机 HAL 是高风险域，必须限制它能访问哪些设备节点、socket、属性。新 provider 常见失败就是 `avc denied` 打不开 `/dev/video*` 或 AVB socket。

---

## 8. 教学专家补充

### 8.1 最容易混的三个概念

1. **Provider ≠ 进程**：一个进程可以实现多个 provider 实例（internal/0、external/0），也可以一个 provider 一个进程。manifest 的 instance 名才是框架找服务的 key。
2. **Device ≠ 硬件**：`ICameraDevice` 是「能力查询 + 打开入口」，未 open 前不上电；不要把它当成「已经打开的相机」。
3. **Session ≠ 流**：Session 是「一次配置的生命周期」，里面可以有多条流；换流要重新 `configureStreams`，不是加一条流就行。

### 8.2 调试入口

- `adb shell lshal --types=b | grep camera`：看 provider 是否注册、版本是多少。
- `adb shell dumpsys media.camera`：看当前 client、打开的相机、流配置、错误计数。
- `adb logcat -s CameraService Camera3-Device HidlCameraProvider`：看连接、配置、请求失败。
- `adb shell cat /vendor/etc/vintf/manifest.xml`：确认 manifest 里到底声明了哪些 provider。
- `adb shell dmesg | grep -i camera`：看驱动/ISP 是否报错。

### 8.3 本基线特有的坑

- **manifest 双声明**：AIDL v1 与 HIDL 2.6 同时存在，但只有 HIDL 有实现。写新代码时不要因为看到 AIDL 声明就以为可以调 AIDL provider。
- **`camerahalserver` 用户是 `cameraserver`**：新 provider 若用别的用户，权限与 socket 访问会不一致。
- **`task_profiles CameraServiceCapacity`**：这是性能配置，新 provider 建议照抄，否则高帧率下会被调度拖慢。
- **HIDL 2.6 的并发查询**：`getConcurrentStreamingCameraIds` 是「声明式」的，HAL 不回也不影响单路出流；但车机多路场景必须实现，否则框架无法判断能否同时开。

### 8.4 与后续专题的衔接

- 想看 App 怎么调：读专题 02（Camera2）与 05（CameraNDK）。
- 想看数据怎么流动：读专题 07（数据流与 Buffer）。
- 想把 AVB 接进来：读专题 06（车载 AVB 摄像头接入），本文的契约就是它的实现模板。
- 想排查 HAL 报错：读专题 03（CameraService）与 08（CPU 占用优化）的调试章节。

### 8.5 一句话总结

**HAL3 的本质是「四层契约 + 一套 buffer/fence 协议」；厂商实现的是契约，不是接口定义。新增一路相机，先问「我的 provider 叫什么、我的 session 怎么填 buffer」，再谈算法。**

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
