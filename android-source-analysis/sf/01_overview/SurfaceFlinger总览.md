# SurfaceFlinger 总览与设计理念（功能 01）

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A
> 核心文件：`frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`SurfaceFlinger.h`、`Scheduler/EventThread.cpp`、`DisplayHardware/HWComposer.cpp`、`FrameTimeline/FrameTimeline.cpp`
> 行号均来自真实 Grep/Read；未核实细节以方法名级描述并标注边界。
>
> **本基线校正（2026-12-02 核实）**：文中沿用社区 AOSP 说法处，按以下实测事实理解——(1) `SurfaceFlinger.cpp:2706-2721` 是 `#ifdef MTK_SF_MSYNC` 厂商钩子（`MSyncTester` / `mMSyncSfApi->onMessageRefresh`），**不是** AOSP 的 `SurfaceFlinger::onMessageRefresh`；真正帧循环入口在 `Scheduler/MessageQueue.cpp:51-61`（`handleMessage` → `commit` → `composite`）。文中「onMessageRefresh 行 2709/2718」均按此理解。(2) `mMaxBufferCount` 字段初值为 64（`frameworks/native/libs/ui/include/ui/BufferQueueDefs.h:25` 的 `NUM_BUFFER_SLOTS`），文中「默认 2-3 个槽」指 `getMaxBufferCountLocked()` 收紧后的实际值。(3) 本基线相位默认 App/SF 各 1ms（`Scheduler/VsyncConfiguration.cpp:119-121`）。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

SurfaceFlinger（SF）是 Android 的**系统级合成器（system compositor）**，运行在独立的 `surfaceflinger` 进程里。它负责：

1. **接收**所有应用（以及 SystemUI、状态栏等）通过 BufferQueue 提交的图形缓冲；
2. **按图层层级（Layer / Z-order）合成**出最终一帧；
3. **经 HWC（Hardware Composer）HAL** 把合成结果交给显示设备点亮屏幕。

一句话：**它是「所有画面汇合的地方」**——App 画自己的窗，SF 把所有窗合成成屏幕上一整帧。

### 1.2 为什么（Why）

1. **为什么需要统一合成器**：屏幕只有一个，但 App 有几十个。若每个 App 直接写屏会互相覆盖且无法叠加透明度/动画/圆角。SF 统一收口后，任意窗口叠放、转场、HDR 处理都只改合成策略，不用动 App。
2. **为什么用 BufferQueue 而非直接共享内存**：生产者（App）与消费者（SF）是**异步、跨进程**的——App 绘制时 SF 可能正在合成上一帧。BufferQueue 提供「生产者先画、消费者后取、Fence 同步」的解耦模型，避免双方互相等待（详见专题 04）。
3. **为什么要有垂直同步（VSync）**：直接「画完就上屏」会产生**撕裂（tearing）**（上半屏是旧帧、下半屏是新帧）。VSync 让所有生产者/消费者按显示器刷新节拍对齐，兼顾流畅与省电（详见专题 03）。
4. **为什么把「合成」也分层（Client / Device 合成）**：纯 GPU 合成（Client）功耗高，能由显示硬件直接叠合（Device / HWC 合成）就省电省带宽——SF 在两者间动态选择（详见专题 05）。
5. **为什么 SF 独立成进程**：SF 是图形子系统的心脏，若与 system_server 同进程，任何系统服务卡死都会导致画面停摆；独立进程 + 独立 Scheduler 线程让它「与世隔绝」地按 VSync 工作。

### 1.3 怎么做（How）

一句话：**App 经 Choreographer 按 VSync 节拍绘制到 Buffer → queueBuffer 进 BufferQueue → SF 被 VSync 唤醒，经 commit（应用图层事务）→ composite（合成）→ presentDisplay（提交 HWC）→ HWC HAL 刷新屏幕**。

### 1.4 核心类地图与源码证据

| 类 | 文件（相对 AOSP 根） | 职责 | 已核实行号 |
|---|---|---|---|
| `SurfaceFlinger` | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 合成器主体：消息循环、commit、composite、present | `composite` 行 2630、`commitTransactions` 行 3226、`processDisplayAdded` 行 3492 |
| `Layer` / `BufferLayer` / `BufferQueueLayer` / `BufferStateLayer` | `.../surfaceflinger/BufferQueueLayer.cpp` 等 | 一个窗口对应一个图层；三类图层差异在于缓冲获取方式 | 方法名级（见专题 02/05） |
| `Client` | `.../surfaceflinger/Client.cpp` | Binder 客户端会话：一个 App 一个 Client | 方法名级 |
| `HWComposer` | `.../surfaceflinger/DisplayHardware/HWComposer.cpp` | 对 Composer HAL 的封装 | `setClientTarget` 行 395 |
| `EventThread` / `DispSyncSource` | `.../surfaceflinger/Scheduler/EventThread.cpp` | VSync 事件线程：向 App 与 SF 分发 VSync | `EventThread` 头文件已核实存在；`InterceptVSyncsCallback` 行 4123 |
| `FrameTimeline` | `.../surfaceflinger/FrameTimeline/FrameTimeline.cpp` | 帧起止时间统计（掉帧判定） | 文件已核实存在 |
| `Choreographer` | `frameworks/base/core/java/android/view/Choreographer.java` | 应用侧帧调度器 | `MSG_DO_FRAME=0` 行 163、`CALLBACK_INPUT=0` 行 236、`CALLBACK_TRAVERSAL=3` 行 266、`mFrameIntervalNanos` 行 203/290 |

