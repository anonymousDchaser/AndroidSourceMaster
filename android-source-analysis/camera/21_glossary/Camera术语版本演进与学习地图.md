# Camera 术语、版本演进与学习地图（功能 21）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/core/java/android/hardware/Camera.java`、`frameworks/base/core/java/android/hardware/camera2/`、`hardware/interfaces/camera/`、`frameworks/av/services/camera/libcameraservice/`。
> 一句话摘要：Camera 的术语混乱大多来自「把不同层的名字当成同一层」——API1/API2 是 App 接口，HAL1/HAL3 是硬件抽象层，HIDL/AIDL 是跨进程传输，Camera2/Camera3 不是版本对；先把这张坐标系立起来，后面读任何专题都不会迷路。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

这是一篇**术语表 + 版本演进 + 学习地图**，解决三个入门问题：

1. 看到 API1/API2/CameraX、HAL1/HAL3、HIDL/AIDL、Camera2/Camera3，不知道谁和谁是一层；
2. 看到 PRIVATE/YUV/JPEG/RAW/Depth/HEIC，不知道哪些能给 App、哪些只能给 GPU；
3. 不知道先读哪篇、按什么顺序读，读完能做什么。

### 1.2 为什么（Why）——为什么术语必须先对齐

1. **Camera2 与 Camera3 不是版本对**：Camera2 是 App API，Camera3 是服务端 HAL3 实现。
2. **HAL1 与 HAL3 不是「新老 API」**：它们是 HAL 接口代际，HAL1 已基本退出，HAL3 是当前主线。
3. **HIDL 与 AIDL 不是「功能」**：它们是跨进程接口描述语言；同一套 HAL3 契约可以有两种传输。
4. **PRIVATE 不是「私有 API」**：它是厂商自定义像素格式，App 不能按 YUV 解读。
5. **CameraX 不在 AOSP**：它是 AndroidX 的 App 层库，和系统 Camera 栈不是一层。

### 1.3 怎么做（How）

先记住一张「五层坐标系」：

```text
App 接口层：API1(android.hardware.Camera) / API2(android.hardware.camera2) / CameraX(AndroidX)
服务层：  cameraserver / CameraService / CameraDeviceClient / Camera3Device
HAL 契约层：HAL3（ICameraProvider/ICameraDevice/ICameraDeviceSession/ICameraDeviceCallback）
传输层：  HIDL（hw binder） / AIDL（binder）
硬件层：  sensor / CSI / ISP / 编码器 / AVB 以太网
```

任何名词先问「它在哪一层」，再问「它和谁对接」。

### 1.4 五层坐标系总图

```mermaid
graph TD
    API1["API1 android.hardware.Camera"]
    API2["API2 android.hardware.camera2"]
    CX["CameraX AndroidX"]
    CS["cameraserver 与 CameraService"]
    DEV["Camera3Device"]
    HAL["HAL3 Provider Device Session"]
    HIDL["HIDL 2.4 至 2.7"]
    AIDL["AIDL camera provider"]
    HW["Sensor ISP 编码器 AVB"]
    API1 --> CS
    API2 --> CS
    CX --> API2
    CS --> DEV
    DEV --> HAL
    HAL --> HIDL
    HAL --> AIDL
    HIDL --> HW
    AIDL --> HW
```

### 1.5 本基线事实（先对齐口径）

| 项 | 本基线现状 | 证据 |
|---|---|---|
| HAL 契约 | HIDL 2.6 实跑，AIDL 接口已带但无厂商实现 | `manifest_cameraprovider.xml:2-18`、`device-camera.mk:12-13` |
| HAL 厂商实现 | MTK `mtkcam3` | `vendor/mediatek/proprietary/hardware/mtkcam3/` |
| API1 | 仍可用，走 `Camera2Client` | `api1/Camera2Client.cpp:48` |
| API2 | 主推，走 `CameraDeviceClient` | `api2/CameraDeviceClient.cpp:71` |
| CameraX | 不在本源码树 | 属于 AndroidX，需单独依赖 |
| CameraExtension | 提供 BOKEH/HDR/NIGHT/FACE_RETOUCH | `CameraExtensionCharacteristics.java:114/120/126/100` |

---

## 2. 核心概念剖析

### 2.1 知识点一：API1 / API2 / CameraX 是三代 App 接口

```java
// frameworks/base/core/java/android/hardware/Camera.java 行 158 实测
public class Camera { ... }
```

