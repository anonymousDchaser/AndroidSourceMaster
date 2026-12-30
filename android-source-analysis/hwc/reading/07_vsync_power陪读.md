# VSync 与电源管理 · 源码陪读

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`hwc/07_vsync_power/VSync与电源管理.md`](../07_vsync_power/VSync与电源管理.md)
> **前置知识**：读过 01/04；知道 VSync 是显示刷新节拍；了解 DOZE/AOD/息屏的基本概念。
> **预计时长**：60-80 分钟。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）；行号实测。联系邮箱：`lzxDchaser@126.com`。

**关键行号速查表**：

| 环节 | 文件 | 行号 |
|---|---|---|
| `setVsyncEnabled`（HWComposer） | `.../DisplayHardware/HWComposer.cpp` | 372 |
| `setPowerMode`（HWComposer） | 同上 | 555 |
| `Display::setVsyncEnabled` | `.../DisplayHardware/HWC2.cpp` | 532 |
| `Display::setPowerMode` | 同上 | 498 |
| `DisplayDevice::setPowerMode` | `.../DisplayDevice.cpp` | 175 |
| `VsyncConfiguration` 构造 | `Scheduler/VsyncConfiguration.cpp` | 61 |
| `getCurrentConfigs` | 同上 | 79 / 81 |
| `MessageQueue::handleMessage` | `Scheduler/MessageQueue.cpp` | 51 |
| `commit` / `composite` | 同上 | 56 / 60 |
| `initScheduler` | `SurfaceFlinger.cpp` | 3619 / 4067 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant HAL as Composer HAL
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant ET as EventThread
    participant SF as SurfaceFlinger
    participant VSC as VsyncConfiguration
    participant MQ as MessageQueue
    participant DD as DisplayDevice
    SF->>VSC: 构造 VsyncConfiguration 行61
    VSC->>VSC: getCurrentConfigs 行79 行81 按刷新率生成相位配置
    Note over VSC: 本基线 App 与 SF 各 1ms VsyncConfiguration.cpp 行119-121
    SF->>ET: 分发 App 与 SF 两条连接
    HAL->>C2D: 物理屏 VSync 节拍
    C2D->>HWC: VSync 上报
    HWC->>ET: 按相位分发 VSync
    ET->>SF: SF VSync 回调
    ET->>SF: App VSync 回调 相位错开 1ms
    SF->>MQ: 触发 MessageQueue handleMessage 行51
    MQ->>SF: compositor.commit 行56 应用事务
    SF->>SF: compositor.composite 行60
    SF->>HWC: 状态切换时 setVsyncEnabled 行372 不每帧设
    HWC->>C2D: Display setVsyncEnabled 行532
    C2D->>HAL: 下发 ENABLE 或 DISABLE
    SF->>DD: 息屏 DOZE 时 DisplayDevice setPowerMode 行175
    DD->>HWC: 下发电源模式
    HWC->>C2D: setPowerMode 行555
    C2D->>HAL: Display setPowerMode 行498 ON DOZE DOZE_SUSPEND OFF
    alt 切到 OFF 或 DOZE
        SF->>HWC: 停 VSync 与合成 避免空转
    end
    Note over SF,HWC: initScheduler 必须在 display 建好后调用 行3619 行4067
