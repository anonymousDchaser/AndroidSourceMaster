# DisplayContent 与多屏管理 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/04_display_content/DisplayContent与多屏管理.md`](../04_display_content/DisplayContent与多屏管理.md)（多屏设计、策略算法、面试答案都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：读过专题 03 的层级树（知道 `RootWindowContainer` → `DisplayContent` → `DisplayArea` 的父子关系）；知道 DMS（`DisplayManagerService`）负责显示设备发现；了解 `SurfaceControl.Transaction` 是批量提交图层属性的句柄。
> **预计时长**：3 小时（Stage 1 约 25 分钟，Stage 2-3 各 35 分钟，Stage 4 约 45 分钟，Stage 5 约 35 分钟，Stage 6 约 30 分钟）。
> **源码基线**：`源码根目录`。所有行号均由作者在本基线用 `grep -n` / `sed -n` 核实；与专题正文差 1 行处已在卡点清单说明。

**关键行号速查表**：

| 环节 | 类 / 方法 | 核实行号 |
|---|---|---|
| 全局根 | `class RootWindowContainer` | 169 |
| 屏节点 | `class DisplayContent` | 263 |
| 屏字段 | `mDisplayId` / `mCurrentUniqueDisplayId` | 285 / 294 |
| 图层与策略 | `mOverlayLayer` / `mWindowingLayer` / `mDisplayAreaPolicy` / `mAppTransition` | 302 / 308 / 330 / 337 |
| 构造 | `DisplayContent(Display, RootWindowContainer)` | 1030 |
| 建 Surface 与策略 | `configureSurfaces` | 1142 |
| 向 DMS 取数 | `initializeDisplayBaseInfo` / `getDisplayInfo` | 2740 / 2744 |
| 建树入口 | `DisplayAreaPolicyBuilder.build` / `HierarchyBuilder.build` | 329 / 486 |
| DMS 事件 | `handleLogicalDisplayAddedLocked` / `sendDisplayEventLocked` | 1601 / 2402 |
| WMS 回调 | `onDisplayAdded` / `onDisplayRemoved` / `onDisplayChanged` | 2481 / 2506 / 2523 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant DMS as DisplayManagerService
    participant RWC as RootWindowContainer
    participant DC as DisplayContent
    participant DAPB as DisplayAreaPolicyBuilder
    participant SF as SurfaceControl
    DMS->>DMS: handleLogicalDisplayAddedLocked 行 1601
    DMS->>DMS: sendDisplayEventLocked EVENT_DISPLAY_ADDED 行 1633 与 2402
    DMS->>RWC: MSG_DELIVER_DISPLAY_EVENT 异步投递 行 2403-2404
    RWC->>RWC: onDisplayAdded 行 2481 持 mGlobalLock 行 2483
    RWC->>DC: getDisplayContentOrCreate 行 2484
    DC->>DC: new DisplayContent 行 1030 重复 ID 抛异常 行 1032-1037
    DC->>DMS: initializeDisplayBaseInfo 行 2740
    DMS-->>DC: getDisplayInfo 行 2744 后 copyFrom 行 2746
    DC->>DC: configureSurfaces 行 1102 与 1142
    DC->>DAPB: instantiate 策略 行 1152-1154
    DAPB->>DAPB: build 行 329 与 HierarchyBuilder.build 行 486
    DAPB-->>DC: DisplayArea 树
    DC->>SF: setContainerLayer 与 reparent mWindowingLayer 行 1145 与 1165
    DC->>DC: onDisplayChanged 行 1106 与 new InputMonitor 行 1109
    RWC->>RWC: onDisplayRemoved 行 2506 非主屏 remove 行 2516
    RWC->>DC: onDisplayChanged 行 2523
    DC->>DC: onConfigurationChanged 行 2571 与 updateBaseDisplayMetricsIfNeeded 行 2776
    Note over DMS,RWC: 事件通道是 DisplayManager.DisplayListener 而非 DisplayTransactionListener
