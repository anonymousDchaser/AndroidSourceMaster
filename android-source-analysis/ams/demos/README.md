# AMS 定制实战 Demo 库（可照抄落地）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 本目录是 `ams/13_customization`（AMS 定制 Top10）的**可执行配套**——每个 demo 给出完整可照抄的代码 + 集成位置 + 验证命令。
> 源码基线：Android 13 / TP1A。涉及行号已核实；厂商源码按方法名对齐。
> 规范：与 `sf/demos/` 同一 Demo 库规范（`_SPEC.md` 一.6）——Java 侧给可编译类，C++/原生侧给 diff 样式 + 属性开关。

## 一、Demo 清单与状态

| Demo | 对应案例（13） | 技术路线 | 状态 |
|---|---|---|---|
| [01 开机速度优化](01_boot_opt/开机速度优化Demo.md) | 案例 1 | SystemServer 延迟启动非关键服务 | ✅ 完整 |
| [02 后台启动白名单](02_bg_whitelist/后台启动白名单Demo.md) | 案例 2 | `getAppStartModeLOSP` 前插白名单 | ✅ 完整 |
| [03 ANR 定制](03_anr/ANR定制Demo.md) | 案例 3 | `ro.hw_timeout_multiplier` + 延迟弹框 | ✅ 完整 |
| [04 多用户定制](04_multiuser/多用户定制Demo.md) | 案例 4 | headless 配置 + 切换预加载 | ✅ 完整 |
| [05 进程保活](05_process_keepalive/进程保活Demo.md) | 案例 5 | 前台服务 + 白名单 adj | ✅ 完整 |
| [06 低内存 minfree 调优](06_minfree/minfree调优Demo.md) | 案例 6 | `ProcessList` minfree 数组调整 | ✅ 完整 |
| [07 开机预加载](07_preload/开机预加载Demo.md) | 案例 7 | BootReceiver 预热常用应用 | ✅ 完整 |
| [08 Watchdog 监控增强](08_watchdog/Watchdog监控增强Demo.md) | 案例 8 | Watchdog 锁序 dump 扩展 | ✅ 完整 |
| [09 AMS 锁与性能优化](09_perf/AMS锁与性能优化Demo.md) | 案例 9 | 锁内耗时迁移 + 异步化 | ✅ 完整 |
| [10 生命周期监控上报](10_lifecycle_monitor/生命周期监控上报Demo.md) | 案例 10 | Activity 埋点 + AppExitInfo 上报 | ✅ 完整 |

## 二、环境准备（通用）

```bash
# 系统服务类改动（01/02/05/07/08/09/10 等）
cd /path/to/aosp && source build/envsetup.sh && lunch <目标产品>
make services -j$(nproc)          # 或 make framework-minus-apex
adb root && adb remount && adb reboot

# 属性/配置类改动（03/04/06）
adb shell setprop ro.hw_timeout_multiplier 2    # 例：ANR 超时放大 2 倍
adb shell setprop persist.sys.demo.xxx true     # 各 demo 自带开关
```

## 三、通用验证

```bash
adb shell dumpsys activity processes      # adj/进程
adb shell dumpsys activity services       # Service 状态
adb shell dumpsys activity oom            # OOM 计算
adb logcat -s ActivityManager ActivityTaskManager SystemServerTiming
adb shell dumpsys dropbox --print        # 崩溃/ANR 记录
```
