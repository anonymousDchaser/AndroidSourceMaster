# Overlay 与 RRO（功能 13）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/services/core/java/com/android/server/om/OverlayManagerService.java`、`OverlayManagerServiceImpl.java`、`IdmapManager.java`、`OverlayManagerShellCommand.java`、`frameworks/base/core/java/com/android/internal/content/om/OverlayConfig.java`、`frameworks/base/core/java/android/content/om/OverlayInfo.java`、`frameworks/base/services/core/java/com/android/server/pm/InitAppsHelper.java`。
> 一句话摘要：RRO（Runtime Resource Overlay）不是「换主题的 App」，而是**在不修改目标 APK 的前提下，用另一个 APK 覆盖它的资源**：overlay APK 声明 `targetPackage`，OMS 在 PKMS 扫描后建立 `OverlayInfo`，`idmap2` 把 overlay 的资源 ID 映射到目标，启用状态按用户持久化到 `/data/system/overlays.xml`；排查 RRO 问题，本质是查「目标包有没有被扫到、idmap 有没有生成、overlay 有没有对当前用户启用」。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

一个 overlay APK 的 AndroidManifest 关键片段：

```xml
<manifest package="com.example.overlay">
    <overlay
        android:targetPackage="com.android.systemui"
        android:priority="1"
        android:isStatic="false" />
    <application android:hasCode="false" />
</manifest>
```

| 概念 | 含义 |
|---|---|
| targetPackage | 被覆盖的目标包 |
| overlayable | 目标包里允许被覆盖的资源组/资源名 |
| idmap | overlay 资源 ID 到目标资源 ID 的映射文件 |
| static overlay | 预置在 `/system/overlay`、`/vendor/overlay` 等，默认随分区启用 |
| dynamic overlay | 安装在 `/data`，可通过 `cmd overlay` 动态启用/禁用 |
| OMS | OverlayManagerService，管理 overlay 的扫描、启用、优先级、持久化 |

overlay APK 通常 `hasCode=false`，只带资源；它不替换目标 APK，而是让 AssetManager 在解析目标资源时优先取 overlay 的值。

### 1.2 为什么（Why）——6 个设计要点

1. **不改目标包**：系统 App/框架资源不能随便改源码重编；RRO 用独立 APK 覆盖，升级/回退独立。
2. **按产品/地区定制**：同一套 system image，用不同 overlay 适配运营商、车厂、语言、主题。
3. **运行期可切换**：dynamic overlay 可以按用户启用/禁用，支持主题商店。
4. **资源级隔离**：只覆盖 `overlayable` 声明的资源，避免 overlay 任意篡改目标。
5. **优先级可编排**：多个 overlay 同时命中时按 priority/启用顺序决定谁生效（`OverlayInfo.priority` `OverlayInfo.java:203`）。
6. **持久化按用户**：启用状态写入 `/data/system/overlays.xml`（`OverlayManagerService.java:159/262-263`），重启后恢复。

### 1.3 怎么做（How）

一句话：**PKMS 先扫各分区 overlay 目录（`InitAppsHelper.scanSystemDirs` `:315-334`）→ 把 overlay 当作普通包注册 → OMS 读取 `OverlayInfo` 并生成/校验 idmap（`IdmapManager.createIdmap` `:80`）→ 按用户启用状态建立映射 → AssetManager 解析目标资源时命中 overlay → `cmd overlay` 动态调整**。

```mermaid
graph TD
    SCAN["PKMS 扫描 overlay 目录"]
    PKG["overlay 包注册"]
    OMS["OverlayManagerService"]
    IDMAP["IdmapManager 生成 idmap"]
    STATE["/data/system/overlays.xml"]
    AM["AssetManager 资源解析"]
    SCAN --> PKG --> OMS --> IDMAP --> AM
    OMS --> STATE
```

**评述**：PKMS 只负责「把 overlay 当包扫进来」，真正决定「是否生效」的是 OMS + idmap + 用户启用状态；所以「overlay 装了但没效果」不一定是 PKMS 的问题。

