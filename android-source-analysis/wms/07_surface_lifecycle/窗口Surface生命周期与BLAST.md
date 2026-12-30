# 窗口 Surface 生命周期与 BLAST（功能 07）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录（Android 13 / TP1A，含 MTK 厂商定制）
> 核心文件：
> - `frameworks/base/core/java/android/view/ViewRootImpl.java`
> - `frameworks/base/services/core/java/com/android/server/wm/Session.java`
> - `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`
> - `frameworks/base/services/core/java/com/android/server/wm/WindowStateAnimator.java`
> - `frameworks/base/services/core/java/com/android/server/wm/WindowSurfaceController.java`
> - `frameworks/base/graphics/java/android/graphics/BLASTBufferQueue.java`
> 一句话摘要：App 侧 `ViewRootImpl.relayoutWindow` 经 Binder 到 WMS，WMS 用 `WindowSurfaceController` 创建 `SurfaceControl`，App 侧再用 `BLASTBufferQueue` 把它包装成可绘制的 `Surface`——本文讲清这条「窗口 Surface 从生到死」的链路，以及 BLAST 如何取代传统 BufferQueue。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

「窗口 Surface」是 App 能往屏幕上画东西的那块「画布句柄」。它不是凭空存在的，而是横跨**两个进程、两个方向**建立起来的一条链路：

- **App 进程侧**：`ViewRootImpl` 在每次布局时调用 `relayoutWindow`（`ViewRootImpl.java` 行 8179），通过 `IWindowSession.relayout`（行 8252）向系统申请/更新 Surface；
- **system_server 侧**：`Session.relayout`（`Session.java` 行 258）把请求转给 `WindowManagerService.relayoutWindow`（`WindowManagerService.java` 行 2333），后者在需要时用 `WindowStateAnimator.createSurfaceLocked`（行 296）创建 `WindowSurfaceController`（`WindowSurfaceController.java` 行 47）；
- **回到 App 侧**：拿到 `SurfaceControl` 后，`ViewRootImpl.updateBlastSurfaceIfNeeded`（行 2177）用 `BLASTBufferQueue` 把它转成真正能绘制的 `Surface`。

本专题回答：**Surface 何时创建、何时销毁、尺寸变化时发生什么、事务如何提交、BLAST 到底解决了什么问题**。

### 1.2 为什么（Why）

1. **为什么 Surface 必须由 WMS 创建，而不是 App 自己 new**：所有窗口的层级、Z 序、可见性都由 WMS 统一裁决，`SurfaceControl` 是这棵「窗口树」里的一个节点。App 只能申请，由 WMS 在 `createSurfaceControl`（`WindowManagerService.java` 行 2743）里统一 `build`。这保证了「谁能盖住谁」只有一个裁判。
2. **为什么用 BLAST 取代传统 BufferQueue**：传统模式下 App 端 `Surface` 直接持有 BufferQueue 的生产者端，窗口事务与 buffer 提交是两条独立通道，容易出现「事务和帧对不上」的时序问题。BLAST（`BLASTBufferQueue.java` 行 27）把 `SurfaceControl.Transaction` 与 buffer 绑定，**让事务随帧一起提交**，从机制上消除这类竞态。
3. **为什么尺寸变化优先走 update 而不是重建**：`updateBlastSurfaceIfNeeded`（`ViewRootImpl.java` 行 2182）先用 `isSameSurfaceControl` 判断——同一个 `SurfaceControl` 只是尺寸变了，就只调 `update`（行 2183）；只有 `SurfaceControl` 本身换了才 `destroy` + `new`（行 2192-2195）。**避免无谓地重置 buffer 队列、触发 EGL 资源重建**。
4. **为什么要区分「SurfaceControl 有效」与「Surface 绘制」**：`SurfaceControl` 是系统侧的图层句柄，`Surface` 是 App 侧的绘制入口，两者通过 `mSurface.transferFrom(blastSurface)`（行 2200）桥接。`relayoutWindow` 末尾用 `mSurfaceControl.isValid()`（行 8305）分支处理，无效时直接 `destroySurface()`（行 8323）。
5. **为什么有一个开关 `mUseBLAST`**：本基线 `WindowManagerService.java` 行 1264-1265 从 `Settings.Global.DEVELOPMENT_USE_BLAST_ADAPTER_VR` 读取该开关（默认 1），App 侧还有 `forceDisableBLAST`（`ViewRootImpl.java` 行 10998）兜底。这是一个**可回退的渐进式迁移开关**——图形架构大改动必须留退路。
6. **为什么事务有「合并到下一帧」机制**：`mergeWithNextTransaction`（`BLASTBufferQueue.java` 行 147）允许把 `setBlurRegions` 这类属性变更（`ViewRootImpl.java` 行 10977-10978）绑到指定 `frameNumber`，随帧生效，保证属性与画面帧严格同步。

### 1.3 怎么做（How）

一句话：**`ViewRootImpl.relayoutWindow`（行 8179）→ `Session.relayout`（行 258）→ `WMS.relayoutWindow`（行 2333）→ `createSurfaceControl`（行 2743）→ `WindowStateAnimator.createSurfaceLocked`（行 296）→ `new WindowSurfaceController`（行 335）→ `SurfaceControl.Builder.build`（`WindowSurfaceController.java` 行 108）；回到 App 侧 → `updateBlastSurfaceIfNeeded`（行 2177）→ `new BLASTBufferQueue`（行 2194）→ `createSurface`（行 2197）→ `mSurface.transferFrom`（行 2200）**。细节见第 2、3、7 章。

### 1.4 角色与对象总图（先看图，再读码）

```mermaid
graph TD
    VRI["ViewRootImpl App 侧编排"]
    SES["Session Binder 代理"]
    WMS["WindowManagerService 系统裁决"]
    WSA["WindowStateAnimator 动画与 Surface 控制"]
    WSC["WindowSurfaceController SurfaceControl 封装"]
    SC["SurfaceControl 系统图层句柄"]
    BBQ["BLASTBufferQueue 事务与帧绑定"]
    SURF["Surface App 绘制入口"]
    SF["SurfaceFlinger 合成 边界"]

    VRI -->|relayout Binder 行8252| SES
    SES -->|relayoutWindow 行267| WMS
    WMS -->|createSurfaceControl 行2516 2743| WSA
    WSA -->|createSurfaceLocked 行296 335| WSC
    WSC -->|build 行108| SC
    SC -->|copyFrom 回传 App 行2757| VRI
    VRI -->|new BLASTBufferQueue 行2194| BBQ
    BBQ -->|createSurface 行2197| SURF
    BBQ -->|nativeCreate nativeUpdate 行31 37| SF
```

**知识点评述**：理解这条链路的关键是「**系统侧管图层、App 侧管绘制，BLAST 是两者之间的桥**」。`WindowSurfaceController` 持有的是 `SurfaceControl`（系统图层句柄），`BLASTBufferQueue` 持有的 `mNativeObject`（`BLASTBufferQueue.java` 行 29）才是真正连到 SurfaceFlinger 的 buffer 队列。一个窗口在 WMS 里是一个 `WindowState`，在 SF 里是一个 Layer，`SurfaceControl` 是它们之间的凭证。

---

## 2. 核心代码剖析

### 2.1 客户端入口 ViewRootImpl.relayoutWindow

```java
// ViewRootImpl.java（已核实行号）
// 行 8179-8180：relayout 入口签名
private int relayoutWindow(WindowManager.LayoutParams params, int viewVisibility,
        boolean insetsPending) throws RemoteException {
    mRelayoutRequested = true;
    // ...
    // 行 8212-8213：把测量尺寸换算成请求尺寸
    final int requestedWidth = (int) (mView.getMeasuredWidth() * appScale + 0.5f);
    final int requestedHeight = (int) (mView.getMeasuredHeight() * appScale + 0.5f);
    // 行 8251-8256：非 LOCAL_LAYOUT 分支，真正跨进程
    relayoutResult = mWindowSession.relayout(mWindow, params,
            requestedWidth, requestedHeight, viewVisibility,
            insetsPending ? WindowManagerGlobal.RELAYOUT_INSETS_PENDING : 0,
            mTmpFrames, mPendingMergedConfiguration, mSurfaceControl, mTempInsets,
            mTempControls, mRelayoutBundle);
```

