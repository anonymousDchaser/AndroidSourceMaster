# PKMS 架构与启动（功能 01）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java`、`PackageManagerServiceInjector.java`、`InitAppsHelper.java`、`Settings.java`、`PermissionManagerService.java`、`Installer.java`、`frameworks/base/services/java/com/android/server/SystemServer.java`。
> 一句话摘要：PKMS 不是「装 APK 的工具」，而是 **Android 包世界的事实源**——它负责扫描/解析/安装/更新/卸载、维护组件与权限索引、持久化 `packages.xml`、协调 `installd` 与 dexopt，并通过 `IPackageManager` 与 `PackageManagerInternal` 两套接口分别服务 App 和系统进程。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

`PackageManagerService`（简称 PKMS）是 `system_server` 里的核心服务之一，职责可以拆成六块：

| 职责面 | 具体内容 | 关键数据结构/入口 |
|---|---|---|
| 包生命周期 | 开机扫描、安装、更新、卸载、回滚、staging | `mPackages`、`InstallPackageHelper`、`RemovePackageHelper` |
| 清单解析 | `AndroidManifest.xml` 解析、组件提取、split APK 合并 | `ParsingPackageUtils`、`ParsingPackage` |
| 组件索引 | Activity/Service/Receiver/Provider 注册与 Intent 解析 | `ComponentResolver`、`ComputerEngine` |
| 权限 | 权限声明、运行时授权、签名权限 | `PermissionManagerService`、`Settings.mPermissions` |
| 签名 | v1/v2/v3/v4 校验、升级签名比对 | `SigningDetails`、`PackageManagerServiceUtils.verifySignatures` |
| 用户态 | 每个用户各自的安装/启用/停止状态 | `PackageSetting` + `PackageUserStateImpl` |

PKMS 与 App 侧的 `PackageManager` 不是同一个东西：`PackageManager` 是客户端 API（`Context.getPackageManager()`），`PackageManagerService` 是服务端实现。App 调 `PackageManager`，最终 Binder 到 `IPackageManager`（服务注册名 `package`）。

### 1.2 为什么（Why）——6 个设计要点

1. **单一事实源 + 快照读**：所有包状态集中在 `mPackages` / `Settings`，写操作持 `mLock`；读操作尽量走 `Computer` 快照（`ComputerEngine`），避免读路径被写锁阻塞。`PackageManagerService` 类声明见 `PackageManagerService.java:327`。
2. **两把锁分工**：`mInstallLock` 串行化安装/扫描这类重 I/O 操作，`mLock` 保护包状态与索引；构造时用 `LockGuard.installLock(mLock, LockGuard.INDEX_PACKAGES)`（`:1758`）固定锁序，防止死锁。
3. **解析一次、缓存复用**：开机扫描会把解析结果缓存到 `PackageCacher`，二次开机直接复用；这是 PKMS 启动耗时优化的核心。
4. **准备/提交两阶段**：安装先 `preparePackageLI`（`:1094`）做解析与校验，再 `commitPackagesLocked`（`InstallPackageHelper.java:1925`）统一改内存与 Settings，失败可回滚，避免半安装状态。
5. **权限与包管理解耦**：PKMS 只负责「包声明了哪些权限」与编排，运行时权限的授予/撤销由 `PermissionManagerService`（`permission/PermissionManagerService.java:99`）实现，避免 PKMS 继续膨胀。
6. **多用户状态与包级状态分离**：`PackageSetting`（`PackageSetting.java:77`）存包级信息，`PackageUserStateImpl`（`pkg/PackageUserStateImpl.java:47`）存「某用户下是否安装/启用/停止」，同一 APK 可对不同用户呈现不同状态。

### 1.3 怎么做（How）

一句话：**`SystemServer` 调 `PackageManagerService.main`（`:1447`）→ 构造 `PackageManagerServiceInjector` 注入 Installer/Settings/Permission/UserManager 等依赖 → `new PackageManagerService`（`:1740`）→ 扫描系统与数据目录 → `ServiceManager.addService("package", ...)`（`:1572`）→ `systemReady`（`:4075`）放开对外服务**。详见第 2、3、7 章。

### 1.4 启动架构总图

```mermaid
graph TD
    SS["SystemServer"]
    MAIN["PKMS.main 行1447"]
    INJ["PackageManagerServiceInjector"]
    PKMS["PackageManagerService 构造 行1740"]
    SCAN["InitAppsHelper 扫描"]
    SET["Settings 读 packages.xml"]
    SVC["ServiceManager package"]
    READY["systemReady 行4075"]
    SS --> MAIN --> INJ --> PKMS
    PKMS --> SET
    PKMS --> SCAN
    PKMS --> SVC
    PKMS --> READY
```

**评述**：注意 `main` 只负责「造对象、注册服务」，真正耗时的是构造函数里的扫描与 `Settings` 读取；`systemReady` 是「服务可用」的分界线，在此之前其他服务不应依赖 PKMS 的完整能力。

---

## 2. 核心代码剖析

