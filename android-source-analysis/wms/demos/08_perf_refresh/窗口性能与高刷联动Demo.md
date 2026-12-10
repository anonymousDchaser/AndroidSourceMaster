# Demo 08：窗口性能与高刷联动（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/08` 窗口策略与性能场景
> 前置阅读：`wms/demos/02_focus_top`（焦点与层号）、`sf/demos/06`（SF 侧全局帧率覆盖）
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK MSync 3.0 + 厂商车机定制；行号均来自本基线真实 `grep`/`sed`）
> 核心文件：`源码根目录\frameworks\base\core\java\android\view\WindowManager.java`、`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java`、`RefreshRatePolicy.java`、`WindowState.java`、`WindowManagerService.java`、`源码根目录\frameworks\base\services\core\java\com\android\server\display\DisplayManagerService.java`、`DisplayModeDirector.java`、`LocalDisplayAdapter.java`、`源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`、`DisplayHardware\HWComposer.cpp`、`Scheduler\FrameRateOverrideMappings.cpp`、`Layer.cpp`
> 一句话摘要：**窗口侧的 `preferredRefreshRate` 只是「一票」，不是「命令」**——它经 WMS 汇总成 display 级请求，交给 `DisplayModeDirector` 与用户设置、低电量、温控、UDFPS 一起投票，最后由 SF 的 `RefreshRateConfigs` 选模并调 HWC 的 `setActiveConfig`；应用若想精确控制，应改用 `Surface.setFrameRate` 走图层帧率通道。

---

## 一、场景与需求

### 1.1 手机视角：高刷与省电的拉扯

| 场景 | 诉求 | 失败表现 |
|---|---|---|
| 列表滑动 | 跟手、无拖影 | 滑动时仍锁 60Hz |
| 视频播放 | 24/30fps 内容不抖动 | 面板 120Hz 但视频每 4 帧重复一次 |
| 游戏 | 稳定高帧 | 发热降频后抖动 |
| 息屏显示 | 1Hz 或 10Hz | 常亮 60Hz，待机耗电 |

手机侧的核心矛盾是**「流畅」与「功耗」在同一块面板上互斥**，而决策权不在某一个应用手里。

### 1.2 车机 / DVR 视角：导航 60Hz、视频 30Hz

| 诉求 | 量化目标 | 原因 |
|---|---|---|
| 导航界面 | 稳定 60Hz | 地图拖拽跟手，同时控温 |
| 视频界面 | 内容 30fps，面板可 60Hz | 避免 3:2 pulldown 抖动 |
| 仪表 | 静止 30Hz 以下 | 常亮省电与屏寿命 |
| 倒车影像 | 30fps 且低延迟 | 摄像头本身 30fps |
| 中控多窗口 | 导航 60 + 视频 30 并存 | 按窗口而非按屏决策 |

车机的特殊点：**同一块屏上同时有 60Hz 与 30Hz 的内容**。面板只有一个刷新率，所以必须有「面板刷新率」与「图层帧率」两层概念，混为一谈就会得出「视频窗口把整屏拉到 30Hz」的错误设计。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 设了 `preferredRefreshRate` 不生效 | 面板仍是 60Hz | 有更高优先级的投票把它夹住了 |
| 设了 120Hz 反而更卡 | 帧率没涨，功耗涨了 | 应用单帧耗时超过 8.33ms，掉帧但面板仍 120Hz |
| 视频窗口把整屏拉到 30Hz | 导航也跟着 30Hz | 用 display 级请求做了本该图层级做的事 |
| 转场动画期间帧率跳变 | 打开应用瞬间闪一下 | 动画期间 `getPreferredRefreshRate` 直接返回 0 |
| 多屏一台生效一台不生效 | 副屏始终 60Hz | 请求是 per-display 的，副屏没收到 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| T1 | 导航窗口帧率 | `dumpsys SurfaceFlinger --latency <layer>` 首行周期 | 16.67ms ± 1ms |
| T2 | 视频窗口帧率 | 同上 | 33.3ms ± 1ms |
| T3 | 面板模式 | `dumpsys display` 中 `mDisplayInfo` 的 mode | 与策略一致 |
| T4 | 掉帧率 | 相邻 present 间隔 > 1.5 倍周期 的比例 | < 1% |
| T5 | 切换时延 | 窗口可见到模式生效 | ≤ 300ms |
| T6 | 无误伤 | 非目标应用帧率不变 | 0 次变化 |
| T7 | 回退 | 属性 0 后与基线一致 | 文本级一致 |

T1 与 T3 必须分开测：图层帧率是 30fps 不代表面板是 30Hz，反之亦然。

### 1.5 一句话结论

**窗口只能「投票」，不能「下令」**。`preferredRefreshRate` 走 display 级投票链，`Surface.setFrameRate` 走图层级帧率链；车机要「导航 60、视频 30」，正确做法是**面板留在 60Hz，把视频图层压到 30fps**，而不是把整屏切到 30Hz。

---

## 二、AOSP 原生实现全景

### 2.1 三条链路总览