**逐段讲解**：
- **行 8179** 是方法入口。注意它有一个 `LOCAL_LAYOUT` 分支（行 8217）：本基线把部分布局计算下沉到 App 侧（`computeFrames` 行 8242 + `updateLayout` 行 8247），但 `mSurfaceControl` 的获取**仍然要走 WMS**——因为 Surface 的所有权和层级裁决权在系统侧。
- **行 8212-8213** 把 View 的测量尺寸乘以 `appScale` 得到请求尺寸，这是后面 `computeSurfaceSize` 的输入。
- **行 8252** 是真正的 Binder 调用点：`mSurfaceControl` 作为 out 参数传入，WMS 会把创建好的 `SurfaceControl` 拷贝回这个对象。**这是「App 拿到画布句柄」的关键一行**。
| 参数 | 方向 | 作用 |
|---|---|---|
| `requestedWidth/Height` | in | View 测量尺寸，决定 buffer 大小 |
| `viewVisibility` | in | 可见性，WMS 据此决定创建还是释放 Surface |
| `outSurfaceControl` | out | WMS 回填 `SurfaceControl` 句柄 |
| `outInsetsState` | out | Insets 状态回传 |
| `outSyncSeqIdBundle` | out | BLAST 同步序列号 |

### 2.2 Session.relayout：Binder 代理层

```java
// Session.java（已核实行号）
// 行 258-275：IWindowSession.Stub 的服务端实现
@Override
public int relayout(IWindow window, WindowManager.LayoutParams attrs,
        int requestedWidth, int requestedHeight, int viewFlags, int flags,
        ClientWindowFrames outFrames, MergedConfiguration mergedConfiguration,
        SurfaceControl outSurfaceControl, InsetsState outInsetsState,
        InsetsSourceControl[] outActiveControls, Bundle outSyncSeqIdBundle) {
    Trace.traceBegin(TRACE_TAG_WINDOW_MANAGER, mRelayoutTag);      // 行 266
    int res = mService.relayoutWindow(this, window, attrs,          // 行 267：转发到 WMS
            requestedWidth, requestedHeight, viewFlags, flags,
            outFrames, mergedConfiguration, outSurfaceControl, outInsetsState,
            outActiveControls, outSyncSeqIdBundle);
    Trace.traceEnd(TRACE_TAG_WINDOW_MANAGER);                       // 行 271
    return res;
}
```

**逐段讲解**：
- `Session` 是**每个 App 进程在 WMS 里的 Binder 身份**，`IWindowSession` 是它的接口。`ViewRootImpl` 通过 `mWindowSession`（代理端）跨进程调到这里。
- **行 267** 是唯一的实质动作：`mService` 就是 `WindowManagerService`，直接方法调用（同进程）。`Session` 这一层本身**不做任何决策**，只负责身份绑定（WMS 通过 `Session` 拿到调用方的 pid/uid）和 trace 打点（行 266/271）。
- 这解释了为什么 dumpsys 里看到的 relayout 耗时同时出现在 App 和 system_server 两侧——中间就隔着一个 `Session`。

```mermaid
flowchart LR
    VR["ViewRootImpl"] -->|"Binder IWindowSession"| SESS["Session 代理"]
    SESS -->|"行267 同进程直调"| WMS["WindowManagerService"]
    WMS -->|"outSurfaceControl 回填"| VR
    SESS -.->|"提供 pid uid 身份"| WMS
```

### 2.3 WMS.relayoutWindow 与 createSurfaceControl

```java
// WindowManagerService.java（已核实行号）
// 行 2333-2348：relayoutWindow 入口与全局锁
public int relayoutWindow(Session session, IWindow client, LayoutParams attrs,
        int requestedWidth, int requestedHeight, int viewVisibility, int flags,
        ClientWindowFrames outFrames, MergedConfiguration mergedConfiguration,
        SurfaceControl outSurfaceControl, InsetsState outInsetsState,
        InsetsSourceControl[] outActiveControls, Bundle outSyncIdBundle) {
    int result = 0;
    final int pid = Binder.getCallingPid();
    final long origId = Binder.clearCallingIdentity();
    synchronized (mGlobalLock) {                                    // 行 2344：全局窗口锁
        final WindowState win = windowForClientLocked(session, client, false);
        if (win == null) {
            return 0;
        }
```

**逐段讲解**：
- **行 2344** 的 `synchronized (mGlobalLock)` 是 WMS 的核心串行化机制——**所有窗口布局在同一把锁下 serialized**，保证层级裁决的一致性。这也是为什么「窗口动画卡顿」会拖慢整个系统的 relayout。
- **行 2345** `windowForClientLocked` 用 `(session, client)` 二元组定位 `WindowState`——同一个 `IWindow` 必须属于该 `Session`，否则返回 null（行 2346-2347），这是一道**身份校验**。
```java
// WindowManagerService.java（已核实行号）
// 行 2512-2526：在 surface placement 之前创建 SurfaceControl
if (shouldRelayout) {                                               // 行 2514
    try {
        result = createSurfaceControl(outSurfaceControl, result, win, winAnimator); // 行 2516
    } catch (Exception e) {
        displayContent.getInputMonitor().updateInputWindowsLw(true);
        ProtoLog.w(WM_ERROR, "Exception thrown when creating surface for client %s",
                client);
        Binder.restoreCallingIdentity(origId);
        return 0;
    }
}
```

**逐段讲解**：
- **行 2512 的注释原文很关键**：「Create surfaceControl before surface placement otherwise layout will be skipped」。原因是 `WindowState.isGoneForLayout()` 在没有 surface 时返回 true，会导致布局被跳过——**必须先有「壳」（SurfaceControl），才能参与布局**。
- **行 2516** 调用 `createSurfaceControl`，这是创建链路的总入口。异常路径（行 2517-2525）会强制刷新输入窗口并回滚 calling identity。

```java
// WindowManagerService.java（已核实行号）
// 行 2743-2768：createSurfaceControl 方法全文
private int createSurfaceControl(SurfaceControl outSurfaceControl, int result,
        WindowState win, WindowStateAnimator winAnimator) {
    if (!win.mHasSurface) {
        result |= RELAYOUT_RES_SURFACE_CHANGED;                      // 行 2746：标记变更
    }
    WindowSurfaceController surfaceController;
    try {
        surfaceController = winAnimator.createSurfaceLocked();       // 行 2752：真正创建
    } finally {
        Trace.traceEnd(TRACE_TAG_WINDOW_MANAGER);
    }
    if (surfaceController != null) {
        surfaceController.getSurfaceControl(outSurfaceControl);      // 行 2757：回填给 App
    } else {
        outSurfaceControl.release();                                 // 行 2764：失败则释放
    }
    return result;
}
```

**逐段讲解**：
- **行 2745-2746**：首次创建（`mHasSurface` 为 false）时置 `RELAYOUT_RES_SURFACE_CHANGED` 标志位，App 侧 `ViewRootImpl` 行 8283-8284 会读取这个标志，据此暂停 `ThreadedRenderer`（行 8287）——**通信靠的就是这个 result 位掩码**。
- **行 2752** 委派给 `WindowStateAnimator.createSurfaceLocked`——WMS 自己不直接 `new SurfaceControl`，而是让动画控制器负责（`WindowStateAnimator` 管 Surface 的显示/隐藏/变换）。
- **行 2757** 的 `getSurfaceControl(outSurfaceControl)` 是 AOSP 回调 App 的桥：`WindowSurfaceController` 行 287-289 内部用 `outSurfaceControl.copyFrom(mSurfaceControl, ...)` 把句柄复制过去。

| 场景 | `shouldRelayout` | WMS 动作 | result 标志 |
|---|---|---|---|
| 首次显示 | true | 创建 SurfaceControl | `SURFACE_CHANGED` |
| 可见性不变仅尺寸变 | true | 复用已有 SurfaceControl | 视 `mHasSurface` 而定 |
| 已告诉客户端隐藏 | false | 分支走行 2553-2559 | 不置位 |

### 2.4 WindowStateAnimator.createSurfaceLocked 与 SurfaceControl 构建

```java
// WindowStateAnimator.java（已核实行号）
// 行 296-301：幂等检查
WindowSurfaceController createSurfaceLocked() {
    final WindowState w = mWin;
    if (mSurfaceController != null) {
        return mSurfaceController;                                  // 行 300：已存在直接返回
    }
    w.setHasSurface(false);
    resetDrawState();                                               // 行 307：重置绘制状态
    // 行 311：初始 flags 为 HIDDEN， Surfaces 创建后默认不可见
    int flags = SurfaceControl.HIDDEN;
    final WindowManager.LayoutParams attrs = w.mAttrs;
    if (w.isSecureLocked()) {
        flags |= SurfaceControl.SECURE;                             // 行 315：安全窗口标志
    }
```

**逐段讲解**：
- **行 299-301** 是幂等保护：`createSurfaceLocked` 可被多次调用，已有 `mSurfaceController` 时直接返回，避免重复创建。
- **行 307** `resetDrawState()` 把窗口绘制状态机重置到 `DRAW_PENDING`——Surface 重建意味着之前积累的绘制状态作废。
- **行 311-315** 根据窗口属性组装 flags：`HIDDEN`（初始隐藏，等首帧绘制完再 show）、`SECURE`（防截屏）。这些 flags 会传给 `SurfaceControl.Builder`。

