# UID、共享 UID 与 SELinux（功能 15）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/base/core/java/android/os/Process.java`、`UserHandle.java`、`frameworks/base/services/core/java/com/android/server/pm/AppIdSettingMap.java`、`PackageSetting.java`、`system/sepolicy/private/seapp_contexts`、`mac_permissions.xml`、`frameworks/base/services/core/java/com/android/server/pm/Installer.java`。
> 一句话摘要：PKMS 决定「这个包拿到哪个 **appId/UID**、能不能共享 UID、进程用哪个 **SELinux 域**」；Linux UID 负责「谁的进程/文件」，SELinux 负责「这个域能做什么」。两者叠加，才是 Android 的应用沙箱。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Android 的应用隔离由两层组成：

| 层 | 标识 | 决定者 | 作用 |
|---|---|---|---|
| Linux UID/GID | `uid = userId * 100000 + appId` | PKMS（`AppIdSettingMap`） | 进程、文件、Binder 调用的属主 |
| SELinux | `domain` + `type` | `seapp_contexts` + `mac_permissions.xml` | 这个进程/文件能访问哪些资源 |

PKMS 在安装/扫描时分配 `appId`，写进 `PackageSetting`；zygote fork 应用进程时，用 `UserHandle.getUid` 算出 UID，再用 `seapp_contexts` 选域。**PKMS 只决定「你是谁」，SELinux 决定「你能干什么」**。

### 1.2 为什么（Why）——6 个设计要点

1. **UID 隔离比进程隔离更彻底**：不同 UID 的进程默认不能互相读写 `/data/data`，也不共享 Binder 权限；这是 Android 沙箱的地基。
2. **per-user 偏移**：`UserHandle.PER_USER_RANGE = 100000`（`UserHandle.java:46`），同一 App 在主用户/工作资料拿到不同 UID，数据目录天然隔离。
3. **appId 复用与保留**：`AppIdSettingMap` 从 10000 开始分配（`:42`），卸载后 appId 不立即复用，避免旧数据被新包继承。
4. **sharedUserId 是历史兼容**：它让多个 APK 共享 UID，代价是签名必须一致、权限/数据完全互通，现代 Android 已不推荐。
5. **isolatedProcess 是「无权限沙箱」**：`ServiceInfo.FLAG_ISOLATED_PROCESS`（`ServiceInfo.java:53`）启动的进程没有权限、没有存储，只能通过 Binder 与宿主通信。
6. **SELinux 兜底**：即使 UID 相同，SELinux 仍按域限制；`mac_permissions.xml` 把签名映射成 `seinfo`，`seapp_contexts` 再映射成域。

### 1.3 怎么做（How）

一句话：**安装时为包分配 appId → 按用户算出 UID → 按签名/priv-app/isolated 查 `mac_permissions.xml` 与 `seapp_contexts` 得到 `seinfo/domain/type` → zygote fork 时 `setuid` + `setcon` → 进程与数据目录都带这个上下文**。

### 1.4 两层隔离总图

```mermaid
graph TD
    PKG["APK 与 AndroidManifest"]
    PKMS["PKMS 分配 appId 与 PackageSetting"]
    UID["UserHandle 计算 UID"]
    MAC["mac_permissions.xml 映射 seinfo"]
    SEAPP["seapp_contexts 映射 domain 与 type"]
    ZYG["Zygote fork"]
    PROC["应用进程 uid 与 domain"]
    DATA["/data/data 目录 owner 与 label"]
    PKG --> PKMS --> UID
    PKG --> MAC --> SEAPP
    UID --> ZYG
    SEAPP --> ZYG --> PROC
    PKMS --> DATA
```

**评述**：`mac_permissions.xml` 看的是「签名/包名」，`seapp_contexts` 看的是「uid 前缀、seinfo、isPrivApp、name」；两张表任一张配错，都会出现「App 能装但起不来 / 数据目录不可写 / avc denied」。

---

## 2. 核心代码剖析

### 2.1 知识点一：UID = userId × 100000 + appId

```java
// frameworks/base/core/java/android/os/Process.java 行 282-345（实测）
public static final int FIRST_APPLICATION_UID = 10000;   // 行 282
public static final int LAST_APPLICATION_UID = 19999;    // 行 288
public static final int FIRST_ISOLATED_UID = 99000;     // 行 337
public static final int LAST_ISOLATED_UID = 99999;      // 行 345
```

