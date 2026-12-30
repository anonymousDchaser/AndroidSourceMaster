# Split APK 与 App Bundle（功能 12）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/core/java/android/content/pm/parsing/ApkLiteParseUtils.java`、`frameworks/base/services/core/java/com/android/server/pm/pkg/parsing/ParsingPackageUtils.java`、`frameworks/base/core/java/android/content/pm/split/SplitDependencyLoader.java`、`frameworks/base/core/java/android/content/pm/PackageInstaller.java`、`frameworks/base/services/core/java/com/android/server/pm/PackageInstallerSession.java`、`frameworks/base/services/core/java/com/android/server/pm/InstallPackageHelper.java`。
> 一句话摘要：Split APK 不是「一个 APK 被拆成多个文件」这么简单——它是**一组必须原子安装的包**：base 提供代码与主清单，config split 提供 ABI/密度/语言资源，feature split 提供动态功能；安装器用 multi-package session 把一组 split 一起提交，PKMS 用 `parseClusterPackage` 合并、用 `SplitDependencyLoader` 校验依赖，任何一片缺失都会 `INSTALL_FAILED_MISSING_SPLIT`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

一个 split APK 集合通常长这样：

```text
base.apk                     // 代码、主 AndroidManifest、默认资源
split_config.arm64_v8a.apk   // ABI 资源
split_config.xxhdpi.apk      // 密度资源
split_config.zh.apk          // 语言资源
split_feature_chat.apk       // 动态功能模块（可选）
```

| 类型 | `splitName` 示例 | 内容 | 是否必需 |
|---|---|---|---|
| base | 无（`isSplit=false`） | 代码、主清单、默认资源 | 必需 |
| config ABI | `config.arm64_v8a` | native lib | 按设备 ABI |
| config density | `config.xxhdpi` | 图片资源 | 按屏幕密度 |
| config language | `config.zh` | 语言资源 | 按语言 |
| feature | `feature_chat` | 动态功能代码/资源 | 可选 |

关键字段：

- `PackageInfo.splitNames`（`PackageInfo.java:39`）：已安装的 split 名列表；
- `PackageLite.splitNames` / `usesSplitNames`（`ApkLiteParseUtils.java:265-283`）：解析阶段记录的 split 与依赖；
- `AndroidManifest.xml` 的 `split`、`configForSplit`、`uses-split` 属性。

### 1.2 为什么（Why）——6 个设计要点

1. **减小下载体积**：设备只装匹配 ABI/密度/语言的 config split，不必下发全量资源。
2. **动态功能**：feature split 可以按需下载/安装，不必把全部功能塞进 base。
3. **原子性**：一组 split 必须一起装、一起更新、一起卸载；少一片就可能崩溃或资源缺失。
4. **依赖可校验**：`uses-split` 声明依赖，`SplitDependencyLoader` 在加载时保证依赖先加载（`SplitDependencyLoader.java:61`）。
5. **安装会话复用**：multi-package session（`PackageInstaller.SessionParams.setMultiPackage` `:2228`）让一组 split 共享一个父会话，统一提交。
6. **失败可定位**：split 缺失/不匹配有明确错误码（`INSTALL_FAILED_MISSING_SPLIT` `PackageManager.java:1946`），便于安装器提示。

### 1.3 怎么做（How）

一句话：**bundletool 生成 split 集合 → 安装器创建 multi-package session → 每个 split 一个子会话写入 → 父会话 commit → `Parser` 用 `parseClusterPackage` 合并 base+split → `SplitDependencyLoader` 校验依赖 → `InstallPackageHelper` 原子提交 → `PackageSetting` 记录 split 列表**。

```mermaid
graph TD
    BUNDLE["App Bundle aab"]
    TOOL["bundletool 生成 split APK"]
    SESSION["multi-package session"]
    PARSE["parseClusterPackage 合并"]
    DEP["SplitDependencyLoader 校验"]
    COMMIT["InstallPackageHelper 提交"]
    PS["PackageSetting 与 splitNames"]
    BUNDLE --> TOOL --> SESSION --> PARSE --> DEP --> COMMIT --> PS
```

**评述**：split 的「拆分」发生在构建期（bundletool），「合并」发生在安装/加载期（PKMS）；运行期看到的是一个逻辑包，不是多个独立 App。

