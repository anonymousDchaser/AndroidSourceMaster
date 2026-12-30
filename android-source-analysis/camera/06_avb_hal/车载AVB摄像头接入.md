# 车载 AVB 摄像头接入（功能 06）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；AOSP 侧接口与行号由基线源码树实测取得，路径均相对 AOSP 根目录。
> 重要前提：**本基线源码树中不存在名为 `avbhal` / `avb_hal` / `AVBHAL` 的模块，也没有 AVB Camera Provider 实现**（全树检索 0 命中）。本文是「把车载 AVB 以太网摄像头接进 Android 相机栈」的**方案设计与落地骨架**，不是对已有代码的解读。
> 核心文件（接口契约）：`hardware/interfaces/camera/provider/2.4/ICameraProvider.hal`、`2.6/ICameraProvider.hal`、`hardware/interfaces/camera/device/3.2/ICameraDevice.hal`、`3.2/ICameraDeviceSession.hal`、`3.2/ICameraDeviceCallback.hal`、`3.2/types.hal`、`hardware/interfaces/camera/provider/aidl/.../ICameraProvider.aidl`、`hardware/interfaces/camera/device/aidl/.../ICameraDeviceSession.aidl`。
> 一句话摘要：AVB 摄像头不是「另一种 Camera2」，而是一路**以太网音视频流**；要让它被 Android 相机栈看见，就在 HAL 层实现一套标准 Camera Provider，把 AVTP 帧解码/拷贝进框架给的 gralloc buffer；若不想走相机栈，就在 App 层用私有 AIDL/JNI 直连 AVB 协议栈。两条路的代价完全不同。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**AVB（Audio Video Bridging）** 是 IEEE 802.1 的一套车载/工业以太网音视频传输标准族，核心成员：

- **IEEE 802.1AS（gPTP）**：全车统一时间基准，精度可到亚微秒级；
- **IEEE 802.1Qat（SRP/MSRP）**：流预留，保证带宽与延迟；
- **IEEE 802.1Qav（FQTSS）**：时间敏感流的排队与整形；
- **IEEE 1722（AVTP）**：音视频传输协议，定义流格式与时间戳；
- **IEEE 1722.1（AVDECC）**：设备发现、枚举与控制。

车载摄像头常见的 AVTP 载荷有三类：

| 载荷 | 典型用途 | 是否压缩 | 备注 |
|---|---|---|---|
| AAF（AVTP Audio Format） | 麦克风/音频 | 否 | 本文不展开 |
| CVF（Compressed Video Format） | H.264/MPEG-TS 摄像头 | 是 | 需要解码器 |
| MJPEG over AVTP | 倒车/环视/ DVR 摄像头 | 是（逐帧 JPEG） | 车机最常见，解码简单 |

**AVB 摄像头**就是「把摄像头模组挂在以太网交换机上，按 AVTP 流发送帧」的设备。它没有 CSI/MIPI 接口，SoC 侧通过以太网 MAC + AVB 协议栈接收。

### 1.2 为什么（Why）——车厂为什么用 AVB 摄像头

1. **布线成本**：一根以太网线同时供电（PoE）与传视频，减少线束重量与接插件。
2. **距离**：CSI 排线通常 30cm 内，以太网可到十几米，适合大巴/卡车/挂车。
3. **确定性延迟**：gPTP + SRP + FQTSS 保证端到端延迟可控，倒车影像要求「挂倒挡到出图」小于 200ms。
4. **多路复用**：一路千兆以太网可承载多路摄像头 + 雷达 + 音频，交换机按流预留带宽。
5. **时间同步**：多路摄像头帧时间戳统一到 gPTP，方便环视拼接/多传感器融合。
6. **可热插拔**：交换机端口插拔可被 AVDECC 发现，适合外挂摄像头/挂车摄像头。

### 1.3 怎么做（How）——两条落地路径

**路径 A：HAL 层接进 Camera 栈（推荐给需要 Camera2/CTS 的场景）**

实现一套标准 Camera Provider（HIDL 2.6 或 AIDL），内部做：

AVTP 收流 → gPTP 时间戳换算 → 抖动缓冲 → MJPEG/H.264 解码 → 写入框架 gralloc buffer → 回填 CaptureResult + fence。

对上层来说，它就是一台普通相机：`CameraManager.getCameraIdList()` 能看到，Camera2/NDK 都能用，`LENS_FACING_EXTERNAL` 表示外挂。

**路径 B：App 层私有服务/JNI 直连（推荐给极致低延迟、私有协议、非标准场景）**

不经过 CameraService/HAL：

AVB 协议栈 → 私有 AIDL 服务或 JNI → 解码 → 写入 App 提供的 Surface / AHardwareBuffer。

对上层来说，它不是一个「相机」，而是一路「视频源」。代价是没有 Camera2 的权限/生命周期/并发管理，全部要自己做。

### 1.4 两条路径全景

```mermaid
graph TD
    AVB["AVB 摄像头 以太网"]
    STACK["AVB 协议栈 gPTP SRP AVTP"]
    HAL["AVB Camera Provider 路径 A"]
    SVC["私有 AIDL 或 JNI 路径 B"]
    CS["CameraService"]
    APP1["Camera2 或 CameraNDK 应用"]
    APP2["私有 SDK 应用"]
    AVB --> STACK
    STACK --> HAL
    STACK --> SVC
    HAL --> CS
    CS --> APP1
    SVC --> APP2
```

**评述**：两条路径的分叉点在「是否经过 CameraService」。路径 A 把 AVB 伪装成相机，享受框架能力；路径 B 把 AVB 当成视频源，享受自由但要自己兜底。

### 1.5 本基线事实与边界（必须写清）

| 项目 | 实测结果 | 证据 |
|---|---|---|
| `avbhal` 模块 | 源码树不存在 | 全树 `grep -ri 'avbhal\|avb_hal\|AVBHAL'` 0 命中 |
| AVB Camera Provider | 不存在 | `hardware/interfaces/camera` 下无 AVB provider |
| 现有 Camera HAL | HIDL 2.6，MTK `camerahalserver` | `device/mediatek/vendor/common/project_manifest/manifest_cameraprovider.xml:10-18`、`device-camera.mk:12-13` |
| AIDL Camera 接口 | 源码已带，但无 AIDL provider 实现 | `hardware/interfaces/camera/provider/aidl/` 只有接口与 VTS |
| AVB 协议栈 | 厂商相关，不在 AOSP | 需按芯片/协议栈手册核实 |

> 因此，本文所有 AVB 侧描述都是「通用事实 + 方案建议」；只有 Camera HAL 侧接口、buffer/fence 语义是源码实测。**不要把方案当成已有实现**。

---

## 2. 核心代码剖析

### 2.1 知识点一：AVB 接收链路的五个阶段

一条 AVB 摄像头流从网线到 Android buffer，通常经过：

