# APEX 与 Mainline 模块（功能 11）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`system/apex/apexd/apexd_main.cpp`、`system/apex/apexd/apexservice.cpp`、`system/apex/apexd/aidl/android/apex/IApexService.aidl`、`frameworks/base/services/core/java/com/android/server/pm/ApexManager.java`、`frameworks/base/services/core/java/com/android/server/pm/InitAppsHelper.java`、`frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java`。
> 一句话摘要：APEX 不是「另一种 APK」，而是**可更新的系统组件容器**——它把 so、jar、APK、配置打成一个带签名的只读镜像，由 `apexd` 在开机时扫描/校验/挂载，PKMS 的 `ApexManager` 再把「激活的 APEX」里的 APK 当作系统包扫描；理解 APEX，才能解释「为什么系统模块能单独升级」「为什么 APEX 更新失败会回滚」「为什么 APEX 里的 APK 不能被普通卸载」。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

APEX（Android Pony EXpress）是 Android 10 引入的**系统组件打包与更新格式**。一个 `.apex` 文件本质上是一个只读文件系统镜像（ext4 或 erofs），里面可以有：

| 内容 | 例子 | 作用 |
|---|---|---|
| 共享库 | `libc++.so`、`libbase.so` | 给其他模块链接 |
| Java 库 | `framework.jar` 片段 | 启动类路径 |
| APK | Mainline 模块自带的 App | 可被 PKMS 扫描 |
| 配置/服务 | init.rc、sepolicy、VINTF | 系统组件 |
| `apex_manifest` | 包名、版本、提供者 | APEX 元数据 |

与 APK 的关键区别：

| 维度 | APK | APEX |
|---|---|---|
| 安装位置 | `/data/app`、`/system/app` 等 | `/system/apex`、`/product/apex`、`/data/apex/active` |
| 更新方式 | PackageInstaller 会话 | APEX staged session + 重启激活 |
| 运行形态 | 解压/加载 | 只读镜像挂载 |
| 签名 | APK 签名 | APEX 签名 + APK 内签名 |
| 谁能卸载 | 普通卸载/系统应用禁用 | 只能通过 APEX 更新/回滚，不能 `pm uninstall` |
| 失败影响 | 单 App 失败 | 可能导致开机失败，必须回滚 |

「Mainline 模块」是 Google 用 APEX 交付的一组系统组件（如 `com.android.runtime`、`com.android.art`、`com.android.conscrypt`、`com.android.tethering`）。它们让系统组件可以像 App 一样独立更新，而不必整包 OTA。

### 1.2 为什么（Why）——6 个设计要点

1. **系统组件可独立更新**：整包 OTA 动辄几百 MB、需要重启；APEX 只更新一个组件，体积小、回滚快。`IApexService` 提供 `submitStagedSession` / `markStagedSessionReady` / `markStagedSessionSuccessful`（`IApexService.aidl:26-28`）。
2. **更新必须可回滚**：APEX 激活失败会导致系统组件缺失；`apexd` 保留上一版本，失败时回退。`IApexService.revertActiveSessions`（`:37`）就是回滚入口。
3. **签名与版本强校验**：APEX 由平台密钥签名，`apexd` 校验签名、版本、压缩格式；不匹配直接拒绝激活，避免「升级到一半系统起不来」。
4. **只读挂载，防止运行期篡改**：APEX 镜像以只读方式挂载，配合 dm-verity/fs-verity，保证运行期内容不可改。
5. **与 PKMS 解耦**：APEX 的扫描/激活归 `apexd`；PKMS 只通过 `ApexManager` 查询「哪些 APEX 激活了、里面有哪些 APK」，再按普通系统包扫描。职责边界清楚，PKMS 不需要理解 APEX 镜像格式。
6. **APEX 内 APK 仍是「系统包」**：它们带 `SCAN_AS_APK_IN_APEX` 标志（`PackageManagerService.java:395`），享受系统包待遇，但不能被普通卸载。

### 1.3 怎么做（How）

一句话：**`apexd` 开机扫描各分区的 APEX → 校验签名/版本 → 挂载激活 → 通过 `apexservice` 暴露 `getActivePackages`；PKMS 的 `ApexManager` 查询激活列表 → 把 APEX 内 APK 映射成扫描目录 → `InitAppsHelper` 以 `SCAN_AS_APK_IN_APEX` 扫描 → 普通 `PackageSetting` 落盘**。

