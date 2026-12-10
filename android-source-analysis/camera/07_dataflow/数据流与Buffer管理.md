# Camera 数据流与 Buffer 管理（功能 07）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`frameworks/av/services/camera/libcameraservice/device3/Camera3Stream.cpp`、`Camera3OutputStream.cpp`、`Camera3OutputUtils.cpp`、`Camera3BufferManager.cpp`；接口 `hardware/interfaces/camera/device/3.2/types.hal`；图形侧 `frameworks/native/libs/gui/BufferQueueProducer.cpp`、`BufferQueueConsumer.cpp`、`BufferQueueCore.cpp`；App 侧 `frameworks/base/media/java/android/media/ImageReader.java`。
> 一句话摘要：Camera 的帧不是「一个指针传来传去」，而是一条 **HAL 填 gralloc buffer → CameraService 用 StreamBuffer 记账 → Camera3OutputStream 投进 BufferQueue → App 的 Surface/ImageReader 取走并归还** 的零拷贝流水线；贯穿全程的是 `bufferId + native_handle + acquire/release fence` 三件套。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Camera 数据流解决的是「**一帧图像怎么从 HAL 走到 App，而且尽量不拷贝**」。链路上有三类角色：

- **生产者**：Camera HAL。它不直接认识 `Surface`、`ImageReader`，只认识 `StreamBuffer`（`hardware/interfaces/camera/device/3.2/types.hal:428`）。
- **中转者**：`cameraserver` 里的 `Camera3Device` / `Camera3Stream` / `Camera3OutputStream`。它把 HAL 的 buffer 记账、换手、投递到图形队列。
- **消费者**：App 侧的 `Surface`（预览/编码）或 `ImageReader`（YUV/JPEG 取帧）。二者本质都是 `BufferQueue` 的消费者端。

`StreamBuffer` 是 HAL 与框架之间的「buffer 身份证」，核心字段只有四个：`streamId`、`bufferId`、`buffer`（native handle）、`acquire_fence` / `release_fence`（`types.hal:434-465`）。框架从不把 `ANativeWindowBuffer` 直接塞给 HAL，而是把 gralloc handle 包进 `StreamBuffer`。

### 1.2 为什么（Why）——6 个设计要点

1. **bufferId 复用，避免每帧传 handle**：`types.hal:448` 的 `bufferId` 是 buffer 在流内的唯一编号；`:453-458` 明确「第一次给 HAL 时同时给 handle，之后只给 bufferId，handle 置空，HAL 自己维护 bufferId→handle 映射」。跨进程传 handle 代价高，编号便宜。
2. **双向 fence，CPU 不轮询**：HAL 写完后在 `StreamBuffer` 里回 `release_fence`（对消费者是「可读」），框架归还 buffer 时给 `acquire_fence`（对 HAL 是「可写」）。`Camera3Stream::getBuffer` 的等待超时日志在 `Camera3Stream.cpp:682-684` 可见 `wait for output buffer return timed out`，说明这条链路是异步等待而非忙等。
3. **buffer 池 + 背压**：`Camera3Stream::getBuffer`（`Camera3Stream.cpp:650`）从池里借 buffer，`returnBuffer`（`:740`）归还；`isOutstandingBuffer`（`:710`）防止重复归还。池空时请求线程会被挡住，形成天然背压，避免 HAL 无限吃内存。
4. **HAL buffer manager 可选**：`Camera3Device.h:479` 的 `mUseHalBufManager` 与 `:1100` 的 `mBufferManager` 表明框架支持「HAL 自己管 buffer」的模式；`Camera3BufferManager::getBufferForStream`（`Camera3BufferManager.cpp:245`）负责按流分配。是否启用由 HAL 能力与设备配置决定（`:1241` 默认 `false`）。
5. **输出统一走 BufferQueue**：`Camera3OutputStream::queueBufferToConsumer`（`Camera3OutputStream.cpp:341-345`）只做一件事——`consumer->queueBuffer(...)`。预览、录像、ImageReader 全部复用同一套图形队列，CameraService 不需要为每种消费者写一套投递逻辑。
6. **结果元数据与 buffer 解耦**：HAL 可以多次 `processCaptureResult` 分批回元数据与 buffer（`Camera3OutputUtils.cpp:467`），框架用 `inflightMap` 按 `frameNumber` 聚合（`:500-517`），最后在 `returnOutputBuffers`（`:685`）统一归还。这样 partial result、延迟 buffer 都能处理。

### 1.3 怎么做（How）

一句话：**App 建好 Surface/ImageReader → `createCaptureSession` 把输出 Surface 交给 CameraService → `Camera3Device` 为每条流建 `Camera3Stream` → 请求线程 `getBuffer` 借出 buffer 填进 `StreamBuffer` 发给 HAL → HAL 填完回 `processCaptureResult` → `returnOutputBuffers` 调 `Camera3OutputStream::returnBufferLocked` → `queueBufferToConsumer` 把 buffer 投进 BufferQueue → App `acquire` 消费、`release` 归还 → buffer 回到流池**。详见第 2、3 章。

