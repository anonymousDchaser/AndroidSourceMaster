# 性能与卡顿分析 · 源码陪读

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[性能与卡顿分析](../06_performance/性能与卡顿分析.md)
> 前置知识：知道 VSync 与帧的概念、能看懂 `dumpsys` 输出、了解 App 有主线程/渲染线程；不需要会调 GPU 驱动。
> 预计时长：60–80 分钟（含 5 个 Stage 的自测与一组 gfxinfo / timestats / atrace 对照）。
> 源码基线：AOSP 源码根目录（Android 13 / TP1A；FrameTimeline 为本基线标准实现，厂商统计钩子见卡点清单）。
> 陪读定位：这是「读码路线 + 提问脚本」，专题正文负责讲透原理。下文所有行号均来自本次真实 Grep/Read。

---

## 0. 先建立地图：图 ↔ 源码映射

| 原专题的图 | 对应的真实源码锚点 | 看图时要回答的问题 |
|---|---|---|
| 1.4 卡顿定位总览 flowchart | `Choreographer.java:290` → `FrameTimeline.cpp:890/1014` → `gfxinfo` / `--timestats` / `atrace` | 「超预算」和「分段」分别在源码哪一行落地？ |
| 2.1 帧预算表 | `Choreographer.java:203/290/300` | 60/90/120Hz 的 16.6/11.1/8.3ms 是怎么算出来的？ |
| 2.2 FrameTimeline 分段表 | `FrameTimeline.cpp:835`（SF 唤醒）、`842`（SF present）、`1014`（DisplayFrame present）、`890`（jank 分类） | App 段与 SF 段的起止点在哪里打点？ |
| 3.1 卡顿定位工作流时序图 | `SurfaceFlinger.cpp:6082/6085/6092`（dumpsys 出口）、`FrameTimeline.cpp:42/431`（dump） | gfxinfo 与 --timestats 看到的是不是同一份数据？ |

**先记住三句话**：①卡顿先量化——帧耗时 vs `frameIntervalNanos`；②再分段——App 段 / SF 段 / HWC 呈现段；③最后下钻——每段用对应工具找函数。带着这三句话进 Stage 1。

---

## Stage 1：帧预算的标尺——16.6ms 从哪来

- **打开哪个文件**：`源码根目录\frameworks\base\core\java\android\view\Choreographer.java`
- **行号区间**：行 203、行 286–305、行 999–1002
- **先看什么（带着问题）**：
  1. `mFrameIntervalNanos` 是常量还是算出来的？刷新率从哪拿？
  2. 90Hz / 120Hz 下预算分别是多少？为什么高刷更容易暴露卡顿？
  3. `scheduleVsyncLocked` 是「每帧都订阅」还是「按需订阅」？
- **答案要点（读完核对）**：
  1. 行 203 是字段声明 `private long mFrameIntervalNanos;`，行 290 `mFrameIntervalNanos = (long)(1000000000 / getRefreshRate());`——**一帧预算 = 1 秒 / 刷新率**；行 300–303 `getRefreshRate()` 通过 `Display.getRefreshRate()` 取实际刷新率，不是写死 60。
  2. 演算：60Hz → 1e9/60 ≈ 16.6ms；90Hz → ≈11.1ms；120Hz → ≈8.3ms。预算变短，同样慢的 App 更容易超阈值，这就是「高刷暴露卡顿」的算术原因。
  3. 行 999 `private void scheduleVsyncLocked()`，行 1001 `Trace.traceBegin(..., "Choreographer#scheduleVsyncLocked")`；调用点在行 699/825/833/982——**按需订阅**，静止画面不需要新帧时不会去排 VSync。这正是省电的基础。
- **自测问题**：60Hz 下一帧耗时 20ms 算掉帧吗？（超过 16.6ms 即计为 janky；但可能只是延迟一帧显示，真正「丢帧」要看 FrameTimeline 与缓冲是否有可用槽。）

---

## Stage 2：分段计时的数据源——FrameTimeline 怎么记录一帧

