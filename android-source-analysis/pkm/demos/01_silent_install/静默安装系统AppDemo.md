# 静默安装系统 App 完整 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。所有 API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

车机、TV、工业设备常常需要**在用户无感知的情况下安装/覆盖系统 App**：OTA 后补装、售后配置包、项目定制模块、Demo 授权包。用户看到的是「重启后多了一个应用」，而不是安装向导。

**功能需求**：

1. 系统签名/root 环境下，静默安装指定 APK，支持覆盖安装与降级。
2. 安装过程可观测：成功/失败/待用户确认三种状态都能拿到。
3. 安装失败不能把设备搞成「旧版被删、新版没装上」的半残状态。
4. 支持指定用户（车机多用户/座舱多账户）。
5. 功能开关 `persist.sys.pkm.demo.silent_install`，默认关闭。

**非功能需求**：

- 单个 50MB APK 安装耗时可控（C 平台定制中端 SoC 目标 < 10s）。
- 安装期间不阻塞系统启动关键路径；失败要能回退。
- 不引入「任意第三方 APK 静默安装」的安全后门。

## 2. AOSP 原生实现全景

Android 的安装入口有两条：**Shell 的 `pm install`** 和 **`PackageInstaller` 会话 API**。两者最终都落到 `PackageInstallerSession` → `InstallPackageHelper`。

### 2.1 客户端：PackageInstaller 会话

```java
// frameworks/base/core/java/android/content/pm/PackageInstaller.java 行 504-1465 实测
public int createSession(@NonNull SessionParams params) throws IOException { ... } // 行 504
public @NonNull Session openSession(int sessionId) throws IOException { ... }        // 行 525
public static class SessionParams implements Parcelable { ... }                     // 行 1661
public static class Session implements Closeable {                                  // 行 1017
    public @NonNull OutputStream openWrite(@NonNull String name,                     // 行 1089
            long offsetBytes, long lengthBytes) { ... }
    public void commit(@NonNull IntentSender statusReceiver) { ... }                 // 行 1465
}
```

**描述**：App 先 `createSession` 拿到 sessionId，再 `openSession` 打开会话，把 APK 字节写进 `openWrite("base.apk", 0, length)`，最后 `commit(statusReceiver)` 把「提交」这个动作交给系统。`statusReceiver` 是一个 `PendingIntent`，系统通过它回调安装结果。

### 2.2 服务端：PackageInstallerService

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageInstallerService.java 行 598-948 实测
public int createSession(SessionParams params, String installerPackageName, ...) { ... } // 行 598
public void abandonSession(int sessionId) { ... }                                        // 行 937
public IPackageInstallerSession openSession(int sessionId) { ... }                       // 行 948
```

**描述**：`PackageInstallerService` 是 `IPackageInstaller` 的 Binder 实现，负责 session 的创建、权限校验、跨用户检查与生命周期管理。它本身不解析 APK，只把 session 交给 `PackageInstallerSession`。

### 2.3 提交：PackageInstallerSession

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageInstallerSession.java 行 1639-1829 实测
public void commit(@NonNull IntentSender statusReceiver, boolean forTransfer) { ... } // 行 1639
private boolean streamValidateAndCommit() throws PackageManagerException { ... }      // 行 1829
```

**描述**：`commit` 先做参数/权限/空间校验，再根据是否 staged 决定同步还是异步提交；`streamValidateAndCommit` 负责校验 APK 流、写入 staging 目录、调用安装。

### 2.4 安装：InstallPackageHelper

```java
// frameworks/base/services/core/java/com/android/server/pm/InstallPackageHelper.java 行 935-1925 实测
private void installPackagesLI(List<InstallRequest> requests) { ... }   // 行 935
private PrepareResult preparePackageLI(InstallArgs args, ...) { ... }   // 行 1094
private void commitPackagesLocked(final CommitRequest request) { ... }  // 行 1925
```

