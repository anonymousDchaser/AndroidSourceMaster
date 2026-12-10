# Demo 07：AOD 息屏显示定制（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`sf/07_customization/SurfaceFlinger深度定制实战.md` 案例 2
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`SystemUI/doze/DozeService.java`、`SystemUI/doze/DozeMachine.java`、`server/display/DisplayPowerController.java`、`server/display/LocalDisplayAdapter.java`、`surfaceflinger/SurfaceFlinger.cpp`、`surfaceflinger/DisplayHardware/HWComposer.cpp`、`surfaceflinger/Scheduler/Scheduler.cpp`
> 一句话摘要：AOD 的本质不是「画一个时钟」，而是**在 DOZE 电源态下用一条独立于应用窗口树的图层，以极低帧率产出内容，并尽快切到 DOZE_SUSPEND 让面板自刷新**。

---

## 一、场景与需求

### 1.1 手机视角：锁屏后的「一瞥」

按电源键灭屏后 300ms 内出现时间、日期、电量、通知；抬手或轻触提亮，放下回暗；口袋遮挡时完全熄灭；整机进入 suspend，只有面板 1Hz 左右自刷新；解锁瞬间内容立即消失，无残影、无闪黑。

这五条分别对应 **时延、亮度、传感器策略、功耗、退出恢复**，任何一条不达标，用户感知都很强。

### 1.2 车机 / DVR 视角：熄火后的「常显告警」

车辆熄火、中控屏熄灭后，DVR 仍在录制，屏幕必须常显红色录像点、剩余存储、防盗告警；中控与仪表可能是两块物理屏，AOD 只允许点亮中控；倒车影像、开门告警优先级更高，AOD 必须能被瞬时覆盖并在 200ms 内恢复；熄火后整车静态电流预算通常小于 10mA；DVR 预览层是独立 Surface，AOD 不能遮挡它，也不能被录进 DVR 文件。

因此车机 AOD 往往不是「SystemUI 的一个页面」，而是**独立常显图层 + 独立电源策略**。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| AOD 反而更耗电 | 灭屏后电流比亮屏待机还高 | 停在 DOZE 而非 DOZE_SUSPEND，SF 仍按最高刷新率选模式 |
| 烧屏 / 残影 | 时钟长期固定在同一像素 | 无像素偏移、无亮度约束、内容长期不变 |
| 时钟不走 | 分钟变化后仍显示旧时间 | 定时器被 DOZE_SUSPEND 停掉，或在 SUSPEND 下绘制 |
| 解锁残留 | 解锁后黑块停留一帧 | AOD 层 hide 与 keyguard 退出不同步 |
| 触摸被拦截 | 黑屏下点击无效或误触 | AOD 层被错误配置了 InputWindowInfo |
| 车机挡倒车影像 | 挂倒挡后 AOD 仍在上层 | z-order 写死，未参与显示策略仲裁 |

### 1.4 验收指标

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 进入 AOD 时延 | P95 ≤ 300ms | `STATE_DOZE` 下发到首帧 present fence |
| 稳态帧率 | ≤ 1fps | 60s 内该层 queueBuffer 次数 ÷ 60 |
| 驻留期帧数 | 0 帧 | SUSPEND 区间 `--latency` 无新增时间戳 |
| 整机电流增量 | ≤ 12mA | 4000mAh，灭屏 8h 掉电 ≤ 3% |
| 残影 | 8h 后同位置亮度衰减差 ≤ 2% | 灰度图同像素块前后采样 |
| 解锁恢复 | ≤ 200ms，无黑帧 | `STATE_ON` 到 keyguard 首帧 |
| 图层泄漏 | 1000 次进出后图层数不增长 | `dumpsys SurfaceFlinger --list` 计数 |
| 误触 | AOD 层命中 0 次 | `dumpsys input` 焦点 + 点击注入 |

### 1.5 一句话结论

**AOD 的功耗由「显示电源态」决定，不由「画得多漂亮」决定。** 先把 DOZE / DOZE_SUSPEND 状态机走对，再谈图层与内容。

---

## 二、AOSP 原生实现全景

### 2.1 角色分层

```mermaid
graph TD
    SYS[SystemUI DozeService 与 DozeMachine] --> DMS[DreamManagerService]
    DMS --> PMS[PowerManagerService]
    PMS --> DPC[DisplayPowerController]
    DPC --> LDA[LocalDisplayAdapter]
    LDA --> SC[SurfaceControl]
    SC --> SF[SurfaceFlinger]
    SF --> HWC[HWComposer]
    HWC --> PANEL[显示面板与 HWC 固件]
    SF --> SCHED[Scheduler 刷新率策略]
```

两个关键认知：

1. **AOD 的状态决策不在 SurfaceFlinger**。SF 只是执行者，收到的是 `hal::PowerMode` 整数；谁决定进入 DOZE 是上层电源服务。
2. **面板行为不在 SF**。SF 能把 `DOZE_SUSPEND` 传给 HWC，但面板是否自刷新、能否 1Hz，取决于 HWC 与 panel 驱动。

### 2.2 端到端调用链

```mermaid
sequenceDiagram
    participant SYS as SystemUI DozeService
    participant DMS as DreamManagerService
    participant PMS as PowerManagerService
    participant DPC as DisplayPowerController
    participant LDA as LocalDisplayAdapter
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant PANEL as 显示面板

    SYS->>DMS: startDozing 携带 screenState
    DMS->>PMS: setDozeOverrideFromDreamManager
    PMS->>DPC: 更新请求为 POLICY_DOZE
    DPC->>DPC: 解析 dozeScreenState
    DPC->>LDA: setDisplayState
    LDA->>SF: setDisplayPowerMode 传入 HAL 模式
    SF->>SF: setPowerModeInternal 切换 vsync 与统计
    SF->>HWC: setPowerMode
    HWC->>PANEL: 进入 DOZE 或 DOZE_SUSPEND
    Note over SF,PANEL: DOZE 保留 vsync 可继续合成
    Note over SF,PANEL: DOZE_SUSPEND 关闭 vsync 由面板保持画面
```

### 2.3 源码点 1：DozeMachine 把业务状态翻译成屏幕状态

