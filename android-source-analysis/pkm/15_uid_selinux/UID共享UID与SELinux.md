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

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