```java
// WindowStateAnimator.java（已核实行号）
// 行 331-340：构建 WindowSurfaceController
final boolean isHwAccelerated = (attrs.flags & FLAG_HARDWARE_ACCELERATED) != 0;
final int format = isHwAccelerated ? PixelFormat.TRANSLUCENT : attrs.format;  // 行 333
mSurfaceController = new WindowSurfaceController(attrs.getTitle().toString(), format,
        flags, this, attrs.type);                                   // 行 335：核心创建
mSurfaceController.setColorSpaceAgnostic((attrs.privateFlags
        & WindowManager.LayoutParams.PRIVATE_FLAG_COLOR_SPACE_AGNOSTIC) != 0);
w.setHasSurface(true);                                              // 行 340
w.mInputWindowHandle.forceChange();                                 // 行 343：输入窗口需刷新
```

**逐段讲解**：
- **行 333** 有个细节：硬件加速窗口强制用 `TRANSLUCENT` 格式——注释说「This can be removed once we move all Buffer Layers to use BLAST」，说明这是为兼容旧的 Buffer Layer 保留的历史包袱。
- **行 340-343** 创建后置 `mHasSurface=true`，并 `forceChange()` 输入窗口句柄——**Surface 换了，输入区域也要跟着更新**（这是窗口与输入的交界点，详见 09 篇）。

### 2.5 WindowSurfaceController 与 BLAST 图层判定

```java
// WindowSurfaceController.java（已核实行号）
// 行 79-111：构造函数
WindowSurfaceController(String name, int format, int flags, WindowStateAnimator animator,
        int windowType) {
    mAnimator = animator;
    title = name;
    mService = animator.mService;
    final WindowState win = animator.mWin;
    mWindowSession = win.mSession;
    Trace.traceBegin(TRACE_TAG_WINDOW_MANAGER, "new SurfaceControl");
    final SurfaceControl.Builder b = win.makeSurface()               // 行 91
            .setParent(win.getSurfaceControl())                      // 行 92：挂到父图层
            .setName(name)
            .setFormat(format)
            .setFlags(flags)
            .setMetadata(METADATA_WINDOW_TYPE, windowType)
            .setMetadata(METADATA_OWNER_UID, mWindowSession.mUid)
            .setMetadata(METADATA_OWNER_PID, mWindowSession.mPid);
    final boolean useBLAST = mService.mUseBLAST && ((win.getAttrs().privateFlags
            & WindowManager.LayoutParams.PRIVATE_FLAG_USE_BLAST) != 0);  // 行 101-102
    if (useBLAST) {
        b.setBLASTLayer();                                          // 行 105：BLAST 图层
    }
    mSurfaceControl = b.build();                                    // 行 108：真正构建
}
```

**逐段讲解**：
- **行 91-99** 用 Builder 模式组装：`setParent` 决定它在窗口树里的位置，`setMetadata` 写入窗口类型/uid/pid——这些元数据供 SF 和 dumpsys 使用。
- **行 101-105** 是 BLAST 的**系统侧开关判定**：`mService.mUseBLAST`（`WindowManagerService.java` 行 670，构造时由行 1264 从 Settings 读取）与窗口的 `PRIVATE_FLAG_USE_BLAST` 必须同时为真，才调用 `setBLASTLayer()`。这对应 App 侧 `useBLAST()`（`ViewRootImpl.java` 行 11002）——**两侧开关必须一致，否则事务与帧的通道会对不上**。
- **行 108** `b.build()` 是 C++ 边界，返回一个 native `SurfaceControl` 句柄。

```java
// WindowSurfaceController.java（已核实行号）
// 行 137-150：destroy —— Surface 的销毁
void destroy(SurfaceControl.Transaction t) {
    ProtoLog.i(WM_SHOW_SURFACE_ALLOC, "Destroying surface %s called by %s", this,
            Debug.getCallers(8));
    try {
        if (mSurfaceControl != null) {
            t.remove(mSurfaceControl);                              // 行 142：从 SF 移除图层
        }
    } finally {
        setShown(false);                                            // 行 147
        mSurfaceControl = null;                                     // 行 148
    }
}
```

**逐段讲解**：
- **行 142** `t.remove(mSurfaceControl)` 把图层从 SurfaceFlinger 移除——**销毁不是释放 Java 对象，而是向 SF 提交一个 remove 事务**。
- **行 147-148** 无论成功失败都置 `mSurfaceShown=false` 并清空引用，保证状态一致。`setShown(false)`（`WindowSurfaceController.java` 行 295-305）还会回调 `Session.onWindowSurfaceVisibilityChanged`（行 303）通知 App 侧。调用方在 `WindowStateAnimator.java` 行 741。

| 方法 | 行号 | 作用 | 事务操作 |
|---|---|---|---|
| `hide` | 113-135 | 隐藏但保留图层 | `transaction.hide` 行 127 |
| `destroy` | 137-150 | 彻底移除图层 | `t.remove` 行 142 |
| `showRobustly` | 251-267 | 显示图层 | `t.show` 行 261 |
| `getSurfaceControl` | 287-289 | 回填句柄给 App | `copyFrom` 行 288 |

### 2.6 BLASTBufferQueue 的创建、更新与事务提交

```java
// ViewRootImpl.java（已核实行号）
// 行 2177-2201：updateBlastSurfaceIfNeeded 全文
void updateBlastSurfaceIfNeeded() {
    if (!mSurfaceControl.isValid()) {
        return;                                                     // 行 2179：无效直接返回
    }
    if (mBlastBufferQueue != null && mBlastBufferQueue.isSameSurfaceControl(mSurfaceControl)) {
        mBlastBufferQueue.update(mSurfaceControl,                    // 行 2183：仅尺寸变化
            mSurfaceSize.x, mSurfaceSize.y, mWindowAttributes.format);
        return;
    }
    if (mBlastBufferQueue != null) {
        mBlastBufferQueue.destroy();                                // 行 2192：Control 变了才销毁
    }
    mBlastBufferQueue = new BLASTBufferQueue(mTag, mSurfaceControl,  // 行 2194：重新创建
            mSurfaceSize.x, mSurfaceSize.y, mWindowAttributes.format);
    mBlastBufferQueue.setTransactionHangCallback(sTransactionHangCallback);
    Surface blastSurface = mBlastBufferQueue.createSurface();       // 行 2197
    mSurface.transferFrom(blastSurface);                            // 行 2200：桥接成绘制入口
}
```

**逐段讲解**：
- **行 2182** 的 `isSameSurfaceControl`（`BLASTBufferQueue.java` 行 177-179，内部走 `nativeIsSameSurfaceControl`）是**性能优化的闸门**：同一个图层只是尺寸变了（旋转、窗口拖拽），走 `update` 即可，buffer 队列无需重建。
- **行 2183-2185** 的 `update` 在 `BLASTBufferQueue.java` 行 127-129 实现，内部 `nativeUpdate(mNativeObject, sc.mNativeObject, width, height, format)`（行 128）——把新的尺寸/格式同步给 native 队列。
- **行 2191-2195** 只有在 `SurfaceControl` 真的换了（窗口重建）才 `destroy` + `new`。注释原文（行 2189-2190）明确：要「reset the BQ and BBQ states」。
- **行 2197-2200** 是新 BBQ 的收尾：`createSurface()` 返回一个 `Surface`（`BLASTBufferQueue.java` 行 72-74，内部 `nativeGetSurface`），再 `transferFrom` 到 `mSurface`——**这一步之后 App 的 Canvas 才真正指向这块 blast buffer**。注释还特意说明（行 2198-2199）：只在 Surface 真变了才 transfer，避免 generation ID 递增导致 EGL 资源重建。

`BLASTBufferQueue.java` 行 27 声明类，行 29 的 `mNativeObject` 是指向 native 队列的指针（注释明确「This field is accessed by native code」）。行 31-47 是一组 native 方法声明——`nativeCreate`（行 31）/`nativeDestroy`（行 32）/`nativeGetSurface`（行 33）/`nativeUpdate`（行 37）/`nativeMergeWithNextTransaction`（行 39）等，构成 Java 与 native 的完整契约面。构造器两个重载：行 54-58 带 `SurfaceControl` 和尺寸（内部 `update`），行 60-62 只带 name（内部 `nativeCreate`）。**Java 层只是壳，真正的队列在 `frameworks/native/libs/gui/BLASTBufferQueue.cpp`**，本文只讲接口作用，不深挖 C++ 内部（见第 6 章）。

