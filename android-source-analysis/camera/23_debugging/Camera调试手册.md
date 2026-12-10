# Camera 调试手册（功能 23）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/av/services/camera/libcameraservice/CameraService.cpp`、`device3/Camera3Device.cpp`、`device3/Camera3OutputStream.cpp`、`device3/Camera3Stream.cpp`、`device3/Camera3OutputUtils.cpp`、`common/CameraProviderManager.cpp`。
> 一句话摘要：Camera 调试的关键是**把「App → CameraService → Camera3Device → HAL → buffer/驱动」五段切开**，用 `dumpsys media.camera`、`lshal`、`logcat`、`dumpsys SurfaceFlinger` 与 buffer 生命周期把「谁没给帧、谁没还 buffer」钉死。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Camera 是一条跨进程、跨 HAL 的异步链路：App 下发 `CaptureRequest`，CameraService 校验并转成 HAL 请求，HAL 填 buffer 后回 `CaptureResult`，CameraService 再把 buffer 投递给 App 的 Surface/ImageReader。任何一段卡住，表现都可能是「黑屏」「打不开」「掉帧」「花屏」。

调试 Camera 不是「抓一份 logcat」，而是按段固定证据：

| 段 | 负责 | 第一证据 |
|---|---|---|
| App | 权限、会话、Surface、请求 | App 日志、`dumpsys package`/`appops` |
| CameraService | 连接、仲裁、权限、Provider | `dumpsys media.camera`、`CameraService` 日志 |
| Camera3Device | 流配置、请求队列、结果聚合 | `Camera3Device` 日志、`dumpsys media.camera` |
| HAL | 请求执行、buffer、3A/ISP | `lshal`、HAL 日志、`CameraProviderManager` |
| buffer/驱动 | gralloc、fence、sensor/ISP | `dumpsys SurfaceFlinger`、HAL buffer 日志、内核日志 |

### 1.2 为什么（Why）——为什么必须按段

1. **CameraService 不碰像素**：它只传 handle/fence，所以「图像花」不一定是服务问题。
2. **HAL 是异步的**：`processCaptureRequest` 返回只代表「收下」，不代表「拍完」；真正完成在 `processCaptureResult`。
3. **buffer 是有限资源**：消费者不 release，`getBuffer` 就超时，表现为掉帧/黑屏，但根因可能在 App。
4. **HAL 版本双轨**：HIDL 2.6 与 AIDL 并存，服务名与 manifest 不一致时，`lshal` 与 `service list` 会给出不同结论。
5. **权限与 AppOps 是前置门**：`CAMERA` 权限、`OP_CAMERA`、隐私开关任意一个不满足，HAL 根本不会被调用。

### 1.3 怎么做（How）

一句话：**先确认「能不能开」——权限/AppOps/服务/Provider；再确认「有没有流」——session/stream 配置；再确认「有没有帧」——request/result/buffer；最后才进 HAL/ISP/驱动。**

### 1.4 五段证据图

```mermaid
graph TD
    APP["App 权限与会话"]
    CS["CameraService 连接与仲裁"]
    C3["Camera3Device 流与请求"]
    HAL["Camera HAL 与 ISP"]
    BUF["Buffer 与 fence"]
    APP --> CS --> C3 --> HAL --> BUF
```

**评述**：箭头是调用方向，排障反向走：先看 buffer 有没有回，再看 HAL 有没有回结果，再看 Camera3Device 有没有发请求，再看 CameraService 有没有连上，最后看 App 权限。

### 1.5 通用证据命令

```bash
# 1. 服务与设备状态（输出很大，先落文件）
adb shell service list | grep media.camera
adb shell dumpsys media.camera > /data/local/tmp/camera_dump.txt
adb shell lshal | grep -i camera

# 2. 相机日志
adb logcat -b all -v threadtime -s CameraService Camera3Device Camera2Client \
    CameraDeviceClient CameraProviderManager HidlCameraProvider CameraHal

# 3. 进程与线程
adb shell ps -A | grep -i camera
adb shell top -H -p $(pidof cameraserver)

# 4. 显示与 buffer
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell dumpsys gfxinfo <包名>

# 5. 权限/AppOps
adb shell dumpsys package <包名> | grep -i camera
adb shell appops get <包名> CAMERA
```