### 2.1 知识点一：`main` 只做装配，不做业务

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java 行 1447-1531（实测，节选）
public static Pair<PackageManagerService, IPackageManager> main(Context context,
        Installer installer, @NonNull DomainVerificationService domainVerificationService,
        boolean factoryTest, boolean onlyCore) {
    PackageManagerServiceCompilerMapping.checkProperties();          // 行 1451
    final PackageManagerTracedLock lock = new PackageManagerTracedLock();
    final Object installLock = new Object();                          // 行 1456

    HandlerThread backgroundThread = new ServiceThread("PackageManagerBg",
            Process.THREAD_PRIORITY_BACKGROUND, true /*allowIo*/);    // 行 1458
    backgroundThread.start();
    Handler backgroundHandler = new Handler(backgroundThread.getLooper());

    PackageManagerServiceInjector injector = new PackageManagerServiceInjector(
            context, lock, installer, installLock, new PackageAbiHelperImpl(),
            backgroundHandler, SYSTEM_PARTITIONS,
            (i, pm) -> new ComponentResolver(i.getUserManagerService(), pm.mUserNeedsBadging),
            (i, pm) -> PermissionManagerService.create(context, ...),
            (i, pm) -> new UserManagerService(context, pm, ...),
            (i, pm) -> new Settings(Environment.getDataDirectory(), ...),
            (i, pm) -> AppsFilterImpl.create(i, ...),
            ...
            (i, pm) -> new PackageInstallerService(i.getContext(), pm, ...)); // 行 1504
    ...
    PackageManagerService m = new PackageManagerService(injector, onlyCore, factoryTest,
            PackagePartitions.FINGERPRINT, Build.IS_ENG, Build.IS_USERDEBUG,
            Build.VERSION.SDK_INT, Build.VERSION.INCREMENTAL);            // 行 1529
    ...
}
```

**描述**：`main` 是「组合根」（composition root）。它先创建两把锁与后台 Handler，再把 `Installer`、`Settings`、`PermissionManagerService`、`UserManagerService`、`AppsFilter`、`PackageInstallerService` 等以 lambda 形式注入 `PackageManagerServiceInjector`。真正的包扫描、Settings 读取都在 `PackageManagerService` 构造里发生。

**为什么用 Injector**：PKMS 依赖太多，直接 new 会导致构造器参数爆炸、单测无法替换。Injector 把「依赖创建」与「业务逻辑」分离，既方便测试，也让不同产品可以替换实现。

**表：关键注入依赖**

| 依赖 | 作用 | 注入位置 |
|---|---|---|
| `Installer` | 与 `installd` 通信：创建/删除数据目录、dexopt | `:1481` 附近 |
| `Settings` | `packages.xml` 读写、包状态持久化 | `:1473-1476` |
| `PermissionManagerService` | 权限授予/校验 | `:1468-1469` |
| `UserManagerService` | 多用户与用户目录 | `:1470-1472` |
| `AppsFilterImpl` | 包可见性过滤 | `:1477-1478` |
| `PackageInstallerService` | 安装会话管理 | `:1504-1505` |

### 2.2 知识点二：构造函数与两把锁

```java
// PackageManagerService.java 行 1740-1762（实测，节选）
public PackageManagerService(PackageManagerServiceInjector injector, boolean onlyCore,
        boolean factoryTest, final String buildFingerprint, final boolean isEngBuild,
        final boolean isUserDebugBuild, final int sdkVersion, final String incrementalVersion) {
    ...
    mInjector = injector;
    mInjector.getSystemWrapper().disablePackageCaches();              // 行 1748
    ...
    mInjector.bootstrap(this);
    mLock = injector.getLock();                                        // 行 1755
    mPackageStateWriteLock = mLock;
    mInstallLock = injector.getInstallLock();                          // 行 1757
    LockGuard.installLock(mLock, LockGuard.INDEX_PACKAGES);            // 行 1758
    EventLog.writeEvent(EventLogTags.BOOT_PROGRESS_PMS_START, ...);    // 行 1759
    ...
}
```

**描述**：`mLock` 保护包状态、组件索引、Settings 内存结构；`mInstallLock` 保护安装/扫描/删除这类会碰文件系统与 `installd` 的慢操作。`LockGuard.installLock` 把 `mLock` 登记为「第 INDEX_PACKAGES 把锁」，用于运行期检测锁序反转。

**为什么必须两把锁**：如果所有操作都用一把锁，安装一个大 APK 的几十毫秒会阻塞所有 `getPackageInfo` 查询；拆开后，读查询走 `mLock` 或快照，安装慢操作走 `mInstallLock`，两者只在「提交包状态」的短临界区里交叉。

```mermaid
graph LR
    A["安装线程"] -->|先 mInstallLock| B["拷贝 解析 校验"]
    B -->|再 mLock| C["提交 mPackages 与 Settings"]
    D["查询线程"] -->|只拿 mLock 或快照| E["读包信息"]
    C -->|释放| E