### 1.4 全链路总图（先看图，再读码）

```mermaid
graph LR
    APP["App Surface 或 ImageReader"]
    BQ["BufferQueue 生产者与消费者"]
    OUT["Camera3OutputStream"]
    STR["Camera3Stream buffer 池"]
    DEV["Camera3Device 请求线程"]
    HAL["Camera HAL"]
    GR["Gralloc 图形内存"]
    APP -->|createCaptureSession| DEV
    DEV -->|getBuffer 借出| STR
    STR -->|StreamBuffer 含 handle 与 fence| HAL
    HAL -->|填 gralloc buffer| GR
    HAL -->|processCaptureResult| DEV
    DEV -->|returnOutputBuffers| OUT
    OUT -->|queueBufferToConsumer| BQ
    BQ -->|acquireBuffer 含 fence| APP
    APP -->|releaseBuffer| BQ
    BQ -->|returnBuffer| STR
```

**评述**：图中只有一份像素内存，由 Gralloc 分配；HAL 写、App 读，中间没有 `memcpy`。CameraService 转手的是「所有权 + fence」，不是数据。真正可能产生拷贝的只有两种情况：格式不支持导致 HAL 内部转格式，或 App 主动把 YUV 转成 RGB/bitmap。

### 1.5 概念校正（本基线实测）

| 常见说法 | 本基线实测对象 | 位置 |
|---|---|---|
| CameraService 直接给 HAL 传 Surface | HAL 只收 `StreamBuffer`，Surface 在框架侧被包装成 `ANativeWindow` 消费者 | `types.hal:428`、`Camera3OutputStream.cpp:341` |
| buffer 归还靠 GC | 必须显式 `returnBuffer`，否则流池耗尽、请求超时 | `Camera3Stream.cpp:740`、`:682` |
| acquire fence 是「读锁」 | 对 HAL 而言 acquire fence 表示「buffer 可写」；release fence 表示「HAL 写完，消费者可读」 | `types.hal:465` 之后字段定义 |
| ImageReader 拿到的是拷贝 | 默认拿到的是 gralloc buffer 的映射，`acquireLatestImage` 不复制像素 | `ImageReader.java:506` |

### 1.6 生产者、管理者、消费者：把「谁拥有 buffer」讲透

初学者最常见的误解是「Camera2 把图像推给 View」。这句话把三个角色混成了一个：

- **生产者（Producer）**：真正往像素内存里写数据的是 **Camera HAL/ISP**，不是 Camera2，也不是 App。HAL 收到 `camera3_stream_buffer` 后，等 `acquire_fence` 就绪，把 YUV/RAW/JPEG 写进 gralloc buffer，再设置 `release_fence` 表示「写完了」。
- **管理者（Manager）**：`CameraService` 里的 `Camera3Device` / `Camera3Stream` / `Camera3OutputStream`，以及 `BufferQueueCore`。它**不碰像素**，只管理三样东西：buffer handle、fence、槽位状态（free/dequeued/queued/acquired）。它决定「谁在什么时候可以拿到哪块 buffer」。
- **消费者（Consumer）**：buffer 最终交给某个 `Surface` 背后的 BufferQueue 消费者。预览的消费者是 **SurfaceFlinger**（`BufferLayerConsumer` 侧），`ImageReader` 的消费者是 **App 进程**，录像的消费者是 **MediaCodec 编码器**。

| 输出类型 | 生产者 | 管理者 | 消费者 | 消费者拿到什么 |
|---|---|---|---|---|
| `SurfaceView`/`TextureView` 预览 | Camera HAL/ISP | CameraService + BufferQueueCore | SurfaceFlinger | 一块可合成的 gralloc buffer，不是 Bitmap |
| `ImageReader`（JPEG/YUV） | Camera HAL/ISP | CameraService + BufferQueueCore | App 进程 | `Image`，内部是 buffer 映射 |
| `MediaCodec` 输入 Surface | Camera HAL/ISP | CameraService + BufferQueueCore | 编码器 | 编码器直接读的 gralloc buffer |

**一帧 buffer 的完整生命周期**（括号内为本文实测行号）：

1. **借出**：请求线程要发请求时，`Camera3Stream::getBuffer`（`Camera3Stream.cpp:650`）→ `Camera3OutputStream::getBufferLocked`（`Camera3OutputStream.cpp:259`）→ `consumer->dequeueBuffer`，从 BufferQueue 的空闲槽位取一块 buffer，把 handle 和 `acquire_fence` 填进 `StreamBuffer` 交给 HAL。
2. **生产**：HAL 等 `acquire_fence`，写像素，设置 `release_fence`。
3. **归还**：HAL 调 `processCaptureResult`（`ICameraDeviceCallback.hal:36`），CameraService 在 `Camera3OutputUtils::processCaptureResult`（`Camera3OutputUtils.cpp:467`）聚合元数据，再由 `returnOutputBuffers`（`:685`）逐块调用 `Camera3Stream::returnBuffer`（`Camera3Stream.cpp:740`）。
4. **入队**：`Camera3OutputStream::returnBufferLocked`（`Camera3OutputStream.cpp:347`）→ `returnBufferCheckedLocked`（`:439`）：
   - 正常帧：设置时间戳（`:531`）→ `queueBufferToConsumer`（`:543`）→ `ANativeWindow::queueBuffer`（`:341`），buffer 进入消费者的 BufferQueue；
   - 错误/丢帧/时间戳为 0：`cancelBuffer`（`:482`），buffer 直接回池，不交给消费者。
