# AMS 全功能学习导航总览

> 导航：[总目录](../README.md) · [← 返回上一层](../README.md)

> 本索引是 `android-source-analyzer` 在源码根目录 上对 **ActivityManagerService（AMS）** 全功能拆解的**总入口**。
> 共 16 个专题（12 功能 + 1 定制实战 + 1 故障树 + 1 版本演进 + 1 调试手册），每个专题均含：设计理念 + 源码级剖析（绝对路径+行号）+ Mermaid 时序/状态图 + 大厂面试题 Top10 + 新手阅读指引（含答案）+ 边界说明，并提供 Markdown 与 HTML5 双格式。
>
> 每个专题另附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」：先用三区定位判断脚手架，再按费曼学习法循环 3 轮（讲给门外汉 / 讲给同事扛追问 / 讲给面试官并迁移），把「读过」推进到「讲得出」。
>
> 路径约定：下文所有 `frameworks/base/...` 均**相对 AOSP 根目录**，即你指定的 `源码根目录`。不同 Android 版本中部分 Helper 类（如 `ContentProviderHelper`、`PhantomProcessList`）可能拆分或改名，建议在 `am/`、`wm/` 包内 `grep` 确认。

## 一、功能地图

```mermaid
graph TD
  AMS["ActivityManagerService 全功能"]
  subgraph A["启动与基础设施"]
    A1["01 AMS启动流程"]
  end
  subgraph B["四大组件生命周期"]
    B1["02 Activity生命周期"]
    B2["03 Service生命周期"]
    B3["04 广播机制"]
    B4["05 ContentProvider管理"]
  end
  subgraph C["进程与资源管控"]
    C1["06 进程管理"]
    C2["07 内存与OOM"]
    C3["10 前台服务/后台启动限制"]
    C4["11 进程冻结/压缩/Phantom"]
    C5["12 应用退出追踪"]
  end
  subgraph D["异常与稳定性"]
    D1["08 ANR与Crash"]
  end
  subgraph E["横切：多用户"]
    E1["09 多用户管理"]
  end
  AMS --> A & B & C & D & E
  E1 -.影响.-> B1 & B2 & B3 & B4 & C1
```

## 二、推荐阅读顺序（由浅入深，从骨架到血肉）

| 阶段 | 顺序 | 理由 |
|---|---|---|
| 骨架 | **01 → 06** | 先搞懂 AMS 何时出生、进程如何被创建，建立"系统服务 + 进程"的整体坐标系 |
| 组件 | **02 → 03 → 04 → 05** | 四大组件是 AMS 的核心职责；先看 Activity（最复杂、已拆分到 ATMS），再 Service/Broadcast/CP |
| 资源 | **07 → 10 → 11 → 12** | 在理解进程与组件后，再深入存活与回收：OOM 评分 → 后台限制 → 冻结压缩 → 退出追踪 |
| 稳定 | **08** | ANR/Crash 横跨组件与进程，建议最后综合阅读，把前 7 个专题串起来 |
| 横切 | **09** | 多用户是贯穿所有组件的维度（uid 分段、状态机、切换广播），可随时回看 |

## 三、逐功能速查表

