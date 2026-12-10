# Layer 与 Display 生命周期 · 源码陪读

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`hwc/03_layer_display/Layer与Display生命周期.md`](../03_layer_display/Layer与Display生命周期.md)
> **前置知识**：读过专题 01/02；知道 SF 的 Layer 对应一个可合成表面；了解 HWC 的 display/layer 都是 HAL 侧句柄。
> **预计时长**：60-80 分钟。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）；行号实测。联系邮箱：`lzxDchaser@126.com`。

**关键行号速查表**：

| 环节 | 文件 | 行号 |
|---|---|---|
| HWC 侧创建 layer | `.../DisplayHardware/HWComposer.cpp` | 248 |
| `HWC2::Display::createLayer` | `.../DisplayHardware/HWC2.cpp` | 127 |
| `HWC2::Display::acceptChanges` | 同上 | 121 |
| 取 change 列表 | 同上 | 161 |
| 取 release fence | 同上 | 383 |
| 设置 client target | 同上 | 460 |
| hotplug 连接 | `HWComposer.cpp` | 902 |
| hotplug 断开 | 同上 | 960 |
| `DisplayDevice` 构造 | `.../DisplayDevice.cpp` | 61 |

---

## Stage 1：Display 是「屏」，Layer 是「层」

**打开**：`源码根目录/frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp` 行 **127-160**；`HWComposer.cpp` 行 **248-260**。

**先看什么（带着问题）**：`createLayer` 的返回值是什么？HAL 侧的 layer handle 存在哪？为什么 SF 不直接持有 HAL handle？

**答案要点（读完核对）**：
1. `HWComposer::createLayer`（248）把 display id 转成 HWC display，再调 `HWC2::Display::createLayer`（127）。
2. `HWC2::Layer` 是 SF 侧的便捷封装，内部保存 HAL 的 `hwc2_layer_t`；上层只认 `HWC2::Layer`。
3. 一个 display 可以有多个 layer；layer 的 z-order、composition type、buffer 都由 SF 通过 `HWC2::Layer` 设置。

**自测问题**：`createLayer` 失败时，SF 的对应 Layer 还会存在吗？（提示：SF Layer 先建，HWC layer 是它的后端。）

---

## Stage 2：热插拔时 Display 的创建/销毁

**打开**：`.../DisplayHardware/HWComposer.cpp` 行 **136-180**、**902-990**；`SurfaceFlinger.cpp` 行 **3382-3383**。

**先看什么（带着问题）**：`onHotplugConnect` 做了哪几件事？`onHotplugDisconnect` 为什么不能立刻释放所有 layer？SF 的 `DisplayDevice` 在哪一步创建？

**答案要点（读完核对）**：
1. 连接：分配 `PhysicalDisplayId`、建 `HWCDisplay`、读 identification/模式；断开：标记 display 无效，等 SF 侧事务清理后再释放。
2. `SurfaceFlinger` 收到 hotplug 后先通知 Scheduler，再走 `processDisplayHotplugEventsLocked` 创建/销毁 `DisplayDevice`。
3. 热插拔期间 layer 可能还在被 present 引用；立刻释放会踩空指针，所以要走「标记 + 延迟清理」。

**自测问题**：热插拔抖动（快速插拔）时，哪一层负责去抖？（提示：`shouldIgnoreHotplugConnect` 与 SF 的事件队列。）

---

## Stage 3：validate 阶段 layer 状态怎么变

**打开**：`.../DisplayHardware/HWC2.cpp` 行 **161-190**、**539-570**；`HWComposer.cpp` 行 **516-560**。

**先看什么（带着问题）**：`getChangedCompositionTypes` 返回什么？被 HAL 拒绝的 layer 会变成什么 composition type？SF 怎么把结果写回？

**答案要点（读完核对）**：
1. `validate`（539）让 HAL 预演；`getChangedCompositionTypes`（161）返回 HAL 要求改的 layer + 新 type。
2. 被拒的 layer 通常变成 `CLIENT`，由 GPU 先合成到 client target；`setClientTarget`（460）把 GPU 目标交给 HWC。
3. `acceptChanges`（121）固化结果；present 之后 `getReleaseFences`（383）回收每个 layer 的 buffer。

**自测问题**：如果 SF 不调用 `acceptChanges` 直接 present，会发生什么？（提示：HAL 状态与 SF 认知不一致。）

---

## Stage 4：DisplayDevice 与 HWCDisplay 的对应

**打开**：`.../DisplayDevice.cpp` 行 **61-120**；`.../DisplayDevice.h` 行 **68-130**；`HWComposer.h` 的 `HWCDisplay` 定义。

**先看什么（带着问题）**：`DisplayDevice` 的 `getId()` 与 HWC 的 display id 是什么关系？`DisplayDevice` 销毁时 HWC display 何时销毁？