### 1.4 静态 overlay 与动态 overlay 的差异

| 维度 | 静态 overlay | 动态 overlay |
|---|---|---|
| 位置 | `/system/overlay`、`/vendor/overlay`、`/product/overlay` | `/data/app` 等 |
| 默认状态 | 由 `OverlayConfig` 决定 | 默认禁用，需显式启用 |
| 可变性 | 通常 immutable | mutable |
| 典型用途 | 产品/地区定制 | 主题、用户切换 |
| 调试 | `cmd overlay list` | `cmd overlay enable/disable` |

---

## 2. 核心代码剖析

### 2.1 知识点一：overlay 包的扫描顺序

```java
// frameworks/base/services/core/java/com/android/server/pm/InitAppsHelper.java 行 315-335（实测，节选）
private void scanSystemDirs(PackageParser2 packageParser, ExecutorService executorService) {
    File frameworkDir = new File(Environment.getRootDirectory(), "framework");
    // 先扫所有分区的 overlay，再扫 app
    for (int i = mDirsToScanAsSystem.size() - 1; i >= 0; i--) {
        final ScanPartition partition = mDirsToScanAsSystem.get(i);
        if (partition.getOverlayFolder() == null) {
            continue;
        }
        scanDirTracedLI(partition.getOverlayFolder(), null,
                mSystemParseFlags, mSystemScanFlags | partition.scanFlag,
                packageParser, executorService);          // 行 332-334
    }
    // 再扫 framework/priv-app/app
}
```

**描述**：PKMS 在扫普通应用之前先扫每个分区的 `overlay` 目录，把 overlay APK 注册成包。顺序很重要：overlay 的目标包可能还没扫到，但 overlay 包本身要先进入包表，OMS 才能在后续建立映射。

**为什么先扫 overlay**：`OverlayConfig.initializeSystemInstance`（`OverlayConfig.java:231`）需要知道系统里有哪些 overlay 包与默认启用策略；如果 overlay 在 app 之后才扫，默认状态会漏。

### 2.2 知识点二：OverlayInfo 是 OMS 的数据模型

```java
// frameworks/base/core/java/android/content/om/OverlayInfo.java 行 161-259（实测，节选）
public final String targetPackageName;   // 行 161：目标包
public final String category;            // 行 175：主题分类
public final int priority;               // 行 203：优先级
// 行 259：priority 赋值
this.priority = priority;
```

**描述**：`OverlayInfo` 是 OMS 对「一个 overlay 对一个用户」的完整描述：包名、目标包、目标 overlayable、分类、路径、状态、用户、优先级、是否可变。OMS 的所有查询/启用/排序都围绕它。

**为什么按用户**：同一个 overlay 对 user 0 启用、对 user 10 禁用是合法状态；`OverlayInfo` 带 `userId`，持久化也按用户。

### 2.3 知识点三：OverlayManagerService 的启动与用户切换

```java
// frameworks/base/services/core/java/com/android/server/om/OverlayManagerService.java 行 229-344（实测，节选）
public final class OverlayManagerService extends SystemService {   // 行 229
    public void onStart() {                                       // 行 308
        // 注册 binder、读取 overlays.xml、初始化 user 0
    }
    private void onStartUser(int newUserId) {                     // 行 334
        // 为该用户重建 overlay 状态
    }
}
```

**描述**：OMS 是独立系统服务，启动时读 `/data/system/overlays.xml`，为 system user 建立状态；用户切换/新建用户时，`onStartUser` 重新计算该用户的 overlay 映射。

**为什么独立于 PKMS**：overlay 的启用/禁用是「运行时策略」，变化频繁且按用户；放在 PKMS 会让包锁与查询路径变重。PKMS 只提供包信息，OMS 负责策略。

### 2.4 知识点四：idmap 是资源 ID 的映射表

