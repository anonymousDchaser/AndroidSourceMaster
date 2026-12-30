# Camera HAL Provider 接入 · 源码陪读

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`camera/04_camera_hal/CameraHAL3与Provider接入.md`](../../04_camera_hal/CameraHAL3与Provider接入.md)
> **前置知识**：了解 HIDL/AIDL 服务注册与 `ServiceManager` 的基本用法；知道 `camera3_device_t` 是 HAL 侧的设备结构；读过「CameraService 连接陪读」。
> **预计时长**：2.5 小时（Stage 1-3 各 30 分钟，Stage 4 约 40 分钟，Stage 5 约 20 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测。

**关键行号速查表**：

| 环节 | 位置 | 核实行号 |
|---|---|---|
| Provider 回调注册 | `provider/2.4/ICameraProvider.hal` | 80 |
| 厂商 tag | 同上 | 99 |
| 相机列表 | 同上 | 121 |
| 设备接口 V1.x / V3.x | 同上 | 184 / 187 |
| 相机状态回调 | `provider/2.4/ICameraProviderCallback.hal` | 47 |
| 手电筒回调 | 同上 | 65 |
| 设备静态能力 | `device/3.2/ICameraDevice.hal` | 82 |
| 打开设备 | 同上 | 175 |
| 手电筒 | 同上 | 142 |
| 配置流 | `device/3.2/ICameraDeviceSession.hal` | 167 |
| 下发请求 | 同上 | 245 |
| 结果回调 | `device/3.2/ICameraDeviceCallback.hal` | 36 |
| 3.7 配置流 | `device/3.7/ICameraDeviceSession.hal` | 85 |
| 3.7 下发请求 | 同上 | 122 |
| 2.6 并发组合 | `provider/2.6/ICameraProvider.hal` | 101 / 149 |
| MTK service 主函数 | `mtkcam3/main/hal/service/service.cpp` | 90 |
| MTK 注册 HIDL Provider | 同上 | 130 |
| MTK `getCameraIdList` | `mtkcam3/.../provider/2.6/HidlCameraProvider.cpp` | 365 |
| MTK 设备接口 | 同上 | 400 / 438 |
| MTK 配置流 3.5 / 3.6 | `mtkcam3/.../device/3.x/HidlCameraDeviceSession.cpp` | 333 / 374 |
| MTK 下发请求 | 同上 | 444 |
| MTK flush / close | 同上 | 618 / 639 |
| AIDL Provider 接口 | `provider/aidl/.../ICameraProvider.aidl` | 34 |
| AIDL 设备打开 | `device/aidl/.../ICameraDevice.aidl` | 187 |
| AIDL 结果回调 | `device/aidl/.../ICameraDeviceCallback.aidl` | 151 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant App as App进程
    participant CS as cameraserver
    participant Prov as ICameraProvider
    participant Dev as ICameraDevice
    participant Sess as ICameraDeviceSession
    participant CB as ICameraDeviceCallback
    participant HAL as 厂商CameraHAL
    CS->>Prov: setCallback 行80
    CS->>Prov: getVendorTags 行99
    CS->>Prov: getCameraIdList 行121
    Prov-->>CS: 返回设备名列表
    CS->>Prov: getCameraDeviceInterface_V3_x 行187
    Prov-->>CS: 返回 ICameraDevice 代理
    CS->>Dev: getCameraCharacteristics 行82
    Dev-->>CS: 返回静态 metadata
    CS->>Dev: open 传入 ICameraDeviceCallback 行175
    Dev-->>CS: 返回 ICameraDeviceSession
    CS->>Sess: configureStreams 行167
    Sess-->>CS: 返回实际配置与 maxBuffers
    CS->>Sess: processCaptureRequest 行245
    Sess->>HAL: 厂商实现转换并采集
    HAL-->>Sess: 返回一帧结果
    Sess-->>CB: processCaptureResult 行36
    Sess-->>CB: notify shutter 或 error
    CB-->>CS: 回调框架并转发至 App
    Note over Prov,HAL: 本基线运行期走 HIDL 2.6 internal/0
    Note over CS,Sess: 3.7 能力通过 configureStreams_3_7 行85 与 processCaptureRequest_3_7 行122 扩展
