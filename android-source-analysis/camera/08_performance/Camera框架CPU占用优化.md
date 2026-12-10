# Camera 框架 CPU 占用优化（功能 08）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp`、`Camera3OutputStream.cpp`、`Camera3BufferManager.cpp`；App 侧 `frameworks/base/core/java/android/hardware/camera2/`、`frameworks/base/media/java/android/media/ImageReader.java`、`MediaCodec.java`、`MediaRecorder.java`；显示侧 `SurfaceView.java`、`TextureView.java`。
> 一句话摘要：Camera 的 CPU 开销大头通常不在 `cameraserver`，而在 **App 侧的格式转换、拷贝、软件编码与过高帧率**；优化顺序应是「先测分段、再砍拷贝、最后调请求与 buffer」，而不是盲目改 HAL 或加线程。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

「Camera 框架 CPU 占用优化」指的是：在不改变业务效果的前提下，降低 **应用进程 + cameraserver + 相机 HAL** 为每一帧付出的 CPU 时间，降低整机功耗与发热，同时避免因 CPU 抢占导致的掉帧、预览卡顿、录像花屏。

它覆盖四段成本：

1. **采集段**：HAL 驱动、ISP、3A 算法（厂商实现，CPU/GPU/DSP 混合）。
2. **框架段**：`cameraserver` 的 Binder 往返、元数据解析、buffer 记账与投递。
3. **应用段**：格式转换、分辨率缩放、渲染、编码、算法。
4. **系统段**：日志、trace、调度、内存回收。

优化前必须先回答「哪一段占得多」，否则容易把 HAL 的锅甩给 App，或反之。

### 1.2 为什么（Why）——6 个设计要点

1. **框架本身很薄，别先怀疑它**：`Camera3Device::capture`（`Camera3Device.cpp:755`）只做请求转换与入队；`Camera3OutputStream::queueBufferToConsumer`（`Camera3OutputStream.cpp:341-345`）只调一次 `queueBuffer`。真正耗 CPU 的是像素处理，不在这些记账函数里。
2. **拷贝是最大的隐形税**：Camera 链路默认零拷贝（gralloc buffer 从 HAL 直接到消费者）。一旦 App 把 `YUV_420_888` 读出来转 RGB、缩放、再上传纹理，就多出 2-3 次全帧遍历。分辨率 1920×1080、30fps 时，每帧约 207 万像素的软件转换很容易成为主热点。
3. **请求频率是线性乘数**：`setRepeatingRequest`（`CameraCaptureSession.java:601`）每帧触发一次完整采集与回调。在同样处理路径下，30fps 与 60fps 的每帧工作量相同、单位时间成本近似 1:2；业务不需要高帧率时降帧是性价比最高的优化。
4. **buffer 数量影响的是等待，不是 CPU**：`ImageReader` 的 `maxImages`（Builder 默认 1，`ImageReader.java:928`）太小会让生产者阻塞，表现为掉帧；太大增加内存与延迟。它不直接增加 CPU，但会改变流水线是否顺畅。
5. **编码器可硬件卸载**：`MediaCodec.createInputSurface`（`MediaCodec.java:2308`）让相机帧直接进硬件编码器，App 不读像素；`MediaRecorder.getSurface`（`MediaRecorder.java:221`）同理。用 Surface 输入比 YUV 软件编码省一个数量级的 CPU。
6. **日志与 trace 在现场很贵**：每帧 `Log.d` 会走 logd、格式化字符串、唤醒 CPU；`atrace` 全量开启也会增加开销。`Camera3Device.cpp:3210` 的 `ATRACE_ASYNC_BEGIN("frame capture", ...)` 是调试利器，但量产应关闭或限流。

### 1.3 怎么做（How）

一句话：**先建立分段基线（App / cameraserver / HAL 各自 CPU% 与每帧成本）→ 判断热点在采集、框架还是应用 → 优先消除全帧拷贝与软件转换 → 再降请求频率/分辨率/日志 → 最后才考虑框架或 HAL 定制**。第 2 章给出可操作的测量与优化点，第 3 章给决策流程。

