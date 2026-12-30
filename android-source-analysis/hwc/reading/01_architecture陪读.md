# HWC 体系架构与启动 · 源码陪读

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`hwc/01_architecture/HWC体系架构与启动.md`](../01_architecture/HWC体系架构与启动.md)（原理、面试答案、模块关系在专题里；本文只回答「打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 SurfaceFlinger 是合成服务、HWC 是它下面的硬件合成 HAL；了解 Binder/HIDL/AIDL 服务的基本注册方式；知道 `DisplayDevice` 是 SF 对一块显示屏的抽象。
> **预计时长**：60-90 分钟。
> **源码基线**：Android 13 / TP1A（MTK 定制分支），路径相对 AOSP 根目录；行号由 `grep -n` / 带行号 `sed` 实测。联系邮箱：`lzxDchaser@126.com`。

**关键行号速查表**：

| 环节 | 文件 | 行号 |
|---|---|---|
| HWC 服务名属性 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 381 |
| SF 创建 HWComposer | 同上 | 910 |
| Composer 工厂 | `.../DisplayHardware/ComposerHal.cpp` | 28 |
| `HWComposer` 构造 | `.../DisplayHardware/HWComposer.cpp` | 83 / 89 |
| 热插拔入口 | 同上 | 136 |
| 热插拔连接/断开 | 同上 | 902 / 960 |
| `DisplayDevice` 构造 | `.../DisplayDevice.cpp` | 61 |
| `DisplayDevice` 类 | `.../DisplayDevice.h` | 68 |
| Scheduler 初始化 | `SurfaceFlinger.cpp` | 3619 / 4067 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant HWC as HWComposer
    participant C2 as Hwc2 Composer
    participant C2D as Hwc2 Display
    participant DD as DisplayDevice
    participant SCH as Scheduler
    participant HAL as Composer HAL
    SF->>SF: 读属性 debug.sf.hwc_service_name 行381 默认 default
    SF->>CE: getFactory createHWComposer mHwcServiceName 行910
    CE->>HWC: 构造 HWComposer 行89 传入服务名
    HWC->>C2: Composer create serviceName ComposerHal.cpp 行28
    alt AIDL composer 服务已声明
        C2->>C2: 走 AIDL 实现
    else 未声明或创建失败
        C2->>C2: 回退 HIDL 2.1-2.4
    end
    C2-->>HWC: 返回 Composer 实现
    HWC-->>CE: 返回 HWComposer 实例
    CE-->>SF: createHWComposer 完成
    HAL->>HWC: onHotplug 回调 行136
    alt connected 为真
        HWC->>HWC: onHotplugConnect 行902 建 HWCDisplay 分配 PhysicalDisplayId
    else connected 为假
        HWC->>HWC: onHotplugDisconnect 行960 销毁对应状态
    end
    HWC->>SF: 通知热插拔
    SF->>SCH: 先通知 Scheduler 两个 EventThread App 与 SF 行3382
    SF->>DD: processDisplayHotplugEventsLocked 创建 DisplayDevice DisplayDevice.cpp 行61
    SF->>SCH: initScheduler display 行3619 行4067
    SCH->>SCH: MessageQueue handleMessage 行51
    SCH->>SCH: compositor.commit 行56 后 compositor.composite 行60
```
**看图要点**：HWC 的接入是「属性选服务名 → 工厂 createHWComposer → Composer::create 选 AIDL/HIDL」三步；热插拔回调进入后先通知 Scheduler 两个 EventThread，再创建 DisplayDevice，最后才 initScheduler，顺序错会引发 VSync 与 Display 的竞态。

---

## Stage 1：先看 SF 怎么把 HWC「接进来」

**打开**：`源码根目录/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` 行 **381**、**910**；再打开 `.../DisplayHardware/ComposerHal.cpp` 行 **28**。

**先看什么（带着问题）**：HWC 的服务名从哪来？`createHWComposer` 返回的是什么类型？`Composer::create` 里是怎么在 AIDL 与 HIDL 之间选轨的？

**答案要点（读完核对）**：
1. `SurfaceFlinger.cpp:381` 从属性 `debug.sf.hwc_service_name` 读服务名，默认 `default`；这意味着同一套 SF 可以连不同 composer 服务，方便台架切换。
2. `SurfaceFlinger.cpp:910` 调 `getFactory().createHWComposer(mHwcServiceName)`，把结果交给 `CompositionEngine`；HWC 不是 SF 自己 new 的，而是工厂注入，便于单测替换。
3. `ComposerHal.cpp:28` 的 `Composer::create(serviceName)` 先看 AIDL composer 服务是否声明，再回退 HIDL；具体分支在专题 02 展开。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant HWC as HWComposer
    participant C2 as Composer
    participant HAL as Composer HAL
    SF->>SF: 读属性 debug.sf.hwc_service_name 行381 默认 default
    SF->>CE: getFactory createHWComposer mHwcServiceName 行910
    CE->>HWC: 构造 HWComposer 行89
    HWC->>C2: Composer create serviceName ComposerHal.cpp 行28
    C2->>C2: AServiceManager_isDeclared 判断 AIDL 服务
    alt AIDL 已声明且创建成功
        C2->>HAL: 经 AIDL composer 服务下发命令
        C2-->>HWC: 返回 AIDL 实现
    else 未声明或创建失败
        C2->>HAL: 经 HIDL composer 2.1-2.4 下发命令
        C2-->>HWC: 返回 HIDL 实现
    end
    HWC-->>CE: 返回 HWComposer 实例
    Note over SF,CE: 服务名不存在在运行时 createHWComposer 失败 不是编译期
```
**看图要点**：HWC 不是 SF 自己 new 的，服务名来自属性，经工厂和 `Composer::create` 选轨后注入 CompositionEngine。

