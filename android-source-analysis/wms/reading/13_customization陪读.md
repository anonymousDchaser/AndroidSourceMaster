# WMS 深度定制实战 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/13_customization/WindowManagerService深度定制实战.md`](../13_customization/WindowManagerService深度定制实战.md)（十个职责面、Top10 案例、风险清单在专题里；本文只负责「先读哪张表、再跟哪个案例、对照哪份 demo、最后怎么落自己的补丁」）
> **前置知识**：读完 01-12 任选主链（至少知道 `addWindow`、`relayoutWindow`、`Transacton` 三件事）；会看 `dumpsys window` / `dumpsys input`；知道属性开关 `persist.sys.*` 的用途。
> **预计时长**：3.5-4 小时（Stage 1 约 50 分钟，Stage 2 约 60 分钟，Stage 3 约 45 分钟，Stage 4 约 50 分钟，Stage 5 约 30 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。行号均来自实际 `grep -n` / `sed`；demo 路径均已在 `wms/demos/` 下核实存在。

**关键行号速查表**（对应专题 2.0 的 hook 总表）：

| # | hook 点 | 文件 | 核实行号 |
|---|---|---|---|
| 1 | `addToDisplayAsUser` | `Session.java` | 211-216 |
| 2 | `addWindow` | `WindowManagerService.java` | 1480-1500 |
| 3 | `checkAddPermission` | `PhoneWindowManager.java` | 2517 |
| 4 | `relayoutWindow` | `WindowManagerService.java` | 2333 / 2344 |
| 5 | `FLAG_SECURE` 同步 | 同上 | 2459-2460 |
| 6 | `addWindowLw` | `DisplayPolicy.java` | 1139 |
| 7 | `adjustWindowParamsLw` | 同上 | 916 |
| 8 | `updateFocusedWindowLocked` | `WindowManagerService.java` | 6144-6149 |
| 9 | `updateInputWindowsLw` | `InputMonitor.java` | 324-329 |
| 10 | `handleAppTransitionReady` | `AppTransitionController.java` | 182 |
| 11 | `performDrag` | `DragDropController.java` | 97 / 138-140 |
| 12 | `setSecure` | `SurfaceControl.java` | 3391 |
| 13 | `setFrameRate` | 同上 | 3654 |
| 14 | `DisplayWindowPolicyController` | `DisplayWindowPolicyController.java` | 35 / 98 / 109 |
| 15 | `Watermark` | `Watermark.java` | 57 / 115 / 121 / 125 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant REQ as 定制需求
    participant MAP as hook 点总表
    participant WMS as WindowManagerService
    participant SES as Session
    participant DP as DisplayPolicy
    participant WMARK as Watermark
    participant SC as SurfaceControl
    participant DBG as dumpsys 验证

    REQ->>MAP: 需求归到十个职责面 查 15 个 hook 点
    MAP->>SES: 准入面 addToDisplayAsUser 行 211
    MAP->>WMS: 准入面 addWindow 行 1480 与 relayoutWindow 行 2333
    MAP->>DP: 系统栏面 addWindowLw 行 1139 与 adjustWindowParamsLw 行 916
    MAP->>WMS: 焦点输入面 updateFocusedWindowLocked 行 6144
    WMS->>WMS: checkAddPermission 锁外 行 1488
    WMS->>WMS: relayoutWindow 锁内 synchronized 行 2344
    MAP->>WMARK: 叠层面 Watermark 案例 行 57 行 115 行 121 行 125
    WMARK->>WMARK: setLayer WATERMARK_LAYER 行 121
    WMARK->>WMARK: setTrustedOverlayInputInfo 行 125
    WMS->>SC: 安全面与帧率面 setSecure 行 3391 与 setFrameRate 行 3654
    SC-->>WMS: 属性提交给 SF
    REQ->>DBG: 用 dumpsys window 与 input 与 SurfaceFlinger --list 回归
    DBG-->>REQ: 确认 flag 图层与输入
    Note over REQ: Stage 2 案例水印链 Stage 3 demo 对照 Stage 4 五步法最小补丁
