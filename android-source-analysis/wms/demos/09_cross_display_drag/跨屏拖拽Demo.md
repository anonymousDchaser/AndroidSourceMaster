# WMS Demo 09：跨屏拖拽（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/09_drag_accessibility` ｜ 机制基础：`wms/02`、`wms/03`，以及 InputDispatcher 的按屏触摸状态机
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK + 厂商车机定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DragDropController.java`、`DragState.java`、`DragInputEventReceiver.java`、`WindowManagerInternal.java`、`Session.java`、`WindowState.java`、`DisplayContent.java`、`RootWindowContainer.java`，以及 `frameworks/base/core/java/android/view/View.java`、`MotionEvent.java`
> 一句话摘要：AOSP 的拖拽是 **一个 DragState 绑定一个 DisplayContent + 一个 displayId 在构造时写死的输入通道 + 一个挂在发起屏 overlay 上的影子层**。跨屏不是“把坐标改大”，而是把这三样一起换归属，并且在 InputDispatcher 的按屏触摸状态机里保住这条手势。

---

## 一、场景与需求

### 1.1 手机视角

手机的“跨屏拖拽”多数发生在**同一块逻辑 Display 内部**：分屏两个 Task 同属一个 displayId；折叠屏展开只是配置变化；HDMI 投屏是另一块 display，但很少要求手指从手机拖到电视。真实诉求是分屏左右应用之间拖图片/文字不弹分享面板、折叠过程中影子不跳变。

### 1.2 车机 / DVR 视角

车机屏幕角色固定，跨屏诉求更强，边界也更硬：

| 屏 | 角色 | 可拖出 | 可接收 | 关键约束 |
|---|---|---|---|---|
| 中控 | 主交互 | 音乐、导航目的地、联系人 | 副驾分享的地址、媒体 | 完整 SystemUI |
| 仪表 | 功能安全 | **不允许拖出** | 不允许第三方内容进入 | 报警、车速不能被遮挡 |
| 副驾 | 娱乐 | 视频、歌单、网址 | 中控拖来的媒体卡片 | 独立 TDA、独立账号 |
| DVR 预览 | 影像 | 不允许拖出 | 不允许拖入 | 隐私与取证 |

因此本文把场景分两类：**中控 ↔ 副驾**允许拖拽，要求影子跟手、目标高亮、松手即达；**仪表 ↔ 中控**不建议用 UI 拖拽，走数据通道（CarProperty / Binder / 共享 ViewModel），原因见 3.5，不是做不到，而是功能安全与法规不允许把仪表内容拖走。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 影子拖到副屏就消失 | 手指过去，影子停在原屏边缘 | 影子层 reparent 到发起屏 overlay 后不再更新 |
| 新屏窗口不亮 | 目标 View 收不到 `ACTION_DRAG_STARTED` | 新屏窗口不在 `mNotifiedWindows` |
| 松手没有 DROP | 目标 View 无反应 | 输入通道 displayId 仍是旧屏 |
| 拖到一半触摸失灵 | 旧屏能动，新屏无响应 | 旧 InputInterceptor 未拆，触摸焦点未转移 |
| 影子位置偏移 | 影子比手指偏一个状态栏高度 | 新旧屏坐标系与 `translateToWindowX/Y` 基准不同 |

### 1.4 可量化验收指标

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 跨屏迁移成功率 | 100% | 连续 100 次屏 0 拖到屏 1，全部产生 DROP |
| 影子跟手误差 | ≤ 8 px | 高速拍照对比影子中心与手指中心 |
| 迁移耗时 | P95 ≤ 50 ms | `atrace` 抓 `handleMotionEvent` 到 `setPosition` 提交 |
| 目标屏高亮 | ≤ 100 ms | `ACTION_DRAG_STARTED` 到目标 View 重绘 |
| 旧屏残留 | 0 | 迁移后旧屏窗口必须收到 `ACTION_DRAG_ENDED` |
| 触摸丢失 | 0 次 | 迁移后连续移动 3 秒不中断 |

### 1.5 三层分工

跨屏拖拽横跨三个子系统，排错先判断是哪一层没跟上：

| 层 | 负责 | 关键对象 | 失败表现 |
|---|---|---|---|
| WMS | 拖拽状态、影子层、窗口通知 | `DragState`、`DragDropController`、`DisplayContent` | 影子不迁移、目标不亮、无 DROP |
| InputDispatcher | 触摸流归属、焦点转移 | `InputWindowHandle.displayId`、`mTouchStatesByDisplay` | 手指过去但事件还在旧屏 |
| SurfaceFlinger | 图层合成与显示 | `SurfaceControl` 父子关系、layerStack | 影子挂在旧屏 overlay |

本篇只改 WMS 与输入通道接线，不改 DragEvent 协议，也不改 SF 合成。SF 侧跨屏合成见 `sf/demos/03_multidisplay`。

---

## 二、AOSP 原生实现全景

### 2.1 角色分层

```mermaid
graph TD
    APP[应用 View.startDragAndDrop] --> SESSION[Session.performDrag]
    SESSION --> DDC[DragDropController.performDrag]
    DDC --> DS[DragState 一次拖拽状态]
    DS --> DC[DisplayContent 发起屏]
    DS --> II[InputInterceptor 输入通道]
    II --> IMS[InputManagerService]
    IMS --> ID[InputDispatcher 按屏触摸状态]
    DS --> SC[SurfaceControl 拖拽影子]
    SC --> OVL[发起屏 Overlay 层]
    DDC --> WS[WindowState 目标窗口]
    WS --> EV[DragEvent 分发]
