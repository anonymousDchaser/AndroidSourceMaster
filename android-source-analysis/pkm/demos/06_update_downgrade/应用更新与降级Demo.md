# 应用更新与降级 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

应用更新是 PKMS 最高频的线上路径，降级则是事故回滚的最后手段。本 Demo 覆盖：

| 场景 | 命令/接口 | 关键约束 |
|---|---|---|
| 普通覆盖安装 | `pm install -r` / `adb install -r` | versionCode 必须不降 |
| 强制降级 | `pm install -r -d` | 必须显式允许降级 |
| 系统 App 静默更新 | `PackageInstaller` 会话 | 需要 `INSTALL_PACKAGES` 或系统权限 |
| 签名不一致 | 安装失败 | 不允许覆盖 |
| 更新失败回滚 | 保留旧 APK / 重新安装 | 数据是否保留取决于 `-r` 与失败阶段 |

**验收指标**：

- 覆盖安装后 `versionCode/versionName` 与目标 APK 一致。
- 降级必须带 `-d`，不带时返回 `INSTALL_FAILED_VERSION_DOWNGRADE`。
- 签名不一致必须失败，不允许「先卸载再装」掩盖问题。
- 更新失败不能把原应用变成不可用状态。
- 脚本可重复执行，失败可诊断。

## 2. AOSP 原生实现全景

### 2.1 版本字段

```java
// frameworks/base/core/java/android/content/pm/PackageInfo.java 行 51-96 实测
public int versionCode;          // 行 51
public String versionName;       // 行 96
```

`versionCode` 是 PKMS 判断升级/降级的依据；`versionName` 只用于展示。Android 13 还支持 `versionCodeMajor`（行 60）组成 `longVersionCode`（行 70）。

### 2.2 安装标志

```java
// frameworks/base/core/java/android/content/pm/PackageManager.java 行 1356-1518 实测
public static final int INSTALL_REPLACE_EXISTING = 0x00000002;   // 行 1356
public static final int INSTALL_REQUEST_DOWNGRADE = 0x00000080;  // 行 1405
public static final int INSTALL_ALLOW_DOWNGRADE = 0x00100000;    // 行 1518
public static final int INSTALL_ENABLE_ROLLBACK = 0x00040000;    // 行 1502
```

- `INSTALL_REPLACE_EXISTING`：覆盖已安装包；
- `INSTALL_REQUEST_DOWNGRADE`：请求降级（`pm install -d` 会带）；
- `INSTALL_ALLOW_DOWNGRADE`：系统内部允许降级；
- `INSTALL_ENABLE_ROLLBACK`：为回滚保留快照（是否生效取决于平台与安装方式）。

### 2.3 安装主链

```mermaid
sequenceDiagram
    participant CMD as pm install
    participant PIS as PackageInstallerService
    participant SESS as PackageInstallerSession
    participant IPH as InstallPackageHelper
    participant PKMS as PackageManagerService
    CMD->>PIS: createSession 行598
    CMD->>SESS: write APK
    CMD->>SESS: commit 行1639
    SESS->>SESS: streamValidateAndCommit 行1829
    SESS->>IPH: installPackagesLI 行935
    IPH->>IPH: preparePackageLI 行1094
    IPH->>IPH: commitPackagesLocked 行1925
    IPH->>PKMS: 更新 Settings 与内存索引
```

关键锚点：

- `PackageInstallerService.createSession`：`PackageInstallerService.java:598`
- `PackageInstallerSession.commit`：`PackageInstallerSession.java:1639`
- `streamValidateAndCommit`：同上 `:1829`
- `InstallPackageHelper.installPackagesLI`：`InstallPackageHelper.java:935`
- `preparePackageLI`：同上 `:1094`
- `commitPackagesLocked`：同上 `:1925`
- 签名校验入口：`PackageManagerServiceUtils.verifySignatures`（`PackageManagerServiceUtils.java:510`）
- `SigningDetails`：`frameworks/base/core/java/android/content/pm/SigningDetails.java:48`

### 2.4 命令解析

