# dexopt 与性能（功能 10）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/base/services/core/java/com/android/server/pm/DexOptHelper.java`、`PackageDexOptimizer.java`、`Installer.java`、`pm/dex/DexoptOptions.java`、`PackageManagerServiceCompilerMapping.java`、`BackgroundDexOptService.java`、`PackageManagerShellCommand.java`。
> 一句话摘要：dexopt 把 DEX 字节码编译成更高效的机器码/中间表示，编译过滤器（verify/quicken/speed/speed-profile）决定「编译多少」；PKMS 通过 `DexOptHelper` 编排、`PackageDexOptimizer` 选择包/依赖、`Installer.dexopt` 下发给 `installd`→`dex2oat`，再由后台任务/OTA/安装触发。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

dexopt 是「把 APK 里的 DEX 编译成 ART 可执行格式」的过程，产物在 `/data/dalvik-cache`（或 `/data/app/.../oat`）。关键概念：

| 概念 | 含义 |
|---|---|
| 编译过滤器 | `verify`、`quicken`、`speed`、`speed-profile`、`everything` 等，决定优化程度 |
| 编译原因 | `install`、`boot`、`bg-dexopt`、`ota`、`cmdline` 等，映射到不同过滤器 |
| Profile | 运行时记录的热点方法，`speed-profile` 只编译热点 |
| dex metadata | `.dm` 文件，携带 profile/编译参数，随安装下发 |
| dexopt 触发 | 安装、开机、OTA、后台空闲、手动 `cmd package compile` |

### 1.2 为什么（Why）——6 个设计要点

1. **启动性能**：解释执行 DEX 比 AOT/JIT 慢；dexopt 把常用方法提前编译，降低冷启动。
2. **空间/时间权衡**：`speed` 编译全部方法、产物大；`speed-profile` 只编译热点、产物小；`verify` 只校验不编译。
3. **后台/空闲执行**：`BackgroundDexOptService`（`:76`）在设备空闲/充电时跑，避免影响前台。
4. **OTA 后重编译**：系统升级会换 ART 版本，旧 oat 失效，需要 boot 后重新 dexopt。
5. **安装时按需**：安装时通常只 `verify`/`quicken`，把重编译留给后台/首次启动。
6. **厂商可调**：编译过滤器通过 `pm.dexopt.*` 系统属性映射，厂商可按项目调整（例如 C 平台定制的后台线程/CPU 集）。

### 1.3 怎么做（How）

一句话：**触发方（安装/开机/OTA/后台/命令）构造 `DexoptOptions` → `DexOptHelper.performDexOptTraced` 选包与依赖 → `PackageDexOptimizer.performDexOpt` 决定每个包/分割的过滤器 → `Installer.dexopt` 通过 Binder 调 `installd` → `dex2oat` 产出 oat/vdex → 更新 compiler stats**。

```mermaid
graph LR
    TRIG["安装 开机 OTA 后台 命令"]
    DH["DexOptHelper"]
    PDO["PackageDexOptimizer"]
    INS["Installer.dexopt"]
    ID["installd"]
    D2O["dex2oat"]
    OAT["oat 与 vdex"]
    TRIG --> DH --> PDO --> INS --> ID --> D2O --> OAT
```

**评述**：PKMS 不直接调 `dex2oat`，而是通过 `Installer` 的 Binder 接口下发给 `installd`；`installd` 再 fork `dex2oat`。这条边界让 PKMS 不需要持有 native 编译逻辑。

### 1.4 编译过滤器光谱

```mermaid
graph LR
    VERIFY["verify 只校验"]
    QUICK["quicken 轻量"]
    SPEEDP["speed-profile 热点"]
    SPEED["speed 全量"]
    EVERY["everything 最激进"]
    VERIFY --> QUICK --> SPEEDP --> SPEED --> EVERY
```

---

## 2. 核心代码剖析

### 2.1 知识点一：DexOptHelper 的编排入口

