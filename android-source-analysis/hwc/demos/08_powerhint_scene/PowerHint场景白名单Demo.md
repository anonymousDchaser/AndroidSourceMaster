# PowerHint 场景白名单 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 场景 8「PowerHint 白名单」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。
> **一句话结论**：`PowerAdvisor::usePowerHintSession`（`PowerAdvisor.cpp:187-190`）是「SF 是否参与 ADPF 上报」的**唯一总闸**。场景白名单加在这里，比改 `sendActualWorkDuration`（`行 220`）安全——后者是逐帧调用点，改它会破坏「会话有效性」与「上报时机」的一致性。

---

## 一、场景与需求

### 1.1 ADPF 与 PowerHint 是什么

Android 的 **ADPF**（Android Dynamic Performance Framework）允许应用向系统表达「我这一帧工作量多大、期望多久完成」，系统据此调 CPU/GPU 频率。

链路：

```
应用 PerformanceHintManager 创建 session
  → 系统 PerformanceHintManagerService
      → Power HAL（ADPF 实现）按 hint 调频
SF 同时通过 PowerAdvisor 上报「实际合成耗时」
  → 帮助 Power HAL 判断「系统整体是否跟得上」
```

SF 的参与方式是 `PowerAdvisor`：

- `usePowerHintSession()`（`行 187`）：判断当前是否启用
- `sendActualWorkDuration()`（`行 220`）：每次合成后上报实际耗时

### 1.2 为什么需要场景白名单

ADPF 的目的是「重负载时提频保流畅」，但它在某些场景下**是有害的**：

| 场景 | 问题 |
|---|---|
| 静态界面（阅读、设置页） | 无重负载，上报反而让 HAL 误判需要维持高频 |
| 车机仪表屏 | 要求稳定低功耗，频繁调频导致功耗上升、温度升高 |
| 息屏/AOD | 极低频刷新，上报无意义且唤醒 CPU |
| 录屏/投屏 | 合成负载被编码分流，上报值失真 |
| 多屏低负载 | 各屏上报叠加，HAL 收到错误的总负载 |

反过来，这些场景**需要** ADPF：

| 场景 | 收益 |
|---|---|
| 游戏 | 提频降低 jank |
| 高刷滑动 | 维持高帧率 |
| 视频播放 | 避免解码/合成不同步 |

所以产品需要「按场景开关」，而不是全局开或关。

### 1.3 手机视角

- **游戏模式**：开启 ADPF，让重负载帧提频。
- **阅读/静态页**：关闭，避免无谓高频。
- **省电模式**：关闭，优先续航。

### 1.4 车机 / DVR 视角

- **仪表屏**：关闭 ADPF，保证功耗与温度稳定（车规要求）。
- **中控导航**：导航渲染时开启，静止时关闭。
- **倒车影像**：开启（要求极低延迟），但只在倒车期间。
- **多屏共存**：只让主屏参与上报，副屏关闭，避免负载叠加误导 HAL。

### 1.5 验收指标

| 指标 | 目标 |
|---|---|
| 按场景可开关 | 属性控制，无需重启 |
| 关闭后完全不上报 | 日志确认无 `sendActualWorkDuration` |
| 开启后行为不变 | 与原版一致 |
| 功耗可测 | 关闭后典型场景功耗下降 |

---

## 二、AOSP 原生实现全景

### 2.1 总闸

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/PowerAdvisor.cpp 行 186-190
// checks both if it supports and if it's enabled
bool PowerAdvisor::usePowerHintSession() {
    // uses cached value since the underlying support and flag are unlikely to change at runtime
    return mPowerHintEnabled.value_or(false) && supportsPowerHintSession();
}
```

**两个条件**：

1. `mPowerHintEnabled`：由 `PowerAdvisor::setPowerHintSessionEnabled(bool)` 设置，来源是系统属性 `debug.sf.power_hint_session` 或类似的开关（本基线需按实际确认）。
2. `supportsPowerHintSession()`：问 Power HAL 是否支持（`行 193` 起，带缓存）。

注释里明确写了「uses cached value since the underlying support and flag are unlikely to change at runtime」——**AOSP 假设这个值运行期不变**。我们的白名单如果要做运行时切换，必须绕开这个缓存假设，或者接受「切换需重启 SF」。

### 2.2 上报点

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/PowerAdvisor.cpp 行 220-232
void PowerAdvisor::sendActualWorkDuration(int64_t actualDurationNanos, nsecs_t timeStampNanos) {
    if (!mBootFinished || !usePowerHintSession()) {
        ALOGV("Actual work duration power hint cannot be sent, skipping");
        return;
    }
    {
        std::lock_guard lock(mPowerHalMutex);
        HalWrapper* const halWrapper = getPowerHal();
        if (halWrapper != nullptr) {
            halWrapper->sendActualWorkDuration(actualDurationNanos, timeStampNanos);
        }
    }
}
```

