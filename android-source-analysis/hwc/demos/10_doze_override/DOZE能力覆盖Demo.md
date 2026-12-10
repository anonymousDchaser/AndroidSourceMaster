# DOZE 能力覆盖 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 场景 10「DOZE 能力覆盖」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。
> **一句话结论**：`HWComposer::setPowerMode`（`HWComposer.cpp:555-603`）在 `supportsDoze` 为假时把 `mode` 降级成 `ON`（`行 586-587`）。**这是全表风险最高的改法**——绕过能力判定会让不支持低功耗刷新的面板进入 DOZE，结果是黑屏、闪烁甚至面板损伤。本文给的是「如何在确认硬件真的支持时安全放行」，而不是「如何强行忽略 HAL 的否定」。

---

## 一、场景与需求

### 1.1 电源四态

HWC 的 `PowerMode` 有四个值：

| 模式 | 语义 | 典型触发 |
|---|---|---|
| `OFF` | 完全关闭 | 灭屏、关机 |
| `ON` | 正常刷新 | 亮屏使用 |
| `DOZE` | 低功耗刷新（AOD） | 息屏显示时间/通知 |
| `DOZE_SUSPEND` | 更低功耗，仅极低频刷新 | 深度待机 |

DOZE 与 DOZE_SUSPEND 依赖面板的 **LTPO / PSR（Panel Self Refresh）** 能力——面板自己能维持画面，不需要 DPU 持续扫描。不支持的面板进入 DOZE 会：

- 画面冻结在最后一帧（无法更新 AOD 内容）
- 或直接黑屏（面板拒绝低功耗模式）
- 或闪烁（时序不匹配）

### 1.2 为什么需要「覆盖」

正常情况下不需要——`supportsDoze` 由 HAL 如实上报。需要覆盖的场景：

| 场景 | 真实原因 | 正确做法 |
|---|---|---|
| AOD 不显示 | HAL 错误上报 `supportsDoze=false` | **修 HAL**，不是覆盖 |
| 产品要 AOD 但屏不支持 | 硬件确实不支持 | 用软件方案（非 DOZE） |
| 车机待机功耗 | 需要深度低功耗 | 确认面板能力后放行 |
| 调试 | 想看 DOZE 下的行为 | 临时覆盖，仅调试 |

**关键判断**：如果 HAL 说 false 而硬件实际支持，那是 HAL 的 bug；如果硬件确实不支持，覆盖必然出问题。

### 1.3 手机视角

- **AOD 息屏显示**：需要 DOZE。若 AOD 不亮，先查 `supportsDoze`。
- **常亮显示**：同样依赖 DOZE。
- **省电待机**：DOZE_SUSPEND 降低待机功耗。

### 1.4 车机 / DVR 视角

- **车机待机**：熄火后进入低功耗待机，需要 DOZE_SUSPEND 维持极低功耗。
- **仪表屏常亮**：某些设计要求仪表在熄火后仍显示关键信息（如车门未关提示），需要 DOZE。
- **DVR 停车监控**：熄火后录制，屏幕需进入 DOZE 省电。
- **车规温度**：DOZE 状态下功耗低、发热少，符合车规要求。

### 1.5 验收指标

| 指标 | 目标 |
|---|---|
| DOZE 下画面正确 | AOD 内容能更新，不冻结 |
| 无闪烁 | 进入/退出 DOZE 无可见闪烁 |
| 功耗达标 | DOZE 下电流符合产品规格 |
| 可恢复 | 退出 DOZE 后正常亮屏 |
| 不损伤面板 | 长时间 DOZE 无残影/烧屏 |

---

## 二、AOSP 原生实现全景

