# HWC 调试手册（功能 11）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.cpp`、`HWComposer.cpp`、`HWC2.cpp`、`frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp`。
> 一句话摘要：HWC 调试不是「看 HWC 日志」，而是**按 SF 决策 → HWComposer → HwcHal/Composer → 厂商实现 → DPU/面板五段建立证据链**，用 `dumpsys SurfaceFlinger`、`lshal`、`logcat`、perfetto 把「谁拒绝了谁」钉死。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

HWC 是 SurfaceFlinger 之下的硬件合成执行层。它不决定「谁和谁合」，只回答「硬件能不能合、怎么呈现」。因此 HWC 的绝大多数问题，表面看是「画面不对」，实际根因可能在上游 SF 的合成决策、在 HWC 的能力协商、在厂商 Composer 实现、在 DPU/面板，甚至在 App 的 buffer 格式。

调试 HWC 的本质是**把责任段切开**：

| 段 | 负责 | 第一证据 |
|---|---|---|
| SF 决策 | 选 Device/Client、Z 序、client target | `dumpsys SurfaceFlinger` 的 composition 段 |
| HWComposer | 把 SF 的 Display/Layer 调成 HWC 调用 | SF 日志 `HWComposer`、`HWC2` |
| HwcHal/Composer | AIDL/HIDL 选轨、命令缓冲、回调 | `Composer::create`、`lshal`/`service list` |
| 厂商 Composer | validate/present 的真实实现 | vendor composer 日志 |
| DPU/面板 | 最终扫描输出 | 示波器/面板日志/驱动 |

### 1.2 为什么（Why）——为什么必须四段排

1. **HWC 只给 accept/reject，不给原因**：`validateDisplay` 返回 `BAD_LAYER`/`BAD_PARAMETER` 只是结论，具体是格式、缩放、plane 数还是 secure 不满足，要看 SF 侧 layer 属性与厂商日志。
2. **同一现象跨多段**：黑屏可能是 SF 没提交、HWC present 超时、fence 不 signal、DPU 没输出；只看一段必然误判。
3. **AIDL/HIDL 双轨**：本基线同时保留 composer3 AIDL 与 HIDL 路径，选错轨会导致「服务在但 SF 连不上」。
4. **fence 是异步的**：`presentAndGetReleaseFences` 返回的 present/release fence 不 signal，画面就会停在上一次；必须把 fence 作为一等证据。
5. **厂商实现不可假设**：MTK/高通/其他厂商的 composer 日志 tag、能力位、私有扩展都不同，文档只给通用入口，落地要按项目确认。

### 1.3 怎么做（How）

一句话：**先用 `dumpsys SurfaceFlinger` 固定「display 有没有、layer 有没有、composition 是 Device 还是 Client、fence 有没有」四件事；再用 `lshal`/`service list` 确认 composer 服务；再用 logcat 的 `SurfaceFlinger`/`HWComposer`/`HWC2`/`ComposerHal` 找 validate/present 的返回值；最后才进厂商 composer 与 DPU。**

### 1.4 四段证据图

```mermaid
graph TD
    SYM["现象: 黑屏 绿屏 掉帧 回退"]
    SF["SF 决策与提交"]
    HWC["HWComposer 与 HWC2"]
    HAL["HwcHal 与 Composer"]
    VEN["厂商 Composer 与 DPU"]
    SYM --> SF
    SF --> HWC
    HWC --> HAL
    HAL --> VEN
```

**评述**：箭头方向是「证据向下、责任向上」。如果 SF 段已经显示 layer 是 Client 合成且 present fence 正常，问题就不在 HWC；反之，SF 段显示 Device 合成但 present 超时，才继续往下查。

### 1.5 通用证据命令

```bash
# 1. SF 总览：display、layer、composition、fence
adb shell dumpsys SurfaceFlinger

# 2. display id 映射
adb shell dumpsys SurfaceFlinger --display-id

# 3. 某层的帧时间
adb shell dumpsys SurfaceFlinger --latency <layer名>

# 4. 帧统计
adb shell dumpsys SurfaceFlinger --timestats -dump

# 5. composer 服务
adb shell service list | grep -i composer
adb shell lshal | grep -i composer

# 6. 关键日志
adb logcat -s SurfaceFlinger HWComposer HWC2 ComposerHal composer
```

> `lshal` 只列 HIDL；AIDL composer 用 `service list`/`dumpsys` 确认。vendor composer 的日志 tag 随厂商不同。

---

