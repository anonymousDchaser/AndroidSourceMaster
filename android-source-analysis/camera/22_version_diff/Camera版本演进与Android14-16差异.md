# Camera 版本演进与 Android 14/15/16 差异（功能 22）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：本库正文以 Android 13 / TP1A（MTK 定制分支）实测为准；本文专门讲 **Android 14（API 34）、Android 15（API 35）、Android 16（API 36）** 的 Camera 变化。
>
> **重要边界**：新版本内容来自公开 AOSP、Android Developers 与 source.android.com 文档，**不是本基线源码实测**；只给文件路径与版本 tag，不给新版本行号，避免把 13 的行号套到 14/15/16 上。落地前请用对应 tag 的源码复核。
>
> 联系邮箱：`lzxDchaser@126.com`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本文不是再讲一遍 Camera2 或 HAL，而是回答三个问题：

1. **Android 13 之后，Camera 栈往哪走了？**
2. **哪些能力是“新版本才有”的，旧 HAL/旧 App 为什么拿不到？**
3. **升级到 14/15/16 时，定制与排障的关注点变成什么？**

一句话：**Android 13 把 Camera HAL 的主干迁到 AIDL；14 把“计算摄影/Ultra HDR/扩展会话”做成平台能力；15 把“暗光预览/闪光强度”下放给 App；16 把“专业曝光/白平衡、HEIC UltraHDR、车载共享相机”继续补齐。**

### 1.2 为什么（Why）——版本差异为什么值得单独讲

1. **HAL 接口分叉**：Android 13 起 Camera HAL 主推 AIDL，13+ 新增能力只保证 AIDL 可用；继续用 HIDL 的厂商 HAL 会在新特性上“看得到 API、拿不到数据”。
2. **API 不是“有类就行”**：Ultra HDR、Low Light Boost、Hybrid AE 等能力都依赖 HAL/ISP/传感器支持，App 必须先查 `CameraCharacteristics`，不能假设存在。
3. **行为变更会破坏旧代码**：Low Light Boost 对输出 Surface 数量、帧率、闪光灯有约束；共享相机模式对 session 类型有限制；照搬 Android 13 的 session 组合可能直接失败。
4. **排障入口变了**：新版本多了 `dumpsys media.camera` 的新字段、AIDL provider 的 `lshal`/VTS 检查、扩展会话的延迟/进度回调；不会看这些证据，只能“重启试试”。
5. **定制成本不同**：App 层加一个 key 与 HAL 层补一条 metadata/stream 组合，代价差一个数量级；版本演进文档要先把“改哪一层”说清。

### 1.3 怎么做（How）——三个维度看版本

| 维度 | 看什么 | 典型问题 |
|---|---|---|
| HAL 契约 | AIDL/HIDL、provider/device/session、metadata、stream combination | 新特性为什么 HIDL 没有 |
| App API | Camera2/NDK/CameraX 的新 key、新 session、新 format | 代码编译过但运行不支持 |
| 行为/兼容 | 输出 Surface 数、帧率、权限、隐私、CTS/VTS | 升级后旧组合失败 |

```mermaid
graph LR
    A13["Android 13 基线"]
    A14["Android 14 API 34"]
    A15["Android 15 API 35"]
    A16["Android 16 API 36"]
    A13 -->|AIDL 主干| A14
    A14 -->|Ultra HDR 与扩展会话| A15
    A15 -->|暗光与闪光强度| A16
    A16 -->|专业曝光与共享相机| A16
```

**评述**：版本演进不是“功能越加越多”，而是“**HAL 能力 → 框架 API → App 行为**”三层同时推进；排障时必须先判断问题卡在哪一层。

### 1.4 版本总表

| 版本 | API | Camera 关键变化 | 对定制/排障的影响 |
|---|---|---|---|
| Android 13 | 33 | AIDL Camera HAL 成为主干；CameraExtension 公开 | HIDL 厂商开始迁移；扩展能力可查 |
| Android 14 | 34 | Ultra HDR `JPEG_R`、CameraExtension 延迟/进度/postview、in-sensor zoom | 新特性优先 AIDL；扩展会话可观测性增强 |
| Android 15 | 35 | Low Light Boost、手动闪光强度、HDR headroom | 暗光预览/录像增强；输出与帧率约束变多 |
| Android 16 | 36 | Hybrid AE、CCT/色调、Motion Photo Intent、Night Mode Indicator、HEIC UltraHDR、车载共享相机 | 专业 3A 控制；多客户端相机成为正式能力 |

