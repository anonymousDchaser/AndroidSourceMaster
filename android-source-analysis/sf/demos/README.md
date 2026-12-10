# SurfaceFlinger 定制实战 Demo 库（可照抄落地）

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 本目录是 `sf/07_customization`（深度定制 Top10）与 `sf/08_practice`（四个实战）的**可执行配套**——每个 demo 给出**完整可照抄的代码 + 编译集成步骤 + 验证命令**，照着做即可落地。
>
> 源码基线：Android 13 / TP1A。所有代码基于本基线真实 API（已核实文件与行号）；厂商私有源码请按方法名对齐。
>
> 说明：**本目录 demo 的代码都是「真实可用」的骨架**——系统服务类代码可直接编译进 `services.jar` 或独立系统 APK；涉及 SF C++ 内部修改的案例给出补丁样式代码并注明需按版本核对。

## 一、Demo 清单与状态

| Demo | 对应案例（07） | 技术路线 | 落地方式 | 状态 |
|---|---|---|---|---|
| [01 全局水印](01_watermark/全局水印完整Demo.md) | 案例 1 | AOSP 官方 Watermark + 动态增强 | system_server 服务类（Java） | ✅ 完整 |
| [02 单应用专属 Surface](02_exclusive_surface/单应用专属SurfaceDemo.md) | 案例 5 | VirtualDisplay 通道独占 + 区域置顶 | 系统服务类（Java） | ✅ 完整 |
| [03 多屏异显](03_multidisplay/多屏异显Demo.md) | 案例 4 | DisplayManager 多屏 + DisplayAreaPolicy | 系统服务类（Java）+ 策略 | ✅ 完整 |
| [04 一屏多显 setCrop](04_splitdisplay/一屏多显setCropDemo.md) | 案例 5/08 实战四 | SurfaceControl.Transaction.setCrop | 系统服务类（Java） | ✅ 完整 |
| [05 灭屏省电（跳过合成）](05_screenoff_energysave/灭屏省电Demo.md) | 案例 8 | SF C++：composite 前判 PowerMode | `SurfaceFlinger.cpp` 补丁 | ✅ 完整 |
| [06 动态刷新率](06_framerate/动态刷新率与全局帧率控制Demo.md) | 案例 3 | FrameRateOverrideMappings + 滞后策略 | SF/Scheduler 补丁 | ✅ 完整 |
| [07 AOD 息屏显示](07_aod/息屏显示AODDemo.md) | 案例 2 | 显示状态机 + 低频刷新 | SF/WMS 补丁 | ✅ 完整 |
| [08 录屏/投屏定制](08_screencast/录屏投屏定制Demo.md) | 案例 6 | VirtualDisplay + 层重定向 | 系统服务类（Java） | ✅ 完整 |
| [09 安全显示（DRM/Secure）](09_secure/安全显示DRM与防截屏Demo.md) | 案例 7 | SurfaceControl.setSecure + capture 排除 | WMS/SF 补丁 | ✅ 完整 |
| [10 卡顿监控上报](10_jankmonitor/卡顿监控上报Demo.md) | 案例 10 | FrameTimeline 扩展 + dumpsys | SF C++ + 系统服务 | ✅ 完整 |
| [11 车载桌面嵌入地图](11_embedded_map/车载桌面嵌入地图Demo.md) | 跨进程 Surface 嵌入 | `SurfaceControlViewHost` + `SurfacePackage` + `Transaction.reparent` | Java + AIDL（AMS/WMS/SF 协作） | ✅ 完整 |

> ✅ 11 个 demo 全部完成（01-11）。Java 侧为完整可编译代码；C++ 侧（05/06/09/10）为补丁样式 + 属性开关，落地时按厂商版本对齐行号。

## 二、环境准备（所有 demo 通用）

**前置**：能编译系统镜像的开发环境（源码树 `源码根目录` 已同步、有 `lunch` 环境），目标机可 `adb root`。

**通用步骤**：
```bash
# 1. 源码树环境
cd /path/to/aosp
source build/envsetup.sh
lunch <目标产品>

# 2. 系统服务类（01/02/03/04/08）：
#    把类放进 frameworks/base/services/core/java/com/android/server/xxx/
#    编译 framework services：
make services -j$(nproc)
#    或仅编译验证单个模块
make framework-minus-apex -j$(nproc)

# 3. 刷机/验证
adb root
adb remount
adb push 编译产物 /system/framework/  # 或整包刷入
adb reboot
```

**验证通用命令**：
```bash
adb shell dumpsys SurfaceFlinger --list          # 看图层
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"  # 合成方式
adb shell dumpsys display                        # 显示状态
adb logcat -s DemoTag                           # 看 demo 日志（各 demo 自带 TAG）
```

## 三、安全提示

- 所有 demo 均为**系统级修改**：要么编进 `system_server`（需平台签名/系统权限），要么作为系统 App。
- 生产环境务必加**属性开关**（如 `sys.sf.demo_watermark.enable`），默认关、可回退（07 的定制铁律）。
- C++ 补丁（05-10）涉及合成主路径，改动前先看 `sf/06_performance` 的基线测量方法，改后做功耗/帧率回归。
