# Demo 04：一屏多显（setCrop 区域裁剪，深度版）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应：`sf/07_customization/SurfaceFlinger深度定制实战.md` 案例「一屏多显」、`sf/08_practice` 实战四
> 落地方式：系统应用 / system_server 内的 Java 控制器，基于 `SurfaceControl.Transaction.setCrop` + `mirrorSurface`
> 源码基线：Android 13 / TP1A（MTK 定制分支）；本文所有行号均在 `~/aosp` 上以 `grep -n` / `sed -n` 亲自核对
> 一句话：**一块物理屏切成多个显示区，靠的是图层几何（crop + transform + Z），不是新建 Display。**

---

## 一、场景与需求

### 1.1 两个真实战场

**手机侧：折叠屏 / 分屏 / 画中画 / 息屏显示**

- 折叠屏展开后，设置页左侧导航、右侧内容，本质是同一个 Window 容器下的两块区域。
- 视频 App 的画中画，系统希望「同一路解码输出」既在主界面小窗显示，又在投屏/录制中再采样一次。
- 车机投屏倒灌场景：手机画面以一路 buffer 进入车机，车机中控要同时显示「全屏镜像」和「右下角小窗预览」。

**车机 / DVR 侧：一屏多区**

- 中控 1280x720 一块屏，左侧导航 800x720，右侧媒体卡片 480x360，底部状态栏 1280x80。
- DVR 记录仪：前摄 1920x1080 全屏预览，右上角画中画后摄 480x270，左下角叠加 OSD 信息条。
- 仪表：车速数字、报警图标、ADAS 可视化三块区域共享同一块 TFT，但由不同进程生产。

### 1.2 业务痛点

| 痛点 | 具体表现 | 传统做法的代价 |
|---|---|---|
| 新建 Display 太重 | 每个区域一个 VirtualDisplay，需要 DisplayManager 注册、WMS 建 DisplayContent、Input 建关联 | 内存 + 几 MB，启动 + 几十 ms，多屏策略复杂 |
| 输入映射错位 | 画面裁到右下角，触摸仍按全屏坐标命中 | 需要改 `touchableRegion`，否则「画在这、摸在那」 |
| 同一 buffer 想显示多次 | 应用只生产一路 Surface，却要在多个区域出现 | 复制 buffer 成本高，容易触发 BufferQueue 反压 |
| 带宽与合成压力 | 3 个区域都显示 1080p，HWC overlay 数量不够就掉 GPU | 掉帧、发热、功耗上升 |
| 旋转/分辨率变化 | 区域写死坐标，旋转后全部错位 | 需要监听 Configuration 重算 |

### 1.3 验收指标（可量化）

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 区域几何误差 | ≤ 1 px | 截图后按目标 Rect 比对边缘像素 |
| 首帧生效延迟 | ≤ 2 帧（120Hz 下 ≤ 16.7ms） | `atrace` 中 `apply` 到下一次 `onMessageRefresh` |
| 触摸命中正确率 | 100% | 区域四角 + 中心各点 10 次，`dumpsys input` 对照 |
| 掉帧率 | < 1%（60s 滑动） | `dumpsys SurfaceFlinger --latency` 统计 vsync 间隔 |
| SF 主线程增量 | ≤ 0.3 ms/帧（3 个镜像层） | `top -H -p $(pidof surfaceflinger)` 对比开关前后 |
| 额外内存 | ≤ 2 MB（仅图层元数据，不复制 buffer） | `dumpsys meminfo surfaceflinger` |
| 回退 | 属性置 false 后 1 帧内恢复 | `persist.sys.sf.demo.splitdisplay=false` |

> 注意：这里的「一屏多显」是**图层级分区**，不是「同一内容复制到多块物理屏」。后者属于多屏异显，见 `03_multidisplay`。

---

## 二、AOSP 原生实现全景

### 2.1 全景分层：从 Java 一行调用到 HWC 的 src crop

```mermaid
graph TD
    APP["系统应用或 system_server"] --> TX["SurfaceControl.Transaction"]
    TX -->|nativeSetWindowCrop| JNI["android_view_SurfaceControl JNI"]
    JNI -->|Binder| SF["SurfaceFlinger setTransactionState"]
    SF --> L["Layer setCrop"]
    L --> GEO["Layer computeBounds"]
    GEO --> FE["LayerFE CompositionState geomCrop"]
    FE --> CE["CompositionEngine OutputLayer"]
    CE -->|setSourceCrop setDisplayFrame| HWC["HWComposer HWC2 Layer"]
    HWC --> PANEL["Display Driver 面板"]
```

这张图要建立的核心认知：**`setCrop` 不是一个「画图 API」，而是改图层几何状态的事务**。它经过 Binder 到达 SF 后，先改 `Layer::State`，再在下一帧 `commit` 时重算 `mBounds`，最后由 CompositionEngine 换算成 HWC 的 `sourceCrop` 与 `displayFrame`。任何一环没走到，画面就不会变。

### 2.2 Java 侧：setCrop 的真实实现与语义

先看 `SurfaceControl.Transaction` 的两个入口。`setWindowCrop` 是旧 API，`setCrop` 是新 API，二者最终都调用同一个 JNI 方法 `nativeSetWindowCrop`。

