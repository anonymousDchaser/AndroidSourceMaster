# IMS Demo 库总入口（可照抄落地）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 本目录是 `ims/13_customization/InputManagerService深度定制实战.md` Top10 案例的可执行配套。
> 规范依据：`android-source-analysis/_SPEC.md` 一.6。源码基线：AOSP 源码根目录（含 MTK 厂商定制，落地前请重新核对行号）。

## 一、Demo 清单

| 编号 | Demo | 覆盖的 IMS 面向 | 代码形态 | 状态 |
|---|---|---|---|---|
| 01 | [全局输入事件监控](01_global_monitor/全局输入事件监控Demo.md) | InputListener / Monitor | Java + native 观测 | ✅ |
| 02 | [按键重映射](02_key_remap/按键重映射Demo.md) | EventHub / KL / KCM | 配置文件 + native 补丁 | ✅ |
| 03 | [触摸过滤](03_touch_filter/触摸过滤Demo.md) | UnwantedInteractionBlocker / 目标选择 | native 补丁 + 属性开关 | ✅ |
| 04 | [焦点策略](04_focus_policy/输入焦点策略Demo.md) | FocusResolver / InputMonitor | Java + native 补丁 | ✅ |
| 05 | [输入 ANR 定制](05_input_anr/输入ANR定制Demo.md) | AnrTracker / AnrController | 常量倍率 + Java 补丁 | ✅ |
| 06 | [事件注入](06_injection/事件注入Demo.md) | 鉴权 / 三态同步 | Java 可编译类 | ✅ |
| 07 | [手套模式](07_glove_mode/手套模式Demo.md) | IDC / TouchInputMapper | 属性补丁 + IDC 配置 | ✅ |
| 08 | [输入延迟优化](08_latency/输入延迟优化Demo.md) | LatencyTracker / Aggregator | 观测为主 + 系统开关 | ✅ |
| 09 | [外接设备策略](09_hotplug/外接设备策略Demo.md) | EventHub 热插拔 / 设备准入 | Java + native 补丁 | ✅ |
| 10 | [车载输入安全](10_security/车载输入安全Demo.md) | 注入权限 / 目标 UID 校验 | Java + native 补丁 | ✅ |

## 二、通用环境准备

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <你的产品名>-userdebug
m -j$(nproc)                  # 或 mma frameworks/base/services frameworks/native/services/inputflinger

adb root && adb remount
adb push <产物> /system/       # 按实际分区
adb reboot
```

> native 改动（`EventHub.cpp` / `InputReader.cpp` / `InputDispatcher.cpp`）需要重编 `libinputflinger` 相关模块并替换对应分区；KL/IDC 资源改动可直接 push 到 `/system/usr/keylayout/` 与 `/system/usr/idc/` 后重启。

## 三、属性开关约定

统一前缀 `persist.sys.ims.demo.*`，默认关闭，可回退：

```bash
adb shell setprop persist.sys.ims.demo.touch_filter 1
adb shell setprop persist.sys.ims.demo.glove_mode 1
adb shell getprop | grep persist.sys.ims.demo
# 回退
adb shell setprop persist.sys.ims.demo.glove_mode 0
```

> 实际属性名以各 demo 文档为准；ANR 超时倍率走系统属性 `ro.hw_timeout_multiplier`（需重启生效）。

## 四、通用验证命令

```bash
adb shell dumpsys input                       # 设备、窗口、焦点、队列状态
adb shell dumpsys input --verbose             # 详细事件与统计
adb shell input keyevent 3                    # HOME 键注入（Demo 06 对照）
adb shell getevent -lt /dev/input/eventX      # 原始事件（需确认节点号）
adb shell settings get secure ...             # 视具体 demo 而定
adb logcat -s InputDispatcher:I InputManagerService:I
```

## 五、排错顺序（通用）

1. **改动没生效**：确认产物分区与属性开关；native 补丁需确认设备实际加载的是新 `libinputflinger`。
2. **触摸完全失灵**：先 `getevent` 确认驱动有报点，再看 `dumpsys input` 中设备是否被 `isIgnored`、是否缺 IDC/KL（Demo 02/09）。
3. **按键码不对**：`.kl` 文件优先级高于默认；`EventHub.mapKey` 先查 KCM 再查 KL（Demo 02）。
4. **ANR 不符合预期**：5000ms × `ro.hw_timeout_multiplier`，且 `getDispatchingTimeoutLocked` 还会按窗口类型取值；本基线还有 MTK `isAnrDeferrable` 分支（Demo 05）。
5. **车机/DVR 特别注意**：手套模式戴手套无报点时 Framework 无解，必须触控 HAL/固件配合（Demo 07）；防注入劫持与 FLAG_SECURE 是两条独立防线（Demo 10）。

> 每个 Demo 自身含「编译/集成步骤 + 验证命令 + 排错表」，本页只给共性入口。
