# 包解析与 AndroidManifest（功能 04）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/services/core/java/com/android/server/pm/pkg/parsing/ParsingPackageUtils.java`、`ParsingPackage.java`、`ParsingPackageImpl.java`、`ParsedActivityUtils.java`、`ParsedServiceUtils.java`、`ParsedProviderUtils.java`、`resolution/ComponentResolver.java`。
> 一句话摘要：包解析不是「用 XML 读一遍」，而是 **用编译后的二进制 XML + Resources 逐标签构建 `ParsingPackage` 对象**：顶层标签（权限、uses-sdk、queries）与 `<application>` 子标签（activity/service/receiver/provider）分别解析，split APK 合并到同一个包对象，最后由 `ComponentResolver` 注册进组件索引；签名校验不在这里做，而是独立的 `getSigningDetails`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

`ParsingPackageUtils` 的职责是把一个 APK（或 split APK 目录）里的 `AndroidManifest.xml` 解析成内存对象 `ParsingPackage`，包含：

| 类别 | 内容 | 解析位置 |
|---|---|---|
| 包级属性 | package、versionCode、versionName、sharedUserId、installLocation | `parseBaseApk` 行 646 起 |
| SDK/特性 | uses-sdk、uses-feature、uses-configuration、supports-screens | `parseBaseApkTag` 行 1009 |
| 权限 | uses-permission、permission、permission-group、permission-tree | `parseBaseApkTag` 行 1009 |
| 组件 | activity、activity-alias、service、receiver、provider | `parseBaseApplication` 行 1870 |
| 查询可见性 | `<queries>` | `parseBaseApkTag` 行 1057 |
| split | split name、split 依赖、base APK | `parseClusterPackage` 行 398 |

解析结果 `ParsingPackage` 随后在扫描阶段与 `PackageSetting` 合并，在 `ComponentResolver.addAllComponents`（`resolution/ComponentResolver.java:190`）注册组件，供 `ComputerEngine` 查询。

### 1.2 为什么（Why）——6 个设计要点

1. **用编译后的二进制 XML**：APK 里的 Manifest 是 AXML（资源编译后的二进制），必须配合 `Resources` 与 `XmlResourceParser` 读取，不能当纯文本解析；`parseBaseApk` 用 `res.obtainAttributes(parser, R.styleable.AndroidManifest)`（`:669`）拿属性。
2. **一个包对象贯穿始终**：base APK 先建 `ParsingPackage`，split APK 把组件追加到同一对象（`parseClusterPackage` `:438-461`），最终只产生一个 `AndroidPackage`。
3. **延迟错误（deferred error）**：某些错误（如缺少 `<application>`）先记录、后决定是否致命，兼容历史 APK；`parseBaseApkTags` 用 `input.deferError`（`:963-969`）。
4. **未知标签不直接崩**：`unknownTag` 统一处理，严格模式与兼容模式行为不同；避免一个无关标签导致整包解析失败。
5. **签名与解析分离**：注释明确「does not perform signature verification」（`:395-396`），签名由 `getSigningDetails` 单独做，职责清晰。
6. **组件顺序影响优先级**：`activity`/`receiver` 的 `android:order`、intent-filter priority 在解析时记录，`ComponentResolver` 注册时再调整（`addAllComponents` `:201-211`）。

### 1.3 怎么做（How）

一句话：**`parsePackage` 判断目录还是单 APK → 目录走 `parseClusterPackage`（base + splits），单 APK 走 `parseMonolithicPackage` → `parseBaseApk` 读 `<manifest>` 属性并创建 `ParsingPackage` → `parseBaseApkTags` 分发顶层标签与 `<application>` → `parseBaseApplication` 解析组件 → 返回 `ParsingPackage`，由上层做签名校验、扫描合并与组件注册**。详见第 2、3、7 章。

### 1.4 解析对象与注册链路

```mermaid
graph LR
    A["APK 或 split 目录"]
    B["parsePackage 行371"]
    C["parseClusterPackage 行398"]
    D["parseBaseApk 行646"]
    E["parseBaseApkTags 行913"]
    F["parseBaseApplication 行1870"]
    G["ParsingPackage"]
    H["ComponentResolver.addAllComponents 行190"]
    A --> B --> C --> D --> E --> F --> G --> H
```