```

**评述**：注意锁序是 `mInstallLock → mLock`，不能反过来。源码里大量 `synchronized (mPm.mInstallLock)` 外层再 `synchronized (mPm.mLock)` 的写法，都是这个顺序。

### 2.3 知识点三：服务注册与两套接口

```java
// PackageManagerService.java 行 1571-1576（实测）
IPackageManagerImpl iPackageManager = m.new IPackageManagerImpl();
ServiceManager.addService("package", iPackageManager);                 // 行 1572
final PackageManagerNative pmn = new PackageManagerNative(m);
ServiceManager.addService("package_native", pmn);                      // 行 1574
LocalManagerRegistry.addManager(PackageManagerLocal.class, m.new PackageManagerLocalImpl());
return Pair.create(m, iPackageManager);
```

**描述**：PKMS 对外至少有三套接口：

1. `IPackageManager`（服务名 `package`）：App 侧 `PackageManager` 的 Binder 后端，受权限与可见性限制；
2. `PackageManagerNative`（服务名 `package_native`）：给 native 进程用的精简接口；
3. `PackageManagerInternal`（`PackageManagerService.java:6135` 的内部类）：给系统进程（AMS、WMS、Permission 等）用的高权限接口，不走 Binder。

**为什么分三套**：App 与系统服务的权限模型不同。App 只能看自己被允许看的包；系统服务需要全量视图与内部操作（如 `setEnabledSetting`、`grantRuntimePermission`）。用不同接口可以把权限检查放在边界上，避免内部调用反复做 Binder 校验。

**表：接口对比**

| 接口 | 调用方 | 是否跨进程 | 权限模型 | 典型方法 |
|---|---|---|---|---|
| `IPackageManager` | App / adb shell | 是 | 严格，受包可见性约束 | `getPackageInfo`、`resolveIntent` |
| `PackageManagerNative` | native 进程 | 是 | 精简 | `getInstallerPackageName` 等 |
| `PackageManagerInternal` | system_server 内服务 | 否 | 系统级 | `getPackageList`、`setEnabledSetting` |

### 2.4 知识点四：`systemReady` 是能力开关

```java
// PackageManagerService.java 行 4075-4087（实测，节选）
public void systemReady() {
    PackageManagerServiceUtils.enforceSystemOrRoot(
            "Only the system can claim the system is ready");         // 行 4076-4077

    final ContentResolver resolver = mContext.getContentResolver();
    if (mReleaseOnSystemReady != null) {
        for (int i = mReleaseOnSystemReady.size() - 1; i >= 0; --i) {
            final File dstCodePath = mReleaseOnSystemReady.get(i);
            F2fsUtils.releaseCompressedBlocks(resolver, dstCodePath); // 行 4083
        }
        mReleaseOnSystemReady = null;
    }
    mSystemReady = true;                                              // 行 4087
    ...
}
```

**描述**：`systemReady` 之前，PKMS 已经完成扫描与 Settings 读取，但还处于「引导期」；之后它才允许完整查询、广播、权限联动。`mReleaseOnSystemReady` 里存的是需要等系统就绪后才能释放的压缩块路径（F2FS 压缩），避免开机早期 I/O 争抢。

**为什么单独一个阶段**：开机时很多服务并行启动，如果 PKMS 在扫描未完成时就对外服务，会出现「查不到包」「组件索引不全」的竞态。`mSystemReady` 是一个明确的栅栏。

### 2.5 知识点五：`PackageManagerInternalImpl` 是系统服务的后门

```java
// PackageManagerService.java 行 6135-6157（实测，节选）
private class PackageManagerInternalImpl extends PackageManagerInternalBase {
    public PackageManagerInternalImpl() {
        super(PackageManagerService.this);
    }
    @Override protected Context getContext() { return mContext; }
    @Override protected PermissionManagerServiceInternal getPermissionManager() {
        return mPermissionManager;
    }
    @Override protected AppDataHelper getAppDataHelper() { return mAppDataHelper; }
    @Override protected PackageObserverHelper getPackageObserverHelper() {
        return mPackageObserverHelper;
    }
    ...
}
```

**描述**：这是 `PackageManagerInternal` 的实现，供 `ActivityManagerService`、`WindowManagerService`、`PermissionManagerService` 等系统服务直接调用。它继承 `PackageManagerInternalBase`，把 PKMS 的内部字段（Context、Permission、AppData、Observer）暴露给基类方法。

**为什么不用 Binder**：系统服务与 PKMS 同进程，走 Binder 只会增加开销与权限检查复杂度；内部接口可以直接拿快照、批量操作，也能避免 App 伪造调用。

### 2.6 知识点六：`Computer` 快照让读路径不被写锁拖死

```java
// PackageManagerService.java 行 1529 附近构造完成后；ComputerEngine 类声明
// frameworks/base/services/core/java/com/android/server/pm/ComputerEngine.java 行 182（实测）
public class ComputerEngine implements Computer {
    ...
}
```

**描述**：`Computer` 是「某个时间点的包状态视图」。读请求（`getPackageInfo`、`queryIntentActivities`）拿到快照后，不需要一直持有 `mLock`；写操作更新 `mPackages` 后生成新快照。`ComputerEngine` 是快照查询的主力实现，`queryIntentActivitiesInternal`（`:513`）就在其中。

**为什么需要快照**：Android 的包查询极其频繁（每次 `startActivity`、每次 `bindService` 都可能查），如果都持写锁，安装/卸载会让整机卡顿。快照把「一致性」与「并发」解耦：读看到的是某一刻的稳定视图，写继续推进。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant PM as PackageManagerService
    participant INJ as Injector
    participant ST as Settings
    participant IA as InitAppsHelper
    participant SM as ServiceManager
    SS->>PM: main context installer onlyCore
    PM->>INJ: 创建 Injector 注入依赖
    PM->>PM: new PackageManagerService
    PM->>ST: readLPw 读 packages.xml
    PM->>IA: initSystemApps 扫描系统目录
    IA->>IA: scanDirTracedLI 解析 APK
    PM->>IA: initNonSystemApps 扫描 data 目录
    PM->>SM: addService package
    SS->>PM: systemReady
    PM->>PM: mSystemReady 等于 true
```

