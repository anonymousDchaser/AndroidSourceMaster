# Camera3Device 请求下发与结果回收 · 源码陪读

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`camera/03_camera_service/CameraService与相机服务.md`](../../03_camera_service/CameraService与相机服务.md)、[`camera/07_dataflow/数据流与Buffer管理.md`](../../07_dataflow/数据流与Buffer管理.md)
> **前置知识**：读过「创建会话与请求陪读」，知道 `capture` 返回请求序号；了解 `camera3_capture_request_t`、`camera3_capture_result_t`、`camera3_stream_buffer_t` 三个 Native 结构体的作用。
> **预计时长**：2.5 小时（Stage 1 约 30 分钟，Stage 2-4 各 35 分钟，Stage 5 约 25 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测。

**关键行号速查表**：

| 环节 | 位置 | 核实行号 |
|---|---|---|
| 单请求入口 | `Camera3Device::capture` | 755 |
| 批量入口 | `Camera3Device::captureList` | 836 |
| 请求线程 | `Camera3Device::RequestThread::threadLoop` | 3403 |
| 取 HAL 请求 | `Camera3Device::RequestThread::waitForNextRequestBatch` | 4178（`threadLoop` 在 3416 调用） |
| HIDL 下发 | `HidlCamera3Device::HidlHalInterface::processBatchCaptureRequests`（`device3/hidl/HidlCamera3Device.cpp`） | 1471 |
| HIDL 具体版本调用 | `processCaptureRequest_3_7` / `_3_4` / 2.x | 1616 / 1619 / 1622 |
| AIDL 下发 | `AidlCamera3Device::AidlHalInterface::processBatchCaptureRequests`（`device3/aidl/AidlCamera3Device.cpp`） | 1141 |
| 结果处理 | `processCaptureResult` | `Camera3OutputUtils.cpp:467` |
| 取 buffer | `Camera3Stream::getBuffer` | 650 |
| 还 buffer | `Camera3Stream::returnBuffer` | 740 |
| 输出流取 buffer | `Camera3OutputStream::getBufferLocked` | 259 |
| 送消费者 | `Camera3OutputStream::queueBufferToConsumer` | 341 |
| 输出流还 buffer | `Camera3OutputStream::returnBufferLocked` | 347 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant App as App
    participant CS as CameraService
    participant RT as RequestThread
    participant HAL as CameraHAL
    participant BQ as BufferQueue
    participant OUT as Camera3OutputUtils
    App->>CS: capture 或 setRepeatingRequest
    CS->>CS: Camera3Device.capture 行755 或 setStreamingRequest 行844
    CS->>CS: captureList 行836 再 submitRequestsHelper 行782-834
    CS->>RT: queueRequestList 或 setRepeatingRequests 行814-818
    RT->>RT: threadLoop 行3403 调 waitForNextRequestBatch
    RT->>RT: prepareHalRequests 一次请求优先于重复请求
    RT->>CS: Camera3Stream.getBuffer 行650
    CS->>BQ: dequeueBuffer 拿空闲槽 设置 acquire_fence
    BQ-->>CS: 返回 ANativeWindowBuffer
    CS-->>RT: 返回 camera_stream_buffer_t
    alt HIDL 路径 本基线运行期
        RT->>HAL: processBatchCaptureRequests 行1471 走 processCaptureRequest_3_7 或 2.x
    else AIDL 路径 仅作对照
        RT->>HAL: AidlHalInterface processBatchCaptureRequests 行1141
    end
    Note over RT,HAL: 元数据优先写 FMQ 写不下回退 HWBinder
    HAL-->>CS: 异步回调 processCaptureResult
    CS->>OUT: processCaptureResult 行467-683 按 frame_number 匹配
    OUT->>CS: 归还 output buffer 到 Camera3Stream
    CS->>BQ: queueBufferToConsumer 行341
    BQ-->>App: onImageAvailable
    HAL-->>CS: notify SHUTTER 触发 onCaptureStarted
    HAL-->>CS: returnBuffer 行740 释放 buffer
    CS-->>App: onCaptureCompleted 元数据完整
    Note over App,BQ: 请求与结果是两条独立异步链 fence 保证时序
