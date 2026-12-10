# validate 与 present 合成流程 · 源码陪读

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`hwc/04_validate_present/validate与present合成流程.md`](../04_validate_present/validate与present合成流程.md)
> **前置知识**：读过 02/03；知道 composition type（DEVICE/CLIENT/SOLID_COLOR/CURSOR/SIDEBAND）；理解 present/release fence 的作用。
> **预计时长**：70-90 分钟。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）；行号实测。联系邮箱：`lzxDchaser@126.com`。

**关键行号速查表**：

| 环节 | 文件 | 行号 |
|---|---|---|
| `Display::validate` | `.../DisplayHardware/HWC2.cpp` | 539 |
| `Display::presentOrValidate` | 同上 | 554 |
| `Display::present` | 同上 | 414 |
| `Display::acceptChanges` | 同上 | 121 |
| `getChangedCompositionTypes` | 同上 | 161 |
| `getReleaseFences` | 同上 | 383 |
| `setClientTarget` | 同上 | 460 |
| `HWComposer::presentAndGetReleaseFences` | `.../DisplayHardware/HWComposer.cpp` | 516 |
| `OutputLayer::writeStateToHWC` | `CompositionEngine/src/OutputLayer.cpp` | 357 |

---

## Stage 1：一帧在 HWC 侧的两阶段

**打开**：`源码根目录/frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp` 行 **539-570**；`HWComposer.cpp` 行 **516-560**。

**先看什么（带着问题）**：`validate` 和 `present` 分别改不改硬件状态？`presentOrValidate` 是做什么的？什么时候可以跳过 validate？

**答案要点（读完核对）**：
1. `validate`（539）只预演：HAL 检查 plane 容量/格式/缩放/secure，返回能否接受以及要改的 composition type；不改硬件。
2. `present`（414）才真正翻转：提交 buffer 地址、显示时序，返回 present fence。
3. `presentOrValidate`（554）是「如果状态没变就跳过 validate 直接 present」的合并入口；SF 在确定无变化时走它省一次跨进程。

**自测问题**：为什么 validate 失败不等于这一帧丢帧？（提示：失败的 layer 可以回退 CLIENT。）

---

## Stage 2：change 列表与 GPU 回退

**打开**：`HWC2.cpp` 行 **161-190**；`CompositionEngine/src/OutputLayer.cpp` 行 **284-410**；`Output.cpp` 行 **142**。

**先看什么（带着问题）**：`getChangedCompositionTypes` 返回的 map 里 key 是什么？HAL 把 DEVICE 改成 CLIENT 的原因有哪些？SF 怎么把 client target 交给 HWC？

**答案要点（读完核对）**：
1. key 是 `HWC2::Layer*`，value 是新的 `Composition`；HAL 只能「建议」不能强制，SF 仍有最终决定权。
2. 常见原因：plane 不够、格式不支持、缩放超限、secure 冲突、blend 不支持。
3. `setClientTarget`（460）把 GPU 合成后的 buffer 设为 HWC 的一个输入；`Output::setCompositionEnabled`（142）控制 client 合成开关。

**自测问题**：如果 HAL 把某层改成 CLIENT，但 SF 没有 GPU 合成能力，会怎样？（提示：SF 会回退更保守的合成策略或报错。）

---

## Stage 3：acceptChanges 的时机

**打开**：`HWC2.cpp` 行 **121-160**；`HWComposer.cpp` 行 **516-560**。

**先看什么（带着问题）**：`acceptChanges` 为什么必须在 present 之前？如果不调用，下一次 validate 会看到什么？

**答案要点（读完核对）**：
1. `acceptChanges`（121）把 validate 阶段 HAL 返回的状态固化为「已接受」；present 读取的是这份状态。
2. 不调用就 present，HAL 认为 SF 还没确认 change 列表，可能返回 `BAD_DISPLAY` 或重复要求 validate。
3. 调用顺序：validate → 处理 change 列表 → acceptChanges → present。

**自测问题**：`acceptChanges` 之后还能改 layer 的 composition type 吗？（提示：要重新 validate。）

---

## Stage 4：present fence 与 release fence

**打开**：`HWC2.cpp` 行 **383-470**、**414-460**；`HWComposer.cpp` 行 **516-560**。

**先看什么（带着问题）**：present fence 和 release fence 分别是谁等谁？`presentAndGetReleaseFences` 为什么把两者一起返回？

