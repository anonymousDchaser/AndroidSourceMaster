# HWC 故障树与排障手册（功能 09）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 深度案例库：本文是「症状速查表」；10 个从发现、取证到修复的完整模拟故障复盘见 [perf_debug 深度案例库](../../perf_debug/06_deep_cases/README.md)。

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp`、`HWC2.cpp`、`ComposerHal.cpp`、`SurfaceFlinger.cpp`、`CompositionEngine/src/OutputLayer.cpp`、`hardware/interfaces/graphics/composer/`。
> 一句话摘要：HWC 故障几乎都能归到四段——**服务发现（AIDL/HIDL）→ validate（能力/组合）→ present（fence/驱动）→ 上屏（格式/secure/client target）**。排障不是猜「HAL 坏了」，而是按这四段固定证据、逐段排除。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

这是一份**按症状组织的 HWC 排障手册**。它假设你已经读过 01-08 专题，知道 HWC 是 SurfaceFlinger 与显示驱动之间的合成抽象层；这里只回答现场问题：

- HWC 服务没起来 / 版本不匹配，怎么确认？
- validate 返回 `BAD_*` 或 `HAS_CHANGES`，分别意味着什么？
- present 超时、release fence 不 signal，先查哪一层？
- 为什么突然全走 GPU 合成、掉帧、发热？
- 黑屏/绿屏/花屏/虚拟屏黑，怎么区分是 HWC、gralloc 还是 secure buffer？
- 热插拔、VSync、DOZE 异常，日志里搜什么？

每个症状都给「**层 → 命令 → 日志关键字 → 根因 → 处理**」。

### 1.2 为什么（Why）——为什么必须按四段排

1. **HWC 是跨进程契约**：SF 通过 `Hwc2::Composer` 调 vendor composer 服务；服务没起、版本不匹配，表现和「黑屏」一模一样。
2. **validate 与 present 是两件事**：validate 只协商「谁合成、buffer 够不够」，present 才真正提交；把 validate 失败当 present 失败会查错方向。
3. **fence 是异步的**：present 返回成功不代表上屏；release fence 不 signal 时，buffer 会一直占着，几帧后才表现为掉帧/卡死。
4. **回退是正常行为**：HWC 拒绝某些 layer 会回退 GPU（Client），这不一定算故障；但如果**全量回退**，就是性能/功耗问题。
5. **日志分散在 SF、HWC2、vendor composer 三层**：只看 `logcat` 默认 tag 会漏掉关键错误。

### 1.3 怎么做（How）

固定四步：

1. **固定证据**：时间点、机型/版本、复现步骤、`dumpsys SurfaceFlinger`、`lshal`、完整 logcat（SF + HWC + vendor composer）。
2. **判断段**：服务是否存在 → display 是否 connected → validate 是否成功 → present 是否成功 → 画面是否正确。
3. **最小复现**：用系统 UI/纯色层复现，排除 App 图层问题；用 `dumpsys SurfaceFlinger --latency` 量化。
4. **修复验证**：改一段、验一段；保留属性开关与回退路径（见 08 定制专题）。

### 1.4 四段排障总图

```mermaid
graph TD
    S["现象：黑屏 花屏 掉帧 卡死"]
    A["1 服务发现 AIDL 或 HIDL"]
    B["2 Display 是否 connected"]
    C["3 validate 是否成功"]
    D["4 present 与 fence 是否成功"]
    E["5 画面格式 secure client target"]
    S --> A --> B --> C --> D --> E
```

**评述**：顺序不能反。服务没起时查 validate 没有意义；display 没 connected 时查 present 也没有意义。每段都有独立的证据命令，见 1.5。

### 1.5 通用证据命令

```bash
# SF 与 HWC 总览（display、layer、composition、fence）
adb shell dumpsys SurfaceFlinger

# display 列表与 id 映射
adb shell dumpsys SurfaceFlinger --display-id

# 某层的帧时间（需要 layer 名）
adb shell dumpsys SurfaceFlinger --latency <layer名>

# 帧统计（掉帧、合成方式）
adb shell dumpsys SurfaceFlinger --timestats -dump