```cpp
// frameworks/base/packages/SystemUI/src/com/android/systemui/doze/DozeMachine.java 行 117-140
        int screenState(DozeParameters parameters) {
            switch (this) {
                case UNINITIALIZED:
                case INITIALIZED:
                    return parameters.shouldControlScreenOff() ? Display.STATE_ON
                            : Display.STATE_OFF;
                case DOZE_REQUEST_PULSE:
                    return parameters.getDisplayNeedsBlanking() ? Display.STATE_OFF
                            : Display.STATE_ON;
                case DOZE_AOD_PAUSED:
                case DOZE:
                    return Display.STATE_OFF;
                case DOZE_PULSING:
                case DOZE_PULSING_BRIGHT:
                case DOZE_AOD_DOCKED:
                    return Display.STATE_ON;
                case DOZE_AOD:
                case DOZE_AOD_PAUSING:
                    return Display.STATE_DOZE_SUSPEND;
                default:
                    return Display.STATE_UNKNOWN;
            }
        }
```

这是本文最关键的 24 行，它解释了一个常见误解：

- **`DOZE_AOD` 默认映射 `STATE_DOZE_SUSPEND`，不是 `STATE_DOZE`**（行 133-135）。
- 只有 `DOZE_PULSING`、`DOZE_AOD_DOCKED` 这类「正在展示」状态才映射 `STATE_ON`。
- `DOZE` 与 `DOZE_AOD_PAUSED` 直接映射 `STATE_OFF`，连面板都不保持。

为什么？因为 AOSP 的 AOD 是事件驱动的：绝大多数时间面板保持最后一帧，只有来通知、抬手、分钟跳变时才短暂回 DOZE 画一帧。**持续 1Hz 合成是厂商增强，不是 AOSP 默认行为。** 这直接决定后文的低频方案选型。

### 2.4 源码点 2：DisplayPowerController 的策略分支

```java
// frameworks/base/services/core/java/com/android/server/display/DisplayPowerController.java 行 1190-1210
        boolean performScreenOffTransition = false;
        switch (mPowerRequest.policy) {
            case DisplayPowerRequest.POLICY_OFF:
                state = Display.STATE_OFF;
                performScreenOffTransition = true;
                break;
            case DisplayPowerRequest.POLICY_DOZE:
                if (mPowerRequest.dozeScreenState != Display.STATE_UNKNOWN) {
                    state = mPowerRequest.dozeScreenState;
                } else {
                    state = Display.STATE_DOZE;
                }
                if (!mAllowAutoBrightnessWhileDozingConfig) {
                    brightnessState = mPowerRequest.dozeScreenBrightness;
                    mBrightnessReasonTemp.setReason(BrightnessReason.REASON_DOZE);
                }
                break;
            case DisplayPowerRequest.POLICY_VR:
                state = Display.STATE_VR;
                break;
```

三个要点：

1. **`POLICY_DOZE` 是唯一入口**。最终状态由 `dozeScreenState` 决定，这也是 Dream 能通过 `setDozeScreenState` 精确控制 DOZE 与 SUSPEND 的原因。
2. **亮度与状态是两条线**。`dozeScreenBrightness` 只在 `mAllowAutoBrightnessWhileDozingConfig` 为 false 时生效；「AOD 黑屏但面板亮」多半是这里给了 0。
3. **只有 `POLICY_OFF` 才走灭屏动画**，AOD 走这条路径必然时延超标。

真正下发在行 2107-2140：`STATE_DOZE` 分支会等亮度动画结束再 `setScreenState`；`STATE_DOZE_SUSPEND` 分支会先确保进入 `STATE_DOZE` 再 suspend。所以 **DOZE_SUSPEND 不是一步到位，中间必然经过 DOZE**，AOD 首帧应在这个窗口完成。

### 2.5 源码点 3：SurfaceFlinger 的三种电源分支

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 6012-6041
        // Make sure HWVsync is disabled before turning off the display
        setHWCVsyncEnabled(displayId, hal::Vsync::DISABLE);

        getHwComposer().setPowerMode(displayId, mode);
        mVisibleRegionsDirty = true;
        // from this point on, SF will stop drawing on this display
    } else if (mode == hal::PowerMode::DOZE || mode == hal::PowerMode::ON) {
        // Update display while dozing
        getHwComposer().setPowerMode(displayId, mode);
        if (isDisplayActiveLocked(display) && currentMode == hal::PowerMode::DOZE_SUSPEND) {
            mScheduler->onScreenAcquired(mAppConnectionHandle);
            mScheduler->resyncToHardwareVsync(true, refreshRate);
        }
    } else if (mode == hal::PowerMode::DOZE_SUSPEND) {
        // Leave display going to doze
        if (isDisplayActiveLocked(display)) {
            mScheduler->disableHardwareVsync(true);
            mScheduler->onScreenReleased(mAppConnectionHandle);
        }
        getHwComposer().setPowerMode(displayId, mode);
    } else {
        ALOGE("[SurfaceFlinger] Attempting to set unknown power mode: %d\n", mode);
        getHwComposer().setPowerMode(displayId, mode);
    }

    if (isDisplayActiveLocked(display)) {
        mTimeStats->setPowerMode(mode);
        mRefreshRateStats->setPowerMode(mode);
        mScheduler->setDisplayPowerState(mode == hal::PowerMode::ON);
    }
