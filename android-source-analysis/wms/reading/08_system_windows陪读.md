# 系统窗口、壁纸与窗口策略 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/08_system_windows/系统窗口壁纸与窗口策略.md`](../08_system_windows/系统窗口壁纸与窗口策略.md)（策略接口、权限模型、层级演算在专题里；本文给读码路线与核对脚本）
> **前置知识**：知道 `WindowManager.LayoutParams.type` 决定窗口类别；知道 `WindowToken` 是「同一应用/同一类窗口的令牌」；了解 `PhoneWindowManager` 是 `WindowManagerPolicy` 的手机实现。不需要读过 DisplayPolicy。
> **预计时长**：3 小时（Stage 1-2 各 30 分钟，Stage 3-4 各 40 分钟，Stage 5 约 30 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。行号均来自实际 `grep -n` / `sed`。

**关键行号速查表**：

| 落点 | 文件 | 核实行号 |
|---|---|---|
| 系统窗口起点 / 终点 | `WindowManager.java` | 1284 / 1603 |
| 状态栏 / 壁纸 / 导航栏 / 悬浮窗 | 同上 | 1292 / 1397 / 1451 / 1574 |
| 应用层常量 | `WindowManagerPolicyConstants.java` | 191 |
| 层乘数 / 偏移 / 窗口内乘数 | 同上 | 219 / 225 / 231 |
| 冻结层系列 | 同上 | 243-252 |
| 权限总入口 | `PhoneWindowManager.java` | 2517（范围检查 2526-2535） |
| WMS 调用策略 | `WindowManagerService.java` | 1480 / 1488 |
| 层级映射 | `WindowManagerPolicy.java` | 500（壁纸 511 / 状态栏 545 / 导航栏 570） |
| 实际 layer 计算 | `WindowState.java` | 1199-1200 / 1212-1213 |
| 状态栏 / 导航栏识别 | `DisplayPolicy.java` | 1144 / 1165 |
| 壁纸 Token | `WallpaperWindowToken.java` | 105 / 166 |
| 壁纸目标与可见性 | `WallpaperController.java` | 555 / 637 / 643 |

---

## Stage 1：先建坐标系——系统窗口的 type 家族

**打开**：
- `源码根目录\frameworks\base\core\java\android\view\WindowManager.java` 行 **1284-1610**；
- `源码根目录\frameworks\base\core\java\android\view\WindowManagerPolicyConstants.java` 行 **185-255**。

**先看什么（带着问题）**：
1. 系统窗口的 type 区间是多少？应用窗口、子窗口的区间呢？
2. 状态栏、壁纸、导航栏、`TYPE_APPLICATION_OVERLAY` 的 type 各是多少？
3. `APPLICATION_LAYER` 为什么是 2，而系统窗口从 2000 开始？
4. 层乘数、层偏移、同窗口多 surface 的间隔各是多少？

**答案要点（读完核对）**：
1. 行 1284 `FIRST_SYSTEM_WINDOW = 2000`，行 1603 `LAST_SYSTEM_WINDOW = 2999`。应用窗口在 1-99（行 1186 / 1222），子窗口从 1000 起（行 1230）。
2. 行 1292 `TYPE_STATUS_BAR = FIRST_SYSTEM_WINDOW`（2000）；行 1397 `TYPE_WALLPAPER = FIRST_SYSTEM_WINDOW + 13`（2013）；行 1451 `TYPE_NAVIGATION_BAR = FIRST_SYSTEM_WINDOW + 19`（2019）；行 1574 `TYPE_APPLICATION_OVERLAY = FIRST_SYSTEM_WINDOW + 38`（2038）。
3. 行 191 `APPLICATION_LAYER = 2`（`WindowManagerPolicyConstants`）——**层的比较基准是「策略层序号」，不是 type 数值**；type 数值只用来查表。
4. 行 219 `TYPE_LAYER_MULTIPLIER = 10000`，行 225 `TYPE_LAYER_OFFSET = 1000`，行 231 `WINDOW_LAYER_MULTIPLIER = 5`（同一个窗口的多个 surface 预留间隔），行 238 `LAYER_OFFSET_THUMBNAIL = 4`；行 243-252 是冻结屏/水印等特殊层。

**自测问题**：
- 为什么 `TYPE_STATUS_BAR` 与 `TYPE_NAVIGATION_BAR` 的 type 数值相差 19，但层序号只差 9？（提示：层序号是策略表，不是 type 线性映射。）
- 10000 的乘数是为谁留空间？（提示：同 type 内多窗口 + 1000 偏移。）