1. **gPTP 同步**：SoC 与摄像头/交换机同步到同一时钟域（802.1AS）。
2. **流预留**：MSRP 为这条流预留带宽，FQTSS 给它单独的队列。
3. **AVTP 收包**：按 stream id（MAC + unique id）订阅，校验序列号与 presentation time。
4. **抖动缓冲**：按 presentation time 排序，削掉网络抖动；深度通常 2-3 帧。
5. **解码/拷贝**：MJPEG 解成 YUV，或 H.264 解成 YUV/PRIVATE，再写入 gralloc buffer。

```mermaid
sequenceDiagram
    participant CAM as AVB 摄像头
    participant SW as 车载交换机
    participant NIC as SoC 以太网
    participant ST as AVB 协议栈
    participant HAL as AVB Camera HAL
    participant CS as CameraService
    CAM->>SW: AVTP 流 带 gPTP 时间戳
    SW->>NIC: 按 SRP 预留转发
    NIC->>ST: 收包 去抖动
    ST->>HAL: 帧 与 presentation time
    HAL->>HAL: 解码 与 写 gralloc
    HAL->>CS: processCaptureResult 与 releaseFence
    CS->>CS: 等 fence 后交给消费者
```

**关键点**：AVB 的 presentation time 是「应该显示的时间」，不是「到达时间」。HAL 要用它做帧调度，而不是收到就立刻出图；否则多路拼接会抖动。

### 2.2 知识点二：把 AVB 映射到 Camera HAL 契约

| AVB 概念 | Camera HAL 对应 | 说明 |
|---|---|---|
| 摄像头设备 | `ICameraProvider` 的一个 camera id | 例如 `device@3.7/external/0` |
| 一路流 | `ICameraDeviceSession.configureStreams` 的一条 output stream | 宽高/格式/usage 由框架定 |
| 一帧 | `CaptureRequest` + `StreamBuffer` | 框架给 buffer，HAL 填 |
| 帧时间戳 | `CaptureResult` 的 `SENSOR_TIMESTAMP` | 必须换算到 Android 时间基 |
| 帧完成 | `processCaptureResult` + release fence | 不是「收到包」就完成 |
| 丢帧/超时 | `notify` 的 `ERROR_REQUEST` / `ERROR_BUFFER` | 不要静默丢 |
| 设备插拔 | `ICameraProviderCallback.cameraDeviceStatusChange` | 外部相机必须走热插拔 |

**接口锚点**（实测）：

- Provider 枚举：`hardware/interfaces/camera/provider/2.4/ICameraProvider.hal:121`；
- 拿 device：`ICameraProvider.hal:187`；
- 打开：`hardware/interfaces/camera/device/3.2/ICameraDevice.hal:175`；
- 配流：`ICameraDeviceSession.hal:167`；
- 请求：`ICameraDeviceSession.hal:245`；
- 回结果：`ICameraDeviceCallback.hal:113`；
- 通知：`ICameraDeviceCallback.hal:152`。

### 2.3 知识点三：StreamBuffer 的字段怎么填

```cpp
// hardware/interfaces/camera/device/3.2/types.hal 行 428-508
struct StreamBuffer {
    int32_t streamId;        // 行 434：哪条输出流
    uint64_t bufferId;       // 行 448：buffer 唯一 id，首次出现时带 handle
    handle buffer;           // 行 465：native_handle_t，gralloc 句柄
    BufferStatus status;     // 行 473：OK / ERROR
    handle acquireFence;     // 行 490：HAL 写之前要等
    handle releaseFence;     // 行 508：HAL 写完给消费者等
};
```

- **`buffer` 只在首次出现时非空**：框架第一次把某个 buffer 交给 HAL 时带 handle；之后只给 `bufferId`，HAL 要自己维护 `bufferId → native_handle_t*` 映射（`:436-448` 注释）。
- **`acquireFence`**：HAL 写之前必须等它 signal，否则会覆盖消费者还在读的帧（`:475-490`）。
- **`releaseFence`**：HAL 写完后给一个有效 fence；消费者等它 signal 再读。填 null 表示「已经完成，不用等」（`:492-508`）。
- **`status`**：填不出图时设 `ERROR`，不能返回半帧。

**AVB HAL 的典型填法**：

1. 从 request 里拿到 `outputBuffers`，按 `bufferId` 找到 gralloc handle；
2. 等 `acquireFence`；
3. 解码 MJPEG 到 YUV，`GraphicBufferMapper::lock` 后写入 handle；
4. `unlock`，创建一个 release fence（或 null，如果写完才返回）；
5. 组 `CaptureResult`，`outputBuffers` 里填同一个 `streamId`/`bufferId`、`status=OK`、`releaseFence`；
6. `mCallback->processCaptureResult({result})`。

### 2.4 知识点四：时间戳换算与丢帧策略

```cpp
// hardware/interfaces/camera/device/3.2/types.hal 行 846-882
struct CaptureResult {
    uint32_t frameNumber;     // 行 853：对应 request 的帧号
    uint64_t fmqResultSize;   // 行 860：metadata 走 FMQ 时的大小
    CameraMetadata result;    // 行 882：3A/时间戳/传感器参数
    // ...
};
```

- **时间基**：Android 相机 `SENSOR_TIMESTAMP` 使用 `CLOCK_BOOTTIME` 纳秒。gPTP 时间通常是 TAI/域时间，必须做偏移换算：

```cpp
// 伪代码：gPTP 域时间 -> BOOTTIME
int64_t gptpToBoottime(int64_t gptpNs) {
    // offset 在启动/同步时测量并周期修正
    static std::atomic<int64_t> offsetNs{0};
    return gptpNs + offsetNs.load(std::memory_order_relaxed);
}
```

- **为什么不能直接用到达时间**：多路 AVB 摄像头的到达时间受交换机排队影响，直接用会让环视拼接错位；必须用 presentation time。
- **丢帧策略**：
  - 抖动缓冲满且新帧更晚：丢最旧帧，保留最新（预览优先）；
  - 帧的 presentation time 已过期超过阈值（如 100ms）：丢弃并 `notify(ERROR_REQUEST)`；
  - 解码失败：`notify(ERROR_BUFFER)`，把 buffer 以 `ERROR` 状态还回去；
  - 网络断流：`notify(ERROR_DEVICE)`，等待重连或上报热插拔。
- **不要静默丢帧**：框架的帧率统计、DVR 录像连续性都依赖明确的错误通知。

### 2.5 知识点五：格式选择——MJPEG、YUV 还是 PRIVATE

| 输出格式 | 适用场景 | 优点 | 缺点 |
|---|---|---|---|
| `BLOB`（JPEG） | 拍照、单帧抓拍 | 不需要解码，直接转发 JPEG | 不能预览，不能做图像处理 |
| `YUV_420_888` | 预览、算法、编码 | 可读、通用 | 需要解码 + 可能一次拷贝 |
| `PRIVATE` | 预览、GPU/编码零拷贝 | 性能最好 | 厂商内部格式，App 不可读 |
| `RAW16` | 极少用于 AVB | 保留原始数据 | 带宽/存储爆炸 |

