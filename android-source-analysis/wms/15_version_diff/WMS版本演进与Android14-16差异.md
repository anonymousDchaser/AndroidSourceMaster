# WMS 版本演进与 Android 14/15/16 差异（功能 15）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：**Android 13 / TP1A（MTK 定制分支）**。本文第 1-2 章的 Android 13 事实来自本基线源码实测；Android 14/15/16 的内容来自公开 AOSP 源码路径、官方行为变更文档与 AOSP 提交记录，**不是本基线实测，也不提供新版本行号**，落地前必须在对应版本源码树复核。
> 核心文件（Android 13 基线）：`services/core/java/com/android/server/wm/WindowManagerService.java`、`WindowState.java`、`RootWindowContainer.java`、`DisplayContent.java`、`Session.java`、`WindowSurfaceController.java`、`core/java/android/view/ViewRootImpl.java`、`core/java/android/window/WindowInfosListener.java`、`libs/WindowManager/Shell/`。
> 一句话摘要：Android 14 把「窗口信息同步」和「大屏分栏」做深，Android 15 强制 edge-to-edge 并预演桌面窗口化，Android 16 把桌面窗口化与「大屏默认可调整大小」变成平台默认；定制与排障的重心从「窗口能不能加」转向「insets、resize、多实例、输入窗口对齐」。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本文不是重复 WMS 的窗口添加、层级树、Surface 生命周期，而是回答一个版本迁移问题：

> **同一套 WMS 知识，在 Android 14/15/16 上哪些行为变了、为什么变、变了之后定制和排障要注意什么。**

WMS 的稳定内核没有变：

- `WindowManagerService` 仍是 system_server 里的窗口管理者；
- `WindowState` / `WindowContainer` / `RootWindowContainer` / `DisplayContent` 仍是窗口树的基本对象；
- `Session` 仍是 App 与 WMS 的跨进程会话；
- `SurfaceControl` / BLAST 仍是窗口绘制的载体；
- `WindowManagerShell` 仍是 SystemUI 侧的窗口特效与桌面模式实现。

变的是**窗口的默认策略**：大屏是否默认多窗口、Activity 是否可被强制 resize、系统栏是否强制透明、输入窗口信息如何同步、虚拟屏/远程屏如何做准入。

### 1.2 为什么（Why）——版本演进的三条主线

1. **大屏与折叠屏普及**：Android 12L 起多窗口成为大屏标准行为；Android 14 继续完善 Activity Embedding 与 `WindowMetrics`；Android 16 直接把「大屏默认可调整大小」写进兼容性策略。
2. **edge-to-edge 成为默认视觉模型**：Android 15 对 targetSdk 35 强制 edge-to-edge，系统栏透明、内容延伸到系统栏与挖孔区域，WMS/PhoneWindow 不再替应用「扣掉」系统栏。
3. **桌面窗口化（desktop windowing）**：Android 15 起在部分大屏设备/开发者选项中预演，Android 16 作为平台能力推进；窗口从「全屏/分屏」扩展到「可自由缩放的多窗口 + 任务栏 + 窗口装饰」。
4. **输入与显示的一致性**：`WindowInfosListener` 把 SurfaceFlinger 的输入窗口信息同步给 InputDispatcher；AOSP 曾在 Android 14 QPR 尝试节流，后因输入窗口与显示不一致回退，说明这条链路的敏感性。
5. **远程显示与投屏安全**：`DisplayWindowPolicyController` 对虚拟屏/远程屏做准入；Android 14 起 MediaProjection 增加前台服务类型、单次授权与单应用共享，投屏安全边界更细。

### 1.3 怎么做（How）

一句话：**先用「版本 + targetSdk」确定默认策略，再分别检查四件事——insets/edge-to-edge、resize/orientation、输入窗口对齐、显示准入**。本文第 2 章按版本拆知识点，第 3 章给迁移时间线，第 4 章给面试题，第 8 章给迁移检查表与调试入口。

### 1.4 版本演进总表（先看表，再读码）

| 版本 | 窗口默认策略 | 关键变化 | 对定制/排障的影响 |
|---|---|---|---|
| Android 13（本基线） | 大屏多窗口可用；edge-to-edge 可选；orientation/resizeableActivity 仍被尊重 | 无桌面窗口化；`WindowInfosListener` 旧签名；Activity Embedding API 32+ | 传统全屏/分屏定制为主 |
| Android 14 | 大屏多窗口继续完善；edge-to-edge 仍可选 | `WindowInfosListener` 签名变化；Activity Embedding 返回行为差异；MediaProjection 前台服务类型/单次授权 | 输入窗口同步、投屏权限、分栏返回键要重新验证 |
| Android 15 | targetSdk 35 强制 edge-to-edge | 系统栏透明、内容延伸到系统栏/挖孔；`screenWidthDp/screenHeightDp` 不再扣系统栏；桌面窗口化预演 | insets 处理、布局重叠、`setDecorFitsSystemWindows` 失效 |
| Android 16 | 大屏（sw≥600dp）targetSdk 36 默认忽略 orientation/resizeableActivity；桌面窗口化推进 | 方向/比例限制失效；edge-to-edge opt-out 失效；桌面模式 Shell 代码成型 | App 必须适配 resize/多实例；固定方向/固定尺寸假设会崩 |

> 表中「Android 15 桌面窗口化预演」与「Android 16 桌面窗口化推进」的可用范围随设备形态、QPR 与厂商配置不同；以目标设备 `dumpsys window` / `wm` 输出为准。

---

## 2. 核心变化剖析

### 2.1 知识点一：Android 14 的 WindowInfosListener——输入窗口信息怎么同步

```java
// 公开 AOSP 路径（Android 14+）：frameworks/base/core/java/android/window/WindowInfosListener.java
// 说明：以下为接口形态示意，不含新版本行号；以 android-14.0.0_r* tag 为准
public abstract class WindowInfosListener {
    // Android 14 起：窗口句柄数组 + 显示信息数组
    public abstract void onWindowInfosChanged(InputWindowHandle[] windowHandles,
                                              DisplayInfo[] displayInfos);
    // register 返回当前缓存的窗口/显示信息，避免注册后错过一帧
    public abstract Pair<InputWindowHandle[], DisplayInfo[]> register();
    public abstract void unregister();
}
```

