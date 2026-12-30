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

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把调试命令再列一遍，而是把「会敲」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 会用 adb 执行 `dumpsys`、`logcat`、`getevent`；知道窗口问题可能出在 WMS/SF/Input/App | 不看本文能说出「静态快照回答现在，时间线回答怎么变成这样」 | 答不出先补 `wms/14_troubleshooting` 的故障树与三快照 |
| 最近发展区（借力可学会） | `dumpsys window` 子命令与关键字段、`wm tracing` 与 `.winscope`、`wm logging` 与 ProtoLog 分组、`dumpsys SurfaceFlinger`/`dumpsys input` 交叉验证、三份快照对齐时间线 | 借助 2.1-2.6 与 8.1-8.3 案例，能对黑屏/Dialog 被盖/点击无反应给出取证命令与判断路径 | 先看 2.1/2.2 → 用 8.1-8.3 案例照做 → 只卡壳处回看对应命令段 |
| 超出当前区（暂不要求） | WinScope/Perfetto 内部实现、厂商私有窗口类型/层级策略、`WindowTracing` 文件格式细节 | 知道它们属工具/厂商/文件格式边界即可，不要求能改 | 读第 6 章边界说明；后续看 `perf_debug/02_tools`、`perf_debug/03_jank_cases` |

**先行组织者（读前 30 秒）**：把 WMS 调试想成「破案要三张同刻照片 + 一段监控」：窗口树照片（WMS 认为谁在、谁有 Surface、谁有焦点）、Layer 照片（SF 实际合成谁、有没有内容）、输入照片（事件最后给了谁），再加 `.winscope`/ProtoLog 这段「监控」回答谁先变、谁后变。

**本专题 3 个命令/代码锚点（记住这 3 处，取证主链就散不了）**：
1. `WindowManagerService.java` 行 6926 `dump` → 行 6941 `doDump`，配合 `WindowState.java` 行 4395 的窗口字段输出。
2. `WindowTracing.java` 行 57/58 的 `WINSCOPE_EXT` 与 `TRACE_FILENAME`（`/data/misc/wmtrace/wm_trace.winscope`），行 99 `startTrace`/行 117 `stopTrace`。
3. `BaseProtoLogImpl.java` 行 295-341 的 `enable-text`（行 301/333）+ 组表 `WM_DEBUG_FOCUS`、`WM_DEBUG_APP_TRANSITIONS`、`WM_DEBUG_WINDOW_MOVEMENT`、`WM_ERROR`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `WindowContainer`、`InputWindowHandle`、ProtoLog 这些词，把「系统界面出问题怎么取到能定案的证据」讲明白。

**我的 30 秒人话版**：
> 界面不对时，先别猜。同时抓三份记录：系统认为哪些窗口存在、哪些有画面、谁有焦点；画图的模块实际合成出了哪些层、层里有没有内容；最后触摸事件发给了谁。三份记录对不上，差的那一环就是问题。静态记录只能告诉你「现在这样」，还要开一个时间记录开关重现一次，看是「先没登记、后有画布」还是「先有画布、后没内容」。注意这些开关有开销，抓到就关，全量输出很大要存文件再挑关键段。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「系统认为哪些窗口存在」看哪条命令 | `dumpsys window` 子命令表：`windows`、`tokens`、`displays`、`policy`、`containers`、`-a`；字段表：`Window #N Window{hash u0 package/Activity}`、`mHasSurface`、`isVisible`、`mViewVisibility`、`mFrame`、`mAttrs`、`mSurfaceControl`、`mToken`、`mBaseLayer`/`mSubLayer`、`mCurrentFocus`/`mFocusedApp`（2.1/2.2 节） | 字段来自 `WindowState.java` 行 4395 的 `dump`；`mViewVisibility=0x8` 是 GONE，不等于 `isVisible=false` |
| 「时间记录开关」怎么开 | `wm tracing start` → 复现 → `wm tracing stop` → `adb pull /data/misc/wmtrace/wm_trace.winscope`；入口在 `WindowManagerShellCommand.java` 行 85-89，文件常量在 `WindowTracing.java` 行 57/58 | `.winscope` 用 WinScope 按时间轴看 add/remove/relayout/visibility/transition |
| 「细粒度日志」怎么开 | `wm logging enable-text WM_DEBUG_FOCUS`（`BaseProtoLogImpl.java` 行 301/333）；`WindowManagerShellCommand.java` 行 90-105 转 `ProtoLogImpl`；`start/stop` 写 `/data/misc/wmtrace/wm_log.winscope` | `enable-text` 进 logcat，`start/stop` 写 winscope 文件，`status` 看当前组 |
| 「画面有没有真的合成」看什么 | `dumpsys SurfaceFlinger` 看 Layer 是否存在、`isVisible`/`alpha`/`z`、`queued-frames`、`Composition type`（2.5 节）；`--list`、`--latency <Layer名>` | WMS 有窗口不代表 SF 有 Layer，SF 有 Layer 不代表有 buffer |
| 「事件到底给谁」看什么 | `dumpsys input` 的 `FocusedApplications`/`FocusedWindows` 段，与 `dumpsys window` 的 `mCurrentFocus` 必须一致（2.6 节） | 不一致时看 `InputMonitor` 是否把焦点写进 SurfaceControl 事务、是否有 `InputChannel` broken |

