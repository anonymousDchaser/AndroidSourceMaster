# 绕过 Camera2 取流 Demo（专项）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`camera/06_avb_hal` 的配套落地篇，独立于 Top10 之外的专项。
> **源码基线**：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录。
> **一句话结论**：CameraNDK **没有**绕过 Camera2 框架，它只是把 Java 接口换成 C 接口；真正绕开 CameraService 的只有「私有 AIDL 服务」或「JNI 直连协议栈」。AVB 摄像头在本基线源码中没有现成实现，以下给的是可落地的三条路径与骨架。

---

## 1. 场景与需求

### 1.1 为什么想「绕过 Camera2」

| 诉求 | 真实原因 |
|---|---|
| 降低延迟 | Camera2 的 session/request 模型有固定开销 |
| 降低 CPU | 不想走 YUV/Java 对象/Binder 多层 |
| 接非标准设备 | AVB 以太网摄像头、工业相机、私有 MIPI 设备 |
| 拿原始帧 | 需要 RAW/自定义格式/精确时间戳 |
| 多路高并发 | CameraService 的并发限制或 HAL 不支持 |

### 1.2 三条路径先分清

```mermaid
graph TD
    APP["应用"] --> C2["Camera2 Java"]
    APP --> NDK["CameraNDK C 接口"]
    APP --> PRIV["私有 AIDL 或 JNI"]
    C2 --> CS["CameraService"]
    NDK --> CS
    CS --> HAL["Camera HAL Provider"]
    HAL --> DRV["摄像头驱动"]
    PRIV --> AVB["AVB 协议栈 或 私有驱动"]
    AVB --> ETH["车载以太网摄像头"]
```

| 路径 | 是否经过 CameraService | 是否标准 | 适用 |
|---|---|---|---|
| Camera2 Java | ✅ | ✅ | 通用 |
| CameraNDK | ✅ | ✅ | 低开销 C/C++、游戏/渲染 |
| 私有 AIDL/JNI | ❌ | ❌ | AVB/私有设备/极致低延迟 |
| HAL 层 AVB provider | ✅ | ⚠️（自定义 provider） | 希望标准 Camera2 也能看到 AVB 相机 |

> **最重要的澄清**：CameraNDK 不是「绕过 Camera2」，它仍然经过 `CameraService` 与 Camera HAL，只是调用语言与对象模型不同。真正「不走 Camera2」的是后两条。

### 1.3 验收指标

| 指标 | CameraNDK | 私有 AIDL/JNI |
|---|---|---|
| 首帧延迟 | 与 Java 相当或略低 | 可低 20-50ms |
| CPU | 略低（少 JNI/Java 对象） | 最低 |
| 兼容性 | 标准 | 平台强相关 |
| 权限模型 | 标准 CAMERA | 需自定义 SELinux/权限 |
| 可维护性 | 高 | 低 |

---

## 2. AOSP 原生实现全景

### 2.1 CameraNDK 的真实调用链

```mermaid
sequenceDiagram
    participant App as Native 应用
    participant NDK as libcamera2ndk
    participant CS as CameraService
    participant HAL as CameraHAL
    App->>NDK: ACameraManager_openCamera
    NDK->>CS: ICameraService.connect
    CS->>HAL: open 与 configureStreams
    App->>NDK: ACameraDevice_createCaptureSession
    App->>NDK: ACameraCaptureSession_setRepeatingRequest
    HAL-->>App: AImageReader 收到帧
```

实测锚点：

- `ACameraManager_openCamera`：`frameworks/av/camera/ndk/NdkCameraManager.cpp:181`。
- `ACameraManager_getCameraIdList`：同上 `:50`。
- `ACameraManager_getCameraCharacteristics`：同上 `:162`。
- `ACameraDevice_createCaptureSession`：`frameworks/av/camera/ndk/NdkCameraDevice.cpp:261`。
- `ACameraDevice_createCaptureRequest`：同上 `:59`。
- `ACameraCaptureSession_setRepeatingRequest`：`frameworks/av/camera/ndk/NdkCameraCaptureSession.cpp:118`。
- `AImageReader_new`：`frameworks/av/media/ndk/NdkImageReader.cpp:677`。
- `AImageReader_getWindow`：同上 `:761`。
- `AImageReader_acquireLatestImage`：同上 `:827`。
- `CameraService::connect`：`frameworks/av/services/camera/libcameraservice/CameraService.cpp:1589`。

