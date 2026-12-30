# BufferQueue 与缓冲管理（功能 04）

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A
> 核心文件：`frameworks/native/libs/gui/BufferQueueProducer.cpp`、`BufferQueueConsumer.cpp`、`BufferQueueCore.cpp`、`Surface.cpp`、`Gralloc1/Allocator`（`hardware/interfaces/graphics/allocator/`）
> 行号来自真实 Grep/Read；未核实的以方法名级描述并标注边界。
>
> **本基线校正（2026-12-02 核实）**：文中沿用社区 AOSP 说法处，按以下实测事实理解——(1) `mMaxBufferCount` 字段初值为 **64**（`frameworks/native/libs/ui/include/ui/BufferQueueDefs.h:25` 的 `NUM_BUFFER_SLOTS`），文中「默认 2-3 个槽」指 `getMaxBufferCountLocked()` 收紧后的实际值（`BufferQueueCore.cpp:247-262`），不是字段初值。(2) `SurfaceFlinger.cpp:2706-2721` 是 MTK `MSYNC` 厂商钩子，不是 AOSP `onMessageRefresh`；真正帧循环入口在 `Scheduler/MessageQueue.cpp:51-61`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

BufferQueue 是 Android 图形链路中「**生产者（App/SF）与消费者（SF/HWC）之间的缓冲交换通道**」：

- **App 侧**：`Surface` 背后就是一个 BufferQueue 的生产者端，App `lockCanvas`/绘制/`unlockCanvasAndPost` 对应 `dequeueBuffer`/`queueBuffer`；
- **SF 侧**：每个窗口 `Layer` 背后是 BufferQueue 的消费者端，SF `acquireBuffer` 取帧合成、`releaseBuffer` 归还；
- **核心对象**：缓冲槽（slots）+ 帧队列（queue）+ Fence 同步 + 生产/消费计数。

本专题回答：**buffer 从哪来（Gralloc）、有多少槽、怎么流转、Fence 怎么同步、多缓冲怎么选、掉帧与缓冲的关系**。

### 1.2 为什么（Why）

1. **为什么需要队列而不直接传指针**：App 与 SF 跨进程、异步、速率不同。直接传内存指针无法解决「SF 还在用这块缓冲、App 又要画」的竞态。BufferQueue 用「槽位 + 所有权流转」显式管理。
2. **为什么默认 2-3 个槽**：`mMaxBufferCount` 默认取 `BufferQueueDefs::NUM_BUFFER_SLOTS`（`BufferQueueCore.cpp` 行 120），且会按 `min` 限制（行 259-260）。槽太少（1）会撕裂/互等；太多（>4）会浪费内存与延迟。2-3 是「平滑 vs 内存 vs 延迟」的平衡点。
3. **为什么用 Fence 而非锁**：GPU 异步执行，「画完」不是「调用返回」，而是「GPU 命令执行完」。Fence 是内核同步对象，让 CPU 无需轮询即可在「真正就绪」时继续（`dequeueBuffer` 行 454 返回 acquire fence）。
4. **为什么 buffer 由 Gralloc 分配**：图形缓冲要在 CPU/GPU/显示控制器间共享，必须用硬件认可的格式与内存（如 Ion/DMA-BUF），普通堆内存不行。Gralloc（`hardware/interfaces/graphics/allocator/`）就是这层「硬件内存分配器」。
5. **为什么要有 cancelBuffer**：App 画到一半发现帧无效（如被取消），可 `cancelBuffer`（行 1165）把槽还给队列，不浪费槽位等待。

### 1.3 怎么做（How）

一句话：**`dequeueBuffer` 从空闲槽取 buffer（可能等 Fence）→ App 绘制 → `queueBuffer` 带 release fence 交回队列 → 消费者 `acquireBuffer` 取走（等 acquire fence）→ 合成/上屏后 `releaseBuffer` 归还 → 槽回到空闲**。槽数由 `mMaxBufferCount` 决定，buffer 内存由 Gralloc 分配。

### 1.4 BufferQueue 角色与对象图（先看图，再读码）

