# 窗口动画与转场机制 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/05_animation/窗口动画与转场机制.md`](../05_animation/窗口动画与转场机制.md)（原理、面试答案、模块关系在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 `SurfaceControl` / `SurfaceControl.Transaction` 是「图层句柄 + 批量属性提交」；知道 `Choreographer` 按 VSync 回调；理解「窗口」在 WMS 里是 `WindowState`、在 SurfaceFlinger 眼里是 `SurfaceControl`。不需要预先读过动画代码。
> **预计时长**：3 小时（Stage 1 约 25 分钟，Stage 2-5 各 30-40 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。本文行号全部来自该基线上实际执行的 `grep -n` / `sed`，与专题正文不一致处以本文为准。

**关键行号速查表**（读码时贴在旁边）：

| 落点 | 文件 | 核实行号 |
|---|---|---|
| 取事务 | `WindowAnimator.java` | 98 |
| 取 SF 版 Choreographer | 同上 | 100 |
| 帧回调入口 `animate` | 同上 | 134 |
| 先排下一帧 | 同上 | 140 |
| 开全局事务 | 同上 | 151 |
| 每屏推进 / 准备图层 | 同上 | 164 / 165 |
| 并入全局事务 / 关事务 | 同上 | 222 / 223 |
| 默认时长 / 超时 / 上限 | `AppTransition.java` | 153 / 159 / 160 |
| `prepare` / `goodToGo` | 同上 | 354 / 367 |
| 转场就绪判定 | `AppTransitionController.java` | 182（判定 184-187） |
| 延迟启动 / 恢复启动 | 同上 | 282 / 299 |
| 单窗口加载动画 | `WindowStateAnimator.java` | 611 |
| leash 逐帧应用到事务 | `SurfaceAnimationRunner.java` | 279 |
| 动画事务提交 | 同上 | 354-357 |

---

## Stage 1：先看「心跳」——WindowAnimator 一帧到底做了什么

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowAnimator.java` 行 **92-170**、行 **210-225**、行 **295-305**。

**先看什么（带着问题）**：
1. 本类专属的 `SurfaceControl.Transaction` 从哪里来？为什么不直接 `new`？
2. `Choreographer` 用的是 App 实例还是 SF 实例？哪一行能证明？
3. 帧回调在哪个锁下执行？先排下一帧还是先干活？
4. 一帧内对每个 `DisplayContent` 调了哪两个方法？
5. 最后是 `apply()` 还是并入全局事务？

**答案要点（读完核对）**：
1. 行 98 `mTransaction = service.mTransactionFactory.get()`——事务由工厂产出，便于测试注入，也保证与 WMS 其它事务同源。
2. 行 100 `Choreographer.getSfInstance()`，跑在 `mService.mAnimationHandler` 上；动画跟随 SurfaceFlinger 节拍，而不是 App 的 vsync-app。
3. 帧回调先把 `mAnimationFrameCallbackScheduled` 置 false，再在 `mService.mGlobalLock` 下调 `animate(frameTimeNs, vsyncId)`；因此动画推进与窗口树修改串行。
4. `animate`（行 134）第一件事是 `scheduleAnimation()`（行 140）——注释写明为了让背压连续；随后行 143 把纳秒换成毫秒，行 151 `openSurfaceTransaction()` 开事务。
5. 行 164 `dc.updateWindowsForAnimator()` 推进每个窗口的动画状态，行 165 `dc.prepareSurfaces()` 把本帧变换写进事务；行 222 `SurfaceControl.mergeToGlobalTransaction(mTransaction)`，行 223 `closeSurfaceTransaction("WindowAnimator")` 统一提交。**本类不直接 `apply()`**。
6. 行 299 `scheduleAnimation()` 用 `mAnimationFrameCallbackScheduled` 去重，行 302 `postFrameCallback` 只注册一次。

**自测问题**：
- 如果把行 140 的 `scheduleAnimation()` 挪到 `animate` 末尾，掉帧时会发生什么？（提示：背压中断，后续帧不再被驱动。）
- `mergeToGlobalTransaction` 和 `mTransaction.apply()` 的语义差别是什么？（提示：前者并入 WMS 全局事务，随 `closeSurfaceTransaction` 一起生效。）

---

## Stage 2：再看「状态机」——AppTransition 的三个数值与两个动作

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\AppTransition.java` 行 **150-200**、行 **354-380**。

