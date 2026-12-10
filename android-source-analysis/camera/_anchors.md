# Camera 专题源码锚点清单（内部使用，不生成 HTML）

> 本文件是写作时的实测锚点底稿，文件名以下划线开头，`build_html.py` 会跳过它。
> 所有行号均在基线源码树实测取得（`grep -n` / 带行号 `sed`）。写作时若引用新锚点，必须自己再实测一次，不得照抄本文件以外的记忆。

## 0. 基线口径

- 源码基线：Android 13（TP1A），MTK 定制分支。
- 文档中**禁止出现**内网服务器名、内网目录名；平台定制统一写成「C 平台定制」。
- 联系邮箱统一写 `lzxDchaser@126.com`。
- 换行统一 LF；正文简体中文；代码保留英文并加中文行号注释。
- 每篇专题固定 8 章：功能说明与设计理念 / 核心代码剖析 / 执行流程 / 大厂面试题 Top 10 / 新手阅读指引 / 边界说明 / 模块关系图与关联模块业务 / 教学专家补充。
- Demo 固定 10 章：场景与需求 / AOSP 原生实现全景 / 原生能力边界 / 方案选型 / 完整实现 / 集成编译 / 验证方法 / 排错表 / 风险回退 / 延伸问答。
- Mermaid 节点标签禁止 `( ) [ ] { } < > ; #` 与引号、反引号。

## 1. App 层 Camera2

| 锚点 | 文件 | 行号 |
|---|---|---|
| `getCameraIdList` | `frameworks/base/core/java/android/hardware/camera2/CameraManager.java` | 216 |
| `registerAvailabilityCallback` | 同上 | 353 / 372 |
| `getCameraCharacteristics` | 同上 | 567 |
| `openCamera` 三个重载 | 同上 | 825 / 862 / 927 |
| `openCameraForUid` | 同上 | 957 / 988 |
| `AvailabilityCallback.onCameraAvailable` | 同上 | 1153 |
| `AvailabilityCallback.onCameraUnavailable` | 同上 | 1168 |
| `onCameraAccessPrioritiesChanged` | 同上 | 1193 |
| `onPhysicalCameraAvailable` | 同上 | 1215 |
| `TEMPLATE_PREVIEW / STILL_CAPTURE / RECORD` | `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java` | 78 / 90 / 104 |
| `createCaptureSession` | 同上 | 243 |
| `StateCallback.onOpened` | 同上 | 1452 |
| `onClosed` | 同上 | 1465 |
| `capture` | `frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java` | 363 |
| `captureBurst` | 同上 | 478 |
| `setRepeatingRequest` | 同上 | 601 |
| `stopRepeating` | 同上 | 约 660（写作前复核） |
| `LENS_FACING` | `frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java` | 1604 |
| `getPhysicalCameraIds` | 同上 | 698 |
| `getAvailableCaptureRequestKeys` | 同上 | 594 |
| `CONTROL_AE_MODE` | `frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java` | 1369 |
| `CONTROL_AE_PRECAPTURE_TRIGGER` | 同上 | 1555 |
| `CONTROL_AF_MODE` | 同上 | 1598 |
| `CONTROL_AWB_MODE` | 同上 | 1820 |
| `SENSOR_EXPOSURE_TIME` | 同上 | 3214 |
| `SENSOR_SENSITIVITY` | 同上 | 3337 |
| `CONTROL_AE_EXPOSURE_COMPENSATION` | 同上 | 1264 |

