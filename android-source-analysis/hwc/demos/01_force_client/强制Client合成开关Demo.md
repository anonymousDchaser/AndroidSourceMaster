# 强制 Client 合成开关 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 案例一「强制 Client 合成开关」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录。
> **一句话结论**：全局强制 GPU 合成最安全的落点是 `OutputLayer::isClientCompositionForced`（`OutputLayer.cpp:764-767`）。在此处读属性开关并返回 `true`，可以复用原生去重逻辑、不触碰 HWC 的三段式握手，并且天然支持逐层排除。

---

## 一、场景与需求

### 1.1 这个开关解决什么问题

HWC 硬件合成（DEVICE 合成）是默认路径：图层直接送 DPU，不经过 GPU，省电且延迟低。但它是**黑盒**——出了问题很难判断是 SF 的合成计划错了，还是厂商 Composer 实现有 bug。

「强制 Client 合成」把整条链路切成两半：

- **DEVICE 路径**：SF 决定 → HWC 校验 → DPU 合成 → 上屏。出问题的地方可能在 SF、HAL、驱动任意一处。
- **CLIENT 路径**：SF 决定 → GPU 把各层画进 client target → HWC 只负责把这一张贴上屏。GPU 这一环是 AOSP 通用代码，可控可测。

一旦把 CLIENT 和 DEVICE 两条路径的画面拿来对比，问题定位就变成二分查找：

| 现象 | 结论 |
|---|---|
| 强制 CLIENT 后正常，DEVICE 异常 | 问题在 HWC 合成侧（HAL 实现、plane 配置、格式支持） |
| 两条路径都异常 | 问题在 SF 决策或上层内容本身 |
| 强制 CLIENT 后更异常 | GPU 侧问题（驱动、格式转换、颜色空间） |

### 1.2 手机视角

- **显示花屏/绿屏定位**：某机型只在硬件合成时花屏，强制 CLIENT 后恢复，即可判定是 DPU plane 配置或格式转换问题，不必逐层翻 HAL 日志。
- **视频 HDR 偏色**：CLIENT 路径会经过 GPU 的 dataspace 转换，若两条路径色偏不同，可区分是 HWC 的色彩处理还是 GPU 的 shader 问题。
- **性能基线对比**：量化 GPU 合成相对硬件合成的功耗与延迟代价，为「要不要为某个特性放弃硬件合成」提供数据。

### 1.3 车机 / DVR 视角

- **多屏异显调试**：车机常有主驾屏、副驾屏、仪表屏。某一块屏异常时，单独对该屏强制 CLIENT，可快速判断是屏特有配置问题还是全局合成问题。
- **倒车影像延迟**：倒车影像要求极低延迟，通常走 overlay plane 直通。调试时需要临时切 CLIENT 对比延迟差异，确认 overlay 路径是否真的生效。
- **虚拟屏录制**：DVR 的录制通道本身就是虚拟屏，强制 CLIENT 可以排除 HAL 虚拟屏实现的干扰。

### 1.4 痛点

现有做法通常是「改代码 + 重编译 + 刷机」，一轮 20 分钟以上，且无法在用户现场动态开启。需要的是一行 `setprop` 就能翻转、且能精确控制作用范围的开关。

### 1.5 可量化验收指标

| 指标 | 目标值 | 测量方式 |
|---|---|---|
| 开关生效时延 | `setprop` 后 ≤ 2 帧（约 33ms @60Hz） | 连续 `dumpsys SurfaceFlinger` 采样 |
| 覆盖范围 | 目标 Display 的**全部**可见 Layer 变为 CLIENT | `dumpsys SurfaceFlinger` 的 composition type 字段 |
| 逐层排除 | 指定 Layer 仍走 DEVICE | 同上，观察被排除层 |
| 回退代价 | `setprop` 置 0 后下一帧恢复 | 无需重启 SF |
| 稳定性 | 连续翻转 100 次不崩、不漏层 | 脚本循环 + `dumpsys` 校验 |

