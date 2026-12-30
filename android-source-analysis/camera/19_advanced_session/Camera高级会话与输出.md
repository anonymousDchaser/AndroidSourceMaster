# Camera 高级会话与输出（功能 19）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`frameworks/base/core/java/android/hardware/camera2/params/SessionConfiguration.java`、`OutputConfiguration.java`、`InputConfiguration.java`、`frameworks/base/core/java/android/hardware/camera2/CameraDevice.java`、`CameraOfflineSession.java`、`MultiResolutionImageReader.java`、`frameworks/base/graphics/java/android/graphics/ImageFormat.java`、`frameworks/base/core/java/android/hardware/camera2/params/StreamConfigurationMap.java`、`frameworks/av/services/camera/libcameraservice/api2/HeicCompositeStream.cpp`。
> 一句话摘要：普通预览/拍照只会用 `createCaptureSession(List<Surface>)`；一旦要做 **YUV 重处理、离线会话、多分辨率流、HEIC/RAW/Depth 输出、Surface 共享**，就必须理解 `SessionConfiguration + OutputConfiguration + InputConfiguration` 这套「会话描述对象」，以及它们与 HAL stream 组合校验的对应关系。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Camera2 的「会话」不是简单地把几个 Surface 丢给相机，而是一份**输出组合 + 输入配置 + 会话参数**的完整描述。Android 13 把这套描述显式化成三个对象：

| 对象 | 作用 | 关键类 |
|---|---|---|
| 会话配置 | 会话类型（普通/高速）、输出列表、输入、参数 | `SessionConfiguration` |
| 输出配置 | 一个逻辑输出（可含多个共享 Surface）、旋转、分组 | `OutputConfiguration` |
| 输入配置 | reprocess 的输入尺寸/格式、多分辨率输入 | `InputConfiguration` |

在这三个对象之上，`CameraDevice` 提供四类高级入口：

1. `createCaptureSession(SessionConfiguration)`：用配置对象建会话（`CameraDevice.java:1185`）。
2. `createReprocessableCaptureSession(...)`：带输入的 YUV/JPEG 重处理会话（`:294`）。
3. `createConstrainedHighSpeedCaptureSession(...)`：高速视频会话（`:349`）。
4. `createReprocessCaptureRequest(...)`：基于输入 buffer 构造重处理请求（`:1289`）。

本专题就讲这四类入口背后的数据流与踩坑点。

### 1.2 为什么（Why）——6 个设计要点

1. **会话是流组合的「冻结契约」**：`createCaptureSession` 成功后再加/删 Surface 必须重建会话；`OutputConfiguration` 把「可共享的 Surface 组」提前声明，减少重建成本。
2. **reprocess 需要显式输入**：YUV/JPEG 重处理不是「再拍一次」，而是把已有 buffer 作为 `InputConfiguration` 输入，HAL 只做编码/算法，不再曝光。
3. **离线会话把「拍照后处理」从相机生命周期里解耦**：`CameraOfflineSession` 允许相机关闭后继续处理已提交的请求，适合长曝光/多帧/后台保存。
4. **多分辨率流是一组「同格式不同尺寸」的输出**：`MultiResolutionImageReader` 内部持有多个 `ImageReader`，App 只面对一个 Reader，框架负责选流。
5. **HEIC/RAW/Depth 是不同 dataSpace/format 的输出**：HEIC 走 `ImageFormat.HEIC` + `HAL_DATASPACE_HEIF`，由 `HeicCompositeStream` 在服务端合成；RAW/Depth 走对应 capability 位。
6. **会话参数是「不重建会话也能调的旋钮」**：`SessionConfiguration.setSessionParameters`（`:304`）把一部分请求参数提前注入会话，减少每帧请求的重复设置。

### 1.3 怎么做（How）

一句话：**先判断你要的是「换输出组合」还是「换输入/重处理」还是「离线处理」——换输出组合用 `SessionConfiguration + OutputConfiguration`；带输入用 `InputConfiguration + createReprocessableCaptureSession`；拍照后还要继续处理用 `CameraOfflineSession`；多分辨率用 `MultiResolutionImageReader`；HEIC/RAW/Depth 先查 `StreamConfigurationMap` 的格式与尺寸，再建对应输出。**

```mermaid
graph TD
    APP["App"]
    SC["SessionConfiguration"]
    OC["OutputConfiguration 列表"]
    IC["InputConfiguration 可选"]
    DEV["CameraDevice createCaptureSession"]
    CS["CameraCaptureSession"]
    HAL["Camera HAL Session"]
    APP --> SC
    SC --> OC
    SC --> IC
    APP --> DEV --> CS --> HAL
    OC -->|普通输出| CS
    IC -->|reprocess 输入| CS
```

**评述**：`SessionConfiguration` 不是「另一个 API」，而是把原来 `createCaptureSession(List<Surface>)` 的参数结构化；理解它之后，普通会话与高级会话只是同一套模型的不同组合。

### 1.4 对象关系总图

```mermaid
graph LR
    CM["CameraManager"]
    CD["CameraDevice"]
    SC["SessionConfiguration"]
    OC1["OutputConfiguration 预览"]
    OC2["OutputConfiguration 拍照"]
    IC["InputConfiguration"]
    S1["Surface SurfaceView"]
    S2["Surface ImageReader"]
    CS["CameraCaptureSession"]
    CM --> CD
    CD --> SC
    SC --> OC1 --> S1
    SC --> OC2 --> S2
    SC --> IC
    CD --> CS
```

### 1.5 本基线差异与边界

