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

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | App 有资源（字符串/图片/颜色）；主题切换会让界面换颜色；系统 App 不方便为了换皮肤重新编译 | 不看本文能说出「为什么要在不改目标 APK 的前提下换资源」 | 答不出先补 1.2 的 6 个设计要点 |
| 最近发展区（借力可学会） | overlay APK 的 `<overlay targetPackage=...>` 与 `overlayable`；静态/动态 overlay 区别；PKMS 先扫 overlay 再扫 app；`OverlayInfo` 数据模型；OMS 按用户启用/优先级；`idmap` 生成与失败；`/data/system/overlays.xml` 持久化 | 借助 2.1-2.8 的代码锚点与 3 节时序图，能说清「装了 → 启用 → idmap → AssetManager 命中」四段各归谁 | 先看 2.1/2.2/2.3/2.4 → 合上文档复述四段链路 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | `idmap2` 二进制格式与 native 实现、AssetManager 资源解析实现、主题商店/动态下发产品逻辑、fabricated overlay 的生成实现细节 | 知道它们属 native/上层产品边界即可，不要求能改 | 读第 6 章边界说明；后续看 `03_scan`、`04_parse`、`18_debugging` |

**先行组织者（读前 30 秒）**：把系统界面想成一本「印好的说明书」——目标 App 的 APK 不能随便改字，于是另印一张「替换贴纸」(`overlay` APK)，上面写着「我要盖住第 3 页第 2 行」（`targetPackage` + `overlayable`）。装订工 PKMS 先把贴纸收进册子（扫描），管理员 OMS 决定「这张贴纸今天用不用、给哪个用户用、多张叠放谁压谁」，翻译员 `idmap` 把贴纸的编号对到原书编号，读者 AssetManager 翻书时看到编号就换上贴纸内容。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `InitAppsHelper.scanSystemDirs` 行 315-335（行 332-334 调 `scanDirTracedLI`）先扫 overlay 目录，再在 `InitAppsHelper.java` 行 208 调 `OverlayConfig.initializeSystemInstance` 行 231。
2. `OverlayManagerService` 行 229/308/334（`onStart` 读 `/data/system/overlays.xml`、`onStartUser` 重建用户状态）与 `OverlayManagerServiceImpl.setEnabled` 行 413 / `setEnabledExclusive` 行 440。
3. `IdmapManager.createIdmap` 行 80（行 95 调 `mIdmapDaemon.createIdmap`）与 `RemoveIdmap` 行 104/109：资源 ID 映射是生效的最后一公里。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 idmap、overlayable、OMS 这些词，把「为什么系统皮肤能换、又不会乱改原 App」讲明白。

**我的 30 秒人话版**：
> 系统里有些界面资源不能直接改原包，否则每换一套皮肤就得重编整个系统。于是另做一个小包当「替换贴纸」：它声明要盖哪个目标 App 的哪些允许被改的资源，自己不写代码只带资源。装的时候系统先收贴纸、再收普通 App；用不用、给哪个用户用、多个贴纸谁盖谁由「贴纸管理员」决定；真的想生效，还得有一个翻译表把贴纸的资源编号对到原 App 的编号。所以「贴纸装上了却没效果」通常不是没装，而是没对这个用户启用、或者翻译表没生成。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 贴纸和普通 App 是谁扫、什么时候扫 | 2.1 行 82-101、`InitAppsHelper.java` 行 315-334、`OverlayConfig.java` 行 231 | PKMS 在普通 app 之前先扫各分区 overlay 目录，并初始化系统默认启用策略 |
| 「用不用、给谁用」谁说了算 | 2.3、2.5、`OverlayManagerServiceImpl.java` 行 413/440 | 独立系统服务 OMS 管状态，按用户启用/禁用/互斥，持久化到 `/data/system/overlays.xml` |
| 「翻译表」是什么、没它会怎样 | 2.4、`IdmapManager.java` 行 80/95、Q4 | idmap 是 overlay 资源 ID 到目标资源 ID 的映射，由 idmap2 生成；失败则 overlay 不生效 |
| 贴纸为什么不能盖任意资源 | 1.2 第 4 点、Q9 | 目标包必须用 `overlayable` 声明允许覆盖的资源，idmap 会按 policy 检查 |

**本轮过关标准**：合上文档，能用「替换贴纸 + 贴纸管理员 + 翻译表」讲清 `overlay`、`OMS`、`idmap`、`AssetManager` 四者的分工。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 PKMS 要先把 overlay 扫进来，而不是等 OMS 需要时再扫？
   - **答**：`InitAppsHelper.scanSystemDirs` 行 315-334 在扫普通 app 之前遍历各分区 overlay 目录，随后 `initSystemApps` 调 `OverlayConfig.initializeSystemInstance`（`OverlayConfig.java` 行 231）；若 overlay 后扫，`OverlayConfig` 不知道有哪些 system overlay，默认启用策略就会漏。
   - **源码证据**：2.1 行 99-101、1.5、Q2。
2. **追问**：为什么总览状态要拆给 OMS，不做在 PKMS 里？
   - **答**：overlay 的启用/禁用是变化频繁、按用户的运行时策略；放在 PKMS 会让包锁与查询路径变重。PKMS 只提供包信息，OMS 独立服务负责状态、优先级与持久化（`OverlayManagerService.java` 行 159/262-263）。
   - **源码证据**：2.3 行 120-134、Q3、1.2 第 6 点。
