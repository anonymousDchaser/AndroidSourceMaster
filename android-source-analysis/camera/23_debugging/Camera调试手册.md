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

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把调试手册从「命令清单」变成「拿一份现场证据就能定位」的能力：先用 ZPD 找到自己是缺命令、缺字段还是缺链路，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮扛追问与反例、第 3 轮压缩成三句话并迁移到其它媒体子系统。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 会用 `adb`/`logcat`/`dumpsys` 基本命令、知道 Camera 有 App 与服务两层 | 不看本文能说出「`processCaptureRequest` 返回只代表收下」 | 答不出先补 1.1 五段表 |
| 最近发展区（借力可学会） | 五段模型、`CameraService::dump`/`Camera3Device::dump` 字段、`getBuffer`/`returnBuffer` buffer 生命周期、`frameNumber` 串联、三个真实案例、五分钟排障剧本 | 借助 2.1-2.6 的 `CameraService.cpp:4349`、`Camera3Device.cpp:488`、`Camera3Stream.cpp:650/740`，能对一份 dump 与 logcat 说出缺哪段 | 先看 1.4/1.5 与 2.1-2.4 → 合上文档口述 → 只卡壳处回看对应字段 |
| 超出当前区（暂不要求） | HAL/ISP 内部、sensor 驱动、3A 算法、Android 14-16 新字段的具体实现 | 知道它们以厂商日志与对应版本基线为准即可 | 读第 6 章边界说明与 8.4 节口径说明 |

**先行组织者（读前 30 秒）**：Camera 调试像查一条流水线为什么没出货——先看门口保安放不放行（权限/AppOps/连接），再看车间有没有排产（session/stream），再看机器有没有收到订单（request），再看成品有没有下线（result），最后看仓库有没有把货交给客户并收回托盘（buffer 归还）。每一段的证据都不同，先确定断在哪一段。

**本专题 3 个代码锚点（记住这 3 处，证据就能落到源码上）**：
1. `CameraService::dump`（`CameraService.cpp` 行 4349）与 `Camera3Device::dump`（`Camera3Device.cpp` 行 488）：`dumpsys media.camera` 的两级快照入口。
2. `Camera3Stream::getBuffer`（`Camera3Stream.cpp` 行 650）与 `returnBuffer`（行 740）：buffer 借还的两个端点。
3. `processCaptureResult`（`Camera3OutputUtils.cpp` 行 467）与 `returnOutputBuffers`（`:685`）：结果聚合与 buffer 归还。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 HAL、fence、BufferQueue 这些词，把「相机坏了怎么分段查」讲明白。

**我的 30 秒人话版**：
> 相机出问题时，别把它当一个黑盒子。把整条链路看成五段接力：App 申请、系统服务放行、服务端配好画面流、硬件厂商按订单拍摄并把画面送回来、最后交给屏幕或应用。每一段都有固定的状态和日志；你只要先固定现场证据，再看哪一段没交棒，就知道该找谁，而不是一上来就换硬件。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| `dumpsys media.camera` 输出太大怎么读 | 先落文件 `/data/local/tmp/camera_dump.txt`，按 `Camera provider`、`Camera devices`、`Active clients`、`Streams`、`Requests`、`Session stats` 分段落检索；对应 `CameraService::dump`（行 4349）与 `Camera3Device::dump`（行 488）（2.1、2.3、8.8 节） | dump 是快照不是日志，先落文件再按段查 |
| 「getBuffer 超时」是谁的锅 | `Camera3Stream::getBuffer`（行 650）等不到空闲 buffer，通常是消费者没 `release`（2.4 节、Q3） | 先看 App 是否长时间持有 `Image`、`maxImages` 是否太小，再谈加 buffer |
| 「被占用」和「HAL 崩了」怎么分 | `ERROR_CAMERA_IN_USE`/`ERROR_MAX_CAMERAS_IN_USE` 来自 `validateConnectLocked`（`:1174`）/`handleEvictionsLocked`；HAL 错是 `ERROR_CAMERA_DEVICE`/`ERROR_CAMERA_SERVICE` 伴随 tombstone（2.2、Q2） | 错误码先分框架仲裁与 HAL 错误 |

