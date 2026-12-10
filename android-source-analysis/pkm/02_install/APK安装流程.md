# APK 安装流程（功能 02）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/services/core/java/com/android/server/pm/PackageInstallerService.java`、`PackageInstallerSession.java`、`InstallParams.java`、`PackageHandler.java`、`InstallPackageHelper.java`、`ScanPackageUtils.java`。
> 一句话摘要：安装不是「`pm install` 一行命令」，而是 **会话上传 → 封包校验 → 解析 APK → 准备/协调 → 原子提交 → 更新 Settings → 后处理（数据目录、dexopt、广播）** 的七段流水线；理解这条流水线，才能定位「安装失败、回滚、更新后数据丢」这类问题。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

一次 APK 安装涉及四个层面的动作：

| 层面 | 动作 | 关键对象 |
|---|---|---|
| 会话层 | 创建 session、写入 APK、封包、提交 | `PackageInstallerService`、`PackageInstallerSession` |
| 传输层 | 把 APK 从临时目录拷到 `/data/app`、校验 | `InstallArgs`、`FileInstallArgs.copyApk` |
| 管理层 | 解析 Manifest、校验签名、准备/协调/提交 | `InstallPackageHelper`、`ParsePackageUtils` |
| 落地层 | 写 `packages.xml`、建数据目录、dexopt、发广播 | `Settings`、`Installer`、`DexOptHelper`、`PackageHandler` |

App 侧通常通过 `PackageInstaller`（`android.content.pm.PackageInstaller`）创建 session；`adb shell pm install` 与系统安装器最终也走同一套会话接口。

### 1.2 为什么（Why）——6 个设计要点

1. **会话与提交分离**：APK 可以先分片写入 session（支持断点、流式、多 APK），最后 `commit` 才真正安装；这给安装器、应用商店、adb 留出统一的校验与用户确认窗口。`PackageInstallerService.createSession`（`:598`）只建会话，不装包。
2. **staging 支持重启后安装**：`params.isStaged` 的会话不立即生效，而是交给 staging manager，在下次开机早期安装，适合 OTA/系统应用更新。
3. **准备/协调/提交三阶段**：`installPackagesLI`（`:935`）先 `preparePackageLI`（`:1094`）解析与校验，再 `ReconcilePackageUtils.reconcilePackages` 做冲突检查，最后 `commitPackagesLocked`（`:1925`）统一改内存与 Settings。失败可以只回滚未提交部分。
4. **原子写 Settings**：安装提交后 `updateSettingsLI` 更新 `PackageSetting`，`Settings.writeLPr` 用「备份 + fsync + 删备份」保证 `packages.xml` 不会写一半。
5. **文件操作交给 installd**：APK 拷贝、数据目录创建/删除、dexopt 都通过 `Installer` 调 `installd`，PKMS 不直接操作应用数据，降低权限与耦合。
6. **多包/多用户是常态**：一次会话可以包含 base + split APK（multi-package），`PackageUserStateImpl` 按用户记录安装状态；安装参数里带 `userId`，不是「装一次全用户可见」。

### 1.3 怎么做（How）

一句话：**`createSession` 建会话 → 写 APK → `commit` 封包 → `streamValidateAndCommit` 校验 → `installStage` 投递 `INIT_COPY` → `PackageHandler` 启动拷贝 → `installPackagesLI` 准备/扫描/协调/提交 → `updateSettingsLI` 写状态 → `executePostCommitSteps` 建数据目录与 dexopt → 发广播**。详见第 2、3、7 章。

### 1.4 安装流水线总图

```mermaid
graph LR
    A["createSession 行598"] --> B["写入 APK 与参数"]
    B --> C["commit 行1639"]
    C --> D["streamValidateAndCommit 行1829"]
    D --> E["installStage 行326"]
    E --> F["PackageHandler INIT_COPY 行84"]
    F --> G["installPackagesLI 行935"]
    G --> H["preparePackageLI 行1094"]
    H --> I["scanPackageOnlyLI 行117"]
    I --> J["reconcilePackages"]
    J --> K["commitPackagesLocked 行1925"]
    K --> L["updateSettingsLI 行2030"]
    L --> M["executePostCommitSteps 行2260"]
```

