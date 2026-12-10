# SurfaceFlinger 深度定制与实战 Top 10（功能 07）

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A
> 面向对象：Android 系统开发工程师（车机、DVR、广告机、平板等做显示定制的场景）
> 说明：定制专题的「修改内容」以**思路与关键点**为主（避免贴大段平台私有代码），涉及具体行号处均已核实；不同版本/厂商源码行号有偏移，请以方法名为检索锚点。
> 本章篇幅刻意放长——定制类知识是「经验 + 源码」的组合，宁可多给方案，不写空话。
>
> **本基线校正（2026-12-02 核实）**：文中「在 `onMessageRefresh` 里加层/改合成」的说法在本基线会扑空——`SurfaceFlinger.cpp:2706-2721` 是 `#ifdef MTK_SF_MSYNC` 厂商钩子，本基线不存在 AOSP 同名 `SurfaceFlinger::onMessageRefresh`；真正调度入口在 `Scheduler/MessageQueue.cpp:51-61`。定制 hook 请以方法名而非旧行号检索。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

「SurfaceFlinger 深度定制」是指**在 AOSP 之上，按产品需求修改显示链路**的能力。常见需求场景：

- **安全合规**：全局水印、防截屏、敏感信息遮挡；
- **多屏产品**：车机（中控+仪表+副驾屏）、广告机（多屏异显）、平板（一屏多显/分屏）；
- **体验与功耗**：动态刷新率、息屏显示（AOD）、灭屏省电；
- **性能与监控**：帧率控制、卡顿上报、低功耗合成模式；
- **特殊应用**：给某个应用单独定制显示通道、独占图层。

定制的本质是：**在 SF 的「图层管理、合成策略、VSync 调度、显示管理、缓冲管理」五个面向上，找到可改的 hook 点，注入产品逻辑。**

### 1.2 为什么（Why）

1. **为什么改 SF 而不是改 App**：全局效果（水印、防截屏、刷新率）作用于**所有**窗口，App 侧做不到；且 App 无权限修改系统合成。
2. **为什么在合成器这一层做**：SF 是「所有画面汇合的地方」，在这加一层/改策略，一次生效全系统——这是最高杠杆的修改点。
3. **为什么需要理解架构再改**：SF 是 Native C++ + 独立进程 + 多线程（VSync 驱动）。乱改会引入合成死锁、掉帧、甚至整机显示异常——所以定制必须先懂 01-06 的机制。
4. **为什么大多定制是「加层 / 改属性 / 调策略」三类**：水印=加层，AOD=调显示属性，刷新率=调策略——掌握这三类范式，多数需求都能映射。
5. **为什么要有方案评审思维**：定制常有副作用（功耗、延迟、兼容性），好的定制是「最小侵入 + 可开关 + 可回退」。

### 1.3 怎么做（How）

一句话：**先定位需求属于五个面向中的哪一个（图层/合成/VSync/显示/缓冲）→ 找到对应的 hook 点（Transaction/Layer/合成引擎/DisplayDevice/EventThread）→ 用「加层 / 改属性 / 调策略」三种范式实现 → 加开关与回退**。

### 1.4 定制切入点地图（先看图，再动手）

```mermaid
graph TD
    REQ["定制需求"]
    REQ --> A["图层管理面"]
    REQ --> B["合成策略面"]
    REQ --> C["VSync 调度面"]
    REQ --> D["显示管理面"]
    REQ --> E["缓冲管理面"]
    A --> A1["新增 Layer 水印"]
    A --> A2["改 Z-order 层级"]
    A --> A3["改 Layer 属性"]
    B --> B1["合成方式 Client 或 Device"]
    B --> B2["跳过合成 灭屏"]
    B --> B3["低功耗合成模式"]
    C --> C1["刷新率控制"]
    C --> C2["VSync 使能开关"]
    D --> D1["多屏 DisplayDevice"]
    D --> D2["VirtualDisplay"]
    E --> E1["BufferQueue 槽数"]
    E --> E2["Gralloc usage"]
```