3. **追问**：同一个 overlay 在 user 0 有主题、user 10 没有，是包坏了还是？怎么查？
   - **答**：状态是按用户存的；先 `cmd overlay list --user 10` 确认该用户状态，再看 `onStartUser` 行 334 是否重建、`overlays.xml` 是否按用户写入；`OverlayManagerShellCommand` 行 99/105/110/112/114/118/124 的子命令都支持 `--user`。
   - **源码证据**：2.8 行 215-230、2.6 故障表最后一行。
4. **追问**：`cmd overlay list` 里出现一个没有对应 APK 路径的 overlay，是包丢了吗？
   - **答**：不一定。先确认它是不是 fabricated overlay（`OverlayInfo` 的 `isFabricated`，构造函数 `OverlayInfo.java` 行 233/250），它仍走 OMS/idmap/AssetManager 链路，只是来源不是安装 APK。
   - **源码证据**：2.7 行 205-213。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「overlay 会替换目标 APK」→ 错。目标包不变，只是资源 ID 映射（8.4、Q1）。
- **反例 2**：「overlay 装了就生效」→ 错。动态 overlay 默认禁用，需 `cmd overlay enable`（1.4 表、Q6、8.1）。
- **反例 3**：「多个 overlay 一定叠加生效 / 优先级是唯一因素」→ 错。优先级（`OverlayInfo.priority` 行 203）与启用顺序共同决定，主题类常用 `setEnabledExclusive` 行 440 互斥（Q5）。
- **反例 4**：「直接改 `/data/system/overlays.xml` 就是量产方案」→ 错。量产应走 `OverlayConfig`/OMS API，直接改文件易被覆盖或损坏（8.1 第 5 点、Q10）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 把 PKMS 与 OMS 的职责说反（比如「PKMS 决定启用」）→ 回看 1.3 评述、2.1、2.3、Q3。
2. 说不出 `IdmapManager.createIdmap` 行 80 或 `idmap2` 的角色 → 回看 2.4、Q4。
3. 不知道状态存在 `/data/system/overlays.xml`、或忽略动态 overlay 默认禁用 → 回看 1.4、2.5、2.6、Q7、Q8。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一框架迁移到 per-user / fabricated overlay 排障。

**三句话压缩版**：
1. **是什么**：RRO 是用独立 overlay APK 的资源 ID 映射覆盖目标包资源，不改目标 APK，受 `overlayable` 约束。
2. **怎么走**：PKMS `InitAppsHelper.scanSystemDirs` 行 315-334 先扫 overlay + `OverlayConfig.initializeSystemInstance` 行 231 → OMS（`OverlayManagerService.java` 行 229/308/334）维护按用户的 `OverlayInfo` 与优先级 → `IdmapManager.createIdmap` 行 80/95 生成映射 → AssetManager 解析目标资源时命中 → 状态落 `/data/system/overlays.xml`。
3. **为什么/边界**：不改目标包、可独立升级回退、按产品/地区/用户切换，代价是 idmap 失败与优先级/用户状态问题；idmap2 实现与 AssetManager 内部属边界外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左上画 PKMS 扫描框 `scanSystemDirs 315` → 包表；右上画 overlay APK（写 `targetPackage`、`hasCode=false`、`overlayable`）；中间写 OMS `229/308/334`（按用户、priority 203、`setEnabled 413`、`setEnabledExclusive 440`），下方挂 `/data/system/overlays.xml`；OMS 向下箭头到 `IdmapManager 80/95` 再到 AssetManager；右下补一个框「fabricated（`isFabricated` 233/250）」，虚线接 OMS；底部写排障四连 `cmd overlay list` → `dump` → `dumpsys overlay` → `logcat -s OverlayManagerService idmap2`。

**迁移题（换场景仍用同一框架）**：
- 问题：主用户有主题、工作资料（user 10）没有，用本专题的四段链路如何分段定位？
- 参考思路：同——overlay 作为包只在 PKMS 扫一次，包存在性用 `pm list packages` 确认；不同——生效判断要按用户分段：先用 `cmd overlay list --user 10` 看状态，再看 `overlays.xml` 是否写有该用户、`onStartUser` 行 334 是否重建、idmap 是否对应用户生成（2.6、2.8）。
- **参考思路的正确性提示**：多用户切换的系统内部细节本文只给到 `onStartUser` 与 `--user` 参数，进一步流程回看 `09_update_multiuser`。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档画出「PKMS 扫描 315→OMS 229/308→IdmapManager 80→AssetManager」并标 `/data/system/overlays.xml` 与 `OverlayConfig` 231。
2. 解释 overlay 为什么不能覆盖任意资源，以及 `idmap` 生成失败的两类常见原因。
3. 给定「静态 overlay 预置后 `cmd overlay list` 显示 enabled 但界面没变」，按 2.6/2.7 写出「看 targetPackage → 看 overlayable → 看 idmap 日志 → 确认是否 fabricated 假象」的排查顺序。

**回到原文补课路径**：
- 模型与差异：回看 1.1、1.2、1.4、Q1、Q7。
- 扫描与默认策略：回看 2.1、1.5、Q2、Q10。
- OMS/idmap：回看 2.2、2.3、2.4、2.5、Q3、Q4、Q5。
- 排障与命令：回看 2.6、2.8、8.2；衔接 `03_scan`、`09_update_multiuser`、`18_debugging`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