### 2.2 HAL 层 AVB provider 的位置

```mermaid
graph TD
    APP["Camera2 或 NDK 应用"] --> CS["CameraService"]
    CS --> PM["CameraProviderManager"]
    PM --> AVBP["AVB Camera Provider 新增"]
    AVBP --> AVBD["AVB Camera Device"]
    AVBD --> AVBS["AVB Camera Session"]
    AVBS --> STACK["AVB 协议栈 genavb 或私有库"]
    STACK --> ETH["车载以太网"]
```

AVB provider 必须实现的三层契约：

1. `ICameraProvider`：枚举设备、回调状态。
2. `ICameraDevice`：返回静态能力（`CameraCharacteristics`）。
3. `ICameraDeviceSession`：`configureStreams` / `processCaptureRequest` / `flush` / `close`，并通过 `ICameraDeviceCallback` 回 `processCaptureResult` 与 `notify`。

HIDL 2.6 契约锚点：

| 方法 | 文件 | 行号 |
|---|---|---|
| `setCallback` | `hardware/interfaces/camera/provider/2.4/ICameraProvider.hal` | 80 |
| `getCameraIdList` | 同上 | 121 |
| `getCameraDeviceInterface_V3_x` | 同上 | 187 |
| `ICameraDevice.open` | `hardware/interfaces/camera/device/3.2/ICameraDevice.hal` | 175 |
| `configureStreams` | `hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal` | 167 |
| `processCaptureResult` | `hardware/interfaces/camera/device/3.2/ICameraDeviceCallback.hal` | 36 |

### 2.3 App 层私有 AIDL 的位置

```
应用进程 ──AIDL──▶ AvbCameraService（system/vendor 进程）──JNI/直接调用──▶ AVB 协议栈
   ▲                                                                        │
   └──────────────── 共享内存 / gralloc buffer / fence ◀───────────────────┘
```

这条路径完全不经过 `CameraService`，因此：

- 不受 Camera2 的 session/request 模型限制。
- 需要自己处理权限、SELinux、buffer 生命周期、热插拔、时间戳。
- 不能与 Camera2 客户端共享相机仲裁，必须自己做。

---

## 3. 原生能力边界

| 能力 | CameraNDK | HAL AVB provider | App 私有 AIDL/JNI |
|---|---|---|---|
| 标准 Camera2 可见 | ✅ | ✅ | ❌ |
| 绕过 CameraService | ❌ | ❌ | ✅ |
| 自定义像素格式 | ⚠️ 受 HAL 限制 | ✅ | ✅ |
| 低延迟 | 中 | 中 | 高 |
| 权限模型 | 标准 | 标准 + 自定义 | 自定义 |
| 多路并发 | 受 HAL 限制 | 自定义 | 自定义 |
| 维护成本 | 低 | 高 | 中高 |

---

## 4. 方案选型

### 4.1 先问三个问题

1. **设备是不是标准 V4L2/MIPI 相机？** 是 → 优先做 HAL provider，让 Camera2 统一管理。
2. **是否必须让第三方应用用 Camera2 访问？** 是 → 必须走 HAL provider。
3. **是否只服务自家应用且追求极致延迟？** 是 → 可考虑私有 AIDL/JNI。

### 4.2 选型表

| 场景 | 推荐 | 理由 |
|---|---|---|
| 普通预览/拍照/录像 | Camera2 Java | 生态最好 |
| 游戏/AR/渲染管线 | CameraNDK | C 接口、少 JNI |
| AVB 摄像头要给所有应用用 | HAL AVB provider | 标准契约、统一仲裁 |
| AVB 只给 DVR/环视用 | App 私有 AIDL | 延迟最低、可控 |
| 工业相机/自定义格式 | HAL provider 或私有 JNI | 取决于是否要标准接口 |

### 4.3 不推荐的做法

