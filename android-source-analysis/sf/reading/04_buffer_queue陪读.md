# BufferQueue 与缓冲管理 · 源码陪读

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[BufferQueue 与缓冲管理](../04_buffer_queue/BufferQueue与缓冲管理.md)
> 前置知识：已读完 `02_display_pipeline陪读.md` 的 Stage 3；理解「生产者/消费者」与「槽位」两个词。
> 预计时长：70–90 分钟（含末尾缓冲槽数演算任务）。
> 源码基线：AOSP 源码根目录（Android 13 / TP1A；`build/make/core/version_defaults.mk` 默认版本 TP1A）。
> 陪读定位：读码路线 + 提问脚本。所有行号来自本次真实 Grep/Read；未核实处写方法级描述并标注。

---

## 0. 图 ↔ 源码映射（先分清「状态」与「操作」）

| 原专题的图 | 对应的真实源码锚点 | 读图时带着的问题 |
|---|---|---|
| 1.4 角色与对象图 | `BufferQueueCore.cpp:120-122/255-262` + `BufferQueueDefs.h:25` | 状态为什么集中在 Core？槽数上限和实际可用数一样吗？ |
| 2.1 dequeueBuffer 图解 | `BufferQueueProducer.cpp:289-293/454/524/622/673-681` | 「没空闲槽」时是阻塞、报错还是重分配？ |
| 2.2 queueBuffer / cancel | `BufferQueueProducer.cpp:882/1041/1165/742` | cancel 的槽是回队列还是回空闲？ |
| 2.3 多缓冲表 | `BufferQueueCore.cpp:120/121/122/255-262` | 64、1、1 这三个数怎么变成常用的 2–3 个槽？ |
| 2.4 Fence 时序图 | `BufferQueueProducer.cpp:681`、`Surface.cpp:748`、`BufferQueueConsumer.cpp:78/442` | 同一根 fence 为什么两侧叫法不同？ |
| 3.1 五态状态图 | `Producer.cpp:454/882/1165` + `Consumer.cpp:78/442` | 每一次状态迁移分别由谁触发？ |
| 3.2 三缓冲并发图 | `BufferQueueCore.cpp:249-260` | 第三个槽在源码里是哪一项计数贡献的？ |

**一句话总纲**：**状态在 Core，操作分两端**。Producer 只管 dequeue/queue/cancel，Consumer 只管 acquire/release，两边都通过 Core 的槽位数组和队列见面。下面按「核心状态 → 生产者 → 消费者 → 门面」走。

**全景时序图**：
```mermaid
sequenceDiagram
    participant App as App
    participant Surface as Surface.java 行456
    participant Prod as BufferQueueProducer.cpp
    participant Core as BufferQueueCore.cpp 行120 到 122
    participant Cons as BufferQueueConsumer.cpp
    participant SF as SurfaceFlinger Layer
    participant ADB as adb dumpsys
    App->>Surface: lockCanvas 行456
    Surface->>Prod: dequeueBuffer 行454 对应 Surface.cpp 行680
    Prod->>Core: 行289 检查 mFreeSlots 行292 取空闲槽 行293 移除
    Core-->>Prod: 返回 slot 与 fence 行681
    Prod-->>App: 行622 尺寸不匹配则重新分配
    App->>Prod: queueBuffer 行882 fence 不可为 NULL 行903
    Prod->>Core: 行1041 mQueue.push_back 入帧队列
    SF->>Cons: 取走新帧合成
    Cons->>Core: acquireBuffer 行78 等待 fence
    Cons->>Core: releaseBuffer 行442 归还槽位
    Core-->>Prod: 槽回到 mFreeSlots 行742 可再 dequeue
    App->>Surface: unlockCanvasAndPost 行484 对应 Surface.cpp 行2610
    alt 生产者取消
        App->>Prod: cancelBuffer 行1165
        Prod->>Core: 行742 mFreeSlots.insert 不进队列
    end
    Note over Core: 行255 到 262 实际槽数由两个 1 加分支收紧为 2 或 3
    ADB->>SF: dumpsys SurfaceFlinger --layer 窗口名
    SF-->>ADB: 观察槽状态随 queueBuffer 流转
```
**看图要点**：状态集中在 BufferQueueCore 的槽位集合与 mQueue，生产者只做 dequeue、queue、cancel，消费者只做 acquire、release，cancel 行 742 直接回空闲槽而不进队列。

