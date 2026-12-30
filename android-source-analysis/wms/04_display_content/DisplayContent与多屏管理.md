# DisplayContent 与多屏管理（功能④）

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A
> 核心文件：`frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java`、`DisplayArea.java`、`DisplayAreaPolicyBuilder.java`、`RootWindowContainer.java`、`frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java`
> 所有行号来自真实 Grep/Read；未核实处按方法级描述并在第 6 章标注。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**一块屏幕 = 一棵独立的窗口树。** 本专题回答：WMS 如何把逻辑显示设备映射为可容纳窗口的容器树，以及屏幕增删、旋转、尺寸变化如何驱动整棵树重排。

核心结论：`WindowManagerService` 全局只有一个，但 `DisplayContent` 每屏一个，它是该屏所有窗口容器的根（`DisplayContent.java` 行 263 `class DisplayContent extends RootDisplayArea`）。`WindowToken`、`Task`、`ActivityRecord`、`WindowState` 都挂在某棵以 `DisplayContent` 为根的树下。多屏不是「多个 WMS」，而是「一个 WMS 管多棵并列的树」。

### 1.2 为什么（Why）

1. **每屏独立窗口树**：不同屏有不同尺寸、密度、旋转、Insets 与焦点窗口。合成一棵树会让旋转主屏连带影响副屏。显示属性封装在根上（`DisplayContent.java` 行 285 `mDisplayId`、行 1042 赋值），各屏独立重排。
2. **插入 DisplayArea 层**：早期 WMS 用硬编码容器（IME、wallpaper）。本基线用 `DisplayAreaPolicyBuilder`（行 145、行 329 `build`）把「窗口类型 → 容器」变成可配置策略，OEM 可定制层级而不改主流程。
3. **DMS 管设备、WMS 管窗口**：DMS 负责设备发现与 DisplayInfo（`DisplayManagerService.java` 行 1601），通过 `DisplayManager.DisplayListener` 通知 WMS（`RootWindowContainer.java` 行 169-170、行 1311）。
4. **配置沿树传播**：`ConfigurationContainer` 父子链把新配置自顶向下传播（`DisplayContent.java` 行 2571 先调 `super`），保证子容器与窗口同步。
5. **增删加锁**：`onDisplayAdded`（行 2481）/`onDisplayRemoved`（行 2506）都在 `mService.mGlobalLock` 下，与输入、动画、布局串行。

### 1.3 怎么做（How）

一句话：**DMS 发 EVENT_DISPLAY_ADDED → RootWindowContainer 的 `getDisplayContentOrCreate` → `new DisplayContent` 建根 → `configureSurfaces` 建 Surface 并实例化 `DisplayAreaPolicy` → `DisplayAreaPolicyBuilder.build` 按层级生成 DisplayArea 树 → 窗口按类型挂载；旋转时 `onConfigurationChanged` 与 `updateBaseDisplayMetricsIfNeeded` 自顶向下重排**。细节见第 2、3、7 章。

### 1.4 总览图：一个 WMS、多棵窗口树

```mermaid
graph TD
    WMS["WindowManagerService 单例"]
    RWC["RootWindowContainer 全局根"]
    DC0["DisplayContent 主屏 ID 0"]
    DC1["DisplayContent 副屏 ID 1"]
    DA1 --> TDA1
    DMS -->|DisplayListener 事件| RWC
    DC0 -->|DisplayManagerInternal 查询| DMS
```


---

## 2. 核心代码剖析

### 2.1 知识点一：DisplayContent 是每屏窗口树的根

`frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java`

```java
// 行 263-294（类声明与关键字段，节选）
class DisplayContent extends RootDisplayArea implements WindowManagerPolicy.DisplayContentInfo { // 263
    private static final String TAG = TAG_WITH_CLASS_NAME ? "DisplayContent" : TAG_WM;
    static final int FORCE_SCALING_MODE_AUTO = 0;                      // 267
    static final int FORCE_SCALING_MODE_DISABLED = 1;                  // 269

    final ActivityTaskManagerService mAtmService;                      // 278
    final int mDisplayId;                                              // 285：逻辑屏唯一 ID
    @Nullable
    String mCurrentUniqueDisplayId;                                    // 294：物理屏 ID，运行时可变
    private SurfaceControl mOverlayLayer;                              // 302：置顶图层
    private SurfaceControl mWindowingLayer;                            // 308：普通窗口图层
    @VisibleForTesting
    DisplayAreaPolicy mDisplayAreaPolicy;                              // 330：本屏策略
    final AppTransition mAppTransition;                                // 337：本屏独立转场
}
```

**逐段讲解**：

- **行 263**：`extends RootDisplayArea` 是理解全局的钥匙——它既是窗口树根，又能参与 DisplayArea 类型校验与层级遍历；`implements DisplayContentInfo` 让它能被 `WindowManagerPolicy` 当作「一块屏」查询。
- **行 285 vs 294**：`mDisplayId` 是逻辑 ID，屏生命周期内不变；`mCurrentUniqueDisplayId` 是物理 ID，底层屏更换时变。行 2798 用 `!newUniqueId.equals(mCurrentUniqueDisplayId)` 判断物理屏更换，触发窗口设置重应用与 display switch 转场。
- **行 302/308**：两个顶层 Surface。`mOverlayLayer` 放始终置顶且被放大功能忽略的内容；`mWindowingLayer` 放普通窗口，兼作旋转动画 leash 的父节点。

| 字段 | 行号 | 语义 | 变化触发 |
|---|---|---|---|
| `mDisplayId` | 285 | 逻辑屏 ID，常量 | 创建时确定 |
| `mCurrentUniqueDisplayId` | 294 | 物理屏 ID | 物理屏更换 |
| `mDisplayAreaPolicy` | 330 | DisplayArea 策略 | 仅首次配置时创建 |
| `mAppTransition` | 337 | 本屏转场 | 随窗口树存活 |
| `mWindowingLayer` | 308 | 普通窗口父 Surface | Surface 迁移时重建 |

### 2.2 知识点二：构造——新屏到来时初始化一棵树

`frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java`

```java
// 行 1030-1062（构造方法，节选）
DisplayContent(Display display, RootWindowContainer root) {
    super(root.mWindowManager, "DisplayContent", FEATURE_ROOT);          // 1031
    if (mWmService.mRoot.getDisplayContent(display.getDisplayId()) != null) {
        throw new IllegalArgumentException("Display with ID=..." );      // 1033：重复 ID 拒绝
    }
    mRootWindowContainer = root;                                        // 1039
    mDisplay = display;                                                 // 1041
    mDisplayId = display.getDisplayId();                                // 1042：逻辑 ID 落定
    mCurrentUniqueDisplayId = display.getUniqueId();                    // 1043
    mWallpaperController = new WallpaperController(mWmService, this);   // 1045：每屏独立壁纸
    display.getDisplayInfo(mDisplayInfo);                               // 1046
    display.getMetrics(mDisplayMetrics);                                // 1047
    isDefaultDisplay = mDisplayId == DEFAULT_DISPLAY;                   // 1050
    mInsetsStateController = new InsetsStateController(this);           // 1051
    mDisplayFrames = new DisplayFrames(mDisplayId, ...);                 // 1052
    initializeDisplayBaseInfo();                                        // 1056：向 DMS 取 DisplayInfo
    mAppTransition = new AppTransition(mWmService.mContext, mWmService, this); // 1058
    mAppTransitionController = new AppTransitionController(mWmService, this);  // 1061
    ...
    final Transaction pendingTransaction = getPendingTransaction();
    configureSurfaces(pendingTransaction);                              // 1102
    pendingTransaction.apply();                                         // 1103：批量提交 SF
    onDisplayChanged(this);                                             // 1106：子节点指向自己
    mInputMonitor = new InputMonitor(mWmService, this);                 // 1109：本屏输入投影器
}
```