```

记住三件事：**DragState 是“一次拖拽”的唯一状态机**，不是每屏一个；**输入通道是方向盘**，其 `InputWindowHandle` 在构造时写入 displayId；**影子层只认父节点**，父节点换了它就跟到新屏。

### 2.2 起点：View.startDragAndDrop

应用只调一个方法，但它做了三件事：准备 ClipData、创建影子 Surface、把 Surface 通过 Binder 交给 system_server。影子 Surface 的父节点是应用窗口（`View.java` 行 27500-27506 的 `setParent(root.getSurfaceControl())`），`performDrag` 之后才被 WMS reparent 到屏幕 overlay，因此迁移不需要应用重绘。

方法入口在 `View.java` 行 27429，最终调用 `mAttachInfo.mSession.performDrag(...)`（行 27518-27520）。`DRAG_FLAG_GLOBAL` 在行 5035（`1 << 8`），`DRAG_FLAG_GLOBAL_URI_READ` 在行 5042（复用 `Intent.FLAG_GRANT_READ_URI_PERMISSION`），`DRAG_FLAG_OPAQUE` 在行 5075，`DRAG_FLAG_ACCESSIBILITY_ACTION` 在行 5083。**影子大小由 `DragShadowBuilder` 决定，不是 WMS 决定**，所以“影子大小不对”先查 App 的 builder。

### 2.3 WMS 入口：performDrag 把状态钉在发起屏

```java
// frameworks/base/services/core/java/com/android/server/wm/DragDropController.java 行 150-183
                    mDragState = new DragState(mService, this, token, surface, flags, winBinder);
                    surface = null;
                    mDragState.mPid = callerPid;
                    mDragState.mUid = callerUid;
                    mDragState.mOriginalAlpha = alpha;
                    mDragState.mToken = dragToken;
                    mDragState.mDisplayContent = displayContent;
                    mDragState.mData = data;

                    if ((flags & View.DRAG_FLAG_ACCESSIBILITY_ACTION) == 0) {
                        final Display display = displayContent.getDisplay();
                        if (!mCallback.get().registerInputChannel(
                                mDragState, display, mService.mInputManager,
                                callingWin.mInputChannel)) {
                            Slog.e(TAG_WM, "Unable to transfer touch focus");
                            return null;
                        }

                        final SurfaceControl surfaceControl = mDragState.mSurfaceControl;
                        mDragState.broadcastDragStartedLocked(touchX, touchY);
                        mDragState.mThumbOffsetX = thumbCenterX;
                        mDragState.mThumbOffsetY = thumbCenterY;

                        final SurfaceControl.Transaction transaction = mDragState.mTransaction;
                        transaction.setAlpha(surfaceControl, mDragState.mOriginalAlpha);
                        transaction.show(surfaceControl);
                        displayContent.reparentToOverlay(transaction, surfaceControl);
```

这是整篇的“病因”，逐条拆：

1. `displayContent` 来自发起窗口（行 140），行 156 写进 `mDragState.mDisplayContent`。**全仓库只有这一处赋值**，`grep 'mDisplayContent ='` 在 `DragState.java` 与 `DragDropController.java` 中只命中它。
2. 输入通道绑定发起屏：`registerInputChannel` 默认实现先 `state.register(display)`，再用 `display` 构造 `InputWindowHandle`，displayId 在此刻固定。
3. 影子 reparent 到发起屏 overlay（行 183）。父节点是 `DisplayContent` 的 overlay，不是应用窗口；不换父节点，影子永远画在发起屏。
4. `DragState.java` 行 124-127 的字段注释说“去了别的屏会更新”，**但代码没做**。注释是设计意图，不是实现。
5. 行 138 有官方 TODO：`// !!! TODO(multi-display): support other displays`。AOSP 承认多屏没做完，扩展点留在 `IDragDropCallback`。

另外 `performDrag` 行 121-126 会检查 `callingWin.canReceiveTouchInput()`（实现 `WindowState.java` 行 3320-3329），不满足就拒绝。**发起前提是“窗口当前能接收触摸”**，不是“有悬浮窗权限”。

### 2.4 输入通道：displayId 在构造时写死

```java
// frameworks/base/services/core/java/com/android/server/wm/DragState.java 行 354-378
        InputInterceptor(Display display) {
            mClientChannel = mService.mInputManager.createInputChannel("drag");
            mInputEventReceiver = new DragInputEventReceiver(mClientChannel,
                    mService.mH.getLooper(), mDragDropController);

            mDragApplicationHandle = new InputApplicationHandle(new Binder(), "drag",
                    DEFAULT_DISPATCHING_TIMEOUT_MILLIS);

            mDragWindowHandle = new InputWindowHandle(mDragApplicationHandle,
                    display.getDisplayId());
            mDragWindowHandle.name = "drag";
            mDragWindowHandle.token = mClientChannel.getToken();
            mDragWindowHandle.layoutParamsType = WindowManager.LayoutParams.TYPE_DRAG;
            mDragWindowHandle.dispatchingTimeoutMillis = DEFAULT_DISPATCHING_TIMEOUT_MILLIS;
            mDragWindowHandle.ownerPid = Process.myPid();
            mDragWindowHandle.ownerUid = Process.myUid();
            mDragWindowHandle.scaleFactor = 1.0f;

            // The drag window cannot receive new touches.
            mDragWindowHandle.touchableRegion.setEmpty();
```

四个要点：

- `new InputWindowHandle(mDragApplicationHandle, display.getDisplayId())`（行 362-363）的 displayId 是构造参数，**没有 setter**。换屏只能新建 Interceptor。
- `touchableRegion.setEmpty()`（行 378）：拖拽输入层只接“已转移过来的触摸”，不参与 hit test，否则会盖住目标窗口，DROP 永远投不进去。
- 输入窗口保持可聚焦（行 371-375 的注释），用于 ESC 取消；但**窗口焦点不变**，变的只是触摸焦点。
- 构造函数末尾暂停所有屏旋转（行 380-384），`tearDown` 里 resume（行 397-401）。**必须成对调用**，否则拖拽结束后屏幕转不动。

`register(Display)` 行 416-424：先 `display.getRealSize(mDisplaySize)`，再 `new InputInterceptor(display)`，最后 `showInputSurface()`。`mDisplaySize` 决定输入层裁剪与回弹动画边界，迁移时必须重新取新屏尺寸。

### 2.5 事件协议：GLOBAL 不是权限，是可见范围

```java
// frameworks/base/services/core/java/com/android/server/wm/DragState.java 行 500-524 节选
    private boolean isValidDropTarget(WindowState targetWin, boolean containsAppExtras,
            boolean interceptsGlobalDrag) {
        if (targetWin == null) {
            return false;
        }
        final boolean isLocalWindow = mLocalWin == targetWin.mClient.asBinder();
        if (!isLocalWindow && !interceptsGlobalDrag && containsAppExtras) {
            return false;
        }
        if (!targetWin.isPotentialDragTarget(interceptsGlobalDrag)) {
            return false;
        }
        if ((mFlags & View.DRAG_FLAG_GLOBAL) == 0 || !targetWindowSupportsGlobalDrag(targetWin)) {
            // Drag is limited to the current window.
            if (!isLocalWindow) {
                return false;
            }
        }
        return interceptsGlobalDrag || mCrossProfileCopyAllowed
                || mSourceUserId == UserHandle.getUserId(targetWin.getOwningUid());
    }
```

三个常见误解：

1. **`DRAG_FLAG_GLOBAL` 不是 Android 权限**，只是允许拖拽跨出 `mLocalWin`；没有它，行 514-519 直接拒绝非本窗口目标。
2. **真正需要授权的是 URI**：行 307-316 只有 `GLOBAL + URI_READ/WRITE` 才构造 `DragAndDropPermissionsHandler`，否则目标只能拿文本。
3. **跨 Profile 靠用户限制**：`mCrossProfileCopyAllowed` 在行 442 由 `DISALLOW_CROSS_PROFILE_COPY_PASTE` 决定，行 521-523 是最后判定。

`targetWindowSupportsGlobalDrag`（行 526-531）还要求目标 Activity 的 targetSdk ≥ N，老应用收不到全局拖拽。

### 2.6 影子移动：只改位置，不看 displayId

```java
// frameworks/base/services/core/java/com/android/server/wm/DragState.java 行 596-612
    void updateDragSurfaceLocked(boolean keepHandling, float x, float y) {
        if (mAnimator != null) {
            return;
        }
        mCurrentX = x;
        mCurrentY = y;

        if (!keepHandling) {
            return;
        }

        // Move the surface to the given touch
        if (SHOW_LIGHT_TRANSACTIONS) {
            Slog.i(TAG_WM, ">>> OPEN TRANSACTION notifyMoveLocked");
        }
        mTransaction.setPosition(mSurfaceControl, x - mThumbOffsetX, y - mThumbOffsetY).apply();
```

这是“影子不跨屏”的直接原因：**只做 `setPosition`，没有 display 参数，也没有 reparent**；坐标是当前 DisplayContent 的局部坐标，不是全局坐标；`mAnimator != null` 时直接返回，回弹动画期间不跟手；`.apply()` 异步提交，真正生效在 SF 下一帧。

`DragDropController.handleMotionEvent`（行 290-300）也只做一件事：把坐标转给 `updateDragSurfaceLocked`。**它连 displayId 都没有**，所以原生没有“手指换屏了”的判定点。

### 2.7 端到端时序

```mermaid
sequenceDiagram
    participant APP as 应用进程
    participant SESS as Session
    participant DDC as DragDropController
    participant DS as DragState
    participant II as InputInterceptor
    participant IMS as InputManagerService
    participant ID as InputDispatcher

    APP->>SESS: performDrag 携带 SurfaceControl 与 flags
    SESS->>DDC: performDrag 进入 system_server
    DDC->>DS: new DragState 并绑定 mDisplayContent
    DDC->>II: register 发起屏
    II->>IMS: createInputChannel
    IMS->>ID: 注册 drag 输入窗口 displayId 固定
    DDC->>IMS: transferTouchFocus 从应用窗口到 drag 通道
    DDC->>DS: broadcastDragStartedLocked
    DS-->>APP: ACTION_DRAG_STARTED
    DS->>DS: setPosition 移动影子
    DS-->>APP: ACTION_DROP 与 ACTION_DRAG_ENDED
```

注意第 7 步：**触摸焦点转移发生在 `performDrag` 内部**，不是 `handleMotionEvent`。默认实现在 `WindowManagerInternal.IDragDropCallback.registerInputChannel`（行 306-311）：先 `state.register(display)`，再 `service.transferTouchFocus(source, state.getInputChannel(), true)`；`InputManagerService.transferTouchFocus` 实参在行 1781-1784。

### 2.8 原生为什么跨不了屏：五条硬事实

| 事实 | 源码依据 | 后果 |
|---|---|---|
| 拖拽状态只绑一个 DisplayContent | `DragDropController.java` 行 156，全仓库仅此一处 | 换屏后状态仍认为自己在旧屏 |
| 输入 handle 的 displayId 构造时固定 | `DragState.java` 行 362-363 | 新屏事件进不了 drag 通道 |
| 影子父节点是发起屏 overlay | `DragDropController.java` 行 183 | 画面留在旧屏 |
| 输入层也挂在发起屏 overlay | `DragState.java` 行 168 | 新屏没有输入消费层 |
| 触摸状态按 displayId 分组 | `InputDispatcher.cpp` 行 2053、2524 | 换 displayId 等于换流，旧流被取消 |

最后一条最容易被忽略：`InputDispatcher` 的 `mTouchStatesByDisplay` 是以 displayId 为 key 的 map。**一条手势从 DOWN 到 UP 属于同一个 displayId**；新 displayId 的事件会被当成另一块屏上的新手势，旧屏那条走 cancel。所以跨屏在输入层的本质是：**要么让同一条流继续投给 drag 通道，要么在换屏瞬间把触摸焦点转过去**。

---

## 三、原生能力边界

### 3.1 能做什么

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 同屏跨应用拖拽 | `DragState.java` 行 500-524 | 带 `DRAG_FLAG_GLOBAL` 即可 |
| 跨进程 URI 授权 | `DragState.java` 行 307-316 | `DRAG_FLAG_GLOBAL_URI_READ/WRITE` |
| 拖拽影子自绘 | `View.java` 行 27499-27506 | App 提供 Surface |
| 拖拽期间转移触摸焦点 | `WindowManagerInternal.java` 行 306-311 | `transferTouchFocus` |
| 拖拽期间暂停旋转 | `DragState.java` 行 380-384 | 防止旋转打断手势 |

### 3.2 做不到什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 手指跨屏后自动迁移影子 | `DragDropController.java` 行 290-300 | `handleMotionEvent` 没有 displayId |
| 自动把输入通道换到新屏 | `DragState.java` 行 362-363 | displayId 是构造参数 |
| 自动通知新屏窗口 | `DragDropController.java` 行 156 | 只广播给发起屏的 `mNotifiedWindows` |
| 跨屏保持同一条触摸流 | `InputDispatcher.cpp` 行 2053、2524 | 触摸状态按 displayId 分组 |

### 3.3 为什么边界在这里

拖拽的设计目标是“**一次手势只属于一块屏**”：影子是屏幕级 overlay，输入是屏幕级通道，事件是屏幕级广播。代价是跨屏困难，收益是**状态简单、可判定、不会出现影子在两块屏各画一半**。AOSP 把扩展点留在 `IDragDropCallback`（`WindowManagerInternal.java` 行 305），而不是把 displayId 做成可变字段，说明官方也认为迁移应由策略层决定。**我们要做的不是改协议，而是补上“换归属”这一步**。

### 3.4 本基线命名纠正

| 常见写法 | 本基线实际 | 说明 |
|---|---|---|
| `DragState.mDisplayId` | **不存在** | display 信息在 `mDisplayContent`（行 127） |
| `DragState.mCrossProfile` | **不存在** | 实际是 `mCrossProfileCopyAllowed`（行 105、442） |
| `handleMotionEvent` 带 displayId | 原生只有 **3 个参数**（行 290） | displayId 是本 Demo 新增 |
| `mDisplayContent` 随跨屏更新 | **注释这么写，代码没做** | 全仓库仅 `DragDropController.java` 行 156 赋值 |

### 3.5 车机“仪表拖到中控”的可行性边界

分三种硬件形态：**单逻辑 Display 拼接**时 `getDisplayId()` 不变，原生拖拽天然可用，不需要本 Demo；**双物理屏 + 单触摸屏**仍是它的变体；**双物理屏 + 双触摸屏**时一根手指无法跨屏，因为手势从 DOWN 起就绑定了设备所属 display，只能两段式交互。即便强行迁移，也不建议让仪表内容可拖出：仪表是安全关键区域，内容外流有法规与责任问题，正确做法是数据接力。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：三种跨屏路径

| 方案 | 做法 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. 合并逻辑屏 | 两块物理屏拼成一个 DisplayContent | 零 WMS 改动，天然可用 | 失去按屏隔离 | 座舱单 SoC 单 Android |
| B. 拖拽迁移 | 换 `mDisplayContent`、重建输入通道、reparent 影子 | 保留双屏隔离，体验最好 | 改核心类，需处理触摸流 | 中控 ↔ 副驾 |
| C. 数据接力 | 拖拽只做本地手势，跨屏用 Binder 传数据 | 最安全稳定 | 没有影子跟手的连续感 | 仪表 ↔ 中控，DVR |

**选 B 用于娱乐屏流转，选 C 用于安全关键屏**。两者不冲突：同一台车可以中控↔副驾用 B，仪表↔中控用 C。

### 4.2 方案对比二：迁移逻辑放哪

| 注入点 | 改动量 | 可控性 | 风险 |
|---|---|---|---|
| `DragDropController.handleMotionEvent` | 中 | 能拿到每次 MOVE 与坐标 | 需加 displayId |
| `DragInputEventReceiver` | 中 | 能拿到 `getDisplayId` | 只做转发 |
| 改 `InputDispatcher` | 大 | 能从输入层保住触摸流 | Native 改动，升级成本最高 |

**选 Receiver 传 displayId + Controller 判定 + DragState 执行迁移**。Native 不动，逻辑集中在 WMS，属性可关。

### 4.3 选定架构

```mermaid
graph TD
    PROP[属性 persist.sys.wms.demo.crossdrag] --> POL[CrossDisplayDragPolicy]
    RECV[DragInputEventReceiver 读 getDisplayId] --> DDC[DragDropController.handleMotionEvent]
    DDC --> CTRL[CrossDisplayDragController 判定]
    CTRL --> POL
    CTRL --> DS[DragState.migrateToDisplayLocked]
    DS --> OLD[旧屏窗口收 DRAG_ENDED]
    DS --> TI[transferTouchFocus 旧通道到新通道]
    DS --> IS[重建输入层到新屏 overlay]
    DS --> RP[影子 reparent 到新屏]
    DS --> BC[broadcastDragStartedLocked 新屏]
    BC --> TGT[新屏目标窗口高亮]
```

迁移必须按顺序做，顺序错了就会出现旧屏卡住、新屏收不到：**先给旧屏发 `ACTION_DRAG_ENDED`，再建新通道并 transferTouchFocus，然后异步销毁旧通道，接着换输入层与影子父节点，最后向新屏窗口广播 `ACTION_DRAG_STARTED`**。

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| 拖拽延迟 | 每次 MOVE 多一次属性与 display 判定 | 高刷屏掉帧 | 属性缓存，displayId 相同直接返回 |
| 输入稳定性 | 重建输入通道 | 通道泄漏、触摸丢失 | 旧通道必须 tearDown，新通道先 transfer |
| 旋转 | 构造 pause、tearDown resume | 拖拽后屏幕转不动 | 成对调用，异常分支也 resume |
| 安全 | 影子跨屏 | 敏感内容拖到不可信屏 | 目标 display 白名单 |
| 升级 | 改 WMS 核心类 | OTA 合并冲突 | 逻辑集中在新文件 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.wms.demo.crossdrag.enable` | 0 | 总开关，0 时与原生逐行等价 |
| `persist.sys.wms.demo.crossdrag.debug` | 0 | 打开迁移日志 |
| `persist.sys.wms.demo.crossdrag.displays` | 空 | 允许作为目标屏的 displayId 列表，如 `1,2` |
| `persist.sys.wms.demo.crossdrag.block_source` | 空 | 禁止作为拖拽源的 displayId，如 `1` 表示仪表不可拖出 |

### 5.2 策略类 CrossDisplayDragPolicy

放到 `frameworks/base/services/core/java/com/android/server/wm/CrossDisplayDragPolicy.java`。

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/CrossDisplayDragPolicy.java
// 约束：在持有 mGlobalLock 时被调用，只允许读属性，禁止 Binder 与文件 IO。
package com.android.server.wm;

import android.os.SystemProperties;
import android.util.Slog;

final class CrossDisplayDragPolicy {
    private static final String TAG = "WmsDemoCrossDrag";
    private static final String PROP_ENABLE = "persist.sys.wms.demo.crossdrag.enable";
    private static final String PROP_DEBUG = "persist.sys.wms.demo.crossdrag.debug";
    private static final String PROP_DISPLAYS = "persist.sys.wms.demo.crossdrag.displays";
    private static final String PROP_BLOCK = "persist.sys.wms.demo.crossdrag.block_source";

    private CrossDisplayDragPolicy() {}

    static boolean enabled() {
        return SystemProperties.getBoolean(PROP_ENABLE, false);
    }

    static boolean debug() {
        return enabled() && SystemProperties.getBoolean(PROP_DEBUG, false);
    }

    /** 目标屏白名单；源黑名单用于仪表、DVR 预览等只进不出的屏。 */
    static boolean isAllowedTarget(int displayId) {
        return enabled() && displayId >= 0 && listContains(PROP_DISPLAYS, displayId);
    }

    static boolean isBlockedSource(int displayId) {
        if (!enabled() || !listContains(PROP_BLOCK, displayId)) {
            return false;
        }
        Slog.w(TAG, "drag source blocked on display " + displayId);
        return true;
    }

    private static boolean listContains(String prop, int displayId) {
        for (String s : SystemProperties.get(prop, "").split(",")) {
            try {
                if (displayId == Integer.parseInt(s.trim())) {
                    return true;
                }
            } catch (NumberFormatException ignored) {
                // 属性写错时忽略该项
            }
        }
        return false;
    }
}
```

设计要点：**只读属性、不做权限判断**，权限仍由原生 `isValidDropTarget` 与 URI 授权负责；**目标白名单而非黑名单**，车机屏幕数量固定，白名单更安全；**源黑名单**用于仪表、DVR 预览这类只进不出的屏。属性解析在每次 MOVE 都做一次 `split`，量很小；如果产品对延迟敏感，可在 `performDrag` 时缓存到 `DragState`。

### 5.3 DragState 补丁：真正执行迁移

在 `DragState.java` 新增三个方法。**不要改 `closeLocked` 的语义**，它负责结束整个拖拽；迁移只是换屏。

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/DragState.java
// 位置：closeLocked 之后新增，行号以本基线 196 之后为准
    private void sendDragEndedToNotifiedWindowsLocked() {
        if (mNotifiedWindows == null) {
            return;
        }
        final int myPid = Process.myPid();
        for (WindowState ws : mNotifiedWindows) {
            DragEvent event = DragEvent.obtain(DragEvent.ACTION_DRAG_ENDED,
                    0, 0, mThumbOffsetX, mThumbOffsetY, null, null, null, null, null, false);
            try {
                ws.mClient.dispatchDragEvent(event);
            } catch (RemoteException e) {
                Slog.w(TAG, "Unable to drag-end window " + ws);
            }
            if (myPid != ws.mSession.mPid) {
                event.recycle();
            }
        }
        mNotifiedWindows.clear();
        mDragInProgress = false;
    }

    /** 调用方须持有 mGlobalLock，且已确认 newDc 与当前屏不同。 */
    boolean migrateToDisplayLocked(DisplayContent newDc, float x, float y) {
        if (newDc == null || newDc == mDisplayContent || mIsClosing
                || mSurfaceControl == null || mAnimator != null) {
            return false;
        }
        final Display newDisplay = newDc.getDisplay();
        if (newDisplay == null) {
            return false;
        }
        sendDragEndedToNotifiedWindowsLocked();          // 1 旧屏收尾
        final InputInterceptor old = mInputInterceptor;  // 2 先建新通道再转焦点
        mDisplayContent = newDc;
        newDisplay.getRealSize(mDisplaySize);
        mInputInterceptor = new InputInterceptor(newDisplay);
        if (old != null && old.mClientChannel != null) {
            mService.mInputManager.transferTouchFocus(
                    old.mClientChannel.getToken(),
                    mInputInterceptor.mClientChannel.getToken(), true);
            mDragDropController.sendHandlerMessage(MSG_TEAR_DOWN_DRAG_AND_DROP_INPUT, old);
        }
        if (mInputSurface != null) {                     // 3 旧输入层移除并重建
            mTransaction.remove(mInputSurface).apply();
            mInputSurface = null;
        }
        showInputSurface();
        newDc.reparentToOverlay(mTransaction, mSurfaceControl);  // 4 影子换父
        updateDragSurfaceLocked(true, x, y);
        broadcastDragStartedLocked(x, y);                // 5 新屏窗口接管
        if (CrossDisplayDragPolicy.debug()) {
            Slog.d(TAG, "migrated drag to display " + newDc.getDisplayId() + " at " + x + "," + y);
        }
        return true;
    }
```

为什么这样写：**不调用 `closeLocked`**，否则会置 `mIsClosing`、销毁影子、清空 `mData`，拖拽就结束了；**先建新通道再 transfer**，先 tearDown 旧通道会让触摸流先 cancel；**`mInputSurface` 必须移除并置空**，`showInputSurface` 只在它为 null 时重建（行 163），否则只把旧层重新 show，父节点仍旧屏；**`broadcastDragStartedLocked` 会清空并重建 `mNotifiedWindows`**（行 429-440），正好完成新屏窗口接管。

### 5.4 WMS 接线：Controller 与 Receiver

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/CrossDisplayDragController.java
package com.android.server.wm;

import android.util.Slog;

final class CrossDisplayDragController {
    private static final String TAG = "WmsDemoCrossDrag";
    private final WindowManagerService mWms;

    CrossDisplayDragController(WindowManagerService wms) {
        mWms = wms;
    }

    /** 返回 true 表示已迁移，调用方不要再按旧坐标更新影子。 */
    boolean migrateIfNeeded(DragState state, float x, float y, int eventDisplayId) {
        if (!CrossDisplayDragPolicy.enabled() || state == null || state.mDisplayContent == null) {
            return false;
        }
        final int sourceId = state.mDisplayContent.getDisplayId();
        if (sourceId == eventDisplayId
                || CrossDisplayDragPolicy.isBlockedSource(sourceId)
                || !CrossDisplayDragPolicy.isAllowedTarget(eventDisplayId)) {
            return false;
        }
        final DisplayContent target = mWms.mRoot.getDisplayContent(eventDisplayId);
        if (target == null) {
            Slog.w(TAG, "target display not found: " + eventDisplayId);
            return false;
        }
        return state.migrateToDisplayLocked(target, x, y);
    }
}
```

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/DragInputEventReceiver.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/DragInputEventReceiver.java
@@ 行 105 @@
-            mDragDropController.handleMotionEvent(!mMuteInput /* keepHandling */, newX, newY);
+            // 厂商定制：把事件所属 display 传给控制器，用于跨屏判定
+            mDragDropController.handleMotionEvent(!mMuteInput /* keepHandling */, newX, newY,
+                    motionEvent.getDisplayId());
```

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/DragDropController.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/DragDropController.java
@@ 成员区 @@
+    private CrossDisplayDragController mCrossDisplayController;
+
+    void setCrossDisplayController(CrossDisplayDragController controller) {
+        mCrossDisplayController = controller;
+    }
@@ 行 290-300 handleMotionEvent @@
-    void handleMotionEvent(boolean keepHandling, float newX, float newY) {
+    void handleMotionEvent(boolean keepHandling, float newX, float newY, int eventDisplayId) {
         synchronized (mService.mGlobalLock) {
             if (!dragDropActiveLocked()) {
                 return;
             }
+            if (mCrossDisplayController != null
+                    && mCrossDisplayController.migrateIfNeeded(
+                            mDragState, newX, newY, eventDisplayId)) {
+                return;
+            }
             mDragState.updateDragSurfaceLocked(keepHandling, newX, newY);
         }
     }
```

接线在 `WindowManagerService` 构造器创建 `mDragDropController` 之后（本基线行 1384）：

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
        mDragDropController = new DragDropController(this, mH.getLooper());
        // 厂商定制：跨屏拖拽控制器
        mDragDropController.setCrossDisplayController(new CrossDisplayDragController(this));
```

### 5.5 App 侧：源与目标的最小写法

```java
// 文件：packages/apps/CrossDragDemo/src/com/demo/drag/CrossDragActivity.java
package com.demo.drag;

import android.app.Activity;
import android.content.ClipData;
import android.os.Bundle;
import android.view.DragEvent;
import android.view.View;

public final class CrossDragActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        final View source = findViewById(R.id.source);
        final View target = findViewById(R.id.target);

        source.setOnLongClickListener(v -> {
            ClipData data = ClipData.newPlainText("cross_display_drag", "hello");
            int flags = View.DRAG_FLAG_GLOBAL | View.DRAG_FLAG_OPAQUE;
            v.startDragAndDrop(data, new View.DragShadowBuilder(v), null, flags);
            return true;
        });
        target.setOnDragListener((v, event) -> {
            int action = event.getAction();
            // 必须对 STARTED 返回 true，否则收不到 DROP
            return action == DragEvent.ACTION_DRAG_STARTED
                    || action == DragEvent.ACTION_DROP
                    || action == DragEvent.ACTION_DRAG_ENDED;
        });
    }
}
```

**App 侧不需要申请任何跨屏权限**，只需要 `DRAG_FLAG_GLOBAL`；拖 `content://` 时再加 `DRAG_FLAG_GLOBAL_URI_READ`，并确保 Provider 愿意授权。车机仪表到中控不要用 UI 拖拽，推荐“仪表发布结构化数据、中控订阅渲染”的两段式，这样仪表不会因拖拽动画掉帧，内容也不会进入中控截屏。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/wm/CrossDisplayDragPolicy.java` | 新增 | 属性与白名单 |
| `.../server/wm/CrossDisplayDragController.java` | 新增 | MOVE 时判定迁移 |
| `.../server/wm/DragState.java` | 修改 | 新增迁移与旧屏收尾方法 |
| `.../server/wm/DragDropController.java` | 修改 | `handleMotionEvent` 增加 displayId |
| `.../server/wm/DragInputEventReceiver.java` | 修改 | 透传 `getDisplayId` |

