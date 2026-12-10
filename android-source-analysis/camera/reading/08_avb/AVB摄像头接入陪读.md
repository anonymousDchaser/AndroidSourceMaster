# AVB 车载摄像头接入 · 源码陪读

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`camera/06_avb_hal/车载AVB摄像头接入.md`](../../06_avb_hal/车载AVB摄像头接入.md)
> **前置知识**：了解 Camera HAL 的 provider/device/session/callback 四层契约；知道 AVB 是车载以太网音视频桥接技术，AVTP 是它的传输层协议；读过「Camera HAL Provider 陪读」。
> **重要前提**：**本基线源码树中没有 AVB 摄像头实现**（全树检索 `avbhal` / `avb_hal` 为 0 命中，`hardware/interfaces/camera` 下也没有 AVB provider）。本文不是「读 AVB 源码」，而是「读标准 Camera HAL 契约 + 对照 AVB provider 需要补哪些实现」。
> **预计时长**：2 小时（Stage 1 约 30 分钟，Stage 2-3 各 35 分钟，Stage 4 约 20 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测；AVB 协议细节标注为厂商相关。

**关键行号速查表**：

| 契约 | 位置 | 核实行号 |
|---|---|---|
| Provider 回调 | `hardware/interfaces/camera/provider/2.4/ICameraProvider.hal` | 80 |
| 相机列表 | 同上 | 121 |
| 设备接口 V3.x | 同上 | 187 |
| 设备静态能力 | `hardware/interfaces/camera/device/3.2/ICameraDevice.hal` | 82 |
| 打开设备 | 同上 | 175 |
| 配置流 | `hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal` | 167 |
| 下发请求 | 同上 | 245 |
| 结果回调 | `hardware/interfaces/camera/device/3.2/ICameraDeviceCallback.hal` | 36 |
| 2.6 并发组合 | `hardware/interfaces/camera/provider/2.6/ICameraProvider.hal` | 101 / 149 |
| AIDL 设备打开 | `hardware/interfaces/camera/device/aidl/.../ICameraDevice.aidl` | 187 |
| AIDL 结果回调 | 同上目录 `ICameraDeviceCallback.aidl` | 151 |

---

## Stage 1：先读「一个摄像头必须提供什么」

**打开**：`hardware/interfaces/camera/provider/2.4/ICameraProvider.hal` 行 **80 / 121 / 187**；`hardware/interfaces/camera/device/3.2/ICameraDevice.hal` 行 **82 / 175**；`hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal` 行 **167 / 245**。

**先看什么（带着问题）**：如果一台 AVB 摄像头要出现在 `CameraManager.getCameraIdList()` 里，最少要实现哪几个方法？哪些字段是「必须有」的静态能力？

**答案要点（读完核对）**：

1. Provider 至少实现 `setCallback`（行 80）、`getCameraIdList`（行 121）、`getCameraDeviceInterface_V3_x`（行 187）；`getVendorTags` 可选。
2. Device 至少实现 `getCameraCharacteristics`（行 82）与 `open`（行 175）；没有闪光灯时 `setTorchMode` 返回不支持。
3. Session 至少实现 `configureStreams`（行 167）、`processCaptureRequest`（行 245）、`flush`、`close`；结果通过 callback 回。
4. 静态能力里必须有镜头朝向、传感器尺寸、支持的流配置（分辨率/格式/帧率）、能力列表；缺了框架会拒绝配置流。
5. AVB 摄像头通常没有 3A、没有闪光灯、固定焦距；这些都要在 metadata 里如实声明，否则上层算法会误判。

**自测问题**：
- 一台只支持 1280x720 MJPEG 的 AVB 摄像头，`SCALER_STREAM_CONFIGURATION_MAP` 应该怎么写？
- 为什么 `getCameraCharacteristics` 必须在 `open` 之前可用？

---

## Stage 2：AVB 帧如何变成 Camera 帧

**打开**：`hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal` 行 **167 / 245**；`hardware/interfaces/camera/device/3.2/ICameraDeviceCallback.hal` 行 **36**。

