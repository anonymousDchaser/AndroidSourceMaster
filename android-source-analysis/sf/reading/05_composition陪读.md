# 合成策略与 HWC 交互 · 源码陪读

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[合成策略与 HWC 交互](../05_composition/合成策略与HWC交互.md)
> 前置知识：知道 Layer / BufferQueue 是什么、VSync 会「叫醒」SF、GPU 与显示硬件是两回事；不需要懂 HWC HAL 内部实现。
> 预计时长：60–80 分钟（含 5 个 Stage 的自测与一次 `dumpsys` 验证）。
> 源码基线：AOSP 源码根目录（Android 13 / TP1A；Sf/HWC 路径含 MTK 厂商宏，见卡点清单）。
> 陪读定位：这是「读码路线 + 提问脚本」，专题正文负责讲透原理。下文所有行号均来自本次真实 Grep/Read；厂商定制处单独标注。

---

## 0. 先建立地图：图 ↔ 源码映射

| 原专题的图 | 对应的真实源码锚点 | 看图时要回答的问题 |
|---|---|---|
| 1.4 合成决策 flowchart | `MessageQueue.cpp:39/51`、`SurfaceFlinger.cpp:2630/2662`、`HWComposer.cpp:407`、`HWComposer.cpp:516` | 「提出候选 → 协商 → GPU 兜底 → present」分别落在哪一行？ |
| 2.2 Client 合成 flowchart | `SurfaceFlinger.cpp:2688`（强制 client 开关）、`Output.cpp:1072/1092`、`HWComposer.cpp:395` | GPU 画到的是哪块缓冲，谁把它交给 HWC？ |
| 3.1 每帧合成时序图 | `MessageQueue.cpp:56/60` → `Display.cpp:264/284` → `HWComposer.cpp:454/470/543` → `HWComposer.cpp:547` | present 是独立一步，还是藏在 composite 里？取 fence 在哪一步？ |
| 7.1 模块关系图 | `SurfaceFlinger.cpp:2662`（WMS 排序结果）、`Output.cpp:1299`（合成引擎）、`HWComposer.cpp:395/516` | WMS 与 CompositionEngine 各自管什么，SF 自己只管什么？ |

**先记住三句话**：①SF 不画像素，只「排层 + 决策 + 交给 HWC」；②validate 是**每帧协商**，不是启动问一次；③present 之后还有一步取 release fence，缓冲才算归还。带着这三句话进 Stage 1。

**全景时序图**：
```mermaid
sequenceDiagram
    participant MQ as MessageQueue.cpp 行39 到 65
    participant SF as SurfaceFlinger.cpp 行2630
    participant Disp as Display.cpp 行264
    participant HWC as HWComposer.cpp 行407
    participant Out as Output.cpp 行1045
    participant GPU as GPU RenderEngine
    participant ADB as adb dumpsys
    MQ->>SF: commit 行56 再 composite 行60
    SF->>SF: 行2662 traverseInZOrder 收集 refreshArgs.layers
    SF->>SF: 行2666 收集 layersWithQueuedFrames
    SF->>Disp: chooseCompositionStrategy 行264
    alt 断连或无 HalDisplayId 虚拟屏
        Disp-->>SF: 行264-277 返回 false
    else 有 HAL 显示
        Disp->>HWC: getDeviceCompositionChanges 行279-305
        HWC->>HWC: 行432 canSkipValidate 行450 presentOrValidate 行470 validate
        HWC-->>Disp: 返回 changedTypes 与 displayRequests
        Disp->>Disp: 行311 applyCompositionStrategy 得出 usesClientComposition 与 usesDeviceComposition
    end
    SF->>Out: prepareFrame 行1045 或 prepareFrameAsync 行1072
    alt 需要 Client 合成
        Out->>Out: 行1088 dequeueRenderBuffer 行1299 composeSurfaces
        GPU-->>Out: 产出 client target 与 fence
        Out->>HWC: setClientTarget 行395 与行402
    else 纯 Device 合成
        Out->>HWC: 直接传原始 layer
    end
    SF->>Out: present 行2727 调 Output present 行464
    Out->>HWC: presentAndGetReleaseFences 行516
    HWC->>HWC: 行543 present 行547 getReleaseFences 行550 存 releaseFences
    SF->>SF: 行2733 recordFrameDuration 行2735 onPostComposition
    SF->>SF: releaseBuffer 归还 BufferQueue
    ADB->>SF: dumpsys 查 client composition 与 --list 行6082
```
**看图要点**：每帧先按行 2662 的 Z 序收集层，再经 Display 行 264 与 HWComposer 行 407 每帧协商，需要 GPU 时由 Output 行 1045 形成 client target，最后 Output 行 464 与 HWComposer 行 516 完成 present 与 release fence 闭环。