---

## 2. 核心代码剖析

> 本节代码为 **API 用法示意**，不是 Android 13 基线源码片段；新版本源码路径见表 2.7。

### 2.1 知识点一：Android 13 起 AIDL 是 Camera HAL 的主干

**变化是什么**：

- Android 13 引入 AIDL Camera HAL（`android.hardware.camera.provider` AIDL、`android.hardware.camera.device` AIDL）。
- 框架同时支持 AIDL 与 HIDL，但 **Android 13 之后新增的 Camera 特性只保证 AIDL 路径可用**。
- Android 14/15/16 继续在 AIDL 上叠加 metadata、stream use case、Ultra HDR、扩展统计等能力；HIDL 侧基本冻结。

**为什么**：

- AIDL 有稳定的版本化接口、NDK backend、更好的 VTS 覆盖；
- HIDL 的 `@3.x` 版本后缀在 buffer 管理、扩展 metadata 上越来越难演进；
- 新特性（如 Ultra HDR 的 `JPEG_R`、扩展会话统计）需要新的 metadata/AIDL 类型，HIDL 不再扩展。

**对定制的影响**：

| 任务 | Android 13 基线 | Android 14+ |
|---|---|---|
| 新增 provider | HIDL 2.6 或 AIDL 均可 | 新特性必须 AIDL |
| 新 metadata | HIDL `types.hal` | AIDL `CameraMetadata.aidl` + `camera_metadata_tags.h` |
| 验证 | `lshal`、`dumpsys media.camera` | 加 `VtsAidlHalCameraProvider_TargetTest` |

**源码位置**：

- `hardware/interfaces/camera/provider/aidl/`
- `hardware/interfaces/camera/device/aidl/`
- `hardware/google/camera/common/hal/aidl_service/`（AOSP 参考实现）
- `frameworks/av/services/camera/libcameraservice/common/aidl/`

**排障提示**：新特性不生效时，先确认设备实际枚举的是 AIDL 还是 HIDL provider；`lshal | grep camera` 只能看到 HIDL，AIDL 要看 `dumpsys media.camera` 与 provider 注册日志。

### 2.2 知识点二：Android 14 的 Ultra HDR 与 `JPEG_R`

**变化是什么**：

- Android 14 引入 Ultra HDR 压缩静态图格式 `ImageFormat.JPEG_R`。
- `JPEG_R` 是普通 JPEG 的超集：SDR 屏按普通 JPEG 显示，HDR 屏可读出增益图（gain map）还原高动态范围。
- AOSP 给出三档实现：软件合成（`JpegRCompositeStream`）、HAL SDR JPEG + P010 增益图、HAL 直接支持 `JPEG_R`。

**为什么**：

- 普通 JPEG 只有 8-bit SDR，无法承载 HDR 的亮度余量；
- `JPEG_R` 兼容旧看图软件，避免“HDR 照片在 SDR 设备上全黑”；
- 10-bit P010 非压缩路径适合 HAL/ISP 直接输出，`JPEG_R` 适合落盘与分享。

**代码示意**：

```java
// API 34+：先查是否有 JPEG_R 输出尺寸
CameraCharacteristics chars = manager.getCameraCharacteristics(cameraId);
StreamConfigurationMap map = chars.get(
        CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
Size[] jpegRSizes = map.getOutputSizes(ImageFormat.JPEG_R);
if (jpegRSizes == null || jpegRSizes.length == 0) {
    // 回退普通 JPEG
}
```

**对定制/排障的影响**：

- 不是所有设备都支持 `JPEG_R`；`getOutputSizes(JPEG_R)` 为空就必须回退。
- 软件合成档位依赖 `ro.camera.enableCompositeAPI0JpegR` 一类属性；不同厂商默认值不同。
- 保存/分享链路要识别 `JPEG_R`，否则会被当成损坏的 JPEG。

**源码位置**：

- `frameworks/base/media/java/android/media/ImageFormat.java`（`JPEG_R`）
- `frameworks/av/services/camera/libcameraservice/api2/`（JpegR/Heic CompositeStream）
- `frameworks/base/core/java/android/hardware/camera2/`（HDR/10-bit 相关 key）
- `hardware/interfaces/camera/`（HAL 侧 `JPEG_R`/P010 能力）