---

## Stage 1：状态核心——槽、队列、计数都在 Core

- **打开哪个文件**：
  - `源码根目录\frameworks\native\libs\gui\BufferQueueCore.cpp` 行 120–122、233–263
  - `源码根目录\frameworks\native\libs\ui\include\ui\BufferQueueDefs.h` 行 25
  - `源码根目录\frameworks\native\libs\gui\include\gui\BufferQueueDefs.h` 行 26–27
- **先看什么（带着问题）**：
  1. `mMaxBufferCount` 初值是多少？`NUM_BUFFER_SLOTS` 又是多少？
  2. 实际可用槽数是怎么被「收紧」的？
  3. `getMinUndequeuedBufferCountLocked` 为什么要额外留槽？
- **答案要点（读完核对）**：
  1. `BufferQueueCore.cpp:120` `mMaxBufferCount(BufferQueueDefs::NUM_BUFFER_SLOTS)`；`BufferQueueDefs.h:25` 定义 `NUM_BUFFER_SLOTS = 64`；`gui/BufferQueueDefs.h:26-27` 用它声明 `SlotsType`。**64 是硬上限，不是默认实际槽数**。
  2. `BufferQueueCore.cpp:121` `mMaxAcquiredBufferCount(1)`、行 122 `mMaxDequeuedBufferCount(1)`。行 255–262 `getMaxBufferCountLocked()` 计算 `1 + 1 + (async||cannotBlock ? 1 : 0)`，再在行 259–260 `std::min(mMaxBufferCount, ...)` 收紧——这才是常见的 2–3 个槽的来源。
  3. 行 233–241 `getMinUndequeuedBufferCountLocked()`：同步模式下返回 `mMaxAcquiredBufferCount`（1），异步或不可阻塞时返回 `+1`；行 243–245 `getMinMaxBufferCountLocked()` 再加 1。这保证生产者不会把消费者正在读的槽抢走。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 读码者
    participant Core as BufferQueueCore.cpp
    participant Defs as BufferQueueDefs.h
    Core->>Defs: 行120 mMaxBufferCount 初值取 NUM_BUFFER_SLOTS
    Defs-->>Core: 行25 NUM_BUFFER_SLOTS 等于 64
    Core->>Core: 行121 mMaxAcquiredBufferCount 等于 1 行122 mMaxDequeuedBufferCount 等于 1
    Core->>Core: 行255 getMaxBufferCountLocked 计算 1 加 1 加 async 或 cannotBlock 分支
    Core->>Core: 行259 用 std min 与 mMaxBufferCount 收紧
    alt 同步模式
        Core-->>Dev: 得到 2 个槽 双缓冲
    else 异步或不可阻塞
        Core-->>Dev: 得到 3 个槽 三缓冲
    end
    Core->>Core: 行233 getMinUndequeuedBufferCountLocked 留槽 行243 getMinMaxBufferCountLocked 再加 1
    Note over Core: 状态集中在 Core 槽位数组与队列
