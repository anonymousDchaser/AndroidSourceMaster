# 合成决策与 GPU 回退 · 源码陪读

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`hwc/05_composition_decision/合成决策与GPU回退.md`](../05_composition_decision/合成决策与GPU回退.md)
> **前置知识**：读过 03/04；知道 DEVICE/CLIENT 两种合成路径；理解 plane、z-order、blend、缩放这些 HWC 约束。
> **预计时长**：60-80 分钟。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）；行号实测。联系邮箱：`lzxDchaser@126.com`。

**关键行号速查表**：

| 环节 | 文件 | 行号 |
|---|---|---|
| `CompositionEngine` 类 | `CompositionEngine/include/compositionengine/CompositionEngine.h` | 45 |
| `Output` 类 | `.../include/compositionengine/Output.h` | 64 |
| `OutputLayer` 类 | `.../include/compositionengine/OutputLayer.h` | 59 |
| 计算合成状态 | `CompositionEngine/src/OutputLayer.cpp` | 284 |
| 写状态到 HWC | 同上 | 357 |
| 写 dependent geometry | 同上 | 410 |
| 写 independent geometry | 同上 | 462 |
| 写 per-frame state | 同上 | 495 / 545 |
| client 合成开关 | `CompositionEngine/src/Output.cpp` | 142 |
| HAL change 列表 | `DisplayHardware/HWC2.cpp` | 161 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant O as Output
    participant OL as OutputLayer
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant HAL as Composer HAL
    SF->>CE: 为每个 display 建 Output 为每个可见 layer 建 OutputLayer
    CE->>O: 创建 Output 代表一次输出
    CE->>OL: 创建 OutputLayer 代表输出上的层
    SF->>OL: updateCompositionState 行284
    OL->>OL: 算几何 calculateOutputSourceCrop 行109 calculateOutputDisplayFrame 行185 calculateOutputRelativeBufferTransform 行242
    OL->>OL: 判断 HWC 能力 决定 DEVICE 或 CLIENT
    alt 格式不支持或缩放超限或 blend 不支持或 secure 冲突或 plane 不够
        OL->>OL: 强制 CLIENT
    end
    OL->>HWC: writeStateToHWC 行357 分层写 geometry 行410 行462 与 per-frame state 行495 行545
    HWC->>C2D: validate 让 HAL 校验
    C2D->>HAL: 提交校验
    HAL-->>C2D: 返回 change 列表
    C2D-->>HWC: getChangedCompositionTypes 行161
    HWC->>O: 重新评估 change 列表
    alt 需要扩大回退
        O->>O: setCompositionEnabled 行142 开启 client 合成
        O->>OL: 更多层改 CLIENT
        OL->>C2D: setClientTarget 行460 交 GPU 结果
    end
    Note over SF,HAL: 决策在 SF 执行在 HWC HAL 只给建议
    Note over CE,OL: 一个 SF Layer 多屏时有多个 OutputLayer per-output
