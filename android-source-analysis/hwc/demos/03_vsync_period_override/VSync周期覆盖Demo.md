# VSync 周期覆盖 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 案例三「VSync period 覆盖」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。
> **一句话结论**：`HWComposer::getDisplayVsyncPeriod`（`HWComposer.cpp:333-347`）是**查询**接口，覆盖它的返回值只会让 SF 拿到错的数字，不会让硬件真的换周期。真正想改刷新节奏，应该走 `setActiveModeWithConstraints`（`行 605-616`）切 config；只在调试「SF 以某周期计算会怎样」时才去伪造返回值。本文把这两件事分开讲。

---

## 一、场景与需求

### 1.1 三个容易混淆的需求

「改 VSync 周期」在工程上其实是三件不同的事，混在一起做必然出问题：

| 需求 | 本质 | 正确落点 | 风险 |
|---|---|---|---|
| 让屏幕以 90Hz 跑 | **切换硬件模式** | `setActiveModeWithConstraints` | 低（原生支持） |
| 让 SF 认为周期是 11.1ms（实际仍 16.6ms） | **伪造观测值** | `getDisplayVsyncPeriod` | 高（时间线错乱） |
| 关掉 VSync 以省电 | **关闭信号** | `setVsyncEnabled` | 中（画面不刷新） |

**多数产品需求属于第一类**，却常被误实现成第二类，结果是画面撕裂、掉帧、动画抖动。

### 1.2 手机视角

- **高刷屏档位切换**：60/90/120Hz 之间切换，本质是切 config。AOSP 已有 `FrameRateOverrideMappings` 与 `DisplayModeDirector` 支撑，正常不需要改 HWC。
- **游戏固定帧率**：部分游戏要求锁 60fps，通过 `FrameRateOverride` 实现，不是改 VSync 周期。
- **省电模式降频**：系统进入省电模式后降到 60Hz，同样走模式切换。

### 1.3 车机 / DVR 视角

- **仪表屏固定 60Hz**：仪表要求绝对稳定，不允许动态切频。产品做法通常是**在 config 列表里只保留 60Hz 一项**，而不是伪造周期。
- **中控屏跟随内容切频**：导航时 60Hz、静止时 30Hz，走 `DisplayModeDirector` 策略。
- **多屏周期不一致**：主屏 60Hz、副屏 50Hz（PAL 视频输出），此时 SF 的 vsync 调度要处理周期比，属于 `Scheduler` 的职责。
- **DVR 录制时间戳对齐**：录制通道的帧时间戳依赖 VSync，周期错会导致音画不同步——这也是「不能伪造返回值」的直接原因。

### 1.4 可量化的验收指标

| 指标 | 目标 | 测量方式 |
|---|---|---|
| 周期真实改变 | `dumpsys SurfaceFlinger` 报告的 vsync period 与实测帧间隔一致 | `--latency` 采样 + 计算 |
| 切换不撕裂 | 切换过程中无 tearing | 高速摄像或 `dumpsys` 的 frame 统计 |
| 时间线正确 | `VsyncPeriodChangeTimeline` 非空且被 SF 采用 | 日志 / trace |
| 可回退 | 属性关闭后恢复原生周期 | `setprop` + 观察 |

---

## 二、AOSP 原生实现全景

### 2.1 查询周期：`getDisplayVsyncPeriod`

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 333-347
status_t HWComposer::getDisplayVsyncPeriod(PhysicalDisplayId displayId,
                                           nsecs_t* outVsyncPeriod) const {
    RETURN_IF_INVALID_DISPLAY(displayId, 0);

    if (!isVsyncPeriodSwitchSupported(displayId)) {
        return INVALID_OPERATION;
    }
    const auto hwcId = *fromPhysicalDisplayId(displayId);
    Hwc2::VsyncPeriodNanos vsyncPeriodNanos = 0;
    auto error =
            static_cast<hal::Error>(mComposer->getDisplayVsyncPeriod(hwcId, &vsyncPeriodNanos));
    RETURN_IF_HWC_ERROR(error, displayId, 0);
    *outVsyncPeriod = static_cast<nsecs_t>(vsyncPeriodNanos);
    return NO_ERROR;
}
```

**四个关键点**：

1. `行 337` 是**能力闸门**：`isVsyncPeriodSwitchSupported` 为假直接返回 `INVALID_OPERATION`。这个闸门的存在说明「周期可切换」本身是 HAL 的可选能力。
2. `行 343` 才真正问 HAL 当前周期。
3. `行 345` 把结果写进出参——这是**唯一**的赋值点，也是伪造返回值的唯一位置。
4. 这是 `const` 方法，说明它是**查询语义**，调用方期望拿到硬件真实状态。

### 2.2 能力判定

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 328-330
bool HWComposer::isVsyncPeriodSwitchSupported(PhysicalDisplayId displayId) const {
    ...
    return mDisplayData.at(displayId).hwcDisplay->isVsyncPeriodSwitchSupported();
}
```