```

**看图要点**：全景把入队分支、`RequestThread` 从 `BufferQueue` 取 buffer、HIDL 与 AIDL 两条下发路径、`Camera3OutputUtils` 结果处理、`queueBufferToConsumer` 与 `returnBuffer` 串成主线；请求与结果是两条独立的异步链，buffer 在 HAL、Camera 服务、BufferQueue、App 之间循环，fence 保证时序。

---

## Stage 1：`capture` 只是入队

**打开**：`frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp` 行 **755-763**（`capture`）、行 **836-842**（`captureList`）、行 **782-834**（`submitRequestsHelper`）、行 **844-861**（`setStreamingRequest`）。

**先看什么（带着问题）**：`capture` 为什么要把单个请求包成 list？repeating 与一次性请求的分叉到底在哪一层？返回值 `lastFrameNumber` 是谁算的？

**答案要点（读完核对）**：

1. `capture`（行 755）把 `CameraMetadata` 包成 `PhysicalCameraSettingsList`，再调 `captureList`；这样做是为了复用批量路径。
2. `captureList`（行 836-842）本身不判断 repeating，只是转调 `submitRequestsHelper(..., repeating=false)`。真正的二选一在 `submitRequestsHelper`（行 782-834）行 814-818：`true` 走 `mRequestThread->setRepeatingRequests`，`false` 走 `queueRequestList`。
3. 重复请求的入口是 `setStreamingRequest`（行 844），它在行 861 调 `submitRequestsHelper(..., repeating=true)`。
4. `lastFrameNumber` 由 `RequestThread` 返回，表示这批请求预计占用的最后一帧；它不是立即可用的真实帧号。
5. 请求进入 `RequestThread` 的 `mRequestQueue` 后，`submitRequestsHelper` 立即返回；真正的 HAL 调用在请求线程。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App进程
    participant C3D as Camera3Device
    participant RT as RequestThread
    App->>C3D: capture 行755
    C3D->>C3D: CameraMetadata 包成 PhysicalCameraSettingsList
    C3D->>C3D: captureList 行836-842 转调 submitRequestsHelper
    C3D->>C3D: submitRequestsHelper 行782-834
    alt repeating 为 false
        C3D->>RT: queueRequestList 行814-818
    else repeating 为 true 即 setStreamingRequest 行844
        C3D->>RT: setRepeatingRequests 行861
    end
    RT-->>C3D: 返回 lastFrameNumber
    C3D-->>App: submitRequestsHelper 立即返回
    Note over C3D,RT: 真正 HAL 调用在 RequestThread
```

**看图要点**：`capture` 把单请求包成 list 复用 `captureList`，真正的 repeating 分叉在 `submitRequestsHelper` 行 814-818，入队后立即返回，`lastFrameNumber` 由 `RequestThread` 给出。

**自测问题**：
- 为什么 `capture` 不在调用线程里直接调 HAL？
- `lastFrameNumber` 对 App 有什么实际用途？

---

## Stage 2：`RequestThread` 如何把请求交给 HAL

**打开**：`frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp` 行 **3403-3529**（`threadLoop`）；`frameworks/av/services/camera/libcameraservice/device3/hidl/HidlCamera3Device.cpp` 行 **1471** 起（`processBatchCaptureRequests`，重点看 1616-1622）；`.../device3/aidl/AidlCamera3Device.cpp` 行 **1141** 起（同名方法，重点看 1246）。

**先看什么（带着问题）**：`threadLoop` 如何等待新请求？一次 batch 最多带几个请求？请求元数据走 FMQ 还是 HWBinder，判据是什么？

**答案要点（读完核对）**：