| 编号 | 功能 | 一句话定位 | 核心源码文件（相对 AOSP 根） | 关键机制 | 文档 |
|---|---|---|---|---|---|
| 01 | AMS 启动流程 | 系统服务如何被构造、分阶段就绪 | `services/core/java/com/android/server/am/ActivityManagerService.java`、`.../ActivityTaskManagerService.java`、`services/java/com/android/server/SystemServer.java` | Lifecycle 模式、`systemReady()`、BootPhase（500/550/600/1000） | [MD](01_launch/AMS启动流程.md) / [HTML](01_launch/AMS启动流程.html) |
| 02 | Activity 生命周期 | 界面组件的状态机与跨进程投递 | `services/core/java/com/android/server/wm/ActivityTaskManagerService.java`、`.../wm/ActivityRecord.java`、`.../wm/Task.java`、`core/java/android/app/servertransaction/ClientTransaction.java` | ATMS 拆分、ClientTransaction、生命周期事务 | [MD](02_activity_lifecycle/Activity生命周期管理.md) / [HTML](02_activity_lifecycle/Activity生命周期管理.html) |
| 03 | Service 生命周期 | 后台组件的启动/绑定/前台化 | `services/core/java/com/android/server/am/ActiveServices.java` | startService/bindService、fg-service 提权、绑定死锁防护 | [MD](03_service_lifecycle/Service生命周期管理.md) / [HTML](03_service_lifecycle/Service生命周期管理.html) |
| 04 | 广播机制 | 进程间一对多异步通知 | `services/core/java/com/android/server/am/BroadcastQueue.java`、`BroadcastQueueModernImpl.java`、`BroadcastDispatcher.java` | 串行/并行队列、有序广播、sticky、超时（fg 10s / bg 60s） | [MD](04_broadcast/广播机制.md) / [HTML](04_broadcast/广播机制.html) |
| 05 | ContentProvider 管理 | 跨进程数据共享的发布与获取 | `services/core/java/com/android/server/am/ActivityManagerService.java`（publishContentProviders / getContentProvider）、`ContentProviderHelper`（新版拆分） | Provider 发布、多用户隔离、publish 超时 10s | [MD](05_contentprovider/ContentProvider管理.md) / [HTML](05_contentprovider/ContentProvider管理.html) |
| 06 | 进程管理 | 进程从 fork 到 attach 的全生命周期 | `services/core/java/com/android/server/am/ProcessList.java`、`ProcessRecord.java`、`ActivityManagerService.java`（attachApplication） | Zygote fork、ProcessRecord、线程组、CR 状态机 | [MD](06_process/进程管理.md) / [HTML](06_process/进程管理.html) |
| 07 | 内存与 OOM | 进程优先级评分与回收触发 | `services/core/java/com/android/server/am/OomAdjuster.java`、`ProcessList.java` | oom_adj / procState、LMK、applyOomAdjLocked | [MD](07_memory_oom/内存与OOM管理.md) / [HTML](07_memory_oom/内存与OOM管理.html) |
| 08 | 异常：ANR 与 Crash | 系统如何发现并处置无响应/崩溃 | `services/core/java/com/android/server/am/AppErrors.java`、`AnrHelper.java`、`services/core/java/com/android/server/Watchdog.java` | 4 类 ANR 超时、Crash 处理、Watchdog 看门狗 | [MD](08_error_anr/异常处理ANR与Crash.md) / [HTML](08_error_anr/异常处理ANR与Crash.html) |
| 09 | 多用户管理 | uid 分段 + 用户状态机 + 切换广播 | `services/core/java/com/android/server/am/UserController.java`、`UserState.java`、`core/java/android/os/UserHandle.java`、`UserManager.java` | PER_USER_RANGE=100000、6 态状态机、切换屏障 | [MD](09_multiuser/多用户管理.md) / [HTML](09_multiuser/多用户管理.html) |
| 10 | 前台服务与后台启动限制 | 后台行为管控的总闸 | `services/core/java/com/android/server/am/AppRestrictionController.java`、`ActiveServices.java` | FGS 类型、后台启动限制、BASE_APP_STATE_TRACKER | [MD](10_fgs_bgstart/前台服务与后台启动限制.md) / [HTML](10_fgs_bgstart/前台服务与后台启动限制.html) |
| 11 | 进程冻结/压缩/Phantom | 后台进程的冻结与资源回收 | `services/core/java/com/android/server/am/CachedAppOptimizer.java`、`PhantomProcessList.java` | freezer、compaction、PhantomProcess 追踪 | [MD](11_freezer_phantom/进程冻结压缩与PhantomProcess.md) / [HTML](11_freezer_phantom/进程冻结压缩与PhantomProcess.html) |
| 12 | 应用退出追踪 | 进程为何死、死因留档 | `services/core/java/com/android/server/am/AppExitInfoTracker.java`、`core/java/android/app/ApplicationExitInfo.java` | 退出原因分类、历史记录、隐私过滤 | [MD](12_exitinfo/应用退出追踪AppExitInfo.md) / [HTML](12_exitinfo/应用退出追踪AppExitInfo.html) |
| 13 | AMS 深度定制实战 | 厂商级 AMS 定制 Top10：开机优化/后台限制/ANR/多用户/保活/minfree/预加载/Watchdog/性能/监控，含思路与修改点 | `SystemServer.java`、`ActiveServices.java`、`AnrHelper.java`、`OomAdjuster.java` 等 | 六个面向的定制 hook 点 | [MD](13_customization/ActivityManagerService深度定制实战.md) / [HTML](13_customization/ActivityManagerService深度定制实战.html) |
| 14 | AMS 故障树与排障手册 | 从症状到根因：启动/Activity/ANR/Service/FGS/广播/Provider/进程/冻结/Watchdog | `ActivityStarter.java`、`ActiveServices.java`、`BroadcastQueue.java`、`OomAdjuster.java`、`Watchdog.java` 等 | 五层证据模型 + 命令速查 + Top10 故障 | [MD](14_troubleshooting/AMS故障树与排障手册.md) / [HTML](14_troubleshooting/AMS故障树与排障手册.html) |
| 15 | AMS 版本演进与 Android 14-16 差异 | 新版 FGS/BAL、进程/冻结、广播、ANR、多用户、ExitInfo 的变化与源码位置 | `ActivityManagerService`、`BroadcastQueue*`、`ActiveServices`、`CachedAppOptimizer`、`OomAdjuster`、`UserController` | 14/15/16 变化 + 迁移影响 + 路径索引 | [MD](15_version_diff/AMS版本演进与Android14-16差异.md) / [HTML](15_version_diff/AMS版本演进与Android14-16差异.html) |
| 16 | AMS 调试手册 | dumpsys activity、EventLog、/data/anr、进程/OOM/广播/Service 调试 | `ActivityManagerService`、`AnrHelper`、`ProcessList`、`BroadcastQueue` | 命令/字段解析 + 3 案例 | [MD](16_debugging/AMS调试手册.md) / [HTML](16_debugging/AMS调试手册.html) |

