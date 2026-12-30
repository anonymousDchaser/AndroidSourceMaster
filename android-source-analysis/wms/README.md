# WMS 全功能学习导航总览

> 导航：[总目录](../README.md) · [← 返回上一层](../README.md)

> 本索引是 `android-source-analyzer` 在源码根目录 上对 **WindowManagerService（WMS）** 全功能拆解的**总入口**。
> 共 16 个专题（12 功能专题 + 1 定制实战 + 1 故障树 + 1 版本演进 + 1 调试手册），每个专题遵循与 AMS/SF 相同的 8 章规范：**1. 是什么/为什么/怎么做 2. 核心代码剖析（代码+描述+图） 3. 执行流程 Mermaid 时序 4. 大厂面试题 Top10 5. 新手阅读指引 6. 边界说明 7. 模块关系图与关联模块业务 8. 教学专家补充**，并提供 Markdown 与 HTML5 双格式。
>
> 每个专题另附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」：三区定位 + 费曼 3 轮（讲给门外汉 / 讲给同事扛追问 / 讲给面试官并迁移）。
>
> WMS 属于窗口/图形类系统服务，图示密度按 `_SPEC.md` 一.5 执行（高于普通专题）。
>
> 路径约定：下文所有 `frameworks/base/...` 均相对 AOSP 根目录。所有类名/行号来自本基线真实 Grep/Read；与社区 AOSP 或网文不一致之处，在文末「本基线差异」集中说明。

## 一、功能地图

```mermaid
graph TD
  WMS["WindowManagerService 全功能"]
  subgraph A["窗口生命周期"]
    A1["01 启动与体系结构"]
    A2["02 窗口添加与会话"]
    A3["03 WindowState 层级树"]
    A4["07 Surface 与 BLAST"]
  end
  subgraph B["显示与交互"]
    B1["04 DisplayContent 多屏"]
    B2["05 动画与转场"]
    B3["06 焦点与 InputMonitor"]
    B4["08 系统窗口与策略"]
  end
  subgraph C["横切与稳定性"]
    C1["09 拖拽与无障碍"]
    C2["10 多用户与显示策略"]
    C3["11 全局锁与稳定性"]
    C4["12 投屏虚拟显示与安全"]
  end
  WMS --> A & B & C
  A2 -->|relayout| A4
  A3 -->|投影| B3
  B1 -->|配置变更| A3
  A4 -->|提交事务| SF["SurfaceFlinger"]
  B3 -->|输入窗口信息| IMS["InputManagerService"]
```

## 二、推荐阅读顺序（由浅入深）

| 阶段 | 顺序 | 理由 |
|---|---|---|
| 骨架 | 01 → 03 | 先搞懂 WMS 何时出生、持有哪把锁、窗口树如何组织，建立坐标系 |
| 主链路 | 02 → 07 | 跟着一个窗口从 addView 走到 Surface 提交，这是面试「窗口怎么显示出来」的标准答案 |
| 显示面 | 04 → 05 → 08 | 每屏树根、动画转场、系统窗口层级——图形/交互的三条主干 |
| 交互面 | 06 → 09 | WMS 把窗口投影给 IMS、拖放如何跨窗口工作，明确 WMS/IMS 职责边界 |
| 横切 | 10 → 11 → 12 | 多用户、全局锁、投屏与安全，都是架构级问题，建议最后综合读 |
| 定制 | 13 + demos | 需要改系统窗口行为时，按 Top10 案例与可照抄 Demo 落地 |

## 三、逐功能速查表

