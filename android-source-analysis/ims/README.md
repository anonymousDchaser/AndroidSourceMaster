# IMS（InputManagerService）全功能学习导航总览

> 导航：[总目录](../README.md) · [← 返回上一层](../README.md)

> 本索引是 `android-source-analyzer` 在源码根目录 上对 **InputManagerService（IMS）/ InputFlinger** 全功能拆解的**总入口**。
> 共 14 个专题（10 功能专题 + 1 定制实战 + 1 故障树 + 1 版本演进 + 1 调试手册），每个专题遵循与 AMS/SF/WMS 相同的 8 章规范：**1. 是什么/为什么/怎么做 2. 核心代码剖析（代码+描述+图） 3. 执行流程 Mermaid 时序 4. 大厂面试题 Top10 5. 新手阅读指引 6. 边界说明 7. 模块关系图与关联模块业务 8. 教学专家补充**，并提供 Markdown 与 HTML5 双格式。
>
> 每个专题另附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」：三区定位 + 费曼 3 轮（讲给门外汉 / 讲给同事扛追问 / 讲给面试官并迁移）。
>
> 输入链路跨 Java → JNI → Native C++ 三层，且时序性强，各专题图示密度较高。
>
> 路径约定：下文路径相对 AOSP 根目录。所有类名/行号来自本基线真实 Grep/Read；与社区 AOSP 或网文不一致处集中列在「本基线差异」。

## 一、功能地图

```mermaid
graph TD
  IMS["InputManagerService 全功能"]
  subgraph A["Java 服务层"]
    A1["01 启动与体系结构"]
    A2["09 事件注入与按键映射"]
    A3["10 输入延迟与性能"]
  end
  subgraph B["Native 输入管线"]
    B1["02 EventHub 设备节点"]
    B2["03 InputReader 事件加工"]
    B3["04 InputDispatcher 分发"]
    B4["05 焦点与窗口目标"]
  end
  subgraph C["跨进程与应用侧"]
    C1["06 InputChannel 通道"]
    C2["07 应用侧接收分发"]
    C3["08 输入 ANR 与超时"]
  end
  IMS --> A & B & C
  A1 -->|JNI nativeInit| B1
  B1 -->|RawEvent| B2
  B2 -->|NotifyKey Motion| B3
  B3 --> B4
  B4 -->|InputChannel| C2
  B3 -->|超时登记| C3
  WMS["WMS InputMonitor"] -->|输入窗口信息| B3
```

## 二、推荐阅读顺序（由浅入深）

| 阶段 | 顺序 | 理由 |
|---|---|---|
| 骨架 | 01 → 02 | 先搞懂 Java 服务如何拉起 native 管线、事件从哪来，建立三层坐标系 |
| 主链路 | 03 → 04 → 06 → 07 | 跟着一个触摸事件从设备节点走到 View 树，这是「一次触摸怎么被消费」的标准答案 |
| 决策面 | 05 → 08 | 目标选择与 ANR 是分发器的两大难点，也是大厂面试高频区 |
| 工具面 | 09 → 10 | 注入、映射与延迟统计，适合做自动化测试和性能定位时读 |
| 定制 | 13 + demos | 车机按键、防误触、手套模式等厂商需求，按 Top10 落地 |

## 三、逐功能速查表