```
**看图要点**：mMaxBufferCount 行 120 初值是 64 而非 2 或 3，实际可用槽数由行 255 到 262 的公式收紧，getMinUndequeuedBufferCountLocked 行 233 保证不抢消费者正在读的槽。

- **自测问题**：`mMaxBufferCount` 初值是 2、3 还是 64？（64；实际可用数由行 255–262 计算后收紧。）

---

## Stage 2：生产者 dequeue——取一块「可写」的 buffer

- **打开哪个文件**：`源码根目录\frameworks\native\libs\gui\BufferQueueProducer.cpp`
- **行号区间**：行 94、289–293、412、454、524、622、673–681（fence 就绪语义另见 `Surface.cpp:748`）
- **先看什么（带着问题）**：
  1. 空闲槽是怎么被取出的？没有空闲槽时走哪条分支？
  2. 尺寸/格式变化时在哪里重新分配？
  3. 返回给 App 的 fence 表达什么？
- **答案要点（读完核对）**：
  1. 行 289 `if (mCore->mFreeSlots.empty())`、行 292 `int slot = *(mCore->mFreeSlots.begin())`、行 293 从 free 集合移除。行 412 判断 `mDequeueBufferCannotBlock || mAsyncMode`；行 524 打日志 `no available buffer slots`——是否阻塞由模式决定。
  2. 行 622 `allocating a new buffer for slot`，说明尺寸/格式不匹配时会重新走分配（Gralloc 属 HAL 边界，本陪读不展开）；行 647 处理分配失败。
  3. 行 673/676 是 `waiting for fence` / `timeout waiting for fence` 的错误分支；行 681 打印 `returning slot=... flags=...`。**即使拿到槽，也要等返回的 fence 就绪才能写**——这就是「可写」与「已拿到槽」的区别。
  4. 行 94 `requestBuffer(int slot, sp<GraphicBuffer>* buf)` 是 App 拿到槽后取真实 buffer 对象的入口。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App
    participant Prod as BufferQueueProducer.cpp
    participant Core as BufferQueueCore
    App->>Prod: dequeueBuffer 行454
    Prod->>Core: 行289 判断 mFreeSlots.empty
    alt 有空闲槽
        Prod->>Core: 行292 取 begin 槽 行293 从 free 集合移除
    else 无空闲槽
        Prod->>Prod: 行412 判断 mDequeueBufferCannotBlock 或 mAsyncMode
        alt 可阻塞
            Prod-->>App: 等待槽可用
        else 不可阻塞
            Prod-->>App: 行524 打日志 no available buffer slots
        end
    end
    Prod->>Prod: 行622 尺寸或格式变化 重新分配 allocating a new buffer for slot
    Prod->>Prod: 行681 打印 returning slot 与 flags
    alt fence 超时
        Prod->>Prod: 行673 waiting for fence 行676 timeout waiting for fence
    end
    Prod-->>App: 行94 requestBuffer 取真实 buffer 对象
    Note over App: 拿到槽不等于可立刻画 需等 fence 就绪
```
**看图要点**：无空闲槽时行 412 按 mDequeueBufferCannotBlock 或 mAsyncMode 决定阻塞还是打日志行 524，行 673 与 676 提醒即使拿到槽也要等 fence 就绪。

- **自测问题**：`dequeueBuffer` 返回成功等于「可以立刻画」吗？（不等于，还要等 acquire fence 就绪，见行 673。）

---

## Stage 3：生产者 queue / cancel——交回与放弃是两条路

- **打开哪个文件**：`源码根目录\frameworks\native\libs\gui\BufferQueueProducer.cpp`
- **行号区间**：行 882、903、939–947、960、1041、1081、1165、742
- **先看什么（带着问题）**：
  1. `queueBuffer` 的入参里 fence 叫什么？它为什么不能是 NULL？
  2. buffer 进入的是「队列」还是「空闲槽集合」？
  3. `cancelBuffer` 之后槽去哪了？
- **答案要点（读完核对）**：
  1. 行 882 `queueBuffer(int slot, ...)`；行 903 `fence is NULL` 直接报错。该 fence 是「App 画完」的 release fence，交回后由消费者等待。
  2. 行 939/943/947 分别校验队列已弃用、无生产者、槽不属于生产者、`queued without requesting`；行 1041 与 1081 `mCore->mQueue.push_back(item)`——**进的是帧队列，不是空闲槽**。
  3. 行 1165 `cancelBuffer(int slot, const sp<Fence>& fence)`；行 742 `mCore->mFreeSlots.insert(slot)` 把槽直接放回空闲集合，**不进队列**。这是「画到一半不要了」的异常路径。
  4. 行 960 的 `queueBuffer` 日志含 slot / frameNumber / time / dataSpace，是 `dumpsys` 槽状态的信息来源。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App
    participant Prod as BufferQueueProducer.cpp
    participant Core as BufferQueueCore
    App->>Prod: queueBuffer slot 行882
    alt fence 为 NULL
        Prod-->>App: 行903 直接报错
    else fence 有效
        Prod->>Prod: 行939 到 947 校验队列与生产者及槽归属
        Prod->>Core: 行1041 与 1081 mQueue.push_back 进帧队列
        Prod-->>App: 行960 日志 slot frameNumber time dataSpace
    end
    alt 放弃这块 buffer
        App->>Prod: cancelBuffer 行1165
        Prod->>Core: 行742 mFreeSlots.insert 直接回空闲集合
        Note over Core: 不进 mQueue 消费者看不到
    end
    Note over Prod: queueBuffer 的 fence 是 App 画完的 release fence 交回后由消费者等待