## 2. ImageReader / 显示控件

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ImageReader.newInstance` | `frameworks/base/media/java/android/media/ImageReader.java` | 137 / 248 / 267 |
| `getSurface` | 同上 | 470 |
| `acquireLatestImage` | 同上 | 506 |
| `acquireNextImage` | 同上 | 618 |
| `setOnImageAvailableListener` | 同上 | 683 |
| `SurfaceView.getHolder` | `frameworks/base/core/java/android/view/SurfaceView.java` | 302 |
| `SurfaceView.setZOrderMediaOverlay` | 同上 | 638 |
| `TextureView.setSurfaceTexture` | `frameworks/base/core/java/android/view/TextureView.java` | 848 |
| `TextureView.setSurfaceTextureListener` | 同上 | 898 |

## 3. CameraService / cameraserver

| 锚点 | 文件 | 行号 |
|---|---|---|
| `CameraService::getCameraCharacteristics` | `frameworks/av/services/camera/libcameraservice/CameraService.cpp` | 741 |
| `CameraService::connect` | 同上 | 1589 |
| `CameraService::connectDevice` | 同上 | 1675 |
| `CameraService::connectHelper` | 同上 | 1756 |
| `CameraService` 类定义 | `frameworks/av/services/camera/libcameraservice/CameraService.h` | 69 |
| `initialize` 声明 | 同上 | 272 |
| `main` / `CameraService::instantiate` | `frameworks/av/camera/cameraserver/main_cameraserver.cpp` | 25 / 36 |
| `CameraProviderManager::initialize` | `frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp` | 153 |
| `CameraProviderManager::getCameraCharacteristics` | 同上 | 358 |
| `CameraProviderManager::getCameraCharacteristicsLocked` | 同上 | 2695 |

## 4. Camera3Device / 数据流

| 锚点 | 文件 | 行号 |
|---|---|---|
| `Camera3Device::capture` | `frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp` | 755 |
| `Camera3Device::captureList` | 同上 | 836 |
| `Camera3Device::configureStreams` | 同上 | 1322 |
| `Camera3Device::createDefaultRequest` | 同上 | 1383 |
| `Camera3Device::waitUntilDrained` | 同上 | 1463 |
| `Camera3Device::flush` | 同上 | 1727 |
| `Camera3Device::configureStreamsLocked` | 同上 | 2278 |
| `processCaptureResult`（实际实现） | `frameworks/av/services/camera/libcameraservice/device3/Camera3OutputUtils.cpp` | 467 |
| `Camera3Stream::getBuffer` | `frameworks/av/services/camera/libcameraservice/device3/Camera3Stream.cpp` | 650 |
| `Camera3Stream::returnBuffer` | 同上 | 740 |
| `Camera3Stream::getBuffers` | 同上 | 1031 |
| `Camera3OutputStream::getBufferLocked` | `frameworks/av/services/camera/libcameraservice/device3/Camera3OutputStream.cpp` | 259 |
| `Camera3OutputStream::queueBufferToConsumer` | 同上 | 341 |
| `Camera3OutputStream::returnBufferLocked` | 同上 | 347 |
| `Camera3OutputStream::returnBufferCheckedLocked` | 同上 | 439 |

## 5. Camera HAL 接口

### 5.1 HIDL（本基线实际加载 2.6）

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ICameraProvider.setCallback` | `hardware/interfaces/camera/provider/2.4/ICameraProvider.hal` | 80 |
| `getVendorTags` | 同上 | 99 |
| `getCameraIdList` | 同上 | 121 |
| `getCameraDeviceInterface_V1_x` | 同上 | 184 |
| `getCameraDeviceInterface_V3_x` | 同上 | 187 |
| `cameraDeviceStatusChange` | `hardware/interfaces/camera/provider/2.4/ICameraProviderCallback.hal` | 47 |
| `torchModeStatusChange` | 同上 | 65 |
| `ICameraDevice.getCameraCharacteristics` | `hardware/interfaces/camera/device/3.2/ICameraDevice.hal` | 82 |
| `ICameraDevice.setTorchMode` | 同上 | 142 |
| `ICameraDevice.open` | 同上 | 175 |
| `ICameraDeviceSession.configureStreams` | `hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal` | 167 |
| `ICameraDeviceCallback.processCaptureResult` | `hardware/interfaces/camera/device/3.2/ICameraDeviceCallback.hal` | 36 |
| `configureStreams_3_7` | `hardware/interfaces/camera/device/3.7/ICameraDeviceSession.hal` | 85 |
| `processCaptureRequest_3_7` | 同上 | 122 |
| 2.6 新增并发查询 | `hardware/interfaces/camera/provider/2.6/ICameraProvider.hal` | 开头注释 + 方法区（写作时复核） |