**评述**：注意 `readLPw` 在扫描之前还是之后，取决于构造函数里的顺序；实际代码先读 Settings 再扫描，以便扫描时能复用已有的 `PackageSetting`（ABI、签名、用户态）。扫描完成后 `addService` 才让外部看到服务。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. PKMS 到底负责什么？
**常考厂商**：小米 / OPPO / 字节
**考点**：职责边界
**答案**：
- 包生命周期：扫描、安装、更新、卸载、回滚（`InstallPackageHelper.java:935`、`RemovePackageHelper.java:121`）。
- 清单解析与组件索引：`ParsingPackageUtils.parsePackage`（`:371`）、`ComponentResolver.addAllComponents`（`resolution/ComponentResolver.java:190`）。
- 权限、签名、用户态、dexopt 编排。
- **加分项**：PKMS 不负责「进程启动」，那是 AMS/Zygote 的事；PKMS 只提供包与组件信息。

### Q2. `PackageManager` 和 `PackageManagerService` 有什么区别？
**常考厂商**：华为 / 荣耀
**考点**：客户端与服务端
**答案**：
- `PackageManager` 是 App 侧 API，`Context.getPackageManager()` 拿到的是 `ApplicationPackageManager`。
- `PackageManagerService` 是 `system_server` 里的服务实现，注册为 `IPackageManager`（`PackageManagerService.java:1572`）。
- App 的查询最终 Binder 到 `IPackageManager`；系统服务可用 `PackageManagerInternal`（`:6135`）绕过 Binder。
- **加分项**：`PackageManager` 还有 `PackageManagerNative`（`:1574`）给 native 进程。

### Q3. 为什么 PKMS 需要两把锁？
**常考厂商**：字节 / 美团
**考点**：并发设计
**答案**：
- `mInstallLock` 串行化安装/扫描等慢 I/O；`mLock` 保护包状态与索引。
- 锁序固定为 `mInstallLock → mLock`，由 `LockGuard.installLock(mLock, INDEX_PACKAGES)`（`:1758`）登记。
- 读路径尽量用 `Computer` 快照，避免被写锁阻塞。
- **加分项**：如果只用一把锁，安装大 APK 会阻塞所有包查询，导致桌面/AMS 卡顿。

### Q4. PKMS 启动为什么慢？怎么优化？
**常考厂商**：小米 / 比亚迪
**考点**：开机性能
**答案**：
- 慢在扫描 APK、解析 Manifest、读 `packages.xml`、dexopt 检查。
- 优化：`PackageCacher` 缓存解析结果、并行扫描（`ExecutorService`）、延迟非核心包、减少系统预置包、`InitAppsHelper` 的 `scanDirTracedLI`（`:396`）按目录并行。
- **加分项**：先用 `dumpsys package` 与 `boot_progress_pms_*` 事件定位是扫描慢还是 Settings 慢。

### Q5. `systemReady` 做了什么？
**常考厂商**：OPPO / vivo
**考点**：启动阶段
**答案**：
- 校验调用者是 system/root（`:4076`）。
- 释放 `mReleaseOnSystemReady` 里延迟释放的 F2FS 压缩块（`:4083`）。
- 置 `mSystemReady = true`（`:4087`），之后才允许完整查询与权限联动。
- **加分项**：在此之前的查询可能看不到全部包，属于引导期行为。

### Q6. `PackageManagerInternal` 和 `IPackageManager` 怎么选？
**常考厂商**：阿里 / 腾讯
**考点**：接口分层
**答案**：
- 系统进程内部优先用 `PackageManagerInternal`（`:6135`），同进程、无 Binder、权限模型简单。
- App 或跨进程客户端用 `IPackageManager`；它有包可见性与权限校验。
- **加分项**：内部接口不能暴露给 App，否则会绕过 `AppsFilter` 的可见性隔离。