```bash
cd /path/to/aosp
source build/envsetup.sh
lunch aosp-userdebug
m services -j16
mmma packages/apps/CrossDragDemo -j16

adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot

adb shell setprop persist.sys.wms.demo.crossdrag.enable 1
adb shell setprop persist.sys.wms.demo.crossdrag.displays "1"
adb shell setprop persist.sys.wms.demo.crossdrag.debug 1
```

SELinux：`persist.sys.wms.demo.crossdrag.*` 需要给 `system_server` 的 `set_prop` 权限；user 版本 enforcing 下 `setprop` 会静默失败。用 `adb logcat -b all | grep avc | grep crossdrag` 确认。

---

## 七、验证方法

```bash
# 1 屏幕与拖拽层
adb shell dumpsys display | grep -E "DisplayDeviceInfo|mDisplayId|state=ON"
adb shell dumpsys SurfaceFlinger --list | grep -iE "drag surface|Drag and Drop Input"
adb shell dumpsys window displays | grep -E "Display: mDisplayId|mCurrentFocus"

# 2 输入通道与焦点
adb shell dumpsys input | grep -A12 -i "drag"
adb shell dumpsys input | grep -iE "displayId|FocusedDisplay"

# 3 日志与耗时
adb shell getprop persist.sys.wms.demo.crossdrag.enable
adb logcat -s WmsDemoCrossDrag CrossDragApp
adb shell atrace -t 5 wm input sched -a com.demo.drag
```

