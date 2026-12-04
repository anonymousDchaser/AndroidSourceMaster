# Android 系统源码深度分析（Android 13 / TP1A · MTK 定制分支）

> 一套面向**可落地**的 Framework 源码分析库：每个专题都给真实行号、可照抄代码、验证命令与排错表，而不是概念复述。
>
> 源码基线：远端 `/home/ssd4/laizhenxin/yb103/`，等价本地 `Z://yb103//`。所有行号由 `ssh yb103` 实测 `grep -n` / `sed -n` 取得，标注为「相对 AOSP 根路径 + 行号区间」。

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

## 三、目录速查

| 目录 | 篇数 | 行数 | 内容 | 入口 |
|---|---|---|---|---|
| `ams/` | 38 | 18,850 | Activity/Service/广播/Provider/进程/内存/ANR/多用户/冻结/退出追踪 + 10 篇定制 Demo + 13 篇源码陪读 | [ams/README](ams/README.md) |
| `wms/` | 38 | 19,230 | 启动/窗口添加/层级树/多屏/动画/焦点/Surface 生命周期/系统窗口/拖拽/全局锁/投屏安全 + 10 篇 Demo + 13 篇陪读 | [wms/README](wms/README.md) |
| `ims/` | 34 | 18,229 | 启动/EventHub/Reader/Dispatcher/焦点/Channel/应用侧接收/ANR/注入映射/延迟 + 10 篇 Demo + 11 篇陪读 | [ims/README](ims/README.md) |
| `sf/` | 28 | 12,603 | 总览/一帧旅程/VSync/BufferQueue/合成策略/性能 + 10 篇 Demo + 8 篇陪读 | [sf/README](sf/README.md) |
| `hwc/` | 20 | 10,167 | 架构/ComposerHAL/Layer 与 Display/validate 与 present/合成决策/虚拟屏/VSync 电源/定制实战 + 10 篇 Demo | [hwc/README](hwc/README.md) |
| `cross_module/` | 1 | 1,184 | startActivity 到首帧上屏的端到端链路 | [正文](cross_module/01_startactivity_to_firstframe/从startActivity到首帧上屏.md) |

合计 **161 篇 / 80,549 行**（含本 README 与 `_SPEC.md`）。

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

## 五、文档规范（写新文档前先看）

所有文档遵循 [`_SPEC.md`](_SPEC.md)，核心几条：

1. **代码片段**必须有首行注释标注「文件路径 + 行号区间」，且行号真实可核。
2. **Demo 文档**固定 10 章：场景与需求、AOSP 原生实现全景、原生能力边界、方案选型、完整实现、集成编译、验证方法、排错表、风险回退、延伸问答。
3. **Mermaid 图**的节点与 participant 标签禁止出现 `( ) [ ] { } < > ; #` 与引号、反引号。
4. **换行符**统一 CRLF，禁止污染。
5. **本基线差异**：凡与社区 AOSP 不一致处必须显式标注。

## 六、生成 HTML 阅读版

```bash
# 在 android-source-analysis 目录下
python build_html.py
```

脚本会把每个 `.md` 转成同名 `.html`：Markdown 内嵌为 JS 字符串，客户端用 marked.js 渲染，`mermaid` 代码块自动转成图形。无网络时降级为原文展示。

## 七、当前完成度

| 项 | 状态 |
|---|---|
| 五大体系专题（01-13） | ✅ 全部完成 |
| 四大体系定制 Demo（AMS/WMS/IMS/SF 各 10 篇） | ✅ 全部完成，每篇 550-1000 行 |
| 源码陪读（AMS 13 / WMS 13 / IMS 11 / SF 8） | ✅ 全部完成 |
| 跨模块端到端链路 | ✅ 完成 |
| HWC 配套 Demo（10 篇） | ✅ 全部完成，每篇 462-596 行 |
| 行号纠偏核验 | AMS 修正 17 处；WMS / IMS / SF 抽查无实质偏差 |

## 八、使用建议

1. **先读 README 再读正文**：每个体系的 README 有功能地图、阅读顺序、速查表，比直接翻目录高效。
2. **陪读文档配合专题用**：专题讲「是什么」，陪读讲「下一步打开哪个文件、看哪几行、怎么自测」。
3. **遇到行号对不上**：先确认基线版本（TP1A / MTK 分支），社区版 AOSP 会有偏移；本库行号只对本基线负责。
4. **定制前先找属性开关**：所有定制方案都设计了 `persist.sys.*` 开关，改之前先确认能关掉。