- 直接 `open("/dev/videoX")` 绕过一切：失去权限、仲裁、3A、热插拔，且不可移植。
- 在 App 里用 root 直接读 HAL 内存：稳定性与安全风险极高。
- 复制一套 CameraService：维护成本失控。

---

## 5. 完整实现

### 5.1 路径 A：CameraNDK 取帧（仍然走 CameraService）

#### 5.1.1 C++ 代码

```cpp
// app/src/main/cpp/ndk_camera.cpp
#include <camera/NdkCameraManager.h>
#include <camera/NdkCameraDevice.h>
#include <camera/NdkCameraCaptureSession.h>
#include <media/NdkImageReader.h>
#include <android/log.h>

#define LOG_TAG "NdkCamera"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

struct NdkCameraContext {
    ACameraManager* manager = nullptr;
    ACameraDevice* device = nullptr;
    ACameraCaptureSession* session = nullptr;
    AImageReader* reader = nullptr;
    ANativeWindow* window = nullptr;
};

static void onImageAvailable(void* context, AImageReader* reader) {
    auto* ctx = static_cast<NdkCameraContext*>(context);
    AImage* image = nullptr;
    media_status_t status = AImageReader_acquireLatestImage(reader, &image);
    if (status != AMEDIA_OK || image == nullptr) {
        return;
    }
    int32_t width = 0, height = 0, format = 0;
    AImage_getWidth(image, &width);
    AImage_getHeight(image, &height);
    AImage_getFormat(image, &format);
    int64_t timestamp = 0;
    AImage_getTimestamp(image, &timestamp);
    LOGI("frame %dx%d format=%d ts=%lld", width, height, format,
         static_cast<long long>(timestamp));
    // 处理完必须关闭，否则会耗尽 maxImages
    AImage_delete(image);
}

static void onDeviceDisconnected(void* context, ACameraDevice* device) {
    LOGE("camera disconnected");
}

static void onDeviceError(void* context, ACameraDevice* device, int error) {
    LOGE("camera error %d", error);
}

static void onSessionConfigured(void* context, ACameraCaptureSession* session) {
    LOGI("session configured");
}

static void onSessionConfigureFailed(void* context, ACameraCaptureSession* session) {
    LOGE("session configure failed");
}

extern "C" bool ndk_camera_start(NdkCameraContext* ctx, const char* cameraId) {
    ctx->manager = ACameraManager_create();
    if (ctx->manager == nullptr) return false;

    // 1. 创建 ImageReader：YUV_420_888，maxImages=2
    media_status_t st = AImageReader_new(1280, 720,
            AIMAGE_FORMAT_YUV_420_888, 2, &ctx->reader);
    if (st != AMEDIA_OK) return false;
    AImageReader_setImageListener(ctx->reader,
            {onImageAvailable, ctx});
    AImageReader_getWindow(ctx->reader, &ctx->window);

    // 2. 打开相机
    ACameraDevice_StateCallbacks deviceCbs{};
    deviceCbs.context = ctx;
    deviceCbs.onDisconnected = onDeviceDisconnected;
    deviceCbs.onError = onDeviceError;
    st = ACameraManager_openCamera(ctx->manager, cameraId, &deviceCbs, &ctx->device);
    if (st != AMEDIA_OK) return false;

    // 3. 创建会话，输出到 ImageReader 的 window
    ACameraCaptureSession_stateCallbacks sessionCbs{};
    sessionCbs.context = ctx;
    sessionCbs.onConfigured = onSessionConfigured;
    sessionCbs.onConfigureFailed = onSessionConfigureFailed;
    ACaptureSessionOutputContainer* outputs = nullptr;
    ACaptureSessionOutputContainer_create(&outputs);
    ACaptureSessionOutput* output = nullptr;
    ACaptureSessionOutput_create(ctx->window, &output);
    ACaptureSessionOutputContainer_add(outputs, output);
    st = ACameraDevice_createCaptureSession(ctx->device, outputs,
            &sessionCbs, &ctx->session);
    ACaptureSessionOutput_free(output);
    ACaptureSessionOutputContainer_free(outputs);
    if (st != AMEDIA_OK) return false;

    // 4. 构造请求并重复下发
    ACameraCaptureSession_captureCallbacks captureCbs{};
    captureCbs.context = ctx;
    ACaptureRequest* request = nullptr;
    ACameraOutputTarget* target = nullptr;
    ACameraOutputTarget_create(ctx->window, &target);
    ACameraDevice_createCaptureRequest(ctx->device,
            TEMPLATE_PREVIEW, &request);
    ACaptureRequest_addTarget(request, target);
    st = ACameraCaptureSession_setRepeatingRequest(ctx->session,
            &captureCbs, 1, &request);
    ACameraOutputTarget_free(target);
    ACaptureRequest_free(request);
    return st == AMEDIA_OK;
}

extern "C" void ndk_camera_stop(NdkCameraContext* ctx) {
    if (ctx->session) {
        ACameraCaptureSession_stopRepeating(ctx->session);
        ACameraCaptureSession_close(ctx->session);
        ctx->session = nullptr;
    }
    if (ctx->device) {
        ACameraDevice_close(ctx->device);
        ctx->device = nullptr;
    }
    if (ctx->reader) {
        AImageReader_delete(ctx->reader);
        ctx->reader = nullptr;
    }
    if (ctx->manager) {
        ACameraManager_delete(ctx->manager);
        ctx->manager = nullptr;
    }
}
```