### 2.3 知识点三：Android 14 的 CameraExtension 增强

**变化是什么**：

- **动态延迟估计**：`CameraExtensionSession.getRealtimeStillCaptureLatency()` 让 App 在拍照前知道大概要等多久。
- **处理进度回调**：`CameraExtensionSession.CaptureCallback.onCaptureProcessProgressed()` 报告多帧处理进度。
- **后视预览（postview）**：`ExtensionSessionConfiguration.setPostviewOutputConfiguration()` 允许在最终图出来前先拿一张低延迟预览图。
- **扩展强度**：`CaptureRequest.EXTENSION_STRENGTH` 控制算法强度（如美颜/虚化）。
- **in-sensor zoom**：`SCALER_AVAILABLE_STREAM_USE_CASES_CROPPED_RAW` 让 HAL 在 sensor 内做裁切，而不是只靠 ISP 放大。

**为什么**：

- 多帧夜景/虚化的处理时间不可预测，App 需要进度与延迟估计来做 UI；
- postview 解决“按下快门后长时间黑屏”的体验问题；
- 强度 key 让同一扩展适配不同用户偏好；
- in-sensor zoom 在中低倍率下画质优于纯 digital zoom。

**对定制/排障的影响**：

- 扩展能力仍然要通过 `CameraExtensionCharacteristics.isExtensionSupported()` 查询；
- 延迟/进度回调不是所有 OEM 实现都完整，App 要做空实现兜底；
- postview 的 Surface 生命周期与会话绑定，不能提前释放；
- in-sensor zoom 依赖 HAL 的 stream use case 声明，旧 HAL 不会生效。

**源码位置**：

- `frameworks/base/core/java/android/hardware/camera2/CameraExtensionSession.java`
- `frameworks/base/core/java/android/hardware/camera2/CameraExtensionCharacteristics.java`
- `frameworks/base/core/java/android/hardware/camera2/params/ExtensionSessionConfiguration.java`
- `frameworks/ex/`（Camera Extensions OEM 库与 service-based 示例）

### 2.4 知识点四：Android 15 的 Low Light Boost

**变化是什么**：

- 新增自动曝光模式 `CameraMetadata.CONTROL_AE_MODE_ON_LOW_LIGHT_BOOST_BRIGHTNESS_PRIORITY`（值 6）。
- 它不是“多帧夜景拍照”，而是**实时提亮预览/录像**：暗光下自动提高增益/曝光，亮处自动退出。
- 状态通过 `CaptureResult.CONTROL_LOW_LIGHT_BOOST_STATE` 读取；亮度范围由 `CameraCharacteristics.CONTROL_LOW_LIGHT_BOOST_INFO_LUMINANCE_RANGE` 给出。

**为什么**：

- 夜景扩展解决“拍一张好照片”，但取景、扫码、录像仍看不清；
- Low Light Boost 持续输出提亮后的流，适合预览/视频；
- 与 Night extension 分工：一个管静态多帧，一个管连续流。

**限制（排障重点）**：

- 最多两个输出 Surface（一个预览 + 一个编码/录制）；
- 目标帧率不能高于 30fps；
- 激活时闪光灯/手电筒可能不可用；
- 可能降帧、提高增益，噪声增加；
- 不支持时设置会被回退为 `CONTROL_AE_MODE_ON`，要看 `CaptureResult.CONTROL_AE_MODE` 确认。

**代码示意**：

```java
// API 35+：先查 AE 可用模式
int[] aeModes = chars.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_MODES);
boolean supported = false;
for (int mode : aeModes) {
    if (mode == CameraMetadata.CONTROL_AE_MODE_ON_LOW_LIGHT_BOOST_BRIGHTNESS_PRIORITY) {
        supported = true;
        break;
    }
}
if (supported) {
    builder.set(CaptureRequest.CONTROL_AE_MODE,
            CameraMetadata.CONTROL_AE_MODE_ON_LOW_LIGHT_BOOST_BRIGHTNESS_PRIORITY);
}
```

**源码位置**：

- `frameworks/base/core/java/android/hardware/camera2/CameraMetadata.java`
- `frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java`
- `frameworks/base/core/java/android/hardware/camera2/CaptureResult.java`
- `frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java`

### 2.5 知识点五：Android 15 的手动闪光强度

**变化是什么**：

