# PKMS 版本演进与 Android 14/15/16 差异（功能 17）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A（MTK 定制分支）。本文的 Android 13 结论来自本基线源码实测；**Android 14/15/16 部分基于公开 AOSP 源码、官方 Behavior Changes 与 AOSP 文档整理，不是本基线实测，不保证行号**。新版源码位置以文中给出的路径与 tag 为准，落地前请在对应版本源码树复核。
> 核心文件（Android 13 基线）：`PackageManagerService.java`、`InstallPackageHelper.java`、`PackageInstallerService.java`、`PackageInstallerSession.java`、`Settings.java`、`ComputerEngine.java`、`AppsFilterBase.java`、`PackageManagerServiceUtils.java`。
> 一句话摘要：PKMS 的版本演进不是「多几个 API」，而是**安装所有权、归档、增量/暂存、APEX/Mainline、包可见性、SDK 沙箱、16 KB 页**几条线同时推进；定制与排障必须先确认目标版本落在哪条线上，否则会拿 Android 13 的结论去解释 Android 15 的行为。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本文不是重复 Android 13 的安装/扫描/权限主链，而是回答三个问题：

1. **Android 14/15/16 在 PKMS 上到底改了什么**：接口、行为、默认值、SELinux/权限、构建配置。
2. **为什么改**：安全边界（安装所有权、包可见性）、存储与升级（归档、增量、APEX）、生态治理（SDK 沙箱、targetSdk）。
3. **对定制与排障的影响**：旧补丁是否还能用、旧错误码是否还成立、旧 `dumpsys` 字段是否还在。

版本维度先对齐：

| 版本 | API | 本文关注点 |
|---|---|---|
| Android 13 | 33 | 本库基线；安装/扫描/Settings/权限/Intent/签名/多用户/dexopt |
| Android 14 | 34 | 更新所有权、32 位应用安装提示、安装约束 API、SDK Runtime |
| Android 15 | 35 | 应用归档（app archiving）、16 KB 页、APEX/Mainline 继续演进 |
| Android 16 | 36 | 更新所有权强制、受限备份模式、16 KB 页普及、安装/可见性继续收紧 |

### 1.2 为什么（Why）——6 个设计要点

1. **安装所有权从「谁装谁更新」变成「首发安装者可声明 update owner」**：Android 14 引入 update ownership，解决应用商店互相覆盖安装的问题；Android 16 进一步把 `setRequireUserAction` 的 targetSdk 门槛推进到 34+。
2. **卸载从「删 APK + 删数据」多出「归档」状态**：Android 15 的 app archiving 保留用户数据、删除 APK/缓存，Launcher 仍显示入口；它既不是压缩，也不是普通卸载。
3. **安装粒度从「整包」走向「增量/流式/暂存」**：v4 签名、incremental fs、staged session 让大包安装和 A/B 回滚成为系统能力，PKMS 要与 `installd`、`apexd`、`IncrementalManager` 协同。
4. **系统组件从 APK 迁到 APEX**：Mainline 模块（ART、PermissionController、Media、SDK Extensions 等）以 APEX 形式在开机早期由 `apexd` 激活，PKMS 扫描的是 APEX 内的 APK。
5. **包可见性从「能查就能看」变成「按 targetSdk 过滤」**：`AppsFilter` 在查询返回路径上过滤，`<queries>`/`QUERY_ALL_PACKAGES` 才放行；排障要看 `pm log-visibility` 与 `dumpsys package queries`。
6. **SDK 沙箱把第三方 SDK 移出 App 进程**：Android 14 起 SDK Runtime 在 `com.android.sdksandbox` 进程运行，PKMS 仍负责包与权限，但 SDK 的加载/权限边界变了。

### 1.3 怎么做（How）

一句话：**先确定目标 API 与版本 tag，再按「安装所有权 → 归档/增量 → APEX/Mainline → 可见性/沙箱 → 16 KB」逐条核对行为差异；每条差异都落到「接口、默认值、源码路径、排障命令、回退」四件事。**