`pm install` 的 `-r`、`-d`、`--user` 在 `PackageManagerShellCommand` 中解析：

- `runInstall`：`PackageManagerShellCommand.java:1407`
- `-d` 分支：`:860`、`:1044`
- `--user` 分支：`:898`、`:1625`

### 2.5 降级判定

PKMS 在 `InstallPackageHelper.preparePackageLI` 内比较新旧 `versionCode`；只有 `INSTALL_ALLOW_DOWNGRADE`（或 `INSTALL_REQUEST_DOWNGRADE` 经系统确认）才允许降级，否则抛 `INSTALL_FAILED_VERSION_DOWNGRADE`。签名不一致则在 `verifySignatures` 阶段失败，返回 `INSTALL_FAILED_UPDATE_INCOMPATIBLE`。

## 3. 原生能力边界

| 需求 | 原生支持 | 说明 |
|---|---|---|
| 覆盖安装保数据 | ✅ | `-r` |
| 显式降级 | ✅ | `-d` / `INSTALL_ALLOW_DOWNGRADE` |
| 签名不一致覆盖 | ❌ | 安全设计，必须换包名或卸载 |
| 失败自动回滚到旧版本 | ⚠️ | 普通 APK 安装没有通用回滚；`INSTALL_ENABLE_ROLLBACK` 依赖平台 |
| 静默安装 | ⚠️ | 需要 `INSTALL_PACKAGES` 或系统签名 |
| 多用户安装 | ✅ | `--user` |
| 原子 A/B 应用更新 | ❌ | Android 的 A/B 主要用于系统分区/APEX |

**结论**：普通 App 更新用 `PackageInstaller` 会话或 `pm install -r`；降级必须显式带 `-d`，并准备「卸载重装」的兜底方案（会丢数据）。

## 4. 方案选型

| 方案 | 适用 | 优点 | 缺点 |
|---|---|---|---|
| `adb install -r` | 研发/产线 | 简单直接 | 依赖 adb，量产不可用 |
| `pm install -r` | root/系统调试 | 可脚本化 | 需要 shell 权限 |
| `PackageInstaller` 会话 | 系统 App / 应用商店 | 标准 API、可静默 | 需要权限，代码较多 |
| 系统 OTA/APEX | 系统分区 | 原子、可回滚 | 不适用于普通 APK |
| 卸载后重装 | 兜底 | 绕过签名/降级限制 | 丢数据，体验差 |

本 Demo 给两套：

1. **脚本版**：`adb`/`pm` 命令，适合研发与产线；
2. **代码版**：`PackageInstaller` 会话，适合系统 App/应用商店。

## 5. 完整实现

### 5.1 准备两个版本

`app/build.gradle`：

```gradle
android {
    defaultConfig {
        applicationId "com.example.pkmsdemo"
        versionCode 1
        versionName "1.0.0"
    }
}
```

构建 v1 后，把 `versionCode` 改成 2、`versionName` 改成 `2.0.0`，再构建 v2。签名必须使用同一份 keystore：

```bash
keytool -genkeypair -v -keystore demo.jks -alias demo \
  -keyalg RSA -keysize 2048 -validity 10000 \
  -storepass demo123 -keypass demo123 \
  -dname "CN=PKMS Demo, OU=Test, O=C Platform, L=City, ST=State, C=CN"

apksigner sign --ks demo.jks --ks-pass pass:demo123 \
  --key-pass pass:demo123 --out app-v1-signed.apk app-v1-unsigned.apk
```

> 量产 APK 不要使用 demo 密钥；这里只用于本地验证。

### 5.2 脚本：安装、升级、降级