能力最终来自 HWC2 层（`hwcDisplay->isVsyncPeriodSwitchSupported()`），再往下是 Composer HAL 的 `getDisplayCapabilities` 返回的 `VSYNC_PERIOD_SWITCH` 能力位。**如果厂商 HAL 没声明这个能力，任何周期覆盖都不会生效**——因为 SF 根本不会走到查询逻辑。

### 2.3 真正切周期：`setActiveModeWithConstraints`

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 605-616
status_t HWComposer::setActiveModeWithConstraints(
        PhysicalDisplayId displayId, hal::HWConfigId hwcModeId,
        const hal::VsyncPeriodChangeConstraints& constraints,
        hal::VsyncPeriodChangeTimeline* outTimeline) {
    RETURN_IF_INVALID_DISPLAY(displayId, BAD_INDEX);

    auto error = mDisplayData[displayId].hwcDisplay->setActiveConfigWithConstraints(hwcModeId,
                                                                                    constraints,
                                                                                    outTimeline);
    RETURN_IF_HWC_ERROR(error, displayId, UNKNOWN_ERROR);
    return NO_ERROR;
}
```

`constraints` 里带 `desiredTimeNanos`（期望切换时刻）与 `seamlessRequired`（是否要求无缝），`outTimeline` 由 HAL 回填**什么时候切完**。SF 依赖这个 timeline 调整后续几帧的 vsync 偏移——这正是「不能绕开它」的原因。

### 2.4 config 列表来自哪里

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 267-293
std::vector<HWComposer::HWCDisplayMode> HWComposer::getModes(PhysicalDisplayId displayId) const {
    RETURN_IF_INVALID_DISPLAY(displayId, {});

    const auto hwcDisplayId = mDisplayData.at(displayId).hwcDisplay->getId();
    std::vector<hal::HWConfigId> configIds;
    auto error = static_cast<hal::Error>(mComposer->getDisplayConfigs(hwcDisplayId, &configIds));
    RETURN_IF_HWC_ERROR_FOR("getDisplayConfigs", error, *toPhysicalDisplayId(hwcDisplayId), {});

    std::vector<HWCDisplayMode> modes;
    modes.reserve(configIds.size());
    for (auto configId : configIds) {
#ifdef MTK_MIRROR_SUPPORT
        getAttribute(hwcDisplayId, configId, (hal::Attribute) 9526);
#endif
        modes.push_back(HWCDisplayMode{
                .hwcId = configId,
                .width = getAttribute(hwcDisplayId, configId, hal::Attribute::WIDTH),
                .height = getAttribute(hwcDisplayId, configId, hal::Attribute::HEIGHT),
                .vsyncPeriod = getAttribute(hwcDisplayId, configId, hal::Attribute::VSYNC_PERIOD),
                .dpiX = getAttribute(hwcDisplayId, configId, hal::Attribute::DPI_X),
                .dpiY = getAttribute(hwcDisplayId, configId, hal::Attribute::DPI_Y),
                .configGroup = getAttribute(hwcDisplayId, configId, hal::Attribute::CONFIG_GROUP),
        });
    }

    return modes;
}
```

**这是「限制可选帧率」的最佳落点**：在组装 `modes` 时按 whitelist 过滤 configId，上层就只看到允许的档位。这比在 `setActiveModeWithConstraints` 里拦截安全得多——后者会让 SF 拿不到 timeline。

注意 `#ifdef MTK_MIRROR_SUPPORT` 的 `getAttribute(..., (hal::Attribute) 9526)`：MTK 私有的属性码，用于镜像场景，AOSP 没有这个定义。

### 2.5 完整数据流

