# SurfaceFlinger 调试手册（功能 11）

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测。
> 核心文件：`SurfaceFlinger.cpp`、`FrameTimeline.cpp/.h`、`BufferQueueProducer.cpp`、`BufferQueueConsumer.cpp`、`HWComposer.cpp`、`HWC2.cpp`。
> 一句话摘要：SF 调试的关键是**把「App 帧、BufferQueue、SF 合成、HWC present」四段的时间戳对齐**；`dumpsys SurfaceFlinger` 给状态，`--latency` 给逐帧时间，Perfetto/FrameTimeline 给归因。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

SurfaceFlinger 接收各 Layer 的 buffer，按 Z-order/可见性决定合成方式，交给 HWC 或 GPU，最后 present。调试对象是「一帧在四段里各花了多久、有没有被丢/等」：

1. App：绘制、`queueBuffer`；
2. BufferQueue：槽位、fence、背压；
3. SF：latch、合成决策、`present`；
4. HWC：validate/present、release fence。

### 1.2 为什么 `--latency` 比 `dumpsys` 更有用

`dumpsys SurfaceFlinger` 是状态快照；`--latency` 是逐帧的 `desiredPresentTime`/`actualPresentTime`/`frameReadyTime`，能直接算掉帧与延迟。

### 1.3 调试入口地图

```mermaid
graph TD
    S["现象: 掉帧/黑屏/花屏/卡死"]
    D["dumpsys SurfaceFlinger"]
    L["--latency 逐帧时间"]
    F["FrameTimeline 与 Perfetto"]
    G["gfxinfo framestats"]
    S --> D --> L --> F --> G
```

---

## 2. 核心代码剖析

### 2.1 知识点一：`dumpsys SurfaceFlinger` 的参数入口

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 6080-6085 实测
{"--latency"s, argsDumper(&SurfaceFlinger::dumpStatsLocked)},        // 行 6080
{"--latency-clear"s, argsDumper(&SurfaceFlinger::clearStatsLocked)},// 行 6081
{"--timestats"s, protoDumper(&SurfaceFlinger::dumpTimeStats)},      // 行 6085
```

```cpp
// 同上 行 6160 / 6188 / 6192 / 6417
void SurfaceFlinger::dumpStatsLocked(...);       // 行 6160
void SurfaceFlinger::dumpTimeStats(...);         // 行 6188
void SurfaceFlinger::dumpFrameTimeline(...);     // 行 6192
void SurfaceFlinger::dumpAllLocked(...);         // 行 6417
```

**常用命令**：

| 命令 | 用途 |
|---|---|
| `dumpsys SurfaceFlinger` | 全量状态：Display、Layer、HWC、合成 |
| `dumpsys SurfaceFlinger --list` | Layer 名列表 |
| `dumpsys SurfaceFlinger --latency <Layer>` | 逐帧时间戳 |
| `dumpsys SurfaceFlinger --latency-clear` | 清空统计 |
| `dumpsys SurfaceFlinger --timestats` | 时间统计 |
| `dumpsys SurfaceFlinger --frame-timeline` | FrameTimeline 信息（若可用） |
| `dumpsys SurfaceFlinger --display-id` | 显示标识 |

### 2.2 知识点二：`--latency` 的字段怎么读

`--latency` 每个 Layer 输出多行三元组（不同版本字段名略有差异）：

| 字段 | 含义 | 用途 |
|---|---|---|
| `desiredPresentTime` | App 希望上屏的时间 | 与 VSync 对齐 |
| `actualPresentTime` | 实际 present 时间 | 算延迟/掉帧 |
| `frameReadyTime` | 帧准备好的时间 | 算 App/SF 哪段慢 |

**算法**：

- 帧间隔 = 相邻 `actualPresentTime` 差；
- 掉帧 = 间隔 > 1.5 × 刷新周期；
- 延迟 = `actualPresentTime - desiredPresentTime`；
- 若 `frameReadyTime` 晚于 `desiredPresentTime`，是 App 侧晚；若 ready 早但 actual 晚，是 SF/HWC 侧晚。

### 2.3 知识点三：`dumpsys SurfaceFlinger` 的关键段

| 段 | 看什么 | 异常判断 |
|---|---|---|
| `Display` | 分辨率、刷新率、power mode | 刷新率/模式不对 |
| `Layer` | 名称、Z、可见性、alpha、buffer 数 | 缺 Layer/可见性错 |
| `Composition type` | DEVICE/CLIENT/SOLID_COLOR | 大量 CLIENT → GPU 回退 |
| `HWC` | display、validate/present、fence | present 失败/超时 |
| `FrameTimeline` | 帧阶段、jank 类型 | 定位 App/SF/HWC |

### 2.4 知识点四：FrameTimeline 把 jank 归因到阶段

```cpp
// frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.h 行 279 / 297 / 355 实测
class FrameTimeline { ... };                       // 行 279
virtual void addSurfaceFrame(...) = 0;             // 行 297
class FrameTimeline : public ... { ... };          // 行 355
```

```cpp
// .../FrameTimeline.cpp 行 829 / 854 实测
void FrameTimeline::addSurfaceFrame(...);          // 行 829
void FrameTimeline::DisplayFrame::addSurfaceFrame(...); // 行 854
```

FrameTimeline 把一帧拆成 `App`/`SurfaceFlinger`/`Display` 等阶段；Perfetto 的 `FrameTimeline` 数据源可直接看 jank 归因。

### 2.5 知识点五：`gfxinfo framestats` 是 App 侧时间线

```bash
adb shell dumpsys gfxinfo <包名> framestats
```

列含义（常见）：

| 列 | 含义 |
|---|---|
| `Flags` | 帧标志 |
| `IntendedVsync` | 计划 VSync |
| `Vsync` | 实际 VSync |
| `OldestInputEvent`/`NewestInputEvent` | 输入时间 |
| `HandleInputStart`/`AnimationStart`/`PerformTraversalsStart` | 输入/动画/遍历 |
| `DrawStart`/`SyncQueued`/`SyncStart` | 绘制/同步 |
| `IssueDrawCommandsStart`/`SwapBuffers`/`FrameCompleted` | GPU/提交/完成 |

**读法**：`FrameCompleted - IntendedVsync` 是端到端；`DrawStart - PerformTraversalsStart` 是测量/布局；`SwapBuffers - IssueDrawCommandsStart` 是 GPU。

### 2.6 知识点六：Perfetto/Systrace 的抓取

```bash
# Perfetto
adb shell perfetto -o /data/misc/perfetto-traces/trace -t 10s \
  -s gfx view wm sched freq idle binder_driver