- `CaptureRequest.FLASH_STRENGTH_LEVEL` 允许在 `FLASH_MODE_SINGLE` / `FLASH_MODE_TORCH` 下手动设置闪光强度。
- 范围来自 `CameraCharacteristics.FLASH_SINGLE_STRENGTH_MAX_LEVEL` / `FLASH_TORCH_STRENGTH_MAX_LEVEL`。
- 默认值来自 `FLASH_SINGLE_STRENGTH_DEFAULT_LEVEL` / `FLASH_TORCH_STRENGTH_DEFAULT_LEVEL`。

**为什么**：

- 旧接口只有“开/关/自动”，无法做“补一点光”的专业控制；
- 不同距离/反射场景需要不同强度，自动闪光容易过曝；
- 与 AE 配合可以在强度不足时用曝光时间/增益补偿。

**约束**：

- 只有 `CONTROL_AE_MODE = ON` 或 `OFF` 时生效；`ON_AUTO_FLASH` 等模式会忽略强度；
- 预捕获请求与最终拍照请求的 AE/闪光模式/强度必须一致；
- 该能力在部分版本带 `@FlaggedApi`，需要确认设备 flag 是否开启。

**源码位置**：

- `frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java`
- `frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java`
- `frameworks/base/core/java/android/hardware/camera2/CaptureResult.java`

### 2.6 知识点六：Android 16 的专业曝光/白平衡与 HEIC UltraHDR

**变化是什么**：

- **Hybrid AE**：`CONTROL_AE_PRIORITY_MODE` 允许“ISO + AE”或“曝光时间 + AE”的半手动模式，配合 `CONTROL_AE_MODE_ON` 使用。
- **CCT/色调**：`COLOR_CORRECTION_MODE_CCT` + `COLOR_CORRECTION_COLOR_TEMPERATURE` / `COLOR_CORRECTION_COLOR_TINT` 提供精确白平衡，替代只有预设的 `CONTROL_AWB_MODE`。
- **Motion Photo Intent**：`ACTION_MOTION_PHOTO_CAPTURE` / `ACTION_MOTION_PHOTO_CAPTURE_SECURE` 标准化动态照片拍摄入口。
- **Night Mode Indicator**：`EXTENSION_NIGHT_MODE_INDICATOR` 让 App 知道何时该切换到夜景扩展。
- **HEIC UltraHDR**：`ImageFormat.HEIC_ULTRAHDR` 把增益图放进 HEIC，兼顾体积与 HDR。
- **车载共享相机**：`CameraManager.openSharedCamera()` / `CameraSharedCaptureSession` 支持多客户端共享同一相机，按优先级决定 primary/secondary。

**为什么**：

- 专业视频/摄影需要半手动 3A，而不是全自动；
- HEIC 比 JPEG 体积小，适合手机大量拍照；
- 车载多屏/多应用需要同时看同一路相机（倒车、DVR、乘客屏）；
- Motion Photo 需要系统级标准入口，避免各厂商自定义。

**共享相机的限制**：

- 只有 primary client 能创建请求/改参数；secondary 只能 start/stop streaming；
- 不支持 burst、extension session、high-speed、offline、reprocess；
- 第三方 App 不一定被允许；
- 更高优先级客户端以普通模式打开时，共享客户端会被驱逐。

**源码位置**：

- `frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java`
- `frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java`
- `frameworks/base/core/java/android/hardware/camera2/CaptureResult.java`
- `frameworks/base/media/java/android/media/ImageFormat.java`
- `frameworks/base/core/java/android/hardware/camera2/CameraManager.java`
- `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java`
- `frameworks/base/core/java/android/hardware/camera2/CameraSharedCaptureSession.java`
- 共享会话配置：`/system_ext/etc/shared_session_config.xml`

### 2.7 知识点七：新版源码位置索引

> 以下路径以 AOSP 主干与 `android-14.0.0_r*` / `android-15.0.0_r*` / `android-16.0.0_r*` tag 为准；**行号不提供**，请按 tag 打开文件核对。

