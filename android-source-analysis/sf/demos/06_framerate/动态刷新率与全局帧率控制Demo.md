# Demo 06：动态刷新率与全局帧率控制（深度版）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应：`sf/07_customization/SurfaceFlinger深度定制实战.md` 案例 3「动态刷新率」
> 落地方式：Java 场景策略服务 + `Scheduler/RefreshRateConfigs` C++ 硬闸门，属性开关 `persist.sys.sf.demo.framerate_policy` / `persist.sys.sf.demo.force_refresh_rate`
> 源码基线：Android 13 / TP1A（MTK 定制分支）；所有行号均在 `~/aosp` 上亲自核对
> 一句话：**刷新率不是「设一个数字」，而是「App 投票 + DMS 划范围 + SF 评分仲裁 + HWC 切面板」的四级流水线。**

---

## 一、场景与需求

### 1.1 手机 + 车机 / DVR 双视角

**手机侧：LTPO 与高刷共存**

- 阅读类 App 静止时希望 1-10Hz，滑动时 120Hz，视频 24/30fps 时希望面板匹配内容，减少 3:2 判决抖动。
- 游戏开启「高刷模式」后，系统要稳定 120Hz，不能因为温度或低电量悄悄降回 60Hz。
- 设置里提供「60 / 120 / 自适应」三档，用户切换后全系统生效，而不是只影响当前 App。

**车机 / DVR 侧**

- 中控屏 60Hz，仪表屏 60Hz，副驾屏 120Hz：每块屏有独立的 `RefreshRateConfigs`，不能一刀切。
- DVR 预览 30fps，若面板固定 60Hz，每帧会被重复显示两次；若切到 30Hz，带宽和功耗下降，但 UI 动画会变卡。
- 倒车影像要求低延迟，宁可 60Hz 也不要为了省电切到 30Hz。

### 1.2 痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 全局强制高刷 | 设置 120 后某些 App 仍 60 | Settings 投票优先级被低电/温度覆盖 |
| 场景降频不生效 | 静止 10 秒仍是 120 | 没有 idle 信号，或 Layer 一直有 vote |
| 切频闪烁 | 60↔120 切换时闪一下 | 非 seamless 模式组切换，面板重配 |
| 视频卡顿 | 24fps 视频在 120Hz 上抖动 | 3:2 pulldown，帧节奏不匹配 |
| 相位错乱 | 高刷下偶发 jank | VSync 相位偏置没随刷新率更新 |
| 多屏互相拖累 | 副屏切 120 导致主屏也抖 | 误用全局策略，没按 display 隔离 |

### 1.3 验收指标（可量化）

| 指标 | 目标 | 测量口径 |
|---|---|---|
| 静止降频 | 10s 内降到策略下限 | `dumpsys SurfaceFlinger` 的 `activeModeId` 变化 |
| 滑动升频 | 首帧触摸后 2 帧内到 120 | atrace `TouchBoost` 与 `activeModeId` |
| 切频次数 | ≤ 4 次/分钟（阅读场景） | `Refresh rate` 统计桶切换次数 |
| 掉帧率 | < 1% | `--latency` 间隔 > 1.5 周期计一次 |
| 帧预算 | 120Hz 下 SF ≤ 7.33ms | atrace `composite` 时长 |
| 回退 | 属性关闭后 1 次策略刷新内恢复 | 恢复默认 min/peak |

---

## 二、AOSP 原生实现全景

### 2.1 四级流水线：谁提需求、谁仲裁、谁下发

```mermaid
graph TD
    APP["App Surface.setFrameRate"] --> LY["Layer setFrameRate"]
    VIEW["View requestedFrameRate"] --> WMS["WMS 转成 Layer 事务"]
    WMS --> LY
    SET["Settings MIN PEAK REFRESH RATE"] --> DMD["DisplayModeDirector 投票"]
    DMD -->|DesiredDisplayModeSpecs| SF["SurfaceFlinger setDesiredDisplayModeSpecs"]
    SF --> POL["RefreshRateConfigs Policy"]
    LY --> HIST["LayerHistory 汇总投票"]
    HIST --> ARB["RefreshRateConfigs getBestRefreshRate"]
    POL --> ARB
    ARB --> MODE["DisplayMode 选择"]
    MODE --> HWC["HWC setActiveConfigWithConstraints"]
    HWC --> PANEL["面板切频"]
```

把这张图拆成四个角色：

1. **提需求**：App 通过 `Surface.setFrameRate` 或 `SurfaceControl.Transaction.setFrameRate` 给 Layer 设期望帧率；系统通过 Settings 的 `MIN_REFRESH_RATE` / `PEAK_REFRESH_RATE` 给 DMS 投票。
2. **划范围**：Java 侧 `DisplayModeDirector` 把所有 vote 合成为 `DesiredDisplayModeSpecs`，即「允许的 primary range 与 app request range」。它不选具体模式，只划范围。
3. **仲裁**：SF 的 `RefreshRateConfigs` 在范围内按层投票、触摸、idle、评分选出唯一 `DisplayMode`。
4. **下发**：`DisplayDevice::initiateModeChange` → `HWComposer::setActiveModeWithConstraints` → HWC `setActiveConfigWithConstraints`，失败时回退 legacy `setActiveConfig`。

**重要版本差异**：旧文把 `DisplayModeDirector` 写在 `Scheduler/` 下，本基线不是。`Scheduler/` 里没有 `DisplayModeDirector` 文件，真正的类在 `frameworks/base/services/core/java/com/android/server/display/DisplayModeDirector.java` 行 88。SF 侧对应的是 `RefreshRateConfigs`。

### 2.2 第一级：App 如何提出帧率需求