| 编号 | 功能 | 一句话定位 | 核心源码文件（相对 AOSP 根） | 关键机制 | 文档 |
|---|---|---|---|---|---|
| 01 | 启动与体系结构 | Java 服务如何拉起 native 输入管线 | `services/core/java/com/android/server/input/InputManagerService.java`、`services/core/jni/com_android_server_input_InputManagerService.cpp`、`native/services/inputflinger/InputManager.cpp` | `nativeInit`/`nativeStart`、两个 `InputThread`（SystemServer 行 1626/1676，JNI 行 1498/1512，InputManager 行 73） | [MD](01_launch/IMS启动与体系结构.md) / [HTML](01_launch/IMS启动与体系结构.html) |
| 02 | EventHub 与设备节点 | 内核事件如何变成 RawEvent | `native/services/inputflinger/reader/EventHub.cpp`、`reader/include/EventHub.h` | epoll/inotify、DEVICE_ADDED/REMOVED、readTime（EventHub 行 675/1533/1586） | [MD](02_eventhub/EventHub与输入设备节点.md) / [HTML](02_eventhub/EventHub与输入设备节点.html) |
| 03 | InputReader 与事件加工 | 原始事件如何变成 Notify 参数 | `native/services/inputflinger/reader/InputReader.cpp`、`InputDevice.cpp`、`KeyboardInputMapper.cpp` | `loopOnce`、`processEventsLocked`、Mapper 装配（行 81/145，InputDevice 行 144-231） | [MD](03_input_reader/InputReader与事件加工.md) / [HTML](03_input_reader/InputReader与事件加工.html) |
| 04 | InputDispatcher 分发机制 | 事件队列与分发循环 | `native/services/inputflinger/dispatcher/InputDispatcher.cpp` | `dispatchOnce`、`dispatchOnceInnerLocked`、outbound queue（行 630/746/3170） | [MD](04_input_dispatcher/InputDispatcher分发机制.md) / [HTML](04_input_dispatcher/InputDispatcher分发机制.html) |
| 05 | 焦点与窗口目标选择 | 按键焦点与触摸目标如何决策 | `dispatcher/FocusResolver.cpp`、`InputState.cpp`、`TouchState.h`、`wm/InputMonitor.java` | touchable region 命中、Z 序扫描（InputDispatcher 行 475/1107/1915/2036） | [MD](05_focus_target/焦点与窗口目标选择.md) / [HTML](05_focus_target/焦点与窗口目标选择.html) |
| 06 | InputChannel 跨进程通道 | fd 如何跨进程交给应用 | `dispatcher/InputDispatcher.cpp`、`core/java/android/view/InputChannel.java`、`core/jni/android_view_InputChannel.cpp` | socketpair、Parcel fd、InputPublisher/Consumer（InputDispatcher 行 366/5508，InputTransport 行 361） | [MD](06_input_channel/InputChannel跨进程通道.md) / [HTML](06_input_channel/InputChannel跨进程通道.html) |
| 07 | 应用侧事件接收与分发 | 事件如何进入 View 树 | `core/java/android/view/ViewRootImpl.java`、`InputEventReceiver.java`、`core/jni/android_view_InputEventReceiver.cpp` | `WindowInputEventReceiver`、批处理、`dispatchInputEvent`（ViewRootImpl 行 9234/9218/9502） | [MD](07_app_receive/应用侧事件接收与分发.md) / [HTML](07_app_receive/应用侧事件接收与分发.html) |
| 08 | 输入 ANR 与超时 | 分发超时如何变成 ANR | `dispatcher/AnrTracker.cpp`、`dispatcher/InputDispatcher.cpp`、`wm/AnrController.java`、`ActivityManagerService.java` | 5000ms × 倍率、`processAnrsLocked`、AnrController 中转（IInputConstants 行 26，InputDispatcher 行 86/698） | [MD](08_input_anr/输入ANR与超时机制.md) / [HTML](08_input_anr/输入ANR与超时机制.html) |
| 09 | 事件注入与按键映射 | 注入事件如何被鉴权并走到目标 | `core/java/android/hardware/input/InputManager.java`、`services/core/java/com/android/server/input/InputManagerService.java`、`dispatcher/InputDispatcher.cpp` | 三种同步模式、30 秒超时、KL/KCM 两级映射（InputManager 行 225/1140，JNI 行 1696） | [MD](09_injection_keymap/事件注入与按键映射.md) / [HTML](09_injection_keymap/事件注入与按键映射.html) |
| 10 | 输入延迟与性能 | 延迟如何分段统计与定位 | `dispatcher/LatencyTracker.cpp`、`InputEventTimeline.cpp`、`LatencyAggregator.cpp` | 七段聚合、ns2hus、200ms/60s 限频（LatencyTracker 行 39/68/143，Aggregator 行 31/128） | [MD](10_latency_perf/输入延迟与性能分析.md) / [HTML](10_latency_perf/输入延迟与性能分析.html) |
| 11 | IMS 故障树与排障手册 | 触摸/按键无响应、坐标偏移、焦点错、Channel broken、Dispatcher ANR、热插拔、注入失效、多屏输入 | `InputReader.cpp`、`EventHub.cpp`、`InputDispatcher.cpp`、`InputManagerService.java` | 五层故障树 + getevent/dumpsys input/ANR trace | [MD](11_troubleshooting/IMS故障树与排障手册.md) / [HTML](11_troubleshooting/IMS故障树与排障手册.html) |
| 12 | IMS 版本演进与 Android 14-16 差异 | InputProcessor/Listener 链、NotifyArgs、触摸/焦点、ANR/延迟、16KB 的变化 | `frameworks/native/services/inputflinger/`、`InputManagerService.java`、`InputMonitor.java` | 14/15/16 变化 + 迁移影响 + 路径索引 | [MD](12_version_diff/IMS版本演进与Android14-16差异.md) / [HTML](12_version_diff/IMS版本演进与Android14-16差异.html) |
| 13 | IMS 深度定制实战 | 车机场景 Top10：监控/按键/防误触/焦点/ANR/注入/手套/延迟/热插拔/安全 | `InputDispatcher.cpp`、`EventHub.cpp`、`InputManagerService.java`、`InputMonitor.java` 等 | 六面向 hook 地图 + 10 个可照抄 Demo | [MD](13_customization/InputManagerService深度定制实战.md) / [HTML](13_customization/InputManagerService深度定制实战.html) |
| 14 | IMS 调试手册 | dumpsys input、getevent、InputDispatcher ANR、Channel/焦点 | `InputDispatcher.cpp`、`InputReader.cpp`、`EventHub.cpp` | 命令/字段解析 + 3 案例 | [MD](14_debugging/IMS调试手册.md) / [HTML](14_debugging/IMS调试手册.html) |