**这段在做什么**：SurfaceFlinger 把「当前可见窗口的输入区域、触摸able region、显示变换」同步给 InputDispatcher；WMS 侧通过 `WindowInfosListener` 注册/注销监听。Android 14 的签名从「只有窗口句柄」扩展为「窗口句柄 + 显示信息」，`register()` 从 `void` 改为返回缓存值。

**为什么改**：大屏/多屏/折叠屏下，输入坐标系必须同时知道「窗口在哪个 Display、Display 的逻辑尺寸与变换是什么」。只给窗口句柄，InputDispatcher 无法独立还原跨屏坐标；返回缓存值则避免注册瞬间丢失一帧导致「点击错位」。

**AOSP 的节流教训**：Android 14 QPR 曾引入 `WindowInfosListenerInvoker` 节流（未 ack 时延迟/覆盖更新，降低 Binder 内存），后因输入窗口与显示窗口不一致（输入错位）回退。对应路径：

- `frameworks/native/services/surfaceflinger/WindowInfosListenerInvoker.cpp`
- `frameworks/native/libs/gui/WindowInfosListenerReporter.cpp`

**对定制/排障的启示**：输入错位、点击穿透、焦点窗口与显示窗口不一致时，不要只看 WMS 窗口树；要同时看 SF 的 input window 信息、`dumpsys input` 与 `dumpsys SurfaceFlinger` 的 layer 可见性。

```mermaid
sequenceDiagram
    participant APP as App
    participant WMS as WMS
    participant SF as SurfaceFlinger
    participant ID as InputDispatcher
    APP->>WMS: relayout 与窗口属性
    WMS->>SF: SurfaceControl 事务
    SF-->>WMS: WindowInfos 变化
    WMS-->>ID: WindowInfosListener 回调
    ID->>ID: 更新输入窗口与触摸区域
```

### 2.2 知识点二：Android 14 的 Activity Embedding 与大屏分栏

**是什么**：Activity Embedding 允许同一个 App 的 Task 内部分成 primary/secondary 两个容器，由系统（WindowManager Shell 的 `activityembedding` 包）负责分栏与转场；App 不需要改成多 Fragment。

**Android 14 的变化**：

- Activity Embedding 在 Android 12L+ 可用，Android 14 继续完善 `SplitAttributes`、分割比例、窗口指标等能力；
- **返回行为有版本差异**：Android 14 及更低版本，手势返回事件发给「手势所在的那一侧 Activity」；Android 15+ 对同 App 的嵌入 Activity，返回会结束顶层 Activity，而不是按滑动方向分侧。
- 大屏分栏的转场由 Shell 的 `ActivityEmbeddingController` 处理，而不是 WMS 核心直接写死。

**源码路径（新版本，不含行号）**：

- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/activityembedding/ActivityEmbeddingController.java`
- `frameworks/base/core/java/android/window/WindowMetrics.java`
- `frameworks/base/core/java/android/view/WindowMetrics.java`
- AndroidX：`androidx.window.embedding`（App 侧 API，非 AOSP）

**优点**：大屏上无需重写 Activity 结构就能获得分栏；**代价**：返回栈、insets、焦点、生命周期都比分屏更复杂，定制时不能只改 WMS 的窗口边界。

**排障入口**：

```bash
adb shell dumpsys activity activities | grep -i embedded
adb shell dumpsys window | grep -i -E "embed|split"
```

### 2.3 知识点三：Android 15 的 edge-to-edge 强制——系统栏不再替应用让位

**变化**：targetSdk 35 的应用在 Android 15+ 上默认 edge-to-edge：

- `PhoneWindow` 设置 `PRIVATE_FLAG_EDGE_TO_EDGE_ENFORCED`，`mDecorFitsSystemWindows=false`；
- 状态栏、手势导航栏透明；三键导航栏保留半透明 scrim；
- `Window.setDecorFitsSystemWindows()` 在强制 edge-to-edge 后**不能**恢复旧布局；
- `screenWidthDp` / `screenHeightDp` 不再扣除系统栏，布局几何要以 `WindowMetrics` + `WindowInsets` 为准；
- 显示挖孔的 `LAYOUT_IN_DISPLAY_CUTOUT_MODE_DEFAULT/SHORT_EDGES/NEVER` 对非浮动窗口按 `ALWAYS` 处理。

**源码路径（新版本）**：

- `frameworks/base/core/java/com/android/internal/policy/PhoneWindow.java`
- `frameworks/base/core/java/android/view/Window.java`
- `frameworks/base/core/java/android/view/WindowManager.java`
- `frameworks/base/core/java/android/view/WindowMetrics.java`
- `frameworks/base/core/java/android/view/WindowInsets.java`

**优点**：视觉一致、内容真正铺满、折叠屏/平板不再出现「系统栏黑边」；**代价**：所有依赖「屏幕高度减去状态栏」的旧布局会重叠，必须改用 insets。

**排障**：

```bash
adb shell dumpsys window | grep -E "mFrame|mInsetsState|cutout"
adb shell wm size
adb shell wm density
```

### 2.4 知识点四：Android 15 的桌面窗口化预演与多实例

**变化**：Android 15 起，部分大屏设备/开发者选项引入桌面窗口化（desktop windowing）预演：

- 窗口可自由缩放、有任务栏与窗口装饰；
- `Jetpack WindowManager` 提供 `windowEngagementInfo` / `EngagementMode.PRECISE_POINTER`，App 可据此切换桌面优化 UI；
- 锁定方向的 App 在桌面模式下可被自由 resize；
- 支持「New Window」多实例入口（manifest 属性 / `PROPERTY_SUPPORTS_MULTI_INSTANCE_SYSTEM_UI`）。

**源码路径（新版本）**：

- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/DesktopModeController.java`
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/DesktopModeWindowDecoration.java`
- `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/DesktopRepository.kt`

**优点**：平板/车机/桌面底座的生产力提升；**代价**：Activity 会被频繁 resize/重建，固定方向、固定尺寸、单实例假设都会失效。

**排障**：

```bash
adb shell dumpsys window | grep -i desktop
adb shell wm set-desktop-mode-enabled true   # 具体命令按版本/厂商确认
```

### 2.5 知识点五：Android 16 的大屏默认「忽略方向与 resizeableActivity」

**变化**：targetSdk 36 的应用，在 smallest width ≥ 600dp 的显示上（平板、桌面窗口化）：

- 系统忽略 `screenOrientation`（portrait/landscape/reverse/sensor/user 等）；
- 忽略 `resizeableActivity` 的所有取值；
- 忽略 `minAspectRatio` / `maxAspectRatio`；
- `setRequestedOrientation()` 等运行时调用同样失效；
- App 默认进入可 resize 的多窗口/桌面窗口化，不再 pillarbox。

**临时 opt-out**：`android.window.PROPERTY_COMPAT_ALLOW_RESTRICTED_RESIZABILITY=true`，写在 `<activity>` 或 `<application>`；**仅对 targetSdk 36 有效**，targetSdk 37+ 在 sw≥600dp 上始终忽略限制。

**例外**：sw<600dp 的手机/折叠屏外屏、游戏（按 `appCategory`）、用户在宽高比设置中选择「应用默认行为」、OEM 覆盖。

**源码路径（新版本）**：

- `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`
- `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java`
- `frameworks/base/services/core/java/com/android/server/wm/WindowState.java`
- `frameworks/base/core/java/android/window/DesktopModeFlags.java`（类名/路径按 tag 复核）

**优点**：大屏不再被手机式固定方向绑架，分屏/桌面模式体验统一；**代价**：所有「锁竖屏」「锁横屏」「固定宽高比」的定制都要改成响应式布局 + 状态保存。

**排障**：

```bash
adb shell dumpsys window displays | grep -E "mDisplayId|smallestScreenWidthDp"
adb shell dumpsys activity activities | grep -E "mResizeMode|screenOrientation"
adb shell wm size
```

### 2.6 知识点六：显示准入、远程屏与投屏安全

**DisplayWindowPolicyController**：虚拟屏/远程屏的准入策略。Android 15/16 的 AOSP 变化包括：

- 虚拟屏默认支持 `WINDOWING_MODE_MULTI_WINDOW`（不再由 `virtual_display_multi_window_mode_support` flag 控制）；
- `canActivityBeLaunched()` 增加 `isResultExpected`、`IntentSender` 等参数；
- `DisplayWindowPolicyControllerHelper.launchAllowedByDisplayPolicy()` 在 `enforceRemoteDeviceOptOutOnAllVirtualDisplays` flag 下，对 `TYPE_VIRTUAL`/`TYPE_WIFI` 显示要求 Activity 声明 `android:canDisplayOnRemoteDevices=true`。

源码路径：

- `frameworks/base/core/java/android/window/DisplayWindowPolicyController.java`
- `frameworks/base/services/core/java/com/android/server/wm/DisplayWindowPolicyControllerHelper.java`
- `frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java`

**MediaProjection 安全（Android 14+）**：

- 必须声明 `FOREGROUND_SERVICE_MEDIA_PROJECTION`，并先以 `mediaProjection` 类型 `startForeground()`，再 `getMediaProjection()`；
- 授权 Intent 单次使用，`createVirtualDisplay()` 每个 `MediaProjection` 只能调用一次；
- 用户可选择「共享单个 App 窗口」；`FLAG_SECURE` 窗口在捕获中显示为黑屏。

源码路径：

- `frameworks/base/core/java/android/media/projection/MediaProjection.java`
- `frameworks/base/core/java/android/media/projection/MediaProjectionManager.java`
- `frameworks/base/services/core/java/com/android/server/media/projection/MediaProjectionManagerService.java`

**对 WMS 定制的影响**：车机/多屏项目若把副屏当「远程屏」，必须同时处理 `DisplayWindowPolicyController` 的准入与 MediaProjection 的前台服务类型，否则表现为「应用能启动但投屏黑屏」或「Activity 被拒」。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 版本迁移检查流程

```mermaid
flowchart TD
    START["升级 targetSdk 或换基线"] --> CHECK1["检查 edge-to-edge 与 insets"]
    CHECK1 --> CHECK2["检查 resize 与 orientation 假设"]
    CHECK2 --> CHECK3["检查多实例与状态保存"]
    CHECK3 --> CHECK4["检查输入窗口与显示是否对齐"]
    CHECK4 --> CHECK5["检查虚拟屏/远程屏准入"]
    CHECK5 --> CHECK6["检查 MediaProjection 前台服务类型"]
    CHECK6 --> TEST["台架回归：分屏/桌面/折叠/投屏"]
```

### 3.2 一次窗口 resize 的跨版本差异

```mermaid
sequenceDiagram
    participant USER as 用户
    participant SHELL as WindowManagerShell
    participant WMS as WMS
    participant APP as App
    participant SF as SurfaceFlinger
    USER->>SHELL: 拖拽窗口边缘/进入桌面模式
    SHELL->>WMS: 请求 resize/进入 desktop
    WMS->>APP: configuration change 或 relaunch
    APP->>WMS: relayout 新 bounds
    WMS->>SF: SurfaceControl 事务
    SF-->>USER: 新窗口上屏
    Note over APP: Android 16 大屏默认不再接受固定方向/固定 resizeable
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 14/15/16 的 WMS 最大变化是什么？
**常考厂商**：小米 / OPPO / 比亚迪
**考点**：版本演进主线
**答案**：
- Android 14：`WindowInfosListener` 签名扩展为窗口 + 显示信息，Activity Embedding 返回行为有版本差异，MediaProjection 增加前台服务类型与单次授权。
- Android 15：targetSdk 35 强制 edge-to-edge，系统栏透明、`screenWidthDp/screenHeightDp` 不再扣系统栏；桌面窗口化预演。
- Android 16：sw≥600dp 且 targetSdk 36 时忽略 `screenOrientation`/`resizeableActivity`/宽高比，桌面窗口化推进；edge-to-edge opt-out 失效。
- **加分项**：变化主线是「大屏默认多窗口 + edge-to-edge + 输入/显示一致性」，不是单纯加 API。

