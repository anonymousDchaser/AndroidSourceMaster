# packages.xml 损坏恢复完整 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。所有路径与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。
>
> ⚠️ 本文涉及删除/替换系统持久化文件，**只能在 eng/userdebug 台架或售后工装环境执行**，量产设备必须先备份并评估数据丢失风险。

## 1. 场景与需求

`/data/system/packages.xml` 是 PKMS 的包状态持久化文件。异常断电、存储坏块、手动改坏 XML、OTA 异常都可能导致它损坏，表现为：

- 开机一直停在开机动画，`logcat` 反复出现 `PackageManager` 解析失败；
- 已安装应用全部「消失」，但 `/data/app` 文件还在；
- 权限、禁用状态、默认应用全部丢失；
- 严重时 system_server 崩溃重启。

**目标**：

1. 能判断是 `packages.xml` 损坏，而不是 APK 或分区问题。
2. 优先用 `packages-backup.xml` 恢复，尽量保住权限/状态。
3. 备份失败时能安全地「删除重建」，让 PKMS 重新扫描。
4. 全过程可回退、可审计，不把设备彻底变砖。

## 2. AOSP 原生实现全景

### 2.1 Settings 的文件布局

```java
// frameworks/base/services/core/java/com/android/server/pm/Settings.java 行 371-698 实测
private final File mSettingsFilename;              // 行 371
// 构造中初始化：
mSettingsFilename = new File(mSystemDir, "packages.xml");          // 行 696
mBackupSettingsFilename = new File(mSystemDir, "packages-backup.xml"); // 行 697
mPackageListFilename = new File(mSystemDir, "packages.list");      // 行 698
```

**描述**：

- `packages.xml`：主状态文件，记录包名、codePath、versionCode、签名摘要、权限、用户状态、组件状态等。
- `packages-backup.xml`：上一次写成功前的备份；正常写完会删除（行 2557）。
- `packages.list`：给 `installd`/`am` 用的摘要文件，不是恢复主依据。

### 2.2 写入：先备份，再原子替换

```java
// frameworks/base/services/core/java/com/android/server/pm/Settings.java 行 2450-2557 实测
void writeLPr(@NonNull Computer computer) {                         // 行 2450
    // ...
    if (!mBackupSettingsFilename.exists()) {                        // 行 2468
        if (!mSettingsFilename.renameTo(mBackupSettingsFilename)) { // 行 2469
            Slog.w(PackageManagerService.TAG,
                    "Unable to backup package manager settings, current changes will be lost at reboot"); // 行 2471
        }
    } else {
        Slog.w(PackageManagerService.TAG, "Preserving older settings backup"); // 行 2477
    }
    // 写新的 packages.xml
    // ...
    mBackupSettingsFilename.delete();                               // 行 2557
}
```

**描述**：PKMS 每次写 Settings 前，先把现有 `packages.xml` 改名为 `packages-backup.xml`，再写新文件；新文件写成功才删备份。所以**备份存在 = 上一次写可能没完成**，这是恢复的关键信号。

### 2.3 读取：主文件优先，备份兜底

```java
// frameworks/base/services/core/java/com/android/server/pm/Settings.java 行 2985-2995 实测
boolean readLPw(@NonNull Computer computer, @NonNull List<UserInfo> users) { // 行 2985
    if (mBackupSettingsFilename.exists()) {                                  // 行 2987
        str = new FileInputStream(mBackupSettingsFilename);                  // 行 2989
        mReadMessages.append("Reading from backup settings file\n");         // 行 2990
        // 如果主文件也存在，会优先读主文件；备份只作为兜底
    }
}
```

**描述**：`readLPw` 会先看主文件是否存在、能否解析；主文件缺失或损坏时才回退到备份。日志里的 `Reading from backup settings file` 是判断「走了备份」的直接证据。

### 2.4 启动时序

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant PKMS as PackageManagerService
    participant SET as Settings
    participant FS as /data/system
    SS->>PKMS: 生产构造 行1740
    PKMS->>SET: readLPw 行2985
    SET->>FS: 读 packages.xml
    alt 主文件缺失或损坏
        SET->>FS: 读 packages-backup.xml 行2989
    end
    PKMS->>PKMS: 扫描分区与 /data/app
    PKMS->>SET: writeLPr 行2450
    SET->>FS: 旧文件改名 backup 行2469
    SET->>FS: 写新 packages.xml
    SET->>FS: 删除 backup 行2557