**三重门**：

1. `!mBootFinished`：开机未完成不上报（此时 HAL 可能未就绪）。
2. `!usePowerHintSession()`：总闸。
3. `halWrapper != nullptr`：HAL 实例存在。

`mPowerHalMutex` 保护 HAL 调用，因为可能来自不同线程。

### 2.3 数据结构

`PowerAdvisor` 的成员（`PowerAdvisor.h:65-66` 附近注释说明它是「考虑系统完整状态的包装器」）：

| 成员 | 作用 |
|---|---|
| `mPowerHintEnabled` | 开关缓存 |
| `mSupportsPowerHint` | 能力缓存 |
| `mPowerHalMutex` | HAL 调用锁 |
| `mBootFinished` | 开机完成标志 |

### 2.4 时序

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant PA as PowerAdvisor
    participant HAL as Power HAL
    SF->>PA: 合成完成 上报耗时
    PA->>PA: 检查 mBootFinished
    PA->>PA: usePowerHintSession
    alt 总闸关闭
        PA-->>SF: 跳过 不上报
    else 开启
        PA->>PA: 加锁
        PA->>HAL: sendActualWorkDuration
    end
    HAL->>HAL: 按 hint 调频
```

---

## 三、原生能力边界

### 3.1 能做什么

| 能力 | 说明 |
|---|---|
| 全局开关 | 通过 `setPowerHintSessionEnabled` |
| 能力检测 | `supportsPowerHintSession` 缓存 HAL 返回值 |
| 开机门控 | `mBootFinished` 避免早期上报 |
| 线程安全 | 互斥锁保护 HAL 调用 |

### 3.2 做不到什么

1. **没有场景维度**。只有「开/关」，不知道当前是什么应用、什么界面。
2. **没有按屏区分**。多屏时所有 Output 共享一个 PowerAdvisor。
3. **开关缓存不可热更新**。`mPowerHintEnabled` 是 `std::optional`，设置后不再变化。
4. **没有上报统计**。不知道上报了多少次、值是多少。

### 3.3 为什么不做场景化

ADPF 的设计把场景判断放在**应用侧**：应用自己决定是否创建 session、何时上报。SF 只是被动地报告「合成耗时」，不承担场景判断职责。AOSP 认为 SF 不该知道「用户在玩游戏还是看电子书」。

---

## 四、定制方案设计

### 4.1 方案 A：在 `usePowerHintSession` 加场景判定

加一个「当前场景是否允许」的判断。

- **优点**：单点控制，所有上报路径统一生效。
- **缺点**：需要一种「知道当前场景」的机制（见 4.5）。

### 4.2 方案 B：在 `sendActualWorkDuration` 入口加判定

- **优点**：位置更靠近上报，能拿到耗时值。
- **缺点**：逐帧调用，判定开销被放大；且绕过了 `usePowerHintSession` 的语义。

### 4.3 方案 C：在 SF 侧控制 `setPowerHintSessionEnabled`

由 SF 根据场景主动开关。

- **优点**：复用原生总闸，不新增判断。
- **缺点**：`mPowerHintEnabled` 是缓存值，切换后需确认后续路径会重新读（实际不会，除非再调用 setter）。

### 4.4 方案 D：按 Display 区分

给 `PowerAdvisor` 加 displayId 维度。

- **优点**：多屏场景精确。
- **缺点**：改动大，`PowerAdvisor` 当前是 SF 单例级。

### 4.5 场景来源怎么定

这是本案例最难的部分。可选来源：

| 来源 | 实现 | 优缺点 |
|---|---|---|
| 系统属性 | `persist.sys.sf.demo.powerhint_enable` | 简单，但需外部动态改 |
| 当前前台包名 | SF 不知道，需 WMS 传下来 | 准确，但要跨进程 |
| 屏幕刷新率 | 高刷时开启，低刷时关闭 | 间接推断，无需额外信息 |
| Display 数量与类型 | 多屏/虚拟屏时关闭 | 简单，适合车机 |
| 合成耗时阈值 | 耗时高时开启 | 自适应，但滞后 |

**推荐组合**：属性总开关 + 刷新率/Display 类型自动判定。

### 4.6 对比

| 维度 | A usePowerHintSession | B sendActualWorkDuration | C setEnabled | D 按 Display |
|---|---|---|---|---|
| 改动量 | 小 | 小 | 极小 | 大 |
| 覆盖完整性 | ✅ 全部路径 | ✅ | ✅ | ✅ |
| 逐帧开销 | 无（结果可能缓存） | 有 | 无 | 无 |
| 语义清晰 | ✅ | ⚠️ | ✅ | ⚠️ |
| 推荐 | **首选** | 不推荐 | 配合 A | 特殊需求 |

---

## 五、完整实现

### 5.1 属性设计

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.sf.demo.powerhint_enable` | `1` | 总开关，1 允许，0 禁止 |
| `persist.sys.sf.demo.powerhint_min_refresh` | `0` | 最低刷新率阈值（Hz），低于此值不开启；0 表示不按刷新率判 |

