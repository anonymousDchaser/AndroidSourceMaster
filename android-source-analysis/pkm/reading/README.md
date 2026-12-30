# PKMS 源码陪读专区

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 陪读文档回答「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」，不是专题的缩写。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支）。平台定制统一称「C 平台定制」。
>
> 每篇陪读均配 1 张全景时序图（Stage 1 之前，覆盖全文主线）+ 每个 Stage 1 张局部时序图；「动手验证」类 Stage 画验证流程。

## 一、陪读清单

| # | 陪读 | 对应专题 | 预计时长 | 入口 |
|---|---|---|---|---|
| 01 | PKMS 启动 | 01 架构与启动 | 40 分钟 | [PKMS启动陪读](01_launch/PKMS启动陪读.md) |
| 02 | 安装流程 | 02 安装流程 | 60 分钟 | [安装流程陪读](02_install/安装流程陪读.md) |
| 03 | 扫描与解析 | 03 / 04 | 60 分钟 | [扫描与解析陪读](03_scan_parse/扫描与解析陪读.md) |
| 04 | Settings 持久化 | 05 Settings | 45 分钟 | [Settings持久化陪读](04_settings/Settings持久化陪读.md) |
| 05 | 权限授予 | 06 权限 | 45 分钟 | [权限授予陪读](05_permission/权限授予陪读.md) |
| 06 | Intent 查询 | 07 Intent | 50 分钟 | [Intent查询陪读](06_intent/Intent查询陪读.md) |
| 07 | 签名校验 | 08 签名 | 40 分钟 | [签名校验陪读](07_signature/签名校验陪读.md) |
| 08 | dexopt | 10 dexopt | 40 分钟 | [dexopt陪读](08_dexopt/dexopt陪读.md) |

## 二、建议顺序

1. **先跑通再读码**：先 `adb shell dumpsys package <包名>` 看真实数据，再读 01。
2. **按启动链读**：01 → 03 → 04 → 05，把「扫描到落盘」串起来。
3. **按安装链读**：02 → 07 → 08，理解会话、签名、dexopt。
4. **按查询链读**：06，理解 Intent 如何变成组件。

## 三、读码纪律

- 行号只对本基线负责；社区 AOSP 会有偏移。
- Android 13 已把大量逻辑拆到 `InstallPackageHelper`、`InitAppsHelper`、`ComputerEngine`、`Settings`、`pkg/parsing/ParsingPackageUtils`，不要在 `PackageManagerService.java` 里死找。
- 引用前先 `grep -n` 确认方法在当前位置。
