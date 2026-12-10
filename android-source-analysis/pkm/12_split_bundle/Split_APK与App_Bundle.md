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

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
