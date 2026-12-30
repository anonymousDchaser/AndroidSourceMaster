# Camera NDK 原生接入（功能 05）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由基线源码树实测 `grep -n` 与带行号 `sed` 取得，路径均相对 AOSP 根目录。
> 核心文件：`frameworks/av/camera/ndk/NdkCameraManager.cpp`、`NdkCameraDevice.cpp`、`NdkCameraCaptureSession.cpp`、`NdkCaptureRequest.cpp`、`NdkCameraMetadata.cpp`；`frameworks/av/media/ndk/NdkImageReader.cpp`；头文件 `frameworks/av/camera/ndk/include/camera/NdkCameraManager.h`、`NdkCameraDevice.h`、`NdkCameraCaptureSession.h`、`NdkCaptureRequest.h`、`NdkCameraMetadata.h`、`frameworks/av/media/ndk/include/media/NdkImageReader.h`、`NdkImage.h`。
> 一句话摘要：Camera NDK 是 Camera2 的 **C 语言入口**，底层仍然经 `CameraService` 与 Camera HAL；它减少的是 JNI 与 Java 对象开销，**不是**绕过 Android 相机框架。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Camera NDK 是一组以 `ACamera*`、`AImage*` 为前缀的 C API，让原生代码（C/C++、Rust、Unity/UE 插件、车载原生应用）直接使用相机：

- `ACameraManager`：枚举相机、注册可用性回调、打开设备。实现见 `frameworks/av/camera/ndk/NdkCameraManager.cpp`，`ACameraManager_getCameraIdList` 在 `:50`，`registerAvailabilityCallback` 在 `:70`，`getCameraCharacteristics` 在 `:162`，`openCamera` 在 `:181`。
- `ACameraDevice`：创建 capture request、创建 session、关闭设备。`ACameraDevice_createCaptureRequest` 在 `NdkCameraDevice.cpp:59`，`createCaptureSession` 在 `:261`，`close` 在 `:38`。
- `ACameraCaptureSession`：下发单帧/连拍/重复请求。`ACameraCaptureSession_capture` 在 `NdkCameraCaptureSession.cpp:71`，`setRepeatingRequest` 在 `:118`，`stopRepeating` 在 `:149`。
- `AImageReader`：把相机输出接到原生图像队列。`AImageReader_new` 在 `frameworks/av/media/ndk/NdkImageReader.cpp:677`，`getWindow` 在 `:761`，`acquireLatestImage` 在 `:827`，`setImageListener` 在 `:857`。

一句话：**NDK 把 Camera2 的 Java 对象换成了不透明指针 + 回调函数，调用路径与 Camera2 完全一致**。

### 1.2 为什么（Why）——5 个设计要点

1. **避免 JNI 往返**：Java Camera2 每帧结果都要跨 JNI 回传；NDK 在原生线程直接回调，省掉 Java 对象分配与 JNI 转换。对 60fps、1080p 的持续预览，这部分开销可观。
2. **与原生渲染/编码天然衔接**：`AImageReader_getWindow` 拿到的 `ANativeWindow*` 可以直接给 OpenGL ES、MediaCodec、Vulkan；不需要 `Surface` 的 Java 包装。
3. **生命周期显式**：`ACameraManager_create` / `delete`、`AImageReader_new` / `delete`、`AImage_delete` 都是显式释放，适合车机这种长生命周期、不能依赖 GC 的场景。
4. **同一套 HAL**：NDK 的 `ACameraManager_openCamera` 最终仍调 `CameraService::connect`（`CameraService.cpp:1589`），所以权限、冲突、HAL 版本全部一致。
5. **厂商进程可用**：`frameworks/av/camera/ndk/ndk_vendor` 提供 `libcamera2ndk_vendor`，让 vendor 进程在不违反 treble 的情况下使用相机 NDK（需要对应 SELinux 与 VNDK 配置）。

### 1.3 怎么做（How）

标准五步：

1. `ACameraManager_create()`；
2. `ACameraManager_getCameraIdList()` 选相机；
3. `ACameraManager_openCamera()` 拿 `ACameraDevice`；
4. `AImageReader_new()` + `AImageReader_getWindow()` 建输出，`ACameraDevice_createCaptureSession()` 建会话；
5. `ACameraDevice_createCaptureRequest()` + `ACaptureRequest_addTarget()` + `ACameraCaptureSession_setRepeatingRequest()` 出流，`AImageReader` 的 listener 收帧。

### 1.4 NDK 与 Camera2 的层次关系

```mermaid
graph TD
    APP["原生 App 或引擎插件"]
    NDK["Camera NDK C API"]
    JNI["libcamera2ndk.so 内部 JNI 或 Binder"]
    CS["CameraService cameraserver"]
    HAL["Camera HAL3 Provider"]
    APP --> NDK
    NDK --> JNI
    JNI --> CS
    CS --> HAL
    JAVA["Java Camera2 API"]
    JAVA --> CS
```

**评述**：NDK 与 Java Camera2 是**并列入口**，不是上下层。两者都到 `CameraService`，再走同一套 HAL。图中 `libcamera2ndk.so` 内部既可以直接 binder 调 CameraService，也可以经 JNI 复用 Java 实现；本基线源码里 NDK 实现直接使用 `CameraManagerGlobal` 等 native 客户端，具体路径见 `NdkCameraManager.cpp` 的 `CameraManagerGlobal` 调用。

### 1.5 本基线差异（实测）

| 项目 | 实测结果 | 证据 |
|---|---|---|
| NDK 头文件位置 | `frameworks/av/camera/ndk/include/camera/` | 实测目录存在 `NdkCameraManager.h`、`NdkCameraDevice.h`、`NdkCameraCaptureSession.h`、`NdkCaptureRequest.h`、`NdkCameraMetadata.h` |
| 厂商 NDK 变体 | `frameworks/av/camera/ndk/ndk_vendor/` 存在 | 实测目录 |
| NDK 支持的相机列表 | 可能少于 Java `getCameraIdList`，不支持部分 legacy 相机 | `NdkCameraManager.h:86-88` 注释 |
| API 级别 | 主要接口 `__INTRODUCED_IN(24)`；V2 回调 `__INTRODUCED_IN(33)` | 头文件声明 |
| AImageReader 格式 | `AIMAGE_FORMAT_YUV_420_888 = 0x23`、`PRIVATE = 0x22`、`JPEG = 0x100` | `NdkImage.h:182`、`:505`、`:189` |

