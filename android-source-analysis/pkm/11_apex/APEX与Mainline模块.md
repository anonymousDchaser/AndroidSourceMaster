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

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | APK 是应用包、走 PackageInstaller；系统里有一批自带组件不能普通卸载；整包系统升级要重启 | 不看本文能说出「为什么普通 `pm uninstall` 删不掉系统组件」 | 答不出先补 1.1 的 APK/APEX 对比表 |
| 最近发展区（借力可学会） | APEX 是只读镜像容器；apexd 开机扫描/校验/挂载；staged session 跨重启协议；`ApexManager` 查询门面；`SCAN_AS_APK_IN_APEX` 扫描标志；分区优先级与回滚 | 借助 2.1-2.7 的代码锚点与 3 节时序图，能口述「apexd 管容器、PKMS 管包」的分工和一次更新的五步 | 先看 2.1/2.2/2.3/2.4 → 合上文档复述链路 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | APEX 镜像的 ext4/erofs 布局、dm-verity 块层实现、Mainline 具体模块清单、厂商私有 APEX 实现 | 知道它们属内核/Google 模块体系与厂商边界即可，不要求能改 | 读第 6 章边界说明；后续看 `03_scan`、`08_signature`、`16_incremental_staged` |

**先行组织者（读前 30 秒）**：把 APEX 想成一台「带封条的整箱系统设备」——验收员 `apexd` 在开机时验封条（签名）、看型号（版本）、放上台面（挂载只读镜像）；PKMS 不拆箱，只把箱里那本说明书（APK）登记进包表并盖「箱内系统件」章（`SCAN_AS_APK_IN_APEX`）。换设备不能现场热拆，要走「预约送货（staged）→ 关门重启（激活）→ 签字确认（成功）」，坏了还能验回旧箱子。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `IApexService.aidl` 行 26-28 的 `submitStagedSession` / `markStagedSessionReady` / `markStagedSessionSuccessful`，以及行 37 的 `revertActiveSessions`。
2. `ApexManager.java` 行 84 抽象类、行 188 `getActivePackages`、行 212 `isApexPackage`，实现类 `ApexManagerImpl` 行 467。
3. `InitAppsHelper.java` 行 175 的 `SCAN_AS_APK_IN_APEX` 与 `PackageManagerService.java` 行 395 的 `1 << 23`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 dm-verity、staged session、AIDL 这些词，把「为什么系统组件能单独升级」和「为什么升级要重启」讲明白。

**我的 30 秒人话版**：
> 手机里有几样系统零件（比如运行环境、加密库），以前只能跟着整包系统一起升级。现在把它们各自装进一个带封条的只读箱子，开机时有个验收员先检查封条、再把箱子打开挂到系统里用；升级时先预约把新箱子送到仓库，等下一次开机验收员换上新箱子，要是新箱子有问题就换回旧箱子。管 App 的 PKMS 不碰箱子里面，只把箱子里附带的 App 说明书登记成「系统自带的 App」，所以普通用户卸不掉。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「箱子」和里面 APK 谁进包表 | 1.4 评述、Q3、2.3 | APEX 本身不是 `PackageSetting`，只有它里面的 APK 进 PKMS 包表 |
| 为什么升级一定要重启 | 1.2 第 3 点、2.5、Q2 | 只读镜像已挂载，不能运行期热替换，必须 staged 后开机由 apexd 激活 |
| 新箱子坏了怎么退回旧箱子 | `IApexService.revertActiveSessions` 行 37、`abortStagedSession` 行 36、Q5 | 未激活用 abort，已激活失败靠 apexd 回退上一版本 |
| 命令为什么敲不出来 | 2.1、8.2 | 服务名是 `apexservice`，命令是 `cmd apexservice ...`，不是 `cmd apex` |

**本轮过关标准**：合上文档，能用「带封条的箱子 + 验收员 + 预约送货」讲清容器与应用的差别，并说出为什么升级跨重启、为什么普通卸载删不掉。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 PKMS 不直接解析 APEX 镜像，非要抽一个 `ApexManager` 抽象类？
   - **答**：PKMS 只查询「哪些 APEX 激活了、里面有哪些 APK」，不解析镜像格式；抽象类让不支持 APEX 的平台走空实现，不把 `apexd` 写死进 PKMS。
   - **源码证据**：2.3 行 135-146、1.2 第 5 点（`ApexManager.java` 行 84/467 与 `waitForApexService()`）。
2. **追问**：APEX 里的 APK 为什么不能被 `pm uninstall`？
   - **答**：`InitAppsHelper.getApexScanPartitions` 行 175 给它打上 `SCAN_AS_APK_IN_APEX`（定义在 `PackageManagerService.java` 行 395，值 `1 << 23`），按系统包处理；即使卸载，镜像仍在，重启扫描后可能恢复。
   - **源码证据**：2.4 行 150-170、Q7。
