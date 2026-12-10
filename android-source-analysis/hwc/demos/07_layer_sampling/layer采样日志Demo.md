# layer 采样日志 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 场景 7「layer 采样日志」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。
> **一句话结论**：`Output::writeCompositionState`（`Output.cpp:793-830`）是「每帧、每个可见层都会经过」的唯一位置。在这里加限流采样日志，能拿到「这一帧有哪些层、层级顺序、是否被 skip、是否有 override buffer」的完整快照，且**不改变任何合成行为**——这是全表最安全的定制。

---

## 一、场景与需求

### 1.1 现场问题为什么难定位

用户报「某界面卡顿」，研发拿到设备后往往发现复现不了。可用的现场信息通常只有：

- `dumpsys SurfaceFlinger` 的当前快照（问题已过去）
- `logcat` 的业务日志（不含合成信息）
- 用户的描述（"就是卡"）

缺的是**问题发生那一刻的图层快照**：多少层、什么顺序、有没有异常的 override、有没有层被 skip。

### 1.2 为什么选 `writeCompositionState`

它是每帧合成的必经之路：

```
SurfaceFlinger::composite
  └─ Output::prepareFrame
       └─ Output::writeCompositionState    ← 每帧一次
            └─ for each layer:
                 OutputLayer::writeStateToHWC
```

不选其它位置的原因：

| 位置 | 问题 |
|---|---|
| `SurfaceFlinger::composite` | 太早，还没算出层级顺序 |
| `OutputLayer::writeStateToHWC` | 逐层调用，但拿不到全局顺序与总数 |
| `HWComposer::validateDisplay` | 拿到的是 HAL 处理后的结果，看不到原始意图 |
| `Layer::doTransaction` | 只在层属性变化时触发，不反映每帧实际参与合成的层 |

### 1.3 手机视角

- **游戏卡顿**：抓一次采样，看是否有异常的层（如输入法悬浮层、系统弹窗）参与了合成。
- **列表滑动掉帧**：看层数是否随滚动暴涨（某些实现每项一个 SurfaceView）。
- **启动耗时**：看启动过程中层的创建/销毁节奏。

### 1.4 车机 / DVR 视角

- **多屏合成压力**：采样各屏的层数与 z 序，判断哪块屏在抢资源。
- **倒车影像打断**：看倒车层是否在正确时机插入、z 序是否正确。
- **DVR 录制通道**：录制虚拟屏的层组成，排查录制内容缺失。

### 1.5 验收指标

| 指标 | 目标 |
|---|---|
| 能拿到快照 | 每次采样输出层名、z 序、几何、skip 状态 |
| 开销可控 | 开启时帧耗时增加 < 1ms |
| 可限流 | 不刷屏，支持 N 帧一次 |
| 零行为改变 | 合成结果完全一致 |

---

## 二、AOSP 原生实现全景