**评述**：图中前四步在 `PackageInstallerSession` 的 Handler 线程；`installStage` 之后切到 `PackageHandler` 的 `PackageManagerBg` 线程；`installPackagesLI` 内部再持 `mInstallLock` 与 `mLock`。线程切换是理解「为什么安装是异步」的关键。

---

## 2. 核心代码剖析

### 2.1 知识点一：会话创建只做参数校验与落盘

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageInstallerService.java 行 598-660（实测，节选）
public int createSession(SessionParams params, String installerPackageName,
        String callingAttributionTag, int userId) {
    try {
        return createSessionInternal(params, installerPackageName, callingAttributionTag,
                userId);                                                   // 行 601
    } catch (IOException e) {
        throw ExceptionUtils.wrap(e);
    }
}

private int createSessionInternal(SessionParams params, String installerPackageName,
        String installerAttributionTag, int userId) throws IOException {
    final int callingUid = Binder.getCallingUid();
    final Computer snapshot = mPm.snapshotComputer();
    snapshot.enforceCrossUserPermission(callingUid, userId, true, true, "createSession"); // 行 613

    if (mPm.isUserRestricted(userId, UserManager.DISALLOW_INSTALL_APPS)) {
        throw new SecurityException("User restriction prevents installing");   // 行 615-616
    }
    ...
}
```

**描述**：`createSession` 的核心不是「装包」，而是「建一个可写的安装事务」：校验跨用户权限、用户限制、安装器 V2 权限、回滚权限、包名/标签长度，然后把 `SessionParams` 与 sessionId 返回给调用方。真正的 APK 数据由后续 `openSession` 写入。

**为什么先建会话**：安装器可以先展示权限/来源/大小，等用户确认后再写数据；应用商店可以断点续传；adb 可以把 APK 分块 `write`。如果 `createSession` 就直接装包，这些能力都没有。

### 2.2 知识点二：`openSession` 打开写入通道

```java
// PackageInstallerService.java 行 947-985（实测，节选）
public IPackageInstallerSession openSession(int sessionId) {
    try {
        ...
        return openSessionInternal(sessionId);                          // 行 954
    } catch (IOException e) {
        throw ExceptionUtils.wrap(e);
    }
}

private IPackageInstallerSession openSessionInternal(int sessionId) throws IOException {
    synchronized (mSessions) {
        final PackageInstallerSession session = mSessions.get(sessionId);
        if (!checkOpenSessionAccess(session)) {
            throw new SecurityException("Caller has no access to session " + sessionId);
        }
        session.open();                                                  // 行 982
        return session;
    }
}
```

**描述**：`openSession` 做两件事：校验调用者是否是会话 owner（或封包后的 verifier），然后 `session.open()` 打开文件写入通道。返回的 `IPackageInstallerSession` 是 Binder 对象，App 通过它 `write` APK 分片、设置权限结果、`commit`。

**权限模型**：`checkOpenSessionAccess`（`:960`）允许 owner；如果会话已封包，`PACKAGE_VERIFICATION_AGENT` 也能打开做校验。这是「安装器写、校验器读」的分界。

### 2.3 知识点三：`commit` 封包与 `streamValidateAndCommit`

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageInstallerSession.java 行 1639-1666（实测，节选）
public void commit(@NonNull IntentSender statusReceiver, boolean forTransfer) {
    if (hasParentSessionId()) {
        throw new IllegalStateException(
                "Session " + sessionId + " is a child of multi-package session ...");
    }
    if (!markAsSealed(statusReceiver, forTransfer)) {                 // 行 1646
        return;
    }
    if (isMultiPackage()) {
        synchronized (mLock) {
            boolean sealFailed = false;
            for (int i = mChildSessions.size() - 1; i >= 0; --i) {
                if (!mChildSessions.valueAt(i).markAsSealed(null, forTransfer)) {
                    sealFailed = true;
                }
            }
            if (sealFailed) return;
        }
    }
    dispatchSessionSealed();                                          // 行 1665
}
```

