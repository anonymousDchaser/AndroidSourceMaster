# PKMS 启动与职责边界 · 源码陪读

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`pkm/01_architecture/PKMS架构与启动.md`](../../01_architecture/PKMS架构与启动.md)
> **前置知识**：知道 `system_server` 是 Android 的系统服务进程；了解 Binder 服务注册与 `ServiceManager`；用过 `adb shell dumpsys package`。
> **预计时长**：2 小时（Stage 1 约 25 分钟，Stage 2 约 30 分钟，Stage 3 约 35 分钟，Stage 4 约 30 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测。

**关键行号速查表**：

| 环节 | 位置 | 核实行号 |
|---|---|---|
| SystemServer 拉起 PKMS | `frameworks/base/services/java/com/android/server/SystemServer.java` | 1273 |
| PKMS `main` | `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java` | 1447 |
| 构造调用 | 同上 | 1529 |
| 生产构造实现 | 同上 | 1740 |
| `systemReady` | 同上 | 4075 |
| `PackageManagerInternalImpl` | 同上 | 6135 |
| 系统 App 扫描入口 | `.../pm/InitAppsHelper.java` | `initSystemApps` 189 |
| 非系统 App 扫描 | 同上 | `initNonSystemApps` 250 |
| 目录扫描 | 同上 | `scanDirTracedLI` 396 |
| 单包扫描 | `.../pm/ScanPackageUtils.java` | 104 类；`scanPackageOnlyLI` 117 |
| Settings 读取 | `.../pm/Settings.java` | `readLPw` 2985 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant PM as PackageManagerService
    participant INJ as PackageManagerServiceInjector
    participant ST as Settings
    participant IA as InitAppsHelper
    participant SP as ScanPackageUtils
    participant INT as PackageManagerInternalImpl
    SS->>PM: 启动引导服务 调 main 行1273 与 行1447
    PM->>INJ: 组装依赖 行1463
    INJ->>INJ: PermissionManagerService.create 行1468
    INJ->>INJ: UserManagerService 行1470
    INJ->>INJ: PackageInstallerService 行1504
    INJ->>INJ: BackgroundDexOptService 行1520
    PM->>PM: 生产构造 行1740 加 bootstrap
    PM->>ST: readLPw 行2985 读 packages.xml
    PM->>IA: initSystemApps 行189
    IA->>SP: scanPackageOnlyLI 行117 扫描解析
    PM->>IA: initNonSystemApps 行250
    PM-->>SS: 返回 Pair 本地实例与 IPackageManager
    SS->>PM: systemReady 行4075
    PM->>PM: 释放压缩块 置 mSystemReady
    PM->>INT: 提供内部本地接口 行6135
```

**看图要点**：PKMS 的启动分两段——构造阶段「建 Injector 邻居、读 Settings、先扫系统包再扫 /data/app」，`systemReady` 阶段才「释放压缩块、注册观察者、置就绪标志、对外提供 PackageManagerInternal 与 IPackageManager」。全景图对应了两个对外接口的分工：本地接口给 AMS/WMS 同进程调用，Binder 接口给其它进程。很多「开机后包缺失」问题，根因在构造阶段的依赖注入、扫描顺序或 Settings 读取，而不是 `systemReady`。

---

## Stage 1：SystemServer 怎么把 PKMS 拉起来

**打开**：`frameworks/base/services/java/com/android/server/SystemServer.java` 行 **1273**；`PackageManagerService.java` 行 **1447-1532**。

**先看什么（带着问题）**：`SystemServer` 为什么拿到的是一对 `Pair<PackageManagerService, IPackageManager>`？`main` 里为什么要先建 `PackageManagerServiceInjector`，再 `new PackageManagerService`？

**答案要点（读完核对）**：

1. `SystemServer` 在启动引导服务阶段调用 `PackageManagerService.main(...)`（行 1273），拿到 `Pair`：一个给 `system_server` 内部用的 `PackageManagerService` 实例，一个给其他进程用的 `IPackageManager` Binder 代理。
2. `main`（行 1447）先准备 `PackageManagerServiceInjector`（行 1463），把 `Context`、`Installer`、锁、`PackageAbiHelper`、后台 Handler、分区表等注入进去；再在行 1529 调构造。
3. 生产构造（行 1740；1637 是 `PackageManagerServiceTestParams` 测试专用构造）里 `mInjector.bootstrap(this)` 先做注入器自举，然后依次拿 `mAppsFilter`、`mComponentResolver`、`mSettings`、`mUserManager`、`mPermissionManager` 等。**依赖是在 Injector 里建好的**，不是 PKMS 自己 new 的。
4. `main` 返回前会把 `PackageManagerService` 挂到 `SystemServer` 的成员（`SystemServer.java:466` 的 `mPackageManagerService`），后续 `PackageManagerInternal` 的本地服务查询都从这里来。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant PM as PackageManagerService
    participant INJ as PackageManagerServiceInjector
    SS->>PM: main 行1273 调 行1447
    PM->>INJ: 新建 Injector 行1463
    Note over INJ: 注入 Context Installer 锁 PackageAbiHelper 后台 Handler 分区表
    PM->>PM: new PackageManagerService 行1529
    PM->>PM: 生产构造 行1740
    PM->>INJ: mInjector.bootstrap this
    INJ-->>PM: mAppsFilter mComponentResolver mSettings mUserManager mPermissionManager
    PM-->>SS: 返回 Pair 本地实例与 IPackageManager
    SS->>SS: 保存 mPackageManagerService 行466
```

