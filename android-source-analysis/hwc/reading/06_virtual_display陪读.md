# FramebufferSurface 与 VirtualDisplay · 源码陪读

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`hwc/06_virtual_display/FramebufferSurface与VirtualDisplay.md`](../06_virtual_display/FramebufferSurface与VirtualDisplay.md)
> **前置知识**：读过 01/03/04；知道 BufferQueue 的生产/消费模型；了解录屏/投屏/虚拟屏的基本概念。
> **预计时长**：60-80 分钟。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）；行号实测。联系邮箱：`lzxDchaser@126.com`。

**关键行号速查表**：

| 环节 | 文件 | 行号 |
|---|---|---|
| `FramebufferSurface` 类 | `.../DisplayHardware/FramebufferSurface.h` | 48 |
| `FramebufferSurface` 构造 | `.../DisplayHardware/FramebufferSurface.cpp` | 53 |
| `beginFrame` | 同上 | 110 |
| `prepareFrame` | 同上 | 114 |
| `advanceFrame` | 同上 | 118 |
| `onFrameCommitted` | 同上 | 202 |
| `VirtualDisplaySurface` 类 | `.../DisplayHardware/VirtualDisplaySurface.h` | 81 |
| `beginFrame` | `VirtualDisplaySurface.cpp` | 160 |
| `prepareFrame` | 同上 | 174 |
| `advanceFrame` | 同上 | 222 |
| `queueBuffer` | 同上 | 559 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant FB as FramebufferSurface
    participant VD as VirtualDisplaySurface
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant CON as Consumer
    SF->>CE: 创建 display 合成输出
    CE->>FB: 主屏使用 FramebufferSurface 作为 client target FramebufferSurface.h 行48
    CE->>VD: 虚拟屏使用 VirtualDisplaySurface VirtualDisplaySurface.h 行81
    Note over FB,VD: 都实现 beginFrame prepareFrame advanceFrame onFrameCommitted 统一契约
    HWC->>C2D: validate 反馈哪些层走 GPU
    alt 主屏存在 CLIENT 层
        SF->>FB: beginFrame 行110
        FB->>FB: prepareFrame 行114 判断是否需要 client target
        FB->>FB: advanceFrame 行118 把 buffer 交给 HWC client target
        FB->>HWC: 提交 client target
    end
    alt 虚拟屏启用 HAL 虚拟显示
        SF->>VD: beginFrame 行160 prepareFrame 行174 决定走 HWC 或 GPU
        VD->>VD: advanceFrame 行222 提交
        VD->>C2D: 经 HWC 路径出图
    else 虚拟屏走 GPU 路径
        SF->>VD: GPU 合成后 queueBuffer 行559
        VD->>CON: 送给录屏编码器或远端 consumer
    end
    HWC->>C2D: present
    SF->>FB: onFrameCommitted 行202 回收与通知
    Note over SF,HWC: getMaxVirtualDisplayCount 决定能开几个 HAL 虚拟屏
    SF->>VD: destroyVirtualDisplay 先停合成再释放 surface 最后回收 buffer
```
**看图要点**：FramebufferSurface 是主屏 client target，VirtualDisplaySurface 是虚拟屏输出且可能同时有 HWC 与 GPU 两条生产路径；两者共享 beginFrame/prepareFrame/advanceFrame/onFrameCommitted 契约。

---

## Stage 1：DisplaySurface 是「输出到哪」的抽象

**打开**：`.../DisplayHardware/FramebufferSurface.h` 行 **48-100**；`.../DisplayHardware/VirtualDisplaySurface.h` 行 **81-140**。

**先看什么（带着问题）**：FramebufferSurface 与 VirtualDisplaySurface 分别对应什么显示？它们都实现哪些方法？

**答案要点（读完核对）**：
1. FramebufferSurface 对应「主屏/物理屏的 client target」：SF 把 GPU 合成结果写到它的 BufferQueue，再交给 HWC。
2. VirtualDisplaySurface 对应虚拟屏：SF 的合成结果要送到远端/录屏 consumer，可能同时有 HWC 与 GPU 两条生产路径。
3. 两者都实现 `beginFrame/prepareFrame/advanceFrame/onFrameCommitted`，这是 CompositionEngine 对 DisplaySurface 的统一契约。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant FB as FramebufferSurface
    participant VD as VirtualDisplaySurface
    SF->>CE: 准备输出目标
    CE->>FB: 选择 FramebufferSurface 对应主屏 client target 行48
    CE->>VD: 选择 VirtualDisplaySurface 对应虚拟屏 行81
    Note over FB: SF 把 GPU 合成结果写到其 BufferQueue 再交给 HWC
    Note over VD: 合成结果送远端或录屏 可能同时有 HWC 与 GPU 两条生产路径
    CE->>FB: beginFrame prepareFrame advanceFrame onFrameCommitted
    FB-->>CE: 按统一契约输出
    CE->>VD: beginFrame prepareFrame advanceFrame onFrameCommitted
    VD-->>CE: 按统一契约输出
    Note over FB,VD: 两者都实现 CompositionEngine 对 DisplaySurface 的统一契约
```
**看图要点**：`FramebufferSurface` 负责主屏 client target，`VirtualDisplaySurface` 负责虚拟屏输出，二者都实现 `beginFrame/prepareFrame/advanceFrame/onFrameCommitted` 统一契约。