- **MJPEG 源**：如果只做拍照，直接暴露 `BLOB` 流，把 AVTP 载荷原样拷进 buffer（注意 `HAL_PIXEL_FORMAT_BLOB` + `HAL_DATASPACE_V0_JFIF`，见 `types.hal:512-520`）。
- **要预览**：必须解码成 YUV 或 PRIVATE。硬件 JPEG 解码器通常支持输出到 gralloc buffer；没有硬解就用 libjpeg-turbo，但 1080p 30fps 的 CPU 占用会很高。
- **H.264 源**：可以暴露 `BLOB`（H.264 码流）给录像，或解码成 YUV/PRIVATE 给预览；不要假设框架会帮你解码。
- **格式协商**：`configureStreams` 里 HAL 可以回 `overrideFormat`；如果框架请求 YUV 但你只有 PRIVATE，必须在 `HalStream` 里明确改写并保证 `usage` 一致。

### 2.6 知识点六：HAL 层 Provider 骨架（HIDL 2.6）

```cpp
// 文件：vendor/<平台>/camera/avb/AvbCameraProvider.h
#pragma once
#include <android/hardware/camera/provider/2.6/ICameraProvider.h>
#include <android/hardware/camera/device/3.2/ICameraDevice.h>

namespace avb {
using android::hardware::camera::provider::V2_6::ICameraProvider;
using android::hardware::camera::provider::V2_4::ICameraProviderCallback;
using android::hardware::camera::device::V3_2::ICameraDevice;

// 注意：为突出主路径，这里只列 3 个方法；实际继承 2.6 接口还必须覆写
// getVendorTags / getCameraDeviceInterface_V1_x / notifyDeviceStateChange /
// getConcurrentStreamingCameraIds / isConcurrentStreamCombinationSupported 等全部纯虚方法。
class AvbCameraProvider : public ICameraProvider {
public:
    // 行 80 契约：注册热插拔回调
    android::hardware::Return<android::hardware::camera::common::V1_0::Status>
    setCallback(const android::sp<ICameraProviderCallback>& callback) override;

    // 行 121 契约：枚举相机
    android::hardware::Return<void> getCameraIdList(getCameraIdList_cb cb) override;

    // 行 187 契约：按名字返回 device
    android::hardware::Return<void> getCameraDeviceInterface_V3_x(
            const android::hardware::hidl_string& name,
            getCameraDeviceInterface_V3_x_cb cb) override;

private:
    std::mutex mLock;
    android::sp<ICameraProviderCallback> mCallback;
    // streamId -> AvbStream 的映射；每个 stream 一个接收线程
    std::unordered_map<std::string, std::shared_ptr<AvbStream>> mStreams;
};
} // namespace avb
```

```cpp
// 文件：vendor/<平台>/camera/avb/AvbCameraSession.cpp（节选）
// 说明：只展示「请求 -> 出帧」的关键路径，错误处理与线程池从简。
android::hardware::Return<void> AvbCameraSession::processCaptureRequest(
        const hidl_vec<V3_2::CaptureRequest>& requests,
        const hidl_vec<V3_2::BufferCache>& cachesToRemove,
        processCaptureRequest_cb cb) {
    uint32_t processed = 0;
    for (const auto& req : requests) {
        // 1. 记录 frameNumber -> 本次请求的 buffer 映射
        PendingFrame pending;
        pending.frameNumber = req.frameNumber;
        for (const auto& buf : req.outputBuffers) {
            auto* handle = mBufferMap.lookup(buf.bufferId, buf.buffer);
            if (handle == nullptr) {
                cb(V3_2::Status::ILLEGAL_ARGUMENT, processed);
                return {};
            }
            pending.outputs.push_back({buf.streamId, buf.bufferId, handle, buf.acquireFence});
        }

        // 2. 投递到 AVB 接收/解码线程；解码线程按 presentation time 出帧
        mDecoder->submit(pending);
        ++processed;
    }
    cb(V3_2::Status::OK, processed);
    return {};
}
```

```cpp
// 文件：vendor/<平台>/camera/avb/AvbDecoder.cpp（节选）
// 说明：解码完成后的回帧路径。
void AvbDecoder::onFrameDecoded(const DecodedFrame& frame) {
    // 3. 等 acquireFence（生产代码用 sync_wait，带超时）
    for (auto& out : frame.outputs) {
        if (out.acquireFence.getNativeHandle() != nullptr) {
            sync_wait(out.acquireFence.getNativeHandle()->data[0], 1000);
        }
        // 4. 写 gralloc buffer
        android::GraphicBufferMapper& mapper = android::GraphicBufferMapper::get();
        void* dst = nullptr;
        mapper.lock(out.handle, GRALLOC_USAGE_SW_WRITE_OFTEN, {}, &dst);
        memcpy(dst, frame.yuv.data(), frame.yuv.size());
        mapper.unlock(out.handle);
    }

    // 5. 组 CaptureResult
    V3_2::CaptureResult result;
    result.frameNumber = frame.frameNumber;
    result.result = buildMetadata(frame);   // SENSOR_TIMESTAMP/EXPOSURE_TIME 等
    for (auto& out : frame.outputs) {
        V3_2::StreamBuffer sb;
        sb.streamId = out.streamId;
        sb.bufferId = out.bufferId;
        sb.buffer = nullptr;                 // 返回时必须为 null
        sb.status = V3_2::BufferStatus::OK;
        sb.acquireFence = nullptr;           // 输出 buffer 必须为 null
        sb.releaseFence = frame.releaseFence; // 有效 fence 或 null
        result.outputBuffers.push_back(sb);
    }
    result.inputBuffer.streamId = -1;
    mCallback->processCaptureResult({result});

    // 6. SHUTTER 通知要尽早发，框架据此起算曝光时间
    V3_2::NotifyMsg msg;
    msg.type = V3_2::MsgType::SHUTTER;
    msg.msg.shutter.frameNumber = frame.frameNumber;
    msg.msg.shutter.timestamp = frame.boottimeNs;
    mCallback->notify({msg});
}
```

**这段代码的关键约束**（全部来自 `types.hal` 实测）：

1. 返回的 `StreamBuffer.buffer` 必须为 null（`:460-464`、`:891-893`）；
2. 输出 buffer 的 `acquireFence` 必须为 null（`:911`）；
3. `releaseFence` 必须是有效 fence 或 null（`:492-508`）；
4. `processCaptureResult` 可以拆多次调用，但同一 `frameNumber` 的 buffer 必须最终交齐（`:895-900`）；
5. `SHUTTER` 要尽早发，否则框架不会把 buffer 派发给 App（`:924-929`）。

### 2.7 知识点七：App 层私有服务/JNI 方案

如果不想走 CameraService，App 层有两种做法：

**做法 B1：私有 AIDL 服务 + Surface**

