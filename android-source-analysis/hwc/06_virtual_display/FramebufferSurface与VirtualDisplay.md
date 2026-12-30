# FramebufferSurface 与 VirtualDisplay（功能 06）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；全部行号由远端源码实测 `grep -n` 与 `sed -n | nl -ba` 取得，用户指定的 5 条查证命令已复核。
> 源码基线为 Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。代码片段首行注释用「相对 AOSP 根路径 + 行号区间」，完整绝对路径示例：`源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\FramebufferSurface.cpp`。
> 核心文件：`DisplayHardware/FramebufferSurface.h/.cpp`、`VirtualDisplaySurface.h/.cpp`、`CompositionEngine/include/compositionengine/DisplaySurface.h`、`CompositionEngine/src/RenderSurface.cpp`、`DisplayHardware/HWComposer.cpp`、`DisplayHardware/HWC2.cpp`、`SurfaceFlinger.cpp`、`CompositionEngine/src/CompositionEngine.cpp`、`CompositionEngine/src/Output.cpp`。
> 一句话摘要：物理屏用 `FramebufferSurface` 作为 BufferQueue 消费者，把 GPU client target 通过 `setClientTarget` 交给 HWC；虚拟屏用 `VirtualDisplaySurface` 同时面对 GLES 生产端、外部 sink 与 HWC output buffer，本基线实测**没有 OutputRank 或 mOutputRank**，三种配置由 `CompositionType::Gpu / Hwc / Mixed` 与 `Source { SOURCE_SINK, SOURCE_SCRATCH }` 表达。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

`DisplaySurface` 是 CompositionEngine 与具体显示输出端之间的缓冲适配接口：GPU 需要一块 buffer 来画 CLIENT 层，HWC 需要 client target 与 output buffer 才能完成一帧，App 或 MediaProjection 这类外部消费者又需要拿到虚拟屏的最终画面。物理屏和虚拟屏的差异集中体现在这个接口的两个实现上。

| 对象 | 角色 | 定义位置 |
|---|---|---|
| `DisplaySurface` | 抽象接口，`prepareFrame` 传入合成类型 | `DisplaySurface.h:45-60` |
| `FramebufferSurface` | 物理屏 BufferQueue 消费者，继承 `ConsumerBase` | `FramebufferSurface.h:48` |
| `VirtualDisplaySurface` | 虚拟屏 GLES 生产端、sink 复用端、scratch BufferQueue 管理端 | `VirtualDisplaySurface.h:42-80` |
| `RenderSurface` | 把 `usesClientComposition` 与 `usesDeviceComposition` 映射为 CompositionType | `RenderSurface.cpp:134-151` |
| `HWComposer` | 设置 client target 与虚拟屏 output buffer | `HWComposer.cpp:395-405`、`:659-666` |

**本基线实测**：题目中的 `OutputRank` / `mOutputRank` 在 `DisplayHardware/` 下 `grep -rn` 无命中；用户指定第 4 条命令只命中 `CompositionType` 相关行 `VirtualDisplaySurface.h:93`、`:148-149`、`:215`、`:245-246`、`:266`。真实对象是 `DisplaySurface.h:52` 的 `enum class CompositionType`，以及 `VirtualDisplaySurface.h:104-110` 的 `enum Source`。旧资料里的 OutputRank 命名**需核实**，本专题不沿用。

### 1.2 为什么（Why）——5 个设计要点

1. **物理屏缓冲链路固定且短**：`FramebufferSurface.cpp:118-129` 的 `advanceFrame` 只做一次 `nextBuffer`，`:168` 直接 `setClientTarget`，物理屏不需要 output buffer 或 sink 复用。
2. **虚拟屏必须同时满足 GLES 与 HWC**：`VirtualDisplaySurface.h:53-55` 注释说明三种配置都要给 HWC 提供 FB target 与 output buffer，因此 `VirtualDisplaySurface.cpp:258` 调 `setOutputBuffer`、`:267` 调 `setClientTarget`。
3. **MIXED 要避免同块 buffer 同时读写**：`VirtualDisplaySurface.h:71-79` 注释说明部分 HWC 不能读写同一 buffer，于是引入 scratch BufferQueue；`VirtualDisplaySurface.cpp:799-800` 让 MIXED 使用 `SOURCE_SCRATCH`。
4. **GLES 生产端看到的是单一 producer**：`SurfaceFlinger.cpp:3559` 把 `VirtualDisplaySurface` 自身作为 producer 交给后续 DisplayDevice；`VirtualDisplaySurface.cpp:459-535` 的 `dequeueBuffer` 内部再按 CompositionType 在 sink 与 scratch 之间 mux。
5. **sink 生命周期由 DisplayTransaction 管**：`SurfaceFlinger.cpp:5259-5262` 把 `DisplayState::eSurfaceChanged` 写入 `state.surface`，`:3499-3507` 查询宽高与格式，`:3556-3557` 把它作为 sink 构造 VDS；Java 侧创建 VirtualDisplay 的完整调用链本轮未 grep，**需核实**。

### 1.3 怎么做（How）

一句话：**`SurfaceFlinger.cpp:2727` 调 `CompositionEngine::present` → `CompositionEngine.cpp:103-115` 两轮遍历 output → `Output.cpp:1045-1064` 拿到 strategy → `RenderSurface.cpp:134-151` 把 uses 标志转成 Gpu/Hwc/Mixed → `DisplaySurface::prepareFrame` 决定缓冲策略 → `Output.cpp:1287-1288` 向 producer dequeues buffer → `Output.cpp:1299` 用 RenderEngine 画 CLIENT 层 → `Output.cpp:1622-1626` flip 并通知 present 完成 → 物理屏 `FramebufferSurface::nextBuffer` 或虚拟屏 `VirtualDisplaySurface::advanceFrame / onFrameCommitted` 把 buffer 交给 HWC 与 sink**。详见第 2、3、7 章。

### 1.4 模块关系总图

```mermaid
graph TD
    SELF["本模块 FramebufferSurface 与 VirtualDisplaySurface"]
    SF["SurfaceFlinger 帧循环 present 行2727"]
    RS["RenderSurface 与 BufferQueue"]
    FBS["FramebufferSurface 消费者"]
    VDS["VirtualDisplaySurface 复用 sink 与 scratch"]
    HWC["HWComposer setClientTarget 与 setOutputBuffer"]
    SINK["投屏或录屏 sink IGBP"]
    SELF -->|由 SF 创建 DisplaySurface 行3547| RS
    RS -->|物理屏 nextBuffer 行118| FBS
    RS -->|虚拟屏 dequeueBuffer 行459| VDS
    FBS -->|setClientTarget 行168| HWC
    VDS -->|setOutputBuffer 行258 与 setClientTarget 行267| HWC
    VDS -->|onFrameCommitted 行305 queue sink| SINK
    SF -->|state.surface 行5261| SINK
```

**评述**：物理屏链路到 `HWC` 就结束；虚拟屏多出 `SINK` 与 `scratch` 两条边，这是投屏、录屏与 GLES 消费路径复杂度的根源。

### 1.5 命名校正与查证结论

| 常见说法 | 本基线实测对象 | 位置 |
|---|---|---|
| 三种 OutputRank | **本版本不存在 OutputRank 与 mOutputRank**；三种配置是 `Gpu / Hwc / Mixed` | `DisplaySurface.h:52`、`VirtualDisplaySurface.h:53-55` |
| GPU-only 直接由 App 消费 | GPU-only 由 VDS 代理 sink，GLES 写 sink buffer，present 后再 queue 给 sink | `VirtualDisplaySurface.h:57-63`、`VirtualDisplaySurface.cpp:582` |
| MIXED 与 GPU-only 共用 sink | MIXED 的 FB target 来自 `SOURCE_SCRATCH`，output buffer 来自 `SOURCE_SINK` | `VirtualDisplaySurface.cpp:799-800` |
| `FramebufferSurface.cpp` 有 `class FramebufferSurface` | 用户指定 grep 只命中 `nextBuffer` 行 123 与 132；类定义在头文件 | `FramebufferSurface.h:48` |
| 虚拟屏和物理屏同一个 DisplaySurface | 虚拟屏构造 VDS，物理屏构造 FBS | `SurfaceFlinger.cpp:3553-3571` |
| `OutputRank` 由 HAL 返回 | HAL 返回的是 composition changes，SF 侧把 uses 标志映射为 CompositionType | `RenderSurface.cpp:138-145`、`Display.cpp:321-322` |