- **API1**：`android.hardware.Camera`，`Camera.open()` + `setPreviewDisplay()` + `takePicture()`，回调式、配置能力弱。
- **API2**：`android.hardware.camera2`，`CameraManager`/`CameraDevice`/`CameraCaptureSession`/`CaptureRequest`，请求式、能力强、异步。
- **CameraX**：AndroidX 的封装库，基于 Camera2，提供用例（Preview/ImageCapture/VideoCapture）与生命周期管理；**不在 AOSP 源码树**。

| 维度 | API1 | API2 | CameraX |
|---|---|---|---|
| 所属 | 系统框架 | 系统框架 | AndroidX |
| 模型 | 同步/回调 | 异步请求 | 用例 + 生命周期 |
| 能力 | 基础 | 完整 | 常用能力封装 |
| 定制 | 受限 | 可做系统级 | App 层 |

**评述**：系统开发主要面对 API2 与 HAL3；CameraX 是 App 层选型，不是系统定制的主战场。

### 2.2 知识点二：HAL1 / HAL3 是硬件抽象层代际

| 项 | HAL1 | HAL3 |
|---|---|---|
| 接口 | `camera_device`/`camera3_device` 旧结构 | `ICameraProvider`/`ICameraDevice`/`ICameraDeviceSession` |
| 请求模型 | 预览/拍照分立 | 统一 `CaptureRequest`/`CaptureResult` |
| 流配置 | 固定 | `configureStreams` 协商 |
| 现状 | 基本退出 | 当前主线 |

**关键**：HAL3 不是「Camera3 API」，而是**HAL 侧的契约**；App 通过 Camera2 间接使用它。

### 2.3 知识点三：HIDL / AIDL 是传输层，不是功能层

| 项 | HIDL | AIDL |
|---|---|---|
| 传输 | hwbinder | binder |
| 版本 | `@2.4`/`@2.6`/`@2.7` | `android.hardware.camera.provider` v1 |
| 本基线 | 2.6 实跑 | 接口存在，厂商未实现 |
| 迁移 | 老 HAL | 新平台趋势 |

**lazy provider**：`*-service-lazy.rc`（如 `hardware/interfaces/camera/provider/2.4/default/android.hardware.camera.provider@2.4-service-lazy.rc`）让 HAL 按需启动，减少开机常驻内存；`oneshot` + `disabled` 是典型配置。

**评述**：换 HIDL/AIDL 不改变 App API；改的是服务端如何找到并调用 HAL。

### 2.4 知识点四：像素格式决定「谁能读」

```java
// frameworks/base/graphics/java/android/graphics/ImageFormat.java 行 239-789 实测
public static final int JPEG = 0x100;             // 行 239
public static final int YUV_420_888 = 0x23;       // 行 285
public static final int RAW_SENSOR = 0x20;        // 行 427
public static final int DEPTH_POINT_CLOUD = 0x101; // 行 736
public static final int PRIVATE = 0x22;           // 行 781
public static final int HEIC = 0x48454946;        // 行 789
```

| 格式 | 谁能读 | 典型用途 | 注意 |
|---|---|---|---|
| `PRIVATE` | GPU/编码器 | 预览、录像 | App 不能按 YUV 解读 |
| `YUV_420_888` | App/算法 | 取帧、分析 | 必须处理 rowStride/pixelStride |
| `JPEG` | App/文件 | 拍照 | 已是压缩码流 |
| `RAW_SENSOR` | 算法/专业 | RAW 拍照 | 需要 RAW 能力位 |
| `DEPTH_POINT_CLOUD` | 算法 | 深度 | 需要 DEPTH 能力位 |
| `HEIC` | App/文件 | 高效拍照 | 需要 HEIC 支持 |

**能力位**：`CameraMetadata.java:589`（RAW）、`:784`（DEPTH）、`:1062`（LOGICAL_MULTI_CAMERA）、`:1160`（ULTRA_HIGH_RESOLUTION_SENSOR）。

### 2.5 知识点五：对象模型一句话