**自测问题**：为什么主屏也需要「client target」？（提示：HWC 不能合成的层要先 GPU 合成。）

---

## Stage 2：FramebufferSurface 的生命周期

**打开**：`FramebufferSurface.cpp` 行 **53-130**、**202-240**。

**先看什么（带着问题）**：构造时 BufferQueue 怎么建？`beginFrame` 与 `advanceFrame` 谁触发 dequeue/queue？`onFrameCommitted` 做什么？

**答案要点（读完核对）**：
1. 构造（53）建 BufferQueue、设置默认尺寸/格式，作为 `ConsumerBase` 的消费者。
2. `beginFrame`（110）准备一帧；`prepareFrame`（114）根据 composition type 决定是否需要 client target；`advanceFrame`（118）把 buffer 交给 HWC 的 client target。
3. `onFrameCommitted`（202）在 present 后回收/通知，保证 buffer 循环。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant FB as FramebufferSurface
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    SF->>FB: 构造 FramebufferSurface 行53 建 BufferQueue 设默认尺寸与格式
    FB->>FB: 作为 ConsumerBase 的消费者
    SF->>FB: beginFrame 行110 准备一帧
    FB->>FB: prepareFrame 行114 根据 composition type 决定是否需要 client target
    alt 需要 client target
        FB->>FB: queue buffer 到自身 BufferQueue
        FB->>C2D: advanceFrame 行118 把 buffer 交给 HWC client target
    else 不需要 client target
        Note over FB: 本帧不 queue client target 分支按 composition type 走
    end
    HWC->>C2D: present
    C2D-->>HWC: present 完成
    HWC->>FB: onFrameCommitted 行202 回收与通知
    Note over FB: onFrameCommitted 保证 buffer 循环
```
**看图要点**：构造时建 BufferQueue 并作为 ConsumerBase 消费者；`beginFrame` 准备、`prepareFrame` 判是否要 client target、`advanceFrame` 交给 HWC，`onFrameCommitted` 回收保证 buffer 循环。

**自测问题**：如果 `prepareFrame` 返回「不需要 client target」，这一帧的 `advanceFrame` 还会 queue 吗？（提示：看 composition type 分支。）

---

## Stage 3：VirtualDisplaySurface 的三条生产路径

**打开**：`VirtualDisplaySurface.cpp` 行 **160-260**、**559-620**。

**先看什么（带着问题）**：虚拟屏的 buffer 可能来自 HWC 还是 GPU？`queueBuffer` 为什么可能写多个 consumer？录屏/投屏走哪条？

**答案要点（读完核对）**：
1. 虚拟屏可能由 HWC 直接合成（HAL virtual display），也可能由 GPU 合成；VirtualDisplaySurface 要在两条路径间协调。
2. `beginFrame`（160）/`prepareFrame`（174）决定本帧走 HWC 还是 GPU；`advanceFrame`（222）提交。
3. `queueBuffer`（559）把结果送给虚拟屏的 consumer（录屏编码器/远端），可能同时处理 HWC 与 GPU 的 buffer。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant VD as VirtualDisplaySurface
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant GPU as GPU合成器
    participant CON as Consumer
    SF->>VD: beginFrame 行160
    VD->>VD: prepareFrame 行174 决定本帧走 HWC 还是 GPU
    alt HAL 虚拟屏且 HWC 可直接合成
        VD->>C2D: advanceFrame 行222 提交
        C2D->>HWC: HAL 直接合成出图
        HWC-->>VD: 返回 HWC 路径 buffer
    else GPU 合成路径
        SF->>GPU: GPU 合成帧
        GPU-->>VD: 返回 GPU 路径 buffer
    end
    VD->>VD: queueBuffer 行559
    alt 同时存在 HWC 与 GPU 两路 buffer
        VD->>CON: 写多个 consumer
    else 单路结果
        VD->>CON: 送给虚拟屏 consumer 录屏编码器或远端
    end
    Note over SF,VD: 由 display 能力与 composition type 决定走哪条路径
```
**看图要点**：`beginFrame` 与 `prepareFrame` 决定本帧走 HWC 还是 GPU，`advanceFrame` 提交，`queueBuffer` 把结果送给虚拟屏 consumer，可能同时处理两路 buffer。