```mermaid
stateDiagram-v2
    [*] --> 无Surface: 窗口未创建
    无Surface --> 有Control无Buffer: createSurfaceLocked 行335
    有Control无Buffer --> 可绘制: updateBlastSurfaceIfNeeded 行2177 transferFrom 行2200
    可绘制 --> 可绘制: 尺寸变化 update 行2183
    可绘制 --> 重建: SurfaceControl 更换 destroy 行2192
    重建 --> 可绘制: new BLASTBufferQueue 行2194
    可绘制 --> 无Surface: destroySurface 行2235 BBQ.destroy 行2244
```

**知识点评述**：上面这张状态图揭示了 BLAST 生命周期的**三个出口**——尺寸变化（原地 update）、图层更换（destroy+new）、窗口销毁（destroySurface）。三者都汇聚到 `mNativeObject` 这个 native 指针，Java 层只做编排。**记住「同 Control 走 update、换 Control 走重建」这一句，就抓住了 BLAST 性能优化的精髓。**

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 首次创建 Surface 的完整时序

```mermaid
sequenceDiagram
    participant VRI as ViewRootImpl
    participant SES as Session
    participant WMS as WindowManagerService
    participant WSA as WindowStateAnimator
    participant WSC as WindowSurfaceController
    participant SC as SurfaceControl
    participant BBQ as BLASTBufferQueue
    participant SF as SurfaceFlinger

    VRI->>VRI: relayoutWindow 行8179 computeSurfaceSize 行8278
    VRI->>SES: IWindowSession.relayout 行8252
    SES->>WMS: relayoutWindow 行267 行2333
    WMS->>WMS: 获取 mGlobalLock 行2344
    WMS->>WMS: createSurfaceControl 行2516
    WMS->>WSA: createSurfaceLocked 行2752
    WSA->>WSC: new WindowSurfaceController 行335
    WSC->>SC: Builder setBLASTLayer 行105 build 行108
    WSC-->>WMS: mSurfaceControl 就绪
    WMS->>VRI: getSurfaceControl 回填 outSurfaceControl 行2757
    VRI->>BBQ: new BLASTBufferQueue 行2194
    BBQ->>SF: nativeCreate 行31
    VRI->>BBQ: createSurface 行2197
    BBQ-->>VRI: Surface transferFrom 行2200
    VRI->>VRI: ThreadedRenderer setBlastBufferQueue 行8313
```

**知识点评述**：时序图里有两个「跨进程往返」——第一次是 `relayout`（App→WMS，拿 `SurfaceControl`），第二次不是方法调用而是 `BLASTBufferQueue` 自己通过 native 连到 SF（行 31 的 `nativeCreate`）。**理解「WMS 给的是图层句柄，BBQ 建的是 buffer 通道」这两件事分开做，就理解了为什么需要两次。**

### 3.2 一帧绘制与事务提交

```mermaid
sequenceDiagram
    participant VRI as ViewRootImpl
    participant RT as ThreadedRenderer
    participant BBQ as BLASTBufferQueue
    participant SF as SurfaceFlinger

    VRI->>VRI: 属性变更 setBlurRegions 行10975
    VRI->>BBQ: mergeWithNextTransaction 行10978 带 frameNumber
    BBQ->>BBQ: nativeMergeWithNextTransaction 行148
    RT->>BBQ: 渲染完成 提交 buffer 随帧
    BBQ->>SF: 事务与 buffer 一并提交
    Note over BBQ,SF: 事务与帧绑定是 BLAST 的核心价值
```

**知识点评述**：传统 BufferQueue 下，`SurfaceControl.Transaction.apply()` 与 `queueBuffer` 是两条独立通道，SF 无法保证「属性在正确的帧生效」。BLAST 通过 `mergeWithNextTransaction`（`BLASTBufferQueue.java` 行 147-149）把事务**挂到指定 `frameNumber`**（`ViewRootImpl.java` 行 10978 传入），随帧一起送达——这是从机制上消除时序竞态，而非靠调用方小心翼翼。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 窗口 Surface 是谁创建的？App 能自己 new 一个吗？
**常考厂商**：华为 / 小米 / 字节跳动 / OPPO
**考点**：Surface 所有权归属与跨进程链路。
**答案**：
- Surface 的**图层句柄 `SurfaceControl` 由 WMS 统一创建**：`ViewRootImpl.relayoutWindow`（`ViewRootImpl.java` 行 8179）→ `Session.relayout`（`Session.java` 行 258）→ `WMS.relayoutWindow`（`WindowManagerService.java` 行 2333）→ `createSurfaceControl`（行 2743）→ `WindowStateAnimator.createSurfaceLocked`（行 296）→ `new WindowSurfaceController`（`WindowStateAnimator.java` 行 335）。
- App 不能自己 new，因为层级、Z 序、可见性都由 WMS 裁决，`SurfaceControl.Builder.build()`（`WindowSurfaceController.java` 行 108）在 system_server 侧执行。
- App 拿到句柄后，用 `BLASTBufferQueue.createSurface()`（`BLASTBufferQueue.java` 行 72）转成能绘制的 `Surface`。
**加分项 / 追问**：追问「`Session` 层干了啥？」→ 只做身份绑定（提供 pid/uid）和 trace 打点（行 266/271），行 267 直接转 WMS，不做决策。

### Q2. BLAST 是什么？为什么要用它取代 BufferQueue？
**常考厂商**：字节跳动 / 腾讯 / 华为 / 车厂
**考点**：图形架构演进，区分「读过新源码」和「只看过老博客」。
**答案**：
- `BLASTBufferQueue`（`BLASTBufferQueue.java` 行 27）是「BufferQueue + SurfaceControl.Transaction 绑定」的新封装，Java 层只是壳，真正队列在 native（行 29 `mNativeObject`）。
- 核心改进：**事务随帧提交**。传统模式 `Transaction.apply()` 与 `queueBuffer` 是两条通道，属性与帧可能对不上；BLAST 用 `mergeWithNextTransaction`（行 147）按 `frameNumber` 绑定事务。开关 `WMS.mUseBLAST`（`WindowManagerService.java` 行 670/1264）加窗口 `PRIVATE_FLAG_USE_BLAST`（`WindowSurfaceController.java` 行 101-102）。
**加分项 / 追问**：追问「两侧开关不一致会怎样？」→ 系统侧 `setBLASTLayer`（行 105）与 App 侧 `useBLAST()`（`ViewRootImpl.java` 行 11002）必须一致，否则事务与帧走不同通道，出现时序错乱。

### Q3. Surface 什么时候被销毁？销毁只是释放 Java 对象吗？
**常考厂商**：小米 / OPPO / vivo
**考点**：Surface 销毁的真实动作。
**答案**：
- 入口：`WindowSurfaceController.destroy`（`WindowSurfaceController.java` 行 137-150），由 `WindowStateAnimator.java` 行 741 调用；App 侧对应 `ViewRootImpl.destroySurface`（行 2235-2251）。
- 核心动作是行 142 `t.remove(mSurfaceControl)`——**向 SF 提交 remove 事务移除图层**，不是简单释放 Java 引用。
- 行 147-148 置 `mSurfaceShown=false` 并清空 `mSurfaceControl`；App 侧还释放 `mSurface`/`mSurfaceControl`（行 2240-2241）并 `mBlastBufferQueue.destroy()`（行 2244）。
**加分项 / 追问**：追问「hide 和 destroy 区别？」→ `hide`（行 113）只 `transaction.hide`（行 127），图层还在可复用；`destroy` 是彻底移除。

### Q4. 窗口尺寸变化时，BLAST 会重建吗？
**常考厂商**：华为 / OPPO / 车厂
**考点**：性能优化点与 isSameSurfaceControl。
**答案**：
- **不会优先重建**。`ViewRootImpl.updateBlastSurfaceIfNeeded`（行 2177）先用 `isSameSurfaceControl`（行 2182）判断。
- 同一 `SurfaceControl` 仅尺寸/格式变 → 只调 `mBlastBufferQueue.update`（行 2183），内部 `nativeUpdate`（`BLASTBufferQueue.java` 行 128），buffer 队列不重置。
- 只有 `SurfaceControl` 真换了（窗口重建）才 `destroy`（行 2192）+ `new BLASTBufferQueue`（行 2194）。
**加分项 / 追问**：追问「为什么要区分？」→ 重建 BBQ 会 reset BQ 状态、递增 generation ID、触发 EGL 资源重建（行 2198 注释），代价大，所以能 update 就不重建。