### Q2. `WindowInfosListener` 是做什么的？Android 14 改了什么？
**常考厂商**：字节 / 华为
**考点**：输入窗口同步
**答案**：
- 它把 SurfaceFlinger 的输入窗口信息（`InputWindowHandle`、触摸区域、显示变换）同步给 InputDispatcher。
- Android 14 起 `onWindowInfosChanged` 增加 `DisplayInfo[]`，`register()` 返回缓存的窗口/显示信息，避免注册瞬间丢帧。
- AOSP 曾在 14 QPR 尝试节流 `WindowInfosListenerInvoker`，后因输入窗口与显示不一致回退，说明该链路不能用「省 Binder」优先。
- 路径：`frameworks/base/core/java/android/window/WindowInfosListener.java`、`frameworks/native/services/surfaceflinger/WindowInfosListenerInvoker.cpp`。

### Q3. 为什么 Android 14 QPR 的 WindowInfos 节流被回退？
**常考厂商**：OPPO / vivo
**考点**：输入与显示一致性
**答案**：
- 节流在未 ack 时延迟/覆盖更新，减少 Binder 内存；但输入窗口信息落后于显示窗口，会出现点击命中错误窗口。
- AOSP 回退并补了「可见性变化强制更新」的修复；说明输入窗口更新必须与显示帧对齐。
- **加分项**：排障时同时看 `dumpsys input` 与 `dumpsys SurfaceFlinger`，不要只怪 InputDispatcher。

### Q4. Android 15 强制 edge-to-edge 后，`setDecorFitsSystemWindows` 还有用吗？
**常考厂商**：小米 / 荣耀
**考点**：edge-to-edge
**答案**：
- 对 targetSdk 35 的应用，`PhoneWindow` 设置 `PRIVATE_FLAG_EDGE_TO_EDGE_ENFORCED`、`mDecorFitsSystemWindows=false`；强制后 `setDecorFitsSystemWindows` 不能恢复旧布局。
- 状态栏/手势导航栏透明，三键导航栏有 scrim；挖孔模式对非浮动窗口按 `ALWAYS` 处理。
- 正确做法是用 `WindowInsets`/`WindowMetrics` 处理安全区，而不是继续扣状态栏高度。
- 路径：`frameworks/base/core/java/com/android/internal/policy/PhoneWindow.java`、`android/view/Window.java`。

### Q5. 为什么 Android 15 上 `screenHeightDp` 不再等于「可用高度」？
**常考厂商**：腾讯 / 快手
**考点**：WindowMetrics 与 insets
**答案**：
- targetSdk 35 起 `screenWidthDp/screenHeightDp` 与系统栏 insets 解耦，不再扣除状态栏/导航栏。
- 布局几何要用 `WindowMetrics.getBounds()` + `WindowInsets`，不要用 `displayMetrics.heightPixels - statusBarHeight`。
- **加分项**：折叠屏/多窗口下 `getCurrentWindowMetrics()` 与 `getMaximumWindowMetrics()` 的差异要讲清。

### Q6. Activity Embedding 在 Android 14 与 15 的返回行为有什么区别？
**常考厂商**：华为 / 荣耀
**考点**：大屏分栏
**答案**：
- Android 14 及更低：手势返回发给「手势所在那一侧」的 Activity；左滑可能结束左窗格。
- Android 15+：同 App 的嵌入 Activity，返回结束顶层 Activity，不再按滑动方向分侧。
- 分栏转场由 Shell 的 `ActivityEmbeddingController` 处理，路径 `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/activityembedding/`。
- **加分项**：定制返回逻辑时不要假设「左滑=左窗格」。

### Q7. Android 16 为什么 `screenOrientation` 和 `resizeableActivity` 失效？
**常考厂商**：比亚迪 / 大疆 / 车厂
**考点**：大屏默认可调整
**答案**：
- targetSdk 36 且 smallest width ≥600dp 时，系统忽略 `screenOrientation`、`resizeableActivity`、`min/maxAspectRatio`，App 默认进入多窗口/桌面模式。
- 例外：sw<600dp、游戏、用户选择默认行为、OEM 覆盖。
- 临时 opt-out 是 `android.window.PROPERTY_COMPAT_ALLOW_RESTRICTED_RESIZABILITY=true`，仅 API 36 有效；API 37+ 始终忽略。
- **加分项**：正确做法是响应式布局 + `onConfigurationChanged`/状态保存，而不是继续锁方向。

### Q8. 桌面窗口化在 AOSP 里落在哪？
**常考厂商**：小米 / 联想
**考点**：WindowManager Shell
**答案**：
- 主要在 `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/`：`DesktopModeController`、`DesktopRepository`、`DesktopTasksController`、`DesktopTasksLimiter`、`DesktopModeWindowDecoration`。
- 任务上限由 `config_maxDesktopWindowingActiveTasks` 控制；多实例入口与 `PROPERTY_SUPPORTS_MULTI_INSTANCE_SYSTEM_UI` 相关。
- WMS 核心仍管窗口树，Shell 管桌面模式的交互、装饰与转场。
- **加分项**：桌面模式问题先分「WMS 窗口树」还是「Shell 桌面控制器」。

### Q9. 虚拟屏/远程屏上的 Activity 启动被拒，怎么查？
**常考厂商**：车厂 / Tier1
**考点**：DisplayWindowPolicyController
**答案**：
- 看 `DisplayWindowPolicyController.canActivityBeLaunched` 与 `DisplayWindowPolicyControllerHelper.launchAllowedByDisplayPolicy`。
- Android 15/16 对 `TYPE_VIRTUAL`/`TYPE_WIFI` 显示可能要求 Activity 声明 `android:canDisplayOnRemoteDevices=true`。
- 用 `dumpsys window displays`、`dumpsys activity activities` 看 displayId、windowingMode、blocked 原因。
- **加分项**：虚拟屏默认支持 multi-window 后，不能再用旧 flag 判断。