---

## 二、AOSP 原生实现全景

### 2.1 调用链

强制合成的判定发生在 `CompositionEngine` 内部，从 SF 的一次刷新开始：

```
SurfaceFlinger::composite
  └─ CompositionEngine::present / prepare
       └─ Output::prepareFrame
            └─ Output::writeCompositionState          (Output.cpp:793)
                 └─ OutputLayer::writeStateToHWC      (OutputLayer.cpp:357)
                      └─ OutputLayer::writeCompositionTypeToHWC   (OutputLayer.cpp:649)
                           └─ OutputLayer::isClientCompositionForced (OutputLayer.cpp:764)
```

关键点：**判定函数 `isClientCompositionForced` 在写 HWC 之前被调用**，它的返回值直接决定是否把 `requestedCompositionType` 覆写成 `CLIENT`。

### 2.2 核心源码：`writeCompositionTypeToHWC`

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 649-673
void OutputLayer::writeCompositionTypeToHWC(HWC2::Layer* hwcLayer,
                                            Composition requestedCompositionType,
                                            bool isPeekingThrough, bool skipLayer) {
    auto& outputDependentState = editState();

    if (isClientCompositionForced(isPeekingThrough)) {                      // 行 654
        // If we are forcing client composition, we need to tell the HWC
        requestedCompositionType = Composition::CLIENT;                      // 行 656
    }

    // Set the requested composition type with the HWC whenever it changes
    // We also resend the composition type when this layer was previously skipped, to ensure that
    // the composition type is up-to-date.
    if (outputDependentState.hwc->hwcCompositionType != requestedCompositionType ||
        (outputDependentState.hwc->layerSkipped && !skipLayer)) {            // 行 662-663
        outputDependentState.hwc->hwcCompositionType = requestedCompositionType;

        if (auto error = hwcLayer->setCompositionType(requestedCompositionType);
            error != hal::Error::NONE) {                                     // 行 666
            ALOGE("[%s] Failed to set composition type %s: %s (%d)", getLayerFE().getDebugName(),
                  to_string(requestedCompositionType).c_str(), to_string(error).c_str(),
                  static_cast<int32_t>(error));
        }
    }
}
```

**逐段讲解**：

- `行 654`：唯一的判定入口。`isPeekingThrough` 是「预览穿透」标记，某些场景下（如启动窗口动画）需要穿透层不参与强制。
- `行 656`：命中后直接把期望类型改成 `CLIENT`——注意这是**覆写**，不是追加，说明它优先级高于 HWC 的推荐类型。
- `行 662-663`：去重条件。只有「类型变化」或「上一帧被 skip 而本帧不 skip」才重发命令。这意味着**开关必须在判定函数内生效**，如果加在 `行 666` 之后，会被去重逻辑跳过，导致切换开关后部分层不生效。
- `行 666`：真正写入 HWC 命令队列。此处的错误只打日志不中断，说明单层设置失败不应阻塞整个合成。

### 2.3 判定函数本体

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 764-767
bool OutputLayer::isClientCompositionForced(bool isPeekingThrough) const {
    return getState().forceClientComposition ||
            (!isPeekingThrough && getLayerFE().hasRoundedCorners());
}
```

**两个原生触发条件**：

1. `forceClientComposition`：在 `OutputLayer::updateCompositionState` 阶段由多个规则置位（见 2.4）。
2. `hasRoundedCorners()`：圆角窗口必须 GPU 处理，因为 HWC 不支持圆角裁切；`isPeekingThrough` 为真时跳过该判定（预览穿透不裁圆角）。

### 2.4 `forceClientComposition` 的五个置位点