**逐段讲解**：

- **行 1032-1037**：先校验 ID 唯一性。`RootWindowContainer` 按 displayId 索引，重复会破坏 `getDisplayContent(displayId)`，故直接抛异常。
- **行 1045-1055**：依次创建本屏私有的 `WallpaperController`、`InsetsStateController`、`DisplayFrames`。`DisplayFrames`（行 1052）是本屏布局「画布」，依赖 cutout、圆角、隐私指示器的旋转态数据。
- **行 1056 `initializeDisplayBaseInfo()`**：实现在行 2740-2770，经 `mWmService.mDisplayManagerInternal.getDisplayInfo(mDisplayId)`（行 2744）取数并 `copyFrom`（行 2746）。**DisplayInfo 权威源在 DMS**，WMS 只缓存。

```mermaid
flowchart TD
    C1["校验 displayId 唯一 行1032"]
    C2["缓存 Display 与 DisplayInfo 行1041 至 1047"]
    C3["建本屏控制器 Wallpaper Insets DisplayFrames 行1045 至 1055"]
    C4["initializeDisplayBaseInfo 向 DMS 取数 行1056"]
    C5["建 AppTransition 行1058 至 1061"]
    C6["configureSurfaces 行1102"]
    C7["Transaction apply 行1103"]
    C8["onDisplayChanged 与 InputMonitor 行1106 至 1109"]
    C1 --> C2 --> C3 --> C4 --> C5 --> C6 --> C7 --> C8
```

### 2.3 知识点三：configureSurfaces 与 DisplayAreaPolicy 实例化

`frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java`

```java
// 行 1142-1169（configureSurfaces，节选）
private void configureSurfaces(Transaction transaction) {
    final SurfaceControl.Builder b = mWmService.makeSurfaceBuilder(mSession)
            .setOpaque(true)                                            // 1144：根图层不透明
            .setContainerLayer()                                        // 1145：容器层，不承载像素
            .setCallsite("DisplayContent");
    mSurfaceControl = b.setName(getName()).setContainerLayer().build(); // 1147
    if (mDisplayAreaPolicy == null) {                                    // 1149：只创建一次
        mDisplayAreaPolicy = mWmService.getDisplayAreaPolicyProvider().instantiate(
                mWmService, this /* content */, this /* root */,
                mImeWindowsContainer);                                  // 1152-1154
    }
    final List<DisplayArea<? extends WindowContainer>> areas =
            mDisplayAreaPolicy.getDisplayAreas(FEATURE_WINDOWED_MAGNIFICATION); // 1158
    final DisplayArea<?> area = areas.size() == 1 ? areas.get(0) : null; // 1159
    if (area != null && area.getParent() == this) {
        mWindowingLayer = area.mSurfaceControl;                          // 1164：复用放大区
        transaction.reparent(mWindowingLayer, mSurfaceControl);          // 1165
    } else {
        mWindowingLayer = mSurfaceControl;                               // 1169：兜底
        ...
    }
}
```

**逐段讲解**：

- **行 1144-1147**：根图层用 `setContainerLayer()` 建成**容器层**——不承载像素，只作子图层挂载点，呼应「WMS 管图层结构、不管像素」。
- **行 1149-1154**：`mDisplayAreaPolicy == null` 保证层级只建一次。`getDisplayAreaPolicyProvider()` 可替换（OEM 注入），两个 `this` 分别承担 DisplayContent 与 RootDisplayArea 角色。本基线默认实现是 `DisplayAreaPolicyBuilder.Result`（行 788）。
- **行 1158-1165**：查询 `FEATURE_WINDOWED_MAGNIFICATION` 对应的 DisplayArea；若只有一个且父节点是自己，直接作为 `mWindowingLayer`，这样放大功能覆盖所有普通窗口而置顶层不受影响。

```mermaid
graph LR
    SC["DisplayContent 根 SurfaceControl 行1147"]
    OV["mOverlayLayer 置顶图层 行302"]
    WL["mWindowingLayer 窗口图层 行308"]
    DA["DisplayArea 策略树各层"]
    POL["DisplayAreaPolicy 行1152"]
    SC --> OV
    SC --> WL
    WL --> DA
    POL -.生成.-> DA
```

### 2.4 知识点四：DisplayAreaPolicyBuilder 如何按窗口层级建树

`frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicyBuilder.java`

```java
// 行 486-500 与 518-544（HierarchyBuilder.build 核心算法，节选）
private void build(@Nullable List<HierarchyBuilder> displayAreaGroupHierarchyBuilders) {
    final WindowManagerPolicy policy = mRoot.mWmService.mPolicy;
    final int maxWindowLayerCount = policy.getMaxWindowLayer() + 1;      // 488
    final DisplayArea.Tokens[] displayAreaForLayer =
            new DisplayArea.Tokens[maxWindowLayerCount];                 // 489
    final Map<Feature, List<DisplayArea<WindowContainer>>> featureAreas =
            new ArrayMap<>(mFeatures.size());                            // 491
    // 三个保证：Feature 映射到一组 DA；窗口是其 Feature 的 DA 后代；兄弟 DA 的 Z 区间不交叠
    PendingArea[] areaForLayer = new PendingArea[maxWindowLayerCount];   // 518
    final PendingArea root = new PendingArea(null, 0, null);             // 519
    Arrays.fill(areaForLayer, root);
    for (int i = 0; i < mFeatures.size(); i++) {
        final Feature feature = mFeatures.get(i);                       // 527：先定义者在上
        PendingArea featureArea = null;
        for (int layer = 0; layer < maxWindowLayerCount; layer++) {
            if (feature.mWindowLayers[layer]) {                         // 530：该 layer 是否应用
                if (featureArea == null || featureArea.mParent != areaForLayer[layer]) {
                    featureArea = new PendingArea(feature, layer, areaForLayer[layer]); // 541
                    areaForLayer[layer].mChildren.add(featureArea);      // 542
                }
                areaForLayer[layer] = featureArea;                       // 544：复用
            } else {
                featureArea = null;                                     // 549：打断则新建
            }
        }
    }
    // 行 554-583：按 typeOfLayer 建叶子，任务层用传入的 TaskDisplayArea
    root.instantiateChildren(mRoot, displayAreaForLayer, 0, featureAreas); // 588
    mRoot.onHierarchyBuilt(mFeatures, displayAreaForLayer, featureAreas);  // 592
}
```

**逐段讲解（算法讲透）**：