```java
// PackageInstallerSession.java 行 1829-1877（实测，节选）
private boolean streamValidateAndCommit() throws PackageManagerException {
    try {
        synchronized (mLock) {
            if (mCommitted.get()) return true;
            if (!params.isMultiPackage) {
                if (!prepareDataLoaderLocked()) return false;          // 行 1842
                if (isApexSession()) {
                    validateApexInstallLocked();                       // 行 1847
                } else {
                    validateApkInstallLocked();                        // 行 1849
                }
            }
            ...
            if (!mCommitted.compareAndSet(false, true)) {              // 行 1868
                throw new PackageManagerException(INSTALL_FAILED_INTERNAL_ERROR, ...);
            }
            committedMillis = System.currentTimeMillis();              // 行 1875
        }
        return true;
    } catch (PackageManagerException e) {
        throw e;
    } ...
}
```

**描述**：`commit` 先 `markAsSealed` 把所有子会话封包，再 `dispatchSessionSealed` → `handleSessionSealed` → `dispatchStreamValidateAndCommit`。`streamValidateAndCommit` 做「流式校验 + 置 committed 标志」：APK 走 `validateApkInstallLocked`，APEX 走 `validateApexInstallLocked`。只有全部校验通过，才会投递 `MSG_INSTALL`。

**为什么封包后还要校验**：封包只表示「不再接受写入」，但 APK 可能损坏、split 不匹配、签名不合法；校验阶段才真正读文件、解析包、检查 ABI/split/签名。校验失败会 `destroy()` 并回调失败，不会进入安装。

### 2.4 知识点四：`installStage` 把安装投递到 PackageHandler

