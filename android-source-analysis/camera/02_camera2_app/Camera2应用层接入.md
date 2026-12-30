# Camera2 应用层接入（功能 02）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/core/java/android/hardware/camera2/CameraManager.java`、`CameraDevice.java`、`CameraCaptureSession.java`、`CaptureRequest.java`、`CameraCharacteristics.java`、`frameworks/base/media/java/android/media/ImageReader.java`、`SurfaceView.java`、`TextureView.java`。
> 一句话摘要：Camera2 的 App 侧接入是「枚举 → 查能力 → 打开 → 建会话 → 建请求 → 下发 → 收回调/取帧」七步；难点不在 API 调用，而在**线程归属、Surface 组合、请求模板与生命周期**四件事。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Camera2 是 Android 5.0 引入的相机 API，取代旧的 `android.hardware.Camera`。它把「相机」抽象成三个对象：

- **`CameraManager`**：系统服务门面，负责枚举、能力查询、打开、状态监听。
- **`CameraDevice`**：一台相机设备的句柄，负责创建会话和请求模板。
- **`CameraCaptureSession`**：一次「输入输出配置」的运行实例，负责持续下发请求。

三者关系：`CameraManager` 打开 `CameraDevice`，`CameraDevice` 创建 `CameraCaptureSession`，会话把 `CaptureRequest` 持续送到 HAL，HAL 通过 `CameraCaptureSession.CaptureCallback` 和输出 Surface 把结果送回来。

### 1.2 为什么（Why）——6 个设计要点

1. **异步打开，避免主线程阻塞**：`openCamera`（`CameraManager.java:825`）只发起连接，结果通过 `CameraDevice.StateCallback.onOpened`（`CameraDevice.java:1452`）回到调用方指定的 `Handler`。相机 HAL 上电可能几十到几百毫秒，同步打开会 ANR。
2. **会话是「输出组合」的冻结**：`createCaptureSession`（`CameraDevice.java:243`）一旦成功，输出 Surface 集合就固定；之后换分辨率/加录像 Surface 必须重建会话。这是 HAL 的流配置成本决定的，不是 API 设计偷懒。
3. **请求模板降低配置负担**：`TEMPLATE_PREVIEW`（`CameraDevice.java:78`）、`TEMPLATE_STILL_CAPTURE`（`:90`）、`TEMPLATE_RECORD`（`:104`）预置了 3A、目标 FPS、降噪等参数，App 只需在模板上改关键项。
4. **重复请求与单次请求分离**：预览用 `setRepeatingRequest`（`CameraCaptureSession.java:601`）持续出帧，拍照用 `capture`（`:363`）插队一次。两者共用同一个会话队列，避免频繁重建。
5. **帧数据走 Surface，不走回调拷贝**：相机把 buffer 直接写进 `Surface`（`SurfaceView`/`TextureView`/`ImageReader`/`MediaCodec` 输入），回调只传元数据。这样 4K 预览也不需要 App 每帧 memcpy。
6. **能力查询与打开解耦**：`getCameraCharacteristics`（`CameraManager.java:567`）在打开前就能拿到 `SCALER_STREAM_CONFIGURATION_MAP`、`LENS_FACING`（`CameraCharacteristics.java:1604`）等静态能力，App 可以先算流组合再打开。

### 1.3 怎么做（How）

一句话：**主线程只做 UI；相机调用放到带 Looper 的后台线程；用 `CameraManager` 枚举并查能力；`openCamera` 后在 `onOpened` 里创建输出 Surface 集合；`createCaptureSession` 成功后在 `onConfigured` 里 `setRepeatingRequest` 起预览；拍照时另建一个 `ImageReader` 作为 JPEG/YUV 输出，用 `capture` 下发单次请求**。详见第 2 章。

### 1.4 七步接入全景图

```mermaid
graph LR
    A["1 枚举 getCameraIdList"] --> B["2 查能力 getCameraCharacteristics"]
    B --> C["3 打开 openCamera"]
    C --> D["4 onOpened 组装 Surface"]
    D --> E["5 createCaptureSession"]
    E --> F["6 createCaptureRequest 与 setRepeatingRequest"]
    F --> G["7 CaptureCallback 与 ImageReader 取帧"]
```

**评述**：第 4 步和第 5 步是最容易出错的地方——Surface 必须在建会话前准备好，且会话一旦建立就不能随意增删输出。很多「预览黑屏」不是相机没开，而是 Surface 的生命周期早于/晚于会话。

### 1.5 Camera2 与 Camera3 不是一对并列 API

初学者最容易把 Camera2 和 Camera3 当成「两个版本的 App 接口」，实际完全不是一回事：

| 名称 | 所在层 | 本质 | 关键类/文件 |
|---|---|---|---|
| **Camera2** | App 进程 + cameraserver 客户端 | Java 相机 API（API2），App 用它下发请求 | `android.hardware.camera2.CameraManager/CameraDevice/CameraCaptureSession` |
| **Camera3** | cameraserver + HAL 进程 | HAL3 的设备实现与契约，框架用它驱动厂商 HAL | `Camera3Device`、`ICameraDeviceSession` |
| **Camera2Client** | cameraserver 的 API1 客户端 | 旧 `android.hardware.Camera`（API1）的实现类，名字有迷惑性 | `api1/Camera2Client.cpp:48` |
| **CameraDeviceClient** | cameraserver 的 API2 客户端 | Camera2 API 在服务端的 Binder 实现 | `api2/CameraDeviceClient.cpp:71` |

**两条入口，同一个终点**：

```mermaid
graph LR
    API1["android.hardware.Camera API1"]
    API2["android.hardware.camera2 API2"]
    CONNECT["CameraService::connect 行1589"]
    CONNECTDEV["CameraService::connectDevice 行1675"]
    C2C["Camera2Client api1 行48"]
    CDC["CameraDeviceClient api2 行71"]
    BASE["Camera2ClientBase 行29-30"]
    C3D["Camera3Device 行75"]
    HAL["HAL3 ICameraDeviceSession"]
    API1 --> CONNECT --> C2C --> BASE
    API2 --> CONNECTDEV --> CDC --> BASE
    BASE --> C3D --> HAL
```