```

逐段拆：

- **OFF 分支**（行 6012-6017）：先禁 HWC vsync 再下发 OFF；行 6017 注释直接写明「从这一刻起 SF 停止在该显示上绘制」。
- **DOZE 与 ON 共用分支**（行 6018-6025）：只改 HWC 电源模式，**vsync 保持**。从 SUSPEND 回 DOZE 会重新 `onScreenAcquired` 并 `resyncToHardwareVsync`，这是「AOD 唤醒画一帧」的底层支撑。
- **DOZE_SUSPEND 分支**（行 6026-6032）：关闭硬件 vsync、释放屏幕。SF 没有节拍，即使 queueBuffer 也不会立刻合成，直到回到 DOZE。
- **统计与策略**（行 6038-6041）：`setDisplayPowerState(mode == ON)`，只有 ON 算 normal，DOZE 与 SUSPEND 都不算。

| 维度 | OFF | DOZE | DOZE_SUSPEND |
|---|---|---|---|
| HWC 电源模式 | OFF | DOZE | DOZE_SUSPEND |
| HWC vsync | 关闭 | 保持 | 关闭 |
| SF 是否还能合成 | 否 | 是 | 否，直到回到 DOZE |
| 面板是否显示 | 否 | 是，低亮度 | 是，保持最后一帧 |
| 典型用途 | 真灭屏 | AOD 更新窗口、pulse | AOD 长驻留 |
| 功耗 | 最低 | 高，约等于常亮 | 低，面板自刷新 |

### 2.6 源码点 4：HWComposer 的降级陷阱

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 576-596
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
                if (error != hal::Error::NONE) {
                    LOG_HWC_ERROR(("setPowerMode(" + to_string(mode) + ")").c_str(), error,
                                  displayId);
                }
            }
            break;
```

这是 AOD 最容易被忽略的坑：

- HWC 没有声明 `DOZE` 能力时（`DisplayCapability.aidl` 行 54），`supportsDoze` 为 false，SF 把模式**静默降级为 ON**。
- 表面看「AOD 正常显示」，实际面板一直常亮，功耗与亮屏无异。
- 排查：`dumpsys SurfaceFlinger` 看电源模式，对照 `dumpsys display` 的显示状态；显示是 DOZE 但 HWC 收到 ON，就是降级。

HAL 枚举值：`PowerMode.aidl` 行 37 `DOZE = 1`，行 51 `DOZE_SUSPEND = 3`。跨层看日志时不要被十进制数字绕晕。

### 2.7 源码点 5：Scheduler 在非 normal 状态下反而选最高刷新率

```cpp
// frameworks/native/services/surfaceflinger/Scheduler/Scheduler.cpp 行 592-605
void Scheduler::setDisplayPowerState(bool normal) {
    {
        std::lock_guard<std::mutex> lock(mPolicyLock);
        mPolicy.isDisplayPowerStateNormal = normal;
    }

    if (mDisplayPowerTimer) {
        mDisplayPowerTimer->reset();
    }

    // Display Power event will boost the refresh rate to performance.
    // Clear Layer History to get fresh FPS detection
    mLayerHistory.clear();
}
```

调用点在 `SurfaceFlinger.cpp` 行 6041，传值是 `mode == hal::PowerMode::ON`，所以 DOZE 时 `isDisplayPowerStateNormal=false`。

再看 `Scheduler::chooseDisplayMode` 行 758-765：

```cpp
    // If Display Power is not in normal operation we want to be in performance mode. When coming
    // back to normal mode, a grace period is given with DisplayPowerTimer.
    if (mDisplayPowerTimer &&
        (!mPolicy.isDisplayPowerStateNormal || mPolicy.displayPowerTimer == TimerState::Reset)) {
        constexpr GlobalSignals kNoSignals;
        return {configs->getMaxRefreshRateByPolicy(), kNoSignals};
    }
```

结论反直觉：**DOZE 期间 SF 会主动选择策略允许的最高刷新率**，因为它把「非 normal」当过渡期，用性能模式保证切换流畅。这正是「AOD 反而更耗电」的源码级根因。

正确姿势不是「停在 DOZE 慢慢画」，而是：短窗口进 DOZE 快速画完 → 立刻进 DOZE_SUSPEND → 下次更新再短暂回 DOZE。

### 2.8 「谁还在画」：AOD 内容层的归属

AOSP 的 AOD 入口是 `DozeService`，它继承 `DreamService`，并在 `onCreate` 里调用 `setWindowless(true)`：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/doze/DozeService.java 行 53-62
    @Override
    public void onCreate() {
        super.onCreate();

        setWindowless(true);

        mPluginManager.addPluginListener(this, DozeServicePlugin.class, false /* allowMultiple */);
        DozeComponent dozeComponent = mDozeComponentBuilder.build(this);
        mDozeMachine = dozeComponent.getDozeMachine();
    }