### 2.1 函数骨架

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp 行 793-830（节选）
void Output::writeCompositionState(const compositionengine::CompositionRefreshArgs& refreshArgs) {
    ATRACE_CALL();
    ALOGV(__FUNCTION__);

    if (!getState().isEnabled) {
        return;
    }

    editState().earliestPresentTime = refreshArgs.earliestPresentTime;
    editState().previousPresentFence = refreshArgs.previousPresentFence;
    editState().expectedPresentTime = refreshArgs.expectedPresentTime;

    compositionengine::OutputLayer* peekThroughLayer = nullptr;
    sp<GraphicBuffer> previousOverride = nullptr;
    bool includeGeometry = refreshArgs.updatingGeometryThisFrame;
    uint32_t z = 0;
    bool overrideZ = false;
    uint64_t outputLayerHash = 0;
    for (auto* layer : getOutputLayersOrderedByZ()) {
        if (layer == peekThroughLayer) {
            // No longer needed, although it should not show up again, so
            // resetting it is not truly needed either.
            peekThroughLayer = nullptr;

            // peekThroughLayer was already drawn ahead of its z order.
            continue;
        }
        bool skipLayer = false;
        const auto& overrideInfo = layer->getState().overrideInfo;
        if (overrideInfo.buffer != nullptr) {
            if (previousOverride && overrideInfo.buffer->getBuffer() == previousOverride) {
                ALOGV("Skipping redundant buffer");
                skipLayer = true;
```

**关键观察**：

1. `ATRACE_CALL()` 只标记函数级耗时，Perfetto 里看不到逐层信息。
2. `ALOGV(__FUNCTION__)` 只打函数名，无参数。
3. `getOutputLayersOrderedByZ()` 返回**已排序**的层列表——这是层级顺序的唯一可靠来源。
4. `z` 变量在循环里递增，反映实际合成顺序（`overrideZ` 时可被打乱）。
5. `skipLayer` 表示该层本帧不参与合成（buffer 未更新等）。

### 2.2 循环里能拿到什么

| 数据 | 来源 | 用途 |
|---|---|---|
| 层名 | `layer->getLayerFE().getDebugName()` | 定位是哪个层 |
| z 序 | 循环变量 `z` | 判断遮挡关系 |
| 是否 skip | `skipLayer` | 排除未更新层 |
| 是否有 override | `overrideInfo.buffer != nullptr` | 判断特殊合成路径 |
| 几何 | `layer->getState().geomLayerBounds` | 位置与大小 |
| 可见性 | `layer->getState().visibleRegion` | 是否真的可见 |

> `geomLayerBounds` 与 `visibleRegion` 的具体字段名需按本基线 `OutputLayerCompositionState` 的定义确认，不同版本略有差异。

### 2.3 输出目标

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp 行 851
        layer->writeStateToHWC(includeGeometry, skipLayer, z++, overrideZ, isPeekingThrough);
```

`z++` 说明 z 是**后置递增**：传给 `writeStateToHWC` 的是当前层的 z，然后自增给下一层。所以日志里若要打 z，必须在调用前记录。

### 2.4 时序

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant OUT as Output
    participant OL as OutputLayer
    participant HWC as HWC
    SF->>OUT: composite 一帧
    OUT->>OUT: writeCompositionState
    OUT->>OUT: getOutputLayersOrderedByZ
    loop 每个层
        OUT->>OUT: 判定 skipLayer 与 override
        alt 采样命中
            OUT->>OUT: 打印层名 z 几何 skip
        end
        OUT->>OL: writeStateToHWC z++
        OL->>HWC: 写状态
    end
```

---

## 三、原生能力边界

### 3.1 能做什么

| 能力 | 说明 |
|---|---|
| `ATRACE_CALL` | 函数级耗时 |
| `ALOGV(__FUNCTION__)` | 函数进入标记 |
| `ALOGV("Skipping redundant buffer")` | skip 原因之一 |
| `dumpsys SurfaceFlinger` | 当前快照（层名、类型、几何） |

### 3.2 做不到什么

1. **没有逐层日志**。开 verbose 也只有函数名，不知道有哪些层。
2. **没有历史**。`dumpsys` 只是当前状态。
3. **没有采样控制**。要么全开（刷屏），要么全关。
4. **没有结构化输出**。无法被脚本解析。

### 3.3 为什么原生不做

逐层日志在正常场景是纯噪声（每帧几十行），且字符串格式化有开销。AOSP 选择用 `dumpsys` 做按需快照，用 Perfetto 做时序分析，两者结合已能满足大部分调试需求。

---

## 四、定制方案设计

### 4.1 方案 A：循环内限流采样日志（推荐）

每 N 帧采样一次，打一条包含所有层的日志。

- **优点**：开销可控；一条日志含完整快照，便于对比。
- **缺点**：多行日志（每层一行），量大时仍刷屏。

### 4.2 方案 B：单行紧凑格式

把各层压缩成一行：`z0:StatusBar|z1:App#0|z2:NavBar`。

- **优点**：一行一条，易于 `grep` 与脚本处理。
- **缺点**：信息量受限（丢几何与 skip 状态）。

### 4.3 方案 C：只在异常时打

如「层数 > 阈值」或「有 override buffer」时才打。

- **优点**：信噪比最高。
- **缺点**：可能错过问题现场。

### 4.4 对比

| 维度 | A 限流采样 | B 单行紧凑 | C 异常触发 |
|---|---|---|---|
| 信息完整度 | 高 | 中 | 高 |
| 日志量 | 中 | 低 | 低 |
| 现场捕获率 | 高 | 高 | 中 |
| 脚本友好 | 中 | 高 | 中 |
| 推荐 | **A + B 组合** | 配合 A | 长期开启 |

---

## 五、完整实现

### 5.1 属性设计

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.sf.demo.layer_sample` | `0` | 采样间隔帧数，0 表示关闭 |
| `persist.sys.sf.demo.layer_sample_detail` | `false` | 是否输出多行详细格式 |

### 5.2 补丁

```diff
--- a/frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp
+++ b/frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp
@@ -1,5 +1,8 @@
 #include "Output.h"
 
+#include <android-base/properties.h>
+#include <atomic>
+#include <string>
@@ -790,6 +793,44 @@
+namespace {
+
+// 采样计数（全局，跨 Output 共享）
+static std::atomic<uint64_t> gFrameCounter{0};
+
+// 当前应否采样
+bool shouldSampleThisFrame() {
+    const int interval =
+            android::base::GetIntProperty("persist.sys.sf.demo.layer_sample", 0);
+    if (interval <= 0) return false;
+    const uint64_t n = gFrameCounter.fetch_add(1, std::memory_order_relaxed) + 1;
+    return (n % static_cast<uint64_t>(interval)) == 0;
+}
+
+bool sampleDetailEnabled() {
+    return android::base::GetBoolProperty("persist.sys.sf.demo.layer_sample_detail", false);
+}
+
+} // namespace
+
 void Output::writeCompositionState(const compositionengine::CompositionRefreshArgs& refreshArgs) {
@@ -815,6 +856,12 @@
+    // ===== 定制：层采样 =====
+    const bool doSample = shouldSampleThisFrame();
+    const bool detail = doSample && sampleDetailEnabled();
+    std::string sampleLine;
+    // ===== 定制结束 =====
     for (auto* layer : getOutputLayersOrderedByZ()) {
@@ -825,6 +872,28 @@
         bool skipLayer = false;
         const auto& overrideInfo = layer->getState().overrideInfo;
+        // ===== 定制：逐层采集 =====
+        if (doSample) {
+            const std::string name = layer->getLayerFE().getDebugName();
+            const bool hasOverride = overrideInfo.buffer != nullptr;
+            if (detail) {
+                ALOGI("[LayerSample] z=%u name=%s skip=%d override=%d",
+                      z, name.c_str(), skipLayer ? 1 : 0, hasOverride ? 1 : 0);
+            } else {
+                if (!sampleLine.empty()) sampleLine += "|";
+                sampleLine += "z" + std::to_string(z) + ":" + name;
+                if (skipLayer) sampleLine += "(skip)";
+                if (hasOverride) sampleLine += "(ovr)";
+            }
+        }
+        // ===== 定制结束 =====
         if (overrideInfo.buffer != nullptr) {
@@ -845,6 +914,12 @@
     }
+    // ===== 定制：输出单行汇总 =====
+    if (doSample && !detail && !sampleLine.empty()) {
+        ALOGI("[LayerSample] frame=%" PRIu64 " count=%s",
+              gFrameCounter.load(std::memory_order_relaxed), sampleLine.c_str());
+    }
+    // ===== 定制结束 =====
     editState().outputLayerHash = outputLayerHash;
 }
```

### 5.3 逐段讲解

**为什么采样计数是全局静态**：多个 `Output`（多屏）共享同一个帧计数，保证「每 N 帧采样一次」是全局节奏，而不是每屏各采一次。否则三块屏会同时打三条。

**为什么 `doSample` 在循环外只算一次**：`shouldSampleThisFrame()` 每次都自增计数，若放在循环里，一个 10 层的帧会把计数推 10 格，采样间隔就乱了。

**为什么 `detail` 模式仍要逐层打**：几何、skip、override 这些信息放一行会太长，且日志系统对单行长度有限制（约 4KB）。详细模式接受多行。

**为什么紧凑模式在循环内拼接、循环外输出**：一次 `ALOGI` 调用比 N 次开销小得多，且整条日志在 logcat 里连续，不会被其它线程的日志插断。

**为什么 `z` 用当前值而不是 `z++` 后的值**：`writeStateToHWC` 传的是 `z++`（先取值再自增），所以日志里的 `z` 与传给 HWC 的一致。如果在 `writeStateToHWC` 之后再打日志，`z` 已经自增了，会差 1。

### 5.4 采样策略建议

| 场景 | interval | detail |
|---|---|---|
| 现场抓卡顿 | 60（每 1 秒一条 @60Hz） | false |
| 分析层组成 | 300（每 5 秒） | true |
| 启动过程 | 1（每帧） | false |
| 长期埋点 | 600（每 10 秒） | false |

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

### 6.3 开启采样

```bash
# 每 60 帧采一次，紧凑格式
adb shell setprop persist.sys.sf.demo.layer_sample 60
adb shell setprop persist.sys.sf.demo.layer_sample_detail false
```

---

## 七、验证方法

### 7.1 基础验证

```bash
adb logcat -s SurfaceFlinger | grep "\[LayerSample\]"
```

**预期输出（紧凑模式）**：

```
[LayerSample] frame=121 count=z0:Wallpaper|z1:StatusBar#0|z2:com.example.app/com.example.app.MainActivity#0
```

**预期输出（detail 模式）**：

```
[LayerSample] z=0 name=Wallpaper skip=0 override=0
[LayerSample] z=1 name=StatusBar#0 skip=0 override=0
[LayerSample] z=2 name=com.example.app/com.example.app.MainActivity#0 skip=0 override=0
```

### 7.2 验证层数变化

```bash
# 采 100 条，统计层数分布
adb logcat -d -s SurfaceFlinger | grep "\[LayerSample\]" | \
  sed 's/.*count=//' | awk -F'|' '{print NF}' | sort -n | uniq -c
```

**预期**：能看出层数的常见值与峰值。若峰值远超平均值，说明某些场景有层数暴涨。

### 7.3 验证开销

```bash
# 关闭采样，测 10 秒帧率
adb shell setprop persist.sys.sf.demo.layer_sample 0
adb shell dumpsys SurfaceFlinger --latency SurfaceView > /tmp/off.txt

# 开启每帧采样
adb shell setprop persist.sys.sf.demo.layer_sample 1
adb shell dumpsys SurfaceFlinger --latency SurfaceView > /tmp/on.txt
```

对比两份的帧间隔均值。**预期差异 < 0.5ms**（每帧采样时）。

### 7.4 数据口径

| 指标 | 口径 |
|---|---|
| 层数 | 一条日志里的层条目数 |
| 层数峰值 | 采样窗口内的最大值 |
| skip 比例 | 含 `(skip)` 的层数 / 总层数 |
| override 层数 | 含 `(ovr)` 的层数 |

---

## 八、排错表

| 现象 | 原因 | 定位 | 解决 |
|---|---|---|---|
| 没有日志 | interval 为 0 或属性未生效 | `getprop` | 设为 > 0 |
| 日志过多 | interval 太小 | 看 frame 增量 | 增大 interval |
| 日志被截断 | 单行过长 | 看末尾是否有 `...` | 改 detail 模式 |
| 层名不全 | `getDebugName` 返回空 | 属正常（部分层无名） | 用 z 序辅助定位 |
| 开销明显 | 每帧采样 + detail | 对比帧间隔 | 增大 interval 或关 detail |
| 多屏日志混在一起 | 未区分 Output | 日志里无 display 字段 | 加 `getState().displayId` 到日志 |
| 采样间隔不准 | 多个 Output 共享计数 | 属设计行为 | 若需精确，改成按 Output 计数 |

---

## 九、风险与回退

### 9.1 风险

| 风险 | 等级 | 说明 |
|---|---|---|
| 日志量 | 低 | 有 interval 控制 |
| 性能 | 低 | 字符串拼接有开销，但采样频率低 |
| 行为改变 | 无 | 纯观测 |
| 隐私 | 中 | 层名含应用包名，日志外传需脱敏 |

### 9.2 回退

```bash
adb shell setprop persist.sys.sf.demo.layer_sample 0
```

立即停止，代码保留无副作用。

### 9.3 上线检查

- [ ] 默认 interval 为 0
- [ ] 生产版本日志是否外传（含包名，需脱敏）
- [ ] 采样开启时的性能影响已测

---

## 十、延伸问答

### Q1：为什么不用 `dumpsys SurfaceFlinger` 代替？

`dumpsys` 是**按需快照**，只能看到执行那一刻的状态。卡顿往往在几秒前发生，等你去 dump 时已经恢复。采样日志是**持续录制**，能回溯到问题时刻。两者互补：日志定位「什么时候」，dumpsys 看「那一刻的细节」。

### Q2：`getOutputLayersOrderedByZ()` 的排序依据是什么？

按 z 序（`LayerFE` 的 z 值）升序，同 z 时按创建顺序。这个顺序就是最终合成顺序（先画的在下面）。注意 `overrideZ` 为真时，实际传给 HWC 的 z 可能被覆盖，日志里应同时记录 `overrideZ`。

### Q3：`skipLayer` 为真的层还占 plane 吗？

不占。`skipLayer` 的层不会调用 `setCompositionType` 与 buffer 设置，HWC 不会为它分配 plane。它出现在列表里只是因为遍历时还在，实际不参与合成。所以统计 plane 占用时应该排除 skip 层。

### Q4：为什么 `ATRACE_CALL` 看不到逐层信息？

`ATRACE_CALL` 只标记函数进入/退出，产生一个时间区间。要看逐层，需要在循环内加 `ATRACE_BEGIN/END` 或 `ATRACE_INT`。但逐层 trace 会产生大量切片，Perfetto 里很难看，通常只在精确定位某一层时临时加。

### Q5：层名里的 `#0`、`#1` 是什么？

同一个 `LayerFE` 可能有多个 buffer（多缓冲），后缀是实例序号。滚动列表时常见 `#0`、`#1` 交替，代表双缓冲在切换。看到大量不同序号说明有频繁的 buffer 轮换。

### Q6：能否把采样数据写入文件而不是 logcat？

可以，但要注意：SF 是 native 进程，写文件需要处理路径权限（`/data/misc/surfaceflinger/`）。更简单的做法是让 logcat 落盘（`logcat -f /data/local/tmp/sf.log`），由外部脚本采集。直接写文件会引入 IO 阻塞风险，不推荐在合成路径上做。

---

## 附：本文引用行号汇总

| 文件 | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/CompositionEngine/src/Output.cpp` | 793-830 | `writeCompositionState` 主体 |
| 同上 | 794-795 | `ATRACE_CALL` 与 `ALOGV` |
| 同上 | 798-800 | 未启用时提前返回 |
| 同上 | 811-815 | includeGeometry 与 z 初始化 |
| 同上 | 815 | `getOutputLayersOrderedByZ` 循环 |
| 同上 | 851 | 逐层 `writeStateToHWC` 与 `z++` |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