#### 5.1.2 CMake 与链接

```cmake
# app/src/main/cpp/CMakeLists.txt
cmake_minimum_required(VERSION 3.18)
project(ndkcamera)

add_library(ndkcamera SHARED ndk_camera.cpp)
target_link_libraries(ndkcamera
        camera2ndk
        mediandk
        android
        log)
```

Android.bp 等价写法：

```text
cc_library_shared {
    name: "libndkcamera",
    srcs: ["ndk_camera.cpp"],
    shared_libs: ["libcamera2ndk", "libmediandk", "libandroid", "liblog"],
}
```

> 关键结论：这条路径仍然经过 `CameraService`，`ACameraManager_openCamera` 最终会调到 `CameraService::connect`（`CameraService.cpp:1589`）。

### 5.2 路径 B：HAL 层 AVB Camera Provider（示意骨架）

> 本基线源码中**没有** AVB provider，以下是新增模块的骨架，不是现有文件。
> AVB 协议栈 API（`avb_*`）为占位，需按芯片/协议栈手册替换。

#### 5.2.1 Provider 实现

```cpp
// vendor/<platform>/hardware/interfaces/camera/avb/2.6/AvbCameraProvider.cpp 新增文件
#include <android/hardware/camera/provider/2.6/ICameraProvider.h>
#include <android/hardware/camera/device/3.7/ICameraDevice.h>
#include <hidl/HidlSupport.h>

using android::hardware::camera::provider::V2_4::ICameraProvider;
using android::hardware::camera::provider::V2_4::ICameraProviderCallback;
using android::hardware::camera::device::V3_2::ICameraDevice;

namespace android::hardware::camera::provider::implementation {

struct AvbCameraProvider : public V2_6::ICameraProvider {
    // 枚举：把 AVB 流映射成 camera id，例如 "avb/0"
    Return<void> getCameraIdList(GetCameraIdList_cb cb) override {
        hidl_vec<hidl_string> ids;
        ids.resize(1);
        ids[0] = "avb/0";
        cb(Status::OK, ids);
        return {};
    }

    Return<void> getCameraDeviceInterface_V3_x(
            const hidl_string& cameraDeviceName,
            GetCameraDeviceInterface_V3_x_cb cb) override {
        if (cameraDeviceName != "avb/0") {
            cb(Status::ILLEGAL_ARGUMENT, nullptr);
            return {};
        }
        sp<AvbCameraDevice> device = new AvbCameraDevice();
        cb(Status::OK, device);
        return {};
    }

    Return<Status> setCallback(const sp<ICameraProviderCallback>& callback) override {
        mCallback = callback;
        return Status::OK;
    }

    sp<ICameraProviderCallback> mCallback;
};

}  // namespace
```

#### 5.2.2 Session 实现（AVB 帧 → StreamBuffer）

