# Camera HAL bring-up 与新芯片接入（功能 17）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`hardware/interfaces/camera/provider/2.4/2.6/ICameraProvider.hal`、`device/3.2/ICameraDevice.hal`、`3.2/ICameraDeviceSession.hal`、`3.2/types.hal`、`system/media/camera/include/system/camera_metadata_tags.h`、`frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java`、`frameworks/av/camera/VendorTagDescriptor.cpp`、`device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml`。
> 一句话摘要：HAL bring-up 不是「写一个 open 函数」，而是把一颗 sensor 的能力翻译成 **Provider 注册、Device/Session 契约、静态 metadata、流组合、vendor tag、manifest/init/sepolicy、CTS/VTS/ITS** 七件事；少一件，App 就可能看不到相机、开不了流，或者过了功能却过不了认证。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Camera HAL bring-up 指「让一台新硬件（新 sensor、新 ISP、新外挂摄像头）被 Android 相机栈识别并可用」。它横跨四个层面：

| 层面 | 产出 | 失败表现 |
|---|---|---|
| 服务注册 | provider 服务、manifest、init.rc | `lshal` 看不到、`getCameraIdList` 为空 |
| HAL 契约 | `ICameraProvider`/`ICameraDevice`/`ICameraDeviceSession` | 能枚举但 open 失败、配流失败 |
| 能力声明 | 静态 metadata、流组合、vendor tag | App 看不到能力、CTS 失败、流配置被拒 |
| 系统集成 | sepolicy、权限、属性、电源/时钟 | avc denied、打开超时、发热/功耗异常 |

### 1.2 为什么（Why）——为什么能力声明比代码更关键

1. **App 先查能力再开流**：`CameraCharacteristics` 的 `INFO_SUPPORTED_HARDWARE_LEVEL`（`CameraCharacteristics.java:4661`）决定 App 认为这是 LEGACY/LIMITED/FULL/LEVEL_3 哪一档。
2. **流组合是硬约束**：`SCALER_MANDATORY_STREAM_COMBINATIONS`（`:3202`）、`SCALER_MANDATORY_CONCURRENT_STREAM_COMBINATIONS`（`:3225`）、`SCALER_MANDATORY_USE_CASE_STREAM_COMBINATIONS`（`:3622`）声明「哪些流能同时开」；声明错了，App 会在 `createCaptureSession` 阶段直接失败。
3. **metadata 是跨进程契约**：HAL 通过 `getCameraCharacteristics` 返回静态 metadata，框架按 `camera_metadata_tags.h` 的 tag 解析；vendor 私有能力必须走 vendor tag，不能占用公开 tag。
4. **HAL 版本决定方法面**：本基线产品包是 HIDL 2.6（`device-camera.mk:12-13`），device session 可能是 3.2-3.7；方法缺失时框架会按版本降级。
5. **认证是交付门槛**：Camera CTS/VTS/ITS 会验证能力声明与实际行为一致；只「能出图」不够。

### 1.3 怎么做（How）

一句话：**先注册 provider 让框架能发现你；再实现 device/session 的最小契约让框架能开流；然后用 metadata 与流组合把「能做什么」声明清楚；最后补 manifest/init/sepolicy 与 CTS/VTS/ITS 验收**。

### 1.4 bring-up 全景

```mermaid
graph TD
    HW["Sensor 与 ISP"]
    HAL["Camera HAL 实现"]
    REG["Provider 注册 manifest init rc"]
    META["静态 metadata 与流组合"]
    TAG["Vendor Tag"]
    FW["CameraService 与 Camera2"]
    TEST["CTS VTS ITS"]
    HW --> HAL
    HAL --> REG
    HAL --> META
    HAL --> TAG
    REG --> FW
    META --> FW
    TAG --> FW
    FW --> TEST
```

**评述**：图中「HAL 实现」只是中间一块；左边是硬件，右边是框架与认证。bring-up 的时间通常花在右边——能力声明、权限、流组合与测试，而不是写 open。

---

## 2. 核心代码剖析

### 2.1 知识点一：Provider 注册——让框架「发现」你

