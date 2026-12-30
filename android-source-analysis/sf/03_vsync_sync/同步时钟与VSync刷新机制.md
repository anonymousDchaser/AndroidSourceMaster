# 同步时钟与 VSync 刷新机制（功能 03）

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A
> 核心文件：`frameworks/base/core/java/android/view/Choreographer.java`、`frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`frameworks/native/services/surfaceflinger/Scheduler/EventThread.cpp`、`Scheduler/DispSyncSource.cpp`、`FrameTimeline/FrameTimeline.cpp`
> 行号来自真实 Grep/Read；未核实细节以方法名级描述并标注边界。
>
> **本基线校正（2026-12-02 核实）**：文中沿用社区 AOSP 说法处，按以下实测事实理解——(1) `SurfaceFlinger.cpp:2706-2721` 是 `#ifdef MTK_SF_MSYNC` 厂商钩子（`MSyncTester` / `mMSyncSfApi->onMessageRefresh`），**不是** AOSP 的 `SurfaceFlinger::onMessageRefresh`；真正帧循环入口在 `Scheduler/MessageQueue.cpp:51-61`（`handleMessage` → `commit` → `composite`）。文中「onMessageRefresh 行 2709/2718」均按此理解。(2) `mMaxBufferCount` 字段初值为 64（`frameworks/native/libs/ui/include/ui/BufferQueueDefs.h:25`），文中「默认 2-3 个槽」指 `getMaxBufferCountLocked()` 收紧后的实际值。(3) 本基线相位默认 App/SF 各 1ms（`Scheduler/VsyncConfiguration.cpp:119-121`），`MTK_SF_CTSONGSI_FIX` 下 HWC 最短工作时长默认 23ms（行 139-143）。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**VSync（Vertical Synchronization，垂直同步）** 是显示器刷新节奏的同步信号——每次屏幕开始刷新新一帧前发出。Android 把它当作**全系统图形的公共节拍（sync clock）**：

- **App 侧**：`Choreographer` 订阅 VSync，在每一拍里安排「输入处理 → 动画 → 布局绘制」（doFrame）；
- **系统侧**：`SurfaceFlinger` 的 `EventThread` 向 App 与 SF 各分发一路 VSync，驱动「App 绘制」与「SF 合成」两个环节按同一节拍推进。

本专题回答三个问题：**VSync 从哪来、怎么分发**（同步时钟）；**App 怎么用它调度一帧**（Choreographer 工作模型）；**为什么需要三缓冲、掉帧怎么被统计**（缓冲与帧时间线）。

### 1.2 为什么（Why）

1. **为什么需要 VSync——防撕裂**：无同步时屏幕可能在缓冲更新中途被刷新，出现上下半屏不同帧（tearing）。VSync 让「写入」与「刷新」对齐。
2. **为什么是全系统节拍而非各画各的**：App 绘制与 SF 合成速率若不匹配，要么排队（延迟累计）要么空转（功耗浪费）。统一节拍 + 相位偏移让「App 画完恰好赶上 SF 合成窗口」。
3. **为什么 App 侧用 Choreographer 而非自己起线程**：一帧内的输入/动画/绘制有严格先后（先响应输入、再推动画、最后布局绘制），Choreographer 用 `CALLBACK_INPUT → ANIMATION → TRAVERSAL`（`Choreographer.java` 行 236/243/266）保证顺序与「同一帧」语义。
4. **为什么需要三缓冲**：双缓冲时 App 绘制若偶发超过一帧间隔，会因「无空闲缓冲可写」丢帧；三缓冲提供一个在途缓冲余量，把丢帧变成「延迟一帧」，换取平滑（详见 2.4）。
5. **为什么需要 FrameTimeline 统计**：流畅度问题必须可量化——`FrameTimeline` 记录每帧起止与各段耗时，才能判断「卡在 App 还是 SF 还是 HWC」。

### 1.3 怎么做（How）

一句话：**硬件 vsync 经 `DispSync` 修正为软件 vsync → `EventThread` 分发给 App 与 SF 两路连接 → App 侧 Choreographer 按拍 doFrame（INPUT→ANIMATION→TRAVERSAL）→ SF 侧按拍 commit/composite/present → 缓冲不足时以三缓冲吸收波动 → FrameTimeline 记录每帧时间线供掉帧统计**。

### 1.4 VSync 分发架构图（先看图，再读码）

```mermaid
graph TD
    HW["硬件 vsync 信号"]
    DS["DispSync 时钟 修正漂移"]
    ET["EventThread 事件线程"]
    C1["App 连接 VSync"]
    C2["SF 连接 VSync"]
    CH["Choreographer"]
    SF["SurfaceFlinger"]
    HW -->|原始信号| DS
    DS -->|软件 vsync| ET
    ET -->|分发| C1
    ET -->|分发| C2
    C1 -->|onVsync| CH
    C2 -->|onMessageRefresh| SF
    CH -->|doFrame 绘制| APP["App 绘制"]
    SF -->|commit composite present| SF2["SF 合成"]
```