5. **消费**：消费者等 `release_fence`，读像素。预览由 SurfaceFlinger 在 VSync 时 latch 并合成；`ImageReader` 由 App 调 `acquireLatestImage`（`ImageReader.java:506`）取 `Image`；编码器直接消费。
6. **释放**：消费者 `releaseBuffer`（`BufferQueueConsumer.cpp:442`）→ BufferQueue 槽位回到 FREE → 生产者的下一次 `dequeueBuffer`（`BufferQueueProducer.cpp:454`）才能再次拿到它。

```mermaid
stateDiagram-v2
    [*] --> FREE: BufferQueue 空闲槽
    FREE --> DEQUEUED: getBuffer 与 dequeueBuffer
    DEQUEUED --> PRODUCING: HAL 等 acquire_fence 写像素
    PRODUCING --> QUEUED: processCaptureResult 与 returnBuffer
    QUEUED --> ACQUIRED: 消费者等 release_fence 读取
    ACQUIRED --> FREE: releaseBuffer
    PRODUCING --> FREE: 错误或丢帧 cancelBuffer
```

**三个关键结论**：

1. **CameraService 不拷贝像素**。它传的是 handle 与 fence；真正的数据一直在 gralloc 内存里。所谓「HAL 把 buffer 归还给 Camera3OutputStream」，归还的是**所有权**，不是数据副本。
2. **预览的 View 不是消费者**。`SurfaceView` 只是持有 `Surface`（生产者侧句柄）；像素由 SurfaceFlinger 消费并合成，View 本身不接收 Bitmap。`TextureView` 之所以能「拿到内容」，是因为它内部又做了一层纹理合成，仍然不是 Camera2 直接推图。
3. **buffer 数量是背压的来源**。BufferQueue 的槽位有限（`BufferQueueCore.cpp:120` 的 `NUM_BUFFER_SLOTS`），消费者不 `release`，生产者就 `dequeue` 不到新 buffer，最终 `getBuffer` 超时、请求被丢。调 `maxImages`/缓冲数量，本质上是在调这条背压链。

**fence 方向再强调一次**：

- `acquire_fence`：HAL 侧的「可写」信号，HAL 必须等它；
- `release_fence`：HAL 写完给出的「可读」信号，消费者必须等它；
- 两者都通过 `native_handle`/`StreamBuffer` 传递，跨进程共享 fd，不做像素拷贝。

---

## 2. 核心代码剖析

### 2.1 知识点一：StreamBuffer 是 HAL 侧的 buffer 身份证

```cpp
// hardware/interfaces/camera/device/3.2/types.hal 行 428-465 已实测
struct StreamBuffer {
    int32_t streamId;          // 行 434：属于哪条流
    uint64_t bufferId;         // 行 448：流内唯一编号
    handle buffer;             // 行 465：gralloc handle，首次必须给，之后可空
    // 行 465 之后还有 status、acquire_fence、release_fence 等字段
};
```

**这段在做什么**：这是 HIDL 的跨进程结构体。`buffer` 是 `native_handle_t`，里面装着 gralloc 的 fd/stride/format；`bufferId` 是框架给这块内存起的「工号」。

**为什么这么做**：`types.hal:453-458` 的注释把规则写死了——第一次把 buffer 介绍给 HAL 时，`bufferId` 和 `handle` 都填；以后只填 `bufferId`，`handle` 必须为空，HAL 用自己缓存的映射查。这样每帧少传一个可变长 handle，Binder 开销稳定。

**前后接谁**：上游是 `Camera3Stream::getBuffer`（借出 buffer 并填 `StreamBuffer`），下游是 HAL 的 `processCaptureRequest`。

| 字段 | 方向 | 含义 | 谁填 |
|---|---|---|---|
| `streamId` | 双向 | 输出流编号 | 框架 |
| `bufferId` | 双向 | 流内 buffer 编号 | 框架 |
| `buffer` | 请求方向 | gralloc handle，首次非空 | 框架 |
| `acquire_fence` | 请求方向 | HAL 可写的同步 fence | 框架 |
| `release_fence` | 结果方向 | 消费者可读的同步 fence | HAL |
| `status` | 结果方向 | OK / ERROR | HAL |