- **打开哪个文件**：`源码根目录\frameworks\native\services\surfaceflinger\FrameTimeline\FrameTimeline.cpp`
- **行号区间**：行 767–778、835–852、890–924、1014–1023、1387–1423；辅助看行 42、431
- **先看什么（带着问题）**：
  1. SF 段的起点和终点分别用什么方法打点？
  2. `classifyJank` 用什么判定 jank——只看超时，还是看「离预期多远」？
  3. GPU fence 在分段里扮演什么角色？
- **答案要点（读完核对）**：
  1. 行 767 `FrameTimeline` 构造函数、行 778 `onBootFinished`、行 785 `registerDataSource`（perfetto 数据源）；行 835 `setSfWakeUp(token, wakeUpTime, refreshRate)` 记 SF 段起点，行 842 `setSfPresent(sfPresentTime, ...)` 记 SF 段终点——**「SF 段」就是这两行之间的耗时**。
  2. 行 890–924 `DisplayFrame::classifyJank`：行 903–904 算 `presentDelta = 实际 present - 预测 present`；行 908–912 算 `combinedEndTime = max(SF endTime, GPU fence signalTime)`，再得 `deadlineDelta = combinedEndTime - 预测 endTime`；行 916–918 算 `deltaToVsync = |presentDelta| % vsyncPeriod`；行 920–924 与 `presentThreshold` 比较得出 `LatePresent / EarlyPresent / OnTimePresent`。**所以 jank 分类是「相对预测与 vsync 周期」的判定，不是简单的「超 16.6ms」。**
  3. 行 886–888 `setGpuFence` 把 GPU fence 挂到 DisplayFrame；行 1014–1023 `DisplayFrame::onPresent` 把结果分发给各 SurfaceFrame（行 1021 `surfaceFrame->onPresent(...)`）。呈现段的耗时通过 fence signal time 体现。
- **自测问题**：如果 SF 的 CPU 段很快但 GPU fence 很晚 signal，`classifyJank` 会认为这帧快吗？（不会；行 908–912 用 `combinedEndTime = max(sfEnd, gpuFence)`，GPU 等待被计入。）

---

## Stage 3：SF 侧的计时出口——present 之后还记了什么

- **打开哪个文件**：`源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
- **行号区间**：行 2727–2740、行 6074–6096（dumpsys 选项表）
- **先看什么（带着问题）**：
  1. `recordFrameDuration` 在什么位置调用？它量的是哪一段时间？
  2. `--timestats` 和 `--frametimeline` 在本基线是否都注册了？
  3. `onPostComposition` 返回 true 会怎样？这跟卡顿有什么关系？
- **答案要点（读完核对）**：
  1. 行 2727 `mCompositionEngine->present(refreshArgs)` 之后，行 2733 `mTimeStats->recordFrameDuration(frameTime, systemTime())`——量的是从 `frameTime`（`MessageQueue.cpp:54` 的 `systemTime()`）到 present 之后的耗时，即**SF 处理这一帧的墙钟时间**，不是 GPU 呈现时间。
  2. 行 6085 `{"--timestats"s, protoDumper(&SurfaceFlinger::dumpTimeStats)}`，行 6092 `{"--frametimeline"s, argsDumper(&SurfaceFlinger::dumpFrameTimeline)}`——**两个出口都存在**；另有行 6080 `--latency`（`dumpStatsLocked`）。
  3. 行 2735–2737：`if (mScheduler->onPostComposition(presentTime)) scheduleComposite(FrameHint::kNone)`——调度器认为还需要下一帧时会立刻再排一帧，这是「动画持续帧」的驱动点；卡顿分析里要区分「持续合成」与「掉帧后补帧」。
- **自测问题**：`--timestats` 的 SF 段超时，应该先查 App 还是先查合成？（先查合成：层数、合成方式；App 段要看 gfxinfo / FrameTimeline 的 App 侧。）

---

## Stage 4：合成侧的两个抓手——层数与合成方式

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\CompositionEngine\src\Display.cpp`
  - `源码根目录\frameworks\native\libs\gui\BufferQueueCore.cpp`