```xml
<!-- device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml 行 2-18 实测 -->
<hal format="aidl">
    <name>android.hardware.camera.provider</name>
    <version>1</version>
    <instance>internal/0</instance>
</hal>
<hal format="hidl">
    <name>android.hardware.camera.provider</name>
    <version>2.6</version>
    <instance>internal/1</instance>
</hal>
```

```cpp
// vendor/mediatek/proprietary/hardware/mtkcam3/main/hal/service/service.cpp 行 130 实测
registerPassthroughServiceImplementation<ICameraProvider>("internal/0");
```

**这段在做什么**：manifest 告诉 VINTF「系统里有这个 HAL」，`service.cpp` 把服务注册到 hwservicemanager。`CameraProviderManager::initialize`（`CameraProviderManager.cpp:153`）先枚举 HIDL（`:162`）再枚举 AIDL（`:167`）。

**为什么容易踩坑**：manifest 的 instance 名必须与服务注册名一致；本基线 manifest 写 HIDL `internal/1`，而 MTK `service.cpp:130` 注册的是 `internal/0`，两者不一致。**实际以 `lshal` / `dumpsys media.camera` 为准**，不要只凭 manifest 判断。

| 检查项 | 命令 | 期望 |
|---|---|---|
| 服务是否存在 | `adb shell lshal \| grep camera` | 看到 provider 实例 |
| manifest 是否声明 | `adb shell cat /vendor/etc/vintf/manifest.xml` | 有 camera.provider |
| 框架是否枚举 | `adb shell dumpsys media.camera` | 有 camera id 与 provider |

### 2.2 知识点二：Device/Session 的最小契约

```cpp
// hardware/interfaces/camera/device/3.2/ICameraDevice.hal 行 82-175 实测
getCameraCharacteristics() generates (Status status, CameraMetadata cameraCharacteristics); // 行 82
setTorchMode(TorchMode mode) generates (Status status);                                      // 行 142
open(ICameraDeviceCallback callback) generates (Status status, ICameraDeviceSession session); // 行 175
```

```cpp
// hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal 行 167 / 245 实测
configureStreams(StreamConfiguration requestedConfiguration)
        generates (Status status, HalStreamConfiguration halConfiguration); // 行 167
processCaptureRequest(vec<CaptureRequest> requests, vec<BufferCache> cachesToRemove)
        generates (Status status, uint32_t numRequestProcessed);             // 行 245
```

**这段在做什么**：`open` 返回 session；`configureStreams` 协商流与 buffer 数；`processCaptureRequest` 收下请求；`processCaptureResult`/`notify` 回结果与事件。

**最小实现顺序**：
1. `getCameraIdList` 返回稳定的 camera id；
2. `getCameraCharacteristics` 返回最小但真实的 metadata；
3. `open` 创建 session；
4. `configureStreams` 回填 `HalStream`（格式、usage、maxBuffers）；
5. `processCaptureRequest` 至少支持一条 PRIVATE/YUV 流；
6. `processCaptureResult` 带 release fence 回帧；
7. `flush/close` 正确释放。

### 2.3 知识点三：静态 metadata 与硬件等级

```c
// system/media/camera/include/system/camera_metadata_tags.h 行 298 / 470 / 908 / 1212 实测
ANDROID_REQUEST_AVAILABLE_CAPABILITIES,        // 行 298
ANDROID_INFO_SUPPORTED_HARDWARE_LEVEL,         // 行 470
ANDROID_REQUEST_AVAILABLE_CAPABILITIES_BACKWARD_COMPATIBLE, // 行 908
ANDROID_INFO_SUPPORTED_HARDWARE_LEVEL_LIMITED, // 行 1212
```

**这段在做什么**：这些 tag 是 HAL 返回给框架的「能力声明」。`INFO_SUPPORTED_HARDWARE_LEVEL` 决定 App 能用哪些 API；`REQUEST_AVAILABLE_CAPABILITIES` 决定 RAW、MANUAL_SENSOR、DEPTH、LOGICAL_MULTI_CAMERA 等能力是否可用。

**常见错误**：
- 声明 FULL 但实际不支持 manual sensor → CTS 失败；
- 声明支持 RAW 但 `configureStreams` 拒绝 RAW 流 → App 崩溃/回退；
- 声明了某个流组合但实际配不出来 → `createCaptureSession` 抛异常。