### Q5. relayoutWindow 里的 result 位掩码有什么用？
**常考厂商**：字节跳动 / 小米
**考点**：App 与 WMS 的「隐式通信协议」。
**答案**：
- `relayoutWindow` 返回 int 位掩码。`RELAYOUT_RES_SURFACE_CHANGED` 在首次创建时置位（`WindowManagerService.java` 行 2746）。
- App 侧读取：`ViewRootImpl.java` 行 8283-8284 判断 `surfaceControlChanged`，若为真且存在 `ThreadedRenderer`，则 `pause()`（行 8287），并置脏标记重绘。
- 还有 `RELAYOUT_RES_CONSUME_ALWAYS_SYSTEM_BARS`（行 8271-8272）等标志。
**加分项 / 追问**：追问「为什么用位掩码不用多个返回值？」→ 一次 relayout 可能同时发生多种状态变化，位掩码一次带回，省去多次 Binder 往返。

### Q6. SurfaceControl 和 Surface 有什么区别？
**常考厂商**：所有厂商（基础必问）
**考点**：两个核心概念辨析。
**答案**：
- `SurfaceControl`：系统侧图层句柄，由 WMS 在 `SurfaceControl.Builder.build()`（`WindowSurfaceController.java` 行 108）创建，代表 SF 里的一个 Layer，控制层级/位置/可见性。
- `Surface`：App 侧绘制入口，由 `BLASTBufferQueue.createSurface()`（`BLASTBufferQueue.java` 行 72）产生，通过 `transferFrom`（`ViewRootImpl.java` 行 2200）与 BBQ 绑定，App 用它拿到 Canvas 绘制。
- 关系：`SurfaceControl` 是「图层凭证」，`Surface` 是「往图层里画画的笔」。
**加分项 / 追问**：追问「一个窗口有几个？」→ 通常一个 `WindowState` 对应一个 `SurfaceControl` + 一个 `BLASTBufferQueue` + 一个 `Surface`。

### Q7. 为什么 relayoutWindow 要拿 mGlobalLock？
**常考厂商**：华为 / 字节跳动 / 腾讯
**考点**：WMS 并发模型。
**答案**：
- `WindowManagerService.java` 行 2344 `synchronized (mGlobalLock)`——所有窗口布局在同一把全局锁下串行。
- 原因：层级裁决（谁盖住谁）、focus 计算、动画状态必须一致，不能并发修改。
- 副作用：一个窗口动画卡顿会拖慢整个系统的 relayout，这也是「WMS 性能敏感」的根源。
**加分项 / 追问**：追问「ATMS 和 WMS 共用锁吗？」→ 是，`SystemServer` 里 `mWindowManagerGlobalLock = atm.getGlobalLock()`，ATMS 与 WMS 共用一把锁减少死锁（详见 ams 篇）。

### Q8. mUseBLAST 开关从哪来？为什么要留开关？
**常考厂商**：小米 / OPPO / 车厂
**考点**：渐进式架构迁移的工程智慧。
**答案**：
- `WindowManagerService.java` 行 1264-1265：`Settings.Global.getInt(resolver, DEVELOPMENT_USE_BLAST_ADAPTER_VR, 1) == 1`，默认开启。
- App 侧 `ViewRootImpl.useBLAST()`（行 11002）返回 `mUseBLASTAdapter && !mForceDisableBLAST`，`forceDisableBLAST`（行 10998）可强制关闭。
- 用意：图形架构大改动必须可回退——出问题能通过Settings/API 关掉，不用回滚 ROM。
**加分项 / 追问**：追问「窗口侧还有什么条件？」→ 即使全局开启，窗口还需 `PRIVATE_FLAG_USE_BLAST`（`WindowSurfaceController.java` 行 102）才会 `setBLASTLayer`（行 105）。

### Q9. 尺寸变化涉及的 computeSurfaceSize 在哪？为什么先暂停渲染？
**常考厂商**：华为 / vivo / 车厂
**考点**：尺寸变化与渲染同步。
**答案**：
- `ViewRootImpl.java` 行 8278 `WindowLayout.computeSurfaceSize(...)` 计算新尺寸到 `mSurfaceSize`；行 8282-8284 判断 `sizeChanged` 和 `surfaceControlChanged`。
- 若 `ThreadedRenderer` 存在且尺寸/变换/Control 任一变化，行 8287 `pause()` 暂停渲染，并置脏标记（行 8290）确保有帧推上去恢复动画。
- 原因：切换 Surface 期间渲染线程若继续画到旧 buffer，会闪帧；暂停化保证切换原子性。
**加分项 / 追问**：追问「暂停后怎么恢复？」→ 置 `mDirty` 全屏脏标记，下一帧重绘时自动 `resume`。

### Q10. 怎么确认一个窗口的 Surface 状态？调试命令有哪些？
**常考厂商**：字节 / 大疆 / 车厂
**考点**：dumpsys 实战验证。
**答案**：
- `adb shell dumpsys SurfaceFlinger --list` 列出所有 Layer（对应系统侧 `SurfaceControl`）；`dumpsys window` 看 `WindowState` 与 `mHasSurface`；`settings get global development_use_blast_adapter_vr` 查开关当前值（行 1264 读的键）。
**加分项 / 追问**：追问「Layer 一直不出现说明什么？」→ 可能 `createSurfaceLocked` 失败（行 349-357 的 OutOfResources/Exception 分支），去 logcat 搜 `WM_SHOW_SURFACE_ALLOC` 相关日志。

---

## 5. 新手阅读指引

Surface 生命周期的难点在于「横跨两进程、代码分散在六个文件」。硬啃 `ViewRootImpl`（近万行）必然放弃。按下面四个阶段走。

### 阶段一：建立坐标系（先鸟瞰）

#### 第 1 步：读第 1.4 节对象总图
- **读什么**：本文 1.4 节的 `graph TD` 对象总图。
- **为什么读**：先记住「系统侧管图层、App 侧管绘制、BLAST 是桥」这句话，再读码不会迷路。
- **答案要点**：
  1. WMS 侧核心是 `WindowSurfaceController` → `SurfaceControl`。
  2. App 侧核心是 `BLASTBufferQueue` → `Surface`。
  3. 两者通过 `relayout` 的 out 参数 `SurfaceControl` 连接。
- **自测问题**：`SurfaceControl` 是谁创建的？（答：WMS，行 108 build。）

#### 第 2 步：分清两个「开关」
- **读什么**：`WindowManagerService.java` 行 1264-1265、`WindowSurfaceController.java` 行 101-105、`ViewRootImpl.java` 行 11002-11004。
- **为什么读**：BLAST 有系统侧和 App 侧两个开关，不一致会导致时序问题，是高频陷阱。
- **答案要点**：系统侧 `mUseBLAST` + 窗口 flag → `setBLASTLayer`；App 侧 `useBLAST()` 决定是否走 BBQ 路径。
- **自测问题**：全局开关开了就一定用 BLAST 吗？（答：不一定，窗口还需 `PRIVATE_FLAG_USE_BLAST`。）

### 阶段二：跟一遍主链路（核心）

#### 第 3 步：App 侧发起
- **读什么**：`ViewRootImpl.java` 行 8179-8213、行 8251-8256。
- **为什么读**：这是整条链路的起点，理解 `mSurfaceControl` 作为 out 参数的意义。
- **答案要点**：`relayoutWindow` → `computeSurfaceSize` → `mWindowSession.relayout`；`mSurfaceControl` 被 WMS 回填。
- **自测问题**：`LOCAL_LAYOUT` 分支下 Surface 还需要 WMS 创建吗？（答：需要，SurfaceControl 始终走 WMS。）

#### 第 4 步：Binder 转发与 WMS 裁决
- **读什么**：`Session.java` 行 258-275、`WindowManagerService.java` 行 2333-2348、行 2512-2526、行 2743-2768。
- **为什么读**：理解「Session 只转发、WMS 持锁裁决、createSurfaceControl 统一入口」三段职责。
- **答案要点**：`mGlobalLock`（行 2344）串行化；`createSurfaceControl`（行 2743）是创建总入口；行 2757 回填句柄。
- **自测问题**：为什么创建要在 surface placement 之前？（答：注释行 2512，否则 `isGoneForLayout` 导致布局被跳过。）

#### 第 5 步：系统侧构建
- **读什么**：`WindowStateAnimator.java` 行 296-340、`WindowSurfaceController.java` 行 79-111。
- **为什么读**：理解 SurfaceControl 的 flags 组装和 BLAST 图层判定。
- **答案要点**：`HIDDEN` 初始标志（行 311）；`setBLASTLayer`（行 105）；`build`（行 108）。
- **自测问题**：为什么初始是 HIDDEN？（答：等首帧绘制完再 show，避免显示空白。）

### 阶段三：BLAST 细节与销毁