**先看什么（带着问题）**：
1. 默认动画时长、转场超时、自定义动画上限分别是多少？
2. `AppTransition` 是全局单例还是每屏一份？哪个字段证明？
3. `prepare()` 在什么条件下返回 true？它把状态置成什么？
4. `goodToGo()` 清空了哪两个集合/标志，又把状态推进到什么？

**答案要点（读完核对）**：
1. 行 153 `DEFAULT_APP_TRANSITION_DURATION = 336`（ms）；行 159 `APP_TRANSITION_TIMEOUT_MS = 5000`；行 160 `MAX_APP_TRANSITION_DURATION = 3 * 1000`。
2. 行 164 `private final DisplayContent mDisplayContent`——每屏一份，副屏转场互不干扰；行 166 `mTransitionAnimation` 是资源加载器。
3. 行 354 `prepare()`：不在 RUNNING 时，行 356 置 `APP_STATE_IDLE`、行 357 `notifyAppTransitionPendingLocked()`，返回 true；否则返回 false。
4. 行 367 `goodToGo(...)`：行 368 清 `mNextAppTransitionFlags`、行 369 清 `mNextAppTransitionRequests`、行 370 置 `APP_STATE_RUNNING`，然后通知 `notifyAppTransitionStartingLocked`。它返回的是「是否需要再做一次 layout」的位图，不是布尔值。

**自测问题**：
- 336ms 和 5000ms 各自防的是什么问题？（提示：一个是视觉节奏，一个是 App 画不出首帧时的兜底。）
- 为什么 `goodToGo` 的返回值是 int？（提示：`FINISH_LAYOUT_REDO_*` 位图。）

---

## Stage 3：转场门禁——handleAppTransitionReady 为什么常常「什么都不做」

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\AppTransitionController.java` 行 **182-300**。

**先看什么（带着问题）**：
1. 三个 `transitionGoodToGo` 分别检查谁？任一不过会怎样？
2. 日志里哪一句能证明「真的开始转了」？
3. `deferStartingAnimations()` / `continueStartingAnimations()` 为什么把 `applyAnimations` 包在中间？
4. 谁把「转场已完成」写回 `AppTransition`？

**答案要点（读完核对）**：
1. 行 182 入口；行 184 检查 `mDisplayContent.mOpeningApps`，行 185 检查 `mChangingContainers`，行 186 检查 TaskFragment；任一失败行 187 直接 `return`——动画根本没启动，这是「转场卡住」的第一嫌疑点。
2. 行 191 `ProtoLog.v(WM_DEBUG_APP_TRANSITIONS, "**** GOOD TO GO")`，可用 `WM_DEBUG_APP_TRANSITIONS` 打开。
3. 行 282 `deferStartingAnimations()` 先挂起启动，行 284-285 `applyAnimations(...)` 批量创建 leash，行 299 在 `finally` 里 `continueStartingAnimations()` 统一放行——避免多个动画各自起跑造成不同步。
4. 行 294 `appTransition.goodToGo(...)` 推进 RUNNING；行 296 `postAnimationCallback()`；行 297 `appTransition.clear()` 清理下一次转场的意图。

**自测问题**：
- 只看到 `AppTransitionReady` trace 开始、没有 `GOOD TO GO` 日志，说明卡在哪？（提示：三个就绪判定之一。）
- 为什么 `continueStartingAnimations` 必须放在 `finally`？（提示：中间抛异常也要放行，否则后续动画永久挂起。）

---

## Stage 4：动画落到窗口——WindowStateAnimator 选资源、挂 Animation

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\AppTransitionController.java` 行 **834-852**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowStateAnimator.java` 行 **611-680**。

**先看什么（带着问题）**：
1. `applyAnimations` 最终对每个 `WindowContainer` 调了什么？
2. 已经在播同方向动画时，`applyAnimationLocked` 会重复加载吗？
3. IME 窗口的入场动画多了哪几步？
4. 动画资源有哪三条来源路径？

**答案要点（读完核对）**：
1. 行 834 的 `applyAnimations(ArraySet<WindowContainer> ...)` 遍历容器，行 851 `wc.applyAnimation(animLp, transit, visible, voiceInteraction, transitioningDescendants)`；真正的 leash 创建在 `WindowContainer`/`SurfaceAnimator` 内部（方法级，未逐行展开）。
2. 行 611 入口；行 612-615：`mWin.isAnimating() && mAnimationIsEntrance == isEntrance` 时直接返回 true，复用现有动画，避免重启动画闪烁。
3. 行 619-623：入场且是 IME 时，先 `adjustForImeIfNeeded()`、`setDisplayLayoutNeeded()`、`requestTraversal()`，让输入法先完成布局再播。
4. 行 629 `mWin.mToken.okToAnimate()` 是总开关（显示冻结时不播）；行 630 `selectAnimation` 返回 `ANIMATION_STYLEABLE` 时走行 655 `loadAnimationAttr(...)`（读窗口主题属性），否则走 `AnimationUtils.loadAnimation` 加载具体资源；命中后行 666 `mWin.startAnimation(a)`。

**自测问题**：
- `okToAnimate()` 为 false 时，非 IME 窗口会怎样？（提示：行 671 走 `cancelAnimation()`。）
- 同一窗口连续两次 `TRANSIT_ENTER` 会加载两份动画吗？（提示：行 612 的 `mAnimationIsEntrance` 比较。）

---

## Stage 5：逐帧执行——SurfaceAnimationRunner 怎么把 leash 推到 SF

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\SurfaceAnimationRunner.java` 行 **147-230**、行 **265-290**、行 **331-360**。