### Q7. 包状态存在哪里？
**常考厂商**：字节 / 快手
**考点**：持久化
**答案**：
- 内存：`mPackages`（包名 → `AndroidPackage`）、`Settings.mPackages`（包名 → `PackageSetting`）。
- 磁盘：`/data/system/packages.xml`（`Settings.java:696`）、备份 `packages-backup.xml`（`:697`）、摘要 `packages.list`（`:698`）。
- **加分项**：`packages.xml` 是 XML，不是数据库；写入用备份 + fsync + 删除备份的原子流程（`:2463-2557`）。

### Q8. 多用户状态怎么存？
**常考厂商**：华为 / 车厂
**考点**：多用户
**答案**：
- 包级信息在 `PackageSetting`（`PackageSetting.java:77`）。
- 用户级状态在 `PackageUserStateImpl`（`pkg/PackageUserStateImpl.java:47`），按 userId 存在 `SparseArray`。
- 同一 APK 对 user 0 安装、对 user 10 未安装，靠用户态区分。
- **加分项**：`installed`、`enabled`、`stopped`、`hidden` 都是用户级字段。

### Q9. PKMS 与 AMS 是什么关系？
**常考厂商**：小米 / OPPO
**考点**：系统服务协作
**答案**：
- AMS 启动 Activity/Service 前要向 PKMS 查组件与包信息（`PackageManagerInternal` / `Computer`）。
- PKMS 安装/卸载后通过 `PackageManagerInternal` 的观察者通知 AMS 清理进程、更新组件。
- **加分项**：PKMS 不启动进程；它只告诉 AMS「这个组件存不存在、在哪个包、需要什么权限」。

### Q10. PKMS 挂了会怎样？
**常考厂商**：字节 / 车厂
**考点**：稳定性
**答案**：
- PKMS 在 `system_server` 进程内，挂了会触发 `system_server` 重启，最终整机软重启。
- 因此 PKMS 的关键路径要避免未捕获异常；安装失败要回滚，不能留下半状态。
- **加分项**：`Watchdog` 会监控 PKMS 相关锁；`packages.xml` 损坏时用备份恢复（`readLPw` 先读 `packages-backup.xml`，`Settings.java:2987`）。

---

## 5. 新手阅读指引

#### 第 1 步：先看 `main` 与构造函数
- **读什么**：`PackageManagerService.java` 行 1447-1531（`main`）、行 1740-1775（构造函数）。
- **为什么读**：先建立「依赖怎么注入、锁怎么创建、服务怎么注册」的骨架。
- **答案要点**：
  1. `main` 只装配，不扫描。
  2. 两把锁在 `main` 创建，构造函数里登记锁序。
  3. `Settings`、`Installer`、`PermissionManagerService` 都是注入的。
- **自测问题**：`mInstallLock` 和 `mLock` 谁先拿？

#### 第 2 步：再看扫描与 Settings
- **读什么**：`InitAppsHelper.java` 行 189（`initSystemApps`）、250（`initNonSystemApps`）、396（`scanDirTracedLI`）；`Settings.java` 行 2985（`readLPw`）。
- **为什么读**：这是开机最耗时的部分，也是「包从哪来」的答案。
- **答案要点**：
  1. 先扫系统目录（framework、priv-app、app、overlay），再扫 data 目录。
  2. `packages.xml` 先读，扫描时复用已有 `PackageSetting`。
  3. 扫描是并行执行的，`ExecutorService` 控制并发。
- **自测问题**：`/data/app` 与 `/system/app` 的扫描有什么区别？

#### 第 3 步：读 `systemReady` 与内部接口
- **读什么**：`PackageManagerService.java` 行 4075（`systemReady`）、行 6135（`PackageManagerInternalImpl`）；`ComputerEngine.java` 行 182。
- **为什么读**：理解「服务何时可用」与「系统服务怎么查包」。
- **答案要点**：
  1. `systemReady` 是栅栏，之前是引导期。
  2. 系统服务走 `PackageManagerInternal`，同进程无 Binder。
  3. 读查询走 `Computer` 快照。
- **自测问题**：为什么 AMS 不直接调 `IPackageManager`？

#### 动手验证
```bash
adb shell dumpsys package packages | head -40
adb shell dumpsys package <包名> | head -60
adb logcat -b events | grep -E "boot_progress_pms|packagemanager"
adb shell getprop | grep -E "ro.build.version|ro.product"
```

---

## 6. 边界说明

**深入分析**：
- PKMS 的启动装配、两把锁、`Settings` 读取、系统/数据目录扫描、`systemReady`、三套对外接口。

**简要说明**：
- `Installer` 与 `installd` 的 Binder 协议只讲调用点（`Installer.java:50`、`dexopt` `:611`），不展开 `installd` 内部。
- `PermissionManagerService` 的权限模型只讲与 PKMS 的交互，细节见 `06_permission`。
- dexopt 只讲编排入口，细节见 `10_dexopt`。