---

## Stage 2：权限裁决——checkAddPermission 到底查什么

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1480-1500**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\policy\PhoneWindowManager.java` 行 **2517-2600**。

**先看什么（带着问题）**：
1. WMS 自己判断权限吗？它把这件事交给谁？
2. type 不在三大区间内会返回什么？
3. 应用窗口/子窗口为什么不在这里做权限检查？
4. 普通系统窗口靠哪个权限放行？`TYPE_APPLICATION_OVERLAY` 走什么流程？

**答案要点（读完核对）**：
1. 行 1480 `addWindow(...)`；行 1486-1490 `isRoundedCornerOverlay` 计算后，行 1488 `mPolicy.checkAddPermission(attrs.type, isRoundedCornerOverlay, attrs.packageName, appOp)`；不等于 `ADD_OKAY` 立即返回。
2. 行 2526-2530：type 必须落在「应用窗口 / 子窗口 / 系统窗口」三个区间之一，否则 `ADD_INVALID_TYPE`。
3. 行 2532-2535：非系统窗口直接 `ADD_OKAY`，交给 WMS 后续的 token/布局检查。
4. 行 2537 起 `if (!isSystemAlertWindowType(type))`：`TYPE_TOAST` 只记 `OP_TOAST_WINDOW` 放行（行 2539-2545）；IME/壁纸/Presentation 等由 WMS 自己检查；其余系统窗口由行 2558-2559 用 `INTERNAL_SYSTEM_WINDOW` 权限裁决。悬浮窗（alert 类）走行 2563 之后的 `OP_SYSTEM_ALERT_WINDOW` AppOps 分支，system uid 在行 2567-2568 直接放行。

**自测问题**：
- 一个普通 App 申请 `TYPE_STATUS_BAR` 会在哪一行被拒？（提示：行 2560 附近的 `INTERNAL_SYSTEM_WINDOW` 判断。）
- 为什么 `TYPE_TOAST` 要单独处理？（提示：通知系统代发，避免 App 直接挂窗口。）

---

## Stage 3：层阶换算——从策略序号到真实 layer

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\policy\WindowManagerPolicy.java` 行 **500-618**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java` 行 **1196-1216**；
- `源码根目录\frameworks\base\core\java\android\view\WindowManagerPolicyConstants.java` 行 **219-252**。

**先看什么（带着问题）**：
1. `getWindowLayerFromTypeLw` 返回的是最终 layer 吗？
2. 应用窗口和壁纸分别返回几？
3. 最终 layer 的公式是什么？为什么要加 `TYPE_LAYER_OFFSET`？
4. 状态栏、导航栏的最终 layer 各是多少？

**答案要点（读完核对）**：
1. 行 500 是带 `roundedCornerOverlay` 的重载入口；返回的是**策略层序号**（小整数），不是最终 layer。
2. 行 507 应用窗口返回 `APPLICATION_LAYER`（2）；行 511-513 壁纸返回 1（注释：壁纸在最底，但 WMS 可能移动它）；行 545-546 状态栏返回 15；行 570 导航栏返回 24；行 587-590 拖拽层返回 30；行 618 `getMaxWindowLayer()` 返回 36。
3. 行 1199-1200（子窗口，父窗口层）与行 1212-1213（普通窗口）：`mBaseLayer = mPolicy.getWindowLayerLw(...) * TYPE_LAYER_MULTIPLIER + TYPE_LAYER_OFFSET`。**加 1000 是给同层内的多个窗口排序留空间**；只乘 10000 会丢掉这个偏移。
4. 演算：壁纸 `1×10000+1000=11000`；应用 `2×10000+1000=21000`；状态栏 `15×10000+1000=151000`；导航栏 `24×10000+1000=241000`；冻结层 `10000×200=2000000`（特殊层不走 offset）。

**自测问题**：
- 两个同 type 的顶层窗口如何决定谁在上？（提示：`mBaseLayer` 相同，按加入顺序；只有子窗口才额外看 `mSubLayer`。）
- 为什么 `getMaxWindowLayer()` 是 36 而不是 30？（提示：圆角覆盖层要盖住所有窗口。）

---

## Stage 4：状态栏与导航栏——DisplayPolicy 如何“认领”它们

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayPolicy.java` 行 **1139-1215**。