**先看什么（带着问题）**：
1. `startAnimation` 的四个参数分别是什么？动画作用在谁身上？
2. `mAnimationStartDeferred` 由谁设置？它影响哪一行？
3. 每帧计算出的变换写进哪个事务？什么时候真正提交？
4. `setAnimationTransaction()` 的意义是什么？

**答案要点（读完核对）**：
1. 行 167 `startAnimation(AnimationSpec a, SurfaceControl animationLeash, Transaction t, Runnable finishCallback)`；所有变换作用于 `animationLeash`（临时父层），不改窗口自身图层。
2. 行 147 `deferStartingAnimations()` 置延迟标志，行 158 `continueStartingAnimations()` 放行；延迟期间行 216 仍把 `RunningAnimation` 放入 `mPendingAnimations`，但行 218 的 `postFrameCallback(startAnimations)` 被跳过。
3. 行 265 `startAnimationLocked` 创建 `ValueAnimator`（行 266），行 269 `overrideDurationScale(1.0f)` 防开发者选项缩放，行 270 设时长；每帧行 279 `applyTransformation(a, mFrameTransaction, currentPlayTime)` 写入 `mFrameTransaction`，行 284 `scheduleApplyTransaction()`。
4. 行 346 `scheduleApplyTransaction` 用 `CALLBACK_TRAVERSAL` 注册一次（`mApplyScheduled` 去重）；行 354 `applyTransaction` 里行 355 `setAnimationTransaction()`（让 SF/FrameTimeline 识别动画事务）、行 356 绑 `vsyncId`、行 357 `apply()`。

**自测问题**：
- 一帧内多个动画同时更新，会 `apply()` 几次？（提示：`mApplyScheduled`。）
- 为什么动画事务不并进 `WindowAnimator` 的全局事务？（提示：布局快照要原子，leash 动画高频独立。）

---

## Stage 6：动手验证——把类名和运行时输出对上号

**打开**：无需新文件，用 `adb` 观察 Stage 1-5 的落点。

**先看什么（带着问题）**：`dumpsys window animations` 里的 leash 对应哪个字段？如何证明动画由 system_server 驱动？动画条目消失但画面仍旧卡顿，应该转去看哪一层？