**明确不做**：
- 不猜测厂商 `PmsExt` 的私有扫描逻辑；本文只标注其调用点（`InitAppsHelper.java:199` 等）。
- 不把 `packages.xml` 当数据库；它是 XML 持久化文件。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["PKMS 架构与启动"]
    SS["SystemServer"]
    AMS["ActivityManagerService"]
    INST["Installer 与 installd"]
    SET["Settings packages.xml"]
    PERM["PermissionManagerService"]
    UM["UserManagerService"]
    ART["DexOpt 与 ART"]
    PIS["PackageInstallerService"]
    SELF --> SS
    SELF --> AMS
    SELF --> INST
    SELF --> SET
    SELF --> PERM
    SELF --> UM
    SELF --> ART
    SELF --> PIS
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| SystemServer | 启动/注册/systemReady | `SystemServer.java:1273`、`PackageManagerService.java:1447` | 系统服务启动编排 |
| AMS | 组件查询、包变更通知 | `PackageManagerInternal`、`ComputerEngine` | 启动组件、清理进程 |
| Installer/installd | 创建数据目录、dexopt | `Installer.java:50`、`:611` | 文件系统与编译 |
| Settings | 持久化包状态 | `Settings.java:2450`、`:2985` | `packages.xml` 读写 |
| PermissionManagerService | 权限授予/校验 | `permission/PermissionManagerService.java:99` | 运行时权限 |
| UserManagerService | 用户列表、用户目录 | `PackageManagerService.java:1470` | 多用户隔离 |
| DexOpt/ART | 编译应用代码 | `DexOptHelper.java:80`、`Installer.dexopt` | dexopt |
| PackageInstallerService | 安装会话 | `PackageInstallerService.java:130` | 会话生命周期 |

**逐模块业务说明**：
- **SystemServer**：负责在正确阶段调用 `PackageManagerService.main` 与 `systemReady`；PKMS 不自己决定启动时机。
- **AMS**：通过 `PackageManagerInternal` 拿组件与包信息；PKMS 安装/卸载后通知 AMS，AMS 再决定杀进程、更新任务栈。
- **Installer/installd**：PKMS 只发指令（创建/删除数据目录、dexopt），真正的文件操作在 `installd`；PKMS 不直接写应用数据目录。
- **Settings**：PKMS 的内存状态最终落到 `packages.xml`；Settings 负责序列化、备份、版本迁移与损坏恢复。
- **PermissionManagerService**：PKMS 解析 Manifest 里的权限声明，运行时授予/校验由 Permission 服务负责；两者通过 `PermissionManagerServiceInternal` 交互。
- **UserManagerService**：提供 userId 列表与用户目录；PKMS 按用户维护 `PackageUserStateImpl`。
- **DexOpt/ART**：PKMS 决定「什么时候编译哪个包」，`DexOptHelper` 调 `Installer.dexopt`，ART 执行编译。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 PKMS 当「安装器」**：安装只是它的一部分；扫描、组件索引、权限、签名、用户态都归它。
2. **把 `PackageManager` 与 `PackageManagerService` 混为一谈**：前者是 App API，后者是系统服务。
3. **以为 PKMS 只有一把锁**：实际是 `mInstallLock` + `mLock`，锁序不能反。
4. **以为 `packages.xml` 是数据库**：它是 XML；损坏时靠 `packages-backup.xml` 恢复。
5. **以为 PKMS 会启动进程**：进程启动是 AMS + Zygote 的事。

### 8.2 调试入口

```bash
# 包摘要
adb shell dumpsys package packages | head -50

# 单包详情
adb shell dumpsys package com.example.app | head -80

# 启动耗时事件
adb logcat -b events | grep -E "boot_progress_pms|packagemanager"

# 安装/扫描日志
adb logcat -s PackageManager PackageManagerService PackageInstaller
```

### 8.3 版本差异

- Android 13 把大量逻辑从 `PackageManagerService` 拆到 `InstallPackageHelper`、`InitAppsHelper`、`ComputerEngine`、`Settings`、`pkg/parsing/ParsingPackageUtils`；在老版本源码里搜不到这些类名，属于正常。
- `PackageParser` 在 Android 13 已演进为 `ParsingPackageUtils` + `ParsingPackage` 体系；不要照搬旧版 `PackageParser.parsePackage` 的结论。
- `PackageManagerInternalImpl` 是系统服务的主要入口；老版本的 `PackageManagerInternal` 方法更少。

### 8.4 面试陷阱

- **陷阱**：「PKMS 启动慢就是 dexopt 慢」——不一定，先区分扫描、Settings、dexopt 三段。
- **陷阱**：「读包信息一定要加锁」——现代实现优先用 `Computer` 快照。
- **高分思路**：先讲职责六面，再讲两把锁与快照，最后给一条真实调用链（`main → 构造 → scan → systemReady`）。

### 8.5 与其他专题的衔接

