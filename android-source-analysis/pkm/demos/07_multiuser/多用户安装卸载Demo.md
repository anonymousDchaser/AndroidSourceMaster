# 多用户安装卸载 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

Android 的多用户不只是「多个登录账号」，车机/手机常见形态包括：

| 形态 | userId 示例 | 用途 |
|---|---|---|
| 主用户 | 0 | 车主/机主 |
| 访客 | 10+ | 代驾/临时使用 |
| 工作资料 | 10+（managed profile） | 企业应用隔离 |
| 儿童空间 | restricted profile | 受限应用与权限 |
| 克隆用户 | clone profile | 应用双开/数据隔离 |

本 Demo 要解决：

1. 创建一个新用户（普通/托管/访客/受限）。
2. 把 APK 只安装到指定用户，而不是所有用户。
3. 查询某用户下是否安装、版本是多少、APK 路径在哪。
4. 只卸载某用户的应用，不影响其他用户。
5. 删除用户后，该用户的数据与应用记录被清理。

**验收指标**：

- `pm list packages --user 10` 能看到目标包，`--user 0` 看不到（或版本不同）。
- 卸载 `--user 10` 后，用户 0 的应用仍可正常启动。
- 删除用户后，`/data/user/10` 被清理，`dumpsys package` 不再列出该用户状态。
- 脚本可重复执行，用户已存在/包已安装时不报致命错误。

## 2. AOSP 原生实现全景

### 2.1 用户创建

`UserManagerService` 是用户生命周期的管理者：

- `createUserWithThrow`：`UserManagerService.java:3759`
- `createUserInternal`：同上 `:3824`
- `createUserInternalUnchecked`：同上 `:3846`
- `removeUser`：同上 `:4559`
- `removeUserUnchecked`：同上 `:4592`

`pm create-user` 的入口在 `PackageManagerShellCommand.runCreateUser`（`:2788`），支持：

- `--profileOf <userId>`：创建某用户的资料/子用户；
- `--managed`：托管资料（工作空间）；
- `--restricted`：受限用户；
- `--guest`：访客；
- `--user-type <type>`：自定义用户类型。

### 2.2 每用户包状态

PKMS 用 `PackageUserState` 记录「某个包在某个用户下的状态」：

- `PackageUserStateImpl`：`frameworks/base/services/core/java/com/android/server/pm/pkg/PackageUserStateImpl.java:47`
- 关键字段：`installed`、`stopped`、`enabledState`、`hidden`、`installReason`、`uninstallReason`、`firstInstallTime` 等（同文件字段区）。

同一个 APK 可以「用户 0 已安装、用户 10 未安装」；PKMS 的内存索引与 `packages.xml` 都按 userId 区分。

### 2.3 按用户安装/查询/卸载

| 操作 | 命令/API | 锚点 |
|---|---|---|
| 按用户安装 APK | `pm install --user 10 app.apk` | 解析 `PackageManagerShellCommand.java:898/1625` |
| 按用户查询包 | `pm list packages --user 10` | `runList` `:680` |
| 按用户查 APK 路径 | `pm path --user 10 <pkg>` | `runPath` `:663`，`--user` 分支 `:666` |
| 按用户卸载 | `pm uninstall --user 10 <pkg>` | `runUninstall` `:2143`，`--user` 分支 `:2155` |
| 为已有包补装到用户 | `PackageManager.installExistingPackageAsUser`（@hide，系统 API） | `PackageManager.java:8119` → `InstallPackageHelper.java:535` |
| 按用户查 PackageInfo | `PackageManager.getPackageInfoAsUser` | `PackageManager.java:5085` |
| 按用户查 ApplicationInfo | `PackageManager.getApplicationInfoAsUser` | 同上 `:5458` |
| 全用户安装标志 | `INSTALL_ALL_USERS` | `PackageManager.java:1388` |

**安装到指定用户的本质**：APK 仍然只有一份（`/data/app/...`），PKMS 为新用户写一条 `PackageUserState`，并为该用户创建 `/data/user/<userId>/<pkg>` 数据目录；不是复制一份 APK。

