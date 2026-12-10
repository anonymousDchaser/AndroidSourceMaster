# Demo 01：全局窗口水印（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/` 窗口层级与叠加层
> 协作专题：`sf/demos/01_watermark/全局水印完整Demo.md`（SurfaceFlinger 侧图层方案）
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`services/core/java/com/android/server/wm/WindowManagerService.java`、`.../wm/DisplayContent.java`、`.../wm/WindowState.java`、`.../wm/DisplayPolicy.java`、`.../wm/InputMonitor.java`、`.../policy/WindowManagerPolicy.java`、`.../wm/Watermark.java`、`core/java/android/view/WindowManager.java`
> 一句话摘要：WMS 侧做水印有三条路——**独立系统窗口**（走 `addWindow` 与输入通道）、**Display Overlays 表面**（`DisplayContent.mOverlayLayer`，官方 `Watermark` 走这条）、**窗口 SurfaceControl 子层**（挂在 App 表面下）；三条路的层级、输入语义、多屏行为完全不同，选错一条就会出现「挡触摸、抢焦点、旋转时消失、副屏没有」四类事故。

---

## 一、场景与需求

### 1.1 手机视角：防泄露与售后取证

用户场景有四类：内部资料预览要求「截屏、录屏都带工号与时间」；售后维修要求水印带服务网点编号，但**不能盖住按钮**；工程机泄露追责要求每台机器水印不同；演示机要求半透明、不干扰阅读。最容易被忽略的是**输入**：水印是全屏覆盖，只要它参与触摸判定，下面所有应用都会「点不动」。这不是 UI 问题，是 `InputDispatcher` 的触摸目标问题。

### 1.2 车机 / DVR 视角：不是「好看」，而是「证据链」

| 诉求 | 量化目标 | 原因 |
|---|---|---|
| DVR 录像可追溯 | 每帧含设备号 + 时间 + 随机码 | 事故定责需要证明视频来源 |
| 中控与仪表都要有 | 每个 `DisplayContent` 一份 | 多屏只做主屏等于没有 |
| 不影响驾驶操作 | 触摸穿透率 100% | 不能吃掉转向、空调点击 |
| 不抢焦点 | `mCurrentFocus` 始终是原应用 | 抢焦点会导致语音、方控失效 |
| 可一键关闭 | 属性置 false 后重启恢复 | 售后与验收必须能回退 |

车机的特殊点在于**多屏 + 安全优先级**：水印必须「永远在最上面」，又必须「永远不参与交互」，只能靠层级与输入豁免同时满足。

### 1.3 业务痛点

四类事故几乎都来自「只做了一半」：只画不设 flag → 挡触摸；只设 `FLAG_NOT_FOCUSABLE` 不设 `FLAG_NOT_TOUCHABLE` → 触摸仍命中；用 overlay 想盖状态栏 → 层号不够；只给默认屏建层 → 副屏没有。「转屏消失、截屏没有」分别由冻结层与水印是否参与合成决定，后文逐条给源码依据。

### 1.4 验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| W1 | 水印可见 | 1080p 截图中水印像素占比 | 1% - 8% |
| W2 | 触摸穿透 | 水印区域点击命中下层应用 | 100% |
| W3 | 焦点不变 | `dumpsys window` 中 `mCurrentFocus` | 加窗前后一致 |
| W4 | 层级正确 | `dumpsys SurfaceFlinger --list` | 层存在且在应用层之上 |
| W5 | 多屏覆盖 | 每块屏各一份 | 100% |
| W6 | 旋转存活 | 连续旋转 10 次 | 丢层 0 次 |
| W7 | 刷新开销 | 1 fps 动态水印 CPU | < 0.3% 单核 |
| W8 | 回退 | 属性关闭并重启 | 残留层 0 个 |

W2 与 W3 必须用「真实点击 + dumpsys」双口径验证，只看截图无法证明没吃触摸。

### 1.5 与 `sf/demos/01` 的分工（先划清边界）

| 维度 | `sf/demos/01_watermark` | 本篇 `wms/demos/01_global_watermark` |
|---|---|---|
| 改动位置 | SF 图层树 / `Watermark.java` 的 SurfaceControl | WMS 窗口体系：`addWindow`、`DisplayArea`、`InputMonitor` |
| 层级归属 | SF layer stack，直接 `setLayer` | WMS 的 `mBaseLayer` / `mOverlayLayer`，受策略约束 |
| 输入语义 | 默认不建 InputChannel | 独立窗口必须显式设 `FLAG_NOT_TOUCHABLE` |
| 多屏 | 由 SF display 循环决定 | 由 `DisplayContent` 逐个创建 |
| 适用 | 「任何窗口之上、与窗口体系解耦」 | 「跟随窗口策略、可被系统管控」 |
| 风险 | 影响所有显示的合成 | 可能影响焦点与输入 |

一句话：**SF 篇解决「画在哪一层」，本篇解决「以什么身份参与窗口管理」**。官方 `Watermark` 类在 `com.android.server.wm` 包内，但它用 `DisplayContent.makeOverlay()`，本质是「WMS 代管的 SF 表面」，属于两篇交界；本篇作为路径二讲清，SF 篇不重复。

### 1.6 一句话结论

**水印的难点不是画字，而是「让它在最上层、又不参与任何窗口语义」**；凡需要「点击穿透 + 焦点不变 + 多屏各一份」的需求，优先选 Display Overlays，而不是 `addView`。

---

## 二、AOSP 原生实现全景

