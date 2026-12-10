# WMS 调试手册（功能 16）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测。
> 核心文件：`WindowManagerService.java`、`WindowManagerShellCommand.java`、`WindowTracing.java`、`WindowState.java`、`WindowContainer.java`、`ProtoLogImpl.java`、`BaseProtoLogImpl.java`。
> 一句话摘要：WMS 调试不是「看一眼 dumpsys」，而是**同时取窗口树、SurfaceFlinger Layer、输入焦点三份快照，再用一条时间线把它们对齐**；`wm tracing`/`wm logging` 是拿到时间线的两个开关。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

WMS 的调试对象是「窗口」：谁在显示、在哪一层、有没有 Surface、焦点是谁、输入给谁。问题通常表现为黑屏、白屏、层级错乱、点击不生效、IME 不弹、动画卡顿。它们可能分别落在 WMS、SurfaceFlinger、Input、App 四处，所以需要一套跨模块取证方法。

### 1.2 为什么需要三份快照

| 快照 | 回答的问题 | 命令 |
|---|---|---|
| 窗口树 | WMS 认为哪些窗口存在、可见、有焦点 | `dumpsys window windows`、`dumpsys window tokens` |
| Layer 树 | SurfaceFlinger 实际合成哪些层、尺寸/层级/可见性 | `dumpsys SurfaceFlinger`、`--latency` |
| 输入焦点 | InputDispatcher 把事件发给谁 | `dumpsys input` |

三份快照不一致，就是问题所在：WMS 说有窗口但 SF 没有 Layer → Surface 没建/被移除；SF 有 Layer 但 WMS 不可见 → 可见性/alpha 问题；WMS 焦点是 A 但 Input 焦点是 B → 焦点同步问题。

### 1.3 调试入口地图

```mermaid
graph TD
    SYM["现象: 黑屏/层级/焦点/点击"]
    W["dumpsys window"]
    S["dumpsys SurfaceFlinger"]
    I["dumpsys input"]
    T["wm tracing / wm logging"]
    TR["Perfetto / Systrace"]
    SYM --> W
    SYM --> S
    SYM --> I
    W --> T
    S --> TR
    I --> T
```

**评述**：静态快照回答「现在是什么样」，`wm tracing`/Perfetto 回答「怎么变成这样」。两者缺一不可。

---

## 2. 核心代码剖析

### 2.1 知识点一：`dumpsys window` 的入口与参数

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 6926-6941 实测
@Override
public void dump(FileDescriptor fd, PrintWriter pw, String[] args) {   // 行 6926
    PriorityDump.dump(mPriorityDumper, fd, pw, args);
}

private void doDump(FileDescriptor fd, PrintWriter pw, String[] args, boolean useProto) { // 行 6941
    // ... 解析 -a / windows / tokens / displays / policy / containers 等参数
}
```

**常用子命令**：

| 命令 | 用途 |
|---|---|
| `dumpsys window` | 默认摘要：焦点、显示、策略 |
| `dumpsys window windows` | 每个窗口的详细状态（最常用） |
| `dumpsys window tokens` | WindowToken/AppWindowToken 层级 |
| `dumpsys window displays` | DisplayContent、DisplayArea、屏幕参数 |
| `dumpsys window policy` | PhoneWindowManager 状态、keyguard、rotation |
| `dumpsys window containers` | WindowContainer 树 |
| `dumpsys window -a` | 全量（很长，先重定向到文件） |
| `dumpsys window dump-visible-window-views` | 可见窗口的 View 层级（debug 包） |

### 2.2 知识点二：窗口 dump 的关键字段

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 4395 实测
void dump(PrintWriter pw, String prefix, boolean dumpAll) {
    // 输出 mAttrs、mFrame、mHasSurface、isVisible、mViewVisibility、mSurfaceControl 等
}
```

`dumpsys window windows` 里最该看的字段：

| 字段 | 含义 | 异常判断 |
|---|---|---|
| `Window #N Window{hash u0 package/Activity}` | 窗口标识 | 目标窗口不在列表 → 没 add 成功 |
| `mHasSurface=true/false` | WMS 是否持有 Surface | false → 黑屏高概率 |
| `isVisible=true/false` | 是否可见 | false → 被隐藏/透明/层级遮挡 |
| `mViewVisibility=0x0/0x8` | App 侧 View 可见性 | 0x8=GONE |
| `mFrame=[l,t,r,b]` | 窗口位置尺寸 | 全 0/负值 → 布局未完成 |
| `mAttrs` | type/format/flags/gravity | 类型/标志决定层级与输入 |
| `mSurfaceControl` | SurfaceControl 句柄 | 为空 → Surface 未创建 |
| `mToken` | WindowToken | 与 App token 不匹配 → addWindow BAD_TOKEN |
| `mBaseLayer` / `mSubLayer` | 层级 | 与预期不符 → 层级错乱 |
| `mCurrentFocus` / `mFocusedApp` | 全局焦点 | 与 input 不一致 → 焦点同步问题 |