> HAL 内部如何把 output buffer 写到外部 sink、MediaProjection Java 侧完整调用链，本专题只描述 Native 调用点并标注「需核实」，不编造内部实现。

---

## 2. 核心代码剖析

### 2.1 知识点一：FramebufferSurface 是物理屏的 ConsumerBase 与 DisplaySurface

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/FramebufferSurface.h 行 46-60 已实测
// ---------------------------------------------------------------------------

class FramebufferSurface : public ConsumerBase, public compositionengine::DisplaySurface { // 行 48
public:
    FramebufferSurface(HWComposer& hwc, PhysicalDisplayId displayId,
                       const sp<IGraphicBufferConsumer>& consumer, const ui::Size& size,
                       const ui::Size& maxSize);

    virtual status_t beginFrame(bool mustRecompose);
    virtual status_t prepareFrame(CompositionType compositionType);
    virtual status_t advanceFrame();
    virtual void onFrameCommitted();
    virtual void dumpAsString(String8& result) const;

    virtual void resizeBuffers(const ui::Size&) override;                       // 行 60
```

**讲解**：`行 48` 同时继承 `ConsumerBase` 与 `compositionengine::DisplaySurface`，这意味着它既能从 BufferQueue `acquireBuffer`，又能被 CompositionEngine 当成每帧回调对象。构造函数实参 `consumer` 在 `FramebufferSurface.cpp:53-65` 经 `ConsumerBase(consumer)` 初始化；`mDisplayId`、`mHwc`、`mCurrentBufferSlot` 等成员也在那里落地。`beginFrame` 与 `prepareFrame` 在 `FramebufferSurface.cpp:110-116` 都直接返回 `NO_ERROR`，因为物理屏没有虚拟屏那种「本帧是 GPU / HWC / MIXED」的缓冲路由选择；真正的工作集中在 `advanceFrame` 与 `onFrameCommitted`。

| 接口 | 物理屏实现 | 作用 |
|---|---|---|
| `beginFrame` | `FramebufferSurface.cpp:110-112` | 空实现，物理屏无需预取 output buffer |
| `prepareFrame` | `FramebufferSurface.cpp:114-116` | 空实现，忽略 CompositionType |
| `advanceFrame` | `FramebufferSurface.cpp:118-129` | latch client target 并交给 HWC |
| `onFrameCommitted` | `FramebufferSurface.cpp:202-221` | 用 presentFence 释放上一块 buffer |
| `getClientTargetAcquireFence` | `FramebufferSurface.cpp:266-268` | 把当前 acquire fence 回给 Output 合并 releaseFence |

### 2.2 知识点二：物理屏 client target 通过 nextBuffer 送到 HWC

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/FramebufferSurface.cpp 行 118-172 已实测
status_t FramebufferSurface::advanceFrame() {                                   // 行 118
    uint32_t slot = 0;
    sp<GraphicBuffer> buf;
    sp<Fence> acquireFence(Fence::NO_FENCE);
    Dataspace dataspace = Dataspace::UNKNOWN;
    status_t result = nextBuffer(slot, buf, acquireFence, dataspace);          // 行 123
    mDataSpace = dataspace;
    if (result != NO_ERROR) { ALOGE("error latching next FramebufferSurface buffer: %s (%d)", strerror(-result), result); }
    return result;
}
// ... 行 130-131 为 prepareFrame 空实现略
status_t FramebufferSurface::nextBuffer(uint32_t& outSlot,                    // 行 132
        sp<GraphicBuffer>& outBuffer, sp<Fence>& outFence, Dataspace& outDataspace) {
    Mutex::Autolock lock(mMutex);
    BufferItem item;
    status_t err = acquireBufferLocked(&item, 0);                              // 行 138
    if (err == BufferQueue::NO_BUFFER_AVAILABLE) {                             // 行 139
        mHwcBufferCache.getHwcBuffer(mCurrentBufferSlot, mCurrentBuffer, &outSlot, &outBuffer); // 行 140
        return NO_ERROR;
    }
// ... 行 142-164：错误分支、pending release、current fence 维护
    outFence = item.mFence;                                                    // 行 165
    mHwcBufferCache.getHwcBuffer(mCurrentBufferSlot, mCurrentBuffer, &outSlot, &outBuffer); // 行 166
    outDataspace = static_cast<Dataspace>(item.mDataSpace);                     // 行 167
    status_t result = mHwc.setClientTarget(mDisplayId, outSlot, outFence, outBuffer, outDataspace); // 行 168
    if (result != NO_ERROR) { ALOGE("error posting framebuffer: %d", result); return result; }
}
// ... 行 173-189：MTK debug 与返回 NO_ERROR
```

**讲解**：`行 123` 的 `nextBuffer` 是物理屏 client target 的唯一 latch 点。`行 138` 从 RenderSurface 生产端 queue 的 BufferQueue 中 `acquireBufferLocked`；若没有新 buffer（`行 139`），就用 `mHwcBufferCache` 复用当前 slot，保证 HWC 仍有 framebuffer target。拿到有效 BufferItem 后，`行 165-167` 把 fence、slot、dataspace 取出，`行 168` 调 `HWComposer::setClientTarget`。后者在 `HWComposer.cpp:395-405` 转 `HWC2::Display::setClientTarget`（`HWC2.cpp:460-468`，`:465` 写 Composer 命令）。`present` 完成后 `onFrameCommitted`（`FramebufferSurface.cpp:202-221`）用 `getPresentFence` 给上一块 buffer `addReleaseFence` 并 `releaseBufferLocked`，形成完整的 acquire / present / release 闭环。

```mermaid
flowchart TD
    GPU["RenderEngine 画 client target"]
    BQ["BufferQueue 物理屏队列"]
    FBS["FramebufferSurface nextBuffer 行132"]
    ACQ["acquireBufferLocked 行138"]
    HWC["mHwc.setClientTarget 行168"]
    PRESENT["HWC present 与 presentFence"]
    GPU --> BQ --> FBS --> ACQ --> HWC --> PRESENT
```

| 缓冲对象 | 生产端 | 消费端 | 交给 HWC 的方法 |
|---|---|---|---|
| 物理屏 client target | RenderSurface 的 `bqProducer` | `FramebufferSurface` | `FramebufferSurface.cpp:168` |
| fence | GPU queueBuffer | `item.mFence` → `outFence` | `HWComposer.cpp:395-405` |
| 释放依据 | presentFence | `onFrameCommitted` | `FramebufferSurface.cpp:202-221` |

### 2.3 知识点三：本基线三种配置与 OutputRank 命名校正

```cpp
// DisplaySurface.h 行 48-53 与 VirtualDisplaySurface.h 行 53-63、71-79、104-110 已实测
    // prepareFrame is called after the composition configuration is known but
    // before composition takes place. The DisplaySurface can use the
    // composition type to decide how to manage the flow of buffers between
    // GPU and HWC for this frame.
    enum class CompositionType : uint8_t { Unknown = 0, Gpu = 0b1, Hwc = 0b10, Mixed = Gpu | Hwc }; // 行 52
    virtual status_t prepareFrame(CompositionType) = 0;                       // 行 53
// VirtualDisplaySurface.h 行 53-63 注释
 * If h/w composer might be used, then each frame will fall into one of three
 * configurations: GPU-only, HWC-only, and MIXED composition. In all of these,
 * we must provide a FB target buffer and output buffer for the HWC set call.
 * In GPU-only composition, the GPU driver is given a buffer from the sink to
 * render into. When the GPU driver queues the buffer to the
 * VirtualDisplaySurface, the VirtualDisplaySurface holds onto it instead of
 * immediately queueing it to the sink. The buffer is used as both the FB
 * target and output buffer for HWC, though on these frames the HWC doesn't
 * do any work for this display and doesn't write to the output buffer.
// ... 行 64-70 HWC-only 注释略
 * On MIXED frames, things become more complicated, since some h/w composer
 * implementations can't read from and write to the same buffer. This class has
 * an internal BufferQueue that it uses as a scratch buffer pool. The GPU
 * driver is given a scratch buffer to render into. When it finishes rendering,
 * the buffer is queued and then immediately acquired by the
 * VirtualDisplaySurface. The scratch buffer is then used as the FB target
 * buffer for HWC, and a separate buffer is dequeued from the sink and used as
 * the HWC output buffer.
// VirtualDisplaySurface.h 行 104-110
    enum Source : size_t {
        SOURCE_SINK = 0,
        SOURCE_SCRATCH = 1,
        ftl_first = SOURCE_SINK,
        ftl_last = SOURCE_SCRATCH,
    };
```

**讲解**：`DisplaySurface.h:52` 用位标志定义 `Gpu`、`Hwc`、`Mixed`，这才是本基线「三种配置」的事实来源；`VirtualDisplaySurface.h:53-79` 的注释把三种配置讲得很清楚：GPU-only 中 GLES 直接写 sink buffer，VDS 暂时扣住它，等 present 完成再 queue 给 sink；HWC-only 中 VDS 从 sink dequeue 一块 output buffer 交给 HWC 写；MIXED 中 GLES 写 scratch buffer，HWC 读 scratch 当 FB target、写另一块 sink output buffer。`Source` 枚举（`:104-110`）是实际 mux 的两个源，`VirtualDisplaySurface.cpp:799-800` 规定 `Mixed ? SOURCE_SCRATCH : SOURCE_SINK`。因此题目里的 OutputRank 应写作「本版本已不存在，迁移到 CompositionType 与 Source 表达」。

| 配置 | CompositionType | FB target 来源 | HWC output buffer 来源 | 关键代码 |
|---|---|---|---|---|
| GPU-only | `Gpu` | `SOURCE_SINK` | 同 sink buffer，HWC 本帧不写 | `VirtualDisplaySurface.h:57-63`、`VirtualDisplaySurface.cpp:633-635` |
| HWC-only | `Hwc` | `SOURCE_SINK` | `SOURCE_SINK` | `VirtualDisplaySurface.h:65-69`、`VirtualDisplaySurface.cpp:227-258` |
| MIXED | `Mixed` | `SOURCE_SCRATCH` | `SOURCE_SINK` | `VirtualDisplaySurface.h:71-79`、`VirtualDisplaySurface.cpp:592-611` |
| GpuVirtualDisplayId 快路径 | 不适用 | sink | sink，直接透传 | `VirtualDisplaySurface.cpp:160-171`、`:459-478` |

### 2.4 知识点四：RenderSurface 把 uses 标志映射为 CompositionType

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/RenderSurface.cpp 行 134-151 已实测
void RenderSurface::prepareFrame(bool usesClientComposition, bool usesDeviceComposition) {
    const auto compositionType = [=] {
        using CompositionType = DisplaySurface::CompositionType;

        if (usesClientComposition && usesDeviceComposition) return CompositionType::Mixed;
        if (usesClientComposition) return CompositionType::Gpu;
        if (usesDeviceComposition) return CompositionType::Hwc;

        // Nothing to do -- when turning the screen off we get a frame like
        // this. Call it a HWC frame since we won't be doing any GPU work but
        // will do a prepare/set cycle.
        return CompositionType::Hwc;
    }();

    if (status_t result = mDisplaySurface->prepareFrame(compositionType); result != NO_ERROR) {
        ALOGE("updateCompositionType failed for %s: %d (%s)", mDisplay.getName().c_str(), result,
              strerror(-result));
    }
}
```

**讲解**：`行 138-145` 是三种配置的判定算法：两种 uses 都为真就是 Mixed；只有 Client 是 Gpu；只有 Device 或两者都为假是 Hwc。`Display.cpp:321-322` 在 `applyCompositionStrategy` 中重算这两个 uses 标志，`Output::prepareFrame`（`Output.cpp:1055-1063`）先 `chooseCompositionStrategy` 再 `applyCompositionStrategy`，所以 RenderSurface 拿到的是 HAL 回退后的最终状态。`行 148` 把结果传入 `DisplaySurface::prepareFrame`。VDS 的实现 `VirtualDisplaySurface.cpp:174-220` 会把它存进 `mCompositionType`（`:183`），`mForceHwcCopy` 命中的 GPU 帧会改成 Mixed（`:184-194`），从 GPU-only 切到 HWC/MIXED 时还会把 format 与 usage 复位并 `refreshOutputBuffer`（`:202-216`）。

| usesClientComposition | usesDeviceComposition | CompositionType | VDS 主要动作 |
|---|---|---|---|
| true | true | Mixed | 选 scratch 作为 FB target，sink 作为 output buffer |
| true | false | Gpu | GLES 写 sink buffer，VDS 扣住等 present |
| false | true | Hwc | VDS 从 sink dequeue output buffer 给 HWC |
| false | false | Hwc | 灭屏等空帧仍按 HWC prepare 与 set 走 |

### 2.5 知识点五：GLES 消费路径与 sink / scratch 的 mux

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/VirtualDisplaySurface.cpp 行 459-535、592-611 已实测
status_t VirtualDisplaySurface::dequeueBuffer(int* pslot, sp<Fence>* fence, uint32_t w, uint32_t h,
                                              PixelFormat format, uint64_t usage,
                                              uint64_t* outBufferAge,
                                              FrameEventHistoryDelta* outTimestamps) { // 行 459
    if (GpuVirtualDisplayId::tryCast(mDisplayId)) {                           // 行 463
// ... 行 464-478：GPU virtual display 直接从 SOURCE_SINK dequeue 并返回
    }
    VDS_LOGW_IF(mDebugState != DebugState::Prepared, "Unexpected ...");       // 行 480
    mDebugState = DebugState::Gpu;                                             // 行 482
    VDS_LOGV("%s %dx%d fmt=%d usage=%#" PRIx64, __func__, w, h, format, usage);
    status_t result = NO_ERROR;
    Source source = fbSourceForCompositionType(mCompositionType);             // 行 487
// ... 行 489-525：SOURCE_SINK 不兼容时刷新 output buffer
    if (source == SOURCE_SINK) {                                              // 行 526
        *pslot = mOutputProducerSlot;                                         // 行 527
        *fence = mOutputFence;                                                // 行 528
    } else {                                                                  // 行 529
        int sslot;
        result = dequeueBuffer(source, format, usage, &sslot, fence);         // 行 531
        if (result >= 0) { *pslot = mapSource2ProducerSlot(source, sslot); }  // 行 532-533
    }
// ... 行 536-558：返回 buffer age 与时间戳
// VirtualDisplaySurface.cpp 行 592-611 摘录
    if (mCompositionType == CompositionType::Mixed) {                         // 行 592
        QueueBufferOutput scratchQBO;
        int sslot = mapProducer2SourceSlot(SOURCE_SCRATCH, pslot);            // 行 595
        result = mSource[SOURCE_SCRATCH]->queueBuffer(sslot, input, &scratchQBO); // 行 596
        Mutex::Autolock lock(mMutex);                                         // 行 602
        BufferItem item;
        result = acquireBufferLocked(&item, 0);                               // 行 604
        mFbProducerSlot = mapSource2ProducerSlot(SOURCE_SCRATCH, item.mSlot); // 行 610
        mFbFence = mSlots[item.mSlot].mFence;                                 // 行 611
    }
```

**讲解**：RenderSurface 看到的 producer 就是 VDS 自身（`SurfaceFlinger.cpp:3559`）。`行 487` 按 `fbSourceForCompositionType` 选源；`VirtualDisplaySurface.cpp:799-800` 明确 MIXED 用 `SOURCE_SCRATCH`，其余用 `SOURCE_SINK`。`行 526-528` 对 sink 源直接复用 `beginFrame` 已经 dequeued 的 `mOutputProducerSlot`；`行 531-533` 对 scratch 源从内部 BufferQueue dequeue 并映射成统一 producer slot。GLES 画完调用 `queueBuffer`（`VirtualDisplaySurface.cpp:559-640`）：GPU virtual display 快路径在 `:582` 直接把 buffer queue 给 sink；MIXED 在 `:592-611` 先把 scratch queue 再 acquire，得到 `mFbProducerSlot` 与 `mFbFence`；GPU-only 在 `:623-635` 从 QueueBufferInput deflate 出 `mFbFence` 并复用同一个 `pslot`。`advanceFrame`（`:222-271`）随后 `setOutputBuffer`（`:258`）与 `setClientTarget`（`:267`）；`onFrameCommitted`（`:274-330`）把 sink output buffer 带 retireFence queue 给外部消费者。

```mermaid
stateDiagram-v2
    Idle --> Begun: beginFrame 行160
    Begun --> Prepared: prepareFrame 行174
    Prepared --> Gpu: dequeueBuffer 行459
    Gpu --> GpuDone: queueBuffer 行559
    GpuDone --> Hwc: advanceFrame 行222
    Hwc --> Idle: onFrameCommitted 行274
```

| 阶段 | GLES 看到的生产端 | VDS 内部源 | 关键方法 |
|---|---|---|---|
| dequeue | `VirtualDisplaySurface::dequeueBuffer` | sink 或 scratch | `VirtualDisplaySurface.cpp:459-535` |
| queue | 同一个 producer slot | MIXED 回灌 scratch，GPU-only 记 fence | `VirtualDisplaySurface.cpp:559-640` |
| HWC set | FB target 与 output buffer | scratch 与 sink 分离 | `VirtualDisplaySurface.cpp:248-268` |
| sink 回灌 | 外部消费者 | sink | `VirtualDisplaySurface.cpp:305-317` |

### 2.6 知识点六：SF 侧物理屏与虚拟屏的创建差异及投屏录屏 sink 来源

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 3547-3572 已实测
    sp<compositionengine::DisplaySurface> displaySurface;                     // 行 3547
    sp<IGraphicBufferProducer> producer;
    sp<IGraphicBufferProducer> bqProducer;
    sp<IGraphicBufferConsumer> bqConsumer;
    getFactory().createBufferQueue(&bqProducer, &bqConsumer, /*consumerIsSurfaceFlinger =*/false);