---

## 2. 核心代码剖析

### 2.1 知识点一：CameraService::dump 是 dumpsys 的入口

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 4349 已实测
status_t CameraService::dump(int fd, const Vector<String16>& args) {
    // ...
}
```

**描述**：`dumpsys media.camera` 最终走到 `CameraService::dump`，输出客户端、Provider、设备、流、请求等状态。它是 Camera 排障的第一份全局快照。

**调试意义**：先看「客户端有没有连上」「Provider 有没有枚举」「设备状态是 IDLE/ACTIVE」「流是否配置」，再决定往哪段钻。

### 2.2 知识点二：connect/validateConnectLocked 决定「能不能开」

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1589-1616 已实测（节选）
Status CameraService::connect(const sp<ICameraClient>& cameraClient, int api1CameraId,
        const String16& clientPackageName, int clientUid, int clientPid,
        int targetSdkVersion, sp<ICamera>* device) {
    // ...
}
```

**描述**：`connect`（API1）/`connectDevice`（API2）先做参数归一，再进 `connectHelper`；`validateConnectLocked`（`:1174`）校验权限、设备状态、客户端优先级；`handleEvictionsLocked` 做仲裁。

**调试意义**：`ERROR_CAMERA_IN_USE`/`ERROR_MAX_CAMERAS_IN_USE` 是框架仲裁，不是 HAL 错；权限/AppOps 拒绝发生在 HAL 之前。先看 `CameraService` 日志里的拒绝原因。

### 2.3 知识点三：Camera3Device::dump 给出流与请求状态

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp 行 488 已实测
status_t Camera3Device::dump(int fd, const Vector<String16> &args) {
    // ...
}
```

**描述**：`Camera3Device` 维护 stream、request queue、in-flight 请求与结果聚合。dump 能看到每条流的 id/format/width/height/buffer 数，以及请求是否卡在队列。

**调试意义**：「有 session 但没帧」先看这里：流是否 configure 成功、request 是否入队、in-flight 是否只增不减。

### 2.4 知识点四：getBuffer/returnBuffer 是 buffer 生命周期

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3Stream.cpp 行 650/740 已实测
status_t Camera3Stream::getBuffer(camera_stream_buffer *buffer,
        const std::vector<size_t>& surface_ids);
status_t Camera3Stream::returnBuffer(const camera_stream_buffer &buffer,
        nsecs_t timestamp, nsecs_t readoutTimestamp, bool timestampIncreasing,
        const std::vector<size_t>& surface_ids, uint64_t frameNumber,
        int32_t transform);
```

**描述**：`getBuffer` 从 BufferQueue 借一块空 buffer 给 HAL，`returnBuffer` 把 HAL 填好的 buffer 还给消费者。`Camera3OutputStream`（`:259`/`:347`）负责 dequeue/queue 与 fence。

**调试意义**：`getBuffer` 超时说明消费者没释放；`returnBuffer` 失败说明流状态异常/消费者断开。buffer 泄漏会表现为「越跑越卡」。