**关键结论**：

1. **Camera2 是 App 接口，Camera3 是服务端 HAL3 实现**，两者不是「新老版本」关系。
2. **API1 和 API2 最终都落到 `Camera3Device`**。`Camera2ClientBase::initializeImpl`（`common/Camera2ClientBase.cpp:97`）按 `IPCTransport` 选择 `HidlCamera3Device`（`:118`）或 `AidlCamera3Device`（`:123`），与 App 用的是 API1 还是 API2 无关。
3. **`Camera2Client` 不是 Camera2 API 的客户端**，而是 API1 的兼容实现；真正的 Camera2 客户端叫 `CameraDeviceClient`。这是源码里最容易望文生义的一处命名。
4. App 侧只感知 Camera2；Camera3 的存在只影响「服务端如何把请求转成 HAL3 调用」，所以换 HIDL/AIDL、换 HAL 版本，App 代码通常不用改。

> 一句话记忆：**Camera2 是「你怎么调」，Camera3 是「服务端怎么把请求交给 HAL」；前者在 App，后者在 cameraserver。**

---

## 2. 核心代码剖析

### 2.1 知识点一：枚举相机与读取能力

```java
// frameworks/base/core/java/android/hardware/camera2/CameraManager.java 行 216-232、353-377、567（实测）
public String[] getCameraIdList() throws CameraAccessException {
    return CameraManagerGlobal.get().getCameraIdList();          // 行 217
}

public void registerAvailabilityCallback(@NonNull AvailabilityCallback callback,
        @NonNull Handler handler) {                              // 行 353
    CameraManagerGlobal.get().registerAvailabilityCallback(callback, handler);
}

public CameraCharacteristics getCameraCharacteristics(@NonNull String cameraId)
        throws CameraAccessException {                           // 行 567
    return CameraManagerGlobal.get().getCameraCharacteristics(cameraId);
}
```

```java
// frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java 行 1604、698（实测）
public static final Key<Integer> LENS_FACING = ...;              // 行 1604
public Set<String> getPhysicalCameraIds() {                      // 行 698
    return mProperties.getPhysicalCameraIds();
}
```

**描述**：`getCameraIdList` 返回的是「当前可见」的相机 id，顺序不保证稳定；`getCameraCharacteristics` 返回静态元数据，包含支持的输出尺寸、格式、3A 能力、物理相机 id 等。

**为什么先查能力**：`SCALER_STREAM_CONFIGURATION_MAP` 决定你能同时开几路、每路多大。如果不查就 `createCaptureSession`，HAL 会在配流阶段返回 `ERROR_STREAM_CONFIG`，错误发生在很远的地方，难排查。

```java
// 典型的能力筛选：找后视、支持 1080p 预览的相机
// 能力键定义：frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java 行 1604 / 698
CameraCharacteristics c = manager.getCameraCharacteristics(id);
Integer facing = c.get(CameraCharacteristics.LENS_FACING);
StreamConfigurationMap map = c.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
Size[] previewSizes = map.getOutputSizes(SurfaceTexture.class);
boolean isBack = facing != null && facing == CameraCharacteristics.LENS_FACING_BACK;
```

**表：常用能力键**

| 键 | 用途 | 备注 |
|---|---|---|
| `LENS_FACING` | 前/后/外接 | `CameraCharacteristics.java:1604` |
| `SCALER_STREAM_CONFIGURATION_MAP` | 支持的尺寸/格式/帧率 | 建会话前必查 |
| `CONTROL_AF_AVAILABLE_MODES` | 对焦能力 | 决定能否手动对焦 |
| `REQUEST_AVAILABLE_CAPABILITIES` | 逻辑多摄、RAW、深度等 | 多摄切换依赖 |
| `getPhysicalCameraIds()` | 逻辑相机下的物理 id | `CameraCharacteristics.java:698` |

### 2.2 知识点二：异步打开相机

```java
// frameworks/base/core/java/android/hardware/camera2/CameraManager.java 行 825-833（实测）
@RequiresPermission(android.Manifest.permission.CAMERA)
public void openCamera(@NonNull String cameraId,
        @NonNull final CameraDevice.StateCallback callback, @Nullable Handler handler)
        throws CameraAccessException {
    openCameraForUid(cameraId, callback, CameraDeviceImpl.checkAndWrapHandler(handler),
            USE_CALLING_UID);                                    // 行 829
}
```

```java
// frameworks/base/core/java/android/hardware/camera2/CameraDevice.java 行 1452-1470（实测）
public abstract static class StateCallback {
    public abstract void onOpened(@NonNull CameraDevice camera);  // 行 1452
    public void onClosed(@NonNull CameraDevice camera) { }        // 行 1465
    public abstract void onDisconnected(@NonNull CameraDevice camera);
    public abstract void onError(@NonNull CameraDevice camera, int error);
}
```

**描述**：`onOpened` 回调里拿到的 `CameraDevice` 才是可用的设备句柄；`onDisconnected` 表示被更高优先级客户端踢掉或 HAL 断开；`onError` 表示设备级错误，通常需要关闭重开。

**线程要点**：`handler` 决定回调线程。传 `null` 时使用当前线程的 Looper；在 UI 线程调用且传 `null`，回调就在 UI 线程。相机回调里不要做耗时操作，否则会堵住后续 `onCaptureCompleted`。

```mermaid
stateDiagram-v2
    [*] --> Opening: openCamera
    Opening --> Opened: onOpened
    Opening --> Error: onError
    Opened --> Disconnected: onDisconnected
    Opened --> Closed: close
    Disconnected --> [*]
    Closed --> [*]
```