```

**看图要点**：全景按四层契约串起 provider 发现、device 能力查询与打开、session 流配置与请求下发、callback 结果回传；provider 只返回设备接口，能力查询与打开在 device，配置、请求与结果在 session 与 callback，3.7 能力通过会话的版本方法扩展。

---

## Stage 1：Provider 只做三件事

**打开**：`hardware/interfaces/camera/provider/2.4/ICameraProvider.hal` 行 **80 / 99 / 121 / 184 / 187**；`hardware/interfaces/camera/provider/2.6/ICameraProvider.hal` 行 **101 / 149**。

**先看什么（带着问题）**：Provider 的 `getCameraIdList` 返回的字符串是什么格式？`getCameraDeviceInterface_V3_x` 与 `_V1_x` 为什么分开？2.6 新增的两个方法解决什么问题？

**答案要点（读完核对）**：

1. `setCallback`（行 80）在 cameraserver 启动时调用一次，之后 provider 用 callback 上报设备插拔与手电筒状态。
2. `getVendorTags`（行 99）让 HAL 注册厂商自定义 metadata tag；框架在 `setUpVendorTags` 时收集。
3. `getCameraIdList`（行 121）返回设备名列表，设备名同时用于 `getCameraDeviceInterface` 与服务名。
4. `getCameraDeviceInterface_V1_x`（行 184）与 `_V3_x`（行 187）分别返回 API1 与 API2/3 的设备代理；新 HAL 只实现 V3_x。
5. 2.6 的 `getConcurrentStreamingCameraIds`（行 101）与 `isConcurrentStreamCombinationSupported`（行 149）用于多摄并发能力查询，框架据此决定能否同时开多颗相机。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant CS as cameraserver
    participant Prov as ICameraProvider
    participant Dev as ICameraDevice
    CS->>Prov: setCallback 行80 启动时调用一次
    Prov-->>CS: 之后上报设备插拔与手电筒状态
    CS->>Prov: getVendorTags 行99
    Prov-->>CS: 返回厂商自定义 metadata tag
    CS->>Prov: getCameraIdList 行121
    Prov-->>CS: 返回设备名列表
    CS->>Prov: getCameraDeviceInterface_V3_x 行187
    Prov-->>CS: 返回 ICameraDevice 代理
    opt 只兼容 API1 的旧设备
        CS->>Prov: getCameraDeviceInterface_V1_x 行184
    end
    CS->>Prov: getConcurrentStreamingCameraIds 行101
    Prov-->>CS: 返回可并发相机组合
    CS->>Prov: isConcurrentStreamCombinationSupported 行149
    Note over Prov,Dev: 多摄并发能力查询在 2.6 新增
```

**看图要点**：provider 只负责回调注册、厂商 tag、设备列表与设备接口返回，其中 `V1_x` 与 `V3_x` 分别服务 API1 与 API2/3，2.6 新增的并发查询用于多摄组合判断。

**自测问题**：
- 为什么 provider 不直接返回相机能力，而是返回一个「设备接口」让框架再查？
- 设备名里带版本号的好处是什么？

---

## Stage 2：Device 提供静态能力与打开入口

**打开**：`hardware/interfaces/camera/device/3.2/ICameraDevice.hal` 行 **82 / 142 / 175**。

**先看什么（带着问题）**：`getCameraCharacteristics` 返回的 metadata 包含哪些关键项？`open` 的参数为什么是 callback？`setTorchMode` 为什么在 device 而不是 session？

**答案要点（读完核对）**：