---

## Stage 1：找到合成入口——谁调用 composite，层从哪来

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\MessageQueue.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
- **行号区间**：`MessageQueue.cpp` 行 39–65；`SurfaceFlinger.cpp` 行 2630–2670
- **先看什么（带着问题）**：
  1. 一帧内多次 VSync 回调，为什么只合成一次？`commit` 返回 false 会发生什么？
  2. `composite` 从哪里收集 Layer？`layers` 与 `layersWithQueuedFrames` 有什么区别？
  3. Z-order 是在 SF 里排的，还是 SF 只消费别人排好的结果？（找 `traverseInZOrder`。）
- **答案要点（读完核对）**：
  1. `MessageQueue.cpp` 行 39–45：`mFramePending.exchange(true)` 保证同一时刻只排队一条帧消息，行 56 `commit` → 行 60 `composite` → 行 61 `sample`；行 57 的 `if (!commit(...)) return` 是「没活不画」的早退分支。
  2. `SurfaceFlinger.cpp` 行 2642 从 `mDisplays` 取各 Display 的合成输出；行 2662–2665 用 `mDrawingState.traverseInZOrder` 按 Z 序收集 `refreshArgs.layers`——**SF 消费的是 WMS 已经排好的层序**；行 2666–2670 单独收集 `mLayersWithQueuedFrames`（本帧有新 buffer 的层），用于优化合成范围。
  3. 行 2688 `refreshArgs.devOptForceClientComposition = mDebugDisableHWC`：调试开关可强制全 Client 合成，行 2690–2693 的 `mDebugFlashDelay` 也会强制走 GPU——这是读「怎么强制某合成方式」的第一手证据。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant VSync as VSync 回调
    participant MQ as MessageQueue.cpp
    participant SF as SurfaceFlinger.cpp
    VSync->>MQ: 帧消息到达
    MQ->>MQ: 行39-45 mFramePending.exchange true 只排一条
    MQ->>SF: commit 行56
    alt commit 返回 false
        MQ->>SF: 行57 if not commit return 早退
    else commit 成功
        MQ->>SF: composite 行60
        SF->>SF: 行2642 从 mDisplays 取各 Display 合成输出
        SF->>SF: 行2662-2665 mDrawingState.traverseInZOrder 收集 refreshArgs.layers
        SF->>SF: 行2666-2670 收集 mLayersWithQueuedFrames
        opt 调试开关
            SF->>SF: 行2688 devOptForceClientComposition 等于 mDebugDisableHWC
            SF->>SF: 行2690-2693 mDebugFlashDelay 强制 GPU
        end
        MQ->>SF: sample 行61
    end
    Note over SF: SF 消费的是 WMS 已经排好的层序
```
**看图要点**：composite 行 2630 内行 2662 的 traverseInZOrder 收集全量层、行 2666 再收集有新 buffer 的层，行 2688 与 2690 到 2693 是调试强制开关。

- **自测问题**：把窗口透明度从 0.5 改成 0.8，会不会新增一个 Layer？（不会；属性经 Transaction 修改现有 Layer，层数是 WMS/SF 创建时决定的。）

---

## Stage 2：协商现场——HWC 说「这层我叠不了」时发生了什么

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\CompositionEngine\src\Display.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`
- **行号区间**：`Display.cpp` 行 264–323；`HWComposer.cpp` 行 407–485
- **先看什么（带着问题）**：
  1. `chooseCompositionStrategy` 为什么先判断 `mIsDisconnected` 与 `HalDisplayId`？（虚拟屏没有 HAL 显示。）
  2. `getDeviceCompositionChanges` 的入参里为什么有 `anyLayersRequireClientComposition()`？（已经确定要走 GPU 的层，不需要再问 HWC 能否叠。）
  3. `validate` 与 `presentOrValidate` 是两条路径吗？分别在什么条件下走？