### Q10. Android 14 的 MediaProjection 为什么容易崩？和 WMS 有什么关系？
**常考厂商**：腾讯 / 字节 / 车厂
**考点**：投屏安全
**答案**：
- targetSdk 34 起必须声明 `FOREGROUND_SERVICE_MEDIA_PROJECTION`，先以 `mediaProjection` 类型 `startForeground()`，再 `getMediaProjection()`。
- 授权 Intent 单次使用，`createVirtualDisplay()` 每个 `MediaProjection` 只能一次；否则 `SecurityException`。
- `FLAG_SECURE` 窗口在捕获中黑屏，这是 WMS/窗口属性与 MediaProjection 的交界。
- **加分项**：用户可选择共享单个 App 窗口，定制投屏不要假设总是全屏。

---

## 5. 新手阅读指引

#### 第 1 步：先建立「版本 + targetSdk」坐标系
- **读什么**：本文 1.4 总表。
- **为什么读**：同一个 API 在 targetSdk 34/35/36 上行为不同，先确定版本再谈代码。
- **答案要点**：14 输入/分栏/投屏；15 edge-to-edge/桌面预演；16 大屏默认 resize。
- **自测问题**：targetSdk 35 与 36 在 edge-to-edge 上差在哪？

#### 第 2 步：读 Android 13 基线专题
- **读什么**：`wms/02_window_add`、`wms/07_surface_lifecycle`、`wms/10_multiuser_display`、`wms/13_customization`。
- **为什么读**：新版本变的是策略，窗口树/Session/BLAST 的对象关系仍是基础。
- **答案要点**：Session → WMS.addWindow → WindowState → SurfaceControl/BLAST。
- **自测问题**：窗口 Surface 是谁创建的？BLAST 解决什么问题？

#### 第 3 步：读新版本源码路径
- **读什么**：`WindowInfosListener.java`、`PhoneWindow.java`、`WindowManagerShell/desktopmode/`、`DisplayWindowPolicyController.java`。
- **为什么读**：版本差异最终落在这些文件；不要在新版本里找 Android 13 的行号。
- **答案要点**：输入同步、edge-to-edge、桌面模式、显示准入各自的责任文件。
- **自测问题**：桌面窗口化为什么在 Shell 而不是 WMS 核心？

#### 第 4 步：动手验证
```bash
adb shell dumpsys window displays
adb shell dumpsys window | grep -E "mFrame|Insets|cutout"
adb shell dumpsys activity activities | grep -E "resizeMode|orientation"
adb shell dumpsys input | head -80
adb shell dumpsys SurfaceFlinger | grep -i -E "layer|display"
```

---

## 6. 边界说明

**深入分析**：
- Android 13 基线的窗口添加、层级树、Surface/BLAST、Session、输入焦点；
- Android 14/15/16 的公开行为变更、AOSP 路径与迁移影响。

**简要说明**：
- 新版本不提供行号：不同 tag、QPR、厂商分支行号都会变；本文只给路径与类/方法名。
- 桌面窗口化的设备可用性、任务上限、QPR 节奏随产品和厂商配置变化，必须以目标设备为准。
- AndroidX `androidx.window` 是 App 侧库，不是 AOSP WMS 源码；本文只把它作为调用方提及。

**明确不做**：
- 不声称 Android 14/15/16 的某个行为在所有设备上都一致；
- 不把社区文章的行号当作新版本事实；
- 不把「Android 16 桌面窗口化」简化成「所有设备默认桌面模式」。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["WMS 版本演进"]
    SELF --> ATMS["ATMS 任务与 Activity"]
    SELF --> SHELL["WindowManagerShell 桌面/分栏"]
    SELF --> SF["SurfaceFlinger 图层与输入窗口"]
    SELF --> INPUT["InputDispatcher 输入"]
    SELF --> DM["DisplayManager 显示"]
    SELF --> MP["MediaProjection 投屏"]
    SELF --> POLICY["DisplayWindowPolicyController"]
