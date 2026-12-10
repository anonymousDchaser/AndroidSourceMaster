# Settings 与 packages.xml（功能 05）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/services/core/java/com/android/server/pm/Settings.java`、`PackageSetting.java`、`pkg/PackageUserStateImpl.java`、`PackageManagerService.java`。
> 一句话摘要：`Settings` 是 PKMS 的**内存状态 + XML 持久化层**：`packages.xml` 保存包、权限、共享 UID、首选 Activity 等状态，`packages-backup.xml` 是崩溃恢复副本，`packages.list` 是给 `installd`/`am` 看的摘要；写入采用「备份 → 新文件 → fsync → 删备份」的原子流程，读取优先备份，保证 `packages.xml` 写坏也能恢复。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

`Settings`（`Settings.java:175`）不是「设置界面」，而是 PKMS 的持久化状态机。它维护：

| 数据 | 作用 | 内存结构 |
|---|---|---|
| 包状态 | 包名、codePath、版本、ABI、签名、安装来源 | `mPackages: ArrayMap<String, PackageSetting>` |
| 用户态 | 每个用户是否安装/启用/停止/隐藏 | `PackageSetting.mUserStates` |
| 权限 | 已授予的权限、权限树、共享 UID | `mPermissions`、`mSharedUsers` |
| 首选组件 | 默认启动器、默认浏览器、首选 Activity | `mPreferredActivities` 等 |
| 域名验证 | App Links 的域名状态 | `DomainVerificationManager` |
| 运行时权限 | 每个用户的运行时授权 | `RuntimePermissionsPersistence` |

磁盘文件（`Settings.java:696-698`）：

- `/data/system/packages.xml`：主状态；
- `/data/system/packages-backup.xml`：上一次写失败的备份；
- `/data/system/packages.list`：给 `installd`/`am` 的纯文本摘要。

### 1.2 为什么（Why）——6 个设计要点

1. **XML 而不是数据库**：包状态需要跨版本可读、可调试、可用 `adb pull` 分析；XML 比 SQLite 更适合「启动时一次性读、变更时整体写」的场景。
2. **备份 + 原子替换**：写之前先把旧 `packages.xml` 改名为 `packages-backup.xml`（`:2463-2474`），新文件写完 `fsync`（`:2552`）后才删除备份（`:2557`）；任何一步失败，下次启动优先读备份（`:2987-3000`）。
3. **读优先备份**：`readLPw` 先看 `packages-backup.xml` 是否存在，存在就优先读它，并删除可能损坏的主文件（`:2987-3000`）。
4. **版本迁移**：`packages.xml` 里有 `version` 节点（sdkVersion、databaseVersion、fingerprint），升级/降级时按版本做字段迁移；`readPackageLPw` 兼容旧字段（如 `requiredCpuAbi` → `primaryCpuAbi`，`:3721-3723`）。
5. **包级与用户级分离**：`PackageSetting` 存包级信息，`PackageUserStateImpl` 按 userId 存用户态；同一 APK 对不同用户可有不同 `installed/enabled/stopped`。
6. **摘要文件单独写**：`packages.list` 用 `JournaledFile`（`:2717-2720`）写临时文件再替换，给 `installd` 提供 UID/GID/数据目录，不参与 XML 解析。

### 1.3 怎么做（How）

一句话：**启动时 `readLPw` 读 `packages-backup.xml` 或 `packages.xml`，逐 `<package>` 调 `readPackageLPw` 建 `PackageSetting` 与用户态；变更后 `writeLPr` 把旧文件改名为 backup，序列化新 XML，`fsync` 后删 backup，再写 `packages.list` 等摘要**。详见第 2、3、7 章。

### 1.4 持久化文件关系

```mermaid
graph TD
    A["packages.xml 主文件"]
    B["packages-backup.xml 备份"]
    C["packages.list 摘要"]
    D["Settings 内存状态"]
    A -->|写入前改名| B
    B -->|启动优先读| D
    A -->|启动读| D
    D -->|序列化| A
    D -->|写摘要| C
```

**评述**：`packages.xml` 与 `packages-backup.xml` 不会同时长期存在；正常情况下只有主文件。备份存在意味着「上次写失败或正在写」。

---

## 2. 核心代码剖析

### 2.1 知识点一：Settings 的文件字段