```bash
#!/bin/bash
# update_demo.sh
set -euo pipefail

PKG="com.example.pkmsdemo"
V1="app-v1-signed.apk"
V2="app-v2-signed.apk"

install_v1() {
  adb install -r "$V1"
  adb shell dumpsys package "$PKG" | grep -E "versionCode|versionName" | head -4
}

upgrade_v2() {
  adb install -r "$V2"
  adb shell dumpsys package "$PKG" | grep -E "versionCode|versionName" | head -4
}

downgrade_without_flag() {
  set +e
  adb install -r "$V1"
  local rc=$?
  set -e
  echo "downgrade without -d rc=$rc (期望非 0)"
}

downgrade_with_flag() {
  adb install -r -d "$V1"
  adb shell dumpsys package "$PKG" | grep -E "versionCode|versionName" | head -4
}

case "${1:-}" in
  install)   install_v1 ;;
  upgrade)   upgrade_v2 ;;
  downgrade) downgrade_with_flag ;;
  negative)  downgrade_without_flag ;;
  *) echo "用法: $0 install|upgrade|downgrade|negative"; exit 1 ;;
esac
```

### 5.3 代码：PackageInstaller 会话

```java
// SystemUpdateInstaller.java
package com.example.pkmsdemo;

import android.app.PendingIntent;
import android.content.*;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.util.Log;

import java.io.*;

public final class SystemUpdateInstaller {
    private static final String TAG = "SystemUpdateInstaller";
    public static final String ACTION_STATUS = "com.example.pkmsdemo.INSTALL_STATUS";

    /** 静默安装/更新；allowDowngrade 打开时才允许 versionCode 降低。 */
    public static void install(Context context, File apk, boolean allowDowngrade) throws IOException {
        PackageInstaller installer = context.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams params =
                new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        params.setAppPackageName(context.getPackageName());
        params.setSize(apk.length());
        // installFlags 是 SessionParams 的公开字段（PackageInstaller.java:1730）
        if (allowDowngrade) {
            params.installFlags |= PackageManager.INSTALL_ALLOW_DOWNGRADE;   // 行 1518
        }
        int sessionId = installer.createSession(params);                     // 服务端 行 598

        try (PackageInstaller.Session session = installer.openSession(sessionId)) {
            try (InputStream in = new FileInputStream(apk);
                 OutputStream out = session.openWrite("base.apk", 0, apk.length())) {
                byte[] buf = new byte[64 * 1024];
                int n;
                while ((n = in.read(buf)) > 0) {
                    out.write(buf, 0, n);
                }
                session.fsync(out);                                          // 行 1151
            }
            Intent intent = new Intent(ACTION_STATUS).setPackage(context.getPackageName());
            PendingIntent pending = PendingIntent.getBroadcast(context, sessionId, intent,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_MUTABLE);
            session.commit(pending.getIntentSender());                       // 行 1465
        }
    }

    /** 安装结果回调，注册在 AndroidManifest 或代码里。 */
    public static final class StatusReceiver extends BroadcastReceiver {
        @Override public void onReceive(Context context, Intent intent) {
            int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS,
                    PackageInstaller.STATUS_FAILURE);
            String msg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE);
            switch (status) {
                case PackageInstaller.STATUS_SUCCESS:
                    Log.i(TAG, "install success");
                    break;
                case PackageInstaller.STATUS_PENDING_USER_ACTION:
                    Intent confirm = intent.getParcelableExtra(Intent.EXTRA_INTENT);
                    confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    context.startActivity(confirm);
                    break;
                case PackageInstaller.STATUS_FAILURE:
                case PackageInstaller.STATUS_FAILURE_BLOCKED:
                case PackageInstaller.STATUS_FAILURE_ABORTED:
                case PackageInstaller.STATUS_FAILURE_INVALID:
                case PackageInstaller.STATUS_FAILURE_CONFLICT:
                case PackageInstaller.STATUS_FAILURE_STORAGE:
                case PackageInstaller.STATUS_FAILURE_INCOMPATIBLE:
                    Log.e(TAG, "install failed status=" + status + " msg=" + msg);
                    break;
                default:
                    Log.w(TAG, "unknown status=" + status + " msg=" + msg);
            }
        }
    }
}
```

`AndroidManifest.xml`：

```xml
<receiver android:name=".SystemUpdateInstaller$StatusReceiver"
    android:exported="false">
    <intent-filter>
        <action android:name="com.example.pkmsdemo.INSTALL_STATUS"/>
    </intent-filter>
</receiver>
```