**知识点评述**：这张图是定制的「选择器」——拿到需求先问「它属于哪个面」，再进对应 hook 点。**绝大多数需求落在图层面（加层/改属性）与显示面（多屏）**，这两块是优先吃透的。

---

## 2. 核心代码剖析：五个面向的可定制 hook 点

### 2.1 图层面：加层与改属性（水印、overlay、层级）

加层有两种路径：

| 路径 | 实现 | 适用 |
|---|---|---|
| Java/WMS 路径 | 系统服务创建 `SurfaceControl`（`SurfaceControl.java` 行 105 起 native 方法）+ `Transaction.setLayer/setPosition/setBuffer` 提交 | 动态水印、系统 overlay |
| SF 内部路径 | 在 `SurfaceFlinger` 初始化/`processDisplayAdded`（行 3492）时构造固定 Layer | 静态、开机即在的层 |

```java
// 路径 1 示意（系统服务侧，Java）
SurfaceControl sc = new SurfaceControl.Builder(session)
        .setName("WatermarkLayer").setCallsite("Watermark").build();
new SurfaceControl.Transaction()
        .setLayer(sc, Integer.MAX_VALUE)   // 盖过一切
        .setPosition(sc, x, y)
        .apply();
```

**知识点评述**：`setLayer(Integer.MAX_VALUE)` 是「盖过一切」的惯用法；但要注意 **Input 拦截**——盖住全屏的层可能吃掉触摸，通常把水印层设为 `FLAG_NOT_TOUCHABLE` 或只做「非全屏、边角」位置。

### 2.2 合成策略面：跳过合成 / 强制某方式

```cpp
// SurfaceFlinger.cpp（已核实行号）——合成主入口
// 行 2630：合成
void SurfaceFlinger::composite(nsecs_t frameTime, int64_t vsyncId) { ... }
// 行 2248：VSync 使能开关（灭屏/静止省电的关键 hook）
void SurfaceFlinger::setVsyncEnabled(bool enabled) { ... }
```

| hook | 典型定制 | 修改点 |
|---|---|---|
| `composite`（行 2630） | 灭屏/熄屏时跳过合成 | 在 composite 前判 `mPowerMode`，跳过绘图直接 present 黑帧 |
| `setVsyncEnabled`（行 2248） | 静止场景关 VSync 省电 | 扩展「无变化时长」判定，延迟关闭而非立即关 |
| 合成方式决策 | 强制 Device / 强制 Client | 修改层「是否可硬件叠合」的判定条件 |

**知识点评述**：**「跳过合成」是灭屏省电的常见定制**——屏幕灭了还每帧合成是浪费。方案：`mPowerMode == OFF` 时，`composite` 直接 return（行 2630 入口判断），配合 `setVsyncEnabled(false)` 停止唤醒。

### 2.3 VSync 调度面：刷新率控制

| hook | 定制 | 说明 |
|---|---|---|
| `FrameRateOverrideMappings`（`Scheduler/` 目录已核实） | 按窗口覆盖帧率 | 视频窗口 30fps、地图 60fps |
| 刷新率切换 | 动态 60/90/120Hz | 改 DisplayDevice 的 refreshRate + 通知面板 |
| `setVsyncEnabled`（行 2248） | 按需开合 | 配合合成跳过 |

**知识点评述**：动态刷新率定制的核心矛盾是「**切刷新率的瞬间会闪一下**（面板重配）」。产品方案通常用「滞后切换」（连续 N 帧静止才降频）避免频繁切换闪烁——这是体验优化的关键细节。

### 2.4 显示面：多屏与虚拟显示

```cpp
// SurfaceFlinger.cpp（已核实行号）
// 行 3492：显示加入（多屏/热插拔的注册点）
void SurfaceFlinger::processDisplayAdded(const wp<IBinder>& displayToken, ...) { ... }
// 行 1421/1448/1563：mDisplays 遍历（多屏管理）
```

多屏三类实现：