---

## 2. 核心代码剖析

### 2.0 系统架构图（先看图，再读码）

```mermaid
graph TD
    APP["App 进程"]
    CHOR["Choreographer 帧调度"]
    SURF["Surface 画布"]
    BQ["BufferQueue 缓冲队列"]
    WMS["WindowManagerService 窗口"]
    SC["SurfaceControl 图层句柄"]
    SF["SurfaceFlinger 进程"]
    ET["EventThread VSync 分发"]
    HWC["HWComposer HWC 封装"]
    HAL["Composer HAL 2.4"]
    SCREEN["物理显示"]
    APP -->|doFrame 绘制| SURF
    SURF -->|dequeue 与 queue| BQ
    APP -->|获取窗口| WMS
    WMS -->|创建图层| SC
    SC -->|Transaction 提交| SF
    BQ -->|queueBuffer 通知| SF
    ET -->|VSync 唤醒| SF
    ET -->|VSync 唤醒| CHOR
    SF -->|合成结果 setClientTarget| HWC
    HWC -->|validate 与 present| HAL
    HAL -->|刷新| SCREEN
```

**知识点评述**：这张图是全部 SF 专题的「地图」。注意**两条独立的「链路」**：一是**数据链路**（App → Surface → BufferQueue → SF → HWC → 屏），Buffer 沿这条线流动；二是**控制链路**（WMS 创建 SurfaceControl → Transaction 提交给 SF；EventThread 分发 VSync 给 App 与 SF），状态与节拍沿这条线流动。读任何一段代码前，先问自己「这属于数据链路还是控制链路」。

### 2.1 SF 的消息循环：VSync 驱动的三阶段

SF 不是「App 画完就合成」，而是**被 VSync 唤醒后统一处理**。核心路径（方法名级，行号为已验证）：

```cpp
// SurfaceFlinger.cpp —— 关键消息与方法（已核实行号）
// 行 2362：收到「有 buffer 来了」的 invalidation 消息
mMSyncSfApi->onMessageInvalidate();
// 行 2709/2718：VSync 到达后的 refresh 处理（commit → composite → present 的调度入口）
mMSyncSfApi->onMessageRefresh(display, displayDevices);
// 行 2630：合成（把各 Layer 画到合成目标）
void SurfaceFlinger::composite(nsecs_t frameTime, int64_t vsyncId) { ... }
// 行 2248：使能/关闭 VSync（无画面变化时关，省电）
void SurfaceFlinger::setVsyncEnabled(bool enabled) { ... }
```

**知识点评述（这段代码怎么读）**：
- `onMessageInvalidate` 是「数据来了」的轻量通知——App `queueBuffer` 后 SF 收到，但**不立刻合成**，而是标记「有待处理」；
- `onMessageRefresh` 是「VSync 到了，该干活了」——把上一节拍攒下的所有变化一次性 commit + composite + present；
- **关键设计**：合成按 VSync 节拍批量进行，而非逐 buffer 即时进行——这样一帧内多次更新的窗口也只合成一次，节省 GPU/HWC 开销。
- `setVsyncEnabled(false)`（行 4114 附近的关闭路径）体现「画面静止时关 VSync 省电」策略。

### 2.2 三大阶段：commit → composite → present

```mermaid
flowchart TD
    VS["VSync 到达"] --> COMMIT["commit 应用图层事务"]
    COMMIT -->|更新 Layer 属性 位置 透明度 Z-order| LAT["更新后的 Layer 集合"]
    COMMIT --> COMPOSE["composite 合成"]
    COMPOSE -->|Client 合成到目标缓冲| TGT["合成目标 buffer"]
    COMPOSE --> PRESENT["presentDisplay 提交 HWC"]
    PRESENT -->|validate 校验| HWC["HWC 硬件"]
    HWC -->|present 后刷新| SCREEN["屏幕"]
```

**知识点评述**：三阶段各管一件事——`commit` 把 App 通过 `Transaction` 提交的图层属性（位置/大小/透明度/可见性）应用到 Layer 树；`composite` 决定每个图层「由 GPU 画（Client）还是交给硬件叠合（Device）」并产出合成目标；`presentDisplay` 把最终帧连同 Fence 交给 HWC HAL，由它决定何时真正刷新屏幕。**「commit 是状态更新、composite 是绘制、present 是提交」——三者的先后与触发都由 VSync 统一驱动，这是 SF 一切时序的基础。**

### 2.3 与 App 侧 Choreographer 的呼应

