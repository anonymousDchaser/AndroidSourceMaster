# Intent 优先级与组件过滤完整 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。所有 API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

车机里多个 App 可能声明同一个 `intent-filter`：两个音乐 App 都处理 `ACTION_VIEW`、两个导航都处理 `geo:`、OEM 默认应用与第三方应用竞争。PKMS 的解析结果直接决定「用户点一下会打开谁」。

**功能需求**：

1. 两个测试 App 声明同一个自定义 Action，通过 `android:priority` 控制优先级。
2. 用 `cmd package resolve-activity` / `query-activities` 观察解析结果。
3. 解释 `priority` 只影响「同一类匹配」的排序，不能覆盖显式 Intent。
4. 演示 `exported`、`CATEGORY_DEFAULT`、包可见性对结果的影响。
5. 功能开关 `persist.sys.pkm.demo.intent_priority`，默认关闭。

**非功能需求**：

- 不依赖「改 PKMS 源码」；用标准 Manifest 与查询 API 验证。
- 结果可复现：同一设备、同一查询 flags 下排序稳定。
- 不把「优先级」误当成「默认应用」机制。

## 2. AOSP 原生实现全景

### 2.1 查询入口

```java
// frameworks/base/services/core/java/com/android/server/pm/ComputerEngine.java 行 513-746 实测
public final @NonNull List<ResolveInfo> queryIntentActivitiesInternal(Intent intent, ...) { // 行 513
    ...
}
public final @NonNull List<ResolveInfo> queryIntentServicesInternal(Intent intent, ...) {   // 行 641
    ...
}
public @NonNull QueryIntentActivitiesResult queryIntentActivitiesInternalBody(...) {         // 行 746
    ...
}
```

**描述**：App 调 `PackageManager.queryIntentActivities`，最终到 `ComputerEngine`；它按 `Intent`、`resolvedType`、`flags`、`userId` 找到候选组件，再交给 `IntentResolver` 做匹配与排序。

### 2.2 匹配与排序

```java
// frameworks/base/services/core/java/com/android/server/pm/IntentResolver.java 行 440-543 实测
protected final List<R> queryIntent(@NonNull PackageDataSnapshot snapshot, Intent intent, ...) { // 行 453
    ...
    buildResolveList(computer, intent, categories, debug, defaultOnly, resolvedType,
            scheme, finalList, ...);                                                              // 行 528
    ...
    filterResults(finalList);                                                                     // 行 543
}
```

**描述**：`buildResolveList` 遍历注册表，按 action/category/data 匹配；`filterResults` 做最终过滤。排序主要看 `IntentFilter` 的 priority、具体程度、系统应用偏好等，**不是简单按包名**。

### 2.3 priority 的定义

```java
// frameworks/base/core/java/android/content/IntentFilter.java 行 530-541 实测
public final void setPriority(int priority) {   // 行 529
    mPriority = priority;
}
public final int getPriority() {                // 行 540
    return mPriority;
}
```

```java
// frameworks/base/core/java/android/content/pm/ResolveInfo.java 行 92 实测
public int priority;    // 行 92
```

**描述**：`android:priority` 写在 `<intent-filter>` 上，解析后进入 `IntentFilter.mPriority`，查询结果里对应 `ResolveInfo.priority`。数值越大越优先，但只对「同一查询的候选集」有意义。

### 2.4 包可见性与过滤

```java
// frameworks/base/services/core/java/com/android/server/pm/AppsFilterBase.java 行 313 实测
public boolean shouldFilterApplication(PackageDataSnapshot snapshot, int callingUid, ...) {
    ...
}
```

**描述**：Android 11+ 的包可见性会让「未声明 `<queries>`/未获授权」的应用看不到对方；`AppsFilter` 在查询阶段就把不可见包过滤掉。**看不到 ≠ 没安装**，这是排查时最常见的误判。

### 2.5 查询标志

```java
// frameworks/base/core/java/android/content/pm/PackageManager.java 行 888-973 实测
public static final int MATCH_DISABLED_COMPONENTS = 0x00000200; // 行 888
public static final int MATCH_DEFAULT_ONLY = 0x00010000;        // 行 964
public static final int MATCH_ALL = 0x00020000;                 // 行 973
```

