# 合成策略与 HWC 交互（功能 05）

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A
> 核心文件：`frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`DisplayHardware/HWComposer.cpp`、`ComposerHal.cpp`、`hardware/interfaces/graphics/composer/2.4/`
> 行号来自真实 Grep/Read；未核实的以方法名级描述并标注边界。
>
> **本基线校正（2026-12-02 核实）**：文中沿用社区 AOSP 说法处，按以下实测事实理解——`SurfaceFlinger.cpp:2706-2721` 是 `#ifdef MTK_SF_MSYNC` 厂商钩子（`MSyncTester` / `mMSyncSfApi->onMessageRefresh`），**不是** AOSP 的 `SurfaceFlinger::onMessageRefresh`；真正帧循环入口在 `Scheduler/MessageQueue.cpp:51-61`（`handleMessage` → `commit` → `composite`）。文中「onMessageRefresh 行 2709」均按此理解。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

合成（Composition）是 SF 的核心工作：**把 N 个窗口 Layer 的画面合成成一帧**。关键在于「**谁来合**」：

- **Client（GPU）合成**：SF 用 GPU（OpenGL/Vulkan）把所有层画到一块目标缓冲，再作为 client target 交给 HWC；
- **Device（硬件）合成**：SF 把各层直接作为 layer 列表交给 HWC，由显示硬件（如 DPU/DSI 控制器）直接叠合，SF 不碰像素。

`HWComposer` 是 SF 与 HWC HAL 之间的封装层，`validateDisplay`（协商方案）→ `presentDisplay`（提交刷新）是每帧必经的两次握手。

### 1.2 为什么（Why）

1. **为什么有两种合成**：Device 合成由硬件完成，**不经过 GPU 全屏读写，省电省带宽**；Client 合成灵活（任意特效：模糊、圆角、蒙版、HDR 调色）。两者不是二选一——**同一帧可以混合**：能硬件叠的走 Device，必须 GPU 的走 Client（作为 client target 与 Device 层再叠）。
2. **为什么需要 validate 协商**：HWC 硬件能叠多少层、支持什么格式/变换是有限的。SF 不能拍脑袋决定，必须先把候选方案发给 HWC，HWC 返回「每层能否 Device」——这就是 validate 的意义。
3. **为什么图层有 Z-order**：窗口有前后顺序（StatusBar 在最上、应用在中、壁纸在下），合成必须按 Z 序叠加，否则透明度/遮挡全错。
4. **为什么要有 client target**：GPU 合成结果是一块「虚拟层」，HWC 要把它当作一层与 Device 层一起叠合——`setClientTarget`（`HWComposer.cpp` 行 395）干的就是这件事。
5. **为什么频繁全屏 GPU 合成不好**：GPU 合成需要整屏读写 + 提交给 HWC 再叠一次，功耗与带宽高。理想状态是**全部 Device**（`validateDisplay` 返回全部支持）。

### 1.3 怎么做（How）

一句话：**SF 在 VSync 驱动下把各 Layer 按 Z-order 排序 → 提出合成候选（每层 Client 或 Device）→ `validateDisplay` 与 HWC 协商 → 按 HWC 返回调整（降级为 Client 等）→ GPU 合成 client target（如需）→ `setClientTarget` → `presentDisplay` 提交刷新**。

### 1.4 合成决策流程图（先看图，再读码）

```mermaid
flowchart TD
    L["各 Layer 按 Z-order 排序"]
    CAND["提出候选方案 每层 client 或 device"]
    VAL["validateDisplay 与 HWC 协商"]
    RES{"HWC 返回 每层是否可 device"}
    RES -->|可 device| DEV["该层走硬件叠合"]
    RES -->|不可| CL["该层走 GPU 合成"]
    CL --> CT["合成到 client target"]
    CT --> SET["setClientTarget 行395"]
    DEV --> PRES["presentDisplay 提交"]
    SET --> PRES
    PRES -->|presentAndGetReleaseFences 行516| SCREEN["屏幕刷新"]
```