### 1.4 CPU 成本分解图

```mermaid
graph TD
    F["一帧总 CPU 成本"]
    F --> H["HAL 采集与 3A"]
    F --> S["cameraserver 框架"]
    F --> A["App 处理"]
    F --> Y["系统开销"]
    H --> H1["驱动与 ISP"]
    H --> H2["3A 算法"]
    S --> S1["Binder 请求与结果"]
    S --> S2["元数据解析"]
    S --> S3["buffer 记账与投递"]
    A --> A1["格式转换"]
    A --> A2["缩放与渲染"]
    A --> A3["软件编码"]
    Y --> Y1["日志与 trace"]
    Y --> Y2["调度与内存回收"]
```

**评述**：优化前先在图上的六个叶子节点里找「谁最大」。经验上，车机倒车影像/预览类业务的最大头是 `A1 格式转换` 与 `A2 渲染`；DVR 录像类最大头是 `A3 软件编码`（若没用 Surface 输入）；`cameraserver` 的记账开销通常远小于像素处理。

### 1.5 常见误区校正

| 常见说法 | 实测口径 | 依据 |
|---|---|---|
| 「CPU 高一定是相机 HAL 写得差」 | 先看 App 进程 CPU；预览用 YUV 转 RGB 的 App 往往比 HAL 高 | 成本分解图 + 分段测量 |
| 「多开线程就能降 CPU」 | 多线程只改变并行度，不减少总工作量；还可能增加调度与锁开销 | 第 2.6 节 |
| 「buffer 越多越流畅」 | buffer 多吸收抖动但增加延迟与内存；低延迟场景反而要少 | `ImageReader.java:928` |
| 「用 TextureView 比 SurfaceView 好」 | TextureView 多一次 GPU 合成与纹理路径，通常更费 | `TextureView.java:848`、`SurfaceView.java:302` |

---

## 2. 核心代码剖析

### 2.1 知识点一：先测量，再优化——分段与指标

**要测什么**：

| 指标 | 命令/入口 | 说明 |
|---|---|---|
| 进程 CPU% | `top -H -p <pid>` / `pidstat -t -p <pid> 1` | 按线程看，找出热点线程 |
| 每帧 CPU 成本 | `(utime+stime) 增量 / 帧数` | 读 `/proc/<pid>/stat` 或 `task/<tid>/stat` |
| 框架状态 | `adb shell dumpsys media.camera -v 1` | 服务名见 `CameraService.h:101` 的 `media.camera` |
| 请求/流状态 | `dumpsys media.camera` 中的 stream / in-flight 段 | 看是否堆积 |
| 帧耗时 | `atrace -a cameraserver camera` | `frame capture` 异步切片见 `Camera3Device.cpp:3210` |
| 渲染耗时 | `dumpsys gfxinfo <包名>` | 看 App 主线程与 RenderThread |

```bash
# 1. 找相机相关进程
adb shell ps -A | grep -E "camera|cameraserver"

# 2. 按线程看 CPU（采样 5 秒）
adb shell top -H -p $(adb shell pidof cameraserver) -n 5 -d 1

# 3. 抓 camera 分类的 atrace（5 秒）
adb shell atrace -t 5 -a cameraserver camera -o /data/local/tmp/cam.atrace
adb pull /data/local/tmp/cam.atrace

# 4. 看框架内部流与请求
adb shell dumpsys media.camera -v 1
```

**为什么先测**：`Camera3Device::RequestThread::threadLoop`（`Camera3Device.cpp:3403`）里既有等待也有提交；`sendRequestsBatch`（`:3202`）的耗时只是框架段的一小部分。不分段就改代码，容易优化了 1% 的路径，却放过 80% 的拷贝。

**表：分段判断法**

| 现象 | 更可能的热点 | 先查 |
|---|---|---|
| App 进程 CPU 高、cameraserver 低 | 格式转换/渲染/编码 | `ImageReader` 回调、`onDrawFrame`、`MediaCodec` |
| cameraserver CPU 高 | 元数据/日志/大量小请求 | `dumpsys media.camera`、trace、日志开关 |
| HAL 线程 CPU 高 | ISP/3A/驱动 | 厂商 trace、降分辨率/帧率对比 |
| 三者都不高但掉帧 | 等待/锁/调度 | fence、buffer 数、线程优先级 |