```

| 关联模块 | 版本变化点 | 关键路径 | 业务边界 |
|---|---|---|---|
| ATMS | 大屏 resize/orientation、任务组织 | `services/core/java/com/android/server/wm/ActivityTaskManagerService.java` | Activity/Task 生命周期与启动模式 |
| WindowManagerShell | Activity Embedding、桌面窗口化、转场 | `libs/WindowManager/Shell/src/com/android/wm/shell/` | 窗口特效、桌面模式、分栏交互 |
| SurfaceFlinger | 输入窗口信息、Layer 可见性 | `native/services/surfaceflinger/`、`libs/gui/WindowInfosListenerReporter.cpp` | 合成、输入窗口信息上报 |
| InputDispatcher | 触摸/按键命中 | `native/services/inputflinger/dispatcher/` | 输入事件分发与 ANR |
| DisplayManager | 多屏/虚拟屏/远程屏 | `services/core/java/com/android/server/display/` | 显示设备管理与热插拔 |
| MediaProjection | 投屏权限与单次授权 | `services/core/java/com/android/server/media/projection/` | 屏幕捕获授权与虚拟屏 |

**逐模块业务说明**：
- **ATMS**：决定 Activity 在哪个 Task/Display、以什么 windowingMode 启动；Android 16 的大屏默认 resize 最终由 ATMS/WMS 协同落实。
- **WindowManagerShell**：SystemUI 侧的窗口策略实现；桌面窗口化、Activity Embedding 的交互与转场都在这里，不在 WMS 核心。
- **SurfaceFlinger**：合成与输入窗口信息的上报者；`WindowInfosListener` 把它的信息转给 InputDispatcher。
- **InputDispatcher**：消费输入窗口信息并做命中；输入错位要同时查 SF 与 WMS。
- **DisplayManager**：多屏/虚拟屏/远程屏的设备模型；`DisplayWindowPolicyController` 在其上做准入。
- **MediaProjection**：投屏授权与虚拟屏创建；与 WMS 的 `FLAG_SECURE`、虚拟屏策略交界。

---

## 8. 教学专家补充

### 8.1 迁移检查表（targetSdk 34/35/36）

| 检查项 | 34 | 35 | 36 |
|---|---|---|---|
| edge-to-edge | 可选 | 强制 | 强制，opt-out 失效 |
| `screenWidthDp/HeightDp` | 扣系统栏 | 不扣 | 不扣 |
| orientation/resizeable | 尊重 | 尊重 | sw≥600dp 忽略 |
| Activity Embedding 返回 | 按手势侧 | 顶层 Activity | 顶层 Activity |
| MediaProjection | FGS 类型/单次授权 | 同左 | 同左 |
| 虚拟屏 multi-window | 受 flag 控制 | 默认支持 | 默认支持 |

### 8.2 易错点

1. **在新版本源码里找 Android 13 行号**：行号会漂移，必须以 tag 重新 `grep`。
2. **以为 `setDecorFitsSystemWindows` 能关掉 edge-to-edge**：targetSdk 35 强制后无效。
3. **继续用 `screenHeightDp` 算可用高度**：35 起与 insets 解耦。
4. **以为 `resizeableActivity=false` 还能锁住大屏**：targetSdk 36 + sw≥600dp 失效。
5. **把桌面窗口化当成 WMS 核心**：交互/装饰在 WindowManagerShell。
6. **投屏崩溃只查 MediaProjection**：还要查前台服务类型、授权顺序、`FLAG_SECURE`。

### 8.3 调试入口

```bash
# 窗口/显示/insets
adb shell dumpsys window displays
adb shell dumpsys window | grep -E "mFrame|mInsetsState|cutout|mDisplayId"
# Activity 任务与 resize
adb shell dumpsys activity activities | grep -E "resizeMode|screenOrientation|mDisplayId"
# 输入窗口
adb shell dumpsys input | head -100
# SurfaceFlinger layer
adb shell dumpsys SurfaceFlinger | grep -i -E "layer|display"
# 桌面模式（命令按版本/厂商确认）
adb shell wm set-desktop-mode-enabled true
```

### 8.4 新版源码位置索引

| 版本 | 主题 | 路径（相对 AOSP 根） |
|---|---|---|
| 14 | 输入窗口信息 | `frameworks/base/core/java/android/window/WindowInfosListener.java` |
| 14 | SF 输入窗口上报 | `frameworks/native/services/surfaceflinger/WindowInfosListenerInvoker.cpp`、`frameworks/native/libs/gui/WindowInfosListenerReporter.cpp` |
| 14 | Activity Embedding | `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/activityembedding/ActivityEmbeddingController.java` |
| 14 | WindowMetrics | `frameworks/base/core/java/android/view/WindowMetrics.java` |
| 15 | edge-to-edge | `frameworks/base/core/java/com/android/internal/policy/PhoneWindow.java`、`core/java/android/view/Window.java` |
| 15 | 桌面模式预演 | `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/DesktopModeController.java` |
| 15/16 | 显示准入 | `frameworks/base/core/java/android/window/DisplayWindowPolicyController.java`、`services/core/java/com/android/server/wm/DisplayWindowPolicyControllerHelper.java` |
| 16 | 桌面模式 | `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/desktopmode/`（`DesktopRepository.kt`、`DesktopTasksController.kt`、`DesktopTasksLimiter.kt`、`DesktopModeWindowDecoration.java`） |
| 16 | 大屏默认 resize | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`、`ActivityTaskManagerService.java` |
| 14+ | 投屏安全 | `frameworks/base/core/java/android/media/projection/MediaProjection.java`、`services/core/java/com/android/server/media/projection/MediaProjectionManagerService.java` |

> 查看方式：`https://android.googlesource.com/platform/frameworks/base/+/refs/tags/android-15.0.0_r1/<路径>`；把 tag 换成 `android-14.0.0_r*` / `android-16.0.0_r*`。不同 QPR/厂商分支路径可能移动，以 `cs.android.com` 搜索类名为准。

### 8.5 参考来源

- Android 15 edge-to-edge：`https://developer.android.com/develop/ui/views/layout/edge-to-edge`
- Android 16 行为变更（大屏方向/可调整大小）：`https://developer.android.com/about/versions/16/behavior-changes-16`
- 桌面窗口化（AOSP）：`https://source.android.com/docs/core/display/desktop-windowing`
- Activity Embedding：`https://developer.android.com/develop/ui/views/layout/activity-embedding`
- WindowManager 扩展：`https://source.android.com/docs/core/display/windowmanager-extensions`
- MediaProjection：`https://developer.android.com/media/grow/media-projection`
- AOSP 源码：`https://android.googlesource.com/platform/frameworks/base/`

### 8.6 与其他专题的衔接

- Android 13 基线：`wms/02_window_add`、`wms/03_window_hierarchy`、`wms/07_surface_lifecycle`、`wms/10_multiuser_display`、`wms/13_customization`。
- Surface/BLAST：`sf/02_display_pipeline`、`sf/04_buffer_queue`。
- 输入：`ims/04_input_dispatcher`、`ims/05_focus_target`。
- 多屏/投屏：`wms/12_casting_security`、`sf/08_practice`。
- 开机与 SystemServer：`boot/05_systemserver`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把版本差异表再抄一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。本篇证据以版本 tag、类与方法名、行为变更和 `dumpsys` 字段为主，不引用新版本行号。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 Android 有 targetSdk 概念；知道老版本应用在新系统上可能被动改变默认行为 | 不看本文能说出「同一个 App，targetSdk 不同，系统给它的默认策略可能不同」 | 答不出先补 Android 13 基线的 `wms/02_window_add`、`wms/10_multiuser_display` |
| 最近发展区（借力可学会） | Android 14 的 `WindowInfosListener` 签名与节流回退、Activity Embedding 返回差异、Android 15 强制 edge-to-edge、桌面窗口化、Android 16 大屏默认忽略方向与 `resizeableActivity`、远程屏准入、MediaProjection 前台服务类型与单次授权 | 借助 1.4 总表与 2.1-2.6 节，能按「版本 + targetSdk」判断默认策略并列出迁移检查项 | 先看 1.4 总表 → 再看 3.1 迁移流程图 → 只卡壳处回看对应知识点 |
| 超出当前区（暂不要求） | 各 QPR 与厂商分支的具体差异、AndroidX `androidx.window` 实现细节、桌面模式可用性开关的完整源码 | 知道它们随 QPR/设备/厂商配置变化，必须以目标设备为准即可 | 读第 6 章边界说明；后续按 tag 查看 `android-15.0.0_r1` 等源码 |

