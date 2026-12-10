# PKMS 监控与 dumpsys 实战 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

PKMS 问题的典型表现：

- 应用「明明装了却看不到」；
- `pm install` 成功但版本没变；
- 权限申请了却不生效；
- 某个 Activity/Service 解析不到；
- 开机/安装卡住，怀疑 PKMS 锁；
- 多用户下状态不一致。

本 Demo 提供一套**只读**诊断脚本，覆盖：

| 问题 | 先看 |
|---|---|
| 包是否安装、版本、路径 | `dumpsys package <pkg>`、`pm path` |
| 哪个用户安装了 | `dumpsys package <pkg>` 的 `User <id>` 段 |
| 权限是否授予 | `dumpsys package <pkg>` 的 permissions 段 |
| 组件是否可见 | `cmd package resolve-activity` / `query-services` |
| 安装会话是否卡住 | `dumpsys package installer` |
| 签名/安装来源 | `dumpsys package <pkg>`、`pm list packages -f` |
| PKMS 是否卡顿 | `logcat`、`dumpsys package` 超时、Watchdog |

**验收指标**：

- 一条命令输出包的核心状态（版本、路径、用户、权限、组件、dexopt）。
- 能区分「未安装」「装错用户」「组件被禁用」「权限未授予」。
- 脚本只读，不修改设备状态。
- 输出可保存为文件，便于对比。

## 2. AOSP 原生实现全景

### 2.1 dumpsys 入口

`dumpsys package` 最终进入 `PackageManagerService` 的 Binder dump：

- `PackageManagerService` 内部 `dump`：`PackageManagerService.java:6080`
- `PackageManagerInternalImpl`：同上 `:6135`
- Shell 命令入口：`PackageManagerShellCommand`（`PackageManagerShellCommand.java:148`）

`dumpsys package` 会按参数输出不同段：

| 参数 | 内容 |
|---|---|
| `dumpsys package` | 全量包摘要 |
| `dumpsys package <pkg>` | 单包详情（版本、路径、用户、权限、组件、签名） |
| `dumpsys package packages` | 包列表与状态 |
| `dumpsys package installer` | 安装会话 |
| `dumpsys package domain-preferred-apps` | 域名验证 |
| `dumpsys package dexopt` | dexopt 相关（版本差异，可能不存在） |

> 不同基线/厂商的输出段可能不同；以设备实际输出为准，不要硬编码解析所有字段。

### 2.2 关键数据来源

- `Settings`：`packages.xml`（`Settings.java:696`）、`packages-backup.xml`（`:697`）、`packages.list`（`:698`）；内存索引 `getPackageLPr`（`:793`）。
- `PackageUserStateImpl`：每用户状态（`PackageUserStateImpl.java:47`）。
- `PackageInstallerService`：安装会话（`PackageInstallerService.java:130`）。
- `PackageManagerShellCommand`：`pm list/path/install/uninstall/compile`。

### 2.3 诊断链路

```mermaid
graph LR
    Q["问题：装了却看不到"]
    D1["dumpsys package pkg"]
    D2["pm path pkg"]
    D3["dumpsys package pkg 的 User 段"]
    D4["cmd package resolve-activity"]
    D5["dumpsys package installer"]
    Q --> D1 --> D2
    D1 --> D3
    D3 --> D4
    Q --> D5
```

## 3. 原生能力边界

| 能力 | 原生支持 | 说明 |
|---|---|---|
| 查包版本/路径 | ✅ | `dumpsys package`/`pm path` |
| 查每用户状态 | ✅ | `User <id>` 段 |
| 查权限授予 | ✅ | permissions 段 |
| 查组件解析 | ✅ | `cmd package resolve-activity`/`query-services` |
| 查安装会话 | ✅ | `dumpsys package installer` |
| 结构化 JSON 输出 | ❌ | 需要自己解析文本 |
| 历史状态对比 | ❌ | 自己保存 dump 文件 |
| 跨版本稳定字段 | ⚠️ | 字段可能随 Android 版本变化 |

**结论**：dumpsys 是「文本诊断」，不是稳定 API；脚本要容错，缺失字段不能崩。

## 4. 方案选型

| 方案 | 优点 | 缺点 | 适用 |
|---|---|---|---|
| `dumpsys package` | 信息最全 | 输出大、版本差异 | 首选 |
| `pm list packages -f` | 简洁 | 信息少 | 快速确认 |
| `cmd package resolve-activity` | 直接验证组件 | 只覆盖 Activity | 组件问题 |
| `logcat` | 有失败原因 | 需要过滤 | 安装/解析失败 |
| `perfetto`/`atrace` | 看耗时 | 需要复现 | 卡顿/锁 |
| 自研监控 App | 可上报 | 需要系统权限 | 量产监控 |