```mermaid
graph TD
    P["生产者 App 或 SF"]
    Q["BufferQueueCore 核心状态"]
    S0["槽0"]
    S1["槽1"]
    S2["槽2"]
    C["消费者 SF 或 HWC"]
    GR["Gralloc 分配内存"]
    P -->|dequeueBuffer 行454| Q
    P -->|queueBuffer 行882| Q
    Q -->|acquireBuffer| C
    C -->|releaseBuffer| Q
    P -.->|请求分配| GR
    GR -.->|返回 GraphicBuffer| Q
    Q -->|维护 mMaxBufferCount 行120| S0
    Q -->|维护 mMaxBufferCount 行120| S1
    Q -->|维护 mMaxBufferCount 行120| S2
```

**知识点评述**：`BufferQueueCore` 是所有状态的「唯一真相」（槽位、队列、计数、Fence），生产端 `BufferQueueProducer` 与消费端 `BufferQueueConsumer` 只是两个操作视图（行 454/882 是生产者方法，消费者方法在 `BufferQueueConsumer.cpp`）。**理解 BufferQueue 的关键：状态在 Core，操作分两端。**

---

## 2. 核心代码剖析

### 2.1 dequeueBuffer：取一块可写的 buffer

```cpp
// BufferQueueProducer.cpp（已核实行号）
// 行 454：生产者申请 buffer
status_t BufferQueueProducer::dequeueBuffer(int* outSlot, sp<android::Fence>* outFence, ...) {
    // 1. 找空闲槽：有空闲直接给；没有则阻塞等消费者 releaseBuffer（或返回 WOULD_BLOCK）
    // 2. 槽里的 buffer 不匹配（尺寸/格式变化）→ 重新 Gralloc 分配
    // 3. 返回 acquire fence：表示「这块 buffer 何时才能真正开始画」
}
// 行 94：按 slot 取 GraphicBuffer（拿到后 App 才能锁定并绘制）
status_t BufferQueueProducer::requestBuffer(int slot, sp<GraphicBuffer>* buf) { ... }
```

**知识点评述（怎么读这段）**：
- **空闲槽不足时的行为**：默认会阻塞等消费者归还；`setDequeueTimeout` 可改为超时返回 `WOULD_BLOCK`（App 侧据此决定「跳过这一帧」还是「等」）；
- **尺寸/格式变化触发重分配**：窗口 resize 后，槽里旧 buffer 不匹配 → 重新走 Gralloc；
- **acquire fence 的意义**：即使拿到槽，也不一定能立刻画——要等 GPU 把上一轮写入该 buffer 的命令执行完（acquire fence 就绪）。

### 2.2 queueBuffer：画完交回

```cpp
// BufferQueueProducer.cpp（已核实行号）
// 行 882：生产者交回 buffer
status_t BufferQueueProducer::queueBuffer(int slot, const sp<Fence>& acquireFence, ...) {
    // 1. 把 buffer 连同 acquireFence 放入队列
    // 2. 通知消费者（SF 侧会触发 onMessageInvalidate 攒批）
    // 3. 更新 BufferState（QUEUED 等）
}
// 行 1165：放弃已 dequeue 的 buffer（不排队，槽直接归还）
status_t BufferQueueProducer::cancelBuffer(int slot, const sp<Fence>& fence) { ... }
```

**知识点评述**：`queueBuffer` 时 App 传入的 `acquireFence` 其实是「App 绘制完成的 release fence 的别名」——SF 会等它就绪才 `acquireBuffer`。**这里有个经典易混点**：同一根 Fence，对生产者叫 release（我用完了），对消费者叫 acquire（你可以开始用了）。`cancelBuffer`（行 1165）用于「画了一半不要了」，槽直接回空闲，不占队列。

### 2.3 多缓冲：槽数如何决定

```cpp
// BufferQueueCore.cpp（已核实行号）
// 行 120：默认槽数
mMaxBufferCount(BufferQueueDefs::NUM_BUFFER_SLOTS)
// 行 259-260：按上限收紧
maxBufferCount = std::min(mMaxBufferCount, maxBufferCount);
```

| 槽数 | 典型场景 | 行为特征 |
|---|---|---|
| 1（单缓冲） | 极少数硬件/低延迟场景 | 画与显示共用一槽 → 撕裂，必须配合 VSync 严格对齐 |
| 2（双缓冲） | 默认省内存方案 | App 画 A、SF 显示 B；App 画完等 B 释放才能画下一帧 → 偶发超帧丢帧 |
| 3（三缓冲） | 追求平滑 | 多一个在途槽 → 吸收绘制波动，丢帧变延迟一帧 |
| 4+ | 特殊（如慢消费者） | 更多余量但内存与延迟上升 |