- **答案要点（读完核对）**：
  1. `Display.cpp` 行 264–277：断连或无 HAL display id 直接返回 false（虚拟屏路径）；行 279–305 调用 `hwc.getDeviceCompositionChanges(...)`，把「是否需要 Client 合成」和 `earliestPresentTime` / `previousPresentFence` / `expectedPresentTime` 一起交给 HWC。
  2. `HWComposer.cpp` 行 432–448 的 `canSkipValidate` lambda：**有 client composition 就必须 validate**（行 433–436）；否则若 HAL 支持 `ExpectedPresentTime`（行 440）可直接跳过。行 450–467 走 `presentOrValidate`（行 454），`state == 1` 表示 present 成功并置 `validateWasSkipped = true`（行 464）；行 470 是常规 `validate` 路径。
  3. `Display.cpp` 行 311–317 `applyCompositionStrategy` 把 HWC 返回的 `changedTypes` / `displayRequests` / `layerRequests` / `clientTargetProperty` 应用到各层；行 321–322 据此得出 `usesClientComposition` / `usesDeviceComposition` 两个标志——**「谁 Client 谁 Device」是协商后的结果，不是 SF 拍脑袋定的**。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant Disp as Display.cpp
    participant HWC as HWComposer.cpp
    SF->>Disp: chooseCompositionStrategy 行264
    alt mIsDisconnected 或无 HalDisplayId
        Disp-->>SF: 行264-277 返回 false 虚拟屏路径
    else 有 HAL 显示
        Disp->>HWC: getDeviceCompositionChanges 行279-305 传 anyLayersRequireClientComposition 与时间戳
        HWC->>HWC: 行432-448 canSkipValidate
        alt 有 client composition
            HWC->>HWC: 行433-436 必须 validate
        else 无 client composition 且 HAL 支持 ExpectedPresentTime 行440
            HWC->>HWC: 行440 可跳过 validate
        end
        alt 走 presentOrValidate
            HWC->>HWC: 行454 presentOrValidate state 等于 1 表示 present 成功 行464 validateWasSkipped
        else 常规路径
            HWC->>HWC: 行470 validate
        end
        HWC-->>Disp: 返回 changedTypes displayRequests layerRequests clientTargetProperty
        Disp->>Disp: 行311-317 applyCompositionStrategy
        Disp->>Disp: 行321-322 得出 usesClientComposition 与 usesDeviceComposition
    end
    Note over Disp: 谁 Client 谁 Device 是协商结果 不是 SF 拍脑袋
```
**看图要点**：Display 行 264 先分流断连或虚拟屏，行 279 交 HWComposer 行 432 的 canSkipValidate 与行 454 的 presentOrValidate 或行 470 的 validate 协商，行 311 到 322 再把结果应用为两个标志。

- **自测问题**：某一层被 HWC 标记改动为 Client 后，谁负责把它画出来？（CompositionEngine 的 GPU 路径，见 Stage 3。）

---

## Stage 3：GPU 兜底——client target 是怎么形成并交给 HWC 的

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\CompositionEngine\src\Output.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`
- **行号区间**：`Output.cpp` 行 1045–1063、1072–1117、1299；`HWComposer.cpp` 行 395–405
- **先看什么（带着问题）**：
  1. `prepareFrame` 与 `prepareFrameAsync` 有什么不同？为什么会「先用上一次的方案画，再等 HWC 返回」？
  2. `setClientTarget` 的四个参数分别在表达什么语义？
  3. client target 是窗口的 buffer 吗？（看 `dequeueRenderBuffer` 的归属。）