| 方式 | 实现 | 典型产品 |
|---|---|---|
| 物理多屏（异显） | 每个物理屏一个 DisplayDevice，`processDisplayAdded` 注册 | 车机中控+仪表 |
| VirtualDisplay | `VirtualDisplay` 走同一合成管线，输出到 ImageReader/HDMI 编码 | 投屏、录屏 |
| 一屏多显 | 同一物理屏多个 Display（层分区 / 层重定向） | 分屏、画中画定制 |

**知识点评述**：**多屏异显与一屏多显的完整方案在 `sf/08_practice` 详讲**（含 DisplayAreaPolicy、层重定向、SurfaceControl 归属）。这里先记住：**一切显示都是 DisplayDevice，多屏只是「多注册一个」**。

### 2.5 缓冲面：槽数与 usage

| hook | 定制 | 说明 |
|---|---|---|
| `BufferQueueCore.cpp` 行 120（槽数） | 改默认槽数 | 慢消费者场景加槽防丢帧；低延迟场景减槽 |
| Gralloc usage | 加 `HWC_VIDEO` 等 | 让 buffer 能被硬件直通 |

**知识点评述**：缓冲面定制少但影响大——**乱改槽数会破坏三缓冲的延迟/平滑平衡**，通常不优先动，除非有明确测量支撑。

---

## 3. 执行流程（Mermaid 定制流程图）

### 3.1 定制需求落地的标准流程

```mermaid
flowchart TD
    R["产品需求"] --> C["归类到五个面向"]
    C --> H["选 hook 点"]
    H --> P["先做原型验证 最小改动"]
    P --> T["加开关 默认关 可回退"]
    T --> M["全量回归 功耗 延迟 兼容"]
    M -->|有副作用| C
    M -->|通过| S["合入 并配套调试手段 dumpsys 扩展"]
```

**知识点评述**：**「先原型、后开关、再回归」是定制的铁律**。直接改完合入是风险最高的做法——SF 任何改动都影响全系统显示，必须有开关（属性开关如 `sys.sf.xxx`）以便线上回退。

---

## 4. 实战 Top 10：市面上的 SurfaceFlinger 定制案例

> 说明：以下案例基于公开的厂商实践与 AOSP 机制推演，**定制思路与修改点**为主，具体平台源码行号需按各自版本核实。每个案例给出：背景 / 定制思路 / 修改内容 / 风险与注意。

### 案例 1：全局水印（安全合规类）

- **背景**：政企/金融设备要求所有界面带水印（员工号/时间/随机码），防止拍照泄露。
- **定制思路**：走「图层面-加层」——系统服务创建水印 `SurfaceControl`，`setLayer(Integer.MAX_VALUE)` 盖过所有窗口，动态刷新文字（时间/随机码）。**完整方案见 `sf/08_practice` 实战一；完整可照抄代码（AOSP 官方 Watermark 全文 + setup.conf 零代码启用 + 动态水印增强版）见 `sf/demos/01_watermark/全局水印完整Demo.md`。**
- **修改内容**：
  1. 系统服务侧：创建水印 SurfaceControl + 定时更新 buffer（每秒重绘文字）；
  2. 与「防截屏」配合：`setSecure` 标记（Secure layer）让截屏/录屏拿不到水印层内容（可选策略）；
  3. 触摸策略：水印层 `FLAG_NOT_TOUCHABLE`，避免拦截输入。
- **风险与注意**：水印层盖全屏会挡触摸；每帧重绘文字增加开销（可降频到 1fps 重绘）；多屏场景需每屏一个水印层。

### 案例 2：息屏显示 AOD（Always On Display）

- **背景**：三星/一加等 AOD：锁屏黑屏但显示时钟/通知图标，低功耗常显。
- **定制思路**：AOD 不是「普通 App 全屏」——它需要一个**独立的低功耗显示路径**：
  1. 专用 Display 状态（`POWER_MODE_ON` 但亮度极低/局部刷新）；
  2. 内容层独立（AOD 内容不进正常 UI 合成，或用 `DimLayer` 之外的特殊层）；
  3. 配合面板特性（LTPO 低频刷新）。