```java
// frameworks/base/services/core/java/com/android/server/pm/InstallParams.java 行 326-337（实测）
public void installStage() {
    final Message msg = mPm.mHandler.obtainMessage(INIT_COPY);         // 行 327
    setTraceMethod("installStage").setTraceCookie(System.identityHashCode(this));
    msg.obj = this;
    ...
    mPm.mHandler.sendMessage(msg);                                     // 行 336
}
```

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageHandler.java 行 82-95（实测，节选）
void doHandleMessage(Message msg) {
    switch (msg.what) {
        case INIT_COPY: {
            HandlerParams params = (HandlerParams) msg.obj;
            if (params != null) {
                params.startCopy();                                    // 行 91
            }
            break;
        }
        ...
    }
}
```

**描述**：`installStage` 不直接拷贝，而是把 `InstallParams` 包成 `INIT_COPY` 消息投给 PKMS 的 `PackageHandler`。`PackageHandler` 在 `PackageManagerBg` 线程处理，`startCopy` 负责 APK 拷贝与校验。

**为什么异步**：拷贝大 APK、校验签名、解压 native lib 都是慢操作；放到后台线程避免阻塞 Binder 线程与系统服务。`Trace.asyncTraceBegin` 也让 systrace 能把「排队」和「实际拷贝」分开。

### 2.5 知识点五：`installPackagesLI` 的准备/协调/提交

```java
// frameworks/base/services/core/java/com/android/server/pm/InstallPackageHelper.java 行 935-1031（实测，节选）
private void installPackagesLI(List<InstallRequest> requests) {
    final Map<String, ScanResult> preparedScans = new ArrayMap<>(requests.size());
    ...
    try {
        Trace.traceBegin(TRACE_TAG_PACKAGE_MANAGER, "installPackagesLI");
        for (InstallRequest request : requests) {
            final PrepareResult prepareResult;
            try {
                prepareResult = preparePackageLI(request.mArgs, request.mInstallResult); // 行 951-952
            } catch (PrepareFailure prepareFailure) { ... return; }

            final ScanResult result = scanPackageTracedLI(
                    prepareResult.mPackageToScan, prepareResult.mParseFlags,
                    prepareResult.mScanFlags, System.currentTimeMillis(),
                    request.mArgs.mUser, request.mArgs.mAbiOverride);                   // 行 971
            ...
        }
        ReconcileRequest reconcileRequest = new ReconcileRequest(preparedScans, ...);
        CommitRequest commitRequest = null;
        synchronized (mPm.mLock) {
            reconciledPackages = ReconcilePackageUtils.reconcilePackages(
                    reconcileRequest, mSharedLibraries, ...);                         // 行 1010
            commitRequest = new CommitRequest(reconciledPackages,
                    mPm.mUserManager.getUserIds());
            commitPackagesLocked(commitRequest);                                      // 行 1025
        }
        executePostCommitSteps(commitRequest);                                        // 行 1031
    } finally { ... }
}
```

**描述**：这是安装的核心三段：

1. **Prepare**：`preparePackageLI` 解析 APK、校验签名、确定安装位置/ABI/用户；
2. **Reconcile**：`ReconcilePackageUtils.reconcilePackages` 检查冲突（同名包、共享 UID、权限、split 依赖），把「准备结果」与现有包状态合并；
3. **Commit**：`commitPackagesLocked` 在 `mLock` 内更新 `mPackages`、`Settings`、组件索引；`updateSettingsLI` 写用户态；最后 `executePostCommitSteps` 建数据目录、dexopt、通知。

**为什么分三段**：prepare 可以失败而不改状态；reconcile 能批量检查多包冲突；commit 是唯一的「生效点」，失败回滚范围最小。

### 2.6 知识点六：`preparePackageLI` 解析与签名

```java
// InstallPackageHelper.java 行 1094-1145（实测，节选）
private PrepareResult preparePackageLI(InstallArgs args, PackageInstalledInfo res)
        throws PrepareFailure {
    final int installFlags = args.mInstallFlags;
    final File tmpPackageFile = new File(args.getCodePath());
    ...
    final int parseFlags = mPm.getDefParseFlags() | ParsingPackageUtils.PARSE_CHATTY
            | ParsingPackageUtils.PARSE_ENFORCE_CODE
            | (onExternal ? ParsingPackageUtils.PARSE_EXTERNAL_STORAGE : 0);       // 行 1131-1134
    final ParsedPackage parsedPackage;
    try (PackageParser2 pp = mPm.mInjector.getPreparingPackageParser()) {
        parsedPackage = pp.parsePackage(tmpPackageFile, parseFlags, false);         // 行 1139
        AndroidPackageUtils.validatePackageDexMetadata(parsedPackage);             // 行 1140
    } catch (PackageManagerException e) {
        throw new PrepareFailure("Failed parse during installPackageLI", e);
    }
    ...
    if (args.mSigningDetails != SigningDetails.UNKNOWN) {
        parsedPackage.setSigningDetails(args.mSigningDetails);                     // 行 1184
    } else {
        final ParseResult<SigningDetails> result = ParsingPackageUtils.getSigningDetails(
                input, parsedPackage, false /*skipVerify*/);                       // 行 1187-1188
        ...
    }
    ...
}
```

**描述**：`preparePackageLI` 做四件事：确定 parse/scan flags、解析 APK（`ParsingPackageUtils`）、校验 dex metadata、确定签名信息。签名可以来自 `InstallArgs`（已校验）或现场解析；`getSigningDetails` 会读 v2/v3 签名块。

**为什么在 prepare 阶段解析**：解析结果决定包名、版本、split、ABI、权限声明；这些信息是 reconcile 的输入。如果等到 commit 才解析，冲突检查就没法做。

### 2.7 知识点七：`commitPackagesLocked` 与 `updateSettingsLI`

```java
// InstallPackageHelper.java 行 1925-1936（实测，节选）
private void commitPackagesLocked(final CommitRequest request) {
    for (ReconciledPackage reconciledPkg : request.mReconciledPackages.values()) {
        final ScanResult scanResult = reconciledPkg.mScanResult;
        final ScanRequest scanRequest = scanResult.mRequest;
        final ParsedPackage parsedPackage = scanRequest.mParsedPackage;
        final String packageName = parsedPackage.getPackageName();
        final PackageInstalledInfo res = reconciledPkg.mInstallResult;
        final RemovePackageHelper removePackageHelper = new RemovePackageHelper(mPm);
        final DeletePackageHelper deletePackageHelper = new DeletePackageHelper(mPm);
        ...
    }
}
```

```java
// InstallPackageHelper.java 行 2030-2046（实测，节选）
private void updateSettingsLI(AndroidPackage newPackage, ReconciledPackage reconciledPkg,
        int[] allUsers, PackageInstalledInfo res) {
    updateSettingsInternalLI(newPackage, reconciledPkg, allUsers, res);   // 行 2032
}