**知识点评述**：**validate 不是「问一次」，是每帧协商**（或缓存）；当候选方案与上次一致时 HWC 可跳过重验（行 2825 的注释提到 skip validation 优化方向）。合成结果由 `presentAndGetReleaseFences`（行 516）取回各层的 release fence，供 BufferQueue 归还缓冲。

---

## 2. 核心代码剖析

### 2.1 HWComposer 对 HWC 的封装

```cpp
// HWComposer.cpp（已核实行号）
// 行 395：设置 client target（GPU 合成结果这一层）
status_t HWComposer::setClientTarget(HalDisplayId displayId, uint32_t slot,
        const sp<Fence>& acquireFence, ...) {
    // 行 402：委托给 ComposerHal
    auto error = hwcDisplay->setClientTarget(slot, target, acquireFence, datasource);
}
// 行 516：present 后取回各层 release fence（用于归还缓冲）
status_t HWComposer::presentAndGetReleaseFences(
        const DisplayId displayId, FenceTime& presentFenceTime, ...) { ... }
```

**知识点评述（怎么读这段）**：
- `setClientTarget`（行 395/402）只在「存在必须 GPU 合成的层」时被调用——SF 把 GPU 结果作为一层喂给 HWC；
- `presentAndGetReleaseFences`（行 516）是合成周期的收尾：present 之后取回每层的 release fence，SF 据此 `releaseBuffer` 归还 BufferQueue，App 才能复用；
- **HWComposer 是 SF 与 HAL 的适配层**：方法名接近 HAL，但加了显示管理、fence 追踪等 SF 侧状态。

### 2.2 Client 合成：GPU 路径（方法名级，合成入口已验证）

SF 的合成入口 `composite`（`SurfaceFlinger.cpp` 行 2630 已核实）内部会：

1. 决定合成目标（尺寸与格式，通常与显示一致）；
2. 对标记为 Client 的层调用渲染引擎（`CompositionEngine`）逐层绘制；
3. 输出到 client target 缓冲，`setClientTarget` 交给 HWC。

```mermaid
flowchart TD
    C["composite 行2630"]
    C --> D["判断每层合成方式"]
    D -->|client| E["GPU 绘制到 client target"]
    E --> F["setClientTarget 行395"]
    D -->|device| G["直接加入 HWC layer 列表"]
    F --> H["presentDisplay 提交全部"]
    G --> H
```

### 2.3 Z-order 与 Layer 排序

窗口层级由 WMS 通过 `Transaction.setLayer` 决定，SF 侧按 layer 值排序合成：

| 典型层 | Z-order（示意） | 说明 |
|---|---|---|
| 通知/状态栏 | 最高 | 全局悬浮 |
| 弹窗（Dialog） | 高 | 临时置顶 |
| 前台应用 | 中 | 用户当前交互 |
| 后台应用 | 低 | 被遮挡 |
| 壁纸 | 最低 | 背景 |

**知识点评述**：Z-order 不是「谁后画谁在上」的画家算法——SF 的合成引擎按 layer 序号排序，先合成低层、再逐层上叠（含透明度混合）。**改窗口层级在 WMS 侧（Transaction.setLayer），SF 只消费排序结果**——这也是控制链路（属性）与数据链路（像素）分离的又一例证。

### 2.4 validate 协商的两种结果

| 场景 | validate 结果 | 处理 |
|---|---|---|
| 全部 Device | 所有层可硬件叠合 | 无 client target，SF 零 GPU 开销 |
| 部分/全部 Client | 部分层需 GPU | 这些层 GPU 合成 → client target → 与 Device 层再叠 |
| 层数超硬件上限 | 超出层被标记 | SF 把超出部分并入 client target |

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 每帧合成周期

