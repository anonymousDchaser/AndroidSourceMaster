# SF 故障树与排障手册（功能 09）

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 深度案例库：本文是「症状速查表」；10 个从发现、取证到修复的完整模拟故障复盘见 [perf_debug 深度案例库](../../perf_debug/06_deep_cases/README.md)。

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`Scheduler/MessageQueue.cpp`、`BufferLayerConsumer.cpp`、`DisplayHardware/HWComposer.cpp`、`DisplayHardware/HWC2.cpp`、`frameworks/native/libs/gui/BufferQueueProducer.cpp`、`BufferQueueConsumer.cpp`。
> 一句话摘要：显示问题先分清是 **App 没画、BufferQueue 没流通、SF 没合成、HWC 没上屏** 哪一段。`dumpsys SurfaceFlinger` + `--latency` + perfetto 是三条最有效的证据链；不要一上来就怀疑 GPU 或屏幕。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

SurfaceFlinger 是显示合成的总调度：

| 阶段 | 关键动作 | 关键对象 |
|---|---|---|
| 收帧 | App/Surface 把 buffer 入队 | `BufferQueueProducer::queueBuffer` |
| 合成 | SF 在 VSync 后 latch、合成 | `SurfaceFlinger::composite`、`HWComposer` |
| 上屏 | HWC present + release fence | `HWComposer::presentAndGetReleaseFences`、`HWC2::Display::presentDisplay` |
| 回收 | 消费者 release buffer | `BufferQueueConsumer::releaseBuffer` |

**排障的本质**：判断「这一帧卡在哪一段」。卡在 App 是绘制/掉帧；卡在 BufferQueue 是 buffer 不足/未 release；卡在 SF 是合成/锁；卡在 HWC 是 validate/present/fence。

### 1.2 为什么（Why）——为什么要分层

1. **掉帧不等于 SF 慢**：App 主线程/GPU 慢也会让 SF 没新帧可合成。
2. **黑屏不等于没合成**：可能合成了但 HWC 没上屏，或 layer 不可见/alpha=0。
3. **花屏/绿屏常是格式/stride/fence**：不是「GPU 坏了」。
4. **BufferQueue 是背压核心**：生产快、消费慢会耗尽槽位，最终 dequeue 阻塞。
5. **HWC 失败会回退 Client 合成**：画面可能仍然对，但功耗/性能变差，需要看 `HWC2` 错误与 fallback 日志。

### 1.3 怎么做（How）

一句话：**先看 `dumpsys SurfaceFlinger` 的 displays/layers 状态 → 再看 `--latency` 判断是 App 掉帧还是 SF 掉帧 → 再用 perfetto 看 commit/composite/present 的耗时与 fence → 最后按层修。**

```mermaid
graph TD
    APP["App 绘制"]
    BQ["BufferQueue"]
    SF["SurfaceFlinger commit 与 composite"]
    HWC["HWC validate 与 present"]
    PANEL["显示面板"]
    APP -->|queueBuffer| BQ
    BQ -->|acquireBuffer| SF
    SF -->|present| HWC
    HWC -->|release fence| BQ
    HWC --> PANEL
```

**评述**：`release fence` 回到 BufferQueue 才表示这块 buffer 可复用；fence 不 signal，生产者就会卡在 `dequeueBuffer`。

---

## 2. 核心代码剖析