- **输入**：`mFeatures`（每个 Feature 声明适用的窗口 layer 集合）与 `maxWindowLayerCount`（行 488）。**输出**：以 `mRoot` 为根的 DisplayArea 树、`displayAreaForLayer[]`、`featureAreas`（行 592 缓存）。
- **核心算法**：双循环遍历「Feature × layer」。若 Feature 适用当前 layer：`featureArea` 为空或其父节点不等于 `areaForLayer[layer]`（说明被别的 Feature 打断）→ **新建** `PendingArea`（行 541-542）；否则**复用**（行 544），保证 Z-order 连续（注释行 501-504）；不适用则置空（行 549）。
- **叶子处理**（行 554-583）：`leafType == LEAF_TYPE_TASK_CONTAINERS`（行 568）时不建 Tokens，改用传入的 `TaskDisplayArea`（行 571）并挂 DisplayArea group（行 572）；IME 层用 `mImeContainer`（行 575-579）。

```mermaid
flowchart TD
    A["输入 features 与 layer 数 行488"]
    B["areaForLayer 全部指向 root 行518"]
    C["遍历 Feature 行524"]
    D["遍历 layer 行529"]
    G --> I
    H --> I
    I --> J --> K
```

### 2.5 知识点五：DMS 的 Display 事件如何到达 WMS

`frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java`

```java
// 行 1601-1633（handleLogicalDisplayAddedLocked，节选）
private void handleLogicalDisplayAddedLocked(LogicalDisplay display) {
    final DisplayDevice device = display.getPrimaryDisplayDeviceLocked(); // 1602
    final int displayId = display.getDisplayIdLocked();                   // 1603
    final boolean isDefault = displayId == Display.DEFAULT_DISPLAY;       // 1604
    configureColorModeLocked(display, device);                            // 1605
    addDisplayPowerControllerLocked(display);                             // 1618：电源控制器
    DisplayManagerGlobal.invalidateLocalDisplayInfoCaches();              // 1626：缓存失效
    if (isDefault) mSyncRoot.notifyAll();                                 // 1630
    sendDisplayEventLocked(displayId, DisplayManagerGlobal.EVENT_DISPLAY_ADDED); // 1633
}
// 行 2402-2405
private void sendDisplayEventLocked(int displayId, @DisplayEvent int event) {
    Message msg = mHandler.obtainMessage(MSG_DELIVER_DISPLAY_EVENT, displayId, event);
    mHandler.sendMessage(msg);                                            // 2404：异步投递
}
```

`frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java`

```java
// 行 169-170、1311、2481-2497
class RootWindowContainer extends WindowContainer<DisplayContent>
        implements DisplayManager.DisplayListener {                       // 170
    ...
    mDisplayManager.registerDisplayListener(this, mService.mUiHandler);   // 1311
    ...
    public void onDisplayAdded(int displayId) {
        if (DEBUG_ROOT_TASK) Slog.v(TAG, "Display added displayId=" + displayId);
        synchronized (mService.mGlobalLock) {                             // 2483
            final DisplayContent display = getDisplayContentOrCreate(displayId); // 2484
            if (display == null) return;
            if (mService.isBooted() || mService.isBooting()) {
                startSystemDecorations(display);                          // 2492
            }
            mWmService.mPossibleDisplayInfoMapper.removePossibleDisplayInfos(displayId); // 2496
        }
    }
```

**逐段讲解**：

- **行 1601-1633**：DMS 先做颜色模式、电源控制器、DisplayInfo 缓存失效等**设备管理**，最后才 `sendDisplayEventLocked`。`mHandler.sendMessage`（行 2404）异步投递，避免持 `mSyncRoot` 回调 WMS。
- **行 1652/1681**：同机制覆盖 `EVENT_DISPLAY_CHANGED`（行 1642）与 `EVENT_DISPLAY_REMOVED`（行 1672）。
- **行 170/1311**：WMS 侧由 RWC 实现 `DisplayManager.DisplayListener` 并注册，回调跑在 `mService.mUiHandler`，但操作树仍需 `mGlobalLock`（行 2483）。**本基线不存在到 WMS 的 `DisplayTransactionListener` 通道**（详见第 6、8 章）。

| DMS 方法 | 行号 | 事件 | WMS 回调 |
|---|---|---|---|
| `handleLogicalDisplayAddedLocked` | 1601 | `EVENT_DISPLAY_ADDED`（1633） | `onDisplayAdded`（2481） |
| `handleLogicalDisplayChangedLocked` | 1642 | `EVENT_DISPLAY_CHANGED`（1652） | `onDisplayChanged`（2523） |
| `handleLogicalDisplayRemovedLocked` | 1672 | `EVENT_DISPLAY_REMOVED`（1681） | `onDisplayRemoved`（2506） |

```mermaid
sequenceDiagram
    participant DMS as DisplayManagerService
    participant H as DMS Handler
    participant RWC as RootWindowContainer
    participant DC as DisplayContent
    DMS->>DMS: handleLogicalDisplayAddedLocked 行1601
    DMS->>H: sendDisplayEventLocked 行1633
    H->>RWC: onDisplayAdded 行2481
    RWC->>RWC: 获取 mGlobalLock 行2483
    RWC->>DC: getDisplayContentOrCreate 行2484
    DC->>DC: new DisplayContent 行1030
    RWC->>RWC: startSystemDecorations 行2492
```

### 2.6 知识点六：方向与尺寸变更如何驱动窗口重排

`frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java`

```java
// 行 2570-2592 与 2776-2818（节选）
@Override
public void onConfigurationChanged(Configuration newParentConfig) {
    final int lastOrientation = getConfiguration().orientation;          // 2572
    super.onConfigurationChanged(newParentConfig);                       // 2573：向下传播
    if (mDisplayPolicy != null) {
        mDisplayPolicy.onConfigurationChanged();                         // 2575
        mPinnedTaskController.onPostDisplayConfigurationChanged();       // 2576
    }
    updateImeParent();                                                   // 2579
    if (mContentRecorder != null) mContentRecorder.onConfigurationChanged(lastOrientation); // 2583
}
private void updateBaseDisplayMetricsIfNeeded() {
    mWmService.mDisplayManagerInternal.getNonOverrideDisplayInfo(mDisplayId, mDisplayInfo); // 2778
    final int orientation = mDisplayInfo.rotation;                        // 2779
    final boolean rotated = (orientation == ROTATION_90 || orientation == ROTATION_270); // 2780
    final int newWidth = rotated ? mDisplayInfo.logicalHeight : mDisplayInfo.logicalWidth; // 2781
    final int newHeight = rotated ? mDisplayInfo.logicalWidth : mDisplayInfo.logicalHeight; // 2782
    final boolean displayMetricsChanged = mInitialDisplayWidth != newWidth || ...; // 2791
    final boolean physicalDisplayChanged = !newUniqueId.equals(mCurrentUniqueDisplayId); // 2798
    if (displayMetricsChanged || physicalDisplayChanged) {               // 2800
        if (physicalDisplayChanged)
            mDisplaySwitchTransitionLauncher.requestDisplaySwitchTransitionIfNeeded(...); // 2807
        updateBaseDisplayMetrics(mIsSizeForced ? mBaseDisplayWidth : newWidth, ...); // 2812
        configureDisplayPolicy();                                        // 2818
    }
}
```