```

`setWindowless(true)` 的含义是：这个 Dream 不创建窗口。它只负责电源状态与生命周期，真正的 AOD 内容由 SystemUI 的锁屏/Doze 视图或厂商独立图层承担。这条设计值得抄：

- **内容层与电源层解耦**：电源层只管 DOZE 与 SUSPEND，内容可随时替换；
- **不经过 WindowManager 窗口树**：没有窗口就没有 `ViewRootImpl` 遍历、没有输入窗口、没有转场动画；
- **跨应用生命周期存活**：跑在常驻的 SystemUI 进程。

厂商实现通常进一步把内容做成独立 `SurfaceControl` 图层，直接挂在 SF 根层上，连 SystemUI 的视图层级都不依赖。

### 2.9 「画多少帧」：帧产生的真实模型

DOZE 下 SF 不会自己定时出帧。帧只有三个来源：

1. 应用 `queueBuffer` 产生新 buffer；
2. `Transaction` 改变图层属性（位置、alpha、z-order）；
3. 显式请求重绘（`scheduleComposite`）。

所以 DOZE 下做 1Hz 时钟，必须由内容层自己每秒产出一帧。帧数可精确估算：

- 持续 1Hz：3600 帧/小时；
- 事件驱动：每分钟跳变一次，约 60 帧/小时；
- 错误地跟随 vsync：60Hz 面板 21.6 万帧/小时。

**相差 60 倍。** 这也是「用普通 View 做 AOD」在功耗上必然失败的原因：View 的刷新天然跟随 vsync。

### 2.10 为什么 AOD 不能用普通 SurfaceView

| 维度 | 普通 SurfaceView | AOD 需要的形态 |
|---|---|---|
| 宿主 | 必须挂在 Activity 窗口下 | 独立于任何窗口 |
| 可见性 | 随窗口可见性变化，灭屏即不可见 | 灭屏后仍要显示 |
| 绘制驱动 | Choreographer + vsync | 事件驱动，1Hz 或更低 |
| 进程 | 应用可能被冻结/回收 | 常驻系统进程 |
| 输入 | 自动生成 InputWindowInfo | 不参与命中测试 |
| 电源态 | 无法参与 DOZE 决策 | 必须与 DOZE 状态机联动 |
| z-order | 受窗口层级约束 | 稳定顶层或专用层 |

源码依据：`DozeService` 行 57 的 `setWindowless(true)` 明确放弃窗口；`DisplayContent` 行 1183 把每个显示的根层绑定到自己的 layer stack，普通 SurfaceView 的层只能附着在窗口层之下。AOD 要的是「显示级」的层，不是「窗口级」的层。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 切换 HWC 电源模式 | `SurfaceFlinger.cpp` 行 5909、6018-6032 | DOZE / SUSPEND / OFF 都能下发 |
| 控制 vsync 开关 | `SurfaceFlinger.cpp` 行 6013、6029 | SUSPEND 会关硬件 vsync |
| 逐图层帧率投票 | `SurfaceControl.java` 行 3654 | `setFrameRate` 表达 1fps 意图 |
| 图层安全/输入属性 | `SurfaceControl.java` 行 1337、3935 | `setSecure`、`setTrustedOverlay` |
| 独立于窗口树的图层 | `SurfaceFlinger.cpp` 行 5101-5103 | 需 `INTERNAL_SYSTEM_WINDOW` 权限位 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 让不支持 DOZE 的 HWC 省电 | 会被降级为 ON | `HWComposer.cpp` 行 586-588 |
| 在 SUSPEND 下继续合成 | 硬件 vsync 已关闭 | `SurfaceFlinger.cpp` 行 6026-6032 |
| 控制面板局部刷新 / LTPO 档位 | 属于 panel 与 HWC 厂商实现 | SF 只能下发模式与帧率意图 |
| 自动把刷新率降到 1Hz | 非 normal 状态反而选最高刷新率 | `Scheduler.cpp` 行 758-765 |
| 负责 AOD 内容与传感器策略 | 属于 SystemUI 或厂商 AOD 服务 | `DozeService` 只做电源与生命周期 |

### 3.3 为什么边界在这里

SF 的职责被刻意限制在「合成与显示控制」：它不知道现在几点，不持有传感器，不判断口袋模式，也不能替面板决定「这一帧能保持多久」。它能做的是把上层意图**准确、低延迟地翻译成 HWC 调用**，并在电源态切换时维护 vsync 与统计。

所以可落地的 AOD 必须跨三层：**SystemUI/系统服务做状态机，SF 做图层与合成，HWC/panel 做低功耗显示**。任何试图只在 SF 内部完成的方案，都会在功耗或内容灵活性上碰壁。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：内容载体

| 方案 | 实现方式 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. SystemUI 普通窗口 | 在 Keyguard 上加一层 View | 开发快，复用 UI 体系 | 灭屏即不可见，功耗高 | 演示、非真 AOD |
| B. Windowless Dream + 独立图层 | `DreamService` 关窗，自建 `SurfaceControl` | 与 AOSP 电源通道一致，图层独立，可控帧率 | 需系统权限，自己做输入隔离 | 手机/车机量产 |
| C. HWC 硬件覆盖层 | 厂商在 HWC 加 plane | 功耗最低，可脱离 GPU | 强依赖 SoC，跨平台差 | 高端旗舰 |

### 4.2 方案对比二：低频策略

| 策略 | 做法 | 帧数/小时 | 功耗 | 风险 |
|---|---|---|---|---|
| A. 持续 1Hz DOZE | 每秒一帧，保持 DOZE | 3600 | 高 | SF 选最高刷新率，SoC 难休眠 |
| B. 事件驱动 DOZE 到 SUSPEND | 分钟跳变时进 DOZE 画一帧，立即 SUSPEND | 约 60 | 低 | 时序复杂，需对齐分钟边界 |
| C. 面板常驻 | 只在内容变化时更新，其余 SUSPEND | 约 24 | 最低 | 秒针类内容无法实现 |

选 **B 为主、C 为兜底**：时间只显示到分钟，分钟跳变时更新；通知/电量变化时插入一次；其余时间驻留 SUSPEND。

### 4.3 选定架构

```mermaid
graph TD
    TRIG[触发源 电源键 抬手 分钟边界] --> STATE[AOD 状态机]
    STATE -->|进入更新窗口| DOZE[请求 STATE_DOZE]
    DOZE --> DRAW[独立图层绘制一帧]
    DRAW --> SUSPEND[请求 STATE_DOZE_SUSPEND]
    SUSPEND -->|驻留| PANEL[面板保持画面]
    STATE -->|解锁 遮挡| HIDE[隐藏图层并退出]
    DRAW --> CTRL[AodController]
    CTRL --> LAYER[SurfaceControl 图层]
    CTRL --> FPS[setFrameRate 1fps]
```

核心思想：**把电源态切换与内容绘制放进同一个状态机，绘制永远发生在 DOZE 窗口内，绘制结束立刻 SUSPEND。**

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| SystemUI | 增加 AOD Part / 独立 Dream | 与现有 DozeMachine 状态冲突 | 只监听 `DOZE_AOD`，不改状态迁移 |
| SurfaceFlinger | 仅加观测补丁 | 误改 vsync 导致黑屏 | 属性默认关闭，补丁只读 |
| WMS | 无窗口，不涉及窗口层级 | 无 | 独立图层绕开窗口树 |
| Power | 依赖 `setDozeScreenState` | 状态抖动导致频繁进出 | 500ms 去抖 + 最小驻留时间 |
| HWC/panel | 需要 DOZE 能力 | 不支持时降级为 ON | 启动自检 `supportsDoze` |
| 输入 | 图层不应接收触摸 | 误配 InputWindowInfo | 不设 input 配置，验证命中为 0 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.sf.demo.aod` | 0 | 总开关 |
| `persist.sys.sf.demo.aod_fps` | 1 | 更新窗口内目标帧率 |
| `persist.sys.sf.demo.aod_settle_ms` | 2000 | 进入 SUSPEND 前的绘制窗口 |
| `persist.sys.sf.demo.aod_shift` | 1 | 像素偏移防烧屏 |
| `persist.sys.sf.demo.aod_trace` | 0 | SF 侧电源模式追踪 |

