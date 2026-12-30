# SurfaceFlinger 全功能学习导航总览

> 导航：[总目录](../README.md) · [← 返回上一层](../README.md)

> 本索引是 `android-source-analyzer` 在源码根目录 上对 **SurfaceFlinger（系统合成器）** 全功能拆解的**总入口**。
> 每个专题遵循与 AMS 系列相同的 8 章规范：**1. 是什么/为什么/怎么做 2. 核心代码剖析（代码+描述+图） 3. 执行流程（Mermaid 时序） 4. 大厂面试题 Top10 5. 新手阅读指引 6. 边界说明 7. 模块关系图与关联模块业务 8. 教学专家补充**；另附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」（三区定位 + 费曼 3 轮：门外汉 / 同事 / 面试官）。
> 因为是图形/显示相关，各专题会**尽可能多用带说明的图**（架构图、数据流图、时序图、状态图、缓冲对比图）。
>
> 路径约定：`frameworks/native/...`、`frameworks/base/...` 均相对 AOSP 根目录。SurfaceFlinger 为 Native C++，行号来自真实 Grep/Read；未核实的细节一律以「方法名级」描述并标注边界，不臆造行号。

## 一、功能地图

```mermaid
graph TD
  SF["SurfaceFlinger 系统合成器"]
  subgraph A["生产者侧"]
    A1["App 绘制 Choreographer"]
    A2["WMS 窗口管理"]
    A3["BufferQueue 缓冲流转"]
  end
  subgraph B["SF 核心"]
    B1["Layer 图层管理"]
    B2["VSync 调度 Scheduler"]
    B3["合成引擎 CompositionEngine"]
  end
  subgraph C["消费者侧"]
    C1["HWC HAL 硬件合成"]
    C2["HWC2 Composer"]
    C3["物理显示屏幕"]
  end
  A1 -->|绘制到 Buffer| A3
  A2 -->|创建/管理窗口 Surface| A3
  A3 -->|queueBuffer| SF
  SF --> B1
  SF --> B2
  B2 -->|VSync 驱动| B3
  B3 -->|合成结果| C1
  C1 -->|validate 与 present| C2
  C2 -->|刷新| C3
```

## 二、专题清单与阅读顺序

| 顺序 | 编号 | 专题 | 一句话定位 | 文档 |
|---|---|---|---|---|
| 1 | 01 | SurfaceFlinger 总览与设计理念 | 为什么需要统一合成器、核心类地图、与 App/WMS/HWC 的职责边界 | [MD](01_overview/SurfaceFlinger总览.md) / [HTML](01_overview/SurfaceFlinger总览.html) |
| 2 | 02 | 一帧显示的完整旅程（WMS→SurfaceFlinger→HWC HAL） | 一个应用的一帧，从 App 绘制到屏幕点亮的全链路，把 BufferQueue、合成、HWC 提交串成一条线 | [MD](02_display_pipeline/一帧显示的完整旅程.md) / [HTML](02_display_pipeline/一帧显示的完整旅程.html) |
| 3 | 03 | 同步时钟与 VSync 刷新机制 | Choreographer 如何以 VSync 为节拍驱动输入/动画/绘制；系统侧 EventThread 如何分发 VSync；三缓冲与 FrameTimeline 帧时间线 | [MD](03_vsync_sync/同步时钟与VSync刷新机制.md) / [HTML](03_vsync_sync/同步时钟与VSync刷新机制.html) |
| 4 | 04 | BufferQueue 与 Buffer 管理 | 生产/消费模型、槽数与多缓冲、Gralloc 内存共享、Fence 同步、帧生命周期 | [MD](04_buffer_queue/BufferQueue与缓冲管理.md) / [HTML](04_buffer_queue/BufferQueue与缓冲管理.html) |
| 5 | 05 | 合成策略与 HWC 交互 | Client/Device 合成、validate 协商、Z-order、client target 与 present | [MD](05_composition/合成策略与HWC交互.md) / [HTML](05_composition/合成策略与HWC交互.html) |
| 6 | 06 | 性能与卡顿分析 | 掉帧判定、FrameTimeline 分段、gfxinfo/timestats/systrace 定位方法论 | [MD](06_performance/性能与卡顿分析.md) / [HTML](06_performance/性能与卡顿分析.html) |
| 7 | 07 | SurfaceFlinger 深度定制与实战 Top10 | 定制切入点地图（图层/合成/VSync/显示/缓冲）+ 十大厂商实战案例（水印/AOD/动态刷新率/多屏/专属Surface/录屏/安全/灭屏省电/性能模式/监控上报） | [MD](07_customization/SurfaceFlinger深度定制实战.md) / [HTML](07_customization/SurfaceFlinger深度定制实战.html) |
| 8 | 08 | 显示定制实战：水印/专属Surface/多屏异显/一屏多显 | 四个完整实战：全局水印、单应用专属 Surface、多屏异显、一屏多显（含方案图/实现要点/验证/风险） | [MD](08_practice/显示定制实战.md) / [HTML](08_practice/显示定制实战.html) |
| 9 | 09 | 故障树与排障手册：掉帧/黑屏/花屏/BufferQueue/fence/VSync/合成回退 | 从 App 到 BufferQueue 到 SF 到 HWC 到面板的五层归因 | [MD](09_troubleshooting/SF故障树与排障手册.md) / [HTML](09_troubleshooting/SF故障树与排障手册.html) |
| 10 | 10 | 版本演进与 Android 14-16 差异 | ARR、FrontEnd、HWC 3.2/3.x、FrameTimeline、16KB 与截图变化 | [MD](10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md) / [HTML](10_version_diff/SurfaceFlinger版本演进与Android14-16差异.html) |
| 11 | 11 | SF 调试手册 | dumpsys SurfaceFlinger/--latency/--timestats、gfxinfo、FrameTimeline、Perfetto | [MD](11_debugging/SF调试手册.md) / [HTML](11_debugging/SF调试手册.html) |