| 对象 | 一句话 | 关键方法 |
|---|---|---|
| `CameraManager` | 枚举/打开/监听 | `getCameraIdList` 216、`openCamera` 825 |
| `CameraDevice` | 设备句柄 | `createCaptureSession` 243/1185 |
| `CameraCaptureSession` | 会话 | `setRepeatingRequest` 601、`capture` 363 |
| `CaptureRequest` | 一次请求 | `TEMPLATE_PREVIEW` 78、`TEMPLATE_STILL_CAPTURE` 90 |
| `CaptureResult` | 一次结果元数据 | `SENSOR_TIMESTAMP` 3978 |
| `Surface` | 输出/输入载体 | `ImageReader.getSurface` 470 |
| `ImageReader` | 取帧 | `acquireLatestImage` 506 |

### 2.6 知识点六：3A、ISP、metadata 是什么

- **3A**：AE（自动曝光）、AF（自动对焦）、AWB（自动白平衡）。
- **ISP**：图像信号处理器，做去马赛克、降噪、色彩、锐化等。
- **metadata**：`CaptureRequest`/`CaptureResult` 里的 key-value，描述 3A 状态、时间戳、传感器参数。
- **vendor tag**：厂商私有 metadata key，跨项目不可移植。
- **logical/physical camera**：逻辑相机是一个 ID，内部有多颗物理相机；`getPhysicalCameraIds`（`CameraCharacteristics.java:698`）。

### 2.7 知识点七：版本演进时间线（通用）

| 阶段 | 关键变化 | 对开发的影响 |
|---|---|---|
| Android 1.0-4.4 | API1 + HAL1 | 老代码，能力有限 |
| Android 5.0 | API2 + HAL3 | 请求式模型，流配置协商 |
| Android 7.0 | `SessionConfiguration` | 会话描述对象化 |
| Android 9-10 | 多摄、HEIC、Depth 逐步普及 | 能力位与流组合变复杂 |
| Android 11-12 | 包可见性、隐私 | 相机权限/隐私指示器更严 |
| Android 13 | CameraExtension、AIDL camera provider、多分辨率流 | OEM 扩展标准化；传输迁移 |

> 时间线是通用演进，具体版本能力以基线 `CameraCharacteristics` 与 `dumpsys` 为准。

### 2.8 知识点八：按任务查表

| 你要做的事 | 先读 | 关键接口 |
|---|---|---|
| 写一个预览 App | `02_camera2_app`、`demos/01_preview` | `openCamera`/`createCaptureSession` |
| 拍照/录像 | `demos/02_capture`、`03_record` | `TEMPLATE_STILL_CAPTURE`/`MediaCodec` |
| 取 YUV 帧 | `demos/05_yuv`、`07_dataflow` | `ImageReader`/`Image.Plane` |
| 接 AVB 相机 | `06_avb_hal`、`demos/12_bypass_camera2` | `ICameraProvider`/私有 AIDL |
| 优化 CPU/延迟 | `08_performance`、`demos/11_cpu_opt` | PRIVATE/MediaCodec/帧率 |
| 多摄/并发 | `10_multicam_concurrency` | `getPhysicalCameraIds`/并发查询 |
| 水印/滤镜/LUT/美颜 | `11`-`15` | `Canvas`/`SurfaceTexture`/GLES |
| 排障 | `20_troubleshooting` | `dumpsys`/`logcat`/`perfetto` |
| 高级会话/重处理 | `19_advanced_session` | `SessionConfiguration`/`InputConfiguration` |

### 2.9 术语速查表（按字母）

| 缩写/术语 | 全称/含义 | 一句话记忆 |
|---|---|---|
| 3A | AE/AF/AWB | 曝光、对焦、白平衡 |
| AE | Auto Exposure | 自动曝光 |
| AF | Auto Focus | 自动对焦 |
| AWB | Auto White Balance | 自动白平衡 |
| API1 | `android.hardware.Camera` | 旧 App 接口 |
| API2 | `android.hardware.camera2` | 当前 App 接口 |
| Bokeh | 背景虚化 | 需要深度/双摄或 CameraExtension |
| BufferQueue | 缓冲队列 | 生产者/消费者之间的槽位 |
| CameraX | AndroidX 相机库 | App 层封装，不在 AOSP |
| CSI | Camera Serial Interface | Sensor 与 SoC 的物理接口 |
| Fence | 同步栅栏 | 等 buffer 可读/可写 |
| Gralloc | 图形内存分配器 | 分配/映射像素 buffer |
| HAL | Hardware Abstraction Layer | 硬件抽象层 |
| HEIC | High Efficiency Image Container | 高效图片格式 |
| HIDL | HAL Interface Definition Language | hwbinder 传输 |
| AIDL | Android Interface Definition Language | binder 传输 |
| ISP | Image Signal Processor | 图像信号处理器 |
| Metadata | 元数据 | 请求/结果里的 key-value |
| PRIVATE | 厂商私有格式 | 只能给 GPU/编码器 |
| RAW | 原始传感器数据 | 需要 RAW 能力位 |
| Session | 会话 | 输出组合 + 输入 + 参数的运行实例 |
| Surface | 图形缓冲载体 | 生产者写、消费者读 |
| Vendor Tag | 厂商私有 metadata | 跨项目不可移植 |