```

**评述**：恢复的本质不是「修 XML 语法」，而是**让 PKMS 在下次启动时能读到一份可解析的状态**。要么提供备份，要么让它重新扫描生成。

### 2.5 packages.xml 关键节点与一致性

| 节点/属性 | 作用 | 恢复时必须关注 |
|---|---|---|
| `<package name=...>` | 包名 | 与 APK Manifest 一致 |
| `codePath` | APK 实际路径 | 必须指向现存 `/data/app` 目录 |
| `nativeLibraryPath` | native 库路径 | ABI 变更后可能失效 |
| `userId` | 应用 UID | 与 `packages.list`/运行进程一致 |
| `<sigs>` | 签名摘要 | 与 APK 实际签名一致 |
| `<perms>` | 权限授予记录 | 重建会丢 |
| `<shared-user>` | 共享 UID | 改错会影响一组应用 |
| `<disabled-components>` | 禁用组件 | 重建会丢 |
| `<preferred-activities>` | 默认应用 | 重建会丢 |

**一致性原则**：`packages.xml` 不是孤立文件，它必须与 `/data/app` 实际目录、`packages.list`、APK 签名、用户状态相互一致。手改单个字段（例如只改 versionCode）往往制造新的不一致，所以「恢复备份」优先于「手改」。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| 自动从备份恢复 | ✅ | 主文件缺失/损坏时读 `packages-backup.xml` |
| 自动修复 XML 语法 | ❌ | 解析失败通常直接走备份/重建 |
| 保留运行时权限 | ⚠️ | 只有备份里有才保留；重建会丢 |
| 保留禁用/停用状态 | ⚠️ | 同上 |
| 保留默认应用 | ⚠️ | 记录在 Settings，重建会丢 |
| 无损恢复 | ❌ | 任何恢复都有代价，必须备份 |

**结论**：优先「恢复备份」，其次「删除重建」，最后才是「恢复出厂」。不要手改 XML 作为首选。

## 4. 方案选型

| 方案 | 操作 | 保留权限/状态 | 风险 | 适用 |
|---|---|---|---|---|
| A. 恢复 `packages-backup.xml` | 用备份覆盖主文件 | 较好 | 备份可能是旧状态 | **首选** |
| B. 删除 `packages.xml` | 让 PKMS 重新扫描 | 丢失 | 首次开机慢、权限丢失 | 备份也坏时 |
| C. 手改 XML | 修标签/删节点 | 部分 | 极易二次损坏 | 最后手段 |
| D. 恢复出厂 | `wipe data` | 全丢 | 数据全失 | 售后兜底 |

**选型顺序**：A → B → C → D。每步之前都要把现有文件拉回电脑备份。

## 5. 完整实现

### 5.1 判断是否 Settings 损坏

```bash
adb root
adb shell dmesg | grep -i "packages.xml\|PackageManager" | tail -50
adb logcat -b all -d | grep -E "PackageManager|Settings|packages.xml" | tail -100
```

典型日志：

```text
PackageManager: Error reading settings: ...
PackageManager: Reading from backup settings file
PackageManager: Unable to backup package manager settings, current changes will be lost at reboot
```

同时确认：

```bash
adb shell ls -l /data/system/packages.xml /data/system/packages-backup.xml
adb shell df -h /data
```

如果 `/data` 满了，先清理空间，否则恢复后还会再次损坏。

### 5.2 恢复脚本（优先备份）

```bash
#!/bin/bash
# recover_packages.sh — 仅在 eng/userdebug 台架执行
set -e
OUT="./pkm_recovery_$(date +%Y%m%d_%H%M%S)"
mkdir -p "$OUT"

echo "[1/7] pull current files"
adb root
adb shell "cp /data/system/packages.xml /data/system/packages.xml.before_recovery 2>/dev/null || true"
adb pull /data/system/packages.xml "$OUT/packages.xml" || true
adb pull /data/system/packages-backup.xml "$OUT/packages-backup.xml" || true
adb pull /data/system/packages.list "$OUT/packages.list" || true

echo "[2/7] stop framework"
adb shell stop

echo "[3/7] try backup first"
if adb shell "test -s /data/system/packages-backup.xml"; then
    adb shell "cp /data/system/packages-backup.xml /data/system/packages.xml"
    echo "restored from packages-backup.xml"
else
    echo "[3/7] no usable backup, will rebuild"
    adb shell "rm -f /data/system/packages.xml /data/system/packages-backup.xml"
fi