```

**看图要点**：从 15 个 hook 点选收口、跟一个完整水印案例、对照 demo 与五步法补丁，最后用 dumpsys 三件套回归。

---

## Stage 1：先读 hook 点表格——把「需求面」映射到「源码行」

**打开**：先看专题第 2.0 节的 15 行总表，然后按面分组打开源码：
- 准入面：`Session.java` 行 **205-216**、`WindowManagerService.java` 行 **1480-1500**、`PhoneWindowManager.java` 行 **2517-2521**；
- 属性面：`WindowManagerService.java` 行 **2333-2345**、**2455-2462**；
- 叠层面：`Watermark.java` 行 **110-143**、`WindowManagerPolicyConstants.java` 行 **244**；
- 系统栏面：`DisplayPolicy.java` 行 **916**、**1139-1165**；
- 焦点/输入面：`WindowManagerService.java` 行 **6144-6149**、`InputMonitor.java` 行 **324-329**、**358-364**、**687**；
- 转场/拖拽面：`AppTransitionController.java` 行 **182**、`DragDropController.java` 行 **97-140**；
- 多屏/帧率/安全面：`DisplayWindowPolicyController.java` 行 **35-131**、`SurfaceControl.java` 行 **3391**、**3654**。

**先看什么（带着问题）**：
1. 这 15 个 hook 点里，哪几个是「所有窗口必经」的单一收口？哪几个只影响特定类型？
2. 准入面、属性面、叠层面分别改的是「决策条件」还是「时序」？
3. `setSecure` / `setFrameRate` 是 WMS 的决策还是 SF 的执行？边界在哪？
4. 哪些 hook 点在 `mGlobalLock` 内？哪些可以放到锁外？
5. `Watermark` 为什么是官方 demo，而不是自己从零建层？

**答案要点（读完核对）**：
1. 必经收口是 `Session.addToDisplayAsUser`（行 211）→ `WMS.addWindow`（行 1480）与 `relayoutWindow`（行 2333）；`addWindowLw`、`updateFocusedWindowLocked`、`handleAppTransitionReady` 只在特定阶段/类型触发。
2. 准入面/属性面改「决策条件」（哪些包能加、加什么 flag）；叠层面/转场面改「时序与层级」（什么时候建层、动画何时放行）。专题 1.4 的地图就是按这个分的。
3. `SurfaceControl.Transaction.setSecure`（行 3391）与 `setFrameRate`（行 3654）是 **WMS 向 SF 提交属性**，不是 WMS 自己合成；面板切频由 SF/驱动决定。
4. `addWindow` 的 `checkAddPermission`（行 1488）在锁外；`relayoutWindow` 的 `synchronized` 从行 2344 开始；`Watermark` 建层在 `onInitReady` 初始化阶段，不常在热路径。
5. `Watermark` 已实现 `makeOverlay` + `BLASTBufferQueue` + `setTrustedOverlayInputInfo`（行 115/121/125），复用它可以避免「水印层吞触摸」「层级压过系统关键层」两个大坑。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DEV as 定制开发者
    participant SES as Session
    participant WMS as WindowManagerService
    participant PWM as PhoneWindowManager
    participant DP as DisplayPolicy
    participant INP as InputMonitor
    participant WMARK as Watermark
    participant SC as SurfaceControl

    DEV->>SES: 查 addToDisplayAsUser 行 211-216
    DEV->>WMS: 查 addWindow 行 1480 与 relayoutWindow 行 2333
    DEV->>PWM: 查 checkAddPermission 行 2517
    DEV->>DP: 查 addWindowLw 行 1139 与 adjustWindowParamsLw 行 916
    DEV->>WMS: 查 updateFocusedWindowLocked 行 6144-6149
    DEV->>INP: 查 updateInputWindowsLw 行 324-329 与输入豁免行 687
    DEV->>WMARK: 查 Watermark 行 57 行 115 行 121 行 125
    DEV->>SC: 查 setSecure 行 3391 与 setFrameRate 行 3654
    SC-->>DEV: 只向 SF 提交属性 不是 WMS 合成决策
    Note over DEV: addToDisplayAsUser 与 addWindow 与 relayoutWindow 是所有窗口必经收口
    Note over DEV: checkAddPermission 行 1488 在锁外 relayoutWindow 行 2344 起持锁
```

**看图要点**：把需求面映射到具体 hook 行时，先分清必经收口与特定类型分支，再确认该点在锁内还是锁外、是决策还是提交属性。