### 5.2 AodController：独立图层与低频绘制

第一段，构造图层。不设 parent，图层直接挂在显示根下；`setBufferSize` 与绘制尺寸一致；不设置任何 input 信息。

```java
// 文件：packages/apps/AodDemo/src/com/demo/aod/AodController.java
package com.demo.aod;

import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.PixelFormat;
import android.graphics.Typeface;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemProperties;
import android.view.Surface;
import android.view.SurfaceControl;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

public final class AodController {
    private static final String PROP_ENABLE = "persist.sys.sf.demo.aod";
    private static final String PROP_FPS = "persist.sys.sf.demo.aod_fps";
    private static final String PROP_SHIFT = "persist.sys.sf.demo.aod_shift";
    private static final String LAYER_NAME = "AodLayer";
    private static final int LAYER_Z = 2_000_000; // 量产按产品 z-order 规范调整

    private final int mWidth;
    private final int mHeight;
    private final Handler mHandler = new Handler(Looper.getMainLooper());
    private final Paint mPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final SimpleDateFormat mTimeFormat =
            new SimpleDateFormat("HH:mm", Locale.getDefault());
    private final SimpleDateFormat mDateFormat =
            new SimpleDateFormat("MM月dd日 EEEE", Locale.CHINA);

    private SurfaceControl mSurfaceControl;
    private Surface mSurface;
    private boolean mShowing;
    private int mShiftX;
    private int mShiftY;
    private int mTickCount;
    private float mFrameRate = 1f;

    private final Runnable mTick = new Runnable() {
        @Override
        public void run() {
            if (!mShowing) {
                return;
            }
            drawOnce();
            mHandler.postDelayed(this, (long) (1000f / mFrameRate));
        }
    };
```

第二段，创建、显示与停止。`SurfaceControl.Builder.build` 对普通层会自动补 `BLAST`（`SurfaceControl.java` 行 1232-1235），不必显式 `setBLASTLayer`；`setFrameRate` 只是向 SF 表达意图，不保证面板切到 1Hz。

```java
    public AodController(int width, int height) {
        mWidth = width;
        mHeight = height;
        if (!SystemProperties.getBoolean(PROP_ENABLE, false)) {
            return;
        }
        mFrameRate = Math.max(1f, Math.min(10f,
                SystemProperties.getInt(PROP_FPS, 1)));
        mSurfaceControl = new SurfaceControl.Builder()
                .setName(LAYER_NAME)
                .setBufferSize(width, height)
                .setFormat(PixelFormat.TRANSLUCENT)
                .setCallsite("AodController")
                .build();
        mSurface = new Surface(mSurfaceControl);
        new SurfaceControl.Transaction()
                .setLayer(mSurfaceControl, LAYER_Z)
                .setFrameRate(mSurfaceControl, mFrameRate,
                        Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE,
                        Surface.CHANGE_FRAME_RATE_ONLY_IF_SEAMLESS)
                .setTrustedOverlay(mSurfaceControl, false)
                .show(mSurfaceControl)
                .apply();
    }

    public boolean isEnabled() {
        return mSurfaceControl != null;
    }

    public void show() {
        if (!isEnabled()) {
            return;
        }
        mShowing = true;
        mHandler.removeCallbacks(mTick);
        mHandler.post(mTick);
    }

    /** 停掉 1Hz 定时器，但保留当前帧，供 DOZE_SUSPEND 驻留 */
    public void hideTickOnly() {
        mHandler.removeCallbacks(mTick);
    }

    public void hide() {
        mShowing = false;
        mHandler.removeCallbacks(mTick);
        if (isEnabled()) {
            new SurfaceControl.Transaction().hide(mSurfaceControl).apply();
        }
    }
```

第三段，绘制与防烧屏。像素偏移必须画在 Canvas 内部，不能移动图层本身，否则屏幕边缘会露出未覆盖区域。

```java
    private void drawOnce() {
        Canvas canvas = null;
        try {
            canvas = mSurface.lockHardwareCanvas();
            canvas.drawColor(Color.BLACK);
            if (SystemProperties.getBoolean(PROP_SHIFT, true) && ++mTickCount % 60 == 0) {
                // 每分钟换一个偏移，幅度 1 到 3 像素，肉眼几乎不可见
                mShiftX = (mTickCount / 60) % 3;
                mShiftY = (mTickCount / 120) % 3;
            }
            final int x = 96 + mShiftX;
            final int y = 320 + mShiftY;
            mPaint.setTypeface(Typeface.create("sans-serif-light", Typeface.NORMAL));
            mPaint.setColor(Color.WHITE);
            mPaint.setTextSize(148f);
            canvas.drawText(mTimeFormat.format(new Date()), x, y, mPaint);
            mPaint.setTextSize(44f);
            mPaint.setColor(0xFFB0B0B0);
            canvas.drawText(mDateFormat.format(new Date()), x, y + 72, mPaint);
        } catch (RuntimeException e) {
            android.util.Log.w("AodController", "draw failed", e);
        } finally {
            if (canvas != null) {
                mSurface.unlockCanvasAndPost(canvas);
            }
        }
    }

    public void release() {
        hide();
        if (mSurface != null) {
            mSurface.release();
            mSurface = null;
        }
        if (mSurfaceControl != null) {
            mSurfaceControl.release();
            mSurfaceControl = null;
        }
    }
}
```

三段代码的职责：

1. **构造段**：`setBufferSize` 决定 BufferQueue 默认尺寸；`setLayer` 决定 z-order；`setFrameRate` 只投票；`setTrustedOverlay(false)` 表示不参与 trusted overlay 遮挡判断。
2. **显示段**：`show` 只启动定时器，不直接改电源态；电源态必须由 Dream/SystemUI 控制，这样解锁时才能干净退出。
3. **绘制段**：`lockHardwareCanvas` 走 GPU，适合文字抗锯齿；每 60 次 tick 偏移一次，1fps 下正好一分钟；异常捕获避免 Surface 失效导致崩溃。

### 5.3 AodDreamService：合法拿到 DOZE 电源通道