```mermaid
graph TD
    V["目标 Android 版本"] --> API["确认 API level 与 targetSdk"]
    API --> OWN["安装所有权 update ownership"]
    API --> ARCH["归档 app archiving"]
    API --> INC["增量/暂存 incremental staged"]
    API --> APEX["APEX/Mainline"]
    API --> VIS["包可见性 AppsFilter"]
    API --> SBX["SDK 沙箱"]
    API --> PAGE["16 KB 页"]
    OWN --> CHECK["源码路径与行为核对"]
    ARCH --> CHECK
    INC --> CHECK
    APEX --> CHECK
    VIS --> CHECK
    SBX --> CHECK
    PAGE --> CHECK
    CHECK --> TEST["台架验证 + dumpsys/pm 命令"]
```

### 1.4 版本演进时间线

```mermaid
timeline
    title PKMS 关键版本演进
    2022 : Android 13 : 本库基线
    2023 : Android 14 : update ownership / 32-bit 安装提示 / SDK Runtime
    2024 : Android 15 : app archiving / 16 KB 页 / APEX 继续
    2025 : Android 16 : update ownership 强制 / 16 KB 普及 / 安装收紧
```

### 1.5 阅读新版源码的方法

1. **先看 tag**：`android-14.0.0_r*`、`android-15.0.0_r*`、`android-16.0.0_r*`；不要拿 `main` 解释某个稳定版。
2. **先看接口再看实现**：`frameworks/base/core/java/android/content/pm/` 是 App API；`frameworks/base/services/core/java/com/android/server/pm/` 是系统实现。
3. **先看 Behavior Changes**：`developer.android.com/about/versions/<N>/behavior-changes-<N>`；再看 AOSP 源码确认默认值与 targetSdk 分支。
4. **先看 `PackageManagerShellCommand`**：`pm` 子命令往往比文档更早暴露新能力（如 `pm archive`、`pm request-unarchive`）。

---

## 2. 核心变化剖析

### 2.1 知识点一：Android 14 更新所有权（update ownership）

**变化是什么**：Android 14 之前，任何持有 `INSTALL_PACKAGES` 的安装器都可能静默更新别人的应用。Android 14 引入「update owner」：首次安装者可声明自己为该应用的更新所有者；其他安装器尝试更新时，系统向用户弹出确认。相关 API 包括 `InstallSourceInfo.getUpdateOwnerPackageName()`、`PackageInstaller.SessionParams.setRequestUpdateOwnership()` 与 `INSTALL_REQUEST_UPDATE_OWNERSHIP` 标志。

**为什么**：应用商店/预装渠道互相覆盖安装会导致版本回退、签名替换、数据被接管；update ownership 把「谁有权更新」变成显式契约。

**对定制的影响**：

- 预装应用如果要由自己的商店更新，需要在 sysconfig 中配置 `<update-ownership package="..." installer="...">`，或让首发安装器声明 update owner。
- 旧补丁如果假设「有 INSTALL_PACKAGES 就能静默覆盖」，在 Android 14 上可能收到 `STATUS_PENDING_USER_ACTION`，必须处理用户确认。
- 系统签名/`INSTALL_PACKAGES` 不再是万能钥匙；`PROPERTY_LEGACY_UPDATE_OWNERSHIP_DENYLIST` 可用于兼容旧安装器，但属于过渡手段。

**排障入口**：

```bash
adb shell dumpsys package <包名> | grep -i -A3 "installer\|updateOwner"
adb shell pm install -r <apk>          # 观察是否出现 PENDING_USER_ACTION
adb logcat -s PackageInstaller PackageManager
```

**新版源码位置**：

| 内容 | 路径 |
|---|---|
| `InstallSourceInfo` | `frameworks/base/core/java/android/content/pm/InstallSourceInfo.java` |
| `PackageInstaller.SessionParams` | `frameworks/base/core/java/android/content/pm/PackageInstaller.java` |
| 安装所有权实现 | `frameworks/base/services/core/java/com/android/server/pm/InstallPackageHelper.java`、`PackageManagerService.java` |
| sysconfig 配置 | `frameworks/base/core/res/res/values/config.xml` 及产品 sysconfig |

### 2.2 知识点二：Android 14 的安装约束与 32 位应用安装提示