```

**看图要点**：一个 WMS 下并列多棵 `DisplayContent` 树；新屏由 DMS 异步事件触发，经 `DisplayContent` 构造、向 DMS 取 `DisplayInfo`、`configureSurfaces` 实例化策略建树，旋转只重排不重建。

---

## Stage 1：先建立坐标系——一个 WMS、多棵并列的树

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\RootWindowContainer.java` 行 **169-170**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java` 行 **263-294**、**302-340**。

**先看什么（带着问题）**：
1. `RootWindowContainer` 的子节点类型是什么？这决定了「多屏」在数据结构上是什么样。
2. `DisplayContent` 为什么继承 `RootDisplayArea` 而不是直接继承 `WindowContainer`？
3. `mDisplayId` 与 `mCurrentUniqueDisplayId` 有什么区别？哪个会变？
4. `mOverlayLayer` 与 `mWindowingLayer` 各放什么？谁在旋转动画里当父节点？
5. `mDisplayAreaPolicy` 与 `mAppTransition` 为什么必须是「每屏一个」？

**答案要点（读完核对）**：
1. 行 169-170 `class RootWindowContainer extends WindowContainer<DisplayContent> implements DisplayManager.DisplayListener`——一个根，多个并列的 `DisplayContent` 子节点。
2. 行 263 `class DisplayContent extends RootDisplayArea implements WindowManagerPolicy.DisplayContentInfo`：它既是屏的根，又能参与 DisplayArea 的 Type 校验与层级遍历，还能被 Policy 当作「一块屏」查询。
3. 行 285 `final int mDisplayId;` 是逻辑 ID，屏生命周期内不变；行 294 `String mCurrentUniqueDisplayId;` 是物理屏 ID，底层屏更换时会变。
4. 行 302 `private SurfaceControl mOverlayLayer;` 放始终置顶、且被放大功能忽略的内容；行 308 `private SurfaceControl mWindowingLayer;` 放普通窗口，并兼作旋转动画 leash 的父节点。
5. 行 330 `DisplayAreaPolicy mDisplayAreaPolicy;` 每屏独立层级策略；行 337 `final AppTransition mAppTransition;` 每屏独立转场——不同屏的尺寸/旋转/Insets 不同，共用会互相牵连。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant RWC as RootWindowContainer
    participant DC as DisplayContent
    participant RDA as RootDisplayArea
    participant Policy as DisplayAreaPolicy
    participant Trans as AppTransition
    participant SF as SurfaceControl
    RWC->>RWC: extends WindowContainer DisplayContent 行 169-170
    RWC-->>DC: mChildren 下并列多个 DisplayContent
    DC->>RDA: extends RootDisplayArea 行 263
    DC->>DC: mDisplayId 行 285 逻辑 ID 不变
    DC->>DC: mCurrentUniqueDisplayId 行 294 物理 ID 会变
    DC->>SF: mOverlayLayer 行 302 与 mWindowingLayer 行 308
    DC->>Policy: 每屏一个 mDisplayAreaPolicy 行 330
    DC->>Trans: 每屏一个 mAppTransition 行 337
    Note over DC,SF: mWindowingLayer 兼作旋转动画 leash 父节点
```

**看图要点**：多屏不是多个 WMS，而是一个 `mRoot` 下并列多个 `DisplayContent`；策略与转场必须每屏一份，两个 Display ID 一个稳定一个随物理屏变化。

**自测问题**：
1. 「多屏」是多个 WMS 吗？（答：不是。一个 WMS，`mRoot` 下并列多个 `DisplayContent`。）
2. 物理屏换接口（HDMI 热插拔）时哪个字段变？（答：`mCurrentUniqueDisplayId`；`mDisplayId` 不变。）

---

