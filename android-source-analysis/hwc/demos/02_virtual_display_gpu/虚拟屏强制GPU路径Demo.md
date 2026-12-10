# 虚拟屏强制 GPU 路径 Demo

> 导航：[总目录](../../../README.md) · [HWC](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`hwc/08_customization` 案例二「虚拟屏强制 GPU 路径」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。
> **一句话结论**：**本基线已经自带两级开关**——init 期属性 `debug.sf.enable_hwc_vds`（默认 `1`）与运行时 transaction `1021`，都落到 `SurfaceFlinger::enableHalVirtualDisplays`（`SurfaceFlinger.cpp:648-657`）。真正缺的是**按应用/用途的细粒度控制**与**持久化**，本文的定制都建立在这两个原生开关之上。

---

## 一、场景与需求

### 1.1 虚拟屏的两条路

任何虚拟屏（录屏、投屏、车机后排娱乐、CarPlay）在 SF 里都要先分配一个 `VirtualDisplayId`，再决定由谁合成：

| 路径 | id 来源 | 合成方 | 典型特征 |
|---|---|---|---|
| HAL VDS | `mVirtualDisplayIdGenerators.hal` | HWC / DPU | 省电、低延迟；受 HAL 虚拟屏数量限制 |
| GPU VDS | `mVirtualDisplayIdGenerators.gpu` | GPU（RenderEngine） | 通用、兼容性好；功耗高、占用 GPU |

`SurfaceFlinger::acquireVirtualDisplay`（`SurfaceFlinger.cpp:659-677`）的分配顺序是**先试 HAL，失败再退 GPU**：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 659-677
VirtualDisplayId SurfaceFlinger::acquireVirtualDisplay(ui::Size resolution,
                                                       ui::PixelFormat format) {
    if (auto& generator = mVirtualDisplayIdGenerators.hal) {
        if (const auto id = generator->generateId()) {
            if (getHwComposer().allocateVirtualDisplay(*id, resolution, &format)) {
                return *id;
            }

            generator->releaseId(*id);
        } else {
            ALOGW("[SurfaceFlinger] %s: Exhausted HAL virtual displays", __func__);
        }

        ALOGW("[SurfaceFlinger] %s: Falling back to GPU virtual display", __func__);
    }

    const auto id = mVirtualDisplayIdGenerators.gpu.generateId();
    LOG_ALWAYS_FATAL_IF(!id, "Failed to generate ID for GPU virtual display");
    return *id;
}
```

注意三个关键行为：

1. **`if (auto& generator = ...hal)`**：HAL 生成器不存在（未被 `emplace`）时，整段跳过，直接走 GPU。
2. **`allocateVirtualDisplay` 失败也会 releaseId 并回退**：HAL 说"分配不了"时不会卡死，自动降级。
3. **`LOG_ALWAYS_FATAL_IF(!id, ...)`**：GPU id 分配失败会直接 fatal——说明 AOSP 认为 GPU 路径必须可用。

### 1.2 为什么需要强制 GPU 路径

**调试视角**：

- 录屏画面异常（花屏、绿边、黑块）时，先切 GPU 路径。若 GPU 路径正常，问题在 HAL 虚拟屏实现；若同样异常，问题在 SF 的层内容或编码端。
- 投屏延迟偏高时，对比两条路径的 `present` 耗时，判断是否为 HAL 虚拟屏的同步问题。

**产品视角**：

- 某些机型 HAL 虚拟屏有 bug（如分辨率非对齐时崩溃），产品上直接禁用 HAL VDS 规避。
- 车机后排娱乐屏走虚拟屏输出，若与主屏 HWC 抢 plane 导致主屏掉帧，可让娱乐屏走 GPU，保证主屏流畅。
- DRM 内容投屏时，GPU 路径的 secure 处理与 HAL 路径不同，需要按内容类型选择。

### 1.3 痛点

原生开关是**全局**的：一旦关掉 HAL VDS，所有虚拟屏都走 GPU。但真实需求常是「主屏录屏走 HAL（省电），后排娱乐走 GPU（不抢 plane）」——需要一个按用途区分的开关。

### 1.4 可量化验收指标

| 指标 | 目标 | 测量方式 |
|---|---|---|
| 路径可切换 | 目标虚拟屏 id 前缀从 HAL 变 GPU | `dumpsys SurfaceFlinger` 的 VirtualDisplayId |
| 粒度可控 | 指定 displayName 走 GPU，其余走 HAL | 同时创建两路虚拟屏观察 |
| 切换不影响已有屏 | 已有虚拟屏不重建、不黑屏 | 录制中切换，检查输出流连续性 |
| 功耗可回归 | 全 GPU 路径功耗增量可测 | `dumpsys batterystats` 5 分钟均值 |

---

## 二、AOSP 原生实现全景

### 2.1 init 期：唯一的 emplace 点

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 916-924
#ifdef MTK_SF_HWC_VDS_SUPPORT
    if (mDefaultUseHWCToComposeVirtualDisplay || mOvlOnlyForWifiDisplay) {
        enableHalVirtualDisplays(true);
    }
#else
    if (base::GetBoolProperty("debug.sf.enable_hwc_vds"s, false)) {
        enableHalVirtualDisplays(true);
    }
#endif
```

MTK 分支与 AOSP 分支行为不同：

| 分支 | 判据 | 默认行为 |
|---|---|---|
| AOSP | `debug.sf.enable_hwc_vds`，默认 `false` | **默认走 GPU** |
| MTK（本基线） | `mDefaultUseHWCToComposeVirtualDisplay \|\| mOvlOnlyForWifiDisplay` | **默认走 HAL** |

MTK 的两个变量来自 `SurfaceFlinger.cpp:519-523`：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 519-524
#ifdef MTK_SF_HWC_VDS_SUPPORT
    property_get("debug.sf.enable_hwc_vds", value, "1");
    mDefaultUseHWCToComposeVirtualDisplay = atoi(value) ? true : false;
    property_get("vendor.debug.sf.ovl_only_for_wifi_display", value, "1");
    mOvlOnlyForWifiDisplay = atoi(value) ? true : false;
    mForceWhichHWToComposeVirtualDisplay = false;
#endif
```

**关键差异**：MTK 把 `debug.sf.enable_hwc_vds` 的默认值从 `false` 改成了 `"1"`。所以在本基线：

```bash
# 强制虚拟屏走 GPU（需要在 SF 启动前设置，因为只读一次）
setprop debug.sf.enable_hwc_vds 0
setprop vendor.debug.sf.ovl_only_for_wifi_display 0
```

> 两个都要设：`mOvlOnlyForWifiDisplay` 为真时，即使 `mDefaultUseHWCToComposeVirtualDisplay` 为假，`行 917` 的 `||` 仍会进 HAL 分支。

### 2.2 生成器本体

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 648-657
void SurfaceFlinger::enableHalVirtualDisplays(bool enable) {
    auto& generator = mVirtualDisplayIdGenerators.hal;
    if (!generator && enable) {
        ALOGI("Enabling HAL virtual displays");
        generator.emplace(getHwComposer().getMaxVirtualDisplayCount());
    } else if (generator && !enable) {
        ALOGW_IF(generator->inUse(), "Disabling HAL virtual displays while in use");
        generator.reset();
    }
}
```

- `行 652`：`emplace` 时用 `getMaxVirtualDisplayCount()` 作容量上限，这个值来自 HAL 的 `getMaxVirtualDisplayCount()`。
- `行 654`：**原生给出的红线**——使用中关闭会打 warning。`reset()` 之后，之前已分配的 HAL virtual display id 全部失效，正在录制的流会断。

### 2.3 运行时通道：transaction 1021

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 6978-6989
            case 1021: { // Disable HWC virtual displays
#ifdef MTK_SF_HWC_VDS_SUPPORT
                n = data.readInt32();
                const bool enable = (n != 0);
                mForceWhichHWToComposeVirtualDisplay = (n != 1021);
#else
                const bool enable = data.readInt32() != 0;
#endif

                static_cast<void>(
                        mScheduler->schedule([this, enable] { enableHalVirtualDisplays(enable); }));
                return NO_ERROR;
            }
```

这是 SF 的 `onTransact` 命令分支，**可以在运行时切换**，且通过 `mScheduler->schedule` 投递到 SF 主线程执行（避免跨线程改状态）。

调用方式（Java 侧通过 `SurfaceControl` 的隐藏接口）：

```java
// 需要 android.permission.ACCESS_SURFACE_FLINGER（signature|privileged）
IBinder sf = ServiceManager.getService("SurfaceFlinger");
Parcel data = Parcel.obtain();
data.writeInterfaceToken("android.ui.ISurfaceComposer");
data.writeInt(0);            // enable = false，走 GPU
sf.transact(1021, data, null, 0);
```

**注意**：`mForceWhichHWToComposeVirtualDisplay = (n != 1021)` 这行在 MTK 分支里恒为 `true`（因为 `n` 已经被赋值为读到的值，除非恰好等于 1021）。这是 MTK 代码的一个小瑕疵，实际效果是「一旦走过 1021，就永久认为需要按 HAL 存在性判断」。它会影响 `行 3521` 的判定：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 3519-3528
#ifdef MTK_SF_HWC_VDS_SUPPORT
        bool isWFD = specificKindDisplay(state.displayName);
        if (mForceWhichHWToComposeVirtualDisplay ||
            // if mForceWhichHWToComposeVirtualDisplay is true, we depends on whether hal exists
            (mDefaultUseHWCToComposeVirtualDisplay || isWFD)) {
            // get VDS from hal first. if hal is disable, id from VDIdGenerators.gpu
#ifdef MTK_VDS_HDCP
            setNextDisplayUsage(isWFD, state.isSecure);
#endif
            builder.setId(acquireVirtualDisplay(resolution, pixelFormat));
```

这里 `isWFD`（无线投屏）会被**特殊对待**：即使全局关了 HAL VDS，WFD 仍会尝试 `acquireVirtualDisplay`（内部先试 HAL，失败退 GPU）。

### 2.4 完整决策链

```mermaid
graph TD
    A["创建虚拟屏请求"] --> B{"MTK 分支"}
    B -->|是| C{"mForceWhichHW或默认HAL或isWFD"}
    B -->|否| D{"debug.sf.enable_hwc_vds"}
    C -->|是| E["acquireVirtualDisplay"]
    C -->|否| F["GPU 生成器分配 id"]
    D -->|是| E
    D -->|否| F
    E --> G{"HAL 生成器存在且有空位"}
    G -->|是| H["allocateVirtualDisplay"]
    G -->|否| I["告警并回退 GPU"]
    H -->|成功| J["HAL VDS"]
    H -->|失败| I
    I --> F
    F --> K["GPU VDS"]
```

---

## 三、原生能力边界

### 3.1 已经有的能力

| 能力 | 入口 | 生效时机 |
|---|---|---|
| 全局禁用 HAL VDS | `debug.sf.enable_hwc_vds=0` + `vendor.debug.sf.ovl_only_for_wifi_display=0` | SF 启动时 |
| 运行时禁用 | transaction `1021` | 立即（下一帧调度） |
| HAL 自动回退 | `acquireVirtualDisplay` 内 | 每次分配 |
| WFD 特殊处理 | `isWFD` 判定 | 每次创建 |

### 3.2 缺什么

1. **没有按 displayName / 包名的粒度**。全局关就是全关。`isWFD` 是 MTK 硬编码的特定类型判断，不是通用白名单。
2. **没有持久化**。transaction 1021 改的是内存状态，SF 重启后回到属性默认值。
3. **没有观测**。走哪条路径只能靠 `dumpsys` 看 id 前缀，没有计数器或日志埋点。
4. **属性改动必须重启 SF**。`property_get` 只在 `SurfaceFlinger::init` 里读一次。

### 3.3 为什么不做细粒度

`acquireVirtualDisplay` 的签名只有 `(resolution, format)`，拿不到调用者身份。要知道"这个虚拟屏是给谁用的"，必须从上层传下来——但 AOSP 的 `IDisplayManager` 创建虚拟显示时并不带用途标识。MTK 用 `displayName` 判断（`specificKindDisplay`），这已经是厂商补丁的做法。

---

## 四、定制方案设计与选型

### 4.1 方案 A：只用属性（零代码）

```bash
setprop debug.sf.enable_hwc_vds 0
setprop vendor.debug.sf.ovl_only_for_wifi_display 0
stop surfaceflinger && start surfaceflinger
```

- **优点**：不改代码，最安全。
- **缺点**：全局生效，无法区分用途；必须重启 SF。

### 4.2 方案 B：运行时 transaction 1021

- **优点**：不用重启 SF。
- **缺点**：仍是全局；且如前所述 `mForceWhichHWToComposeVirtualDisplay` 的赋值逻辑有瑕疵，可能引入副作用。

### 4.3 方案 C：按 displayName 白名单（推荐）

在 `acquireVirtualDisplay` 的调用点（`行 3525` 附近）判断 `state.displayName`，命中白名单则跳过 HAL 分配，直接走 GPU。

```cpp
// 伪代码
bool forceGpu = isInGpuWhitelist(state.displayName);
if (!forceGpu && (mForceWhichHWToComposeVirtualDisplay || ...)) {
    builder.setId(acquireVirtualDisplay(resolution, pixelFormat));
} else {
    builder.setId(mVirtualDisplayIdGenerators.gpu.generateId());
}
```

- **优点**：粒度精确；不影响其他虚拟屏；持久化用属性即可。
- **缺点**：需要改 `SurfaceFlinger.cpp`，且要处理 GPU 生成器为空的情况。

### 4.4 方案 D：在 `acquireVirtualDisplay` 内部加参数

给 `acquireVirtualDisplay` 加一个 `forceGpu` 参数，由调用方决定。

- **优点**：语义清晰，落在分配点。
- **缺点**：改动函数签名，影响所有调用点（本基线只有一处调用）。

### 4.5 对比

| 维度 | A 属性 | B transaction | C 名字白名单 | D 加参数 |
|---|---|---|---|---|
| 改代码 | 否 | 否 | 是 | 是 |
| 粒度 | 全局 | 全局 | displayName | displayName |
| 需重启 SF | 是 | 否 | 否 | 否 |
| 持久化 | 自动（属性） | 手动 | 属性驱动 | 属性驱动 |
| 风险 | 低 | 中 | 低 | 低 |
| 推荐场景 | 整机禁用 | 临时调试 | **产品化** | 重构友好 |

**推荐组合**：A 打底（默认值正确）+ C 做产品粒度。

---

## 五、完整实现

### 5.1 属性设计

| 属性 | 默认 | 含义 |
|---|---|---|
| `debug.sf.enable_hwc_vds` | `1`（保持原生） | 全局总闸，HAL VDS 可用性 |
| `vendor.debug.sf.vds_gpu_whitelist` | `""` | 强制走 GPU 的 displayName 白名单，逗号分隔 |

### 5.2 补丁

```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
@@ -500,6 +500,30 @@
+namespace {
+// 读 vendor.debug.sf.vds_gpu_whitelist，逗号分隔的 displayName 白名单
+bool isInGpuVdsWhitelist(const std::string& displayName) {
+    if (displayName.empty()) return false;
+    std::string raw = android::base::GetProperty("vendor.debug.sf.vds_gpu_whitelist", "");
+    if (raw.empty()) return false;
+    size_t start = 0;
+    while (start <= raw.size()) {
+        size_t comma = raw.find(',', start);
+        std::string item = raw.substr(
+                start, comma == std::string::npos ? std::string::npos : comma - start);
+        if (!item.empty() && displayName.rfind(item, 0) == 0) {
+            return true;
+        }
+        if (comma == std::string::npos) break;
+        start = comma + 1;
+    }
+    return false;
+}
+} // namespace
+
@@ -3519,6 +3543,12 @@
 #ifdef MTK_SF_HWC_VDS_SUPPORT
         bool isWFD = specificKindDisplay(state.displayName);
+        // ===== 定制：白名单内的虚拟屏强制走 GPU =====
+        if (isInGpuVdsWhitelist(state.displayName)) {
+            ALOGI("[VDS] %s forced to GPU path by whitelist", state.displayName.c_str());
+            builder.setId(mVirtualDisplayIdGenerators.gpu.generateId());
+            break;
+        }
+        // ===== 定制结束 =====
         if (mForceWhichHWToComposeVirtualDisplay ||
```

> `break` 的位置需按实际 `switch`/`if` 结构确认。若该段不在 `switch` 内，改用 `goto` 或抽成函数返回。**落盘前必须核对实际控制流**。

### 5.3 逐段讲解

**为什么用 `displayName` 而不是包名**：`acquireVirtualDisplay` 只拿得到 `state.displayName`（由 `DisplayDeviceState` 带下来），拿不到创建者的 uid/包名。要按包名控制，必须在 `IDisplayManager` 创建虚拟显示时把 uid 写进 displayName 或新字段——改动跨进程接口，成本高。`displayName` 约定（如"ScreenRecord"、"RearSeat"）已经足够产品使用。

**为什么用前缀匹配**：同一个用途可能创建多个实例（`ScreenRecord#0`、`ScreenRecord#1`），前缀匹配一次覆盖。

**为什么加 ALOGI**：虚拟屏走哪条路径是产品行为的关键决策，必须可观测。日志里带 displayName，便于 `logcat | grep VDS` 排查。

**为什么保留原生 `isWFD` 逻辑**：白名单只是"额外强制 GPU"，不改变原生 HAL 可用时的行为。两者是叠加关系，不是替代。

### 5.4 与原生状态的交互

| 场景 | 行为 |
|---|---|
| 白名单命中 + HAL 可用 | 走 GPU（白名单优先） |
| 白名单命中 + HAL 禁用 | 走 GPU（一致） |
| 白名单未命中 + HAL 可用 | 走 HAL（原生） |
| 白名单未命中 + HAL 禁用 | 走 GPU（原生回退） |

---

## 六、集成与编译

### 6.1 编译

```bash
cd /path/to/aosp
source build/envsetup.sh && lunch <产品>
mmm frameworks/native/services/surfaceflinger -j$(nproc)
```

产物：`system/bin/surfaceflinger`

### 6.2 部署

```bash
adb root && adb remount
adb push out/target/product/<产品>/system/bin/surfaceflinger /system/bin/
adb shell chmod 755 /system/bin/surfaceflinger
adb shell stop surfaceflinger && adb shell start surfaceflinger
```

### 6.3 属性权限

`vendor.debug.*` 属于 vendor 属性空间，`adb shell` 可写（在 userdebug 上）。量产需在 `vendor/etc/selinux/vendor_property_contexts` 中声明：

```
vendor.debug.sf.vds_gpu_whitelist u:object_r:vendor_debug_prop:s0 exact string
```

---

## 七、验证方法

### 7.1 确认当前走的路径

```bash
adb shell dumpsys SurfaceFlinger | grep -i "virtual\|VDS" | head -20
```

`VirtualDisplayId` 的数值范围能区分路径：HAL id 与 GPU id 由不同生成器分配，通常从不同起点递增。更直接的是看创建时的日志：

```bash
adb logcat -s SurfaceFlinger | grep -E "Enabling HAL virtual displays|Falling back to GPU"
```

### 7.2 验证全局开关

```bash
# 关闭 HAL VDS 后重启 SF
adb shell setprop debug.sf.enable_hwc_vds 0
adb shell setprop vendor.debug.sf.ovl_only_for_wifi_display 0
adb shell stop surfaceflinger && adb shell start surfaceflinger

# 触发一次录屏
adb shell screenrecord --time-limit 3 /sdcard/t.mp4
adb logcat -d | grep "Falling back to GPU"
```

**预期**：日志出现 `Falling back to GPU virtual display`，说明 HAL 生成器不存在，直接走 GPU。

### 7.3 验证白名单

```bash
adb shell setprop vendor.debug.sf.vds_gpu_whitelist "ScreenRecord"
adb shell screenrecord --time-limit 3 /sdcard/t.mp4
adb logcat -d | grep "\[VDS\]"
```

**预期**：出现 `ScreenRecord forced to GPU path by whitelist`；同时创建第二路虚拟屏（非白名单），日志显示它走了 HAL 或原生回退。

### 7.4 数据口径

| 指标 | 口径 |
|---|---|
| 路径命中率 | 白名单命中的虚拟屏数 / 白名单请求数 |
| 分配失败率 | `Exhausted HAL virtual displays` 出现次数 / 创建次数 |
| 切换影响 | 切换前后已有虚拟屏的帧计数是否连续（`dumpsys SurfaceFlinger --latency`） |

---

## 八、排错表

| 现象 | 原因 | 定位 | 解决 |
|---|---|---|---|
| 设了属性仍走 HAL | 只设了一个属性 | `getprop` 两个都查 | 两个都设为 0 |
| 设了属性不生效 | SF 未重启 | `pidof surfaceflinger` 对比启动时间 | 重启 SF |
| 白名单不生效 | displayName 不匹配 | `logcat` 看实际 displayName | 用实际名字或更短前缀 |
| 白名单生效但黑屏 | GPU 生成器分配失败 | `LOG_ALWAYS_FATAL` 日志 | 检查 GPU VDS 数量上限 |
| 录制中断 | 切换时 `generator.reset()` 导致 id 失效 | `logcat` 看 inUse 告警 | 不要在录制中切换全局开关 |
| HAL 虚拟屏数量不够 | `getMaxVirtualDisplayCount` 返回小 | `dumpsys SurfaceFlinger` 看 HAL 能力 | 走 GPU 或减少并发虚拟屏 |
| 功耗异常升高 | 全部走 GPU | `dumpsys batterystats` | 收窄白名单 |
| 主屏掉帧 | GPU 合成抢占带宽 | Perfetto 看 GPU 利用率 | 错峰或提升 GPU 频率 |

---

## 九、风险与回退

### 9.1 风险

| 风险 | 等级 | 说明 |
|---|---|---|
| 功耗上升 | 高 | GPU 合成虚拟屏比 HAL 多 100-300mW（取决于分辨率） |
| 录制丢帧 | 中 | GPU 路径在高分辨率下可能跟不上 |
| id 失效 | 高 | 运行时 reset 生成器会让已有虚拟屏失效 |
| MTK 变量瑕疵 | 中 | `mForceWhichHWToComposeVirtualDisplay` 赋值逻辑不严谨 |
| 白名单泄漏 | 中 | 误配导致产品全部走 GPU |

### 9.2 回退

1. **属性回退**：`setprop vendor.debug.sf.vds_gpu_whitelist ""`，立即恢复（白名单每次创建时读取）。
2. **全局回退**：`setprop debug.sf.enable_hwc_vds 1` + 重启 SF。
3. **代码回退**：白名单判断是独立 `if` 块，删除即还原；不影响其他逻辑。

### 9.3 上线检查

- [ ] 白名单默认值为空
- [ ] `debug.sf.enable_hwc_vds` 保持原生默认 `1`
- [ ] 录制中切换的行为已确认（不应崩溃）
- [ ] 日志埋点在生产版本是否保留（建议保留，量小且关键）
- [ ] 多路虚拟屏并发时 CPU/GPU 负载已测

---

## 十、延伸问答

### Q1：为什么 AOSP 默认走 GPU，MTK 却默认走 HAL？

AOSP 的 `debug.sf.enable_hwc_vds` 默认 `false`，因为它假设 HAL 虚拟屏支持不普遍，走 GPU 更保险。MTK 在自己的 DPU 上实现了虚拟屏通道，默认开启能省电。这个差异是**产品取向不同**，不是 bug。移植代码时若从 AOSP 抄，默认值必须按实际硬件能力改。

### Q2：`vendor.debug.sf.ovl_only_for_wifi_display` 是什么？

从名字和代码看，它的语义是「只用 overlay 给 WiFi Display」。在 `行 917` 的 `||` 里，它和 `mDefaultUseHWCToComposeVirtualDisplay` 是"或"关系——两者任一为真就进 HAL 分支。这个变量的实际用途是给 WiFi 投屏单独的 overlay 通道。**关 HAL VDS 时必须同时关它**，否则 `行 917` 仍成立。

### Q3：为什么 `acquireVirtualDisplay` 里 HAL 分配失败要 `releaseId`？

`generateId()` 只是从池子里取一个号，`allocateVirtualDisplay` 才是真正向 HAL 申请资源。若申请失败而 id 不释放，池子里的号会被永久占用，多次失败后 `Exhausted`，导致后续虚拟屏全部只能走 GPU。`releaseId` 是资源归还。

### Q4：`mForceWhichHWToComposeVirtualDisplay = (n != 1021)` 是不是写错了？

看起来像笔误。`n` 在上一步被赋值为 `data.readInt32()`（即调用方传的 0/1），然后判断 `n != 1021` —— 而 `n` 是 int32 参数值，不是命令码 1021。所以这行几乎恒为 `true`。影响是：一旦走过 1021 分支，`行 3521` 的条件恒成立，虚拟屏总是尝试 `acquireVirtualDisplay`。功能上不致命（内部有回退），但语义混乱。定制时不要依赖这个变量。

### Q5：能不能用 `SurfaceControl.Transaction` 的公开 API 切路径？

没有公开 API。`1021` 是 SF 的私有 transaction 码，Java 层需要通过 `IBinder.transact` 直调，且需要 `ACCESS_SURFACE_FLINGER` 权限（signature|privileged）。第三方应用无法使用，只有系统应用可以。

### Q6：GPU 路径的虚拟屏，buffer 是怎么交给编码器的？

走 `DisplaySurface` 的 GPU 分支：SF 用 `RenderEngine` 把各层画进一个 `GraphicBuffer`，该 buffer 通过 `BufferQueue` 交给消费者（`VirtualDisplaySurface` 的 sink）。编码器（如 MediaCodec）作为消费者拿到 buffer 后编码。HAL 路径则是 HWC 直接输出到 HAL 分配的 buffer，SF 不参与绘制。

---

## 附：本文引用行号汇总

| 文件 | 行号 | 内容 |
|---|---|---|
| `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 519-524 | MTK 属性读取与变量初始化 |
| 同上 | 648-657 | `enableHalVirtualDisplays` |
| 同上 | 659-677 | `acquireVirtualDisplay` 与 GPU 回退 |
| 同上 | 916-924 | init 期 HAL VDS 开关 |
| 同上 | 3519-3528 | MTK 虚拟屏创建分支与 `isWFD` |
| 同上 | 6978-6989 | transaction 1021 运行时切换 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../../11_debugging/HWC调试手册.md)。