1. `threadLoop` 先 `waitForNextRequestBatch()`，把一次性队列与重复请求合并成一批；一次性请求优先。
2. 出队后，`prepareHalRequests` 为每个输出流取 buffer（见 Stage 3），把 `camera_capture_request_t` 填好。
3. HIDL 路径最终到 `HidlCamera3Device::HidlHalInterface::processBatchCaptureRequests`（`device3/hidl/HidlCamera3Device.cpp:1471`）；按 HAL 版本选择 `processCaptureRequest_3_7`（行 1616）、`_3_4`（行 1619）或 2.x（行 1622）。
4. AIDL 路径到 `AidlCamera3Device::AidlHalInterface::processBatchCaptureRequests`（`device3/aidl/AidlCamera3Device.cpp:1141`），最终 `mAidlSession->processCaptureRequest`（行 1246）。
5. 元数据优先写 `mRequestMetadataQueue`（FMQ）；写不下才回退 HWBinder（日志 `couldn't utilize fmq, fallback to hwbinder`）。
6. HAL 返回 `numRequestProcessed`，服务端据此更新帧号；未处理的请求留在队列下一轮再发。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant RT as RequestThread
    participant HIDL as HidlCamera3Device
    participant AIDL as AidlCamera3Device
    participant FMQ as mRequestMetadataQueue
    participant HAL as CameraHAL
    RT->>RT: threadLoop 行3403 行3416 调 waitForNextRequestBatch 行4178
    RT->>RT: 合并一次性队列与重复请求 一次性优先
    RT->>RT: prepareHalRequests 为输出流取 buffer
    alt HIDL 路径
        RT->>HIDL: processBatchCaptureRequests 行1471
        HIDL->>HIDL: 按版本选择 3_7 行1616 或 3_4 行1619 或 2.x 行1622
        HIDL->>FMQ: 优先写 metadata 到 mRequestMetadataQueue
        alt FMQ 写不下
            HIDL->>HAL: 回退 HWBinder 下发请求
        else FMQ 写入成功
            HIDL->>HAL: 经 FMQ 路径下发 processCaptureRequest
        end
    else AIDL 路径
        RT->>AIDL: processBatchCaptureRequests 行1141
        AIDL->>HAL: mAidlSession 调 processCaptureRequest 行1246
    end
    HAL-->>RT: 返回 numRequestProcessed
    Note over RT,HAL: 未处理请求留在队列下一轮再发
```

**看图要点**：`threadLoop` 调 `waitForNextRequestBatch` 合并一批请求并 `prepareHalRequests` 取 buffer，HIDL 路径按版本选 `processCaptureRequest_3_x` 且元数据优先走 FMQ，AIDL 路径走 `mAidlSession`，HAL 返回 `numRequestProcessed`。

**自测问题**：
- 为什么 HAL 的 `processCaptureRequest` 要求「同一时间只能有一个调用」？
- FMQ 写失败会丢请求吗？

---

## Stage 3：输出 buffer 从哪来

**打开**：`frameworks/av/services/camera/libcameraservice/device3/Camera3Stream.cpp` 行 **650**（`getBuffer`）、行 **740**（`returnBuffer`）、行 **1031**（`getBuffers`）；`.../Camera3OutputStream.cpp` 行 **259**（`getBufferLocked`）、行 **341**（`queueBufferToConsumer`）、行 **347**（`returnBufferLocked`）。

**先看什么（带着问题）**：`getBuffer` 返回的 `camera_stream_buffer_t` 里 `buffer` 与 `acquire_fence` 分别是什么？为什么输出流要「先向 BufferQueue 要 buffer」？`queueBufferToConsumer` 与 `returnBuffer` 有什么区别？

**答案要点（读完核对）**：

1. `Camera3Stream::getBuffer`（行 650）加锁后调 `getBufferLocked`；输出流的实现是 `Camera3OutputStream::getBufferLocked`（行 259）。
2. 输出流通过 `ANativeWindow::dequeueBuffer` 从 `BufferQueue` 拿到 `ANativeWindowBuffer`，再包成 `native_handle_t*` 填进 `camera_stream_buffer_t.buffer`。
3. `acquire_fence` 是「HAL 可以开始写」的同步栅栏；HAL 写完要回填 `release_fence`，服务端据此判断消费者何时可读。
4. `queueBufferToConsumer`（行 341）把填好的 buffer 推回 `BufferQueue`，App 的 `Surface`/`ImageReader` 才能取到。
5. `returnBuffer`（行 740）是 HAL 归还 buffer 的路径；输出流侧对应 `returnBufferLocked`（行 347）与 `returnBufferCheckedLocked`（行 439），负责 fence 校验与 buffer 回收。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant RT as RequestThread
    participant CS as Camera3Stream
    participant OS as Camera3OutputStream
    participant BQ as BufferQueue
    participant HAL as CameraHAL
    RT->>CS: getBuffer 行650
    CS->>OS: 加锁后调 getBufferLocked 行259
    OS->>BQ: ANativeWindow 的 dequeueBuffer 取空闲槽
    BQ-->>OS: 返回 ANativeWindowBuffer
    OS-->>RT: 包成 camera_stream_buffer_t 含 buffer 与 acquire_fence
    RT->>HAL: 下发请求 HAL 写完后回填 release_fence
    HAL->>OS: returnBuffer 行740 对应 returnBufferLocked 行347
    OS->>OS: returnBufferCheckedLocked 行439 校验 fence
    OS->>BQ: queueBufferToConsumer 行341 推给消费者
    BQ-->>OS: 消费者取走后槽位回收
    Note over OS,BQ: acquire_fence 给生产者 release_fence 给消费者
```