- 安装细节见 `02_install`。
- 扫描与目录见 `03_scan`。
- 解析与 Manifest 见 `04_parse`。
- `packages.xml` 见 `05_settings`。
- 权限见 `06_permission`。
- 组件查询见 `07_intent`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读懂 PKMS 怎么启动」变成「讲得出 PKMS 为什么这么启动」：先判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 进程与服务、Binder、`system_server` 是系统服务宿主 | 不看本文能说出 App 调 `PackageManager` 最终要走跨进程调用 | 答不出先补 Android 基础里的 Binder 与服务注册 |
| 最近发展区（借力可学会） | `main` 组合根、两把锁与锁序、`Injector` 注入、三套对外接口、`systemReady` 栅栏、`Computer` 快照 | 借助 2.1-2.6 的代码锚点，能复述 `main → new PackageManagerService → 扫描 → addService → systemReady` 主链 | 先看 2.1/2.2 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | `installd` 内部协议、`PermissionManagerService` 权限模型细节、dexopt 编排、厂商 `PmsExt` | 知道它们属于 `06_permission`、`10_dexopt` 或厂商边界即可 | 读第 6 章边界说明，后续看对应专题 |

**先行组织者（读前 30 秒）**：把 PKMS 想成一家「包户籍大厅」：`main` 是开门前的装修队，先把办事员（`Installer`、`Settings`、`PermissionManagerService`）请进来并装上两把锁（`mInstallLock` 管搬重物、`mLock` 管户口本）；开门（`addService`）之前先把所有户籍（扫描）录完；`systemReady` 才是正式挂牌营业。

**本专题 3 个代码锚点（记住这 3 处，启动主链就散不了）**：
1. `PackageManagerService.main` 行 1447：只装配 Injector、建两把锁与后台线程，行 1529 才 `new PackageManagerService`。
2. 构造函数行 1758 的 `LockGuard.installLock(mLock, LockGuard.INDEX_PACKAGES)`：固定 `mInstallLock → mLock` 锁序。
3. `systemReady` 行 4075 与行 4087 的 `mSystemReady = true`：服务从「引导期」进入「可用期」的栅栏。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `Injector`、`Binder`、`Computer` 这些词，把「PKMS 开机是怎么准备好的」讲明白。

**我的 30 秒人话版**：
> 手机开机时，系统里有个专门管「装了哪些 App、每个 App 有哪些组件」的大厅。开门之前，它先把记账本翻出来（读 `packages.xml`），再把手机里所有 App 登记一遍（扫描），并记下每个 App 的「户口本」（`PackageSetting`）。登记完才把窗口挂出来（`addService` 注册 `package`），等系统其他部门都起来了，再挂「正式营业」的牌子（`systemReady`）。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「大厅的办事员是谁请来的」 | `main` 行 1447-1531 创建 `PackageManagerServiceInjector`，把 `Installer`、`Settings`、`PermissionManagerService` 以 lambda 注入 | 不是硬编码 new，而是组合根统一装配，单测可替换 |
| 「两把锁各管什么」 | 构造函数行 1755-1758：`mLock = injector.getLock()`、`mInstallLock = injector.getInstallLock()`，`LockGuard.installLock` 登记锁序 | `mInstallLock` 串行化安装/扫描等慢 I/O，`mLock` 保护包状态与索引，顺序不能反 |
| 「窗口有哪些」 | 行 1572 注册 `IPackageManager`（服务名 `package`）、行 1574 注册 `PackageManagerNative`，`PackageManagerInternal` 见行 6135 | App 走 Binder 接口，系统服务走同进程内部接口，权限模型不同 |
| 「为什么查包不用一直锁着」 | `ComputerEngine.java` 行 182 实现快照视图，`getPackageInfo`/`queryIntentActivities` 走快照 | 读看到某一刻的稳定视图，不被安装卸载的写锁拖死 |

**本轮过关标准**：合上文档，能用「大厅 + 记账本 + 两把锁 + 挂牌营业」讲清 `main → 构造 → 扫描 → addService → systemReady` 的顺序，并说出「为什么 `systemReady` 之前查询可能看不到全部包」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：既然 `main` 行 1447 已经建了服务，为什么真正耗时的扫描在构造函数里？
   - **答**：`main` 是组合根，只负责装配依赖、建锁与后台 `HandlerThread`（行 1458），`new PackageManagerService`（行 1529）才在构造里读 Settings、调用 `InitAppsHelper` 扫描系统与数据目录；`main` 里再 `addService` 注册。
   - **源码证据**：2.1 节行 1447-1531、2.2 节行 1740-1762、第 3 章时序图的 `readLPw` 与 `initSystemApps`/`initNonSystemApps`。
2. **追问**：为什么必须是 `mInstallLock → mLock`，反过来会怎样？
   - **答**：安装慢操作先持 `mInstallLock`，最后在提交包状态的短临界区里再拿 `mLock`；若反序，查询线程持 `mLock` 等 `mInstallLock`、安装线程持 `mInstallLock` 等 `mLock` 就会死锁。`LockGuard.installLock(mLock, LockGuard.INDEX_PACKAGES)`（行 1758）把 `mLock` 登记为固定序位，运行期可检测锁序反转。
   - **源码证据**：2.2 节、Q3。