### 2.1 完整函数

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 555-603（节选核心段）
status_t HWComposer::setPowerMode(PhysicalDisplayId displayId, hal::PowerMode mode) {
    RETURN_IF_INVALID_DISPLAY(displayId, BAD_INDEX);
    if (mode == hal::PowerMode::OFF) {
        setVsyncEnabled(displayId, hal::Vsync::DISABLE);                        // 行 559
    }
    const auto& displayData = mDisplayData[displayId];
    auto& hwcDisplay = displayData.hwcDisplay;
    switch (mode) {
        case hal::PowerMode::OFF:                                               // 行 565
        case hal::PowerMode::ON:                                                // 行 566
            { auto error = hwcDisplay->setPowerMode(mode);                        // 行 569
              if (error != hal::Error::NONE) { LOG_HWC_ERROR("setPowerMode", error, displayId); } }
            break;
        case hal::PowerMode::DOZE:                                              // 行 576
        case hal::PowerMode::DOZE_SUSPEND:                                      // 行 577
            {
                bool supportsDoze = false;
                auto error = hwcDisplay->supportsDoze(&supportsDoze);           // 行 581
                if (!supportsDoze) mode = hal::PowerMode::ON;                    // 行 587
                error = hwcDisplay->setPowerMode(mode);                          // 行 590
            }
            break;
        default:
            ALOGV("setPowerMode: Not calling HWC");
            break;
    }
    return NO_ERROR;
}
```

### 2.2 逐段解析

**`行 559`：关屏先关 VSync**

```cpp
if (mode == hal::PowerMode::OFF) {
    setVsyncEnabled(displayId, hal::Vsync::DISABLE);
}
```

这是**硬约束**：灭屏时必须先停 VSync，否则 HAL 可能持续产生 vsync 中断，唤醒 CPU。这个顺序不能改。

**`行 565-569`：OFF/ON 直通**

不查询能力，直接下发。因为所有面板都支持 ON 和 OFF。

**`行 576-590`：DOZE 系列要过能力闸门**

```cpp
bool supportsDoze = false;
auto error = hwcDisplay->supportsDoze(&supportsDoze);   // 行 581
if (!supportsDoze) mode = hal::PowerMode::ON;            // 行 587
error = hwcDisplay->setPowerMode(mode);                  // 行 590
```

- `行 581`：问 HAL「这块屏支持 DOZE 吗」。
- `行 587`：不支持就把 mode 改成 ON（**静默降级**，不报错）。
- `行 590`：下发最终 mode。

**注意**：`行 581` 的错误只记日志（`LOG_HWC_ERROR`），不影响流程——查询失败时 `supportsDoze` 保持 false，仍会降级。这是保守设计。

### 2.3 `supportsDoze` 的来源

`hwcDisplay->supportsDoze()` 最终调用 Composer HAL 的 `getDozeSupport(display)`，返回值来自厂商实现。厂商通常根据：

- 面板型号（是否 LTPO/PSR）
- 显示驱动能力
- 产品配置（是否启用 AOD）

所以「HAL 说 false」可能是硬件限制，也可能是产品配置故意关闭——**必须区分**。

### 2.4 与其他模块的关系

| 模块 | 关系 |
|---|---|
| `SurfaceFlinger::setPowerModeInternal` | 上层入口，决定何时调 HWC |
| `Scheduler` | DOZE 下调整 vsync 策略 |
| `DisplayPowerController`（Java） | 电源状态机，决定 ON/DOZE/OFF |
| Panel driver | 最终执行，决定面板行为 |

**关键**：`DisplayPowerController` 也有自己的 DOZE 判定（基于 `DisplayDeviceConfig` 里的 `dozeProxOffset` 等），与 HWC 的 `supportsDoze` 是**两道独立的门**。只改 HWC 侧可能被上层拦住。

### 2.5 时序

```mermaid
sequenceDiagram
    participant DPC as DisplayPowerController
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant HAL as Composer HAL
    participant PANEL as 面板驱动
    DPC->>SF: 请求 DOZE
    SF->>HWC: setPowerMode DOZE
    HWC->>HAL: supportsDoze
    alt HAL 说不支持
        HWC->>HWC: mode 降级为 ON
        HWC->>HAL: setPowerMode ON
        Note over SF: 屏幕保持亮着 DOZE 失效
    else 支持
        HWC->>HAL: setPowerMode DOZE
        HAL->>PANEL: 进入低功耗刷新
    end