```cpp
// OutputLayer.cpp 行 302
        state.forceClientComposition = false;
// OutputLayer.cpp 行 309-311：secure 层叠加到非 secure 输出
        if ((layerFEState->isSecure && !outputState.isSecure) ||
            (state.bufferTransform & ui::Transform::ROT_INVALID)) {
            state.forceClientComposition = true;
// OutputLayer.cpp 行 351-353：dataspace 不被输出支持
    if (layerFEState->forceClientComposition || !profile.isDataspaceSupported(state.dataspace) ||
        forceClientComposition) {
        state.forceClientComposition = true;
// OutputLayer.cpp 行 552：其他运行时条件
            editState().forceClientComposition = true;
```

| 行号 | 触发条件 | 典型场景 |
|---|---|---|
| 302 | 每帧复位为 false | 保证状态不残留 |
| 309-311 | secure 层 + 非 secure 输出，或 `ROT_INVALID` | 播放 DRM 内容、异常变换 |
| 351-353 | dataspace 不支持、层自身要求 CLIENT | HDR 视频、色彩空间转换 |
| 552 | 其他运行时条件（如 buffer 格式不支持） | 厂商格式、特殊像素格式 |

**重要**：这些是「被动回退」——SF 发现硬件做不了才退回 GPU。我们要做的开关是「主动强制」，性质不同，但落点可以复用同一个函数。

### 2.5 上层调用：`Output.cpp:851`

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp 行 851
        layer->writeStateToHWC(includeGeometry, skipLayer, z++, overrideZ, isPeekingThrough);
```

`Output::writeCompositionState`（`行 793`）遍历所有 Layer，对每层调用 `writeStateToHWC`（`OutputLayer.cpp:357`），后者再调用 `writeCompositionTypeToHWC`。所以我们的开关**天然是逐层生效的**，这也为「逐层排除」提供了可能。

### 2.6 时序图

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant OUT as Output
    participant OL as OutputLayer
    participant HWC as HWC2 Layer
    participant HAL as Composer HAL
    SF->>OUT: composite 一帧
    OUT->>OUT: writeCompositionState 遍历 Layer
    OUT->>OL: writeStateToHWC 逐层
    OL->>OL: writeCompositionTypeToHWC
    OL->>OL: isClientCompositionForced 判定
    alt 强制命中
        OL->>OL: 覆写为 CLIENT
    end
    OL->>HWC: setCompositionType
    HWC->>HAL: 命令入队
    HAL-->>SF: validateDisplay 返回 change
    SF->>SF: 被拒层改 GPU 合成
    SF->>HAL: presentDisplay
```

---

## 三、原生能力边界

### 3.1 原生能做什么

| 能力 | 落点 | 说明 |
|---|---|---|
| 单层被动强制 | `OutputLayer.cpp:309-311` | secure 层叠加到非 secure 输出时自动回退 |
| 圆角层强制 | `OutputLayer.cpp:765-766` | `hasRoundedCorners` 命中 |
| dataspace 不支持时回退 | `OutputLayer.cpp:351-353` | HDR / 广色域场景 |
| 逐层精确控制 | `LayerFEState.forceClientComposition` | 上层（SF）可对单层置位 |

### 3.2 原生做不到什么

1. **没有全局开关**。AOSP 从未提供「所有层强制 CLIENT」的属性或调试命令。`debug.sf.*` 系列里没有这一项。
2. **没有运行时切换能力**。上述所有条件都由 buffer 属性或输出配置推导，改代码才能改结果，无法 `setprop` 动态翻转。
3. **没有按 Display 粒度控制**。判定函数只看到层状态和输出状态，不区分是哪个物理屏——虽然 `OutputLayer` 属于某个 `Output`，但没有按 displayId 过滤的现成机制。
4. **`dumpsys SurfaceFlinger --layer` 在本基线不可用**，验证时只能读完整 `dumpsys` 的 layer 段落。

### 3.3 为什么原生不做