**看图要点**：`Camera3Stream.getBuffer` 经 `Camera3OutputStream.getBufferLocked` 向 `BufferQueue` 取槽，HAL 归还走 `returnBuffer` 到 `returnBufferLocked` 与 `returnBufferCheckedLocked` 校验 fence，`queueBufferToConsumer` 才把 buffer 推给消费者。

**自测问题**：
- 如果 HAL 一直不返回 buffer，App 会看到什么现象？
- `maxBuffers` 增大能解决「HAL 等 buffer」吗？为什么？

---

## Stage 4：结果回收与元数据

**打开**：`frameworks/av/services/camera/libcameraservice/device3/Camera3OutputUtils.cpp` 行 **467-683**（`processCaptureResult`）。

**先看什么（带着问题）**：HAL 回结果时，哪些字段可能为空？`processCaptureResult` 如何把 buffer 还给对应 stream？`notify` 与 `processCaptureResult` 的分工是什么？

**答案要点（读完核对）**：

1. HAL 通过 `ICameraDeviceCallback.processCaptureResult` 回传 `camera_capture_result_t`；元数据与 buffer 可以分多次回，最后一次才完整。
2. `processCaptureResult`（行 467）先按 `frame_number` 找对应的 request/stream，再把每个 output buffer 交还给 `Camera3Stream`。
3. buffer 归还后，输出流把它推给消费者（Stage 3 的 `queueBufferToConsumer`）；App 的 `onImageAvailable` 或 `onCaptureCompleted` 才触发。
4. `notify` 负责 shutter、error、buffer 丢失等异步事件；它不携带完整 buffer。
5. 结果里的 `SENSOR_TIMESTAMP` 是帧采集时间，`onCaptureStarted` 的 `timestamp` 通常与之对应；不要拿 `capture` 的返回值当时间戳。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant HAL as CameraHAL
    participant C3D as Camera3Device
    participant OUT as Camera3OutputUtils
    participant CS as Camera3Stream
    participant OS as Camera3OutputStream
    participant BQ as BufferQueue
    participant App as App进程
    HAL->>C3D: ICameraDeviceCallback.processCaptureResult
    C3D->>OUT: processCaptureResult 行467-683
    OUT->>OUT: 按 frame_number 匹配 request 与 stream
    opt 元数据与 buffer 分批返回
        OUT->>OUT: 中途结果先处理 最后一次才完整
    end
    OUT->>CS: 归还每个 output buffer
    CS->>OS: returnBufferLocked 行347
    OS->>BQ: queueBufferToConsumer 行341
    BQ-->>App: onImageAvailable
    OUT-->>App: 元数据完整后 onCaptureCompleted
    HAL->>C3D: notify shutter 或 error
    C3D-->>App: onCaptureStarted 携带 timestamp
    Note over HAL,App: SENSOR_TIMESTAMP 是帧采集时间 不是 capture 返回值