## Stage 2：跟一遍构造——新屏到来时到底建了哪些零件

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java` 行 **1030-1112**。

**先看什么（带着问题）**：
1. 构造第一步为什么先查重？重复 ID 会怎样？
2. `mDisplayId` 与 `mCurrentUniqueDisplayId` 分别从哪来？
3. 每屏私有的控制器有哪些？
4. `initializeDisplayBaseInfo()` 向谁取 `DisplayInfo`？这说明权威数据源在哪？
5. 构造末尾的 `configureSurfaces`、`onDisplayChanged`、`new InputMonitor` 各负责什么？

**答案要点（读完核对）**：
1. 行 1030 构造；行 1032-1037 `if (mWmService.mRoot.getDisplayContent(display.getDisplayId()) != null) throw new IllegalArgumentException(...)`——重复 ID 会破坏按 id 索引，必须拒绝。
2. 行 1041 `mDisplay = display`；行 1042 `mDisplayId = display.getDisplayId()`；行 1043 `mCurrentUniqueDisplayId = display.getUniqueId()`。
3. 行 1045 `new WallpaperController(mWmService, this)`；行 1046 `display.getDisplayInfo(mDisplayInfo)`；行 1047 `display.getMetrics(mDisplayMetrics)`；行 1050 `isDefaultDisplay = mDisplayId == DEFAULT_DISPLAY`；行 1051 `new InsetsStateController(this)`；行 1052 `new DisplayFrames(...)`。
4. 行 1056 `initializeDisplayBaseInfo()`；实现行 2740，内部行 2744 `displayManagerInternal.getDisplayInfo(mDisplayId)`、行 2746 `mDisplayInfo.copyFrom(newDisplayInfo)`——**权威源在 DMS，WMS 只缓存**。
5. 行 1058 `new AppTransition(...)`；行 1061 `new AppTransitionController(...)`；行 1067-1068 `mInputManager.monitorInput("PointerEventDispatcher" + mDisplayId, mDisplayId)` 建每屏 pointer 通道；行 1102 `configureSurfaces(pendingTransaction)`；行 1103 `pendingTransaction.apply()`；行 1106 `onDisplayChanged(this)`；行 1109 `new InputMonitor(mWmService, this)`。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DC as DisplayContent
    participant RWC as RootWindowContainer
    participant DMI as DisplayManagerInternal
    participant DMS as DisplayManagerService
    participant WT as WallpaperController
    participant AT as AppTransition
    participant IM as InputManagerService
    DC->>RWC: getDisplayContent 查重 行 1032-1037
    alt 重复 ID
        DC-->>RWC: throw IllegalArgumentException
    end
    DC->>DC: mDisplayId 行 1042 与 mCurrentUniqueDisplayId 行 1043
    DC->>WT: new WallpaperController 行 1045
    DC->>DC: getDisplayInfo 行 1046 与 InsetsStateController 行 1051
    DC->>DMI: initializeDisplayBaseInfo 行 1056 与 2740
    DMI->>DMS: getDisplayInfo mDisplayId 行 2744
    DMS-->>DMI: DisplayInfo
    DMI-->>DC: copyFrom 行 2746
    DC->>AT: new AppTransition 行 1058 与 AppTransitionController 行 1061
    DC->>IM: monitorInput PointerEventDispatcher 行 1067-1068
    DC->>DC: configureSurfaces pendingTransaction 行 1102
    DC->>DC: pendingTransaction.apply 行 1103
    DC->>DC: onDisplayChanged 行 1106
    DC->>DC: new InputMonitor 行 1109
```

**看图要点**：构造先拒绝重复 ID，再向 DMS 取权威 `DisplayInfo`、建每屏控制器与策略树，最后才提交事务并通知变更；全程不创建任何窗口。

**自测问题**：
1. `DisplayContent` 构造会创建窗口吗？（答：不会，只建屏级控制器、Surface 根与策略树；窗口要等后续 `addWindow`。）
2. 为什么 `configureSurfaces` 要在 `onDisplayChanged` 之前？（答：先有图层结构，子节点才能被赋予正确的 Surface 父节点。）

---