### 2.1 三条路径总览

```mermaid
graph TD
    SRC["水印内容来源"] --> P1["路径一 独立系统窗口"]
    SRC --> P2["路径二 Display Overlays 表面"]
    SRC --> P3["路径三 窗口 SurfaceControl 子层"]
    P1 --> A1["Session addWindow"]
    A1 --> A2["WMS addWindow 权限校验"]
    A2 --> A3["WindowState 计算 mBaseLayer"]
    A3 --> A4["InputMonitor 生成 InputWindowHandle"]
    P2 --> B1["DisplayContent makeOverlay"]
    B1 --> B2["mOverlayLayer 层号 Integer MAX"]
    B2 --> B3["InputMonitor setTrustedOverlayInputInfo"]
    P3 --> C1["取 WindowState 的 SurfaceControl"]
    C1 --> C2["setParent 挂为子层"]
    C2 --> C3["随宿主窗口裁剪与销毁"]
    A4 --> D["SurfaceFlinger 合成"]
    B3 --> D
    C3 --> D
```

三条路的差别不在「能不能画出来」，而在**谁拥有这个 Surface、谁决定它的层级、谁为它生成输入窗口句柄**。

### 2.2 端到端时序（以路径一为例）

```mermaid
sequenceDiagram
    participant APP as 水印应用
    participant SES as Session
    participant WMS as WindowManagerService
    participant DP as DisplayPolicy
    participant WS as WindowState
    participant IM as InputMonitor
    participant SF as SurfaceFlinger

    APP->>SES: addView 传入 LayoutParams
    SES->>WMS: addWindow
    WMS->>WMS: checkAddPermission 校验类型与权限
    WMS->>DP: adjustWindowParamsLw 修正 flags
    DP-->>WMS: SYSTEM_OVERLAY 强制不可焦点不可触摸
    WMS->>WS: 创建 WindowState 计算 mBaseLayer
    WS->>WS: assignLayer 设置 SurfaceControl 层号
    WMS->>IM: setInputFocusLw 与 updateInputWindowsLw
    IM->>IM: 生成 InputWindowHandle 与 touchableRegion
    WS->>SF: Transaction 提交层级与位置
    SF-->>APP: 首帧上屏
```

关键顺序：**先有权限结论，再有 flags 修正，最后才计算层号**。所以「水印为什么抢焦点」要从 `adjustWindowParamsLw` 与 `canReceiveKeys` 找，而不是从层号找。

### 2.3 源码点 1：类型与权限决定「你是谁」

`TYPE_SYSTEM_OVERLAY` 与 `TYPE_APPLICATION_OVERLAY` 都能全屏覆盖，但权限模型完全不同：

```java
// frameworks/base/services/core/java/com/android/server/policy/PhoneWindowManager.java 行 2565-2610
        final int callingUid = Binder.getCallingUid();
        // system processes will be automatically granted privilege to draw
        if (UserHandle.getAppId(callingUid) == Process.SYSTEM_UID) {
            return ADD_OKAY;
        }

        ApplicationInfo appInfo;
        try { appInfo = mPackageManager.getApplicationInfoAsUser(packageName, 0,
                UserHandle.getUserId(callingUid)); }
        catch (PackageManager.NameNotFoundException e) { appInfo = null; }

        if (appInfo == null || (type != TYPE_APPLICATION_OVERLAY && appInfo.targetSdkVersion >= O)) {
            // targetSdk 大于等于 O 且非 APPLICATION_OVERLAY 的 alert 窗口必须持签名权限
            return (mContext.checkCallingOrSelfPermission(INTERNAL_SYSTEM_WINDOW)
                    == PERMISSION_GRANTED) ? ADD_OKAY : ADD_PERMISSION_DENIED;
        }

        if (mContext.checkCallingOrSelfPermission(SYSTEM_APPLICATION_OVERLAY)
                == PERMISSION_GRANTED) {
            return ADD_OKAY;
        }

        final int mode = mAppOpsManager.noteOpNoThrow(outAppOp[0], callingUid, packageName,
                null /* featureId */, "check-add");
```

这段是 A13 的「类型闸门」：`SYSTEM_UID` 直接放行；targetSdk ≥ O 且**不是** `TYPE_APPLICATION_OVERLAY` 的 alert 窗口，一律要求 `INTERNAL_SYSTEM_WINDOW` 签名权限；即使是 overlay，还要过 `SYSTEM_APPLICATION_OVERLAY` 或 `SYSTEM_ALERT_WINDOW` 的 AppOps。结论：**第三方只能用 `TYPE_APPLICATION_OVERLAY`**。

类型常量本身在 `WindowManager.java`：

| 常量 | 值 | 行号 | 备注 |
|---|---|---|---|
| `FIRST_SYSTEM_WINDOW` | 2000 | `core/java/android/view/WindowManager.java` 行 1284 | 系统窗口起始值 |
| `TYPE_SYSTEM_OVERLAY` | 2006 | 行 1344 | 已对第三方废弃 |
| `TYPE_DOCK_DIVIDER` | 2034 | 行 1535 | Shell 分屏分隔条 |
| `TYPE_APPLICATION_OVERLAY` | 2038 | 行 1574 | 第三方唯一合法覆盖类型 |

`WMS.addWindow`（`WindowManagerService.java` 行 1480）在真正建窗口前调用 `mPolicy.checkAddPermission`（行 1488）。它发生在 `synchronized (mGlobalLock)` 之前，只依赖调用方身份与包信息；因此**白名单放行必须加在行 1488 之后、建 `WindowState` 之前**，否则会绕过 AppOps 审计。

