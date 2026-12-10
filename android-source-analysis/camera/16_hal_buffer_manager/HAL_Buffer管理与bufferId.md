# HAL Buffer 管理与 bufferId（功能 16）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`hardware/interfaces/camera/device/3.2/types.hal`、`3.5/3.6/3.7/ICameraDeviceSession.hal`、`frameworks/av/services/camera/libcameraservice/device3/Camera3BufferManager.cpp`、`Camera3Stream.cpp`、`Camera3OutputStream.cpp`、`Camera3Device.cpp`。
> 一句话摘要：Camera 的 buffer 有「框架分配、HAL 借用」和「HAL 自己管理、框架只传 bufferId」两种模式；前者靠 `StreamBuffer.handle` 每帧传句柄，后者靠 `bufferId` + 首次 handle 建立映射，能显著降低 Binder 开销，但也把 buffer 泄漏、重复归还、超时的排查难度提高了一层。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Camera HAL3 的输出流最终都要落到 gralloc buffer 上。框架与 HAL 之间传递 buffer 的方式有两种：

| 模式 | 谁分配 buffer | 每帧传什么 | 典型版本 | 代码落点 |
|---|---|---|---|---|
| 框架管理（legacy） | CameraService 通过 BufferQueue 分配 | `StreamBuffer.handle` + fence | HAL3.2 之前/默认 | `Camera3OutputStream::getBufferLocked`（`Camera3OutputStream.cpp:259`） |
| HAL Buffer Manager | HAL 侧按 `maxBuffers` 自行管理 | `bufferId`，首次才带 handle | HAL3.4+，共享流/多分辨率流 | `Camera3BufferManager.cpp:38/245/342` |

这里的「HAL Buffer Manager」不是 Android Framework 的 `BufferQueue`，而是 **CameraService 内部的一个 buffer 协调器**：它把「同一组流共享的 buffer」登记起来，按 `maxBuffers` 控制借出数量，并在消费者释放后决定是否回收。它解决的是「多流共享同一块 gralloc 内存」与「HAL 一次要很多 buffer」的问题，不是替代 gralloc。

### 1.2 为什么（Why）——为什么要有 bufferId

1. **减少 Binder 传输量**：`native_handle` 是可变的 fd 数组，每帧都传会放大 Binder 开销；`bufferId` 是 64 位整数，稳定且可缓存。
2. **让 HAL 自己缓存映射**：HAL 第一次见到 `bufferId` 时拿到 handle，之后只凭 id 查自己的 map，避免重复 `importBuffer`。
3. **支持共享流**：同一组流（如预览 + 录像）可能共享同一块 buffer；用 id 做键比用 handle 做键更安全。
4. **支持多分辨率流**：`MultiResolutionImageReader` 让同一逻辑流在不同分辨率间切换，buffer 集合会变化，id 是稳定的协调键。
5. **明确所有权**：`StreamBuffer.buffer` 在「首次请求」必须非空、在「后续请求」必须为空、在「结果」必须为空（`types.hal:441-465`）。这条规则把「谁负责映射」写死了。

### 1.3 怎么做（How）

一句话：**HAL 在 `configureStreams` 回填 `HalStream.maxBuffers`；框架按这个数量准备 buffer；请求时框架把 `bufferId`（首次带 handle）填进 `StreamBuffer` 交给 HAL；HAL 用完通过 `processCaptureResult` 归还；框架在 `returnBuffer` 里根据是否共享/多分辨率决定回收到 `Camera3BufferManager` 还是直接还给 BufferQueue**。

### 1.4 两种模式总图

```mermaid
graph TD
    APP["App Surface 或 ImageReader"]
    BQ["BufferQueue"]
    OUT["Camera3OutputStream"]
    BM["Camera3BufferManager 共享池"]
    HAL["Camera HAL"]
    APP --> BQ
    BQ -->|dequeue| OUT
    OUT -->|普通流| HAL
    OUT -->|共享流 多分辨率| BM
    BM -->|bufferId 与 handle| HAL
    HAL -->|processCaptureResult| OUT
    OUT -->|queueBufferToConsumer| BQ
```