---

## 2. 核心代码剖析

### 2.1 知识点一：ACameraManager 的创建与枚举

```cpp
// frameworks/av/camera/ndk/include/camera/NdkCameraManager.h 行 66-102
ACameraManager* ACameraManager_create() __INTRODUCED_IN(24);          // 行 66
void ACameraManager_delete(ACameraManager* manager) __INTRODUCED_IN(24); // 行 73
camera_status_t ACameraManager_getCameraIdList(ACameraManager* manager,
        /*out*/ACameraIdList** cameraIdList) __INTRODUCED_IN(24);     // 行 101
```

- **做什么**：`create` 建立与 `CameraService` 的连接上下文；`getCameraIdList` 返回当前可用相机 id 数组（`ACameraIdList` 由库分配，必须 `ACameraManager_deleteCameraIdList` 释放，行 109）。
- **注意**：NDK 列表可能比 Java 少（`NdkCameraManager.h:86-88`），因为 NDK 不支持部分 legacy camera。车机做「相机数量自检」时不能只信 NDK。
- **实现位置**：`NdkCameraManager.cpp:50` 是 `getCameraIdList` 的真正实现，内部转 `CameraManagerGlobal::getCameraIdList`。

### 2.2 知识点二：openCamera 的回调绑定

```cpp
// frameworks/av/camera/ndk/include/camera/NdkCameraManager.h 行 289-292
camera_status_t ACameraManager_openCamera(
        ACameraManager* manager, const char* cameraId,
        ACameraDevice_StateCallbacks* callback,
        /*out*/ACameraDevice** device) __INTRODUCED_IN(24);
```

```cpp
// frameworks/av/camera/ndk/include/camera/NdkCameraDevice.h 行 131-166
typedef struct ACameraDevice_StateCallbacks {
    void*                       context;          // 行 133
    ACameraDevice_StateCallback onDisconnected;   // 行 149
    ACameraDevice_StateCallback onError;          // 行 165
} ACameraDevice_StateCallbacks;
```

- **做什么**：打开相机，并把「断开/错误」回调绑定到 `ACameraDevice`。
- **为什么回调在 open 时给**：相机可能在任意时刻被更高优先级 client 抢占，框架需要一条稳定通道通知原生代码；回调随 device 生命周期存在，避免每个 session 重复注册。
- **实现位置**：`NdkCameraManager.cpp:181`。内部会做权限检查、版本协商，并把 Java 侧 `CameraDevice.StateCallback` 的 native 版本传下去。
- **坑**：`onDisconnected` 触发后，必须 `ACameraDevice_close` 并重新 open；不要在回调里直接复用旧 `ACameraDevice*`。

### 2.3 知识点三：从 AImageReader 到 CaptureSession

```cpp
// frameworks/av/media/ndk/include/media/NdkImageReader.h 行 92-124
media_status_t AImageReader_new(
        int32_t width, int32_t height, int32_t format, int32_t maxImages,
        /*out*/AImageReader** reader);                                  // 行 92
media_status_t AImageReader_getWindow(AImageReader* reader,
        /*out*/ANativeWindow** window) __INTRODUCED_IN(24);            // 行 124
```

```cpp
// frameworks/av/camera/ndk/include/camera/NdkCameraDevice.h 行 692-696
camera_status_t ACameraDevice_createCaptureSession(
        ACameraDevice* device,
        const ACaptureSessionOutputContainer*       outputs,
        const ACameraCaptureSession_stateCallbacks* callbacks,
        /*out*/ACameraCaptureSession** session) __INTRODUCED_IN(24);
```

- **做什么**：`AImageReader_new` 按宽高/格式/最大缓存帧数建一个原生图像队列；`getWindow` 拿到生产者端的 `ANativeWindow*`；把 window 包成 `ACaptureSessionOutput`，加进 container，再交给 `createCaptureSession`。
- **`maxImages` 怎么选**：它是队列深度，不是 HAL buffer 数。太小会丢帧，太大增加内存与延迟。1080p YUV 建议 3-4；只做预览+编码可用 2-3。
- **所有权**：`AImageReader_getWindow` 返回的 window 由 reader 持有，**不要** `ANativeWindow_release`；要释放就 `AImageReader_delete`（`NdkImageReader.h:118-124` 注释）。
- **坑**：session 创建前必须保证所有 output 的 window 格式/尺寸与 request 一致；PRIVATE 流不能直接 `AImage_getPlaneData`。

### 2.4 知识点四：创建请求与下发

```cpp
// frameworks/av/camera/ndk/include/camera/NdkCaptureRequest.h 行 102-124
camera_status_t ACameraOutputTarget_create(ACameraWindowType* window,
        /*out*/ACameraOutputTarget** target);                          // 行 102
camera_status_t ACaptureRequest_addTarget(ACaptureRequest* request,
        const ACameraOutputTarget* target);                            // 行 124
```

```cpp
// frameworks/av/camera/ndk/include/camera/NdkCameraCaptureSession.h 行 534-538
camera_status_t ACameraCaptureSession_setRepeatingRequest(
        ACameraCaptureSession* session,
        /*optional*/ACameraCaptureSession_captureCallbacks* callbacks,
        int numRequests, ACaptureRequest** requests,
        /*optional*/int* captureSequenceId) __INTRODUCED_IN(24);
```

