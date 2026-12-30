# dexopt 与编译优化 · 源码陪读

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`pkm/10_dexopt/dexopt与性能.md`](../../10_dexopt/dexopt与性能.md)
> **前置知识**：知道 ART 会把 DEX 编译成 oat/vdex；了解 `speed`、`speed-profile`、`verify` 等 compiler filter；用过 `cmd package compile`。
> **预计时长**：2 小时（Stage 1 约 30 分钟，Stage 2 约 35 分钟，Stage 3 约 35 分钟，Stage 4 约 20 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测。

**关键行号速查表**：

| 环节 | 位置 | 核实行号 |
|---|---|---|
| `DexOptHelper` | `.../pm/DexOptHelper.java` | 80 |
| `performDexOptUpgrade` | 同上 | 114 |
| `performDexOptWithStatus` | 同上 | 405 |
| `performDexOptTraced` | 同上 | 409 |
| `performDexOptInternal` | 同上 | 422 |
| `PackageDexOptimizer` | `.../pm/PackageDexOptimizer.java` | 101 |
| `performDexOpt` | 同上 | 216 |
| `performDexOptLI` | 同上 | 256 |
| `Installer` | `.../pm/Installer.java` | 50 |
| `Installer.dexopt` | 同上 | 611 |
| `BackgroundDexOptService` | `.../pm/BackgroundDexOptService.java` | 76 |
| `DexoptOptions` | `.../pm/dex/DexoptOptions.java` | 24 |
| shell `compile` 入口 | `.../pm/PackageManagerShellCommand.java` | `runCompile` 1771 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant BOOT as 开机升级路径
    participant SHELL as PackageManagerShellCommand
    participant BG as BackgroundDexOptService
    participant DH as DexOptHelper
    participant PDO as PackageDexOptimizer
    participant INS as Installer
    participant ILD as installd
    BOOT->>DH: performDexOptUpgrade 行114
    SHELL->>DH: runCompile 行1771 转 performDexOptWithStatus 行405
    BG->>DH: 按使用频率与 profile 选包
    DH->>DH: performDexOptTraced 行409
    DH->>DH: performDexOptInternal 行422
    Note over DH: mPm.mLock 内取 AndroidPackage 与 PackageSetting 行425 到 434
    DH->>PDO: 锁外 performDexOptInternalWithDependenciesLI 行437
    PDO->>PDO: performDexOpt 行216 拒绝 android 包与 canOptimizePackage
    PDO->>PDO: performDexOptLI 行256 计算 instructionSets 与 code paths
    PDO->>INS: dexopt 行611
    INS->>ILD: mInstalld.dexopt 行623
    ILD-->>INS: 返回编译结果
    alt 编译失败
        INS-->>PDO: 抛 InstallerException
        PDO-->>DH: 转 DEX_OPT_FAILED
    else 编译成功
        PDO-->>DH: 返回 dexopt 结果
    end