echo "[4/7] fix ownership/SELinux"
adb shell "chown system:system /data/system/packages.xml 2>/dev/null || true"
adb shell "restorecon -v /data/system/packages.xml 2>/dev/null || true"

echo "[5/7] start framework"
adb shell start

echo "[6/7] wait boot"
adb wait-for-device
sleep 20

echo "[7/7] verify"
adb shell pm list packages | wc -l
adb shell dumpsys package | head -20
```

**说明**：

- 第 3 步优先用备份；备份不存在或为空才删除重建。
- 删除后 PKMS 会重新扫描 `/system`、`/vendor`、`/product` 与 `/data/app`，但运行时权限、禁用状态、默认应用会丢。
- `restorecon` 用于修复 SELinux 上下文；不同基线可能不需要，失败可忽略。

### 5.3 手工恢复（无脚本）

```bash
adb root
adb shell stop
adb shell "cp /data/system/packages.xml /data/system/packages.xml.bak"
adb shell "cp /data/system/packages-backup.xml /data/system/packages.xml"
adb shell start
adb logcat -s PackageManager | grep -i "backup\|settings"
```

### 5.4 XML 结构（只读理解，不建议手改）

```xml
<!-- /data/system/packages.xml 结构示意，非完整文件 -->
<packages>
    <package name="com.example.app"
             codePath="/data/app/~~abc==/com.example.app-def=="
             nativeLibraryPath="/data/app/~~abc==/com.example.app-def==/lib"
             version="42" userId="10123">
        <sigs count="1">
            <cert key="..." />
        </sigs>
        <perms>
            <item name="android.permission.CAMERA" granted="true" flags="0" />
        </perms>
    </package>
</packages>
```

**注意**：`codePath` 必须与 `/data/app` 实际目录一致；手改路径/签名/packages 结构极易导致二次损坏，**只作为最后手段**。

### 5.5 多用户与 per-user 状态

`packages.xml` 主要记录包的全局状态，多用户相关状态还可能分布在 `/data/system/users/<userId>/` 下。恢复主文件后，必须逐用户验证：

```bash
adb shell ls -l /data/system/users/
adb shell pm list packages --user 0 | wc -l
adb shell pm list packages --user 10 | wc -l
adb shell dumpsys package --user 10 com.example.app | grep -E "enabled|installed"
```

**风险**：只恢复主文件、不恢复 per-user 文件，可能出现「主用户有应用、副用户没有」「组件启用状态不一致」。车机多账户/座舱多用户场景尤其要测。

## 6. 集成编译

本 Demo 不需要改源码，属于运维/恢复流程。需要的工具：

- `adb`（root 权限）；
- 可选：`fastboot`（无法进系统时）；
- 可选：recovery/TWRP（量产设备通常不允许）。

**前置**：设备为 eng/userdebug，或已解锁 root；user 构建无法 `adb root`，只能走售后工装。

## 7. 验证方法

```bash
# 1. 启动是否完成
adb shell getprop sys.boot_completed
adb shell getprop init.svc.bootanim

# 2. PKMS 是否读到 Settings
adb logcat -d -s PackageManager | grep -i "Reading from backup\|Error reading settings"

# 3. 包数量与关键包
adb shell pm list packages | wc -l
adb shell pm path com.android.settings

# 4. 权限是否恢复
adb shell dumpsys package com.example.app | grep -A10 grantedPermissions

# 5. 文件状态
adb shell ls -lZ /data/system/packages.xml /data/system/packages-backup.xml
```

**预期现象**：

- `sys.boot_completed=1`，开机动画退出。
- 日志出现 `Reading from backup settings file` 或正常读取主文件。
- `pm list packages` 数量与恢复前接近；关键系统包存在。
- 权限/禁用状态可能部分丢失，属于预期代价。

### 7.1 恢复后的完整性检查

```bash
# 包数量与路径是否合理
adb shell pm list packages -f | wc -l
adb shell pm list packages -f | grep -c "/data/app/"

# 关键系统包是否在
for p in com.android.systemui com.android.settings com.android.phone; do
    adb shell pm path $p
done

# 是否有解析失败的日志
adb logcat -b all -d | grep -Ei "PackageManager.*(error|fail|corrupt)" | tail -30