## Stage 3：`configureSurfaces`——根图层是容器，不是画布

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java` 行 **1142-1172**。

**先看什么（带着问题）**：
1. 根 `SurfaceControl` 为什么用 `setContainerLayer()`？它承载像素吗？
2. `mDisplayAreaPolicy` 为什么只创建一次？`instantiate` 的两个 `this` 分别扮演什么角色？
3. `mWindowingLayer` 有两种来源，分别是什么情况？
4. 这段代码与专题 03 的 `DisplayArea` 树是什么关系？

**答案要点（读完核对）**：
1. 行 1142 `private void configureSurfaces(Transaction transaction)`；行 1144 `setOpaque(true)`；行 1145 `setContainerLayer()`——容器层不承载像素，只作子图层挂载点；行 1147 `mSurfaceControl = b.setName(getName()).setContainerLayer().build()`。
2. 行 1149 `if (mDisplayAreaPolicy == null)` 保证只建一次；行 1152-1154 `mWmService.getDisplayAreaPolicyProvider().instantiate(mWmService, this /* content */, this /* root */, mImeWindowsContainer)`——同一个 `DisplayContent` 分别以「内容容器」和「根 DisplayArea」两种身份传入。
3. 行 1158 `getDisplayAreas(FEATURE_WINDOWED_MAGNIFICATION)`；行 1159 只有一个 area 且 `area.getParent() == this` 时，行 1164 `mWindowingLayer = area.mSurfaceControl`、行 1165 `transaction.reparent(mWindowingLayer, mSurfaceControl)`——复用放大区。
4. 否则行 1169 `mWindowingLayer = mSurfaceControl`，再新建 `RootWrapper` 作为外层（行 1170 起），把窗口层挂到 wrapper 下，以便屏级动画有独立父节点。
5. 策略实例内部就是 Stage 4 的 `DisplayAreaPolicyBuilder`，`mDisplayAreaPolicy` 生成的那棵 `DisplayArea` 树，正是专题 03 里挂 `WindowToken` 的骨架。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DC as DisplayContent
    participant B as SurfaceControl.Builder
    participant SF as SurfaceControl
    participant Provider as getDisplayAreaPolicyProvider
    participant P as DisplayAreaPolicy
    participant T as Transaction
    DC->>DC: configureSurfaces 行 1142
    DC->>B: setOpaque true 行 1144 与 setContainerLayer 行 1145
    B->>SF: setName 与 build 行 1147
    alt mDisplayAreaPolicy 为 null
        DC->>Provider: instantiate 行 1152-1154 传 this 两次
        Provider-->>DC: 新建 mDisplayAreaPolicy 行 1149
    end
    DC->>P: getDisplayAreas FEATURE_WINDOWED_MAGNIFICATION 行 1158
    alt 只有一个 area 且父节点为 this
        DC->>T: reparent 复用 area SurfaceControl 行 1164-1165
        Note over DC: 此时 mWindowingLayer 复用放大区
    else 其他情况
        DC->>SF: mWindowingLayer 等于 mSurfaceControl 行 1169
        DC->>DC: 新建 RootWrapper 作外层 行 1170 起
    end
```

**看图要点**：根图层是不承载像素的容器层，`mDisplayAreaPolicy` 用 `== null` 保证只实例化一次，`mWindowingLayer` 有复用放大区与新建 `RootWrapper` 两种来源。

**自测问题**：
1. 根图层为什么必须是不透明的容器层？（答：它要作为整屏所有窗口的父节点，并且要让 SF 知道这一层不直接显示内容。）
2. 如果 `mDisplayAreaPolicy` 每次 `configureSurfaces` 都重建，会出什么问题？（答：已有窗口的 `DisplayArea` 归属会失效，层级与 Surface 父子关系全部错乱。）

---