```java
// 文件：vendor/<平台>/camera/avb/IAvbCameraService.aidl
package vendor.<平台>.camera.avb;
import android.view.Surface;

interface IAvbCameraService {
    // 返回可用 AVB 流 id
    String[] getStreamIds();
    // App 传入 Surface，服务把解码后的帧直接写进 BufferQueue
    IAvbCamera open(String streamId, in Surface surface);
}

interface IAvbCamera {
    void start();
    void stop();
    void close();
}
```

- **优点**：零拷贝到 App 的 `Surface`（SurfaceView/TextureView/ImageReader 都行）；App 不需要理解 AVB。
- **缺点**：没有 Camera2 的权限模型、并发管理、生命周期；谁先 `open` 谁占用流，第二个 client 必须自己拒绝。
- **SELinux**：服务是 vendor 域，App 是 untrusted_app，需要 `binder_call`、`surfaceflinger` 相关权限；不要给 App 直接访问 `/dev/avb*`。

**做法 B2：JNI 直连厂商 AVB 库**

```cpp
// 文件：vendor/<平台>/camera/avb/jni/AvbJni.cpp（节选）
extern "C" JNIEXPORT jlong JNICALL
Java_com_example_avbcamera_AvbNative_open(JNIEnv* env, jclass, jstring streamId) {
    const char* id = env->GetStringUTFChars(streamId, nullptr);
    AvbReceiver* r = avb_receiver_create(id);   // 厂商协议栈 API
    env->ReleaseStringUTFChars(streamId, id);
    return reinterpret_cast<jlong>(r);
}

extern "C" JNIEXPORT void JNICALL
Java_com_example_avbcamera_AvbNative_start(JNIEnv* env, jclass, jlong handle, jobject surface) {
    auto* r = reinterpret_cast<AvbReceiver*>(handle);
    ANativeWindow* window = ANativeWindow_fromSurface(env, surface);
    avb_receiver_start(r, window);   // 厂商库直接写 Surface 或回调 YUV
    ANativeWindow_release(window);
}
```

- **优点**：延迟最低，能直接用厂商的零拷贝/硬解接口。
- **缺点**：每个 App 都要集成 so；协议栈版本碎片化；权限与 SELinux 更麻烦；无法被 Camera2/CTS 识别。

### 2.8 知识点八：接入配置清单

| 步骤 | 文件 | 内容 |
|---|---|---|
| 1 | `vendor/<平台>/camera/avb/Android.bp` | `cc_binary`/`cc_library_shared`，链接 provider 2.6、device 3.2、gralloc mapper、解码库 |
| 2 | `avb-camera-provider.rc` | `service avb-camera-provider /vendor/bin/hw/avb-camera-provider`，`class hal`，`user cameraserver`，`group camera` |
| 3 | 设备 manifest | 增加 `<hal format="hidl"><name>android.hardware.camera.provider</name><version>2.6</version><instance>external/0</instance>` |
| 4 | `device.mk` | `PRODUCT_PACKAGES += avb-camera-provider` |
| 5 | sepolicy | 新域 `hal_camera_server` 或复用；放行 AVB socket/字符设备、gralloc、binder |
| 6 | 权限 | 若走 Camera2，App 仍需 `android.permission.CAMERA`；vendor 服务不需要 |
| 7 | 验证 | `lshal | grep camera`、`dumpsys media.camera`、`CameraManager.getCameraIdList()` |

**manifest 写法**（对齐本基线 HIDL 2.6 的风格，`manifest_cameraprovider.xml:10-18`）：

```xml
<hal format="hidl">
    <name>android.hardware.camera.provider</name>
    <transport>hwbinder</transport>
    <version>2.6</version>
    <interface>
        <name>ICameraProvider</name>
        <instance>external/0</instance>
    </interface>
</hal>
```

> `external/0` 这个 type 很重要：框架会把 `LENS_FACING_EXTERNAL` 的相机按外部相机处理，允许热插拔；不要冒充 `internal`，否则会和内置相机抢 id。

### 2.9 知识点九：CameraNDK vs 真绕过 Camera2

这是最容易混淆的地方，必须分清：

| 方案 | 是否经过 CameraService | 是否经过 Camera HAL | 能否用 Camera2/NDK | 典型用途 |
|---|---|---|---|---|
| Java Camera2 | 是 | 是 | 是 | 标准 App |
| Camera NDK | 是 | 是 | 是（C 接口） | 原生渲染/编码 |
| HAL 层 AVB Provider | 是 | 是（你实现） | 是 | 需要 CTS/多 App |
| App 层私有 AIDL | 否 | 否 | 否 | 私有低延迟 |
| App 层 JNI 直连 | 否 | 否 | 否 | 极致低延迟/私有协议 |

**结论**：

- **CameraNDK 不是绕过**，它只是换语言；
- **真正绕过**是「私有服务/JNI 直连」，代价是失去框架能力；
- 如果目标是「让 AVB 摄像头像普通相机一样被 App 使用」，唯一正解是 HAL 层 Provider；
- 如果目标是「倒车影像 100ms 内出图，且只有一个 App 用」，App 层直连更合适。

### 2.10 选型表

| 需求 | 推荐路径 | 理由 |
|---|---|---|
| 需要 Camera2/CTS/GMS | HAL 层 Provider | 框架识别为标准相机 |
| 多个 App 共享同一路流 | HAL 层 Provider | CameraService 做并发/权限 |
| 倒车影像极致低延迟 | App 层 JNI/AIDL | 少两次跨进程与一次 buffer 转手 |
| 私有协议/加密流 | App 层私有服务 | 不污染标准相机栈 |
| 快速原型 | App 层 JNI | 不用改 manifest/init/sepolicy |
| 需要录像/拍照/预览统一 | HAL 层 Provider | 一套流配置搞定 |
| 需要与内置相机同时开 | 看 HAL 并发能力 | 2.6 `getConcurrentStreamingCameraIds` |

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 HAL 层路径

```mermaid
sequenceDiagram
    participant APP as Camera2 应用
    participant CS as CameraService
    participant PR as AVB Provider
    participant SE as AVB Session
    participant AV as AVB 协议栈
    participant CAM as AVB 摄像头
    APP->>CS: openCamera external 0
    CS->>PR: getCameraDeviceInterface_V3_x
    PR-->>CS: ICameraDevice
    CS->>SE: configureStreams
    SE->>AV: 订阅 stream 与分配抖动缓冲
    SE-->>CS: HalStream 列表
    CS->>SE: processCaptureRequest
    AV->>CAM: 已订阅的 AVTP 流
    CAM-->>AV: 帧 与 presentation time
    AV-->>SE: 解码后的 YUV
    SE->>SE: 写 gralloc 与组 CaptureResult
    SE-->>CS: processCaptureResult 与 releaseFence
    CS-->>APP: onCaptureCompleted 或 ImageReader
```

### 3.2 App 层路径