### 5.2 AIDL（manifest 已声明 internal/0，但产品未构建 AIDL 厂商实现，运行期走 HIDL 2.6）

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ICameraProvider` 接口声明 | `hardware/interfaces/camera/provider/aidl/android/hardware/camera/provider/ICameraProvider.aidl` | 34 |
| `ICameraProviderCallback` | `hardware/interfaces/camera/provider/aidl/android/hardware/camera/provider/ICameraProviderCallback.aidl` | 写作时复核 |
| `ICameraDeviceCallback.notify` | `hardware/interfaces/camera/device/aidl/android/hardware/camera/device/ICameraDeviceCallback.aidl` | 69 |
| `ICameraDeviceCallback.processCaptureResult` | 同上 | 约 100（写作时复核） |
| `ICameraDevice` | `hardware/interfaces/camera/device/aidl/android/hardware/camera/device/ICameraDevice.aidl` | 写作时复核 |
| AIDL 目录存在性 | `hardware/interfaces/camera/provider/aidl`、`.../device/aidl` | — |

### 5.3 MTK 厂商 HAL 实现入口（本基线）

| 锚点 | 文件 | 行号 |
|---|---|---|
| service 主函数 | `vendor/mediatek/proprietary/hardware/mtkcam3/main/hal/service/service.cpp` | 写作时复核 |
| `HidlCameraProvider::setCallback` | `.../main/hal/entry/hidl/provider/2.6/HidlCameraProvider.cpp` | 300 |
| `getVendorTags` | 同上 | 353 |
| `getCameraIdList` | 同上 | 365 |
| `getCameraDeviceInterface` | 同上 | 400 |
| `getCameraDeviceInterface_V3_x` | 同上 | 438 |
| `configureStreams_3_5` | `.../main/hal/entry/hidl/device/3.x/HidlCameraDeviceSession.cpp` | 333 |
| `configureStreams_3_6` | 同上 | 374 |
| `processCaptureRequest` | 同上 | 444 |
| `processCaptureRequest_3_4` | 同上 | 507 |
| `flush` | 同上 | 618 |
| `close` | 同上 | 639 |

## 6. Camera NDK

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ACameraManager_getCameraIdList` | `frameworks/av/camera/ndk/NdkCameraManager.cpp` | 50 |
| `ACameraManager_registerAvailabilityCallback` | 同上 | 70 |
| `ACameraManager_getCameraCharacteristics` | 同上 | 162 |
| `ACameraManager_openCamera` | 同上 | 181 |
| `ACameraDevice_close` | `frameworks/av/camera/ndk/NdkCameraDevice.cpp` | 38 |
| `ACameraDevice_createCaptureRequest` | 同上 | 59 |
| `ACameraDevice_createCaptureRequest_withPhysicalIds` | 同上 | 85 |
| `ACameraDevice_createCaptureSession` | 同上 | 261 |
| `ACameraDevice_createCaptureSessionWithSessionParameters` | 同上 | 276 |
| `ACameraCaptureSession_capture` | `frameworks/av/camera/ndk/NdkCameraCaptureSession.cpp` | 71 |
| `ACameraCaptureSession_setRepeatingRequest` | 同上 | 118 |
| `ACameraCaptureSession_stopRepeating` | 同上 | 149 |
| `AImageReader_new` | `frameworks/av/media/ndk/NdkImageReader.cpp` | 677 |
| `AImageReader_newWithUsage` | 同上 | 699 |
| `AImageReader_getWindow` | 同上 | 761 |
| `AImageReader_acquireLatestImage` | 同上 | 827 |
| `AImageReader_setImageListener` | 同上 | 857 |

## 7. 编码与录制

| 锚点 | 文件 | 行号 |
|---|---|---|
| `MediaRecorder.getSurface` | `frameworks/base/media/java/android/media/MediaRecorder.java` | 221 |
| `setOutputFile` | 同上 | 1205 / 1220 / 1259 |
| `prepare` | 同上 | 1308 |
| `MediaCodec.configure` | `frameworks/base/media/java/android/media/MediaCodec.java` | 2126 / 2156 |
| `MediaCodec.createInputSurface` | 同上 | 2308 |

## 8. AVB 车载以太网摄像头（本基线无内置实现，按方案设计写）

