# VSync 与电源管理（功能 07）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与带行号 `nl -ba` 加 `sed` 取得。
> 源码基线为 Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。代码片段首行注释用「相对 AOSP 根路径 + 行号区间」，完整绝对路径示例：`源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`。
> 核心文件：`DisplayHardware/HWComposer.cpp`、`HWComposer.h`、`HWC2.cpp`、`HWC2.h`、`AidlComposerHal.cpp`、`HidlComposerHal.cpp`、`PowerAdvisor.h`、`PowerAdvisor.cpp`；SF 侧 `SurfaceFlinger.cpp`、`SurfaceFlinger.h`、`DisplayDevice.cpp`；调度侧 `Scheduler/Scheduler.cpp`、`VSyncTracker.h`、`VSyncDispatch.h`、`DispSyncSource.cpp`。
> 一句话摘要：**HWC 是 VSync 的唯一硬件源头**——Panel 产生硬件 VSync，Composer HAL 经 `IComposerCallback.onVsync` 上报时间戳，`HWComposer::onVsync` 只做去重，`Scheduler::addResyncSample` 喂给 `VSyncTracker` 与 `VSyncDispatch`，SF 全程只是消费者；`setVsyncEnabled` 是 SF 请求 HWC 开合硬件 VSync 的开关，`setPowerMode` 四态与 `setActiveConfigWithConstraints` 帧率切换都落到 HWC，`PowerAdvisor` 再把合成耗时回灌 ADPF。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本专题回答一个常被讲反的问题：**VSync 到底是谁产生的**。答案是 HWC 侧的显示硬件，不是 SF 的软件定时器。完整链路：

**Panel 硬件刷新 → Composer HAL → `IComposerCallback.onVsync` → AIDL 或 HIDL 回调包装 → `SurfaceFlinger::onComposerHalVsync` → `HWComposer::onVsync` → `Scheduler::addResyncSample` → `VSyncTracker` 建模 → `VSyncDispatch` 定时 → `DispSyncSource` → SF 帧循环**。

| 层次 | 代表方法或类 | 定义位置 | 角色 |
|---|---|---|---|
| 硬件源头 | Panel 与 Composer HAL 内部 | 厂商 HAL，见第 6 章 | 产生真实硬件 VSync 时间戳 |
| HAL 回调契约 | `ComposerCallback` | `HWC2.h:70-82` | 定义 7 个回调含 `onComposerHalVsync` |
| AIDL 回调包装 | `AidlIComposerCallbackWrapper` | `AidlComposerHal.cpp:165-205` | 把 Binder 回调转成 SF 回调 |
| HIDL 回调包装 | `onVsync` 与 `onVsync_2_4` | `HidlComposerHal.cpp:72-89` | 按 2.3 与 2.4 版本分轨上报 |
| SF 消费入口 | `SurfaceFlinger::onComposerHalVsync` | `SurfaceFlinger.cpp:2159-2195` | 三路分发给 DD 与 HWC 与 Scheduler |
| SF 侧去重 | `HWComposer::onVsync` | `HWComposer.cpp:152-182` | 过滤重复时间戳、翻转 atrace |
| 开关 | `HWComposer::setVsyncEnabled` | `HWComposer.cpp:372-393` | 请求 HWC 开合硬件 VSync |
| 调度消费 | `Scheduler::addResyncSample` | `Scheduler/Scheduler.cpp:492-510` | 把时间戳喂进硬件 VSync 模型 |
| 电源 | `HWComposer::setPowerMode` | `HWComposer.cpp:555-603` | ON 与 OFF 与 DOZE 与 DOZE_SUSPEND 四态 |
| 帧率 | `HWComposer::setActiveModeWithConstraints` | `HWComposer.cpp:605-616` | 带约束切 config 并返回时间线 |
| 功耗回灌 | `PowerAdvisor` | `PowerAdvisor.h:37-61` | ADPF PowerHint 会话 |

**分工一句话**：HWC 决定「什么时候有真实 VSync、要不要继续上报、屏是亮是灭、当前刷新率是多少」；SF 决定「拿到时间戳后怎么建模、怎么排下一帧、何时反过来请 HWC 关闭硬件 VSync 省电」。

### 1.2 为什么（Why）——6 个设计要点

1. **硬件时间戳是唯一真值**：`HWComposer.cpp:152` 的 `onVsync` 直接收 `int64_t timestamp`，`SurfaceFlinger.cpp:2191` 才交给 `addResyncSample`；软件模型永远是对硬件采样的拟合，不是源头。证据 `Scheduler/Scheduler.cpp:492-510`。
2. **灭屏亮屏会冒重复事件，必须去重**：`HWComposer.cpp:163-175` 注释明确「有 HWC 在开关屏时用同一 timestamp 上报多个 VSync」，故比对 `displayData.lastHwVsync`（`HWComposer.h:481`），重复则 `return false`（`:171`）。
3. **硬件 VSync 耗电，收敛完就关**：`Scheduler/Scheduler.cpp:408-415` 的 `enableHardwareVsync` 先 `resetModel()`（`:411`）再 `setVsyncEnabled(true)`（`:412`）；`addResyncSample`（`:492-510`）在模型不再需要样本时 `disableHardwareVsync(false)`（`:508`）。**开硬件 VSync 只为让模型重学相位**。
4. **电源与 VSync 强绑定且顺序严格**：`setPowerMode` 在 `OFF` 分支第一步 `setVsyncEnabled(displayId, hal::Vsync::DISABLE)`（`HWComposer.cpp:558-560`）；SF 侧 `SurfaceFlinger.cpp:6013` 先关 VSync、`:6015` 才下电，注释写明「Make sure HWVsync is disabled before turning off the display」。
5. **能力必须先问后做**：`getDisplayVsyncPeriod`（`HWComposer.cpp:333-347`）先判 `isVsyncPeriodSwitchSupported`（`:337`），不支持直接 `INVALID_OPERATION`；`HWC2.cpp:498-530` 的 `setPowerMode` 仅在 `PowerMode::ON`（`:503`）时用 `std::call_once`（`:504`）查一次 `getDisplayCapabilities`（`:507`）。
6. **帧率切换返回时间线而非布尔值**：`HWComposer.cpp:605-616` 出参是 `VsyncPeriodChangeTimeline*`，让 SF 知道新周期「何时生效、是否需补帧」，见 `HWC2.cpp:438-455`。

### 1.3 怎么做（How）

一句话：**HAL 回调把硬件时间戳推上来 → SF 在 `onComposerHalVsync` 三路分发 → 模型收敛后 SF 回调 `setVsyncEnabled(false)` 关硬件 VSync → 亮灭屏走 `setPowerModeInternal` 联动 → 切帧率走 `setActiveConfigWithConstraints` → 每帧合成耗时经 `PowerAdvisor` 回灌**。详见第 2、3、7 章。

### 1.4 VSync 源头与消费链总图

```mermaid
graph TD
    PANEL["Panel 硬件刷新 产生真实 VSync"]
    HAL["Composer HAL 独立进程"]
    CB["IComposerCallback onVsync 回调"]
    WRAP["AIDL 或 HIDL 回调包装"]
    SFCB["SurfaceFlinger onComposerHalVsync 行2159"]
    DD["DisplayDevice onVsync 记时间戳 行264"]
    HWO["HWComposer onVsync 去重 行152"]
    SCH["Scheduler addResyncSample 行492"]
    TRK["VSyncTracker 与 VSyncPredictor 建模"]
    DISP["VSyncDispatch 定时回调"]
    DSS["DispSyncSource 与 EventThread"]
    LOOP["SF commit 与 composite 帧循环"]
    SW["setVsyncEnabled 反向请求开合"]
    PANEL --> HAL --> CB --> WRAP --> SFCB
    SFCB --> DD
    SFCB --> HWO --> SCH --> TRK --> DISP --> DSS --> LOOP
    LOOP -->|模型收敛后请求关闭| SW --> HAL
```

**评述**：注意 `LOOP → SW → HAL` 这条反向箭头——SF 唯一能反过来对源头做的事，就是请求 HWC **开或关** VSync 上报，永远不产生 VSync。这正是「HWC 是源头、SF 是消费者」的图形化定义。

### 1.5 周期数值与演算示例

`VsyncPeriodNanos` 别名见 `Hal.h:50` 与 `ComposerHal.h:81`（均 `using V2_4::VsyncPeriodNanos`），是纳秒整数。`getDisplayVsyncPeriod`（`HWComposer.cpp:333-347`）转成 `nsecs_t` 返回；`DisplayDevice::getVsyncPeriodFromHWC`（`DisplayDevice.cpp:243-256`）查询失败时退回 `getActiveMode()->getFps().getPeriodNsecs()`（`:255`）。

| 刷新率 | 周期纳秒 | 周期毫秒 | 演算 |
|---|---|---|---|
| 60 Hz | 16666666 | 16.667 | `16666666 ÷ 1000000` |
| 90 Hz | 11111111 | 11.111 | 同上 |
| 120 Hz | 8333333 | 8.333 | 同上 |

**演算示例**：60 Hz 切 120 Hz，`HWC2.cpp:454` 的 legacy 回退把 `newVsyncAppliedTimeNanos` 取 `max(now, desiredTimeNanos)` 并把 `refreshRequired` 置 true（`:455`）。`getRefreshTimestamp`（`DisplayDevice.cpp:258-262`）用 `now - ((now - mLastHwVsync) % vsyncPeriodNanos)` 反推周期起点，是「SF 用硬件时间戳而非自己计时」的又一证据。