**自测问题**：
- 一个「禁止某包分屏」的需求属于哪个面？应该先看哪两个 hook 点？
- 为什么说「找不到 hook 点就是改错了层」？

---

## Stage 2：再读一个完整案例——全局水印从入口到图层

> 选案例 1（全局窗口水印），因为它贯穿「初始化 → 建层 → 输入豁免 → 尺寸同步 → 逐帧绘制」，且官方代码就在基线里，最适合第一次跟完整链。

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1429-1436**（`onInitReady` → `createWatermark`）、行 **6363-6385**（`createWatermark`）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\Watermark.java` 行 **57-80**（构造与文字解码）、**110-131**（建层）、**134-141**（尺寸同步）、**143-150**（逐帧绘制）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\RootWindowContainer.java` 行 **1011-1012**（尺寸同步调用）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowAnimator.java` 行 **181-182**（逐帧绘制调用）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputMonitor.java` 行 **687**（输入豁免）。

**先看什么（带着问题）**：
1. 水印是什么时候创建的？为什么改配置后必须重启？
2. `makeOverlay()` 建的是普通窗口还是 overlay 图层？它为什么不进 `mWindowMap`？
3. `setLayer(..., WATERMARK_LAYER)` 的层级值是多少？为什么不能随手写 `Integer.MAX_VALUE`？
4. `setTrustedOverlayInputInfo` 缺了会怎样？
5. 屏幕尺寸变化时谁通知水印？逐帧绘制由谁驱动？

**答案要点（读完核对）**：
1. `onInitReady`（行 1429）在行 1434 调 `createWatermark()`；`createWatermark` 行 6363 只在 `mWatermark == null` 时创建（行 6364），所以配置 `/system/etc/setup.conf` 的改动要重启后重新走初始化才生效。
2. `Watermark` 构造函数行 57 起，行 115 `dc.makeOverlay()` 创建的是 **DisplayContent 的 overlay 图层**（`DisplayContent.makeOverlay()` 行 5072），不是普通 `WindowState`，因此不进入 `mWindowMap`、不参与窗口焦点/输入命中测试。
3. 行 121 `t.setLayer(ctrl, WindowManagerPolicyConstants.WATERMARK_LAYER)`；常量在 `WindowManagerPolicyConstants.java` 行 244，值为 `TYPE_LAYER_MULTIPLIER * 100`（乘数行 219 为 10000）。固定层级保证它在普通窗口之上、系统关键层之下；用 `MAX_VALUE` 会压过锁屏/状态栏等关键层。
4. 行 125 `InputMonitor.setTrustedOverlayInputInfo(ctrl, t, dc.getDisplayId(), TITLE)` 告诉输入系统「这是可信 overlay，不遮挡输入」；漏掉会让全屏水印层吃掉触摸，表现为「界面看得见但点不动」。
5. `RootWindowContainer` 行 1012 `mWmService.mWatermark.positionSurface(defaultDw, defaultDh, ...)` 在尺寸变化时更新 buffer；`WindowAnimator` 行 182 `mService.mWatermark.drawIfNeeded()` 在动画循环里按需重绘（`drawIfNeeded` 行 143 先判 `mDrawNeeded`）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant WMARK as Watermark
    participant DC as DisplayContent
    participant TX as Transaction
    participant IM as InputMonitor
    participant RWC as RootWindowContainer
    participant WA as WindowAnimator

    WMS->>WMS: onInitReady 行 1429
    WMS->>WMS: createWatermark 行 1434 与 行 6363 仅 mWatermark 为空时创建
    WMS->>WMARK: 构造 Watermark 行 57 并解码文字 行 57-80
    WMARK->>DC: makeOverlay 行 115 创建 overlay 图层
    DC-->>WMARK: 返回 ctrl 不进 mWindowMap
    WMARK->>TX: setLayer ctrl 与 WATERMARK_LAYER 行 121
    Note over WMARK: WATERMARK_LAYER 等于 TYPE_LAYER_MULTIPLIER 乘 100 行 244
    WMARK->>IM: setTrustedOverlayInputInfo 行 125
    IM-->>WMARK: 输入系统豁免 水印层不吞触摸
    RWC->>WMARK: 尺寸变化调 positionSurface 行 1011-1012
    WA->>WMARK: 动画循环调 drawIfNeeded 行 181-182
    WMARK->>WMARK: drawIfNeeded 先判 mDrawNeeded 行 143
    WMARK->>TX: 逐帧绘制提交 行 143-150
    Note over WMS: 改 setup.conf 需重启重新走 onInitReady 才生效