**描述**：`installPackagesLI` 分两阶段——**prepare**（解析、签名校验、ABI、路径规划）与 **commit**（写 Settings、创建 /data/app 目录、通知 installd）。prepare 失败不会动旧包；commit 阶段才真正替换。这是「失败不半残」的关键。

**完整链路**：

```mermaid
sequenceDiagram
    participant APP as 安装方 App 或 Shell
    participant PIS as PackageInstallerService
    participant SESS as PackageInstallerSession
    participant IPH as InstallPackageHelper
    participant PKMS as PackageManagerService
    participant INST as installd
    APP->>PIS: createSession 行598
    APP->>PIS: openSession 行948
    APP->>SESS: openWrite 写 APK 行1089
    APP->>SESS: commit 行1465
    SESS->>SESS: streamValidateAndCommit 行1829
    SESS->>IPH: installPackagesLI 行935
    IPH->>IPH: preparePackageLI 行1094
    IPH->>PKMS: commitPackagesLocked 行1925
    PKMS->>INST: 创建 /data/app 与 dexopt
    INST-->>APP: PendingIntent 回执
```

**评述**：静默安装不是「绕过 PKMS」，而是「用系统签名拿到 `INSTALL_PACKAGES`，让 PKMS 按正常流程安装，只是不弹 UI」。任何试图直接 `cp` APK 到 `/data/app` 的做法都会绕过 Settings/签名/ dexopt，属于不可交付方案。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| 普通 App 静默安装 | ❌ | 需要 `INSTALL_PACKAGES`（signature/privileged）或 root/shell |
| 系统 App 静默安装 | ✅ | platform 签名 + `INSTALL_PACKAGES`，或 shell `pm install` |
| 覆盖安装 | ✅ | `pm install -r` / `setInstallLocation` 等 |
| 降级安装 | ⚠️ | `pm install -d` 或 `INSTALL_ALLOW_DOWNGRADE`，生产环境慎用 |
| 指定用户 | ✅ | `--user <id>` / `SessionParams.setInstallUser`? 需按版本确认 |
| 安装结果回执 | ✅ | `PendingIntent` + `EXTRA_STATUS` |
| 绕过签名校验 | ❌ | PKMS 强制校验；不要尝试 |
| 安装到 /system | ❌ | 运行时只能装到 /data；系统分区靠预置/OTA |

**结论**：静默安装的合法路径只有「特权 + 正常安装 API」；`pm install` 适合调试与产线，`PackageInstaller` 适合系统服务集成。

## 4. 方案选型

| 方案 | 原理 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. `pm install -r` | Shell 调 PKMS | 简单、可脚本化 | 需要 root/shell，无精细回执 | 产线、调试、售后工具 |
| B. PackageInstaller 会话 | 系统 App 持 `INSTALL_PACKAGES` | 有回执、可指定用户、可集成 | 代码量较大、权限要求高 | 系统服务、OTA 补装 |
| C. 预置到系统分区 | 编译期 `PRODUCT_PACKAGES` | 最稳、可随 OTA | 不能运行时装卸 | 首发应用（见 Demo 02） |
| D. 直接写 /data/app | 绕过 PKMS | 看似快 | 破坏 Settings/签名/dexopt，必崩 | **禁止** |

**选型结论**：调试/产线用 A；系统服务内集成用 B；首发应用用 C；D 不要碰。

## 5. 完整实现

### 5.1 方案 A：Shell 脚本

```bash
#!/system/bin/sh
# silent_install.sh — 仅在 eng/userdebug 或已 root 的台架使用
set -e
APK="$1"
USER_ID="${2:-0}"

if [ ! -f "$APK" ]; then
    echo "apk not found: $APK" >&2
    exit 1
fi

# -r 覆盖；-d 允许降级；--user 指定用户
pm install -r -d --user "$USER_ID" "$APK"
echo "install result: $?"
```