**正确做法**：按「实际能稳定跑的组合」声明，不按「芯片规格书理论上支持」声明。认证测试会验证声明与行为一致。

### 2.4 知识点四：流组合与并发声明

```java
// frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java 行 3202 / 3225 / 3622 实测
SCALER_MANDATORY_STREAM_COMBINATIONS;                    // 行 3202
SCALER_MANDATORY_CONCURRENT_STREAM_COMBINATIONS;         // 行 3225
SCALER_MANDATORY_USE_CASE_STREAM_COMBINATIONS;           // 行 3622
```

**这段在做什么**：`MandatoryStreamCombination`（`params/MandatoryStreamCombination.java:57`）描述「哪些流可以同时配置」。框架在 `createCaptureSession` 前会校验；并发场景还会查 `CameraManager.getConcurrentCameraIds`（`CameraManager.java:283`）与 `isConcurrentSessionConfigurationSupported`（`:319`）。

**bring-up 检查**：
1. 单相机：预览 + 拍照 + 录像的最小组合是否能配；
2. 双相机：`getConcurrentStreamingCameraIds` 是否返回预期组合；
3. 高分辨率/多分辨率：`SCALER_MANDATORY_MAXIMUM_RESOLUTION_*` 是否声明；
4. 10-bit/HDR：`SCALER_MANDATORY_TEN_BIT_OUTPUT_*` 是否声明。

> 这些 key 在 `CameraMetadataNative.java:666-714` 有 native 映射；HAL 返回的 metadata 会被转换成 `CameraCharacteristics`。

### 2.5 知识点五：Vendor Tag——私有能力的唯一合法入口

```cpp
// hardware/interfaces/camera/provider/2.4/ICameraProvider.hal 行 99 实测
getVendorTags() generates (Status status, vec<VendorTagSection> sections);
```

```cpp
// frameworks/av/camera/VendorTagDescriptor.cpp 行 41 / 220 实测
class VendorTagDescriptor : public Parcelable { ... };   // 行 41
int VendorTagDescriptor::getTagCount() const;            // 行 220
```

**这段在做什么**：HAL 通过 `getVendorTags` 声明私有 tag 的 section/name/type；框架用 `VendorTagDescriptor` 解析并缓存。App 通过 `CameraCharacteristics.getAvailableCaptureRequestKeys` 等接口看到 vendor key。

**规则**：
- 私有能力必须用 vendor tag，不能占用 `ANDROID_*` 公开 tag；
- tag 名一旦发布不能随意改类型；
- vendor tag 的 section 名要与厂商命名空间一致，避免冲突。

### 2.6 知识点六：Sensor/ISP 对接与 HAL 实现落点

本基线厂商 HAL 在 `vendor/mediatek/proprietary/hardware/mtkcam3/`：

| 落点 | 文件 | 作用 |
|---|---|---|
| provider | `main/hal/entry/hidl/provider/2.6/HidlCameraProvider.cpp:365/400/438` | 枚举、拿 device 接口 |
| device/session | `main/hal/entry/hidl/device/3.x/HidlCameraDeviceSession.cpp:333/374/444` | 配流、收请求 |
| service | `main/hal/service/service.cpp:130` | 注册 provider |
| sensor/ISP | 厂商私有 | 上电、时钟、MIPI、ISP 参数 |

**bring-up 顺序建议**：
1. 先用厂商工具确认 sensor 能出 RAW/YUV；
2. 再接 HAL 的 `configureStreams`，只开一条 PRIVATE 流；
3. 再加 metadata，让 `dumpsys media.camera` 看到正确能力；
4. 再加第二路流/拍照/录像；
5. 最后补 vendor tag、3A、闪光灯、多摄。

### 2.7 知识点七：manifest / init.rc / sepolicy 三件套

| 文件 | 作用 | 常见错误 |
|---|---|---|
| `manifest_cameraprovider.xml` | 声明 provider 版本与 instance | instance 与服务注册名不一致 |
| `camerahalserver.rc` | 拉起 HAL 进程、用户/组/优先级 | 用户/组缺 camera/graphics |
| `sepolicy` | 允许 HAL 访问 camera/gralloc/ion/vendor 节点 | avc denied 导致 open 超时 |