### 2.5 知识点五：processCaptureResult 是结果聚合点

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3OutputUtils.cpp 行 467 已实测
void processCaptureResult(CaptureOutputStates& states, const camera_capture_result *result) {
    // ...
}
```

**描述**：HAL 的 `processCaptureResult` 到这里聚合 metadata 与 output buffer，再经 `returnOutputBuffers`（`:685`）逐块归还。metadata 与 buffer 可以分多次返回，按 frameNumber 聚合。

**调试意义**：如果 HAL 日志有 result 但 App 没帧，查聚合与归还；如果 frameNumber 不连续，查 HAL/驱动丢帧。

### 2.6 知识点六：CameraProviderManager 是 Provider 枚举入口

```cpp
// frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.cpp 行 153 已实测
status_t CameraProviderManager::initialize(wp<CameraProviderManager::StatusListener> listener,
        ServiceManager::ServiceRegistrationMode mode) {
    // 行 162：先 HIDL；行 167：再 AIDL
}
```

**描述**：CameraService 启动时枚举 Provider：先 HIDL，再 AIDL。本基线 manifest 同时声明 AIDL v1 与 HIDL 2.6，但产品只构建 HIDL 2.6 厂商实现。

**调试意义**：`dumpsys media.camera` 没有相机，先看 Provider 枚举；`lshal` 与 `service list` 的差异要用 manifest/产品包解释。

---

## 3. 调试决策流程（Mermaid）

```mermaid
flowchart TD
    A["相机异常"] --> B{"有 CAMERA 权限与 AppOps 吗"}
    B -->|否| C["修权限/AppOps/隐私开关"]
    B -->|是| D{"dumpsys media.camera 有相机吗"}
    D -->|否| E["查 Provider 枚举与 HAL 服务"]
    D -->|是| F{"openCamera 成功吗"}
    F -->|否| G["查 CameraService 拒绝原因与仲裁"]
    F -->|是| H{"有流与请求吗"}
    H -->|否| I["查 configureStreams 与 session"]
    H -->|是| J{"有帧/结果吗"}
    J -->|否| K["查 HAL/ISP 与 buffer"]
    J -->|是| L["查 App 消费与显示"]
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 预览黑屏，5 分钟内怎么分段？
**常考厂商**：小米 / OPPO / 比亚迪
**考点**：五段证据
**答案**：
- 权限/AppOps → `dumpsys media.camera` 有没有相机 → open 是否成功 → session/stream 是否配置 → 有没有 `processCaptureResult`。
- `CameraService::dump`（`:4349`）给全局快照；`Camera3Device::dump`（`:488`）给流/请求状态。
- **加分项**：先看 buffer 是否归还，再看 HAL，不要一上来就怀疑 ISP。

### Q2. `ERROR_CAMERA_IN_USE` 和 HAL 错误怎么区分？
**常考厂商**：华为 / 荣耀
**考点**：框架仲裁 vs HAL
**答案**：
- `ERROR_CAMERA_IN_USE`/`ERROR_MAX_CAMERAS_IN_USE` 来自 `CameraService` 的 `validateConnectLocked`/`handleEvictionsLocked`，HAL 未被调用。
- HAL 错误是 `ERROR_CAMERA_DEVICE`/`ERROR_CAMERA_SERVICE`，伴随 HAL 日志。
- **加分项**：看 `dumpsys media.camera` 的客户端列表，确认谁占着相机。

### Q3. `getBuffer` 超时说明什么？
**常考厂商**：vivo / 车厂
**考点**：buffer 背压
**答案**：
- `Camera3Stream::getBuffer`（`:650`）等不到空闲 buffer，通常是消费者没 `release`。
- 查 App 是否长时间持有 `Image`、Surface 是否被销毁、`maxImages` 是否太小。
- **加分项**：buffer 泄漏与掉帧经常同源，先看 `dumpsys SurfaceFlinger`/App 侧。

### Q4. 绿屏/花屏怎么定位？
**常考厂商**：OPPO / 大疆
**考点**：格式/stride/fence
**答案**：
- 看流格式（PRIVATE/YUV/JPEG）与 stride/pixelStride；YUV 的 UV 序错会绿/紫。
- 看 acquire/release fence 是否等待；未等会花屏/撕裂。
- 用 `Camera3OutputStream` 的 queue/return 日志与 HAL buffer 日志。
- **加分项**：同一流在 GPU 合成正常、HWC 合成异常，查格式/dataspace。

### Q5. 首帧慢，怎么量化？
**常考厂商**：车厂 / 大疆
**考点**：首帧链路
**答案**：
- 打点：openCamera → onOpened → configureStreams → first request → first `processCaptureResult` → first queueBuffer → 上屏。
- `dumpsys media.camera` 与 `Camera3Device` 日志给阶段时间；perfetto 看 SF 首帧。
- **加分项**：首帧慢常是 3A 收敛/曝光/stream 配置，不是单纯 HAL 慢。

