# WindowState 与窗口层级树（功能 03）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录（厂商定制基线）
> 核心文件：
> - `frameworks/base/services/core/java/com/android/server/wm/WindowContainer.java`
> - `frameworks/base/services/core/java/com/android/server/wm/WindowState.java`
> - `frameworks/base/services/core/java/com/android/server/wm/WindowToken.java`
> - `frameworks/base/services/core/java/com/android/server/wm/DisplayArea.java`
> - `frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicyBuilder.java`
> - `frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java`、`DisplayContent.java`、`DisplayAreaPolicy.java`
> 一句话摘要：WMS 把窗口组织成一棵以 `RootWindowContainer` 为根、`DisplayContent` 为屏节点、`DisplayArea`/`Task`/`WindowToken` 为中间层、`WindowState` 为叶子的容器树；所有节点继承 `WindowContainer`，用 `mChildren` 的列表顺序表示 Z 序，用 `addChild/removeChild/positionChildAt` 维护结构，用 `compareTo` 跨层比较层级，可见性则自顶向下递归计算。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本专题回答：**WMS 里的窗口是怎么被组织起来的？**

答案是「一棵树」。从根到叶：`RootWindowContainer`（行 169）→ `DisplayContent`（行 263，每块屏一个）→ `DisplayArea`/`TaskDisplayArea` → `Task`/`WindowToken` → `WindowState`（行 278，具体窗口）。所有节点都继承 `WindowContainer`（行 134），因此天然具备父子关系、配置分发、动画、Surface 事务与可见性计算能力。这棵树是 WMS 的「骨架」——Z 序、焦点、Insets、可见性、配置变化都基于它计算。

### 1.2 为什么（Why）

1. **为什么用树而不是扁平列表**：窗口有天然包含关系（Activity 的窗口属于 Task，Task 属于 Display），树结构让「移动一个 Activity 到另一屏」「隐藏一个 Display 的所有窗口」变成一次父节点操作。
2. **为什么 Z 序用列表顺序表示**：`WindowContainer.mChildren`（行 175）注释明确「List is in z-order... top-most at the tail」。位置即层级，无需额外排序字段；`compareTo`（行 2349）通过索引比较同一父节点下的兄弟。
3. **为什么 WindowToken 单独一层**：`WindowToken`（行 66）注释称其为「a set of related windows」的容器。它承载窗口归属（Activity 或系统窗口类型），让同一 token 下的窗口共享策略与 Surface 节点。
4. **为什么 DisplayArea 有三类 Type**：`DisplayArea.java` 行 61-65 与枚举（行 679-685）定义 `BELOW_TASKS`/`ABOVE_TASKS`/`ANY`，`Type.checkChild`（行 694-702）在子节点变化时断言顺序合法——从结构上保证「壁纸在任务下、状态栏在任务上」。
5. **为什么由 Builder 构建层级**：`DisplayAreaPolicyBuilder`（行 145）用 `HierarchyBuilder`（行 440）与 `Feature`（行 646）描述层级，`validate()`（行 209）校验 id 唯一、IME 容器唯一等约束，再 `build()`（行 329）生成结果。OEM 可通过配置替换层级，而不用改 WMS 代码。
6. **为什么可见性要分 `isVisible` 与 `isVisibleRequested`**：`WindowContainer` 行 1234/1253 与 `WindowState` 行 2003/2008 都有两者。后者反映「最终想要的可见性」（过渡动画期间目标态），前者反映「当前实际可见性」，两者分离才能正确驱动转场动画。

### 1.3 怎么做（How）

一句话：**`RootWindowContainer` 建根 → `DisplayContent` 分屏 → `DisplayAreaPolicyBuilder` 按策略生成 `DisplayArea` 层级 → `Task`/`WindowToken` 归入对应区域 → `WindowState` 挂到 token 下 → 通过 `compareTo` 与 `mChildren` 顺序确定 Z 序 → 自顶向下递归计算可见性。** 详见第 2、3、7 章。

### 1.4 层级树总览图

```mermaid
graph TD
    ROOT["RootWindowContainer 行169"]
    DC1["DisplayContent 屏1 行263"]
    DC2["DisplayContent 屏2 行263"]
    DAT["DisplayArea 任务之上 ABOVE_TASKS"]
    TDA["TaskDisplayArea 任务容器"]
    TASK["Task 任务"]
    TOK["WindowToken 行66"]
    WS["WindowState 行278 叶子窗口"]
    BELOW["DisplayArea 任务之下 BELOW_TASKS"]
    ROOT --> DC1
    ROOT --> DC2
    DC1 --> BELOW
    DC1 --> TDA
    DC1 --> DAT
    TDA --> TASK
    TASK --> TOK
    TOK --> WS
    BELOW --> TOK
```
**知识点评述**：图中每个节点都是 `WindowContainer` 的子类。`DisplayArea` 的三种 Type（行 679-685）决定了 `WindowToken` 能挂到哪一层；`WindowState` 是叶子，不再有子窗口容器（子窗口通过 `mParentWindow` 关联，但仍挂在同一 token 下）。读第 2 章时请对照这张图：2.1 讲公共基类，2.3 讲树的维护操作，2.4-2.5 讲中间层，2.6 讲策略构建，2.7 讲叶子的可见性。

---

## 2. 核心代码剖析

### 2.1 WindowContainer：所有节点的公共基类

`frameworks/base/services/core/java/com/android/server/wm/WindowContainer.java`
```java
// 行 134-141 / 148 / 175 / 194（类声明与核心字段）
class WindowContainer<E extends WindowContainer> extends ConfigurationContainer<E>
        implements Comparable<WindowContainer>, Animatable, SurfaceFreezer.Freezable,
        InsetsControlTarget {
    static final int POSITION_TOP = Integer.MAX_VALUE;              // 140：置顶哨兵
    static final int POSITION_BOTTOM = Integer.MIN_VALUE;           // 141：置底哨兵
    private WindowContainer<WindowContainer> mParent = null;        // 148：父节点
    protected final WindowList<E> mChildren = new WindowList<E>();  // 175：子节点，按 z-order
    protected SurfaceControl mSurfaceControl;                       // 193：图层句柄
    private int mLastLayer = 0;                                     // 194：缓存的层级
```
**逐段讲解**：行 134 的泛型 `E extends WindowContainer` 让不同容器可以声明自己的子节点类型（`DisplayContent` 的子类挂 `DisplayArea`，`WindowToken` 的挂 `WindowState`）。行 148 `mParent` 是父引用，注释（行 143-147）强调改父节点必须用 `setParent` 以触发配置更新。行 175 `mChildren` 是核心——注释（行 173-175）明确「按屏幕上的 z-order 排列，最顶的在列表尾部」。行 140/141 的哨兵值供 `addChild`/`positionChildAt` 表示「置顶/置底」。行 194 `mLastLayer` 缓存上次下发的层级，避免重复提交 Surface 事务。

| 字段 | 行号 | 语义 |
|---|---|---|
| `mParent` | 148 | 父容器，改它要走 `setParent` |
| `mChildren` | 175 | 子容器列表，尾部=最上层 |
| `POSITION_TOP/BOTTOM` | 140-141 | 插入位置的哨兵值 |
| `mLastLayer` | 194 | 图层层级缓存 |

### 2.2 树根与各层节点的类声明

`frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java`
```java
// 行 169（树根）
class RootWindowContainer extends WindowContainer<DisplayContent>
```
`frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java`
```java
// 行 263（每块屏的容器）
class DisplayContent extends RootDisplayArea implements WindowManagerPolicy.DisplayContentInfo {
```
`frameworks/base/services/core/java/com/android/server/wm/WindowToken.java`
```java
// 行 66-73（token 容器）
class WindowToken extends WindowContainer<WindowState> {
    private static final String TAG = TAG_WITH_CLASS_NAME ? "WindowToken" : TAG_WM;
    final IBinder token;                                            // 70：真正的 token
    final int windowType;                                           // 73：对应窗口类型
```
`frameworks/base/services/core/java/com/android/server/wm/WindowState.java`
```java
// 行 278-279（叶子窗口）
public class WindowState extends WindowContainer<WindowState> implements
        WindowManagerPolicy.WindowState, InsetsControlTarget, InputTarget {
```
**逐段讲解**：`RootWindowContainer`（行 169）的子节点类型是 `DisplayContent`，即树的第二层按屏幕划分。`DisplayContent`（行 263）继承 `RootDisplayArea`，因此它本身也是 DisplayArea 层级的一部分。`WindowToken`（行 66）的子节点是 `WindowState`，并持有 `token`（行 70）与 `windowType`（行 73）——这正是专题 02 中 `addWindow` 校验的字段。`WindowState`（行 278）虽然继承 `WindowContainer<WindowState>`，但子窗口并不通过 `mChildren` 挂载，而是由 `mParentWindow` 关联、仍挂在同一 token 下（见 `WindowToken.addWindow` 行 288-291 直接 return）。

| 节点 | 类声明行 | 父节点类型 | 子节点类型 |
|---|---|---|---|
| RootWindowContainer | 169 | 无 | DisplayContent |
| DisplayContent | 263 | RootWindowContainer | DisplayArea/Task |
| WindowToken | 66 | DisplayArea/Task | WindowState |
| WindowState | 278 | WindowToken | 通常为空 |

### 2.3 addChild / removeChild / positionChildAt 与 Z 序维护

`frameworks/base/services/core/java/com/android/server/wm/WindowContainer.java`
```java
// 行 696-721（addChild 带比较器）
protected void addChild(E child, Comparator<E> comparator) {
    if (!child.mReparenting && child.getParent() != null) {
        throw new IllegalArgumentException("addChild: container=" + child.getName()
                + " is already a child of container=" + child.getParent().getName()); // 697-700
    }
    int positionToAdd = -1;
    if (comparator != null) {
        final int count = mChildren.size();
        for (int i = 0; i < count; i++) {
            if (comparator.compare(child, mChildren.get(i)) < 0) {
                positionToAdd = i;                                  // 708：找到插入点
                break;
            }
        }
    }
    if (positionToAdd == -1) {
        mChildren.add(child);                                       // 714：默认加到最后（最顶）
    } else {
        mChildren.add(positionToAdd, child);                        // 717：按比较器插入
    }
    child.setParent(this);                                          // 721：最后设父节点
}
```
```java
// 行 2349-2357（compareTo 同父比较）
public int compareTo(WindowContainer other) {
    if (this == other) return 0;
    if (mParent != null && mParent == other.mParent) {
        final WindowList<WindowContainer> list = mParent.mChildren;
        return list.indexOf(this) > list.indexOf(other) ? 1 : -1;   // 2356：索引即 z-order
    }
    ...
}
```
**逐段讲解**：行 697-700 防止一个容器有两个父节点（reparenting 除外）。行 704-712 用比较器线性扫描找插入位置——`WindowToken.mWindowComparator`（行 180）与 `DisplayArea.Tokens.mWindowComparator`（行 559）都基于类型层级，保证同 token 下窗口按类型排序。行 714/717 的「加到最后」即置于最顶，与行 175 注释一致。行 721 把 `setParent` 放在最后，注释（行 720）说明「子类可能依赖父节点已加入」。行 2356 的 `compareTo` 在同父时直接比索引；不同父时用 `getParents`（行 2362-2363）找共同祖先再比（后续逻辑）。`positionChildAt`（行 912）与 `removeChild`（行 768）负责重排与摘除；行 828 `mParent.removeChild(this)` 是自我摘除入口。

| 操作 | 方法/行号 | 效果 |
|---|---|---|
| 插入 | `addChild(child, comparator)` 696 | 按 Z 序插入并 `setParent` |
| 置顶/置底 | `addChild(child, index)` 726 | 用 140/141 哨兵换算索引（740-744） |
| 重排 | `positionChildAt` 912 | 改变兄弟顺序触发层级更新 |
| 摘除 | `removeChild` 768 / 828 | 从父列表移除 |
| 比较 | `compareTo` 2349 | 同父比索引，跨父找共同祖先 |

### 2.4 WindowToken：窗口归属与类型比较器

`frameworks/base/services/core/java/com/android/server/wm/WindowToken.java`
```java
// 行 180-186 / 284-305（比较器与 addWindow）
private final Comparator<WindowState> mWindowComparator =
        (WindowState newWindow, WindowState existingWindow) -> {
    final WindowToken token = WindowToken.this;
    if (newWindow.mToken != token) {
        throw new IllegalArgumentException("newWindow=" + newWindow
                + " is not a child of token=" + token);
    }
    ...
};
void addWindow(final WindowState win) {
    if (win.isChildWindow()) {
        return;                                                     // 288-291：子窗口由父窗口管理
    }
    if (mSurfaceControl == null) {
        createSurfaceControl(true /* force */);                     // 295：首次建节点
        reassignLayer(getSyncTransaction());                        // 298
    }
    if (!mChildren.contains(win)) {
        addChild(win, mWindowComparator);                           // 302：按类型 Z 序插入
        mWmService.mWindowsChanged = true;                          // 303
    }
}
```
**逐段讲解**：行 180-186 的比较器先校验 token 归属（`newWindow.mToken != token` 抛异常），后续规则（行 280-281 已读）是「baseLayer 大者在上」：`newWindow.mBaseLayer >= existingWindow.mBaseLayer`。行 284 的 `addWindow` 是专题 02 中 `WMS.addWindow` 行 1843 调用的方法。行 288-291 对子窗口直接返回——子窗口不挂到 token 的 `mChildren`，避免重复。行 294-299 首次添加时为 token 创建 SurfaceControl 并重排层级。行 300-303 用比较器把窗口插入 token 子树，并置位 `mWindowsChanged`。

| 要点 | 行号 | 说明 |
|---|---|---|
| 比较器归属校验 | 180-186 | token 不匹配直接抛异常 |
| 比较规则 | 280-281 | `mBaseLayer` 大者在上 |
| 子窗口跳过 | 288-291 | 由父窗口管理 |
| 按序插入 | 302 | `addChild(win, mWindowComparator)` |

### 2.5 WindowState 的 attach 与可见性计算

`frameworks/base/services/core/java/com/android/server/wm/WindowState.java`
```java
// 行 1297-1310（attach）
void attach() {
    if (DEBUG) Slog.v(TAG, "Attaching " + this + " token=" + mToken);
    mSession.windowAddedLocked();                                   // 1309：会话记账
}
```
```java
// 行 2003-2019 / 2053-2068（可见性）
public boolean isVisible() {
    return wouldBeVisibleIfPolicyIgnored() && isVisibleByPolicyOrInsets(); // 2004
}
boolean isVisibleRequested() {
    final boolean localVisibleRequested =
            wouldBeVisibleRequestedIfPolicyIgnored() && isVisibleByPolicyOrInsets();
    if (localVisibleRequested && shouldCheckTokenVisibleRequested()) {
        return mToken.isVisibleRequested();                        // 2012：再看 token
    }
    return localVisibleRequested;
}
boolean wouldBeVisibleIfPolicyIgnored() {
    if (!mHasSurface || isParentWindowHidden() || mAnimatingExit || mDestroying) {
        return false;                                               // 2054-2055
    }
    final boolean isWallpaper = mToken.asWallpaperToken() != null;
    return !isWallpaper || mToken.isVisible();                      // 2058
}
```
**逐段讲解**：行 1297 的 `attach()` 是专题 02 中 WMS 行 1830 调用的入口，核心只有行 1309 的会话记账（厂商 MSync 代码在 1298-1307，可跳过）。行 2004 的 `isVisible()` = 「忽略策略时可见」&&「策略/Insets 允许」；行 2054-2055 给出前者的四个否决条件：无 Surface、父窗口隐藏、正在退出动画、正在销毁；行 2058 对壁纸额外要求 token 可见。行 2008-2019 的 `isVisibleRequested()` 还会在 `shouldCheckTokenVisibleRequested()`（行 2023-2025，仅 ActivityRecord 与 WallpaperToken）为真时递归查 token 的目标可见性。另有 `isReadyForDisplay()`（行 2176-2183）把 `mViewVisibility == View.VISIBLE`、`mToken.isVisible()`、`mHasSurface` 与动画状态组合起来，决定 Surface 是否该显示。`removeIfPossible`（行 2599）与 `removeImmediately`（行 2540）是 detach 路径。

