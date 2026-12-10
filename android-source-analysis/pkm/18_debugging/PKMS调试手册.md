# PKMS 调试手册（功能 18）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java`、`InstallPackageHelper.java`、`PackageInstallerSession.java`、`Settings.java`、`permission/PermissionManagerServiceImpl.java`、`RemovePackageHelper.java`。
> 一句话摘要：PKMS 调试不是背错误码，而是**先定位故障发生在「启动扫描 / 安装会话 / 解析校验 / 状态提交 / 查询过滤 / 权限签名 / dexopt」哪一层**，再用 `dumpsys package`、`pm`、logcat、packages.xml 与 EventLog 把证据闭环。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

PKMS 是「包」的唯一权威：开机扫描、APK 安装、组件注册、权限/签名、多用户状态、dexopt 都归它。它的调试难点不在命令少，而在**同一个现象可能落在不同层**：

| 层 | 负责 | 第一证据 |
|---|---|---|
| 启动扫描 | InitAppsHelper、ScanPackageUtils | `boot_progress_pms_*`、`logcat -s PackageManager` |
| 安装会话 | PackageInstallerService/Session | `pm list staged-sessions`、Session 日志 |
| 解析校验 | ParsingPackageUtils、签名 | `INSTALL_FAILED_*`、`PackageManager` 日志 |
| 状态提交 | InstallPackageHelper、Settings | packages.xml、`dumpsys package` |
| 查询过滤 | ComputerEngine、AppsFilter | `cmd package resolve-activity`、`dumpsys package` |
| 权限/签名 | PermissionManagerService | `dumpsys package` 权限段、`appops` |
| dexopt | DexOptHelper、Installer | `cmd package compile`、`dex2oat` 日志 |

### 1.2 为什么（Why）——为什么必须分层

1. **PKMS 有读/写两条路径**：`Computer` 快照读、`mLock` 写；很多「查不到」是快照/可见性，不是包没装。
2. **安装是两阶段**：会话封包/校验与 commit 分开；失败可能发生在 session、prepare、reconcile、commit 任一段。
3. **packages.xml 是内存状态的落盘**：文件对不代表内存对；反过来，手改文件可能被下一次写覆盖。
4. **权限与 SELinux 是两套门**：`checkPermission` 通过不代表 SELinux 允许；avc denied 要看 dmesg。
5. **dexopt 是异步/可延迟的**：安装成功不代表已编译，首次启动慢要看 dexopt 状态。

### 1.3 怎么做（How）

一句话：**先用 `dumpsys package` + `pm` 固定「包在不在、状态是什么、权限/签名是什么」；再用 logcat/EventLog 找失败阶段；最后才看 packages.xml、SELinux、dexopt。**

### 1.4 分层排障图

```mermaid
graph TD
    SYM["安装失败 组件找不到 权限拒绝 开机慢"]
    SCAN["启动扫描"]
    SESSION["安装会话"]
    PARSE["解析与签名"]
    COMMIT["状态提交"]
    QUERY["查询与可见性"]
    PERM["权限与 SELinux"]
    DEX["dexopt"]
    SYM --> SCAN
    SYM --> SESSION
    SYM --> PARSE
    SYM --> COMMIT
    SYM --> QUERY
    SYM --> PERM
    SYM --> DEX
```

---

## 2. 核心代码剖析