```java
// frameworks/base/core/java/android/view/SurfaceControl.java 行 3218-3250
        /**
         * @deprecated Use {@link #setCrop(SurfaceControl, Rect)} instead.
         */
        @Deprecated
        @UnsupportedAppUsage
        public Transaction setWindowCrop(SurfaceControl sc, Rect crop) {
            checkPreconditions(sc);
            if (crop != null) {
                nativeSetWindowCrop(mNativeObject, sc.mNativeObject,
                        crop.left, crop.top, crop.right, crop.bottom);
            } else {
                nativeSetWindowCrop(mNativeObject, sc.mNativeObject, 0, 0, 0, 0);
            }
            return this;
        }

        /**
         * Bounds the surface and its children to the bounds specified. Size of the surface will be
         * ignored and only the crop and buffer size will be used to determine the bounds of the
         * surface. If no crop is specified and the surface has no buffer, the surface bounds is
         * only constrained by the size of its parent bounds.
         */
        public @NonNull Transaction setCrop(@NonNull SurfaceControl sc, @Nullable Rect crop) {
            checkPreconditions(sc);
            if (crop != null) {
                Preconditions.checkArgument(crop.isValid(), "Crop isn't valid.");
                nativeSetWindowCrop(mNativeObject, sc.mNativeObject,
                        crop.left, crop.top, crop.right, crop.bottom);
            } else {
                nativeSetWindowCrop(mNativeObject, sc.mNativeObject, 0, 0, 0, 0);
            }
            return this;
        }
```

逐段讲解：

1. **参数是 layer 本地坐标，不是屏幕坐标。** 注释里写得很清楚：crop 会把 surface 及其子层都限制在这个矩形内，surface 自身尺寸被忽略，最终边界由「crop ∩ buffer size」决定。也就是说，crop 是「在图层自己的坐标系里挖一个窗口」，不是「在屏幕上框一块地」。
2. **`null` 与空 Rect 等价于清空裁剪。** 代码走 `0,0,0,0`，native 侧把它当作 empty crop。工程上不要用 `Rect(0,0,0,0)` 表达「裁到左上角一个像素」——那是无效 Rect，会被 `isValid` 拒绝。
3. **`crop.isValid()` 只校验 `right > left && bottom > top`。** 它**不校验** crop 是否超出 buffer。超出部分会在 SF 的 `calculateInitialCrop` 里被 `intersect(layerState.geomBufferSize)` 夹掉，见 2.5 节。
4. **同一个 SurfaceControl 只能有一个 crop。** 这是本 Demo 最重要的边界：`Layer::setCrop` 写的是 `mDrawingState.crop` 单值字段（`Layer.cpp` 行 1073）。所以「同一 buffer 多次提交不同 crop」不能靠给一个层反复设不同 crop 实现，必须**克隆出多个镜像层**，见 2.7 节。
5. **事务是批量的。** `setCrop` 只记录到 transaction 里，`apply()` 才一次性下发（`SurfaceControl.java` 行 2844、2879）。因此 3 个区域的几何必须放在同一个 transaction 里，避免中间帧出现「位置变了但裁剪没变」的撕裂。

### 2.3 Binder 到 SF：事务如何落到 Layer

`apply()` 触发 `nativeApplyTransaction`，最终进入 `SurfaceFlinger::setTransactionState`，再由 `setClientStateLocked` 按 `what` 掩码逐项应用。命中 `eCropChanged` 后调用 `layer->setCrop(s.crop)`（`SurfaceFlinger.cpp` 行 5479），返回 true 才置 `eTraversalNeeded`。注意 `eTransformChanged`（行 5471）与 `eCropChanged` 是两条独立通道，最终在 `computeBounds` 汇合——这是后文区分 crop 与 matrix 的关键。

三个工程细节：`eCropChanged` 只有客户端真的调过 `setCrop` 才置位，SF 不会每帧重算所有层的 crop；返回 `true` 才触发遍历，`Layer::setCrop` 内部做了「值没变就返回 false」的短路（行 1073-1075）；crop 变化不等于 transform 变化，两者各自触发几何脏，但都不会重建 buffer。

接着看 `Layer::setCrop` 本体：

```cpp
// frameworks/native/services/surfaceflinger/Layer.cpp 行 1073-1082
bool Layer::setCrop(const Rect& crop) {
    if (mDrawingState.requestedCrop == crop) return false;
    mDrawingState.sequence++;
    mDrawingState.requestedCrop = crop;
    mDrawingState.crop = crop;

    mDrawingState.modified = true;
    setTransactionFlags(eTransactionNeeded);
    return true;
}
```

三个细节决定后面的行为：

1. **`sequence++`**。这不是普通的版本号，它是「内容/几何代次」。`Layer::doTransaction` 里只要发现 `s.sequence != mLastCommittedTxSequence`，就强制 `flags |= eVisibleRegion`（`Layer.cpp` 行 773-776）。于是**改一次 crop 等价于宣告「这个层的可见区域脏了」**。
2. **`requestedCrop` 与 `crop` 双写**。`requestedCrop` 保留客户端原始请求，`crop` 是实际生效值；某些父层裁剪/缩放场景下二者会不同。调试时不要只看 `requestedCrop`。
3. **`setTransactionFlags(eTransactionNeeded)`** 把层挂到 SF 的事务链表，下一次 `commit` 才会真正 `doTransaction`。这意味着 `apply()` 返回不代表画面已变，只代表「事务已入队」。

### 2.4 几何计算：crop 如何变成屏幕上的一个矩形

这是整条链路的核心。`Layer::computeBounds` 在每次几何脏时递归计算每个层的 `mBounds` 与 `mScreenBounds`。

```cpp
// frameworks/native/services/surfaceflinger/Layer.cpp 行 400-416
    // Calculate source bounds
    mSourceBounds = computeSourceBounds(parentBounds);

    // Calculate bounds by croping diplay frame with layer crop and parent bounds
    FloatRect bounds = mSourceBounds;
    const Rect layerCrop = getCrop(s);
    if (!layerCrop.isEmpty()) {
        bounds = mSourceBounds.intersect(layerCrop.toFloatRect());
    }
    bounds = bounds.intersect(parentBounds);

    mBounds = bounds;
    mScreenBounds = mEffectiveTransform.transform(mBounds);
```