| 方法 | 行号 | 判据 |
|---|---|---|
| `isVisible` | 2003-2005 | 忽略策略可见 && 策略/Insets 允许 |
| `isVisibleRequested` | 2008-2019 | 目标态，必要时看 token |
| `wouldBeVisibleIfPolicyIgnored` | 2053-2059 | 无 Surface/父隐藏/退出/销毁 → false |
| `isReadyForDisplay` | 2176-2183 | Surface + 策略 + 客户端可见 + 动画 |

### 2.6 WindowContainer 的可见性递归

`frameworks/base/services/core/java/com/android/server/wm/WindowContainer.java`
```java
// 行 1234-1261（容器可见性：子节点递归）
boolean isVisible() {
    for (int i = mChildren.size() - 1; i >= 0; --i) {               // 1239：从顶层子开始
        final WindowContainer wc = mChildren.get(i);
        if (wc.isVisible()) {
            return true;                                            // 1241-1242
        }
    }
    return false;
}
boolean isVisibleRequested() {
    for (int i = mChildren.size() - 1; i >= 0; --i) {
        final WindowContainer child = mChildren.get(i);
        if (child.isVisibleRequested()) {
            return true;                                            // 1256-1257
        }
    }
    return false;
}
```
**逐段讲解**：基类 `isVisible()` 不检查自身，只问「有没有任一子容器可见」——因为 Task/DisplayArea 这类容器本身的可见性由孩子决定（注释行 1225-1233）。`WindowState.isVisible()`（行 2003）重写了这一逻辑，改查自身状态。`isVisibleRequested()`（行 1253）同理，反映转场的目标态。注意注释（行 1235-1238）坦承这里没有检查父容器可见性——「Task 只有孩子可见才可见，而 WindowState 父不可见就不可见」，方向不同，所以用各自的重写来处理。

| 容器类型 | 可见性判据 | 依据 |
|---|---|---|
| Task / DisplayArea | 任一子容器可见 | 基类 1234-1245 |
| WindowState | 自身 Surface/策略/动画状态 | 重写 2003-2005 |
| 转场目标态 | 递归 `isVisibleRequested` | 1253-1261 / 2008-2019 |

### 2.7 DisplayArea 与 Type 约束

`frameworks/base/services/core/java/com/android/server/wm/DisplayArea.java`
```java
// 行 68-72 / 679-703（类声明与 Type 枚举）
public class DisplayArea<T extends WindowContainer> extends WindowContainer<T> {
    protected final Type mType;                                     // 70
    private final String mName;
    final int mFeatureId;
    enum Type {
        ABOVE_TASKS,                                                // 681：任务之上
        BELOW_TASKS,                                                // 683：任务之下
        ANY;                                                        // 685：任意
        static void checkChild(Type parent, Type child) {           // 694
            switch (parent) {
                case ABOVE_TASKS:
                    checkState(child == ABOVE_TASKS, "ABOVE_TASKS can only contain ABOVE_TASKS");
                    break;
                case BELOW_TASKS:
                    checkState(child == BELOW_TASKS, "BELOW_TASKS can only contain BELOW_TASKS");
                    break;
            }
        }
    }
```
**逐段讲解**：行 68 声明 `DisplayArea<T extends WindowContainer>`，让其子节点类型可变（如 `DisplayArea.Tokens` 的子节点是 `WindowToken`）。`mType`（行 70）在构造时赋值（行 95）。`onChildPositionChanged`（行 104-108）在子节点变化时调 `Type.checkChild(mType, Type.typeOf(child))`（行 108），从结构上拦截非法层级——例如往 `ABOVE_TASKS` 里塞 `BELOW_TASKS`。`checkSiblings`（行 687-692）约束兄弟顺序。`DisplayArea.Tokens`（行 556）是专门装 `WindowToken` 的区域，其比较器 `Comparator.comparingInt(WindowToken::getWindowLayerFromType)`（行 559-560）按窗口类型层排序。`typeOf`（行 705-710）根据容器类型反推 Type。

| Type | 含义 | 可包含 |
|---|---|---|
| `ABOVE_TASKS` | 任务之上（状态栏等） | 仅 `ABOVE_TASKS` |
| `BELOW_TASKS` | 任务之下（壁纸等） | 仅 `BELOW_TASKS` |
| `ANY` | 任意 | 任意类型 |

### 2.8 DisplayAreaPolicyBuilder：层级策略的构建

`frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicyBuilder.java`
```java
// 行 329-347（build 全貌）
Result build(WindowManagerService wmService) {
    validate();                                                     // 330：约束校验
    mRootHierarchyBuilder.build(mDisplayAreaGroupHierarchyBuilders);  // 333：构建主层级
    List<RootDisplayArea> displayAreaGroupRoots = new ArrayList<>(
            mDisplayAreaGroupHierarchyBuilders.size());
    for (int i = 0; i < mDisplayAreaGroupHierarchyBuilders.size(); i++) {
        HierarchyBuilder hierarchyBuilder = mDisplayAreaGroupHierarchyBuilders.get(i);
        hierarchyBuilder.build();                                   // 338：构建各组
        displayAreaGroupRoots.add(hierarchyBuilder.mRoot);
    }
    if (mSelectRootForWindowFunc == null) {
        mSelectRootForWindowFunc = new DefaultSelectRootForWindowFunction(
                mRootHierarchyBuilder.mRoot, displayAreaGroupRoots); // 342-344：默认选根函数
    }
    return new Result(wmService, mRootHierarchyBuilder.mRoot, displayAreaGroupRoots,
            mSelectRootForWindowFunc, mSelectTaskDisplayAreaFunc);  // 346
}
```
`frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicy.java`
```java
// 行 107-117（默认策略入口，节选）
final HierarchyBuilder rootHierarchy = new HierarchyBuilder(root);  // 107
rootHierarchy.setImeContainer(imeContainer).setTaskDisplayAreas(tdaList); // 109
if (content.isTrusted()) {
    configureTrustedHierarchyBuilder(rootHierarchy, wmService, content); // 112
}
return new DisplayAreaPolicyBuilder().setRootHierarchy(rootHierarchy).build(wmService); // 117
```
**逐段讲解**：行 330 的 `validate()`（实现行 209）检查六条约束：根必须设置、id 唯一、IME 容器恰好一个、默认 TaskDisplayArea 恰好一个、id 不超过 `FEATURE_VENDOR_LAST` 等（注释行 198-207）。行 333 先构建主层级，再把 `DisplayAreaGroup` 的根挂上去；行 337-340 逐个构建组。行 342-344 在未显式设置时装入 `DefaultSelectRootForWindowFunction`——它决定新窗口按类型选哪个 RootDisplayArea（WMS 专题 01 行 1394 从资源取 provider）。`DisplayAreaPolicy.java` 行 107-117 展示了默认策略：建 `HierarchyBuilder`，设 IME 容器与默认 TaskDisplayArea，仅受信任 Display 才配置系统装饰（`configureTrustedHierarchyBuilder` 行 112），最后 `build(wmService)`。

