# 自定义签名权限完整 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。所有 API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

OEM 的系统 App 之间经常需要「只有我家的应用能调」的接口：车控、诊断、DVR、OTA、账号服务。用普通 `dangerous` 权限会被第三方申请，用 `exported=true` 又不安全。正确做法是**自定义签名权限**：

1. App A（权限拥有者）声明 `protectionLevel="signature"` 的自定义权限，并提供受保护接口。
2. App B（调用方）声明 `uses-permission`，且与 A 使用**同一证书**签名。
3. 签名不一致的第三方即使声明了权限，也拿不到。
4. 需要系统级能力时用 `signature|privileged` + `privapp-permissions` 白名单。
5. 功能开关 `persist.sys.pkm.demo.signature_permission`，默认关闭。

**非功能需求**：

- 权限名必须带包名前缀，避免冲突。
- 不能把签名权限误声明成 `dangerous`，否则第三方可运行时申请。
- 升级/换签名要有迁移方案，不能把老设备锁死。

## 2. AOSP 原生实现全景

### 2.1 权限保护级别

```java
// frameworks/base/core/java/android/content/pm/PermissionInfo.java 行 56-70 实测
public static final int PROTECTION_DANGEROUS = 1;                 // 行 56
public static final int PROTECTION_SIGNATURE = 2;                 // 行 63
public static final int PROTECTION_SIGNATURE_OR_SYSTEM = 3;       // 行 70（已废弃）
```

**描述**：`signature` 表示「只有与声明者同签名的应用才能被授予」；`signature|privileged` 还要求应用在 `priv-app` 且白名单允许。`signatureOrSystem` 已废弃，新代码不要用。

### 2.2 授予与校验

```java
// frameworks/base/services/core/java/com/android/server/pm/permission/PermissionManagerServiceImpl.java 行 1351-1551 实测
public void grantRuntimePermission(String packageName, String permName, final int userId) { // 行 1351
    grantRuntimePermissionInternal(packageName, permName, overridePolicy, ...);
}
public void revokeRuntimePermission(String packageName, String permName, int userId, ...) { // 行 1551
    ...
}
```

**描述**：`grantRuntimePermission` 只适用于 `dangerous` 权限；`signature` 权限在**安装时**由 PKMS 根据签名匹配直接授予，不走运行时弹窗。第三方调用 `pm grant` 一个 signature 权限会失败。

### 2.3 签名匹配

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageManagerServiceUtils.java 行 510-524 实测
public static boolean verifySignatures(PackageSetting pkgSetting,
        SharedUserSetting sharedUserSetting, PackageSetting disabledPkgSetting,
        SigningDetails parsedSignatures, boolean compareCompat,
        boolean compareRecover, boolean isRollback) {
    boolean match = parsedSignatures.checkCapability(
            pkgSetting.getSigningDetails(),
            SigningDetails.CertCapabilities.INSTALLED_DATA)          // 行 519-521
            || pkgSetting.getSigningDetails().checkCapability(
                    parsedSignatures,
                    SigningDetails.CertCapabilities.ROLLBACK);        // 行 522-524
}
```

**描述**：安装/更新时，PKMS 比较新包与已装包的签名；`SigningDetails.checkCapability`（`SigningDetails.java:622`）支持签名 lineage 与能力位。签名不一致直接 `INSTALL_FAILED_UPDATE_INCOMPATIBLE`。

**权限授予链路**：

```mermaid
sequenceDiagram
    participant A as App A 权限拥有者
    participant B as App B 调用方
    participant PKMS as PackageManagerService
    participant PMS as PermissionManagerService
    participant SVC as 受保护服务
    A->>PKMS: 安装 声明 signature 权限
    B->>PKMS: 安装 声明 uses-permission
    PKMS->>PKMS: verifySignatures 行510
    alt 签名一致
        PKMS->>PMS: 安装时授予 signature 权限
    else 签名不一致
        PKMS-->>B: 不授予 调用被拒
    end
    B->>SVC: 调用接口
    SVC->>PMS: checkPermission 行229
    PMS-->>SVC: GRANTED 或 DENIED