```mermaid
sequenceDiagram
    participant App as 应用请求帧率
    participant DMD as DisplayModeDirector
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant HAL as Composer HAL
    App->>DMD: 请求 90Hz
    DMD->>DMD: 投票与策略计算
    DMD->>SF: 选定 configId
    SF->>HWC: setActiveModeWithConstraints
    HWC->>HAL: setActiveConfigWithConstraints
    HAL-->>HWC: timeline 切换完成时刻
    HWC-->>SF: outTimeline
    SF->>SF: 按 timeline 调整 vsync 相位
    SF->>HWC: getDisplayVsyncPeriod 查询新周期
    HWC->>HAL: getDisplayVsyncPeriod
    HAL-->>SF: 新周期纳秒值
```

---

## 三、原生能力边界

### 3.1 能做什么

| 能力 | 落点 | 说明 |
|---|---|---|
| 切到任意合法 config | `setActiveModeWithConstraints` | 硬件真实改变 |
| 限制可选档位 | `getModes` 过滤 | 上层只能选白名单内的 |
| 关闭 VSync | `setVsyncEnabled` | 省电，画面不更新 |
| 覆盖层帧率 | `FrameRateOverrideMappings` | 不改物理刷新 |

### 3.2 做不到什么

1. **不能伪造硬件周期**。`getDisplayVsyncPeriod` 是 `const` 查询，改了返回值只骗过 SF，硬件仍按实际周期出帧。后果是 SF 的帧调度与硬件不同步。
2. **不能创建不存在的 config**。configId 由 HAL 枚举，SF 只能选不能造。
3. **不能跨屏同步周期**。多屏各自独立切频，同步需要额外的 `Scheduler` 策略。

### 3.3 为什么不能伪造

SF 的整个帧调度建立在「周期是可信的」这一前提上：`VsyncSchedule` 用它算下一次 vsync 时刻，`FrameTimeline` 用它算 expected present time，`Choreographer` 用它算动画插值。伪造后：

- 动画会以错误速度推进（快或慢）
- 帧丢弃判断（`shouldDrop`）会算错
- `FrameTimeline` 的 jank 判定全错
- 音画同步依赖的时间戳偏移

所以「覆盖返回值」只能作为**调试手段**，用于观察「如果周期是 X，SF 会怎么调度」，不能作为产品方案。

---

## 四、定制方案设计与选型

### 4.1 方案 A：`getModes` 白名单过滤（推荐用于产品）

在组装 `modes` 时跳过不在白名单的 configId。

- **优点**：上层永远选不到被禁档位，最安全；不影响时间线。
- **缺点**：只能限制「能选什么」，不能强制「必须选什么」（强制需要策略层）。

### 4.2 方案 B：`setActiveModeWithConstraints` 拦截

把非白名单的 `hwcModeId` 替换成最近的合法值。

- **优点**：能强制结果。
- **缺点**：**SF 会拿到错误的 timeline**，因为 HAL 按替换后的 config 返回时间线，而 SF 以为切的是另一个。切频期间可能黑屏或卡顿。

### 4.3 方案 C：`getDisplayVsyncPeriod` 覆盖返回值（仅调试）

- **优点**：能快速验证「若周期不同，调度会怎样」。
- **缺点**：高风险的观测伪造，见 3.3。

### 4.4 方案 D：Scheduler 层固定周期

在 `Scheduler` 里固定使用某个 period，不改 HAL。

- **优点**：不碰 HWC，风险局限在 SF 内部。
- **缺点**：仍与硬件不同步，属于「软同步」，适合调试不适合产品。

### 4.5 对比

| 维度 | A 过滤 modes | B 拦 setActiveMode | C 覆盖查询 | D Scheduler 固定 |
|---|---|---|---|---|
| 硬件真实改变 | 是 | 是 | 否 | 否 |
| 时间线正确 | ✅ | ❌ | ❌ | ⚠️ |
| 对上层透明 | ✅ | ⚠️ | ❌ | ❌ |
| 风险 | 低 | 高 | 高 | 中 |
| 适用 | 产品 | 不推荐 | 仅调试 | 仅调试 |

**产品用 A，调试用 C（且必须带开关）**。

---

## 五、完整实现

### 5.1 方案 A：config 白名单

属性：`persist.sys.sf.demo.vsync_config_whitelist`，值为允许的 vsyncPeriod（纳秒），逗号分隔，如 `16666666,11111111`。