```mermaid
sequenceDiagram
    participant APP as 私有 SDK 应用
    participant SV as 私有 AIDL 服务
    participant AV as AVB 协议栈
    participant CAM as AVB 摄像头
    APP->>SV: open streamId 与 Surface
    SV->>AV: 订阅 stream
    AV->>CAM: AVTP 订阅
    CAM-->>AV: 帧
    AV-->>SV: 解码后的帧
    SV->>APP: 写入 Surface 的 BufferQueue
    APP->>APP: SurfaceView 或 ImageReader 消费
```

**读图要点**：HAL 路径多两次 binder（App→CameraService→HAL），但换来权限、并发、生命周期；App 路径少两次 binder，但所有管理都要自己做。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. AVB 摄像头和普通 MIPI 摄像头在 Android 里本质区别是什么？
**常考厂商**：比亚迪 / 蔚来 / 理想
**考点**：数据源与 HAL 边界
**答案**：
- MIPI 摄像头由 ISP/CSI 驱动直接出帧，HAL 只做 3A 与格式转换；
- AVB 摄像头是网络流，HAL 还要做「收流、抖动缓冲、解码、时间戳换算」；
- 对 CameraService 来说两者都是 `ICameraProvider`，没有区别。
- **加分项**：AVB 的 presentation time 必须换算到 `CLOCK_BOOTTIME`，否则多路拼接错位。

### Q2. 为什么 AVB 摄像头一般注册成 `external` 而不是 `internal`？
**常考厂商**：车厂 / Tier1
**考点**：相机类型与热插拔
**答案**：
- `external` 允许热插拔，符合 AVB 摄像头可插拔/挂车场景；
- `internal` 的 id 分配与内置相机冲突，框架会按固定规则枚举；
- `LENS_FACING_EXTERNAL` 在 `CameraCharacteristics.LENS_FACING`（`CameraCharacteristics.java:1604`）体现。
- **追问**：external 相机必须在 `ICameraProviderCallback.cameraDeviceStatusChange` 上报插拔。

### Q3. AVB HAL 返回 buffer 时哪些字段必须为 null？
**常考厂商**：华为 / 小米
**考点**：StreamBuffer 契约
**答案**：
- 返回的 `StreamBuffer.buffer` 必须为 null（`types.hal:460-464`、`:891-893`）；
- 输出 buffer 的 `acquireFence` 必须为 null（`:911`）；
- `inputBuffer` 没有时 `streamId = -1`。
- **加分项**：`releaseFence` 可以是有效 fd 或 null，但绝不能填一个未 signal 的假 fd。

### Q4. AVB 帧的时间戳怎么变成 `SENSOR_TIMESTAMP`？
**常考厂商**：车企 / 大疆
**考点**：时间基换算
**答案**：
- gPTP 时间域 → `CLOCK_BOOTTIME` 偏移换算；
- 偏移在启动/同步时测量，周期性修正；
- 用 presentation time，不用到达时间。
- **追问**：偏移漂移怎么办？用 gPTP servo 的输出持续校正，并在超过阈值时重同步。

### Q5. MJPEG 流要预览，HAL 应该输出什么格式？
**常考厂商**：OPPO / 车厂
**考点**：格式与解码
**答案**：
- 预览用 `YUV_420_888` 或 `PRIVATE`；拍照可直接 `BLOB`（JPEG）。
- `BLOB` 需要 `HAL_PIXEL_FORMAT_BLOB` + `HAL_DATASPACE_V0_JFIF`（`types.hal:512-520`）。
- **加分项**：硬解输出到 gralloc 可以零拷贝；软解 1080p30 很吃 CPU，见专题 08。

### Q6. AVB 流丢包/超时怎么上报？
**常考厂商**：理想 / 小鹏
**考点**：错误通知
**答案**：
- 请求超时：`notify(ERROR_REQUEST)`；
- buffer 解码失败：`notify(ERROR_BUFFER)`，buffer 以 `ERROR` 状态返回；
- 设备断流：`notify(ERROR_DEVICE)`，并视情况上报热插拔。
- **加分项**：不要静默丢帧，框架的帧率统计与 DVR 连续性依赖错误通知。

### Q7. 多个 App 同时打开同一路 AVB 摄像头会怎样？
**常考厂商**：小米 / 蔚来
**考点**：并发与独占
**答案**：
- 走 HAL：CameraService 默认独占，第二个 client 被拒；除非 HAL 声明并发。
- 走私有服务：服务自己决定，通常第二个 `open` 返回 busy。
- **追问**：AVB 流本身是组播，可以多订阅，但解码/带宽会翻倍；不要用组播能力掩盖并发问题。

### Q8. AVB HAL 的 `configureStreams` 要注意什么？
**常考厂商**：车厂 / Tier1
**考点**：流协商
**答案**：
- 框架给的宽高/格式可能不是 AVB 源的原生分辨率，要回 `overrideFormat` 或做缩放；
- `maxBuffers` 要按解码延迟与抖动缓冲给，不能照抄 3；
- `usage` 要与 gralloc 分配一致，否则 GPU/编码器采样失败。
- **加分项**：多路 AVB 时要在 `HalStream.physicalCameraId` 里标清归属。

### Q9. 为什么不能把 AVB 帧直接 memcpy 给 App 的 Surface？
**常考厂商**：大疆 / 车企
**考点**：buffer 生命周期
**答案**：
- Surface 的 BufferQueue 有自己的 buffer 生命周期与 fence；直接 memcpy 会绕过同步；
- 正确做法是 `dequeueBuffer` → 写 → `queueBuffer`，或用 `AHardwareBuffer`/`ANativeWindow` API；
- HAL 路径则由框架分配 gralloc，HAL 只负责填。
- **追问**：`ANativeWindow_fromSurface` 拿到的 window 要 `release`，但 reader 的 window 不要。

### Q10. 如果 AVB 协议栈只提供「回调 YUV」，HAL 怎么接？
**常考厂商**：Tier1 / 车厂
**考点**：适配层设计
**答案**：
- 在 HAL 内起一个接收线程，把回调帧放进有界队列；
- `processCaptureRequest` 只登记 pending frame，不阻塞；
- 解码/拷贝线程按 presentation time 取帧，写 gralloc，回 `processCaptureResult`；
- **加分项**：队列要有背压与丢帧策略，不能无限增长。

---

## 5. 新手阅读指引

### 第 1 步：先建立 AVB 概念
- **读什么**：IEEE 802.1AS / 802.1Qat / 802.1Qav / IEEE 1722 的入门材料；重点看 gPTP、SRP、AVTP 头、presentation time。
- **为什么读**：不理解 presentation time 与流预留，就写不对抖动缓冲和带宽策略。
- **答案要点**：gPTP 同步时钟；SRP 预留带宽；AVTP 带 stream id 与时间戳。
- **自测问题**：AVB 帧的 presentation time 与到达时间有什么区别？