```
**看图要点**：物理屏 VSync 由 HWC 提供，`VsyncConfiguration` 按刷新率生成相位后经 EventThread 分发给 App 与 SF；VSync 开关只在状态切换时设置，电源模式从 DisplayDevice 经 HWComposer 落到 HWC。

---

## Stage 1：VSync 从哪里来

**打开**：`源码根目录/frameworks/native/services/surfaceflinger/Scheduler/VsyncConfiguration.cpp` 行 **61-130**；`SurfaceFlinger.cpp` 行 **3619**、**4067-4120**。

**先看什么（带着问题）**：VSync 是 HWC 产生还是 SF 自己模拟？`VsyncConfiguration` 的相位偏移（App/SF 各 1ms）在哪定义？刷新率变化时相位怎么更新？

**答案要点（读完核对）**：
1. 物理屏的 VSync 由 HWC 提供；SF 通过 EventThread 分发给 App/SF 两条连接。
2. `VsyncConfiguration`（61）按当前刷新率生成相位配置；本基线默认 App/SF 各 1ms（`VsyncConfiguration.cpp:119-121`，专题已校正）。
3. 刷新率变化时重新计算 config，再通知 EventThread 更新相位；`initScheduler` 必须在 display 建好后调用。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant VSC as VsyncConfiguration
    participant ET as EventThread
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant HAL as Composer HAL
    SF->>VSC: 构造 VsyncConfiguration 行61
    VSC->>VSC: getCurrentConfigs 行79 行81 按当前刷新率生成相位
    Note over VSC: 本基线默认 App 与 SF 各 1ms VsyncConfiguration.cpp 行119-121
    SF->>ET: 初始化 EventThread 分发 App 与 SF 两条连接 initScheduler 行3619 行4067
    HAL->>C2D: 物理屏 VSync 由 HWC 提供
    C2D->>HWC: 上报 VSync
    HWC->>ET: 按配置相位分发
    ET->>SF: SF VSync
    ET-->>SF: App VSync 错开 1ms
    alt 刷新率变化
        SF->>VSC: 重新计算 config 更新相位
        VSC->>ET: 通知 EventThread 更新相位
    end
    Note over SF: initScheduler 必须在 display 建好之后调用 否则拿到空配置
```
**看图要点**：VSync 相位由 `VsyncConfiguration` 按刷新率生成，物理节拍来自 HWC、经 EventThread 分发给 App 与 SF 两条连接，刷新率变化要重算 config 并通知 EventThread。

**自测问题**：为什么 App 与 SF 的 VSync 要错开 1ms？（提示：避免同一时刻抢 CPU/GPU。）

---

## Stage 2：VSync 开关的调用链

**打开**：`.../DisplayHardware/HWComposer.cpp` 行 **372-410**；`.../DisplayHardware/HWC2.cpp` 行 **532-545**。

**先看什么（带着问题）**：谁会调 `setVsyncEnabled`？`ENABLE`/`DISABLE` 是每帧都设吗？关掉 VSync 后 SF 怎么继续工作？

**答案要点（读完核对）**：
1. SF/Scheduler 在需要时调 `HWComposer::setVsyncEnabled`（372），最终到 `Display::setVsyncEnabled`（532）。
2. 不是每帧设置：只在状态切换（开始/停止合成、doze）时设，避免无谓跨进程。
3. 关掉 VSync 后，SF 可能依赖定时器/软件 VSync 继续；具体取决于 Scheduler 模式。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant SCH as Scheduler
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant HAL as Composer HAL
    participant ET as EventThread
    SF->>SCH: 需要时触发 VSync 状态切换
    SCH->>HWC: setVsyncEnabled 行372
    HWC->>C2D: Display setVsyncEnabled 行532
    C2D->>HAL: 下发 ENABLE 或 DISABLE
    Note over SF,HWC: 不是每帧设置 只在开始停止合成或 doze 状态切换时设
    alt ENABLE
        HAL->>ET: VSync 节拍到 EventThread 分发 App 与 SF
    else DISABLE
        SF->>SF: 依赖定时器或软件 VSync 继续 取决于 Scheduler 模式
        ET-->>SF: 软件 VSync 或定时器兜底回调
    end
    Note over SF: VSync 一直 DISABLE 时 Choreographer 是否回调取决于兜底机制