> 普通 App 调 `PackageInstaller` 会弹用户确认；系统 App 需要 `INSTALL_PACKAGES` 权限或平台签名，具体以项目 sepolicy/签名配置为准。

### 5.4 失败码对照

| 返回/日志 | 含义 | 处理 |
|---|---|---|
| `INSTALL_FAILED_VERSION_DOWNGRADE` | 未允许降级 | 加 `-d` 或 `INSTALL_ALLOW_DOWNGRADE` |
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` | 签名不一致 | 换回原签名，或卸载重装 |
| `INSTALL_FAILED_INVALID_APK` | APK 损坏/解析失败 | 校验文件与签名 |
| `INSTALL_FAILED_OLDER_SDK` | minSdk 高于设备 | 降 minSdk 或换包 |
| `INSTALL_FAILED_INSUFFICIENT_STORAGE` | 空间不足 | 清理 `/data` |
| `INSTALL_FAILED_DUPLICATE_PERMISSION` | 自定义权限冲突 | 检查权限名/签名 |

## 6. 集成编译

**脚本**：无需编译，放到 `tools/` 下即可执行。

**系统 App**：

```bp
android_app {
    name: "PkmsUpdateDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
}
```

**权限**（系统 App）：

```xml
<uses-permission android:name="android.permission.INSTALL_PACKAGES"/>
<uses-permission android:name="android.permission.DELETE_PACKAGES"/>
```

**普通 App**：只能走用户确认流程，不能静默安装。

## 7. 验证方法

```bash
# 1. 看当前版本
adb shell dumpsys package com.example.pkmsdemo | grep -E "versionCode|versionName"

# 2. 正常升级
adb install -r app-v2-signed.apk

# 3. 降级（不带 -d，应失败）
adb install -r app-v1-signed.apk; echo "rc=$?"

# 4. 降级（带 -d，应成功）
adb install -r -d app-v1-signed.apk

# 5. 签名不一致（应失败）
apksigner sign --ks other.jks --out app-v2-other.apk app-v2-unsigned.apk
adb install -r app-v2-other.apk; echo "rc=$?"

