# 开机预置应用完整 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。所有路径与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

车机/TV/工业设备的首发应用、系统 UI 组件、项目定制服务，通常**不能靠运行时安装**，必须在镜像里预置，开机后由 PackageManagerService 扫描出来。典型需求：

1. 把 OEM App 预置到 `/system`、`/system_ext`、`/vendor` 或 `/product` 分区。
2. 需要系统权限的应用放到 `priv-app`，并配置 `privapp-permissions` 白名单。
3. 预置应用不可被普通用户卸载（或只能 `pm disable-user`）。
4. OTA 升级后预置应用保留、版本可更新。
5. 功能开关 `persist.sys.pkm.demo.preinstall`，默认关闭（用于演示关闭后的行为差异）。

**非功能需求**：

- 不破坏 `system` 分区签名与 AVB。
- 不把第三方可卸载应用误放进 `priv-app`。
- 首次开机扫描时间可控，不因预置 App 过多导致开机超时。

## 2. AOSP 原生实现全景

预置应用不是「安装」，而是**编译期放进分区 + 开机扫描**。

### 2.1 编译期：Android.bp / PRODUCT_PACKAGES

```bp
// frameworks/base/packages/SystemUI/Android.bp 行 284-299 实测（示例字段）
android_app {
    name: "SystemUI",                 // 行 285
    platform_apis: true,              // 行 295
    system_ext_specific: true,        // 行 296
    certificate: "platform",          // 行 297
    privileged: true,                 // 行 298
}
```

**描述**：`android_app` 模块通过 `certificate` 指定签名，`privileged: true` 决定是否进 `priv-app`，`system_ext_specific`/`vendor`/`product_specific` 决定分区。模块名加入 `PRODUCT_PACKAGES` 后，编译系统会把 APK 放到对应分区。

```make
# 写法示例（device/mediatek/vendor/common/device.mk:53 同类）
PRODUCT_PACKAGES += MyOemApp
```

### 2.2 开机扫描：InitAppsHelper

```java
// frameworks/base/services/core/java/com/android/server/pm/InitAppsHelper.java 行 189-396 实测
public OverlayConfig initSystemApps(PackageParser2 packageParser, ...) { ... } // 行 189
public void initNonSystemApps(PackageParser2 packageParser, ...) { ... }       // 行 250
public void scanDirTracedLI(File scanDir, List<File> frameworkSplits, ...) {  // 行 396
    ...
}
```

**描述**：PKMS 构造完成后，`InitAppsHelper.initSystemApps` 按分区扫描 `framework`、`priv-app`、`app`、`overlay` 目录；`initNonSystemApps` 扫描 `/data/app`。每个目录调用 `scanDirTracedLI`，内部再走 `ScanPackageUtils.scanPackageOnlyLI`（行 117）。

### 2.3 扫描标志

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java 行 381-393 实测
static final int SCAN_INITIAL = 1 << 9;                 // 行 381
static final int SCAN_FIRST_BOOT_OR_UPGRADE = 1 << 12;  // 行 384
public static final int SCAN_AS_SYSTEM = 1 << 16;       // 行 388
public static final int SCAN_AS_PRIVILEGED = 1 << 17;   // 行 389
static final int SCAN_AS_SYSTEM_EXT = 1 << 21;          // 行 393
```

**描述**：扫描标志决定包的「身份」：是否系统应用、是否特权、是否首次开机。`SCAN_AS_PRIVILEGED` 只给 `priv-app`；`SCAN_AS_SYSTEM` 影响 `ApplicationInfo.FLAG_SYSTEM`。

### 2.4 权限白名单：SystemConfig

```java
// frameworks/base/core/java/com/android/server/SystemConfig.java 行 585-653 实测
public SystemConfig(boolean readPermissions) {              // 行 585
    if (readPermissions) {
        readPermissions(parser, Environment.buildPath(      // 行 609
                Environment.getRootDirectory(), "etc", "permissions"), true);
        // /vendor/etc/permissions、/product/etc/permissions、/system_ext/etc/permissions ...
    }
}
public ArrayMap<String, PermissionEntry> getPermissions() { ... } // 行 393
```

**描述**：`SystemConfig` 在 PKMS 启动早期读取各分区 `etc/permissions` 下的 XML，包括 `privapp-permissions-*.xml`（解析入口行 1230/1260）。没有白名单的特权权限会被拒绝，甚至导致开机告警。

**全链路**：

```mermaid
graph LR
    BUILD["Android.bp + PRODUCT_PACKAGES"]
    IMG["system/system_ext/vendor/product 分区"]
    INIT["InitAppsHelper.initSystemApps 行189"]
    SCAN["scanDirTracedLI 行396"]
    PARSE["ScanPackageUtils.scanPackageOnlyLI 行117"]
    PERM["SystemConfig 读 permissions XML 行585"]
    PKMS["PackageManagerService 注册包"]
    BUILD --> IMG --> INIT --> SCAN --> PARSE --> PKMS
    PERM --> PKMS