- **答案要点（读完核对）**：
  1. `Output.cpp` 行 1045–1063 是同步 `prepareFrame`：协商 → `applyCompositionStrategy` → `finishPrepareFrame`；行 1072–1117 是异步版：行 1079 发起 `chooseCompositionStrategyAsync`，行 1080–1082 **先复用上一帧结果画**，行 1099 比较 `changes == previousChanges`，命中走 `CompositionStrategyPredictionHit`（行 1112），未命中则 `resetCompositionStrategy` 并重新应用（行 1102–1107）。这是「每帧协商但有缓存/预测」的真实落地。
  2. `HWComposer.cpp` 行 395–397 签名：`displayId`、`slot`、`acquireFence`、`target`、`dataspace`；行 402 `hwcDisplay->setClientTarget(slot, target, acquireFence, dataspace)` 直接委托 HAL；行 403 检查返回值。语义是「GPU 合成结果这一层何时可读（fence）用什么格式/buffer  fed 给 HWC」。
  3. 不是。client target 来自 `Output.cpp` 行 1088 `dequeueRenderBuffer` / 行 1299 `composeSurfaces` 的输出，属 SF 自己的合成目标缓冲池，与 App 窗口 buffer 是两个池。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant Out as Output.cpp
    participant Disp as Display
    participant GPU as GPU RenderEngine
    participant HWC as HWComposer.cpp
    participant HAL as HWC HAL
    SF->>Out: prepareFrame 行1045 或 prepareFrameAsync 行1072
    alt 同步 prepareFrame
        Out->>Out: 协商 再 applyCompositionStrategy 再 finishPrepareFrame 行1045-1063
    else 异步 prepareFrameAsync
        Out->>Disp: 行1079 chooseCompositionStrategyAsync
        Out->>Out: 行1080-1082 先复用上一帧结果画
        alt changes 等于 previousChanges 行1099
            Out->>Out: 行1112 CompositionStrategyPredictionHit
        else 未命中
            Out->>Out: 行1102-1107 resetCompositionStrategy 并重新应用
        end
    end
    Out->>Out: 行1088 dequeueRenderBuffer 从合成目标缓冲池取 buffer
    Out->>GPU: 行1299 composeSurfaces GPU 绘制
    GPU-->>Out: 输出 client target 与 acquireFence
    Out->>HWC: setClientTarget displayId slot acquireFence target dataspace 行395
    HWC->>HAL: hwcDisplay setClientTarget slot target acquireFence dataspace 行402
    HWC->>HWC: 行403 检查返回值
    Note over Out: client target 来自 SF 自己的缓冲池 不是 App 窗口 buffer
```
**看图要点**：Output 行 1045 与行 1072 两条准备路径中异步版在行 1099 比较 changes 命中行 1112 预测，行 1088 取的是 SF 自己的渲染缓冲，经行 1299 GPU 绘制后由行 395 交给 HWC。

- **自测问题**：`acquireFence` 表达什么？（GPU 合成结果何时可读；HWC 必须等它 signal 后才能拿这块 buffer 去叠。）

---

## Stage 4：收尾——present 与 release fence 的闭环

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\CompositionEngine\src\Output.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
- **行号区间**：`Output.cpp` 行 464、493、1142–1167、1612；`HWComposer.cpp` 行 516–552；`SurfaceFlinger.cpp` 行 2727–2740
- **先看什么（带着问题）**：
  1. 专题说「present 是单独一步」，本基线里它在哪调用？
  2. `presentAndGetReleaseFences` 里 `validateWasSkipped` 为什么能走快速路径？
  3. 缓冲归还链条的最后一环在哪里？谁拿到 release fence？
- **答案要点（读完核对）**：
  1. `SurfaceFlinger.cpp` 行 2727 `mCompositionEngine->present(refreshArgs)` **就在 `composite` 函数体内**——专题的「三阶段」是概念划分，读码要合并理解；行 2733 `recordFrameDuration`、行 2735 `onPostComposition`、行 2739/2740 `postFrame/postComposition` 是收尾。
  2. `Output.cpp` 行 464 `Output::present` → 行 493 `finishFrame` → 行 1142–1167 `composeSurfaces` → 行 1612 `postFramebuffer`。`HWComposer.cpp` 行 526–532：若 Stage 2 走了 `presentOrValidate` 且已 present 成功，这里只 `executeCommands` 并取回 `presentError`，避免二次 present。
  3. `HWComposer.cpp` 行 543 `hwcDisplay->present` → 行 547 `getReleaseFences` → 行 550 存入 `displayData.releaseFences`；SF 据此 `releaseBuffer` 归还 BufferQueue，App 才能继续 dequeue。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger.cpp
    participant Out as Output.cpp
    participant HWC as HWComposer.cpp
    participant HAL as HWC HAL
    SF->>Out: mCompositionEngine present refreshArgs 行2727
    Out->>Out: Output present 行464
    Out->>Out: finishFrame 行493
    Out->>Out: composeSurfaces 行1142-1167 行1299
    Out->>Out: postFramebuffer 行1612
    Out->>HWC: presentAndGetReleaseFences 行516
    alt validateWasSkipped 且已 present 成功
        HWC->>HWC: 行526-532 executeCommands 取回 presentError 避免二次 present
    else 常规路径
        HWC->>HAL: 行543 hwcDisplay present
    end
    HWC->>HWC: 行547 getReleaseFences 行550 存入 displayData.releaseFences
    HWC-->>Out: 返回 releaseFences
    Out-->>SF: present 完成
    SF->>SF: 行2733 recordFrameDuration 行2735 onPostComposition 行2739-2740 postFrame
    SF->>SF: releaseBuffer 归还 BufferQueue App 可继续 dequeue
    Note over SF: present fence 表何时上屏 release fence 表何时可复用
```
**看图要点**：present 在 composite 内由行 2727 调 Output 行 464 与行 493，HWComposer 行 516 在 validateWasSkipped 命中时走行 526 到 532 快速路径否则行 543 present，行 547 取回的 release fence 才是缓冲归还依据。