```java
// Choreographer.java（已核实行号）
// 行 163：帧处理消息
private static final int MSG_DO_FRAME = 0;
// 行 236 / 243 / 266：三类回调的优先级顺序
public static final int CALLBACK_INPUT = 0;        // 输入
public static final int CALLBACK_ANIMATION = 1;    // 动画
public static final int CALLBACK_TRAVERSAL = 3;    // 布局与绘制
// 行 290：帧间隔 = 1 秒 / 刷新率
mFrameIntervalNanos = (long)(1000000000 / getRefreshRate());
// 行 999：向系统请求下一次 VSync（下帧继续）
private void scheduleVsyncLocked() { ... }
```

**知识点评述**：App 侧与 SF 侧共用同一套「VSync 节拍」：`Choreographer` 通过 `FrameDisplayEventReceiver`（行 187/286）订阅 App 侧 VSync，`onVsync` 到来后按 **INPUT → ANIMATION → TRAVERSAL** 顺序执行回调（`doFrame`），这就是「一帧里的工作安排」。SF 侧则由自己的 `EventThread` 驱动 `onMessageRefresh`。**两边各有一个 VSync 连接，但来自同一根时钟（DispSync），保证 App 画完时 SF 恰好准备好接收。** 详细机理见专题 03。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 一帧从绘制到上屏的总时序

```mermaid
sequenceDiagram
    participant APP as App
    participant CHOR as Choreographer
    participant BQ as BufferQueue
    participant SF as SurfaceFlinger
    participant HWC as HWC HAL
    participant SCREEN as 屏幕
    ET ->> CHOR: VSync 到达
    CHOR ->> APP: doFrame 按 INPUT 到 TRAVERSAL 绘制
    APP ->> BQ: dequeueBuffer 取缓冲
    APP ->> BQ: queueBuffer 交回
    BQ ->> SF: 通知有可用 buffer
    ET ->> SF: SF 侧 VSync 到达
    SF ->> SF: onMessageRefresh 行2709
    SF ->> SF: commit 应用事务 行3226
    SF ->> SF: composite 合成 行2630
    SF ->> HWC: setClientTarget 行395
    HWC ->> SCREEN: validate 后 present 刷新
```

> 虚线 `ET ->> CHOR` 与 `ET ->> SF` 表示 **EventThread 向 App 与 SF 分发 VSync**——两者是独立连接、同一时钟源（专题 03 详解）。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. SurfaceFlinger 是干什么的？它和 App、WMS、HWC 的关系是什么？
**常考厂商**：所有（基础必问）
**考点**：职责边界是否清晰
**答案**：
- SF 是系统合成器：接收各 App 经 BufferQueue 提交的缓冲，按 Layer 层级合成后经 HWC HAL 上屏。
- **App** 只负责「画自己的窗」（绘制到 Surface）；**WMS** 负责「管窗口」（层级、生命周期、创建 SurfaceControl）；**SF** 负责「合成所有窗」；**HWC** 负责「硬件叠合与最终刷新」。
- 数据链路：App → Surface → BufferQueue → SF → HWC；控制链路：WMS → SurfaceControl/Transaction → SF。
**追问**：为什么 App 不直接写屏？→ 屏幕只有一个，几十个窗口需要统一合成与叠加策略，直接写屏会互相覆盖且无法做透明度/动画。

### Q2. 一帧从 App 到屏幕要经过哪些步骤？
**常考厂商**：字节 / 小米 / OPPO
**考点**：全链路能力（标准答案在专题 02）
**答案**：Choreographer doFrame → Surface 绘制 → dequeueBuffer/queueBuffer → BufferQueue 通知 SF → SF 在 VSync 到达后 commit → composite → presentDisplay → HWC setClientTarget → HWC validate/present → 屏幕刷新。
**追问**：哪一步可能掉帧？→ 任何一步超时都可能：App 绘制慢（TRAVERSAL 超时）、SF 合成慢、HWC 等待 Fence。

### Q3. 什么是 Client 合成、什么是 Device 合成？
**常考厂商**：小米 / 荣耀
**考点**：合成策略
**答案**：Client 合成是 SF 用 GPU 把所有图层画到一块合成目标；Device 合成是把各图层作为 layer 直接交给 HWC，由显示硬件叠合。前者灵活但耗 GPU，后者省电省带宽但受硬件 layer 数限制。SF 在 validate 阶段决定每层走哪条路（详见专题 05）。
**追问**：为什么优先 Device？→ 功耗与带宽：硬件叠合不经过 GPU 全屏读写。

### Q4. 为什么要 VSync？没有会怎样？
**常考厂商**：华为 / OPPO
**考点**：撕裂与节拍
**答案**：没有 VSync 时，屏幕可能在缓冲更新中途被刷新，出现**撕裂**（上下半屏不同帧）。VSync 让写入与刷新对齐；同时把 App 绘制、SF 合成统一到同一节拍，避免生产消费速率不匹配。SF 侧 `setVsyncEnabled`（行 2248）还能在无变化时关闭 VSync 省电。
**追问**：VSync 有哪些副作用？→ 固定节拍可能造成「VSync 对齐延迟」（最多一帧），Android 用三缓冲缓解（专题 03/04）。