| 版本 | 特性 | 源码路径 |
|---|---|---|
| 13+ | AIDL Camera Provider | `hardware/interfaces/camera/provider/aidl/` |
| 13+ | AIDL Camera Device | `hardware/interfaces/camera/device/aidl/` |
| 13+ | AOSP AIDL HAL 参考实现 | `hardware/google/camera/common/hal/aidl_service/` |
| 14 | Ultra HDR `JPEG_R` | `frameworks/base/media/java/android/media/ImageFormat.java` |
| 14 | JpegR/Heic 合成流 | `frameworks/av/services/camera/libcameraservice/api2/` |
| 14 | CameraExtension 延迟/进度/postview | `frameworks/base/core/java/android/hardware/camera2/CameraExtensionSession.java`、`params/ExtensionSessionConfiguration.java` |
| 14 | 扩展 OEM 库示例 | `frameworks/ex/` |
| 15 | Low Light Boost | `frameworks/base/core/java/android/hardware/camera2/CameraMetadata.java`、`CameraCharacteristics.java`、`CaptureResult.java` |
| 15 | 手动闪光强度 | `frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java`、`CameraCharacteristics.java` |
| 15 | HDR headroom | `frameworks/base/core/java/android/view/Display.java`、`WindowManager` 相关 API |
| 16 | Hybrid AE | `frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java`、`CameraCharacteristics.java` |
| 16 | CCT/色调 | `frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java`、`CameraCharacteristics.java` |
| 16 | Night Mode Indicator | `frameworks/base/core/java/android/hardware/camera2/CaptureResult.java` |
| 16 | HEIC UltraHDR | `frameworks/base/media/java/android/media/ImageFormat.java`、`hardware/interfaces/camera/` |
| 16 | 共享相机 | `frameworks/base/core/java/android/hardware/camera2/CameraManager.java`、`CameraDevice.java`、`CameraSharedCaptureSession.java` |
| 16 | 车载 Camera2 迁移 | `packages/services/Car/`、`/system_ext/etc/shared_session_config.xml` |

### 2.8 知识点八：Camera2 与 CameraX 的版本分工

- **Camera2**：平台 API，能力最全，但每个新 key 都要 App 自己做能力查询与兼容。
- **CameraX**：Jetpack 库，把 Ultra HDR、Low Light Boost、Extensions 封装成更稳定的接口；版本节奏跟 Jetpack 走，不受系统 API 完全绑定。
- **选择建议**：
  - 系统相机/车机 DVR/需要精细控制 → Camera2/NDK；
  - 普通拍照/录像/扫码 → CameraX；
  - 需要 OEM 扩展（BOKEH/NIGHT/HDR） → CameraX Extensions 或 Camera2 CameraExtension，先查支持。

**排障提示**：CameraX 报“不支持”不等于系统不支持；可能是 CameraX 版本、设备 profile、Extension 版本不匹配。先用 Camera2 查 `CameraCharacteristics` 做交叉验证。

---

## 3. 执行流程（版本迁移时间线）

```mermaid
sequenceDiagram
    participant APP as Camera App
    participant CAM2 as Camera2 API
    participant EXT as CameraExtension
    participant HAL as AIDL Camera HAL
    APP->>CAM2: 查 CameraCharacteristics
    CAM2-->>APP: 支持的能力与格式
    APP->>EXT: 查扩展支持
    EXT-->>APP: BOKEH/NIGHT/HDR 与版本
    APP->>CAM2: 创建 session 与请求
    CAM2->>HAL: AIDL configureStreams 与 processCaptureRequest
    HAL-->>CAM2: metadata 与 buffer
    CAM2-->>APP: CaptureResult 与 Image
```

**迁移顺序建议**：

1. 先确认设备 HAL 是 AIDL 还是 HIDL；
2. 再确认目标版本的新 key 在 `CameraCharacteristics` 中是否存在；
3. 最后才改 App 的 session/输出组合，避免“API 有了、HAL 不支持”。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 为什么 Android 13 之后的新 Camera 特性只在 AIDL HAL 上可用？
**常考厂商**：小米 / OPPO / 比亚迪
**考点**：AIDL/HIDL 迁移
**答案**：
- Android 13 引入 AIDL Camera HAL，框架同时兼容 HIDL，但新增 metadata/stream/扩展能力只加在 AIDL 接口上。
- HIDL 的版本化结构难以继续扩展 Ultra HDR、扩展会话统计等新类型。
- 定制新特性时，先确认 provider 是 AIDL；HIDL 只能维持旧能力。
- **加分项**：AIDL 参考实现在 `hardware/google/camera/common/hal/aidl_service/`，VTS 有 `VtsAidlHalCameraProvider_TargetTest`。

