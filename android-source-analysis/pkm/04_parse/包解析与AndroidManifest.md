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

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「看懂解析源码」变成「能讲清一个 APK 的 Manifest 怎么变成内存对象并被注册成组件」：先判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | XML 标签与属性、APK 是 zip、Activity/Service/Receiver/Provider 四种组件 | 不看本文能说出「Manifest 声明了 App 的包名、版本、权限和组件」 | 答不出先补 Android 应用基础与 AndroidManifest 结构 |
| 最近发展区（借力可学会） | AXML + `Resources` 读属性、cluster/monolithic 分流、顶层标签分发、`<application>` 组件解析、延迟错误、`ComponentResolver` 注册 | 借助 2.1-2.7 的代码锚点，能复述 `parsePackage → parseBaseApk → parseBaseApkTags → parseBaseApplication → addAllComponents` 主链 | 先看 2.1/2.3/2.4 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | AXML 二进制格式、`Resources`/`AssetManager` 内部实现、组件完整字段逐项校验、签名校验细节 | 知道它们属边界之外即可 | 读第 6 章；签名看 `08_signature` |

**先行组织者（读前 30 秒）**：把解析想成「海关验货」：先看货是单个箱子（monolithic）还是一套组合箱（cluster，base + split），组合箱先用快速清单核对（`parseClusterPackageLite`）确认标签一致；拆箱后先读外箱上的总信息（`parseBaseApk` 的 `<manifest>` 属性），再逐类清点箱内物品（`parseBaseApkTag` 处理权限/uses-sdk/queries，`parseBaseApplication` 处理四大组件），验完封成一张货单（`ParsingPackage`）；注意验货时不查防伪（签名由 `getSigningDetails` 单独做），最后把货单送进仓库货架（`ComponentResolver.addAllComponents`）。

**本专题 3 个代码锚点（记住这 3 处，解析主链就散不了）**：
1. `ParsingPackageUtils.parsePackage` 行 371：目录走 `parseClusterPackage` 行 378，单 APK 走 `parseMonolithicPackage` 行 380。
2. `parseBaseApk` 行 646 用 `res.obtainAttributes`（行 669）读 AXML 属性并 `startParsingPackage`（行 673-674）。
3. `ComponentResolver.addAllComponents` 行 190：锁内 `addActivitiesLocked` 等（行 194-197），锁外 `adjustPriority`（行 209）。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `AXML`、`ParsingPackage`、`ComponentResolver` 这些词，把「系统怎么读懂一个 APK 的说明书」讲明白。

**我的 30 秒人话版**：
> 每个 App 压缩包里都有一张「说明书」（`AndroidManifest.xml`），但它是编译过的机器格式，不能当普通文本读，得用专门的解码器配合资源表来读。系统先判断给进来的是单个安装包还是一组拆分安装包，成组的先快速核对总清单，再拆开逐个读。读的时候先看封面信息（包名、版本、安装位置），再按章节分别读权限、系统版本要求和可以查询哪些包，最后读「应用」这一章里声明的界面、服务、广播接收器和内容提供者。读完整理成一张内存货单，之后由负责组件索引的模块统一上架，别人查询时才找得到。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「为什么不能用普通 XML 读」 | `parseBaseApk` 用 `res.obtainAttributes(parser, R.styleable.AndroidManifest)`（行 669），解析结果来自 `Resources` | APK 里的 Manifest 是 AXML，属性值可能引用资源（如 `@string/app_name`），必须通过 `Resources` 解析 |
| 「单包与 split 目录怎么分流」 | `parsePackage` 行 371-382：目录走 `parseClusterPackage`（行 378），单 APK 走 `parseMonolithicPackage`（行 380） | split 是多个 APK 组成一个逻辑包，要读目录里的 base 与各 split 并合并组件与资源 |
| 「split 为什么先读 Lite」 | `parseClusterPackage` 行 409-411 调 `parseClusterPackageLite`，之后才 `parseBaseApk` 行 437-439、`parseSplitApk` 行 456-457 | Lite 只读少量字段，尽早发现包名/版本/split 不一致等结构性错误 |
| 「缺 `<application>` 会怎样」 | `parseBaseApkTags` 行 963-966 用 `input.deferError` 记录 `MISSING_APP_TAG` | 不是立即失败，而是延迟错误，给兼容模式留余地 |
| 「解析完组件怎么查得到」 | 解析只产出 `ParsingPackage`；`ComponentResolver.addAllComponents` 行 190 在扫描/提交阶段注册（行 194-197） | 解析不修改 PKMS 全局状态，可并行；注册持 `mLock` 串行 |