```
**看图要点**：决策层是 CompositionEngine 与 OutputLayer，执行层是 HWComposer 与 HWC；`updateCompositionState` 决策、`writeStateToHWC` 写缓冲，HAL 的 change 列表只是建议，SF 可扩大回退范围。

---

## Stage 1：先分清「决策层」和「执行层」

**打开**：`源码根目录/frameworks/native/services/surfaceflinger/CompositionEngine/include/compositionengine/CompositionEngine.h` 行 **45-90**；`Output.h` 行 **64-110**；`OutputLayer.h` 行 **59-120**。

**先看什么（带着问题）**：CompositionEngine 决定什么？Output/OutputLayer 各自负责什么？SF 的 Layer 与 OutputLayer 是什么关系？

**答案要点（读完核对）**：
1. CompositionEngine 是「合成决策器」：为每个 display 建 Output，为每个可见 layer 建 OutputLayer，计算 composition type 与几何。
2. Output 代表一次输出（物理屏/虚拟屏），OutputLayer 代表该输出上的一个层；一个 SF Layer 可以出现在多个 Output 上。
3. 决策发生在 SF 侧，HWC 只在 validate 阶段给出「能不能接受」的反馈。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant O as Output
    participant OL as OutputLayer
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    SF->>CE: 合成决策入口 CompositionEngine.h 行45
    CE->>O: 为每个 display 建 Output Output.h 行64
    CE->>OL: 为每个可见 layer 建 OutputLayer OutputLayer.h 行59
    OL->>OL: 计算 composition type 与几何
    SF->>HWC: 执行层 validate 与 present
    HWC->>C2D: validate 阶段反馈能否接受
    alt 同一个 Layer 投到主屏和副屏
        CE->>OL: 每个 Output 各建一个 OutputLayer
    else 单屏
        CE->>OL: 一个 SF Layer 对应一个 OutputLayer
    end
    Note over CE,HWC: 决策发生在 SF 侧 HWC 只在 validate 阶段给反馈
```
**看图要点**：`CompositionEngine` 是决策器，`Output` 代表一次输出、`OutputLayer` 代表输出上的一个层，同一个 Layer 投多屏会有多个 OutputLayer；HWC 只在 validate 给反馈。

**自测问题**：同一个 Layer 投到主屏和副屏时，OutputLayer 是一个还是两个？（提示：每个 Output 一个。）

---

## Stage 2：OutputLayer::updateCompositionState 在算什么

**打开**：`.../CompositionEngine/src/OutputLayer.cpp` 行 **284-410**。

**先看什么（带着问题）**：`updateCompositionState` 的输入有哪些？它如何决定 DEVICE 还是 CLIENT？哪些条件会强制 CLIENT？

**答案要点（读完核对）**：
1. 输入：layer 的 buffer、source/destination crop、transform、alpha、blend、z-order、secure、dataspace。
2. 它先算几何（`calculateOutputSourceCrop` 109、`calculateOutputDisplayFrame` 185、`calculateOutputRelativeBufferTransform` 242），再判断 HWC 能力。
3. 强制 CLIENT 的常见条件：格式不支持、缩放比例超限、blend 不支持、secure 冲突、plane 不够、需要跨层混合。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant OL as OutputLayer
    participant HWC as HWComposer
    SF->>OL: updateCompositionState 行284
    OL->>OL: 读输入 buffer crop transform alpha blend z-order secure dataspace
    OL->>OL: calculateOutputSourceCrop 行109
    OL->>OL: calculateOutputDisplayFrame 行185
    OL->>OL: calculateOutputRelativeBufferTransform 行242
    OL->>HWC: 判断 HWC 能力
    alt 格式不支持或缩放比例超限或 blend 不支持或 secure 冲突或 plane 不够或跨层混合
        OL->>OL: 强制 CLIENT
    else 能力满足
        OL->>OL: 选择 DEVICE
    end
    Note over OL: 缩放比例超限导致 CLIENT 因 HWC plane 的 scaler 能力有限
```
**看图要点**：`updateCompositionState` 先读输入并调用三个几何函数，再按 HWC 能力判定 DEVICE 或 CLIENT，格式、缩放、blend、secure、plane、跨层混合都可能强制 CLIENT。

**自测问题**：为什么「缩放比例超限」会导致 CLIENT？（提示：HWC plane 的 scaler 能力有限。）

---

## Stage 3：writeStateToHWC 把决策写进命令缓冲

**打开**：`OutputLayer.cpp` 行 **357-560**。

**先看什么（带着问题）**：`writeStateToHWC` 为什么分成 dependent/independent geometry 和 per-frame state？哪些属性只在 validate 时写一次？

**答案要点（读完核对）**：
1. dependent geometry（410）依赖输出（如 display frame）；independent geometry（462）只依赖 layer 本身。
2. per-frame state（495/545）包括 buffer、fence、alpha 等每帧变化的属性。
3. 分层的目的是减少重复写：几何不变时只更新 per-frame，降低命令缓冲与跨进程开销。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant OL as OutputLayer
    participant W as CommandWriter
    participant HWC as HWComposer
    OL->>OL: writeStateToHWC 行357
    OL->>OL: 判断 includeGeometry 决定是否重写几何
    alt includeGeometry 为真 几何变化
        OL->>W: 写 dependent geometry 行410 如 display frame
        OL->>W: 写 independent geometry 行462 只依赖 layer 本身
    else 仅每帧属性变化
        Note over OL,W: 几何不变 只更新 per-frame state
    end
    OL->>W: 写 per-frame state 行495 行545 含 buffer fence alpha 等
    W->>HWC: 写入 HWC 命令缓冲
    Note over OL,W: 几何不变时少写 降低命令缓冲与跨进程开销
    Note over OL: 只改 alpha 时 includeGeometry 为假 不重写 geometry
```
**看图要点**：`writeStateToHWC` 把状态分成 dependent geometry、independent geometry 与 per-frame state，几何不变时只写 per-frame，避免重复写。