| 步骤 | 行号 | 作用 |
|---|---|---|
| validate | 330 / 209 | 校验 id 唯一、容器唯一等约束 |
| 主层级构建 | 333 | 生成 RootDisplayArea 及子树 |
| 分组构建 | 337-340 | 生成 DisplayAreaGroup |
| 选根函数 | 342-344 | 新窗口按类型选根 |
| 返回 Result | 346 | WMS 持有策略结果 |

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 从窗口挂载到层级生效

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant TOK as WindowToken
    participant WS as WindowState
    participant WC as WindowContainer 基类
    participant SF as SurfaceControl 事务
    WMS->>TOK: mToken.addWindow win 行1843
    TOK->>TOK: 子窗口直接返回 行288
    TOK->>TOK: 首次 createSurfaceControl 行295
    TOK->>WC: addChild win mWindowComparator 行302
    WC->>WC: 比较器扫描 mChildren 行704 至 712
    WC->>WC: child.setParent this 行721
    WC->>WC: onChildPositionChanged 行760
    WC->>SF: reassignLayer 行298
    WMS->>WS: win.attach 行1830
    WS->>WS: mSession.windowAddedLocked 行1309
    WMS->>WMS: assignChildLayers 行1916
    WMS->>WMS: 计算 isVisible 行2003
```
**知识点评述**：这条链把专题 02 的「添加窗口」与本章的「挂树」接上。`WindowToken.addWindow`（行 284）是桥接点：它用比较器把 WindowState 插入 `mChildren`，`addChild` 最后 `setParent`（行 721）建立双向引用，`onChildPositionChanged`（行 760）向上更新 `mTreeWeight`。Z 序的「数值化」发生在 `reassignLayer`（行 298）与 WMS 的 `assignChildLayers`（行 1916）。

### 3.2 DisplayArea 策略构建时序

```mermaid
sequenceDiagram
    participant DC as DisplayContent
    participant DP as DisplayAreaPolicy
    participant HB as HierarchyBuilder
    participant B as DisplayAreaPolicyBuilder
    DC->>DP: 请求策略
    DP->>HB: new HierarchyBuilder root 行107
    DP->>HB: setImeContainer setTaskDisplayAreas 行109
    DP->>HB: configureTrustedHierarchyBuilder 行112
    DP->>B: setRootHierarchy 后 build 行117
    B->>B: validate 行330
    B->>HB: build 主层级 行333
    B->>HB: build 各 DisplayAreaGroup 行338
    B->>B: 装默认选根函数 行342
    B-->>DP: Result 行346
```
**知识点评述**：策略构建发生在 Display 添加时（专题 04），WMS 构造只是通过 `DisplayAreaPolicy.Provider.fromResources`（`WindowManagerService.java` 行 1394）拿到 provider。OEM 可通过资源替换 provider 来定制层级，无需改 WMS 主逻辑。

### 3.3 可见性状态流转

```mermaid
stateDiagram-v2
    [*] --> 已添加: mToken.addWindow 行1843
    已添加 --> 有Surface: 首次 relayout 建 Surface
    有Surface --> 可见: isVisible 为真 行2003
    有Surface --> 不可见: mHasSurface 为假或父隐藏 行2054
    可见 --> 退出中: mAnimatingExit 行2054
    退出中 --> 已移除: removeImmediately 行2540
    不可见 --> 已移除: removeIfPossible 行2599
    已移除 --> [*]