```java
// frameworks/base/services/core/java/com/android/server/pm/DexOptHelper.java 行 80、405-455 实测
final class DexOptHelper {                                           // 行 80
    /* package */ int performDexOptWithStatus(DexoptOptions options) { // 行 405
        return performDexOptTraced(options);
    }

    private int performDexOptTraced(DexoptOptions options) {          // 行 409
        // Trace 包裹，转入 performDexOptInternal
    }

    private int performDexOptInternal(DexoptOptions options) {        // 行 422
        AndroidPackage p;
        PackageSetting pkgSetting;
        synchronized (mPm.mLock) {
            p = mPm.mPackages.get(options.getPackageName());
            pkgSetting = mPm.mSettings.getPackageLPr(options.getPackageName());
            if (p == null || pkgSetting == null) {
                return PackageDexOptimizer.DEX_OPT_FAILED;            // 行 430
            }
            // 写 package usage / compiler stats
        }
        final long callingId = Binder.clearCallingIdentity();
        try {
            return performDexOptInternalWithDependenciesLI(p, pkgSetting, options); // 行 437
        } finally {
            Binder.restoreCallingIdentity(callingId);
        }
    }
}
```

**描述**：`DexOptHelper` 是 PKMS 侧的总编排：先查包与 `PackageSetting`，清 Binder 身份，再进入依赖处理（`:443`）。它不直接决定过滤器，而是把 `DexoptOptions` 传给 `PackageDexOptimizer`。

**为什么**：dexopt 可能耗时很长，必须清 Binder 身份避免被调用者的权限/超时影响；依赖处理（共享库、split）也在这里统一做。

### 2.2 知识点二：PackageDexOptimizer 选择包与分割

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageDexOptimizer.java 行 101、216-260 实测
public class PackageDexOptimizer {                                   // 行 101
    @DexOptResult
    int performDexOpt(AndroidPackage pkg, @NonNull PackageStateInternal pkgSetting,
            String[] instructionSets, CompilerStats.PackageStats packageStats,
            PackageDexUsage.PackageUseInfo packageUseInfo, DexoptOptions options) { // 行 216
        if (PLATFORM_PACKAGE_NAME.equals(pkg.getPackageName())) {
            throw new IllegalArgumentException("System server dexopting should be done via ...");
        }
        if (!canOptimizePackage(pkg)) {
            return DEX_OPT_SKIPPED;                                  // 行 228
        }
        synchronized (mInstallLock) {
            final long acquireTime = acquireWakeLockLI(pkg.getUid()); // 行 231
            try {
                return performDexOptLI(pkg, pkgSetting, instructionSets,
                        packageStats, packageUseInfo, options);       // 行 233
            } finally {
                releaseWakeLockLI(pkg.getUid());
            }
        }
    }
}
```

**描述**：`performDexOpt` 先排除 system_server（走 `DexManager` 特殊路径），再判断包是否可优化，然后持 `mInstallLock`、拿 wake lock、进入 `performDexOptLI`（`:256`）。`performDexOptLI` 会遍历 base/split、选择过滤器、调用 `Installer.dexopt`。

**为什么**：dexopt 需要独占安装锁（避免安装/卸载并发改文件），还要 wake lock 防止编译中途休眠；`canOptimizePackage` 排除不可优化包（如已废弃/无代码）。

### 2.3 知识点三：Installer.dexopt 是 PKMS 与 installd 的边界

```java
// frameworks/base/services/core/java/com/android/server/pm/Installer.java 行 50、611-628 实测
public class Installer extends SystemService {                       // 行 50
    public boolean dexopt(String apkPath, int uid, String pkgName, String instructionSet,
            int dexoptNeeded, @Nullable String outputPath, int dexFlags,
            String compilerFilter, @Nullable String volumeUuid, @Nullable String classLoaderContext,
            @Nullable String seInfo, boolean downgrade, int targetSdkVersion,
            @Nullable String profileName, @Nullable String dexMetadataPath,
            @Nullable String compilationReason) throws InstallerException { // 行 611
        assertValidInstructionSet(instructionSet);
        if (!checkBeforeRemote()) return false;
        try {
            return mInstalld.dexopt(apkPath, uid, pkgName, instructionSet, dexoptNeeded,
                    outputPath, dexFlags, compilerFilter, volumeUuid, classLoaderContext,
                    seInfo, downgrade, targetSdkVersion, profileName, dexMetadataPath,
                    compilationReason);                                  // 行 623
        } catch (Exception e) {
            throw InstallerException.from(e);
        }
    }
}
```

**描述**：`Installer` 是 PKMS 对 `installd` 的 Binder 封装；`dexopt` 把 APK 路径、UID、ISA、过滤器、profile、编译原因等传给 `installd`，由它 fork `dex2oat`。

**为什么**：dex2oat 需要 root/installd 权限、需要访问 APK 与 oat 目录；PKMS 运行在 system_server，不能直接执行 native 编译，必须通过 `installd` 的受控接口。

### 2.4 知识点四：DexoptOptions 与编译原因

```java
// frameworks/base/services/core/java/com/android/server/pm/dex/DexoptOptions.java 行 24、92-105 实测
public final class DexoptOptions {                                   // 行 24
    private final String mPackageName;
    private final String mCompilerFilter;
    private final int mFlags;
    private final int mCompilationReason;