```java
// frameworks/base/core/java/android/os/UserHandle.java 行 46、370-372（实测）
public static final int PER_USER_RANGE = 100000;                 // 行 46
public static int getUid(@UserIdInt int userId, @AppIdInt int appId) {
    return userId * PER_USER_RANGE + (appId % PER_USER_RANGE);   // 行 372
}
```

**描述**：普通 App 的 `appId` 落在 10000-19999；隔离进程落在 99000-99999。主用户（userId=0）的 UID 就是 appId；工作资料（userId=10）的 UID 是 `10*100000+appId`，所以同一个包在两个用户下是两个不同的 Linux 用户。

**为什么用乘法而不是查表**：`getUid` 是纯函数，zygote/fork 时不需要再问 PKMS；只要知道 userId 与 appId 就能算。代价是 UID 空间按用户切块，`/data/data` 的 owner 也天然带用户维度。

**表：常见 UID 段**

| 段 | 用途 | 例子 |
|---|---|---|
| 0 | root | init |
| 1000 | system | system_server |
| 10000-19999 | 普通 App appId | com.example=10xxx |
| 99000-99999 | isolatedProcess | WebView renderer |
| userId×100000+appId | 某用户的 App UID | user 10 的 App=10xxxxx |

### 2.2 知识点二：appId 分配与保留

```java
// frameworks/base/services/core/java/com/android/server/pm/AppIdSettingMap.java 行 42、62、139-152（实测）
private int mFirstAvailableAppId = Process.FIRST_APPLICATION_UID;   // 行 42
if (appId >= Process.FIRST_APPLICATION_UID) {                        // 行 62
    final int index = appId - Process.FIRST_APPLICATION_UID;
}
// ...
for (int i = mFirstAvailableAppId - Process.FIRST_APPLICATION_UID; i < size; i++) {
    if (mAppIds.get(i) == null) {
        return Process.FIRST_APPLICATION_UID + i;                    // 行 142
    }
}
if (size > (Process.LAST_APPLICATION_UID - Process.FIRST_APPLICATION_UID)) {
    throw new IllegalStateException("No app IDs available");         // 行 147-150
}
return Process.FIRST_APPLICATION_UID + size;                         // 行 152
```

**描述**：PKMS 维护一张 `mAppIds` 表；分配时从 `mFirstAvailableAppId` 开始找空位。卸载后 appId 不会立刻回收，避免「新包继承旧包数据目录」。

**为什么保留 appId**：`/data/data/<包名>` 的 owner 是 appId；如果卸载后立即复用，新包可能读到旧包残留数据，造成隐私/权限越界。保留一段时间是安全取舍。

**排查点**：`dumpsys package <包名> | grep userId` 看 appId；`ls -ln /data/data/<包名>` 看 owner 是否等于 `userId*100000+appId`。

### 2.3 知识点三：sharedUserId 的代价

```xml
<!-- AndroidManifest.xml 示例 -->
<manifest package="com.example.shared"
    android:sharedUserId="com.example.shared.uid">
    ...
</manifest>
```

- **机制**：多个 APK 声明同一个 `sharedUserId` 且签名一致时，PKMS 让它们共享一个 appId；`PackageSetting.getSharedUserAppId`（`PackageSetting.java:484`）保存共享 appId。
- **代价**：共享 UID 的包权限完全互通、数据目录可互相访问、一个包崩溃可能影响另一个；签名不一致直接 `INSTALL_FAILED_SHARED_USER_INCOMPATIBLE`。
- **现状**：Android 13 仍支持，但官方不推荐新应用使用；系统预置应用（如 `android.uid.system`）仍大量使用。
- **排查**：`dumpsys package <包名> | grep -i shared`；安装失败看是否 `INSTALL_FAILED_SHARED_USER_INCOMPATIBLE`。

### 2.4 知识点四：isolatedProcess 是「无权限进程」

```java
// frameworks/base/core/java/android/content/pm/ServiceInfo.java 行 53（实测）
public static final int FLAG_ISOLATED_PROCESS = 0x0002;
```

- 声明方式：`<service android:isolatedProcess="true">`。
- 特点：进程 UID 落在 99000-99999，没有存储、没有权限，只能通过 Binder 与宿主通信；WebView renderer、某些媒体解码器使用它。
- SELinux：`seapp_contexts` 的 `user=_isolated domain=isolated_app`（`:155`）把它映射到 `isolated_app` 域。
- 排查：`ps -Z | grep isolated`；`dumpsys activity services` 看服务是否以 isolated 进程启动。