**用法**：读文档遇到不认识的缩写，先回这张表；表里没有的，按「它在五层坐标系的哪一层」去定位，不要望文生义。

---

## 3. 执行流程：从零学习路线

```mermaid
flowchart LR
    A["阶段1 坐标系"] --> B["阶段2 App 主链"]
    B --> C["阶段3 服务与 HAL"]
    C --> D["阶段4 数据流与性能"]
    D --> E["阶段5 定制与排障"]
    A --> A1["21 术语"]
    B --> B1["02 Camera2 与 demos 01-03"]
    C --> C1["01 03 04 05"]
    D --> D1["07 08 10"]
    E --> E1["06 09 11-20"]
```

**阶段目标**：

1. **坐标系**：能说清 API1/API2/CameraX、HAL1/HAL3、HIDL/AIDL。
2. **App 主链**：能独立写预览/拍照/录像，处理生命周期与线程。
3. **服务与 HAL**：能读懂 open/configure/request/result 的跨进程链路。
4. **数据流与性能**：能解释 buffer/fence/背压，能定位掉帧与 CPU 热点。
5. **定制与排障**：能接 AVB/私有相机，能做水印/滤镜，能按故障树定位。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Camera2 和 Camera3 是什么关系？
**常考厂商**：小米 / 字节
**考点**：分层
**答案**：
- Camera2 是 App 侧 Java API；Camera3 是服务端 HAL3 设备实现；
- 两条入口 `connect`（`CameraService.cpp:1589`）/`connectDevice`（`:1675`）最终都到 `Camera3Device`（`Camera3Device.h:75`）。
- **加分项**：Camera2Client 是 API1 客户端，不是 Camera2 客户端。

### Q2. HAL1 和 HAL3 的区别？
**常考厂商**：OPPO / vivo
**考点**：HAL 代际
**答案**：
- HAL1 是旧 `camera_device` 模型，预览/拍照分立；
- HAL3 是 `ICameraProvider/Device/Session` + `CaptureRequest/Result`，流组合协商；
- 当前主线是 HAL3，HAL1 基本退出。
- **加分项**：HAL3 不是 App API。

### Q3. HIDL 和 AIDL 在相机栈里是什么角色？
**常考厂商**：华为 / 荣耀
**考点**：传输层
**答案**：
- 都是跨进程接口描述；HIDL 走 hwbinder，AIDL 走 binder；
- 本基线 HIDL 2.6 实跑，AIDL 接口存在但无厂商实现；
- 换传输不改变 App API。
- **加分项**：lazy provider 是按需启动。

### Q4. PRIVATE 格式为什么不能按 NV21 读？
**常考厂商**：传音 / 车厂
**考点**：像素格式
**答案**：
- PRIVATE 是厂商自定义格式（`ImageFormat.java:781`），排列由 HAL/gralloc 决定；
- 只能给 GPU/编码器直接消费；
- 要 CPU 读就用 `YUV_420_888`。
- **加分项**：PRIVATE 省 CPU 但不可直接解析。

### Q5. YUV_420_888 为什么有三个 plane？
**常考厂商**：大疆 / 比亚迪
**考点**：YUV 布局
**答案**：
- Y、U、V 三个平面，可能交错/半平面；
- 必须按 `Image.Plane.getRowStride/getPixelStride` 取地址；
- 不能假设 UV 连续。
- **加分项**：NV12/NV21 是 UV 顺序差异。

### Q6. RAW 和 Depth 输出需要什么条件？
**常考厂商**：华为 / 车厂
**考点**：能力位
**答案**：
- RAW 需要 `REQUEST_AVAILABLE_CAPABILITIES_RAW`（`CameraMetadata.java:589`）；
- Depth 需要 `REQUEST_AVAILABLE_CAPABILITIES_DEPTH_OUTPUT`（`:784`）；
- 还要 `StreamConfigurationMap` 支持对应尺寸/格式。
- **加分项**：不是所有机型都有。