```cpp
// 关键：把 AVB 收到的帧填进 framework 给的 buffer，并回填元数据与 fence
Return<void> AvbCameraSession::processCaptureRequest_3_7(
        const hidl_vec<V3_7::CaptureRequest>& requests,
        const hidl_vec<V3_2::BufferCache>& cachesToRemove,
        ProcessCaptureRequest_3_7_cb cb) {
    uint32_t processed = 0;
    for (const auto& request : requests) {
        for (const auto& streamBuffer : request.outputBuffers) {
            // 1. 从 AVB 协议栈取一帧（示意接口）
            AvbFrame frame;
            if (!mAvbClient->dequeueFrame(&frame)) {
                continue;
            }
            // 2. 把帧数据拷进 framework 提供的 gralloc buffer
            //    真实实现应优先零拷贝：AVB 直接写 gralloc handle
            void* dst = mapGrallocBuffer(streamBuffer.buffer);
            memcpy(dst, frame.data, std::min(frame.size, streamBuffer.buffer->size));
            unmapGrallocBuffer(streamBuffer.buffer);

            // 3. 回填结果：buffer、时间戳、fence
            V3_2::CaptureResult result{};
            result.frameNumber = request.frameNumber;
            result.outputBuffers.resize(1);
            result.outputBuffers[0].streamId = streamBuffer.streamId;
            result.outputBuffers[0].buffer = streamBuffer.buffer;
            result.outputBuffers[0].status = V3_2::BufferStatus::OK;
            result.outputBuffers[0].releaseFence = hidl_handle(nullptr);
            result.sensorTimestamp = frame.timestampNs;

            mCallback->processCaptureResult({result});
            processed++;
        }
    }
    cb(Status::OK, processed);
    return {};
}
```

#### 5.2.3 接入 manifest / init / sepolicy

```xml
<!-- device/<vendor>/<product>/manifest.xml 追加 -->
<hal format="hidl">
    <name>android.hardware.camera.provider</name>
    <transport>hwbinder</transport>
    <version>2.6</version>
    <interface>
        <name>ICameraProvider</name>
        <instance>avb/0</instance>
    </interface>
</hal>
```

```text
# init.<device>.rc
service vendor.avb-camera-provider /vendor/bin/hw/android.hardware.camera.provider@2.6-service-avb
    class hal
    user cameraserver
    group camera input
    capabilities CAMERA
```

```text
# sepolicy：新增 hal_camera_avb 域
type hal_camera_avb, domain;
hal_server_domain(hal_camera_avb, hal_camera)
type hal_camera_avb_exec, exec_type, vendor_file_type, file_type;
init_daemon_domain(hal_camera_avb)

# 允许访问 AVB 字符设备/共享内存
allow hal_camera_avb avb_device:chr_file rw_file_perms;
allow hal_camera_avb avb_shm:file rw_file_perms;
```

> 以上 manifest/init/sepolicy 是新增模块的接入模板，具体路径随产品配置不同；`avb_device` / `avb_shm` 类型需按厂商驱动定义。

### 5.3 路径 C：App 层私有 AIDL/JNI 直连 AVB

#### 5.3.1 AIDL 接口

```aidl
// vendor/<platform>/hardware/interfaces/avbcamera/aidl/android/vendor/avbcamera/IAvbCamera.aidl
package android.vendor.avbcamera;

import android.vendor.avbcamera.IAvbFrameCallback;

@VintfStability
interface IAvbCamera {
    // 打开指定 AVB 流
    void open(in String streamId, in IAvbFrameCallback callback);
    void close();
    // 返回共享内存 fd 与元数据
    AvbFrameInfo dequeueFrame();
    void releaseFrame(long frameId);
}
```

```aidl
// AvbFrameInfo.aidl
package android.vendor.avbcamera;

@VintfStability
parcelable AvbFrameInfo {
    long frameId;
    int width;
    int height;
    int format;
    long timestampNs;
    // gralloc/共享内存句柄用 ParcelFileDescriptor 或 NativeHandle 传递
    ParcelFileDescriptor bufferFd;
}
```

#### 5.3.2 服务端骨架