```

---

## 三、原生能力边界

### 3.1 能做什么

| 能力 | 说明 |
|---|---|
| 四态电源管理 | OFF/ON/DOZE/DOZE_SUSPEND |
| 能力查询 | `supportsDoze` 问 HAL |
| 安全降级 | 不支持时退 ON，不报错 |
| 灭屏关 VSync | `行 559` 的硬约束 |

### 3.2 做不到什么

1. **不能伪造面板能力**。`supportsDoze` 是 HAL 的答案，覆盖它只是骗过 SF。
2. **不能保证 AOD 内容更新**。即使强行进 DOZE，不支持 PSR 的面板会冻结画面。
3. **不能绕过上层**。`DisplayPowerController` 还有一道门。
4. **没有按场景区分**。只有「支持/不支持」，不区分「AOD」与「深度待机」。

### 3.3 为什么原生保守

DOZE 的失败模式很严重：黑屏、闪烁、面板损伤。AOSP 选择「HAL 说不支持就坚决不进」，把责任推给厂商——厂商必须确认硬件能力才能上报 true。这是**安全默认**的典型设计。

---

## 四、定制方案设计

### 4.1 方案 A：修 HAL（正确做法）

如果硬件实际支持而 HAL 报 false，改 HAL 的 `getDozeSupport` 实现。

- **优点**：从源头解决，所有上层受益。
- **缺点**：需要厂商配合，周期长。

### 4.2 方案 B：在 `setPowerMode` 覆盖 `supportsDoze`（高风险）

```cpp
if (!supportsDoze && allowDozeOverride) {
    supportsDoze = true;
}
```

- **优点**：快速验证。
- **缺点**：若硬件真不支持，后果严重。

### 4.3 方案 C：只覆盖 DOZE，不覆盖 DOZE_SUSPEND

DOZE 的风险低于 DOZE_SUSPEND（后者是深度待机，失败可能无法唤醒）。

- **优点**：风险收窄。
- **缺点**：仍需硬件支持。

### 4.4 方案 D：软件模拟 AOD（不改 HWC）

用普通 ON 模式 + 极低亮度 + 低频刷新模拟 AOD。

- **优点**：不碰电源管理，最安全。
- **缺点**：功耗高于真 DOZE，不是真 AOD。

### 4.5 对比

| 维度 | A 修 HAL | B 全覆盖 | C 只覆盖 DOZE | D 软件模拟 |
|---|---|---|---|---|
| 安全性 | ✅ 最高 | ❌ 最低 | ⚠️ 中 | ✅ 高 |
| 功耗 | ✅ 达标 | 取决于硬件 | 取决于硬件 | ❌ 偏高 |
| 实施周期 | 长 | 短 | 短 | 中 |
| 推荐 | **产品最终方案** | 仅调试 | 临时验证 | 硬件不支持时 |

**决策树**：

```
硬件真的支持 DOZE 吗？
├─ 是 → HAL 为何报 false？
│       ├─ bug → 修 HAL（方案 A）
│       └─ 产品配置关闭 → 改配置，不要覆盖代码
└─ 否 → 需要 AOD 吗？
        ├─ 需要 → 软件模拟（方案 D）
        └─ 不需要 → 什么都不做
```

---

## 五、完整实现

### 5.1 属性设计

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.sf.demo.doze_override` | `0` | 0 关闭；1 仅覆盖 DOZE；2 覆盖 DOZE 与 DOZE_SUSPEND |

### 5.2 补丁

```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
@@ -1,5 +1,7 @@
 #include "HWComposer.h"
 
+#include <android-base/properties.h>
@@ -578,10 +580,24 @@
             {
                 bool supportsDoze = false;
                 auto error = hwcDisplay->supportsDoze(&supportsDoze);
                 if (error != hal::Error::NONE) {
                     LOG_HWC_ERROR("supportsDoze", error, displayId);
                 }
 
+                // ===== 定制：DOZE 能力覆盖 =====
+                if (!supportsDoze) {
+                    const int override =
+                            android::base::GetIntProperty("persist.sys.sf.demo.doze_override", 0);
+                    const bool allowForThisMode =
+                            (override == 1 && mode == hal::PowerMode::DOZE) ||
+                            (override >= 2);
+                    if (allowForThisMode) {
+                        ALOGW("[Doze] OVERRIDE: HAL reports no doze support, "
+                              "forcing mode=%s on display %" PRIu64,
+                              to_string(mode).c_str(), static_cast<uint64_t>(displayId));
+                        supportsDoze = true;
+                    }
+                }
+                // ===== 定制结束 =====
+
                 if (!supportsDoze) {
                     mode = hal::PowerMode::ON;
                 }
```

### 5.3 逐段讲解