```mermaid
graph TD
    BOOT["开机 init 启动 apexd"]
    SCAN["apexd 扫描 /system/apex /product/apex /vendor/apex /data/apex/active"]
    VERIFY["校验签名 版本 dm-verity"]
    MOUNT["挂载激活 APEX"]
    SVC["apexservice getActivePackages"]
    AM["PKMS ApexManager 查询"]
    INIT["InitAppsHelper 扫描 APEX 内 APK"]
    PKG["mPackages 与 packages.xml"]
    BOOT --> SCAN --> VERIFY --> MOUNT --> SVC --> AM --> INIT --> PKG
```

**评述**：APEX 的「更新」发生在重启阶段，不是运行期热替换；PKMS 只在开机扫描时看到结果。所以「APEX 更新后 App 没变化」首先要确认是否真的重启并激活成功。

### 1.4 APEX 与 APK 在 PKMS 里的关系图

```mermaid
graph LR
    APEX["APEX 镜像"]
    APK1["APEX 内 APK"]
    AM["ApexManager"]
    INIT["InitAppsHelper"]
    PS["PackageSetting"]
    APEX --> APK1
    APEX --> AM
    AM -->|getApksInApex| INIT
    INIT -->|SCAN_AS_APK_IN_APEX| PS
```

**评述**：APEX 本身不是 `PackageSetting`；只有它里面的 APK 才进入 PKMS 的包表。APEX 的版本、签名、激活状态由 `ApexManager` 单独维护。

---

## 2. 核心代码剖析

### 2.1 知识点一：apexd 的启动与职责

```cpp
// system/apex/apexd/apexd_main.cpp 行 99-110（实测，节选）
int main(int /*argc*/, char** argv) {
    android::base::InitLogging(argv, &android::base::KernelLogger);
    android::base::SetMinimumLogSeverity(android::base::INFO);
    umask(022);
    InstallSigtermSignalHandler();
    // ...
}
```

**描述**：`apexd` 是独立 native 服务（`apexd.rc` 中 `service apexd /system/bin/apexd`），负责 APEX 的扫描、校验、挂载、激活、回滚。它不负责 APK 安装，也不负责权限；这些仍归 PKMS。

**为什么独立进程**：APEX 操作涉及 loop 设备、mount namespace、dm-verity、签名校验，放在 init 阶段由 native 服务做，比在 Java 系统服务里做更安全、更早。

**关键服务名**：`ApexService` 注册为 `apexservice`（`apexservice.cpp:1077`），PKMS 通过 `IApexService` 查询；调试命令是 `adb shell cmd apexservice ...`，不是 `cmd apex`。

### 2.2 知识点二：IApexService 的 staged session 协议

```java
// system/apex/apexd/aidl/android/apex/IApexService.aidl 行 25-37（实测）
interface IApexService {
   void submitStagedSession(in ApexSessionParams params, out ApexInfoList packages); // 行 26
   void markStagedSessionReady(int session_id);                                      // 行 27
   void markStagedSessionSuccessful(int session_id);                                  // 行 28
   ApexInfo[] getActivePackages();                                                    // 行 33
   ApexInfo[] getAllPackages();                                                       // 行 34
   void abortStagedSession(int session_id);                                           // 行 36
   void revertActiveSessions();                                                       // 行 37
}
```

**描述**：APEX 更新走「staged session」：

1. 安装器把 APEX 写入 staged 目录；
2. `submitStagedSession` 让 `apexd` 校验并准备；
3. `markStagedSessionReady` 标记可激活；
4. 重启后 `apexd` 激活；
5. `markStagedSessionSuccessful` 确认成功；
6. 失败则 `revertActiveSessions` 回滚。

**为什么分这么多步**：APEX 更新横跨「安装 → 重启 → 激活」三个阶段，任何一步失败都要能恢复到旧版本；分步协议让上层（PackageInstaller/UpdateEngine）能在每个阶段做检查与回滚。

### 2.3 知识点三：PKMS 的 ApexManager 是查询门面

```java
// frameworks/base/services/core/java/com/android/server/pm/ApexManager.java 行 84-212（实测，节选）
public abstract class ApexManager {
    abstract void scanApexPackagesTraced(PackageParser2 packageParser, ...); // 行 164
    abstract List<PackageInfo> getActivePackages();                          // 行 188
    abstract boolean isApexPackage(String packageName);                      // 行 212
    public abstract String getApexModuleNameForPackageName(String apexPackageName); // 行 354
}
```