---

## 2. 核心代码剖析

### 2.1 知识点一：HAL 回调契约与 onVsync 上报

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/AidlComposerHal.cpp 行 186-204 已实测
    ::ndk::ScopedAStatus onVsync(int64_t in_display, int64_t in_timestamp,        // 行 186
                                 int32_t in_vsyncPeriodNanos) override {
        mCallback.onComposerHalVsync(translate<Display>(in_display), in_timestamp,  // 行 188
                                     static_cast<uint32_t>(in_vsyncPeriodNanos));    // 行 189
        return ::ndk::ScopedAStatus::ok();
    }
    ::ndk::ScopedAStatus onVsyncPeriodTimingChanged(                                // 行 193
            int64_t in_display, const AidlVsyncPeriodChangeTimeline& in_updatedTimeline) override {
        mCallback.onComposerHalVsyncPeriodTimingChanged(translate<Display>(in_display),
                                                        translate<V2_4::VsyncPeriodChangeTimeline>(
                                                                in_updatedTimeline)); // 行 195-197
        return ::ndk::ScopedAStatus::ok();
    }
    ::ndk::ScopedAStatus onVsyncIdle(int64_t in_display) override {                 // 行 201
        mCallback.onComposerHalVsyncIdle(translate<Display>(in_display));            // 行 202
        return ::ndk::ScopedAStatus::ok();
    }
```

**讲解**：`HWC2.h:70-82` 是 SF 与 HAL 之间的纯虚回调契约，共 7 个方法；本专题关心 3 个时序回调。注意 `onComposerHalVsync`（`:73-74`）第三参是 `std::optional<hal::VsyncPeriodNanos>`——**周期可选**，只有切帧率时 HAL 才附带。AIDL 轨落点是 `AidlIComposerCallbackWrapper`（`AidlComposerHal.cpp:165-205`，继承 `BnComposerCallback`）：`行 186-191` 把 `in_timestamp` 与 `in_vsyncPeriodNanos` 转成 SF 回调；`行 193-199` 把 `AidlVsyncPeriodChangeTimeline` 翻译回 `V2_4` 结构；`行 201-204` 通知硬件空闲。注册在 `AidlComposer::registerCallback`（`AidlComposerHal.cpp:282-292`，`:290` 调 `registerCallback`）。前一步是 HAL 内部产生事件，后一步是 `SurfaceFlinger::onComposerHalVsync`。HIDL 轨分版本：`HidlComposerHal.cpp:72-79` 的 `onVsync` 仅在 `!mVsyncSwitchingSupported` 时以 `std::nullopt` 上报，`:81-89` 的 `onVsync_2_4` 才带 `VsyncPeriodNanos`，`:91-95` 单独上报时间线。AIDL 与 HIDL 运行期二选一，判定见 `hwc/01_architecture`。

| 事件 | AIDL 回调 | HIDL 回调 | SF 契约 |
|---|---|---|---|
| 硬件 VSync 时间戳 | `AidlComposerHal.cpp:186` | `HidlComposerHal.cpp:72` 与 `:81` | `HWC2.h:73-74` |
| 周期切换时间线 | `AidlComposerHal.cpp:193` | `HidlComposerHal.cpp:91` | `HWC2.h:75-76` |
| 硬件 VSync 空闲 | `AidlComposerHal.cpp:201` | `HidlComposerHal.cpp:97` 为 onSeamlessPossible | `HWC2.h:78` |

**评述**：三个回调里只有 `onVsync` 每帧都来，另两个是「切帧率」与「空闲」的事件型通知。排障时若怀疑 VSync 停了，先看 `onVsync` 是否还上来，再看是不是 SF 自己请求关掉的。

### 2.2 知识点二：SF 侧 onComposerHalVsync 是唯一消费入口

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 2159-2195 已实测
void SurfaceFlinger::onComposerHalVsync(hal::HWDisplayId hwcDisplayId, int64_t timestamp, // 行 2159
                                        std::optional<hal::VsyncPeriodNanos> vsyncPeriod) {
    // ... 行 2161-2169：ATRACE_FORMAT 拼接周期字符串，略
    Mutex::Autolock lock(mStateLock);                                                 // 行 2171
    const auto displayId = getHwComposer().toPhysicalDisplayId(hwcDisplayId);         // 行 2172
    if (displayId) {
        const auto token = getPhysicalDisplayTokenLocked(*displayId);
        const auto display = getDisplayDeviceLocked(token);
        display->onVsync(timestamp);                                                  // 行 2176
    }
    if (!getHwComposer().onVsync(hwcDisplayId, timestamp)) {                         // 行 2179
        return;                                                                       // 行 2180
    }
    const bool isActiveDisplay =
            displayId && getPhysicalDisplayTokenLocked(*displayId) == mActiveDisplayToken; // 行 2183-2184
    if (!isActiveDisplay) {
        // For now, we don't do anything with non active display vsyncs.             // 行 2186
        return;
    }
    bool periodFlushed = false;
    mScheduler->addResyncSample(timestamp, vsyncPeriod, &periodFlushed);              // 行 2191
    if (periodFlushed) {
        modulateVsync(&VsyncModulator::onRefreshRateChangeCompleted);                 // 行 2193
    }
}
```

**讲解**：全篇最该背的一段。**一次硬件回调被三路消费**：① `行 2176` 交给 `DisplayDevice::onVsync`（`DisplayDevice.cpp:264-266`，只做 `mLastHwVsync = timestamp`），供 `getRefreshTimestamp` 反推周期起点；② `行 2179` 交给 `HWComposer::onVsync` 去重与校验，**返回 false 直接 return**（`:2180`），后面 Scheduler 一律不喂样本；③ `行 2191` 把时间戳与可选周期交给 `mScheduler->addResyncSample`，`periodFlushed` 为真时 `行 2193` 调 `modulateVsync` 完成切刷新率后的相位调节。`行 2183-2188` 是常被忽略的闸门：**非 active display 的 VSync 直接丢弃**。前一步是 `AidlComposerHal.cpp:188` 的转调，后一步是 `Scheduler::addResyncSample`（`Scheduler.cpp:492`）。

```mermaid
sequenceDiagram
    participant HAL as Composer HAL
    participant CB as AIDL 回调包装
    participant SF as SurfaceFlinger
    participant DD as DisplayDevice
    participant HWC as HWComposer
    participant SCH as Scheduler
    HAL->>CB: onVsync timestamp 与 period
    CB->>SF: onComposerHalVsync 行2159
    SF->>DD: display onVsync 行2176 记 mLastHwVsync
    SF->>HWC: getHwComposer onVsync 行2179 去重
    HWC-->>SF: false 则直接返回
    SF->>SF: 判定 active display 行2183
    SF->>SCH: addResyncSample 行2191
    SCH-->>SF: periodFlushed 则 modulateVsync 行2193
```

**评述**：`行 2179` 的返回值是「去重闸门」——HWC 在这里行使了源头才有的否决权。SF 没有任何代码能凭空造时间戳，只能接、校验、建模、再决定是否请求关闭上报。