### 2.3 知识点三：创建会话与输出组合

```java
// frameworks/base/core/java/android/hardware/camera2/CameraDevice.java 行 243-250（实测）
public abstract void createCaptureSession(@NonNull List<Surface> outputs,
        @NonNull CameraCaptureSession.StateCallback callback, @Nullable Handler handler)
        throws CameraAccessException;
```

```java
// frameworks/base/core/java/android/hardware/camera2/impl/CameraDeviceImpl.java 行 553-561（实测）
public void createCaptureSession(List<Surface> outputs,
        CameraCaptureSession.StateCallback callback, Handler handler) {
    List<OutputConfiguration> outConfigurations = new ArrayList<>(outputs.size());
    for (Surface surface : outputs) {
        outConfigurations.add(new OutputConfiguration(surface));
    }
    createCaptureSessionInternal(null, outConfigurations, callback,
            checkAndWrapHandler(handler), /*operatingMode*/ICameraDeviceUser.NORMAL_MODE, ...);
}
```

**描述**：`outputs` 是本次会话要用的所有输出 Surface。常见组合：

| 场景 | 输出 Surface | 说明 |
|---|---|---|
| 纯预览 | `SurfaceView`/`TextureView` 的 Surface | 最省资源 |
| 预览 + 拍照 | 预览 Surface + JPEG `ImageReader` | 拍照瞬间走另一路 |
| 预览 + 录像 | 预览 Surface + `MediaRecorder`/`MediaCodec` 输入 Surface | 编码器直收帧 |
| 预览 + YUV 分析 | 预览 Surface + YUV `ImageReader` | 算法/检测 |
| 双路录像 | 两路编码 Surface | 需 HAL 支持并发流 |

**关键约束**：
- 建会话前 Surface 必须已经 `isValid()`；`SurfaceView` 要等 `surfaceCreated`，`TextureView` 要等 `onSurfaceTextureAvailable`。
- 会话建立后不能直接加 Surface；要加输出必须 `createCaptureSession` 重建。
- `ImageReader` 的 `maxImages` 决定可同时持有的 `Image` 数量，太小会丢帧，太大会占内存。

### 2.4 知识点四：构建请求与选择模板

```java
// frameworks/base/core/java/android/hardware/camera2/CameraDevice.java 行 1211-1216（实测）
public abstract CaptureRequest.Builder createCaptureRequest(@RequestTemplate int templateType)
        throws CameraAccessException;

// frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java 行 1000（实测）
public CaptureRequest build() { ... }
```

**描述**：模板决定「起点参数」，不是最终参数。常见模板：

| 模板 | 常量 | 适用 |
|---|---|---|
| 预览 | `TEMPLATE_PREVIEW`（`CameraDevice.java:78`） | 持续低延迟出帧 |
| 拍照 | `TEMPLATE_STILL_CAPTURE`（`:90`） | 高画质、可能触发闪光 |
| 录像 | `TEMPLATE_RECORD`（`:104`） | 稳定帧率、EIS |
| 零延迟 | `TEMPLATE_ZERO_SHUTTER_LAG` | 需要 ZSL 时 |

构建请求的典型步骤：

```java
// frameworks/base/core/java/android/hardware/camera2/CameraDevice.java 行 1211（createCaptureRequest）
CaptureRequest.Builder builder = device.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
builder.addTarget(previewSurface);                       // 预览输出
builder.set(CaptureRequest.CONTROL_AE_MODE,
        CaptureRequest.CONTROL_AE_MODE_ON);               // 自动曝光
builder.set(CaptureRequest.CONTROL_AF_MODE,
        CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE);
CaptureRequest request = builder.build();
```

**表：3A 常用键（均在 `CaptureRequest.java` 实测）**

| 键 | 行号 | 用途 |
|---|---|---|
| `CONTROL_AE_MODE` | 1369 | 自动曝光模式 |
| `CONTROL_AE_EXPOSURE_COMPENSATION` | 1264 | 曝光补偿 |
| `CONTROL_AE_PRECAPTURE_TRIGGER` | 1555 | 预捕获触发（闪光前） |
| `CONTROL_AF_MODE` | 1598 | 对焦模式 |
| `CONTROL_AWB_MODE` | 1820 | 白平衡模式 |
| `SENSOR_EXPOSURE_TIME` | 3214 | 手动曝光时间 |
| `SENSOR_SENSITIVITY` | 3337 | 手动 ISO |

### 2.5 知识点五：下发重复请求与单次请求

```java
// frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java 行 363-370、601-607（实测）
public abstract int capture(@NonNull CaptureRequest request,
        @NonNull CaptureCallback listener, @Nullable Handler handler)
        throws CameraAccessException;                          // 行 363

public abstract int setRepeatingRequest(@NonNull CaptureRequest request,
        @NonNull CaptureCallback listener, @Nullable Handler handler)
        throws CameraAccessException;                          // 行 601
```

**描述**：`setRepeatingRequest` 会替换之前的重复请求，不是追加；`capture` 是单次插队，返回的 `requestId` 可用于在回调里匹配。两者共用会话队列，顺序由 HAL 的请求队列保证。

```java
// 预览 + 拍照的最小骨架
session.setRepeatingRequest(previewRequest, previewCallback, cameraHandler);

// 拍照：先在预览请求上保存一份，再切到 STILL_CAPTURE
CaptureRequest still = device.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE)
        .addTarget(jpegReader.getSurface())
        .build();
session.capture(still, stillCallback, cameraHandler);
```

**回调要点**：
- `onCaptureStarted`（`CameraCaptureSession.java:1231`）：快门时刻，可用于播放快门音/动画。
- `onCaptureProgressed`（`:1305`）：部分结果，3A 中间态。
- `onCaptureCompleted`（`:1334`）：完整元数据。
- `onCaptureFailed`（`:1363`）：本次失败，需检查 `CaptureFailure.getReason()`。

### 2.6 知识点六：三种输出目标