- **修改内容**：
  1. 显示管理：AOD 状态机的 Display power mode 定制；
  2. 图层管理：AOD 层与正常 UI 层切换（锁屏后合成只输出 AOD 层）；
  3. 刷新率：AOD 时降到 1-30Hz（`FrameRateOverrideMappings` 或面板低频）。
- **风险与注意**：AOD 的功耗关键在面板刷新率与合成频率，做得不好反而更耗电；局部刷新（LD）依赖面板驱动支持。

### 案例 3：动态刷新率（LTPO / 高刷管理）

- **背景**：旗舰机 1-120Hz 动态刷新：静止 1Hz、滑动 120Hz、视频 24/30Hz。
- **定制思路**：**帧率覆盖（FrameRateOverrideMappings）+ 滞后切换策略**——不是「画面变化就切」，而是「连续 N 帧无变化才降频」。
- **修改内容**：
  1. `Scheduler/FrameRateOverrideMappings.cpp`：按窗口/应用设置目标帧率映射；
  2. 滞后判定：统计静止帧数，超过阈值才切低刷新率；
  3. 面板通知：`DisplayDevice` 的刷新率变更通知驱动。
- **风险与注意**：切频瞬间面板会闪/黑一下；频繁切频更耗电——滞后策略与阈值调参是产品化关键。

### 案例 4：车机多屏异显（中控 + 仪表 + 副驾屏）

- **背景**：车机三屏异显：中控娱乐、仪表（转速/导航）、副驾（视频），内容完全独立。
- **定制思路**：走「显示面-多屏」——每块物理屏注册一个 DisplayDevice，各自有独立图层栈；中控与仪表内容分别归属不同 DisplayArea。**完整方案见 `sf/08_practice` 实战三。**
- **修改内容**：
  1. `processDisplayAdded`（行 3492）按 DisplayId 注册；
  2. DisplayAreaPolicy / 层重定向：把应用层归属到目标 Display；
  3. 各屏独立 `setVsyncEnabled` 与合成周期（仪表低刷、中控高刷）。
- **风险与注意**：多屏的锁、合成周期、触摸映射（`InputManager` 层）都要按屏划分；仪表屏的合成不能受中控卡顿影响（独立 DisplayDevice 独立合成）。

### 案例 5：单应用专属 Surface / 独占显示通道

- **背景**：某些特殊应用（导航、仪表、AR 头显）需要「独占」一块显示区域或绕过部分合成。
- **定制思路**：
  1. **区域独占**：给该应用一个高 Z-order 的 SurfaceControl + 指定位置尺寸（相当于系统级"置顶"）；
  2. **通道独占**：创建专用 `VirtualDisplay` 给该应用，其余应用走主屏（内容隔离）；
  3. **绕过合成**：若该层是纯视频层，走 Device 合成直通，不经过 GPU。
- **修改内容**：
  1. 系统服务：为指定包名创建专属 SurfaceControl/Display；
  2. 合成策略：该层标记 `HWC` 直通或最高优先级；
  3. 生命周期：应用启动/退出时创建/销毁通道。
- **风险与注意**：独占区域会遮挡其它应用；通道独占（VirtualDisplay）需处理触摸输入重定向；绕过合成要确认 HWC 能力。**完整方案见 `sf/08_practice` 实战二；完整可照抄代码（VirtualDisplay 通道独占 + 区域置顶两方案）见 `sf/demos/02_exclusive_surface/单应用专属SurfaceDemo.md`。**

### 案例 6：系统级录屏 / 投屏定制（VirtualDisplay）

- **背景**：系统录屏（高权限）、多屏投屏、儿童模式内容过滤。
- **定制思路**：VirtualDisplay 是「第二显示」，走同一合成管线，输出可指向 `ImageReader`（录屏）或编码器（投屏）。定制点在**内容控制**：哪些窗口能/不能进 VirtualDisplay。
- **修改内容**：
  1. `DisplayManager`/SF 创建 VirtualDisplay 的权限与层归属策略；
  2. **层重定向**：按包名把目标窗口重定向到 VirtualDisplay（或从其中排除）；
  3. Secure 层：DRM 内容不进录屏（`setSecure`）。
