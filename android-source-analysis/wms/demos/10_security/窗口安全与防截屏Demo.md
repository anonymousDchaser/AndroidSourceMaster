# WMS Demo 10：窗口安全与防截屏（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/12_casting_security` ｜ 机制基础：`wms/02`、`wms/03`，以及 SurfaceFlinger 的 secure 合成
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK + 厂商车机定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`源码根目录\frameworks\base\core\java\android\view\WindowManager.java`、`Display.java`、`SurfaceControl.java`，`frameworks/base/services/core/java/com/android/server/wm/WindowState.java`、`WindowStateAnimator.java`、`WindowSurfaceController.java`、`WindowManagerService.java`、`DisplayContent.java`、`WindowContainer.java`、`RootWindowContainer.java`，以及 `frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java`、`LogicalDisplay.java`
> 一句话摘要：窗口侧的防截屏只有一条主链——**`LayoutParams.FLAG_SECURE` → `WindowState.isSecureLocked` → `WindowSurfaceController.setSecure` → `SurfaceControl.Transaction.setSecure` → SF 合成时排除 secure layer**。WMS 不抓屏、不涂黑，也不拦截 `screencap`；它只负责把“这个窗口不许被看见”翻译成 Surface 的 SECURE 位。

---

## 一、场景与需求

### 1.1 手机视角

手机上的敏感界面很具体：支付密码、银行余额、私密相册、验证码、企业 MDM 管控页。用户要求“截屏里不能出现这些内容”，应用要求“投屏/录屏时自动黑屏”，系统要求“不能因为一个 App 设了 FLAG_SECURE 就把整块屏的截图能力废掉”。这三者共同决定了：**防截屏必须是窗口级的，而不是显示级的**。

### 1.2 车机 / DVR 视角

车机的安全诉求比手机更硬：

| 场景 | 要求 | 失败后果 |
|---|---|---|
| 仪表盘 | 车速、报警、ADAS 内容不得被中控截屏/录屏 | 功能安全与法规风险 |
| 车内支付 | 支付二维码、车牌、人脸不得被副驾拍 | 隐私与资金风险 |
| DVR 预览 | 录像画面可录但不一定可被第三方截屏 | 取证链污染 |
| 后排投屏 | secure 内容只能在支持 secure 的显示上出现 | 内容泄漏或黑屏 |
| 诊断模式 | 工程屏可截屏，但用户屏不行 | 售后与调试冲突 |

车机与手机最大的区别是“**多块屏、角色固定、每块屏的截屏权限不同**”。所以本篇除了讲 `FLAG_SECURE`，还要讲清 `Display.FLAG_SECURE` 的真实语义——它**不是**“这块屏禁止截屏”，而是“这块屏有能力显示 secure 内容”。

### 1.3 三个同名不同值的 SECURE，先把概念钉死

| 常量 | 值 | 定义位置（本基线已核实） | 作用对象 | 真实语义 |
|---|---|---|---|---|
| `WindowManager.LayoutParams.FLAG_SECURE` | `0x00002000` | `WindowManager.java` 行 1876 | 窗口 | 本窗口内容禁止出现在截屏/非安全显示 |
| `Display.FLAG_SECURE` | `1 << 1`（=2） | `Display.java` 行 214 | 显示设备能力 | 该显示有安全输出，能合成 secure surface |
| `SurfaceControl.SECURE` | `0x00000080` | `SurfaceControl.java` 行 526 | Surface | Native 层 secure 标志位 |

**三个值、三个命名空间，互相不能赋值**。给 `Display` 传 `0x2000`、给 `Window` 传 `2`、给 `SurfaceControl` 传 `4` 都是错的。另有 `DisplayDeviceInfo.FLAG_SECURE` 与 `VIRTUAL_DISPLAY_FLAG_SECURE` 都是 `1 << 2`，属于显示设备/虚拟显示命名空间。本篇只讨论前两个在 WMS 侧的分工，Surface 层的 `0x80` 是它们共同的落点。

### 1.4 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 截屏仍是黑块，被当成 bug | 某窗口区域永远黑 | 这正是 `FLAG_SECURE` 的预期行为 |
| 改了 `Display.FLAG_SECURE` 没效果 | 截屏照常 | 显示级 flag 不控制截屏 |
| 应用漏设 flag | 支付页被截屏 | 只能靠系统侧包名兜底 |
| 输入法内容泄漏 | 密码框 secure，候选词不 secure | IME 的 secure 状态没跟随 |

### 1.5 可量化验收指标

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 敏感窗口截屏排除率 | 100% | 连续 100 次 `screencap`，目标区域均为黑/空 |
| 非敏感窗口误伤 | 0 | 普通窗口截屏内容完整 |
| secure 状态生效时延 | ≤ 1 帧 | 设置 flag 到 SF 收到事务 |
| IME 联动 | 100% | 密码框 secure 时候选词区域同样被排除 |
| 悬浮窗拦截 | 100% | secure 窗口在顶时，新 overlay 被拒 |
| 录屏排除 | 100% | MediaProjection 输出中 secure 区域为黑 |
| 旋转泄漏 | 0 帧 | 旋转动画逐帧检查无敏感内容 |

### 1.6 与 `sf/demos/09` 的分工（必读）

两篇都讲“防截屏”，但切的是同一条链路的不同段：