强制 CLIENT 会让 GPU 承担全部合成，功耗和延迟显著上升（典型场景 GPU 合成比硬件合成多 30-100mW、延迟多 1-2 帧）。这是调试手段而非产品特性，AOSP 不提供常态开关是合理的——它只保证「硬件做不了时能退回」，不提供「主动放弃硬件」的入口。

---

## 四、定制方案设计与选型

### 4.1 方案 A：改判定函数 `isClientCompositionForced`

在 `OutputLayer.cpp:764-767` 里，读到开关就返回 `true`。

```cpp
bool OutputLayer::isClientCompositionForced(bool isPeekingThrough) const {
    if (gForceClientComposition) return true;        // 新增
    return getState().forceClientComposition ||
            (!isPeekingThrough && getLayerFE().hasRoundedCorners());
}
```

- **优点**：判定最靠前，后续去重逻辑（`:662-663`）自动生效；逐层调用，可扩展排除名单。
- **缺点**：需要能在 `const` 方法里访问全局状态（用文件级静态变量即可）。

### 4.2 方案 B：在 `writeCompositionTypeToHWC` 里后置覆写

```cpp
if (gForceClientComposition) requestedCompositionType = Composition::CLIENT;
```

- **优点**：改动最少，一行。
- **缺点**：位置在原生判定之后、去重之前。若原生已判定 CLIENT 则无影响；若原生判定 DEVICE，覆写后类型变化会触发重发，逻辑上可行。但**破坏了「唯一判定入口」的结构**，后续维护者容易漏看。

### 4.3 方案 C：在 `Output` 层统一改

在 `Output::writeCompositionState` 里遍历时直接改 `requestedCompositionType`。

- **优点**：一处控制整个 Output。
- **缺点**：`Output` 层拿不到 `OutputLayer` 的内部状态，且与 `writeStateToHWC` 的参数耦合，改动面更大。

### 4.4 方案 D：在 HWC2 `Layer::setCompositionType` 拦截

- **优点**：最底层，能拦住所有来源。
- **缺点**：**最危险**。此处是 HAL 命令入队的最后一步，拦截会让 SF 的内部状态（`hwcCompositionType`）与实际下发不一致，导致去重逻辑失效、validate 结果错乱。

### 4.5 方案对比

| 维度 | A 判定函数 | B 后置覆写 | C Output 层 | D HWC2 层 |
|---|---|---|---|---|
| 改动行数 | 2 | 1 | 5+ | 3 |
| 与原生去重兼容 | ✅ 完全兼容 | ⚠️ 部分 | ⚠️ 部分 | ❌ 破坏 |
| 逐层排除扩展性 | ✅ 容易 | ⚠️ 需另加判断 | ⚠️ 需另加判断 | ❌ 难 |
| 状态一致性 | ✅ 一致 | ✅ 一致 | ⚠️ 有风险 | ❌ 不一致 |
| 对 validate 影响 | 无 | 无 | 无 | 可能错乱 |
| 推荐度 | **★★★★★** | ★★★☆☆ | ★★☆☆☆ | ★☆☆☆☆ |

**选 A**。

### 4.6 影响面分析

| 受影响项 | 影响 | 应对 |
|---|---|---|
| GPU 合成负载 | 全部层走 GPU，负载显著上升 | 只在调试期开启 |
| 功耗 | 上升 30-100mW | 同上 |
| 延迟 | 多 1-2 帧 | 倒车影像等场景禁止长期开启 |
| HWC HAL 调用 | `setCompositionType` 参数全变 CLIENT | HAL 需正确处理（标准行为） |
| validate 结果 | change 列表会全部变成 CLIENT | 预期行为 |
| secure 内容 | GPU 合成 secure buffer 需要 secure GPU 上下文 | 若不支持会黑屏，需注意 |

---

## 五、完整实现

### 5.1 属性设计