### 2.3 知识点三：HWComposer::onVsync 去重与 setVsyncEnabled 开关

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 152-182 已实测
bool HWComposer::onVsync(hal::HWDisplayId hwcDisplayId, int64_t timestamp) {        // 行 152
    const auto displayId = toPhysicalDisplayId(hwcDisplayId);
    if (!displayId) {
        LOG_HWC_DISPLAY_ERROR(hwcDisplayId, "Invalid HWC display");                  // 行 155
        return false;
    }
    RETURN_IF_INVALID_DISPLAY(*displayId, false);                                    // 行 159
    auto& displayData = mDisplayData[*displayId];
    {
        // 行 163-167：厂商 HWC 在开关屏时用同一 timestamp 连发多个 VSync，此处过滤
        if (timestamp == displayData.lastHwVsync) {                                   // 行 168
            ALOGW("Ignoring duplicate VSYNC event from HWC for display ...");          // 行 169
            return false;                                                             // 行 171
        }
        displayData.lastHwVsync = timestamp;                                          // 行 174
    }
    const auto tag = "HW_VSYNC_" + to_string(*displayId);
    ATRACE_INT(tag.c_str(), displayData.vsyncTraceToggle);                             // 行 178
    displayData.vsyncTraceToggle = !displayData.vsyncTraceToggle;                      // 行 179
    return true;                                                                       // 行 181
}
```

**讲解**：`onVsync`（`:152-182`）不产生任何东西，只做三件事——**句柄合法性校验**（`:153-159`）、**重复时间戳过滤**（`:168-174`）、**atrace 翻转**（`:178-179`）后返回 true。`行 163-167` 是本基线对厂商 bug 的显式防御：若放过去会让 `VSyncTracker` 学到错误相位。`setVsyncEnabled`（`HWComposer.cpp:372-393`）是 SF 侧唯一能反向作用于源头的开关：`行 380` 用**每屏独立的 `vsyncEnabledLock`**（`HWComposer.h:478`），注释说明「必须持锁调进 HWC，且不让 HWC 阻塞影响其他线程」；`行 381-382` 状态相同直接返回避免重复 IPC；`行 386` 转 `HWC2::Display::setVsyncEnabled`（`HWC2.cpp:532-537`）→ `AidlComposer::setVsyncEnabled`（`AidlComposerHal.cpp:592-600`）写 Binder；`行 389` 更新 `DisplayData::vsyncEnabled`（`HWComposer.h:479`，初值 `DISABLE`）。

**开关时机**由 Scheduler 决定：`Scheduler::enableHardwareVsync`（`Scheduler.cpp:408-415`）在 `!mPrimaryHWVsyncEnabled && mHWVsyncAvailable` 时先 `getTracker().resetModel()`（`:411`）再 `mSchedulerCallback.setVsyncEnabled(true)`（`:412`）；`disableHardwareVsync`（`:417-425`）反之。`mSchedulerCallback` 落到 `SurfaceFlinger::setVsyncEnabled`（`SurfaceFlinger.cpp:2248-2260`），它置 `mHWCVsyncPendingState`（`:2253`），仅当 `display->isPoweredOn()` 才调 `setHWCVsyncEnabled`（`:2257`，实现 `SurfaceFlinger.h:1059-1062`）。**屏灭着就绝不重新打开硬件 VSync**。

| DisplayData 字段 | 行号 | 作用 |
|---|---|---|
| `vsyncTraceToggle` | `HWComposer.h:476` | atrace 脉冲翻转 |
| `vsyncEnabledLock` | `HWComposer.h:478` | 每屏独立锁，防 HAL 阻塞扩散 |
| `vsyncEnabled` | `HWComposer.h:479` | 当前开关状态，初值 DISABLE |
| `lastHwVsync` | `HWComposer.h:481` | 上一硬件时间戳，用于去重 |

### 2.4 知识点四：setPowerMode 四态与 SF 联动

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 555-603 已实测
status_t HWComposer::setPowerMode(PhysicalDisplayId displayId, hal::PowerMode mode) { // 行 555
    RETURN_IF_INVALID_DISPLAY(displayId, BAD_INDEX);
    if (mode == hal::PowerMode::OFF) {
        setVsyncEnabled(displayId, hal::Vsync::DISABLE);                                // 行 559 OFF 先关 VSync
    }
    const auto& displayData = mDisplayData[displayId];
    auto& hwcDisplay = displayData.hwcDisplay;
    switch (mode) {
        case hal::PowerMode::OFF:                                                     // 行 565
        case hal::PowerMode::ON:                                                      // 行 566
            ALOGV("setPowerMode: Calling HWC %s", to_string(mode).c_str());             // 行 567
            {
                auto error = hwcDisplay->setPowerMode(mode);                            // 行 569 直接下发
                if (error != hal::Error::NONE) {
                    LOG_HWC_ERROR(("setPowerMode(" + to_string(mode) + ")").c_str(), error, displayId);
                }
            }
            break;
        case hal::PowerMode::DOZE:                                                      // 行 576
        case hal::PowerMode::DOZE_SUSPEND:                                            // 行 577
            {
                bool supportsDoze = false;
                auto error = hwcDisplay->supportsDoze(&supportsDoze);                  // 行 581 问能力
                if (error != hal::Error::NONE) { LOG_HWC_ERROR("supportsDoze", error, displayId); }
                if (!supportsDoze) mode = hal::PowerMode::ON;                           // 行 587 降级为 ON
                error = hwcDisplay->setPowerMode(mode);                                 // 行 590
                if (error != hal::Error::NONE) {
                    LOG_HWC_ERROR(("setPowerMode(" + to_string(mode) + ")").c_str(), error, displayId);
                }
            }
            break;
        default:
            ALOGV("setPowerMode: Not calling HWC");                                      // 行 598
            break;
    }
    return NO_ERROR;                                                                   // 行 602
}
```

**讲解**：四态不是四个等价分支。`OFF` 与 `ON` 走 `行 565-575` 直接 `hwcDisplay->setPowerMode(mode)`；`DOZE` 与 `DOZE_SUSPEND` 走 `行 576-596`，**先 `supportsDoze`（`:581`）问能力，不支持就把 `mode` 降级成 `ON`（`:587`）再下发**——这是 AOD 类低功耗显示能否生效的判定点，硬件不支持时 AOSP 选择退化为常亮而非报错。唯一 VSync 联动是 `行 558-560`：`OFF` 时**先关硬件 VSync 再下电**。`HWC2::Display::setPowerMode`（`HWC2.cpp:498-530`）还藏一个能力冷启动：仅当 `PowerMode::ON`（`:503`）时用 `std::call_once`（`:504`）查 `getDisplayCapabilities`（`:507`），`UNSUPPORTED`（`:514`）就用 `getDozeSupport`（`:521`）补出 `DisplayCapability::DOZE`（`:523`）——**查询时机是首次上电 ON，不是启动时全查**。

| 阶段 | SF 动作（`setPowerModeInternal`，`SurfaceFlinger.cpp:5909`） | 行号 |
|---|---|---|
| 开屏 | `display->setPowerMode(mode)` 与下发 ON | `:5936`、`:5958` |
| 开屏 | `setHWCVsyncEnabled` 恢复待定状态 | `:5960` |
| 开屏 | `onScreenAcquired` 与 `resyncToHardwareVsync(true, refreshRate)` | `:5961-5962` |
| 灭屏 | `disableHardwareVsync(true)` 与 `onScreenReleased` | `:5998-5999` |
| 灭屏 | `setHWCVsyncEnabled(DISABLE)` 先关 VSync | `:6013` |
| 灭屏 | `getHwComposer().setPowerMode(OFF)` 再下电 | `:6015` |
| DOZE | `getHwComposer().setPowerMode(mode)` 单独下发 | `:6020` |

`行 5952-5957` 开屏时还 `setSchedAttr(true)` 与 `setSchedFifo(true)` 提优先级，灭屏 `:5991-5995` 反向复位。**DisplayPowerController 联动**：Java 侧经 `DisplayManagerService` 与 `SurfaceControl` 的 display power 通道最终调到 `setPowerModeInternal`；本基线未实测 Java 侧具体文件与行号，**需核实**，只给方法级描述，不编造行号。

```mermaid
stateDiagram-v2
    [*] --> OFF: 灭屏
    OFF --> ON: 行5958 下发 ON 与 行5962 resyncToHardwareVsync
    ON --> DOZE: 行6020 下发 DOZE
    ON --> DOZE_SUSPEND: 行6020 下发 DOZE_SUSPEND
    DOZE --> ON: 恢复
    DOZE_SUSPEND --> ON: 恢复
    ON --> OFF: 行6013 先关 VSync 再 行6015 下电
    DOZE --> OFF: 关屏
```

**评述**：开屏 `行 5962` 的 `resyncToHardwareVsync` 会重新请求打开硬件 VSync 让模型重学相位——正好解释 1.2 要点 3。「双保险」关 VSync（SF `:6013` 与 HWC `:559`）不是重复代码，因为 `setPowerMode` 也可能被 SF 之外路径直接调用。

### 2.5 知识点五：帧率切换、VsyncPeriodNanos 与 getDisplayCapabilities

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 605-616 已实测
status_t HWComposer::setActiveModeWithConstraints(                                   // 行 605
        PhysicalDisplayId displayId, hal::HWConfigId hwcModeId,
        const hal::VsyncPeriodChangeConstraints& constraints,
        hal::VsyncPeriodChangeTimeline* outTimeline) {
    RETURN_IF_INVALID_DISPLAY(displayId, BAD_INDEX);
    auto error = mDisplayData[displayId].hwcDisplay->setActiveConfigWithConstraints(     // 行 611
                                                                                    hwcModeId,
                                                                                    constraints,
                                                                                    outTimeline);
    RETURN_IF_HWC_ERROR(error, displayId, UNKNOWN_ERROR);
    return NO_ERROR;
}
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 333-347 已实测
status_t HWComposer::getDisplayVsyncPeriod(PhysicalDisplayId displayId,                // 行 333
                                           nsecs_t* outVsyncPeriod) const {
    RETURN_IF_INVALID_DISPLAY(displayId, 0);
    if (!isVsyncPeriodSwitchSupported(displayId)) return INVALID_OPERATION;           // 行 337 先问能力
    const auto hwcId = *fromPhysicalDisplayId(displayId);
    Hwc2::VsyncPeriodNanos vsyncPeriodNanos = 0;                                       // 行 341
    auto error =
            static_cast<hal::Error>(mComposer->getDisplayVsyncPeriod(hwcId, &vsyncPeriodNanos)); // 行 343
    RETURN_IF_HWC_ERROR(error, displayId, 0);
    *outVsyncPeriod = static_cast<nsecs_t>(vsyncPeriodNanos);                          // 行 345
    return NO_ERROR;
}
// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 446-455 已实测
    // Use legacy setActiveConfig instead
    ALOGV("fallback to legacy setActiveConfig");                                        // 行 447
    const auto now = systemTime();
    if (constraints.desiredTimeNanos > now || constraints.seamlessRequired) {
        ALOGE("setActiveConfigWithConstraints received constraints that can't be satisfied"); // 行 450
    }
    auto intError_2_4 = mComposer.setActiveConfig(mId, configId);                     // 行 453 legacy 回退
    outTimeline->newVsyncAppliedTimeNanos = std::max(now, constraints.desiredTimeNanos); // 行 454
    outTimeline->refreshRequired = true;                                               // 行 455