### 2.5 知识点五：SELinux 的两张表

**第一张：`mac_permissions.xml`**（`system/sepolicy/private/mac_permissions.xml`）

```xml
<!-- 行 22 附近：平台签名映射到 platform -->
<signer name="...">
    <seinfo value="platform" />
</signer>
```

它按「签名证书」给包打 `seinfo` 标签（platform、default、media 等）。PKMS 在扫描时把 `seinfo` 写进包状态，后续 `seapp_contexts` 用它选域。

**第二张：`seapp_contexts`**（`system/sepolicy/private/seapp_contexts`）

```text
# 行 146、155、159、161（实测）
user=system seinfo=platform domain=system_app type=system_app_data_file
user=_isolated domain=isolated_app levelFrom=user
user=_app seinfo=platform domain=platform_app type=app_data_file levelFrom=user
user=_app isPrivApp=true domain=priv_app type=privapp_data_file levelFrom=user
```

匹配维度包括：`user`（`_app`/`_isolated`/`system`）、`seinfo`、`isPrivApp`、`name`（包名）、`isSystemServer`。匹配顺序有优先级，越具体的规则越先匹配。

**PKMS 与 SELinux 的分工**：

| 问题 | PKMS 管 | SELinux 管 |
|---|---|---|
| 包能不能装 | 签名、权限、冲突 | 不参与 |
| 进程 UID | appId 分配 | 不参与 |
| 进程域 | 提供 seinfo | `seapp_contexts` 决定 domain |
| 文件 label | 调 `Installer.restoreconAppData` | 实际打 label |
| 访问拒绝 | 不参与 | `avc: denied` |

### 2.6 知识点六：UID/label/avc 三类排查

| 现象 | 命令 | 判据 | 根因 |
|---|---|---|---|
| 数据目录不可写 | `ls -lnZ /data/data/<包名>` | owner 不是 `userId*100000+appId` | 安装用户/UID 分配异常 |
| 进程域不对 | `ps -Z \| grep <包名>` | domain 不是预期（如 priv_app） | `seapp_contexts`/seinfo 配错 |
| 访问被拒 | `logcat -b all \| grep avc` | `avc: denied { read } for ...` | 缺 `.te` 规则或 label 错 |
| 共享 UID 装不上 | `dumpsys package` + `logcat` | `INSTALL_FAILED_SHARED_USER_INCOMPATIBLE` | 签名不一致/共享 UID 冲突 |
| isolated 服务起不来 | `ps -Z`、`dumpsys activity services` | 没有 isolated 进程 | 服务未声明 `isolatedProcess` 或被拒绝 |

**修复顺序**：先确认 UID/owner，再确认 label，最后才改 `.te`。很多 `avc denied` 是 label 错，不是策略缺。

### 2.7 知识点七：多用户下的 UID 组合与常见误解

同一个包在不同用户下会拿到不同 UID，这是 per-user 沙箱的核心。以 appId=10123 为例：

| 用户 | userId | UID 计算 | 实际 UID | 数据目录 |
|---|---|---|---|---|
| 机主 | 0 | 0×100000+10123 | 10123 | `/data/user/0/<包名>` |
| 工作资料 | 10 | 10×100000+10123 | 1010123 | `/data/user/10/<包名>` |
| 访客 | 11 | 11×100000+10123 | 1110123 | `/data/user/11/<包名>` |

**三个常见误解**：

1. **「同一个包 UID 不变」**：只在同一用户内成立；跨用户一定变。
2. **「sharedUserId 跨用户也是同一个 UID」**：sharedUserId 共享的是 appId，不是跨用户的 UID；每个用户仍按 `userId×100000+appId` 偏移。
3. **「isolatedProcess 也按这个公式」**：isolated 使用 99000-99999 的独立段，分配由 AMS/zygote 处理；不要用普通 App 的公式硬套，实际以 `ps -Z`/`dumpsys activity processes` 为准。

**验证命令**：

```bash
adb shell dumpsys package <包名> | grep -E "userId|User [0-9]+"
adb shell pm list packages --user 10 | grep <包名>
adb shell ls -lnZ /data/user/10/<包名>
adb shell ps -Z | grep <包名>
```

**定制场景**：工作资料/访客克隆时，如果只复制 APK 不复制 `PackageUserState`，会出现「主用户有、工作资料没有」；正确做法是用 `pm install-existing --user <id>` 或走 `UserManager` 的安装流程，而不是手工搬 `/data/app`。

**验收口径**：