```java
// frameworks/base/services/core/java/com/android/server/pm/Settings.java 行 371（实测）
private final File mSettingsFilename;

// Settings.java 行 696-698（实测）
mSettingsFilename = new File(mSystemDir, "packages.xml");
mBackupSettingsFilename = new File(mSystemDir, "packages-backup.xml");
mPackageListFilename = new File(mSystemDir, "packages.list");
```

**描述**：`Settings` 构造时确定三个文件路径，均在 `/data/system/` 下。`mSystemDir` 来自 `Environment.getDataSystemDirectory()`，不是硬编码 `/data/system`，兼容不同存储布局。

**为什么单独保存 `packages.list`**：`installd` 与 `am` 需要快速拿到「包名 → UID/GID/数据目录」的映射，不想解析 XML；`packages.list` 是给它们的稳定格式。

### 2.2 知识点二：`readLPw` 优先读备份

```java
// Settings.java 行 2985-3029（实测，节选）
boolean readLPw(@NonNull Computer computer, @NonNull List<UserInfo> users) {
    FileInputStream str = null;
    if (mBackupSettingsFilename.exists()) {
        try {
            str = new FileInputStream(mBackupSettingsFilename);            // 行 2989
            mReadMessages.append("Reading from backup settings file\n");
            PackageManagerService.reportSettingsProblem(Log.INFO,
                    "Need to read from backup settings file");
            if (mSettingsFilename.exists()) {
                Slog.w(PackageManagerService.TAG, "Cleaning up settings file "
                        + mSettingsFilename);
                mSettingsFilename.delete();                                // 行 2999
            }
        } catch (java.io.IOException e) {
            // We'll try for the normal settings file.
        }
    }
    ...
    if (str == null) {
        if (!mSettingsFilename.exists()) {
            mReadMessages.append("No settings file found\n");
            findOrCreateVersion(StorageManager.UUID_PRIVATE_INTERNAL).forceCurrent(); // 行 3024
            findOrCreateVersion(StorageManager.UUID_PRIMARY_PHYSICAL).forceCurrent();
            return false;                                                  // 行 3026
        }
        str = new FileInputStream(mSettingsFilename);                      // 行 3028
    }
    ...
}
```

**描述**：`readLPw` 的优先级是「备份 > 主文件 > 初始状态」：

1. 有 `packages-backup.xml`：读它，并删除可能损坏的主文件；
2. 没有备份、有主文件：读主文件；
3. 都没有：创建初始版本信息，返回 `false`（首次开机）。

**为什么优先备份**：备份存在通常意味着「上次写主文件时崩溃/失败」，主文件可能是半截；备份是上一份完整状态，优先它能把损失降到最小。

### 2.3 知识点三：`readPackageLPw` 解析单个包

```java
// Settings.java 行 3670-3737（实测，节选）
private void readPackageLPw(TypedXmlPullParser parser, List<UserInfo> users,
        ArrayMap<String, Long> originalFirstInstallTimes) ... {
    String name = null;
    int userId = 0;
    int sharedUserAppId = 0;
    String codePathStr = null;
    String primaryCpuAbiString = null;
    ...
    try {
        name = parser.getAttributeValue(null, ATTR_NAME);              // 行 3705
        realName = parser.getAttributeValue(null, "realName");
        userId = parser.getAttributeInt(null, "userId", 0);            // 行 3707
        sharedUserAppId = parser.getAttributeInt(null, "sharedUserId", 0);
        codePathStr = parser.getAttributeValue(null, "codePath");
        ...
        primaryCpuAbiString = parser.getAttributeValue(null, "primaryCpuAbi");
        secondaryCpuAbiString = parser.getAttributeValue(null, "secondaryCpuAbi");
        ...
        if (primaryCpuAbiString == null && legacyCpuAbiString != null) {
            primaryCpuAbiString = legacyCpuAbiString;                  // 行 3721-3723
        }
        versionCode = parser.getAttributeLong(null, "version", 0);     // 行 3725
        installerPackageName = parser.getAttributeValue(null, "installer");
        ...
    }
}
```

**描述**：`readPackageLPw` 逐属性还原 `PackageSetting`：包名、userId、codePath、ABI、版本、安装器、卷 UUID、域名验证 ID 等。旧字段有兼容逻辑，例如 `requiredCpuAbi` 映射到 `primaryCpuAbi`。用户的安装/启用状态在后续 `<user-state>` 子标签里读取。

**为什么保留旧字段兼容**：OTA 升级时 `packages.xml` 可能是旧版本写的，不能要求用户清数据；读取时做字段迁移是必须的。

### 2.4 知识点四：`writeLPr` 的原子写