**为什么用 `ALOGW` 而不是 `ALOGI`**：这是异常操作，必须显眼。日志里明确写 `OVERRIDE`，便于售后排查「为什么这块屏黑屏了」。

**为什么默认值 0**：保持原生行为。任何非 0 值都需要产品明确决策。

**为什么区分 override=1 与 2**：`DOZE_SUSPEND` 的风险显著高于 `DOZE`（深度待机失败可能无法唤醒），分开控制允许「只开 AOD，不开深度待机」。

**为什么不改 `hwcDisplay->supportsDoze` 而是改局部变量**：局部变量只影响本次调用，不污染其他路径。若改 HAL 对象的状态，可能影响后续查询。

### 5.4 覆盖后的真实风险

| 硬件实际情况 | 覆盖后表现 |
|---|---|
| 真支持，HAL 报 false（bug） | 正常 DOZE，AOD 可用 ✅ |
| 不支持 PSR | 画面冻结在最后一帧，AOD 内容不更新 |
| 面板拒绝低功耗模式 | 黑屏 |
| 时序不匹配 | 闪烁、条纹 |
| 长期低功耗刷新 | 残影、烧屏风险 |

**只有第一种情况覆盖是正确的**。其余都会出问题，且问题可能延迟出现（烧屏要几周）。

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

### 6.3 上层也要放行

若 `DisplayPowerController` 因为产品配置不允许 DOZE，需要同时检查：

```bash
adb shell dumpsys display | grep -i doze
```

确认 `mDozeScreenState`、`dozeBrightness` 等配置存在。必要时修改 `DisplayDeviceConfig` 或 overlay 配置。

---

## 七、验证方法

### 7.1 确认 HAL 的真实能力

```bash
# 看 HWC 的 dump 里是否报告 doze 支持
adb shell dumpsys SurfaceFlinger | grep -i doze
```

或直接看 Composer HAL：

```bash
adb shell lshal debug android.hardware.graphics.composer3.IMonitor/default
```

### 7.2 验证覆盖生效

```bash
adb shell setprop persist.sys.sf.demo.doze_override 1
# 触发息屏
adb shell input keyevent KEYCODE_SLEEP
adb logcat -s SurfaceFlinger | grep "\[Doze\]"
```

**预期**：出现 `OVERRIDE: HAL reports no doze support, forcing mode=DOZE`。

### 7.3 观察实际表现

| 检查项 | 方法 | 通过标准 |
|---|---|---|
| 画面是否冻结 | 息屏后等待 AOD 内容更新（如时间跳分钟） | 时间能更新 |
| 是否黑屏 | 目视 | 有 AOD 画面 |
| 是否闪烁 | 高速摄像或目视 30 秒 | 无可见闪烁 |
| 能否唤醒 | 按电源键 | 正常亮屏 |
| 功耗 | `dumpsys batterystats` | 符合规格 |

### 7.4 长时间稳定性（必做）

```bash
# 保持 DOZE 状态 30 分钟，每 5 分钟检查一次画面
# 结束后立即检查是否有残影
```

残影检测：切到纯灰背景，观察是否有 AOD 内容的痕迹。

---

## 八、排错表

| 现象 | 原因 | 定位 | 解决 |
|---|---|---|---|
| 覆盖后仍不进 DOZE | 上层 `DisplayPowerController` 拦住 | `dumpsys display \| grep -i doze` | 改上层配置 |
| 进 DOZE 后黑屏 | 面板不支持 | 目视 | 撤销覆盖 |
| AOD 内容不更新 | 无 PSR，画面冻结 | 观察时间是否跳 | 撤销覆盖，用软件模拟 |
| 闪烁 | 时序不匹配 | 目视 | 撤销覆盖 |
| 无法唤醒 | DOZE_SUSPEND 失败 | 按电源键无反应 | 用 override=1 只开 DOZE |
| 残影 | 长期低功耗刷新 | 灰背景检查 | 撤销覆盖，评估面板 |
| 功耗反而升高 | 面板在 DOZE 下效率低 | `batterystats` | 撤销覆盖 |
| 日志无 `[Doze]` | 属性未生效或根本没走到 DOZE 分支 | `getprop`、亮度状态 | 确认息屏流程触发 |

---

## 九、风险与回退

