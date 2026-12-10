# 热插拔拦截 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 案例四「热插拔拦截」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。
> **一句话结论**：拦截点选在 `HWComposer::shouldIgnoreHotplugConnect`（`HWComposer.cpp:885-900`），因为它在 `onHotplugConnect` 内部、**早于** `mPhysicalDisplayIdMap` 写入与 `allocatePhysicalDisplay`。在这里丢弃事件不留任何残留状态；拦在 SF 之后再补救，则要清理句柄映射与 DisplayDeviceState，极易留悬空引用。

---

## 一、场景与需求

### 1.1 为什么需要拦截热插拔

HWC 收到 HAL 的 hotplug 事件后，SF 会为每块新屏创建 `DisplayDevice`、分配 plane、建立 vsync 连接。这个流程很长，任何一步失败都可能让 SF 崩或黑屏。产品上常见的需求是**主动拒绝某些屏**：

| 需求 | 场景 |
|---|---|
| 禁用未使用的物理接口 | 车机有 HDMI 接口但产品不卖带 HDMI 的配置，插入时不应影响主屏 |
| 只认认证过的屏 | 车机后排屏需白名单，防止用户接第三方屏导致分辨率不匹配 |
| 防止误触发 | 调试口/工厂测试口的假 hotplug 事件 |
| 单屏产品锁死 | 手机外接屏功能被产品禁用 |
| 挡住异常 EDID | 某些屏的 EDID 解析会让 SF 算错 DPI |

### 1.2 手机视角

- **禁用 HDMI**：部分机型有 HDMI out 但系统不开放投屏，插线时应完全无反应（不能闪一下再消失）。
- **挡住异常扩展坞**：劣质 Type-C 扩展坞会上报错误 EDID，导致主屏分辨率被改。
- **工厂模式**：测试治具模拟 hotplug，正式版本应忽略。

### 1.3 车机 / DVR 视角

- **多屏配置管理**：同一套软件跑不同配置（2 屏 / 3 屏 / 4 屏），按车型决定允许几块屏。
- **后排屏白名单**：只允许原厂屏，第三方屏插入后不点亮，避免分辨率/时序不匹配导致 DPU 异常。
- **倒车影像优先级**：倒车时若有屏热插拔，不能打断倒车画面流程。
- **DVR 录制通道**：录制用的虚拟屏不涉及物理 hotplug，但物理屏插入可能影响 plane 分配，间接影响录制。

### 1.4 痛点

原生只有两条拦截规则（多屏下无识别数据、legacy 第三块屏），且都是**告警式**——打了 `ALOGE` 就丢弃。产品需要的是**静默按白名单过滤**，且要能配置。

### 1.5 验收指标

| 指标 | 目标 | 测量方式 |
|---|---|---|
| 拦截生效 | 目标屏插入后 SF 不创建 DisplayDevice | `dumpsys SurfaceFlinger` 无新 display |
| 无残留 | `mPhysicalDisplayIdMap` 无该屏条目 | 调试日志或 gdb |
| 不影响其他屏 | 主屏刷新、亮度、触摸全部正常 | 功能回归 |
| 可配置 | 改属性即可调整白名单 | `setprop` |
| 日志可查 | 每次拦截有明确日志 | `logcat` |

---

## 二、AOSP 原生实现全景