## Stage 4：建树算法——Feature × layer 的双循环

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayAreaPolicyBuilder.java` 行 **329-346**、**486-492**、**518-521**、**541-545**、**588-593**；
- 同文件 行 **145**（类声明）、**209**（`validate`）。

**先看什么（带着问题）**：
1. `build` 的五个步骤分别是什么？
2. `HierarchyBuilder.build` 的输入、输出各是什么？
3. 双循环遍历「Feature × layer」时，什么情况新建 `PendingArea`，什么情况复用？
4. 为什么「复用」能保证 Z 序连续？
5. `instantiateChildren` 与 `onHierarchyBuilt` 各做什么？

**答案要点（读完核对）**：
1. 行 329 `Result build(WindowManagerService wmService)`：行 330 `validate()`（实现行 209）→ 行 333 `mRootHierarchyBuilder.build(mDisplayAreaGroupHierarchyBuilders)` → 行 336-340 逐个构建 DisplayAreaGroup → 行 342-344 未指定时补 `DefaultSelectRootForWindowFunction` → 行 346 返回 `Result`。
2. 行 486 `private void build(@Nullable List<HierarchyBuilder> ...)`；行 488 `maxWindowLayerCount = policy.getMaxWindowLayer() + 1`；行 489 `DisplayArea.Tokens[] displayAreaForLayer`；行 491 `Map<Feature, List<DisplayArea<WindowContainer>>> featureAreas`。
3. 行 518 `PendingArea[] areaForLayer`；行 519 `new PendingArea(null, 0, null)`；行 520 `Arrays.fill(areaForLayer, root)`——初始所有 layer 都指向 root。
4. 外层遍历 `mFeatures`，内层遍历 layer：当 `feature.mWindowLayers[layer]` 为真且「`featureArea` 为空或父节点不等于 `areaForLayer[layer]`」时，行 541 新建 `PendingArea(feature, layer, areaForLayer[layer])`、行 542 挂到父节点；否则行 544 `areaForLayer[layer] = featureArea` 复用。不适用时把 `featureArea` 置空，打断连续性。
5. 行 588 `root.instantiateChildren(mRoot, displayAreaForLayer, 0, featureAreas)` 创建真实 `DisplayArea` 节点；行 592 `mRoot.onHierarchyBuilt(mFeatures, displayAreaForLayer, featureAreas)` 缓存索引，供后续按 layer 查找。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant B as DisplayAreaPolicyBuilder
    participant H as HierarchyBuilder
    participant P as PendingArea
    participant D as DisplayArea
    participant T as DisplayArea.Tokens
    B->>B: build 行 329
    B->>B: validate 行 330 与 209 校验根与 id 唯一与 IME 容器
    B->>B: 逐个构建 DisplayAreaGroup 行 336-340
    B->>B: 补 DefaultSelectRootForWindowFunction 行 342-344
    B->>H: mRootHierarchyBuilder.build 行 333 与 486
    H->>T: 建 displayAreaForLayer 行 489
    H->>H: 建 featureAreas 行 491
    H->>P: PendingArea root 行 519 与 Arrays.fill 行 520
    loop 外层 mFeatures 内层 layer
        alt 条件成立且父节点不等于 areaForLayer
            H->>P: new PendingArea 行 541 挂父节点 行 542
        else 连续
            H->>H: 复用 areaForLayer 行 544
        end
    end
    H->>D: instantiateChildren 行 588
    H->>D: onHierarchyBuilt 缓存索引 行 592
    B-->>B: 返回 Result 行 346
```

**看图要点**：建树是 Feature 与 layer 的双循环——连续归属同一 `featureArea` 就复用、被打断就新建 `PendingArea`，最后统一实例化成真实 `DisplayArea` 并缓存索引。

**自测问题**：
1. 「复用」与「新建」的分界条件用一句话说？（答：当前 layer 是否仍属于同一个 `featureArea` 且父节点未被别的 Feature 改写；连续则复用，被打断则新建。）
2. `validate()` 在防什么？（答：行 210-212 根必须设置；行 217 `validateIds` 校验 id 唯一；行 219/232-236 IME 容器只能有一个；行 220/238-242 默认 TaskDisplayArea 只能有一个；行 225-228 每个 DisplayAreaGroup 至少一个 TaskDisplayArea。）