```

**看图要点**：水印是 DisplayContent 的 overlay 图层而不是 WindowState，初始化建层、输入豁免、尺寸同步与逐帧绘制四段缺一不可。

**自测问题**：
- 水印层为什么不能像普通窗口一样走 `addWindow`？
- 如果水印挡住了导航栏手势，应该先查哪一行？

---

## Stage 3：再对照 demo 代码——看「思路」如何变成「可编译补丁」

**打开**（全部为已核实的本地文件）：
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\01_global_watermark\全局窗口水印Demo.md`
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\02_focus_top\置顶与焦点管控Demo.md`
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\03_multitask\分屏与小窗策略Demo.md`
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\04_multidisplay\多屏异显窗口策略Demo.md`
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\05_systembar\系统栏定制Demo.md`
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\06_transition\窗口转场动画替换Demo.md`
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\07_touch_region\输入区域与触摸焦点Demo.md`
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\08_perf_refresh\窗口性能与高刷联动Demo.md`
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\09_cross_display_drag\跨屏拖拽Demo.md`
- `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\wms\demos\10_security\窗口安全与防截屏Demo.md`

**先看什么（带着问题）**：
1. demo 01 的「零代码启用」与「动态增强」两条路，分别改了哪些文件？
2. demo 里的属性开关叫什么？默认值是什么？回退路径是什么？
3. demo 的验证命令是否与专题 8.3 一致？有没有多出 `dumpsys SurfaceFlinger --list`？
4. demo 10 的安全链是否与专题 12 的 `WindowManager → WMS → SurfaceControl` 三段一致？
5. demo 的代码片段是否都能在基线源码里找到对应方法？

**答案要点（读完核对）**：
1. demo 01 方案一只改 `/system/etc/setup.conf`（零代码）；方案二新增 `DynamicWatermark.java` 并在 `WindowManagerService.createWatermark()` 末尾加 `createDemoWatermarkIfNeeded()`，**不重写 `onInitReady()`**（避开 MTK 扩展块）。
2. 开关是 `persist.sys.wms.demo.watermark`（默认 false），刷新间隔是 `persist.sys.wms.demo.watermark_ms`（默认 1000）；关掉属性并重启即可回到官方静态水印。
3. demo 01 额外用 `adb shell dumpsys SurfaceFlinger --list | grep -i WatermarkSurface` 验证图层存在；这是专题 8.3 没列但很实用的补丁验证点。
4. demo 10 的安全链与专题 12 一致：`WindowManager.java` 行 1876 → `WMS.java` 行 2459-2460 → `SurfaceControl.java` 行 3391；demo 额外强调 `Display.FLAG_SECURE` 是另一套语义。
5. 所有 demo 的 hook 都落在本文 Stage 1 的 15 个点内；若发现 demo 用了表外 API，先回源码 `grep` 确认版本，再决定是否照抄。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DEV as 定制开发者
    participant DEMO1 as demo 01
    participant SETUP as setup.conf
    participant SYS as SystemProperties
    participant WMS as WindowManagerService
    participant SF as SurfaceFlinger
    participant DEMO10 as demo 10

    DEV->>DEMO1: 对照 demo 01 两条路
    DEMO1->>SETUP: 方案一只改 /system/etc/setup.conf 零代码
    DEMO1->>WMS: 方案二 createWatermark 末尾调 createDemoWatermarkIfNeeded
    Note over DEMO1: 新增 DynamicWatermark 不重写 onInitReady 避开 MTK 扩展块
    DEMO1->>SYS: 读 persist.sys.wms.demo.watermark 默认 false
    SYS-->>DEMO1: 返回开关与刷新间隔 watermark_ms 默认 1000
    alt 开关为 false
        DEMO1-->>DEV: 回到官方静态水印
    else 开关为 true
        DEMO1->>SF: 创建动态水印图层
        SF-->>DEV: dumpsys SurfaceFlinger --list 查 WatermarkSurface
    end
    DEV->>DEMO10: 对照 demo 10 安全链
    DEMO10->>WMS: WindowManager 行 1876 到 WMS 行 2459-2460
    WMS->>SF: SurfaceControl 行 3391
    Note over DEMO10: 强调 Display.FLAG_SECURE 是另一套语义