```cpp
// vendor/<platform>/hardware/avbcamera/service/AvbCameraService.cpp 新增文件
class AvbCameraService : public BnAvbCamera {
public:
    binder::Status open(const std::string& streamId,
                        const sp<IAvbFrameCallback>& callback) override {
        mStreamId = streamId;
        mCallback = callback;
        // 启动 AVB 接收线程（示意）
        mThread = std::thread([this] { receiveLoop(); });
        return binder::Status::ok();
    }

    binder::Status close() override {
        mRunning = false;
        if (mThread.joinable()) mThread.join();
        mCallback.clear();
        return binder::Status::ok();
    }

    AvbFrameInfo dequeueFrame() override {
        std::unique_lock<std::mutex> lock(mMutex);
        mCond.wait(lock, [this] { return !mQueue.empty() || !mRunning; });
        if (mQueue.empty()) return {};
        return mQueue.front();
    }

private:
    void receiveLoop() {
        while (mRunning) {
            AvbFrame frame;
            if (!mAvbClient->dequeueFrame(&frame)) {
                continue;
            }
            // 把 AVB 帧写入共享内存，返回 fd
            int fd = mShmPool->write(frame);
            AvbFrameInfo info{};
            info.frameId = frame.id;
            info.width = frame.width;
            info.height = frame.height;
            info.format = frame.format;
            info.timestampNs = frame.timestampNs;
            info.bufferFd = ParcelFileDescriptor::adopt(dup(fd));
            {
                std::lock_guard<std::mutex> lock(mMutex);
                mQueue.push(info);
            }
            mCond.notify_one();
        }
    }

    std::mutex mMutex;
    std::condition_variable mCond;
    std::queue<AvbFrameInfo> mQueue;
    std::thread mThread;
    bool mRunning = true;
    sp<IAvbFrameCallback> mCallback;
    std::string mStreamId;
};
```

#### 5.3.3 客户端 JNI

```cpp
// app/src/main/cpp/avb_client_jni.cpp
#include <jni.h>
#include <android/vendor/avbcamera/IAvbCamera.h>

using android::vendor::avbcamera::IAvbCamera;

static sp<IAvbCamera> gCamera;

extern "C" JNIEXPORT jboolean JNICALL
Java_com_example_avb_AvbCameraNative_open(JNIEnv*, jobject, jstring streamId) {
    auto service = IAvbCamera::getService();
    if (service == nullptr) return JNI_FALSE;
    // 需要 binder ndk 或 libbinder 的 service 获取方式，按平台调整
    gCamera = service;
    return JNI_TRUE;
}
```

> 私有 AIDL 需要 VINTF 声明、selinux 域、binder 权限与 `avb_service` 类型；跨进程传 fd 用 `ParcelFileDescriptor` 或 `NativeHandle`，不要传裸指针。

#### 5.3.4 buffer 生命周期与权限

| 项 | 要求 |
|---|---|
| buffer 所有权 | 服务端分配、客户端只读、用完 `releaseFrame` |
| fence | 跨进程用 `native_handle_t` 传 sync fence，避免读写竞争 |
| SELinux | 服务端 `avb_camera_service` 域，客户端需 `binder_call` 与 `fd use` |
| 权限 | 自定义 `android.permission.AVB_CAMERA`，仅白名单应用 |
| 热插拔 | 服务端监听 AVB 链路状态，回调通知客户端重建 |
| 时间戳 | 统一用 `CLOCK_MONOTONIC`，与 Camera2 的 `SENSOR_TIMESTAMP` 对齐 |

### 5.4 三条路径的代码对照

| 维度 | CameraNDK | HAL AVB provider | App 私有 AIDL/JNI |
|---|---|---|---|
| 入口 | `ACameraManager_openCamera` | `ICameraProvider.getCameraDeviceInterface` | `IAvbCamera.open` |
| 会话 | `ACameraDevice_createCaptureSession` | `ICameraDeviceSession.configureStreams` | 自定义 |
| 取帧 | `AImageReader` | `StreamBuffer` | 共享内存 fd |
| 元数据 | `ACameraMetadata` | `CaptureResult` | 自定义 `AvbFrameInfo` |
| 时间戳 | `AImage_getTimestamp` | `sensorTimestamp` | 自定义 |
| 权限 | `CAMERA` | `CAMERA` + HAL 域 | 自定义权限 + SELinux |
| 标准应用可见 | ✅ | ✅ | ❌ |