| 层面 | `sf/demos/09` | 本篇 `wms/demos/10` |
|---|---|---|
| 关注对象 | Layer 的 `eLayerSecure`、合成器、DRM | `LayoutParams`、`WindowState`、`WindowSurfaceController` |
| 回答的问题 | 为什么 secure 层没被画进截图、为什么 HWC 走了保护通道 | 哪个窗口被标成 secure、谁有权标、什么时候标 |
| 关键动作 | `captureLayers` 跳过/拒绝 secure layer、逐层合成 | `isSecureLocked` 判定、`setSecure` 下传、IME 联动 |
| 失败表现 | 黑屏、截屏 PERMISSION_DENIED、录屏黑区 | 该 secure 的没 secure、不该 secure 的误伤 |
| 排错入口 | `dumpsys SurfaceFlinger` | `dumpsys window windows` 的 `mAttrs` flags |

**接缝只有一行**：`SurfaceControl.Transaction.setSecure`。WMS 负责“决定谁是 secure”，SF 负责“secure 层怎么合成、怎么被排除”。**决定错了是 WMS 的锅，画错了是 SF 的锅。**

---

## 二、AOSP 原生实现全景

### 2.1 四层模型

```mermaid
graph TD
    APP[应用 setFlags FLAG_SECURE] --> WMS[WindowManagerService relayoutWindow]
    WMS --> WS[WindowState.isSecureLocked]
    WS --> WSC[WindowSurfaceController.setSecure]
    WSC --> TX[SurfaceControl.Transaction.setSecure]
    TX --> SF[SurfaceFlinger 合成与截屏裁决]
    DPM[DevicePolicyCache 禁截屏] --> WS
    IME[输入法窗口] --> WSC
    CAP[SystemUI 或 screencap] --> SF
```

四段职责：

1. **WMS 决策**：`isSecureLocked()` 汇总“窗口 flag”与“设备策略”，是唯一权威。
2. **WMS 下传**：`WindowSurfaceController.setSecure` 开事务、置 SECURE 位、刷新 IME。
3. **SurfaceControl 落位**：`Transaction.setSecure` 调 `nativeSetFlags`，置 `0x80`。
4. **SF 执行**：合成时识别 secure layer，截屏时排除或拒绝。**WMS 不抓屏，也不涂黑**。

### 2.2 常量的真实语义：Display.FLAG_SECURE 不是“禁止截屏”

```java
// frameworks/base/core/java/android/view/Display.java 行 182-214 节选
    /**
     * Display flag: Indicates that the display has a secure video output and
     * supports compositing secure surfaces.
     * <p>
     * If this flag is not set then the display device may not have a secure video
     * output; the user may see a blank region on the screen instead of
     * the contents of secure surfaces or protected buffers.
     * </p><p>
     * Secure surfaces are used to prevent content rendered into those surfaces
     * by applications from appearing in screenshots or from being viewed
     * on non-secure displays.
     * </p><p>
     * An application creates a window with a secure surface by specifying the
     * WindowManager.LayoutParams.FLAG_SECURE window flag.
     * </p>
     */
    public static final int FLAG_SECURE = 1 << 1;
```

这段 javadoc 说得很清楚：

- `Display.FLAG_SECURE` 描述的是**显示设备能力**：“有安全输出、能合成 secure surface”；
- 它**不表示**“这块屏禁止截屏”，也不改变任何窗口的 secure 状态；
- 真正让窗口内容不进截屏的是 `WindowManager.LayoutParams.FLAG_SECURE`（javadoc 最后一段明确指过去）；
- 如果显示没有这个 flag，secure 内容可能显示为空白——这是“显示不了”，不是“截不到”。

`LogicalDisplay.java` 行 352-353 把这个能力从 `DisplayDeviceInfo.FLAG_SECURE` 映射到 `Display.FLAG_SECURE`；而 `LocalDisplayAdapter.java` 行 652-656 只在本机显示设备上报 `secure` 时才置位。**所以物理屏有没有这个 flag，取决于 HWC/面板能力，不取决于你想不想防截屏**。

### 2.3 决策：WindowState.isSecureLocked 是唯一权威

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 2140-2150
    boolean isSecureLocked() {
        if ((mAttrs.flags & WindowManager.LayoutParams.FLAG_SECURE) != 0) {
            return true;
        }
        return !DevicePolicyCache.getInstance().isScreenCaptureAllowed(mShowUserId);
    }
```

只有两个条件，满足任一即为 secure：

1. **窗口自己带了 `FLAG_SECURE`**（`0x2000`）。这是应用能控制的部分。
2. **设备策略禁止该用户截屏**。`DevicePolicyCacheImpl.isScreenCaptureAllowed` 行 82-86 的实现是：只要用户在 `mScreenCaptureDisallowedUsers` 里，或 `USER_ALL` 被禁，就返回 false。这是 MDM/企业管控的入口，应用无法绕过。

注意 `mShowUserId`：**判定的是“这个窗口所属用户”**，不是调用者用户。多用户车机上，乘客用户的策略不会误伤车主用户。

`WindowState.java` 行 6335-6337 还有 `canScreenshotIme()`，直接返回 `!isSecureLocked()`，这是 IME 联动的源头。

### 2.4 创建期：Surface 一出生就带 SECURE 位

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowStateAnimator.java 行 303-316
        w.setHasSurface(false);
        ProtoLog.i(WM_DEBUG_ANIM, "createSurface %s: mDrawState=DRAW_PENDING", this);
        resetDrawState();
        mService.makeWindowFreezingScreenIfNeededLocked(w);
        int flags = SurfaceControl.HIDDEN;
        final WindowManager.LayoutParams attrs = w.mAttrs;

        if (w.isSecureLocked()) {
            flags |= SurfaceControl.SECURE;
        }
        if ((mWin.mAttrs.privateFlags & PRIVATE_FLAG_IS_ROUNDED_CORNERS_OVERLAY) != 0) {
            flags |= SurfaceControl.SKIP_SCREENSHOT;
        }
```