**描述**：`ApexManager` 是 PKMS 与 `apexservice` 之间的门面。它不解析 APEX 镜像，只把 `apexd` 的结果转成 PKMS 能用的 `PackageInfo`/模块名。`ApexManagerImpl`（`:467`）通过 `waitForApexService()` 拿 `IApexService`，再调 `getActivePackages` / `getAllPackages`。

**为什么抽象成类**：不同产品可能有不同的 APEX 实现（如无 APEX 的设备）；抽象类让 PKMS 可以在不支持 APEX 的平台上走空实现，不把 `apexd` 写死进 PKMS。

### 2.4 知识点四：APEX 内 APK 的扫描标志

```java
// frameworks/base/services/core/java/com/android/server/pm/InitAppsHelper.java 行 155-178（实测，节选）
private List<ScanPartition> getApexScanPartitions() {
    // ... 把激活 APEX 的目录映射成 ScanPartition
    int flags = SCAN_AS_APK_IN_APEX;   // 行 175
    // ...
}
```

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java 行 395（实测）
public static final int SCAN_AS_APK_IN_APEX = 1 << 23;
```

**描述**：`InitAppsHelper.initSystemApps` 先 `mApexManager.scanApexPackagesTraced`（`InitAppsHelper.java:194`），再把激活 APEX 的目录交给 `scanDirTracedLI`，扫描标志带 `SCAN_AS_APK_IN_APEX`。这个标志决定：

- 包被视为系统包（不能普通卸载）；
- dexopt 策略、数据目录、权限按系统包处理；
- `ApplicationInfo` 的来源标记为 APEX。

**为什么单独标志**：同样是 `/system` 下的 APK，APEX 内 APK 的更新由 APEX 控制，不能走普通系统 App 更新路径；标志让 PKMS 在安装/卸载/权限判断时能区分。

### 2.5 知识点五：APEX 的更新、激活与回滚

```mermaid
sequenceDiagram
    participant INST as 安装器
    participant PS as PackageInstallerSession
    participant AS as apexservice
    participant APEXD as apexd
    participant BOOT as 重启激活
    INST->>PS: 写入 APEX 文件
    PS->>AS: submitStagedSession
    AS->>APEXD: 校验签名 版本 空间
    APEXD-->>AS: ApexInfoList
    PS->>AS: markStagedSessionReady
    BOOT->>APEXD: 开机扫描 staged
    APEXD->>APEXD: 挂载并激活
    APEXD-->>BOOT: 成功或失败
    BOOT->>AS: markStagedSessionSuccessful
    Note over APEXD: 失败则 revertActiveSessions 回滚