| 项 | 社区 AOSP | 本基线 / 厂商现实 |
|---|---|---|
| `SessionConfiguration` | Android 7.0 起提供 | 提供；但 `SESSION_HIGH_SPEED` 是否可用取决于 HAL 能力 |
| 多分辨率流 | Android 13 提供 `MultiResolutionImageReader` | 类存在；实际支持取决于 `SCALER_MULTI_RESOLUTION_STREAM_CONFIGURATION_MAP` |
| HEIC | `ImageFormat.HEIC` + `HeicCompositeStream` | 服务端有实现；是否启用取决于厂商编译与 HAL |
| RAW/Depth | capability 位声明 | 只有声明 `RAW` / `DEPTH_OUTPUT` 的机型可用 |
| 离线会话 | HAL3.2+ 提供 | 取决于 HAL 是否实现 `ICameraDeviceSession` 的离线能力 |

> 写作与选型时先查 `CameraCharacteristics` 与 `StreamConfigurationMap`，不要假设「Android 13 一定有」。

---

## 2. 核心代码剖析

### 2.1 知识点一：SessionConfiguration 把会话参数结构化

```java
// frameworks/base/core/java/android/hardware/camera2/params/SessionConfiguration.java 行 47-114 实测
public final class SessionConfiguration implements Parcelable {
    public static final int SESSION_REGULAR = CameraDevice.SESSION_OPERATION_MODE_NORMAL; // 行 58
    public static final int SESSION_HIGH_SPEED = ...;                                     // 行 73
    public SessionConfiguration(@SessionMode int sessionType,
            @NonNull List<OutputConfiguration> outputs,
            @Nullable Executor executor,
            @Nullable StateCallback cb) { ... }                                          // 行 114
```

```java
// frameworks/base/core/java/android/hardware/camera2/CameraDevice.java 行 1185-1186 实测
public void createCaptureSession(
        SessionConfiguration config) throws CameraAccessException {
```

**描述**：`SessionConfiguration` 由三部分组成：

- `sessionType`：`SESSION_REGULAR`（普通）或 `SESSION_HIGH_SPEED`（高速视频）；
- `outputs`：`OutputConfiguration` 列表，每个逻辑输出可以是一个 Surface，也可以是共享的一组 Surface；
- `executor/callback`：会话配置完成的回调线程。

`setSessionParameters`（`:304`）可以注入一组 `CaptureRequest` 参数作为「会话默认值」，例如默认的 3A 模式、输出尺寸相关的 key。它减少的是「每帧都要重复 set」的样板代码，不是改变 HAL 行为。

**为什么**：普通 `createCaptureSession(List<Surface>)` 无法表达「Surface 共享」「输入配置」「会话参数」；`SessionConfiguration` 把这些能力收进一个对象，避免 API 爆炸。

**易错点**：

- `SESSION_HIGH_SPEED` 只接受高速视频尺寸（`getHighSpeedVideoSizes`），普通尺寸会抛 `IllegalArgumentException`。
- `OutputConfiguration` 列表不能为空；同一个 Surface 不能同时出现在两个输出配置里。
- `setSessionParameters` 传入的 key 必须是 `getAvailableSessionKeys` 的子集，否则会话创建失败。

### 2.2 知识点二：OutputConfiguration 与 Surface 共享

```java
// frameworks/base/core/java/android/hardware/camera2/params/OutputConfiguration.java 行 112-152 实测
public final class OutputConfiguration implements Parcelable {
    public static final int SURFACE_GROUP_ID_NONE = -1;        // 行 152
    public OutputConfiguration(@NonNull Surface surface) { ... } // 行 324
    public void enableSurfaceSharing() { ... }                   // 行 655
    public void addSurface(@NonNull Surface surface) { ... }     // 行 829
    public void removeSurface(@NonNull Surface surface) { ... }  // 行 878
    public int getMaxSharedSurfaceCount() { ... }                // 行 1124
}
```

**描述**：一个 `OutputConfiguration` 代表「一路逻辑输出」。默认只含一个 Surface；调用 `enableSurfaceSharing` 后，可以 `addSurface` 把多个**格式/尺寸/usage 兼容**的 Surface 绑到同一路输出。HAL 只看到一条 stream，框架把同一帧分发给多个消费者。

**为什么共享**：预览 + 录像 + 编码常常需要同一路尺寸；共享 stream 能减少 HAL 的 stream 数量、降低带宽与配置成本。代价是「任一 Surface 的消费者慢，整条 stream 都被背压」。

**典型用法**：

```java
// 定义：frameworks/base/core/java/android/hardware/camera2/params/OutputConfiguration.java 行 324
OutputConfiguration preview = new OutputConfiguration(previewSurface);
OutputConfiguration record = new OutputConfiguration(encoderSurface);
record.enableSurfaceSharing();
record.addSurface(secondEncoderSurface);   // 两个编码器共享一路输出
```

**坑**：

- 共享 Surface 的格式、尺寸、usage 必须兼容；不兼容会在 `addSurface` 或建会话时失败。
- `getMaxSharedSurfaceCount` 是设备能力，不要硬编码 2。
- 共享 stream 的 release fence 由框架统一管理；任一消费者不 release，HAL 就借不到下一块 buffer。

### 2.3 知识点三：InputConfiguration 与 reprocess 数据流

```java
// frameworks/base/core/java/android/hardware/camera2/params/InputConfiguration.java 行 37-59 实测
public final class InputConfiguration {
    public InputConfiguration(int width, int height, int format) { ... }       // 行 59
    public InputConfiguration(@NonNull Collection<MultiResolutionStreamInfo> multiResolutionInputs,
            ...) { ... }                                                       // 行 90
}
```

```java
// frameworks/base/core/java/android/hardware/camera2/CameraDevice.java 行 294 / 311 / 1289 实测
public abstract void createReprocessableCaptureSession(@NonNull InputConfiguration inputConfig,
        @NonNull List<Surface> outputs, @NonNull CameraCaptureSession.StateCallback callback,
        @Nullable Handler handler);
public abstract void createReprocessableCaptureSessionByConfigurations(...);
public abstract CaptureRequest.Builder createReprocessCaptureRequest(@NonNull TotalCaptureResult inputResult);
```

**描述**：reprocess 的链路是：