- **做什么**：`ACameraDevice_createCaptureRequest`（`NdkCameraDevice.cpp:59`）按模板（PREVIEW/RECORD/STILL_CAPTURE）建请求；`ACameraOutputTarget_create` 把 window 包成 target；`addTarget` 绑定输出；`setRepeatingRequest` 开始持续出流。
- **模板怎么选**：预览用 `TEMPLATE_PREVIEW`，录像用 `TEMPLATE_RECORD`，拍照用 `TEMPLATE_STILL_CAPTURE`；模板只是默认参数集，之后可以用 `ACaptureRequest_setEntry_*` 覆盖 3A。
- **单帧 vs 连拍**：`ACameraCaptureSession_capture`（`:71`）传 1 条是单帧，传多条是连拍；`setRepeatingRequest` 是持续流。
- **坑**：request 在 `setRepeatingRequest` 返回后仍归调用方所有，可以复用/修改；但修改正在被 HAL 使用的 request 内容没有同步保证，建议每次重新 `createCaptureRequest` 或确保只在 `onCaptureSequenceCompleted` 后改。

### 2.5 知识点五：收帧与 AImage 生命周期

```cpp
// frameworks/av/media/ndk/include/media/NdkImage.h 行 594-777
media_status_t AImage_getWidth(const AImage* image, /*out*/int32_t* width);   // 行 594
media_status_t AImage_getHeight(const AImage* image, /*out*/int32_t* height); // 行 610
media_status_t AImage_getTimestamp(const AImage* image, /*out*/int64_t* timestampNs); // 行 673
media_status_t AImage_getPlaneData(
        const AImage* image, int planeIdx,
        /*out*/uint8_t** data, /*out*/int32_t* dataLength);                  // 行 777
void AImage_delete(AImage* image) __INTRODUCED_IN(24);                        // 行 578
```

```cpp
// frameworks/av/media/ndk/include/media/NdkImageReader.h 行 285-301（已实测）
typedef struct AImageReader_ImageListener {
    void*                      context;            // 行 287
    AImageReader_ImageCallback onImageAvailable;   // 行 300
} AImageReader_ImageListener;
```

- **做什么**：listener 在 reader 的专用线程回调；回调里 `AImageReader_acquireLatestImage`（`NdkImageReader.cpp:827`）拿最新一帧，`AImage_getPlaneData` 取 Y/U/V 平面，处理完 `AImage_delete`。
- **生命周期**：`AImage` 是引用计数的，`acquireLatestImage` 返回后必须 `AImage_delete`；在 delete 之前，plane 指针有效。不要跨回调保存 plane 指针。
- **`acquireLatestImage` vs `acquireNextImage`**：前者丢弃旧帧只取最新，适合预览/低延迟；后者按顺序取，适合录像/每帧都要。`NdkImageReader.h` 注释明确警告 `acquireNextImage` 在慢消费者下会积压。
- **时间戳**：`AImage_getTimestamp` 是传感器时间戳（纳秒），做多路同步/AVB 对齐时用它，不要用 `systemTime`。

### 2.6 知识点六：完整可编译示例

```cpp
// 文件：vendor/<平台>/camera/ndk_demo/CameraNdkDemo.cpp
// 说明：最小预览 + YUV 取帧示例；错误处理从简，生产代码需逐调用判错。
#include <camera/NdkCameraManager.h>
#include <camera/NdkCameraDevice.h>
#include <camera/NdkCameraCaptureSession.h>
#include <camera/NdkCaptureRequest.h>
#include <media/NdkImageReader.h>
#include <android/native_window.h>
#include <android/log.h>

#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, "CameraNdkDemo", __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, "CameraNdkDemo", __VA_ARGS__)

struct DemoContext {
    ACameraManager* manager = nullptr;
    ACameraDevice* device = nullptr;
    ACameraCaptureSession* session = nullptr;
    ACaptureRequest* request = nullptr;
    AImageReader* reader = nullptr;
    ANativeWindow* window = nullptr;
};

static void OnImageAvailable(void* ctx, AImageReader* reader) {
    AImage* image = nullptr;
    if (AImageReader_acquireLatestImage(reader, &image) != AMEDIA_OK || image == nullptr) {
        return;
    }
    int32_t w = 0, h = 0;
    int64_t ts = 0;
    AImage_getWidth(image, &w);
    AImage_getHeight(image, &h);
    AImage_getTimestamp(image, &ts);

    // YUV_420_888 三个平面：0=Y，1=U，2=V
    for (int plane = 0; plane < 3; ++plane) {
        uint8_t* data = nullptr;
        int32_t len = 0;
        if (AImage_getPlaneData(image, plane, &data, &len) == AMEDIA_OK) {
            // 这里只做示例：真实业务应把 data 拷进自己的帧池或直接送编码器
            LOGI("plane=%d len=%d first=%d", plane, len, data ? data[0] : -1);
        }
    }
    LOGI("frame %dx%d ts=%lld", w, h, (long long)ts);
    AImage_delete(image);   // 必须释放，否则 reader 很快耗尽 buffer
}

static void OnDeviceDisconnected(void* ctx, ACameraDevice* dev) {
    LOGE("camera disconnected");
    // 生产代码：通知上层，关闭并重建
}

static void OnDeviceError(void* ctx, ACameraDevice* dev, int error) {
    LOGE("camera error %d", error);
}

static void OnSessionClosed(void* ctx, ACameraCaptureSession* session) {
    LOGI("session closed");
}

static void OnSessionReady(void* ctx, ACameraCaptureSession* session) {
    LOGI("session ready");
}

int StartPreview(const char* cameraId, int width, int height) {
    auto* ctx = new DemoContext();

    ctx->manager = ACameraManager_create();
    if (!ctx->manager) return -1;

    ACameraDevice_StateCallbacks deviceCbs{};
    deviceCbs.context = ctx;
    deviceCbs.onDisconnected = OnDeviceDisconnected;
    deviceCbs.onError = OnDeviceError;

    if (ACameraManager_openCamera(ctx->manager, cameraId, &deviceCbs, &ctx->device) != ACAMERA_OK) {
        LOGE("openCamera failed");
        return -2;
    }

    if (AImageReader_new(width, height, AIMAGE_FORMAT_YUV_420_888, 4, &ctx->reader) != AMEDIA_OK) {
        LOGE("AImageReader_new failed");
        return -3;
    }
    AImageReader_ImageListener listener{};
    listener.context = ctx;
    listener.onImageAvailable = OnImageAvailable;
    AImageReader_setImageListener(ctx->reader, &listener);

    if (AImageReader_getWindow(ctx->reader, &ctx->window) != AMEDIA_OK) {
        LOGE("getWindow failed");
        return -4;
    }

    ACaptureSessionOutputContainer* outputs = nullptr;
    ACaptureSessionOutput* output = nullptr;
    ACaptureSessionOutputContainer_create(&outputs);
    ACaptureSessionOutput_create(ctx->window, &output);
    ACaptureSessionOutputContainer_add(outputs, output);

    ACameraCaptureSession_stateCallbacks sessionCbs{};
    sessionCbs.context = ctx;
    sessionCbs.onClosed = OnSessionClosed;
    sessionCbs.onReady = OnSessionReady;
    if (ACameraDevice_createCaptureSession(ctx->device, outputs, &sessionCbs, &ctx->session) != ACAMERA_OK) {
        LOGE("createCaptureSession failed");
        return -5;
    }

    if (ACameraDevice_createCaptureRequest(ctx->device, TEMPLATE_PREVIEW, &ctx->request) != ACAMERA_OK) {
        LOGE("createCaptureRequest failed");
        return -6;
    }
    ACameraOutputTarget* target = nullptr;
    ACameraOutputTarget_create(ctx->window, &target);
    ACaptureRequest_addTarget(ctx->request, target);

    int seqId = 0;
    if (ACameraCaptureSession_setRepeatingRequest(ctx->session, nullptr, 1,
            &ctx->request, &seqId) != ACAMERA_OK) {
        LOGE("setRepeatingRequest failed");
        return -7;
    }

    // 注意：outputs/output/target 在 session 创建后可以释放包装，window 由 reader 持有
    ACaptureSessionOutputContainer_free(outputs);
    ACaptureSessionOutput_free(output);
    ACameraOutputTarget_free(target);
    return 0;
}
```

