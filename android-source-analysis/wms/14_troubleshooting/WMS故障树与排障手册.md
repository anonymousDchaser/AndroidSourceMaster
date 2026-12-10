# WMS 故障树与排障手册（功能 14）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 深度案例库：本文是「症状速查表」；10 个从发现、取证到修复的完整模拟故障复盘见 [perf_debug 深度案例库](../../perf_debug/06_deep_cases/README.md)。

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`WindowManagerService.java`、`RootWindowContainer.java`、`DisplayContent.java`、`WindowState.java`、`WindowContainer.java`、`WindowSurfacePlacer.java`、`AppTransition.java`、`InputDispatcher.cpp`、`InputManagerService.java`、`WindowManagerGlobalLock.java`。
> 一句话摘要：WMS 的故障几乎都能归纳为「窗口没加上、层级不对、Surface 没就绪、焦点没给它、合成没跟上」五类；排障要同时看 `dumpsys window`、`dumpsys SurfaceFlinger`、`dumpsys input` 三份快照，缺一不可。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

WMS 是窗口的「总调度」：

- `WindowManagerService`（`WindowManagerService.java:359`）：Binder 门面、窗口增删、策略与显示管理。
- `RootWindowContainer`（`RootWindowContainer.java:169`）：所有 Display 的根，负责 `performSurfacePlacement`（785/796）。
- `DisplayContent`（`DisplayContent.java:263`）：一块屏幕的窗口树、IME、输入区域。
- `WindowState`（`WindowState.java:278`）：一个窗口的状态与 Surface 句柄，`attach`（1297）创建 Surface。
- `WindowContainer`（`WindowContainer.java:134`）：层级树基类，`mParent`（148）/`mChildren`（175）。
- `WindowSurfacePlacer`（`WindowSurfacePlacer.java:36`）：布局与 Surface 事务的触发器。
- `AppTransition`（`AppTransition.java:150`）：窗口切换动画。
- `InputDispatcher`：按 WMS 给的 focused window 分发输入。

### 1.2 为什么（Why）——为什么需要故障树

1. **WMS 是「状态 + 事务」**：窗口状态在 WMS，像素在 SurfaceFlinger，输入在 IMS；任意一环没对齐都表现为「界面不对」。
2. **层级树是动态的**：`WindowContainer` 的父子关系随 add/remove/relayout 变化，层级错乱往往不是单窗口问题。
3. **Surface 生命周期异步**：`WindowState.attach` 创建 Surface，但真正可见要等 SF 合成；`dumpsys window` 看不到 Surface 的 latch 状态。
4. **锁是全局的**：`mGlobalLock`（597/1219）保护整个窗口树，任何长耗时操作都可能拖死 system_server。
5. **多屏/投屏/虚拟屏**让 DisplayContent 与输入区域成倍增加，问题更难复现。

### 1.3 怎么做（How）——三份快照 + 一条时间线

| 快照 | 命令 | 能回答什么 |
|---|---|---|
| 窗口状态 | `dumpsys window` / `dumpsys window displays` | 窗口是否在树、层级、可见性、焦点 |
| 合成状态 | `dumpsys SurfaceFlinger` | Layer 是否存在、Z 序、合成方式、帧时间 |
| 输入状态 | `dumpsys input` | focused window、input channel、ANR |
| 时间线 | `perfetto`/`systrace`、`logcat -b system` | 谁在什么时候改了状态 |

### 1.4 故障树总图

```mermaid
graph TD
    SYM["症状：黑屏 白屏 层级错 焦点错 动画卡 输入不响应"]
    SYM --> WIN["dumpsys window 窗口树与焦点"]
    SYM --> SF["dumpsys SurfaceFlinger Layer 与合成"]
    SYM --> IN["dumpsys input focused window 与 channel"]
    WIN --> ROOT["定位到 add/layout/attach/transaction"]
    SF --> ROOT
    IN --> ROOT
    ROOT --> FIX["修复 验证 回退"]
```

**评述**：先看窗口树有没有这个窗口，再看 SF 有没有这个 Layer，最后看输入有没有把事件给它。

---

## 2. 核心代码剖析