```java
// Settings.java 行 2450-2489（实测，节选）
void writeLPr(@NonNull Computer computer) {
    final long startTime = SystemClock.uptimeMillis();
    invalidatePackageCache();                                          // 行 2459

    // Keep the old settings around until we know the new ones have
    // been successfully written.
    if (mSettingsFilename.exists()) {
        if (!mBackupSettingsFilename.exists()) {
            if (!mSettingsFilename.renameTo(mBackupSettingsFilename)) { // 行 2469
                Slog.wtf(PackageManagerService.TAG,
                        "Unable to backup package manager settings, "
                        + " current changes will be lost at reboot");
                return;
            }
        } else {
            mSettingsFilename.delete();
            Slog.w(PackageManagerService.TAG, "Preserving older settings backup");
        }
    }

    mPastSignatures.clear();
    try {
        final FileOutputStream fstr = new FileOutputStream(mSettingsFilename); // 行 2484
        final TypedXmlSerializer serializer = Xml.resolveSerializer(fstr);
        serializer.startDocument(null, true);
        serializer.startTag(null, "packages");                          // 行 2489
        ...
    }
}
```

```java
// Settings.java 行 2549-2561（实测，节选）
serializer.endTag(null, "packages");
serializer.endDocument();

fstr.flush();
FileUtils.sync(fstr);                                                   // 行 2552
fstr.close();

// New settings successfully written, old ones are no longer needed.
mBackupSettingsFilename.delete();                                       // 行 2557
FileUtils.setPermissions(mSettingsFilename.toString(),
        FileUtils.S_IRUSR|FileUtils.S_IWUSR
        |FileUtils.S_IRGRP|FileUtils.S_IWGRP,
        -1, -1);                                                        // 行 2558-2561
```

**描述**：写流程是：

1. 旧 `packages.xml` 改名为 `packages-backup.xml`（如果备份已存在，删掉主文件，保留旧备份）；
2. 新建 `packages.xml`，序列化；
3. `flush` + `fsync`，确保落盘；
4. 删除备份，设置权限。

**为什么先改名再写**：如果直接覆盖主文件，写到一半崩溃会同时丢失新旧状态；改名后主文件不存在，新文件写失败时备份还在，下次启动能恢复。

### 2.5 知识点五：包级状态与用户级状态

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageSetting.java 行 77（实测）
public class PackageSetting extends SettingBase implements PackageStateInternal {
    ...
    private final SparseArray<PackageUserStateImpl> mUserStates = new SparseArray<>(); // 行 162

    PackageUserStateImpl modifyUserState(int userId) {                 // 行 678
        PackageUserStateImpl state = mUserStates.get(userId);
        if (state == null) {
            state = new PackageUserStateImpl(this);
            mUserStates.put(userId, state);
            onChanged();
        }
        return state;
    }

    public PackageUserStateImpl getOrCreateUserState(@UserIdInt int userId) { // 行 688
        ...
    }
}
```

```java
// frameworks/base/services/core/java/com/android/server/pm/pkg/PackageUserStateImpl.java 行 47-67（实测，节选）
public class PackageUserStateImpl extends WatchableImpl implements PackageUserStateInternal,
        Snappable {
    private long mCeDataInode;
    private boolean mInstalled = true;                                  // 行 56
    private boolean mStopped;                                           // 行 57
    private boolean mNotLaunched;
    private boolean mHidden;
    private int mEnabledState = PackageManager.COMPONENT_ENABLED_STATE_DEFAULT; // 行 63
    private int mInstallReason = PackageManager.INSTALL_REASON_UNKNOWN;
    private int mUninstallReason = PackageManager.UNINSTALL_REASON_UNKNOWN;
    ...
}
```

**描述**：`PackageSetting` 是包级对象，内部用 `SparseArray<PackageUserStateImpl>` 按 userId 存用户态。`PackageUserStateImpl` 的字段就是「某用户下这个包的状态」：是否安装、是否停止、是否隐藏、启用状态、安装/卸载原因等。

**为什么用户态要分离**：多用户/工作资料/访客模式下，同一个 APK 对不同用户可以是「已安装/未安装」「已启用/禁用」；如果混在包级字段里，无法表达。

### 2.6 知识点六：`packages.list` 的 JournaledFile

```java
// Settings.java 行 2687-2726（实测，节选）
void writePackageListLPr(int creatingUserId) {
    String filename = mPackageListFilename.getAbsolutePath();
    String ctx = SELinux.fileSelabelLookup(filename);
    ...
    if (!SELinux.setFSCreateContext(ctx)) {
        Slog.wtf(TAG, "Failed to set packages.list SELinux context");
    }
    try {
        writePackageListLPrInternal(creatingUserId);
    } finally {
        SELinux.setFSCreateContext(null);                               // 行 2701
    }
}