**描述**：`MATCH_DEFAULT_ONLY` 只返回带 `CATEGORY_DEFAULT` 的组件，是 `startActivity` 隐式 Intent 的默认口径；`MATCH_ALL` 放宽过滤。查询结果不同，往往只是 flags 不同。

**解析链路**：

```mermaid
graph LR
    APP["App queryIntentActivities"]
    CE["ComputerEngine 行513"]
    IR["IntentResolver 行453"]
    BRL["buildResolveList 行528"]
    AF["AppsFilter 行313"]
    RI["ResolveInfo 列表"]
    APP --> CE --> IR --> BRL --> AF --> RI
```

**评述**：优先级只是排序因素之一；真正决定「能不能被看到」的是包可见性、exported、category、权限与 flags。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| 同 Action 多 App 排序 | ✅ | `android:priority` + 匹配程度 |
| priority 覆盖显式 Intent | ❌ | 显式 Component 直接命中，不排序 |
| priority 指定默认应用 | ❌ | 默认应用由 Role/DefaultApp 机制决定 |
| 第三方 App 互相可见 | ⚠️ | Android 11+ 受包可见性限制 |
| 未 exported 组件被外部调用 | ❌ | `exported=false` 直接不可见 |
| 运行时改 priority | ❌ | 编译期 Manifest 决定 |

**结论**：priority 是「同场景候选排序」，不是「抢默认应用」；要做默认应用，用 RoleManager/默认应用设置。

## 4. 方案选型

| 方案 | 机制 | 确定性 | 适用 | 风险 |
|---|---|---|---|---|
| A. `android:priority` | IntentFilter 排序 | 中 | 同类候选偏好 | 厂商/系统可能再排序 |
| B. 显式 Component | `setComponent` | 高 | 内部调用 | 耦合包名/类名 |
| C. 默认应用/Role | RoleManager/Settings | 高 | 用户级默认 | 需要用户确认/系统权限 |
| D. `<queries>` + 查询 | 包可见性 | 中 | 第三方互相发现 | 只能看到声明范围 |
| E. 改 PKMS 排序 | 系统定制 | 高 | OEM 强制策略 | 影响全局，风险高 |

**选型结论**：普通偏好用 A；内部调用用 B；默认应用用 C；跨 App 发现补 D；E 只在确有系统级需求时做，并保留开关。

## 5. 完整实现

### 5.1 App A：priority 100

`AndroidManifest.xml`：

```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.intenta">
    <application android:label="IntentA">
        <activity android:name=".HandlerActivity" android:exported="true">
            <intent-filter android:priority="100">
                <action android:name="com.example.action.SHARE"/>
                <category android:name="android.intent.category.DEFAULT"/>
            </intent-filter>
        </activity>
    </application>
</manifest>
```

### 5.2 App B：priority 200

```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.intentb">
    <application android:label="IntentB">
        <activity android:name=".HandlerActivity" android:exported="true">
            <intent-filter android:priority="200">
                <action android:name="com.example.action.SHARE"/>
                <category android:name="android.intent.category.DEFAULT"/>
            </intent-filter>
        </activity>
    </application>
</manifest>
```

> 只写 `priority` 不写 `CATEGORY_DEFAULT`，`startActivity` 的隐式 Intent 通常匹配不到；这是最常见的「明明装了却打不开」原因。

### 5.3 查询代码

```java
// IntentQueryActivity.java
package com.example.intentquery;

import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.os.Bundle;
import android.util.Log;
import java.util.List;

public final class IntentQueryActivity extends Activity {
    private static final String TAG = "IntentQuery";

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        Intent intent = new Intent("com.example.action.SHARE")
                .addCategory(Intent.CATEGORY_DEFAULT);
        PackageManager pm = getPackageManager();

        List<ResolveInfo> all = pm.queryIntentActivities(intent,
                PackageManager.MATCH_ALL);                       // 行 973
        List<ResolveInfo> defaults = pm.queryIntentActivities(intent,
                PackageManager.MATCH_DEFAULT_ONLY);              // 行 964
        for (ResolveInfo ri : all) {
            Log.i(TAG, "all: " + ri.activityInfo.packageName
                    + " priority=" + ri.priority);                // ResolveInfo 行 92
        }
        for (ResolveInfo ri : defaults) {
            Log.i(TAG, "default: " + ri.activityInfo.packageName
                    + " priority=" + ri.priority);
        }
    }
}
```