```java
// frameworks/base/services/core/java/com/android/server/om/IdmapManager.java 行 44-109（实测，节选）
final class IdmapManager {                                        // 行 44
    boolean createIdmap(AndroidPackage targetPackage, ...) {      // 行 80
        return mIdmapDaemon.createIdmap(targetPath, overlayBasePath,
                overlayName, policies, ...);                      // 行 95
    }
    boolean removeIdmap(OverlayInfo oi, int userId) {             // 行 104
        return mIdmapDaemon.removeIdmap(oi.baseCodePath, userId); // 行 109
    }
}
```

**描述**：idmap 把 overlay 里的资源 ID 映射到目标包的资源 ID。AssetManager 加载目标资源时，先查 idmap；命中就用 overlay 的值，否则用目标原值。`idmap2` 是 native 工具/daemon，OMS 通过 `IdmapDaemon` 调用。

**为什么会失败**：目标包资源 ID 变化、overlay 的 `targetPackage` 写错、overlayable 不匹配、签名/版本不兼容，都会导致 idmap 生成失败。

### 2.5 知识点五：启用、禁用与优先级

```java
// frameworks/base/services/core/java/com/android/server/om/OverlayManagerServiceImpl.java 行 395-440（实测，节选）
OverlayInfo getOverlayInfo(OverlayIdentifier packageName, int userId) { ... } // 行 395
List<OverlayInfo> getOverlayInfosForTarget(String targetPackageName, int userId) { ... } // 行 403
Set<PackageAndUser> setEnabled(OverlayIdentifier overlay, boolean enable, int userId) { ... } // 行 413
Optional<PackageAndUser> setEnabledExclusive(OverlayIdentifier overlay, ...) { ... } // 行 440
```

**描述**：`setEnabled` 切换单个 overlay；`setEnabledExclusive` 启用一个并禁用同目标的其他 overlay（主题互斥）。启用状态变化会触发 idmap 重建/AssetManager 刷新，并写入 `overlays.xml`。

**优先级规则**：多个 overlay 同时启用时，按 `priority` 与启用顺序决定；`setEnabledExclusive` 是避免「多个主题叠加」的常用手段。

### 2.6 知识点六：命令行与常见故障

```bash
adb shell cmd overlay list
adb shell cmd overlay enable <packageName>
adb shell cmd overlay disable <packageName>
adb shell cmd overlay enable-exclusive --category <category> <packageName>
adb shell cmd overlay dump <packageName>
adb shell dumpsys overlay
```

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| overlay 装了不生效 | 未对当前用户启用 | `cmd overlay list` 看 state | `cmd overlay enable` |
| 目标包找不到 | targetPackage 写错/目标未安装 | `pm list packages` | 修正 targetPackage |
| idmap 生成失败 | overlayable 不匹配/资源 ID 变化 | `logcat -s idmap2 OverlayManagerService` | 重新编译 overlay |
| 多个 overlay 冲突 | priority/启用顺序 | `cmd overlay dump` | `enable-exclusive` |
| 重启后状态丢失 | overlays.xml 未写/损坏 | `ls /data/system/overlays.xml` | 检查 OMS 日志/恢复备份 |
| 用户切换后失效 | 按用户状态未初始化 | `cmd overlay list --user <id>` | 检查 `onStartUser` |

### 1.5 OverlayConfig 的默认启用策略

静态 overlay 的「默认是否启用、优先级多少、是否可变」不是写死在 OMS 里，而是由 `OverlayConfig` 读取分区配置后生成：

```java
// frameworks/base/core/java/com/android/internal/content/om/OverlayConfig.java 行 231（实测）
public static OverlayConfig initializeSystemInstance(PackageProvider packageProvider) {
    Trace.traceBegin(Trace.TRACE_TAG_RRO, "OverlayConfig#initializeSystemInstance");
    // 读取 /system/etc/overlay 等配置，生成默认状态
}
```

**描述**：`PKMS` 扫描完系统目录后，`InitAppsHelper.initSystemApps` 调 `OverlayConfig.initializeSystemInstance`（`InitAppsHelper.java:208`），把「哪些系统 overlay 默认启用」交给 OMS。配置来源通常是各分区的 `overlay` 配置目录；不同厂商可追加自己的配置。