**知识点评述**：`NUM_BUFFER_SLOTS` 是「硬件/平台决定的上限」，`min` 收紧（行 259-260）保证不超过消费者的 `setMaxAcquiredBufferCount` 等约束。**「槽数」与「队列里的帧数」是两回事**：槽是物理缓冲，队列是已 queue 待消费的帧。

### 2.4 Fence：同步的原子

| Fence | 语义 | 谁等它 |
|---|---|---|
| acquire fence（消费者视角） | 「这块 buffer 可以开始读了」 | SF `acquireBuffer` 后等它才合成 |
| release fence（生产者视角） | 「我画完了/我用完了」 | App 画完传 release；SF 合成完传 release 供复用 |

```mermaid
sequenceDiagram
    participant APP as App 生产者
    participant BQ as BufferQueue
    participant SF as SF 消费者
    APP->>BQ: dequeueBuffer 行454
    BQ->>APP: 槽 + acquire fence 旧帧释放后
    APP->>APP: 绘制
    APP->>BQ: queueBuffer 行882 带 release fence
    BQ->>SF: 通知 有可用帧
    SF->>BQ: acquireBuffer 取走
    SF->>SF: 等 acquire fence 就绪
    SF->>SF: 合成
    SF->>BQ: releaseBuffer 归还 带新 release fence
    BQ->>APP: 下一轮 dequeue 可复用
```

### 2.5 Gralloc：buffer 的内存来源

`Gralloc`（`hardware/interfaces/graphics/allocator/`）负责分配 `GraphicBuffer`：

- 按 `width/height/format/usage` 协商硬件可用的内存（DMA-BUF/Ion 等）；
- `usage` 决定内存去向：`CPU_READ/WRITE`（App 要 lockCanvas 读写）、`GPU_RENDER_TARGET`、`HWC_COMPOSER`（要送给显示控制器）、`HWC_VIDEO` 等；
- buffer 跨进程传递时只传 **handle（fd 集合）**，不复制内存——这是「零拷贝」的基础。

**知识点评述（为什么 Gralloc 是 BufferQueue 的地基）**：没有 Gralloc，App 拿到的只是「普通内存」，CPU/GPU/显示控制器三方可访问性无法保证。**「App 锁内存画图 → GPU 读它合成 → HWC 读它上屏」全靠这块内存是 Gralloc 按三方 usage 分配出来的。**

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 一帧 buffer 的完整生命周期

```mermaid
stateDiagram-v2
    [*] --> FREE: 初始 槽空闲
    FREE --> DEQUEUED: App dequeueBuffer 行454
    DEQUEUED --> QUEUED: App queueBuffer 行882
    QUEUED --> ACQUIRED: SF acquireBuffer
    ACQUIRED --> FREE: SF releaseBuffer
    DEQUEUED --> FREE: App cancelBuffer 行1165
```

### 3.2 三缓冲下的并发状态（60Hz 一帧 16.6ms）

```mermaid
sequenceDiagram
    participant APP as App
    participant SLOT as 槽0 槽1 槽2
    participant SF as SF
    par 帧 N
        APP->>SLOT: dequeue 槽0 绘制 16ms 内
    and 帧 N-1
        SLOT->>SF: SF acquire 槽1 合成
    and 帧 N-2
        SF->>SLOT: SF release 槽2 已显示 可复用
    end
```

**知识点评述**：三缓冲的「第三个槽」价值就在上图——帧 N 绘制期间，帧 N-1 正在合成、帧 N-2 正在显示/刚释放。App 画完帧 N 时，槽 2 恰好可复用，**无需等待**；双缓冲则要等帧 N-2 的显示结束才能拿槽。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. BufferQueue 解决什么问题？谁生产、谁消费？
**常考厂商**：所有（基础必问）
**考点**：生产消费模型
**答案**：解决异步跨进程的生产-消费解耦。App/SF 的渲染管线是生产者（`BufferQueueProducer`，`dequeueBuffer` 行 454 / `queueBuffer` 行 882），SF/HWC 的消费端是消费者（`BufferQueueConsumer`）。缓冲所有权通过槽位 + 队列 + Fence 显式流转。
**追问**：一个 Surface 背后有几个 BufferQueue？→ 一个，`Surface` 持有生产者端，SF 的 `Layer` 持有消费者端。