```

**看图要点**：demo 01 有零代码与动态增强两条路且都带属性开关可回退，demo 10 的安全链与专题 12 一致并强调另一套 Display flag 语义。

**自测问题**：
- 为什么 demo 01 不直接把增强逻辑写进 `onInitReady()`？
- demo 10 若只改 `FLAG_SECURE` 常量而不走 `relayoutWindow`，会缺哪一步？

---

## Stage 4：最后写自己的补丁——五步法与最小骨架

> 目标不是写一个「大而全」的定制，而是写一个**可开关、可验证、可回退**的最小补丁。下面以「对白名单包强制防截屏」为例，走完五步。

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1500**（进锁）、**1685**（`new WindowState`）、**2459-2460**（relayout 同步 secure）；
- `源码根目录\frameworks\base\core\java\android\view\WindowManager.java` 行 **1876**（`FLAG_SECURE` 常量）；
- `源码根目录\frameworks\base\core\java\android\view\SurfaceControl.java` 行 **3391**（最终落地边界）。

**第 1 步：归类**
- 需求属于「安全面」；参考 hook 点 #5（`FLAG_SECURE` 同步，WMS 行 2459-2460）与 #12（`SurfaceControl.setSecure` 行 3391）。
- 不选 `PhoneWindowManager.checkAddPermission`：它只能拒绝，不能改 flag；也不选 `SurfaceControl`：那是 SF 边界，改不到「哪些包需要 secure」的策略。

**第 2 步：选最小注入点**
- 在 `addWindow` 进锁后、`new WindowState(...)`（行 1685）之前改 `attrs.flags`，让 `WindowState.isSecureLocked`（行 2144-2149）从第一帧就为 true。
- 运行时变化仍由 `relayoutWindow` 的 `flagChanges & FLAG_SECURE`（行 2459）兜底。

**第 3 步：写骨架（示意，需按你的分支补 import 与白名单）**
```java
// 位置：WMS.addWindow 行 1500 进锁后、行 1685 new WindowState 之前
if (SystemProperties.getBoolean("persist.sys.wms.demo.secure", false)
        && isSensitivePackage(attrs.packageName)) {
    attrs.flags |= WindowManager.LayoutParams.FLAG_SECURE;
}
```
- `SystemProperties.getBoolean`、`WindowManager.LayoutParams.FLAG_SECURE` 都是基线真实 API；`isSensitivePackage` 需你自己实现（建议签名校验 + 包名白名单，不能只信包名）。
- **不要**直接改 `WindowState.mAttrs` 之外的内部字段；**不要**绕过 `relayoutWindow` 手动调 `setSecure`，否则会和状态机脱节。

**第 4 步：加开关与日志**
- 开关：`persist.sys.wms.demo.secure`，默认 false；关闭后行为与基线完全一致。
- 日志：命中时打 `Slog.i(TAG_WM, "demo secure: " + attrs.packageName)`；不要打敏感包名全量列表。

**第 5 步：验证与回退**
```bash
adb shell setprop persist.sys.wms.demo.secure true
adb shell stop && adb shell start          # 或重启，确保 WMS 重新初始化
adb shell dumpsys window windows | grep -A 3 <你的包名>   # 看 flags 是否含 SECURE
adb shell screencap -p /sdcard/s.png                       # 目标窗口应为黑/空
adb shell setprop persist.sys.wms.demo.secure false        # 回退
```
- 同时验证三条路径：普通截屏、录屏/投屏（见 12 篇）、三指截屏；只验证一条不算通过。
- 回退后必须重新抓一次 `dumpsys window`，确认 flag 不再出现。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DEV as 定制开发者
    participant WMS as WindowManagerService
    participant SYS as SystemProperties
    participant WS as WindowState
    participant APP as App
    participant ADB as adb shell

    DEV->>DEV: 第 1 步归类到安全面 选 hook 点 5 与 12
    DEV->>WMS: 第 2 步在 addWindow 行 1500 进锁后注入 行 1685 之前
    WMS->>SYS: 读 persist.sys.wms.demo.secure 默认 false
    SYS-->>WMS: 返回开关状态
    alt 开关为 true 且 isSensitivePackage 命中
        WMS->>WMS: attrs.flags 或上 FLAG_SECURE
        WMS->>WMS: 打日志 demo secure
    else 开关为 false 或未命中
        WMS->>WMS: 保持基线 flags
    end
    WMS->>WS: 行 1685 new WindowState 从第一帧 isSecureLocked 为 true
    APP->>WMS: 运行期 relayout 改 flag
    WMS->>WMS: 行 2459 flagChanges 含 FLAG_SECURE 兜底同步
    ADB->>WMS: setprop 后 dumpsys window windows 查 flags 含 SECURE
    WMS-->>ADB: 返回窗口 flags
    ADB->>ADB: screencap 验证目标窗口为黑或空
    ADB->>SYS: setprop persist.sys.wms.demo.secure false 回退
    Note over DEV: 三条路径都要验证 普通截屏 录屏投屏 三指截屏
    Note over WMS: 不要绕过 relayoutWindow 手动调 setSecure
```