**答案要点（读完核对）**：
```bash
adb shell dumpsys window animations                 # 运行中的动画与 leash
adb shell dumpsys window policy                     # 转场资源与策略
adb shell wm logging enable WM_DEBUG_APP_TRANSITIONS
adb logcat -d | grep -i "GOOD TO GO"               # 对应 AppTransitionController 行 191
adb shell dumpsys SurfaceFlinger --timestats        # 判断是否 SF 侧合成瓶颈
```
- 能看到动画条目，说明已经越过行 184-187 的就绪门禁。
- 只有 `AppTransitionReady` 没有 `GOOD TO GO`，回到 Stage 3 检查 opening/changing 集合。
- `timestats` 显示合成超时，则不是 WMS 动画逻辑问题，转 SF 专题。

**自测问题**：动画「逻辑上播完了但屏幕没动」，最该先看哪一层？（提示：事务是否 `apply`、SF 是否合成。）`dumpsys window animations` 为空但 `dumpsys SurfaceFlinger --timestats` 正常，能否断言 WMS 动画链路没问题？（提示：只能说明没有运行中的 leash，不能排除 App 自身绘制问题。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **WindowAnimator 不 `apply()` 事务**：行 222 是 `mergeToGlobalTransaction`，行 223 才 `closeSurfaceTransaction`。看到 `mTransaction` 就以为它自己提交，是常见误读。
2. **两条 Choreographer 注册**：`WindowAnimator` 用 `postFrameCallback`（行 302），`SurfaceAnimationRunner` 用 `CALLBACK_TRAVERSAL`（行 346），互不替代。
3. **AppTransition 每屏一份**：行 164 持有 `mDisplayContent`；不要把 `AppTransition` 当全局单例，否则多屏逻辑必错。
4. **两套转场框架并存**：本基线 `AppTransitionController` 里既有传统 `applyAnimations(WindowContainer...)`（行 834），也有面向 ShellTransitions 的重载（行 1012）。读之前先确认自己跟的是哪条。
5. **`prepareSurfaceLocked` ≠ `applyAnimationLocked`**：前者每帧把 alpha/矩阵写事务（行 447 起），后者只在转场时加载 `Animation` 对象（行 611 起），别混为一条链。
6. **本基线厂商定制**：`WindowAnimator` 帧回调里有 MTK 风格 `wmAnimate` systrace（行 103-113 区间，`/// M:` 注释），只影响 trace，不改语义；社区文章没有这段，行号会对不上。
7. **BLAST 同步路径并存**：`WindowStateAnimator` 行 443 `isInBlastSync()` 与行 254 `merge(postDrawTransaction)` 表明首帧绘制走 BLAST 同步；分析动画掉帧时要把这条路径算进去。
8. **`goodToGo` 不是布尔**：返回 layout-redo 位图（行 367 起），拿它当 true/false 会看不懂调用方。

---

## 通关标准

- 能用自己的话讲出主链：**AppTransition 记录意图 → AppTransitionController 三个就绪判定 → applyAnimations 建 leash → SurfaceAnimationRunner 逐帧写事务 → WindowAnimator 每帧推进并合并提交 → SF 合成**。
- 能在源码里指出关键分支：就绪门禁（行 184-187）、延迟启动（行 282/299）、同向动画复用（行 612）、`okToAnimate` 门控（行 629）、事务合并（行 222/223）。
- 能回答全部自测问题，尤其是「为什么 WindowAnimator 不直接 apply」和「defer/continue 的意义」。
- 能完成 Stage 6 的命令验证，并解释 `GOOD TO GO` 日志对应哪一行。

---

## 回到专题

读完回到 [`窗口动画与转场机制.md`](../05_animation/窗口动画与转场机制.md)：

- 第 1.4 节「动画五角色」——用 Stage 1-4 的实际代码核对五个类的分工。
- 第 2.1-2.6 节——逐段对照本文 Stage 1-5；专题 2.2 给的 `WindowStateAnimator` 关键字段行号（92/102/104-106）本文已逐项复核一致。
- 第 3.1 节时序图——核对「两处异步」：就绪判定与逐帧提交。
- 第 4 章 Q1-Q10——重点用 Q3（一帧做什么）、Q5（就绪判定）、Q6（逐帧 runner）、Q7（事务关系）自测。
- 第 6 章「边界说明」——确认 ShellTransition、BLAST Sync、Choreographer 的边界。
- 第 8.3 节「版本差异」——解释本文卡点 4/6/7 的来源。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