**知识点评述**：注意 **App 与 SF 是两条独立连接、同一时钟源**。SF 侧连接触发 `onMessageRefresh`（`SurfaceFlinger.cpp` 行 2709），App 侧连接触发 `Choreographer.onVsync`。两条连接之间还有**相位偏移（phase offset）**，让 App 的绘制完成时刻与 SF 的合成窗口衔接——这是「两路 VSync 却不多等一帧」的关键。

---

## 2. 核心代码剖析

### 2.1 App 侧：Choreographer 的一帧工作模型

```java
// Choreographer.java（已核实行号）
// 行 163：一帧处理的消息
private static final int MSG_DO_FRAME = 0;
// 行 187 / 286：VSync 接收器（FrameDisplayEventReceiver）
private final FrameDisplayEventReceiver mDisplayEventReceiver;
... new FrameDisplayEventReceiver(looper, vsyncSource)
// 行 203 / 290：帧间隔 = 1 秒 / 刷新率（60Hz 下约 16.6ms）
private long mFrameIntervalNanos;
mFrameIntervalNanos = (long)(1000000000 / getRefreshRate());
// 行 236 / 243 / 266：三类回调的优先级
public static final int CALLBACK_INPUT = 0;
public static final int CALLBACK_ANIMATION = 1;
public static final int CALLBACK_TRAVERSAL = 3;
// 行 999：请求下一帧的 VSync
private void scheduleVsyncLocked() { ... }
```

**知识点评述（Choreographer 怎么把一帧组织起来）**：
- `FrameDisplayEventReceiver`（行 187/286）是 VSync 的接收器：VSync 到来 → `onVsync` → 发 `MSG_DO_FRAME`（行 711）→ `doFrame`；
- `doFrame` 按 **INPUT(0) → ANIMATION(1) → TRAVERSAL(3)** 依次执行 `mCallbackQueues`（行 192/292/294）里注册的回调——这正是「先响应触摸、再推动画、最后 measure/layout/draw」的顺序保证；
- 一帧收尾调用 `scheduleVsyncLocked`（行 999）订阅下一帧 VSync，形成「帧循环」——**注意：没有主动 request 就永远不会收到 VSync，这是省电的基础（按需取帧）**。

### 2.2 一帧内的工作分解图（60Hz 下的 16.6ms 预算）

```mermaid
flowchart TD
    VS["VSync 到达"] --> IN["CALLBACK_INPUT 输入 行236"]
    IN --> AN["CALLBACK_ANIMATION 动画 行243"]
    AN --> TR["CALLBACK_TRAVERSAL 布局与绘制 行266"]
    TR --> DRAW["ViewRootImpl.draw 光栅化"]
    DRAW --> Q["queueBuffer 提交"]
    Q --> IDLE["等到下一帧 VSync 空窗 可省电"]
    subgraph 预算["一帧预算 frameIntervalNanos 行290"]
        direction LR
        B1["输入 1-2ms"]
        B2["动画 1-3ms"]
        B3["布局 2-5ms"]
        B4["绘制 3-8ms"]
    end
```

**知识点评述**：**帧预算（frame budget）**是理解卡顿的钥匙——60Hz 下一帧约 16.6ms（`mFrameIntervalNanos`，行 290）。任一环节超预算，这一帧就「赶不上」下一次 SF 合成，表现为掉帧。90/120Hz 下预算缩到 11.1/8.3ms，对 App 优化要求更高。

### 2.3 系统侧：SF 的 VSync 驱动工作流

```cpp
// SurfaceFlinger.cpp（已核实行号）
// 行 2709/2718：VSync 到达 → refresh（commit → composite → present 调度入口）
mMSyncSfApi->onMessageRefresh(display, displayDevices);
// 行 2630：合成
void SurfaceFlinger::composite(nsecs_t frameTime, int64_t vsyncId) { ... }
// 行 2248：使能/关闭 VSync（画面静止时关闭省电）
void SurfaceFlinger::setVsyncEnabled(bool enabled) { ... }
// 行 4123：EventThread 连接建立（含拦截回调）
... impl::EventThread::InterceptVSyncsCallback()
```

**知识点评述（SF 侧怎么消费 VSync）**：
- `EventThread`（`Scheduler/EventThread.cpp`）把软件 vsync 分发给 SF 连接，SF 在 `onMessageRefresh` 里执行「commit → composite → present」三阶段；
- **按需使能**：`setVsyncEnabled`（行 2248）——有图层变化才开 VSync，画面静止时关闭（行 4114 的关闭路径），这是「静止省电」的机制；
- `composite` 的入参 `frameTime` 与 `vsyncId`（行 2630）说明合成是「按帧时间戳」进行的——一帧对应一个 vsyncId，这也是 FrameTimeline 对齐的依据。

### 2.4 三缓冲：为什么能吸收波动

| 缓冲方案 | 槽位 | 行为 | 问题/价值 |
|---|---|---|---|
| 单缓冲 | 1 | App 画时屏幕在同一个 buffer 读 → **撕裂** | 必须淘汰 |
| 双缓冲 | 2 | App 画 A，SF 读 B；画完等 SF 释放 B 才能画下一帧 | App 绘制若超一帧 → **丢帧** |
| 三缓冲 | 3 | 多一个「在途」槽：App 画 C 时 B 在等合成、A 在显示 | 绘制波动被吸收，丢帧变「延迟一帧」 |