| 编号 | 功能 | 一句话定位 | 核心源码文件（相对 AOSP 根） | 关键机制 | 文档 |
|---|---|---|---|---|---|
| 01 | 启动与体系结构 | 系统服务如何构造、锁从哪来 | `services/java/com/android/server/SystemServer.java`、`services/core/java/com/android/server/wm/WindowManagerService.java`、`WindowManagerGlobalLock.java` | `main` 重载、DisplayThread 构造、共享锁（SystemServer 行 463/1168/1642，WMS 行 1169/1212） | [MD](01_launch/WMS启动流程与体系结构.md) / [HTML](01_launch/WMS启动流程与体系结构.html) |
| 02 | 窗口添加与会话 | addView 如何跨进程变成 WindowState | `core/java/android/view/ViewRootImpl.java`、`IWindowSession.aidl`、`wm/Session.java`、`wm/WindowManagerService.java` | `addToDisplayAsUser`、`addWindow`、token 校验、InputChannel（ViewRootImpl 行 1123/1252，WMS 行 1480） | [MD](02_window_add/窗口添加与跨进程会话.md) / [HTML](02_window_add/窗口添加与跨进程会话.html) |
| 03 | WindowState 层级树 | 窗口如何挂进容器树并排序 | `wm/WindowContainer.java`、`WindowState.java`、`WindowToken.java`、`DisplayArea.java`、`DisplayAreaPolicyBuilder.java` | 父子容器、z-order、可见性递归（WindowState 行 278、WindowContainer 行 134/2349） | [MD](03_window_hierarchy/WindowState与窗口层级树.md) / [HTML](03_window_hierarchy/WindowState与窗口层级树.html) |
| 04 | DisplayContent 与多屏 | 每屏一棵窗口树，配置变更的落点 | `wm/DisplayContent.java`、`DisplayAreaPolicyBuilder.java`、`services/core/java/com/android/server/display/DisplayManagerService.java` | DisplayListener、尺寸/方向变更（DisplayContent 行 263/2571、DMS 行 1601/1642） | [MD](04_display_content/DisplayContent与多屏管理.md) / [HTML](04_display_content/DisplayContent与多屏管理.html) |
| 05 | 动画与转场 | 窗口动画如何与事务提交配合 | `wm/WindowAnimator.java`、`WindowStateAnimator.java`、`AppTransition.java`、`AppTransitionController.java`、`SurfaceAnimationRunner.java` | 336ms 超时、prepare/goodToGo、BLAST Sync 并存（AppTransition 行 150/354/367） | [MD](05_animation/窗口动画与转场机制.md) / [HTML](05_animation/窗口动画与转场机制.html) |
| 06 | 焦点与 InputMonitor | WMS 如何把窗口投影成输入目标 | `wm/InputMonitor.java`、`wm/WindowManagerService.java`、`services/core/java/com/android/server/input/InputManagerService.java` | `InputWindowInfo` 写入 SurfaceControl 事务、按键焦点与触摸焦点分工（InputMonitor 行 324/358/650） | [MD](06_input_focus/输入焦点与InputMonitor.md) / [HTML](06_input_focus/输入焦点与InputMonitor.html) |
| 07 | Surface 与 BLAST | relayout 如何创建/更新绘制表面 | `core/java/android/view/ViewRootImpl.java`、`wm/Session.java`、`wm/WindowSurfaceController.java`、`graphics/java/android/graphics/BLASTBufferQueue.java` | `relayoutWindow`、createSurfaceControl、BLAST 队列（WMS 行 2333/2516，BLAST 行 27/128） | [MD](07_surface_lifecycle/窗口Surface生命周期与BLAST.md) / [HTML](07_surface_lifecycle/窗口Surface生命周期与BLAST.html) |
| 08 | 系统窗口与策略 | 状态栏/壁纸/系统窗口的层级与权限 | `services/core/java/com/android/server/policy/PhoneWindowManager.java`、`WindowManagerPolicy.java`、`wm/DisplayPolicy.java`、`WallpaperWindowToken.java` | 层级乘数、TYPE 权限校验、trusted overlay（PhoneWindowManager 行 245/2517，DisplayPolicy 行 1139） | [MD](08_system_windows/系统窗口壁纸与窗口策略.md) / [HTML](08_system_windows/系统窗口壁纸与窗口策略.html) |
| 09 | 拖拽与无障碍 | 跨窗口拖放与无障碍窗口投影 | `wm/DragDropController.java`、`DragState.java`、`AccessibilityController.java`、`Session.java` | `performDrag`、InputInterceptor、无障碍焦点（DragDropController 行 97，Session 行 325/334） | [MD](09_drag_accessibility/拖拽手势与无障碍窗口.md) / [HTML](09_drag_accessibility/拖拽手势与无障碍窗口.html) |
| 10 | 多用户与显示策略 | uid 与 Display 双重隔离 | `wm/WindowManagerService.java`、`core/java/android/window/DisplayWindowPolicyController.java`、`RootWindowContainer.java` | `setCurrentUser`、DWPC 虚拟屏策略、可见性判定（WMS 行 3694，DWPC 行 35） | [MD](10_multiuser_display/多用户与显示策略.md) / [HTML](10_multiuser_display/多用户与显示策略.html) |
| 11 | 全局锁与稳定性 | 一把大锁的粒度、ANR 与诊断 | `wm/WindowManagerGlobalLock.java`、`ActivityTaskManagerService.java`、`InputManagerCallback.java`、`SystemServer.java` | 锁内快照、draw lock 超时、dumpsys（WMS 行 557/1233/6941） | [MD](11_lock_stability/全局锁与窗口稳定性.md) / [HTML](11_lock_stability/全局锁与窗口稳定性.html) |
| 12 | 投屏与安全 | 虚拟屏归属、FLAG_SECURE 与防截屏 | `core/java/android/media/projection/MediaProjection.java`、`Display.java`、`WindowManager.java`、`WindowSurfaceController.java` | 同名不同值的 FLAG_SECURE、跨 Display 三道闸（WindowManager 行 1876，Display 行 214） | [MD](12_casting_security/投屏虚拟显示与窗口安全.md) / [HTML](12_casting_security/投屏虚拟显示与窗口安全.html) |
| 13 | WMS 深度定制实战 | 厂商级定制 Top10：水印/置顶/分屏/多屏/系统栏/动画/触摸/高刷/拖放/安全 | `WindowManagerService.java`、`PhoneWindowManager.java`、`InputMonitor.java`、`AppTransitionController.java` 等 | 六个面向的 hook 点地图 + 10 个可照抄 Demo | [MD](13_customization/WindowManagerService深度定制实战.md) / [HTML](13_customization/WindowManagerService深度定制实战.html) |
| 14 | WMS 故障树与排障手册 | 黑屏/白屏、addWindow 失败、层级/焦点、Surface 生命周期、多屏、动画、系统窗口、全局锁死锁 | `WindowManagerService.java`、`RootWindowContainer.java`、`WindowState.java`、`DisplayContent.java`、`InputDispatcher.cpp` | 窗口树+SF Layer+输入三快照 + dumpsys 速查 | [MD](14_troubleshooting/WMS故障树与排障手册.md) / [HTML](14_troubleshooting/WMS故障树与排障手册.html) |
| 15 | WMS 版本演进与 Android 14-16 差异 | Activity Embedding、桌面窗口化、edge-to-edge、多屏/虚拟屏、投屏安全的变化 | `WindowManagerShell/desktopmode/`、`WindowInfosListener`、`DisplayWindowPolicyController`、`PhoneWindow` | 14/15/16 变化 + 迁移影响 + 路径索引 | [MD](15_version_diff/WMS版本演进与Android14-16差异.md) / [HTML](15_version_diff/WMS版本演进与Android14-16差异.html) |
| 16 | WMS 调试手册 | dumpsys window、wm tracing/logging ProtoLog、窗口树/SF Layer/Input 三快照 | `WindowManagerService`、`WindowManagerShellCommand`、`WindowTracing` | 命令/字段解析 + 3 案例 | [MD](16_debugging/WMS调试手册.md) / [HTML](16_debugging/WMS调试手册.html) |