这段说明一个重要事实：**secure 不是窗口显示后再补的，而是创建 Surface 时就带上的**。`SurfaceControl.Builder` 的 flags 直接包含 `SECURE`，第一帧就是安全的，不存在“先显示一帧再变黑”的窗口期；`SKIP_SCREENSHOT` 是另一个 private flag，用于圆角 overlay，和 `SECURE` 不是一回事；窗口创建后才改 flag 走 2.5 的事务路径，不是重建 Surface。

### 2.5 变更期：relayout 检测 flagChanges

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 2450-2461
            boolean imMayMove = (flagChanges & (FLAG_ALT_FOCUSABLE_IM | FLAG_NOT_FOCUSABLE)) != 0
                    || becameVisible;
            boolean focusMayChange = win.mViewVisibility != viewVisibility
                    || ((flagChanges & FLAG_NOT_FOCUSABLE) != 0)
                    || (!win.mRelayoutCalled);

            boolean wallpaperMayMove = win.mViewVisibility != viewVisibility
                    && win.hasWallpaper();
            wallpaperMayMove |= (flagChanges & FLAG_SHOW_WALLPAPER) != 0;
            if ((flagChanges & FLAG_SECURE) != 0 && winAnimator.mSurfaceController != null) {
                winAnimator.mSurfaceController.setSecure(win.isSecureLocked());
            }
```

只有 `flagChanges` 里包含 `FLAG_SECURE` 才会下传。同一次 relayout 里同时改多个 flag 也能被捕获，因为 `flagChanges` 是异或结果；但如果 secure 状态不是由窗口 flag 变化引起（MDM 策略变了、厂商名单变了），这一行不会触发，必须显式调 `refreshSecureSurfaceState`（见 5.5）。

### 2.6 下传：setSecure 同时刷新 IME

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowSurfaceController.java 行 210-228
    void setSecure(boolean isSecure) {
        ProtoLog.i(WM_SHOW_TRANSACTIONS, "SURFACE isSecure=%b: %s", isSecure, title);
        if (mSurfaceControl == null) {
            return;
        }
        if (SHOW_LIGHT_TRANSACTIONS) Slog.i(TAG, ">>> OPEN TRANSACTION setSecureLocked");
        mService.openSurfaceTransaction();
        try {
            getGlobalTransaction().setSecure(mSurfaceControl, isSecure);
            final DisplayContent dc = mAnimator.mWin.mDisplayContent;
            if (dc != null) {
                dc.refreshImeSecureFlag(getGlobalTransaction());
            }
        } finally {
            mService.closeSurfaceTransaction("setSecure");
        }
    }
```

三个关键点：

- **`getGlobalTransaction()` 是全局事务**，不是每个窗口自己的；同一次 vsync 内多个窗口的 secure 变更会合并提交。
- **`refreshImeSecureFlag` 必须跟在一起**。`DisplayContent.java` 行 4138-4141 会根据 IME target 的 `canScreenshotIme()` 重新设置 IME 容器的 secure 位。**绕过 `setSecure` 直接改 Surface，会让密码框 secure 而候选词不 secure**。

`Transaction.setSecure` 的落点在 `SurfaceControl.java` 行 3391-3399：`nativeSetFlags(..., SECURE, SECURE)` 置位，`nativeSetFlags(..., 0, SECURE)` 清位。`Builder.setSecure` 在行 1337 做同样的事，只是发生在建层时。

### 2.7 截屏路径：WMS 不在链路上

SystemUI 截图走的是 `SurfaceControl.captureDisplay`，不是 WMS：

```java
// frameworks/base/packages/SystemUI/src/com/android/systemui/screenshot/ScreenshotController.java 行 556-568
        } else {
            final DisplayAddress.Physical physicalAddress = (DisplayAddress.Physical) address;
            final IBinder displayToken = SurfaceControl.getPhysicalDisplayToken(
                    physicalAddress.getPhysicalDisplayId());
            final SurfaceControl.DisplayCaptureArgs captureArgs =
                    new SurfaceControl.DisplayCaptureArgs.Builder(displayToken)
                            .setSourceCrop(crop)
                            .setSize(width, height)
                            .build();
            final SurfaceControl.ScreenshotHardwareBuffer screenshotBuffer =
                    SurfaceControl.captureDisplay(captureArgs);
            screenshot = screenshotBuffer == null ? null : screenshotBuffer.asBitmap();
        }
```

`SurfaceControl.captureDisplay` 在 `SurfaceControl.java` 行 2487/2498，最终进 SF。SF 的裁决在 `SurfaceFlinger.cpp` 行 7956-7965：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 7956-7965
    traverseLayers([&](Layer* layer) {
        captureResults.capturedSecureLayers =
                captureResults.capturedSecureLayers || (layer->isVisible() && layer->isSecure());
    });

    const bool useProtected = buffer->getUsage() & GRALLOC_USAGE_PROTECTED;

    // We allow the system server to take screenshots of secure layers for
    // use in situations like the Screen-rotation animation and place
    // the impetus on WindowManager to not persist them.
    if (captureResults.capturedSecureLayers && !canCaptureBlackoutContent) {
        ALOGW("[SurfaceFlinger] FB is protected: PERMISSION_DENIED");
        return ftl::yield<FenceResult>(base::unexpected(PERMISSION_DENIED)).share();
    }