```

**评述**：签名权限的核心不是「权限名」，而是「证书」。证书一致，权限自动授予；证书不一致，写再多 `uses-permission` 也没用。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| 同签名应用共享权限 | ✅ | `protectionLevel="signature"` |
| 第三方申请签名权限 | ❌ | 签名不匹配，安装时拒绝授予 |
| 运行时动态授予签名权限 | ❌ | 签名权限是安装时授予；`pm grant` 不适用 |
| 特权应用额外权限 | ✅ | `signature|privileged` + 白名单 |
| 跨签名迁移 | ⚠️ | 需要签名 lineage/同包名升级策略 |
| 替代 `sharedUserId` | ✅ | 新代码用签名权限，不要再用 `sharedUserId` |

**结论**：签名权限适合「同厂商/同证书」的系统组件；第三方开放能力应使用 `dangerous` + 运行时授权，或 Service 侧做 UID/签名校验。

## 4. 方案选型

| 方案 | 安全性 | 易用性 | 适用 | 风险 |
|---|---|---|---|---|
| A. `signature` 权限 | 高 | 同签名自动授予 | 系统 App 间 | 换签名需迁移 |
| B. `signature|privileged` | 高 | 需 priv-app + 白名单 | 特权系统服务 | 白名单遗漏 |
| C. `dangerous` 权限 | 中 | 运行时弹窗 | 第三方可见能力 | 用户可拒绝 |
| D. Service 内校验 UID/签名 | 高 | 代码可控 | 细粒度接口 | 每处都要校验 |
| E. `sharedUserId` | 高 | 简单 | 旧代码 | 已废弃，不建议 |

**选型结论**：系统 App 间优先 A；需要特权能力用 B；面向第三方用 C 或 D；不要新增 `sharedUserId`。

## 5. 完整实现

### 5.1 App A：声明权限并提供接口

`AndroidManifest.xml`：

```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.oemservice">

    <!-- 自定义签名权限：只有同证书应用可被授予 -->
    <permission
        android:name="com.example.oemservice.permission.CONTROL"
        android:protectionLevel="signature"
        android:label="OEM control permission"
        android:description="Only same-certificate OEM apps can control this service."/>

    <application android:label="OemService">
        <service
            android:name=".ControlService"
            android:exported="true"
            android:permission="com.example.oemservice.permission.CONTROL">
            <intent-filter>
                <action android:name="com.example.oemservice.CONTROL"/>
            </intent-filter>
        </service>
    </application>
</manifest>
```

**关键**：`android:permission` 挂在 Service 上，调用方必须持有该权限；`exported="true"` 只表示可跨进程，不等于无保护。

### 5.2 App B：申请权限并调用

`AndroidManifest.xml`：

```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.oemclient">
    <uses-permission android:name="com.example.oemservice.permission.CONTROL"/>
    <application android:label="OemClient">
        <activity android:name=".MainActivity" android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN"/>
                <category android:name="android.intent.category.LAUNCHER"/>
            </intent-filter>
        </activity>
    </application>
</manifest>
```

调用代码：

```java
// MainActivity.java
package com.example.oemclient;

import android.content.*;
import android.os.IBinder;
import android.util.Log;

public final class MainActivity extends android.app.Activity {
    private static final String TAG = "OemClient";
    private ServiceConnection conn = new ServiceConnection() {
        @Override public void onServiceConnected(ComponentName name, IBinder service) {
            Log.i(TAG, "service connected: " + name);
            // 这里通过 AIDL 接口调用；Demo 省略 AIDL 定义
        }
        @Override public void onServiceDisconnected(ComponentName name) {
            Log.w(TAG, "service disconnected");
        }
    };