逐行拆解：

- `mSourceBounds` 是「这个层自己认为的内容范围」，通常等于 buffer 尺寸按 buffer transform 换算后的矩形。
- `mSourceBounds.intersect(layerCrop)`：crop 只做**求交**，不做平移。所以 crop 的原点必须是 layer 本地坐标的原点，否则得到的是「偏移后的子区域」，画面会整体位移，这是最常见的「裁完位置不对」根因。
- `bounds.intersect(parentBounds)`：父层的裁剪会传递下来。**给镜像根层设 crop，等价于同时裁掉它的所有子层**，这正是「一块 buffer 多个区域」能成立的原因。
- `mScreenBounds = mEffectiveTransform.transform(mBounds)`：crop 发生在 transform **之前**。也就是说，先裁内容，再做缩放/旋转/平移。顺序搞反（先缩放再裁）会得到完全不同的结果。

用一张数据流图把顺序固定下来：

```mermaid
flowchart LR
    B["buffer 尺寸"] --> S["mSourceBounds"]
    C["layer crop"] --> I["求交"]
    S --> I
    I --> P["与 parentBounds 求交"]
    P --> M["mBounds"]
    M --> T["乘 mEffectiveTransform"]
    T --> SB["mScreenBounds"]
    SB --> DF["HWC displayFrame"]
    I --> SC["HWC sourceCrop"]
```

图里要特别注意：**`sourceCrop` 来自 crop 与 buffer 的交集，`displayFrame` 来自 bounds 乘变换**。二者尺寸不一致就会触发缩放，`OutputLayer::needsFiltering` 用它们是否相等来判断（`OutputLayer.cpp` 行 806-808）。

### 2.5 合成侧：sourceCrop 与 displayFrame 的计算

`OutputLayer::calculateInitialCrop` 先把 crop 夹到视口与 buffer 内，避免越界采样。

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 73-105
Rect OutputLayer::calculateInitialCrop() const {
    const auto& layerState = *getLayerFE().getCompositionState();

    // apply the projection's clipping to the window crop in
    // layerstack space, and convert-back to layer space.
    FloatRect activeCropFloat =
            reduce(layerState.geomLayerBounds, layerState.transparentRegionHint);

    const Rect& viewport = getOutput().getState().layerStackSpace.getContent();
    const ui::Transform& layerTransform = layerState.geomLayerTransform;
    const ui::Transform& inverseLayerTransform = layerState.geomInverseLayerTransform;
    // Transform to screen space.
    activeCropFloat = layerTransform.transform(activeCropFloat);
    activeCropFloat = activeCropFloat.intersect(viewport.toFloatRect());
    // Back to layer space to work with the content crop.
    activeCropFloat = inverseLayerTransform.transform(activeCropFloat);
    // ...
    Rect activeCrop{activeCropFloat};
    if (!activeCrop.intersect(layerState.geomBufferSize, &activeCrop)) {
        activeCrop.clear();
    }
    return activeCrop;
}
```

这段代码回答了三个工程问题：

1. **crop 越界不会崩，只会被夹。** 最后一步 `intersect(geomBufferSize)` 保证不会采到 buffer 外的像素。但如果 crop 完全在 buffer 外，`activeCrop.clear()` 让整层变空，画面直接消失——这是「设了 crop 却什么都看不到」的典型原因。
2. **crop 会考虑父层/视口裁剪。** `reduce(geomLayerBounds, transparentRegionHint)` 先扣掉透明区，再与视口求交，所以超出屏幕的部分不会进入 HWC。
3. **crop 与 transform 的逆变换配套。** 先把 crop 变换到屏幕空间裁视口，再逆变换回 layer 空间。如果 layer 有旋转，crop 矩形的「边」在屏幕空间不是轴对齐的，代码用包围盒近似，这是旋转场景下 1-2px 误差的来源。

真正下发给 HWC 的是 `writeOutputDependentGeometryStateToHWC`：

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 429-441
    if (auto error = hwcLayer->setDisplayFrame(displayFrame); error != hal::Error::NONE) {
        ALOGE("[%s] Failed to set display frame [%d, %d, %d, %d]: %s (%d)",
              getLayerFE().getDebugName(), displayFrame.left, displayFrame.top, displayFrame.right,
              displayFrame.bottom, to_string(error).c_str(), static_cast<int32_t>(error));
    }

    if (auto error = hwcLayer->setSourceCrop(sourceCrop); error != hal::Error::NONE) {
        ALOGE("[%s] Failed to set source crop [%.3f, %.3f, %.3f, %.3f]: "
              "%s (%d)",
              getLayerFE().getDebugName(), sourceCrop.left, sourceCrop.top, sourceCrop.right,
              sourceCrop.bottom, to_string(error).c_str(), static_cast<int32_t>(error));
    }
```

- `displayFrame` 是整数 Rect，单位是 layer stack 空间（近似屏幕像素）。
- `sourceCrop` 是 FloatRect，单位是 buffer 像素，允许小数——因为缩放后可能落在半像素上。
- 两者都失败只打日志，不会中断合成；HWC 会退回上一次有效值，表现为「偶发一帧位置错」。排错时要抓这行 `ALOGE`。

### 2.6 完整调用时序