```

**看图要点**：开机、手动、后台三条入口最终都汇聚到 `DexOptHelper.performDexOptTraced`，锁内只取包、锁外交给 `PackageDexOptimizer` 做包级检查，最后通过 `Installer.dexopt` 调 `installd` 执行真正的编译；失败会上抛并转成 `DEX_OPT_FAILED`。

---

## Stage 1：三条入口

**打开**：`DexOptHelper.java` 行 **80**（类）、**114**（`performDexOptUpgrade`）、**405**（`performDexOptWithStatus`）、**409**（`performDexOptTraced`）、**422**（`performDexOptInternal`）；`BackgroundDexOptService.java` 行 **76**；`PackageManagerShellCommand.java` 行 **1771**（`runCompile`）。

**先看什么（带着问题）**：开机 dexopt、后台 dexopt、`cmd package compile` 三条路有什么区别？为什么都要经过 `DexOptHelper`？

**答案要点（读完核对）**：

1. 开机升级路径 `performDexOptUpgrade`（行 114）在 OTA/首次开机时批量编译，按 `pm.dexopt.boot` 等属性选择 filter。
2. 手动路径 `cmd package compile`（`runCompile` 行 1771）支持 `-m <filter>`、`-f`、`-r <reason>`、`-a`、`--reset` 等参数。
3. 后台路径 `BackgroundDexOptService`（行 76）在空闲/充电时做 bg-dexopt，按使用频率与 profile 选择包。
4. 三条路都走 `performDexOptWithStatus`（行 405）→ `performDexOptTraced`（行 409）→ `performDexOptInternal`（行 422），保证锁、stats、日志一致。
5. `performDexOptInternal` 在 `mPm.mLock` 里取 `AndroidPackage`/`PackageSetting`（行 425-434），再在锁外 `performDexOptInternalWithDependenciesLI`（行 437）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant BOOT as 开机升级路径
    participant ADB as adb shell
    participant SCMD as PackageManagerShellCommand
    participant BG as BackgroundDexOptService
    participant DH as DexOptHelper
    participant LOCK as mPm.mLock
    DH->>DH: 行80 类定义
    BOOT->>DH: performDexOptUpgrade 行114 按 pm.dexopt.boot 批量编译
    ADB->>SCMD: cmd package compile 参数 -m -f -r --reset
    SCMD->>SCMD: runCompile 行1771
    SCMD->>DH: 转 performDexOptWithStatus 行405
    BG->>DH: 空闲或充电时触发 bg-dexopt
    DH->>DH: performDexOptWithStatus 行405 与 performDexOptTraced 行409
    DH->>DH: performDexOptInternal 行422
    DH->>LOCK: 锁内取 AndroidPackage 与 PackageSetting 行425 到 434
    LOCK-->>DH: 返回包与设置
    DH->>DH: 锁外 performDexOptInternalWithDependenciesLI 行437
```

**看图要点**：三条入口的参数与触发时机不同，但都统一经过 `performDexOptWithStatus`、`performDexOptTraced`、`performDexOptInternal`；锁内仅取包对象，编译在锁外进行。

**自测问题**：
- 为什么 `performDexOptInternal` 要把「取包」放在锁内、「编译」放在锁外？
- 开机 dexopt 与后台 dexopt 的 compiler filter 为什么不同？

---

## Stage 2：`PackageDexOptimizer` 的包级检查

**打开**：`PackageDexOptimizer.java` 行 **101**（类）、**216**（`performDexOpt`）、**256**（`performDexOptLI`）。

**先看什么（带着问题）**：哪些包会被跳过？为什么要拿 `mInstallLock` 与 wake lock？`instructionSets` 怎么决定？

**答案要点（读完核对）**：

1. `performDexOpt`（行 216）先拒绝 `android`（system_server）包（行 219-222），要求 uid 有效（行 223-226），再 `canOptimizePackage` 判断（行 227-229）。
2. 然后在 `mInstallLock` 内拿 wake lock（行 230-237），避免编译过程中被休眠/并发安装打断。
3. `performDexOptLI`（行 256）计算 shared libraries、`instructionSets`（行 263-267）、所有 code paths（行 268），再逐个 dex 文件处理。
4. 它会根据 `CompilerStats`、`PackageDexUsage`、profile 判断「是否需要重新编译、用什么 filter」。
5. 跳过条件包括：包不可优化、`dexoptNeeded == NO_NEED`、filter 不支持、存储不足等。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant CALL as 调用方 DexOptHelper
    participant PDO as PackageDexOptimizer
    participant MIF as mInstallLock
    participant WL as wake lock
    participant STAT as CompilerStats 与 PackageDexUsage
    CALL->>PDO: performDexOpt 行216
    alt 包名为 android 行219 到 222
        PDO-->>CALL: 拒绝 system_server 包
    else uid 无效或 canOptimizePackage 失败 行223 到 229
        PDO-->>CALL: 跳过该包
    else 可以优化
        PDO->>MIF: 持有 mInstallLock 取得 wake lock 行230 到 237
        MIF->>WL: 避免休眠与并发安装打断
        PDO->>PDO: performDexOptLI 行256
        PDO->>PDO: 计算 instructionSets 行263 到 267 与全部 code paths 行268
        PDO->>STAT: 查 CompilerStats PackageDexUsage profile
        STAT-->>PDO: 是否重新编译与选择 filter
        alt dexoptNeeded 为 NO_NEED 或 filter 不支持或存储不足
            PDO-->>CALL: 跳过
        else 需要编译
            PDO-->>CALL: 进入 Installer.dexopt
        end
    end