    if (state.isVirtual()) {                                                  // 行 3553
        const auto displayId = VirtualDisplayId::tryCast(compositionDisplay->getId());
        LOG_FATAL_IF(!displayId);
        auto surface = sp<VirtualDisplaySurface>::make(getHwComposer(), *displayId, state.surface,
                                                       bqProducer, bqConsumer, state.displayName); // 行 3556-3557
        displaySurface = surface;
        producer = std::move(surface);                                        // 行 3559
    } else {
        ALOGE_IF(state.surface != nullptr,
                 "adding a supported display, but rendering "
                 "surface is provided (%p), ignoring it",
                 state.surface.get());
        const auto displayId = PhysicalDisplayId::tryCast(compositionDisplay->getId());
        LOG_FATAL_IF(!displayId);
        displaySurface =
                sp<FramebufferSurface>::make(getHwComposer(), *displayId, bqConsumer,
                                             state.physical->activeMode->getResolution(),
                                             ui::Size(maxGraphicsWidth, maxGraphicsHeight)); // 行 3567-3570
        producer = bqProducer;                                                // 行 3571
    }
```

**讲解**：`行 3551` 先建一对 BufferQueue。虚拟屏在 `行 3556-3557` 把 `state.surface` 作为 sink、`bqProducer/bqConsumer` 作为 scratch 源构造 VDS，并把 VDS 自身作为后续 RenderSurface 的 producer（`行 3559`）；物理屏在 `行 3567-3570` 把 `bqConsumer` 交给 FBS，producer 仍是 `bqProducer`。`SurfaceFlinger.cpp:3615-3617` 把 `displaySurface` 与 `producer` 一并交给 `setupNewDisplayDeviceInternal`。sink 的来源是 `setDisplayStateLocked`（`SurfaceFlinger.cpp:5251-5265`）：`eSurfaceChanged` 时 `state.surface = s.surface` 并置 `eDisplayTransactionNeeded`；创建 DisplayDevice 前 `SurfaceFlinger.cpp:3499-3507` 从 `state.surface` query `NATIVE_WINDOW_WIDTH / HEIGHT / FORMAT`。投屏与录屏的业务差异只在 sink 是谁、格式是什么，SF Native 侧看到的都是同一个 `IGraphicBufferProducer`。Java 侧 DisplayManager 或 MediaProjection 的具体调用链**需核实**。

| 维度 | 物理屏 | 虚拟屏 |
|---|---|---|
| DisplaySurface | `FramebufferSurface` | `VirtualDisplaySurface` |
| RenderSurface producer | `bqProducer` | VDS 自身 |
| BufferQueue consumer | `bqConsumer` 给 FBS | `bqConsumer` 给 VDS scratch |
| 外部 sink | 无，`state.surface` 非空会被忽略 | `state.surface` 来自 DisplayState |
| HWC 输出目标 | client target 上屏 | `setOutputBuffer` 写 sink buffer |
| 创建证据 | `SurfaceFlinger.cpp:3560-3571` | `SurfaceFlinger.cpp:3553-3559` |

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 一帧从 CompositionEngine 到 HWC 与 sink 的主链路

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CE as CompositionEngine
    participant RS as RenderSurface
    participant DS as DisplaySurface
    participant H as HWComposer
    participant HAL as Composer HAL
    participant SINK as 投屏或录屏 sink
    SF->>CE: present 行2727
    CE->>RS: prepare 与 present 行104 与 行115
    RS->>DS: prepareFrame 传 Gpu 或 Hwc 或 Mixed 行148
    RS->>DS: dequeueBuffer 与 queueBuffer 行154 与 行205
    DS->>H: 物理屏 setClientTarget 行168
    DS->>H: 虚拟屏 setOutputBuffer 与 setClientTarget 行258 与 行267
    H->>HAL: validate 与 present 命令
    HAL-->>H: presentFence 与 releaseFences
    H-->>DS: onFrameCommitted 行274
    DS->>SINK: queue sink buffer 带 retireFence 行310
```

**评述**：物理屏没有最后一条 `queue sink`；虚拟屏的 `setOutputBuffer` 是 HWC 写外部画面的入口，`setClientTarget` 是 GPU 结果入口，两者都在 `advanceFrame` 中完成。命令真正跨进程提交见 `hwc/04_validate_present`。

### 3.2 三种配置的缓冲状态流转

```mermaid
stateDiagram-v2
    state GpuOnly
    state HwcOnly
    state Mixed
    GpuOnly --> SinkBuffer: GLES 写 sink buffer 行582
    SinkBuffer --> HwcIdle: HWC 本帧不写 output buffer
    HwcOnly --> OutputBuffer: VDS 从 sink dequeue 行760
    OutputBuffer --> SinkQueue: HWC 写完后 queue 行310
    Mixed --> ScratchBuffer: GLES 写 scratch 行596
    ScratchBuffer --> OutputBuffer: HWC 读 scratch 并写 sink output 行258 与 行267
    OutputBuffer --> SinkQueue: presentFence 后 queue 行310
```

**讲解**：GPU-only 与 HWC-only 都只涉及 sink 一条 BufferQueue；MIXED 多出 scratch 的内部 BufferQueue，目的是避免 HWC 同时读写同一块 buffer。`VirtualDisplaySurface.h:230-246` 的 DebugState 注释也把 `Prepared → Gpu → GpuDone → Hwc → Idle` 的帧内状态机写死了，本图是它在缓冲维度上的展开。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. FramebufferSurface 在物理屏链路里是什么角色？
**常考厂商**：华为 / 小米 / OPPO / 车厂
**考点**：ConsumerBase 与 DisplaySurface 双继承
**答案**：`FramebufferSurface.h:48` 定义 `class FramebufferSurface : public ConsumerBase, public compositionengine::DisplaySurface`。`FramebufferSurface.cpp:118-129` 的 `advanceFrame` 调 `nextBuffer`，`:138` `acquireBufferLocked` 从 BufferQueue 拿 GPU 画好的 client target，`:168` `mHwc.setClientTarget` 交给 HWC。它是物理屏 client target 的消费者与 HWC 入口。
**加分项 / 追问**：「为什么 `beginFrame` 和 `prepareFrame` 是空的？」→ `FramebufferSurface.cpp:110-116` 直接返回 `NO_ERROR`，物理屏没有 CompositionType 路由需求。

### Q2. client target 是怎么从 RenderEngine 到 HWC 的？
**常考厂商**：字节 / vivo / 大疆
**考点**：GPU 输出缓冲落地
**答案**：`Output.cpp:1287-1288` 按 `usesClientComposition || flipClientTarget` 调 `mRenderSurface->dequeueBuffer`，`Output.cpp:1299` `composeSurfaces` 用 RenderEngine 画 CLIENT 层，`Output.cpp:1622` `flip` 后由 DisplaySurface latch。物理屏 `FramebufferSurface.cpp:168` 调 `HWComposer::setClientTarget`（`HWComposer.cpp:395-405`），再转 `HWC2.cpp:460-468` 的 `Display::setClientTarget`。
**加分项 / 追问**：「fence 怎么传？」→ `FramebufferSurface.cpp:165` 取 `item.mFence` 作 `outFence`；`Output.cpp:1647-1648` 把 `clientTargetAcquireFence` 并入 releaseFence。

### Q3. 本基线真的有 OutputRank 吗？
**常考厂商**：OPPO / 荣耀 / 车厂
**考点**：版本差异与源码即事实
**答案**：没有。用户指定 grep 只命中 `CompositionType`，额外 `grep -rn 'OutputRank\|mOutputRank'` 在 `DisplayHardware/` 无输出。真实对象是 `DisplaySurface.h:52` 的 `enum class CompositionType { Unknown, Gpu, Hwc, Mixed }` 与 `VirtualDisplaySurface.h:104-110` 的 `Source { SOURCE_SINK, SOURCE_SCRATCH }`。旧资料中的 OutputRank 命名**需核实**。
**加分项 / 追问**：「三种配置写在哪？」→ `VirtualDisplaySurface.h:53-79` 注释，`RenderSurface.cpp:138-145` 是实际映射算法。

### Q4. Gpu / Hwc / Mixed 是怎么算出来的？
**常考厂商**：小米 / 腾讯 / 车厂
**考点**：uses 标志到 CompositionType
**答案**：`Display.cpp:321-322` 在 `applyCompositionStrategy` 中按最终层状态重算 `usesClientComposition` 与 `usesDeviceComposition`；`RenderSurface.cpp:134-151` 的 `prepareFrame` 在 `:138-145` 用两个布尔值映射：双真 Mixed，仅 Client 为 Gpu，仅 Device 或双假为 Hwc，`:148` 传给 `mDisplaySurface->prepareFrame`。
**加分项 / 追问**：「谁决定 uses 标志？」→ HAL validate 回 changedTypes 后由 `Display::applyCompositionStrategy` 接受，详见 `hwc/05_composition_decision`。

### Q5. 物理屏和虚拟屏在 SurfaceFlinger 构造时有什么差异？
**常考厂商**：华为 / 字节 / 车厂
**考点**：DisplaySurface 选择
**答案**：`SurfaceFlinger.cpp:3553-3559` 对 `state.isVirtual()` 构造 `VirtualDisplaySurface`，并把 VDS 自身作为 producer；`:3560-3571` 对物理屏构造 `FramebufferSurface`，producer 是 `bqProducer`。`SurfaceFlinger.cpp:3615-3617` 把二者统一交给 `setupNewDisplayDeviceInternal`。物理屏忽略非空 `state.surface`（`:3561-3564`），虚拟屏把它当 sink。
**加分项 / 追问**：「虚拟屏宽高格式从哪来？」→ `SurfaceFlinger.cpp:3499-3507` 从 `state.surface` query `NATIVE_WINDOW_WIDTH / HEIGHT / FORMAT`。

### Q6. GLES 消费虚拟屏时 dequeueBuffer 到底去哪里拿 buffer？
**常考厂商**：OPPO / vivo / 快手
**考点**：sink 与 scratch mux
**答案**：`VirtualDisplaySurface.cpp:459-535` 的 `dequeueBuffer` 在 `:487` 调 `fbSourceForCompositionType`；`:799-800` 规定 MIXED 返回 `SOURCE_SCRATCH`，其余返回 `SOURCE_SINK`。`SOURCE_SINK` 分支在 `:526-528` 复用 `mOutputProducerSlot`，`SOURCE_SCRATCH` 分支在 `:531-533` 从内部 BufferQueue dequeue 并映射 producer slot。
**加分项 / 追问**：「GPU virtual display 快路径呢？」→ `:463-478` 对 `GpuVirtualDisplayId` 直接从 `SOURCE_SINK` dequeue 并返回。

### Q7. MIXED 为什么需要 scratch BufferQueue？
**常考厂商**：华为 / 小米 / 车厂
**考点**：读写分离
**答案**：`VirtualDisplaySurface.h:71-79` 注释说明部分 HWC 不能读 FB target 与写 output buffer 用同一块 buffer。`VirtualDisplaySurface.cpp:592-611` 在 queueBuffer 时把 GLES 结果 queue 到 `SOURCE_SCRATCH` 再 `acquireBufferLocked`，得到 `mFbProducerSlot` 与 `mFbFence`；`advanceFrame` 在 `:258` 把 sink buffer 设为 output buffer、`:267` 把 scratch 设为 client target。
**加分项 / 追问**：「scratch 何时释放？」→ `VirtualDisplaySurface.cpp:292-302` 的 `onFrameCommitted` 在 Mixed 下 addReleaseFence 并 release scratch。

### Q8. 虚拟屏的 setOutputBuffer 与物理屏有什么不同？
**常考厂商**：荣耀 / 车厂 / 腾讯
**考点**：HWC 输出目标
**答案**：物理屏只需要 `setClientTarget`；虚拟屏在 `VirtualDisplaySurface.cpp:258` 调 `HWComposer::setOutputBuffer`（`HWComposer.cpp:659-666`），后者转 `HWC2.cpp:488-495` 的 `Display::setOutputBuffer` 把 sink buffer handle 交给 HAL。`:267` 再按是否有 fbBuffer 调 `setClientTarget`。`beginFrame` 的 `refreshOutputBuffer`（`VirtualDisplaySurface.cpp:747-783`）会先从 sink dequeue output buffer。
**加分项 / 追问**：「output buffer 的 fence 何时更新？」→ `VirtualDisplaySurface.cpp:777-780` 先以 `Fence::NO_FENCE` 设置，GPU-only 在 queueBuffer 后拿到 `mFbFence` 再更新；具体实现见 `VirtualDisplaySurface.cpp:633-635` 方法级描述。

### Q9. 投屏或录屏的 sink 是怎么进入 SurfaceFlinger 的？
**常考厂商**：字节 / 阿里 / 车厂
**考点**：DisplayState 事务
**答案**：`SurfaceFlinger.cpp:5251-5265` 的 `setDisplayStateLocked` 在 `eSurfaceChanged` 且 binder 不同时把 `s.surface` 写入 `state.surface` 并置 `eDisplayTransactionNeeded`；`SurfaceFlinger.cpp:3499-3507` query 宽高格式；`:3556-3557` 把 `state.surface` 作为 sink 构造 VDS；`:3615-3617` 建立 DisplayDevice。Java 侧 DisplayManager 或 MediaProjection 调用链**需核实**。
**加分项 / 追问**：「录屏和投屏在 Native 侧有分支吗？」→ 本基线只看到同一个 `IGraphicBufferProducer` sink，业务差异由上层消费者解释，SF 不按业务名分流。

### Q10. onFrameCommitted 在两种 DisplaySurface 中分别做什么？
**常考厂商**：小米 / OPPO / 车厂
**考点**：present 后释放与回灌
**答案**：`FramebufferSurface.cpp:202-221` 在 `mHasPendingRelease` 时取 `mHwc.getPresentFence`，给上一块物理屏 client target addReleaseFence 后 `releaseBufferLocked`。`VirtualDisplaySurface.cpp:274-330` 取 `retireFence`，Mixed 下释放 scratch（`:292-302`），随后 `:305-317` 把 `SOURCE_SINK` 的 output buffer 用 `mSource[SOURCE_SINK]->queueBuffer` 回灌给外部 sink。
**加分项 / 追问**：「为什么用 presentFence 或 retireFence？」→ 它代表 HWC 已读完或写完，buffer 此时才能安全 release 或 queue 给消费者。

---

## 5. 新手阅读指引

### 第 1 阶段：鸟瞰

#### 第 1 步：先校正 OutputRank 与三种配置
- **读什么**：`DisplaySurface.h` 行 45-60；`VirtualDisplaySurface.h` 行 42-80、行 104-110；本文 1.5。
- **为什么读**：题目里的 OutputRank 在本基线不存在，不先校正会把枚举名与 Source 全部记错。
- **答案要点**：① `CompositionType` 是 Gpu / Hwc / Mixed；② `Source` 是 sink 与 scratch；③ MIXED 才用 scratch；④ GpuVirtualDisplayId 有直通快路径。
- **自测**：`fbSourceForCompositionType` 对 Hwc 返回什么？答案：`SOURCE_SINK`，见 `VirtualDisplaySurface.cpp:799-800`。

### 第 2 阶段：主链路

#### 第 2 步：从 SF present 跟到 RenderSurface 的 prepareFrame
- **读什么**：`SurfaceFlinger.cpp` 行 2725-2728；`CompositionEngine.cpp` 行 91-117；`Output.cpp` 行 1045-1064、行 1280-1299、行 1612-1626；`RenderSurface.cpp` 行 134-155。
- **为什么读**：先建立「一帧两次遍历 output → strategy → dequeue → compose → flip」的骨架，再看 DisplaySurface 差异。
- **答案要点**：① `CompositionEngine::present` 行 104 prepare、行 115 present；② `Output::prepareFrame` 行 1055 选策略；③ `dequeueRenderBuffer` 行 1287 才申请 client target；④ `postFramebuffer` 行 1622 flip、行 1626 通知完成。
- **自测**：没有 Client 层时一定不 dequeue 吗？答案：通常不，但 `flipClientTarget` 为真时仍会，见 `Output.cpp:1287`。

### 第 3 阶段：细节与落地

#### 第 3 步：对比物理屏 FBS 与虚拟屏 VDS 的缓冲路径
- **读什么**：`FramebufferSurface.h` 行 46-60；`FramebufferSurface.cpp` 行 110-130、行 132-190、行 202-221、行 266-268；`VirtualDisplaySurface.cpp` 行 160-220、行 222-300、行 459-535、行 559-640、行 747-800。
- **为什么读**：把「物理屏只有 client target」与「虚拟屏还有 output buffer、sink、scratch」逐行对上。
- **答案要点**：① FBS 在行 168 setClientTarget；② VDS 在行 258 setOutputBuffer、行 267 setClientTarget；③ dequeueBuffer 行 487 按 CompositionType 选源；④ onFrameCommitted 行 310 把 sink buffer queue 给消费者。
- **自测**：MIXED 时 GLES 写的是 sink 吗？答案：不是，是 scratch，见 `VirtualDisplaySurface.h:71-79` 与 `VirtualDisplaySurface.cpp:592-611`。

### 第 4 阶段：动手验证

#### 第 4 步：用 dumpsys 与 logcat 对照缓冲异常
- **读什么**：`FramebufferSurface.cpp:126`、`:143`、`:170`；`VirtualDisplaySurface.cpp:244`、`:585`；本文 8.2；按「先看 display 列表 → 再抓 latch 与 posting 日志 → 最后对照源码分支」的顺序。
- **为什么读**：虚拟屏黑屏、录屏卡帧时，先判断是 sink 没 buffer、scratch 没释放，还是 HWC set 失败。
- **答案要点**：① `error latching next FramebufferSurface buffer` 对应物理屏 acquire 失败；② `error posting framebuffer` 对应 `setClientTarget` 失败；③ `no buffer, bailing out` 对应 VDS 没有 output producer slot。
- **自测**：出现 `no buffer, bailing out` 应优先查哪两段？答案：`refreshOutputBuffer` 行 747-783 与 `dequeueBuffer` 行 491-498。

```bash
adb shell dumpsys SurfaceFlinger --displays
adb shell dumpsys SurfaceFlinger
adb shell logcat -d | grep -iE "error latching next FramebufferSurface buffer|error posting framebuffer|no buffer, bailing out|VirtualDisplaySurface"
```

---

## 6. 边界说明

### 深入分析（强耦合的 Native/跨进程环节）

- **BufferQueue 跨进程**：`SurfaceFlinger.cpp:5259-5262` 写入的 `state.surface` 是外部 sink 的 `IGraphicBufferProducer`；VDS 在 `VirtualDisplaySurface.cpp:582`、`:310` 对它 queueBuffer，在 `:760` 对它 dequeueBuffer。本专题只描述 SF 侧调用点与 fence 作用，不猜测 Binder 与 BufferQueue 内核实现。
- **Composer HAL output buffer 写入**：`HWComposer.cpp:659-666`、`HWC2.cpp:488-495` 只证明 SF 把 buffer handle 与 acquireFence 交给 HAL；HAL 内部何时写、如何转 YUV、是否做 HDCP，**需核实**。
- **GLES 生产端**：`RenderSurface.cpp:154` 与 `:205` 是 dequeue / queue 的 SF 侧入口，GLES 驱动内部如何把 `ExternalTexture` 变成可渲染对象属 RenderEngine 边界，见 `sf/05_composition`。
- **MTK 定制**：`SurfaceFlinger.cpp:3519-3537` 的 `MTK_SF_HWC_VDS_SUPPORT` 可选择 HWC 虚拟屏 id 或 GPU 虚拟屏 id；`VirtualDisplaySurface.cpp:160-171`、`:459-478` 对 `GpuVirtualDisplayId` 走 sink 直通。厂商策略开关的内部判定**需核实**。

### 简要说明（弱相关）

- validate、present、releaseFences 的命令提交与 fence 合并见 `hwc/04_validate_present`；Composition 类型与 GPU 回退见 `hwc/05_composition_decision`；VSync 调度见 `sf/03_vsync_sync`；BufferQueue 槽位基础见 `sf/04_buffer_queue`。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 FramebufferSurface 与 VirtualDisplaySurface"]
    SF["SurfaceFlinger 帧循环与 DisplayDevice"]
    WMS["WMS 窗口与 DisplayPolicy"]
    AMS["AMS 与 Activity 显示策略"]
    IMS["InputManagerService 输入目标"]
    HAL["Composer HAL AIDL 或 HIDL"]
    APP["投屏或录屏 App sink"]
    BQ["BufferQueue 与 GLES 生产端"]
    SELF -->|由 SF processDisplayAdded 创建 行3547| SF
    SF -->|消费 WMS Transaction 中的 surface 与 layerStack| WMS
    WMS -->|由 AMS 决定 Activity 落到哪块屏| AMS
    SF -->|buildWindowInfos 共享 display 状态| IMS
    SELF -->|setClientTarget 与 setOutputBuffer| HAL
    SELF -->|dequeue 与 queue sink buffer| APP
    SELF -->|ConsumerBase 与 producer mux| BQ
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| SurfaceFlinger | `SurfaceFlinger.cpp:2727` 驱动 CompositionEngine，`:3547-3572` 创建两种 DisplaySurface | `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 帧循环、Display 事务、物理屏与虚拟屏分流 |
| WindowManagerService | Transaction 提交 `surface`、layerStack、窗口尺寸与 mirror 策略 | `frameworks/native/libs/gui/SurfaceComposerClient.cpp`、`SurfaceFlinger.cpp:5251-5265` | 决定哪些窗口进入虚拟屏，提供 sink 变更事务 |
| AMS 与 ATMS | 不直接调用 DisplaySurface；经 Activity 显示策略与 WMS 多屏决策间接决定虚拟屏内容 | 方法级描述，Java 侧调用链**需核实** | 组件生命周期、Activity 落到主屏或虚拟屏 |
| InputManagerService | `SurfaceFlinger.cpp:3951-3974` 以 layerStack 归并窗口信息；虚拟屏可配 receivesInput | `SurfaceFlinger.cpp:3956`、`DisplayDevice.h:117` | 输入目标 display 判定，与缓冲路径共享 display 状态 |
| Composer HAL | `HWComposer.cpp:395-405` 设置 client target，`:659-666` 设置虚拟屏 output buffer | `HWComposer.cpp`、`HWC2.cpp`、`AidlComposerHal.cpp` | 硬件合成、写虚拟屏输出、presentFence |
| App 与 MediaProjection | 提供 `state.surface` 作为 sink，消费 VDS queue 出来的最终画面 | `SurfaceFlinger.cpp:5259-5262`、`VirtualDisplaySurface.cpp:310` | 投屏、录屏、截图等跨进程画面消费 |

### 7.3 逐模块业务说明

**SurfaceFlinger（宿主与编排）**：`SurfaceFlinger.cpp:2727` 把 `refreshArgs` 交给 CompositionEngine；`:3493-3512` 根据 `state.surface` query 虚拟屏参数；`:3547-3572` 选择 FBS 或 VDS；`:3615-3617` 建立 DisplayDevice。业务边界：SF 管 display 生命周期与帧循环，不实现 BufferQueue 内部槽位算法。

**CompositionEngine 与 RenderSurface（策略到缓冲的桥）**：`Output.cpp:1045-1064` 决定合成策略，`RenderSurface.cpp:134-151` 把 uses 标志映射为 CompositionType，`:154` 与 `:205` 对 producer dequeue / queue。业务边界：它只看到 `DisplaySurface` 抽象，不关心 sink 是录屏 App 还是投屏会话。

**WMS 与 AMS（内容与显示策略来源）**：WMS 通过 Transaction 决定窗口树、layerStack、surface 与 mirror 策略；AMS 决定 Activity 与任务栈落到哪块屏。本基线 HWC Native 侧没有 AMS 直接调用点，Java 侧具体链路**需核实**，但它们最终都落到 `state.surface` 与层列表，进而影响 VDS 是否启用。

**IMS（共享 display 状态）**：`SurfaceFlinger.cpp:3951-3974` 用 `getLayerStack()` 与 `DisplayDevice::InputInfo` 归并输入窗口信息。虚拟屏若配置接收输入，IMS 与 VDS 共用同一份 display 状态；但 IMS 不参与 buffer 的 dequeue、queue 或 HWC set。

**Composer HAL 与外部 sink（输出端）**：HAL 通过 `setClientTarget` 读 GPU 结果，通过 `setOutputBuffer` 写虚拟屏输出；外部 sink 在 `onFrameCommitted` 后拿到带 retireFence 的 buffer。业务边界：HAL 不管理 SF 的 layerStack，sink 不感知 CompositionType，二者只通过 VDS 编排的 buffer 与 fence 协作。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点

1. **「本基线有 OutputRank」——错**：`DisplayHardware/` 下 `grep -rn 'OutputRank\|mOutputRank'` 无命中，真实对象是 `DisplaySurface.h:52` 的 CompositionType 与 `VirtualDisplaySurface.h:104-110` 的 Source。
2. **「物理屏也要 setOutputBuffer」——错**：物理屏只有 `FramebufferSurface.cpp:168` 的 `setClientTarget`；`setOutputBuffer` 是虚拟屏路径，见 `HWComposer.cpp:659-666`。
3. **「GPU-only 直接把 buffer queue 给 App」——错**：`VirtualDisplaySurface.h:57-63` 明确 VDS 先扣住 sink buffer，等 HWC present 完成再 `onFrameCommitted` queue。
4. **「MIXED 与 GPU-only 都用 sink 当 FB target」——错**：`VirtualDisplaySurface.cpp:799-800` 让 MIXED 用 `SOURCE_SCRATCH`，避免 HWC 读写同一 buffer。
5. **「虚拟屏 producer 是 bqProducer」——错**：`SurfaceFlinger.cpp:3559` 把 VDS 自身作为 producer；`bqProducer/bqConsumer` 只是 VDS 内部 scratch 源。

### 8.2 调试入口

```bash
adb shell dumpsys SurfaceFlinger --displays
adb shell dumpsys SurfaceFlinger
adb shell logcat -d | grep -iE "error latching next FramebufferSurface buffer|error posting framebuffer|no buffer, bailing out|VirtualDisplaySurface|composition type changed"
```

- `error latching next FramebufferSurface buffer` 对应 `FramebufferSurface.cpp:126`，先查物理屏 RenderSurface 是否 queueBuffer 成功。
- `error posting framebuffer` 对应 `FramebufferSurface.cpp:170`，查 `HWComposer::setClientTarget` 与 HWC display 状态。
- `no buffer, bailing out` 对应 `VirtualDisplaySurface.cpp:244`、`:497`，查 `refreshOutputBuffer` 的 sink dequeue 是否失败。
- `composition type changed` 对应 `VirtualDisplaySurface.cpp:196-199`，可用来观察 Gpu / Hwc / Mixed 切换。

### 8.3 版本差异（本基线现状）

- **OutputRank 命名已不存在**：本基线用 `CompositionType` 位标志与 `Source` 枚举表达三种配置；旧资料若写 `mOutputRank`，对照源码时应先标注「需核实」。
- **GpuVirtualDisplayId 快路径**：`VirtualDisplaySurface.cpp:160-171`、`:459-478` 对纯 GPU 虚拟屏直接从 sink dequeue 并 queue，绕过 HWC output buffer 路径；`SurfaceFlinger.cpp:3519-3537` 的 MTK 宏影响 id 选择，厂商策略内部**需核实**。
- **MTK 调试宏**：`FramebufferSurface.cpp:174-187` 的 `MTK_SF_GUI_DEBUG_SUPPORT`、`VirtualDisplaySurface.cpp:286-290` 的 WFD presentFence 跟踪只在本分支出现，AOSP 通用结论不要直接套用。

### 8.4 面试陷阱与衔接

- 问「虚拟屏三种模式」→ 先纠正没有 OutputRank，再按 `RenderSurface.cpp:138-145` 讲映射、按 `VirtualDisplaySurface.h:53-79` 讲三种 buffer 路径，最后补 `SOURCE_SCRATCH`。
- 问「client target 与 output buffer 区别」→ 回到 `hwc/05_composition_decision`：前者是 GPU 合成结果，后者是 HWC 写虚拟屏外部消费者的目标；物理屏只有前者。
- 问「presentFence 为什么能 queue sink」→ 回到 `hwc/04_validate_present`：presentFence 代表整帧 HWC 完成，`VirtualDisplaySurface.cpp:305-317` 用它作为 retireFence 保护 sink buffer。

### 8.5 给新手的鼓励

这一篇最容易卡在「为什么明明是录屏，却还要给 HWC 准备 client target」。抓住一条主线即可：CompositionEngine 对所有 output 都走同一套 prepare / present 抽象，物理屏把结果送上面板，虚拟屏把结果写进 sink；`FramebufferSurface` 与 `VirtualDisplaySurface` 只是把同一帧 buffer 适配到不同终点。能画出 `SF → RenderSurface → DisplaySurface → HWC / sink` 这张图，再回看 04 的 validate 与 05 的 changedTypes，HWC 专题体系就闭环了。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把物理屏与虚拟屏的缓冲适配从「记住类名」练成「讲得出数据流」：先用 ZPD 定位对 DisplaySurface、三种配置与 sink/scratch 的掌握程度，再走费曼三轮——第 1 轮讲给门外汉去术语，第 2 轮讲给同事扛追问，第 3 轮压缩成三句话并迁移到新场景。每处卡壳都回到本文行号补源码证据。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道画面要交给屏幕或录屏消费者，知道 BufferQueue 是生产消费模型 | 能说出「生产端画完、消费端拿走」的基本关系 | 答不出回看 1.1 与 `sf/04_buffer_queue` |
| 最近发展区（借力可学会） | `FramebufferSurface` 双继承与 `nextBuffer` 闭环、`VirtualDisplaySurface` 的 Gpu/Hwc/Mixed 三配置、`Source` 的 sink/scratch mux、`RenderSurface` 的 uses 映射、`setClientTarget` 与 `setOutputBuffer` 分工 | 借助 2.1-2.6 的代码锚点，能复述「uses 标志 → CompositionType → prepareFrame → dequeue/queue → advanceFrame → onFrameCommitted」 | 先看 2.2/2.3/2.4 → 合上文档口述 → 只在不顺处回看对应行号 |
| 超出当前区（暂不要求） | HAL 内部如何把 output buffer 写外部 sink、GLES 驱动如何消费 ExternalTexture、Java 侧 VirtualDisplay 调用链 | 知道属于 HAL/RenderEngine/Java 边界即可 | 读第 6 章边界说明，不猜测内部实现 |

**先行组织者（读前 30 秒）**：把屏与虚拟屏想成「两条出水口」——物理屏只有一条管子：GPU 画好的大图（client target）直接接给硬件显示；虚拟屏有两条管子：一条是 GPU 画好的大图（FB target），一条是硬件要写出去的外部画面（output buffer，终点是投屏或录屏的接收者）。虚拟屏还要根据这帧由谁画来选中介：全硬件画、全 GPU 画、还是混合画；混合画时为了不让硬件一边读又一边写同一块画布，就多准备一块「草稿布」。

**本专题 3 个代码锚点（记住这 3 处，缓冲乱流就散不了）**：
1. `FramebufferSurface.cpp:132-172` 的 `nextBuffer`：`行 138` acquire、`行 168` `setClientTarget`。
2. `RenderSurface.cpp:134-151` 的 `prepareFrame`：`行 138-145` 把 `usesClientComposition` 与 `usesDeviceComposition` 映射为 Gpu/Hwc/Mixed。
3. `VirtualDisplaySurface.cpp:459-535` 的 `dequeueBuffer`：`行 487` 选源，`VirtualDisplaySurface.cpp:799-800` 规定 MIXED 走 `SOURCE_SCRATCH`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 BufferQueue、client target、sink 这些词，讲清「物理屏和虚拟屏怎么把画好的画面送出去」。

**我的 30 秒人话版**：
> 物理屏很简单：GPU 画好一张大图，SF 的物理屏适配器从队列里取出来，直接交给底层显示硬件去显示；显示完成后拿到「已经上屏」的信号，再释放上一张图。
> 虚拟屏（投屏、录屏）复杂一些：画面最终要送给外部的接收者。如果这帧全由 GPU 画，适配器直接拿接收者的画布来画，先扣住不交出去，等硬件显示这一步走完再交给接收者；如果全由硬件画，适配器就向接收者要一块输出画布让硬件写；如果有的层 GPU 画、有的层硬件画，硬件不能同时读写同一块画布，就先让 GPU 画在一块内部草稿布上，硬件拿草稿布当输入、再写另一块接收者画布。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 三种配置由谁算出 | `Display.cpp:321-322` 重算两个 uses 标志，`RenderSurface.cpp:138-145` 映射为 Mixed/Gpu/Hwc | 配置不是 HAL 直接给的，而是 SF 按最终层状态算出的 |
| 为什么混合配置要草稿布 | `VirtualDisplaySurface.h:71-79` 注释说明部分 HWC 不能读写同一 buffer；`VirtualDisplaySurface.cpp:592-611` queue 后再 acquire | 草稿布避免硬件同时读写同一块内存 |
| 物理屏和虚拟屏在创建时差在哪 | `SurfaceFlinger.cpp:3553-3559` 虚拟屏构造 VDS 且以 VDS 自身为 producer，`:3567-3570` 物理屏构造 FBS 且 producer 是 `bqProducer` | 虚拟屏的 producer 是 VDS 自身，内部再在 sink 与 scratch 间分流 |

**本轮过关标准**：合上文档，能用「两条出水口 + 三种配置 + 草稿布」讲清两类屏的差别，并说出「物理屏绝不会调用 `setOutputBuffer`」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：本基线到底有没有 `OutputRank` / `mOutputRank`？三种配置用什么表达？
   - **答**：没有。`DisplayHardware/` 下实测无命中；三种配置由 `DisplaySurface.h:52` 的 `CompositionType`（Gpu/Hwc/Mixed）与 `VirtualDisplaySurface.h:104-110` 的 `Source`（sink/scratch）表达。
   - **源码证据**：`DisplaySurface.h:52`、`VirtualDisplaySurface.h:104-110`、`RenderSurface.cpp:138-145`、1.5 节实测表。
2. **追问**：GPU-only 帧里 GLES 直接写接收者画布，为什么不能画完立刻交给接收者？
   - **答**：VDS 先扣住这块 sink buffer，等 HWC present 完成在 `onFrameCommitted` 时才 queue 给外部 sink；这块 buffer 同时充当 FB target 与 output buffer。
   - **源码证据**：`VirtualDisplaySurface.h:57-63` 注释、`VirtualDisplaySurface.cpp:582`、`VirtualDisplaySurface.cpp:305-317` 与 `:310`。
3. **追问**：`onFrameCommitted` 在两种 DisplaySurface 里分别做什么？
   - **答**：物理屏在 `FramebufferSurface.cpp:202-221` 用 presentFence 给上一块 buffer 加 releaseFence 并释放；虚拟屏在 `VirtualDisplaySurface.cpp:274-330` 取 retireFence，Mixed 下释放 scratch，再把 sink output buffer 带 retireFence queue 给外部消费者。
   - **源码证据**：`FramebufferSurface.cpp:202-221`、`VirtualDisplaySurface.cpp:274-330`、`:292-302`、`:305-317`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「物理屏也要 `setOutputBuffer`」→ 错。物理屏只有 `FramebufferSurface.cpp:168` 的 `setClientTarget`；`setOutputBuffer` 是虚拟屏路径（`HWComposer.cpp:659-666`）。
- **反例 2**：「MIXED 与 GPU-only 都用 sink 当 FB target」→ 错。`VirtualDisplaySurface.cpp:799-800` 让 MIXED 用 `SOURCE_SCRATCH`，其余才用 `SOURCE_SINK`。
- **反例 3**：「虚拟屏 producer 是 `bqProducer`」→ 错。`SurfaceFlinger.cpp:3559` 把 VDS 自身作为 producer，`bqProducer/bqConsumer` 只是 VDS 内部 scratch 源。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 把 uses 标志到 CompositionType 的映射说反 → 回看 2.4 与 Q4。
2. 说不出 MIXED 下 `mFbFence` 与 scratch 的来源 → 回看 2.5 与 Q7。
3. 解释不了 sink 是怎么进入 SF 的 → 回看 2.6 与 Q9（`SurfaceFlinger.cpp:5251-5265`、`:3499-3507`）。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清两类 DisplaySurface，并能把「抽象接口 + 实现适配不同终点」的框架迁移到其他输出适配场景。

**三句话压缩版**：
1. **是什么**：`DisplaySurface` 是 CompositionEngine 与显示输出端之间的缓冲适配接口，物理屏实现是 `FramebufferSurface`，虚拟屏实现是 `VirtualDisplaySurface`。
2. **怎么走**：`RenderSurface.cpp:138-145` 把 uses 标志映射为 Gpu/Hwc/Mixed → VDS `dequeueBuffer`（`VirtualDisplaySurface.cpp:487`）按类型选 sink 或 scratch → GPU 画完后 `advanceFrame` 中物理屏 `FramebufferSurface.cpp:168` 调 `setClientTarget`，虚拟屏 `VirtualDisplaySurface.cpp:258` 调 `setOutputBuffer`、`:267` 调 `setClientTarget` → present 后 `onFrameCommitted` 释放或 queue 给 sink。
3. **为什么/边界**：物理屏链路短；虚拟屏为外部 sink 增加 output buffer 与 scratch 读写分离；HAL 如何写 sink、GLES 内部实现属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 顶部画 `SurfaceFlinger present`（`行 2727`）→ `CompositionEngine` 两轮 output → `RenderSurface::prepareFrame`（标 `行 138-145`）分三个框 `Gpu`/`Hwc`/`Mixed` → 左侧画 `FramebufferSurface` 框：`nextBuffer 行 132` → `acquireBufferLocked 行 138` → `setClientTarget 行 168` → `onFrameCommitted 行 202`；右侧画 `VirtualDisplaySurface` 框：`dequeueBuffer 行 459` 选 `SOURCE_SINK`/`SOURCE_SCRATCH` → `queueBuffer 行 559`（Mixed 走 `行 592-611`）→ `advanceFrame` 的 `setOutputBuffer 行 258` + `setClientTarget 行 267` → `onFrameCommitted 行 274` → 外部 `sink queueBuffer 行 310`；底部标 `SurfaceFlinger.cpp:3553-3559` 与 `:3567-3570` 的构造分流。

**迁移题（换场景仍用同一框架）**：
- 问题：录屏与投屏在 SF Native 侧有不同实现路径吗？用「同一抽象接口、终结点不同」的框架说明。
- 参考思路：本基线两者在 Native 侧都表现为同一个 `IGraphicBufferProducer` 作为 `state.surface` sink（`SurfaceFlinger.cpp:5259-5262`），VDS 只按缓冲与 fence 协议 queue/dequeue，不按业务名分流；差异由上层消费者如何解释画面决定。
- **参考思路的正确性提示**：Java 侧 DisplayManager 或 MediaProjection 调用链本文标注「需核实」，答题时应只给 Native 侧结论。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出物理屏与虚拟屏两条缓冲路径，并标出 `行 168`、`行 258`、`行 267`、`行 310`。
2. 解释三种 CompositionType 的来源，以及 MIXED 为什么必须用 scratch。
3. 给定「录屏画面卡住但主屏正常」，从 `error latching`、`no buffer, bailing out`、`composition type changed` 三类日志给出排查顺序。

**回到原文补课路径**：
- 物理屏链路：回看 2.1、2.2。
- 三种配置与 Source：回看 2.3、2.4 与 1.5。
- 虚拟屏 mux 与创建：回看 2.5、2.6。
- 面试巩固：回看第 4 章 Q1-Q10 与第 8 章易错点；上下游读 `hwc/04_validate_present`、`hwc/05_composition_decision`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