```mermaid
graph TD
    APP[应用设置 preferredRefreshRate] --> DC[DisplayContent 汇总首个非零值]
    DC --> DMI[DisplayManagerInternal setDisplayProperties]
    DMI --> DMS[DisplayManagerService 转成 modeId]
    DMS --> DMD[DisplayModeDirector 多投票仲裁]
    DMD --> LDA[LocalDisplayAdapter setDesiredDisplayModeSpecs]
    LDA --> SF[SurfaceFlinger RefreshRateConfigs]
    SF --> SCH[Scheduler 选模]
    SCH --> HWC[HWComposer setActiveConfig]
    WS[WindowState 直接给图层设帧率] --> SURF[Surface setFrameRate]
    SURF --> LH[LayerHistory 图层投票]
    LH --> SCH
```

三条链路必须分清：

1. **display 级请求链**：`LayoutParams.preferredRefreshRate` / `preferredDisplayModeId` → `DisplayContent` 汇总 → `DisplayManagerService` → `DisplayModeDirector` → SF → HWC。改变的是**面板模式**。
2. **图层级帧率链**：`WindowState` 或应用自己调 `Surface.setFrameRate` → SF `Layer` → `LayerHistory` → `Scheduler`。改变的是**该图层的合成节奏**，面板可以不变。
3. **按 UID 覆盖链**：`FrameRateOverrideMappings` 按 uid 给出 override，用于「同一个屏幕上不同应用跑不同帧率」。

### 2.2 窗口侧的四个字段

四个字段都声明在 `WindowManager.LayoutParams` 里：`preferredRefreshRate`（行 3123，注释写明「`preferredDisplayModeId` 设置后本字段被忽略」）、`preferredDisplayModeId`（行 3134，0 表示无偏好）、`preferredMinDisplayRefreshRate`（行 3142）、`preferredMaxDisplayRefreshRate`（行 3150）。

| 字段 | 作用 | 优先级 |
|---|---|---|
| `preferredDisplayModeId` | 直接指定模式，可同时锁分辨率 | 最高，设置后忽略其余三个 |
| `preferredRefreshRate` | 只表达「想要多少 Hz」 | 次高 |
| `preferredMinDisplayRefreshRate` | 焦点期间的帧率下限 | 走 range 投票 |
| `preferredMaxDisplayRefreshRate` | 焦点期间的帧率上限 | 走 range 投票 |

「`preferredDisplayModeId` 一旦设置，其余三个被忽略」是注释明写的，也是最常见的误配：想改刷新率却顺手设了 modeId，结果改动落在分辨率上。

### 2.3 WMS 汇总：自顶向下，第一个非零值胜出

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java 行 946-960
                if (mTmpApplySurfaceChangesTransactionState.preferredRefreshRate == 0
                        && w.mAttrs.preferredRefreshRate != 0) {
                    mTmpApplySurfaceChangesTransactionState.preferredRefreshRate
                            = w.mAttrs.preferredRefreshRate;
                }

                final int preferredModeId = getDisplayPolicy().getRefreshRatePolicy()
                        .getPreferredModeId(w);
                if (mTmpApplySurfaceChangesTransactionState.preferredModeId == 0
                        && preferredModeId != 0) {
                    mTmpApplySurfaceChangesTransactionState.preferredModeId = preferredModeId;
                }

                // ... min / max 区间同理，各自取首个非零值