### Q5. BufferQueue 解决什么问题？
**常考厂商**：字节 / 阿里
**考点**：生产消费模型
**答案**：App 与 SF 是异步跨进程的生产消费关系。BufferQueue 提供多缓冲槽（默认 2-3 个）解耦双方：App 绘制时 SF 可同时合成上一帧，靠 Fence 同步「何时能写/能读」。dequeueBuffer 取可写缓冲、queueBuffer 交回、acquireBuffer 消费、releaseBuffer 归还。
**追问**：三缓冲解决什么？→ 双缓冲时若 App 绘制偶尔超过一帧会丢帧；三缓冲给 App 一个「在途缓冲」的余量，降低绘制超时的丢帧概率（专题 03/04 详解）。

### Q6. Layer 和 Window 是什么关系？
**常考厂商**：小米 / OPPO / vivo
**考点**：WMS 与 SF 的映射
**答案**：WMS 的 `WindowState` 对应一个窗口；窗口的 Surface 对应 SF 的一个 `Layer`。WMS 通过 `WindowState` 持有 `SurfaceControl`（`WindowState.java` 行 832 已核实 `mSurfaceControl`），SF 侧一个 `SurfaceControl` 对应一个 `Layer`（`BufferStateLayer`/`BufferQueueLayer` 等）。
**追问**：为什么窗口动画不掉帧？→ 动画由 WMS 的 `SurfaceAnimationRunner` 驱动，通过 Transaction 逐帧更新 Layer 属性，动画本身不走 App 绘制，所以 App 主线程卡顿不影响窗口动画（边界：本质仍是 SF 每帧合成）。

### Q7. SurfaceFlinger 独立进程有什么好处？
**常考厂商**：华为 / 车厂
**考点**：进程隔离设计
**答案**：图形合成是最高频、最不能停顿的子系统。独立进程保证：App 崩溃不影响合成；system_server 卡死（Watchdog 重启）也不影响已上屏画面的连续性；SF 还能按自己的 VSync 调度线程工作。
**追问**：SF 死了会怎样？→ 画面冻结或黑屏，Android 会重启 surfaceflinger（部分设备软重启框架）。

### Q8. 什么是 Fence？为什么需要它？
**常考厂商**：字节 / 腾讯
**考点**：GPU/CPU 同步
**答案**：Fence（fence_fd）是内核提供的 GPU/CPU 同步原语，表示「某缓冲何时可写（acquire fence）或可读（release fence）」。没有 Fence，生产者/消费者只能忙等或乱序读写。BufferQueue 与 HWC 全程用 Fence 传递「就绪信号」，避免 CPU 轮询 GPU。
**追问**：acquire fence 和 release fence 的区别？→ acquire 表示「这块缓冲我可以开始用了」，release 表示「我用完了，你可以复用了」。

### Q9. 什么是 FrameTimeline？怎么用它判断掉帧？
**常考厂商**：OPPO / vivo / 大疆
**考点**：性能定位手段
**答案**：`FrameTimeline`（`FrameTimeline/FrameTimeline.cpp` 已核实存在）记录每一帧的起始/结束时间与 VSync id。开发者通过 `adb shell dumpsys SurfaceFlinger --timestats` 或 `adb shell dumpsys gfxinfo` 查看帧时间分布；掉帧 = 帧耗时超过 `frameIntervalNanos`（`Choreographer.java` 行 290）。
**追问**：怎么区分 App 慢还是 SF 慢？→ FrameTimeline 记录 App 绘制段与 SF 合成段的起止，谁超时一目了然（专题 06 规划）。

### Q10. Surface 和 SurfaceControl 有什么区别？
**常考厂商**：腾讯 / 美团
**考点**：生产者与图层句柄
**答案**：`Surface` 是「画布」（生产者侧），App 在它上面 `lockCanvas`/绘制/`unlockCanvasAndPost`；`SurfaceControl` 是「图层句柄」（控制侧），WMS 用它设置位置/透明度/可见性等图层属性，并通过 `Transaction` 提交给 SF（`SurfaceControl.java` 行 105 起为 native 方法）。
**追问**：一个窗口有哪几个对象？→ WMS 侧 `WindowState`（窗口状态）+ `SurfaceControl`（图层句柄）+ SF 侧 `Layer`（合成实体）+ App 侧 `Surface`（画布）。

---

## 5. 新手阅读指引

### 第 1 步：先画一张「谁管什么」的边界图
- **读什么**：本文 1.4 核心类地图 + 2.0 架构图。
- **为什么读**：SF 专题最容易晕的是「App/WMS/SF/HWC 各自干什么」。先分清**数据链路**（缓冲流动）与**控制链路**（图层属性与 VSync 节拍）两条线，再读代码就不迷路。
- **答案要点**：App 画 / WMS 管窗 / SF 合成 / HWC 上屏；BufferQueue 是数据解耦层，Transaction 是控制通道，VSync 是公共节拍。
- **自测**：改窗口透明度走哪条链路？（控制链路：WMS → Transaction → SF Layer 属性。）

### 第 2 步：把 SF 的「三阶段」背下来
- **读什么**：`SurfaceFlinger.cpp` 行 2362（invalidate）、行 2709/2718（refresh）、行 2630（composite）、行 3226（commitTransactions）。
- **为什么读**：commit → composite → present 是 SF 的全部工作模型，任何时序问题最终都归结到这三阶段的某一处。
- **答案要点**：commit 更新图层状态；composite 把图层画到合成目标；present 提交 HWC。全部由 VSync 驱动。
- **自测**：App 改了透明度但没调 present，画面会变吗？（不会，属性在 commit 才应用。）