### Q2. Ultra HDR 的 `JPEG_R` 与普通 JPEG 有什么区别？
**常考厂商**：Google / 小米
**考点**：HDR 静态图
**答案**：
- `JPEG_R` 是普通 JPEG 的超集，内含 SDR 基础图 + 增益图（gain map）。
- SDR 设备按普通 JPEG 显示，HDR 设备用增益图还原高动态范围。
- Android 14 引入，AOSP 有软件合成、HAL SDR+P010、HAL 直接输出三档实现。
- **加分项**：不是所有设备支持，必须 `getOutputSizes(ImageFormat.JPEG_R)` 查询并回退。

### Q3. Android 14 的 CameraExtension 增强了什么？
**常考厂商**：vivo / 荣耀
**考点**：扩展会话可观测性
**答案**：
- `getRealtimeStillCaptureLatency()` 估计拍照延迟；
- `onCaptureProcessProgressed()` 报告多帧处理进度；
- `setPostviewOutputConfiguration()` 提供低延迟后视预览；
- `EXTENSION_STRENGTH` 控制算法强度；
- in-sensor zoom 通过 `SCALER_AVAILABLE_STREAM_USE_CASES_CROPPED_RAW` 提升中低倍画质。
- **加分项**：扩展能力仍要 `isExtensionSupported()` 查询，OEM 实现不完整时要做兜底。

### Q4. Low Light Boost 与 Night Mode 扩展有什么区别？
**常考厂商**：OPPO / 传音
**考点**：暗光能力分工
**答案**：
- Low Light Boost 是 Android 15 的 AE 模式，实时提亮预览/录像，连续流；
- Night Mode 扩展是多帧拍照，把多张合成一张静态图；
- 前者适合取景、扫码、录像；后者适合拍一张高质量夜景；
- **加分项**：Low Light Boost 最多两路输出、≤30fps，闪光灯可能不可用；Night 扩展受 OEM 支持限制。

### Q5. Low Light Boost 有哪些限制？怎么排障？
**常考厂商**：小米 / 车厂
**考点**：行为约束
**答案**：
- 最多两个输出 Surface；目标帧率不能高于 30fps；闪光/手电可能不可用；
- 可能降帧、提高增益，噪声增加；
- 不支持时设置会回退为 `CONTROL_AE_MODE_ON`，要看 `CaptureResult.CONTROL_AE_MODE`；
- **加分项**：先查 `CONTROL_AE_AVAILABLE_MODES`，再看 `CONTROL_LOW_LIGHT_BOOST_STATE`。

### Q6. Android 15 的手动闪光强度怎么用？
**常考厂商**：OPPO / vivo
**考点**：闪光控制
**答案**：
- `FLASH_STRENGTH_LEVEL` 在 `FLASH_MODE_SINGLE`/`TORCH` 下设置；
- 范围来自 `FLASH_SINGLE_STRENGTH_MAX_LEVEL` / `FLASH_TORCH_STRENGTH_MAX_LEVEL`；
- 只有 `CONTROL_AE_MODE=ON/OFF` 时生效，自动闪光模式会忽略；
- 预捕获与最终拍照的 AE/闪光/强度必须一致；
- **加分项**：部分版本带 `@FlaggedApi`，要确认设备 flag。

### Q7. Android 16 的 Hybrid AE 解决什么问题？
**常考厂商**：Google / 索尼
**考点**：半手动曝光
**答案**：
- 传统 AE 全自动，手动模式又要同时控制 ISO 与曝光时间；
- Hybrid AE 允许“ISO + AE”或“曝光时间 + AE”，保留自动的其余部分；
- 通过 `CONTROL_AE_PRIORITY_MODE` 选择优先级，配合 `CONTROL_AE_MODE_ON`；
- **加分项**：适合专业视频/运动场景，仍需查 `CONTROL_AE_AVAILABLE_PRIORITY_MODES`。

### Q8. Android 16 的 CCT/色调白平衡怎么用？
**常考厂商**：索尼 / 小米
**考点**：专业白平衡
**答案**：
- `COLOR_CORRECTION_MODE_CCT` + `COLOR_CORRECTION_COLOR_TEMPERATURE` / `COLOR_CORRECTION_COLOR_TINT`；
- 需要 `CONTROL_AWB_MODE_OFF`，范围查 `COLOR_CORRECTION_COLOR_TEMPERATURE_RANGE`；
- 相比预设 AWB，可做精细的白平衡调整；
- **加分项**：不是所有设备支持 CCT 模式，先查 `COLOR_CORRECTION_AVAILABLE_ABERRATION_MODES`/相关能力。