### 2.3 知识点三：`wm tracing` 抓窗口时间线

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerShellCommand.java 行 85-89 实测
case "tracing":
    return mInternal.mWindowTracing.onShellCommand(this);
```

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowTracing.java 行 57-58 / 99-117 实测
static final String WINSCOPE_EXT = ".winscope";                       // 行 57
private static final String TRACE_FILENAME = "/data/misc/wmtrace/wm_trace" + WINSCOPE_EXT; // 行 58
void startTrace(@Nullable PrintWriter pw) { ... }                     // 行 99
void stopTrace(@Nullable PrintWriter pw) { ... }                      // 行 117
```

**命令**：

```bash
adb shell wm tracing start
# 复现问题
adb shell wm tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope
```

抓到的 `.winscope` 用 WinScope 打开（见 `perf_debug/02_tools`），可以按时间轴看 `WindowContainer` 的 add/remove/relayout/visibility/transition。

### 2.4 知识点四：`wm logging` 打开 ProtoLog

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerShellCommand.java 行 90-105 实测
case "logging":
    String[] args = peekRemainingArgs();
    int result = ProtoLogImpl.getSingleInstance().onShellCommand(this); // 行 92
    ...
```

```java
// frameworks/base/core/java/com/android/internal/protolog/BaseProtoLogImpl.java 行 295-341 实测
pw.println("  enable-text [group...]: Enable logcat logging for given groups"); // 行 301
case "enable-text":                                                             // 行 333
    enableText(pw);
    return setLogging(true, true, pw, groups);
```

**命令**：

```bash
adb shell wm logging start
adb shell wm logging enable-text WM_DEBUG_STARTING_WINDOW
adb shell wm logging enable-text WM_DEBUG_FOCUS WM_DEBUG_APP_TRANSITIONS
adb shell wm logging status
# 复现后
adb shell wm logging stop
adb pull /data/misc/wmtrace/wm_log.winscope
```

**常用组**（`ProtoLogGroup.java`）：

| 组 | 用途 |
|---|---|
| `WM_DEBUG_STARTING_WINDOW` | 启动窗口/闪屏 |
| `WM_DEBUG_FOCUS` | 焦点变化 |
| `WM_DEBUG_APP_TRANSITIONS` | 应用转场/动画 |
| `WM_DEBUG_WINDOW_MOVEMENT` | 窗口移动/布局 |
| `WM_ERROR` | 错误路径 |

**注意**：`enable-text` 后日志进 logcat，可直接 `logcat -s WindowManager`；`start/stop` 写的是 `.winscope` ProtoLog 文件，用 WinScope 的 ProtoLog 视图看。

### 2.5 知识点五：`dumpsys SurfaceFlinger` 交叉验证 Layer

WMS 有窗口不代表有 Layer。用：

```bash
adb shell dumpsys SurfaceFlinger | grep -A20 "Layer"
adb shell dumpsys SurfaceFlinger --list
adb shell dumpsys SurfaceFlinger --latency <Layer名>
```

看三件事：

1. 目标 Layer 是否存在、`isVisible`、`alpha`、`z`；
2. `BufferQueue` 是否有 buffer（`queued-frames`）；
3. `Composition type` 是 `DEVICE`/`CLIENT`/`SOLID_COLOR` 还是被跳过。

### 2.6 知识点六：`dumpsys input` 交叉验证焦点

```bash
adb shell dumpsys input | grep -A30 "FocusedApplications\|FocusedWindows"
```

`dumpsys input` 的 `FocusedWindow` 必须与 `dumpsys window` 的 `mCurrentFocus` 一致；不一致时看：

- `InputDispatcher` 的 `FocusedWindowHandle` 是否更新；
- `InputMonitor` 是否把焦点写进 SurfaceControl 事务；
- 是否有 `InputChannel` broken / `Input target` 缺失。

---

## 3. 调试流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant U as 复现问题
    participant W as dumpsys window
    participant S as dumpsys SurfaceFlinger
    participant I as dumpsys input
    participant T as wm tracing
    U->>W: 窗口是否存在 可见 有 Surface
    U->>S: Layer 是否存在 有 buffer
    U->>I: 焦点窗口是否一致
    U->>T: 时间线 何时 add relayout remove
    W-->>U: 窗口树快照
    S-->>U: Layer 快照
    I-->>U: 输入快照
    T-->>U: winscope 时间线
```

