# Android 系统源码深度分析（Android 13 / TP1A · MTK 定制分支）

> 一套面向**可落地**的 Framework 源码分析库：每个专题都给真实行号、可照抄代码、验证命令与排错表，而不是概念复述。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。所有行号由远端源码实测 `grep -n` / `sed -n` 取得，标注为「相对 AOSP 根路径 + 行号区间」。

## 一、这个库解决什么问题

网上的 Framework 文章有两个通病：**行号对不上本基线**、**讲完原理不告诉你代码往哪加**。本库针对这两点：

1. **行号可核**：每个代码片段首行标注文件路径与行号区间，可直接 `sed -n` 复核。
2. **改动可落地**：定制类内容给出补丁形态、属性开关（保证可回退）、编译命令、验证命令、排错表。
3. **差异可辨**：每篇都有「本基线差异」小节，明确写出与社区 AOSP 不一致的地方（MTK 分支改动、接口迁移、已废弃 API）。

## 二、知识体系地图

```mermaid
graph LR
    APP["应用进程 Activity"] --> AMS["AMS 进程与生命周期"]
    APP --> WMS["WMS 窗口管理"]
    APP --> CAM["Camera 与 AVB 接入"]
    CAM --> CS["cameraserver 与 Camera HAL"]
    APP --> PKMS["PKMS 包与权限"]
    PKMS --> INST["安装 扫描 与 Settings"]
    BOOT["Boot: init Zygote SystemServer"] --> APP
    BOOT --> PKMS
    BINDER["Binder"] -.-> BOOT
    HANDLER["Handler"] -.-> APP
    WMS --> IMS["IMS 输入分发"]
    IMS --> APP
    WMS --> SF["SurfaceFlinger 合成"]
    SF --> HWC["HWC 硬件合成"]
    HWC --> PANEL["显示面板"]
    AMS --> CROSS["跨模块端到端链路"]
    WMS --> CROSS
    SF --> CROSS
```

一条点击事件穿过五个体系：**IMS 收事件 → WMS 定窗口 → App 处理 → SF 合成 → HWC 上屏**。`cross_module/` 就是把这五段串成一条完整链路。

Camera 是另一条独立链路：**App Camera2/NDK → cameraserver → CameraProviderManager → Camera HAL → sensor/ISP 或 AVB 协议栈**，见 `camera/`。

PKMS 是包与权限的权威：**SystemServer → PKMS 扫描/解析 → Settings packages.xml → 权限/Intent/签名查询 → 安装/更新/卸载/dexopt**，见 `pkm/`。

Boot 是整条启动链的地基：**init → ServiceManager → Zygote → SystemServer → AMS/PKMS/SF → Launcher**；Binder 与 Handler 是跨进程与消息循环的两块基石，见 `boot/`。

## 三、目录速查