**逐段讲解**：

- **行 2572-2573**：先记录旧方向再调 `super`，`super`（ConfigurationContainer/WindowContainer）把新配置沿子树传播——这是「旋转后所有窗口都拿到新 Configuration」的来源。
- **行 2575-2579**：`DisplayPolicy` 重算系统窗口与Insets；`PinnedTaskController` 重排画中画；`updateImeParent()` 处理输入法换父节点。
- **行 2778**：`getNonOverrideDisplayInfo` 取**未被 WMS 覆盖**的真实指标，避免自己的 override 反向影响判断（行 2777 注释）。

```mermaid
flowchart TD
    T1["DMS 或设置触发 DisplayInfo 变化"]
    T2["RootWindowContainer onDisplayChanged 行2523"]
    T3["DisplayContent onDisplayChanged 行5723"]
    T4["updateBaseDisplayMetricsIfNeeded 行2776"]
    T6 -->|是| T7 --> T8
    T6 -->|否| T8
    T8 --> T9 --> T10 --> T11 --> T12
```

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 新显示设备接入的完整时序

```mermaid
sequenceDiagram
    participant DMS as DisplayManagerService
    participant H as DMS Handler
    participant RWC as RootWindowContainer
    participant DC as DisplayContent
    DC->>SF: SurfaceControl build 与 Transaction apply 行1147 与 1103
    DC->>DC: new InputMonitor 行1109
    RWC->>RWC: startSystemDecorations 行2492
```

> 两处跨线程：DMS 通过 `sendMessage`（行 2404）异步投递；WMS 回调跑在 `mUiHandler`（行 1311），但要重新拿 `mGlobalLock`（行 2483）。Surface 变更由 `Transaction.apply`（行 1103）批量发给 SF。

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. DisplayContent 是什么？多屏在 WMS 里怎么组织？

**常考厂商**：华为 / 小米 / 字节跳动 / OPPO
**考点**：理解「一块屏一棵树」而非「多个 WMS」。

**答案**：

1. `DisplayContent extends RootDisplayArea`（行 263），是**每屏窗口树的根**，持有 `mDisplayId`（行 285）。
2. 全局只有一个 WMS 和一个 `RootWindowContainer extends WindowContainer<DisplayContent>`（行 169），其子节点是并列的各屏 DisplayContent。
3. 每屏私有 `DisplayAreaPolicy`（行 330）、`AppTransition`（行 337）、`WallpaperController`（行 1045）、`InsetsStateController`（行 1051）、`InputMonitor`（行 1109）——全是 per-display 的。

**加分项 / 追问**：副屏启动 Activity 会污染主屏转场吗？不会，`AppTransition` 每屏一份（行 1058）。

### Q2. DisplayArea 和 DisplayAreaPolicy 解决了什么问题？

**常考厂商**：字节跳动 / 小米 / 华为
**考点**：窗口层级从硬编码到策略化的演进。

**答案**：

1. `DisplayArea<T extends WindowContainer>`（行 68）是 DisplayContent 与具体容器之间的**可配置层级节点**，携带 `mType`、`mFeatureId`（行 70/72）。
2. 类型约束：`Type.checkChild`/`checkSiblings` 在 `onChildPositionChanged`（行 104-122）校验；只有 Type.ANY 可含 TaskDisplayArea（行 349）。
3. 默认策略实现是 `DisplayAreaPolicyBuilder.Result`（行 788）；`DisplayContent` 通过它 `getDefaultTaskDisplayArea`（行 867）与 `findAreaForWindowType`（行 829）。

**加分项 / 追问**：wallpaper 挂哪？通过 `findAreaForWindowType` 按 feature 找（行 6595），非硬编码容器。

### Q3. DisplayAreaPolicyBuilder.build 的算法是什么？

**常考厂商**：字节跳动 / 华为 / 腾讯
**考点**：Feature × layer 双循环 + 复用/新建判定。

**答案**：

1. `build(WindowManagerService)`（行 329）：`validate()`（行 330）→ 根 `HierarchyBuilder.build`（行 333）→ 返回 `Result`（行 346）。
2. `HierarchyBuilder.build`（行 486）取 `maxWindowLayerCount = policy.getMaxWindowLayer() + 1`（行 488），初始化 `areaForLayer[]` 指向 root（行 518-520）。
3. 双循环（行 524-552）：外层 Feature 按定义顺序（先定义者在上，注释行 525-526），内层遍历 layer。

**加分项 / 追问**：为什么可复用？复用保证 Z-order 连续（连续 layer 共享容器、减少层级深度）；被打断必须新建，否则不连续的 layer 被错误归组。

### Q4. DMS 和 WMS 在显示管理上如何分工？Display 增删链路？

**常考厂商**：华为 / 小米 / OPPO / 车厂
**考点**：跨服务边界与事件链路。

**答案**：

1. DMS 管**设备**：逻辑显示增删、DisplayInfo、颜色模式、显示电源（`DisplayManagerService.java` 行 1601/1618）。
2. WMS 管**窗口**：`RootWindowContainer` 实现 `DisplayManager.DisplayListener`（行 169-170）并注册（行 1311）。
3. 添加链：DMS 行 1633 `sendDisplayEventLocked` → 行 2404 handler → RWC `onDisplayAdded` 行 2481 → `getDisplayContentOrCreate` 行 2484 → `new DisplayContent` 行 1030 → `startSystemDecorations` 行 2492。

**加分项 / 追问**：本基线 WMS 注册了 `DisplayTransactionListener` 吗？**没有**，通道是 `DisplayManager.DisplayListener`（行 1311）。

### Q5. 屏幕旋转后，WMS 内部发生了什么？

**常考厂商**：所有厂商（高频）
**考点**：从 DisplayInfo 到窗口重排的完整链路。

**答案**：

1. DMS：`handleLogicalDisplayChangedLocked`（行 1642）→ `EVENT_DISPLAY_CHANGED`（行 1652）。
2. RWC `onDisplayChanged`（行 2523）持锁 → `displayContent.onDisplayChanged()`（行 2528）。
3. `updateBaseDisplayMetricsIfNeeded`（行 2776）经 `getNonOverrideDisplayInfo`（行 2778）取真实指标。

**加分项 / 追问**：旋转会重建 DisplayContent 吗？不会，只更新基线并重排（3.2 状态图）。

### Q6. TaskDisplayArea 是什么？和普通 DisplayArea 有何区别？

**常考厂商**：小米 / OPPO / vivo
**考点**：任务容器的层级归属。

**答案**：

1. `TaskDisplayArea extends DisplayArea<WindowContainer>`（行 74），持有 `mDisplayContent`（行 76），构造时赋值（行 206）。
2. 它是**任务的直接容器**；源码约束「只有 Type.ANY 的 DisplayArea 可包含 TaskDisplayArea」（`DisplayArea.java` 行 349-350）。
3. `DisplayAreaPolicyBuilder` 在 application 层叶子用 TaskDisplayArea 代替 Tokens（行 568-574）。