**本轮过关标准**：合上文档，能用「五段接力」讲清每段的第一证据命令，并说出「为什么先看 buffer 有没有回，再看 HAL」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 `processCaptureRequest` 返回成功不代表拍完了？
   - **答**：它只代表 HAL 收下请求；真正完成要看 `processCaptureResult`，metadata 与 buffer 可以分多次返回、按 `frameNumber` 聚合，再由 `returnOutputBuffers`（`:685`）逐块归还。
   - **源码证据**：`Camera3OutputUtils.cpp` 行 467 的 `processCaptureResult` 与 `:685` 的 `returnOutputBuffers`（2.5 节、8.5 节字段表）。
2. **追问**：`getBuffer` 超时，为什么先查消费者而不是加 buffer？
   - **答**：`getBuffer`（`Camera3Stream.cpp` 行 650）从 BufferQueue 借不到空闲 buffer，最常见是消费者没及时 `release`；`returnBuffer`（行 740）失败则说明流状态异常/消费者断开，`Camera3OutputStream`（`:259`/`:347`）负责 dequeue/queue 与 fence。
   - **源码证据**：`Camera3Stream.cpp` 行 650 / 行 740、`Camera3OutputStream.cpp` `:259`/`:347`；先看 `dumpsys SurfaceFlinger --latency <Surface名>` 与 App 的 `Image.close()`（2.4 节、Q3）。
3. **追问**：`ERROR_CAMERA_IN_USE` 和 `ERROR_CAMERA_DEVICE` 怎么区分？
   - **答**：前者来自 `CameraService` 的 `validateConnectLocked`/`handleEvictionsLocked`，属于框架仲裁，HAL 可能未被调用；后者伴随 HAL 日志/tombstone，要查 `lshal`/`service list` 与 `logcat -b crash`。
   - **源码证据**：`CameraService.cpp` 行 1589-1616 的 `connect`、行 1174 的 `validateConnectLocked`（2.2 节）；`CameraService::dump` 行 4349 的 `Active clients`（8.8 节、Q2、Q6）。
4. **追问**：`dumpsys media.camera` 有相机但 `openCamera` 失败，或者根本没有相机，分别怎么查？
   - **答**：有相机但 open 失败查 `CameraService` 拒绝原因与仲裁（`Active clients`）；没有相机查 `CameraProviderManager::initialize`（`CameraProviderManager.cpp` 行 153）先 HIDL（行 162）再 AIDL（行 167），再看 manifest、产品包、`lshal`/`service list`、SELinux avc。
   - **源码证据**：`CameraProviderManager.cpp` 行 153 / 行 162 / 行 167；本基线 manifest 同时声明 AIDL/HIDL 但只构建 HIDL 2.6 厂商实现（2.6 节、Q9）。
5. **追问**：首帧慢怎么量化？
   - **答**：打点 `openCamera` → `onOpened` → `configureStreams` → 首个 request → 首个 `processCaptureResult` → 首个 `queueBuffer` → 上屏；阶段时间看 `dumpsys media.camera` 与 `Camera3Device` 日志，SF 首帧用 perfetto。
   - **源码证据**：2.5 节 `processCaptureResult` 与 `Camera3OutputUtils.cpp` 行 467 的结果聚合点；`Camera3Device::dump` 行 488 的流/请求状态（Q5）。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`lshal` 为空就是没有相机」→ 错。AIDL provider 不在 `lshal`，要看 `dumpsys media.camera` 与 `service list`（8.3 节、Q9）。