```
**看图要点**：`setVsyncEnabled` 只在状态切换时调用，经 `HWComposer` 落到 `HWC2::Display::setVsyncEnabled`；DISABLE 后由软件 VSync 或定时器兜底，取决于 Scheduler 模式。

**自测问题**：如果 VSync 一直 DISABLE，App 的 Choreographer 还会收到回调吗？（提示：软件 VSync/定时器兜底。）

---

## Stage 3：电源模式与 DOZE

**打开**：`HWComposer.cpp` 行 **555-620**；`HWC2.cpp` 行 **498-530**；`DisplayDevice.cpp` 行 **175-210**。

**先看什么（带着问题）**：`setPowerMode` 支持哪些模式？DOZE 与 OFF 的区别？切到 OFF 时 VSync 要不要关？

**答案要点（读完核对）**：
1. 常见模式：ON、DOZE、DOZE_SUSPEND、OFF；HAL 可能只支持部分，SF 要按能力降级。
2. DOZE 仍可能低频刷新（AOD），OFF 完全停；切 OFF 前要停 VSync/合成，避免空转。
3. `DisplayDevice::setPowerMode`（175）是 SF 侧入口，最终落到 `HWC2::Display::setPowerMode`（498）。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant DD as DisplayDevice
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant HAL as Composer HAL
    SF->>DD: setPowerMode 行175 SF 侧入口
    DD->>HWC: 下发电源模式
    HWC->>C2D: Display setPowerMode 行498
    C2D->>HAL: setPowerMode 行555
    alt ON 或 DOZE 或 DOZE_SUSPEND
        HAL-->>C2D: 按能力接受 低频刷新可能继续用于 AOD
    else OFF
        HAL-->>C2D: 完全停止
        SF->>HWC: 切 OFF 前停 VSync 与合成 避免空转
        HWC->>C2D: setVsyncEnabled DISABLE 行532
    end
    Note over SF,HAL: 常见模式 ON DOZE DOZE_SUSPEND OFF HAL 可能只支持部分 SF 按能力降级
    Note over SF: DOZE_SUSPEND 与 DOZE 差别在是否允许 GPU 与 HWC 唤醒
```
**看图要点**：电源模式从 `DisplayDevice::setPowerMode` 经 `HWComposer` 落到 `HWC2::Display::setPowerMode`；DOZE 可能低频刷新 AOD，OFF 完全停并先停 VSync 与合成。

**自测问题**：DOZE_SUSPEND 与 DOZE 的差别对合成有什么影响？（提示：是否允许 GPU/HWC 唤醒。）

---

## Stage 4：MessageQueue 的 commit/composite 与 VSync

**打开**：`Scheduler/MessageQueue.cpp` 行 **51-70**；`SurfaceFlinger.cpp` 的 `composite`。

**先看什么（带着问题）**：`handleMessage` 收到的是 VSync 还是普通消息？commit 与 composite 各在什么阶段？掉帧时下一个 VSync 会怎样？

**答案要点（读完核对）**：
1. `handleMessage`（51）由 VSync 触发；先 `commit`（56）应用事务，再 `composite`（60）合成。
2. 如果 composite 超过一个 VSync 周期，会丢帧；Scheduler 可能调整相位/跳过。
3. commit 必须在 composite 前，否则新事务本帧不可见。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant HAL as Composer HAL
    participant C2D as Hwc2 Display
    participant HWC as HWComposer
    participant ET as EventThread
    participant MQ as MessageQueue
    participant SF as SurfaceFlinger
    HAL->>C2D: VSync
    C2D->>HWC: 上报
    HWC->>ET: 分发
    ET->>MQ: 触发 handleMessage 行51
    MQ->>SF: compositor.commit 行56 应用事务
    MQ->>SF: compositor.composite 行60 合成
    SF->>HWC: validate 与 present
    alt composite 超过一个 VSync 周期
        Note over MQ,SF: 丢帧 Scheduler 可能调整相位或跳过
        SF->>SF: release fence 延迟 生产者背压
    else composite 在一个周期内完成
        C2D-->>ET: 等待下一个 VSync
    end
    Note over MQ,SF: commit 必须在 composite 之前 否则新事务本帧不可见