**加分项 / 追问**：分屏/小窗与多屏是同一层吗？不是。前者是同一 DisplayContent 内多 Task 的组织，后者是多个 DisplayContent。

### Q7. 窗口怎么找到该挂到哪个 DisplayArea？

**常考厂商**：字节跳动 / 华为 / 车厂
**考点**：窗口挂载路由逻辑。

**答案**：

1. 入口 `DisplayContent.findAreaForWindowType`（行 6584）。
2. 应用窗口（`FIRST_APPLICATION_WINDOW` ~ `LAST_APPLICATION_WINDOW`）→ `getTaskDisplayArea(options)`（行 6587）。
3. IME（`TYPE_INPUT_METHOD`/`TYPE_INPUT_METHOD_DIALOG`）→ `getImeContainer()`（行 6593）。注释行 6589-6591：IME 位置取决于聚焦的 EditText，由服务端决定而非 OEM 的 `mSelectRootForWindowFunc`。

**加分项 / 追问**：非 app token 如何设置 DisplayContent 引用？`addWindowToken`（行 1214）对非 app token 直接 `token.mDisplayContent = this`（行 1240）并 `findAreaForToken(token).asTokens().addChild(token)`（行 1243-1244）。

### Q8. Display 增删为什么要加锁？

**常考厂商**：华为 / 车厂 / 字节跳动
**考点**：并发与锁边界。

**答案**：

1. `onDisplayAdded`（行 2481）在 `synchronized (mService.mGlobalLock)`（行 2483）内完成建树→启动 decorations→清缓存。
2. `onDisplayRemoved`（行 2506）持锁（行 2512），先校验默认屏不可删（行 2508-2510），再 `remove()`（行 2517）。
3. `onDisplayChanged`（行 2523）持锁（行 2525）调 `displayContent.onDisplayChanged()`（行 2528）并更新 IME 策略缓存（行 2533）。

**加分项 / 追问**：`mGlobalLock` 与 ATMS 什么关系？WMS/ATMS 共享的全局锁（AMS 专题 `atm.getGlobalLock()`），避免两把锁死锁。

### Q9. DisplayInfo 的数据源是谁？WMS 为什么要反查 DMS？

**常考厂商**：小米 / OPPO / 华为
**考点**：服务间数据所有权。

**答案**：

1. 权威源是 **DMS**：`LogicalDisplay` 持有 DisplayInfo，`handleLogicalDisplayAddedLocked`（行 1601）配置颜色模式与电源控制器并投递事件。
2. WMS 构造时经 `initializeDisplayBaseInfo()`（行 1056）调 `getDisplayInfo(mDisplayId)`（行 2744）并 `copyFrom`（行 2746）到本地缓存。
3. 旋转时用 `getNonOverrideDisplayInfo`（行 2778）取不带 WMS 覆盖的真实值，避免 override 反馈循环。

**加分项 / 追问**：为什么区分 initial 与 base？initial 是不可变设备原始能力，base 是可被 WMS override 的当前基线；比较二者才知道是否被 size override 改变。

### Q10. 多屏场景下输入和动画怎么处理？

**常考厂商**：车厂 / 华为 / 字节跳动
**考点**：per-display 的输入与动画边界。

**答案**：

1. 输入：每屏 `new InputMonitor(mWmService, this)`（行 1109），各自投影窗口树为 InputWindowInfo；`mWmService.mInputManager.monitorInput("PointerEventDispatcher" + mDisplayId, mDisplayId)`（行 1067-1068）每屏一个 pointer 通道。
2. 动画：每屏独立 `AppTransition`（行 1058）与 `AppTransitionController`（行 1061）；`mWindowingLayer` 作旋转动画 leash 父节点（行 308 注释、行 1164）。
3. 图层：每屏根 `SurfaceControl` 不透明容器层（行 1144-1147），SF 中并列，最终合成到对应 DisplayDevice。

**加分项 / 追问**：外接屏拔掉后输入通道怎样？`onDisplayRemoved` 移除 DisplayContent（行 2517）时其 InputMonitor 与 PointerEventDispatcher 随之失效，IMS 侧通过 `updateInputWindows` 刷新（详见 06）。

---

## 5. 新手阅读指引

### 阶段一：建立坐标系（30 分钟）

#### 第 1 步：认住「一个 WMS、多棵树」

- **读什么**：本文 1.4 图 + `DisplayContent.java` 行 263-294、`RootWindowContainer.java` 行 169-170。
- **为什么读**：先记住「RWC 子节点是并列的 DisplayContent」，否则后面全盘皆错。
- **答案要点**：① `DisplayContent extends RootDisplayArea`（行 263）；② RWC 持有所有屏（行 169）；③ 每屏私有 `mDisplayId`（285）、`DisplayAreaPolicy`（330）、`AppTransition`（337）。

#### 第 2 步：理清 DMS 与 WMS 边界

- **读什么**：`DisplayManagerService.java` 行 1601-1633；`RootWindowContainer.java` 行 169-170、1311、2481-2535。
- **为什么读**：搞清「谁触发谁」——DMS 发事件，WMS 建树。
- **答案要点**：① DMS 末尾 `sendDisplayEventLocked`（行 1633）；② RWC 实现 listener（行 170）并注册（行 1311）；③ 三回调都在 `mGlobalLock` 下；④ 删主屏抛异常（行 2508）。

### 阶段二：跟一条新屏创建链路（1-2 小时）

#### 第 3 步：DisplayContent 构造

- **读什么**：`DisplayContent.java` 行 1030-1115，重点 1032、1045-1055、1056、1058-1061、1102-1109。
- **为什么读**：这段是专题的「功能目录」，读完知道每屏有哪些零件。
- **答案要点**：① 同 ID 抛异常（行 1033）；② `initializeDisplayBaseInfo`（1056）→ `getDisplayInfo`（2744）；③ `configureSurfaces`（1102）→ `Transaction.apply`（1103）；④ `new InputMonitor`（1109）。

#### 第 4 步：configureSurfaces 与策略树

- **读什么**：`DisplayContent.java` 行 1142-1169；`DisplayAreaPolicyBuilder.java` 行 329-348、486-500、518-552、568-592。
- **为什么读**：这是「窗口为什么挂在这里」的答案，也是最有算法味的部分。
- **答案要点**：① 根 Surface 是容器层（1145）；② policy 只创建一次（1149）；③ 双循环可复用则复用（544）、打断则新建（541）；④ `instantiateChildren`（588）+ `onHierarchyBuilt`（592）。

### 阶段三：跟进旋转与路由（1 小时）

#### 第 5 步：配置变更重排

- **读什么**：`DisplayContent.java` 行 2570-2592、2776-2818；`RootWindowContainer.java` 行 2523-2535。
- **答案要点**：① `super`（2573）向下传播；② 宽高对调（2781-2782）；③ `updateBaseDisplayMetrics`（2812）与 `configureDisplayPolicy`（2818）；④ 物理屏更换才触发转场（2807）。

#### 第 6 步：窗口挂载路由

- **读什么**：`DisplayContent.java` 行 6584-6597；`DisplayAreaPolicyBuilder.java` 行 829-831、867-874。
- **答案要点**：① 应用窗口走 TDA（6587）；② IME 直接 `getImeContainer`（6593）；③ 其他走策略（6595）；④ 默认 TDA 在行 867。

