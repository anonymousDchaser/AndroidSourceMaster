# Camera NDK 接入 · 源码陪读

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`camera/05_camera_ndk/CameraNDK原生接入.md`](../../05_camera_ndk/CameraNDK原生接入.md)
> **前置知识**：会写 C++ 与 JNI；知道 `ANativeWindow`、`AImage`、`AImageReader` 的基本用法；读过「打开相机陪读」。
> **预计时长**：2 小时（Stage 1 约 25 分钟，Stage 2-3 各 35 分钟，Stage 4 约 25 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测。

**关键行号速查表**：

| 环节 | 位置 | 核实行号 |
|---|---|---|
| 相机列表 | `frameworks/av/camera/ndk/NdkCameraManager.cpp` | 50 |
| 可用性回调 | 同上 | 70 |
| 静态能力 | 同上 | 162 |
| 打开相机 | 同上 | 181 |
| NDK 内部能力查询 | `frameworks/av/camera/ndk/impl/ACameraManager.cpp` | 686 |
| 内部服务调用 | 同上 | 697 |
| NDK 内部打开 | 同上 | 720 |
| 内部 connectDevice | 同上 | 747 |
| 创建请求 | `frameworks/av/camera/ndk/NdkCameraDevice.cpp` | 59 |
| 带物理 ID 请求 | 同上 | 85 |
| 创建会话 | 同上 | 261 |
| 会话单次捕获 | `frameworks/av/camera/ndk/NdkCameraCaptureSession.cpp` | 71 |
| 重复请求 | 同上 | 118 |
| 停止重复 | 同上 | 149 |
| 创建 ImageReader | `frameworks/av/media/ndk/NdkImageReader.cpp` | 677 |
| 带 usage 创建 | 同上 | 699 |
| 拿到 ANativeWindow | 同上 | 761 |
| 取最新帧 | 同上 | 827 |
| 图像回调 | 同上 | 857 |

```mermaid
graph LR
    APP["Native App"]
    NDK["ACameraManager 与 AImageReader"]
    IMPL["ACameraManager 内部实现"]
    SVC["ICameraService"]
    HAL["CameraHAL"]
    APP --> NDK --> IMPL --> SVC --> HAL
    HAL -->|buffer| IMPL -->|AImage| APP
```

**看图要点**：NDK 只是把 Java 对象换成 C 结构，`ICameraService` 之后的链路与 Camera2 完全相同；不要指望 NDK 能绕过相机服务。

---

## Stage 1：NDK 管理器与 Java 管理器是同一套服务

**打开**：`frameworks/av/camera/ndk/NdkCameraManager.cpp` 行 **50-200**；`frameworks/av/camera/ndk/impl/ACameraManager.cpp` 行 **44-180**、行 **686-760**。

**先看什么（带着问题）**：`ACameraManager_openCamera` 最终调用了哪个 Binder 接口？为什么 NDK 也要注册 `ICameraServiceListener`？`getCameraCharacteristics` 在 NDK 里是同步还是异步？

**答案要点（读完核对）**：

1. `ACameraManager_getCameraIdList`（行 50）与 `ACameraManager_registerAvailabilityCallback`（行 70）是 NDK 的 C 入口；它们转调 `CameraManagerGlobal`。
2. `CameraManagerGlobal::getInstance`（`ACameraManager.cpp:44`）与 `getCameraService`（行 74）说明 NDK 也通过 `ICameraService` 与 `cameraserver` 通信。
3. `ACameraManager::getCameraCharacteristics`（行 686）通过 `cs->getCameraCharacteristics`（行 697）同步拿 metadata。
4. `ACameraManager::openCamera`（行 720）先查能力，再 `cs->connectDevice`（行 747）打开设备。
5. 所以「CameraNDK 绕过 Camera2」是误解：NDK 只替换了调用语言与对象模型，**框架、服务、HAL 一条没少**。

**自测问题**：
- NDK 与 Java Camera2 在 Binder 调用上有什么本质区别？
- 为什么 NDK 也需要 availability callback？

---

## Stage 2：设备、请求与会话

**打开**：`frameworks/av/camera/ndk/NdkCameraDevice.cpp` 行 **38-300**；`frameworks/av/camera/ndk/NdkCameraCaptureSession.cpp` 行 **71-160**。

**先看什么（带着问题）**：`ACameraDevice_createCaptureRequest` 的模板参数与 Java 的 `TEMPLATE_*` 是否一致？`ACameraDevice_createCaptureSession` 的 output 参数是什么类型？`setRepeatingRequest` 的回调如何绑定？

**答案要点（读完核对）**：

1. `ACameraDevice_createCaptureRequest`（行 59）接收 `ACameraDevice_request_template`，取值与 Java 的 `TEMPLATE_PREVIEW/STILL_CAPTURE/RECORD` 对应。
2. `ACameraDevice_createCaptureRequest_withPhysicalIds`（行 85）用于逻辑多摄，可指定物理相机 ID。
3. `ACameraDevice_createCaptureSession`（行 261）接收 `ACameraWindowType**` 输出列表；每个窗口由 `AImageReader_getWindow` 或 `ANativeWindow_fromSurface` 得到。
4. `ACameraCaptureSession_capture`（行 71）与 `setRepeatingRequest`（行 118）把请求下发；`stopRepeating`（行 149）停止重复。
5. 回调通过 `ACameraCaptureSession_captureCallbacks` 注册；回调线程由 NDK 内部管理，不是调用线程。

**自测问题**：
- NDK 的 `ACameraCaptureSession` 与 Java 的 `CameraCaptureSession` 是否一一对应？
- 为什么 `createCaptureSession` 要传窗口数组而不是 `Surface` 对象？