### 1.4 split 集合与依赖关系图

```mermaid
graph LR
    BASE["base.apk"]
    ABI["config.arm64_v8a"]
    DPI["config.xxhdpi"]
    LANG["config.zh"]
    FEAT["feature_chat"]
    BASE --> ABI
    BASE --> DPI
    BASE --> LANG
    BASE --> FEAT
```

**评述**：config split 依附 base；feature split 可以依赖 base 或其他 feature（`uses-split`）。依赖关系在安装时必须完整，否则加载期会缺类/缺资源。

---

## 2. 核心代码剖析

### 2.1 知识点一：split 集合的解析入口

```java
// frameworks/base/services/core/java/com/android/server/pm/pkg/parsing/ParsingPackageUtils.java 行 371-410（实测，节选）
public ParseResult<ParsingPackage> parsePackage(ParseInput input, File packageFile, int flags, ...) {
    if (packageFile.isDirectory()) {
        return parseClusterPackage(input, packageFile, frameworkSplits, flags); // 行 376/378
    }
    // ...
}

private ParseResult<ParsingPackage> parseClusterPackage(ParseInput input, File packageDir,
        List<File> frameworkSplits, int flags) {
    // 行 410：先按 lite 方式解析整个目录，拿到 base + split 列表
    final ParseResult<PackageLite> liteResult =
            ApkLiteParseUtils.parseClusterPackageLite(input, packageDir, frameworkSplits, flags);
    // ...
}
```

**描述**：当安装路径是一个目录（split 集合）时，`parsePackage` 走 `parseClusterPackage`，先 `parseClusterPackageLite` 扫描目录下所有 APK，识别 base 与 split，再逐个完整解析。单 APK 安装则走 `parseMonolithicPackage`。

**为什么先 lite 再 full**：lite 解析只读 AndroidManifest 的关键字段（包名、split 名、版本、依赖），速度快；确认集合结构后再对每个 APK 做完整解析，避免对不匹配的 split 做无用功。

### 2.2 知识点二：PackageLite 如何记录 split 与依赖

```java
// frameworks/base/core/java/android/content/pm/parsing/ApkLiteParseUtils.java 行 144-283（实测，节选）
public static ParseResult<PackageLite> parseClusterPackageLite(ParseInput input,
        File packageDir, List<File> frameworkSplits, int flags) {
    // 行 265：splitNames 记录目录中所有 split
    String[] splitNames = null;
    // 行 269：usesSplitNames 记录 uses-split 依赖
    String[] usesSplitNames = null;
    // 行 283：把 splitApks 的 key 转成数组
    splitNames = splitApks.keySet().toArray(splitNames);
    // ...
}
```

**描述**：`PackageLite` 是「安装前的轻量视图」：base 的包名/版本/签名位置、每个 split 的名字、每个 split 依赖谁。它不包含组件、权限、资源表，只够做「集合是否完整、是否匹配设备」的判断。

**为什么需要 `usesSplitNames`**：feature split 可以依赖另一个 feature；安装/加载时必须先满足依赖，否则会出现 `ClassNotFoundException` 或资源 ID 找不到。

### 2.3 知识点三：multi-package session 把一组 split 绑在一起