```

**看图要点**：先拒绝 `android` 包、校验 uid 与 `canOptimizePackage`，再在 `mInstallLock` 内拿 wake lock；`performDexOptLI` 计算 `instructionSets` 与 code paths 并结合统计与 profile 决定是否跳过。

**自测问题**：
- 为什么 system_server 的 dexopt 要走 `DexManager` 的特殊路径？
- `instructionSets` 选错会导致什么？

---

## Stage 3：`Installer.dexopt` 与 `installd`

**打开**：`Installer.java` 行 **50**（类）、**611-629**（`dexopt`）。

**先看什么（带着问题）**：`Installer.dexopt` 的参数里哪些决定编译结果？`compilerFilter` 与 `compilationReason` 有什么区别？`dexoptNeeded` 有哪几种取值？

**答案要点（读完核对）**：

1. `Installer`（行 50）是 PKMS 与 `installd` 的桥；`dexopt`（行 611）把参数透传给 `mInstalld.dexopt`（行 623）。
2. 关键参数：`apkPath`、`uid`、`pkgName`、`instructionSet`、`dexoptNeeded`、`outputPath`、`dexFlags`、`compilerFilter`、`classLoaderContext`、`seInfo`、`downgrade`、`targetSdkVersion`、`profileName`、`dexMetadataPath`、`compilationReason`。
3. `dexoptNeeded` 常见取值：`NO_NEED`、`NEEDED`、`UNKNOWN`；由 `DexOptHelper`/`PackageDexOptimizer` 根据 oat 状态判断。
4. `compilerFilter` 决定编译深度：`verify`（只校验）、`quicken`、`speed`（全 AOT）、`speed-profile`（按 profile）、`everything` 等。
5. `compilationReason` 只用于统计/策略（install、boot、bg-dexopt、cmdline 等），不改变编译算法。
6. 编译失败抛 `InstallerException`，上层转成 `DEX_OPT_FAILED`；`controlDexOptBlocking` 可取消挂起编译。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant PDO as PackageDexOptimizer
    participant INS as Installer
    participant ILD as installd
    PDO->>INS: dexopt 行611
    INS->>INS: 组装 apkPath uid pkgName instructionSet dexoptNeeded
    INS->>INS: 组装 outputPath dexFlags compilerFilter classLoaderContext seInfo
    INS->>INS: 组装 downgrade targetSdkVersion profileName dexMetadataPath compilationReason
    INS->>ILD: mInstalld.dexopt 行623
    alt 编译成功
        ILD-->>INS: 返回编译结果
        INS-->>PDO: 返回成功
    else 编译失败
        ILD-->>INS: 返回错误
        INS-->>PDO: 抛 InstallerException 上层转 DEX_OPT_FAILED
    end
    Note over INS,ILD: compilerFilter 决定编译深度 compilationReason 只用于统计与策略
```

**看图要点**：`Installer.dexopt` 只负责把 `apkPath`、`dexoptNeeded`、`compilerFilter`、`classLoaderContext`、`compilationReason` 等参数透传给 `installd`；`compilerFilter` 决定编译深度，`compilationReason` 只影响统计与策略。

**自测问题**：
- `speed` 与 `speed-profile` 的取舍是什么？
- 为什么 dexopt 要与 `classLoaderContext` 一起传？

---

## Stage 4：验证与调优

**打开**：`DexOptHelper.java` 行 **405-441**；`PackageManagerShellCommand.java` 行 **1771-1810**；`DexoptOptions.java` 行 **24**。

**先看什么（带着问题）**：怎么确认一个包编译到了什么程度？`dumpsys package` 里哪些字段能看出 dexopt 状态？调优应该改属性还是改调用参数？

**答案要点（读完核对）**：

