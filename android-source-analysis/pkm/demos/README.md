# PKMS 实战 Demo 库（可照抄落地）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 本目录是 `pkm/` 体系的**可执行配套**：10 篇安装、预置、权限、Intent、更新、多用户、dexopt、监控 Demo。每篇固定 10 章——场景与需求、AOSP 原生实现全景、原生能力边界、方案选型、完整实现、集成编译、验证方法、排错表、风险回退、延伸问答。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支）。平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 一、Demo 清单

| # | Demo | 核心落点 | 技术路线 | 风险 | 入口 |
|---|---|---|---|---|---|
| 01 | 静默安装系统 App | `PackageInstallerService.createSession` / `pm install` | root/系统签名 | 中 | [静默安装系统AppDemo](01_silent_install/静默安装系统AppDemo.md) |
| 02 | 开机预置应用 | `PRODUCT_PACKAGES` / `InitAppsHelper` | 分区 + priv-app | 中 | [开机预置应用Demo](02_preinstall/开机预置应用Demo.md) |
| 03 | packages.xml 损坏恢复 | `Settings.readLPw` / backup | 备份 + 恢复 | **高** | [packages.xml损坏恢复Demo](03_settings_recovery/packages.xml损坏恢复Demo.md) |
| 04 | 自定义签名权限 | `PermissionManagerServiceImpl` | signature 权限 | 中 | [自定义签名权限Demo](04_custom_permission/自定义签名权限Demo.md) |
| 05 | Intent 优先级与组件过滤 | `ComputerEngine` / `IntentResolver` | priority/exported | 低 | [Intent优先级与组件过滤Demo](05_intent_priority/Intent优先级与组件过滤Demo.md) |
| 06 | 应用更新与降级 | `InstallPackageHelper` / `-d` | 签名 + versionCode | 中 | [应用更新与降级Demo](06_update_downgrade/应用更新与降级Demo.md) |
| 07 | 多用户安装卸载 | `PackageUserState` / `--user` | UserManager | 中 | [多用户安装卸载Demo](07_multiuser/多用户安装卸载Demo.md) |
| 08 | dexopt 触发与验证 | `DexOptHelper` / `Installer.dexopt` | compile 过滤器 | 中 | [dexopt触发与验证Demo](08_dexopt/dexopt触发与验证Demo.md) |
| 09 | 开机扫描耗时优化 | `InitAppsHelper.scanDirTracedLI` | 日志 + perfetto | 中 | [开机扫描耗时优化Demo](09_scan_perf/开机扫描耗时优化Demo.md) |
| 10 | PKMS 监控与 dumpsys | `dumpsys package` | 现场排障 | 低 | [PKMS监控与dumpsys实战Demo](10_monitor/PKMS监控与dumpsys实战Demo.md) |

> **风险排序使用建议**：05、10 可以直接照抄；01、02、04、06、07、08、09 需结合产品形态与权限模型调整；03 涉及 packages.xml，必须先在台架备份并准备救砖方案。

## 二、十个 Demo 的共同结构

每篇都回答七个问题：

1. **场景与需求**：定制/排障目标、失败后果。
2. **原生怎么做**：完整调用链与时序图。
3. **原生边界**：哪些能改、哪些不能改、为什么。
4. **方案选型**：至少两个方案对比，含被否决方案缺陷。
5. **完整实现**：脚本/Java/配置可直接照抄。
6. **怎么验证**：`adb`/`pm`/`dumpsys` 命令 + 预期现象。
7. **怎么回退**：备份、开关、恢复步骤。

## 三、环境准备

```bash
adb root
adb remount
# 安装
adb install -r -d <apk>
# 包信息
adb shell dumpsys package <包名>
adb shell pm path <包名>
# 反编译/看清单（主机侧）
aapt dump badging <apk>
```

**系统签名**：静默安装/预置应用需要平台签名或 root；普通 App 只能走用户确认安装。

## 四、验证命令速查

```bash
adb shell pm list packages -f
adb shell dumpsys package packages | head -100
adb shell cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER
adb shell cmd package compile -m speed -f <包名>
adb logcat -s PackageManager PackageManagerService InstallPackageHelper
```

## 五、按问题类型索引

| 你遇到的问题 | 先看 |
|---|---|
| 装不上 / 失败码看不懂 | 01、06 |
| 预置应用不生效 | 02 |
| 开机卡住 / packages.xml 异常 | 03、09 |
| 权限授予失败 | 04 |
| 组件找不到 / 优先级不对 | 05 |
| 覆盖安装失败 / 不能降级 | 06 |
| 多用户下 App 不见了 | 07 |
| 首次启动慢 / dexopt | 08、09 |
| 现场排障 | 10 |