```mermaid
graph TD
    APK["一份 APK 位于 /data/app"]
    U0["用户 0 PackageUserState"]
    U10["用户 10 PackageUserState"]
    D0["/data/user/0/com.example"]
    D10["/data/user/10/com.example"]
    APK --> U0
    APK --> U10
    U0 --> D0
    U10 --> D10
```

### 2.4 卸载与删除用户

- `pm uninstall --user 10 <pkg>`：只删用户 10 的 `PackageUserState` 与 `/data/user/10/<pkg>`，APK 若还有别的用户在装则保留。
- `pm uninstall <pkg>`：默认当前用户；`--user all` 可删所有用户（是否允许取决于包类型）。
- `pm remove-user 10`：删除用户，`UserManagerService.removeUser`（`:4559`）会清理该用户的数据目录、appops、包状态。

## 3. 原生能力边界

| 需求 | 原生支持 | 说明 |
|---|---|---|
| 创建普通/托管/访客用户 | ✅ | `pm create-user` |
| 只给某用户安装 | ✅ | `pm install --user` |
| 一份 APK 多用户共享 | ✅ | APK 不复制，数据按用户隔离 |
| 某用户单独升级 | ⚠️ | 版本是全局的；不能不同用户装不同版本 |
| 某用户单独卸载 | ✅ | `pm uninstall --user` |
| 删除用户清理数据 | ✅ | `removeUser` |
| 普通 App 自行创建用户 | ❌ | 需要 `MANAGE_USERS` 系统权限 |
| 跨用户访问数据 | ❌ | 受 SELinux/UID 隔离 |

**关键边界**：多用户隔离的是**数据与运行状态**，不是 APK 版本。同一个包在所有用户下共用一份代码；要「双开不同版本」只能换包名/用克隆机制。

## 4. 方案选型

| 方案 | 适用 | 优点 | 缺点 |
|---|---|---|---|
| `pm` 命令 | 研发/产线/root | 简单、可脚本化 | 依赖 shell 权限 |
| `PackageManager.installExistingPackageAsUser` | 系统 App | 标准 API，可给已有包补装用户 | 不能安装新 APK |
| `PackageInstaller` 会话 | 应用商店 | 可静默/可更新 | 默认当前用户，跨用户需系统权限 |
| 设备管理/DPC | 企业工作资料 | 策略化 | 需要 DPC 与托管配置 |
| 卸载重装 | 兜底 | 绕过状态异常 | 丢数据 |

本 Demo 用「`pm` 脚本 + 系统 App 的 `installExistingPackageAsUser`」两条路。

## 5. 完整实现

### 5.1 用户管理脚本

```bash
#!/bin/bash
# multiuser_demo.sh
set -euo pipefail

PKG="com.example.pkmsdemo"
APK="${2:-app-signed.apk}"
USER_ID="${1:-10}"

create_user() {
  # 普通用户
  adb shell pm create-user "DemoUser"
  # 托管资料（工作空间）
  # adb shell pm create-user --profileOf 0 --managed "WorkProfile"
  adb shell pm list users
}

install_for_user() {
  adb shell pm install --user "$USER_ID" "$APK"
  adb shell pm list packages --user "$USER_ID" | grep -F "$PKG"
  adb shell pm path --user "$USER_ID" "$PKG"
}

query_user() {
  adb shell dumpsys package "$PKG" | grep -A6 "User $USER_ID"
  adb shell cmd package resolve-activity --brief -a android.intent.action.MAIN \
    -c android.intent.category.LAUNCHER "$PKG"
}

uninstall_for_user() {
  adb shell pm uninstall --user "$USER_ID" "$PKG"
  echo "用户 $USER_ID 卸载后，用户 0 仍应存在："
  adb shell pm list packages --user 0 | grep -F "$PKG" || true
}

remove_user() {
  adb shell pm remove-user "$USER_ID"
  adb shell pm list users
}

case "${3:-}" in
  create)    create_user ;;
  install)   install_for_user ;;
  query)     query_user ;;
  uninstall) uninstall_for_user ;;
  remove)    remove_user ;;
  *) echo "用法: $0 <userId> <apk> create|install|query|uninstall|remove"; exit 1 ;;
esac
```