### 阶段四：动手验证（30 分钟）

```bash
adb shell dumpsys display                       # DMS 视角：逻辑显示与 DisplayInfo
adb shell dumpsys window displays               # WMS 视角：各 DisplayContent 的 id、尺寸、窗口树
adb shell dumpsys window policy                 # 显示策略：旋转与 Insets
adb shell wm size 1080x1920                     # 覆盖尺寸，验证 updateBaseDisplayMetrics 行2812
adb shell wm density 480
adb shell wm size reset && adb shell wm density reset
adb shell settings put system accelerometer_rotation 0
adb shell settings put system user_rotation 1   # 强制旋转，观察配置传播
adb shell dumpsys SurfaceFlinger --list         # SF 侧图层，与行1147 根 Surface 对照
```

**观察重点**：`dumpsys window displays` 里 `Display:{...}` 的 `mDisplayId`、宽高、旋转与窗口列表，直接对应本文 `DisplayContent`；执行 `wm size` 后可看到行 2812 的效果。

---

## 6. 边界说明

### 深入分析（强耦合的跨服务/Native 环节）

- **DMS 内部设备发现**：物理屏发现、LogicalDisplay 构建、热插拔属 DMS 与 `DisplayDevice`/`DisplayAdapter` 职责。本文只核实 WMS 可观察的调用点：行 1601/1642/1672/2402，不深入设备枚举与 HAL。
- **SurfaceFlinger 侧 DisplayDevice**：WMS 建 `SurfaceControl`（行 1147）并经 `Transaction.apply`（行 1103）提交；SF 如何建 DisplayDevice、绑定 HWC 属 Native（详见 `sf/02_display_pipeline`）。
- **DisplayManagerInternal**：路径 `frameworks/base/core/java/android/hardware/display/DisplayManagerInternal.java`（已核实存在）；WMS 用 `getDisplayInfo`（行 2744）与 `getNonOverrideDisplayInfo`（行 2778）反查。
- **输入投影**：每屏 `InputMonitor`（行 1109）如何投影为 InputWindowInfo、焦点如何更新属专题 06，本文只描述创建点。
- **动画执行**：每屏 `AppTransition`（行 1058）/`AppTransitionController`（行 1061）的职责与时序属专题 05。

### 简要说明（弱相关）

- **WindowManagerPolicy**：`getMaxWindowLayer()`（`DisplayAreaPolicyBuilder.java` 行 488 调用）由 policy 提供，具体实现在 `PhoneWindowManager`，不展开。
- **DisplayArea.Type 枚举细节**：`DisplayArea.java` 行 70 持 `mType`，`checkChild/checkSiblings`（行 108/120）做约束；枚举项未逐项核实行号，按方法级描述。
- **DisplaySwitchTransitionLauncher**：行 2807 的转场请求属转场专题，仅说明触发条件为 `physicalDisplayChanged`（行 2798）。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 DisplayContent 与多屏管理"]
    DMS["DisplayManagerService"]
    RWC["RootWindowContainer"]
    AB["DisplayAreaPolicyBuilder"]
    SELF -->|每屏 AppTransition| ATMS
    WMS -->|全局锁与策略提供者| SELF
    SELF -->|反查 DisplayInfo| DMS
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| DisplayManagerService | 发 Display 事件；被反查 DisplayInfo | `frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java` | 逻辑显示、DisplayInfo、显示电源 |
| RootWindowContainer | 实现 listener，创建/移除 DisplayContent | `frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java` | 全局窗口树根、Display 生命周期 |
| DisplayAreaPolicyBuilder | 生成 DisplayArea 层级与索引 | `frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicyBuilder.java` | 双循环建树、任务区/Ime 路由 |
| DisplayArea 与 TaskDisplayArea | 承载窗口容器、类型校验与遍历 | `frameworks/base/services/core/java/com/android/server/wm/DisplayArea.java`、`TaskDisplayArea.java` | 层级约束、任务挂载、重排 |
| WindowManagerService | 全局锁、策略提供者、DMI 句柄 | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 窗口系统总控、Surface 构建 |
| InputMonitor 与 IMS | 每屏窗口树投影为 InputWindowInfo | `frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java` | 输入窗口注册与焦点（专题 06） |
| SurfaceFlinger | 接收每屏根 SurfaceControl | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 图层合成与呈现（sf 系列） |
| ActivityTaskManagerService | 每屏转场与任务协作 | `frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java` | Activity/Task 管理（ams 系列） |

### 7.3 逐模块业务说明

**1. DisplayManagerService —— 设备与事件源。** DMS 管逻辑显示的发现/增删、DisplayInfo、颜色模式、显示电源。`handleLogicalDisplayAddedLocked`（行 1601）完成设备侧配置后 `sendDisplayEventLocked`（行 1633），经 handler（行 2404）异步投递 WMS；WMS 反过来通过 `DisplayManagerInternal` 反查（行 2744/2778）。**边界**：DMS 管「有几块屏、能力如何」，不关心屏上有什么窗口；WMS 不碰设备枚举与 HWC。

**2. RootWindowContainer —— 全局根与 Display 生命周期。** 它是 DisplayContent 的父（行 169），实现 `DisplayManager.DisplayListener`（行 170）并注册（行 1311）。`onDisplayAdded`（2481）→ `getDisplayContentOrCreate`（2484）建树；`onDisplayRemoved`（2506）→ `remove()`（2517）拆树；`onDisplayChanged`（2523）→ `displayContent.onDisplayChanged()`（2528）重排。**边界**：管屏幕级生命周期与全局焦点协调，屏内组织交给 DisplayContent。

**3. DisplayAreaPolicyBuilder —— 层级策略构建者。** DisplayContent 在 `configureSurfaces`（行 1142）通过 `instantiate`（行 1152）拿策略实例，默认由 `Result`（行 788）承担。`build`（行 329）校验后由 `HierarchyBuilder.build`（行 486）双循环生成树，`instantiateChildren`（行 588）创建真实节点、`onHierarchyBuilt`（行 592）缓存索引。**边界**：只管层级结构与查找索引，不决定窗口尺寸与布局。

**4. DisplayArea 与 TaskDisplayArea —— 窗口容器骨架。** `DisplayArea`（行 68）提供类型校验（行 104-122）与遍历（行 347/420）；`TaskDisplayArea`（行 74）是任务直接容器，持 `mDisplayContent`（行 76），变化触发重排（行 417）。**边界**：管容器结构与层级约束，绘制内容与动画属性由 `WindowState`/`WindowStateAnimator` 负责。

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

- **「多屏 = 多个 WMS」——错。** 只有一个 WMS，多屏是 RWC 下并列的多个 DisplayContent（行 263）。
- **「旋转会重建 DisplayContent」——错。** 只更新基线并重排（3.2），只有 `EVENT_DISPLAY_REMOVED`（行 1681）才到 `remove()`（行 2517）。
- **「DisplayInfo 以 WMS 为准」——错。** 权威在 DMS，WMS 用行 2744/2778 反查缓存。
- **「WMS 注册了 DisplayTransactionListener」——本基线不成立。** 通道是 RWC 实现 `DisplayManager.DisplayListener`（行 170）并在行 1311 注册；`DisplayTransactionListener` 在本基线仅用于 DMS 内部 `performTraversal` 同步（`DisplayManagerService.java` 行 766），不负责 Display 增删事件。