**评述**：普通流走 `BufferQueue`；共享流/多分辨率流先经过 `Camera3BufferManager`，由它决定「这块 buffer 能不能给另一条流复用」。两条路最终都把 buffer 交给消费者，区别只在「谁持有空闲 buffer 的账本」。

---

## 2. 核心代码剖析

### 2.1 知识点一：StreamBuffer 的字段与空值规则

```cpp
// hardware/interfaces/camera/device/3.2/types.hal 行 428-465 实测（节选）
struct StreamBuffer {
    int32_t streamId;          // 行 434：属于哪条流
    uint64_t bufferId;         // 行 448：流内唯一编号
    handle buffer;             // 行 465：gralloc handle
    // 行 441-446：首次请求必须给 handle；后续请求 handle 必须为空
    // 行 460-463：结果里 handle 必须为空，客户端用 frameNumber + streamId 识别
};
```

**这段在做什么**：`bufferId` 与 `buffer` 是一对「逻辑 id / 物理句柄」。HAL 第一次收到某个 id 时，必须用 handle 建立映射；之后只认 id。结果方向不允许再带 handle，因为客户端已经知道这块 buffer 是谁。

**为什么这么设计**：`native_handle` 里可能有多个 fd，跨进程传递成本高；`bufferId` 是纯整数，HAL 可以长期缓存。把「首次带 handle、后续为空」写成契约，框架和 HAL 都能做一致性检查。

| 场景 | `bufferId` | `buffer` | 含义 |
|---|---|---|---|
| 首次请求 | 非 0 | 非空 | HAL 建立 id→handle 映射 |
| 后续请求 | 非 0 | 必须为空 | HAL 查自己的 map |
| 结果 | 原 id | 必须为空 | 客户端按 frameNumber+streamId 识别 |
| 错误/取消 | 可为 0 | 可为空 | 不参与映射 |

### 2.2 知识点二：BufferCache 是「id 缓存」的显式表达

```cpp
// hardware/interfaces/camera/device/3.2/types.hal 行 978-998 实测
struct BufferCache {
    int32_t streamId;   // 行 992：属于哪条流
    uint64_t bufferId;  // 行 997：要移除的缓存 id
};
```

**这段在做什么**：`processCaptureRequest` 的 `cachesToRemove` 参数就是 `BufferCache` 列表。框架不再复用的 buffer，会通过它通知 HAL「把这个 id 的映射删掉」。

**为什么重要**：如果不删，HAL 侧的 id→handle map 会一直增长，最终 fd 泄漏。buffer 泄漏排查时，除了看 `dumpsys media.camera` 的 stream 统计，还要看 HAL 是否处理了 `cachesToRemove`。

### 2.3 知识点三：Camera3BufferManager 的注册、借出与释放

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3BufferManager.cpp 行 32-342 实测（节选）
Camera3BufferManager::Camera3BufferManager() { ... }                    // 行 32
status_t Camera3BufferManager::registerStream(wp<Camera3OutputStream>& stream, ...) // 行 38
status_t Camera3BufferManager::getBufferForStream(int streamId, int streamSetId,
        bool isMultiRes, sp<GraphicBuffer>* gb, int* fenceFd, bool noFreeBufferAtConsumer) // 行 245
status_t Camera3BufferManager::onBufferReleased(int streamId, int streamSetId,
        bool isMultiRes, bool* shouldFreeBuffer)                        // 行 342