> `pm create-user` 需要 `MANAGE_USERS`；`pm install --user` 需要 `INSTALL_PACKAGES` 或 shell 权限。普通 App 不能直接调用这些命令。

### 5.2 系统 App：给已有包补装到指定用户

```java
// MultiUserInstaller.java
package com.example.pkmsdemo;

import android.content.Context;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.os.UserHandle;
import android.util.Log;

public final class MultiUserInstaller {
    private static final String TAG = "MultiUserInstaller";

    /** 把已存在的包补装到 userId；需要 INSTALL_PACKAGES 或 INSTALL_EXISTING_PACKAGES。 */
    public static boolean installExistingForUser(Context context, String pkg, int userId) {
        PackageManager pm = context.getPackageManager();
        try {
            // 行：PackageManager.java:8119 → InstallPackageHelper.java:535（@hide，需 platform_apis）
            pm.installExistingPackageAsUser(pkg, userId);
            return isInstalledForUser(pm, pkg, userId);
        } catch (PackageManager.NameNotFoundException e) {
            Log.e(TAG, "package not found: " + pkg, e);
            return false;
        }
    }

    public static boolean isInstalledForUser(PackageManager pm, String pkg, int userId) {
        try {
            PackageInfo info = pm.getPackageInfoAsUser(pkg,
                    PackageManager.PackageInfoFlags.of(0), userId);   // 行 5085
            return info != null;
        } catch (PackageManager.NameNotFoundException e) {
            return false;
        }
    }

    public static String versionForUser(PackageManager pm, String pkg, int userId) {
        try {
            PackageInfo info = pm.getPackageInfoAsUser(pkg,
                    PackageManager.PackageInfoFlags.of(0), userId);
            return info.versionName + " (" + info.getLongVersionCode() + ")";
        } catch (PackageManager.NameNotFoundException e) {
            return "not installed";
        }
    }

    /** 判断某个用户是否是当前用户，避免在错误用户下操作 UI。 */
    public static boolean isCurrentUser(int userId) {
        return UserHandle.myUserId() == userId;
    }

    /** 读取某用户下应用的 ApplicationInfo，用于判断是否禁用/停止。 */
    public static ApplicationInfo appInfoForUser(PackageManager pm, String pkg, int userId)
            throws PackageManager.NameNotFoundException {
        return pm.getApplicationInfoAsUser(pkg,
                PackageManager.ApplicationInfoFlags.of(0), userId);   // 行 5458
    }
}
```

> `installExistingPackageAsUser` 是 `@hide` 系统 API（`PackageManager.java:8119`），且已标记 deprecated；当前用户的公开替代是 `PackageInstaller.installExistingPackage`（`PackageInstaller.java:783`）。跨用户补装仍只能用系统 API，需 `platform_apis` 与 `INSTALL_EXISTING_PACKAGES` 权限。

### 5.3 卸载/删除用户的注意事项

- `pm uninstall --user 10 <pkg>` 只删用户 10 的状态；如果这是最后一个安装用户，APK 也可能被清理。
- `pm remove-user 10` 会删用户及其数据，**不可恢复**；执行前确认没有重要数据。
- 系统 App 若设了 `android:persistent="true"` 或 `installLocation` 特殊，卸载行为可能不同。
- 工作资料用户由 DPC 管理，直接 `remove-user` 可能被策略拒绝。

### 5.4 克隆用户与工作资料

除了普通用户，Android 还支持两种常见「资料型用户」：

| 类型 | 创建方式 | 典型用途 | 限制 |
|---|---|---|---|
| 托管资料 managed profile | `pm create-user --profileOf 0 --managed Work` | 企业应用/数据隔离 | 由 DPC 管理，删除受策略限制 |
| 受限用户 restricted | `pm create-user --restricted Kid` | 儿童空间 | 应用/权限受父用户限制 |
| 访客 guest | `pm create-user --guest Guest` | 临时使用 | 可快速切换/清理 |
| 克隆用户 clone | 厂商/系统接口创建 | 应用双开 | 依赖平台实现，非 AOSP 通用命令 |