```

**讲解**：帧率切换在 HWC 侧完整落地是 `setActiveModeWithConstraints`（`:605-616`）→ `HWC2::Display::setActiveConfigWithConstraints`（`HWC2.cpp:427-455`）→ `AidlComposer::setActiveConfigWithConstraints`（`AidlComposerHal.cpp:985-1000`，`:992` 拼 `translate<AidlVsyncPeriodChangeConstraints>`）。`HWC2.cpp:432` 先判 `isVsyncPeriodSwitchSupported()`（实现 `:144-148`，实为查 `OptionalFeature::RefreshRateSwitching`）：支持就填 `desiredTimeNanos` 与 `seamlessRequired`（`:434-435`）并取回 `VsyncPeriodChangeTimeline`（`:438-442`）；**不支持则走 `行 446-455` 的 legacy `setActiveConfig` 回退**，并保守地把 `refreshRequired` 置 true。`VsyncPeriodNanos` 读取双向：回调里 HAL 主动带周期（`AidlComposerHal.cpp:186-189`），SF 也可主动查——`getDisplayVsyncPeriod`（`:333-347`）→ `AidlComposerHal.cpp:973-978` → `DisplayDevice::getVsyncPeriodFromHWC`（`DisplayDevice.cpp:243-256`）→ `SurfaceFlinger::getVsyncPeriodFromHWC`（`SurfaceFlinger.cpp:2151-2156`），前置条件是 `行 337` 能力判定。`getModes`（`HWComposer.cpp:267-293`）走另一路：用 `hal::Attribute::VSYNC_PERIOD`（`:285`）读每个模式的静态周期——**这是「配置表里的周期」，与 `getDisplayVsyncPeriod` 的「当前实时周期」是两个口径**，排障不能混。

| 环节 | 方法 | 行号 | 口径 |
|---|---|---|---|
| 静态模式周期 | `getModes` 读 VSYNC_PERIOD 属性 | `HWComposer.cpp:285` | 配置表 |
| 当前实时周期 | `getDisplayVsyncPeriod` | `HWComposer.cpp:333` | 运行时查询 |
| 回调附带周期 | `onVsync` 第三参 | `HWC2.h:73-74` | HAL 主动上报 |
| 切帧率约束 | `setActiveConfigWithConstraints` | `HWC2.cpp:427` | desiredTimeNanos 与 seamlessRequired |
| 能力查询 | `getDisplayCapabilities` | `HWC2.cpp:507` | 首次 ON 时 call_once |

**评述**：`addResyncSample` 的 `periodFlushed` 出参（`SurfaceFlinger.cpp:2190-2193`）就是「切周期后模型已刷新」的信号，与 `onVsyncPeriodTimingChanged`（`AidlComposerHal.cpp:193`）共同构成帧率切换闭环。

### 2.6 知识点六：PowerAdvisor 与 PowerHint 会话

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/PowerAdvisor.h 行 41-53 已实测
class PowerAdvisor {
public:
    virtual ~PowerAdvisor();
    virtual void init() = 0;                                                             // 行 42
    virtual void onBootFinished() = 0;                                                   // 行 43
    virtual void setExpensiveRenderingExpected(DisplayId displayId, bool expected) = 0; // 行 44
    virtual bool isUsingExpensiveRendering() = 0;                                        // 行 45
    virtual void notifyDisplayUpdateImminent() = 0;                                    // 行 46
    virtual bool usePowerHintSession() = 0;                                            // 行 47
    virtual bool supportsPowerHintSession() = 0;                                       // 行 48
    virtual bool isPowerHintSessionRunning() = 0;                                      // 行 49
    virtual void setTargetWorkDuration(int64_t targetDurationNanos) = 0;               // 行 50
    virtual void sendActualWorkDuration(int64_t actualDurationNanos, nsecs_t timestamp) = 0; // 行 51
    virtual void enablePowerHint(bool enabled) = 0;                                   // 行 52
    virtual bool startPowerHintSession(const std::vector<int32_t>& threadIds) = 0;     // 行 53
};
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 2404-2426、2849-2853 已实测
    mPowerHintSessionData.sessionEnabled = mPowerAdvisor->usePowerHintSession();      // 行 2405
    if (mPowerHintSessionData.sessionEnabled) {
        mPowerHintSessionData.commitStart = systemTime();                               // 行 2407
    }
    // ... 行 2410-2421：expectedPresentTime 与 scheduledPresentTime，略
    if (mPowerHintSessionData.sessionEnabled) {
        mPowerAdvisor->setTargetWorkDuration(mExpectedPresentTime -
                                             mPowerHintSessionData.commitStart);        // 行 2424-2425
    }
    // ... 行 2637-2639：compositeStart；行 2729-2730：presentEnd
    if (mPowerHintSessionData.sessionEnabled) {                                         // 行 2850
        const nsecs_t flingerDuration =
                (mPowerHintSessionData.presentEnd - mPowerHintSessionData.commitStart); // 行 2851-2852
        mPowerAdvisor->sendActualWorkDuration(flingerDuration, mPowerHintSessionData.presentEnd); // 行 2853
    }
```

**讲解**：`PowerAdvisor`（`PowerAdvisor.h:37-61` 抽象、`:67` `impl::PowerAdvisor final`）是「包着 IPower HAL 的功耗提示包装器」（`:65-66` 注释），把**每帧合成实际耗时**回灌 ADPF，让调度器提前给 SF 与 RenderEngine 线程提频。会话生命周期：`SurfaceFlinger.cpp:787` `onBootFinished` → `:788` 读 `mFlagManager.use_adpf_cpu_hint()` → `:789` `enablePowerHint` → `:790` `usePowerHintSession` → `:793-802` 收集 `gettid()` 与 `getRenderEngineTid()` 后 `:800` `startPowerHintSession(tidList)`。一帧内三段计时：`行 2407` 记 `commitStart`、`:2638` 记 `compositeStart`、`:2730` 记 `presentEnd`；`行 2424-2425` 用 `mExpectedPresentTime - commitStart` 作为**目标时长**下发，`行 2851-2853` 用 `presentEnd - commitStart` 作为**实际时长**上报。实现侧 `PowerAdvisor.cpp:206-218` 会减去 `kTargetSafetyMargin`（`:215`），`:220-232` 在 `!mBootFinished` 或未启用会话时跳过（`:221-224`）。

| 时间点 | 字段 | 行号 | 用途 |
|---|---|---|---|
| 帧开始 | `sessionEnabled` | `SurfaceFlinger.cpp:2405` | 整帧只判一次，保证一致性 |
| commit | `commitStart` | `:2407` | 目标与实际时长的基准 |
| composite | `compositeStart` | `:2638` | 合成阶段起点 |
| present | `presentEnd` | `:2730` | 帧结束时间戳 |
| 上报 | `flingerDuration` | `:2851-2852` | `presentEnd - commitStart` |

**演算示例**：60 Hz 一帧 16.667 ms，若 `expectedPresentTime - commitStart = 12 ms`，`setTargetWorkDuration` 下发约 `12 ms - 安全边界`；若实测 `presentEnd - commitStart = 14 ms`，`sendActualWorkDuration(14 ms, presentEnd)` 上报，ADPF 据此判断下一帧是否提频。**这与 `setVsyncEnabled` 是完全不同的功耗方向**：前者防「CPU 来不及」的卡顿，后者省「硬件 VSync 上报」的电。`PowerAdvisor.h:65-66` 明说它「考虑系统完整状态再发 hint」，故 `PowerAdvisor.cpp:187` 的 `usePowerHintSession()` 综合开关、HAL 支持与会话状态，不是简单读属性。厂商定制常在这里加场景白名单，见 `hwc/08_customization`。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 一帧 VSync 从 HAL 到 SF 的主链路

```mermaid
sequenceDiagram
    participant PANEL as Panel 硬件
    participant HAL as Composer HAL
    participant CB as IComposerCallback
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant SCH as Scheduler
    participant TRK as VSyncTracker
    participant DISP as VSyncDispatch
    participant DSS as DispSyncSource
    PANEL->>HAL: 硬件刷新产生 VSync
    HAL->>CB: onVsync timestamp 与可选 period
    CB->>SF: onComposerHalVsync 行2159
    SF->>SF: DisplayDevice onVsync 行2176 记时间戳
    SF->>HWC: HWComposer onVsync 行2179 去重
    HWC-->>SF: false 则直接返回
    SF->>SCH: addResyncSample 行2191
    SCH->>TRK: getController addHwVsyncTimestamp 行500
    TRK-->>SCH: needsMoreSamples 决定是否继续开硬件 VSync
    SCH->>SF: 收敛则 setVsyncEnabled false 行508
    SF->>HWC: setVsyncEnabled 行372 关源头
    TRK->>DISP: 相位模型就绪
    DISP->>DSS: 定时回调 schedule 行127
    DSS->>SF: onVsyncCallback 行203 唤醒帧循环
    SF->>SF: commit 与 composite 合成一帧
```

**评述**：最反直觉的是 `SCH → SF → HWC` 那段——**SF 主动请求源头关闭上报**，因为硬件 VSync 持续上报耗电，模型收敛后交给软件 `VSyncDispatch` 定时即可。只有重新亮屏或切刷新率时才再次 `enableHardwareVsync`（`Scheduler.cpp:408`）。电源四态的分支流转见 2.4 的 `stateDiagram-v2`，其中 OFF 存在「双保险」——SF 侧 `SurfaceFlinger.cpp:6013` 关一次、HWC 侧 `HWComposer.cpp:559` 再关一次；Java 侧 `DisplayPowerController` 到 SF 的具体调用链**需核实**，只标方法级入口。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. VSync 到底是谁产生的，SF 扮演什么角色？
**常考厂商**：华为 / 小米 / OPPO / 字节
**考点**：源头与消费者边界
**答案**：源头是 HWC 侧的 Panel 硬件，经 Composer HAL 的 `IComposerCallback.onVsync` 上报 `timestamp`（`AidlComposerHal.cpp:186-189`、`HidlComposerHal.cpp:72-89`）。SF 唯一入口 `SurfaceFlinger::onComposerHalVsync`（`SurfaceFlinger.cpp:2159-2195`）只把时间戳分发给 DisplayDevice（`:2176`）、HWComposer 去重（`:2179`）与 Scheduler 建模（`:2191`）。SF 唯一能反向做的是 `setVsyncEnabled`（`HWComposer.cpp:372`）请求开合上报，从不产生 VSync。
**加分项 / 追问**：「SF 的 EventThread 是不是源头？」→ 不是，`DispSyncSource::onVsyncCallback`（`DispSyncSource.cpp:203`）消费软件定时，后者由 `VSyncTracker`（`VSyncTracker.h:42`）用硬件采样拟合。