本 Demo 用「dumpsys + pm + cmd + logcat」组合，输出一份可读报告。

## 5. 完整实现

### 5.1 一键诊断脚本

```bash
#!/bin/bash
# pkg_doctor.sh
set -uo pipefail

PKG="${1:-}"
OUT_DIR="${2:-./pkg_diag}"
if [ -z "$PKG" ]; then
  echo "用法: $0 <包名> [输出目录]"
  exit 1
fi
mkdir -p "$OUT_DIR"
STAMP=$(date +%Y%m%d_%H%M%S)
OUT="$OUT_DIR/${PKG}_${STAMP}.txt"

{
  echo "===== PKMS DIAG: $PKG @ $(date) ====="
  echo
  echo "----- 1. 包路径 -----"
  adb shell pm path "$PKG" 2>&1
  echo
  echo "----- 2. 包列表（含 APK 路径） -----"
  adb shell pm list packages -f 2>&1 | grep -F "$PKG" || echo "(not found in pm list)"
  echo
  echo "----- 3. 单包详情 -----"
  adb shell dumpsys package "$PKG" 2>&1
  echo
  echo "----- 4. 安装会话 -----"
  adb shell dumpsys package installer 2>&1 | grep -A8 -B2 "$PKG" || true
  echo
  echo "----- 5. Launcher 入口解析 -----"
  adb shell cmd package resolve-activity --brief \
    -a android.intent.action.MAIN \
    -c android.intent.category.LAUNCHER "$PKG" 2>&1
  echo
  echo "----- 6. 用户列表 -----"
  adb shell pm list users 2>&1
  echo
  echo "----- 7. 相关日志（最近 200 行） -----"
  adb logcat -d -t 200 -s PackageManager PackageManagerService \
    PackageInstaller PackageInstallerSession InstallPackageHelper Settings 2>&1
} > "$OUT" 2>&1

echo "已保存: $OUT"
echo
echo "===== 摘要 ====="
grep -E "versionCode|versionName|codePath|dataDir|userId=|User [0-9]+:" "$OUT" | head -40
```

### 5.2 摘要解释

```text
versionCode=2 versionName=2.0.0          # 版本
codePath=/data/app/~~xxx/com.example-1  # APK 路径
dataDir=/data/user/0/com.example         # 数据目录（用户 0）
userId=10123                             # 应用 UID
User 0: installed=true ...               # 用户 0 状态
User 10: installed=false ...             # 用户 10 未安装
granted=true                             # 权限已授予
enabled=0                                # 组件/应用启用状态
```

### 5.3 常见问题判定

| 现象 | 看什么 | 结论 |
|---|---|---|
| `pm path` 为空 | 是否装错用户 | `pm list packages --user 10` |
| `versionCode` 没变 | 是否装到别的用户/包名 | 看 `User` 段与 `codePath` |
| 组件解析不到 | `enabled`/`exported`/intent-filter | `cmd package resolve-activity` |
| 权限不生效 | `granted=false`/`runtime permissions` | `pm grant` 或设置页 |
| 安装会话卡住 | `dumpsys package installer` 的 `Session` | `pm install-abandon <id>` |
| 签名冲突 | `signatures`/`installerPackageName` | `apksigner verify` |

### 5.4 组件解析命令

```bash
# Activity
adb shell cmd package resolve-activity --brief \
  -a android.intent.action.MAIN \
  -c android.intent.category.LAUNCHER com.example.pkmsdemo

# Service
adb shell cmd package query-services \
  -a com.example.pkmsdemo.ACTION_SERVICE com.example.pkmsdemo

# Provider：本基线没有 query-providers 子命令，直接看 dumpsys 的 Providers 段
adb shell dumpsys package com.example.pkmsdemo | sed -n '/Providers:/,/^$/p'

# 指定用户
adb shell cmd package resolve-activity --brief --user 10 \
  -a android.intent.action.MAIN \
  -c android.intent.category.LAUNCHER com.example.pkmsdemo
```

### 5.5 安装失败日志过滤

```bash
adb logcat -c
adb install -r app.apk
adb logcat -d | grep -E "PackageManager|PackageInstaller|InstallPackageHelper|INSTALL_FAILED"
```