### 2.1 知识点一：PackageManagerService::dump 是 dumpsys 的入口

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java 行 6080 已实测
protected void dump(FileDescriptor fd, PrintWriter pw, String[] args) {
    // ...
}
```

**描述**：`dumpsys package` 走到这里，输出包摘要、权限、组件、签名、用户状态、安装器状态等。它是 PKMS 的第一份全局快照。

**调试意义**：先看包是否在 `mPackages`、`PackageSetting` 状态、`PackageUserState` 是否 installed、权限是否 granted。不要一上来就翻 packages.xml。

### 2.2 知识点二：main/构造/systemReady 决定「什么时候可用」

```java
// PackageManagerService.java 行 1447-1531 已实测（节选）
public static Pair<PackageManagerService, IPackageManager> main(Context context,
        Installer installer, DomainVerificationService domainVerificationService,
        boolean factoryTest, boolean onlyCore) {
    // ...
    PackageManagerService m = new PackageManagerService(injector, onlyCore, factoryTest,
            PackagePartitions.FINGERPRINT, Build.IS_ENG, Build.IS_USERDEBUG,
            Build.VERSION.SDK_INT, Build.VERSION.INCREMENTAL);          // 行 1529
    // ...
}
```

**描述**：`main` 只做装配；生产构造在 `:1740`（`:1637` 是测试专用），`systemReady` 在 `:4075`。开机扫描、Settings 读取都发生在构造阶段。

**调试意义**：开机卡住/服务未就绪，先看构造阶段与 `systemReady` 的日志；不要用 `dumpsys package` 的「结果」解释「还没起来」。

### 2.3 知识点三：安装三段 prepare/reconcile/commit

```java
// InstallPackageHelper.java 行 935-1031 已实测（节选）
private void installPackagesLI(List<InstallRequest> requests) {
    // preparePackageLI 行 1094
    // reconcilePackages
    // commitPackagesLocked 行 1925
    // executePostCommitSteps
}
```

**描述**：`prepare` 解析/验签/定 ABI；`reconcile` 检查同名包、共享 UID、split 依赖；`commit` 在 `mLock` 内更新 `mPackages`/Settings/组件索引。

**调试意义**：失败码要对应阶段：`INSTALL_FAILED_INVALID_APK` 多在 prepare；`INSTALL_FAILED_UPDATE_INCOMPATIBLE` 在签名比较；`INSTALL_FAILED_DUPLICATE_PERMISSION` 在 reconcile。

### 2.4 知识点四：PackageInstallerSession 的 commit/streamValidateAndCommit

```java
// PackageInstallerSession.java 行 1639/1829 已实测
public void commit(@NonNull IntentSender statusReceiver, boolean forTransfer) { ... }
private boolean streamValidateAndCommit() throws PackageManagerException { ... }
```

**描述**：`commit` 封包并校验；`streamValidateAndCommit` 做流式校验并置 committed，之后才投递安装消息。

**调试意义**：安装卡住先看 session 状态（`pm list staged-sessions`、`dumpsys package installer`），再看 commit 是否完成；不要只看 `pm install` 返回值。

### 2.5 知识点五：Settings 的原子写与备份

```java
// Settings.java 行 696-698 / 2450 / 2985 已实测
mSettingsFilename = new File(mSystemDir, "packages.xml");        // 696
mBackupSettingsFilename = new File(mSystemDir, "packages-backup.xml"); // 697
mPackageListFilename = new File(mSystemDir, "packages.list");    // 698
void writeLPr(@NonNull Computer computer) { ... }                // 2450
boolean readLPw(@NonNull Computer computer, @NonNull List<UserInfo> users) { ... } // 2985
```

**描述**：写 `packages.xml` 先写 backup，再 rename；读优先读主文件，失败回退 backup。

**调试意义**：packages.xml 损坏不要直接删；先备份，再按 `readLPw` 的回退逻辑恢复。手改文件后要确认内存是否重载。

### 2.6 知识点六：权限授予的校验链

```java
// PermissionManagerServiceImpl.java 行 1351/1551 已实测
public void grantRuntimePermission(String packageName, String permName, final int userId) { ... }
public void revokeRuntimePermission(String packageName, String permName, int userId, ...) { ... }
```

**描述**：运行时权限授予要走签名/权限定义/用户状态/固定权限等校验；失败可能是权限不存在、签名不匹配、用户不允许。

**调试意义**：`pm grant` 失败先看权限是否 declared、protectionLevel、目标用户；`checkPermission` 通过但实际拒绝，查 SELinux/appops。

### 2.7 知识点七：卸载与状态清理

```java
// RemovePackageHelper.java 行 121/232 已实测
public void removePackageLI(AndroidPackage pkg, boolean chatty) { ... }
public void removePackageDataLIF(PackageSetting deletedPs, ...) { ... }
```

**描述**：卸载先清组件索引/包状态，再删数据目录；`DELETE_KEEP_DATA` 会保留数据。

**调试意义**：卸载后残留数据/组件，先看 remove 链与 flags；不要直接删 `/data/data`。

---

## 3. 调试决策流程（Mermaid）

```mermaid
flowchart TD
    A["PKMS 异常"] --> B{"dumpsys package 有包吗"}
    B -->|没有| C["查安装会话/扫描/可见性"]
    B -->|有| D{"状态 installed 吗"}
    D -->|否| E["查多用户/PackageUserState"]
    D -->|是| F{"组件/权限/签名对吗"}
    F -->|否| G["查解析/权限/签名"]
    F -->|是| H{"dexopt/启动正常吗"}
    H -->|否| I["查 dexopt/存储/日志"]
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. `pm install` 返回成功但 App 没出现，怎么查？
**常考厂商**：小米 / OPPO / 车厂
**考点**：安装两阶段
**答案**：
- 先 `dumpsys package <包名>` 看是否 installed、对哪个用户 installed。
- 再看 `pm list staged-sessions` 与 `PackageInstallerSession.commit`（`:1639`）/`streamValidateAndCommit`（`:1829`）。
- 多用户下可能只装到某个用户；看 `PackageUserState`。
- **加分项**：`pm install` 成功只代表会话提交，不代表所有用户可见。

