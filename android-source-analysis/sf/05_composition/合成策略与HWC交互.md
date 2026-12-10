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

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
