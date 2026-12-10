# secure 显示白名单 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 场景 5「secure 白名单」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。
> **一句话结论**：secure 层是否必须走 GPU，由 `OutputLayer.cpp:309-311` 的 `(layerFEState->isSecure && !outputState.isSecure)` 决定。改这一处等于改**安全策略**——放宽可能让受保护内容被硬件合成后泄露到不该去的通道，收紧会显著增加 GPU 负载。这是全表最高风险的定制之一，必须配白名单而不是全局开关。

---

## 一、场景与需求

### 1.1 secure 层是什么

Android 的 secure 层用于**受保护内容**：DRM 视频、支付界面、企业数据。它的核心约束是「不能被截屏、不能被录屏、不能被非安全的合成通道处理」。

两条独立的保护线：

| 保护线 | 机制 | 生效层 |
|---|---|---|
| 防截屏 | `FLAG_SECURE` → Surface 标记 secure → SF 在截屏时排除 | WMS + SF |
| 防合成泄露 | secure buffer 只能进 secure 输出 | HWC + DPU |

本文讲的是**第二条**：合成路径上的 secure 约束。

### 1.2 原生规则

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 309-311
        if ((layerFEState->isSecure && !outputState.isSecure) ||
            (state.bufferTransform & ui::Transform::ROT_INVALID)) {
            state.forceClientComposition = true;
```

语义：**secure 层 + 非 secure 输出 → 强制 GPU 合成**。

为什么这样设计：GPU 合成会把内容画进 client target，而这个 target 是普通的图形 buffer。如果输出本身不是 secure 的，画进去就等于把受保护内容「降级」到了普通 buffer。所以宁可用 GPU 在 secure 上下文里合成（由 GPU 的 protected mode 保证），也不让 HWC 直接把它送到非 secure 的 plane。

### 1.3 手机视角

- **DRM 视频播放**：Netflix/Disney+ 的 Widevine L1 内容必须走 secure 通道，否则黑屏。
- **支付界面**：部分银行 App 用 secure 标记防截屏，同时要求不进普通合成通道。
- **车机仪表**：仪表屏常被配置为 secure 输出，承载车速等敏感信息。

### 1.4 车机 / DVR 视角

- **仪表屏 secure 通道**：仪表显示的是行车安全信息，通常整屏 secure，普通层反而不能进。
- **多屏 secure 隔离**：主屏 secure、副屏非 secure，secure 内容不能出现在副屏。
- **DVR 录制排除**：录制通道必须排除 secure 层，否则录到 DRM 内容会违反版权协议。
- **倒车影像**：部分方案把倒车影像设为 secure 防篡改。

### 1.5 痛点与需求

原生规则是**全有或全无**：

- 要么遵循（secure 层永远走 GPU），代价是 GPU 负载高、功耗大；
- 要么违反（改代码放行），代价是安全风险。

产品真实需求常是**白名单**：

- 「这块屏的 secure 层允许走硬件合成，因为该屏本身就是 secure 输出」——这是原生已支持的（`outputState.isSecure` 为真时条件不成立）。
- 「这个应用的 secure 层必须走 GPU，其他可以放行」——原生不支持。
- 「调试时临时放行 secure 层，看是否影响画质」——原生不支持运行时切换。

### 1.6 验收指标

| 指标 | 目标 |
|---|---|
| 白名单命中时行为可预测 | 命中即按配置走，未命中保持原生 |
| 不放宽默认行为 | 属性为空时零改变 |
| 可审计 | 每次放行有日志 |
| 可回退 | 改属性立即恢复 |

---

## 二、AOSP 原生实现全景

### 2.1 判定上下文

`行 309-311` 位于 `OutputLayer::updateCompositionState`，此时能拿到：

| 变量 | 含义 |
|---|---|
| `layerFEState->isSecure` | 层是否 secure（来自 `LayerFE::LayerSettings`） |
| `outputState.isSecure` | 输出是否 secure（来自 Display 配置） |
| `state.bufferTransform` | buffer 变换矩阵 |

三个信息共同决定是否强制 GPU：

| secure 层 | secure 输出 | 结果 |
|---|---|---|
| 否 | 任意 | 不因 secure 回退 |
| 是 | 是 | 不因 secure 回退（可走 DEVICE） |
| 是 | 否 | **强制 CLIENT** |

### 2.2 判定后的处理

`forceClientComposition` 置位后，`OutputLayer::isClientCompositionForced`（`行 764-767`）会在写 HWC 时命中，把类型覆写成 `CLIENT`（详见本目录 `01_force_client`）。

所以 secure 回退与「强制 CLIENT」最终走同一条路，区别只在**触发条件**：

| 来源 | 触发点 | 可控性 |
|---|---|---|
| secure 不匹配 | `行 309-311` | 由 buffer 与 display 属性决定 |
| 圆角 | `行 765-766` | 由层属性决定 |
| dataspace | `行 351-353` | 由格式决定 |
| 主动开关 | `01_force_client` 的定制 | 属性控制 |

### 2.3 `isSecure` 从哪来

- **层侧**：`LayerFE::LayerSettings.isSecure`，由 `Layer::isSecure()` 传下来，源头是 `SurfaceControl` 的 `eSecure` 标志（应用通过 `FLAG_SECURE` 或 `setSecure` 设置）。
- **输出侧**：`OutputCompositionState.isSecure`，由 Display 的配置决定。物理屏是否 secure 取决于 HAL 能力与产品配置；虚拟屏的 secure 由创建时指定。

### 2.4 时序

```mermaid
sequenceDiagram
    participant APP as 应用
    participant WMS as WindowManager
    participant SF as SurfaceFlinger
    participant OL as OutputLayer
    participant HWC as HWC
    APP->>WMS: FLAG_SECURE 窗口
    WMS->>SF: 创建 secure Surface
    SF->>OL: updateCompositionState
    OL->>OL: 判断 isSecure 与 outputState
    alt secure 层加非 secure 输出
        OL->>OL: forceClientComposition 置位
        OL->>HWC: 类型 CLIENT
        SF->>SF: GPU 在 secure 上下文合成
    else 匹配
        OL->>HWC: 类型 DEVICE
        HWC->>HWC: 硬件合成到 secure plane
    end
```

---

## 三、原生能力边界

### 3.1 能做什么

| 能力 | 说明 |
|---|---|
| 按层与输出属性自动决策 | 无需配置，安全默认 |
| 支持 secure 输出 | 仪表屏、DRM 通道可整屏 secure |
| 排除 secure 层录制 | 虚拟屏非 secure 时自动回退 |

### 3.2 做不到什么

1. **没有按应用/包名的粒度**。只知道「层是否 secure」，不知道「谁的内容」。
2. **没有运行时放宽**。改判据必须改代码。
3. **没有审计日志**。安全相关的决策没有记录，出问题无法追溯。
4. **无法区分 secure 等级**。Widevine L1 与 L3 在 SF 看来都是 secure。

### 3.3 为什么不做细粒度

secure 是**安全属性**，AOSP 的立场是「宁可多回退，不可少保护」。提供放宽开关等于给攻击面开口子。所以原生只做保守判定，把策略权留给产品——但产品改这一处就承担全部责任。

---

## 四、定制方案设计

### 4.1 方案 A：白名单放行（按层名前缀）

命中白名单的 secure 层不因 `!outputState.isSecure` 回退。

```cpp
bool needForceBySecure = layerFEState->isSecure && !outputState.isSecure;
if (needForceBySecure && isInSecureAllowList(layerName)) {
    needForceBySecure = false;
    ALOGI("[Secure] layer %s allowed on non-secure output", layerName.c_str());
}
if (needForceBySecure || (state.bufferTransform & ui::Transform::ROT_INVALID)) {
    state.forceClientComposition = true;
}
```

- **优点**：粒度可控，默认空名单不改变行为。
- **缺点**：一旦放行，secure 内容可能进入普通 buffer，**安全责任在产品方**。

### 4.2 方案 B：白名单收紧（强制指定层走 GPU）

反向：即使输出 secure，某些层也强制 GPU。

- **优点**：更安全的方向（只收紧不放宽）。
- **缺点**：性能代价。

### 4.3 方案 C：不改造型，只加审计日志

不改判定，只在命中时记录「哪个层、哪个输出、什么结果」。

- **优点**：零风险。
- **缺点**：不解决「想放行」的需求。

### 4.4 对比

| 维度 | A 放行 | B 收紧 | C 仅审计 |
|---|---|---|---|
| 安全风险 | **高** | 无 | 无 |
| 解决放行需求 | ✅ | ❌ | ❌ |
| 性能 | 更好 | 更差 | 无变化 |
| 推荐场景 | 特定产品（如车机仪表屏） | 高安全产品 | **所有产品先做** |

**强烈建议先做 C（审计），确认没有异常后再考虑 A**。

---

## 五、完整实现

### 5.1 属性设计

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.sf.demo.secure_allow_list` | `""` | 允许在非 secure 输出上走 DEVICE 的层名前缀，逗号分隔 |
| `persist.sys.sf.demo.secure_audit` | `false` | 是否记录 secure 决策日志 |

### 5.2 补丁（含审计）

```diff
--- a/frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp
+++ b/frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp
@@ -1,5 +1,7 @@
 #include "OutputLayer.h"
 
+#include <android-base/properties.h>
+#include <sstream>
@@ -300,6 +302,40 @@
+namespace {
+
+// 读 persist.sys.sf.demo.secure_allow_list
+bool isSecureAllowListed(const std::string& layerName) {
+    if (layerName.empty()) return false;
+    std::string raw =
+            android::base::GetProperty("persist.sys.sf.demo.secure_allow_list", "");
+    if (raw.empty()) return false;
+    std::stringstream ss(raw);
+    std::string item;
+    while (std::getline(ss, item, ',')) {
+        if (!item.empty() && layerName.rfind(item, 0) == 0) {
+            return true;
+        }
+    }
+    return false;
+}
+
+bool secureAuditEnabled() {
+    return android::base::GetBoolProperty("persist.sys.sf.demo.secure_audit", false);
+}
+
+} // namespace
+
         state.forceClientComposition = false;
-        if ((layerFEState->isSecure && !outputState.isSecure) ||
+        // ===== 定制：secure 判定的审计与白名单 =====
+        const bool secureMismatch = layerFEState->isSecure && !outputState.isSecure;
+        if (secureMismatch) {
+            const std::string name = getLayerFE().getDebugName();
+            const bool allowListed = isSecureAllowListed(name);
+            if (secureAuditEnabled() || allowListed) {
+                ALOGI("[Secure] layer=%s layerSecure=%d outputSecure=%d allowListed=%d",
+                      name.c_str(), layerFEState->isSecure ? 1 : 0,
+                      outputState.isSecure ? 1 : 0, allowListed ? 1 : 0);
+            }
+            if (allowListed) {
+                // 白名单命中：不因 secure 不匹配而回退，但仍检查 ROT_INVALID
+                if (state.bufferTransform & ui::Transform::ROT_INVALID) {
+                    state.forceClientComposition = true;
+                }
+                // 跳过原生 secure 分支
+                return;
+            }
+        }
+        // ===== 定制结束 =====
+        if (secureMismatch ||
             (state.bufferTransform & ui::Transform::ROT_INVALID)) {
             state.forceClientComposition = true;
```

> **注意**：上面的 `return` 需要按 `updateCompositionState` 的实际结构确认——若该段后面还有其他逻辑（如 dataspace 判定），提前 return 会跳过它们。**落盘前必须读完整函数体**，正确做法是把后续逻辑复制或改成 if-else 链，而不是直接 return。

### 5.3 逐段讲解

**为什么先算 `secureMismatch`**：原生代码把两个条件写在一个 `if` 里，定制需要单独判断 secure 部分（保留 ROT_INVALID 的原生行为），所以拆成两个变量。

**为什么白名单命中后仍检查 ROT_INVALID**：`ROT_INVALID` 表示变换矩阵非法（异常状态），无论如何都不能走硬件合成。白名单只解除 secure 约束，不该解除所有约束。

**为什么审计日志用 `ALOGI` 且单独开关**：secure 决策是安全事件，正常产品需要可追溯；但日志量取决于 secure 层数量（DRM 播放时每秒一次），所以用独立开关，默认关。

**为什么用层名前缀而不是 secure 标志**：`isSecure` 是布尔值，无法区分「哪个应用的 secure」。层名（如 `SurfaceView[com.netflix.mediaclient]`）能定位到应用。

### 5.4 安全影响说明（必读）

| 放行后果 | 说明 |
|---|---|
| 内容进入普通 buffer | GPU 合成的 client target 是普通 buffer，secure 内容画进去后，理论上可被读取 |
| 截屏仍受保护 | `FLAG_SECURE` 的截屏排除在 SF 另一条路径，不受本改动影响 |
| 录制可能泄露 | 若录制通道读取同一 buffer，可能录到受保护内容 |
| DRM 协议违约 | Widevine 要求 secure 路径，放行可能导致认证失败或黑屏 |

**结论：这个开关只应在「输出本身就是受控环境」（如封闭车机）的产品上使用，消费电子上不要开。**

---

## 六、集成与编译

### 6.1 编译

```bash
cd /path/to/aosp
source build/envsetup.sh && lunch <产品>
mmm frameworks/native/services/surfaceflinger/CompositionEngine -j$(nproc)
mmm frameworks/native/services/surfaceflinger -j$(nproc)
```

### 6.2 部署

```bash
adb root && adb remount
adb push out/target/product/<产品>/system/lib64/libcompositionengine.so /system/lib64/
adb shell stop surfaceflinger && adb shell start surfaceflinger
```

### 6.3 开启审计

```bash
adb shell setprop persist.sys.sf.demo.secure_audit true
adb shell setprop persist.sys.sf.demo.secure_allow_list ""
```

---

## 七、验证方法

### 7.1 确认原生行为

```bash
# 1. 开审计
adb shell setprop persist.sys.sf.demo.secure_audit true

# 2. 播放 DRM 内容（或打开一个 FLAG_SECURE 页面）

# 3. 看日志
adb logcat -s SurfaceFlinger | grep "\[Secure\]"
```

**预期**：

```
[Secure] layer=SurfaceView[com.example.drm] layerSecure=1 outputSecure=0 allowListed=0
```

且该层的 composition type 为 CLIENT。

### 7.2 验证白名单

```bash
adb shell setprop persist.sys.sf.demo.secure_allow_list "SurfaceView[com.example.drm]"
adb shell dumpsys SurfaceFlinger | grep -A3 "com.example.drm"
```

**预期**：该层 composition type 变为 DEVICE（若 HWC 接受），日志 `allowListed=1`。

### 7.3 验证截屏仍受保护

```bash
adb shell screencap -p /sdcard/s.png
adb pull /sdcard/s.png
```

检查截图中 secure 区域是否仍为黑块。**这一步必须做**——白名单只解除合成约束，不应解除截屏保护。

### 7.4 数据口径

| 指标 | 口径 |
|---|---|
| secure 层数 | 日志中 `layerSecure=1` 的独立层数 |
| 放行率 | `allowListed=1` 次数 / `layerSecure=1` 次数 |
| 画质对比 | 放行前后同一帧的 PSNR |
| 截屏保护 | 截图是否含 secure 内容 |

---

## 八、排错表

| 现象 | 原因 | 定位 | 解决 |
|---|---|---|---|
| 白名单不生效 | 层名不匹配 | 日志看实际层名 | 用日志里的完整名或前缀 |
| 放行后黑屏 | HWC 不接受 secure 层 | `logcat -s ComposerHal` | 说明该屏 plane 不支持 secure，撤销放行 |
| 放行后画质下降 | 硬件合成的色彩处理不同 | 对比 PSNR | 属预期，评估是否可接受 |
| 截屏出现 secure 内容 | 另一条保护路径被破坏 | 检查 WMS 的 FLAG_SECURE 处理 | 本改动不应影响，需单独排查 |
| 审计日志刷屏 | DRM 播放每秒触发 | 正常 | 只在排查时开启 |
| DRM 认证失败 | Widevine 检测到非 secure 路径 | `logcat -s MediaDrm` | 撤销放行 |
| 仪表屏整屏异常 | 输出本身 secure，走了另一分支 | 看 `outputSecure=1` | 该场景不触发本逻辑 |

---

## 九、风险与回退

### 9.1 风险矩阵

| 风险 | 等级 | 影响 |
|---|---|---|
| 内容泄露 | **极高** | 受保护内容进入普通 buffer，可能被恶意程序读取 |
| DRM 失效 | 高 | Widevine 认证失败，视频黑屏 |
| 合规问题 | 高 | 违反内容保护协议，可能导致授权被撤销 |
| 画质差异 | 中 | 硬件合成与 GPU 合成色彩处理不同 |
| 覆盖范围失控 | 中 | 前缀匹配误伤其他层 |

### 9.2 回退

1. **属性回退**：`setprop persist.sys.sf.demo.secure_allow_list ""`，下一帧生效。
2. **代码回退**：整个定制块是独立 `if`，删除即还原。
3. **紧急处置**：若发现泄露，立即清空白名单并抓 `logcat` 留证。

### 9.3 上线检查（比其它案例更严格）

- [ ] 默认白名单为空
- [ ] 放行的层已逐个人工确认「该输出环境可控」
- [ ] DRM 内容放行后仍能正常播放（未触发认证失败）
- [ ] 截屏、录屏仍能正确排除 secure 内容
- [ ] 安全团队已评审
- [ ] 有审计日志可追溯
- [ ] 已评估合规风险并留档

---

## 十、延伸问答

### Q1：为什么 secure 层走 GPU 合成反而是安全的？

因为 GPU 有 protected mode（受保护执行环境）：在 secure 上下文中创建的纹理和 framebuffer 对普通进程不可读，即使被换出到内存也是加密的。GPU 把 secure 内容合进 secure client target，再由 HWC 送到 secure plane，全程不经过普通 buffer。

### Q2：`outputState.isSecure` 对物理屏怎么确定？

由 Display 的配置决定，源头是 HWC 的 `getDisplayCapabilities` 里是否有 secure 相关能力，以及产品的 `DisplayDevice` 配置。车机仪表屏常见做法是整屏配置为 secure；手机主屏通常非 secure（否则所有内容都要走 secure 通道，性能代价大）。

### Q3：放行后 `dumpsys SurfaceFlinger` 显示 DEVICE，是否代表真的走了硬件？

不一定。`setCompositionType(DEVICE)` 只是 SF 的申请，HWC 仍可能在 `validateDisplay` 里拒绝并改回 CLIENT。要确认最终结果，必须在 `validateDisplay` 之后再看一次类型（`dumpsys` 显示的是最终状态，所以通常可信）。

### Q4：虚拟屏能是 secure 吗？

能。创建虚拟显示时可以指定 secure 标志（`DisplayDeviceState.isSecure`），此时 `outputState.isSecure` 为真，secure 层可以直接走该通道而不回退。这是「录屏录不到 DRM 内容」的实现基础——录屏虚拟屏通常非 secure，secure 层自动回退到 GPU 的 secure 上下文，而该上下文的内容无法被录屏读取。

### Q5：能否做到「只放行某个 pixel format 的 secure 层」？

可以，判据里加 `state.bufferFormat` 判断。但意义不大——secure 的安全性不取决于格式。反而增加复杂度。推荐按层名放行，语义更清晰。

### Q6：这个定制会影响 Widevine L1 吗？

会。Widevine L1 要求内容全程在 secure 路径，SF 放行 secure 层走非 secure 输出会被 DRM 实现检测到（通常通过 `MediaDrm` 的 secure decoder 与输出配置校验），结果是拒绝播放或降级到 L3。**这是放行最主要的副作用**，务必在目标机型上实测。

---

## 附：本文引用行号汇总

| 文件 | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp` | 302 | `forceClientComposition` 复位 |
| 同上 | 309-311 | secure 层 + 非 secure 输出判定 |
| 同上 | 351-353 | dataspace 不支持判定（关联） |
| 同上 | 552 | 其他运行时条件 |
| 同上 | 764-767 | `isClientCompositionForced`（回退最终落点） |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