| 属性 | 类型 | 默认 | 作用 |
|---|---|---|---|
| `persist.sys.sf.demo.force_client` | bool | `false` | 全局强制 CLIENT 合成 |
| `persist.sys.sf.demo.force_client_skip` | string | `""` | 排除名单，逗号分隔的 layer 名前缀 |

选择 `persist.sys.*` 而非 `debug.sf.*` 的原因：`persist.sys.*` 在 user 版可读、`adb shell` 可写（需 shell 权限），便于现场调试；`debug.sf.*` 在非 debuggable 版本不可写。

### 5.2 补丁

```diff
--- a/frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp
+++ b/frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp
@@ -1,6 +1,8 @@
 #include "OutputLayer.h"
 
+#include <android-base/properties.h>
+#include <string>
+#include <vector>
 #include <compositionengine/CompositionEngine.h>
 #include <compositionengine/DisplayColorProfile.h>
 #include <compositionengine/LayerFE.h>
@@ -760,10 +762,48 @@
+namespace {
+
+// 读属性：persist.sys.sf.demo.force_client
+bool readForceClientProperty() {
+    return android::base::GetBoolProperty("persist.sys.sf.demo.force_client", false);
+}
+
+// 读排除名单：persist.sys.sf.demo.force_client_skip
+// 形如 "Wallpaper,StatusBar"，按 layer 名前缀匹配
+std::vector<std::string> readSkipList() {
+    std::string raw = android::base::GetProperty("persist.sys.sf.demo.force_client_skip", "");
+    std::vector<std::string> out;
+    if (raw.empty()) return out;
+    size_t start = 0;
+    while (start <= raw.size()) {
+        size_t comma = raw.find(',', start);
+        std::string item = raw.substr(start, comma == std::string::npos ? std::string::npos
+                                                                        : comma - start);
+        if (!item.empty()) out.push_back(item);
+        if (comma == std::string::npos) break;
+        start = comma + 1;
+    }
+    return out;
+}
+
+} // namespace
+
 bool OutputLayer::isClientCompositionForced(bool isPeekingThrough) const {
+    // ===== 定制起点：全局强制 CLIENT 合成开关 =====
+    if (readForceClientProperty()) {
+        const std::string name = getLayerFE().getDebugName();
+        for (const auto& skip : readSkipList()) {
+            if (name.rfind(skip, 0) == 0) {
+                // 命中排除名单，保持原生判定
+                return getState().forceClientComposition ||
+                        (!isPeekingThrough && getLayerFE().hasRoundedCorners());
+            }
+        }
+        return true;
+    }
+    // ===== 定制终点 =====
     return getState().forceClientComposition ||
             (!isPeekingThrough && getLayerFE().hasRoundedCorners());
 }
```

### 5.3 逐段讲解

**头文件**：`android-base/properties.h` 提供 `GetBoolProperty` / `GetProperty`。`OutputLayer.cpp` 原本没有包含它，需要显式加。

**为什么用匿名 namespace**：两个辅助函数只在本文件使用，放匿名 namespace 可避免符号污染，也不会被其他编译单元意外链接。

**为什么每次合成都读属性**：`GetProperty` 底层是 `__system_property_get`，读的是共享内存，单次开销约几十纳秒。相比一帧合成的毫秒级开销可以忽略。若要更严格，可用 `__system_property_serial` 做变化检测，但对调试开关而言是过度设计。

**排除名单用前缀匹配**：`name.rfind(skip, 0) == 0` 表示 `name` 以 `skip` 开头。这样写 `Wallpaper` 就能匹配 `Wallpaper#0`、`Wallpaper#1` 等所有 wallpaper 层。

**为什么排除分支要重走原生判定**：保持被排除层的原生语义（secure 层仍然回退、圆角层仍然回退），只取消「主动强制」这一层，逻辑更干净。

### 5.4 开关语义定义