# composer 服务是否存在（AIDL 与 HIDL）
adb shell service list | grep -i composer
adb shell lshal | grep -i composer

# 关键日志（SF + HWC2 + vendor composer）
adb logcat -s SurfaceFlinger HWComposer HWC2 ComposerHal composer
```

> `lshal` 只列 HIDL；AIDL composer 用 `service list`/`dumpsys` 确认。vendor composer 的日志 tag 随厂商不同，需按项目确认。

---

## 2. 核心代码剖析

### 2.1 知识点一：服务发现与 AIDL/HIDL 选轨

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.cpp 行 28-34 实测
std::unique_ptr<Composer> Composer::create(const std::string& serviceName) {
    if (AidlComposer::isDeclared(serviceName)) {
        return std::make_unique<AidlComposer>(serviceName);   // 行 30
    }
    return std::make_unique<HidlComposer>(serviceName);       // 行 33
}
```

**这段在做什么**：`Composer::create` 是 SF 选择 composer 轨道的唯一入口。它先用 `isDeclared` 判断 AIDL composer3 服务是否存在，存在就走 AIDL，否则回退 HIDL。

**故障含义**：

- `isDeclared` 为 false 且 HIDL 也拿不到服务 → SF 启动时 `HWComposer` 构造失败，表现为「没有 display」或 SF 反复重启。
- 服务声明了但版本不匹配 → `registerCallback`/`getCapabilities` 失败，日志里通常是 `FAILED_TRANSACTION`、`UNKNOWN_TRANSACTION`、`BAD_INDEX`。
- AIDL/HIDL 同时存在但只实现了一套 → 选轨与预期不符，需要看 `service list` 与 `lshal`。

**前后接谁**：上游是 `HWComposer::HWComposer`（`HWComposer.cpp:83/89`），下游是 `registerCallback`（`ComposerHal.h:108`）。注册回调后，HWC 的 hotplug/refresh/vsync 才能回到 SF；回调接口见 `HWC2.h:70-78`。

| 证据 | 说明 |
|---|---|
| `service list | grep composer` | AIDL composer 是否注册 |
| `lshal | grep composer` | HIDL composer 是否注册 |
| `logcat -s SurfaceFlinger ComposerHal` | 选轨、`isDeclared`、绑定失败 |
| `dumpsys SurfaceFlinger` 头部 | SF 是否拿到 display |

### 2.2 知识点二：Display 连接状态与回调

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 152-... 实测
bool HWComposer::onVsync(hal::HWDisplayId hwcDisplayId, int64_t timestamp) {
    // ...
}

// 行 372
void HWComposer::setVsyncEnabled(PhysicalDisplayId displayId, hal::Vsync enabled) {
    // ...
}
```

**这段在做什么**：`onVsync` 是 composer 回调进入 SF 的入口；`setVsyncEnabled` 控制 HAL 是否继续上报 VSync。两者都依赖 display 已经 connected。

**故障含义**：

- display 未 connected：`getDeviceCompositionChanges` 直接 `return NO_ERROR`（`HWComposer.cpp:418-420`），看起来「没报错」，但什么都不会上屏。
- VSync 不来：先看 `setVsyncEnabled` 是否被调用、HAL 是否支持；再看 `onVsync` 是否被过滤（重复时间戳）。
- 热插拔无反应：回调没注册、HAL 没上报、或 SF 侧 `onComposerHalHotplug` 没处理。

**排查顺序**：`dumpsys SurfaceFlinger` 看 display 是否 connected → `logcat` 搜 `hotplug`/`onVsync` → `dumpsys SurfaceFlinger --display-id` 看 id 映射。

### 2.3 知识点三：validate 主链与 skipValidate

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 407-497 实测（节选）
status_t HWComposer::getDeviceCompositionChanges(...) {
    RETURN_IF_INVALID_DISPLAY(displayId, BAD_INDEX);              // 行 414
    if (!hwcDisplay->isConnected()) return NO_ERROR;              // 行 418-420

    // 行 432-448：判断能否跳过 validate
    const bool canSkipValidate = [&] {
        if (frameUsesClientComposition) return false;             // 有 client 合成必须 validate
        if (mComposer->isSupported(OptionalFeature::ExpectedPresentTime)) return true;
        return ...;
    }();

    if (canSkipValidate) {
        error = hwcDisplay->presentOrValidate(...);               // 行 454
        if (state == 1) {                                         // present 成功
            hwcDisplay->getReleaseFences(&releaseFences);         // 行 461
            return NO_ERROR;
        }
    } else {
        error = hwcDisplay->validate(expectedPresentTime, ...);   // 行 470
    }
    if (!hasChangesError(error)) {
        RETURN_IF_HWC_ERROR_FOR("validate", error, displayId, BAD_INDEX); // 行 473-475
    }
    hwcDisplay->getChangedCompositionTypes(&changedTypes);        // 行 479
    hwcDisplay->getRequests(...);                                 // 行 485
    hwcDisplay->acceptChanges();                                  // 行 494
}
```

