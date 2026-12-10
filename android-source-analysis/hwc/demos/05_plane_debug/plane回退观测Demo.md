# plane 回退观测 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 场景 2「plane 数限制调试」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。
> **一句话结论**：HAL 拒绝硬件合成的结果集中在 `Display::getChangedCompositionTypes`（`HWC2.cpp:161-189`）。在这里统计每个 display 的回退层数并打日志，是**零风险**的观测型定制——不改变任何合成决策，只把黑盒结果变透明。

---

## 一、场景与需求

### 1.1 问题：为什么我的层没走硬件合成

SF 把层交给 HWC 后，HWC 可以在 `validateDisplay` 阶段返回 `COMPOSITION_CLIENT`，表示「这层我做不了，你 GPU 合成吧」。常见原因：

| 原因 | 表现 | 归属 |
|---|---|---|
| plane 数量不够 | 层数 > 可用 plane 数 | 硬件限制 |
| 格式不支持 | 特定像素格式无法直通 | HAL 能力 |
| 缩放超限 | 缩放比例超出 plane 能力 | 硬件限制 |
| 旋转不支持 | 需要非 0/90/180/270 的变换 | 硬件限制 |
| secure 属性不匹配 | secure 层 + 非 secure 输出 | SF 决策（`OutputLayer.cpp:309-311`） |
| 混合模式不支持 | 非 premultiplied alpha | HAL 能力 |
| 尺寸限制 | 超过 plane 最大宽高 | 硬件限制 |

问题是：**SF 侧不知道 HWC 为什么拒绝**。HAL 只返回一个 `Composition::CLIENT`，不返回原因。开发者看到的就是「层变成 CLIENT 了」，然后开始猜。

### 1.2 手机视角

- **游戏掉帧排查**：某游戏有 5 个层，硬件 plane 只有 4 个，第 5 层永远走 GPU。表现为 GPU 负载高但画面不卡，功耗偏高。不观测就发现不了。
- **视频 HDR 回退**：HDR 视频层因格式不支持回退，画质下降但用户说不清。
- **多窗口场景**：分屏时层数翻倍，超过 plane 数后部分回退，导致一侧流畅一侧卡。

### 1.3 车机 / DVR 视角

- **多屏共享 plane**：车机多屏共用一个 DPU，plane 是全局资源。主屏用多了，副屏就不够。需要按屏统计回退率。
- **倒车影像**：要求 overlay 直通，若被回退到 GPU 会增加延迟。必须能观测到。
- **DVR 录制**：录制通道的层若被回退，GPU 负载上升会影响主屏流畅度。

### 1.4 痛点

`dumpsys SurfaceFlinger` 能看到每层的 composition type，但**看不出原因**，也**没有历史趋势**——只能看到当前这一帧的状态，无法回答「过去 10 分钟回退了多少次」「哪个层最常被拒」。

### 1.5 验收指标

| 指标 | 目标 | 测量方式 |
|---|---|---|
| 能看到回退发生 | 每次回退有日志 | `logcat -s SurfaceFlinger` |
| 能按屏统计 | 每个 display 独立计数 | 日志/dumpsys |
| 能按层统计 | 每个层被拒次数 | 同上 |
| 零性能影响 | 开关关闭时无额外开销 | 对比帧耗时 |
| 无行为改变 | 合成结果与原版完全一致 | 画面比对 |

---

## 二、AOSP 原生实现全景