**（1）SurfaceView：最省资源的预览**

```java
// frameworks/base/core/java/android/view/SurfaceView.java 行 302（实测）
public SurfaceHolder getHolder() { ... }
```

`SurfaceView` 有独立 Surface，由 SurfaceFlinger 直接合成，相机可以零拷贝写入。缺点是层级/动画支持弱，且 `Surface` 在 `surfaceCreated` 前不可用。

**（2）TextureView：可变换的预览**

```java
// frameworks/base/core/java/android/view/TextureView.java 行 898（实测）
public void setSurfaceTextureListener(@Nullable SurfaceTextureListener listener) { ... }
```

`TextureView` 把相机帧作为 GL 纹理合成到 View 层级，支持旋转/缩放/透明度，但多一次 GPU 合成，功耗和延迟高于 `SurfaceView`。

**（3）ImageReader：拿帧做处理/编码**

```java
// frameworks/base/media/java/android/media/ImageReader.java 行 137-145、470、506、683（实测）
public static ImageReader newInstance(int width, int height, int format, int maxImages) {
    return new ImageReader(width, height, format, maxImages, ...);   // 行 137
}
public Surface getSurface() { ... }                                  // 行 470
public Image acquireLatestImage() { ... }                            // 行 506
public void setOnImageAvailableListener(OnImageAvailableListener listener, Handler handler) { ... } // 行 683
```

**表：三种输出对比**

| 目标 | 拷贝次数 | 延迟 | 适用 |
|---|---|---|---|
| SurfaceView | 0（直接合成） | 最低 | 预览、倒车影像 |
| TextureView | 1 次 GPU 合成 | 中 | 需要动画/变换的预览 |
| ImageReader | 1 次 CPU/GPU 可见 | 较高 | 算法分析、YUV、JPEG 保存 |
| MediaCodec Surface | 0（编码器直收） | 低 | 录像、推流 |

**ImageReader 使用纪律**：
1. `maxImages` 按「同时持有几帧」设，通常 2-3；设 1 容易在慢消费者下丢帧。
2. 每帧用完必须 `Image.close()`（`frameworks/base/media/java/android/media/Image.java:392`），否则 reader 会停止产出。
3. 只在 `onImageAvailable` 里 `acquireLatestImage`，不要在别的线程轮询。

### 2.7 知识点七：线程模型与生命周期

```java
// frameworks/base/core/java/android/hardware/camera2/impl/CameraDeviceImpl.java 行 2388（实测）
public static Executor checkAndWrapHandler(Handler handler) { ... }
```

**推荐线程模型**：

```mermaid
graph TD
    UI["主线程 只做 UI 与按钮"]
    CH["CameraHandlerThread 带 Looper"]
    CB["相机回调线程 与 CH 绑定"]
    WORK["处理线程 算法 编码 存盘"]
    UI -->|openCamera 传 CH| CH
    CH -->|onOpened 创建会话| CB
    CB -->|onImageAvailable| WORK
    WORK -->|Image.close| CB
```

**生命周期顺序**（必须严格）：

```text
onResume → openCamera → onOpened → 等 Surface 可用 → createCaptureSession
→ onConfigured → setRepeatingRequest → 使用
→ 页面离开 → stopRepeating → session.close → device.close → onClosed
```

**常见错误**：
- 在 `onPause` 只 `device.close()` 不 `session.close()`：会话泄漏，下次打开报 `ERROR_CAMERA_IN_USE`。
- 在 `onSurfaceTextureDestroyed` 里 return false：TextureView 的 SurfaceTexture 被系统回收，相机会话持有失效 Surface。
- 回调 Handler 用主线程：`onImageAvailable` 里做 JPEG 保存会卡 UI。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant App as App 主线程
    participant CM as CameraManager
    participant Dev as CameraDevice
    participant Ses as CameraCaptureSession
    participant IR as ImageReader
    participant HAL as Camera HAL
    App->>CM: getCameraIdList 行216
    App->>CM: getCameraCharacteristics 行567
    App->>CM: openCamera 行825
    CM-->>App: StateCallback.onOpened 行1452
    App->>IR: newInstance 行137
    App->>Dev: createCaptureSession 行243
    Dev-->>App: onConfigured
    App->>Dev: createCaptureRequest 行1211
    App->>Ses: setRepeatingRequest 行601
    Ses->>HAL: processCaptureRequest
    HAL-->>Ses: processCaptureResult
    Ses-->>App: onCaptureCompleted 行1334
    HAL-->>IR: 帧写入 Surface
    IR-->>App: onImageAvailable 行683
    App->>IR: acquireLatestImage 行506
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Camera2 打开相机的完整流程是什么？

**常考厂商**：华为 / 小米 / OPPO / 字节跳动
**考点**：七步主链
**答案**：
- `getCameraIdList`（`CameraManager.java:216`）枚举 → `getCameraCharacteristics`（`:567`）查能力。
- `openCamera`（`:825`）异步打开，回调 `StateCallback.onOpened`（`CameraDevice.java:1452`）。
- `createCaptureSession`（`CameraDevice.java:243`）绑定输出 Surface。
- `createCaptureRequest`（`:1211`）选模板 → `setRepeatingRequest`（`CameraCaptureSession.java:601`）起预览。
- **加分项**：打开是异步的，`onOpened` 之前不能建会话；`onDisconnected` 后必须重开。

### Q2. `SurfaceView` 和 `TextureView` 做预览怎么选？

**常考厂商**：小米 / vivo / 理想汽车
**考点**：输出目标权衡
**答案**：
- `SurfaceView.getHolder()`（`SurfaceView.java:302`）拿到的 Surface 由 SurfaceFlinger 独立合成，零拷贝、延迟低，适合倒车影像/全屏预览。
- `TextureView.setSurfaceTextureListener`（`TextureView.java:898`）走 GPU 纹理合成，支持变换/动画，但多一次合成开销。
- 车机倒车影像优先 `SurfaceView`；需要做缩放动画或叠加复杂 UI 时用 `TextureView`。
- **追问**：`SurfaceView` 在 `surfaceCreated` 前 Surface 无效，建会话会失败。