**验证**：

```bash
adb shell lshal | grep camera
adb shell dumpsys media.camera | head -80
adb logcat -b all | grep -i avc
adb shell getprop | grep -i camera
```

### 2.8 知识点八：CTS / VTS / ITS 验收

| 测试 | 路径 | 关注点 |
|---|---|---|
| CTS Camera | `cts/tests/camera` | API 行为、metadata、流组合 |
| CTS Verifier | `cts/apps/CameraITS` | 实际成像、3A、格式 |
| VTS Camera HAL | `test/vts-testcase/hal/camera` | HAL 契约、buffer/fence |
| ITS | `cts/apps/CameraITS` | 图像质量、曝光、色彩、噪声 |

**验收顺序**：先 VTS（HAL 契约）→ 再 CTS（API 行为）→ 再 ITS（图像质量）。只跑 CTS 不跑 VTS，容易在 HAL 边界漏问题。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant FW as CameraService
    participant PR as Provider
    participant DV as Device
    participant SS as Session
    participant HAL as Sensor 与 ISP
    FW->>PR: getCameraIdList
    PR-->>FW: camera ids
    FW->>PR: getCameraDeviceInterface
    PR-->>FW: ICameraDevice
    FW->>DV: getCameraCharacteristics
    DV-->>FW: metadata 与能力
    FW->>DV: open callback
    DV-->>FW: ICameraDeviceSession
    FW->>SS: configureStreams
    SS-->>FW: HalStream 与 maxBuffers
    FW->>SS: processCaptureRequest
    SS->>HAL: 配寄存器 等 fence
    HAL-->>SS: 帧完成
    SS-->>FW: processCaptureResult
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Camera HAL bring-up 要做哪几件事？
**常考厂商**：MTK / 高通 / 展锐
**考点**：全流程
**答案**：
- Provider 注册（manifest/init/service）、Device/Session 契约、静态 metadata、流组合、vendor tag、sepolicy、CTS/VTS/ITS。
- **加分项**：能力声明必须与实际行为一致，否则认证失败。

### Q2. 为什么 `getCameraIdList` 为空？
**常考厂商**：小米 / 车厂
**考点**：服务发现
**答案**：
- 先看 `lshal | grep camera` 是否有 provider；
- 再看 manifest 是否声明、instance 是否与服务注册名一致；
- 最后看 `CameraProviderManager::initialize`（153）是否枚举到。
- **加分项**：本基线 manifest 与 `service.cpp:130` 的 instance 可能不一致，以 `lshal` 为准。

### Q3. `INFO_SUPPORTED_HARDWARE_LEVEL` 有什么用？
**常考厂商**：华为 / OPPO
**考点**：能力等级
**答案**：
- 它决定 App 能用哪些 Camera2 能力（LEGACY/LIMITED/FULL/LEVEL_3）。
- 声明过高会导致 CTS 失败；声明过低会限制 App 功能。
- **加分项**：必须与实际支持的 manual sensor/raw/3A 一致。

### Q4. 流组合声明错了会怎样？
**常考厂商**：三星 / 小米
**考点**：configureStreams
**答案**：
- `createCaptureSession` 校验 `SCALER_MANDATORY_STREAM_COMBINATIONS`；不支持会抛异常。
- 并发场景还会查 `getConcurrentCameraIds`/`isConcurrentSessionConfigurationSupported`。
- **加分项**：按实际稳定组合声明，不按规格书理论值。

### Q5. vendor tag 和公开 tag 的边界？
**常考厂商**：MTK / 比亚迪
**考点**：metadata 扩展
**答案**：
- 公开能力用 `ANDROID_*` tag；私有能力必须走 `getVendorTags`（2.4 `:99`）与 `VendorTagDescriptor`。
- 不能占用公开 tag 的 id/type，否则会与 AOSP 冲突。
- **加分项**：vendor tag 一旦发布要兼容，不能随意改类型。