### 2.1 回退结果的来源

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 161-189
Error Display::getChangedCompositionTypes(std::unordered_map<HWC2::Layer*, Composition>* outTypes) {
    std::vector<Hwc2::Layer> layerIds;
    std::vector<Composition> types;
    auto intError = mComposer.getChangedCompositionTypes(
            mId, &layerIds, &types);
    uint32_t numElements = layerIds.size();
    auto error = static_cast<Error>(intError);
    error = static_cast<Error>(intError);
    if (error != Error::NONE) {
        return error;
    }

    outTypes->clear();
    outTypes->reserve(numElements);
    for (uint32_t element = 0; element < numElements; ++element) {
        auto layer = getLayerById(layerIds[element]);
        if (layer) {
            auto type = types[element];
            ALOGV("getChangedCompositionTypes: adding %" PRIu64 " %s",
                    layer->getId(), to_string(type).c_str());
            outTypes->emplace(layer.get(), type);
        } else {
            ALOGE("getChangedCompositionTypes: invalid layer %" PRIu64 " found"
                    " on display %" PRIu64, layerIds[element], mId);
        }
    }

    return Error::NONE;
}
```

**关键点**：

1. `mComposer.getChangedCompositionTypes` 一次性拿到**所有**变更层（`layerIds` + `types` 两个并行数组）。
2. `ALOGV` 是 verbose 级别，生产版本默认不输出——所以平时看不到。
3. `行 171-172` 有一行重复的 `error = static_cast<Error>(intError);`（AOSP 的小冗余，无副作用）。
4. 返回值是 `unordered_map<Layer*, Composition>`，SF 拿它去更新各层的合成类型。

### 2.2 上层怎么消费

`getChangedCompositionTypes` 的结果由 `HWComposer::validateDisplay` 消费，最终更新 `OutputLayer` 的 composition type，并决定哪些层要 GPU 合成。

调用链：

```
SurfaceFlinger::composite
  └─ HWComposer::validateDisplay
       └─ Display::getChangedCompositionTypes        (HWC2.cpp:161)
            └─ Composer HAL getChangedCompositionTypes
```

### 2.3 原生已有的观测手段

| 手段 | 能看到什么 | 局限 |
|---|---|---|
| `dumpsys SurfaceFlinger` | 当前每层的 Composition type | 无原因、无历史 |
| `ALOGV("getChangedCompositionTypes: adding ...")` | 变更层 id 与类型 | 默认关闭，无统计 |
| Perfetto | `validateDisplay` 耗时 | 不含层数信息 |
| HWC HAL 自身日志 | HAL 内部决策 | 厂商实现相关，不一定有 |

### 2.4 时序

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant D as HWC2 Display
    participant HAL as Composer HAL
    SF->>HWC: validateDisplay
    HWC->>D: validate
    D->>HAL: validateDisplay
    HAL-->>D: changed types
    D->>D: getChangedCompositionTypes
    D-->>HWC: map 层到类型
    HWC-->>SF: 各层最终类型
    SF->>SF: 被拒层改 GPU 合成
```

---

## 三、原生能力边界

### 3.1 能做什么

- 拿到「哪些层被改了类型」以及「改成了什么」。
- 通过 `ALOGV` 看到变更明细（需开 verbose）。

### 3.2 做不到什么

1. **拿不到拒绝原因**。HAL 只给结果不给理由，这是 Composer HAL 接口的设计（`getChangedCompositionTypes` 只有 `layerIds` 与 `types`）。
2. **没有统计**。每次都是独立的 map，没有累计计数。
3. **不分首次/持续**。同一层连续 100 帧被拒，日志会打 100 次（若开 verbose），无法区分。
4. **无法关联到具体限制**。比如「因为缩放超限」这种信息，只有 HAL 内部知道。

### 3.3 为什么 HAL 不返回原因

Composer HAL 的设计哲学是「最小接口」：SF 只需要知道「能不能合」，不需要知道「为什么不能」。原因信息对 SF 的决策没有帮助（无论什么原因，结果都是回退 GPU）。但对**调试**很有帮助，所以厂商常在 HAL 内部打日志——代价是各厂商格式不一。

---

## 四、定制方案设计

### 4.1 方案 A：在 `getChangedCompositionTypes` 加统计与日志（推荐）

在函数末尾统计本次变更的层数、按类型分类，打一条汇总日志；同时累加到全局计数器。

- **优点**：位置精确（结果刚产生）、零行为改变、开销极小。
- **缺点**：拿不到原因（只能统计现象）。

### 4.2 方案 B：在 `HWComposer::validateDisplay` 层统计

- **优点**：能同时拿到 SF 期望类型与 HAL 最终类型，可算出「回退了多少」。
- **缺点**：需要跨函数传状态，改动面稍大。