**答案要点（读完核对）**：
1. `DisplayDevice` 持有 `HWC2::Display`，通过它访问 HWC；`getId()` 是 SF 的 `PhysicalDisplayId`，与 HWC display id 有映射表。
2. `DisplayDevice` 销毁走 SF 的显示移除流程；HWC display 在 `onHotplugDisconnect` 后由 `HWComposer` 清理。
3. 两者生命周期不完全同步：SF 对象先失效，HAL 句柄后释放，避免 present 中引用已释放对象。

**自测问题**：`dumpsys SurfaceFlinger` 里看到的 display id 是 SF 的还是 HWC 的？（提示：两者都有，注意看字段名。）

---

## Stage 5：layer 的销毁与 buffer 回收

**打开**：`.../DisplayHardware/HWC2.cpp` 行 **383-470**；`HWComposer.cpp` 行 **516-560**；`CompositionEngine/src/OutputLayer.cpp` 行 **284-360**。

**先看什么（带着问题）**：layer 销毁前为什么要等 release fence？`OutputLayer::writeStateToHWC` 在什么时候把 layer 状态写给 HWC？

**答案要点（读完核对）**：
1. present 返回的 release fence 表示 HWC 已不再读该 buffer；提前销毁 layer 会导致 fence 无主。
2. `OutputLayer::updateCompositionState`（284）计算 layer 的可见区域/合成类型；`writeStateToHWC`（357）把状态写进 HWC 命令缓冲。
3. 销毁顺序：SF 事务移除 layer → OutputLayer 不再写状态 → HWC layer 销毁 → buffer 释放。

**自测问题**：如果 release fence 一直不 signal，layer 销毁会卡在哪？（提示：buffer 回收与 present 完成。）

---

## 读码练习：把 Layer/Display 生命周期讲清楚

1. 不看文档，画出 `Layer → OutputLayer → HWC2::Layer → HAL layer`。
   - 参考：SF Layer 经 CompositionEngine 生成 OutputLayer，再写 HWC2::Layer。
2. 热插拔断开后，layer 能立刻销毁吗？
   - 参考：不能，要等 present/release fence，避免 HAL 还在读 buffer。
3. validate 把某层改成 CLIENT，SF 的 Layer 对象会变吗？
   - 参考：不变，只变 composition type 与合成路径。
4. 同一 Layer 投到两块屏，HWC layer 是一个还是两个？
   - 参考：每个 display 一个 HWC layer/OutputLayer。
5. `DisplayDevice` 与 `HWCDisplay` 谁先销毁？
   - 参考：SF 对象先失效，HAL 句柄后释放，避免 present 引用已释放对象。

| 现象 | 先看 | 可能根因 |
|---|---|---|
| 热插拔后黑屏 | DisplayDevice/hotplug | 未建 display、layer 未迁移 |
| 层错位 | OutputLayer 几何 | crop/transform 算错 |
| buffer 泄漏 | release fence | layer 销毁早于 fence signal |
| 多屏串层 | display id 映射 | HWC/SF id 混用 |

## 读码时间盒与产出物

建议把每个 Stage 控制在 15-20 分钟，读完必须留下「可复述的一句话 + 一个行号」：

| Stage | 时间盒 | 读完产出物 |
|---|---|---|
| 1 Display/Layer | 20 分钟 | 一句主链概括 + 1 个关键行号 |
| 2 热插拔 | 20 分钟 | 一张对象关系图 + 1 个分支条件 |
| 3 validate 状态 | 20 分钟 | 一条失败路径 + 1 个排查命令 |
| 4 DisplayDevice | 20 分钟 | 一个可验证的 dumpsys/log 字段 |
| 5 销毁与回收 | 20 分钟 | 一个可回退的定制点 |

**产出物检查**：

- 能否不看文档，用 30 秒讲清本 Stage 的主链？
- 能否在源码里指出「改这里会影响谁」？
- 能否说出一个「如果这里失败，现象是什么」？

## 卡点清单

- **SF Layer 与 HWC Layer 是两层对象**：前者是 `Layer`/`OutputLayer`，后者是 `HWC2::Layer`。
- **热插拔不是「立刻删」**：有标记、延迟清理、Scheduler 通知三步。
- **validate 的 change 列表只影响 composition type**：不改 layer 几何属性。
- **本基线厂商可能重写 hotplug 过滤**：`shouldIgnoreHotplugConnect` 在 MTK 分支可能有额外条件。

## 通关标准

1. 能画出 `Layer → OutputLayer → HWC2::Layer → HAL layer` 的对应。
2. 能讲清热插拔连接/断开的关键步骤。
3. 能解释 validate 后 change 列表如何导致 GPU 回退。
4. 能回答本文 5 个自测问题。

## 回到专题

回看 [`hwc/03_layer_display/Layer与Display生命周期.md`](../03_layer_display/Layer与Display生命周期.md) 的 2.1-2.6；下一站读 [04 validate 与 present 陪读](04_validate_present陪读.md)。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