```mermaid
sequenceDiagram
    participant CTL as 区域控制器
    participant TX as Transaction
    participant SF as SurfaceFlinger
    participant LY as Layer
    participant CE as CompositionEngine
    participant HW as HWC
    CTL->>TX: setCrop setPosition setMatrix setLayer
    CTL->>TX: apply
    TX->>SF: setTransactionState
    SF->>LY: setClientStateLocked 命中 eCropChanged
    LY->>LY: setCrop 写 crop 并 sequence 加一
    SF->>SF: commit 应用事务
    SF->>LY: doTransaction 返回 eVisibleRegion
    SF->>LY: computeBounds 求交 crop 与 parentBounds
    SF->>CE: present 传入 CompositionRefreshArgs
    CE->>CE: calculateOutputSourceCrop 与 calculateOutputDisplayFrame
    CE->>HW: setSourceCrop 与 setDisplayFrame
    HW->>HW: 按 src crop 采样并送显
```

这张时序图对应四个可打断点，也是排错时的四个观察位：

1. `apply` 之后事务是否真的到了 SF：看 `dumpsys SurfaceFlinger` 的 pending transaction 计数，或 `atrace` 的 `setTransactionState`。
2. `setCrop` 是否命中：看 `eCropChanged` 是否置位，值没变会被短路。
3. `computeBounds` 是否重算：看 `mVisibleRegionsDirty` 是否被置 true（`SurfaceFlinger.cpp` 行 4270、4311）。
4. HWC 是否接受：看 `setSourceCrop` 的 `ALOGE`。

### 2.7 同一 buffer 多次显示：mirrorSurface 是唯一正解

前文说过 `Layer::setCrop` 是单值字段，一个层只能有一个 crop。要在三个区域显示同一路 buffer 的不同部分，必须创建三个**镜像层**，每个镜像层各自 setCrop。

Java 侧的入口是隐藏 API：

```java
// frameworks/base/core/java/android/view/SurfaceControl.java 行 2690-2701
     *
     * @param mirrorOf The root of the hierarchy that should be mirrored.
     * @return A SurfaceControl that's the parent of the root of the mirrored hierarchy.
     *
     * @hide
     */
    public static SurfaceControl mirrorSurface(SurfaceControl mirrorOf) {
        long nativeObj = nativeMirrorSurface(mirrorOf.mNativeObject);
        SurfaceControl sc = new SurfaceControl();
        sc.assignNativeObject(nativeObj, "mirrorSurface");
        return sc;
    }
```

它返回的是**镜像层级的根容器**，不是克隆出来的子层。native 侧在 `SurfaceFlinger.cpp` 行 5647 把源层克隆挂到这个根下：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 5635-5648
    sp<Layer> mirrorFrom;
    {
        Mutex::Autolock _l(mStateLock);
        mirrorFrom = fromHandle(mirrorFromHandle).promote();
        if (!mirrorFrom) {
            return NAME_NOT_FOUND;
        }
        status_t result = createContainerLayer(args, outHandle, &mirrorLayer);
        if (result != NO_ERROR) {
            return result;
        }

        mirrorLayer->setClonedChild(mirrorFrom->createClone());
    }