### 2.1 知识点一：addWindow 的失败分支

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 1480（实测）
public int addWindow(Session session, IWindow client, LayoutParams attrs, int viewVisibility,
        int displayId, int requestUserId, InsetsVisibilitiesRequested insetsVisibilities,
        InputChannel outInputChannel, InsetsState outInsetsState,
        InsetsSourceControl[] outActiveControls, Rect outAttachedFrame,
        float[] outSizeCompatScale) { ... }
```

**这段在做什么**：校验 token、类型、权限、显示是否存在，创建 `WindowState`，把它挂到对应的 `DisplayContent`/`WindowToken`，再触发布局。

**常见失败返回**：

| 返回/异常 | 根因 | 排查 |
|---|---|---|
| `BAD_TOKEN` | token 失效/Activity 已销毁 | 看 `dumpsys window tokens` |
| `ADD_NOT_APP_TOKEN` | 子窗口没有父窗口 token | 检查 `WindowManager.LayoutParams.token` |
| `PERMISSION_DENIED` | 系统窗口类型权限不足 | 检查 `INTERNAL_SYSTEM_WINDOW`/`SYSTEM_ALERT_WINDOW` |
| `INVALID_DISPLAY` | displayId 不存在 | `dumpsys display` |

### 2.2 知识点二：层级树与布局触发

```java
// RootWindowContainer.java 行 169、785、796、1002（实测）
class RootWindowContainer extends WindowContainer<DisplayContent> { ... } // 行 169
void performSurfacePlacement() { ... }                                    // 行 785
void performSurfacePlacementNoTrace() { ... }                             // 行 796
private void applySurfaceChangesTransaction() { ... }                     // 行 1002

// WindowSurfacePlacer.java 行 36、57、97
class WindowSurfacePlacer { ... }                                         // 行 36
performSurfacePlacement();                                                 // 行 57
performSurfacePlacement();                                                 // 行 97
```

**这段在做什么**：`performSurfacePlacement` 从根开始遍历 `WindowContainer` 树，计算每个窗口的 frame、层级、可见性，最后 `applySurfaceChangesTransaction` 把变化写进 SurfaceControl 事务。

**排障要点**：

- `dumpsys window` 的树形输出就是 `WindowContainer` 结构；
- 层级错乱先看 `mChildren` 顺序与 `mParent`；
- 动画期间层级会临时变化，要在动画结束后再看。

### 2.3 知识点三：WindowState 与 Surface 生命周期

```java
// WindowState.java 行 278、1297（实测）
public class WindowState extends WindowContainer<WindowState> implements ... { ... } // 行 278
void attach() { ... }                                                              // 行 1297
```

**这段在做什么**：`attach` 创建 `SurfaceControl`，把窗口的 buffer 入口注册到 SF；窗口可见性变化通过 `SurfaceControl.Transaction` 设置。

**排障要点**：

- `dumpsys window` 里看 `mSurfaceControl`/`mHasSurface`；
- `dumpsys SurfaceFlinger` 里看对应 Layer 是否存在、是否有 buffer；
- 「窗口在但黑屏」通常是 Surface 没有 buffer 或 SF 没合成，不是 WMS 没加窗。

### 2.4 知识点四：焦点与 IME

```java
// DisplayContent.java 行 263、3865（实测）
class DisplayContent extends RootDisplayArea implements ... { ... } // 行 263
void setInputMethodWindowLocked(WindowState win) { ... }            // 行 3865

