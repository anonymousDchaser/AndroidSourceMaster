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

---

## Stage 1：VSync 从哪里来

**打开**：`源码根目录/frameworks/native/services/surfaceflinger/Scheduler/VsyncConfiguration.cpp` 行 **61-130**；`SurfaceFlinger.cpp` 行 **3619**、**4067-4120**。

**先看什么（带着问题）**：VSync 是 HWC 产生还是 SF 自己模拟？`VsyncConfiguration` 的相位偏移（App/SF 各 1ms）在哪定义？刷新率变化时相位怎么更新？

**答案要点（读完核对）**：
1. 物理屏的 VSync 由 HWC 提供；SF 通过 EventThread 分发给 App/SF 两条连接。
2. `VsyncConfiguration`（61）按当前刷新率生成相位配置；本基线默认 App/SF 各 1ms（`VsyncConfiguration.cpp:119-121`，专题已校正）。
3. 刷新率变化时重新计算 config，再通知 EventThread 更新相位；`initScheduler` 必须在 display 建好后调用。

**自测问题**：为什么 App 与 SF 的 VSync 要错开 1ms？（提示：避免同一时刻抢 CPU/GPU。）

---

## Stage 2：VSync 开关的调用链

**打开**：`.../DisplayHardware/HWComposer.cpp` 行 **372-410**；`.../DisplayHardware/HWC2.cpp` 行 **532-545**。

**先看什么（带着问题）**：谁会调 `setVsyncEnabled`？`ENABLE`/`DISABLE` 是每帧都设吗？关掉 VSync 后 SF 怎么继续工作？

**答案要点（读完核对）**：
1. SF/Scheduler 在需要时调 `HWComposer::setVsyncEnabled`（372），最终到 `Display::setVsyncEnabled`（532）。
2. 不是每帧设置：只在状态切换（开始/停止合成、doze）时设，避免无谓跨进程。
3. 关掉 VSync 后，SF 可能依赖定时器/软件 VSync 继续；具体取决于 Scheduler 模式。

**自测问题**：如果 VSync 一直 DISABLE，App 的 Choreographer 还会收到回调吗？（提示：软件 VSync/定时器兜底。）

---

## Stage 3：电源模式与 DOZE

**打开**：`HWComposer.cpp` 行 **555-620**；`HWC2.cpp` 行 **498-530**；`DisplayDevice.cpp` 行 **175-210**。

**先看什么（带着问题）**：`setPowerMode` 支持哪些模式？DOZE 与 OFF 的区别？切到 OFF 时 VSync 要不要关？

**答案要点（读完核对）**：
1. 常见模式：ON、DOZE、DOZE_SUSPEND、OFF；HAL 可能只支持部分，SF 要按能力降级。
2. DOZE 仍可能低频刷新（AOD），OFF 完全停；切 OFF 前要停 VSync/合成，避免空转。
3. `DisplayDevice::setPowerMode`（175）是 SF 侧入口，最终落到 `HWC2::Display::setPowerMode`（498）。

**自测问题**：DOZE_SUSPEND 与 DOZE 的差别对合成有什么影响？（提示：是否允许 GPU/HWC 唤醒。）

---

## Stage 4：MessageQueue 的 commit/composite 与 VSync

**打开**：`Scheduler/MessageQueue.cpp` 行 **51-70**；`SurfaceFlinger.cpp` 的 `composite`。

**先看什么（带着问题）**：`handleMessage` 收到的是 VSync 还是普通消息？commit 与 composite 各在什么阶段？掉帧时下一个 VSync 会怎样？

**答案要点（读完核对）**：
1. `handleMessage`（51）由 VSync 触发；先 `commit`（56）应用事务，再 `composite`（60）合成。
2. 如果 composite 超过一个 VSync 周期，会丢帧；Scheduler 可能调整相位/跳过。
3. commit 必须在 composite 前，否则新事务本帧不可见。

**自测问题**：一帧 composite 超时，buffer 会怎样？（提示：release fence 延迟，生产者背压。）

---

## Stage 5：用 dumpsys/perfetto 验证

**打开**：设备上的 `dumpsys SurfaceFlinger`、`perfetto`/`systrace`；源码侧 dump 段。

**先看什么（带着问题）**：dumpsys 里 VSync 相位/刷新率在哪？perfetto 里怎么区分 App/SF VSync？

**答案要点（读完核对）**：
1. `dumpsys SurfaceFlinger` 打印 display 刷新率、VSync 配置、EventThread 状态。
2. perfetto 的 `vsync`/`scheduler` trace 点能看 App/SF 两条 VSync 与相位；结合 `commit/composite` 看掉帧。
3. 对比 `--latency` 的 P90/P99，判断是 VSync 相位问题还是合成超时。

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