- **风险与注意**：内容过滤是安全敏感点（防绕过）；VirtualDisplay 尺寸/刷新率影响编码质量与功耗。

### 案例 7：安全显示（DRM / Secure layer / 防截屏）

- **背景**：视频 DRM（Netflix/银行 App）要求内容在「安全路径」显示，任何截屏/录屏/其它应用都拿不到画面。
- **定制思路**：**Secure layer**——`SurfaceControl.setSecure(true)` 的层标记为受保护：
  1. 截屏时 Secure 层内容被遮罩/跳过（`captureDisplay` 不采集 secure 层）；
  2. DRM 解密 buffer 只允许在受保护显示路径呈现。
- **修改内容**：
  1. SF 侧：secure 层在 `captureScreen`/`captureDisplay` 中被排除或输出黑/马赛克；
  2. 合成策略：secure 层强制走安全通道（HWC secure 或 GPU 安全渲染）；
  3. 与 DRM 解复用（MediaDrm/受保护 surface）配合。
- **风险与注意**：安全是个攻防博弈——需防「secure 层属性被 App 清除」「截屏绕过」；secure 层合成路径受限可能影响性能。

### 案例 8：灭屏省电（跳过合成 + 关 VSync）

- **背景**：设备灭屏后 SF 仍在合成（很多厂商有「灭屏后 CPU 占用高」的问题）。
- **定制思路**：**PowerMode OFF 时跳过合成、关闭 VSync**：
  1. `composite`（行 2630）入口判 `mPowerMode`，OFF 直接返回；
  2. `setVsyncEnabled(false)`（行 2248）停止 SF 侧 VSync 唤醒；
  3. 保留「轻量唤醒」能力（如防误触检测仍可开）。
- **修改内容**：
  1. SF：`onPowerModeChanged` 中联动 composite 跳过与 vsync 开关；
  2. 可选：灭屏后把 Layer 列表清空（仅保留必要的）。
- **风险与注意**：跳过合成后「亮屏瞬间」需要恢复，注意首帧延迟（可预先生成一帧）；不能影响 AOD（AOD 是特殊 power mode，需单独路径）。

### 案例 9：低功耗/性能模式切换（游戏、车载仪表）

- **背景**：游戏要「性能优先」（高帧率、低延迟），车载仪表要「功耗优先」（稳定低刷）。
- **定制思路**：**按场景切换合成策略与帧率**：
  1. 性能模式：允许更多层走 GPU（特效完整）、提高刷新率、缩短帧预算；
  2. 功耗模式：限制层数（合并）、强制低刷、跳过非必要合成。
- **修改内容**：
  1. SF：暴露 `setCompositionMode`（性能/均衡/功耗）接口；
  2. 合成策略：按模式调整 Client/Device 判定阈值与最大层数；
  3. VSync：按模式调整刷新率目标与 VSync 使能策略。
- **风险与注意**：模式切换瞬间的合成路径变化可能造成掉帧；功耗/性能是跷跷板，需要明确的策略文档。

### 案例 10：厂商级卡顿监控上报（FrameTimeline 扩展）

- **背景**：厂商要「线上知道哪类设备、哪个 App、哪个场景卡」，用于 OTA 前评估与舆情定位。
- **定制思路**：**扩展 FrameTimeline 数据**——除了本机 dumpsys，把分段统计（App 段/SF 段/HWC 段）按采样周期上报云端。
- **修改内容**：
  1. `FrameTimeline/FrameTimeline.cpp`：增加统计汇总接口（近 N 秒的 P50/P95/P99 帧耗时、janky 计数）；
  2. 上报通道：SF 进程经 `statsd`/厂商 Agent 上报；
  3. 维度：按包名、场景（滚屏/动画/启动）、屏幕（主屏/副屏）聚合。