#### 第 6 步：BBQ 生命周期
- **读什么**：`ViewRootImpl.java` 行 2177-2201、行 2235-2251；`BLASTBufferQueue.java` 行 27-74。
- **为什么读**：这是「Surface 真正变得可绘制」的地方，也是 BLAST 性能优化的核心。
- **答案要点**：`isSameSurfaceControl`（行 2182）→ update 或 destroy+new；`transferFrom`（行 2200）桥接。
- **自测问题**：尺寸变化会重建 BBQ 吗？（答：不会，只 update。）

#### 第 7 步：事务提交
- **读什么**：`BLASTBufferQueue.java` 行 147-168、`ViewRootImpl.java` 行 10977-10978。
- **为什么读**：理解「事务随帧提交」这一 BLAST 核心价值。
- **答案要点**：`mergeWithNextTransaction`（行 147）按 `frameNumber` 绑定事务。
- **自测问题**：为什么事务要绑帧号？（答：保证属性变更与画面帧同步。）

### 阶段四：动手验证

```bash
# 1. 列出所有窗口 Layer（系统侧 SurfaceControl 的运行时体现）
adb shell dumpsys SurfaceFlinger --list

# 2. 看某 Layer 的帧提交延迟
adb shell dumpsys SurfaceFlinger --latency <Layer名>

# 3. 看 WMS 窗口状态与 mHasSurface
adb shell dumpsys window

# 4. 查 BLAST 开关当前值（对应 WMS 行 1264 读取的键）
adb shell settings get global development_use_blast_adapter_vr
```

**观察重点**：`dumpsys window` 里找目标窗口的 `mHasSurface` 状态——它正是 `createSurfaceLocked` 行 340 设置的字段，是把源码和运行时对上号最快的方式。

---

## 6. 边界说明

### 深入分析（强耦合的 Native 环节）

- **BLASTBufferQueue native 实现**：Java 层 `BLASTBufferQueue`（`frameworks/base/graphics/java/android/graphics/BLASTBufferQueue.java` 行 27）只是壳，`mNativeObject`（行 29）指向 native 对象；`nativeCreate`/`nativeUpdate`/`nativeGetSurface` 等（行 31-47）的实现在 `frameworks/native/libs/gui/BLASTBufferQueue.cpp`（本基线已核实存在）。本文只描述 Java 侧接口作用与调用点，不深挖 C++ 内部队列逻辑。
- **SurfaceControl.Builder.build**：`WindowSurfaceController.java` 行 108 的 `build()` 最终落到 SF 创建一个 Layer；Layer 的合成、HWC 交互属 SurfaceFlinger 范畴，本文只讲「WMS 通过 SurfaceControl 控制图层」这一层，不越界深挖 SF 内部。
- **与 SurfaceFlinger 的交界**：`nativeCreate`（`BLASTBufferQueue.java` 行 31）建立 App 到 SF 的 buffer 通道，`t.remove`（`WindowSurfaceController.java` 行 142）/`t.show`（行 261）通过事务通知 SF 图层变化。这些是 WMS 与 SF 的**明确边界调用点**。

### 简要说明（弱相关）

- **HWUI 渲染管线**：`ThreadedRenderer.setBlastBufferQueue`（`ViewRootImpl.java` 行 8313）之后的绘制、Skia 提交属 App 渲染栈，本文不展开。
- **WindowState 的层级计算**：窗口树的排序、Z 序、任务栈归属属 `DisplayContent`/`WindowContainer` 体系（详见 04 篇），本文只在 `setParent`（行 92）处点到。
- **输入窗口更新**：`w.mInputWindowHandle.forceChange()`（`WindowStateAnimator.java` 行 343）与输入系统的关系详见 09 篇。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: 窗口 Surface 生命周期与 BLAST"]
    VRI["ViewRootImpl App 侧编排"]
    SES["Session Binder 身份"]
    WMS["WindowManagerService 裁决"]
    WSA["WindowStateAnimator 动画控制"]
    WSC["WindowSurfaceController 图层封装"]
    BBQ["BLASTBufferQueue 事务帧绑定"]
    SF["SurfaceFlinger 合成 边界"]

    VRI -->|relayout 申请 SurfaceControl| SELF
    SELF -->|Binder 转发| SES
    SES -->|同进程直调| WMS
    WMS -->|createSurfaceLocked| WSA
    WSA -->|new WindowSurfaceController| WSC
    WSC -->|SurfaceControl 回填| VRI
    VRI -->|创建与更新| BBQ
    BBQ -->|nativeCreate nativeUpdate| SF
    WSC -->|事务 remove show hide| SF
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| ViewRootImpl | 发起 relayout、创建 BBQ、transferFrom | `frameworks/base/core/java/android/view/ViewRootImpl.java` | App 侧窗口编排与绘制入口 |
| Session | Binder 代理，转发 relayout，提供 pid/uid | `frameworks/base/services/core/java/com/android/server/wm/Session.java` | 每进程 Binder 身份与请求转发 |
| WindowManagerService | 持 mGlobalLock 裁决、createSurfaceControl | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 窗口层级/可见性/尺寸统一裁决 |
| WindowStateAnimator | createSurfaceLocked、destroy 调用 | `frameworks/base/services/core/java/com/android/server/wm/WindowStateAnimator.java` | Surface 显示隐藏动画与状态机 |
| WindowSurfaceController | 封装 SurfaceControl、事务操作 | `frameworks/base/services/core/java/com/android/server/wm/WindowSurfaceController.java` | 图层构建、show/hide/destroy 事务 |
| BLASTBufferQueue | Java 壳 + native 队列，事务绑帧 | `frameworks/base/graphics/java/android/graphics/BLASTBufferQueue.java` | buffer 通道与事务随帧提交 |
| SurfaceFlinger | 接收事务与 buffer，合成上屏 | `frameworks/native/services/surfaceflinger/` | 图层合成（边界，不深挖） |

### 7.3 逐模块业务说明

**1. ViewRootImpl —— App 侧的编排者。**
本模块是链路的发起方：`relayoutWindow`（行 8179）申请 Surface，`updateBlastSurfaceIfNeeded`（行 2177）创建/更新 BBQ，`destroySurface`（行 2235）负责销毁。**业务边界**：它知道「我要画多大、什么时候画」，但「图层放哪层、能不能显示」全交给 WMS；它只消费 WMS 回填的 `SurfaceControl`。

**2. Session —— 每进程的 Binder 身份。**
`Session.relayout`（行 258）是 App 与 WMS 之间的唯一通道。它把 `mService.relayoutWindow`（行 267）转给 WMS，同时让 WMS 能通过 `session` 参数拿到调用方 pid/uid（`WindowSurfaceController.java` 行 97-98 的 metadata）。**业务边界**：纯转发层，不做任何窗口决策。

**3. WindowManagerService —— 系统侧裁决者。**
`relayoutWindow`（行 2333）在 `mGlobalLock`（行 2344）下串行处理所有窗口请求，`createSurfaceControl`（行 2743）是 Surface 创建总入口。**业务边界**：只负责「裁决与编排」——创建什么图层、多大、什么标志；不负责 App 怎么画，也不负责 SF 怎么合成。

**4. WindowStateAnimator —— Surface 的状态机管理者。**
`createSurfaceLocked`（行 296）创建 Surface 并置 `mHasSurface`（行 340），`destroy`/`hide`/`show` 都由它触发。**业务边界**：管 Surface 的生命周期状态（显示、隐藏、动画），但不决定图层属性本身——那是 `WindowSurfaceController` 的事。

**5. WindowSurfaceController —— 图层句柄封装。**
构造函数（行 79-111）用 Builder 创建 `SurfaceControl`，`show`/`hide`/`destroy`（行 251/113/137）提交事务。**业务边界**：它是 WMS 侧「操作图层」的手，所有对 SF 的图层指令从这里发出，但 buffer 内容不由它管（那是 BBQ 的事）。

**6. BLASTBufferQueue —— 事务与帧的桥。**
Java 层（行 27）是壳，native 层是真正的 buffer 队列。它一边通过 `createSurface`（行 72）给 App 绘制入口，一边通过 `nativeCreate`（行 31）连到 SF。**业务边界**：管「buffer 怎么流转、事务怎么随帧提交」，不管窗口层级（WMS 管）也不管合成（SF 管）。

**与其它专题的衔接**：窗口树层级与 DisplayContent 详见 `wms/04_display_content`；Surface 的动画变换详见 `wms/05_animation`；输入窗口更新详见 `wms/09_drag_accessibility`；buffer 底层机制详见 `sf/04_buffer_queue`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「Surface 是 App 自己创建的」——错。** `SurfaceControl` 由 WMS 在 `build()`（行 108）创建，App 只是通过 relayout 拿到句柄。
2. **「BLAST 就是 BufferQueue 改了个名」——错。** 核心区别是**事务随帧提交**（`mergeWithNextTransaction`，行 147），这是机制性改进。
3. **「尺寸变化会重建 BBQ」——错。** 同 `SurfaceControl` 只 `update`（行 2183），换 `SurfaceControl` 才重建（行 2192-2195）。
4. **「destroy 就是 mSurfaceControl = null」——错。** 关键是 `t.remove`（行 142）向 SF 提交 remove 事务，清空引用只是收尾。
5. **「全局 BLAST 开关开了就一定用 BLAST」——错。** 还要窗口有 `PRIVATE_FLAG_USE_BLAST`（行 102）且 App 侧 `useBLAST()`（行 11002）为真。

