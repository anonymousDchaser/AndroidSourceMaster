# Settings 与 packages.xml · 源码陪读

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`pkm/05_settings/Settings与packages.xml.md`](../../05_settings/Settings与packages.xml.md)
> **前置知识**：知道 `/data/system` 存系统配置；了解 XML 解析与文件原子写的基本概念；用过 `adb shell dumpsys package`。
> **预计时长**：2 小时（Stage 1 约 25 分钟，Stage 2 约 35 分钟，Stage 3 约 35 分钟，Stage 4 约 25 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测。

**关键行号速查表**：

| 环节 | 位置 | 核实行号 |
|---|---|---|
| `Settings` 类 | `.../pm/Settings.java` | 175 |
| `mSettingsFilename` 字段 | 同上 | 371 |
| `packages.xml` | 同上 | 696 |
| `packages-backup.xml` | 同上 | 697 |
| `packages.list` | 同上 | 698 |
| `getPackageLPr` | 同上 | 793 |
| `writeLPr` | 同上 | 2450 |
| `writePackageListLPr` 调用 | 同上 | 2564 |
| `readLPw` | 同上 | 2985 |
| `readPackageLPw` | 同上 | 3670 |
| `PackageSetting` | `.../pm/PackageSetting.java` | 77 |
| `PackageUserStateImpl` | `.../pm/pkg/PackageUserStateImpl.java` | 47 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant ST as Settings
    participant MEM as 内存 PackageSetting
    participant XML as packages.xml
    participant BAK as packages-backup.xml
    participant LIST as packages.list
    participant ADB as adb shell
    participant PKM as PackageManagerService
    ST->>XML: 行696 行697 行698 定义三个文件路径
    Note over ST,XML: packages.xml 权威状态 packages-backup.xml 上一版备份 packages.list 摘要
    alt 备份文件存在
        ST->>BAK: readLPw 行2985 优先读备份
        BAK-->>ST: readPackageLPw 行3670 恢复包状态
    else 无备份
        ST->>XML: 读 packages.xml
        XML-->>ST: 恢复包 权限 shared-user 等顶层标签
    end
    ST->>MEM: 还原 PackageSetting 行77 与 PackageUserStateImpl 行47
    ST->>BAK: writeLPr 行2450 先 rename packages.xml 为备份
    ST->>XML: 用 TypedXmlSerializer 写新文件
    ST->>ST: flush 与 FileUtils.sync 行2551 到 2553
    ST->>BAK: 落盘成功后删除备份 行2557
    ST->>LIST: writePackageListLPr 行2564
    ADB->>PKM: dumpsys package 包名
    PKM-->>ADB: 输出解析后的包状态
```

**看图要点**：`packages.xml` 是「包状态的权威持久化」，`packages-backup.xml` 是上一版备份，`packages.list` 是给 `installd`/`am` 的摘要。全景图串起「备份优先恢复 → 内存模型 → rename 备份 → 写新文件 → fsync → 删备份 → 写摘要」的闭环；三者用途不同，不要把 `packages.list` 当数据库。

---

## Stage 1：三个文件分别是什么

**打开**：`Settings.java` 行 **175**（类）、**371**（`mSettingsFilename`）、**696-698**（三个文件路径）。

**先看什么（带着问题）**：为什么需要 `packages-backup.xml`？`packages.list` 里有什么、给谁用？

**答案要点（读完核对）**：

1. `packages.xml`（行 696）是 PKMS 的权威状态：包名、codePath、版本、签名、权限、`sharedUserId`、每用户安装状态等。
2. `packages-backup.xml`（行 697）是写入前的上一版备份；读取时如果备份存在，优先读备份，说明上次写入可能失败。
3. `packages.list`（行 698）是「包名 + uid + 调试标志 + 数据目录 + ABI」的摘要，给 `installd`、`am`、`ps` 等工具快速使用。
4. 三个文件都在 `/data/system/`；`Settings` 还维护 `mKernelMappingFilename` 等辅助文件。
5. `Settings` 不是数据库，没有事务；它用「备份 + rename + fsync」模拟原子性。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ST as Settings
    participant MEM as 内存 PackageSetting
    participant XML as packages.xml
    participant BAK as packages-backup.xml
    participant LIST as packages.list
    participant TOOL as installd 与 am
    ST->>ST: 行175 类 行371 mSettingsFilename
    ST->>XML: 行696 定义权威状态文件
    ST->>BAK: 行697 定义写入前上一版备份
    ST->>LIST: 行698 定义包名 uid 数据目录 ABI 摘要
    Note over XML,BAK: 读取时备份存在则优先读备份
    XML-->>MEM: 恢复包名 codePath 版本 签名 权限 每用户状态
    BAK-->>MEM: 上次写入可能失败时的回退来源
    LIST-->>TOOL: 提供包名 uid 调试标志 数据目录 ABI
    MEM->>ST: 修改后靠备份 rename fsync 模拟原子性
```