`DreamService` 是系统提供的、无需 `DEVICE_POWER` 权限就能调用 `setDozeScreenState` 的合法载体，AOSP 的 `DozeService` 正是这么做的。

```java
// 文件：packages/apps/AodDemo/src/com/demo/aod/AodDreamService.java
package com.demo.aod;

import android.os.Handler;
import android.os.Looper;
import android.os.SystemProperties;
import android.service.dreams.DreamService;
import android.view.Display;

public final class AodDreamService extends DreamService {
    private static final String PROP_ENABLE = "persist.sys.sf.demo.aod";
    private static final String PROP_SETTLE = "persist.sys.sf.demo.aod_settle_ms";

    private final Handler mHandler = new Handler(Looper.getMainLooper());
    private AodController mController;

    @Override
    public void onCreate() {
        super.onCreate();
        setWindowless(true);   // 与 DozeService 行 57 一致，不创建窗口
        setInteractive(false); // 不接收输入
        setFullscreen(true);
    }

    @Override
    public void onDreamingStarted() {
        if (!SystemProperties.getBoolean(PROP_ENABLE, false)) {
            finish();
            return;
        }
        mController = new AodController(1080, 2400);
        if (!mController.isEnabled()) {
            finish();
            return;
        }
        mController.show();
        enterDoze();
        mHandler.postDelayed(mSettle, SystemProperties.getInt(PROP_SETTLE, 2000));
    }

    private void enterDoze() {
        setDozeScreenState(Display.STATE_DOZE);
        setDozeScreenBrightness(20); // 0 到 255，按面板标定
    }

    private final Runnable mSettle = new Runnable() {
        @Override
        public void run() {
            if (mController == null) {
                return;
            }
            mController.hideTickOnly(); // 停 1Hz，保留最后一帧
            setDozeScreenState(Display.STATE_DOZE_SUSPEND);
            scheduleNextMinute();
        }
    };

    private void scheduleNextMinute() {
        final long delay = 60_000L - (System.currentTimeMillis() % 60_000L) + 80L;
        mHandler.postDelayed(mMinute, delay);
    }

    private final Runnable mMinute = new Runnable() {
        @Override
        public void run() {
            if (mController == null) {
                return;
            }
            enterDoze(); // 先回 DOZE，SF 才会重新同步 vsync
            mHandler.postDelayed(() -> {
                if (mController != null) {
                    mController.show(); // 画一帧
                    mHandler.postDelayed(mSettle, 120L);
                }
            }, 80L);
        }
    };

    @Override
    public void onDreamingStopped() {
        mHandler.removeCallbacksAndMessages(null);
        if (mController != null) {
            mController.release();
            mController = null;
        }
        super.onDreamingStopped();
    }
}
```

状态机时序：

```mermaid
stateDiagram-v2
    [*] --> DOZE
    DOZE --> DRAW: 绘制一帧
    DRAW --> DOZE
    DOZE --> SUSPEND: settle 到期
    SUSPEND --> DOZE: 分钟边界到达
    DOZE --> OFF: 解锁或遮挡
    SUSPEND --> OFF: 解锁或遮挡
    OFF --> [*]
```

`SUSPEND -> DOZE` 这一步是必须的：`SurfaceFlinger.cpp` 行 6021-6024 只在从 SUSPEND 回到 DOZE 时才 `resyncToHardwareVsync`。如果直接在 SUSPEND 下 queueBuffer，帧会卡在 BufferQueue 里，直到下一次回 DOZE 才被合成——表现就是「时钟慢一拍」。

### 5.4 集成到 SystemUI 的 DozeMachine

量产不应依赖 Dream 的启动时机，而应挂到已有的 Doze 状态机。`DozeMachine.Part` 提供 `transitionTo` 与 `onScreenState`（行 436、449）：

```java
// 文件：frameworks/base/packages/SystemUI/src/com/android/systemui/doze/AodLayerPart.java
public final class AodLayerPart implements DozeMachine.Part {
    private final AodController mController;

    public AodLayerPart(AodController controller) {
        mController = controller;
    }

    @Override
    public void transitionTo(DozeMachine.State oldState, DozeMachine.State newState) {
        switch (newState) {
            case DOZE_AOD:
                mController.show();
                break;
            case DOZE_AOD_PAUSED:
            case DOZE:
            case FINISH:
                mController.hide();
                break;
            default:
                break;
        }
    }

    @Override
    public void onScreenState(int displayState) {
        if (displayState == Display.STATE_DOZE_SUSPEND) {
            mController.hideTickOnly();
        }
    }
}
```

它只做两件事：进入 `DOZE_AOD` 显示，进入暂停/结束态隐藏；屏幕进入 SUSPEND 时停 tick。不碰 `dozeScreenState`，因为 SystemUI 的 `DozeScreenState` 已经负责了。

### 5.5 C++ 观测补丁：只加日志，不改策略

```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
@@ SurfaceFlinger::setPowerModeInternal
 void SurfaceFlinger::setPowerModeInternal(const sp<DisplayDevice>& display, hal::PowerMode mode) {
+    const bool demoAodTrace =
+            android::base::GetBoolProperty("persist.sys.sf.demo.aod_trace", false);
+    if (demoAodTrace) {
+        ATRACE_INT("SF.AodPowerMode", static_cast<int32_t>(mode));
+        ALOGD("[AOD] display power mode %d to %d", display->getPowerMode(), mode);
+    }
     if (display->isVirtual()) {
         ALOGE("[SurfaceFlinger] %s: Invalid operation on virtual display", __func__);
         return;
@@ SurfaceFlinger::setPowerModeInternal
     } else if (mode == hal::PowerMode::DOZE_SUSPEND) {
         // Leave display going to doze
         if (isDisplayActiveLocked(display)) {
+            if (demoAodTrace) {
+                ALOGD("[AOD] enter DOZE_SUSPEND, disable hw vsync");
+            }
             mScheduler->disableHardwareVsync(true);
             mScheduler->onScreenReleased(mAppConnectionHandle);
         }
```

`SurfaceFlinger.cpp` 行 28 已包含 `<android-base/properties.h>`，无需新增头文件；`ATRACE_INT` 与 `ALOGD` 也已在文件中使用。