### 2.2 知识点二：Camera3Stream::getBuffer 从池里借 buffer

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3Stream.cpp 行 650-707 已实测（节选）
status_t Camera3Stream::getBuffer(camera_stream_buffer *buffer,
        const std::vector<size_t>& surface_ids) {
    // ...
    nsecs_t waitStart = systemTime(SYSTEM_TIME_MONOTONIC);
    // 行 682：等不到 buffer 会打超时日志，说明这里是阻塞等待而非忙等
    ALOGE("%s: wait for output buffer return timed out after %lldms (max_buffers %d)",
            __FUNCTION__, waitBufferTimeout / 1000000LL, camera_stream::max_buffers);
    // ...
    res = getBufferLocked(buffer, surface_ids);   // 行 698：真正从池里取
    if (res == OK) {
        fireBufferListenersLocked(*buffer, /*acquired*/true, /*output*/true); // 行 700
        if (buffer->buffer) {
            Mutex::Autolock l(mOutstandingBuffersLock);
            mOutstandingBuffers.push_back(*buffer->buffer);  // 行 703：登记未归还
        }
    }
    return res;
}
```

**这段在做什么**：请求线程要发请求前，先向流借一块可写的 buffer。借到后把 buffer 记进 `mOutstandingBuffers`，防止同一块 buffer 被重复借出。

**为什么这么做**：HAL 是异步的，一块 buffer 从「借出」到「HAL 回结果」之间可能跨很多帧。没有未归还登记，池子里会出现「同一块 buffer 两个使用者」的撕裂。`isOutstandingBuffer`（`:710`）与 `removeOutstandingBuffer`（`:725`）就是配套的检查与注销。

**图**：

```mermaid
stateDiagram-v2
    [*] --> Free: 初始化入池
    Free --> Outstanding: getBuffer 借出
    Outstanding --> Returning: HAL processCaptureResult
    Returning --> Free: returnBuffer 归还
    Outstanding --> Error: 超时或错误
    Error --> Free: 取消并归还
```

**易错点**：`getBuffer` 的超时不是「等 HAL」，而是「等消费者把上一帧还回来」。所以 App 侧 `ImageReader` 不及时 `close()`，会反过来卡住请求线程。

### 2.3 知识点三：queueBufferToConsumer 把 buffer 投进 BufferQueue

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3OutputStream.cpp 行 341-345 已实测
status_t Camera3OutputStream::queueBufferToConsumer(sp<ANativeWindow>& consumer,
            ANativeWindowBuffer* buffer, int anwReleaseFence,
            const std::vector<size_t>&) {
    return consumer->queueBuffer(consumer.get(), buffer, anwReleaseFence); // 行 344
}
```

**这段在做什么**：把 HAL 填好的 `ANativeWindowBuffer` 连同 release fence 交给消费者队列。消费者可能是 SurfaceFlinger（预览）、MediaCodec（录像）、ImageReader（取帧）。

**为什么只有一行**：BufferQueue 已经封装了跨进程投递、槽位管理、fence 传递；CameraService 不该重复实现。`ANativeWindowBuffer` 与 `StreamBuffer.buffer` 指向同一块 gralloc 内存，这里是「所有权移交」而不是拷贝。

**上下游**：上游 `returnBufferLocked`（`:347`）在结果回来后调用它；下游是 `BufferQueueProducer::queueBuffer`（`frameworks/native/libs/gui/BufferQueueProducer.cpp:882`）。

```mermaid
sequenceDiagram
    participant HAL as Camera HAL
    participant CS as CameraService
    participant OUT as Camera3OutputStream
    participant BQ as BufferQueue
    participant APP as App 消费者
    HAL->>CS: processCaptureResult 带 release fence
    CS->>OUT: returnOutputBuffers
    OUT->>BQ: queueBufferToConsumer
    BQ->>APP: acquireBuffer 带 acquire fence
    APP->>BQ: releaseBuffer
    BQ->>CS: 归还槽位
```

### 2.4 知识点四：processCaptureResult 聚合与 returnOutputBuffers 归还

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3OutputUtils.cpp 行 467-517 已实测（节选）
void processCaptureResult(CaptureOutputStates& states, const camera_capture_result *result) {
    uint32_t frameNumber = result->frame_number;                    // 行 472
    if (result->result == NULL && result->num_output_buffers == 0) { // 行 473
        SET_ERR("No result data provided by HAL for frame %d", frameNumber);
        return;
    }
    nsecs_t shutterTimestamp = 0;
    {
        std::lock_guard<std::mutex> l(states.inflightLock);          // 行 501
        ssize_t idx = states.inflightMap.indexOfKey(frameNumber);    // 行 502
        if (idx == NAME_NOT_FOUND) {
            SET_ERR("Unknown frame number for capture result: %d", frameNumber);
            return;
        }
        InFlightRequest &request = states.inflightMap.editValueAt(idx); // 行 508
        // ...
    }
}
```

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3OutputUtils.cpp 行 685-742 已实测（节选）
void returnOutputBuffers(/* ... */) {
    for (size_t i = 0; i < numBuffers; i++) {
        Camera3StreamInterface *stream = Camera3Stream::cast(outputBuffers[i].stream); // 行 697
        // ...
        if (outputBuffers[i].buffer == nullptr) { /* HAL buffer manager 场景允许空 */ }
        // 行 734 / 738：按是否有 surface map 走两个重载
        res = stream->returnBuffer(outputBuffers[i], timestamp, readoutTimestamp,
                timestampIncreasing, it->second, inResultExtras.frameNumber, transform);
        // 行 765-772：消费者处理太慢导致超时，取消该 buffer 并报错
    }
}
```