| 属性组合 | 行为 |
|---|---|
| `force_client=false` | 完全原生行为，无任何影响 |
| `force_client=true`，无排除名单 | 所有层强制 CLIENT |
| `force_client=true`，有排除名单 | 除名单外所有层强制 CLIENT |
| `force_client` 从 true 改 false | 下一帧恢复原生判定，被强制层重新走 HWC |

---

## 六、集成与编译

### 6.1 编译

`OutputLayer.cpp` 属于 `libcompositionengine`，被 SF 链接：

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <产品>

# 只编 CompositionEngine 及其依赖
mmma frameworks/native/services/surfaceflinger/CompositionEngine -j$(nproc)

# 或直接编 SF（会带上依赖）
mmm frameworks/native/services/surfaceflinger -j$(nproc)
```

产物：

- `out/target/product/<产品>/system/lib64/libcompositionengine.so`
- 若编了 SF，还有 `system/bin/surfaceflinger`

### 6.2 部署

```bash
adb root
adb remount
adb push out/target/product/<产品>/system/lib64/libcompositionengine.so /system/lib64/
adb shell stop surfaceflinger
adb shell start surfaceflinger
```

> SF 不支持热重载，必须重启进程。`stop/start surfaceflinger` 会导致短暂黑屏，属正常。

### 6.3 属性权限

`persist.sys.*` 属性默认只有 `system` 及更高权限可写。`adb shell` 通过 `shell` 用户执行 `setprop` 时，需要在 `system/core/rootdir/init.rc` 或产品的 `property_contexts` 里放开：

```
# device/<vendor>/<product>/sepolicy/property_contexts
persist.sys.sf.demo. u:object_r:system_prop:s0 exact string
```

若不放开，`setprop` 会返回 `Failed to set property`。调试期也可临时 `adb shell su 0 setprop ...`。

---

## 七、验证方法

### 7.1 基础开关验证

```bash
# 1. 记录基线
adb shell dumpsys SurfaceFlinger > /tmp/before.txt

# 2. 开启开关
adb shell setprop persist.sys.sf.demo.force_client true

# 3. 等两帧后采样
sleep 0.2
adb shell dumpsys SurfaceFlinger > /tmp/after.txt

# 4. 对比 composition type
grep -c "Composition type: CLIENT" /tmp/before.txt
grep -c "Composition type: CLIENT" /tmp/after.txt
```

**预期**：`after` 的 CLIENT 层数应显著大于 `before`，且等于所有可见层数（除排除名单）。

### 7.2 逐层确认

```bash
adb shell dumpsys SurfaceFlinger | grep -A2 "Layer name"  | head -60
```

逐层看 `Composition type`，确认：

- 目标层全部为 `CLIENT`；
- 排除名单内的层保持原类型（可能是 `DEVICE`）。

### 7.3 验证排除名单

```bash
adb shell setprop persist.sys.sf.demo.force_client_skip "Wallpaper"
adb shell dumpsys SurfaceFlinger | grep -B2 -A2 "Wallpaper"
```

**预期**：Wallpaper 层仍为 `DEVICE`，其他层为 `CLIENT`。

### 7.4 用 Perfetto 确认 GPU 参与

```bash
# 抓 3 秒，看 GPU 合成耗时
adb shell perfetto -o /data/misc/perfetto-traces/sf.pftrace -t 3s \
  -b 32mb sched freq idle gfx view