```
**知识点评述**：可见性不是单一布尔值，而是 `mHasSurface`、`mViewVisibility`（行 328）、`mAnimatingExit`、`mDestroying`、策略位与 token 状态的组合。`isVisibleRequested`（行 2008）给出转场目标态，与实际态分离。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. WMS 的窗口层级树长什么样？从根到叶子说一遍。**常考厂商**：华为 / 小米 / 字节跳动 / OPPO
**考点**：全局结构感。
**答案**：
1. 根是 `RootWindowContainer`（`RootWindowContainer.java` 行 169），子节点是各 `DisplayContent`（`DisplayContent.java` 行 263）。
2. `DisplayContent` 下挂 `DisplayArea`/`TaskDisplayArea`，任务再向下是 `Task`。
3. `WindowToken`（`WindowToken.java` 行 66）挂在 DisplayArea/Task 下，是一组相关窗口的容器。
4. `WindowState`（`WindowState.java` 行 278）是叶子，挂在其 token 的 `mChildren` 里。
5. 所有节点继承 `WindowContainer`（行 134），共享父子管理、配置与可见性能力。
**加分项 / 追问**：子窗口挂哪？→ `WindowToken.addWindow` 行 288-291 对子窗口直接 return，它们通过 `mParentWindow` 关联，不占 token 的 `mChildren`。

### Q2. Z 序是怎么表示的？**常考厂商**：字节跳动 / OPPO / 车厂
**考点**：列表顺序即层级。
**答案**：
1. `WindowContainer.mChildren`（行 175）注释明确按 z-order 排列，最顶的在尾部。
2. `addChild(child, comparator)`（行 696）用比较器线性扫描找插入点（704-712），找不到就加到尾部（714，即置顶）。
3. `compareTo`（行 2349）同父时直接比 `mParent.mChildren` 中的索引（2356）；跨父时用 `getParents` 找共同祖先再比。
4. `positionChildAt`（行 912）与 `removeChild`（行 768）负责重排与摘除。
5. 具体比较器：`WindowToken.mWindowComparator`（行 180）按 `mBaseLayer`（行 280-281），`DisplayArea.Tokens.mWindowComparator`（行 559-560）按 `getWindowLayerFromType`。
**加分项 / 追问**：为什么不用独立 z 字段？→ 位置即顺序，插入/移动一次数组操作即可，避免维护额外数值与重排。

### Q3. WindowContainer 的 mParent 为什么不能直接赋值？**常考厂商**：小米 / 华为
**考点**：父节点变更的副作用。
**答案**：
1. 字段 `mParent`（行 148）注释（行 143-147）明确：移除或设新父必须用 `setParent`，因为它还会基于新父的配置做更新。
2. `addChild`（行 721）在加入 `mChildren` **之后**才 `child.setParent(this)`，注释（行 720）说子类可能依赖「父节点已包含自己」。
3. `setParent`（行 556）内部 `oldParent.removeChild(this)`（行 538）、`onParentChanged`（行 552/575/584）分发配置变化。
4. `mReparenting`（行 152）标志用于 reparent 期间只发一次 `onParentChanged`。
**加分项 / 追问**：`addChild` 为什么检查 `child.getParent() != null` 就抛异常（行 697-700）？→ 一个容器不能有两个父节点；reparent 场景需先置 `mReparenting` 标志。

### Q4. WindowToken 的作用是什么？它和 WindowState 什么关系？**常考厂商**：基础必问
**考点**：归属层与实体层。
**答案**：
1. `WindowToken`（行 66）注释称其为「a set of related windows」的容器，持有 `IBinder token`（行 70）与 `int windowType`（行 73）。
2. 它继承 `WindowContainer<WindowState>`，子节点就是 `WindowState`。
3. `addWindow`（行 284）把窗口按 `mWindowComparator`（行 180）插入；子窗口跳过（行 288-291）。
4. 首次添加时创建 SurfaceControl（行 295）并 `reassignLayer`（行 298），让同一 token 下的窗口共享一个图层节点。
5. `WindowState`（行 278）是具体窗口实体，持有 Surface、InputChannel 与策略状态。
**加分项 / 追问**：为什么 token 要按 `windowType` 校验（专题 02 行 1633-1683）？→ token 决定窗口类型合法性，防止应用窗口 token 被用于系统窗口。

### Q5. DisplayArea 的三种 Type 解决什么问题？**常考厂商**：OPPO / vivo / 车厂
**考点**：层级结构约束。
**答案**：
1. 枚举 `Type`（行 679-685）：`ABOVE_TASKS`（任务之上，如状态栏）、`BELOW_TASKS`（任务之下，如壁纸）、`ANY`（任意）。
2. `checkChild`（行 694-702）在 `onChildPositionChanged`（行 108）时调用，断言 `ABOVE_TASKS` 只能含 `ABOVE_TASKS`、`BELOW_TASKS` 只能含 `BELOW_TASKS`。
3. `checkSiblings`（行 687-692）约束兄弟顺序不能倒挂。
4. `DisplayArea.Tokens`（行 556）专门装 WindowToken，按 `getWindowLayerFromType`（行 559-560）排序。
5. 价值：把「壁纸必须在任务下、状态栏必须在任务上」这类规则固化到数据结构，而非运行时 if。
**加分项 / 追问**：`ANY` 为什么特殊？→ 只有 `ANY` 可包含 `TaskDisplayArea`（行 349-350 附近的检查），因此任务容器只能挂在 `ANY` 类型区域下。

### Q6. DisplayAreaPolicyBuilder 是干什么的？为什么要 validate？**常考厂商**：华为 / 小米 / 车厂
**考点**：可定制层级策略。
**答案**：
1. `DisplayAreaPolicyBuilder`（行 145）用 `HierarchyBuilder`（行 440）与 `Feature`（行 646）声明式描述 DisplayArea 层级。
2. `validate()`（行 209，注释列六条约束 198-207）检查：根必须设置、id 唯一、IME 容器恰好一个、默认 TaskDisplayArea 恰好一个、id 不超过 `FEATURE_VENDOR_LAST`。
3. `build(wmService)`（行 329）先 validate，再 `mRootHierarchyBuilder.build(...)`（333），然后逐个构建 `DisplayAreaGroup`（337-340）。
4. 行 342-344 装默认 `DefaultSelectRootForWindowFunction`，决定新窗口按类型落到哪个根。
5. `DisplayAreaPolicy.java` 行 107-117 展示默认策略：设 IME 容器与默认 TaskDisplayArea，受信任 Display 才加系统装饰，最后 `build`。
**加分项 / 追问**：为什么要 validate 而不是构建时自然失败？→ 层级策略常由 OEM 配置提供，提前给出明确的错误信息比运行中出现半构建状态更易排查。

### Q7. `isVisible()` 和 `isVisibleRequested()` 有什么区别？**常考厂商**：字节跳动 / 小米 / 腾讯
**考点**：转场动画中的双态。
**答案**：
1. `WindowContainer.isVisible()`（行 1234）递归问「有没有子容器可见」；`WindowState.isVisible()`（行 2003）重写为「忽略策略可见 && 策略/Insets 允许」。
2. `isVisibleRequested()`（基类行 1253，`WindowState` 行 2008）反映「最终想要的可见性」，转场期间不会立刻随动画改变。
3. `WindowState.isVisibleRequested` 还会在 `shouldCheckTokenVisibleRequested()`（行 2023-2025，仅 ActivityRecord 与 WallpaperToken）时递归 `mToken.isVisibleRequested()`（行 2012）。
4. `wouldBeVisibleIfPolicyIgnored`（行 2053）的否决条件：无 Surface、父隐藏、正在退出动画、正在销毁（行 2054-2055）。
5. `isReadyForDisplay`（行 2176-2183）再叠加 `mViewVisibility == View.VISIBLE` 与 token 可见。
**加分项 / 追问**：为什么要有两个态？→ 转场动画期间窗口「实际还可见但目标是不可见」，用 requested 态驱动动画，用 visible 态决定 Surface 是否显示。

### Q8. `attach()` / detach 路径做了什么？**常考厂商**：小米 / OPPO
**考点**：与专题 02 的衔接。
**答案**：
1. `WindowState.attach()`（行 1297）核心是行 1309 `mSession.windowAddedLocked()`，完成会话记账（`Session.java` 行 707-730）。
2. 挂载由 `WindowToken.addWindow`（行 284）完成：比较器插入（行 302）、首次建 Surface（295）、`reassignLayer`（298）。
3. 移除有两条路径：`removeIfPossible`（行 2599）先尝试延迟移除，`removeImmediately`（行 2540）立即摘除。
4. `WindowContainer` 侧 `removeChild`（行 768）与自我摘除 `mParent.removeChild(this)`（行 828）维护父子关系。
5. `onChildPositionChanged`（行 760）向上更新 `mTreeWeight`（行 752-759）。
**加分项 / 追问**：为什么移除分「possible/immediately」？→ 退出动画期间不能立刻销毁 Surface，否则动画消失；`removeIfPossible` 会等动画结束（`onExitAnimationDone` 行 5156）。

### Q9. `RootWindowContainer` 和 `DisplayContent` 是什么关系？DisplayContent 为什么继承 RootDisplayArea？**常考厂商**：小米 / 荣耀 / 车厂
**考点**：树根与屏幕节点。
**答案**：
1. `RootWindowContainer`（行 169）`extends WindowContainer<DisplayContent>`——它的孩子就是各块屏的 `DisplayContent`。
2. `DisplayContent`（行 263）`extends RootDisplayArea implements WindowManagerPolicy.DisplayContentInfo`——它既是屏幕容器，也是显示区域树的根。
3. 因此 `DisplayContent` 同时承担「一块屏的总管」与「DisplayArea 层级起点」两个角色，壁纸、状态栏、任务容器都挂在它下面。
4. WMS 构造时 `mRoot = new RootWindowContainer(this)`（`WindowManagerService.java` 行 1261）创建根；Display 添加时再挂 `DisplayContent`。
5. `DisplayAreaPolicy.java` 行 107 的 `new HierarchyBuilder(root)` 中 root 就是 DisplayContent。
**加分项 / 追问**：多屏时层级树有几棵？→ 只有一棵 `RootWindowContainer`，但它有多个 `DisplayContent` 子树，每棵子树有各自的 DisplayArea 层级。

### Q10. 本基线的层级树有哪些定制或版本特征？**常考厂商**：华为 / 小米 / 车厂
**考点**：避免照搬 AOSP。
**答案**：
1. `WindowState.attach()` 行 1298-1307 插入 MSync 3.0 逻辑：对非输入法且有 ActivityRecord 的窗口调 `mWmsExt.getMaxRefreshRate` 设置 `mMaxFPS`。
2. `WindowState` 字段 `mViewVisibility`（行 328）、`mHasSurface`（行 662）与大量可见性方法共同构成本基线的可见性体系。
3. `DisplayAreaPolicyBuilder` 的 `Feature`（行 646）与 `setSelectRootForWindowFunc`（行 182）支持 OEM 通过资源替换层级策略。
4. `WindowContainer` 行 194 `mLastLayer` 与 `setLayer`（行 660）缓存机制避免重复下发 Surface 事务，是较新 AOSP 的优化。
5. `WindowToken` 的 `mWindowComparator`（行 180）与 `DisplayArea.Tokens` 的比较器（行 559-560）形成两级排序。
**加分项 / 追问**：厂商 MSync 代码会影响 attach 语义吗？→ 不改变「会话记账」这一核心动作，只在前面加了一段帧率查询；排查 attach 问题时要跳过行 1298-1307。

---

## 5. 新手阅读指引

### 阶段一：鸟瞰——先认清树的形状（20 分钟）

#### 第 1 步：从类声明还原树
- **读什么**：`RootWindowContainer.java` 行 169、`DisplayContent.java` 行 263、`WindowToken.java` 行 66、`WindowState.java` 行 278、`WindowContainer.java` 行 134。
- **为什么读**：五条类声明就勾出了整棵树的骨架。
- **答案要点**：
1. 所有节点继承 `WindowContainer`，泛型参数指明子节点类型。
2. 根的孩子是 DisplayContent，DisplayContent 下是 DisplayArea/Task。
3. WindowToken 的孩子是 WindowState。
- **自测问题**：WindowState 的孩子是什么类型？（泛型上是 WindowState，但子窗口实际不挂 mChildren。）

#### 第 2 步：看总览图与构建入口
- **读什么**：本文 1.4 图；`WindowManagerService.java` 行 1261；`DisplayAreaPolicy.java` 行 107-117。
- **为什么读**：理解树何时被创建、层级从哪来。
- **答案要点**：WMS 构造建根（行 1261）；Display 添加时由 `DisplayAreaPolicy` 构建层级（行 117）。
- **自测问题**：层级策略能否由 OEM 替换？（能，通过 `DisplayAreaPolicy.Provider`，WMS 行 1394。）

### 阶段二：主链路——树的维护操作（1 小时）

#### 第 3 步：addChild 与 setParent
- **读什么**：`WindowContainer.java` 行 696-721、726-750、556、768。
- **为什么读**：这是树结构变化的唯一入口。
- **答案要点**：比较器插入（704-712）、默认置顶（714）、最后 setParent（721）、置顶/置底哨兵（740-744）、removeChild（768）。
- **自测问题**：为什么 setParent 放在加入 mChildren 之后？（子类可能依赖父已包含自己，行 720 注释。）

#### 第 4 步：WindowToken.addWindow 串起专题 02
- **读什么**：`WindowToken.java` 行 180-186、284-305、280-281。
- **为什么读**：这是「窗口添加」与「层级树」的桥接点。
- **答案要点**：子窗口跳过（288-291）、首次建 Surface（295）、比较器插入（302）、`mBaseLayer` 比较（280-281）。
- **自测问题**：`WMS.addWindow` 哪一行调到这？（行 1843 `win.mToken.addWindow(win)`。）

#### 第 5 步：Z 序比较
- **读什么**：`WindowContainer.java` 行 2349-2370、`DisplayArea.java` 行 559-560、`WindowToken.java` 行 180-186。
- **为什么读**：理解「层级」如何从列表位置变成可比较的数值。
- **答案要点**：同父比索引（2356）、跨父找共同祖先、两级比较器。
- **自测问题**：`mChildren` 尾部是上层还是下层？（上层，行 175 注释。）

### 阶段三：细节——可见性与策略（30 分钟）

#### 第 6 步：可见性双态
- **读什么**：`WindowContainer.java` 行 1234-1261；`WindowState.java` 行 2003-2019、2053-2068、2176-2183。
- **为什么读**：可见性是窗口体系最高频的计算。
- **答案要点**：基类递归子节点、`WindowState` 重写自身判据、requested 态看 token、`isReadyForDisplay` 叠加 Surface 与 View 可见性。
- **自测问题**：`mHasSurface` 为假时 `isVisible` 一定为假吗？（是，行 2054。）

#### 第 7 步：DisplayArea Type 约束
- **读什么**：`DisplayArea.java` 行 679-710、104-108、556-560。
- **为什么读**：理解层级规则如何被数据结构固化。
- **答案要点**：三种 Type、checkChild/checkSiblings、Tokens 按类型排序。
- **自测问题**：`ABOVE_TASKS` 能包含 `BELOW_TASKS` 吗？（不能，行 697 的 checkState。）

### 阶段四：动手验证（30 分钟）

```bash
adb shell dumpsys window displays          # 每块屏的 DisplayArea 层级
adb shell dumpsys window windows > wins.txt # 所有 WindowState 与 token
adb shell dumpsys window | grep -iE "DisplayArea|WindowToken|TaskDisplayArea"
adb logcat -d | grep -iE "WindowContainer|DisplayArea|checkChild"
```
**观察重点**：`dumpsys window displays` 会按层级缩进打印 DisplayArea/Task/WindowToken/WindowState，与 1.4 的树形图一一对应；这是验证「读码理解是否正确」最快的方式。

---

## 6. 边界说明

### 深入分析（强耦合的跨进程 / Native 环节）
- **Surface 事务**：`WindowContainer.mSurfaceControl`（行 193）与 `mLastLayer`（行 194）通过 `setLayer`（行 660）/`setRelativeLayer`（行 658）提交给 SurfaceFlinger；SF 侧合成属 Native 层，详见 `sf/02_display_pipeline`。
- **配置分发**：`WindowContainer extends ConfigurationContainer`（行 134），父节点配置变化会向子树分发；配置计算细节属 `wms/04_display_content`。
- **转场动画**：`isVisibleRequested`（行 2008）与 `mAnimatingExit`（行 2054）涉及 Windowless/Shell 转场，具体动画执行属 `wms/05_animation`。
- **Input 目标**：`WindowState implements InputTarget`（行 279），输入目标更新由 `DisplayContent.getInputMonitor`（专题 02 行 1899）驱动，详见 `wms/06_input_focus`。

### 简要说明（弱相关）
- **Task/ActivityRecord**：它们也是 `WindowContainer` 子类，但由 ATMS 管理，属 `ams/02_activity_lifecycle`。
- **父窗口关系**：子窗口的 `mParentWindow` 不体现在 `mChildren` 中，`WindowToken.addWindow` 行 288-291 直接 return。
- **Feature 与 Organizer**：`DisplayAreaPolicyBuilder.Feature`（行 646）可对应 `IDisplayAreaOrganizer` 由系统 UI 控制，属系统窗口专题 `wms/08_system_windows`。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 WindowState 与窗口层级树"]
    WC["WindowContainer 基类 行134"]
    ROOT["RootWindowContainer 行169"]
    DC["DisplayContent 行263"]
    DA["DisplayArea 行68"]
    DAP["DisplayAreaPolicyBuilder 行145"]
    TOK["WindowToken 行66"]
    WS["WindowState 行278"]
    TASK["Task 与 ActivityRecord"]
    SF["SurfaceFlinger"]
    SELF -->|继承公共能力| WC
    WC -->|子节点是 DisplayContent| ROOT
    ROOT -->|每屏一个| DC
    DC -->|按 Type 分层| DA
    DAP -->|build 生成层级 行329| DA
    DA -->|承载窗口归属| TOK
    TOK -->|按 Z 序挂窗口 行302| WS
    TASK -->|任务也挂在 DisplayArea 下| DA
    WS -->|setLayer 行660| SF
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件(相对 AOSP 根) | 处理的主要业务 |
|---|---|---|---|
| WindowContainer | 所有节点的公共基类：父子、Z 序、可见性 | `frameworks/base/services/core/java/com/android/server/wm/WindowContainer.java` | mChildren（175）、compareTo（2349）、isVisible（1234） |
| RootWindowContainer | 树根，子节点为 DisplayContent | `frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java` | 全局容器树入口（行 169） |
| DisplayContent | 屏节点，DisplayArea 树起点 | `frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java` | 显示归属、输入监视、窗口层级（行 263） |
| DisplayArea | 分层容器，Type 约束 | `frameworks/base/services/core/java/com/android/server/wm/DisplayArea.java` | ABOVE/BELOW/ANY（679-685）、Tokens（556） |
| DisplayAreaPolicyBuilder | 声明式构建层级策略 | `frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicyBuilder.java` | validate（209）、build（329）、Feature（646） |
| WindowToken | 窗口归属容器 | `frameworks/base/services/core/java/com/android/server/wm/WindowToken.java` | addWindow（284）、mWindowComparator（180） |
| WindowState | 窗口实体与可见性计算 | `frameworks/base/services/core/java/com/android/server/wm/WindowState.java` | isVisible（2003）、attach（1297） |
| ActivityTaskManagerService | Task/ActivityRecord 也是容器节点 | `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java` | Activity/Task 栈管理，与 WMS 共锁 |

### 7.3 逐模块业务说明
**1. WindowContainer —— 公共能力的载体。** 行 134 的基类提供 `mParent`（148）、`mChildren`（175）、`addChild`（696）、`removeChild`（768）、`compareTo`（2349）、`isVisible`（1234）等全部树操作。**边界**：基类只管「树」本身，具体语义由子类重写（如 WindowState 的可见性）。
**2. RootWindowContainer 与 DisplayContent —— 根与屏。** 根（行 169）按屏组织 DisplayContent（行 263）；后者既是屏幕总管，也是 DisplayArea 树的起点。**边界**：Display 设备发现归 DMS，本模块只组织窗口。
**3. DisplayArea 与策略构建 —— 可配置的层级。** `DisplayArea`（行 68）用 Type（679-685）固化「任务之上/之下」规则；`DisplayAreaPolicyBuilder`（行 145）用 Builder + Feature 声明层级，`build`（329）生成结果。**边界**：OEM 可通过资源替换策略，WMS 只消费结果。
**4. WindowToken —— 归属层。** 行 66 的容器持有 token（70）与 windowType（73），`addWindow`（284）把 WindowState 按 `mBaseLayer`（280-281）插入。**边界**：token 管一组窗口的归属与策略，不管单个窗口内容。
**5. WindowState —— 叶子实体。** 行 278 的窗口实体持有 Surface、InputChannel 与可见性状态；`attach`（1297）做会话记账，`isVisible`（2003）算可见性。**边界**：单个窗口的状态在这里，层级位置由 token 决定。
**6. SurfaceFlinger 与 ATMS —— 两侧边界。** SF 侧：`setLayer`（行 660）提交图层属性，合成属 Native。ATMS 侧：Task/ActivityRecord 也是容器节点，与 WMS 共用 `mGlobalLock`（专题 01）。**边界**：Activity 栈归 ATMS，窗口层级归 WMS。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解
- **「WindowState 的子窗口挂在 mChildren 里」——错。** `WindowToken.addWindow` 行 288-291 对子窗口直接 return；子窗口通过 `mParentWindow` 关联。
- **「mChildren 尾部是下层」——错。** 行 175 注释明确尾部是最顶层。
- **「isVisible 只看自己」——对 WindowState 对、对基类错。** 基类行 1234 递归子节点，WindowState 行 2003 重写为自身判据。
- **「DisplayArea 的 Type 只是标记」——错。** `checkChild`（行 694）在子节点变化时断言，非法层级会直接抛异常。
- **「层级树在 WMS 构造时全部建好」——不准确。** 构造只建根（`WindowManagerService.java` 行 1261）；DisplayContent 与 DisplayArea 在 Display 添加时构建。
- **「Z 序是独立数值字段」——错。** 位置即顺序，靠 `compareTo`（行 2349）索引比较。

### 8.2 可用调试命令
```bash
adb shell dumpsys window displays                  # DisplayArea 层级树
adb shell dumpsys window windows > wins.txt        # 所有 WindowState 与 token
adb shell dumpsys window | grep -iE "DisplayArea|WindowToken|TaskDisplayArea"
adb logcat -d | grep -iE "DisplayArea|checkChild|WindowContainer"
```

### 8.3 版本差异（本基线现状）
- **`WindowState.attach` 的 MSync 扩展**：行 1298-1307 调 `mWmsExt.getMaxRefreshRate` 设置 `mMaxFPS`，社区 AOSP 无此段。
- **`DisplayAreaPolicyBuilder` 的 Feature 机制**：行 646 的 `Feature` 与 `setSelectRootForWindowFunc`（行 182）支持 OEM 定制层级，较新版本特征。
- **`WindowContainer.mLastLayer` 缓存**：行 194、`setLayer` 行 660，避免重复下发事务，属较新优化。
- **`WindowState` 大量可见性方法**：`isVisible`（2003）、`isVisibleRequested`（2008）、`wouldBeVisibleIfPolicyIgnored`（2053）、`isReadyForDisplay`（2176）分层细致，是本基线的完整体系。

### 8.4 面试陷阱
- 问「层级树从根到叶」→ 必须说出 RootWindowContainer → DisplayContent → DisplayArea/Task → WindowToken → WindowState 五层。
- 问「Z 序怎么实现」→ mChildren 尾部最顶（行 175），compareTo 比索引（2356），比较器按类型/层排序。
- 问「Token 与 WindowState 关系」→ token 是一组窗口的容器（行 66），按 mBaseLayer 排序（280-281）。
- 问「isVisible 与 isVisibleRequested」→ 实际态 vs 目标态，转场动画期间分离。
- 问「DisplayArea Type 约束」→ ABOVE/BELOW/ANY，checkChild 断言（694）。
- 问「树何时建好」→ WMS 构造只建根（WMS 行 1261），Display 添加时才建 DisplayArea 层级。

### 8.5 与其它专题衔接
- WMS 启动与全局锁：`wms/01_launch`。
- 窗口添加如何挂进这棵树：`wms/02_window_add`（`WMS.addWindow` 行 1843）。
- DisplayContent 创建与 Display 添加：`wms/04_display_content`。
- 转场动画驱动 requested 态：`wms/05_animation`。
- 输入焦点与窗口层级：`wms/06_input_focus`。
- 图层属性提交与 SF 合成：`sf/02_display_pipeline`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读懂层级树」变成「讲得出、画得出」：先用 ZPD 判断自己缺哪块脚手架，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮扛同事追问、第 3 轮讲给面试官并迁移到「任意容器树结构」场景。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道树结构、父子节点、列表末端通常是上层；知道 WMS 里有 WindowState、WindowToken、DisplayArea 这些名字 | 不看本文能说出「树可以用来表达包含关系，遍历顺序可以表达优先级」 | 答不出先补基本数据结构与 `wms/01_launch` 中 `mRoot` 的来历 |
| 最近发展区（借力可学会） | `WindowContainer` 基类与 `mChildren` 尾部最顶、`addChild` 比较器插入与 `compareTo` 索引比较、`WindowToken.addWindow` 桥接、`DisplayArea` 三种 Type 约束、`isVisible`/`isVisibleRequested` 双态、`DisplayAreaPolicyBuilder.build` 流程 | 借助 2.1-2.8 的代码锚点与 1.4 总览图，能画出五层树并复述「挂载 → 排序 → 可见性」 | 先看 1.4 图 → 顺 2.1-2.5 读码 → 合上文档手画树 → 卡壳处只回看对应行 |
| 超出当前区（暂不要求） | SurfaceFlinger 图层合成细节、OEM 通过资源替换 `DisplayAreaPolicy.Provider` 的具体配置、`Task`/`ActivityRecord` 在 ATMS 中的完整生命周期、配置分发计算细节 | 知道属于 SF/策略配置/ATMS 边界即可，不要求改 | 读第 6 章边界说明；后续看 `wms/04_display_content`、`wms/05_animation`、`ams/02_activity_lifecycle` |

**先行组织者（读前 30 秒）**：把窗口层级想成一栋「多层写字楼」——`RootWindowContainer` 是整栋楼，`DisplayContent` 是每一层楼面（每块屏一层），`DisplayArea` 是按楼层规矩划出的功能区（任务区上方/下方），`WindowToken` 是一间间办公室（一组相关窗口），`WindowState` 是办公桌（具体窗口）。楼里越靠后（列表尾部）的办公室越靠近前台，遮住后面的；物业规定任务区下方只能放壁纸类功能区，不能乱塞。

**本专题 3 个代码锚点（记住这 3 处，层级主链就散不了）**：
1. `WindowContainer.java` 行 175 的 `mChildren`（按 z-order，最顶在尾部）与行 696-721 的 `addChild`：树结构维护的唯一入口。
2. `WindowToken.java` 行 284 的 `addWindow` 与行 302 `addChild(win, mWindowComparator)`：专题 02 的 `WMS.addWindow` 行 1843 通过这里挂树。
3. `WindowState.java` 行 2003 的 `isVisible` 与行 2008 的 `isVisibleRequested`：实际可见性与目标可见性的分离。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `WindowContainer`、`Z 序`、`Insets` 这些词，讲清「窗口在系统里是怎么排座位的」。

**我的 30 秒人话版**：
> 系统把所有窗口放进一棵像公司组织架构的树：最上面是整台设备的根，下面每块屏幕是一个部门，部门里再按「任务区上面/下面」分区，每个分区里有一间间办公室（同一类窗口），办公室里摆着具体窗口。座位前后怎么排？就看同一间办公室里名单的顺序——排在名单最后面的座位最靠前，会挡住前面的。想显示某个窗口，要一路检查：它自己有没有画布、有没有正在退出或销毁、它所属的办公室是不是可见。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「名单最后面就是最前面」有依据吗 | `WindowContainer.java` 行 175 注释「按屏幕上的 z-order 排列，最顶的在列表尾部」；`addChild` 行 714 默认加到最后 | 树用列表顺序代替单独字段表示 Z 序；插入时用比较器找位置，找不到就加到尾部即置顶 |
| 「分区的上下规矩谁定」 | `DisplayArea.java` 行 679-685 的 `ABOVE_TASKS`/`BELOW_TASKS`/`ANY`；`Type.checkChild` 行 694-702 | 规则不是靠运行时 if，而是 `onChildPositionChanged`（行 104-108）调 `checkChild` 断言，放错直接抛异常 |
| 「可见到底看几个条件」 | `WindowState.java` 行 2003-2005 `isVisible()`、行 2053-2058 `wouldBeVisibleIfPolicyIgnored()` | 自身可见 = 忽略策略时可见（有 Surface、父不隐藏、非退出/销毁、壁纸要求 token 可见）&& 策略/Insets 允许；目标态另有 `isVisibleRequested`（行 2008-2019） |

**本轮过关标准**：合上文档，能在纸上画出「根 → 屏 → 分区 → 办公室 → 座位」五层，并说出「Z 序在哪存」「怎么插入」「可见性看哪几个条件」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 4 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`WindowState` 的子窗口为什么不在它的 `mChildren` 里？
   - **答**：`WindowToken.addWindow` 行 288-291 对 `win.isChildWindow()` 直接 return；子窗口由 `mParentWindow` 关联、仍挂在同一 token 下，避免重复挂载。
   - **源码证据**：第 2.4 节、Q1 追问、8.1 节。
2. **追问**：两个窗口不在同一父节点下，`compareTo` 还能比较吗？
   - **答**：同父时行 2356 直接比 `mParent.mChildren` 中的索引；不同父时用 `getParents`（行 2362-2363）找共同祖先再比。
   - **源码证据**：第 2.3 节、Q2。
3. **追问**：`addChild` 为什么先加入 `mChildren`，最后才 `child.setParent(this)`？
   - **答**：行 721 放在最后，注释（行 720）说明子类可能依赖「父节点已包含自己」；行 697-700 还防一个容器有两个父节点（`mReparenting` 除外）。
   - **源码证据**：第 2.3 节、Q3。
4. **追问**：`DisplayAreaPolicyBuilder` 为什么先 `validate()`，不直接构建？
   - **答**：`build()` 行 330 先 `validate()`（实现行 209），检查根已设置、id 唯一、IME 容器与默认 TaskDisplayArea 恰好一个、id 不超过 `FEATURE_VENDOR_LAST` 等；层级策略常由 OEM 配置，提前报错比半构建更易排查。
   - **源码证据**：第 2.8 节、Q6。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`mChildren` 尾部是下层」→ 错。行 175 注释明确尾部是最顶层。
- **反例 2**：「`isVisible` 只看自己」→ 对 `WindowState` 对、对基类错。基类行 1234 递归子节点，`WindowState` 行 2003 重写为自身判据。
- **反例 3**：「`DisplayArea` 的 Type 只是标记」→ 错。`checkChild`（行 694）在子节点变化时断言，非法层级直接抛异常。
- **反例 4**：「WMS 构造时整棵树都建好」→ 不准确。构造只建根（`WindowManagerService.java` 行 1261），DisplayContent 与 DisplayArea 在 Display 添加时才构建。
- **边界**：`WindowState.attach()` 行 1298-1307 的 MSync 扩展只增加帧率查询，不改变行 1309 `mSession.windowAddedLocked()` 的会话记账核心。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出五层结构或把 `mChildren` 顺序说反 → 回看 1.4 图、2.2、Q1。
2. 把 `isVisible` 与 `isVisibleRequested` 混为一谈，或漏掉 `mAnimatingExit`/`mDestroying` → 回看 2.5、2.6、Q7。
3. 解释不了 `WindowToken.addWindow` 在专题 02 与 03 之间的桥接作用 → 回看 2.4、第 3.1 节、Q8。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用三句话 + 一张手绘板书讲清窗口层级树，并能迁移到其他「树形容器 + 列表序优先级」的设计。

**三句话压缩版**：
1. **是什么**：WMS 用一棵以 `RootWindowContainer`（行 169）为根、`DisplayContent`（行 263）分屏、`DisplayArea`/`Task`/`WindowToken`（行 66）为中间层、`WindowState`（行 278）为叶子的 `WindowContainer`（行 134）树组织所有窗口。
2. **怎么走**：`WindowToken.addWindow` 行 284 → 子窗口跳过（行 288-291）→ 首次建 SurfaceControl（行 295）→ `addChild(win, mWindowComparator)` 行 302 用比较器（行 280-281 `mBaseLayer`）插入 `mChildren`（行 175，尾部最顶）→ `setParent`（行 721）；DisplayArea 层级由 `DisplayAreaPolicyBuilder.build`（行 329）生成；可见性由 `isVisible`（行 2003）/`isVisibleRequested`（行 2008）自顶向下计算。
3. **为什么/边界**：树让移动/隐藏整组窗口变成父节点操作，列表顺序即 Z 序省去额外字段，Type 断言把分区规则固化到结构；SF 合成与 OEM 策略配置属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部画 `RootWindowContainer 169`，下挂两个 `DisplayContent 263` 方框标「每屏一个」。
- 每个屏下画三层横条：`BELOW_TASKS`（壁纸）、`ANY`/`TaskDisplayArea`（任务）、`ABOVE_TASKS`（状态栏），标 `checkChild 694`。
- 在中间层下画 `WindowToken 66`（标 `token 70 / windowType 73`），再挂 `WindowState 278` 叶子，并在 `mChildren` 列表尾部画箭头标「最顶」。
- 右侧写三步挂载：`addWindow 284 → addChild 302 → setParent 721`；底部写可见性两问：`isVisible 2003` / `isVisibleRequested 2008`。

**迁移题（换场景仍用同一框架）**：
- 问题：如果让你给一个「自定义的多屏窗口策略」排查「状态栏跑到任务下面」或「壁纸盖住应用」的层级错乱，按本文树模型怎么定位？
- 参考思路：先用 `dumpsys window displays` 看树的缩进与层级顺序（与 1.4 图对照），确认 `DisplayArea` 的 Type 是否合法（`checkChild` 行 694 会拦截非法组合），再查 `WindowToken.mWindowComparator` 行 180/280-281 的 `mBaseLayer` 排序与 `DisplayArea.Tokens` 行 559-560 的 `getWindowLayerFromType`，最后看 `isVisible`/`isVisibleRequested`（行 2003/2008）与 `mHasSurface`/`mAnimatingExit`（行 2054）判断实际显示。
- **参考思路的正确性提示**：具体故障需以现场 dumpsys 与日志为准，本文行号只对应本基线。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出五层树并标出 `WindowToken.addWindow`（行 284）、`addChild`（行 696/721）、`compareTo`（行 2356）三个点。
2. 解释 Z 序为什么不用独立字段，以及 `WindowToken` 与 `DisplayArea.Tokens` 两级比较器各按什么排序。
3. 给定「某个 WindowState 的 `isVisible` 为 false 但 `isVisibleRequested` 为 true」，列出 `wouldBeVisibleIfPolicyIgnored`（行 2053-2058）里的排查项与 token 检查点（行 2012）。

**回到原文补课路径**：
- 基类与树维护：回看 2.1、2.3、第 4 章 Q2/Q3。
- 中间层与策略：回看 2.4、2.7、2.8、Q4/Q5/Q6。
- 叶子与可见性：回看 2.5、2.6、Q7/Q8。
- 边界与调试：回看第 6、8 章；衔接 `wms/02_window_add`、`wms/04_display_content`、`wms/05_animation`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
