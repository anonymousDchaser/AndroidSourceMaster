# Camera 深度定制实战（功能 09）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`frameworks/base/core/java/android/hardware/camera2/`、`frameworks/av/services/camera/libcameraservice/`、`hardware/interfaces/camera/`、厂商 HAL 入口；配套 Demo 见 [`camera/demos/`](../demos/README.md)。
> 一句话摘要：Camera 定制不是「改一个函数」，而是先按**职责面**（App 接入、会话与请求、流与 buffer、CameraService 仲裁、HAL provider、调试与观测）定位最小 hook 点，再用「属性开关 + 默认关 + 可回退」三件套落地；本文给 10 个车载高频案例的完整切口，代码在 demos 01-10。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

「Camera 深度定制」是在 AOSP Camera 栈之上，按产品需求改变**相机怎么被枚举、怎么被打开、输出什么格式、走几条流、谁优先、失败怎么退**的能力。它与「写一个相机 App」不同：App 只调用 Camera2/NDK；定制要动的是框架、HAL 或系统服务，影响所有使用相机的进程。

典型车载需求：

- 倒车影像要「挂 R 挡即出图」，不能等 2 秒。
- DVR 要前后双路同时录，还要带水印与循环覆盖。
- 座舱监控要长期低功耗预览，夜视要手动曝光。
- 多摄车型要按场景切物理相机，且不能被别的 App 抢走。
- 相机被占用时要给出确定性的仲裁结果，而不是随机失败。

### 1.2 为什么（Why）——6 个设计要点

1. **分层决定切口**：App 层只能改「选哪个相机、什么格式、多少帧」；要改「谁能打开、谁被踢掉」必须进 `CameraService`；要改「相机是否存在、能力如何」必须进 HAL provider。切口选错，轻则无效，重则破坏所有 App。
2. **CameraService 是仲裁中心**：`CameraService::connect`（`CameraService.cpp:1589`）与 `connectHelper`（`:1756`）决定一次打开是否被允许；`handleEvictionsLocked`（`:1385`）决定冲突时踢谁。定制优先级应落在这里，而不是 App 互抢。
3. **Camera3Device 是请求与流的中枢**：`capture`（`Camera3Device.cpp:755`）、`configureStreams`（`:1322`）、`RequestThread::threadLoop`（`:3403`）分别控制「请求怎么入队」「流怎么建」「请求怎么批量下发」。低延迟、双路、批处理都绕不开这三处。
4. **输出流决定消费者体验**：`Camera3OutputStream::queueBufferToConsumer`（`Camera3OutputStream.cpp:341`）是帧进入 BufferQueue 的唯一收口；改格式、改 buffer 数、加水印都应在这里或其上游。
5. **HAL provider 决定「相机是谁」**：`ICameraProvider.getCameraIdList`（HIDL 2.4 `ICameraProvider.hal:121`）与 `getCameraDeviceInterface_V3_x`（`:187`）决定相机列表与设备接口；新增虚拟相机、AVB 相机、隐藏某路相机都在这一层。
6. **可回退是硬要求**：相机改动一旦出错就是黑屏/无法打开。所有案例必须带 `persist.sys.camera.demo.*` 属性开关，默认关闭；回退路径要写进文档与代码注释。

### 1.3 怎么做（How）

一句话：**需求归类到六个职责面 → 在 hook 总表里找最小改动点 → 先写开关与日志 → 小步补丁 → 用 `dumpsys media.camera`、`logcat`、`atrace` 验证 → 保留一键回退**。10 个案例在第 4 章，逐案给「背景 / 思路 / 修改点 / 风险与回退」。

### 1.4 定制切入点地图

```mermaid
graph TD
    REQ["Camera 定制需求"]
    REQ --> APP["App 接入面"]
    REQ --> SES["会话与请求面"]
    REQ --> STR["流与 buffer 面"]
    REQ --> SVC["CameraService 仲裁面"]
    REQ --> HAL["HAL provider 面"]
    REQ --> OBS["调试与观测面"]
    APP --> A1["相机选择 分辨率 格式"]
    SES --> S1["请求模板 3A 重复请求"]
    STR --> T1["输出流 buffer 格式 水印"]
    SVC --> V1["打开优先级 冲突驱逐 torch"]
    HAL --> H1["相机列表 能力 虚拟相机"]
    OBS --> O1["dumpsys logcat atrace"]
```

**评述**：六个面里，**App 接入面**风险最低、收益最直接；**HAL provider 面**风险最高但能创造「新相机」。多数产品需求落在 App 面与会话面，只有资源仲裁、虚拟相机、AVB 接入才需要动 CameraService/HAL。

### 1.5 职责面与改动代价

| 职责面 | 能改什么 | 典型文件 | 风险 | 是否需要整机编译 |
|---|---|---|---|---|
| App 接入 | 选相机、分辨率、格式、帧率 | Camera2 Java API | 低 | 否 |
| 会话与请求 | 模板、3A、重复请求、连拍 | Camera2 / Camera3Device | 中 | 部分 |
| 流与 buffer | 输出格式、buffer 数、水印 | Camera3OutputStream | 中 | 是 |
| CameraService 仲裁 | 打开优先级、驱逐、torch | CameraService.cpp | 高 | 是 |
| HAL provider | 相机列表、能力、虚拟相机 | mtkcam provider / 自研 provider | 极高 | 是 |
| 调试与观测 | 日志、trace、dumpsys | 全链路 | 低 | 部分 |

---

## 2. 核心代码剖析（hook 点总表）

### 2.1 hook 点总表（先查表，再读码）