### 4.3 方案 C：扩展 dumpsys

把计数器暴露到 `dumpsys SurfaceFlinger`。

- **优点**：可视化最好，可随时查看。
- **缺点**：需要改 dump 函数，且 SF 的 dump 结构较复杂。

### 4.4 对比

| 维度 | A 函数内统计 | B validateDisplay 层 | C 扩展 dumpsys |
|---|---|---|---|
| 改动量 | 小 | 中 | 中 |
| 行为影响 | 无 | 无 | 无 |
| 信息丰富度 | 中 | 高 | 高 |
| 实时性 | 日志实时 | 日志实时 | 需主动 dump |
| 推荐 | **先做 A** | 需要对比时 | 产品化后补 |

**推荐 A 打底，需要长期观测时再加 C**。

---

## 五、完整实现

### 5.1 统计结构

```cpp
// 文件级静态计数器（只在 SF 进程内）
struct CompositionChangeStats {
    std::atomic<uint64_t> totalValidations{0};
    std::atomic<uint64_t> totalChangedLayers{0};
    std::atomic<uint64_t> clientLayers{0};
    std::atomic<uint64_t> deviceLayers{0};
};
static CompositionChangeStats gStats;
```

用 `std::atomic` 是因为 SF 主线程与可能的 dump 线程会并发访问；单纯打日志用普通变量也行，但为后续扩展 dumpsys 预留。

### 5.2 补丁

```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp
@@ -1,5 +1,8 @@
 #include "HWC2.h"
 
+#include <android-base/properties.h>
+#include <atomic>
@@ -158,6 +161,18 @@
+namespace {
+
+struct CompositionChangeStats {
+    std::atomic<uint64_t> totalValidations{0};
+    std::atomic<uint64_t> totalChangedLayers{0};
+    std::atomic<uint64_t> clientLayers{0};
+    std::atomic<uint64_t> deviceLayers{0};
+};
+static CompositionChangeStats gStats;
+
+bool observeEnabled() {
+    return android::base::GetBoolProperty("persist.sys.sf.demo.observe_composition", false);
+}
+
+} // namespace
+
 Error Display::getChangedCompositionTypes(std::unordered_map<HWC2::Layer*, Composition>* outTypes) {
@@ -180,6 +195,30 @@
     for (uint32_t element = 0; element < numElements; ++element) {
         auto layer = getLayerById(layerIds[element]);
         if (layer) {
             auto type = types[element];
+            // ===== 定制：统计 HAL 回退 =====
+            if (observeEnabled()) {
+                gStats.totalChangedLayers.fetch_add(1, std::memory_order_relaxed);
+                if (type == Composition::CLIENT) {
+                    gStats.clientLayers.fetch_add(1, std::memory_order_relaxed);
+                } else if (type == Composition::DEVICE) {
+                    gStats.deviceLayers.fetch_add(1, std::memory_order_relaxed);
+                }
+            }
+            // ===== 定制结束 =====
             ALOGV("getChangedCompositionTypes: adding %" PRIu64 " %s",
                     layer->getId(), to_string(type).c_str());
@@ -186,6 +235,22 @@
     }
 
+    // ===== 定制：每次 validate 打一条汇总 =====
+    if (observeEnabled()) {
+        gStats.totalValidations.fetch_add(1, std::memory_order_relaxed);
+        if (numElements > 0) {
+            ALOGI("[CompChange] display=%" PRIu64 " changed=%u client=%" PRIu64
+                  " device=%" PRIu64 " totalValidations=%" PRIu64,
+                  mId, numElements,
+                  gStats.clientLayers.load(std::memory_order_relaxed),
+                  gStats.deviceLayers.load(std::memory_order_relaxed),
+                  gStats.totalValidations.load(std::memory_order_relaxed));
+        }
+    }
+    // ===== 定制结束 =====
+
     return Error::NONE;
 }
```

### 5.3 逐段讲解

**为什么统计放在 `if (layer)` 内**：`getLayerById` 失败的层（日志里会打 `invalid layer`）不该计入统计，否则数字失真。