Java 入口是 `SurfaceControl.Transaction.setFrameRate`（`SurfaceControl.java` 行 3654-3662）与 `Surface.setFrameRate`（`Surface.java` 行 990），二者最终都调 `nativeSetFrameRate`，再进 `Layer::setFrameRate`。API 注释明确写「won't directly change the display refresh rate」，所以它只是 hint。

三个参数决定 hint 的强度：`frameRate = 0` 表示放弃投票，不是 0Hz；`compatibility` 为 `DEFAULT` 时允许 24→120 这类整数倍匹配，`EXACT` 要求面板精确支持；`changeFrameRateStrategy` 为 `ONLY_IF_SEAMLESS` 时，切频不 seamless 就不切，避免视频起播闪屏。

Layer 侧接收后写状态并记录历史：

```cpp
// frameworks/native/services/surfaceflinger/Layer.cpp 行 1266-1285
bool Layer::setFrameRate(FrameRate frameRate) {
    if (mDrawingState.frameRate == frameRate) {
        return false;
    }

    mDrawingState.sequence++;
    mDrawingState.frameRate = frameRate;
    mDrawingState.modified = true;

    updateTreeHasFrameRateVote();

    setTransactionFlags(eTransactionNeeded);
    return true;
}
```

关键点：

1. **`sequence++`** 会触发 `eVisibleRegion`，看似「改帧率也脏区」，实际是复用同一套事务提交机制，保证与 buffer 更新原子。
2. **`updateTreeHasFrameRateVote()`** 把「子树是否有帧率投票」向上冒泡，父层可据此决定是否把自己的 vote 传下去。
3. **真正进入调度器是在 `setFrameRateForLayerTree`**：它调用 `mFlinger->mScheduler->recordLayerHistory`（`Layer.cpp` 行 1386-1401），把 `SetFrameRate` 事件写入 `LayerHistory`。这一步才是投票的起点。

### 2.3 第二级：DMS 如何划范围

Java 侧的策略来自两组输入：Settings 与 App 的窗口属性。核心是把它们变成 `DesiredDisplayModeSpecs`。

```java
// frameworks/base/services/core/java/com/android/server/display/DisplayModeDirector.java 行 1264-1284
        private void updateRefreshRateSettingLocked() {
            final ContentResolver cr = mContext.getContentResolver();
            float minRefreshRate = Settings.System.getFloatForUser(cr,
                    Settings.System.MIN_REFRESH_RATE, 0f, cr.getUserId());
            float peakRefreshRate = Settings.System.getFloatForUser(cr,
                    Settings.System.PEAK_REFRESH_RATE, mDefaultPeakRefreshRate, cr.getUserId());
            updateRefreshRateSettingLocked(minRefreshRate, peakRefreshRate, mDefaultRefreshRate);
        }

        private void updateRefreshRateSettingLocked(
                float minRefreshRate, float peakRefreshRate, float defaultRefreshRate) {
            Vote peakVote = peakRefreshRate == 0f
                    ? null
                    : Vote.forRefreshRates(0f, Math.max(minRefreshRate, peakRefreshRate));
            updateVoteLocked(Vote.PRIORITY_USER_SETTING_PEAK_REFRESH_RATE, peakVote);
            updateVoteLocked(Vote.PRIORITY_USER_SETTING_MIN_REFRESH_RATE,
                    Vote.forRefreshRates(minRefreshRate, Float.POSITIVE_INFINITY));
            Vote defaultVote =
                    defaultRefreshRate == 0f ? null : Vote.forRefreshRates(0f, defaultRefreshRate);
            updateVoteLocked(Vote.PRIORITY_DEFAULT_REFRESH_RATE, defaultVote);
```

这段代码解释了一个常见误解：**Settings 不是「App 侧小打小闹」，而是系统级投票，优先级 7**（`DisplayModeDirector.java` 行 1023）。它的语义是：

- `MIN_REFRESH_RATE` 投 `[min, +∞)`，优先级 3。
- `PEAK_REFRESH_RATE` 投 `[0, max(min, peak)]`，优先级 7。
- 两者相交得到 `[min, peak]`。若 `min == peak`，范围退化为单点，SF 的 `primaryRangeIsSingleRate` 分支会直接锁定该帧率（`RefreshRateConfigs.cpp` 行 448-462、605-612）。

但优先级 7 不是最高：低电量模式是 8，皮温保护是 10（行 1035-1040）。所以「设置 120 却被降到 60」通常不是 bug，而是更高优先级的投票压下来了。做全局强制时必须决定：**是否允许温度/低电覆盖**。

DMS 最终把范围交给 SF：

```java
// frameworks/base/core/java/android/view/SurfaceControl.java 行 2184-2196
    public static boolean setDesiredDisplayModeSpecs(IBinder displayToken,
            int defaultMode, boolean allowGroupSwitching,
            float primaryRefreshRateMin, float primaryRefreshRateMax,
            float appRequestRefreshRateMin, float appRequestRefreshRateMax) {
        if (displayToken == null) {
            throw new IllegalArgumentException("displayToken must not be null");
        }
        return nativeSetDesiredDisplayModeSpecs(displayToken, defaultMode, allowGroupSwitching,
                primaryRefreshRateMin, primaryRefreshRateMax,
                appRequestRefreshRateMin, appRequestRefreshRateMax);
    }
```