**变化是什么**：

- `PackageInstaller` 增加安装约束相关 API：`commitSessionAfterInstallConstraintsAreMet()`、`checkInstallConstraints()`、`waitForInstallConstraints()`；安装器可以要求「满足约束后再提交」。
- Android 14 起，只有 32 位 native 代码的应用可以在 64+32 位设备上安装，但启动时会提示兼容性警告，而不是直接拒绝安装（`STATUS_FAILURE_INCOMPATIBLE` 的语义随之变化）。

**为什么**：安装器需要更细的时机控制（例如等用户解锁、等空间、等电量）；32 位应用不能一刀切禁止，否则会破坏存量生态。

**对定制/排障的影响**：

- 系统安装器/应用商店升级时要处理 `STATUS_PENDING_USER_ACTION` 与约束回调，不能假设 `commit()` 立即完成。
- 定制 ROM 如果强制只允许 64 位，要在安装策略层做，而不是依赖 Android 13 的 ABI 拒绝逻辑。
- 排障看 `PackageInstallerSession` 状态机与 `pm install` 返回码；`INSTALL_FAILED_INCOMPATIBLE` 与「仅 32 位警告」不是一回事。

### 2.3 知识点三：Android 15 应用归档（app archiving）

**变化是什么**：Android 15 把「归档」做成平台能力：

- `PackageInstaller.requestArchive(packageName, statusReceiver)`：请求归档；删除 APK 与缓存，保留用户数据。
- `PackageInstaller.requestUnarchive(packageName, statusReceiver)`：请求恢复，交给「负责的安装器」（update owner）。
- `PackageInstaller.installPackageArchived(ArchivedPackageInfo, SessionParams, IntentSender)`：特权 API，用元数据注册归档条目，不需要 APK。
- `PackageManager.isAppArchivable()` / `getArchivedPackage()`：能力查询。
- 系统侧新增 `PackageArchiver.java`，负责资格检查、生成/持久化 `ArchiveState`、把归档请求转成带 `DELETE_ARCHIVE | DELETE_KEEP_DATA` 标志的卸载、处理 Launcher 点击恢复。

**为什么**：用户不常用但又不想丢数据的应用，可以「删 APK 留数据」，既省空间又保留恢复入口；对低存储设备尤其有价值。

**归档 vs 普通卸载（keep data）**：

| 维度 | 归档 | 卸载但保留数据 |
|---|---|---|
| APK/代码 | 删除 | 删除 |
| 用户数据 | 保留 | 保留 |
| Launcher 入口 | 保留（合成 ActivityInfo） | 不保留 |
| 恢复方式 | `requestUnarchive()` / 点击图标 | 重新安装 |
| 系统状态 | `installed=false` + `ArchiveState` | 无归档状态 |

**对定制/排障的影响**：

- 定制 Launcher 要处理归档应用的合成入口；点击后要触发 unarchive，而不是直接报「应用未安装」。
- 多用户下，如果另一个用户仍安装该包，共享代码目录可能无法删除，归档释放的空间小于预期。
- `pm archive` / `pm request-unarchive` 是排障入口；`dumpsys package <包名>` 看 `archived` 状态。
- 不要把归档当成压缩；它是「可恢复的卸载」。

### 2.4 知识点四：Android 15/16 的 16 KB 页与安装/校验

**变化是什么**：Android 15 开始支持 16 KB 页大小的设备；Android 16 进一步普及。对 PKMS 的直接影响的不是「安装接口」，而是**安装包的 ELF 对齐、native 库加载、APK verity/签名校验与兼容模式**：

- 构建侧：`PRODUCT_MAX_PAGE_SIZE_SUPPORTED := 16384`、`PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO := true`；Kleaf `--page_size=16k`。
- 应用侧：native `.so` 的 `PT_LOAD` 对齐需要满足 16 KB；不满足时可能加载失败或进入兼容模式。
- 兼容开关：`android:pageSizeCompat`、`bionic.linker.16kb.app_compat.enabled`、`pm.16kb.app_compat.disabled`。

**为什么**：更大页减少 TLB miss、提升内存性能；但会打破按 4 KB 对齐的旧 native 库。