3. **追问**：AMS 为什么用 `PackageManagerInternal` 而不是 `IPackageManager`？
   - **答**：两者同进程，内部接口不经 Binder、权限模型简单，能直接拿快照与批量操作；`IPackageManager` 面向 App 与跨进程客户端，带包可见性与权限校验。内部接口实现见行 6135 的 `PackageManagerInternalImpl`。
   - **源码证据**：2.5 节、Q6、行 6135。
4. **追问**：`systemReady` 之前 PKMS 已经能查包了吗？
   - **答**：能收到部分调用但处于「引导期」，`systemReady` 行 4075 先校验调用者是 system/root（行 4076），再释放 `mReleaseOnSystemReady` 的 F2FS 压缩块（行 4083），行 4087 置 `mSystemReady = true` 后才允许完整查询与权限联动。
   - **源码证据**：2.4 节、Q5。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「PKMS 只有一把锁」→ 错。`mInstallLock` 与 `mLock` 分工明确，锁序固定（8.1 节、2.2 节）。
- **反例 2**：「PKMS 会启动 App 进程」→ 错。进程启动是 AMS + Zygote 的事，PKMS 只提供包与组件信息（Q9、8.1 节）。
- **反例 3**：「`packages.xml` 是数据库，坏了就丢状态」→ 错。它是 XML，写入走备份 + fsync 的原子流程（Q7），损坏时可从 `packages-backup.xml` 恢复（Q10）。
- **反例 4**：「读包信息一定要加锁」→ 现代实现优先用 `Computer` 快照（8.4 节陷阱）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `main`（行 1447）与构造函数（行 1740）各干了什么 → 回看 2.1、2.2。
2. 把 `mInstallLock` 与 `mLock` 的职责说反，或说不出锁序 → 回看 2.2、Q3。
3. 说不出 `systemReady` 前后差异与 `Computer` 快照的意义 → 回看 2.4、2.6、Q5。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 PKMS 架构与启动，并能把「组合根 + 分阶段 + 快照读」的框架迁移到其他系统服务。

**三句话压缩版**：
1. **是什么**：PKMS 是 Android 包世界的事实源，负责包生命周期、清单解析、组件索引、权限声明、签名与用户态，面向 App 提供 `IPackageManager`（行 1572），面向系统服务提供 `PackageManagerInternal`（行 6135）。
2. **怎么走**：`main` 行 1447 装配 `PackageManagerServiceInjector` → `new PackageManagerService` 行 1740 读 Settings、扫描系统与数据目录 → `addService("package", ...)` 行 1572 → `systemReady` 行 4075 置 `mSystemReady`。
3. **为什么/边界**：两把锁（`mInstallLock` 先、`mLock` 后，行 1758 登记）隔离慢 I/O 与状态写；`Computer` 快照让读路径不被写锁阻塞；`installd` 协议、权限模型细节、dexopt 编排属边界之外（第 6 章）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左侧画 `SystemServer` → 箭头到 `main 1447` → 分叉到两个框：`Injector`（Installer/Settings/Permission/UserManager）与两把锁 → 合并到 `new PKMS 1740` → 向下 `readLPw` + `initSystemApps`/`initNonSystemApps` → 右侧 `addService 1572` → 底部 `systemReady 4075 → mSystemReady = true 4087`；旁边标注 `ComputerEngine 182` 为读快照。

**迁移题（换场景仍用同一框架）**：
- 问题：如果让你给一个「包可见性过滤」新需求，说明它该接在 PKMS 启动与查询链路的哪一层？
- 参考思路：写状态/持久化归 `Settings` 与 `mLock` 保护；读路径过滤属于 `Computer` 快照的查询语义（`ComputerEngine` 与 `AppsFilterImpl` 的注入点见 2.1 节表）；对外暴露要走 `IPackageManager` 边界，内部服务走 `PackageManagerInternal`，不要在 `main` 装配阶段写业务逻辑。
- **参考思路的正确性提示**：`AppsFilterImpl` 的注入位置与过滤细节本文只在 2.1 节表格点出（`:1477-1478`），具体过滤实现需回到对应专题核实。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，按顺序说出 `main`、`PackageManagerService` 构造、扫描、`addService`、`systemReady` 各自的行号与职责。
2. 解释为什么锁序必须是 `mInstallLock → mLock`，并说明 `LockGuard.installLock`（行 1758）的作用。
3. 给定「开机后桌面查询包偶发查不到」，用「扫描是否完成 + `systemReady` 栅栏 + 读快照」三要素给出排查顺序。

**回到原文补课路径**：
- 主链与装配：回看第 2 章 2.1-2.3。
- 锁与并发：回看 2.2、2.6 与 Q3、Q6。
- 启动阶段与边界：回看 2.4、第 6 章、8.3-8.5；关联专题见第 7 章与 8.5 节。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