### Q2. onComposerHalVsync 里为什么调两次看似相关的 onVsync？
**常考厂商**：小米 / vivo / 荣耀
**考点**：三路消费的职责分离
**答案**：`SurfaceFlinger.cpp:2176` 是 `DisplayDevice::onVsync`（`DisplayDevice.cpp:264-266`，只记 `mLastHwVsync`）；`:2179` 是 `HWComposer::onVsync`（`HWComposer.cpp:152-182`，去重校验并返回 bool）。前者服务于 `getRefreshTimestamp`（`DisplayDevice.cpp:258-262`），后者决定 `:2180` 是否直接 return 以及后面要不要喂 Scheduler。名字相同、对象不同、职责不同。
**加分项 / 追问**：「返回 false 会怎样？」→ `行 2180` 直接返回，`addResyncSample` 不执行，重复事件不进模型。

### Q3. HWComposer::onVsync 为什么要过滤重复时间戳？
**常考厂商**：OPPO / 车厂 / 腾讯
**考点**：厂商 bug 防御
**答案**：`HWComposer.cpp:163-167` 注释明确「有 HWC 在开关屏时用同一 timestamp 上报多个 VSync，是 HWC 实现的 bug，但在此过滤以免破坏下游」。实现是 `行 168` 比对 `displayData.lastHwVsync`（`HWComposer.h:481`），命中 `行 169` 打 `ALOGW`、`行 171` 返回 false；否则 `行 174` 记录新值并 `行 178-179` 翻转 atrace 脉冲。
**加分项 / 追问**：「为什么放在 HWComposer 而不是 SF？」→ `DisplayData` 按屏存（`HWComposer.h:494`），去重状态天然属于 HWC 封装层。

### Q4. setVsyncEnabled 什么时候开、什么时候关？
**常考厂商**：华为 / 字节 / 大疆
**考点**：按需开关与省电动机
**答案**：开——`Scheduler::enableHardwareVsync`（`Scheduler.cpp:408-415`）需要重新建模时先 `resetModel()`（`:411`）再 `setVsyncEnabled(true)`（`:412`），场景含亮屏 `resyncToHardwareVsync`（`SurfaceFlinger.cpp:5962`）、切刷新率、模型误差过大。关——`addResyncSample` 收敛后 `disableHardwareVsync(false)`（`Scheduler.cpp:508`），以及灭屏 `HWComposer.cpp:559` 的强制 `DISABLE`。
**加分项 / 追问**：「状态相同还发 IPC 吗？」→ 不发，`HWComposer.cpp:381-382` 直接返回；`行 380` 用每屏独立 `vsyncEnabledLock` 防 HAL 阻塞扩散。

### Q5. SF 的 setVsyncEnabled 与 setHWCVsyncEnabled 有什么区别？
**常考厂商**：小米 / 荣耀 / 快手
**考点**：Scheduler 回调到 HWC 的转发链
**答案**：`SurfaceFlinger::setVsyncEnabled`（`SurfaceFlinger.cpp:2248-2260`，`SurfaceFlinger.h:738` 声明）是 Scheduler 回调实现，在主线程 schedule 里置 `mHWCVsyncPendingState`（`:2253`），**仅当 `display->isPoweredOn()`** 才调 `setHWCVsyncEnabled`（`:2257`）；后者定义在 `SurfaceFlinger.h:1059-1062`，记 `mLastHWCVsyncState` 后转 `getHwComposer().setVsyncEnabled(id, enabled)`。前者策略判定，后者转发。
**加分项 / 追问**：「屏灭着 SF 请求开会怎样？」→ `行 2255-2256` 的 `isPoweredOn()` 为假，不下发，只留 `pendingState`，等 `行 5960` 开屏补上。

### Q6. VSyncTracker、VSyncDispatch、DispSyncSource 三者分别干什么？
**常考厂商**：字节 / OPPO / 车厂
**考点**：调度三层职责
**答案**：`VSyncTracker`（`Scheduler/VSyncTracker.h:30`）用硬件采样拟合相位，接口 `addVsyncTimestamp`（`:42`）、`nextAnticipatedVSyncTimeFrom`（`:53`）、`currentPeriod`（`:60`）、`resetModel`（`:70`）；`VSyncDispatch`（`Scheduler/VSyncDispatch.h:36`）按相位**定时回调**，接口 `registerCallback`（`:65`）、`schedule`（`:127`）、`cancel`（`:136`）；`DispSyncSource`（`Scheduler/DispSyncSource.cpp:160-203`）把 dispatch 回调包成 `onVsyncCallback`（`:203`）驱动 `mCallbackRepeater`（`:160-162`）唤醒 EventThread。
**加分项 / 追问**：「`resetModel` 在哪被调？」→ `Scheduler::enableHardwareVsync` 的 `Scheduler.cpp:411`，每次重新开硬件 VSync 前清空旧模型。

### Q7. addResyncSample 的 periodFlushed 是什么，谁消费？
**常考厂商**：华为 / 腾讯 / 车厂
**考点**：帧率切换闭环
**答案**：`Scheduler::addResyncSample`（`Scheduler.cpp:492-510`）第三参 `bool* periodFlushed`（`:492`），在 `mPrimaryHWVsyncEnabled` 时传给 `mVsyncSchedule->getController().addHwVsyncTimestamp(timestamp, hwcVsyncPeriod, periodFlushed)`（`:500`）；`needsHwVsync` 决定 `:506` 继续开还是 `:508` 关闭硬件 VSync。上游 `SurfaceFlinger.cpp:2190-2193` 在 `periodFlushed` 为真时调 `modulateVsync(&VsyncModulator::onRefreshRateChangeCompleted)`，完成切刷新率后的相位调节。
**加分项 / 追问**：「非主屏 VSync 会进这里吗？」→ 不会，`SurfaceFlinger.cpp:2183-2188` 的 `isActiveDisplay` 判定直接丢弃。

### Q8. setPowerMode 四种模式在 HWC 侧分别怎么处理？
**常考厂商**：小米 / OPPO / vivo / 车厂
**考点**：四态分支与能力降级
**答案**：`HWComposer::setPowerMode`（`HWComposer.cpp:555-603`）：`OFF` 先 `setVsyncEnabled(DISABLE)`（`:559`），`OFF` 与 `ON` 共用 `行 565-575` 直接 `hwcDisplay->setPowerMode(mode)`（`:569`）；`DOZE` 与 `DOZE_SUSPEND` 走 `行 576-596`，先 `supportsDoze`（`:581`），不支持则 `mode = PowerMode::ON`（`:587`）再下发（`:590`）；`default` 只打日志不下发（`:598`）。
**加分项 / 追问**：「DOZE 不支持为什么不报错？」→ AOSP 退化为常亮以保证 AOD 内容仍可见；`HWC2.cpp:503-526` 首次 ON 时 `call_once` 查 `getDisplayCapabilities`，`UNSUPPORTED` 时用 `getDozeSupport`（`:521`）补 `DisplayCapability::DOZE`（`:523`）。

### Q9. 灭屏时为什么坚持「先关 VSync 再下电」？
**常考厂商**：华为 / 车厂 / 大疆
**考点**：顺序约束
**答案**：`SurfaceFlinger.cpp:6012-6015` 注释原文「Make sure HWVsync is disabled before turning off the display」：`:6013` `setHWCVsyncEnabled(DISABLE)`、`:6015` 才 `getHwComposer().setPowerMode(OFF)`；HWC 侧 `HWComposer.cpp:558-560` 又独立保证一次。屏下电后硬件不再产生稳定 VSync，若不停上报会让 `VSyncTracker` 学到脏样本，亮屏相位错乱。`行 5998-5999` 还先 `disableHardwareVsync(true)` 与 `onScreenReleased`。
**加分项 / 追问**：「开屏顺序呢？」→ `:5958` 下发 ON、`:5960` 恢复待定 VSync 状态、`:5962` `resyncToHardwareVsync` 重开硬件 VSync 学相位。

