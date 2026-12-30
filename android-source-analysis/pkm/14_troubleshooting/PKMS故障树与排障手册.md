# PKMS 故障树与排障手册（功能 14）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 深度案例库：本文是「症状速查表」；10 个从发现、取证到修复的完整模拟故障复盘见 [perf_debug 深度案例库](../../perf_debug/06_deep_cases/README.md)。

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`PackageManagerService.java`、`InstallPackageHelper.java`、`PackageInstallerSession.java`、`Settings.java`、`PermissionManagerServiceImpl.java`、`PackageManagerShellCommand.java`、`ScanPackageUtils.java`、`PackageManagerServiceUtils.java`。
> 一句话摘要：PKMS 排障的关键不是背错误码，而是**先定位故障发生在「启动扫描 / 安装会话 / 解析校验 / 状态提交 / 查询过滤 / 权限签名 / dexopt」哪一层，再用对应证据（EventLog、logcat、dumpsys、packages.xml、pm 命令）闭环**；本手册按症状组织，每个症状都给「层 → 命令 → 日志关键字 → 根因 → 处理」。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

这不是某个函数，而是一套**现场排障方法论**。PKMS 的问题表面看都是「App 装不上 / 起不来 / 找不到」，实际可能落在七个完全不同的层：

| 层 | 典型问题 | 第一手证据 |
|---|---|---|
| 启动扫描 | 开机卡住、boot loop、预置应用不生效 | `logcat -b events` 的 `boot_progress_pms_*`、`PackageManager` 日志 |
| 安装会话 | `pm install` 失败、session 卡在 pending | `pm list staged-sessions`、`dumpsys package`、`PackageInstallerSession` 日志 |
| 解析校验 | `INSTALL_PARSE_FAILED_*`、split 不匹配 | `PackageParser`/`ParsingPackageUtils` 日志、`aapt dump badging` |
| 状态提交 | packages.xml 损坏、重启后包消失 | `/data/system/packages.xml`、`packages-backup.xml` |
| 查询过滤 | 组件找不到、隐式 Intent 不匹配 | `cmd package resolve-activity`、`dumpsys package` |
| 权限/签名 | 权限拒绝、签名不一致 | `dumpsys package`、`avc denied`、`SigningDetails` 日志 |
| dexopt/存储 | 首次启动慢、`INSTALL_FAILED_INSUFFICIENT_STORAGE` | `cmd package compile`、`df`、`dumpsys package dexopt` |

### 1.2 为什么（Why）——6 个排障原则

1. **先读后写**：PKMS 的状态集中在 `packages.xml`，任何删除/手改都可能让设备起不来；先备份、再操作。
2. **先证据后结论**：`dumpsys package` 的 `versionCode`、`codePath`、`flags`、`pkgFlags`、`signatures` 比「我觉得」可靠。
3. **按层隔离**：安装失败先看是「会话没提交」「解析失败」「签名失败」还是「存储不足」，不要一上来重刷系统。
4. **时间线优先**：开机问题看 EventLog 的 `boot_progress_pms_*` 与 `SystemServer` 时间戳，能快速判断是扫描慢、Settings 读失败还是 dexopt 卡住。
5. **可复现才可修**：记录 `pm install` 完整命令、APK 的 `aapt dump badging`、设备 build fingerprint；否则只能猜。
6. **保留逃生通道**：改 packages.xml 前 `adb pull` 备份；boot loop 时优先 `adb shell` + recovery，不要直接清 data。

### 1.3 怎么做（How）

一句话：**先用「症状 → 层」表定位，再采集该层的证据（EventLog/logcat/dumpsys/packages.xml/pm 命令），对照源码里的失败分支找根因，最后用最小改动验证并回退**。第 2 章逐症状展开，第 3 章给决策树。

### 1.4 排障总图

```mermaid
graph TD
    SYM["症状"]
    BOOT["开机卡住或 boot loop"]
    INST["装不上或更新失败"]
    QUERY["组件找不到"]
    PERM["权限拒绝"]
    SIGN["签名不匹配"]
    DEX["dexopt 或存储"]
    USER["多用户下 App 不见"]
    SYM --> BOOT
    SYM --> INST
    SYM --> QUERY
    SYM --> PERM
    SYM --> SIGN
    SYM --> DEX
    SYM --> USER
    BOOT --> EV["EventLog 与 logcat"]
    INST --> PM["pm 与 dumpsys package"]
    QUERY --> RES["cmd package resolve-activity"]
    PERM --> AVC["dumpsys package 与 avc denied"]
    SIGN --> SIG["signatures 与 INSTALL_FAILED_UPDATE_INCOMPATIBLE"]
    DEX --> CMP["cmd package compile 与 df"]
    USER --> UST["dumpsys package --user"]
```