### Q2. `INSTALL_FAILED_UPDATE_INCOMPATIBLE` 怎么定位？
**常考厂商**：华为 / 荣耀
**考点**：签名比较
**答案**：
- 旧包与新包签名不一致；看 `SigningDetails.checkCapability`/`signaturesMatchExactly`。
- `dumpsys package` 的签名段对比；`PackageManagerServiceUtils.verifySignatures`（`:510`）。
- **加分项**：签名 lineage 允许轮换，但不是任意换签名。

### Q3. 组件在 APK 里，为什么 `resolve-activity` 找不到？
**常考厂商**：字节 / 腾讯
**考点**：查询/可见性
**答案**：
- 先看 `dumpsys package` 的组件是否注册；再看 `IntentResolver`/`ComputerEngine`。
- Android 11+ 包可见性（`<queries>`）会让 App 查不到别的包。
- **加分项**：`MATCH_DEFAULT_ONLY`、exported、intent-filter 都会影响结果。

### Q4. packages.xml 损坏能不能直接删？
**常考厂商**：车厂 / 通用
**考点**：Settings 恢复
**答案**：
- 不能直接删；先备份，再看 `Settings.readLPw`（`:2985`）是否回退 `packages-backup.xml`（`:697`）。
- 手改只在台架；量产走恢复/重刷。
- **加分项**：直接删会导致包状态丢失、开机重扫，甚至数据目录孤儿。

### Q5. 权限授予失败，怎么区分 PKMS 与 SELinux？
**常考厂商**：OPPO / 车厂
**考点**：两套门
**答案**：
- `pm grant`/`PermissionManagerServiceImpl.grantRuntimePermission`（`:1351`）失败看权限定义/签名/用户。
- `checkPermission` 通过但操作被拒，看 `dmesg | grep avc` 与 `ls -Z`。
- **加分项**：AppOps 是第三套门，`appops get` 要看。

### Q6. 开机扫描慢，怎么量化？
**常考厂商**：车厂 / 大疆
**考点**：boot_progress
**答案**：
- `logcat -b events | grep boot_progress_pms`（`EventLogTags.logtags:162-170`）。
- `dumpsys package` 的包数量、`/data/app` 大小、dexopt 状态。
- **加分项**：首次开机与 OTA 后扫描不同，不能拿二次开机数据对比。

### Q7. dexopt 失败怎么定位？
**常考厂商**：vivo / 车厂
**考点**：DexOptHelper/Installer
**答案**：
- `cmd package compile -m speed -f <pkg>` 看返回；`logcat -s dex2oat`/`installd`。
- `DexOptHelper.performDexOptTraced`（`:409`）、`Installer.dexopt`（`:611`）。
- **加分项**：存储不足、ABI 不匹配、profile 损坏都会失败。

### Q8. 多用户下 App 数据目录权限不对，怎么查？
**常考厂商**：车厂 / 通用
**考点**：per-user 状态
**答案**：
- `dumpsys package <pkg>` 看每个用户 installed；`PackageUserState`。
- `ls -lZ /data/user/<id>/<pkg>` 看 uid/SELinux。
- **加分项**：`pm install --user` 与 `installExistingPackageAsUser` 不同。

### Q9. 现场只有 bugreport，怎么快速定位 PKMS？
**常考厂商**：通用
**考点**：bugreport 证据
**答案**：
- 先搜 `PackageManager`/`INSTALL_FAILED`/`avc`/`boot_progress_pms`。
- `dumpsys package` 段看包状态；`packages.xml` 段看落盘。
- **加分项**：bugreport 是时间切片，先定时间窗再 correlation。

### Q10. PKMS 调试最容易犯的错？
**常考厂商**：通用
**考点**：方法论
**答案**：
- 把 `dumpsys package` 当实时日志；它是快照。
- 把「查询不到」当「没安装」；可能是可见性/多用户。
- 手改 packages.xml 不备份。
- **加分项**：先固定「包在不在、对哪个用户、什么状态、什么权限/签名」。

---

## 5. 新手阅读指引