### 5.2 补丁

```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/PowerAdvisor.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/PowerAdvisor.cpp
@@ -1,5 +1,7 @@
 #include "PowerAdvisor.h"
 
+#include <android-base/properties.h>
@@ -183,11 +185,35 @@
+namespace {
+
+// 场景判定：是否允许当前场景使用 PowerHint
+bool isPowerHintSceneAllowed() {
+    // 1. 总开关
+    if (!android::base::GetBoolProperty("persist.sys.sf.demo.powerhint_enable", true)) {
+        return false;
+    }
+    // 2. 刷新率阈值：低刷场景不上报
+    const int minRefresh =
+            android::base::GetIntProperty("persist.sys.sf.demo.powerhint_min_refresh", 0);
+    if (minRefresh > 0) {
+        const nsecs_t period = getVsyncPeriodNs();
+        if (period <= 0) return true;  // 拿不到周期时不拦
+        const int refreshHz = static_cast<int>(1e9 / period);
+        if (refreshHz < minRefresh) {
+            return false;
+        }
+    }
+    return true;
+}
+
+} // namespace
+
 // checks both if it supports and if it's enabled
 bool PowerAdvisor::usePowerHintSession() {
     // uses cached value since the underlying support and flag are unlikely to change at runtime
-    return mPowerHintEnabled.value_or(false) && supportsPowerHintSession();
+    // ===== 定制：场景白名单 =====
+    if (!isPowerHintSceneAllowed()) {
+        return false;
+    }
+    // ===== 定制结束 =====
+    return mPowerHintEnabled.value_or(false) && supportsPowerHintSession();
 }
```

> `getVsyncPeriodNs()` 是占位——实际实现需要从 `SurfaceFlinger` 或 `HWComposer` 拿当前主屏的 vsync period。本基线 `PowerAdvisor` 没有直接持有该值，可能需要通过 `SurfaceFlinger::getVsyncPeriod()` 或注入回调获取。**落盘前必须确认可用的取数路径**，不要臆造方法名。

### 5.3 逐段讲解

**为什么放 `usePowerHintSession` 而不是 `sendActualWorkDuration`**：前者是「是否启用」的语义，后者是「执行上报」的动作。把策略放在语义层，比放在动作层更符合代码意图，也避免每帧重复判定。

**为什么总开关默认 `true`**：保持原生行为（原生默认开启，只要 HAL 支持）。改默认值会悄悄改变产品行为。

**为什么刷新率判据用 `min_refresh` 而非 `max_refresh`**：语义是「低于这个刷新率就认为不是重负载场景」。低刷通常意味着静态内容或省电模式，此时上报无意义。

**为什么拿不到周期时放行**：宁可多上报（原生行为），也不要因为取数失败而完全关闭——后者会让 ADPF 失效，可能引发性能回退。

### 5.4 场景判定矩阵

| 场景 | 刷新率 | 是否上报 |
|---|---|---|
| 游戏 120Hz | 120 | ✅ |
| 视频 60Hz | 60 | ✅（若 min_refresh ≤ 60） |
| 阅读 60Hz，min_refresh=90 | 60 | ❌ |
| AOD 10Hz | 10 | ❌ |
| 息屏 | 0 | 不触发合成，不上报 |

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

### 6.3 验证开关生效

```bash
adb shell setprop persist.sys.sf.demo.powerhint_enable 0
adb logcat -s SurfaceFlinger | grep "power hint cannot be sent"
```

**预期**：出现 `Actual work duration power hint cannot be sent, skipping`。

---

## 七、验证方法

### 7.1 确认原生状态

```bash
# 看 Power HAL 是否支持 ADPF
adb shell dumpsys android.hardware.power.IPower/default | grep -i hint
# 或
adb shell lshal | grep power
```

### 7.2 验证开关

```bash
# 关闭
adb shell setprop persist.sys.sf.demo.powerhint_enable 0
adb logcat -c && adb logcat -s SurfaceFlinger > /tmp/off.log &
sleep 5
grep -c "power hint cannot be sent" /tmp/off.log

# 开启
adb shell setprop persist.sys.sf.demo.powerhint_enable 1
```

**预期**：关闭时日志中有跳过记录；开启时无该记录。

### 7.3 验证功耗差异

```bash
adb shell dumpsys batterystats --reset
# 运行固定场景 10 分钟
adb shell dumpsys batterystats | grep -A5 "Estimated power"
```

对比开关两种状态的电流均值。**预期**：关闭后低负载场景功耗下降（具体幅度取决于平台）。

### 7.4 数据口径

