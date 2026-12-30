# Android PKMS 体系深度分析（Android 13 / TP1A · MTK 定制分支）

> 导航：[总目录](../README.md) · [← 返回上一层](../README.md)

> 一套面向**可落地**的 PackageManagerService 源码分析库：从开机扫描、APK 安装、包解析、Settings 持久化，到权限、Intent 查询、签名、更新卸载与 dexopt，全部给真实行号、可照抄代码、验证命令与排错表。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。行号由基线源码实测 `grep -n` / `sed -n` 取得。
> 联系邮箱：`lzxDchaser@126.com`。
>
> 每个编号专题另附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」：三区定位 + 费曼 3 轮（讲给门外汉 / 讲给同事扛追问 / 讲给面试官并迁移）。

## 一、这个体系解决什么问题

PKMS 是 Android 里「包」的唯一权威：App 能不能装、装在哪、有哪些组件、要什么权限、签名是谁、给哪个用户装、dex 怎么编，最终都要经过它。它也是定制项目最容易踩坑的地方——改一个扫描顺序可能拖慢开机，动一次 packages.xml 可能让设备起不来。

本体系按五条线展开：

1. **生命周期线**：开机扫描 → 解析 → Settings 落盘 → systemReady；安装/更新/卸载的完整链路。
2. **数据线**：APK/AndroidManifest → `ParsingPackage` → `PackageSetting`/`PackageUserState` → `packages.xml`。
3. **查询线**：ComputerEngine / IntentResolver / AppsFilter 如何把 Intent 解析成组件。
4. **安全线**：签名校验、权限授予、包可见性、降级限制。
5. **性能线**：开机扫描耗时、dexopt、dumpsys 监控与排错。

## 二、知识体系地图

```mermaid
graph LR
    SYSTEM["SystemServer"]
    PKMS["PackageManagerService"]
    INIT["InitAppsHelper 开机扫描"]
    PARSE["ParsingPackageUtils 解析"]
    SET["Settings packages.xml"]
    PERM["PermissionManagerService"]
    QUERY["ComputerEngine 与 IntentResolver"]
    SIGN["签名与校验"]
    DEX["DexOptHelper 与 Installer"]
    APP["App 与 adb pm 命令"]
    SYSTEM --> PKMS
    PKMS --> INIT --> PARSE
    PKMS --> SET
    PKMS --> PERM
    PKMS --> QUERY
    PKMS --> SIGN
    PKMS --> DEX
    APP -->|Binder| PKMS
```

一句话链路：**开机时 PKMS 扫描各分区 APK → 解析 AndroidManifest → 把包/组件/权限/签名写入内存与 packages.xml → systemReady 后对外提供查询与安装接口；安装时 PackageInstaller 建会话 → InstallPackageHelper 校验/拷贝/提交 → Settings 落盘**。

## 三、目录速查

| 目录 | 内容 | 入口 |
|---|---|---|
| `01_architecture/` | PKMS 职责、SystemServer 启动、systemReady、内部接口 | [PKMS架构与启动](01_architecture/PKMS架构与启动.md) |
| `02_install/` | PackageInstaller 会话、拷贝、校验、原子提交 | [APK安装流程](02_install/APK安装流程.md) |
| `03_scan/` | 开机扫描、分区目录、scan flags | [开机扫描与包目录](03_scan/开机扫描与包目录.md) |
| `04_parse/` | AndroidManifest 解析、组件、split APK | [包解析与AndroidManifest](04_parse/包解析与AndroidManifest.md) |
| `05_settings/` | packages.xml、读写、备份恢复、版本迁移 | [Settings与packages.xml](05_settings/Settings与packages.xml.md) |
| `06_permission/` | 运行时权限、签名权限、grant/revoke | [权限管理](06_permission/权限管理.md) |
| `07_intent/` | Intent 解析、priority、包可见性 | [组件查询与Intent解析](07_intent/组件查询与Intent解析.md) |
| `08_signature/` | v1/v2/v3 签名、lineage、降级校验 | [签名与校验](08_signature/签名与校验.md) |
| `09_update_multiuser/` | 覆盖安装、卸载、多用户、clone | [更新卸载与多用户](09_update_multiuser/更新卸载与多用户.md) |
| `10_dexopt/` | 编译过滤器、profile、bg-dexopt | [dexopt与性能](10_dexopt/dexopt与性能.md) |
| `11_apex/` | APEX、apexd、Mainline 与 APEX 更新 | [APEX与Mainline模块](11_apex/APEX与Mainline模块.md) |
| `12_split_bundle/` | Split APK、App Bundle、split 依赖 | [Split_APK与App_Bundle](12_split_bundle/Split_APK与App_Bundle.md) |
| `13_overlay_rro/` | RRO、Overlay、IDmap2 | [Overlay与RRO](13_overlay_rro/Overlay与RRO.md) |
| `14_troubleshooting/` | 开机/安装/组件/权限故障树 | [PKMS故障树与排障手册](14_troubleshooting/PKMS故障树与排障手册.md) |
| `15_uid_selinux/` | UID、sharedUserId、isolated、SELinux | [UID共享UID与SELinux](15_uid_selinux/UID共享UID与SELinux.md) |
| `16_incremental_staged/` | incfs、staged session、回滚 | [增量与暂存安装](16_incremental_staged/增量与暂存安装.md) |
| `17_version_diff/` | Android 14/15/16 PKMS 差异、app archiving、源码位置 | [PKMS版本演进与Android14-16差异](17_version_diff/PKMS版本演进与Android14-16差异.md) |
| `18_debugging/` | dumpsys package、pm、packages.xml、安装失败码调试 | [PKMS调试手册](18_debugging/PKMS调试手册.md) |
| `demos/` | 10 篇可落地 Demo | [Demo 库](demos/README.md) |
| `reading/` | 8 篇源码陪读，每篇含全景时序图与每 Stage 局部时序图 | [陪读专区](reading/README.md) |