## Demo 专区（AMS 定制可照抄落地）

与 `sf/demos/` 同一规范（`_SPEC.md` 一.6）：每个定制案例都有完整可照抄 demo（代码 + 集成 + 验证 + 排错表）。

| Demo | 内容 | 状态 |
|---|---|---|
| [Demo 总入口](demos/README.md) | 10 案例 demo 清单与状态、环境准备 | ✅ 完整 |
| [01 开机速度优化](demos/01_boot_opt/开机速度优化Demo.md) | SystemServer 延迟启动非关键服务 | ✅ 完整 |
| [02 后台启动白名单](demos/02_bg_whitelist/后台启动白名单Demo.md) | getAppStartModeLOSP 前插白名单 | ✅ 完整 |
| [03 ANR 定制](demos/03_anr/ANR定制Demo.md) | 超时倍率 + 延迟弹框 + 记录 | ✅ 完整 |
| [04 多用户定制](demos/04_multiuser/多用户定制Demo.md) | headless 配置 + 切换预加载 | ✅ 完整 |
| [05 进程保活](demos/05_process_keepalive/进程保活Demo.md) | 前台服务 + 白名单 adj 微调 | ✅ 完整 |
| [06 minfree 调优](demos/06_minfree/minfree调优Demo.md) | ProcessList minfree 数组 + 属性缩放 | ✅ 完整 |
| [07 开机预加载](demos/07_preload/开机预加载Demo.md) | BootReceiver + AMS 预热 | ✅ 完整 |
| [08 Watchdog 增强](demos/08_watchdog/Watchdog监控增强Demo.md) | 锁持有者/主线程/消息 dump | ✅ 完整 |
| [09 锁与性能优化](demos/09_perf/AMS锁与性能优化Demo.md) | swap 模式 + 异步化（核心工程范式） | ✅ 完整 |
| [10 生命周期监控上报](demos/10_lifecycle_monitor/生命周期监控上报Demo.md) | 启动/死亡打点 + 聚合落盘上报 | ✅ 完整 |

## 故障树与排障专区

[AMS 故障树与排障手册](14_troubleshooting/AMS故障树与排障手册.md)：按「App → AMS/ATMS → 进程/调度 → 系统服务 → 内核/驱动」五层证据模型，覆盖启动卡住、Activity 启动失败、ANR、Service/FGS 超时、广播超时、Provider 死锁、进程被杀/OOM、冻结/ExitInfo、Watchdog，并提供 `dumpsys activity`、EventLog、`/data/anr` 的读法。

## 源码陪读专区（独立读码路线）

> 每份陪读文档回答「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」，不重复专题正文。规范见 `_SPEC.md` 一.7。每篇均配 1 张全景时序图 + 每个 Stage 1 张局部时序图。