### 8.2 调试命令（本基线真实可用）

`adb shell dumpsys SurfaceFlinger --list` 列出所有 Layer；`dumpsys SurfaceFlinger --latency <Layer名>` 看帧提交延迟；`dumpsys window` 看 WMS 窗口状态与 `mHasSurface`；`settings get global development_use_blast_adapter_vr` 查 BLAST 全局开关（WMS 行 1264 读取的键）。完整命令见第 5 章阶段四。

### 8.3 版本差异（本基线现状）

- **BLAST 是 Android 12+ 的新架构**：本基线 `BLASTBufferQueue.java` 已完整存在，但保留了 `mUseBLAST` 开关（行 1264）和 `forceDisableBLAST`（行 10998）作为回退手段。老版本 AOSP（Android 11 及以前）没有此类。
- **`LOCAL_LAYOUT` 分支是新增优化**：`ViewRootImpl.java` 行 8217 起，部分布局计算下沉 App 侧（`computeFrames` 行 8242），但 SurfaceControl 仍需 WMS 创建。照搬老代码结论会漏掉这个分支。
- **厂商定制痕迹**：`WindowManagerService.java` 中有 `/// M: Add more log at WMS` 注释（行 2372 附近），说明本基线含 MTK 定制，行号与社区 AOSP 可能偏移。

### 8.4 面试陷阱速查

- 问「Surface 创建链路」→ 必须说出 `relayout`（行 8252）→ `Session`（行 267）→ `createSurfaceControl`（行 2516）→ `createSurfaceLocked`（行 2752）四跳。
- 问「BLAST 核心价值」→ 事务随帧提交（`mergeWithNextTransaction` 行 147），不是简单换个名字。
- 问「尺寸变化」→ `isSameSurfaceControl`（行 2182）判断，同 Control 只 update。
- 问「destroy 做了什么」→ `t.remove`（行 142）提交事务，不是简单置 null。
- 问「App 和 WMS 怎么同步状态」→ result 位掩码（`SURFACE_CHANGED` 行 2746 / 8283）。

### 8.5 与其它专题衔接

- 窗口树层级与 DisplayContent：`wms/04_display_content`。
- Surface 动画与变换：`wms/05_animation`。
- 输入焦点与拖拽窗口：`wms/09_drag_accessibility`。
- 系统窗口与壁纸：`wms/08_system_windows`。
- BufferQueue 底层机制与三缓冲：`sf/04_buffer_queue`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读懂窗口 Surface 与 BLAST」变成「讲得出」：先用 ZPD 判断自己缺哪块脚手架，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮扛同事追问、第 3 轮讲给面试官并迁移到「跨进程资源所有权 + 渐进开关」类新场景。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 App 通过 Surface 画图；知道 WMS 管窗口、SurfaceFlinger 合成；知道 BufferQueue 是生产消费队列 | 不看本文能说出「画布句柄（图层）和绘制入口是两样东西，图层归系统裁决」 | 答不出先补 `wms/02_window_add` 的 relayout 入口与 `sf/04_buffer_queue` |
| 最近发展区（借力可学会） | `relayout` 跨进程链路（`relayoutWindow` → `Session.relayout` → `WMS.relayoutWindow` → `createSurfaceControl` → `WindowStateAnimator.createSurfaceLocked` → `new WindowSurfaceController` → `Builder.build`）、`SurfaceControl`/`Surface`/`BLASTBufferQueue` 三者关系、`isSameSurfaceControl` 的 update/重建分支、`destroy` 是 `t.remove` 事务、`mergeWithNextTransaction` 按 `frameNumber` 绑帧、`mUseBLAST` 与 `PRIVATE_FLAG_USE_BLAST` 双开关、result 位掩码 `RELAYOUT_RES_SURFACE_CHANGED` | 借助 2.1-2.6 代码锚点与 2.6 状态图，能复述首次创建、尺寸变化、销毁三条路径 | 先看 1.4 图与 2.6 状态图 → 顺 2.1-2.6 读码 → 合上文档画「两进程三角色」→ 卡壳处回看对应行 |
| 超出当前区（暂不要求） | `BLASTBufferQueue.cpp` native 队列实现、`SurfaceControl.Builder.build` 落到 SF Layer 的内部流程、HWUI/Skia 绘制管线、HWC 合成交互 | 知道属于 native GUI/HWUI/SF 边界即可，不要求改 | 读第 6 章边界说明；后续看 `sf/02_display_pipeline`、`sf/04_buffer_queue` |

**先行组织者（读前 30 秒）**：把窗口 Surface 想成「装修一套房」——系统（WMS）是物业，只允许它给每户发「门牌/产权证」（`SurfaceControl`），App 不能自己钉一个门牌；拿到产权证后，App 自建一条「进料传送带」（`BLASTBufferQueue`），把「装修通知单」（事务）和「材料箱」（buffer）绑在一起送进工地（SF），保证通知单和材料箱永远同一批到达；尺寸变了只需让传送带改宽（`update`），只有产权证本身换了才拆掉重建。

**本专题 3 个代码锚点（记住这 3 处，Surface 主链就散不了）**：
1. `ViewRootImpl.java` 行 8252 的 `mWindowSession.relayout(...)` 与 `Session.java` 行 267 转发 `mService.relayoutWindow`：跨进程申请的唯一入口。
2. `WindowManagerService.java` 行 2743-2768 的 `createSurfaceControl`（行 2752 `winAnimator.createSurfaceLocked()`、行 2757 `getSurfaceControl(outSurfaceControl)`）：系统侧创建并回填句柄。
3. `ViewRootImpl.java` 行 2177-2201 的 `updateBlastSurfaceIfNeeded`（行 2182 `isSameSurfaceControl`、行 2183 `update`、行 2194 `new BLASTBufferQueue`、行 2200 `transferFrom`）：App 侧 Surface 可绘制的关键时刻。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `SurfaceControl`、`Transaction`、`BLASTBufferQueue` 这些词，讲清「App 的画布从哪来、尺寸变了怎么办、怎么没了」。

**我的 30 秒人话版**：
> App 要往屏幕上画东西，不能自己造画布，得先向系统申请。系统（WMS）统一决定每个窗口在屏幕上的位置和前后顺序，所以由它来发「画布产权证」（图层句柄）。App 拿到产权证后，自己搭一条「带通知单的传送带」（`BLASTBufferQueue`）：每次画完一帧，把这一帧连同「这帧生效时的属性修改」一起送进合成部门，保证「说的」和「画的」永远同一批生效。窗口大小变了，如果产权证没变，只让传送带改尺寸就行，不用拆了重来；只有产权证换了（窗口重建）才需要重建传送带。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「产权证到底是什么」 | `WindowSurfaceController.java` 行 79-111 构造函数用 `SurfaceControl.Builder`（行 91-99）组装、行 101-105 判定 BLAST、行 108 `b.build()`；`WindowManagerService.java` 行 2757 `getSurfaceControl(outSurfaceControl)` 回填 | `SurfaceControl` 是 system_server 侧创建的 SF 图层句柄，经 `relayout` 的 out 参数跨进程拷贝回 App（行 288 `copyFrom`） |
| 「传送带为什么能把通知单和材料绑一起」 | `BLASTBufferQueue.java` 行 147-149 `mergeWithNextTransaction`（native 行 148），`ViewRootImpl.java` 行 10977-10978 按 `frameNumber` 调用 | 事务挂到指定帧号，随该帧 buffer 一起提交给 SF，消除「属性与画面错帧」 |
| 「尺寸变了怎么不重建」 | `ViewRootImpl.java` 行 2182 `isSameSurfaceControl`（`BLASTBufferQueue.java` 行 177-179）→ 行 2183 `mBlastBufferQueue.update(...)` → 行 128 `nativeUpdate` | 同一个 `SurfaceControl` 只更新宽高/格式；行 2192-2195 只有 `SurfaceControl` 真换了才 `destroy` + `new`，避免重置队列和 EGL 资源重建 |