### 8.2 可用调试命令

```bash
adb shell dumpsys display                       # 逻辑显示、DisplayInfo、显示设备
adb shell dumpsys window displays               # 各 DisplayContent 的 id、尺寸、窗口树
adb shell dumpsys window policy                 # 旋转与 Insets 决策
adb shell wm size 1080x1920 && adb shell wm density 480
adb shell wm size reset && adb shell wm density reset
adb shell settings put system accelerometer_rotation 0 && adb shell settings put system user_rotation 1
adb shell dumpsys SurfaceFlinger --list         # 与主屏根 Surface 行1147 对照
```

### 8.3 版本差异（本基线现状）

- **事件通道是 `DisplayManager.DisplayListener`**：RWC 行 170 实现、行 1311 注册；到 WMS 未用 `DisplayTransactionListener`（该接口在 `DisplayManagerService.java` 行 766 用于 `performTraversal` 同步）。
- **厂商定制字段**：DisplayContent 含 `mDwpcHelper`（行 2749）、`mContentRecorder`（行 315）等，首次阅读可跳过。
- **PendingArea 双循环保留**：本基线完整保留 Feature × layer 双循环（行 518-583），是理解层级的关键。
- **DisplayManagerInternal 路径**：`frameworks/base/core/java/android/hardware/display/DisplayManagerInternal.java`（已核实），非 `com/android/server/display/` 下。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把「读懂多屏窗口树」变成「讲得出」：先用 ZPD 判断自己缺哪块脚手架，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮扛同事追问、第 3 轮讲给面试官并迁移到「设备与策略分层」类新场景。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道屏幕旋转、多屏显示、DMS 是显示管理服务；知道 WMS 管窗口 | 不看本文能说出「设备能力与窗口布局是两件事，通常由不同服务负责」 | 答不出先补 `wms/01_launch` 中 WMS 与 DMS 的启动关系 |
| 最近发展区（借力可学会） | 「一个 WMS、多棵 `DisplayContent` 树」、`DisplayContent` 构造与 `configureSurfaces`、`DisplayAreaPolicyBuilder` 的 Feature × layer 双循环、DMS 经 `DisplayManager.DisplayListener` 推送增删改、旋转时 `updateBaseDisplayMetricsIfNeeded` 重排与 `findAreaForWindowType` 路由 | 借助 2.1-2.6 的代码锚点与 3.1 时序，能复述新屏接入与旋转重排两条链路 | 先看 1.4 图与 2.1 → 顺 2.2-2.6 读码 → 合上文档画两条时序 → 卡壳处回看对应行 |
| 超出当前区（暂不要求） | DMS 物理屏发现与 HAL、SurfaceFlinger 的 `DisplayDevice`/HWC 绑定、`PhoneWindowManager.getMaxWindowLayer` 实现细节、`DisplayArea.Type` 枚举逐项行号 | 知道属于设备枚举/合成/策略实现边界即可，不要求改 | 读第 6 章边界说明；后续看 `sf/02_display_pipeline`、`wms/05_animation` |

**先行组织者（读前 30 秒）**：把多屏想成「一栋公寓和每户的户型图」——WMS 是唯一的物业公司，每个逻辑屏幕是独立一户（`DisplayContent`），每户有自己的户型（`DisplayArea` 层级）、自己的门牌（`mDisplayId`）、自己的装修队（`WallpaperController`、`AppTransition`）。开发商（DMS）负责告诉你「新交房一户、某户换了户型或拆了一户」，物业收到通知后去建/改/拆对应的户型图。

**本专题 3 个代码锚点（记住这 3 处，多屏主链就散不了）**：
1. `DisplayContent.java` 行 263 `class DisplayContent extends RootDisplayArea` 与行 285 `mDisplayId`：每屏一棵独立树的根。
2. `RootWindowContainer.java` 行 170/1311 实现并注册 `DisplayManager.DisplayListener`，行 2481 `onDisplayAdded` 持 `mGlobalLock`（行 2483）调 `getDisplayContentOrCreate`（行 2484）。
3. `DisplayAreaPolicyBuilder.java` 行 486-552 的 `HierarchyBuilder.build` 双循环（行 524-552、复用行 544、新建行 541）：层级树的生成算法。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 `DisplayArea`、`PendingArea`、`Policy` 这些词，讲清「屏幕来去、旋转时系统内部怎么整理窗口」。

**我的 30 秒人话版**：
> 系统里只有一个管窗口的物业（WMS），但每块屏幕各有一份独立的花名册（`DisplayContent`），互不干扰。屏幕是插是拔、换没换方向，由管硬件的部门（DMS）发通知；物业收到通知后，在共享的大锁里给新屏建一份花名册，按事先配好的「分区规则」（策略）把窗口分到不同区域：任务区下面放壁纸，任务区上面放状态栏。旋转时不用重建花名册，只需要重新量尺寸、重算宽高，然后让所有窗口更新配置。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「为什么每块屏都有一份」 | `DisplayContent.java` 行 263 继承 `RootDisplayArea`；构造行 1045/1051/1058 每屏独立创建 `WallpaperController`/`InsetsStateController`/`AppTransition` | 每屏的尺寸、密度、旋转、Insets、转场都不同，合成一棵树会让副屏受主屏影响；所以是并列的多棵树 |
| 「分区规则从哪来」 | `configureSurfaces` 行 1149-1154 当 `mDisplayAreaPolicy == null` 时 `instantiate` 策略；`DisplayAreaPolicyBuilder` 行 329 `build` | 策略在首次配置 Surface 时创建一次，由 `DisplayAreaPolicyBuilder` 按 Feature × layer 生成 `DisplayArea` 树，后续查找区域靠它 |
| 「旋转为什么不重建」 | `updateBaseDisplayMetricsIfNeeded` 行 2776-2818：宽高对调（行 2781-2782）、`updateBaseDisplayMetrics`（行 2812）、`configureDisplayPolicy`（行 2818）；只有 `EVENT_DISPLAY_REMOVED` 行 1681 才到 `remove()` 行 2517 | 旋转只改基线尺寸与策略并触发重排；只有屏幕被真正移除才拆树 |

**本轮过关标准**：合上文档，能用「物业 + 若干户花名册 + 分区规则 + 开发商通知」讲清新屏接入与旋转重排，并说出「一个 WMS、多棵 DisplayContent 树」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 4 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：DMS 和 WMS 怎么分工？Display 增删事件走哪条通道？
   - **答**：DMS 管设备（`DisplayManagerService.java` 行 1601 配置颜色模式、行 1618 电源控制器、行 1633 `sendDisplayEventLocked` 经行 2404 handler 异步投递）；WMS 管窗口，`RootWindowContainer` 实现 `DisplayManager.DisplayListener`（行 170）并注册（行 1311），回调在 `mUiHandler` 上但仍需 `mGlobalLock`（行 2483）。
   - **源码证据**：第 2.5 节、Q4；本基线不用 `DisplayTransactionListener`（行 766 仅用于 DMS 内部 `performTraversal` 同步）。