## 四、三条学习路线

### 路线一：新手打基础

| 顺序 | 文档 | 先建立什么认知 |
|---|---|---|
| 1 | 01 架构与启动 | PKMS 管什么、什么时候起来 |
| 2 | 03 开机扫描 | 系统里的 App 是怎么被发现的 |
| 3 | 04 包解析 | AndroidManifest 如何变成内存对象 |
| 4 | 02 安装流程 | 一个 APK 从点击安装到落盘 |

### 路线二：定制开发

| 顺序 | 文档 | 解决什么问题 |
|---|---|---|
| 1 | 05 Settings | packages.xml 能不能手改、怎么恢复 |
| 2 | 06 权限 | 自定义签名权限、运行时权限 |
| 3 | 07 Intent | 组件找不到、优先级不对 |
| 4 | 09 更新/多用户 | 覆盖安装、降级、多用户 |
| 5 | 10 dexopt | 首次启动慢、编译策略 |

### 路线三：排障

先看 `10_dexopt` 与 `demos/10_monitor` 的 dumpsys 方法，再按现象回到 02/03/05/06/07/08 对应章节。

### 路线四：系统深水区

| 顺序 | 文档 | 解决什么问题 |
|---|---|---|
| 1 | 11 APEX 与 Mainline | APEX 扫描/激活/更新，APEX 与 APK 的边界 |
| 2 | 12 Split APK | split 依赖、App Bundle、multi-package 安装 |
| 3 | 13 Overlay 与 RRO | 系统资源替换、IDmap2、启用优先级 |
| 4 | 15 UID 与 SELinux | sharedUserId、isolated、seapp_contexts、avc 排查 |
| 5 | 16 增量与暂存安装 | incfs、staged session、A/B 回滚 |

## 五、Demo 库（10 篇）

| # | Demo | 场景 |
|---|---|---|
| 01 | 静默安装系统 App | root/系统签名安装 |
| 02 | 开机预置应用 | PRODUCT_PACKAGES 与分区 |
| 03 | packages.xml 损坏恢复 | 备份、恢复、风险 |
| 04 | 自定义签名权限 | signature 权限定义与验证 |
| 05 | Intent 优先级与组件过滤 | priority/exported/可见性 |
| 06 | 应用更新与降级 | versionCode、签名、回滚 |
| 07 | 多用户安装卸载 | --user、clone |
| 08 | dexopt 触发与验证 | compile 过滤器 |
| 09 | 开机扫描耗时优化 | 日志、perfetto、裁剪 |
| 10 | PKMS 监控与 dumpsys | 现场排障 |

## 六、源码陪读（8 篇）

启动、安装、扫描解析、Settings、权限、Intent、签名、dexopt 各一篇，每篇含 1 张全景时序图 + 每个 Stage 1 张局部时序图，读码路线见 [reading/README.md](reading/README.md)。

## 七、文档规范

所有文档遵循 [`../_SPEC.md`](../_SPEC.md)：代码片段标真实行号；专题 8 章；Demo 10 章；Mermaid 节点标签禁用 `()[]{}<>;#` 与引号；换行 LF；与社区 AOSP 的差异在「本基线差异」中显式标注。

## 八、当前完成度

| 项 | 状态 |
|---|---|
| 18 篇专题（01-18） | ✅ 完成 |
| 10 篇实战 Demo | ✅ 完成 |
| 8 篇源码陪读 | ✅ 完成 |
| 行号与链接校验 | ✅ 完成（见 .workbuddy 工作日志） |

> 全专栏共 **37 篇 / 13,585 行**（16 专题 + 10 Demo + 8 陪读 + 3 README）；统计数字以仓库实际文件为准，本 README 不含内网环境信息。

> 深度案例：10 个从发现、取证（WinScope/Systrace/Perfetto/dumpsys）到修复的完整故障复盘见 [perf_debug 深度案例库](../perf_debug/06_deep_cases/README.md)。