1. 先建一个**可重处理会话**：输入是一块 YUV/JPEG buffer 的规格（`InputConfiguration`），输出是重处理后的 Surface；
2. 从一次普通拍照拿到 `TotalCaptureResult`（含 3A/传感器元数据）；
3. 用 `createReprocessCaptureRequest(inputResult)` 构造请求，把输入 buffer 作为 `CaptureRequest` 的输入；
4. 下发请求，HAL 不再曝光，只对输入 buffer 做算法/编码，输出到目标 Surface。

**为什么需要 `TotalCaptureResult`**：重处理要复用原片的 3A/色彩/镜头参数，否则输出会偏色或曝光不一致。`CaptureResult` 不够，必须是 `TotalCaptureResult`（包含所有 metadata）。

**数据流图**：

```mermaid
sequenceDiagram
    participant APP as App
    participant CAM as Camera2
    participant HAL as Camera HAL
    APP->>CAM: createReprocessableCaptureSession InputConfiguration
    APP->>CAM: capture TEMPLATE_STILL_CAPTURE
    CAM-->>APP: TotalCaptureResult 与输入 buffer
    APP->>CAM: createReprocessCaptureRequest TotalCaptureResult
    APP->>CAM: capture reprocess 请求
    HAL->>HAL: 读输入 buffer 做算法与编码
    HAL-->>APP: 输出 Surface
```

**坑**：

- 输入格式必须与 `InputConfiguration` 一致；YUV_420_888 的 stride 必须按 `Image.Plane` 处理。
- 输入 buffer 在 reprocess 完成前不能 `close`；否则 HAL 读到已释放内存。
- 不是所有机型支持 reprocess；先查 `CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES` 是否含 `YUV_REPROCESSING` / `PRIVATE_REPROCESSING`。

### 2.4 知识点四：CameraOfflineSession 把后处理从相机生命周期解耦

```java
// frameworks/base/core/java/android/hardware/camera2/CameraOfflineSession.java 行 50-158 实测
public abstract class CameraOfflineSession extends CameraCaptureSession {   // 行 50
    public static abstract class CameraOfflineSessionCallback {
        public abstract void onReady(@NonNull CameraOfflineSession session);       // 行 64
        public abstract void onSwitchFailed(@NonNull CameraOfflineSession session); // 行 79
        public abstract void onIdle(@NonNull CameraOfflineSession session);         // 行 90
        public abstract void onError(@NonNull CameraOfflineSession session, int status); // 行 118
        public abstract void onClosed(@NonNull CameraOfflineSession session);       // 行 136
    }
    public abstract void close();                                               // 行 158
}
```

**描述**：普通 session 关闭后，未完成的请求会被丢弃；离线会话允许「相机关闭/切后台」后继续处理已提交的请求。典型场景：

- 长曝光/多帧夜景拍完后，用户已经退出相机，后台继续合成与保存；
- 车载 DVR 在倒车影像退出后，继续处理最后几帧；
- 相机被更高优先级客户端抢占时，把未完成请求转成离线处理，避免丢片。

**使用步骤**：

1. 建会话时使用 `SessionConfiguration` 的离线模式（`setOfflineSessionCallback`，具体方法名以基线为准）；
2. 相机关闭后，框架回调 `onReady` 给你一个 `CameraOfflineSession`；
3. 在离线会话上继续 `capture`/`setRepeatingRequest`；
4. 处理完调用 `close`，或等 `onIdle`/`onClosed`。

**坑**：

- 离线会话不是所有 HAL 都支持；`onSwitchFailed` 表示切换失败，必须回退到普通保存路径。
- 离线会话期间不能再改输出组合；它继承的是关闭前的配置。
- 应用进程被杀，离线会话也会丢；关键数据要尽早落盘。

### 2.5 知识点五：MultiResolutionImageReader 是一组 Reader 的门面

```java
// frameworks/base/core/java/android/hardware/camera2/MultiResolutionImageReader.java 行 74-184 实测
public class MultiResolutionImageReader implements AutoCloseable {          // 行 74
    public MultiResolutionImageReader(...) { ... }                          // 行 134
    public void setOnImageAvailableListener(...) { ... }                    // 行 184
}
```

**描述**：多分辨率流允许同一路逻辑输出包含多个尺寸（例如 4K + 1080p + 720p），HAL 根据场景选择最合适的一路。`MultiResolutionImageReader` 内部持有多个 `ImageReader`，对外只暴露一个 Reader；`setOnImageAvailableListener` 会转发所有子 Reader 的帧。

**为什么**：手机/车机在不同场景要不同分辨率（预览低功耗、拍照高分辨率、录像中等）；多分辨率流让 HAL 在不重建会话的情况下切换，减少黑屏与延迟。

**坑**：

- 先查 `CameraCharacteristics.SCALER_MULTI_RESOLUTION_STREAM_CONFIGURATION_MAP`（类名以基线为准）；没有就别用。
- 每个子 Reader 的 `maxImages` 要单独控制；总 buffer 数是叠加的。
- 拿到的 `Image` 尺寸可能与你预期不同；必须按 `image.getWidth()/getHeight()` 处理，不能硬编码。

### 2.6 知识点六：HEIC、RAW、Depth 是不同格式/能力位

```java
// frameworks/base/graphics/java/android/graphics/ImageFormat.java 行 239-789 实测
public static final int JPEG = 0x100;            // 行 239
public static final int YUV_420_888 = 0x23;      // 行 285
public static final int RAW_SENSOR = 0x20;       // 行 427
public static final int DEPTH_POINT_CLOUD = 0x101; // 行 736
public static final int PRIVATE = 0x22;          // 行 781
public static final int HEIC = 0x48454946;       // 行 789
```

```java
// frameworks/base/core/java/android/hardware/camera2/params/StreamConfigurationMap.java 行 380 / 1449 实测
outputsWithHeic[outputs.length] = ImageFormat.HEIC;   // 行 380
case ImageFormat.HEIC:
    return HAL_DATASPACE_HEIF;                         // 行 1449
```

