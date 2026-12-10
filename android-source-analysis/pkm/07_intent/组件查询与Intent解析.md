# 组件查询与 Intent 解析（功能 07）

> 导航：[总目录](../../README.md) · [PKMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/base/services/core/java/com/android/server/pm/ComputerEngine.java`、`frameworks/base/services/core/java/com/android/server/IntentResolver.java`、`.../pm/AppsFilterBase.java`、`.../pm/AppsFilterImpl.java`、`frameworks/base/core/java/android/content/IntentFilter.java`、`android/content/pm/PackageManager.java`。
> 一句话摘要：`startActivity` 之前的「这个 Intent 谁能接」由 PKMS 的快照 `ComputerEngine` 回答：它用 `IntentResolver` 按 action/category/type/scheme 建索引并匹配，用 `AppsFilter` 做包可见性过滤，再按 priority/优先级排序；AMS 只拿结果，不自己解析。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Intent 解析回答三个问题：

1. **显式 Intent**：指定 `ComponentName`，直接查该组件是否存在、是否 exported/有权限。
2. **隐式 Intent**：只给 action/category/data，PKMS 在所有已注册组件中匹配 `IntentFilter`。
3. **结果过滤**：按调用者 UID 做包可见性（package visibility）过滤，按 priority 排序，按 `MATCH_*` flags 决定是否包含默认/直启/instant 组件。

核心类：

| 类 | 角色 |
|---|---|
| `ComputerEngine` | PKMS 的只读快照，提供 `queryIntentActivitiesInternal`（`:513`）、`queryIntentServicesInternal`（`:641`） |
| `IntentResolver` | 通用 Intent 索引与匹配器，`queryIntent`（`IntentResolver.java:453`）、`buildResolveList`（`:440`） |
| `AppsFilterBase` | 包可见性过滤，`shouldFilterApplication`（`:313`） |
| `IntentFilter` | 组件声明的过滤器，`getPriority`（`:540`） |
| `PackageManager` | `MATCH_*` flags 定义（`:735`、`:737`、`:740`） |

### 1.2 为什么（Why）——6 个设计要点

1. **读写分离**：`ComputerEngine` 是 `Computer` 的快照，查询不加 PKMS 主锁；安装/卸载时生成新快照，查询侧无锁读取。
2. **索引化匹配**：`IntentResolver` 为 action/category/scheme/type 建多级索引，避免每次遍历所有组件。
3. **包可见性**：Android 11+ 限制 App 能看到哪些包；`AppsFilterBase.shouldFilterApplication`（`:313`）在结果返回前过滤。
4. **优先级排序**：同名 action 的多个组件按 `IntentFilter` priority 排序，系统应用/默认应用有额外加权。
5. **flags 控制语义**：`MATCH_DEFAULT_ONLY`（`PackageManager.java:737`）只返回带 CATEGORY_DEFAULT 的组件；`MATCH_DIRECT_BOOT_*` 控制直启模式。
6. **显式与隐式分流**：显式 Intent 直接查组件，隐式才走索引；这样 `startActivity` 的常见显式跳转不必全表匹配。

### 1.3 怎么做（How）

一句话：**AMS 调 `PackageManagerInternal.resolveIntent`/`queryIntentActivities` → `ComputerEngine` 取当前快照 → 显式 Intent 查组件，隐式 Intent 交给 `IntentResolver.queryIntent` → `buildResolveList` 逐条匹配 → `AppsFilter` 过滤不可见包 → `filterResults`/`sortResults` 排序 → 返回 `ResolveInfo` 列表**。

```mermaid
graph LR
    AMS["AMS 或 App"]
    CE["ComputerEngine 快照"]
    IR["IntentResolver"]
    AF["AppsFilter 可见性"]
    RI["ResolveInfo 列表"]
    AMS --> CE
    CE -->|显式| CE
    CE -->|隐式| IR
    IR --> AF --> RI
    CE --> RI
```

**评述**：图里「显式」与「隐式」是两条分支；显式查询也会经过 `AppsFilter` 与权限检查，不是「指定了组件就一定返回」。

### 1.4 匹配维度总图

```mermaid
graph TD
    I["Intent action category data"]
    A["action 索引"]
    C["category 索引"]
    T["type 与 scheme 索引"]
    F["IntentFilter 匹配"]
    P["priority 排序"]
    V["包可见性过滤"]
    I --> A --> F
    I --> C --> F
    I --> T --> F
    F --> P --> V
```

---

## 2. 核心代码剖析

### 2.1 知识点一：ComputerEngine 是查询快照

```java
// frameworks/base/services/core/java/com/android/server/pm/ComputerEngine.java 行 182、513-540 实测
public class ComputerEngine implements Computer {                    // 行 182
    public final @NonNull List<ResolveInfo> queryIntentActivitiesInternal(Intent intent,
            String resolvedType, @PackageManager.ResolveInfoFlagsBits long flags,
            @PackageManagerInternal.PrivateResolveFlags long privateResolveFlags,
            int filterCallingUid, int userId, boolean resolveForStart,
            boolean allowDynamicSplits) {                            // 行 513
        if (!mUserManager.exists(userId)) return Collections.emptyList(); // 行 518
        final String instantAppPkgName = getInstantAppPackageName(filterCallingUid);
        enforceCrossUserPermission(Binder.getCallingUid(), userId,
                false, false, "query intent activities");            // 行 520
        // ... 处理 selector、显式组件、flags
    }
}
```

**描述**：`ComputerEngine` 持有包/组件/权限的只读快照，查询时不需要拿 PKMS 的 `mLock`。它先校验用户存在与跨用户权限，再处理 selector、显式组件、`MATCH_*` flags，最后进入 `queryIntentActivitiesInternalBody`（`:746`）。

**为什么**：`startActivity`、`bindService`、`sendBroadcast` 都高频查询；如果每次都锁 PKMS，安装/卸载会与查询互相阻塞。快照 + 无锁读是 Android 10 之后的核心优化。

### 2.2 知识点二：显式与隐式分流

```java
// frameworks/base/services/core/java/com/android/server/pm/ComputerEngine.java 行 540-560 实测
if (comp != null) {
    final ActivityInfo ai = getActivityInfo(comp, flags, userId);   // 行 541
    if (ai != null) {
        // 显式组件：检查 instant app、可见性、权限
    }
} else {
    // 隐式 Intent：走 IntentResolver
}
```

**描述**：显式 Intent 指定了 `ComponentName`，直接查该组件；隐式 Intent 才需要遍历 `IntentFilter`。显式路径仍要做包可见性、exported、权限检查，不能因为「指定了组件」就跳过。

**为什么**：显式跳转是最常见路径，直接查组件比全表匹配快一个量级；但安全校验不能省，否则恶意 App 可以显式启动未导出组件。

### 2.3 知识点三：IntentResolver 的索引与匹配

```java
// frameworks/base/services/core/java/com/android/server/IntentResolver.java 行 428-465 实测
public List<R> queryIntentFromList(@NonNull Computer computer, Intent intent,
        String resolvedType, boolean defaultOnly, ArrayList<ArrayList<F>> listCut,
        int userId, long customFlags) {                              // 行 428
    // ...
    for (int i = 0; i < N; ++i) {
        buildResolveList(computer, intent, categories, debug, defaultOnly, resolvedType, scheme,
                listCut.get(i), resultList, userId, customFlags);    // 行 440
    }
    filterResults(resultList);                                       // 行 443
    sortResults(resultList);
    return resultList;
}

protected final List<R> queryIntent(@NonNull PackageDataSnapshot snapshot, Intent intent,
        String resolvedType, boolean defaultOnly, @UserIdInt int userId, long customFlags) {
    String scheme = intent.getScheme();
    ArrayList<R> finalList = new ArrayList<R>();                     // 行 457
    // 选择 action/type/scheme 索引
}
```

**描述**：`IntentResolver` 维护多组索引：按 action、category、scheme、MIME type。`queryIntent` 先根据 Intent 选择候选集合（`firstTypeCut`/`secondTypeCut`/`thirdTypeCut`/`schemeCut`），再对每个候选调用 `buildResolveList` 做完整匹配，最后 `filterResults` 与 `sortResults`。

**为什么**：如果每次遍历所有组件，几万个包会不可接受；索引把候选集缩小到几十/几百条。`filterResults` 是子类可覆写的钩子，`sortResults` 负责 priority 排序。

**图**：

```mermaid
flowchart TD
    Q["queryIntent"] --> S{"有 scheme"}
    S -->|是| SC["scheme 索引"]
    S -->|否| T{"有 type"}
    T -->|是| TC["type 索引"]
    T -->|否| AC["action 索引"]
    SC --> B["buildResolveList 逐条匹配"]
    TC --> B
    AC --> B
    B --> F["filterResults"]
    F --> O["sortResults"]
```

### 2.4 知识点四：priority 与排序

```java
// frameworks/base/core/java/android/content/IntentFilter.java 行 529-545 实测
public final void setPriority(int priority) { ... }                 // 行 529
public final int getPriority() { ... }                              // 行 540
```

**描述**：`IntentFilter` 的 `android:priority` 决定隐式匹配的优先级；`IntentResolver.sortResults` 按 priority 降序，同 priority 再按系统应用/默认应用等规则排序。显式 Intent 不走 priority。

**为什么**：同一 action 可能有浏览器、应用商店、厂商应用等多个处理者；priority 让系统应用/默认应用优先，同时保留用户选择（`ResolverActivity`）。

**注意**：priority 只在「多个匹配」时有意义；如果只有一个匹配，直接返回。priority 不能跨用户/跨包可见性「越权」。

### 2.5 知识点五：AppsFilter 的包可见性过滤

```java
// frameworks/base/services/core/java/com/android/server/pm/AppsFilterBase.java 行 313-340 实测
public boolean shouldFilterApplication(PackageDataSnapshot snapshot, int callingUid,
        @Nullable Object callingSetting, PackageStateInternal targetPkgSetting, int userId) {
    int callingAppId = UserHandle.getAppId(callingUid);
    if (callingAppId < Process.FIRST_APPLICATION_UID
            || targetPkgSetting.getAppId() < Process.FIRST_APPLICATION_UID
            || callingAppId == targetPkgSetting.getAppId()) {
        return false;                                                // 行 320-323 系统/同 App 不滤
    } else if (Process.isSdkSandboxUid(callingAppId)) {
        // SDK sandbox 只允许 forcequeryable/隐式可见
        return !isForceQueryable(targetPkgSetting.getAppId())
                && !isImplicitlyQueryable(callingUid, targetUid);     // 行 328-329
    }
    if (mCacheReady) {
        if (!shouldFilterApplicationUsingCache(callingUid,
                targetPkgSetting.getAppId(), userId)) {
            return false;                                            // 行 331-335 缓存命中
        }
    }
    // ... 查 queries/visibleTo 关系
}
```

**描述**：`AppsFilter` 决定「调用者能不能看见目标包」。系统 UID、同 App、同 UID 直接可见；SDK sandbox 只允许 forcequeryable/隐式可见；其余包按 `<queries>` 声明、`visibleTo`、系统白名单判断。结果有缓存，安装/卸载时失效。

**为什么**：Android 11 的包可见性限制防止 App 枚举全部安装包；如果不做过滤，`queryIntentActivities` 会泄露用户装了哪些 App。

**易错点**：`queries` 只影响「查询」，不影响「启动」；即使看不见，显式启动仍可能成功（取决于 exported/权限）。

### 2.6 知识点六：MATCH_* flags 的语义

```java
// frameworks/base/core/java/android/content/pm/PackageManager.java 行 735-742 实测
MATCH_ALL,                       // 行 735
MATCH_DEFAULT_ONLY,              // 行 737
MATCH_DIRECT_BOOT_AUTO,          // 行 740
MATCH_DIRECT_BOOT_AWARE,         // 行 741
MATCH_DIRECT_BOOT_UNAWARE,       // 行 742
```

**描述**：

- `MATCH_DEFAULT_ONLY`：只返回带 `CATEGORY_DEFAULT` 的组件；`startActivity` 隐式启动默认带这个 flag。
- `MATCH_ALL`：包含所有匹配，常用于 `queryIntentActivities` 做展示。
- `MATCH_DIRECT_BOOT_*`：控制直启模式（Direct Boot）下是否包含 aware/unaware 组件。

**为什么**：同一个 Intent 在不同 API 下语义不同；`startActivity` 需要「用户可启动」的默认组件，`queryIntentActivities` 需要「全部可见」的组件。flags 把「匹配」与「使用场景」解耦。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant AMS as AMS 或 App
    participant CE as ComputerEngine
    participant IR as IntentResolver
    participant AF as AppsFilter
    AMS->>CE: queryIntentActivitiesInternal
    CE->>CE: 校验用户 跨用户 selector flags
    alt 显式组件
        CE->>CE: getActivityInfo 组件
    else 隐式 Intent
        CE->>IR: queryIntent
        IR->>IR: 选择索引与 buildResolveList
    end
    CE->>AF: shouldFilterApplication 逐条过滤
    AF-->>CE: 可见或不可见
    CE-->>AMS: ResolveInfo 列表
```

**评述**：过滤发生在「匹配之后、返回之前」；所以 `IntentResolver` 可能先匹配到大量组件，再被 `AppsFilter` 砍掉。调试「为什么查不到」时，先看匹配，再看可见性。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. `startActivity` 时 PKMS 怎么找到目标 Activity？
**常考厂商**：小米 / OPPO
**考点**：Intent 解析主链
**答案**：
- 显式 Intent 直接 `getActivityInfo`（`ComputerEngine.java:541`）；隐式走 `IntentResolver.queryIntent`（`IntentResolver.java:453`）。
- 结果经 `AppsFilter.shouldFilterApplication`（`:313`）过滤，再排序返回。
- **加分项**：`startActivity` 默认带 `MATCH_DEFAULT_ONLY`（`PackageManager.java:737`）。

### Q2. 显式 Intent 和隐式 Intent 的解析差异？
**常考厂商**：字节 / 腾讯
**考点**：两条分支
**答案**：
- 显式指定 `ComponentName`，直接查组件，不做 action/type 索引匹配。
- 隐式按 action/category/type/scheme 走 `IntentResolver` 多级索引。
- 两者都要做 exported、权限、包可见性检查。
- **加分项**：显式启动未导出组件会抛 `SecurityException`。

### Q3. `IntentResolver` 为什么快？
**常考厂商**：阿里 / 美团
**考点**：索引
**答案**：
- 按 action、category、scheme、type 建多组索引，`queryIntent` 先选候选集合（`IntentResolver.java:453` 起）。
- 只对候选调用 `buildResolveList`（`:440`）做完整匹配，避免全表遍历。
- `filterResults`/`sortResults` 做最终过滤与排序。
- **加分项**：索引在包安装/卸载时增量维护。

### Q4. priority 什么时候生效？
**常考厂商**：华为 / 荣耀
**考点**：IntentFilter 排序
**答案**：
- 只在隐式 Intent 有多个匹配时生效；`IntentFilter.getPriority`（`IntentFilter.java:540`）。
- `sortResults` 按 priority 降序，同 priority 再看系统/默认应用规则。
- 显式 Intent 不走 priority。
- **加分项**：priority 不能突破包可见性与权限。

### Q5. Android 11 包可见性怎么影响查询？
**常考厂商**：字节 / 快手
**考点**：AppsFilter
**答案**：
- `AppsFilterBase.shouldFilterApplication`（`:313`）在结果返回前过滤不可见包。
- 系统 UID、同 App、同 UID 直接可见；其余按 `<queries>`、`visibleTo`、系统白名单。
- 结果有缓存，安装/卸载时失效。
- **加分项**：看不见不代表不能显式启动，exported/权限仍决定能否启动。

### Q6. `MATCH_DEFAULT_ONLY` 和 `MATCH_ALL` 有什么区别？
**常考厂商**：vivo / 传音
**考点**：flags
**答案**：
- `MATCH_DEFAULT_ONLY`（`PackageManager.java:737`）只返回带 `CATEGORY_DEFAULT` 的组件，`startActivity` 默认用它。
- `MATCH_ALL`（`:735`）返回所有匹配，常用于 `queryIntentActivities` 展示。
- **加分项**：还有 `MATCH_DIRECT_BOOT_*` 控制直启模式。

### Q7. 为什么查询结果要经过 AppsFilter，而不是在索引里直接排除？
**常考厂商**：腾讯 / 阿里
**考点**：可见性与性能
**答案**：
- 索引是全局的，可见性依赖调用者 UID/包关系，不能提前固化到索引。
- 先匹配再过滤，可以用缓存复用匹配结果；`AppsFilter` 有 `mCacheReady` 快路径（`:331`）。
- **加分项**：安装/卸载会失效缓存，避免脏读。

### Q8. `queryIntentActivities` 和 `resolveActivity` 有什么区别？
**常考厂商**：小米 / 美团
**考点**：查询 vs 解析
**答案**：
- `queryIntentActivities` 返回所有匹配的 `ResolveInfo` 列表。
- `resolveActivity` 返回最佳匹配（通常第一条），没有匹配返回 null。
- 两者都经过 `ComputerEngine` 与 `AppsFilter`，flags 决定匹配范围。
- **加分项**：`resolveActivity` 不保证唯一，多匹配时可能需要 `ResolverActivity`。

### Q9. 组件被禁用/停止后还能查到吗？
**常考厂商**：OPPO / vivo
**考点**：组件状态
**答案**：
- 禁用组件默认不参与匹配；`PackageUserState` 的 enabled/disabled 状态影响 `getActivityInfo` 与索引结果。
- `MATCH_DISABLED_COMPONENTS` 等 flags 可以包含禁用组件（用于设置页展示）。
- **加分项**：stopped 状态主要影响隐式广播，不直接等于组件不可查。

### Q10. 为什么查询要强调 `Computer` 快照？
**常考厂商**：字节 / 腾讯
**考点**：并发与一致性
**答案**：
- `ComputerEngine` 是只读快照，查询不加 PKMS 主锁，避免与安装/卸载互相阻塞。
- 同一次查询内看到一致的包集合；安装完成后生成新快照。
- **加分项**：快照不是「实时」，刚安装的包可能要等新快照才能被查到。

---

## 5. 新手阅读指引

#### 第 1 步：先看查询入口
- **读什么**：`ComputerEngine.java:513`、`:641`。
- **为什么读**：这是 Activity/Service 查询的总入口。
- **答案要点**：先校验用户/跨用户/selector，再分流显式/隐式。
- **自测问题**：显式 Intent 还会走 IntentResolver 吗？

#### 第 2 步：读索引匹配
- **读什么**：`IntentResolver.java:428-465`、`:612`。
- **为什么读**：理解为什么查询不需要遍历所有包。
- **答案要点**：多级索引选候选，`buildResolveList` 完整匹配，`filterResults` 收尾。
- **自测问题**：action 和 type 哪个先选索引？

#### 第 3 步：读可见性过滤
- **读什么**：`AppsFilterBase.java:313-340`。
- **为什么读**：Android 11 之后「查不到」最常见的原因。
- **答案要点**：系统/同 App 直接可见；其余按 queries/visibleTo；有缓存。
- **自测问题**：看不见的包还能显式启动吗？

#### 第 4 步：读 flags 与排序
- **读什么**：`PackageManager.java:735-742`、`IntentFilter.java:540`。
- **为什么读**：决定返回哪些组件、谁排第一。
- **答案要点**：DEFAULT_ONLY/ALL/直启；priority 只在多匹配时生效。
- **自测问题**：`startActivity` 默认带哪个 flag？

#### 动手验证
```bash
adb shell cmd package resolve-activity --brief -a android.intent.action.VIEW -d https://example.com
adb shell cmd package query-activities -a android.intent.action.MAIN -c android.intent.category.LAUNCHER
adb shell dumpsys package <包名> | grep -A20 "Activity Resolver Table"
adb shell dumpsys package queries
```

---

## 6. 边界说明

**深入分析**：
- `ComputerEngine` 查询入口、`IntentResolver` 索引与匹配、`AppsFilter` 可见性、priority/flags 语义。

**简要说明**：
- AMS 如何用 `ResolveInfo` 启动进程/组件，见 AMS 专题。
- `ResolverActivity` 的多候选 UI 不在本文范围。
- Domain verification（App Links）与 Intent 解析有交集，但验证流程在 `DomainVerificationManagerInternal`，本文只提边界。

**明确不做**：
- 不把「查询到」等同于「能启动」；exported、权限、AppOps 仍可能拒绝。
- 不猜测厂商 `<queries>` 白名单，只讲机制。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["PKMS Intent 解析"]
    SELF --> AMS["AMS 启动组件"]
    SELF --> WMS["WMS 窗口与任务"]
    SELF --> APP["应用进程 queryIntentActivities"]
    SELF --> AF["AppsFilter 包可见性"]
    SELF --> IR["IntentResolver 索引"]
    SELF --> SET["Settings 组件状态"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| AMS | `startActivity`/`bindService` 解析 | `ActivityStarter`、`PackageManagerInternal` | 启动组件、创建任务 |
| WMS | 启动后的窗口/任务 | `ActivityRecord`、`Task` | 窗口与任务管理 |
| 应用进程 | `queryIntentActivities`/`resolveActivity` | `PackageManager` API | App 自查能力 |
| AppsFilter | 包可见性 | `AppsFilterBase.java:313` | 过滤不可见包 |
| IntentResolver | 索引与匹配 | `IntentResolver.java:453` | 组件匹配 |
| Settings | 组件 enabled/disabled | `PackageUserStateImpl.java:47` | 组件状态持久化 |

**逐模块业务说明**：
- **AMS**：PKMS 只回答「谁能接」，AMS 决定「怎么启动、放哪个任务、要不要新建进程」。
- **WMS**：Intent 解析结果影响 `ActivityRecord` 的任务/显示归属，但窗口创建在 WMS。
- **应用进程**：`queryIntentActivities` 受包可见性限制；App 看不到的包不会出现在结果里。
- **AppsFilter**：把「全局索引」裁剪成「调用者可见」，是 Android 11 包可见性的核心。
- **IntentResolver**：维护 action/category/scheme/type 索引，负责匹配与排序。
- **Settings**：组件 disabled/enabled 状态影响匹配；`PackageUserState` 是 per-user 的。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把查询当启动**：查到 `ResolveInfo` 不代表能启动，exported/权限/AppOps 仍可能拒绝。
2. **忽略包可见性**：Android 11 后「查不到」多数是 `AppsFilter`，不是组件没注册。
3. **以为 priority 能越权**：priority 只影响排序，不能突破可见性/权限。
4. **把显式 Intent 当免检**：显式启动同样检查 exported/权限。
5. **忘记 `MATCH_DEFAULT_ONLY`**：隐式 `startActivity` 默认只要带 DEFAULT 的组件。

### 8.2 调试入口

```bash
# 解析 Activity
adb shell cmd package resolve-activity --brief -a android.intent.action.VIEW -d https://example.com
# 查询所有匹配
adb shell cmd package query-activities -a android.intent.action.MAIN -c android.intent.category.LAUNCHER
# 包可见性
adb shell dumpsys package queries
# 组件表
adb shell dumpsys package <包名> | grep -A30 "Activity Resolver Table"
```

### 8.3 版本差异

- Android 11 引入包可见性，`AppsFilter` 成为查询必经之路；更早版本默认可见全部包。
- Android 13 的 `ComputerEngine` 已是查询主入口，`PackageManagerService` 只负责快照生成与写入。
- `MATCH_DIRECT_BOOT_*` 在 Android 7+ 引入，用于 Direct Boot。

### 8.4 面试陷阱

- **陷阱**：「隐式 Intent 一定弹选择框」——只有一个匹配时直接启动。
- **陷阱**：「priority 高就一定能启动」——还要看 exported/权限/可见性。
- **高分思路**：先讲快照与索引，再讲可见性过滤，最后讲 flags 与排序。

### 8.5 与其他专题的衔接

- 包安装后组件如何注册见 `02_install`、`04_parse`。
- 组件状态与多用户见 `09_update_multiuser`。
- 权限校验见 `06_permission`。
- AMS 启动流程见 `../ams/01_launch`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../18_debugging/PKMS调试手册.md)。