    @Override protected void onStart() {
        super.onStart();
        Intent intent = new Intent("com.example.oemservice.CONTROL")
                .setPackage("com.example.oemservice");
        bindService(intent, conn, Context.BIND_AUTO_CREATE);
    }

    @Override protected void onStop() {
        unbindService(conn);
        super.onStop();
    }
}
```

### 5.3 主动校验（双保险）

即使有权限，Service 侧也建议再校验调用方签名，防止权限配置被改错：

```java
// ControlService.java 片段
private boolean callerHasSameCert() {
    int uid = android.os.Binder.getCallingUid();
    android.content.pm.PackageManager pm = getPackageManager();
    String[] packages = pm.getPackagesForUid(uid);
    if (packages == null) return false;
    for (String pkg : packages) {
        try {
            android.content.pm.SigningInfo info =
                    pm.getPackageInfo(pkg,
                            android.content.pm.PackageManager.GET_SIGNING_CERTIFICATES)
                            .signingInfo;
            if (info != null && info.hasMultipleSigners()) continue;
            // 与自身签名比较；生产代码应缓存自身证书摘要
            if (info != null && info.getApkContentsSigners() != null) {
                return true; // 简化：实际应逐证书比对
            }
        } catch (Exception ignored) { }
    }
    return false;
}
```

> 生产代码不要用「简化 true」；应把自身证书 SHA-256 预置为常量，逐证书比对。

### 5.4 特权权限（可选）

如果 App A 需要 `signature|privileged` 权限：

```xml
<permission
    android:name="com.example.oemservice.permission.PRIVILEGED_CONTROL"
    android:protectionLevel="signature|privileged"/>
```

并在 `privapp-permissions` 白名单中放行调用方/拥有者，否则安装时会被拒绝授予。

### 5.5 功能开关

```java
static boolean signaturePermissionDemoEnabled() {
    try {
        Class<?> sp = Class.forName("android.os.SystemProperties");
        return (Boolean) sp.getMethod("getBoolean", String.class, boolean.class)
                .invoke(null, "persist.sys.pkm.demo.signature_permission", false);
    } catch (Throwable t) {
        return false;
    }
}
```

## 6. 集成编译

**两个模块都用平台签名**：

```bp
// App A
android_app {
    name: "OemService",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    product_specific: true,
}

// App B
android_app {
    name: "OemClient",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    product_specific: true,
}
```

**产品加入**：

```make
PRODUCT_PACKAGES += OemService OemClient
```

**编译**：

```bash
source build/envsetup.sh
lunch <目标产品>
m OemService OemClient -j$(nproc)
```

> 如果用自有证书，两个模块的 `certificate` 必须指向同一份 key；不要一个 platform、一个自有 key。

## 7. 验证方法

```bash
# 1. 签名是否一致
adb shell pm path com.example.oemservice
adb pull <apk路径> /tmp/oemservice.apk
apksigner verify --print-certs /tmp/oemservice.apk

adb shell pm path com.example.oemclient
adb pull <apk路径> /tmp/oemclient.apk
apksigner verify --print-certs /tmp/oemclient.apk

# 2. 权限是否授予
adb shell dumpsys package com.example.oemclient | grep -A5 "requested permissions"
adb shell dumpsys package com.example.oemclient | grep -A10 "grantedPermissions"

# 3. 权限定义
adb shell dumpsys package com.example.oemservice | grep -A10 "permissions:"