```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
@@ -1,5 +1,7 @@
 #include "HWComposer.h"
 
+#include <android-base/properties.h>
+#include <sstream>
 #include <compositionengine/CompositionEngine.h>
@@ -265,6 +267,28 @@
+namespace {
+
+// 读 persist.sys.sf.demo.vsync_config_whitelist
+// 返回空表示不过滤
+std::vector<nsecs_t> readVsyncWhitelist() {
+    std::vector<nsecs_t> out;
+    std::string raw =
+            android::base::GetProperty("persist.sys.sf.demo.vsync_config_whitelist", "");
+    if (raw.empty()) return out;
+    std::stringstream ss(raw);
+    std::string item;
+    while (std::getline(ss, item, ',')) {
+        if (item.empty()) continue;
+        nsecs_t v = static_cast<nsecs_t>(std::strtoll(item.c_str(), nullptr, 10));
+        if (v > 0) out.push_back(v);
+    }
+    return out;
+}
+
+} // namespace
+
 std::vector<HWComposer::HWCDisplayMode> HWComposer::getModes(PhysicalDisplayId displayId) const {
     RETURN_IF_INVALID_DISPLAY(displayId, {});
 
+    const auto whitelist = readVsyncWhitelist();
     const auto hwcDisplayId = mDisplayData.at(displayId).hwcDisplay->getId();
@@ -282,6 +306,14 @@
     modes.reserve(configIds.size());
     for (auto configId : configIds) {
+        const nsecs_t vsyncPeriod =
+                getAttribute(hwcDisplayId, configId, hal::Attribute::VSYNC_PERIOD);
+        // ===== 定制：白名单过滤 config =====
+        if (!whitelist.empty() &&
+            std::find(whitelist.begin(), whitelist.end(), vsyncPeriod) == whitelist.end()) {
+            continue;
+        }
+        // ===== 定制结束 =====
 #ifdef MTK_MIRROR_SUPPORT
         getAttribute(hwcDisplayId, configId, (hal::Attribute) 9526);
 #endif
         modes.push_back(HWCDisplayMode{
                 .hwcId = configId,
                 .width = getAttribute(hwcDisplayId, configId, hal::Attribute::WIDTH),
                 .height = getAttribute(hwcDisplayId, configId, hal::Attribute::HEIGHT),
-                .vsyncPeriod = getAttribute(hwcDisplayId, configId, hal::Attribute::VSYNC_PERIOD),
+                .vsyncPeriod = vsyncPeriod,
                 .dpiX = getAttribute(hwcDisplayId, configId, hal::Attribute::DPI_X),
```

### 5.2 方案 C：调试用周期覆盖

属性：`persist.sys.sf.demo.vsync_period_override`，值为纳秒，`0` 表示关闭。

```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
@@ -333,6 +333,16 @@
 status_t HWComposer::getDisplayVsyncPeriod(PhysicalDisplayId displayId,
                                            nsecs_t* outVsyncPeriod) const {
     RETURN_IF_INVALID_DISPLAY(displayId, 0);
 
+    // ===== 定制：调试用周期覆盖，仅观察 SF 调度行为 =====
+    const nsecs_t override =
+            android::base::GetIntProperty("persist.sys.sf.demo.vsync_period_override", 0);
+    if (override > 0) {
+        ALOGW("[VSync] FORCING period %" PRId64 " ns (hardware NOT changed)", override);
+        *outVsyncPeriod = override;
+        return NO_ERROR;
+    }
+    // ===== 定制结束 =====
+
     if (!isVsyncPeriodSwitchSupported(displayId)) {
```

**注意**：这个覆盖放在能力闸门**之前**，因为调试时可能想在没有 VSYNC_PERIOD_SWITCH 能力的设备上模拟。这进一步说明它是纯调试工具，与产品路径无关。

### 5.3 逐段讲解

**为什么 A 方案要先读一次 whitelist**：`readVsyncWhitelist()` 每次 `getModes` 调用一次，而不是每个 config 读一次。`getModes` 的调用频率低于逐帧，开销可忽略。

**为什么 A 方案用 `continue` 而不是 `erase`**：在组装循环里直接跳过，避免二次遍历；且 `modes` 是按顺序 push 的，跳过即过滤。

**为什么 A 方案要把 `vsyncPeriod` 提出来**：避免 `getAttribute` 调两次（原代码在 push 时调一次，过滤时又调一次）。HAL 调用是跨进程的，能省则省。