- **行号区间**：`SurfaceFlinger.cpp` 行 2642/2662–2670、2688、2820–2826、4783；`Display.cpp` 行 321–322；`BufferQueueCore.cpp` 行 120
- **先看什么（带着问题）**：
  1. 哪些代码直接决定「这一帧要合成多少层」？
  2. 强制 Client 合成的调试开关在哪？它和「层数超 HWC 上限」是不是一回事？
  3. 缓冲槽数为什么是性能抓手而不是随便改的参数？
- **答案要点（读完核对）**：
  1. `SurfaceFlinger.cpp` 行 2662–2665 按 Z 序收集 `refreshArgs.layers`，行 2666–2670 收集 `layersWithQueuedFrames`——**层数直接由这两处决定输入规模**；层数多 → `chooseCompositionStrategy` 与绘制的开销都上升。
  2. 行 2688 `devOptForceClientComposition = mDebugDisableHWC` 是**调试强制**；而 `Display.cpp` 行 321–322 的 `usesClientComposition` / `usesDeviceComposition` 是**协商结果**（HWC 说某些层叠不了才走 GPU）。两者都导致 Client 合成，但成因不同：前者人为，后者能力受限。
  3. `BufferQueueCore.cpp` 行 120 `mMaxBufferCount(BufferQueueDefs::NUM_BUFFER_SLOTS)` 定义默认最大槽数；改槽数会影响三缓冲的延迟/平滑平衡，属于「有测量才动」的参数，不是优化首选。
  4. `SurfaceFlinger.cpp` 行 2820–2826：`clientCompositionRecord` 记录 `hadClientComposition / reused / changed`，行 2825 是 skip validation 的 TODO——**「是否重用了 client composition」本身就是性能统计维度**。
- **自测问题**：全 Client 合成一定是 SF 的 bug 吗？（不一定：可能是层数多/特效多的业务侧原因，也可能是 HWC 能力不足的驱动侧原因；先用 `--timestats` 分段再定责。）

---

## Stage 5：按需合成与帧率覆盖——省电与高刷的开关

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\FrameRateOverrideMappings.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
  - `源码根目录\frameworks\base\core\java\android\view\Choreographer.java`
- **行号区间**：`FrameRateOverrideMappings.cpp` 行 22–23、54、86、110、124、134；`SurfaceFlinger.cpp` 行 2248、4114、4058–4064；`Choreographer.java` 行 999
- **先看什么（带着问题）**：
  1. 「按 UID 覆盖帧率」的接口在哪？谁调用它？
  2. 静止画面省电的两条路径分别是什么？
  3. 帧率覆盖是「改物理屏刷新率」吗？
- **答案要点（读完核对）**：
  1. `FrameRateOverrideMappings.cpp` 行 22 `getFrameRateOverrideForUid`、行 54 `getAllFrameRateOverrides`、行 86 `dump`、行 110 `updateFrameRateOverridesByContent`、行 124 `setGameModeRefreshRateForUid`、行 134 `setPreferredRefreshRateForUid`；`SurfaceFlinger.cpp` 行 4058–4064 `triggerOnFrameRateOverridesChanged` 调 `mScheduler->onFrameRateOverridesChanged(...)` 通知 App 连接。
  2. 两条路径：SF 侧 `SurfaceFlinger.cpp:2248 setVsyncEnabled(bool)`（行 4114 有 `setVsyncEnabled(false)` 调用）；App 侧 `Choreographer.java:999 scheduleVsyncLocked()` 按需订阅。静止时两边都不再请求新帧。
  3. 不是。帧率覆盖是**按窗口/UID 指定目标 fps**，让该窗口以较低帧率运行以省电；物理屏刷新率最终由面板/驱动决定（见 07 定制的「切频闪烁」问题）。
- **自测问题**：90Hz 设备播放 30fps 视频，用帧率覆盖有什么好处？（让视频窗口按 30fps 更新而不是跟着 90Hz 重复合成，减少 SF 与 GPU 工作量、省电。）

```bash
adb shell dumpsys gfxinfo <包名>
adb shell dumpsys SurfaceFlinger --timestats
adb shell dumpsys SurfaceFlinger --frametimeline
adb shell dumpsys SurfaceFlinger | grep -i "frame rate override"
adb shell atrace gfx view sched freq idle --time=5
```