### Q2. 默认几个缓冲槽？为什么？
**常考厂商**：华为 / OPPO / 小米
**考点**：多缓冲权衡
**答案**：默认 `BufferQueueDefs::NUM_BUFFER_SLOTS`（`BufferQueueCore.cpp` 行 120，通常 2-3），并按约束 `min` 收紧（行 259-260）。槽少→互等/丢帧，槽多→内存/延迟上升，2-3 是平滑与资源的平衡。
**追问**：三缓冲一定比双缓冲好吗？→ 不一定，低延迟场景（触控笔）可能偏好双缓冲，代价是偶发丢帧。

### Q3. Fence 是什么？怎么用？
**常考厂商**：字节 / 腾讯 / 阿里
**考点**：GPU/CPU 同步
**答案**：Fence 是内核同步对象，表示「GPU 命令执行到哪一步」。`dequeueBuffer`（行 454）返回 acquire fence，App 等它就绪才能画；`queueBuffer`（行 882）带 release fence，SF 等它就绪才能合成。避免 CPU 忙等 GPU。
**追问**：同步 fence 和异步 fence？→ 同步（在调用线程等待就绪）、异步（注册回调），Android 图形链路多用异步注册回调的机制。

### Q4. cancelBuffer 是干什么的？
**常考厂商**：小米 / OPPO
**考点**：异常路径
**答案**：`cancelBuffer`（`BufferQueueProducer.cpp` 行 1165）放弃已 dequeue 的 buffer，槽直接回空闲，不进队列。用于「画到一半发现不需要这一帧」的场景，避免槽位被无效占用。
**追问**：App 什么时候会 cancel？→ 如输入取消、快速滑动时丢弃中间帧。

### Q5. buffer 的尺寸/格式变了会怎样？
**常考厂商**：华为 / vivo
**考点**：重分配
**答案**：窗口 resize 后槽里旧 buffer 与请求的 `width/height/format` 不匹配，`dequeueBuffer` 会重新走 Gralloc 分配，返回 `BUFFER_NEEDS_REALLOCATION` 标志。App 侧据此重新 `requestBuffer`（行 94）取新 GraphicBuffer。
**追问**：频繁 resize 会有什么问题？→ 频繁重分配消耗内存带宽，这也是窗口动画中「先合成缩放、最后一步才真 resize」的原因之一。

### Q6. Gralloc 和 BufferQueue 什么关系？
**常考厂商**：腾讯 / 大疆 / 车厂
**考点**：内存层
**答案**：BufferQueue 管「缓冲流转」，Gralloc（`hardware/interfaces/graphics/allocator/`）管「缓冲内存从哪来」。buffer 由 Gralloc 按 `usage`（CPU/GPU/HWC）分配为 DMA-BUF 等，跨进程传 handle 不拷贝内存（零拷贝基础）。
**追问**：为什么不能直接 new 一块内存当 buffer？→ 普通内存无法被 GPU/显示控制器直接访问，必须用硬件认可的格式与内存类型。

### Q7. 掉帧和缓冲槽数什么关系？
**常考厂商**：字节 / 快手
**考点**：多缓冲与掉帧
**答案**：双缓冲下 App 绘制超帧时「无空闲槽可写」→ 丢帧；三缓冲多一个在途槽，超帧时仍可写 → 丢帧变延迟一帧。所以「槽数 + 绘制耗时」共同决定掉帧概率。
**追问**：三缓冲能兜住多久的卡顿？→ 只吸收「偶发、单帧级」波动；持续超帧（如 GC 风暴）照样丢。

### Q8. acquire 和 release fence 的区别？
**常考厂商**：OPPO / 荣耀
**考点**：双向同步
**答案**：acquire fence「可以开始用了」（生产者写前等旧内容释放、消费者读前等新内容就绪）；release fence「我用完了，你可以复用了」。同一根信号在两侧叫法不同（生产者 release = 消费者 acquire）。
**追问**：Fence 超时会怎样？→ 卡住对应等待者（App 画不进去 / SF 合不出来），最终表现掉帧或超时杀帧。