**托管资料的判定**（系统 App）：

```java
UserManager um = context.getSystemService(UserManager.class);
boolean managed = um.isManagedProfile(userId);          // 是否工作资料
UserHandle parent = um.getProfileParent(UserHandle.of(userId)); // 父用户
```

**注意事项**：

- 工作资料的应用安装/卸载通常由 DPC 的 `DevicePolicyManager` 控制，直接 `pm install --user` 可能被策略拒绝；
- 克隆用户的数据目录仍是 `/data/user/<id>`，但系统可能做额外隔离（如独立存储卷）；
- 删除资料型用户前要确认 DPC 策略与数据备份，`remove-user` 不可恢复。

### 5.5 多用户状态一致性检查

```bash
#!/bin/bash
# check_user_state.sh <pkg>
PKG="${1:?pkg}"
for u in $(adb shell pm list users | sed -n 's/.*UserInfo{\([0-9]*\):.*//p'); do
  echo "== user $u =="
  adb shell pm list packages --user "$u" | grep -F "$PKG" || echo "  not installed"
  adb shell dumpsys package "$PKG" | grep -A4 "User $u:" | head -6
done
```

**判读**：

- `installed=true` 但 `pm path --user` 为空 → 检查 APK 是否被清理/路径损坏；
- 某用户 `enabled=3`（disabled）→ 应用在该用户被禁用；
- 用户 0 正常、用户 10 无 `User 10` 段 → 该用户未安装，不是故障。


## 6. 集成编译

**脚本**：放 `tools/multiuser_demo.sh`，`chmod +x`。

**系统 App**：

```bp
android_app {
    name: "PkmsMultiUserDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
}
```

**权限**：

```xml
<uses-permission android:name="android.permission.INSTALL_PACKAGES"/>
<uses-permission android:name="android.permission.INSTALL_EXISTING_PACKAGES"/>
<uses-permission android:name="android.permission.MANAGE_USERS"/>
<uses-permission android:name="android.permission.INTERACT_ACROSS_USERS"/>
```

> `MANAGE_USERS`/`INTERACT_ACROSS_USERS` 只给系统 App；普通 App 申请会被拒绝或忽略。

## 7. 验证方法

```bash
# 1. 创建用户
adb shell pm create-user DemoUser
adb shell pm list users

# 2. 只给用户 10 安装
adb shell pm install --user 10 app-signed.apk
adb shell pm list packages --user 10 | grep com.example.pkmsdemo
adb shell pm path --user 10 com.example.pkmsdemo

# 3. 确认用户 0 没有（或版本不同）
adb shell pm list packages --user 0 | grep com.example.pkmsdemo || echo "user0 未安装"

# 4. 看每用户状态
adb shell dumpsys package com.example.pkmsdemo | grep -A8 "User 10"

# 5. 只卸载用户 10
adb shell pm uninstall --user 10 com.example.pkmsdemo
adb shell pm list packages --user 0 | grep com.example.pkmsdemo

# 6. 删除用户
adb shell pm remove-user 10
adb shell pm list users
ls /data/user/10 2>/dev/null || echo "用户 10 数据已清理"
```

**预期现象**：

- 用户 10 能看到包，用户 0 看不到（若之前没装）。
- `dumpsys package` 中 `User 10` 段有 `installed=true`。
- 卸载用户 10 后，用户 0 仍能启动。
- 删除用户后，`/data/user/10` 不存在。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| `pm create-user` 被拒 | 缺少 `MANAGE_USERS` | `dumpsys package` 看权限 | 用 root/system |
| `pm install --user 10` 失败 | 用户不存在/被限制 | `pm list users` | 先创建用户 |
| 用户 0 也看到了包 | 安装时未带 `--user` | 看命令 | 明确 `--user` |
| 卸载用户 10 后 APK 还在 | 还有其他用户安装 | `pm list packages --user 0` | 正常，按最后一个用户清理 |
| 应用数据串用户 | 用了全局存储/共享 UID | 看 `sharedUserId`/存储路径 | 改为 per-user 存储 |
| 删除用户失败 | 当前用户/系统用户/受保护 | `pm list users` | 不能删用户 0；切到其他用户 |
| 工作资料无法安装 | DPC 策略限制 | `dumpsys device_policy` | 走 DPC 接口 |

