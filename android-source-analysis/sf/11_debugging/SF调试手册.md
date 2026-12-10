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