**为什么区分 CLIENT 与 DEVICE**：`COMPOSITION_CLIENT` 表示「GPU 合成」，`DEVICE` 表示「硬件合成」。但注意：HAL 返回的变更列表里，`DEVICE` 通常不会出现（HAL 只会把层降级成 CLIENT，不会主动升级），所以 `deviceLayers` 一般恒为 0。保留它是为了防御性统计——万一厂商 HAL 有非标准行为，能看出来。

**为什么只在 `numElements > 0` 时打汇总**：绝大多数帧没有类型变更，每帧打日志会淹没 log。只在有变更时打，信噪比高。

**为什么用 `ALOGI` 而非 `ALOGV`**：这是定制加的观测日志，需要默认可见（但仍由属性开关控制）。用 `ALOGI` 便于 `logcat -s SurfaceFlinger` 直接看到。

**为什么计数器是全局而非成员**：`Display` 对象每个 display 一个，但统计需要跨 display 聚合（多屏场景下看总回退率）。全局静态最简单。若要按 display 分，改成 `std::map<HwDisplayId, CompositionChangeStats>` 即可。

### 5.4 开销评估

| 项 | 开销 |
|---|---|
| 属性读取 | 每次 `getChangedCompositionTypes` 一次，约几十 ns |
| 原子自增 | 每层一次，约 5-10 ns |
| 日志 | 仅在有变更时，字符串格式化约 1-2 µs |

相对 `validateDisplay` 的毫秒级耗时（含 HAL 跨进程调用），完全可忽略。

---

## 六、集成与编译

### 6.1 编译

```bash
cd /path/to/aosp
source build/envsetup.sh && lunch <产品>
mmm frameworks/native/services/surfaceflinger -j$(nproc)
```

`HWC2.cpp` 属于 `libsurfaceflinger`。

### 6.2 部署

```bash
adb root && adb remount
adb push out/target/product/<产品>/system/bin/surfaceflinger /system/bin/
adb shell stop surfaceflinger && adb shell start surfaceflinger
```

### 6.3 开启观测

```bash
adb shell setprop persist.sys.sf.demo.observe_composition true
```

---

## 七、验证方法

### 7.1 制造一次回退

最可靠的方式是叠加足够多的层，超过 plane 数：

```bash
# 打开多个窗口，或用一个小工具创建多个 SurfaceView
# 简单方法：分屏 + 悬浮窗 + 状态栏下拉
```

或用 secure 内容触发（`OutputLayer.cpp:309-311` 的路径）：

```bash
# 播放 DRM 内容，或用一个设了 FLAG_SECURE 的 Activity
```

### 7.2 观察日志

```bash
adb logcat -s SurfaceFlinger | grep "\[CompChange\]"
```

**预期输出**：

```
[CompChange] display=4619827259835647232 changed=1 client=1 device=0 totalValidations=1234
```

字段含义：

- `display`：HAL display id
- `changed`：本次变更的层数
- `client`：累计被判 CLIENT 的层次数
- `device`：累计被判 DEVICE 的层次数（通常 0）
- `totalValidations`：累计 validate 次数

### 7.3 计算回退率

回退率 = `client / totalChangedLayers`。

若该值持续 > 0，说明有层一直在被回退。进一步定位：

```bash
# 开 verbose 看具体是哪些层
adb shell setprop log.tag.SurfaceFlinger VERBOSE
adb logcat -s SurfaceFlinger | grep "getChangedCompositionTypes: adding"
```

### 7.4 数据口径

| 指标 | 口径 | 说明 |
|---|---|---|
| 单帧回退层数 | 本次 `changed` 中 `CLIENT` 的数量 | 需逐条日志或扩展 |
| 累计回退率 | `client / totalChangedLayers` | 粗略指标 |
| 每帧 validate 次数 | `totalValidations` 增量 | 反映合成频率 |
| 回退持续性 | 连续 N 帧都有 `changed > 0` | 说明是持续性问题 |

---

## 八、排错表