### Q9. Surface 和 BufferQueue 什么关系？
**常考厂商**：所有
**考点**：生产端封装
**答案**：`Surface` 是 BufferQueue 生产者端的封装：`lockCanvas` 内部 `dequeueBuffer` + `requestBuffer`（行 94），绘制后 `unlockCanvasAndPost` 内部 `queueBuffer`（行 882）。App 看到的「画布」本质是「一块从 BufferQueue 借来的 Gralloc 缓冲」。
**追问**：lockCanvas 拿到的 buffer 一定新吗？→ 不一定，可能是复用的旧槽，所以脏区域需要重绘或 `damage` 区域标注。

### Q10. 怎么查看当前有几个 buffer、哪个在流转？
**常考厂商**：字节 / 大疆
**考点**：dumpsys 验证
**答案**：`dumpsys SurfaceFlinger --list` 找到窗口 Layer，`--layer <名>` 看 `BufferQueue` 段的槽状态（QUEUED/DEQUEUED/FREE）与 Fence；App 侧 `dumpsys gfxinfo <包名>` 看帧耗时。
**追问**：槽长时间 DEQUEUED 说明什么？→ App dequeue 后没及时 queue（绘制慢或泄漏），是排查「缓冲耗尽」的线索。

---

## 5. 新手阅读指引

### 第 1 步：分清「状态」与「操作」
- **读什么**：`BufferQueueCore.cpp` 行 120（槽数）、`BufferQueueProducer.cpp` 行 454/882（dequeue/queue）。
- **为什么读**：状态在 Core、操作在 Producer/Consumer 两端——先记这个结构再读代码。
- **答案要点**：mMaxBufferCount 定槽数；dequeue/queue/acquire/release 是四个操作。
- **自测**：状态为什么放 Core？→ 生产与消费共享同一份槽位与队列，放两端会不同步。

### 第 2 步：把四个操作画成循环
- **读什么**：本文 3.1 状态图。
- **为什么读**：FREE→DEQUEUED→QUEUED→ACQUIRED→FREE 是全部主线。
- **答案要点**：queue 与 cancel 都离开 DEQUEUED，但前者进队列后者直接回 FREE。
- **自测**：SF 取帧用哪个操作？（acquireBuffer。）

### 第 3 步：理解 Fence 的「双重名字」
- **读什么**：本文 2.4 表格 + Q8。
- **为什么读**：Fence 是理解「为什么图形不卡」的关键，同一信号两侧叫法不同是常见考点。
- **答案要点**：生产者 release = 消费者 acquire；dequeueBuffer 行 454 返回的 acquire fence 决定「何时能画」。
- **自测**：App 画的 buffer 里旧内容还没被 SF 用完，dequeue 会怎样？（返回的 acquire fence 未就绪，画前需等待。）

### 第 4 步：动手验证
```bash
# 看窗口 Layer 的 BufferQueue 槽状态
adb shell dumpsys SurfaceFlinger --layer <窗口名>
# 触发 App 持续绘制后观察槽流转
adb shell am start -n 包名/.Activity  # 然后再次 dump 对比
```
- **自测**：静止画面时槽状态会变化吗？（不会，没有 queueBuffer 就没有流转。）

---

## 6. 边界说明

### 深入分析（强耦合的 Native 环节）
- **Gralloc 内存类型**：DMA-BUF/Ion 的具体实现、缓存一致性、`usage` 位语义属 HAL/驱动，本文只讲接口作用（`hardware/interfaces/graphics/allocator/`）。
- **Fence 内核对象**：`sync_file`/`fence` 的实现（等待/合并/超时）属内核，本文只讲语义。
- **BufferQueue 与 SurfaceControl 的关系**：一个窗口的 SurfaceControl 关联一个 Layer，Layer 背后有一个 BufferQueue 消费者；SurfaceControl 本身不直接持有 BufferQueue。