**先看什么（带着问题）**：AVB 收到的是压缩帧还是原始帧？`StreamBuffer.buffer` 要放什么？时间戳与 fence 从哪里来？

**答案要点（读完核对）**：

1. AVTP/IEEE 1722 承载的 payload 格式由厂商决定，常见是 MJPEG 或厂商私有原始格式；**必须先拿到协议栈手册确认**，不能假设。
2. `configureStreams` 时，AVB provider 要把「支持的格式」映射成 HAL 的 `PixelFormat`；MJPEG 通常映射到 `BLOB`/JPEG 路径，原始 YUV 映射到 `YCbCr_420_888`。
3. `processCaptureRequest` 收到请求后，provider 从 AVB 协议栈取一帧，填入 `StreamBuffer.buffer`（`native_handle_t*`，底层是 gralloc buffer）。
4. `CaptureResult` 要回填 `SENSOR_TIMESTAMP`（AVB 帧的采集时间，需与 AVTP presentation time 对齐）、曝光/增益（固定值也要写）、滚动快门（如有）。
5. `acquire_fence`/`release_fence` 必须正确：AVB 写入完成才能让消费者读；如果协议栈是异步回调，fence 要在回调里 signal。

**自测问题**：
- AVB 帧率是 30fps，但 App 用 60fps 请求，provider 应该怎么处理？
- 时间戳直接用「收到帧的系统时间」会带来什么问题？

---

## Stage 3：把 Provider 接进系统

**打开**：参考本基线厂商接入方式：`device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml`（manifest 样例）、`vendor/mediatek/proprietary/hardware/mtkcam3/main/hal/service/service.cpp` 行 **90 / 125 / 130**（服务注册样例）。

**先看什么（带着问题）**：新增一个 provider 需要改 manifest 的哪些字段？init.rc 的 service 怎么起？SELinux 要放什么权限？

**答案要点（读完核对）**：

1. manifest 里新增一个 `<hal>`，`format` 选 `hidl` 或 `aidl`，`name` 为 `android.hardware.camera.provider`，`version` 与接口版本一致，`instance` 用 `external/0` 之类的独立名字。
2. init.rc 新增 service，启动你的 provider 二进制；`class main`、`user cameraserver`、`group camera` 按需配置。
3. SELinux 要给 provider 进程访问 AVB 设备节点/协议栈 socket 的权限；`cameraserver` 要能通过 hwbinder/vndbinder 找到 provider。
4. 编译产物要进 `PRODUCT_PACKAGES`；`device-camera.mk` 是本基线放相机 HAL 包的地方（样例）。
5. 验证顺序：`lshal` 看服务是否注册 → `dumpsys media.camera` 看 provider 是否被枚举 → `CameraManager.getCameraIdList()` 看设备是否出现。

**自测问题**：
- 为什么新 provider 的 instance 名不能与内置 provider 冲突？
- `lshal` 能看到服务但 `dumpsys media.camera` 看不到设备，可能是什么原因？

---

## Stage 4：App 层直连 AVB（真绕过 Camera2）

**打开**：无源码可读；对照 `frameworks/av/camera/ndk/impl/ACameraManager.cpp` 行 **686-760** 理解「标准路径」是什么，再设计私有路径。

**先看什么（带着问题）**：App 想绕过 Camera2 直接拿 AVB 帧，有哪几种方式？各自的权限与生命周期风险是什么？

**答案要点（读完核对）**：

1. 方式 A：私有 AIDL 服务。AVB 协议栈跑在 vendor 进程，暴露 `IAvbCamera` AIDL，App 通过 `ServiceManager` 拿代理，回调里拿 `SharedMemory`/`native_handle`/`AHardwareBuffer`。
2. 方式 B：JNI 直连。App 的 native 库直接调用厂商 AVB SDK（如 genavb/alsa 的封装），在 App 进程内收帧。
3. 方式 C：CameraNDK。注意：**这不是绕过 Camera2 框架**，它仍走 `ICameraService`，只是 C 接口；用它拿 AVB 帧的前提是 AVB 已经注册成 Camera HAL。
4. 真绕过的好处是低延迟、可拿私有格式；代价是失去 Camera2 的权限/生命周期/多客户端仲裁，buffer 与线程都要自己管。
5. 如果 AVB 帧要给多个 App 用，建议仍在 HAL 层做 provider，让 CameraService 统一仲裁；私有服务只给单一特权 App。