### 2.2 知识点二：预览路径——PRIVATE + SurfaceView 是默认最优

```java
// frameworks/base/core/java/android/view/SurfaceView.java 行 302 已实测
public SurfaceHolder getHolder() { ... }

// frameworks/base/core/java/android/view/SurfaceView.java 行 638 已实测
public void setZOrderMediaOverlay(boolean isMediaOverlay) { ... }
```

```java
// frameworks/base/core/java/android/view/TextureView.java 行 848 已实测
public void setSurfaceTexture(@NonNull SurfaceTexture surfaceTexture) { ... }
```

**这段在做什么**：`SurfaceView` 的 `getHolder().getSurface()` 直接给出一个 BufferQueue 生产者 Surface，相机帧进入后由 SurfaceFlinger 合成；`TextureView` 则把内容先合成到纹理，再由 App 的 View 体系绘制。

**为什么 SurfaceView 更省**：`SurfaceView` 路径不经过 App 的 GPU 纹理采样与再绘制；`TextureView` 多一层 `SurfaceTexture` → 纹理 → RenderThread 绘制。对全屏预览/倒车影像，优先 `SurfaceView`。

**格式选择**：

```java
// frameworks/base/core/java/android/hardware/camera2/CameraDevice.java 行 78 已实测
public static final int TEMPLATE_PREVIEW = 1;
```

- 预览输出用 `ImageFormat.PRIVATE`，让 HAL 直接产出显示/编码可用的不透明格式。
- 只有需要读像素（算法、DVR 水印）时才用 `YUV_420_888`，并尽量把处理放到 GPU/DSP。
- 分辨率按 `StreamConfigurationMap.getOutputSizes`（`StreamConfigurationMap.java:670`）选「够用且最小」的一档。

```mermaid
flowchart LR
    CAM["Camera HAL"]
    PV["PRIVATE 输出"]
    SV["SurfaceView"]
    SF["SurfaceFlinger"]
    TV["TextureView"]
    RT["RenderThread 纹理绘制"]
    CAM -->|零拷贝| PV
    PV --> SV --> SF
    PV --> TV --> RT
```

**评述**：同样的相机输出，走 `SurfaceView` 少一次 App 侧绘制；走 `TextureView` 多一次纹理采样。除非需要 View 动画/圆角/变换，否则不要为了「方便」选 `TextureView`。

### 2.3 知识点三：ImageReader——maxImages 与及时 close

```java
// frameworks/base/media/java/android/media/ImageReader.java 行 928 已实测
private int mMaxImages = 1;   // Builder 默认值

// frameworks/base/media/java/android/media/ImageReader.java 行 137 已实测
public static @NonNull ImageReader newInstance(int width, int height, int format, int maxImages)

// frameworks/base/media/java/android/media/ImageReader.java 行 506 已实测
public Image acquireLatestImage() { ... }

// frameworks/base/media/java/android/media/Image.java 行 392 已实测
public abstract void close();
```

**这段在做什么**：`ImageReader` 是 BufferQueue 的消费者。`maxImages` 决定它最多同时持有多少帧；`acquireLatestImage` 取最新帧并丢弃更旧的；`Image.close()` 把 buffer 还给队列。

**为什么它影响 CPU**：
- 不 `close()`：buffer 不还，几帧后生产者阻塞，相机请求线程超时（`Camera3Stream.cpp:682`），表现为掉帧/卡顿，CPU 可能因重试反而升高。
- `maxImages` 太小：消费者稍慢就阻塞生产者。
- `maxImages` 太大：内存增加、端到端延迟增加；不会直接增加 CPU，但会让「积压帧」被处理，浪费算力。

**估算公式**：

```
maxImages ≈ ceil(单帧处理时间 ms × 目标帧率 fps / 1000) + 1
```