**对定制/排障的影响**：

- 预装应用/第三方 SDK 的 `.so` 必须检查 16 KB 对齐；安装成功不代表运行期能加载。
- 排障不要只看 `pm install` 成功；要看 `logcat` 的 linker/`dlopen` 错误、`/proc/maps` 对齐、`showmap`。
- 定制系统如果开启 16 KB，OTA 预置包要做全量 ELF 检查；必要时用兼容开关过渡，但不能长期依赖。

**新版源码/文档位置**：

| 内容 | 路径/文档 |
|---|---|
| 16 KB 页总览 | `source.android.com/docs/core/architecture/16kb-page-size/16kb` |
| 优化与检查 | `source.android.com/docs/core/architecture/16kb-page-size/optimize` |
| 兼容开关 | `source.android.com/docs/core/architecture/16kb-page-size/16kb-backcompat-option` |
| bionic/linker | `bionic/linker/`、`bionic/libc/` |

### 2.5 知识点五：Android 16 更新所有权强制与受限备份

**变化是什么**：Android 16 继续收紧 update ownership：

- `setRequireUserAction()` 的 targetSdk 门槛推进到 API 34+；启用 update ownership enforcement 时，安装器身份按 `getUpdateOwnerPackageName()` 判定，而不是 installer of record。
- 新增/强化 `setRequestUpdateOwnership()` 与 `INSTALL_REQUEST_UPDATE_OWNERSHIP`，受 `ENFORCE_UPDATE_OWNERSHIP` 标志控制。
- 受限备份模式：`PROPERTY_USE_RESTRICTED_BACKUP_MODE` 不再作为应用是否以 restricted mode 启动的唯一依据；targetSdk 36+ 由系统动态决定。

**为什么**：防止安装器通过「换 installer of record」绕过 update owner；备份/恢复与安装状态的一致性需要系统统一决策。

**对定制/排障的影响**：

- 定制应用商店必须按 update owner 设计更新路径；不能依赖「我是 installer of record」。
- 备份恢复后如果 update owner 丢失，可能导致后续更新被要求用户确认；需要在恢复流程中保留/重建所有权。
- 排障看 `dumpsys package` 的 installer/updateOwner 字段与 `PackageInstaller` 回调状态。

### 2.6 知识点六：APEX / Mainline 与 PKMS 的边界

**变化是什么**：Android 14/15/16 继续把系统组件 APEX 化：

- `apexd` 在开机早期扫描、激活 `/apex` 下的 APEX；APEX 内可以包含 APK。
- PKMS 通过 `ApexManager` 获取 active APEX 信息，用 `SCAN_AS_APK_IN_APEX` 等标志扫描 APEX 内 APK。
- Mainline 模块（ART、PermissionController、Media、SDK Extensions、HealthFitness 等）以 APEX/APK 形式更新，部分需要重启激活。

**为什么**：系统组件可以独立更新、原子回滚，不必整包 OTA；但 PKMS 的扫描顺序、包来源、权限授予都要感知 APEX。

**对定制/排障的影响**：

- 预置应用如果被放进 APEX，`pm path` 看到的是 `/apex/...` 路径，卸载/更新语义与普通 `/system` 应用不同。
- APEX 激活失败会导致依赖它的 APK 不可见；排障看 `apex` 命令、`logcat -s apexd`、`dumpsys apex`。
- 定制系统不要把 APEX 当普通 APK 改；要走 APEX 签名/更新流程。

### 2.7 知识点七：包可见性、SDK 沙箱与签名完整性

**包可见性**：

- Android 11+ 的 `AppsFilter` 在查询返回路径过滤；targetSdk 30+ 必须用 `<queries>` 或 `QUERY_ALL_PACKAGES`。
- 排障：`adb shell pm log-visibility --enable <包名>`、`dumpsys package queries`。
- Android 14/15/16 没有推翻这套模型，但查询 API 的默认过滤更严格，定制系统应用要显式声明可见性。

**SDK 沙箱**：