预期：迁移前 `drag surface` 与 `Drag and Drop Input Consumer` 都在屏 0 的层树，迁移后都在屏 1；`drag` 输入窗口的 displayId 从 0 变 1，`FocusedDisplay` 不变（窗口焦点不变，变的是触摸焦点）；日志出现 `migrated drag to display 1 at x,y`，P95 ≤ 50 ms。层名来自 `View.java` 行 27501 与 `DragState.java` 行 166。

**数据口径**：`dumpsys SurfaceFlinger --list` 只给层名，不给父节点；判断归属要看 `dumpsys SurfaceFlinger` 的层树缩进，或直接看 `dumpsys window displays` 的 DisplayContent 段。不要用“影子看起来在副屏”作为唯一证据，必须同时确认输入层也在副屏。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 影子不迁移 | `mInputSurface` 没置空，未重建 | `dumpsys SurfaceFlinger` 看父节点 | 迁移前 remove 并置空 |
| 新屏不亮 | 没重新 `broadcastDragStartedLocked` | 目标 View 无 STARTED | 迁移最后一步必须广播 |
| 松手没 DROP | 新屏窗口不在 `mNotifiedWindows` | `dumpsys input` 看通道 displayId | 先广播再等 DROP |
| 拖到一半断触 | 先 tearDown 再建新通道 | logcat 出现 `ACTION_CANCEL` | 先建新通道再 transfer |
| 旧屏残留高亮 | 没给旧屏发 `ACTION_DRAG_ENDED` | 旧屏 View 仍是拖拽态 | 调 `sendDragEndedToNotifiedWindowsLocked` |
| 屏幕转不动 | Interceptor pause 了旋转，tearDown 没执行 | `dumpsys window` 看旋转锁定 | 旧 Interceptor 必须走 `MSG_TEAR_DOWN` |
| 坐标偏移 | 新旧屏尺寸/密度不同 | 对比 `getRealSize` 与手指位置 | 迁移时重新取 realSize 并换算 |
| 迁移不触发 | `getDisplayId()` 恒为 0 | logcat 打印事件 displayId | 检查 InputReader 的屏幕关联，或改用合并逻辑屏 |
| 属性开了没效果 | SELinux 拒绝或未重启 | `getprop` 与 `logcat avc` | 补 sepolicy 或重启 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 触摸丢失 | 高 | 重建通道瞬间手势被 cancel | 先 transfer 再 tearDown，实测 100 次 |
| 输入通道泄漏 | 中 | 旧 Interceptor 没销毁 | 统一走 `MSG_TEAR_DOWN_DRAG_AND_DROP_INPUT` |
| 旋转卡死 | 高 | pause 与 resume 不成对 | 异常分支也发 tearDown |
| 越权拖拽 | 高 | 敏感内容拖到不可信屏 | 目标白名单 + 源黑名单 |
| 升级冲突 | 中 | 改 WMS 核心类 | 逻辑集中在新类，核心类只加一行 |