**这段在做什么**：HAL 的 `processCaptureResult` 可能分多次到达（先元数据、后 buffer，或 partial result）。框架用 `inflightMap` 以 `frameNumber` 为键把同一帧的碎片聚起来，等 shutter timestamp 和 buffer 都齐了，再统一 `returnOutputBuffers`。

**为什么这么做**：3A 元数据与图像 buffer 的产出时间不同；ZSL、HAL buffer manager 还会让 buffer 晚到。按帧聚合能让上层看到「一帧完整结果」，而不是半帧。

**图**：

```mermaid
flowchart TD
    A["HAL processCaptureResult 第 1 次"] --> B["按 frameNumber 查 inflightMap"]
    B --> C{"元数据与 buffer 齐了吗"}
    C -->|否| D["暂存 pendingOutputBuffers"]
    D --> E["HAL 后续 result 到达"]
    E --> C
    C -->|是| F["returnOutputBuffers"]
    F --> G["Camera3Stream returnBuffer"]
    G --> H["Camera3OutputStream queueBufferToConsumer"]
```

### 2.5 知识点五：BufferQueue 的槽位、fence 与背压

```cpp
// frameworks/native/libs/gui/BufferQueueCore.cpp 行 120 与 255 已实测
    mMaxBufferCount(BufferQueueDefs::NUM_BUFFER_SLOTS),   // 行 120：字段初值
// ...
int BufferQueueCore::getMaxBufferCountLocked() const {    // 行 255：实际收紧后的槽数
```

```cpp
// frameworks/native/libs/gui/BufferQueueProducer.cpp 行 454 / 882 已实测
status_t BufferQueueProducer::dequeueBuffer(int* outSlot, sp<android::Fence>* outFence, ...); // 行 454
status_t BufferQueueProducer::queueBuffer(int slot, const QueueBufferInput& input, ...);       // 行 882

// frameworks/native/libs/gui/BufferQueueConsumer.cpp 行 78 / 442 已实测
status_t BufferQueueConsumer::acquireBuffer(BufferItem* outBuffer, nsecs_t expectedPresentTime); // 行 78
status_t BufferQueueConsumer::releaseBuffer(int slot, uint64_t frameNumber, ...);                // 行 442
```

**这段在做什么**：BufferQueue 用固定数量的槽位在生产者与消费者之间轮转。生产者 `dequeueBuffer` 拿空槽，`queueBuffer` 交帧；消费者 `acquireBuffer` 取帧，`releaseBuffer` 还槽。

**为什么槽数不是越大越好**：槽多能吸收抖动，但增加内存与端到端延迟；槽少延迟低，但容易互等。`getMaxBufferCountLocked` 会按 `min` 与 async 模式收紧，业务侧通常不需要改默认值，除非做低延迟倒车影像。

**表**：

| 动作 | 生产者侧 | 消费者侧 | fence 语义 |
|---|---|---|---|
| 取空槽 | `dequeueBuffer` | — | 返回 acquire fence，等它 signaled 才能写 |
| 交帧 | `queueBuffer` | — | 带 release fence，消费者等它 signaled 才能读 |
| 取帧 | — | `acquireBuffer` | 拿到 BufferItem 与 acquire fence |
| 还槽 | — | `releaseBuffer` | 还槽，生产者可再次 dequeue |

### 2.6 知识点六：ImageReader 是「带格式的 BufferQueue 消费者」

```java
// frameworks/base/media/java/android/media/ImageReader.java 行 137 / 470 / 506 已实测
public static @NonNull ImageReader newInstance(int width, int height, int format, int maxImages) // 行 137
public Surface getSurface() { ... }        // 行 470：把消费者包装成生产者 Surface 交给 Camera
public Image acquireLatestImage() { ... }  // 行 506：取最新一帧，丢弃更旧的
```

```java
// frameworks/base/media/java/android/media/ImageReader.java 行 296 / 1406 已实测
nativeInit(new WeakReference<>(this), width, height, maxImages, usage, ...); // 行 296
private synchronized native void nativeInit(Object weakSelf, int w, int h, int maxImgs, ...); // 行 1406
```

**这段在做什么**：`ImageReader` 在 Java 侧只是壳，真正干活的是 Native 的 `AImageReader`（`frameworks/av/media/ndk/NdkImageReader.cpp`）。`getSurface()` 返回的 Surface 可以塞进 `createCaptureSession` 的输出列表；相机把帧投进这个 Surface，App 通过 `acquireLatestImage` 取走。

**为什么要有 `maxImages`**：它是消费者同时持有的最大 Image 数。太小会丢帧或阻塞生产者，太大会增加内存与延迟。`ImageReader.java:928` 的 Builder 默认 `mMaxImages = 1`，业务侧必须按「处理速度 × 帧率」估算。