**注意**：`pm install` 在 user 构建上可能返回 `INSTALL_FAILED_USER_RESTRICTED`，需要 `settings put global verifier_verify_adb_installs 0` 或系统签名；不要在生产设备上默认放开。

### 5.2 方案 B：系统 App 的 PackageInstaller 封装

```java
// SilentInstaller.java
package com.example.silentinstaller;

import android.app.PendingIntent;
import android.content.*;
import android.content.pm.PackageInstaller;
import android.os.Build;
import android.util.Log;
import java.io.*;

public final class SilentInstaller {
    private static final String TAG = "SilentInstaller";
    public static final String ACTION_STATUS = "com.example.silentinstaller.INSTALL_STATUS";

    private final Context context;
    private final PackageInstaller installer;

    public SilentInstaller(Context context) {
        this.context = context.getApplicationContext();
        this.installer = context.getPackageManager().getPackageInstaller();
    }

    /** 静默安装/覆盖安装；返回 sessionId，结果通过 ACTION_STATUS 广播回传。 */
    public int install(File apk, String packageName, int userId) throws IOException {
        PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(
                PackageInstaller.SessionParams.MODE_FULL_INSTALL);   // 行 1670
        params.setAppPackageName(packageName);                       // 行 1921
        params.setInstallLocation(android.content.pm.PackageInfo.INSTALL_LOCATION_AUTO);

        int sessionId = installer.createSession(params);             // 行 504
        try (PackageInstaller.Session session = installer.openSession(sessionId)) { // 行 525
            try (InputStream in = new FileInputStream(apk);
                 OutputStream out = session.openWrite("base.apk", 0, apk.length())) { // 行 1089
                byte[] buf = new byte[64 * 1024];
                int n;
                while ((n = in.read(buf)) > 0) {
                    out.write(buf, 0, n);
                }
                session.fsync(out);
            }
            Intent status = new Intent(ACTION_STATUS).setPackage(context.getPackageName());
            int flags = PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= 31) {
                flags |= PendingIntent.FLAG_MUTABLE;
            }
            PendingIntent pending = PendingIntent.getBroadcast(
                    context, sessionId, status, flags);
            session.commit(pending.getIntentSender());                // 行 1465
        } catch (Throwable t) {
            installer.abandonSession(sessionId);                      // 服务端行 937
            throw t;
        }
        return sessionId;
    }
}
```

### 5.3 结果回执

```java
// InstallResultReceiver.java
package com.example.silentinstaller;

import android.content.*;
import android.content.pm.PackageInstaller;
import android.util.Log;

public final class InstallResultReceiver extends BroadcastReceiver {
    private static final String TAG = "InstallResult";

    @Override public void onReceive(Context context, Intent intent) {
        int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS,
                PackageInstaller.STATUS_FAILURE);
        String message = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE);
        int sessionId = intent.getIntExtra(PackageInstaller.EXTRA_SESSION_ID, -1);
        switch (status) {
            case PackageInstaller.STATUS_SUCCESS:
                Log.i(TAG, "success session=" + sessionId);
                break;
            case PackageInstaller.STATUS_PENDING_USER_ACTION:
                // 系统要求用户确认；静默场景应视为失败并记录
                Log.w(TAG, "pending user action session=" + sessionId);
                break;
            default:
                Log.e(TAG, "failed status=" + status + " msg=" + message);
                break;
        }
    }
}
```

### 5.4 权限与开关

`AndroidManifest.xml`：

```xml
<uses-permission android:name="android.permission.INSTALL_PACKAGES"/>
<uses-permission android:name="android.permission.DELETE_PACKAGES"/>
<application ...>
    <receiver android:name=".InstallResultReceiver"
        android:exported="false">
        <intent-filter>
            <action android:name="com.example.silentinstaller.INSTALL_STATUS"/>
        </intent-filter>
    </receiver>
</application>
```

功能开关（系统 App 可用 `SystemProperties`；普通 App 改 `Settings.Global`）：

