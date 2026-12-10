# WindowState 与窗口层级树 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/03_window_hierarchy/WindowState与窗口层级树.md`](../03_window_hierarchy/WindowState与窗口层级树.md)（层级设计、面试答案都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：读过专题 01（知道 `mRoot = new RootWindowContainer(this)` 在 WMS 行 1261）、专题 02（知道 `WMS.addWindow` 行 1843 调 `mToken.addWindow`）；了解 Java 泛型与 `Comparator`；知道「Z 序」指图层上下顺序。
> **预计时长**：2.5-3 小时（Stage 1 约 25 分钟，Stage 2-3 各 40 分钟，Stage 4 约 35 分钟，Stage 5 约 40 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`。所有行号均由作者在本基线用 `grep -n` / `sed -n` 核实，未核实处只写方法名。

**关键行号速查表**：

| 节点 / 操作 | 类 / 方法 | 核实行号 |
|---|---|---|
| 公共基类 | `class WindowContainer` | 134 |
| 父引用 / 子列表 | `mParent` / `mChildren` | 148 / 175 |
| 位置哨兵 | `POSITION_TOP` / `POSITION_BOTTOM` | 140 / 141 |
| 树根 | `class RootWindowContainer` | 169 |
| 屏节点 | `class DisplayContent` | 263 |
| token 节点 | `class WindowToken` / `token` / `windowType` | 66 / 70 / 73 |
| 叶子 | `class WindowState` | 278 |
| 插入 | `addChild(child, comparator)` | 696-721 |
| 比较 | `compareTo` | 2349-2357 |
| 可见性 | 基类 `isVisible` / `isVisibleRequested` | 1234 / 1253 |
| 子窗口可见性 | `WindowState.isVisible` / `wouldBeVisibleIfPolicyIgnored` | 2003 / 2053 |
| 分层类型 | `DisplayArea.Type` / `checkChild` | 679 / 694 |
| 策略构建 | `DisplayAreaPolicyBuilder.build` / `HierarchyBuilder.build` | 329 / 486 |

---

## Stage 1：先认清树的形状——五个类声明决定一切

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowContainer.java` 行 **134-141**、**148**、**175**、**193-194**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\RootWindowContainer.java` 行 **169-170**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java` 行 **263**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowToken.java` 行 **66-73**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java` 行 **278-279**。

**先看什么（带着问题）**：
1. 五个节点类各自的「父类型 / 子类型」是什么？
2. `mChildren` 是普通 `List` 还是 `WindowList`？尾部代表最上层还是最下层？
3. `DisplayContent` 继承的是 `WindowContainer` 还是 `RootDisplayArea`？这带来什么额外能力？
4. `WindowState` 的子节点类型也是 `WindowState`，那子窗口是挂在它下面吗？
5. `mLastLayer` 缓存的是什么？为什么需要缓存？

**答案要点（读完核对）**：
1. 行 134 `class WindowContainer<E extends WindowContainer> extends ConfigurationContainer<E>`，提供父子关系、配置分发与可见性框架。
2. 行 148 `private WindowContainer<WindowContainer> mParent = null;`；行 175 `protected final WindowList<E> mChildren = new WindowList<E>();`，注释明确「按 z-order 排列，最顶的在尾部」。
3. 行 140/141 `POSITION_TOP = Integer.MAX_VALUE`、`POSITION_BOTTOM = Integer.MIN_VALUE` 是插入位置哨兵。
4. `RootWindowContainer` 行 169 `class RootWindowContainer extends WindowContainer<DisplayContent>`——根的子节点是各屏；`DisplayContent` 行 263 `class DisplayContent extends RootDisplayArea implements WindowManagerPolicy.DisplayContentInfo`——它本身就是 DisplayArea 树的一部分。
5. `WindowToken` 行 66 `class WindowToken extends WindowContainer<WindowState>`，行 70 `final IBinder token;`、行 73 `final int windowType;`。
6. `WindowState` 行 278-279 `public class WindowState extends WindowContainer<WindowState> implements WindowManagerPolicy.WindowState, InsetsControlTarget, InputTarget`。
7. 行 193 `protected SurfaceControl mSurfaceControl;`、行 194 `private int mLastLayer = 0;`——后者用于缓存上次下发的 layer（用途据字段名与专题推断，需核实）。

**自测问题**：
1. 从根到叶的顺序是什么？（答：`RootWindowContainer` → `DisplayContent` → `DisplayArea`/`TaskDisplayArea` → `Task`/`WindowToken` → `WindowState`。）
2. `mChildren` 的 index 0 是最上层还是最下层？（答：最下层；尾部最上层。）