### 第 3 步：跟着一帧走一遍（配合专题 02）
- **读什么**：专题 02 的全链路时序 + 本文 3.1。
- **为什么读**：把「生产者 → 队列 → 合成 → 呈现」在一条时间线上串起来，这是面试「一帧怎么上屏」的完整答案。
- **答案要点**：App doFrame → 绘制 → queueBuffer → SF 收通知 → VSync 后 commit/composite/present → HWC → 屏幕。
- **自测**：App 画完 buffer 是不是立刻上屏？（不是，要等下一次 VSync 驱动的 SF 合成周期。）

### 第 4 步：动手验证
```bash
# 看 SF 进程与合成统计
adb shell dumpsys SurfaceFlinger
# 看图层树（每个窗口对应一个 Layer）
adb shell dumpsys SurfaceFlinger --list
# 看帧时间统计（掉帧定位）
adb shell dumpsys SurfaceFlinger --timestats
# 截图看合成（模拟 App 触发）
adb shell screencap -p /sdcard/s.png
# 观察 VSync 与合成日志
adb logcat -s SurfaceFlinger
```
- **自测**：`dumpsys SurfaceFlinger --list` 里能看到你当前 App 的窗口 Layer 吗？（能，每个可见窗口都有一个 Layer。）

---

## 6. 边界说明

### 深入分析（与本功能强耦合的 Native/跨进程环节）
- **Composer HAL（HWC2）**：SF 经 `HWComposer`（`DisplayHardware/HWComposer.cpp`，`setClientTarget` 行 395）与 `ComposerHal` 封装调用 `hardware/interfaces/graphics/composer/2.4/`（本基线含 2.1-2.4 与 aidl 双版本）的 HIDL/AIDL 接口。HWC 内部如何叠合 layer、如何与显示控制器交互，属 HAL/驱动实现，本文不展开。
- **Gralloc**：缓冲内存的分配（`hardware/interfaces/graphics/allocator/`）决定 buffer 的格式、尺寸与可读可写性，是 BufferQueue 的下层依赖（专题 04 展开）。
- **DispSync 时钟**：SF 侧 VSync 的时钟源在 `Scheduler/DispSyncSource.cpp`，负责修正硬件 vsync 与软件 vsync 的漂移。实现细节属 Scheduler 边界，专题 03 只讲其接口作用。
- **BufferQueue**：生产消费模型在 `frameworks/native/libs/gui/`，本文只描述接口作用，专题 04 深入。

### 简要说明（弱相关）
- **Vulkan / GL 驱动**：App 侧的绘制（Skia/HWUI、Vulkan）只决定「画进 buffer 的内容」，与 SF 合成无直接耦合。
- **SurfaceFlinger 的 dumpsys**：调试手段归专题 06（性能分析）。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: SurfaceFlinger 合成器"]
    CHOR["Choreographer 帧调度"]
    BQ["BufferQueue 缓冲队列"]
    WMS["WindowManagerService"]
    GR["Gralloc 缓冲分配"]
    HWC["HWComposer 封装"]
    HAL["Composer HAL 2.4"]
    ET["EventThread VSync 分发"]
    SELF -->|消费缓冲| BQ
    SELF -->|VSync 驱动| ET
    SELF -->|合成结果| HWC
    HWC -->|HIDL 或 AIDL| HAL
    SELF -->|分配缓冲| GR
    CHOR -->|订阅 App VSync| ET
    WMS -->|Transaction 控制 Layer| SELF
    BQ -->|生产者来自 App 绘制| CHOR
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| Choreographer | 订阅 App 侧 VSync，按节拍绘制 | `frameworks/base/core/java/android/view/Choreographer.java` | App 帧调度（doFrame） |
| BufferQueue | 消费 App 提交的缓冲 | `frameworks/native/libs/gui/BufferQueueProducer.cpp` | 生产/消费解耦与 Fence 同步 |
| WindowManagerService | 创建/管理窗口 SurfaceControl、提交 Transaction | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 窗口层级与图层生命周期 |
| Gralloc | 缓冲内存分配 | `hardware/interfaces/graphics/allocator/` | buffer 格式与内存 |
| HWComposer | 合成结果提交与显示校验 | `frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp` | setClientTarget、validate/present |
| Composer HAL | 与硬件合成器的接口 | `hardware/interfaces/graphics/composer/2.4/` | 硬件叠合与刷新 |
| EventThread | 向 App 与 SF 分发 VSync | `frameworks/native/services/surfaceflinger/Scheduler/EventThread.cpp` | 统一节拍 |

### 7.3 逐模块业务说明

**Choreographer（生产者节拍）**：App 侧一切绘制的发令枪。它订阅 VSync（`FrameDisplayEventReceiver`，`Choreographer.java` 行 187/286），`onVsync` 后按 INPUT → ANIMATION → TRAVERSAL 顺序 `doFrame`（行 236/243/266），绘制完 `queueBuffer`。**业务边界：Choreographer 管「何时画」，画什么由 App 业务决定，画到哪由 Surface/BufferQueue 决定。**