- 源码树内**不存在** `avbhal` / `avb_hal` / `AVBHAL` 标识（全树检索 0 命中），`hardware/interfaces/camera` 下也没有 AVB provider。
- 写作口径：**不得声称 AOSP/本基线已有 AVB Camera HAL**。改为「按标准 Camera HAL 契约实现 AVB provider」的方案设计文档，接口与行号引用上面已核实的 HIDL 2.4/2.6、3.2/3.7 与 AIDL 契约。
- AVB 侧只描述通用事实（IEEE 802.1 AVB/TSN、AVTP/IEEE 1722、AAF/MJPEG、Linux genavb/alsa 接口），并明确标注「厂商相关，需按芯片/协议栈手册核实」。
- 两条落地路径必须写清：
  1. **HAL 层**：实现 `ICameraProvider` + `ICameraDevice` + `ICameraDeviceSession`，把 AVB 帧填进 `StreamBuffer.buffer`（native_handle/gralloc）并回填 `CaptureResult` 元数据与 fence。
  2. **App 层**：私有 AIDL 服务或 JNI 直连 AVB 协议栈，拿帧后自行渲染/编码；与 Camera2 并存时的权限、SELinux、buffer 生命周期风险。
- 「不走 Camera2 用 CameraNDK 取流」：NDK 只改变调用语言，仍然走 CameraService 与 HAL；真正绕开是「私有服务/JNI 直连」。文档必须把这两件事区分开，避免误导。

## 9. 已核实的本基线事实

- device manifest **同时声明两条**（`device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml:2-18`）：
  - AIDL 格式 `android.hardware.camera.provider` v1，instance `internal/0`（行 2-9）；
  - HIDL 格式 `android.hardware.camera.provider` 2.6，instance `internal/1`（行 10-18）。
- 产品包只构建 HIDL 2.6 的 mediatek service/impl：`android.hardware.camera.provider@2.6-service-mediatek`、`android.hardware.camera.provider@2.6-impl-mediatek`（`device/mediatek/vendor/common/device-camera.mk:12-13`）；源码树也未找到 AIDL provider 的厂商实现。故**运行期实际走 HIDL 2.6**，但文档不能写成「manifest 未声明 AIDL」。
- MTK HAL 源码在 `vendor/mediatek/proprietary/hardware/mtkcam3/`，provider 实现在 `main/hal/entry/hidl/provider/2.6/`，session 在 `main/hal/entry/hidl/device/3.x/`。

## 10. 写作纪律

1. 引用任何行号前，自己跑一次 `ssh <服务器> "cd <源码树> && grep -n ..."` 核实；本文件没列到的锚点，不确定就写方法级描述并标注「行号未核实」。
2. 不允许把 AVB 方案写成「源码已有」；不允许把 CameraNDK 写成「绕过 Camera2 框架」。
3. 每篇专题至少 5 个知识点、1-2 张 Mermaid、10 道面试题；Demo 每篇至少 1 份可编译代码 + 编译命令 + 验证命令 + 排错表 + 属性开关。
4. 平台名统一「C 平台定制」，邮箱 `lzxDchaser@126.com`。

## 11. Camera2 / Camera3 / 客户端命名（本轮新增实测）

| 锚点 | 文件 | 行号 |
|---|---|---|
| `CameraService::connect`（API1） | `frameworks/av/services/camera/libcameraservice/CameraService.cpp` | 1589 |
| `CameraService::connectDevice`（API2） | 同上 | 1675 |
| `CameraService::connectHelper` | 同上 | 1756 |
| `CameraService::makeClient` | 同上 | 940 |
| `Camera2Client`（API1 客户端） | `.../api1/Camera2Client.cpp` | 48 |
| `CameraDeviceClient`（API2 客户端） | `.../api2/CameraDeviceClient.cpp` | 71 |
| `Camera2ClientBase` 模板基类 | `.../common/Camera2ClientBase.h` | 29-30 |
| `Camera2ClientBase::initializeImpl` | `.../common/Camera2ClientBase.cpp` | 97 |
| HIDL 分支 `HidlCamera3Device` | 同上 | 118 |
| AIDL 分支 `AidlCamera3Device` | 同上 | 123 |
| `Camera3Device` 类 | `.../device3/Camera3Device.h` | 75 |
| `Camera3Device::capture` | `.../device3/Camera3Device.cpp` | 755 |
| `Camera3Device::setStreamingRequest` | 同上 | 844 |
| `RequestThread::threadLoop` | 同上 | 3403 |
| `RequestThread::sendRequestsBatch` | 同上 | 3202 |
| `RequestThread::waitForNextRequestBatch` | 同上 | 4178 |
| `RequestThread::prepareHalRequests` | 同上 | 3551 |