**说明**：

- `MATCH_ALL` 能看到未带 `CATEGORY_DEFAULT` 的组件；
- `MATCH_DEFAULT_ONLY` 只看到带 `CATEGORY_DEFAULT` 的组件；
- 如果查询方是第三方 App，还要在 Manifest 里声明 `<queries>`，否则可能看不到对方。

### 5.4 包可见性声明

```xml
<!-- 查询方 App 的 Manifest -->
<queries>
    <intent>
        <action android:name="com.example.action.SHARE"/>
    </intent>
</queries>
```

没有 `<queries>` 时，Android 11+ 的第三方 App 查询结果可能为空；系统 App 通常不受限，但仍建议声明。

### 5.5 统一解析入口（推荐）

业务代码不要自己排序，直接让系统解析：

```java
Intent intent = new Intent("com.example.action.SHARE")
        .addCategory(Intent.CATEGORY_DEFAULT);
ResolveInfo best = getPackageManager().resolveActivity(intent,
        PackageManager.MATCH_DEFAULT_ONLY);                    // 行 964
if (best != null) {
    Log.i("IntentQuery", "best=" + best.activityInfo.packageName
            + " priority=" + best.priority);
}
```

### 5.6 功能开关

```java
static boolean intentPriorityDemoEnabled() {
    try {
        Class<?> sp = Class.forName("android.os.SystemProperties");
        return (Boolean) sp.getMethod("getBoolean", String.class, boolean.class)
                .invoke(null, "persist.sys.pkm.demo.intent_priority", false);
    } catch (Throwable t) {
        return false;
    }
}
```

## 6. 集成编译

```bp
// App A
android_app {
    name: "IntentA",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    product_specific: true,
}

// App B
android_app {
    name: "IntentB",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    product_specific: true,
}

// 查询方
android_app {
    name: "IntentQuery",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    product_specific: true,
}
```

```make
PRODUCT_PACKAGES += IntentA IntentB IntentQuery
```

```bash
source build/envsetup.sh
lunch <目标产品>
m IntentA IntentB IntentQuery -j$(nproc)
```

## 7. 验证方法

```bash
# 1. 两个 App 是否安装
adb shell pm path com.example.intenta
adb shell pm path com.example.intentb

# 2. 解析 Activity（最直观）
adb shell cmd package resolve-activity --brief \
    -a com.example.action.SHARE -c android.intent.category.DEFAULT

# 3. 查询所有匹配
adb shell cmd package query-activities --brief \
    -a com.example.action.SHARE -c android.intent.category.DEFAULT

# 4. 看组件与 priority
adb shell dumpsys package com.example.intenta | grep -A8 "com.example.action.SHARE"
adb shell dumpsys package com.example.intentb | grep -A8 "com.example.action.SHARE"

# 5. 第三方可见性
adb shell cmd package query-activities --brief --query-flags 0 \
    -a com.example.action.SHARE
```

**预期现象**：

- `resolve-activity` 返回 priority 更高的 App B（系统仍可能按其他规则排序，需以实测为准）。
- `query-activities` 能看到两个组件，priority 分别 100/200。
- 去掉 `CATEGORY_DEFAULT` 后，`MATCH_DEFAULT_ONLY` 查询结果为空或缺少该组件。
- 第三方查询方未声明 `<queries>` 时，结果可能为空。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 查询结果为空 | 缺 `CATEGORY_DEFAULT` | `dumpsys package` | 补 category |
| 查询结果为空 | 包可见性限制 | 查询方 Manifest | 加 `<queries>` |
| 组件不可见 | `exported=false` | `dumpsys package` | 改 exported |
| priority 不生效 | 不是同一候选集 | 对比 action/category/data | 统一 filter |
| 两个 App 都匹配但排序不对 | 系统应用偏好/具体程度 | `query-activities` | 用显式 Component |
| 显式 Intent 也被优先级影响 | 误解 | 看 `setComponent` | 显式调用不走排序 |
| 默认应用没变 | priority ≠ 默认应用 | 设置/角色 | 用 RoleManager |
| `cmd package` 无此命令 | 版本差异 | `cmd package help` | 用 `pm` 对应命令 |
| 用户 A 能查、用户 B 不能 | 多用户安装差异 | `--user` | 逐用户安装 |
| 卸载后仍被解析 | 缓存/未刷新 | 重启/清缓存 | 重新查询 |