**为什么 C 方案打 ALOGW 而不是 ALOGI**：这是异常状态，必须显眼。日志里明确写 `hardware NOT changed`，防止误以为是真实周期。

### 5.4 两个方案的关系

| 组合 | 效果 |
|---|---|
| 只开 A | 上层只能选白名单档位，硬件真实切换 |
| 只开 C | SF 认为周期是 X，硬件不变（调试） |
| A + C | **不要同时开**，会互相干扰，语义混乱 |

---

## 六、集成与编译

### 6.1 编译

```bash
cd /path/to/aosp
source build/envsetup.sh && lunch <产品>
mmm frameworks/native/services/surfaceflinger -j$(nproc)
```

`HWComposer.cpp` 属于 `libsurfaceflinger`，编 SF 会带上。

### 6.2 部署

```bash
adb root && adb remount
adb push out/target/product/<产品>/system/bin/surfaceflinger /system/bin/
adb shell stop surfaceflinger && adb shell start surfaceflinger
```

### 6.3 验证白名单装载

```bash
adb shell setprop persist.sys.sf.demo.vsync_config_whitelist "16666666"
adb shell dumpsys SurfaceFlinger | grep -A20 "Display Modes\|supported modes"
```

**预期**：只剩一个 60Hz（16666666 ns）档位。

---

## 七、验证方法

### 7.1 确认周期真的变了

```bash
# 1. 清空白名单，记录全部档位
adb shell setprop persist.sys.sf.demo.vsync_config_whitelist ""
adb shell dumpsys SurfaceFlinger | grep -i "vsync\|mode" > /tmp/all.txt

# 2. 只留 90Hz
adb shell setprop persist.sys.sf.demo.vsync_config_whitelist "11111111"
adb shell dumpsys SurfaceFlinger | grep -i "vsync\|mode" > /tmp/filtered.txt

# 3. 对比
diff /tmp/all.txt /tmp/filtered.txt
```

### 7.2 测实际帧间隔

```bash
adb shell dumpsys SurfaceFlinger --latency SurfaceView > /tmp/latency.txt
```

取相邻帧的 present 时间，求平均差值：

- 60Hz 应为 ~16.67ms
- 90Hz 应为 ~11.11ms
- 120Hz 应为 ~8.33ms

**若 dumpsys 报告周期是 11.11ms 但实测间隔仍是 16.67ms，说明踩了「伪造返回值」的坑**。

### 7.3 验证切频不撕裂

```bash
adb shell dumpsys SurfaceFlinger | grep -i "missed\|jank"
```

切换前后各采样 5 秒，比较 jank 计数。正常切换会有 1-2 帧的抖动，超过 5 帧说明时间线有问题。

### 7.4 数据口径

| 指标 | 口径 | 工具 |
|---|---|---|
| 报告周期 | `getDisplayVsyncPeriod` 返回值 | `dumpsys SurfaceFlinger` |
| 实测周期 | 相邻 present 时间差的均值 | `--latency` 采样 |
| 切频耗时 | 从请求到 timeline 完成 | Perfetto（`SetActiveConfig` 切片） |
| 切频抖动 | 切换窗口内的 jank 帧数 | `dumpsys` + FrameTimeline |

---

## 八、排错表

| 现象 | 原因 | 定位 | 解决 |
|---|---|---|---|
| 白名单不生效 | 属性值格式错（如带了 Hz 而非 ns） | `getprop` 看值 | 用纳秒值 |
| 全部档位消失 | 白名单值不匹配任何 config | 先打印所有 `vsyncPeriod` | 按实际枚举值填 |
| 设了覆盖但周期没变 | 覆盖位置在能力闸门之后 | 看日志有无 `FORCING period` | 确认补丁位置 |
| 画面撕裂 | 伪造了返回值 | 对比实测间隔与报告值 | 改用 A 方案 |
| 切频黑屏 | B 方案拦截导致 timeline 缺失 | 日志看 `setActiveConfigWithConstraints` 错误 | 改用 A 方案 |
| 多屏周期互相影响 | 白名单对全部 display 生效 | `dumpsys` 看各屏 config | 按 displayId 加过滤 |
| 切频后动画抖动 | 周期变了但动画时长没重算 | Perfetto 看 vsync 分布 | 属正常过渡，确认 2 帧内恢复 |
| 属性读写被拒 | SELinux | `dmesg \| grep avc` | 加 property_contexts |