```

**评述**：预置应用「装没装上」不取决于安装 API，而取决于**分区目录 + 扫描标志 + 权限白名单**三件事。任何一件不对，包可能被扫描到但权限不生效，或直接不出现。

### 2.5 分区与扫描标志对照

| 分区 | 典型目录 | 扫描标志 | 能否 priv-app | 典型用途 |
|---|---|---|---|---|
| `system` | `/system/app`、`/system/priv-app` | `SCAN_AS_SYSTEM` / `SCAN_AS_PRIVILEGED` | ✅ | 核心系统 App |
| `system_ext` | `/system_ext/app`、`/system_ext/priv-app` | `SCAN_AS_SYSTEM_EXT` | ✅ | 可独立更新的系统组件 |
| `product` | `/product/app`、`/product/priv-app` | 产品分区标志 | ✅ | 项目定制 |
| `vendor` | `/vendor/app`、`/vendor/priv-app` | 厂商分区标志 | ⚠️ | 与硬件绑定 |
| `data` | `/data/app` | 无系统标志 | ❌ | 运行时安装 |

**描述**：分区不只是「放哪个目录」，它决定 `ApplicationInfo` 的 sourceDir、系统标志与可用的链接库范围。`vendor` 应用受 VNDK/命名空间限制，不能随意引用 system 私有库；`product` 应用适合项目差异，不应承载跨项目公共能力。

**常见误判**：把 APK `adb push` 到 `/system/app` 就以为「预置成功」。实际还要 `restorecon`、重启、让 PKMS 重新扫描；`adb push` 只适合 eng/userdebug 调试，量产必须整包。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| 编译期预置 | ✅ | 分区目录 + `PRODUCT_PACKAGES` |
| 运行时安装到 /system | ❌ | 系统分区只读；运行时只能装 /data |
| 预置应用可卸载 | ⚠️ | 系统应用默认不可卸载，可 `pm disable-user` |
| 预置特权权限 | ✅ | `priv-app` + `privapp-permissions` 白名单 |
| 预置应用随 OTA 更新 | ✅ | 同包名更高 versionCode 可覆盖 |
| 预置应用降级 | ⚠️ | 需要 `-d` 或系统签名，生产慎用 |
| 预置到 userdata | ❌ | 首次开机预装需额外机制，不属于标准预置 |

**结论**：预置是「编译/刷机」能力，不是「运行时安装」能力；调试时 `adb push` 到 `/system` 只适合 eng/userdebug。

## 4. 方案选型

| 方案 | 分区 | 签名 | 适用 | 风险 |
|---|---|---|---|---|
| A. `system/app` | system | platform/自有 | 核心系统 App | 改动 system 镜像 |
| B. `system/priv-app` | system | platform | 需要特权权限 | 白名单遗漏会拒绝权限 |
| C. `system_ext/app` | system_ext | platform | 可独立更新的系统组件 | 分区支持需确认 |
| D. `vendor/app` | vendor | 厂商 | 与硬件强相关 | 不能引用 system 私有 API |
| E. `product/app` | product | 厂商 | 项目定制 | 项目间隔离 |
| F. 运行时 `pm install` | data | 任意 | 售后补装 | 非预置，见 Demo 01 |

**选型结论**：核心系统 UI/服务放 `system` 或 `system_ext`；需要特权权限放 `priv-app`；与硬件绑定的放 `vendor`；项目差异放 `product`。

## 5. 完整实现

### 5.1 应用模块

```bp
// packages/apps/MyOemApp/Android.bp
android_app {
    name: "MyOemApp",
    srcs: ["src/**/*.java"],
    manifest: "AndroidManifest.xml",
    resource_dirs: ["res"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,          // 进 priv-app
    system_ext_specific: true, // 进 /system_ext
    optimize: {
        enabled: true,
    },
}
```

### 5.2 加入产品

```make
# device/<vendor>/<product>/device.mk
PRODUCT_PACKAGES += \
    MyOemApp
```

如果应用需要 overlay 资源：

```make
PRODUCT_PACKAGE_OVERLAYS += device/<vendor>/<product>/overlay
```

### 5.3 权限白名单

```xml
<!-- device/<vendor>/<product>/permissions/privapp-permissions-myoemapp.xml -->
<permissions>
    <privapp-permissions package="com.example.myoemapp">
        <permission name="android.permission.INSTALL_PACKAGES"/>
        <permission name="android.permission.WRITE_SECURE_SETTINGS"/>
        <permission name="android.permission.READ_PRIVILEGED_PHONE_STATE"/>
    </privapp-permissions>
</permissions>
```

```make
PRODUCT_COPY_FILES += \
    device/<vendor>/<product>/permissions/privapp-permissions-myoemapp.xml:$(TARGET_COPY_OUT_SYSTEM_EXT)/etc/permissions/privapp-permissions-myoemapp.xml
```

### 5.4 应用清单

```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.myoemapp">
    <uses-permission android:name="android.permission.INSTALL_PACKAGES"/>
    <application android:label="MyOemApp"
        android:persistent="false"
        android:directBootAware="true">
        <activity android:name=".MainActivity" android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN"/>
                <category android:name="android.intent.category.LAUNCHER"/>
            </intent-filter>
        </activity>
    </application>
</manifest>
```

### 5.5 功能开关

```java
static boolean preinstallDemoEnabled() {
    try {
        Class<?> sp = Class.forName("android.os.SystemProperties");
        return (Boolean) sp.getMethod("getBoolean", String.class, boolean.class)
                .invoke(null, "persist.sys.pkm.demo.preinstall", false);
    } catch (Throwable t) {
        return false;
    }
}
```

### 5.6 预编译 APK 的 Android.mk 写法

如果只有 APK、没有源码，可以用 `BUILD_PREBUILT`：

```make
# packages/apps/MyOemApp/Android.mk
LOCAL_PATH := $(call my-dir)
include $(CLEAR_VARS)
LOCAL_MODULE := MyOemApp
LOCAL_SRC_FILES := MyOemApp.apk
LOCAL_MODULE_CLASS := APPS
LOCAL_MODULE_SUFFIX := $(COMMON_ANDROID_PACKAGE_SUFFIX)
LOCAL_CERTIFICATE := platform
LOCAL_PRIVILEGED_MODULE := true
LOCAL_PRODUCT_MODULE := true
LOCAL_DEX_PREOPT := false
include $(BUILD_PREBUILT)
```

**注意**：

- `LOCAL_MODULE` 是编译系统模块名，`PRODUCT_PACKAGES` 用它；包名由 APK 内部 Manifest 决定，两者不必相同。
- `LOCAL_PRIVILEGED_MODULE := true` 才会进 `priv-app`；`LOCAL_PRODUCT_MODULE := true` 进 `product`。
- 预编译 APK 的签名已经固定，`LOCAL_CERTIFICATE` 只影响「是否重签」；不要对已签名的第三方 APK 强行 platform 重签。

## 6. 集成编译

```bash
source build/envsetup.sh
lunch <目标产品>
# 单模块
m MyOemApp -j$(nproc)
# 整包（预置必须整包刷入才生效）
m -j$(nproc)
```

**产物位置**：

| 配置 | 产物路径 |
|---|---|
| 默认 | `out/target/product/<产品>/system/app/MyOemApp/MyOemApp.apk` |
| `privileged: true` | `.../system/priv-app/MyOemApp/MyOemApp.apk` |
| `system_ext_specific: true` | `.../system_ext/app/MyOemApp/...` |
| `vendor: true` | `.../vendor/app/MyOemApp/...` |
| `product_specific: true` | `.../product/app/MyOemApp/...` |

**刷机**：

```bash
adb reboot bootloader
fastboot flash system system.img
fastboot flash system_ext system_ext.img   # 如使用
fastboot reboot
```

> 调试阶段可以 `adb root && adb remount && adb push` 到对应目录验证，但**量产必须整包**，否则 AVB/分区校验会失败。

## 7. 验证方法

```bash
# 1. 包是否被扫描
adb shell pm path com.example.myoemapp
adb shell dumpsys package com.example.myoemapp | grep -E "codePath|flags|versionCode"

# 2. 分区与特权标志
adb shell ls -l /system_ext/priv-app/MyOemApp/
adb shell dumpsys package com.example.myoemapp | grep -E "PRIVILEGED|SYSTEM"

# 3. 权限是否授予
adb shell dumpsys package com.example.myoemapp | grep -A20 "grantedPermissions"

# 4. 开机扫描日志
adb logcat -b all -s PackageManager PackageManagerService SystemConfig | grep -i myoemapp

# 5. 首次开机时间
adb shell logcat -b events | grep -i "boot_progress_pms"
```

**预期现象**：

- `pm path` 返回分区路径（不是 `/data/app`）。
- `dumpsys package` 出现 `SYSTEM`/`PRIVILEGED` 标志。
- 特权权限出现在 `grantedPermissions`；若没有，检查白名单 XML 路径与包名。
- 首次开机扫描日志能看到包名与扫描目录。

### 7.1 开机扫描耗时测量

```bash
# EventLog 里的 PKMS 阶段打点
adb logcat -b events -d | grep -E "boot_progress_pms_(start|system_scan_start|data_scan_start|scan_end|ready)"

# 计算系统扫描与数据扫描耗时
adb logcat -b events -d | grep boot_progress_pms
```

**口径**：`pms_start` 到 `pms_scan_end` 是扫描总耗时；`system_scan_start` 与 `data_scan_start` 之间是系统分区扫描；`data_scan_start` 到 `scan_end` 是 `/data/app` 扫描。预置应用越多，系统扫描越长；首开机还要叠加 dexopt。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| `pm path` 无输出 | 未加入 `PRODUCT_PACKAGES`/未刷整包 | `ls` 分区目录 | 加模块并整包 |
| 应用在但权限不生效 | 白名单缺失/路径错 | `dumpsys package` grantedPermissions | 补 `privapp-permissions` |
| 开机告警 `privapp-permissions` | 特权权限未白名单 | logcat `SystemConfig` | 加 XML 或去掉特权 |
| 应用装到 `/data/app` | 误用运行时安装 | `pm path` | 改为预置 |
| 分区路径不对 | `system_ext_specific`/`vendor` 配置错 | 看 `out/...` 产物 | 改 Android.bp |
| 签名不一致 | `certificate` 字段错 | `apksigner verify` | 改证书 |
| OTA 后应用消失 | 分区未包含/产品配置丢失 | 对比 OTA 前后 `pm path` | 修产品 mk |
| 应用无法卸载 | 系统应用 | 预期行为 | 用 `pm disable-user` |
| 首次开机超时 | 预置应用过多/扫描慢 | `boot_progress_pms` | 精简/延迟初始化 |
| SELinux 拒绝 | 应用域/文件上下文错 | `logcat -b all | grep avc` | 补 sepolicy |
| `adb push` 后包不出现 | 未重启/未 restorecon | `ls -Z`、`logcat` | 重启或整包 |
| 预置后开机变慢 | 扫描/dexopt 增加 | `boot_progress_pms` | 精简预置、延迟 dexopt |
| `LOCAL_MODULE` 与包名混淆 | 模块名/包名不同 | `PRODUCT_PACKAGES` | 用模块名加入产品 |

## 9. 风险回退

- **功能开关**：`persist.sys.pkm.demo.preinstall`，默认 `false`；关闭时应用走普通逻辑，不启用预置专属能力。
- **构建回退**：从 `PRODUCT_PACKAGES` 移除模块，整包重刷；不要只删除 APK 文件（Settings 仍有记录）。
- **运行时禁用**：`pm disable-user --user 0 com.example.myoemapp`，比卸载安全。
- **灰度**：先在一个项目/一个分区验证，再推广；保留旧镜像。

## 10. 延伸问答

**Q1. 预置应用和普通安装的区别？**
A：预置是编译期放进分区、开机扫描；普通安装是运行时写入 `/data/app` 并更新 Settings。

**Q2. `priv-app` 和 `app` 的区别？**
A：`priv-app` 可获得 `signature|privileged` 权限，但必须在 `privapp-permissions` 白名单里；`app` 没有这个待遇。

**Q3. 为什么预置应用不能直接卸载？**
A：系统分区只读，PKMS 把它标记为 `FLAG_SYSTEM`；卸载只能删数据或 `disable-user`。

**Q4. 预置到 vendor 有什么限制？**
A：vendor 应用不能链接 system 私有库，受 VNDK/命名空间限制；与硬件无关的应用不要放 vendor。

**Q5. OTA 后预置应用会保留吗？**
A：同包名、同分区、版本不降低即可保留并更新；跨分区迁移需要额外处理。

**Q6. 如何让预置应用可卸载？**
A：标准系统应用不可卸载；可用 `pm disable-user` 隐藏，或做成可下载的普通应用。

**Q7. 预置应用需要签名吗？**
A：需要；`certificate: "platform"` 用平台签名，自有签名则要保证与权限声明匹配。

**Q8. 首次开机扫描为什么慢？**
A：要解析所有 APK、校验签名、建索引；预置越多越慢，可用 `scan` 日志与 `boot_progress_pms` 定位。

**Q9. 预置应用能拿到 `INSTALL_PACKAGES` 吗？**
A：只有 `priv-app` + 白名单 + 平台签名才行；普通 `app` 不行。

**Q10. 这个 Demo 能直接量产吗？**
A：不能直接。需补：产品分区规划、权限最小化、OTA 兼容、开机耗时压测、AVB 校验。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `InitAppsHelper.initSystemApps` | `frameworks/base/services/core/java/com/android/server/pm/InitAppsHelper.java` | 189 |
| `initNonSystemApps` | 同上 | 250 |
| `scanDirTracedLI` | 同上 | 396 |
| `ScanPackageUtils.scanPackageOnlyLI` | `.../pm/ScanPackageUtils.java` | 117 |
| `SCAN_INITIAL` | `.../pm/PackageManagerService.java` | 381 |
| `SCAN_FIRST_BOOT_OR_UPGRADE` | 同上 | 384 |
| `SCAN_AS_SYSTEM` | 同上 | 388 |
| `SCAN_AS_PRIVILEGED` | 同上 | 389 |
| `SystemConfig` | `frameworks/base/core/java/com/android/server/SystemConfig.java` | 76 |
| `SystemConfig` 构造 | 同上 | 585 |
| permissions 目录读取 | 同上 | 609-653 |
| `privapp-permissions` 解析 | 同上 | 1230 / 1260 |
| `android_app` 示例 | `frameworks/base/packages/SystemUI/Android.bp` | 284-299 |
| `PRODUCT_PACKAGES` 示例 | `device/mediatek/vendor/common/device.mk` | 53 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