- 同一包在 user 0 与 user 10 的 UID 必须不同；
- 数据目录 owner 必须等于对应用户的 UID；
- `ps -Z` 的 domain 必须与 `seapp_contexts` 预期一致；
- `avc denied` 为 0，或已确认是既有策略而非本次改动引入。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant PKMS as PKMS
    participant SET as Settings
    participant MAC as mac_permissions
    participant ZYG as Zygote
    participant SEAPP as seapp_contexts
    participant PROC as 应用进程
    PKMS->>SET: 分配 appId 并写 PackageSetting
    PKMS->>MAC: 按签名查 seinfo
    PKMS->>SET: 记录 seinfo 与 priv-app 标志
    ZYG->>SET: 读取包状态
    ZYG->>SEAPP: 用 uid seinfo isPrivApp 查域
    SEAPP-->>ZYG: domain 与 data type
    ZYG->>PROC: setuid 与 setcon 后 fork
    PROC-->>PKMS: 通过 Binder 回调
```

**评述**：`setuid` 发生在 zygote fork 之后、应用代码执行之前；`setcon` 由 SELinux 完成。PKMS 不在进程启动路径上，但它的 `seinfo` 与 `isPrivApp` 是查域输入。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 的 UID 是怎么算出来的？
**常考厂商**：小米 / OPPO
**考点**：per-user UID
**答案**：
- `UserHandle.getUid`（`UserHandle.java:370-372`）：`userId * 100000 + appId`。
- 普通 appId 10000-19999（`Process.java:282/288`），isolated 99000-99999（`:337/345`）。
- **加分项**：同一包在主用户/工作资料是两个 Linux 用户，数据目录天然隔离。

### Q2. appId 卸载后会立即复用吗？
**常考厂商**：字节 / 腾讯
**考点**：appId 保留
**答案**：
- 不会立即复用；`AppIdSettingMap` 从 10000 开始找空位（`:42/139-152`），保留一段时间避免新包继承旧数据。
- **加分项**：appId 耗尽会抛 `No app IDs available`。

### Q3. sharedUserId 有什么风险？
**常考厂商**：华为 / 车厂
**考点**：共享 UID
**答案**：
- 共享 UID 的包签名必须一致，权限/数据完全互通；一个包被攻破等于全部被攻破。
- `PackageSetting.getSharedUserAppId`（`:484`）保存共享 appId；签名不一致报 `INSTALL_FAILED_SHARED_USER_INCOMPATIBLE`。
- **加分项**：Android 13 仍支持，但新应用不推荐。

### Q4. isolatedProcess 和普通进程有什么区别？
**常考厂商**：Google / 字节
**考点**：隔离进程
**答案**：
- `ServiceInfo.FLAG_ISOLATED_PROCESS`（`:53`）；UID 在 99000-99999，无权限、无存储，只能 Binder 通信。
- `seapp_contexts` 映射到 `isolated_app`（`:155`）。
- **加分项**：WebView renderer 是典型用户。

### Q5. SELinux 的 domain 是怎么选出来的？
**常考厂商**：小米 / vivo
**考点**：seapp_contexts
**答案**：
- 先由 `mac_permissions.xml` 按签名给 `seinfo`；再由 `seapp_contexts` 按 `user/seinfo/isPrivApp/name` 匹配 domain 与 data type。
- 例：`user=_app isPrivApp=true domain=priv_app`（`:161`）。
- **加分项**：匹配有优先级，越具体越先。

### Q6. `avc: denied` 一定是 SELinux 策略缺规则吗？
**常考厂商**：OPPO / 车厂
**考点**：label vs 策略
**答案**：
- 不一定；先看文件 label 是否正确（`ls -Z`），label 错就 `restorecon`，不是加 `.te`。
- `Installer.restoreconAppData`（`Installer.java:407`）负责安装时恢复 label。
- **加分项**：先 label、后策略，避免把策略放得过宽。

### Q7. 数据目录 owner 不对，怎么查？
**常考厂商**：华为 / 比亚迪
**考点**：UID 与数据目录
**答案**：
- `ls -lnZ /data/data/<包名>` 看 owner；应为 `userId*100000+appId`。
- `dumpsys package` 看 userId/appId；`UserHandle.getUid` 复核。
- **加分项**：owner 错多半是安装用户/UID 分配问题，不是文件系统损坏。

### Q8. 为什么两个 App 共享 UID 后权限也共享？
**常考厂商**：腾讯 / 阿里
**考点**：UID 是权限主体
**答案**：
- Android 权限按 UID 授予；共享 UID 后两个包是同一个 Linux 用户，运行时权限也按 UID 记录。
- **加分项**：共享 UID 不是「共享代码」，是「共享身份」。

### Q9. 预置 priv-app 的域为什么和普通 App 不同？
**常考厂商**：车厂 / 大疆
**考点**：isPrivApp
**答案**：
- `seapp_contexts` 有 `user=_app isPrivApp=true domain=priv_app`（`:161`），数据 type 是 `privapp_data_file`。
- 前提是包在 `/system/priv-app` 等特权目录，并且有 privapp 权限白名单。
- **加分项**：priv-app 不是「自动全权限」，仍受 `privapp-permissions` 白名单约束。

### Q10. 怎么判断一个问题是 PKMS 权限还是 SELinux？
**常考厂商**：小米 / 荣耀
**考点**：边界
**答案**：
- `dumpsys package` 看 runtime permission 的 `granted`；`pm grant` 失败是 PKMS/权限模型。
- `avc: denied` 是 SELinux；`ps -Z`/`ls -Z` 看域与 label。
- **加分项**：两者可以同时存在，先修 label/权限，再看策略。

---

## 5. 新手阅读指引

#### 第 1 步：读 UID 计算
- **读什么**：`Process.java:282/288/337/345`、`UserHandle.java:46/370-372`。
- **为什么读**：所有 owner/权限问题的地基。
- **答案要点**：per-user 偏移 100000；普通/隔离 UID 段。
- **自测问题**：user 10 的 appId 10123，UID 是多少？

#### 第 2 步：读 appId 分配
- **读什么**：`AppIdSettingMap.java:42/62/139-152`。
- **为什么读**：理解卸载后 appId 保留。
- **答案要点**：从 10000 找空位；耗尽抛异常。
- **自测问题**：为什么卸载后不立即复用 appId？

#### 第 3 步：读 SELinux 两张表
- **读什么**：`mac_permissions.xml:22`、`seapp_contexts:146/155/159/161`。
- **为什么读**：域与 label 的来源。
- **答案要点**：签名→seinfo；seinfo/priv-app→domain/type。
- **自测问题**：priv-app 的 domain 和 data type 分别是什么？

#### 第 4 步：动手验证
```bash
adb shell dumpsys package <包名> | grep -i -E "userId|shared|signatures"
adb shell ps -Z | grep <包名>
adb shell ls -lnZ /data/data/<包名>
adb logcat -b all | grep "avc: denied"
```

---

## 6. 边界说明

**深入分析**：
- UID/appId 计算、appId 分配、sharedUserId、isolatedProcess、seapp_contexts 与 PKMS 的交接。

**简要说明**：
- SELinux 策略语言、`neverallow`、`te` 宏只讲排查入口，不展开策略编译。
- `mac_permissions.xml` 的签名匹配细节只讲作用；具体证书由产品配置。
- 厂商 `sepolicy` 定制差异大，规则以设备上的 `seapp_contexts` 为准。

**明确不做**：
- 不建议为了绕过 `avc denied` 直接加宽泛 `allow`。
- 不建议新应用使用 sharedUserId。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["UID 与 SELinux"]
    SELF --> PKMS["PKMS 分配 appId 与写 seinfo"]
    SELF --> ZYG["Zygote setuid 与 setcon"]
    SELF --> SE["seapp_contexts 与 mac_permissions"]
    SELF --> INST["Installer restorecon 与数据目录"]
    SELF --> AMS["AMS 进程管理"]
    SELF --> VOLD["Vold 存储与目录"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| PKMS | appId/seinfo/priv-app | `AppIdSettingMap.java:42`、`PackageSetting.java:484` | 身份分配 |
| Zygote | setuid/setcon | `UserHandle.java:370`、`seapp_contexts` | 进程身份切换 |
| SELinux | domain/type | `seapp_contexts:146-161`、`mac_permissions.xml:22` | 访问控制 |
| Installer | 数据目录 label | `Installer.java:407` | restorecon |
| AMS | 进程记录 | `ProcessRecord` | 进程生命周期 |
| Vold | 存储挂载/配额 | `vold` | 数据目录所在卷 |

**逐模块业务说明**：
- **PKMS**：分配 appId、记录 sharedUserId/seinfo/isPrivApp；不直接 setuid。
- **Zygote**：fork 后按 UID 与域切换身份；失败会直接崩溃/拒绝启动。
- **SELinux**：按域限制文件/Binder/网络；`avc denied` 是最终执行者。
- **Installer**：创建数据目录并 restorecon；label 错先找它。
- **AMS**：维护进程与 UID 的映射；多用户切换时配合。
- **Vold**：提供 `/data` 挂载与配额；存储不足会影响安装。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 UID 当成「包的唯一 ID」**：同一包在不同用户下 UID 不同。
2. **以为 sharedUserId 只共享代码**：它共享的是身份、权限、数据。
3. **把 `avc denied` 都归因于策略**：label 错更常见。
4. **忽略 priv-app 白名单**：priv-app 不是自动全权限。
5. **用 `chmod/chown` 手改数据目录**：会被 restorecon/下次安装覆盖，且破坏沙箱。

### 8.2 调试入口

```bash
adb shell dumpsys package <包名> | grep -i -E "userId|shared|signatures|flags"
adb shell ps -Z | grep <包名>
adb shell ls -lnZ /data/data/<包名>
adb shell logcat -b all | grep -E "avc: denied|SELinux"
adb shell cmd package resolve-activity --brief <intent>
```

### 8.3 版本差异

- `UserHandle.PER_USER_RANGE` 长期是 100000；不要按 10000 算。
- Android 13 仍支持 sharedUserId，但新应用不建议。
- `seapp_contexts` 规则随 SELinux 版本变化；以设备 `/system/etc/selinux/` 或源码 `system/sepolicy/private/` 为准。

### 8.4 面试陷阱

- **陷阱**：「UID 一样就能互访」——还要过 SELinux 与权限。
- **陷阱**：「isolatedProcess 只是普通 Service」——它没有权限/存储。
- **高分思路**：先讲两层模型（UID + SELinux），再各给一条命令与源码锚点。

### 8.5 与其他专题的衔接

- 安装与 appId 分配见 `02_install`。
- Settings 中的包状态见 `05_settings`。
- 权限模型见 `06_permission`。
- 多用户见 `09_update_multiuser`。
- 故障树见 `14_troubleshooting`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | Linux 里每个进程有 UID、文件有 owner；Android 每个 App 是一个独立用户；App 装好后有 `/data/data/<包名>` 目录 | 不看本文能说出「为什么两个 App 默认读不到对方的数据」 | 答不出先补 1.1 的两层隔离表与 1.2 第 1 点 |
| 最近发展区（借力可学会） | `uid = userId * 100000 + appId` 的纯函数计算；appId 分配与保留；sharedUserId 的代价；isolatedProcess 的无权限沙箱；`mac_permissions.xml`→`seinfo`→`seapp_contexts`→`domain/type` 的两张表；`avc denied` 的 label 先行排查 | 借助 2.1-2.7 的代码锚点与 3 节时序图，能说清「PKMS 定你是谁、SELinux 定你能干什么」并算出某用户 UID | 先看 2.1/2.2/2.5 → 合上文档口述两层模型 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | SELinux 策略语言/`neverallow`/`te` 宏与策略编译、`mac_permissions.xml` 签名匹配细节、厂商 sepolicy 定制差异 | 知道它们属策略编译与产品配置边界即可，不要求能改 | 读第 6 章边界说明；后续看 `06_permission`、`09_update_multiuser`、`14_troubleshooting` |

**先行组织者（读前 30 秒）**：把 Android 沙箱想成「小区门禁两把锁」——第一把是门牌号（Linux UID）：PKMS 在入住时给每户发号，号按「楼栋×100000 + 户号」算，所以同一个人在主楼和工作楼是不同门牌；第二把是通行证（SELinux 域）：保安按你入住时的资料（签名→`seinfo`、是否特权区→`isPrivApp`）查表决定你能进哪些房间。两把锁都开了才能进门，任一把不对就是「进不去」。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `UserHandle.getUid` 行 370-372 的 `userId * PER_USER_RANGE + (appId % PER_USER_RANGE)`，以及 `Process.java` 行 282/288/337/345 的普通/隔离 UID 段。
2. `AppIdSettingMap` 行 42/62/139-152 的空位查找与 `No app IDs available`（行 147-150）；`PackageSetting.getSharedUserAppId` 行 484 保存共享 appId。
3. `seapp_contexts` 行 146/155/159/161 的四条典型规则与 `mac_permissions.xml` 行 22 的签名映射；`Installer.restoreconAppData` 行 407 负责安装时恢复 label。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 UID、seinfo、domain 这些词，把「为什么 App 之间互相隔离、又为什么会有 avc denied」讲明白。

**我的 30 秒人话版**：
> 手机给每个 App 建了一个独立的「小房间」：每个房间有门牌号（普通 App 号从 10000 到 19999，同一 App 在不同用户下门牌不同），房间钥匙只有房主和系统有；另外还有一套「通行证规则」，看你的签名和是不是系统预置的，决定你属于哪类住户、能去公共区域拿什么东西。有人想读别人房间的文件，第一道门牌就拦住了；就算门牌号对（比如两个 App 用同一把门牌），通行证规则仍会拦你。所以「打不开文件」先看门牌号和文件归属对不对，再看通行证是不是发错了，最后才怀疑规则本身写漏了。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 门牌号怎么算出来、自己能不能算 | `UserHandle.getUid` 行 370-372、`PER_USER_RANGE` 行 46；2.1 | 纯函数 `userId * 100000 + appId`，user 0 就是 appId，user 10 是 10×100000+appId |
| 门牌号用完了怎么办、卸载后能不能复用 | `AppIdSettingMap` 行 42/139-152，行 147-150 抛异常；2.2、Q2 | 从 10000 找空位、卸载不立即复用（防旧数据被新包继承），耗尽抛 `No app IDs available` |
| 为什么两个 App 共用一把门牌 | sharedUserId 机制，`PackageSetting.getSharedUserAppId` 行 484；2.3 | 共享的是身份/权限/数据，签名必须一致，否则 `INSTALL_FAILED_SHARED_USER_INCOMPATIBLE` |
| 「通行证规则」是哪两张表 | `mac_permissions.xml` 行 22 → `seapp_contexts` 行 146/155/159/161；2.5 | 第一张按签名打 `seinfo`，第二张按 `user/seinfo/isPrivApp/name` 选 `domain` 与 data `type` |

**本轮过关标准**：合上文档，能用「门牌号 + 通行证」讲清两层隔离，并会算 user 10 下 appId 10123 的 UID（1010123）。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：同一个包在手机主用户和工作资料里，为什么不能直接拿同一个 UID 去访问数据？
   - **答**：`getUid` 行 372 按 `userId * 100000 + appId` 偏移，同一包在 user 0 与 user 10 是两个不同的 Linux 用户；数据目录分别在 `/data/user/0/...` 与 `/data/user/10/...`，owner 必须等于对应用户的 UID，所以不能共用。
   - **源码证据**：2.1 行 73-82、2.7 表与验收口径、Q1。
2. **追问**：卸载后 appId 为什么不马上回收？什么时候会失败？
   - **答**：`AppIdSettingMap` 从 `mFirstAvailableAppId`（行 42，初值 `FIRST_APPLICATION_UID` 10000）找空位（行 139-152），卸载后保留 appId 避免新包继承旧包 `/data/data` 残留；表满时行 147-150 抛 `No app IDs available`。
   - **源码证据**：2.2 行 96-116、Q2。
3. **追问**：`avc: denied` 一定是策略缺规则吗？处理顺序是什么？
   - **答**：不一定。先判断 UID/owner，再 `ls -Z` 看 label，label 错用 restorecon（安装时 `Installer.restoreconAppData` 行 407 负责恢复），最后才考虑加 `.te` 规则；label 错比策略缺更常见。
   - **源码证据**：2.5 第 172-180 行分工表、2.6 行 192、Q6。
4. **追问**：sharedUserId 共享的是 appId，那跨用户也是同一个 UID 吗？
   - **答**：不是。sharedUserId 共享的是 appId 不是 `userId`；每个用户仍按 `userId×100000+appId` 偏移，所以工作资料下是 `10×100000+共享appId`（2.7 第 2 条误解）。
   - **源码证据**：2.7 行 204-208、2.3、Q3。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「同一个包的 UID 永远不变」→ 错。只在同一用户内成立，跨用户按 `PER_USER_RANGE` 偏移（1.1、2.1、2.7 第 1 条误解）。
- **反例 2**：「sharedUserId 只共享代码」→ 错。它共享身份、权限与数据，一个被攻破等于全部（8.1 第 2 点、Q3、Q8）。
- **反例 3**：「UID 一样就能互访」→ 错。还要过 SELinux 与运行时权限（8.4 陷阱、2.5 分工表）。
- **反例 4**：「isolatedProcess 走普通 App 的 UID 公式」→ 错。它使用 99000-99999 独立段，由 AMS/zygote 分配，实际以 `ps -Z` 为准（2.4、2.7 第 3 条误解）。
- **反例 5**：「`avc denied` 直接加宽泛 allow 最快」→ 错。先修 label，第 6 章明确不建议加宽泛 `allow`（2.6、Q6）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 把 `PER_USER_RANGE` 说成 10000，或算不出 `10×100000+10123` → 回看 2.1、2.7、Q1。
2. 把 PKMS 与 SELinux 的分工讲反（比如「PKMS 决定 domain」）→ 回看 1.1、2.5 分工表、Q5。
3. `avc denied` 只会说「加 .te 规则」，想不到先查 `ls -Z` 与 label → 回看 2.6、Q6、8.1 第 3 点。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一框架迁移到多用户/权限排障。

**三句话压缩版**：
1. **是什么**：Android 应用沙箱是两层叠加——PKMS 分配 appId 并用 `UserHandle.getUid` 算 UID（身份），SELinux 用 `mac_permissions.xml` + `seapp_contexts` 选域和文件类型（权限范围）。
2. **怎么走**：安装/扫描分配 appId（`AppIdSettingMap` 行 139-152）→ 写 `PackageSetting` 与 `seinfo`/`isPrivApp` → `getUid` 行 372 算 UID → zygote fork 时 `setuid`/`setcon` → `Installer.restoreconAppData` 行 407 恢复数据目录 label → 运行期按 domain 访问控制，违规则 `avc: denied`。
3. **为什么/边界**：UID 隔离是沙箱地基、per-user 偏移天然隔离数据、appId 保留防残留继承、sharedUserId 是历史兼容代价高；策略语言与 `neverallow`/厂商 sepolicy 属边界外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左画 APK → PKMS（`AppIdSettingMap 42/139` 发 appId + 记录 sharedUserId 484 / `isPrivApp` / `seinfo`）→ 中间 `UserHandle.getUid 372` 写出公式 `userId*100000+appId`，旁边标三段 UID（10000-19999、99000-99999、user10 按 10×100000+appId 偏移）→ 右侧两张表：`mac_permissions 22`（签名→seinfo）→ `seapp_contexts 146/155/159/161`（选 domain/type）→ 下接 zygote setuid/setcon → 进程与 `/data/data`（owner=UID、label=type）；底部画排障三连 `dumpsys package` → `ls -lnZ` → `ps -Z`/`logcat avc` 并标「先 label 后策略」。

**迁移题（换场景仍用同一框架）**：
- 问题：工作资料下某个 App 启动就报 `avc: denied`，且数据目录不可写，如何用本专题的两层模型给排查顺序？
- 参考思路：同——先确认身份层：`dumpsys package` 看 userId/appId，算出 `getUid` 行 372 期望值，与 `ls -lnZ /data/user/10/<包名>` 的 owner 对比；再确认通行证层：`ps -Z` 看 domain 是否与 `seapp_contexts` 预期一致、`ls -Z` 看 label；不同——多用户下 owner 必须是对应用户的 UID，且用了 `sharedUserId` 的包还要确认共享 appId 是否一致。
- **参考思路的正确性提示**：工作资料（user 10）的目录路径 `/data/user/10/<包名>` 来自 2.7 表；`pm list packages --user 10` 的用法见 2.7 验证命令，多用户安装流程细节回看 `09_update_multiuser`。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档写出 `uid = userId * 100000 + appId` 与三种 UID 段边界（行 282/288/337/345），并算出 user 11、appId 10123 的 UID。
2. 解释 `sharedUserId` 与 `isolatedProcess` 各自共享/隔离了什么，并说出 `INSTALL_FAILED_SHARED_USER_INCOMPATIBLE` 与 `FLAG_ISOLATED_PROCESS`（`ServiceInfo.java` 行 139）的出处。
3. 给定「App 读写 `/data/data/<包名>` 被拒且日志有 `avc: denied`」，按 2.6 写出「先 UID/owner → 再 label → 最后策略」的排查顺序与命令。

**回到原文补课路径**：
- UID 计算与分配：回看 2.1、2.2、Q1、Q2。
- 共享/隔离进程：回看 2.3、2.4、Q3、Q4。
- SELinux 两张表与排障：回看 2.5、2.6、2.7、Q5、Q6、Q7。
- 命令与陷阱：回看 8.2、8.3、8.4；衔接 `06_permission`、`09_update_multiuser`、`14_troubleshooting`、`18_debugging`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