    public DexoptOptions(String packageName, String compilerFilter, int flags) { // 行 92
        // ...
    }
    public DexoptOptions(String packageName, int compilationReason, int flags) {  // 行 96
        // ...
    }
    public DexoptOptions(String packageName, int compilationReason, String compilerFilter,
            int flags) {                                                  // 行 101
        // ...
    }
}
```

**描述**：`DexoptOptions` 封装「对哪个包、用什么过滤器、什么原因、什么 flags」。原因（reason）会映射到 `pm.dexopt.<reason>` 系统属性；如果调用方显式给过滤器，则覆盖映射。

**为什么**：不同场景需要不同编译强度：安装时 `verify` 快、后台 `speed-profile` 平衡、OTA 后 `speed` 保启动。原因与过滤器分离，便于厂商按项目调属性。

### 2.5 知识点五：编译过滤器映射

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageManagerServiceCompilerMapping.java 行 28-130 实测
public class PackageManagerServiceCompilerMapping {                   // 行 28
    public static final String REASON_STRINGS[] = {                   // 行 30
        "install", "install-fast", "install-bulk", "install-bulk-secondary",
        "install-bulk-downgraded", "install-bulk-secondary-downgraded",
        "boot", "boot-after-ota", "post-boot", "bg-dexopt", "ab-ota",
        "inactive", "shared", "cmdline", "unknown"
    };
    public static String getCompilerFilterForReason(int reason) {     // 行 121
        return getAndCheckValidity(reason);
    }
}
```

**描述**：每个 reason 对应一个 `pm.dexopt.<reason>` 属性；`getCompilerFilterForReason` 读取并校验属性值，非法值回退默认。`getDefaultCompilerFilter`（`:131`）从 `dalvik.vm.dex2oat-filter` 取默认值。

**为什么**：厂商/产品可以通过属性调整编译策略，不需要改代码；校验防止非法过滤器导致 dex2oat 失败。

**表：常见 reason 与默认过滤器（示意，实际以属性为准）**

| reason | 场景 | 常见过滤器 |
|---|---|---|
| install | 普通安装 | verify/quicken |
| install-fast | 快速安装 | verify |
| boot | 开机 | speed-profile/speed |
| boot-after-ota | OTA 后 | speed |
| bg-dexopt | 后台空闲 | speed-profile |
| cmdline | `cmd package compile` | 由参数指定 |

### 2.6 知识点六：后台 dexopt 与手动触发

```java
// frameworks/base/services/core/java/com/android/server/pm/BackgroundDexOptService.java 行 76、330-355 实测
public final class BackgroundDexOptService {                         // 行 76
    /* package */ boolean onStartJob(BackgroundDexOptJobService job, JobParameters params) { // 行 330
        Slog.i(TAG, "onStartJob:" + params.getJobId());
        boolean isPostBootUpdateJob = params.getJobId() == JOB_POST_BOOT_UPDATE;
        // 厂商定制：设置 background-dex2oat 线程/CPU 集
        if (pm.isStorageLow()) {
            Slog.w(TAG, "Low storage, skipping this run");           // 行 348
            markPostBootUpdateCompleted(params);
            return false;
        }
        List<String> pkgs = mDexOptHelper.getOptimizablePackages(pm.snapshotComputer()); // 行 354
        // ...
    }
}
```

**描述**：`BackgroundDexOptService` 由 JobScheduler 触发，在空闲/充电/存储充足时对可优化包跑 dexopt；`onStartJob` 先检查存储、再取可优化包列表。手动触发走 `PackageManagerShellCommand.runCompile`（`:1771`），最终也进 `DexOptHelper`。