---

## 卡点清单（本基线最容易看漏 / 看错的点）

1. **`janky frames` ≠ 真丢帧**：FrameTimeline 行 890–924 的 jank 分类基于「相对预测与 vsync 周期」的 `presentDelta` / `deadlineDelta`，超预算只说明不平滑，真正丢帧是缓冲无可用槽导致跳帧。
2. **`gfxinfo` 与 `--timestats` 不是同一视角**：前者 App 侧，后者系统侧分段；本基线两个 dump 出口分别是 `SurfaceFlinger.cpp:6085`（timestats）和 `6092`（frametimeline），别只用一个就下结论。
3. **`--timestats` 由 `recordFrameDuration`（行 2733）供数**：它量的是 SF 墙钟时间，不含 GPU fence 之后的呈现等待；呈现段要看 FrameTimeline 的 `setGpuFence`（行 886）与 `onPresent`（行 1014）。
4. **厂商统计钩子**：`SurfaceFlinger.cpp:2820-2826` 上报 client composition 状态；行 2815–2834 被 `MTK_DYNAMIC_DURATION` / `MTK_CUTTLESTONE` 包裹，`modulateVsync` 在厂商分支多接一个 `mDrawingDecoupleMode` 参数——读通用逻辑以 `#else`（行 2832）为准。
5. **帧预算不是所有场景都等于 1/刷新率**：`Choreographer.java:290` 用 `getRefreshRate()`（行 300），多屏/可变刷新率下取的是当前 Display 的刷新率；不要拿 16.6ms 套所有屏幕。
6. **行 4783 的 early/client composition 注释是 latch unsignaled 的判据**：`SurfaceFlinger.cpp:4783-4785` 说明这种场景不 latch 未 signal 的 buffer（避免 RenderEngine 等待造成 jank）——这是「为什么有时帧会晚」的源码级解释，见 05 陪读。
7. **`atrace` 是观测工具，不是行为开关**：`adb shell atrace gfx view sched freq idle` 只能看「谁在等谁」，不能改调度；GPU 调频、线程优先级属驱动/内核边界。
8. **线上监控的默认实现是 JankStats/FrameMetrics**：专题 Q10 提到应用侧手段，系统侧 `FrameTimeline.cpp:785 registerDataSource` 是 perfetto 数据源，两者互补；不要假设设备上一定有厂商上报通道。

---

## 通关标准

- 能用自己的话讲出主链：**帧预算（Choreographer:290）→ 分段（FrameTimeline:setSfWakeUp/setSfPresent/classifyJank）→ 定责（gfxinfo / --timestats / atrace）→ 下钻（层数 / 合成方式 / fence）**。
- 能在源码里指出关键分支：jank 分类算法（`FrameTimeline.cpp:890-924`）、GPU fence 合入（`FrameTimeline.cpp:908-912`）、强制 Client 开关（`SurfaceFlinger.cpp:2688`）、帧率覆盖（`FrameRateOverrideMappings.cpp:22/134`）。
- 能回答全部 5 个 Stage 自测问题，并说明「为什么 janky 不等于丢帧」。
- 能做一次验证：对一个包跑 `gfxinfo` 看 janky 数，再跑 `--timestats` 看分段，最后用 `atrace` 找等待点。

---

## 回到专题

- 1.1/1.2 是什么/为什么 → Stage 1、Stage 2
- 1.4 卡顿定位总览图 → 本文第 0 节
- 2.1 帧预算 → Stage 1
- 2.2 FrameTimeline 分段 → Stage 2
- 2.3 合成开销两个抓手 → Stage 4
- 3.1 卡顿定位工作流 → Stage 3、Stage 5
- 4 Q1/Q2/Q3/Q7/Q8 → Stage 1、2、5
- 5 新手阅读指引 → Stage 1、Stage 3、Stage 5
- 6 边界说明 / 7 模块关系图 → 卡点清单第 3、7、8 条
- 8.3 版本差异 → 卡点清单第 4、8 条

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