**看图要点**：三个文件各司其职：`packages.xml` 权威、`packages-backup.xml` 回退、`packages.list` 摘要；备份存在时优先读备份，写路径靠备份加 rename 保证一致性。

**自测问题**：
- 为什么 `packages.list` 不能替代 `packages.xml`？
- `packages-backup.xml` 存在时，为什么更可信？

---

## Stage 2：`readLPw` 怎么恢复状态

**打开**：`Settings.java` 行 **2985-3070**（`readLPw`）、行 **3670**（`readPackageLPw`）。

**先看什么（带着问题）**：备份文件存在时，`readLPw` 为什么先删 `packages.xml`？XML 顶层有哪些标签？`readPackageLPw` 怎么恢复用户态？

**答案要点（读完核对）**：

1. `readLPw`（行 2985）先检查 `mBackupSettingsFilename`：存在就优先读备份（行 2987-2992），并删除可能损坏的 `packages.xml`（行 2993-3000）。
2. 没有备份就读 `packages.xml`；如果也不存在，返回 false，PKMS 走「首次开机」初始化（行 3018-3027）。
3. XML 顶层标签包括 `package`、`permissions`、`permission-trees`、`shared-user`、`preferred-activities`、`renamed-package` 等（行 3054-3070）。
4. `readPackageLPw`（行 3670）恢复单个包：包名、codePath、版本、签名、`sharedUserId`、安装来源、每用户状态。
5. 读取时会做版本迁移与容错：缺失字段用默认值，未知标签跳过并记录 `mReadMessages`，避免一个坏节点导致整机起不来。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ST as Settings
    participant BAK as mBackupSettingsFilename
    participant XML as packages.xml
    participant RPL as readPackageLPw
    participant MEM as mPackages 与 mSettings
    participant PM as PackageManagerService
    ST->>BAK: readLPw 行2985 检查备份是否存在
    alt 备份存在 行2987 到 2992
        ST->>BAK: 优先读备份
        BAK-->>ST: 返回上一版包状态
        ST->>XML: 删除可能损坏的 packages.xml 行2993 到 3000
    else 无备份
        ST->>XML: 读 packages.xml
        alt packages.xml 也不存在 行3018 到 3027
            ST-->>PM: 返回 false 走首次开机初始化
        else 文件存在
            XML-->>ST: 顶层标签 package permissions shared-user 等 行3054 到 3070
        end
    end
    ST->>RPL: readPackageLPw 行3670
    RPL->>MEM: 恢复包名 codePath 版本 签名 sharedUserId 安装来源 每用户状态
    Note over RPL: 缺失字段用默认值 未知标签跳过并记录 mReadMessages
```

**看图要点**：`readLPw` 先判备份、再判主文件、都不存在才返回 false 走首次开机；`readPackageLPw` 恢复单包字段，并对缺失字段与未知标签做容错。

**自测问题**：
- `packages.xml` 被截断时，系统会读到什么状态？
- 签名信息在 XML 里怎么存？为什么要去重？

---

## Stage 3：`writeLPr` 的原子写

**打开**：`Settings.java` 行 **2450-2583**（`writeLPr`）；重点看 **2463-2479**（备份）、**2483-2553**（序列化与 fsync）、**2557**（删除备份）、**2564**（`packages.list`）。

**先看什么（带着问题）**：为什么先把 `packages.xml` rename 成 backup，而不是直接覆盖？`fsync` 在哪一行？写失败后如何清理？

**答案要点（读完核对）**：

1. 如果 `packages.xml` 存在且备份不存在，先 `renameTo(packages-backup.xml)`（行 2468-2474）；备份已存在则删除旧 `packages.xml`，保留更老的备份（行 2475-2478）。
2. 然后新建 `packages.xml`，用 `TypedXmlSerializer` 写 `packages` 根、`version`、`permissions`、`package`、`shared-user` 等（行 2483-2547）。
3. 写完 `flush`、`FileUtils.sync(fstr)`（行 2551-2553）确保落盘，再关闭文件。
4. 落盘成功后才删除 `packages-backup.xml`（行 2557），并设置文件权限 0660（行 2558-2561）。
5. 接着写 `packages.list`（`writePackageListLPr`，行 2564）、用户限制、运行时权限等辅助文件。
6. 任何 `IOException` 都会删除半成品 `packages.xml`（行 2575-2581），保留备份，等待下次重启恢复。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ST as Settings
    participant XML as packages.xml
    participant BAK as packages-backup.xml
    participant LIST as packages.list
    ST->>ST: writeLPr 行2450
    alt 主文件存在且备份不存在 行2468 到 2474
        ST->>BAK: rename packages.xml 成 packages-backup.xml
    else 备份已存在 行2475 到 2478
        ST->>XML: 删除旧 packages.xml 保留更老备份
    end
    ST->>XML: 新建并用 TypedXmlSerializer 写 packages version permissions shared-user 行2483 到 2547
    ST->>ST: flush 与 FileUtils.sync 行2551 到 2553
    ST->>BAK: 落盘成功后删除备份 行2557
    ST->>ST: 设置文件权限 0660 行2558 到 2561
    ST->>LIST: writePackageListLPr 行2564
    ST->>ST: 写用户限制与运行时权限等辅助文件
    alt 发生 IOException 行2575 到 2581
        ST->>XML: 删除半成品 packages.xml 保留备份
    end
```