**先行组织者（读前 30 秒）**：把版本迁移想成「换一套默认物业规约」：房子（WMS 的对象模型）没变，但新规约改了四件事——系统栏是否透明让住户自己躲（edge-to-edge）、房间能不能自己规定朝向（resize/orientation）、门禁怎么记出入（输入窗口信息同步）、外来录像机进门要哪些证件（虚拟屏与 MediaProjection 准入）。

**本专题 3 个关键锚点（记住这 3 处，主链就散不了）**：
1. **版本 + targetSdk 坐标系**：1.4 总表把 Android 13/14/15/16 与 targetSdk 34/35/36 的默认策略一次摆清。
2. **Android 14 输入窗口同步**：`WindowInfosListener.onWindowInfosChanged(InputWindowHandle[] windowHandles, DisplayInfo[] displayInfos)` 与返回缓存的 `register()`，以及 QPR 节流回退（`WindowInfosListenerInvoker.cpp`、`WindowInfosListenerReporter.cpp`）。
3. **Android 15/16 行为变更落点**：`PRIVATE_FLAG_EDGE_TO_EDGE_ENFORCED`、`PROPERTY_COMPAT_ALLOW_RESTRICTED_RESIZABILITY=true`、`DisplayWindowPolicyController` 与 `launchAllowedByDisplayPolicy()`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 tag、类名和 flag，把「为什么升级系统或 targetSdk 后界面会变」讲明白。

**我的 30 秒人话版**：
> 系统升级后，App 原来依赖的几个默认假设可能被改掉。一是状态栏不再自动给内容让地方，画面会铺到状态栏下面；二是平板/大屏上系统可能不再允许 App 锁死竖屏或固定大小，会强行把它放进可缩放的窗口；三是投屏的规矩变严了，要先声明前台服务、每次授权只能用一次、每个授权只能建一块虚拟屏；四是输入和显示的同步更严格，系统宁可多同步也不愿出现点错位置。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的证据（版本 tag / 路径 / 字段） | 回填后的一句修正 |
|---|---|---|
| 「输入同步更严格」指什么 | `WindowInfosListener.java`（Android 14+）：`onWindowInfosChanged` 从只收窗口句柄扩展为 `InputWindowHandle[]` + `DisplayInfo[]`；`register()` 从 `void` 改为返回缓存；以 `android-14.0.0_r*` tag 为准 | 多屏/折叠屏下输入坐标必须同时知道显示信息；返回缓存避免注册瞬间错过一帧 |
| 为什么节流被回退 | 2.1 节：Android 14 QPR 的 `WindowInfosListenerInvoker` 节流导致输入窗口与显示不一致（输入错位），AOSP 回退并补「可见性变化强制更新」 | 这条链路不能用「省 Binder」优先，排障要同时看 `dumpsys input` 与 `dumpsys SurfaceFlinger` |
| 「系统栏不让位」怎么判 | 2.3 节：targetSdk 35 强制 edge-to-edge，`PhoneWindow` 设 `PRIVATE_FLAG_EDGE_TO_EDGE_ENFORCED`、`mDecorFitsSystemWindows=false`；`setDecorFitsSystemWindows()` 不能恢复旧布局；`screenWidthDp`/`screenHeightDp` 不再扣系统栏 | 布局几何改用 `WindowMetrics` + `WindowInsets` |
| 「锁屏方向失效」的边界 | 2.5 节：targetSdk 36 且 smallest width ≥ 600dp 时忽略 `screenOrientation`、`resizeableActivity`、`minAspectRatio`/`maxAspectRatio`，`setRequestedOrientation()` 同样失效 | 临时 opt-out 是 `PROPERTY_COMPAT_ALLOW_RESTRICTED_RESIZABILITY=true`，仅 API 36 有效，API 37+ 始终忽略 |
| 「投屏规矩变严」具体是什么 | 2.6 节：声明 `FOREGROUND_SERVICE_MEDIA_PROJECTION`，先以 `mediaProjection` 类型 `startForeground()` 再 `getMediaProjection()`；授权 Intent 单次使用，`createVirtualDisplay()` 每个 `MediaProjection` 只能调用一次 | `FLAG_SECURE` 窗口在捕获中显示为黑屏；用户可只共享单个 App 窗口 |

**本轮过关标准**：合上文档，能按「14 输入/分栏/投屏；15 edge-to-edge/桌面预演；16 大屏默认 resize」讲清三条主线，并说出每个变更对应 targetSdk 的生效范围。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照原文）**：
1. **追问**：Android 14 QPR 的 WindowInfos 节流为什么被回退？排障时怎么用这个教训？
   - **答**：节流在未 ack 时延迟/覆盖更新，输入窗口信息落后于显示，出现点击命中错误窗口；AOSP 回退并补「可见性变化强制更新」。排障时同时看 `dumpsys input` 与 `dumpsys SurfaceFlinger`，不要只怪 InputDispatcher。
   - **源码证据**：2.1 节「AOSP 的节流教训」与路径 `WindowInfosListenerInvoker.cpp`、`WindowInfosListenerReporter.cpp`；Q3。
2. **追问**：targetSdk 35 下 `setDecorFitsSystemWindows()` 还有用吗？`screenHeightDp` 为什么不能当可用高度？
   - **答**：强制 edge-to-edge 后不能恢复旧布局；`screenWidthDp/screenHeightDp` 与系统栏 insets 解耦，不再扣除状态栏/导航栏，应使用 `WindowMetrics.getBounds()` + `WindowInsets`。
   - **源码证据**：2.3 节；Q4、Q5；`PhoneWindow.java`、`Window.java`、`WindowMetrics.java`。
3. **追问**：Activity Embedding 在 Android 14 与 15 的返回行为有什么区别？定制时要注意什么？
   - **答**：Android 14 及更低手势返回发给「手势所在那一侧」；Android 15+ 同 App 的嵌入 Activity 返回结束顶层 Activity，不再按滑动方向分侧；分栏转场由 Shell 的 `ActivityEmbeddingController` 处理，不要假设「左滑=左窗格」。
   - **源码证据**：2.2 节；Q6；`activityembedding/ActivityEmbeddingController.java`。