```

**描述**：APEX 更新不是「写完就生效」，而是「写 staged → 重启激活 → 标记成功」。失败回滚依赖 `apexd` 保留旧版本；如果新版本激活失败，`apexd` 回退到上一激活版本。

**命令验证**：

```bash
adb shell cmd apexservice getActivePackages
adb shell cmd apexservice getAllPackages
adb shell cmd apexservice getStagedSessionInfo <sessionId>
adb shell dumpsys apexservice
```

### 2.6 知识点六：APEX 常见失败与排查

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| APEX 更新后版本没变 | staged session 未成功/未重启 | `cmd apexservice getStagedSessionInfo` | 重新提交并重启 |
| 开机卡在 APEX 激活 | 新 APEX 签名/版本/空间问题 | `logcat -b all | grep -i apex`；`dmesg` | 回滚/恢复旧版本 |
| APEX 内 APK 不生效 | APEX 未激活或 APK 未扫描 | `cmd apexservice getActivePackages`；`pm list packages -f` | 确认激活与扫描 |
| `INSTALL_FAILED_*` 与 APEX 相关 | 签名不匹配/版本降级 | `logcat -s PackageManager ApexManager` | 用匹配签名/版本重打 |
| 空间不足 | `/data/apex` 预留不足 | `df -h /data` | 清理/扩容 |

### 2.7 知识点七：APEX 的分区、命名空间与空间约束

APEX 的搜索路径不是单一目录，`apexd` 会按优先级扫描：

| 路径 | 来源 | 特点 |
|---|---|---|
| `/system/apex` | system 分区 | 出厂预置，只读 |
| `/product/apex` | product 分区 | 产品定制 |
| `/vendor/apex` | vendor 分区 | 厂商组件 |
| `/system_ext/apex` | system_ext 分区 | 平台扩展 |
| `/data/apex/active` | data 分区 | 更新后的激活版本 |

`apexd.rc` 里还能看到 bootstrap 与 snapshotde 两个变体（`system/apex/apexd/apexd.rc:1/10/17`）：bootstrap 在极早期挂载最小 APEX 集合，snapshotde 负责快照。普通 APEX 在正常开机阶段激活。

**空间约束**：APEX 更新要在 `/data` 留出「新旧两份」的空间；如果空间不足，`submitStagedSession` 就会失败，而不是等到重启才报错。排查时先看 `df -h /data`，再看 `logcat -s apexd`。

**为什么分区顺序重要**：同名 APEX 在 `/data/apex/active` 有更新版本时，`apexd` 优先激活 data 版本；没有更新才回退到分区预置版本。这解释了「为什么改了 `/system/apex` 里的 APEX 却没生效」——data 里可能还有旧/新激活版本。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant INIT as init
    participant APEXD as apexd
    participant AS as apexservice
    participant PKMS as PackageManagerService
    participant AM as ApexManager
    participant INIT2 as InitAppsHelper
    INIT->>APEXD: 启动 apexd
    APEXD->>APEXD: 扫描 校验 挂载
    APEXD->>AS: 发布激活列表
    PKMS->>AM: 初始化
    AM->>AS: getActivePackages
    AS-->>AM: ApexInfo 列表
    PKMS->>INIT2: initSystemApps
    INIT2->>AM: getApksInApex
    INIT2->>INIT2: scanDirTracedLI 带 SCAN_AS_APK_IN_APEX
    INIT2-->>PKMS: 包表与组件索引
```

**评述**：APEX 的时序是「先 native 后 Java」；PKMS 启动时 APEX 已经挂载好，所以 PKMS 看到的是「激活后的结果」。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. APEX 和 APK 有什么区别？
**常考厂商**：华为 / 小米 / OPPO
**考点**：容器与更新模型
**答案**：
- APK 是应用包，走 PackageInstaller；APEX 是系统组件容器，走 `apexd` + staged session。
- APEX 是只读镜像（ext4/erofs），可包含 so/jar/APK/配置；APK 是 ZIP。
- APEX 更新跨重启激活，失败可回滚；APK 更新运行期生效。
- **加分项**：APEX 内 APK 仍由 PKMS 扫描，带 `SCAN_AS_APK_IN_APEX`（`PackageManagerService.java:395`）。

### Q2. APEX 更新为什么要重启？
**常考厂商**：Google / 字节
**考点**：激活时机
**答案**：
- APEX 是挂载的只读镜像，不能运行期替换已映射的 so/jar。
- `apexd` 在开机阶段扫描 staged APEX、校验、挂载；`IApexService` 的 `submitStagedSession`/`markStagedSessionReady`/`markStagedSessionSuccessful`（`IApexService.aidl:26-28`）是跨重启协议。
- **加分项**：失败用 `revertActiveSessions`（`:37`）回滚。

### Q3. PKMS 怎么知道 APEX 里有哪些 APK？
**常考厂商**：OPPO / vivo
**考点**：ApexManager
**答案**：
- PKMS 通过 `ApexManager` 查询 `apexservice`：`ApexManager.java:84` 抽象类，`getActivePackages` 188、`isApexPackage` 212、`getApksInApex` 984、`getApexModuleNameForPackageName` 354/998。
- `InitAppsHelper.initSystemApps` 先 `scanApexPackagesTraced`（`InitAppsHelper.java:194`），再把 APEX 目录交给 `scanDirTracedLI`。
- **加分项**：APEX 本身不是 PackageSetting，只有里面的 APK 才进包表。

### Q4. `SCAN_AS_APK_IN_APEX` 有什么用？
**常考厂商**：小米 / 荣耀
**考点**：扫描标志
**答案**：
- 标志定义在 `PackageManagerService.java:395`，`InitAppsHelper.getApexScanPartitions`（`:155-178`）给 APEX 内 APK 打上。
- 作用：按系统包处理（不可普通卸载）、走 APEX 的更新路径、dexopt/数据目录策略不同。
- **加分项**：同名 APK 在 `/system/app` 与 APEX 内，身份不同。