### Q9. Android 16 的共享相机模式怎么判定主/从客户端？
**常考厂商**：车厂 / Tier1
**考点**：多客户端相机
**答案**：
- `CameraManager.openSharedCamera()` 打开共享会话，`onOpenedInSharedMode()` 告知 primary/secondary；
- primary 能创建请求/改参数，secondary 只能 start/stop streaming；
- 优先级由框架决定，通常前台/高优先级客户端为 primary；
- 共享会话配置在 `/system_ext/etc/shared_session_config.xml`，不匹配会创建失败。
- **加分项**：不支持 burst/extension/high-speed/offline/reprocess，第三方 App 不一定允许。

### Q10. 从 Android 13 升级到 14/15/16，Camera 定制要检查什么？
**常考厂商**：车厂 / Tier1
**考点**：迁移清单
**答案**：
- HAL：确认 AIDL provider、metadata、stream combination、VTS；
- App：逐个新 key 做 `CameraCharacteristics` 能力查询与回退；
- 行为：输出 Surface 数、帧率、闪光、共享会话限制；
- 排障：`dumpsys media.camera`、`lshal`、扩展延迟/进度回调、Camera ITS；
- **加分项**：不要假设新 API 在所有 OEM 设备可用，按 `Build.VERSION.SDK_INT` + 能力查询双判断。

---

## 5. 新手阅读指引

#### 第 1 步：先确认版本与 HAL 形态
- **读什么**：`lshal | grep camera`、`dumpsys media.camera`、设备 `manifest.xml`。
- **为什么读**：决定你能否使用 14/15/16 的新特性。
- **答案要点**：AIDL provider 才能拿到新 metadata；HIDL 只能维持旧能力。
- **自测问题**：怎么在不看代码的情况下判断设备走 AIDL 还是 HIDL？

#### 第 2 步：读 Android 14 的 Ultra HDR 与 Extension
- **读什么**：`ImageFormat.JPEG_R`、`CameraExtensionSession`、`ExtensionSessionConfiguration`。
- **为什么读**：这是 14 最影响拍照/扩展体验的两块。
- **答案要点**：JPEG_R 兼容 SDR；扩展有延迟/进度/postview/强度。
- **自测问题**：`JPEG_R` 在没有 HDR 屏的设备上怎么显示？

#### 第 3 步：读 Android 15 的 Low Light Boost 与闪光强度
- **读什么**：`CameraMetadata`、`CaptureRequest`、`CameraCharacteristics`。
- **为什么读**：暗光预览/录像与手动闪光是最常见的定制需求。
- **答案要点**：Low Light Boost 是 AE 模式，不是多帧夜景；闪光强度只在手动闪光模式生效。
- **自测问题**：Low Light Boost 为什么最多只能两路输出？

#### 第 4 步：读 Android 16 的专业 3A 与共享相机
- **读什么**：Hybrid AE、CCT/色调、Night Mode Indicator、HEIC UltraHDR、`openSharedCamera`。
- **为什么读**：16 把专业控制与车载多客户端相机做成正式能力。
- **答案要点**：Hybrid AE 是半手动；共享相机 primary/secondary 权限不同。
- **自测问题**：共享相机为什么不能跑 burst/extension session？

#### 动手验证
```bash
adb shell dumpsys media.camera | grep -i -E "aidl|extension|hdr|low.light"
adb shell lshal | grep camera
adb shell cmd media.camera help
```

---

## 6. 边界说明

**深入分析**：
- AIDL/HIDL 分工、Android 14/15/16 的 Camera2 新 key、CameraExtension 增强、Ultra HDR、Low Light Boost、Hybrid AE、共享相机。

**简要说明**：
- 厂商 ISP/算法实现、HAL 内部 3A 调优、Ultra HDR 的具体 gain map 压缩算法只讲作用，不展开。
- CameraX 的版本节奏与 Jetpack 发布绑定，本文只讲它与 Camera2 的分工。
- 车载共享相机的 vendor 配置、权限白名单随产品不同，需按项目确认。

**明确不做**：
- 不把 Android 13 的行号套到 14/15/16；
- 不声称所有设备都支持新 key；
- 不把 CameraX 的行为等同于 Camera2。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    APP["Camera App 或 CameraX"]
    CAM2["Camera2 与 NDK"]
    EXT["CameraExtension"]
    CS["CameraService 与 Camera3Device"]
    HAL["AIDL Camera HAL"]
    ISP["ISP 与 Sensor"]
    APP --> CAM2
    APP --> EXT
    CAM2 --> CS --> HAL --> ISP
    EXT --> CS
    HAL -->|metadata 与 buffer| CS