**这段在做什么**：validate 阶段向 HWC 提交「本帧每层的 composition 类型、buffer、display 属性」，HWC 可以：

- 接受（`NONE`）；
- 要求改合成类型（`HAS_CHANGES`，通过 `getChangedCompositionTypes` 取回）；
- 报错（`BAD_DISPLAY`、`BAD_LAYER`、`BAD_PARAMETER`、`NO_RESOURCES` 等）。

**关键语义**：

- `HAS_CHANGES` **不是失败**，是 HWC 要求 SF 改 composition，然后重新 validate；`hasChangesError` 专门放行这一类。
- `canSkipValidate` 只在「没有 client 合成 + HAL 支持 expected present time」等条件下成立；有 GPU 合成时一定走完整 validate。
- validate 成功后必须 `acceptChanges`，否则下一帧状态不生效。

**常见根因**：

- layer 的 `composition` 设为 DEVICE，但 HWC 不支持该格式/缩放/旋转 → `HAS_CHANGES` 要求改 CLIENT。
- layer 数量/分辨率超过 HWC 能力 → `NO_RESOURCES`，通常伴随全量 GPU 回退。
- display 状态错（未 connected/已断电）→ `BAD_DISPLAY`。

### 2.4 知识点四：present 与 release fence

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 516-552 实测（节选）
status_t HWComposer::presentAndGetReleaseFences(...) {
    RETURN_IF_INVALID_DISPLAY(displayId, BAD_INDEX);              // 行 521
    if (displayData.validateWasSkipped) {                         // 行 526
        auto error = mComposer->executeCommands();                // 行 528
        RETURN_IF_HWC_ERROR_FOR("present", displayData.presentError, ...); // 行 530
        return NO_ERROR;
    }
    auto error = hwcDisplay->present(&displayData.lastPresentFence); // 行 543
    RETURN_IF_HWC_ERROR_FOR("present", error, displayId, UNKNOWN_ERROR); // 行 544
    hwcDisplay->getReleaseFences(&releaseFences);                 // 行 547
    displayData.releaseFences = std::move(releaseFences);         // 行 550
}
```

**这段在做什么**：present 把本帧提交给 HWC/驱动，返回 present fence；随后取每层 release fence，告诉 SF「这块 buffer 什么时候可以被复用」。

**故障含义**：

- present 返回错误：`UNKNOWN_ERROR`/`BAD_DISPLAY`/`NO_RESOURCES`；先看 validate 是否真的成功。
- present 成功但 release fence 不 signal：buffer 一直被占，表现为掉帧、`dequeueBuffer` 超时、Surface 卡死。
- present fence 不 signal：上屏时间无法确认，`--latency` 数据会异常。

**排查顺序**：`dumpsys SurfaceFlinger` 看 present/release fence → `logcat` 搜 `present`/`getReleaseFences` → 用 `--latency` 看帧是否真的上屏。

### 2.5 知识点五：合成回退与 client target

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 357 实测
void OutputLayer::writeStateToHWC(bool includeGeometry, bool skipLayer, uint32_t z,
        bool zIsOverridden, bool skipLayerImpl, ...) {
    // 把 layer 的 composition、buffer、dataspace、source crop 等写进 HWC
}
```

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 460 实测
Error Display::setClientTarget(uint32_t slot, const sp<GraphicBuffer>& target,
        const sp<Fence>& acquireFence, Dataspace dataspace, ...) {
    // client target 是 GPU 合成结果，hint 给 HWC 做显示
}
```

**这段在做什么**：SF 每帧把 layer 的最终状态写进 HWC。若 HWC 拒绝某些 layer（validate 返回 changed），SF 把这些 layer 改成 CLIENT，用 RenderEngine 画到 client target，再通过 `setClientTarget` 交给 HWC 显示。

**故障含义**：

- 少量 CLIENT 是正常回退；**全量 CLIENT** 通常意味着 HWC 能力不足、buffer 格式不支持、secure 层冲突或驱动异常。
- client target 格式/dataspace 与 HWC 期望不一致 → 绿屏/偏色/花屏。
- secure layer 与 client target 混用 → 黑屏或 `BAD_PARAMETER`（见 06 secure 白名单 Demo）。

**证据**：`dumpsys SurfaceFlinger` 里每层的 `composition` 类型；`--timestats` 的 GPU/DPU 合成占比；`logcat` 搜 `CLIENT`/`changed`/`client target`。

### 2.6 知识点六：电源、热插拔与 VSync

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 555-560 实测（节选）
status_t HWComposer::setPowerMode(PhysicalDisplayId displayId, hal::PowerMode mode) {
    RETURN_IF_INVALID_DISPLAY(displayId, BAD_INDEX);
    if (mode == hal::PowerMode::OFF) {
        setVsyncEnabled(displayId, hal::Vsync::DISABLE);          // 行 559
    }
    // ...
}
```