```

**看图要点**：结果走 `Camera3OutputUtils.processCaptureResult` 按 `frame_number` 找流并归还 buffer 到 `Camera3OutputStream`，buffer 回 `BufferQueue` 触发 `onImageAvailable`，元数据完整才触发 `onCaptureCompleted`，`notify` 是独立的快门与错误通道。

**自测问题**：
- 为什么 `onCaptureCompleted` 可能比 `onImageAvailable` 早或晚？
- HAL 回了一个未知 `frame_number` 的结果，服务端怎么处理？

---

## Stage 5：动手验证

1. `adb shell dumpsys media.camera` 看 `Pending requests`、`In-flight`、`Stream buffers` 计数。
2. Perfetto 抓 `camera` tag，看 `processCaptureRequest` 与 `processCaptureResult` 的配对与耗时。
3. 在 HAL 侧（若可加日志）打印 `frame_number`、`acquire_fence`、`release_fence`，与服务端日志对齐。
4. 把输出流的 `maxBuffers` 调小，观察 `getBuffer` 阻塞与丢帧；调大再观察内存。

### Buffer 所有权与 fence 方向

| 阶段 | 谁持有 buffer | acquire_fence 作用 | release_fence 作用 |
|---|---|---|---|
| `getBuffer` 后 | Camera 服务 → HAL | HAL 等待它变为 signaled 才能写 | 尚未设置 |
| HAL 写完 | HAL | 已 signaled | HAL 设置它，消费者等待 |
| `queueBufferToConsumer` 后 | BufferQueue → App | — | 消费者等它 signaled 才能读 |
| App `Image.close` | 回到 BufferQueue | — | 槽位重新可用 |
| HAL `returnBuffer` | Camera 服务 | — | 服务端校验后回收 |

**记忆口诀**：acquire 是「给生产者的通行证」，release 是「给消费者的通行证」；两者方向相反，不能混用。

### 请求队列的优先级

| 队列 | 来源 | 优先级 | 行为 |
|---|---|---|---|
| 一次性请求 | `capture` / `captureBurst` | 高 | 先于重复请求下发 |
| 重复请求 | `setRepeatingRequest` | 低 | 一次性队列空时补位 |
| 清空 | `flush` | — | 丢弃未下发请求并等待 HAL |

**卡点清单**：

- `Camera3Device::capture` 不直接调 HAL；HAL 调用在 `HidlCamera3Device::HidlHalInterface`（`device3/hidl/HidlCamera3Device.cpp`）/ `AidlCamera3Device::AidlHalInterface`（`device3/aidl/AidlCamera3Device.cpp`）的 `processBatchCaptureRequests`，搜错文件会找不到。
- `processCaptureResult` 的实现在 `Camera3OutputUtils.cpp`，不在 `Camera3Device.cpp`。
- `Camera3Stream` 是基类，输出流的具体行为在 `Camera3OutputStream`；只读基类会漏掉 BufferQueue 交互。
- HIDL 与 AIDL 两条路径的方法名相同但文件不同；本基线运行期走 HIDL 2.6，AIDL 代码只作对照。

**通关标准**：

- 能画出「capture → RequestThread → getBuffer → processBatchCaptureRequests → HAL → processCaptureResult → queueBufferToConsumer → App」全链。
- 能解释 `acquire_fence`/`release_fence` 的方向与作用。
- 能回答 Stage 1-4 的自测问题。

**回到专题**：看 [`camera/07_dataflow/数据流与Buffer管理.md`](../../07_dataflow/数据流与Buffer管理.md) 的「2. 核心代码剖析」；再回到 [`camera/03_camera_service/CameraService与相机服务.md`](../../03_camera_service/CameraService与相机服务.md) 的「2.4 Camera3Device」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SHELL as adb shell
    participant DUMP as dumpsys media.camera
    participant PERF as Perfetto
    participant CS as Camera3Device
    participant HAL as CameraHAL
    SHELL->>DUMP: 查看 Pending requests In-flight Stream buffers 计数
    DUMP->>CS: 读取请求队列与流状态
    CS-->>DUMP: 返回队列与 buffer 计数
    SHELL->>PERF: 抓 camera tag
    PERF->>CS: 记录 processCaptureRequest 时间点
    PERF->>HAL: 记录 processCaptureResult 时间点
    HAL-->>PERF: 返回 frame_number 与 fence 日志时间
    alt 调小 maxBuffers
        CS-->>SHELL: 观察 getBuffer 阻塞与丢帧
    else 调大 maxBuffers
        CS-->>SHELL: 观察内存占用变化
    end
    Note over SHELL,HAL: 请求与结果配对耗时用 Perfetto 对齐
```

**看图要点**：先用 `dumpsys media.camera` 看队列与 buffer 计数，再用 Perfetto 对齐 `processCaptureRequest` 与 `processCaptureResult` 的配对耗时，并对比调小与调大 `maxBuffers` 的现象。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