```
**看图要点**：queueBuffer 行 882 在行 903 拒绝 NULL fence 并经行 1041 与 1081 进 mQueue，cancelBuffer 行 1165 经行 742 直接回 mFreeSlots 不进队列。

- **自测问题**：`cancelBuffer` 会让 SF 看到新的一帧吗？（不会，它没有 push 到 mQueue，只是归还槽位。）

---

## Stage 4：消费者 acquire / release——取走与归还

- **打开哪个文件**：`源码根目录\frameworks\native\libs\gui\BufferQueueConsumer.cpp`
- **行号区间**：行 78、101、166、224、261、270、442、450、470、496
- **先看什么（带着问题）**：
  1. 消费者从哪里取帧？取之前要等什么？
  2. `acquireBuffer` 有哪些「不取」的策略分支？
  3. `releaseBuffer` 归还后，谁可以复用这个槽？
- **答案要点（读完核对）**：
  1. 行 78 `acquireBuffer(BufferItem* outBuffer, ...)`；行 270 日志 `acquiring { slot=... }`。取帧时等待的是队列里 buffer 携带的 fence（生产者侧叫 release，消费者侧叫 acquire）。
  2. 行 101 `max acquired buffer count reached`——消费者持有上限；行 166/174 `nodrop` / `drop` 策略；行 213 `defer`，行 224 `accept`，行 261 `front buffer is not droppable`。**不是有帧就一定取**，策略由消费者配置决定。
  3. 行 442 `releaseBuffer(int slot, uint64_t frameNumber, ...)`；行 450 校验 fence 非空、行 470 防止重复释放、行 496 日志 `releasing slot`。归还后槽回到空闲集合，下一轮 `dequeueBuffer`（Stage 2）可复用。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger Layer
    participant Cons as BufferQueueConsumer.cpp
    participant Core as BufferQueueCore
    participant Prod as BufferQueueProducer.cpp
    SF->>Cons: 取新帧
    Cons->>Core: acquireBuffer 行78
    alt 消费者持有已达上限
        Cons-->>SF: 行101 max acquired buffer count reached
    else 有帧可取
        Cons->>Cons: 行166 行174 nodrop 或 drop 策略
        alt defer
            Cons-->>SF: 行213 defer 暂不取
        else accept
            Cons->>Cons: 行224 accept 行261 front buffer is not droppable
            Cons-->>SF: 行270 acquiring 日志 slot
        end
    end
    SF->>Cons: 合成完成归还
    Cons->>Cons: releaseBuffer 行442 行450 校验 fence 非空 行470 防重复释放
    Cons->>Core: 行496 releasing slot 槽回空闲集合
    Core-->>Prod: 下一轮 dequeueBuffer 可复用
```
**看图要点**：acquireBuffer 行 78 有行 101 的持有上限、行 166 与 174 的 drop 策略、行 213 的 defer 与行 224 的 accept 分支，releaseBuffer 行 442 经行 450 与 470 校验后在行 496 还原槽位。

- **自测问题**：acquire 与 release 的成员方法定义在哪个文件？（`BufferQueueConsumer.cpp`，与 Producer 分离——「状态在 Core、操作分两端」。）

---

## Stage 5：生产端门面——App 眼里的「画布」是什么

- **打开哪个文件**：
  - `源码根目录\frameworks\base\core\java\android\view\Surface.java` 行 456、484、510
  - `源码根目录\frameworks\native\libs\gui\Surface.cpp` 行 680、1229、2515、2610
- **先看什么（带着问题）**：
  1. `lockCanvas` / `unlockCanvasAndPost` 在 Java 与 native 两侧分别对应什么？
  2. ANativeWindow 的 `dequeueBuffer` / `queueBuffer` 在 Surface.cpp 的哪几行？
  3. App 拿到的是新 buffer 还是复用槽？