**自测问题**：如果只改了 layer 的 alpha，会重写 geometry 吗？（提示：看 `includeGeometry` 参数。）

---

## Stage 4：HAL 拒绝后 SF 怎么回退

**打开**：`DisplayHardware/HWC2.cpp` 行 **161-190**；`Output.cpp` 行 **142-180**；`OutputLayer.cpp` 行 **284-360**。

**先看什么（带着问题）**：HAL 的 change 列表回来后，SF 是直接照做还是重新决策？`setCompositionEnabled` 什么时候被调用？

**答案要点（读完核对）**：
1. `getChangedCompositionTypes`（161）拿回 HAL 建议；SF 在 Output 层重新评估，必要时把更多层改成 CLIENT。
2. `Output::setCompositionEnabled`（142）控制是否启用 client 合成；启用后 GPU 先把 CLIENT 层合成到 client target。
3. 回退顺序通常是「先减少 DEVICE 层 → 再开 client target → 最后全 CLIENT」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant OL as OutputLayer
    participant O as Output
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant HAL as Composer HAL
    C2D->>HAL: validate 校验
    HAL-->>C2D: 返回 change 列表
    HWC->>C2D: getChangedCompositionTypes 行161 拿回 HAL 建议
    C2D-->>HWC: 返回建议
    HWC->>O: SF 在 Output 层重新评估
    O->>OL: 必要时把更多层改 CLIENT updateCompositionState 行284
    O->>O: Output setCompositionEnabled 行142 启用 client 合成
    O->>C2D: GPU 把 CLIENT 层合成到 client target
    Note over O: 回退顺序 先减少 DEVICE 层再开 client target 最后全 CLIENT
    Note over SF,HAL: 所有层都回退 CLIENT 时 HWC 只负责把 client target 上屏
```
**看图要点**：HAL 的 change 列表回来后 SF 在 Output 层重新评估，`setCompositionEnabled` 启用 client 合成，回退按「减少 DEVICE 层 → 开 client target → 全 CLIENT」推进。

**自测问题**：如果所有层都回退 CLIENT，HWC 这一帧还做什么？（提示：只负责把 client target 上屏。）

---

## Stage 5：用 dumpsys 验证决策

**打开**：设备上的 `dumpsys SurfaceFlinger`；源码侧 `SurfaceFlinger.cpp` 的 dump 段（HWC 状态输出）。

**先看什么（带着问题）**：dumpsys 里哪些字段能看出某层是 DEVICE 还是 CLIENT？composition type 的统计在哪？

**答案要点（读完核对）**：
1. `dumpsys SurfaceFlinger` 会打印每个 display 的 layer 列表、composition type、plane 分配。
2. 关注 `Composition type`、`HWC layers`、`Client composition` 等字段；不同基线字段名略有差异。
3. 结合 `dumpsys SurfaceFlinger --latency` 看是否因回退导致掉帧。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant DS as dumpsys SurfaceFlinger
    participant LAT as SurfaceFlinger latency
    ADB->>DS: dumpsys SurfaceFlinger
    DS->>DS: 遍历每个 display 的 layer 列表
    DS-->>ADB: 打印 composition type 与 plane 分配
    ADB->>DS: 查看 Composition type 字段
    DS-->>ADB: 返回该层是 DEVICE 还是 CLIENT
    ADB->>DS: 查看 HWC layers 与 Client composition 字段
    DS-->>ADB: 返回 client 合成统计
    ADB->>LAT: dumpsys SurfaceFlinger --latency
    LAT-->>ADB: 返回帧延迟 判断是否因回退掉帧
    Note over ADB,DS: 某层显示 CLIENT 但代码未显式设置 多半是 validate 的 change 列表 getChangedCompositionTypes 行161 改的
    Note over ADB: 不同基线字段名略有差异 字段以设备实际输出为准
```
**看图要点**：dumpsys 看每个 display 的 `Composition type`、`HWC layers`、`Client composition` 字段，再用 `--latency` 判断回退是否导致掉帧。