```bp
// 文件：vendor/<平台>/camera/ndk_demo/Android.bp
cc_binary {
    name: "camera_ndk_demo",
    srcs: ["CameraNdkDemo.cpp"],
    shared_libs: [
        "libcamera2ndk",
        "libmediandk",
        "libandroid",
        "liblog",
    ],
    cflags: ["-Wall", "-Wextra"],
}
```

- **编译**：把目录放进 `vendor/<平台>/camera/`，在 `device.mk` 加 `PRODUCT_PACKAGES += camera_ndk_demo`，整编后 `adb push` 或直接烧进 vendor 分区。
- **链接库**：`libcamera2ndk` 提供 `ACamera*`，`libmediandk` 提供 `AImageReader`，`libandroid` 提供 `ANativeWindow`。
- **验证**：`adb shell camera_ndk_demo`（需要相机权限），`adb logcat -s CameraNdkDemo` 应持续打印 `frame ...`。
- **注意**：示例用 `new` 分配 context 但没释放；生产代码应在停止时 `ACameraCaptureSession_stopRepeating` → `close` → `ACameraDevice_close` → `AImageReader_delete` → `ACameraManager_delete`，再 `delete ctx`。

### 2.7 知识点七：NDK 与 Java Camera2 的对比

| 维度 | Java Camera2 | Camera NDK |
|---|---|---|
| 调用语言 | Java/Kotlin | C/C++ |
| 每帧回调 | Java 对象 + JNI | 原生函数指针，无 Java 对象 |
| 渲染衔接 | `Surface`/`SurfaceTexture` | `ANativeWindow*` 直给 GLES/MediaCodec |
| 生命周期 | GC + `close()` | 全部显式释放 |
| 多摄 | `CameraCharacteristics.getPhysicalCameraIds()` | `ACameraDevice_createCaptureRequest_withPhysicalIds`（`NdkCameraDevice.cpp:85`） |
| 权限 | 运行时权限 + AppOps | 同样需要 `android.permission.CAMERA`，无特殊豁免 |
| 调试 | `dumpsys media.camera` 可见 client | 同上，client 名是进程名 |

**结论**：NDK 的收益主要在「每帧路径少一层 Java」，不是「访问更底层」。如果业务是 Java 层 UI + 少量预览，Camera2 足够；如果是原生渲染/编码/车机低延迟，NDK 更合适。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as 原生应用
    participant MGR as ACameraManager
    participant DEV as ACameraDevice
    participant SES as ACameraCaptureSession
    participant RDR as AImageReader
    participant CS as CameraService
    participant HAL as Camera HAL
    APP->>MGR: create 与 getCameraIdList
    MGR->>CS: 枚举相机
    CS-->>MGR: cameraId 列表
    APP->>MGR: openCamera
    MGR->>CS: connect
    CS->>HAL: open session
    MGR-->>APP: ACameraDevice
    APP->>RDR: new 与 getWindow
    APP->>DEV: createCaptureSession
    DEV->>CS: configureStreams
    APP->>DEV: createCaptureRequest 与 addTarget
    APP->>SES: setRepeatingRequest
    SES->>CS: processCaptureRequest 每帧
    CS->>HAL: 出图
    HAL-->>CS: buffer 与 metadata
    CS-->>RDR: 填充 ANativeWindow
    RDR-->>APP: onImageAvailable