3. **追问**：为什么改了 `/system/apex` 里的 APEX 却没生效？
   - **答**：`apexd` 按优先级扫描多分区，`/data/apex/active` 中的更新版本优先于分区预置版本；先看激活版本再怀疑文件。
   - **源码证据**：2.7 的分区表与「为什么分区顺序重要」段落、2.6 表。
4. **追问**：空间不足时是重启才发现失败吗？
   - **答**：不是。更新要在 `/data` 留出新旧两份空间，空间不足时 `submitStagedSession` 就失败，不用等重启；排查顺序是先 `df -h /data` 再 `logcat -s apexd`。
   - **源码证据**：2.7「空间约束」段落、2.6 表。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「APEX 就是压缩的 APK，可以 `pm install`」→ 错。它是只读镜像 + staged session 更新，既不能按 APK 安装，命令名也不是 `cmd apex`（8.1、8.4）。
- **反例 2**：「APEX 更新失败一定会自动恢复」→ 错。有 `revertActiveSessions` 回滚，但回滚本身也可能失败，需要 recovery 兜底（Q5、8.4）。
- **反例 3**：「没调 `markStagedSessionSuccessful` 也算升级完成 / 没重启就能断言 Update 失败」→ 错。协议最后一步与重启激活都不能省，激活发生在开机阶段（2.2、8.1 第 4/5 点）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 把服务名说成 `cmd apex`，或说不出 `apexservice` 在哪注册 → 回看 2.1、8.1。
2. 说 APEX 本身也会在 `packages.xml` 里有 `PackageSetting` → 回看 1.4、Q3。
3. 说不出 staged session 的步骤或回滚入口名 → 回看 2.2、Q2、Q5。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一框架迁移到暂存安装等场景。

**三句话压缩版**：
1. **是什么**：APEX 是可更新的只读系统组件镜像容器；`apexd` 管容器生命周期，PKMS 只通过 `ApexManager` 管里面 APK 的包级登记。
2. **怎么走**：开机 init 启动 `apexd`（`apexd_main.cpp` 行 99-110）扫描校验挂载 → 发布 `apexservice`（`apexservice.cpp` 行 1077）→ `ApexManager` 行 188 查 `getActivePackages` → `InitAppsHelper` 行 175/194 带 `SCAN_AS_APK_IN_APEX` 扫描；更新走 `IApexService` 行 26-28 三步加重启，失败走行 37 回滚。
3. **为什么/边界**：只读挂载防运行期篡改、跨重启激活换回滚安全、APEX 与 APK 两层签名独立；镜像布局与 dm-verity 实现、Mainline 模块清单属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左「更新入口」PackageInstaller/UpdateEngine → 中上 `apexservice`：`submitStagedSession 26` → `markStagedSessionReady 27` → 重启 → `markStagedSessionSuccessful 28`，失败分支画到 `revertActiveSessions 37`；中下 `apexd`：扫描 `/system/apex`→`/data/apex/active`（后者优先）→ 右侧 `ApexManager 84/188` → `InitAppsHelper 175/194` → `PackageSetting`；在 apexd 与 ApexManager 之间画竖线标「职责边界：容器 vs 包」。

**迁移题（换场景仍用同一框架）**：
- 问题：本节的 APEX staged session 与 `16_incremental_staged` 讲的 APK 暂存/增量安装都用了 staged 这个词，两者的「先准备、重启生效、失败回滚」模式如何对应到各自接口？
- 参考思路：同——都是「写入暂存 → 标记就绪 → 重启/激活 → 确认或回滚」的状态机；不同——本节可确认的接口是 `IApexService.aidl` 行 26-28/36/37，APK 侧是另一套安装会话接口，不能把两个 aidl 混成同一个。
- **参考思路的正确性提示**：APK 暂存安装的具体接口名本文未给出，答题时只给「同名不同实现」的机制描述，细节回看 `16_incremental_staged`。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档画出「init→apexd→apexservice→ApexManager→InitAppsHelper→PackageSetting」并标出行 99-110 / 1077 / 188 / 175 / 395。
2. 解释 `SCAN_AS_APK_IN_APEX` 的三条效果（2.4），并说明为什么不能 `pm uninstall`。
3. 给定「APEX 更新后 App 没变化」，按 2.6/8.2 写出排查命令与顺序（`getActivePackages`、`getStagedSessionInfo`、`dumpsys apexservice`、`logcat`）。

**回到原文补课路径**：
- 容器 vs 应用：回看 1.1、1.4、Q1。
- apexd 与分区：回看 2.1、2.7；staged 协议与回滚：回看 2.2、2.5、Q2、Q5。
- PKMS 侧查询与扫描：回看 2.3、2.4、Q3、Q4。
- 排障与调试：回看 2.6、8.2；衔接 `03_scan`、`08_signature`、`16_incremental_staged`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