### 2.1 入口：`HWComposer::onHotplug`

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 136-145
std::optional<DisplayIdentificationInfo> HWComposer::onHotplug(hal::HWDisplayId hwcDisplayId,
                                                               hal::Connection connection) {
    switch (connection) {
        case hal::Connection::CONNECTED:
            return onHotplugConnect(hwcDisplayId);
        case hal::Connection::DISCONNECTED:
            return onHotplugDisconnect(hwcDisplayId);
        case hal::Connection::INVALID:
            return {};
    }
```

返回 `std::optional<DisplayIdentificationInfo>`：**返回 `nullopt` 表示"这个事件我处理了但不需要上层知道"**，SF 会静默忽略。这是整个拦截机制的契约。

### 2.2 连接路径：`onHotplugConnect`

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 902-935（节选）
std::optional<DisplayIdentificationInfo> HWComposer::onHotplugConnect(
        hal::HWDisplayId hwcDisplayId) {
    std::optional<DisplayIdentificationInfo> info;
    if (const auto displayId = toPhysicalDisplayId(hwcDisplayId)) {
        // 分支一：已有映射，直接复用
        info = DisplayIdentificationInfo{.id = *displayId,
                                         .name = std::string(),
                                         .deviceProductInfo = std::nullopt};
        if (mUpdateDeviceProductInfoOnHotplugReconnect) {
            uint8_t port;
            DisplayIdentificationData data;
            getDisplayIdentificationData(hwcDisplayId, &port, &data);
            if (auto newInfo = parseDisplayIdentificationData(port, data)) {
                info->deviceProductInfo = std::move(newInfo->deviceProductInfo);
            } else {
                ALOGE("Failed to parse identification data for display %" PRIu64, hwcDisplayId);
            }
        }
    } else {
        // 分支二：新屏，需要读 EDID 并分配 id
        uint8_t port;
        DisplayIdentificationData data;
        const bool hasDisplayIdentificationData =
                getDisplayIdentificationData(hwcDisplayId, &port, &data);
        if (mPhysicalDisplayIdMap.empty()) {
            mHasMultiDisplaySupport = hasDisplayIdentificationData;
            ALOGI("Switching to %s multi-display mode",
                  mHasMultiDisplaySupport ? "generalized" : "legacy");
        }

        if (shouldIgnoreHotplugConnect(hwcDisplayId, hasDisplayIdentificationData)) {
            return {};
        }

        info = [this, hwcDisplayId, &port, &data, hasDisplayIdentificationData] {
            const bool isPrimary = !mPrimaryHwcDisplayId;
```

**关键结构**：

- **分支一**（`toPhysicalDisplayId` 成功）：这块屏之前见过，`mPhysicalDisplayIdMap` 里已有 id。**注意：这条路径不经过 `shouldIgnoreHotplugConnect`**。
- **分支二**（新屏）：读 EDID → 判定多屏模式 → **`shouldIgnoreHotplugConnect`** → 分配 id。

**这意味着**：如果一块屏先被允许（进了 map），之后断开重插，走的是分支一，**拦截函数不会被执行**。所以白名单拦截只对「首次插入」有效。要拦截重插，必须在分支一里也加判断。

### 2.3 原生拦截规则

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 885-900
bool HWComposer::shouldIgnoreHotplugConnect(hal::HWDisplayId hwcDisplayId,
                                            bool hasDisplayIdentificationData) const {
    if (mHasMultiDisplaySupport && !hasDisplayIdentificationData) {
        ALOGE("Ignoring connection of display %" PRIu64 " without identification data",
              hwcDisplayId);
        return true;
    }

    // Legacy mode only supports IDs LEGACY_DISPLAY_TYPE_PRIMARY and LEGACY_DISPLAY_TYPE_EXTERNAL.
    if (!mHasMultiDisplaySupport && mPhysicalDisplayIdMap.size() == 2) {
        ALOGE("Ignoring connection of tertiary display %" PRIu64, hwcDisplayId);
        return true;
    }

    return false;
}
```

| 行号 | 规则 | 语义 |
|---|---|---|
| 887-890 | 多屏模式 + 无识别数据 | 没有 EDID 的屏在多屏配置下不可信，丢弃 |
| 894-897 | legacy 模式 + 已有 2 块屏 | legacy 只支持主屏 + 一路外接，第三块丢弃 |
| 899 | 其他 | 允许 |

**两条规则的共同点**：都是**能力/配置驱动的被动拒绝**，不涉及具体屏的身份。产品需要的是**身份驱动的主动拒绝**（这块屏是谁）。

### 2.4 之后发生了什么

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 3316
void SurfaceFlinger::processDisplayHotplugEventsLocked() {
```

`onHotplug` 返回的 `info` 被放进 `mPendingHotplugEvents`，SF 在下次 `processDisplayHotplugEventsLocked`（`:3316`）时消费：

- `nullopt` → 事件被丢弃，什么都不做
- 有 `info` → 创建 `DisplayDevice`，分配 plane，通知 `Scheduler`

同时 `mScheduler->onHotplugReceived`（`:3382-3383`）会通知 App/SF 两个 vsync 连接。

**所以拦截的收益是双重的**：既省了 DisplayDevice 的创建开销，也避免了 vsync 连接数变化。

### 2.5 时序

```mermaid
sequenceDiagram
    participant HAL as Composer HAL
    participant HWC as HWComposer
    participant SF as SurfaceFlinger
    participant SCH as Scheduler
    HAL->>HWC: hotplug CONNECTED
    HWC->>HWC: onHotplug 分发
    HWC->>HWC: onHotplugConnect
    HWC->>HWC: 读 EDID getDisplayIdentificationData
    HWC->>HWC: shouldIgnoreHotplugConnect
    alt 被拦截
        HWC-->>SF: 返回 nullopt
        Note over SF: 事件丢弃 不创建 DisplayDevice
    else 允许
        HWC->>HWC: 分配 physicalDisplayId 写入 map
        HWC-->>SF: 返回 DisplayIdentificationInfo
        SF->>SF: processDisplayHotplugEventsLocked
        SF->>SCH: onHotplugReceived
        SCH->>SCH: 建立 vsync 连接
        SF->>SF: 创建 DisplayDevice 与 plane
    end
```

---

## 三、原生能力边界

### 3.1 能做什么

| 能力 | 落点 | 说明 |
|---|---|---|
| 拒绝无 EDID 的屏 | `887-890` | 多屏模式下 |
| 限制屏数量 | `894-897` | legacy 模式上限 2 块 |
| 拒绝后静默 | 返回 `nullopt` | 无残留 |
| 重插复用 id | 分支一 | 不重新分配 |

### 3.2 做不到什么

1. **没有按 VID/PID 或 EDID 内容过滤**。判据只有「有无识别数据」，不看内容。
2. **没有白名单/黑名单配置**。规则硬编码。
3. **不覆盖重插路径**。分支一绕过拦截函数。
4. **无法按接口（port）过滤**。`port` 变量读到了但不参与判定。
5. **没有拦截统计**。只有 `ALOGE` 日志，无计数器。

### 3.3 为什么原生不做

AOSP 假设「插上的屏就应该能用」，拦截是产品策略而非通用需求。且 EDID 内容解析（厂商、型号、序列号）依赖 `parseDisplayIdentificationData`，AOSP 只解析到能算 DPI 的程度，不做身份识别。

---

## 四、定制方案设计

### 4.1 方案 A：在 `shouldIgnoreHotplugConnect` 加白名单

按 `hwcDisplayId` 或 EDID 内容判定。

- **优点**：位置最早，无残留；与原生两条规则并列，结构清晰。
- **缺点**：只覆盖首次插入；`hwcDisplayId` 由 HAL 分配，重启可能变。

### 4.2 方案 B：在 `onHotplugConnect` 入口统一判

在函数最前面判，覆盖分支一和分支二。

- **优点**：重插也能拦。
- **缺点**：位置靠前，拿不到 `hasDisplayIdentificationData`（需要自己读 EDID），可能重复读。

### 4.3 方案 C：SF 层 `processDisplayHotplugEventsLocked` 过滤

- **优点**：能拿到完整 `DisplayIdentificationInfo`，判据最丰富。
- **缺点**：**此时 `mPhysicalDisplayIdMap` 已写入**，需要手动清理，容易漏；且 `Scheduler::onHotplugReceived` 可能已执行。

### 4.4 方案 D：HAL 层过滤

在厂商 Composer 实现里丢弃事件。

- **优点**：最彻底，上层完全不知道。
- **缺点**：改 HAL 影响所有上层；调试困难；不符合「SF 侧可控」原则。

### 4.5 对比

| 维度 | A 拦截函数 | B 函数入口 | C SF 层 | D HAL 层 |
|---|---|---|---|---|
| 覆盖首次插入 | ✅ | ✅ | ✅ | ✅ |
| 覆盖重插 | ❌ | ✅ | ✅ | ✅ |
| 残留风险 | 无 | 无 | 高 | 无 |
| 判据丰富度 | 中 | 中 | 高 | 高 |
| 调试难度 | 低 | 低 | 中 | 高 |
| 推荐 | **首选** | 需要拦重插时 | 不推荐 | 特殊场景 |

**推荐 A + 在分支一补一个同样的判断**，两处共用同一个判定函数。

---

## 五、完整实现

### 5.1 属性设计

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.sf.demo.hotplug_allow_ids` | `""` | 允许的 HWDisplayId 白名单，逗号分隔；空表示全允许 |
| `persist.sys.sf.demo.hotplug_block_no_edid` | `false` | 是否在所有模式下都拒绝无 EDID 的屏 |

### 5.2 补丁

```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp
@@ -1,5 +1,8 @@
 #include "HWComposer.h"
 
+#include <android-base/properties.h>
+#include <sstream>
+#include <vector>
@@ -870,6 +873,40 @@
+namespace {
+
+// 读 persist.sys.sf.demo.hotplug_allow_ids
+// 空表示不做白名单过滤
+std::vector<uint64_t> readHotplugAllowIds() {
+    std::vector<uint64_t> out;
+    std::string raw = android::base::GetProperty("persist.sys.sf.demo.hotplug_allow_ids", "");
+    if (raw.empty()) return out;
+    std::stringstream ss(raw);
+    std::string item;
+    while (std::getline(ss, item, ',')) {
+        if (item.empty()) continue;
+        out.push_back(std::strtoull(item.c_str(), nullptr, 10));
+    }
+    return out;
+}
+
+// 统一判定：是否应丢弃这次 hotplug
+bool shouldDropHotplug(hal::HWDisplayId hwcDisplayId, bool hasEdid) {
+    const auto allowIds = readHotplugAllowIds();
+    if (!allowIds.empty()) {
+        if (std::find(allowIds.begin(), allowIds.end(),
+                      static_cast<uint64_t>(hwcDisplayId)) == allowIds.end()) {
+            ALOGI("[Hotplug] display %" PRIu64 " not in allow list, dropped", hwcDisplayId);
+            return true;
+        }
+    }
+    if (!hasEdid &&
+        android::base::GetBoolProperty("persist.sys.sf.demo.hotplug_block_no_edid", false)) {
+        ALOGI("[Hotplug] display %" PRIu64 " has no EDID, dropped", hwcDisplayId);
+        return true;
+    }
+    return false;
+}
+
+} // namespace
+
 bool HWComposer::shouldIgnoreHotplugConnect(hal::HWDisplayId hwcDisplayId,
                                             bool hasDisplayIdentificationData) const {
+    // ===== 定制：按白名单过滤 =====
+    if (shouldDropHotplug(hwcDisplayId, hasDisplayIdentificationData)) {
+        return true;
+    }
+    // ===== 定制结束 =====
     if (mHasMultiDisplaySupport && !hasDisplayIdentificationData) {
@@ -902,6 +939,12 @@
 std::optional<DisplayIdentificationInfo> HWComposer::onHotplugConnect(
         hal::HWDisplayId hwcDisplayId) {
     std::optional<DisplayIdentificationInfo> info;
     if (const auto displayId = toPhysicalDisplayId(hwcDisplayId)) {
+        // ===== 定制：重插路径也要过白名单 =====
+        // 注意此时已有 id，但仍需拦截，否则「先允许后改白名单」会失效
+        if (shouldDropHotplug(hwcDisplayId, true)) {
+            return {};
+        }
+        // ===== 定制结束 =====
         info = DisplayIdentificationInfo{.id = *displayId,
```

### 5.3 逐段讲解

**为什么抽 `shouldDropHotplug` 而不是两处各写一遍**：两处判据必须一致，否则分支一和分支二行为不同，会出现「首次被拦、重插被放行」或反之的诡异现象。抽函数是保证一致性的唯一可靠方式。

**为什么重插路径传 `hasEdid = true`**：分支一里没有读 EDID（只在 `mUpdateDeviceProductInfoOnHotplugReconnect` 为真时才读）。传 `true` 表示「这条路径不做 EDID 判定」，只做白名单判定。若也要判 EDID，需要在这里补一次 `getDisplayIdentificationData`，代价是每次重插多一次 HAL 调用。

**为什么白名单为空表示全允许**：这是「零配置即原生行为」的原则。空属性时不改变任何行为，便于灰度。

**为什么用 `ALOGI` 而不是 `ALOGE`**：这是产品策略的主动拦截，不是错误。用 `ALOGI` 避免污染错误日志，也便于 `logcat -s SurfaceFlinger` 过滤。

**为什么用 `hwcDisplayId` 做白名单**：它是 HAL 侧的物理显示 id，由 HAL 在枚举时分配，通常与硬件接口（DP/HDMI 端口）绑定，重启稳定。**但不同 HAL 实现可能不保证**，若发现重启后 id 变化，需要改用 EDID 里的序列号（需要扩展 `parseDisplayIdentificationData`）。

### 5.4 与原生规则的关系

| 顺序 | 规则 | 来源 |
|---|---|---|
| 1 | 白名单不在列表 → 丢弃 | 定制 |
| 2 | `block_no_edid` 且无 EDID → 丢弃 | 定制 |
| 3 | 多屏 + 无 EDID → 丢弃 | 原生 |
| 4 | legacy + 已有 2 块 → 丢弃 | 原生 |
| 5 | 其他 → 允许 | 原生 |

定制规则在原生之前，保证「产品策略优先于通用规则」。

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

### 6.3 属性权限

`persist.sys.*` 需要 `system_prop` 上下文：

```
persist.sys.sf.demo. u:object_r:system_prop:s0 exact string
```

---

## 七、验证方法

### 7.1 基础验证

```bash
# 1. 白名单只允许 display 1
adb shell setprop persist.sys.sf.demo.hotplug_allow_ids "1"

# 2. 插拔一块屏
adb shell dumpsys SurfaceFlinger | grep -i "display\|physical"

# 3. 看日志
adb logcat -d -s SurfaceFlinger | grep "\[Hotplug\]"
```

**预期**：

- `logcat` 出现 `display N not in allow list, dropped`
- `dumpsys` 里没有多出 display
- 主屏无闪烁

### 7.2 验证重插路径

```bash
# 1. 先清空白名单，让屏被允许
adb shell setprop persist.sys.sf.demo.hotplug_allow_ids ""
# 2. 插入屏
# 3. 设置白名单排除它
adb shell setprop persist.sys.sf.demo.hotplug_allow_ids "1"
# 4. 拔掉再插上
```

**预期**：重插时也被拦截（走分支一的白名单判定），日志出现 `not in allow list`。

### 7.3 验证无残留

```bash
adb shell dumpsys SurfaceFlinger | grep -c "DisplayDevice"
```

与拦截前对比，数量不应增加。更严格的方式是抓 SF 的 `dumpsys` 完整输出，检查 `mPhysicalDisplayIdMap` 相关字段（若 dump 里有）。

### 7.4 数据口径

| 指标 | 口径 |
|---|---|
| 拦截率 | 被拦截次数 / 该屏插入次数 |
| 拦截延迟 | 从 HAL 事件到日志打印的时间 |
| 残留 | `DisplayDevice` 数量变化 |
| 主屏影响 | 拦截期间主屏 vsync period 与帧率是否抖动 |

---

## 八、排错表

| 现象 | 原因 | 定位 | 解决 |
|---|---|---|---|
| 白名单不生效 | 属性未写入或 SELinux 拒绝 | `getprop` + `dmesg \| grep avc` | 加 property_contexts |
| 首次拦截、重插放行 | 分支一未加判定 | 看日志是否有两次 `[Hotplug]` | 按 5.2 补分支一 |
| 全部屏都被拦 | 白名单值写错（如写成 displayName） | `getprop` 看值类型 | 用数字 id |
| 主屏被误拦 | 主屏 id 不在白名单 | `dumpsys` 查主屏 id | 把主屏 id 加入白名单 |
| 插入后闪一下再消失 | 拦在 SF 层 | 日志无 `[Hotplug]` | 按 4.3 改成 HWComposer 层 |
| 拦截后 HAL 状态异常 | HAL 已分配资源但上层不认 | `logcat -s ComposerHal` | 需在 HAL 侧也丢弃 |
| 多屏模式下行为不一致 | `mHasMultiDisplaySupport` 初值不同 | 看 `Switching to ... multi-display mode` 日志 | 属原生逻辑，确认符合预期 |
| 重启后白名单失效 | `persist.sys` 属性未持久化 | `getprop` 重启后复查 | 确认属性前缀是 `persist.` |

---

## 九、风险与回退

### 9.1 风险

| 风险 | 等级 | 说明 |
|---|---|---|
| 误拦主屏 | 高 | 白名单配置错误会导致黑屏 |
| HAL 资源泄漏 | 中 | HAL 已分配但 SF 不用，可能占 plane |
| 用户感知 | 中 | 插入屏无反应，需产品文档说明 |
| id 不稳定 | 中 | 若 HAL 重启后 id 变，白名单失效 |
| EDID 读取开销 | 低 | 每次插入多一次 HAL 调用 |

### 9.2 回退

1. **属性回退**：`setprop persist.sys.sf.demo.hotplug_allow_ids ""`，下次插入即全允许。
2. **代码回退**：两处判断都是独立 `if`，删除即还原。
3. **紧急回退**：若误拦主屏导致黑屏，可 `adb shell setprop ... ""` 后重启 SF。

### 9.3 上线检查

- [ ] 白名单默认空（全允许）
- [ ] 主屏 id 已确认并加入白名单（若启用白名单）
- [ ] 重插路径已验证
- [ ] 拦截日志在生产版本保留（便于售后定位）
- [ ] HAL 侧资源是否泄漏已确认

---

## 十、延伸问答

### Q1：为什么 `onHotplugConnect` 分支一不调用 `shouldIgnoreHotplugConnect`？

因为分支一的前提是 `toPhysicalDisplayId(hwcDisplayId)` 成功——这块屏之前已经通过了所有检查并写入了 `mPhysicalDisplayIdMap`。AOSP 认为「已经认可过的屏，重插不需要重新审核」。这个假设在产品场景下不成立（用户可能中途改了白名单），所以定制要补上。

### Q2：`hwcDisplayId` 和 `PhysicalDisplayId` 有什么区别？

`hwcDisplayId` 是 Composer HAL 视角的显示 id，由 HAL 在 hotplug 时分配，类型是 `hal::HWDisplayId`（通常是 uint64）。`PhysicalDisplayId` 是 SF 内部的稳定 id，由 EDID 的端口信息与制造商数据编码而成（`DisplayIdentificationInfo`）。前者用于与 HAL 通信，后者用于 SF 内部索引。拦截时两者都可能用到。

### Q3：拦截后 HAL 那边会不会一直占着资源？

取决于 HAL 实现。`onHotplugConnect` 返回 `nullopt` 只是不给 SF 创建 DisplayDevice，HAL 侧可能已经为该 display 分配了内部结构。规范的 HAL 实现会在收到后续 `DISCONNECTED` 时释放，但若一直不拔，资源可能长期占用。**这也是方案 D（HAL 层过滤）在某些场景更彻底的原因**。

### Q4：能不能按 EDID 的厂商名过滤？

可以，但需要扩展解析。`parseDisplayIdentificationData` 返回的 `DisplayIdentificationInfo` 里有 `deviceProductInfo`（含 manufacturer name、product id、serial），但 `shouldIgnoreHotplugConnect` 拿不到它（此时还没解析）。要按厂商过滤，需把 EDID 解析提前，或在 SF 层（方案 C）做——代价是残留清理。

### Q5：`mHasMultiDisplaySupport` 是什么时候决定的？

在第一次 hotplug 时：`mPhysicalDisplayIdMap` 为空时读取 EDID，有 EDID 则 `mHasMultiDisplaySupport = true`（generalized 模式），否则 `false`（legacy 模式）。**这个判定一旦确定，后续 hotplug 都按该模式处理**，所以第一块屏的 EDID 状态会影响整个系统后续的行为。

### Q6：如果要限制「最多只允许 N 块屏」，改哪里？

最简单是在 `shouldDropHotplug` 里加一条：`if (mPhysicalDisplayIdMap.size() >= N) return true;`。但要注意分支一（重插）不受影响，因为那时 map 里已有该屏。更严谨的做法是在 SF 层统计 `DisplayDevice` 数量，但那要处理已创建的 device。

---

## 附：本文引用行号汇总

| 文件 | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp` | 136-145 | `onHotplug` 事件分发 |
| 同上 | 885-900 | `shouldIgnoreHotplugConnect` 原生规则 |
| 同上 | 887-890 | 多屏 + 无 EDID 判定 |
| 同上 | 894-897 | legacy 第三屏判定 |
| 同上 | 902-935 | `onHotplugConnect` 主体与分支 |
| 同上 | 372-393 | `setVsyncEnabled`（对照参考） |
| `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 3316 | `processDisplayHotplugEventsLocked` |
| 同上 | 3382-3383 | `Scheduler::onHotplugReceived` |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
