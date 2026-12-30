# Camera 故障树与排障手册（功能 20）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 深度案例库：本文是「症状速查表」；10 个从发现、取证到修复的完整模拟故障复盘见 [perf_debug 深度案例库](../../perf_debug/06_deep_cases/README.md)。

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/av/services/camera/libcameraservice/CameraService.cpp`、`device3/Camera3Device.cpp`、`device3/Camera3OutputStream.cpp`、`device3/Camera3OutputUtils.cpp`、`frameworks/base/core/java/android/hardware/camera2/*`。
> 一句话摘要：Camera 的故障几乎都不是「相机坏了」，而是**某一层的契约没对上**。排障的正确顺序是「固定证据 → 判断层 → 最小复现 → 修复验证」，而不是一上来就换 HAL 或重刷版本。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

这是一份**按症状组织的 Camera 排障手册**。它不重复 API 教程，而是回答：

- 看到黑屏/绿屏/花屏，先怀疑哪一层？
- `openCamera` 失败，怎么区分权限、占用、HAL、服务崩溃？
- 首帧慢、掉帧、发热，怎么拿到可量化证据？
- HAL crash、buffer 超时、音画不同步，日志里搜什么？

每个症状都给「**层 → 命令 → 日志关键字 → 根因 → 处理**」五段。

### 1.2 为什么（Why）——为什么必须分层

1. **Camera 是五层跨进程链路**：App/Camera2 → cameraserver → Camera3Device → HAL → 驱动/ISP。任何一层都能表现成「黑屏」。
2. **症状与根因经常错位**：App 看到 `ERROR_CAMERA_DEVICE`，根因可能是 HAL 进程崩溃；预览绿屏，根因可能是格式/stride 或 GPU 纹理。
3. **日志分散在多个进程**：`cameraserver`、HAL 进程、App 进程各有 tag；只看 App logcat 会漏掉关键信息。
4. **buffer/fence 问题有延迟性**：一块 buffer 没归还，可能几秒后才表现为 `getBuffer` 超时或掉帧。
5. **定制改动会引入新故障**：改 HAL、改流组合、改权限后，必须回到「层」上验证，而不是凭感觉回滚。

### 1.3 怎么做（How）

固定四步：

1. **固定证据**：时间点、机型/版本、复现步骤、`dumpsys media.camera`、完整 logcat（含 cameraserver 与 HAL）。
2. **判断层**：先看 `open` 是否成功，再看 `configureStreams` 是否成功，再看 `processCaptureRequest/Result` 是否有回包，最后看 buffer 是否到消费者。
3. **最小复现**：用系统相机/最小 Demo 复现，排除 App 业务代码；用 `cmd media.camera`/`dumpsys` 看服务端状态。
4. **修复验证**：改一层、验一层；保留属性开关与回退路径。

### 1.4 分层排障总图

```mermaid
graph TD
    APP["App Camera2/NDK"]
    CS["cameraserver CameraService"]
    DEV["Camera3Device 请求线程"]
    HAL["Camera HAL Provider"]
    DRV["驱动 ISP Sensor"]
    APP -->|open/session/request| CS
    CS -->|connect/configure| DEV
    DEV -->|StreamBuffer| HAL
    HAL -->|像素与 fence| DRV
    HAL -->|processCaptureResult| DEV
    DEV -->|queueBuffer| APP
```

**评述**：排障时先问「断在哪一段」：`open` 没成功是 CS/HAL；`configureStreams` 失败是组合/HAL；请求没回包是 DEV/HAL；有回包但画面不对是 buffer/格式/消费者。

### 1.5 先固定证据（通用命令）

```bash
# 1. 服务与设备状态
adb shell service list | grep media.camera
adb shell dumpsys media.camera > /tmp/camera_dump.txt
adb shell lshal | grep -i camera

# 2. 相机相关日志（App + cameraserver + HAL）
adb logcat -b all -v threadtime -s CameraService Camera3Device Camera2Client \
    CameraDeviceClient CameraProviderManager HidlCameraProvider CameraHal

# 3. 进程与线程
adb shell top -H -p $(pidof cameraserver)
adb shell ps -A | grep -i camera

# 4. 显示/合成
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell dumpsys gfxinfo <包名>

# 5. 权限/AppOps
adb shell dumpsys package <包名> | grep -i camera
adb shell appops get <包名> CAMERA
```

**注意**：`dumpsys media.camera` 输出很大，先落文件再检索；不要只截几行。

---

## 2. 核心代码剖析：按症状的故障树

### 2.1 症状一：预览黑屏

**先判断层**：App 是否 `onOpened`？`onConfigured` 是否回调？Surface 是否有效？

```bash
adb logcat -s CameraService Camera3Device Camera2Client CameraDeviceClient
adb shell dumpsys media.camera | grep -i -A5 "client\|stream"
adb shell dumpsys SurfaceFlinger --list | grep -i <包名>
```

**日志关键字**：

- `CameraService::connect X ... rejected`：连接被拒（权限/占用/ID 错）。
- `configureStreams` + `UNSUPPORTED_CONFIGURATION`：流组合不支持。
- `Surface has been abandoned` / `BufferQueue has been abandoned`：Surface 提前销毁。
- `Can't transition to active`：请求已下发但 HAL 没进入 active。

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| 权限没给 | `connect rejected (PID ... )` + `appops` 无 CAMERA | 授 `CAMERA` 权限/检查 AppOps |
| 相机被占用 | `ERROR_CAMERA_IN_USE` / `MAX_CAMERAS_IN_USE` | 关掉其他相机客户端，或调整仲裁 |
| Surface 生命周期错 | `abandoned` / `onConfigured` 后立刻 `surfaceDestroyed` | 会话建立后再起预览；Surface 销毁时重建会话 |
| 流组合不支持 | `UNSUPPORTED_CONFIGURATION` | 换尺寸/格式，减少流数 |
| HAL 没起来 | `lshal` 无 camera provider | 查 `camerahalserver`/init.rc/sepolicy |
| HAL 崩溃 | `Camera3Device: Device error` / `serviceDied` | 看 tombstone，修 HAL |

**最小复现**：用系统相机 App 打开同一颗 camera id；如果系统相机也黑，问题在服务/HAL；如果只有你的 App 黑，问题在 App 的 Surface/会话。

### 2.2 症状二：绿屏、花屏、条纹

**先判断层**：HAL 输出格式 vs 消费者解读格式。

```bash
adb shell dumpsys media.camera | grep -i -A10 "stream configuration"
adb logcat -s Camera3Device BufferQueueConsumer gralloc
```

**日志关键字**：

- `overrideFormat` / `PRIVATE`：HAL 实际格式与请求不同。
- `stride` / `pixelStride` 相关日志。
- `gralloc` 分配/导入失败。

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| YUV stride 未处理 | 画面斜条纹/错位 | 按 `Image.Plane.getRowStride/getPixelStride` 取地址 |
| UV 顺序反 | 红蓝对调/绿屏 | 确认 NV12 vs NV21，按消费者要求转换 |
| PRIVATE 当 YUV 读 | 花屏/绿屏 | PRIVATE 只能给 GPU/编码器，不能按 NV21 解析 |
| 格式/尺寸不匹配 | 建会话失败或画面拉伸 | 用 `StreamConfigurationMap.getOutputSizes` 校验 |
| GPU 纹理矩阵未应用 | 旋转/镜像/黑边 | 应用 `SurfaceTexture.getTransformMatrix` |

**最小复现**：把同一路流接到 `ImageReader`（YUV）和 `SurfaceView`（PRIVATE）分别看，判断是「HAL 输出」还是「消费者解读」问题。

### 2.3 症状三：`openCamera` 失败/被占用

**先判断层**：`CameraService::connect` 的拒绝原因。

```bash
adb logcat -s CameraService
adb shell dumpsys media.camera | grep -i "active\|evict\|in use"
adb shell appops get <包名> CAMERA
```

**日志关键字**：

- `connect X (PID ...) rejected (invalid camera ID ...)`：ID 不存在/不可见。
- `rejected (camera ... is not connected)`：设备未枚举。
- `rejected (existing client(s) with higher priority)`：优先级仲裁失败。
- `ERROR_CAMERA_IN_USE` / `ERROR_MAX_CAMERAS_IN_USE` / `ERROR_CAMERA_DISABLED`。

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| camera id 错 | `invalid camera ID` | 用 `getCameraIdList` 重新枚举 |
| 权限/可见性 | `rejected` + `dumpsys package` 无 CAMERA | 授权；系统相机可见性另查 |
| 被高优先级占用 | `higher priority` | 关掉占用方，或调整仲裁策略 |
| 设备被禁用 | `ERROR_CAMERA_DISABLED` | 查设备策略/隐私开关 |
| HAL 未枚举 | `lshal` 无 provider | 查 provider 服务/ manifest |

**最小复现**：`adb shell cmd media.camera` 或系统相机打开同一 id；对比是否只有你的进程失败。

### 2.4 症状四：首帧慢

**先判断层**：open 耗时、configureStreams 耗时、首帧 request 到 result 的耗时。

```bash
adb logcat -s CameraService Camera3Device Camera2Client
adb shell dumpsys media.camera | grep -i "open\|configure"
# 需要 systrace/perfetto 看 camera 与 sched
```

**日志关键字**：

- `CameraService::connect` 到 `onOpened` 的时间差。
- `configureStreams` 前后时间戳。
- 首帧 `processCaptureResult` 的 `frame_number`/时间戳。

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| 打开链路慢 | connect → onOpened 几百 ms | 预打开/复用会话；减少 HAL 初始化 |
| 流配置慢 | configureStreams 耗时长 | 减少流数、降分辨率、复用会话 |
| 首帧 3A 未收敛 | 首帧很暗/很亮 | 等 AE 收敛或用预置 3A 参数 |
| 预览 Surface 未就绪 | onConfigured 后黑一段时间 | 先建 Surface 再建会话 |
| 后台线程被阻塞 | 主线程/Handler 卡顿 | 相机调用放独立线程 |

**量化口径**：首帧时间 = `onOpened` 时间戳到首个 `onCaptureCompleted`/首帧上屏时间；不要用「感觉」。

### 2.5 症状五：掉帧/卡顿

**先判断层**：请求帧率、HAL 出帧、消费者消费速度、buffer 背压。

```bash
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell dumpsys gfxinfo <包名>
adb shell top -H -p $(pidof cameraserver)
adb logcat -s Camera3Device BufferQueueProducer
```

**日志关键字**：

- `wait for output buffer return timed out`：消费者没及时归还 buffer。
- `dequeueBuffer: ... timeout`：生产者借不到 buffer。
- `Can't queue buffer` / `BufferQueue has been abandoned`。
- `Dropping a frame for stream`。

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| 消费者慢 | SurfaceFlinger/编码器/ImageReader 处理慢 | 降低分辨率/帧率；减少每帧 CPU 工作 |
| buffer 太少 | `maxImages`/`maxBuffers` 小 | 适当增加 buffer，但别无限加 |
| 请求帧率过高 | `setRepeatingRequest` 频率/HAL 能力不匹配 | 用 `CONTROL_AE_TARGET_FPS_RANGE` 约束 |
| 线程阻塞 | 相机回调线程做重活 | 回调只入队，处理放后台线程 |
| 热降频 | 温度高后帧率下降 | 降温/降码率/降分辨率 |

### 2.6 症状六：发热、降频、功耗高

**先判断层**：分辨率/帧率/编码/预览格式。

```bash
adb shell dumpsys thermalservice
adb shell top -H -p $(pidof cameraserver)
adb shell dumpsys media.camera | grep -i "fps\|size"
```

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| 高分辨率高帧率 | 4K@60 长时间 | 降分辨率/帧率；按场景切换 |
| YUV 软件转换 | CPU 高、GPU 低 | 改 PRIVATE + GPU/编码器 |
| 编码器软件路径 | 编码线程吃满 | 用硬件编码 Surface 输入 |
| 预览+录像+拍照三流 | stream 数多 | 复用/共享 stream，减少组合 |
| 日志刷屏 | logcat 高频 | 限流/关闭 debug 日志 |

**注意**：温度阈值与降频策略是平台相关，必须用 `thermalservice` 与实测曲线，不要套用别的机型。

### 2.7 症状七：HAL crash / `ERROR_CAMERA_DEVICE`

**先判断层**：cameraserver 是否收到 HAL 死亡；HAL 进程 tombstone。

```bash
adb logcat -b crash -s cameraserver CameraService
adb shell dumpsys media.camera | grep -i "error\|died"
adb shell ls /data/tombstones/
adb shell lshal | grep -i camera
```

**日志关键字**：

- `serviceDied` / `HAL died` / `Camera3Device: Device error`.
- `ERROR_CAMERA_DEVICE` / `ERROR_CAMERA_SERVICE`.
- tombstone 里的 HAL 进程名/调用栈。

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| HAL 进程崩溃 | tombstone / `serviceDied` | 修 HAL；加崩溃重启/降级 |
| HAL 返回错误 | `processCaptureResult` status error | 看 HAL 日志与错误码 |
| 驱动/ISP 超时 | HAL 日志 timeout | 查驱动/硬件 |
| 资源耗尽 | fd/内存泄漏 | `dumpsys meminfo`/`ls /proc/<pid>/fd` |

**最小复现**：反复 open/close/configure，观察是否必现；用 `lshal` 看服务是否还在。

### 2.8 症状八：buffer 泄漏/`getBuffer` 超时

**先判断层**：HAL 是否归还 buffer；消费者是否 release。

```bash
adb logcat -s Camera3Device Camera3Stream BufferQueueProducer BufferQueueConsumer
adb shell dumpsys media.camera | grep -i "buffer\|outstanding"
```

**日志关键字**：

- `wait for output buffer return timed out after ...ms (max_buffers ...)`。
- `isOutstandingBuffer` / `removeOutstandingBuffer` 相关。
- `dequeueBuffer: ... timeout`。
- `BufferQueue has been abandoned`。

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| HAL 没归还 | outstanding 数持续增长 | 修 HAL 的 `processCaptureResult`/错误路径 |
| 消费者没 release | ImageReader 未 close / Surface 未消费 | 及时 `Image.close()`；检查 Surface 生命周期 |
| buffer 数太少 | 高负载下必然超时 | 按 HAL `maxBuffers` 配置 |
| 错误路径没 cancel | 丢帧后 buffer 卡住 | 确认 `cancelBuffer` 分支 |

**关键认知**：buffer 是「借出 → 归还」的信用链；任何一方不还，最终都会表现为超时/掉帧。

### 2.9 症状九：拍照方向错/EXIF 错

**先判断层**：`JPEG_ORIENTATION`、`SENSOR_ORIENTATION`、EXIF、显示旋转。

```bash
adb shell dumpsys media.camera | grep -i orientation
# 拉回照片看 EXIF
exiftool photo.jpg | grep -i orientation
```

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| JPEG_ORIENTATION 算错 | 成片方向与预览不一致 | 用 `SENSOR_ORIENTATION` + 显示旋转计算 |
| EXIF 二次旋转 | 看图软件里又转一次 | 像素已旋正时把 EXIF 写 0 |
| 前置镜像 | 自拍左右反 | 前置按镜像矩阵处理 |
| 水印后方向丢 | 水印图方向错 | 先按 EXIF 旋正再画水印 |

### 2.10 症状十：录像音画不同步

**先判断层**：视频 PTS、音频 PTS、封装时间基。

```bash
adb logcat -s MediaCodec MediaMuxer AudioRecord
# 用 ffprobe 看容器时间戳
ffprobe -show_streams -show_packets out.mp4
```

**根因与处理**：

| 根因 | 证据 | 处理 |
|---|---|---|
| 视频 PTS 未归一化 | 首帧时间戳很大 | 减去首帧时间戳 |
| 音频时钟漂移 | 长录像越来越偏 | 用音频时钟校准视频 PTS |
| 封装时间基不一致 | ffprobe 显示异常 | 统一到同一 timebase |
| 编码器丢帧 | 视频帧数少于预期 | 查编码器队列/码率 |

### 2.11 症状十一：CTS/VTS/ITS 失败

**先判断层**：是能力声明、流组合、metadata 还是性能。

```bash
# 看失败用例与日志
adb logcat -s CameraService Camera3Device
# 检查 HAL 版本/能力
adb shell lshal | grep camera
adb shell dumpsys media.camera | grep -i "capabilit\|stream"
```

**常见根因**：

| 根因 | 证据 | 处理 |
|---|---|---|
| 能力位虚报 | CTS 检查 `REQUEST_AVAILABLE_CAPABILITIES` | 按真实能力声明，不要多报 |
| 流组合不支持 | ITS 配流失败 | 按 `SCALER_AVAILABLE_STREAM_COMBINATIONS` 实现 |
| metadata 缺失 | CTS 检查 key | 补全 `CameraCharacteristics`/`CaptureResult` |
| 性能不达标 | ITS 帧率/延迟 | 优化 HAL/ISP，或降级能力声明 |

**原则**：CTS/VTS/ITS 失败优先怀疑「声明与实现不一致」，不要先改测试。

### 2.12 日志与命令速查表

| 目标 | 命令 | 关键输出 |
|---|---|---|
| 服务状态 | `dumpsys media.camera` | client、stream、device、error |
| HAL 服务 | `lshal \| grep camera` | provider 是否存在 |
| 连接拒绝 | `logcat -s CameraService` | rejected 原因 |
| 流配置 | `logcat -s Camera3Device` | configureStreams 结果 |
| buffer | `logcat -s Camera3Stream BufferQueue*` | 超时/abandoned |
| 帧率 | `dumpsys SurfaceFlinger --latency` | P50/P90/P99 |
| 进程 | `top -H -p $(pidof cameraserver)` | 线程 CPU |
| 权限 | `appops get <pkg> CAMERA` | allow/deny |
| 温度 | `dumpsys thermalservice` | 温度/降频 |

---

## 3. 执行流程（Mermaid 排障决策图）

```mermaid
flowchart TD
    S["出现相机问题"]
    OPEN{"open 成功"}
    CFG{"configureStreams 成功"}
    RES{"有 CaptureResult"}
    BUF{"消费者拿到帧"}
    L1["查权限 占用 HAL 服务"]
    L2["查流组合 格式 尺寸"]
    L3["查请求线程 HAL 回包"]
    L4["查 buffer fence 消费者"]
    S --> OPEN
    OPEN -- 否 --> L1
    OPEN -- 是 --> CFG
    CFG -- 否 --> L2
    CFG -- 是 --> RES
    RES -- 否 --> L3
    RES -- 是 --> BUF
    BUF -- 否 --> L4
    BUF -- 是 --> OK["画面/功能问题 查格式与元数据"]
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 预览黑屏，你怎么在 5 分钟内定位到层？
**常考厂商**：小米 / 比亚迪
**考点**：分层排障
**答案**：
- 先看 `onOpened`/`onConfigured` 是否回调；
- 再看 `dumpsys media.camera` 有没有 client/stream；
- 再看 `logcat -s Camera3Device` 有没有 `configureStreams` 失败；
- 最后看 Surface 是否 `abandoned`。
- **加分项**：用系统相机交叉验证，区分 App 与服务端。

### Q2. `ERROR_CAMERA_IN_USE` 和 `ERROR_MAX_CAMERAS_IN_USE` 有什么区别？
**常考厂商**：OPPO / vivo
**考点**：仲裁
**答案**：
- 前者是同一颗相机被占用；后者是同时打开的相机数量超限；
- 都来自 CameraService 的仲裁，不是 HAL；
- 处理：关闭占用方/降低并发，或调整优先级。
- **加分项**：`handleEvictionsLocked` 决定踢谁。

### Q3. 绿屏/花屏一般是什么原因？
**常考厂商**：传音 / 车厂
**考点**：格式/stride
**答案**：
- YUV stride/pixelStride 没按 `Image.Plane` 处理；
- UV 顺序（NV12/NV21）反；
- 把 PRIVATE 当 YUV 读；
- GPU 纹理矩阵没应用。
- **加分项**：用 ImageReader 与 SurfaceView 交叉验证。

### Q4. `getBuffer` 超时说明什么？
**常考厂商**：大疆 / 华为
**考点**：buffer 背压
**答案**：
- 消费者没及时 `releaseBuffer`，或 HAL 没归还；
- BufferQueue 槽位耗尽，生产者借不到；
- 查 `wait for output buffer return timed out` 与 outstanding 数。
- **加分项**：buffer 是信用链，不是越多越好。

### Q5. 首帧慢怎么量化、怎么优化？
**常考厂商**：比亚迪 / 理想
**考点**：延迟
**答案**：
- 量化：`onOpened` → 首帧 `onCaptureCompleted`/上屏；
- 优化：减少流数、复用会话、预打开、等 AE 收敛、Surface 提前就绪；
- 用 perfetto/systrace 看 open/configure 的耗时。
- **加分项**：不要用「感觉快了」验收。

### Q6. HAL crash 后 App 会收到什么？怎么恢复？
**常考厂商**：小米 / 荣耀
**考点**：错误恢复
**答案**：
- `ERROR_CAMERA_DEVICE` / `onDisconnected` / `ERROR_CAMERA_SERVICE`；
- App 应关闭 device、重建 session、必要时重开相机；
- 系统侧看 tombstone、`lshal`、`serviceDied`。
- **加分项**：不要无限重试，要退避与降级。

### Q7. 录像音画不同步怎么查？
**常考厂商**：字节 / 快手
**考点**：PTS
**答案**：
- 用 `ffprobe` 看音视频首包 PTS 与时长；
- 视频 PTS 用 `SurfaceTexture.getTimestamp` 归一化；
- 音频用 `AudioRecord` 时间戳对齐；
- 长录像要处理时钟漂移。
- **加分项**：封装时间基要统一。

### Q8. 拍照方向错，先查哪几个 key？
**常考厂商**：vivo / OPPO
**考点**：EXIF
**答案**：
- `JPEG_ORIENTATION`（`CaptureRequest.java:2636`）；
- `SENSOR_ORIENTATION`（`CameraCharacteristics.java:4372`）；
- `ExifInterface.TAG_ORIENTATION`（`ExifInterface.java:127`）。
- **加分项**：像素旋正后 EXIF 写 0，避免二次旋转。

### Q9. CTS/VTS/ITS 失败，为什么先怀疑能力声明？
**常考厂商**：华为 / 车厂
**考点**：兼容性
**答案**：
- CTS 会按 `CameraCharacteristics` 的能力位与流组合逐项验证；
- 虚报能力会导致测试跑不支持的组合；
- 先让声明与 HAL 实现一致，再谈优化。
- **加分项**：ITS 还看帧率/延迟/画质。

### Q10. 现场没有 root，怎么尽量拿到证据？
**常考厂商**：Tier1 / 售后
**考点**：可观测性
**答案**：
- `dumpsys media.camera`、`dumpsys SurfaceFlinger`、`dumpsys gfxinfo` 普通权限可跑；
- `logcat` 抓 App 与相机 tag；
- 让用户复现并记录时间点；
- 需要 HAL 日志时再申请 root/eng 版本。
- **加分项**：先把「时间点 + 复现步骤 + 现象」固定，再谈日志。

---

## 5. 新手阅读指引

#### 第 1 步：先建立「层」的概念
- **读什么**：本文 1.4；`01_architecture`。
- **为什么读**：不知道层，就会把所有问题归咎于 HAL。
- **答案要点**：App/CS/DEV/HAL/驱动五层，open→configure→request→result→buffer 五段。
- **自测问题**：黑屏时先看哪两个回调？

#### 第 2 步：背下 8 条高频日志
- **读什么**：本文 2.12 速查表。
- **为什么读**：现场排障靠关键字，不靠猜。
- **答案要点**：rejected、UNSUPPORTED_CONFIGURATION、abandoned、timeout、ERROR_CAMERA_*、serviceDied。
- **自测问题**：`wait for output buffer return timed out` 先查谁？

#### 第 3 步：按症状走一遍故障树
- **读什么**：2.1-2.11。
- **为什么读**：形成「症状 → 层 → 命令」的条件反射。
- **答案要点**：黑屏/花屏/占用/首帧/掉帧/发热/crash/buffer/方向/音画/CTS。
- **自测问题**：绿屏和黑屏的排查路径差在哪？

#### 动手验证
```bash
adb shell dumpsys media.camera > /tmp/cam.txt
adb logcat -b all -v threadtime -s CameraService Camera3Device > /tmp/cam.log
adb shell dumpsys SurfaceFlinger --latency <Surface名>
```

---

## 6. 边界说明

**深入分析**：
- 分层排障方法、高频日志、buffer/fence、HAL crash、首帧/掉帧/热、CTS 失败。

**简要说明**：
- 具体 HAL/ISP 内部寄存器与算法不展开；只讲框架侧证据与边界。
- 不同芯片平台的日志 tag/命令可能略有差异，以现场 `dumpsys`/`logcat` 为准。

**明确不做**：
- 不提供「万能修复命令」；所有修改都要有回退。
- 不把 `dumpsys` 的某个字段当成所有机型的绝对标准。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Camera 排障"]
    SELF --> APP["App Camera2/NDK"]
    SELF --> CS["CameraService"]
    SELF --> DEV["Camera3Device"]
    SELF --> HAL["Camera HAL"]
    SELF --> SF["SurfaceFlinger"]
    SELF --> TRACE["perfetto 与 logcat"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| App | 回调/Surface/请求 | `CameraDevice`/`CameraCaptureSession` | 业务与生命周期 |
| CameraService | 连接/仲裁/权限 | `CameraService.cpp:1589` | 谁能打开相机 |
| Camera3Device | 流/请求/buffer | `Camera3Device.cpp:755/3403` | 请求下发与回包 |
| HAL | 出帧/错误 | `ICameraDeviceSession`/`ICameraDeviceCallback` | 像素与错误 |
| SurfaceFlinger | 预览合成 | `dumpsys SurfaceFlinger` | 上屏与掉帧 |
| 工具 | 证据 | `dumpsys`/`logcat`/`perfetto` | 定位 |

---

## 8. 教学专家补充

### 8.1 易错点

1. **只看 App logcat**：cameraserver/HAL 的日志才是关键。
2. **把 `ERROR_CAMERA_IN_USE` 当 HAL 错**：它是框架仲裁。
3. **黑屏就换 HAL**：先看 Surface/会话/流组合。
4. **buffer 超时就加 buffer**：先看谁没归还。
5. **CTS 失败就改测试**：先看能力声明与实现是否一致。
6. **没有时间戳**：没有时间戳的日志无法做因果分析。

### 8.2 调试入口

```bash
# 常用组合
adb shell dumpsys media.camera > /tmp/cam.txt
adb logcat -b all -v threadtime -s CameraService Camera3Device Camera2Client > /tmp/cam.log
adb shell lshal | grep -i camera
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell top -H -p $(pidof cameraserver)
```

### 8.3 版本差异

- Android 13 的 `dumpsys media.camera` 字段比老版本多（client/stream/error），老文章的命令可能不适用。
- HIDL 与 AIDL 的 HAL 日志 tag 不同；先确认 manifest 走哪条。
- 不同厂商会加自己的 camera 日志 tag，需在 `logcat -b all` 里搜。

### 8.4 面试陷阱

- **陷阱**：「黑屏就是 HAL 没出图」——也可能是 Surface 生命周期/流组合/权限。
- **陷阱**：「buffer 越多越流畅」——buffer 多会增加延迟与内存，背压仍在。
- **高分思路**：先分层，再给命令与日志关键字，最后给最小复现与回退。

### 8.5 与其他专题的衔接

- 架构见 `01_architecture`。
- 连接/仲裁见 `03_camera_service`。
- HAL 契约见 `04_camera_hal`。
- buffer 见 `07_dataflow`。
- 性能见 `08_performance`。
- 多摄见 `10_multicam_concurrency`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把故障树从「背日志关键字」变成「按层定位的反射」：先用 ZPD 找到自己最常错判的那一层，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮扛追问与反例、第 3 轮压缩成三句话并迁移到别的子系统排障。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 会用 `adb`/`logcat`/`dumpsys` 基本命令、知道 Camera 有 App 和服务两层 | 不看本文能说出「黑屏不是单一原因」 | 答不出先补 1.4 分层排障总图 |
| 最近发展区（借力可学会） | 五层五段决策图、11 个症状的「层 → 命令 → 日志关键字 → 根因 → 处理」、buffer 信用链、最小复现 | 借助 2.1-2.11 的 `CameraService.cpp:1589`、`Camera3Device.cpp:755/3403` 与 2.12 速查表，能按症状说出先查哪层 | 先看 1.4/2.12 → 合上文档口述 → 只卡壳处回看对应症状 |
| 超出当前区（暂不要求） | HAL/ISP 内部寄存器与算法、厂商私有日志 tag、不同芯片平台的字段差异 | 知道它们以现场 `dumpsys`/`logcat` 为准即可 | 读第 6 章边界说明；按项目实际复核 |

**先行组织者（读前 30 秒）**：排障像查快递丢件——先确认下单有没有成功（`open`）、面单能不能打（`configureStreams`）、仓库有没有发货（`processCaptureRequest`）、包裹有没有送到（`processCaptureResult`）、收件人有没有签收并把面单还回（buffer 归还）。每一棒断了都有固定证据，不要一上来就砸仓库（换 HAL）。

**本专题 3 个代码锚点（记住这 3 处，故障树主线就散不了）**：
1. `CameraService.cpp:1589` 的 `connect` 与 `Camera3Device.cpp:755/3403`：分别对应「连不上」和「流/请求卡住」两段。
2. `handleEvictionsLocked` 与 `ERROR_CAMERA_IN_USE` / `ERROR_MAX_CAMERAS_IN_USE`：占用类错误是框架仲裁，不是 HAL 错。
3. 症状八的 `wait for output buffer return timed out after ...ms (max_buffers ...)` 与 `isOutstandingBuffer`：buffer 信用链的断点。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 HAL、fence、BufferQueue 这些词，把「相机黑屏/打不开怎么查」讲明白。

**我的 30 秒人话版**：
> 相机黑屏或打不开，往往不是相机坏了，而是五段接力里有一棒没交好：App 申请的能不能被放行、系统服务能不能打开设备、能不能按你要的尺寸和格式配好画面、拍摄命令有没有真的被硬件执行并把画面送回来、最后画面有没有交到屏幕或你手里。每一段都有对应的日志和命令；先确定断在哪一段，再决定找谁。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 黑屏第一眼该看什么 | 2.1 节先判断 `onOpened`/`onConfigured`/Surface；日志 `configureStreams` + `UNSUPPORTED_CONFIGURATION`、`Surface has been abandoned` | 黑屏先分「没连上 / 没配上流 / 画面流没送到」三段（2.1 节） |
| 「buffer 超时」是谁的错 | 症状八：`wait for output buffer return timed out after ...ms (max_buffers ...)`、`isOutstandingBuffer`；处理是确认 `Image.close()` 与 Surface 生命周期 | buffer 是「借出 → 归还」信用链，先看谁没还，再谈加 buffer（2.8 节） |
| 「被占用」和「HAL 崩了」怎么分 | 占用是 `ERROR_CAMERA_IN_USE` / `ERROR_MAX_CAMERAS_IN_USE`（框架仲裁）；HAL 错是 `ERROR_CAMERA_DEVICE` / `serviceDied` / tombstone（2.3、2.7 节） | 错误码先分框架仲裁与 HAL 错误，前者看 `dumpsys media.camera` 客户端列表 |

**本轮过关标准**：合上文档，能用「五段接力」讲清黑屏、打不开、掉帧三类问题的排查入口，并说出「为什么系统相机交叉验证能快速分锅」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：预览黑屏，为什么不能直接换 HAL？
   - **答**：App/Camera2 → cameraserver → Camera3Device → HAL → 驱动/ISP 五层任一层都会表现成黑屏；先用 `onOpened`/`onConfigured`/`Surface` 和系统相机交叉验证，再决定往哪层查。
   - **源码证据**：`CameraService.cpp:1589` 与 `Camera3Device.cpp:755/3403` 分别对应连接段与流/请求段的 dump；2.1 节关键字 `BufferQueue has been abandoned`、`Can't transition to active`。
2. **追问**：`getBuffer` 超时，为什么不是先加 buffer？
   - **答**：超时说明 buffer 池耗尽，常见根因是消费者没及时 `release` 或 Surface 生命周期错；盲目加 buffer 只增加延迟与内存，背压仍在。
   - **源码证据**：2.8 节关键字 `wait for output buffer return timed out after ...ms (max_buffers ...)`、`isOutstandingBuffer` / `removeOutstandingBuffer`，配合 `Camera3Device.cpp:755/3403` 的 outstanding 数；Q4。
3. **追问**：`ERROR_CAMERA_IN_USE` 和 `ERROR_CAMERA_DEVICE` 怎么区分？
   - **答**：前者是同一颗相机被占用或同时打开数量超限，来自 CameraService 的仲裁（`handleEvictionsLocked`）；后者是 HAL 返回错误或 HAL 进程崩溃，后者还要看 tombstone、`serviceDied`、`lshal`。
   - **源码证据**：2.3 节日志关键字 `rejected (existing client(s) with higher priority)`、2.7 节 `serviceDied` / `HAL died` / `Camera3Device: Device error`（Q2、Q6）。
4. **追问**：首帧慢怎么量化，不用「感觉」？
   - **答**：首帧时间 = `onOpened` 时间戳到首个 `onCaptureCompleted`/首帧上屏时间；再看 `CameraService::connect` 到 `onOpened`、`configureStreams` 前后时间戳与首帧 `processCaptureResult` 的 `frame_number`。
   - **源码证据**：2.4 节「量化口径」与日志关键字 `configureStreams` 前后时间戳、`processCaptureResult` 的 `frame_number`；Q5。
5. **追问**：CTS/VTS/ITS 失败，为什么先怀疑能力声明而不是测试？
   - **答**：CTS 会按 `CameraCharacteristics` 的能力位与流组合逐项验证，虚报能力会跑不支持的组合；先让声明与 HAL 实现一致，再谈性能与画质。
   - **源码证据**：2.11 节 `REQUEST_AVAILABLE_CAPABILITIES`、`SCALER_AVAILABLE_STREAM_COMBINATIONS` 与 `cts/tests/camera`、`test/vts-testcase/hal/camera`（Q9）。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「黑屏就是 HAL 没出图」→ 错。也可能是 Surface 生命周期、流组合或权限（8.4 节、2.1 节）。
- **反例 2**：「buffer 越多越流畅」→ 错。buffer 多会增加延迟与内存，背压仍在（8.4 节）。
- **反例 3**：「`ERROR_CAMERA_IN_USE` 是 HAL 错」→ 错。它是框架仲裁，HAL 可能根本没被调用（8.1 节、Q2）。
- **反例 4**：「CTS 失败就改测试」→ 错。先查能力声明与实现是否一致（8.1 节、2.11 节）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 黑屏排查只会说「换 HAL / 重启」，说不出 `onOpened`/`onConfigured`/`abandoned` 的先后 → 回看 2.1、1.4。
2. 把 buffer 超时归因于 HAL 慢，说不出 `max_buffers`、`Image.close()` 与信用链 → 回看 2.8、Q4。
3. 说不出 `ERROR_CAMERA_IN_USE` 与 `ERROR_CAMERA_DEVICE` 的区分，或说不出 HAL crash 的证据命令 → 回看 2.3、2.7、2.12。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清排障方法论，并能把同一套「固定证据 → 判断层 → 最小复现 → 修复验证」迁移到录音、定位等其它媒体链路。

**三句话压缩版**：
1. **是什么**：Camera 故障是五层跨进程链路上的契约错位，排障按「固定证据 → 判断层 → 最小复现 → 修复验证」四步走，而不是凭感觉换 HAL。
2. **怎么走**：先看 `open` 是否成功（`CameraService.cpp:1589`）→ `configureStreams` 是否成功（`Camera3Device.cpp:755/3403`）→ `processCaptureRequest`/`processCaptureResult` 是否有回包 → buffer 是否到消费者并通过 `getBuffer`/`returnBuffer` 归还；每一步对应 `dumpsys media.camera`、`logcat -b all` 的关键字。
3. **为什么/边界**：症状与根因经常错位（`ERROR_CAMERA_DEVICE` 可能是 HAL 崩溃、绿屏可能是 stride/UV 序）；HAL/ISP 内部与平台私有字段属边界之外，以现场 `dumpsys`/`logcat` 为准。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画一条五段横线：`App Camera2/NDK` → `CameraService` → `Camera3Device` → `HAL` → `buffer/驱动`。每个节点下标第一证据（`dumpsys package`/`appops`、`dumpsys media.camera`、`Camera3Device` 日志、`lshal`/HAL 日志、`dumpsys SurfaceFlinger --latency`）。再从下往上画一条反查箭头，标「先看 buffer 有没有回，再看 HAL 有没有回结果，再看 Camera3Device 有没有发请求，再看连接，最后看权限」。

**迁移题（换场景仍用同一框架）**：
- 问题：把这里的排障方法迁移到「录音无声 / 录音断音」，五段怎么切？
- 参考思路：套用「App → 系统服务 → 中间引擎 → HAL → 驱动/消费者」，先固定 `logcat`/`dumpsys` 证据，再按「权限/连接 → 音频流配置 → 请求/回调 → buffer/时间戳」分层；与 Camera 一样，先做最小复现（换系统录音 App 交叉验证），再改一层验一层。
- **参考思路的正确性提示**：本文只实测 Camera 栈；音频侧的命令与 tag 本文未核，迁移时按同一分层方法去查对应文档与源码。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出五层五段排障决策图，并给每段配一个命令。
2. 给定一次 `getBuffer` 超时，按 2.8 节的根因表列出「先查谁、再看什么日志」的顺序。
3. 给定「录像音画不同步」，说出用 `ffprobe -show_streams -show_packets out.mp4` 看什么、按 2.10 节四点根因如何排查。

**回到原文补课路径**：
- 分层方法：回看 1.4、1.5、第 3 章决策图。
- 各症状：回看 2.1-2.11、2.12 速查表。
- 日志与命令：回看 8.2、Q1、Q10；调试手册见 `23_debugging`。
- 版本差异：回看 8.3、`22_version_diff`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