| 现象 | 原因 | 定位 | 解决 |
|---|---|---|---|
| 没有日志 | 属性未开 | `getprop` 检查 | `setprop` 置 true |
| 日志刷屏 | 每帧都有变更 | 正常（层在持续回退） | 用 `grep -c` 统计而非看全量 |
| `client` 一直涨 | 某层持续被拒 | 开 verbose 定位层 | 按原因优化（减层/改格式） |
| `device` 也涨 | HAL 行为异常 | 看是哪些层 | 联系厂商确认 |
| 计数器不涨 | 补丁未生效 | 看 so 时间戳 | 重新 push |
| `numElements` 很大 | 首次 validate 全量变更 | 正常（启动时） | 忽略前几帧 |
| 多屏数字混在一起 | 全局计数器不分屏 | 日志里有 `display` 字段可区分 | 按 display 过滤日志 |

---

## 九、风险与回退

### 9.1 风险

| 风险 | 等级 | 说明 |
|---|---|---|
| 日志量 | 低 | 仅在变更时打，正常场景很少 |
| 性能 | 极低 | 纳秒级开销 |
| 行为改变 | 无 | 只读观测，不改任何决策 |
| 计数器溢出 | 极低 | uint64 不会溢出 |

### 9.2 回退

`setprop persist.sys.sf.demo.observe_composition false` 即可完全关闭，代码保留无副作用。

### 9.3 上线检查

- [ ] 属性默认 `false`
- [ ] 生产版本日志级别确认（`ALOGI` 是否会被过滤）
- [ ] 与厂商 HAL 日志对照，确认统计口径一致

---

## 十、延伸问答

### Q1：为什么 `DEVICE` 类型几乎不会出现在变更列表里？

`getChangedCompositionTypes` 的语义是「HAL 要求变更的类型」。HAL 只会把 SF 申请的 DEVICE 降级为 CLIENT（因为做不了），不会把 CLIENT 升级为 DEVICE（SF 已经决定要 GPU 合成了）。所以列表里实际只有 CLIENT。

### Q2：能否拿到「因为什么原因被拒」？

不能，Composer HAL 接口不提供。可行的替代方案：

1. 在 HAL 实现内部打日志（需厂商配合）。
2. 用排除法：逐层减少层数、改格式、改缩放，观察何时不再回退。
3. 查 HWC 的 `getDisplayCapabilities` 与各 plane 的 `getLayerAttributes`，自行推断。

### Q3：这个统计能用来做自动化测试吗？

可以。把 `totalChangedLayers` 与 `clientLayers` 通过 dumpsys 或 sysfs 暴露，测试脚本在固定场景下采集，设定阈值（如「首页回退率 < 1%」），超阈值即失败。这是防劣化的有效手段。

### Q4：多屏场景下统计会互相干扰吗？

会。全局计数器是所有 display 的总和。日志里有 `display=` 字段，可以按 display 过滤后自行累加。若要精确分屏统计，把 `CompositionChangeStats` 改成 `std::map<HwDisplayId, CompositionChangeStats>`，但要注意并发访问需要加锁。

### Q5：`ALOGI` 在 user 版本会被过滤吗？

取决于 `log.tag.SurfaceFlinger` 的默认级别。AOSP 默认 `ALOGI` 是可见的（I 级别），但部分厂商会在 `init.rc` 里设置 `persist.log.tag.SurfaceFlinger=W`，此时 I 级日志被过滤。若发现看不到，检查该属性。

### Q6：能不能在 Perfetto 里看到这些数据？

可以，用 `ATRACE_INT` 把计数器暴露成 trace 计数器：

```cpp
ATRACE_INT("SF_ClientLayers", gStats.clientLayers.load());
```

这样在 Perfetto 时间轴上能看到回退层数的变化趋势，比日志更直观。代价是每次打点有微小开销（约 100ns），高频调用时要注意。

---

## 附：本文引用行号汇总

| 文件 | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp` | 161-189 | `getChangedCompositionTypes` 全函数 |
| 同上 | 171-172 | 重复的 error 赋值（AOSP 冗余） |
| 同上 | 180-186 | 逐层处理与 ALOGV |
| `frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp` | 309-311 | secure 层回退判定（关联） |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