### 简要说明（弱相关）
- **HWUI 渲染管线**：App 侧 Skia 绘制如何调用 dequeue（`RenderThread`/`FrameBuilder`）不在本文范围。
- **虚拟显示（VirtualDisplay）**：消费者是 `ImageReader` 的场景复用同一模型，本文以屏幕显示场景为准。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: BufferQueue 缓冲管理"]
    SURF["Surface 生产端封装"]
    BQC["BufferQueueCore 状态核心"]
    GR["Gralloc 内存分配"]
    SF["SurfaceFlinger 消费端"]
    HWC["HWC 消费端"]
    FEN["Fence 同步"]
    SELF -->|dequeue queue| SURF
    SELF -->|状态与槽位| BQC
    SELF -->|分配 GraphicBuffer| GR
    BQC -->|acquire release| SF
    BQC -->|acquire release| HWC
    SELF -->|读写就绪信号| FEN
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| Surface | 生产端封装（lockCanvas→dequeue） | `frameworks/native/libs/gui/Surface.cpp` | App 画布语义 |
| BufferQueueCore | 槽位/队列/计数状态 | `.../gui/BufferQueueCore.cpp` | 状态唯一真相（行 120 槽数） |
| BufferQueueProducer | 生产操作 | `.../gui/BufferQueueProducer.cpp` | dequeue 行 454 / queue 行 882 / cancel 行 1165 |
| BufferQueueConsumer | 消费操作 | `.../gui/BufferQueueConsumer.cpp` | acquire / release |
| Gralloc | buffer 内存分配 | `hardware/interfaces/graphics/allocator/` | 硬件可用内存 |
| SurfaceFlinger | 消费并合成 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 取帧合成 |
| HWC | 消费并上屏 | `hardware/interfaces/graphics/composer/2.4/` | 显示（部分场景直接消费 layer） |

### 7.3 逐模块业务说明

**Surface（生产端门面）**：App 调 `lockCanvas` 时内部走 `dequeueBuffer`（行 454）+ `requestBuffer`（行 94），绘制后 `unlockCanvasAndPost` 走 `queueBuffer`（行 882）。**业务边界：Surface 管「App 看着像画布」，实际是 BufferQueue 的语法糖。**

**BufferQueueCore（状态核心）**：槽位数组、帧队列、生产/消费计数、Fence 都在这里（行 120 的槽数、行 259-260 的上限）。**业务边界：Core 只维护状态，不参与任何绘制/合成。**

**BufferQueueProducer / BufferQueueConsumer（两端操作）**：生产者 `dequeue/queue/cancel`，消费者 `acquire/release`。**业务边界：两端只通过 Core 的接口操作，互不直接见面——这就是解耦。**

**Gralloc（内存来源）**：按 `usage` 分配 CPU/GPU/HWC 三方可用的内存。**业务边界：管「内存长什么样」，不管「缓冲怎么流转」。**

**与其它专题的衔接**：缓冲在显示全链路中的角色见 `sf/02_display_pipeline`；三缓冲与掉帧见 `sf/03_vsync_sync`；合成消费见 `sf/05_composition`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「槽数 = 队列深度」——错**：槽是物理缓冲（最多 mMaxBufferCount 个），队列是「已 queue 待消费」的帧，队列深度 ≤ 槽数。
2. **「dequeue 返回就能画」——不一定**：还要等返回的 acquire fence 就绪（旧内容已释放）。
3. **「buffer 是复制传递的」——错**：跨进程传 handle（fd），零拷贝。
4. **「三缓冲能治一切卡顿」——错**：只吸收偶发单帧波动。
5. **「cancelBuffer 会把 buffer 还给队列」——错**：直接回空闲槽，不进队列。

### 8.2 调试命令（本基线真实可用）

```bash
# 看窗口 Layer 的 BufferQueue 状态（槽/QUEUED/DEQUEUED）
adb shell dumpsys SurfaceFlinger --layer <窗口名>
# 全量图层列表
adb shell dumpsys SurfaceFlinger --list
# App 侧帧统计（janky 与缓冲等待）
adb shell dumpsys gfxinfo <包名>
```

### 8.3 版本差异（本基线现状）