```mermaid
flowchart TD
    subgraph 双缓冲
        D1["App 绘制 A"]
        D2["SF 显示 B"]
        D3["App 画完等 B 释放 超帧即丢帧"]
    end
    subgraph 三缓冲
        T1["App 绘制 C"]
        T2["SF 合成 B"]
        T3["屏幕显示 A"]
        T4["画完有在途槽 不丢帧"]
    end
```

**知识点评述**：三缓冲的本质是**给生产者一个「在途缓冲」余量**。双缓冲下「App 画完 → 等 SF 释放 → 画下一帧」是串行依赖，绘制偶发超时（如 GC 卡顿）就没缓冲可写 → 丢帧；三缓冲下 App 总有一个空闲槽，超时只是让这一帧晚一帧显示，而不是直接丢失。**代价是帧延迟最多 +1 帧（约 16ms）**——交互式场景需权衡。

### 2.5 FrameTimeline：帧时间线的记录与掉帧判定

`FrameTimeline`（`frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp`，已核实存在）记录每帧：

```
帧 F 的时间线（概念模型）：
  App 绘制段:  start --------------> end（App 提交 buffer）
  SF 合成段:   start --------------> end（present 到 HWC）
  vsyncId:    同一帧的标识
判定掉帧:     任一帧耗时 > frameIntervalNanos（行 290 的 1/刷新率）
```

**知识点评述**：FrameTimeline 的价值在于**把「一帧」切分成 App 段与 SF 段**——`dumpsys SurfaceFlinger --timestats` 能直接看出卡在「App 绘制慢」还是「SF 合成慢」，这是线上定位卡顿的第一步。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 App 侧帧循环（Choreographer）

```mermaid
sequenceDiagram
    participant ET as EventThread
    participant FR as FrameDisplayEventReceiver
    participant CH as Choreographer
    participant APP as App
    ET->>FR: VSync 信号
    FR->>CH: onVsync
    CH->>CH: MSG_DO_FRAME 行711
    CH->>APP: doFrame 按 INPUT ANIMATION TRAVERSAL
    APP->>APP: 绘制并 queueBuffer
    APP->>CH: scheduleVsyncLocked 行999
    Note over CH: 等待下一帧 VSync 空窗
```

### 3.2 SF 侧帧循环

```mermaid
sequenceDiagram
    participant ET as EventThread
    participant SF as SurfaceFlinger
    participant HWC as HWC HAL
    ET->>SF: VSync 信号
    SF->>SF: onMessageRefresh 行2709
    SF->>SF: commitTransactions 行3226
    SF->>SF: composite 行2630
    SF->>HWC: setClientTarget 行395
    HWC->>HWC: validate 与 present
    Note over SF: 无变化时 setVsyncEnabled false 行2248 省电
```

### 3.3 双缓冲 vs 三缓冲的时序对比