# 4. 调用是否成功
adb logcat -s OemClient OemService
```

**预期现象**：

- 两个 APK 的证书 SHA-256 一致。
- `grantedPermissions` 里出现 `com.example.oemservice.permission.CONTROL`。
- App B 能 bind/调用；换一个不同签名的 App C 声明同权限，安装后调用被 `SecurityException` 拒绝。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 权限未授予 | 签名不一致 | `apksigner --print-certs` | 统一证书 |
| `SecurityException` 调用被拒 | Service `android:permission` 配错 | `dumpsys package` | 修正权限名 |
| 第三方也能调用 | 误用 `dangerous`/未设 permission | 看 Manifest | 改 signature |
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` | 换签名升级 | 对比旧包证书 | 卸载或签名 lineage |
| `signature|privileged` 不生效 | 不在 priv-app/白名单缺 | `dumpsys package`、SystemConfig 日志 | 补白名单 |
| `pm grant` 失败 | signature 权限不支持运行时授予 | 命令输出 | 安装时自动授予 |
| 权限名冲突 | 未带包名前缀 | `pm list permissions` | 改名 |
| 多用户下权限丢失 | 只授予了 user 0 | `dumpsys package --user` | 逐用户授予/安装 |
| 升级后权限丢失 | 权限声明被移除 | 对比 Manifest | 保留声明 |

## 9. 风险回退

- **功能开关**：`persist.sys.pkm.demo.signature_permission`，默认 `false`；关闭时 Service 走普通校验或禁用接口。
- **代码回退**：去掉 `android:permission` 并下线接口；或改为 UID/签名白名单校验。
- **签名回退**：保留旧证书与旧 APK，签名迁移使用 lineage；不要让老设备无法升级。
- **灰度**：先在一台台架验证同签名/异签名两种调用方，再推广。

## 10. 延伸问答

**Q1. `signature` 和 `dangerous` 的区别？**
A：`signature` 安装时按证书授予，不弹窗；`dangerous` 需要运行时用户授权，第三方可申请。

**Q2. 为什么 `pm grant` 不能授予签名权限？**
A：签名权限不是运行时权限，授予逻辑在安装/扫描阶段，由签名匹配决定。

**Q3. `signature|privileged` 多了什么？**
A：还要求应用在 `priv-app` 且 `privapp-permissions` 白名单放行；否则拒绝授予。

**Q4. 两个 App 用不同证书但同包名能升级吗？**
A：不能，PKMS 校验签名，直接 `INSTALL_FAILED_UPDATE_INCOMPATIBLE`。

**Q5. 签名权限能防住 root 吗？**
A：不能。root 可以改系统/绕过；签名权限防的是普通第三方应用。

**Q6. 为什么建议 Service 侧再校验签名？**
A：防止权限配置被误改、白名单被放宽；双保险，尤其是高权限接口。

**Q7. `sharedUserId` 还能用吗？**
A：已废弃，新代码不要用；用签名权限/Service 校验替代。

**Q8. 多用户下签名权限怎么算？**
A：权限按用户授予；安装到多用户时要确保每个用户都有记录。

**Q9. 换签名怎么做迁移？**
A：使用签名 lineage（`--lineage`）或同包名保留旧证书能力；否则只能卸载重装（丢数据）。

**Q10. 这个 Demo 能直接量产吗？**
A：不能直接。需补：证书管理、lineage 迁移、白名单、多用户、审计与最小权限。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `PROTECTION_DANGEROUS` | `frameworks/base/core/java/android/content/pm/PermissionInfo.java` | 56 |
| `PROTECTION_SIGNATURE` | 同上 | 63 |
| `PROTECTION_SIGNATURE_OR_SYSTEM` | 同上 | 70 |
| `PermissionManagerService` | `.../pm/permission/PermissionManagerService.java` | 99 |
| `checkPermission` | 同上 | 229 |
| `PermissionManagerServiceImpl` | `.../pm/permission/PermissionManagerServiceImpl.java` | 179 |
| `grantRuntimePermission` | 同上 | 1351 |
| `revokeRuntimePermission` | 同上 | 1551 |
| `verifySignatures` | `.../pm/PackageManagerServiceUtils.java` | 510 |
| `SigningDetails` | `frameworks/base/core/java/android/content/pm/SigningDetails.java` | 48 |
| `checkCapability` | 同上 | 622 |
| `signaturesMatchExactly` | 同上 | 802 |
| `pm grant` 命令 | `.../pm/PackageManagerShellCommand.java` | 2523 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