常见失败码：

- `INSTALL_FAILED_VERSION_DOWNGRADE`：降级未允许；
- `INSTALL_FAILED_UPDATE_INCOMPATIBLE`：签名不一致；
- `INSTALL_FAILED_INVALID_APK`：APK 损坏；
- `INSTALL_FAILED_INSUFFICIENT_STORAGE`：空间不足；
- `INSTALL_FAILED_DUPLICATE_PERMISSION`：权限冲突。

### 5.6 字段速查与监控采集项

`dumpsys package <pkg>` 的字段会随版本变化，但下面这些最常用：

| 字段 | 含义 | 判读 |
|---|---|---|
| `versionCode` / `versionName` | 版本 | 升级/降级是否生效 |
| `codePath` | APK 所在路径 | 是否装到了预期分区/用户 |
| `dataDir` | 数据目录 | 是否对应正确 userId |
| `userId` | 应用 UID | 权限/数据归属 |
| `pkgFlags` / `privateFlags` | 包标志 | 是否系统应用/特权/预装 |
| `signatures` | 签名摘要 | 是否与原包一致 |
| `installerPackageName` | 安装来源 | 商店/ADB/系统 |
| `User <id>:` | 每用户状态 | `installed/enabled/stopped` |
| `granted=true` | 运行时权限 | 是否已授予 |
| `enabled=0/1/2/3` | 组件/应用启用态 | 0 默认、1 启用、2 禁用、3 禁用用户 |

**日志 tag 速查**：

| tag | 典型内容 |
|---|---|
| `PackageManager` | 扫描、解析、安装失败原因 |
| `PackageManagerService` | 服务启动、系统状态 |
| `PackageInstaller` | 会话创建/提交/失败 |
| `PackageInstallerSession` | 会话内部阶段 |
| `InstallPackageHelper` | 安装准备/提交 |
| `Settings` | packages.xml 读写/迁移 |

**监控 App 建议采集的指标**（只读、最小化）：

```json
{
  "event": "pkg_install_result",
  "package": "com.example.app",
  "versionCode": 2,
  "result": "success",
  "failureCode": null,
  "durationMs": 1234,
  "userId": 0,
  "timestamp": "2026-01-01T00:00:00Z"
}
```

| 指标 | 来源 | 用途 |
|---|---|---|
| 安装成功率/失败码 | `PackageInstaller` 回调 | 发现签名/空间/降级问题 |
| 安装耗时 | 会话开始/结束 | 发现 IO/校验瓶颈 |
| 包扫描耗时 | EventLog `boot_progress_pms_*` | 开机回归 |
| 包数量/大包 | `dumpsys package packages` | 预置膨胀 |
| dexopt 状态 | `cmd package compile`/日志 | 启动优化 |
| ANR/Watchdog | `logcat`/`/data/anr` | PKMS 锁竞争 |

> 采集用户数据要遵守隐私合规；不要上传包内文件、用户标识等敏感信息。

### 5.7 dump 太大时的最小化命令

```bash
# 只看版本/路径/用户
adb shell dumpsys package <pkg> | grep -E "versionCode|versionName|codePath|dataDir|userId=|User [0-9]+:"

# 只看权限
adb shell dumpsys package <pkg> | sed -n '/runtime permissions:/,/^$/p'

# 只看组件
adb shell dumpsys package <pkg> | sed -n '/Activity Resolver Table:/,/^$/p'

# 只看安装会话
adb shell dumpsys package installer | grep -A10 "<pkg>"
```


## 6. 集成编译

**脚本**：`tools/pkg_doctor.sh`，`chmod +x`。

**系统 App 监控**（可选）：

```bp
android_app {
    name: "PkmsMonitorDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
}
```

监控 App 如需跨用户/包信息，需要：

```xml
<uses-permission android:name="android.permission.PACKAGE_USAGE_STATS"/>
<uses-permission android:name="android.permission.INTERACT_ACROSS_USERS"/>
```

> 普通 App 只能查自己的包信息；跨包/跨用户需要系统权限或 `dumpsys` shell 通道。

## 7. 验证方法

```bash
# 1. 选一个已知包
./pkg_doctor.sh com.android.settings

# 2. 选一个未安装包，确认脚本不崩
./pkg_doctor.sh com.example.not.installed

# 3. 选一个多用户包，确认 User 段完整
./pkg_doctor.sh com.example.pkmsdemo

# 4. 对比安装前后
./pkg_doctor.sh com.example.pkmsdemo
adb install -r app-v2.apk
./pkg_doctor.sh com.example.pkmsdemo
diff -u <(grep -E "versionCode|versionName" pkg_diag/*_1.txt) \
        <(grep -E "versionCode|versionName" pkg_diag/*_2.txt)
```