```java
// frameworks/base/core/java/android/content/pm/PackageInstaller.java 行 2228-2229（实测）
public void setMultiPackage() {
    this.isMultiPackage = true;
}
```

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageInstallerSession.java 行 1639-1650（实测，节选）
public void commit(@NonNull IntentSender statusReceiver, boolean forTransfer) {
    // ...
    if (isMultiPackage()) {          // 行 1649
        // 父会话：等待/收集子会话，再统一提交
    }
}
```

**描述**：安装器先创建一个 `isMultiPackage=true` 的父会话，再为每个 split 创建子会话（`parentSessionId` 指向父会话）。`commit` 时父会话检查所有子会话是否 ready，再统一 `streamValidateAndCommit`。

**为什么用父子会话**：split 必须原子安装；如果每个 split 独立提交，可能出现「base 装上了、config 没装上」的半成品。父会话是事务边界。

**`pm` 命令**：

```bash
# 创建 multi-package 会话（具体参数随版本略有差异）
adb shell pm install-create --multi-package -S <总大小>
# 写入每个 split 后，把子 session 加入父 session
adb shell pm install-add-session <父sessionId> <子sessionId...>
adb shell pm install-commit <父sessionId>
```

### 2.4 知识点四：SplitDependencyLoader 的依赖加载

```java
// frameworks/base/core/java/android/content/pm/split/SplitDependencyLoader.java 行 41-122（实测，节选）
public abstract class SplitDependencyLoader<E extends Exception> {
    protected void loadDependenciesForSplit(int splitIdx) throws E { // 行 61
        if (isSplitCached(splitIdx)) {                               // 行 63
            return;
        }
        // 递归加载 uses-split 依赖，再加载自身
    }
    protected abstract boolean isSplitCached(int splitIdx);          // 行 122
}
```

**描述**：这是「加载期」的依赖解析，不是安装期。当 `ClassLoader`/`AssetManager` 需要某个 split 时，先递归加载它 `uses-split` 的依赖，保证父 split 已就绪。

**为什么安装期不强制全部加载**：config split 可以按需加载（语言/密度），feature split 可以动态下载；安装期只保证「集合完整」，加载期再按依赖顺序装配。

### 2.5 知识点五：原子提交与 split 记录

```java
// frameworks/base/services/core/java/com/android/server/pm/InstallPackageHelper.java 行 935-1031（实测，节选）
private void installPackagesLI(List<InstallRequest> requests) {
    // 1. preparePackageLI 解析 base + split
    // 2. scanPackageTracedLI 合并 scan 结果
    // 3. reconcilePackages 检查冲突
    // 4. commitPackagesLocked 在 mLock 内提交
}
```

**描述**：split 集合在 `installPackagesLI` 中作为一个 `InstallRequest` 处理；`preparePackageLI` 解析目录，`reconcilePackages` 检查与现有包的冲突，`commitPackagesLocked` 一次性更新 `mPackages`/`Settings`/组件索引。

**结果**：`PackageSetting` 记录 base 与 split 的路径/签名/版本；`PackageInfo.splitNames` 暴露给 App；`ApplicationInfo.splitNames` 用于加载资源。

### 2.6 知识点六：split 安装失败码与定位

| 错误码 | 值 | 常见原因 | 排查 |
|---|---|---|---|
| `INSTALL_FAILED_INVALID_APK` | -2（`PackageManager.java:1701`） | APK 损坏、split 名非法 | `aapt dump badging`、校验文件 |
| `INSTALL_FAILED_DUPLICATE_PACKAGE` | -5（`:1729`） | 同名包已存在/共享 UID 冲突 | `pm list packages`、`dumpsys package` |
| `INSTALL_FAILED_MISSING_SPLIT` | -28（`:1946`） | 依赖的 split 未一起安装 | 检查 `uses-split` 与安装集合 |
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` | -7 | 签名不一致 | 对比签名 |
| `INSTALL_FAILED_VERSION_DOWNGRADE` | -25 | 版本降级 | `-d` 或升版本 |

**定位顺序**：

1. `adb shell pm list packages -f | grep <包名>` 看已装 split；
2. `adb shell dumpsys package <包名> | grep -A5 splits` 看 split 列表；
3. `adb logcat -s PackageManager InstallPackageHelper` 看失败码；
4. 用 `aapt dump badging <apk>` 看 `split`/`configForSplit`/`uses-split`。

### 2.7 知识点七：ABI、密度、语言的匹配

split 集合里，config split 的取舍由「设备配置」决定：

| 维度 | 匹配依据 | 不匹配的后果 |
|---|---|---|
| ABI | `Build.SUPPORTED_ABIS`、`ro.product.cpu.abilist` | native lib 找不到，`UnsatisfiedLinkError` |
| 密度 | `DisplayMetrics.densityDpi` | 图片资源回退到默认密度，可能模糊/占内存 |
| 语言 | 用户 locale 列表 | 语言资源缺失，回退默认语言 |

安装期 PKMS 会做 ABI 推导：`InstallPackageHelper.java:1515-1519` 调 `derivePackageAbi`，把 `derivedAbi` 应用到 `ParsingPackage`。密度/语言 split 通常由安装器（Play/厂商商店）按设备配置挑选，AOSP 只负责安装被提交的集合。