```

**这段在做什么**：`Camera3OutputStream` 在配置阶段把自己注册到 manager（`Camera3OutputStream.cpp:814-831`），并置 `mUseBufferManager=true`；请求阶段通过 `getBufferForStream`（`:852-854`）借 buffer；消费者释放后，manager 的 `onBufferReleased` 决定「这块 buffer 是回收还是继续留给别的流」。

**为什么用 `streamSetId` + `isMultiRes` 做键**：同一组流共享 buffer，必须按「流集合」记账；多分辨率流还要区分「同一逻辑流的不同分辨率实例」，否则会把不同尺寸的 buffer 错配。

**关键约束**：`maxAllowedBufferCount` 是硬上限；超过就返回 `TIMED_OUT`，`Camera3OutputStream` 在 `:943` 把超时转成请求失败。**buffer 数量不是越多越好**，它直接决定内存与超时行为。

### 2.4 知识点四：普通流与共享流的归还路径不同

```cpp
// frameworks/av/services/camera/libcameraservice/device3/Camera3OutputStream.cpp 行 259-280 / 341-347 实测
status_t Camera3OutputStream::getBufferLocked(camera_stream_buffer *buffer, ...) {
    res = getBufferLockedCommon(&anb, &fenceFd);   // 行 267
    handoutBufferLocked(*buffer, &(anb->handle), fenceFd, -1, ...); // 行 276
}
status_t Camera3OutputStream::queueBufferToConsumer(sp<ANativeWindow>& consumer, ...) {
    return consumer->queueBuffer(consumer.get(), buffer, anwReleaseFence); // 行 344
}
```

**这段在做什么**：普通流从 `ANativeWindow` dequeue 一块 buffer，把 handle 与 acquire fence 交给 HAL；HAL 归还后，`returnBufferCheckedLocked`（`:439`）走 `queueBufferToConsumer` 把 buffer 投给消费者。共享流则在 `:491` 走 `mBufferManager` 的回收判断。

**为什么普通流不经过 manager**：普通流是「一条流一个 BufferQueue」，buffer 归属清晰；manager 只为「多流共享/多分辨率」这种需要跨流协调的场景存在。**不要把所有流都强行开 manager**，它增加锁与记账开销。

### 2.5 知识点五：HAL 侧 import 骨架

```cpp
// HAL 侧示意：按 bufferId 缓存 native_handle，首次 import，后续查表
struct BufferEntry {
    buffer_handle_t handle = nullptr;
    uint64_t bufferId = 0;
};
std::unordered_map<uint64_t, BufferEntry> gBufferMap;

status_t importIfNeeded(const StreamBuffer& sb) {
    if (sb.buffer != nullptr) {                       // 首次：必须建立映射
        buffer_handle_t h = nullptr;
        if (native_handle_create_from(&h, sb.buffer) != 0) return -EINVAL;
        gBufferMap[sb.bufferId] = {h, sb.bufferId};
        return OK;
    }
    auto it = gBufferMap.find(sb.bufferId);           // 后续：只查表
    return it == gBufferMap.end() ? -ENOENT : OK;
}