**自测问题**：虚拟屏同时有 HWC 和 GPU 两条路径时，谁决定走哪条？（提示：display 能力 + composition type。）

---

## Stage 4：虚拟屏的创建与销毁

**打开**：`SurfaceFlinger.cpp` 的 `createVirtualDisplay`/`destroyVirtualDisplay`；`CompositionEngine` 的 display 创建；`HWComposer.cpp` 的 virtual display 计数。

**先看什么（带着问题）**：虚拟屏的 id 怎么分配？HWC 的 `getMaxVirtualDisplayCount` 限制什么？销毁时 buffer 怎么回收？

**答案要点（读完核对）**：
1. SF 为虚拟屏分配 `VirtualDisplayId`，可用 HAL 或 GPU 生成器；HWC 的 `getMaxVirtualDisplayCount` 决定能开几个 HAL 虚拟屏。
2. 创建时建 DisplayDevice/Output/VirtualDisplaySurface；销毁时先停合成、再释放 surface、最后回收 buffer。
3. 录屏/投屏的 consumer 断开时，VirtualDisplaySurface 要能安全退出，避免 queue 到已释放的 consumer。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant VD as VirtualDisplaySurface
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant CON as Consumer
    SF->>SF: createVirtualDisplay 分配 VirtualDisplayId
    alt HAL 虚拟屏仍有配额 满足 getMaxVirtualDisplayCount
        SF->>HWC: 向 HAL 生成器取 id
        HWC->>C2D: 创建 HAL 虚拟屏
    else HAL 虚拟屏数量用尽
        SF->>SF: 落到 GPU 生成器 两条生成器独立
    end
    SF->>CE: 创建 display 对应 CompositionEngine 对象
    CE->>SF: 建 DisplayDevice 与 Output
    CE->>VD: 创建 VirtualDisplaySurface
    SF->>SF: 启动合成
    Note over SF,CON: consumer 断开时 VirtualDisplaySurface 要安全退出 避免 queue 到已释放 consumer
    SF->>SF: destroyVirtualDisplay
    SF->>VD: 先停合成
    SF->>VD: 释放 surface
    VD->>CON: 最后回收 buffer
```
**看图要点**：SF 分配 `VirtualDisplayId`，HAL 配额看 `getMaxVirtualDisplayCount`，用尽后仍可走独立 GPU 生成器；销毁顺序是停合成 → 释放 surface → 回收 buffer。

**自测问题**：HAL 虚拟屏数量用尽后还能开 GPU 虚拟屏吗？（提示：两条生成器独立。）

---

## Stage 5：用 dumpsys 看虚拟屏

**打开**：设备上的 `dumpsys SurfaceFlinger`、`dumpsys display`；源码侧 `SurfaceFlinger::dump` 的 virtual display 段。

**先看什么（带着问题）**：dumpsys 里虚拟屏的 id、尺寸、composition 路径怎么显示？怎么判断它走 HWC 还是 GPU？

**答案要点（读完核对）**：
1. `dumpsys SurfaceFlinger` 会列出 virtual display 及其 layer；关注 `VirtualDisplay`、`composition type`、`HWC` 字段。
2. `dumpsys display` 看 DisplayManager 侧的虚拟屏信息（类型/owner/状态）。
3. 结合 HWC 日志与 `dumpsys SurfaceFlinger --latency` 判断是否走 GPU 回退。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant DSF as dumpsys SurfaceFlinger
    participant DD as dumpsys display
    participant LOG as HWC 日志
    ADB->>DSF: dumpsys SurfaceFlinger
    DSF-->>ADB: 列出 virtual display 及其 layer
    ADB->>DSF: 查看 VirtualDisplay composition type HWC 字段
    DSF-->>ADB: 返回虚拟屏 id 尺寸与 composition 路径
    ADB->>DD: dumpsys display
    DD-->>ADB: 返回 DisplayManager 侧虚拟屏类型 owner 状态
    alt 怀疑走 GPU 回退
        ADB->>LOG: 查 HWC 日志
        ADB->>DSF: dumpsys SurfaceFlinger --latency
        LOG-->>ADB: 返回 HWC 侧虚拟屏输出记录
        DSF-->>ADB: 返回帧延迟数据
    end
    Note over ADB: 掉帧先看 composition type 是否回退 虚拟屏输出由 VirtualDisplaySurface.h 行81 承载
```
**看图要点**：dumpsys SurfaceFlinger 看虚拟屏 id、尺寸与 composition 路径，dumpsys display 看 DisplayManager 侧信息，再用 HWC 日志与 `--latency` 判断是否 GPU 回退。