### Q10. 帧率切换在 HWC 侧怎么落地，VsyncPeriodNanos 从哪来？
**常考厂商**：字节 / 荣耀 / 车厂 / 腾讯
**考点**：帧率切换全链
**答案**：`HWComposer::setActiveModeWithConstraints`（`HWComposer.cpp:605-616`）→ `:611` 调 `hwcDisplay->setActiveConfigWithConstraints` → `HWC2.cpp:427-455` 判 `isVsyncPeriodSwitchSupported`（`:432`，实现 `:144-148` 查 `RefreshRateSwitching`），支持则回填 `VsyncPeriodChangeTimeline`（`:438-442`），不支持走 `:453` 的 legacy `setActiveConfig` 并把 `refreshRequired` 置 true（`:455`）→ `AidlComposerHal.cpp:985-1000` 写 Binder。`VsyncPeriodNanos` 别名在 `Hal.h:50` 与 `ComposerHal.h:81`，三条来源：回调第三参（`HWC2.h:73-74`）、`getDisplayVsyncPeriod`（`HWComposer.cpp:333-347`）、`getModes` 的 `VSYNC_PERIOD` 属性（`:285`）。
**加分项 / 追问**：「两条周期口径会打架吗？」→ 会，`getModes` 是配置表静态值，`getDisplayVsyncPeriod` 是当前实时值；`DisplayDevice::getVsyncPeriodFromHWC`（`DisplayDevice.cpp:243-256`）仅在查询失败时退回 `getFps().getPeriodNsecs()`（`:255`）。

---

## 5. 新手阅读指引

### 第 1 阶段：鸟瞰

#### 第 1 步：先建立「源头与消费者」坐标系
- **读什么**：本文 1.1 与 1.4；`HWC2.h:65-82`；`AidlComposerHal.cpp:165-205`。
- **为什么读**：不先分清谁产生 VSync，后面行号会串成「SF 自己计时」的错误模型。
- **答案要点**：① 源头是 Panel 与 Composer HAL；② `ComposerCallback` 是 7 个纯虚回调契约；③ AIDL 与 HIDL 运行期二选一；④ 周期是 `std::optional`，切帧率才带。
- **自测**：`onVsyncIdle` 是每帧都来的回调吗？

#### 第 2 步：记住三路消费的分工
- **读什么**：`SurfaceFlinger.cpp:2159-2195`；`DisplayDevice.cpp:243-266`。
- **为什么读**：一次回调分三路是本专题主骨架。
- **答案要点**：DisplayDevice 记时间戳、HWComposer 去重、Scheduler 建模；`行 2179` 返回 false 短路后两路；`行 2183` 非活动屏丢弃。
- **自测**：`periodFlushed` 为真时 SF 调什么？

### 第 2 阶段：主链路

#### 第 3 步：从 HAL 回调跟到 Scheduler 建模
- **读什么**：`AidlComposerHal.cpp:186-191`、`:282-292`；`SurfaceFlinger.cpp:2159-2195`；`Scheduler/Scheduler.cpp:492-510`；`VSyncTracker.h:30-82`；`VSyncDispatch.h:36-136`。
- **为什么读**：把「上报 → 分发 → 采样 → 建模 → 定时」一次走通。
- **答案要点**：`addResyncSample` 只在 `mPrimaryHWVsyncEnabled` 时喂 `addHwVsyncTimestamp`（`:500`）；`needsHwVsync` 决定 `:506` 或 `:508`；`VSyncTracker` 的 `addVsyncTimestamp`（`:42`）与 `resetModel`（`:70`）对应采样与重置。
- **自测**：`enableHardwareVsync` 为什么要先 `resetModel()`？

#### 第 4 步：跟一遍反向开关链
- **读什么**：`Scheduler/Scheduler.cpp:408-425`；`SurfaceFlinger.cpp:2248-2260`；`SurfaceFlinger.h:1059-1062`；`HWComposer.cpp:372-393`；`AidlComposerHal.cpp:592-600`。
- **为什么读**：理解「消费者如何请求源头开合」这一唯一反向边。
- **答案要点**：Scheduler 回调 → SF 判 `isPoweredOn()` → `setHWCVsyncEnabled` → `HWComposer::setVsyncEnabled` 去重加锁 → `HWC2::Display` → `AidlComposer` Binder。
- **自测**：屏灭着时 `mHWCVsyncPendingState` 会被立刻下发吗？

### 第 3 阶段：细节与电源帧率

#### 第 5 步：读 setPowerMode 四态与 SF 联动
- **读什么**：`HWComposer.cpp:555-603`；`HWC2.cpp:498-530`；`SurfaceFlinger.cpp:5909-6028`；`PowerAdvisor.h:37-102`。
- **为什么读**：电源、能力查询、DOZE 降级、功耗回灌都在这里。
- **答案要点**：OFF 双保险关 VSync；DOZE 先问 `supportsDoze` 再决定是否降级 ON；`getDisplayCapabilities` 首次 ON 时 `call_once`；开屏 `行 5962` 重新 resync；PowerHint 三段计时 `2407`/`2638`/`2730`。
- **自测**：`getDisplayCapabilities` 是启动时全量查的吗？

#### 第 6 步：读帧率切换与周期口径
- **读什么**：`HWComposer.cpp:267-293`、`:328-347`、`:605-616`；`HWC2.cpp:144-148`、`:427-455`；`AidlComposerHal.cpp:973-1000`。
- **为什么读**：区分静态配置周期与运行时实时周期。
- **答案要点**：`isVsyncPeriodSwitchSupported` 是前置闸门；不支持走 legacy；时间线三字段；`getRefreshTimestamp` 用最近硬件时间戳反推周期起点。
- **自测**：60 Hz 的 `VsyncPeriodNanos` 是多少纳秒？

### 第 4 阶段：动手验证

```bash
adb shell dumpsys SurfaceFlinger --display-id
adb shell dumpsys SurfaceFlinger | grep -iE "VSYNC|refresh rate|vsync period|power mode"
adb shell logcat -d -s SurfaceFlinger | grep -iE "Ignoring duplicate VSYNC|Setting power mode|Power hint"
```

- **自测**：抓 `HW_VSYNC_ON_xxx` 的 atrace 脉冲（`HWComposer.cpp:391-392`），静止时应当只有零星脉冲——这是模型收敛后关闭硬件 VSync 的证据；`dumpsys SurfaceFlinger` 具体参数以设备实测为准。

---

## 6. 边界说明

### 深入分析（强耦合的 Native/跨进程环节）

- **Composer HAL 内部如何产生 VSync**：`HWC2.h:65-69` 只说明回调一般在 hwbinder 线程、首次注册时 hotplug 同步触发；硬件 VSync 由 Panel 与 DRM KMS 驱动产生、HAL 如何封装成 `IComposerCallback.onVsync` 属厂商实现与内核驱动边界。本专题只描述 SF 侧调用点与回调语义，**HAL 内部实现需核实**，不猜测。
- **VSyncTracker 拟合算法**：`Scheduler/VSyncTracker.h:42-80` 只给接口，`VSyncPredictor` 回归模型与 `VSyncDispatchTimerQueue` 定时器实现属调度器内部，见 `sf/03_vsync_sync`。
- **DisplayPowerController 到 SF 的 Java 链路**：`SurfaceFlinger.cpp:5909` 的 `setPowerModeInternal` 是 Native 唯一落点，Java 侧经 `DisplayManagerService` 与 `SurfaceControl` 的具体调用文件与行号**本基线未实测，需核实**，只给方法级描述，不编造行号。
- **IPower HAL 与 ADPF**：`PowerAdvisor.h:65-66` 说明它是 IPower HAL 包装器，`PowerAdvisor.cpp:206-232` 只描述时长下发点；ADPF 会话如何调频属内核与 power HAL 边界。
- **回调线程与锁**：`HWC2.h:65-69` 说明回调一般来自 hwbinder 线程；`SurfaceFlinger.cpp:2171` 用 `Mutex::Autolock` 保护状态，`HWComposer.cpp:380` 用每屏 `vsyncEnabledLock` 防 HAL 阻塞扩散。

### 简要说明（弱相关）

- 虚拟屏不接硬件 VSync，见 `hwc/06_virtual_display`；虚拟屏开关 `SurfaceFlinger.cpp:916-924`。
- 合成主链三段式握手见 `hwc/04_validate_present`；合成类型与 GPU 回退见 `hwc/05_composition_decision`。
- WMS 提交的 `setFrameRate` 请求最终经 SF 刷新率策略影响 `setActiveConfigWithConstraints`，Java 侧细节见 `wms/13_customization`。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 VSync 与电源管理"]
    SF["SurfaceFlinger 帧循环与 setPowerModeInternal"]
    SCH["Scheduler VSyncTracker 与 VSyncDispatch"]
    WMS["WMS 窗口属性与 setFrameRate 请求"]
    AMS["AMS 与 Activity 显示策略"]
    IMS["InputManagerService 输入分发"]
    DPC["DisplayPowerController 电源策略"]
    PA["PowerAdvisor 与 IPower HAL"]
    HAL["Composer HAL AIDL 或 HIDL"]
    PANEL["Panel 与 DRM KMS 驱动"]
    SELF -->|被 onComposerHalVsync 消费 行2159| SF
    SF -->|addResyncSample 行2191| SCH
    SCH -->|setVsyncEnabled 反向请求| SELF
    SELF -->|setVsyncEnabled 与 setPowerMode| HAL
    HAL -->|驱动刷新与产生 VSync| PANEL
    DPC -->|电源模式请求 需核实| SF
    WMS -->|帧率与层属性| SF
    AMS -->|经 WMS 间接影响| WMS
    SF -->|buildWindowInfos 行3951| IMS
    SELF -->|合成耗时回灌| PA
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger | `SurfaceFlinger.cpp:2159` 消费回调、`:5909` 电源联动、`:2248` VSync 开关 | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 帧循环、Display 事务、电源状态机 |
| Scheduler | `Scheduler.cpp:492` 采样、`:408` 与 `:417` 开合硬件 VSync | `.../surfaceflinger/Scheduler/Scheduler.cpp`、`VSyncTracker.h`、`VSyncDispatch.h` | 相位建模、软件定时、EventThread 唤醒 |
| DisplayPowerController | Java 侧电源策略经 SurfaceControl 落到 `setPowerModeInternal`，链路**需核实** | 方法级描述，见 7.3 | 亮灭屏、AOD 与 doze 策略决策 |
| PowerAdvisor | `PowerAdvisor.h:37-61` 接口、`SurfaceFlinger.cpp:2405-2853` 计时 | `.../surfaceflinger/DisplayHardware/PowerAdvisor.cpp` | ADPF PowerHint 会话与 CPU 提频 |
| WindowManagerService | 层属性与 `setFrameRate` 请求影响刷新率目标 | `frameworks/native/libs/gui/SurfaceComposerClient.cpp` | 窗口属性，间接驱动帧率切换 |
| InputManagerService | `SurfaceFlinger.cpp:3951-3974` `buildWindowInfos` 按 layerStack 归并窗口信息 | `SurfaceFlinger.cpp:3956`、`DisplayDevice.h:117` | 输入目标 display 判定 |
| AMS 与 ATMS | 不直接调用 HWC；经 Activity 显示策略与 WMS 多屏决策间接影响刷新率需求 | 方法级描述，见 7.3 | 组件生命周期与前台应用判定 |
| Composer HAL | `AidlComposerHal.cpp:186` 回调、`:592` 开关、`:985` 切帧率 | `AidlComposerHal.cpp`、`HidlComposerHal.cpp` | 硬件 VSync 事件源、电源与 config 执行 |