SF 侧在 `setDesiredDisplayModeSpecs`（`SurfaceFlinger.cpp` 行 8278-8292）把六个参数组装成 `Policy`，并以 `kOverridePolicy = false` 走 DMS 策略；只有 backdoor 调试才用 `setOverridePolicy`（`RefreshRateConfigs.cpp` 行 950）。`Policy` 的四个字段在 `RefreshRateConfigs.h` 行 70-84：`defaultMode`、`allowGroupSwitching`、`primaryRange`、`appRequestRange`。注释写得很清楚：没有 App 显式请求时，应该待在 `primaryRange`；`setFrameRate` 的请求可以把选择推到 `appRequestRange`，但永远不超出它。

### 2.4 第三级：SF 如何仲裁

`commit` 末尾先更新几何，再选刷新率：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 2603-2609
    // Layers need to get updated (in the previous line) before we can use them for
    // choosing the refresh rate.
    // Hold mStateLock as chooseRefreshRateForContent promotes wp<Layer> to sp<Layer>
    // and may eventually call to ~Layer() if it holds the last reference
    {
        Mutex::Autolock _l(mStateLock);
        mScheduler->chooseRefreshRateForContent();
        setActiveModeInHwcIfNeeded();
    }
```

顺序不能反：**先 commit layer 状态，再决定刷新率，最后下发模式**。如果先选帧率，用的还是上一帧的层投票，视频起播会晚一拍。

`Scheduler::chooseRefreshRateForContent`（`Scheduler.cpp` 行 568-576）只做三件事：`canSwitch` 不通过就直接返回；`mLayerHistory.summarize` 汇总投票；`applyPolicy` 把结果套进策略。

`LayerHistory::summarize` 的关键是「按面积加权」：对每个层取 `getRefreshRateVote`（行 169），NoVote 直接跳过；用 `getBounds` 经 `getTransform` 变换后算可见面积，`weight = layerArea / mDisplayArea`（行 176-184）。所以「小窗视频」不应该压过「全屏列表」：视频层只占 10% 面积，权重 0.1；全屏 UI 占 70%，权重 0.7，评分时后者主导。

真正的决策阶梯在 `getBestRefreshRateLocked`，顺序是硬编码的：

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/RefreshRateConfigs.cpp 行 427-455
    // Consider the touch event if there are no Explicit* layers. Otherwise wait until after we've
    // selected a refresh rate to see if we should apply touch boost.
    if (signals.touch && !hasExplicitVoteLayers) {
        const DisplayModePtr& max = getMaxRefreshRateByPolicyLocked(anchorGroup);
        ALOGV("TouchBoost - choose %s", to_string(max->getFps()).c_str());
        return {max, GlobalSignals{.touch = true}};
    }

    // If the primary range consists of a single refresh rate then we can only
    // move out the of range if layers explicitly request a different refresh
    // rate.
    const bool primaryRangeIsSingleRate =
            isApproxEqual(policy->primaryRange.min, policy->primaryRange.max);

    if (!signals.touch && signals.idle && !(primaryRangeIsSingleRate && hasExplicitVoteLayers)) {
        const DisplayModePtr& min = getMinRefreshRateByPolicyLocked();
        ALOGV("Idle - choose %s", to_string(min->getFps()).c_str());
        return {min, GlobalSignals{.idle = true}};
    }
```

把整个阶梯列成表，排错时按顺序对照：

| 顺序 | 条件 | 结果 | 源码行 |
|---|---|---|---|
| 1 | `signals.touch` 且没有 Explicit 投票 | 策略内最大帧率 | 430-441 |
| 2 | `signals.idle` 且不是「单点范围 + 显式投票」 | 策略内最小帧率 | 451-460 |
| 3 | 所有层 NoVote | 策略内最大帧率 | 466-471 |
| 4 | 所有层 NoVote 或 Min | 策略内最小帧率 | 483-491 |
| 5 | 其他 | 逐模式评分，取最高 | 486-612 |
| 6 | 平分 | 有 MaxVote 取高，否则取低 | 603-606 |

第 5 步的评分是 `score += weight * layerScore`（行 595），`layerScore` 由 `calculateLayerScoreLocked` 计算（具体公式需核实，本文不臆造）。但方向明确：**权重越高、越聚焦的层，对最终帧率影响越大**。

### 2.5 第四级：如何下发给 HWC