```

克隆层共享 buffer 与 HWC slot 生成器，但拥有独立的几何状态：`BufferStateLayer::createClone`（`BufferStateLayer.cpp` 行 1022-1029）新建同名 `(Mirror)` 子层，复用 `mHwcSlotGenerator`，再 `setInitialValuesForClone` 继承源层初值。

这里有一个**必须写进设计文档的坑**：`setInitialValuesForClone` 会继承源层的 transform/position。镜像根层的 crop 坐标是根层空间，而克隆子层可能带着源层的位移。**如果源层不在父层原点，crop 必须加上源层偏移**，否则裁出来的是「偏移后的区域」。工程做法是：镜像前把源层 `setPosition(0, 0)`，或按已知偏移修正 crop。

---

## 三、原生能力边界

### 3.1 原生能做的

| 能力 | 入口 | 源码依据 |
|---|---|---|
| 单层矩形裁剪并影响子层 | `Transaction.setCrop` | `SurfaceControl.java` 行 3244；`Layer.cpp` 行 1073 |
| 裁剪 + 缩放/旋转/平移组合 | `setCrop` + `setMatrix` + `setPosition` | `Layer.cpp` 行 1032、385 |
| 同一 buffer 多份显示 | `SurfaceControl.mirrorSurface` | `SurfaceControl.java` 行 2696；`SurfaceFlinger.cpp` 行 5647 |
| 按 Z 序叠放多个区域 | `Transaction.setLayer` | `SurfaceControl.java` 行 3068 |
| 裁剪区域外的像素标记透明 | CompositionEngine 自动处理 | `OutputLayer.cpp` 行 211-217 |
| 跨物理屏复制 | mirror + `setLayerStack` / DisplayArea | 见 `03_multidisplay` |

### 3.2 原生做不到的

1. **一个 SurfaceControl 同时拥有多个 crop。** `Layer::State::crop` 是单值（`Layer.h` 行 508 `getCrop` 直接返回 `s.crop`）。要多个区域只能多个层。
2. **crop 不等于省带宽。** crop 只改变 HWC 采样范围，生产者仍然生产整块 buffer，BufferQueue 里的内存占用不变。真正的带宽节省要靠应用侧降低分辨率或 `setBufferCrop` 级别的生产裁剪。
3. **crop 不自动修输入。** SF 只在 `fillInputInfo` 里根据「是否被父层裁剪」决定 `DROP_INPUT`（`Layer.cpp` 行 2454-2463），它不会把窗口的 `touchableRegion` 改成 crop 区域。触摸映射仍由 WMS/Input 负责。
4. **crop 不改变窗口的 WMS 布局。** WMS 仍按 `Frame`/`DisplayFrame` 做配置与动画，SF 的 crop 是「显示层最后一道剪刀」，二者不一致会出现动画期间闪烁。
5. **镜像层不接收输入。** 镜像根是容器层，没有 InputChannel；所有触摸必须落在源窗口上。
6. **crop 不能跨 display 独立刷新。** 同一 display 的所有层共享一个 vsync 与一个 `RefreshRateConfigs`，做不到「左区 60Hz、右区 120Hz」。

### 3.3 为什么这样设计

- **几何状态放在 Layer 而不是 CompositionEngine**：Layer 是事务的原子单位，crop 变化必须和 buffer、Z 序、alpha 一起原子提交，否则会出现半帧状态。
- **crop 只做求交不做平移**：保持 `Rect` 的语义简单，平移交给 `setPosition`/`setMatrix`，避免「裁剪即重排」的隐式行为。
- **镜像而不是复制 buffer**：`createClone` 共享 `mHwcSlotGenerator` 与源 buffer，内存零拷贝；代价是 clone 与源的生命周期强绑定，源层销毁会连带镜像失效。

---

## 四、定制方案设计与选型

### 4.1 四种候选方案

| 方案 | 做法 | 区域独立性 | 输入 | 带宽 | 实现成本 |
|---|---|---|---|---|---|
| A 单层 setCrop | 给目标窗口设一个 crop | 只能一个区域 | 需改 touchableRegion | 1 份 | 低 |
| B WMS 多窗口 | 每个区域一个 Window + SurfaceControl | 高 | WMS 天然管理 | 多份 buffer | 中 |
| C mirror + 各自 crop | 一路 buffer 克隆 N 份 | 高 | 源窗口收输入 | 共享 buffer，HWC 多次采样 | 中 |
| D VirtualDisplay | 每区域一个虚拟屏 | 最高 | 需 Input 关联 | 多份合成 | 高 |

### 4.2 选型结论

- **同一 buffer 多区域**：选 C。只有 mirror 能零拷贝复用一路 buffer。
- **不同进程不同内容**：选 B。WMS 已经是窗口几何的权威，绕开它会导致动画/旋转错位。
- **需要独立刷新率/独立安全域**：选 D。VirtualDisplay 有独立 `RefreshRateConfigs` 与 secure 标志。
- **只裁一个区域做信息栏**：A 足够，但必须同步输入区域。

本 Demo 选 **C 为主、B 为宿主**：源窗口仍由 WMS 管理（保证输入与生命周期），显示分区由系统服务用 mirror 克隆出来。架构如下：

```mermaid
graph TD
    WMS["WMS 源窗口"] --> SRC["源 SurfaceControl"]
    SRC --> M0["镜像根 0"]
    SRC --> M1["镜像根 1"]
    SRC --> M2["镜像根 2"]
    M0 --> C0["克隆子层 共享 buffer"]
    M1 --> C1["克隆子层 共享 buffer"]
    M2 --> C2["克隆子层 共享 buffer"]
    M0 -->|crop 左区| HWC["HWC 合成"]
    M1 -->|crop 右上| HWC
    M2 -->|crop 底部条| HWC
```

### 4.3 影响面分析

| 模块 | 影响 | 必须同步的改动 |
|---|---|---|
| SurfaceFlinger | 多 N 个 Layer + N 个 HWC layer | 关注 HWC overlay 数量上限，超出转 GPU |
| WMS | 源窗口尺寸/旋转变化 | 监听 `onConfigurationChanged` 重算 crop |
| Input | 镜像层不参与命中 | 源窗口 `touchableRegion` 必须覆盖所有可见区域 |
| HWC | 每个镜像层一次 `setSourceCrop` | 带宽按可见像素增长，非按 buffer 大小 |
| 内存 | layer 元数据 + HWC slot | 每个 clone 约几十 KB，不复制 GraphicBuffer |
| 安全 | secure 层镜像后仍 secure | 但镜像到非 secure display 会被强制 client 合成 |

---

## 五、完整实现

### 5.1 设计要点

1. 属性开关 `persist.sys.sf.demo.splitdisplay`，false 时立刻移除所有镜像层。
2. 所有几何在**一个** `Transaction` 内提交，保证原子性。
3. crop 坐标以源层本地坐标为基准；调用方必须保证源层位于父层原点，否则用 `offset` 参数修正。
4. 每个镜像层单独 `setLayer`，Z 序高于源层但低于系统 UI（建议 1_000_000 起）。
### 5.2 Java 控制器（可编译，系统应用或 system_server 内服务）

```java
// 文件：frameworks/base/packages/SplitDisplayDemo/src/com/android/demo/splitdisplay/SplitDisplayController.java
package com.android.demo.splitdisplay;

import android.graphics.Rect;
import android.os.SystemProperties;
import android.util.SparseArray;
import android.view.SurfaceControl;

/**
 * 一屏多显控制器：把一路源 SurfaceControl 克隆成 N 个区域。
 * 仅限 platform 签名 / system_server 使用，因为 mirrorSurface 是 @hide API。
 */
public final class SplitDisplayController implements AutoCloseable {
    public static final String PROP_ENABLE = "persist.sys.sf.demo.splitdisplay";
    private static final int BASE_LAYER = 1_000_000;

    /** 一个显示区域：src 是源层本地坐标，dst 是父层坐标。 */
    public static final class Region {
        public final Rect src;
        public final Rect dst;
        public Region(Rect src, Rect dst) {
            this.src = new Rect(src);
            this.dst = new Rect(dst);
        }
    }

    private final SparseArray<SurfaceControl> mMirrors = new SparseArray<>();
    private final SurfaceControl.Transaction mT = new SurfaceControl.Transaction();