---

## 九、风险与回退

### 9.1 风险

| 风险 | 等级 | 说明 |
|---|---|---|
| 时间线错乱 | 高 | 伪造周期导致调度与硬件不同步 |
| 切频黑屏 | 高 | 拦截 setActiveMode 导致 timeline 缺失 |
| 上层选不到档位 | 中 | 白名单误配，应用请求的帧率被拒 |
| 多屏不同步 | 中 | 各屏独立过滤，可能选到不同周期 |
| 功耗增加 | 低 | 白名单只减不增，一般省电 |

### 9.2 回退

1. **A 方案回退**：`setprop persist.sys.sf.demo.vsync_config_whitelist ""`，下次 `getModes`（切屏或亮灭屏）恢复全部档位。
2. **C 方案回退**：`setprop persist.sys.sf.demo.vsync_period_override 0`，下一次查询即恢复。
3. **代码回退**：两处都是独立 `if` 块，删除即还原。

### 9.3 上线检查

- [ ] 白名单默认空
- [ ] 覆盖开关默认 0
- [ ] 生产版本是否保留调试覆盖（建议用 `#ifdef` 剔除）
- [ ] 多屏场景已验证
- [ ] 切频过程无黑屏、无 tearing

---

## 十、延伸问答

### Q1：为什么 `getDisplayVsyncPeriod` 要检查 `isVsyncPeriodSwitchSupported`？

因为「查询当前周期」这个能力本身依赖 HAL 支持 `VSYNC_PERIOD_SWITCH`。不支持该能力的 HAL 可能不实现 `getDisplayVsyncPeriod`，直接调用会返回错误。这个闸门避免了向老 HAL 发不支持的请求。

### Q2：`setActiveModeWithConstraints` 返回的 timeline 里有什么？

`VsyncPeriodChangeTimeline` 包含 `newVsyncAppliedTimeNanos`（新周期生效时刻）和 `refreshRequired`（是否需要立即刷新）。SF 用前者调整接下来几帧的 vsync 偏移，用后者决定是否强制一次 repaint。缺了它，SF 只能猜，容易在切换点丢帧。

### Q3：`getModes` 过滤后，`DisplayModeDirector` 会不会报错？

不会。`DisplayModeDirector` 拿到的就是过滤后的列表，它按列表里的档位投票。如果应用请求的帧率不在列表里，会选最近的合法值（`FrameRateOverride` 机制）。这是安全降级，不是错误。

### Q4：`configGroup` 是什么，过滤时要注意吗？

`CONFIG_GROUP` 把分辨率相同但刷新率不同的 config 分到一组，切换时同组内切换可以无缝（seamless）。过滤时如果只保留组内一个 config，该组仍可无缝切换（因为只剩一个，不需要切）。若保留多个，要确保同组的都保留，否则可能破坏 seamless 属性。

### Q5：`MTK_MIRROR_SUPPORT` 里的 `getAttribute(..., 9526)` 是什么？

`9526` 是 MTK 私有扩展的属性码，AOSP 的 `hal::Attribute` 枚举里没有这个值（标准枚举到 `CONFIG_GROUP` 为止）。从上下文看它在镜像场景下被调用，具体语义需查 MTK 的 Composer 实现文档。**定制时不要依赖这个值**，它随时可能变。

### Q6：能不能用 `Surface.setFrameRate` 达到同样效果？

`Surface.setFrameRate` 是**应用声明期望帧率**，走 `FrameRateOverrideMappings`，不改变物理刷新周期，只影响 SF 的合成节奏与 vsync 选择。它和本文讨论的「改物理周期」是不同层次的机制。若需求是「让应用以 90fps 出内容」，用 `setFrameRate`；若需求是「让屏幕硬件跑 90Hz」，才需要本文的方案。

---

## 附：本文引用行号汇总

| 文件 | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp` | 267-293 | `getModes` config 列表组装 |
| 同上 | 328-330 | `isVsyncPeriodSwitchSupported` |
| 同上 | 333-347 | `getDisplayVsyncPeriod` 查询 |
| 同上 | 337 | 能力闸门 |
| 同上 | 345 | 周期出参赋值 |
| 同上 | 605-616 | `setActiveModeWithConstraints` |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