- **答案要点（读完核对）**：
  1. `Surface.java:456 lockCanvas(Rect)`、`484 unlockCanvasAndPost`、`510 nativeUnlockCanvasAndPost`；native 侧 `Surface.cpp:2515 Surface::lock`、`2610 Surface::unlockAndPost`。**「画布」是 BufferQueue 生产者端的语法糖**。
  2. `Surface.cpp:680 Surface::dequeueBuffer`、`1229 Surface::queueBuffer`；另有 `dequeueBuffers` / `queueBuffers` 批量路径（方法级，未逐行核实）。
  3. 多半是复用槽（Stage 2 行 622 才重新分配），所以 `lockCanvas` 返回的脏区域未必是空的——需要重绘或用 damage 区域标注。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant App as App
    participant Java as Surface.java
    participant Native as Surface.cpp
    participant Prod as BufferQueueProducer
    App->>Java: lockCanvas 行456
    Java->>Native: 经 JNI 到 Surface.cpp lock 行2515
    Native->>Prod: dequeueBuffer 行680
    Prod-->>Native: 多半复用槽 行622 才重新分配
    Native-->>App: 返回 Canvas 可绘制
    App->>Java: unlockCanvasAndPost 行484
    Java->>Native: nativeUnlockCanvasAndPost 行510
    Native->>Prod: unlockAndPost 行2610 内部走 queueBuffer
    Native->>Native: Surface.cpp queueBuffer 行1229
    Note over App: 脏区域未必为空 需重绘或用 damage 标注
```
**看图要点**：Java 侧 Surface.java 行 456、484、510 对应 native 侧 Surface.cpp 行 2515、2610，最终落到行 680 的 dequeueBuffer 与行 1229 的 queueBuffer，画布只是 BufferQueue 生产者端的语法糖。

- **自测问题**：一个 Surface 背后有几个 BufferQueue？（一个；Surface 持生产者端，SF 的 Layer 持消费者端。）

---

## 缓冲槽数演算任务（必须自己做一遍）

所有数值依据：`BufferQueueCore.cpp:120/121/122/233-263`、`BufferQueueDefs.h:25`。

### 任务 A：64 → 2/3 是怎么收紧的

给定：`NUM_BUFFER_SLOTS = 64`；`mMaxAcquiredBufferCount = 1`；`mMaxDequeuedBufferCount = 1`。

按 `BufferQueueCore.cpp:255-262` 的公式计算 `getMaxBufferCountLocked()`：

1. **同步模式**（`mAsyncMode=false` 且 `mDequeueBufferCannotBlock=false`）：`1 + 1 + 0 = 2`，再 `min(64, 2) = 2` → **实际 2 个槽（双缓冲）**。
2. **异步/不可阻塞模式**：`1 + 1 + 1 = 3`，`min(64, 3) = 3` → **实际 3 个槽（三缓冲）**。
3. **若消费者把 `mMaxAcquiredBufferCount` 提到 2**（同步）：`2 + 1 + 0 = 3` → 3 个槽。

**演算题**：某 App 用同步模式但消费者 `setMaxAcquiredBufferCount(2)`，实际槽数是多少？若再打开 `mAsyncMode` 呢？
**答案**：前者 3；后者 `2 + 1 + 1 = 4`。注意仍受 `mMaxBufferCount=64` 的 `min` 限制（行 259–260）。

### 任务 B：槽数 ≠ 队列深度

给定：3 个槽，当前状态为「槽0 被 App dequeue 正在画、槽1 已 queue 在队列中、槽2 被 SF acquire 正在合成」。

**演算题**：此刻 `mQueue` 里有几项？空闲槽集合有几个？
**答案**：`mQueue` 只有 1 项（槽1，依据行 1041 的 push_back）；空闲槽为 0（槽0 DEQUEUED、槽1 QUEUED、槽2 ACQUIRED）。**槽是物理缓冲，队列是已提交待消费的帧**——两者不能混为一谈。

### 任务 C：掉帧与在途缓冲

沿用 03 陪读的 60Hz 帧预算 16.67ms。设 App 绘制耗时偶发 20ms。

**演算题**：双缓冲（2 槽）与三缓冲（3 槽）分别怎样？
**答案**：双缓冲下 20ms > 16.67ms，画完时另一槽仍被 SF 占用 → 无空闲槽可写，本帧丢。三缓冲多一个在途槽（任务 A 的第 2 种情况），App 画完 20ms 时仍有槽可复用 → 不丢，但显示时间晚一帧（约 16.67ms）。**结论：三缓冲把「丢帧」换成「延迟一帧」；持续超帧照样丢。**

**缓冲槽数演算时序图**：
```mermaid
sequenceDiagram
    participant Calc as 槽数演算
    participant Core as BufferQueueCore.cpp 行120 到 122 行233 到 263
    participant Defs as BufferQueueDefs.h 行25
    Calc->>Defs: 取 NUM_BUFFER_SLOTS 等于 64
    Calc->>Core: 取 mMaxAcquiredBufferCount 等于 1 与 mMaxDequeuedBufferCount 等于 1
    Calc->>Core: 按行255 getMaxBufferCountLocked 公式计算
    alt 同步模式
        Core-->>Calc: 1 加 1 加 0 得 2 再 min 64 得 2 个槽
    else 异步或不可阻塞
        Core-->>Calc: 1 加 1 加 1 得 3 再 min 64 得 3 个槽
    end
    Calc->>Calc: 任务B 槽0 DEQUEUED 槽1 QUEUED 槽2 ACQUIRED
    Note over Calc: mQueue 只有槽1 一项 空闲槽为 0
    Calc->>Calc: 任务C 60Hz 预算 16.67ms 绘制耗时 20ms
    alt 双缓冲 2 槽
        Calc-->>Calc: 无空闲槽 本帧丢
    else 三缓冲 3 槽
        Calc-->>Calc: 多一个在途槽 不丢但晚一帧约 16.67ms
    end