## 四、Demo 专区（可照抄落地）

与 `ams/demos/`、`sf/demos/`、`wms/demos/` 同一规范（`_SPEC.md` 一.6）。

| Demo | 内容 | 状态 |
|---|---|---|
| [Demo 总入口](demos/README.md) | 10 案例清单、环境准备、属性开关约定 | ✅ 完整 |
| [01 全局输入事件监控](demos/01_global_monitor/全局输入事件监控Demo.md) | createInputMonitor 零行为风险观测 | ✅ 完整 |
| [02 按键重映射](demos/02_key_remap/按键重映射Demo.md) | KL/KCM 配置 + native hook 两版 | ✅ 完整 |
| [03 触摸过滤](demos/03_touch_filter/触摸过滤Demo.md) | palm rejection / 防误触区域 | ✅ 完整 |
| [04 焦点策略](demos/04_focus_policy/输入焦点策略Demo.md) | FocusResolver 定制、按键/触摸焦点边界 | ✅ 完整 |
| [05 输入 ANR 定制](demos/05_input_anr/输入ANR定制Demo.md) | 超时倍率演算 + AnrController 定制 | ✅ 完整 |
| [06 事件注入](demos/06_injection/事件注入Demo.md) | 三态同步、鉴权、自动化通道 | ✅ 完整 |
| [07 手套模式](demos/07_glove_mode/手套模式Demo.md) | IDC + 属性补丁，标注 HAL 边界 | ✅ 完整 |
| [08 输入延迟优化](demos/08_latency/输入延迟优化Demo.md) | 七段延迟测量 + 系统层开关 | ✅ 完整 |
| [09 外接设备策略](demos/09_hotplug/外接设备策略Demo.md) | EventHub 热插拔与设备准入 | ✅ 完整 |
| [10 车载输入安全](demos/10_security/车载输入安全Demo.md) | 防注入劫持 / 防误触 / 与 FLAG_SECURE 分工 | ✅ 完整 |

## 故障树与排障专区

[IMS 故障树与排障手册](11_troubleshooting/IMS故障树与排障手册.md)：按 EventHub → Reader → Dispatcher → WMS → App 五层定位触摸/按键无响应、坐标偏移、焦点窗口错、InputChannel broken、Input ANR、热插拔、注入失效与多屏输入。

## 源码陪读专区（独立读码路线）

> 每份陪读文档回答「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」，不重复专题正文。规范见 `_SPEC.md` 一.7。每篇均配 1 张全景时序图 + 每个 Stage 1 张局部时序图。