**本轮过关标准**：合上文档，能用「物业发产权证 → App 搭带通知单的传送带 → 改尺寸只改带宽 → 换证才重建」讲清生命周期，并说出为什么 App 不能自己 `new SurfaceControl`。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 4 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`SurfaceControl` 和 `Surface` 到底差在哪？一个窗口有几个？
   - **答**：`SurfaceControl` 是系统侧图层句柄（`WindowSurfaceController.java` 行 108 创建），控制层级/位置/可见性；`Surface` 是 App 侧绘制入口，由 `BLASTBufferQueue.createSurface()`（行 72-74 `nativeGetSurface`）产生，经 `ViewRootImpl.java` 行 2200 `mSurface.transferFrom(blastSurface)` 绑定。通常一个 `WindowState` 对应一个 `SurfaceControl` + 一个 `BLASTBufferQueue` + 一个 `Surface`。
   - **源码证据**：第 2.6 节、Q6。
2. **追问**：`relayoutWindow` 为什么要拿 `mGlobalLock`，并且创建 SurfaceControl 要在 surface placement 之前？
   - **答**：行 2344 持锁让所有窗口布局/层级裁决串行；注释行 2512 说明必须先有 SurfaceControl 才能参与布局，否则 `WindowState.isGoneForLayout()` 无法通过，布局会被跳过。行 2345 `windowForClientLocked` 还校验 `(session, client)` 归属。
   - **源码证据**：第 2.3 节、Q7、第 5 章第 4 步。
3. **追问**：BLAST 的开关有几层？为什么两侧必须一致？
   - **答**：系统侧 `WindowManagerService.java` 行 1264-1265 从 `Settings.Global.DEVELOPMENT_USE_BLAST_ADAPTER_VR` 读 `mUseBLAST`（字段行 670），窗口还需 `PRIVATE_FLAG_USE_BLAST`（`WindowSurfaceController.java` 行 101-102）才 `setBLASTLayer()`（行 105）；App 侧 `ViewRootImpl.useBLAST()`（行 11002）受 `forceDisableBLAST`（行 10998）控制。不一致会导致事务与帧走不同通道，出现时序错乱。
   - **源码证据**：第 2.5 节、Q2 追问、Q8。
4. **追问**：销毁 Surface 到底做了什么？`hide` 和 `destroy` 有什么区别？
   - **答**：`WindowSurfaceController.destroy`（行 137-150）关键是行 142 `t.remove(mSurfaceControl)`，向 SF 提交移除图层事务，行 147-148 只是收尾；`hide`（行 113-135）只做 `transaction.hide`（行 127），图层仍保留可复用；App 侧对应 `ViewRootImpl.destroySurface`（行 2235-2251）还会清理 `mSurface`/`mSurfaceControl` 并 `mBlastBufferQueue.destroy()`（行 2244）。
   - **源码证据**：第 2.5 节表格、Q3。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「Surface 是 App 自己创建的」→ 错。`SurfaceControl` 由 WMS 在 `build()`（行 108）创建，App 只通过 relayout 拿句柄。
- **反例 2**：「BLAST 就是 BufferQueue 改了个名字」→ 错。核心是事务随帧提交（`mergeWithNextTransaction` 行 147），是机制性改进。
- **反例 3**：「尺寸变化会重建 BBQ」→ 错。同 `SurfaceControl` 只 `update`（行 2183），换 `SurfaceControl` 才重建（行 2192-2195）。
- **反例 4**：「`destroy` 就是 `mSurfaceControl = null`」→ 错。关键是 `t.remove`（行 142）向 SF 提交 remove 事务。
- **反例 5**：「全局 BLAST 开关开了就一定用 BLAST」→ 错。还要窗口有 `PRIVATE_FLAG_USE_BLAST`（行 102）且 App 侧 `useBLAST()`（行 11002）为真。
- **边界**：`LOCAL_LAYOUT` 分支（`ViewRootImpl.java` 行 8217）可把部分布局计算下沉 App 侧（`computeFrames` 行 8242），但 `SurfaceControl` 仍必须走 WMS；`WindowStateAnimator.java` 行 741 是销毁的调用方。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `relayout` 四跳（行 8252 → 行 267 → 行 2333 → 行 2752），或以为 `Session` 做了窗口决策 → 回看 2.1-2.3、Q1。
2. 分不清 `SurfaceControl` 与 `Surface`，或把 `hide` 与 `destroy` 说混 → 回看 2.5、2.6、Q3、Q6。
3. 讲不清 update/重建分支（行 2182/2183/2192/2194）或事务绑帧（行 147-149）→ 回看 2.6、第 3.2 节、Q2、Q4。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用三句话 + 一张手绘板书讲清 Surface 生命周期与 BLAST，并能迁移到其他「跨进程资源所有权 + 渐进式开关」的场景。

**三句话压缩版**：
1. **是什么**：窗口 Surface 横跨两个进程——WMS 在 `mGlobalLock` 下创建并回填系统图层句柄 `SurfaceControl`，App 侧用 `BLASTBufferQueue` 把它包装成可绘制的 `Surface`；BLAST 把事务与帧绑定（行 147-149）。
2. **怎么走**：`ViewRootImpl.relayoutWindow`（行 8179/8252）→ `Session.relayout`（行 258/267）→ `WMS.relayoutWindow`（行 2333，持锁行 2344）→ `createSurfaceControl`（行 2516/2743）→ `createSurfaceLocked`（行 2752/296）→ `new WindowSurfaceController`（行 335）→ `Builder.build`（行 108）→ 回填（行 2757）；App 侧 `updateBlastSurfaceIfNeeded`（行 2177）→ `isSameSurfaceControl`（行 2182）→ `update`（行 2183）或 `destroy`+`new`（行 2192/2194）→ `createSurface`（行 2197）→ `transferFrom`（行 2200）。
3. **为什么/边界**：WMS 统一裁决层级与可见性，BLAST 消除事务与帧错峰，双开关（`mUseBLAST` 行 1264 + `PRIVATE_FLAG_USE_BLAST` 行 102）保证可回退；native BLASTBufferQueue、SF 合成与 HWUI 属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 中间画一条进程边界：左侧 App 写 `ViewRootImpl.relayoutWindow 8179 → relayout 8252 → updateBlastSurfaceIfNeeded 2177 → BLASTBufferQueue 2194 → Surface 2200`。
- 右侧 system_server 写 `Session.relayout 258/267 → WMS.relayoutWindow 2333（mGlobalLock 2344）→ createSurfaceControl 2743 → createSurfaceLocked 296 → WindowSurfaceController 335 → Builder.build 108（setBLASTLayer 105）`。
- 跨越边界画 `relayout outSurfaceControl` 去、`getSurfaceControl 2757 copyFrom` 回。
- 底部画 BLAST 三角：`SurfaceControl`（系统句柄）、`BLASTBufferQueue`（事务+帧）、`Surface`（App 绘制），标 `mergeWithNextTransaction 147`。

**迁移题（换场景仍用同一框架）**：
- 问题：如果某个窗口在 `dumpsys SurfaceFlinger --list` 里一直看不到它的 Layer，按本文框架怎么排查？
- 参考思路：先看 `dumpsys window` 该窗口 `mHasSurface`（由行 340 设置）与 `relayoutWindow` 是否走到 `shouldRelayout`（行 2514）→ `createSurfaceControl`（行 2516）；再查 `createSurfaceLocked` 是否抛异常（行 349-357 的 OutOfResources/Exception 分支，logcat 搜 `WM_SHOW_SURFACE_ALLOC`）；再核对 `mUseBLAST` 开关值（`settings get global development_use_blast_adapter_vr`，行 1264）与窗口 flag（行 102）；最后确认 App 侧 `updateBlastSurfaceIfNeeded`（行 2177）是否因 `mSurfaceControl.isValid()` 为假提前返回。
- **参考思路的正确性提示**：具体故障需以现场 dumpsys 与 logcat 为准，本文行号只对应本基线。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「App relayout → Session → WMS → WindowSurfaceController → 回填 → BBQ → Surface」链路并标出四跳行号（8252/267/2516/2752）。
2. 解释为什么尺寸变化不重建 BBQ，以及 `mergeWithNextTransaction` 如何解决事务与帧的时序问题。
3. 给定「窗口旋转后闪一下旧画面或渲染资源重建」，用 `computeSurfaceSize`（行 8278）、`surfaceControlChanged`（行 8283-8284）、`ThreadedRenderer.pause()`（行 8287）与 `transferFrom`（行 2200）给出排查顺序。

**回到原文补课路径**：
- 创建链路：回看 2.1-2.4、第 3.1 节、Q1。
- SurfaceController 与销毁：回看 2.5、Q3、Q6。
- BLAST 与事务绑帧：回看 2.6、第 3.2 节、Q2/Q4/Q8。
- 边界与调试：回看第 5、6、8 章；衔接 `wms/05_animation`、`sf/04_buffer_queue`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