private void updateSettingsInternalLI(AndroidPackage pkg, ReconciledPackage reconciledPkg,
        int[] allUsers, PackageInstalledInfo res) {
    ...
    synchronized (mPm.mLock) {
        final PackageSetting ps = mPm.mSettings.getPackageLPr(pkgName);   // 行 2051
        ...
    }
}
```

**描述**：`commitPackagesLocked` 处理「替换/覆盖」场景：先删除旧包（系统包走 `removePackageLI`，普通包走 `DeletePackageHelper`），再把新包写入 `mPackages` 与组件索引。`updateSettingsLI` 负责用户态：系统包升级默认启用、保留原有用户的安装状态、写 `PackageSetting`。

**评述**：替换（update）比全新安装复杂得多，因为要处理旧包数据、旧 code path、共享 UID、系统包禁用/启用。安装失败最常见的原因也在这里——签名不匹配、版本降级、共享 UID 冲突。

### 2.8 知识点八：后处理与写入磁盘

```java
// InstallPackageHelper.java 行 2260-2296（实测，节选）
private void executePostCommitSteps(CommitRequest commitRequest) {
    for (ReconciledPackage reconciledPkg : commitRequest.mReconciledPackages.values()) {
        final AndroidPackage pkg = reconciledPkg.mPkgSetting.getPkg();
        ...
        mAppDataHelper.prepareAppDataPostCommitLIF(pkg, 0);               // 行 2279
        if (reconciledPkg.mPrepareResult.mClearCodeCache) {
            mAppDataHelper.clearAppDataLIF(pkg, UserHandle.USER_ALL, ...); // 行 2281
        }
        if (reconciledPkg.mPrepareResult.mReplace) {
            mDexManager.notifyPackageUpdated(pkg.getPackageName(), ...);  // 行 2286
        }
        mArtManagerService.prepareAppProfiles(pkg, ...);                  // 行 2293
        ...
    }
}
```

**描述**：commit 之后才是「副作用」阶段：建应用数据目录、清理 code cache、更新 dex manager、准备 ART profile、触发 dexopt、发 `PACKAGE_ADDED/REPLACED` 广播（广播由 `handlePackagePostInstall` 处理）。这些步骤失败通常不回滚安装，只记录错误。

**为什么后处理不放在 commit 里**：建数据目录、dexopt、发广播都是慢操作，且不应阻塞 `mLock`。先把包状态提交，再异步做副作用，是「先可用、后优化」的设计。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as 安装器或 adb
    participant PIS as PackageInstallerService
    participant SESS as PackageInstallerSession
    participant PH as PackageHandler
    participant IPH as InstallPackageHelper
    participant SET as Settings
    participant INST as Installer
    APP->>PIS: createSession 行598
    PIS-->>APP: sessionId
    APP->>SESS: openSession 与 write
    APP->>SESS: commit 行1639
    SESS->>SESS: markAsSealed
    SESS->>SESS: streamValidateAndCommit 行1829
    SESS->>PH: installStage INIT_COPY 行326
    PH->>IPH: startCopy 与 installPackagesLI 行935
    IPH->>IPH: preparePackageLI 行1094
    IPH->>IPH: scanPackageOnlyLI 行117
    IPH->>SET: commitPackagesLocked 与 updateSettingsLI
    IPH->>INST: prepareAppData 与 dexopt
    IPH-->>APP: 安装结果
```

