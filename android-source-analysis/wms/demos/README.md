# WMS Demo 库总入口（可照抄落地）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 本目录是 `wms/13_customization/WindowManagerService深度定制实战.md` Top10 案例的可执行配套。
> 规范依据：`android-source-analysis/_SPEC.md` 一.6（定制专题与 Demo 库规范）。
> 源码基线：AOSP 源码根目录。本基线带厂商定制痕迹（MTK 扩展、高刷开关等），落地前请在自己的分支上重新核对行号。

## 一、Demo 清单

| 编号 | Demo | 覆盖的 WMS 面向 | 代码形态 | 状态 |
|---|---|---|---|---|
| 01 | [全局窗口水印](01_global_watermark/全局窗口水印Demo.md) | 窗口叠层 / 系统窗口 | Java 系统服务 + 零代码配置 | ✅ |
| 02 | [置顶与焦点管控](02_focus_top/置顶与焦点管控Demo.md) | addWindow 权限 / 焦点 | Java 系统服务 + 系统侧补丁 | ✅ |
| 03 | [分屏与小窗策略](03_multitask/分屏与小窗策略Demo.md) | 窗口模式 / 容器树 | Java 系统服务 + WCT | ✅ |
| 04 | [多屏异显窗口策略](04_multidisplay/多屏异显窗口策略Demo.md) | Display 归属 / DWPC | Java 系统服务 | ✅ |
| 05 | [系统栏定制](05_systembar/系统栏定制Demo.md) | PhoneWindowManager / DisplayPolicy | Java 系统服务 + 补丁 | ✅ |
| 06 | [窗口转场动画替换](06_transition/窗口转场动画替换Demo.md) | AppTransition / 动画资源 | 资源替换 + 系统侧 hook | ✅ |
| 07 | [输入区域与触摸焦点](07_touch_region/输入区域与触摸焦点Demo.md) | InputMonitor / InputWindowInfo | Java 系统服务 + 补丁 | ✅ |
| 08 | [窗口性能与高刷联动](08_perf_refresh/窗口性能与高刷联动Demo.md) | draw lock / BLAST / 全局帧率 | 系统侧 diff + 属性开关 | ✅ |
| 09 | [跨屏拖拽](09_cross_display_drag/跨屏拖拽Demo.md) | DragDropController / DragState | Java 系统服务 + 少量新增方法 | ✅ |
| 10 | [窗口安全与防截屏](10_security/窗口安全与防截屏Demo.md) | FLAG_SECURE / SurfaceControl | Java 系统服务 + 系统侧补丁 | ✅ |

## 二、通用环境准备

```bash
# 源码根目录 源码根目录，Git Bash 下 /path/to/aosp
cd /path/to/aosp
source build/envsetup.sh
lunch <你的产品名>-userdebug        # 例如车机产品对应的 userdebug 变体
m -j$(nproc)                        # 或仅编译 framework / services 模块

# 推到设备并重启框架（视改动范围选择）
adb root
adb remount
adb push <编译产物> /system/framework/    # 或对应系统分区路径
adb reboot
```

> 改动 `WindowManagerService`、`PhoneWindowManager`、`DisplayPolicy` 等 framework 类时，通常需要整编 `framework` 并刷对应分区；仅改资源（专题 06 的动画）可走 `mma frameworks/base/core/res` 后替换资源包。

## 三、属性开关约定

每个 demo 都带可回退开关，统一前缀 `persist.sys.wms.demo.*`，例如：

```bash
adb shell setprop persist.sys.wms.demo.watermark 1
adb shell setprop persist.sys.wms.demo.focus_top 1
adb shell setprop persist.sys.wms.demo.multidisplay 1
# 回退
adb shell setprop persist.sys.wms.demo.watermark 0
```

> 属性名以各 demo 文档中的实际名称为准；属性开关只控制 demo 逻辑，不改变 AOSP 原生行为。

## 四、通用验证命令

```bash
adb shell dumpsys window                     # 窗口树、焦点、策略
adb shell dumpsys window displays            # 每屏 DisplayContent 与层级
adb shell dumpsys window policy              # PhoneWindowManager / DisplayPolicy
adb shell dumpsys input                      # IMS 侧输入窗口与焦点（专题 06/07）
adb shell wm size / wm density               # 显示规格
adb logcat -s WindowManager:w WindowManagerPolicy:w   # 关键日志
```

## 五、排错顺序（通用）

1. **改动没生效**：先确认编译产物是否被推到正确分区（`adb shell dumpsys package` / `getprop ro.build.date`）；再确认属性开关已设置且代码在开关分支上。
2. **系统起不来**：`adb logcat -b bootloader,system` 看 SystemServer 堆栈；WMS 构造期异常会导致 system_server 反复重启（专题 01/11）。
3. **窗口层级不对**：`dumpsys window` 对照 WindowContainer 树与 layer 值；注意本基线层级常量在 `WindowManagerPolicyConstants`，行为接口在另一个包（专题 08）。
4. **触摸不对**：先区分按键焦点（WMS 决定）与触摸目标（native InputDispatcher 决定），再查 `InputMonitor` 写入的 touchable region（专题 06/07）。
5. **车机/DVR 场景特别注意**：多屏与投屏策略要避开安全显示窗口（`FLAG_SECURE` 有两个同名不同值的常量，专题 12 与 Demo 10）；全局水印需考虑录屏/截屏是否符合合规要求。

> 每个 Demo 文档自身含「编译/集成步骤 + 验证命令 + 排错表」，本页只给共性入口。