### Q3. 为什么预览要用 `setRepeatingRequest` 而不是循环 `capture`？

**常考厂商**：OPPO / 荣耀
**考点**：重复请求语义
**答案**：
- `setRepeatingRequest`（`CameraCaptureSession.java:601`）把请求设为会话的默认请求，HAL 在每个 vsync 自动复用，不需要 App 每帧下发。
- 循环 `capture`（`:363`）会不断插入单次请求，队列膨胀、功耗高，且容易与预览抢队列。
- 拍照时用 `capture` 插队一次，完成后自动回到 `setRepeatingRequest` 的请求。
- **加分项**：`setRepeatingRequest` 是替换不是追加，重复调用会覆盖上一个重复请求。

### Q4. `ImageReader` 的 `maxImages` 怎么设？设小了会怎样？

**常考厂商**：字节跳动 / 大疆
**考点**：Buffer 数量
**答案**：
- `newInstance`（`ImageReader.java:137`）的 `maxImages` 是「App 可同时持有的 Image 上限」。
- 设 1 时，App 未 `close` 当前帧前，相机不能再写下一帧，表现为掉帧/卡顿。
- 预览分析通常设 2-3；JPEG 拍照设 1-2 即可。
- **追问**：`acquireLatestImage`（`:506`）会丢弃旧帧只留最新，适合实时预览；`acquireNextImage`（`:618`）按顺序取，适合逐帧处理。

### Q5. 会话建立后还能加输出 Surface 吗？

**常考厂商**：华为 / 比亚迪
**考点**：会话不可变
**答案**：
- 不能。`createCaptureSession`（`CameraDevice.java:243`）一旦成功，输出集合固定；加输出必须关闭旧会话重建。
- 重建会触发 HAL `configureStreams`，有几百毫秒空窗，预览会黑一下。
- 工程上常见的做法是「一次建好所有可能用到的输出」：预览 + 录像 + YUV/JPEG，用请求的 target 切换，而不是频繁重建。
- **加分项**：`SessionConfiguration` 支持 `setSessionParameters`，但输出集合仍不可变。

### Q6. 相机回调应该放在哪个线程？

**常考厂商**：腾讯 / 美团
**考点**：线程模型
**答案**：
- `openCamera`/`createCaptureSession`/`setRepeatingRequest` 都接受 `Handler`，回调在该 Handler 的 Looper 线程执行。
- 推荐用独立的 `HandlerThread`，不要用主线程；`onImageAvailable` 里做算法/存盘会卡 UI。
- `CameraDeviceImpl.checkAndWrapHandler`（`CameraDeviceImpl.java:2388`）把 `null` Handler 转成当前线程的 Looper。
- **追问**：同一相机的回调是串行的，回调里阻塞会推迟后续 `onCaptureCompleted`。

### Q7. `TEMPLATE_PREVIEW` 和 `TEMPLATE_RECORD` 有什么区别？

**常考厂商**：小米 / 快手
**考点**：请求模板
**答案**：
- `TEMPLATE_PREVIEW`（`CameraDevice.java:78`）面向低延迟预览，3A 与降噪偏「快」。
- `TEMPLATE_RECORD`（`:104`）面向稳定帧率与视频画质，通常开启 EIS、固定帧率。
- `TEMPLATE_STILL_CAPTURE`（`:90`）面向高画质，可能触发闪光、降噪更强。
- **加分项**：模板只是起点，最终以 App `set` 的键为准；HAL 会用 `CONTROL_CAPTURE_INTENT` 判断用途。

### Q8. 拍照时为什么要先 `CONTROL_AE_PRECAPTURE_TRIGGER`？

**常考厂商**：OPPO / vivo
**考点**：3A 预捕获
**答案**：
- 闪光灯拍照需要先让 AE 稳定，否则闪光瞬间曝光不准。
- `CONTROL_AE_PRECAPTURE_TRIGGER`（`CaptureRequest.java:1555`）触发预捕获，等 `onCaptureCompleted` 里 `CONTROL_AE_STATE` 变为 `PRECAPTURE`/`CONVERGED` 后再发正式拍照请求。
- 不闪光的场景可以跳过预捕获，直接 `TEMPLATE_STILL_CAPTURE`。
- **追问**：预捕获本身也是一次 `capture`，会占用队列。

### Q9. 多摄手机里 `getCameraIdList` 返回的 id 为什么有逻辑相机和物理相机两套？

**常考厂商**：华为 / 小米 / 荣耀
**考点**：逻辑多摄
**答案**：
- 逻辑相机是一个「虚拟设备」，`getPhysicalCameraIds()`（`CameraCharacteristics.java:698`）返回它背后的物理相机 id。
- 物理相机可以单独打开，用于特定焦段/效果；逻辑相机由 HAL 自动切换。
- `REQUEST_AVAILABLE_CAPABILITIES` 里含 `LOGICAL_MULTI_CAMERA` 才支持。
- **加分项**：同时打开逻辑相机与它的物理相机会冲突，需要 `getConcurrentStreamingCameraIds` 判断组合。

### Q10. 相机预览黑屏，怎么定位？

**常考厂商**：字节跳动 / 比亚迪 / 大疆
**考点**：排障方法论
**答案**：
1. 看 `onOpened` 是否回调：没有则是打开失败，查权限/占用/`dumpsys media.camera`。
2. 看 `onConfigured` 是否回调：没有则是流配置不合法，查 `SCALER_STREAM_CONFIGURATION_MAP`。
3. 看 `onCaptureCompleted` 是否有结果：有结果但黑屏，查 Surface 是否有效、`SurfaceView` 是否 `surfaceCreated`。
4. 看 `logcat -s Camera3Device CameraService`：HAL 报错会在这里。
- **加分项**：`adb shell dumpsys media.camera` 能看到当前打开的客户端与流配置，比盲猜快。