**评述**：注意 `commit` 返回只代表「封包成功」，不代表「安装完成」；结果通过 `statusReceiver` 异步回调。很多「安装超时」其实是后处理（dexopt）慢，而不是拷贝慢。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 一次 APK 安装经过哪些阶段？
**常考厂商**：小米 / OPPO / 字节
**考点**：安装主链
**答案**：
- 会话：`createSession`（`PackageInstallerService.java:598`）→ `openSession`（`:948`）→ `commit`（`PackageInstallerSession.java:1639`）。
- 校验：`streamValidateAndCommit`（`:1829`）。
- 安装：`installStage`（`InstallParams.java:326`）→ `PackageHandler`（`:84`）→ `installPackagesLI`（`InstallPackageHelper.java:935`）。
- 提交：`preparePackageLI`（`:1094`）→ `commitPackagesLocked`（`:1925`）→ `updateSettingsLI`（`:2030`）→ `executePostCommitSteps`（`:2260`）。
- **加分项**：`commit` 只封包，结果异步回调。

### Q2. 为什么安装要分「会话」和「提交」两步？
**常考厂商**：华为 / 荣耀
**考点**：安装架构
**答案**：
- 会话允许分片写入、断点续传、用户确认、校验器介入；提交才真正生效。
- `createSession` 只校验参数（`:613`），APK 数据由 `openSession` 写。
- **加分项**：staging 会话还能延迟到重启后安装（`params.isStaged`）。

### Q3. `preparePackageLI` 和 `commitPackagesLocked` 分别做什么？
**常考厂商**：字节 / 美团
**考点**：两阶段提交
**答案**：
- prepare：解析 APK、校验签名、确定 ABI/用户/安装位置（`:1094`）。
- commit：删除旧包、写 `mPackages`/组件索引/Settings（`:1925`）。
- 中间还有 reconcile 检查冲突（`:1010`）。
- **加分项**：prepare 失败不改状态，commit 是唯一生效点。

### Q4. 安装失败怎么回滚？
**常考厂商**：OPPO / vivo
**考点**：失败处理
**答案**：
- prepare 失败直接返回，不写状态。
- commit 内删除旧包失败可能留下不一致，因此替换场景要谨慎；`SystemDeleteException` 在非 eng 版本会被吞掉（`:1973-1977`）。
- `Settings.writeLPr` 用备份文件恢复（`Settings.java:2463-2557`）。
- **加分项**：安装失败后 `pm install` 的返回码来自 `PackageInstalledInfo`。

### Q5. APK 最终被拷贝到哪里？
**常考厂商**：小米 / 车厂
**考点**：存储路径
**答案**：
- 内部存储：`/data/app/~~<随机>/<包名>-<随机>/base.apk`。
- 外部/ adoptable storage：由 `VolumeUuid` 决定。
- `InstallArgs.copyApk`（`InstallParams.java:244`）负责拷贝；`installd` 参与目录创建。
- **加分项**：`pm path <包名>` 可直接看最终路径。

### Q6. 多 APK（split）安装怎么处理？
**常考厂商**：字节 / 腾讯
**考点**：split APK
**答案**：
- 一个 session 可包含多个子会话（`isMultiPackage`），`commit` 会封包所有子会话（`:1649-1663`）。
- `ParsingPackageUtils.parseClusterPackage` 解析目录下的 base + split（`:398`）。
- reconcile 检查 split 依赖与包名/版本一致性。
- **加分项**：`PackageInstaller.SessionParams.setMultiPackage()` 创建多包会话。

### Q7. 覆盖安装（update）和全新安装有什么区别？
**常考厂商**：华为 / 小米
**考点**：替换逻辑
**答案**：
- update 要校验签名一致、版本不降级、共享 UID 兼容。
- `commitPackagesLocked` 先删旧包再写新包（`:1937-2008`）。
- 保留用户数据与部分用户态；系统包升级默认启用（`:2054-2066`）。
- **加分项**：`INSTALL_FAILED_UPDATE_INCOMPATIBLE` 常见于签名变化。

### Q8. 安装时 dexopt 在哪一步？
**常考厂商**：OPPO / 车厂
**考点**：后处理
**答案**：
- `executePostCommitSteps`（`:2260`）里准备 profile、计算编译原因、调 `PackageDexOptimizer`/`Installer.dexopt`。
- dexopt 失败通常不让安装失败，只记录。
- **加分项**：安装场景（`InstallScenario`）决定编译过滤器。