- Android 14 起 SDK Runtime 在 `com.android.sdksandbox` 进程运行；`SdkSandboxManager.loadSdk()` 加载 SDK。
- PKMS 仍负责 SDK 包的安装/签名/权限，但 SDK 运行在独立进程与 SELinux 域（`sdk_sandbox`）。
- 排障要区分「SDK 包没装」与「SDK 沙箱进程/权限失败」。

**签名与完整性**：

- v4 签名支持增量/流式校验；`ApkSignatureVerifier` 按 v4→v3→v2→v1 顺序验签。
- 系统分区包还有 dm-verity/APK verity 兜底；签名保证发布者，verity 保证运行时完整性。

---

## 3. 执行流程（版本迁移决策图）

```mermaid
flowchart TD
    A["现有 Android 13 定制"] --> B{"目标版本?"}
    B -->|Android 14| C["检查 update ownership / 32-bit / SDK Runtime"]
    B -->|Android 15| D["检查 app archiving / 16 KB / APEX"]
    B -->|Android 16| E["检查 update ownership 强制 / 16 KB 普及 / 备份"]
    C --> F["改安装器与 sysconfig"]
    D --> G["改 Launcher/归档/ELF 对齐"]
    E --> H["改所有权/备份/兼容模式"]
    F --> I["台架验证 pm/dumpsys/logcat"]
    G --> I
    H --> I
    I --> J["回归安装/更新/卸载/多用户/恢复"]
```

**迁移检查清单**：

1. `targetSdkVersion` 是否跨过 34/35/36 的行为门槛。
2. 安装器是否处理 `STATUS_PENDING_USER_ACTION` 与安装约束。
3. 预装/第三方 native 库是否满足 16 KB 对齐。
4. 是否有 APEX 化的系统组件依赖。
5. Launcher/备份/恢复是否理解 archived 状态。
6. 包可见性查询是否补 `<queries>`。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 14 的 update ownership 解决什么问题？
**常考厂商**：小米 / OPPO / vivo
**考点**：安装所有权
**答案**：
- 解决多个安装器互相覆盖安装、静默替换的问题。
- 首发安装者可声明 update owner；其他安装器更新时需用户确认。
- 相关 API：`InstallSourceInfo.getUpdateOwnerPackageName()`、`PackageInstaller.SessionParams.setRequestUpdateOwnership()`。
- **加分项**：`INSTALL_PACKAGES` 不再等于「可静默更新任何人」。

### Q2. update owner 与 installer of record 有什么区别？
**常考厂商**：字节 / 腾讯
**考点**：概念辨析
**答案**：
- installer of record 是「谁最后安装/更新了这个包」；update owner 是「谁被授权继续更新」。
- Android 16 的 enforcement 按 update owner 判定，避免通过换 installer 绕过。
- **加分项**：备份恢复后要保留/重建 update owner。

### Q3. Android 15 的 app archiving 和「卸载但保留数据」有什么区别？
**常考厂商**：Google / 三星
**考点**：归档语义
**答案**：
- 归档删除 APK/缓存、保留用户数据，并保留 Launcher 合成入口；普通卸载保留数据但没有归档状态与恢复入口。
- 归档状态由 `ArchiveState` 持久化，`installed=false`。
- **加分项**：多用户下共享代码目录可能删不掉，释放空间小于预期。

### Q4. `PackageArchiver` 在 system_server 里做什么？
**常考厂商**：OPPO / vivo
**考点**：归档实现
**答案**：
- 检查归档资格、生成/持久化 `ArchiveState`。
- 把归档请求转成带 `DELETE_ARCHIVE | DELETE_KEEP_DATA` 的卸载。
- 处理 Launcher 点击恢复、通知负责安装器。
- **加分项**：路径 `frameworks/base/services/core/java/com/android/server/pm/PackageArchiver.java`。

### Q5. `requestArchive` 与 `installPackageArchived` 有什么区别？
**常考厂商**：小米 / 荣耀
**考点**：API 边界
**答案**：
- `requestArchive` 对已安装应用发起归档；`installPackageArchived` 是特权 API，用元数据注册一个「没有 APK 的归档条目」。
- `installPackageArchived` 不是用户点击恢复的下载接口。
- **加分项**：两者都需要相应权限，普通第三方 App 不能随意调用。