**评述**：图中每个分支都对应一组命令；不要跨层猜。比如「组件找不到」先看 `resolve-activity` 的结果，而不是先怀疑 PKMS 扫描。

---

## 2. 核心代码剖析

### 2.1 知识点一：开机卡住 / boot loop

**先看时间线**。PKMS 启动会写 EventLog：

```bash
adb logcat -b events | grep -E "boot_progress_pms|boot_progress_system_run"
adb logcat -b all | grep -E "PackageManager|PackageManagerService|Settings"
adb shell dmesg | tail -100
```

`PackageManagerService.main`（`PackageManagerService.java:1447`）→ 生产构造（`:1740`）→ `InitAppsHelper.initSystemApps`（`InitAppsHelper.java:189`）→ `scanDirTracedLI`（`:396`）→ `systemReady`（`:4075`）。

**常见根因与处理**：

| 现象 | 证据 | 根因 | 处理 |
|---|---|---|---|
| 卡在开机动画，EventLog 停在 `boot_progress_pms_start` | logcat 无 `pms_scan_*` 后续 | 扫描目录里有坏 APK、权限/SELinux 拒绝、存储挂载失败 | 拔掉外置存储；`adb shell ls -Z /system/priv-app`；看 `avc denied` |
| `packages.xml` 解析异常后反复重启 | logcat `Reading from backup settings file` / `Settings` 异常 | packages.xml 写坏 | 先 `adb pull /data/system/packages.xml` 与 backup；不要直接删 |
| 预置 App 导致 boot loop | `PackageManager: Failed to parse ...` | 预置 APK 清单/签名/ABI 不合法 | 从镜像移除该 APK，或修 Android.bp/mk 后重刷 |
| `systemReady` 卡住 | `boot_progress_pms_ready` 未出现 | 权限策略/默认授予/域验证阻塞 | 看 `PermissionManagerService`、`DomainVerification` 日志 |

**注意**：`packages.xml` 损坏时，`Settings.readLPw`（`Settings.java:2985`）会优先读 `packages-backup.xml`（`:2987-3000`）；如果 backup 也没有，才会走首次开机路径。手动删除主文件前必须先备份，否则用户安装状态全丢。

### 2.2 知识点二：安装失败（INSTALL_FAILED_*）

安装主链：

`PackageInstallerService.createSession`（`PackageInstallerService.java:598`）→ `PackageInstallerSession.commit`（`PackageInstallerSession.java:1639`）→ `streamValidateAndCommit`（`:1829`）→ `InstallPackageHelper.installPackagesLI`（`:935`）→ `preparePackageLI`（`:1094`）→ `commitPackagesLocked`（`:1925`）。

**先确认失败阶段**：

```bash
adb shell pm install -r -d /data/local/tmp/app.apk
adb logcat -s PackageManager PackageInstaller InstallPackageHelper
adb shell dumpsys package <包名> | head -60
```

