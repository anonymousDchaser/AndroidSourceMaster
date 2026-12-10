# Demo 05：灭屏省电（PowerMode 全链路 + 合成闸门，深度版）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应：`sf/07_customization/SurfaceFlinger深度定制实战.md` 案例 8「灭屏省电」
> 落地方式：`frameworks/native/services/surfaceflinger` C++ 补丁，属性开关 `persist.sys.sf.demo.screenoff_skip_*`
> 源码基线：Android 13 / TP1A（MTK 定制分支）；所有行号均在本基线 `~/aosp` 上亲自核对
> 一句话：**原生灭屏已经停了合成与 HWC 输出，补丁要补的是「残余唤醒与空转」，不是「从零跳过合成」。**

---

## 一、场景与需求

### 1.1 为什么灭屏省电在车机和手机上是两个问题

**手机侧**

- 用户按电源键灭屏，期望待机电流降到 mA 级。若 SF 仍以 60/120Hz 空转，CPU 小核被反复唤醒，待机功耗会从 5mA 抬到 20mA 以上。
- 指纹/人脸解锁要求「抬腕即亮」，亮屏首帧必须在 100ms 内出现，不能为了省电把恢复路径做废。
- AOD（息屏显示）不是灭屏：面板低亮、低频刷新，SF 仍要合成时间/通知图标。

**车机 / DVR 侧**

- 车机「熄屏」后 MCU 仍在线，SoC 进入低功耗；但倒车影像、DVR 停车监控要求 100-300ms 内出图。
- DVR 记录仪在停车监控模式下关闭预览屏，但仍要录像，SF 不能把 encoder 的 virtual display 一起停掉。
- 仪表在夜间模式下「变暗但不灭」，对应 `DOZE` 而不是 `OFF`，误判会直接黑屏。

### 1.2 痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 灭屏后 SF 仍占 CPU | `top` 看到 surfaceflinger 1%-5% | 事务提交仍触发 commit，composite 空转 |
| 亮屏首帧白/黑 | 解锁后先闪一下再出画面 | 灭屏期间几何脏未清，或恢复时没强制一帧 |
| 黑屏但有背光 | 屏幕黑、背光可见、触摸无反应 | 只跳过了合成，没关 HWC/背光，或把 DOZE 当 OFF |
| AOD 被误杀 | 息屏显示不亮 | 用「vsync 关闭」判断灭屏，误伤 DOZE_SUSPEND |
| 投屏/录屏黑屏 | 灭屏后录制全黑 | 把 virtual display 一起跳过 |
| 回退困难 | 线上黑屏无法远程恢复 | 补丁没有属性开关 |

### 1.3 验收指标（可量化）

| 指标 | 目标 | 测量口径 |
|---|---|---|
| 灭屏后 SF 主线程唤醒 | ≤ 2 次/分钟（仅异常事务） | `atrace` 统计 `onMessageRefresh` |
| 灭屏 10 分钟 SF CPU time | ≤ 50ms | `/proc/<pid>/stat` 的 utime+stime 差值 |
| 亮屏首帧延迟 | ≤ 100ms（120Hz 下 ≤ 12 帧） | 电源键到 `present` 的 atrace 时间差 |
| 待机电流 | 相比基线下降 ≥ 30% | 电流计 / `dumpsys battery` 粗测 |
| AOD 可用 | 息屏显示正常刷新 | 目视 + `dumpsys SurfaceFlinger` 的 `powerMode=DOZE` |
| 录屏可用 | 灭屏时 virtual display 仍出帧 | `screenrecord` 文件非全黑 |

---

## 二、AOSP 原生实现全景

### 2.1 电源模式的全链路

```mermaid
graph TD
    PWR["PowerManagerService"] --> DPC["DisplayPowerController"]
    DPC --> DMS["DisplayManagerService"]
    DMS --> LDA["LocalDisplayAdapter setDisplayState"]
    LDA --> MAP["getPowerModeForState 映射"]
    MAP --> SC["SurfaceControl setDisplayPowerMode"]
    SC -->|Binder| SF["SurfaceFlinger setPowerMode"]
    SF --> INT["setPowerModeInternal"]
    INT --> DD["DisplayDevice setPowerMode"]
    INT --> HWC["HWComposer setPowerMode"]
    HWC --> PANEL["HWC 面板电源"]
    DD --> CE["CompositionEngine isEnabled 置 false"]
```

先记住三个分层事实：

1. **Java 侧只做状态映射**：`Display.STATE_*` → `SurfaceControl.POWER_MODE_*`，不做任何合成决策。
2. **SF 侧是状态机**：`ON / DOZE / DOZE_SUSPEND / OFF` 四个分支各自处理 vsync、调度优先级、HWC 调用。
3. **合成开关挂在 DisplayDevice 上**：`setPowerMode` 里同时更新 `mPowerMode` 与 `CompositionDisplay::setCompositionEnabled`，这是「原生已经停合成」的证据。

### 2.2 Java 侧：Display 状态如何变成 PowerMode

