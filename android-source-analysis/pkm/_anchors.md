# PKMS 专栏源码锚点清单（内部使用，不生成 HTML）

> 本文件是写作底稿，文件名以下划线开头，`build_html.py` 会跳过。
> 所有行号均在基线源码树实测取得；写作时引用新锚点必须自己再 `grep -n` / 带行号 `sed` 核实，不得凭记忆。

## 0. 基线口径

- 源码基线：Android 13（TP1A），MTK 定制分支；路径相对 AOSP 根目录。
- 文档中禁止出现内网服务器名、内网目录名；平台定制统一写「C 平台定制」；邮箱统一 `lzxDchaser@126.com`。
- 专题固定 8 章（功能说明与设计理念 / 核心代码剖析 / 执行流程 / 面试题 Top10 / 新手阅读指引 / 边界说明 / 模块关系图与关联模块业务 / 教学专家补充）。
- Demo 固定 10 章（场景与需求 / AOSP 原生实现全景 / 原生能力边界 / 方案选型 / 完整实现 / 集成编译 / 验证方法 / 排错表 / 风险回退 / 延伸问答）。
- Mermaid 节点标签禁止 `()[]{}<>;#` 与引号、反引号；换行 LF；UTF-8。

## 1. PKMS 主类与启动

| 锚点 | 文件 | 行号 |
|---|---|---|
| `PackageManagerService` 类声明 | `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java` | 327 |
| PKMS 构造调用 | 同上 | 1529 |
| PKMS 生产构造实现（`main` 1529 调用） | 同上 | 1740 |
| PKMS 测试构造 | 同上 | 1637（仅 `PackageManagerServiceTestParams` 用，勿当生产路径） |
| `systemReady` | 同上 | 4075 |
| `PackageManagerInternalImpl` | 同上 | 6135 |
| 开机系统 App 扫描入口 | `.../pm/InitAppsHelper.java` | `initSystemApps` 189 |
| 非系统 App 扫描 | 同上 | `initNonSystemApps` 250 |
| 目录扫描 | 同上 | `scanDirTracedLI` 396 |
| 单包扫描 | `.../pm/ScanPackageUtils.java` | 104 类；`scanPackageOnlyLI` 117 |

## 2. APK 安装链路

| 锚点 | 文件 | 行号 |
|---|---|---|
| `PackageInstallerService` | `.../pm/PackageInstallerService.java` | 130 |
| `createSession` | 同上 | 598 |
| `openSession` | 同上 | 948 |
| `abandonSession` | 同上 | 937 |
| `PackageInstallerSession` | `.../pm/PackageInstallerSession.java` | 187 |
| `commit` | 同上 | 1639 |
| `streamValidateAndCommit` | 同上 | 1829 |
| `InstallPackageHelper` | `.../pm/InstallPackageHelper.java` | 202 |
| `installPackagesLI` | 同上 | 935 |
| `preparePackageLI` | 同上 | 1094 |
| `commitPackagesLocked` | 同上 | 1925 |
| `ScanPackageUtils.scanPackageOnlyLI` 调用 | 同上 | 3896 |

## 3. 解析与清单

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ParsingPackageUtils` | `.../pm/pkg/parsing/ParsingPackageUtils.java` | 159 |
| `parsePackage` | 同上 | 371 |
| `parseMonolithicPackage` | 同上 | 480 |
| `parseBaseApk` | 同上 | 514 / 646 |
| `parseBaseApkTags` | 同上 | 913 |
| `parseBaseApkTag` | 同上 | 1009 |

## 4. Settings 持久化

| 锚点 | 文件 | 行号 |
|---|---|---|
| `Settings` | `.../pm/Settings.java` | 175 |
| `mSettingsFilename` | 同上 | 371 |
| `packages.xml` | 同上 | 696 |
| `packages-backup.xml` | 同上 | 697 |
| `packages.list` | 同上 | 698 |
| `getPackageLPr` | 同上 | 793 |
| `writeLPr` | 同上 | 2450 |
| `readLPw` | 同上 | 2985 |

## 5. 权限

| 锚点 | 文件 | 行号 |
|---|---|---|
| `PermissionManagerService` | `.../pm/permission/PermissionManagerService.java` | 99 |
| `checkPermission` | 同上 | 229 |
| `PermissionManagerServiceImpl` | `.../pm/permission/PermissionManagerServiceImpl.java` | 179 |
| `grantRuntimePermission` | 同上 | 1351 |
| `revokeRuntimePermission` | 同上 | 1551 |

## 6. 组件查询与 Intent 解析

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ComputerEngine` | `.../pm/ComputerEngine.java` | 182 |
| `queryIntentActivitiesInternal` | 同上 | 513 |
| `queryIntentServicesInternal` | 同上 | 641 |
| `queryIntentActivitiesInternalBody` | 同上 | 746 |
| `IntentResolver` | `.../server/IntentResolver.java` | 53 |
| `queryIntent` | 同上 | 453 |
| `buildResolveList` | 同上 | 440 |
| `AppsFilterBase.shouldFilterApplication` | `.../pm/AppsFilterBase.java` | 313 |
| `AppsFilterImpl` | `.../pm/AppsFilterImpl.java` | 81 |

