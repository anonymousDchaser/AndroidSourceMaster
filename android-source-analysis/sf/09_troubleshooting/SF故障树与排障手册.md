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

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把故障表再抄一遍，而是把「知道有命令」变成「拿到一个现场现象能按五层定位并给出证据」。先用 ZPD 找到自己缺哪段脚手架，再用费曼三轮：第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到没见过的故障。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 显示链路大致是 App 画 → SF 合成 → 屏幕显示；黑屏、掉帧、花屏是不同的症状；adb 能抓 dumpsys/logcat | 不看本文能说出「为什么不能一上来就怀疑 GPU 或屏幕」 | 答不出先补 1.2 的 5 个 Why 与一句话摘要 |
| 最近发展区（借力可学会） | 五层定位（App / BufferQueue / SF / HWC / 面板）、`MessageQueue.cpp` 行 51-61 真正帧循环、BufferQueue 四个操作行号、`BufferLayerConsumer` latch、HWC validate/present/fence 行号、`--latency` 三段间隔、FrameTimeline 的 postTime/latchTime/presentTime/jankType 归因、合成回退判断 | 借助 2.1-2.7 的知识点与行号，能对每个现象说出先查哪层、用什么命令、判据是什么 | 先看一句话摘要与第 3 章定位顺序 → 合上文档为 Top 10 故障各写一句分层判据 → 只卡壳处回看对应 2.x 小节 |
| 超出当前区（暂不要求） | HWC vendor HAL 内部合成算法、GPU 驱动与面板 DSI/DP 寄存器级实现、perfetto 脚本语法细节、FrameTimeline 内核 vsyncId 对齐 | 知道它们属驱动/面板/HAL/内核边界即可 | 读第 6 章边界说明；需要时看 `sf/06_performance`、`sf/11_debugging` |

**先行组织者（读前 30 秒）**：把排障想成「查快递丢在哪一站」——包裹（一帧）要经过五个站：寄件人打包（App 绘制）、传送带（BufferQueue）、分拣中心（SF commit/composite）、出货口（HWC validate/present）、收件人（面板）；丢件时先看每个站的打卡记录（dumpsys、--latency、perfetto、FrameTimeline），别一上来就喊「收件人门坏了」。每个站都有自己的证据：寄件人有没有发货（queue 间隔）、传送带有没有归还空箱（release fence）、分拣中心有没有排班（MessageQueue 帧循环）、出货口有没有签字（present fence）、收件人有没有亮灯（背光/面板）。

**本专题 3 个代码锚点（记住这 3 处，五层定位就有落点）**：
1. 帧循环入口：`Scheduler/MessageQueue.cpp` 行 51-61 的 `handleMessage`（行 56 `commit`、行 60 `composite`、行 61 `sample`）；`SurfaceFlinger.cpp` 行 2630 的 `composite`、行 3226 的 `commitTransactions`；注意行 2362 的 `onMessageInvalidate` 在本基线是 MTK MSYNC 钩子，不是 AOSP 帧循环。
2. 数据流转入口：`BufferQueueProducer.cpp` 行 454 `dequeueBuffer` / 行 882 `queueBuffer`，`BufferQueueConsumer.cpp` 行 78 `acquireBuffer` / 行 442 `releaseBuffer`，`BufferLayerConsumer.cpp` 行 115 `updateTexImage` / 行 214 `acquireBufferLocked`。
3. HWC 上屏入口：`HWC2.cpp` 行 543 `validateDisplay` / 行 417 `presentDisplay`，`HWComposer.cpp` 行 516 `presentAndGetReleaseFences`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借五层链路起步）**：不用 BufferQueue、Fence、HWC 这些词，把「画面出问题怎么一步步查」讲明白。