```

这段是“防截屏”的最终执行者：

- **`layer->isSecure()` 来自 WMS 设置的 `0x80`**，SF 不关心窗口 flag。
- **默认行为是跳过 secure 层**，输出里那块区域是黑/空；如果调用方没有 `CAPTURE_BLACKOUT_CONTENT`，某些路径直接 `PERMISSION_DENIED`。
- **系统服务有豁免**：`hasCaptureBlackoutContentPermission`（SF 行 7482-7488）允许 `AID_GRAPHICS`、`AID_SYSTEM` 或持有 `CAPTURE_BLACKOUT_CONTENT` 的进程截 secure 层，用于旋转动画等场景；**但要求 WMS 不持久化**（注释写得很明确）。
- 直接 capture 一个 secure layer 时，SF 在行 7715-7722 也会检查 `eLayerSecure`，无权限直接拒绝。

### 2.8 显示级 secure：能力声明，不是截屏开关

| 事实 | 源码依据 | 含义 |
|---|---|---|
| 物理屏在 SF 内部被视为 secure | `SurfaceFlinger.cpp` 行 3343 | `state.isSecure = true`，可合成 secure 层 |
| `Display.FLAG_SECURE` 来自设备能力 | `LocalDisplayAdapter.java` 行 652-656 → `LogicalDisplay.java` 行 352-353 | HWC 报 secure 才有 |
| 虚拟屏 secure 需要权限 | `DisplayManagerService.java` 行 1374-1380 | 非 system uid 需 `CAPTURE_SECURE_VIDEO_OUTPUT` 或 MediaProjection token |
| MediaProjection 可自动带 secure | `MediaProjection.java` 行 104-118 | `isSecure=true` 时加 `VIRTUAL_DISPLAY_FLAG_SECURE` |

所以“仪表内容禁止被中控截屏”**不能**靠给仪表屏设 `Display.FLAG_SECURE`。正确做法是给仪表上的敏感窗口设 `LayoutParams.FLAG_SECURE`，让 SF 在截屏时排除它们；或者干脆让仪表与中控分属不同 display，中控的 `captureDisplay` 根本拿不到仪表的 layerStack。

### 2.9 addWindow 的权限校验：系统窗口不是谁都能加

`WindowManagerService.addWindow`（行 1480-1492）第一道门是 `mPolicy.checkAddPermission`，传入 `attrs.type`、`isRoundedCornerOverlay` 与包名；返回非 `ADD_OKAY` 直接拒绝，不会创建 WindowState。

`PhoneWindowManager.checkAddPermission`（行 2517-2590）的分支：

```java
// frameworks/base/services/core/java/com/android/server/policy/PhoneWindowManager.java 行 2548-2560
        if (type < FIRST_SYSTEM_WINDOW || type > LAST_SYSTEM_WINDOW) {
            // Window manager will make sure these are okay.
            return ADD_OKAY;
        }

        if (!isSystemAlertWindowType(type)) {
            switch (type) {
                case TYPE_TOAST:
                case TYPE_INPUT_METHOD:
                case TYPE_WALLPAPER:
                case TYPE_PRESENTATION:
                    // The window manager will check these.
                    return ADD_OKAY;
            }
            return (mContext.checkCallingOrSelfPermission(INTERNAL_SYSTEM_WINDOW)
                    == PERMISSION_GRANTED) ? ADD_OKAY : ADD_PERMISSION_DENIED;
        }
```

结论：

- **普通应用窗口（`FIRST_APPLICATION_WINDOW` 到 `LAST_APPLICATION_WINDOW`）不需要 `INTERNAL_SYSTEM_WINDOW`**，所以任何应用都能给自己的窗口设 `FLAG_SECURE`；
- **系统窗口类型需要 `INTERNAL_SYSTEM_WINDOW`**（signature 级），这是“谁能创建覆盖层/系统层”的门；
- **`TYPE_APPLICATION_OVERLAY` 走 `SYSTEM_ALERT_WINDOW` appop**，不是 `INTERNAL_SYSTEM_WINDOW`，所以第三方悬浮窗能加，但可以被 5.4 的策略拒绝。

### 2.10 端到端时序

```mermaid
sequenceDiagram
    participant APP as 应用
    participant WMS as WindowManagerService
    participant WS as WindowState
    participant WSC as WindowSurfaceController
    participant TX as SurfaceControl
    participant SF as SurfaceFlinger
    participant CAP as 截屏请求

    APP->>WMS: relayout 携带 FLAG_SECURE
    WMS->>WS: isSecureLocked 汇总 flag 与设备策略
    WS-->>WMS: true
    WMS->>WSC: setSecure true
    WSC->>TX: setSecure 置 SECURE 位
    WSC->>WSC: refreshImeSecureFlag
    TX->>SF: 事务提交 层带 secure
    CAP->>SF: captureDisplay 或 captureLayers
    SF->>SF: 遍历层 发现 secure
    SF-->>CAP: 跳过 secure 层或返回 PERMISSION_DENIED