## 12. 手机影像扩展锚点（本轮新增实测）

| 锚点 | 文件 | 行号 |
|---|---|---|
| `EXTENSION_BOKEH` | `frameworks/base/core/java/android/hardware/camera2/CameraExtensionCharacteristics.java` | 114 |
| `EXTENSION_HDR` | 同上 | 120 |
| `EXTENSION_NIGHT` | 同上 | 126 |
| `isExtensionSupported` | 同上 | 467 |
| `getExtensionSupportedSizes` | 同上 | 592 |
| `CameraManager.getCameraExtensionCharacteristics` | `.../camera2/CameraManager.java` | 630 |
| `CameraExtensionSession.capture` | `.../camera2/CameraExtensionSession.java` | 312 |
| `CameraExtensionSession.setRepeatingRequest` | 同上 | 366 |
| `CameraExtensionSession.close` | 同上 | 416 |
| `GLES20.glTexImage2D` | `frameworks/base/opengl/java/android/opengl/GLES20.java` | 1436 |
| `GLES20.glUniform1f` | 同上 | 1514 |
| `GLES30.glTexImage3D` | `frameworks/base/opengl/java/android/opengl/GLES30.java` | 368 |
| `GLES30.glTexSubImage3D` | 同上 | 398 |
| `GLES11Ext.GL_TEXTURE_EXTERNAL_OES` | `frameworks/base/opengl/java/android/opengl/GLES11Ext.java` | 128 |
| `SurfaceTexture.setDefaultBufferSize` | `frameworks/base/graphics/java/android/graphics/SurfaceTexture.java` | 241 |

> 人像虚化/多帧夜景的算法细节属于 OEM HAL，文档只写接口、数据流与落点，不猜测 ISP 内部实现。

## 13. HAL Buffer / 高级会话 / 安全（本轮新增实测）

| 锚点 | 文件 | 行号 |
|---|---|---|
| `Camera3BufferManager` | `frameworks/av/services/camera/libcameraservice/device3/Camera3BufferManager.cpp` | 32 |
| `registerStream` | 同上 | 38 |
| `getBufferForStream` | 同上 | 245 |
| `onBufferReleased` | 同上 | 342 |
| `HalStream` 结构 | `hardware/interfaces/camera/device/3.2/types.hal` | 337 |
| `HalStream.maxBuffers` | 同上 | 382 |
| `StreamBuffer.bufferId` | 同上 | 448 |
| `StreamBuffer.buffer` 空值规则 | 同上 | 441-446 |
| `BufferCache` | 同上 | 981 / 997 |
| `signalStreamFlush` | `hardware/interfaces/camera/device/3.5/ICameraDeviceSession.hal` | 105 |
| `SessionConfiguration` | `frameworks/base/core/java/android/hardware/camera2/params/SessionConfiguration.java` | 47 / 114 |
| `OutputConfiguration` | `.../params/OutputConfiguration.java` | 112 / 324 |
| `InputConfiguration` | `.../params/InputConfiguration.java` | 37 / 59 |
| `createReprocessableCaptureSession` | `.../camera2/CameraDevice.java` | 294 |
| `createReprocessCaptureRequest` | 同上 | 1289 |
| `MultiResolutionImageReader` | `frameworks/base/core/java/android/hardware/camera2/MultiResolutionImageReader.java` | 类存在，写作时补行号 |
| `CameraService` AppOps 检查 | `frameworks/av/services/camera/libcameraservice/CameraService.cpp` | 3472 / 3477 / 3514 / 3537 |
| `CAMERA_OPEN_CLOSE_LISTENER` 权限 | 同上 | 131 |