- **自测问题**：present fence 与 release fence 的区别？（present fence 表示「这帧何时真正上屏」；release fence 表示「该层缓冲何时可复用」。）

---

## Stage 5：动手验证——把决策链落到本机

- **打开哪个文件**：无需再开源码，用命令对照 Stage 1–4 的结论；回看 `SurfaceFlinger.cpp` 行 6082/6085、行 2630、`HWComposer.cpp` 行 395/516。
- **行号区间**：`SurfaceFlinger.cpp` 行 6074–6096（dumpsys 选项表）
- **先看什么（带着问题）**：
  1. 怎么知道当前哪些层是 client、哪些是 device？
  2. `--list` 输出的层序对应 Stage 1 的哪一行？
  3. 打开视频播放器，视频层通常是哪种合成？为什么？
- **答案要点（读完核对）**：
  1. `adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"` 看合成方式；行 6085 注册了 `--timestats`，行 6092 注册了 `--frametimeline`。
  2. `--list` 对应行 6082 的 `listLayersLocked`，其实现行 6155–6157 用 `mCurrentState.traverseInZOrder`——与 Stage 1 行 2662 的 `mDrawingState.traverseInZOrder` 是同一套 Z 序语义。
  3. 视频层通常 device 直通：解码输出格式硬件可直接叠合，走 GPU 是浪费带宽。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant SF as SurfaceFlinger
    ADB->>SF: dumpsys SurfaceFlinger 并 grep client composition 与 device composition
    SF-->>ADB: 当前各层合成方式 来自 usesClientComposition 与 usesDeviceComposition
    ADB->>SF: dumpsys SurfaceFlinger --list
    SF->>SF: 行6082 注册 行6155-6157 listLayersLocked 按 mCurrentState.traverseInZOrder
    SF-->>ADB: 层列表 与行2662 mDrawingState.traverseInZOrder 同一 Z 序语义
    ADB->>SF: dumpsys SurfaceFlinger --timestats
    SF-->>ADB: 行6085 注册 dumpTimeStats 输出
    ADB->>SF: dumpsys SurfaceFlinger --frametimeline
    SF-->>ADB: 行6092 注册 dumpFrameTimeline 输出
    ADB->>ADB: 打开视频播放器观察视频层通常 device 直通
    Note over ADB: 全 Client 合成说明每帧全屏 GPU 合成且功耗高