```

注意第 9 步：**截屏请求根本不经过 WMS**。所以“在 WMS 里拦截截屏”这个想法从架构上就不成立；WMS 能做的是“让层变成 secure”，以及在 `addWindow` 阶段拒绝可疑的覆盖层。

---

## 三、原生能力边界

### 3.1 能做到什么

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 窗口级防截屏 | `WindowState.java` 行 2144-2149 | 应用自己设 flag |
| 设备策略禁截屏 | `DevicePolicyCacheImpl.java` 行 82-86 | MDM 按用户禁 |
| secure 状态随 relayout 更新 | `WindowManagerService.java` 行 2459-2461 | flagChanges 触发 |
| Surface 创建即 secure | `WindowStateAnimator.java` 行 314-316 | 无首帧泄漏 |
| IME 跟随 secure | `DisplayContent.java` 行 4138-4141 | 候选词一起排除 |
| 旋转动画安全截图 | `ScreenRotationAnimation.java` 行 159-169 | 系统服务豁免 + 不持久化 |

### 3.2 做不到什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 用 `Display.FLAG_SECURE` 禁止截屏 | `Display.java` 行 182-214 | 它是能力声明 |
| 在 WMS 拦截 `screencap` | 截屏走 `SurfaceControl.captureDisplay` | WMS 不在链路 |
| 防止 root/内核读 framebuffer | 边界外 | secure 只约束正常合成路径 |
| 让 secure 内容出现在非 secure 屏 | SF secure 合成规则 | 无安全输出的屏显示空白 |
| 第三方应用创建 secure 虚拟屏 | `DisplayManagerService.java` 行 1374-1380 | 需要系统权限或 MediaProjection token |

### 3.3 为什么边界在这里

Android 的安全模型是“**窗口对自己的内容负责，系统对合成路径负责**”。应用可以选择“我的窗口不给看”，但不能选择“整块屏不给截”，否则一个恶意 App 就能让用户的截屏功能失效。显示级 flag 只描述硬件能力，不描述策略，也是同一个道理：**能力是设备厂商声明的，策略是窗口所有者声明的**。

车机要突破这个边界，正确做法不是找漏洞，而是“**把敏感窗口标成 secure + 把敏感屏与普通屏隔离 + 在系统侧做包名兜底**”。

### 3.4 `LayoutParams.FLAG_SECURE` 与 `Display.FLAG_SECURE` 的实测差异

| 维度 | `LayoutParams.FLAG_SECURE` | `Display.FLAG_SECURE` |
|---|---|---|
| 值 | `0x00002000` | `1 << 1` = 2 |
| 定义 | `WindowManager.java` 行 1876 | `Display.java` 行 214 |
| 作用对象 | 单个窗口的 Surface | 显示设备 |
| 设置后发生什么 | `isSecureLocked` 为 true，Surface 带 `0x80`，截屏排除 | 仅表示该屏可合成 secure 内容；不改变任何窗口 |
| 对 `screencap` 的影响 | 目标窗口区域黑/空，或整次 capture 被拒 | 无影响 |
| 物理屏默认值 | 不适用 | 取决于 HWC 上报，`dumpsys display` 可能显示 `FLAG_SECURE` |
| 车机典型用途 | 仪表、支付、DVR 预览防拍 | 声明座舱屏支持 secure 显示，不用于防拍 |

**一句话记忆**：`LayoutParams.FLAG_SECURE` 是“别拍我”，`Display.FLAG_SECURE` 是“我能显示打了码的东西”。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：防截屏的四种做法

| 方案 | 做法 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. 应用自觉 | App 自己 `addFlags(FLAG_SECURE)` | 零系统改动，官方 API | 漏设就裸奔 | 自家支付/相册 |
| B. 包名兜底 | system_server 按包名强制 secure | 不依赖 App，可热更新 | 需要维护名单 | 车机关键应用 |
| C. 显示角色 | 按 displayId 给整屏窗口加 secure | 一次配置，整屏生效 | 可能误伤该屏普通内容 | 仪表、后排隐私屏 |
| D. DRM/Protected Path | 走 secure decoder + HWC 保护通道 | 真正防高清泄漏 | 成本高，内容需 DRM | 视频、投屏 |

**选 B + C**：B 解决“应用漏设”，C 解决“整屏角色”；D 交给 `sf/demos/09`，不在 WMS 层做。

### 4.2 方案对比二：注入点放哪

| 注入点 | 改动量 | 覆盖面 | 风险 |
|---|---|---|---|
| `WindowState.isSecureLocked` | 小 | 所有 secure 判定与创建路径 | 每次调用都读策略，需缓存 |
| `WindowManagerService.relayoutWindow` | 小 | 只覆盖 flag 变化 | 策略变化不触发 |
| `WindowStateAnimator.createSurface` | 中 | 只覆盖新建 Surface | 已建窗口不生效 |
| `WindowContainer.setCanScreenshot` | 中 | 覆盖冻结/动画路径 | 语义是反向的，易混淆 |

**选 `isSecureLocked` 作为唯一策略点**：创建、relayout、旋转、IME 都调它，一处改动全覆盖；再配 `refreshSecureSurfaceState` 解决热更新。

### 4.3 选定架构

```mermaid
graph TD
    PROP[属性 persist.sys.wms.demo.secure] --> POL[WindowSecurityPolicy]
    POL --> WS[WindowState.isSecureLocked]
    WS --> WSC[WindowSurfaceController.setSecure]
    WSC --> SF[SF 截屏排除]
    POL --> AW[WindowManagerService.addWindow]
    AW -->|拒绝| OVL[敏感屏上的应用悬浮窗]
    PROP --> REF[refreshSecureSurfaceState 热更新]
    REF --> WS
```

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| 截屏 | 更多窗口变 secure | 用户截不到需要的内容 | 名单尽量小，默认关闭 |
| 性能 | 每次 isSecureLocked 读策略 | 高频调用变慢 | 属性字符串缓存 |
| 输入法 | IME secure 跟随 | 候选词被误排除 | 只在密码类窗口开启 |
| 悬浮窗 | 新增拒绝逻辑 | 第三方悬浮窗功能受影响 | 只对 secure 屏/secure 顶层生效 |
| 升级 | 改 WMS 核心类 | OTA 冲突 | 策略集中在新类 |
| 兼容性 | 厂商包名变化 | 名单失效 | 按 UID/签名校验，不只包名 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.wms.demo.secure.enable` | 0 | 总开关，0 时与原生逐行等价 |
| `persist.sys.wms.demo.secure.packages` | 空 | 强制 secure 的包名，逗号分隔 |
| `persist.sys.wms.demo.secure.displays` | 空 | 整屏强制 secure 的 displayId，逗号分隔 |
| `persist.sys.wms.demo.secure.block_overlay` | 1 | secure 屏/secure 顶层是否拒绝应用悬浮窗 |