#### 第 1 步：建立分层
- **读什么**：本文 1.1-1.4；`pkm/01_architecture`。
- **为什么读**：不建立分层，错误码会乱归因。
- **答案要点**：扫描、会话、解析、提交、查询、权限、dexopt。
- **自测问题**：`INSTALL_FAILED_UPDATE_INCOMPATIBLE` 属于哪层？

#### 第 2 步：读 dump 与安装链
- **读什么**：`PackageManagerService.java:6080/1447/1740/4075`、`InstallPackageHelper.java:935/1094/1925`。
- **为什么读**：这是最常用的两条证据链。
- **答案要点**：dump 是快照；安装三段。
- **自测问题**：`pm install` 成功为什么 App 可能不出现？

#### 第 3 步：读 Settings/权限
- **读什么**：`Settings.java:696-698/2450/2985`、`PermissionManagerServiceImpl.java:1351/1551`。
- **为什么读**：packages.xml 与权限是高频现场问题。
- **答案要点**：原子写/备份；权限三套门。
- **自测问题**：packages.xml 损坏第一步做什么？

#### 第 4 步：动手
```bash
adb shell dumpsys package <pkg>
adb shell pm path <pkg>
adb shell pm list staged-sessions
adb shell cmd package compile -m speed -f <pkg>
```

---

## 6. 边界说明

**深入分析**：dump、安装三段、Session、Settings、权限、卸载。

**简要说明**：installd 内部、内核存储、SELinux 策略细节只给排查入口。