```
**看图要点**：--list 走行 6082 与 6155 到 6157 的 Z 序输出，--timestats 与 --frametimeline 分别在行 6085 与行 6092 注册，合成方式通过 grep client composition 与 device composition 直接读出。

- **自测问题**：全 Client 合成说明什么？（每帧都全屏 GPU 合成、功耗高；可能是层数多、特效多或 HWC 能力受限，是优化信号。）

```bash
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"
adb shell dumpsys SurfaceFlinger --list
adb shell dumpsys SurfaceFlinger --timestats
adb shell dumpsys SurfaceFlinger --frametimeline
```

---

## 卡点清单（本基线最容易看漏 / 看错的点）

1. **本基线不存在 AOSP 同名的 `SurfaceFlinger::onMessageRefresh`**：全目录 Grep 只命中 `SurfaceFlinger.cpp` 行 2709/2718 的 `MSyncTester/MSyncSfApi::onMessageRefresh`（`#ifdef MTK_SF_MSYNC`，行 2706–2721）。真正的调度入口是 `MessageQueue.cpp:56/60`。
2. **present 不是独立阶段**：`SurfaceFlinger.cpp:2727` 在 composite 内调用 `mCompositionEngine->present`，别按专题的三阶段去找独立函数。
3. **skip validation 是「已实现 + 仍在演进」两件事**：`HWComposer.cpp:432-471` 已有 `presentOrValidate` 快速路径；`SurfaceFlinger.cpp:2825` 的 `TODO: b/160583065` 说的是「缓存所有 client composition 层时启用 skip validation」，是进一步方向，别把 TODO 当成未实现。
4. **行 4783 的 early/client composition 注释是「 latch unsignaled 」判据**：`SurfaceFlinger.cpp:4783-4785` 说明在 early/client 合成时不会 latch 未 signal 的 buffer，因为会让 RenderEngine 等待导致 jank——这是 05 与 06 的交叉点。
5. **厂商宏改变协商与时间戳**：`Display.cpp:282-306` 的 `MTK_VDS_EXPECTED_PRESENT_TIME` 让虚拟显示用 `expectedPresentTimeForVds`；`SurfaceFlinger.cpp:2702-2704` 同源。读 AOSP 通用逻辑时以 `#else` 分支为准。
6. **`dumpsys SurfaceFlinger --layer <名称>` 在本基线未注册**：`doDump` 的 dumpers 表在 `SurfaceFlinger.cpp:6074-6096` 无 `--layer`，它会落到行 6118 `dumpAllLocked`，而后者只识别 `--color`（行 6418）。过滤图层请用 `--list` 或文本 `grep`。
7. **Client 合成 ≠ 软件合成**：Client 是 GPU（OpenGL/Vulkan），不是 CPU 软渲染；`Output.cpp:1299 composeSurfaces` 是绘制入口。
8. **层数超限的行为在 HWC 返回里**：`HWComposer.cpp:479 getChangedCompositionTypes` 之后 SF 把不支持的层并入 client target，不要以为 SF 自己有「层数是 4-8」的硬编码。

---

## 通关标准

- 能用自己的话讲出主链：**VSync → MessageQueue.handleMessage → commit → composite（Z 序收集 → 协商 → GPU 兜底 → present）→ presentAndGetReleaseFences → releaseBuffer**。
- 能在源码里指出关键分支：`commit` 返回 false 早退（`MessageQueue.cpp:56-58`）、`canSkipValidate`（`HWComposer.cpp:432-448`）、预测命中/未命中（`Output.cpp:1099-1112`）、MTK MSync 钩子（`SurfaceFlinger.cpp:2706-2721`）。
- 能回答全部 5 个 Stage 自测问题，并解释「为什么 2709 不能当 AOSP 主链」。
- 能做一次验证：用 `dumpsys SurfaceFlinger` 找到至少一个 device 层和一个 client 层，并说明它们各自是怎么被决定的。

---

## 回到专题

- 1.1/1.2 是什么/为什么 → Stage 1、Stage 2
- 1.4 合成决策流程图 → 本文第 0 节、Stage 2
- 2.1 HWComposer 封装 → Stage 2、Stage 4
- 2.2 Client 合成 GPU 路径 → Stage 3
- 2.3 Z-order 与 Layer 排序 → Stage 1
- 2.4 validate 两种结果 → Stage 2
- 3.1 每帧合成周期时序图 → Stage 4
- 5 新手阅读指引第 2–3 步 → Stage 4、Stage 5
- 6 边界说明 / 7 模块关系图 → 卡点清单第 1、5、8 条
- 8.3 版本差异 → 卡点清单第 3、5 条

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