### Q9. 为什么安装是异步的？
**常考厂商**：字节 / 阿里
**考点**：线程模型
**答案**：
- 拷贝、签名校验、dexopt 都是慢 I/O，不能阻塞 Binder 线程。
- `installStage` 投递 `INIT_COPY` 到 `PackageManagerBg` 线程（`PackageHandler.java:84`）。
- 结果通过 `statusReceiver` 回调。
- **加分项**：`Trace.asyncTraceBegin` 区分排队与执行。

### Q10. 安装过程中 PKMS 崩溃会怎样？
**常考厂商**：车厂 / 大疆
**考点**：稳定性
**答案**：
- PKMS 在 `system_server`，崩溃会导致系统重启。
- 已写一半的 `packages.xml` 由备份恢复（`Settings.readLPw` 先读 backup，`:2987`）。
- 未完成的 session 会残留，需要清理。
- **加分项**：生产环境要监控 `PackageManager` 的 wtf/异常与安装失败率。

---

## 5. 新手阅读指引

#### 第 1 步：先看会话接口
- **读什么**：`PackageInstallerService.java` 行 598（`createSession`）、948（`openSession`）；`PackageInstallerSession.java` 行 1639（`commit`）、1829（`streamValidateAndCommit`）。
- **为什么读**：先理解「安装不是一步」，而是会话 + 提交。
- **答案要点**：
  1. `createSession` 只建事务，不装包。
  2. `commit` 只封包，`streamValidateAndCommit` 才校验。
  3. 结果异步回调。
- **自测问题**：`commit` 返回成功是否代表安装成功？

#### 第 2 步：再看拷贝与安装主链
- **读什么**：`InstallParams.java` 行 326（`installStage`）；`PackageHandler.java` 行 84（`INIT_COPY`）；`InstallPackageHelper.java` 行 935（`installPackagesLI`）。
- **为什么读**：这是「谁真正装包」的答案。
- **答案要点**：
  1. `INIT_COPY` 切到 `PackageManagerBg` 线程。
  2. `installPackagesLI` 分 prepare/reconcile/commit。
  3. commit 在 `mLock` 内改状态。
- **自测问题**：安装线程与 Binder 线程是什么关系？

#### 第 3 步：读替换与后处理
- **读什么**：`InstallPackageHelper.java` 行 1925（`commitPackagesLocked`）、2030（`updateSettingsLI`）、2260（`executePostCommitSteps`）。
- **为什么读**：更新失败、数据丢失、dexopt 慢都在这里。
- **答案要点**：
  1. 替换先删旧包再写新包。
  2. 用户态按 userId 保留。
  3. dexopt 失败不回滚安装。
- **自测问题**：覆盖安装时旧包的数据目录何时删除？

#### 动手验证
```bash
adb shell pm install -r /data/local/tmp/app.apk
adb shell pm path com.example.app
adb shell dumpsys package com.example.app | head -60
adb logcat -s PackageManager PackageInstaller InstallPackageHelper
```

---

## 6. 边界说明

**深入分析**：
- 会话生命周期、封包校验、安装三段式、commit/updateSettings、后处理。

**简要说明**：
- `installd` 内部的目录创建与 dexopt 实现只讲调用点（`Installer.dexopt` `:611`），不展开 native。
- APK 签名格式（v1/v2/v3/v4）只讲校验入口，细节见 `08_signature`。
- staging/OTA 只讲 `isStaged` 分支，不展开 `StagedSession` 的完整状态机。