private void writePackageListLPrInternal(int creatingUserId) {
    ...
    File tempFile = new File(mPackageListFilename.getAbsolutePath() + ".tmp");
    JournaledFile journal = new JournaledFile(mPackageListFilename, tempFile); // 行 2717-2718
    final File writeTarget = journal.chooseForWrite();                    // 行 2720
    ...
    for (final PackageSetting pkg : mPackages.values()) {
        final String dataPath = pkg.getPkg() == null ? null :
                PackageInfoWithoutStateUtils.getDataDir(pkg.getPkg(),
                        UserHandle.USER_SYSTEM).getAbsolutePath();         // 行 2731-2733
        ...
    }
}
```

**描述**：`packages.list` 用 `JournaledFile` 写临时文件，再原子替换主文件；写之前还要设置 SELinux 文件上下文。内容是按包一行：包名、UID、调试标志、数据目录、GIDs 等，供 `installd`/`am` 使用。

**为什么单独一个 JournaledFile**：`packages.list` 被 native 进程频繁读取，必须保证「要么旧文件、要么新文件」，不能出现半截。

### 2.7 知识点七：损坏与恢复

```java
// Settings.java 行 3038-3045（实测，节选）
if (type != XmlPullParser.START_TAG) {
    mReadMessages.append("No start tag found in settings file\n");
    PackageManagerService.reportSettingsProblem(Log.WARN,
            "No start tag found in package manager settings");
    Slog.wtf(PackageManagerService.TAG,
            "No start tag found in package manager settings");
    return false;
}
```

**描述**：读取时如果 XML 没有合法的 `<packages>` 起始标签，会记录 `mReadMessages`、上报 `reportSettingsProblem`，并返回 `false`。上层可以据此决定是否重建状态（通常会导致部分包状态丢失，但不至于无法开机）。

**为什么不是直接抛异常**：`packages.xml` 损坏时，系统仍应尽量启动；丢包状态比开不了机好。恢复策略是「用备份/重建」，而不是让 `system_server` 崩。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant PM as PackageManagerService
    participant ST as Settings
    participant FS as 文件系统
    PM->>ST: readLPw 行2985
    ST->>FS: 检查 packages-backup.xml
    alt 备份存在
        ST->>FS: 读备份并删主文件
    else 主文件存在
        ST->>FS: 读 packages.xml
    else 都不存在
        ST->>ST: 初始化版本 返回 false
    end
    ST-->>PM: PackageSetting 与用户态
    PM->>ST: writeLPr 行2450
    ST->>FS: 主文件改名 backup 行2469
    ST->>FS: 写新 packages.xml 行2484
    ST->>FS: fsync 行2552
    ST->>FS: 删 backup 行2557
    ST->>FS: 写 packages.list 行2687
```

**评述**：读在最前、写在最后；读优先备份，写先备份。整个流程围绕「任意时刻至少有一份完整状态」设计。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. `packages.xml` 存了什么？
**常考厂商**：小米 / OPPO
**考点**：持久化内容
**答案**：
- 包状态：包名、codePath、版本、ABI、签名、安装来源（`readPackageLPw` `:3705-3737`）。
- 权限、共享 UID、首选 Activity、域名验证、用户态。
- `packages-backup.xml` 是备份，`packages.list` 是摘要。
- **加分项**：它是 XML，不是数据库。

### Q2. `packages.xml` 写坏了怎么恢复？
**常考厂商**：华为 / 车厂
**考点**：容错
**答案**：
- 写之前旧文件改名为 `packages-backup.xml`（`:2469`）。
- 新文件 `fsync` 成功后才删备份（`:2552`、`:2557`）。
- 启动时 `readLPw` 优先读备份（`:2987-3000`）。
- **加分项**：备份存在意味着上次写失败/正在写，不能同时长期存在。

### Q3. 为什么不用 SQLite 存包状态？
**常考厂商**：字节 / 腾讯
**考点**：设计取舍
**答案**：
- 包状态是「启动读一次、变更整体写」的形态，XML 足够。
- XML 可读、可调试、可 `adb pull`；跨版本迁移简单。
- SQLite 增加依赖与事务复杂度，收益不大。
- **加分项**：真正频繁查询的组件索引在内存里，不落 XML。