**描述**：

- **HEIC**：`ImageFormat.HEIC` + `HAL_DATASPACE_HEIF`；服务端 `HeicCompositeStream`（`api2/HeicCompositeStream.cpp:51`）负责把 JPEG 码流与 HEIF 容器合成。App 侧拿到的是一个 `Image`，不是普通 JPEG。
- **RAW**：`ImageFormat.RAW_SENSOR`，需要 `REQUEST_AVAILABLE_CAPABILITIES_RAW`（`CameraMetadata.java:589`）。
- **Depth**：`ImageFormat.DEPTH_POINT_CLOUD`，需要 `REQUEST_AVAILABLE_CAPABILITIES_DEPTH_OUTPUT`（`:784`）。
- **PRIVATE**：厂商自定义格式，App 不能按 NV21 解读；只适合直接给 GPU/编码器。

**能力位检查**：

```java
// 定义：frameworks/base/core/java/android/hardware/camera2/CameraManager.java 行 567
CameraCharacteristics chars = manager.getCameraCharacteristics(id);
int[] caps = chars.get(CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES);
boolean raw = Arrays.stream(caps).anyMatch(c ->
        c == CameraMetadata.REQUEST_AVAILABLE_CAPABILITIES_RAW);
boolean depth = Arrays.stream(caps).anyMatch(c ->
        c == CameraMetadata.REQUEST_AVAILABLE_CAPABILITIES_DEPTH_OUTPUT);
```

**坑**：

- HEIC 不是所有机型都编进服务端；`StreamConfigurationMap.getOutputSizes(ImageFormat.HEIC)` 返回空就不要用。
- RAW 的 stride/位深与 YUV 不同，必须按 `Image.Plane` 与 `getBitsPerPixel` 处理。
- Depth 输出的单位/坐标系由厂商定义，不能跨机型硬编码。

### 2.7 知识点七：流组合校验与常见失败

```java
// frameworks/base/core/java/android/hardware/camera2/params/StreamConfigurationMap.java 行 67 / 411 / 670 实测
public final class StreamConfigurationMap {                 // 行 67
    public Size[] getInputSizes(final int format) { ... }   // 行 411
    public Size[] getOutputSizes(int format) { ... }        // 行 670
}
```

**描述**：建会话前必须确认「格式 + 尺寸 + 组合」都被支持：

1. 单流：`getOutputSizes(format)` 是否包含目标尺寸；
2. 多流：`getOutputMinFrameDuration` / `getOutputStallDuration` 是否满足帧率；
3. 高速：`getHighSpeedVideoSizes` / `getHighSpeedVideoFpsRangesFor`；
4. reprocess：`getInputSizes(format)` 是否包含输入尺寸；
5. 多分辨率：`SCALER_MULTI_RESOLUTION_STREAM_CONFIGURATION_MAP`。

**典型失败**：

| 现象 | 原因 | 处理 |
|---|---|---|
| `IllegalArgumentException: Surface ... not supported` | 格式/尺寸不在 `getOutputSizes` | 换尺寸/格式，或查 HAL 能力 |
| `configureStreams` 返回 `UNSUPPORTED_CONFIGURATION` | 组合超出 HAL 能力 | 减少流数/降分辨率/换组合 |
| `SESSION_HIGH_SPEED` 失败 | 尺寸不在高速列表 | 用 `getHighSpeedVideoSizes` |
| reprocess 失败 | 输入格式/尺寸不支持 | 查 `getInputSizes`，改用 YUV_420_888 |
| 多分辨率 Reader 无帧 | 机型不支持多分辨率 | 回退普通 `ImageReader` |

### 2.8 知识点八：会话参数与重建成本

```java
// frameworks/base/core/java/android/hardware/camera2/params/SessionConfiguration.java 行 238 / 268 / 282 / 304 实测
public List<OutputConfiguration> getOutputConfigurations() { ... }   // 行 238
public void setInputConfiguration(@NonNull InputConfiguration input) { ... } // 行 268
public InputConfiguration getInputConfiguration() { ... }            // 行 282
public void setSessionParameters(CaptureRequest params) { ... }      // 行 304
```

**描述**：`setSessionParameters` 适合放「整场会话都不变」的参数，例如：

- `CONTROL_AE_TARGET_FPS_RANGE`（固定帧率）；
- `CONTROL_VIDEO_STABILIZATION_MODE`（录像防抖）；
- `SENSOR_FRAME_DURATION`（固定曝光节奏）。

**重建成本**：每次 `createCaptureSession` 都要 `configureStreams`，HAL 可能重新分配 buffer、重新初始化 ISP，耗时几十到几百毫秒。能通过 `setSessionParameters`/`setRepeatingRequest` 改的，不要重建会话。

**坑**：

- `setSessionParameters` 只在建会话时生效；会话运行中修改要用 `setRepeatingRequest`。
- 参数 key 必须在 `getAvailableSessionKeys` 里，否则会话创建失败。
- 输入配置与输出配置不能冲突（同一 Surface 不能既输入又输出）。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as App
    participant CD as CameraDevice
    participant CS as CameraCaptureSession
    participant HAL as CameraHAL
    APP->>CD: new SessionConfiguration 输出与输入
    APP->>CD: createCaptureSession config
    CD->>HAL: configureStreams 组合校验
    HAL-->>CD: HalStream 与 buffer 数
    CD-->>APP: onConfigured
    APP->>CS: setRepeatingRequest 预览
    APP->>CS: capture 拍照
    HAL-->>APP: CaptureResult 与 buffer
    APP->>CD: createReprocessCaptureRequest TotalCaptureResult
    APP->>CS: capture reprocess
    HAL-->>APP: 重处理输出