```java
// frameworks/base/services/core/java/com/android/server/display/LocalDisplayAdapter.java 行 174-187
    static int getPowerModeForState(int state) {
        switch (state) {
            case Display.STATE_OFF:
                return SurfaceControl.POWER_MODE_OFF;
            case Display.STATE_DOZE:
                return SurfaceControl.POWER_MODE_DOZE;
            case Display.STATE_DOZE_SUSPEND:
                return SurfaceControl.POWER_MODE_DOZE_SUSPEND;
            case Display.STATE_ON_SUSPEND:
                return SurfaceControl.POWER_MODE_ON_SUSPEND;
            default:
                return SurfaceControl.POWER_MODE_NORMAL;
        }
    }
```

讲解：

- `STATE_OFF` 才是 `POWER_MODE_OFF`。`STATE_DOZE` / `STATE_DOZE_SUSPEND` 是 AOD 的两个档位，**不是灭屏**。这是「AOD 被误杀」的第一层根因。
- `STATE_ON_SUSPEND` 映射到 `POWER_MODE_ON_SUSPEND`，表示「面板还亮但系统准备挂起」，常见于折叠屏合盖动画。它也不该走 OFF 的跳过逻辑。
- 映射表是穷举的，没有「未知状态」兜底到 OFF，默认落到 NORMAL。所以厂商新增状态时必须同步改这里，否则 SF 收到未知值会走 `ALOGE` 分支（`SurfaceFlinger.cpp` 行 6033-6034）。

下发点在同一文件的 `setDisplayState` 里：行 819 先 `getPowerModeForState`，行 824 调 `mSurfaceControlProxy.setDisplayPowerMode(token, mode)`，行 825 打 `Trace.traceCounter` 方便 systrace 对齐。

`setDisplayPowerMode` 最终落到 `SurfaceControl.java` 行 2026 的 `nativeSetDisplayPowerMode`，再 Binder 到 SF。整条 Java 链路没有重试，HWC 失败只会在 native 打日志，这一点在排错时要记住。

### 2.3 SF 侧：setPowerModeInternal 的四个分支

入口很薄：`setPowerMode`（`SurfaceFlinger.cpp` 行 6046-6062）把工作 schedule 到 Scheduler 线程，取 display 后调 `setPowerModeInternal`，最后 `future.wait()` 同步等待。三个细节：

- **virtual display 直接拒绝**（行 5910-5913）。这解释了为什么「灭屏后录屏还应该有画面」：录屏走 virtual display，电源模式不该作用在它身上。反过来说，如果你的补丁按「全局灭屏」粗暴跳过，就会把录屏一起弄黑。
- `future.wait()` 是同步等待。调用方（Binder 线程）会阻塞到状态机跑完，所以灭屏/亮屏的时序是确定的。
- `getPowerMode()` 的权威状态在 `DisplayDevice`，**不在 SurfaceFlinger 成员变量**。本基线 `SurfaceFlinger.cpp` / `SurfaceFlinger.h` 中不存在 `mPowerMode` 字段（已用 grep 确认无结果），旧文里的 `mPowerMode` 写法在本基线不可编译。

真正的状态机在 `setPowerModeInternal`。ON 恢复分支的关键顺序是：行 5936 先 `display->setPowerMode(mode)`，行 5942 判 `currentMode == OFF`，行 5945 在需要时 `onActiveDisplayChangedLocked`，行 5952/5955 分别 `setSchedAttr(true)` 与 `setSchedFifo(true)`。

为什么先 `display->setPowerMode(mode)` 再处理调度？因为 `DisplayDevice::setPowerMode` 会立刻把 `CompositionDisplay` 的 `isEnabled` 置 true，后续 `scheduleComposite` 进入的合成路径才是「可用」状态。顺序反了会出现「先调度、后被禁用」的竞态。

继续看 OFF 分支，这是省电的主战场：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 5997-6016
        if (isDisplayActiveLocked(display) && currentMode != hal::PowerMode::DOZE_SUSPEND) {
            mScheduler->disableHardwareVsync(true);
            mScheduler->onScreenReleased(mAppConnectionHandle);
#ifdef MTK_SF_WATCHDOG_SUPPORT
            SFWatchDogAPILoader::getInstance().setSuspend();
#endif
#if ((defined MTK_SF_CPU_POLICY) || (defined MTK_SF_CPU_POLICY_FOR_LEGACY))
            if (mSfCpuPolicy) {
                if (!dp) {
                    mSfCpuPolicy->notifyPowerSuspend(true);
                }
            }
#endif
        }

        // Make sure HWVsync is disabled before turning off the display
        setHWCVsyncEnabled(displayId, hal::Vsync::DISABLE);

        getHwComposer().setPowerMode(displayId, mode);
        mVisibleRegionsDirty = true;
        // from this point on, SF will stop drawing on this display