**BufferQueue（数据解耦层）**：App 是生产者、SF 是消费者，两者异步。BufferQueue 提供缓冲槽与 Fence，生产者 `dequeueBuffer/queueBuffer`，消费者 `acquireBuffer/releaseBuffer`。**业务边界：BufferQueue 管「缓冲怎么流转」，不关心内容。**

**WindowManagerService（图层控制方）**：WMS 不绘制也不合成，但它决定「窗口是否存在、层级如何」。它创建 `SurfaceControl`（`WindowState.java` 行 832 `mSurfaceControl`）、提交 Transaction 设置图层属性。**业务边界：WMS 管「图层长什么样、排第几层」，SF 管「按这个描述合成」。**

**HWComposer + Composer HAL（硬件接口）**：SF 把合成目标 `setClientTarget`（行 395）交给 HWC，经 `validateDisplay` 确认方案、`presentDisplay` 触发刷新。**业务边界：SF 决定「每层谁合成」，HWC/HAL 决定「硬件怎么刷」——HWC 内部叠合细节属 HAL 边界。**

**EventThread（公共节拍）**：向 App 与 SF 各分发一路 VSync（`Scheduler/EventThread.cpp`），App 的连接用于 doFrame，SF 的连接用于 onMessageRefresh。**业务边界：EventThread 只负责「按时发信号」，消费信号的人（App/SF）各自决定做什么。**

**与其它专题的衔接**：全链路细节见 `02_display_pipeline`；VSync 同步见 `03_vsync_sync`；缓冲管理见 `04_buffer_queue`（规划）；合成策略见 `05_composition`（规划）；性能分析见 `06_performance`（规划）。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「SurfaceFlinger 负责绘制」——错**：SF 只负责**合成**，App（Skia/HWUI/Vulkan）才负责绘制内容；SF 决定「把已画好的各层怎么拼成一帧」。
2. **「App 画完立刻上屏」——错**：要等下一次 VSync 驱动的 SF 合成周期（commit→composite→present），所以一帧通常有「1 帧延迟」的固有链路时延。
3. **「WMS 和 SF 是一伙的」——职责不同**：WMS 在 system_server 里管窗口策略，SF 在独立进程管合成；两者通过 `SurfaceControl`/`Transaction`（Binder）通信。
4. **「三缓冲就是三个 buffer」——不只是数量**：三缓冲的真正价值是给生产者一个「在途缓冲」余量，吸收「偶尔超过一帧」的绘制波动，降低丢帧概率。
5. **「VSync 只用于 App」——错**：App（Choreographer）与 SF 各有一路 VSync 连接，共用同一时钟源，两边节拍一致是「不撕裂、不排队」的前提。

### 8.2 调试命令（本基线真实可用）

```bash
# SF 全局信息（进程、显示、合成策略）
adb shell dumpsys SurfaceFlinger
# 图层列表（每个窗口一个 Layer）
adb shell dumpsys SurfaceFlinger --list
# 每层详细信息（位置/尺寸/缓冲状态）
adb shell dumpsys SurfaceFlinger --layer <名称>
# 帧时间统计（掉帧判定）
adb shell dumpsys SurfaceFlinger --timestats
# App 侧帧统计
adb shell dumpsys gfxinfo <包名>
# 观察 SF 日志
adb logcat -s SurfaceFlinger
```

### 8.3 版本差异（本基线现状）

- **HWC2（2.1-2.4）与 AIDL 双轨**：本基线 `hardware/interfaces/graphics/composer/` 同时含 2.1-2.4 HIDL 与 aidl 目录，厂商驱动可能走任一轨——排查 HWC 问题时先确认设备用哪套。
- **`BufferStateLayer` 取代部分 `BufferQueueLayer`**：新版本把「缓冲状态图层」从队列中抽离（`BufferStateLayer.cpp` 已核实存在），图层属性更新与缓冲消费解耦，是现代 SF 的重要演进。
- **FrameTimeline 是 Android 12+ 的卡顿统计基础**：`FrameTimeline/FrameTimeline.cpp` 已核实存在，掉帧判定的标准数据源。

### 8.4 面试陷阱速查

- 问「一帧怎么上屏」→ 必须按「数据链路 + 控制链路 + VSync 节拍」三层回答，只背 BufferQueue 会被追问「那谁决定何时合成」。
- 问「掉帧怎么定位」→ FrameTimeline + dumpsys：先分「App 慢 / SF 慢 / HWC 慢」三段，再逐段下钻。
- 问「Client 与 Device 合成区别」→ 会追问「validate 是什么」——validate 是 SF 向 HWC 提交候选方案、HWC 返回「每层能否硬件合成」的协商过程。
- 问「为什么需要三缓冲」→ 会追问「双缓冲什么场景丢帧」——App 绘制偶发超过一帧间隔时，双缓冲无在途缓冲可写，被迫等 SF 释放。

### 8.5 与其它专题衔接