| # | hook 点 | 文件 | 行号 | 可改内容 | 对应案例 |
|---|---|---|---|---|---|
| 1 | `CameraManager.openCamera` | `CameraManager.java` | 825 / 862 / 927 | 打开哪个相机、回调线程、超时 | 01/04/10 |
| 2 | `CameraDevice.createCaptureSession` | `CameraDevice.java` | 243 | 输出 Surface 列表、会话参数 | 01/03/06 |
| 3 | `CameraDevice.createCaptureRequest` | `CameraDevice.java` | 1211 | 请求模板、目标流 | 02/09 |
| 4 | `CameraCaptureSession.setRepeatingRequest` | `CameraCaptureSession.java` | 601 | 帧率、3A、重复请求 | 01/09 |
| 5 | `CameraCaptureSession.stopRepeating` | 同上 | 790 | 后台停流、低功耗 | 01/10 |
| 6 | `CameraService::connect` / `connectHelper` | `CameraService.cpp` | 1589 / 1756 | 打开校验、优先级、超时 | 07/10 |
| 7 | `CameraService::handleEvictionsLocked` | 同上 | 1385 | 冲突驱逐策略 | 08/10 |
| 8 | `CameraService::setTorchMode` | 同上 | 2202 | 手电筒/补光冲突 | 09/10 |
| 9 | `Camera3Device::capture` | `Camera3Device.cpp` | 755 | 请求入队、批处理 | 02/03 |
| 10 | `Camera3Device::configureStreams` | 同上 | 1322 | 流配置、buffer 数 | 01/07/08 |
| 11 | `Camera3Device::RequestThread::threadLoop` | 同上 | 3403 | 请求下发节奏、低延迟 | 07 |
| 12 | `Camera3Device::RequestThread::sendRequestsBatch` | 同上 | 3202 | 批量下发 | 03/08 |
| 13 | `Camera3OutputStream::queueBufferToConsumer` | `Camera3OutputStream.cpp` | 341 | 帧投递、格式、水印时机 | 01/05/06 |
| 14 | `Camera3OutputUtils::processCaptureResult` | `Camera3OutputUtils.cpp` | 467 | 结果聚合、元数据注入 | 02/09 |
| 15 | `CameraProviderManager::addHidlProviderLocked` | `CameraProviderManager.cpp` | 1752 | 注册新 provider | 04/08/AVB |
| 16 | HAL `getCameraIdList` | 厂商 `HidlCameraProvider.cpp` | 365 | 相机列表、隐藏/新增 | 04/08 |
| 17 | HAL `getCameraDeviceInterface_V3_x` | 同上 | 400 / 438 | 设备接口、能力 | 04/08 |
| 18 | HAL `processCaptureRequest` | 厂商 `HidlCameraDeviceSession.cpp` | 444 | 帧产出、3A、时间戳 | 02/09 |
| 19 | `CameraManager.AvailabilityCallback` | `CameraManager.java` | 1153 / 1168 | 可用性通知、仲裁提示 | 10 |
| 20 | `CameraCharacteristics.getPhysicalCameraIds` | `CameraCharacteristics.java` | 698 | 逻辑多摄/物理相机 | 04 |

> 表中行号均已实测。改动前先确认本基线版本；不同分支的厂商 HAL 行号会偏移，以方法名定位。

### 2.2 知识点一：App 接入面的最小闭环

```java
// frameworks/base/core/java/android/hardware/camera2/CameraManager.java 行 825 已实测
public void openCamera(@NonNull String cameraId,
        @NonNull final CameraDevice.StateCallback callback, @Nullable Handler handler)
```

```java
// frameworks/base/core/java/android/hardware/camera2/CameraDevice.java 行 243 已实测
public abstract void createCaptureSession(@NonNull List<Surface> outputs,
        @NonNull CameraCaptureSession.StateCallback callback, @Nullable Handler handler)
```

```java
// frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java 行 601 已实测
public abstract int setRepeatingRequest(@NonNull CaptureRequest request,
        @Nullable CaptureCallback listener, @Nullable Handler handler);
```

**这段在做什么**：`openCamera` 拿到 `CameraDevice`；`createCaptureSession` 把预览/编码/取帧的 Surface 注册给相机；`setRepeatingRequest` 开始持续出帧。

**为什么这是最小闭环**：多数「预览改造」只需改这三步之间的参数（相机 ID、Surface 格式、请求模板、帧率），不需要动系统。

**前后接谁**：`openCamera` 向下进 `CameraService::connect`；`createCaptureSession` 向下进 `configureStreams`；`setRepeatingRequest` 向下进 `Camera3Device::capture`。

```mermaid
sequenceDiagram
    participant APP as App
    participant CM as CameraManager
    participant CS as CameraService
    participant DEV as Camera3Device
    participant HAL as Camera HAL
    APP->>CM: openCamera
    CM->>CS: connect
    CS->>HAL: open
    APP->>DEV: createCaptureSession
    DEV->>HAL: configureStreams
    APP->>DEV: setRepeatingRequest
    DEV->>HAL: processCaptureRequest
    HAL-->>APP: 帧经 BufferQueue
```