**自测问题**：如果 dumpsys 显示某层是 CLIENT，但代码里没显式设置，最可能是谁改的？（提示：validate 的 change 列表。）

---

## 读码练习：把「为什么回退」讲清楚

1. 不看文档，说出 CompositionEngine/Output/OutputLayer 的职责。
   - 参考：CE 决策，Output 代表一次输出，OutputLayer 代表输出上的层。
2. 哪些条件会强制 CLIENT？至少说 4 个。
   - 参考：格式不支持、缩放超限、blend 不支持、secure 冲突、plane 不够。
3. 只改 alpha 会重写 geometry 吗？
   - 参考：不会，geometry 分层写入，只更新 per-frame state。
4. HAL change 列表回来后，SF 必须照做吗？
   - 参考：不必，SF 可扩大回退范围或走自己的策略。
5. 全部层都 CLIENT 时，HWC 还做什么？
   - 参考：只把 client target 上屏。

| 现象 | 先看 | 可能根因 |
|---|---|---|
| 某层总走 GPU | `updateCompositionState` | 格式/缩放/blend/secure |
| GPU 负载高 | change 列表 | 回退层过多 |
| 合成结果错 | geometry | crop/transform/z-order |
| 功耗高 | CLIENT 比例 | plane 不足、策略保守 |

## 读码时间盒与产出物

建议把每个 Stage 控制在 15-20 分钟，读完必须留下「可复述的一句话 + 一个行号」：

| Stage | 时间盒 | 读完产出物 |
|---|---|---|
| 1 职责分层 | 20 分钟 | 一句主链概括 + 1 个关键行号 |
| 2 updateCompositionState | 20 分钟 | 一张对象关系图 + 1 个分支条件 |
| 3 writeStateToHWC | 20 分钟 | 一条失败路径 + 1 个排查命令 |
| 4 HAL 回退 | 20 分钟 | 一个可验证的 dumpsys/log 字段 |
| 5 dumpsys 验证 | 20 分钟 | 一个可回退的定制点 |

**产出物检查**：

- 能否不看文档，用 30 秒讲清本 Stage 的主链？
- 能否在源码里指出「改这里会影响谁」？
- 能否说出一个「如果这里失败，现象是什么」？

## 卡点清单

- **决策在 SF，执行在 HWC**：不要到 HWC 源码里找「为什么选 CLIENT」的业务规则。
- **OutputLayer 是 per-output 的**：同一 Layer 多屏时有多个 OutputLayer。
- **geometry 分层写入**：不是每帧全量重写。
- **change 列表只是建议**：SF 可能扩大回退范围。
- **本基线厂商可能加自定义回退策略**：以 dumpsys 与实际行为为准。

## 通关标准

1. 能说出 CompositionEngine/Output/OutputLayer 的职责。
2. 能列出至少 4 个强制 CLIENT 的条件。
3. 能解释 geometry 分层写入的目的。
4. 能回答本文 5 个自测问题。

## 回到专题

回看 [`hwc/05_composition_decision/合成决策与GPU回退.md`](../05_composition_decision/合成决策与GPU回退.md) 的 2.1-2.5；下一站读 [06 虚拟屏陪读](06_virtual_display陪读.md)。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