    public boolean isEnabled() {
        return SystemProperties.getBoolean(PROP_ENABLE, false);
    }

    /**
     * 应用区域布局。source 必须已位于其父层原点，否则 src 需自行加偏移。
     * bufferSize 用于夹取 crop，避免越界导致整层消失。
     */
    public void apply(SurfaceControl source, Rect bufferSize, Region... regions) {
        if (!isEnabled() || source == null || !source.isValid()) {
            release();
            return;
        }
        for (int i = 0; i < regions.length; i++) {
            Region r = regions[i];
            Rect crop = new Rect(r.src);
            // crop 必须落在 buffer 内，否则 calculateInitialCrop 会清空整层
            if (!crop.intersect(bufferSize)) {
                continue;
            }
            SurfaceControl mirror = mMirrors.get(i);
            if (mirror == null || !mirror.isValid()) {
                // 每个区域一个镜像根，克隆子层与源层共享 buffer
                mirror = SurfaceControl.mirrorSurface(source);
                mMirrors.put(i, mirror);
            }
            float sx = r.dst.width() / (float) crop.width();
            float sy = r.dst.height() / (float) crop.height();
            // 顺序很重要：先裁内容，再缩放，最后平移
            mT.setCrop(mirror, crop)
              .setMatrix(mirror, sx, 0f, 0f, sy)
              .setPosition(mirror, r.dst.left, r.dst.top)
              .setLayer(mirror, BASE_LAYER + i)
              .setAlpha(mirror, 1f)
              .show(mirror);
        }
        // 多余的旧区域要移除，否则旋转后会残留；同步从表中删除，避免重复 remove
        for (int i = mMirrors.size() - 1; i >= regions.length; i--) {
            mT.remove(mMirrors.valueAt(i));
            mMirrors.removeAt(i);
        }
        mT.apply();
    }

    /** 属性关闭或窗口销毁时调用，保证可回退。 */
    @Override
    public void release() {
        for (int i = 0; i < mMirrors.size(); i++) {
            SurfaceControl sc = mMirrors.valueAt(i);
            if (sc != null) {
                mT.remove(sc);
            }
        }
        mMirrors.clear();
        mT.apply();
    }

    @Override
    public void close() {
        release();
        mT.close();
    }
}
```

逐段说明：

- `Region.src` 用源层本地坐标，`dst` 用镜像根父层坐标。这样调用方只需关心「从哪裁、放到哪」，不需要理解 SF 的 layer stack。
- `crop.intersect(bufferSize)` 是**防御性夹取**。`setCrop` 本身允许越界，但越界后 `calculateInitialCrop` 会把整层清空，表现为「设了区域但黑屏」，所以这里提前挡掉。
- `setMatrix` 的四个参数是 `dsdx, dtdx, dtdy, dsdy`（`SurfaceControl.java` 行 3174），对应 2x2 线性变换。这里只做缩放，旋转/斜切传 0。
- `setLayer(BASE_LAYER + i)` 保证镜像层在应用之上、系统 UI 之下；如果产品要求镜像层在全屏手势之上，需要按 `WindowManagerPolicy` 的层级重新取值。
- `mT.remove` 在同一个 transaction 里执行，避免「先加后删」产生一帧残影。
- `release()` 不依赖 `mMirrors.size()` 的连续性：即使中间某个索引被跳过，也能全部移除。

### 5.3 系统侧接线（可选，放在 system_server）

如果源窗口是普通应用窗口，推荐在 WMS 的 `relayoutWindow` 之后调用控制器，拿到稳定的 `SurfaceControl`：

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 片段
// 说明：WindowState.getSurfaceControl 定义在 WindowState.java 行 6066
private void applySplitDisplayIfNeeded(WindowState win) {
    if (!mSplitDisplay.isEnabled()) {
        return;
    }
    SurfaceControl sc = win.getSurfaceControl();
    if (sc == null || !sc.isValid()) {
        return;
    }
    Rect buffer = new Rect(0, 0, win.getFrame().width(), win.getFrame().height());
    mSplitDisplay.apply(sc, buffer,
            new SplitDisplayController.Region(
                    new Rect(0, 0, buffer.width() / 2, buffer.height()),
                    new Rect(0, 0, buffer.width() / 2, buffer.height())),
            new SplitDisplayController.Region(
                    new Rect(buffer.width() / 2, 0, buffer.width(), buffer.height() / 2),
                    new Rect(buffer.width() / 2, 0, buffer.width(), buffer.height() / 2)));
}
```

这段是「宿主接线」示例：`win.getFrame()` 在旋转后会变，因此每次 `relayout` 都要重算，不能只在 `addWindow` 时算一次。

### 5.4 触摸同步（必须做）

`setCrop` 不会改输入区域。若源窗口仍是全屏，触摸会落到「看不见的地方」。两种做法：

1. **WMS 侧改 touchable region**：把窗口的 `touchableRegion` 设成所有可见区域的并集。
2. **Input 侧用 crop 代替 touchable region**：`WindowInfo.replaceTouchableRegionWithCrop` 可以让 InputFlinger 直接用层的 crop 作为命中区（`LayerProtoHelper.cpp` 行 206 有对应字段）。

Demo 采用做法 2 的等价效果：源窗口只保留主区域，镜像区域仅用于显示，不参与输入。这样用户点小窗时，事件仍由主窗口处理，行为可预测。

---

## 六、集成与编译

### 6.1 目录与 Android.bp

```makefile
// frameworks/base/packages/SplitDisplayDemo/Android.bp
android_app {
    name: "SplitDisplayDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    product_specific: false,
}
```