**本轮过关标准**：合上文档，能对一个黑屏现象写出三份快照命令（2.1/2.5/2.6）、开一次 `wm tracing`（`WindowTracing.java` 行 57/58/99/117）、并按 8.1 案例的四层判断给出下一步。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`wm tracing` 和 `wm logging` 有什么区别？各自抓什么？
   - **答**：`tracing` 抓 `WindowContainer` 时间线（add/remove/relayout/visibility/alpha/transition）到 `wm_trace.winscope`（`WindowTracing.java` 行 58）；`logging` 是 ProtoLog 开关，`enable-text` 输出指定组到 logcat，`start/stop` 写 `wm_log.winscope`（2.3/2.4 节、Q3）。
   - **源码证据**：`WindowManagerShellCommand.java` 行 85-89/90-105；`WindowTracing.java` 行 57-58/99/117；`BaseProtoLogImpl.java` 行 295-341。
2. **追问**：`mHasSurface=false` 时下一步该看 SF 还是 App？`mHasSurface=true` 但 SF 无 Layer 说明什么？
   - **答**：`mHasSurface=false` 说明 WMS 没 Surface，查 `relayout`/`createSurfaceControl`；`mHasSurface=true` 但 SF 无 Layer 说明 Surface 创建后未 reparent/被移除（8.1 案例一）。
   - **源码证据**：2.2 字段表；8.1 判断清单。
3. **追问**：为什么不能只看静态快照？Transition 被 abort 时前一个动画的事务去哪了？
   - **答**：静态快照无法回答「谁先变」；要按时间轴对齐 add/relayout/visibility/transition（2.3、Q2、5 第 4 步），看 `Transition` 的 collect/start/finish/abort 判断是否被新 transition 打断（Q2）。
   - **源码证据**：2.3 节 WinScope 时间线；Q2；第 3 章读法。
4. **追问**：`wm logging enable-text WM_ERROR` 和 `WM_DEBUG_FOCUS` 为什么要分开看？
   - **答**：`WM_ERROR` 是错误路径组，优先级更高；`WM_DEBUG_*` 组按需开避免全量刷屏，Q3 建议错误组与调试组分开看。
   - **源码证据**：ProtoLog 组表（`ProtoLogGroup.java`：`WM_DEBUG_STARTING_WINDOW`、`WM_DEBUG_FOCUS`、`WM_DEBUG_APP_TRANSITIONS`、`WM_DEBUG_WINDOW_MOVEMENT`、`WM_ERROR`）；Q3、Q8。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「只看 WMS 不看 SF」→ 错，窗口存在不等于 Layer 存在（8.5 第 1 条）。