```

**评述**：普通会话与 reprocess 会话共用同一套 `configureStreams` 契约；区别只在「有没有输入配置」以及 HAL 是否重新曝光。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. `createCaptureSession(List<Surface>)` 和 `createCaptureSession(SessionConfiguration)` 有什么区别？
**常考厂商**：小米 / OPPO / 字节
**考点**：会话描述对象
**答案**：
- 前者是简化入口（`CameraDevice.java:243`），只能表达「一组输出 Surface」；
- 后者用 `SessionConfiguration`（`:47`）表达会话类型、`OutputConfiguration` 列表、`InputConfiguration`、会话参数（`:114`）；
- 高级能力（Surface 共享、reprocess、高速会话）必须走后者。
- **加分项**：两者最终都落到 `configureStreams`，只是描述能力不同。

### Q2. `OutputConfiguration` 的 Surface 共享解决什么问题？
**常考厂商**：vivo / 荣耀
**考点**：stream 复用
**答案**：
- 多个消费者（预览/录像/编码）需要同一路尺寸时，共享一路 HAL stream，减少 stream 数与带宽；
- `enableSurfaceSharing`（`:655`）+ `addSurface`（`:829`）；
- 上限由 `getMaxSharedSurfaceCount`（`:1124`）决定。
- **追问**：共享 stream 的背压是全局的，任一消费者慢会拖累所有消费者。

### Q3. reprocess 的完整数据流是什么？
**常考厂商**：华为 / 传音
**考点**：输入配置与 TotalCaptureResult
**答案**：
- `InputConfiguration`（`:59`）声明输入尺寸/格式；
- `createReprocessableCaptureSession`（`CameraDevice.java:294`）建带输入的会话；
- 普通拍照拿 `TotalCaptureResult`；
- `createReprocessCaptureRequest`（`:1289`）构造请求；
- HAL 不再曝光，只对输入 buffer 做算法/编码。
- **加分项**：输入 buffer 在完成前不能 `close`。

### Q4. `CameraOfflineSession` 适合什么场景？
**常考厂商**：OPPO / 比亚迪
**考点**：生命周期解耦
**答案**：
- 相机关闭/切后台后继续处理已提交请求（长曝光、多帧、后台保存）；
- 通过 `onReady`（`:64`）/`onIdle`（`:90`）/`onClosed`（`:136`）管理生命周期；
- `onSwitchFailed`（`:79`）表示 HAL 不支持，必须回退。
- **加分项**：离线会话继承关闭前的输出配置，不能再改。

### Q5. `MultiResolutionImageReader` 的原理是什么？
**常考厂商**：小米 / 三星
**考点**：多分辨率流
**答案**：
- 内部持有多个 `ImageReader`（`:74`/`:134`），对外一个 Reader；
- HAL 根据场景选择一路尺寸，框架转发到对应子 Reader；
- 需要 `SCALER_MULTI_RESOLUTION_STREAM_CONFIGURATION_MAP` 支持。
- **追问**：每个子 Reader 的 `maxImages` 叠加，注意总 buffer。

### Q6. HEIC 输出在 Camera 栈里怎么实现？
**常考厂商**：华为 / 荣耀
**考点**：HEIC/Heif
**答案**：
- 输出格式用 `ImageFormat.HEIC`（`ImageFormat.java:789`），dataSpace 是 `HAL_DATASPACE_HEIF`（`StreamConfigurationMap.java:1449`）；
- 服务端 `HeicCompositeStream`（`api2/HeicCompositeStream.cpp:51`）把 JPEG 与 HEIF 容器合成；
- App 拿到的是 `Image`，不是普通 JPEG。
- **加分项**：不是所有机型都编进 HEIC 支持。

### Q7. RAW/Depth 输出需要什么条件？
**常考厂商**：大疆 / 车厂
**考点**：能力位
**答案**：
- RAW 需要 `REQUEST_AVAILABLE_CAPABILITIES_RAW`（`CameraMetadata.java:589`），格式 `RAW_SENSOR`（`ImageFormat.java:427`）；
- Depth 需要 `REQUEST_AVAILABLE_CAPABILITIES_DEPTH_OUTPUT`（`:784`），格式 `DEPTH_POINT_CLOUD`（`:736`）；
- 尺寸/stride 按 `StreamConfigurationMap` 与 `Image.Plane` 处理。
- **追问**：Depth 的单位/坐标系由厂商定义。

### Q8. 为什么 `SESSION_HIGH_SPEED` 容易失败？
**常考厂商**：OPPO / vivo
**考点**：高速会话约束
**答案**：
- 只接受 `getHighSpeedVideoSizes` 返回的尺寸与对应 FPS 范围；
- `SessionConfiguration.SESSION_HIGH_SPEED`（`:73`）不能与普通输出混用；
- 失败通常是尺寸/FPS 不在列表里。
- **加分项**：高速会话的 buffer 数、带宽要求更高。

### Q9. 会话参数（session parameters）和每帧请求参数怎么选？
**常考厂商**：字节 / 腾讯
**考点**：参数层级
**答案**：
- 整场会话不变的参数放 `setSessionParameters`（`:304`），如固定 FPS、防抖；
- 每帧变化的放 `setRepeatingRequest`/`capture`；
- 会话参数只在建会话时生效，运行中改要重建或用请求覆盖。
- **追问**：key 必须在 `getAvailableSessionKeys` 里。

### Q10. 为什么「加一个输出 Surface」有时必须重建会话？
**常考厂商**：小米 / 车厂
**考点**：流组合冻结
**答案**：
- `configureStreams` 是 HAL 级的流组合协商，HAL 会重新分配 buffer/ISP；
- 会话建立后输出组合固定，不能随意增删；
- `OutputConfiguration` 的 Surface 共享只能在建会话前声明。
- **加分项**：能通过共享 Surface/会话参数解决的，不要重建。

---

## 5. 新手阅读指引

#### 第 1 步：先分清「普通会话」与「高级会话」
- **读什么**：本文 1.1/1.4；`CameraDevice.java:243` 与 `:1185`。
- **为什么读**：先知道两套入口的边界。
- **答案要点**：普通会话只表达输出列表；高级会话能表达类型、共享、输入、参数。
- **自测问题**：Surface 共享为什么必须走 `OutputConfiguration`？

#### 第 2 步：读 SessionConfiguration/OutputConfiguration
- **读什么**：`SessionConfiguration.java:47/114/304`；`OutputConfiguration.java:112/655/829/1124`。
- **为什么读**：这是高级会话的骨架。
- **答案要点**：类型、输出、输入、参数四件事；共享 Surface 有上限与兼容性要求。
- **自测问题**：`setSessionParameters` 的 key 从哪查？

#### 第 3 步：读 reprocess
- **读什么**：`InputConfiguration.java:59`；`CameraDevice.java:294/1289`。
- **为什么读**：YUV/JPEG 重处理是定制高频需求。
- **答案要点**：输入配置 + TotalCaptureResult + 输入 buffer 生命周期。
- **自测问题**：为什么必须用 `TotalCaptureResult` 而不是 `CaptureResult`？

#### 第 4 步：读多分辨率与 HEIC/RAW/Depth
- **读什么**：`MultiResolutionImageReader.java:74`；`ImageFormat.java:239/285/427/736/781/789`；`StreamConfigurationMap.java:380/1449`；`CameraMetadata.java:589/784`。
- **为什么读**：这些是「机型能力差异」最大的地方。
- **答案要点**：先查能力位与尺寸，再建输出；不支持就回退。
- **自测问题**：HEIC 的 dataSpace 是什么？

#### 动手验证
```bash
adb shell dumpsys media.camera | grep -i -A5 "session\|stream"
adb logcat -s Camera3Device Camera2Client CameraDeviceClient
```

---

## 6. 边界说明

**深入分析**：
- `SessionConfiguration`/`OutputConfiguration`/`InputConfiguration` 的对象模型、reprocess 数据流、离线会话、多分辨率、HEIC/RAW/Depth。

**简要说明**：
- 具体 HAL 如何实现 reprocess/HEIC 合成属于厂商实现，本文只讲框架契约与调用点。
- 高速会话的带宽/功耗细节取决于 SoC，本文不展开。

**明确不做**：
- 不声称所有机型都支持高级会话/多分辨率/HEIC/RAW/Depth；必须运行时查询。
- 不把 `ImageFormat.PRIVATE` 解释成任何具体 YUV 排列。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["高级会话与输出"]
    SELF --> CD["CameraDevice 与会话创建"]
    SELF --> CFG["SessionConfiguration 与 OutputConfiguration"]
    SELF --> HAL["Camera HAL configureStreams"]
    SELF --> BQ["BufferQueue 与消费者"]
    SELF --> CODEC["MediaCodec 与 HEIC 合成"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| CameraDevice | 建会话/建请求 | `createCaptureSession` 243/1185 | 会话生命周期 |
| SessionConfiguration | 会话类型/输出/输入/参数 | `SessionConfiguration.java:47/114/304` | 描述会话 |
| OutputConfiguration | Surface 共享 | `OutputConfiguration.java:655/829/1124` | 多消费者复用一路流 |
| HAL | 流组合协商 | `Camera3Device.cpp:1322`、`ICameraDeviceSession.hal` | 分配 buffer/校验组合 |
| BufferQueue | 输出投递 | `Camera3OutputStream.cpp:341` | 把 buffer 交给消费者 |
| MediaCodec/HEIC | 编码/封装 | `MediaCodec.java:2308`、`HeicCompositeStream.cpp:51` | 录像/HEIC 输出 |

**逐模块业务说明**：
- **CameraDevice**：负责会话与请求的创建，不关心 HAL 内部如何实现。
- **SessionConfiguration/OutputConfiguration**：把「我要什么输出」结构化，是 App 与框架的契约。
- **HAL**：只认 `configureStreams` 的组合与 `StreamBuffer`，不认 App 的对象。
- **BufferQueue**：负责把 HAL 写好的 buffer 交给实际消费者。
- **MediaCodec/HEIC**：是输出的终点，负责压缩/封装。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 `SessionConfiguration` 当新 API**：它只是普通会话的结构化描述。
2. **共享 Surface 不看兼容性**：格式/尺寸/usage 不兼容会在建会话时失败。
3. **reprocess 用 `CaptureResult`**：必须 `TotalCaptureResult`，否则元数据不全。
4. **输入 buffer 提前 close**：HAL 会读到已释放内存。
5. **假设多分辨率/HEIC/RAW/Depth 一定支持**：必须查能力位与 `StreamConfigurationMap`。
6. **频繁重建会话**：`configureStreams` 成本高，能复用就复用。

### 8.2 调试入口

```bash
# 相机能力与流配置
adb shell dumpsys media.camera | grep -i -A10 "stream configuration"