## 9. 风险回退

- **先备份**：`pm remove-user` 不可恢复；重要数据先导出。
- **不要删用户 0**：系统用户删除会导致设备异常。
- **灰度**：先创建测试用户验证，再上量产。
- **回退**：卸载某用户的应用用 `pm uninstall --user`；恢复用 `pm install --user` 或 `installExistingPackageAsUser`。
- **开关**：系统 App 的多用户入口加 `persist.sys.pkms.demo.multiuser` 开关，默认关闭。

## 10. 延伸问答

**Q1. 多用户会复制 APK 吗？**
A：不会。APK 只有一份（`/data/app`），每个用户只有 `PackageUserState` 与 `/data/user/<id>/<pkg>` 数据目录。

**Q2. 能不能不同用户装不同版本？**
A：不能。版本是包级全局属性；不同用户共享同一份代码。双开不同版本只能换包名/克隆机制。

**Q3. `pm install --user 10` 和 `installExistingPackageAsUser` 有什么区别？**
A：前者安装新 APK 到指定用户；后者是把「已安装的包」补装到另一个用户，不传 APK。

**Q4. 为什么普通 App 不能创建用户？**
A：`MANAGE_USERS` 是系统权限，涉及设备安全与数据隔离；普通 App 只能查询当前用户。

**Q5. 删除用户后数据还能恢复吗？**
A：默认不能。`removeUser` 会清理 `/data/user/<id>`；需要提前备份。

**Q6. 工作资料用户和普通用户有什么区别？**
A：工作资料是 managed profile，由 DPC 管理，策略更严；创建用 `--managed`，删除可能被策略阻止。

**Q7. 怎么判断某用户是否安装了某包？**
A：`pm list packages --user <id>` 或 `PackageManager.getPackageInfoAsUser`（`PackageManager.java:5085`）。

**Q8. 多用户下 `dumpsys package` 看什么？**
A：看 `User <id>:` 段里的 `installed/stopped/enabled` 等状态，不要只看包级信息。

**Q9. 用户 10 的应用能访问用户 0 的数据吗？**
A：不能。UID/GID 与 SELinux 隔离；跨用户需要 `INTERACT_ACROSS_USERS` 且是系统组件。

**Q10. 量产多用户功能最容易踩什么坑？**
A：APK 版本全局共享、删除用户不可恢复、工作资料策略限制、共享 UID/全局存储导致数据串用户。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `UserManagerService.createUserWithThrow` | `frameworks/base/services/core/java/com/android/server/pm/UserManagerService.java` | 3759 |
| `createUserInternal` | 同上 | 3824 |
| `createUserInternalUnchecked` | 同上 | 3846 |
| `removeUser` | 同上 | 4559 |
| `removeUserUnchecked` | 同上 | 4592 |
| `PackageManagerShellCommand.runCreateUser` | `.../pm/PackageManagerShellCommand.java` | 2788 |
| `runPath` | 同上 | 663 |
| `runUninstall` | 同上 | 2143 |
| `PackageUserStateImpl` | `.../pm/pkg/PackageUserStateImpl.java` | 47 |
| `PackageManager.installExistingPackageAsUser` | `frameworks/base/core/java/android/content/pm/PackageManager.java` | 8119 |
| `InstallPackageHelper.installExistingPackageAsUser` | `.../pm/InstallPackageHelper.java` | 535 |
| `PackageManager.getPackageInfoAsUser` | `frameworks/base/core/java/android/content/pm/PackageManager.java` | 5085 |
| `PackageManager.getApplicationInfoAsUser` | 同上 | 5458 |
| `INSTALL_ALL_USERS` | 同上 | 1388 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