### Q6. HAL crash / `ERROR_CAMERA_DEVICE` 怎么查？
**常考厂商**：小米 / 车厂
**考点**：HAL 死亡
**答案**：
- 看 `lshal`/`service list` 的 camera provider 是否还在；`logcat -b crash` 与 tombstones。
- CameraService 会收到 device error 并断开客户端；App 侧收到 `onDisconnected`/`onError`。
- **加分项**：HAL crash 后 framework 不会自动无限重连，App 要重建 session。

### Q7. `dumpsys media.camera` 输出太大，怎么读？
**常考厂商**：通用
**考点**：dump 结构
**答案**：
- 先落文件：`dumpsys media.camera > /data/local/tmp/camera.txt`。
- 按段检索：`Camera provider`、`Camera devices`、`Active clients`、`Streams`、`Requests`。
- 对照 `CameraService::dump`（`:4349`）与 `Camera3Device::dump`（`:488`）的字段。
- **加分项**：不要只看最后几行，dump 是快照不是日志。

### Q8. 相机被占用，怎么确认是谁？
**常考厂商**：OPPO / 车厂
**考点**：客户端仲裁
**答案**：
- `dumpsys media.camera` 的 active clients；`CameraService` 日志有 PID/UID/package。
- `validateConnectLocked`（`:1174`）与 `handleEvictionsLocked` 的日志给出拒绝/驱逐原因。
- **加分项**：系统相机可见性受权限影响，普通 App 看不到系统相机状态。

### Q9. Provider 枚举不到相机，怎么查？
**常考厂商**：华为 / 车厂
**考点**：Provider/HAL
**答案**：
- `CameraProviderManager::initialize`（`:153`）先 HIDL（`:162`）后 AIDL（`:167`）。
- 看 manifest、产品包、`lshal`/`service list`、SELinux avc。
- **加分项**：本基线 manifest 同时声明 AIDL/HIDL，但只构建 HIDL 2.6 厂商实现；不要只看 manifest 下结论。

### Q10. 相机调试最容易犯的错？
**常考厂商**：通用
**考点**：方法论
**答案**：
- 把「HAL 收下请求」当成「拍完」；真正完成在 `processCaptureResult`。
- 把 buffer 超时当 HAL 慢，实际是消费者没释放。
- 只看 App 日志，不看 `dumpsys media.camera`/`lshal`。
- **加分项**：先固定「权限、服务、相机、流、帧」五件事。

---

## 5. 新手阅读指引

#### 第 1 步：建立五段模型
- **读什么**：本文 1.1-1.4；`camera/01_architecture`。
- **为什么读**：不建立分段，日志无法归属。
- **答案要点**：App、CameraService、Camera3Device、HAL、buffer/驱动。
- **自测问题**：`dumpsys media.camera` 对应哪一段？

#### 第 2 步：读连接与权限
- **读什么**：`CameraService.cpp:1174/1589`、`CameraService::dump:4349`。
- **为什么读**：打不开/被占用都在这。
- **答案要点**：权限/AppOps 在 HAL 之前；仲裁是框架行为。
- **自测问题**：`ERROR_CAMERA_IN_USE` 是 HAL 错吗？

#### 第 3 步：读流与 buffer
- **读什么**：`Camera3Device::dump:488`、`Camera3Stream.cpp:650/740`、`Camera3OutputStream.cpp:259/347`。
- **为什么读**：黑屏/掉帧的核心。
- **答案要点**：getBuffer 借、returnBuffer 还、消费者 release 才回池。
- **自测问题**：getBuffer 超时先查谁？

#### 第 4 步：动手
```bash
adb shell dumpsys media.camera > /data/local/tmp/camera.txt
adb shell lshal | grep -i camera
adb logcat -b all -s CameraService Camera3Device CameraProviderManager
```

---

## 6. 边界说明

**深入分析**：CameraService 连接/权限/仲裁、Camera3Device 流与请求、buffer/fence、Provider 枚举。

**简要说明**：厂商 HAL/ISP 内部、sensor 驱动、3A 算法只给排查入口，不猜测实现。