---

## 5. 新手阅读指引

### 第 1 步：把三个对象的关系立起来

- **读什么**：本文 1.1 与 1.4 的七步图。
- **为什么读**：Camera2 的 API 很多，但核心只有 `CameraManager`、`CameraDevice`、`CameraCaptureSession` 三个对象。
- **答案要点**：
  1. `CameraManager` 管枚举与打开。
  2. `CameraDevice` 管会话与请求模板。
  3. `CameraCaptureSession` 管请求下发与结果回调。
- **自测问题**：`createCaptureRequest` 属于哪个对象？答案：`CameraDevice`。

### 第 2 步：读打开与回调

- **读什么**：`CameraManager.java` 行 825；`CameraDevice.java` 行 1452-1470。
- **为什么读**：打开是异步的，不理解回调顺序就会写出「onOpened 之前建会话」的崩溃。
- **答案要点**：
  1. `openCamera` 只是发起。
  2. `onOpened` 才拿到可用设备。
  3. `onDisconnected` 要重开。
- **自测问题**：`onError` 之后还能用同一个 `CameraDevice` 吗？答案：不能，必须关闭重开。

### 第 3 步：读会话与输出

- **读什么**：`CameraDevice.java` 行 243；`ImageReader.java` 行 137、470、506、683。
- **为什么读**：大部分「黑屏/丢帧」都出在输出 Surface 的组合与生命周期。
- **答案要点**：
  1. 建会话前 Surface 必须有效。
  2. 会话建立后输出集合不可变。
  3. `Image` 必须 `close`。
- **自测问题**：`maxImages=1` 会怎样？答案：慢消费者场景下丢帧/卡顿。

### 第 4 步：动手验证

```bash
# 看相机服务状态
adb shell dumpsys media.camera | head -60

# 看 App 是否拿到相机
adb logcat -s CameraManager CameraDeviceImpl CameraCaptureSessionImpl

# 看 HAL 配流与请求
adb logcat -s Camera3Device Camera3OutputStream
```

**观察点**：`Camera3Device` 的日志会打印 `configureStreams` 的流数量与格式；如果这里报 `ERROR_STREAM_CONFIG`，回到能力查询检查尺寸/格式。

---

## 6. 边界说明

**深入分析**：
- `CameraDeviceImpl` 内部如何把 Java 请求转成 `ICameraDeviceUser` 调用，见 03 篇与 04 篇。
- Buffer 如何从 HAL 回到 `ImageReader`，见 07 篇。

**简要说明**：
- CameraX 是 Jetpack 封装，最终仍落到 Camera2；本文只讲 Camera2 原生 API。
- 厂商私有 Tag / 私有能力（如车机的鱼眼矫正）不在 AOSP 公开接口内，需查厂商文档。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    APP["Camera2 App"]
    APP --> CM["CameraManager"]
    APP --> DEV["CameraDevice"]
    APP --> SES["CameraCaptureSession"]
    APP --> IR["ImageReader"]
    APP --> SV["SurfaceView 与 TextureView"]
    APP --> MC["MediaCodec 与 MediaRecorder"]
    APP --> CS["cameraserver"]
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| CameraManager | 枚举、能力、打开、监听 | `CameraManager.java` | 系统服务门面 |
| CameraDevice | 会话、请求模板 | `CameraDevice.java` | 设备句柄 |
| CameraCaptureSession | 请求下发、回调 | `CameraCaptureSession.java` | 运行实例 |
| ImageReader | 帧输出 | `ImageReader.java` | YUV/JPEG 取帧 |
| SurfaceView/TextureView | 预览输出 | `SurfaceView.java:302`、`TextureView.java:898` | 显示 |
| MediaCodec/MediaRecorder | 编码输出 | `MediaCodec.java:2308`、`MediaRecorder.java:221` | 录像/推流 |
| cameraserver | Binder 服务 | `CameraService.cpp` | 权限、仲裁、HAL 转发 |

### 7.3 逐模块业务说明

**CameraManager**：App 唯一需要直接持有的系统服务门面。它把 `getCameraIdList`、`getCameraCharacteristics`、`openCamera` 转成 `CameraManagerGlobal` 的 Binder 调用。

**CameraDevice**：一台相机的句柄。它不持有帧数据，只负责「创建会话」和「创建请求」。关闭设备会释放 HAL session。

**CameraCaptureSession**：真正跑起来的会话。它持有输出 Surface 集合，维护重复请求与单次请求队列。会话关闭后，所有请求作废。

**ImageReader**：App 侧最常用的「拿帧」入口。它本质是一个 BufferQueue 消费者，相机是生产者；`acquireLatestImage` 拿的是最新可用帧。

**SurfaceView/TextureView**：预览的两种显示载体。前者独立 Surface、零拷贝；后者走 GPU 合成、可变换。

**MediaCodec/MediaRecorder**：录像消费者。相机帧直接写入编码器输入 Surface，App 不碰 YUV。

**cameraserver**：所有请求的最终目的地。App 侧的 `CameraDeviceImpl` 只是它的 Binder 代理。

---

## 8. 教学专家补充

### 8.1 易错点

1. **在 `onOpened` 之前建会话**：必然抛 `IllegalStateException`。必须等回调。
2. **`ImageReader` 忘记 `close`**：reader 停止产出，表现为「预览正常但分析帧不再来」。
3. **用主线程 Handler 收 `onImageAvailable`**：保存 JPEG 会卡 UI，严重时 ANR。
4. **频繁重建会话**：每次重建都有几百毫秒黑屏，工程上应一次建好所有输出。
5. **`SurfaceView` 未 `surfaceCreated` 就建会话**：Surface 无效，配流失败。

### 8.2 调试入口