**这段在做什么**：`setPowerMode` 把 ON/DOZE/OFF/DOZE_SUSPEND 传给 HWC；OFF 时同时关 VSync，避免灭屏后仍有 vsync 中断。

**故障含义**：

- 灭屏后仍耗电：看 `setPowerMode(OFF)` 是否下发、`setVsyncEnabled(DISABLE)` 是否生效。
- 亮屏黑屏：power mode 没恢复 ON，或 display 没重新 connected。
- DOZE 下画面不刷新：HWC 不支持 DOZE 或 SF 没走 doze 路径。
- 热插拔后 display id 变化：layerStack/display 映射没更新，表现为「外接屏黑」。

### 2.7 知识点七：SF 侧合成主链与超时

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 实测
bool SurfaceFlinger::commit(nsecs_t frameTime, int64_t vsyncId, nsecs_t expectedVsyncTime) // 行 2343
void SurfaceFlinger::composite(nsecs_t frameTime, int64_t vsyncId)                        // 行 2630
void SurfaceFlinger::commitTransactions()                                                 // 行 3226
```

**这段在做什么**：`commit` 处理 transaction、更新 layer 状态；`composite` 走 validate/present；`commitTransactions` 把应用 transaction 合并进 SF 状态。

**故障含义**：

- `commit` 卡住：transaction 太大/锁竞争/Client 合成耗时；看 `SurfaceFlinger` 的 `commit` trace。
- `composite` 卡住：validate/present/HWC 阻塞；看 `present` 日志与 fence。
- `commitTransactions` 卡住：应用侧 transaction 队列积压；看 `dumpsys SurfaceFlinger` 的 pending transactions。

---

## 3. 故障定位流程（Mermaid）

```mermaid
graph TD
    S["现象"]
    A["服务发现"]
    B["Display connected"]
    C["validate"]
    D["present"]
    E["fence"]
    F["画面正确性"]
    S --> A
    A -->|无服务| A1["查 service list lshal init manifest sepolicy"]
    A -->|有服务| B
    B -->|未连接| B1["查 hotplug 驱动 电源"]
    B -->|已连接| C
    C -->|BAD_ 或 NO_RESOURCES| C1["查 layer 数 格式 缩放 secure"]
    C -->|HAS_CHANGES| C2["允许回退 CLIENT 后重验"]
    C -->|成功| D
    D -->|错误| D1["查 present 日志 驱动超时"]
    D -->|成功| E
    E -->|不 signal| E1["查 release fence buffer 占用"]
    E -->|正常| F
    F -->|黑屏 花屏 偏色| F1["查格式 dataspace secure client target"]
    F -->|正常| OK["闭环"]
