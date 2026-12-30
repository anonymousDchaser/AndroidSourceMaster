# ImageReader 与 Buffer 链路 · 源码陪读

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`camera/07_dataflow/数据流与Buffer管理.md`](../../07_dataflow/数据流与Buffer管理.md)
> **前置知识**：知道 `BufferQueue` 的生产者/消费者模型；理解 `Surface` 是 BufferQueue 的生产端；读过「Camera3Device 请求下发陪读」。
> **预计时长**：2.5 小时（Stage 1 约 25 分钟，Stage 2-3 各 35 分钟，Stage 4-5 各 30 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测。

**关键行号速查表**：

| 环节 | 位置 | 核实行号 |
|---|---|---|
| ImageReader 创建 | `frameworks/base/media/java/android/media/ImageReader.java` | 137 / 248 / 267 |
| native 初始化 | 同上 | 296 |
| 拿 Surface | 同上 | 470 |
| 取最新帧 | 同上 | 506 |
| 按序取帧 | 同上 | 618 |
| 图像回调 | 同上 | 683 |
| Image.close | 同上 | 1146 |
| nativeClose | 同上 | 780 / 1408 |
| HAL 取 buffer | `Camera3Stream.cpp` | 650 |
| 输出流取 buffer | `Camera3OutputStream.cpp` | 259 |
| 送消费者 | 同上 | 341 |
| HAL 还 buffer | `Camera3Stream.cpp` | 740 |
| 输出流还 buffer | `Camera3OutputStream.cpp` | 347 / 439 |
| BufferQueue 请求槽 | `frameworks/native/libs/gui/BufferQueueProducer.cpp` | 94 |
| BufferQueue 出队 | 同上 | 454 |
| BufferQueue 入队 | 同上 | 882 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant App as App进程
    participant IR as ImageReader
    participant BQ as BufferQueue
    participant OS as Camera3OutputStream
    participant CS as Camera3Stream
    participant RT as RequestThread
    participant HAL as CameraHAL
    App->>IR: newInstance 行137 或 248 或 267
    IR->>IR: nativeInit 行296 创建 BufferQueue 与 Surface
    IR-->>App: getSurface 行470 返回生产端 Surface
    App->>App: setOnImageAvailableListener 行683 注册回调
    RT->>CS: 请求下发后 getBuffer 行650
    CS->>OS: getBufferLocked 行259
    OS->>BQ: requestBuffer 行94 与 dequeueBuffer 行454
    BQ-->>OS: 返回空闲槽与 acquire_fence
    OS-->>RT: 返回 camera_stream_buffer_t
    RT->>HAL: 下发请求
    HAL->>OS: 写帧完成并回填 release_fence
    OS->>BQ: queueBufferToConsumer 行341 入队 行882
    BQ-->>App: onImageAvailable 触发
    App->>IR: acquireLatestImage 行506 或 acquireNextImage 行618
    App->>IR: Image.close 行1146 归还 buffer
    IR->>BQ: 槽位重新可用
    HAL->>CS: returnBuffer 行740
    CS->>OS: returnBufferLocked 行347 与 returnBufferCheckedLocked 行439
    Note over App,HAL: 槽位耗尽即形成背压 生产者 dequeueBuffer 阻塞或丢帧
```

**看图要点**：全景从 `ImageReader` 创建与 `getSurface` 行 470 开始，串起 Camera 服务向 `BufferQueue` 取槽、HAL 写帧、`queueBufferToConsumer` 推送、App 取帧与 `Image.close` 回收，以及 HAL `returnBuffer` 的回收路径；`maxImages` 是 App 侧持有上限，fence 分别约束生产者与消费者。

---

## Stage 1：ImageReader 是什么

**打开**：`frameworks/base/media/java/android/media/ImageReader.java` 行 **137 / 248 / 267 / 296**（`newInstance` 与 `nativeInit`）、行 **470**（`getSurface`）。

**先看什么（带着问题）**：`ImageReader` 是生产者还是消费者？`maxImages` 限制的是哪一侧？`getSurface` 返回的 `Surface` 给谁用？

**答案要点（读完核对）**：

1. `ImageReader.newInstance`（行 137/248/267）创建的是**消费者**：Camera 把帧写进它持有的 `Surface`，App 从 `ImageReader` 取 `Image`。
2. 构造时行 296 调 `nativeInit(...)`，底层创建 `BufferQueue` 与 `Surface`；`maxImages` 是 App 侧同时持有的 `Image` 上限。
3. `getSurface`（行 470）返回生产端 `Surface`，传给 `CameraDevice.createCaptureSession` 作为输出。
4. `acquireLatestImage`（行 506）取最新帧并丢弃更旧的；`acquireNextImage`（行 618）按序取。
5. `setOnImageAvailableListener`（行 683）注册回调；回调触发只代表有帧可取，不代表已经取走。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App进程
    participant IR as ImageReader
    participant BQ as BufferQueue
    participant Sess as CameraCaptureSession
    App->>IR: newInstance 行137 248 267
    IR->>BQ: nativeInit 行296 创建 BufferQueue
    IR-->>Sess: getSurface 行470 传出生产端 Surface
    Note over IR,App: ImageReader 是消费者 maxImages 限制 App 持有 Image 上限
    App->>IR: setOnImageAvailableListener 行683
    BQ-->>IR: 有帧可取
    IR-->>App: 回调只表示有帧可取 不代表已取走
    App->>IR: acquireLatestImage 行506 丢弃旧帧
    App->>IR: acquireNextImage 行618 按序取帧
```