## 四、Demo 专区（可照抄落地）

与 `ams/demos/`、`sf/demos/` 同一规范（`_SPEC.md` 一.6）：每个定制案例都有完整代码/补丁 + 集成 + 验证 + 排错表。

| Demo | 内容 | 状态 |
|---|---|---|
| [Demo 总入口](demos/README.md) | 10 案例清单、环境准备、属性开关约定 | ✅ 完整 |
| [01 全局窗口水印](demos/01_global_watermark/全局窗口水印Demo.md) | 官方 Watermark 零代码启用 + 系统侧增强 | ✅ 完整 |
| [02 置顶与焦点管控](demos/02_focus_top/置顶与焦点管控Demo.md) | addWindow 层级校验 + 焦点请求可控 | ✅ 完整 |
| [03 分屏与小窗](demos/03_multitask/分屏与小窗策略Demo.md) | WindowContainerTransaction 策略插入点 | ✅ 完整 |
| [04 多屏异显](demos/04_multidisplay/多屏异显窗口策略Demo.md) | DWPC 虚拟屏 + ActivityOptions 物理副屏 | ✅ 完整 |
| [05 系统栏定制](demos/05_systembar/系统栏定制Demo.md) | PhoneWindowManager / DisplayPolicy / disableFlags | ✅ 完整 |
| [06 转场动画替换](demos/06_transition/窗口转场动画替换Demo.md) | 动画资源替换 + AppTransition hook | ✅ 完整 |
| [07 输入区域与触摸焦点](demos/07_touch_region/输入区域与触摸焦点Demo.md) | InputWindowInfo touchableRegion 定制 | ✅ 完整 |
| [08 性能与高刷联动](demos/08_perf_refresh/窗口性能与高刷联动Demo.md) | draw lock + 系统层全局帧率策略 | ✅ 完整 |
| [09 跨屏拖拽](demos/09_cross_display_drag/跨屏拖拽Demo.md) | DragState InputInterceptor 跨 Display | ✅ 完整 |
| [10 窗口安全与防截屏](demos/10_security/窗口安全与防截屏Demo.md) | FLAG_SECURE 双值辨析 + 系统层策略 | ✅ 完整 |