### 2.1 知识点一：真正的一帧循环在 MessageQueue，不在 MTK 钩子

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/MessageQueue.cpp 行 51-61（实测）
void MessageQueue::Handler::handleMessage(const Message&) {
    mFramePending.store(false);
    const nsecs_t frameTime = systemTime();
    auto& compositor = mQueue.mCompositor;
    if (!compositor.commit(frameTime, mVsyncId, mExpectedVsyncTime)) {   // 行 56
        return;
    }
    compositor.composite(frameTime, mVsyncId);                            // 行 60
    compositor.sample();                                                  // 行 61
}
```

**这段在做什么**：VSync 到达后，SF 先 `commit` 事务（应用 layer 属性），再 `composite`（合成），再 `sample`（统计）。`SurfaceFlinger::composite` 在 `SurfaceFlinger.cpp:2630`，`commitTransactions` 在 `:3226`。

**本基线校正**：`SurfaceFlinger.cpp:2362` 的 `onMessageInvalidate` 是 MTK `MSYNC` 钩子，不是 AOSP 的帧循环入口；排障时不要在这里下结论。

**排障用法**：

```bash
adb shell dumpsys SurfaceFlinger | sed -n '/Displays/,/Layers/p'
adb shell dumpsys SurfaceFlinger --latency <Surface名>
```

### 2.2 知识点二：BufferQueue 的入队/出队/释放

```cpp
// frameworks/native/libs/gui/BufferQueueProducer.cpp 行 454 / 882（实测）
status_t BufferQueueProducer::dequeueBuffer(int* outSlot, sp<android::Fence>* outFence, ...);
status_t BufferQueueProducer::queueBuffer(int slot, const QueueBufferInput& input, ...);
// frameworks/native/libs/gui/BufferQueueConsumer.cpp 行 78 / 442（实测）
status_t BufferQueueConsumer::acquireBuffer(BufferItem* outBuffer, nsecs_t expectedPresentTime);
status_t BufferQueueConsumer::releaseBuffer(int slot, uint64_t frameNumber, ...);
```

**这段在做什么**：生产者 `dequeue` 拿空槽 → 填内容 → `queue` 入队；消费者 `acquire` 取帧 → 用完 `release` 回槽。槽位数量、fence、背压都在这里。

**常见故障**：

| 现象 | 可能原因 | 证据 |
|---|---|---|
| 生产者 dequeue 卡住 | 消费者长期不 release / 槽位耗尽 | `dumpsys SurfaceFlinger` 的 buffer 状态、fence |
| 画面撕裂 | fence 使用错误/未等 acquire fence | perfetto fence 时间线 |
| 绿屏/花屏 | 格式/stride/usage 不匹配 | `dumpsys SurfaceFlinger` 的 format、gralloc 日志 |
| BufferQueue 泄漏 | 多次 queue 未 release | `dumpsys SurfaceFlinger --proto`、内存增长 |

### 2.3 知识点三：BufferLayerConsumer 的 latch 与 fence

```cpp
// frameworks/native/services/surfaceflinger/BufferLayerConsumer.cpp 行 115 / 214（实测）
status_t BufferLayerConsumer::updateTexImage(BufferRejecter* rejecter, nsecs_t expectedPresentTime, ...);
status_t BufferLayerConsumer::acquireBufferLocked(BufferItem* item, nsecs_t presentWhen, ...);
```

**这段在做什么**：SF 作为消费者，从 BufferQueue 取 App 的 buffer；`updateTexImage` 把它 latch 成当前帧，`acquireBufferLocked` 处理 present time 与 fence。

**排障要点**：

- `updateTexImage` 没被调用 → SF 没收到新帧/事务没提交。
- `acquireBufferLocked` 超时 → 生产者没 queue 或 fence 没 signal。
- latch 了旧帧 → App 没 queue 新帧（App 掉帧），不是 SF 重复合成。

### 2.4 知识点四：HWC validate / present / release fence

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 543 / 417（实测）
auto intError = mComposer.validateDisplay(mId, expectedPresentTime, &numTypes, &numRequests); // 行 543
auto intError = mComposer.presentDisplay(mId, &presentFenceFd);                               // 行 417
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 516（实测）
status_t HWComposer::presentAndGetReleaseFences(...);
```

**这段在做什么**：`validateDisplay` 让 HWC 决定哪些 layer 走 device 合成、哪些回退 client；`presentDisplay` 提交并返回 present fence；`presentAndGetReleaseFences` 收集每条 layer 的 release fence 给 BufferQueue。