**先看什么（带着问题）**：
1. WMS 靠什么把某个窗口认成状态栏/导航栏？靠包名还是 type？
2. 认领之后除了存字段，还注册了什么？
3. `TYPE_NOTIFICATION_SHADE` 和 `TYPE_STATUS_BAR` 是什么关系？
4. Insets provider 是谁提供的？

**答案要点（读完核对）**：
1. 行 1139 `addWindowLw(WindowState win, LayoutParams attrs)`，行 1140 `switch (attrs.type)`——**只按 type 分派**，不认包名；同一个 type 后添加的会覆盖前一个引用。
2. 行 1141-1143 `TYPE_NOTIFICATION_SHADE` 记到 `mNotificationShade`；行 1144-1164 `TYPE_STATUS_BAR` 记到 `mStatusBar`，并向 `mDisplayContent` 注册 `ITYPE_STATUS_BAR`、`ITYPE_TOP_MANDATORY_GESTURES`、`ITYPE_TOP_TAPPABLE_ELEMENT` 三个 inset provider。
3. 行 1165-1167 `TYPE_NAVIGATION_BAR` 记到 `mNavigationBar`，注册 `ITYPE_NAVIGATION_BAR`、底部/左右手势 inset provider；状态栏高度参与 `getStatusBarHeight(displayFrames)`（行 1148）。
4. 这些 inset provider 决定状态栏/导航栏占用的「不可用区域」，是 `WindowInsets` 的来源；WMS 只做注册，具体 frame 由 `DisplayFrames` 计算。

**自测问题**：
- 两个窗口都声明 `TYPE_STATUS_BAR` 会怎样？（提示：后添加的覆盖 `mStatusBar`。）
- 状态栏隐藏后，谁负责把 inset 变小？（提示：inset provider 的 frame 计算，不是删窗口。）

---

## Stage 5：壁纸——为什么用 Token 管理，可见性由谁定

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WallpaperWindowToken.java` 行 **40-180**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WallpaperController.java` 行 **543-660**。

**先看什么（带着问题）**：
1. 壁纸为什么不是普通 `WindowState`，而要有 `WallpaperWindowToken`？
2. 壁纸的可见性由哪些条件决定？
3. `updateWallpaperWindows(boolean visible)` 和 `setVisibility(boolean)` 分别做什么？
4. `adjustWallpaperWindows()` 在什么时候被调用？

**答案要点（读完核对）**：
1. 行 40 `class WallpaperWindowToken extends WindowToken`——壁纸通常有多个窗口（不同屏/不同 zoom），需要按 token 统一管理可见性与动画。
2. 行 105 `boolean updateWallpaperWindows(boolean visible)`：行 106-111 若 `mVisibleRequested` 变化则 `setVisibility(visible)` 并置 `changed=true`；Shell 转场开启时还要处理固定旋转（行 113-124）；非 Shell 路径还要看 `getWallpaperTarget()` 与 Recents 动画（行 126-150 区间）。
3. 行 166 `setVisibility(boolean)`：先 `mTransitionController.collect(this)` 参与转场，再 `setVisibleRequested(visible)`；若正在转场且要隐藏，行 174-178 提前返回，等转场结束再行 180 `commitVisibility(visible)`。
4. `WallpaperController.updateWallpaperWindowsTarget(...)`（行 555）选出壁纸目标窗口；`adjustWallpaperWindows()`（行 643）是统一入口，行 637 调 `token.updateWallpaperWindows(visible)` 逐个 token 应用。

**自测问题**：
- 壁纸窗口能被 `mCurrentFocus` 选中吗？为什么？（提示：壁纸不可聚焦，焦点在应用窗口。）
- 为什么壁纸可见性要延迟到转场结束提交？（提示：避免转场中途壁纸闪断。）

---

## Stage 6：动手验证——把 type、layer、insets 对上号

**打开**：无需新文件，用 `dumpsys` 观察。

**先看什么（带着问题）**：如何在 dump 里找到状态栏/导航栏/壁纸？layer 数值和 Stage 3 的演算对得上吗？窗口存在但对应 inset 为 0，先查哪一步？

**答案要点（读完核对）**：
```bash
adb shell dumpsys window windows | grep -iE "StatusBar|NavigationBar|Wallpaper|type="
adb shell dumpsys window policy | head -80        # PhoneWindowManager / DisplayPolicy 状态
adb shell dumpsys window displays | grep -iA10 "InsetsState"
adb shell dumpsys SurfaceFlinger --list | grep -iE "StatusBar|NavigationBar|Wallpaper"
```
- `dumpsys window windows` 里每个窗口带 `ty=` / `mAttrs`，可与 Stage 1 的常量对照。
- `dumpsys window policy` 能看到旋转、按键、导航模式等策略状态；不要期望它直接列出 layer 数值。
- Insets 异常时，先确认 Stage 4 的 provider 是否注册成功（窗口是否存在、type 是否被覆盖）。