**自测问题**：如果把 `debug.sf.hwc_service_name` 改成一个不存在的服务，SF 会在哪一步失败？（提示：不是编译期，是 `createHWComposer` 运行时。）

---

## Stage 2：HWComposer 的两个构造函数与「谁持有谁」

**打开**：`.../DisplayHardware/HWComposer.cpp` 行 **83-135**；`.../DisplayHardware/HWComposer.h` 行 **100-120**、**300-310**。

**先看什么（带着问题）**：`HWComposer` 和 `Hwc2::Composer` 是什么关系？为什么构造函数要分「传 composer」和「传服务名」两种？

**答案要点（读完核对）**：
1. `HWComposer` 是 SF 侧的「HWC 客户端封装」，内部持有 `std::unique_ptr<Hwc2::Composer>`；`Hwc2::Composer` 才是对 AIDL/HIDL 的纯虚抽象。
2. 行 83 的构造函数接收已创建好的 `Composer`，给单测/注入用；行 89 接收服务名，内部再调 `Composer::create`，给生产路径用。
3. `HWComposer` 还负责 display id 映射、hotplug、VSync、power mode 等状态；`Composer` 只负责「发命令、收结果」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant HWC as HWComposer
    participant C2 as Hwc2 Composer
    participant L2 as Hwc2 Layer
    CE->>HWC: 生产路径 构造 HWComposer 行89 传入服务名
    HWC->>C2: 内部调用 Composer create
    Note over HWC,C2: HWComposer 持有 unique_ptr Hwc2 Composer
    alt 单测或注入场景
        CE->>HWC: 构造 HWComposer 行83 传入已创建的 Composer
    end
    HWC->>HWC: 管理 display id 映射 hotplug VSync power mode
    C2->>C2: 只负责发命令收结果
    SF->>HWC: createLayer 行248
    HWC->>L2: 封装 HWC2 Layer
    HWC-->>SF: 返回 HWC2 Layer 封装 不直接返回 HAL layer handle
    Note over HWC,L2: SF 上层只认 HWC2 Layer 这层便捷封装
```
**看图要点**：`HWComposer` 是 SF 侧封装，`Hwc2::Composer` 是 HAL 抽象；两个构造函数分别服务基架注入与生产路径。

**自测问题**：`HWComposer::createLayer`（`HWComposer.cpp:248`）为什么返回 `HWC2::Layer` 而不是直接返回 HAL 的 layer handle？（提示：SF 上层只认 `HWC2::Layer` 这层便捷封装。）

---

## Stage 3：热插拔——HWC 怎么把「屏幕插上了」告诉 SF

**打开**：`.../DisplayHardware/HWComposer.cpp` 行 **136-180**、**902-990**；`SurfaceFlinger.cpp` 行 **3382-3383**。

**先看什么（带着问题）**：热插拔回调从哪个线程来？`onHotplugConnect` 与 `onHotplugDisconnect` 分别做什么？SF 收到后为什么先通知 Scheduler？

**答案要点（读完核对）**：
1. `HWComposer::onHotplug`（136）是 HAL 回调入口，按 `connected` 分流到 `onHotplugConnect`（902）或 `onHotplugDisconnect`（960）。
2. 连接时读 display identification 数据、建 `HWCDisplay`、分配 `PhysicalDisplayId`；断开时销毁对应状态。
3. `SurfaceFlinger.cpp:3382-3383` 先把 hotplug 通知 Scheduler 的两个 EventThread（App/SF），再走显示设备创建/销毁；顺序错了会出现「VSync 已经来、Display 还没建」的竞态。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant HAL as Composer HAL
    participant HWC as HWComposer
    participant SF as SurfaceFlinger
    participant SCH as Scheduler
    participant DD as DisplayDevice
    HAL->>HWC: onHotplug 回调入口 行136
    HWC->>HWC: shouldIgnoreHotplugConnect 行885 过滤
    alt connected 为真
        HWC->>HWC: onHotplugConnect 行902 读 identification 建 HWCDisplay 分配 PhysicalDisplayId
    else connected 为假
        HWC->>HWC: onHotplugDisconnect 行960 销毁对应状态
    end
    HWC->>SF: 上报热插拔事件
    SF->>SCH: 先通知 Scheduler 两个 EventThread App 与 SF 行3382-3383
    SF->>DD: 走显示设备创建或销毁
    Note over SF,SCH: 顺序错了会出现 VSync 已来 Display 未建竞态
```
**看图要点**：热插拔回调先分流连接或断开，SF 收到后必须先通知 Scheduler 两个 EventThread，再创建或销毁 DisplayDevice。