// InputDispatcher.cpp 行 1915、6267（实测）
InputEventInjectionResult InputDispatcher::findFocusedWindowTargetsLocked(...) // 行 1915
void InputDispatcher::setFocusedWindow(const FocusRequest& request)             // 行 6267
```

**这段在做什么**：WMS 决定 focused window 与 IME 目标，通过 `setFocusedWindow` 告诉 InputDispatcher；InputDispatcher 在 `findFocusedWindowTargetsLocked` 里把事件投给对应 channel。

**排障要点**：

- `dumpsys input` 看 `FocusedWindow` 与 `FocusedApplication`；
- 键盘弹不出：看 `mInputMethodWindow` 是否 attach、IME 的 show 请求是否被 WMS 接受；
- 点击无响应：看 focused window 是否是要接收的窗口。

### 2.5 知识点五：动画与 AppTransition

```java
// AppTransition.java 行 150、500、597（实测）
public class AppTransition implements Dump { ... }   // 行 150
synchronized (mGlobalLock) { ... }                   // 行 500
final WindowManagerGlobalLock mGlobalLock;           // 行 597
```

**这段在做什么**：`AppTransition` 管理 Activity 切换动画，动画期间窗口的可见性/层级会临时调整；所有操作在 `mGlobalLock` 下。

**排障要点**：

- 动画卡顿先看 `dumpsys gfxinfo` 与 SF 帧时间，不要只怪 WMS；
- 动画结束后窗口仍不可见，检查 `AppTransition` 是否 `transitionReady`；
- 车厂禁用动画后，部分窗口的可见性回调可能不触发，要验证。

### 2.6 知识点六：全局锁与死锁

```java
// WindowManagerService.java 行 597、1219（实测）
final WindowManagerGlobalLock mGlobalLock;   // 行 597
mGlobalLock = atm.getGlobalLock();           // 行 1219

// frameworks/base/services/core/java/com/android/server/wm/WindowManagerGlobalLock.java 行 8
public class WindowManagerGlobalLock { ... }
```

**这段在做什么**：`mGlobalLock` 与 ATMS 共享，保护窗口树、Activity 栈与相关状态；任何持锁的 Binder 回调/IO 都可能拖死 system_server。

**排障要点**：

- Watchdog/ANR trace 里看到 `WindowManagerGlobalLock`，找持锁线程；
- 不要在 WMS 锁内做跨进程调用、IO、`SurfaceControl` 同步等待；
- 厂商定制加回调时尤其容易引入锁反转。

### 2.7 知识点七：多屏与虚拟屏

**涉及对象**：`DisplayContent`、`DisplayManagerService`、`VirtualDisplay`、`DisplayArea`。

**排障要点**：

- `dumpsys display` 看 displayId/状态；
- `dumpsys window displays` 看每块屏的 focused window 与 IME；
- 虚拟屏没有输入时，检查 `DisplayContent` 的 input channel 与 `setInputMethodWindowLocked`；
- 投屏安全场景要同时看 `SurfaceControl` 的 secure 标志与 SF 的 capture 策略（见 `wms/12_casting_security`）。

### 2.8 知识点八：系统窗口与权限

**常见类型**：`TYPE_STATUS_BAR`、`TYPE_NAVIGATION_BAR`、`TYPE_APPLICATION_OVERLAY`、`TYPE_SYSTEM_ALERT`。

**排障要点**：

- `dumpsys window` 看窗口 type 与 owner uid；
- `SYSTEM_ALERT_WINDOW` 需要 AppOps/权限；
- 系统窗口被裁掉/不接收输入，检查 `InsetsSource` 与 `touchableRegion`（见 `wms/07_surface_lifecycle`）。

### 2.9 知识点九：dumpsys window 关键字段速查

| 字段 | 含义 | 排障用途 |
|---|---|---|
| `mCurrentFocus` | 当前焦点窗口 | 点击/键盘问题的第一入口 |
| `mFocusedApp` | 当前焦点 Activity | 判断是否切错 App |
| `mTopFullscreenOpaqueWindowState` | 顶层全屏不透明窗口 | 层级/遮挡判断 |
| `mInputMethodWindow` | IME 窗口 | 键盘不弹的第一现场 |
| `mHasSurface` | 是否已创建 Surface | 区分「没加窗」与「没像素」 |
| `isVisible` / `mViewVisibility` | 可见性 | 窗口是否被隐藏 |
| `mFrame` / `mAttrs` | 位置与类型 | 层级/裁剪/权限 |
| `mDisplayId` | 所属屏幕 | 多屏问题 |
| `mTouchableRegion` | 可触摸区域 | 点击不生效 |

**用法**：`dumpsys window` 输出很长，先 `grep -E "mCurrentFocus|mFocusedApp|mInputMethodWindow"` 定位，再展开对应窗口段。

### 2.10 知识点十：三份快照的交叉验证表

单看一份快照很容易误判，正确做法是把「窗口树 / Layer / 输入」按同一时刻对齐：

| 症状 | `dumpsys window` | `dumpsys SurfaceFlinger` | `dumpsys input` | 结论 |
|---|---|---|---|---|
| 黑屏 | 窗口在树、可见 | Layer 在但无 buffer | focused 正确 | App 没 draw 或 buffer 没提交 |
| 黑屏 | 窗口在树、可见 | 无对应 Layer | focused 正确 | WMS/SF 的 Surface 创建/事务问题 |
| 黑屏 | 窗口不在树 | 无 Layer | focused 为空 | addWindow 失败或 Activity 未启动 |
| 点击无反应 | 窗口可见 | Layer 正常 | focused 指向别的窗口 | 焦点/层级/透明窗口拦截 |
| 键盘不弹 | `mInputMethodWindow` 为空 | IME Layer 不存在 | focused 在输入框 | IME 未 attach 或被策略拒绝 |
| 动画卡顿 | 树在变化 | Layer 在更新 | focused 稳定 | 看 App/SF/HWC 的帧时间 |

**用法**：先在同一时间窗口抓三份输出，再按表格逐行排除；不要把「窗口在」直接等同于「像素在」。

---

## 3. 执行流程（排障决策 Mermaid）

```mermaid
sequenceDiagram
    participant U as 测试/用户
    participant W as dumpsys window
    participant S as dumpsys SurfaceFlinger
    participant I as dumpsys input
    participant L as logcat/trace
    U->>W: 复现后抓窗口树
    W-->>U: 窗口是否存在 层级 焦点 可见性
    U->>S: 抓 Layer 与合成
    S-->>U: Layer 是否存在 是否有 buffer
    U->>I: 抓 focused window 与 channel
    I-->>U: 输入目标是否正确
    U->>L: 对照 add/layout/attach/transaction
    L-->>U: 定位到具体分支