```mermaid
sequenceDiagram
    participant APP as App
    participant BQ as BufferQueue
    participant SF as SurfaceFlinger
    Note over APP,SF: 双缓冲
    APP->>BQ: 画帧1 取 A
    SF->>BQ: 消费 A
    APP->>BQ: 画帧2 等 B 释放 超帧丢帧
    Note over APP,SF: 三缓冲
    APP->>BQ: 画帧3 取 C 在途
    SF->>BQ: 消费 B
    SF->>BQ: 显示 A
    APP->>BQ: 画帧4 复用 A 不丢
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 什么是 VSync？没有它会怎样？
**常考厂商**：所有（基础必问）
**考点**：撕裂与节拍
**答案**：VSync 是显示器刷新前的同步信号。没有它，缓冲可能在写入中途被读取上屏，出现撕裂（tearing）。Android 把它作为全系统图形节拍：App 绘制与 SF 合成都按它对齐。
**追问**：Android 的 vsync 是硬件还是软件？→ 硬件 vsync 是原始信号，`DispSync` 把它修正为稳定软件 vsync 再分发（`Scheduler/DispSyncSource.cpp`）。

### Q2. Choreographer 是怎么工作的？
**常考厂商**：字节 / 小米 / OPPO
**考点**：doFrame 模型
**答案**：`Choreographer` 用 `FrameDisplayEventReceiver`（行 187/286）订阅 VSync → `onVsync` → `MSG_DO_FRAME`（行 163/711）→ `doFrame` → 按 `CALLBACK_INPUT(0)` → `CALLBACK_ANIMATION(1)` → `CALLBACK_TRAVERSAL(3)`（行 236/243/266）执行回调 → `scheduleVsyncLocked`（行 999）订阅下一帧。
**追问**：为什么是「按需订阅」而非常驻？→ 画面静止时不 request VSync，CPU 不空转，这是省电基础。

### Q3. 一帧 16.6ms 是怎么来的？
**常考厂商**：华为 / OPPO
**考点**：帧预算
**答案**：`mFrameIntervalNanos = 1000000000 / getRefreshRate()`（`Choreographer.java` 行 290）。60Hz → 16.6ms，90Hz → 11.1ms，120Hz → 8.3ms。App 绘制与 SF 合成共享这预算，任一超时即掉帧。
**追问**：为什么高刷更容易卡？→ 预算变短，同样慢的 App 更容易超时。

### Q4. App 和 SF 各有一路 VSync，会不会多等一帧？
**常考厂商**：腾讯 / 美团
**考点**：相位偏移
**答案**：不会无谓多等。两条连接来自同一 `EventThread` 时钟源，但带**相位偏移（phase offset）**：App 侧 VSync 先到（触发绘制），SF 侧 VSync 后到（触发合成），时间差恰好让「App 画完的 buffer」赶上「SF 的合成窗口」。这就是两个连接却衔接流畅的关键。
**追问**：偏移设不好会怎样？→ App 画完要等 SF 下一个周期，产生额外一帧延迟（掉帧体验）。

### Q5. 双缓冲和三缓冲的本质区别？
**常考厂商**：阿里 / 字节 / 快手
**考点**：在途缓冲
**答案**：双缓冲下「画完等释放」是串行依赖，App 绘制偶发超帧会丢帧；三缓冲多一个在途槽，超帧时仍有缓冲可写，丢帧变成「延迟一帧」。代价是帧延迟最多 +16ms。
**追问**：三缓冲能完全消除掉帧吗？→ 不能，只吸收「偶发、短时」的波动；持续超帧（慢 App）照样丢帧。

### Q6. setVsyncEnabled 是干什么的？
**常考厂商**：OPPO / vivo
**考点**：按需省电
**答案**：`SurfaceFlinger::setVsyncEnabled`（`SurfaceFlinger.cpp` 行 2248）控制 SF 侧 VSync 的开关——有图层变化才开，画面静止时关闭（行 4114），避免无谓唤醒，省电。
**追问**：App 侧的 VSync 也能省吗？→ 能，Choreographer 的「按需订阅」（Q2）就是 App 侧省电机制。

### Q7. 掉帧（jank）是怎么判定的？
**常考厂商**：字节 / 大疆 / 车厂
**考点**：帧预算 + FrameTimeline
**答案**：帧耗时超过 `frameIntervalNanos`（行 290）即判定 jank。`FrameTimeline`（`FrameTimeline/FrameTimeline.cpp`）记录每帧 App 段与 SF 段的起止与 vsyncId，`dumpsys SurfaceFlinger --timestats` 直接给出分段耗时。
**追问**：怎么区分 App 慢还是 SF 慢？→ 看 FrameTimeline 里 App 绘制段与 SF 合成段各自耗时。

### Q8. 为什么动画有时比列表滚动更流畅？
**常考厂商**：小米 / 荣耀
**考点**：动画不走 App 绘制
**答案**：窗口动画由 WMS 的 `SurfaceAnimationRunner` 通过 Transaction 逐帧改 Layer 属性，不走 App 的 doFrame 绘制路径——App 主线程卡顿不影响动画合成；而列表滚动每帧都要 App 重新绘制，直接受 doFrame 预算影响。
**追问**：那动画为什么也受 VSync 限制？→ 属性是每帧（VSync 拍）提交一次，SF 每拍合成一次，动画帧率上限就是刷新率。

### Q9. 60Hz 设备上 App 能不能以 30fps 运行？
**常考厂商**：华为 / OPPO
**考点**：按需订阅与省电
**答案**：能。Choreographer 按需订阅 VSync（`scheduleVsyncLocked` 行 999），App 可以选择隔帧才 request；且 `FrameRateOverrideMappings`（`Scheduler/` 目录已核实存在）支持按窗口覆盖帧率。系统层面也会用 `setVsyncEnabled` 让不更新的合成不空转。
**追问**：低帧率会不会造成画面抖动？→ 若显示面板固定 60Hz，30fps 是「每两拍一帧」，均匀即流畅；不均匀（如 30 与 60 交替）才会抖。

### Q10. 线上卡顿怎么系统化定位？
**常考厂商**：所有（综合）
**考点**：定位方法论
**答案**：三步：①`dumpsys gfxinfo <包名>` 看 App 侧 janky 占比；②`dumpsys SurfaceFlinger --timestats` 看 SF 侧合成耗时；③systrace/atrace 把 App 绘制段与 SF 合成段对齐同一时间轴，看卡点在哪一段。FrameTimeline 数据是分段的依据。
**追问**：卡在 HWC 怎么进一步定位？→ HWC present 等待 Fence 超时 → 大概率驱动/硬件，交给 HAL 侧排查（边界）。

---

## 5. 新手阅读指引

### 第 1 步：理解「节拍」概念
- **读什么**：本文 1.4 架构图 + Q3。
- **为什么读**：VSync 是公共节拍，App 与 SF 都按它工作；先建立「拍子」心智模型再读代码。
- **答案要点**：硬件 vsync → DispSync 修正 → EventThread 分发两路；60Hz 一拍 16.6ms。
- **自测**：两路 VSync 来自同一个时钟吗？（是，同一 EventThread，只是相位不同。）

### 第 2 步：读 Choreographer 的一帧循环
- **读什么**：`Choreographer.java` 行 163/187/236/243/266/290/711/999。
- **为什么读**：doFrame 是 App 一切帧工作的入口，理解它就理解「为什么顺序是输入→动画→绘制」。
- **答案要点**：onVsync → MSG_DO_FRAME → doFrame → 三类回调 → scheduleVsyncLocked 订阅下一帧。
- **自测**：不主动 request 会怎样？（收不到 VSync，画面静止，省电。）

### 第 3 步：理解三缓冲与掉帧
- **读什么**：本文 2.4 表格 + 3.3 时序对比。
- **为什么读**：掉帧问题 90% 与缓冲/预算有关。
- **答案要点**：双缓冲丢帧、三缓冲延迟一帧；帧预算 16.6ms@60Hz。
- **自测**：GC 卡顿 30ms 会掉几帧？（60Hz 下约 2 帧；三缓冲只吸收「偶发超一帧」的波动。）

### 第 4 步：动手验证
```bash
# 看刷新率与帧间隔
adb shell dumpsys SurfaceFlinger | grep -iE "refresh rate|vsync"
# 看帧时间统计（掉帧分段）
adb shell dumpsys SurfaceFlinger --timestats
# 看 App 侧 janky
adb shell dumpsys gfxinfo <包名>
# 抓一段 systrace 对齐 App 与 SF 时间轴
adb shell atrace gfx view sched freq idle --time=5
```
- **自测**：滚动列表时 `dumpsys gfxinfo` 的 `Janky frames` 会增加吗？（会，绘制超帧即计入。）

---

## 6. 边界说明

### 深入分析（强耦合的 Native 环节）
- **DispSync 时钟修正**：硬件 vsync 有抖动，`DispSyncSource`（`Scheduler/DispSyncSource.cpp`）用软件模型修正漂移后输出稳定 vsync。其内部 PID 调节算法属 Scheduler 边界，本文只描述「修正后分发」的作用。
- **EventThread 分发**：`Scheduler/EventThread.cpp` 维护 App 与 SF 两个连接（`SurfaceFlinger.cpp` 行 3134/3135 统计连接数），带相位偏移投递。实现细节属边界。
- **FrameTimeline 内核侧**：帧时间线部分数据来自内核/驱动（vsync id 对齐），本文只讲上层统计模型。

### 简要说明（弱相关）
- **多刷新率 / 可变刷新率**：`FrameRateOverrideMappings`、LTPO 等可变刷新率机制属显示面板/驱动协同范畴，本文以固定刷新率模型为准。
- **HWC 内部 vsync**：HWC present 后的硬件刷新时序属 HAL/驱动，SF 只保证「在合适的软件节拍提交」。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: 同步时钟与 VSync 刷新"]
    DS["DispSync 时钟修正"]
    ET["EventThread 分发"]
    CH["Choreographer App 帧调度"]
    SF["SurfaceFlinger 合成"]
    FT["FrameTimeline 帧统计"]
    HWC["HWC HAL 刷新"]
    SELF -->|修正漂移| DS
    DS -->|软件 vsync| ET
    ET -->|App 连接| CH
    ET -->|SF 连接| SF
    CH -->|帧耗时上报| FT
    SF -->|合成耗时上报| FT
    SF -->|present| HWC
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| DispSync | 硬件 vsync 修正为软件 vsync | `frameworks/native/services/surfaceflinger/Scheduler/DispSyncSource.cpp` | 时钟漂移修正（边界） |
| EventThread | 向 App/SF 分发两路 VSync | `.../Scheduler/EventThread.cpp` | 节拍分发与相位偏移 |
| Choreographer | 消费 App 侧 VSync，调度 doFrame | `frameworks/base/core/java/android/view/Choreographer.java` | 输入/动画/绘制顺序执行 |
| SurfaceFlinger | 消费 SF 侧 VSync，驱动合成 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | commit/composite/present（行 2709/2630） |
| FrameTimeline | 记录帧起止与耗时 | `.../FrameTimeline/FrameTimeline.cpp` | 掉帧判定与分段定位 |
| HWC HAL | 最终刷新 | `hardware/interfaces/graphics/composer/2.4/` | present 后硬件刷新（边界） |

### 7.3 逐模块业务说明

**DispSync（时钟源）**：把有抖动的硬件 vsync 修正为稳定软件 vsync。**业务边界：DispSync 管「时钟准不准」，不管「谁在用这个时钟」。**

**EventThread（分发器）**：维护 App 与 SF 两个连接（`SurfaceFlinger.cpp` 行 3134/3135），带相位偏移投递 vsync。**业务边界：只负责「按时发信号」，App 与 SF 各自决定收到信号后干什么。**

**Choreographer（App 侧消费者）**：收到 VSync 后 `doFrame`，按 INPUT → ANIMATION → TRAVERSAL 执行回调（行 236/243/266），画完 `scheduleVsyncLocked` 订阅下一拍。**业务边界：管「这一拍干什么」，不管「画到哪」（那是 Surface/BufferQueue 的事）。**

**SurfaceFlinger（SF 侧消费者）**：收到 VSync 后 `onMessageRefresh`（行 2709）→ commit/composite/present；无变化时 `setVsyncEnabled(false)`（行 2248）关 VSync 省电。**业务边界：管「这一拍合成什么」。**

**FrameTimeline（统计方）**：记录 App 段与 SF 段耗时，供掉帧判定。**业务边界：只记录与统计，不改调度。**

**与其它专题的衔接**：全链路见 `sf/02_display_pipeline`；缓冲与三缓冲见 `sf/04_buffer_queue`（规划）；合成与 HWC 交互见 `sf/05_composition`（规划）；卡顿定位见 `sf/06_performance`（规划）。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「两路 VSync 是两套时钟」——错**：来自同一 `EventThread`/DispSync 时钟源，只是连接与相位不同。
2. **「Choreographer 每拍都执行三类回调」——不一定**：某一类回调没有注册就不执行；`doFrame` 只做「该做的事」。
3. **「三缓冲 = 不丢帧」——错**：只吸收偶发短时波动，持续超帧照样丢。
4. **「VSync 永远开着」——错**：App 按需订阅（`scheduleVsyncLocked` 行 999）、SF 按需使能（`setVsyncEnabled` 行 2248），都是「有活才干活」的省电设计。
5. **「一帧延迟是掉帧」——混淆**：固有链路延迟（VSync 对齐，约 1-2 帧）是正常设计；掉帧是「超过预算的异常延迟」。

### 8.2 调试命令（本基线真实可用）

```bash
# 刷新率与 vsync 信息
adb shell dumpsys SurfaceFlinger | grep -iE "refresh rate|vsync"
# 帧时间统计（App 段 vs SF 段）
adb shell dumpsys SurfaceFlinger --timestats
# App 侧 janky 统计
adb shell dumpsys gfxinfo <包名>
# 窗口帧率覆盖（可变刷新率验证）
adb shell dumpsys SurfaceFlinger | grep -i "frame rate override"
# 观察 vsync 开关日志
adb logcat -s SurfaceFlinger | grep -iE "vsync|refresh"
```

### 8.3 版本差异（本基线现状）

- **Scheduler 目录是 Android 11+ 演进**：`DispSync`/`EventThread` 从 SF 主体抽到 `Scheduler/` 子目录（已核实存在），VSync 调度与合成解耦。
- **FrameRateOverrideMappings**：按窗口覆盖帧率的能力（`Scheduler/FrameRateOverrideMappings.cpp`），配合高刷/LTPO 面板。
- **FrameTimeline Android 12+**：掉帧统计的标准数据源，`--timestats` 是它的 dumpsys 出口。

### 8.4 面试陷阱速查

- 问「一帧怎么组织的」→ 必须答 doFrame 顺序 + 按需订阅 + 帧预算，只背「Choreographer 管绘制」会被追问细节。
- 问「三缓冲代价」→ 帧延迟 +16ms 是标准答案，别只说「更流畅」。
- 问「怎么定位卡顿」→ FrameTimeline 分段（App/SF/HWC）+ dumpsys，是体系化答案。
- 问「动画为什么流畅」→ 动画走 Transaction 改 Layer 属性、不走 App 绘制，是区分「绘制卡」与「合成卡」的经典考点。

### 8.5 与其它专题衔接

- 全链路中的 VSync 角色：`sf/02_display_pipeline`。
- 缓冲与三缓冲详解：`sf/04_buffer_queue`（规划）。
- 合成与 HWC 交互：`sf/05_composition`（规划）。
- 性能与卡顿分析：`sf/06_performance`（规划）。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把 VSync 的定义再复述一遍，而是把「知道有个节拍器」变成「能讲清时钟怎么来、怎么分两路、怎么和掉帧挂钩」。先用 ZPD 找到自己缺哪段脚手架，再用费曼三轮：第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到高刷、可变帧率等场景。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 显示器按固定频率刷新；没有同步会撕裂；App 在主线程里刷新界面 | 不看本文能说出「为什么画完立刻上屏会撕裂」 | 答不出先补 1.2 第 1 条与 1.1 |
| 最近发展区（借力可学会） | 硬件 vsync 经 DispSync 修正为软件 vsync、EventThread 分发 App/SF 两路、相位偏移、Choreographer 的 doFrame 三类回调与按需订阅、帧预算 16.6ms、三缓冲吸收波动、FrameTimeline 分段统计、setVsyncEnabled 省电 | 借助 1.4 架构图与 3.1/3.2 时序图，能说明一拍内 App 与 SF 各做什么、相位偏移为何不多等一帧 | 先看 1.4 → 合上文档画「时钟 → 两路消费者」图 → 只卡壳处回看 2.x |
| 超出当前区（暂不要求） | DispSync 的 PID 漂移修正算法、EventThread 内部投递实现、HWC 硬件 vsync 时序、LTPO 面板可变刷新率协同 | 知道它们属 Scheduler / HAL / 显示面板边界即可 | 读第 6 章边界说明；需要时看 `sf/02_display_pipeline`、`sf/05_composition` |

**先行组织者（读前 30 秒）**：把 VSync 想成「全厂共用的整点报时钟」——挂钟本身走时会抖，于是有个校时员（DispSync）把硬件信号校成规整的整点铃声；广播员（EventThread）把铃声分两路播出去，给 App 那一路稍早、给 SF 那一路稍晚（相位偏移），让 App 刚把活干完，SF 就正好开始总装；谁有活才预约听铃，没活就不打扰（按需订阅 / setVsyncEnabled 省电）。

**本专题 3 个代码锚点（记住这 3 处，节拍主链就散不了）**：
1. App 侧入口：`Choreographer.java` 行 163 的 `MSG_DO_FRAME`、行 187/286 的 `FrameDisplayEventReceiver`、行 236/243/266 的 INPUT/ANIMATION/TRAVERSAL、行 999 的 `scheduleVsyncLocked`。
2. 时钟与分发：`Scheduler/DispSyncSource.cpp` 修正漂移，`Scheduler/EventThread.cpp` 分发两路；本基线相位默认 App/SF 各 1ms（`Scheduler/VsyncConfiguration.cpp` 行 119-121），`MTK_SF_CTSONGSI_FIX` 下 HWC 最短工作时长默认 23ms（行 139-143）。
3. SF 侧消费：`SurfaceFlinger.cpp` 行 2709/2718 的 refresh（开头校正：厂商钩子，真正入口在 `Scheduler/MessageQueue.cpp` 行 51-61）、行 2630 的 `composite`、行 2248 的 `setVsyncEnabled`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借架构图起步）**：不用 DispSync、EventThread、Fence 这些词，把「手机画面为什么看着不撕、卡顿又是怎么定义的」讲明白。

**我的 30 秒人话版**：
> 屏幕不是想换画面就换，它有自己的节拍，大概每秒 60 次（高刷屏 90 或 120 次），每次节拍到来前才换一张完整的图。手机里画界面的程序和拼画面的程序都跟着这个节拍走：画界面的先收到铃声，按「先处理触摸、再推动画、最后重新排版绘制」的顺序把这一拍要变的内容画好；拼画面的稍晚收到铃声，把这一拍攒下的变化拼成整屏交出去。铃声由系统统一校准后分两路播，所以两边步调一致。如果某一拍里画界面超时了，这张图就赶不上这一拍，用户看到的就是顿一下——这就是掉帧。画面没变化时，系统会干脆不听铃声，省电。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「铃声校准后分两路」具体指什么 | 1.4 架构图：硬件 vsync → DispSync 软件 vsync → EventThread 分发 App/SF 两连接；相位偏移在 1.4 知识点评述与 Q4 | 两路来自同一时钟源但相位不同：App 那路先到、SF 那路后到，衔接好就不多等一帧 |
| 「超时」怎么算 | `Choreographer.java` 行 290 的 `mFrameIntervalNanos = 1000000000 / getRefreshRate()`（2.2 节） | 60Hz 一拍 16.6ms，90Hz 11.1ms，120Hz 8.3ms；任何环节超这个预算就赶不上 |
| 画面没变化时怎么省电 | `setVsyncEnabled`（`SurfaceFlinger.cpp` 行 2248）、关闭路径行 4114；App 侧 `scheduleVsyncLocked` 行 999 按需订阅（2.1/2.3 节） | 两边都是「有活干才预约铃声」：App 不 request 就收不到 VSync，SF 无变化就关 VSync |

**本轮过关标准**：合上文档，能用「校时员 + 广播员 + 两路铃声 + 预约听铃」讲清 VSync 从哪来、分给谁、为什么省电，并说出 60Hz 下的一拍预算是多少。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出本专题最容易讲混的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：App 和 SF 各订阅一路 VSync，为什么不会平白多等一帧？
   - **答**：两路来自同一 EventThread 时钟源，但带相位偏移：App 侧 VSync 先到触发绘制，SF 侧后到触发合成，时间差刚好让 App 画完的 buffer 赶上 SF 的合成窗口。偏移设不好，App 画完就要等 SF 下一个周期，多出一帧延迟。
   - **源码证据**：1.4 节知识点评述、Q4、开头校正的相位默认 App/SF 各 1ms（`VsyncConfiguration.cpp` 行 119-121）。
2. **追问**：`setVsyncEnabled` 和 Choreographer 的按需订阅，是不是同一回事？
   - **答**：机制不同但思路相同。SF 侧用 `setVsyncEnabled`（行 2248）统一开关节拍，无图层变化时关闭（行 4114）；App 侧在 `scheduleVsyncLocked`（`Choreographer.java` 行 999）里主动请求下一拍，不请求就收不到 VSync。一个在消费端开关，一个在生产端预约。
   - **源码证据**：2.1 节、2.3 节、Q2、Q6、8.1 节第 4 条。
3. **追问**：`onMessageRefresh` 在 `SurfaceFlinger.cpp` 行 2709，是 AOSP 原生入口吗？
   - **答**：不是。本基线行 2706-2721 是 `#ifdef MTK_SF_MSYNC` 厂商钩子 `mMSyncSfApi->onMessageRefresh`；真正帧循环入口在 `Scheduler/MessageQueue.cpp` 行 51-61（`handleMessage` → `commit` → `composite`），2.3 节引用行 2709/2718 都按此理解。
   - **源码证据**：开头本基线校正第 9 行、2.3 节、`MessageQueue.cpp` 行 51-61。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「两路 VSync 是两套时钟」→ 错。来自同一 EventThread/DispSync 时钟源，只是连接与相位不同（8.1 节第 1 条）。