1. `getCameraCharacteristics`（行 82）返回静态 metadata：镜头朝向、传感器尺寸、支持的流配置、能力列表等；框架把它缓存进 `CameraCharacteristics`。
2. `open(ICameraDeviceCallback callback)`（行 175）返回 `ICameraDeviceSession`；callback 是后续 `processCaptureResult` 与 `notify` 的通道。
3. `setTorchMode`（行 142）在设备未打开时也能用，所以放在 device 接口；它会触发 provider 的 `torchModeStatusChange` 回调。
4. 设备打开是独占的：同一时刻一个 device 只能有一个 session（多摄并发是不同 device）。
5. 打开失败要返回明确状态码，框架据此给 App `onError`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant CS as cameraserver
    participant Dev as ICameraDevice
    participant Sess as ICameraDeviceSession
    participant Prov as ICameraProvider
    CS->>Dev: getCameraCharacteristics 行82
    Dev-->>CS: 返回镜头朝向 传感器尺寸 流配置 能力列表
    CS->>Dev: setTorchMode 行142 设备未打开也可用
    Dev->>Prov: 触发 torchModeStatusChange 回调
    CS->>Dev: open 传入 ICameraDeviceCallback 行175
    alt 设备未打开
        Dev-->>CS: 返回 ICameraDeviceSession
    else 设备已打开
        Dev-->>CS: 返回失败状态 框架转 onError
    end
    Note over Dev,Sess: 同一时刻一个 device 只能有一个 session
```

**看图要点**：静态能力与 `setTorchMode` 都在 device 接口上，`open` 独占成功才返回 session，失败则以状态码让框架转 `onError`。

**自测问题**：
- 为什么 `getCameraCharacteristics` 不放在 provider 上？
- 设备已打开时再 `open` 会发生什么？

---

## Stage 3：Session 的配置、请求与结果

**打开**：`hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal` 行 **167 / 245**；`hardware/interfaces/camera/device/3.2/ICameraDeviceCallback.hal` 行 **36**；`hardware/interfaces/camera/device/3.7/ICameraDeviceSession.hal` 行 **85 / 122**。

**先看什么（带着问题）**：`configureStreams` 返回的 `StreamConfiguration` 里哪些字段由 HAL 决定？`processCaptureRequest` 为什么要求串行调用？结果可以分几次回？

**答案要点（读完核对）**：

1. `configureStreams`（行 167）输入是框架期望的流列表，输出是 HAL 实际接受的配置与每个流的 `maxBuffers`；HAL 可以拒绝不支持的组合。
2. `processCaptureRequest`（行 245）每次带一批请求与要移除的 buffer cache；HAL 必须返回处理了多少个请求。
3. 结果通过 `ICameraDeviceCallback.processCaptureResult`（行 36）回传；元数据与 buffer 可以分多次，最后一次必须完整。
4. `notify` 负责 shutter、error、buffer 丢失等事件；它与 `processCaptureResult` 是两条独立通道。
5. 3.7 的 `configureStreams_3_7`（行 85）与 `processCaptureRequest_3_7`（行 122）在 3.6 基础上增加新能力；框架按 HAL 版本选择调用。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant CS as cameraserver
    participant Sess as ICameraDeviceSession
    participant CB as ICameraDeviceCallback
    CS->>Sess: configureStreams 行167 下发期望流列表
    alt HAL 接受配置
        Sess-->>CS: 返回实际配置与每流 maxBuffers
    else 不支持的流组合
        Sess-->>CS: 拒绝配置
    end
    CS->>Sess: processCaptureRequest 行245 串行调用带一批请求
    Sess-->>CS: 返回已处理请求数
    Sess-->>CB: processCaptureResult 行36 元数据与 buffer 可分多次
    Sess-->>CB: notify shutter error 或 buffer 丢失
    opt HAL 版本为 3.7
        CS->>Sess: configureStreams_3_7 行85 与 processCaptureRequest_3_7 行122
    end
    Note over CS,CB: 结果与 notify 是两条独立通道
```

**看图要点**：`configureStreams` 由 HAL 决定实际接受的配置与 `maxBuffers`，`processCaptureRequest` 要求串行并返回处理数量，结果与 `notify` 分两条独立通道回传。

**自测问题**：
- HAL 在 `configureStreams` 里把 `maxBuffers` 调小，框架会怎么处理？
- 为什么 `processCaptureRequest` 不能并发调用？

---

## Stage 4：本基线厂商实现怎么接

**打开**：`vendor/mediatek/proprietary/hardware/mtkcam3/main/hal/service/service.cpp` 行 **90 / 125 / 130**；`.../main/hal/entry/hidl/provider/2.6/HidlCameraProvider.cpp` 行 **300 / 353 / 365 / 400 / 438**；`.../main/hal/entry/hidl/device/3.x/HidlCameraDeviceSession.cpp` 行 **333 / 374 / 444 / 618 / 639**。