---

## 6. 集成编译

### 6.1 CameraNDK 应用

```bash
cd packages/apps/NdkCameraDemo
mm -j$(nproc)
adb install -r out/target/product/<product>/system/app/NdkCameraDemo/NdkCameraDemo.apk
```

### 6.2 HAL provider

```bash
# 新增模块加入产品 mk
PRODUCT_PACKAGES += android.hardware.camera.provider@2.6-service-avb

# 编译
m android.hardware.camera.provider@2.6-service-avb -j$(nproc)

# 部署
adb root && adb remount
adb push out/target/product/<product>/vendor/bin/hw/android.hardware.camera.provider@2.6-service-avb \
    /vendor/bin/hw/
adb push out/target/product/<product>/vendor/etc/init/android.hardware.camera.provider@2.6-service-avb.rc \
    /vendor/etc/init/
adb reboot
```

### 6.3 私有 AIDL 服务

```bash
m android.vendor.avbcamera-service -j$(nproc)
adb push out/target/product/<product>/vendor/bin/hw/android.vendor.avbcamera-service /vendor/bin/hw/
adb push out/target/product/<product>/vendor/etc/init/android.vendor.avbcamera-service.rc /vendor/etc/init/
adb reboot
```

---

## 7. 验证方法

### 7.1 CameraNDK

```bash
adb logcat -s NdkCamera CameraService
# 期望看到 frame 日志；同时在 dumpsys 里能看到该客户端
adb shell dumpsys media.camera | grep -i "client\|active"
```

### 7.2 HAL provider

```bash
# 服务是否起来
adb shell ps -A | grep avb
adb shell dumpsys media.camera | grep -i "avb"
# 用标准应用枚举相机
adb shell cmd media.camera list 2>/dev/null || true
```

标准 Camera2 应用应能在 `getCameraIdList()` 中看到新增的 `avb/0`。

### 7.3 私有 AIDL

```bash
adb shell service list | grep avbcamera
adb logcat -s AvbCameraService AvbClient
```

### 7.4 延迟测量

```bash
adb shell perfetto -o /data/misc/perfetto-traces/avb.pftrace -t 10s \
  -a 'camera' -a 'gfx' -a 'sched'
```

对比「AVB 收到帧时间戳」与「屏幕 present 时间」。

---

## 8. 排错表

| 现象 | 可能原因 | 处理 |
|---|---|---|
| NDK `openCamera` 失败 | 权限/相机被占用 | 检查 `CAMERA` 权限与 `dumpsys media.camera` |
| NDK 收不到帧 | 未 `addTarget`/未 `setRepeatingRequest` | 检查请求与输出目标 |
| NDK 几帧后卡死 | `AImage` 未 `delete` | 每帧处理完必须释放 |
| HAL provider 未枚举 | manifest/instance 名不匹配 | 检查 VINTF 与服务名 |
| HAL provider 起不来 | sepolicy 拒绝 | `dmesg`/`logcat` 查 avc denied |
| AVB provider 无帧 | 协议栈未连接/流未启动 | 检查链路、组播、时间同步 |
| 私有 AIDL 调不通 | 服务未注册/权限不足 | `service list`、SELinux、binder 权限 |
| 画面撕裂 | 缺少 fence | 跨进程传 acquire/release fence |
| 时间戳对不上 | 时钟域不同 | 统一 `CLOCK_MONOTONIC` 或做偏移校准 |
| 多路 AVB 丢帧 | 带宽/缓冲不足 | 降分辨率/帧率，增大共享内存池 |

---

## 9. 风险回退