## 9. 风险回退

- **功能开关**：`persist.sys.pkm.demo.intent_priority`，默认 `false`；关闭时查询方走显式 Component。
- **代码回退**：删除 `<intent-filter>` 或把 priority 改回 0；用显式 Intent 替代隐式解析。
- **策略回退**：如果做了 PKMS 排序定制，保留 `persist.sys.pkm.*` 开关与默认排序分支。
- **灰度**：先装两个测试 App 验证，再改系统默认应用策略。

## 10. 延伸问答

**Q1. `priority` 能决定默认应用吗？**
A：不能。它只影响同一查询候选的排序；默认应用由 RoleManager/默认应用设置决定。

**Q2. 为什么加了 priority 还是打不开？**
A：常见是缺 `CATEGORY_DEFAULT`、`exported=false`、包不可见、Action 拼写不一致。

**Q3. 显式 Intent 会受 priority 影响吗？**
A：不会。显式 Component 直接命中，不参与候选排序。

**Q4. `MATCH_DEFAULT_ONLY` 和 `MATCH_ALL` 有什么区别？**
A：前者只返回带 `CATEGORY_DEFAULT` 的组件，后者放宽；`startActivity` 隐式 Intent 默认用前者口径。

**Q5. Android 11 包可见性怎么影响查询？**
A：未声明 `<queries>`/未获授权的第三方 App 看不到对方，查询结果为空；系统 App 通常不受限。

**Q6. 两个 App priority 相同怎么办？**
A：系统按更具体的 filter、系统应用偏好、安装顺序等因素排序；不要依赖「相同 priority 的稳定顺序」。

**Q7. 怎么让某个 App 稳定胜出？**
A：用显式 Component、默认应用/Role，或系统级白名单；不要只靠 priority。

**Q8. `<queries>` 会不会泄露隐私？**
A：它只声明「我要查询什么」，不是授权；系统仍按可见性规则返回。

**Q9. 多用户下查询结果不同？**
A：组件按用户安装/启用状态不同；查询要带对应用户。

**Q10. 这个 Demo 能直接量产吗？**
A：不能直接。需补：默认应用策略、包可见性、权限、多用户、系统 App 排序验证。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `queryIntentActivitiesInternal` | `frameworks/base/services/core/java/com/android/server/pm/ComputerEngine.java` | 513 |
| `queryIntentServicesInternal` | 同上 | 641 |
| `queryIntentActivitiesInternalBody` | 同上 | 746 |
| `IntentResolver` | `frameworks/base/services/core/java/com/android/server/IntentResolver.java` | 53 |
| `buildResolveList` | 同上 | 440 |
| `queryIntent` | 同上 | 453 |
| `filterResults` | 同上 | 543 |
| `shouldFilterApplication` | `.../pm/AppsFilterBase.java` | 313 |
| `IntentFilter.setPriority` | `frameworks/base/core/java/android/content/IntentFilter.java` | 529 |
| `IntentFilter.getPriority` | 同上 | 540 |
| `ResolveInfo.priority` | `frameworks/base/core/java/android/content/pm/ResolveInfo.java` | 92 |
| `MATCH_DISABLED_COMPONENTS` | `.../content/pm/PackageManager.java` | 888 |
| `MATCH_DEFAULT_ONLY` | 同上 | 964 |
| `MATCH_ALL` | 同上 | 973 |
| `runResolveActivity` | `.../pm/PackageManagerShellCommand.java` | 1264 |
| `query-activities` 命令 | 同上 | 214 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