**答案要点（读完核对）**：
1. present fence：HAL 完成本次 present 时 signal，SF/SurfaceFlinger 用它判断「这一帧上屏了」。
2. release fence：每个 layer 的 buffer 不再被 HWC 读取时 signal，生产者据此回收 buffer。
3. `presentAndGetReleaseFences`（516）一次拿回两者，避免两次跨进程；SF 在 present 后统一分发。

**自测问题**：如果 release fence 提前 signal，会发生什么？（提示：生产者覆盖正在被 HWC 读取的 buffer，花屏/撕裂。）

---

## Stage 5：一次完整 composite 的读码顺序

**打开**：`Scheduler/MessageQueue.cpp` 行 **51-61**；`SurfaceFlinger.cpp` 的 `composite` 路径；`HWComposer.cpp` 行 **516-560**。

**先看什么（带着问题）**：`MessageQueue::handleMessage` 里 commit 与 composite 的先后？composite 里 validate/present 各在哪一步？

**答案要点（读完核对）**：
1. `handleMessage`（51）先 `compositor.commit`（56）应用事务，再 `compositor.composite`（60）。
2. `composite` 内先让 CompositionEngine 准备输出/层状态，再 `HWComposer::validateDisplay`，处理 change 列表，再 `presentAndGetReleaseFences`。
3. 读码顺序建议：`MessageQueue` → `SurfaceFlinger::composite` → `HWComposer::validateDisplay` → `HWC2::Display::validate` → `present`。

**自测问题**：为什么 commit 必须在 composite 之前？（提示：事务里的 layer 属性/buffer 要先可见。）

---

## 读码练习：把两阶段提交讲清楚

1. 不看文档，按顺序说出 validate → change 列表 → acceptChanges → present。
   - 参考：validate 预演，change 列表回退 CLIENT，acceptChanges 固化，present 翻转。
2. 如果漏掉 acceptChanges，下一次 validate 会看到什么？
   - 参考：HAL 认为状态未确认，可能重复要求 validate 或返回错误。
3. present fence 与 release fence 分别谁等谁？
   - 参考：present 是「上屏完成」，release 是「buffer 可回收」。
4. release fence 提前 signal 会怎样？
   - 参考：生产者覆盖正在被读的 buffer，花屏/撕裂。
5. validate 失败一定丢帧吗？
   - 参考：不一定，回退 CLIENT 后仍可 present。

| 现象 | 先看 | 可能根因 |
|---|---|---|
| 花屏/撕裂 | release fence | fence 提前 signal/未等 |
| 掉帧 | present 时间 | composite 超时、validate 重试 |
| 黑屏 | acceptChanges | 状态未固化、present 被拒 |
| GPU 回退过多 | change 列表 | plane/格式/缩放约束 |

## 读码时间盒与产出物

建议把每个 Stage 控制在 15-20 分钟，读完必须留下「可复述的一句话 + 一个行号」：

| Stage | 时间盒 | 读完产出物 |
|---|---|---|
| 1 两阶段 | 20 分钟 | 一句主链概括 + 1 个关键行号 |
| 2 change 列表 | 20 分钟 | 一张对象关系图 + 1 个分支条件 |
| 3 acceptChanges | 20 分钟 | 一条失败路径 + 1 个排查命令 |
| 4 fence | 20 分钟 | 一个可验证的 dumpsys/log 字段 |
| 5 composite 顺序 | 20 分钟 | 一个可回退的定制点 |

**产出物检查**：

- 能否不看文档，用 30 秒讲清本 Stage 的主链？
- 能否在源码里指出「改这里会影响谁」？
- 能否说出一个「如果这里失败，现象是什么」？

## 卡点清单

- **validate 不改硬件**：它只是「预演 + 返回 change 列表」。
- **change 列表是建议**：SF 可以拒绝并走自己的回退策略。
- **acceptChanges 不是可选优化**：漏掉会导致状态不一致。
- **present/release fence 方向相反**：present 是「上屏完成」，release 是「buffer 可回收」。
- **本基线厂商可能在 validate 前插自定义策略**：以 `dumpsys SurfaceFlinger` 与 HWC 日志为准。

## 通关标准

1. 能按顺序说出 validate → change 列表 → acceptChanges → present 四步。
2. 能解释 HAL 为什么把 DEVICE 改成 CLIENT。
3. 能区分 present fence 与 release fence。
4. 能回答本文 5 个自测问题。

## 回到专题

回看 [`hwc/04_validate_present/validate与present合成流程.md`](../04_validate_present/validate与present合成流程.md) 的 2.1-2.5；下一站读 [05 合成决策陪读](05_composition_decision陪读.md)。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