```
**看图要点**：`handleMessage` 由 VSync 触发，先 `commit` 再 `composite`；composite 超过一个周期会丢帧并带来 release fence 延迟与生产者背压。

**自测问题**：一帧 composite 超时，buffer 会怎样？（提示：release fence 延迟，生产者背压。）

---

## Stage 5：用 dumpsys/perfetto 验证

**打开**：设备上的 `dumpsys SurfaceFlinger`、`perfetto`/`systrace`；源码侧 dump 段。

**先看什么（带着问题）**：dumpsys 里 VSync 相位/刷新率在哪？perfetto 里怎么区分 App/SF VSync？

**答案要点（读完核对）**：
1. `dumpsys SurfaceFlinger` 打印 display 刷新率、VSync 配置、EventThread 状态。
2. perfetto 的 `vsync`/`scheduler` trace 点能看 App/SF 两条 VSync 与相位；结合 `commit/composite` 看掉帧。
3. 对比 `--latency` 的 P90/P99，判断是 VSync 相位问题还是合成超时。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant DSF as dumpsys SurfaceFlinger
    participant PERF as perfetto
    participant LAT as SurfaceFlinger latency
    ADB->>DSF: dumpsys SurfaceFlinger
    DSF-->>ADB: 打印 display 刷新率 VSync 配置 EventThread 状态
    ADB->>PERF: perfetto 采集 vsync 与 scheduler trace 点
    PERF-->>ADB: 返回 App 与 SF 两条 VSync 相位与 commit composite 时间轴
    alt 怀疑 VSync 相位问题
        ADB->>ADB: 对比同一条 VSync 上 App 与 SF callback 谁先
    else 怀疑合成超时
        ADB->>LAT: dumpsys SurfaceFlinger --latency
        LAT-->>ADB: 返回 P90 与 P99 延迟
    end
    Note over ADB,PERF: 相位参照 VsyncConfiguration getCurrentConfigs 行79 与默认 1ms 行119-121
    Note over ADB: 综合判断是 VSync 相位问题还是合成超时
```
**看图要点**：dumpsys 看刷新率、VSync 配置与 EventThread 状态，perfetto 看 App 与 SF 两条 VSync 相位及 commit/composite，再用 `--latency` 的 P90/P99 区分相位问题与合成超时。

**自测问题**：perfetto 里同一条 VSync 上 App 与 SF 的 callback 谁先？（提示：相位配置。）

---

## 读码练习：把 VSync/电源链讲清楚

1. 物理屏 VSync 由谁产生、谁分发？
   - 参考：HWC 产生，EventThread 分发给 App/SF。
2. App/SF 相位为什么错开？
   - 参考：避免同一时刻抢 CPU/GPU；本基线默认各 1ms。
3. DOZE 与 OFF 的区别？
   - 参考：DOZE 可能低频刷新，OFF 完全停。
4. VSync DISABLE 后 Choreographer 还会回调吗？
   - 参考：可能由软件 VSync/定时器兜底，取决于 Scheduler 模式。
5. composite 超时会怎样？
   - 参考：丢帧、release fence 延迟、生产者背压。

| 现象 | 先看 | 可能根因 |
|---|---|---|
| 掉帧 | commit/composite 时间 | 合成超时 |
| 息屏耗电 | setPowerMode | DOZE 未生效/VSync 未关 |
| 相位错 | VsyncConfiguration | 刷新率变化未更新 |
| AOD 不亮 | DOZE 能力 | HAL 不支持、策略降级 |

## 读码时间盒与产出物

建议把每个 Stage 控制在 15-20 分钟，读完必须留下「可复述的一句话 + 一个行号」：

| Stage | 时间盒 | 读完产出物 |
|---|---|---|
| 1 VSync 来源 | 20 分钟 | 一句主链概括 + 1 个关键行号 |
| 2 开关链 | 20 分钟 | 一张对象关系图 + 1 个分支条件 |
| 3 电源模式 | 20 分钟 | 一条失败路径 + 1 个排查命令 |
| 4 MessageQueue | 20 分钟 | 一个可验证的 dumpsys/log 字段 |
| 5 perfetto | 20 分钟 | 一个可回退的定制点 |

**产出物检查**：

- 能否不看文档，用 30 秒讲清本 Stage 的主链？
- 能否在源码里指出「改这里会影响谁」？
- 能否说出一个「如果这里失败，现象是什么」？

## 卡点清单

- **VSync 不一定每帧设置**：只在状态切换时设。
- **DOZE 不等于 OFF**：AOD 可能仍低频刷新。
- **相位偏移是本基线默认值**：MTK 可能改；以 `dumpsys` 为准。
- **VSync 关掉不等于显示停**：软件/定时器可能兜底。
- **composite 超时会丢帧**：不是 VSync 本身丢了。

## 通关标准

1. 能画出 HWC VSync → EventThread → App/SF 的分发链。
2. 能说出 setVsyncEnabled/setPowerMode 的调用点。
3. 能解释 DOZE/DOZE_SUSPEND/OFF 的差异。
4. 能回答本文 5 个自测问题。

## 回到专题

回看 [`hwc/07_vsync_power/VSync与电源管理.md`](../07_vsync_power/VSync与电源管理.md) 的 2.1-2.6；下一站读 [08 定制陪读](08_customization陪读.md)。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