### Q5. APEX 激活失败会怎样？
**常考厂商**：华为 / 比亚迪
**考点**：回滚
**答案**：
- `apexd` 保留上一激活版本；新版本校验/挂载失败时回退，避免系统组件缺失。
- `IApexService.revertActiveSessions`（`:37`）是显式回滚入口；`abortStagedSession`（`:36`）用于未激活的 session。
- **加分项**：回滚也可能失败（如空间不足/签名损坏），需要 recovery 兜底。

### Q6. APEX 的签名和 APK 签名是什么关系？
**常考厂商**：Google / 三星
**考点**：信任链
**答案**：
- APEX 由平台密钥签名，`apexd` 校验；APEX 内 APK 还有自己的 APK 签名，由 PKMS 校验。
- 两层信任独立：APEX 签名保证容器来源，APK 签名保证包内容与升级者。
- **加分项**：系统 APEX 通常用 platform key；Mainline APEX 用 Google key。

### Q7. 为什么不能 `pm uninstall` 一个 APEX 内的 APK？
**常考厂商**：OPPO / vivo
**考点**：系统包模型
**答案**：
- APEX 内 APK 带 `SCAN_AS_APK_IN_APEX`，被视为系统包；卸载系统包受 `DELETE_SYSTEM_APP` 等限制。
- 即使卸载，APEX 镜像仍在，重启扫描后可能恢复。
- **加分项**：要移除只能改 APEX 内容/版本，走 APEX 更新。

### Q8. 怎么排查「APEX 更新后 App 没变化」？
**常考厂商**：字节 / 美团
**考点**：现场排障
**答案**：
1. `adb shell cmd apexservice getActivePackages` 看激活版本；
2. `adb shell cmd apexservice getStagedSessionInfo <id>` 看 staged 状态；
3. `adb shell dumpsys package <包名>` 看 APK 路径/版本；
4. `logcat -b all | grep -i apex` 看激活失败原因。
- **加分项**：确认是否真的重启，以及 `/data/apex/active` 是否有新版本。

### Q9. APEX 与 Mainline 的关系？
**常考厂商**：Google / 荣耀
**考点**：模块化
**答案**：
- Mainline 是 Google 用 APEX 交付的系统模块集合（runtime/art/conscrypt/tethering 等）。
- APEX 是格式/机制，Mainline 是产品化落地；不是所有 APEX 都是 Mainline。
- **加分项**：Mainline 更新依赖 Google 签名与 staged session。

### Q10. APEX 会不会影响开机时间？
**常考厂商**：小米 / 车厂
**考点**：性能
**答案**：
- 会。`apexd` 在开机早期扫描/校验/挂载 APEX；APEX 数量多、镜像大、dm-verity 校验都会增加时间。
- 优化方向：减少预置 APEX、压缩、并行校验、缓存；用 `logcat`/`perfetto` 看 `apexd` 阶段。
- **加分项**：APEX 激活失败还会触发回滚，进一步拉长开机。

---

## 5. 新手阅读指引

#### 第 1 步：先分清 APEX 与 APK
- **读什么**：本文 1.1 对比表、1.4 关系图。
- **为什么读**：混淆两者会导致「为什么卸载不掉」「为什么更新要重启」。
- **答案要点**：APEX 是容器/镜像，APK 是应用包；APEX 更新跨重启。
- **自测问题**：APEX 内 APK 的 `PackageSetting` 是谁创建的？

#### 第 2 步：读 apexd 启动
- **读什么**：`system/apex/apexd/apexd_main.cpp:99`、`apexservice.cpp:1077`、`apexd.rc`。
- **为什么读**：理解 APEX 在开机早期就完成挂载。
- **答案要点**：独立 native 服务，服务名 `apexservice`。
- **自测问题**：为什么 APEX 不在 PKMS 里挂载？

#### 第 3 步：读 ApexManager
- **读什么**：`ApexManager.java:84/164/188/212/354/467/984/998/1316/1343`。
- **为什么读**：PKMS 与 APEX 的唯一接口。
- **答案要点**：查询激活列表、APEX 内 APK、模块名；不解析镜像。
- **自测问题**：`getActivePackages` 与 `getAllPackages` 有什么区别？

#### 第 4 步：读 APEX 内 APK 扫描
- **读什么**：`InitAppsHelper.java:155-178/194`、`PackageManagerService.java:395`。
- **为什么读**：解释 APEX 内 APK 为什么是系统包。
- **答案要点**：`SCAN_AS_APK_IN_APEX`。
- **自测问题**：APEX 内 APK 能被普通 `pm uninstall` 吗？