**自测问题**：
- 私有 AIDL 服务如何防止普通 App 拿到摄像头数据？
- 为什么 JNI 直连在 App 被杀时更容易泄漏 AVB 资源？

---

## Stage 5：验证清单

1. `lshal | grep camera.provider` 确认服务与 instance。
2. `dumpsys media.camera` 确认 `Camera module API version`、设备 ID、静态能力。
3. 用 Camera2 最小 Demo 打开 AVB 相机，确认 `onOpened`、`configureStreams`、首帧 `onCaptureCompleted`。
4. 抓 Perfetto，比较「AVB 采集时间 → Camera 服务 → App 显示」的端到端延迟。
5. 拔插网线/重启 AVB 设备，确认 `cameraDeviceStatusChange` 与 App 的 `onDisconnected` 行为。

### AVB Provider 实现清单

| 接口 | 必须实现 | 与 AVB 的对应关系 |
|---|---|---|
| `ICameraProvider.setCallback` | 是 | 网线插拔/设备上线通知框架 |
| `ICameraProvider.getCameraIdList` | 是 | 每路 AVB 流一个设备 ID |
| `ICameraProvider.getCameraDeviceInterface_V3_x` | 是 | 返回设备代理 |
| `ICameraDevice.getCameraCharacteristics` | 是 | 分辨率/格式/帧率/朝向 |
| `ICameraDevice.open` | 是 | 建立 AVB 流会话 |
| `ICameraDeviceSession.configureStreams` | 是 | 映射 AVB 格式到 HAL 流 |
| `ICameraDeviceSession.processCaptureRequest` | 是 | 从 AVB 取帧填 buffer |
| `ICameraDeviceCallback.processCaptureResult` | 是 | 回传元数据与 fence |
| `ICameraDeviceSession.flush` / `close` | 是 | 停止流、释放资源 |

### AVB 事实边界（写作/实施都要遵守）

1. **本基线没有 AVB 源码**：不能写「打开 `avbhal` 看某行」，只能写「按契约实现」。
2. **AVTP payload 格式厂商相关**：MJPEG、私有 raw、H.264 都有可能，必须查协议栈手册。
3. **时间同步是难点**：AVTP presentation time 与 Android `SENSOR_TIMESTAMP` 的基准不同，要做时钟域换算。
4. **SELinux 与权限**：vendor 进程访问网口/协议栈 socket、cameraserver 访问 provider，都要放行。
5. **多路并发**：每路 AVB 流一个 `ICameraDevice`，并发能力用 2.6 的 `getConcurrentStreamingCameraIds` 声明。

**卡点清单**：

- 不要把「源码树有 AIDL Camera 接口」当成「AVB 已有 AIDL 实现」；AVB 实现要自己写。
- 不要把 CameraNDK 当成绕过框架；它和 Java Camera2 走同一条服务链。
- AVB 的时间戳不要用「收到帧的时间」，要与 AVTP presentation time 对齐。
- 新 provider 的 manifest/init/sepolicy 三件套缺一不可，只写代码不会出现在相机列表里。

**通关标准**：

- 能列出 AVB provider 必须实现的 provider/device/session/callback 方法。
- 能说清「HAL 层接入」与「App 层直连」的取舍。
- 能给出 manifest/init/sepolicy 的接入清单与验证命令。

**回到专题**：看 [`camera/06_avb_hal/车载AVB摄像头接入.md`](../../06_avb_hal/车载AVB摄像头接入.md) 的「2. HAL 层实现」与「3. App 层实现」；再对照 [`camera/04_camera_hal/CameraHAL3与Provider接入.md`](../../04_camera_hal/CameraHAL3与Provider接入.md) 的接口细节。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