4. **追问**：虚拟屏/远程屏上的 Activity 启动被拒，Android 15/16 多了哪些原因？
   - **答**：虚拟屏默认支持 `WINDOWING_MODE_MULTI_WINDOW`（不再由 `virtual_display_multi_window_mode_support` flag 控制）；`canActivityBeLaunched()` 增加 `isResultExpected`、`IntentSender` 等参数；在 `enforceRemoteDeviceOptOutOnAllVirtualDisplays` flag 下 `launchAllowedByDisplayPolicy()` 对 `TYPE_VIRTUAL`/`TYPE_WIFI` 显示要求 Activity 声明 `android:canDisplayOnRemoteDevices=true`。
   - **源码证据**：2.6 节；Q9；`DisplayWindowPolicyController.java`、`DisplayWindowPolicyControllerHelper.java`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「在新版本源码里找 Android 13 行号」→ 错，行号会漂移，必须以 tag 重新 `grep`（8.2 第 1 条）。
- **反例 2**：「`setDecorFitsSystemWindows` 能关掉 edge-to-edge」→ 错，targetSdk 35 强制后无效（8.2 第 2 条）。
- **反例 3**：「`resizeableActivity=false` 还能锁住大屏」→ 错，targetSdk 36 + sw≥600dp 失效（8.2 第 4 条）。
- **反例 4**：「桌面窗口化就是 WMS 核心」→ 错，交互/装饰在 WindowManagerShell 的 `desktopmode/`（8.2 第 5 条）。
- **反例 5**：「Android 16 桌面窗口化 = 所有设备默认桌面模式」→ 错，第 6 章明确不把两者等同，可用性随设备形态、QPR 与厂商配置变化。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出「版本 + targetSdk」组合对应的默认策略 → 回看 1.4 总表、8.1 迁移检查表。
2. 把 edge-to-edge、resize/orientation、输入同步、投屏准入混成一件事 → 回看 1.3 的四件事、2.1-2.6。
3. 说结论时引用了新版本行号或社区行号 → 回看 6 边界说明、8.4 新版源码位置索引，改用 tag + 类名检索。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一套迁移检查流程迁移到新版本评估。

**三句话压缩版**：
1. **是什么**：WMS 的稳定内核（`WindowManagerService`、`WindowState`、`WindowContainer`、`RootWindowContainer`、`DisplayContent`、`Session`、`SurfaceControl`/BLAST、WindowManagerShell）没变，变的是窗口默认策略。
2. **怎么走**：Android 14 做深窗口信息同步（`WindowInfosListener` 加 `DisplayInfo[]`）与大屏分栏（Activity Embedding），Android 15 强制 edge-to-edge 并预演桌面窗口化，Android 16 把大屏默认可调整大小写进平台策略；新版本源码以 `android-14.0.0_r*`、`android-15.0.0_r1`、`android-16.0.0_r*` tag 复核。
3. **为什么/边界**：升级后要按 3.1 流程逐项检查 edge-to-edge/insets、resize/orientation、多实例状态、输入窗口对齐、显示准入、MediaProjection 前台服务类型；不声称所有设备行为一致，也不编造新版本行号。

**口述版板书（不看原文，在纸上按顺序画）**：
- 横轴画四个版本格子：`13 基线`、`14`（写 `WindowInfosListener` 签名变化 + Embedding 返回 + MediaProjection FGS/单次授权）、`15`（写 targetSdk 35 edge-to-edge、`screenWidthDp` 不扣系统栏、desktopmode 预演）、`16`（写 targetSdk 36 sw≥600dp 忽略 `screenOrientation`/`resizeableActivity`，opt-out 仅 36）。
- 横轴下画一条迁移流水线（3.1）：`edge-to-edge/insets` → `resize/orientation` → `多实例/状态保存` → `输入窗口对齐` → `虚拟屏/远程屏准入` → `MediaProjection FGS` → `台架回归 分屏/桌面/折叠/投屏`；右侧再挂三列调试命令：`dumpsys window displays`、`dumpsys activity activities | grep -E "resizeMode|screenOrientation|mDisplayId"`、`dumpsys input | head -100`。

**迁移题（换场景仍用同一框架）**：
- 问题：一个新项目要直接以 Android 16 为目标平台，图表要「0 崩溃、0 重叠」，按本专题应在哪些阶段拦截？
- 参考思路：先按 1.4 总表确定 targetSdk 36 的默认策略；按 3.1 流程锁定三处必改——edge-to-edge 改用 `WindowMetrics` + `WindowInsets`、响应式布局 + `onConfigurationChanged`/状态保存替代锁方向或固定宽高比、投屏声明 `FOREGROUND_SERVICE_MEDIA_PROJECTION` 并按序调用 `startForeground()`/`getMediaProjection()`/单次 `createVirtualDisplay()`；最后按 8.1 检查表逐项回归。
- **参考思路的正确性提示**：以上均来自本文 2.1-2.6 与 8.1，具体设备形态（sw 阈值、QPR、OEM 覆盖）需实测确认。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看原文，按版本写出「14 输入/分栏/投屏、15 edge-to-edge/桌面预演、16 大屏默认 resize」四条主线，并注明各自 targetSdk。
2. 解释 `WindowInfosListener` 的 `onWindowInfosChanged` 与 `register()` 在 Android 14 改了什么、为什么 QPR 节流被回退。
3. 给定「targetSdk 36 App 在平板上锁竖屏失效」，按 1.4/2.5/8.1 给出判断依据与改造方案（含 opt-out 的有效边界）。

**回到原文补课路径**：
- 坐标系与总表：回看 1.2、1.4。
- Android 14：回看 2.1、2.2、Q2、Q3、Q6。
- Android 15：回看 2.3、2.4、Q4、Q5。
- Android 16：回看 2.5、Q7、Q8。
- 显示准入与投屏安全：回看 2.6、Q9、Q10。
- 迁移检查与源码索引：回看 3.1、8.1、8.2、8.4；详细调试验证见 `wms/16_debugging`。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