```

**评述**：三份快照要同一时刻抓，否则会得出矛盾结论。

---

## 4. 典型故障 Top 10 与排查答案

### Q1. 应用界面黑屏，但进程还活着，怎么查？
**现象**：Activity 已 resumed，屏幕黑。
**证据**：`dumpsys window` 看窗口树、`dumpsys SurfaceFlinger` 看 Layer、`dumpsys activity` 看 resumed。
**根因**：窗口没加、Surface 没 buffer、SF 没合成、App 没 draw。
**处理**：先确认窗口在不在；在就看 Layer/buffer；不在就回 WMS addWindow。

### Q2. `addWindow` 返回 `BAD_TOKEN` 怎么办？
**现象**：`WindowManager.BadTokenException`。
**证据**：logcat `WindowManager`、`dumpsys window tokens`。
**根因**：Activity 已 destroy、token 传错、在非 UI 线程 addView。
**处理**：确认 token 生命周期与 addView 线程；不要跨 Activity 复用 token。

### Q3. 窗口层级错乱（Dialog 被盖住/浮层在下面）？
**现象**：Z 序不符合预期。
**证据**：`dumpsys window` 的树形顺序、`dumpsys SurfaceFlinger` 的 Layer 顺序。
**根因**：窗口 type/subtype 选错、`setZOrderMediaOverlay`、动画期间临时层级。
**处理**：按 type 分层；需要强制置顶用 `SurfaceControl.setLayer` 并评估风险。

### Q4. 键盘弹不出来/IME 目标错？
**现象**：点击输入框无键盘。
**证据**：`dumpsys input` 的 focused window、`dumpsys window` 的 `mInputMethodWindow`。
**根因**：焦点不在输入框、IME show 被 WMS 拒绝、输入法进程异常。
**处理**：先确认 focused window，再查 IME 窗口与 `showSoftInput` 调用。

### Q5. 点击事件不生效，但触摸有反应？
**现象**：按钮点不动。
**证据**：`dumpsys input` focused window、`dumpsys window` touchableRegion。
**根因**：焦点窗口错、触摸区域被裁、透明窗口拦截、InputChannel 未注册。
**处理**：对齐 WMS 的 touchableRegion 与 InputDispatcher 的 focused window。

### Q6. 多屏/投屏下窗口跑到主屏？
**现象**：副屏应用显示在主屏。
**证据**：`dumpsys display`、`dumpsys window displays`、`ActivityOptions.setLaunchDisplayId`。
**根因**：displayId 传错、DisplayArea 归属错、虚拟屏未 ready。
**处理**：先确认 displayId 与 DisplayArea，再查 Activity 启动参数。

### Q7. 动画卡顿/掉帧？
**现象**：切换动画不流畅。
**证据**：`dumpsys gfxinfo`、`dumpsys SurfaceFlinger --latency`、perfetto。
**根因**：App 主线程卡、WMS 锁竞争、SF 合成重、HWC 能力不足。
**处理**：先分段（App/WMS/SF/HWC），不要直接改动画时长掩盖。

### Q8. 系统窗口不显示/不接收输入？
**现象**：状态栏/导航栏/悬浮窗异常。
**证据**：`dumpsys window` 的 type/owner、`dumpsys input`。
**根因**：权限不足、Insets 被裁、touchableRegion 为空、被策略隐藏。
**处理**：确认 type 与权限，检查 InsetsSource 与可见性策略。

### Q9. system_server 卡在 WMS 锁？
**现象**：Watchdog/ANR，trace 里有 `WindowManagerGlobalLock`。
**证据**：ANR trace、Watchdog dump、`dumpsys window` 是否还能响应。
**根因**：锁内 Binder/IO/同步等待、回调重入、锁序反转。
**处理**：找持锁线程与等待链；把耗时操作移出锁。

### Q10. 怎么证明不是 WMS 的问题？
**现象**：业务方认定 WMS 卡住。
**证据**：`dumpsys window` 响应时间、WMS 线程栈、SF/IMS 快照、trace。
**根因**：可能是 App 没 draw、SF 没合成、IMS 没分发。
**处理**：给出「窗口树状态 + Layer 状态 + 输入目标」三份证据，明确下游。

---

## 5. 新手阅读指引

#### 第 1 步：先看窗口树
- **读什么**：`dumpsys window` 的树形输出，对照 `WindowContainer.java:134/148/175`。
- **为什么读**：层级错乱/窗口不存在，一眼就能看出来。
- **答案要点**：`mParent`/`mChildren`、DisplayContent、WindowToken。
- **自测问题**：窗口不在树里，应该先查哪条路径？

#### 第 2 步：读 addWindow 与 attach
- **读什么**：`WindowManagerService.java:1480`、`WindowState.java:1297`。
- **为什么读**：窗口加不上/黑屏的第一现场。
- **答案要点**：token/type/权限校验，SurfaceControl 创建。
- **自测问题**：`BAD_TOKEN` 和 `PERMISSION_DENIED` 分别怎么排？

#### 第 3 步：读布局与事务
- **读什么**：`RootWindowContainer.java:785/796/1002`、`WindowSurfacePlacer.java:36/57/97`。
- **为什么读**：层级/frame/可见性最终在这里生效。
- **答案要点**：performSurfacePlacement → applySurfaceChangesTransaction。
- **自测问题**：为什么动画结束后窗口才「真的」到位？

#### 第 4 步：读焦点与输入
- **读什么**：`DisplayContent.java:3865`、`InputDispatcher.cpp:1915/6267`、`InputManagerService.java:152`。
- **为什么读**：点击/键盘问题都在这条链。
- **答案要点**：focused window、IME 目标、InputChannel。
- **自测问题**：键盘不弹，先看 WMS 还是 IMS？

#### 动手验证
```bash
adb shell dumpsys window
adb shell dumpsys window displays
adb shell dumpsys window tokens
adb shell dumpsys SurfaceFlinger
adb shell dumpsys input
adb shell dumpsys display
adb logcat -b system -s WindowManager ActivityTaskManager InputDispatcher
```

---

## 6. 边界说明

**深入分析**：窗口增删、层级树、布局事务、Surface 生命周期、焦点/IME、多屏、全局锁。

**简要说明**：SF 的合成策略与 HWC 能力只在「界面不出/卡顿」的交叉场景点到；App 的绘制问题只讲如何区分，不展开 Skia/RenderThread。

**明确不做**：不把厂商动画/多屏定制当 AOSP 事实；不声称所有 `dumpsys` 字段跨基线一致。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["WMS 故障树"]
    SELF --> ATMS["ATMS Activity 与任务栈"]
    SELF --> SF["SurfaceFlinger 合成"]
    SELF --> HWC["HWC 硬件合成"]
    SELF --> IMS["IMS 输入"]
    SELF --> DMS["DisplayManager 显示"]
    SELF --> APP["App ViewRootImpl"]
    SELF --> POLICY["PhoneWindowManager 策略"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| ATMS | Activity 与任务栈 | `ActivityTaskManagerService`、`ActivityStarter` | 启动/切换 |
| SF | Layer 与合成 | `SurfaceFlinger`、`BufferQueue` | 像素上屏 |
| HWC | 硬件合成 | `HWComposer`、`ComposerHal` | 合成决策 |
| IMS | 焦点与输入 | `InputDispatcher.cpp:1915/6267` | 事件分发 |
| DMS | 显示设备 | `DisplayManagerService` | 多屏/虚拟屏 |
| App | ViewRootImpl | `ViewRootImpl`、`SurfaceControl` | 绘制与窗口操作 |
| Policy | 系统窗口策略 | `PhoneWindowManager` | 状态栏/导航栏/键位 |

---

## 8. 教学专家补充

### 8.1 易错点

1. **把「黑屏」都归给 WMS**：窗口在、Layer 在，可能只是 App 没 draw 或 SF 没合成。
2. **只看 `dumpsys window`**：没有 SF 的 Layer 状态，无法判断「窗口在但没像素」。
3. **忽略动画期间的临时层级**：动画未结束时的 Z 序不代表稳定态。
4. **在 WMS 锁内做耗时操作**：厂商定制加回调最容易踩，轻则卡顿重则 Watchdog。
5. **多屏只看主屏**：每块 DisplayContent 的焦点/IME/输入都要单独看。

### 8.2 调试入口

```bash
adb shell dumpsys window
adb shell dumpsys window displays
adb shell dumpsys window tokens
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --latency
adb shell dumpsys input
adb shell dumpsys display
adb shell dumpsys activity activities
adb logcat -b system -s WindowManager ActivityTaskManager InputDispatcher
```

### 8.3 版本差异

- Android 13 的窗口层级在 `WindowContainer`/`DisplayArea` 体系下，旧版 `WindowList` 已重构。
- `mGlobalLock` 与 ATMS 共享（`WindowManagerGlobalLock.java:8`），锁分析要跨 AMS/WMS。
- `SurfaceControl.Transaction` 是 Android 10+ 的统一事务模型；旧版直接调 SF。
- 多屏/虚拟屏的 DisplayAreaPolicy 在 Android 11+ 变化较大。

### 8.4 面试陷阱

- **陷阱**：「窗口不可见就是 WMS 没加窗」——也可能是 App 没 draw/SF 没合成。
- **陷阱**：「Z 序由 type 决定」——还受 subtype、`setLayer`、动画、DisplayArea 影响。
- **高分思路**：给「窗口树 + Layer + 输入」三份证据，再落到 add/layout/attach/transaction 的具体分支。

### 8.5 与其他专题的衔接

- 窗口添加/层级见 `wms/02_window_add`、`wms/03_window_hierarchy`。
- Surface 生命周期见 `wms/07_surface_lifecycle`。
- 焦点/输入见 `wms/06_input_focus`、`ims/04_input_dispatcher`。
- 多屏/投屏见 `wms/10_multiuser_display`、`wms/12_casting_security`。
- SF/HWC 合成见 `sf/05_composition`、`hwc/04_validate_present`。


### 8.6 一页检查清单

1. 窗口在不在树？看 `dumpsys window` 的树形输出。
2. 有没有 Surface？看 `mHasSurface` 与 SF Layer。
3. 有没有 buffer？看 `dumpsys SurfaceFlinger` 的 Layer 状态。
4. 焦点对不对？看 `mCurrentFocus` / `dumpsys input`。
5. 输入区域对不对？看 `mTouchableRegion` 与 Insets。
6. 多屏 displayId 对不对？看 `dumpsys display` / `dumpsys window displays`。
7. 动画是否结束？看 `AppTransition` 是否 ready。
8. system_server 是否卡在 `mGlobalLock`？看 ANR/Watchdog trace。
9. 三份快照是否同一时刻？不是就重抓。
10. 修复后是否验证了正常路径与回退路径？

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
