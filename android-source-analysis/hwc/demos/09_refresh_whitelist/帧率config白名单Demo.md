# 帧率 config 白名单 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 场景 9「帧率 config 白名单」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。
> **一句话结论**：限制可选帧率要在 **`HWComposer::getModes`（`HWComposer.cpp:267-293`）组装 config 列表时过滤**，而不是在 `setActiveModeWithConstraints`（`行 605-616`）里拦截。后者会让 SF 拿不到 `VsyncPeriodChangeTimeline`，切频期间可能黑屏或卡顿。前者只是让上层看不到某些档位，`DisplayModeDirector` 会自动选最近的合法值。

---

## 一、场景与需求

### 1.1 帧率决策是谁做的

Android 的刷新率不是「应用说要多少就是多少」，而是一套投票机制：

```
应用 Surface.setFrameRate 声明期望
  → DisplayModeDirector 收集所有投票（应用、系统、触摸、视频等）
      → 综合策略选出 config
          → SF 调 setActiveModeWithConstraints
```

三层参与：

| 层 | 角色 | 能否直接定结果 |
|---|---|---|
| 应用 | 声明期望（`setFrameRate`） | 否，只是投票 |
| DisplayModeDirector | 汇总投票、应用策略 | 是（决定 config） |
| HWComposer | 执行切换、返回时间线 | 否 |

### 1.2 为什么需要白名单

**产品限制**：

- 车机仪表屏固定 60Hz（车规要求稳定，不允许动态切频）。
- 省电机型只开放 60Hz，120Hz 仅营销版本开放。
- 某些屏在特定分辨率下只有固定刷新率，不允许切换。

**问题规避**：

- 某块屏的 90Hz 模式有闪烁问题，产品上线前先屏蔽。
- 第三方屏的 EDID 声明了不支持的刷新率，切过去黑屏。

**测试需求**：

- 压测时锁定 60Hz，排除刷新率波动的干扰。
- 对比测试：同一场景下 60Hz vs 120Hz 的功耗差异。

### 1.3 手机视角

- **省电模式**：系统策略层已支持降频，但产品可能要求更严格（直接不暴露高刷档位）。
- **游戏锁帧**：游戏要求稳定 60fps，避免 120Hz 下帧率波动。这属于 `FrameRateOverride`，不是 config 限制。
- **屏幕个体差异**：同型号不同批次的屏，支持的档位可能不同（由 EDID 决定），需要按实际能力过滤。

### 1.4 车机 / DVR 视角

- **仪表屏锁 60Hz**：最关键。仪表显示车速等安全信息，刷新率变化会导致指针抖动。
- **中控屏档位管理**：导航时 60Hz、视频时 60Hz、静止时 30Hz，不允许更高档位（省电+散热）。
- **倒车影像**：要求固定高刷（如 60Hz 恒定），不允许动态切换。
- **多屏周期协调**：主屏 60Hz、副屏 50Hz 时，某些 DPU 要求周期成整数比，需要限制档位组合。

### 1.5 验收指标

| 指标 | 目标 |
|---|---|
| 白名单内档位可选 | 应用请求后能切过去 |
| 白名单外档位不可选 | 请求被忽略，回落到最近合法值 |
| 切换不黑屏 | timeline 正常返回 |
| 多屏可独立配置 | 各屏白名单互不影响 |
| 可回退 | 清空属性即恢复全部档位 |

---

## 二、AOSP 原生实现全景

### 2.1 config 列表的来源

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

**这是「硬件实际支持什么」的唯一权威来源**。configId 由 HAL 枚举，每个 configId 对应一组 (分辨率, 刷新率, DPI)。

关键字段：

| 字段 | 用途 |
|---|---|
| `hwcId` | 传给 HAL 的 config 标识 |
| `vsyncPeriod` | 周期纳秒值，60Hz = 16666666 |
| `configGroup` | 同组内可无缝切换 |
| `width` / `height` | 分辨率 |

### 2.2 切换接口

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

**为什么不能在这里拦截**：

- `outTimeline` 由 HAL 回填「新周期何时生效」与「是否需要刷新」。
- SF 依赖 timeline 调整后续几帧的 vsync 相位。
- 如果 SF 请求 config A，你偷偷换成 config B，HAL 返回的是 B 的 timeline，而 SF 以为切到 A，相位计算全错。
- 结果：切换瞬间黑屏、画面撕裂、帧丢失。

### 2.3 上层如何选

`DisplayModeDirector` 收集各方投票，在可用 config 列表里选。

- 若应用请求 90Hz 而列表里没有 90Hz 的 config，`DisplayModeDirector` 会选**最近的合法值**（如 60Hz 或 120Hz），并可能通过 `FrameRateOverride` 让应用以 90fps 出内容（在 120Hz 屏上）。
- 这是**安全降级**，不会报错。