**看图要点**：最小注入点在 addWindow 进锁后与 new WindowState 之前，让 isSecureLocked 从第一帧就为真，运行期由 relayoutWindow 兜底，并带属性开关与回退验证。

**自测问题**：
- 为什么注入点选在 `new WindowState` 之前，而不是 `mToken.addWindow` 之后？
- 你的补丁如果导致「所有窗口都黑屏」，最可能是哪一步写错？（提示：白名单条件或属性默认值。）

---

## Stage 5：回归与边界——定制完成后必须回答的五个问题

**打开**：不需要新源码；对照专题第 6 章与 8.1/8.2。

**先看什么（带着问题）**：
1. 改动是否碰到 `mGlobalLock`？锁内有没有新增 I/O、Binder 回调或跨屏重计算？
2. 多屏、横竖屏、输入法、锁屏四类场景是否都回归？
3. 属性开关默认值是否为 false？关闭后是否完全回到基线？
4. 验证命令是否覆盖 `dumpsys window` / `dumpsys input` / `dumpsys SurfaceFlinger --list`？
5. 是否越过了 WMS 与 SF 的边界（试图在 WMS 里改合成/面板刷新率）？

**答案要点（读完核对）**：
1. `addWindow`（行 1500）、`relayoutWindow`（行 2344）、`performDrag`（行 109）都在全局锁内；锁内只做轻量判定，跨屏/耗时逻辑放锁外准备。
2. 四类场景是线上问题高发区：多屏（DisplayId 映射）、横竖屏（尺寸/inset）、输入法（焦点与 touchable region）、锁屏（secure/焦点）。
3. 开关默认 false 是上线前置条件；关闭后必须与基线逐项对比（窗口列表、flag、输入 handle）。
4. 三条命令分别看窗口/图层、输入、SF 图层；缺一条就可能漏掉「看得见点不动」或「图层在了但没显示」。
5. WMS 只能提交属性（`setSecure` 行 3391、`setFrameRate` 行 3654），合成与切频由 SF/驱动决定；越界改动会在下一个版本被推翻。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DEV as 定制开发者
    participant WMS as WindowManagerService
    participant ADB as adb shell
    participant SF as SurfaceFlinger

    DEV->>WMS: 检查改动是否碰到 mGlobalLock 行 1500 与 行 2344
    WMS->>WMS: 确认锁内只做轻量判定 跨屏耗时逻辑放锁外
    DEV->>WMS: 确认 addWindow 与 relayoutWindow 同步 flag 一致
    WMS->>WMS: relayoutWindow 行 2344 持锁 与 performDrag 行 109 持锁
    DEV->>DEV: 回归四类场景 多屏 横竖屏 输入法 锁屏
    DEV->>ADB: 用三条验证命令回归
    ADB->>WMS: dumpsys window 查窗口与 flag
    WMS-->>ADB: 返回窗口信息
    ADB->>WMS: dumpsys input 查输入 handle
    WMS-->>ADB: 返回输入信息
    ADB->>SF: dumpsys SurfaceFlinger --list
    SF-->>ADB: 返回 SF 图层
    DEV->>SF: 检查是否越界试图在 WMS 改合成或面板刷新率
    SF-->>DEV: 合成与切频由 SF 与驱动决定
    WMS->>SF: setSecure 行 3391 与 setFrameRate 行 3654 只提交属性
    Note over DEV: 开关默认 false 关闭后与基线逐项对比窗口列表 flag 输入 handle