**看图要点**：`ImageReader` 是消费者，`nativeInit` 行 296 创建底层 `BufferQueue` 与 `Surface`，`getSurface` 行 470 返回的生产端交给 `CameraCaptureSession`，回调只代表有帧可取。

**自测问题**：
- `maxImages` 设为 1 与 4 的行为差异是什么？
- 为什么 `ImageReader` 的 `Surface` 不能同时给两个 `CameraCaptureSession` 用？

---

## Stage 2：App 取帧与释放

**打开**：`ImageReader.java` 行 **506 / 618 / 683**（取帧与监听）、行 **1146-1150**（`SurfaceImage.close`）。

**先看什么（带着问题）**：`acquireLatestImage` 内部如何决定丢哪一帧？`Image.close` 做了什么？不 close 会怎样？

**答案要点（读完核对）**：

1. `acquireLatestImage` 会先 `acquireNextImage`，若还有更旧的帧则继续取并关闭旧帧，只保留最新。
2. `Image` 的实现是 `SurfaceImage`；`close`（行 1146）把 buffer 还给 `BufferQueue`，并释放底层 `MediaImage`。
3. 如果 App 持有 `Image` 不 close，`BufferQueue` 可用槽位减少；达到 `maxImages` 后，Camera 侧 `dequeueBuffer` 会阻塞或丢帧。
4. `Image.getPlanes()` 返回的 `ByteBuffer` 只在 `close` 前有效；close 后访问是未定义行为。
5. `ImageReader.close`（行 761）会关闭底层 reader，之后 `getSurface` 返回的 `Surface` 不能再用于新会话。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App进程
    participant IR as ImageReader
    participant BQ as BufferQueue
    participant Img as SurfaceImage
    App->>IR: acquireLatestImage 行506
    IR->>IR: 先 acquireNextImage 并关闭更旧的帧
    IR-->>App: 返回最新 Image
    App->>Img: Image.getPlanes 读取数据
    App->>Img: Image.close 行1146
    Img->>BQ: 归还 buffer 并释放 MediaImage
    BQ-->>IR: 空出可用槽位
    alt App 持有 Image 不 close
        IR-->>App: 可用槽位减少 达到 maxImages 后 dequeueBuffer 阻塞或丢帧
    end
    App->>IR: ImageReader.close 行761 关闭 reader
    Note over IR,BQ: close 后 getSurface 的 Surface 不能再用于新会话
```

**看图要点**：`acquireLatestImage` 会关闭更旧的帧只保留最新，`Image.close` 行 1146 才把 buffer 归还 `BufferQueue`，不 close 会耗尽 `maxImages`；`ImageReader.close` 行 761 后 Surface 不可复用。

**自测问题**：
- 为什么「取帧回调里做耗时处理」会导致预览卡顿？
- `acquireLatestImage` 与 `Image.close` 的配对关系是什么？

---

## Stage 3：Camera 侧如何拿到 Buffer

**打开**：`frameworks/av/services/camera/libcameraservice/device3/Camera3Stream.cpp` 行 **650**（`getBuffer`）、行 **740**（`returnBuffer`）；`.../Camera3OutputStream.cpp` 行 **259**（`getBufferLocked`）、行 **341**（`queueBufferToConsumer`）、行 **347 / 439**（`returnBufferLocked` 与校验）。

**先看什么（带着问题）**：`Camera3Stream::getBuffer` 的 `camera_stream_buffer_t` 里 `buffer` 指向什么？输出流为什么要 `dequeueBuffer`？`acquire_fence` 与 `release_fence` 谁等谁？

**答案要点（读完核对）**：

1. `Camera3Stream::getBuffer`（行 650）加锁后调 `getBufferLocked`；输出流实现是 `Camera3OutputStream::getBufferLocked`（行 259）。
2. 输出流通过 `ANativeWindow::dequeueBuffer` 从 `BufferQueue` 取一个空闲槽，包成 `native_handle_t*` 填进 `camera_stream_buffer_t.buffer`。
3. `acquire_fence` 表示「HAL 可以开始写」；HAL 写完后设置 `release_fence`，表示「消费者可以读」。
4. `queueBufferToConsumer`（行 341）把 buffer 推回 `BufferQueue`；App 侧 `ImageReader` 的 `onImageAvailable` 此时才可能触发。
5. HAL 归还 buffer 走 `Camera3Stream::returnBuffer`（行 740）→ `Camera3OutputStream::returnBufferLocked`（行 347）→ `returnBufferCheckedLocked`（行 439），其中会校验 fence 与 buffer 状态。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant HAL as CameraHAL
    participant CS as Camera3Stream
    participant OS as Camera3OutputStream
    participant BQ as BufferQueue
    HAL->>CS: getBuffer 行650
    CS->>OS: getBufferLocked 行259
    OS->>BQ: ANativeWindow 的 dequeueBuffer 取空闲槽
    BQ-->>OS: 返回槽位
    OS-->>HAL: 填好 camera_stream_buffer_t.buffer 与 acquire_fence
    HAL->>OS: 写完设置 release_fence
    OS->>BQ: queueBufferToConsumer 行341 推回 BufferQueue
    BQ-->>OS: App 侧 ImageReader 的 onImageAvailable 此时才可能触发
    HAL->>CS: returnBuffer 行740
    CS->>OS: returnBufferLocked 行347 与 returnBufferCheckedLocked 行439
    OS->>OS: 校验 fence 与 buffer 状态
    Note over CS,BQ: acquire_fence 给 HAL 可写 release_fence 给消费者可读
```