**我的 30 秒人话版**：
> 屏幕上的一帧要经过五个环节：App 画出来、放进传送带交给系统、系统按前后顺序拼好、交给屏幕硬件确认怎么显示并真正输出、最后由面板点亮像素。任何一环出问题症状都不一样：卡顿可能是 App 没画完，也可能是系统拼得慢；黑屏可能是系统没拼、也可能是硬件没输出、甚至只是背光或安全内容被遮住；绿屏花屏多半是画面格式或同步没对上，不是屏幕坏了。排查就像查物流：先看每一环有没有打卡记录——有没有新画面送进来、系统有没有拿到并开始拼、硬件有没有提交、屏幕有没有输出凭证；三段打卡时间哪段间隔大，问题就在那段；再看每帧的详细记录，区分是 App 晚到还是系统晚拼。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「系统拼得慢」到底在哪个函数上看 | `Scheduler/MessageQueue.cpp` 行 51-61 的 `handleMessage` 依次 `commit`（行 56）、`composite`（行 60）、`sample`（行 61）；`composite` 在 `SurfaceFlinger.cpp` 行 2630，`commitTransactions` 行 3226（2.1 节） | 帧循环不在 MTK 的 `onMessageInvalidate` 行 2362 钩子上，排障要盯 `MessageQueue.cpp` 行 51-61 |
| 「每帧详细记录」怎么区分 App 晚还是系统晚 | 2.6 节表格：`postTime`（App 入队）、`latchTime`（SF latch）、`presentTime`（HWC 上屏）；`presentType=Late` 配合 `latchTime - postTime` 或 `presentTime - latchTime` 判断归属；`jankType` 有 `APP_DEADLINE_MISSED`、`SURFACE_FLINGER_DEADLINE_MISSED`、`PREDICTION_ERROR` | 看 FrameTimeline：哪一段差值大、jankType 指谁，就能归因到 App、SF 或 HWC/相位 |
| 「硬件没输出/屏幕没亮」怎么分 | `HWC2.cpp` 行 543 `validateDisplay` 与行 417 `presentDisplay`，`HWComposer.cpp` 行 516 `presentAndGetReleaseFences`；无 present 查 SF/HWC，有 present 查背光/DSI/DP/HDMI 与 present fence（2.4 节、Q2、Q8） | validate 决定哪些层硬件合成、present 提交并返回 present fence，release fence 回 BufferQueue；黑屏还要查 secure layer/DRM |

**本轮过关标准**：合上文档，能用「寄件人 → 传送带 → 分拣中心 → 出货口 → 收件人」讲清五层，并说出每一层的至少一个证据入口与一个典型症状。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出本专题最容易误判的地方。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：画面掉帧时，怎么判断是 App 出帧慢还是 SF 合成慢？App 没出新帧时 SF 在干嘛？
   - **答**：用 `dumpsys SurfaceFlinger --latency <Surface名>` 看 queue/acquire/present 三段间隔：queue 间隔大是 App 出帧慢，acquire/latch 间隔大是 SF 慢/被阻塞，present 间隔大是 HWC/显示链路慢；再用 `dumpsys gfxinfo <包名>` 看 App 主线程/渲染线程耗时，perfetto 的 FrameTimeline `presentType` 与 2.6 节字段归因。App 没 queue 新帧时 SF 会重复合成旧帧，不要误判为 SF 慢。
   - **源码证据**：2.5 节判据、2.6 节视图、Q1、8.1 节第 2 条。
2. **追问**：`dequeueBuffer` 卡住/持续掉帧，为什么最先怀疑消费者没归还缓冲？
   - **答**：`BufferQueueProducer::dequeueBuffer`（行 454）会等 free slot 而不是忙等；如果消费者长期不 `releaseBuffer`（`BufferQueueConsumer.cpp` 行 442 对应释放，`BufferLayerConsumer` latch 后由 SF 归还），槽位耗尽生产者就卡住。release fence 不 signal 也会让 buffer 无法复用，表现为持续掉帧。要看 `dumpsys SurfaceFlinger` 的 buffer 状态、fence、槽位数量与 `maxBufferCount`。
   - **源码证据**：2.2 节常见故障表、2.3 节排障要点、Q4、Q5。
3. **追问**：HWC 回退 Client 合成一定是 bug 吗？什么情况要当问题查？
   - **答**：不一定，能力不足时回退是正常策略；关键看是否异常频繁：偶发可接受，持续回退会导致 GPU/功耗升高。判断步骤是看回退 layer 数量与类型、是否持续、看 HWC 日志与 composition type、对比关闭/开启某 feature（HDR/缩放/圆角）后的行为；常见根因有格式不支持（10bit/HDR）、缩放超限、layer 数超限、secure/protected 内容、虚拟屏路径。
   - **源码证据**：2.7 节、Q7、8.1 节第 3 条。
4. **追问**：黑屏但系统有声音、触摸正常，查什么？能不能直接说是 SF 没合成？
   - **答**：不能。先看 `dumpsys SurfaceFlinger` 的 display 是否 active、power mode、layer 可见性；`--latency` 看有没有 present，没有则查 SF/HWC，有则查背光/DSI/DP/HDMI 与 present fence；secure layer/DRM 也可能导致黑屏但有声（Q2）；8.4 陷阱明确「黑屏就是 GPU 坏了」不成立。
   - **源码证据**：Q2、8.1 节第 5 条、8.4 节陷阱。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「掉帧就是 SF 慢」→ 先看 App 有没有 queue 新帧（8.4 节陷阱、Q1 加分项）。
