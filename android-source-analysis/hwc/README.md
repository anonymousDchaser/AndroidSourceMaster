# HWC（Hardware Composer）全功能学习导航总览

> 导航：[总目录](../README.md) · [← 返回上一层](../README.md)

> 本目录是 Android 13 / TP1A（MTK 定制分支）HWC 子系统的源码分析。11 篇专题（8 篇机制/定制 + 故障树 + 版本演进 + 调试手册）从「HAL 接口长什么样」讲到「怎么在产品上做定制、怎么排障」，所有行号均由远端源码实测取得。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。
>
> 每个专题另附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」：三区定位 + 费曼 3 轮（讲给门外汉 / 讲给同事扛追问 / 讲给面试官并迁移）。

## 一、体系定位

HWC 是 SF 之下的**合成执行层**。一句话分清职责：

- **SF 决定「谁和谁合」**：拿到各 Layer 的 buffer 与属性，决定哪些给 HWC 硬件合、哪些必须 GPU 先合成。
- **HWC 决定「硬件能不能合、怎么呈现」**：按 plane 容量、格式、缩放比例、secure 属性给出 accept/reject，最终把图层直接送到 DPU。

```mermaid
graph TB
    A["App 进程: SurfaceControl 提交 buffer"] --> B["SF: CompositionEngine 合成决策"]
    B --> C["HWComposer: validateDisplay 能力校验"]
    C --> D["HwcHal: Composer AIDL 接口"]
    D --> E["厂商 Composer 实现"]
    E --> F["DPU 硬件合成"]
    F --> G["显示面板"]
    C --> H["GPU 客户端合成回退"]
    H --> B
```

### 三条主线

1. **能力协商**：`getDisplayCapabilities` / `getDisplayAttribute` / `getDisplayConfigs` —— SF 在动手之前先问硬件「你能做什么」。
2. **两阶段提交**：`validateDisplay` 预演（不改硬件状态）→ `presentDisplay` 落地（真正翻转）。被拒的层回退 GPU 合成。
3. **功耗协同**：VSync 开关、`setPowerMode`、帧率覆盖三者共同决定「亮着时多快刷、暗下来省多少电」。

## 二、推荐阅读顺序

### 路线 A：第一次接触 HWC（约 4 小时）

| 顺序 | 专题 | 读完应该能回答 |
|---|---|---|
| 1 | [01 体系架构与启动](01_architecture/HWC体系架构与启动.md) | HWC 在 SF 里挂在哪、什么时候初始化、`HWComposer` 与 `HwcHal` 什么关系 |
| 2 | [04 validate 与 present](04_validate_present/validate与present合成流程.md) | 一帧在 HWC 侧到底做了哪几步、change 列表怎么用 |
| 3 | [05 合成决策与 GPU 回退](05_composition_decision/合成决策与GPU回退.md) | 为什么我的层被踢去 GPU 合成 |

### 路线 B：要做产品定制（约 6 小时）

| 顺序 | 专题 | 读完应该能回答 |
|---|---|---|
| 1 | [02 ComposerHAL 与 AIDL](02_composer_hal/ComposerHAL与AIDL_HIDL.md) | A13 到底走 AIDL 还是 HIDL、接口怎么演进 |
| 2 | [03 Layer 与 Display 生命周期](03_layer_display/Layer与Display生命周期.md) | 热插拔时 Display 与 Layer 怎么建怎么销 |
| 3 | [06 FramebufferSurface 与 VirtualDisplay](06_virtual_display/FramebufferSurface与VirtualDisplay.md) | 虚拟屏、录屏、投屏的 buffer 从哪来 |
| 4 | [07 VSync 与电源管理](07_vsync_power/VSync与电源管理.md) | 息屏、AOD、双击亮屏时 HWC 在干什么 |
| 5 | [08 深度定制实战](08_customization/HWC深度定制实战.md) | 七个职责面上分别在哪里下钩子、怎么保证可回退 |

## 三、逐功能速查表