**明确不做**：不直接删 packages.xml；不把快照当时间线；不编造错误码。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["PKMS 调试"]
    SELF --> APP["App 安装/查询"]
    SELF --> INST["PackageInstaller 与 Session"]
    SELF --> SET["Settings 与 packages.xml"]
    SELF --> PERM["PermissionManager"]
    SELF --> DEX["DexOptHelper 与 Installer"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理业务 |
|---|---|---|---|
| App/Shell | 安装、查询、权限 | `pm`、`PackageManager` | 发起请求 |
| PackageInstaller | 会话/提交 | `PackageInstallerSession` | 流式安装 |
| Settings | 持久化 | `packages.xml`/backup | 状态落盘 |
| Permission | 授予/校验 | `PermissionManagerServiceImpl` | 权限门 |
| dexopt | 编译 | `DexOptHelper`/`Installer` | 代码优化 |

---

## 8. 教学专家补充

### 8.1 三个真实故障案例

**案例 A：安装成功但 Launcher 不显示**
- 证据：`dumpsys package` 显示 installed，但 `resolve-activity` 找不到；用户 0 可见性/组件 exported 异常。
- 根因：包可见性/多用户/组件未注册。
- 处理：查 `<queries>`、用户 installed、组件表。
- 验证：`cmd package resolve-activity` 命中。

**案例 B：开机卡在 PKMS 扫描**
- 证据：`boot_progress_pms_start` 有、`pms_scan_end` 无；logcat `PackageManager` 停在某目录。
- 根因：某个 APK 解析失败/存储 IO/SELinux。
- 处理：查 `dmesg`/`avc`、坏 APK、`/data/app` 状态。
- 验证：扫描完成，`sys.boot_completed`。

**案例 C：权限授予成功但功能仍拒绝**
- 证据：`pm grant` 成功，`checkPermission` 通过，但 `dmesg` 有 `avc: denied`。
- 根因：SELinux 域/标签不允许。
- 处理：补 sepolicy 或修文件标签；不要只重复 grant。
- 验证：avc 消失，功能恢复。

### 8.2 命令速查

| 目的 | 命令 |
|---|---|
| 包状态 | `dumpsys package <pkg>` |
| 全量摘要 | `dumpsys package packages` |
| 路径 | `pm path <pkg>` |
| 安装 | `pm install -r -d <apk>` |
| 会话 | `pm list staged-sessions` |
| 权限 | `pm grant/revoke`、`appops get` |
| dexopt | `cmd package compile -m speed -f <pkg>` |
| 日志 | `logcat -s PackageManager PackageInstaller` |

### 8.3 易错点

1. **`dumpsys package` 是快照**，不是实时日志。
2. **`pm install` 成功 ≠ 所有用户可见**。
3. **`checkPermission` 通过 ≠ SELinux 允许**。
4. **packages.xml 不能直接删**。
5. **首次开机/OTA 扫描与二次开机不可直接对比**。


### 8.4 Android 14-16 对 PKMS 调试的影响

| 版本 | 变化 | 调试影响 |
|---|---|---|
| Android 14 | update ownership、安装约束 API、32 位应用提示、SDK Runtime | 安装被拒可能不是签名，而是 installer/ownership 约束 |
| Android 15 | app archiving：`PackageArchiver`、`requestArchive/requestUnarchive`、`installPackageArchived`、`ArchivedPackageInfo`；16KB 页 | 「已卸载但 Launcher 还有」要区分 archived 与 uninstalled；16KB 影响 native 库加载 |
| Android 16 | update ownership 收紧、受限备份、16KB 普及 | 安装/更新失败先看 ownership 与备份策略，不要只查签名 |

**口径**：以上基于公开 AOSP/官方文档，非 Android 13 基线实测；新版不写行号。详见 `pkm/17_version_diff`。

### 8.5 日志字段怎么读

PKMS 日志字段多但稳定，按下面几类抓：

| 字段/关键字 | 出处 | 含义 | 误判点 |
|---|---|---|---|
| `PackageManager` + `Package ...` | logcat | 扫描/解析/安装进度 | 不代表最终成功 |
| `INSTALL_FAILED_*` | PackageManager | 安装失败码 | 先对应 prepare/reconcile/commit 阶段 |
| `PackageInstallerSession` | logcat | 会话状态 | 会话提交 ≠ 所有用户可见 |
| `packages.xml`/`packages-backup.xml` | Settings | 持久化 | 文件对不代表内存对 |
| `boot_progress_pms_*` | EventLog | 扫描阶段 | 缺失才是卡住，不是耗时长 |
| `avc: denied` | dmesg | SELinux | 不是 PKMS 权限拒绝 |

**读法**：先用 `dumpsys package` 定状态，再用 logcat 定阶段，最后用 packages.xml/SELinux 解释落盘与访问；不要把三层混在一起。

### 8.6 调试检查清单

1. 包名是否写对？`pm path` 能找到 APK 吗？
2. `dumpsys package` 的 installed 对哪个用户？
3. 安装失败码对应 prepare/reconcile/commit 哪一段？
4. `pm list staged-sessions` 有卡住的会话吗？
5. 签名/版本/共享 UID 是否冲突？
6. 权限是 declared/granted/AppOps/SELinux 哪一层拒绝？
7. packages.xml 是否需要备份/恢复？不要直接删。
8. 组件查询是否被包可见性/exported/intent-filter 限制？
9. dexopt 是否完成？存储是否足够？
10. bugreport 的时间窗与复现时间对得上吗？


### 8.7 十分钟现场排障剧本

1. **固定现象**：装不上/装完不显示/组件找不到/权限拒绝/开机慢。
2. **查包**：`pm path`、`dumpsys package <pkg>`，确认包名与用户。
3. **查状态**：installed/enabled/stopped/hidden；多用户逐个看。
4. **查安装链**：`pm list staged-sessions`；logcat 的 Session/InstallPackageHelper。
5. **查失败码**：`INSTALL_FAILED_*` 对应 prepare/reconcile/commit。
6. **查签名**：`dumpsys package` 签名段；升级是否同签名/lineage。
7. **查权限**：declared/granted/AppOps/SELinux 四层逐一排除。
8. **查组件**：`cmd package resolve-activity`/`query-services`；exported/intent-filter/可见性。
9. **查 dexopt/存储**：`cmd package compile`、`df -h /data`。
10. **留证**：dumpsys + logcat + packages.xml 副本 + dmesg，按时间窗归档。


### 8.8 dumpsys 字段速查

| 段落 | 含义 | 异常时说明什么 |
|---|---|---|
| `Packages` | 包摘要 | 缺包查扫描/安装 |
| `Package [name]` | 单包详情 | installed/version/signing |
| `User 0`/`User 10` | 用户态 | 多用户可见性 |
| `grantedPermissions` | 已授权限 | 权限拒绝定位 |
| `signatures` | 签名 | 升级冲突 |
| `installer` | 安装器/会话 | 卡住会话 |

> `dumpsys package` 输出大，先落文件再 grep 包名/关键字。


### 8.9 三条误判提醒

1. **装完不等于所有用户可见**：多用户/archived/disabled 都会让 Launcher 不显示。
2. **权限授予成功不等于功能可用**：AppOps、SELinux、文件标签是另外三道门。
3. **packages.xml 正常不等于内存状态正常**：运行态以 `dumpsys package` 为准，文件只是落盘。

4. **安装失败码不是根因**：同一个 `INSTALL_FAILED_*` 可能来自不同阶段，必须结合 logcat 与 session 状态判断。

5. **多用户/archived 状态要分开看**：installed、enabled、archived、hidden 是不同维度，不能用一个「已安装」概括。

6. **日志时间窗要对齐**：bugreport/logcat 与复现时间不一致时，先校时再分析。