**看图要点**：`main` 只是入口与胶水，依赖对象全部由 Injector 建好后注入；返回的 `Pair` 分别服务进程内与跨进程调用。

**自测问题**：
- 为什么 PKMS 要同时暴露 `PackageManagerService` 和 `IPackageManager` 两套接口？
- `PackageManagerServiceInjector` 里为什么要延迟创建 `PackageInstallerService`（行 1504）？

---

## Stage 2：构造阶段建了哪些「邻居」

**打开**：`PackageManagerService.java` 行 **1463-1523**；重点看行 **1468**（`PermissionManagerService.create`）、**1470**（`UserManagerService`）、**1504**（`PackageInstallerService`）、**1520**（`BackgroundDexOptService`）。

**先看什么（带着问题）**：PKMS 与权限、用户、安装会话、dexopt 四个模块的依赖方向是什么？谁先建、谁后建？为什么 `Settings` 要在扫描前就绪？

**答案要点（读完核对）**：

1. `PermissionManagerService.create`（行 1468）先于 PKMS 构造完成，因为包扫描过程中就要解析 `AndroidManifest` 里的权限声明。
2. `UserManagerService`（行 1470）提供用户列表；PKMS 的 `PackageUserState` 是「包 × 用户」二维状态，必须知道有哪些用户。
3. `PackageInstallerService`（行 1504）依赖 `PackageManagerService` 的扫描解析器；它负责会话，不负责真正的安装提交。
4. `BackgroundDexOptService`（行 1520）在后台做 dexopt，依赖 `DexManager` 与 PKMS；它不阻塞开机扫描。
5. `Settings` 是 PKMS 的持久化层，构造时就要把 `packages.xml` 读进来，否则扫描时无法判断「这个包是系统包还是已安装的更新包」。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant INJ as PackageManagerServiceInjector
    participant PERM as PermissionManagerService
    participant USER as UserManagerService
    participant ST as Settings
    participant PM as PackageManagerService
    participant PIS as PackageInstallerService
    participant BGD as BackgroundDexOptService
    INJ->>PERM: create 行1468 先于 PKMS 构造完成
    INJ->>USER: 提供用户列表 行1470
    INJ->>ST: 读取 packages.xml 供构造与扫描使用
    INJ->>PM: 注入建好的依赖
    PM->>ST: 扫描前判断系统包与已安装更新包
    PM->>PIS: 延迟创建 行1504 依赖扫描解析器
    PM->>BGD: 延迟创建 行1520 依赖 DexManager
    Note over BGD: 后台 dexopt 不阻塞开机扫描