**明确不做**：
- 不把 `/data/app` 路径写死为随机目录名；随机后缀由 installd 生成。
- 不声称安装一定同步返回；结果通过 `statusReceiver` 异步回调。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["APK 安装流程"]
    PIS["PackageInstallerService"]
    SESS["PackageInstallerSession"]
    IPH["InstallPackageHelper"]
    SET["Settings"]
    INST["Installer 与 installd"]
    DEX["DexOptHelper"]
    SCAN["ScanPackageUtils"]
    SELF --> PIS
    SELF --> SESS
    SELF --> IPH
    SELF --> SET
    SELF --> INST
    SELF --> DEX
    SELF --> SCAN
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| PackageInstallerService | 会话创建/打开/放弃 | `PackageInstallerService.java:598/948/937` | 安装事务管理 |
| PackageInstallerSession | 写入/封包/校验/提交 | `PackageInstallerSession.java:1639/1829` | 会话状态机 |
| InstallPackageHelper | 准备/扫描/提交/后处理 | `InstallPackageHelper.java:935/1094/1925` | 安装主逻辑 |
| Settings | 写包状态与用户态 | `Settings.java:2450` | `packages.xml` 持久化 |
| Installer/installd | 拷贝、建目录、dexopt | `Installer.java:611` | 文件系统操作 |
| DexOptHelper | 编译应用代码 | `DexOptHelper.java:80` | dexopt 编排 |
| ScanPackageUtils | 单包扫描 | `ScanPackageUtils.java:117` | ABI/签名/用户态初始化 |

**逐模块业务说明**：
- **PackageInstallerService**：只管理「会话」这一层，不碰 APK 内容；它决定谁能建会话、谁能打开。
- **PackageInstallerSession**：维护写入通道、封包状态、校验结果；它是安装状态机的核心。
- **InstallPackageHelper**：真正把 APK 变成 `AndroidPackage` 并写进 PKMS 内存/Settings；prepare/reconcile/commit 都在这里。
- **Settings**：把「安装成功」持久化；`packages.xml` 写失败会导致重启后包丢失，所以必须原子写。
- **Installer/installd**：负责 PKMS 不能直接做的文件操作；PKMS 只发指令。
- **DexOptHelper**：安装后的编译优化；失败不影响包可用，但影响启动性能。
- **ScanPackageUtils**：把解析结果与已有 `PackageSetting` 合并，计算 ABI、签名、用户态。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 `commit` 当安装完成**：它只封包；安装结果异步回调。
2. **以为安装是同步 Binder 调用**：主流程在 `PackageManagerBg` 线程。
3. **忽略 split/multi-package**：`commit` 会递归封包子会话（`:1649-1663`）。
4. **以为覆盖安装先删数据**：数据目录通常保留，只有 `clearCodeCache` 等特定场景清理。
5. **把 dexopt 失败当安装失败**：源码里 dexopt 失败一般不回滚安装。

### 8.2 调试入口

```bash
# 安装并看返回
adb shell pm install -r -d /data/local/tmp/app.apk

# 看包路径与版本
adb shell pm path com.example.app
adb shell dumpsys package com.example.app | grep -E "version|codePath|flags"

# 看安装日志
adb logcat -s PackageManager PackageInstaller InstallPackageHelper

# 看 session
adb shell pm list staged-sessions
adb shell dumpsys package installer
```

### 8.3 版本差异

- Android 13 的安装主逻辑在 `InstallPackageHelper`，不在 `PackageManagerService` 里；老版本源码的 `installPackageLI` 位置不同。
- `PackageInstallerSession.commit` 现在只做封包，实际校验在 `streamValidateAndCommit`；不要把两者混为一谈。
- Android 13 的 `ParsingPackageUtils` 取代了旧版 `PackageParser` 的部分职责。

### 8.4 面试陷阱

- **陷阱**：「安装就是拷贝 APK」——拷贝只是传输层，后面还有解析、签名、协调、提交、dexopt。
- **陷阱**：「安装失败一定是签名问题」——也可能是 split 不匹配、版本降级、共享 UID 冲突、空间不足。
- **高分思路**：按「会话 → 校验 → 准备 → 协调 → 提交 → 后处理」六段讲，每段给一个行号。

### 8.5 与其他专题的衔接

- 扫描与目录见 `03_scan`。
- Manifest 解析见 `04_parse`。
- `packages.xml` 见 `05_settings`。
- 签名校验见 `08_signature`。
- dexopt 见 `10_dexopt`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