**为什么要有这一层**：如果默认状态写死在代码里，产品每换一个 overlay 就要改 OMS；配置化后，产品/地区可以在编译期决定默认主题与优先级。

### 2.7 知识点七：Fabricated RRO 与动态主题的边界

`OverlayInfo` 里有一个 `isFabricated` 字段（构造函数 `OverlayInfo.java:233/250`），表示这个 overlay 不是用户安装的 APK，而是系统服务在运行期「造」出来的 overlay 描述。它常用于：

- 系统主题/配色由 SystemUI 动态生成；
- 厂商在运行期按场景切换资源，而不预置大量 overlay APK；
- 测试/调试时临时注入 overlay。

**边界**：fabricated overlay 仍然要走 OMS 的 `OverlayInfo`/idmap/AssetManager 链路，不是绕过 RRO；它只是「包来源」不同。排查时如果 `cmd overlay list` 里看到一个没有对应 APK 路径的 overlay，先确认它是不是 fabricated，而不是误判为「包丢失」。

### 2.8 知识点八：per-user 状态与 `cmd overlay` 的用户参数

OMS 的启用状态是「按用户」的：同一个 overlay 对 user 0 启用、对 user 10 禁用是合法状态。`OverlayManagerShellCommand` 的绝大部分子命令都支持 `--user`（`OverlayManagerShellCommand.java:99/105/110/112/114/118/124`）：

```bash
adb shell cmd overlay list --user 0
adb shell cmd overlay list --user 10
adb shell cmd overlay enable --user 10 <package>
adb shell cmd overlay disable --user 10 <package>
adb shell cmd overlay set-priority --user 10 <package> highest
adb shell cmd overlay fabricate --user 0 --target android --target-name <overlayable>
```

**描述**：`--user` 让命令作用于指定用户；`set-priority` 调整 overlay 相对父 overlay 的优先级；`fabricate` 由系统服务动态造一个 overlay 描述（见 2.7）。

**排查含义**：如果「主用户有主题、工作资料没有」，先别怀疑 overlay 包损坏；用 `cmd overlay list --user 10` 确认该用户的状态，再看 `onStartUser` 是否执行、`overlays.xml` 是否按用户写入。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant PKMS as PackageManagerService
    participant OMS as OverlayManagerService
    participant IDM as IdmapManager
    participant AM as AssetManager
    participant USER as 用户或 cmd
    PKMS->>PKMS: 扫描 overlay 目录
    OMS->>PKMS: 查询 OverlayInfo
    OMS->>IDM: createIdmap
    IDM-->>OMS: idmap 路径
    USER->>OMS: enable overlay
    OMS->>OMS: 更新状态与优先级
    OMS->>AM: 刷新资源映射
    AM-->>USER: 目标资源命中 overlay