仲裁结果先写进 `DisplayDevice` 的 desired mode，再由 `setActiveModeInHwcIfNeeded` 真正切面板：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 1518-1530
        hal::VsyncPeriodChangeConstraints constraints;
        constraints.desiredTimeNanos = systemTime();
        constraints.seamlessRequired = false;
        hal::VsyncPeriodChangeTimeline outTimeline;

        const auto status = FTL_FAKE_GUARD(kMainThreadContext,
                                           display->initiateModeChange(*desiredActiveMode,
                                                                       constraints, &outTimeline));

        if (status != NO_ERROR) {
            // initiateModeChange may fail if a hotplug event is just about
            // to be sent. We just log the error in this case.
            ALOGW("[SurfaceFlinger] initiateModeChange failed: %d", status);
```

`seamlessRequired = false` 很关键：它允许 HWC 选择「seamless 或 seamed」两种切换方式。seamless 不闪但要求面板支持；seamed 会黑一下但兼容性好。产品上的「切频闪烁」多半是走了 seamed。

继续往下：

```cpp
// frameworks/native/services/surfaceflinger/DisplayDevice.cpp 行 205-217
status_t DisplayDevice::initiateModeChange(const ActiveModeInfo& info,
                                           const hal::VsyncPeriodChangeConstraints& constraints,
                                           hal::VsyncPeriodChangeTimeline* outTimeline) {
    if (!info.mode || info.mode->getPhysicalDisplayId() != getPhysicalId()) {
        ALOGE("Trying to initiate a mode change to invalid mode %s on display %s",
              info.mode ? std::to_string(info.mode->getId().value()).c_str() : "null",
              to_string(getId()).c_str());
        return BAD_VALUE;
    }
    mUpcomingActiveMode = info;
    ATRACE_INT(mActiveModeFPSHwcTrace.c_str(), info.mode->getFps().getIntValue());
    return mHwComposer.setActiveModeWithConstraints(getPhysicalId(), info.mode->getHwcId(),
                                                    constraints, outTimeline);
}
```

HWC 层只有一条主路径：

- `HWComposer::setActiveModeWithConstraints`（行 603）→ `hwcDisplay->setActiveConfigWithConstraints`（行 611）。
- `HWC2::Display::setActiveConfigWithConstraints`（`HWC2.cpp` 行 427）在失败时回退 legacy `setActiveConfig`（行 446-447）。
- AIDL/HIDL Composer 分别落到 `AidlComposer::setActiveConfigWithConstraints`（`AidlComposerHal.cpp` 行 985）与 `setActiveConfig`（行 534）。

排错含义：如果面板不支持 `setActiveConfigWithConstraints`，你会看到 fallback 日志，切频可能闪；如果连 legacy 都失败，`activeModeId` 不会变，但上层策略以为变了。

### 2.6 相位偏置与帧预算

刷新率变了，VSync 相位也必须跟着变，否则 SF 在错误的时间醒来。

`PhaseOffsets` 构造函数（`VsyncConfiguration.cpp` 行 119-133）把两组默认值注入调度器：低刷用 `vsync_event_phase_offset_ns` 与 `vsync_sf_event_phase_offset_ns`，各 1ms；高刷用 `high_fps_late_app_phase_offset_ns` 2ms 与 `high_fps_late_sf_phase_offset_ns` 1ms。所有值都可以被 `debug.sf.*` 属性覆盖，这是厂商调相位的主要入口。

默认值的含义：

- 低刷（周期 ≥ 15ms）用 `vsync_event_phase_offset_ns = 1ms`、`vsync_sf_event_phase_offset_ns = 1ms`。
- 高刷（周期 < 15ms）用 `high_fps_late_app_phase_offset_ns = 2ms`、`high_fps_late_sf_phase_offset_ns = 1ms`（行 126-127）。
- 15ms 阈值来自 `constructOffsets`：`if (vsyncDuration < 15ms) return getHighFpsOffsets(...)`（行 172-177）。这就是 90/120Hz 与 60Hz 使用不同相位表的分界。

工作时长的计算在 `sfOffsetToDuration` / `appOffsetToDuration`（行 178-190）：

- `sfWorkDuration = period - sfOffset`
- `appWorkDuration = period + sfOffset - appOffset`，若小于一个 period 再加一个 period

把公式代进常见刷新率，得到可演算的帧预算表：

| 刷新率 | 周期 ns | 周期 ms | SF 工作窗口 | App 工作窗口 |
|---|---|---|---|---|
| 120Hz | 8,333,333 | 8.333 | 7.333ms | 15.667ms |
| 90Hz | 11,111,111 | 11.111 | 10.111ms | 21.222ms |
| 60Hz | 16,666,667 | 16.667 | 15.667ms | 16.667ms |
| 30Hz | 33,333,333 | 33.333 | 32.333ms | 33.333ms |
| 24Hz | 41,666,667 | 41.667 | 40.667ms | 41.667ms |

以 120Hz 为例演算：

- 周期 = 1s / 120 = 8.333ms。
- SF 在上一 vsync 后 1ms 醒来，可用到下一 vsync，共 8.333 - 1 = 7.333ms。
- App 的 deadline 比 SF 早 1ms（appOffset 2ms vs sfOffset 1ms），窗口跨两个周期，计算得 15.667ms。
- 如果 SF 的合成耗时超过 7.333ms，就会错过本帧，表现为 `--latency` 中间隔变成 2 个周期。

这也解释了「为什么 120Hz 更吃性能」：不是像素变多，而是**每帧的可用时间从 16.67ms 压到 7.33ms**，任何一次 GC、锁竞争、GPU 抖动都更容易超时。

### 2.7 按 UID 覆盖

`FrameRateOverrideMappings` 的三张表按 backdoor → GameManager → content 的优先级命中（`FrameRateOverrideMappings.cpp` 行 22-52），系统入口是 `SurfaceFlinger::setOverrideFrameRate`（行 8452）。它只改该 UID 的呈现帧率，不改面板模式：视频 24fps 可以是「面板 120Hz + override 24」，靠重复帧匹配。

### 2.8 完整时序

```mermaid
sequenceDiagram
    participant APP as App
    participant WMS as WMS
    participant DMD as DisplayModeDirector
    participant SF as SurfaceFlinger
    participant RR as RefreshRateConfigs
    participant HWC as HWC
    APP->>WMS: setFrameRate 或 requestedFrameRate
    WMS->>SF: Layer 事务 eFrameRateChanged
    DMD->>SF: setDesiredDisplayModeSpecs 划定范围
    SF->>RR: setDisplayManagerPolicy
    SF->>SF: commit 更新几何
    SF->>RR: chooseRefreshRateForContent
    RR->>RR: LayerHistory 汇总 加权评分
    RR-->>SF: 返回最佳 DisplayMode
    SF->>HWC: setActiveConfigWithConstraints
    HWC-->>SF: 返回 timeline
    SF->>SF: resyncToHardwareVsync 并更新相位
```

四个可观测点：

1. `setDesiredDisplayModeSpecs` 后，`dumpsys SurfaceFlinger` 的 `displayManagerPolicy` 应变化。
2. `chooseRefreshRateForContent` 后，`activeModeId` 可能变化，也可能因为评分相同而不变。
3. HWC 接受后，`Refresh rate` 统计桶开始累计新帧率的时间。
4. 相位更新后，`VsyncConfiguration` 的 dump 应显示新周期对应的 offset。

---

## 三、原生能力边界

### 3.1 能做

- 在策略范围内自动选帧率（`RefreshRateConfigs.cpp` 行 309），触摸升最高（行 430-441），静止降最低（行 451-460）。
- 按层面积加权（`LayerHistory.cpp` 行 181-184），按 UID 覆盖（`FrameRateOverrideMappings.cpp` 行 22）。
- seamless / seamed 切换（`DisplayDevice.cpp` 行 205），失败回退 legacy `setActiveConfig`（`HWC2.cpp` 行 446）。

### 3.2 做不到

1. **不能选面板不存在的帧率。** 只能从 `displayModes` 里选。`getSpecificRefreshRateByFpsLocked` 找不到时直接返回 max（`RefreshRateConfigs.cpp` 行 837-847），不会创建新模式。
2. **不能保证切频无闪烁。** `seamlessRequired=false` 时由 HWC 决定；seamed 切换必然黑一下。
3. **不能改变 App 的出帧节奏。** SF 只能改显示节奏与相位，App 仍按自己的 Choreographer 出帧。视频 24fps 的 3:2 抖动要靠 override 或 App 侧 frame pacing。
4. **不能绕过 DMS 的策略范围。** `getBestRefreshRate` 始终受 `Policy` 约束（行 448-462、605-612）。除非改 `setOverridePolicy`（行 950）或用本 Demo 的硬闸门。
5. **不能跨 display 统一。** 每个 `DisplayDevice` 有独立 `RefreshRateConfigs`；`Settings` 是全局的，但最终选择按屏独立。
6. **不能替代温度/低电策略。** 皮温优先级 10、低电 8，高于 Settings 的 7。

### 3.3 为什么这样设计

- **策略与仲裁分离**：DMS 懂产品/用户意图，SF 懂层与合成负载；两者通过「范围」解耦，避免 SF 依赖 Settings。
- **投票而不是命令**：多窗口场景没有唯一正确答案，只能加权折中；面积权重是最小可用的公平性模型。
- **seamless 可选**：面板能力差异大，强制 seamless 会让低端屏无法切频。

---

## 四、定制方案设计与选型

### 4.1 四种全局控制手段

| 方案 | 手段 | 生效范围 | 能否被温度/低电覆盖 | 风险 | 可回退 |
|---|---|---|---|---|---|
| A Settings 峰谷 | 写 `MIN/PEAK_REFRESH_RATE` | 全系统 | 能 | 低 | 易 |
| B DMS 策略覆盖 | `setDesiredDisplayModeSpecs` | 单 display | 能 | 中（需 mode id 映射） | 易 |
| C SF 硬闸门 | 改 `getBestRefreshRateLocked` | 全系统/单 display | 不能 | 高（绕过保护） | 易（属性） |
| D 按 UID 覆盖 | `setOverrideFrameRate` | 单 App | 不涉及 | 低 | 易 |

### 4.2 选型结论

**产品方案选 A + D，C 只作为验证/应急工具。**

- A 负责「全局高刷 / 全局 60 / 自适应」三档。它走 DMD 既有投票链，不绕过温度与低电，行为可预期。
- D 负责「视频/游戏按 UID 微调」，解决 24fps 内容与 120Hz 面板的匹配。
- C 用于「演示全局强制」和「排除策略干扰」：把变量固定住，才能判断问题在 DMD、SF 还是 HWC。默认属性为 0，不参与线上。

不选 B 的原因：`setDesiredDisplayModeSpecs` 的 `defaultMode` 是 SF 内部 `DisplayModeId`，Java 侧 `Display.Mode.getModeId()` 与它不是一套编号，需要 `findSfDisplayModeId` 这类映射（`LocalDisplayAdapter.java` 行 918 附近）。映射错了会直接 `LOG_ALWAYS_FATAL`（`SurfaceFlinger.cpp` 行 8255），线上风险高。

### 4.3 架构与影响面

```mermaid
graph TD
    UI["设置界面 60 120 自适应"] --> SVC["SceneRefreshRatePolicy 系统服务"]
    SVC -->|写 Settings| DMD["DisplayModeDirector"]
    SVC -->|可选 按 UID| OVR["setOverrideFrameRate"]
    DMD --> SF["SurfaceFlinger Policy"]
    SF --> RR["RefreshRateConfigs 仲裁"]
    RR --> HWC["HWC 切频"]
    PROP["persist.sys.sf.demo.force_refresh_rate"] --> RR
```

| 模块 | 影响 | 注意 |
|---|---|---|
| DMS | 多一组 Settings 写入 | 需要 `WRITE_SETTINGS` 或系统权限 |
| SF | 策略范围变化，评分结果变化 | 不改变评分算法 |
| Scheduler | 切频频率可能上升 | 关注 seamed 闪烁 |
| HWC | `setActiveConfigWithConstraints` 调用增加 | 面板切频耗时决定滞后阈值 |
| 功耗/热 | 高刷区间变大 | 必须保留温度保护 |
| 多屏 | Settings 全局生效 | 每屏独立选择，可能不同步 |

---

## 五、完整实现

### 5.1 设计要点

1. 场景策略只写 Settings，不直接碰 SF，保证与温度/低电策略共存。
2. 属性 `persist.sys.sf.demo.framerate_policy` 控制服务是否生效，false 时恢复默认峰谷。
3. 全局硬闸门单独用 `persist.sys.sf.demo.force_refresh_rate`，0 表示关闭。
4. 所有设置写入做去重，避免频繁触发 DMD 重算。
5. 恢复默认时写回产品默认值，而不是简单删 key（删 key 会回到 `mDefaultPeakRefreshRate`，不一定等于产品默认）。

### 5.2 Java 场景策略服务（可编译）

```java
// 文件：frameworks/base/packages/RefreshRateDemo/src/com/android/demo/framerate/SceneRefreshRatePolicy.java
package com.android.demo.framerate;

import android.content.ContentResolver;
import android.content.Context;
import android.os.SystemProperties;
import android.provider.Settings;
import android.util.Log;

/**
 * 场景化刷新率策略：只写 Settings 的峰谷值，由 DisplayModeDirector 投票生效。
 * 需要系统权限 WRITE_SETTINGS，建议放在 system_server 或 priv-app。
 */
public final class SceneRefreshRatePolicy {
    private static final String TAG = "SceneFps";
    public static final String PROP_ENABLE = "persist.sys.sf.demo.framerate_policy";

    public enum Scene {
        ADAPTIVE,   // 自适应：允许面板全范围
        HIGH,       // 全局高刷：锁定最高
        POWER_SAVE, // 省电：锁定 60
        VIDEO       // 视频：允许低帧率匹配
    }

    private final Context mContext;
    private float mLastMin = -1f;
    private float mLastPeak = -1f;

    public SceneRefreshRatePolicy(Context ctx) {
        mContext = ctx.getApplicationContext();
    }

    public boolean isEnabled() {
        return SystemProperties.getBoolean(PROP_ENABLE, false);
    }

    /** 场景切换入口，由系统 UI / 车机场景服务调用 */
    public void onSceneChanged(Scene scene, float panelMax) {
        if (!isEnabled()) {
            apply(0f, panelMax);
            return;
        }
        switch (scene) {
            case HIGH:
                apply(panelMax, panelMax);
                break;
            case POWER_SAVE:
                apply(60f, 60f);
                break;
            case VIDEO:
                // 允许 24/30 匹配，但上限仍是面板最高
                apply(24f, panelMax);
                break;
            case ADAPTIVE:
            default:
                apply(0f, panelMax);
                break;
        }
    }

    /** min=0 表示不设下限，交给内容投票 */
    private void apply(float min, float peak) {
        if (Float.compare(min, mLastMin) == 0 && Float.compare(peak, mLastPeak) == 0) {
            return; // 去重，避免 DMD 反复重算
        }
        ContentResolver cr = mContext.getContentResolver();
        Settings.System.putFloatForUser(cr, Settings.System.MIN_REFRESH_RATE, min,
                android.os.UserHandle.USER_CURRENT);
        Settings.System.putFloatForUser(cr, Settings.System.PEAK_REFRESH_RATE, peak,
                android.os.UserHandle.USER_CURRENT);
        mLastMin = min;
        mLastPeak = peak;
        Log.i(TAG, "refresh policy min=" + min + " peak=" + peak);
    }
}
```

逐段说明：

- **只写峰谷，不写具体模式。** 具体选 60 还是 120 仍由 SF 评分决定；`HIGH` 场景通过 `min == peak == panelMax` 把范围压成单点，从而「强制」。
- **`min=0` 表示不设下限。** DMD 的 `Vote.forRefreshRates(0, +∞)` 等价于不限制，静止时可降到面板最低。
- **去重很重要。** 每次 `putFloatForUser` 都会触发 SettingsObserver → DMD 重算 → 可能一次切频；高频写会造成「切频抖动」。
- **`panelMax` 由调用方给。** 可以通过 `Display.getSupportedModes()` 取最大刷新率，或产品配置写死；不要在服务里假设 120。
- **恢复默认写 0/panelMax。** 不删 key，避免不同产品默认值不一致。

### 5.3 C++ 硬闸门（仅用于验证/应急）

在 `RefreshRateConfigs::getBestRefreshRateLocked` 的投票之前插入强制返回，保证任何策略都压不住：

```diff
--- a/frameworks/native/services/surfaceflinger/Scheduler/RefreshRateConfigs.cpp
+++ b/frameworks/native/services/surfaceflinger/Scheduler/RefreshRateConfigs.cpp
@@ 行 330 附近 计数器初始化之后 @@
     int seamedFocusedLayers = 0;
+
+    // 厂商定制：全局强制刷新率，0 表示关闭。仅用于验证与应急，绕过温度/低电保护
+    const int forcedFps = base::GetIntProperty("persist.sys.sf.demo.force_refresh_rate", 0);
+    if (forcedFps > 0) {
+        const auto& forcedMode = getSpecificRefreshRateByFpsLocked(forcedFps);
+        ALOGI("%s: force refresh rate %d, choose %s", __func__, forcedFps,
+              to_string(forcedMode->getFps()).c_str());
+        return {forcedMode, kNoSignals};
+    }
 
     for (const auto& layer : layers) {
```

需要 `#include <android-base/properties.h>`。行为说明：

- `getSpecificRefreshRateByFpsLocked` 找不到精确帧率时返回策略内最大模式（行 837-847），不会崩溃，但也不是你要的值；所以要 `ALOGI` 打出实际选择。
- 这个闸门在 `signals.touch` / `signals.idle` 之前，**触摸升频与静止降频全部失效**，这是「全局强制」的定义，也是它危险的原因。
- 默认 0，线上不配置；调试时 `setprop` 后下一次 `chooseRefreshRateForContent` 生效，无需重启。

### 5.4 按 UID 覆盖（视频/游戏）

系统服务可调用 `SurfaceFlinger::setOverrideFrameRate`（行 8452），内部走 `setGameModeRefreshRateForUid`（行 8459）。它只改该 UID 的呈现帧率，不改面板模式：120Hz 面板上 24fps 内容重复 5 次，30fps 重复 4 次，都是整数倍；24fps 在 60Hz 上是 2.5 倍，会出现 3:2 抖动。

---

## 六、集成与编译

### 6.1 Java 服务

```bash
source build/envsetup.sh
lunch <product>-userdebug
mmm frameworks/base/packages/RefreshRateDemo
```

`Android.bp` 需要 `platform_apis: true` 与 `certificate: "platform"`，因为要写 `Settings.System` 的受保护键。

### 6.2 SF 补丁

```bash
mmm frameworks/native/services/surfaceflinger
adb root && adb remount
adb push out/target/product/<device>/system/bin/surfaceflinger /system/bin/surfaceflinger
adb shell stop surfaceflinger && adb shell start surfaceflinger
```

### 6.3 属性、权限与默认值

```bash
# 场景策略开关
adb shell setprop persist.sys.sf.demo.framerate_policy true

# 硬闸门（验证用），0 为关闭
adb shell setprop persist.sys.sf.demo.force_refresh_rate 120
adb shell setprop persist.sys.sf.demo.force_refresh_rate 0
```

### 6.4 权限说明
`Settings.System.MIN_REFRESH_RATE` / `PEAK_REFRESH_RATE` 在 `Settings.java` 行 4523、4532 定义。普通 App 写会被拒绝；系统服务需要 `WRITE_SETTINGS`，或走 `putFloatForUser` 并持有 `MODIFY_PHONE_STATE` 级权限。

## 七、验证方法

### 7.1 命令清单

```bash
# 1. 看当前激活模式与策略范围
adb shell dumpsys SurfaceFlinger | grep -E "activeModeId|displayManagerPolicy|displayModes"

# 2. 看 Settings 是否写入
adb shell settings get system min_refresh_rate
adb shell settings get system peak_refresh_rate

# 3. 看各帧率累计运行时间
adb shell dumpsys SurfaceFlinger | grep -A8 -i "Refresh rate"

# 4. 看硬闸门是否生效
adb logcat -s SurfaceFlinger | grep -i "force refresh rate"

# 5. 看帧间隔
adb shell dumpsys SurfaceFlinger --latency "<主层名>"

# 6. 抓切频时序
adb shell atrace -t 5 -b 8192 sched gfx view freq --async_start
adb shell atrace --async_stop > /data/local/tmp/fps.trace
```

### 7.2 预期现象

| 操作 | 预期 |
|---|---|
| `HIGH` 场景 | `displayManagerPolicy` 的 primary range 变成 `[120,120]`，`activeModeId` 指向 120Hz 模式 |
| `POWER_SAVE` | range `[60,60]`，`activeModeId` 指向 60Hz |
| 手指滑动 | atrace 出现 `TouchBoost`，1-2 帧内升到最高 |
| 静止 2s | 出现 `Idle`，降到最低 |
| 视频 24fps | 若 override 生效，该 UID 呈现 24，面板不必降到 24 |
| 硬闸门 120 | 任何场景都保持 120，包括 idle 与触摸 |

### 7.3 数据口径

- **当前帧率**：`activeModeId` 只是 SF 内部 id，必须对照 `displayModes` 列表里的 `fps` 字段，不能直接当 Hz。
- **驻留时间**：`Refresh rate` 统计是「秒」，按帧率分桶；用它算「高刷占比」比瞬时采样可靠。
- **掉帧**：`--latency` 的 present 间隔 > 1.5 个周期记一次；连续 2 次算卡顿。
- **切频次数**：统计 `activeModeId` 变化次数，或 atrace 里 `setActiveConfigWithConstraints` 的调用数。
- **帧预算**：atrace 中 `composite` 的 slice 时长，120Hz 下 P95 应 < 7.33ms。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 设置 120 但仍是 60 | 低电/温度投票优先级更高 | `dumpsys SurfaceFlinger` 看 policy；`dumpsys power` 看低电 | 接受保护，或产品明确要求时用硬闸门 |
| `activeModeId` 变了但画面没变 | HWC 切换失败或面板未响应 | 看 `initiateModeChange failed` 与 HWC 日志 | 检查面板模式表与 HWC 实现 |
| 切频闪一下 | 走了 seamed 切换 | atrace 看 `setActiveConfigWithConstraints` 返回的 timeline | 要求面板支持 seamless，或限制切换频率 |
| 静止不降频 | 有层一直投 Max/Explicit | `dumpsys SurfaceFlinger` 看层投票；`LayerHistory` 日志 | 修 App 的 `setFrameRate`，或加 idle 策略 |
| 视频 24fps 抖动 | 面板 60Hz 上 3:2 pulldown | 对比 PTS 与 present 时间 | 切 120Hz 或用 per-UID override |
| 硬闸门不生效 | 属性没读到/拼写错 | `logcat` 看 `force refresh rate` 日志 | 确认属性名，确认 patch 在 `getBestRefreshRateLocked` 内 |

---

## 九、风险与回退

### 9.1 风险

1. **绕过温度保护**：硬闸门在评分之前返回，皮温 10 级投票失效，长时间高刷可能触发降亮度甚至关机保护。
2. **切频过于频繁**：场景策略频繁写 Settings 会导致 DMD 反复重算，面板来不及稳定。必须去重 + 滞后。
3. **seamed 切换黑屏**：低端面板不支持 seamless，强制高刷会在每次切换时闪。
4. **视频功耗上升**：24fps 内容在 120Hz 面板上重复 5 次，显示链路功耗高于 24Hz 模式，但体验更稳。产品要权衡。
5. **多屏策略冲突**：Settings 是全局的，车机三屏可能想要不同档位；此时应改用 per-display policy。

### 9.2 回退

```bash
# 一级：关场景策略，恢复默认峰谷
adb shell setprop persist.sys.sf.demo.framerate_policy false
adb shell settings put system min_refresh_rate 0
adb shell settings put system peak_refresh_rate 120

# 二级：关硬闸门
adb shell setprop persist.sys.sf.demo.force_refresh_rate 0

# 三级：恢复原生 surfaceflinger
adb push <orig>/surfaceflinger /system/bin/surfaceflinger
adb reboot
```

回退验收：`dumpsys SurfaceFlinger` 的 policy 回到产品默认，`activeModeId` 随内容正常变化，温度/低电保护恢复。
## 十、延伸问答

### Q1. 刷新率决策的完整链路是什么？谁提需求、谁仲裁、谁下发？

**考点**：四级流水线。

**答案**：

- **提需求**：App 走 `Surface.setFrameRate` 或 `SurfaceControl.Transaction.setFrameRate`（`SurfaceControl.java` 行 3654），落到 `Layer::setFrameRate`（`Layer.cpp` 行 1266），再 `recordLayerHistory`（行 1397）；系统走 Settings 的 `MIN/PEAK_REFRESH_RATE`，由 `DisplayModeDirector` 投票（行 1264-1284）。
- **划范围**：DMD 产出 `DesiredDisplayModeSpecs`，经 `SurfaceControl.setDesiredDisplayModeSpecs`（行 2184）到 SF，变成 `RefreshRateConfigs::Policy`（`SurfaceFlinger.cpp` 行 8278-8292）。
- **仲裁**：`Scheduler::chooseRefreshRateForContent`（`Scheduler.cpp` 行 568）→ `LayerHistory::summarize`（行 155）→ `getBestRefreshRate`（`RefreshRateConfigs.cpp` 行 309），按触摸、idle、NoVote、Min、评分六级阶梯选模式。
- **下发**：`setActiveModeInHwcIfNeeded`（`SurfaceFlinger.cpp` 行 1443）→ `DisplayDevice::initiateModeChange`（行 205）→ `HWComposer::setActiveModeWithConstraints`（行 603）→ HWC `setActiveConfigWithConstraints`（行 611），失败回退 `setActiveConfig`（`HWC2.cpp` 行 446）。

### Q2. 120Hz 的帧预算是多少？为什么高刷更容易 jank？

**考点**：周期与相位。

**答案**：

- 周期 = 1/120 = 8.333ms。SF 的 `sfWorkDuration = period - sfOffset`，默认 `sfOffset = 1ms`，所以 SF 只有 7.333ms 完成合成（`VsyncConfiguration.cpp` 行 178-190、126-127）。
- App 的 `appWorkDuration = period + sfOffset - appOffset`，高刷默认 appOffset 2ms，得 15.667ms，跨两个周期。
- 60Hz 下 SF 有 15.667ms，是 120Hz 的两倍多；同样的 GC/锁抖动，在 120Hz 下更容易超时。
- 相位不是固定值：`constructOffsets` 以 15ms 为界区分高低刷（行 172-177），切频后必须 `updatePhaseConfiguration`，否则 SF 会在错误时间醒来。

### Q3. 全局强制高刷与按场景调度，如何取舍？

**考点**：产品策略与系统保护。

**答案**：

- 全局强制（Settings min=peak=120，或硬闸门）体验最稳，但功耗/发热最高，且会绕过温度与低电保护。
- 按场景调度（自适应 + 触摸 boost + idle 降频）能在阅读/视频场景省电，但切频可能闪烁，且需要 App 正确投票。
- 推荐：默认自适应；游戏/导航等场景通过 per-UID override 或 `HIGH` 策略；保留温度/低电优先级。
- 硬闸门只用于验证与应急，不参与线上。

### Q4. `FrameRateOverride` 和 `DisplayMode` 有什么区别？

**考点**：呈现帧率与面板刷新率。

**答案**：

- `DisplayMode` 是面板配置，决定物理刷新率，走 HWC `setActiveConfigWithConstraints`。
- `FrameRateOverride` 是「某 UID 的层按多少帧率呈现」，存在 `FrameRateOverrideMappings` 的三张表里（`FrameRateOverrideMappings.cpp` 行 27/34/45），不改变面板模式。
- 视频 24fps 在 120Hz 面板上，可以「面板 120 + override 24」，靠重复帧匹配；也可以「面板 24」，但 UI 会卡。
- 优先级：backdoor > GameManager > content（行 22-52）。
- 加分项：override 通过 `SurfaceFlinger::setOverrideFrameRate`（行 8452）或 transaction code 1039（行 7240）设置。

### Q5. 切频闪烁的根因是什么？如何规避？

**考点**：seamless 与 seamed。

**答案**：

- `initiateModeChange` 里 `seamlessRequired = false`（`SurfaceFlinger.cpp` 行 1520），HWC 可以选择 seamed 切换，面板会黑一下。
- 面板是否支持 seamless 由 HWC/驱动决定；SF 只能请求，不能保证。
- 规避：优先在同一 mode group 内切换（`allowGroupSwitching=false`），减少非 seamless 切换；对切换频率做滞后；视频起播用 `CHANGE_FRAME_RATE_ONLY_IF_SEAMLESS`。
- 如果必须强制高刷且面板不支持 seamless，接受一次黑屏，或让面板常驻高刷不切。
- 加分项：`Policy::allowGroupSwitching` 在 `RefreshRateConfigs.h` 行 72，DMD 的 `SWITCHING_TYPE_*` 决定它。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