### 2.4 源码点 2：层号不是「想设多少就多少」

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 1194-1216
        if (mAttrs.type >= FIRST_SUB_WINDOW && mAttrs.type <= LAST_SUB_WINDOW) {
            // The multiplier here is to reserve space for multiple
            // windows in the same type layer.
            mBaseLayer = mPolicy.getWindowLayerLw(parentWindow)
                    * TYPE_LAYER_MULTIPLIER + TYPE_LAYER_OFFSET;
            mSubLayer = mPolicy.getSubWindowLayerFromTypeLw(a.type);
            mIsChildWindow = true;

            mLayoutAttached = mAttrs.type !=
                    WindowManager.LayoutParams.TYPE_APPLICATION_ATTACHED_DIALOG;
            mIsImWindow = parentWindow.mAttrs.type == TYPE_INPUT_METHOD
                    || parentWindow.mAttrs.type == TYPE_INPUT_METHOD_DIALOG;
            mIsWallpaper = parentWindow.mAttrs.type == TYPE_WALLPAPER;
        } else {
            // The multiplier here is to reserve space for multiple
            // windows in the same type layer.
            mBaseLayer = mPolicy.getWindowLayerLw(this)
                    * TYPE_LAYER_MULTIPLIER + TYPE_LAYER_OFFSET;
            mSubLayer = 0;
            mIsChildWindow = false;
            mLayoutAttached = false;
            mIsImWindow = mAttrs.type == TYPE_INPUT_METHOD
                    || mAttrs.type == TYPE_INPUT_METHOD_DIALOG;
            mIsWallpaper = mAttrs.type == TYPE_WALLPAPER;
        }