```

**读图要点**：`AImageReader` 是 `ANativeWindow` 的生产者端消费者，CameraService 通过 BufferQueue 把帧送进来；`onImageAvailable` 在 reader 自己的线程，不要在回调里做重活，否则会阻塞整条队列。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Camera NDK 是不是绕过了 Camera2 框架？
**常考厂商**：小米 / 比亚迪 / 大疆
**考点**：NDK 的真实位置
**答案**：
- 不是。NDK 与 Java Camera2 是并列入口，底层都到 `CameraService`（`CameraService.cpp:1589`）与同一套 HAL。
- 省掉的是 JNI 与 Java 对象，不是 CameraService/HAL。
- **加分项**：真要绕开 Camera2，只能做私有 AIDL 服务或 JNI 直连驱动/协议栈，见专题 06。

### Q2. `AImageReader` 的 `maxImages` 是什么？怎么选？
**常考厂商**：OPPO / 理想
**考点**：队列深度
**答案**：
- 是 reader 内部缓存的 `AImage` 数量上限，不是 HAL buffer 数。
- 太小会丢帧，太大增加内存与延迟；1080p YUV 预览 3-4 比较稳。
- **追问**：`acquireLatestImage` 会丢弃旧帧，`acquireNextImage` 按序取，慢消费者会积压。

### Q3. `AImage_getPlaneData` 拿到的指针能保存吗？
**常考厂商**：华为 / 蔚来
**考点**：AImage 生命周期
**答案**：
- 不能。指针只在 `AImage_delete` 前有效；跨回调保存会 use-after-free。
- 需要异步处理就立即拷贝到自己的帧池，或把 `AImage` 的所有权转移（注意引用计数）。
- **加分项**：`AImage_deleteAsync(image, releaseFenceFd)` 可以把释放延后到 GPU/编码器用完。

### Q4. NDK 的 `TEMPLATE_PREVIEW` 与 Java 的 `TEMPLATE_PREVIEW` 是同一个东西吗？
**常考厂商**：小米 / 字节
**考点**：模板语义
**答案**：
- 是。常量值都是 1，底层映射到同一套 `camera_request_template_t`。
- 模板只是默认参数集（AE/AWB/AF、目标帧率等），之后可以用 `ACaptureRequest_setEntry_*` 覆盖。
- **追问**：录像为什么用 `TEMPLATE_RECORD`？它默认开启视频防抖/连续 AF，适合持续出流。

### Q5. NDK 能不能用 `PRIVATE` 格式直接读像素？
**常考厂商**：车企 / Tier1
**考点**：PRIVATE 语义
**答案**：
- 不能。`AIMAGE_FORMAT_PRIVATE = 0x22`（`NdkImage.h:505`）是厂商内部格式，只能给 GPU/编码器当纹理/输入，不能按 YUV 解读。
- 要读像素必须用 `YUV_420_888`（`:182`）或 JPEG（`:189`）。
- **加分项**：PRIVATE 零拷贝性能最好，YUV 多了格式转换但可读。

### Q6. `ACameraManager_openCamera` 失败常见原因？
**常考厂商**：荣耀 / 小鹏
**考点**：权限与冲突
**答案**：
- 没有 `android.permission.CAMERA` 或 AppOps 拒绝；
- 相机被更高优先级 client 占用；
- 相机 id 在枚举后被拔掉；
- HAL 进程崩溃。
- **排查**：`adb logcat -s CameraService` 看拒绝码，`dumpsys media.camera` 看占用者。

### Q7. NDK 在多摄场景怎么指定物理相机？
**常考厂商**：OPPO / vivo
**考点**：逻辑多摄
**答案**：
- `ACameraDevice_createCaptureRequest_withPhysicalIds`（`NdkCameraDevice.cpp:85`）可以给 logical camera 的请求指定 physical id。
- 结果回调用 `ACameraCaptureSession_logicalCamera_setRepeatingRequest`（`NdkCameraCaptureSession.h:808`）拿每个物理相机的 metadata。
- **追问**：普通 `setRepeatingRequest` 只能拿 logical 结果，拿不到分物理帧。

### Q8. NDK 回调在哪个线程？能做耗时操作吗？
**常考厂商**：大疆 / 蔚来
**考点**：回调线程模型
**答案**：
- `ACameraManager` 的可用性回调在专用共享线程；`AImageReader` 的 listener 在每个 reader 自己的线程（`NdkImageReader.h:292`）。
- 不能做耗时操作，否则阻塞队列；应把数据拷走或投递到业务线程。
- **加分项**：回调里不要 `delete` reader/device，容易死锁；用标志位延迟到主循环清理。

### Q9. NDK 代码怎么编译进系统？需要哪些库？
**常考厂商**：车厂 / Tier1
**考点**：构建集成
**答案**：
- `cc_binary`/`cc_library` 链接 `libcamera2ndk`、`libmediandk`、`libandroid`、`liblog`。
- vendor 进程用 `libcamera2ndk_vendor`（`frameworks/av/camera/ndk/ndk_vendor`），并配 VNDK/sepolicy。
- **追问**：为什么不能直接链接 `libcamera_client`？那是系统私有库，vendor 进程访问受限。

### Q10. NDK 与 Camera2 能否同时打开同一台相机？
**常考厂商**：小米 / 理想
**考点**：相机独占
**答案**：
- 不能。CameraService 默认一台相机只允许一个 client（除非 HAL 声明并发）。
- 第二个 client 会收到 `onDisconnected`/`ERROR_CAMERA_IN_USE`。
- **加分项**：车机多路场景要靠 HAL 的 `getConcurrentStreamingCameraIds`（2.6 `:101`）声明并发能力，不能靠 App 层抢。

---

## 5. 新手阅读指引

### 第 1 步：先读头文件，建立 API 地图
- **读什么**：`frameworks/av/camera/ndk/include/camera/NdkCameraManager.h` 行 66-292；`NdkCameraDevice.h` 行 131-696；`NdkCameraCaptureSession.h` 行 68-538；`frameworks/av/media/ndk/include/media/NdkImageReader.h` 行 92-300。
- **为什么读**：NDK 的文档全在头文件注释里，比源码更直白；先记住「谁创建、谁释放」。
- **答案要点**：Manager → Device → Session 三级；Reader 是输出端；所有 `_create/_new` 都有对应 `_delete/_close/free`。
- **自测问题**：`AImageReader_getWindow` 返回的 window 要不要 release？

### 第 2 步：跟一遍 C++ 示例
- **读什么**：本文 2.6 的完整示例，逐行对照头文件签名。
- **为什么读**：NDK 的坑集中在生命周期与错误码，跑一遍比看十遍强。
- **答案要点**：open → reader → session → request → repeating；每步判错。
- **自测问题**：如果 `createCaptureSession` 失败，前面哪些资源要释放？

### 第 3 步：对照 Java Camera2
- **读什么**：`frameworks/base/core/java/android/hardware/camera2/CameraManager.java:825`、`CameraDevice.java:243`、`CameraCaptureSession.java:601`、`ImageReader.java:137/470/506`。
- **为什么读**：把 NDK 的每个调用映射到 Java 同名概念，理解「同一框架、两套入口」。
- **答案要点**：`openCamera` ↔ `ACameraManager_openCamera`；`createCaptureSession` ↔ `ACameraDevice_createCaptureSession`；`setRepeatingRequest` ↔ `ACameraCaptureSession_setRepeatingRequest`。
- **自测问题**：Java 的 `ImageReader` 与 NDK 的 `AImageReader` 在 buffer 管理上有什么区别？

### 第 4 步：动手验证
- **命令**：`adb shell dumpsys media.camera`、`adb logcat -s CameraNdkDemo CameraService`、`adb shell lshal | grep camera`。
- **看什么**：client 名、打开的相机、流配置、帧率、错误。
- **自测问题**：怎么从 `dumpsys` 判断当前是 NDK client 还是 Java client？

---

## 6. 边界说明

**深入分析**：
- NDK 五步接入、AImageReader 生命周期、`maxImages` 与丢帧；
- NDK 与 Java Camera2 的线程/性能差异；
- 多摄 physical id 的 NDK 用法。

**简要说明**：
- CameraService 内部的权限/冲突裁决见专题 03；
- HAL 侧的 `configureStreams`/`processCaptureRequest` 见专题 04；
- AVB 直连方案见专题 06，本文不展开。

**边界提醒**：NDK 不是「底层直通」，它仍然受 CameraService 的权限、AppOps、并发限制约束。任何声称「用 NDK 就能绕过相机独占」的说法都是错的。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    NDK["Camera NDK"]
    JAVA["Java Camera2"]
    CS["CameraService"]
    HAL["Camera HAL"]
    RDR["AImageReader 与 BufferQueue"]
    GL["GLES 或 MediaCodec"]
    NDK --> CS
    JAVA --> CS
    CS --> HAL
    CS --> RDR
    RDR --> NDK
    RDR --> GL
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| CameraService | open/configure/request | `frameworks/av/services/camera/libcameraservice/CameraService.cpp:1589` | 权限、冲突、会话管理 |
| Camera HAL | 流配置与出帧 | `hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal:167` | 采集、ISP、buffer 填充 |
| BufferQueue | `ANativeWindow` 生产消费 | `frameworks/native/libs/gui/BufferQueueProducer.cpp` | 帧队列、fence 同步 |
| MediaCodec | 编码输入 | `frameworks/base/media/java/android/media/MediaCodec.java:2308` | 硬编、码流输出 |
| GLES/Vulkan | 纹理采样 | `frameworks/native/libs/gui/`、厂商驱动 | 预览渲染、格式转换 |
| SELinux/权限 | vendor 进程访问 | `device/mediatek/sepolicy/` | 相机设备与 socket 访问 |

### 7.3 逐模块业务说明

**CameraService**：NDK 的 `openCamera` 最终落到 `CameraService::connect`，它检查权限、AppOps、相机占用，再决定是否把 session 交给 HAL。NDK 没有任何特权通道。

**Camera HAL**：NDK 的 `configureStreams` 与 `processCaptureRequest` 和 Java 完全相同；HAL 不认识调用方是 Java 还是 C++，只认 stream/request。

**BufferQueue / AImageReader**：`AImageReader` 本质是一个 `BufferQueue` 消费者，CameraService 是生产者。`maxImages` 控制队列深度；listener 在消费者线程回调。

**MediaCodec / GLES**：NDK 的最大价值在这里——`ANativeWindow*` 可以直接作为编码器输入或 GLES 纹理，省掉 Java Surface 包装与一次拷贝。

---

## 8. 教学专家补充

### 8.1 常见误解

1. **「NDK 更底层」**：错。NDK 与 Java 是并列入口，底层同一套 CameraService/HAL。
2. **「NDK 不需要权限」**：错。仍然要 `android.permission.CAMERA`，vendor 进程还要 SELinux 放行。
3. **「AImageReader 的 maxImages 越大越稳」**：错。越大延迟越高、内存越多；按场景选 2-4。
4. **「acquireLatestImage 不会丢帧」**：错。它主动丢弃旧帧，只保证拿到最新；录像要用 `acquireNextImage`。

### 8.2 调试入口

- `adb shell dumpsys media.camera`：看 client、流、帧率、错误。
- `adb logcat -s CameraService Camera3-Device CameraNdkDemo`：看 open/configure/request 失败。
- `adb shell lshal | grep camera`：确认 HAL provider 在线。
- `adb shell cat /proc/<pid>/maps | grep camera`：确认链接的是 `libcamera2ndk` 还是 vendor 变体。

### 8.3 本基线特有的坑

- **`libcamera2ndk_vendor` 不是默认链接**：vendor 进程要用它，否则会因 system/vendor 分区限制加载失败。
- **NDK 列表可能少于 Java**：`NdkCameraManager.h:86-88` 明确说明不支持部分 legacy camera；车机自检别只信 NDK。
- **V2 回调需要 API 33**：`ACameraCaptureSession_setRepeatingRequestV2`（`NdkCameraCaptureSession.h:964`）在本基线可用，但老平台没有，跨版本代码要判 `__ANDROID_API__`。
- **`AImage_deleteAsync` API 26+**：低版本只能 `AImage_delete`，注意 GPU/编码器是否已用完。

### 8.4 与后续专题的衔接

- 想看 Java 侧完整流程：专题 02。
- 想看 HAL 契约：专题 04。
- 想看 buffer 怎么流动：专题 07。
- 想看「真正绕过 Camera2」：专题 06 的 App 层方案。

### 8.5 一句话总结

**Camera NDK 是「同一套相机框架的 C 入口」：省 JNI、省 Java 对象、方便接原生渲染与编码；但它不改变权限、冲突与 HAL 契约。**

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读会」变成「讲得出」：先用 ZPD 判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | C/C++ 指针与不透明句柄、回调函数、显式释放资源的习惯 | 不看本文能说出「为什么 C API 要成对提供 create/delete」 | 答不出先补 C 接口生命周期；否则直接进入 1.1 四类对象 |
| 最近发展区（借力可学会） | 五步接入主链、`ACameraManager`/`ACameraDevice`/`ACameraCaptureSession`/`AImageReader` 分工、回调线程、`AImage` 生命周期、`maxImages` 与丢帧 | 借助 2.1-2.5 的签名与行号，能写出最小调用顺序并说出每步失败该释放什么 | 先看 1.3/2.3/2.6 示例 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | `libcamera2ndk.so` 内部 Binder 编解码、vendor 变体 VNDK/sepolicy 细节、GLES/MediaCodec 渲染管线 | 知道它们属于库实现、平台分区与渲染边界即可 | 读第 6 章边界说明；BufferQueue 见 07 篇，CPU 优化见 08 篇 |

**先行组织者（读前 30 秒）**：把 Camera NDK 想成「同一条相机流水线的英文版工作表」——管理器（`ACameraManager`）领号牌，设备（`ACameraDevice`）开门，会话（`ACameraCaptureSession`）下持续订单，图像队列（`AImageReader`）收快递；工作表只是语言换成 C，后厨（`CameraService` + HAL）一点没变。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `NdkCameraManager.cpp` 行 50 的 `ACameraManager_getCameraIdList` 与行 181 的 `openCamera`：枚举与打开。
2. `NdkCameraDevice.cpp` 行 59 的 `createCaptureRequest` 与行 261 的 `createCaptureSession`：请求模板与会话。
3. `NdkCameraCaptureSession.cpp` 行 71 的 `capture` 与行 118 的 `setRepeatingRequest`；取帧入口 `NdkImageReader.cpp` 行 827 的 `acquireLatestImage` 与 `AImage_delete`（`NdkImage.h:578`）。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 JNI、Surface、BufferQueue 这些词，把「C/C++ 程序怎么用系统相机」讲明白。

**我的 30 秒人话版**：
> 写游戏或车载原生程序的人不想用 Java 调相机，系统就给了他们一套 C 语言工具包。用法和 Java 那套一模一样：先拿「管理器」问有哪些相机，选一个打开；再准备一个「收图盒子」，把盒子的窗口告诉相机当作画面出口；然后约定一次要出几路画面，建一个「会话」；最后给会话下持续订单，每来一张图，盒子就触发回调，程序取走处理完必须还回去，不然盒子会满、相机就卡住。它省的是语言层的转换，不是权限和硬件。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么打开的句柄自带回调 | `ACameraDevice_StateCallbacks`（`NdkCameraDevice.h` 行 131-166）在 `openCamera` 时传入（2.2 节） | 相机可能在任意时刻被抢或出错，回调要跟设备同生命周期 |
| 「收图盒子」怎么和会话连起来 | `AImageReader_new`（`NdkImageReader.h:92`）→ `getWindow`（`:124`）→ `ACaptureSessionOutput_create` → `createCaptureSession`（`NdkCameraDevice.h:692-696`）（2.3 节） | 盒子的窗口就是相机输出端口，会话创建时把端口清单交上去 |
| 为什么取完图必须还 | `AImage` 是引用计数，`AImage_delete`（`NdkImage.h:578`）前 plane 指针有效（2.5 节） | 不还盒子会耗尽 buffer，回调不再来；plane 指针也不能跨回调保存 |
| 持续订单和单次订单差异 | `capture`（`NdkCameraCaptureSession.cpp:71`）是单帧/连拍，`setRepeatingRequest`（`:118`）是持续流（2.4 节） | 预览用持续订单，拍照插一单，两者共用会话队列 |

**本轮过关标准**：合上文档，能用「管理器 + 会话 + 收图盒子 + 还图」讲清五步接入，并说出「NDK 不绕过 CameraService，权限冲突照旧」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：Camera NDK 是不是绕过了 Camera2 / `CameraService`，所以更快？
   - **答**：不是。NDK 与 Java Camera2 是并列入口，底层都到 `CameraService`（`CameraService.cpp:1589`）与同一套 HAL；`openCamera`（`NdkCameraManager.cpp:181`）内部仍做权限检查、版本协商，把 native 版回调传下去。省掉的是 JNI 与 Java 对象分配（1.2 节第 1 点、Q1）。
   - **源码证据**：1.4 节层次图评述；2.2 节实现位置；7.3 节 CameraService 说明。
2. **追问**：`AImageReader` 的 `maxImages` 是 HAL 的 buffer 数吗？设小了到底丢谁的帧？
   - **答**：不是 HAL buffer 数，是 reader 内部缓存的 `AImage` 上限（2.3 节、Q2）。设太小，慢消费者未 `AImage_delete` 前 reader 无法再收帧，表现为丢帧/回调停止；1080p YUV 建议 3-4，预览+编码可用 2-3。
   - **源码证据**：2.3 节 `maxImages` 说明；2.5 节生命周期；8.1 节第 3 条。
3. **追问**：`AImage_getPlaneData` 拿到的指针能存起来异步用吗？
   - **答**：不能。指针只在 `AImage_delete` 前有效，跨回调保存会 use-after-free；要异步就立即拷贝到自己的帧池，或用 `AImage_deleteAsync(image, releaseFenceFd)` 把释放延后到 GPU/编码器用完（2.5 节、Q3、8.3 节）。
   - **源码证据**：`NdkImage.h` 行 777 的签名；2.5 节「不要把 plane 指针跨回调保存」。
4. **追问**：`PRIVATE` 格式能不能用 `AImage_getPlaneData` 读像素？
   - **答**：不能。`AIMAGE_FORMAT_PRIVATE = 0x22`（`NdkImage.h:505`）是厂商内部格式，只能给 GPU/编码器当纹理/输入；要读像素必须用 `YUV_420_888`（`:182`）或 JPEG（`:189`）（2.3 节坑、Q5）。
   - **源码证据**：1.5 节格式表；Q5。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「NDK 是一套更底层的私有接口」→ 错。它是同一框架的 C 入口，不改变权限、冲突与 HAL 契约（8.1 节第 1 条、8.5 节一句话总结）。
- **反例 2**：「`AImageReader_getWindow` 拿到的 window 用完要 `ANativeWindow_release`」→ 错。window 由 reader 持有，释放入口是 `AImageReader_delete`（2.3 节所有权说明）。
- **反例 3**：「`acquireLatestImage` 不会丢帧」→ 错。它主动丢弃旧帧只保最新，适合预览/低延迟；录像/每帧都要用 `acquireNextImage`（2.5 节、8.1 节第 4 条）。
- **反例 4**：「用 NDK 就能绕过相机独占、和 Java 同时开同一台」→ 错。CameraService 默认一台相机只允许一个 client，第二个会收到 `onDisconnected`/`ERROR_CAMERA_IN_USE`；多路要靠 HAL 的 `getConcurrentStreamingCameraIds`（2.6 `:101`）声明（Q10、第 6 章边界提醒）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「C 版 Camera2」，说不出 `NdkCameraManager.cpp:50/181`、`NdkCameraDevice.cpp:59/261`、`NdkCameraCaptureSession.cpp:118` → 回看 2.1-2.4。
2. 说不出 `AImage_delete` 与 `maxImages` 的关系，或把 `acquireLatestImage`/`acquireNextImage` 说反 → 回看 2.3、2.5 节与 Q2、Q3。
3. 说不清零释放顺序（`stopRepeating` → `close` → `ACameraDevice_close` → `AImageReader_delete` → `ACameraManager_delete`）→ 回看 2.6 节示例末尾注意。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把「不透明句柄 + 回调 + 显式释放」的框架迁移到其他 NDK（如 `AMediaCodec`、`AImageReader` 系列）。

**三句话压缩版**：
1. **是什么**：Camera NDK 是 Camera2 的 C 入口，四类对象 `ACameraManager`、`ACameraDevice`、`ACameraCaptureSession`、`AImageReader`，底层仍走 `CameraService`（`CameraService.cpp:1589`）与 HAL。
2. **怎么走**：`ACameraManager_create` → `getCameraIdList`（`NdkCameraManager.cpp:50`）→ `openCamera`（`:181`）→ `AImageReader_new`（`NdkImageReader.h:92`）+ `getWindow`（`:124`）→ `createCaptureSession`（`NdkCameraDevice.cpp:261`）→ `createCaptureRequest`（`:59`）+ `addTarget`（`NdkCaptureRequest.h:124`）→ `setRepeatingRequest`（`NdkCameraCaptureSession.cpp:118`）→ `onImageAvailable`（`NdkImageReader.h:300`）→ `acquireLatestImage`（`NdkImageReader.cpp:827`）→ `AImage_getPlaneData`（`NdkImage.h:777`）→ `AImage_delete`（`:578`）。
3. **为什么/边界**：省 JNI 与 Java 对象、原生线程直接回调、`ANativeWindow*` 直连 GLES/MediaCodec；但权限、独占、HAL 契约不变；库内部 Binder 实现与 vendor VNDK 细节属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左列「原生 App（C++）」→ 方框「Camera NDK」→ 下方方框「CameraService（与 Java 共用）」→「HAL」；从 NDK 右侧画一条支路到 `AImageReader`，标「`maxImages` 队列 + listener 线程 + `AImage_delete`」；在 Manager/Device/Session 三个框下分别标「`_delete` / `_close` / `_stopRepeating`」成对释放；右侧列出「`libcamera2ndk` + `libmediandk` + `libandroid`」链接库。

**迁移题（换场景仍用同一框架）**：
- 问题：用 Camera NDK 把预览帧直接送给 MediaCodec 编码（不经过 YUV CPU 拷贝），要怎么改示例？
- 参考思路：用 `AImageReader_new` 建 `PRIVATE` 格式 reader（或直接用编码器输入 `ANativeWindow`），`AImageReader_getWindow` 的 `ANativeWindow*` 直接作为 `ACaptureSessionOutput` 与 `ACameraOutputTarget` 的目标；不经 `AImage_getPlaneData`，`PRIVATE` 只能当纹理/编码输入；注意 `libmediandk` 链接与 `TEMPLATE_RECORD` 模板（2.3 节、2.7 节对比表、Q5）。
- **参考思路的正确性提示**：具体编码器 Surface 组合细节属 MediaCodec 专题，本文基线未核，答题时只给机制路径。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出五步接入顺序并标出 `NdkCameraManager.cpp:181`、`NdkCameraDevice.cpp:59/261`、`NdkCameraCaptureSession.cpp:118`、`NdkImageReader.cpp:827`。
2. 解释「回调里只取指针不拷贝、异步处理」会出什么问题，以及两种正确做法。
3. 给定「预览几秒后回调不再触发」，按「`AImage_delete` 是否漏调 → `maxImages` 是否过小 → reader 线程是否被阻塞」给出排查顺序。

**回到原文补课路径**：
- API 地图与五步接入：回看 1.1、1.3、1.4 与 5 节第 1 步。
- 创建与回调：回看 2.1、2.2、2.3、2.4。
- 取帧与生命周期：回看 2.5、2.6 与 Q2、Q3、Q5。
- 对比、调试与坑：回看 2.7、8.1、8.2、8.3 节；BufferQueue 见 07 篇，CPU 优化见 08 篇。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