| 目录 | 篇数 | 行数 | 内容 | 入口 |
|---|---|---|---|---|
| `ams/` | 41 | 20,869 | Activity/Service/广播/Provider/进程/内存/ANR/多用户/冻结/退出追踪 + 10 篇定制 Demo + 13 篇源码陪读 | [ams/README](ams/README.md) |
| `wms/` | 41 | 21,057 | 启动/窗口添加/层级树/多屏/动画/焦点/Surface 生命周期/系统窗口/拖拽/全局锁/投屏安全 + 10 篇 Demo + 13 篇陪读 | [wms/README](wms/README.md) |
| `ims/` | 37 | 20,033 | 启动/EventHub/Reader/Dispatcher/焦点/Channel/应用侧接收/ANR/注入映射/延迟 + 10 篇 Demo + 11 篇陪读 | [ims/README](ims/README.md) |
| `sf/` | 32 | 14,955 | 总览/一帧旅程/VSync/BufferQueue/合成策略/性能 + 10 篇 Demo + 8 篇陪读 | [sf/README](sf/README.md) |
| `hwc/` | 31 | 13,183 | 架构/ComposerHAL/Layer 与 Display/validate 与 present/合成决策/虚拟屏/VSync 电源/定制实战 + 10 篇 Demo | [hwc/README](hwc/README.md) |
| `camera/` | 50 | 25,293 | 架构/Camera2/CameraService/HAL/NDK/AVB 车载接入/数据流/CPU 优化/定制与并发/手机影像/HAL Buffer/bring-up/安全/高级会话/故障树/术语 + 16 篇 Demo + 8 篇陪读 | [camera/README](camera/README.md) |
| `boot/` | 28 | 9,904 | init/ServiceManager/Zygote/SystemServer/Binder/Handler/开机优化/启动排障/启动定制 + 6 篇 Demo + 7 篇陪读 | [boot/README](boot/README.md) |
| `pkm/` | 39 | 14,831 | 架构/安装/扫描/解析/Settings/权限/Intent/签名/更新多用户/dexopt/APEX/split/Overlay/故障树/UID-SELinux/增量暂存 + 10 篇 Demo + 8 篇陪读 | [pkm/README](pkm/README.md) |
| `perf_debug/` | 17 | 8,139 | 动效打断/WinScope/Systrace/Perfetto/10 个深度故障案例/名词表 | [perf_debug/README](perf_debug/README.md) |
| `cross_module/` | 1 | 1,184 | startActivity 到首帧上屏的端到端链路 | [正文](cross_module/01_startactivity_to_firstframe/从startActivity到首帧上屏.md) |

合计 **319 篇 / 149,786 行**（含本 README 与 `_SPEC.md`）。

> 每个体系另有「Android 14/15/16 版本演进与差异」专题，给出新版变化、优点/代价、对定制与排障的影响，以及新版 AOSP 路径与版本 tag；新版内容基于公开 AOSP/官方文档，非 Android 13 基线实测，行号需在对应版本复核。

## 四、三条学习路线

### 路线一：新手打基础（每体系先读 3 篇）

按「启动 → 核心机制 → 一次完整流程」的顺序，先把骨架立起来：

| 体系 | 第 1 篇 | 第 2 篇 | 第 3 篇 |
|---|---|---|---|
| AMS | 01 启动流程 | 02 Activity 生命周期 | 06 进程管理 |
| WMS | 01 启动与体系结构 | 03 WindowState 与层级树 | 02 窗口添加 |
| IMS | 01 启动与体系结构 | 04 InputDispatcher 分发 | 07 应用侧接收 |
| SF | 01 SurfaceFlinger 总览 | 02 一帧的完整旅程 | 05 合成策略 |
| HWC | 01 体系架构与启动 | 04 validate 与 present | 05 合成决策 |
| Camera | 01 架构与启动 | 02 Camera2 接入 | 07 数据流与 Buffer |
| PKMS | 01 架构与启动 | 03 开机扫描 | 02 APK 安装流程 |
| Boot | 01 启动链路总览 | 04 Zygote | 05 SystemServer |

### 路线二：面试突击

每个体系的专题都带「大厂面试题 Top 10 与源码级答案」小节，直接读每篇的第 4 节。跨体系题看 `cross_module/`。

### 路线三：产品定制

先用各体系的「深度定制实战」定位职责面，再回到对应机制专题补细节，最后去 `demos/` 抄代码：

| 体系 | 定制专题 | 配套 Demo |
|---|---|---|
| AMS | `13_customization` | `ams/demos/` 10 篇 ✅ |
| WMS | `13_customization` | `wms/demos/` 10 篇 ✅ |
| IMS | `11_customization` | `ims/demos/` 10 篇 ✅ |
| SF | `07_customization` | `sf/demos/` 10 篇 ✅ |
| HWC | `08_customization` | `hwc/demos/` 10 篇 ✅ |
| Camera | `09_customization` | `camera/demos/` 16 篇 ✅（含 2 篇专项 + 4 篇手机影像） |
| PKMS | 无独立定制专题 | `pkm/demos/` 10 篇 ✅ |
| Boot | `08_customization` | `boot/demos/` 6 篇 ✅ |

## 五、文档规范（写新文档前先看）

所有文档遵循 [`_SPEC.md`](_SPEC.md)，核心几条：