---

## Stage 5：DMS → WMS 的事件链路——谁触发建树

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\display\DisplayManagerService.java` 行 **1601-1635**、**2402-2406**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\RootWindowContainer.java` 行 **169-170**、**1309-1313**、**2481-2500**、**2506-2521**、**2523-2530**。

**先看什么（带着问题）**：
1. DMS 在新屏加入时先做什么、最后做什么？为什么事件要异步投递？
2. WMS 侧是谁实现 `DisplayManager.DisplayListener`？注册在哪个 Handler？
3. `onDisplayAdded` 持锁后第一件事是什么？`startSystemDecorations` 的条件是什么？
4. `onDisplayRemoved` 为什么对主屏直接抛异常？
5. 这条链路是 `DisplayTransactionListener` 吗？

**答案要点（读完核对）**：
1. DMS 行 1601 `handleLogicalDisplayAddedLocked(LogicalDisplay display)`：行 1602 取主设备、行 1603 取 displayId、行 1604 判断是否默认屏、行 1605 配置颜色模式、行 1618 加电源控制器、行 1626 失效缓存，最后行 1633 `sendDisplayEventLocked(displayId, EVENT_DISPLAY_ADDED)`。
2. 行 2402 `sendDisplayEventLocked(...)`：行 2403 `obtainMessage(MSG_DELIVER_DISPLAY_EVENT, ...)`、行 2404 `mHandler.sendMessage(msg)`——异步投递，避免持 DMS 锁回调 WMS。
3. WMS 侧：RWC 行 170 `implements DisplayManager.DisplayListener`；行 1311 `mDisplayManager.registerDisplayListener(this, mService.mUiHandler)`——回调跑在 UiHandler，但改树仍需 `mGlobalLock`。
4. 行 2481 `onDisplayAdded`；行 2483 `synchronized (mService.mGlobalLock)`；行 2484 `getDisplayContentOrCreate(displayId)`；行 2492 仅在 `isBooted() || isBooting()` 时 `startSystemDecorations(display)`；行 2496 清理缓存的 `DisplayInfo`。
5. 行 2506 `onDisplayRemoved`；行 2508-2510 主屏直接 `throw new IllegalArgumentException("Can't remove the primary display.")`；行 2512 持锁；行 2516 `displayContent.remove()`。
6. 行 2523 `onDisplayChanged`；行 2526-2528 取 `DisplayContent` 后调 `onDisplayChanged()`。**本基线不是 `DisplayTransactionListener` 通道**；该接口在 DMS 内部只用于 `performTraversal` 同步。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DMS as DisplayManagerService
    participant H as mHandler
    participant UI as mUiHandler
    participant RWC as RootWindowContainer
    participant DC as DisplayContent
    DMS->>DMS: handleLogicalDisplayAddedLocked 行 1601
    DMS->>DMS: 配置颜色模式与电源控制器与失效缓存 行 1602-1626
    DMS->>DMS: sendDisplayEventLocked 行 1633 与 2402
    DMS->>H: obtainMessage MSG_DELIVER_DISPLAY_EVENT 行 2403
    DMS->>H: sendMessage 异步投递 行 2404
    H->>UI: 回调 DisplayListener 行 1311
    UI->>RWC: onDisplayAdded displayId 行 2481
    RWC->>RWC: synchronized mGlobalLock 行 2483
    RWC->>DC: getDisplayContentOrCreate 行 2484
    opt isBooted 或 isBooting
        RWC->>DC: startSystemDecorations 行 2492
    end
    RWC->>RWC: onDisplayRemoved 行 2506
    alt displayId 为主屏
        RWC->>RWC: throw IllegalArgumentException 行 2508-2510
    else 非主屏
        RWC->>DC: displayContent.remove 行 2516
    end
    RWC->>DC: onDisplayChanged 行 2523 与 2526-2528
    Note over DMS,RWC: 事件通道是 DisplayManager.DisplayListener 而非 DisplayTransactionListener