---

## Stage 2：树怎么改——`addChild` 与 `compareTo` 是 Z 序的全部秘密

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowContainer.java` 行 **696-721**、**768 起**、**828**、**912-914**、**2349-2363**。

**先看什么（带着问题）**：
1. `addChild(child, comparator)` 如何找到插入点？找不到时插到哪？
2. 行 721 为什么把 `child.setParent(this)` 放在最后？
3. `compareTo` 在「同一个父节点」和「不同父节点」两种情况下分别怎么比？
4. `removeChild` 与 `positionChildAt` 各自触发什么后续动作？

**答案要点（读完核对）**：
1. 行 696 `protected void addChild(E child, Comparator<E> comparator)`；行 697-700 先拒绝「已有父节点且非 reparenting」的容器。
2. 行 704-712 线性扫描 `mChildren`，遇到 `comparator.compare(child, existing) < 0` 就记下 `positionToAdd`；行 714 `mChildren.add(child)` 表示追加到尾部（最上层）；行 717 `mChildren.add(positionToAdd, child)` 表示按序插入。
3. 行 721 `child.setParent(this)` 放在最后，注释（行 720）说明「子类可能依赖父节点已加入」。
4. 行 2349-2357：同父时 `return list.indexOf(this) > list.indexOf(other) ? 1 : -1`——**索引就是 Z 序**；不同父时行 2361-2363 `getParents(...)` 找共同祖先再比（后续逻辑）。
5. 行 768 `removeChild(E child)` 从 `mChildren` 摘除；行 828 `mParent.removeChild(this)` 是自我摘除入口；行 912 `positionChildAt(int position, E child, boolean includingParents)` 重排兄弟顺序并触发层级更新。

**自测问题**：
1. 如果比较器永远返回 `> 0`，新窗口会出现在哪？（答：追加到尾部，即最上层。）
2. 为什么不能直接给 `mParent` 赋值？（答：绕过 `setParent` 会漏掉配置更新、层级重算等副作用。）

---

## Stage 3：`WindowToken`——归属层与「按类型排序」的比较器

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowToken.java` 行 **66-80**、**178-190**、**284-306**。

**先看什么（带着问题）**：
1. `WindowToken` 持有的 `token` 与 `windowType` 分别来自哪里、给谁用？
2. 比较器 `mWindowComparator` 的第一条规则是什么？不满足会怎样？
3. `addWindow` 为什么对子窗口直接 `return`？
4. 第一次往 token 里加窗口时，除了挂子节点还做了什么？
5. `mWindowsChanged = true` 的意义是什么？

**答案要点（读完核对）**：
1. 行 70 `final IBinder token;`、行 73 `final int windowType;`——正是专题 02 中 `WMS.addWindow` 行 1572/1576 以及行 1634 起的类型校验使用的字段。
2. 行 180 `private final Comparator<WindowState> mWindowComparator = ...`；行 181-184 先校验 `newWindow.mToken != token` 就抛 `IllegalArgumentException`；排序规则见行 278-281 `isFirstChildWindowGreaterThanSecond`：`newWindow.mBaseLayer >= existingWindow.mBaseLayer`。
3. 行 284 `void addWindow(final WindowState win)`；行 288-291 `if (win.isChildWindow()) return;`——子窗口由父窗口管理，避免重复挂载。
4. 行 293-298：`mSurfaceControl == null` 时行 295 `createSurfaceControl(true)`、行 298 `reassignLayer(getSyncTransaction())`，为 token 建图层节点。
5. 行 301-303 `addChild(win, mWindowComparator)` 后置 `mWmService.mWindowsChanged = true`，通知 WMS 需要重新布局/提交。

**自测问题**：
1. 子窗口最终挂在哪？（答：`WindowState` 构造时行 1243-1245 `parentWindow.addChild(this, sWindowSubLayerComparator)`，挂在父窗口的 `mChildren` 下。）
2. `WindowToken` 和 `WindowState` 谁管「归属」、谁管「状态」？（答：token 管一组窗口的归属与策略；WindowState 管单窗口 Surface/Input/可见性。）

---

## Stage 4：可见性——`isVisible` 与 `isVisibleRequested` 是两套语义

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java` 行 **2003-2019**、**2053 起**、**2176**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowContainer.java` 行 **1234-1261**。