```bash
adb shell setprop persist.sys.sf.demo.aod_trace 1
adb logcat -s SurfaceFlinger | grep "\[AOD\]"
```

---

## 六、集成与编译

### 6.1 Android.bp

```bp
android_app {
    name: "AodDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    manifest: "AndroidManifest.xml",
    java_version: "1.8",
}
```

`platform_apis: true` 必须：`SurfaceControl.Transaction#setFrameRate`、`DreamService#setDozeScreenState` 都带 `@hide`。`privileged: true` 配合 platform 签名，才能拿到 `INTERNAL_SYSTEM_WINDOW`。

### 6.2 Manifest 关键项

```xml
<uses-permission android:name="android.permission.INTERNAL_SYSTEM_WINDOW" />
<uses-permission android:name="android.permission.DEVICE_POWER" />
<service android:name=".AodDreamService" android:exported="true"
         android:permission="android.permission.BIND_DREAM_SERVICE">
    <intent-filter>
        <action android:name="android.service.dreams.DreamService" />
        <category android:name="android.intent.category.DEFAULT" />
    </intent-filter>
    <meta-data android:name="android.service.dream" android:resource="@xml/aod_dream" />
</service>
```

### 6.3 编译与部署

```bash
source build/envsetup.sh
lunch aosp-userdebug
mmma packages/apps/AodDemo -j16
adb root && adb remount
adb push out/target/product/aosp/system/priv-app/AodDemo/AodDemo.apk \
         /system/priv-app/AodDemo/AodDemo.apk
adb reboot
adb shell dumpsys package com.demo.aod | grep -E "versionName|granted"
```

### 6.4 打开与关闭

```bash
adb shell setprop persist.sys.sf.demo.aod 1
adb shell setprop persist.sys.sf.demo.aod_fps 1
adb shell setprop persist.sys.sf.demo.aod_settle_ms 2000
# 回退
adb shell setprop persist.sys.sf.demo.aod 0
adb shell am force-stop com.demo.aod
```

属性带 `persist.` 前缀，重启后仍保留；回退时务必先置 0 再重启，避免开机即进入 AOD。

---

## 七、验证方法

### 7.1 基础链路

```bash
# 1 确认 Dream 服务被系统识别
adb shell dumpsys package com.demo.aod | grep -A3 "Service Resolver"
# 2 确认图层存在
adb shell dumpsys SurfaceFlinger --list | grep -i AodLayer
# 3 确认电源模式
adb shell dumpsys power | grep -E "mWakefulness|Display Power"
adb shell dumpsys display | grep -E "mScreenState|STATE_DOZE"
# 4 确认 HWC 没有把 DOZE 降级成 ON
adb shell dumpsys SurfaceFlinger | grep -i "power mode"
```

预期：`--list` 中 `AodLayer` 只有一条，重复进出不增加；显示状态为 `STATE_DOZE` 或 `STATE_DOZE_SUSPEND`；`[AOD]` 日志顺序为 `ON -> DOZE -> DOZE_SUSPEND`，没有卡在 `ON`。

### 7.2 帧率与帧数

```bash
adb shell dumpsys SurfaceFlinger --list | grep -i AodLayer
adb shell dumpsys SurfaceFlinger --latency "AodLayer"
```

`--latency` 输出最多 128 行，每行三个纳秒时间戳，有效行满足「第三个时间戳非 0」。计算口径：

```text
帧数 = 有效行数
时长 = 最后一行第一个时间戳 - 第一行第一个时间戳
平均帧率 = (帧数 - 1) * 1e9 / 时长
```

预期：更新窗口内平均帧率约等于 `persist.sys.sf.demo.aod_fps`；SUSPEND 区间有效行数不增长；1Hz 下 60 秒约 60 帧，偏差不超过 5 帧。

### 7.3 systrace

```bash
adb shell atrace -t 10 -b 8192 gfx sched power freq -o /data/local/tmp/aod.trace
adb pull /data/local/tmp/aod.trace
```

在 Perfetto 中看三件事：`SF.AodPowerMode` 计数变化（需 5.5 补丁）；`SurfaceFlinger` 的 `onMessageRefresh` 频率，SUSPEND 区间应为 0；HWC present fence 是否只在 DOZE 窗口出现。

### 7.4 功耗、残影与触摸

```bash
adb shell dumpsys batterystats --reset
adb shell dumpsys batterystats | grep -A5 "Estimated power use"
adb shell dumpsys input | grep -A5 "FocusedWindow"
adb shell input tap 540 1200
```

口径：灭屏 8 小时记录起止电量与 mAh 估算；残影用固定灰度图在 AOD 前后各截一张，比较同一像素块均值差；AOD 层不应出现在焦点窗口，点击不产生应用层事件。解锁后 200ms 内 `AodLayer` 不可见且无残留 buffer。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| AOD 不显示 | 属性为 0，或 Dream 未启动 | `dumpsys package`、`dumpsys dream` | 置 1，确认 Dream 组件被选中 |
| 显示但常亮不熄 | HWC 不支持 DOZE，被降级为 ON | `dumpsys SurfaceFlinger` 电源模式、HWC 日志 | 换支持 DOZE 的 HWC，或改走 SUSPEND |
| 功耗比亮屏还高 | 停在 DOZE，Scheduler 选了最高刷新率 | `dumpsys SurfaceFlinger`、systrace 看 refresh | 缩短 DOZE 窗口，及时进 SUSPEND |
| 时钟不走 | SUSPEND 下直接绘制，帧卡在队列 | `--latency` 无新增 | 先回 DOZE 再画，画完再 SUSPEND |
| 解锁有残影 | 只 hide 未释放 buffer，或与 keyguard 不同步 | 录屏逐帧看、`--list` 是否仍可见 | hide 后等一帧再退出，必要时 release |
| 黑屏但面板亮 | `dozeScreenBrightness` 为 0 | `dumpsys display` 亮度字段 | 给非 0 亮度，或开启自动亮度 |
| 触摸被拦截 | 图层被配置了 InputWindowInfo | `dumpsys input` 命中测试 | 不设 input 配置，改用 `setDropInputMode` |
| 车机挡倒车影像 | z-order 固定过高 | `dumpsys SurfaceFlinger` 层序 | 由显示策略动态调整 LAYER_Z |
| 开机进入 AOD 无法退出 | 属性持久化且无兜底 | 检查 `persist.sys.sf.demo.aod` | 置 0 重启，代码加超时自动 finish |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 烧屏 | 高 | 静态内容长期固定 | 像素偏移 + 亮度上限 + 内容轮换 |
| 功耗超标 | 高 | DOZE 窗口过长或 HWC 降级 | 最小驻留时间、启动自检 `supportsDoze` |
| 与 SystemUI Doze 冲突 | 中 | 双状态机同时改电源态 | 只做内容层，不改 `dozeScreenState` |
| 图层泄漏 | 中 | 反复创建不释放 | `release` 幂等，1000 次压力测试 |
| 安全 | 中 | 系统级图层被第三方篡改 | 仅 platform 签名，校验调用方 uid |
| 兼容性 | 中 | 不同面板 DOZE 行为差异 | 按 SKU 配置亮度与驻留时间 |