### Q6. 16 KB 页对 PKMS 的安装/校验有什么影响？
**常考厂商**：Google / 车厂
**考点**：16 KB
**答案**：
- 安装接口不变，但 native `.so` 的 ELF 段对齐必须满足 16 KB，否则运行期加载失败/兼容模式。
- 构建侧用 `PRODUCT_MAX_PAGE_SIZE_SUPPORTED`，兼容开关 `android:pageSizeCompat`。
- **加分项**：`pm install` 成功不等于能跑，要看 linker 日志与 `/proc/maps`。

### Q7. Android 16 对 update ownership 又收紧了什么？
**常考厂商**：OPPO / 比亚迪
**考点**：版本演进
**答案**：
- `setRequireUserAction` 的 targetSdk 门槛到 34+；enforcement 按 update owner 判定。
- `INSTALL_REQUEST_UPDATE_OWNERSHIP` 受 `ENFORCE_UPDATE_OWNERSHIP` 控制。
- **加分项**：定制商店不能依赖「我是 installer of record」。

### Q8. APEX 与 APK 在 PKMS 里是什么关系？
**常考厂商**：华为 / 小米
**考点**：Mainline
**答案**：
- APEX 由 `apexd` 在开机早期激活，PKMS 用 `ApexManager` 获取信息，用 `SCAN_AS_APK_IN_APEX` 扫描 APEX 内 APK。
- APEX 更新可原子回滚，部分需重启激活；普通 APK 走安装会话。
- **加分项**：APEX 激活失败会让依赖它的 APK 不可见。

### Q9. 包可见性查询不到对方，怎么排查？
**常考厂商**：字节 / 腾讯
**考点**：AppsFilter
**答案**：
- 先看 targetSdk 与 `<queries>`/`QUERY_ALL_PACKAGES`。
- 用 `adb shell pm log-visibility --enable <包名>` 与 `dumpsys package queries`。
- `AppsFilter` 是查询结果过滤，不是权限拒绝。
- **加分项**：系统应用也要显式声明可见性，不能假设「系统签名就全可见」。

### Q10. SDK 沙箱对 PKMS 的权限/安装有什么影响？
**常考厂商**：Google / 广告 SDK 厂商
**考点**：SDK Runtime
**答案**：
- Android 14 起 SDK 在 `com.android.sdksandbox` 进程运行，PKMS 仍负责 SDK 包安装/签名/权限。
- 排障要区分「包没装」与「沙箱进程/权限失败」。
- **加分项**：SDK 的权限边界与宿主 App 不同，不能按普通 App 的权限模型推断。

---

## 5. 新手阅读指引

#### 第 1 步：先确认版本与 tag
- **读什么**：`developer.android.com/about/versions/<N>/behavior-changes-<N>`；AOSP tag `android-<N>.0.0_r*`。
- **为什么读**：同一路径在不同 tag 下行为不同，先固定版本再读代码。
- **答案要点**：Android 14=update ownership/32-bit；15=archiving/16KB；16=enforcement/16KB 普及。
- **自测问题**：你的项目 targetSdk 跨过了哪个门槛？

#### 第 2 步：读安装所有权
- **读什么**：`InstallSourceInfo.java`、`PackageInstaller.java`、`InstallPackageHelper.java`。
- **为什么读**：定制商店最常见的兼容问题在这里。
- **答案要点**：update owner、`STATUS_PENDING_USER_ACTION`、`setRequireUserAction`。
- **自测问题**：有 `INSTALL_PACKAGES` 为什么还要用户确认？

#### 第 3 步：读归档
- **读什么**：`PackageArchiver.java`、`ArchiveState.java`、`PackageInstaller.java` 的 archive API。
- **为什么读**：Android 15 新增状态，Launcher/备份/多用户都会受影响。
- **答案要点**：归档 ≠ 压缩 ≠ 普通卸载；`DELETE_ARCHIVE | DELETE_KEEP_DATA`。
- **自测问题**：归档后 `pm path` 还能看到 APK 吗？