**为什么 ABI split 不能装错**：APK 里的 `lib/<abi>/libxxx.so` 是按 ABI 分目录的；装了不匹配的 split，运行期 `System.loadLibrary` 会直接失败。排查时用 `adb shell getprop ro.product.cpu.abilist` 与 `unzip -l <split.apk>` 对照。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant INST as 安装器
    participant PS as PackageInstallerService
    participant SESS as PackageInstallerSession
    participant IPH as InstallPackageHelper
    participant PARSE as ParsingPackageUtils
    INST->>PS: createSession 父会话 setMultiPackage
    INST->>PS: 每个 split 创建子会话
    INST->>SESS: 写入 split 文件
    INST->>SESS: commit 父会话
    SESS->>IPH: streamValidateAndCommit
    IPH->>PARSE: parseClusterPackage
    PARSE-->>IPH: base 与 split 列表
    IPH->>IPH: reconcile 与 commitPackagesLocked
    IPH-->>SESS: 成功或失败码
```

**评述**：split 的解析/提交都在 PKMS 内完成；安装器只负责「把文件写进会话」和「驱动父子会话」。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Split APK 有哪几种？
**常考厂商**：Google / 小米
**考点**：split 类型
**答案**：
- base、config（ABI/密度/语言）、feature。
- `PackageInfo.splitNames`（`PackageInfo.java:39`）记录已安装 split；`PackageLite.splitNames`/`usesSplitNames`（`ApkLiteParseUtils.java:265-283`）记录解析结果。
- **加分项**：config split 按设备匹配，feature split 可按需下载。

### Q2. Split APK 为什么必须原子安装？
**常考厂商**：OPPO / vivo
**考点**：事务边界
**答案**：
- base 与 config/feature 共同构成一个逻辑包；少一片会缺类/缺资源。
- 用 multi-package session：`PackageInstaller.SessionParams.setMultiPackage`（`PackageInstaller.java:2228`），父会话统一 commit（`PackageInstallerSession.java:1649`）。
- **加分项**：失败时父会话整体失败，不会留下半成品。

### Q3. PKMS 怎么解析一个 split 目录？
**常考厂商**：字节 / 腾讯
**考点**：parseClusterPackage
**答案**：
- `ParsingPackageUtils.parsePackage` 371 判断目录，走 `parseClusterPackage` 398。
- 先 `ApkLiteParseUtils.parseClusterPackageLite` 410/144 拿 base+split 列表，再逐个完整解析。
- **加分项**：单 APK 走 `parseMonolithicPackage` 480。

### Q4. `uses-split` 是安装期还是加载期校验？
**常考厂商**：华为 / 荣耀
**考点**：依赖
**答案**：
- 安装期由 `parseClusterPackage`/reconcile 检查集合完整性；加载期由 `SplitDependencyLoader.loadDependenciesForSplit`（`SplitDependencyLoader.java:61`）递归加载依赖。
- `isSplitCached`（`:122`）避免重复加载。
- **加分项**：feature 依赖 feature 时，顺序由 `uses-split` 决定。

### Q5. 为什么只装 base 会报 `INSTALL_FAILED_MISSING_SPLIT`？
**常考厂商**：小米 / 比亚迪
**考点**：错误码
**答案**：
- 设备/安装器只提交了 base，缺少 `uses-split` 或 config 依赖。
- 错误码 `INSTALL_FAILED_MISSING_SPLIT = -28`（`PackageManager.java:1946`）。
- **加分项**：用 `dumpsys package` 与 `aapt dump badging` 对比 split 列表。

### Q6. App Bundle 和 Split APK 是什么关系？
**常考厂商**：Google / 美团
**考点**：构建 vs 安装
**答案**：
- App Bundle（`.aab`）是发布格式；bundletool 根据设备配置生成 split APK 集合。
- AOSP 只处理 split APK；`.aab` 的拆分是构建工具的事，不在 PKMS。
- **加分项**：Play/应用市场负责按设备下发匹配的 split。

### Q7. 动态 feature 模块怎么安装？
**常考厂商**：字节 / 快手
**考点**：按需交付
**答案**：
- feature split 作为独立子会话加入 multi-package 父会话，或后续单独安装。
- 运行期通过 `SplitInstallManager`（Play Core）/厂商方案触发；PKMS 只负责包层面。
- **加分项**：feature 的 `uses-split` 必须满足。

### Q8. split 安装后 `PackageInfo.splitNames` 从哪来？
**常考厂商**：OPPO / vivo
**考点**：状态记录
**答案**：
- `PackageSetting` 记录 base/split 路径；`PackageInfo.splitNames`（`PackageInfo.java:39`）在生成 PackageInfo 时填充。
- `ApplicationInfo.splitNames` 供 AssetManager/ClassLoader 使用。
- **加分项**：`packages.xml` 里也能看到 split 路径。

### Q9. 怎么排查「split 装了但资源找不到」？
**常考厂商**：腾讯 / 阿里
**考点**：现场排障
**答案**：
1. `dumpsys package <包名>` 看 splitNames 是否包含目标 config；
2. 检查 `configForSplit`/`uses-split` 是否匹配；
3. 看 `AssetManager`/`Resources` 日志；
4. 确认 split 的签名与 base 一致。
- **加分项**：语言/密度 split 可能被设备配置过滤掉。

### Q10. split 能不能单独卸载？
**常考厂商**：小米 / 车厂
**考点**：包模型
**答案**：
- 不能按普通 App 单独卸载某个 split；split 是包的一部分。
- 卸载 base 会带走整个包；卸载 feature 需要动态交付框架的支持。
- **加分项**：`pm uninstall` 针对包名，不针对 split 名。

---

## 5. 新手阅读指引

#### 第 1 步：先看 split 集合长什么样
- **读什么**：本文 1.1 表、1.4 图。
- **为什么读**：先建立「一个逻辑包、多个物理 APK」的模型。
- **答案要点**：base/config/feature；`splitNames`。
- **自测问题**：`config.arm64_v8a` 属于哪类 split？

#### 第 2 步：读解析入口
- **读什么**：`ParsingPackageUtils.java:371/398/410`、`ApkLiteParseUtils.java:144/265-283`。
- **为什么读**：理解目录如何变成 `PackageLite`。
- **答案要点**：先 lite 再 full；`usesSplitNames`。
- **自测问题**：单 APK 为什么不走 `parseClusterPackage`？

#### 第 3 步：读会话
- **读什么**：`PackageInstaller.java:2228`、`PackageInstallerSession.java:1639/1649/1890`。
- **为什么读**：理解原子安装的事务边界。
- **答案要点**：父子会话；父会话统一 commit。
- **自测问题**：子会话能单独 commit 吗？

#### 第 4 步：读依赖加载
- **读什么**：`SplitDependencyLoader.java:41/61/122`。
- **为什么读**：解释「装了但加载失败」。
- **答案要点**：递归加载 `uses-split`；缓存。
- **自测问题**：安装期和加载期各校验什么？

#### 动手验证
```bash
adb shell pm list packages -f | grep <包名>
adb shell dumpsys package <包名> | grep -A10 splits
adb shell pm path <包名>
aapt dump badging <base.apk>
adb logcat -s PackageManager InstallPackageHelper
```

---

## 6. 边界说明

**深入分析**：
- split 类型、`parseClusterPackage`、multi-package session、`SplitDependencyLoader`、原子提交与失败码。

**简要说明**：
- bundletool/App Bundle 的构建细节属于构建工具链，不在 AOSP 源码内；本文只讲生成的 split 如何被安装。
- Play Core 的 `SplitInstallManager` 是 Google 生态，厂商方案可能不同。
- split 的资源合并/AssetManager 细节只讲作用，不展开 native 实现。

**明确不做**：
- 不把 App Bundle 当成 AOSP 的一部分。
- 不声称所有设备都支持动态 feature；以设备/安装器能力为准。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Split APK 与 App Bundle"]
    SELF --> PIS["PackageInstallerService 会话"]
    SELF --> PARSE["ParsingPackageUtils"]
    SELF --> SDL["SplitDependencyLoader"]
    SELF --> IPH["InstallPackageHelper"]
    SELF --> AM["AssetManager 与 ClassLoader"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| PackageInstaller | 父子会话、写入、commit | `PackageInstaller.java:2228`、`PackageInstallerSession.java:1639` | 原子提交 |
| ParsingPackageUtils | 目录解析、base+split 合并 | `ParsingPackageUtils.java:371/398` | 包结构 |
| SplitDependencyLoader | 加载期依赖 | `SplitDependencyLoader.java:61` | 资源/类加载 |
| InstallPackageHelper | reconcile/commit | `InstallPackageHelper.java:935/1925` | 包表与 Settings |
| AssetManager/ClassLoader | split 资源/代码 | `LoadedApk` | 运行期装配 |

**逐模块业务说明**：
- **PackageInstaller**：只负责把一组 split 作为一个事务提交；不理解资源/依赖。
- **ParsingPackageUtils**：把目录解析成 base+split 的逻辑包；不做安装决策。
- **SplitDependencyLoader**：运行期按 `uses-split` 装载；不参与安装。
- **InstallPackageHelper**：把解析结果原子写入包表；失败回滚。
- **AssetManager/ClassLoader**：按 `splitNames` 装配资源与代码；依赖加载顺序由 SDL 保证。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 split 当独立 App**：split 没有独立包名/图标，必须与 base 一起。
2. **只装 base**：会 `INSTALL_FAILED_MISSING_SPLIT` 或运行期缺资源。
3. **以为安装期会加载所有 split**：config/feature 可以按需加载。
4. **忽略签名一致性**：split 与 base 必须同签名。
5. **把 `.aab` 直接塞给 `pm install`**：AOSP 不认 `.aab`，要先 bundletool 转 split APK。

### 8.2 调试入口

```bash
adb shell dumpsys package <包名> | grep -A10 -i split
adb shell pm path <包名>
adb shell pm list packages -f | grep <包名>
aapt dump badging <apk>
adb logcat -s PackageManager InstallPackageHelper PackageInstaller
```

### 8.3 版本差异

- Android 5.0 引入 split APK；Android 9+ 支持动态 feature；Android 11+ 强化 incremental/staged。
- `PackageInstaller` 的 multi-package API 在不同版本参数略有差异，安装器需按 API level 适配。

### 8.4 面试陷阱

- **陷阱**：「split 就是资源分包」——还包括 ABI、语言、feature 代码。
- **陷阱**：「split 可以单独卸载」——按包卸载，不按 split。
- **高分思路**：先讲构建期拆分，再讲安装期原子提交，最后讲加载期依赖。

### 8.5 与其他专题的衔接

- 安装会话见 `02_install`。
- 解析见 `04_parse`。
- 签名见 `08_signature`。
- 暂存/增量见 `16_incremental_staged`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | APK 是一个 ZIP 包；App 有代码和资源；安装是把文件放进设备并登记到「已安装应用列表」 | 不看本文能说出「为什么商店不必给每个设备下发完全一样的包」 | 答不出先补 1.1 的 split 类型表与 1.2 第 1 点 |
| 最近发展区（借力可学会） | base/config/feature 三类 split；multi-package 父子会话的原子性；`parseClusterPackage` 先 lite 后 full 的解析；`SplitDependencyLoader` 加载期依赖；`INSTALL_FAILED_MISSING_SPLIT` 等失败码 | 借助 2.1-2.7 的代码锚点与 3 节时序图，能说清「构建期拆、安装期合、加载期装」三段各自在哪 | 先看 2.1/2.2/2.3/2.4 → 合上文档复述链路 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | bundletool/App Bundle 构建细节、Play Core `SplitInstallManager`、AssetManager/ClassLoader 的 native 资源合并实现 | 知道它们属构建工具链 / Google 生态 / 运行期 native 边界即可，不要求能改 | 读第 6 章边界说明；后续看 `02_install`、`04_parse`、`16_incremental_staged` |

**先行组织者（读前 30 秒）**：把一个 App 想成「一本教材 + 配套练习册」——`base` 是教材正文（代码与主清单），`config` 是按你所在地区/年级配的练习册（ABI/密度/语言），`feature` 是选修兴趣册。商店只给你寄你用得上的那几本（不寄全部），但寄的时候必须「一箱同时送达、同时上架、同时下架」（原子安装），上架后老师（加载器）翻开某本练习册前要先确认它引用的前置册子已在手（`uses-split`）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `ParsingPackageUtils.parsePackage` 行 371 判断目录后走 `parseClusterPackage` 行 398/410（`parseClusterPackageLite` 行 376/378 的 lite 入口），单 APK 走 `parseMonolithicPackage` 行 480。
2. `PackageInstaller.SessionParams.setMultiPackage` 行 2228 与 `PackageInstallerSession.commit` 行 1649：父子会话的事务边界。
3. `SplitDependencyLoader.loadDependenciesForSplit` 行 61 与 `isSplitCached` 行 122：加载期按 `uses-split` 递归依赖。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 splitName、configForSplit、ClassLoader 这些词，把「一个 App 为什么是一组包、为什么缺一片就装不上」讲明白。

**我的 30 秒人话版**：
> 同一个 App，不同手机上的 CPU、屏幕清晰度、语言都不一样，所以商店不会寄一模一样的整包，而是把 App 拆成「正文 + 按地区/语言/设备配的配件册」，只寄你用得上的。但到手机上它们仍然被当成「同一个 App 的几本册子」：装的时候要一整套一起装、一起更新、一起删，少一本就会报「缺分片」（`INSTALL_FAILED_MISSING_SPLIT`，`PackageManager.java` 行 1946 的 -28）。装完以后，手机只有在真用到某一本配件时才会按顺序去翻它依赖的前置册子，而不是装的时候就全部展开。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「拆开」是谁拆的、「合」又是谁合 | 1.3 评述、Q6 | 拆在构建期（bundletool 生成 split APK），合在安装/加载期（PKMS 的 `parseClusterPackage`），运行期是一个逻辑包 |
| 为什么叫「同一套」而不是几个 App | 1.1 类型表、2.3 父子会话、Q10 | split 没有独立包名/图标，`pm uninstall` 按包名走，不按 split 名 |
| 装的时候怎么保证一起成功 | `PackageInstaller.java` 行 2228、`PackageInstallerSession.java` 行 1649、2.3 | 父会话 `isMultiPackage=true` 收齐子会话后统一 commit，`streamValidateAndCommit` 一次提交 |
| 装上了为什么还会「找不到类/资源」 | `SplitDependencyLoader.java` 行 61、2.4、Q9 | 加载期才按 `uses-split` 递归装配依赖，装上了不等于依赖顺序已满足 |

**本轮过关标准**：合上文档，能用「教材 + 配件册、一箱同时上架」讲清三类 split 与原子性，并说出为什么 `.aab` 不能直接 `pm install`。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么解析 split 目录时要先 `parseClusterPackageLite` 再逐个完整解析，而不是一次全解？
   - **答**：lite 只读清单里的关键字段（包名、`splitNames`、`usesSplitNames`、版本、依赖），快；先确认集合结构与本机匹配，再对每个 APK 做完整解析，避免对不匹配的 split 做无用功。
   - **源码证据**：2.1 行 90-109、2.2 行 114-129（`ApkLiteParseUtils.java` 行 265/269/283）；Q3。
2. **追问**：如果只提交 base 不交 config split，会在哪一步、报什么？
   - **答**：安装期由 `parseClusterPackage`/reconcile 检查集合完整性，缺 `uses-split` 或依赖会得到 `INSTALL_FAILED_MISSING_SPLIT` = -28（`PackageManager.java` 行 1946）；即使漏检，加载期 `loadDependenciesForSplit` 也会缺资源/缺类。
   - **源码证据**：2.6 失败码表、2.4 行 168-176、Q5。
3. **追问**：`uses-split` 到底是安装期校验还是加载期校验？
   - **答**：两段都有：安装期检查集合是否完整、`preparePackageLI`/`reconcilePackages` 合并与冲突；加载期由 `SplitDependencyLoader.loadDependenciesForSplit` 行 61 递归加载依赖，`isSplitCached` 行 122 避免重复。
   - **源码证据**：2.4 行 167-176、2.5 行 185-197、Q4。
4. **追问**：ABI split 装错为什么不像语言 split 那样"最多回退默认"？
   - **答**：native lib 按 `lib/<abi>/` 分目录，不匹配的 split 会让 `System.loadLibrary` 直接 `UnsatisfiedLinkError`；安装期 `InstallPackageHelper.java` 行 1515-1519 用 `derivePackageAbi` 推导 ABI，语言/密度 split 则由安装器按设备挑选。
   - **源码证据**：2.7 行 216-228、Q9。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「split 就是资源分包」→ 错。还包括 ABI 的 native lib 与 feature 的代码/资源（8.4、1.1 表）。
- **反例 2**：「split 可以按名字单独卸载 / 单独 `pm install`」→ 错。`pm uninstall`/`pm path` 都按包名走，split 是逻辑包的一部分（Q10、8.4）。
- **反例 3**：「安装期会把所有 split 都加载进内存」→ 错。安装期只保证集合完整，加载期才按需装配（2.4、8.1 第 3 点）。
- **反例 4**：「`.aab` 可以直接塞给 `pm install`」→ 错。AOSP 只认 split APK，`.aab` 要先经 bundletool 转换（8.1 第 5 点、Q6）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只记得「拆包」，说不出「构建期拆、安装期合、加载期装」三段分别归谁 → 回看 1.3、2.1、2.4。
2. 说不出父子会话 `setMultiPackage` 行 2228 / `commit` 行 1649 的作用 → 回看 2.3、Q2。
3. 不知道 `INSTALL_FAILED_MISSING_SPLIT` 的值或排查命令 → 回看 2.6、2.5、8.2。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一框架迁移到动态 feature 交付与失败排查场景。

**三句话压缩版**：
1. **是什么**：Split APK 是一个逻辑包被拆成 base/config/feature 的物理集合，必须原子安装、按需加载。
2. **怎么走**：bundletool 拆 → 安装器建 `setMultiPackage` 行 2228 的父会话、每个 split 一个子会话 → 父会话 `commit` 行 1649 → `ParsingPackageUtils.parseClusterPackage` 行 398/410 先 lite 再 full 合并 → `SplitDependencyLoader` 行 61 在加载期按 `uses-split` 递归装配 → `InstallPackageHelper.installPackagesLI` 行 935-1031 原子提交写 `PackageSetting`。
3. **为什么/边界**：体积、动态功能、原子性三者驱动了这套模型；构建工具链、Play Core 动态交付、AssetManager native 实现属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左边画 `base.apk`，旁边三列 `config.*`（ABI/密度/语言）与 `feature_chat`，箭头都指向 base；上面写「构建期 bundletool 拆」；中间画父会话框 `setMultiPackage 2228` 包住 N 个子会话，箭头到 `commit 1649`；再往右 `parseClusterPackage 398/410`（先 lite 行 265-283 再 full `parseMonolithicPackage` 480）→ `installPackagesLI 935` → `PackageSetting`；下方补一条运行期虚线 `SplitDependencyLoader 61/122` 按 `uses-split` 递归；右侧标失败码 -28（行 1946）。

**迁移题（换场景仍用同一框架）**：
- 问题：动态 feature 模块后续单独下载安装，与本专题「一组 split 一次原子安装」如何用同一套框架解释？
- 参考思路：同——feature 仍作为子会话加入 multi-package 父会话或在包内追加 split，最终都进 `parseClusterPackage`/`InstallPackageHelper` 与 `PackageSetting`，`uses-split` 依赖不能破；不同——首次安装是「一次性全量集合」，动态 feature 是「原有逻辑包上追加一片」，需要满足已有包的签名一致与依赖闭合。
- **参考思路的正确性提示**：动态交付的触发方 `SplitInstallManager`（Play Core）与厂商方案属本文第 6 章边界，接口名未在本文核，答题只给机制描述。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档画出「bundletool 拆→父会话 2228/1649→`parseClusterPackage` 398/410→`installPackagesLI` 935→加载期 `SplitDependencyLoader` 61」并标出四类锚点。
2. 解释 `parseClusterPackage` 为什么要「先 lite（`ApkLiteParseUtils` 265/269）再 full」，以及 `uses-split` 在安装期和加载期各管什么。
3. 给定「用户反馈装完 App 一进功能页就崩、日志有 `UnsatisfiedLinkError` / 缺资源」，按 2.6/2.7 写出用 `dumpsys package`、`aapt dump badging`、`getprop ro.product.cpu.abilist` 的排查顺序。

**回到原文补课路径**：
- 结构与类型：回看 1.1、1.4、Q1。
- 解析与会话：回看 2.1、2.2、2.3、Q2、Q3。
- 依赖与加载：回看 2.4、Q4、Q9；提交与失败码：回看 2.5、2.6、Q5。
- 匹配与调试验证：回看 2.7、8.2、8.4；衔接 `02_install`、`04_parse`、`08_signature`、`16_incremental_staged`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