### 第 2 步：读 Camera HAL 契约
- **读什么**：`hardware/interfaces/camera/provider/2.4/ICameraProvider.hal:121-187`；`hardware/interfaces/camera/device/3.2/ICameraDeviceSession.hal:167-406`；`3.2/types.hal:428-508`、`:846-956`。
- **为什么读**：AVB HAL 的难点不是收流，而是把帧塞进框架的 buffer/fence 契约。
- **答案要点**：configureStreams 谈流；processCaptureRequest 收请求；processCaptureResult 回 buffer+fence。
- **自测问题**：返回 buffer 时 `buffer` 和 `acquireFence` 为什么必须为 null？

### 第 3 步：读一个真实 Provider 实现
- **读什么**：`vendor/mediatek/proprietary/hardware/mtkcam3/main/hal/entry/hidl/provider/2.6/HidlCameraProvider.cpp:300-442`；`.../device/3.x/HidlCameraDeviceSession.cpp:333-648`。
- **为什么读**：照抄类型转换、错误码映射、buffer 处理结构。
- **答案要点**：provider 只转发；session 做真正的 configure/request；错误码要映射到 HIDL Status。
- **自测问题**：MTK 的 session 如何处理 `processCaptureRequest` 的部分接收？

### 第 4 步：动手验证
- **命令**：`adb shell lshal | grep camera`、`adb shell dumpsys media.camera`、`adb shell cat /vendor/etc/vintf/manifest.xml`、`adb logcat -s CameraService AvbCameraProvider`。
- **看什么**：provider 实例、相机 id、流配置、错误。
- **自测问题**：怎么确认框架把 AVB 相机识别成 external？

---

## 6. 边界说明

**深入分析**：
- AVB/TSN 与 AVTP 的通用概念；
- HAL 层 Provider 的 buffer/fence/时间戳契约；
- App 层私有服务/JNI 的取舍；
- CameraNDK 与真绕过的区别。

**简要说明**：
- 具体 AVB 协议栈 API（genavb/厂商 SDK）不在 AOSP，需按芯片/协议栈手册核实；
- MJPEG/H.264 解码器实现不在本文范围；
- gPTP servo 算法只讲概念，不展开。

**边界提醒**：本文不是「AVB HAL 已存在」的证明；它是一个可落地的设计。任何一行 AVB 协议栈代码都必须以厂商文档为准，不能拿本文当 API 参考。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    AVB["AVB 摄像头"]
    STACK["AVB 协议栈"]
    HAL["AVB Camera Provider"]
    CS["CameraService"]
    APP["Camera2 或私有 App"]
    CODEC["MJPEG 或 H264 解码"]
    GR["gralloc 与 BufferQueue"]
    AVB --> STACK
    STACK --> HAL
    HAL --> CODEC
    CODEC --> GR
    HAL --> CS
    CS --> APP
    GR --> APP
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| CameraService | 枚举、打开、配流、请求 | `frameworks/av/services/camera/libcameraservice/CameraService.cpp:1589` | 权限、冲突、会话 |
| Camera HAL 接口 | Provider/Device/Session 契约 | `hardware/interfaces/camera/provider/2.4/ICameraProvider.hal:121` | 标准相机接入 |
| gralloc/BufferQueue | buffer 分配与同步 | `hardware/interfaces/graphics/mapper/`、`frameworks/native/libs/gui/` | 零拷贝与 fence |
| 解码器 | MJPEG/H.264 → YUV | 厂商硬解或 libjpeg-turbo | 格式转换 |
| AVB 协议栈 | 收流、gPTP、SRP | 厂商 SDK（不在 AOSP） | 网络与时间同步 |
| SELinux | vendor 域与设备访问 | `device/mediatek/sepolicy/` | 权限隔离 |

### 7.3 逐模块业务说明

**CameraService**：它只认 `ICameraProvider`，不关心数据来自 CSI 还是以太网。AVB HAL 要把自己注册成 provider，才能被 `getCameraIdList` 看见。

**Camera HAL 接口**：这是 AVB HAL 的「合同」。Provider 负责枚举与热插拔，Session 负责配流与请求，Callback 负责回帧；任何一步不符合契约，CameraService 会拒绝或超时。

**gralloc/BufferQueue**：框架分配 buffer，HAL 填充，消费者等 release fence。AVB HAL 不能自己 malloc，否则零拷贝链路断裂。

**解码器**：MJPEG/H.264 必须解码成 YUV 或 PRIVATE；硬解可以直接写 gralloc，软解要一次拷贝。解码延迟直接决定倒车影像的出图时间。

**AVB 协议栈**：负责 gPTP 同步、SRP 预留、AVTP 收包、抖动缓冲。它是厂商相关部分，AOSP 不提供；HAL 只是它的消费者。

---

## 8. 教学专家补充

### 8.1 常见误解

1. **「AVB 就是 Camera2 的一种」**：错。AVB 是网络传输标准，Camera2 是 Android API；两者通过 HAL 适配。
2. **「AVB 流是组播，所以可以随便多开」**：错。多订阅会翻倍占用带宽与解码资源，且 CameraService 默认独占。
3. **「收到包就能出图」**：错。要等 presentation time、解码、写 buffer、给 release fence。
4. **「CameraNDK 能绕过 Camera2」**：错。NDK 仍走 CameraService，见专题 05。
5. **「AVB HAL 返回 buffer 时可以把 handle 再传回去」**：错。返回时 `buffer` 必须为 null，框架靠 `bufferId` 查找。

### 8.2 调试入口

- `adb shell lshal | grep camera`：确认 provider 注册。
- `adb shell dumpsys media.camera`：看相机 id、流配置、帧率、错误。
- `adb logcat -s CameraService AvbCameraProvider AvbDecoder`：看打开/配流/回帧失败。
- `adb shell cat /proc/interrupts | grep eth`：看以太网中断是否正常。
- `adb shell dmesg | grep -i avb`：看协议栈/驱动日志（厂商相关）。
- `tcpdump -i eth0 -nn ether proto 0x88f7`：抓 gPTP；`ether proto 0x22f0`：抓 AVTP。

### 8.3 本基线特有的坑

- **manifest 的 AIDL 声明不代表有实现**：本基线同时声明 AIDL v1 与 HIDL 2.6，但只构建 HIDL 2.6（`manifest_cameraprovider.xml:2-18`、`device-camera.mk:12-13`）。新 provider 选 HIDL 2.6 最稳。
- **`camerahalserver` 用户是 `cameraserver`**：AVB provider 若单独进程，建议同样用户/组，减少 socket 权限问题。
- **`task_profiles CameraServiceCapacity`**：高帧率场景建议照抄，否则调度会拖慢解码线程。
- **时间基**：Android 相机用 `CLOCK_BOOTTIME`，不是 `CLOCK_MONOTONIC`；换算错会导致录像时间戳漂移。
- **外部相机 id**：不要占用 `0/1` 这类 internal id，用 `external/0` 并在 manifest 声明。

### 8.4 与后续专题的衔接

- HAL 契约细节：专题 04。
- NDK 与 Camera2 的区别：专题 05。
- buffer 与 fence：专题 07。
- CPU 占用优化（软解 MJPEG 很吃 CPU）：专题 08。
- 多路并发与资源仲裁：专题 10。