### Q6. 为什么 HAL 能 open 但配流失败？
**常考厂商**：OPPO / vivo
**考点**：configureStreams
**答案**：
- 格式/usage/size 不被 HAL 支持；
- `HalStream.maxBuffers` 为 0 或过小；
- 多流组合超出能力。
- 排查：`dumpsys media.camera`、HAL 日志、`configureStreams` 返回码。

### Q7. manifest 写了但服务起不来，怎么查？
**常考厂商**：车厂 / Tier1
**考点**：init/sepolicy
**答案**：
- 看 `camerahalserver.rc` 是否被 init 拉起；
- 看进程用户/组是否有 camera/graphics 权限；
- 看 avc denied；
- 看 `lshal` 是否有实例。
- **加分项**：manifest 只负责「声明」，init 负责「启动」，两者缺一不可。

### Q8. 新 sensor 接入先做什么？
**常考厂商**：MTK / 高通
**考点**：硬件调试
**答案**：
- 先用厂商工具确认 sensor 上电、MIPI、I2C、出图；
- 再接 HAL 最小流（PRIVATE）；
- 再加 metadata/流组合；
- 最后做 3A/多摄/认证。
- **加分项**：不要一上来就开三路流，先把单流出图跑稳。

### Q9. CTS、VTS、ITS 各测什么？
**常考厂商**：华为 / 小米
**考点**：认证
**答案**：
- VTS：HAL 契约（buffer/fence/metadata）；
- CTS：API 行为与能力声明；
- ITS：图像质量与 3A。
- **加分项**：先 VTS 后 CTS 再 ITS，定位层次清楚。

### Q10. bring-up 最常见的三个坑？
**常考厂商**：车厂 / Tier1
**考点**：工程经验
**答案**：
- instance 名不一致（manifest vs service）；
- 能力声明过高（CTS 失败）；
- sepolicy 缺权限（open 超时/avc denied）。
- **加分项**：每次改 manifest/metadata 都跑一遍 `lshal` + `dumpsys media.camera` + VTS。

---

## 5. 新手阅读指引

#### 第 1 步：先看服务是否被发现
- **读什么**：本文 2.1；`CameraProviderManager.cpp:153-167`。
- **为什么读**：枚举不到，后面都无从谈起。
- **答案要点**：manifest、service 注册、`lshal` 三者要一致。
- **自测问题**：`lshal` 有实例但 `dumpsys media.camera` 没相机，先查什么？

#### 第 2 步：读 Device/Session 契约
- **读什么**：`ICameraDevice.hal:82/142/175`、`ICameraDeviceSession.hal:167/245`。
- **为什么读**：open/配流/请求是 HAL 的最小面。
- **答案要点**：open 返回 session；configureStreams 协商 buffer；processCaptureRequest 只表示收下。
- **自测问题**：`processCaptureRequest` 返回 OK 是否代表出图？

#### 第 3 步：读 metadata 与流组合
- **读什么**：`camera_metadata_tags.h:298/470/908/1212`；`CameraCharacteristics.java:3202/3225/3622/4661`。
- **为什么读**：能力声明决定 App 行为与 CTS。
- **答案要点**：硬件等级、可用能力、流组合必须与实际一致。
- **自测问题**：声明 FULL 但只支持 LIMITED 能力，会怎样？

#### 第 4 步：读 vendor tag 与 sepolicy
- **读什么**：`ICameraProvider.hal:99`、`VendorTagDescriptor.cpp:41/220`；`adb logcat -b all | grep avc`。
- **为什么读**：私有能力与权限是 bring-up 后半段的主要工作。
- **答案要点**：私有能力走 vendor tag；avc denied 先补 sepolicy。
- **自测问题**：vendor tag 能否占用公开 tag 的 id？

#### 动手验证
```bash
adb shell lshal | grep camera
adb shell dumpsys media.camera | head -100
adb shell cat /vendor/etc/vintf/manifest.xml | grep -A5 camera
adb logcat -b all | grep -i avc
```

---

## 6. 边界说明

**深入分析**：
- Provider 注册、Device/Session 最小契约、metadata/流组合、vendor tag、manifest/init/sepolicy、CTS/VTS/ITS。

