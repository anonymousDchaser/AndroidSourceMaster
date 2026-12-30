# AndroidSourceMaster · Android 源码深度分析

一套**能照着改**的 Android Framework 源码笔记。基线是 Android 13（TP1A，MTK 定制分支），覆盖 Boot、AMS、WMS、IMS、SurfaceFlinger、HWC、Camera、PKMS 八大体系，外加性能调试（WinScope / Systrace / Perfetto / 10 个深度故障案例）与一条从 `startActivity` 到首帧上屏的跨模块链路。共 319 篇文档、约 15.0 万行。

网上不少 Framework 文章有两个通病：行号跟自己手上的代码对不上，讲完原理也不告诉你代码到底往哪加。这套笔记就是冲着这两点写的：

- 每段代码标注「相对 AOSP 根路径 + 行号区间」，可以直接 `sed -n` 当场核对。
- 定制类内容给出补丁形态、`persist.sys.*` 属性开关、编译命令、验证命令和排错表，改完还能退回去。
- 每篇都有「本基线差异」，写清楚 MTK 分支跟社区 AOSP 不一样的地方（接口迁移、已废弃 API 等）。

## 内容一览

| 体系 | 篇数 | 行数 | 主要讲什么 | 入口 |
|---|---|---|---|---|
| AMS | 41 | 20,869 | Activity / Service / 广播 / Provider / 进程 / 内存 / ANR / 多用户 / 冻结 / 退出追踪 | [AMS 目录](android-source-analysis/ams/README.md) |
| WMS | 41 | 21,057 | 启动 / 窗口添加 / 层级树 / 多屏 / 动画 / 焦点 / Surface 生命周期 / 系统窗口 / 拖拽 / 投屏安全 | [WMS 目录](android-source-analysis/wms/README.md) |
| IMS | 37 | 20,033 | 启动 / EventHub / Reader / Dispatcher / 焦点 / Channel / 应用侧接收 / ANR / 注入映射 / 延迟 | [IMS 目录](android-source-analysis/ims/README.md) |
| SF | 32 | 14,955 | SurfaceFlinger 总览 / 一帧旅程 / VSync / BufferQueue / 合成策略 / 性能 | [SF 目录](android-source-analysis/sf/README.md) |
| HWC | 31 | 13,183 | 架构 / Composer HAL / Layer 与 Display / validate 与 present / 合成决策 / 虚拟屏 / 电源 / 定制实战 | [HWC 目录](android-source-analysis/hwc/README.md) |
| Camera | 50 | 25,293 | 架构 / Camera2 / CameraService / HAL / NDK / AVB 车载接入 / 数据流 / CPU 优化 / 定制与并发 / 手机影像 / HAL Buffer / bring-up / 安全 / 高级会话 / 故障树 / 术语 + 16 篇 Demo + 8 篇陪读 | [Camera 目录](android-source-analysis/camera/README.md) |
| Boot | 28 | 9,904 | init / ServiceManager / Zygote / SystemServer / Binder / Handler / 开机优化 / 启动排障 / 启动定制 + 6 篇 Demo + 7 篇陪读 | [Boot 目录](android-source-analysis/boot/README.md) |
| PKMS | 39 | 14,831 | 架构 / 安装 / 扫描 / 解析 / Settings / 权限 / Intent / 签名 / 更新多用户 / dexopt / APEX / split / Overlay / 故障树 / UID-SELinux / 增量暂存 + 10 篇 Demo + 8 篇陪读 | [PKMS 目录](android-source-analysis/pkm/README.md) |
| 性能调试 | 17 | 8,139 | 动效打断 / WinScope / Systrace / Perfetto / 10 个深度故障案例 / 名词表 | [perf_debug](android-source-analysis/perf_debug/README.md) |
| 跨模块 | 1 | 1,184 | 点击事件如何穿过 IMS → WMS → App → SF → HWC 并上屏 | [端到端链路](android-source-analysis/cross_module/01_startactivity_to_firstframe/从startActivity到首帧上屏.md) |

