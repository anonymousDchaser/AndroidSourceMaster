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

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