例如单帧处理 20ms、30fps：`ceil(0.6)+1 = 2`。若处理 50ms、30fps：`ceil(1.5)+1 = 3`。

**回调线程**：`setOnImageAvailableListener`（`ImageReader.java:683`）默认在调用者指定的 Handler 线程执行；不要在这个线程做重活，交给工作线程并尽快 `close()`。

### 2.4 知识点四：编码路径——Surface 输入 vs 软件编码

```java
// frameworks/base/media/java/android/media/MediaCodec.java 行 2308 已实测
public native final Surface createInputSurface();

// frameworks/base/media/java/android/media/MediaCodec.java 行 2126 已实测
public void configure(MediaFormat format, Surface surface, MediaCrypto crypto, int flags)
```

```java
// frameworks/base/media/java/android/media/MediaRecorder.java 行 221 已实测
public native Surface getSurface();
```

**这段在做什么**：`MediaCodec.createInputSurface()` 返回一个编码器输入 Surface，把它作为相机会话的输出之一；相机帧直接进硬件编码器，App 不读像素。`MediaRecorder.getSurface()` 是同一思路的高层封装。

**为什么省 CPU**：软件编码需要 App 把 YUV 读出来、喂给编码器、管理码率与关键帧；Surface 输入由 HAL/Codec 内部完成，CPU 只参与控制面。

```mermaid
graph LR
    CAM["Camera HAL"]
    YUV["YUV_420_888 到 App"]
    SW["软件编码 遍历像素"]
    SURF["编码器输入 Surface"]
    HW["硬件编码器"]
    CAM -->|方案 A 读像素| YUV --> SW
    CAM -->|方案 B Surface 输入| SURF --> HW
```

**选择建议**：

| 场景 | 推荐 | 原因 |
|---|---|---|
| 普通录像/DVR | `MediaRecorder.getSurface` 或 `MediaCodec.createInputSurface` | 零拷贝、硬件编码 |
| 需要每帧算法（水印/识别） | YUV 取帧 → 算法 → 再送编码器 | 必须读像素，但算法后尽量回 GPU |
| 直播/低延迟 | Surface 输入 + 低 B 帧/短 GOP | 减少编码与排队延迟 |

### 2.5 知识点五：请求频率、分辨率与日志——三个线性乘数

```java
// frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java 行 601 已实测
public abstract int setRepeatingRequest(@NonNull CaptureRequest request,
        @Nullable CaptureCallback listener, @Nullable Handler handler);

// frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java 行 790 已实测
public abstract void stopRepeating() throws CameraAccessException;
```

**三个乘数**：

1. **帧率**：`setRepeatingRequest` 每帧一次采集与回调。业务只需 15fps 时不要跑 30fps。
2. **分辨率**：像素数按面积增长。1280×720 → 1920×1080 是 2.25 倍像素；软件转换/编码成本近似同比例。
3. **日志**：每帧 `Log.d`/`ALOGV` 的格式化与 logd 写入是固定开销，帧率越高越明显。

**后台必须停流**：页面不可见时调 `stopRepeating()`（`:790`），必要时关闭 session/device；不要靠「把预览 Surface 设为不可见」让相机空转。

```mermaid
flowchart TD
    A["业务需要多少 fps"] --> B{"能否降到 15 或 30"}
    B -->|能| C["setRepeatingRequest 用低帧率"]
    B -->|不能| D["保持帧率"]
    C --> E["选择最小够用分辨率"]
    D --> E
    E --> F{"需要读像素吗"}
    F -->|否| G["PRIVATE 与 Surface 输出"]
    F -->|是| H["YUV 取帧 但避免软件转换"]
    G --> I["关闭逐帧日志"]
    H --> I
```