## 2. 核心代码剖析

### 2.1 知识点一：Composer::create 决定走 AIDL 还是 HIDL

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.cpp 行 28-34 已实测
std::unique_ptr<Composer> Composer::create(const std::string& serviceName) {
    if (base::GetBoolProperty("debug.sf.use_hidl_composer", false)) {
        return std::make_unique<HidlComposer>(serviceName);
    }
    return std::make_unique<AidlComposer>(serviceName);
}
```

**描述**：SF 启动时通过 `Composer::create` 选轨。默认走 AIDL composer3；`debug.sf.use_hidl_composer=true` 才回 HIDL。`HWComposer` 构造里调用它（`HWComposer.cpp:90`），再把回调注册进去（`:106`）。

**调试意义**：如果 `service list | grep composer` 只有 HIDL 实例、没有 AIDL，而 SF 默认走 AIDL，就会出现「服务在但 SF 连不上」。先确认选轨，再确认服务名。

**易错点**：不要把 `lshal` 为空当成 composer 没起来；AIDL composer 不出现在 `lshal`。

### 2.2 知识点二：HWComposer 注册回调与 Display 生命周期

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 89-106 已实测
HWComposer::HWComposer(std::unique_ptr<Hwc2::Composer> composer)
      : HWComposer(Hwc2::Composer::create(composerServiceName)) {}
// ...
void HWComposer::registerCallback(HWC2::ComposerCallback* callback, int32_t sequenceId) {
    mComposer->registerCallback(callback);
}
```

**描述**：`HWComposer` 是 SF 与 HwcHal 之间的适配层：display 热插拔、VSync、present 都通过它转发。回调注册后，厂商 composer 才能把 hotplug/VSync 事件送回 SF。

**调试意义**：热插拔不生效、外接屏黑，先看 `HWComposer` 是否收到 `onHotplug`；没有回调就查 `registerCallback` 与厂商服务。

### 2.3 知识点三：validateDisplay 是「预演」，不是「上屏」

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 539-554 已实测
Error Display::validateDisplay(nsecs_t expectedPresentTime,
        uint32_t* outNumTypes, uint32_t* outNumRequests) {
    auto intError = mComposer.validateDisplay(mId, expectedPresentTime,
            outNumTypes, outNumRequests);
    return static_cast<Error>(intError);
}
```

**描述**：`validateDisplay` 让 HWC 预演合成方案：哪些 layer 能留在 Device，哪些必须改成 Client。返回的 `outNumTypes`/`outNumRequests` 就是 change 列表规模。

**调试意义**：`BAD_LAYER`/`BAD_PARAMETER` 说明某层不满足 HWC 约束（格式、缩放、plane、secure、blend）。要回到 SF 的 `OutputLayer` 属性与 `dumpsys SurfaceFlinger` 的 layer 段对照，而不是只看 HWC 返回值。

### 2.4 知识点四：presentAndGetReleaseFences 是上屏与回收的分界

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 516-540 已实测
status_t HWComposer::presentAndGetReleaseFences(PhysicalDisplayId displayId,
        sp<Fence>* outPresentFence, uint32_t* outNumElements,
        std::unique_ptr<PresentFence>* outPresentFencePtr) {
    // ...
}
```

**描述**：`presentDisplay` 真正翻转；`presentFence` signal 表示这一帧已上屏；`releaseFences` 表示对应 buffer 可以被生产者复用。两者不 signal，SF 就会卡在等待。

**调试意义**：present 超时先看 present fence；buffer 泄漏/掉帧看 release fence。`dumpsys SurfaceFlinger` 的 fence 段与 `--latency` 能给出时间线。

### 2.5 知识点五：setPowerMode 改变 VSync 与合成策略

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 555-598 已实测
status_t HWComposer::setPowerMode(PhysicalDisplayId displayId, hal::PowerMode mode) {
    // ...
    auto error = hwcDisplay->setPowerMode(mode);
    // ...
}
```

**描述**：`setPowerMode` 不只是省电开关，它同时影响 VSync 是否有效、DOZE 是否允许合成、帧率上限。息屏/AOD/双击亮屏异常，先看电源模式与 VSync 状态。

### 2.6 知识点六：SF 侧的 composite 与 HWC 的接缝

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 2630-2660 已实测（节选）
void SurfaceFlinger::composite(nsecs_t frameTime, int64_t vsyncId) {
    // ...
}
```