## 三、核心源码文件地图（相对 AOSP 根目录）

| 层次 | 关键文件 | 职责 |
|---|---|---|
| 应用侧 | `frameworks/base/core/java/android/view/Choreographer.java` | VSync 驱动的帧调度器（doFrame / 三类回调） |
| 应用侧 | `frameworks/base/core/java/android/view/Surface.java`、`SurfaceControl.java` | 画布与图层句柄 |
| 窗口侧 | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`、`WindowState.java` | 窗口层级与 Surface 生命周期 |
| 缓冲侧 | `frameworks/native/libs/gui/Surface.cpp`、`BufferQueueProducer.cpp`、`BufferQueueConsumer.cpp` | 生产者/消费者缓冲队列 |
| 合成侧 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`SurfaceFlinger.h` | 系统合成器主体（commit/composite/present） |
| 图层侧 | `frameworks/native/services/surfaceflinger/BufferQueueLayer.cpp`、`BufferStateLayer.cpp`、`BufferLayer.cpp` | 三类图层的缓冲消费差异 |
| 调度侧 | `frameworks/native/services/surfaceflinger/Scheduler/EventThread.cpp`、`DispSyncSource.cpp` | VSync 事件线程与时钟源 |
| 硬件侧 | `frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp`、`ComposerHal.cpp` | 对 HWC HAL 的封装（validate/present） |
| HAL 侧 | `hardware/interfaces/graphics/composer/2.4/`、`aidl/` | Composer HAL 接口（HWC2） |
| 帧时间 | `frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp` | 帧起止时间统计（卡顿判定） |

## 四、推荐阅读顺序

1. **先读 01 总览**：建立「SF 是所有人的终点」的坐标系，分清 App/WMS/SF/HWC 各管什么。
2. **再读 02 全链路**：跟着一帧走一遍，把 01 里的角色在一条时间线上串起来——这是面试「讲清楚一帧怎么上屏」的标准答案。
3. **读 03 同步时钟**：理解为什么「帧」是按 VSync 节拍推进的、三缓冲解决了什么、掉帧怎么被统计——这是「为什么流畅/为什么不流畅」的底层逻辑。
4. **04-06 机制深化**：需要做性能优化或深度理解时读（缓冲管理 / 合成策略 / 卡顿分析）。
5. **07-08 定制实战**：需要改系统显示行为时读（深度定制 Top10 / 水印·专属Surface·多屏异显·一屏多显四个实战）。

> 全部 8 个专题（01-08）均按同一 8 章标准产出：1. 是什么/为什么/怎么做 2. 代码+描述+图 3. Mermaid 时序 4. 大厂面试题 Top10 5. 新手阅读指引 6. 边界说明 7. 模块关系图与关联业务 8. 教学专家补充。显示类专题保持高图示密度。

## 五、Demo 专区（可照抄落地）

定制专题的**可执行配套**，每个 demo 含完整代码 + 编译集成步骤 + 验证命令：

| Demo | 内容 | 状态 |
|---|---|---|
| [Demo 总入口](demos/README.md) | 10 案例 demo 清单与状态、环境准备、通用验证 | ✅ 完整 |
| [01 全局水印](demos/01_watermark/全局水印完整Demo.md) | AOSP 官方 Watermark 全文（照抄）+ setup.conf 零代码启用 + 动态水印增强版（工号/时间/随机码） | ✅ 完整 |
| [02 单应用专属 Surface](demos/02_exclusive_surface/单应用专属SurfaceDemo.md) | VirtualDisplay 通道独占（完整 Java 服务）+ 区域置顶两方案 | ✅ 完整 |
| [03 多屏异显](demos/03_multidisplay/多屏异显Demo.md) | DisplayListener 监听 + 窗口归属副屏 | ✅ 完整 |
| [04 一屏多显 setCrop](demos/04_splitdisplay/一屏多显setCropDemo.md) | setCrop 区域裁剪 + touchableRegion 同步 | ✅ 完整 |
| [05 灭屏省电](demos/05_screenoff_energysave/灭屏省电Demo.md) | SF 合成跳过 + VSync 联动补丁 | ✅ 完整 |
| [06 动态刷新率 + 全局帧率控制](demos/06_framerate/动态刷新率与全局帧率控制Demo.md) | 全局帧率策略（非 PEAK_REFRESH_RATE 方案）+ FrameRateOverrideMappings 补丁 | ✅ 完整 |
| [07 AOD 息屏显示](demos/07_aod/息屏显示AODDemo.md) | AOD 图层 + 低频刷新 + 显示策略 | ✅ 完整 |
| [08 录屏投屏定制](demos/08_screencast/录屏投屏定制Demo.md) | VirtualDisplay + MediaCodec + 内容过滤 | ✅ 完整 |
| [09 安全显示 DRM](demos/09_secure/安全显示DRM与防截屏Demo.md) | setSecure + capture 排除策略 | ✅ 完整 |
| [10 卡顿监控上报](demos/10_jankmonitor/卡顿监控上报Demo.md) | FrameTimeline 聚合 + 周期上报 | ✅ 完整 |
| [11 车载桌面嵌入地图](demos/11_embedded_map/车载桌面嵌入地图Demo.md) | SurfaceControlViewHost + SurfacePackage 跨进程嵌入（AMS/WMS/SF 协作） | ✅ 完整 |

> ✅ 11 个 demo 全部完成（01-11）。Java 侧完整可编译，C++ 侧（05/06/09/10）为补丁样式 + 属性开关，落地时按厂商版本对齐行号。

## 故障树与排障专区

[SF 故障树与排障手册](09_troubleshooting/SF故障树与排障手册.md)：按「App → BufferQueue → SF → HWC → 面板」五层定位掉帧、黑屏、绿屏/花屏、dequeue 卡死、acquire/release fence 超时、VSync 异常、合成回退、present 失败、虚拟屏与 SF crash。

## 六、源码陪读专区（独立读码路线）

> 每份陪读文档回答「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」，不重复专题正文。规范见 `_SPEC.md` 一.7。每篇均配 1 张全景时序图 + 每个 Stage 1 张局部时序图。

| 专题 | 陪读路线 | 专题 | 陪读路线 |
|---|---|---|---|
| 01 总览 | [陪读](reading/01_overview陪读.md) | 05 合成策略与 HWC | [陪读](reading/05_composition陪读.md) |
| 02 一帧显示完整旅程 | [陪读](reading/02_display_pipeline陪读.md) | 06 性能与卡顿 | [陪读](reading/06_performance陪读.md) |
| 03 VSync 刷新机制 | [陪读](reading/03_vsync_sync陪读.md) | 07 深度定制 Top10 | [陪读](reading/07_customization陪读.md) |
| 04 BufferQueue 与缓冲 | [陪读](reading/04_buffer_queue陪读.md) | 08 显示定制实战 | [陪读](reading/08_practice陪读.md) |

> 陪读过程中已对原专题做事实校正：`SurfaceFlinger.cpp:2709/2718` 实为 MTK `MSYNC` 厂商钩子而非 AOSP `onMessageRefresh`，真正帧循环入口在 `MessageQueue.cpp:56/60`；`mMaxBufferCount` 字段初值为 64（`frameworks/native/libs/ui/include/ui/BufferQueueDefs.h:25`），2-3 个槽是 `getMaxBufferCountLocked()` 收紧后的结果；本基线 VSync 相位默认 App/SF 各 1ms。相关专题正文已按实测值标注。

> 深度案例：10 个从发现、取证（WinScope/Systrace/Perfetto/dumpsys）到修复的完整故障复盘见 [perf_debug 深度案例库](../perf_debug/06_deep_cases/README.md)。