### 7.3 逐模块业务说明

**Composer HAL 与 Panel（源头）**：产生真实硬件 VSync 时间戳，执行 `setVsyncEnabled`、`setPowerMode`、`setActiveConfigWithConstraints`，并通过 `onVsyncPeriodTimingChanged` 回报周期切换结果。业务边界：**一切「真实时间与硬件状态」归这一层**，SF 不感知、也不能伪造。

**SurfaceFlinger（编排者）**：`SurfaceFlinger.cpp:2159` 三路分发硬件回调，`:5909` 把电源模式翻译成 HWC 调用与 Scheduler 联动，`:2248` 实现 Scheduler 的 VSync 开关回调。业务边界：SF 管「拿到时间戳后做什么、何时反过来请源头停」，不管时间戳怎么来的。

**Scheduler（消费者核心）**：`Scheduler.cpp:492-510` 把采样喂给 `VsyncSchedule->getController()`，`:408-425` 决定开合硬件 VSync，`VSyncDispatch::schedule`（`VSyncDispatch.h:127`）驱动软件定时。业务边界：模型与定时都在这里，硬件只是样本来源。

**DisplayPowerController 与 WMS（上游策略）**：Java 侧电源策略决定何时亮灭屏与 doze，WMS 的帧率请求决定切到哪个 config。业务边界：**策略归它们，执行归 SF 与 HWC**；本基线 Java 侧具体调用链**需核实**，不编造行号。

**PowerAdvisor（功耗回灌）**：`PowerAdvisor.h:37-61` 定义会话接口，`SurfaceFlinger.cpp:2405-2853` 每帧上报目标与实际时长。业务边界：它不改 VSync，只把合成负载告诉 ADPF，属于另一条功耗通道。

**IMS 与 AMS（间接）**：`SurfaceFlinger.cpp:3951-3974` 的 `buildWindowInfos` 消费 display 状态供输入分发；AMS 管 Activity 生命周期，前台应用变化经 WMS 反映为刷新率需求。**本基线 SF/HWC 源码中无 AMS 与 IMS 直接调用点**，Java 侧链路需核实。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点

1. **「SF 产生 VSync」——错**：源头是 Panel 与 Composer HAL，SF 只是 `onComposerHalVsync`（`SurfaceFlinger.cpp:2159`）的消费者。
2. **「硬件 VSync 一直开着」——错**：`Scheduler.cpp:508` 在模型收敛后 `disableHardwareVsync(false)`，只有重学相位才开（`:408`）。
3. **「DOZE 一定生效」——错**：`HWComposer.cpp:581-587` 先问 `supportsDoze`，不支持就降级成 `ON`。
4. **「OFF 时先下电再关 VSync」——错**：顺序严格相反，`SurfaceFlinger.cpp:6013` 先关、`:6015` 才下电，`HWComposer.cpp:559` 还兜底一次；**「getDisplayCapabilities 启动时全查」也错**（`HWC2.cpp:503-507` 是首次 `PowerMode::ON` 时 `std::call_once`）。
5. **「VsyncPeriodNanos 只有配置表一个值」——错**：回调第三参（`HWC2.h:73-74`）、`getDisplayVsyncPeriod`（`HWComposer.cpp:333`）、`getModes` 属性（`:285`）三口径并存；**「切帧率返回 bool」也错**（`:605-616` 返回时间线）；**「PowerHint 就是 setVsyncEnabled」也错**（前者 CPU 提频 `PowerAdvisor.h:47-53`，后者硬件上报开关 `HWComposer.cpp:372`）。

### 8.2 调试入口

```bash
adb shell logcat -d -s SurfaceFlinger | grep -iE "Setting power mode|Power hint is|Ignoring duplicate VSYNC"
adb shell logcat -d | grep -iE "onComposerHalVsync|getDisplayVsyncPeriod|setActiveConfigWithConstraints|supportsDoze"
adb shell dumpsys SurfaceFlinger | grep -iE "refresh rate|vsync|power mode|HWC"
```

对应源码：`SurfaceFlinger.cpp:5916`、`:791`、`HWComposer.cpp:169`、`:392`、`:581`。

### 8.3 版本差异（本基线现状）

- **回调带周期是 2.4 之后能力**：HIDL 轨 `HidlComposerHal.cpp:72-89` 用 `mVsyncSwitchingSupported` 区分 `onVsync` 与 `onVsync_2_4`；AIDL 轨 `AidlComposerHal.cpp:186-189` 直接把 `in_vsyncPeriodNanos` 转成 `uint32_t`。
- **SF 侧入口已收敛**：`HWComposer::onVsync`（`HWComposer.cpp:152`）只做去重与校验，不再有旧资料里的 DispSync 直接驱动；建模全在 `Scheduler/`。
- **命名差异**：SF 侧叫 `setActiveModeWithConstraints`（`HWComposer.cpp:605`），HWC2 与 HAL 侧叫 `setActiveConfigWithConstraints`（`HWC2.cpp:427`、`AidlComposerHal.cpp:985`）；`HWComposer.cpp` 中不存在名为 `setActiveConfig` 的方法，实测 grep 只命中 `:301` 的 `getActiveConfig`。
- **MTK 定制**：`SurfaceFlinger.cpp:5923-5934`、`5963-5965`、`5966-5970`、`5981-5990` 的 `MTK_SF_UPDATE_DISPLAY_CAP` 与 `MTK_SF_WATCHDOG_SUPPORT` 与 `MTK_SF_CPU_POLICY` 均为附加分支，不改四态主链；`PowerAdvisor.h:54-60` 的 `MTK_SF_HINT_DISPLAY_INFO` 是空实现钩子；`HWC2.cpp:514-525` 是能力查询的 `UNSUPPORTED` 兜底。

### 8.4 面试陷阱与衔接

- 问「VSync 谁产生」→ 先答 Panel 与 Composer HAL，再用 `SurfaceFlinger.cpp:2159-2191` 证明 SF 是消费者，能引出 `setVsyncEnabled` 这条唯一反向边是加分项。
- 问「硬件 VSync 为什么不是常开」→ 答 `Scheduler.cpp:408-425` 与 `:492-510` 的开合闭环，补一句「重学相位才开、收敛即关」；问「灭屏做了什么」→ 必须按 `6013 → 6015` 顺序答，并指出 `HWComposer.cpp:559` 的二次保证。
- 专题衔接：HAL 接口与回调注册见 `hwc/01_architecture` 与 `hwc/02_composer_hal`；Display 与 Layer 生命周期见 `hwc/03_layer_display`；合成与回退见 `hwc/04_validate_present` 与 `hwc/05_composition_decision`；虚拟屏见 `hwc/06_virtual_display`；定制 hook 见 `hwc/08_customization`；SF 侧调度模型见 `sf/03_vsync_sync`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把 VSync 源头、开关与电源联动从「记混谁产生 VSync」练成「讲得出唯一反向边」：先用 ZPD 定位对回调、三路分发、开合闭环与 setPowerMode 的掌握程度，再走费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到新场景。每处卡壳都回到本文行号补源码证据。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道屏幕按固定节奏刷新，知道应用和 SF 要在刷新时合成画面 | 能说出「为什么画面更新要跟屏幕节奏对齐」 | 答不出回看 1.1 完整链路 |
| 最近发展区（借力可学会） | HWC 是 VSync 唯一硬件源头、`onComposerHalVsync` 三路分发、`HWComposer::onVsync` 去重、`setVsyncEnabled` 按需开合、`setPowerMode` 四态与 DOZE 降级、灭屏先关 VSync 再下电、帧率切换时间线与 `PowerAdvisor` 回灌 | 借助 2.1-2.6 的代码锚点，能复述「硬件上报 → 三路分发 → 模型收敛关源头 → 亮灭屏联动 → 切帧率」 | 先看 2.2/2.3/2.4 → 合上文档口述 → 只在不顺处回看对应行号 |
| 超出当前区（暂不要求） | HAL 内部如何产生 VSync、`VSyncTracker` 回归算法与定时器实现、ADPF 调频与 Java 侧电源链路 | 知道属于 HAL、Scheduler 内部与 power HAL 边界即可 | 读第 6 章边界说明，后续看 `sf/03_vsync_sync` |