**常见故障**：

- validate 失败 → 合成策略回退/黑屏；看 HWC 错误与 `--validate` 日志。
- present 超时 → 面板/DSI/DP 链路；看 present fence 与 HWC vendor 日志。
- release fence 不 signal → buffer 无法复用，生产者卡死；看 fence 时间线。

### 2.5 知识点五：掉帧归因——App 还是 SF

```bash
# 1. 看某层最近 128 帧的 present 时间
adb shell dumpsys SurfaceFlinger --latency <Surface名>
# 2. 看全局帧统计
adb shell dumpsys SurfaceFlinger --timestats -dump
# 3. 抓 perfetto/systrace
adb shell perfetto -o /data/misc/perfetto-traces/sf.pftrace -t 10s sched gfx view
```

**判据**：

- `--latency` 中「queue 时间」间隔大 → App 出帧慢。
- 「acquire/latch 时间」间隔大 → SF 合成慢/被阻塞。
- 「present 时间」间隔大 → HWC/显示链路慢。
- FrameTimeline 的 `PresentType` 能区分「App 掉帧」与「SF 掉帧」。

### 2.6 知识点六：FrameTimeline 把 jank 归因到具体阶段

FrameTimeline 把一帧拆成 `SurfaceFrame` 与 `DisplayFrame` 两条时间线：

| 时间点 | 含义 | 谁负责 |
|---|---|---|
| `postTime` | App 把 buffer 入队 | App |
| `latchTime` | SF 取到并 latch | SF |
| `presentTime` | HWC 上屏 | HWC/显示 |
| `gpuCompletedTime` | GPU 完成渲染 | App/GPU |
| `presentType` | On-time / Late / Early | 框架判定 |

**判据**：

- `presentType=Late` 且 `latchTime - postTime` 大 → App 出帧晚。
- `presentType=Late` 且 `presentTime - latchTime` 大 → SF/HWC 慢。
- `jankType` 含 `APP_DEADLINE_MISSED` → App 主线程/渲染线程超时。
- `jankType` 含 `SURFACE_FLINGER_DEADLINE_MISSED` → SF 合成超时。
- `jankType` 含 `PREDICTION_ERROR` → VSync 预测/相位问题。

**取证命令**：

```bash
adb shell dumpsys SurfaceFlinger --timestats -dump
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell perfetto -o /data/misc/perfetto-traces/jank.pftrace -t 10s sched gfx view
```

**评述**：`--latency` 只能看三段间隔，FrameTimeline 才能给出「为什么晚」；两者结合，基本可以把 jank 归因到 App、SF 或 HWC。

### 2.7 知识点七：合成回退的代价与判断

HWC `validateDisplay` 返回 client composition 时，SF 会用 GPU 合成。判断是否异常：

1. 看回退的 layer 数量与类型：单个 video/secure layer 回退可能是能力限制；全屏回退通常是配置/格式错误。
2. 看是否持续：偶发回退可接受，持续回退会导致 GPU/功耗升高。
3. 看 HWC 日志与 `dumpsys SurfaceFlinger` 的 composition type。
4. 对比关闭/开启某个 feature（如 HDR、缩放、圆角）后的行为。

**常见根因**：格式不支持（10bit/HDR）、缩放比例超限、layer 数量超限、secure/protected 内容、虚拟屏路径。

---

## 3. 执行流程与故障定位（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as App
    participant BQ as BufferQueue
    participant SF as SurfaceFlinger
    participant HWC as HWC
    participant PANEL as 面板
    APP->>BQ: dequeueBuffer 与 queueBuffer
    SF->>BQ: acquireBuffer 与 updateTexImage
    SF->>SF: commit 与 composite
    SF->>HWC: validateDisplay 与 presentDisplay
    HWC->>PANEL: 上屏
    HWC-->>BQ: release fence