### 2.6 知识点六：线程模型——别在相机回调线程做重活

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp 行 3403-3419 已实测（节选）
bool Camera3Device::RequestThread::threadLoop() {
    ATRACE_CALL();
    if (waitIfPaused()) {
        return true;
    }
    waitForNextRequestBatch();                 // 行 3416：等下一批请求
    if (mNextRequests.size() == 0) {
        return true;
    }
    // ...
}
```

**这段在做什么**：`cameraserver` 侧有独立的 `RequestThread` 负责把请求批量送给 HAL（`sendRequestsBatch`，`:3202`）。App 侧的 `CameraCaptureSession.CaptureCallback`、`CameraDevice.StateCallback`、`ImageReader.OnImageAvailableListener` 也都运行在 Binder/Handler 线程上。

**为什么不能在回调里做重活**：
- 相机回调线程被占住，后续结果会排队，表现为掉帧/延迟增加。
- 在 Binder 线程做长耗时操作可能触发 ANR/ watchdog（系统侧）。
- 正确做法：回调里只做「取帧/拷贝必要元数据」，把处理丢给独立工作线程或线程池。

**线程建议表**：

| 回调 | 默认线程 | 建议 |
|---|---|---|
| `StateCallback` | 调用 `openCamera` 时给的 Handler | 只做状态切换，不做初始化重活 |
| `CaptureCallback` | 调用 `setRepeatingRequest` 时给的 Handler | 只读元数据，转交工作线程 |
| `OnImageAvailableListener` | 指定 Handler | 取 Image 后尽快 `close()`，处理异步化 |
| `MediaCodec.Callback` | 指定 Handler | 不做阻塞 I/O |

### 2.7 知识点七：框架侧可调项——批处理、buffer 与重配置

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3Device.h 行 995-1001 已实测
RequestList        mRequestQueue;        // 行 995：普通请求队列
RequestList        mRepeatingRequests;   // 行 996：重复请求
Vector<NextRequest> mNextRequests;       // 行 1001：准备下发给 HAL 的批次
```

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp 行 3202 已实测
bool Camera3Device::RequestThread::sendRequestsBatch() { ... }
```

**框架侧可调项**：

| 项 | 位置 | 影响 | 建议 |
|---|---|---|---|
| 请求批处理 | `sendRequestsBatch`（`:3202`） | 减少 HAL 调用次数 | 高速录像/HFR 场景收益明显 |
| 流重配置 | `configureStreams`（`:1322`） | 重配置会停流、重建 buffer | 避免运行时频繁切分辨率 |
| HAL buffer 管理 | `mUseHalBufManager`（`Camera3Device.h:479`） | 影响 buffer 分配与等待 | 由 HAL 能力决定，不要硬开 |
| 流 buffer 数 | `configureStreams` 的 `maxBuffers` | 等待 vs 内存/延迟 | 低延迟少给，抗抖动多给 |

**注意**：这些是系统侧改动，影响所有 App，必须有属性开关与回归；普通应用优化不应先动这里。

---

## 3. 执行流程（优化决策 Mermaid 图）

```mermaid
flowchart TD
    S["发现 CPU 高或掉帧"] --> M["分段测量"]
    M --> Q1{"App 进程 CPU 高吗"}
    Q1 -->|是| A["查格式转换 渲染 编码"]
    Q1 -->|否| Q2{"cameraserver CPU 高吗"}
    Q2 -->|是| B["查日志 请求量 元数据"]
    Q2 -->|否| Q3{"HAL 线程 CPU 高吗"}
    Q3 -->|是| C["降分辨率 帧率 对比"]
    Q3 -->|否| D["查等待 锁 调度 fence"]
    A --> A1["改 PRIVATE 与 SurfaceView"]
    A --> A2["Surface 输入硬件编码"]
    A --> A3["避免 YUV 软件转 RGB"]
    B --> B1["关逐帧日志 降请求频率"]
    C --> C1["评估 3A 与 ISP 配置"]
    D --> D1["调 buffer 数与线程优先级"]
    A1 --> V["复测同一口径"]
    A2 --> V
    A3 --> V
    B1 --> V
    C1 --> V
    D1 --> V
    V --> R{"达到目标吗"}
    R -->|否| M
    R -->|是| DONE["固化配置与回归"]