| # | 专题 | 核心类 / 文件 | 一句话说明 |
|---|---|---|---|
| 01 | [体系架构与启动](01_architecture/HWC体系架构与启动.md) | `HWComposer.cpp`、`HwcHal.cpp` | SF 启动时建 HWC 客户端、加载 composer 服务、注册热插拔回调 |
| 02 | [ComposerHAL 与 AIDL](02_composer_hal/ComposerHAL与AIDL_HIDL.md) | `ComposerHal.h`、`android.hardware.graphics.composer3` | 从 HIDL 2.x 到 AIDL 3 的接口差异与本基线实际形态 |
| 03 | [Layer 与 Display 生命周期](03_layer_display/Layer与Display生命周期.md) | `HWC2.cpp`、`DisplayDevice` | 显示设备与图层的创建、销毁、热插拔事件处理 |
| 04 | [validate 与 present](04_validate_present/validate与present合成流程.md) | `HWComposer::validateDisplay`、`presentAndGetReleaseFences` | 两阶段提交的完整时序与 change 列表语义 |
| 05 | [合成决策与 GPU 回退](05_composition_decision/合成决策与GPU回退.md) | `CompositionEngine`、`OutputLayer`、`OutputCompositionState` | plane 数、格式、缩放、blend 等约束如何导致回退 |
| 06 | [FramebufferSurface 与 VirtualDisplay](06_virtual_display/FramebufferSurface与VirtualDisplay.md) | `FramebufferSurface.cpp`、`DisplaySurface` | 虚拟屏与主屏的 buffer 差异、录屏投屏链路 |
| 07 | [VSync 与电源管理](07_vsync_power/VSync与电源管理.md) | `HWComposer`、`setPowerMode`、`VsyncConfiguration` | 刷新信号来源、DOZE 模式、低功耗状态迁移 |
| 08 | [深度定制实战](08_customization/HWC深度定制实战.md) | 多文件 | 七个职责面的 hook 点、属性开关与回退方案 |
| 09 | [故障树与排障手册](09_troubleshooting/HWC故障树与排障手册.md) | `ComposerHal.cpp`、`HWComposer.cpp`、`HWC2.cpp`、`OutputLayer.cpp` | HWC 起不来/validate 失败/present 超时/fence 泄漏/合成回退/黑屏/虚拟屏/热插拔/VSync/DOZE/crash |
| 10 | [版本演进与 Android 14-16 差异](10_version_diff/HWC版本演进与Android14-16差异.md) | Composer AIDL 3.x/4、HwcHal、FrameTargeter、ARR、HDR/secure | 14/15/16 变化、迁移影响与新版源码路径 |
| 11 | [HWC 调试手册](11_debugging/HWC调试手册.md) | `ComposerHal.cpp`、`HWComposer.cpp`、`HWC2.cpp` | dumpsys SurfaceFlinger/lshal/composer 日志/validate-present-fence |

## 四、定制专区（08 的落地指引）

[08 深度定制实战](08_customization/HWC深度定制实战.md) 按「合成决策、VSync 与电源、帧率与能力、热插拔、虚拟屏、secure、观测」七个职责面给出 10 个案例，每个案例都包含 hook 点定位、补丁形态、属性开关、验证命令四要素。

选择路径：

1. 先判断问题落在哪个职责面（是合不上、还是刷不快、还是亮不起来）。
2. 到 08 的对应小节看 hook 点，再到 01-07 的对应专题补机制。
3. 落地时优先用属性开关（`persist.sys.hwc.*`）包一层，保证可回退。

> 配套 Demo 已在 [`hwc/demos/`](demos/README.md) 全部落地：10 篇，每篇固定 10 章（场景需求、原生全景、能力边界、方案选型、完整实现、集成编译、验证方法、排错表、风险回退、延伸问答），含可照抄补丁与属性开关，合计 5093 行。

## 故障树与排障专区

[HWC 故障树与排障手册](09_troubleshooting/HWC故障树与排障手册.md)：按「SF 决策 → HWComposer → HwcHal/Composer → 厂商实现 → DPU/面板」五层定位 HWC 服务起不来、validate 失败、present 超时、fence 不 signal、全量 GPU 回退、黑屏/绿屏/花屏、虚拟屏、热插拔、VSync/帧率、DOZE 与 HWC crash。

## 源码陪读专区（独立读码路线）

> 每份陪读文档回答「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」，不重复专题正文。规范见 `_SPEC.md` 一.7。每篇均配 1 张全景时序图 + 每个 Stage 1 张局部时序图。

| 专题 | 陪读路线 | 专题 | 陪读路线 |
|---|---|---|---|
| 01 体系架构与启动 | [陪读](reading/01_architecture陪读.md) | 05 合成决策与回退 | [陪读](reading/05_composition_decision陪读.md) |
| 02 ComposerHAL | [陪读](reading/02_composer_hal陪读.md) | 06 虚拟屏 | [陪读](reading/06_virtual_display陪读.md) |
| 03 Layer 与 Display | [陪读](reading/03_layer_display陪读.md) | 07 VSync 与电源 | [陪读](reading/07_vsync_power陪读.md) |
| 04 validate 与 present | [陪读](reading/04_validate_present陪读.md) | 08 深度定制 | [陪读](reading/08_customization陪读.md) |