**描述**：SF 在 `composite` 里走 CompositionEngine：先 `validateDisplay` 拿 change 列表，再决定 client composition，最后 `presentAndGetReleaseFences`。HWC 的问题经常表现为 SF 的 `composite` 超时或重试。

**调试意义**：perfetto 里看 `SurfaceFlinger::composite` 的耗时与子阶段，再对照 `dumpsys SurfaceFlinger --timestats` 的合成方式统计。

---

## 3. 调试决策流程（Mermaid）

```mermaid
flowchart TD
    A["画面异常或掉帧"] --> B{"dumpsys SurfaceFlinger 有 display 吗"}
    B -->|没有| C["查 HWComposer 热插拔与 composer 服务"]
    B -->|有| D{"目标 layer 在吗"}
    D -->|不在| E["查 SF 决策与 WMS Surface 生命周期"]
    D -->|在| F{"composition 是 Device 还是 Client"}
    F -->|Client| G["查 validate 拒绝原因与 layer 属性"]
    F -->|Device| H{"present fence 是否 signal"}
    H -->|否| I["查厂商 composer 与 DPU"]
    H -->|是| J["查下游显示链路与面板"]
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. HWC 黑屏，你怎么在 5 分钟内分段？
**常考厂商**：小米 / OPPO / 比亚迪
**考点**：四段证据链
**答案**：
- 先 `dumpsys SurfaceFlinger` 看 display 与 layer：没有 display 查热插拔/composer 服务；没有 layer 查 SF/WMS。
- 有 layer 看 composition：Client 回退查 validate/layer 属性；Device 看 present fence。
- `Composer::create`（`ComposerHal.cpp:28`）决定 AIDL/HIDL 轨，服务名要对上。
- **加分项**：AIDL composer 不在 `lshal` 里，别用 `lshal` 为空下结论。

### Q2. validateDisplay 返回 BAD_LAYER，怎么定位是哪个属性不满足？
**常考厂商**：华为 / 荣耀
**考点**：validate 语义
**答案**：
- `HWC2.cpp:543` 只是转发；change 列表说明哪些 layer 被降级。
- 对照 `dumpsys SurfaceFlinger` 的 layer 段：format、usage、transform、blend、plane 数、secure。
- 回到 `OutputLayer.cpp` 的合成决策与 `HWComposer` 的能力查询。
- **加分项**：`BAD_PARAMETER` 常是 display/layer id 或命令缓冲越界，不是像素问题。

### Q3. present 超时但 SF 日志正常，下一层看什么？
**常考厂商**：vivo / 车厂
**考点**：fence 与厂商 composer
**答案**：
- `HWComposer::presentAndGetReleaseFences`（`HWComposer.cpp:516`）返回的 present fence 是否 signal。
- `dumpsys SurfaceFlinger --timestats` 看 present 耗时；perfetto 看 `presentDisplay`。
- 再进厂商 composer 日志与 DPU 中断。
- **加分项**：release fence 不 signal 会导致 buffer 池耗尽，表现像「掉帧」。

### Q4. 为什么全量回退到 Client 合成？
**常考厂商**：OPPO / 大疆
**考点**：合成回退
**答案**：
- HWC 能力不足（plane 数、格式、缩放、blend、secure）或 validate 拒绝。
- SF 的 client target 被启用；`dumpsys SurfaceFlinger` 的 composition 段能看到。
- 用 `hwc/09` 的 plane 回退观察与 `--timestats` 统计。
- **加分项**：全量回退不一定是 bug，可能是当前 layer 组合超出硬件能力。

### Q5. 绿屏/花屏怎么区分是 HWC 还是 App buffer？
**常考厂商**：小米 / 比亚迪
**考点**：格式与 fence
**答案**：
- 先看 layer format/usage 与 `dumpsys SurfaceFlinger` 的 format 段。
- 绿屏常见 YUV 的 UV 序、stride、dataspace 错；花屏常见 fence 未等或 buffer 复用。
- 用 `--latency` 与 perfetto 看 acquire/release fence 时序。
- **加分项**：同一 App 在 GPU 合成正常、Device 合成异常，优先怀疑 HWC 的格式/缩放约束。

### Q6. composer 服务在，但 SF 连不上，为什么？
**常考厂商**：华为 / 车厂
**考点**：AIDL/HIDL 选轨
**答案**：
- `Composer::create`（`ComposerHal.cpp:28`）按属性选轨；默认 AIDL。
- `service list` 看 AIDL 实例；`lshal` 看 HIDL。
- manifest/init 是否声明、SELinux 是否允许 SF 访问 composer 服务。
- **加分项**：`debug.sf.use_hidl_composer` 是调试开关，不要在量产默认打开。

### Q7. 热插拔不生效，怎么查？
**常考厂商**：OPPO / 车厂
**考点**：回调与 display 生命周期
**答案**：
- `HWComposer::registerCallback`（`HWComposer.cpp:106`）是否注册成功。
- 厂商 composer 是否发 `onHotplug`；`dumpsys SurfaceFlinger --display-id` 是否有新 display。
- 查 init/rc 与 composer 服务重启。
- **加分项**：外接屏黑不一定是热插拔，可能是 display 配置/EDID/带宽。

### Q8. 息屏/AOD 异常，HWC 侧看什么？
**常考厂商**：vivo / 车厂
**考点**：电源模式与 VSync
**答案**：
- `HWComposer::setPowerMode`（`:555`）与实际 `PowerMode`。
- VSync 是否仍有效、DOZE 是否允许合成。
- `dumpsys SurfaceFlinger` 的 power mode 与 display 状态。
- **加分项**：AOD 常要求低频/局部刷新，不能只看「亮不亮」。

### Q9. 怎么用 perfetto 定位 HWC 掉帧？
**常考厂商**：字节 / 快手
**考点**：trace 分析
**答案**：
- 抓 `gfx`、`view`、`wm`、`sched`、`freq` 标签。
- 看 `SurfaceFlinger::composite`、`presentDisplay`、`HWC validate` 的时间片。
- 对照 `--timestats` 的 Device/Client 比例与 fence 等待。
- **加分项**：先排除 App 侧 dequeue/queue 卡顿，再看 SF/HWC。

### Q10. HWC 调试最容易犯的错是什么？
**常考厂商**：通用
**考点**：方法论
**答案**：
- 只看 HWC 日志，不看 SF 决策与 layer 属性。
- 把 `lshal` 为空当成 composer 没起来。
- 把 fence 超时当成「HWC 慢」，实际是消费者没释放 buffer。
- **加分项**：先固定四件事（display/layer/composition/fence），再往下钻。

---

## 5. 新手阅读指引

#### 第 1 步：建立四段模型
- **读什么**：本文 1.1-1.4；`hwc/01_architecture`。
- **为什么读**：不建立分段，后面所有命令都没有归属。
- **答案要点**：SF 决策、HWComposer、HwcHal、厂商/DPU 四段。
- **自测问题**：`dumpsys SurfaceFlinger` 的哪一段对应 SF 决策？

#### 第 2 步：读选轨与回调
- **读什么**：`ComposerHal.cpp:28`、`HWComposer.cpp:90/106`。
- **为什么读**：服务在但连不上，先查这里。
- **答案要点**：默认 AIDL；`lshal` 只列 HIDL。
- **自测问题**：AIDL composer 用什么命令确认？

#### 第 3 步：读 validate/present
- **读什么**：`HWC2.cpp:539/543`、`HWComposer.cpp:516`。
- **为什么读**：这是 HWC 的两个核心动作。
- **答案要点**：validate 预演、present 翻转、fence 异步。
- **自测问题**：present fence 不 signal 会表现成什么？

#### 第 4 步：动手
```bash
adb shell dumpsys SurfaceFlinger > /data/local/tmp/sf.txt
adb shell dumpsys SurfaceFlinger --timestats -dump
adb shell lshal | grep -i composer
adb shell service list | grep -i composer
```

---

## 6. 边界说明

**深入分析**：Composer 选轨、HWComposer 回调、validate/present、fence、电源模式、SF composite 接缝。

**简要说明**：厂商 composer 内部实现、DPU 寄存器、面板时序只讲排查入口，不猜测实现。

**明确不做**：不把 `lshal` 当唯一服务证据；不把 HWC 返回值当根因；不编造厂商日志 tag。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["HWC 调试"]
    SELF --> SF["SurfaceFlinger 合成决策"]
    SELF --> WMS["WMS 窗口与 Layer"]
    SELF --> APP["App Buffer 与 Surface"]
    SELF --> VEN["厂商 Composer 与 DPU"]
    SELF --> TOOL["dumpsys 与 perfetto"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理业务 |
|---|---|---|---|
| SurfaceFlinger | composite/validate/present | `SurfaceFlinger.cpp:2630`、`HWComposer.cpp:516` | 合成决策与提交 |
| WMS | Layer 创建/层级/可见性 | `WindowState.java`、`SurfaceControl` | 决定有哪些 layer |
| App | buffer 格式/usage/fence | `Surface`、`GraphicBuffer` | 提供像素与同步 |
| 厂商 Composer | validate/present 实现 | vendor composer | 硬件能力与输出 |
| 调试工具 | dumpsys/perfetto/logcat | 本文命令表 | 证据采集 |

**业务边界**：HWC 只回答「硬件能不能合」，不决定窗口层级、不决定 App 画什么；这三件事分别归 WMS、App、SF。

---

## 8. 教学专家补充

### 8.1 三个真实故障案例

**案例 A：外接屏黑，`dumpsys SurfaceFlinger` 无新 display**
- 证据：`service list` 有 composer；`lshal` 无；`dumpsys SurfaceFlinger --display-id` 只有主屏。
- 根因：composer 没收到 hotplug，或 display 配置未创建。
- 处理：查厂商 composer hotplug 日志、init/rc、EDID/带宽；不要先改 SF。
- 验证：热插拔后 `--display-id` 出现新 id，layer 创建。

**案例 B：全量 Client 合成，帧率掉一半**
- 证据：`dumpsys SurfaceFlinger` composition 全 Client；`--timestats` Device 比例为 0。
- 根因：某层格式/缩放超出 plane 能力，validate 全拒。
- 处理：`hwc/09` 的 plane 回退观察；改格式/缩放/plane 组合。
- 验证：Device 比例恢复，GPU 负载下降。

**案例 C：present 超时，SF 卡住**
- 证据：`HWComposer::presentAndGetReleaseFences` 返回的 present fence 不 signal；`--timestats` present 耗时异常。
- 根因：厂商 composer/DPU 没完成，或 release fence 被消费者拖住。
- 处理：查 vendor composer 与 DPU 中断；查 buffer 释放。
- 验证：fence 正常 signal，帧继续。

### 8.2 命令速查

| 目的 | 命令 |
|---|---|
| display/layer/composition | `dumpsys SurfaceFlinger` |
| display id | `dumpsys SurfaceFlinger --display-id` |
| 层帧时间 | `dumpsys SurfaceFlinger --latency <layer>` |
| 帧统计 | `dumpsys SurfaceFlinger --timestats -dump` |
| composer 服务 | `service list | grep composer`、`lshal | grep composer` |
| 日志 | `logcat -s SurfaceFlinger HWComposer HWC2 ComposerHal` |

### 8.3 易错点

1. **`lshal` 为空 ≠ composer 没起来**：AIDL 不走 lshal。
2. **validate 返回错误 ≠ HWC 坏**：先看 layer 属性是否超出能力。
3. **present 超时 ≠ HWC 慢**：先看 fence 与 buffer 释放。
4. **全量回退不一定是 bug**：可能是当前组合硬件确实不支持。
5. **厂商日志 tag 不统一**：按项目确认，不要照搬其它平台。


### 8.4 Android 14-16 对 HWC 调试的影响

| 版本 | 变化 | 调试影响 |
|---|---|---|
| Android 14 | 新设备强制 Composer HAL 3.2；`LayerCommand.bufferSlotsToClear` 清理 per-layer buffer 缓存 | `dumpsys SurfaceFlinger` 的 layer 段可能出现 buffer slot 清理信息；老设备升级可用 `surface_flinger.clear_slots_with_set_layer_buffer` 兼容 |
| Android 15 | ARR/VRR：`DisplayConfiguration.vrrConfig`、`VrrConfig.minFrameIntervalNs`、`notifyExpectedPresent`、`DisplayCommand.frameIntervalNs`、`onVsyncIdle`；每显示 FrameTargeter/pacesetter | 帧率/VSync 类问题要同时看 composer 的 VRR 字段与 SF Scheduler，不再只看固定 VSync 周期 |
| Android 16 | composer3 V4 设备侧出现；ARR App API `Display.hasArrSupport`/`getSuggestedFrameRate`；DPU readback（QPR） | 截图/读回类问题要看 readback 能力与 composer 版本；ARR 问题要区分 App 请求与 SF/HWC 实际 |

**口径**：以上基于公开 AOSP/官方文档，非 Android 13 基线实测；新版不写行号。详见 `hwc/10_version_diff`。

### 8.5 日志字段怎么读

HWC 相关日志没有统一的逐字格式，但字段语义稳定。读日志时按下面四类抓：

| 字段/关键字 | 出处 | 含义 | 误判点 |
|---|---|---|---|
| `validateDisplay` + `BAD_LAYER`/`BAD_PARAMETER` | HWC2/Composer | 预演拒绝 | 不是像素错误，是能力/参数不满足 |
| `presentAndGetReleaseFences` | HWComposer | 上屏与 buffer 回收 | present fence 与 release fence 是两回事 |
| `onHotplug`/`display` | Composer 回调 | 显示连接变化 | 没回调不代表没插屏，可能配置/EDID 问题 |
| `setPowerMode` | HWComposer | 电源模式 | DOZE/AOD 与普通亮屏策略不同 |

**读法**：先确认日志属于哪一段（SF/HWComposer/HwcHal/厂商），再看返回值是「拒绝」还是「超时」，最后用 `dumpsys` 的状态对照。不要用一条 `BAD_LAYER` 直接断定 HWC 硬件坏。

### 8.6 调试检查清单

1. `dumpsys SurfaceFlinger` 有 display 吗？
2. 目标 layer 在吗？composition 是 Device 还是 Client？
3. `service list`/`lshal` 的 composer 服务与选轨一致吗？
4. validate 返回什么？对应 layer 的 format/usage/缩放/secure 是什么？
5. present fence 是否 signal？release fence 是否回收？
6. 电源模式/VSync 是否正常？
7. 厂商 composer 日志有没有对应错误？
8. 换一个 layer/分辨率能否复现？
9. 关闭/开启某个定制开关后现象是否变化？
10. 能否用 perfetto 时间线复现并定位到具体阶段？


### 8.7 五分钟现场排障剧本

1. **固定现象**：黑屏/绿屏/掉帧/回退，从什么时候开始，是否特定 layer/分辨率。
2. **抓快照**：`dumpsys SurfaceFlinger > /data/local/tmp/sf.txt`；`--display-id`。
3. **看 display/layer**：没有 display 查热插拔/composer 服务；没有 layer 查 SF/WMS。
4. **看 composition**：Device 还是 Client；Client 先查 validate 拒绝原因。
5. **看 fence**：present fence 是否 signal；release fence 是否回收。
6. **看服务**：`service list`/`lshal` 与 `Composer::create` 选轨是否一致。
7. **看日志**：`logcat -s SurfaceFlinger HWComposer HWC2 ComposerHal` 的第一条错误。
8. **看厂商**：composer/DPU 日志与能力位；确认不是硬件/带宽限制。
9. **对照**：换 layer/分辨率/刷新率能否复现，缩小变量。
10. **留证**：`dumpsys` + logcat + perfetto 一起归档，便于对比修复前后。


### 8.8 dumpsys 字段速查

| 字段 | 含义 | 异常时说明什么 |
|---|---|---|
| `Display`/`DisplayDevice` | 物理/虚拟显示 | 缺 display 查热插拔/composer |
| `Layer` | SF 层与 buffer | 缺 layer 查 WMS/App |
| `Composition type` | Device/Client | Client 查 validate/能力 |
| `Present Fence` | 上屏完成 | 不 signal 查 HWC/DPU |
| `Release Fence` | buffer 可回收 | 不回收查消费者 |
| `Power mode` | 电源状态 | 异常查 DOZE/VSync |

> 字段名随版本略有差异，以 `dumpsys SurfaceFlinger` 实际输出为准。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把调试手册从「背命令表」练成「讲得出证据链」：先用 ZPD 定位对四段责任切分、关键证据与误判点的掌握程度，再走费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到现场。每处卡壳都回到本文行号与命令补源码证据。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 `dumpsys`、`logcat`、`lshal` 是常用调试工具 | 能说出「为什么要先抓快照再动手」 | 答不出回看 1.3 与 1.5 |
| 最近发展区（借力可学会） | 五段责任切分（SF 决策 → HWComposer → HwcHal → 厂商 → DPU）、选轨判定与属性开关、validate 预演语义、present 与两类 fence、电源模式影响、perfetto 耗时对照、日志字段读法 | 借助 1.4、2.1-2.6 与 8.5/8.8 的锚点，能对任意现象说出「先固定哪四件事、再看哪一段、最可能误判什么」 | 先看 1.3/1.4 与 2.1/2.3/2.4 → 合上文档口述一个真实案例 → 只在不顺处回看对应行号 |
| 超出当前区（暂不要求） | 厂商 composer 内部实现、DPU 寄存器、面板时序、具体厂商日志 tag | 知道只给排查入口、需按项目确认即可 | 读第 6 章边界说明，不猜测实现 |

**先行组织者（读前 30 秒）**：把调试想成「切香肠式定责」——先把结论分成几段：系统选不选得出合成方式（SF 决策）、中间适配层有没有把命令传下去（HWComposer）、新旧接口选对没有（HwcHal）、厂商有没有真正执行（厂商 composer）、最后扫描输出了没有（DPU/面板）。证据从上往下采，责任从下往上追；每段都问一句「这一步的状态证据是什么」。

**本专题 3 个代码锚点（记住这 3 处，定责链条就散不了）**：
1. `ComposerHal.cpp:28-34`：`Composer::create` 按 `debug.sf.use_hidl_composer` 选 HIDL，否则默认 AIDL composer3。
2. `HWC2.cpp:539-554` 的 `validateDisplay`：只做预演，`outNumTypes`/`outNumRequests` 是 change 列表规模。
3. `HWComposer.cpp:516-540` 的 `presentAndGetReleaseFences`：present fence 与 release fence 的分界。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 fence、composition、AIDL 这些词，讲清「画面异常时怎么一步步定责」。

**我的 30 秒人话版**：
> 画面不对时先别急着骂底层。先抓一张系统现场快照，看四件事：屏幕在不在、要显示的层在不在、这一层是让硬件直接叠还是让 GPU 先合成、提交之后的两个信号有没有回来。屏幕不在就查有没有检测到连接和底层服务在不在；层不在就查窗口系统；被改成 GPU 合成，就查底层为什么拒绝；硬件叠的但画面不动，就看「已上屏」信号有没有回来；都正常还花屏，就看格式和下游硬件。注意一个坑：查服务的工具只列旧式接口，看不到新式接口，不要因为工具输出为空就断定服务没起来。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么 `lshal` 为空不能说明 composer 没起来 | 2.1 节：`Composer::create` 默认走 AIDL composer3，AIDL 不出现在 `lshal`，要用 `service list` 对照 | `lshal` 只列 HIDL，AIDL 服务需要 `service list \| grep -i composer` 确认 |
| 「预演拒绝」和「真正上屏」怎么分 | `HWC2.cpp:539-554` 的 `validateDisplay` 返回 change 列表规模；`HWComposer.cpp:516-540` 的 `presentAndGetReleaseFences` 返回 present/release fence | validate 只是预演协商，present 与 fence 才决定画面是否真的更新 |
| 画面卡住为什么可能是消费者没释放 buffer | 2.4 节：`releaseFences` 表示 buffer 可复用，不 signal 会让 SF 卡在等待 | present 超时不一定是底层慢，也可能是 fence 没回收导致 buffer 池耗尽 |

**本轮过关标准**：合上文档，能用「快照四件事 + 五段定责 + 两类信号」讲清排查流程，并说出「`lshal` 为空为什么不是结论」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易误判的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`service list` 显示 composer 服务在，但 SF 就是连不上，可能卡在哪？
   - **答**：`Composer::create` 按 `debug.sf.use_hidl_composer` 选轨，默认 AIDL composer3；若只有 HIDL 实例或服务名对不上、manifest/init 未声明、SELinux 拒绝，都会出现「服务在但连不上」。
   - **源码证据**：`ComposerHal.cpp:28-34`、`HWComposer.cpp:90` 与 `:106`、2.1 调试意义、Q6。
2. **追问**：validate 返回 `BAD_LAYER`，怎么判断是哪层哪个属性不满足？
   - **答**：`validateDisplay` 只返回 change 规模与错误码，不说明具体属性；要对照 `dumpsys SurfaceFlinger` 的 layer 段检查 format、usage、transform、blend、plane 数、secure，再回到 `OutputLayer.cpp` 的合成决策与 `HWComposer` 能力查询。
   - **源码证据**：`HWC2.cpp:543` 的转发、2.3 节调试意义、Q2、`dumpsys SurfaceFlinger` 的 layer 段。
3. **追问**：怎么用 perfetto 把掉帧定位到具体阶段？
   - **答**：抓 `gfx`、`view`、`wm`、`sched`、`freq` 标签，看 `SurfaceFlinger::composite`、`presentDisplay`、`HWC validate` 的时间片，再对照 `--timestats` 的 Device/Client 比例与 fence 等待；先排除 App 侧 dequeue/queue 卡顿。
   - **源码证据**：2.6 节、Q9、`SurfaceFlinger.cpp:2630-2660` 的 `composite`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`lshal` 为空说明 composer 没起来」→ 错。AIDL 不走 `lshal`，要用 `service list`/`dumpsys` 确认（8.3 节第 1 条）。
- **反例 2**：「validate 返回错误就是 HWC 坏了」→ 错。先看 layer 属性是否超出能力，`BAD_LAYER` 只是结论不给原因（1.2 节第 1 点、8.3 节第 2 条）。
- **反例 3**：「present 超时说明 HWC 慢」→ 错。先看 fence 与 buffer 释放，消费者没释放 buffer 同样表现为卡顿（8.3 节第 3 条）。
- **反例 4**：「全量回退 Client 一定是 bug」→ 错。可能是当前 layer 组合硬件确实不支持（8.3 节第 4 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 拿到现象后不先抓「display / layer / composition / fence」四件事 → 回看 1.3、1.4 与 8.7 剧本。
2. 分不清 `presentFence` 与 `releaseFences` → 回看 2.4 与 8.5 字段表。
3. 把厂商日志 tag 照搬其他平台 → 回看 1.2 第 5 点与 8.3 第 5 条。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清调试方法，并能把「先固定四件事、按五段定责、用命令与时间线闭环」迁移到任意现场故障。

**三句话压缩版**：
1. **是什么**：HWC 调试是按 SF 决策 → HWComposer → HwcHal/Composer → 厂商实现 → DPU/面板五段建立证据链，把「谁拒绝了谁」钉死。
2. **怎么走**：先用 `dumpsys SurfaceFlinger` 固定 display、layer、composition、fence → 用 `service list`/`lshal` 确认选轨（`ComposerHal.cpp:28-34`）→ 用 logcat 四类 tag 找 validate（`HWC2.cpp:543`）与 present/release fence（`HWComposer.cpp:516`）→ 最后才进厂商 composer 与 DPU，并用 perfetto 时间线对照。
3. **为什么/边界**：validate 只给结论不给原因、fence 异步、厂商实现不可假设，所以必须分段取证；厂商内部与 DPU 寄存器属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画从左到右四层箭头框：`SF 决策`（证据：`dumpsys SurfaceFlinger` 的 composition 段）→ `HWComposer`（证据：logcat `SurfaceFlinger`/`HWComposer`/`HWC2`）→ `HwcHal/Composer`（证据：`Composer::create`、`service list | grep -i composer`、`lshal | grep -i composer`）→ `厂商 Composer 与 DPU`（证据：厂商日志、示波器/驱动）；左边画一个「现场输入」框写「快照四件事」：display、layer、composition Device/Client、fence；右侧画分叉判断「composition 是 Client？→ 查 validate 拒绝原因；是 Device？→ 看 present fence 是否 signal；signal？→ 查下游与面板」；底部写「8.7 十步剧本」：固定现象 → 抓快照 → 看 display/layer → 看 composition → 看 fence → 看服务 → 看日志 → 看厂商 → 对照缩小变量 → 留证。

**迁移题（换场景仍用同一框架）**：
- 问题：现场报「外接屏黑，`dumpsys SurfaceFlinger` 无新 display」，请按本文脚本给出排查路径与要采集的证据。
- 参考思路：套用 8.7 剧本与案例 A：先固定现象并抓 `dumpsys SurfaceFlinger` 与 `--display-id`；`service list` 有 composer、`lshal` 无，符合默认 AIDL 轨正常；无新 display 说明问题在热插拔回调与 display 配置段——查 `HWComposer` 是否收到 `onHotplug`（2.2 节、Q7）、厂商 composer hotplug 日志、init/rc、EDID/带宽；先别改 SF。
- **参考思路的正确性提示**：该结论来自本文案例 A 与 Q7，厂商日志 tag 与 sysfs 节点需按项目确认。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出五段定责图并写出每段至少一条取证命令。
2. 解释「validate 只给结论不给原因」，并说出拿到 `BAD_LAYER` 后要对照的六个 layer 属性。
3. 给定「present 超时」，按 present fence、release fence、buffer 释放、厂商 composer/DPU 的先后顺序给出排查步骤。

**回到原文补课路径**：
- 四段模型与命令：回看 1.1-1.5。
- 选轨、回调、validate/present：回看 2.1-2.4。
- 电源与 SF composite：回看 2.5、2.6。
- 脚本与字段：回看第 8 章 8.1、8.5、8.6、8.7、8.8 与第 4 章 Q1-Q10；机制基础回 `hwc/01_architecture` 至 `hwc/10_version_diff`。