**为什么**：dexopt 是 CPU/IO 密集，前台做会卡顿；后台任务用 JobScheduler 的约束（空闲/充电）降低对用户影响。

**厂商定制点**：本基线的 `onStartJob` 里有 `dalvik.vm.background-dex2oat-threads` / `cpu-set` 的 MTK 修改（`:334-343`），属于 C 平台定制可调项。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant TRIG as 安装 开机 OTA 后台 命令
    participant DH as DexOptHelper
    participant PDO as PackageDexOptimizer
    participant INS as Installer
    participant ID as installd
    participant D2O as dex2oat
    TRIG->>DH: performDexOptWithStatus
    DH->>DH: 查包 清 Binder 身份 处理依赖
    DH->>PDO: performDexOpt
    PDO->>PDO: canOptimize 加锁 wake lock
    PDO->>INS: dexopt 路径 uid 过滤器
    INS->>ID: Binder dexopt
    ID->>D2O: fork 编译
    D2O-->>ID: 产出 oat 与 vdex
    ID-->>INS: 结果
    INS-->>PDO: 结果
    PDO-->>DH: 结果
```

**评述**：PKMS 只做编排与策略，真正的编译在 `installd`/`dex2oat`；排查编译失败要先看 `installd` 日志，再看 `dex2oat` 参数。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. dexopt 是什么？为什么需要它？
**常考厂商**：小米 / OPPO
**考点**：AOT 编译
**答案**：
- 把 DEX 编译成 ART 的 oat/vdex，减少解释执行，提升启动/运行性能。
- 编译程度由过滤器决定：verify/quicken/speed-profile/speed/everything。
- **加分项**：dexopt 不是「必须全量」，`speed-profile` 只编译热点。

### Q2. 编译过滤器有哪些，怎么选？
**常考厂商**：华为 / 荣耀
**考点**：过滤器
**答案**：
- `verify` 只校验、`quicken` 轻量、`speed-profile` 热点、`speed` 全量、`everything` 最激进。
- 场景决定：安装用 verify/quicken，后台用 speed-profile，OTA 后用 speed。
- **加分项**：映射在 `pm.dexopt.<reason>` 属性，`getCompilerFilterForReason`（`:121`）读取。

### Q3. 安装时会做完整 dexopt 吗？
**常考厂商**：字节 / 腾讯
**考点**：安装触发
**答案**：
- 通常不会；安装时只做 verify/quicken，重编译留给后台/首次启动。
- `DexoptOptions` 的 reason 决定过滤器；安装 reason 的默认值偏轻。
- **加分项**：`install-fast` 可能只 verify，牺牲首次启动换安装速度。

### Q4. 后台 dexopt 什么时候跑？
**常考厂商**：OPPO / vivo
**考点**：BackgroundDexOptService
**答案**：
- `BackgroundDexOptService`（`:76`）由 JobScheduler 触发，通常在空闲/充电/存储充足时。
- `onStartJob`（`:330`）先检查低存储，再取可优化包。
- **加分项**：厂商可调后台线程/CPU 集（本基线 MTK 修改）。

### Q5. `speed` 和 `speed-profile` 有什么区别？
**常考厂商**：小米 / 阿里
**考点**：profile-guided
**答案**：
- `speed` 编译所有方法，产物大、启动快、编译慢。
- `speed-profile` 只编译 profile 中的热点方法，产物小、编译快，冷门方法走 JIT。
- **加分项**：profile 来自运行时记录/云下发，`.dm` 文件随安装携带。

### Q6. dexopt 为什么要在 installd 里做？
**常考厂商**：华为 / 比亚迪
**考点**：权限边界
**答案**：
- dex2oat 需要访问 APK/oat 目录、需要受控权限；system_server 不能直接执行 native 编译。
- `Installer.dexopt`（`:611`）通过 Binder 调 `installd`，由它 fork dex2oat。
- **加分项**：`installd` 还负责 SELinux 上下文、quota、文件属主。

### Q7. OTA 后为什么要重新 dexopt？
**常考厂商**：vivo / 传音
**考点**：ART 版本
**答案**：
- OTA 可能升级 ART，旧 oat/vdex 与新版不兼容，需要重新编译。
- `boot-after-ota` reason 使用更激进的过滤器，保证首次启动性能。
- **加分项**：A/B 设备可在后台槽预编译，减少重启后的等待。

### Q8. `cmd package compile` 怎么工作？
**常考厂商**：字节 / 美团
**考点**：手动触发
**答案**：
- `PackageManagerShellCommand.runCompile`（`:1771`）解析 `-m` 过滤器/`-f` 强制，构造 `DexoptOptions`。
- 最终进 `DexOptHelper`→`PackageDexOptimizer`→`Installer.dexopt`。
- **加分项**：`-m speed` 全量编译，`-m speed-profile` 按 profile，`-f` 忽略缓存。

### Q9. dexopt 失败怎么排查？
**常考厂商**：OPPO / 车厂
**考点**：调试
**答案**：
- 看 `logcat` 的 `PackageManager`/`installd`/`dex2oat`；看 `/data/dalvik-cache` 是否有产物。
- 常见原因：存储不足、SELinux 拒绝、profile 损坏、过滤器非法、APK 损坏。
- **加分项**：`dumpsys package dexopt` 可看编译状态与原因。

### Q10. dexopt 与启动性能/存储怎么权衡？
**常考厂商**：小米 / 华为
**考点**：工程权衡
**答案**：
- 全量 `speed` 启动快但产物大、编译久；`speed-profile` 平衡；`verify` 最省空间但启动慢。
- 按设备档位/存储/温度策略选择；后台/OTA 做重编译。
- **加分项**：低存储设备应避免 `speed` 全量，优先 `speed-profile`。

---

## 5. 新手阅读指引

#### 第 1 步：先看编排入口
- **读什么**：`DexOptHelper.java:405-455`。
- **为什么读**：所有 dexopt 触发最终都到这里。
- **答案要点**：查包、清 Binder 身份、处理依赖。
- **自测问题**：为什么 system_server 走特殊路径？

#### 第 2 步：读包/分割选择
- **读什么**：`PackageDexOptimizer.java:216-260`。
- **为什么读**：理解哪些包会被跳过、为什么加锁/wake lock。
- **答案要点**：canOptimize、mInstallLock、wake lock、base/split。
- **自测问题**：dexopt 为什么要持有安装锁？

#### 第 3 步：读过滤器与原因
- **读什么**：`DexoptOptions.java:24-105`、`PackageManagerServiceCompilerMapping.java:30/121`。
- **为什么读**：决定「编译多少」的核心策略。
- **答案要点**：reason → `pm.dexopt.<reason>` → 过滤器；显式过滤器可覆盖。
- **自测问题**：`speed` 与 `speed-profile` 的产物差异？

#### 第 4 步：读 installd 边界与后台
- **读什么**：`Installer.java:611-628`、`BackgroundDexOptService.java:330-355`、`PackageManagerShellCommand.java:1771`。
- **为什么读**：理解 PKMS 与 native 的分工、后台/手动触发。
- **答案要点**：Binder 下发；JobScheduler 约束；`cmd package compile` 手动。
- **自测问题**：dexopt 失败先看哪层日志？

#### 动手验证
```bash
adb shell cmd package compile -m speed -f <包名>
adb shell cmd package compile -m speed-profile -f <包名>
adb shell dumpsys package dexopt | grep -A10 <包名>
adb logcat -s PackageManager installd dex2oat
```

---

## 6. 边界说明

**深入分析**：
- PKMS 侧编排（`DexOptHelper`/`PackageDexOptimizer`/`Installer`）、过滤器与 reason 映射、后台/手动触发。

**简要说明**：
- `dex2oat` 的编译算法/优化 pass 属于 ART，本文只讲调用与参数。
- profile 的采集/云下发属于 ART/Play 体系，本文只讲 `speed-profile` 的输入。
- 存储配额/文件系统细节属于 installd/vold。

**明确不做**：
- 不把「dexopt 完成」等同于「启动一定快」；还要看 JIT、profile、I/O。
- 不猜测厂商 `pm.dexopt.*` 的具体值，只讲映射机制。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["PKMS dexopt"]
    SELF --> DH["DexOptHelper 编排"]
    SELF --> PDO["PackageDexOptimizer 选包"]
    SELF --> INS["Installer 与 installd"]
    SELF --> ART["ART dex2oat"]
    SELF --> BG["BackgroundDexOptService 后台"]
    SELF --> SET["Settings 与 compiler stats"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| DexOptHelper | 编排入口 | `DexOptHelper.java:409` | 查包/依赖/身份 |
| PackageDexOptimizer | 包与分割选择 | `PackageDexOptimizer.java:216` | 过滤器/锁/wake lock |
| Installer/installd | Binder 下发 | `Installer.java:611` | fork dex2oat |
| ART dex2oat | 实际编译 | `dex2oat` | 产出 oat/vdex |
| BackgroundDexOptService | 后台任务 | `BackgroundDexOptService.java:330` | 空闲编译 |
| Settings/compiler stats | 状态与统计 | `Settings.java`、`CompilerStats` | 记录编译结果 |

**逐模块业务说明**：
- **DexOptHelper**：PKMS 侧总编排，负责查包、清 Binder 身份、处理共享库/split 依赖。
- **PackageDexOptimizer**：决定哪些包/分割可优化，持安装锁与 wake lock，逐个调 `Installer`。
- **Installer/installd**：权限与文件边界；`installd` 负责 SELinux/配额/属主，再 fork `dex2oat`。
- **ART dex2oat**：真正编译；过滤器、profile、ISA 决定产物。
- **BackgroundDexOptService**：JobScheduler 驱动的后台编译，受存储/空闲/充电约束。
- **Settings/compiler stats**：记录编译状态、耗时、失败原因，供 `dumpsys` 查询。

---

## 8. 教学专家补充

### 8.1 易错点

1. **以为安装一定全量 dexopt**：通常只 verify/quicken，重编译在后台/OTA。
2. **混淆 reason 与 filter**：reason 是场景，filter 是编译强度，二者通过属性映射。
3. **忽略 installd 边界**：PKMS 不直接跑 dex2oat，失败要看 installd/dex2oat 日志。
4. **把 speed 当永远最优**：产物大、编译久，低存储设备可能适得其反。
5. **忽略 profile**：`speed-profile` 的效果取决于 profile 质量，profile 缺失会退化为轻量编译。

### 8.2 调试入口

```bash
# 手动编译
adb shell cmd package compile -m speed -f <包名>
# 查看 dexopt 状态
adb shell dumpsys package dexopt | grep -A10 <包名>
# 日志
adb logcat -s PackageManager installd dex2oat
# 产物
adb shell ls -l /data/dalvik-cache/
```

### 8.3 版本差异

- Android 13 的 dexopt 编排在 `DexOptHelper`/`PackageDexOptimizer`，`DexoptOptions` 在 `pm/dex/`。
- `speed-profile` 与云 profile 在 Android 9+ 完善；更早版本以 `speed` 为主。
- A/B/Virtual A/B 的 OTA 后编译策略不同。

### 8.4 面试陷阱

- **陷阱**：「dexopt 就是编译成机器码」——产物是 oat/vdex，仍可能有 JIT。
- **陷阱**：「speed 一定比 speed-profile 快」——启动可能快，但编译/存储成本高。
- **高分思路**：先讲 reason→filter 映射，再讲编排与 installd 边界，最后讲后台/OTA 策略与权衡。

### 8.5 与其他专题的衔接

- 安装流程见 `02_install`。
- 开机扫描/OTA 见 `03_scan`。
- 包状态/统计见 `05_settings`。
- 卸载清理见 `09_update_multiuser`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | APK 里是 DEX 字节码；ART 可以解释执行也可以 JIT；「编译」是把字节码提前变成更高效的执行格式 | 不看本文能说出「为什么安装完还可能要再编译一次」 | 答不出先补 1.1 的编译过滤器表与 `/data/dalvik-cache` 说明 |
| 最近发展区（借力可学会） | 过滤器光谱 `verify`→`quicken`→`speed-profile`→`speed`→`everything`；reason 与 `pm.dexopt.<reason>` 属性映射；`DexOptHelper`→`PackageDexOptimizer`→`Installer.dexopt`→`installd`→`dex2oat` 主链；后台与手动触发 | 借助 2.1-2.6 的代码锚点与 3 节的时序图，能口述一次 dexopt 的完整下发链并区分 reason/filter | 先看 2.1/2.2/2.3 → 合上文档复述链路 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | `dex2oat` 的编译算法与优化 pass、profile 的采集/云下发体系、存储配额与 vold 细节 | 知道它们属于 ART/Play 体系与 installd/vold 边界即可，不要求能改 | 读第 6 章边界说明；后续看 `17_version_diff` 与 `18_debugging` |

**先行组织者（读前 30 秒）**：把 dexopt 想成「饭店后厨提前备菜」——触发方点菜（reason），总管 `DexOptHelper` 接单，配菜员 `PackageDexOptimizer` 选菜、占灶台（`mInstallLock`）并留灯（wake lock），传菜窗口 `Installer.dexopt` 把单子递进后厨 `installd`，厨师 `dex2oat` 按火候（compiler filter）出菜到 `/data/dalvik-cache`。PKMS 只点单和定火候，不下厨。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `DexOptHelper.performDexOptInternal` 行 422 与 `performDexOptInternalWithDependenciesLI` 行 437：查包、清 Binder 身份、处理依赖。
2. `PackageDexOptimizer.performDexOpt` 行 216 与 `acquireWakeLockLI` 行 231：`mInstallLock` 内选包并持锁编译。
3. `Installer.dexopt` 行 611 与 `mInstalld.dexopt` 行 623：PKMS 与 installd 的权限边界。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 vdex、oat、JIT 这些词，把「为什么手机要提前加工 App 代码」讲明白。

**我的 30 秒人话版**：
> 手机里的 App 代码先是一份「通用讲义」（DEX），系统有两种用法：要么逐行照着念（解释执行，慢），要么提前把讲义改写成机器更顺手的格式（dexopt，快）。系统不会在装 App 那一秒就把整本都改写完，而是分场合：刚装完只做「检查一遍写得对不对」（`verify`），夜里充电空闲时再按平时最常用的部分做「重点精讲」（`speed-profile`），系统大升级之后可能整本重印（`boot-after-ota` 配 `speed`）。点单的场合叫 reason，要加工多少叫 compiler filter，中间靠 `pm.dexopt.<reason>` 这组属性翻译。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「通用讲义」加工完变成什么、放哪 | 产物是 oat/vdex，在 `/data/dalvik-cache`（或 `/data/app/.../oat`）；1.1、8.4 | dexopt 是提前 AOT 加速，不是取消 JIT，冷门方法仍可走 JIT |
| 「点单」和「火候」为什么分开 | `DexoptOptions` 行 24、96-101；`getCompilerFilterForReason` 行 121 | reason 是场景、filter 是强度，靠属性映射，显式 filter 可以覆盖 |
| 为什么 PKMS 不自己编译 | `Installer.dexopt` 行 611 → `mInstalld.dexopt` 行 623 → fork dex2oat（2.3） | system_server 不能直接执行 native 编译，权限与属主由 installd 一侧管 |

**本轮过关标准**：合上文档，能用「通用讲义提前加工」讲清 reason 与 filter 是两套概念，并说出 install 为什么轻、bg-dexopt 为什么重。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么安装时不干脆 `speed` 全量编译？
   - **答**：安装要在用户等待时间内完成，`install`/`install-fast` 默认偏轻，重编译交给后台或首次启动 JIT；`performDexOpt` 还要持 `mInstallLock` 并拿 wake lock，全量编译会拉长持锁并耗电。
   - **源码证据**：2.2 行 216-233、2.5 的 reason 表、2.6 `onStartJob` 行 330。
2. **追问**：reason 和 filter 哪个优先？
   - **答**：调用方显式传了 compilerFilter 就覆盖；否则按 compilationReason 走 `getCompilerFilterForReason` 行 121 读属性映射并校验，非法值回退默认（`getDefaultCompilerFilter` 行 131）。
   - **源码证据**：2.4 行 92-101、2.5 行 199-211。
3. **追问**：后台 dexopt 凭什么挑时候跑？存储不足怎么办？
   - **答**：由 JobScheduler 触发 `BackgroundDexOptService.onStartJob` 行 330，先判断 `pm.isStorageLow()`，低存储直接 `markPostBootUpdateCompleted` 返回（行 348）；否则 `getOptimizablePackages` 行 354 取可优化包。
   - **源码证据**：2.6 行 229-242。
4. **追问**：system_server 为什么不能走同一个 `performDexOpt`？
   - **答**：`PackageDexOptimizer.performDexOpt` 对 `PLATFORM_PACKAGE_NAME` 直接抛 `IllegalArgumentException`（2.2 行 115-117），system_server 走 `DexManager` 特殊路径，因为它是 boot classpath 加载的，不属普通安装包流程。
   - **源码证据**：2.2 行 115-117、2.1 描述。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「dexopt 就是编译成机器码，做完就不会慢」→ 错。产物是 oat/vdex，热点由 `speed-profile` 覆盖、冷门方法仍走 JIT（8.4、Q5）。
- **反例 2**：「`speed` 永远最优」→ 错。全量产物大、编译久，低存储设备优先 `speed-profile`（Q10、8.1）。
- **反例 3**：「dexopt 失败只查 PKMS 日志」→ 错。`Installer.dexopt` 只是 Binder 下发，真正的失败要看 `installd`/`dex2oat` 日志与 `/data/dalvik-cache` 产物（3 节评述、Q9）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 reason 与 filter 是两回事，也讲不出 `pm.dexopt.<reason>` → 回看 1.4、2.4、2.5。
2. 把 `DexOptHelper` 与 `PackageDexOptimizer` 的职责说混 → 回看 2.1、2.2。
3. 不知道 `cmd package compile` 最终进哪条链、`-m`/`-f` 什么含义 → 回看 2.6、Q8。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一框架迁移到手动编译、OTA 后编译等场景。

**三句话压缩版**：
1. **是什么**：dexopt 是 PKMS 编排、installd/dex2oat 执行的 AOT 预编译，产物为 oat/vdex。
2. **怎么走**：触发方构造 `DexoptOptions` → `DexOptHelper.performDexOptWithStatus` 行 405 → `PackageDexOptimizer.performDexOpt` 行 216（持 `mInstallLock`、wake lock）→ `Installer.dexopt` 行 611 → `mInstalld.dexopt` 行 623 → installd fork dex2oat。
3. **为什么/边界**：reason 经属性映射到 filter，在启动性能、存储与耗时之间折中；后台靠 `BackgroundDexOptService.onStartJob` 行 330 受空闲/充电/存储约束；dex2oat 算法与 profile 采集属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左侧写触发方（安装/开机/OTA/后台/`cmd package compile`）→ 中间竖排三框 `DexOptHelper`（查包/清身份/依赖）→ `PackageDexOptimizer`（canOptimize/`mInstallLock`/wake lock）→ `Installer.dexopt 611` → 右侧 `installd`→`dex2oat`→oat/vdex；三框上方画一条 reason→`pm.dexopt.<reason>`→filter 的属性箭头；在 `Installer` 与 installd 之间画双竖线，标注「权限边界，失败先看右侧日志」。

**迁移题（换场景仍用同一框架）**：
- 问题：`cmd package compile -m speed-profile -f <包名>` 与 OTA 后 `boot-after-ota` 触发的 dexopt，在链路上哪里汇合、策略上哪里不同？
- 参考思路：同——都构造 `DexoptOptions` 进 `DexOptHelper`→`PackageDexOptimizer`→`Installer.dexopt`；不同——手动命令的 filter 由 `-m` 显式指定（2.6、Q8），OTA 走 `boot-after-ota` reason 由 `getCompilerFilterForReason` 行 121 读属性映射，触发时机是开机/重启后。
- **参考思路的正确性提示**：`PackageManagerShellCommand.runCompile` 行 1771 与 `-f` 强制语义来自本文 2.6/Q8 的引用，答题时只给机制描述，不展开命令行选项实现。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档画出「触发方→DexOptHelper→PackageDexOptimizer→Installer→installd→dex2oat」并标出行 405 / 216 / 611 / 623。
2. 解释 reason 与 filter 的区别，并说出映射属性在哪一行被读取（`getCompilerFilterForReason` 行 121）。
3. 给定「某 App 安装后冷启动慢且存储吃紧」，用 reason/filter 与后台策略给出排查与调参顺序（对照 Q10、2.6）。

**回到原文补课路径**：
- 编排与边界：回看第 2 章 2.1-2.3。
- filter/reason 映射：回看 1.4、2.4、2.5。
- 后台与手动触发：回看 2.6 与 Q8。
- 调试验证：回看 8.2 的 4 条 adb 命令；版本差异见 8.3 与 `17_version_diff`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