- **反例 2**：「`processCaptureRequest` 返回就是拍完」→ 错。完成要看 `processCaptureResult`（8.3 节、8.5 节）。
- **反例 3**：「`ERROR_CAMERA_IN_USE` 是 HAL 错」→ 错。它是框架仲裁（8.3 节、Q2）。
- **反例 4**：「dump 就是日志」→ 错。dump 是某一时刻的快照，需要时间线时用 logcat/perfetto（8.2、Q7）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 拿到 `dumpsys media.camera` 只会往下翻，说不出六段落各看什么 → 回看 8.8、Q7。
2. 把 `getBuffer` 超时归因于 HAL 慢，说不出 `Camera3Stream.cpp:650/740` 与消费者 `close` → 回看 2.4、Q3、8.1 案例 B。
3. 说不出 `frameNumber` 如何把 request/result/buffer 串起来，或把 `connect` 日志当成 HAL 错误 → 回看 8.5、2.2。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 Camera 调试方法论，并能把同一套「分段固定证据 + 序号串联」迁移到其它媒体/外设链路。

**三句话压缩版**：
1. **是什么**：Camera 调试是把「App → CameraService → Camera3Device → HAL → buffer/驱动」五段切开，用 `dumpsys media.camera`、`lshal`、`logcat`、`dumpsys SurfaceFlinger` 与 buffer 生命周期把「谁没给帧、谁没还 buffer」钉死。
2. **怎么走**：先确认能不能开（`CameraService::dump` 行 4349、`validateConnectLocked` `:1174`）→ 再看有没有流与请求（`Camera3Device::dump` 行 488）→ 再看 `processCaptureResult`（`Camera3OutputUtils.cpp` 行 467）→ 最后看 `getBuffer`/`returnBuffer`（`Camera3Stream.cpp` 行 650/740）与消费者；用 `frameNumber` 把同一帧串起来。
3. **为什么/边界**：CameraService 只编排与仲裁、不碰像素；HAL 只负责成像；`processCaptureRequest` 返回不等于拍完，`ERROR_CAMERA_IN_USE` 不等于 HAL 错，dump 是快照不是时间线；HAL/ISP 内部与 Android 14-16 新字段属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画五段横线：`App`（`dumpsys package`/`appops get <包名> CAMERA`）→ `CameraService`（`CameraService::dump` 行 4349、`Active clients`）→ `Camera3Device`（`Camera3Device::dump` 行 488、`Streams`/`Requests`）→ `HAL`（`lshal | grep -i camera`、`logcat -b crash`）→ `buffer/驱动`（`Camera3Stream.cpp` 行 650/740、`dumpsys SurfaceFlinger --latency <Surface名>`）。中线画一个 `frameNumber` 标签，依次连 `processCaptureRequest` → `processCaptureResult` → `getBuffer`/`returnBuffer`。

**迁移题（换场景仍用同一框架）**：
- 问题：把这里的排障方法迁移到「录音断续 / 音频无声」，五段与证据怎么套？
- 参考思路：沿用「App → 系统服务 → 中间引擎 → HAL → buffer/驱动」五段；每段先固定 `dumpsys`/`logcat` 快照，再按「权限/AppOps → 流配置 → 请求/回调 → buffer 借还」定位；同样先做系统 App 交叉验证与最小复现。
- **参考思路的正确性提示**：本文只覆盖 Camera 栈；音频侧的命令、tag 与字段本文未核，迁移时按同一分段方法查对应源码与文档。

**最终通关自测（3 题，全部能答才算学会）**：
1. 给定一份 `dumpsys media.camera`，说出如何用 8.8 节六段落判断「有相机但没流」还是「有流但没请求」。
2. 给定 `getBuffer` 超时，按 2.4 节与 8.1 案例 B 说出先查谁、看哪条日志、如何验证。
3. 不看文档，复述 8.7 五分钟现场排障剧本的 10 步，并给每步配一个命令。

**回到原文补课路径**：
- 五段模型与通用命令：回看 1.1-1.5。
- 源码入口与字段：回看 2.1-2.6、8.5、8.8。
- 案例与剧本：回看 8.1、8.6、8.7、8.9。
- 版本影响：回看 8.4、`22_version_diff`；故障树见 `20_troubleshooting`。