| 专题 | 陪读路线 | 专题 | 陪读路线 |
|---|---|---|---|
| 01 启动流程 | [陪读](reading/01_launch陪读.md) | 08 ANR/Crash | [陪读](reading/08_error_anr陪读.md) |
| 02 Activity 生命周期 | [陪读](reading/02_activity_lifecycle陪读.md) | 09 多用户 | [陪读](reading/09_multiuser陪读.md) |
| 03 Service 生命周期 | [陪读](reading/03_service_lifecycle陪读.md) | 10 前台服务/后台启动 | [陪读](reading/10_fgs_bgstart陪读.md) |
| 04 广播机制 | [陪读](reading/04_broadcast陪读.md) | 11 冻结/压缩/Phantom | [陪读](reading/11_freezer_phantom陪读.md) |
| 05 ContentProvider | [陪读](reading/05_contentprovider陪读.md) | 12 退出追踪 | [陪读](reading/12_exitinfo陪读.md) |
| 06 进程管理 | [陪读](reading/06_process陪读.md) | 13 深度定制 | [陪读](reading/13_customization陪读.md) |
| 07 内存与 OOM | [陪读](reading/07_memory_oom陪读.md) | | |

## 四、横切主题（把专题串起来的几条主线）

1. **Binder 是骨架**：AMS 通过 `IActivityManager.Stub` 暴露跨进程接口；同进程内则用 `LocalServices.getService(*Internal)` 直接调用（如 `ActivityTaskManagerInternal`）。看懂这层，12 个专题的"跨进程调用"才不晕。
2. **uid / pid 是身份证**：`UserHandle.getUid(userId, appId)`（PER_USER_RANGE=100000）决定多用户隔离；进程与组件都挂在 `ProcessRecord` 上，OOM、冻结、退出追踪全部围绕它转。
3. **状态机无处不在**：BootPhase（01）、UserState 6 态（09）、Activity 生命周期（02）、进程 CR 状态（06）本质都是状态机 + 事件驱动，阅读时先画状态转移再抠细节。
4. **超时即异常**：4 类 ANR 超时（Service 20s/200s、Broadcast 10s/60s、Input 5s、CP publish 10s，均乘 `ro.hw_timeout_multiplier`）是 AMS 稳定性的"红线"，与 03/04/05/08 强相关。
5. **资源管控闭环**：组件运行 → 进程存活 → OOM 评分（07）→ 后台限制（10）→ 冻结压缩（11）→ 退出留档（12），是一条完整的"资源从生到死"链路。

## 五、给新手的使用建议

- **先读图，再读码**：每个专题的 Mermaid 图是"地图"，源码行号是"坐标"，对着图找坐标比逐行硬啃高效得多。
- **带着答案读**：每个专题第 5 章"新手阅读指引"已写出答案要点，建议先自己想一遍，再对照答案回源码验证。
- **面试题当检测**：第 4 章 Top10 是各厂高频题，读完一个专题就自测，答不上来说明该专题还没吃透。
- **HTML 版更适合通读**：`build_html.py` 生成的 HTML 自带目录与 Mermaid 渲染（需联网加载 CDN；离线时降级为代码块），适合在浏览器中系统学习；`.md` 更适合在编辑器里对照源码跳转。

## 六、目录结构

```
android-source-analysis/
├── _SPEC.md                  # 文档输出规范（章节结构 / Mermaid 安全规则 / 面试题格式）
├── build_html.py             # Markdown → HTML5 构建脚本（marked + mermaid，离线降级）
├── ams/
│   ├── 01_launch/            # AMS 启动流程
│   ├── 02_activity_lifecycle/
│   ├── 03_service_lifecycle/
│   ├── 04_broadcast/
│   ├── 05_contentprovider/
│   ├── 06_process/
│   ├── 07_memory_oom/
│   ├── 08_error_anr/
│   ├── 09_multiuser/
│   ├── 10_fgs_bgstart/
│   ├── 11_freezer_phantom/
│   ├── 12_exitinfo/
│   ├── 13_customization/
│   └── 14_troubleshooting/
└── README.md                 # 本导航（总入口）
```

> 深度案例：10 个从发现、取证（WinScope/Systrace/Perfetto/dumpsys）到修复的完整故障复盘见 [perf_debug 深度案例库](../perf_debug/06_deep_cases/README.md)。