**简要说明**：
- sensor/ISP 寄存器、MIPI、时钟、电源属于厂商 HAL 内部，本文只讲接入点。
- 某些平台用 XML/CSV 生成 metadata 或 tuning 参数，但 AOSP 运行时契约仍是 `camera_metadata_tags.h` + HAL 返回的 metadata；不要把厂商配置文件当 AOSP 标准。

**明确不做**：
- 不声称所有平台都支持同一组流组合；必须按芯片能力声明。
- 不把「能出图」等同于「bring-up 完成」；认证与稳定性同样重要。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Camera HAL bring-up"]
    SELF --> VINTF["VINTF manifest 与 init"]
    SELF --> CS["CameraService 与 ProviderManager"]
    SELF --> HAL["HAL Provider Device Session"]
    SELF --> META["metadata 与流组合"]
    SELF --> TAG["Vendor Tag"]
    SELF --> TEST["CTS VTS ITS"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| VINTF/init | 服务声明与拉起 | `manifest_cameraprovider.xml`、`camerahalserver.rc` | 让框架发现并启动 HAL |
| CameraService | 枚举/打开/配流 | `CameraProviderManager.cpp:153` | 服务发现与能力缓存 |
| HAL | 契约实现 | `ICameraProvider`/`ICameraDevice`/`ICameraDeviceSession` | 真正驱动硬件 |
| metadata | 能力声明 | `camera_metadata_tags.h`、`CameraCharacteristics.java` | 决定 App 可用能力 |
| vendor tag | 私有扩展 | `getVendorTags`、`VendorTagDescriptor.cpp` | 厂商私有 key |
| CTS/VTS/ITS | 认证 | `cts/tests/camera`、`test/vts-testcase/hal/camera` | 验证声明与行为 |

**逐模块业务说明**：
- **VINTF/init**：manifest 决定「框架能不能发现」，init 决定「进程起不起来」。
- **CameraService**：枚举 provider、缓存 metadata、把 App 请求转到 HAL。
- **HAL**：实现契约、驱动 sensor/ISP、回 buffer/fence。
- **metadata**：把硬件能力翻译成框架能理解的 tag；声明错误会直接导致 CTS 失败。
- **vendor tag**：承载私有能力，避免污染公开 tag。
- **CTS/VTS/ITS**：从契约、API、图像质量三层验收。

---

## 8. 教学专家补充

### 8.1 易错点

1. **manifest 与 service 的 instance 不一致**：本基线就有这个问题，必须用 `lshal` 确认。
2. **能力声明按规格书而不是实测**：CTS 会打回。
3. **只跑 CTS 不跑 VTS**：HAL 边界问题漏掉。
4. **把厂商 metadata XML 当 AOSP 契约**：AOSP 运行时是 tag/struct，XML 只是生成手段。
5. **忽略 sepolicy**：open 超时/avc denied 经常被误判为 HAL 卡死。

### 8.2 调试入口

```bash
adb shell lshal | grep camera
adb shell dumpsys media.camera
adb shell cat /vendor/etc/vintf/manifest.xml | grep -A6 camera
adb logcat -s CameraService CameraProviderManager HidlCameraProvider
adb logcat -b all | grep -i avc
```

### 8.3 版本差异

- HIDL 2.4/2.6 与 AIDL provider 并存；本基线产品包构建 HIDL 2.6。
- device session 3.2-3.7 方法面逐步增加；3.7 有离线 session 与更细 buffer 语义。
- Android 13 的 `SCALER_MANDATORY_*` 比早期版本更细（use case/10-bit/max resolution）。

### 8.4 面试陷阱

- **陷阱**：「HAL 能 open 就算 bring-up 完成」——还要配流、出图、过认证。
- **陷阱**：「manifest 写了服务就会起来」——还要 init.rc 与 sepolicy。
- **高分思路**：按「发现 → 打开 → 配流 → 出图 → 认证」五段讲，每段给一个检查命令。

### 8.5 与其他专题的衔接

- HAL 契约见 `04_camera_hal`。
- buffer 见 `07_dataflow` 与 `16_hal_buffer_manager`。
- 权限/安全见 `18_camera_security`。
- 故障树见 `20_troubleshooting`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