`platform_apis: true` 是必须的，否则编译不到 `SurfaceControl.mirrorSurface` 这类 `@hide` API。

### 6.2 编译命令

```bash
source build/envsetup.sh
lunch <product>-userdebug
mmm frameworks/base/packages/SplitDisplayDemo
```

### 6.3 集成进产品

```makefile
# device/<vendor>/<product>/device.mk
PRODUCT_PACKAGES += SplitDisplayDemo
```

### 6.4 手动推包验证

```bash
adb root
adb remount
adb push out/target/product/<device>/system/priv-app/SplitDisplayDemo/SplitDisplayDemo.apk \
         /system/priv-app/SplitDisplayDemo/SplitDisplayDemo.apk
adb shell chmod 644 /system/priv-app/SplitDisplayDemo/SplitDisplayDemo.apk
adb reboot
```

### 6.5 打开开关

```bash
adb shell setprop persist.sys.sf.demo.splitdisplay true
adb shell setprop persist.sys.sf.demo.splitdisplay false   # 回退
```

---

## 七、验证方法

### 7.1 命令清单

```bash
# 1. 确认镜像层已创建，clone 子层名带 Mirror
adb shell dumpsys SurfaceFlinger --list | grep -i mirror

# 2. 看当前显示电源与激活模式，确认没有被误关
adb shell dumpsys SurfaceFlinger | grep -i -E "powerMode|activeModeId"

# 3. 看事务是否积压（apply 后应很快归零）
adb shell dumpsys SurfaceFlinger | grep -i -E "pending|transaction"

# 4. 看输入命中区域
adb shell dumpsys input | grep -i -A5 "<你的窗口名>"

# 5. 截图比对区域
adb shell screencap -p /sdcard/split.png
adb pull /sdcard/split.png

# 6. 帧间隔统计
adb shell dumpsys SurfaceFlinger --latency "<你的层名>"

# 7. 抓 SF 主线程耗时
adb shell top -H -p $(adb shell pidof surfaceflinger)
```

### 7.2 预期现象

| 检查项 | 预期 |
|---|---|
| `--list` | 出现 1 个镜像根 + N 个 `(Mirror)` 子层 |
| 截图 | 每个区域只显示指定 crop，区域外无残影 |
| 旋转 | 区域按新分辨率重算，无拉伸错位 |
| 触摸 | 主区域可点，镜像区域不抢焦点 |
| `--latency` | 连续两帧间隔中位数 ≈ 1/刷新率，丢帧 < 1% |
| SF CPU | 3 个镜像层相比关闭时增量 < 0.3 ms/帧 |

### 7.3 数据口径

- **掉帧**：以 `--latency` 的 `present` 时间戳为准，间隔超过 1.5 个 vsync 记为一次 jank；连续 2 次以上算一次卡顿。
- **区域误差**：截图后用目标 Rect 的四条边做像素扫描，允许 1px 抗锯齿误差。
- **带宽**：按 `width × height × 4 × 帧率 × 可见份数` 估算。1080p 单份 7.91 MiB，3 份 60Hz 约 1.39 GiB/s 读带宽；4K 单份 31.6 MiB，3 份 60Hz 约 5.6 GiB/s。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 设了 crop 但整层消失 | crop 与 buffer 无交集，`calculateInitialCrop` 清空 | 打印 crop 与 bufferSize；看 `OutputLayer` 的 sourceCrop 日志 | 夹取 crop 到 buffer 内，检查原点偏移 |
| 画面裁了但位置偏 | crop 原点不是 layer 原点，或镜像子层继承了源层位移 | 对比源层 position 与 crop.left/top | 镜像前 `setPosition(0,0)`，或给 crop 加偏移 |
| 镜像区域黑屏 | `mirrorSurface` 返回无效，或源层已销毁 | `--list` 看镜像根是否存在；查 `NAME_NOT_FOUND` 日志 | 在源层 `hasSurface` 后再镜像；监听源层销毁重建 |
| 触摸错位 | 只改 crop 未改 touchableRegion | `dumpsys input` 看窗口命中区 | 同步 `touchableRegion` 或用 crop 替代 |
| 旋转后区域错乱 | 只算了一次几何 | 旋转后看 `--list` 与截图 | 监听 Configuration，重算 dst 与 bufferSize |
| 3 个区域掉帧 | HWC overlay 不够，转 GPU 合成 | `dumpsys SurfaceFlinger` 看 composition type；`atrace` 看 GPU 耗时 | 减少镜像数、降分辨率、错峰刷新 |
| 关闭属性后仍有残影 | 只清了 mMirrors 没 `remove` | 看 `--list` 是否还有 Mirror | 在 `release` 里统一 `remove` 并 `apply` |
| 区域边缘 1px 缝隙 | crop 用整数边界，缩放后取整误差 | 截图放大看边缘 | 让 dst 与 src 比例一致，或加 1px 重叠 |

---

## 九、风险与回退

### 9.1 风险

1. **secure 层被镜像到非 secure 输出**：`OutputLayer` 会检测 `isSecure && !outputState.isSecure` 并强制 client 合成（`OutputLayer.cpp` 行 309-311），但仍有泄露风险。策略：secure 层禁止 mirror。
2. **HWC slot 耗尽**：每个 clone 占一个 HWC layer slot，超过 HWC 能力会退回 GPU，功耗上升。策略：限制最大镜像数（建议 ≤ 3）。
3. **生命周期悬空**：源层销毁后镜像根仍存在，表现为黑块。策略：监听 `SurfaceControl` 无效事件，或定期 `isValid()` 检查。
4. **输入语义不清**：镜像区可见但不可点，用户会认为「卡了」。策略：镜像区加视觉提示，或把输入映射到主区域。
5. **旋转/折叠态切换**：几何重算有 1-2 帧窗口，可能出现拉伸。策略：在 `Configuration` 回调里先 `hide` 再重算，下一帧 `show`。
6. **多 display 误用**：把镜像层 `setLayerStack` 到另一块屏，会绕开该屏的刷新率策略。策略：一屏多显只允许同 layerStack。