**看图要点**：Camera 侧 `Camera3Stream.getBuffer` 行 650 经 `Camera3OutputStream.getBufferLocked` 行 259 从 `BufferQueue` 取槽并填 `acquire_fence`，`queueBufferToConsumer` 行 341 推给消费者，HAL 归还走 `returnBuffer` 行 740 到 `returnBufferCheckedLocked` 行 439 校验。

**自测问题**：
- 如果 HAL 不设置 `release_fence`，消费者会看到什么？
- `dequeueBuffer` 返回 `TIMED_OUT` 说明什么？

---

## Stage 4：BufferQueue 的入队/出队

**打开**：`frameworks/native/libs/gui/BufferQueueProducer.cpp` 行 **94**（`requestBuffer`）、行 **454**（`dequeueBuffer`）、行 **882**（`queueBuffer`）。

**先看什么（带着问题）**：`requestBuffer` 与 `dequeueBuffer` 的区别是什么？`queueBuffer` 的 `fence` 参数是什么？`BufferQueue` 的槽位数量由谁决定？

**答案要点（读完核对）**：

1. `requestBuffer`（行 94）在拿到 slot 后取 `GraphicBuffer` 句柄；`dequeueBuffer`（行 454）才是真正申请一个可写槽位。
2. `queueBuffer`（行 882）把填好的 buffer 入队，并携带 `Fence`；消费者 `acquireBuffer` 时等待这个 fence。
3. 槽位数量受 `mMaxBufferCount`、`maxDequeuedBufferCount` 与 `maxImages` 共同约束；调大不是无代价。
4. 生产者与消费者的速度差会通过槽位耗尽形成背压：生产者 `dequeueBuffer` 阻塞，或消费者丢帧。
5. Camera 输出流是生产者，`ImageReader` 是消费者；`Surface` 是两者之间的句柄。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant OS as Camera3OutputStream
    participant BQ as BufferQueue
    participant IR as ImageReader
    OS->>BQ: requestBuffer 行94 取 GraphicBuffer 句柄
    OS->>BQ: dequeueBuffer 行454 申请可写槽位
    BQ-->>OS: 返回槽位 若槽位耗尽则阻塞
    OS->>BQ: queueBuffer 行882 入队并携带 Fence
    BQ->>IR: acquireBuffer 时等待该 Fence
    IR-->>BQ: 消费者取走后槽位释放
    alt 生产者快于消费者
        BQ-->>OS: dequeueBuffer 阻塞或消费者丢帧形成背压
    end
    Note over OS,IR: 槽位数受 mMaxBufferCount maxDequeuedBufferCount maxImages 共同约束