### 5.2 策略类 WindowSecurityPolicy

放到 `frameworks/base/services/core/java/com/android/server/wm/WindowSecurityPolicy.java`。

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/WindowSecurityPolicy.java
// 约束：isSecureLocked 会在持锁高频路径调用，这里只做内存查表，禁止 Binder 与 IO。
package com.android.server.wm;

import android.os.SystemProperties;
import android.view.WindowManager;

import java.util.Collections;
import java.util.HashSet;
import java.util.Set;

final class WindowSecurityPolicy {
    private static final String PROP_ENABLE = "persist.sys.wms.demo.secure.enable";
    private static final String PROP_PKGS = "persist.sys.wms.demo.secure.packages";
    private static final String PROP_DISPLAYS = "persist.sys.wms.demo.secure.displays";
    private static final String PROP_BLOCK_OVERLAY =
            "persist.sys.wms.demo.secure.block_overlay";

    private static String sRawKey = "";
    private static Set<String> sPkgs = Collections.emptySet();
    private static Set<Integer> sDisplays = Collections.emptySet();

    private WindowSecurityPolicy() {}

    static boolean enabled() {
        return SystemProperties.getBoolean(PROP_ENABLE, false);
    }

    /** 包名或 displayId 命中即强制 secure；按属性原文做缓存键。 */
    static boolean isCaptureForbidden(String pkg, int displayId) {
        if (!enabled()) {
            return false;
        }
        refreshIfNeeded();
        return sPkgs.contains(pkg) || sDisplays.contains(displayId);
    }

    static boolean shouldBlockOverlay(int type, DisplayContent dc) {
        if (!enabled() || type != WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                || !SystemProperties.getBoolean(PROP_BLOCK_OVERLAY, true)) {
            return false;
        }
        refreshIfNeeded();
        return dc.hasSecureWindowOnScreen() || sDisplays.contains(dc.getDisplayId());
    }

    private static void refreshIfNeeded() {
        final String key = SystemProperties.get(PROP_PKGS, "") + "|"
                + SystemProperties.get(PROP_DISPLAYS, "");
        if (key.equals(sRawKey)) {
            return;
        }
        final Set<String> pkgs = new HashSet<>();
        for (String s : SystemProperties.get(PROP_PKGS, "").split(",")) {
            if (!s.trim().isEmpty()) {
                pkgs.add(s.trim());
            }
        }
        final Set<Integer> displays = new HashSet<>();
        for (String s : SystemProperties.get(PROP_DISPLAYS, "").split(",")) {
            try {
                displays.add(Integer.parseInt(s.trim()));
            } catch (NumberFormatException ignored) {
                // 属性写错时忽略
            }
        }
        sPkgs = pkgs;
        sDisplays = displays;
        sRawKey = key;
    }
}
```

设计要点：

- **缓存键是属性原文**，属性不变时不重新 split；`isSecureLocked` 每次只做两次内存查表。
- **不做权限判断**，权限仍归 `addWindow` 的原生闸门；这里只决定“要不要 secure”。
- **包名 + displayId 双条件**，既能兜底单个应用，也能整屏保护仪表。
- **`hasSecureWindowOnScreen()` 是 `DisplayContent.java` 行 4610-4612**，判定当前屏是否有可见 secure 窗口。

### 5.3 WindowState 补丁：把策略接进唯一权威

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/WindowState.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/WindowState.java
@@ 行 2144-2149 @@
     boolean isSecureLocked() {
         if ((mAttrs.flags & WindowManager.LayoutParams.FLAG_SECURE) != 0) {
             return true;
         }
+        // 厂商定制：按包名/displayId 兜底，防止应用漏设 flag
+        final int displayId = mDisplayContent == null ? -1 : mDisplayContent.getDisplayId();
+        if (WindowSecurityPolicy.isCaptureForbidden(mAttrs.packageName, displayId)) {
+            return true;
+        }
         return !DevicePolicyCache.getInstance().isScreenCaptureAllowed(mShowUserId);
     }
```

为什么选这里：`isSecureLocked` 被 5 处调用——`WindowStateAnimator.createSurface`（创建 Surface）、`WindowManagerService.relayoutWindow`（flag 变化）、`RootWindowContainer.refreshSecureSurfaceState`（策略热更新）、`DisplayContent.hasSecureWindowOnScreen`（悬浮窗判定）、`WindowState.canScreenshotIme`（IME）。**改一处，五条路径同时生效**。

### 5.4 WindowManagerService 补丁：拒绝敏感屏上的应用悬浮窗

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
@@ 行 1508-1516 displayContent 与 hasAccess 检查之后 @@
             if (!displayContent.hasAccess(session.mUid)) {
                 ProtoLog.w(WM_ERROR,
                         "Attempted to add window to a display for which the application "
                                 + "does not have access: %d.  Aborting.",
                         displayContent.getDisplayId());
                 return WindowManagerGlobal.ADD_INVALID_DISPLAY;
             }