回退步骤：

```bash
adb shell setprop persist.sys.wms.demo.crossdrag.enable 0
adb shell setprop persist.sys.wms.demo.crossdrag.displays ""
adb shell setprop persist.sys.wms.demo.crossdrag.block_source ""
adb reboot
```

属性为 0 时，`migrateIfNeeded` 第一行就返回 false，后续与原生逐行等价。

---

## 十、延伸问答

### Q1：跨屏拖拽为什么要 `DRAG_FLAG_GLOBAL`，它是不是权限？

**考点**：拖拽可见范围。

**答案**：不是权限，是可见范围。`View.DRAG_FLAG_GLOBAL = 1 << 8`（`View.java` 行 5035）。`DragState.isValidDropTarget` 行 514-519：没有这个 flag 且目标不是 `mLocalWin`，直接拒绝。真正的权限是 URI：行 307-316 只有 `GLOBAL + URI_READ/WRITE` 才构造 `DragAndDropPermissionsHandler`。**加分项**：跨 Profile 还受 `DISALLOW_CROSS_PROFILE_COPY_PASTE` 限制（行 442、521-523），应用绕不过。

### Q2：拖拽过程中窗口焦点会变吗？

**考点**：焦点与触摸焦点。

**答案**：窗口焦点不变，`mCurrentFocus` 仍是原应用窗口；变的是触摸焦点，`IDragDropCallback.registerInputChannel` 调 `transferTouchFocus`（`WindowManagerInternal.java` 行 306-311）。拖拽输入窗口仍可聚焦（`DragState.java` 行 371-375），用于 ESC 取消，但不抢 `mCurrentFocus`。**加分项**：跨屏迁移时也要 transfer，否则新屏 drag 通道收不到后续 MOVE。