```

**看图要点**：DMS 用 Handler 异步投递显示事件避免持锁回调 WMS，WMS 侧回调虽在 UiHandler 但改树仍必须持有 `mGlobalLock`，主屏不可删除。

**自测问题**：
1. 事件回调在哪个线程？为什么还要加锁？（答：UiHandler 线程；窗口树也被 Binder 线程访问，必须用 `mGlobalLock` 串行化。）
2. `getDisplayContentOrCreate` 如果返回 null，说明什么？（答：该 displayId 无法创建/找不到对应 Display，回调直接返回。）

---

## Stage 6：旋转与尺寸变更——树不重建，只重排

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java` 行 **2571-2590**、**2776-2816**。

**先看什么（带着问题）**：
1. `onConfigurationChanged` 第一行为什么要记录 `lastOrientation`？
2. `super.onConfigurationChanged(...)` 的作用是什么？
3. `updateBaseDisplayMetricsIfNeeded` 里「旋转」如何换算宽高？
4. 什么情况才触发 display switch 转场？
5. `wm size` / `wm density` 覆盖值在哪一行生效？

**答案要点（读完核对）**：
1. 行 2571 `public void onConfigurationChanged(Configuration newParentConfig)`；行 2572 `lastOrientation = getConfiguration().orientation`；行 2573 `super.onConfigurationChanged(newParentConfig)` 先让 `ConfigurationContainer` 把新配置向子树传播。
2. 行 2575 `mDisplayPolicy.onConfigurationChanged()`；行 2576 `mPinnedTaskController.onPostDisplayConfigurationChanged()`；行 2579 `updateImeParent()`；行 2583 `mContentRecorder.onConfigurationChanged(lastOrientation)`（录屏场景）。
3. 行 2776 `updateBaseDisplayMetricsIfNeeded()`；行 2778 `getNonOverrideDisplayInfo(mDisplayId, mDisplayInfo)` 取不带 WM 覆盖的真实值；行 2779 `orientation = mDisplayInfo.rotation`；行 2780 `rotated = (orientation == ROTATION_90 || orientation == ROTATION_270)`；行 2781-2782 旋转时宽高对调。
4. 行 2791 `displayMetricsChanged` 汇总宽/高/密度/DPI/cutout/圆角变化；行 2798 `physicalDisplayChanged = !newUniqueId.equals(mCurrentUniqueDisplayId)`；行 2800 任一为真才进入更新。
5. 行 2807 仅 `physicalDisplayChanged` 时请求 `requestDisplaySwitchTransitionIfNeeded(...)`；行 2812 `updateBaseDisplayMetrics(mIsSizeForced ? mBaseDisplayWidth : newWidth, ...)`——`wm size` 的覆盖值就在这里优先。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DC as DisplayContent
    participant CC as ConfigurationContainer
    participant DP as DisplayPolicy
    participant DMI as getNonOverrideDisplayInfo
    DC->>DC: onConfigurationChanged 行 2571
    DC->>DC: 记录 lastOrientation 行 2572
    DC->>CC: super.onConfigurationChanged 传播子树 行 2573
    DC->>DP: onConfigurationChanged 行 2575
    DC->>DC: updateImeParent 行 2579 与 mContentRecorder 行 2583
    DC->>DMI: updateBaseDisplayMetricsIfNeeded 行 2776 与 2778
    DMI-->>DC: 返回不带 WM 覆盖的 DisplayInfo
    DC->>DC: orientation 行 2779 与 rotated 行 2780
    alt rotated 为真
        DC->>DC: 宽高对调 行 2781-2782
    end
    DC->>DC: physicalDisplayChanged 比较 newUniqueId 行 2798
    opt physicalDisplayChanged 为真
        DC->>DC: requestDisplaySwitchTransitionIfNeeded 行 2807
    end
    DC->>DC: updateBaseDisplayMetrics 行 2812 优先 mIsSizeForced