```

**优化顺序**（按投入产出比）：

1. 关日志、降帧率、降分辨率（改配置，零风险）。
2. 预览改 `PRIVATE` + `SurfaceView`（改 App，低风险）。
3. 录像改 Surface 输入（改 App，中风险，需验证编码兼容）。
4. 算法从 CPU 移到 GPU/DSP（改算法，中高风险）。
5. 框架/HAL 定制（系统级，高风险，最后做）。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 如何定位 Camera 预览 CPU 高是 App 还是 HAL 的问题？
**常考厂商**：小米 / OPPO / 比亚迪
**考点**：分段测量
**答案**：
- 先 `top -H -p <app pid>` 与 `top -H -p <cameraserver pid>` 对比。
- App 高：查 `ImageReader` 回调、`onDrawFrame`、格式转换、`MediaCodec`。
- cameraserver 高：查 `dumpsys media.camera` 的流/请求量、日志开关、元数据解析。
- HAL 高：降分辨率/帧率做 A/B，观察 HAL 线程 CPU 是否同比下降。
- **加分项**：`atrace -a cameraserver camera` 的 `frame capture` 切片（`Camera3Device.cpp:3210`）能看出请求到结果的耗时分布。

### Q2. 为什么预览建议用 SurfaceView 而不是 TextureView？
**常考厂商**：华为 / 荣耀 / 理想
**考点**：渲染路径
**答案**：
- `SurfaceView.getHolder()`（`SurfaceView.java:302`）直接拿到 BufferQueue Surface，帧由 SurfaceFlinger 合成。
- `TextureView.setSurfaceTexture`（`TextureView.java:848`）多一层 SurfaceTexture → 纹理 → RenderThread 绘制。
- 全屏预览/倒车影像优先 SurfaceView；需要 View 变换/圆角时再考虑 TextureView。
- **追问**：SurfaceView 的 z-order 与透明背景需要注意 `setZOrderMediaOverlay`（`:638`）。

### Q3. ImageReader 的 maxImages 怎么定？太小/太大会怎样？
**常考厂商**：OPPO / vivo / 大疆
**考点**：buffer 与背压
**答案**：
- 默认 Builder 是 1（`ImageReader.java:928`）。
- 估算：`ceil(单帧处理时间 × 帧率 / 1000) + 1`。
- 太小：消费者稍慢就阻塞生产者，`Camera3Stream::getBuffer` 超时（`Camera3Stream.cpp:682`）。
- 太大：内存与延迟增加，可能处理过期帧浪费 CPU。
- **加分项**：`acquireLatestImage`（`ImageReader.java:506`）适合预览，`acquireNextImage` 保序适合算法。

### Q4. 录像怎么做到几乎不占 App CPU？
**常考厂商**：字节 / 快手 / 车厂
**考点**：Surface 输入
**答案**：
- 用 `MediaRecorder.getSurface()`（`MediaRecorder.java:221`）或 `MediaCodec.createInputSurface()`（`MediaCodec.java:2308`）作为相机会话输出。
- 相机帧直接进硬件编码器，App 不读像素、不做 YUV 转换。
- 需要水印/算法时，才把帧拉到 GPU 处理后再送编码器。
- **追问**：Surface 输入的 buffer 由编码器管理，注意编码器重启时重建会话。

### Q5. 为什么每帧打 Log 会明显增加 CPU？
**常考厂商**：美团 / 阿里 / 腾讯
**考点**：日志成本
**答案**：
- 字符串格式化、logd Binder/socket 写入、唤醒 CPU 都是固定开销。
- 帧率越高、日志字段越多，成本线性增长；在低端车机 SoC 上更明显。
- 用 `if (DEBUG)` 或属性开关包住；量产关闭 `ALOGV`/`Log.v`。
- **加分项**：`Camera3Device.cpp:3210` 的 atrace 也是开销，调试后要关。

### Q6. 为什么「多开线程」不一定降 CPU？
**常考厂商**：华为 / 字节 / 大疆
**考点**：并行度 vs 总工作量
**答案**：
- 多线程只把同一份工作拆到多核，总 CPU 时间不减少，反而增加调度、锁、缓存失效。
- 若热点是单帧串行转换，拆线程可能因内存带宽争抢更慢。
- 正确顺序：先减少工作量（降分辨率/帧率/拷贝），再考虑并行。
- **追问**：相机回调线程本身是 Binder/Handler 线程，重活应移到工作线程，但不是「越多越好」。

### Q7. YUV_420_888 转 RGB 怎么优化？
**常考厂商**：大疆 / 比亚迪 / 海康
**考点**：像素处理
**答案**：
- 优先不转：预览用 PRIVATE，算法尽量在 YUV 域做。
- 必须转时用 GPU shader 或 NEON/汇编，避免逐像素 Java。
- 用 `rowStride`/`pixelStride` 正确寻址，避免额外打包拷贝。
- **加分项**：先降分辨率再转，成本按面积下降。

### Q8. 相机后台空转为什么会耗电？怎么停？
**常考厂商**：小米 / OPPO / 车厂
**考点**：生命周期
**答案**：
- `setRepeatingRequest`（`CameraCaptureSession.java:601`）会持续采集、回调、合成。
- 页面不可见时调 `stopRepeating()`（`:790`），必要时关闭 session 与 device。
- 用 `onPause`/`onStop` 或 Lifecycle 统一收口，避免多个页面互相覆盖状态。
- **追问**：只是把 Surface 设成不可见，相机仍在跑，CPU/功耗不会降。

### Q9. 为什么降低分辨率能显著降 CPU？
**常考厂商**：荣耀 / vivo / 理想
**考点**：像素面积
**答案**：
- 成本与像素数近似成正比；1280×720 → 1920×1080 是 2.25 倍。
- 转换、缩放、编码、算法都按面积增长。
- 用 `StreamConfigurationMap.getOutputSizes`（`StreamConfigurationMap.java:670`）选最小够用档。
- **加分项**：高分辨率只用于拍照瞬间，预览用低分辨率。

### Q10. 系统侧优化 Camera CPU 有哪些低风险手段？
**常考厂商**：联发科 / 高通 / 车厂
**考点**：框架与 HAL
**答案**：
- 减少逐帧日志与 trace，保留错误日志。
- 避免运行时频繁 `configureStreams`（`Camera3Device.cpp:1322`），切分辨率会重建流。
- 合理设置流 buffer 数与 HAL buffer manager（`Camera3Device.h:479`）。
- 批处理请求（`sendRequestsBatch`，`:3202`）适合高速录像。
- **追问**：系统级改动影响所有 App，必须有属性开关与回归测试。

---

## 5. 新手阅读指引

#### 第 1 步：建立成本模型
- **读什么**：本文 1.4 的成本分解图；`Camera3Device.cpp` 行 755、`Camera3OutputStream.cpp` 行 341。
- **为什么读**：先知道框架只做记账，才不会一上来就改 cameraserver。
- **答案要点**：四段成本；框架段通常最薄；像素处理才是大头。
- **自测问题**：预览 1080p30 与 720p30，哪一段成本下降最明显？

#### 第 2 步：学会分段测量
- **读什么**：本文 2.1 的命令表；`CameraService.h:101` 的服务名。
- **为什么读**：没有基线就没有优化。
- **答案要点**：`top -H` 看线程、`dumpsys media.camera` 看流、`atrace` 看帧切片。
- **自测问题**：App CPU 高但 cameraserver 低，应先查哪里？

#### 第 3 步：改预览与取帧路径
- **读什么**：`SurfaceView.java:302`、`TextureView.java:848`、`ImageReader.java:137/506/928`。
- **为什么读**：这是 App 侧收益最大的两处。
- **答案要点**：PRIVATE + SurfaceView；ImageReader 及时 close、maxImages 合理。
- **自测问题**：`maxImages=1`、处理 50ms、30fps 会发生什么？

#### 第 4 步：改编码路径并复测
- **读什么**：`MediaCodec.java:2308`、`MediaRecorder.java:221`。
- **为什么读**：录像类业务的最大 CPU 节省点。
- **答案要点**：Surface 输入零拷贝；需要算法时才读 YUV。
- **自测问题**：Surface 输入方案下，App 还能拿到每帧做水印吗？

**动手验证命令**：

```bash
adb shell dumpsys media.camera -v 1
adb shell top -H -p $(adb shell pidof cameraserver) -n 3 -d 1
adb shell atrace -t 3 -a cameraserver camera
adb shell dumpsys gfxinfo <包名>
```

---

## 6. 边界说明

**深入分析**：

- App 侧格式/分辨率/编码路径的选择，是本文重点；所有 API 行号均已核实。
- 框架侧的请求线程与流配置，讲清可调项与影响，不展开厂商 HAL 内部实现。

**简要说明**：

- ISP/3A 的 CPU/GPU/DSP 分工由厂商实现决定，本文只给 A/B 验证方法。
- 调度器、cpufreq、thermal 策略属于系统性能域，不在本文展开。
- 具体 SoC 的硬件编码能力需查芯片手册，本文不写死编码规格。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Camera CPU 占用优化"]
    SELF --> APP["App 预览与取帧"]
    SELF --> CS["CameraService 请求与流"]
    SELF --> HAL["Camera HAL 采集"]
    SELF --> CODEC["MediaCodec 编码"]
    SELF --> GFX["SurfaceFlinger 合成"]
```

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| App 预览 | SurfaceView/TextureView、格式与分辨率 | `SurfaceView.java:302`、`TextureView.java:848` | 决定渲染路径与拷贝次数 |
| App 取帧 | ImageReader 回调、maxImages、close | `ImageReader.java:137/506/928` | 决定算法路径的 CPU |
| CameraService | 请求频率、流 buffer、批处理 | `Camera3Device.cpp:755/3202` | 决定框架段与等待 |
| Camera HAL | ISP/3A/格式转换 | 厂商实现 | 决定采集段成本 |
| 编码器 | Surface 输入、码率、GOP | `MediaCodec.java:2308` | 决定录像段成本 |
| 显示合成 | 预览上屏 | `Camera3OutputStream.cpp:341` | 决定是否多一次合成 |

