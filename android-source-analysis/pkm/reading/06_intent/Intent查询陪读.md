# 组件查询与 Intent 解析 · 源码陪读

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`pkm/07_intent/组件查询与Intent解析.md`](../../07_intent/组件查询与Intent解析.md)
> **前置知识**：知道 `Intent`、`IntentFilter`、`ResolveInfo`；理解 `exported`、`priority`、`category`；用过 `adb shell cmd package resolve-activity`。
> **预计时长**：2 小时（Stage 1 约 25 分钟，Stage 2 约 45 分钟，Stage 3 约 30 分钟，Stage 4 约 20 分钟）。
> **源码基线**：Android 13 / TP1A，MTK 定制分支。行号均实测。

**关键行号速查表**：

| 环节 | 位置 | 核实行号 |
|---|---|---|
| `ComputerEngine` | `.../pm/ComputerEngine.java` | 182 |
| `queryIntentActivitiesInternal` | 同上 | 513 |
| `queryIntentServicesInternal` | 同上 | 641 |
| `queryIntentActivitiesInternalBody` | 同上 | 746 |
| `IntentResolver` | `frameworks/base/services/core/java/com/android/server/IntentResolver.java` | 53 |
| `buildResolveList` | 同上 | 440 |
| `queryIntent` | 同上 | 453 |
| `filterResults` / `sortResults` | 同上 | 543 / 544 |
| `AppsFilterBase.shouldFilterApplication` | `.../pm/AppsFilterBase.java` | 313 |

```mermaid
graph TD
    Q["queryIntentActivitiesInternal 行513"]
    BODY["queryIntentActivitiesInternalBody 行746"]
    CR["ComponentResolver.queryActivities"]
    IR["IntentResolver.queryIntent 行453"]
    BRL["buildResolveList 行440"]
    FIL["filterResults 与 sortResults 行543-544"]
    AF["AppsFilter 行313"]
    Q --> BODY --> CR --> IR --> BRL --> FIL
    FIL --> AF
```

**看图要点**：查询不是线性扫所有组件，而是先用 `IntentResolver` 的索引做「类型/action/scheme 切片」，再逐条 `buildResolveList` 匹配，最后过滤与排序。

---

## Stage 1：`ComputerEngine` 的两个入口

**打开**：`ComputerEngine.java` 行 **182**（类）、**513**（`queryIntentActivitiesInternal`）、**641**（`queryIntentServicesInternal`）、**746**（`queryIntentActivitiesInternalBody`）。

**先看什么（带着问题）**：`queryIntentActivitiesInternal` 为什么有多个重载？带 `pkgName` 与不带 `pkgName` 的分支有什么区别？

**答案要点（读完核对）**：

1. `ComputerEngine`（行 182）是 PKMS 的「只读查询引擎」，基于 `PackageDataSnapshot` 做一致性查询，不直接改状态。
2. `queryIntentActivitiesInternal`（行 513）是 Activity 查询入口，最终调到 `queryIntentActivitiesInternalBody`（行 746）。
3. `queryIntentServicesInternal`（行 641）是 Service 查询入口，结构类似。
4. `queryIntentActivitiesInternalBody` 在 `pkgName == null` 时走全局查询（行 754），否则只查指定包（行 827-830）；后者常用于「这个包有没有这个组件」。
5. 全局查询还会处理跨用户/跨 profile 的 Intent（行 755-826）、Instant App（行 773）、Web URI 的 domain preferred（行 780-818）。

**自测问题**：
- 为什么查询要基于 `PackageDataSnapshot`，而不是直接读 `mPackages`？
- `resolveForStart` 与普通查询有什么区别？

---

## Stage 2：`IntentResolver` 的索引与切片

**打开**：`IntentResolver.java` 行 **53**（类）、**453-545**（`queryIntent`）、**440**（`buildResolveList`）。

**先看什么（带着问题）**：`queryIntent` 里的 `firstTypeCut`、`secondTypeCut`、`thirdTypeCut`、`schemeCut` 分别是什么？为什么 MIME 类型要分「精确/通配/`*/*`」三档？

**答案要点（读完核对）**：

1. `IntentResolver`（行 53）为每种 filter 建索引：`mTypeToFilter`、`mWildTypeToFilter`、`mBaseTypeToFilter`、`mSchemeToFilter`、`mActionToFilter`、`mTypedActionToFilter`。
2. `queryIntent`（行 453）先按 `resolvedType` 切片：精确类型（行 482）、通配子类型（行 484）、基础类型（行 489）、`*/*`（行 497）。
3. 有 scheme 时取 `mSchemeToFilter`（行 513）；没有 MIME/scheme 但有 action 时取 `mActionToFilter`（行 521）。
4. 每个切片调 `buildResolveList`（行 440）逐条匹配 action、category、data（scheme/authority/path）、type。
5. 最后 `filterResults`（行 543）做可见性/权限过滤，`sortResults`（行 544）按 priority、preferred、direct boot 等排序。

**自测问题**：
- 为什么 `*/*` 类型要单独走 `mTypedActionToFilter`？
- `category` 不匹配时，filter 会被直接淘汰吗？

---