**评述**：解析只产出对象，不修改 PKMS 全局状态；真正的注册发生在扫描/提交阶段。这样解析可以并行，注册保持串行。

---

## 2. 核心代码剖析

### 2.1 知识点一：`parsePackage` 的分流

```java
// frameworks/base/services/core/java/com/android/server/pm/pkg/parsing/ParsingPackageUtils.java 行 371-382（实测）
public ParseResult<ParsingPackage> parsePackage(ParseInput input, File packageFile, int flags,
        List<File> frameworkSplits) {
    if (((flags & PARSE_FRAMEWORK_RES_SPLITS) != 0)
            && frameworkSplits.size() > 0
            && packageFile.getAbsolutePath().endsWith("/framework-res.apk")) {
        return parseClusterPackage(input, packageFile, frameworkSplits, flags);   // 行 376
    } else if (packageFile.isDirectory()) {
        return parseClusterPackage(input, packageFile, /* frameworkSplits= */null, flags); // 行 378
    } else {
        return parseMonolithicPackage(input, packageFile, flags);                  // 行 380
    }
}
```

**描述**：`parsePackage` 按输入形态分三条路：

1. `framework-res.apk` + framework splits：特殊 cluster 解析；
2. 目录：按 cluster 解析（base + split APKs）；
3. 单 APK：按 monolithic 解析。

**为什么目录要特殊处理**：split APK 是多个 APK 组成一个逻辑包，必须读目录里的 `base.apk` 与各 split，合并组件与资源；单 APK 没有 split，走更简单的路径。

### 2.2 知识点二：`parseClusterPackage` 合并 base 与 split

```java
// ParsingPackageUtils.java 行 398-465（实测，节选）
private ParseResult<ParsingPackage> parseClusterPackage(ParseInput input, File packageDir,
        List<File> frameworkSplits, int flags) {
    ...
    final ParseResult<PackageLite> liteResult =
            ApkLiteParseUtils.parseClusterPackageLite(input, packageDir, frameworkSplits,
                    liteParseFlags);                                               // 行 409-411
    final PackageLite lite = liteResult.getResult();
    ...
    final File baseApk = new File(lite.getBaseApkPath());
    final ParseResult<ParsingPackage> result = parseBaseApk(input, baseApk,
            lite.getPath(), assetLoader, flags);                               // 行 437-439
    ParsingPackage pkg = result.getResult();
    if (!ArrayUtils.isEmpty(lite.getSplitNames())) {
        pkg.asSplit(lite.getSplitNames(), lite.getSplitApkPaths(),
                lite.getSplitRevisionCodes(), splitDependencies);             // 行 446-451
        for (int i = 0; i < num; i++) {
            final AssetManager splitAssets = assetLoader.getSplitAssetManager(i);
            final ParseResult<ParsingPackage> split =
                    parseSplitApk(input, pkg, i, splitAssets, flags);          // 行 456-457
            ...
        }
    }
    pkg.setUse32BitAbi(lite.isUse32bitAbi());                                 // 行 464
    return input.success(pkg);
}
```

**描述**：先 `parseClusterPackageLite` 快速读所有 APK 的包名/版本/split 名，校验一致性；再解析 base APK 建 `ParsingPackage`；然后 `asSplit` 记录 split 信息，逐个 `parseSplitApk` 把组件追加到同一对象。

**为什么先 Lite 解析**：Lite 只读 Manifest 的少量字段，速度快；可以尽早发现「split 包名不一致/多个 base/版本不一致」这类结构性错误，避免完整解析后再失败。

### 2.3 知识点三：`parseBaseApk` 读 `<manifest>` 属性