**格式路径对照**：

| 输出格式 | 典型用途 | 是否拷贝 | 注意 |
|---|---|---|---|
| `PRIVATE` | 预览、录像、编码器输入 | 否 | App 不能直接读像素 |
| `YUV_420_888` | 算法取帧、DVR | 否（多平面映射） | 注意 rowStride/pixelStride |
| `JPEG` | 拍照 | HAL 内部编码 | 大图注意内存与耗时 |
| `RAW_SENSOR` | 专业拍照 | 否 | 数据量大，少用 |

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as App
    participant CM as CameraManager
    participant CS as CameraService
    participant DEV as Camera3Device
    participant STR as Camera3Stream
    participant HAL as Camera HAL
    participant BQ as BufferQueue
    APP->>CM: openCamera
    CM->>CS: connect
    CS->>DEV: connectDevice
    APP->>DEV: createCaptureSession 输出 Surface 列表
    DEV->>STR: configureStreams 建流与 buffer 池
    APP->>DEV: setRepeatingRequest
    DEV->>STR: getBuffer 借出
    STR-->>DEV: StreamBuffer 含 handle 与 acquire fence
    DEV->>HAL: processCaptureRequest
    HAL->>HAL: 填 gralloc buffer
    HAL-->>DEV: processCaptureResult 含 release fence
    DEV->>STR: returnBuffer
    STR->>BQ: queueBufferToConsumer
    BQ-->>APP: acquireBuffer 含 acquire fence
    APP->>BQ: releaseBuffer
    BQ-->>STR: 槽位归还