---

## Stage 3：AImageReader 取帧

**打开**：`frameworks/av/media/ndk/NdkImageReader.cpp` 行 **677-900**。

**先看什么（带着问题）**：`AImageReader_new` 与 `newWithUsage` 的区别是什么？`AImageReader_getWindow` 拿到的窗口给谁用？`acquireLatestImage` 与 `acquireNextImage` 的取舍是什么？

**答案要点（读完核对）**：

1. `AImageReader_new`（行 677）是简化入口，内部转调 `AImageReader_newWithUsage`（行 699）；后者可指定 `AHardwareBuffer_UsageFlags`，用于 GPU/编码器零拷贝。
2. `AImageReader_getWindow`（行 761）返回 `ANativeWindow*`，把它传给 `ACameraDevice_createCaptureSession` 作为输出。
3. `AImageReader_acquireLatestImage`（行 827）丢弃旧帧只取最新，适合预览/低延迟；`acquireNextImage` 按序取，适合逐帧处理。
4. `AImageReader_setImageListener`（行 857）注册回调；回调里拿到的 `AImage*` 必须 `AImage_delete`，否则 buffer 不回收。
5. `AImage` 的 plane 数据可能是 YUV_420_888、PRIVATE 或 JPEG；格式在创建 reader 时指定，不能临时改。

**自测问题**：
- 为什么 `acquireLatestImage` 会丢帧？什么场景应该用 `acquireNextImage`？
- `AImage_delete` 之前把 buffer 交给编码器，会发生什么？

---

## Stage 4：JNI 集成与线程/生命周期

**打开**：`frameworks/av/camera/ndk/impl/ACameraDevice.cpp` 行 **150-340**（错误码映射）；`frameworks/av/camera/ndk/impl/ACameraManager.cpp` 行 **300-340**（服务状态）。

**先看什么（带着问题）**：NDK 错误码如何映射到 Java 异常？`ACameraDevice_close` 之后回调还会来吗？JNI 全局引用应该在哪释放？

**答案要点（读完核对）**：

1. `ACameraDevice.cpp` 行 160、258、319-329 把 `ICameraService` 的错误码映射为 `ACAMERA_ERROR_*`；App 侧要按这些码分支。
2. `ACameraDevice_close`（`NdkCameraDevice.cpp:38`）释放设备；关闭后不应再使用 session/request 指针。
3. JNI 侧通常把 `ACameraManager`、`ACameraDevice`、`ACameraCaptureSession`、`AImageReader` 的生命周期绑定到 Java 对象的 native 句柄；在 `finalize`/`close` 中释放。
4. 回调线程不是 Java 线程；如果要回调 Java，需要 `AttachCurrentThread` 并遵守 JNI 线程规则。
5. 权限与 Camera2 相同：`CAMERA` 权限、后台限制、相机占用仲裁都在服务端。

**自测问题**：
- 为什么 NDK 回调里不能直接调用 Java 的 `Camera2` 对象？
- `ACameraDevice_close` 与 `ACameraCaptureSession_close` 的调用顺序应该是什么？

### NDK 与 Java Camera2 对照

| 维度 | Camera2 Java | Camera NDK |
|---|---|---|
| 调用语言 | Java/Kotlin | C/C++ |
| 服务链路 | `ICameraService` | 同样 `ICameraService` |
| 对象模型 | `CameraDevice`/`CameraCaptureSession` | `ACameraDevice`/`ACameraCaptureSession` |
| 帧输出 | `Surface`/`ImageReader` | `ANativeWindow`/`AImageReader` |
| 回调线程 | Handler/Executor | NDK 内部线程 |
| 典型收益 | 开发快、生态全 | 减少 JNI 与 Java 对象、便于 native 算法 |
| 典型代价 | 跨 JNI 有开销 | 手动管理生命周期、错误码 |

### JNI 集成的四个坑

1. **线程附着**：NDK 回调线程不是 JVM 线程，回调 Java 前必须 `AttachCurrentThread`，并在退出时 `DetachCurrentThread`。
2. **全局引用**：把 Java 对象存进 native 结构时用 `NewGlobalRef`，释放时 `DeleteGlobalRef`，否则 GC 无法回收。
3. **异常检查**：JNI 调用后要 `ExceptionCheck`，否则异常会延迟到下一次 JNI 调用才爆。
4. **关闭顺序**：先停重复请求，再关 session，再关 device，最后关 ImageReader；反序会触发 use-after-free。

**卡点清单**：

- NDK 不是「绕过 Camera2」；它仍走 `ICameraService`、`cameraserver`、Camera HAL，只是 C 接口。
- `ACameraManager_openCamera` 在 `NdkCameraManager.cpp` 只是薄封装，真正实现在 `impl/ACameraManager.cpp:720`。
- `AImageReader_new` 内部转调 `newWithUsage`；看 usage 相关行为要读后者。
- `AImage_delete` 是 buffer 回收的关键，漏掉会卡住后续帧。

**通关标准**：

- 能画出「ACameraManager → ICameraService → CameraService → HAL → AImageReader」链路。
- 能说清 NDK 与 Java Camera2 的相同点与差异点。
- 能回答 Stage 1-4 的自测问题。

**回到专题**：看 [`camera/05_camera_ndk/CameraNDK原生接入.md`](../../05_camera_ndk/CameraNDK原生接入.md) 的「2. 核心代码剖析」与「2.5 与 Camera2 的边界」；再看 [`camera/06_avb_hal/车载AVB摄像头接入.md`](../../06_avb_hal/车载AVB摄像头接入.md) 区分「NDK 取流」与「真绕过框架」。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