```java
// ParsingPackageUtils.java 行 646-685（实测，节选）
private ParseResult<ParsingPackage> parseBaseApk(ParseInput input, String apkPath,
        String codePath, Resources res, XmlResourceParser parser, int flags) ... {
    final ParseResult<Pair<String, String>> packageSplitResult =
            ApkLiteParseUtils.parsePackageSplitNames(input, parser);          // 行 652-653
    Pair<String, String> packageSplit = packageSplitResult.getResult();
    pkgName = packageSplit.first;
    splitName = packageSplit.second;
    if (!TextUtils.isEmpty(splitName)) {
        return input.error(INSTALL_PARSE_FAILED_BAD_PACKAGE_NAME,
                "Expected base APK, but found split " + splitName);           // 行 662-666
    }

    final TypedArray manifestArray = res.obtainAttributes(parser, R.styleable.AndroidManifest);
    try {
        final boolean isCoreApp = parser.getAttributeBooleanValue(null, "coreApp", false);
        final ParsingPackage pkg = mCallback.startParsingPackage(
                pkgName, apkPath, codePath, manifestArray, isCoreApp);        // 行 673-674
        final ParseResult<ParsingPackage> result =
                parseBaseApkTags(input, pkg, manifestArray, res, parser, flags); // 行 675-676
        if (result.isError()) return result;
        return input.success(pkg);
    } finally {
        manifestArray.recycle();                                              // 行 683
    }
}
```

**描述**：`parseBaseApk` 先确认这是 base APK（不是 split），再用 `Resources.obtainAttributes` 读 `<manifest>` 的属性，创建 `ParsingPackage`（`startParsingPackage`），然后交给 `parseBaseApkTags` 解析子标签。`TypedArray` 必须 `recycle`，否则资源泄漏。

**为什么用 `Resources`**：AXML 里的属性值可能引用资源（如 `@string/app_name`），必须通过 `Resources` 解析；直接读字节拿不到真实值。

### 2.4 知识点四：`parseBaseApkTags` 顶层标签分发

```java
// ParsingPackageUtils.java 行 913-970（实测，节选）
private ParseResult<ParsingPackage> parseBaseApkTags(ParseInput input, ParsingPackage pkg,
        TypedArray sa, Resources res, XmlResourceParser parser, int flags) ... {
    ParseResult<ParsingPackage> sharedUserResult = parseSharedUser(input, pkg, sa); // 行 916
    if (sharedUserResult.isError()) return sharedUserResult;

    pkg.setInstallLocation(anInteger(PARSE_DEFAULT_INSTALL_LOCATION,
            R.styleable.AndroidManifest_installLocation, sa))
            .setTargetSandboxVersion(...)
            .setExternalStorage((flags & PARSE_EXTERNAL_STORAGE) != 0);        // 行 921-926

    boolean foundApp = false;
    while ((type = parser.next()) != XmlPullParser.END_DOCUMENT && ...) {
        String tagName = parser.getName();
        final ParseResult result;
        if (TAG_APPLICATION.equals(tagName)) {
            if (foundApp) {
                result = input.error("<manifest> has more than one <application>"); // 行 945
            } else {
                foundApp = true;
                result = parseBaseApplication(input, pkg, res, parser, flags);  // 行 952
            }
        } else {
            result = parseBaseApkTag(tagName, input, pkg, res, parser, flags);  // 行 955
        }
        if (result.isError()) return input.error(result);
    }

    if (!foundApp && ArrayUtils.size(pkg.getInstrumentations()) == 0) {
        ParseResult<?> deferResult = input.deferError(
                "<manifest> does not contain an <application> or <instrumentation>",
                DeferredError.MISSING_APP_TAG);                             // 行 963-966
        ...
    }
    ...
}
```

**描述**：`parseBaseApkTags` 先处理 `sharedUserId`、`installLocation` 等 manifest 级属性，再遍历子标签：`<application>` 交给 `parseBaseApplication`，其余交给 `parseBaseApkTag`。缺少 `<application>` 不是立即失败，而是 `deferError`，给兼容模式留余地。

**为什么 `<application>` 特殊**：它包含所有组件，解析逻辑与其他顶层标签完全不同；源码把它单独分支，避免 `parseBaseApkTag` 里塞一个巨大的 case。

### 2.5 知识点五：`parseBaseApkTag` 的标签分发表