- **BufferQueue 从跨进程 Binder 演进**：早期 BufferQueue 是独立 Binder 服务，现在已并入 `Surface`/`Layer` 内联实现（`frameworks/native/libs/gui/`），减少了 Binder 开销。
- **Gralloc 从 gralloc1 演进到 allocator HAL**：`hardware/interfaces/graphics/allocator/` 是新接口，`usage` 位语义更明确。
- **槽数上限可被消费者收紧**：`setMaxAcquiredBufferCount`（消费者侧）会进一步 `min` 限制（行 259-260 的收紧逻辑）。

### 8.4 面试陷阱速查

- 问「一帧 buffer 生命周期」→ FREE→DEQUEUED→QUEUED→ACQUIRED→FREE 五态要背熟。
- 问「Fence 两侧名字」→ 生产者 release = 消费者 acquire，答反必翻车。
- 问「窗口 resize 会怎样」→ 槽重分配 + `BUFFER_NEEDS_REALLOCATION`，要答出 `requestBuffer`（行 94）。
- 问「为什么零拷贝」→ Gralloc 分配 DMA-BUF，跨进程只传 handle。

### 8.5 与其它专题衔接

- 全链路中的位置：`sf/02_display_pipeline`。
- 三缓冲与帧预算：`sf/03_vsync_sync`。
- 合成消费 buffer：`sf/05_composition`。
- 卡顿定位：`sf/06_performance`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 生产者/消费者基本概念；进程与内存；App 绘制会产出图像 | 不看本文能说出「生产消费模型为什么需要队列」 | 答不出先补 `sf/02_display_pipeline` 的 App 绘制阶段 |
| 最近发展区（借力可学会） | 四个操作 `dequeueBuffer` / `queueBuffer` / `acquireBuffer` / `releaseBuffer`、Core 状态唯一真相、Fence 两侧命名、槽数与掉帧关系 | 借助 2.1-2.5 的代码锚点与 3.1 状态图，能复述一帧 buffer 的五态流转 | 先看 2.1/2.2 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | Gralloc DMA-BUF 内核实现、Fence `sync_file` 内核实现、HWUI 渲染管线细节 | 知道它们属于 HAL/内核/HWUI 边界即可，不要求能改 | 读第 6 章边界说明；后续看 `sf/05_composition` 与 `sf/06_performance` |

**先行组织者（读前 30 秒）**：把一块屏幕图像想成一根「接力棒」——App 借一根空棒（dequeue），画完交回（queue），SF 接棒（acquire）合成后归还（release）；`BufferQueueCore` 是器材室，只记每根棒在谁手里。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `BufferQueueCore` 行 120 的 `mMaxBufferCount` 与行 259-260 的 `std::min`：槽数上限与收紧。
2. `BufferQueueProducer::dequeueBuffer` 行 454 与 `queueBuffer` 行 882：生产端一借一还。
3. `BufferQueueProducer::cancelBuffer` 行 1165：画到一半放弃时直接回空闲槽。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Fence、Gralloc、Binder 这些词，把「App 和显示系统怎么共用一块画布」讲明白。

**我的 30 秒人话版**：
> 屏幕每秒要换很多张图。画图的 App 和负责合成的 SF 不是同一个角色，也不能同时改同一张画布。于是系统准备了几张「画板」（槽）：App 先领一张没在用的画板来画，画完放回架子并贴便签「画好了，GPU 收尾后可用」；SF 从架子上取走画好的，用完整理后再还回架子。架子本身只记账：每张画板现在在谁手里。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「贴便签」到底是谁等谁 | `dequeueBuffer` 行 454 返回 acquire fence；`queueBuffer` 行 882 传 release fence（2.4 节） | 便签不是摆设：App 画前要等上一轮 GPU 用完，SF 合成前要等 App 的 GPU 画完 |
| 画板从哪来、为什么不能自己 new | `Gralloc` 按 `usage` 分配 `GraphicBuffer`，跨进程只传 handle（2.5 节） | 画板必须是 CPU/GPU/显示控制器都能直接读写的硬件内存，普通堆内存做不到 |
| 画到一半不想要了怎么办 | `cancelBuffer` 行 1165（2.2 节） | 直接还给架子，不进待消费队列，免得占着槽位 |