1. `adb shell cmd package compile -m speed -f <包名>` 强制全量编译；`-m speed-profile` 按 profile；`--reset` 清除编译产物。
2. `adb shell dumpsys package <包名>` 的 `Dexopt state` 段列出各 code path 的 status、filter、reason。
3. `adb shell cmd package bg-dexopt-job` 可手动触发后台任务（基线支持时）。
4. 系统属性 `pm.dexopt.install`、`pm.dexopt.boot`、`pm.dexopt.bg-dexopt` 决定不同场景的默认 filter；改属性要重启或重新触发。
5. 调优优先级：先确认 profile 是否采集（`dalvik.vm.usejitprofiles`），再调 filter；盲目全量 `speed` 会增加安装时间与存储占用。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant SCMD as PackageManagerShellCommand
    participant DH as DexOptHelper
    participant PKM as PackageManagerService
    participant BG as BackgroundDexOptService
    ADB->>SCMD: cmd package compile -m speed -f 包名
    SCMD->>DH: runCompile 行1771 转 performDexOptWithStatus 行405
    DH->>DH: performDexOptTraced 行409 与 performDexOptInternal 行422
    DH-->>ADB: 返回编译结果
    ADB->>SCMD: cmd package compile --reset 包名
    SCMD->>DH: 清除编译产物
    ADB->>PKM: dumpsys package 包名
    PKM-->>ADB: Dexopt state 段列出各 code path 的 status filter reason
    ADB->>BG: cmd package bg-dexopt-job
    BG->>BG: 手动触发后台任务
    Note over PKM: 属性 pm.dexopt.install 与 pm.dexopt.boot 与 pm.dexopt.bg-dexopt 决定默认 filter
```

**看图要点**：验证用 `cmd package compile` 强制编译或 reset，用 `dumpsys package` 的 `Dexopt state` 段看 status、filter、reason；默认 filter 由 `pm.dexopt.*` 属性决定，调优先看 profile 再动 filter。

**自测问题**：
- 为什么 `speed-profile` 在冷启动上可能不如 `speed`，但安装/存储成本更低？
- `dumpsys package` 显示 `verify`，说明什么？

---

### compiler filter 对比

| filter | 做什么 | 启动/存储取舍 | 典型场景 |
|---|---|---|---|
| `verify` | 只校验 DEX，不编译 | 启动慢、存储小 | 低优先级包 |
| `quicken` | 轻量优化 | 折中 | 旧版本/特殊场景 |
| `speed` | 全量 AOT 编译 | 启动快、存储大 | 核心系统 App |
| `speed-profile` | 按 profile 编译热点 | 启动较快、存储适中 | 大多数应用 |
| `everything` | 最大优化 | 编译最久、存储最大 | 调试/基准 |

> filter 的可用值与默认值由 ART 与 `pm.dexopt.*` 属性决定，不同基线可能不同。

**卡点清单**：

- `DexOptHelper` 是入口，真正包级逻辑在 `PackageDexOptimizer`；真正编译在 `installd`。
- `performDexOptInternal` 锁内只取包，编译在锁外；不要以为整个 dexopt 都持 `mLock`。
- `compilerFilter` 与 `compilationReason` 不同：前者决定怎么编译，后者只影响策略/统计。
- `system_server` 的 dexopt 走特殊路径，不在普通 `PackageDexOptimizer.performDexOpt` 里。
- 本基线是 MTK 定制分支，`performDexOptTraced` 里有 `Mtprof` 打点；以实际源码为准。

**通关标准**：

- 能画出「开机/手动/后台 → DexOptHelper → PackageDexOptimizer → Installer → installd」的链路。
- 能解释 `dexoptNeeded`、`compilerFilter`、`compilationReason` 三个参数的作用。
- 能用 `cmd package compile` 与 `dumpsys package` 验证一个包的编译状态。

**回到专题**：看 [`pkm/10_dexopt/dexopt与性能.md`](../../10_dexopt/dexopt与性能.md) 的「2. 核心代码剖析」；再读 [`pkm/reading/02_install/安装流程陪读.md`](../02_install/安装流程陪读.md) 理解安装后触发 dexopt 的时机。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