```java
static boolean enabled() {
    try {
        Class<?> sp = Class.forName("android.os.SystemProperties");
        return (Boolean) sp.getMethod("getBoolean", String.class, boolean.class)
                .invoke(null, "persist.sys.pkm.demo.silent_install", false);
    } catch (Throwable t) {
        return false;
    }
}
```

`property_contexts`：

```text
persist.sys.pkm.demo.silent_install u:object_r:system_prop:s0 exact bool
```

## 6. 集成编译

**系统 App（源码树内）**：

```bp
android_app {
    name: "SilentInstaller",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    product_specific: true,
}
```

**加入产品**：

```make
PRODUCT_PACKAGES += SilentInstaller
# device/mediatek/vendor/common/device.mk:53 是同类写法示例
```

**priv-app 权限白名单**（若声明了 `signature|privileged` 权限）：

```xml
<!-- /system/etc/permissions/privapp-permissions-silentinstaller.xml -->
<permissions>
    <privapp-permissions package="com.example.silentinstaller">
        <permission name="android.permission.INSTALL_PACKAGES"/>
        <permission name="android.permission.DELETE_PACKAGES"/>
    </privapp-permissions>
</permissions>
```

**编译**：

```bash
source build/envsetup.sh
lunch <目标产品>
m SilentInstaller -j$(nproc)
```

## 7. 验证方法

```bash
# 1. 确认权限与签名
adb shell dumpsys package com.example.silentinstaller | grep -E "grantedPermissions|signatures"

# 2. 触发安装（示例：App 内调用或 shell）
adb shell am broadcast -a com.example.silentinstaller.TRIGGER \
    --es apk /data/local/tmp/demo.apk --es pkg com.example.demo

# 3. 看结果
adb logcat -s SilentInstaller InstallResult PackageInstaller PackageManager

# 4. 确认包与路径
adb shell pm path com.example.demo
adb shell dumpsys package com.example.demo | grep -E "versionCode|firstInstallTime|lastUpdateTime"

# 5. 覆盖/降级
adb shell pm install -r -d --user 0 /data/local/tmp/demo_old.apk
```

**预期现象**：

- 成功时 logcat 出现 `success session=`，`pm path` 指向 `/data/app/...`。
- 覆盖安装后 `lastUpdateTime` 变化，`versionCode` 更新。
- 降级安装只有在 `-d` 或 `INSTALL_ALLOW_DOWNGRADE` 下成功。
- 失败时 `status=` 与 `msg=` 能对应到排错表。

## 8. 排错表