**读法**：先对齐三份快照的「同一时刻」，再看 tracing 里「谁先变、谁后变」。不要用不同时刻的快照硬拼因果。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. `dumpsys window` 和 `dumpsys SurfaceFlinger` 各自能回答什么？
**常考厂商**：小米 / OPPO / 比亚迪
**考点**：WMS/SF 职责边界
**答案**：
- `dumpsys window` 回答 WMS 视角：窗口是否存在、`mHasSurface`、`isVisible`、`mFrame`、`mCurrentFocus`、`mBaseLayer`。
- `dumpsys SurfaceFlinger` 回答合成视角：Layer 是否存在、buffer 数、z、alpha、composition type。
- 两者不一致就是问题：WMS 有窗口但 SF 无 Layer → Surface 没建/被移除；SF 有 Layer 但 WMS 不可见 → 可见性/alpha。
- **加分项**：再补 `dumpsys input` 的 `FocusedWindow`，三份快照交叉验证。

### Q2. `wm tracing` 抓到的 `.winscope` 里应该看什么？
**常考厂商**：Google / 字节
**考点**：WinScope 时间线
**答案**：
- 看 `WindowContainer` 的 add/remove/relayout/visibility/alpha/transition 事件。
- 看 `Transition` 的 collect/start/finish/abort，判断动画是否被新 transition 打断。
- 看 `SurfaceControl` 事务与 Layer 创建/销毁。
- **加分项**：把 `.winscope` 与 `dumpsys window` 的静态快照对齐到同一时间点。

### Q3. `wm logging` 与普通 logcat 有什么区别？
**常考厂商**：OPPO / vivo
**考点**：ProtoLog
**答案**：
- `wm logging` 是 ProtoLog 的开关：`enable-text` 把指定组输出到 logcat；`start/stop` 把 ProtoLog 写进 `/data/misc/wmtrace/wm_log.winscope`。
- 组粒度控制（`WM_DEBUG_FOCUS` 等），避免全量日志刷屏。
- `status` 可看当前启用的组。
- **加分项**：`WM_ERROR` 与 `WM_DEBUG_*` 要分开看，错误组优先级更高。

### Q4. 黑屏但进程活着，怎么三步定位？
**常考厂商**：华为 / 车厂
**考点**：黑屏归因
**答案**：
1. `dumpsys window windows` 看目标窗口 `mHasSurface`/`isVisible`/`mFrame`；
2. `dumpsys SurfaceFlinger` 看 Layer 是否有 buffer、是否 visible、composition type；
3. `dumpsys input` 看焦点是否在目标窗口。
- 若 WMS 有窗口无 Surface → 查 `relayout`/`createSurfaceControl`；若 SF 有 Layer 无 buffer → 查 App 绘制/BufferQueue；若焦点错 → 查 InputMonitor。
- **加分项**：`wm tracing` 看 `relayout` 与 `surface` 事件的时间顺序。

### Q5. 窗口层级错乱，看哪些字段？
**常考厂商**：小米 / 荣耀
**考点**：Z-order
**答案**：
- `dumpsys window windows` 的 `mBaseLayer`、`mSubLayer`、`mAttrs.type`、`mAttrs.flags`。
- `dumpsys SurfaceFlinger` 的 Layer `z` 与 `parent`。
- 系统窗口类型（`TYPE_STATUS_BAR`、`TYPE_APPLICATION_OVERLAY`）决定基础层级；`FLAG_LAYOUT_IN_SCREEN` 等影响布局。
- **加分项**：Dialog 被盖住先看是否用了 `TYPE_APPLICATION_OVERLAY` 或子窗口 token 不对。

### Q6. 点击不生效但触摸有反应，怎么查？
**常考厂商**：vivo / 车厂
**考点**：输入目标
**答案**：
- `dumpsys input` 的 `FocusedWindow`/`TouchStates` 是否指向预期窗口。
- `dumpsys window` 的 `mCurrentFocus` 是否一致。
- 查目标窗口 `mAttrs.flags` 是否 `FLAG_NOT_TOUCHABLE`，`touchableRegion` 是否为空。
- **加分项**：`getevent -lt` 确认事件到达 InputReader；`dumpsys input` 确认 Dispatcher 找到目标。