### Q4. `packages.list` 是做什么的？
**常考厂商**：OPPO / vivo
**考点**：辅助文件
**答案**：
- 给 `installd`/`am` 的摘要：包名、UID、数据目录、GIDs。
- 用 `JournaledFile` 原子写（`:2717-2720`）。
- 不参与 XML 解析，格式稳定。
- **加分项**：它和 `packages.xml` 的内容有重叠，但服务对象不同。

### Q5. 多用户状态存在哪？
**常考厂商**：华为 / 车厂
**考点**：用户态
**答案**：
- `PackageSetting.mUserStates`：`SparseArray<PackageUserStateImpl>`（`PackageSetting.java:162`）。
- `PackageUserStateImpl` 存 `installed`、`stopped`、`enabledState` 等（`:56-63`）。
- `modifyUserState`/`getOrCreateUserState`（`:678`、`:688`）按需创建。
- **加分项**：包级信息与用户级信息分离，才能支持工作资料/访客。

### Q6. `readLPw` 的读取优先级是什么？
**常考厂商**：小米 / 字节
**考点**：恢复顺序
**答案**：
- 备份 > 主文件 > 初始状态（`:2987-3026`）。
- 有备份时读备份并删除主文件，避免读到半截。
- 都没有时创建初始版本并返回 `false`。
- **加分项**：首次开机返回 `false`，上层据此走首次扫描。

### Q7. 写入为什么要 `fsync`？
**常考厂商**：车厂 / 阿里
**考点**：掉电一致性
**答案**：
- `FileUtils.sync(fstr)`（`:2552`）确保数据落到存储介质。
- 不 `fsync` 时，断电可能只写了一半，重启读到损坏文件。
- `fsync` 后再删备份，保证备份覆盖到新状态。
- **加分项**：`packages.list` 用 JournaledFile 也是同样目的。

### Q8. OTA 后旧 `packages.xml` 怎么兼容？
**常考厂商**：OPPO / 车厂
**考点**：版本迁移
**答案**：
- `packages.xml` 里有 `version` 节点（sdkVersion/databaseVersion/fingerprint）。
- 读取时按版本做字段迁移，如 `requiredCpuAbi` → `primaryCpuAbi`（`:3721-3723`）。
- 读不出来的字段用默认值。
- **加分项**：跨大版本升级时，PKMS 还会重新扫描校正。

### Q9. `Settings` 的锁是什么？
**常考厂商**：字节 / 美团
**考点**：并发
**答案**：
- `Settings` 的方法大多要求持有 PKMS 的 `mLock`（方法名带 `LPr`/`LPw` 就是提示）。
- `writeLPr`、`readLPw` 都在锁内调用。
- 写文件是慢操作，但发生在安装/卸载的提交阶段，频率不高。
- **加分项**：`LPr` = Locked, Read；`LPw` = Locked, Write。

### Q10. 包状态丢失会怎样？
**常考厂商**：车厂 / 大疆
**考点**：故障影响
**答案**：
- 已安装包可能变成「未记录」，`/data/app` 扫描时被 `SCAN_REQUIRE_KNOWN` 跳过。
- 用户态（启用/停止）丢失，应用可能回到默认状态。
- 权限授予可能丢失，需要重新授权。
- **加分项**：备份恢复能减少损失；严重损坏只能恢复出厂/重新扫描。

---

## 5. 新手阅读指引

#### 第 1 步：先看文件与字段
- **读什么**：`Settings.java` 行 175（类）、371（`mSettingsFilename`）、696-698（三个文件）。
- **为什么读**：先知道状态落在哪。
- **答案要点**：
  1. 主文件、备份、摘要三个文件。
  2. 都在 `/data/system`。
  3. `packages.list` 是给 native 的摘要。
- **自测问题**：备份文件什么时候存在？

#### 第 2 步：看读取流程
- **读什么**：行 2985（`readLPw`）、3670（`readPackageLPw`）。
- **为什么读**：理解「备份优先」与旧字段兼容。
- **答案要点**：
  1. 备份 > 主文件 > 初始状态。
  2. 逐 `<package>` 还原 `PackageSetting`。
  3. 旧字段会迁移。
- **自测问题**：首次开机 `readLPw` 返回什么？