**先行组织者（读前 30 秒）**：把 VSync 想成「心跳」——心跳由屏幕硬件自己产生，经底层服务送到 SF 的耳朵里；SF 先用新心跳校准自己的节拍器，节拍器校准好以后就请硬件「别再报心跳了，费电」，以后按节拍器走；但亮屏或换刷新率时又要请硬件重新报一阵，好重新校准。灭屏前必须先把心跳关掉再下电，否则硬件乱报脏数据会让节拍器学歪。

**本专题 3 个代码锚点（记住这 3 处，源头与消费者就散不了）**：
1. `SurfaceFlinger.cpp:2159-2195` 的 `onComposerHalVsync`：`行 2176` 记时间戳、`行 2179` 去重、`行 2191` 喂 Scheduler、`行 2183` 非活动屏丢弃。
2. `HWComposer.cpp:152-182` 的 `onVsync` 与 `:372-393` 的 `setVsyncEnabled`：去重闸门与唯一反向开关。
3. `SurfaceFlinger.cpp:6013` 与 `:6015`：灭屏时先关硬件 VSync、再下电的顺序。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 VSync、Scheduler、Tracker 这些词，讲清「画面节奏从哪来、省电怎么做」。

**我的 30 秒人话版**：
> 屏幕硬件自己会按固定节奏「滴答」一次，每滴答一次就有机会换一幅新画面。这个滴答声是硬件服务报给 SF 的，SF 自己不产生滴答。SF 收到滴答后先记下时间、过滤掉重复的滴答，再把样本交给内部的节拍器学习节奏；节拍器学稳了就反过来请硬件别再报滴答了，省电，以后靠节拍器定时提醒。屏幕亮起或刷新率改变时，SF 再请硬件重新报一阵以校准。灭屏时必须先请硬件停掉滴答，再把屏幕断电，否则会把脏样本学进节拍器。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么同一次回调里调了两次同名 `onVsync` | `SurfaceFlinger.cpp:2176` 是 `DisplayDevice::onVsync` 只记时间戳，`:2179` 是 `HWComposer::onVsync` 去重校验 | 名字相同对象不同：前者服务时间戳反推，后者是去重闸门 |
| 重复滴答为什么会出现、会怎样 | `HWComposer.cpp:168-171` 比对 `lastHwVsync`，重复打 `ALOGW` 并返回 false，`SurfaceFlinger.cpp:2180` 直接 return | 厂商 HWC 开关屏时会重发同一 timestamp，不放过去会污染模型 |
| 硬件不支持的 AOD 模式会怎样 | `HWComposer.cpp:581` 问 `supportsDoze`，`:587` 不支持就把模式降级为 `ON` | AOSP 选择退化为常亮而非报错 |

**本轮过关标准**：合上文档，能用「硬件滴答 + 节拍器学习 + 校准后关源头 + 灭屏先关后断电」讲清 VSync 与电源，并说出「SF 唯一能反过来做的事是什么」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：VSync 到底是谁产生的？SF 的 EventThread 是源头吗？
   - **答**：源头是 Panel 硬件经 Composer HAL 的 `IComposerCallback.onVsync` 上报；SF 只在 `onComposerHalVsync` 消费。EventThread 消费的是 `DispSyncSource` 的软件定时，而软件模型由硬件采样拟合。
   - **源码证据**：`AidlComposerHal.cpp:186-189`、`SurfaceFlinger.cpp:2159-2195`、`DispSyncSource.cpp:203`、`VSyncTracker.h:42`。
2. **追问**：照理说硬件 VSync 是源头，为什么它不能一直开着？
   - **答**：持续上报耗电；`Scheduler::enableHardwareVsync` 只在需要重建模时先 `resetModel()` 再开，`addResyncSample` 在模型不再需要样本时 `disableHardwareVsync(false)` 关闭。
   - **源码证据**：`Scheduler.cpp:408-415` 的 `:411-412`、`Scheduler.cpp:492-510` 的 `:508`、1.2 节要点 3。
3. **追问**：灭屏时为什么 SF 和 HWC 各关一次 VSync，不是重复代码吗？
   - **答**：SF 侧 `SurfaceFlinger.cpp:6013` 先关、`:6015` 才下电，保证正常路径顺序；HWC 侧 `HWComposer.cpp:558-560` 在 `setPowerMode(OFF)` 入口再兜底一次，因为 `setPowerMode` 也可能被 SF 之外路径直接调用。
   - **源码证据**：`SurfaceFlinger.cpp:6012-6015` 注释、`HWComposer.cpp:555-560`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「SF 产生 VSync」→ 错。源头是 Panel 与 Composer HAL，SF 只是 `SurfaceFlinger.cpp:2159` 的消费者。
- **反例 2**：「DOZE 一定生效」→ 错。`HWComposer.cpp:581-587` 先问 `supportsDoze`，不支持降级成 `ON`。
- **反例 3**：「`getDisplayCapabilities` 启动时全查」→ 错。`HWC2.cpp:503-507` 仅在首次 `PowerMode::ON` 时 `std::call_once` 查询。
- **反例 4**：「PowerHint 就是 `setVsyncEnabled`」→ 错。前者经 `PowerAdvisor.h:47-53` 做 CPU 提频回灌，后者 `HWComposer.cpp:372` 开关硬件上报，是两个方向。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `行 2176` / `行 2179` / `行 2191` 三路分工 → 回看 2.2 与 Q2。
2. 把 `setVsyncEnabled` 与 `setHWCVsyncEnabled` 混为一谈 → 回看 2.3 与 Q5。
3. 把静态配置周期与运行时实时周期混用 → 回看 2.5 与 Q10。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 VSync 与电源，并能把「硬件源头 + 软件模型 + 按需关源」的框架迁移到其他周期事件系统。

**三句话压缩版**：
1. **是什么**：HWC 是 VSync 唯一硬件源头，SF 只做消费、建模与反向开关请求。
2. **怎么走**：HAL 回调进 `onComposerHalVsync`（`SurfaceFlinger.cpp:2159`）三路分发 → `行 2179` 去重 → `行 2191` 喂 `addResyncSample` → 模型收敛 `Scheduler.cpp:508` 关硬件 VSync → 灭屏 `SurfaceFlinger.cpp:6013` 关 VSync、`:6015` 下电；开屏 `:5962` 重新 resync；切帧率 `HWComposer.cpp:605-616` 返回时间线。
3. **为什么/边界**：重学相位才开、收敛即关省电；先关后断电防脏样本；HAL 内部产生方式、Tracker 算法与 Java 侧电源链路属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部从 `Panel` 画箭头到 `Composer HAL` 到 `onComposerHalVsync 行 2159`，从它分出三条箭头：`DisplayDevice::onVsync 行 2176`、`HWComposer::onVsync 行 2179`（标「false 即 return」）、`Scheduler::addResyncSample 行 2191`；Scheduler 后接 `VSyncTracker` → `VSyncDispatch` → `DispSyncSource` → SF 帧循环；从帧循环画一条反向箭头经 `setVsyncEnabled 行 372` 回 HAL，标「唯一反向边」；下方画状态条：`OFF → ON（行 5958 + 行 5962 resync）→ DOZE/DOZE_SUSPEND（行 6020，先问 supportsDoze 行 581）→ OFF（行 6013 关 VSync → 行 6015 下电）`；右下角画 `PowerAdvisor` 框，标 `commitStart 行 2407` → `presentEnd 行 2730` → `sendActualWorkDuration 行 2853`。

**迁移题（换场景仍用同一框架）**：
- 问题：把「硬件源头 + 软件拟合 + 收敛后关源」的框架迁移到帧率切换，说明切 60 Hz 到 120 Hz 时哪几步会重新打开硬件 VSync。
- 参考思路：`setActiveModeWithConstraints`（`HWComposer.cpp:605-616`）切 config 后，`addResyncSample` 的 `periodFlushed` 为真触发 `modulateVsync`（`SurfaceFlinger.cpp:2193`）；新周期需要重新采样，Scheduler 会再次 `enableHardwareVsync` 并在 `:411` `resetModel()` 后重学相位；若 HAL 不支持 `RefreshRateSwitching`，走 `HWC2.cpp:446-455` 的 legacy `setActiveConfig` 并保守置 `refreshRequired`。
- **参考思路的正确性提示**：本文只实测了 `periodFlushed` 与 `isVsyncPeriodSwitchSupported` 分支，具体切帧率后开 VSync 的策略细节见 `sf/03_vsync_sync`。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「硬件回调 → 三路分发 → 建模 → 反向开关」链路并标出 `行 2176`、`行 2179`、`行 2191`、`行 508`。
2. 解释灭屏为什么必须「先关 VSync 再下电」，并说出两处关闭点。
3. 给定「亮屏后第一帧时间戳异常/卡顿」，从 `Ignoring duplicate VSYNC` 日志、开屏 resync 顺序、帧率切换时间线三方面给出排查顺序。

**回到原文补课路径**：
- 源头与回调：回看 2.1 与 1.1、1.4。
- 消费与去重：回看 2.2、2.3。
- 电源与帧率：回看 2.4、2.5。
- 功耗回灌：回看 2.6。
- 面试巩固：回看第 4 章 Q1-Q10 与第 8 章易错点；上下游读 `hwc/04_validate_present`、`hwc/06_virtual_display` 与 `sf/03_vsync_sync`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