```
**看图要点**：槽数演算从行 120 到 122 的初值与行 255 到 262 的收紧公式出发，任务 B 区分物理槽与 mQueue，任务 C 说明三缓冲把丢帧换成延迟一帧。

---

## 卡点清单（本基线最容易看漏 / 看错的点）

1. **`mMaxBufferCount` 初值是 64 不是 2/3**（`BufferQueueCore.cpp:120` + `BufferQueueDefs.h:25`）。原专题「默认 2–3」说的是**收紧后的实际值**（行 255–262），不是字段初值。这是最容易被追问的点。
2. **`dequeueBuffer` 成功不等于立即可写**：还要等 fence（行 673/676）。「拿到槽」和「可写」是两件事。
3. **cancel 不进队列**：行 742 直接 `mFreeSlots.insert`，与 `queueBuffer` 的 `mQueue.push_back`（行 1041/1081）是两条路。
4. **acquire 有策略分支**：行 166/174/213/224/261 的 drop/defer/accept 决定「有帧是否取」，不是无条件取。
5. **Fence 双重名字**：生产者侧 release = 消费者侧 acquire；本基线行 903（`queueBuffer` 的 fence 不能为 NULL）与 `Consumer.cpp:78` 的等待是一对。
6. **`Surface.lockCanvas` 到 native 的映射**：Java 在 `Surface.java:456/484/510`，native 在 `Surface.cpp:2515/2610`，不要只查一个文件。
7. **Gralloc / Fence 内核实现属边界**：DMA-BUF、Ion、sync_file 的具体实现不在本陪读范围，只讲「内存从哪来」「何时可读写」。
8. **行号仅对 `源码根目录` 有效**：厂商分支可能改动 Producer/Consumer 的策略分支，换分支先 Grep 方法名。

---

## 通关标准

- 能讲出主链：**dequeue → 绘制 → queue → acquire → 合成 → release → 回到空闲**，并说出每一步所在文件与行号。
- 能指出关键分支：`mFreeSlots.empty()`（Producer.cpp:289）、`mQueue.push_back`（1041/1081）、`mFreeSlots.insert`（742）、`acquire` 的 drop/defer 策略（Consumer.cpp:166/213/224）。
- 能**独立算出**：64 如何收紧到 2/3/4；给定三槽状态能说出队列深度与空闲槽数；双缓冲与三缓冲在 20ms 绘制下的不同结果。
- 能回答全部 5 个 Stage 自测问题与 3 组演算题。
- 能做一次验证：`adb shell dumpsys SurfaceFlinger --layer <窗口名>` 观察槽状态在滚动列表时随 `queueBuffer` 流转。

---

## 回到专题

- 1.1/1.2 是什么/为什么 → Stage 1、Stage 5
- 1.4 角色与对象图 → 本文第 0 节、Stage 1
- 2.1 dequeueBuffer / 2.2 queueBuffer → Stage 2、Stage 3
- 2.3 多缓冲表 → 演算任务 A、B
- 2.4 Fence 时序图 → Stage 2、Stage 4，卡点清单第 5 条
- 2.5 Gralloc → Stage 1 边界说明
- 3.1 五态图 / 3.2 三缓冲并发 → Stage 2–4、演算任务 C
- 5 新手阅读指引第 1–4 步 → Stage 1、Stage 2、Stage 4、通关标准
- 6 边界说明 / 7 模块关系图 → Stage 5 与卡点清单第 7 条

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