### Q3：为什么 `mDisplayContent` 只赋值一次？

**考点**：状态机设计。

**答案**：`DragDropController.performDrag` 行 156 是唯一赋值点；`DragState.java` 行 124-127 的注释说“去了别的屏会更新”，但代码没实现，行 138 还有官方 TODO。这说明 AOSP 把跨屏当未完成能力，扩展点留给 `IDragDropCallback`。**加分项**：不要只改 `mDisplayContent`，输入层与输入通道都要跟着换。

### Q4：跨屏后为什么容易收到 `ACTION_CANCEL`？

**考点**：InputDispatcher 按屏分组。

**答案**：`InputDispatcher` 用 `mTouchStatesByDisplay` 按 displayId 保存触摸状态（`InputDispatcher.cpp` 行 2053、2524）。一条手势从 DOWN 到 UP 属于同一个 displayId；换屏等于换流，旧流走 cancel。所以迁移必须在换屏瞬间 transfer 触摸焦点，而不是等下一个 MOVE。**加分项**：双触摸屏形态下一根手指无法跨屏，只能两段式交互。

### Q5：车机中控到副驾拖拽，最稳的架构是什么？

**考点**：工程选型。

**答案**：首选合并逻辑屏，一个 DisplayContent，拖拽天然可用，零 WMS 改动；次选本 Demo 的迁移方案，保留双屏隔离，但要处理输入通道、影子、事件三件套；仪表与中控之间不要用 UI 拖拽，走数据接力。**加分项**：验收要同时看 `dumpsys SurfaceFlinger` 的层树和 `dumpsys input` 的 displayId，只看画面会漏。

---

> **与其它文档的衔接**：多屏归属与任务迁移见 `wms/demos/04_multidisplay`；SF 侧 layerStack 与逐屏合成见 `sf/demos/03_multidisplay`；拖拽影子被录屏捕获的隐私问题，配合 `wms/demos/10_security` 的 `FLAG_SECURE` 处理。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