### 2.4 时序

```mermaid
sequenceDiagram
    participant APP as 应用
    participant DMD as DisplayModeDirector
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant HAL as Composer HAL
    APP->>DMD: setFrameRate 90
    DMD->>HWC: getModes 取可用列表
    HWC->>HAL: getDisplayConfigs
    HAL-->>HWC: configId 列表
    HWC-->>DMD: HWCDisplayMode 列表
    DMD->>DMD: 投票与选档
    DMD->>SF: 选定 configId
    SF->>HWC: setActiveModeWithConstraints
    HWC->>HAL: setActiveConfigWithConstraints
    HAL-->>SF: timeline
    SF->>SF: 按 timeline 调整相位
```

---

## 三、原生能力边界

### 3.1 能做什么

| 能力 | 落点 |
|---|---|
| 枚举硬件支持的所有 config | `getModes` |
| 按应用请求选档 | `DisplayModeDirector` |
| 无缝切换（同 configGroup） | `setActiveModeWithConstraints` |
| 应用层帧率覆盖 | `FrameRateOverrideMappings` |
| 系统策略降频 | 省电模式、热限流 |

### 3.2 做不到什么

1. **没有「禁用某个 config」的配置**。HAL 报告什么就是什么。
2. **没有按应用限制**。`DisplayModeDirector` 只投票不鉴权。
3. **没有按屏类型区分**。所有物理屏走同一套逻辑。
4. **没有办法强制固定周期**（除省电模式等系统策略）。

### 3.3 为什么不做

AOSP 假设「HAL 报告的 config 都是可用的」。硬件有 bug 应该修 HAL，而不是在上层屏蔽。且屏蔽 config 是一种产品策略，AOSP 不预设。

---

## 四、定制方案设计

### 4.1 方案 A：`getModes` 白名单过滤（推荐）

在组装 `modes` 时跳过不在白名单的 configId 或 vsyncPeriod。

- **优点**：上层永远看不到被禁档位，`DisplayModeDirector` 自动选合法值；不影响 timeline。
- **缺点**：只能限制「可选集合」，不能强制「必须选某个」。

### 4.2 方案 B：`setActiveModeWithConstraints` 拦截

- **优点**：能强制结果。
- **缺点**：**timeline 错乱**，见 2.2。**不推荐**。

### 4.3 方案 C：`DisplayModeDirector` 层过滤投票

在策略层忽略某些请求。

- **优点**：能按应用/场景控制。
- **缺点**：`DisplayModeDirector` 在 Java 侧（`frameworks/base`），改的是系统服务，影响面大。

### 4.4 方案 D：应用层 `FrameRateOverride`

用 `Surface.setFrameRate` 的兼容模式限制应用实际帧率。

- **优点**：不改底层，风险最低。
- **缺点**：只影响该应用的合成节奏，物理刷新率仍可能变。

### 4.5 对比

| 维度 | A getModes | B 拦截切换 | C Director | D Override |
|---|---|---|---|---|
| timeline 正确 | ✅ | ❌ | ✅ | ✅ |
| 粒度 | 按屏/周期 | 按屏/周期 | 按应用 | 按应用 |
| 改动位置 | native | native | Java 系统服务 | 应用/框架 |
| 风险 | 低 | **高** | 中 | 低 |
| 推荐 | **产品限制档位** | 禁用 | 按应用限制 | 应用级限帧 |

**组合建议**：A 限制硬件档位 + D 限制应用帧率。

---

## 五、完整实现

### 5.1 属性设计

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.sf.demo.refresh_whitelist` | `""` | 允许的 vsyncPeriod（ns），逗号分隔；空表示全允许 |
| `persist.sys.sf.demo.refresh_fixed_period` | `0` | 强制固定周期（ns），0 表示不强制 |

### 5.2 补丁

```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
@@ -1,5 +1,8 @@
 #include "HWComposer.h"
 
