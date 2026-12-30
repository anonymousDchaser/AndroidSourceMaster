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

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把十个案例再列一遍，而是把「看过定制案例」变成「拿到新需求能自己归类、选 hook、控风险」。先用 ZPD 找到自己缺哪块脚手架，再用费曼三轮：第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到没见过的需求。每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | SF 管合成、WMS 管窗口；应用层无法改系统合成；开关与回退的重要性 | 不看本文能说出「为什么全局效果必须改系统层」 | 答不出先补 1.2 的 5 个 Why |
| 最近发展区（借力可学会） | 定制的五个面向（图层/合成/VSync/显示/缓冲）、三种范式（加层/改属性/调策略）、各面的 hook 点、定制落地流程（归类→hook→原型→开关→回归）、十大案例的归类、五个必问与十个坑 | 借助 1.4 切入点地图，能把一个需求落到某个面与某个 hook（如行 2630 / 2248 / 3492 / 120） | 先看 1.4 → 合上文档把三个案例归到面向与范式 → 只卡壳处回看 2.x 与第 4 章案例 |
| 超出当前区（暂不要求） | Display HAL 驱动（HDMI/DP/LVDS）、TEE/DRM 加密解密、面板切频时的驱动闪烁行为、InputManager 输入重定向实现 | 知道它们属 HAL/驱动/TEE/InputManager 边界即可 | 读第 6 章边界说明；需要时看 `sf/08_practice`、`sf/09_troubleshooting` |

**先行组织者（读前 30 秒）**：把定制想成「给一栋大楼加改造」——先确定要改哪套系统（五个面：加房间/改布局、决定怎么装修、调作息时间、开新楼、改仓库规格），再决定用「新建一间（加层）」「改现有房间属性（改属性）」「改管理制度（调策略）」哪种做法；动工前先做小样、装一个可随时关掉的开关，完工前还要测能耗、延迟和其它楼的兼容性。

**本专题 3 个代码锚点（记住这 3 处，定制就有落点）**：
1. 图层与合成入口：`SurfaceControl.java` 行 105 起 native 方法配合 `Transaction.setLayer` 加层/改属性；`SurfaceFlinger.cpp` 行 2630 的 `composite` 与行 2248 的 `setVsyncEnabled` 是灭屏跳过/省电的 hook。
2. 显示与多屏入口：`SurfaceFlinger.cpp` 行 3492 的 `processDisplayAdded`、行 1421/1448/1563 的 `mDisplays` 遍历；注意开头校正：定制 hook 不要按 `onMessageRefresh` 旧行号找，真正调度入口在 `Scheduler/MessageQueue.cpp` 行 51-61。
3. 缓冲与观测入口：`BufferQueueCore.cpp` 行 120 的槽数、Gralloc usage；`FrameTimeline/FrameTimeline.cpp` 用于案例 10 的观测定制；验证用 `dumpsys SurfaceFlinger --list` 与 `setprop sys.sf.watermark.enable`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借切入点地图起步）**：不用 hook、SurfaceControl、FrameTimeline 这些词，把「为什么给手机系统做显示定制要这样下手」讲明白。