#### 第 4 步：读 APEX/可见性/16KB
- **读什么**：`ApexManager`、`AppsFilterBase`、16 KB 官方文档。
- **为什么读**：系统组件与 native 库的边界问题。
- **答案要点**：APEX 内 APK、`SCAN_AS_APK_IN_APEX`、`<queries>`、ELF 对齐。
- **自测问题**：APEX 激活失败会表现成「应用没装」吗？

#### 动手验证
```bash
adb shell dumpsys package <包名> | grep -i -E "installer|updateOwner|archived"
adb shell pm log-visibility --enable <包名>
adb shell dumpsys package queries
adb shell pm archive <包名>          # Android 15+，需权限
adb logcat -s PackageManager PackageInstaller PackageArchiver
```

---

## 6. 边界说明

**深入分析**：
- Android 13 基线的安装/扫描/Settings/权限/Intent/签名/dexopt 细节，见本专栏 01-16。
- Android 14/15/16 的 update ownership、app archiving、16 KB、APEX、可见性、SDK 沙箱的接口与行为。

**简要说明**：
- APEX 镜像格式（ext4/erofs）、dm-verity、apexd 内部实现只讲作用，不展开内核/文件系统。
- App Bundle/bundletool 属于构建工具链，不在 AOSP 源码；本文只讲生成的 split 如何被安装。
- 各 OEM 的 PKMS 扩展（私有安装策略、白名单）不展开，需按项目源码核对。

**明确不做**：
- 不为 Android 14/15/16 编造行号；本文新版内容只给路径与 tag。
- 不声称所有设备都启用 archiving/SDK sandbox/16 KB；必须看 `Flags`、产品配置与设备实际输出。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["PKMS 版本演进"]
    SELF --> PI["PackageInstaller 会话"]
    SELF --> IPH["InstallPackageHelper"]
    SELF --> ARCH["PackageArchiver 归档"]
    SELF --> APEX["ApexManager 与 apexd"]
    SELF --> FILTER["AppsFilter 可见性"]
    SELF --> SBX["SDK Sandbox"]
    SELF --> SIGN["签名与完整性"]
    SELF --> USER["多用户与备份"]