```

**关键时间点**：

1. `configureStreams` 决定每条流的 buffer 数量与格式，是后续所有延迟/内存问题的源头。
2. `getBuffer` 借不到 buffer 时请求线程阻塞，表现为「帧率突然掉」而不是报错。
3. `processCaptureResult` 与 `returnOutputBuffers` 之间是元数据聚合窗口，partial result 越多，窗口越长。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Camera 的一帧数据从 HAL 到 App 经过哪些 buffer 对象？
**常考厂商**：华为 / 小米 / OPPO / 比亚迪
**考点**：全链路对象模型
**答案**：
- HAL 侧是 `StreamBuffer`（`types.hal:428`），含 `streamId`、`bufferId`、`handle`、fence。
- 框架侧是 `Camera3Stream` 的 buffer 池（`Camera3Stream.cpp:650` 借、`:740` 还）。
- 投递侧是 `Camera3OutputStream::queueBufferToConsumer`（`Camera3OutputStream.cpp:341`）→ `BufferQueue`。
- App 侧是 `Surface` 或 `ImageReader`（`ImageReader.java:470` 拿 Surface、`:506` 取 Image）。
- **加分项**：这条链路默认零拷贝，像素只在 Gralloc 内存里写一次、读一次。

### Q2. bufferId 和 buffer handle 为什么分开？
**常考厂商**：高通 / 联发科 / 字节
**考点**：跨进程传输优化
**答案**：
- `bufferId` 是流内编号，`handle` 是 gralloc native handle（`types.hal:448`、`:465`）。
- 首次介绍 buffer 时两者都传；之后只传 `bufferId`，`handle` 置空（`types.hal:453-458`）。
- HAL 自己维护 `bufferId → handle` 映射，避免每帧传可变长 handle。
- **追问**：HAL 什么时候可以丢映射？流被移除或 session 关闭时（同段注释）。

### Q3. acquire fence 和 release fence 分别是谁等谁？
**常考厂商**：华为 / 荣耀 / 大疆
**考点**：异步同步语义
**答案**：
- 请求方向：框架给 HAL `acquire_fence`，表示「buffer 可写」；HAL 必须等它 signaled 再写。
- 结果方向：HAL 回 `release_fence`，表示「写完了，消费者可读」；消费者等它 signaled 再读。
- 归还方向：消费者 `releaseBuffer` 时也可能带 fence，生产者下次 dequeue 要等。
- **加分项**：fence 是内核 sync object，不需要 CPU 轮询；错误地用 `sleep` 替代会引入抖动。

### Q4. 为什么 getBuffer 会超时？超时后发生什么？
**常考厂商**：小米 / OPPO / 车厂
**考点**：背压与故障定位
**答案**：
- `Camera3Stream::getBuffer` 等的是「消费者归还 buffer」，不是等 HAL（`Camera3Stream.cpp:682`）。
- 常见原因：App 侧 ImageReader 取帧后不 `close()`、消费者处理太慢、buffer 数量配得太少。
- 超时后请求线程 `cleanUpFailedRequests` 并可能停掉重复请求（`Camera3Device.cpp:3470-3475`）。
- **追问**：`max_buffers` 是流配置的一部分，低延迟场景要结合帧率与消费者耗时算。

### Q5. Camera3OutputStream 为什么只有一行 queueBuffer？
**常考厂商**：字节 / 美团 / 阿里
**考点**：分层设计
**答案**：
- 它只负责把 `ANativeWindowBuffer` 与 release fence 交给 `ANativeWindow` 消费者（`Camera3OutputStream.cpp:341-345`）。
- 槽位管理、跨进程、fence 传递都由 BufferQueue 完成。
- 预览/录像/ImageReader 复用同一套逻辑，CameraService 不需要区分消费者类型。
- **加分项**：这也是为什么 `Surface` 与 `ImageReader` 能互换——它们都是 BufferQueue 消费者。

### Q6. HAL buffer manager 模式下，buffer 归谁管？
**常考厂商**：高通 / 联发科 / 华为
**考点**：HAL3 buffer management
**答案**：
- `Camera3Device.h:479` 的 `mUseHalBufManager` 控制是否启用；`:1100` 持有 `Camera3BufferManager`。
- 启用后 HAL 可以通过 `Camera3BufferManager::getBufferForStream`（`Camera3BufferManager.cpp:245`）按流申请 buffer。
- 框架仍负责最终归还与错误处理；`returnOutputBuffers` 允许 `buffer == nullptr` 的分支（`Camera3OutputUtils.cpp:712-723`）。
- **追问**：默认值是 `false`（`Camera3Device.h:1241`），不是所有 HAL 都支持。

### Q7. ImageReader 的 maxImages 设多少合适？
**常考厂商**：OPPO / vivo / 车厂
**考点**：内存与延迟权衡
**答案**：
- 它限制消费者同时持有的 Image 数；默认 Builder 是 1（`ImageReader.java:928`）。
- 估算：`maxImages ≥ 消费者单帧处理时间 × 帧率 + 1`，并留 1 帧余量吸收抖动。
- 太小会阻塞生产者（表现为掉帧/超时），太大增加内存与端到端延迟。
- **加分项**：`acquireLatestImage` 会丢弃旧帧，适合预览；`acquireNextImage` 保序，适合算法。

### Q8. YUV_420_888 为什么有三个 plane？怎么算实际地址？
**常考厂商**：大疆 / 比亚迪 / 华为
**考点**：YUV 内存布局
**答案**：
- `Image.Plane` 的 Y/U/V 三个平面可能共享一块内存，`rowStride` 与 `pixelStride` 决定步长。
- 不能假设 `pixelStride == 1`；UV plane 可能是交错存储。
- 正确做法：逐平面用 `getBuffer()` + `rowStride` 计算行首，再按 `pixelStride` 取像素。
- **追问**：NV21/NV12 的 UV 顺序不同，格式转换错误会导致红蓝对调。

### Q9. 为什么预览用 PRIVATE 格式比 YUV 省 CPU？
**常考厂商**：小米 / 荣耀 / 理想
**考点**：格式与拷贝
**答案**：
- `PRIVATE` 是给显示/编码器用的不透明格式，App 不读像素，HAL 可直接交给 GPU/显示。
- `YUV_420_888` 需要 App 映射并可能做色彩转换，CPU 参与。
- 预览用 `PRIVATE` + `SurfaceView` 可以让帧直接从 BufferQueue 到合成器。
- **加分项**：需要算法时才用 YUV，且尽量在 GPU/专用 IP 上做，不要每帧 `memcpy`。

### Q10. 一帧 buffer 被错误归还两次会怎样？框架怎么防？
**常考厂商**：字节 / 腾讯 / 车厂
**考点**：所有权与防御
**答案**：
- 会造成同一块 buffer 被两个请求同时写，出现撕裂或花屏。
- `Camera3Stream::isOutstandingBuffer`（`Camera3Stream.cpp:710`）检查是否在未归还列表；`returnBuffer` 发现未知 buffer 直接 `BAD_VALUE`（`:747-750`）。
- `removeOutstandingBuffer`（`:725`）在归还时注销。
- **追问**：HAL 侧也要按 `bufferId` 记账，不能重复回同一块。

---

## 5. 新手阅读指引

#### 第 1 步：先建立「一份内存、三次转手」的直觉
- **读什么**：`hardware/interfaces/camera/device/3.2/types.hal` 行 428-470。
- **为什么读**：这是 HAL 与框架的契约，不看它后面全是空中楼阁。
- **答案要点**：`streamId` 定位流、`bufferId` 定位 buffer、`handle` 是 gralloc、两个 fence 管同步。
- **自测问题**：第二次把同一块 buffer 给 HAL 时，`handle` 应该填什么？

#### 第 2 步：跟一遍「借出 → 填 → 归还」
- **读什么**：`Camera3Stream.cpp` 行 650-760、`Camera3OutputUtils.cpp` 行 685-742。
- **为什么读**：这两段是 buffer 生命周期的起点与终点。
- **答案要点**：借出登记 `mOutstandingBuffers`；归还要先校验；消费者慢会超时。
- **自测问题**：`returnBuffer` 收到一个没借过的 buffer 会返回什么？

#### 第 3 步：看 buffer 怎么进 BufferQueue
- **读什么**：`Camera3OutputStream.cpp` 行 341-345、`BufferQueueProducer.cpp` 行 882、`BufferQueueConsumer.cpp` 行 78。
- **为什么读**：理解 Surface/ImageReader 为什么能互换。
- **答案要点**：`queueBufferToConsumer` 只调 `queueBuffer`；消费者 `acquireBuffer` 拿 fence。
- **自测问题**：release fence 是在 producer 侧还是 consumer 侧等待？

#### 第 4 步：动手验证
- **读什么**：`ImageReader.java` 行 137、470、506、928。
- **为什么读**：把框架行为映射到 App 能写的代码。
- **答案要点**：`newInstance` 的 `maxImages`、`getSurface` 交给相机会话、`acquireLatestImage` 取帧后必须 `close()`。
- **自测问题**：`maxImages=1` 时，App 处理一帧 33ms、相机 30fps，会发生什么？

**动手验证命令**：

```bash
adb shell dumpsys media.camera -v 1
adb shell dumpsys media.camera | grep -i -E "stream|buffer|inflight"
adb shell atrace -t 5 -a cameraserver camera
```

---

## 6. 边界说明

**深入分析**：

- `Camera3Stream` 的 buffer 池数量、`Camera3BufferManager` 的分配策略，属于 CameraService 与 HAL 的契约，本文只讲清「谁借谁还」。
- `BufferQueue` 的槽位状态机、fence 内核实现，属于图形系统，本文只引用生产/消费四个入口。

**简要说明**：

- Gralloc 的具体分配器（ION/DMA-BUF）与芯片相关，不在本文展开。
- HAL 内部是否转格式、是否零拷贝，取决于厂商实现与流配置；本文只描述框架可见行为。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Camera 数据流与 Buffer 管理"]
    SELF --> APP["App Surface 与 ImageReader"]
    SELF --> CS["CameraService Camera3Device"]
    SELF --> HAL["Camera HAL"]
    SELF --> GFX["BufferQueue 与 Gralloc"]
    SELF --> CODEC["MediaCodec 编码器"]
```

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| App 层 | `createCaptureSession` 传输出 Surface；`acquireLatestImage` 取帧 | `CameraDevice.java:243`、`ImageReader.java:506` | 决定消费者是谁、格式与 buffer 数 |
| CameraService | 建流、借还 buffer、聚合结果 | `Camera3Stream.cpp:650`、`Camera3OutputUtils.cpp:467` | 记账、背压、错误处理 |
| Camera HAL | 收 `StreamBuffer`、填 gralloc、回 fence | `types.hal:428` | 真正写像素、产出元数据 |
| 图形系统 | BufferQueue 槽位与 fence | `BufferQueueProducer.cpp:882`、`BufferQueueConsumer.cpp:78` | 跨进程投递与同步 |
| 编码器 | 以 Surface 为输入消费帧 | `MediaCodec.java:2308` | 录像/码流，不经过 App 拷贝 |