- **风险与注意**：上报频率与数据量需控制（采样而非全量）；隐私合规（去标识化）；**这本质是「观测定制」，不改变行为，是风险最低的定制类型——建议作为团队第一个定制练手。**

---

## 5. 新手定制指引

### 第 1 步：先读懂 01-06，再谈定制
- **读什么**：`sf/01`（总览）、`sf/02`（全链路）、`sf/03`（VSync）。
- **为什么读**：定制是「在理解机制的基础上改」，没读懂就改等于盲改。
- **答案要点**：数据/控制两条链路、三阶段、两路 VSync——是理解任何 hook 点的基础。
- **自测**：改 Z-order 会影响数据链路吗？（不会，属性走控制链路。）

### 第 2 步：从「观测定制」入手
- **读什么**：案例 10 + `sf/06`。
- **为什么读**：观测类定制不改行为、风险最低，是练手首选。
- **答案要点**：FrameTimeline 扩展 + dumpsys 扩展。
- **自测**：观测定制为什么风险低？（不改行为，只加统计。）

### 第 3 步：做一次「加层」定制
- **读什么**：案例 1（水印）+ `sf/08_practice` 实战一。
- **为什么读**：加层是「图层面」最典型的范式，掌握它就能做 overlay/AOD 等多数需求。
- **答案要点**：SurfaceControl + Transaction.setLayer；注意触摸与 Z-order。
- **自测**：水印层要盖过一切该设多大 layer？（Integer.MAX_VALUE。）

### 第 4 步：动手验证
```bash
# 确认定制层生效（看新增 Layer）
adb shell dumpsys SurfaceFlinger --list | grep -i watermark
# 确认合成方式（定制层的 client/device）
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"
# 属性开关（推荐）
adb shell setprop sys.sf.watermark.enable true
```

---

## 6. 边界说明

### 深入分析（强耦合环节）
- **DisplayDevice 与多屏**：`mDisplays`（`SurfaceFlinger.cpp` 行 1421/1448/1563）的管理、`processDisplayAdded`（行 3492）是显示面定制的核心，但 Display HAL（HDMI/DP/LVDS 驱动）属驱动边界。
- **Secure/DRM 路径**：安全内容显示依赖 TEE/DRM 与显示安全路径（Secure Display），SF 只负责「secure 层不进非安全合成」，加密/解密在 MediaDrm/驱动侧。
- **面板刷新率切换**：`FrameRateOverrideMappings` 在 SF 侧，但面板实际切频与「切频闪烁」由驱动决定，SF 只能「请求」不能保证。

### 简要说明（弱相关）
- **Input 重定向**：多屏/专属显示场景的触摸输入归属由 `InputManager` 管理，不是 SF 职责，但定制必须配套。
- **DisplayManagerService 策略**：`DisplayAreaPolicy`（窗口归属哪个显示区域）在 `services/core/java/com/android/server/wm/`，与 SF 的 Layer 归属配合，定制多屏时两者都要改。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: SurfaceFlinger 深度定制"]
    L["图层管理 加层 改属性"]
    C["合成策略 跳过 强制方式"]
    V["VSync 调度 刷新率"]
    D["显示管理 多屏 VirtualDisplay"]
    B["缓冲管理 槽数 usage"]
    SELF --> L
    SELF --> C
    SELF --> V
    SELF --> D
    SELF --> B
    L -->|SurfaceControl Transaction| WMS["WMS 侧配合"]
    D -->|DisplayAreaPolicy| WMS
    D -->|DisplayDevice| HWC["HWC 驱动"]
    V -->|面板通知| DRV["显示驱动"]