```bash
adb shell dumpsys media.camera
adb logcat -s CameraManager CameraDeviceImpl CameraCaptureSessionImpl Camera3Device
adb shell cmd media.camera help   # 部分基线提供
```

### 8.3 版本差异

- Android 13 的 `CameraDevice.createCaptureSession` 仍以 `List<Surface>` 为主，`SessionConfiguration` 是补充；Android 14 之后更强调 `SessionConfiguration` 与 `OutputConfiguration`。
- `CameraCharacteristics.getPhysicalCameraIds`（`:698`）在 Android 9 之后才有；更早版本只能用逻辑相机。
- `ImageReader.newInstance` 的 `usage` 重载在 Android 10 之后更常用，用于指定 `USAGE_VIDEO_ENCODE` 等。

### 8.4 面试陷阱

- **陷阱**：「`setRepeatingRequest` 可以叠加多个请求」。正确回答：它是替换，多个重复请求只有最后一个生效。
- **陷阱**：「`TextureView` 比 `SurfaceView` 性能好」。正确回答：`SurfaceView` 零拷贝更低延迟，`TextureView` 胜在可变换。
- **高分思路**：把「能力查询 → 流组合 → 会话 → 请求 → 回调」串成一条线，并指出每步的失败表现。

### 8.5 与其他专题的衔接

- 服务端如何接收这些调用：见 03 篇《CameraService 与相机服务》。
- HAL 如何配流与回帧：见 04 篇《Camera HAL3 与 Provider 接入》。
- 帧数据链路：见 07 篇《数据流与 Buffer 管理》。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读会」变成「讲得出」：先用 ZPD 判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Android 四大组件、异步回调、Surface 与窗口的基本概念 | 不看本文能说出「为什么打开相机不能同步等结果」 | 答不出先补 `Handler`/`Looper` 基础；否则直接进入 1.1 三对象 |
| 最近发展区（借力可学会） | 七步接入主链、`Camera2` 与 `Camera3` 不是并列 API、会话输出不可变、`ImageReader` 取帧纪律、线程归属 | 借助 2.1-2.7 代码锚点，能复述「枚举 → 能力 → 打开 → 建会话 → 请求 → 回调」并指出每步失败表现 | 先看 1.4/2.3/2.5 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | `CameraDeviceImpl` 内部 Binder 编解码细节、CameraX 封装、厂商私有 Tag/能力 | 知道它们属于服务端实现、Jetpack 封装与厂商扩展边界即可 | 读第 6 章边界说明；服务端见 03 篇，HAL 见 04 篇 |

**先行组织者（读前 30 秒）**：把 Camera2 想成「点菜吃饭」——`CameraManager` 是前台（查菜单、排号），`CameraDevice` 是包间（定桌、点菜模板），`CameraCaptureSession` 是正在运转的厨房订单流（重复订单 + 插单），`Surface` 是上菜的盘子（预览盘、拍照盘、录像盘），`CaptureCallback` 只是服务员回报「这道菜做好了」。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `CameraManager.java` 行 825 的 `openCamera` 与 `CameraDevice.java` 行 1452 的 `StateCallback.onOpened`：异步打开，回调到才可用。
2. `CameraDevice.java` 行 243 的 `createCaptureSession`：输出 Surface 集合一次冻结，后续增删只能重建。
3. `CameraCaptureSession.java` 行 601 的 `setRepeatingRequest` 与行 363 的 `capture`：持续预览与单次拍照分两条路。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Surface、HAL、Buffer 这些词，把「写一个相机 App 要按什么顺序做什么」讲明白。

**我的 30 秒人话版**：
> 相机 App 就像去照相馆：先看店里有哪些相机（枚举）、问清每台能拍多大（查能力），再取号开一台（异步打开，等叫号）。开门后要把「照片往哪送」的盘子摆好才能开拍——一个盘子看画面，一个盘子存照片。摆好之后，让相机一直按同一个要求拍给预览用，要拍照时单独插一句「用最高画质拍一张」。过程中相机可能被别人抢走或出错，App 要随时准备重来。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么「取号」要等叫号 | `CameraManager.java` 行 825 `openCamera` 只是发起，`onOpened` 在 `CameraDevice.java` 行 1452（2.2 节） | 硬件事先不知道要多久，同步等会卡死界面，所以回调式打开 |
| 「盘子」为什么不能后加 | `createCaptureSession`（`CameraDevice.java` 行 243）成功后输出集合固定，加的代价是重建会话（2.3 节） | 盘子组合要在开拍前一次定好，改组合就要重新配置整条流 |
| 一直拍和拍一张差在哪 | `setRepeatingRequest` 行 601 是替换语义，`capture` 行 363 是插队一次（2.5 节） | 预览用「持续指令」，拍照用「单次插单」，两者共用同一条队列 |
| 为什么存照片会卡、会丢帧 | `ImageReader` 的 `maxImages` 决定可同时持有的帧数，`Image.close()`（`Image.java:392`）不调用会停产出（2.6 节） | 盘子数量有限，不还盘子相机就无法往盘子里放下一张 |

**本轮过关标准**：合上文档，能用「前台 + 包间 + 订单流 + 盘子」讲清七步主链，并说出「预览黑屏先分三段查：没 opened、没 configured、还是 Surface 无效」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`Camera2` 和 `Camera3` 是「新老两版 App API」吗？
   - **答**：不是。`Camera2` 是 App 进程的 Java 接口，`Camera3` 是 cameraserver 里驱动 HAL3 的设备实现与契约（`Camera3Device`、`ICameraDeviceSession`）；API1 用 `Camera2Client`（`api1/Camera2Client.cpp:48`）、API2 用 `CameraDeviceClient`（`api2/CameraDeviceClient.cpp:71`），最终都汇入 `Camera2ClientBase`（`Camera2ClientBase.cpp:97`）再落到 `Camera3Device`。
   - **源码证据**：1.5 节四对象对照表；2.5 节 `initializeImpl` 按 `IPCTransport` 分支。