## 五、横切主题（把专题串起来的几条主线）

1. **能力查询先于一切**：任何合成动作之前都有一次能力查询（`getDisplayCapabilities` / `getDisplayAttribute`）。读代码时先找「谁问的、问到了什么」，再看后面的判断。
2. **change 列表是回退的依据**：`validateDisplay` 输出的 composition change 决定哪些层要从 DEVICE 降为 CLIENT。所有「我的层被 GPU 合成了」的问题最终都落在这张表上。
3. **Fence 串起整条管线**：`presentOrFailed` 返回的 present fence 与 release fence 是从 HWC 反推 SF 调度的时间锚点，也是定位「掉帧在哪一段」的关键。
4. **电源模式驱动刷新策略**：`setPowerMode` 不是单纯的省电开关，它同时改变 VSync 是否有效、帧率上限、以及是否允许 DOZE 合成。
5. **厂商定制集中在三处**：HAL 实现（`hardware/` 下厂商目录）、SF 内的 `MTK_*` 宏分支、以及显示驱动。读定制问题时先区分「是 SF 决策错了」还是「HAL 拒绝了」。

## 六、本基线差异（与网文 / 社区 AOSP 不一致处）

1. **Composer 接口版本**：A13 起主推 AIDL `android.hardware.graphics.composer3`，但本基线同时保留 HIDL 路径用于兼容；判断实际走哪条要看 `HwcHal` 的初始化分支，不能想当然。
2. **帧循环位置**：`SurfaceFlinger::onMessageRefresh` 在本基线被 `MTK_SF_MSYNC` 宏包裹，真正的刷新入口在 `Scheduler/MessageQueue.cpp` 的 `handleMessage` → `commit` → `composite`。
3. **虚拟屏类型**：`VirtualDisplaySurface` 的 `OutputRank` 在本基线不存在，真实枚举是 `DisplaySurface.h` 的 `CompositionType`（Gpu / Hwc / Mixed）。
4. **调试接口**：`dumpsys SurfaceFlinger --layer` 在本基线不可用，改用 `dumpsys SurfaceFlinger` 的 layer 段落。

## 七、目录结构

```
hwc/
├── README.md                         本文件
├── 01_architecture/                  体系架构与启动
├── 02_composer_hal/                  ComposerHAL 与 AIDL/HIDL
├── 03_layer_display/                 Layer 与 Display 生命周期
├── 04_validate_present/              validate 与 present
├── 05_composition_decision/          合成决策与 GPU 回退
├── 06_virtual_display/               FramebufferSurface 与 VirtualDisplay
├── 07_vsync_power/                   VSync 与电源管理
├── 08_customization/                 深度定制实战
├── 09_troubleshooting/               故障树与排障
├── reading/                          8 篇源码陪读
└── demos/                            10 篇可照抄 Demo（每篇 10 章）
    ├── 01_force_client/              强制 Client 合成开关
    ├── 02_virtual_display_gpu/       虚拟屏强制 GPU 路径
    ├── 03_vsync_period_override/     VSync 周期覆盖
    ├── 04_hotplug_filter/            热插拔拦截
    ├── 05_plane_debug/               plane 回退观测
    ├── 06_secure_whitelist/          secure 显示白名单
    ├── 07_layer_sampling/            layer 采样日志
    ├── 08_powerhint_scene/           PowerHint 场景白名单
    ├── 09_refresh_whitelist/         帧率 config 白名单
    └── 10_doze_override/             DOZE 能力覆盖
```

## 八、与其它体系的衔接

| 上游 / 下游 | 关系 | 去哪看 |
|---|---|---|
| SurfaceFlinger | HWC 的调用方，合成计划的制定者 | `sf/` 系列，尤其 `sf/05_composition`、`sf/07_customization` |
| WMS | 决定窗口层级与可见性，间接决定 Layer 列表 | `wms/` 系列，尤其 `wms/07_surface_lifecycle` |
| DisplayManager | 显示设备管理与热插拔的上层入口 | `sf/` 与 `hwc/03` |
| 端到端链路 | 从点击到上屏的完整一段 | [`cross_module/startActivity到首帧上屏`](../cross_module/01_startactivity_to_firstframe/从startActivity到首帧上屏.md) |

> 深度案例：10 个从发现、取证（WinScope/Systrace/Perfetto/dumpsys）到修复的完整故障复盘见 [perf_debug 深度案例库](../perf_debug/06_deep_cases/README.md)。