## 故障树与排障专区

[WMS 故障树与排障手册](14_troubleshooting/WMS故障树与排障手册.md)：用「窗口树 + SurfaceFlinger Layer + 输入窗口」三份快照交叉定位黑屏、白屏、层级/焦点错乱、Surface 生命周期、多屏/投屏、动画与 `mGlobalLock` 死锁，附 `dumpsys window` 字段速查。

## 源码陪读专区（独立读码路线）

> 每份陪读文档回答「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」，不重复专题正文。规范见 `_SPEC.md` 一.7。每篇均配 1 张全景时序图 + 每个 Stage 1 张局部时序图。

| 专题 | 陪读路线 | 专题 | 陪读路线 |
|---|---|---|---|
| 01 启动与体系结构 | [陪读](reading/01_launch陪读.md) | 08 系统窗口/壁纸/策略 | [陪读](reading/08_system_windows陪读.md) |
| 02 窗口添加与跨进程会话 | [陪读](reading/02_window_add陪读.md) | 09 拖拽与无障碍窗口 | [陪读](reading/09_drag_accessibility陪读.md) |
| 03 WindowState 与层级树 | [陪读](reading/03_window_hierarchy陪读.md) | 10 多用户与显示策略 | [陪读](reading/10_multiuser_display陪读.md) |
| 04 DisplayContent 与多屏 | [陪读](reading/04_display_content陪读.md) | 11 全局锁与稳定性 | [陪读](reading/11_lock_stability陪读.md) |
| 05 窗口动画与转场 | [陪读](reading/05_animation陪读.md) | 12 投屏虚拟显示与安全 | [陪读](reading/12_casting_security陪读.md) |
| 06 输入焦点与 InputMonitor | [陪读](reading/06_input_focus陪读.md) | 13 深度定制 | [陪读](reading/13_customization陪读.md) |
| 07 Surface 生命周期与 BLAST | [陪读](reading/07_surface_lifecycle陪读.md) | | |