**逐模块业务说明**：

- **App 预览**：选择 SurfaceView 与 PRIVATE 是「少一次绘制、少一次转换」的关键。
- **App 取帧**：ImageReader 的 buffer 管理决定算法路径是否阻塞；及时 close 是硬要求。
- **CameraService**：请求频率与流重配置影响全局；普通 App 不应依赖改它来省 CPU。
- **Camera HAL**：采集段成本由厂商决定，App 只能通过分辨率/帧率/格式间接影响。
- **编码器**：Surface 输入把像素处理卸载到硬件，是录像类业务的第一优化项。
- **显示合成**：预览帧最终要上屏，SurfaceView 路径避免 App 侧额外合成。

---

## 8. 教学专家补充

- **易错点一**：把「掉帧」等同于「CPU 不够」。很多掉帧是 buffer 等待/fence 未 signaled，CPU 反而空闲；先看 `dumpsys media.camera` 与 trace，不要盲目降分辨率。
- **易错点二**：只优化 HAL。App 的 YUV→RGB、逐帧 `Bitmap` 创建、全分辨率算法往往是更大的头。
- **易错点三**：忽略后台停流。页面不可见仍 `setRepeatingRequest`，CPU/功耗持续消耗。
- **调试入口**：`dumpsys media.camera -v 1`、`atrace -a cameraserver camera`、`dumpsys gfxinfo`、`top -H`。
- **量化口径**：优化前后必须用同一分辨率、同一帧率、同一场景、同一测量时长；报告「每帧 CPU ms」而不是只看瞬时 CPU%。
- **版本差异**：Android 13 的 Camera AIDL HAL 已进源码树，本基线仍走 HIDL 2.6；框架侧的请求/流对象语义一致。
- **衔接提示**：buffer 与 fence 细节见 `camera/07_dataflow/数据流与Buffer管理.md`；编码与录像 Demo 见 `camera/demos/06_encode/硬编码码流Demo.md`、`camera/demos/11_cpu_opt/Camera框架CPU占用优化Demo.md`。
- **一句话总结**：**先测后改，先砍拷贝后砍帧率，框架最后动。**

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