```

**看图要点**：`requestBuffer` 行 94 取句柄而 `dequeueBuffer` 行 454 才是申请可写槽位，`queueBuffer` 行 882 携带 Fence 入队由消费者 `acquireBuffer` 等待，槽位耗尽即形成背压。

**自测问题**：
- 三缓冲一定比双缓冲好吗？在相机预览场景呢？
- 为什么「申请 buffer」和「出队 buffer」要分两步？

---

## Stage 5：零拷贝与格式选择

**打开**：`ImageReader.java` 行 **137 / 248 / 267**（`newInstance` 的 format/usage 参数）；`Camera3OutputStream.cpp` 行 **259**（`getBufferLocked`）。

**先看什么（带着问题）**：`PRIVATE` 格式为什么不经过 CPU？`YUV_420_888` 的 plane 布局是什么？`JPEG` 为什么通常单独一路？

**答案要点（读完核对）**：

1. `PRIVATE` 格式的 buffer 由 GPU/显示/编码器直接消费，App 不能直接读像素；适合预览、录像、Surface 输入编码。
2. `YUV_420_888` 给 App CPU 读，`Image.getPlanes()` 返回 Y/U/V 三个 plane；U/V 可能是交错存储。
3. `JPEG` 是压缩后的完整帧，通常用单独的 `ImageReader` 或 `MediaRecorder` 输出，不参与预览流。
4. 零拷贝的前提是「生产者与消费者使用同一 `GraphicBuffer` 与兼容的 usage」；一旦 CPU 读像素，就必然有一次映射/拷贝。
5. 选格式的顺序：先看消费者是谁（显示/编码/算法），再决定 PRIVATE / YUV / JPEG。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App进程
    participant IR as ImageReader
    participant Gfx as GPU或显示或编码器
    participant CPU as CPU算法
    participant File as 拍照输出
    App->>IR: newInstance 指定 format 与 usage 行137 248 267
    alt PRIVATE 格式
        IR->>Gfx: 同一 GraphicBuffer 零拷贝消费
        Gfx-->>App: 不经过 CPU 不能直接读像素
    else YUV_420_888 格式
        IR->>CPU: getPlanes 返回 Y U V 三个 plane
        CPU-->>App: CPU 读像素 存在映射或拷贝
    else JPEG 格式
        IR->>File: 单独的 ImageReader 或 MediaRecorder 输出
    end
    Note over App,IR: 零拷贝前提是生产者与消费者共用 GraphicBuffer 且 usage 兼容
```

**看图要点**：格式选择取决于消费者：`PRIVATE` 给 GPU 或显示或编码器零拷贝消费，`YUV_420_888` 给 CPU 读三个 plane，`JPEG` 走单独拍照输出。

**自测问题**：
- 为什么录像用 `PRIVATE` 比 `YUV_420_888` 省 CPU？
- 同一个 `ImageReader` 能同时输出 PRIVATE 与 JPEG 吗？

### 缓冲数量对比

| 槽位数 | 优点 | 缺点 | 适用 |
|---|---|---|---|
| 1 | 内存最省、延迟最低 | 生产者/消费者完全串行，易丢帧 | 低延迟倒车预览 |
| 2 | 延迟与吞吐平衡 | 处理稍慢就卡 | 普通预览、录像 |
| 3 | 抗抖动 | 延迟增加一帧以上、内存上升 | 高帧率/复杂后处理 |
| 4+ | 抗长时间抖动 | 延迟明显、内存大 | 调试/特殊场景 |

**结论**：`maxImages`/`maxBuffers` 不是越大越好；先测端到端延迟，再决定是否加槽。

### 格式与消费者对照

| 格式 | 消费者 | App 能否读像素 | 典型用途 |
|---|---|---|---|
| `PRIVATE` | GPU/显示/编码器 | 否 | 预览、录像、Surface 编码 |
| `YUV_420_888` | CPU/算法 | 是 | 图像分析、人脸、车牌 |
| `JPEG` | 文件/上传 | 是（压缩） | 拍照 |
| `RAW_SENSOR` | CPU/算法 | 是（Bayer） | 专业拍照/调试 |

**卡点清单**：

- `ImageReader` 是消费者，不是生产者；`getSurface` 返回的 `Surface` 才是生产端。
- `Image.close()` 是 buffer 回收点，漏掉会导致 `maxImages` 耗尽。
- `Camera3Stream::getBuffer` 与 `BufferQueueProducer::dequeueBuffer` 是两层：前者是 Camera 服务抽象，后者是 BufferQueue 实现。
- `acquire_fence`/`release_fence` 的方向容易记反：acquire 是「生产者可写」，release 是「消费者可读」。

**通关标准**：

- 能画出「HAL → Camera3Stream.getBuffer → BufferQueue.dequeueBuffer → queueBufferToConsumer → ImageReader.onImageAvailable → Image.close」全链。
- 能解释 fence 的方向与 buffer 回收条件。
- 能根据消费者选择 PRIVATE / YUV / JPEG。

**回到专题**：看 [`camera/07_dataflow/数据流与Buffer管理.md`](../../07_dataflow/数据流与Buffer管理.md) 的「2. 核心代码剖析」与「2.4 零拷贝条件」；性能优化转到 [`camera/08_performance/Camera框架CPU占用优化.md`](../../08_performance/Camera框架CPU占用优化.md)。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