adb pull /data/misc/perfetto-traces/sf.pftrace
```

在 Perfetto UI 里看：

- **GPU completion** 轨道出现持续的合成工作；
- **SurfaceFlinger** 的 `composite` 切片变长；
- `RenderThread` 的 `DrawFrame` 出现（GPU 合成在 SF 的 RenderEngine 线程执行）。

### 7.5 数据口径

| 指标 | 口径 | 采集方式 |
|---|---|---|
| CLIENT 层占比 | CLIENT 层数 / 总可见层数 | `dumpsys` 计数 |
| 开关生效时延 | 从 `setprop` 返回到 CLIENT 层数达标的时间 | 脚本按 16ms 间隔采样 |
| GPU 负载增量 | 开启前后 `gpu_utilization` 均值差 | `dumpsys gpu` 或 Perfetto |
| 帧耗时增量 | `composite` 切片 P50/P90 差 | Perfetto SQL |
| 功耗增量 | 同场景 5 分钟平均电流差 | `dumpsys batterystats` |

### 7.6 回归脚本

```bash
#!/system/bin/sh
# 连续翻转 100 次，验证不崩不漏
for i in $(seq 1 100); do
    if [ $((i % 2)) -eq 0 ]; then
        setprop persist.sys.sf.demo.force_client true
    else
        setprop persist.sys.sf.demo.force_client false
    fi
    sleep 0.05
done
# 最后确认 SF 存活
pidof surfaceflinger
```

**预期**：脚本结束后 `pidof surfaceflinger` 有输出，且开关状态与最后一次设置一致。

---

## 八、排错表

| 现象 | 可能原因 | 定位 | 解决 |
|---|---|---|---|
| `setprop` 后无变化 | 属性未真正写入 | `getprop persist.sys.sf.demo.force_client` | 检查 SELinux 拒绝：`adb shell dmesg \| grep avc` |
| 部分层未变 CLIENT | 命中排除名单 | 检查 `force_client_skip` 值 | 清空排除名单后重试 |
| 全部层无变化 | 补丁未生效（so 未更新） | `ls -l /system/lib64/libcompositionengine.so` 看时间戳 | 确认 push 路径与进程重启 |
| 黑屏 | secure 内容无法在 GPU 合成 | `logcat \| grep -i "secure\|CLIENT"` | 关闭开关或排除 secure 层 |
| 花屏 | GPU 不支持该层格式 | 对比 DEVICE 路径是否正常 | 属 GPU 驱动问题，非开关问题 |
| 帧率掉一半 | GPU 合成负载过高 | Perfetto 看 GPU 利用率 | 缩小强制范围（用排除名单） |
| SF 崩溃 | 补丁逻辑异常（如空指针） | `logcat \| grep surfaceflinger` | 检查 `getLayerFE()` 是否可能为空 |
| 开关生效但有残留 | 去重逻辑导致部分层未重发 | 观察是否只有个别层 | 翻转后触发一次全量重绘（如旋转屏幕） |

---

## 九、风险与回退

### 9.1 风险

| 风险 | 等级 | 说明 |
|---|---|---|
| 功耗上升 | 中 | 全 GPU 合成典型多 30-100mW，长时间开启影响续航 |
| 延迟增加 | 中 | 多 1-2 帧，倒车影像、游戏等场景不可接受 |
| secure 内容黑屏 | 高 | GPU 若无 secure 上下文，DRM 内容无法合成 |
| 性能回归 | 中 | 低端 GPU 上可能掉帧 |
| 属性泄漏到量产 | 高 | 若默认值误设为 true，量产机全部走 GPU |

### 9.2 回退设计

1. **默认值必须为 false**：`GetBoolProperty(..., false)` 的第二个参数是编译期常量，代码层面保证默认原生行为。
2. **一键回退**：`setprop persist.sys.sf.demo.force_client false`，下一帧生效，无需重启。
3. **编译期开关**：如需彻底移除，用 `#ifdef` 包住整段定制代码，`BoardConfig.mk` 不定义宏即完全回到原生。
4. **不改变原生语义**：补丁只在 `isClientCompositionForced` 入口加一层判断，原生分支完整保留，删除补丁即可还原。

### 9.3 上线前检查清单

- [ ] 属性默认值确认是 `false`
- [ ] 量产 `property_contexts` 未对第三方应用开放写权限
- [ ] secure 场景（DRM 视频播放）已验证不会黑屏
- [ ] 排除名单机制已验证
- [ ] 连续翻转 100 次无崩溃
- [ ] `dumpsys SurfaceFlinger` 输出无异常报错