```java
// ParsingPackageUtils.java 行 1009-1062（实测，节选）
private ParseResult parseBaseApkTag(String tag, ParseInput input,
        ParsingPackage pkg, Resources res, XmlResourceParser parser, int flags) ... {
    switch (tag) {
        case TAG_OVERLAY: return parseOverlay(input, pkg, res, parser);
        case TAG_KEY_SETS: return parseKeySets(input, pkg, res, parser);
        case TAG_PERMISSION_GROUP: return parsePermissionGroup(input, pkg, res, parser);
        case TAG_PERMISSION: return parsePermission(input, pkg, res, parser);
        case TAG_PERMISSION_TREE: return parsePermissionTree(input, pkg, res, parser);
        case TAG_USES_PERMISSION:
        case TAG_USES_PERMISSION_SDK_M:
        case TAG_USES_PERMISSION_SDK_23:
            return parseUsesPermission(input, pkg, res, parser);           // 行 1026-1029
        case TAG_USES_FEATURE: return parseUsesFeature(input, pkg, res, parser);
        case TAG_USES_SDK: return parseUsesSdk(input, pkg, res, parser, flags); // 行 1036-1037
        case TAG_INSTRUMENTATION: return parseInstrumentation(input, pkg, res, parser);
        case TAG_QUERIES: return parseQueries(input, pkg, res, parser);     // 行 1057-1058
        default: return ParsingUtils.unknownTag("<manifest>", pkg, parser, input); // 行 1059-1060
    }
}
```

**描述**：顶层标签按语义分发：权限声明、uses-feature、uses-sdk、instrumentation、`<queries>`（Android 11+ 包可见性）、overlay 等。未知标签走 `unknownTag`，严格模式报错、兼容模式告警。

**为什么 `<queries>` 重要**：Android 11 起包可见性受限，App 要在 `<queries>` 里声明想查询的包/Intent，否则 `queryIntentActivities` 看不到；解析时必须记录，查询时 `AppsFilter` 才能放行。

### 2.6 知识点六：`parseBaseApplication` 与组件解析

```java
// ParsingPackageUtils.java 行 2107-2165（实测，节选）
switch (tagName) {
    case "activity":
        isActivity = true;
        // fall-through
    case "receiver":
        ParseResult<ParsedActivity> activityResult =
                ParsedActivityUtils.parseActivityOrReceiver(mSeparateProcesses, pkg,
                        res, parser, flags, sUseRoundIcon, null, input);       // 行 2112-2115
        if (activityResult.isSuccess()) {
            ParsedActivity activity = activityResult.getResult();
            if (isActivity) {
                hasActivityOrder |= (activity.getOrder() != 0);
                pkg.addActivity(activity);                                     // 行 2121
            } else {
                hasReceiverOrder |= (activity.getOrder() != 0);
                pkg.addReceiver(activity);                                     // 行 2124
            }
        }
        break;
    case "service":
        ParseResult<ParsedService> serviceResult =
                ParsedServiceUtils.parseService(mSeparateProcesses, pkg, res, parser,
                        flags, sUseRoundIcon, null, input);                    // 行 2131-2134
        if (serviceResult.isSuccess()) {
            pkg.addService(serviceResult.getResult());                         // 行 2138
        }
        break;
    case "provider":
        ParseResult<ParsedProvider> providerResult =
                ParsedProviderUtils.parseProvider(mSeparateProcesses, pkg, res, parser,
                        flags, sUseRoundIcon, null, input);                    // 行 2144-2147
        if (providerResult.isSuccess()) {
            pkg.addProvider(providerResult.getResult());                       // 行 2149
        }
        break;
    ...
}
```

**描述**：`<application>` 内遍历子标签：`activity`/`receiver` 复用 `parseActivityOrReceiver`，`service` 用 `ParsedServiceUtils`，`provider` 用 `ParsedProviderUtils`；解析成功后追加到 `ParsingPackage` 的对应列表。`order` 用于同包内组件优先级。

**为什么 activity 与 receiver 共用解析**：两者在 Manifest 里字段高度相似（name、exported、intent-filter、permission），复用一套解析可以减少重复代码；区别只在最终加入的列表与部分字段校验。

### 2.7 知识点七：组件注册到索引