**我的 30 秒人话版**：
> 手机里所有画面最后都会汇到一个专门拼图的地方，再交给屏幕。有些需求光改某个 App 做不到，比如所有界面都要带水印、转场时全局统一效果、锁屏后还要常亮显示时钟、产品要三块屏各显示各的——这些只能在这个拼图的系统层做。做法的套路很固定：先看需求属于哪一块（多管一个图层、决定拼不拼、调节拍、管屏幕、改缓冲），再找对应的入口；能用「新加一层」解决的就别去改拼图算法；动手前先做小样，加一个可以随时关掉的开关，最后回归测试耗电、延迟和多屏兼容，别影响其它功能。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「新加一层」具体怎么加、怎么盖过一切 | 2.1 节两条路径：Java/WMS 路径 `SurfaceControl.java` 行 105 起 + `Transaction.setLayer/setPosition/setBuffer`；SF 内部路径在 `processDisplayAdded` 行 3492 构造固定 Layer；`setLayer(Integer.MAX_VALUE)` 是「盖过一切」惯用法 | 动态层走系统服务创建 SurfaceControl 提交 Transaction，静态层在 SF 初始化/加屏时构造；盖全屏要注意触摸拦截 |
| 「决定拼不拼」在哪改 | `composite` 行 2630 入口可判 `mPowerMode` 跳过，配合 `setVsyncEnabled` 行 2248 关 VSync（2.2 节、案例 8） | 灭屏省电的常见定制就是在 composite 入口短路并关掉 VSync 唤醒 |
| 「加开关」为什么是铁律 | 3.1 节流程：先原型、后开关、再回归；8.1 第 3 条与 8.2 第 9 坑都强调属性开关如 `sys.sf.watermark.enable` 以便线上回退 | SF 改动影响全系统显示，必须有可关可退的开关 |

**本轮过关标准**：合上文档，能用「五套系统 + 三种做法 + 小样/开关/回归」讲清定制的方法论，并把水印、灭屏省电、多屏异显归到正确的面向。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出本专题最容易踩的坑。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：需求是「灭屏后 CPU 占用还高」，你会改哪里？为什么不能只关 VSync？
   - **答**：走合成策略面——在 `composite`（行 2630）入口判 `mPowerMode`，OFF 直接返回跳过合成，同时 `setVsyncEnabled(false)`（行 2248）停止唤醒；还要注意亮屏恢复的首帧延迟（案例 8 风险）以及不要影响 AOD 这条特殊路径。
   - **源码证据**：2.2 节表格、案例 8、8.2 第 4 坑。
2. **追问**：动态刷新率定制为什么强调「滞后切换」？
   - **答**：切刷新率瞬间面板要重配会闪/黑一下，频繁切频更耗电；产品方案是连续 N 帧静止才降频（滞后判定），配合 `FrameRateOverrideMappings`（`Scheduler/` 目录已核实）按窗口设目标帧率，SF 只能请求刷新率，面板实际切换在驱动。
   - **源码证据**：2.3 节知识点评述、案例 3、7.3 节 VSync 调度段、8.2 第 3 坑。
3. **追问**：为什么说「观测定制」（案例 10）是第一个练手首选？改 FrameTimeline 有风险吗？
   - **答**：它只加统计与上报（`FrameTimeline/FrameTimeline.cpp` 扩展、dumpsys 扩展），不改变合成行为，风险最低；但仍要控制采样频率与数据量、注意隐私合规（去标识化）。
   - **源码证据**：案例 10、第 5 章第 2 步、8.1 第 2 条。
4. **追问**：在 `onMessageRefresh` 里加层/改合成，本基线能找到吗？
   - **答**：找不到。本基线 `SurfaceFlinger.cpp:2706-2721` 是 `#ifdef MTK_SF_MSYNC` 厂商钩子，不是 AOSP 同名的 `SurfaceFlinger::onMessageRefresh`；真正调度入口在 `Scheduler/MessageQueue.cpp` 行 51-61，定制 hook 要以方法名为检索锚点而非旧行号。
   - **源码证据**：开头本基线校正、案例 4/8 的行号引用。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「加个全屏水印层就行」→ 忽略触摸拦截，盖全屏的层可能吃掉触摸，需 `FLAG_NOT_TOUCHABLE` 或边角位置（2.1 节点评、8.2 第 1 坑）。