+            // 厂商定制：secure 屏或 secure 顶层上，拒绝普通应用悬浮窗
+            if (WindowSecurityPolicy.shouldBlockOverlay(attrs.type, displayContent)) {
+                ProtoLog.w(WM_ERROR, "Blocked overlay on secure display");
+                return WindowManagerGlobal.ADD_PERMISSION_DENIED;
+            }
 
             if (mWindowMap.containsKey(client.asBinder())) {
```

位置说明：一定要放在 `displayContent` 解析与 `hasAccess` 检查之后，此时 `displayContent` 已非空；放在 `checkAddPermission` 紧后面会编译不过。

### 5.5 热更新：属性变了，已建 Surface 也要跟着变

`SystemProperties.addChangeCallback` 在 `SystemProperties.java` 行 246；把它接到 WMS 的 handler 上：

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
// 位置：构造器末尾，mH 与 mRoot 已初始化
        SystemProperties.addChangeCallback(() -> mH.post(() -> {
            synchronized (mGlobalLock) {
                // 重新计算所有已显示窗口的 secure 位
                mRoot.refreshSecureSurfaceState();
                // 让 input/display 侧也重新评估焦点与安全状态
                mRoot.forAllDisplays(DisplayContent::reconfigureDisplayLocked);
            }
        }));
```

`RootWindowContainer.refreshSecureSurfaceState`（行 646-651）的实现是遍历所有有 Surface 的窗口，重新调 `setSecureLocked(w.isSecureLocked())`。**这是名单热更新唯一正确的入口**；只改 `relayoutWindow` 不会覆盖已显示窗口。

### 5.6 App 侧最简做法

`window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)` 保护整个 Window；`surfaceView.setSecure(true)`（`SurfaceView.java` 行 733）只保护单个 SurfaceView，同窗的标题、按钮仍可截。普通应用不能创建 secure 虚拟屏：`DisplayManagerService.createVirtualDisplay` 行 1374-1380 要求 `CAPTURE_SECURE_VIDEO_OUTPUT` 或 MediaProjection token，第三方调用会抛 `SecurityException`。

### 5.7 车机仪表保护配置

仪表 displayId 为 1 时，设置 `persist.sys.wms.demo.secure.displays=1` 让整屏窗口强制 secure，`secure.packages` 兜底支付/仪表应用，`block_overlay=1` 拒绝敏感屏上的第三方悬浮窗；效果是中控对该屏 `captureDisplay` 时 SF 排除这些层，仪表应用漏设 flag 也不会裸奔。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/wm/WindowSecurityPolicy.java` | 新增 | 包名/display 名单与缓存 |
| `.../server/wm/WindowState.java` | 修改 | `isSecureLocked` 接入策略 |
| `.../server/wm/WindowManagerService.java` | 修改 | 悬浮窗拦截 + 属性热更新 |
| `.../server/wm/RootWindowContainer.java` | 复用 | `refreshSecureSurfaceState` 已有 |

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch aosp-userdebug
m services -j16

adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot

adb shell setprop persist.sys.wms.demo.secure.enable 1
adb shell setprop persist.sys.wms.demo.secure.packages "com.vendor.payment"
adb shell setprop persist.sys.wms.demo.secure.displays "1"
```

SELinux：`persist.sys.wms.demo.secure.*` 需要给 `system_server` 的 `set_prop` 权限；user 版本 enforcing 下 `setprop` 会静默失败。用 `adb logcat -b all | grep avc | grep wms.demo` 确认。

---

## 七、验证方法

```bash
# 1 窗口 flags：mAttrs 的 fl 里应出现 FLAG_SECURE
adb shell dumpsys window windows | grep -E "Window #|mAttrs" | grep -A2 -B1 "com.vendor.payment"

# 2 显示能力：物理屏可能本来就有 FLAG_SECURE，这不代表禁止截屏
adb shell dumpsys display | grep -iE "DisplayDeviceInfo|FLAG_SECURE"

# 3 SF 层状态
adb shell dumpsys SurfaceFlinger | grep -iE "layer|secure" | head -40

# 4 截屏对比：同一界面开关属性各截一张
adb shell screencap -p /sdcard/sec_on.png
adb shell setprop persist.sys.wms.demo.secure.enable 0
adb shell screencap -p /sdcard/sec_off.png
adb pull /sdcard/sec_on.png . && adb pull /sdcard/sec_off.png .

# 5 设备策略与录屏
adb shell dumpsys device_policy | grep -i "capture"
adb shell dumpsys media_projection | grep -iE "secure|VirtualDisplay"
```

预期：

- `mAttrs` 的 `fl=` 里出现 `FLAG_SECURE`。`LayoutParams.toString` 在 `WindowManager.java` 行 4636 用 `ViewDebug.flagsToString` 打印 flag 名，所以能直接看到符号名，不用手算 `0x2000`。
- `dumpsys display` 里物理屏显示 `FLAG_SECURE` 是**正常现象**（`DisplayDeviceInfo.toString` 行 554-555），它证明的是“这块屏能显示 secure 内容”，不是“禁止截屏”。
- `screencap` 对比图中，`sec_on.png` 的目标窗口区域为黑/空，`sec_off.png` 内容完整。
- `dumpsys media_projection` 中虚拟屏若带 secure 标志，录屏才能承载 secure 层；否则 secure 区域在录屏里同样是黑。

**数据口径**：`dumpsys window` 的 `fl=` 是十六进制 + 符号名，`FLAG_SECURE` 对应 `0x2000`；`dumpsys display` 的 `FLAG_SECURE` 是 `DisplayDeviceInfo` 的 `1<<2`，两者同名不同值，**不要用同一个数去 grep 两边**。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 截屏仍是黑块，被当 bug | 这就是 `FLAG_SECURE` 的预期行为 | `dumpsys window` 看 `fl=FLAG_SECURE` | 不要修；确认是否符合产品预期 |
| 改 `Display.FLAG_SECURE` 没效果 | 混淆了显示级与窗口级 | 对比 `Display.java` 行 214 与 `WindowManager.java` 行 1876 | 窗口用 `0x2000` |
| 名单不生效 | 未触发 `refreshSecureSurfaceState` | 看 `dumpsys SurfaceFlinger` 层标志 | 等属性回调或重启目标 Activity |
| 已显示窗口没变 | 只改了 relayout 路径 | `dumpsys window` 看 `fl` | 补 5.5 的热更新 |
| 输入法候选词泄漏 | 绕过了 `setSecure` | 看 IME 容器层是否 secure | 必须走 `WindowSurfaceController.setSecure` |
| 录屏能看到 secure 内容 | 虚拟屏未带 secure 标志 | `dumpsys media_projection` | 用系统权限创建 secure 虚拟屏 |
| 悬浮窗盖住敏感页 | 未启用 `shouldBlockOverlay` | logcat 搜 `Blocked overlay` | 打开 `block_overlay` 属性 |
| 普通窗口被误伤 | 包名/display 名单过宽 | 对比 `getprop` 与窗口包名 | 缩小名单，优先用包名而非整屏 |
| 属性开了不生效 | SELinux 拒绝或未重启 | `getprop` + `logcat avc` | 补 sepolicy 或重启 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 误伤截屏 | 高 | 名单过宽导致用户无法截屏 | 默认关闭，名单 ≤ 5 个包 |
| 性能 | 中 | 高频路径读属性 | 缓存键 + 内存查表 |
| IME 误排除 | 中 | 密码框 secure 导致候选词黑 | 只对密码类窗口开启 |
| 悬浮窗功能受损 | 中 | 第三方悬浮窗被拒 | 只对 secure 顶层生效 |
| 安全假象 | 高 | 以为 secure 等于加密 | 文档明确边界，敏感数据仍要加密 |
| 升级冲突 | 中 | 改 WMS 核心类 | 策略集中在新类，核心类只加一处 |
| 多用户 | 中 | 名单跨用户生效 | 按 userId 过滤，仪表只在 system user |

回退步骤：

```bash
adb shell setprop persist.sys.wms.demo.secure.enable 0
adb shell setprop persist.sys.wms.demo.secure.packages ""
adb shell setprop persist.sys.wms.demo.secure.displays ""
adb reboot
```

属性为 0 时，`isCaptureForbidden` 第一行返回 false，`isSecureLocked` 与原生逐行等价；已经置位的 Surface 会在下次 relayout 或重启后回到非 secure。

---

## 十、延伸问答

### Q1：`LayoutParams.FLAG_SECURE` 和 `Display.FLAG_SECURE` 到底差在哪？

**考点**：两个同名常量。

**答案**：前者 `0x2000`（`WindowManager.java` 行 1876），作用于窗口，让 `isSecureLocked` 为 true，最终 Surface 带 `0x80`，截屏排除；后者 `1<<1`（`Display.java` 行 214），作用于显示设备，只声明“有安全输出、能合成 secure surface”，不改变任何窗口，也不禁止截屏。**加分项**：`dumpsys display` 里物理屏出现 `FLAG_SECURE` 是能力声明，不是防拍开关。

### Q2：WMS 能不能拦截 `screencap`？

**考点**：截屏链路。

**答案**：不能。`screencap` 与 SystemUI 截图都走 `SurfaceControl.captureDisplay`（`ScreenshotController.java` 行 562-568），直接到 SF，不经过 WMS。WMS 能做的是两件事：把窗口标成 secure（`isSecureLocked` → `setSecure`），以及在 `addWindow` 阶段拒绝可疑覆盖层。**加分项**：SF 的最终裁决在 `SurfaceFlinger.cpp` 行 7956-7965，无 `CAPTURE_BLACKOUT_CONTENT` 时 secure 层会被跳过或整次 capture 被拒。

### Q3：为什么改了包名名单，已经显示的窗口没变？

**考点**：secure 状态的生命周期。

**答案**：`relayoutWindow` 只在 `flagChanges & FLAG_SECURE` 时下传（`WindowManagerService.java` 行 2459-2461），包名名单变化不属于窗口 flag 变化，不会触发。正确入口是 `RootWindowContainer.refreshSecureSurfaceState`（行 646-651），它遍历所有有 Surface 的窗口重新 `setSecureLocked`。**加分项**：用 `SystemProperties.addChangeCallback`（`SystemProperties.java` 行 246）把属性变化接到 WMS handler 上。

### Q4：为什么 secure 窗口的输入法候选词也会被排除？

**考点**：IME 联动。

**答案**：`WindowSurfaceController.setSecure` 在下传后会调 `dc.refreshImeSecureFlag`（行 223），后者在 `DisplayContent.java` 行 4138-4141 根据 `mImeInputTarget.canScreenshotIme()` 重新设置 IME 容器的 secure 位；`WindowState.canScreenshotIme` 行 6335-6337 直接返回 `!isSecureLocked()`。**加分项**：绕过 `setSecure` 直接改 Surface，会让密码框 secure 而候选词不 secure，这是典型泄漏点。

### Q5：车机仪表屏怎么防止被中控截屏？

**考点**：车机多屏安全。

**答案**：三步。第一，给仪表上的敏感窗口设 `LayoutParams.FLAG_SECURE`，让 SF 排除这些层；第二，仪表与中控分属不同 display，中控的 `captureDisplay` 拿不到仪表的 layerStack；第三，系统侧按 `displayId` 兜底（`persist.sys.wms.demo.secure.displays=1`），防止仪表应用漏设。**不要**给仪表屏设 `Display.FLAG_SECURE` 就以为万事大吉——那只是能力声明。**加分项**：再叠加 `block_overlay=1`，防止悬浮窗遮罩被一起截进去；`setSecure` 不等于加密，root 与内核路径仍能绕过。

---

> **与其它文档的衔接**：SF 侧 secure 合成与 DRM 见 `sf/demos/09`；多屏角色与 display 隔离见 `wms/demos/04_multidisplay`；拖拽影子的隐私问题见 `wms/demos/09_cross_display_drag`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