```java
// frameworks/base/services/core/java/com/android/server/pm/resolution/ComponentResolver.java 行 190-212（实测）
public void addAllComponents(AndroidPackage pkg, boolean chatty,
        @Nullable String setupWizardPackage, @NonNull Computer computer) {
    final ArrayList<Pair<ParsedActivity, ParsedIntentInfo>> newIntents = new ArrayList<>();
    synchronized (mLock) {
        addActivitiesLocked(computer, pkg, newIntents, chatty);           // 行 194
        addReceiversLocked(computer, pkg, chatty);                        // 行 195
        addProvidersLocked(computer, pkg, chatty);                        // 行 196
        addServicesLocked(computer, pkg, chatty);                         // 行 197
        onChanged();
    }

    for (int i = newIntents.size() - 1; i >= 0; --i) {
        final Pair<ParsedActivity, ParsedIntentInfo> pair = newIntents.get(i);
        ...
        adjustPriority(computer, systemActivities, pair.first, pair.second,
                setupWizardPackage);                                      // 行 209
        onChanged();
    }
}
```

**描述**：`addAllComponents` 在 `mLock` 内把 Activity/Receiver/Provider/Service 加入各自索引；Activity 的 intent-filter 还要在锁外做优先级调整（`adjustPriority`），因为要跟系统包的同名组件比较。

**为什么分锁内/锁外**：注册本身要快，必须持锁；`adjustPriority` 可能查别的包，耗时且可能重入，放到锁外避免死锁。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant IP as InstallPackageHelper
    participant PP as ParsingPackageUtils
    participant AL as ApkLiteParseUtils
    participant PA as ParsedActivityUtils
    participant CR as ComponentResolver
    IP->>PP: parsePackage 行371
    PP->>AL: parseClusterPackageLite 行409
    AL-->>PP: PackageLite
    PP->>PP: parseBaseApk 行646
    PP->>PP: parseBaseApkTags 行913
    PP->>PP: parseBaseApplication 行1870
    PP->>PA: parseActivityOrReceiver 行2112
    PA-->>PP: ParsedActivity
    PP-->>IP: ParsingPackage
    IP->>CR: addAllComponents 行190