### Q7. IME 不弹/弹错窗口，怎么定位？
**常考厂商**：OPPO / 传音
**考点**：焦点与 IME
**答案**：
- `dumpsys window` 看 `mCurrentFocus`、`mFocusedApp`、`mInputMethodTarget`。
- `dumpsys input` 看 `FocusedWindow` 是否 IME 目标。
- 查 `InputMethodManagerService` 日志与 `showSoftInput` 调用方。
- **加分项**：`wm tracing` 看 IME 窗口 add/relayout 是否发生。

### Q8. `addWindow` 返回 `BAD_TOKEN` 怎么查？
**常考厂商**：字节 / 美团
**考点**：WindowToken
**答案**：
- `dumpsys window tokens` 看目标 token 是否存在、类型是否匹配。
- 检查 `WindowManager.LayoutParams.token` 是否来自正确的 `ViewRootImpl`/Activity。
- 系统窗口需要对应权限与 token（如 `TYPE_APPLICATION_OVERLAY` 需要 `SYSTEM_ALERT_WINDOW`）。
- **加分项**：`wm logging enable-text WM_ERROR` 看 `addWindow` 失败原因。

### Q9. 动画卡顿/掉帧，WMS 侧看什么？
**常考厂商**：Google / 快手
**考点**：转场与 VSync
**答案**：
- `wm tracing` 看 `Transition` 的 collect/start/finish 与 `SurfaceControl` 事务。
- Perfetto 看 `wm`/`gfx`/`view` 标签与 `FrameTimeline`。
- `dumpsys SurfaceFlinger --latency` 看目标 Layer 的 present 间隔。
- **加分项**：区分「WMS 没发事务」与「SF 合成慢」。

### Q10. 调试 WMS 时哪些操作有风险？
**常考厂商**：车厂 / Tier1
**考点**：防误操作
**答案**：
- `wm size`/`wm density`/`wm overscan` 会改变全局显示，量产设备慎用；用完 `wm size reset`/`wm density reset`。
- `wm tracing`/`wm logging` 有开销，问题复现后立即 stop。
- `dumpsys window -a` 输出很大，先重定向文件，避免阻塞。
- **加分项**：所有属性/命令改动记录回退方式。

---

## 5. 新手阅读指引

#### 第 1 步：先看窗口树
- **读什么**：`dumpsys window windows` 的 `Window #`、`mHasSurface`、`isVisible`、`mFrame`、`mCurrentFocus`。
- **为什么读**：先确认 WMS 认为窗口在不在。
- **答案要点**：窗口存在 ≠ 有 Surface ≠ 可见 ≠ 有焦点。
- **自测问题**：`mHasSurface=false` 时，下一步该看 SF 还是 App？

#### 第 2 步：再看 Layer
- **读什么**：`dumpsys SurfaceFlinger` 的 Layer 列表、buffer 数、composition type。
- **为什么读**：确认 SF 是否真的在合成。
- **答案要点**：Layer 有 buffer 才可能上屏；`SOLID_COLOR`/skip 要单独看。
- **自测问题**：Layer 存在但 `queued-frames=0` 说明什么？

#### 第 3 步：最后看输入
- **读什么**：`dumpsys input` 的 `FocusedApplications`/`FocusedWindows`/`TouchStates`。
- **为什么读**：点击问题不一定在 WMS。
- **答案要点**：Input 焦点与 WMS 焦点必须一致。
- **自测问题**：WMS 焦点是 A、Input 焦点是 B，先查哪条链？

#### 第 4 步：抓时间线
- **读什么**：`wm tracing` 的 `.winscope`、`wm logging` 的 ProtoLog、Perfetto。
- **为什么读**：静态快照无法回答「谁先变」。
- **答案要点**：按时间轴对齐 add/relayout/visibility/transition。
- **自测问题**：Transition 被 abort 时，前一个动画的事务去哪了？

#### 动手验证
```bash
adb shell dumpsys window windows > /data/local/tmp/w.txt
adb shell dumpsys SurfaceFlinger > /data/local/tmp/sf.txt
adb shell dumpsys input > /data/local/tmp/in.txt
adb pull /data/local/tmp/w.txt
```

---

## 6. 边界说明

**深入分析**：
- `dumpsys window` 字段、`wm tracing`/`wm logging`、WindowContainer/WindowState dump、Surface/Input 交叉验证。

**简要说明**：
- 厂商私有窗口类型/层级策略只给排查入口，不展开实现。
- WinScope/Perfetto 的详细用法见 `perf_debug/` 专题。
- 新版 WMS 差异见 `wms/15_version_diff`。