- 一帧全链路：`sf/02_display_pipeline`。
- VSync 与同步时钟：`sf/03_vsync_sync`。
- BufferQueue 与三缓冲：`sf/04_buffer_queue`（规划）。
- 合成策略与 HWC 交互：`sf/05_composition`（规划）。
- 性能与卡顿分析：`sf/06_performance`（规划）。
- AMS/WMS 侧窗口管理：`ams/02_activity_lifecycle`、`ams/06_process`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把总览再抄一遍，而是把「知道 SF 是什么」变成「能脱稿讲清四条边界」。先用 ZPD 定位自己缺哪块脚手架，再用费曼三轮：第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 屏幕只有一个、窗口有多个；App 负责绘制；VSync 与撕裂的基本概念 | 不看本文能说出「为什么需要统一合成器」 | 答不出先补 1.2 的 5 个 Why |
| 最近发展区（借力可学会） | App/WMS/SF/HWC 四方职责、数据链路 vs 控制链路、commit → composite → present 三阶段、SF 独立进程的意义 | 借助 1.4 类地图与 2.0/3.1 两张图，能口述一帧从 doFrame 到刷屏的完整路径 | 先看 1.4 → 合上文档画两条链路 → 只卡壳处回看 2.1/2.2 |
| 超出当前区（暂不要求） | Composer HAL 内部叠合、Gralloc 内存分配、DispSync 漂移修正、FrameTimeline 统计实现 | 知道它们分别属于 HAL / Gralloc / Scheduler / FrameTimeline 边界即可 | 读第 6 章边界说明，后续分别看 `05_composition`、`03_vsync_sync`、`04_buffer_queue` |

**先行组织者（读前 30 秒）**：把 SF 想成「舞台总调度」——App 是演员在自己化妆间（Surface）画好妆，BufferQueue 是后台传送带，WMS 是导演助理写节目单（位置/层级/透明度），SF 按节目单把演员拼成一台戏，HWC 是舞台机械负责把最终画面推上真屏幕；VSync 是整台戏共用的节拍器。

**本专题 3 个代码锚点（记住这 3 处，总览的骨架就不会散）**：
1. `SurfaceFlinger.cpp` 行 2362 的 `onMessageInvalidate` 与行 2709/2718 的 `onMessageRefresh`：数据来了先记账，VSync 到了才干活；真正帧循环入口在 `Scheduler/MessageQueue.cpp` 行 51-61（`handleMessage` → `commit` → `composite`）。
2. `SurfaceFlinger.cpp` 行 3226 的 `commitTransactions` 与行 2630 的 `composite`：前者更新 Layer 状态，后者把各层画到合成目标（行 395 `setClientTarget` 交给 HWC）。
3. `Choreographer.java` 行 290 的 `mFrameIntervalNanos` 与行 999 的 `scheduleVsyncLocked`：App 侧与 SF 共用同一根时钟（本基线 App/SF 相位默认各 1ms，`VsyncConfiguration.cpp` 行 119-121）。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借类地图起步）**：不用 BufferQueue、Transaction、Fence 这些词，把「手机屏幕上的一帧是怎么拼出来的」讲明白。

**我的 30 秒人话版**：
> 手机屏幕上同时可能有好几个画面：状态栏、当前 App、弹窗。每个画面由各自的程序画在自己的一块布上，画完放到后台架子上。系统里有一个专门的「拼图工」，它按一张写着「谁在什么位置、盖住谁、有多透明」的节目单，把架子上的布拼成一整张图，再交给屏幕硬件显示。为了不出现上下半屏不同步（撕裂），拼图和画面切换都跟着一个统一的滴答节拍走；没有新画面时它就歇着省电。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「拼图工」凭什么知道新画面来了、什么时候拼 | `SurfaceFlinger.cpp` 行 2362 的 invalidation 只是记账，行 2709/2718 的 refresh 才在 VSync 后执行（2.1 节） | 画面来了只标记，真正合成统一等到下一个 VSync 节拍，一帧内多次更新也只拼一次 |
| 节目单是谁写的、怎么送到 SF | WMS 侧 `WindowState.java` 行 832 持有 `mSurfaceControl`，通过 Transaction 提交给 SF（7.2/7.3 节） | App 不直接改自己窗口的位置层级，节目单由 WMS 写、经控制链路送到 SF 的 Layer 树 |
| 为什么画面程序不直接往屏幕上画 | 1.2 节：几十个窗口会互相覆盖且无法做透明度/动画；HWC 的 `setClientTarget` 行 395 才把合成结果交出去 | 屏幕只有一个，必须统一收口做叠加、转场和 HDR，再经硬件刷新 |

**本轮过关标准**：合上文档，能用「化妆间 + 传送带 + 节目单 + 拼图工 + 舞台机械 + 节拍器」讲清一帧从绘制到上屏的角色分工，并说清「数据链路」与「控制链路」各是谁在走。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲混的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：SF 收到 App 的 `queueBuffer` 通知后为什么不立刻合成？
   - **答**：通知只是 invalidation（行 2362），被标记为有待处理；合成统一在 VSync 到达后的 refresh（行 2709/2718）里批量做，一帧内多次窗口更新只合成一次，省 GPU/HWC 开销，也让节拍对齐。
   - **源码证据**：2.1 节与 `MessageQueue.cpp` 行 51-61 的 `handleMessage` → `commit` → `composite`。