```

**评述**：解析阶段可以并行，因为只操作局部对象；注册阶段持 `mLock` 串行，因为要改全局索引。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 的 Manifest 是怎么解析的？
**常考厂商**：小米 / 字节
**考点**：AXML 解析
**答案**：
- APK 里的 Manifest 是编译后的 AXML，必须用 `Resources` + `XmlResourceParser` 读。
- `parseBaseApk` 用 `res.obtainAttributes(parser, R.styleable.AndroidManifest)`（`ParsingPackageUtils.java:669`）。
- 顶层标签走 `parseBaseApkTag`（`:1009`），`<application>` 走 `parseBaseApplication`（`:1870`）。
- **加分项**：不是纯文本 XML，直接按文本解析会失败。

### Q2. split APK 是怎么合并成一个包的？
**常考厂商**：华为 / 荣耀
**考点**：split
**答案**：
- `parsePackage` 对目录走 `parseClusterPackage`（`:398`）。
- 先 `parseClusterPackageLite` 读所有 APK 的包名/版本/split 名（`:409`）。
- 解析 base 建 `ParsingPackage`，再 `asSplit` + `parseSplitApk` 追加组件（`:446-457`）。
- **加分项**：split 的包名/版本必须与 base 一致。

### Q3. 为什么解析要先用 Lite 解析？
**常考厂商**：OPPO / vivo
**考点**：性能与错误前置
**答案**：
- Lite 只读少量字段，快；能提前发现结构性错误（多个 base、包名不一致、版本不一致）。
- 避免完整解析后才发现 split 不合法。
- **加分项**：`PackageLite` 还提供 base/split 路径，供后续 AssetManager 使用。

### Q4. `<application>` 为什么要单独解析？
**常考厂商**：字节 / 腾讯
**考点**：标签分发
**答案**：
- 它包含所有组件，逻辑量远大于其他顶层标签。
- `parseBaseApkTags` 对 `<application>` 单独分支（`:942-952`），其他走 `parseBaseApkTag`（`:955`）。
- 组件解析再按 activity/service/receiver/provider 分发（`:2107-2153`）。
- **加分项**：activity 与 receiver 复用 `parseActivityOrReceiver`。

### Q5. 解析阶段会校验签名吗？
**常考厂商**：华为 / 车厂
**考点**：职责分离
**答案**：
- 不会。源码注释明确「does not perform signature verification」（`:395-396`）。
- 签名由 `ParsingPackageUtils.getSigningDetails` 或 `ApkSignatureVerifier` 单独做。
- `preparePackageLI` 里会调 `getSigningDetails`（`InstallPackageHelper.java:1187`）。
- **加分项**：解析只负责结构，签名是安全边界。

### Q6. 未知标签怎么处理？
**常考厂商**：小米 / OPPO
**考点**：兼容性
**答案**：
- 走 `ParsingUtils.unknownTag`（`:1059-1060`）。
- 严格模式报错，兼容模式告警并跳过。
- **加分项**：这保证新系统能装旧 APK，旧系统也不会因新标签直接崩。

### Q7. `<queries>` 是做什么的？
**常考厂商**：字节 / 阿里
**考点**：包可见性
**答案**：
- Android 11 起包可见性受限，App 要在 `<queries>` 声明想查询的包/Intent。
- 解析在 `parseBaseApkTag` 的 `TAG_QUERIES` 分支（`:1057-1058`）。
- 查询时 `AppsFilter` 根据声明决定是否放行。
- **加分项**：没有 `<queries>` 时 `queryIntentActivities` 可能返回空。

### Q8. 组件的 `android:order` 有什么用？
**常考厂商**：OPPO / vivo
**考点**：优先级
**答案**：
- 同包内 Activity/Receiver 的顺序，影响 intent-filter 优先级。
- 解析时记录 `hasActivityOrder`（`:2120`），注册时 `adjustPriority`（`ComponentResolver.java:209`）调整。
- **加分项**：系统包与用户包同名组件也会比较优先级。

### Q9. 解析结果怎么变成可查询的组件索引？
**常考厂商**：字节 / 美团
**考点**：注册
**答案**：
- 扫描/提交阶段调 `ComponentResolver.addAllComponents`（`ComponentResolver.java:190`）。
- 锁内注册 Activity/Receiver/Provider/Service（`:194-197`），锁外调整优先级（`:201-211`）。
- 查询走 `ComputerEngine.queryIntentActivitiesInternal`（`ComputerEngine.java:513`）。
- **加分项**：解析与注册分离，解析可并行，注册串行。

### Q10. 解析一个恶意 APK 有哪些风险？
**常考厂商**：安全 / 车厂
**考点**：安全
**答案**：
- 超大 Manifest/资源导致内存耗尽；解析器要限制大小与深度。
- 重复组件、非法类名、越权 provider。
- 签名校验在解析之后单独做，不能只靠解析。
- **加分项**：安装前还有 `PackageManagerServiceUtils.verifySignatures`（`:510`）与包可见性/权限检查。

---

## 5. 新手阅读指引

#### 第 1 步：先看入口与分流
- **读什么**：`ParsingPackageUtils.java` 行 371（`parsePackage`）、398（`parseClusterPackage`）、480（`parseMonolithicPackage`）。
- **为什么读**：先理解「单 APK 与 split 目录走不同路径」。
- **答案要点**：
  1. 目录 = cluster，单 APK = monolithic。
  2. cluster 先 Lite 解析，再 base + split。
  3. 最终只产生一个 `ParsingPackage`。
- **自测问题**：split APK 的组件是追加到哪个对象？

#### 第 2 步：看 `<manifest>` 与顶层标签
- **读什么**：行 646（`parseBaseApk`）、913（`parseBaseApkTags`）、1009（`parseBaseApkTag`）。
- **为什么读**：理解包级属性、权限、uses-sdk、queries 怎么进来。
- **答案要点**：
  1. 用 `Resources` 读 AXML。
  2. `<application>` 单独分支。
  3. 未知标签走 `unknownTag`。
- **自测问题**：缺少 `<application>` 会立即失败吗？

#### 第 3 步：看组件解析与注册
- **读什么**：行 1870（`parseBaseApplication`）、2107（组件 switch）；`ComponentResolver.java` 行 190。
- **为什么读**：组件是 `startActivity`/`bindService` 的基础。
- **答案要点**：
  1. activity/receiver/service/provider 分别解析。
  2. `order` 影响优先级。
  3. 注册在扫描/提交阶段，不在解析阶段。
- **自测问题**：解析阶段会改全局组件索引吗？

#### 动手验证
```bash
adb shell dumpsys package com.example.app | grep -E "Activity|Service|Receiver|Provider" | head -30
adb shell cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER
adb shell cmd package query-services -a com.example.ACTION
adb logcat -s PackageManager | grep -i parse
```

---

## 6. 边界说明

**深入分析**：
- AXML 解析、cluster/monolithic 分流、顶层标签与 `<application>` 子标签、组件注册。

**简要说明**：
- 每个组件的完整字段（exported、permission、process、intent-filter）只讲解析入口，不逐字段展开。
- 资源解析（`Resources`/`AssetManager`）只讲作用，不展开 AXML 二进制格式。
- 签名校验见 `08_signature`，不在本文展开。

**明确不做**：
- 不声称解析阶段做签名校验；源码明确分离。
- 不把 `ParsingPackage` 当最终 `AndroidPackage`；后者在扫描/提交阶段生成。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["包解析与 AndroidManifest"]
    PP["ParsingPackageUtils"]
    PA["ParsedActivityUtils"]
    PS["ParsedServiceUtils"]
    PR["ParsedProviderUtils"]
    CR["ComponentResolver"]
    CE["ComputerEngine"]
    SET["Settings"]
    SELF --> PP
    SELF --> PA
    SELF --> PS
    SELF --> PR
    SELF --> CR
    SELF --> CE
    SELF --> SET
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| ParsingPackageUtils | 顶层解析与分发 | `ParsingPackageUtils.java:371/646/913/1009` | Manifest 解析 |
| ParsedActivityUtils | Activity/Receiver | `ParsedActivityUtils.parseActivityOrReceiver` | 组件字段 |
| ParsedServiceUtils | Service | `ParsedServiceUtils.parseService` | 组件字段 |
| ParsedProviderUtils | Provider | `ParsedProviderUtils.parseProvider` | 组件字段 |
| ComponentResolver | 组件注册 | `ComponentResolver.java:190` | 索引构建 |
| ComputerEngine | 组件查询 | `ComputerEngine.java:513` | Intent 解析 |
| Settings | 旧状态合并 | `Settings.java:2985` | 包状态 |

**逐模块业务说明**：
- **ParsingPackageUtils**：解析的总调度器，决定顶层标签与 `<application>` 的处理路径。
- **ParsedActivityUtils/ServiceUtils/ProviderUtils**：各自解析组件字段与 intent-filter，产出 `ParsedActivity`/`ParsedService`/`ParsedProvider`。
- **ComponentResolver**：把解析结果注册进全局索引，供查询使用。
- **ComputerEngine**：查询时按 Intent 匹配组件，依赖 ComponentResolver 的索引。
- **Settings**：提供旧包状态，扫描时与解析结果合并。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 Manifest 当纯文本 XML**：APK 里是 AXML，必须用 `Resources` 读。
2. **以为解析阶段做签名校验**：签名是独立步骤。
3. **忽略 split**：目录扫描与单 APK 走不同路径。
4. **以为解析会立即注册组件**：注册在扫描/提交阶段。
5. **忽略 `<queries>`**：Android 11+ 包可见性会影响查询结果。

### 8.2 调试入口

```bash
# 看组件
adb shell dumpsys package com.example.app | grep -E "Activity|Service|Receiver|Provider"

# 解析 Intent
adb shell cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER
adb shell cmd package query-services -a com.example.ACTION

# 解析日志
adb logcat -s PackageManager | grep -iE "parse|manifest"
```

### 8.3 版本差异

- Android 13 的解析入口是 `pkg/parsing/ParsingPackageUtils`；老版本是 `PackageParser`。
- `ParsingPackage`/`ParsedPackage` 是 Android 13 的对象模型；老版本直接操作 `PackageParser.Package`。
- Android 11+ 的 `<queries>` 是包可见性关键；老版本没有这个限制。

### 8.4 面试陷阱

- **陷阱**：「Manifest 解析就是读 XML」——AXML + Resources + 延迟错误 + split 合并，比想象复杂。
- **陷阱**：「解析失败一定是 APK 损坏」——也可能是 split 不一致、未知标签严格模式、资源引用错误。
- **高分思路**：按「分流 → base 解析 → 顶层标签 → application → 组件」讲，最后补注册与查询。

### 8.5 与其他专题的衔接

- 安装链路见 `02_install`。
- 扫描顺序见 `03_scan`。
- 组件查询见 `07_intent`。
- 签名校验见 `08_signature`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