**自测问题**：`dumpsys window windows` 找不到 `NavigationBar`，可能是哪两步之一没发生？（提示：窗口没添加 / type 不是 `TYPE_NAVIGATION_BAR`。）看到状态栏 layer 是 150000 而不是 151000，最可能漏了哪一项？（提示：`TYPE_LAYER_OFFSET`。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **layer 公式必须带 `+ TYPE_LAYER_OFFSET`**：真实代码是 `getWindowLayerLw(...) * 10000 + 1000`（`WindowState` 行 1199-1200、1212-1213）。只写「层序号 × 10000」会与源码差 1000。
2. **策略返回值不是最终 layer**：`WindowManagerPolicy.getWindowLayerFromTypeLw` 返回小序号（行 500-618），最终 layer 在 `WindowState` 构造时算。
3. **权限判断在 policy，不在 WMS**：WMS 行 1488 只是委托 `mPolicy.checkAddPermission`；改权限行为要去 `PhoneWindowManager` 行 2517。
4. **系统窗口 ≠ 只有 SystemUI 能加**：`INTERNAL_SYSTEM_WINDOW` 权限才是门槛；`TYPE_TOAST`、alert 类各有旁路。
5. **状态栏/导航栏靠 type 认领**：`DisplayPolicy.addWindowLw`（行 1139）只 switch type，不校验包名；同 type 多窗口会互相覆盖引用。
6. **`TYPE_NOTIFICATION_SHADE` 与 `TYPE_STATUS_BAR` 并存**：本基线两者都在（行 1141 / 1144），NotificationShade 是更高层的容器，别只找一个。
7. **壁纸是 Token 级可见性**：`WallpaperWindowToken` 行 105/166，不是单个 `WindowState` 的 show/hide；壁纸目标由 `WallpaperController` 行 555 选。
8. **本基线特殊层**：`WINDOW_FREEZE_LAYER=2000000`、`SCREEN_FREEZE_LAYER_BASE=2010000`（`WindowManagerPolicyConstants` 行 246/252），不参与普通 type 的 10000 偏移体系。
9. **两套状态栏类型并存**：`TYPE_NOTIFICATION_SHADE`（DisplayPolicy 行 1141）与 `TYPE_STATUS_BAR`（行 1144）都在；只按旧文章找 `TYPE_STATUS_BAR`，会漏掉 NotificationShade 容器。

---

## 通关标准

- 能讲出主链：**App 声明 type → WMS.addWindow → policy.checkAddPermission → 创建 WindowState 并算 mBaseLayer → DisplayPolicy 认领状态栏/导航栏并注册 inset provider → 壁纸由 WallpaperController 选目标、Token 定可见性**。
- 能指出关键分支：type 区间（PWM 行 2526）、`INTERNAL_SYSTEM_WINDOW`（行 2560 附近）、layer 公式（WindowState 行 1212）、状态栏/导航栏 type 分支（DisplayPolicy 行 1144/1165）。
- 能算出壁纸/应用/状态栏/导航栏的 layer 并解释 1000 偏移。
- 能完成 Stage 6 的 dump 对照。

---

## 回到专题

读完回到 [`系统窗口壁纸与窗口策略.md`](../08_system_windows/系统窗口壁纸与窗口策略.md)：

- 第 1.4 节「系统窗口家族与层阶总图」——用 Stage 1/3 的数值把图补全。
- 第 2.1-2.4 节——对照 Stage 2；注意专题 2.7 的公式漏了 `+ TYPE_LAYER_OFFSET`，本文已按源码补正。
- 第 2.5 节「状态栏与导航栏识别」——对照 Stage 4 的 type 分支与 inset provider。
- 第 2.6 节「壁纸分组管理」——对照 Stage 5 的 token 可见性。
- 第 4 章 Q1/Q3/Q4/Q6/Q7——重点检验 type 区间、权限、层乘数、壁纸 token、壁纸可见性。
- 第 6 章「边界说明」——确认 policy 与 WMS 的职责分界。
- 第 8.3 节「版本差异」——对照本基线 NotificationShade 与冻结层。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