#### 第 3 步：看写入与用户态
- **读什么**：行 2450（`writeLPr`）、2549-2561（fsync/删备份）；`PackageSetting.java` 行 678；`PackageUserStateImpl.java` 行 47。
- **为什么读**：理解原子写与多用户。
- **答案要点**：
  1. 先改名备份，再写新文件，fsync 后删备份。
  2. 用户态按 userId 存。
  3. `packages.list` 用 JournaledFile。
- **自测问题**：为什么先改名再写，而不是直接覆盖？

#### 动手验证
```bash
adb root
adb pull /data/system/packages.xml ./packages.xml
adb shell cat /data/system/packages.list | head
adb shell dumpsys package com.example.app | head -60
adb logcat -s PackageManager | grep -iE "settings|packages.xml"
```

---

## 6. 边界说明

**深入分析**：
- `packages.xml` 读写、备份恢复、原子写、包级/用户级状态、`packages.list`。

**简要说明**：
- 权限/共享 UID 的 XML 结构只讲存在性，不逐字段展开。
- `DomainVerificationManager` 的写设置只提调用点（`:2542`），不展开。
- `RuntimePermissionsPersistence` 只讲它在 Settings 构造中的角色。

**明确不做**：
- 不把 `packages.xml` 当数据库；它是 XML 持久化文件。
- 不声称写失败一定导致丢包；有备份与重扫兜底。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Settings 与 packages.xml"]
    PM["PackageManagerService"]
    PS["PackageSetting"]
    US["PackageUserStateImpl"]
    INST["Installer 与 installd"]
    PIS["PackageInstallerService"]
    SELF --> PM
    SELF --> PS
    SELF --> US
    SELF --> INST
    SELF --> PIS
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| PackageManagerService | 读/写 Settings、持锁 | `PackageManagerService.java:1529`、`:4075` | 启动与提交 |
| PackageSetting | 包级状态 | `PackageSetting.java:77` | 包名/ABI/签名/用户态表 |
| PackageUserStateImpl | 用户级状态 | `pkg/PackageUserStateImpl.java:47` | 安装/启用/停止 |
| Installer/installd | 读 `packages.list` | `Settings.java:2687` | UID/GID/数据目录 |
| PackageInstallerService | 安装后写状态 | `InstallPackageHelper.java:2030` | 提交用户态 |

**逐模块业务说明**：
- **PackageManagerService**：在启动时调 `readLPw`，在安装/卸载提交时调 `writeLPr`；它负责加锁。
- **PackageSetting**：包级状态的载体，包含用户态表和包元数据。
- **PackageUserStateImpl**：每个用户的状态，支持多用户/工作资料。
- **Installer/installd**：读 `packages.list` 拿 UID/GID/数据目录，做文件系统操作。
- **PackageInstallerService**：安装完成后触发用户态更新，最终落到 Settings。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 `Settings` 当设置界面**：它是 PKMS 的持久化状态机。
2. **把 `packages.xml` 当数据库**：它是 XML 文件。
3. **忽略备份优先级**：备份存在时主文件可能是坏的。
4. **以为写文件是原子的**：靠「改名 + fsync + 删备份」实现近似原子。
5. **混淆包级与用户级状态**：`installed` 是用户级，不是包级。

### 8.2 调试入口

```bash
adb root
adb pull /data/system/packages.xml ./packages.xml
adb pull /data/system/packages.list ./packages.list
adb shell ls -l /data/system/packages*
adb shell dumpsys package packages | head -40
adb logcat -s PackageManager | grep -iE "settings|backup|packages.xml"
```

### 8.3 版本差异

- Android 13 的 `Settings` 仍在 `pm/Settings.java`，但包状态对象已演进为 `PackageSetting` + `PackageUserStateImpl`。
- 旧版本可能用 `PackageSettingBase`/`PackageUserState`；字段名不同。
- `packages.xml` 的 `version` 节点会随 SDK/数据库版本变化，跨版本升级要做迁移。

### 8.4 面试陷阱

- **陷阱**：「写 packages.xml 直接覆盖就行」——必须先备份，否则掉电会丢状态。
- **陷阱**：「备份文件和主文件同时存在是正常的」——通常意味着上次写失败。
- **高分思路**：先讲三个文件，再讲读写顺序，最后讲多用户与恢复。

### 8.5 与其他专题的衔接

- 安装提交见 `02_install`。
- 扫描时复用 Settings 见 `03_scan`。
- 权限状态见 `06_permission`。
- 多用户见 `09_update_multiuser`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