```

**看图要点**：权限与用户服务必须先于包扫描完成，Settings 决定扫描判据，PackageInstallerService 与 BackgroundDexOptService 延迟创建以免拖慢启动。

**自测问题**：
- 如果把 `UserManagerService` 的创建挪到 PKMS 构造之后，会在哪个环节出问题？
- `PackageInstallerService` 与 `InstallPackageHelper` 的职责边界是什么？

---

## Stage 3：开机扫描的两条路径

**打开**：`InitAppsHelper.java` 行 **69**（类）、**189**（`initSystemApps`）、**250**（`initNonSystemApps`）、**396**（`scanDirTracedLI`）；`ScanPackageUtils.java` 行 **104**（类）、**117**（`scanPackageOnlyLI`）；`Settings.java` 行 **2985**（`readLPw`）。

**先看什么（带着问题）**：系统 App 和普通 App 的扫描顺序为什么不同？`scanDirTracedLI` 的 `scanFlags` 从哪里来？`readLPw` 与扫描谁先谁后？

**答案要点（读完核对）**：

1. `initSystemApps`（行 189）扫描 `framework`、`priv-app`、`app`、`overlay` 等系统分区目录；`initNonSystemApps`（行 250）扫描 `/data/app`。系统包先扫，保证 `sharedUserId`、`shared library`、权限定义先就绪。
2. `scanDirTracedLI`（行 396）对目录里的每个 APK 调 `scanPackageOnlyLI`（`ScanPackageUtils.java:117`），完成解析、签名收集、`PackageSetting` 创建。
3. `scanFlags` 由分区类型、是否为系统 App、是否 `onlyCore`、是否首次启动等决定；它会影响解析策略、权限授予、代码路径。
4. `Settings.readLPw`（行 2985）在扫描前把 `packages.xml` 里的历史状态读进来；扫描时用 `PackageSetting` 与历史状态合并，判断「系统包是否被更新过」「用户是否安装过」。
5. 首次开机没有 `packages.xml`，扫描结果会全量写入；OTA 后则要处理「系统分区包版本变化」与「/data 里的更新包」并存。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ST as Settings
    participant PM as PackageManagerService
    participant IA as InitAppsHelper
    participant DIR as scanDirTracedLI
    participant SP as ScanPackageUtils
    ST->>PM: readLPw 行2985 先读 packages.xml
    PM->>IA: initSystemApps 行189
    IA->>DIR: scanDirTracedLI 行396 扫描系统分区
    Note over IA: framework priv-app app overlay
    DIR->>SP: scanPackageOnlyLI 行117
    SP-->>IA: 解析 签名收集 创建 PackageSetting
    PM->>IA: initNonSystemApps 行250
    IA->>DIR: scanDirTracedLI 扫描 /data/app
    Note over DIR: scanFlags 由分区 系统App onlyCore 首次启动决定
    SP->>ST: 合并历史状态 判断系统包是否被更新
```

**看图要点**：Settings 先读出历史状态，系统包先于 `/data/app` 扫描；`scanDirTracedLI` 只是目录入口，单包解析与 `PackageSetting` 创建落在 `scanPackageOnlyLI`。

**自测问题**：
- 系统 App 被 `/data/app` 的更新包覆盖后，`PackageSetting` 的 `codePath` 指向哪里？
- `onlyCore` 为 true 时，哪些目录会被跳过？为什么？

---

## Stage 4：`systemReady` 与内部接口

**打开**：`PackageManagerService.java` 行 **4075-4120**（`systemReady`）、**6135**（`PackageManagerInternalImpl`）。

**先看什么（带着问题）**：`systemReady` 为什么只做「释放压缩块、注册观察者、置标志」，而不重新扫包？`PackageManagerInternal` 与 `IPackageManager` 有什么区别？

**答案要点（读完核对）**：