### 8.5 一句话总结

**AVB 摄像头接入的本质是「把网络流伪装成相机」：HAL 路径实现四层契约，App 路径自己管生命周期；CameraNDK 不是绕过，私有服务/JNI 才是。**

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读会」变成「讲得出」：先用 ZPD 判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 以太网/交换机的基本概念、车载布线与 PoE、Android 相机有 Camera2 与 HAL 两层 | 不看本文能说出「AVB 摄像头为什么没有 MIPI 接口」 | 答不出先补 1.1 的 AVB 标准族；否则直接进入 1.3 两条路径 |
| 最近发展区（借力可学会） | 两条落地路径的分叉点（是否经过 CameraService）、AVB 到 HAL 契约的映射、`StreamBuffer` 三字段（`buffer`/`acquireFence`/`releaseFence`）、时间戳换算到 `CLOCK_BOOTTIME`、丢帧上报、选型表 | 借助 1.3/2.2/2.3 的契约方法与方案锚点，能说出 HAL 路径要实现的 3 个方法与 4 个约束 | 先看 1.3/2.2/2.3 → 合上文档口述 → 只卡壳处回看对应节 |
| 超出当前区（暂不要求） | 具体 AVB 协议栈（genavb/厂商 SDK）API、MJPEG/H.264 解码器实现、gPTP servo 算法、内核 socket 细节 | 知道它们属于厂商协议栈与解码边界即可 | 读第 6 章边界说明；HAL 契约见 04 篇，buffer/fence 见 07 篇 |

**先行组织者（读前 30 秒）**：把 AVB 摄像头想成「挂在网线上的快递站」——摄像头按时间表把视频包裹发到交换机，机顶盒（AVB 协议栈）按 gPTP 时间签收、拆包（解码），然后有两条送法：要么把包裹交给小区物业（CameraService）再按楼栋分给住户（Camera2 App），要么自己直接送到某一家门口（私有服务/JNI）；物业那条路规则多但住户都能用，直送那条快但只服务一家。

**本专题 3 个契约/方案锚点（记住这 3 处，方案骨架就散不了）**：
1. Provider 契约：`ICameraProvider.hal:121` 的 `getCameraIdList` 与 `:187` 的 `getCameraDeviceInterface_V3_x`；2.6 追加 `getConcurrentStreamingCameraIds` 查询并发（2.2 节接口锚点）。
2. Device/Session 契约：`ICameraDevice.hal:175` 的 `open`、`ICameraDeviceSession.hal:167` 的 `configureStreams` 与 `:245` 的 `processCaptureRequest`（2.2 节、2.6 节骨架）。
3. 回帧契约：`ICameraDeviceCallback.hal:113` 的 `processCaptureResult` 与 `:152` 的 `notify`，配合 `types.hal` 中 `StreamBuffer`（行 428-508）与 `CaptureResult` 的 `SENSOR_TIMESTAMP`（2.3、2.4 节）。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借契约锚点起步）**：不用 gPTP、AVTP、gralloc 这些词，把「网线摄像头怎么被车机上的 App 当普通相机用」讲明白。

**我的 30 秒人话版**：
> 车载摄像头可以挂在网线上，按统一的时间表把一帧帧画面发过来。车机要让它像普通摄像头一样被 App 用，有两条路：一条是「装成正规相机」——写一个转接程序，让系统相机服务认识它，由系统统一发许可、管谁占着、给画面盘子；另一条是「自己拉专线」——写个私有服务直接把画面送给自家 App，快，但许可、占用、生命周期都得自己兜。前者能被所有相机 App 用，后者只能自家 App 用。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「装成正规相机」要写哪几个东西 | 2.2 节接口锚点与 2.6 节骨架：实现 `ICameraProvider`（`setCallback`/`getCameraIdList`/`getCameraDeviceInterface_V3_x`）、`ICameraDevice`（`open` 等）、`ICameraDeviceSession`（`configureStreams`/`processCaptureRequest` 等） | 就是按 HAL3 四层契约实现 Provider/Device/Session 三件套 |
| 系统给的「画面盘子」到底是什么 | 2.3 节 `types.hal:428-508` 的 `StreamBuffer`：`buffer` 是 gralloc 句柄，只在首次出现时非空，之后靠 `bufferId` 找（2.3 节） | 盘子是系统分配的共享内存，HAL 不能自己 malloc，写入前要等 `acquireFence` |
| 为什么不能收到包就出图 | 2.1 节关键点：presentation time 是「应该显示的时间」不是「到达时间」；2.4 节时间基要用 `CLOCK_BOOTTIME` | 要按时间表调度并换算时间戳，否则多路拼接会抖 |
| 「自己拉专线」具体是什么 | 2.7 节做法 B1 私有 AIDL + Surface、B2 JNI 直连 `ANativeWindow_fromSurface`（2.7 节） | 私有 AIDL 服务把帧写进 App 的 Surface，或 JNI 直接调厂商库；不经 CameraService |

**本轮过关标准**：合上文档，能用「快递站 + 物业 vs 专线」讲清两条路径的分叉点与代价，并说出 HAL 路径回帧时必须把 `buffer` 与 `acquireFence` 置空。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照文档契约）**：
1. **追问**：AVB 摄像头和普通 MIPI 摄像头在 Android 里本质区别是什么？框架要改吗？
   - **答**：不需要改框架。对 CameraService 来说两者都是 `ICameraProvider`；差别在 HAL 内部——MIPI 由 ISP/CSI 出帧，AVB 还要「收流、抖动缓冲、解码、时间戳换算」，且 presentation time 必须换算到 `CLOCK_BOOTTIME`（Q1、2.1 节）。
   - **源码证据**：2.2 节「AVB 概念 → Camera HAL 对应」映射表；1.5 节「只有 Camera HAL 侧接口、buffer/fence 语义是源码实测」的边界声明。
2. **追问**：`processCaptureResult` 回帧时，为什么 `StreamBuffer.buffer` 和 `acquireFence` 必须为 null，`releaseFence` 却要给？
   - **答**：`buffer` 是 gralloc 句柄，框架首次下发后由 HAL 按 `bufferId` 维护映射，回帧只认 `bufferId`（`types.hal:460-464`、`:891-893`）；输出 buffer 的 `acquireFence` 归框架所有，回帧填 null（`:911`）；`releaseFence` 是 HAL 告诉消费者「我写完了，你可以读了」的同步信号，可以是有效 fence 或 null（`:492-508`）（2.3 节、Q3）。
   - **源码证据**：2.3 节 `StreamBuffer` 字段说明；2.6 节「关键约束」第 1-3 条。