+#include <android-base/properties.h>
+#include <sstream>
+#include <vector>
@@ -264,6 +267,30 @@
+namespace {
+
+// 读 persist.sys.sf.demo.refresh_whitelist，空表示不过滤
+std::vector<nsecs_t> readRefreshWhitelist() {
+    std::vector<nsecs_t> out;
+    std::string raw =
+            android::base::GetProperty("persist.sys.sf.demo.refresh_whitelist", "");
+    if (raw.empty()) return out;
+    std::stringstream ss(raw);
+    std::string item;
+    while (std::getline(ss, item, ',')) {
+        if (item.empty()) continue;
+        const nsecs_t v = static_cast<nsecs_t>(std::strtoll(item.c_str(), nullptr, 10));
+        if (v > 0) out.push_back(v);
+    }
+    return out;
+}
+
+bool isPeriodAllowed(const std::vector<nsecs_t>& whitelist, nsecs_t period) {
+    if (whitelist.empty()) return true;
+    for (const auto p : whitelist) {
+        // 允许 ±1% 误差（不同 HAL 的纳秒取整方式不同）
+        if (std::llabs(period - p) * 100 <= p) return true;
+    }
+    return false;
+}
+
+} // namespace
+
 std::vector<HWComposer::HWCDisplayMode> HWComposer::getModes(PhysicalDisplayId displayId) const {
     RETURN_IF_INVALID_DISPLAY(displayId, {});
 
+    const auto whitelist = readRefreshWhitelist();
     const auto hwcDisplayId = mDisplayData.at(displayId).hwcDisplay->getId();
@@ -281,6 +308,16 @@
     modes.reserve(configIds.size());
     for (auto configId : configIds) {
+        const nsecs_t period =
+                getAttribute(hwcDisplayId, configId, hal::Attribute::VSYNC_PERIOD);
+        // ===== 定制：白名单过滤 =====
+        if (!isPeriodAllowed(whitelist, period)) {
+            ALOGI("[Refresh] display=%" PRIu64 " config=%d period=%" PRId64 " filtered",
+                  static_cast<uint64_t>(displayId), configId, period);
+            continue;
+        }
+        // ===== 定制结束 =====
 #ifdef MTK_MIRROR_SUPPORT
         getAttribute(hwcDisplayId, configId, (hal::Attribute) 9526);
 #endif
```

### 5.3 逐段讲解

**为什么允许 ±1% 误差**：不同 HAL 对 `16666666` 与 `16666667` 的取整不一致，精确匹配会误杀。1% 足够覆盖取整差异，又不会误放 90Hz（11111111 与 60Hz 差 50%）。

**为什么用 vsyncPeriod 而非 configId 做白名单**：configId 由 HAL 分配，不同机器/版本可能不同。vsyncPeriod 是物理量（纳秒），跨平台稳定。代价是同一周期可能有多个 config（不同分辨率），会被一起放行——通常这正是想要的。

**为什么在 `getAttribute` 之前算 period**：原代码在 `push_back` 里调 `getAttribute(VSYNC_PERIOD)`，若在此之前过滤，需要先取一次。为避免重复调用，把 period 提出来复用。

**为什么过滤后要打日志**：产品限制档位是重要行为，必须可观测。日志带 display、configId、period，便于确认「哪些档位被屏蔽」。

### 5.4 固定周期的实现（`refresh_fixed_period`）

若属性非 0，则只保留该周期的 config：

```cpp
if (fixedPeriod > 0 && std::llabs(period - fixedPeriod) * 100 > fixedPeriod) {
    continue;
}
```

**注意**：如果硬件没有该周期的 config，会导致 `modes` 为空，SF 拿不到任何可用模式，可能直接崩溃或黑屏。**必须保证固定的周期在硬件支持范围内**，建议加兜底：若过滤后为空，则不过滤并打 `ALOGE`。

---

## 六、集成与编译

### 6.1 编译

```bash
cd /path/to/aosp
source build/envsetup.sh && lunch <产品>
mmm frameworks/native/services/surfaceflinger -j$(nproc)
```

### 6.2 部署

```bash
adb root && adb remount
adb push out/target/product/<产品>/system/bin/surfaceflinger /system/bin/
adb shell stop surfaceflinger && adb shell start surfaceflinger
```

### 6.3 需要触发重新枚举

`getModes` 的结果通常在 SF 启动或热插拔时缓存。改属性后若不生效，可：

```bash
# 触发一次显示重新配置（如切换分辨率或亮灭屏）
adb shell input keyevent KEYCODE_SLEEP
adb shell input keyevent KEYCODE_WAKEUP
```

---

## 七、验证方法

### 7.1 查看可用档位

```bash
adb shell dumpsys SurfaceFlinger | grep -A30 "Display Modes"
```

或查看具体 display：

```bash
adb shell dumpsys SurfaceFlinger | grep -B2 -A10 "activeMode"
```

### 7.2 验证过滤

```bash
# 1. 基线（全部档位）
adb shell setprop persist.sys.sf.demo.refresh_whitelist ""
adb shell dumpsys SurfaceFlinger | grep -c "vsyncPeriod\|mode"

# 2. 只留 60Hz
adb shell setprop persist.sys.sf.demo.refresh_whitelist "16666666"
adb shell input keyevent KEYCODE_SLEEP
adb shell input keyevent KEYCODE_WAKEUP
adb shell dumpsys SurfaceFlinger | grep -c "vsyncPeriod\|mode"
```

**预期**：过滤后档位数量减少。

### 7.3 验证应用请求被降级

```bash
# 用一个小工具调用 Surface.setFrameRate(90)
# 观察实际刷新率
adb shell dumpsys SurfaceFlinger --latency SurfaceView
```

**预期**：实际周期为 16.67ms（60Hz），而非 11.11ms。

### 7.4 数据口径

| 指标 | 口径 |
|---|---|
| 可用档位数 | `dumpsys` 中 config 数量 |
| 过滤命中数 | 日志 `[Refresh] ... filtered` 条数 |
| 实际刷新率 | `--latency` 相邻帧间隔倒数 |
| 切换成功率 | 请求切换后 timeline 是否正常返回 |

---

## 八、排错表

| 现象 | 原因 | 定位 | 解决 |
|---|---|---|---|
| 档位未减少 | `getModes` 结果被缓存 | 亮灭屏触发重新枚举 | 或重启 SF |
| 全部档位消失 | 白名单值不匹配任何 config | 先打印实际 period 列表 | 按实际值填 |
| 黑屏 | 过滤后 modes 为空 | 日志看是否全被 filtered | 加兜底逻辑 |
| 应用请求高刷无效 | 被白名单过滤 | 日志 | 属预期行为 |
| 90Hz 屏只剩 60Hz | 白名单误填 | 对比 `16666666` vs `11111111` | 修正数值 |
| 多屏互相影响 | 白名单对全部 display 生效 | 日志中 display 字段 | 按 displayId 扩展 |
| 切频仍卡顿 | 用了方案 B 拦截 | 看 timeline 是否为空 | 改回方案 A |

---

## 九、风险与回退

### 9.1 风险

| 风险 | 等级 | 说明 |
|---|---|---|
| 黑屏 | 高 | 过滤后无可用 config |
| 应用帧率不达预期 | 中 | 被静默降级 |
| 多屏不一致 | 中 | 各屏过滤后档位不同 |
| 无缝切换失效 | 低 | 同 configGroup 被拆散 |

### 9.2 回退

```bash
adb shell setprop persist.sys.sf.demo.refresh_whitelist ""
```

清空后下次枚举恢复全部档位。代码可保留。

### 9.3 上线检查

- [ ] 白名单默认空
- [ ] 过滤后至少保留一个 config（加兜底）
- [ ] 多屏场景各屏均已验证
- [ ] 应用请求高刷时的降级行为已确认（不报错、不卡死）
- [ ] 车机产品确认固定周期符合车规

---

## 十、延伸问答

### Q1：`configGroup` 被拆散会怎样？

同组内的 config 可以无缝切换（不黑屏、不重配）。若白名单只保留了组内的部分 config，组仍然存在，切换仍无缝。但如果某组的所有 config 都被过滤，该组消失，原本依赖它的无缝切换会变成非无缝（可能闪一下）。

### Q2：为什么 `DisplayModeDirector` 不报错？

它的设计是「在可用集合里选最优」。集合里没有目标值，就选最近的。这是**容错设计**，不是缺陷。若产品希望「应用请求被拒时得到通知」，需要在应用层处理（`setFrameRate` 无回调，只能查询实际值）。

### Q3：能否按应用限制最高帧率？

可以，但不在 `getModes` 层（那里不知道应用）。做法：

1. 在 `DisplayModeDirector` 的投票处理里，按调用者 uid 限制 vote 上限。
2. 或用 `FrameRateOverrideMappings` 把某应用的帧率强制映射到 60。

前者在 Java 侧（`frameworks/base/services/core/java/com/android/server/display/`），后者在 SF 的 Scheduler 里。

### Q4：`vsyncPeriod` 的纳秒值怎么算？

`period_ns = 1e9 / refresh_hz`。常见值：

| 刷新率 | 周期 ns |
|---|---|
| 60Hz | 16666666 |
| 90Hz | 11111111 |
| 120Hz | 8333333 |
| 144Hz | 6944444 |
| 30Hz | 33333333 |

注意 HAL 可能返回 `16666667` 等取整变体，所以白名单要允许误差。

### Q5：为什么不在 HAL 层屏蔽 config？

可以，而且更彻底（`getDisplayConfigs` 直接不返回被禁的）。但：

- 改 HAL 需要厂商配合，周期长。
- HAL 的 config 列表来自显示驱动/EDID，改动可能影响其他模块。
- SF 侧过滤可以快速验证方案，确认有效后再推动 HAL 改。

### Q6：固定 60Hz 对功耗有多大影响？

通常**降低**功耗（高刷屏在 60Hz 下刷新次数少），但若面板在 60Hz 下效率更低（部分 LTPO 屏），可能反而升高。必须实测。车机场景还要考虑面板的 DC 调光/闪烁特性——某些屏在非原生刷新率下会有可见闪烁。

---

## 附：本文引用行号汇总

| 文件 | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp` | 267-293 | `getModes` 组装 config 列表 |
| 同上 | 281-289 | `HWCDisplayMode` 各字段赋值 |
| 同上 | 605-616 | `setActiveModeWithConstraints` |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