```

**看图要点**：定制完成后要确认锁内无重活、addWindow 与 relayoutWindow 同步一致、四类场景都回归、开关默认 false 可回退，且不越过 WMS 与 SF 的边界。

**自测问题**：
- 为什么「水印层吞触摸」和「强制焦点不同步输入焦点」都属于同一类错误？
- 如果补丁只在 `addWindow` 生效、`relayoutWindow` 没同步，运行期改 flag 会怎样？

---

## 卡点清单（最容易看漏 / 看错的点）

1. **`DisplayWindowPolicy` 不存在**：本基线真实类是 `android.window.DisplayWindowPolicyController`（行 35），路径在 `core/java/android/window/`；专题 13 的 2.8 已注明，但很多网文仍写旧名。
2. **`Watermark` 是 overlay 不是窗口**：走 `DisplayContent.makeOverlay()`（`DisplayContent.java` 行 5072），不进 `mWindowMap`；不要试图用 `addWindow` 的方式改它。
3. **`setTrustedOverlayInputInfo` 不能漏**：`Watermark.java` 行 125，漏掉会让全屏层吃触摸。
4. **`WATERMARK_LAYER` 是固定值**：`WindowManagerPolicyConstants.java` 行 244 = `TYPE_LAYER_MULTIPLIER * 100`；不要用 `Integer.MAX_VALUE`。
5. **`setSecure` 是 SF 边界**：`SurfaceControl.java` 行 3391 之后是 Native；WMS 定制只能决定「谁 secure」，不能决定「SF 怎么合成」。
6. **`performDrag` 缺多屏**：`DragDropController.java` 行 138 明确 `TODO(multi-display)`，行 140 只取发起屏；跨屏拖拽必须自己补。
7. **demo 路径按系列走**：`wms/demos/01_global_watermark/全局窗口水印Demo.md` 等；不要按专题编号直接拼，目录名是 `01_global_watermark` 这种英文短名。
8. **行号漂移**：hook 表里 `addWindow` 行 1480、`relayoutWindow` 行 2333、`updateFocusedWindowLocked` 行 6144 与专题一致；`Watermark` 的建层块在行 110-131（专题写 113-127 为代码块范围），以方法名检索为准。

---

## 通关标准

- 能用自己的话讲出定制方法：**需求归类到十个面 → 在 hook 表找到单一收口 → 选最小注入点 → 加属性开关 → 用 dumpsys/atrace 回归 → 能回退**。
- 能在源码里指出至少 5 个 hook 点的真实行号，并说清哪些在锁内、哪些越过 WMS/SF 边界。
- 能完整复述案例 1 的五段链：`onInitReady` → `createWatermark` → `makeOverlay` → `setLayer/setTrustedOverlayInputInfo` → `positionSurface/drawIfNeeded`。
- 能对照 demo 01/10 说清「官方实现」与「增强补丁」的差异，并独立写出一个带开关的最小补丁。
- 能回答本文全部自测问题，尤其是「为什么注入点在 new WindowState 之前」与「为什么开关默认 false」。

---

## 回到专题

读完回到 [`WindowManagerService深度定制实战.md`](../13_customization/WindowManagerService深度定制实战.md)，按章节复核：

- 第 1 章 1.4「定制切入点地图」——把本文 Stage 1 的 15 个 hook 点贴回十个面。
- 第 2 章 2.0「hook 点总表」——逐行核对本文速查表；2.1-2.10 是每个面的展开。
- 第 3 章「执行流程」——用两张图复核「怎么改」与「改在哪」。
- 第 4 章「实战 Top 10」——案例 1（水印）、案例 10（防截屏）与本文 Stage 2/3 对照；其余案例按 demo 路径跳转。
- 第 6 章「边界说明」与第 8 章 8.1/8.2——把「锁内不做重活」「WMS 只提交属性」「五大坑」变成自己的检查表。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