```

| 关联模块 | 版本变化影响 | 关键路径 | 业务 |
|---|---|---|---|
| Camera2/NDK | 新 key、format、session | `frameworks/base/core/java/android/hardware/camera2/` | App 能力查询与请求 |
| CameraExtension | 延迟/进度/postview/强度 | `frameworks/base/core/java/android/hardware/camera2/CameraExtension*.java` | OEM 计算摄影 |
| CameraService | AIDL provider、session、buffer | `frameworks/av/services/camera/libcameraservice/` | 请求转发与仲裁 |
| Camera HAL | AIDL metadata、stream、Ultra HDR | `hardware/interfaces/camera/` | 真正出图 |
| Media/ImageFormat | JPEG_R/HEIC_ULTRAHDR | `frameworks/base/media/java/android/media/ImageFormat.java` | 落盘/分享 |
| 车载 CarService | 共享相机、优先级 | `packages/services/Car/`、`/system_ext/etc/shared_session_config.xml` | 多客户端相机 |

---

## 8. 教学专家补充

### 8.1 易错点

1. **“编译过就能用”**：新 key 可能不存在或 HAL 不支持，必须查 `CameraCharacteristics`。
2. **把 Low Light Boost 当 Night 扩展**：一个连续流，一个多帧静态图。
3. **把 `JPEG_R` 当普通 JPEG 处理**：保存/分享链路要识别格式，否则显示异常。
4. **忽略输出 Surface/帧率约束**：Low Light Boost、共享相机都有 session 限制。
5. **HIDL 上找新特性**：13+ 新能力只保证 AIDL。

### 8.2 调试入口

```bash
# Camera 服务与能力
adb shell dumpsys media.camera
adb shell cmd media.camera help

# HAL 形态
adb shell lshal | grep camera

# 扩展与 HDR
adb logcat -s CameraService CameraExtensionSession Camera3Device
```

### 8.3 版本差异速记

| 版本 | 记住一句话 |
|---|---|
| 13 | AIDL 成为 Camera HAL 主干 |
| 14 | Ultra HDR + Extension 延迟/进度/postview |
| 15 | 暗光预览增强 + 手动闪光强度 |
| 16 | 半手动 3A + HEIC UltraHDR + 共享相机 |

### 8.4 面试陷阱

- **陷阱**：“Android 14 所有设备都支持 Ultra HDR”——错，必须查格式与 HAL 能力。
- **陷阱**：“Low Light Boost 可以随便开多路输出”——错，最多两路、≤30fps。
- **陷阱**：“共享相机所有 App 都能用”——错，第三方 App 不一定允许，且 session 类型受限。

### 8.5 与其他专题的衔接

- HAL 契约与 AIDL：`camera/04_camera_hal`。
- HAL buffer：`camera/16_hal_buffer_manager`。
- 扩展/虚化/夜景：`camera/12_portrait_bokeh`、`camera/13_night_multiframe`。
- 手机影像：`camera/11_mobile_imaging`、`camera/15_beauty_shader`。
- 排障：`camera/20_troubleshooting`。

---

## 参考来源

- [Camera HAL（AOSP）](https://source.android.com/docs/core/camera/camera3)
- [Camera Extensions（AOSP）](https://source.android.com/docs/core/camera/camerax-vendor-extensions)
- [Ultra HDR（AOSP）](https://source.android.com/docs/core/camera/ultra-hdr)
- [10-bit camera output（AOSP）](https://source.android.com/docs/core/camera/10-bit-camera-output)
- [HDR modes（AOSP）](https://source.android.com/docs/core/camera/hdr-modes)
- [Android 14 features](https://developer.android.com/about/versions/14/features)
- [Android 15 features](https://developer.android.com/about/versions/15/features)
- [Android 16 features](https://developer.android.com/about/versions/16/features)
- [Low Light Boost AE](https://developer.android.com/media/camera/lowlight/low-light-boost-ae)
- [Automotive multi-client cameras](https://source.android.com/docs/automotive/camera/acs/multi-client-cameras)
- [Automotive Camera2 migration](https://source.android.com/docs/automotive/camera/acs/camera2-migration)

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