### 9.2 回退

```bash
# 一级回退：属性关闭，控制器下一帧移除所有镜像
adb shell setprop persist.sys.sf.demo.splitdisplay false

# 二级回退：停止宿主服务
adb shell stop <your_service>
adb shell start <your_service>

# 三级回退：卸载 APK 并重启
adb uninstall com.android.demo.splitdisplay
adb reboot
```

回退验收：`--list` 中无 Mirror 层，截图恢复原始布局，SF CPU 回到基线。

---

## 十、延伸问答

### Q1. setCrop 与 setMatrix 的本质区别是什么？

**考点**：几何状态的两个独立通道。

**答案**：

- `setCrop` 写 `Layer::State::crop`（`Layer.cpp` 行 1073），在 `computeBounds` 里与 `mSourceBounds`、`parentBounds` 求交（行 406-409），改变的是**内容范围**与可见边界，会向下传递给子层。
- `setMatrix` 写 `mDrawingState.transform`（`Layer.cpp` 行 1032），在 `computeBounds` 里参与 `mEffectiveTransform`（行 388），改变的是**内容如何摆放**，不改变采样范围。
- 顺序：先 crop 后 transform（行 411-413）。所以「裁剪 + 放大」与「放大 + 裁剪」结果不同。
- 加分项：crop 变化会 `sequence++` 触发 `eVisibleRegion`（行 773-776），导致脏区重算；matrix 变化走 `eTransformChanged`，同样触发几何脏，但不会改变 sourceCrop。

### Q2. 为什么给一个层设两次不同的 setCrop 不能实现「一屏多显」？

**考点**：状态字段的单值性。

**答案**：

- `Layer::setCrop` 直接覆盖 `mDrawingState.crop`，没有列表结构（`Layer.cpp` 行 1073-1078）。
- 同一帧内多次 `setCrop` 只有最后一次生效，事务合并时按 `what` 位掩码去重。
- 正确做法是 `mirrorSurface` 克隆多个层，每个层各自持有 crop（`SurfaceControl.java` 行 2696；`SurfaceFlinger.cpp` 行 5647）。
- 追问：mirror 与 reparent 的区别？reparent 只是换父节点，仍然只有一个层实例；mirror 会 `createClone` 出独立几何状态的子层，才能各自裁剪。

### Q3. crop 能不能降低带宽？

**考点**：采样范围与生产/存储的区别。

**答案**：

- 不能降低生产与存储带宽。buffer 仍是整块，BufferQueue 的内存占用不变。
- 能降低**采样带宽**：HWC 只按 `sourceCrop` 读取可见像素（`OutputLayer.cpp` 行 437），被裁掉的区域不会进入显示控制器读路径。
- 但若 crop 后又被放大到更大 `displayFrame`，采样像素变少、写像素变多，整体带宽可能不降反升。
- 量化：1080p RGBA 单帧 7.91 MiB，3 个全屏镜像 60Hz 约 1.39 GiB/s 读；若每个只裁 1/4，读带宽约降到 0.35 GiB/s，但 GPU 合成的写带宽不变。

### Q4. 为什么「画在右下角，摸在左上角」？

**考点**：显示几何与输入几何是两套数据。

**答案**：

- `setCrop` 只改 SF 的合成几何，不改 WMS 的 `touchableRegion`，也不改 InputFlinger 的 `WindowInfo`。
- SF 在 `fillInputInfo` 里只在「被父层裁剪」时设置 `DROP_INPUT`（`Layer.cpp` 行 2454-2463），不会把命中区改成 crop。
- 解决：WMS 同步 `setTouchableRegion`，或让 InputFlinger 用 crop 作为命中区（`replaceTouchableRegionWithCrop`）。
- 加分项：如果镜像层不接收输入，触摸应落在源窗口；源窗口若被移到别处，命中区也要跟着移。

### Q5. 一屏多显应该选 mirror 还是 VirtualDisplay？

**考点**：方案边界。

**答案**：

- 同一 buffer、同一刷新率、只要不同区域：选 mirror。零拷贝、无 DisplayManager 开销、输入简单。
- 需要独立刷新率、独立 secure、独立旋转、独立 HWC 输出：选 VirtualDisplay。它有独立的 `RefreshRateConfigs` 与 `DisplayDevice`。
- 不同进程不同内容：选 WMS 多窗口，不要用 mirror 硬拼。
- 追问：mirror 的代价是什么？多占 HWC layer slot 与合成带宽，且生命周期绑定源层。

### Q6. 为什么改 crop 会引起全屏脏区重算？

**考点**：脏区传播链。

**答案**：

- `setCrop` 里 `sequence++`（`Layer.cpp` 行 1076），`doTransaction` 发现 sequence 变化就 `flags |= eVisibleRegion`（行 773-776）。
- `latchBuffers` 收到 `eVisibleRegion` 后置 `mVisibleRegionsDirty = true`（`SurfaceFlinger.cpp` 行 4270）。
- 下一帧 `composite` 把 `updatingOutputGeometryThisFrame` 设为 true（行 2678），CompositionEngine 重算所有 output layer 的 `displayFrame/sourceCrop`。
- 所以 crop 变化的成本不是「改一个矩形」，而是「一次全输出几何刷新」。高频改 crop（如动画）要评估掉帧。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