```

这段代码已经完成了四件事：

1. `disableHardwareVsync(true)`：停硬件 vsync 采样，VSyncDispatch 不再周期性唤醒 SF。
2. `onScreenReleased`：把 app 连接从 Scheduler 的屏幕状态里摘掉。
3. `setHWCVsyncEnabled(DISABLE)`：显式告诉 HWC 关 vsync，避免面板仍发 vsync 中断。
4. `getHwComposer().setPowerMode(OFF)`：HWC 下发面板电源，最终关掉 panel。

最后一行注释「from this point on, SF will stop drawing on this display」是官方对「原生已停画」的明示。**所以旧文说“灭屏后 SF 仍每帧合成”在本基线是不准确的**；真正残留的是 commit、事务处理、以及 App 继续 post buffer 导致的空转。

把这条链路固定成时序：

```mermaid
sequenceDiagram
    participant PWR as PowerManagerService
    participant DPC as DisplayPowerController
    participant DMS as DisplayManagerService
    participant LDA as LocalDisplayAdapter
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    PWR->>DPC: 灭屏请求
    DPC->>DMS: 请求 STATE_OFF
    DMS->>LDA: setDisplayState
    LDA->>LDA: getPowerModeForState
    LDA->>SF: setDisplayPowerMode
    SF->>SF: setPowerModeInternal
    SF->>HWC: setPowerMode OFF
    HWC-->>SF: 关闭面板与 vsync
    SF->>SF: 置脏并停调度
```

### 2.4 合成为什么真的会停：DisplayDevice 与 CompositionEngine 的双保险

```cpp
// frameworks/native/services/surfaceflinger/DisplayDevice.cpp 行 176-189
void DisplayDevice::setPowerMode(hal::PowerMode mode) {
    mPowerMode = mode;
    getCompositionDisplay()->setCompositionEnabled(mPowerMode != hal::PowerMode::OFF);
}

void DisplayDevice::enableLayerCaching(bool enable) {
    getCompositionDisplay()->setLayerCachingEnabled(enable);
}

hal::PowerMode DisplayDevice::getPowerMode() const {
    return mPowerMode;
}

bool DisplayDevice::isPoweredOn() const {
    return mPowerMode != hal::PowerMode::OFF;
}
```

`setCompositionEnabled(false)` 只是置一个 `OutputCompositionState::isEnabled`。CompositionEngine 在多个入口检查它：

- `Output::updateCompositionState` 行 763：`if (!getState().isEnabled) return;`
- `Output::planComposition` 行 783、`writeCompositionState` 行 797：同样直接返回。
- `Output::prepareFrame` 行 1050、`finishFrame` 行 1146、`postFramebuffer` 行 1616：全部早退。

这意味着 OFF 显示在 `mCompositionEngine->present(refreshArgs)` 里几乎不干活：不选合成策略、不写 HWC layer、不 flip framebuffer。这是「原生已省电」的第二层证据。

但注意：**早退不等于零成本**。`composite` 仍会遍历所有 display、组装 `CompositionRefreshArgs`、遍历 layer 树（`SurfaceFlinger.cpp` 行 2641-2676），然后对每个 output 调一次 `present`。这些是 O(层数) 的工作，层多时仍可观。

### 2.5 帧循环：谁在灭屏后叫醒 SF

本基线没有 `onMessageRefresh` 这个 AOSP 旧名，帧循环在 `Scheduler/MessageQueue`：

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/MessageQueue.cpp 行 39-63
void MessageQueue::Handler::dispatchFrame(int64_t vsyncId, nsecs_t expectedVsyncTime) {
    if (!mFramePending.exchange(true)) {
        mVsyncId = vsyncId;
        mExpectedVsyncTime = expectedVsyncTime;
        mQueue.mLooper->sendMessage(this, Message());
    }
}

bool MessageQueue::Handler::isFramePending() const {
    return mFramePending.load();
}

void MessageQueue::Handler::handleMessage(const Message&) {
    mFramePending.store(false);

    const nsecs_t frameTime = systemTime();
    auto& compositor = mQueue.mCompositor;
    if (!compositor.commit(frameTime, mVsyncId, mExpectedVsyncTime)) {
        return;
    }

    compositor.composite(frameTime, mVsyncId);
    compositor.sample();
}
```

链路是 `dispatchFrame → handleMessage → commit → composite`。关键点：

- `dispatchFrame` 有 `mFramePending.exchange(true)` 去重，同一 vsync 内多次请求只入队一次。
- 灭屏后硬件 vsync 被关，正常不会再有 `dispatchFrame`；但 **App 提交 buffer/transaction 会走 `scheduleComposite` → `scheduleCommit` → `scheduleFrame`**，仍可能主动排一帧。
- `commit` 返回 false 时直接 return，不进入 composite。这给了我们一个「比 composite 更早」的闸门位置，但风险也更大（事务可能不落地），后文会对比。

`SurfaceFlinger::composite` 的入口在行 2630，末尾在行 2727 调 `mCompositionEngine->present(refreshArgs)`。灭屏时 present 内部早退，但函数本身仍执行。

