# WinScope、Systrace、Perfetto 实战（功能 02）

> 导航：[总目录](../../README.md) · [性能与调试](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件/工具：`frameworks/base/services/core/java/com/android/server/wm/WindowTracing.java`、`WindowManagerShellCommand.java`、`frameworks/base/core/java/com/android/internal/protolog/BaseProtoLogImpl.java`、`development/tools/winscope/`、`prebuilts/misc/common/winscope/winscope.html`、`frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp`、`frameworks/base/core/java/android/view/Choreographer.java`。
> 一句话摘要：**WinScope 看「窗口/图层状态与 Transition 时间线」，Systrace/Perfetto 看「CPU/GPU/VSync/锁」的时间轴，dumpsys + ProtoLog 看「当前状态与关键事件」**；三者时间基对齐，才能把「卡顿/黑屏/绿屏/层级错乱」定位到具体模块与具体帧。

---


## 1. 功能说明与设计理念

### 1.1 是什么（What）

Android 的显示问题从来不是单一工具能定位的：

- **WinScope**：把 WMS 的窗口树、Transition、SurfaceFlinger 的 Layer 树、Transaction 记录保存成 `.winscope` 文件，按时间轴可视化。
- **Systrace/atrace**：基于 ftrace，抓 `gfx`/`view`/`wm`/`sched`/`binder` 等 tag，看到「谁在什么时候占用了 CPU/主线程」。
- **Perfetto**：Systrace 的超集，支持更长时间、更多数据源、SQL 查询、FrameTimeline/Android Game 等。
- **dumpsys**：抓「当下」的状态快照，适合确认最终状态、字段、可见性、层级。
- **ProtoLog**：WMS/Shell 的结构化日志，能开关到具体 group，定位「为什么没走某分支」。

### 1.2 为什么（Why）——为什么要三工具一起用

1. **WinScope 有状态没 CPU**：它告诉你「Transition 在 COLLECTING 停了 300ms」，但不告诉你「主线程卡在 `inflate`」。
2. **Perfetto 有 CPU 没窗口语义**：它告诉你「主线程 blocked 200ms」，但不告诉你「这是 App 启动还是转场」。
3. **dumpsys 只有当下**：它告诉你「现在 mCurrentFocus 是 A」，但不知道「A 是什么时候拿到焦点的」。
4. **ProtoLog 只有事件**：它告诉你「Transition ready while another animating」，但不知道「另一条动画卡在哪」。
5. **三者时间基可对齐**：WinScope 的 trace、Perfetto 的 `gfx`/`wm` 轨道、logcat 的时间戳都基于 `CLOCK_MONOTONIC`/`elapsedRealtimeNanos`，可以按同一时刻对齐。
6. **结论必须可复现**：只给「感觉卡」没有证据；三工具给出「帧号 + 时间 + 线程 + 状态」才能复现和验证修复。

### 1.3 怎么做（How）

一句话：**先固定现象（录屏/时间点）→ WinScope 看窗口/Transition 在哪一步停 → Perfetto 看那一步的 CPU/锁/VSync → dumpsys/ProtoLog 确认状态与分支 → 三者对齐得出结论 → 修复后用同一套命令复测**。

```mermaid
graph LR
    SYM["现象 卡顿 黑屏 绿屏 层级错乱"] --> WS["WinScope 看状态与时间线"]
    WS --> PF["Perfetto 看 CPU 锁 VSync"]
    PF --> DS["dumpsys 看当下状态"]
    DS --> PL["ProtoLog 看关键分支"]
    PL --> ROOT["对齐时间 得出根因"]
    ROOT --> FIX["修复并复测"]
```

### 1.4 工具分工表

| 工具 | 强项 | 弱项 | 典型问题 |
|---|---|---|---|
| WinScope | 窗口树、Layer 树、Transition、Transaction | 无 CPU/锁细节 | 转场卡在哪一步、Layer 层级错、Surface 没显示 |
| Systrace/atrace | 轻量、系统自带、tag 全 | 时长短、分析弱 | 主线程卡顿、Binder 阻塞、VSync 丢失 |
| Perfetto | 长 trace、SQL、FrameTimeline、GPU | 需要配置、文件大 | 复杂卡顿、掉帧归因、跨进程 |
| dumpsys | 当下状态、字段全 | 无历史 | 最终可见性、焦点、Layer 名 |
| ProtoLog | 结构化事件、可开关 group | 需要 viewer config | 为什么没走某分支、Transition 合并 |

---

## 2. 核心工具剖析


### 2.1 WinScope 实战

### 抓取窗口 trace

```bash
# 1. 开始
adb shell wm tracing start

# 2. 复现问题（切应用、返回、旋转、分屏、打断动画）
#    尽量在 5-10 秒内完成，trace 有大小上限

# 3. 停止
adb shell wm tracing stop

# 4. 拉取
adb pull /data/misc/wmtrace/wm_trace.winscope .
```

对应源码：

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerShellCommand.java 行 85-89 已实测
case "tracing":
    // 行 89：转给 WindowTracing.onShellCommand
    return mInternal.mWindowTracing.onShellCommand(this);
```

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowTracing.java 行 57-58 已实测
static final String WINSCOPE_EXT = ".winscope";
private static final String TRACE_FILENAME = "/data/misc/wmtrace/wm_trace" + WINSCOPE_EXT; // 行 58
```

**注意**：`wm tracing` 只抓 WMS 侧；要同时抓 SF Layer/Transaction，用 `development/tools/winscope/trace.sh`（它通过 `service call SurfaceFlinger 1020/1025` 开关 transaction/layer trace，输出 `transaction_trace.winscope` 与 `layers_trace.winscope`）。

### 用 WinScope 打开

```bash
# 方式 A：本地预编译页面
# 打开 prebuilts/misc/common/winscope/winscope.html，加载 .winscope 文件

# 方式 B：ADB 代理（推荐，能直接连设备抓）
python3 development/tools/winscope/adb_proxy/winscope_proxy.py
# 按提示在浏览器打开 WinScope URL，选择设备与 trace 类型
```

WinScope 主要视图：

| 视图 | 看什么 | 用途 |
|---|---|---|
| Transitions | 每次 Transition 的 type、participants、start/finish、merge | 动效打断 |
| Windows | WindowState 树、可见性、focus、frame | 层级/焦点 |
| Displays | DisplayContent、旋转、cutout | 多屏/旋转 |
| Layers | SF Layer 树、z-order、buffer、composition type | 黑屏/绿屏/层级 |
| Transactions | 每次 transaction 的 apply 时间、变化的 layer | Surface 何时生效 |

### 关键字段解读

**Transition 视图**：

- `type`：`OPEN`/`CLOSE`/`TO_FRONT`/`TO_BACK`/`CHANGE`（`TransitionInfo.java:67-73`）。
- `participants`：参与的 Activity/Task/Wallpaper。
- `startT/finishT`：动画起止时间；如果 `finishT - startT` 远大于动画时长，说明中途卡住/merge。
- `merged`：是否发生 `mergeAnimation`；没有 merge 的连续 Transition 往往意味着「两次动画串行」。

**Layer 视图**：

- `z-order`：层级错乱时，先看目标 Layer 的 z 与父 Layer。
- `buffer`：`null` 表示没有 buffer（黑屏常见）。
- `composition type`：`DEVICE`/`CLIENT`/`SOLID_COLOR`/`CURSOR`；被踢到 CLIENT 可能是 HWC 拒绝。
- `visible region`：被裁剪/遮挡时看这里。

**Transaction 视图**：

- 每次 `apply` 的时间点与变化的 layer；如果动画期间没有 transaction，说明 WMS/App 没提交。

### 常见坑

1. **trace 太大**：只抓复现的 5-10 秒；`wm tracing` 有 buffer 上限，超了会丢早期数据。
2. **没有 SF Layer**：只开 `wm tracing` 看不到 Layer；需要 `trace.sh` 或 `dumpsys SurfaceFlinger --proto`。
3. **时间轴对不上**：WinScope 用 elapsedRealtimeNanos；Perfetto 也用它，但 logcat 默认是 `time`，要加 `-v monotonic` 或用 `elapsedRealtimeNanos` 字段对齐。
4. **权限**：`wm tracing` 通常需要 shell/root；user 版本可能限制。

---

### 2.2 Systrace 与 atrace 实战

### 命令

```bash
# 抓 10 秒，buffer 8MB，输出到设备文件
adb shell atrace -t 10 -b 8192 -o /data/local/tmp/trace.html \
  gfx view wm am sched freq idle binder_driver

adb pull /data/local/tmp/trace.html
# 浏览器打开 trace.html（旧版 catapult）或用 Perfetto 打开
```

### 常用 tag

| tag | 内容 | 用途 |
|---|---|---|
| `gfx` | SurfaceFlinger、RenderThread、BufferQueue | 掉帧/合成 |
| `view` | View 绘制、Choreographer、measure/layout/draw | App 卡顿 |
| `wm` | WMS Transition、窗口添加/移除 | 转场/层级 |
| `am` | Activity 启动、进程启动 | 启动慢 |
| `sched` | CPU 调度、运行队列 | 抢占/绑核 |
| `freq` | CPU 频率 | 降频 |
| `idle` | CPU idle | 功耗/调度 |
| `binder_driver` | Binder 事务 | 跨进程阻塞 |

### 怎么读

1. 先找 **VSync 周期**（`gfx` 里的 `vsync` 轨道），确定帧预算（60Hz=16.6ms）。
2. 找 **主线程**（App 的 `main`），看 `Choreographer#doFrame`（`Choreographer.java:752`）到 `DrawFrame` 的耗时。
3. 找 **RenderThread**，看 `DrawFrame`/`queueBuffer` 是否超过预算。
4. 找 **SF**，看 `composite`/`present` 是否在 VSync 前完成。
5. 找 **binder**，看是否有长事务阻塞主线程。

**典型判据**：

- 主线程 `doFrame` 超过 16.6ms → App 侧卡；
- RenderThread `queueBuffer` 晚于 VSync → GPU/驱动；
- SF `composite` 完成但 `present` 晚 → HWC/显示；
- 大量 `binder` 事务 → 跨进程竞争。

---

### 2.3 Perfetto 实战

### 配置

```text
# perfetto.cfg
buffers {
  size_kb: 65536
  fill_policy: RING_BUFFER
}
data_sources {
  config {
    name: "linux.ftrace"
    ftrace_config {
      ftrace_events: "sched/sched_switch"
      ftrace_events: "sched/sched_wakeup"
      ftrace_events: "power/cpu_frequency"
      atrace_categories: "gfx"
      atrace_categories: "view"
      atrace_categories: "wm"
      atrace_categories: "am"
      atrace_categories: "sched"
      atrace_categories: "freq"
      atrace_categories: "idle"
      atrace_categories: "binder_driver"
    }
  }
}
```

```bash
adb push perfetto.cfg /data/local/tmp/perfetto.cfg
adb shell perfetto -c /data/local/tmp/perfetto.cfg \
  -o /data/misc/perfetto-traces/trace -t 10s
adb pull /data/misc/perfetto-traces/trace
# 用 ui.perfetto.dev 打开
```

### 重点轨道

| 轨道 | 看什么 |
|---|---|
| `sched` | 线程 running/runnable、CPU 频率、绑核 |
| `gfx` | VSync、SF composite、BufferQueue、HWC |
| `view` | Choreographer、measure/layout/draw |
| `wm` | Transition、窗口动画 |
| `binder` | 事务发送/接收、阻塞 |
| FrameTimeline | 每帧的 expected/actual present、jank 类型 |

### 常用 SQL（Perfetto）

```sql
-- 找出耗时最长的 slice
select name, dur/1e6 as dur_ms, ts
from slice
order by dur desc
limit 20;

-- 找出主线程上的长 slice
select s.name, s.dur/1e6 as dur_ms, t.name as thread
from slice s join thread_track tt on s.track_id = tt.id
join thread t on tt.utid = t.utid
where t.name = 'main' and s.dur > 16000000
order by s.dur desc;
```

**提示**：FrameTimeline 的 jank 类型（AppDeadlineMissed / SurfaceFlingerDeadlineMissed / DisplayDeadlineMissed）能直接告诉你是 App、SF 还是显示的问题。

---

### 2.4 dumpsys 与 ProtoLog

### dumpsys 命令

```bash
# 窗口/焦点/层级
adb shell dumpsys window
adb shell dumpsys window windows
adb shell dumpsys window tokens
adb shell dumpsys window displays

# SF 图层/合成/延迟
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --latency <layerName>
adb shell dumpsys SurfaceFlinger --timestats -dump

# App 帧统计
adb shell dumpsys gfxinfo <pkg>
adb shell dumpsys gfxinfo <pkg> framestats

# Activity/Transition（若可用）
adb shell dumpsys activity
adb shell dumpsys activity transitions
```

**字段解读**：

- `dumpsys window`：`mCurrentFocus`/`mFocusedApp` 判断焦点；`Window #` 的 `mViewVisibility`/`mHasSurface`/`isOnScreen` 判断可见性；`mFrame` 判断位置。
- `dumpsys SurfaceFlinger`：`Layer` 的 `z`、`visible region`、`composition type`、`buffer`；`Display` 的 `HWC layers`。
- `--latency`：每行 `desiredPresentTime actualPresentTime frameReadyTime`；`actual - desired` 持续大于 1 帧即掉帧。
- `gfxinfo framestats`：CSV 列含 `Flags,IntendedVsync,Vsync,HandleInputStart,AnimationStart,PerformTraversalsStart,DrawStart,SyncQueued,IssueDrawCommandsStart,SwapBuffers,FrameCompleted`；用差值算各阶段耗时。

### ProtoLog 开关

```bash
# 开始记录（写入 /data/misc/wmtrace/wm_log.winscope）
adb shell wm logging start

# 打开具体 group 的文本日志（同时写 logcat）
adb shell wm logging enable-text WM_DEBUG_WINDOW_TRANSITIONS
adb shell wm logging enable-text WM_DEBUG_STARTING_WINDOW

# 查看状态
adb shell wm logging status

# 停止并落盘
adb shell wm logging stop
adb pull /data/misc/wmtrace/wm_log.winscope
```

对应源码：

```java
// frameworks/base/core/java/com/android/internal/protolog/BaseProtoLogImpl.java 行 295-303 已实测
pw.println("  enable-text [group...]: Enable logcat logging for given groups");
pw.println("  disable-text [group...]: Disable logcat logging for given groups");
```

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerShellCommand.java 行 90-105 已实测
case "logging":
    String[] args = peekRemainingArgs();
    int result = ProtoLogImpl.getSingleInstance().onShellCommand(this);
    ...
```

**日志解析**：

- ProtoLog 文本格式通常是 `Group: message {args}`；用 `adb logcat -s WindowManager` 过滤，再按 Transition id 关联。
- `wm_log.winscope` 用 WinScope/ProtoLog viewer 打开，可按 group/时间过滤。
- 常见关键字：`Transition already started`、`Aborting Transition`、`Transition ready while another animating`、`Timeout waiting for sync`、`Starting Transition`。

---

## 3. 三工具联合分析案例：应用启动转场卡顿

### 3.1 现象与假设

现象：点击图标启动应用，转场动画播放到一半卡住约 300ms，随后画面跳到新应用。

假设：

1. App 主线程启动慢，Transition 的参与者迟迟不 ready；
2. Shell merge 被拒绝，两次动画串行；
3. SF 在转场期间 missed frame。

### 3.2 WinScope 证据

```bash
adb shell wm tracing start
# 点击图标，等待进入新应用
adb shell wm tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope
```

在 WinScope 的 Transitions 视图看：

- Transition type=`OPEN`，participants 包含 Launcher Task 与目标 App Task；
- `COLLECTING` 持续时间异常长（例如 280ms），`PLAYING` 开始晚；
- 期间可能看到第二个 Transition 进入并 `merge` 失败。

**结论 1**：转场不是动画曲线问题，而是**收集/ready 阶段被拖慢**。

### 3.3 Perfetto 证据

用同一时间段抓 Perfetto，重点看：

- 目标 App 的 `main` 线程：`bindApplication`/`ActivityThread.handleBindApplication`/`inflate` 是否超过 200ms；
- `RenderThread`：是否有 `DrawFrame` 阻塞；
- `gfx`：目标帧是否错过 VSync，SF 是否 `composite` 延迟；
- `binder`：是否有长事务（PKMS/AMS 查询）。

**结论 2**：如果 `main` 线程在 `bindApplication` 卡住，Transition 的参与者无法 `setReady`，WinScope 的 COLLECTING 长就解释得通。

### 3.4 dumpsys + ProtoLog 证据

```bash
adb shell dumpsys gfxinfo <pkg> framestats
adb shell dumpsys SurfaceFlinger --latency <layer>
adb shell wm logging start
adb shell wm logging enable-text WM_DEBUG_WINDOW_TRANSITIONS
# 复现
adb shell wm logging stop
adb pull /data/misc/wmtrace/wm_log.winscope
```

- `gfxinfo`：janky frames 增加，`PerformTraversalsStart` 到 `DrawStart` 的差值大 → App 侧；
- `--latency`：`actualPresentTime - desiredPresentTime` 超过 1 帧 → SF/显示侧；
- ProtoLog：出现 `Transition ready while another animating` 或 `Timeout waiting for sync` → 确认打断/同步问题。

### 3.5 结论模板

> 现象：启动转场卡 300ms。
> WinScope：Transition OPEN 在 COLLECTING 停留 280ms，目标 Activity 未 ready。
> Perfetto：目标 App main 线程 `bindApplication` 耗时 260ms，RenderThread 等待。
> dumpsys/ProtoLog：`Timeout waiting for sync`，gfxinfo janky frames +3。
> 根因：App 冷启动初始化过重，Transition 等不到参与者 ready。
> 处理：延迟非关键初始化、预加载、减少 Application.onCreate 工作；复测 COLLECTING < 50ms。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. WinScope 能抓什么？和 Perfetto 有什么区别？
**常考厂商**：小米 / OPPO
**考点**：工具边界
**答案**：
- WinScope 抓 WMS 窗口树、Transition、SF Layer/Transaction 的状态快照（`WindowTracing.java:57-58`、`development/tools/winscope/`）。
- Perfetto 抓 ftrace/atrace 的 CPU、线程、VSync、Binder 时间轴。
- WinScope 有窗口语义无 CPU；Perfetto 有 CPU 无窗口语义，二者互补。
- **加分项**：`trace.sh` 能同时抓 transaction/layer trace。

### Q2. `wm tracing` 的 trace 文件在哪？怎么打开？
**常考厂商**：vivo / 荣耀
**考点**：命令
**答案**：
- 默认 `/data/misc/wmtrace/wm_trace.winscope`（`WindowTracing.java:58`）。
- `adb pull` 后用 `prebuilts/misc/common/winscope/winscope.html` 或 `winscope_proxy.py` 打开。
- `wm tracing` 只抓 WMS；SF Layer 用 `trace.sh` 或 `dumpsys SurfaceFlinger --proto`。
- **加分项**：user 版可能需要 root/shell 权限。

### Q3. atrace 的 `gfx`/`view`/`wm` 分别看什么？
**常考厂商**：字节 / 美团
**考点**：trace tag
**答案**：
- `gfx`：SF、RenderThread、BufferQueue、VSync；
- `view`：Choreographer、measure/layout/draw；
- `wm`：WMS Transition、窗口添加/移除。
- **加分项**：`sched`/`freq`/`binder_driver` 用来判断抢占、降频、跨进程阻塞。

### Q4. Perfetto 怎么抓 10 秒的 trace？
**常考厂商**：OPPO / 比亚迪
**考点**：Perfetto 命令
**答案**：
- 写 `perfetto.cfg`，配置 `linux.ftrace` + atrace categories；
- `adb shell perfetto -c /data/local/tmp/perfetto.cfg -o /data/misc/perfetto-traces/trace -t 10s`；
- `adb pull` 后用 ui.perfetto.dev 打开。
- **加分项**：FrameTimeline 的 jank 类型能直接区分 App/SF/Display。

### Q5. `dumpsys SurfaceFlinger --latency` 怎么判断掉帧？
**常考厂商**：华为 / 车厂
**考点**：字段
**答案**：
- 每行 `desiredPresentTime actualPresentTime frameReadyTime`；
- `actual - desired` 持续大于 1 个 VSync 周期即掉帧；
- 结合 `--timestats` 的 missed frames。
- **加分项**：desired 是 App 期望时间，不是硬件 VSync。

### Q6. ProtoLog 怎么开？日志在哪？
**常考厂商**：小米 / vivo
**考点**：ProtoLog
**答案**：
- `adb shell wm logging start`；
- `adb shell wm logging enable-text WM_DEBUG_WINDOW_TRANSITIONS`；
- `adb shell wm logging status`；
- `adb shell wm logging stop` 后拉 `/data/misc/wmtrace/wm_log.winscope`（`ProtoLogImpl.java:32`）。
- **加分项**：`enable-text` 同时写 logcat；`start/stop` 只写 proto 文件。

### Q7. 怎么用三工具证明「卡在 App 还是 SF」？
**常考厂商**：字节 / 腾讯
**考点**：联合分析
**答案**：
- WinScope 看 Transition 是否 COLLECTING 过长；
- Perfetto 看 App main/RenderThread 与 SF composite；
- dumpsys/gfxinfo 看 janky frames 与 present；
- 若 main 线程长 → App；若 SF composite 晚 → SF/HWC。
- **加分项**：FrameTimeline jank 类型是 fastest 判据。

### Q8. `dumpsys window` 里怎么确认当前焦点窗口？
**常考厂商**：荣耀 / 车厂
**考点**：字段
**答案**：
- 看 `mCurrentFocus` 与 `mFocusedApp`；
- 再看对应 `Window #` 的 `mViewVisibility`/`mHasSurface`/`isOnScreen`；
- 多屏看 `Display: mDisplayId`。
- **加分项**：焦点窗口不一定可见，可见窗口不一定有焦点。

### Q9. 为什么 trace 时间轴对不上？
**常考厂商**：美团 / 阿里
**考点**：时间基
**答案**：
- WinScope/Perfetto 用 `elapsedRealtimeNanos`；logcat 默认 `time`；
- 用 `adb logcat -v monotonic` 或在 ProtoLog 里读 timestamp；
- 三份 trace 要在同一设备、同一时间段抓。
- **加分项**：先对 VSync 周期，再对具体帧。

### Q10. 分析黑屏时 WinScope 先看什么？
**常考厂商**：车厂 / Tier1
**考点**：黑屏排查
**答案**：
- 先看目标 Layer 是否存在、`buffer` 是否为 null、`visible region` 是否为空；
- 再看 `composition type` 是否 CLIENT/SOLID_COLOR；
- 再看 Transition 是否卡在 COLLECTING/PLAYING。
- **加分项**：结合 `dumpsys SurfaceFlinger` 与 `--latency` 确认是没 buffer 还是没 present。

---

## 5. 新手阅读指引

#### 第 1 步：先跑通 WinScope
- **读什么**：`wm tracing` 命令、`WindowTracing.java:57-58`。
- **为什么读**：这是窗口状态的第一手证据。
- **答案要点**：trace 文件、抓取时长、打开方式。
- **自测问题**：为什么 `wm tracing` 看不到 Layer？

#### 第 2 步：再跑通 atrace
- **读什么**：`gfx/view/wm` tag。
- **为什么读**：把窗口状态和 CPU 时间对上。
- **答案要点**：VSync、主线程、RenderThread、SF。
- **自测问题**：主线程 `doFrame` 超 16.6ms 说明什么？

#### 第 3 步：Perfetto 长 trace
- **读什么**：config、FrameTimeline。
- **为什么读**：复杂卡顿需要更长窗口和 SQL。
- **答案要点**：数据源、jank 类型、SQL。
- **自测问题**：FrameTimeline 的三种 deadline missed 分别指谁？

#### 第 4 步：dumpsys/ProtoLog 收口
- **读什么**：`dumpsys window`/`SurfaceFlinger`/`gfxinfo`、`wm logging`。
- **为什么读**：确认当下状态与关键分支。
- **答案要点**：焦点、可见性、composition type、Transition 事件。
- **自测问题**：ProtoLog 的 `enable-text` 和 `start` 有什么区别？

#### 动手验证
```bash
adb shell wm tracing start
# 复现
adb shell wm tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope
adb shell dumpsys window | head -80
adb shell dumpsys SurfaceFlinger --latency <layer>
```

---

## 6. 边界说明

### 6.1 工具与权限边界

- WinScope/atrace/Perfetto 的具体可用 tag 与设备配置相关；user 版可能限制。
- 本文命令为基线通用命令；厂商私有 tag/节点需按项目确认。
- 不展开 Perfetto 的完整 SQL 语法与 UI 操作，只给排障常用查询。
- 不把 `dumpsys` 快照当成历史证据。

---

### 6.2 常见陷阱与边界补充

**边界**：

- WinScope 只反映 WMS/SF 状态，不包含 App 内部 View 树细节（除非 trace 里带 `dump-visible-window-views`）。
- atrace/Perfetto 不解释业务语义，必须结合 Transition/窗口状态。
- dumpsys 是瞬时快照，不能证明「之前发生过什么」。
- ProtoLog 需要 viewer config 才能解析字符串；不同版本 group 名可能变化。

**陷阱**：

1. **只抓一个工具**：WinScope 看到卡，但不知道 CPU 在干什么；Perfetto 看到 blocked，但不知道是哪个 Transition。
2. **时间基不对齐**：logcat 默认 `time`，Perfetto 用 `elapsedRealtimeNanos`；对齐时用 `-v monotonic` 或 trace 内的 timestamp。
3. **trace 太长**：buffer 覆盖导致关键段丢失；只抓 10 秒。
4. **把 `dumpsys SurfaceFlinger --latency` 的 desired 当 VSync**：desired 是 App 期望 present 时间，不是硬件 VSync。
5. **忽略 SurfaceFlinger 的 composition type**：Layer 被踢到 CLIENT 可能导致掉帧，但 WinScope 只显示状态，不显示原因。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    TOOLS["WinScope 与 Perfetto 与 dumpsys"]
    TOOLS --> WMS["WMS 窗口与 Transition"]
    TOOLS --> SF["SurfaceFlinger Layer 与合成"]
    TOOLS --> APP["App 主线程与 RenderThread"]
    TOOLS --> HWC["HWC 合成与 present"]
    TOOLS --> INPUT["Input 事件"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| WMS | 窗口树/Transition | `WindowTracing`、`TransitionController` | 状态与时间线 |
| SF | Layer/Transaction | `SurfaceFlinger.commitTransactions` | 合成与 present |
| App | 主线程/绘制 | `Choreographer`、`ViewRootImpl` | 帧生产 |
| HWC | 合成决策 | `HWComposer` | 硬件合成 |
| Input | 事件分发 | `InputDispatcher` | 打断源 |

---

## 8. 教学专家补充

### 8.1 三工具联合分析 checklist

1. **固定现象**：录屏 + 记录时间点 + 包名/页面。
2. **WinScope**：Transition 类型/参与者/COLLECTING/PLAYING/merge；Layer 是否存在/可见/z。
3. **Perfetto**：主线程/RenderThread/SF/VSync/binder；用 FrameTimeline 判断 jank 类型。
4. **dumpsys**：当前焦点/可见性/层级/合成类型。
5. **ProtoLog**：Transition 事件、sync 超时、handler 选择。
6. **对齐时间**：把三份证据按同一 `elapsedRealtimeNanos` 对齐。
7. **结论**：模块 + 帧号 + 线程 + 根因 + 修复 + 复测命令。

### 8.2 Top10 案例索引

- 掉帧/流畅性/动效打断：见 `perf_debug/03_jank_cases`。
- 黑屏/绿屏/花屏/层级错乱：见 `perf_debug/04_display_cases`。
- 专业名词：见 `perf_debug/05_glossary`。

### 8.3 常用命令速查

```bash
# WinScope
adb shell wm tracing start && adb shell wm tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope

# ProtoLog
adb shell wm logging start
adb shell wm logging enable-text WM_DEBUG_WINDOW_TRANSITIONS
adb shell wm logging status
adb shell wm logging stop
adb pull /data/misc/wmtrace/wm_log.winscope

# Systrace
adb shell atrace -t 10 -b 8192 -o /data/local/tmp/trace.html gfx view wm am sched freq idle binder_driver
adb pull /data/local/tmp/trace.html

# Perfetto
adb shell perfetto -c /data/local/tmp/perfetto.cfg -o /data/misc/perfetto-traces/trace -t 10s
adb pull /data/misc/perfetto-traces/trace

# dumpsys
adb shell dumpsys window
adb shell dumpsys SurfaceFlinger --latency <layer>
adb shell dumpsys SurfaceFlinger --timestats -dump
adb shell dumpsys gfxinfo <pkg> framestats
```

### 8.4 面试陷阱

- **陷阱**：「有 Perfetto 就不需要 WinScope」。正确回答：Perfetto 不知道窗口语义，转场/层级问题必须 WinScope。
- **陷阱**：「dumpsys 能复现卡顿」。正确回答：dumpsys 只有当下，卡顿需要 trace。
- **高分思路**：用一条时间线串起「现象 → WinScope 状态 → Perfetto 线程 → dumpsys 字段 → 根因」，每段给命令和证据。

---

### 8.5 易错点

1. **只抓 WinScope 不看 Perfetto**：知道卡在 COLLECTING，但不知道主线程在干什么。
2. **trace 太长**：关键段被 ring buffer 覆盖。
3. **时间基不统一**：logcat 与 trace 对不上。
4. **把 `--latency` 的 desired 当 VSync**。
5. **忽略 composition type**：Layer 被踢到 CLIENT 也是掉帧根因。

### 8.6 调试入口

```bash
adb shell wm tracing start/stop
adb shell wm logging start/stop/status/enable-text
adb shell atrace -t 10 -b 8192 gfx view wm am sched freq idle binder_driver
adb shell perfetto -c /data/local/tmp/perfetto.cfg -o /data/misc/perfetto-traces/trace -t 10s
adb shell dumpsys window
adb shell dumpsys SurfaceFlinger --latency <layer>
adb shell dumpsys gfxinfo <pkg> framestats
```

### 8.7 版本差异

- Android 14/15/16 对 ARR、桌面窗口化、16KB 有变化，但 WinScope/Perfetto/dumpsys 的基本用法不变；新版细节见 `wms/15_version_diff`、`sf/10_version_diff`、`boot/11_version_diff`。

### 8.8 面试陷阱

- **陷阱**：「Perfetto 能替代 WinScope」。正确回答：窗口语义只有 WinScope 有。
- **陷阱**：「dumpsys 能证明卡顿」。正确回答：只有快照，不能证明历史。
- **高分思路**：一条时间线 + 三份证据 + 一个可复测的结论。

### 8.9 与其他专题的衔接

- 动效打断原理：`perf_debug/01_animation_interrupt`。
- Top10 案例：`perf_debug/03_jank_cases`、`perf_debug/04_display_cases`。
- 名词表：`perf_debug/05_glossary`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 本节不引入新命令，而是把「会敲命令」变成「会用证据说话」：先用最近发展区（ZPD）定位缺的脚手架，再做费曼三轮——第 1 轮讲给门外汉、第 2 轮讲给同事扛追问、第 3 轮讲给面试官并迁移到新场景。每轮都要能落到「源码证据」与命令产物。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | adb 基本用法；知道 logcat、dumpsys 是什么；知道一帧画面由 App 绘制、SF 合成 | 不看本文能说出「为什么不能只看 dumpsys」 | 答不出先补 `perf_debug/03_jank_cases` 第 1 章与 `sf/02_display_pipeline` |
| 最近发展区（借力可学会） | `wm tracing` 抓 `wm_trace.winscope`、`trace.sh` 补 SF Layer/Transaction、atrace 八个 tag、Perfetto `perfetto.cfg` 与常用 SQL、`dumpsys` 字段、ProtoLog `wm logging` 开关、三工具时间基对齐 | 借 2.1-2.4 的命令与源码锚点，能独立完成「抓一份 WinScope + 一份 Perfetto + 一份 dumpsys」并按同一时刻对齐 | 先照 2.1/2.2 跑通 → 合上文档复述三工具分工 → 只卡壳处回看对应命令 |
| 超出当前区（暂不要求） | 厂商私有 atrace tag 与节点、Perfetto 完整 SQL 语法与 UI 操作、ProtoLog viewer config 的生成与解析细节、ftrace 内核实现 | 知道它们属于厂商配置 / Perfetto 文档 / ProtoLog 内部，会查即可 | 读 6.1 工具与权限边界；后续按项目确认私有 tag |

**先行组织者（读前 30 秒）**：把三工具想成破案三件套——WinScope 是监控录像，回答「谁在什么时候处于什么窗口/Layer 状态」；Perfetto 是作息时间表，回答「那段时间 CPU 线程在忙什么」；dumpsys 与 ProtoLog 是现场口供，回答「此刻状态是什么、走没走某分支」。三份证据必须用同一个 `elapsedRealtimeNanos` 时间基对齐。

**本专题 3 个源码锚点（记住这 3 处，命令就有出处）**：
1. `WindowTracing.java:57-58`：`WINSCOPE_EXT` 为 `.winscope`，`TRACE_FILENAME` 为 `/data/misc/wmtrace/wm_trace.winscope`。
2. `WindowManagerShellCommand.java:85-89`：`wm tracing` 被转给 `WindowTracing.onShellCommand`。
3. `BaseProtoLogImpl.java:295-303`：`enable-text [group...]` / `disable-text [group...]` 控制是否同时写 logcat。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借命令锚点起步）**：不用 `elapsedRealtimeNanos`、`ftrace`、`ProtoLog group` 这些词，把「为什么要三样工具一起用」讲明白。

**我的 30 秒人话版**：
> 手机卡一下或黑屏，光看「现在怎么样」不够：得知道「之前每一步是什么时候发生的」和「那会儿 CPU 在干嘛」。所以准备三样东西——一份能回放窗口和图层状态变化的录像（WinScope），一份记录 CPU、线程、屏幕节拍的作息表（Perfetto/Systrace），再加一张此刻状态的现场快照和几句关键分支日志（dumpsys/ProtoLog）。把这三份东西按同一个时间点对上，才能说清根因，修完再用同一套命令复测。

**卡壳点自检（哪一句讲不下去，就回命令与源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 录像从哪里来、存哪 | `WindowTracing.java:57-58` 的 `TRACE_FILENAME`，命令 `adb shell wm tracing start/stop` 后 `adb pull /data/misc/wmtrace/wm_trace.winscope` | 录像文件是 WMS 写的 `.winscope`，只抓 WMS 侧窗口与 Transition |
| 为什么录像里没有图层 | 2.1 节注意：`wm tracing` 只抓 WMS，SF Layer/Transaction 要用 `development/tools/winscope/trace.sh`（`service call SurfaceFlinger 1020/1025`，产出 `transaction_trace.winscope` 与 `layers_trace.winscope`） | 窗口语义和图层语义来自两路 trace，要分别抓再对齐 |
| 三份时间对不上怎么办 | 2.4 节与 Q9：WinScope/Perfetto 用 `elapsedRealtimeNanos`，logcat 默认 `time`，要 `adb logcat -v monotonic` 或读取 ProtoLog timestamp | 先统一时间基，再对 VSync 周期，最后对具体帧 |

**本轮过关标准**：合上文档，能用「录像 + 作息表 + 现场口供」讲清三工具分工，并说出「为什么 WinScope 看不到 CPU 在干什么」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：有了 Perfetto 为什么还要 WinScope？
   - **答**：Perfetto 有 CPU 时间轴但没有窗口语义，不知道这段 blocked 是 App 启动还是转场；WinScope 能给出 Transition 的 `COLLECTING`/`PLAYING`、Layer 的 `buffer` 与 `z-order`、Transaction 的 apply 时间，两者互补。
   - **源码证据**：2.1 节 WinScope 视图表（Transitions/Windows/Displays/Layers/Transactions）、`WindowTracing.java:57-58`、1.4 工具分工表。
2. **追问**：`wm tracing` 的 trace 里为什么没有 SF Layer？怎么补？
   - **答**：`wm tracing` 只抓 WMS 侧（`WindowManagerShellCommand.java` 的 `tracing` 分支）；SF Layer/Transaction 要用 `development/tools/winscope/trace.sh`，或 `dumpsys SurfaceFlinger --proto`。
   - **源码证据**：`WindowManagerShellCommand.java:85-89`、2.1 节「注意」、Q2。
3. **追问**：ProtoLog 的 `start/stop` 与 `enable-text` 是什么关系？日志文件在哪？
   - **答**：`wm logging start` 开始记录到 `/data/misc/wmtrace/wm_log.winscope`（`ProtoLogImpl.java:32`）；`enable-text <group>` 额外把该 group 同时输出到 logcat；`status` 查看状态，`stop` 落盘。
   - **源码证据**：`BaseProtoLogImpl.java:295-303`、`WindowManagerShellCommand.java:90-105`、Q6。
4. **追问**：`dumpsys SurfaceFlinger --latency` 怎么判断掉帧？能拿 `desiredPresentTime` 当 VSync 吗？
   - **答**：每行是 `desiredPresentTime actualPresentTime frameReadyTime`，`actual - desired` 持续大于 1 个 VSync 周期即掉帧；不能把 desired 当硬件 VSync，它是 App 期望 present 时间。
   - **源码证据**：2.4 节字段解读、Q5、6.2 节陷阱 4。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「有 Perfetto 就不需要 WinScope」→ 错。转场卡在 `COLLECTING`、Layer 层级错乱这类窗口语义只有 WinScope 有（Q1、8.4 节面试陷阱）。
- **反例 2**：「dumpsys 能复现卡顿」→ 错。dumpsys 只有当下快照，不能证明历史事件，必须靠 trace（6.1 节、Q5）。
- **反例 3**：「把 `--latency` 的 desired 当 VSync」→ 错。desired 是 App 期望 present 时间，不是硬件 VSync（Q5、8.5 节易错点）。
- **反例 4**：「抓 30 秒 trace 更保险」→ 错。`wm tracing` 有 buffer 上限，过长会丢早期数据，只抓复现的 5-10 秒（2.1 节常见坑 1）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「三个工具一起用」，说不出 `wm logging enable-text WM_DEBUG_WINDOW_TRANSITIONS` 这类具体命令 → 回看 2.4、8.3。
2. 把 WinScope 与 Perfetto 的能力边界说反 → 回看 1.4 与 Q1。
3. 说不出三份 trace 怎么对齐时间 → 回看 2.1 节常见坑 3、Q9。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一取证框架迁移到「黑屏」或「层级错乱」等新场景。

**三句话压缩版**：
1. **是什么**：WinScope 看窗口/Layer/Transition 结构，Systrace/Perfetto 看 CPU 线程与 VSync 时间线，dumpsys/ProtoLog 看当下状态与关键分支；三者用同一时间基对齐。
2. **怎么走**：`wm tracing start` 抓 `wm_trace.winscope`（`WindowTracing.java:57-58`）→ `atrace -t 10 -b 8192 gfx view wm am sched freq idle binder_driver` 或 `perfetto -c /data/local/tmp/perfetto.cfg -t 10s` → `dumpsys window`/`SurfaceFlinger --latency`/`gfxinfo framestats` → `wm logging enable-text` 开 ProtoLog → 对齐时间、按结论模板给出根因与复测命令。
3. **为什么/边界**：WinScope 有状态没 CPU，Perfetto 有 CPU 没窗口语义，dumpsys 只有当下；权限与厂商私有 tag 属边界（6.1 节）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 中间画一条时间轴，标 `elapsedRealtimeNanos`；上方挂 WinScope 的 Transitions/Layers/Transactions 三条泳道；中间挂 Perfetto 的 `main`/`RenderThread`/`SurfaceFlinger`/`HWC`/`sched` 泳道；下方挂 logcat/ProtoLog 文本与 dumpsys 快照；用一条竖线穿过「现象发生时刻」，在各泳道标出 `COLLECTING` 时长、`bindApplication` 时长、`actualPresentTime - desiredPresentTime` 差值。

**迁移题（换场景仍用同一框架）**：
- 问题：分析「黑屏 1.5 秒」时，这套三工具采集与对齐顺序如何复用？
- 参考思路：同——先固定现象与 T0，`wm tracing` 看 Layer 是否存在与 `buffer` 是否为 null，Perfetto 看 App 主线程 `bindApplication`/`doFrame`，dumpsys 看 `mHasSurface`/`startingWindow`，ProtoLog 用 `WM_DEBUG_STARTING_WINDOW` 查分支；不同——WinScope 优先看 Layers 而非 Transitions，时间轴以点击图标的输入事件为 T0。
- **参考思路的正确性提示**：WinScope 能回答「Layer 在、buffer 为 null」，但不能回答「为什么 buffer 为空」；后者要 Perfetto 看主线程（2.4 节 Q10、6.2 节边界）。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出「WinScope / Perfetto / dumpsys+ProtoLog」各自的强项、弱项与一条代表命令，并说出 `WindowTracing.java:58` 的默认文件路径。
2. 给出一段「转场在 COLLECTING 停 280ms」的现象，写出用 Perfetto SQL 找主线程长 slice 的查询（`t.name = 'main' and s.dur > 16000000`）及对应结论模板。
3. 复述时间基对齐步骤：统一 `elapsedRealtimeNanos` → 对 VSync 周期 → 对具体帧，并说明 logcat 为什么默认对不上。

**回到原文补课路径**：
- 抓取与视图：回看 2.1、5 章第 1 步。
- Systrace/atrace：回看 2.2、Q3。
- Perfetto 与 SQL：回看 2.3、Q4、8.1 checklist。
- 状态收口：回看 2.4、Q5-Q8。
- 联合案例与结论模板：回看第 3 章；边界回看第 6 章。