| 专题 | 陪读路线 | 专题 | 陪读路线 |
|---|---|---|---|
| 01 启动与体系结构 | [陪读](reading/01_launch陪读.md) | 07 应用侧事件接收 | [陪读](reading/07_app_receive陪读.md) |
| 02 EventHub 与设备节点 | [陪读](reading/02_eventhub陪读.md) | 08 输入 ANR 与超时 | [陪读](reading/08_input_anr陪读.md) |
| 03 InputReader 与事件加工 | [陪读](reading/03_input_reader陪读.md) | 09 事件注入与按键映射 | [陪读](reading/09_injection_keymap陪读.md) |
| 04 InputDispatcher 分发 | [陪读](reading/04_input_dispatcher陪读.md) | 10 输入延迟与性能 | [陪读](reading/10_latency_perf陪读.md) |
| 05 焦点与目标选择 | [陪读](reading/05_focus_target陪读.md) | 11 深度定制 | [陪读](reading/13_customization陪读.md) |
| 06 InputChannel 通道 | [陪读](reading/06_input_channel陪读.md) | | |

## 五、横切主题（把专题串起来的几条主线）

1. **三层两线程的管线**：Java IMS 只做策略与配置，native `InputManager::start()` 启动 Reader/Dispatcher 两个 `InputThread`（专题 01）。老资料里的 `InputReaderThread`/`InputDispatcherThread` 在本基线已不存在。
2. **事件只往前走**：RawEvent（02）→ NotifyArgs（03）→ EventEntry（04）→ InputMessage（06）→ MotionEvent/KeyEvent（07），每一层的结构变化都对应一次语义升级。
3. **目标选择是分发器的核心**：按键焦点与触摸目标走不同路径，前者由 WMS 写入、后者由 native 依 touchable region 与 Z 序决定（专题 05）。
4. **ANR 是超时登记的副产品**：`AnrTracker` 只登记最早超时，真正的 ANR 由分发循环里的 `processAnrsLocked` 触发，再经 `AnrController` 上报 AMS（专题 08）。
5. **观测优于篡改**：监控类需求优先用 `createInputMonitor` / `dumpsys input` / LatencyStats，避免直接在分发路径上改事件（Demo 01/08）。

## 六、本基线差异（与网文/社区 AOSP 不一致处）

| 说法 | 本基线现状 |
|---|---|
| 使用 `InputReaderThread` / `InputDispatcherThread` | 已删除，仅 `InputManager.h:42` 留前向声明；实际用通用 `InputThread` + lambda（InputManager.cpp:73-89） |
| Reader 直连 Dispatcher | 中间多了 `UnwantedInteractionBlocker` 与 `InputClassifier`（InputManager.cpp:64-65） |
| JNI 通道文件 `com_android_server_input_InputChannel.cpp` | 实际为 `frameworks/base/core/jni/android_view_InputChannel.cpp`，`nativeOpenInputChannelPair` 在行 143 |
| `EventHub.getEvents` 返回 `status_t` | 本基线返回 `size_t`（EventHub.cpp:1533），`RawEvent` 新增 `readTime`（EventHub.h:59） |
| IMS 直接调 AMS 报输入 ANR | 中间多了 `AnrController.java`（在 `com/android/server/wm`，行 48），`InputManagerCallback` 也在 wm 包（行 45） |
| `KeyCharacterMap.java` 在 `android/hardware/input/` | 实际在 `frameworks/base/core/java/android/view/KeyCharacterMap.java` |
| `IInputConstants.aidl` 在 frameworks/base | 实际在 `frameworks/native/libs/input/android/os/`，未乘倍率常量在行 26 |
| 原生支持手套模式 | 本基线**不存在** `touch.glove_mode` 属性，手套模式需自建 IDC + 属性补丁，且必须 HAL 配合 |
| 纯 AOSP 行为 | 本基线含 MTK 定制：`InputDispatcher.cpp:572-584` PerfBoost、`InputTransport.cpp:748-762` MTKArcDispatcher、`ActivityManagerService.java:18023` `isAnrDeferrable()` |

## 七、目录结构

```
android-source-analysis/
├── _SPEC.md / build_html.py
├── ams/                      # AMS 体系
├── sf/                       # SurfaceFlinger 体系
├── wms/                      # WMS 体系
└── ims/
    ├── 01_launch/ ... 10_latency_perf/   # 10 个功能专题
    ├── 11_troubleshooting/               # 故障树与排障
    ├── 13_customization/                 # 定制 Top10
    ├── demos/                            # 10 个可照抄 Demo
    └── README.md                         # 本导航
```

> 深度案例：10 个从发现、取证（WinScope/Systrace/Perfetto/dumpsys）到修复的完整故障复盘见 [perf_debug 深度案例库](../perf_debug/06_deep_cases/README.md)。