- **反例 2**：「每个 VSync 都执行三类回调」→ 不一定。某一类没注册就不执行，`doFrame` 只做该做的事（8.1 节第 2 条）。
- **反例 3**：「三缓冲就完全不丢帧」→ 错。只吸收偶发短时波动，持续超帧照样丢（8.1 节第 3 条、Q5 追问）。
- **反例 4**：「一帧延迟就是掉帧」→ 混淆。VSync 对齐的 1-2 帧固有延迟是设计，掉帧是超过预算的异常（8.1 节第 5 条）。
- **反例 5**：「VSync 一直开着」→ 错。App 按需订阅、SF 按需使能（8.1 节第 4 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 16.6ms 从哪来、帧预算与刷新率的关系 → 回看 2.2 与 Q3。
2. 把三缓冲解释成「三个 buffer 所以不卡」，说不出「在途缓冲」和 +16ms 代价 → 回看 2.4 表格与 Q5。
3. 被问 `setVsyncEnabled`/`scheduleVsyncLocked` 时讲不出两侧各自的省电方式 → 回看 2.1、2.3、Q6。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘分发图」讲清同步时钟与 VSync 机制，并能把「统一节拍 + 按需订阅 + 分段统计」框架迁移到高刷与可变帧率场景。

**三句话压缩版**：
1. **是什么**：VSync 是显示器刷新节拍，Android 用 DispSync 校正、EventThread 分发给 App 与 SF 两路，作为全系统图形公共节拍。
2. **怎么走**：App 侧 `FrameDisplayEventReceiver`（行 187/286）收 VSync → `MSG_DO_FRAME` 行 163/711 → doFrame 按 INPUT/ANIMATION/TRAVERSAL（行 236/243/266）执行 → `scheduleVsyncLocked` 行 999 预约下一拍；SF 侧收 VSync 后 `composite` 行 2630 等三阶段合成，无变化时 `setVsyncEnabled(false)` 行 2248；两路靠相位偏移衔接。
3. **为什么/边界**：相位偏移避免多等一帧；帧预算 16.6ms（行 290）决定掉帧；三缓冲把偶发超帧变延迟一帧；FrameTimeline 分段统计是定位基础；DispSync 内部算法、HWC 时序属边界。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶上写「硬件 vsync → DispSync → EventThread」；EventThread 向下分两条箭头：左「App 连接（早一点）」到 `Choreographer`，右「SF 连接（晚一点）」到 `SurfaceFlinger`，两箭头间标相位偏移；App 框内按顺序写 `INPUT → ANIMATION → TRAVERSAL → scheduleVsyncLocked 999`；SF 框内写 `refresh 2709 → composite 2630 → setVsyncEnabled 2248`；底部画一条时间轴标「一拍 16.6ms 预算」，超线画一个红色掉帧标记，旁边写「FrameTimeline App 段 / SF 段」。