1. **代码片段**必须有首行注释标注「文件路径 + 行号区间」，且行号真实可核。
2. **Demo 文档**固定 10 章：场景与需求、AOSP 原生实现全景、原生能力边界、方案选型、完整实现、集成编译、验证方法、排错表、风险回退、延伸问答。
3. **Mermaid 图**的节点与 participant 标签禁止出现 `( ) [ ] { } < > ; #` 与引号、反引号。
4. **换行符**统一 LF，禁止污染。
5. **本基线差异**：凡与社区 AOSP 不一致处必须显式标注。
6. **学习法章节**：每个编号专题在 1–8 章之后固定附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」（三区定位 + 3 轮费曼：门外汉 / 同事 / 面试官，含卡壳点、追问、反例、迁移与通关自测），详见 [`_SPEC.md`](_SPEC.md) 一.8。

## 六、生成 HTML 阅读版

```bash
# 在 android-source-analysis 目录下
python build_html.py
```

脚本会把每个 `.md` 转成同名 `.html`：Markdown 内嵌为 JS 字符串，客户端用 marked.js 渲染，`mermaid` 代码块自动转成图形。无网络时降级为原文展示。

## 七、当前完成度

| 项 | 状态 |
|---|---|
| 八大体系专题（各体系从 01 起） | ✅ 全部完成 |
| 四大体系定制 Demo（AMS/WMS/IMS/SF 各 10 篇） | ✅ 全部完成，每篇 550-1000 行 |
| 源码陪读（AMS 13 / WMS 13 / IMS 11 / SF 8） | ✅ 全部完成 |
| 跨模块端到端链路 | ✅ 完成 |
| HWC 配套 Demo（10 篇） | ✅ 全部完成，每篇 462-596 行 |
| Camera 专题（21 篇） | ✅ 全部完成，每篇 450-723 行 |
| Camera Demo（16 篇） | ✅ 全部完成，含 CPU 优化、绕过 Camera2 两篇专项与水印、滤镜、LUT、美颜四篇手机影像 Demo |
| Camera 源码陪读（8 篇） | ✅ 全部完成 |
| AMS/WMS/IMS/SF/HWC 故障树（各 1 篇） | ✅ 全部完成 |
| HWC 源码陪读（8 篇） | ✅ 全部完成 |
| Boot 专题（10 篇） | ✅ 全部完成 |
| Boot Demo（6 篇） | ✅ 全部完成 |
| Boot 源码陪读（7 篇） | ✅ 全部完成 |
| 8 体系版本演进（Android 14-16） | ✅ 全部完成 |
| PKMS 专题（16 篇） | ✅ 全部完成，每篇 450-622 行 |
| PKMS Demo（10 篇） | ✅ 全部完成 |
| PKMS 源码陪读（8 篇） | ✅ 全部完成 |
| 行号纠偏核验 | AMS 修正 17 处；WMS / IMS / SF 抽查无实质偏差 |

## 八、使用建议

1. **先读 README 再读正文**：每个体系的 README 有功能地图、阅读顺序、速查表，比直接翻目录高效。
2. **陪读文档配合专题用**：专题讲「是什么」，陪读讲「下一步打开哪个文件、看哪几行、怎么自测」。每篇陪读先看 Stage 1 之前的**全景时序图**建立全局，再按每个 Stage 的**局部时序图**对照源码逐段读。
3. **遇到行号对不上**：先确认基线版本（TP1A / MTK 分支），社区版 AOSP 会有偏移；本库行号只对本基线负责。
4. **定制前先找属性开关**：所有定制方案都设计了 `persist.sys.*` 开关，改之前先确认能关掉。
5. **用第 9 章检验是否真学会**：每个专题读完 1–8 章后，用第 9 章的 ZPD 三区判断自己缺哪块脚手架，再做 3 轮费曼（讲给门外汉 → 讲给同事 → 讲给面试官）；卡壳点按图索骥回到对应章节与行号，能独立讲清「三句话 + 手绘板书 + 通关自测」才算过关。