# 会话/请求日志
adb logcat -s Camera3Device Camera2Client CameraDeviceClient CameraService

# HAL 服务
adb shell lshal | grep camera

# 帧率/掉帧
adb shell dumpsys SurfaceFlinger --latency <Surface名>
```

### 8.3 版本差异

- `SessionConfiguration` 从 Android 7.0 开始提供；更早版本只有 `List<Surface>`。
- 多分辨率流与 `MultiResolutionImageReader` 在本基线（Android 13）提供；更早版本没有。
- HEIC 支持随 Android 版本与厂商而异；本基线服务端已有 `HeicCompositeStream`，是否启用取决于产品配置。
- 离线会话依赖 HAL3.2+；HAL1 设备不支持。

### 8.4 面试陷阱

- **陷阱**：「`createCaptureSession` 可以随时加 Surface」——不行，输出组合在会话建立时冻结。
- **陷阱**：「reprocess 就是再拍一张」——不是，它不重新曝光。
- **高分思路**：先讲会话描述对象，再讲 reprocess/离线/多分辨率三条高级链路，最后讲能力查询与回退。

### 8.5 与其他专题的衔接

- 基础会话见 `02_camera2_app`。
- HAL 流配置见 `04_camera_hal`。
- buffer/fence 见 `07_dataflow`。
- 多摄并发见 `10_multicam_concurrency`。
- 排障见 `20_troubleshooting`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「高级会话」从 API 名称记忆变成一条能讲清的链路：先用 ZPD 判断自己卡在「对象模型 / 数据流 / 能力查询」哪一块，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮扛追问与反例、第 3 轮压缩成三句话并迁移到新输出场景。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 Surface、`ImageReader`、会用 `createCaptureSession(List<Surface>)` 建普通会话 | 不看本文能说出「会话建立后输出组合固定」 | 答不出先补 1.1 对象表 |
| 最近发展区（借力可学会） | `SessionConfiguration`/`OutputConfiguration`/`InputConfiguration` 三对象、Surface 共享、reprocess 数据流、`CameraOfflineSession`、`MultiResolutionImageReader`、HEIC/RAW/Depth、流组合校验 | 借助 2.1-2.8 的 `SessionConfiguration.java:114`、`OutputConfiguration.java:655`、`CameraDevice.java:1289`，能口述「普通会话 / reprocess / 离线 / 多分辨率」四条链路 | 先看 2.1/2.2 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | 厂商 HAL 如何实现 reprocess 与 HEIC 合成、高速会话的带宽/功耗 SoC 细节 | 知道它们属于厂商实现与硬件边界即可 | 读第 6 章边界说明；按机型能力查询复核 |

**先行组织者（读前 30 秒）**：把会话想成给摄影棚开一次拍摄档期，先交一张「通告单」——这场是普通拍还是高速拍（`SESSION_REGULAR` / `SESSION_HIGH_SPEED`），几路成片交给谁（`OutputConfiguration` 列表），有没有素材要回炉重做（`InputConfiguration`），哪些机位设置整场不变（`setSessionParameters`）。通告单一经确认，输出组合就冻结，中途加机位只能重新开档期（重建会话、重新 `configureStreams`）。

**本专题 3 个代码锚点（记住这 3 处，三条高级链路就散不了）**：
1. `SessionConfiguration` 构造（`SessionConfiguration.java` 行 114）与 `CameraDevice.java:1185` 的 `createCaptureSession(SessionConfiguration)`：会话的结构化入口。
2. `OutputConfiguration.enableSurfaceSharing`（行 655）、`addSurface`（行 829）、`getMaxSharedSurfaceCount`（行 1124）：一路逻辑输出共享多个消费者。
3. `InputConfiguration`（行 59）与 `CameraDevice.createReprocessCaptureRequest`（行 1289）：reprocess 的输入契约与请求构造。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Parcelable、fence、dataspace 这些词，把「高级会话到底在描述什么」讲明白。

**我的 30 秒人话版**：
> 相机每次开工前，要先填一张「怎么拍」的单子：这场是普通拍还是高速拍、画面输出给哪几个屏幕、要不要拿刚才拍好的素材再加工一遍（而不是重新拍）、哪些设置整场都不用变。单子交上去，相机会按它分配资源并确认能不能做到；开拍以后想换输出对象，只能重新填单子、重新开一场。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「一个输出交给多个屏幕」怎么表达 | `enableSurfaceSharing`（行 655）、`addSurface`（行 829），上限由 `getMaxSharedSurfaceCount`（行 1124）决定（2.2 节） | 默认一个 `OutputConfiguration` 只含一个 Surface；共享后 HAL 只见一条 stream，框架分发给多个消费者 |
| 「拿旧素材再加工」为什么不是再拍一次 | `InputConfiguration`（行 59）+ `createReprocessCaptureRequest`（`CameraDevice.java:1289`）复用 `TotalCaptureResult`（2.3 节） | reprocess 复用原片 3A/镜头元数据，HAL 不再曝光，只做算法/编码 |
| 「相机关了还能继续处理」靠什么 | `CameraOfflineSession`（行 50）、`onReady`（行 64）、`onSwitchFailed`（行 79）、`onIdle`（行 90）、`onClosed`（行 136）（2.4 节） | 离线会话把后处理从相机生命周期解耦；切换失败必须回退普通保存路径 |

**本轮过关标准**：合上文档，能用「通告单：类型 + 输出 + 输入 + 会话参数」讲清三个对象，并说出「为什么加一个输出有时必须重建会话」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`createCaptureSession(List<Surface>)` 已经能用了，为什么还要 `SessionConfiguration`？
   - **答**：它只是把同一个 `configureStreams` 契约参数结构化；但 Surface 共享、输入配置、会话参数只能由 `SessionConfiguration` 表达，普通列表入口无法描述这些。
   - **源码证据**：`SessionConfiguration.java:47-114`（`SESSION_REGULAR` 行 58、构造行 114）与 `CameraDevice.java:1185`；最终仍落到 `Camera3Device.cpp:1322` 的 `configureStreams`（Q1）。
2. **追问**：reprocess 为什么必须传 `TotalCaptureResult`，普通 `CaptureResult` 不行？
   - **答**：重处理要复用原片的全部 3A/色彩/镜头元数据，`CaptureResult` 不保证包含所有 metadata，会导致偏色或曝光不一致。
   - **源码证据**：`InputConfiguration.java` 行 59、`CameraDevice.java` 行 294 / 行 311 / 行 1289，配合 `TEMPLATE_STILL_CAPTURE` 与 `YUV_REPROCESSING` / `PRIVATE_REPROCESSING` 能力位（2.3 节、Q3）。
3. **追问**：共享 Surface 的上限可以写死成 2 吗？共享有什么代价？
   - **答**：上限是设备能力，要查 `getMaxSharedSurfaceCount`（行 1124）；且任一消费者慢，整条 stream 都被背压。
   - **源码证据**：`OutputConfiguration.java` 行 655 / 行 829 / 行 1124；输出投递在 `Camera3OutputStream.cpp:341`（2.2 节、Q2）。
4. **追问**：离线会话是不是所有机型都能切成功？
   - **答**：不是，依赖 HAL3.2+ 实现；`onSwitchFailed`（行 79）表示切换失败，必须回退普通保存；应用进程被杀离线会话也会丢。
   - **源码证据**：`CameraOfflineSession.java` 行 50 / 行 64 / 行 79 / 行 90 / 行 136；1.5 节离线会话边界。
5. **追问**：HEIC、RAW、Depth 是不是 Android 13 上「有类就能用」？
   - **答**：不是，必须查能力位与 `StreamConfigurationMap`：HEIC 看 `ImageFormat.HEIC` 与 `HAL_DATASPACE_HEIF`，RAW 看 `REQUEST_AVAILABLE_CAPABILITIES_RAW`，Depth 看 `REQUEST_AVAILABLE_CAPABILITIES_DEPTH_OUTPUT`，返回空就回退。
   - **源码证据**：`ImageFormat.java:789/427/736`、`StreamConfigurationMap.java:380/1449`、`CameraMetadata.java:589/784`、`HeicCompositeStream.cpp:51`（2.6 节、Q6、Q7）。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`createCaptureSession` 成功后可以随时加 Surface」→ 错。输出组合在会话建立时冻结，要增删只能重建会话（1.2 节、Q10）。
- **反例 2**：「reprocess 就是再拍一张」→ 错。它不重新曝光，HAL 只对输入 buffer 做算法/编码（Q3、8.4 节）。
- **反例 3**：「`SESSION_HIGH_SPEED` 用普通尺寸也能建」→ 错。只接受 `getHighSpeedVideoSizes` 返回的尺寸与 FPS 范围（2.1 节、Q8）。
- **反例 4**：「Android 13 机型一定有 HEIC/多分辨率」→ 错。必须查 `SCALER_MULTI_RESOLUTION_STREAM_CONFIGURATION_MAP` 与 `getOutputSizes(ImageFormat.HEIC)`，不支持就回退普通 `ImageReader`（2.5、2.6 节）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「高级 API」，说不出 `SessionConfiguration` 的三部分（类型/输出/输入+参数）→ 回看 2.1、9.1 节锚点。
2. 把「共享 Surface」和「reprocess 输入」说混 → 回看 2.2、2.3。
3. 说不出 `SessionConfiguration.java:304` 的 `setSessionParameters` 只在建会话时生效，或忘了 `getAvailableSessionKeys` → 回看 2.8、Q9。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清高级会话，并能把同一套「能力查询 → 对象描述 → 重建成本」迁移到新的输出组合。

**三句话压缩版**：
1. **是什么**：Camera2 高级会话用 `SessionConfiguration`（`SessionConfiguration.java:114`）、`OutputConfiguration`（行 112）、`InputConfiguration`（行 59）把「会话类型 + 输出组合 + 输入 + 会话参数」结构化，`CameraDevice.java:1185` 是统一入口。
2. **怎么走**：先查 `StreamConfigurationMap` 的 `getOutputSizes` / `getInputSizes` 与能力位 → 组装配置 → `createCaptureSession` → `configureStreams`（`Camera3Device.cpp:1322`）协商 `HalStream` → 按需走 Surface 共享、reprocess 或离线会话。
3. **为什么/边界**：输出组合在会话建立时冻结，重建要重新 `configureStreams`、分配 buffer/ISP，耗时几十到几百毫秒；厂商 HAL 的 reprocess/HEIC 实现属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部画 `SessionConfiguration` 方框，下面挂三条分支：`OutputConfiguration`（标 `enableSurfaceSharing` 行 655、`addSurface` 行 829、`getMaxSharedSurfaceCount` 行 1124）、`InputConfiguration`（标行 59，接 `createReprocessCaptureRequest` 行 1289）、`setSessionParameters`（行 304）。右侧画 `CameraDevice.createCaptureSession`（行 1185）→ `configureStreams` → `CameraCaptureSession`；底部补三条高级链路：reprocess（行 294）、离线（`CameraOfflineSession` 行 50）、多分辨率（`MultiResolutionImageReader` 行 74）。

**迁移题（换场景仍用同一框架）**：
- 问题：要把「预览 + 录像」从两路独立输出改成共享一路 stream，同时保留拍照输出，应按什么顺序改？
- 参考思路：先用 `StreamConfigurationMap.getOutputSizes` 确认尺寸/格式兼容，再给录像侧 `OutputConfiguration` 调 `enableSurfaceSharing`（行 655）与 `addSurface`（行 829），查 `getMaxSharedSurfaceCount`（行 1124），最后重建一次会话让 `configureStreams` 重新协商；同时确认拍照流仍在 `SCALER_MANDATORY_STREAM_COMBINATIONS` 允许组合内。
- **参考思路的正确性提示**：本文行号均来自 Android 13 / TP1A 基线，具体组合是否支持以设备 `CameraCharacteristics` 为准。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出会话三对象与四条链路（普通、reprocess、离线、多分辨率），并标出关键行号。
2. 解释「为什么 reprocess 必须 `TotalCaptureResult` 且输入 buffer 不能提前 `close`」。
3. 给定一次 `configureStreams` 返回 `UNSUPPORTED_CONFIGURATION`，按 2.7 节五种典型失败给出排查顺序。

**回到原文补课路径**：
- 三对象模型：回看 2.1、2.2、2.8。
- reprocess：回看 2.3、Q3。
- 离线与多分辨率：回看 2.4、2.5、Q4、Q5。
- 格式与能力位：回看 2.6、2.7、Q6-Q8；排障见 `20_troubleshooting`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