**看图要点**：先 rename 旧主文件为备份，再写新文件并 `fsync`，成功才删备份；中途 `IOException` 删除半成品、保留备份供下次重启回退。

**自测问题**：
- 掉电发生在 rename 之后、新文件写完之前，重启会读到哪一版？
- 为什么写完还要 `fsync`，只 `close` 不够吗？

---

## Stage 4：`PackageSetting`、用户态与调试

**打开**：`PackageSetting.java` 行 **77**；`PackageUserStateImpl.java` 行 **47**；`Settings.java` 行 **793**（`getPackageLPr`）。

**先看什么（带着问题）**：`PackageSetting` 与 `PackageUserState` 是什么关系？为什么「已安装」是每用户状态，而不是全局状态？

**答案要点（读完核对）**：

1. `PackageSetting`（行 77）是「包级」状态：包名、codePath、版本、签名、`sharedUserId`、`InstallSource`、ABI、是否系统包等。
2. `PackageUserStateImpl`（行 47）是「包 × 用户」状态：`installed`、`stopped`、`hidden`、`enabledState`、`installReason`、`uninstallReason`、禁用组件等。
3. `PackageSetting.getUserStates()` 是一个 `SparseArray`，按 userId 存 `PackageUserState`；这解释了「同一个包在用户 0 装了、在用户 10 没装」。
4. `getPackageLPr`（行 793）按包名取 `PackageSetting`；它是 PKMS 内部最常用的查询入口之一。
5. 调试：`adb root` 后 `adb shell cat /data/system/packages.xml` 看原始状态；`dumpsys package <包名>` 看解析后的结果；`pm list packages --user <id>` 看某用户的安装集合。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant PKM as PackageManagerService
    participant PS as PackageSetting
    participant PUS as PackageUserStateImpl
    participant ST as Settings
    participant ADB as adb shell
    participant FS as packages.xml
    PKM->>ST: getPackageLPr 行793 按包名取 PackageSetting
    ST->>PS: 返回包级状态 包名 codePath 版本 签名 sharedUserId ABI
    PS->>PUS: getUserStates 按 userId 返回 SparseArray 中用户态 行47
    Note over PUS: installed stopped hidden enabledState installReason
    ADB->>FS: adb root 后 cat /data/system/packages.xml
    FS-->>ADB: 输出原始 XML 状态
    ADB->>PKM: dumpsys package 包名
    PKM-->>ADB: 输出解析后的包状态与用户态
    ADB->>PKM: pm list packages --user id
    PKM-->>ADB: 输出该用户的安装集合
```

**看图要点**：包级 `PackageSetting` 与用户级 `PackageUserStateImpl` 分开存放，`getUserStates` 按 userId 取用户态；三条调试命令分别看原始 XML、解析结果与单用户集合。

**自测问题**：
- 卸载某个用户的包，`PackageSetting` 会被删除吗？
- `enabledState` 与 `installed` 有什么区别？

---

### packages.xml 顶层标签速查

| 标签 | 作用 |
|---|---|
| `packages` | 根节点 |
| `version` | 存储版本、SDK、fingerprint |
| `verifier` | 安装校验器身份 |
| `permission-trees` | 权限树定义 |
| `permissions` | 权限定义 |
| `package` | 单个包的状态 |
| `shared-user` | 共享 uid 的签名与 appId |
| `renamed-package` | 包重命名映射 |
| `domain-verification` | 域名验证状态 |
| `keyset-settings` | KeySet 管理状态 |

**卡点清单**：

- `packages.xml` 不是数据库，没有 SQL/事务；原子性靠「备份 + rename + fsync」。
- `packages.list` 是摘要，不是权威状态；排查包状态要看 `packages.xml` 或 `dumpsys package`。
- `readLPw` 优先读 `packages-backup.xml`；看到系统「回退到旧状态」，先检查备份文件。
- `writeLPr` 在 `mLock` 内调用；不要在外面直接改 `mPackages` 再期望自动落盘。
- `PackageSetting` 是包级，`PackageUserState` 是用户级；二者不要混。

**通关标准**：

- 能说出 `packages.xml`、`packages-backup.xml`、`packages.list` 三者的职责与生成时机。
- 能画出 `writeLPr` 的「rename 备份 → 写新文件 → fsync → 删备份 → 写 packages.list」流程。
- 能解释 `readLPw` 在「有备份 / 无备份 / 无文件」三种情况下的行为。

**回到专题**：看 [`pkm/05_settings/Settings与packages.xml.md`](../../05_settings/Settings与packages.xml.md) 的「2. 核心代码剖析」与「3. 执行流程」；再读 [`pkm/reading/02_install/安装流程陪读.md`](../02_install/安装流程陪读.md) 理解提交后如何落盘。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