- **反例 2**：「黑屏就是 GPU/面板坏了」→ 背光/面板/secure layer/HWC 都要查（8.1 节第 5 条）。
- **反例 3**：「HWC 回退就是 bug」→ 能力不足回退是正常策略，看是否异常频繁（8.1 节第 3 条）。
- **反例 4**：「忽略 release fence 没关系」→ buffer 不复用会持续掉帧（8.1 节第 4 条、Q5）。
- **反例 5**：「行 2362 的 `onMessageInvalidate` 就是帧循环」→ 错，本基线是 MTK MSYNC 钩子，真正入口在 `MessageQueue.cpp` 行 51-61（8.1 节第 1 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会背命令，说不出每层「查什么现象、看什么判据」 → 回看第 3 章定位顺序与 2.5/2.6。
2. 把 `acquire fence` 与 `release fence` 方向说反，或讲不清不 signal 的后果 → 回看 Q5、2.2 节。
3. 不知道 `MessageQueue.cpp` 行 51-61 与行 2362 的区别 → 回看 2.1 节与 8.1 节第 1 条。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘五层故障树」讲清 SF 排障，并能把「分层取证 → 命令判据 → 归因」迁移到没见过的现场故障。

**三句话压缩版**：
1. **是什么**：显示问题先分清 App、BufferQueue、SF、HWC、面板五层哪一段没走通，用 `dumpsys SurfaceFlinger`、`--latency`、perfetto 三条证据链取证。
2. **怎么走**：`dumpsys SurfaceFlinger` 看 display/layer/power mode/合成类型 → `--latency <Surface名>` 看 queue/acquire/present 三段间隔 → perfetto（`adb shell perfetto -o /data/misc/perfetto-traces/sf.pftrace -t 10s sched gfx view`）看 commit/composite/present 耗时与 fence → `--timestats -dump` 与 `dumpsys gfxinfo <包名>` 做 FrameTimeline 归因 → HWC/vendor 日志（`adb logcat -s SurfaceFlinger HWC2 HWComposer`）。
3. **为什么/边界**：帧循环在 `MessageQueue.cpp` 行 51-61（commit 56 → composite 60 → sample 61），BufferQueue 背压看行 454/882 与 78/442，latch 看 `BufferLayerConsumer` 行 115/214，HWC 看 HWC2 行 543/417 与 `HWComposer` 行 516；驱动/面板寄存器、HWC 内部算法属边界。

**口述版板书（不看源码，在纸上按顺序画）**：
- 竖着画五层：App（gfxinfo，queue 间隔）、BufferQueue（454/882、78/442，fence/槽位/背压）、SF（`MessageQueue 51-61`、commit 3226、composite 2630、`BufferLayerConsumer 115/214`）、HWC（HWC2 543/417、`HWComposer 516`）、面板（背光/DSI/DP/present fence）；每层右边写一个症状（黑屏/花屏/卡死/掉帧）与一个命令；右下角写三条证据链：dumpsys、--latency、perfetto。

**迁移题（换场景仍用同一框架）**：
- 问题：录屏文件花屏，但主屏显示正常，用本文框架怎么查？
   - 参考思路：主屏正常说明 App、SF 合成、HWC 主屏链路大体通，问题集中在 VirtualDisplay/录屏这条输出路径：查 VirtualDisplay 的 output surface、buffer 格式、consumer 是否 release；看 SF 是否为虚拟屏走了 composition engine/GPU 路径；录屏还要看 MediaCodec 输入 Surface 的格式与 PTS；secure layer 默认不出现在虚拟屏属正常行为（Q9）。
   - **参考思路的正确性提示**：VirtualDisplay 与 MediaCodec 细节属 Q9 与 HAL/媒体边界描述，本基线未给行号；答题时给排查路径即可。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出五层故障树并标出 51-61 / 454 / 882 / 78 / 442 / 543 / 417 / 516 八个锚点，各配一个命令。
2. 给定「画面间歇卡顿」，写出从 `dumpsys SurfaceFlinger --latency <Surface名>` 到 gfxinfo 与 `--timestats -dump` 的完整归因步骤。
3. 解释「为什么行 2362 不是帧循环」「为什么 release fence 不 signal 会持续掉帧」。

**回到原文补课路径**：
- 帧循环与 BufferQueue：重读 2.1-2.3、第 5 章第 2-3 步。
- HWC 与回退：重读 2.4、2.7、Q7-Q8。
- 掉帧归因与 View 工具：重读 2.5-2.6、Q1/Q5、8.2 调试入口；性能方法见 `sf/06_performance`，调试手册见 `sf/11_debugging`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