## 7. 签名与校验

| 锚点 | 文件 | 行号 |
|---|---|---|
| `SigningDetails` | `frameworks/base/core/java/android/content/pm/SigningDetails.java` | 48 |
| `hasPastSigningCertificates` | 同上 | 518 |
| `signaturesMatchExactly` | 同上 | 536 |
| `PackageManagerServiceUtils` | `.../pm/PackageManagerServiceUtils.java` | 133 |
| `verifySignatures` | 同上 | 510 |

## 8. 更新 / 卸载 / 多用户

| 锚点 | 文件 | 行号 |
|---|---|---|
| `RemovePackageHelper` | `.../pm/RemovePackageHelper.java` | 57 |
| `removePackageLI` | 同上 | 121 / 132 |
| `removePackageDataLIF` | 同上 | 232 |
| `PackageUserStateImpl` | `.../pm/pkg/PackageUserStateImpl.java` | 47 |

## 9. dexopt

| 锚点 | 文件 | 行号 |
|---|---|---|
| `DexOptHelper` | `.../pm/DexOptHelper.java` | 80 |
| `performDexOptUpgrade` | 同上 | 114 |
| `performDexOptWithStatus` | 同上 | 405 |
| `performDexOptTraced` | 同上 | 409 |
| `Installer` | `.../pm/Installer.java` | 50 |
| `Installer.dexopt` | 同上 | 611 |
| `BackgroundDexOptService` | `.../pm/BackgroundDexOptService.java` | 类存在，写作时补行号 |

## 10. 调试命令

| 命令 | 说明 |
|---|---|
| `adb shell dumpsys package <包名>` | 包状态、权限、组件、版本 |
| `adb shell dumpsys package packages` | 全量包摘要 |
| `adb shell pm list packages -f` | 包名与 APK 路径 |
| `adb shell pm path <包名>` | APK 路径 |
| `adb shell pm install -r <apk>` | 安装/覆盖 |
| `adb shell pm uninstall <包名>` | 卸载 |
| `adb shell cmd package compile -m speed -f <包名>` | dexopt |
| `adb shell cmd package resolve-activity --brief <intent>` | 解析 Activity |
| `adb shell cmd package query-services <intent>` | 解析 Service |

## 11. 写作纪律

1. 行号必须实测；本文件未列的锚点，不确定就写方法级描述并标注「行号未核实」。
2. `PackageManagerService.java` 很大，引用前先 `grep -n` 确认方法在当前基线的真实位置；Android 13 已把大量逻辑拆到 `InstallPackageHelper`、`InitAppsHelper`、`ComputerEngine`、`Settings`、`pkg/parsing/ParsingPackageUtils`。
3. 不要把 `PackageManager`（App 侧 API）与 `PackageManagerService`（系统服务）混为一谈。
4. 不要把 `packages.xml` 写成「数据库」——它是 XML 持久化文件；`packages.list` 是给 `installd`/`am` 用的摘要文件。
5. 平台名统一「C 平台定制」；禁止内网服务器名/目录名；邮箱 `lzxDchaser@126.com`。

## 12. APEX / Split / Overlay / UID / 增量（本轮新增实测）

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ApexManager` | `frameworks/base/services/core/java/com/android/server/pm/ApexManager.java` | 84 |
| `scanApexPackagesTraced` | 同上 | 164 |
| `getActivePackages` | 同上 | 188 |
| `isApexPackage` | 同上 | 212 |
| `getApexModuleNameForPackageName` | 同上 | 354 |
| `ApexManagerImpl` | 同上 | 467 |
| `apexd main` | `system/apex/apexd/apexd_main.cpp` | 99 |
| `SplitDependencyLoader` | `frameworks/base/core/java/android/content/pm/split/SplitDependencyLoader.java` | 类存在，写作时补行号 |
| `OverlayManagerService` | `frameworks/base/services/core/java/com/android/server/om/OverlayManagerService.java` | 229 |
| `OverlayManagerServiceImpl` | `.../om/OverlayManagerServiceImpl.java` | 68 |
| `IdmapManager` | `.../om/IdmapManager.java` | 44 |
| `createIdmap` | 同上 | 80 |
| `UID` 分配/校验 | `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java` | 7003 附近 |
| `seapp_contexts` | `system/sepolicy/` | 构建产物；具体规则写作时按基线核实 |
| `IncrementalManager` | `frameworks/base/core/java/android/os/incremental/IncrementalManager.java` | 58 |
| `createStorage` | 同上 | 104 |
| `SessionParams.setStaged` | `frameworks/base/core/java/android/content/pm/PackageInstaller.java` | 2246 |