**预期现象**：

- 已安装包能输出路径、版本、用户、权限、组件。
- 未安装包输出 `(not found)` 而不报错。
- 多用户包能区分 `User 0`/`User 10`。
- 安装前后版本字段变化可对比。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| `dumpsys` 输出为空 | 包名错/权限不足 | `pm list packages` | 确认包名/root |
| 脚本卡住 | PKMS 锁竞争 | 另开 `logcat`/Watchdog | 抓 trace，重启 |
| `User` 段缺失 | 该用户未安装 | `pm list packages --user` | 按用户安装 |
| 组件解析为空 | 未导出/无 intent-filter | 看 `dumpsys` 组件段 | 修 Manifest |
| 权限 `granted=false` | 运行时权限未授 | `pm grant`/设置页 | 授予或改 targetSdk |
| 日志被冲掉 | 缓冲区小 | `logcat -g` | 增大 buffer/立即抓 |
| 输出字段对不上 | 版本/厂商差异 | 对比设备版本 | 脚本容错 |

## 9. 风险回退

- 本 Demo **只读**，不修改设备；风险主要是输出文件占用空间与日志缓冲。
- 不要在生产设备上 `logcat -c` 清日志；调试设备可以。
- 脚本解析失败要降级为「原样输出」，不能因字段缺失中断。
- 监控 App 的跨用户权限要最小化，避免隐私/合规问题。

## 10. 延伸问答

**Q1. `dumpsys package` 和 `pm dump` 有什么区别？**
A：多数场景等价；`pm dump` 是 `PackageManagerShellCommand` 的封装，最终也走 PKMS dump（`PackageManagerService.java:6080`）。

**Q2. 为什么 `pm path` 为空但应用能启动？**
A：可能装在其他用户/其他包名，或 `pm path` 未带 `--user`；看 `dumpsys package` 的 `User` 段。

**Q3. 怎么判断组件是否被禁用？**
A：看 `dumpsys package` 的 `enabled=`/`disabledComponents`，或 `cmd package resolve-activity` 是否返回。

**Q4. 权限 `granted=true` 但应用仍报拒绝？**
A：可能查的是不同用户/不同 UID，或权限是 `appop`/受限权限；看 `appops get <pkg>`。

**Q5. 安装会话卡住怎么清理？**
A：`dumpsys package installer` 找 sessionId，`pm install-abandon <id>`；不要直接删 `/data/app`。

**Q6. 怎么抓 PKMS 锁竞争？**
A：`logcat` 看 Watchdog/ANR，`/data/anr/traces.txt` 看 PKMS 线程栈；必要时 `kill -3 system_server`。

**Q7. dumpsys 输出太大怎么办？**
A：只 dump 单包 `<pkg>`，不要 dump 全量；用 `grep`/`sed` 截取段。

**Q8. 多用户下怎么查用户 10 的包？**
A：`dumpsys package <pkg>` 看 `User 10` 段，或 `pm list packages --user 10`。

**Q9. 怎么对比两个版本的包状态？**
A：保存两次 dump，`diff` 关键字段（版本、路径、权限、组件）；不要 diff 全量（时间戳/顺序会变）。

**Q10. 量产监控应该采哪些指标？**
A：安装失败率/失败码、启动耗时、包扫描耗时、ANR/Watchdog、存储占用；避免采集用户隐私数据。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `PackageManagerService.dump` | `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java` | 6080 |
| `PackageManagerInternalImpl` | 同上 | 6135 |
| `PackageManagerShellCommand` | `.../pm/PackageManagerShellCommand.java` | 148 |
| `Settings.packages.xml` | `.../pm/Settings.java` | 696 |
| `Settings.packages-backup.xml` | 同上 | 697 |
| `Settings.packages.list` | 同上 | 698 |
| `Settings.getPackageLPr` | 同上 | 793 |
| `Settings.writeLPr` | 同上 | 2450 |
| `Settings.readLPw` | 同上 | 2985 |
| `PackageUserStateImpl` | `.../pm/pkg/PackageUserStateImpl.java` | 47 |
| `PackageInstallerService` | `.../pm/PackageInstallerService.java` | 130 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