```

**看图要点**：旋转与尺寸变化只传播配置并重算基线指标，不重建 `DisplayContent`，仅物理屏真正更换时才请求 display switch 转场，`wm size` 覆盖值在最后一步才参与选择。

**自测问题**：
1. 旋转会重建 `DisplayContent` 吗？（答：不会，只更新基线并重排；只有 `EVENT_DISPLAY_REMOVED` 才 `remove()`。）
2. 为什么 `wm size` 之后 `getNonOverrideDisplayInfo` 拿到的仍是真实尺寸？（答：它刻意绕开 WM 覆盖，覆盖值在行 2812 才参与选择。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **`DisplayContent` 继承 `RootDisplayArea`**（行 263），不是直接继承 `WindowContainer`；否则看不懂 Type 校验为何也作用于屏。
2. **两个 Display ID 别混**：`mDisplayId`（285）逻辑 ID 不变；`mCurrentUniqueDisplayId`（294）物理 ID 会变，行 2798 用它判断换屏。
3. **策略只建一次**：`configureSurfaces` 行 1149 的 `mDisplayAreaPolicy == null` 是幂等保护；重复建会破坏已有窗口归属。
4. **`mWindowingLayer` 有两种来源**：复用放大区（行 1164）或新建 `RootWrapper`（行 1169-1170 起），读 dump 时不要假设它一定等于根 Surface。
5. **事件通道是 `DisplayManager.DisplayListener`**：RWC 行 170 实现、行 1311 注册；不是 `DisplayTransactionListener`（后者在 DMS 内部用于 `performTraversal` 同步）。
6. **删主屏直接抛异常**：行 2508-2510，不是返回错误码；调试热插拔时先确认 displayId。
7. **旋转不重建树**：只走 `onConfigurationChanged`（2571）与 `updateBaseDisplayMetricsIfNeeded`（2776）。
8. **专题行号 1 行偏移**：专题 2.6 写 `onConfigurationChanged` 行 2570，本文核实为 **2571**；`super` 调用在 **2573**。以本文为准。
9. **本基线 OEM 字段**：`mDwpcHelper`（行 2749）、`mContentRecorder`（行 315 附近）等首次阅读可跳过。

---

## 通关标准

- 能用自己的话讲出主链：**DMS `sendDisplayEventLocked`（1633/2404）→ RWC `onDisplayAdded`（2481）持锁 → `getDisplayContentOrCreate`（2484）→ `new DisplayContent`（1030）→ `configureSurfaces`（1142）实例化策略 → `DisplayAreaPolicyBuilder.build`（329/486）生成 DisplayArea 树 → 窗口按类型挂载**。
- 能在源码里指出关键分支：重复 ID 抛异常（1032-1037）、策略只建一次（1149）、双循环复用/新建（541/544）、主屏不可删（2508）、换屏才转场（2798/2807）。
- 能回答全部自测问题，尤其是「一个 WMS 多棵树」与「旋转不重建」。
- 能用 `dumpsys display` / `dumpsys window displays` 对上 `mDisplayId`、宽高、旋转与窗口树。

---

## 回到专题

- 第 1 章 1.4 总览图——先建立「一个 WMS、多棵窗口树」的坐标系。
- 第 2 章 2.1-2.6——按 Stage 1-6 顺序读：字段 → 构造 → `configureSurfaces` → 建树算法 → DMS 事件 → 旋转重排。
- 第 3 章 3.1 时序图——只保留「DMS 发事件 → RWC 建树 → DisplayContent 构造」这条主链。
- 第 4 章 Q1/Q3/Q4/Q5/Q9——检验能否说清 DisplayContent 与 DMS 的分工。
- 第 6 章「边界说明」——确认设备枚举、SF DisplayDevice、InputMonitor 的边界。
- 第 8 章 8.3「版本差异」——对照本文卡点 5/8/9。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