adb pull /data/misc/perfetto-traces/trace

# Systrace/atrace
adb shell atrace -t 10 -b 8192 gfx view wm sched freq idle binder_driver
```

重点看：`SurfaceFlinger` 的 `onMessageRefresh`/`composite`、`BufferQueue` 的 `dequeue/queue`、`HWC` 的 `validate/present`、`FrameTimeline` 的 jank 标记。

---

## 3. 调试流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant U as 复现
    participant A as App
    participant B as BufferQueue
    participant S as SF
    participant H as HWC
    U->>A: gfxinfo framestats
    A->>B: queueBuffer
    B->>S: latch
    S->>H: validate 与 present
    H-->>S: release fence
    S-->>U: --latency 与 FrameTimeline
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 掉帧怎么判断是 App 还是 SF？
**常考厂商**：Google / 小米
**考点**：掉帧归因
**答案**：
- `gfxinfo framestats` 看 App 的 `FrameCompleted - IntendedVsync`、`DrawStart`、`SwapBuffers`；
- `SurfaceFlinger --latency` 看 `frameReadyTime` 与 `actualPresentTime`；
- FrameTimeline/Perfetto 看 jank 类型。
- 若 App 晚 → App；若 ready 早但 present 晚 → SF/HWC。
- **加分项**：别只看平均帧率，要看 P90/P99。

### Q2. 黑屏但系统有声音/触摸正常，怎么查？
**常考厂商**：OPPO / 车厂
**考点**：Layer/合成
**答案**：
- `dumpsys SurfaceFlinger` 看目标 Layer 是否存在、可见、buffer 数；
- `dumpsys window` 看窗口 `mHasSurface`；
- `dumpsys SurfaceFlinger --latency` 看是否有 present。
- **加分项**：Layer 存在但无 buffer → App；有 buffer 但 present 失败 → HWC。

### Q3. 绿屏/花屏/条纹，常见原因是什么？
**常考厂商**：vivo / 比亚迪
**考点**：格式/stride
**答案**：
- 格式不匹配（YUV/NV12/P010）、stride 错、dataSpace 错；
- buffer 复用/未 fence 同步；
- GPU/HWC 采样错误。
- **加分项**：先看 `dumpsys SurfaceFlinger` 的 format/dataSpace，再看 `--latency` 是否抖动。

### Q4. BufferQueue 卡死/dequeue 超时，怎么定位？
**常考厂商**：字节 / 快手
**考点**：背压
**答案**：
- `dumpsys SurfaceFlinger` 看 `queued-frames`、`frame-dropped`；
- 消费者不 release → 槽位耗尽；
- 生产/消费线程阻塞、fence 不 signal。
- **加分项**：`BufferQueueProducer.cpp:454`/`BufferQueueConsumer.cpp:78` 的等待路径。

### Q5. acquire/release fence 超时意味着什么？
**常考厂商**：华为 / 车厂
**考点**：fence
**答案**：
- acquire fence：生产者等可写；release fence：消费者等可读。
- 超时通常是对端 GPU/显示未完成，或 fence fd 泄漏/未 dup。
- **加分项**：Perfetto 看 fence 时间线；`dumpsys SurfaceFlinger` 看 fence 状态。

### Q6. VSync 异常/相位错乱，怎么查？
**常考厂商**：Google / 荣耀
**考点**：VSync
**答案**：
- Perfetto 看 `VSync`/`Scheduler`；`dumpsys SurfaceFlinger` 看刷新率/phase；
- 检查 `VsyncConfiguration`、HWC `setVsyncEnabled`。
- **加分项**：本基线相位默认 App/SF 各 1ms，见 `sf/03`。

### Q7. 为什么 HWC 会回退 Client 合成？
**常考厂商**：OPPO / 车厂
**考点**：合成决策
**答案**：
- plane 数、格式、缩放、blend、secure 等约束；
- validate 返回 `HAS_CHANGES`，部分层降为 CLIENT。
- 查 `dumpsys SurfaceFlinger` 的 composition type 与 HWC 日志。
- **加分项**：回退不等于 bug，可能是能力/策略。

### Q8. HWC present 失败/超时，怎么查？
**常考厂商**：车厂 / Tier1
**考点**：HWC
**答案**：
- `dumpsys SurfaceFlinger` 的 HWC 段；vendor composer 日志；
- `lshal` 看 composer 服务；
- present fence 不 signal → 驱动/DPU。
- **加分项**：区分 `validate` 失败与 `present` 失败。

### Q9. 虚拟屏/录屏黑屏或花屏，怎么查？
**常考厂商**：字节 / 车厂
**考点**：VirtualDisplay
**答案**：
- `dumpsys SurfaceFlinger` 看虚拟 Display 与 Layer；
- 录屏看 `VirtualDisplaySurface`/`MediaCodec`；
- 格式/尺寸/consumer 是否匹配。
- **加分项**：虚拟屏的合成路径与主屏不同。

### Q10. SurfaceFlinger 崩溃后系统表现是什么？怎么取证？
**常考厂商**：华为 / 小米
**考点**：SF crash
**答案**：
- 黑屏/重启、`surfaceflinger` 进程重启；
- tombstone + logcat `SurfaceFlinger`；
- 查最近 Layer/Buffer/HWC 操作。
- **加分项**：SF 崩溃常伴随 HWC/驱动问题。

---

## 5. 新手阅读指引

#### 第 1 步：先看 Layer 是否存在
- **读什么**：`dumpsys SurfaceFlinger` 的 Layer 段。
- **为什么读**：没有 Layer 就没有画面。
- **答案要点**：Layer 名、Z、visible、buffer 数。
- **自测问题**：Layer 存在但 `queued-frames=0` 说明什么？

#### 第 2 步：再看逐帧时间
- **读什么**：`--latency` 三元组。
- **为什么读**：状态看不出掉帧，时间戳可以。
- **答案要点**：desired/actual/frameReady。
- **自测问题**：ready 早但 actual 晚，问题在哪段？

#### 第 3 步：最后看 FrameTimeline/Perfetto
- **读什么**：FrameTimeline 的 jank 类型、Perfetto 的 gfx/view。
- **为什么读**：归因到 App/SF/HWC。
- **答案要点**：阶段耗时与 jank 标记。
- **自测问题**：FrameTimeline 的 jank 类型有哪几类？

#### 动手验证
```bash
adb shell dumpsys SurfaceFlinger > sf.txt
adb shell dumpsys SurfaceFlinger --latency <layer> > latency.txt
adb shell dumpsys gfxinfo <pkg> framestats > gfx.txt
```

---

## 6. 边界说明

**深入分析**：
- Layer/BufferQueue/合成/Fence/FrameTimeline 的调试方法。

**简要说明**：
- HWC 厂商驱动细节只给排查入口。
- 新版 SF 差异见 `sf/10_version_diff`。

**明确不做**：
- 不把 `dumpsys SurfaceFlinger` 全量贴进问题单。
- 不在量产机长期开 Perfetto 全量标签。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["SF 调试"]
    SELF --> APP["App 与 BufferQueue"]
    SELF --> HWC["HWC 与 DPU"]
    SELF --> WMS["WMS 窗口与 Layer"]
    SELF --> FT["FrameTimeline 与 Perfetto"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理业务 |
|---|---|---|---|
| App | 绘制/queueBuffer | `ViewRootImpl.java`、`BufferQueueProducer.cpp` | 生产帧 |
| BufferQueue | 槽位/fence | `BufferQueueCore.cpp` | 背压 |
| HWC | validate/present | `HWComposer.cpp`、`HWC2.cpp` | 硬件合成 |
| WMS | Layer 归属 | `WindowState.java` | 窗口层级 |
| FrameTimeline | 阶段归因 | `FrameTimeline.cpp` | jank 分析 |

---

## 8. 教学专家补充

### 8.1 案例一：滑动掉帧

**取证**：
```bash
adb shell dumpsys gfxinfo <pkg> framestats > gfx.txt
adb shell dumpsys SurfaceFlinger --latency <layer> > latency.txt
adb shell perfetto -o /data/misc/perfetto-traces/trace -t 10s -s gfx view wm sched freq
```

**判断**：gfxinfo 的 `FrameCompleted - IntendedVsync` 大 → App；`--latency` 的 ready 早 actual 晚 → SF/HWC；Perfetto 看是 GPU 还是 HWC present。

**处理**：App 侧降负载/异步；SF/HWC 侧查合成回退/刷新率。

### 8.2 案例二：绿屏/花屏

**取证**：
```bash
adb shell dumpsys SurfaceFlinger | grep -A10 "format\|dataSpace"
adb shell dumpsys SurfaceFlinger --latency <layer>
```

**判断**：格式/stride/dataSpace 不匹配；buffer 复用未同步；HWC 采样错误。

**处理**：修格式/stride；加 fence；必要时强制 CLIENT 合成验证。

### 8.3 案例三：BufferQueue 卡死

**取证**：
```bash
adb shell dumpsys SurfaceFlinger | grep -A20 "queued-frames\|frame-dropped"
adb shell dumpsys gfxinfo <pkg>
adb shell perfetto -t 5s -s gfx sched binder_driver
```

**判断**：queued-frames 持续满、frame-dropped 增长；消费者不 release；fence 不 signal。

**处理**：修消费者释放/fence；检查 App 是否阻塞在 dequeue。

### 8.4 命令速查表

| 目的 | 命令 |
|---|---|
| 全量状态 | `dumpsys SurfaceFlinger` |
| Layer 列表 | `dumpsys SurfaceFlinger --list` |
| 逐帧时间 | `dumpsys SurfaceFlinger --latency <layer>` |
| 时间统计 | `dumpsys SurfaceFlinger --timestats` |
| App 帧 | `dumpsys gfxinfo <pkg> framestats` |
| Perfetto | `perfetto -t 10s -s gfx view wm sched freq` |
| Systrace | `atrace -t 10 gfx view wm sched freq` |

### 8.5 易错点

1. **只看平均帧率**：要看 P90/P99 与逐帧时间。
2. **把 ready 晚当 SF 问题**：ready 是 App 侧。
3. **忽略 fence**：fence 不 signal 会表现成卡死。
4. **把 HWC 回退当 bug**：先看能力/策略。
5. **全量 Perfetto**：标签太多会丢事件/占空间。

### 8.6 与其他专题的衔接

- 一帧旅程：`sf/02`；BufferQueue：`sf/04`；合成：`sf/05`；性能：`sf/06`。
- 故障树：`sf/09_troubleshooting`。
- 工具：`perf_debug/02_tools`、`perf_debug/03_jank_cases`。
- 新版差异：`sf/10_version_diff`。

### 8.7 `--latency` 样例与计算

```text
1660000000000  1660000000000  1660000000000
16600016666666 16600018000000 16600017000000
...
```

三列通常为 `desiredPresentTime`、`actualPresentTime`、`frameReadyTime`（单位 ns）。计算：

- 刷新周期 = 1e9 / 刷新率（60Hz ≈ 16.67ms）；
- 帧间隔 = 相邻 `actualPresentTime` 差；
- 掉帧 = 间隔 > 1.5 × 周期；
- 延迟 = `actualPresentTime - desiredPresentTime`；
- App 晚 = `frameReadyTime > desiredPresentTime`；
- SF/HWC 晚 = `frameReadyTime <= desiredPresentTime` 且 `actualPresentTime` 晚。

**注意**：不同版本列顺序/含义可能不同，先确认基线；不要拿不同 Layer 的行直接比。

### 8.8 常见 dumpsys 段落实例

```text
Display 0 HWC layers:
  Layer name: com.example/com.example.MainActivity#0
    Composition type: DEVICE
    Buffer count: 3
    Visible: true