**先看什么（带着问题）**：service 进程启动了哪些 HAL？`HidlCameraProvider` 如何把 AOSP 接口转成 MTK 的 `ICameraProvider`？session 的 `configureStreams_3_5/3_6` 为什么要分版本？

**答案要点（读完核对）**：

1. `service.cpp` 行 90 是 `main`，行 101 用 `/dev/vndbinder` 初始化，行 125 `configureRpcThreadpool(16, true)`。
2. 行 130 注册 HIDL 2.6 `ICameraProvider`，实例名 `internal/0`；同一进程还注册了 `IAdvCamControl`、`IISPModule`、`IPostDevice` 等厂商 HAL。
3. `HidlCameraProvider::setCallback`（行 300）、`getVendorTags`（行 353）、`getCameraIdList`（行 365）、`getCameraDeviceInterface`（行 400）是 AOSP 契约的落点；`getCameraDeviceInterface_V3_x`（行 438）返回 `V3_2::ICameraDevice`。
4. `HidlCameraDeviceSession::configureStreams_3_5`（行 333）与 `_3_6`（行 374）分别处理不同版本的流配置；`processCaptureRequest`（行 444）把 HIDL 请求转成 MTK 的 `CaptureRequest`。
5. `flush`（行 618）与 `close`（行 639）负责收尾；`close` 之后 session 不可再用。

**本基线事实（重要，别写错）**：

- 设备 manifest（`device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml`）**同时声明**了 AIDL `android.hardware.camera.provider` v1 `internal/0` 与 HIDL 2.6 `internal/1`。
- 但 mtkcam3 的 `service.cpp` 注册的是 HIDL 2.6 `internal/0`，且在 mtkcam3 下没有找到 AIDL provider 实现。manifest 与代码的实例名/格式存在不一致，**实际生效的 provider 必须以设备上的 `lshal`、`dumpsys media.camera` 为准**，不要只凭 manifest 下结论。
- 因此文档里统一写「本基线厂商实现是 HIDL 2.6，AIDL 契约在源码树中存在，是否启用看设备 manifest 与实际服务」，避免把「源码有 AIDL」误写成「运行期走 AIDL」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant MTK as mtkcam3 service
    participant SM as ServiceManager
    participant CS as cameraserver
    participant HP as HidlCameraProvider
    participant HS as HidlCameraDeviceSession
    MTK->>MTK: main 行90 用 /dev/vndbinder 初始化 行101
    MTK->>MTK: configureRpcThreadpool 16 行125
    MTK->>SM: 注册 HIDL 2.6 ICameraProvider internal/0 行130
    CS->>SM: 查找 provider 服务
    SM-->>CS: 指向 mtkcam3 service
    CS->>HP: setCallback 行300 与 getVendorTags 行353
    CS->>HP: getCameraIdList 行365
    HP-->>CS: 返回设备名列表
    CS->>HP: getCameraDeviceInterface_V3_x 行438
    HP-->>CS: 返回 V3_2 ICameraDevice
    CS->>HS: configureStreams_3_5 行333 或 configureStreams_3_6 行374
    CS->>HS: processCaptureRequest 行444 转为 MTK CaptureRequest
    CS->>HS: flush 行618 与 close 行639 收尾
    Note over CS,HS: close 之后 session 不可再用