**自测问题**：为什么 `shouldIgnoreHotplugConnect`（`HWComposer.cpp:885`）会忽略「没有 identification 数据」的显示器？（提示：无法稳定分配 display id，热插拔会抖动。）

---

## Stage 4：DisplayDevice 是 SF 的「显示屏对象」

**打开**：`.../DisplayDevice.cpp` 行 **61-120**；`.../DisplayDevice.h` 行 **68-130**。

**先看什么（带着问题）**：`DisplayDevice` 持有哪些东西？它和 `HWComposer::HWCDisplay`、`compositionengine::Display` 是什么关系？

**答案要点（读完核对）**：
1. `DisplayDevice` 持有 `DisplaySurface`、`HWC2::Display`、显示属性（宽高/DPI/刷新率/方向）、`DisplayDeviceState`。
2. 它是「SF 的显示抽象」，向上给 CompositionEngine 提供 `Display`，向下通过 `HWC2::Display` 调 composer。
3. `HWComposer::HWCDisplay` 是 HWC 侧的状态容器；`DisplayDevice` 是 SF 侧对象，两者通过 `HWC2::Display` 关联，不要混为一谈。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant DD as DisplayDevice
    participant C2D as Hwc2 Display
    participant CE as CompositionEngine
    participant HWC as HWComposer
    SF->>DD: 构造 DisplayDevice DisplayDevice.cpp 行61
    DD->>DD: 持有 DisplaySurface
    DD->>C2D: 持有 HWC2 Display
    DD->>DD: 保存宽高 DPI 刷新率 方向 与 DisplayDeviceState
    DD->>CE: 作为 Display 提供给 CompositionEngine
    DD->>C2D: 通过 HWC2 Display 调 composer
    C2D->>HWC: 关联 HWComposer 的 HWCDisplay 状态容器
    Note over DD,HWC: 两者通过 HWC2 Display 关联 不要混为一谈
    SF->>SF: onHotplugReceived 后走 processDisplayHotplugEventsLocked 创建 DisplayDevice
```
**看图要点**：`DisplayDevice` 是 SF 侧显示抽象，`HWComposer::HWCDisplay` 是 HWC 侧状态容器，两者通过 `HWC2::Display` 关联。

**自测问题**：热插拔后 `DisplayDevice` 是谁创建的？在 `SurfaceFlinger::onHotplugReceived` 之后的哪条路径里？（提示：看 `processDisplayHotplugEventsLocked`。）

---

## Stage 5：Scheduler 与 HWC 的初始化顺序

**打开**：`SurfaceFlinger.cpp` 行 **3619**、**4067-4120**；`Scheduler/MessageQueue.cpp` 行 **51-61**。

**先看什么（带着问题）**：为什么 `initScheduler` 要在 display 建好之后？MessageQueue 的 `handleMessage` 里 `commit` 与 `composite` 分别做什么？

**答案要点（读完核对）**：
1. `initScheduler(display)` 需要 display 的刷新率/VSync 配置来建 EventThread；display 没建好就初始化会拿到空配置。
2. `MessageQueue::handleMessage`（51）先 `compositor.commit`（56）应用事务，再 `compositor.composite`（60）做合成；HWC 的 validate/present 发生在 composite 阶段。
3. 初始化顺序：`createHWComposer` → hotplug → `DisplayDevice` → `initScheduler` → 进入消息循环。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant DD as DisplayDevice
    participant SCH as Scheduler
    participant ET as EventThread
    participant MQ as MessageQueue
    participant CE as CompositionEngine
    SF->>HWC: createHWComposer
    HWC-->>SF: hotplug 与显示状态就绪
    SF->>DD: 创建 DisplayDevice
    SF->>SCH: initScheduler display 行3619 行4067
    SCH->>SCH: 读 display 刷新率与 VSync 配置 VsyncConfiguration
    SCH->>ET: 创建 App 与 SF EventThread
    Note over SF,SCH: initScheduler 必须晚于 display 建好 否则拿到空配置
    MQ->>SF: handleMessage 行51
    MQ->>SF: compositor.commit 行56 应用事务
    MQ->>SF: compositor.composite 行60 合成
    SF->>CE: 准备合成输出
    CE->>HWC: composite 阶段内发生 validate 与 present
```
**看图要点**：初始化顺序是 `createHWComposer → hotplug → DisplayDevice → initScheduler → 消息循环`；每轮消息先 commit 应用事务再 composite 合成。