```

- `Composition type: DEVICE` 是 HWC 合成；`CLIENT` 是 GPU 回退；
- `Buffer count` 是当前队列中的 buffer 数；
- `Visible` 是 SF 视角的可见性。

```text
HWC display 0:
  validate: OK
  present: OK
  presentFence: ...
```

- `validate` 失败看能力/格式/plane；
- `present` 失败看驱动/DPU/fence。

### 8.9 常见误判

1. **把 `frameReadyTime` 当上屏时间**：上屏看 `actualPresentTime`。
2. **只看平均帧率**：看 P90/P99 与逐帧。
3. **把 HWC 回退当 bug**：先看能力/策略。
4. **忽略 fence**：fence 不 signal 会像卡死。
5. **不同 Layer 混比**：只比同一 Layer 的时间序列。

### 8.10 现场取证清单

| 顺序 | 取证项 | 命令/文件 | 目的 |
|---|---|---|---|
| 1 | Layer 状态 | `dumpsys SurfaceFlinger` | 是否存在/可见/buffer |
| 2 | 逐帧时间 | `--latency <layer>` | 掉帧/延迟 |
| 3 | App 帧 | `dumpsys gfxinfo <pkg> framestats` | App 侧耗时 |
| 4 | 合成方式 | `dumpsys SurfaceFlinger` | DEVICE/CLIENT 回退 |
| 5 | HWC | `dumpsys SurfaceFlinger` HWC 段 | validate/present/fence |
| 6 | 时间线 | Perfetto `gfx view wm sched` | 阶段归因 |
| 7 | FrameTimeline | `--frame-timeline` 或 Perfetto | jank 类型 |
| 8 | 崩溃 | tombstone/logcat | SF/HWC 崩溃 |

> 取证时先固定「同一 Layer、同一时间段」，再做 App 与 SF 的对比；不同 Layer/不同时段的数字没有可比性。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把命令表再抄一遍，而是把「会敲 dumpsys」变成「会按取证清单固定证据、对齐时间戳、做出归因」。先用 ZPD 找到自己缺哪段脚手架，再用费曼三轮：第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到没见过的现场。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | adb shell 能进设备；dumpsys/logcat 能抓输出；掉帧、黑屏、花屏是不同症状 | 不看本文能说出「为什么状态快照不足以判断掉帧」 | 答不出先补 1.2 节 `--latency` 与 `dumpsys` 的差别 |
| 最近发展区（借力可学会） | `dumpsys SurfaceFlinger` 参数入口（行 6080-6085 等）、`--latency` 三元组算法与掉帧/延迟判据、关键段落与异常判断、FrameTimeline 归因、`gfxinfo framestats` 列读法、Perfetto/atrace 抓取、现场取证清单与常见误判 | 借助 2.1-2.6 节参数与字段表，能对一个现场写出「抓什么 → 怎么算 → 归哪段 → 证据固定」 | 先看 1.3 入口地图与 8.10 取证清单 → 合上文档口述四段对齐方法 → 只卡壳处回看 2.x 与 8.x |
| 超出当前区（暂不要求） | HWC 厂商驱动细节、DPU 内部、Perfetto 自定义数据源与 SQL 分析、新版 SF 内部差异 | 知道它们属驱动/工具/版本边界即可 | 读第 6 章边界说明；需要时看 `sf/10_version_diff`、`sf/09_troubleshooting` |

**先行组织者（读前 30 秒）**：把 SF 调试想成「交警查一起多车追尾」——先看路口状态（dumpsys 的 Display/Layer/Composition/HWC 段），再调四个路口的监控录像逐帧对齐（`gfxinfo framestats` 是 App 路口、`--latency` 是 SF 路口、FrameTimeline/Perfetto 是全局时间轴），把每帧的「App 完成时间、帧就绪时间、期望上屏时间、实际上屏时间」摆在同一时间轴上；谁晚到、晚在哪一段，用 `frameReadyTime` 与 `actualPresentTime` 就能分清是 App 还是 SF/HWC。取证时只比同一 Layer、同一时间段，别拿不同路口的录像混着对。

**本专题 3 个代码锚点（记住这 3 处，排查就有落点）**：
1. dumpsys 参数入口：`SurfaceFlinger.cpp` 行 6080 的 `--latency`、行 6081 的 `--latency-clear`、行 6085 的 `--timestats`；处理方法在行 6160 `dumpStatsLocked`、行 6188 `dumpTimeStats`、行 6192 `dumpFrameTimeline`、行 6417 `dumpAllLocked`。
2. 逐帧时间与 App 时间线：`--latency <Layer>` 三列 `desiredPresentTime`/`actualPresentTime`/`frameReadyTime`（8.7 节样例，单位 ns），`dumpsys gfxinfo <pkg> framestats` 的 `IntendedVsync`、`DrawStart`、`PerformTraversalsStart`、`IssueDrawCommandsStart`、`SwapBuffers`、`FrameCompleted`。
3. FrameTimeline 与抓取：`FrameTimeline/FrameTimeline.h` 行 279/297/355 与 `FrameTimeline.cpp` 行 829/854 的 `addSurfaceFrame`；Perfetto 命令 `adb shell perfetto -o /data/misc/perfetto-traces/trace -t 10s -s gfx view wm sched freq idle binder_driver`；BufferQueue 等待路径见 `BufferQueueProducer.cpp:454`、`BufferQueueConsumer.cpp:78`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借入口地图起步）**：不用 FrameTimeline、Fence、Perfetto 这些词，把「屏幕出问题怎么固定证据、判断谁慢」讲明白。

**我的 30 秒人话版**：
> 手机画面出问题，先别急着下结论，要像查监控一样按顺序取证。第一步看系统状态快照：屏幕有没有亮、那个窗口的图层在不在、可不可见、里面有没有排队的画面、是硬件直接叠的还是用显卡拼的。第二步看逐帧记录：每一帧应用多久准备好、系统期望它什么时候上屏、实际上什么时候上屏；如果应用准备好就晚了，是应用慢；如果应用早就准备好但上屏晚了，是系统或硬件慢；两帧上屏间隔明显超过刷新周期，就是掉帧。第三步抓一段完整时间轴，把应用画图、系统拼图、硬件的耗时对齐看，确认卡在哪一段。取证时一定要固定同一个窗口、同一段时间来比，不同窗口或不同时段的数字没有可比性。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「系统状态快照」里到底看哪几段 | 2.3 节表格：`Display`（分辨率/刷新率/power mode）、`Layer`（名称/Z/可见性/alpha/buffer 数）、`Composition type`（DEVICE/CLIENT/SOLID_COLOR）、`HWC`（validate/present/fence）、`FrameTimeline`；参数入口在 `SurfaceFlinger.cpp` 行 6080-6085（2.1 节） | 先看 Layer 是否存在/可见/buffer 数，再看合成方式与 HWC validate/present，最后看 FrameTimeline |
| 「逐帧记录」三列怎么算掉帧与延迟 | 2.2 节与 8.7 节：三列 `desiredPresentTime`/`actualPresentTime`/`frameReadyTime`（ns）；帧间隔 = 相邻 `actualPresentTime` 差，掉帧 = 间隔 > 1.5 × 周期，延迟 = actual - desired；`frameReadyTime` 晚于 desired 是 App 侧晚，ready 早但 actual 晚是 SF/HWC 侧晚 | 刷新周期 = 1e9 / 刷新率（60Hz ≈ 16.67ms）；只比同一 Layer 的时间序列 |
| 「完整时间轴」抓什么、看什么 | 2.5 节 gfxinfo `framestats` 列（`IntendedVsync`、`DrawStart`、`SwapBuffers`、`FrameCompleted` 等）；2.6 节 Perfetto 命令与 atrace 命令；重点看 `SurfaceFlinger` 的 composite、`BufferQueue` 的 dequeue/queue、`HWC` 的 validate/present | gfxinfo 是 App 侧时间线，Perfetto/atrace 把四段放同一时间轴；`FrameCompleted - IntendedVsync` 是端到端 |

**本轮过关标准**：合上文档，能按「状态快照 → 逐帧时间 → 时间轴归因」讲清调试顺序，并说出 `--latency` 三列的含义与掉帧判定公式。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出本专题最容易误判的地方。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：掉帧时怎么判断是 App 还是 SF？只有 `--latency` 够不够？
   - **答**：用 `--latency <Layer>` 看 `frameReadyTime` 与 `actualPresentTime`：App 晚（ready 晚于 desired）是 App 侧；ready 早但 actual 晚是 SF/HWC 侧；再结合 `dumpsys gfxinfo <pkg> framestats` 看 App 的 `FrameCompleted - IntendedVsync`、`DrawStart - PerformTraversalsStart`、`SwapBuffers - IssueDrawCommandsStart`，以及 Perfetto 的 jank 类型。不够——`--latency` 给逐帧时间，FrameTimeline/Perfetto 才能给出「为什么晚」的归因；别只看平均帧率，要看 P90/P99。
   - **源码证据**：2.2 节算法、8.7 节计算、Q1、8.9 节第 1/2 条。
2. **追问**：`--latency` 输出的三列顺序和含义在不同版本一样吗？能拿两个 Layer 的行直接比吗？
   - **答**：不一定，不同版本列顺序/含义可能不同，先确认基线；而且不同 Layer/不同时段的数字没有可比性，取证要先固定「同一 Layer、同一时间段」（8.7 节注意、文末提示、8.9 节第 5 条）。
   - **源码证据**：2.2 节表头说明、8.7 节样例与注意、文末取证提示。
3. **追问**：黑屏但系统有声音、触摸正常，怎么查？Layer 存在却黑屏可能是什么原因？
   - **答**：用 `dumpsys SurfaceFlinger` 看目标 Layer 是否存在、可见、buffer 数；`dumpsys window` 看窗口 `mHasSurface`；`dumpsys SurfaceFlinger --latency` 看是否有 present。Layer 存在但无 buffer → App；有 buffer 但 present 失败 → HWC。还要看 HWC 段 validate/present 与 fence（8.8 节样例），以及分层排查 App 是否出帧 → BufferQueue 是否有 queued buffer → SF 是否 latch → HWC validate/present 是否成功 → 面板是否亮。
   - **源码证据**：Q2、8.8 节 dumpsys 段落实例、8.10 节取证清单。
4. **追问**：BufferQueue 卡死/`dequeue` 超时，dumpsys 里看什么？和 fence 什么关系？
   - **答**：看 `queued-frames`、`frame-dropped`：queued-frames 持续满、frame-dropped 增长，说明消费者不 release 或槽位耗尽、生产/消费线程阻塞或 fence 不 signal；等待路径见 `BufferQueueProducer.cpp:454` 与 `BufferQueueConsumer.cpp:78`。fence 不 signal 会表现成卡死（8.5 节第 3 条）。
   - **源码证据**：Q4、8.3 节案例三、8.5 节易错点。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「只看平均帧率就能说明流畅」→ 错，要看 P90/P99 与逐帧时间（8.5 节第 1 条、8.9 节第 2 条）。
- **反例 2**：「把 `frameReadyTime` 当上屏时间」→ 错，上屏看 `actualPresentTime`（8.9 节第 1 条）。
- **反例 3**：「ready 晚也是 SF 问题」→ 错，ready 晚是 App 侧（8.5 节第 2 条、2.2 节）。
- **反例 4**：「忽略 fence」→ fence 不 signal 会表现成卡死（8.5 节第 3 条）。
- **反例 5**：「HWC 回退 Client 就是 bug」→ 先看能力/策略（8.5 节第 4 条、Q7）。
- **反例 6**：「把全量 dumpsys 贴进问题单 / 量产机长期开全量 Perfetto」→ 第 6 章明确不做，且全量 Perfetto 标签太多会丢事件/占空间（8.5 节第 5 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会贴 dumpsys 原文，说不出要看哪几段、异常怎么判 → 回看 2.3 节表格与 8.8 节实例。
2. 算不清掉帧与延迟，或分不清 `frameReadyTime` 与 `actualPresentTime` → 回看 2.2 节、8.7 节。
3. 不知道 gfxinfo `framestats` 哪些列对应哪段耗时 → 回看 2.5 节与 8.1 节案例一。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘四段时间轴」讲清 SF 调试方法，并能把「固定同一对象同一时段 → 状态 → 逐帧 → 归因 → 固定证据」迁移到没见过的现场。

**三句话压缩版**：
1. **是什么**：SF 调试的关键是把 App 帧、BufferQueue、SF 合成、HWC present 四段的时间戳对齐；`dumpsys SurfaceFlinger` 给状态，`--latency` 给逐帧时间，Perfetto/FrameTimeline 给归因。
2. **怎么走**：先按 8.10 清单取证——`dumpsys SurfaceFlinger` 看 Layer/Composition/HWC 段 → `--latency <layer>` 算帧间隔、掉帧、延迟并分 App/SF-HWC → `dumpsys gfxinfo <pkg> framestats` 看 App 各阶段耗时 → `adb shell perfetto -o /data/misc/perfetto-traces/trace -t 10s -s gfx view wm sched freq idle binder_driver` 做全局时间轴 → 必要时 `atrace -t 10 -b 8192 gfx view wm sched freq idle binder_driver`、`lshal` 看 composer、tombstone/logcat 看崩溃。
3. **为什么/边界**：状态快照看不出掉帧，逐帧时间才能算；判断靠 `frameReadyTime` 与 `actualPresentTime` 的先后；FrameTimeline 把 jank 归因到 App/SF/Display 阶段；HWC 厂商驱动细节、DPU 内部、新版差异属边界；禁止把全量 dumpsys 贴进问题单、不在量产机长期开全量 Perfetto。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画一条横向时间轴，分四段并排：App（`gfxinfo framestats`：`IntendedVsync` → `DrawStart` → `SwapBuffers` → `FrameCompleted`）、BufferQueue（`dequeue 454` / `queue` / `acquire 78` / `release`）、SF（`--latency`：`desiredPresentTime`、`frameReadyTime`、`actualPresentTime`；`--timestats`）、HWC（validate/present、fence）；左边写取证顺序：`dumpsys SurfaceFlinger` → `--latency` → `gfxinfo framestats` → Perfetto；右上角写公式：周期 = 1e9/刷新率、掉帧 > 1.5×周期、延迟 = actual - desired；右下角写「只比同一 Layer、同一时段」。

**迁移题（换场景仍用同一框架）**：
- 问题：用户反馈「滑动列表间歇卡顿，但平均帧率看起来正常」，用本文框架怎么写一份取证报告？
   - 参考思路：按 8.1 案例一取证——`dumpsys gfxinfo <pkg> framestats > gfx.txt`、`dumpsys SurfaceFlinger --latency <layer> > latency.txt`、Perfetto 抓 `gfx view wm sched freq`；看 P90/P99 而非平均；用 `FrameCompleted - IntendedVsync` 判断 App 是否偶发超时，用 `--latency` 的 ready 早 actual 晚判断 SF/HWC；再看 Perfetto 里是 GPU、HWC present 还是合成回退；最后按「控制变量（同一 Layer、同一时段）」整理时间戳与结论。
   - **参考思路的正确性提示**：帧统计字段名与版本有关（8.7 节注意）；报告里应注明基线与命令完整输出，避免只截一行。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出四段时间轴并标出 6080 / 6081 / 6085 / 6160 / 829 / 454 / 78 七个锚点，各配一个命令或参数。
2. 给定一组 `--latency` 三元组，算出帧间隔、是否掉帧、延迟，并判断 App 晚还是 SF/HWC 晚。
3. 解释「为什么平均帧率正常仍可能卡顿」「为什么不同 Layer 的数字不能混比」「为什么全量 Perfetto 不能长期开」。

**回到原文补课路径**：
- 参数与字段：重读 2.1-2.2、8.7 节。
- 关键段与实例：重读 2.3、8.8 节。
- 归因与案例：重读 2.4-2.6、第 4 章 Q1-Q5、8.1-8.3、8.5/8.9/8.10；故障树见 `sf/09_troubleshooting`，性能方法见 `sf/06_performance`，版本差异见 `sf/10_version_diff`。

---
