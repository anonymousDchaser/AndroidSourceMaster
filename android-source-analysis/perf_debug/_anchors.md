# 动效打断 / 性能工具 / 模块调试 锚点清单（内部使用）

> 文件名以下划线开头，`build_html.py` 跳过。行号为 Android 13 / TP1A 基线实测；新版差异另见各系列 `*_version_diff`。

## 0. 口径

- 源码基线：Android 13（TP1A），MTK 定制分支；路径相对 AOSP 根目录。
- 禁止内网服务器名/目录名；平台定制统一「C 平台定制」；邮箱 `lzxDchaser@126.com`。
- 专题 8 章、Demo 10 章、陪读 3-6 Stage；Mermaid 标签禁 `()[]{}<>;#` 与引号；LF。
- 工具案例必须给「命令 → 抓到的证据 → 怎么读 → 结论」，不能只列命令。

## 1. Shell Transition / 动效打断

| 锚点 | 文件 | 行号 |
|---|---|---|
| `Transitions` 类 | `frameworks/base/libs/WindowManager/Shell/src/com/android/wm/shell/transition/Transitions.java` | 71 |
| `playTransition` | 同上 | 443 |
| `onTransitionReady` | 同上 | 732 |
| `TransitionController` | `frameworks/base/services/core/java/com/android/server/wm/TransitionController.java` | 59 |
| `mPlayingTransitions` | 同上 | 90 |
| `createTransition` | 同上 | 122 / 130 |
| `requestStartTransition` | 同上 | 354 |
| `Transition` 类 | `frameworks/base/services/core/java/com/android/server/wm/Transition.java` | 100 |
| `mState` 初值 | 同上 | 184 |
| `finishTransition` | 同上 | 481 |
| `abort` | 同上 | 619 |
| `onTransactionReady` | 同上 | 641 |
| `TransitionInfo` | `frameworks/base/core/java/android/window/TransitionInfo.java` | 类存在，写作时补行号 |
| `TransitionPlayer` AIDL | `frameworks/base/core/java/android/window/ITransitionPlayer.aidl` | 接口存在 |

## 2. WM 调试 / ProtoLog

| 锚点 | 文件 | 行号 |
|---|---|---|
| `wm tracing` 分支 | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerShellCommand.java` | 85-89 |
| `wm logging` 分支 | 同上 | 90-105 |
| `logging` 帮助 | 同上 | 696-697 |
| `WindowTracing` | `frameworks/base/services/core/java/com/android/server/wm/WindowTracing.java` | 57 / 58 / 99 / 117 |
| WM trace 文件 | 同上 | 58：`/data/misc/wmtrace/wm_trace.winscope` |
| ProtoLog 文件 | `frameworks/base/core/java/com/android/internal/protolog/ProtoLogImpl.java` | 32：`/data/misc/wmtrace/wm_log.winscope` |
| ProtoLog 命令帮助 | `frameworks/base/core/java/com/android/internal/protolog/BaseProtoLogImpl.java` | 295-303 |
| `onShellCommand` | 同上 | 309 |
| `enable-text` 分支 | 同上 | 333-337 |
| `start/stop/status` | 同上 | 322-330 |
| `WM_DEBUG_STARTING_WINDOW` 组 | `frameworks/base/core/java/com/android/internal/protolog/ProtoLogGroup.java` | 55 |
| WMS ProtoLog 调用示例 | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 1848 |

常用命令（本基线实测分支）：

```bash
adb shell wm tracing start
adb shell wm tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope
adb shell wm logging start
adb shell wm logging enable-text WM_DEBUG_STARTING_WINDOW
adb shell wm logging status
adb shell wm logging stop
adb pull /data/misc/wmtrace/wm_log.winscope
```

## 3. WinScope

| 路径 | 说明 |
|---|---|
| `development/tools/winscope/` | WinScope 源码/规范/样例 trace |
| `development/tools/winscope/adb_proxy/winscope_proxy.py` | ADB 代理，浏览器连设备抓 trace |
| `prebuilts/misc/common/winscope/winscope.html` | 预编译 WinScope 页面 |
| `packages/apps/Settings/res/drawable/tile_icon_winscope_trace.xml` | 开发者选项入口资源 |
| `/data/misc/wmtrace/wm_trace.winscope` | 窗口 trace |
| `/data/misc/wmtrace/wm_log.winscope` | ProtoLog |

## 4. Systrace / Perfetto / dumpsys

| 工具 | 常用命令/标签 |
|---|---|
| atrace | `adb shell atrace -t 10 -b 8192 gfx view wm am sched freq idle binder_driver` |
| Perfetto | `adb shell perfetto -o /data/misc/perfetto-traces/trace -t 10s -s gfx sched freq idle am wm view binder_driver` |
| gfxinfo | `adb shell dumpsys gfxinfo <pkg>`、`dumpsys gfxinfo <pkg> framestats` |
| SurfaceFlinger | `dumpsys SurfaceFlinger`、`--latency`、`--timestats`、`--display-id` |
| 窗口 | `dumpsys window`、`dumpsys window windows`、`dumpsys window tokens`、`dumpsys window displays` |
| 过渡 | `dumpsys activity transitions`（若可用） |
| 输入 | `dumpsys input`、`getevent -lt` |
| 通用 | `dumpsys activity`、`dumpsys meminfo`、`dumpsys cpuinfo` |

## 5. 嵌入 Surface / 车载桌面地图

| 锚点 | 文件 | 行号 |
|---|---|---|
| `SurfaceControlViewHost` | `frameworks/base/core/java/android/view/SurfaceControlViewHost.java` | 48 |
| `SurfacePackage` | 同上 | 118 |
| `SurfacePackage.getSurfaceControl` | 同上 | 168 |
| `SurfacePackage.getInputToken` | 同上 | 258 |
| `SurfaceControlViewHost` 构造 | 同上 | 274 / 280 / 303 |
| `getSurfacePackage` | 同上 | 352 |
| `setView` | 同上 | 371 / 382 |
| `release` | 同上 | 449 |
| `SurfaceView.getSurfaceControl` | `frameworks/base/core/java/android/view/SurfaceView.java` | 1725 |
| `Transaction.reparent` | `frameworks/base/core/java/android/view/SurfaceControl.java` | 3350 |
| `Transaction.setPosition` | 同上 | 2983 |
| `Transaction.setLayer` | 同上 | 3068 |
| `Transaction.setAlpha` | 同上 | 3102 |
| `WMS.attachWindowContextToDisplayArea` | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 2892 |
| `WindowContainer.addTrustedOverlay` | `frameworks/base/services/core/java/com/android/server/wm/WindowContainer.java` | 3902 |

> `ActivityView` 在本基线源码树未找到，Demo 用 `SurfaceControlViewHost` + `SurfacePackage` 讲跨进程嵌入；不要写 `ActivityView` 行号。

## 6. 案例与调试手册写作要求

- 每篇调试手册必须覆盖：模块职责、dumpsys 命令、ProtoLog/日志开关、关键日志字段解析、trace tag、3 个真实故障案例、回退/防误操作。
- Top10 案例每个含：现象、三工具证据（WinScope + Systrace/Perfetto + dumpsys/logcat）、根因、处理、验证。
- 新版工具变化可引用各系列 `*_version_diff`，但不要编造新版行号。