```

**看图要点**：mtkcam3 的 `service.cpp` 用 `/dev/vndbinder` 初始化并注册 HIDL 2.6 `internal/0`，`HidlCameraProvider` 落 `setCallback`、`getVendorTags`、`getCameraIdList` 与设备接口，`HidlCameraDeviceSession` 落各版本 `configureStreams`、`processCaptureRequest` 与收尾方法。

**自测问题**：
- 如果要把一台 AVB 摄像头接进来，provider 需要改哪几个方法？
- 为什么 `getCameraDeviceInterface_V3_x` 返回的是 3.2 设备而不是 3.7？

---

## Stage 5：AIDL 契约对照（为后续迁移做准备）

**打开**：`hardware/interfaces/camera/provider/aidl/android/hardware/camera/provider/ICameraProvider.aidl` 行 **34**；`hardware/interfaces/camera/device/aidl/android/hardware/camera/device/ICameraDevice.aidl` 行 **62 / 187 / 272**；`.../ICameraDeviceCallback.aidl` 行 **69 / 151**。

**先看什么（带着问题）**：AIDL 与 HIDL 的方法名是否一一对应？`processCaptureResult` 的参数为什么是数组？迁移时最容易漏的是什么？

**答案要点（读完核对）**：

1. AIDL `ICameraProvider`（行 34）与 HIDL 2.4 的 provider 方法基本一一对应；设备名格式与实例名规则写在文件头注释里。
2. AIDL `ICameraDevice.getCameraCharacteristics`（行 62）、`open`（行 187）、`setTorchMode`（行 272）与 HIDL 3.2 对应。
3. AIDL `ICameraDeviceCallback.notify`（行 69）与 `processCaptureResult`（行 151）对应 HIDL 的同名方法；AIDL 用强类型数组，HIDL 用 `vec`。
4. 迁移重点：`StreamBuffer`/`NativeHandle` 的封装、fence 传递、metadata 的 FMQ 队列、错误码映射。
5. 迁移后仍要保证 `getCameraIdList` 的设备名与 manifest 实例名一致，否则框架发现不了。

**自测问题**：
- AIDL 与 HIDL 的 `processCaptureResult` 在「分多次回结果」的语义上是否一致？
- 迁移时为什么不能只改接口文件，还要改 manifest 与 init？

**卡点清单**：

- 不要把 manifest 声明当成运行期事实；本基线 manifest 同时写了 AIDL 与 HIDL，必须用 `lshal`/`dumpsys` 确认。
- `getCameraDeviceInterface_V3_x` 返回的是 `V3_2::ICameraDevice`，不是 3.7；版本能力通过 session 的 `_3_x` 方法扩展。
- MTK 的 `service.cpp` 注册实例是 `internal/0`，manifest 写的是 `internal/1`；写作/排查时以设备实际服务名为准。
- `processCaptureRequest` 的串行要求是 HAL 契约，不是框架的任意限制。

**通关标准**：

- 能画出「cameraserver → Provider.getCameraIdList → getCameraDeviceInterface_V3_x → ICameraDevice.open → ICameraDeviceSession.configureStreams → processCaptureRequest → processCaptureResult」全链。
- 能指出 provider/device/session/callback 四个接口各自的职责。
- 能说清本基线 HIDL 2.6 与 AIDL 契约的差异与核实方法。

**回到专题**：看 [`camera/04_camera_hal/CameraHAL3与Provider接入.md`](../../04_camera_hal/CameraHAL3与Provider接入.md) 的「2. 核心代码剖析」与「2.5 新增 provider 的改动清单」；再看 [`camera/06_avb_hal/车载AVB摄像头接入.md`](../../06_avb_hal/车载AVB摄像头接入.md) 如何把 AVB 帧填进这套契约。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant CS as cameraserver
    participant AP as AIDL ICameraProvider
    participant AD as AIDL ICameraDevice
    participant ACB as AIDL ICameraDeviceCallback
    CS->>AP: ICameraProvider.aidl 行34 对照 HIDL 2.4 方法
    AP-->>CS: 返回 getCameraIdList 设备名
    CS->>AD: getCameraCharacteristics 行62
    CS->>AD: open 行187
    AD-->>CS: 返回 session
    AD->>ACB: notify 行69
    AD->>ACB: processCaptureResult 行151 强类型数组
    CS->>AD: setTorchMode 行272
    Note over CS,ACB: 迁移重点是 StreamBuffer 与 NativeHandle 封装 fence 传递 metadata FMQ 与错误码映射
    Note over AP,AD: 设备名必须与 manifest 实例名一致 否则框架发现不了
```

**看图要点**：AIDL 与 HIDL 的 provider、device、callback 方法基本一一对应，差异在强类型数组与封装细节，迁移时还要同步 manifest 与 init 保证设备名一致。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