### Q7. CameraExtension 是什么？
**常考厂商**：小米 / 荣耀
**考点**：OEM 扩展
**答案**：
- Android 13 的厂商影像能力扩展（BOKEH/HDR/NIGHT/FACE_RETOUCH，`CameraExtensionCharacteristics.java:114/120/126/100`）；
- 独立 `CameraExtensionSession`，不是普通 CaptureRequest key；
- 是否支持取决于 OEM HAL。
- **加分项**：第三方 App 要运行时查询。

### Q8. 逻辑相机和物理相机怎么区分？
**常考厂商**：OPPO / vivo
**考点**：多摄
**答案**：
- 逻辑相机是一个 camera id，内部有多颗物理相机；
- `CameraCharacteristics.getPhysicalCameraIds`（`:698`）；
- 物理相机可用于指定物理流。
- **加分项**：并发能力看 provider 声明。

### Q9. CameraX 和 Camera2 怎么选？
**常考厂商**：字节 / 腾讯
**考点**：App 选型
**答案**：
- CameraX 是 AndroidX 封装，生命周期/用例更省心；
- Camera2 更底层、可控性强；
- 系统定制/ HAL 相关必须懂 Camera2；App 业务可用 CameraX。
- **加分项**：CameraX 不在 AOSP。

### Q10. 学 Camera 应该按什么顺序？
**常考厂商**：通用
**考点**：学习路径
**答案**：
- 先坐标系（本文）→ Camera2 主链（02）→ 服务/HAL（01/03/04）→ 数据流/性能（07/08）→ 定制/排障（06/09/11-20）。
- **加分项**：每阶段配一个 Demo 跑通，再读源码。

---

## 5. 新手阅读指引

#### 第 1 步：背五层坐标系
- **读什么**：本文 1.3/1.4。
- **为什么读**：后面所有名词都挂在这张图上。
- **答案要点**：App/服务/HAL 契约/传输/硬件。
- **自测问题**：Camera3 在哪一层？

#### 第 2 步：分清三组易混名词
- **读什么**：2.1/2.2/2.3。
- **为什么读**：90% 的入门困惑来自这三组。
- **答案要点**：API1/API2/CameraX；HAL1/HAL3；HIDL/AIDL。
- **自测问题**：Camera2Client 是 API 几的客户端？

#### 第 3 步：记住格式与能力位
- **读什么**：2.4/2.6。
- **为什么读**：定制与排障最常卡在格式/能力。
- **答案要点**：PRIVATE/YUV/JPEG/RAW/Depth/HEIC；RAW/Depth/多摄能力位。
- **自测问题**：PRIVATE 能给谁用？

#### 第 4 步：按任务查表
- **读什么**：2.8 与各专题 README。
- **为什么读**：从「学」转到「用」。
- **答案要点**：预览/拍照/取帧/AVB/性能/多摄/排障。
- **自测问题**：接 AVB 相机先读哪篇？

#### 动手验证
```bash
adb shell dumpsys media.camera | head -50
adb shell lshal | grep -i camera
adb shell dumpsys package <相机包名> | grep -i camera
```

---

## 6. 边界说明

**深入分析**：
- 术语分层、版本演进、格式/能力位、对象模型、学习路线。

**简要说明**：
- CameraX 只做概念对比，不展开 AndroidX 源码（不在本基线）。
- 版本时间线是通用演进，具体能力以设备为准。