```

**评述**：这张图的每个分支都对应第 4 章的案例。现场先定位到分支，再查该分支的命令，不要跨段猜。

---

## 4. 典型故障 Top10

### Q1. HWC 服务起不来 / composer 版本不匹配

**现象**：开机黑屏、SF 反复重启、`dumpsys SurfaceFlinger` 没有 display。

**证据**：
```bash
adb shell service list | grep -i composer
adb shell lshal | grep -i composer
adb logcat -s SurfaceFlinger ComposerHal HWC2
```
关键字：`isDeclared`、`getService`、`FAILED_TRANSACTION`、`UNKNOWN_TRANSACTION`、`registerCallback`。

**根因**：composer 服务未注册、manifest 未声明、init.rc 未拉起、sepolicy 拒绝、AIDL/HIDL 版本不匹配。

**处理**：先确认服务是否在 `service list`/`lshal`；再看 init/manifest/sepolicy；最后看 SF 选轨日志。回退：临时强制 HIDL/AIDL 分支（仅调试），不要长期改选轨。

### Q2. validate 返回 BAD_DISPLAY / BAD_LAYER / BAD_PARAMETER

**现象**：掉帧、部分层不显示、GPU 回退。

**证据**：`logcat -s HWComposer HWC2` 搜 `validate`、`BAD_`；`dumpsys SurfaceFlinger` 看 layer 状态。

**根因**：display 未 connected、layer 已销毁但仍在提交、格式/usage/dataspace 不合法、缩放/旋转超出 HWC 能力。

**处理**：先排除生命周期（layer 是否已 destroy）；再查格式/usage；最后查 HWC 能力。回退：把问题层改为 CLIENT 合成验证。

### Q3. present 超时 / present fence 不 signal

**现象**：画面卡住、掉帧、`--latency` 无数据。

**证据**：`logcat` 搜 `present`、`getReleaseFences`、`UNKNOWN_ERROR`；`dumpsys SurfaceFlinger` 看 present fence。

**根因**：驱动提交阻塞、HWC 内部等待、display 断电、fence 依赖链断裂。

**处理**：先看 validate 是否成功；再看 present fence；最后看驱动日志。回退：降级到 GPU 合成或降低分辨率/帧率验证。

### Q4. release fence 不 signal / buffer 泄漏

**现象**：Surface 卡死、`dequeueBuffer` 超时、内存上涨。

**证据**：`dumpsys SurfaceFlinger` 看每层 release fence；`logcat` 搜 `release fence`；`dumpsys meminfo` 看 gralloc。

**根因**：HWC 没释放 buffer、驱动未 signal、client target 复用错误、layer 销毁时 fence 未清理。

**处理**：确认 `getReleaseFences` 是否返回；检查 HWC 的 release 逻辑；检查 layer 生命周期。回退：强制 CLIENT 合成，绕开 HWC release 路径。

### Q5. 全量 GPU 回退（Device → Client）

**现象**：掉帧、发热、功耗高；`--timestats` 显示 CLIENT 占比接近 100%。

**证据**：`dumpsys SurfaceFlinger --timestats -dump`；`dumpsys SurfaceFlinger` 看 layer composition。

**根因**：HWC 能力不足、格式/缩放/旋转不支持、secure 层冲突、driver 异常、validate 连续 HAS_CHANGES。

**处理**：先定位是哪类 layer 触发回退；再查 HWC 能力与格式；最后决定改层参数还是改 HWC。回退：接受 CLIENT 但降分辨率/帧率，避免热降频。

### Q6. 黑屏 / 绿屏 / 花屏 / 偏色

**现象**：有 SF 输出但画面异常。

**证据**：`dumpsys SurfaceFlinger` 看 client target/format/dataspace；`logcat` 搜 `dataspace`、`format`、`secure`；截图对比。

**根因**：格式/stride 不匹配、dataspace 错、client target 格式错、secure buffer 混用、GPU 渲染异常。

**处理**：先用纯色层排除 App；再查 client target；最后查 secure/DRM。回退：强制 CLIENT 或关闭 secure 层验证。

### Q7. 虚拟屏 / 录屏黑屏

**现象**：VirtualDisplay 创建成功但无画面，或录屏全黑。

**证据**：`dumpsys SurfaceFlinger --display-id`；`dumpsys media.projection`；`logcat` 搜 `VirtualDisplay`、`RenderSurface`。

**根因**：虚拟屏没有 output buffer、RenderEngine 未渲染、sink 未消费、secure 内容被排除。

**处理**：先确认虚拟屏 display 状态与 layerStack；再查 sink/consumer；最后查 secure 策略。

### Q8. 热插拔不生效 / 外接屏黑

**现象**：插拔 HDMI/DP 后 display 列表不变或黑屏。

**证据**：`dumpsys SurfaceFlinger --display-id`；`logcat` 搜 `hotplug`、`onComposerHalHotplug`；`/sys/class/drm`（厂商相关）。

**根因**：HWC 未上报 hotplug、SF 未处理、display id 映射错、电源未开。

**处理**：先确认 HWC 回调；再查 SF display 创建；最后查驱动/EDID。

### Q9. VSync 异常 / 帧率不对

**现象**：画面抖动、帧率锁定错误、功耗异常。

**证据**：`dumpsys SurfaceFlinger` 看 vsync period；`--latency` 看帧间隔；`logcat` 搜 `onVsync`、`VsyncPeriod`。

**根因**：HAL 未上报 vsync、周期配置错、SF 过滤重复时间戳、display 切帧率失败。

**处理**：先确认 `setVsyncEnabled`；再查 HWC 周期能力；最后查 SF 的帧率策略。

### Q10. DOZE / 电源异常 / HWC crash

**现象**：灭屏不休眠、亮屏黑、HWC 进程崩溃后 SF 重启。

**证据**：`dumpsys SurfaceFlinger` 看 power mode；`logcat` 搜 `setPowerMode`、`PowerMode`、`HWC crash`、`composer died`；`dumpsys power`。

**根因**：power mode 未下发/未恢复、HWC 不支持 DOZE、vendor composer 崩溃、SF 未处理 death。

**处理**：先确认 power mode 调用链；再查 HWC 能力；最后查 vendor 崩溃日志。回退：禁用 DOZE 或强制 ON 验证。

---

## 5. 新手阅读指引

#### 第 1 步：先建立四段模型
- **读什么**：本文 1.4、1.5；`hwc/01_architecture` 的 1.4/2.1。
- **为什么读**：不知道段，就会把「服务没起」当「validate 失败」。
- **答案要点**：服务发现 → connected → validate → present → 画面。
- **自测问题**：`dumpsys SurfaceFlinger` 没有 display，先查哪一段？

#### 第 2 步：读 validate
- **读什么**：`HWComposer.cpp:407-497`；`HWC2.cpp:539`（validate）、`:161`（getChangedCompositionTypes）、`:121`（acceptChanges）。
- **为什么读**：validate 是 HWC 能力协商的核心。
- **答案要点**：`HAS_CHANGES` 不是失败；`acceptChanges` 必须调用；client 合成必须 validate。
- **自测问题**：为什么有 GPU 合成时不能 skipValidate？

#### 第 3 步：读 present 与 fence
- **读什么**：`HWComposer.cpp:516-552`；`HWC2.cpp:414`（present）、`:383`（getReleaseFences）。
- **为什么读**：present 成功不代表上屏，fence 才是 buffer 复用的信号。
- **答案要点**：present fence 表示上屏时间；release fence 表示 buffer 可复用。
- **自测问题**：release fence 不 signal 会表现成什么？

#### 第 4 步：读回退与定制
- **读什么**：`OutputLayer.cpp:357`；`hwc/05_composition_decision`；`hwc/08_customization`。
- **为什么读**：回退是正常行为，但全量回退是故障；定制要能回退。
- **答案要点**：CLIENT 是 GPU 合成；client target 由 RenderEngine 产出。
- **自测问题**：怎么用 `--timestats` 判断全量回退？

---

## 6. 边界说明

**深入分析**：
- SF 与 HWC 的 validate/present/fence 契约、AIDL/HIDL 选轨、composition 回退、display 生命周期。

**简要说明**：
- vendor composer 内部实现、显示驱动、DPU/GPU 硬件细节只讲作用，不猜测厂商实现。
- 具体日志 tag、sysfs 节点、vendor 命令随平台不同，文中标注「厂商相关」，落地需按项目确认。

**明确不做**：
- 不把「全量 CLIENT」直接判为故障；它是性能/功耗问题，需结合帧率与温度判断。
- 不声称某个 `dumpsys` 字段在所有版本都存在；以本基线实测为准。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["HWC 故障树"]
    SELF --> SF["SurfaceFlinger"]
    SELF --> CH["Hwc2 Composer"]
    SELF --> VENDOR["vendor composer service"]
    SELF --> GR["Gralloc 与 BufferQueue"]
    SELF --> DRV["显示驱动 DPU"]
    SELF --> APP["应用 layer"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger | commit/composite | `SurfaceFlinger.cpp:2343/2630` | 事务、合成、上屏 |
| Hwc2 Composer | validate/present | `HWC2.cpp:539/414` | 能力协商与提交 |
| vendor composer | AIDL/HIDL 服务 | `ComposerHal.cpp:28-34` | 厂商合成实现 |
| Gralloc/BufferQueue | buffer/fence | `HWComposer.cpp:516-552` | buffer 生命周期 |
| 显示驱动 | 物理提交 | 厂商相关 | DPU/DSI/HDMI |
| 应用 layer | transaction | `OutputLayer.cpp:357` | layer 状态 |

**逐模块业务说明**：
- **SurfaceFlinger**：决定每帧合成策略，调用 HWC validate/present；故障时先看它的 commit/composite trace。
- **Hwc2 Composer**：SF 侧的 HAL 抽象，负责把命令序列化到 vendor 服务，并把错误码翻译回来。
- **vendor composer**：真正实现合成/显示；崩溃或版本不匹配会直接表现为黑屏。
- **Gralloc/BufferQueue**：提供 buffer 与 fence；release fence 不 signal 时 buffer 无法复用。
- **显示驱动**：最终上屏；present 超时、热插拔、VSync 异常都可能来自驱动。
- **应用 layer**：通过 transaction 提交 buffer；格式/尺寸/secure 属性会影响 HWC 是否接受。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 `HAS_CHANGES` 当失败**：它是 HWC 要求改 composition，属于正常协商。
2. **validate 成功就以为会上屏**：还要 present + fence。
3. **把全量 CLIENT 当 HWC 坏了**：先看是否能力/格式/secure 导致，属于性能问题。
4. **只看 SF 日志**：vendor composer 的错误常在它自己的 tag 里。
5. **忽略 display connected**：未连接时 `getDeviceCompositionChanges` 直接返回成功。

### 8.2 调试入口

```bash
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --display-id
adb shell dumpsys SurfaceFlinger --latency <layer>
adb shell dumpsys SurfaceFlinger --timestats -dump
adb shell lshal | grep -i composer
adb shell service list | grep -i composer
adb logcat -s SurfaceFlinger HWComposer HWC2 ComposerHal
```

### 8.3 版本差异

- Android 13 同时存在 AIDL composer3 与 HIDL 2.1-2.4；`Composer::create` 先判 AIDL，再回退 HIDL。
- `HWC2::Display::presentOrValidate` 是 skipValidate 路径的入口；老版本没有该优化。
- `setPowerMode` 的枚举与能力查询随 composer 版本变化，需按 `getDisplayCapabilities` 判断。

### 8.4 面试陷阱

- **陷阱**：「validate 返回错误就是 HAL 坏了」——先看 `HAS_CHANGES` 与 display 状态。
- **陷阱**：「present 成功就上屏了」——还要看 present/release fence。
- **高分思路**：按「服务 → connected → validate → present → 画面」四段回答，每段给一个真实行号与命令。

### 8.5 与其他专题的衔接

- HWC 架构与启动：`01_architecture`。
- Composer HAL 双轨：`02_composer_hal`。
- validate/present：`04_validate_present`。
- 合成回退：`05_composition_decision`。
- 虚拟屏：`06_virtual_display`。
- VSync/电源：`07_vsync_power`。
- 定制与回退：`08_customization`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