**自测问题**：虚拟屏掉帧时，先看 SF 还是 HWC？（提示：先看 composition type 是否回退。）

---

## 读码练习：把虚拟屏两条路径讲清楚

1. FramebufferSurface 与 VirtualDisplaySurface 分别对应什么？
   - 参考：主屏 client target 与虚拟屏输出。
2. 主屏为什么也需要 client target？
   - 参考：HWC 不能合成的层要先 GPU 合成。
3. 虚拟屏走 HWC 还是 GPU 由谁决定？
   - 参考：display 能力 + composition type + `enableHalVirtualDisplays`。
4. HAL 虚拟屏数量用尽后还能开 GPU 虚拟屏吗？
   - 参考：可以，两套生成器独立。
5. 虚拟屏销毁顺序是什么？
   - 参考：停合成 → 释放 surface → 回收 buffer。

| 现象 | 先看 | 可能根因 |
|---|---|---|
| 录屏黑屏 | VirtualDisplaySurface | 未 queue/consumer 断开 |
| 虚拟屏卡顿 | composition type | 走 GPU 回退 |
| 开屏失败 | getMaxVirtualDisplayCount | HAL 数量用尽 |
| 退出崩溃 | 销毁顺序 | consumer 已释放仍 queue |

## 读码时间盒与产出物

建议把每个 Stage 控制在 15-20 分钟，读完必须留下「可复述的一句话 + 一个行号」：

| Stage | 时间盒 | 读完产出物 |
|---|---|---|
| 1 DisplaySurface | 20 分钟 | 一句主链概括 + 1 个关键行号 |
| 2 FramebufferSurface | 20 分钟 | 一张对象关系图 + 1 个分支条件 |
| 3 VirtualDisplaySurface | 20 分钟 | 一条失败路径 + 1 个排查命令 |
| 4 创建销毁 | 20 分钟 | 一个可验证的 dumpsys/log 字段 |
| 5 dumpsys | 20 分钟 | 一个可回退的定制点 |

**产出物检查**：

- 能否不看文档，用 30 秒讲清本 Stage 的主链？
- 能否在源码里指出「改这里会影响谁」？
- 能否说出一个「如果这里失败，现象是什么」？

## 卡点清单

- **FramebufferSurface 是主屏 client target，不是「帧缓冲驱动」**。
- **VirtualDisplaySurface 可能双生产路径**：HWC + GPU，不要只读一条。
- **虚拟屏 id 有 HAL/GPU 两套生成器**：数量限制不同。
- **销毁顺序**：先停合成，再释放 surface，最后回收 buffer。
- **本基线厂商可能限制虚拟屏数量/格式**：以 `dumpsys` 为准。

## 通关标准

1. 能说出 FramebufferSurface 与 VirtualDisplaySurface 的职责差异。
2. 能讲清 client target 的产生与消费。
3. 能解释虚拟屏的 HWC/GPU 两条路径。
4. 能回答本文 5 个自测问题。

## 回到专题

回看 [`hwc/06_virtual_display/FramebufferSurface与VirtualDisplay.md`](../06_virtual_display/FramebufferSurface与VirtualDisplay.md) 的 2.1-2.5；下一站读 [07 VSync 与电源陪读](07_vsync_power陪读.md)。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