```

这段在 `mApplySurfaceChangesTransaction` 里，由 `forAllWindows(..., true /* traverseTopToBottom */)` 驱动（`DisplayContent.java` 行 4694-4699）。因此是**「最上层的、设了非零值的窗口」赢**，不是「焦点窗口」赢。三个后果：

- 一个常驻顶层的系统 HUD 若写了 `preferredRefreshRate = 60`，会把下面 120Hz 的应用整体压到 60；
- 焦点窗口是 A，但 B 在 A 之上且设了 120，最终是 120；
- 所有窗口都没设时保持 0（`DisplayContent.java` 行 4931 的 `reset()`），交由下游按默认策略决策。

注意 `preferredModeId` 走的是 `RefreshRatePolicy.getPreferredModeId`（行 137-145），它会先判 `w.isAnimating(TRANSITION | PARENTS)`，动画中的窗口一律返回 0。

### 2.4 提交给 DisplayManager：refreshRate 变 modeId

```java
// frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java 行 2029-2065 节选
    private void setDisplayPropertiesInternal(int displayId, boolean hasContent,
            float requestedRefreshRate, int requestedModeId, float requestedMinRefreshRate,
            float requestedMaxRefreshRate, boolean preferMinimalPostProcessing,
            boolean inTraversal) {
        synchronized (mSyncRoot) {
            final LogicalDisplay display = mLogicalDisplayMapper.getDisplayLocked(displayId);
            if (requestedModeId == 0 && requestedRefreshRate != 0) {
                // Scan supported modes returned by display.getInfo() to find a mode with the same
                // size as the default display mode but with the specified refresh rate instead.
                Display.Mode mode = display.getDisplayInfoLocked().findDefaultModeByRefreshRate(
                        requestedRefreshRate);
                if (mode != null) {
                    requestedModeId = mode.getModeId();
                } else {
                    Slog.e(TAG, "Couldn't find a mode ...");   // 请求被丢弃
                }
            }
            mDisplayModeDirector.getAppRequestObserver().setAppRequest(
                    displayId, requestedModeId, requestedMinRefreshRate, requestedMaxRefreshRate);
```

这是「刷新率请求如何变成模式请求」的唯一转换点：

- 只有 `requestedModeId == 0` 时才用 `findDefaultModeByRefreshRate` 反查；找不到就只打 error 日志、`requestedModeId` 保持 0，**请求被静默丢弃**，这是「设了 90Hz 没反应」的高频原因；
- 转换后的结果是 `setAppRequest`（`DisplayModeDirector.java` 行 1336-1341），进入投票系统。

调用点在 `DisplayContent.applySurfaceChangesTransaction` 的尾部（`DisplayContent.java` 行 4701-4709），并且被 `if (!mWmService.mDisplayFrozen)` 包着——**冻屏期间不下发**。

### 2.5 仲裁：投票优先级决定谁说了算

常量在 `DisplayModeDirector.Vote` 内定义（行 1012-1036）：`PRIORITY_APP_REQUEST_BASE_MODE_REFRESH_RATE = 5`、`PRIORITY_APP_REQUEST_SIZE = 6`、`PRIORITY_USER_SETTING_PEAK_REFRESH_RATE = 7`（注释说明它「会夹住所有低优先级投票的区间」）、`PRIORITY_LOW_POWER_MODE = 8`、`PRIORITY_FLICKER_REFRESH_RATE_SWITCH = 9`、`PRIORITY_SKIN_TEMPERATURE = 10`。

数字越大优先级越高（`MAX_PRIORITY = PRIORITY_UDFPS = 12`，行 1043-1049）。完整阶梯：

| 优先级 | 投票者 | 典型效果 |
|---|---|---|
| 12 | UDFPS 屏下指纹 | 锁死单一帧率 |
| 11 | 距离传感器 | 锁死 |
| 10 | 皮肤温控 | 高温压到 60 以下 |
| 9 | 防闪烁 | 区间钉成单值 |
| 8 | 低电量模式 | 压到 [0, 60] |
| 7 | `Settings.System.PEAK_REFRESH_RATE` | 夹上限 |
| 6 | 应用请求的尺寸 | 决定分辨率 |
| 5 | 应用请求的刷新率 | 本 Demo 的输入 |
| 4 | 应用 min/max 区间 | 省电型限制 |
| 3 | `MIN_REFRESH_RATE` | 夹下限 |

所以「应用设了 `preferredRefreshRate` 为什么不生效」的标准答案是：**它只是 5 号票，上面还有 7 张票能夹住它**；其中 `PEAK_REFRESH_RATE`（用户设置）与低电量、温控是最常见的三只手。

### 2.6 SF 侧：策略 → Scheduler → HWC

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 8188-8203, 8251-8254
status_t SurfaceFlinger::setDesiredDisplayModeSpecsInternal(
        const sp<DisplayDevice>& display,
        const std::optional<scheduler::RefreshRateConfigs::Policy>& policy, bool overridePolicy) {
    Mutex::Autolock lock(mStateLock);
    if (mDebugDisplayModeSetByBackdoor) {
        // ignore this request as mode is overridden by backdoor
        return NO_ERROR;
    }
    status_t setPolicyResult = overridePolicy
            ? display->refreshRateConfigs().setOverridePolicy(policy)
            : display->refreshRateConfigs().setDisplayManagerPolicy(*policy);
    if (setPolicyResult < 0) {
        return BAD_VALUE;
    }
    if (setPolicyResult == scheduler::RefreshRateConfigs::CURRENT_POLICY_UNCHANGED) {
        return NO_ERROR;   // 策略没变，直接返回
    }
    // ...
    setDesiredActiveMode({preferredDisplayMode, DisplayModeEvent::Changed});
```

三个「静默失效」点在这里：

- `mDebugDisplayModeSetByBackdoor` 为真时直接返回（有人用 backdoor 调试锁了模式）；
- 策略没变时 `CURRENT_POLICY_UNCHANGED` 直接返回；
- 目标模式不在允许列表时，AOSP 是 `LOG_ALWAYS_FATAL`，本基线 MTK 定制改成了 `ALOGW` 并放弃切换（行 8255-8260 的 `#ifdef MTK_SF_MSYNC_3` 分支）。

再往后是 `setDesiredActiveMode`（行 1255-1270）→ `HWComposer::setActiveModeWithConstraints`（`HWComposer.cpp` 行 605-616）→ `HWC2::Display::setActiveConfigWithConstraints`（`HWC2.cpp` 行 427-438），失败时退回 legacy `setActiveConfig`（行 446-453）。**这就是刷新率到达 HWC 的终点。**

### 2.7 第二条路：WMS 直接给图层设帧率

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 5599-5643 节选
    void updateFrameRateSelectionPriorityIfNeeded() {
        RefreshRatePolicy refreshRatePolicy =
                getDisplayContent().getDisplayPolicy().getRefreshRatePolicy();
        final int priority = refreshRatePolicy.calculatePriority(this);
        if (mFrameRateSelectionPriority != priority) {
            mFrameRateSelectionPriority = priority;
            getPendingTransaction().setFrameRateSelectionPriority(mSurfaceControl,
                    mFrameRateSelectionPriority);
        }
        // 刷新率切换被关闭时不必给 surface 设帧率，DisplayManager 会锁成单值
        if (mWmService.mDisplayManagerInternal.getRefreshRateSwitchingType()
                != SWITCHING_TYPE_NONE) {
            final float refreshRate = refreshRatePolicy.getPreferredRefreshRate(this);
            if (mAppPreferredFrameRate != refreshRate) {
                mAppPreferredFrameRate = refreshRate;
                getPendingTransaction().setFrameRate(
                        mSurfaceControl, mAppPreferredFrameRate,
                        Surface.FRAME_RATE_COMPATIBILITY_EXACT, Surface.CHANGE_FRAME_RATE_ALWAYS);
            }
        }
    }
```

这条链与 2.3 是**并行的**：同一个 `preferredRefreshRate` 既被汇总成 display 请求，又被直接写成该图层 surface 的 frame rate。

- `setFrameRateSelectionPriority` 把 `calculatePriority`（`RefreshRatePolicy.java` 行 155-172）的结果告诉 SF，SF 用它决定「哪个图层的投票优先」；
- `setFrameRate` 用 `FRAME_RATE_COMPATIBILITY_EXACT`（隐藏值 100，注释说明用于高刷黑名单应用需要精确帧率），表示该图层要求精确帧率；
- 仅在 `getRefreshRateSwitchingType() != SWITCHING_TYPE_NONE` 时才设，用户把「刷新率切换」关掉后这段整体跳过。

### 2.8 `Surface.setFrameRate` 与旧字段的差异

`Surface.java` 行 206-237 定义了三档：`FRAME_RATE_COMPATIBILITY_DEFAULT = 0`（行 217，游戏/UI，系统换帧率也能跟）、`FRAME_RATE_COMPATIBILITY_FIXED_SOURCE = 1`（行 227，视频类，系统换帧率要做 pulldown）、`FRAME_RATE_COMPATIBILITY_EXACT = 100`（行 236，平台内部，高刷黑名单用）。

| 维度 | `preferredRefreshRate` | `Surface.setFrameRate` |
|---|---|---|
| 作用对象 | 窗口 → 显示屏 | 单个 Surface → 图层 |
| 生效层 | `DisplayModeDirector` 投票 → 面板模式 | `LayerHistory` / `Scheduler` → 合成节奏 |
| 精度 | 受 mode 列表限制 | 任意浮点，SF 自行折算 |
| 典型用途 | 应用声明「我希望屏幕 90Hz」 | 视频声明「我只有 30fps」 |

`Surface.setFrameRate` 的三个参数（`Surface.java` 行 990-1001）：帧率、兼容性、切换策略。兼容性决定 SF 能不能「抬」你的帧率：`DEFAULT` 允许 SF 选 60/120 来跑 30fps 内容（会重复帧），`FIXED_SOURCE` 告诉 SF 内容天生固定，应尽量选整除的刷新率。视频用 `FIXED_SOURCE`，游戏用 `DEFAULT`。

### 2.9 按 UID 的帧率覆盖：三层优先级

`FrameRateOverrideMappings::getFrameRateOverrideForUid`（`FrameRateOverrideMappings.cpp` 行 22-56）按固定顺序查三张表：`mFrameRateOverridesFromBackdoor`（调试通道）→ `mFrameRateOverridesFromGameManager`（游戏模式）→ `mFrameRateOverridesByContent`（按内容推断，且需 `supportsFrameRateOverrideByContent` 为真）。前两层命中就直接 return，所以「按 uid 设了 30 却仍跑 60」通常是上层已有映射。写入接口在头文件行 42 的 `setPreferredRefreshRateForUid`。

### 2.10 帧预算演算与掉帧判定

帧预算 = 1000 / 刷新率（ms）。一帧要跑完「输入 → 布局绘制 → 同步 → GPU → 合成 → 上屏」，任何一段超预算就掉一帧。

| 刷新率 | 周期 ns | 预算 ms | 能容纳的单帧耗时 | 典型场景 |
|---|---|---|---|---|
| 30Hz | 33333333 | 33.33 | < 33ms | 视频、仪表 |
| 60Hz | 16666667 | 16.67 | < 16ms | 导航、常规 UI |
| 120Hz | 8333333 | 8.33 | < 8ms | 游戏、滑动 |

演算：某导航应用单帧 CPU 6ms + GPU 4ms = 10ms。面板 120Hz（预算 8.33ms）时每个 VSync 都赶不上，实际输出 60fps 但面板仍按 120Hz 刷新——**画面是 60fps 的观感，功耗是 120Hz 的代价**；面板 90Hz（11.11ms）刚好赶上，输出 90fps；面板 60Hz（16.67ms）输出 60fps 且功耗最低。

结论：**升频的前提是单帧耗时先降下来**，否则只是把电费翻倍，这也是车机「导航锁 60」的依据。

掉帧判定口径：

- 取 `dumpsys SurfaceFlinger --latency <layer>`，第一行是当前 vsync 周期（ns），换算 `Hz = 1e9 / period`；后续每行是「入队时间 / 期望呈现时间 / 实际呈现时间」三个时间戳；
- 相邻两帧「实际呈现」差值 > 1.5 × 周期即判定掉帧；
- 或取 `dumpsys gfxinfo <pkg> framestats`，比较 `FrameCompleted` 与 `IntendedVsync` 的差值是否超过一个周期。

### 2.11 端到端时序

```mermaid
sequenceDiagram
    participant APP as 应用窗口
    participant DC as DisplayContent
    participant DMS as DisplayManagerService
    participant DMD as DisplayModeDirector
    participant LDA as LocalDisplayAdapter
    participant SF as SurfaceFlinger
    participant HWC as HWComposer

    APP->>DC: relayout 携带 preferredRefreshRate
    DC->>DC: forAllWindows 取首个非零值
    DC->>DMS: setDisplayProperties 传 refreshRate
    DMS->>DMS: findDefaultModeByRefreshRate 转 modeId
    DMS->>DMD: setAppRequest 投 5 号票
    DMD->>DMD: 与峰值 低电 温控 投票合并
    DMD->>LDA: DesiredDisplayModeSpecs
    LDA->>SF: setDesiredDisplayModeSpecs
    SF->>SF: RefreshRateConfigs 设 policy 并选模
    SF->>HWC: setActiveConfigWithConstraints
```

### 2.12 本基线特有：MTK MSync 3.0 分支

`RefreshRatePolicy.getPreferredRefreshRate` 第一行就分流：

```java
// frameworks/base/services/core/java/com/android/server/wm/RefreshRatePolicy.java 行 273-277
        //@ M: For MSync3.0 hint start
        if (mWmsService.isMsyncOn){
            return getMSyncPreferredRefreshRate(w);
        }
        //@ M: For MSync3.0 hint end
```

开关来自 `WindowManagerService.java` 行 6935：`isMsyncOn = SystemProperties.getInt("vendor.msync3.enable", 0) == 1`。打开后走 `getMSyncPreferredRefreshRate`（行 176-268），返回值会 **加 `OFFSET_FPS = 2000`**（行 91）作为编码标记，消费端在 MTK 的 SF 侧。

**定制前第一件事：`adb shell getprop vendor.msync3.enable`。** 为 1 时，你按 AOSP 逻辑改 `preferredRefreshRate` 可能根本不走 2.8 那条路，而是被 MSync 的场景表覆盖。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 应用表达刷新率偏好 | `WindowManager.java` 行 3123、3134 | 一票，可能被夹 |
| 焦点窗口限制区间 | 行 3142、3150 | `preferredMin/MaxDisplayRefreshRate` |
| 按图层声明帧率 | `Surface.java` 行 990、`SurfaceControl.java` 行 3654 | 不影响别的窗口 |
| 视频固定源语义 | `FRAME_RATE_COMPATIBILITY_FIXED_SOURCE`（行 217） | SF 尽量选整除刷新率 |
| 按 uid 覆盖 | `FrameRateOverrideMappings.h` 行 42 | 三个来源有优先级 |

### 3.2 做不到的，以及为什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 应用保证「一定给我 120Hz」 | `DisplayModeDirector.java` 行 1023-1043 | 上面还有 7 张票 |
| 单个窗口改面板而不影响别人 | `DisplayContent.java` 行 946-949 | display 请求是全屏汇总 |
| 转场动画期间精确控帧率 | `RefreshRatePolicy.java` 行 279-281 | 动画中直接返回 0 |
| 面板没有的模式凭空调出来 | `DisplayManagerService.java` 行 2048-2055 | 只能在 supportedModes 里选 |
| 30fps 内容在 120Hz 面板上零重复帧 | 面板物理限制 | 只能靠 `FIXED_SOURCE` 减少抖动 |

### 3.3 为什么边界画在这里

刷新率是**全屏共享资源**：一块面板只有一个当前模式，改它影响所有图层。AOSP 把它做成「多方投票 + 系统裁决」，应用只有 5 号票；同时提供图层级 `setFrameRate` 让应用表达「我这一层只要 30fps」，由 SF 在不改面板的前提下控制合成节奏。

这就是为什么车机「导航 60 + 视频 30」不能用两个 `preferredRefreshRate` 实现，只能用「面板 60 + 视频图层 30」。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：让导航 60、视频 30

| 方案 | 做法 | 面板 | 效果 | 风险 |
|---|---|---|---|---|
| A 两个窗口都设 `preferredRefreshRate` | 60 与 30 各写字段 | 上层窗口赢 | 只有一个生效 | 结果取决于层序，不可控 |
| B 系统策略按包名映射 display 请求 | WMS 补丁改汇总值 | 随前台变化 | 简单但整屏跳变 | 视频前台时导航也 30 |
| C 面板锁 60 + 视频图层 30 | WMS/SF 给视频层 `setFrameRate` | 恒 60 | 两者共存 | 需精确识别视频层 |
| D SF 全局覆盖 | 按 uid 强制 | 不变 | 粗暴 | 误伤所有应用 |

选 **C**：面板稳定 60，视频图层用 `FIXED_SOURCE` 压到 30，导航维持 60。B 只用于「仪表屏整体降频」这类单窗口场景。

### 4.2 方案对比二：策略落地位置

| 方案 | 位置 | 生效范围 | 可回退 | 结论 |
|---|---|---|---|---|
| A 改 `RefreshRatePolicy.getPreferredRefreshRate` | WMS | display + 图层两条链 | 属性开关 | 覆盖面最广 |
| B 改 `DisplayContent` 汇总处 | WMS | 只 display 链 | 属性开关 | 影响面板，慎用 |
| C 改 `WindowState.updateFrameRateSelectionPriorityIfNeeded` | WMS | 只图层链 | 属性开关 | 最安全 |
| D 改 SF `FrameRateOverrideMappings` | Native | 按 uid | 属性开关 | 适合全局 |

选 **C + B**：图层链用 C（不动面板），需要整屏降频时用 B 但限定 displayId；A 作为「两条链一起改」的备选，风险最大。

### 4.3 选定架构

```mermaid
graph TD
    PROP[属性 fps.mode 与 fps.map] --> POL[WmsFrameRatePolicy]
    POL --> WS[WindowState 改图层帧率]
    POL --> DC[DisplayContent 改 display 请求]
    WS --> SURF[Surface setFrameRate FIXED_SOURCE]
    SURF --> LH[LayerHistory]
    DC --> DMD[DisplayModeDirector 投票]
    LH --> SCH[Scheduler]
    DMD --> SCH
    SCH --> HWC[HWComposer]
```

### 4.4 影响面

| 影响面 | 变化 | 风险 | 缓解 |
|---|---|---|---|
| 图层帧率 | 白名单包被改写 | 中，可能与内容不符 | 仅视频类包启用 |
| 面板模式 | mode 2 才会改 | 高，整屏跳变 | 默认只改图层 |
| 动画 | 不参与，动画仍按默认 | 低 | 接受 |
| 多屏 | 按 displayId 限定 | 低 | 属性带 display |
| 功耗 | 视频层降频省电 | 正向 | — |
| 回退 | mode 0 完全原生 | 无 | 默认 0 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.wms.demo.fps.mode` | 0 | 0 关闭；1 只改图层；2 图层 + display |
| `persist.sys.wms.demo.fps.map` | 空 | `包名=Hz`，逗号分隔，如 `com.nav=60,com.video=30` |
| `persist.sys.wms.demo.fps.display` | 0 | 生效的 displayId，-1 表示全部 |

### 5.2 策略类 `WmsFrameRatePolicy.java`

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/WmsFrameRatePolicy.java
package com.android.server.wm;

import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.ArrayMap;
import android.util.Slog;

/**
 * 车机帧率策略：按包名把窗口钉到指定帧率。
 * mode 1 只影响图层，mode 2 同时影响 display 请求。
 * 默认关闭，属性变更后无需重启，下一次遍历即生效。
 */
public final class WmsFrameRatePolicy {
    private static final String TAG = "WmsFrameRatePolicy";
    private static final String PROP_MODE = "persist.sys.wms.demo.fps.mode";
    private static final String PROP_MAP = "persist.sys.wms.demo.fps.map";
    private static final String PROP_DISPLAY = "persist.sys.wms.demo.fps.display";

    private final ArrayMap<String, Float> mMap = new ArrayMap<>();
    private String mRawMap;

    int mode() {
        return SystemProperties.getInt(PROP_MODE, 0);
    }

    private boolean appliesTo(WindowState w) {
        if (mode() == 0 || w == null) return false;
        final int target = SystemProperties.getInt(PROP_DISPLAY, 0);
        if (target >= 0 && w.getDisplayContent().getDisplayId() != target) return false;
        final String raw = SystemProperties.get(PROP_MAP, "");
        if (!raw.equals(mRawMap)) {
            mRawMap = raw;
            mMap.clear();
            for (String item : raw.split(",")) {
                final String[] kv = item.split("=");
                if (kv.length == 2 && !TextUtils.isEmpty(kv[0].trim())) {
                    try {
                        mMap.put(kv[0].trim(), Float.parseFloat(kv[1].trim()));
                    } catch (NumberFormatException e) {
                        Slog.w(TAG, "bad item: " + item);
                    }
                }
            }
        }
        return mMap.containsKey(w.getOwningPackage());
    }

    /** 返回 0 表示不改，调用方保留原生值。 */
    float overrideHz(WindowState w) {
        if (!appliesTo(w)) return 0f;
        final Float hz = mMap.get(w.getOwningPackage());
        return hz == null ? 0f : hz;
    }

    /** mode 2 才影响 display 请求；mode 1 只改图层。 */
    boolean affectsDisplay() {
        return mode() >= 2;
    }
}
```

设计要点：

- `overrideHz` 返回 0 表示「不干预」，调用方用 `> 0` 判断，关闭时与原生完全一致；
- 每次比对原始字符串，属性变了才重新解析，避免在 WM 锁内做字符串扫描。

### 5.3 补丁一：图层帧率（`WindowState`）

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/WindowState.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/WindowState.java
@@ 行 5634-5643 原逻辑 @@
             final float refreshRate = refreshRatePolicy.getPreferredRefreshRate(this);
-            if (mAppPreferredFrameRate != refreshRate) {
+            // 厂商定制：按包名覆盖图层帧率；0 表示不干预
+            final float override = mWmService.mFrameRatePolicy.overrideHz(this);
+            final float effective = override > 0 ? override : refreshRate;
+            if (mAppPreferredFrameRate != effective) {
-                mAppPreferredFrameRate = refreshRate;
+                mAppPreferredFrameRate = effective;
                 getPendingTransaction().setFrameRate(
                         mSurfaceControl, mAppPreferredFrameRate,
-                        Surface.FRAME_RATE_COMPATIBILITY_EXACT, Surface.CHANGE_FRAME_RATE_ALWAYS);
+                        override > 0 ? Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE
+                                     : Surface.FRAME_RATE_COMPATIBILITY_EXACT, Surface.CHANGE_FRAME_RATE_ALWAYS);
             }
```

为什么视频用 `FIXED_SOURCE`：它告诉 SF「内容天生就是这个帧率」，SF 会倾向选能整除的刷新率，而不是把 30fps 内容塞进 120Hz 造成每 4 帧重复 3 帧。

### 5.4 补丁二：display 请求（`DisplayContent`）

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java
@@ 行 944-950 原逻辑 @@
-                if (mTmpApplySurfaceChangesTransactionState.preferredRefreshRate == 0
-                        && w.mAttrs.preferredRefreshRate != 0) {
-                    mTmpApplySurfaceChangesTransactionState.preferredRefreshRate
-                            = w.mAttrs.preferredRefreshRate;
+                // 厂商定制：mode 2 时用策略值替换窗口声明值
+                final float policyHz = mWmService.mFrameRatePolicy.affectsDisplay()
+                        ? mWmService.mFrameRatePolicy.overrideHz(w) : 0f;
+                final float requestHz = policyHz > 0 ? policyHz : w.mAttrs.preferredRefreshRate;
+                if (mTmpApplySurfaceChangesTransactionState.preferredRefreshRate == 0
+                        && requestHz != 0) {
+                    mTmpApplySurfaceChangesTransactionState.preferredRefreshRate = requestHz;
                 }
```

注意它仍然是「首个非零值胜出」，所以 mode 2 只适合「全屏单应用」场景；多窗口下请回到 mode 1。

### 5.5 持有策略对象

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
@@ 行 642 字段区 @@
     Watermark mWatermark;
+    final WmsFrameRatePolicy mFrameRatePolicy = new WmsFrameRatePolicy();
```

`WmsFrameRatePolicy` 与 WMS 同包，`WindowState` / `DisplayContent` 通过 `mWmService.mFrameRatePolicy` 访问，不需要额外初始化顺序。

### 5.6 应用侧：视频窗口的正确写法

```java
// 应用侧：视频 Surface 就绪后调用一次
holder.getSurface().setFrameRate(30f,
        Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE,
        Surface.CHANGE_FRAME_RATE_ONLY_IF_SEAMLESS);
```

三条纪律：只在 surface 有效时调用（`Surface.isValid()`）；内容帧率变了要重设（切 24fps 片源）；不要用 `preferredRefreshRate = 30` 去表达视频帧率——那会把整屏拉到 30Hz。

### 5.7 车机落地顺序

1. 先确认面板支持的 mode 列表：`dumpsys display | grep -A5 mSupportedModes`；
2. 先只开 mode 1（图层），确认导航 60、视频 30 且面板不变；
3. 需要整屏降频（如仪表）再开 mode 2，并把 `fps.display` 限定到该屏；
4. 检查 `vendor.msync3.enable`，为 1 时先确认 MSync 场景表是否已经覆盖该包；
5. 视频类包必须用 `FIXED_SOURCE`，导航用 `DEFAULT` 或 EXACT。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/wm/WmsFrameRatePolicy.java` | 新增 | 包名到帧率的映射 |
| `.../server/wm/WindowState.java` | 修改 | 图层帧率覆盖 |
| `.../server/wm/DisplayContent.java` | 修改 | display 请求覆盖 |
| `.../server/wm/WindowManagerService.java` | 修改 | 持有策略对象 |

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品名>-userdebug
m services -j32
adb root && adb remount
adb push out/target/product/<产品>/system/framework/services.jar /system/framework/
adb reboot
```

只改 Java 侧，不需要动 SF；按 uid 强制见 `sf/demos/06`。`Surface.setFrameRate` 是公开 API。

---

## 七、验证方法

### 7.1 投票与模式

```bash
adb shell dumpsys display | grep -A20 "DisplayModeDirector"
# 关注 mVotesByDisplay 下 PRIORITY_APP_REQUEST_BASE_MODE_REFRESH_RATE 的值
adb shell dumpsys display | grep -iE "mDisplayInfo|modeId|refreshRate" | head -20
```

`DisplayModeDirector.dump`（行 633-671）会列出 `mSupportedModesByDisplay`、`mVotesByDisplay` 与 `mModeSwitchingType`，5 号票被谁夹住一眼可见。

### 7.2 图层实际帧率

```bash
adb shell dumpsys SurfaceFlinger --list | grep -i <包名关键字>
adb shell dumpsys SurfaceFlinger --latency "<layer 名>"
# 第一行是 vsync 周期 ns；Hz = 1e9 / period
```

预期：视频层周期 ≈ 33333333ns（30Hz），导航层 ≈ 16666667ns（60Hz），两者可以同时成立，因为这是图层级数据。

### 7.3 面板模式

```bash
adb shell dumpsys SurfaceFlinger | grep -i "displayManagerPolicy\|overridePolicy"
```

`RefreshRateConfigs` 的 dump 会打印 `displayManagerPolicy=`（`RefreshRateConfigs.cpp` 行 1127），这里才是面板真正的策略；可视化用 `setprop sf.debug.show_refresh_rate_overlay true`（`SurfaceFlinger.cpp` 行 807），**不是** 网文的 `debug.sf.show_refresh_rate`。

### 7.4 掉帧

```bash
adb shell dumpsys gfxinfo <包名> framestats | head -40
adb logcat -s WmsFrameRatePolicy
```

数据口径：T1/T2 用 `--latency` 相邻实际呈现时间差；T3 用 `dumpsys display` 的当前 mode；T4 用「间隔 > 1.5 倍周期」的帧占比；T5 用窗口可见时间到 mode 生效的日志时间差。

---

## 八、排错表

| 现象 | 根因 | 对策 |
|---|---|---|
| 设了 `preferredRefreshRate` 不生效 | 被 7 号及以上投票夹住 | `dumpsys display` 看 `mVotesByDisplay` |
| 找不到 mode，日志报 requestedRefreshRate | 面板无该刷新率的同分辨率模式 | 改用 `preferredDisplayModeId` 或换支持的模式 |
| 策略生效但屏幕没变 | 只改了图层，面板本就 60 | 属预期，查 `--latency` 确认图层 |
| 整屏被拉到 30Hz | 用了 display 级请求表达视频帧率 | 改用 `Surface.setFrameRate` |
| 按 uid 覆盖无效 | 上层有 backdoor/GameManager 映射 | 查 `FrameRateOverrideMappings` 优先级 |
| MSync 机型完全无反应 | `vendor.msync3.enable=1` 走了另一条分支 | 先关 MSync 或改场景表 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 误伤非目标应用 | 高 | 包名匹配过宽 | 精确包名，禁止通配 |
| 整屏跳变闪烁 | 高 | mode 2 频繁切模式 | 优先 mode 1；mode 2 只在单应用屏 |
| 与 MSync 冲突 | 中 | 两条帧率通道互相覆盖 | 产线固定一条 |

```bash
adb shell setprop persist.sys.wms.demo.fps.mode 0
adb shell setprop persist.sys.wms.demo.fps.map ""
adb reboot
adb shell dumpsys SurfaceFlinger --latency "<layer>"   # 与基线对比
```

回退要点：`overrideHz` 返回 0 时两处补丁都退化为原生表达式，不需要改代码；`CHANGE_FRAME_RATE_ALWAYS` 会让 SF 立即切，回退时可能出现一次短暂抖动，属正常。

---

## 十、延伸问答

### Q1：应用设了 `preferredRefreshRate = 120`，为什么面板还是 60？

**考点**：投票优先级。

**答案**：

- 它只是 `PRIORITY_APP_REQUEST_BASE_MODE_REFRESH_RATE = 5` 的一票（`DisplayModeDirector.java` 行 1018）；
- 上面还有峰值设置（7，行 1023）、低电量（8，行 1026）、防闪烁（9）、温控（10）、距离传感器（11）、UDFPS（12）；
- 任何一个更高优先级的投票把区间夹住，最终都到不了 120。

**加分项**：`dumpsys display` 的 `mVotesByDisplay` 会按优先级从高到低打印，直接能看到是谁夹的。

### Q2：`preferredRefreshRate` 和 `Surface.setFrameRate` 有什么本质区别？

**考点**：display 级 vs 图层级。

**答案**：

- 前者经 `DisplayContent` 汇总成 display 请求（`DisplayContent.java` 行 936-949），最终改面板模式；
- 后者只作用于一个 Surface，经 `Layer::setFrameRate`（`Layer.cpp` 行 1266）进 `LayerHistory`，由 Scheduler 决定合成节奏；
- 前者在动画期间被强制归零（`RefreshRatePolicy.java` 行 279-281），后者不受影响。

**加分项**：这也是「视频窗口把整屏拉到 30Hz」这种事故的根因——用错了通道。

### Q3：为什么转场动画期间设置帧率无效？

**考点**：动画门禁。

**答案**：

- `getPreferredRefreshRate` 和 `getPreferredModeId` 开头都判 `w.isAnimating(TRANSITION | PARENTS)`，为真直接返回 0（`RefreshRatePolicy.java` 行 279-281、行 139-141）；
- 注释写明「we want the animation to run in default refresh rate」，目的是避免动画期间切模式造成闪烁；
- 这也是「打开应用瞬间帧率跳变」的正常来源。

**加分项**：想覆盖只能在 `DisplayModeDirector` 层绕过，不建议；正确做法是等动画结束再让窗口请求生效。

### Q4：30fps 视频在 120Hz 面板上怎么做到不抖？

**考点**：兼容性语义与整除关系。

**答案**：

- 用 `FRAME_RATE_COMPATIBILITY_FIXED_SOURCE`（`Surface.java` 行 217），告诉 SF 内容天生固定，应选整除的刷新率；
- SF 可以选 120Hz 并做 4:1 重复（每帧显示 4 次），也可以把该图层压到 30fps 输出；
- 不要用 `DEFAULT`，它允许 SF 自由改写，30 在 120 上会出现不均匀的重复分布。

**加分项**：面板 60Hz + 图层 30fps 是车机最稳的组合，抖动最小、功耗最低。

### Q5：`FrameRateOverrideMappings` 里三个来源谁优先？为什么我设的不生效？

**考点**：按 uid 覆盖的优先级。

**答案**：

- 顺序是 backdoor > GameManager > content（`FrameRateOverrideMappings.cpp` 行 22-56）；
- backdoor 来自调试命令与厂商通道，GameManager 来自游戏模式，content 来自内容推断；
- 上层有值时下层直接 `return`，所以 `setPreferredRefreshRateForUid`（头文件行 42）写的是 content，容易被覆盖。

**加分项**：`supportsFrameRateOverrideByContent` 为 false 时 content 整段跳过，多屏异构产品常把它关掉。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