> 每个基础体系（Boot/AMS/WMS/IMS/SF/HWC/Camera/PKMS）另有「Android 14/15/16 版本演进与差异」专题：讲清新版变化、优点/代价、对定制与排障的影响，并给出新版 AOSP 路径与版本 tag；内容基于公开 AOSP/官方文档，非 Android 13 基线实测，行号需在对应版本复核。

## 每篇文档大致长这样

内容分三类，配合着看效率最高：

- **机制专题**：讲清楚「是什么、为什么这么设计」，每个体系按 01~13 编号推进。每个编号专题另附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」：三区定位脚手架 + 讲给门外汉 / 讲给同事 / 讲给面试官 3 轮费曼自检，读完能讲得出、能迁移。
- **定制 Demo**：固定 10 章——场景与需求、AOSP 原生实现全景、原生能力边界、方案选型、完整实现、集成编译、验证方法、排错表、风险回退、延伸问答。Boot / AMS / WMS / IMS / SF / HWC / Camera / PKMS 均有配套 Demo；性能调试另有 10 个深度故障案例。
- **源码陪读**：讲「下一步打开哪个文件、看哪几行、怎么自测」，跟着专题一起读。每篇含 1 张覆盖全文主线的**全景时序图**，以及每个 Stage 小节对应的**局部时序图**，图中类名/方法/行号均与该小节正文一致。

## 怎么开始读

**新手打基础**：每个体系先读三篇，把骨架立起来。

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

**面试突击**：每个体系的专题都带「大厂面试题 Top 10 与源码级答案」，直接读每篇第 4 节；跨体系问题看 `cross_module/`。

**产品定制**：先用各体系的「深度定制实战」定位职责面，再回对应机制专题补细节，最后去 `demos/` 抄代码。Camera 的车载倒车、DVR 双路、AVB 接入，以及手机水印、滤镜、人像、夜景、LUT、美颜另有 16 篇 Demo；PKMS 的安装、预置、权限、Intent、签名、dexopt 另有 10 篇 Demo；Boot 的开机定制、打点、优化、Binder、Handler 另有 6 篇 Demo；性能调试有 10 个从取证到修复的深度案例。所有定制方案都设计了 `persist.sys.*` 开关，改之前先确认能关掉。

## 生成 HTML 阅读版

```bash
cd android-source-analysis
python build_html.py
```

脚本把每个 `.md` 转成同名 `.html`：Markdown 内嵌为 JS 字符串，客户端用 marked.js 渲染，`mermaid` 代码块自动转成图形；没网络时降级成原文展示。仓库里已经附带生成好的 HTML，直接打开也能看。

## 几条约定

- **行号只对 TP1A / MTK 基线负责**。社区版 AOSP 会有偏移，遇到对不上的先确认基线版本。
- 写新文档前先看 [`_SPEC.md`](android-source-analysis/_SPEC.md)：代码片段必须标注真实行号，Mermaid 节点标签有字符限制，换行统一 LF。
- 完整规范、功能地图和阅读顺序都在 `android-source-analysis/README.md` 和各体系自己的 README 里。

## 目录结构

```text
README.md                      本说明
android-source-analysis/
  README.md / README.html      总目录与阅读地图
  _SPEC.md                     文档编写规范
  build_html.py                生成 HTML 阅读版
  boot/  ams/  wms/  ims/  sf/  hwc/  camera/  pkm/  八大体系专题 + demos + reading
  perf_debug/                   动效打断 / WinScope / Systrace / Perfetto / 10 个深度案例
  cross_module/                端到端跨模块链路
```

如果你在搜「Android 13 源码分析」「AOSP Framework 源码」「Android 开机流程」「init」「Zygote」「SystemServer」「ServiceManager」「Binder」「Handler」「开机优化」「Activity 启动流程」「WMS 窗口管理」「IMS 输入分发」「SurfaceFlinger 合成流程」「HWC Composer HAL」「Android Camera2」「Camera HAL」「车载 AVB 摄像头」「PackageManagerService」「APK 安装流程」「packages.xml」「WinScope」「Systrace」「Perfetto」「滑动卡顿分析」「黑屏排查」「MTK 平台系统定制」或者「Framework 面试源码答案」，到对应目录里基本都能找到带真实行号的讲解。