#### 动手验证
```bash
adb shell cmd apexservice getActivePackages
adb shell cmd apexservice getAllPackages
adb shell dumpsys apexservice
adb shell pm list packages -f | grep apex
adb logcat -b all -s apexd ApexManager PackageManager
```

---

## 6. 边界说明

**深入分析**：
- APEX 的容器模型、apexd 启动、staged session 协议、ApexManager 查询、APEX 内 APK 扫描标志。

**简要说明**：
- APEX 镜像的 ext4/erofs 布局、dm-verity 块层实现只讲作用，不展开内核。
- Mainline 的具体模块清单随 Google 版本变化，本文不逐一列举。
- 厂商自定义 APEX（如车厂私有模块）只讲接入点，不猜测实现。

**明确不做**：
- 不把 APEX 当成「另一种 APK」。
- 不声称所有设备都支持 APEX；`ApexManager.isApexPackage` 与 `apexservice` 是否存在要运行时确认。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["APEX 与 Mainline"]
    SELF --> APEXD["apexd 与 apexservice"]
    SELF --> PKMS["PackageManagerService"]
    SELF --> AM["ApexManager"]
    SELF --> INIT["InitAppsHelper"]
    SELF --> PI["PackageInstaller 与 UpdateEngine"]
    SELF --> VERITY["dm-verity 与 fs-verity"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| apexd/apexservice | 扫描、校验、挂载、激活 | `apexd_main.cpp:99`、`apexservice.cpp:1077` | APEX 生命周期 |
| PKMS | 查询激活 APEX、扫描 APK | `ApexManager.java:84` | 包表与组件索引 |
| InitAppsHelper | APEX 目录映射、扫描标志 | `InitAppsHelper.java:155/194` | 开机扫描 |
| PackageInstaller/UpdateEngine | staged session | `IApexService.aidl:26-28` | APEX 更新 |
| dm-verity/fs-verity | 只读完整性 | 内核/`fsverity` | 运行期防篡改 |

**逐模块业务说明**：
- **apexd**：只负责 APEX 的「容器级」操作，不理解 APK 的组件/权限。
- **PKMS**：只负责 APEX 内 APK 的「包级」操作，不理解镜像格式。
- **PackageInstaller/UpdateEngine**：负责把 APEX 送进 staged 目录并驱动 session；不直接挂载。
- **dm-verity/fs-verity**：保证镜像块未被篡改；与 APEX 签名互补。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 APEX 当 APK**：APEX 是只读镜像，更新要重启；不能 `pm install` 一个 `.apex`。
2. **以为 `pm uninstall` 能删 APEX 内 APK**：它是系统包，卸载受限且可能重启恢复。
3. **把 `apexservice` 写成 `apex`**：服务名是 `apexservice`，命令是 `cmd apexservice`。
4. **忽略 staged session 状态**：没 `markStagedSessionSuccessful` 不代表更新完成。
5. **APEX 更新后不重启就断言失败**：激活在开机阶段。

### 8.2 调试入口

```bash
adb shell cmd apexservice help
adb shell cmd apexservice getActivePackages
adb shell cmd apexservice getStagedSessionInfo <id>
adb shell dumpsys apexservice
adb logcat -b all -s apexd ApexManager PackageManager
```

### 8.3 版本差异

- Android 10 引入 APEX；Android 11+ 扩展 staged session/回滚；Android 13 的 `IApexService` 已含 `revertActiveSessions`、CE/DE 快照接口。
- 不同厂商可能裁剪 APEX 支持；以 `apexservice` 是否存在为准。

### 8.4 面试陷阱

- **陷阱**：「APEX 就是压缩的 APK」——不是，挂载模型/更新模型/签名都不同。
- **陷阱**：「APEX 更新失败会自动恢复」——有回滚，但回滚也可能失败，需要 recovery。
- **高分思路**：先讲「容器 vs 应用」，再讲「apexd vs PKMS」的职责边界，最后讲 staged session 与回滚。

### 8.5 与其他专题的衔接

- 安装链路见 `02_install`。
- 扫描与 APEX 预处理见 `03_scan`。
- 签名见 `08_signature`。
- 增量/暂存安装见 `16_incremental_staged`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