**先看什么（带着问题）**：
1. `WindowState.isVisible()` 由哪两个条件与运算而成？
2. `wouldBeVisibleIfPolicyIgnored()` 的四个否决条件是什么？
3. 为什么 `isVisibleRequested()` 还要看 `mToken.isVisibleRequested()`？
4. 基类 `WindowContainer.isVisible()` 为什么只遍历子节点、不看自己？
5. `isReadyForDisplay()` 比 `isVisible()` 多了什么条件？

**答案要点（读完核对）**：
1. 行 2003-2005 `isVisible() { return wouldBeVisibleIfPolicyIgnored() && isVisibleByPolicyOrInsets(); }`。
2. 行 2053-2059 `wouldBeVisibleIfPolicyIgnored()`：`!mHasSurface || isParentWindowHidden() || mAnimatingExit || mDestroying` 任一成立即 false；否则若为壁纸还要求 `mToken.isVisible()`。
3. 行 2008-2019 `isVisibleRequested()`：先在本地算 `wouldBeVisibleRequestedIfPolicyIgnored() && isVisibleByPolicyOrInsets()`，当 `shouldCheckTokenVisibleRequested()` 为真时再 `return mToken.isVisibleRequested()`。
4. 行 1234-1245 基类 `isVisible()` 从尾部向前遍历 `mChildren`，任一子节点可见即返回 true；注释（行 1235-1238）解释「Task/DisplayArea 的可见性由孩子决定，而 WindowState 不是」。
5. 行 1253-1261 `isVisibleRequested()` 同理递归子节点，代表转场的目标态。
6. 行 2176 `isReadyForDisplay()` 组合了客户端 `mViewVisibility`、token 可见、`mHasSurface` 与动画状态（专题 2.5 节结论，本文未逐行核实，需核实）。

**自测问题**：
1. 转场动画进行中，`isVisible` 与 `isVisibleRequested` 哪个先变？（答：`isVisibleRequested` 反映目标态，先变；`isVisible` 要等动画结束。）
2. 壁纸窗口为什么多一条 `mToken.isVisible()` 检查？（答：壁纸是否显示由 WallpaperToken 整体决定，不看单个窗口。）

---

## Stage 5：`DisplayArea` 与策略——层级不是硬编码，是「构建」出来的

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayArea.java` 行 **68-72**、**104-108**、**556-560**、**679-710**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayAreaPolicyBuilder.java` 行 **145**、**209**、**329-346**、**486-492**、**518-521**、**541-545**、**588-593**。

**先看什么（带着问题）**：
1. `DisplayArea.Type` 有哪三种？`checkChild` 在哪一刻执行？
2. `DisplayArea.Tokens` 与普通 `DisplayArea` 的区别是什么？它的比较器按什么排序？
3. `DisplayAreaPolicyBuilder.build` 的骨架分几步？
4. `HierarchyBuilder.build` 的双循环在遍历什么？「复用」与「新建」的分界条件是什么？
5. 为什么这套层级要由 Builder 生成，而不是写死在 WMS 里？

**答案要点（读完核对）**：
1. 行 68 `public class DisplayArea<T extends WindowContainer> extends WindowContainer<T>`；行 70 `protected final Type mType;`。
2. 行 679 `enum Type`，行 681 `ABOVE_TASKS`、行 683 `BELOW_TASKS`、行 685 `ANY`；行 687 `checkSiblings` 约束兄弟顺序；行 694 `checkChild` 在 `onChildPositionChanged`（行 104-108）里被调用，非法层级直接 `checkState` 失败。
3. 行 556 `public static class Tokens extends DisplayArea<WindowToken>`；行 559-560 `Comparator.comparingInt(WindowToken::getWindowLayerFromType)`——按窗口类型层排序。
4. `build`（行 329）：行 330 `validate()` → 行 333 构建主层级 → 行 336-340 逐个构建 DisplayAreaGroup → 行 342-344 补默认选根函数 → 行 346 返回 `Result`。
5. `HierarchyBuilder.build`（行 486）：行 488 `maxWindowLayerCount = policy.getMaxWindowLayer() + 1`；行 489 `DisplayArea.Tokens[] displayAreaForLayer`；行 518 `PendingArea[] areaForLayer`；行 519 建 root、行 520 `Arrays.fill`；行 541-542 在「被打断」时新建 `PendingArea`，行 544 在连续时复用；最后行 588 `instantiateChildren(...)`、行 592 `onHierarchyBuilt(...)`。

**自测问题**：
1. 往 `ABOVE_TASKS` 的 DisplayArea 里塞一个 `BELOW_TASKS` 子节点会怎样？（答：`checkChild` 行 694 的 `checkState` 抛异常。）
2. 层级树是 WMS 构造时全部建好的吗？（答：不是。WMS 行 1261 只建根，Display 添加时才由 `configureSurfaces` 实例化策略并建 DisplayArea，见专题 04。）