3. **追问**：AVB 协议栈只提供「回调 YUV」，HAL 怎么写才不会阻塞 `processCaptureRequest`？
   - **答**：HAL 内起接收线程把回调帧放进有界队列，`processCaptureRequest` 只登记 pending frame（记录 `frameNumber` 与 `outputBuffers` 映射）并立即返回 `processed`；解码/拷贝线程按 presentation time 取帧，等 `acquireFence`、`GraphicBufferMapper::lock` 写入、`unlock`、组 `CaptureResult` 回调 `processCaptureResult`（2.6 节 `AvbCameraSession.cpp` 骨架、Q10）。队列要有背压与丢帧策略，不能无限增长。
   - **源码证据**：2.6 节 `processCaptureRequest` 与 `AvbDecoder::onFrameDecoded` 方案代码；2.4 节丢帧策略；Q10。
4. **追问**：为什么 AVB 摄像头注册成 `external/0` 而不是 `internal`？帧丢了没人知道行不行？
   - **答**：`external` 允许热插拔且避免与内置相机抢 id，`LENS_FACING_EXTERNAL` 在 `CameraCharacteristics.java:1604` 体现，插拔必须走 `ICameraProviderCallback.cameraDeviceStatusChange`（Q2、2.2 节、2.8 节 manifest 说明）。丢帧不能静默：请求超时用 `notify(ERROR_REQUEST)`、解码失败用 `notify(ERROR_BUFFER)`、断流用 `notify(ERROR_DEVICE)`，框架帧率统计与 DVR 连续性依赖这些通知（2.4 节、Q6）。
   - **源码证据**：2.2 节映射表最后两行（丢帧/超时、设备插拔）；2.4 节丢帧策略；2.8 节 manifest 写法。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「AVB 就是 Camera2 的一种」→ 错。AVB 是网络传输标准，Camera2 是 Android API，两者通过 HAL 适配（8.1 节第 1 条）。
- **反例 2**：「CameraNDK 能绕过 Camera2，所以 AVB 走 NDK 就能直连」→ 错。NDK 仍走 CameraService；真正绕过的是 App 层私有服务/JNI 直连，且会失去 Camera2/CTS 能力（2.9 节对照表、8.1 节第 4 条）。
- **反例 3**：「收到 AVTP 包就能立刻出图」→ 错。要等 presentation time、解码、写 buffer、给 release fence；且 presentation time 要换算到 `CLOCK_BOOTTIME`，不能直接用到达时间（2.1 节、2.4 节、8.1 节第 3 条）。
- **反例 4**：「AVB 流是组播，所以可以随便多开」→ 错。多订阅会翻倍占用带宽与解码资源，CameraService 默认独占，第二个 client 被拒（8.1 节第 2 条、Q7）。
- **反例 5**：「`configureStreams` 里 `maxBuffers` 可以照抄 3」→ 错。要按解码延迟与抖动缓冲给，`usage` 也要与 gralloc 分配一致，否则 GPU/编码器采样失败（2.5 节格式协商、Q8）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「AVB 走 HAL 或不走 HAL」，说不出 `getCameraIdList`、`configureStreams`、`processCaptureRequest`、`processCaptureResult` 四个契约方法 → 回看 1.3、2.2、2.6。
2. 把 `buffer`/`acquireFence`/`releaseFence` 的置空规则说反，或说不出 `bufferId` 的作用 → 回看 2.3 节与 Q3。
3. 说不清两条路径的代价差异（权限/并发/生命周期 vs 延迟/私有协议），或把 CameraNDK 当成绕道路径 → 回看 1.4 评述、2.7、2.9、2.10 节。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把「两条落地路径 + HAL 契约适配」的框架迁移到其他网络外设（如车载以太网雷达、音频）的 Android 接入。

**三句话压缩版**：
1. **是什么**：AVB 摄像头是以太网上的 AVTP 音视频流，接入 Android 只有两条路——HAL 层实现标准 Camera Provider 伪装成相机，或 App 层私有 AIDL/JNI 直连当视频源。
2. **怎么走**：HAL 路径走 `ICameraProvider`（`getCameraIdList` / `getCameraDeviceInterface_V3_x`）→ `ICameraDevice.open` → `ICameraDeviceSession.configureStreams` → `processCaptureRequest` → 解码写 gralloc、等 `acquireFence`、给 `releaseFence` → `processCaptureResult` 回 `StreamBuffer`（`buffer` 与 `acquireFence` 置空）→ `notify(SHUTTER)` 尽早发；App 路径由私有 AIDL 写 Surface 或 JNI 直写 `ANativeWindow`。
3. **为什么/边界**：HAL 路径换来权限、并发、生命周期与 Camera2/CTS，代价是两次 binder 与解封装；App 路径延迟最低但全部自管；协议栈 SDK、解码器实现与 gPTP servo 属边界之外，本基线无 AVB 实现，所有方案需以厂商文档为准。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左侧画 `AVB 摄像头 → 交换机 → AVB 协议栈（gPTP/SRP/AVTP 抖动缓冲）`，分叉成两条箭头：上箭头进 `AVB Camera Provider` → `CameraService` → `Camera2/NDK App`；下箭头进 `私有 AIDL/JNI` → `私有 App`；在上路旁标「`configureStreams` → `processCaptureRequest` → `processCaptureResult`，`buffer`/`acquireFence` 回帧置空，`releaseFence` 有效或 null，`SENSOR_TIMESTAMP` 用 `CLOCK_BOOTTIME`」；下路旁标「Surface/ANativeWindow，自管并发」。

**迁移题（换场景仍用同一框架）**：
- 问题：若要把一路车载以太网雷达（同样走时间敏感网络）接成 Android 上的数据处理源，什么时候该学 AVB HAL 路径、什么时候该学 App 私有路径？
- 参考思路：需要被标准框架/多 App 使用且有权限与生命周期要求时走「实现标准 Provider」；只有单一私有 App、追求极致延迟或私有协议时走「私有 AIDL/JNI + Surface/ANativeWindow」。判断依据是 2.10 节选型表的六行条件，AVB 侧协议栈细节需按厂商文档核实。
- **参考思路的正确性提示**：雷达接入不在本文范围，本文只提供两条路径的选型框架，不引用具体实现行号。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出两条路径全景图并标出 `ICameraProvider.hal:121`、`:187`、`ICameraDeviceSession.hal:167`、`:245`、`ICameraDeviceCallback.hal:113`、`:152` 六个锚点。
2. 解释回帧时 `buffer`、`acquireFence`、`releaseFence` 三个字段的规则，并说明为什么这样设计。
3. 给定「倒车影像延迟超过 200ms、且只有车机唯一 App 使用」，按选型表给出路径建议并列出至少三个理由。

**回到原文补课路径**：
- 概念与两条路径：回看 1.1、1.2、1.3、1.4 与 5 节第 1 步。
- 契约映射与 buffer/fence：回看 2.2、2.3、2.4、2.5 与 Q3、Q4、Q5。
- HAL 骨架与配置清单：回看 2.6、2.8、8.3 节与 Q8、Q10。
- 私有方案与选型：回看 2.7、2.9、2.10 节与 Q7、Q9；HAL 契约细节见 04 篇，buffer 见 07 篇，CPU 见 08 篇。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