- **反例 2**：「能改合成路径就优先改合成引擎」→ 违背最小改动原则，能加层就不改引擎（8.1 第 2 问）。
- **反例 3**：「强制 Device 合成更省电，那就强制」→ 硬件可能不支持，8.2 第 7 坑明确列出「强制 Device 合成但硬件不支持」。
- **反例 4**：「单屏验证通过就能合入」→ 多屏/多窗口场景常出问题，8.2 第 10 坑「只在单屏验证」。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 拿到需求说不出属于五个面向中的哪一个、用哪种范式 → 回看 1.4 地图与 1.3。
2. 把图层加层与修改合成策略混为一谈，说不出各自 hook → 回看 2.1/2.2 与 7.2 表格。
3. 讲方案时没有「开关回退 + 回归测量」两段 → 回看第 3 章、8.1 五个必问、8.2 十个坑。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘五面三范式图」讲清深度定制方法论，并能把「归类 → 选 hook → 最小改动 → 开关回退 → 测量验证」迁移到没见过的需求。

**三句话压缩版**：
1. **是什么**：SF 定制是在图层、合成、VSync、显示、缓冲五个面向上找 hook，用加层、改属性、调策略三种范式注入产品逻辑。
2. **怎么走**：需求归类到面向（如灭屏→合成面行 2630/2248；水印→图层面 `SurfaceControl.java` 行 105 + `Transaction.setLayer`；多屏→显示面 `processDisplayAdded` 行 3492）→ 最小改动原型 → 加 `sys.sf.watermark.enable` 开关可回退 → 功耗/延迟/多屏回归 → 配套 `dumpsys SurfaceFlinger --list` 验证。
3. **为什么/边界**：改 SF 是因为全局性、权限与最高杠杆；风险是功耗/延迟/兼容，所以强调开关与多屏验证；Display HAL、TEE/DRM、面板切频闪烁、InputManager 输入重定向属边界；`onMessageRefresh` 旧行号在本基线是厂商钩子，以方法名检索为准。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画五个方框：图层/合成/VSync/显示/缓冲，每个框写一个 hook：图层→`SurfaceControl 105` + `setLayer`；合成→`composite 2630` + `setVsyncEnabled 2248`；VSync→`FrameRateOverrideMappings`；显示→`processDisplayAdded 3492`、`mDisplays 1421/1448/1563`；缓冲→`BufferQueueCore 120`；下方画一条流程线：归类 → 选 hook → 原型 → 开关 `sys.sf.watermark.enable` → 回归（功耗/延迟/多屏）→ 合入。

**迁移题（换场景仍用同一框架）**：
- 问题：产品要求「导航应用启动后独占仪表屏显示，且其它应用无法截取其画面」，请用本文框架给出方案骨架。
- 参考思路：属于显示面 + 图层面组合——用 `VirtualDisplay`/专属 Display 通道隔离（案例 5、6），层归属配合 `DisplayAreaPolicy`；安全用 `setSecure(true)`（案例 7）防截屏；生命周期在应用启动/退出时创建/销毁通道；注意触摸输入重定向与开关回退；验证用 `dumpsys SurfaceFlinger --list` 与 `dumpsys display`。
- **参考思路的正确性提示**：`DisplayAreaPolicy` 在 `services/core/java/com/android/server/wm/DisplayAreaPolicy.java` 属 WMS 侧，输入重定向属 InputManager 边界（第 6 章）；具体代码需结合 `sf/08_practice` 实战二/三与目标版本核实。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出五面三范式图并标出 2630 / 2248 / 3492 / 120 / 105 五个锚点，各配一个案例。
2. 任选一个案例，用「需求归类 → hook 点 → 最小修改 → 开关回退 → 测量验证」五段讲出来。
3. 给定「灭屏后 CPU 占用高」，说出改动点、配套动作、风险与验证命令。

**回到原文补课路径**：
- 方法论与地图：重读 1.3-1.4、第 3 章、8.1。
- 五个面向 hook：重读 2.1-2.5、7.2 表格。
- 案例与坑：按需重读第 4 章案例 1/3/8/10 与 8.2；实战见 `sf/08_practice`，排障见 `sf/09_troubleshooting`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