回退步骤：

1. `adb shell setprop persist.sys.sf.demo.aod 0`；
2. `adb shell setprop persist.sys.sf.demo.aod_trace 0`；
3. 若已集成 SystemUI，移除 `AodLayerPart` 注册，保留空实现避免编译断裂；
4. 回滚 SF 补丁，重新编译 `libsurfaceflinger`；
5. 重启后确认 `dumpsys SurfaceFlinger --list` 中无 `AodLayer`。

回退必须做到「不改代码也能关」：所有入口先读属性，属性为 0 直接 return，不创建任何图层。

---

## 十、延伸问答

### Q1：DOZE 和 DOZE_SUSPEND 的本质区别是什么？为什么 AOD 稳态应停在后者？

**考点**：电源状态与 vsync 的关系。

**答案**：

- `DOZE`：HWC 进入低功耗显示态，但 **vsync 保持**。`SurfaceFlinger.cpp` 行 6018-6025 只改 HWC 电源模式；从 SUSPEND 回来还会 `resyncToHardwareVsync`。
- `DOZE_SUSPEND`：`SurfaceFlinger.cpp` 行 6026-6032 关闭硬件 vsync 并 `onScreenReleased`，SF 不再有合成节拍，画面由面板保持。
- 稳态应停在 SUSPEND：持续 DOZE 会让 SF 一直有机会合成，且 `Scheduler.cpp` 行 758-765 在非 normal 状态下反而选最高刷新率，功耗下不来。

**加分项**：`DOZE_SUSPEND` 不是一步到位，`DisplayPowerController` 行 2136-2140 会先设 `STATE_DOZE` 再 suspend，首帧必须在这个窗口完成。

### Q2：为什么 AOSP 的 `DOZE_AOD` 映射到 `STATE_DOZE_SUSPEND`？

**考点**：DozeMachine 状态机设计。

**答案**：

- `DozeMachine.java` 行 133-135 明确把 `DOZE_AOD` 与 `DOZE_AOD_PAUSING` 映射到 `STATE_DOZE_SUSPEND`。
- AOSP 的 AOD 是事件驱动：抬手、通知、分钟跳变时才短暂绘制，其余时间面板自刷新。
- 只有 `DOZE_PULSING`、`DOZE_AOD_DOCKED` 才映射 `STATE_ON`（行 128-131），因为需要持续展示。

**加分项**：这说明「1Hz 常显」是厂商增强，不是 AOSP 默认；定制时要自己补定时与回 DOZE 逻辑。

### Q3：AOD 为什么不能用普通 SurfaceView？请从窗口、进程、电源三个角度回答。

**考点**：图层归属与生命周期。

**答案**：

- 窗口：SurfaceView 的层挂在 Activity 窗口下，灭屏后窗口不可见，层不参与合成；AOD 需要显示级独立层。
- 进程：SurfaceView 依赖应用进程的 Choreographer 与 ViewRootImpl，应用可能被冻结；AOSP 的 `DozeService` 用 `setWindowless(true)`（行 57）跑在常驻 SystemUI。
- 电源：SurfaceView 无法参与 `setDozeScreenState`，也无法感知 SUSPEND；AOD 必须与电源状态机联动。
- 输入：SurfaceView 自动生成 InputWindowInfo，可能拦截触摸；AOD 层不应参与命中测试。

**加分项**：独立图层仍需 `INTERNAL_SYSTEM_WINDOW`，SF 在 `setTransactionState` 行 5101-5103 把权限写入 transaction。

### Q4：AOD 的 1Hz 是怎么实现的？SF 能保证 1Hz 吗？

**考点**：帧率投票与面板能力。

**答案**：

- SF 只能通过 `SurfaceControl.Transaction#setFrameRate`（行 3654）表达意图，最终是否切 1Hz 由 `Scheduler` 与 HWC/panel 决定。
- 在 DOZE 下 `Scheduler` 反而选最高刷新率（行 758-765），不能指望 SF 自动降频。
- 可行方案是「短 DOZE 窗口 + 长 SUSPEND 驻留」，把平均帧率压到 1fps 量级；或者厂商在 HWC 层实现 1Hz LTPO 档位。

**加分项**：`setFrameRate` 对编码器消费的 Surface 无效，只对显示合成生效。

### Q5：如果 HWC 不支持 DOZE，会发生什么？怎么发现？

**考点**：HWC 能力查询与降级。

**答案**：

- `HWComposer.cpp` 行 580-588：`supportsDoze` 为 false 时，模式被改写为 `hal::PowerMode::ON` 再下发。
- 表现是「AOD 看起来正常，但功耗与亮屏一样」；日志里可能只有 HWC error 或完全没有。
- 发现方法：对比 `dumpsys display` 的屏幕状态与 `dumpsys SurfaceFlinger` 的电源模式；打开 5.5 的 `[AOD]` 日志看实际下发的 mode。

**加分项**：`DisplayCapability.DOZE` 在 `DisplayCapability.aidl` 行 54，厂商必须在 HWC 初始化时声明，否则 SF 一定降级。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