| 现象/错误码 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| `INSTALL_FAILED_INVALID_APK` | APK 损坏/签名块异常 | `apksigner verify`、`unzip -t` | 重新出包 |
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` | 签名与已装版本不一致 | `dumpsys package` 看 signatures | 卸载旧版或统一签名 |
| `INSTALL_FAILED_VERSION_DOWNGRADE` | 版本号更低 | 看 versionCode | 加 `-d` 或升版本号 |
| `INSTALL_FAILED_INSUFFICIENT_STORAGE` | /data 空间不足 | `df -h /data` | 清理或扩容 |
| `INSTALL_FAILED_USER_RESTRICTED` | 用户限制/非特权 | `dumpsys package`、构建类型 | 系统签名或关闭限制 |
| `STATUS_PENDING_USER_ACTION` | 系统要求确认 | 是否 user 构建、是否特权 | 改用系统签名/预置 |
| `SecurityException: INSTALL_PACKAGES` | 权限未授予 | `dumpsys package` grantedPermissions | 加 privapp 白名单/平台签名 |
| session 一直无回执 | PendingIntent 包名/flag 错 | logcat `PackageInstaller` | 用显式包名 + FLAG_MUTABLE |
| 安装后 App 闪退 | ABI/依赖缺失 | `pm path`、`logcat` `dlopen` | 打包正确 ABI |
| 安装后无 launcher 图标 | 无 MAIN/LAUNCHER | `dumpsys package` activities | 补 intent-filter |

## 9. 风险回退

- **功能开关**：`persist.sys.pkm.demo.silent_install`，默认 `false`；关闭时安装入口直接返回。
- **代码回退**：删除 `SilentInstaller` 调用点，保留系统预置方案。
- **安装回退**：
  - 保留上一版 APK 与 versionCode，失败时用 `pm install -r -d` 回装旧版；
  - 关键模块采用 A/B 或双包名切换，避免单包升级失败导致功能不可用；
  - 生产环境禁止 `-d` 长期开启。
- **灰度**：先在台架跑 50 次覆盖/降级/断电中断，再按项目开关灰度。

## 10. 延伸问答

**Q1. 静默安装需要什么权限？**
A：`android.permission.INSTALL_PACKAGES`（signature/privileged），或 root/shell 调 `pm install`。

**Q2. 为什么不能直接 cp APK 到 /data/app？**
A：会绕过 Settings、签名校验、dexopt、SELinux 上下文，PKMS 不认，重启后包消失或系统异常。

**Q3. PackageInstaller 与 pm install 的关系？**
A：`pm install` 是 Shell 命令，最终也走 `PackageInstallerService`/`PackageInstallerSession`；两者是同一底层链路的不同入口。

**Q4. 安装失败会不会把旧版删掉？**
A：prepare 阶段失败不会动旧包；commit 阶段才替换。但断电/存储满仍可能造成异常，需保留旧 APK 回装。

**Q5. 如何指定安装到某个用户？**
A：Shell 用 `--user <id>`；API 用 `SessionParams` 的用户字段（不同版本字段名可能不同，需按基线确认）。

**Q6. 为什么回执是 PendingIntent？**
A：安装可能跨进程、跨重启；PendingIntent 让系统在结果产生时回调安装方，不依赖长连接。

**Q7. 降级安装为什么危险？**
A：旧版可能缺少新数据迁移逻辑，导致数据库/配置不兼容；只在明确回滚场景用 `-d`。

**Q8. 如何判断 APK 签名是否被篡改？**
A：`apksigner verify --print-certs`；PKMS 侧由 `PackageManagerServiceUtils.verifySignatures`（行 510）校验。

**Q9. 安装后 dexopt 什么时候做？**
A：安装/OTA 后由 `DexOptHelper`/`installd` 按 compiler filter 执行，见 PKMS dexopt 专题。

**Q10. 这个 Demo 能直接量产吗？**
A：不能。需补：权限白名单、失败回滚、断电测试、用户构建限制、审计日志、安装包来源校验。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `PackageInstaller.createSession` | `frameworks/base/core/java/android/content/pm/PackageInstaller.java` | 504 |
| `PackageInstaller.openSession` | 同上 | 525 |
| `Session.openWrite` | 同上 | 1089 |
| `Session.commit` | 同上 | 1465 |
| `SessionParams` | 同上 | 1661 |
| `MODE_FULL_INSTALL` | 同上 | 1670 |
| `setAppPackageName` | 同上 | 1921 |
| `PackageInstallerService.createSession` | `.../pm/PackageInstallerService.java` | 598 |
| `abandonSession` | 同上 | 937 |
| `openSession` | 同上 | 948 |
| `PackageInstallerSession.commit` | `.../pm/PackageInstallerSession.java` | 1639 |
| `streamValidateAndCommit` | 同上 | 1829 |
| `InstallPackageHelper.installPackagesLI` | `.../pm/InstallPackageHelper.java` | 935 |
| `preparePackageLI` | 同上 | 1094 |
| `commitPackagesLocked` | 同上 | 1925 |
| `ScanPackageUtils.scanPackageOnlyLI` | `.../pm/ScanPackageUtils.java` | 117 |
| `PackageManagerShellCommand.runInstall` | `.../pm/PackageManagerShellCommand.java` | 1407 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