```mermaid
sequenceDiagram
    participant ET as EventThread
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant HAL as Composer HAL
    ET->>SF: VSync 到达
    SF->>SF: onMessageRefresh 行2709
    SF->>SF: composite 行2630 按 Z 序合成
    SF->>HWC: setClientTarget 行395 如有 client 层
    HWC->>HAL: validateDisplay 协商
    HAL-->>SF: 每层是否可 device
    SF->>SF: 调整方案 不可的层并入 client target
    HWC->>HAL: presentDisplay 提交
    HAL-->>HWC: present fence
    HWC->>SF: presentAndGetReleaseFences 行516 取回各层 release
    SF->>SF: releaseBuffer 归还缓冲
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Client 合成和 Device 合成的区别？
**常考厂商**：所有（必问）
**考点**：合成策略
**答案**：Client 合成是 SF 用 GPU 把所有层画到一块目标缓冲（`composite`，行 2630），再经 `setClientTarget`（行 395）交给 HWC；Device 合成是 SF 把各层作为 layer 直接交给 HWC 硬件叠合，SF 不碰像素。前者灵活、耗 GPU；后者省电省带宽、受硬件层数/格式限制。
**追问**：能混合吗？→ 能，同一帧里能硬件叠的走 Device、必须 GPU 的走 Client（并入 client target）。

### Q2. validateDisplay 是干什么的？
**常考厂商**：华为 / OPPO / vivo
**考点**：协商机制
**答案**：SF 每帧向 HWC 提交「候选合成方案」（每层 Client 或 Device），HWC 返回「每层能否硬件合成」。SF 据返回调整（不能 Device 的层并入 client target）。这是 HWC 能力受限下的「先问后做」。
**追问**：方案不变时还需要 validate 吗？→ 可缓存/skip validation（`SurfaceFlinger.cpp` 行 2825 注释提到相关优化方向），但显示属性变化必须重新 validate。

### Q3. setClientTarget 什么时候调用？
**常考厂商**：小米 / 荣耀
**考点**：client target 语义
**答案**：存在必须 GPU 合成的层时，SF 把 GPU 合成结果作为一个特殊层（client target）设置给 HWC（`HWComposer.cpp` 行 395/402），HWC 再与其它 Device 层一起叠合。全部 Device 时不需要。
**追问**：client target 也是 BufferQueue 的 buffer 吗？→ 是，SF 从自己的缓冲池取（Display 合成目标），与 App 的窗口缓冲是两个池。

### Q4. 合成顺序是按什么排的？
**常考厂商**：腾讯 / 美团
**考点**：Z-order
**答案**：按 Layer 的 layer 值（Z-order）排序，由 WMS 通过 `Transaction.setLayer` 设置。SF 从低到高依次合成，支持透明度混合。改层级在 WMS 侧，SF 只消费结果。
**追问**：透明度怎么合成？→ 各层带 alpha，合成引擎逐层做 alpha blend（Client 合成时在 shader 里做，Device 由硬件做）。

### Q5. 为什么 Device 合成省电？
**常考厂商**：OPPO / vivo / 车厂
**考点**：功耗
**答案**：Device 合成由显示硬件直接叠合，**不经过 GPU 全屏读写**，也不需把 GPU 结果再传给 HWC 叠一次；同时内存带宽占用低（层数据直通 DPU）。层数少、格式简单时优先 Device。
**追问**：什么时候不得不 Client？→ 模糊、圆角蒙版、非线性混合、HDR 调色等硬件不支持的场景。

### Q6. presentAndGetReleaseFences 是干什么的？
**常考厂商**：字节 / 大疆
**考点**：fence 收尾
**答案**：`HWComposer::presentAndGetReleaseFences`（行 516）在 present 后取回各层的 release fence——SF 据此知道「哪块缓冲已经上屏/可复用」，然后 `releaseBuffer` 归还 BufferQueue，App 才能继续 dequeue。
**追问**：present fence 和 release fence 区别？→ present fence 表示「这帧何时真正显示」，release fence 表示「该层的缓冲何时可复用」。

### Q7. HWC 能叠多少层？超了怎么办？
**常考厂商**：华为 / 荣耀
**考点**：硬件能力
**答案**：HWC 硬件 layer 数有限（常见 4-8 层，因设备而异）。超过时 HWC 在 validate 返回「某些层不支持」，SF 把超出部分并入 client target（GPU 合成），保证「层数无上限」的应用层体验。
**追问**：怎么知道上限？→ `getDisplayCapabilities`/`getMaxVirtualDisplayCount` 等 HAL 能力查询（方法名级，HAL 边界）。

### Q8. 合成在哪个缓冲上进行？
**常考厂商**：小米 / OPPO
**考点**：合成目标
**答案**：Client 合成在一块「合成目标缓冲」（display 的 client target，来自 SF 的缓冲池）上进行；Device 合成则「没有合成缓冲」——各层直达硬件叠合。合成目标的尺寸/格式通常与显示一致。
**追问**：为什么不用窗口的 buffer 当合成目标？→ 合成目标要容纳所有层 + 可能做旋转/缩放/色彩管理，独立缓冲更可控。

### Q9. 怎么知道当前是 Client 还是 Device 合成？
**常考厂商**：腾讯 / 快手
**考点**：验证手段
**答案**：`dumpsys SurfaceFlinger` 输出含每层合成方式（`client composition`/`device composition`，`SurfaceFlinger.cpp` 行 4783 附近有相关日志路径）；`--timestats` 看合成耗时。
**追问**：全 Client 说明什么？→ 说明每帧都全屏 GPU 合成，功耗高，常见于层数多/特效多的场景，是优化信号。

### Q10. 弹幕/水印这种「永远在最上层」的层怎么做？
**常考厂商**：字节 / 车厂（结合定制）
**考点**：Z-order 应用
**答案**：把该窗口 Layer 的 Z-order 设为比正常应用高（WMS 侧 `Transaction.setLayer` 设大值，或系统级 overlay 层）。合成时它会盖在所有窗口之上。**系统全局水印等场景通常用独立的 system overlay SurfaceControl**（详见 `sf/08_practice` 实战）。
**追问**：会不会被某些窗口盖住？→ 只要 Z-order 比对方高就不会；但要注意触摸/焦点策略（更高层可能拦截输入）。

---

## 5. 新手阅读指引

### 第 1 步：分清「两种合成」与「协商」
- **读什么**：本文 1.4 决策图 + Q1/Q2。
- **为什么读**：Client/Device 是合成领域的「第一组概念」，validate 是「硬件能力受限下的先问后做」。
- **答案要点**：Client=GPU 合成；Device=硬件叠合；validate=每帧协商方案。
- **自测**：全 Device 时 SF 还合成吗？（不，SF 只整理 layer 列表，像素由硬件叠。）

### 第 2 步：跟一遍每帧合成周期
- **读什么**：本文 3.1 时序图 + `HWComposer.cpp` 行 395/516。
- **为什么读**：合成不是「画完就完」，还有 setClientTarget、validate、present、取 fence 的完整闭环。
- **答案要点**：composite（行 2630）→ setClientTarget（行 395）→ validate → present → presentAndGetReleaseFences（行 516）→ releaseBuffer。
- **自测**：release fence 给谁用？（App 的 BufferQueue，告知「可以复用槽了」。）

### 第 3 步：理解 Z-order
- **读什么**：本文 2.3 表格 + Q4。
- **为什么读**：所有「谁盖谁」的问题都归结为 layer 排序。
- **答案要点**：Z-order 由 WMS Transaction.setLayer 设置，SF 按序合成。
- **自测**：想把水印盖过一切要怎么做？（设比所有窗口更大的 layer。）

### 第 4 步：动手验证
```bash
# 看每层合成方式
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"
# 看每层属性与 layer 值
adb shell dumpsys SurfaceFlinger --list
adb shell dumpsys SurfaceFlinger --layer <名称>
```
- **自测**：打开一个视频播放器，它的层是 client 还是 device？（视频层通常 device 直通，避免 GPU 二次处理。）

---

## 6. 边界说明

### 深入分析（强耦合的 Native/跨进程环节）
- **HWC HAL 内部**：validate/present 的具体实现、硬件 layer 叠合、DSI/DP 刷新时序属 HAL/驱动（`hardware/interfaces/graphics/composer/2.4/`）。SF 只保证「按接口语义调用并消费返回值」。
- **ComposerHal 适配**：`DisplayHardware/ComposerHal.cpp` 是 HIDL/AIDL 双轨适配层，具体轨道的绑定在初始化期决定。
- **合成引擎 CompositionEngine**：`frameworks/native/services/surfaceflinger/CompositionEngine/` 里各 CompositionLayer 的实现细节（mesh/着色器）属边界，本文只讲策略。

### 简要说明（弱相关）
- **HDR/色彩管理**：SDR/HDR 混合、色彩空间转换、Display P3 等属色彩管理范畴，合成策略只决定「在哪个空间合成」，不展开。
- **Dim/模糊层**：`DimLayer`、`BlurLayer` 是合成引擎的特殊层，机制同 Client 合成。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: 合成策略与 HWC 交互"]
    WMS["WMS Z-order 与 Transaction"]
    CE["CompositionEngine 合成引擎"]
    BQ["BufferQueue 缓冲"]
    HWC["HWComposer 封装"]
    HAL["Composer HAL"]
    SELF -->|消费 Z-order| WMS
    SELF -->|逐层绘制| CE
    SELF -->|取帧与归还| BQ
    SELF -->|setClientTarget 与 present| HWC
    HWC -->|HIDL AIDL| HAL
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| WindowManagerService | 设置窗口 Z-order、提交 Transaction | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 图层层级与属性 |
| CompositionEngine | Client 合成的 GPU 绘制 | `frameworks/native/services/surfaceflinger/CompositionEngine/` | 逐层渲染（边界） |
| BufferQueue | 取帧与归还 | `frameworks/native/libs/gui/BufferQueueProducer.cpp` | 合成输入与输出 |
| HWComposer | 对 HAL 的封装 | `.../DisplayHardware/HWComposer.cpp` | setClientTarget 行 395、presentAndGetReleaseFences 行 516 |
| Composer HAL | 硬件合成接口 | `hardware/interfaces/graphics/composer/2.4/` | validate/present 实际执行（边界） |

### 7.3 逐模块业务说明

**WindowManagerService（图层属性源）**：合成「按什么排、每层什么属性」由 WMS 决定（`Transaction.setLayer` 等）。**业务边界：WMS 管「图层长什么样、排第几」，不碰合成。**

**CompositionEngine（Client 合成执行）**：GPU 路径的逐层绘制（mesh/着色器/混合）。**业务边界：只管「把层画到合成目标」，不管「要不要走 GPU」（策略在 SF）。**

**BufferQueue（合成输入输出）**：合成读各窗口的缓冲（acquire），写 client target（SF 自己的缓冲池），完成后归还（release）。**业务边界：管缓冲流转。**

**HWComposer + Composer HAL（硬件呈现）**：`setClientTarget`（行 395）把 GPU 结果喂给 HWC；validate 协商；present 提交；`presentAndGetReleaseFences`（行 516）收 fence。**业务边界：HWC 管「硬件怎么叠、何时刷」，内部属 HAL/驱动。**

**与其它专题的衔接**：合成输入来自 `sf/04_buffer_queue`；合成节拍见 `sf/03_vsync_sync`；全链路见 `sf/02_display_pipeline`；Z-order 定制见 `sf/08_practice`（水印/overlay）。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「Client 合成 = 软件合成」——错**：Client 是 GPU 合成（OpenGL/Vulkan），不是 CPU 软渲染。
2. **「全 Device 就是没有合成」——错**：硬件也在「叠合」，只是不经过 GPU。
3. **「validate 只在启动时做一次」——错**：每帧候选方案变化时都要协商（可缓存同方案）。
4. **「client target 是窗口的 buffer」——错**：是 SF 自己缓冲池的合成目标，与窗口缓冲无关。
5. **「Z-order 越大越靠前还是越靠后」——越靠前**：layer 值大者在最上（StatusBar 最大）。

### 8.2 调试命令（本基线真实可用）

```bash
# 每层合成方式
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"
# 合成耗时
adb shell dumpsys SurfaceFlinger --timestats
# 图层属性与 Z-order
adb shell dumpsys SurfaceFlinger --list
# 验证层数超限行为：开很多窗口后看 client 层数上升
```

### 8.3 版本差异（本基线现状）

- **CompositionEngine 拆分**：合成引擎从 SF 主体拆到 `CompositionEngine/` 子目录，职责更清晰。
- **HWC2.4 + AIDL 双轨**：`composer/2.4/` 与 `aidl/` 并存，厂商驱动选其一。
- **skip validation 优化**：`SurfaceFlinger.cpp` 行 2825 注释表明「缓存 client composition 层、跳过重复 validate」是演进方向。

### 8.4 面试陷阱速查

- 问「合成两种方式区别」→ 必须答「硬件能力受限 + 混合 + client target」三层，只答「一个 GPU 一个硬件」太浅。
- 问「validate 干嘛」→ 答「每帧协商候选方案 + 返回每层能否 Device」，并会追问「方案不变时」→ 可跳过。
- 问「为什么视频层走 device」→ 视频解码输出格式硬件可直接叠合，走 GPU 纯属浪费。
- 问「水印怎么盖过一切」→ Z-order 最大 + overlay 层（实战见 08）。

### 8.5 与其它专题衔接

- 合成输入缓冲：`sf/04_buffer_queue`。
- 合成节拍：`sf/03_vsync_sync`。
- 全链路：`sf/02_display_pipeline`。
- 定制实战（水印/overlay/多屏）：`sf/08_practice`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把两种合成再对照一遍，而是把「知道有 Client/Device」变成「能脱稿讲清每帧怎么和 HWC 协商并闭环」。先用 ZPD 定位缺哪块脚手架，再用费曼三轮：第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到视频层、水印层等场景。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 多个窗口需要按前后顺序叠在一起；GPU 能画图也能混合透明度；屏幕硬件能直接叠加图层 | 不看本文能说出「为什么不全让 GPU 合成」 | 答不出先补 1.2 的 5 个 Why |
| 最近发展区（借力可学会） | Client（GPU）vs Device（硬件）合成、同帧混合、client target 语义、validate/present 协商、Z-order 排序来源、presentAndGetReleaseFences 归还 buffer、validate 缓存优化 | 借助 1.4 决策图与 3.1 时序图，能复述一帧「判层 → 协商 → 合成 → 提交 → 收 fence」闭环 | 先看 1.4 → 合上文档画合成闭环 → 只卡壳处回看 2.x 对应小节 |
| 超出当前区（暂不要求） | HWC HAL 内部硬件叠合与 DSI/DP 刷新时序、ComposerHal 对 HIDL/AIDL 双轨的绑定细节、CompositionEngine 的 mesh/着色器实现、HDR 色彩空间转换 | 知道它们属 HAL / ComposerHal / CompositionEngine / 色彩管理边界即可 | 读第 6 章边界说明；需要时看 `sf/02_display_pipeline`、`sf/10_version_diff` |

**先行组织者（读前 30 秒）**：把一帧合成想成「小剧组拼海报」——导演（SF）按节目单（Z-order）从底层往上摆素材，能直接贴的素材交给印刷机上的硬件拼板机（Device），样式太花硬件做不了的就先在绘图板上用电脑拼好（Client），再把拼好的这一块作为一张特殊素材（client target）交给拼板机；拼板机先试排（validate）说哪些能直接拼，导演调整后正式开印（present），印完把各素材的占用凭证（release fence）还回去，供下一轮取用。

**本专题 3 个代码锚点（记住这 3 处，合成闭环就锁住了）**：
1. 合成入口：`SurfaceFlinger.cpp` 行 2630 的 `composite`；帧循环真正入口在 `Scheduler/MessageQueue.cpp` 行 51-61，行 2709 的 refresh 是本基线厂商钩子（见开头校正）。
2. 与 HWC 的两次握手：`HWComposer.cpp` 行 395 的 `setClientTarget`（行 402 委托 `hwcDisplay->setClientTarget`）与行 516 的 `presentAndGetReleaseFences`。
3. 优化与观测：`SurfaceFlinger.cpp` 行 2825 注释提到的 skip validation 优化方向；`dumpsys SurfaceFlinger` 中 `client composition`/`device composition` 输出与行 4783 附近的日志路径。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借决策图起步）**：不用 Client、Device、HWC、Fence 这些词，把「一帧画面交给屏幕前的最后加工」讲明白。

**我的 30 秒人话版**：
> 屏幕上叠着好几层画面，有的可以直接交给屏幕硬件按顺序贴上去，既省电又省内存；但有的效果（比如模糊、圆角、调色）屏幕硬件做不了，得先用电脑（GPU）把这些层拼成一张图，再交给硬件当作其中一层一起贴。每拼一帧前，系统会先把自己的打算告诉硬件：哪些层我打算直接交给你贴？硬件检查后回答哪些可以、哪些不行；系统就把不行的自己先用电脑拼好再交。硬件正式贴完这一帧后，会告诉系统每一层什么时候能还给 App 继续画下一张。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「电脑拼好的那张图」怎么交给硬件 | `HWComposer.cpp` 行 395 的 `setClientTarget`，行 402 委托 ComposerHal 的 `setClientTarget`（2.1 节） | 它作为一块特殊的 client target 图层交给 HWC，与其它硬件层一起叠合；全部可硬件叠时不需要它 |
| 「先问后做」为什么每帧都要问 | 1.4 节注与 Q2：validate 每帧协商（或缓存），方案变化或显示属性变化时必须重新 validate；行 2825 注释是 skip validation 优化方向 | 硬件能叠的层数、格式、变换有限，帧内容或层集合变了就要重新确认 |
| 「贴完告诉系统何时归还」是什么机制 | `presentAndGetReleaseFences` 行 516 取回各层 release fence，SF 据此 `releaseBuffer`（2.1、3.1 节） | 每层缓冲要等硬件真正用完才能复用，release fence 就是这张「用完凭证」 |

**本轮过关标准**：合上文档，能用「节目单 + 硬件拼板机 + 绘图板 + 先试排后开印 + 归还凭证」讲清一帧合成的全过程，并说出为什么全 Device 时 SF 不碰像素。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出本专题最容易讲错的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：一帧里能不能同时有 Client 和 Device 合成？client target 是什么角色的 buffer？
   - **答**：能混合。能硬件叠的层走 Device，必须 GPU 的层由 SF 合成到 client target，再经 `setClientTarget`（行 395）作为特殊层交给 HWC 与其它层一起叠。client target 来自 SF 自己的显示缓冲池，不是窗口的 buffer（Q3 追问、Q8）。
   - **源码证据**：1.2 第 1 条、1.4 决策图、2.1 节、2.4 表格。
2. **追问**：窗口的遮挡顺序是 SF 自己算的吗？Z-order 值是越大越靠前还是越靠后？
   - **答**：不是 SF 自定的，而是 WMS 通过 `Transaction.setLayer` 设置，SF 只按 layer 值排序合成；layer 值大者在最上（StatusBar 最大）。改层级走控制链路，SF 只消费排序结果。
   - **源码证据**：2.3 节知识点评述、Q4、8.1 节第 5 条。
3. **追问**：validate 每次都把全部层重新算一遍吗？什么时候可以跳过？
   - **答**：不是必须重算。候选方案与上次一致时可缓存/skip validation，`SurfaceFlinger.cpp` 行 2825 注释提到这一优化方向；但显示属性或层集合变化必须重新 validate。
   - **源码证据**：1.4 节注、Q2 追问、8.3 节 skip validation 条；同时注意开头校正：行 2709 是厂商钩子，帧循环入口在 `MessageQueue.cpp` 行 51-61。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「Client 合成就是软件合成」→ 错。Client 是 GPU 合成（OpenGL/Vulkan），不是 CPU 软渲染（8.1 节第 1 条）。
- **反例 2**：「全 Device 就没有合成」→ 错。硬件也在叠合，只是不经过 GPU（8.1 节第 2 条）。
- **反例 3**：「validate 只在启动时做一次」→ 错。每帧候选方案变化时都要协商，可缓存同方案（8.1 节第 3 条）。
- **反例 4**：「client target 是某个窗口的 buffer」→ 错。它是 SF 自有缓冲池的合成目标（8.1 节第 4 条）。
- **反例 5**：「layer 值越大越靠后」→ 错。越大越靠前（8.1 节第 5 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「一个 GPU 一个硬件」，说不出硬件能力受限与同帧混合 → 回看 1.2 与 Q1。
2. 说不清 present 之后谁归还缓冲、靠什么归还 → 回看 2.1 行 516、3.1 时序、Q6。
3. 把 `onMessageRefresh` 行 2709 当成 AOSP 原生入口或说不出合成入口行 2630 → 回看开头校正与 2.2。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘合成闭环图」讲清合成策略与 HWC 交互，并能把「硬件能力受限下先协商后执行 + 收 fence 闭环」框架迁移到视频层、系统水印层等场景。

**三句话压缩版**：
1. **是什么**：SF 每帧把 N 个 Layer 按 Z-order 合成一帧；能硬件叠的走 Device，必须 GPU 的走 Client，两者可在同一帧混合。
2. **怎么走**：`composite` 行 2630 判层并画 client target → `setClientTarget` 行 395 交给 HWC → `validateDisplay` 协商每层能否 Device → SF 调整方案 → `presentDisplay` 提交 → `presentAndGetReleaseFences` 行 516 取回 release fence → `releaseBuffer` 归还。
3. **为什么/边界**：Device 省电省带宽但受硬件层数/格式限制，validate 是「先问后做」，同方案可跳过（行 2825 注释）；HAL 内部叠合、ComposerHal 绑定、CompositionEngine 着色器属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左侧竖排 Layer 列表（低 → 高，标 Z-order 由 WMS `Transaction.setLayer` 设置）；中间画两条支路：一条「Device 直通 HWC」、一条「Client → GPU 合成到 client target」；两支汇入 `HWComposer` 框，框内写 `setClientTarget 395 → validateDisplay → presentDisplay → presentAndGetReleaseFences 516`；箭头回到下方 BufferQueue 标 `releaseBuffer`；在 validate 旁写「同方案可跳过 行 2825」。

**迁移题（换场景仍用同一框架）**：
- 问题：视频播放器的视频层为什么常走 Device？系统全局水印要盖过所有窗口，怎么用本文框架实现？
- 参考思路：视频解码输出格式通常硬件可直接叠合，走 GPU 纯属浪费（8.4 面试陷阱）；水印则是设一个比所有窗口 layer 值都大的 overlay 层（Q10），它是否走 Device 仍取决于 HWC validate 结果，若水印带复杂特效则会被并入 client target。两者最终都经过同一套 validate/present 协商闭环。
- **参考思路的正确性提示**：水印的具体 overlay 创建属 `sf/08_practice` 实战范围，本文只给 Z-order 与合成策略层面的机制方向。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「layers → Client/Device → setClientTarget 395 → validate → present → fences 516 → releaseBuffer」闭环，并标注 2630 / 2825 两个锚点。
2. 解释「validate 为什么需要、什么时候可跳过」「client target 不是窗口 buffer 的原因」。
3. 给定「某 App 页面功耗偏高」，说出如何用 `dumpsys SurfaceFlinger | grep -iE "client composition|device composition"` 判断是否全 Client，并提出可能原因与优化方向。

**回到原文补课路径**：
- 两种合成与协商：重读 1.2、1.4、Q1-Q2。
- 代码闭环：重读 2.1-2.2、3.1、Q3/Q6。
- Z-order 与功耗：重读 2.3、Q4-Q5、第 5 章第 3 步；上下游见 `sf/04_buffer_queue`、`sf/03_vsync_sync`，定制见 `sf/08_practice`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