**逐模块业务说明**：

- **App 层**：决定「要什么格式、给多少 buffer」。它不关心 HAL 是谁，只关心 `Surface` 能不能及时消费。
- **CameraService**：是 buffer 的账房。它保证同一块 buffer 不会同时被两个请求使用，并在消费者慢时挡住 HAL。
- **Camera HAL**：只对 `StreamBuffer` 负责。它不直接接触 `Surface`，因此可以替换成 AVB、虚拟相机等任意实现。
- **图形系统**：提供零拷贝通道与 fence。CameraService 只是它的一个生产者。
- **编码器**：作为消费者时，帧从 BufferQueue 直接进编码器，App 不碰像素，这是录像省 CPU 的关键。

---

## 8. 教学专家补充

- **易错点一**：把 `acquire_fence` 当成「消费者读锁」。在 Camera 请求方向，它是给 HAL 的「可写」信号；命名是从「框架 acquire 了 buffer」来的，不是「消费者 acquire」。
- **易错点二**：`ImageReader.acquireLatestImage` 取到 Image 后不 `close()`。Image 不关，buffer 不还，几帧之后 `getBuffer` 就超时。
- **易错点三**：以为 `PRIVATE` 不能录像。`PRIVATE` 正是给编码器/显示用的，App 不能读像素不代表不能用。
- **调试入口**：`adb shell dumpsys media.camera` 看流与 in-flight；`atrace -a cameraserver camera` 看 `frame capture` 异步切片（`Camera3Device.cpp:3210`）。
- **版本差异**：Android 13 的 AIDL Camera HAL 已进源码树，但本基线 manifest 仍声明 HIDL 2.6；数据流对象在 HIDL 与 AIDL 下语义一致，结构体字段命名略有差异。
- **衔接提示**：buffer 的图形侧细节见 `sf/04_buffer_queue/BufferQueue与缓冲管理.md`；HAL 侧 `processCaptureRequest` 见 `camera/04_camera_hal/CameraHAL3与Provider接入.md`。
- **性能提示**：一帧的端到端延迟 ≈ 请求排队 + HAL 曝光/处理 + 结果回传 + BufferQueue 排队 + 消费者处理。优化前先用 `atrace` 分段，不要盲目加 buffer。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