**迁移题（换场景仍用同一框架）**：
- 问题：换到 120Hz 高刷屏或某窗口设置 60fps 上限，本专题的框架里哪些数字变了、哪些机制不变？
- 参考思路：机制不变——仍是 DispSync 校正、两路分发、相位偏移、按需订阅；变的是帧预算按刷新率重算（120Hz 为 8.3ms，行 290 的公式），以及 `FrameRateOverrideMappings`（`Scheduler/` 目录已核实存在）可按窗口覆盖帧率，让低帧率窗口隔拍绘制。
- **参考思路的正确性提示**：`FrameRateOverrideMappings` 为 8.3 节与 Q9 的方法名级描述，内部行号本基线未核；答题时只给机制描述，行号只引用 `Choreographer.java` 行 290。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「硬件 vsync → DispSync → EventThread → App/SF」分发图，标出 187/236/290/999/2709/2248 六个锚点。
2. 解释「为什么两路 VSync 不会多等一帧」「为什么 120Hz 下同样的 App 更容易卡」。
3. 给定「滑动列表间歇掉帧」，用帧预算 + 三缓冲 + FrameTimeline 分段三要素给出排查顺序，并说明如何用 `dumpsys gfxinfo <包名>` 与 `--timestats` 验证。

**回到原文补课路径**：
- 时钟与分发：重读 1.4、2.3、7.3 的 DispSync/EventThread 段。
- App 帧模型：重读 2.1-2.2、Q2-Q3。
- 三缓冲与统计：重读 2.4-2.5、Q5-Q7；全链路见 `sf/02_display_pipeline`，缓冲细节见 `sf/04_buffer_queue`，卡顿定位见 `sf/06_performance`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