**明确不做**：
- 不建议在量产机长期开 `wm tracing`/`wm logging`。
- 不把 `dumpsys window -a` 全量贴进问题单，先提取关键段。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["WMS 调试"]
    SELF --> SF["SurfaceFlinger Layer 与合成"]
    SELF --> IN["InputDispatcher 焦点与事件"]
    SELF --> APP["App ViewRootImpl 与 Surface"]
    SELF --> TR["WinScope 与 Perfetto"]
    SELF --> AMS["AMS Activity 生命周期"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理业务 |
|---|---|---|---|
| SurfaceFlinger | Layer 创建/合成 | `SurfaceFlinger.cpp`、`BufferLayer` | 实际显示 |
| Input | 焦点/触摸目标 | `InputDispatcher.cpp`、`InputMonitor.java` | 事件派发 |
| App | `ViewRootImpl`/`Surface` | `ViewRootImpl.java`、`SurfaceControl.java` | 绘制与 relayout |
| AMS | Activity 生命周期 | `ActivityRecord`、`Task` | 窗口归属 |
| 工具 | WinScope/Perfetto | `development/tools/winscope/` | 时间线分析 |

---

## 8. 教学专家补充

### 8.1 案例一：应用黑屏，进程与音频正常

**现象**：Activity 在前台，音频正常，屏幕黑。

**取证**：
```bash
adb shell dumpsys window windows | grep -A30 "Window{.*MainActivity"
adb shell dumpsys SurfaceFlinger | grep -A15 "MainActivity"
adb shell dumpsys input | grep -A10 "FocusedWindow"
```

**判断**：
- `mHasSurface=false` → WMS 没有 Surface，查 `relayout`/`createSurfaceControl`。
- `mHasSurface=true` 但 SF 无 Layer → Surface 创建后未 reparent/被移除。
- SF 有 Layer 但 `queued-frames=0` → App 没 draw，查主线程/Choreographer。
- 三者都有但 `isVisible=false` → 可见性/alpha/被遮挡。

**处理**：按层修复；`wm tracing` 确认 relayout 与 surface 事件顺序。

### 8.2 案例二：Dialog 被应用窗口盖住

**现象**：Dialog 显示在 Activity 下面。

**取证**：
```bash
adb shell dumpsys window windows | grep -E "Window #|mBaseLayer|mAttrs"
adb shell dumpsys SurfaceFlinger | grep -E "Layer|z="
```

**判断**：Dialog 的 `mBaseLayer` 小于 Activity，或 Dialog 使用了错误的 token/type；`mAttrs.flags` 缺少 `FLAG_LAYOUT_IN_SCREEN` 不一定是根因。

**处理**：确认 Dialog 的 Window type 与 token；必要时调整层级/改用子窗口。不要盲目 `setLayer` 提层。

### 8.3 案例三：点击无反应，但触摸坐标正确

**现象**：按钮点不动，`getevent` 有事件。

**取证**：
```bash
adb shell getevent -lt
adb shell dumpsys input | grep -A40 "FocusedApplications\|TouchStates"
adb shell dumpsys window | grep -E "mCurrentFocus|mFocusedApp"
```

**判断**：Input 焦点窗口与 WMS 焦点不一致；或目标窗口 `FLAG_NOT_TOUCHABLE`/touchableRegion 为空；或 InputChannel broken。

**处理**：修复焦点同步/窗口 flags；`dumpsys input` 确认 `FocusedWindow` 更新。

### 8.4 命令速查表

| 目的 | 命令 |
|---|---|
| 窗口摘要 | `dumpsys window` |
| 窗口详情 | `dumpsys window windows` |
| token | `dumpsys window tokens` |
| 显示 | `dumpsys window displays` |
| 策略 | `dumpsys window policy` |
| 窗口 trace | `wm tracing start/stop` |
| ProtoLog | `wm logging start/stop/status/enable-text` |
| Layer | `dumpsys SurfaceFlinger` |
| 帧延迟 | `dumpsys SurfaceFlinger --latency <layer>` |
| 输入 | `dumpsys input` |
| 事件 | `getevent -lt` |

### 8.5 易错点

1. **只看 WMS 不看 SF**：窗口存在不等于 Layer 存在。
2. **只看静态快照**：无法判断先后因果。
3. **把 `mViewVisibility` 当 `isVisible`**：前者是 App View，后者是 WMS 计算后的可见性。
4. **长期开 tracing**：有性能开销，复现后立即 stop。
5. **`dumpsys -a` 贴全文**：先提取关键段，避免淹没证据。

### 8.6 与其他专题的衔接

- 窗口机制：`wms/02`、`wms/03`、`wms/07`。
- 故障树：`wms/14_troubleshooting`。
- 工具：`perf_debug/02_tools`、`perf_debug/03_jank_cases`。
- 新版差异：`wms/15_version_diff`。