```

| 关联模块 | 交互点 | 新版关键路径 | 处理的主要业务 |
|---|---|---|---|
| PackageInstaller | 会话、commit、约束、归档 | `core/java/android/content/pm/PackageInstaller.java` | 安装/归档 API |
| InstallPackageHelper | 准备/协调/提交 | `services/core/java/com/android/server/pm/InstallPackageHelper.java` | 安装主链与所有权 |
| PackageArchiver | 归档状态与删除 | `.../pm/PackageArchiver.java` | 归档/恢复 |
| ApexManager/apexd | APEX 激活与扫描 | `.../pm/apex/`、`system/apex/apexd/` | Mainline |
| AppsFilter | 查询过滤 | `.../pm/AppsFilterBase.java` | 包可见性 |
| SDK Sandbox | SDK 加载 | `frameworks/base/core/java/android/app/sdksandbox/` | SDK 隔离 |
| 签名/完整性 | v4/verity | `.../pm/ApkSignatureVerifier`、`core/java/android/content/pm/SigningDetails.java` | 安装校验 |
| 多用户/备份 | 用户状态、恢复 | `.../pm/pkg/PackageUserStateImpl.java` | 归档/恢复一致性 |

**逐模块业务说明**：

- **PackageInstaller**：对 App/安装器暴露会话与归档 API；版本差异最集中在它。
- **InstallPackageHelper**：安装主链；update ownership 的判定与提交在这里落地。
- **PackageArchiver**：Android 15 新增，负责归档状态与删除策略；不是普通卸载。
- **ApexManager/apexd**：APEX 在 PKMS 之前激活；PKMS 只扫描 APEX 内 APK。
- **AppsFilter**：查询返回路径过滤；不是权限系统。
- **SDK Sandbox**：SDK 运行在独立进程；PKMS 仍管包与权限。
- **签名/完整性**：v4/verity 保证安装包与运行时完整性。
- **多用户/备份**：归档与 update owner 在多用户/恢复场景下最容易出问题。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 archiving 当压缩**：归档删除 APK、保留数据、保留 Launcher 入口；不是 zip。
2. **以为有 INSTALL_PACKAGES 就能静默更新**：Android 14+ 有 update ownership。
3. **把 installer of record 当 update owner**：Android 16 enforcement 按 update owner。
4. **只验证 `pm install` 成功**：16 KB 设备上 native 库可能运行期加载失败。
5. **把 APEX 当普通 APK 改**：APEX 有独立签名/激活/回滚流程。
6. **把 AppsFilter 当权限**：它是查询结果过滤，不是 `checkPermission`。

### 8.2 调试入口（按版本）

```bash
# 安装所有权
adb shell dumpsys package <包名> | grep -i -E "installer|updateOwner"
# 归档（Android 15+）
adb shell pm archive <包名>
adb shell pm request-unarchive <包名>
adb shell dumpsys package <包名> | grep -i archived
# 可见性
adb shell pm log-visibility --enable <包名>
adb shell dumpsys package queries
# APEX
adb shell dumpsys apex
adb shell cmd apex help
# 16 KB
adb shell getprop ro.product.cpu.abilist
adb shell logcat | grep -i -E "linker|page size|dlopen"
```

### 8.3 版本差异速查

| 能力 | Android 13 | Android 14 | Android 15 | Android 16 |
|---|---|---|---|---|
| update ownership | 无 | 引入 | 延续 | enforcement 收紧 |
| app archiving | 无 | 无 | 平台化 | 延续 |
| 16 KB 页 | 不支持 | 不支持 | 支持 | 普及 |
| SDK Runtime | 无 | 引入 | 延续 | 延续 |
| APEX/Mainline | 有 | 扩展 | 扩展 | 扩展 |
| 包可见性 | 有 | 延续 | 延续 | 延续 |

> 表中「支持/引入」是平台能力级别，具体设备是否启用取决于产品配置与 `Flags`。

### 8.4 新版源码位置索引

| 模块 | 路径 | 建议 tag |
|---|---|---|
| PackageInstaller API | `frameworks/base/core/java/android/content/pm/PackageInstaller.java` | `android-14/15/16.0.0_r*` |
| PackageManager API | `frameworks/base/core/java/android/content/pm/PackageManager.java` | 同上 |
| ArchivedPackageInfo | `frameworks/base/core/java/android/content/pm/ArchivedPackageInfo.java` | `android-15+` |
| PackageArchiver | `frameworks/base/services/core/java/com/android/server/pm/PackageArchiver.java` | `android-15+` |
| InstallPackageHelper | `.../pm/InstallPackageHelper.java` | 同上 |
| PackageManagerService | `.../pm/PackageManagerService.java` | 同上 |
| ApexManager | `.../pm/apex/ApexManager.java`（新版路径可能调整） | 同上 |
| AppsFilter | `.../pm/AppsFilterBase.java` | 同上 |
| SDK Sandbox | `frameworks/base/core/java/android/app/sdksandbox/` | `android-14+` |
| 16 KB 文档 | `source.android.com/docs/core/architecture/16kb-page-size/` | 文档 |
| Mainline | `source.android.com/docs/core/ota/modular-system` | 文档 |

### 8.5 参考来源

- Android 应用更新所有权：`https://source.android.com/docs/setup/create/app-ownership`
- Android 15 功能（app archiving）：`https://developer.android.com/about/versions/15/features#app-archiving`
- Android 16 行为变更：`https://developer.android.com/about/versions/16/behavior-changes-16`
- 16 KB 页：`https://source.android.com/docs/core/architecture/16kb-page-size/16kb`
- Mainline：`https://source.android.com/docs/core/ota/modular-system`
- 包可见性：`https://developer.android.com/training/package-visibility`
- AOSP 源码：`https://android.googlesource.com/platform/frameworks/base/+/refs/tags/android-16.0.0_r3/services/core/java/com/android/server/pm/`

> 以上新版结论基于公开资料与 AOSP tag 路径整理，**不是本基线实测**；不同 OEM/版本可能有差异，落地前请以目标版本源码与设备实际输出为准。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