```

**定位顺序**：

1. `dumpsys SurfaceFlinger`：display 是否 active、layer 是否可见、合成类型。
2. `--latency`：App/SF/HWC 哪段间隔大。
3. perfetto：commit/composite/present 的耗时与 fence。
4. `dumpsys gfxinfo`：App 主线程/渲染线程是否掉帧。
5. HWC/vendor 日志：validate/present 错误。

---

## 4. 典型故障 Top 10 与排查答案

### Q1. 画面掉帧，怎么判断是 App 还是 SF？
**常考厂商**：小米 / OPPO / 游戏厂
**考点**：掉帧归因
**答案**：
- `dumpsys SurfaceFlinger --latency <Surface>` 看 queue/acquire/present 三段间隔。
- `dumpsys gfxinfo <包名>` 看 App 主线程/渲染线程耗时。
- perfetto 的 FrameTimeline 看 `PresentType`（App/SF 掉帧）。
- **加分项**：App 没 queue 新帧时，SF 会重复合成旧帧，不要误判为 SF 慢。

### Q2. 黑屏但系统有声音/触摸正常，怎么查？
**常考厂商**：车厂 / 电视
**考点**：显示链路分层
**答案**：
- `dumpsys SurfaceFlinger` 看 display 是否 active、power mode、layer 可见性。
- `--latency` 看是否有 present；没有则查 SF/HWC。
- 查 backlight/DSI/DP/HDMI 与 HWC present fence。
- **加分项**：secure layer/DRM 也可能导致黑屏但有声。

### Q3. 绿屏/花屏/条纹，常见原因是什么？
**常考厂商**：MTK / 车厂
**考点**：格式/stride/fence
**答案**：
- 格式不匹配（NV12/NV21、RGB/BGR、10bit）→ 颜色错。
- stride/裁剪未按 gralloc 对齐 → 条纹/错位。
- fence 未等 → 撕裂/花屏。
- 查 `dumpsys SurfaceFlinger` 的 format、gralloc 日志、HWC 输入格式。
- **加分项**：PRIVATE 格式不要按 YUV 解读。

### Q4. BufferQueue 卡死/dequeue 超时，怎么定位？
**常考厂商**：字节 / 车厂
**考点**：背压
**答案**：
- 看消费者是否 release：`dumpsys SurfaceFlinger` 的 buffer 状态、fence。
- 看槽位数量与 `maxBufferCount`；生产者快、消费者慢会耗尽。
- 查是否有 layer 被移除但 buffer 未回收。
- **加分项**：`BufferQueueProducer::dequeueBuffer`（454）会等 free slot，不是忙等。

### Q5. acquire/release fence 超时意味着什么？
**常考厂商**：华为 / 车厂
**考点**：fence 语义
**答案**：
- acquire fence：生产者等它才能写；release fence：消费者等它才能读。
- 超时说明上游 GPU/HWC 没完成，或 fence fd 泄漏/未 close。
- perfetto 看 fence 时间线；HWC 日志看 present fence。
- **加分项**：release fence 不 signal 会导致 buffer 无法复用，表现为持续掉帧。

### Q6. VSync 异常/相位错乱，怎么查？
**常考厂商**：游戏厂 / 车厂
**考点**：VSync 与 Scheduler
**答案**：
- `dumpsys SurfaceFlinger` 看 vsync period、config、phase。
- 查 `Scheduler/` 的 VSync 配置与 `FrameRateOverrideMappings`。
- 用 perfetto 看 VSync 与 commit/composite 的对齐。
- **加分项**：多屏/可变刷新率下，每个 display 的 VSync 可能不同。

### Q7. 为什么 HWC 会回退 Client 合成？
**常考厂商**：MTK / 高通
**考点**：合成策略
**答案**：
- layer 数量/格式/缩放/保护内容超出 HWC 能力。
- `validateDisplay` 返回 client composition。
- 看 `dumpsys SurfaceFlinger` 的 composition type 与 HWC 日志。
- **加分项**：回退不一定错，但会增加 GPU 功耗；要区分「能力不足」与「配置错误」。

### Q8. HWC present 失败/超时，怎么查？
**常考厂商**：车厂 / 电视
**考点**：HWC 与显示驱动
**答案**：
- 看 `HWC2::Display::presentDisplay`（417）返回码与 present fence。
- 查 DSI/DP/HDMI 链路、面板时序、HWC vendor 日志。
- `dumpsys SurfaceFlinger` 看 display 是否 active、power mode。
- **加分项**：present 失败后 SF 可能重试/回退，画面表现为卡住或黑屏。

### Q9. 虚拟屏/录屏黑屏或花屏，怎么查？
**常考厂商**：车厂 / 会议
**考点**：VirtualDisplay
**答案**：
- 查 VirtualDisplay 的 output surface、buffer 格式、consumer 是否 release。
- 看 SF 是否为虚拟屏创建了 composition engine/GPU 路径。
- 录屏还要看 MediaCodec 输入 Surface 的格式与 PTS。
- **加分项**：secure layer 默认不会出现在虚拟屏，属正常行为。

### Q10. SurfaceFlinger 崩溃后系统表现是什么？怎么取证？
**常考厂商**：车厂 / 方案商
**考点**：SF crash
**答案**：
- 表现为黑屏/冻屏/重启；`logcat` 有 `surfaceflinger` tombstone。
- 查 `/data/tombstones/`、`dumpsys SurfaceFlinger` 最后状态、HWC 错误。
- 常见原因：HWC 调用非法、buffer/fence 生命周期错误、锁竞争。
- **加分项**：SF 崩溃会触发 Watchdog/重启，先保住 tombstone 再重启。

---

## 5. 新手阅读指引

#### 第 1 步：先看一帧怎么走
- **读什么**：`sf/02_display_pipeline`、本文第 3 章。
- **为什么读**：不知道链路就无法定位层。
- **答案要点**：App queue → BufferQueue → SF latch/composite → HWC present → release。
- **自测问题**：`release fence` 不 signal 会影响谁？

#### 第 2 步：读帧循环
- **读什么**：`Scheduler/MessageQueue.cpp:51-61`、`SurfaceFlinger.cpp:2630/3226`。
- **为什么读**：掉帧/卡顿都落在这。
- **答案要点**：commit → composite → sample；VSync 驱动。
- **自测问题**：`onMessageInvalidate` 在本基线是什么？

#### 第 3 步：读 BufferQueue
- **读什么**：`BufferQueueProducer.cpp:454/882`、`BufferQueueConsumer.cpp:78/442`、`BufferLayerConsumer.cpp:115/214`。
- **为什么读**：黑屏/花屏/卡死常在这里。
- **答案要点**：槽位、fence、背压、release。
- **自测问题**：dequeue 超时先看生产还是消费？

#### 第 4 步：读 HWC
- **读什么**：`HWC2.cpp:543/417`、`HWComposer.cpp:516`、`hwc/04_validate_present`。
- **为什么读**：validate/present/fence 是上屏最后一公里。
- **答案要点**：validate 决定合成方式，present 返回 fence，release fence 回 BufferQueue。
- **自测问题**：HWC 回退 Client 合成一定是 bug 吗？

#### 动手验证
```bash
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell dumpsys SurfaceFlinger --timestats -dump
adb shell dumpsys gfxinfo <包名>
adb shell perfetto -o /data/misc/perfetto-traces/sf.pftrace -t 10s sched gfx view
```

---

## 6. 边界说明

**深入分析**：
- SF 帧循环、BufferQueue、BufferLayerConsumer、HWC validate/present/fence、掉帧归因。

**简要说明**：
- GPU 驱动/面板/DSI 的厂商实现只讲排查入口，不展开寄存器级。
- HWC vendor HAL 的内部合成算法不展开，只讲契约与错误码。
- App 渲染细节见 `sf/06_performance` 与 `dumpsys gfxinfo`。

**明确不做**：
- 不把黑屏一律归因于 SF；背光/面板/HWC/secure layer 都可能。
- 不声称所有平台都有相同的 HWC 能力；以 `dumpsys SurfaceFlinger` 为准。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["SF 故障树"]
    SELF --> APP["App 绘制"]
    SELF --> BQ["BufferQueue"]
    SELF --> HWC["HWC"]
    SELF --> WMS["WMS Surface"]
    SELF --> GPU["GPU 与 gralloc"]
    SELF --> PANEL["面板与背光"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| App | 出帧/queue | `BufferQueueProducer.cpp:882` | 绘制与提交 |
| BufferQueue | 槽位/fence | `BufferQueueProducer.cpp:454`、`BufferQueueConsumer.cpp:78/442` | 缓冲流转与背压 |
| SF | latch/合成 | `BufferLayerConsumer.cpp:115`、`SurfaceFlinger.cpp:2630` | 合成与事务 |
| HWC | validate/present | `HWC2.cpp:543/417`、`HWComposer.cpp:516` | 硬件合成与上屏 |
| WMS | Surface 生命周期 | `wms/07_surface_lifecycle` | 窗口与 Surface 管理 |
| 面板/背光 | 最终显示 | 厂商驱动 | 物理上屏 |

**逐模块业务说明**：
- **App**：决定有没有新帧；App 不掉帧是 SF 流畅的前提。
- **BufferQueue**：决定帧能不能流转；背压会反卡 App。
- **SF**：决定合成顺序与时机；事务/latch 错会显示旧帧。
- **HWC**：决定哪些 layer 硬件合成；能力不足会回退。
- **WMS**：决定 Surface 的创建/销毁/层级；窗口状态错会导致 layer 不可见。
- **面板/背光**：决定最终亮度/时序；黑屏但合成正常时查这里。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 `onMessageInvalidate` 当 AOSP 帧循环**：本基线 2362 是 MTK MSYNC 钩子，真正循环在 `Scheduler/MessageQueue.cpp:51-61`。
2. **只看 `--latency` 不看 gfxinfo**：App 掉帧会被误判为 SF 慢。
3. **把 HWC 回退当 bug**：能力不足时回退是正常策略，关键看是否异常频繁。
4. **忽略 release fence**：buffer 不复用会持续掉帧。
5. **黑屏只查 SF**：背光/面板/secure layer/HWC 都要查。

### 8.2 调试入口

```bash
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell dumpsys SurfaceFlinger --timestats -dump
adb shell dumpsys gfxinfo <包名>
adb shell dumpsys SurfaceFlinger --display-id
adb shell perfetto -o /data/misc/perfetto-traces/sf.pftrace -t 10s sched gfx view
adb logcat -s SurfaceFlinger HWC2 HWComposer
```

### 8.3 版本差异

- Android 13 的 SF 帧循环在 `Scheduler/MessageQueue`，老版本 `SurfaceFlinger::onMessageReceived` 路径不同。
- FrameTimeline 的字段/命令随版本变化；以 `dumpsys SurfaceFlinger --timestats -dump` 实际输出为准。
- HWC AIDL/HIDL 两套实现并存时，日志 tag 不同。

### 8.4 面试陷阱

- **陷阱**：「掉帧就是 SF 慢」——先看 App 有没有 queue 新帧。
- **陷阱**：「黑屏就是 GPU 坏了」——先看 display power/backlight/HWC present。
- **高分思路**：按 App → BufferQueue → SF → HWC → 面板五层，每层给一个命令与判据。

### 8.5 与其他专题的衔接

- 一帧旅程见 `sf/02_display_pipeline`。
- BufferQueue 见 `sf/04_buffer_queue`。
- 合成策略见 `sf/05_composition`。
- HWC validate/present 见 `hwc/04_validate_present`。
- 性能与 FrameTimeline 见 `sf/06_performance`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