2. **追问**：`DisplayAreaPolicyBuilder` 双循环里为什么有时复用 `featureArea`、有时新建？
   - **答**：外层遍历 Feature（先定义者在上），内层遍历 layer；当当前 Feature 适用该 layer 且父节点就是 `areaForLayer[layer]` 时复用（行 544），被别的 Feature 打断则新建 `PendingArea`（行 541-542），不适用置空（行 549），这样保证 Z-order 连续。
   - **源码证据**：第 2.4 节、Q3 追问。
3. **追问**：窗口怎么知道该挂到哪个 `DisplayArea`？
   - **答**：入口 `DisplayContent.findAreaForWindowType`（行 6584）：应用窗口走 `getTaskDisplayArea`（行 6587），IME 走 `getImeContainer`（行 6593），其它按策略找（行 6595）；非 app token 由 `addWindowToken`（行 1214）设 `mDisplayContent`（行 1240）并 `asTokens().addChild(token)`（行 1243-1244）。
   - **源码证据**：第 4 章 Q7、第 5 章第 6 步。
4. **追问**：旋转后 `updateBaseDisplayMetricsIfNeeded` 为什么要调 `getNonOverrideDisplayInfo`？
   - **答**：行 2778 取未被 WMS 覆盖的真实指标，避免 `wm size`/`wm density` 设置出的 override 反向影响变化判断；行 2798 用 `mCurrentUniqueDisplayId` 判断物理屏更换，只有它变化才触发 display switch 转场（行 2807）。
   - **源码证据**：第 2.6 节、Q9、Q5 追问。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「多屏 = 多个 WMS」→ 错。只有一个 WMS，多屏是 `RootWindowContainer` 下并列的多个 `DisplayContent`（行 263）。
- **反例 2**：「旋转会重建 DisplayContent」→ 错。只更新基线并重排，只有 `EVENT_DISPLAY_REMOVED`（行 1681）才到 `remove()`（行 2517）。
- **反例 3**：「DisplayInfo 以 WMS 为准」→ 错。权威在 DMS，WMS 用行 2744/2778 反查缓存。
- **反例 4**：「WMS 注册了 `DisplayTransactionListener` 接收屏幕事件」→ 本基线不成立。通道是 RWC 的 `DisplayManager.DisplayListener`（行 170/1311）。
- **边界**：`handleLogicalDisplayAddedLocked` 末尾 `sendMessage`（行 2404）异步投递，避免持 `mSyncRoot` 回调 WMS；回调虽然跑在 `mUiHandler`，改树仍需 `mGlobalLock`。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出「一个 WMS、多棵 DisplayContent 树」或把 `RootWindowContainer` 说成每屏一个 → 回看 1.4、2.1、Q1。
2. 讲不清 `DisplayAreaPolicyBuilder.build` 的复用/新建判定，或不知道 `DisplayAreaPolicy` 只创建一次（行 1149）→ 回看 2.3、2.4、Q3。
3. 说不出旋转链路中的行 2778/2812/2818 或误以为旋转重建 `DisplayContent` → 回看 2.6、Q5、Q9。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用三句话 + 一张手绘板书讲清多屏管理，并能迁移到「设备事件驱动策略树」的其他系统服务。

**三句话压缩版**：
1. **是什么**：WMS 全局单例，每块逻辑屏对应一个 `DisplayContent`（行 263，`mDisplayId` 行 285），持每屏私有的 `DisplayAreaPolicy`（行 330）、`AppTransition`（行 337）、`WallpaperController`（行 1045）、`InsetsStateController`（行 1051）、`InputMonitor`（行 1109）。
2. **怎么走**：DMS `handleLogicalDisplayAddedLocked`（行 1601）→ `sendDisplayEventLocked`（行 1633）→ handler（行 2404）→ RWC `onDisplayAdded`（行 2481，持 `mGlobalLock` 行 2483）→ `getDisplayContentOrCreate`（行 2484）→ `new DisplayContent`（行 1030）→ 构造 `configureSurfaces`（行 1102，`instantiate` 策略行 1152）→ `Transaction.apply`（行 1103）→ `startSystemDecorations`（行 2492）；层级由 `HierarchyBuilder.build`（行 486）双循环生成（行 541/544）。
3. **为什么/边界**：每屏独立避免属性互相污染，策略化让 OEM 可换层级，共享全局锁保证与 ATMS/输入/动画串行；DMS 设备发现、SF 合成与 `PhoneWindowManager` 层数定义属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部画 `WMS 单例 → RootWindowContainer 169`，下面并列画两个框 `DisplayContent 0`、`DisplayContent 1`，各标「mDisplayId 285 / Policy 330 / AppTransition 337」。
- 左侧画 `DMS 1601 → sendDisplayEventLocked 1633 → Handler 2404 → RWC.onDisplayAdded 2481 → getDisplayContentOrCreate 2484 → new DisplayContent 1030`。
- 每个 DisplayContent 框内画三层：`DisplayArea（任务之上）`、`TaskDisplayArea`、`DisplayArea（任务之下）`，旁边标 `configureSurfaces 1142 → policy 实例化 1152 → build 486`。
- 底部画旋转返向箭头：`onDisplayChanged 2523 → 2528 → updateBaseDisplayMetricsIfNeeded 2776 → 宽高对调 2781-2782 → 2812 → 2818`。

**迁移题（换场景仍用同一框架）**：
- 问题：如果副屏外接后窗口没出现或层级错乱，按本文框架怎么分步排查？
- 参考思路：先看 `dumpsys display` 确认 DMS 是否已有该逻辑显示；再看 `dumpsys window displays` 是否有对应 `DisplayContent` 与窗口树（对应 `onDisplayAdded` 行 2481 是否完成）；再查 `findAreaForWindowType`（行 6584/6587/6593）路由与 `DisplayAreaPolicyBuilder` 的 `build`/`FindArea` 结果；最后核对策略与尺寸（行 2812/2818）及 SF 侧 `dumpsys SurfaceFlinger --list` 是否出现行 1147 的根 Surface。
- **参考思路的正确性提示**：具体故障需以现场 dumpsys 与日志为准，本文行号只对应本基线。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出「DMS 事件 → RWC → DisplayContent → DisplayAreaPolicy → 窗口树」的新屏接入链路并标关键行号。
2. 解释「为什么一个 WMS 可以管多块屏」以及旋转为什么不重建 `DisplayContent`。
3. 给定「外接屏旋转后布局错乱」，用行 2573 配置传播、行 2778 真实指标、行 2812/2818 重排三处给出排查顺序。

**回到原文补课路径**：
- 设备边界与事件：回看 2.5、Q4、Q9。
- DisplayContent 构造与 Surface：回看 2.1-2.3、第 5 章第 3 步。
- 策略建树与路由：回看 2.4、Q2/Q3/Q6/Q7。
- 旋转与调试：回看 2.6、Q5、第 6、8 章；衔接 `wms/03_window_hierarchy`、`wms/05_animation`、`sf/02_display_pipeline`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