```

`TYPE_LAYER_MULTIPLIER = 10000`（`WindowManagerPolicyConstants.java` 行 219），`TYPE_LAYER_OFFSET = 1000`（行 225），所以「层索引 11」的真实层号是 `11*10000+1000 = 111000`。乘数留给同类型多窗口内部排序，偏移留给子窗口插空。

层索引由策略表决定：

```java
// frameworks/base/services/core/java/com/android/server/policy/WindowManagerPolicy.java 行 506-538
        if (type >= FIRST_APPLICATION_WINDOW && type <= LAST_APPLICATION_WINDOW) {
            return APPLICATION_LAYER;
        }

        switch (type) {
            case TYPE_WALLPAPER:
                // wallpaper is at the bottom, though the window manager may move it.
                return  1;
            case TYPE_PRESENTATION:
            case TYPE_PRIVATE_PRESENTATION:
            case TYPE_DOCK_DIVIDER:
            case TYPE_QS_DIALOG:
            case TYPE_PHONE:
                return  3;
            case TYPE_SEARCH_BAR:
                return  4;
            case TYPE_INPUT_CONSUMER:
                return  5;
            case TYPE_SYSTEM_DIALOG:
                return  6;
            case TYPE_TOAST:
                // toasts and the plugged-in battery thing
                return  7;
            case TYPE_PRIORITY_PHONE:
                // SIM errors and unlock.  Not sure if this really should be in a high layer.
                return  8;
            case TYPE_SYSTEM_ALERT:
                // like the ANR / app crashed dialogs
                return  canAddInternalSystemWindow ? 12 : 9;
            case TYPE_APPLICATION_OVERLAY:
                return  11;
```

| 类型 | 层索引 | `mBaseLayer` | 能否盖住状态栏 |
|---|---|---|---|
| `TYPE_APPLICATION_OVERLAY` | 11 | 111000 | 否 |
| `TYPE_STATUS_BAR` | 15 | 151000 | 自身 |
| `TYPE_NOTIFICATION_SHADE` | 17 | 171000 | 是 |
| `TYPE_SYSTEM_OVERLAY`（内部） | 23 | 231000 | 是 |
| `TYPE_SECURE_SYSTEM_OVERLAY` | 33 | 331000 | 是 |

**「水印窗口盖不住状态栏」的源码级原因就在这里**：overlay 只有 11，SystemUI 状态栏是 15。

### 2.5 源码点 3：DisplayArea 树与真正的 Display Overlays

A13 的层级是 `DisplayArea` 树，由 `DisplayAreaPolicy.configureTrustedHierarchyBuilder`（`DisplayAreaPolicy.java` 行 118-160）按 feature 构建：`WindowedMagnification` 用 `upTo(TYPE_ACCESSIBILITY_MAGNIFICATION_OVERLAY)` 包住大多数类型；默认屏额外加 `HideDisplayCutout` 与 `OneHanded`；`FullscreenMagnification` 排除 IME 与导航栏；`ImePlaceholder` 只包 IME。水印类型不属于任何 feature，落到默认 `DisplayArea`，**层号只由 `mBaseLayer` 决定**。

**A13 没有名为「Display Overlays」的 DisplayArea**。真正叫这个名字的是 display 级 SurfaceControl：

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java 行 1175-1188
        if (mOverlayLayer == null) {
            mOverlayLayer = b.setName("Display Overlays").setParent(mSurfaceControl).build();
        } else {
            transaction.reparent(mOverlayLayer, mSurfaceControl);
        }

        transaction
                .setLayer(mSurfaceControl, 0)
                .setLayerStack(mSurfaceControl, mDisplayId)
                .show(mSurfaceControl)
                .setLayer(mOverlayLayer, Integer.MAX_VALUE)
                .show(mOverlayLayer);
    }
```

`mOverlayLayer` 被设成 `Integer.MAX_VALUE`，是显示级窗口树之外的最高层。所有 overlay 都通过 `makeOverlay()`（行 5072-5073：`return mWmService.makeSurfaceBuilder(mSession).setParent(getOverlayLayer());`）挂成它的子层。所以路径二准确说是「**挂到 DisplayContent 的 overlay SurfaceControl**」，不是「新建 DisplayArea 挂到 Display Overlays」。

### 2.6 源码点 4：输入豁免——水印为什么不能吃触摸

`DisplayPolicy.adjustWindowParamsLw`（行 916-925）对 `TYPE_SYSTEM_OVERLAY` / `TYPE_SECURE_SYSTEM_OVERLAY` 强制 `attrs.flags |= FLAG_NOT_FOCUSABLE | FLAG_NOT_TOUCHABLE`，并清掉 `FLAG_WATCH_OUTSIDE_TOUCH`。这段**不覆盖 `TYPE_APPLICATION_OVERLAY`**：第三方 overlay 忘了设 flag，系统不会补，它会真的吃触摸。

焦点门槛在 `WindowState.canReceiveKeys`（行 3293-3305）：要求可见、`FLAG_NOT_FOCUSABLE` 未设、宿主 Activity 可获焦、且 `canReceiveTouchInput`（行 3320）。水印只要设了 `FLAG_NOT_FOCUSABLE`，flag 条件即为 false，整个表达式不成立。但 `TYPE_APPLICATION_OVERLAY` 本身**不禁止**获焦——不设 flag 时 `mFindFocusedWindow`（`DisplayContent.java` 行 737）会把它选成 `mCurrentFocus`，所以「不抢焦点」靠 flag 纪律，不是类型免疫。

路径二靠另一套机制：

```java
// frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java 行 687-699
    static void setTrustedOverlayInputInfo(SurfaceControl sc, SurfaceControl.Transaction t,
            int displayId, String name) {
        final InputWindowHandleWrapper inputWindowHandle = new InputWindowHandleWrapper(
                new InputWindowHandle(null /* inputApplicationHandle */, displayId));
        inputWindowHandle.setName(name);
        inputWindowHandle.setLayoutParamsType(TYPE_SECURE_SYSTEM_OVERLAY);
        inputWindowHandle.setTrustedOverlay(true);
        populateOverlayInputInfo(inputWindowHandle);
        setInputWindowInfoIfNeeded(t, sc, inputWindowHandle);
    }
```

类型伪装成 `TYPE_SECURE_SYSTEM_OVERLAY`、`trustedOverlay` 置真、并调 `populateOverlayInputInfo` 清空触摸区与 token。`trustedOverlay` 让水印不参与「遮挡判定」（`isTrustedOverlay`，行 697 起），否则输入系统会认为它挡住了下层应用。

### 2.7 源码点 5：官方 `Watermark` 走的是哪条路

`WindowManagerService.createWatermark()`（行 6363-6385）读 `/system/etc/setup.conf`，按 `%` 切分，然后 `getDefaultDisplayContentLocked()` 取默认屏、`new Watermark(displayContent, displayContent.mRealDisplayMetrics, toks, mTransaction)`（行 6380）。三个事实决定定制方案：

1. 只在 `onInitReady()` 调一次（行 1434），运行期改配置必须重启。
2. 只取默认屏（行 6380），副屏没有，TODO 就在行 6378。
3. `Watermark` 内部用 `dc.makeOverlay()`（`Watermark.java` 行 115）、`setLayer(ctrl, WATERMARK_LAYER)`（行 121）、`setTrustedOverlayInputInfo`（行 125），就是路径二。

`WATERMARK_LAYER = TYPE_LAYER_MULTIPLIER * 100 = 1,000,000`（`WindowManagerPolicyConstants.java` 行 244），高于所有窗口（最高 `TYPE_POINTER` 索引 35 → 351000）。

### 2.8 为什么会被冻结层盖住

`WINDOW_FREEZE_LAYER = TYPE_LAYER_MULTIPLIER * 200 = 2,000,000`（同文件行 246）。真正用于转屏截图的是 `ScreenRotationAnimation.java` 行 224 的 `t.setLayer(mScreenshotLayer, SCREEN_FREEZE_LAYER_BASE)`，而 `SCREEN_FREEZE_LAYER_BASE = WINDOW_FREEZE_LAYER + TYPE_LAYER_MULTIPLIER = 2,010,000`（行 252）。1,000,000 < 2,010,000，所以**转屏动画期间水印会被截图冻结层覆盖**，动画结束才恢复。这是设计目标：冻结层负责「定格画面、避免撕裂」。

> 本基线 `services/core` 与 `libs/WindowManager` 中未检索到 `WINDOW_FREEZE_LAYER` 的直接使用点，只有常量定义；实际生效的是 `SCREEN_FREEZE_LAYER_BASE`。SF 侧是否另有引用未核实，本文不臆测。

---

## 三、原生能力边界

### 3.1 能做到的

- 任意进程都能用 `TYPE_APPLICATION_OVERLAY` 画全屏内容，只要拿到 `SYSTEM_ALERT_WINDOW`（`PhoneWindowManager.java` 行 2517 起）。
- 系统签名应用可用 `TYPE_SYSTEM_OVERLAY`，系统自动补 `FLAG_NOT_FOCUSABLE | FLAG_NOT_TOUCHABLE`（`DisplayPolicy.java` 行 918-923）。
- system_server 内部可用 `DisplayContent.makeOverlay()` 在显示级最高层画内容，并用 `setTrustedOverlayInputInfo` 完全退出输入体系（`InputMonitor.java` 行 687）。
- 可逐屏创建：`DisplayContent` 是 per-display 对象，官方只是没做。

### 3.2 做不到的

- **纯 App 方案盖不住状态栏/导航栏**：层号 11 < 15。
- **纯 App 方案无法保证「永不获焦」**：系统不替 overlay 补 flag。
- **纯 App 方案无法画出「截屏也带」的 secure 水印**：`FLAG_SECURE` 会让截屏整块黑；要截图带水印，水印必须参与合成。
- **官方 `Watermark` 不支持多屏**（行 6378 TODO）与运行期改文字（行 1434 只调用一次）。

### 3.3 为什么边界在这里

WMS 的层级是「策略表 + 类型」的封闭映射：`getWindowLayerFromTypeLw`（`WindowManagerPolicy.java` 行 500-600）没有「按包名提权」的分支，只有 `canAddInternalSystemWindow` 一个布尔。所以任何「某个应用特殊」的需求，最终都要落到「换类型」或「改策略表」二选一。输入侧同理：`canReceiveKeys` 只认 flag 与可见性，不认业务语义。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：水印载体

| 方案 | 做法 | 优点 | 缺点 | 结论 |
|---|---|---|---|---|
| A `TYPE_APPLICATION_OVERLAY` | App 内 `addView` 全屏 | 不改 framework | 需用户授权、层号低、易吃触摸 | 适合售后/演示 |
| B `TYPE_SYSTEM_OVERLAY` | 系统 App 加窗 | 自动补 flag、层号 23 | 需签名权限，仍低于 33 | 适合预装 App |
| C Display Overlay | `makeOverlay` + `WATERMARK_LAYER` | 层最高、输入豁免、随显示 | 改 system_server、需重启 | **车机/DVR 首选** |
| D 窗口子层 | 挂到宿主 SurfaceControl | 跟随窗口裁剪 | 宿主销毁即消失 | 不推荐 |

### 4.2 方案对比二：内容刷新

静态文字开机读一次 `/system/etc/setup.conf`，开销接近 0；定时刷新用 `Handler.postDelayed` + BLAST 重绘，1 fps 即可；逐帧刷新（Choreographer）没有必要。DVR 溯源只需秒级时间戳，**选 1 fps 定时刷新**，也避免与录像编码争 CPU。

### 4.3 选定架构

```mermaid
graph TD
    PROP["属性 persist.sys.wms.demo.watermark"] --> CTL["DemoWatermarks 控制器"]
    CTL --> LOOP["遍历 RootWindowContainer 的 DisplayContent"]
    LOOP --> OVL["每个屏 makeOverlay"]
    OVL --> LAYER["setLayer WATERMARK_LAYER"]
    LAYER --> INPUT["setTrustedOverlayInputInfo"]
    INPUT --> BQ["BLASTBufferQueue 绘制"]
    BQ --> TICK["Handler 每秒重绘"]
    TICK --> BQ
    PROP --> OFF["false 时不创建 等价原生"]
```

设计原则：**不改 `onInitReady` 的厂商块，不重写 `Watermark` 类，只做并列的第二套水印**。这样 MTK 的 `mWmsExt` 初始化（`WindowManagerService.java` 行 1435-1446）完全不受影响。

### 4.4 影响面分析

| 影响面 | 变化 | 风险 |
|---|---|---|
| 层级 | 每屏新增 1 个 Surface，层号 1,000,000 | 低，低于冻结层 |
| 输入 | 新增可信叠加，不参与遮挡 | 低 |
| 内存 | 每屏 1 张全屏 buffer，1080p 约 8MB | 中，多屏需评估 |
| 合成 | 每屏多一层 | 低，1 fps |
| 厂商功能 | 不触碰 `mWmsExt` | 无 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.wms.demo.watermark` | false | 总开关，false 时完全不创建 |
| `persist.sys.wms.demo.watermark_ms` | 1000 | 重绘间隔，最小 200 |
| `persist.sys.wms.demo.watermark_text` | `DEMO` | 水印文字 |

### 5.2 方案 A：独立窗口版（不改 framework，可先落地）

```java
// 文件：packages/apps/DemoWatermark/src/com/demo/watermark/WatermarkOverlayService.java
package com.demo.watermark;

import android.app.Service;
import android.content.Intent;
import android.graphics.*;
import android.os.*;
import android.provider.Settings;
import android.view.*;

/** 独立窗口水印：全屏覆盖、永不获焦、永不吃触摸。 */
public class WatermarkOverlayService extends Service {
    private WindowManager mWm;
    private SurfaceView mView;
    private final Handler mHandler = new Handler(Looper.getMainLooper());
    private final Runnable mTick = new Runnable() {
        @Override public void run() { draw(); mHandler.postDelayed(this, 1000); }
    };

    @Override public void onCreate() {
        super.onCreate();
        mWm = getSystemService(WindowManager.class);
        if (!Settings.canDrawOverlays(this)) { stopSelf(); return; }
        WindowManager.LayoutParams lp = new WindowManager.LayoutParams(
                WindowManager.LayoutParams.MATCH_PARENT,
                WindowManager.LayoutParams.MATCH_PARENT,
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                // 行 1732 / 1791：不抢焦点、不吃触摸的根本
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                        | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
                        | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
                        | WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
                PixelFormat.TRANSLUCENT);
        lp.gravity = Gravity.TOP | Gravity.START;
        lp.setTitle("DemoWatermark");
        mView = new SurfaceView(this);
        mWm.addView(mView, lp);
        mHandler.post(mTick);
    }

    private void draw() {
        Canvas c = mView.getHolder().lockCanvas();
        if (c == null) return;
        c.drawColor(Color.TRANSPARENT, PorterDuff.Mode.CLEAR);
        Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
        p.setColor(0x60FFFFFF);
        p.setTextSize(48f);
        p.setTypeface(Typeface.DEFAULT_BOLD);
        String text = SystemProperties.get("persist.sys.wms.demo.watermark_text", "DEMO");
        for (int y = 100; y < c.getHeight(); y += 200)
            for (int x = -100; x < c.getWidth(); x += 500)
                c.drawText(text, x, y, p);
        mView.getHolder().unlockCanvasAndPost(c);
    }

    @Override public void onDestroy() {
        mHandler.removeCallbacks(mTick);
        if (mView != null) mWm.removeView(mView);
        super.onDestroy();
    }

    @Override public IBinder onBind(Intent intent) { return null; }
}
```

关键只有一行：`FLAG_NOT_FOCUSABLE | FLAG_NOT_TOUCHABLE`。少任何一个，都会在 `canReceiveKeys`（`WindowState.java` 行 3296）或触摸命中测试里出问题；`FLAG_LAYOUT_NO_LIMITS`（`WindowManager.java` 行 1825）保证挖孔区域也能画满。

### 5.3 方案 B：Display Overlay 版（车机首选）

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/DemoWatermark.java
package com.android.server.wm;

import android.graphics.*;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemProperties;
import android.util.Slog;
import android.view.Surface;
import android.view.SurfaceControl;
import android.view.WindowManagerPolicyConstants;

/** 每个 DisplayContent 一份，挂 Display Overlays，永不进入输入体系。 */
final class DemoWatermark {
    private static final String TAG = "DemoWatermark";
    private static final String NAME = "DemoWatermarkSurface";
    private final SurfaceControl mSurfaceControl;
    private final Surface mSurface;
    private final BLASTBufferQueue mQueue;
    private final Paint mPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Handler mHandler = new Handler(Looper.getMainLooper());
    private int mWidth, mHeight;

    DemoWatermark(DisplayContent dc, int width, int height, SurfaceControl.Transaction t) {
        mWidth = width;
        mHeight = height;
        mPaint.setColor(0x60FFFFFF);
        mPaint.setTextSize(40f);
        mPaint.setTypeface(Typeface.DEFAULT_BOLD);
        SurfaceControl ctrl = null;
        try {
            // 行 5072：makeOverlay 的 parent 就是 mOverlayLayer
            ctrl = dc.makeOverlay().setName(NAME).setBLASTLayer()
                    .setFormat(PixelFormat.TRANSLUCENT).setCallsite(NAME).build();
            t.setLayer(ctrl, WindowManagerPolicyConstants.WATERMARK_LAYER)
                    .setPosition(ctrl, 0, 0).show(ctrl);
            // 行 687：伪装成 SECURE_SYSTEM_OVERLAY 并标记 trusted
            InputMonitor.setTrustedOverlayInputInfo(ctrl, t, dc.getDisplayId(), NAME);
        } catch (Surface.OutOfResourcesException e) {
            Slog.e(TAG, "create overlay failed", e);
        }
        mSurfaceControl = ctrl;
        mQueue = new BLASTBufferQueue(NAME, mSurfaceControl, 1, 1, PixelFormat.RGBA_8888);
        mSurface = mQueue.createSurface();
    }

    void resize(int width, int height) {
        if (mWidth == width && mHeight == height) return;
        mWidth = width;
        mHeight = height;
        mHandler.post(this::draw);
    }

    void start() { mHandler.postDelayed(mTick, 1000); }

    void stop() {
        mHandler.removeCallbacks(mTick);
        if (mSurfaceControl != null) mSurfaceControl.release();
    }

    private final Runnable mTick = new Runnable() {
        @Override public void run() {
            draw();
            long delay = Math.max(200L,
                    SystemProperties.getLong("persist.sys.wms.demo.watermark_ms", 1000L));
            mHandler.postDelayed(this, delay);
        }
    };

    private void draw() {
        if (mWidth <= 0 || mHeight <= 0 || mSurfaceControl == null) return;
        mQueue.update(mSurfaceControl, mWidth, mHeight, PixelFormat.RGBA_8888);
        Canvas c;
        try {
            c = mSurface.lockCanvas(null);
        } catch (IllegalArgumentException | Surface.OutOfResourcesException e) {
            return;
        }
        if (c == null) return;
        c.drawColor(0, PorterDuff.Mode.CLEAR);
        String text = SystemProperties.get("persist.sys.wms.demo.watermark_text", "DEMO");
        for (int y = 80; y < mHeight; y += 180)
            for (int x = 0; x < mWidth; x += 480)
                c.drawText(text, x, y, mPaint);
        mSurface.unlockCanvasAndPost(c);
    }
}
```

先 `mQueue.update` 再 `lockCanvas`，否则首帧尺寸为 1x1，画出来是空白——与官方 `Watermark.drawIfNeeded` 的顺序一致。

### 5.4 WMS 集成补丁（默认关闭，含多屏）

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
@@ 行 642 字段区 @@
     Watermark mWatermark;
+    private final java.util.ArrayList<DemoWatermark> mDemoWatermarks = new java.util.ArrayList<>();
@@ 行 1434 onInitReady 内，保留原有 createWatermark 调用 @@
         createWatermark();
+        createDemoWatermarksIfNeeded();   // 厂商开关，默认 false
@@ 行 6363 createWatermark 之后新增方法 @@
+    private void createDemoWatermarksIfNeeded() {
+        if (!SystemProperties.getBoolean("persist.sys.wms.demo.watermark", false)) {
+            return;                        // 回退：false 时等价原生
+        }
+        for (int i = 0; i < mRoot.getChildCount(); i++) {
+            final DisplayContent dc = (DisplayContent) mRoot.getChildAt(i);
+            if (!dc.isTrusted() || dc.getDisplayId() == Display.DEFAULT_DISPLAY) {
+                continue;                  // 默认屏已有官方水印，避免叠两层
+            }
+            DemoWatermark wm = new DemoWatermark(dc,
+                    dc.mRealDisplayMetrics.widthPixels,
+                    dc.mRealDisplayMetrics.heightPixels, mTransaction);
+            mDemoWatermarks.add(wm);
+            wm.start();
+        }
+        mTransaction.apply();
+    }
```

刻意跳过默认屏：官方 `Watermark` 若已配置 `setup.conf`，默认屏会有一份，两套都建会「双层水印、透明度叠加」。若默认屏没配 `setup.conf`，去掉该跳过条件即可。

### 5.5 「不获焦、不吃触摸」的三重保障

窗口 flag 层用 `FLAG_NOT_FOCUSABLE | FLAG_NOT_TOUCHABLE`（`WindowManager.java` 行 1732 / 1791）；类型策略层由 `DisplayPolicy` 对 `TYPE_SYSTEM_OVERLAY` 强制补 flag（行 918-923）；输入句柄层用 `setTrustedOverlayInputInfo` 清空触摸区（`InputMonitor.java` 行 687-699）。路径一只能靠第一层，路径二靠第三层，路径三没有独立保障；**三层都做才算稳**。

---

## 六、集成与编译

### 6.1 方案 A

```bash
android_app {
    name: "DemoWatermark",
    srcs: ["src/**/*.java"],
    platform_apis: true,          # SystemProperties 属隐藏 API
    certificate: "platform",
    privileged: true,
}
```

Manifest 需要 `SYSTEM_ALERT_WINDOW` 与 `RECEIVE_BOOT_COMPLETED`，服务声明 `android:exported="false"`。预装到 `system/priv-app` 后仍需用户在设置授权，量产可用 `appops set com.demo.watermark SYSTEM_ALERT_WINDOW allow` 预置。

### 6.2 方案 B

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch <车机产品名>-userdebug
m framework-services -j32
adb root && adb remount
adb push out/target/product/<产品>/system/framework/services.jar /system/framework/
adb reboot
```

### 6.3 打开与回退

```bash
adb shell setprop persist.sys.wms.demo.watermark true
adb shell setprop persist.sys.wms.demo.watermark_text "DVR-CAM01"
adb reboot                        # 只在开机创建
```

---

## 七、验证方法

### 7.1 层级与存在性

```bash
adb shell dumpsys SurfaceFlinger --list | grep -i WatermarkSurface
adb shell dumpsys SurfaceFlinger --list | grep -i DemoWatermarkSurface
adb shell dumpsys window windows | grep -A 8 -i DemoWatermark
# 预期：ty=2038 或 2006；fl=NOT_FOCUSABLE NOT_TOUCHABLE
```

### 7.2 输入与焦点

```bash
adb shell dumpsys window | grep -E "mCurrentFocus|mFocusedApp"
adb shell dumpsys input | grep -i -B 2 -A 6 DemoWatermark
# 预期：touchableRegion 为空，或不出现该窗口
```

### 7.3 多屏与转屏

```bash
adb shell dumpsys display | grep -E "mDisplayId|DisplayDeviceInfo"
adb shell settings put system user_rotation 1
adb shell dumpsys SurfaceFlinger --list | grep -c DemoWatermarkSurface  # 旋转后仍为每屏 1 个
```

### 7.4 数据口径

W1 用 `adb exec-out screencap -p > s.png` 统计水印像素，合格线 1% - 8%；W2 在水印区域点击按钮，合格线 100% 响应；W3 对比 `mCurrentFocus`，必须完全一致；W5 每屏 `--list` 均有层；W6 转屏循环 10 次丢层 0 次；W7 `dumpsys cpuinfo` 中 system_server 低于 0.3%。

截图有水印是**预期**（水印参与合成），不能用「截图干净」作为通过标准；若要求「截图必须带水印」，路径二天然满足，路径一的 `FLAG_SECURE` 反而不满足。

---

## 八、排错表

| 现象 | 根因 | 对策 |
|---|---|---|
| 水印完全不见 | 属性 false，或 display 过滤把它跳过 | 确认属性；检查 `createDemoWatermarksIfNeeded` 的过滤 |
| 水印挡住所有点击 | 只设了 `FLAG_NOT_FOCUSABLE` | 两个 flag 必须同时设，行 1732 / 1791 |
| 水印抢走输入焦点 | overlay 未设 `FLAG_NOT_FOCUSABLE` | 补 flag；`canReceiveKeys` 行 3296 只认 flag |
| 盖不住状态栏 | 层号 11 < 15 | 换系统签名类型，或走路径二 |
| 转屏时水印消失 | 被 `SCREEN_FREEZE_LAYER_BASE` 覆盖 | 属预期，不要在冻结层之上硬顶 |
| 副屏没有水印 | 只调了 `getDefaultDisplayContentLocked` | 遍历 `mRoot.getChildAt`，见 5.4 |
| 文字是乱码 | `setup.conf` 是十六进制反码 | 用官方编码工具，或改属性直传明文 |
| 首帧空白 | `BLASTBufferQueue.update` 尺寸仍为 1x1 | 先 `resize` 再 `draw` |
| 双屏透明度叠加 | 默认屏同时有官方与定制两份 | 定制版跳过默认屏 |
| 开机后属性无效 | 创建只在 `onInitReady` 执行一次 | `setprop` 后必须 `reboot` |

---

## 九、风险与回退

| 风险 | 说明 | 缓解 |
|---|---|---|
| 内存 | 每屏一张全屏 buffer，4K 约 33MB | 只为仪表/中控创建 |
| 合成带宽 | 多一层全屏透明图层 | 1 fps 更新，稳态开销可忽略 |
| 遮挡安全件 | 层号过高会盖住倒车影像 | 保持 `WATERMARK_LAYER`，安全件用更高层或独立屏 |
| 误伤输入 | 漏设 flag 导致全屏点不动 | 上线前 `dumpsys input` 核对 touchableRegion |
| 厂商补丁冲突 | MTK 升级后 `onInitReady` 结构变化 | 只在 `createWatermark` 后追加，不动 `mWmsExt` |
| 回退不彻底 | 属性关了但层还在 | `stop()` 中 `release()`，下次开机不复建 |

```bash
adb shell setprop persist.sys.wms.demo.watermark false
adb reboot
adb shell dumpsys SurfaceFlinger --list | grep -c DemoWatermarkSurface   # 预期 0
```

---

## 十、延伸问答

### Q1：为什么 `TYPE_APPLICATION_OVERLAY` 盖不住状态栏？

**考点**：窗口层级是类型映射，不是任意 z-order。

**答案**：
- overlay 在 `getWindowLayerFromTypeLw` 返回 11（`WindowManagerPolicy.java` 行 537-538），`mBaseLayer = 11*10000+1000 = 111000`（`WindowState.java` 行 1212）。
- `TYPE_STATUS_BAR` 返回 15（行 545-546），层号 151000，天然更高。
- 想盖住只有三条路：`TYPE_SYSTEM_OVERLAY`（23，需 `INTERNAL_SYSTEM_WINDOW`）、`TYPE_SECURE_SYSTEM_OVERLAY`（33）、或改策略表把 11 提到 18 以上（影响所有 overlay）。
- 加分项：即使层号够高，SystemUI 仍可能通过 `hide` 或 `setAlpha` 控制可见性；「盖住」不等于「可见」。

### Q2：水印窗口为什么不能获焦？如果它想获焦会怎样？

**考点**：焦点判定条件。

**答案**：
- `WindowState.canReceiveKeys`（行 3293）要求 `FLAG_NOT_FOCUSABLE` 未设、窗口可见、宿主可获焦、可接收触摸。
- `TYPE_SYSTEM_OVERLAY` 由 `DisplayPolicy.adjustWindowParamsLw`（行 918-923）强制补两个 flag，所以系统覆盖层天生不获焦。
- `TYPE_APPLICATION_OVERLAY` 没有强制；不设 flag 且层级高于当前焦点窗口时，`mFindFocusedWindow`（`DisplayContent.java` 行 737）会把它选为 `mCurrentFocus`，导致输入法、方控、语音错乱。
- 加分项：`mCurrentFocus` 是 per-display 的（`DisplayContent.java` 行 528），多屏车机某屏被抢焦点，另一屏不一定受影响。

### Q3：路径二没有 InputChannel，为什么还要 `setTrustedOverlayInputInfo`？

**考点**：遮挡判定与可信叠加。

**答案**：
- 没有 InputChannel 只保证「收不到事件」，不保证「不被认为遮挡」。遮挡判定看 InputWindowHandle 的 touchableRegion 与 trustedOverlay。
- `setTrustedOverlayInputInfo`（`InputMonitor.java` 行 687）把类型设为 `TYPE_SECURE_SYSTEM_OVERLAY`、`setTrustedOverlay(true)`、并调 `populateOverlayInputInfo` 清空 touchableRegion 与 token。
- 结果：既不接收事件，也不让下层应用收到 `FLAG_WINDOW_IS_OBSCURED`。
- 加分项：`PRIVATE_FLAG_TRUSTED_OVERLAY`（`WindowManager.java` 行 2533）是窗口侧对应概念，Shell 的分屏 divider 就用了它（`SplitWindowManager.java` 行 127）。

### Q4：车机多屏水印，为什么推荐路径二而不是路径一？

**考点**：生命周期、输入、层级三者权衡。

**答案**：
- 路径一每屏都要一个 `WindowManager` 实例与一次 `addView`，进程被杀水印就没了。
- 路径二在 system_server 内按 `DisplayContent` 创建，随显示生命周期存活，输入豁免一次搞定。
- 层级上路径二在 `mOverlayLayer`（`Integer.MAX_VALUE`），路径一最高只有 231000。
- 代价是必须改 framework、重启生效；车机是固定形态，可接受。
- 加分项：只做「售后演示水印」时，路径一反而更合适，因为不动系统、可独立升级。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