2. **追问**：SF 是独立进程，那它和 WMS 怎么「配合」而不互相卡死？
   - **答**：WMS 在 system_server 里只管窗口策略，通过 `SurfaceControl` / `Transaction`（Binder）把图层属性提交给 SF；SF 在独立进程按自己的 VSync 调度线程合成。WMS 不做绘制与合成，SF 也不决定窗口是否存在与层级。
   - **源码证据**：1.2 节第 5 条、1.4 类地图（`SurfaceFlinger`、`Client`、`HWComposer`）、7.3 节 WindowManagerService 段。
3. **追问**：`onMessageRefresh` 到底在 `SurfaceFlinger.cpp` 哪一行？
   - **答**：本基线行 2709/2718 是 `#ifdef MTK_SF_MSYNC` 的厂商钩子 `mMSyncSfApi->onMessageRefresh`，不是 AOSP 原生的 `SurfaceFlinger::onMessageRefresh`；真正帧循环在 `Scheduler/MessageQueue.cpp` 行 51-61。这是文档开头「本基线校正」明确纠正过的点。
   - **源码证据**：开头本基线校正段（第 9 行）、2.1 节注释。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「SF 负责绘制内容」→ 错。SF 只做合成；内容由 App（Skia/HWUI/Vulkan）画好（8.1 节第 1 条）。
- **反例 2**：「App 画完就立刻上屏」→ 错。要等下一次 VSync 驱动的 commit → composite → present，固有约 1 帧链路时延（8.1 节第 2 条）。
- **反例 3**：「VSync 只发给 App」→ 错。App（Choreographer）与 SF 各有一路 VSync 连接，来自同一时钟源（8.1 节第 5 条）。
- **反例 4**：「三缓冲就是三个 buffer 这么简单」→ 不完整。价值在于给生产者在途余量，吸收偶尔超过一帧的绘制波动（8.1 节第 4 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `commitTransactions` 行 3226 与 `composite` 行 2630 的分工 → 回看 2.2 与 2.1。
2. 把「数据链路」和「控制链路」混成一条，或把 WMS 说成承当合成 → 回看 2.0 节末段与 7.3。
3. 被问到行号时把 `onMessageRefresh` 当成 AOSP 原生入口 → 回看开头的本基线校正与 2.1。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 SF 总览，并能把「数据链路 / 控制链路 / 公共节拍」框架迁移到新场景。

**三句话压缩版**：
1. **是什么**：SurfaceFlinger 是独立进程里的系统级合成器，接收各 App 经 BufferQueue 提交的缓冲，按 Layer 层级合成后经 HWC 上屏。
2. **怎么走**：App 侧 `Choreographer` 订阅 VSync（行 290/999）驱动 doFrame 绘制 → `queueBuffer` 通知 SF（行 2362）→ SF 在 VSync 后 refresh（行 2709/2718）→ `commitTransactions` 行 3226 → `composite` 行 2630 → `setClientTarget` 行 395 交给 HWC validate/present。
3. **为什么/边界**：统一合成解决多窗口叠加与撕裂；独立进程保证图形子系统不被 system_server 拖死；HAL 内部叠合、Gralloc、DispSync、FrameTimeline 实现属各自边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 中间画两条平行横线：上面「数据链路 App → Surface → BufferQueue → SF → HWC → 屏」，下面「控制链路 WMS → SurfaceControl/Transaction → Layer 属性 → SF」；左右各挂一个「节拍器 EventThread」分别指向 App 与 SF，箭头上标 VSync 同源；SF 框内写三阶段 `commit 3226 → composite 2630 → present 395`。

**迁移题（换场景仍用同一框架）**：
- 问题：如果换成「手机投屏到外接显示器 / 车机多屏异显」，本文的三条链路框架还成立吗？哪一环会变？
- 参考思路：数据链路与三阶段仍成立；变的是合成器要维护多块 `Display`，每块屏各自有 Layer 集合与 HWC 输出，节拍也可能按屏独立；WMS 仍管窗口策略。本基线只核到 `processDisplayAdded` 行 3492 这一入口，多屏细节属延伸，不作实测结论。
- **参考思路的正确性提示**：多屏合成的具体流程需以 `05_composition` / `08_practice` 与目标代码为准，这里只给机制级迁移方向。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出数据链路与控制链路，并标出 2362 / 2709 / 3226 / 2630 / 395 五个锚点各属哪一环。
2. 用三句话向面试官解释「为什么 SF 要独立进程、为什么 App 画完不立刻上屏」。
3. 给定「拖动窗口卡顿」，按「App 绘制 / SF 合成 / HWC 等待」三段说清如何用 `dumpsys SurfaceFlinger` 与 `dumpsys gfxinfo` 初步分段。

**回到原文补课路径**：
- 职责与边界：重读 1.1-1.3、第 6 章。
- 三阶段与消息循环：重读 2.1-2.2、3.1。
- 面试题与易错点：重读第 4 章、8.1、8.4；全链路见 `sf/02_display_pipeline`，VSync 见 `sf/03_vsync_sync`，合成见 `sf/05_composition`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