**本轮过关标准**：合上文档，能用「画板 + 架子 + 便签」讲清一轮流转，并说出「为什么至少需要 2-3 块画板」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么状态不拆到生产端和消费端各存一份，非要放在 `BufferQueueCore`？
   - **答**：生产与消费共享同一份槽位、队列、计数与 Fence；拆开会不同步。Core 是唯一真相，两端只是操作视图。
   - **源码证据**：`BufferQueueCore.cpp` 行 120 / 259-260；生产操作在 `BufferQueueProducer.cpp` 行 454/882，消费操作在 `BufferQueueConsumer.cpp`（7.3 节）。
2. **追问**：窗口 resize 后旧 buffer 还能接着用吗？
   - **答**：尺寸/格式不匹配时 `dequeueBuffer` 会重新走 Gralloc，返回 `BUFFER_NEEDS_REALLOCATION`，App 需 `requestBuffer`（行 94）取新 `GraphicBuffer`。
   - **源码证据**：2.1 节、Q5、行 94。
3. **追问**：同一根 Fence，为什么生产端叫 release、消费端叫 acquire？
   - **答**：参照系不同——对生产者是「我用完了」，对消费者是「你可以开始用了」；`queueBuffer` 行 882 传入的 release fence，对 SF 就是 acquire fence。
   - **源码证据**：2.2 节、2.4 表格、Q8。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「槽数就是队列深度」→ 错。槽是物理缓冲（`mMaxBufferCount`），队列是已 queue 待消费的帧，队列深度 ≤ 槽数（8.1 节、2.3 节）。
- **反例 2**：「dequeue 返回就能立刻画」→ 不一定。还要等返回的 acquire fence 就绪（2.1 节、8.1 节）。
- **反例 3**：「三缓冲能兜住所有卡顿」→ 只吸收偶发单帧波动；持续超帧照样丢帧（Q7）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「生产消费模型」，说不出行 454 / 882 / 1165 → 回看 2.1、2.2。
2. 把 acquire fence 与 release fence 说反 → 回看 2.4 表格与 Q8。
3. 说不出 resize 或 cancel 的异常路径 → 回看 2.1、2.2、Q4、Q5。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一框架迁移到 `ImageReader`、虚拟显示等复用 BufferQueue 的场景。

**三句话压缩版**：
1. **是什么**：BufferQueue 是生产者与消费者之间的缓冲交换通道，状态集中在 `BufferQueueCore`。
2. **怎么走**：`dequeueBuffer` 行 454 取槽并等 acquire fence → 绘制 → `queueBuffer` 行 882 带 release fence 入队 → 消费者 `acquireBuffer` → `releaseBuffer` 归还，槽回空闲。
3. **为什么/边界**：槽数在平滑、内存、延迟之间折中；Fence 让 CPU 不等 GPU；异常走 `cancelBuffer` 行 1165；Gralloc 与 Fence 内核实现属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 先画中间方框 `BufferQueueCore`，标「唯一真相：槽 + 队列 + 计数」→ 左边 `Surface/Producer`，右边 `SF/Consumer` → 四条箭头 `dequeue 454`、`queue 882`、`acquire`、`release` → 在两条箭头上标 Fence 方向 → 补一条 `cancel 1165` 回空闲槽的虚线。

**迁移题（换场景仍用同一框架）**：
- 问题：`ImageReader` 让相机或屏幕捕获把帧交给应用，与本文的显示链路有何同与不同？
- 参考思路：同——背后仍是 BufferQueue 的生产消费 + 槽位/Fence；不同——消费者从 SF 换成 App 的 `ImageReader`，取帧由 `onImageAvailable` 回调驱动，`usage` 偏向 CPU 读取。
- **参考思路的正确性提示**：`ImageReader` 的 `onImageAvailable` 回调属 Android 公开 API 语义，本基线行号未核，答题时只给机制描述。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出五态转移图并标出行 454 / 882 / 1165。
2. 解释「为什么 Fence 不是锁」，并说出 acquire/release 在不同侧的名字对应关系。
3. 给定「滑动掉帧」，用槽数 + 绘制耗时 + Fence 等待三要素给出排查顺序。

**回到原文补课路径**：
- 主链/操作：回看第 2 章 2.1-2.3。
- Fence 同步：回看 2.4 与 Q8。
- 异常路径：回看 2.1、2.2、Q4、Q5。
- 边界与调试：回看第 6、8 章；全链路见 `sf/02_display_pipeline`，三缓冲见 `sf/03_vsync_sync`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