```

### 7.2 关联模块清单

| 面向 | 核心 hook | 关键文件（相对 AOSP 根） | 典型定制 |
|---|---|---|---|
| 图层 | Layer 创建与属性 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`SurfaceControl.java` | 水印、overlay |
| 合成 | `composite` 行 2630、策略判定 | `.../surfaceflinger/SurfaceFlinger.cpp`、`CompositionEngine/` | 灭屏跳过、强制合成方式 |
| VSync | `setVsyncEnabled` 行 2248、`FrameRateOverrideMappings` | `.../surfaceflinger/Scheduler/` | 动态刷新率、AOD |
| 显示 | `processDisplayAdded` 行 3492、`mDisplays` | `.../surfaceflinger/SurfaceFlinger.cpp` | 多屏异显、VirtualDisplay |
| 缓冲 | `BufferQueueCore.cpp` 行 120 槽数、Gralloc usage | `frameworks/native/libs/gui/` | 慢消费者加槽 |
| 辅助 | 窗口归属策略 | `services/core/java/com/android/server/wm/DisplayAreaPolicy.java` | 多屏层归属 |

### 7.3 逐模块业务说明

**图层管理（加层范式）**：水印/overlay/专属层的载体。**业务边界：图层「存在与否、排第几」由这里决定，内容仍走 BufferQueue。**

**合成策略（跳过/强制范式）**：灭屏省电、低功耗模式。**业务边界：决定「合不合、怎么合」，不合时不能影响亮屏恢复。**

**VSync 调度（调频范式）**：动态刷新率、AOD 低频。**业务边界：SF 只能「请求」刷新率，面板实际切换在驱动。**

**显示管理（多屏范式）**：异显/一屏多显/VirtualDisplay。**业务边界：显示注册与层归属在 SF+WMS，触摸映射在 InputManager，要配套改。**

**缓冲管理（调参范式）**：槽数/usage。**业务边界：改动影响全局延迟与内存，必须测量驱动。**

**与其它专题的衔接**：定制依赖的机制见 `sf/01`~`sf/06`；实战方案见 `sf/08_practice`（水印/专属 Surface/多屏异显/一屏多显）。

---

## 8. 教学专家补充（核心要点）

### 8.1 定制前必问的五个问题

1. **需求属于哪个面向**？（图层/合成/VSync/显示/缓冲——用 1.4 选择器。）
2. **改动的最小范围是什么**？（能加层就不要改合成引擎。）
3. **有没有开关与回退**？（`sys.sf.xxx` 属性开关是标配。）
4. **功耗与延迟影响可测量吗**？（改前先采集基线数据。）
5. **多屏/多窗口场景会怎样**？（很多定制只在单屏测试通过，上真机多屏就崩。）

### 8.2 定制十大坑

1. 水印层挡触摸 / 2. AOD 反而更耗电 / 3. 切刷新率狂闪 / 4. 灭屏跳过合成后亮屏首帧延迟 / 5. 多屏共享一把锁互相卡 / 6. secure 层被绕过 / 7. 强制 Device 合成但硬件不支持 / 8. 槽数改坏三缓冲平滑 / 9. 定制没开关线上无法回退 / 10. 只在单屏验证。

### 8.3 调试命令（本基线真实可用）

```bash
# 定制层是否生效
adb shell dumpsys SurfaceFlinger --list
# 合成方式与层数
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"
# 多屏信息
adb shell dumpsys SurfaceFlinger | grep -iE "display|HWC"
adb shell dumpsys display
# 刷新率
adb shell dumpsys SurfaceFlinger | grep -i "refresh rate"
# 属性开关验证
adb shell getprop sys.sf.xxx
```

### 8.4 面试/汇报加分思路

- 讲定制方案时按「**需求归类 → hook 点 → 最小修改 → 开关回退 → 测量验证**」五段讲，比直接说「我改了什么」更有架构感。
- 被问「为什么改 SF 不改 App」→ 全局性 + 权限 + 杠杆最高。
- 被问「定制风险」→ 功耗/延迟/兼容 + 开关回退 + 多屏验证，是成熟工程师的回答。

### 8.5 与其它专题衔接

- 机制基础：`sf/01`~`sf/06`。
- 实战方案：`sf/08_practice`（全局水印 / 专属 Surface / 多屏异显 / 一屏多显）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