## 五、横切主题（把专题串起来的几条主线）

1. **一把锁贯穿始终**：`WindowManagerGlobalLock` 本体是空类，锁对象由 ATMS 创建（行 374），WMS 借用（行 1219），SystemServer 也存一份（行 1168）。读任何 WMS 方法先看它持不持锁、锁内做了什么。
2. **WindowContainer 树是空间坐标系**：DisplayContent → DisplayArea → Task → WindowToken → WindowState，z-order 与可见性都在树上递归计算（专题 03/04）。
3. **窗口树到输入树的投影**：WMS 只决定按键焦点，`InputMonitor` 把窗口参数写进 SurfaceControl 的 InputWindowInfo，触摸目标由 native InputDispatcher 依 touchable region 与 Z 序决定（专题 06/07）。
4. **SurfaceControl 事务是 WMS 与 SF 的唯一交接面**：WMS 管"哪个窗口在什么位置、什么层级"，SF 管"这些图层怎么合成上屏"（专题 07/08）。
5. **多用户 × 多屏幕是两个正交维度**：uid 决定窗口归属与可见性，displayId 决定树根与策略控制器（专题 10/12）。

## 六、本基线差异（与网文/社区 AOSP 不一致处）

| 说法 | 本基线现状 |
|---|---|
| ViewRootImpl 调 `Session.addToDisplay` | 实际主链是 `addToDisplayAsUser`：ViewRootImpl 行 1252 → Session 行 211 → WMS.addWindow 行 1480 |
| `WindowManagerPolicy.java` 在 `android/view/` | 已迁移到 `frameworks/base/services/core/java/com/android/server/policy/` 行 135；但 `WindowManagerPolicyConstants` 仍在 `android/view/` |
| `DisplayWindowPolicy` 类 | 本基线为 `android.window.DisplayWindowPolicyController`（行 35），WMS 侧有 Helper 适配层，DMS 按 displayId 登记 |
| `MediaProjection.java` 在 `core/java/android/media/projection/` | 实际在 `frameworks/base/media/java/android/media/projection/MediaProjection.java` 行 49 |
| WMS 注册 `DisplayTransactionListener` | 本基线由 `RootWindowContainer implements DisplayManager.DisplayListener`（行 169-170）并注册（行 1311） |
| 两个 `FLAG_SECURE` | `WindowManager.java` 行 1876 是 `0x00002000`（窗口 flag），`Display.java` 行 214 是 `1 << 1`（Display flag），不可混用 |
| 社区文章中的 `setTaskWindowingModeSplitScreenPrimary` | 本基线不存在，分屏走 `WindowOrganizerController.setWindowingMode` 行 548-563 |
| `DisplayModeDirector` 位置 | 本基线在 `frameworks/base/services/core/java/com/android/server/display/DisplayModeDirector.java` 行 88，不在 SF Scheduler 下 |

> 本基线还带有厂商痕迹：`WindowManagerService` 中的 `mIsPc`、MTK `mWmsExt`、MSync/高刷调试开关等，已在相关专题的第 6/8 章标注；阅读社区文章时行号对不上属正常现象。

## 七、目录结构

```
android-source-analysis/
├── _SPEC.md                  # 文档输出规范
├── build_html.py             # Markdown → HTML5 构建脚本
├── ams/                      # AMS 体系（13 专题 + 10 demo）
├── sf/                       # SurfaceFlinger 体系（8 专题 + 10 demo）
└── wms/
    ├── 01_launch/ ... 12_casting_security/   # 12 个功能专题
    ├── 13_customization/                     # 定制 Top10
    ├── 14_troubleshooting/                   # 故障树与排障
    ├── demos/                                # 10 个可照抄 Demo
    └── README.md                             # 本导航
```

> 深度案例：10 个从发现、取证（WinScope/Systrace/Perfetto/dumpsys）到修复的完整故障复盘见 [perf_debug 深度案例库](../perf_debug/06_deep_cases/README.md)。