---

## 十、延伸问答

### Q1：为什么不能直接在 `HWC2::Layer::setCompositionType` 里改？

因为 `OutputLayer::writeCompositionTypeToHWC` 在调用它之前，已经把 `outputDependentState.hwc->hwcCompositionType` 记成了 `requestedCompositionType`（`行 664`）。如果在 HWC2 层再改，SF 记录的类型和实际下发的不一致，下一帧的去重判断（`行 662`）就会误判为「没变化」而跳过更新，导致开关翻转后部分层不生效。状态一致性是这类补丁的第一原则。

### Q2：为什么排除名单用 layer 名前缀，而不是 layer id？

`layer id` 是 SF 内部递增分配的，每次进程重启都会变，无法写进静态配置。`getDebugName()` 返回的是可读名称（通常含包名或窗口标题），相对稳定。用前缀匹配可以一次覆盖同一类的多个层实例。若需要更精确，可用 `getLayerFE().getSequence()`，但它同样不稳定。

### Q3：强制 CLIENT 后，HWC 的 `validateDisplay` 还会返回 change 吗？

会，但内容不同。正常情况下 HWC 可能因为 plane 不够或格式不支持返回 `COMPOSITION_CLIENT` 类型的 change；强制 CLIENT 后，SF 已经主动把类型设成 CLIENT，HWC 通常不会再对这些层返回 change（因为它已经满足了）。若仍返回，说明 HAL 实现有问题——这本身就是一个有价值的诊断信号。

### Q4：这个开关能用来测「GPU 合成性能上限」吗？

可以，但要注意口径。强制 CLIENT 测的是「全部层都由 GPU 合成」的最坏情况，而真实场景通常是混合合成（部分 DEVICE 部分 CLIENT）。测性能上限时，建议同时记录层数、分辨率、像素格式，否则不同场景的数据不可比。

### Q5：为什么每次合成读属性，而不是缓存到成员变量？

`OutputLayer` 是每层一个实例，缓存到成员无法感知属性变化，需要额外的监听机制。而 `__system_property_get` 读共享内存，开销在纳秒级，相对一帧合成的毫秒级开销可忽略。若确实要优化，可在 `SurfaceFlinger` 启动时读一次存全局静态变量，代价是必须重启 SF 才能改开关——对调试工具来说不值得。

### Q6：如果只想对某一个物理屏强制 CLIENT，怎么改？

需要把 displayId 传进判定函数。`OutputLayer` 通过 `getOutput()` 能拿到所属 `Output`，但 `Output` 不直接暴露 displayId。可行做法是：在 `Output` 上增加一个成员标记（在 `SurfaceFlinger::processDisplayAdded` 时按 displayId 设置），`OutputLayer` 通过 `getOutput()->shouldForceClient()` 查询。改动面比全局开关大，属于案例之外的扩展。

---

## 附：本文引用行号汇总

| 文件（相对 AOSP 根） | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp` | 649-673 | `writeCompositionTypeToHWC` 全函数 |
| 同上 | 654 | `isClientCompositionForced` 判定入口 |
| 同上 | 656 | 覆写为 `Composition::CLIENT` |
| 同上 | 662-663 | 类型去重条件 |
| 同上 | 666 | `hwcLayer->setCompositionType` |
| 同上 | 764-767 | `isClientCompositionForced` 函数体 |
| 同上 | 302 | 每帧复位 `forceClientComposition` |
| 同上 | 309-311 | secure 层 + 非 secure 输出判定 |
| 同上 | 351-353 | dataspace 不支持判定 |
| 同上 | 552 | 其他运行时条件置位 |
| 同上 | 357 | `writeStateToHWC` 入口 |
| `frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp` | 793 | `writeCompositionState` |
| 同上 | 851 | 逐层调用 `writeStateToHWC` |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