2. **追问**：会话建立后想加录像输出，直接 `setRepeatingRequest` 里换个 target 行不行？
   - **答**：不行。未加入 `outputs` 的 Surface 不在会话配置里；`createCaptureSession`（行 243）输出集合固定，必须关闭旧会话重建（Q5），工程上应「一次建好所有可能输出，用 target 切换」。
   - **源码证据**：2.3 节关键约束；Q5；`CameraDeviceImpl.java` 行 553-561。
3. **追问**：为什么拍照不能循环调 `capture` 代替 `setRepeatingRequest`？
   - **答**：`setRepeatingRequest`（行 601）是会话默认请求，HAL 按 vsync 自动复用；循环 `capture`（行 363）会不断插单、队列膨胀、功耗高，并和预览抢队列；拍照时用 `capture` 插队一次，完成后自动回到重复请求（Q3）。
   - **源码证据**：2.5 节代码段与回调要点。
4. **追问**：`openCamera` 的回调 Handler 传 `null` 会怎样？
   - **答**：`CameraDeviceImpl.checkAndWrapHandler`（`CameraDeviceImpl.java:2388`）把 `null` 转成当前线程 Looper；在 UI 线程传 `null`，回调就在 UI 线程，耗时操作会堵住后续回调甚至 ANR。
   - **源码证据**：2.2 节线程要点；Q6；1.2 节第 1 点。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`setRepeatingRequest` 可以叠加多个重复请求」→ 错。它是替换语义，只有最后一个生效（8.4 节、2.5 节、Q3）。
- **反例 2**：「`TextureView` 比 `SurfaceView` 性能好」→ 错。`SurfaceView.getHolder()`（`SurfaceView.java:302`）的 Surface 独立合成、零拷贝、延迟最低；`TextureView`（`TextureView.java:898`）多一次 GPU 合成，胜在可变换与动画（2.6 节、Q2）。
- **反例 3**：「`onOpened` 前可以先建会话，反正设备快好了」→ 错。必然抛 `IllegalStateException`，必须等回调（8.1 节第 1 条）。
- **反例 4**：「`ImageReader` 设 `maxImages=1` 只是省内存」→ 错。慢消费者未 `close` 前相机不能写下一帧，表现为掉帧/卡顿；预览分析通常设 2-3（2.6 节、Q4）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「打开相机、创建会话」，说不出行 825 / 243 / 601 三个锚点 → 回看 2.2、2.3、2.5。
2. 把 `Camera2Client` 当成 Camera2 API 的服务端实现 → 回看 1.5 节。
3. 说不出 `ImageReader` 不 `close` 的后果，或分不清 `acquireLatestImage`（`:506`）与 `acquireNextImage`（`:618`）→ 回看 2.6 节与 Q4。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把「异步打开 → 冻结配置 → 持续/单次请求」的框架迁移到录像、推流等场景。

**三句话压缩版**：
1. **是什么**：Camera2 接入是 `CameraManager`（枚举/打开）、`CameraDevice`（会话/模板）、`CameraCaptureSession`（请求/回调）三对象的七步主链，帧数据走 Surface 不走回调拷贝。
2. **怎么走**：`getCameraIdList` 行 216 → `getCameraCharacteristics` 行 567 → `openCamera` 行 825 → `onOpened` 行 1452 → 等 Surface 有效 → `createCaptureSession` 行 243 → `createCaptureRequest` 行 1211 → `setRepeatingRequest` 行 601 / `capture` 行 363 → `onCaptureCompleted` 行 1334 与 `onImageAvailable` 行 683。
3. **为什么/边界**：异步避免 ANR、会话冻结输出是 HAL 配流成本、重复/单次分离省队列、`Image.close()` 是 buffer 归还；`CameraDeviceImpl` 内部编解码与 CameraX 封装属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 横轴七步：枚举 216 → 能力 567 → 打开 825 → onOpened 1452 → 建会话 243 → 请求 1211/601 → 回调 1334；下方挂三条输出：`SurfaceView`（零拷贝）、`TextureView`（GPU 合成）、`ImageReader`（`newInstance` 137 / `acquireLatestImage` 506 / `close` 392）；最左标「API1 `connect` 1589 / API2 `connectDevice` 1675 都汇入 `Camera2ClientBase` 97」。

**迁移题（换场景仍用同一框架）**：
- 问题：把「预览 + 录像」会话改造为带 YUV 分析的多路输出，如何在不丢帧的前提下调整？
- 参考思路：一次 `createCaptureSession` 同时挂预览 Surface、编码 Surface、YUV `ImageReader`；`maxImages` 按持有帧数设 2-3；分析线程独立，`onImageAvailable`（`ImageReader.java:683`）里只 `acquireLatestImage` 并尽快 `close`；用请求 `addTarget` 切换输出，避免重建会话。
- **参考思路的正确性提示**：具体 HAL 是否支持多路并发流需查 `SCALER_STREAM_CONFIGURATION_MAP`，本文只给机制路径。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出七步时间轴并标出行 825 / 1452 / 243 / 601 / 1334。
2. 解释「预览正常但 `ImageReader` 不再回调」的三个可能原因，并指出各自回看章节。
3. 给定「页面返回后再次打开报 `ERROR_CAMERA_IN_USE`」，按「会话是否 close → 设备是否 close → 仲裁日志」给出排查顺序。

**回到原文补课路径**：
- 三对象与七步：回看 1.1、1.4、1.5 节。
- 打开/会话/请求：回看 2.2-2.5 与 Q1、Q3、Q5。
- 输出与线程：回看 2.6、2.7 与 Q2、Q4、Q6。
- 排障与边界：回看 8.1、8.2、Q10；服务端见 03 篇，数据流见 07 篇。

---

> 本文行号均来自基线源码树实测；不同基线可能存在偏移，请以本机源码为准。
> 反馈与勘误：lzxDchaser@126.com

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