**自测问题**：如果 `initScheduler` 早于 hotplug，VSync 相位会以谁为准？（提示：`VsyncConfiguration` 依赖当前刷新率。）

---

## 读码练习：把启动链讲给别人听

1. 不看文档，画出 `SurfaceFlinger → HWComposer → Hwc2::Composer → HAL` 的持有关系。
   - 参考：SF 持有 `CompositionEngine`，CE 持有 `HWComposer`，`HWComposer` 持有 `Hwc2::Composer`。
2. 如果 `debug.sf.hwc_service_name` 指向不存在的服务，SF 在哪一步报错？
   - 参考：`SurfaceFlinger.cpp:910` 的 `createHWComposer` 返回空/异常，后续 display 初始化失败。
3. 如果 hotplug 回调早于 `initScheduler`，会怎样？
   - 参考：EventThread 还没建，VSync 无人接收；SF 通常把 hotplug 事件排队到初始化后处理。
4. 如果没有创建 `DisplayDevice`，HWC 的 display 还存在吗？
   - 参考：HWC 侧可能已建 `HWCDisplay`，但 SF 侧没有对应对象，合成不会发生。
5. `HWComposer` 析构时，HWC 服务会立刻断开吗？
   - 参考：取决于 `Composer` 的 binder 生命周期；SF 退出时由进程销毁统一回收。

| 现象 | 先看 | 可能根因 |
|---|---|---|
| SF 起不来 | `SurfaceFlinger.cpp:910` | composer 服务不存在/权限不足 |
| 屏幕不亮 | hotplug + DisplayDevice | identification 缺失、hotplug 被过滤 |
| VSync 不来 | `initScheduler` / EventThread | 初始化顺序错、display 未建 |
| 热插拔抖动 | `shouldIgnoreHotplugConnect` | 无 identification、legacy 屏数限制 |

## 读码时间盒与产出物

建议把每个 Stage 控制在 15-20 分钟，读完必须留下「可复述的一句话 + 一个行号」：

| Stage | 时间盒 | 读完产出物 |
|---|---|---|
| 1 SF 接 HWC | 20 分钟 | 一句主链概括 + 1 个关键行号 |
| 2 HWComposer 构造 | 20 分钟 | 一张对象关系图 + 1 个分支条件 |
| 3 热插拔 | 20 分钟 | 一条失败路径 + 1 个排查命令 |
| 4 DisplayDevice | 20 分钟 | 一个可验证的 dumpsys/log 字段 |
| 5 Scheduler | 20 分钟 | 一个可回退的定制点 |

**产出物检查**：

- 能否不看文档，用 30 秒讲清本 Stage 的主链？
- 能否在源码里指出「改这里会影响谁」？
- 能否说出一个「如果这里失败，现象是什么」？

## 卡点清单

- **`HWComposer` ≠ `Hwc2::Composer`**：前者是 SF 封装，后者是 HAL 抽象；读代码时先确认 `mComposer` 的类型。
- **`DisplayDevice` ≠ `HWCDisplay`**：前者是 SF 对象，后者是 HWC 状态；热插拔路径里两者都会出现。
- **AIDL/HIDL 双轨**：`Composer::create` 是唯一选轨点，不要在 `HWComposer` 里找版本判断。
- **本基线厂商差异**：MTK 可能在 `SurfaceFlinger.cpp` 的 `#ifdef MTK_*` 块里插厂商逻辑；读主链时先跳过，避免误判为 AOSP 行为。

## 通关标准

1. 能画出 `SurfaceFlinger → HWComposer → Hwc2::Composer → HAL` 的持有关系。
2. 能指出 HWC 创建的三个关键行（381、910、ComposerHal.cpp:28）。
3. 能讲清热插拔回调到 `DisplayDevice` 创建的先后顺序。
4. 能回答本文 5 个自测问题。

## 回到专题

回看 [`hwc/01_architecture/HWC体系架构与启动.md`](../01_architecture/HWC体系架构与启动.md) 的「1.3 怎么做」「2.1-2.4」；下一站读 [02 ComposerHAL 陪读](02_composer_hal陪读.md)。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