### 9.1 风险矩阵（本案例最高）

| 风险 | 等级 | 后果 |
|---|---|---|
| 面板损伤 | **极高** | 长期错误 DOZE 导致烧屏，不可逆 |
| 黑屏无法唤醒 | 高 | 用户无法使用设备 |
| 闪烁 | 高 | 用户体验极差 |
| 功耗超标 | 中 | 车规不合规 |
| 售后成本 | 高 | 烧屏返修 |

### 9.2 回退

```bash
# 立即回退
adb shell setprop persist.sys.sf.demo.doze_override 0
# 或强制亮屏
adb shell input keyevent KEYCODE_WAKEUP
```

代码回退：删除定制块即还原原生降级行为。

### 9.3 上线检查（最严格）

- [ ] 默认值 `0`
- [ ] 已拿到面板规格书，确认支持 PSR/LTPO
- [ ] 已在目标机型上实测 AOD 内容可更新
- [ ] 已连续 DOZE 30 分钟无异常
- [ ] 已检查残影
- [ ] 已测功耗符合规格
- [ ] 已确认唤醒正常
- [ ] 上层 `DisplayPowerController` 配置已同步
- [ ] 有明确的回退预案

**任一项不满足，不要开启。**

---

## 十、延伸问答

### Q1：为什么 `行 559` 灭屏要先关 VSync？

VSync 是 SF 与 HAL 的同步信号。灭屏后若 VSync 仍在跑，HAL 会持续产生中断，CPU 被周期性唤醒，待机功耗显著上升。先关 VSync 是「省电」的第一步，也是「避免无效合成」的必要条件。这个顺序是硬约束，任何定制都不应改动。

### Q2：`supportsDoze` 为 false 时降级到 ON，屏幕会一直亮着吗？

不会一直亮着。`mode = ON` 意味着 HWC 收到的是 ON 指令，但上层的 `DisplayPowerController` 仍可能通过亮度控制把屏幕调暗或关闭背光。DOZE 失效的后果是「无法进入低功耗刷新」，不是「屏幕不熄」。

### Q3：`DOZE` 和 `DOZE_SUSPEND` 的区别是什么？

`DOZE` 是低功耗刷新（面板自刷，CPU 可休眠，但仍有 vsync 可能）；`DOZE_SUSPEND` 是深度待机（vsync 完全停止，仅面板维持画面）。后者功耗更低，但唤醒更慢、失败风险更高。AOD 通常用 DOZE，深度待机用 DOZE_SUSPEND。

### Q4：能否用 `dumpsys` 看到当前电源模式？

```bash
adb shell dumpsys SurfaceFlinger | grep -i "power mode"
```

不同版本输出位置不同，通常在 display 段落。也可看 `adb shell dumpsys display` 的 `mScreenState`。

### Q5：为什么 HAL 会错误上报 `supportsDoze=false`？

常见原因：

1. HAL 实现里该字段硬编码为 false（历史遗留）。
2. 产品配置文件里关闭了 AOD（`config_dozeComponent` 为空）。
3. 面板驱动未正确上报 PSR 能力。
4. HAL 版本升级后接口语义变化。

**先排查 1、2、3，确认是 bug 再考虑覆盖。**

### Q6：软件模拟 AOD 怎么做？

不进入 DOZE，保持 ON 模式但：

- 亮度降到极低（如 1-2 nit）
- SF 降低刷新率到 10-30Hz（通过 config 或 FrameRateOverride）
- 只渲染 AOD 内容层，其余层隐藏

代价是功耗比真 DOZE 高（DPU 仍在扫描），但兼容所有面板。适合「硬件不支持但产品要 AOD」的场景。

---

## 附：本文引用行号汇总

| 文件 | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp` | 555-603 | `setPowerMode` 全函数 |
| 同上 | 559 | 灭屏强制关 VSync |
| 同上 | 565-566 | OFF/ON 分支 |
| 同上 | 569 | OFF/ON 直通下发 |
| 同上 | 576-577 | DOZE / DOZE_SUSPEND 分支 |
| 同上 | 581 | `supportsDoze` 能力查询 |
| 同上 | 587 | 不支持时降级为 ON |
| 同上 | 590 | 下发最终 mode |
| 同上 | 372-393 | `setVsyncEnabled`（关联硬约束） |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