```

**评述**：overlay 的「安装」由 PKMS 完成，「生效」由 OMS/idmap/AssetManager 完成；排查要分段确认。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. RRO 是什么？和主题 App 有什么区别？
**常考厂商**：小米 / OPPO
**考点**：RRO 模型
**答案**：
- RRO 是用独立 overlay APK 覆盖目标包资源，不改目标 APK；主题 App 只是触发/管理 overlay。
- overlay APK 通常 `hasCode=false`，只带资源与 `<overlay targetPackage=...>`。
- **加分项**：只有 `overlayable` 声明的资源能被覆盖。

### Q2. overlay 包是什么时候被扫描的？
**常考厂商**：vivo / 荣耀
**考点**：扫描顺序
**答案**：
- PKMS `InitAppsHelper.scanSystemDirs`（`:315-334`）在普通 app 之前扫每个分区的 `overlay` 目录。
- `OverlayConfig.initializeSystemInstance`（`OverlayConfig.java:231`）读取默认启用策略。
- **加分项**：先扫 overlay 是为了让 OMS 在后续建立映射时能看到全部 overlay 包。

### Q3. OMS 和 PKMS 的职责边界？
**常考厂商**：字节 / 腾讯
**考点**：服务分层
**答案**：
- PKMS 负责「overlay 作为包」的扫描/安装/签名/包信息。
- OMS 负责「overlay 是否启用、优先级、按用户状态、idmap 生成与刷新」。
- **加分项**：OMS 是独立系统服务，状态持久化在 `/data/system/overlays.xml`（`OverlayManagerService.java:159/262-263`）。

### Q4. idmap 是什么？为什么需要它？
**常考厂商**：华为 / 三星
**考点**：资源映射
**答案**：
- idmap 是 overlay 资源 ID 到目标资源 ID 的映射文件，由 `idmap2` 生成。
- `IdmapManager.createIdmap`（`:80`）调用 `IdmapDaemon`；AssetManager 解析目标资源时查 idmap。
- **加分项**：没有 idmap，overlay 的资源无法被目标包正确引用。

### Q5. 多个 overlay 同时启用，谁生效？
**常考厂商**：OPPO / 车厂
**考点**：优先级
**答案**：
- 按 `OverlayInfo.priority`（`OverlayInfo.java:203`）与启用顺序决定。
- 主题类通常用 `setEnabledExclusive`（`OverlayManagerServiceImpl.java:440`）互斥。
- **加分项**：优先级不是唯一因素，资源匹配/用户状态也会影响。

### Q6. 为什么 overlay 装了却没效果？
**常考厂商**：小米 / 比亚迪
**考点**：排障
**答案**：
1. `cmd overlay list` 看是否 enabled；
2. 看 `targetPackage` 是否匹配；
3. `logcat -s idmap2 OverlayManagerService` 看 idmap 是否失败；
4. 看目标资源是否在 `overlayable` 中。
- **加分项**：动态 overlay 默认禁用，需要显式 enable。

### Q7. 静态 overlay 和动态 overlay 的区别？
**常考厂商**：vivo / 荣耀
**考点**：部署模型
**答案**：
- 静态：预置在 `/system/overlay` 等分区，默认状态由 `OverlayConfig` 决定，通常 immutable。
- 动态：安装在 `/data`，默认禁用，可 `cmd overlay enable/disable`，mutable。
- **加分项**：静态 overlay 适合产品定制，动态适合主题。

### Q8. overlay 状态存在哪里？重启会丢吗？
**常考厂商**：腾讯 / 阿里
**考点**：持久化
**答案**：
- `/data/system/overlays.xml`（`OverlayManagerService.java:262-263`），按用户记录启用状态/优先级。
- 正常重启会恢复；文件损坏/清 data 会丢。
- **加分项**：OMS 启动时读该文件，`onStartUser` 按用户重建。

### Q9. 为什么 overlay 要声明 overlayable？
**常考厂商**：华为 / 小米
**考点**：安全边界
**答案**：
- `overlayable` 限定目标包哪些资源允许被覆盖，防止恶意 overlay 篡改任意资源。
- idmap 生成时会检查 policy；不匹配则失败。
- **加分项**：系统资源通常按组声明 overlayable。

### Q10. 怎么给一个产品加默认启用的 overlay？
**常考厂商**：车厂 / Tier1
**考点**：定制
**答案**：
1. 把 overlay APK 预置到对应分区 `overlay` 目录；
2. 在 `OverlayConfig` 的配置（如 `/system/etc/overlay/...`）里声明默认启用/优先级；
3. 重新编译开机，`cmd overlay list` 验证。
- **加分项**：不要直接改 `/data/system/overlays.xml` 作为量产方案。

---

## 5. 新手阅读指引

#### 第 1 步：先分清 overlay 与目标包
- **读什么**：本文 1.1 表、1.4 对比表。
- **为什么读**：overlay 不是独立 App，理解 `targetPackage` 是关键。
- **答案要点**：overlay 只带资源；目标包不变。
- **自测问题**：overlay APK 需要 `hasCode=true` 吗？

#### 第 2 步：读扫描
- **读什么**：`InitAppsHelper.java:315-334`、`OverlayConfig.java:231`。
- **为什么读**：理解 overlay 何时进入包表。
- **答案要点**：先扫 overlay，再扫 app。
- **自测问题**：为什么 overlay 要先扫？

#### 第 3 步：读 OMS 与 idmap
- **读什么**：`OverlayManagerService.java:229/308/334`、`OverlayManagerServiceImpl.java:68/395/403/413/440`、`IdmapManager.java:44/80/104`。
- **为什么读**：理解「装了」到「生效」的链路。
- **答案要点**：OMS 管状态，idmap 管映射。
- **自测问题**：idmap 失败会怎样？

#### 第 4 步：动手
```bash
adb shell cmd overlay list
adb shell cmd overlay enable <package>
adb shell cmd overlay dump <package>
adb shell dumpsys overlay
adb logcat -s OverlayManagerService idmap2
```

---

## 6. 边界说明

**深入分析**：
- overlay 扫描、OverlayInfo、OMS 生命周期、idmap、启用/优先级/持久化、命令行排障。

**简要说明**：
- idmap2 的二进制格式与 native 实现只讲作用，不展开。
- AssetManager 的资源解析细节只讲「查 idmap」这一层。
- 主题商店/动态下发属于上层产品逻辑，不在 AOSP。

**明确不做**：
- 不把 overlay 当成「替换 APK」；目标包不会被覆盖。
- 不声称所有资源都能被 overlay；以 `overlayable` 为准。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Overlay 与 RRO"]
    SELF --> PKMS["PackageManagerService 扫描"]
    SELF --> OMS["OverlayManagerService"]
    SELF --> IDM["IdmapManager 与 idmap2"]
    SELF --> AM["AssetManager"]
    SELF --> SET["/data/system/overlays.xml"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| PKMS | overlay 包扫描/包信息 | `InitAppsHelper.java:315` | 包注册 |
| OMS | 启用/优先级/用户状态 | `OverlayManagerService.java:229` | overlay 策略 |
| IdmapManager | 资源 ID 映射 | `IdmapManager.java:44/80` | idmap 生成/删除 |
| AssetManager | 资源解析 | `AssetManager` | 命中 overlay |
| Settings | 持久化 | `/data/system/overlays.xml` | 状态恢复 |

**逐模块业务说明**：
- **PKMS**：只把 overlay 当包扫进来，不决定是否生效。
- **OMS**：决定「哪个 overlay 对哪个用户生效」；维护优先级与互斥。
- **IdmapManager/idmap2**：把 overlay 资源映射到目标；失败则 overlay 不可用。
- **AssetManager**：运行期解析目标资源时查 idmap。
- **Settings/overlays.xml**：保存启用状态，重启恢复。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 overlay 当独立 App**：它没有自己的 UI/代码，只覆盖目标资源。
2. **忘了 `targetPackage`**：写错目标包，idmap 必然失败。
3. **动态 overlay 默认禁用**：装了不等于启用。
4. **忽略 `overlayable`**：目标没声明的资源不能被覆盖。
5. **直接改 `overlays.xml`**：量产应通过 OverlayConfig/OMS API。

### 8.2 调试入口

```bash
adb shell cmd overlay list
adb shell cmd overlay dump <package>
adb shell dumpsys overlay
adb shell ls -l /data/system/overlays.xml
adb logcat -s OverlayManagerService idmap2 AssetManager
```

### 8.3 版本差异

- Android 8+ 强化 overlayable；Android 10+ 支持 fabricate/动态 overlay；Android 13 的 OMS 已支持按用户/分类/互斥启用。
- 不同厂商可能裁剪 OMS/overlay 目录；以 `cmd overlay` 是否存在为准。

### 8.4 面试陷阱

- **陷阱**：「overlay 会替换目标 APK」——不会，只是资源映射。
- **陷阱**：「装了 overlay 就生效」——动态 overlay 默认禁用。
- **高分思路**：按「扫描 → 状态 → idmap → AssetManager」四段讲，每段指出责任模块。

### 8.5 与其他专题的衔接

- 包扫描见 `03_scan`。
- 包解析见 `04_parse`。
- 权限/签名见 `06_permission`、`08_signature`。
- 安装/更新见 `02_install`、`09_update_multiuser`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