void onCachesToRemove(const std::vector<BufferCache>& caches) {
    for (const auto& c : caches) {
        auto it = gBufferMap.find(c.bufferId);
        if (it != gBufferMap.end()) {
            native_handle_close(it->second.handle);
            native_handle_delete(it->second.handle);
            gBufferMap.erase(it);                     // 必须删，否则 fd 泄漏
        }
    }
}
```

**这段在做什么**：HAL 用 `bufferId` 做键缓存 handle；首次 import，后续查表；收到 `BufferCache` 时释放并删除映射。

**为什么不能用 handle 做键**：handle 的 fd 值可能复用，且跨进程指针不稳定；`bufferId` 是框架保证的稳定键。**HAL 必须在 `close` 时清空整张 map**，否则相机反复开关会累积 fd。

### 2.6 知识点六：超时、泄漏、重复归还的排查

| 现象 | 可能原因 | 排查入口 | 处理 |
|---|---|---|---|
| `getBuffer` 超时 | 消费者不 release / maxBuffers 太小 / HAL 不归还 | `Camera3Stream::getBuffer` 超时日志（`Camera3Stream.cpp:682`）、`dumpsys media.camera` | 增大 buffer 数、查消费者、查 HAL 归还 |
| fd 泄漏 | `cachesToRemove` 未处理 / `close` 未清 map | `lsof`/`/proc/<pid>/fd`、`dumpsys media.camera` | HAL 删映射、框架发 cache |
| 同一 buffer 被两次归还 | HAL 重复 `processCaptureResult` / 流 id 错 | `Camera3Stream::returnBuffer` 的 `isOutstandingBuffer` 检查 | 修 HAL、加断言 |
| 画面撕裂 | 归还后仍被 HAL 写 / fence 没等 | acquire/release fence 日志 | 检查 fence 方向 |
| 多分辨率切换花屏 | `streamSetId`/`isMultiRes` 配错 | `Camera3BufferManager` 日志 | 修 session 配置 |

**结论**：buffer 问题优先看三处：`dumpsys media.camera` 的 stream 统计、`Camera3Stream` 的超时/未归还日志、HAL 的 id→handle map 是否随 `cachesToRemove` 收缩。

### 2.7 知识点七：buffer 数量怎么估算

`HalStream.maxBuffers` 不是拍脑袋写的，它至少要覆盖「HAL 在飞 + 消费者排队 + 安全余量」三段：

```text
maxBuffers >= HAL 在飞帧数 + 消费者队列深度 + 安全余量
```

| 场景 | HAL 在飞 | 消费者队列 | 建议 maxBuffers | 说明 |
|---|---|---|---|---|
| 1080p 预览 | 2-3 | 2 | 4-5 | 预览消费者是 SurfaceFlinger，通常 2 槽 |
| 1080p 录像 | 2-3 | 2-3（编码器） | 5-6 | 编码器慢时要留余量 |
| 4K 录像 | 3-4 | 3 | 6-8 | 带宽与内存都更高 |
| 拍照 JPEG | 1-2 | 1 | 3-4 | BLOB 流不需要太深 |
| 双路并发 | 每路 2-3 | 每路 2 | 每路 4-6 | 还要看总内存与带宽 |

**怎么验证**：

1. 用 `dumpsys media.camera` 看每条流的 `max_buffers` 与实际借出数；
2. 用 `Camera3BufferManager` 的 dump（`Camera3BufferManager.cpp:454`）看 `handoutBufferCountMap` 是否长期贴近上限；
3. 用 `logcat -s Camera3Stream` 看是否出现 `wait for output buffer return timed out`（`Camera3Stream.cpp:682`）；
4. 把消费者换成最慢的真实场景（编码器/低端 GPU）压测 30 分钟。

**调大不一定好**：buffer 越多，端到端延迟越大（帧在队列里排队），内存也越高。车载倒车这种低延迟场景，宁可少 buffer + 快消费者，也不要堆到 10 块。

### 2.8 知识点八：一次 buffer 超时故障复盘

**现象**：预览 20 分钟后开始周期性卡顿，logcat 出现 `wait for output buffer return timed out after 1000ms (max_buffers 4)`。

**排查顺序**：

1. **看消费者**：`dumpsys SurfaceFlinger --latency` 是否掉帧；如果是 SurfaceFlinger 合成慢，先查 GPU/合成，不是相机。
2. **看 HAL 归还**：HAL 是否每帧都 `processCaptureResult`；如果只交 metadata 不交 buffer，`returnOutputBuffer` 不会发生。
3. **看 fence**：release fence 是否一直不 signal；用 `dumpsys media.camera` 与 HAL 日志确认。
4. **看 buffer 数**：`max_buffers=4` 在高负载下偏小，但先确认不是泄漏/不归还，再考虑调大。
5. **看 manager**：如果走了 `Camera3BufferManager`，看 `handoutBufferCountMap` 是否只增不减。

**根因示例**：HAL 在错误分支只调了 `notify(ERROR_REQUEST)`，没有把 `StreamBuffer` 归还，导致 `mOutstandingBuffers` 一直占着；20 分钟后 4 块 buffer 全部耗尽。修复是「错误分支也必须 `processCaptureResult` 交回 buffer」。

**教训**：buffer 超时先查「有没有归还」，再查「够不够多」；顺序反了会把泄漏误判成容量不足。

### 2.9 知识点九：dumpsys 字段怎么读

`dumpsys media.camera` 里与 buffer 相关的字段不多，但很容易看错：

| 字段 | 含义 | 异常判据 |
|---|---|---|
| `Stream ID` | 流编号 | 与 session 配置不一致说明配流没生效 |
| `Format` | 请求格式 | PRIVATE 不要按 NV21 解读 |
| `max_buffers` | HAL 声明的上限 | 为 0 或明显偏小要查 HAL |
| `buffers in flight` | 已借出未归还 | 长期等于 max_buffers 可能泄漏 |
| `outstanding buffers` | `Camera3Stream` 登记未归还 | 只增不减就是没归还 |
| `handoutBufferCount` | manager 借出计数 | 与 attached 差值长期不回落要查回收 |

**读法**：先看 `buffers in flight` 是否回到 0；再看 `outstanding buffers` 是否清空；最后看 manager 的 handout/attached 差值。三者都健康，才说明 buffer 链路没有泄漏。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as App
    participant OUT as Camera3OutputStream
    participant BM as Camera3BufferManager
    participant HAL as Camera HAL
    APP->>OUT: createCaptureSession 配置输出
    OUT->>BM: registerStream 共享流
    OUT->>HAL: configureStreams
    HAL-->>OUT: HalStream.maxBuffers
    OUT->>BM: getBufferForStream
    BM-->>OUT: GraphicBuffer 与 fence
    OUT->>HAL: StreamBuffer bufferId 与 handle
    HAL-->>OUT: processCaptureResult release fence
    OUT->>BM: onBufferReleased
    BM-->>OUT: shouldFreeBuffer
    OUT->>APP: queueBuffer 到消费者
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. StreamBuffer 里 bufferId 和 buffer 为什么分开？
**常考厂商**：小米 / OPPO / 华为
**考点**：跨进程 buffer 传递
**答案**：
- `bufferId` 是稳定逻辑 id，`buffer` 是 gralloc `native_handle`（`types.hal:448/465`）。
- 首次请求必须同时给 id 与 handle；后续只给 id，handle 必须为空（`types.hal:441-446`）。
- **加分项**：结果方向 handle 必须为空，客户端用 `frameNumber + streamId` 识别。

### Q2. HAL Buffer Manager 和 BufferQueue 是什么关系？
**常考厂商**：高通 / MTK
**考点**：两套 buffer 管理
**答案**：
- `BufferQueue` 是 SurfaceFlinger/App 侧的通用生产者-消费者队列。
- `Camera3BufferManager` 是 CameraService 内部为「共享流/多分辨率流」做的 buffer 协调器（`Camera3BufferManager.cpp:32`）。
- 两者不是替代关系：普通流仍走 BufferQueue，共享流先经过 manager 再交给消费者。

### Q3. `HalStream.maxBuffers` 是谁填的？填小了会怎样？
**常考厂商**：MTK / 展锐
**考点**：configureStreams 契约
**答案**：
- HAL 在 `configureStreams` 回填 `HalStream.maxBuffers`（`types.hal:382`）。
- 框架按此准备 buffer；太小会导致 `getBuffer` 超时、请求被丢（`Camera3OutputStream.cpp:943`）。
- **加分项**：不是越大越好，受内存与延迟约束。

### Q4. `cachesToRemove` 不处理会怎样？
**常考厂商**：华为 / 比亚迪
**考点**：fd 泄漏
**答案**：
- `BufferCache` 是框架通知 HAL 删除 id→handle 映射的列表（`types.hal:988`）。
- 不处理会导致 HAL 侧 map 持续增长、fd 泄漏，长时间预览/反复开关相机后耗尽。
- **加分项**：`close` 时还要清空整张 map。

### Q5. 共享流为什么需要 streamSetId？
**常考厂商**：MTK / 高通
**考点**：多流共享
**答案**：
- 同一组流共享 buffer，必须按流集合记账；`streamSetId` 是集合键（`Camera3BufferManager.cpp:245`）。
- 多分辨率还要 `isMultiRes` 区分同一逻辑流的不同尺寸实例。

### Q6. buffer 超时后框架怎么处理？
**常考厂商**：OPPO / vivo
**考点**：错误路径
**答案**：
- `Camera3Stream::getBuffer` 等待超时会打日志（`Camera3Stream.cpp:682`）。
- `Camera3OutputStream` 在 `:943` 把 `TIMED_OUT` 转成请求失败/丢帧。
- **加分项**：先查消费者是否 release，再查 HAL 是否归还，最后看 maxBuffers。

### Q7. 为什么结果里的 buffer handle 必须为空？
**常考厂商**：小米 / 荣耀
**考点**：所有权
**答案**：
- 客户端已经知道这块 buffer（请求时给的），结果只需 `frameNumber + streamId` 识别（`types.hal:460-463`）。
- 再传 handle 会增加 Binder 开销，也容易让 HAL 误以为可以换 buffer。

### Q8. HAL 侧怎么防止同一 buffer 被重复归还？
**常考厂商**：MTK / 车厂
**考点**：状态机
**答案**：
- HAL 自己维护「已借出/已归还」状态；框架侧 `Camera3Stream` 还有 `mOutstandingBuffers` 检查（`Camera3Stream.cpp:703`）。
- 重复归还通常表现为 `returnBuffer` 失败或断言。
- **加分项**：在 HAL 加 id 状态表，收到结果时先查再清。

### Q9. 多分辨率流切换时 buffer 怎么处理？
**常考厂商**：三星 / 小米
**考点**：MultiResolution
**答案**：
- 同一逻辑流的不同分辨率实例用 `isMultiRes` 区分（`Camera3BufferManager.cpp:245`）。
- 切换时框架重新配置流，manager 按新 stream set 重新登记；旧 buffer 通过 `cachesToRemove` 释放。

### Q10. 怎么排查相机 fd 泄漏？
**常考厂商**：华为 / 车厂
**考点**：现场排障
**答案**：
- 看 `/proc/<camera pid>/fd` 数量随时间增长。
- 看 HAL 是否处理 `cachesToRemove`、`close` 是否清 map。
- 看 `dumpsys media.camera` 的 stream/buffer 统计与 `Camera3BufferManager` dump（`:454`）。
- **加分项**：复现脚本要包含「反复开关相机 + 切换分辨率」。

---

## 5. 新手阅读指引

#### 第 1 步：先分清两种模式
- **读什么**：本文 1.1/1.4；`Camera3OutputStream.cpp:259`、`:814-831`。
- **为什么读**：不知道当前流是否走 manager，后面所有 buffer 行为都看不懂。
- **答案要点**：普通流走 BufferQueue；共享/多分辨率流走 `Camera3BufferManager`。
- **自测问题**：`mUseBufferManager` 什么时候为 true？

#### 第 2 步：读 StreamBuffer 契约
- **读什么**：`types.hal:428-465`、`:978-998`。
- **为什么读**：handle 空值规则是 HAL 与框架的分界线。
- **答案要点**：首次带 handle、后续为空、结果为空；`BufferCache` 用于删映射。
- **自测问题**：HAL 第二次收到同一个 bufferId 时，应该从哪里拿 handle？

#### 第 3 步：读 manager 的借还
- **读什么**：`Camera3BufferManager.cpp:38/245/342`；`Camera3OutputStream.cpp:852/943`。
- **为什么读**：超时与泄漏都出在这条链。
- **答案要点**：`maxAllowedBufferCount` 是硬上限；`onBufferReleased` 决定回收。
- **自测问题**：`getBufferForStream` 超时后，请求会怎样？

#### 第 4 步：动手验证
```bash
adb shell dumpsys media.camera | grep -i -A5 stream
adb shell ls -l /proc/$(adb shell pidof cameraserver)/fd | wc -l
adb logcat -s Camera3Stream Camera3BufferManager Camera3Device
```

---

## 6. 边界说明

**深入分析**：
- `StreamBuffer`/`BufferCache` 契约、`Camera3BufferManager` 的借还、共享流/多分辨率流、超时与泄漏排查。

**简要说明**：
- gralloc 驱动内部的分配与映射只讲作用，不展开厂商实现。
- HAL 侧 import 代码是骨架，具体 `native_handle` 转换按厂商 gralloc 接口调整。

**明确不做**：
- 不声称所有 HAL 都必须支持 buffer manager；是否启用由流类型与版本决定。
- 不把 `Camera3BufferManager` 等同于 `BufferQueue`。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["HAL Buffer 管理与 bufferId"]
    SELF --> CS["CameraService 与 Camera3Device"]
    SELF --> STR["Camera3Stream 与 OutputStream"]
    SELF --> BM["Camera3BufferManager"]
    SELF --> HAL["Camera HAL 与 gralloc"]
    SELF --> BQ["BufferQueue 与消费者"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| Camera3Device | 配置流、下发请求 | `Camera3Device.cpp:1322` | 决定流组合与 buffer 模式 |
| Camera3Stream | 借出/归还 buffer | `Camera3Stream.cpp:650/740` | 未归还登记与超时 |
| Camera3OutputStream | 普通流/共享流分支 | `Camera3OutputStream.cpp:259/341/347` | 把 buffer 交给消费者 |
| Camera3BufferManager | 共享池记账 | `Camera3BufferManager.cpp:38/245/342` | 跨流复用与回收 |
| HAL/gralloc | import 与 fence | `types.hal:428` | 真正读写像素 |

**逐模块业务说明**：
- **Camera3Device**：只决定「这条流用不用 manager」，不直接碰 buffer。
- **Camera3Stream**：负责「借出登记、归还注销」，是重复归还的第一道检查。
- **Camera3OutputStream**：普通流把 buffer 投给 BufferQueue；共享流先问 manager。
- **Camera3BufferManager**：只记账，不碰像素；决定 buffer 能否跨流复用。
- **HAL/gralloc**：负责真正的映射与读写；必须遵守 handle 空值规则与 `BufferCache`。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 bufferId 当指针**：它是逻辑 id，不是地址。
2. **后续请求仍带 handle**：违反契约，HAL 可能重复 import。
3. **忘记处理 cachesToRemove**：fd 泄漏的头号原因。
4. **把 Camera3BufferManager 当 BufferQueue**：前者只服务共享流/多分辨率流。
5. **maxBuffers 盲目调大**：内存与延迟都会上升，超时未必解决。

### 8.2 调试入口

```bash
adb shell dumpsys media.camera | grep -i -E "stream|buffer"
adb shell lsof -p $(adb shell pidof cameraserver) | grep -i gralloc
adb logcat -s Camera3Stream Camera3BufferManager Camera3OutputStream
```

### 8.3 版本差异

- HAL3.2 之前没有 bufferId；3.4+ 才逐步引入 `BufferCache` 与 buffer manager 语义。
- 3.5 增加 `signalStreamFlush`（`ICameraDeviceSession.hal:105`），用于流 flush 时协调 buffer。
- AIDL 版本对应 `ICameraDeviceSession.aidl`，语义一致，字段名可能不同。

### 8.4 面试陷阱

- **陷阱**：「bufferId 就是 fd」——不是，fd 在 handle 里。
- **陷阱**：「所有流都走 BufferManager」——只有共享/多分辨率流。
- **高分思路**：先讲两种模式，再讲 handle 空值规则，最后落到超时/泄漏排查。

### 8.5 与其他专题的衔接

- buffer 全链路见 `07_dataflow`。
- HAL 契约见 `04_camera_hal`。
- HAL bring-up 见 `17_camera_bringup`。
- 故障树见 `20_troubleshooting`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