### 2.6 HWC 侧：OFF 与 DOZE 的差别

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 558-590
    if (mode == hal::PowerMode::OFF) {
        setVsyncEnabled(displayId, hal::Vsync::DISABLE);
    }

    const auto& displayData = mDisplayData[displayId];
    auto& hwcDisplay = displayData.hwcDisplay;
    switch (mode) {
        case hal::PowerMode::OFF:
        case hal::PowerMode::ON:
            ALOGV("setPowerMode: Calling HWC %s", to_string(mode).c_str());
            {
                auto error = hwcDisplay->setPowerMode(mode);
                if (error != hal::Error::NONE) {
                    LOG_HWC_ERROR(("setPowerMode(" + to_string(mode) + ")").c_str(), error,
                                  displayId);
                }
            }
            break;
        case hal::PowerMode::DOZE:
        case hal::PowerMode::DOZE_SUSPEND:
            ALOGV("setPowerMode: Calling HWC %s", to_string(mode).c_str());
            {
                bool supportsDoze = false;
                auto error = hwcDisplay->supportsDoze(&supportsDoze);
                if (error != hal::Error::NONE) {
                    LOG_HWC_ERROR("supportsDoze", error, displayId);
                }

                if (!supportsDoze) {
                    mode = hal::PowerMode::ON;
                }

                error = hwcDisplay->setPowerMode(mode);
```

三个必须记住的行为：

1. **OFF 之前强制关 vsync**，这是 HWC 层的双保险，不依赖 SF 侧的 `setHWCVsyncEnabled`。
2. **DOZE 需要面板支持**。`supportsDoze` 为 false 时降级成 `ON`，即「AOD 不可用时保持亮屏」。所以看到 `powerMode=DOZE` 但面板仍亮，不一定是 bug。
3. **HWC 失败只打日志**。`LOG_HWC_ERROR` 不会把错误返回给 Java，也不会重试。若面板已断电但 HWC 仍认为 ON，就会出现「黑屏但有背光」的硬件层错配。

### 2.7 状态机与代价

```mermaid
stateDiagram-v2
    ON --> DOZE: 超时进入 AOD
    DOZE --> ON: 触摸或通知
    DOZE --> DOZE_SUSPEND: 进一步降频
    DOZE_SUSPEND --> DOZE: 轻触唤醒
    ON --> OFF: 电源键灭屏
    DOZE --> OFF: 超时灭屏
    OFF --> ON: 亮屏
    note right of OFF: 停 vsync 与合成
    note right of DOZE: 仍需合成 AOD
```

一次「灭屏但仍被 App 叫醒」的成本可以粗算：

- `commit` 要遍历事务队列、应用 layer 状态、可能触发 `computeBounds`：0.2-1ms。
- `composite` 组装 refreshArgs、遍历所有层：0.1-0.5ms。
- `present` 对 OFF 输出全早退：接近 0，但函数调用与锁仍在。
- 若 App 以 60Hz post buffer，10 分钟 = 36,000 次，每次 1ms 就是 36 秒 CPU。**这就是补丁的真实收益区间。**

---

## 三、原生能力边界

### 3.1 原生已经做到的

| 能力 | 源码依据 |
|---|---|
| 灭屏停硬件 vsync | `SurfaceFlinger.cpp` 行 5998 `disableHardwareVsync` |
| 灭屏关 HWC vsync | 行 6013 `setHWCVsyncEnabled(DISABLE)` |
| 灭屏关面板电源 | 行 6015 `getHwComposer().setPowerMode` |
| 灭屏禁合成 | `DisplayDevice.cpp` 行 177 + `Output.cpp` 行 763/783/797/1050/1146/1616 |
| 亮屏强制一帧 | `SurfaceFlinger.cpp` 行 5973-5975 |
| DOZE 与 OFF 分流 | 行 6018-6033 |

### 3.2 原生做不到的

1. **阻止 App 继续 post buffer 导致 commit 唤醒。** `scheduleComposite` 不判断屏幕状态（行 2137-2140），App 的 `queueBuffer` 仍会触发一帧。
2. **保证背光关闭。** 背光在 `LightService` / kernel，SF 只控制面板电源与合成。HWC `setPowerMode(OFF)` 失败时，SF 不会去关背光，于是「黑屏有背光」。
3. **区分“灭屏”与“AOD 低频”。** 原生只按 `PowerMode` 分流，不看 vsync 是否关闭；用 vsync 状态做判断会误伤 `DOZE_SUSPEND`（该状态也关 vsync，但合成仍启用，行 6025-6030）。
4. **处理 virtual display。** `setPowerMode` 直接拒绝 virtual display（行 5910-5913），所以录屏/投屏不会被灭屏影响；反过来，补丁也不能拿「全局灭屏」去停 virtual display。
5. **替代 PowerManager 的 wakelock 策略。** SF 只响应电源模式，不决定何时灭屏。

### 3.3 为什么这样设计

- **电源状态放在 DisplayDevice 而不是 SF 单例**：多屏产品每块屏可以独立 ON/OFF，SF 只做编排。
- **合成开关放在 CompositionEngine**：GPU/DPU 两条路径都要能独立早退，避免「HWC 关了但 GPU 还在画」。
- **DOZE 仍保留合成**：AOD 内容会变（时间、通知），必须能画；只是刷新率降到 1-30Hz，由 `RefreshRateConfigs` 控制。

---

## 四、定制方案设计与选型

### 4.1 四个候选闸门

| 方案 | 闸门位置 | 省电收益 | 风险 | 可回退 |
|---|---|---|---|---|
| A 只在 composite 入口 return | `SurfaceFlinger.cpp` 行 2630 | 中（省 present 组装） | 低 | 易 |
| B A + 抑制 scheduleComposite | 行 2137 | 高（省 commit 唤醒） | 中（事务延迟） | 易 |
| C 在 commit 入口 return false | 行 2343 | 高 | 高（事务不落地） | 难 |
| D 停 MessageQueue 调度 | `MessageQueue.cpp` | 最高 | 高（恢复复杂） | 难 |

### 4.2 选型结论

选 **B，但拆成两个独立开关**：

- `persist.sys.sf.demo.screenoff_skip_compose` 默认 **true**：只跳过 composite，安全。
- `persist.sys.sf.demo.screenoff_skip_schedule` 默认 **false**：抑制调度，收益大但可能延迟事务，默认不开。

理由：

1. 原生已经停了 80% 的活，补丁没必要碰 `commit`（方案 C 会让 pending transaction 在灭屏期间堆积，亮屏时一次性爆量）。
2. `scheduleComposite` 的抑制必须可关，因为车机可能有「灭屏但后台升级 UI」的场景，需要事务继续落地。
3. 两个开关独立，线上可以先只开安全的一半，观察一周再开第二个。

### 4.3 架构与影响面

```mermaid
graph TD
    APP["App queueBuffer"] --> SCH["scheduleComposite"]
    SCH -->|开关二 默认关| GATE2["全屏 OFF 检查"]
    GATE2 -->|跳过| DROP["不排帧"]
    GATE2 -->|放行| COMMIT["commit"]
    COMMIT --> COMP["composite"]
    COMP -->|开关一 默认开| GATE1["全屏 OFF 检查"]
    GATE1 -->|跳过| RET["直接返回"]
    GATE1 -->|放行| PRESENT["CompositionEngine present"]
    PRESENT --> HWC["HWC"]
```

| 模块 | 影响 | 注意 |
|---|---|---|
| SF 主线程 | 少一次 present 组装 | 不能影响 ON 恢复 |
| Scheduler | 少一次 commit 调度 | 事务延迟需可接受 |
| HWC | 无新增调用 | OFF 时本就不该 present |
| 多屏 | 必须「所有物理屏都 OFF」才跳过 | 一屏亮一屏灭不能跳 |
| VirtualDisplay | 存在则永不跳过 | 录屏/投屏保护 |

---

## 五、完整实现

### 5.1 头文件改动

```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.h
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.h
@@ private:
+    // 厂商定制：灭屏省电开关，属性可回退
+    // 默认值：只开安全闸门，schedule 关闭以便灰度
+    bool mSkipCompositeWhenOff = true;
+    bool mSkipScheduleWhenOff = false;
+
+    // 所有物理显示是否都已 OFF；存在 virtual display 时返回 false
+    bool isAllPhysicalDisplaysOffLocked() const;
```

放在 `SurfaceFlinger.h` 的 private 成员区即可，不需要新 include：`hal::PowerMode` 与 `DisplayDevice` 已在前文使用。

### 5.2 构造函数读取属性

```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
@@ 行 449 之后 mIsUserBuild 之后 @@
     property_get("ro.build.type", value, "user");
     mIsUserBuild = strcmp(value, "user") == 0;
+
+    // 厂商定制：灭屏省电，默认只开安全的一半
+    mSkipCompositeWhenOff =
+            base::GetBoolProperty("persist.sys.sf.demo.screenoff_skip_compose", true);
+    mSkipScheduleWhenOff =
+            base::GetBoolProperty("persist.sys.sf.demo.screenoff_skip_schedule", false);
+    ALOGI("screenoff skip: compose=%d schedule=%d",
+          mSkipCompositeWhenOff, mSkipScheduleWhenOff);
```

放在构造函数而不是 `init`，是为了保证第一帧之前开关就生效；`base::GetBoolProperty` 已在同文件大量使用，无需新增头文件。

### 5.3 全屏 OFF 判定

```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
@@ 行 6046 setPowerMode 之前 @@
+bool SurfaceFlinger::isAllPhysicalDisplaysOffLocked() const {
+    bool hasPhysical = false;
+    for (const auto& entry : mDisplays) {
+        const auto& display = entry.second;
+        // 录屏/投屏还在用 virtual display，绝不能跳过
+        if (display->isVirtual()) {
+            return false;
+        }
+        hasPhysical = true;
+        if (display->getPowerMode() != hal::PowerMode::OFF) {
+            return false;
+        }
+    }
+    // 没有任何物理屏时不要跳，避免开机早期误判
+    return hasPhysical;
+}
```

这个函数必须在持有 `mStateLock` 时调用，命名带 `Locked` 是提醒。`mDisplays` 的遍历在 `composite` 里已有先例（行 2642），不是新访问模式。

### 5.4 闸门一：composite 入口

```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
@@ 行 2630 void SurfaceFlinger::composite @@
 void SurfaceFlinger::composite(nsecs_t frameTime, int64_t vsyncId)
         FTL_FAKE_GUARD(kMainThreadContext) {
+    if (mSkipCompositeWhenOff &&
+        FTL_FAKE_GUARD(mStateLock, isAllPhysicalDisplaysOffLocked())) {
+        ATRACE_NAME("skip composite screen off");
+        return;
+    }
 #ifdef MTK_SF_WATCHDOG_SUPPORT
     SFAutoWDT _wdt(base::StringPrintf("[%s] ", __func__));
 #endif
```

为什么放在 `ATRACE` 之前？因为省电场景下不希望每个 vsync 都产生一条 trace，避免 trace buffer 被无效事件刷满。代价是抓 trace 时看不到这帧，需要临时把开关关掉复现。

**不能省掉 `commit`**：事务的状态迁移（layer 创建/销毁、buffer latch）都在 commit 里完成。composite 只是「画」，不画不影响状态一致性。

### 5.5 闸门二：scheduleComposite

```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
@@ 行 2137 void SurfaceFlinger::scheduleComposite @@
 void SurfaceFlinger::scheduleComposite(FrameHint hint) {
+    if (mSkipScheduleWhenOff) {
+        Mutex::Autolock _l(mStateLock);
+        if (isAllPhysicalDisplaysOffLocked()) {
+            return;
+        }
+    }
     mMustComposite = true;
     scheduleCommit(hint);
 }
```

风险与对策：

- `scheduleComposite` 会在持锁/不持锁的多种上下文被调用，`android::Mutex` 可重入，所以这里再取一次 `mStateLock` 不会自锁。但如果你把它改成 `std::mutex`，立刻死锁。
- 跳过时**不设置** `mMustComposite`。亮屏路径在 `setPowerModeInternal` 里已经把 `mVisibleRegionsDirty = true` 并调用 `scheduleComposite(FrameHint::kActive)`（行 5973-5975），所以恢复不依赖这个标志。
- 若灭屏期间有必须落地的事务（如 layer 销毁），会延迟到亮屏。若产品不能接受，保持默认 false。

### 5.6 亮屏恢复：不需要新增代码

这是本补丁最重要的「减法」。看 ON 分支已有的三行：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 5958-5975
        getHwComposer().setPowerMode(displayId, mode);
        if (isDisplayActiveLocked(display) && mode != hal::PowerMode::DOZE_SUSPEND) {
            setHWCVsyncEnabled(displayId, mHWCVsyncPendingState);
            mScheduler->onScreenAcquired(mAppConnectionHandle);
            mScheduler->resyncToHardwareVsync(true, refreshRate);
#ifdef MTK_SF_WATCHDOG_SUPPORT
            SFWatchDogAPILoader::getInstance().setResume();
#endif
#if ((defined MTK_SF_CPU_POLICY) || (defined MTK_SF_CPU_POLICY_FOR_LEGACY))
            if (mSfCpuPolicy) {
                mSfCpuPolicy->notifyPowerSuspend(false);
            }
#endif
        }

        mVisibleRegionsDirty = true;
        mHasPoweredOff = true;
        scheduleComposite(FrameHint::kActive);
```

- `mVisibleRegionsDirty = true` 保证下一帧重算所有 output 几何。
- `mHasPoweredOff` 供后续 `postComposition` 判断是否需要重新校准。
- `scheduleComposite(kActive)` 用最高优先级排帧，绕过我们闸门二（此时 display 已经不是 OFF）。

所以**不要**再额外加 `mTransactionNeeded = true` 或手写 `requestNextFrameLocked`——本基线没有这些字段/方法，旧文的写法会编译失败。

### 5.7 属性默认值与线上策略

```bash
# 只开安全闸门（推荐）
adb shell setprop persist.sys.sf.demo.screenoff_skip_compose true
adb shell setprop persist.sys.sf.demo.screenoff_skip_schedule false

# 激进省电（车机停车监控可试）
adb shell setprop persist.sys.sf.demo.screenoff_skip_schedule true

# 完全回退
adb shell setprop persist.sys.sf.demo.screenoff_skip_compose false
adb shell setprop persist.sys.sf.demo.screenoff_skip_schedule false
```

---

## 六、集成与编译

### 6.1 单模块编译

```bash
source build/envsetup.sh
lunch <product>-userdebug
mmm frameworks/native/services/surfaceflinger
```

### 6.2 推包与重启

```bash
adb root
adb remount
adb push out/target/product/<device>/system/bin/surfaceflinger /system/bin/surfaceflinger
adb shell chmod 755 /system/bin/surfaceflinger
adb shell stop surfaceflinger
adb shell start surfaceflinger
```

SF 重启会重建所有 layer，App 会收到 `SurfaceControl` 失效并重建，属于可接受的热替换方式。正式验证建议整机重启，避免残留状态。

### 6.3 SELinux

若属性被 SELinux 拒绝，需要给 `surfaceflinger` 增加 `persist.sys.sf.demo.*` 的 `property_service set` 权限。先用 `adb shell getprop` 确认属性已写入，再看 `dmesg | grep avc`。

### 6.4 整包集成

```makefile
# device/<vendor>/<product>/BoardConfig.mk 或 vendor policy
BOARD_SEPOLICY_DIRS += device/<vendor>/sepolicy
```

属性本身不需要 product 配置，但 vendor 侧若要默认开启，可在 `system.prop` 写入默认值；注意 `persist.` 属性首次开机后不会被 `system.prop` 覆盖。

---

## 七、验证方法

### 7.1 命令清单

```bash
# 1. 看当前电源模式，确认 OFF/DOZE 没搞混
adb shell dumpsys SurfaceFlinger | grep -i -E "powerMode|activeModeId"

# 2. 灭屏
adb shell input keyevent KEYCODE_POWER

# 3. 灭屏后看 SF 是否还有帧
adb shell dumpsys SurfaceFlinger --latency "<主层名>"

# 4. 看 SF 主线程 CPU
adb shell top -H -p $(adb shell pidof surfaceflinger)

# 5. 抓 10 秒 trace，统计 onMessageRefresh
adb shell atrace -t 10 -b 8192 sched gfx view --async_start
adb shell atrace --async_stop > /data/local/tmp/off.trace

# 6. 亮屏并测首帧
adb shell input keyevent KEYCODE_POWER
adb shell dumpsys SurfaceFlinger --latency "<主层名>" | tail -5
```

### 7.2 预期现象

| 检查项 | 原生 | 只开闸门一 | 两个闸门都开 |
|---|---|---|---|
| `powerMode` | `OFF` | `OFF` | `OFF` |
| 灭屏后 `--latency` 新增行 | 持续增长 | 明显变慢 | 基本不增长 |
| `Refresh rate` 的 ScreenOff 时间 | 增长 | 增长 | 增长更快 |
| 亮屏首帧 | 正常 | 正常 | 正常 |
| 录屏 | 正常 | 正常 | 正常 |

### 7.3 数据口径

- **唤醒次数**：以 atrace 中 `onMessageRefresh` 的 slice 数为准，灭屏稳定后 60 秒内 ≤ 2 次。
- **CPU time**：读 `/proc/<sf_pid>/stat` 的 `utime + stime`，灭屏前后各取 10 分钟差值，单位 jiffies（通常 100Hz）。
- **首帧延迟**：电源键 `keyevent` 时间戳到下一次 `present` 的 `ATRACE` 时间差，取 10 次中位数。
- **电流**：拔掉 USB，用外部电流计；`dumpsys battery` 只能看整数 mA，精度不够。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 黑屏但有背光 | 只跳了 composite，没关 HWC/背光；或 HWC `setPowerMode` 失败 | `dumpsys SurfaceFlinger` 看 `powerMode`；`dmesg` 看 HWC 错误 | 确认 OFF 分支走到行 6015；检查 HWC 实现与背光节点 |
| 亮屏首帧白/黑 | 灭屏期间 `mVisibleRegionsDirty` 被清，恢复没重算 | atrace 看 `composite` 是否在 ON 后立即执行 | 保留原生行 5973-5975，不要额外改恢复路径 |
| AOD 不亮 | 把 DOZE/DOZE_SUSPEND 当 OFF 跳过 | `dumpsys SurfaceFlinger` 看 `powerMode=DOZE` | 闸门只判 `PowerMode::OFF`，不要判 vsync |
| 录屏黑屏 | 存在 virtual display 仍被跳过 | `dumpsys SurfaceFlinger --list` 看 virtual | `isAllPhysicalDisplaysOffLocked` 遇到 virtual 直接 false |
| 多屏一灭全灭 | 只判了「任一屏 OFF」 | 打印每块屏的 `powerMode` | 必须所有物理屏都 OFF 才跳 |
| 事务延迟/ANR | 开了闸门二，灭屏期间事务不落地 | `dumpsys SurfaceFlinger` 看 pending 队列 | 关 `screenoff_skip_schedule`，只留闸门一 |
| 开机黑屏 | 开机早期 `mDisplays` 为空被判定为「全 OFF」 | 看 `hasPhysical` 日志 | 保留 `hasPhysical` 兜底，空集合返回 false |

---

## 九、风险与回退

### 9.1 风险

1. **事务堆积**：闸门二会让灭屏期间的事务延迟到亮屏，极端场景（后台大量创建/销毁 layer）可能造成亮屏瞬间卡顿。默认关闭。
2. **多屏误判**：副屏亮、主屏灭时若只判主屏，会停掉整个合成。必须遍历所有物理屏。
3. **virtual display 漏判**：录屏、投屏、车载后视都是 virtual display，必须在判定里排除。
4. **HWC 厂商差异**：部分 HWC 在 OFF 后仍要求一次 present 才真正断电（少见）。若遇到，需在 OFF 时保留一次 `present` 黑帧，再开闸门。
5. **DOZE 误伤**：以 vsync 状态判断灭屏会在 `DOZE_SUSPEND` 上误跳，AOD 直接黑。

### 9.2 回退

```bash
# 一级：关两个属性，无需重启
adb shell setprop persist.sys.sf.demo.screenoff_skip_compose false
adb shell setprop persist.sys.sf.demo.screenoff_skip_schedule false

# 二级：恢复原生 binary
adb push <orig>/surfaceflinger /system/bin/surfaceflinger
adb reboot
```

回退验收：灭屏后 `--latency` 恢复持续增长，`dumpsys SurfaceFlinger` 的 `powerMode` 行为与基线一致，AOD/录屏/多屏全部正常。
## 十、延伸问答

### Q1. 灭屏后 SurfaceFlinger 为什么还会耗电？

**考点**：原生早退与残余成本。

**答案**：

- 原生已经做了三件事：关硬件 vsync（`SurfaceFlinger.cpp` 行 5998）、关 HWC vsync（行 6013）、关面板电源（行 6015）；同时 `DisplayDevice::setPowerMode` 把 `CompositionDisplay` 的 `isEnabled` 置 false（`DisplayDevice.cpp` 行 177），CompositionEngine 在 `present` 的各阶段早退（`Output.cpp` 行 763/783/797/1050/1146/1616）。
- 残余成本在 `commit` 与 `composite` 的外围：事务遍历、几何重算、`CompositionRefreshArgs` 组装、按层遍历。层多时每次 0.2-1ms。
- 如果 App 继续以 60Hz post buffer，`scheduleComposite` 会不断排帧，10 分钟可积累 36,000 次空转。
- 加分项：不要用「灭屏后 SF 还在合成」当结论，本基线 OFF 输出的合成是被禁用的；要说「还在 commit/空转」。

### Q2. DOZE 和 OFF 的本质区别是什么？

**考点**：电源状态机。

**答案**：

- `OFF`：`CompositionDisplay::isEnabled = false`（`DisplayDevice.cpp` 行 177），HWC 面板断电，vsync 全关（`SurfaceFlinger.cpp` 行 5998、6013）。
- `DOZE`：面板低亮但**仍可合成**，`isEnabled` 保持 true；HWC 若 `supportsDoze` 为 false 会降级成 `ON`（`HWComposer.cpp` 行 578-587）。
- `DOZE_SUSPEND`：关 vsync 与调度（行 6025-6030），但 `PowerMode != OFF`，所以合成仍启用，AOD 内容靠上一次 present 留在面板上。
- 因此「按 vsync 关闭判断灭屏」一定误伤 `DOZE_SUSPEND`。

### Q3. 为什么不能在 commit 入口直接 return？

**考点**：事务一致性。

**答案**：

- `commit` 不只是「准备合成」，它还负责应用 transaction、latch buffer、更新 layer 树、触发 `mVisibleRegionsDirty`（`SurfaceFlinger.cpp` 行 2343 起）。
- 在 commit 返回 false，事务不会落地，`mCurrentState` 与 `mDrawingState` 长期不一致；亮屏时可能一次性应用大量积压事务，造成卡顿或状态错乱。
- 安全做法是让 commit 正常跑，只在 composite 入口跳过「画」的部分。
- 加分项：`MessageQueue::Handler::handleMessage` 在 commit 返回 false 时直接 return（`MessageQueue.cpp` 行 56-58），连 composite 都不进；这是原生已有的短路，不要滥用。

### Q4. 「黑屏但有背光」的完整根因链是什么？

**考点**：显示电源与背光是两套控制。

**答案**：

- 背光由 `DisplayPowerController` 通过 `LightService`/sysfs 控制，面板电源由 HWC 控制，二者不原子。
- 若 SF 只跳过 composite，没有走到 `getHwComposer().setPowerMode(OFF)`（行 6015），面板仍 ON、背光仍亮，但没有任何新帧 → 黑屏有背光。
- 若 HWC `setPowerMode` 失败，`LOG_HWC_ERROR` 只打日志（`HWComposer.cpp` 行 569-573），SF 不会重试，也不会关背光。
- 若把 `DOZE` 误判成 OFF 并跳过合成，AOD 会黑，但背光按 DOZE 亮度亮着，同样表现为「黑屏有背光」。
- 定位顺序：先看 `powerMode`，再看 HWC 错误日志，最后看背光节点。

### Q5. 为什么补丁要拆成两个属性开关？

**考点**：风险分层。

**答案**：

- 闸门一只跳 `composite`，不影响事务一致性，风险低，可以默认开。
- 闸门二跳 `scheduleComposite`，会让灭屏期间的事务延迟，收益大但可能影响后台任务/车机 OTA，默认关。
- 线上可以灰度：先开闸门一观察功耗与首帧，再评估闸门二。
- 回退粒度也更好：出问题时先关闸门二，保留主要收益。

### Q6. 多屏产品如何安全判断「全灭」？

**考点**：多显示状态聚合。

**答案**：

- 遍历 `mDisplays`，任一物理屏 `getPowerMode() != OFF` 就返回 false（`DisplayDevice.cpp` 行 184）。
- 遇到 `isVirtual()` 直接返回 false，保护录屏/投屏/车载后视。
- 集合为空时返回 false，避免开机早期误判。
- 不要只看主屏（`getDefaultDisplayDeviceLocked`），车机常出现「中控灭、仪表亮」。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