**明确不做**：不把 `lshal` 当唯一 Provider 证据；不把 `processCaptureRequest` 返回当成帧完成。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Camera 调试"]
    SELF --> APP["App 权限与会话"]
    SELF --> CS["CameraService"]
    SELF --> C3["Camera3Device"]
    SELF --> HAL["Camera HAL 与 ISP"]
    SELF --> BUF["Buffer 与 SurfaceFlinger"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理业务 |
|---|---|---|---|
| App | 权限、session、request | `CameraManager`/`CameraDevice` | 发起请求与消费帧 |
| CameraService | connect/仲裁/dump | `CameraService.cpp` | 权限与客户端管理 |
| Camera3Device | stream/request/result | `Camera3Device.cpp` | 流配置与请求下发 |
| HAL | processCaptureRequest/Result | `ICameraDeviceSession` | 实际成像 |
| Buffer/SF | queue/return/latency | `Camera3OutputStream`、SF | 帧交付与显示 |

**业务边界**：CameraService 只编排与仲裁，不碰像素；HAL 只负责成像；App 负责消费与显示。

---

## 8. 教学专家补充

### 8.1 三个真实故障案例

**案例 A：预览黑屏，dump 显示有相机、无流**
- 证据：`dumpsys media.camera` 有设备，`Camera3Device::dump` 无 stream；日志 `configureStreams` 失败。
- 根因：输出 Surface 未就绪/尺寸格式不支持。
- 处理：先建好 Surface/ImageReader，再 createCaptureSession；查 `SCALER_STREAM_CONFIGURATION_MAP`。
- 验证：stream 出现，request 入队，首帧 result。

**案例 B：越跑越卡，getBuffer 超时**
- 证据：`Camera3Stream::getBuffer` 超时日志；App 长期持有 `Image` 未 close。
- 根因：消费者不 release，buffer 池耗尽。
- 处理：及时 `close`/`release`，`maxImages` 合理，避免主线程阻塞。
- 验证：超时消失，帧率恢复。

**案例 C：HAL crash，App 收到 onDisconnected**
- 证据：`logcat -b crash`/tombstone；`service list` 中 provider 消失；CameraService 报 device error。
- 根因：HAL/驱动崩溃。
- 处理：抓 tombstone 与 HAL 日志，查厂商；App 侧重建 session。
- 验证：provider 恢复，openCamera 成功。

### 8.2 命令速查

| 目的 | 命令 |
|---|---|
| 全局状态 | `dumpsys media.camera` |
| Provider | `service list | grep media.camera`、`lshal | grep camera` |
| 日志 | `logcat -b all -s CameraService Camera3Device CameraProviderManager` |
| 进程 | `ps -A | grep camera`、`top -H -p $(pidof cameraserver)` |
| 权限 | `dumpsys package <pkg>`、`appops get <pkg> CAMERA` |
| 显示 | `dumpsys SurfaceFlinger --latency <Surface>` |

### 8.3 易错点

1. **`lshal` 为空 ≠ 没有相机**：本基线 Provider 是 HIDL 2.6，但 AIDL 声明也存在，服务名要对。
2. **`processCaptureRequest` 返回 ≠ 拍完**：完成在 `processCaptureResult`。
3. **`ERROR_CAMERA_IN_USE` ≠ HAL 错**：是框架仲裁。
4. **黑屏不一定是 HAL**：先看 Surface/session/消费者。
5. **dump 是快照**：需要时间线时用 logcat/perfetto。


### 8.4 Android 14-16 对 Camera 调试的影响

| 版本 | 变化 | 调试影响 |
|---|---|---|
| Android 14 | Camera AIDL provider 成为主干；Ultra HDR/JPEG_R、CameraExtension 增强 | 新平台优先查 AIDL provider；HDR 相关要看 `JPEG_R` 与 extension 能力 |
| Android 15 | Low Light Boost、手动闪光强度、HDR headroom | 暗光/闪光问题要区分 App 请求、HAL 能力与 extension |
| Android 16 | Hybrid AE、Motion Photo、HEIC UltraHDR、车载共享相机 | 多摄/共享相机会话要查 `CameraSharedCaptureSession` 与共享配置；旧版无此接口 |

**口径**：以上基于公开 AOSP/官方文档，非 Android 13 基线实测；新版不写行号。详见 `camera/22_version_diff`。

### 8.5 日志字段怎么读

Camera 日志分散在 App、CameraService、Camera3Device、HAL 四层，字段语义如下：

| 字段/关键字 | 出处 | 含义 | 误判点 |
|---|---|---|---|
| `connect`/`connectDevice` + PID/UID | CameraService | 客户端连接/仲裁 | 被拒绝不等于 HAL 坏 |
| `configureStreams` + streamId/format/size | Camera3Device/HAL | 流配置 | 失败常是 Surface/格式不支持 |
| `processCaptureRequest` + frameNumber | HAL | 请求收下 | 不代表拍完 |
| `processCaptureResult` + frameNumber | HAL/OutputUtils | 结果回来 | metadata 与 buffer 可分多次 |
| `getBuffer`/`returnBuffer` | Camera3Stream | buffer 借还 | 超时多是消费者不释放 |
| `ERROR_CAMERA_*` | CameraService/HAL | 错误码 | 先分清框架仲裁与 HAL 错误 |

**读法**：用 frameNumber 把 request/result/buffer 串起来；同一帧的 metadata 与 buffer 可能分开到；不要用单条日志判断整条链路。

### 8.6 调试检查清单

1. `CAMERA` 权限与 `appops get <pkg> CAMERA` 正常吗？
2. `dumpsys media.camera` 有相机、有客户端吗？
3. openCamera 失败的错误码是仲裁还是 HAL？
4. stream 配置成功吗？format/size/usage 与 HAL 能力匹配吗？
5. request 入队了吗？in-flight 是否只增不减？
6. 有 `processCaptureResult` 吗？frameNumber 连续吗？
7. getBuffer/returnBuffer 是否平衡？消费者是否及时 close？
8. `lshal`/`service list` 的 provider 与 manifest/产品包一致吗？
9. 换一个分辨率/格式能否复现？
10. perfetto 里首帧/掉帧卡在哪一段？


### 8.7 五分钟现场排障剧本

1. **固定现象**：打不开/黑屏/绿屏/掉帧/首帧慢，是否特定相机/分辨率/App。
2. **查权限**：`dumpsys package` + `appops get <pkg> CAMERA`；隐私开关。
3. **抓快照**：`dumpsys media.camera > /data/local/tmp/camera.txt`；`lshal | grep camera`。
4. **看连接**：CameraService 的 connect/拒绝原因；谁占着相机。
5. **看流**：`Camera3Device` 的 stream 配置；format/size/usage。
6. **看请求**：request 是否入队，in-flight 是否只增不减。
7. **看结果**：`processCaptureResult` 的 frameNumber 是否连续；buffer 是否归还。
8. **看消费者**：App 是否及时 close Image/Surface；`maxImages` 是否过小。
9. **看 HAL**：`logcat -b crash`/tombstone；HAL 服务是否还在。
10. **留证**：dump + logcat + perfetto 一起归档，标注复现步骤。


### 8.8 dumpsys 字段速查

| 段落 | 含义 | 异常时说明什么 |
|---|---|---|
| `Camera provider` | Provider 枚举 | 空查 manifest/服务/SELinux |
| `Camera devices` | 设备与状态 | IDLE/ACTIVE 判断占用 |
| `Active clients` | 客户端 PID/UID/包名 | 判断谁占着相机 |
| `Streams` | 流配置 | 缺流查 configureStreams |
| `Requests` | 请求队列/in-flight | 只增不减查 HAL/消费者 |
| `Session stats` | 帧/错误统计 | 掉帧/错误定位 |

> 不同版本字段顺序会变，先落文件再按关键字检索。


### 8.9 三条误判提醒

1. **有日志不等于有帧**：`processCaptureRequest` 只代表 HAL 收下，完成要看 `processCaptureResult`。
2. **有帧不等于上屏**：App 收到 `Image` 后还要 queue 到 Surface，显示问题要查 SF/HWC。
3. **HAL 错误不等于 HAL 根因**：buffer 超时、消费者不释放、流配置失败都会表现成 HAL 错误码。