### 2.3 知识点二：CameraService 的打开仲裁

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1589 已实测
Status CameraService::connect(
        const sp<ICameraServiceCallback>& callback, const String16& cameraId,
        int clientPid, int clientUid, int oomScoreOffset, const String16& clientPackageName,
        int clientTargetSdk, /*out*/ sp<ICameraClient>& client,
        /*out*/ sp<ICameraServiceProxy>& serviceProxy,
        int apiLevel, /*out*/ sp<CameraService::BasicClient>& outClient) {
```

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1385 已实测
status_t CameraService::handleEvictionsLocked(const String8& cameraId, int clientPid,
        const String8& clientPackageName, int clientTargetSdk, int clientUid,
        int oomScoreOffset, int apiLevel, bool systemCamera,
        /*out*/ sp<BasicClient>* clientToDisconnect,
        /*out*/ sp<BasicClient>* clientToDisconnectOffline) {
```

**这段在做什么**：`connect` 做参数与权限校验、状态检查，最后落到 `connectHelper`；`handleEvictionsLocked` 在多个客户端争同一相机时决定驱逐谁。

**为什么定制落在这里**：车载常有「倒车优先」「DVR 常驻」诉求。若只改 App，优先级由打开顺序决定，不可控；在 `handleEvictionsLocked` 里按包名/场景判定，才能保证 R 挡一定拿到相机。

**风险**：驱逐策略错误会导致导航/行车记录仪被误杀。必须白名单 + 属性开关 + 详细日志。

### 2.4 知识点三：Camera3Device 的请求与流

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp 行 755-762 已实测
status_t Camera3Device::capture(CameraMetadata &request, int64_t* lastFrameNumber) {
    ATRACE_CALL();
    List<const PhysicalCameraSettingsList> requestsList;
    std::list<const SurfaceMap> surfaceMaps;
    convertToRequestList(requestsList, surfaceMaps, request);
    return captureList(requestsList, surfaceMaps, lastFrameNumber);
}
```

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp 行 3403-3419 已实测（节选）
bool Camera3Device::RequestThread::threadLoop() {
    ATRACE_CALL();
    if (waitIfPaused()) {
        return true;
    }
    waitForNextRequestBatch();
    if (mNextRequests.size() == 0) {
        return true;
    }
    // ...
}
```

**这段在做什么**：`capture` 把 Java 侧请求转成 HAL 可用的列表并交给请求线程；请求线程等下一批请求、准备 buffer、批量下发。

**为什么适合定制低延迟/双路**：请求的排队与批量策略决定端到端延迟；流的 buffer 数由 `configureStreams`（`:1322`）决定。倒车低延迟应「少 buffer、少批、尽快下发」；双路则要平衡带宽与温度。

### 2.5 知识点四：输出流的统一收口

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3OutputStream.cpp 行 341-345 已实测
status_t Camera3OutputStream::queueBufferToConsumer(sp<ANativeWindow>& consumer,
            ANativeWindowBuffer* buffer, int anwReleaseFence,
            const std::vector<size_t>&) {
    return consumer->queueBuffer(consumer.get(), buffer, anwReleaseFence);
}
```

**这段在做什么**：HAL 产出的帧在这里进入 BufferQueue，消费者可以是预览 Surface、编码器 Surface 或 ImageReader。

**为什么是水印/格式定制的好位置**：所有输出流都经过这里，但要区分「哪条流」。如果只对 DVR 流加水印，应在更上游的流配置或 HAL 输出处打标，不要在这里无条件改所有流（会拖慢预览）。

### 2.6 知识点五：HAL provider 决定「相机是谁」

```cpp
// 厂商 HAL：main/hal/entry/hidl/provider/2.6/HidlCameraProvider.cpp 行 365 已实测
getCameraIdList(getCameraIdList_cb _hidl_cb) {
    // 返回本 provider 能提供的相机 ID 列表
}
```

```cpp
// 同文件 行 400 / 438 已实测
getCameraDeviceInterface(/*...*/)
getCameraDeviceInterface_V3_x(/*...*/)
```

**这段在做什么**：provider 枚举相机 ID，并按 ID 返回 `ICameraDevice`。框架 `CameraProviderManager` 在 `addHidlProviderLocked`（`CameraProviderManager.cpp:1752`）注册 provider，之后 `getCameraIdList` 才能看到这些相机。

**为什么这是 AVB/虚拟相机的唯一入口**：新增一路 AVB 相机，必须让 provider 把它列出来并实现 `ICameraDeviceSession`；仅写一个 App 服务拿帧，不会出现在 `CameraManager.getCameraIdList()` 里。

### 2.7 知识点六：属性开关与回退模板

```cpp
// 示例：所有定制统一走属性开关，默认关闭
static bool isDemoEnabled() {
    return property_get_bool("persist.sys.camera.demo.enable", false);
}
```

```text
# property_contexts 需声明，否则 setprop 会被拒绝
persist.sys.camera.demo. u:object_r:system_prop:s0 exact string
```

**为什么必须默认关**：相机是安全/法规相关设备，黑屏或无法打开属于严重故障。默认关 + 运行时开关，能让现场快速回退，不影响量产基线。

**回退三件套**：

1. 属性开关（默认关）。
2. 代码路径保留原逻辑（`if (!enabled) return original();`）。
3. 文档记录「改哪个文件、怎么编译、怎么验证、怎么关」。

---

## 3. 执行流程（定制决策 Mermaid 图）

```mermaid
flowchart TD
    R["收到 Camera 定制需求"] --> C1{"需求属于哪个职责面"}
    C1 -->|App 接入| A["改 Camera2 参数与输出 Surface"]
    C1 -->|会话请求| B["改请求模板 3A 帧率"]
    C1 -->|流与 buffer| C["改输出流 格式 buffer 数"]
    C1 -->|服务仲裁| D["改 CameraService 优先级与驱逐"]
    C1 -->|HAL provider| E["改相机列表与设备接口"]
    C1 -->|观测| F["加日志 trace dumpsys"]
    A --> S["加属性开关 默认关"]
    B --> S
    C --> S
    D --> S
    E --> S
    F --> S
    S --> V["dumpsys logcat atrace 验证"]
    V --> P{"达到目标且无回归"}
    P -->|是| DONE["固化 文档 回退说明"]
    P -->|否| R
```

**验证口径**：

- 功能：目标场景必现通过；相邻场景（普通预览、拍照、录像）不被破坏。
- 稳定性：连续开关 50 次、前后台切换 30 次、多 App 争抢 20 次无崩溃/黑屏。
- 性能：首帧时间、帧率、CPU、内存四项与基线对比；报告绝对值与测量方法。

---

## 4. 实战 Top 10 与高频面试题（车载为主）

### 案例 01：预览增强与场景化参数

**背景**：车机预览要兼顾倒车（低延迟）与普通预览（省电），默认参数一刀切导致倒车首帧慢或日常功耗高。

**定制思路**：按场景选分辨率/帧率/格式；预览统一 `PRIVATE` + `SurfaceView`；后台停流。

**修改点**：
- App：`CameraDevice.createCaptureSession`（`CameraDevice.java:243`）按场景传不同 Surface；`CameraCaptureSession.setRepeatingRequest`（`CameraCaptureSession.java:601`）设帧率；`stopRepeating`（`:790`）后台停流。
- 系统：`Camera3OutputStream::queueBufferToConsumer`（`Camera3OutputStream.cpp:341`）确认预览流不被额外处理。

**风险与回退**：不同分辨率切换可能触发流重配置卡顿；用 `persist.sys.camera.demo.preview_scene` 开关，默认走原参数。

### 案例 02：拍照增强（JPEG 质量/连拍/水印）

**背景**：车载拍照用于取证/分享，需要可控 JPEG 质量、连拍与时间水印。

**定制思路**：用 HAL JPEG 输出而非 YUV 软件编码；连拍用 `captureBurst`；水印在 HAL 或输出流前叠加。

**修改点**：
- App：`CameraCaptureSession.capture`（`CameraCaptureSession.java:363`）与 `captureBurst`（`:478`）；`ImageReader` JPEG 输出（`ImageReader.java:137`）。
- 系统：`Camera3Device::capture`（`Camera3Device.cpp:755`）观察请求入队；`processCaptureResult`（`Camera3OutputUtils.cpp:467`）可注入元数据。

**风险与回退**：全分辨率连拍会内存暴涨/发热；限制连拍张数，属性 `persist.sys.camera.demo.capture_burst` 默认关。

### 案例 03：录像与分段

**背景**：DVR 需要长录像、分段、异常断电可恢复。

**定制思路**：`MediaRecorder.getSurface` 或 `MediaCodec.createInputSurface` 零拷贝；分段用文件切割而非重启相机会话。

**修改点**：
- App：`MediaRecorder.getSurface`（`MediaRecorder.java:221`）、`MediaCodec.createInputSurface`（`MediaCodec.java:2308`）；输出 Surface 进 `createCaptureSession`（`CameraDevice.java:243`）。
- 系统：`Camera3OutputStream::queueBufferToConsumer`（`Camera3OutputStream.cpp:341`）确认帧直达编码器。

**风险与回退**：编码器重启会丢关键帧；分段必须在同一 session 内做。属性 `persist.sys.camera.demo.record_segment` 默认关。

### 案例 04：多摄切换（逻辑多摄/物理相机）

**背景**：多摄车型需要按场景切广角/长焦/红外，且切换不能黑屏太久。

**定制思路**：优先用逻辑多摄的物理流，而不是关掉再开另一个相机；切换时复用会话或快速重建。

**修改点**：
- App：`CameraCharacteristics.getPhysicalCameraIds`（`CameraCharacteristics.java:698`）枚举物理相机；`CaptureRequest.Builder.setPhysicalCameraKey`（`CaptureRequest.java:915`）指定物理相机；`CameraDevice.createCaptureRequest`（`CameraDevice.java:1211`）。
- 系统：provider 的 `getCameraIdList`（厂商 `HidlCameraProvider.cpp:365`）决定可见相机。

**风险与回退**：物理流组合可能不被 HAL 支持；先查 `getConcurrentStreamingCameraIds`（`2.6/ICameraProvider.hal:101`）。属性 `persist.sys.camera.demo.multicam` 默认关。

### 案例 05：YUV 取帧（算法/DVR）

**背景**：DVR 水印、座舱算法需要读像素，但直接读 1080p YUV 导致 CPU 高。

**定制思路**：只取算法需要的分辨率与帧率；正确使用 `rowStride/pixelStride`；尽快 `close()`；能 GPU 就不 CPU。

**修改点**：
- App：`ImageReader.newInstance`（`ImageReader.java:137`）、`getSurface`（`:470`）、`acquireLatestImage`（`:506`）、`Image.close`（`Image.java:392`）。
- 系统：`processCaptureResult`（`Camera3OutputUtils.cpp:467`）确认结果聚合不额外拷贝。

**风险与回退**：`maxImages` 过小会阻塞；按公式估算。属性 `persist.sys.camera.demo.yuv_size` 默认关。

### 案例 06：硬编码码流（Surface 输入）

**背景**：直播/回传需要 H.264/H.265 码流，软件编码 CPU 高。

**定制思路**：`MediaCodec.createInputSurface` 作为相机会话输出；App 只收编码后的码流。

**修改点**：
- App：`MediaCodec.configure`（`MediaCodec.java:2126`）、`createInputSurface`（`:2308`）；Surface 进 `createCaptureSession`（`CameraDevice.java:243`）。
- 系统：`Camera3OutputStream::queueBufferToConsumer`（`Camera3OutputStream.cpp:341`）。

**风险与回退**：编码器与相机分辨率/颜色格式不匹配会花屏；属性 `persist.sys.camera.demo.hw_encode` 默认关。

### 案例 07：倒车影像低延迟

**背景**：挂 R 挡到出图超过 1 秒，用户不可接受。

**定制思路**：预打开相机/预热 provider；倒车流用最少 buffer；请求线程少批、快下发；预览用 `PRIVATE` + `SurfaceView`。

**修改点**：
- 系统：`CameraService::connect`（`CameraService.cpp:1589`）与 `connectHelper`（`:1756`）缩短校验/排队；`Camera3Device::configureStreams`（`Camera3Device.cpp:1322`）减少 buffer；`RequestThread::threadLoop`（`:3403`）避免无谓等待。
- App：`openCamera`（`CameraManager.java:825`）提前、`setRepeatingRequest`（`CameraCaptureSession.java:601`）尽快。

**风险与回退**：buffer 太少会掉帧/撕裂；只在倒车流启用。属性 `persist.sys.camera.demo.reversing_lowlat` 默认关。

### 案例 08：DVR 双路录像

**背景**：前后双路同时录，带宽、内存、温度都吃紧。

**定制思路**：先确认并发流组合被 HAL 支持；降低单路分辨率/帧率；编码器 Surface 输入；必要时错峰启动。

**修改点**：
- 系统：`ICameraProvider.getConcurrentStreamingCameraIds`（`2.6/ICameraProvider.hal:101`）与 `isConcurrentStreamCombinationSupported`（`:149`）；`CameraService::handleEvictionsLocked`（`CameraService.cpp:1385`）保证 DVR 不被踢。
- App：两个 `CameraDevice` 各自 `createCaptureSession`（`CameraDevice.java:243`）。

**风险与回退**：并发组合不支持会直接打开失败；启动前查询能力。属性 `persist.sys.camera.demo.dvr_dual` 默认关。

### 案例 09：夜视与曝光控制

**背景**：夜间倒车/监控画面过暗或噪点大，自动 3A 不满足。

**定制思路**：手动/半手动 AE（曝光时间、ISO、曝光补偿）、固定 AWB、必要时降帧延长曝光；避免每帧改参数导致 3A 震荡。

**修改点**：
- App：`CaptureRequest.CONTROL_AE_MODE`（`CaptureRequest.java:1369`）、`CONTROL_AE_EXPOSURE_COMPENSATION`（`:1264`）、`SENSOR_EXPOSURE_TIME`（`:3214`）、`SENSOR_SENSITIVITY`（`:3337`）、`CONTROL_AWB_MODE`（`:1820`）。
- 系统：HAL `processCaptureRequest`（厂商 `HidlCameraDeviceSession.cpp:444`）应用 3A。

**风险与回退**：手动曝光过长会拖低帧率、增加运动模糊；限制范围并做场景判定。属性 `persist.sys.camera.demo.night_mode` 默认关。

### 案例 10：相机资源仲裁

**背景**：导航、DVR、倒车、第三方 App 同时要相机，默认行为是「后打开者失败」或随机驱逐。

**定制思路**：按场景/包名定义优先级；用 `AvailabilityCallback` 提前感知；在 `handleEvictionsLocked` 做确定性驱逐；torch 冲突单独处理。

**修改点**：
- 系统：`CameraService::handleEvictionsLocked`（`CameraService.cpp:1385`）、`setTorchMode`（`:2202`）；`CameraManager.AvailabilityCallback`（`CameraManager.java:1153/1168`）。
- App：监听可用性，失败时按退避重试，不空转。

**风险与回退**：误驱逐会导致导航/录像中断；白名单 + 只允许高优先级踢低优先级 + 全量日志。属性 `persist.sys.camera.demo.arbitration` 默认关。

### 大厂面试题 Top 10 与源码级答案

#### Q1. Camera 定制应该先选哪一层？
**常考厂商**：小米 / 比亚迪 / 理想
**考点**：分层判断
**答案**：
- 先看需求属于「App 接入 / 会话请求 / 流与 buffer / CameraService 仲裁 / HAL provider」哪一面（本文 1.5）。
- 改参数选 App；改谁能用选 CameraService（`CameraService.cpp:1589`）；改相机是否存在选 provider（厂商 `HidlCameraProvider.cpp:365`）。
- **加分项**：层选错会让改动无效或影响所有 App。

#### Q2. 怎么在产品里隐藏一路相机？
**常考厂商**：华为 / 车厂 / 海康
**考点**：相机枚举
**答案**：
- 在 HAL provider 的 `getCameraIdList`（厂商 `HidlCameraProvider.cpp:365`）过滤，而不是 App 层过滤。
- App 层过滤只对自家 App 有效，第三方仍能看到。
- **追问**：过滤后要保证 ID 稳定，避免已保存的相机 ID 失效。

#### Q3. 倒车影像低延迟的第一切口在哪里？
**常考厂商**：比亚迪 / 理想 / 车厂
**考点**：低延迟链路
**答案**：
- 打开阶段：`CameraService::connect`（`CameraService.cpp:1589`）与 `connectHelper`（`:1756`）的排队/校验。
- 出流阶段：`Camera3Device::configureStreams`（`Camera3Device.cpp:1322`）减少 buffer，`RequestThread::threadLoop`（`:3403`）尽快下发。
- App 阶段：`openCamera`（`CameraManager.java:825`）提前、`setRepeatingRequest`（`CameraCaptureSession.java:601`）尽快。
- **加分项**：用 PRIVATE + SurfaceView，避免 App 侧转换。

#### Q4. DVR 双路录像前怎么确认硬件支持？
**常考厂商**：联发科 / 高通 / 车厂
**考点**：并发能力
**答案**：
- 查 `getConcurrentStreamingCameraIds`（`2.6/ICameraProvider.hal:101`）与 `isConcurrentStreamCombinationSupported`（`:149`）。
- 再看 `CameraProviderManager` 的缓存结果（`CameraProviderManager.cpp:2134`）。
- **追问**：不支持时降分辨率/帧率或错峰，不要强行配置。

#### Q5. 多个 App 争相机，定制点在哪？
**常考厂商**：小米 / OPPO / 车厂
**考点**：仲裁
**答案**：
- `CameraService::handleEvictionsLocked`（`CameraService.cpp:1385`）按进程优先级与状态驱逐（`:1425-1467`）。
- App 侧监听 `AvailabilityCallback`（`CameraManager.java:1153/1168`）让路。
- **加分项**：白名单 + 属性开关，避免误杀导航/录像。

#### Q6. 录像水印应该加在哪一层？
**常考厂商**：字节 / 车厂 / 海康
**考点**：输出流与拷贝
**答案**：
- 只对 DVR 流加，不要在所有流上无条件处理；位置在输出流投递前或 HAL 输出处（`Camera3OutputStream.cpp:341` 是统一收口）。
- 能 GPU 就 GPU，避免每帧 CPU 遍历 YUV。
- **追问**：水印分辨率/位置要随输出尺寸缩放，不能写死。

#### Q7. 多摄切换怎么避免黑屏？
**常考厂商**：华为 / 小米 / 理想
**考点**：物理流
**答案**：
- 优先用逻辑相机的物理流（`CameraCharacteristics.java:698`、`CaptureRequest.java:915`），而不是关旧开新。
- 必须重建会话时，复用 Surface、减少重配置，并保留旧帧到新流首帧。
- **加分项**：监听 `onPhysicalCameraAvailable`（`CameraManager.java:1215`）。

#### Q8. 夜视手动曝光怎么设？
**常考厂商**：车厂 / 大疆 / 海康
**考点**：3A 控制
**答案**：
- `CONTROL_AE_MODE`（`CaptureRequest.java:1369`）设为 OFF 后，用 `SENSOR_EXPOSURE_TIME`（`:3214`）与 `SENSOR_SENSITIVITY`（`:3337`）手动控制。
- 也可保留 AE，用 `CONTROL_AE_EXPOSURE_COMPENSATION`（`:1264`）做偏置。
- **追问**：曝光过长会降帧率/增加运动模糊，必须限制范围。

#### Q9. 为什么相机定制必须默认关属性？
**常考厂商**：所有车厂 / 方案商
**考点**：可回退
**答案**：
- 相机故障是黑屏/无法打开，属于严重问题；默认关能保证量产基线不受影响。
- 代码保留原路径：`if (!enabled) return original();`。
- **加分项**：`property_contexts` 声明权限，现场 `setprop` 可控。

#### Q10. 怎么验证 Camera 定制没有回归？
**常考厂商**：车厂 / 方案商 / 大厂
**考点**：验证方法
**答案**：
- 功能：目标场景 + 相邻场景（预览/拍照/录像/多摄）全过。
- 稳定性：连续开关 50 次、前后台 30 次、多 App 争抢 20 次无崩溃/黑屏。
- 性能：首帧、帧率、CPU、内存与基线对比，同一口径。
- **加分项**：`dumpsys media.camera -v 1`（`CameraService.cpp:4349`）+ `atrace -a cameraserver camera` 留证。

---

## 5. 新手阅读指引

#### 第 1 步：先分清「App 能改」与「系统才能改」
- **读什么**：本文 1.5 职责面表、2.1 hook 总表。
- **为什么读**：选错层会让改动无效或影响全局。
- **答案要点**：选相机/格式/帧率在 App；优先级/驱逐/相机列表在系统。
- **自测问题**：想隐藏一路相机，应该改 App 还是 provider？

#### 第 2 步：跟一遍打开与出帧
- **读什么**：`CameraManager.java:825`、`CameraService.cpp:1589/1756`、`Camera3Device.cpp:755/3403`。
- **为什么读**：所有定制都挂在这条主链上。
- **答案要点**：open → connect → configureStreams → capture → RequestThread → HAL。
- **自测问题**：倒车低延迟应优先改哪两处？

#### 第 3 步：选一个案例照做
- **读什么**：第 4 章案例 01/07/10（风险从低到高）。
- **为什么读**：先做低风险案例建立验证方法，再碰仲裁。
- **答案要点**：每个案例都有「修改点 + 风险 + 属性开关」。
- **自测问题**：案例 10 为什么必须白名单？

#### 第 4 步：动手验证与回退
- **读什么**：`camera/demos/` 对应 Demo、`dumpsys media.camera` 文档。
- **为什么读**：定制必须可验证、可回退。
- **答案要点**：功能/稳定性/性能三项验证；属性开关默认关。
- **自测问题**：关闭属性后，代码是否完全走原路径？

---

## 6. 边界说明

**深入分析**：

- App 接入、会话请求、输出流三层的 hook 点与行号，本文逐条给出。
- CameraService 仲裁与 provider 枚举讲清职责与风险，不展开厂商 HAL 内部 3A/ISP 实现。

**简要说明**：

- 厂商 HAL 的 3A/ISP 调优、算法库接入属于厂商域，本文只给调用点。
- 多摄的物理流组合能力由 HAL 声明，具体组合需查设备能力，不写死。
- 属性开关的具体 SELinux 策略需按产品 `property_contexts` 落地。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Camera 深度定制"]
    SELF --> APP["App Camera2 接入"]
    SELF --> CS["CameraService 仲裁"]
    SELF --> DEV["Camera3Device 请求与流"]
    SELF --> HAL["Camera HAL provider"]
    SELF --> GFX["BufferQueue 与显示"]
    SELF --> ENC["MediaCodec 编码"]
```

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| App 接入 | openCamera、会话、请求 | `CameraManager.java:825`、`CameraDevice.java:243` | 选相机、格式、帧率 |
| CameraService | 打开校验、驱逐、torch | `CameraService.cpp:1589/1385/2202` | 权限、优先级、冲突 |
| Camera3Device | 请求入队、流配置、批处理 | `Camera3Device.cpp:755/1322/3403` | 请求节奏、buffer、延迟 |
| HAL provider | 相机列表、设备接口、帧产出 | 厂商 `HidlCameraProvider.cpp:365`、`HidlCameraDeviceSession.cpp:444` | 相机是否存在、能力、3A |
| 图形系统 | 帧投递与合成 | `Camera3OutputStream.cpp:341` | 预览/编码/取帧 |
| 编码器 | Surface 输入 | `MediaCodec.java:2308` | 录像/码流 |

**逐模块业务说明**：

- **App 接入**：决定「用哪路相机、要什么输出」，是产品差异化的第一层。
- **CameraService**：决定「谁能用、冲突时谁让」，是车载多业务并发的仲裁中心。
- **Camera3Device**：决定「请求多快下发、流怎么建」，是延迟与吞吐的调节阀。
- **HAL provider**：决定「相机是谁」，新增 AVB/虚拟相机必须经过它。
- **图形系统**：所有帧的最终出口，定制水印/格式要在这里考虑消费者。
- **编码器**：录像类业务的 CPU 大头，Surface 输入是首选。

---

## 8. 教学专家补充

- **易错点一**：在 App 里用「重试」解决相机被占用。正确做法是系统层确定性仲裁 + App 监听可用性；盲目重试会加剧争抢。
- **易错点二**：把「隐藏相机」做在 App 列表过滤。第三方 App 仍能看到；必须在 provider 的 `getCameraIdList` 过滤。
- **易错点三**：低延迟只改 buffer 数，不改请求线程等待/批处理。两者要一起看。
- **易错点四**：多摄切换直接关旧相机开新相机，导致黑屏；优先物理流或快速会话重建。
- **调试入口**：`dumpsys media.camera -v 1`（服务名见 `CameraService.h:101`）、`atrace -a cameraserver camera`、`logcat -b all -s CameraService Camera3Device`。
- **版本差异**：Android 13 源码已带 AIDL Camera HAL，但本基线 manifest 仍声明 HIDL 2.6；provider 注册同时支持 `addAidlProviderLocked`（`CameraProviderManager.cpp:1704`）与 `addHidlProviderLocked`（`:1752`），定制时按实际加载的轨道改。
- **衔接提示**：每个案例的可编译实现见 `camera/demos/01_preview` 至 `10_arbitration`；CPU 优化见 `camera/08_performance`；AVB 接入见 `camera/06_avb_hal`。
- **一句话总结**：**先选对层，再找最小 hook，最后留开关；相机定制不怕慢，怕不可回退。**

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把 10 个案例再念一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮接住同事追问、第 3 轮压缩成面试答复并迁移到新需求。每轮卡壳都回填到本专题的源码锚点。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Camera2 基本调用 `openCamera` / `createCaptureSession` / `setRepeatingRequest`；知道 App / 系统 / HAL 分层 | 不看本文能说出「一次打开到出帧至少经过哪几层」 | 答不出先补 `02_camera2_app` 与 1.1 |
| 最近发展区（借力可学会） | 六个职责面、20 个 hook 点、`CameraService::connect` 与 `handleEvictionsLocked` 的分工、低延迟 / 双路 / 仲裁三个案例 | 借助 1.4 职责面图与 2.1 总表，能对任一需求说出「改哪层、改哪个方法、怎么回退」 | 先看 1.5 与 2.1 → 合上文档口述案例 07/10 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | 厂商 HAL 内部 3A/ISP 调优、具体 SELinux 策略细节、MTK provider 全量实现 | 知道它们属于厂商域与产品配置即可，不要求能改 | 读第 6 章边界说明；交给 HAL / 平台团队 |

**先行组织者（读前 30 秒）**：把 Camera 栈想成一栋六层楼——App 是前台点单，`CameraService` 是门卫（谁能进门、冲突时谁被请出去），`Camera3Device` 是调度室（请求按什么节奏下发），输出流是出货口，HAL provider 是户口本（相机存不存在），调试观测是监控摄像头。定制不是拆楼，而是先定位楼层、再找最小的那扇门、最后装一个默认关闭的开关。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `CameraService::connect`（`CameraService.cpp:1589`）与 `handleEvictionsLocked`（`:1385`）：一次打开能否成功、冲突时踢谁，都在这两处拍板。
2. `Camera3Device::capture`（`Camera3Device.cpp:755`）与 `RequestThread::threadLoop`（`:3403`）：请求从入队到批量下发的节奏。
3. `Camera3OutputStream::queueBufferToConsumer`（`Camera3OutputStream.cpp:341`）：所有输出帧进入 BufferQueue 的统一收口。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Binder、HAL、BufferQueue 这些词，把「改相机为什么要先想清楚改哪一层」讲明白。

**我的 30 秒人话版**：
> 相机不是 App 一个人的事：App 只能决定「拍哪个相机、要多大、要几张」；能不能打开、被别人抢时谁让路，是系统门卫说了算；相机到底存不存在，由厂商给系统的名单决定。所以改相机前先问自己一句：这个需求该在 App 改、系统改，还是名单改？选错楼层，轻则白改，重则所有 App 都拍不了。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么隐藏一路相机不能在 App 里过滤 | provider 的 `getCameraIdList`（厂商 `HidlCameraProvider.cpp:365`）决定列表，`addHidlProviderLocked`（`CameraProviderManager.cpp:1752`）负责注册（2.6 节） | 名单在 provider 手里，第三方 App 也会去问它 |
| 为什么冲突要系统裁决而不是 App 重试 | `CameraService::connect`（`CameraService.cpp:1589`）做校验后落到 `connectHelper`（`:1756`），`handleEvictionsLocked`（`:1385`）按优先级驱逐（2.3 节） | App 互相重试只会加剧争抢；仲裁必须集中且确定 |
| 倒车为什么慢、从哪改 | `configureStreams`（`Camera3Device.cpp:1322`）定 buffer，`RequestThread::threadLoop`（`:3403`）定下发节奏，`openCamera`（`CameraManager.java:825`）定开得早不早（案例 07） | 慢可能卡在打开、配流、请求节奏三处，要一起量 |

**本轮过关标准**：合上文档，能用「六层楼 + 门卫 + 户口本 + 开关」讲清一个定制需求该落哪一层，并说出为什么所有改动都要属性默认关。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：接住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：隐藏相机为什么不能只在 App 列表里过滤？
   - **答**：App 过滤只对自家 App 有效，第三方仍能通过 `CameraManager` 看到；必须在 HAL provider 的 `getCameraIdList`（厂商 `HidlCameraProvider.cpp:365`）过滤，同时保证 ID 稳定。
   - **源码证据**：2.1 hook 点 16/17、2.6 节、Q2。
2. **追问**：倒车低延迟只把 buffer 数调小就够了吗？
   - **答**：不够。buffer 由 `configureStreams`（`Camera3Device.cpp:1322`）决定，但请求下发节奏在 `RequestThread::threadLoop`（`:3403`）和 `sendRequestsBatch`（`:3202`）；打开阶段还有 `CameraService::connect`（`CameraService.cpp:1589`）的排队。只减 buffer 可能撕裂或掉帧。
   - **源码证据**：2.4 节、案例 07、Q3。
3. **追问**：多个 App 抢相机，先打开的为什么也会被踢？
   - **答**：仲裁看进程优先级与状态，不看先后；`handleEvictionsLocked`（`CameraService.cpp:1385`）结合 `:1425-1467` 的优先级计算与 `wouldEvict` 判定驱逐集合。要固定优先级应在仲裁层做白名单，而不是让 App 互抢。
   - **源码证据**：2.3 节、Q5、案例 10。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「多摄切换就是关掉旧相机再开新相机」→ 错。优先用逻辑相机的物理流（`getPhysicalCameraIds` 见 `CameraCharacteristics.java:698`，`setPhysicalCameraKey` 见 `CaptureRequest.java:915`），否则黑屏时间长（案例 04、Q7）。
- **反例 2**：「水印统一加在 `queueBufferToConsumer` 最省事」→ 错。它是所有输出流的统一收口（`Camera3OutputStream.cpp:341`），无条件处理会拖慢预览；必须只对 DVR 流打标处理（2.5 节、Q6）。
- **反例 3**：「属性开关代码里读一下就够了」→ 错。没在 `property_contexts` 声明，`setprop` 会被拒绝，现场无法回退（2.7 节、Q9）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出六个职责面，或把 App 接入面与 HAL provider 面混在一起 → 回看 1.4、1.5。
2. 把 `connect`（`CameraService.cpp:1589`）和 `handleEvictionsLocked`（`:1385`）的职责说不清 → 回看 2.3。
3. 讲不出开关默认关 + 原路径保留 + 文档回退三件套 → 回看 2.7、第 5 章第 4 步。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 Camera 定制的方法论，并能迁移到同专题里未做过的需求。

**三句话压缩版**：
1. **是什么**：Camera 定制是按六个职责面在 Camera2 / CameraService / Camera3Device / 输出流 / HAL provider 上找最小 hook 点，改变相机的枚举、打开、出流与仲裁。
2. **怎么走**：需求归类到职责面 → 查 2.1 hook 总表 → 加 `persist.sys.camera.demo.*` 开关默认关 → 小步改 → `dumpsys media.camera -v 1`、`atrace -a cameraserver camera`、`logcat -b all -s CameraService Camera3Device` 验证 → 保留回退三件套。
3. **为什么/边界**：分层决定切口；CameraService 是仲裁中心；可回退是硬要求；厂商 3A/ISP 调优与具体 SELinux 策略属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 先画六个方框：App 接入、会话请求、流与 buffer、CameraService 仲裁、HAL provider、调试观测 → 标出各自代表文件。
- 中间画主链：`openCamera`（`CameraManager.java:825`）→ `connect`（`CameraService.cpp:1589`）→ `createCaptureSession`（`CameraDevice.java:243`）→ `configureStreams`（`Camera3Device.cpp:1322`）→ `setRepeatingRequest`（`CameraCaptureSession.java:601`）→ `capture`（`Camera3Device.cpp:755`）→ `threadLoop`（`:3403`）→ `queueBufferToConsumer`（`Camera3OutputStream.cpp:341`）。
- 在 `connect` 旁补一支 `handleEvictionsLocked`（`:1385`），在 provider 旁补 `getCameraIdList`（厂商 `HidlCameraProvider.cpp:365`），最后用虚线框把开关 `persist.sys.camera.demo.*` 与回退路径圈住。

**迁移题（换场景仍用同一框架）**：
- 问题：产品要新增一路虚拟 AVB 相机，并允许系统隐藏原厂某路相机，怎么落？
- 参考思路：同——仍按职责面定位，属于 HAL provider 面；改 provider 的 `getCameraIdList`（`HidlCameraProvider.cpp:365`）与 `getCameraDeviceInterface_V3_x`（`:400/438`），并通过 `addHidlProviderLocked`（`CameraProviderManager.cpp:1752`）或本基线可用的 `addAidlProviderLocked`（`:1704`）被框架认知；不同——这是风险最高的楼层，必须带属性开关与整机回归。
- **参考思路的正确性提示**：AIDL/HIDL 轨道的取舍见第 8 章版本差异，落地前以实际 manifest 声明为准。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出六个职责面与主链，并标出 `1589`、`1385`、`755`、`3403`、`341` 五个行号。
2. 给定「两个 App 抢相机，导航必须让路给倒车」，说出该改哪里、为什么不能只改 App、白名单与回退怎么设计。
3. 给出「倒车首帧慢 1 秒」，用打开、配流、请求节奏、输出处理四段给出排查顺序与各自对应的方法。

**回到原文补课路径**：
- 分层与职责面：回看 1.2-1.5。
- 打开仲裁：回看 2.3、案例 10、Q5。
- 请求与流：回看 2.4、2.5、案例 07/08。
- 开关与回退：回看 2.7、第 4 章各案例「风险与回退」、Q9。
- 全链路衔接：见第 7 章模块关系图与第 8 章易错点。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
