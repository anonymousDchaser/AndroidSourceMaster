# 动效打断与性能调试实战（WinScope / Systrace / Perfetto）

> 导航：[总目录](../README.md) · [← 返回上一层](../README.md)

> 一套面向**卡顿、掉帧、黑屏、绿屏、层级错乱、动效打断**的实战分析库：把 WMS、SurfaceFlinger、HWC、Input 的证据串起来，用 WinScope + Systrace/Perfetto + dumpsys/ProtoLog 三工具联合定位。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支）。行号由基线源码实测；新版差异见各体系 `*_version_diff`。
> 联系邮箱：`lzxDchaser@126.com`。

## 一、这个体系解决什么问题

性能问题最难的不是「没有工具」，而是「工具抓了一堆，不知道怎么读」。本体系按「现象 → 证据 → 根因 → 验证」组织：

1. **原理线**：Shell Transition 动效打断、WMS/SF/HWC 的帧生命周期、jank 判定。
2. **工具线**：WinScope、Systrace/atrace、Perfetto、dumpsys、ProtoLog 的抓取与字段解析。
3. **案例线**：流畅性/掉帧 Top10 + 黑屏/绿屏/层级错乱 Top10，每个案例三工具联查。
4. **名词线**：VSync、FrameTimeline、fence、BLAST、Transaction、ARR 等专业词解释。

## 二、分析总流程

```mermaid
graph LR
    SYM["现象：卡顿/黑屏/绿屏/层级错乱"]
    CAP["抓证据：WinScope + Perfetto + dumpsys/ProtoLog"]
    LAYER["判层：App / WMS / SF / HWC / 驱动"]
    ROOT["根因：锁/ fence/ buffer/ 合成/ 调度"]
    FIX["修复并复测"]
    SYM --> CAP --> LAYER --> ROOT --> FIX
```

**核心原则**：先用 WinScope 看「窗口/Layer/Transaction 的时序」，再用 Perfetto 看「CPU/GPU/VSync 的时间线」，最后用 dumpsys/ProtoLog 看「框架内部状态」。三者时间对齐，才能判断是 App、WMS、SF 还是 HWC。

## 三、目录速查

| 目录 | 内容 | 入口 |
|---|---|---|
| `01_animation_interrupt/` | Shell Transition、动效打断、取消/合并、jank | [丝滑动效打断原理](01_animation_interrupt/丝滑动效打断原理.md) |
| `02_tools/` | WinScope、Systrace、Perfetto、dumpsys、ProtoLog 实操 | [WinScope_Systrace_Perfetto实战](02_tools/WinScope_Systrace_Perfetto实战.md) |
| `03_jank_cases/` | 流畅性/掉帧 Top10，三工具联合分析 | [流畅性与掉帧Top10案例](03_jank_cases/流畅性与掉帧Top10案例.md) |
| `04_display_cases/` | 黑屏/绿屏/层级错乱 Top10，三工具联合分析 | [黑屏绿屏与层级错乱Top10案例](04_display_cases/黑屏绿屏与层级错乱Top10案例.md) |
| `05_glossary/` | 性能分析专业名词表 | [性能分析专业名词表](05_glossary/性能分析专业名词表.md) |
| `06_deep_cases/` | 10 个深度故障案例：模拟真实异常，从发现到解决，含 dumpsys/WinScope/Perfetto 证据链 | [深度案例库](06_deep_cases/README.md) |

## 四、建议学习路线

1. **先学工具**：02 的抓取命令 + 字段解析，能独立抓一份 WinScope/Perfetto。
2. **再学原理**：01 的 Transition 状态机与打断语义，知道「为什么打断会卡」。
3. **按案例练**：03/04 每个案例先自己看证据，再看根因。
4. **查名词**：05 遇到 VSync/FrameTimeline/fence/BLAST 等词随时回查。

## 五、工具速查

```bash
# WinScope
adb shell wm tracing start
adb shell wm tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope
python3 development/tools/winscope/adb_proxy/winscope_proxy.py

# ProtoLog
adb shell wm logging start
adb shell wm logging enable-text WM_DEBUG_STARTING_WINDOW
adb shell wm logging status
adb shell wm logging stop
adb pull /data/misc/wmtrace/wm_log.winscope

# Systrace / Perfetto
adb shell atrace -t 10 -b 8192 gfx view wm am sched freq idle binder_driver
adb shell perfetto -o /data/misc/perfetto-traces/trace -t 10s -s gfx sched freq idle am wm view binder_driver

# dumpsys
adb shell dumpsys window
adb shell dumpsys SurfaceFlinger --latency
adb shell dumpsys SurfaceFlinger --timestats
adb shell dumpsys gfxinfo <包名> framestats
```

## 六、文档规范

遵循 [`../_SPEC.md`](../_SPEC.md)：专题 8 章、Demo 10 章；代码/命令可核；Mermaid 标签安全；LF；新版差异另见各体系版本演进专题。