**本轮过关标准**：合上文档，能用「验货」比喻讲清「分流 → 读封面 → 顶层标签 → application 组件 → 注册」的顺序，并说出「解析阶段为什么不做签名校验」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住至少 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：解析阶段会校验 APK 签名吗？签名信息从哪来？
   - **答**：不会。`ParsingPackageUtils` 注释明确「does not perform signature verification」（行 395-396）；签名由 `getSigningDetails` 或 `ApkSignatureVerifier` 单独做，`preparePackageLI` 里会调 `getSigningDetails`（`InstallPackageHelper.java:1187`）（Q5、1.2 节第 5 点）。
   - **源码证据**：1.2 节第 5 点、Q5、8.1 节第 2 条。
2. **追问**：为什么 `<application>` 要单独分支，不能和其他标签一样塞进 `parseBaseApkTag`？
   - **答**：`<application>` 包含所有组件，逻辑量远大于其他顶层标签；`parseBaseApkTags` 对它单独分支（行 942-952），其余走 `parseBaseApkTag` 行 955；组件再按 `parseBaseApplication` 行 1870 内 activity/receiver/service/provider 分发（行 2107-2153），且 activity 与 receiver 复用 `parseActivityOrReceiver`（行 2112-2115）。
   - **源码证据**：2.4、2.5、2.6 节、Q4。
3. **追问**：组件解析完为什么不能直接 `add` 到全局索引，而要等 `ComponentResolver`？
   - **答**：解析只操作局部对象、可并行；`ComponentResolver.addAllComponents` 行 190 持 `mLock` 串行注册（行 194-197），Activity 的 intent-filter 还要锁外 `adjustPriority`（行 209）与系统包比较优先级，锁内做不完或可能重入。`android:order` 在解析时记录（行 2120 的 `hasActivityOrder`），注册时调整（Q8、Q9）。
   - **源码证据**：2.6、2.7 节、第 3 章评述、Q8、Q9。
4. **追问**：没有 `<queries>` 会发生什么？未知标签会崩吗？
   - **答**：Android 11 起包可见性受限，App 要在 `<queries>` 里声明想查询的包/Intent，解析在 `parseBaseApkTag` 的 `TAG_QUERIES` 分支（行 1057-1058），查询时 `AppsFilter` 根据声明放行，否则 `queryIntentActivities` 可能返回空（Q7）；未知标签走 `ParsingUtils.unknownTag`（行 1059-1060），严格模式报错、兼容模式告警并跳过（Q6）。
   - **源码证据**：2.5 节、Q6、Q7、1.2 节第 4 点。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「Manifest 可以用普通 XML 解析器读」→ 错。APK 里是 AXML，必须用 `Resources` 读（8.1 节第 1 条、Q1）。
- **反例 2**：「解析阶段会校验签名」→ 错。签名是独立步骤（8.1 节第 2 条、Q5）。
- **反例 3**：「split 和单 APK 走同一条解析路径」→ 错。目录扫描与单 APK 走不同路径（8.1 节第 3 条、2.1 节）。
- **反例 4**：「解析过程中就会把组件注册进索引」→ 错。注册在扫描/提交阶段（8.1 节第 4 条、2.7 节）。
- **反例 5**：「解析失败一定是 APK 损坏」→ 也可能是 split 不一致、未知标签严格模式、资源引用错误（8.4 节陷阱）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `parsePackage`（行 371）三条分流与 `parseClusterPackage`（行 398）的 Lite 解析顺序 → 回看 2.1、2.2、Q2、Q3。
2. 把 `parseBaseApkTags`（行 913）与 `parseBaseApkTag`（行 1009）的职责说反 → 回看 2.4、2.5。
3. 说不清 `addAllComponents` 行 190 锁内注册与锁外 `adjustPriority` 行 209 的原因 → 回看 2.7、Q8、Q9。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清包解析，并能把「分流 → 快速 Lite 预检 → 主体解析 → 延迟错误 → 独立注册」迁移到其他解析/加载场景。