## Stage 3：可见性、跨 profile 与优先级

**打开**：`ComputerEngine.java` 行 **746-830**；`AppsFilterBase.java` 行 **313**（`shouldFilterApplication`）；`IntentResolver.java` 行 **543-544**。

**先看什么（带着问题）**：为什么同一个 Intent，不同 App 查到的结果可能不同？`exported=false` 的组件会不会出现在结果里？跨 profile 的结果怎么排序？

**答案要点（读完核对）**：

1. `AppsFilterBase.shouldFilterApplication`（行 313）按 callingUid 判断「调用者能否看见目标包」；被过滤的包不会出现在结果里。
2. `exported=false` 的组件默认不参与跨包解析；同包/同 uid 查询才可能看到。
3. 跨 profile 查询由 `getMatchingCrossProfileIntentFilters`（行 755）与 `queryCrossProfileIntents`（行 777）处理；Web URI 还要走 domain preferred（行 780-818）。
4. 排序在 `sortResults`（行 544）：priority 高者优先；同 priority 时按 preferred activity、direct boot、系统应用等规则。
5. `defaultOnly=true` 只返回默认处理者；`MATCH_DEFAULT_ONLY` 与 `CATEGORY_DEFAULT` 配合使用。

**自测问题**：
- 两个 App 都声明同一个 action，priority 相同，点开链接时谁被选中？
- 为什么 `queryIntentActivities` 查不到某个 `exported=true` 的组件？

---

## Stage 4：调试与验证

**打开**：`ComputerEngine.java` 行 **513 / 641 / 746**；`PackageManagerShellCommand` 的 `runResolveActivity` 行 **1264**、`runQueryIntentActivities` 行 **1287**、`runQueryIntentServices` 行 **1321**。

**先看什么（带着问题）**：`cmd package resolve-activity` 与 `dumpsys package` 分别能证明什么？如何看某个 Intent 的候选列表与最终选择？

**答案要点（读完核对）**：

1. `adb shell cmd package resolve-activity --brief -a <action> -c <category> -d <uri>` 走 PKMS 查询，输出最终 ResolveInfo。
2. `adb shell cmd package query-activities -a <action>`（若基线支持）列出所有候选；不支持时用 `dumpsys package` 看各包的 `intent-filter`。
3. `dumpsys package <包名>` 的 `Activity Resolver Table` / `Service Resolver Table` 段能看到 filter 注册情况。
4. `adb shell dumpsys activity intents`（AMS 侧）能看到已注册的 Intent 与 preferred。
5. 复现「点了没反应」：先确认 action/category/data 是否完全匹配，再看 exported、permission、direct boot、user。

**自测问题**：
- `resolve-activity` 返回 `No activity found`，但 `dumpsys package` 里有 filter，可能是什么原因？
- 为什么 `CATEGORY_LAUNCHER` 的查询结果与 `CATEGORY_DEFAULT` 不同？

---

### Intent 匹配要素速查

| 要素 | 作用 | 不匹配的后果 |
|---|---|---|
| action | 意图动作 | filter 直接淘汰 |
| category | 附加分类 | 缺少必需 category 时淘汰 |
| data scheme | URI 协议 | scheme 不匹配淘汰 |
| data authority/path | URI 主机与路径 | 精确匹配失败淘汰 |
| MIME type | 数据类型 | 类型/通配不匹配淘汰 |
| exported | 是否允许跨包 | 跨包查询不可见 |
| permission | 调用方权限 | 无权限时不可见/拒绝 |
| priority | 排序权重 | 影响最终选择，不影响匹配 |

**卡点清单**：

- 查询入口是 `ComputerEngine`，不是 `PackageManagerService`；搜 `queryIntentActivitiesInternal` 更准。
- `IntentResolver` 在 `frameworks/base/services/core/java/com/android/server/IntentResolver.java`，不在 `pm/` 目录。
- `buildResolveList` 只做匹配，不做最终排序；排序在 `sortResults`。
- `AppsFilter` 会按 callingUid 隐藏包，导致「同一 Intent 不同 App 结果不同」。
- 本基线是 MTK 定制分支，可能有厂商 Intent 重定向；以实际源码为准。

### 延伸阅读

- 先读专题正文的「2. 核心代码剖析」，再回来看本陪读的 Stage 答案。
- 对照 `pkm/_anchors.md` 的锚点表，自己用 `grep -n` 复核一遍关键行号。
- 动手改一个只读查询/日志，不要直接改持久化逻辑。

**通关标准**：

- 能画出 `ComputerEngine → IntentResolver → buildResolveList → filterResults/sortResults` 的查询链。
- 能解释 MIME 类型三档切片、scheme/action 切片的作用。
- 能用 `cmd package resolve-activity` 与 `dumpsys package` 复现并定位一个 Intent 解析问题。

**回到专题**：看 [`pkm/07_intent/组件查询与Intent解析.md`](../../07_intent/组件查询与Intent解析.md) 的「2. 核心代码剖析」；再读 [`pkm/reading/03_scan_parse/扫描与解析陪读.md`](../03_scan_parse/扫描与解析陪读.md) 理解组件是在扫描阶段如何进入索引的。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