1. `systemReady`（行 4075）先校验调用者是 system/root，再释放 `mReleaseOnSystemReady` 里的 F2FS 压缩块，最后把 `mSystemReady` 置 true。
2. 它注册 `ContentObserver` 监听「临时应用是否禁用」等全局设置；这些设置变化不需要重新扫包，只影响后续查询。
3. `PackageManagerInternalImpl`（行 6135）是 `system_server` 内部的本地接口，给 AMS、WMS、权限服务等直接调用，**不走 Binder**；`IPackageManager` 是跨进程 Binder 接口。
4. 内部接口能拿到更底层的数据（`PackageStateInternal`、`PackageSetting`），外部接口只返回 `PackageInfo`、`ApplicationInfo` 等公开模型。
5. 调试时 `dumpsys package` 走的是 `PackageManagerService.dump`，能看到内部状态；`pm list packages` 走 shell 命令，看到的是公开结果。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant PM as PackageManagerService
    participant RO as root 或 system
    participant CO as ContentObserver
    participant INT as PackageManagerInternalImpl
    participant AMS as AMS 与 WMS
    participant SHELL as adb shell
    SS->>PM: systemReady 行4075
    PM->>RO: 校验调用者 system 或 root
    PM->>PM: 释放 mReleaseOnSystemReady 的 F2FS 压缩块
    PM->>CO: 注册监听 临时应用是否禁用
    PM->>PM: mSystemReady 置 true
    AMS->>INT: 本地调用 不走 Binder 行6135
    INT-->>AMS: 返回 PackageStateInternal 与 PackageSetting
    SHELL->>PM: dumpsys package 走 dump
    PM-->>SHELL: 输出内部状态
    SHELL->>PM: pm list packages 走公开结果
```

**看图要点**：`systemReady` 只做收尾与观察者注册，不再重新扫包；内部接口给同进程服务直接调用，外部调试命令经 dump 或 shell 路径看到不同层次的数据。

**自测问题**：
- 为什么 AMS 启动 Activity 时用 `PackageManagerInternal` 而不是 `IPackageManager`？
- `systemReady` 之后还能触发扫包吗？哪些场景会？

---

### 启动阶段常见症状速查

| 症状 | 可能阶段 | 排查入口 |
|---|---|---|
| 开机卡在开机动画 | PKMS 构造或系统包扫描 | `logcat -s PackageManager` 搜 `Finished scanning system apps` |
| 某个系统 App 不见了 | `initSystemApps` 扫描 | `pm path <包名>`、`dumpsys package <包名>` |
| 包状态回退到旧版本 | `readLPw` 读了备份 | 检查 `/data/system/packages-backup.xml` |
| 系统服务拿不到 PackageManagerInternal | `systemReady` 或本地服务注册 | `dumpsys package`、`logcat -s SystemServer` |
| 开机特别慢 | 系统包扫描 | `logcat` 里的 `Time:` 与 `packageCount` |
| 开机抛 IllegalStateException | privapp 权限白名单 | `logcat` 搜 `privapp-permissions` |

**卡点清单**：

- `PackageManagerService.main` 在行 1447，不在类开头；直接搜 `PackageManagerService main` 可能搜不到，搜 `Pair<PackageManagerService` 更稳。
- Android 13 把大量逻辑拆到 `InstallPackageHelper`、`InitAppsHelper`、`ComputerEngine`、`Settings`、`pkg/parsing/ParsingPackageUtils`；不要在 `PackageManagerService.java` 里死找安装/查询实现。
- `packages.xml` 是 XML 持久化文件，不是数据库；`packages.list` 是给 `installd`/`am` 的摘要。
- `PackageManager`（App API）≠ `PackageManagerService`（系统服务）；两者不要混写。
- 本基线是 MTK 定制分支，`systemReady` 之后可能有厂商扩展；以实际源码为准。

### 延伸阅读

- 先读专题正文的「2. 核心代码剖析」，再回来看本陪读的 Stage 答案。
- 对照 `pkm/_anchors.md` 的锚点表，自己用 `grep -n` 复核一遍关键行号。
- 动手改一个只读查询/日志，不要直接改持久化逻辑。

**通关标准**：

- 能画出 SystemServer → PKMS.main → 构造 → readLPw → initSystemApps/initNonSystemApps → systemReady 的启动链。
- 能解释 Injector 里权限、用户、安装会话、dexopt 四个邻居的依赖方向。
- 能用 `dumpsys package` 与 `pm list packages -f` 对照说出一个包的 codePath、版本、安装来源。

**回到专题**：看 [`pkm/01_architecture/PKMS架构与启动.md`](../../01_architecture/PKMS架构与启动.md) 的「1. 功能说明与设计理念」与「2. 核心代码剖析」；接着读 [`pkm/reading/03_scan_parse/扫描与解析陪读.md`](../03_scan_parse/扫描与解析陪读.md)。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