**三句话压缩版**：
1. **是什么**：包解析是把 APK 内的 AXML 说明书读成内存对象 `ParsingPackage` 的过程，入口是 `ParsingPackageUtils.parsePackage` 行 371，负责包级属性、权限、uses-sdk、`<queries>` 与四大组件，不负责签名校验。
2. **怎么走**：`parsePackage` 行 371 → 目录 `parseClusterPackage` 行 398（先 `parseClusterPackageLite` 行 409 → `parseBaseApk` 行 646 → `parseSplitApk` 行 456）或单包 `parseMonolithicPackage` 行 480 → `parseBaseApkTags` 行 913 → `parseBaseApkTag` 行 1009 / `parseBaseApplication` 行 1870 → 组件解析（行 2112 / 2131 / 2144）→ 扫描/提交阶段 `ComponentResolver.addAllComponents` 行 190。
3. **为什么/边界**：AXML 依赖 `Resources`；延迟错误保兼容；未知标签走 `unknownTag` 行 1059；解析只产出对象可并行，注册持锁串行；AXML 二进制格式、资源内部实现、签名校验属边界之外（第 6 章）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部画分流菱形：`parsePackage 371` → 左「目录：`parseClusterPackage 398` → Lite `409` → base `646` → split `456`」，右「单包：`parseMonolithicPackage 480`」；汇合到 `parseBaseApk` 行 669 `obtainAttributes` → `parseBaseApkTags 913`，向下分两支：`parseBaseApkTag 1009`（权限/sdk/queries 1057/unknownTag 1059）与 `parseBaseApplication 1870`（activity/receiver 2112、service 2131、provider 2144）；右侧画 `getSigningDetails` 独立分支，下方画 `ComponentResolver.addAllComponents 190`（锁内 194-197、锁外 adjustPriority 209）。

**迁移题（换场景仍用同一框架）**：
- 问题：如果产品要求为某类组件新增一种自定义 Manifest 子标签并让它可被 Intent 查询，需要改解析链的哪几处？
- 参考思路：在 `parseBaseApplication` 的组件 switch 里识别新标签并解析成对象加入 `ParsingPackage`；若属于顶层声明则加到 `parseBaseApkTag` 分发；组件要可查询必须进入 `ComponentResolver.addAllComponents` 的索引注册；若涉及包可见性声明则走 `TAG_QUERIES` 分支。注意不要放在签名校验步骤里，且要处理兼容模式下的未知标签语义。
- **参考思路的正确性提示**：新增组件类型的完整字段校验、索引结构与 `AppsFilter` 细节本文只在边界与关联模块点出，落地前需核实 `07_intent` 与对应源码。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，默写解析主链与至少 8 个行号锚点（行 371、398、646、913、1009、1870、2112、190）。
2. 解释「解析阶段为什么不做签名校验」，并说明签名由谁在何时调用（`getSigningDetails` 行 1187）。
3. 给定「Manifest 新增一个标签后旧设备装不上/新设备查询不到组件」，用「unknownTag 兼容模式 + `<queries>` 可见性 + 注册阶段」三要素给出排查顺序。

**回到原文补课路径**：
- 入口分流与 split：回看 2.1、2.2、Q1、Q2、Q3。
- 顶层标签与 `<application>`：回看 2.3-2.6、Q4-Q7。
- 组件注册与查询衔接：回看 2.7、Q9、8.5 节；关联专题见第 7 章。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