- **CameraNDK**：风险最低，回退到 Java Camera2 即可。
- **HAL provider**：新增 provider 可能影响 CameraService 启动与枚举；保留原厂 provider，属性开关控制是否启用 AVB provider。
- **私有 AIDL/JNI**：绕过 CameraService 意味着自行承担权限、仲裁、热插拔；建议仅在专用业务（DVR/环视）使用，并保留标准路径作为兜底。
- **属性开关**：`persist.sys.camera.avb.enable=0` 时 HAL provider 不枚举、私有服务不启动。
- **代码回退**：HAL/服务需回滚镜像与 sepolicy；应用层替换 APK 即可。

---

## 10. 延伸问答

**Q1：CameraNDK 算不算绕过 Camera2？**
不算。它仍然经过 `CameraService` 与 Camera HAL，只是用 C 接口替代 Java 接口，减少 JNI 与 Java 对象开销。

**Q2：什么情况下真的需要绕过 CameraService？**
设备不是标准 Camera HAL 能表达的（AVB、工业相机、私有格式），且只服务自家应用、能自行处理权限与仲裁时。

**Q3：AVB 摄像头能不能直接做一个 Camera HAL？**
可以。实现 `ICameraProvider` + `ICameraDevice` + `ICameraDeviceSession`，把 AVB 帧填进 `StreamBuffer`，标准应用就能通过 Camera2 看到它。

**Q4：AVB provider 最难的部分是什么？**
buffer 与时间戳：gralloc 零拷贝、acquire/release fence、AVB 时间戳到 `sensorTimestamp` 的映射。

**Q5：私有 AIDL 传帧用什么？**
优先 `NativeHandle`/`ParcelFileDescriptor` + 共享内存/gralloc，避免大块数据走 binder 拷贝。

**Q6：绕过 CameraService 会失去什么？**
权限校验、客户端仲裁、热插拔、Camera2 的元数据/3A 抽象、标准调试工具（`dumpsys media.camera`）。

**Q7：能否让 Camera2 和私有服务同时访问同一个 AVB 相机？**
需要自己做仲裁；两套路径各自打开设备会冲突，建议由私有服务统一收帧再分发。

**Q8：AVB 帧格式和 Android 的 YUV 怎么对应？**
AAF/MJPEG 需解码为 NV12/YUV420；格式转换最好在 HAL/服务端做一次，避免每个客户端重复转。

**Q9：如何保证 AVB 的低延迟？**
减少拷贝（零拷贝 gralloc）、缩小 buffer 数、用 fence 同步、避免多余格式转换、提高接收线程优先级。

**Q10：这条路径能过 CTS 吗？**
私有路径不影响 CTS，但新增 HAL provider 必须满足 Camera HAL 的 CTS/VTS 要求；仅自家应用使用的私有服务不参与 CTS。

---

## 附：本 Demo 的关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ACameraManager_openCamera` | `frameworks/av/camera/ndk/NdkCameraManager.cpp` | 181 |
| `ACameraManager_getCameraIdList` | 同上 | 50 |
| `ACameraDevice_createCaptureSession` | `frameworks/av/camera/ndk/NdkCameraDevice.cpp` | 261 |
| `ACameraDevice_createCaptureRequest` | 同上 | 59 |
| `ACameraCaptureSession_setRepeatingRequest` | `frameworks/av/camera/ndk/NdkCameraCaptureSession.cpp` | 118 |
| `AImageReader_new` | `frameworks/av/media/ndk/NdkImageReader.cpp` | 677 |
| `AImageReader_getWindow` | 同上 | 761 |
| `AImageReader_acquireLatestImage` | 同上 | 827 |
| `CameraService::connect` | `frameworks/av/services/camera/libcameraservice/CameraService.cpp` | 1589 |
| `ICameraProvider.setCallback` | `hardware/interfaces/camera/provider/2.4/ICameraProvider.hal` | 80 |
| `getCameraIdList` | 同上 | 121 |
| `getCameraDeviceInterface_V3_x` | 同上 | 187 |
| `ICameraDevice.open` | `hardware/interfaces/camera/device/3.2/ICameraDevice.hal` | 175 |
| `configureStreams` | `hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal` | 167 |
| `processCaptureResult` | `hardware/interfaces/camera/device/3.2/ICameraDeviceCallback.hal` | 36 |
| 基线 manifest 声明 2.6 | `device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml` | — |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