# 6. 看安装会话与失败原因
adb shell dumpsys package installer
adb logcat -s PackageInstaller PackageManager InstallPackageHelper
```

**预期现象**：

- 正常升级后 `versionCode` 变大，数据保留。
- 不带 `-d` 的降级失败，日志含 `INSTALL_FAILED_VERSION_DOWNGRADE`。
- 带 `-d` 的降级成功，`versionCode` 变小。
- 签名不一致失败，日志含 `INSTALL_FAILED_UPDATE_INCOMPATIBLE`。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 安装成功但版本没变 | 装到了另一个用户/包名 | `dumpsys package <pkg> | grep -i user` | 指定 `--user` |
| 降级仍失败 | 只加了 `INSTALL_REQUEST_DOWNGRADE`，系统未确认 | 看 `installFlags` 与日志 | 用 `INSTALL_ALLOW_DOWNGRADE` 或 `-d` |
| 覆盖后数据丢失 | 卸载重装而非覆盖 | 看安装命令 | 用 `-r`，不要先 uninstall |
| 静默安装无反应 | 缺少 `INSTALL_PACKAGES` | `dumpsys package <pkg> | grep permission` | 系统签名/权限 |
| `PackageInstaller` 会话卡住 | 未 `commit`/未关闭流 | 看 session 状态 | `close()` 后 `commit` |
| 安装后桌面无图标 | Launcher 缓存/组件禁用 | `cmd package resolve-activity` | 清理 Launcher 缓存 |
| 多用户下只有主用户有 | 未指定 `--user` | `pm list packages --user 10` | 按用户安装 |

## 9. 风险回退

- **保留旧 APK**：升级前把当前版本 APK 备份到 `/data/local/tmp`，失败可回装。
- **降级开关**：`allowDowngrade` 只对明确的回滚场景打开，默认关闭。
- **数据备份**：降级/卸载前用 `adb backup` 或应用自身导出；`-r` 覆盖不会清数据，卸载会。
- **灰度**：先小批量设备升级，观察 `PackageInstaller` 失败率与崩溃率。
- **应急**：签名不一致只能卸载重装；系统 App 可通过 OTA/系统分区回滚。

## 10. 延伸问答

**Q1. `-r` 和 `-d` 分别是什么？**
A：`-r` 覆盖已安装包（保留数据），`-d` 允许 versionCode 降低；两者可组合 `-r -d`。

**Q2. 为什么签名不一致不能覆盖？**
A：防止恶意应用冒充更新；PKMS 在 `verifySignatures`（`PackageManagerServiceUtils.java:510`）比较新旧签名，不一致直接失败。

**Q3. 降级会丢数据吗？**
A：`-r -d` 覆盖安装通常保留 `/data/data/<pkg>`；但如果新旧版本数据库 schema 不兼容，应用自己可能崩。卸载重装一定丢数据。

**Q4. `INSTALL_REQUEST_DOWNGRADE` 和 `INSTALL_ALLOW_DOWNGRADE` 有什么区别？**
A：前者是「请求降级」，还要系统/安装器确认；后者是「允许降级」，直接放行。普通 `pm install -d` 走请求降级路径，源码里两者都在 `PackageManager.java:1405/1518`。

**Q5. 静默安装需要什么权限？**
A：`android.permission.INSTALL_PACKAGES`，通常只给系统 App/应用商店；普通 App 只能弹用户确认。

**Q6. 更新失败会把原应用弄坏吗？**
A：正常覆盖安装是「先准备新包、再原子替换」，失败一般保留旧版本；但存储满、签名冲突等边界场景要实测。

**Q7. 多用户下更新的是哪个用户？**
A：默认当前用户；`pm install --user 10` 指定用户。系统 App 可用 `INSTALL_ALL_USERS`（`PackageManager.java:1388`）。

**Q8. 如何验证安装包签名？**
A：`apksigner verify --print-certs app.apk`；设备侧看 `dumpsys package <pkg> | grep signatures`。

**Q9. 为什么 `pm install` 比 `adb install` 更适合产线？**
A：`pm` 在设备内执行，可脚本化、可配合 root/系统权限；`adb install` 依赖主机与 adb 连接。

**Q10. 更新链路出问题先看哪里？**
A：先看 `logcat -s PackageInstaller PackageManager InstallPackageHelper`，再看 `dumpsys package installer` 的会话状态，最后看 `/data/system/packages.xml` 是否更新。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `PackageInfo.versionCode` | `frameworks/base/core/java/android/content/pm/PackageInfo.java` | 51 |
| `PackageInfo.versionName` | 同上 | 96 |
| `INSTALL_REPLACE_EXISTING` | `frameworks/base/core/java/android/content/pm/PackageManager.java` | 1356 |
| `INSTALL_REQUEST_DOWNGRADE` | 同上 | 1405 |
| `INSTALL_ENABLE_ROLLBACK` | 同上 | 1502 |
| `INSTALL_ALLOW_DOWNGRADE` | 同上 | 1518 |
| `PackageInstallerService.createSession` | `.../pm/PackageInstallerService.java` | 598 |
| `PackageInstallerSession.commit` | `.../pm/PackageInstallerSession.java` | 1639 |
| `streamValidateAndCommit` | 同上 | 1829 |
| `InstallPackageHelper.installPackagesLI` | `.../pm/InstallPackageHelper.java` | 935 |
| `preparePackageLI` | 同上 | 1094 |
| `commitPackagesLocked` | 同上 | 1925 |
| `PackageManagerServiceUtils.verifySignatures` | `.../pm/PackageManagerServiceUtils.java` | 510 |
| `PackageInstaller.SessionParams.installFlags` | `frameworks/base/core/java/android/content/pm/PackageInstaller.java` | 1730 |
| `Session.openWrite` | 同上 | 1089 |
| `Session.commit` | 同上 | 1465 |
| `PackageManagerShellCommand.runInstall` | `.../pm/PackageManagerShellCommand.java` | 1407 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