---

## Stage 6：动手验证——把 dumpsys 的缩进对上树

**打开**：不需要新源码。

**先看什么（带着问题）**：
1. `dumpsys window displays` 的缩进层级能否一一对应五层节点？
2. 同一个 `WindowToken` 下多个窗口的先后顺序，能否用 `mBaseLayer` 解释？
3. 旋转后树结构会重建吗？

**答案要点（读完核对）**：
```bash
adb shell dumpsys window displays                 # DisplayArea/Task/WindowToken/WindowState 层级
adb shell dumpsys window windows > wins.txt       # 所有 WindowState、type 与 token
adb shell dumpsys window | grep -iE "DisplayArea|WindowToken|TaskDisplayArea"
adb logcat -d | grep -iE "DisplayArea|checkChild|WindowContainer"
```
1. 输出里 `DisplayArea` 的嵌套就是 `mChildren` 的父子关系；越靠后打印的兄弟越靠上（与行 175 注释一致）。
2. 同 token 下窗口按 `mBaseLayer` 排序（行 180 比较器 → 行 278-281），可在 dump 里对照类型与层级值。
3. 旋转只触发配置传播与重排，不会拆掉 `DisplayContent`；删除屏才走 `remove()`（专题 04）。

**自测问题**：
1. dump 里某个 `WindowState` 出现在 token 之外，可能是什么情况？（答：它是子窗口，挂在父窗口的 `mChildren` 下，见行 1243-1245。）
2. 想验证 `checkChild` 真的在跑，最直接的日志/崩溃信号是什么？（答：`IllegalStateException`/`checkState` 失败，栈里有 `onChildPositionChanged`。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **`mChildren` 尾部是最上层**（行 175 注释），不是最下层；`addChild` 无比较器命中时就是追加到尾部（行 714）。
2. **`WindowState` 的子窗口不在 token 的 `mChildren` 里**：`WindowToken.addWindow` 行 288-291 直接返回；子窗口在 `WindowState` 行 1243-1245 挂到父窗口下。
3. **基类与叶子的可见性方向相反**：基类 `isVisible`（行 1234）只看孩子，`WindowState.isVisible`（行 2003）只看自己。
4. **Z 序不是独立字段**：没有 `mZOrder` 之类，靠 `mChildren` 的索引 + `compareTo`（行 2356）。
5. **`DisplayContent` 继承 `RootDisplayArea`**（行 263），不是直接继承 `WindowContainer`；理解这点才能看懂 Type 校验为何也作用于屏。
6. **树不是构造时全建好**：WMS 行 1261 只建 `mRoot`；`DisplayArea` 由 `configureSurfaces` 触发策略构建（专题 04）。
7. **本基线 OEM 段**：`WindowState.attach` 行 1298-1307 的 MSync `mMaxFPS` 不属于层级逻辑，读 2.5 节时跳过。
8. **`DisplayArea.Tokens` 的比较器按「窗口类型层」排序**（行 559-560），不是按创建时间。

---

## 通关标准

- 能用自己的话讲出主链：**`mRoot` 建根 → 每屏一个 `DisplayContent` → 策略生成 `DisplayArea` 层级 → `WindowToken` 承载归属 → `WindowState` 挂在 token（或父窗口）下 → `mChildren` 索引决定 Z 序 → 可见性自顶向下递归**。
- 能在源码里指出关键分支：`addChild` 的比较器插入（行 704-717）、`compareTo` 同父比索引（2356）、子窗口提前返回（288-291）、`checkChild`（694）。
- 能回答全部自测问题，尤其是「尾部是最顶层」与「子窗口挂哪」。
- 能把 `dumpsys window displays` 的缩进与五层节点对上号。

---

## 回到专题

- 第 1 章 1.4 层级树总览图——先对照 Stage 1 的五个类声明。
- 第 2 章 2.1-2.8——按 Stage 1-5 顺序读：基类 → 类声明 → 树操作 → Token → 可见性 → DisplayArea → 策略。
- 第 3 章 3.1/3.3——用「从窗口挂载到层级生效」与「可见性状态流转」复核 Stage 2/4。
- 第 4 章 Q1/Q2/Q4/Q7/Q9——检验能否说出根到叶、Z 序实现、token 关系。
- 第 6 章「边界说明」——确认 Surface 事务、配置分发、转场动画的边界。
- 第 8 章 8.3「版本差异」——对照本文卡点 7。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