| 指标 | 口径 |
|---|---|
| 上报次数 | HAL 侧计数或 SF 日志计数 |
| 跳过率 | 跳过次数 / 合成总次数 |
| 功耗差 | 同场景 10 分钟平均电流 |
| 帧率影响 | 开关前后 jank 帧数对比 |

---

## 八、排错表

| 现象 | 原因 | 定位 | 解决 |
|---|---|---|---|
| 开关无效 | `mPowerHintEnabled` 缓存未更新 | 属原生设计 | 需重启 SF |
| 一直不上报 | HAL 不支持 ADPF | `supportsPowerHintSession` 返回 false | 平台限制，无法改 |
| 开机初期无上报 | `mBootFinished` 为假 | 正常 | 等待开机完成 |
| 刷新率判据不生效 | `getVsyncPeriodNs` 取不到值 | 日志 | 改用其它判据或修复取数 |
| 功耗无变化 | 场景本身非重负载 | 属正常 | 换重负载场景验证 |
| 多屏只按主屏判 | 判据只取主屏周期 | 设计如此 | 若需按屏，扩展为按 displayId |
| 游戏掉帧 | 白名单误关 | 看刷新率与阈值 | 调低 min_refresh |

---

## 九、风险与回退

### 9.1 风险

| 风险 | 等级 | 说明 |
|---|---|---|
| 性能回退 | 高 | 误关 ADPF 导致重负载场景掉帧 |
| 功耗上升 | 中 | 误开导致静态场景维持高频 |
| 车规不合规 | 高 | 仪表屏频繁调频可能违反温度/功耗要求 |
| 与 HAL 策略冲突 | 中 | 厂商 Power HAL 可能有自己的 ADPF 策略 |

### 9.2 回退

```bash
adb shell setprop persist.sys.sf.demo.powerhint_enable 1
```

恢复原生行为。或删除补丁。

### 9.3 上线检查

- [ ] 总开关默认 `1`（保持原生）
- [ ] `min_refresh` 默认 `0`（不按刷新率判）
- [ ] 目标机型上 ADPF 确实生效（HAL 支持）
- [ ] 游戏/视频/静态三类场景均已测功耗与帧率
- [ ] 车机产品已确认符合车规功耗要求

---

## 十、延伸问答

### Q1：SF 上报的 `actualDurationNanos` 具体是什么？

是 SF 完成一帧合成（从开始到 present 提交）的实际耗时。Power HAL 用它判断「系统整体能否在预期时间内完成一帧」，进而决定是否提频。它和应用自己上报的 workload 是互补的：应用说「我要干多少活」，SF 说「系统实际花了多久」。

### Q2：为什么 `mPowerHintEnabled` 是 `std::optional`？

`optional` 用来区分「还没设置」与「设置为 false」。未设置时 `value_or(false)` 返回 false（不上报），设置后才按实际值。这避免了「默认值歧义」。

### Q3：关闭 ADPF 会影响应用的 PerformanceHintManager 吗？

不会直接影响。应用的 session 仍然存在，hint 仍然传给 Power HAL。只是 SF 不再补充「实际耗时」这一路信息，HAL 的判断依据变少。若 Power HAL 强依赖 SF 的数据，可能导致调频不够激进——这也是「误关导致性能回退」的原因。

### Q4：`PowerAdvisor.h:65-66` 说的「考虑系统完整状态的包装器」是什么意思？

指 `PowerAdvisor` 不只是一个转发层，它还考虑了开机状态（`mBootFinished`）、HAL 可用性（`getPowerHal()`）、线程安全（`mPowerHalMutex`）等系统级条件。所以定制时不应该绕过它直接调 HAL。

### Q5：多屏场景下，SF 上报的是哪块屏的耗时？

当前实现是 SF 级别的，不区分屏。多屏时一次 `composite` 可能处理多个 Output，上报的耗时是整体的。这对 ADPF 来说是合理的（HAL 关心的是整机负载），但若产品需要按屏分析，需要扩展 `PowerAdvisor` 的接口。

### Q6：能不能用 `ATRACE` 观测上报时机？

可以。在 `sendActualWorkDuration` 里加 `ATRACE_INT("PowerHintDuration", actualDurationNanos)`，就能在 Perfetto 里看到每次上报的耗时值，以及它与帧耗时的对应关系。这对判断「上报值是否失真」很有用。

---

## 附：本文引用行号汇总

| 文件 | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/DisplayHardware/PowerAdvisor.cpp` | 186-190 | `usePowerHintSession` 总闸 |
| 同上 | 193 起 | `supportsPowerHintSession` 能力检测 |
| 同上 | 220-232 | `sendActualWorkDuration` 上报 |
| `frameworks/native/services/surfaceflinger/DisplayHardware/PowerAdvisor.h` | 65-66 | 类职责注释（包装器语义） |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