# 文件大小/权限
adb shell ls -lZ /data/system/packages.xml /data/system/packages-backup.xml /data/system/packages.list
```

**判定标准**：关键系统包路径存在、`pm list packages` 数量与恢复前相差不大、无持续解析错误、开机完成。若仍有应用缺失，检查对应 APK 是否真的在 `/data/app` 或分区目录。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 恢复后仍不开机 | 备份也损坏 | 再删主文件重建 | 走方案 B |
| 权限全丢 | 走了重建 | 日志无 backup | 重新授权/预置白名单 |
| 应用消失但 APK 在 | Settings 未重建完 | 等首扫/看 logcat | 重启或删除重建 |
| `/data` 满 | 空间不足 | `df -h /data` | 清理后重试 |
| SELinux 拒绝 | 文件上下文错 | `logcat | grep avc` | `restorecon` |
| `pm` 命令报错 | system_server 未起 | `ps -A | grep system_server` | 先修启动 |
| 恢复后又损坏 | 存储坏块 | `dmesg` I/O error | 换存储/售后 |
| 无法 `adb root` | user 构建 | `ro.build.type` | 售后工装 |
| 多用户部分丢失 | 只恢复主文件 | 逐用户 `pm list` | 逐用户验证/恢复 |
| 默认桌面/默认应用丢失 | 重建丢 preferred-activities | `dumpsys package` | 重新设置默认应用 |
| 恢复后开机很慢 | 全量重扫 + dexopt | `boot_progress_pms` | 等待首扫完成，勿反复重启 |
| 默认应用丢失 | 重建丢 Settings | 对比恢复前 | 重新设置默认应用 |
| 多用户状态异常 | 只恢复了主用户 | 看 `/data/system/users` | 逐用户恢复/重建 |

## 9. 风险回退

- **先备份**：任何操作前把 `packages.xml`、`packages-backup.xml`、`packages.list` 拉到电脑。
- **功能开关**：`persist.sys.pkm.demo.settings_recovery`，默认 `false`；只作为恢复工具开关，不影响正常启动。
- **回退**：
  - 恢复失败：把备份文件推回 `/data/system/packages.xml`，`restorecon` 后重启；
  - 仍失败：删除 `packages.xml` 让 PKMS 重建；
  - 最终兜底：恢复出厂/售后工装。
- **审计**：记录操作人、时间、原文件哈希，避免「谁改坏了」无法追溯。

## 10. 延伸问答

**Q1. `packages.xml` 是数据库吗？**
A：不是，是 XML 持久化文件；PKMS 启动时解析成内存中的 `Settings`/`PackageSetting`。

**Q2. `packages-backup.xml` 什么时候存在？**
A：写新文件前旧文件改名而来；新文件写成功后会删除。存在通常意味着上次写未完成。

**Q3. 删除 `packages.xml` 会怎样？**
A：PKMS 重新扫描所有分区与 `/data/app`，包能回来，但运行时权限、禁用状态、默认应用会丢。

**Q4. 为什么不能只改 XML 里的 versionCode？**
A：PKMS 还会校验 codePath、签名摘要、userId、共享用户等；单改字段容易造成不一致。

**Q5. `packages.list` 能用来恢复吗？**
A：不能作为主依据，它只是摘要；恢复以 `packages.xml`/backup 为准。

**Q6. 恢复后为什么有些应用要重新授权？**
A：运行时权限记录在 Settings；重建后没有记录，需要重新授予或由预置白名单恢复。

**Q7. user 构建能恢复吗？**
A：不能 `adb root`；只能通过售后工装/恢复出厂，或厂商签名工具。

**Q8. 如何避免再次损坏？**
A：保证 `/data` 空间、避免异常断电、OTA 前备份、不要手改 XML。

**Q9. 恢复需要清 userdata 吗？**
A：方案 A/B 不需要；方案 D 需要。清 userdata 会丢所有用户数据。

**Q10. 这个流程能自动化吗？**
A：台架可以脚本化；量产设备受权限与安全策略限制，通常只能售后处理。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `Settings` 类 | `frameworks/base/services/core/java/com/android/server/pm/Settings.java` | 175 |
| `mSettingsFilename` | 同上 | 371 |
| `packages.xml` | 同上 | 696 |
| `packages-backup.xml` | 同上 | 697 |
| `packages.list` | 同上 | 698 |
| `getPackageLPr` | 同上 | 793 |
| `writeLPr` | 同上 | 2450 |
| 备份改名 | 同上 | 2468-2471 |
| 保留旧备份 | 同上 | 2477 |
| 成功后删备份 | 同上 | 2557 |
| `readLPw` | 同上 | 2985 |
| 读备份 | 同上 | 2987-2995 |
| PKMS 生产构造 | `.../pm/PackageManagerService.java` | 1740 |
| `systemReady` | 同上 | 4075 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