**明确不做**：
- 不把 CameraX 当 AOSP 模块。
- 不声称所有 Android 13 设备都有 CameraExtension/多分辨率/HEIC。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["术语与学习地图"]
    SELF --> API["App API 层"]
    SELF --> CS["CameraService 层"]
    SELF --> HAL["HAL3 契约层"]
    SELF --> FMT["格式与能力位"]
    SELF --> PATH["学习路线"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| App API | API1/API2/CameraX | `Camera.java:158`、`camera2/*` | 业务调用 |
| CameraService | 连接/仲裁/流 | `CameraService.cpp` | 服务端编排 |
| HAL3 | Provider/Device/Session | `ICameraProvider/ICameraDevice/ICameraDeviceSession` | 硬件抽象 |
| 格式/能力 | ImageFormat/CameraMetadata | `ImageFormat.java`、`CameraMetadata.java` | 数据与能力声明 |
| 学习路线 | 专题/Demo/陪读 | `README.md` | 从零到定制 |

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 Camera2/Camera3 当版本对**：一个是 App API，一个是服务端 HAL3 实现。
2. **把 Camera2Client 当 Camera2 客户端**：它是 API1 兼容实现。
3. **把 HIDL/AIDL 当功能**：它们只是传输。
4. **把 PRIVATE 当 YUV**：PRIVATE 只能给 GPU/编码器。
5. **把 CameraX 当系统模块**：它是 AndroidX。
6. **假设所有 Android 13 都有 CameraExtension/多分辨率**：必须运行时查询。

### 8.2 调试入口

```bash
adb shell dumpsys media.camera | head -80
adb shell lshal | grep -i camera
adb shell dumpsys package <包名> | grep -i camera
adb logcat -s CameraService Camera3Device Camera2Client
```

### 8.3 版本差异

- API2/HAL3 从 Android 5.0 开始；更早是 API1/HAL1。
- `SessionConfiguration` 从 Android 7.0 开始。
- CameraExtension 与多分辨率流在本基线（Android 13）提供；更早版本没有。
- HIDL 与 AIDL 并存是 Android 13 的过渡形态，具体跑哪条看 manifest 与产品包。

### 8.4 面试陷阱

- **陷阱**：「Camera3 是 Camera2 的升级版」——不是，层不同。
- **陷阱**：「HAL3 就是 API3」——没有 API3。
- **高分思路**：先画五层坐标系，再讲每层的名词与契约，最后给学习/排障路径。

### 8.5 与其他专题的衔接

- 架构：`01_architecture`。
- App 接入：`02_camera2_app`。
- 服务：`03_camera_service`。
- HAL：`04_camera_hal`。
- 数据流：`07_dataflow`。
- 排障：`20_troubleshooting`。
- 高级会话：`19_advanced_session`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「术语表」变成「一张能随时定位的坐标系」：先用 ZPD 判断自己是否已能按层归类，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮扛追问与反例、第 3 轮压缩成三句话并迁移到其它子系统。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 Android 有相机、听说过 Camera2 / CameraX / HAL | 不看本文能说出「App 接口和 HAL 不是同一层」 | 答不出先补 1.3 五层坐标系 |
| 最近发展区（借力可学会） | 五层坐标系、API1/API2/CameraX、HAL1/HAL3、HIDL/AIDL、像素格式与能力位、对象模型、版本时间线与学习路线 | 借助 1.4 坐标系与 2.1-2.9，能把任意术语指到某一层并说出「它和谁对接」 | 先背 1.3 坐标系 → 合上文档用术语自测 → 只卡壳处回看 2.1-2.3 |
| 超出当前区（暂不要求） | 各专题的源码细节、CameraX 内部实现、HAL 内部 3A/ISP 调优 | 知道 CameraX 不在 AOSP、内部实现属于后续专题即可 | 读第 6 章边界说明；按 2.8 查表进入对应专题 |

**先行组织者（读前 30 秒）**：把 Camera 栈想成一栋五层楼——一楼硬件（sensor / CSI / ISP / 编码器），二楼传输（HIDL 走 hwbinder 还是 AIDL 走 binder），三楼 HAL 契约层（`ICameraProvider`/`ICameraDevice`/`ICameraDeviceSession`/`ICameraDeviceCallback`），四楼服务层（cameraserver / CameraService / CameraDeviceClient / Camera3Device），五楼 App 接口层（API1 / API2 / CameraX）。见到任何名词先问「它在几楼」，再问「它跟上下哪层接口对接」。

**本专题 3 个代码锚点（记住这 3 处，术语就不会串层）**：
1. `Camera.java` 行 158：API1 的 `android.hardware.Camera`，对应 `Camera.open()` / `setPreviewDisplay()` / `takePicture()`。
2. `CameraService.cpp:1589` 的 `connect` 与 `:1675` 的 `connectDevice`：API1 与 API2 两条入口最终都到 `Camera3Device`（`Camera3Device.h:75`）。
3. `ImageFormat.java` 行 781 的 `PRIVATE` 与行 285 的 `YUV_420_888`：像素格式决定「谁能读」。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 HIDL、Camera2、PRIVATE 这些词，把「为什么相机名词这么乱、记住坐标系就不乱」讲明白。

**我的 30 秒人话版**：
> 相机这套东西名字很多，其实可以按「谁在跟谁说话」分成五层：最上面是手机 App 用的接口，中间是系统服务，再下面是硬件厂商统一承诺的接口，接口靠两种传输方式来跨进程，最底下是真实的镜头和芯片。看懂一个词属于哪一层，就不会把接口版本、传输方式、实现类混成一团。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「Camera2 和 Camera3」是不是新老版本 | `CameraService.cpp:1589`/`:1675` 两条入口最终都到 `Camera3Device`（`Camera3Device.h:75`）；Camera2 是 App API，Camera3 是服务端 HAL3 实现（Q1） | 层不同，不是版本对 |
| 「HIDL 和 AIDL」差在哪 | 传输层：HIDL 走 hwbinder（`@2.4`/`@2.6`/`@2.7`），AIDL 走 binder（`android.hardware.camera.provider` v1）；本基线 HIDL 2.6 实跑（2.3 节） | 换传输不改变 App API，只改服务端如何找到并调用 HAL |
| 「PRIVATE 能不能当 YUV 读」 | `ImageFormat.java:781` 的 `PRIVATE`、`:285` 的 `YUV_420_888`；`PRIVATE` 只能给 GPU/编码器（2.4 节） | 要 CPU 读就用 `YUV_420_888`，并按 `Image.Plane.getRowStride/getPixelStride` 取地址 |

**本轮过关标准**：合上文档，能把 API1/API2/CameraX、HAL1/HAL3、HIDL/AIDL 三组名词准确放进五层坐标系的对应楼层。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`Camera2` 和 `Camera3` 是不同版本吗？
   - **答**：不是。Camera2 是 App 侧 Java API（`android.hardware.camera2`），Camera3 是服务端 HAL3 实现；两条入口 `connect`（`CameraService.cpp:1589`）与 `connectDevice`（`:1675`）最终都到 `Camera3Device`（`Camera3Device.h:75`）。
   - **源码证据**：`CameraService.cpp:1589` / `:1675`、`Camera3Device.h:75`；另外 `Camera2Client` 是 API1 客户端，不是 Camera2 客户端（`api1/Camera2Client.cpp:48`）。
2. **追问**：HIDL 换成 AIDL 会影响 App 的 Camera2 代码吗？
   - **答**：不会。HIDL/AIDL 是传输层，只改服务端如何找到并调用 HAL；本基线 HIDL 2.6 实跑、AIDL 接口存在但厂商未实现，具体跑哪条看 manifest 与产品包。
   - **源码证据**：`manifest_cameraprovider.xml:2-18`、`device-camera.mk:12-13`（1.5 节）；`api2/CameraDeviceClient.cpp:71` 仍走 Camera2。
3. **追问**：为什么 `PRIVATE` 不能按 NV21 读，`YUV_420_888` 又为什么要看 stride？
   - **答**：`PRIVATE` 是厂商自定义格式，排列由 HAL/gralloc 决定，只能给 GPU/编码器；`YUV_420_888` 的 Y/U/V 三个 plane 可能交错，必须按 `Image.Plane` 的 `getRowStride`/`getPixelStride` 取地址。
   - **源码证据**：`ImageFormat.java:781/285`（Q4、Q5）；`CameraMetadata.java:589` 的 RAW 能力位、`:784` 的 DEPTH 能力位（2.4 节）。
4. **追问**：CameraX 是系统模块吗？系统定制该以谁为主？
   - **答**：不是，CameraX 属于 AndroidX，不在本源码树；系统开发主要面对 API2 与 HAL3，CameraX 是 App 层选型。
   - **源码证据**：1.5 节本基线事实表（CameraX「不在本源码树」）、2.1 节评述；`CameraManager.getCameraIdList` 216 / `openCamera` 825 与 `CameraDevice.createCaptureSession` 243/1185 是 API2 对象模型（2.5 节）。
5. **追问**：逻辑相机和物理相机怎么区分？
   - **答**：逻辑相机是一个 camera id，内部有多颗物理相机；物理相机可用于指定物理流，用 `CameraCharacteristics.getPhysicalCameraIds`（`:698`）查。
   - **源码证据**：`CameraCharacteristics.java:698`（2.6 节、Q8）；`CameraMetadata.java:1062` 的 `LOGICAL_MULTI_CAMERA` 能力位（2.4 节）。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「Camera3 是 Camera2 的升级版」→ 错，两者不在同一层（1.2 节、8.4 节）。
- **反例 2**：「HAL3 就是 API3」→ 错，没有 API3（8.4 节）。
- **反例 3**：「CameraX 是 AOSP 的系统模块」→ 错，它是 AndroidX 的 App 层库（8.1 节）。
- **反例 4**：「PRIVATE 是私有 API / 就是 YUV」→ 错，它是厂商自定义像素格式，只能给 GPU/编码器（1.2 节、2.4 节）。
- **反例 5**：「Camera2Client 是 Camera2 的客户端」→ 错，它是 API1 兼容实现（8.1 节）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 把 Camera2 / Camera3 或 HAL1 / HAL3 当成同层的新老版本 → 回看 2.1、2.2、Q1、Q2。
2. 说不出 HIDL 与 AIDL 是传输层，或本基线谁在实跑 → 回看 2.3、1.5、Q3。
3. 把 PRIVATE 与 `YUV_420_888` 的读写边界说反 → 回看 2.4、Q4、Q5。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 Camera 坐标系与学习路线，并能把「先分层再定位」的方法迁移到音频、显示等其它子系统。

**三句话压缩版**：
1. **是什么**：Camera 术语分五层——App 接口（API1/API2/CameraX）、服务（cameraserver/`CameraService`/`CameraDeviceClient`/`Camera3Device`）、HAL3 契约（`ICameraProvider`/`ICameraDevice`/`ICameraDeviceSession`/`ICameraDeviceCallback`）、传输（HIDL/AIDL）、硬件（sensor/CSI/ISP/编码器/AVB）。
2. **怎么走**：任何名词先问「在哪一层」，再问「和谁对接」；平台主链是 App → `CameraService` → `Camera3Device` → HAL3 → 硬件，传输走 HIDL `@2.6`（本基线）或 AIDL。
3. **为什么/边界**：分层是为了不被同名不同层骗到（Camera2 ≠ Camera3、HAL3 ≠ API3、PRIVATE ≠ YUV）；CameraX 在 AOSP 之外，文档定位与版本能力一律以 `dumpsys media.camera`、`lshal | grep -i camera` 与设备 `CameraCharacteristics` 为准。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画五条横带，自上而下：`App 接口层`（`API1 android.hardware.Camera`、`API2 android.hardware.camera2`、`CameraX`）→ `服务层`（`cameraserver` / `CameraService` / `CameraDeviceClient` / `Camera3Device`）→ `HAL 契约层`（`ICameraProvider` / `ICameraDevice` / `ICameraDeviceSession` / `ICameraDeviceCallback`）→ `传输层`（HIDL hwbinder / AIDL binder）→ `硬件层`（sensor / CSI / ISP / 编码器 / AVB）。每层旁边写一个能证明它的命令或行号（`Camera.java:158`、`CameraService.cpp:1589`、`ImageFormat.java:781`）。

**迁移题（换场景仍用同一框架）**：
- 问题：把「先分层再定位」迁移到音频栈，怎么判断一个名词属于 App 接口层、系统服务层还是 HAL 契约层？
- 参考思路：沿用「App API → 系统服务 → HAL 契约 → 传输 → 硬件」五层，先画坐标系再对名字；遇到「版本/协议/格式」先确认它属于哪一层，再谈能力差异，避免像 Camera2/Camera3 那样把不同层当版本对。
- **参考思路的正确性提示**：本文只覆盖 Camera 栈，音频侧类名与版本本文未核，按同一分层方法查音频专题与源码。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出五层坐标系，并把 API1/API2/CameraX、HAL1/HAL3、HIDL/AIDL、Camera2Client/Camera3 各归到正确楼层。
2. 解释 PRIVATE 与 `YUV_420_888` 分别能给谁读、为什么；再补 RAW/DEPTH 各需要哪个能力位（`CameraMetadata.java:589/784`）。
3. 按 2.8 的「按任务查表」给出从「写预览 App」到「高级会话/排障」的阅读顺序。

**回到原文补课路径**：
- 坐标系与易混名词：回看 1.2-1.5、2.1-2.3。
- 格式与能力位：回看 2.4、Q4-Q8。
- 对象模型与版本时间线：回看 2.5-2.7、8.3。
- 学习路线与查表：回看第 3 章、2.8；排障见 `20_troubleshooting`，版本演进见 `22_version_diff`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