| 错误码 | 常见根因 | 处理 |
|---|---|---|
| `INSTALL_FAILED_ALREADY_EXISTS` | 已安装且未加 `-r` | `pm install -r` |
| `INSTALL_FAILED_INVALID_APK` | APK 损坏、清单非法、split 缺 base | `aapt dump badging`；检查 split 是否齐全 |
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` | 签名不一致 | 用同一签名重签；或先卸载（会丢数据） |
| `INSTALL_FAILED_VERSION_DOWNGRADE` | versionCode 更低 | `-d` 允许降级；确认业务允许 |
| `INSTALL_FAILED_INSUFFICIENT_STORAGE` | `/data` 不足 | `df -h /data`；清缓存/扩容 |
| `INSTALL_FAILED_NO_MATCHING_ABIS` | APK 不含设备 ABI | 检查 `lib/` 与 `ro.product.cpu.abilist` |
| `INSTALL_FAILED_DEXOPT` | dex 校验/编译失败 | 看 `dex2oat` 日志；检查 APK dex |
| `INSTALL_PARSE_FAILED_*` | 清单/资源解析失败 | `aapt dump xmltree`；检查 minSdk/targetSdk |
| `INSTALL_FAILED_MISSING_SHARED_LIBRARY` | 依赖共享库不存在 | 检查 `<uses-library>` 与设备库 |
| `INSTALL_FAILED_USER_RESTRICTED` | 用户限制/设备策略 | 检查 `UserManager` 限制与 `DISALLOW_INSTALL_APPS` |

**Session 卡住**：

```bash
adb shell pm list staged-sessions
adb shell dumpsys package | grep -A20 "Active install sessions"
adb shell pm install-abandon <sessionId>
```

`PackageInstallerSession.commit` 之后如果校验失败，会 `destroy()` 并回调失败；不会留下半安装包。若 session 一直 pending，优先看 `PackageInstallerService` 与 `PackageHandler` 日志。

### 2.3 知识点三：组件找不到 / 隐式 Intent 不匹配

**先查解析结果**：

```bash
adb shell cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER <包名>
adb shell cmd package query-activities -a android.intent.action.VIEW -d https://example.com
adb shell cmd package query-services -a com.example.ACTION
adb shell dumpsys package <包名> | grep -A40 "Activities:"
```

**分层判断**：

| 现象 | 证据 | 根因 |
|---|---|---|
| 显式组件启动失败 | `dumpsys package` 没有该组件 | 清单未声明/被 `tools:node` 移除/包未安装 |
| 隐式 Intent 无结果 | `query-activities` 为空 | intent-filter 不匹配、`exported=false`、包可见性过滤 |
| 有结果但启动到别的 App | `resolve-activity` 返回其他包 | priority/具体度/默认应用偏好 |
| 系统 App 看不到 | `dumpsys package` 有但查询无 | `AppsFilter` 包可见性、`<queries>` 缺失 |

源码入口：`ComputerEngine.queryIntentActivitiesInternal`（`ComputerEngine.java:513`）、`IntentResolver.queryIntent`（`IntentResolver.java:453`）、`AppsFilterBase.shouldFilterApplication`（`AppsFilterBase.java:313`）。

### 2.4 知识点四：权限拒绝 / 签名不匹配

**权限拒绝**：

```bash
adb shell dumpsys package <包名> | grep -A30 "runtime permissions"
adb shell pm list permissions -g -d
adb logcat -b all | grep -E "avc: denied|Permission Denial"
```

- 运行时权限：看 `granted=true/false`、`flags`；`PermissionManagerServiceImpl.grantRuntimePermission`（`:1351`）/`revokeRuntimePermission`（`:1551`）。
- 签名权限：定义方与使用方签名必须一致；看 `<permission android:protectionLevel="signature">`。
- SELinux：`avc: denied` 不是 PKMS 权限，需查 `seapp_contexts` 与对应 `*.te`；详见专题 15。

**签名不匹配**：

```bash
adb shell dumpsys package <包名> | grep -A5 "signatures"
apksigner verify --print-certs app.apk
```

`PackageManagerServiceUtils.verifySignatures`（`:510`）比较新旧签名；`SigningDetails.checkCapability`（`:622`）处理签名轮换。失败通常是「换了签名证书」「debug/release 混装」「v2/v3 方案不一致」。

### 2.5 知识点五：dexopt 失败 / 存储不足 / 多用户 App 不见

**dexopt**：

```bash
adb shell cmd package compile -m speed -f <包名>
adb shell dumpsys package dexopt | grep -A10 <包名>
adb logcat -s dex2oat OatFileAssistant
```

`DexOptHelper.performDexOptTraced`（`:409`）→ `PackageDexOptimizer.performDexOpt`（`:216`）→ `Installer.dexopt`（`Installer.java:611`）。失败常见于：APK dex 损坏、`/data` 不足、编译过滤器与设备不匹配。

**存储不足**：

```bash
adb shell df -h /data
adb shell du -sh /data/app/* | sort -h | tail
```

**多用户下 App 不见**：

```bash
adb shell pm list packages --user 10
adb shell dumpsys package <包名> | grep -A10 "User 10"
adb shell pm install-existing --user 10 <包名>
```

用户态在 `PackageUserStateImpl`（`:47`）里，`installed/enabled/stopped/hidden` 按 userId 分开；「主用户有、工作资料没有」通常是没给该用户安装，不是包损坏。

### 2.6 知识点六：现场证据采集脚本

```bash
#!/system/bin/sh
# 在设备上执行，输出到 /data/local/tmp/pkms_dump
OUT=/data/local/tmp/pkms_dump
mkdir -p $OUT
dumpsys package > $OUT/dumpsys_package.txt
dumpsys package packages > $OUT/dumpsys_packages.txt
pm list packages -f > $OUT/pm_list.txt
pm list staged-sessions > $OUT/staged.txt 2>&1
logcat -b all -d > $OUT/logcat_all.txt
dmesg > $OUT/dmesg.txt 2>&1
cp /data/system/packages.xml $OUT/ 2>/dev/null
cp /data/system/packages-backup.xml $OUT/ 2>/dev/null
ls -lZ /data/system/packages*.xml > $OUT/packages_ls.txt 2>&1
```

**采集原则**：先只读；`packages.xml` 只在 root 下拷贝，不改原文件；日志按时间窗口截取，避免几十 MB。

---

## 3. 执行流程（Mermaid 决策树）

```mermaid
flowchart TD
    S["出现症状"] --> Q1{"能开机吗"}
    Q1 -->|不能| B["看 EventLog boot_progress_pms 与 logcat"]
    Q1 -->|能| Q2{"是安装问题吗"}
    Q2 -->|是| I["看 pm 错误码与 session 状态"]
    Q2 -->|否| Q3{"是组件或权限吗"}
    Q3 -->|组件| R["resolve-activity 与 dumpsys package"]
    Q3 -->|权限| P["runtime permission 与 avc denied"]
    R --> F["按层修复并复测"]
    P --> F
    I --> F
    B --> F
```

**评述**：决策树只做「先去哪一层」；真正的根因仍要回到源码分支。比如 `INSTALL_FAILED_INVALID_APK` 可能死在 `preparePackageLI`，也可能死在 `scanPackageOnlyLI`。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. PKMS 开机卡住，第一步看什么？
**常考厂商**：小米 / OPPO / 比亚迪
**考点**：启动时间线
**答案**：
- `adb logcat -b events | grep boot_progress_pms`，看停在 `pms_start`、`pms_scan_*` 还是 `pms_ready`。
- 再看 `logcat -b all` 的 `PackageManager`/`Settings` 异常与 `dmesg` 存储错误。
- **加分项**：`PackageManagerService.main` 1447 → 生产构造 1740 → `InitAppsHelper.initSystemApps` 189。

### Q2. `INSTALL_FAILED_UPDATE_INCOMPATIBLE` 怎么排查？
**常考厂商**：字节 / 腾讯
**考点**：签名一致性
**答案**：
- `dumpsys package` 看 `signatures`，`apksigner verify --print-certs` 看新包证书。
- `PackageManagerServiceUtils.verifySignatures` 510 比较新旧签名；轮换场景看 `SigningDetails.checkCapability` 622。
- **加分项**：debug/release 证书混装是最常见原因，不一定是代码问题。

### Q3. 组件明明在 APK 里，为什么 `resolve-activity` 找不到？
**常考厂商**：美团 / 阿里
**考点**：Intent 解析与可见性
**答案**：
- 先 `dumpsys package` 看组件是否注册；再看 `exported` 与 intent-filter。
- `ComputerEngine.queryIntentActivitiesInternal` 513 → `IntentResolver.queryIntent` 453 → `AppsFilterBase.shouldFilterApplication` 313。
- **加分项**：Android 11+ 包可见性会让「有组件但查不到」成为正常行为，需要 `<queries>`。

### Q4. packages.xml 损坏后能不能直接删？
**常考厂商**：车厂 / Tier1
**考点**：Settings 恢复机制
**答案**：
- 不能直接删。`Settings.readLPw` 2985 会优先读 `packages-backup.xml`；直接删会丢全部安装状态。
- 先 `adb pull` 主文件与 backup，再分析 XML 哪一段坏；必要时用 backup 替换主文件。
- **加分项**：写入是「备份 → 新文件 → fsync → 删备份」；backup 存在说明上次写失败。

### Q5. `pm install` 返回成功但 App 没出现，为什么？
**常考厂商**：vivo / 荣耀
**考点**：多用户与包状态
**答案**：
- `pm list packages --user <id>` 看目标用户是否安装；`dumpsys package` 看 `User <id>` 段。
- `PackageUserStateImpl` 47 按用户存 `installed/enabled/stopped`。
- **加分项**：`pm install --user` 与 `install-existing --user` 的区别要讲清。

### Q6. 权限授予失败，怎么区分是 PKMS 还是 SELinux？
**常考厂商**：华为 / 小米
**考点**：权限模型边界
**答案**：
- `dumpsys package` 看 runtime permission 的 `granted`；`pm grant` 返回错误是 PKMS/权限模型。
- `avc: denied` 是 SELinux，查 `seapp_contexts` 与 `.te`，不是 `PermissionManagerService`。
- **加分项**：`PermissionManagerServiceImpl.grantRuntimePermission` 1351 只改权限状态，不负责 SELinux 放行。

### Q7. dexopt 失败怎么定位？
**常考厂商**：OPPO / 传音
**考点**：dexopt 链路
**答案**：
- `cmd package compile -m speed -f <包名>` 复现；`dumpsys package dexopt` 看状态。
- `DexOptHelper.performDexOptTraced` 409 → `PackageDexOptimizer.performDexOpt` 216 → `Installer.dexopt` 611。
- **加分项**：`/data` 不足、dex 损坏、编译器过滤器不匹配是三大原因。

### Q8. 开机扫描慢，怎么量化？
**常考厂商**：车厂 / 大疆
**考点**：扫描性能
**答案**：
- `logcat -b events` 的 `boot_progress_pms_scan_*` 时间戳；`perfetto` 看 `PackageManager` trace。
- `InitAppsHelper.scanDirTracedLI` 396 按目录串行/并行；APK 数量、签名校验、dexopt 是主要成本。
- **加分项**：先量化再裁剪预置包，不要凭感觉删。

### Q9. 多用户下 App 数据目录权限不对，怎么查？
**常考厂商**：华为 / 车厂
**考点**：UID 与数据目录
**答案**：
- `dumpsys package` 看 userId/appId；`ls -lZ /data/data/<包名>` 看 owner 与 SELinux label。
- `UserHandle.getUid` 370：`userId * 100000 + appId`；`Process.FIRST_APPLICATION_UID` 282。
- **加分项**：owner 错是 UID 分配/安装用户问题；label 错是 `seapp_contexts`/`restorecon` 问题。

### Q10. 现场只能拿到 bugreport，怎么快速定位 PKMS 问题？
**常考厂商**：阿里 / 腾讯
**考点**：证据链
**答案**：
- 先看 `bugreport` 里的 `dumpsys package`、`logcat`、`packages.xml`、`df`。
- 按「症状 → 层」表定位，再看对应源码分支。
- **加分项**：先只读、后操作；任何修改前备份 packages.xml。

---

## 5. 新手阅读指引

#### 第 1 步：建立「症状 → 层」表
- **读什么**：本文 1.1 与 1.4。
- **为什么读**：避免一上来就重刷系统。
- **答案要点**：启动/安装/解析/状态/查询/权限/存储七层。
- **自测问题**：`INSTALL_FAILED_INVALID_APK` 最可能在哪一层？

#### 第 2 步：读安装主链
- **读什么**：`PackageInstallerSession.java:1639/1829`、`InstallPackageHelper.java:935/1094/1925`。
- **为什么读**：安装失败码都对应这些分支。
- **答案要点**：会话 → 封包 → 校验 → prepare → reconcile → commit。
- **自测问题**：`streamValidateAndCommit` 失败后会不会留下半安装包？

#### 第 3 步：读 Settings 恢复
- **读什么**：`Settings.java:696-698/2985/2450`。
- **为什么读**：boot loop 最常见的可修点。
- **答案要点**：backup 优先、原子写、首次开机路径。
- **自测问题**：直接删 packages.xml 会丢什么？

#### 第 4 步：动手验证
```bash
adb shell dumpsys package <包名>
adb shell cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER
adb shell pm list staged-sessions
adb logcat -b events | grep boot_progress_pms
```

---

## 6. 边界说明

**深入分析**：
- PKMS 启动、安装、解析、Settings、权限、签名、dexopt 的失败分支与证据。

**简要说明**：
- SELinux 策略细节只讲排查入口，具体 `.te` 规则见专题 15。
- 存储硬件故障、文件系统损坏只给 `dmesg`/`fsck` 方向，不展开内核。
- 厂商私有 `PmsExt` 只标注可能插入点，不猜测实现。

**明确不做**：
- 不建议在生产设备上直接删 `packages.xml`。
- 不把 `dumpsys package` 的输出当成唯一事实；要结合 logcat 时间线。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["PKMS 排障"]
    SELF --> SS["SystemServer 启动"]
    SELF --> INST["PackageInstaller 与 InstallPackageHelper"]
    SELF --> SET["Settings 与 packages.xml"]
    SELF --> PERM["PermissionManagerService"]
    SELF --> IDF["IntentResolver 与 AppsFilter"]
    SELF --> DEX["DexOptHelper 与 Installer"]
    SELF --> LOG["logcat EventLog dumpsys"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| SystemServer | 启动 PKMS、systemReady | `PackageManagerService.java:1447/1740/4075` | 启动时序与 boot 阶段 |
| PackageInstaller | 会话、提交、失败码 | `PackageInstallerSession.java:1639/1829` | 安装会话状态 |
| InstallPackageHelper | 解析、校验、提交 | `InstallPackageHelper.java:935/1094/1925` | 安装主链 |
| Settings | packages.xml 读写 | `Settings.java:696/2985/2450` | 状态持久化与恢复 |
| PermissionManagerService | 权限授予/校验 | `PermissionManagerServiceImpl.java:1351/1551` | 运行时/签名权限 |
| IntentResolver/AppsFilter | 组件查询与可见性 | `IntentResolver.java:453`、`AppsFilterBase.java:313` | 组件解析 |
| DexOptHelper/Installer | dexopt | `DexOptHelper.java:409`、`Installer.java:611` | 编译与性能 |

**逐模块业务说明**：
- **SystemServer**：决定 PKMS 何时启动、何时 `systemReady`；boot 卡住先看它。
- **PackageInstaller**：维护 session 状态；安装失败码很多来自这里。
- **InstallPackageHelper**：真正做解析、签名、冲突检查与提交；错误码的根因大多在这。
- **Settings**：状态持久化；packages.xml 损坏是 boot loop 的高频原因。
- **PermissionManagerService**：权限状态；与 SELinux 要分开看。
- **IntentResolver/AppsFilter**：查询与可见性；组件找不到先查这里。
- **DexOptHelper/Installer**：编译；首次启动慢/ dexopt 失败看这里。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 `INSTALL_FAILED_*` 都当成 PKMS bug**：很多是 APK/签名/存储/策略问题。
2. **直接删 packages.xml**：会丢全部安装状态，甚至 boot loop 更严重。
3. **把 SELinux `avc denied` 当权限拒绝**：两者排查路径完全不同。
4. **只看 `dumpsys package` 不看 logcat**：dumpsys 是状态快照，失败原因在日志里。
5. **忽略多用户**：主用户正常不代表工作资料正常。

### 8.2 调试入口

```bash
adb shell dumpsys package <包名>
adb shell dumpsys package packages
adb shell pm list packages -f
adb shell cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER
adb shell cmd package query-services -a <action>
adb shell cmd package compile -m speed -f <包名>
adb shell pm list staged-sessions
adb logcat -b events | grep boot_progress_pms
adb logcat -b all | grep -E "PackageManager|PackageInstaller|avc: denied"
```

### 8.3 版本差异

- Android 13 把安装逻辑拆到 `InstallPackageHelper`，扫描拆到 `InitAppsHelper`，查询拆到 `ComputerEngine`；老文章里的 `PackageManagerService.installPackageLI` 行号不可直接套用。
- `PackageManagerService` 有测试构造 1637 与生产构造 1740，排障看生产构造。
- `pm` 子命令随版本增加，`query-providers` 在本基线不存在，以 `pm help` 为准。

### 8.4 面试陷阱

- **陷阱**：「PKMS 装不上就是 PKMS 的锅」——先看 APK、签名、存储、策略。
- **陷阱**：「删 packages.xml 能修所有开机问题」——可能丢状态、扩大故障。
- **高分思路**：先讲「七层模型」，再给每层一条命令与一个源码分支。

### 8.5 与其他专题的衔接

- 安装主链见 `02_install`。
- 扫描与解析见 `03_scan`、`04_parse`。
- Settings 恢复见 `05_settings`。
- 权限见 `06_permission`，签名见 `08_signature`。
- 多用户见 `09_update_multiuser`，dexopt 见 `10_dexopt`。
- UID/SELinux 见 `15_uid_selinux`，增量/staged 见 `16_incremental_staged`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 会用 `adb logcat`、`adb shell dumpsys`、`adb shell pm` 等基础命令；知道 App 装不上时「先看日志」 | 不看本文能说出「为什么不能只凭 `dumpsys` 下结论」 | 答不出先补 1.2 的 6 条排障原则 |
| 最近发展区（借力可学会） | 「症状 → 七层」定位法（启动扫描/安装会话/解析校验/状态提交/查询过滤/权限签名/dexopt 存储）；每层的第一手证据（EventLog、logcat、dumpsys、packages.xml、pm）；安装主链与会话状态；Settings 恢复机制；权限与 SELinux 的边界 | 借助 1.1 的七层表、2.1-2.6 的证据与 3 节决策树，能对任一症状说出「先去哪一层、敲哪条命令、看哪个关键字」 | 先看 1.1/1.4 → 合上文档口述某症状的排查路径 → 只卡壳处回看对应小节 |
| 超出当前区（暂不要求） | SELinux `.te` 规则具体写法、存储硬件/文件系统损坏的内核细节、厂商私有 `PmsExt` 实现、perfetto 深度 trace 分析 | 知道它们属专题 15、内核/文件系统、厂商扩展边界即可，不要求能改 | 读第 6 章边界说明；后续看 `15_uid_selinux`、`17_version_diff`、`18_debugging` |

**先行组织者（读前 30 秒）**：把 PKMS 排障想成「医院分诊」——病人主诉（症状）不能直接开刀（重刷/删文件），先按分诊台（七层表）分到哪一科（启动扫描/安装会话/解析校验/状态提交/查询过滤/权限签名/dexopt），在本科做常规检查（每层第一手证据的命令），拿到化验单（logcat/dumpsys/EventLog）后再对照病历（源码失败分支）找病因，最后小剂量试药（最小改动）并留好复诊/撤回通道（备份 packages.xml）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. 启动时间线：`PackageManagerService.main` 行 1447 → `InitAppsHelper.initSystemApps` 行 189 → `scanDirTracedLI` 行 396 → `systemReady` 行 4075；`Settings.readLPw` 行 2985 优先读 `packages-backup.xml` 行 2987-3000。
2. 安装主链：`PackageInstallerSession.commit` 行 1639 → `streamValidateAndCommit` 行 1829 → `InstallPackageHelper.installPackagesLI` 行 935 → `preparePackageLI` 行 1094 → `commitPackagesLocked` 行 1925。
3. 查询与签名：`ComputerEngine.queryIntentActivitiesInternal` 行 513 → `IntentResolver.queryIntent` 行 453 → `AppsFilterBase.shouldFilterApplication` 行 313；`PackageManagerServiceUtils.verifySignatures` 行 510 / `SigningDetails.checkCapability` 行 622。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 IntentResolver、streamValidateAndCommit 这些词，把「PKMS 出问题怎么不瞎修」讲明白。

**我的 30 秒人话版**：
> 手机里管 App 的系统服务出问题时，表面都像「装不上、打不开、找不到」，但坏的地方可能完全不同：有的坏在开机登记那一步，有的坏在安装包接收仓库，有的坏在检查包内容，有的坏在记账文件，有的坏在查找 App 的规则，有的坏在权限和签名，还有的坏在编译加速或存储。所以第一步不是删文件重刷机，而是先看「卡在哪一层」：开不了机就看开机时间线，装不上就看安装命令返回的错误码和会话状态，打不开就看查找组件的命令输出；拿到证据再对着代码里的失败分支找原因，动手前先备份，改完小范围复测。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「开机登记」去哪看进度 | EventLog 的 `boot_progress_pms_start` / `pms_scan_*` / `pms_ready`（2.1、Q1） | 卡在哪个进度点就说明坏在扫描前/扫描中/systemReady 阶段，不是一句话「开机慢」 |
| 「记账文件」坏了为什么不能直接删 | `Settings.readLPw` 行 2985 优先读 `packages-backup.xml`（行 2987-3000）；2.1 注意、Q4 | 直接删主文件会丢全部安装状态；先 `adb pull` 主文件与 backup 再分析 |
| 为什么权限拒绝不能全归 PKMS | `PermissionManagerServiceImpl.grantRuntimePermission` 行 1351 与 `avc: denied` 是两条线（2.4、Q6） | `avc denied` 是 SELinux 问题，要查 `seapp_contexts` 与 `.te`，不是权限服务改状态 |
| 装不上但有错误码，为什么还要看会话 | `PackageInstallerSession.commit` 行 1639 / `streamValidateAndCommit` 行 1829 之后失败会 `destroy()`（2.2） | 错误码对应哪条失败分支要看会话与安装主链，不能只看最后一行 logcat |

**本轮过关标准**：合上文档，能说出七层名称与每层的「第一条命令」，并能解释为什么排障第一步是分层而不是直接动手。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：开机卡在动画，怎么在 2 分钟内判断是扫描、Settings 还是 dexopt 卡住？
   - **答**：先 `adb logcat -b events | grep -E "boot_progress_pms|boot_progress_system_run"` 看停在 `pms_start`、`pms_scan_*` 还是 `pms_ready`；再看 `logcat -b all` 是否出现 `Reading from backup settings file`（指向 Settings），以及 `dmesg` 存储错误；`InitAppsHelper.initSystemApps` 行 189 / `scanDirTracedLI` 行 396 对应扫描段。
   - **源码证据**：2.1 行 78-97、Q1、Q8。
2. **追问**：`pm install` 返回成功，但目标用户下 App 没出现，是安装失败吗？
   - **答**：不是安装链路失败，是「按用户状态」问题：`PackageUserStateImpl` 行 47 按 userId 存 `installed/enabled/stopped`，主用户有不代表 user 10 有；用 `pm list packages --user 10` 与 `dumpsys package` 的 `User 10` 段确认，必要时 `pm install-existing --user 10 <包名>`。
   - **源码证据**：2.5 行 200-208、Q5。
3. **追问**：组件明明在 APK 里，`resolve-activity` 却查不到，排查顺序是什么？
   - **答**：先 `dumpsys package` 看组件是否注册、`exported` 与 intent-filter；再看解析链 `ComputerEngine.queryIntentActivitiesInternal` 行 513 → `IntentResolver.queryIntent` 行 453 → `AppsFilterBase.shouldFilterApplication` 行 313；Android 11+ 包可见性会让「有组件但查不到」成为正常行为，需要 `<queries>`。
   - **源码证据**：2.3 行 136-156、Q3。
4. **追问**：签名不匹配时 `verifySignatures` 和 `checkCapability` 分别管什么？
   - **答**：`PackageManagerServiceUtils.verifySignatures` 行 510 比较新旧签名是否一致；`SigningDetails.checkCapability` 行 622 处理签名轮换场景下的能力校验；常见根因是 debug/release 混装或证书被换。
   - **源码证据**：2.4 行 172-179、Q2。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「只要 `INSTALL_FAILED_*` 就是 PKMS 的 bug」→ 错。很多是 APK/签名/存储/策略问题，先看 APK、签名、存储、策略（8.1 第 1 点、8.4）。
- **反例 2**：「删 `packages.xml` 能修所有开机问题」→ 错。会丢全部安装状态，可能让问题更重；应先用 backup 恢复（8.1 第 2 点、Q4）。
- **反例 3**：「`avc: denied` 就是运行时权限被拒」→ 错。SELinux 与权限模型是两条完全不同的排查路径（8.1 第 3 点、Q6）。
- **反例 4**：「`dumpsys package` 输出就是唯一事实」→ 错。它只是状态快照，失败原因要结合 logcat 时间线（第 6 章「明确不做」、8.1 第 4 点）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出七层名称，或拿到症状不知道先去哪一层 → 回看 1.1、1.4、3 节决策树。
2. 把 `PackageInstallerSession.commit` 行 1639 与 `InstallPackageHelper.installPackagesLI` 行 935 的先后说反 → 回看 2.2、5 节第 2 步。
3. 把 SELinux `avc denied` 当成运行时权限拒绝，或不知道 `Settings.readLPw` 行 2985 的 backup 优先 → 回看 2.1、2.4、Q4、Q6。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本手册，并能把同一套分诊方法迁移到 bugreport 分析等现场场景。

**三句话压缩版**：
1. **是什么**：PKMS 排障是一套「症状 → 七层 → 第一手证据 → 源码失败分支 → 最小改动验证」的方法论，不是背错误码。
2. **怎么走**：先按 1.1 七层表定位 → 采集证据（`logcat -b events` 的 `boot_progress_pms_*`、`dumpsys package`、`pm list staged-sessions`、`packages.xml`、`df -h /data`）→ 对照主链（启动：`main` 1447/`initSystemApps` 189/`scanDirTracedLI` 396/`systemReady` 4075；安装：`commit` 1639/`streamValidateAndCommit` 1829/`installPackagesLI` 935）→ 小改复测。
3. **为什么/边界**：PKMS 状态集中在 `packages.xml`，先只读后操作；SELinux/内核/厂商扩展只给入口；不量产建议直接删 `packages.xml`。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部写「症状」，向下分七叉（启动扫描/安装会话/解析校验/状态提交/查询过滤/权限签名/dexopt 存储），每叉旁边写一条命令与一个锚点（`boot_progress_pms`/`pm list staged-sessions`/`aapt dump badging`/`packages.xml`/`resolve-activity`/`avc: denied`/`cmd package compile`）；主线下方画安装主链五框 `commit 1639 → streamValidateAndCommit 1829 → installPackagesLI 935 → preparePackageLI 1094 → commitPackagesLocked 1925`；左下角画 `Settings.readLPw 2985 → packages-backup.xml 2987` 与「先 pull 备份」的警告三角。

**迁移题（换场景仍用同一框架）**：
- 问题：现场只能拿到一份 bugreport，如何用七层模型快速初筛 PKMS 问题？
- 参考思路：同——先在 bugreport 里按七层找第一手证据（`dumpsys package`、`logcat`、`packages.xml`、`df`），先只读后操作，任何修改前备份 `packages.xml`；不同——没有交互设备，不能现场复现，要先在时间线上对齐 `boot_progress_pms_*` 与报错时间戳，再决定怀疑哪一层。
- **参考思路的正确性提示**：bugreport 具体文件路径不在本文范围；只有 2.6 采集脚本与 Q10 的「先看 bugreport 里的 dumpsys/logcat/packages.xml/df」可直接引用。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档默写七层表与每层第一条命令，并标出 `main` 1447 / `commit` 1639 / `installPackagesLI` 935 / `readLPw` 2985 四个锚点。
2. 给定「开机卡动画」，按 2.1 写出从 EventLog 时间线到三种可能根因的排查顺序。
3. 给定「`resolve-activity` 查不到组件」，按 2.3 写出从 `dumpsys package` 到 `AppsFilterBase.shouldFilterApplication` 行 313 的分层判断。

**回到原文补课路径**：
- 方法总纲：回看 1.1、1.2、1.4、3 节决策树。
- 开机与安装：回看 2.1、2.2、Q1、Q2、Q4；查询与权限：回看 2.3、2.4、Q3、Q6。
- 存储/dexopt/多用户：回看 2.5、2.6、Q5、Q7、Q9、Q10。
- 调试命令与版本坑：回看 8.2、8.3、8.4；衔接 `15_uid_selinux`、`17_version_diff`、`18_debugging`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