- **反例 2**：「把 `mViewVisibility` 当 `isVisible`」→ 错，前者是 App View 可见性，后者是 WMS 计算后的可见性（8.5 第 3 条）。
- **反例 3**：「`dumpsys window` 和 SF/Input 分别抓能拼在一起」→ 错，三份快照必须同一时刻，否则会得出矛盾结论（第 3 章读法）。
- **反例 4**：「量产机长期开着 tracing/logging 没关系」→ 错，有性能开销，复现后立即 stop（Q10、第 6 章）。
- **反例 5**：「`dumpsys window -a` 全文贴进问题单」→ 错，输出很大先重定向文件再提取关键段（Q10、8.5 第 5 条）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出三份快照命令或只会其中一份 → 回看 1.2、2.1、2.5、2.6。
2. 分不清 `wm tracing`（行 57/58/99/117）与 `wm logging`（行 90-105、`BaseProtoLogImpl` 行 301/333）的产物 → 回看 2.3、2.4、Q3。
3. 判断现场时把 `mHasSurface`、`isVisible`、`queued-frames`、`FocusedWindow` 混在一起说 → 回看 2.2、2.5、2.6、8.1。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一套取证方法迁移到新问题。

**三句话压缩版**：
1. **是什么**：WMS 调试 = 同时取窗口树、SurfaceFlinger Layer、输入焦点三份快照，再用 `wm tracing`/`wm logging`/Perfetto 时间线把它们对齐。
2. **怎么走**：`dumpsys window windows` 看 `mHasSurface`/`isVisible`/`mFrame`/`mCurrentFocus` → `dumpsys SurfaceFlinger` 看 Layer/buffer/composition → `dumpsys input` 看 `FocusedWindow` → `wm tracing start` 复现 `stop` 拉 `wm_trace.winscope`（`WindowTracing.java` 行 57/58）→ 必要时 `wm logging enable-text` 指定组。
3. **为什么/边界**：静态快照与时间线缺一不可；`dumpsys -a`/长期 tracing 有风险；WinScope/Perfetto 细节与厂商私有窗口策略属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部画症状框，向下分三列：左列 `dumpsys window windows`（标 `mHasSurface`、`isVisible`、`mViewVisibility`、`mFrame`、`mAttrs`、`mCurrentFocus`、`mBaseLayer`）；中列 `dumpsys SurfaceFlinger`（标 `Layer`、`queued-frames`、`Composition type`、`--latency`）；右列 `dumpsys input`（标 `FocusedWindow`、`TouchStates`）。
- 三列下方画一条时间轴：`wm tracing start → 复现 → stop → adb pull /data/misc/wmtrace/wm_trace.winscope`，旁注 `WindowManagerService.doDump 行 6941` 与 `WindowState.dump 行 4395`；右下角写 `wm logging enable-text WM_DEBUG_FOCUS`、`WM_ERROR` 分开看，以及禁用项 `wm size reset`、`wm density reset`。

**迁移题（换场景仍用同一框架）**：
- 问题：用户报「Dialog 被应用窗口盖住」，用本专题方法给出完整取证与判断步骤。
- 参考思路：按 8.2 案例二：`dumpsys window windows | grep -E "Window #|mBaseLayer|mAttrs"` 看 Dialog 的 `mBaseLayer` 是否小于 Activity、token/type 是否正确；`dumpsys SurfaceFlinger | grep -E "Layer|z="` 看 SF 层 z 序；结合 2.2 字段表与 `mAttrs.flags` 判断；处理是确认 Window type 与 token，必要时调整层级/改用子窗口，不要盲目 `setLayer` 提层。
- **参考思路的正确性提示**：需以同一时刻的两份快照为准；若处于动画中，先等动画结束再看稳定态（2.2、8.2）。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出三份快照命令与各自至少 4 个关键字段，并说明「WMS 有窗口但 SF 无 Layer」意味着什么。
2. 写出开/关 `wm tracing`、`wm logging` 的完整命令与产物路径（`/data/misc/wmtrace/wm_trace.winscope`、`wm_log.winscope`），说明各自看什么。
3. 给定「点击无反应但 `getevent` 有事件」，用 `FocusedWindow`、`mCurrentFocus`、`TouchStates`、`FLAG_NOT_TOUCHABLE`、`touchableRegion` 给出排查顺序（8.3 案例三）。

**回到原文补课路径**：
- 三快照与字段：回看 1.2、2.1、2.2、2.5、2.6。
- 时间线工具：回看 2.3、2.4、Q2、Q3。
- 案例与判断：回看 8.1-8.3。
- 命令速查与易错点：回看 8.4、8.5、Q10。
- 故障树与三快照交叉表见 `wms/14_troubleshooting`；新版差异见 `wms/15_version_diff`。
