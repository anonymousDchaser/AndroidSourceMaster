# Demo 08：系统级录屏 / 投屏定制（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`sf/07_customization/SurfaceFlinger深度定制实战.md` 案例 6「系统级录屏 / 投屏定制（VirtualDisplay）」
> 落地方式：系统服务 Java 类（MediaProjection 授权 / 系统直连双入口）+ SF 侧 C++ 观测补丁 + 属性开关
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；本文所有行号均来自本基线真实 grep/sed）
> 核心文件：`MediaProjection.java`、`MediaProjectionManagerService.java`、`DisplayManagerService.java`、`VirtualDisplayAdapter.java`、`ContentRecorder.java`、`SurfaceFlinger.cpp`、`DisplayHardware/VirtualDisplaySurface.h`、`DisplayHardware/VirtualDisplaySurface.cpp`、`CompositionEngine/include/compositionengine/DisplaySurface.h`、`BufferLayer.cpp`、`CompositionEngine/src/OutputLayer.cpp`
> 一句话摘要：录屏不是「把 framebuffer 拷一份」，而是 **MediaProjection 授权 → VirtualDisplay 成为第二显示 → WMS 建立镜像层级 → SurfaceFlinger 对同一批 Layer 再合成一次 → VirtualDisplaySurface 把输出 buffer 交给 sink → 编码器与网络**。性能、安全、多路并发的全部代价，都压在这第二条合成管线上。

---

## 一、场景与需求

### 1.1 手机视角：一次授权，一条长驻的第二显示

系统录屏、无线投屏、远程协助、儿童模式过滤，底层是同一件事：把屏幕内容持续送进一个**非显示设备**。用户能感知的五件事分别对应时延、二次合成开销、secure 排除、带宽功耗、生命周期：首帧 ≤ 500ms；1080p30 拖动不比主屏慢半拍；密码框与 DRM 必须是黑块；录 30 分钟不能把主屏拖掉帧；停止后虚拟屏立刻消失、无黑块无残留图层。

### 1.2 车机 / DVR 视角：主屏 + 副屏双路，HWC 是稀缺资源

DVR 要同时留证中控主屏与副屏，有些项目还要第三路远程诊断。两个硬约束：`HWComposer.cpp` 行 184-185 的 `getMaxVirtualDisplayCount()` 直接问 HAL 能开几个虚拟屏，`SurfaceFlinger.cpp` 行 659-676 的 `acquireVirtualDisplay` 申请不到就打 `Falling back to GPU virtual display` 并退 GPU——超出上限那一路是从硬件合成整条退到 RenderEngine；另外虚拟屏不能被当成主屏内容再镜像一次，否则出现「画面里套画面」，`ContentRecorder.java` 行 258 把镜像树 reparent 到虚拟屏 `DisplayContent`、把 `windowingLayer` 与 `overlayLayer` reparent 到 null 正是为阻断递归。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 录出来黑屏 | mp4 全黑或只有一帧 | sink 未就绪，虚拟屏 dormant |
| 只录到主屏 | 副屏内容进不来 | `AUTO_MIRROR` 默认绑默认显示 |
| 隐私泄露 | 密码框 / DRM 出现在录像里 | 误加 `VIRTUAL_DISPLAY_FLAG_SECURE` |
| 主屏掉帧 | 一开录屏整机卡 | 同一批 Layer 合成两次 + scratch 拷贝 |
| 第三路突然变卡 | 第三路时延暴涨 | HAL 虚拟屏耗尽，退 GPU |

### 1.4 验收指标（可量化）

| 编号 | 指标 | 测量口径 | 目标 |
|---|---|---|---|
| A1 | 首帧时延 | 建屏到编码器首个非 codec-config 输出 | P95 ≤ 500ms |
| A2 | 录屏帧率 | 60s 内 `MediaMuxer` 样本数 ÷ 60 | ≥ 28fps @ 30fps |
| A3 | 主屏掉帧 | `--timestats -dump` 的 `present2present` 右移桶占比 | 增量 < 1% |
| A4 | 二次合成开销 | `atrace` 中 `RenderEngine` 段 P50 差值 | < 2.0 ms/帧 |
| A5 | secure 泄露帧 | 60s 录像逐帧检测非黑像素 | 0 帧 |
| A6 | 双路并发 | 主屏 + 副屏各自满足 A2 | 两路均达标 |
| A7 | HWC 回退可观测 | `dumpsys SurfaceFlinger` 合成方式 | 回退有明确计数 |
| A8 | DDR 带宽增量 | 双路前后带宽计数 | ≤ 1.8 倍单路 |
| A10 | 回退一致性 | 关属性后与原生逐项对比 | 100% |

A4 与 A8 必须做：录屏的代价不在编码器，而在**第二条合成管线**。

### 1.5 一句话结论

**录屏的性能由「第二次合成」决定，不由码率决定。** 先把 layerStack、输出模式、secure 属性定对，再谈编码参数。

---

## 二、AOSP 原生实现全景

### 2.1 角色分层

```mermaid
graph TD
    APP[发起方 系统录屏服务] --> MP[MediaProjection]
    MP --> DMS[DisplayManagerService]
    DMS --> VDA[VirtualDisplayAdapter]
    DMS --> WMS[WindowManagerService 镜像层级]
    VDA --> SF[SurfaceFlinger]
    SF --> VDS[VirtualDisplaySurface]
    VDS --> HWC[HWComposer 或 RenderEngine]
    HWC --> ENC[编码器与网络]
```

两个关键认知：**VirtualDisplay 不是 Layer，而是一块 DisplayDevice**——`DisplayManagerService.java` 行 2312-2325 的 `configureDisplayLocked` 决定它共享哪个 `LogicalDisplay` 的 layerStack，`SurfaceFlinger.cpp` 行 3492 的 `processDisplayAdded` 为它建独立 `compositionengine::Display`；**编码不在 SF 里**，SF 只把合成结果 queue 到调用方给的 sink，`MediaCodec` 是另一个进程的消费者。

### 2.2 端到端调用链

```mermaid
sequenceDiagram
    participant APP as 发起方
    participant MP as MediaProjection
    participant DMS as DisplayManagerService
    participant VDA as VirtualDisplayAdapter
    participant WMS as WindowManagerService
    participant SF as SurfaceFlinger
    participant VDS as VirtualDisplaySurface
    participant HWC as HWComposer
    participant ENC as 编码器

    APP->>MP: createVirtualDisplay 携带 sink Surface
    MP->>MP: setWindowManagerMirroring 置真
    MP->>DMS: createVirtualDisplay 带 config 与 projection
    DMS->>DMS: flags 归一化 校验 CAPTURE_VIDEO_OUTPUT
    DMS->>VDA: 分配 displayId 与 layerStack
    VDA->>SF: SurfaceControl createDisplay
    SF->>VDS: 构造 VirtualDisplaySurface 包装 sink
    WMS->>WMS: ContentRecorder mirrorSurface 建立镜像树
    SF->>HWC: prepareFrame 决定 Gpu 或 Hwc 或 Mixed
    HWC->>VDS: setOutputBuffer 写入输出 buffer
    VDS->>ENC: queueBuffer 到 sink
    Note over SF,ENC: 同一批 Layer 在主屏与虚拟屏各合成一次
```

链上六个可注入点，第五节只改两个（Java 侧创建参数、C++ 侧观测），其余保持原生。

### 2.3 源码片段 1：MediaProjection 把「授权」翻译成「显示」

```java
// frameworks/base/media/java/android/media/projection/MediaProjection.java 行 171-199（节选）
    public VirtualDisplay createVirtualDisplay(
            @NonNull VirtualDisplayConfig.Builder virtualDisplayConfig,
            @Nullable VirtualDisplay.Callback callback, @Nullable Handler handler) {
        try {
            final WindowContainerToken token = mImpl.getTaskRecordingWindowContainerToken();
            Context windowContext = null;
            ContentRecordingSession session;
            // ... 省略按 token 为空与否构造 createDisplaySession 或 createTaskSession
            virtualDisplayConfig.setWindowManagerMirroring(true);       // 行 188
            final DisplayManager dm = mContext.getSystemService(DisplayManager.class);
            final VirtualDisplay virtualDisplay = dm.createVirtualDisplay(this,
                    virtualDisplayConfig.build(), callback, handler, windowContext);
            if (virtualDisplay == null) {
                // WM 与 DM 异步，WMS 先失败会让录制整体停止，null 是合法结果
                return null;
            }
            session.setDisplayId(virtualDisplay.getDisplay().getDisplayId());  // 行 199
```

**在干什么 / 为什么**：`MediaProjection` 不抓像素，它按是否指定 `WindowContainerToken` 构造 `ContentRecordingSession`（整屏或单 Task，行 182 / 185），把 `setWindowManagerMirroring(true)` 置真（行 188），通过 `DisplayManager` 建屏并把新 displayId 回填进 session（行 190 / 199）。Android 13 把「镜像谁的内容」从 DMS 搬到 WMS：该标志为真时 `DisplayManagerService.java` 行 2319 跳过 DM 侧镜像，改由 WMS `ContentRecorder` 建镜像树，才能精细控制「录整屏」还是「录一个 Task」。
**坑**：返回 `null` 是**合法结果**，注释明写 WMS 与 DM 异步、WMS 先失败会把录制整体停掉。旧文「拿到返回值就 drainEncoder」在这里会 NPE。

### 2.4 源码片段 2：DisplayManagerService 的 flags 归一化与权限闸门

```java
// frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java 行 1338-1372（节选）
        if ((flags & VIRTUAL_DISPLAY_FLAG_PUBLIC) != 0) {
            flags |= VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR;
            // ... 省略 CAN_SHOW_WITH_INSECURE_KEYGUARD 的抛异常分支
        }
        if ((flags & VIRTUAL_DISPLAY_FLAG_OWN_CONTENT_ONLY) != 0) {
            flags &= ~VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR;      // 行 1347-1348
        }
        if ((flags & VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR) != 0) {
            flags &= ~VIRTUAL_DISPLAY_FLAG_OWN_DISPLAY_GROUP;
        }
        if (projection != null) {
            // ... 省略 isValidMediaProjection 校验与 RemoteException 处理
            flags = projection.applyVirtualDisplayFlags(flags);   // 行 1360
        }
        if (callingUid != Process.SYSTEM_UID
                && (flags & VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR) != 0) {
            if (!canProjectVideo(projection)) {
                throw new SecurityException("Requires CAPTURE_VIDEO_OUTPUT or "
                        + "CAPTURE_SECURE_VIDEO_OUTPUT permission, or an appropriate "
                        + "MediaProjection token in order to create a screen sharing virtual "
                        + "display.");
            }
        }
```

**在干什么 / 为什么**：`createVirtualDisplayInternal`（行 1310）里最关键的 35 行。顺序固定：`PUBLIC` 隐式补 `AUTO_MIRROR`（行 1338-1339）→ `OWN_CONTENT_ONLY` 清掉 `AUTO_MIRROR`（行 1347-1348）→ `AUTO_MIRROR` 清掉 `OWN_DISPLAY_GROUP`（行 1350-1351）→ `applyVirtualDisplayFlags` 二次改写（行 1360）→ 权限校验（行 1366-1372）。`PUBLIC` 语义是「别人也能放窗口」默认镜像主屏，`OWN_CONTENT_ONLY` 语义是「只显示自己发起的内容」；同时为真无法决策，故规定**后者覆盖前者**。`DisplayManager.java` 行 246 把这条写成契约：*"mutually exclusive with VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR. If both flags are specified then the own-content only behavior will be applied."*；行 266 从 `AUTO_MIRROR` 侧再声明一次。常量已核实：`PUBLIC = 1 << 0`（行 179）、`PRESENTATION = 1 << 1`（行 205）、`SECURE = 1 << 2`（行 231）、`OWN_CONTENT_ONLY = 1 << 3`（行 258）、`AUTO_MIRROR = 1 << 4`（行 288）。
**坑**：权限检查在归一化**之后**，`PUBLIC` 会连带触发 `AUTO_MIRROR` 的权限要求；行 1374-1378 / 1382-1388 还限制 `SECURE` 与 `TRUSTED` 只能由 `SYSTEM_UID` 使用。录屏虚拟屏绝不能为「录到 DRM」加 SECURE——那不但拿不到内容，还会让 secure 层不再被黑化。

### 2.5 源码片段 3：MediaProjection 三种 type 反向改写 flags

```java
// frameworks/base/services/core/java/com/android/server/media/projection/MediaProjectionManagerService.java 行 467-487
        public int applyVirtualDisplayFlags(int flags) {
            if (mType == MediaProjectionManager.TYPE_SCREEN_CAPTURE) {
                flags &= ~DisplayManager.VIRTUAL_DISPLAY_FLAG_OWN_CONTENT_ONLY;
                flags |= DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR
                        | DisplayManager.VIRTUAL_DISPLAY_FLAG_PRESENTATION;
                return flags;
            } else if (mType == MediaProjectionManager.TYPE_MIRRORING) {
                flags &= ~(DisplayManager.VIRTUAL_DISPLAY_FLAG_PUBLIC |
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR);
                flags |= DisplayManager.VIRTUAL_DISPLAY_FLAG_OWN_CONTENT_ONLY |
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_PRESENTATION;
                return flags;
            } else if (mType == MediaProjectionManager.TYPE_PRESENTATION) {
                flags &= ~DisplayManager.VIRTUAL_DISPLAY_FLAG_OWN_CONTENT_ONLY;
                flags |= DisplayManager.VIRTUAL_DISPLAY_FLAG_PUBLIC |
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_PRESENTATION |
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR;
                return flags;
            } else  {
                throw new RuntimeException("Unknown MediaProjection type");
            }
        }
```

**在干什么 / 为什么**：`TYPE_SCREEN_CAPTURE`（录屏）强制 `AUTO_MIRROR`、清 `OWN_CONTENT_ONLY`；`TYPE_MIRRORING`（投屏）反过来；`TYPE_PRESENTATION` 三者全给。录屏要「看到别人在显示什么」必须共享 layerStack，投屏要「只投指定内容」必须独占内容；调用点在 `DisplayManagerService.java` 行 1360，**最终值由授权类型仲裁**，防止 App 用 `OWN_CONTENT_ONLY` 把录屏变成空白。
**坑**：自定义系统服务绕过 `MediaProjection` 直连时没有这一步，必须自己保证 flag 组合。第五节代码显式写 `AUTO_MIRROR | PRESENTATION`，正是复刻 `TYPE_SCREEN_CAPTURE` 的结果。

### 2.6 源码片段 4：SF 把虚拟屏落成 DisplayDevice 与 VirtualDisplaySurface

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 3492-3558（节选）
void SurfaceFlinger::processDisplayAdded(const wp<IBinder>& displayToken,
                                         const DisplayDeviceState& state) {
    // ... 省略从 state.surface 查询宽高与像素格式
    } else {
        // Virtual displays without a surface are dormant:
        // they have external state but no internal state (i.e. a DisplayDevice).
        return;
    }
    compositionengine::DisplayCreationArgsBuilder builder;
    if (const auto& physical = state.physical) {
        builder.setId(physical->id);
    } else {
        // ... 省略 MTK_SF_HWC_VDS_SUPPORT 分支：行 3521-3536 由
        //     mDefaultUseHWCToComposeVirtualDisplay 与 isWFD 决定走 HAL 还是 GPU
        builder.setId(acquireVirtualDisplay(resolution, pixelFormat));
    }
    builder.setPixels(resolution);
    builder.setIsSecure(state.isSecure);            // 行 3541
    builder.setName(state.displayName);
    auto compositionDisplay = getCompositionEngine().createDisplay(builder.build());
    // ... 省略 createBufferQueue 得到 bqProducer 与 bqConsumer
    if (state.isVirtual()) {
        const auto displayId = VirtualDisplayId::tryCast(compositionDisplay->getId());
        auto surface = sp<VirtualDisplaySurface>::make(getHwComposer(), *displayId, state.surface,
                                                       bqProducer, bqConsumer, state.displayName);
        displaySurface = surface;
        producer = std::move(surface);
    }
```

**在干什么 / 为什么**：`VirtualDisplayAdapter.java` 行 85 / 103 通过 `SurfaceControl.createDisplay`（`SurfaceControl.java` 行 2426）注册显示；SF 从 sink 反查宽高格式、向 HAL 申请虚拟屏 id、构造 `compositionengine::Display`，最后用 `sp<VirtualDisplaySurface>::make`（行 3556）把 sink 包装成 `DisplaySurface`。虚拟屏与物理屏共用 `DisplayDevice` 抽象，差别只在输出目标（物理屏接 `FramebufferSurface`），合成策略全部复用。行 3541 的 `setIsSecure(state.isSecure)` 是 2.11 节 secure 黑化的输入。
**坑**：① `state.surface == nullptr` 直接 return，注释明写虚拟屏进入 **dormant** 态，编码器 `createInputSurface` 之前建屏就一帧都没有。② 本基线带 `MTK_SF_HWC_VDS_SUPPORT`，行 3521-3536 由 `mDefaultUseHWCToComposeVirtualDisplay`（行 521 读 `debug.sf.enable_hwc_vds`，默认 1）与 `isWFD` 决定是否走 HAL；AOSP 原生只有 `acquireVirtualDisplay` 一条路。③ 行 659-676 申请不到 HAL 虚拟屏会退 GPU，`LOG_ALWAYS_FATAL_IF` 表示 GPU id 耗尽直接 fatal。

### 2.7 源码片段 5：prepareFrame 决定这一帧走哪种输出模式

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/VirtualDisplaySurface.cpp 行 183-212（节选）
    mCompositionType = compositionType;
    if (mForceHwcCopy && mCompositionType == CompositionType::Gpu) {
        // Some hardware can do RGB->YUV conversion more efficiently in hardware
        // controlled by HWC than in hardware controlled by the video encoder.
        // ... 省略额外拷贝与格式转换的说明
        mCompositionType = CompositionType::Mixed;               // 行 193
    }
    if (mCompositionType != mDebugLastCompositionType) {
        VDS_LOGV("%s: composition type changed to %s", __func__,
                 toString(mCompositionType).c_str());
        mDebugLastCompositionType = mCompositionType;
    }
    if (mCompositionType != CompositionType::Gpu &&
        (mOutputFormat != mDefaultOutputFormat || mOutputUsage != GRALLOC_USAGE_HW_COMPOSER)) {
        // ... 省略从 GPU-only 切到 MIXED 或 HWC 时的格式复位说明
        mOutputFormat = mDefaultOutputFormat;
        mOutputUsage = GRALLOC_USAGE_HW_COMPOSER;
        refreshOutputBuffer();
    }
    return NO_ERROR;
}
```

**在干什么 / 为什么**：`prepareFrame(CompositionType)`（声明在 `VirtualDisplaySurface.h` 行 93）存下合成类型；`mForceHwcCopy` 为真且本帧原本纯 GPU 时**强制改写成 Mixed**（行 184-193）；从 GPU-only 切到 MIXED / HWC 时复位格式与 usage 并 `refreshOutputBuffer()`（行 202-211）。`mForceHwcCopy` 在 `VirtualDisplaySurface.cpp` 行 94 由 `SurfaceFlinger::useHwcForRgbToYuv` 初始化，后者在 `SurfaceFlinger.cpp` 行 405 来自 `force_hwc_copy_for_virtual_displays(false)`，**默认关闭**。注释讲清取舍：让 HWC 多做一次拷贝可把 RGB 到 YUV 转换放在 HWC 而非编码器；消费者若能廉价吃 RGB，这次拷贝就是纯浪费。
**坑**：切模式会重新 dequeue 输出 buffer，切换那一帧必然多一次开销；录屏刚开始一两帧抖动多半来自这里，不是编码器。

### 2.8 三种输出模式：核实结论与「为什么 MIXED 是默认」

用户点名要核实的 `OutputRank`，真实 grep 结果：

| 核实命令 | 结果 |
|---|---|
| `grep -n 'OutputRank' VirtualDisplaySurface.h` | 无输出 |
| `grep -rn 'OutputRank' frameworks/native/services/surfaceflinger/` | 无输出 |
| `grep -rn 'setDisplaySurface\|setOutputBuffer' surfaceflinger/` | 命中 `DisplayDevice.cpp` 行 80、`VirtualDisplaySurface.cpp` 行 258 与 779、`HWComposer.h` 行 172、`RenderSurfaceCreationArgs.h` 行 71 |

**结论：本基线 Android 13 / TP1A 已不存在 `OutputRank` 枚举，`SurfaceFlinger.cpp` 内也不存在 `setDisplaySurface` / `setOutputBuffer`。** 按 _SPEC 铁律标注「本版本已不存在 / 已迁移到」：三模式语义在 `VirtualDisplaySurface.h` 行 53-80 注释（行 54 明写 *"GPU-only, HWC-only, and MIXED composition"*，行 57 / 65 / 71 展开三种）；运行时表达是 `CompositionEngine/include/compositionengine/DisplaySurface.h` 行 52 的 `enum class CompositionType : uint8_t { Unknown = 0, Gpu = 0b1, Hwc = 0b10, Mixed = Gpu | Hwc }`；缓冲来源是 `VirtualDisplaySurface.h` 行 104 的 `enum Source { SOURCE_SINK = 0, SOURCE_SCRATCH = 1 }` 与行 148 的 `fbSourceForCompositionType`，实现在 `VirtualDisplaySurface.cpp` 行 799：`type == CompositionType::Mixed ? SOURCE_SCRATCH : SOURCE_SINK`。

| 模式 | GPU 写到哪 | HWC 写到哪 | scratch | 典型触发 |
|---|---|---|---|---|
| Gpu | sink buffer | 不写 | 否 | 层太多、旋转、有 secure 层、HAL 虚拟屏不可用 |
| Hwc | 不写 | sink buffer | 否 | 全部层可被 HWC overlay 合成 |
| Mixed | scratch buffer | sink buffer | 是 | 一部分 GPU 层 + 一部分 HWC 层 |

**MIXED 是默认选择的三条理由**：① `Mixed = Gpu | Hwc = 0b11`，一帧里同时有 Client 合成层与 HWC 层就是 Mixed，是「两者叠加」而非「选出来的第三种」；② `VirtualDisplaySurface.h` 行 71-80 说明部分 HWC 不能对同一 buffer 边读边写，MIXED 必须用内部 BufferQueue 的 scratch 当 FB target，另从 sink dequeue 一个当 HWC output，这是**正确性要求**；③ 真实路径按 Mixed 走——`VirtualDisplaySurface.cpp` 行 258 `mHwc.setOutputBuffer(*halDisplayId, mOutputFence, outBuffer)`，行 779 在 GPU-only 帧先以 `Fence::NO_FENCE` 预置输出 buffer，行 292-310 只在 `CompositionType::Mixed` 时释放 scratch slot 并 queue sink buffer；行 184-193 还会在 `mForceHwcCopy` 为真时把纯 Gpu 帧强制改成 Mixed。

```mermaid
stateDiagram-v2
    [*] --> Gpu
    Gpu --> Mixed: 出现 HWC 可合成层
    Mixed --> Hwc: GPU 层全部消失
    Mixed --> Sink: onFrameCommitted 后 queueBuffer
    Sink --> [*]: VirtualDisplay 释放
```

**代价**：MIXED 多一个内部 BufferQueue 与一次 scratch → output 拷贝。1080p RGBA8888 单帧约 8.3MB，30fps 下仅这次拷贝就约 250MB/s 额外 DDR 流量，双路再翻倍——这是 A8 必须量化的原因。

### 2.9 互斥关系落到 DisplayDeviceInfo 后的真实差异

`VirtualDisplayAdapter.java` 行 418-421：有 `AUTO_MIRROR` 时清 `FLAG_NEVER_BLANK`（随主屏亮灭），无 `AUTO_MIRROR` 时加 `FLAG_OWN_CONTENT_ONLY`（只显示自己发起的内容，录不到主屏），有 `VIRTUAL_DISPLAY_FLAG_SECURE` 时加 `FLAG_SECURE`（行 427-429）。`DisplayManagerService.java` 行 2312-2325 的 `configureDisplayLocked` 用 `FLAG_OWN_CONTENT_ONLY` 决定是否做 DM 侧镜像：`!ownContent && !device.isWindowManagerMirroringLocked()` 时，虚拟屏自己没有内容就取 `device.getDisplayIdToMirrorLocked()` 指定的 `LogicalDisplay`，取不到回退 `Display.DEFAULT_DISPLAY`（行 2324-2325）；`VirtualDisplayAdapter.java` 行 261-262 把 `getDisplayIdToMirror()` 与 `isWindowManagerMirroring()` 存进 device。

**所以「录副屏」的正确姿势**：用 `VirtualDisplayConfig.Builder#setDisplayIdToMirror(int)`（`VirtualDisplayConfig.java` 行 462）指定源 displayId，配 `setWindowManagerMirroring(false)`（行 474）走 DM 侧镜像；或走 `MediaProjection` 由 WMS `ContentRecordingSession` 指定。仅靠 `AUTO_MIRROR` 永远只镜像默认显示，这是旧文「只录到主屏」的源码级根因。

### 2.10 「先合成再镜像」vs「直接复制 framebuffer」

`ContentRecorder.java` 行 248 的 `mRecordedSurface = SurfaceControl.mirrorSurface(mRecordedWindowContainer.getSurfaceControl())`（API 在 `SurfaceControl.java` 行 2696）创建的是**图层树的镜像**而非像素拷贝；行 258 reparent 到虚拟屏 `DisplayContent`，行 266 `updateMirroredSurface` 按目标尺寸设置 scale 与 windowCrop。SF 于是对镜像层**再跑一次完整合成**。

| 维度 | 先合成再镜像（AOSP） | 直接复制 framebuffer |
|---|---|---|
| 数据来源 | 图层树 + 变换 + z-order | 主屏合成后的最终像素 |
| 分辨率 | 可独立于主屏 | 被主屏分辨率锁死 |
| 内容过滤 | 可按 DisplayContent / Task / 层裁剪 | 全有或全无 |
| secure 排除 | 逐层判定并单独黑化 | 像素里已含敏感内容，无法剔除 |
| 代价 | 第二次完整合成 + scratch 拷贝 | 一次大块拷贝，但丢失全部元数据 |
| 多屏 | 指定源 displayId 即可 | 只能抓当前 framebuffer 对应的屏 |

**结论**：AOSP 保留图层元数据是为了内容过滤、secure 排除、独立分辨率与旋转；代价是主屏与虚拟屏各跑一次合成，负载按显示数线性增长。`demos/02` 的「mirror 不是零成本」即指此事。

### 2.11 FLAG_SECURE 层在录屏时如何被排除（只讲录屏侧）

与 `demos/09` 的截屏侧对照，差异极大：**截屏整单拒绝，录屏逐层画黑**。录屏 VirtualDisplay 的 `state.isSecure` 为 false（`SurfaceFlinger.cpp` 行 3541）：

| 层 | 位置 | 判据 | 结果 |
|---|---|---|---|
| 合成分流 | `OutputLayer.cpp` 行 309-312 | `isSecure && !outputState.isSecure` | `forceClientComposition = true`，不下发 HWC overlay |
| 内容替换 | `BufferLayer.cpp` 行 180-181 | `(isSecure() \|\| isProtected()) && !targetSettings.isSecure` | `blackOutLayer = true` |
| 画黑 | `BufferLayer.cpp` 行 188 → `Layer.cpp` 行 691-700 | `prepareClearClientComposition(layer, true)` | `buffer = nullptr`、`solidColor = black`、`alpha = 1.0f` |
| 受保护 buffer | `Output.cpp` 行 1255 / 1263 / 1275 | 输出非 secure | 不切受保护上下文，物理上采不到样 |

截屏侧（`SurfaceFlinger.cpp` 行 7937 的 `renderScreenImpl`）则在行 7956-7957 先收集 `capturedSecureLayers`，行 7965-7967 为真且无 `canCaptureBlackoutContent` 权限时直接 `PERMISSION_DENIED`，**渲染前就返回**。**为什么两套机制**：截屏是一次性请求，拒绝零成本；录屏是持续流，不能因一个 secure 窗口断流，所以逐层画黑、其余层照常编码。

**安全红线**：给 VirtualDisplay 加 `VIRTUAL_DISPLAY_FLAG_SECURE`（`DisplayManagerService.java` 行 1374 限 `SYSTEM_UID`）会让 `outputState.isSecure` 变真，黑化条件失效，secure 内容直接进录像。产品绝不能以「想录全」为由打开它。

### 2.12 车机多路录屏：HWC 带宽与 GPU 压力

三个硬数字：① HAL 虚拟屏数量由 `HWComposer.cpp` 行 184-185 决定，通常 1-2 个，`SurfaceFlinger.cpp` 行 659-676 耗尽即退 GPU；② N 路录屏 + 主屏 = N+1 次合成，主屏 1080p60 + 两路 1080p30 约 `1920*1080*(60+30+30)` ≈ 2.49 亿像素/秒的合成输入；③ 每路 1080p30 的 MIXED scratch 拷贝约 8.3MB × 30 ≈ 250MB/s，两路 500MB/s，叠加编码器读写与主屏扫描极易顶到 DDR 瓶颈。

| 场景 | HAL 虚拟屏 | 合成方式 | 相对单路 | 现象 |
|---|---|---|---|---|
| 单路主屏 | 1 | HWC 或 MIXED | 1.0 倍 | 流畅 |
| 双路 主屏 + 副屏 | 2 | 均 HWC | 约 1.8 倍 | 可接受 |
| 三路 含诊断推流 | 2 用尽 + 1 退 GPU | 第三路纯 GPU | 约 3.0 倍以上 | 第三路时延暴涨、发热 |

**调优依据（均已核实）**：`SurfaceFlinger.cpp` 行 521 的 `debug.sf.enable_hwc_vds`、行 520-523 的 `vendor.debug.sf.ovl_only_for_wifi_display`、行 917 的 `mDefaultUseHWCToComposeVirtualDisplay` 分支、行 6981 的 `mForceWhichHWToComposeVirtualDisplay` 运行时开关、行 405 的 `force_hwc_copy_for_virtual_displays`；行 3520 的 `specificKindDisplay` 可按显示名把 WFD 单独路由到 HWC。**策略**：长驻 DVR 主屏路优先占 HAL，诊断路降分辨率 / 帧率或分时复用，避免第三路静默退 GPU。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 把屏幕内容送进任意 sink | `SurfaceFlinger.cpp` 行 3556 | 编码器 / ImageReader / 物理口 |
| 指定被镜像的显示 | `VirtualDisplayConfig.java` 行 462 | 副屏录屏官方入口 |
| 逐层排除 secure 内容 | `BufferLayer.cpp` 行 180-188、`OutputLayer.cpp` 行 309-312 | 黑块而非断流 |
| 三种输出模式自动选择 | `DisplaySurface.h` 行 52、`VirtualDisplaySurface.cpp` 行 174 | 按帧决定 |

### 3.2 做不到，以及为什么

| 做不到 | 原因 | 依据 |
|---|---|---|
| 零成本镜像 | 第二次完整合成，不是复制像素 | `ContentRecorder.java` 行 248 |
| 默认录副屏 | `AUTO_MIRROR` 只镜像默认显示 | `DisplayManagerService.java` 行 2324-2325 |
| 无限开虚拟屏 | HAL 数量有限，超出退 GPU | `HWComposer.cpp` 行 184、`SurfaceFlinger.cpp` 行 659-676 |
| 录到 secure 内容 | 非 secure 输出上被替换成黑 solidColor | `BufferLayer.cpp` 行 188 |
| 阻止他人再镜像一次 | 有 `CAPTURE_VIDEO_OUTPUT` 即可再建一路 | `DisplayManagerService.java` 行 1366-1372 |

**为什么边界在这里**：SF 的职责是「对每个 Output 合成完并把结果交给该 Output 的 DisplaySurface」。内容选择归 DMS / WMS（layerStack 与镜像树），内容消费归调用方（sink）。任何试图在 SF 里「直接把主屏 buffer 转给编码器」的方案，都会同时丢掉独立分辨率、内容过滤与 secure 排除——2.10 的表就是这么来的。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：谁来建立镜像

| 方案 | 实现方式 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. MediaProjection 授权 | `MediaProjection.createVirtualDisplay` + `setWindowManagerMirroring(true)` | 官方链路，支持单 Task 录制，权限完整 | 需授权弹窗，WMS 会话异步，返回可能为 null | 手机系统录屏、远程协助 |
| B. 系统服务直连 | `DisplayManager.createVirtualDisplay` + `AUTO_MIRROR` + `setDisplayIdToMirror` | 无弹窗、可开机自启、可指定副屏 | 需 platform 签名与 `CAPTURE_VIDEO_OUTPUT`，不经过 type 仲裁 | 车机 DVR、产线诊断 |
| C. SF 侧直接转发 | 改 `SurfaceFlinger.cpp` 把主屏 output buffer 转发 | 少一次合成 | 破坏分层、无内容过滤、secure 全泄露、跨版本脆弱 | 不推荐 |

### 4.2 方案对比二：多路并发的资源分配

| 策略 | 做法 | 第三路表现 | 风险 | 适用 |
|---|---|---|---|---|
| A. 各自独立 VirtualDisplay | 3 路各建各的 | 静默退 GPU，时延暴涨 | DDR 与 GPU 双压 | 不推荐 |
| B. 两路占 HWC + 第三路降规格 | 主屏 / 副屏走 HAL，诊断路 480p15 | 可控 | 需产品接受画质降级 | 车机量产 |
| C. 单 VirtualDisplay 分时切换源 | 按事件切 `setDisplayIdToMirror` | 无第三路 | 切换丢帧，留证不完整 | 诊断辅助 |

**选定：B 为主 + A 为单路基线**；镜像建立方式选 **B 系统服务直连**，因为车机没有用户授权交互，且需要明确指定副屏 displayId。

### 4.3 选定架构

```mermaid
graph TD
    PROP[属性开关 persist.sys.sf.demo.cast] --> CTRL[ScreenCastController]
    CTRL --> S1[主屏 CastSession]
    CTRL --> S2[副屏 CastSession]
    S1 --> VD1[VirtualDisplay 主屏镜像]
    S2 --> VD2[VirtualDisplay 副屏镜像]
    VD1 --> VDS1[VirtualDisplaySurface 一]
    VD2 --> VDS2[VirtualDisplaySurface 二]
    VDS1 --> ENC1[编码器一]
    VDS2 --> ENC2[编码器二]
    ENC1 --> MUX[MediaMuxer 或 RTP 推流]
    ENC2 --> MUX
    CTRL --> AUD[SF 观测补丁 合成类型与虚拟屏数量]
```

核心思想：**一路录屏一个 CastSession，Session 之间不共享编码器与 sink；差异全部收敛到创建参数，SF 侧只加观测不改策略。**

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| DisplayManagerService | 不动，仅调用 | flag 组合错误录不到内容 | 复刻 `AUTO_MIRROR \| PRESENTATION` |
| WMS | 不动，走 DM 侧镜像 | 误设 mirroring 为 true 却无 windowContext | 直连路径显式设 false |
| SurfaceFlinger | 仅加观测补丁 | 误改 `mCompositionType` 导致黑屏 | 属性默认关闭，补丁只读 |
| HWC / HAL | 依赖虚拟屏数量 | 第三路退 GPU | 4.2 策略 B 限路数与规格 |
| 安全 | 新增一条可抓屏通路 | 第三方仿冒调用 | platform 签名 + 校验 calling uid |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.sf.demo.cast` | `0` | 总开关，为 0 时所有入口直接 return |
| `persist.sys.sf.demo.cast.width` / `height` | `1280` / `720` | 录屏分辨率 |
| `persist.sys.sf.demo.cast.source` | `0` | 主路镜像源 displayId，`0` 为 `Display.DEFAULT_DISPLAY` |
| `persist.sys.sf.demo.cast.dual` | `0` | 是否起第二路 |
| `persist.sys.sf.demo.cast.source2` | `-1` | 副路镜像源 displayId，小于 0 则不起 |
| `persist.sys.sf.demo.cast.trace` | `0` | SF 侧合成类型与虚拟屏数量观测 |

统一 `persist.sys.sf.demo.` 前缀便于 `getprop | grep sf.demo` 核查残留。**没有 `cast_secure` 开关**：按 2.11 节红线，虚拟屏永远不带 `VIRTUAL_DISPLAY_FLAG_SECURE`。

### 5.2 Java 可编译类：ScreenCastController（含内部类 CastSession）

单文件、单 public 类 + 静态内部类；`platform_apis: true` 才能调 `DisplayManager.createVirtualDisplay` 的 `VirtualDisplayConfig` 重载（`DisplayManager.java` 行 965，标 `@hide`）。关键在 Builder：显式 `setDisplayIdToMirror(sourceDisplayId)` 指定源显示，`setWindowManagerMirroring(false)` 走 `DisplayManagerService.java` 行 2319 的 DM 侧镜像，绕开 WMS 会话对 windowContext 的依赖；flags 复刻 `TYPE_SCREEN_CAPTURE`，**不带** `OWN_CONTENT_ONLY`、**不带** `SECURE`。

```java
// 文件：packages/apps/CastDemo/src/com/demo/cast/ScreenCastController.java
package com.demo.cast;
import android.content.Context;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.hardware.display.VirtualDisplayConfig;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.media.MediaMuxer;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemProperties;
import android.util.Log;
import android.view.Display;
import android.view.Surface;
import java.io.IOException;
import java.nio.ByteBuffer;

/** 厂商定制：系统级录屏。仅当 persist.sys.sf.demo.cast=1 生效。 */
public final class ScreenCastController {
    private static final String TAG = "ScreenCast";
    private final DisplayManager mDm;
    private CastSession mMain, mSecond;

    public ScreenCastController(Context ctx) { mDm = ctx.getSystemService(DisplayManager.class); }

    public int start() {
        if (!SystemProperties.getBoolean("persist.sys.sf.demo.cast", false)) return 0;
        int src = SystemProperties.getInt("persist.sys.sf.demo.cast.source", Display.DEFAULT_DISPLAY);
        mMain = new CastSession(mDm, src, "cast_main");
        if (!mMain.start()) { mMain = null; return 0; }
        int n = 1;
        if (SystemProperties.getBoolean("persist.sys.sf.demo.cast.dual", false)) {
            int src2 = SystemProperties.getInt("persist.sys.sf.demo.cast.source2", -1);
            if (src2 >= 0) {
                mSecond = new CastSession(mDm, src2, "cast_second");
                if (mSecond.start()) n++; else mSecond = null;
            }
        }
        return n;
    }

    public void stop() {
        if (mSecond != null) { mSecond.stop(); mSecond = null; }
        if (mMain != null) { mMain.stop(); mMain = null; }
    }

    static final class CastSession {
        private static final String MIME = MediaFormat.MIMETYPE_VIDEO_AVC;
        private final DisplayManager mDm;
        private final int mSource, mWidth, mHeight, mFps, mBitrate;
        private final String mName;
        private MediaCodec mEncoder; private MediaMuxer mMuxer;
        private Surface mInputSurface; private VirtualDisplay mVirtualDisplay;
        private HandlerThread mDrainThread;
        private volatile boolean mRunning;
        private boolean mMuxerStarted;
        private int mTrack = -1;

        CastSession(DisplayManager dm, int source, String name) {
            mDm = dm; mSource = source; mName = name;
            mWidth = SystemProperties.getInt("persist.sys.sf.demo.cast.width", 1280);
            mHeight = SystemProperties.getInt("persist.sys.sf.demo.cast.height", 720);
            mFps = SystemProperties.getInt("persist.sys.sf.demo.cast.fps", 30);
            mBitrate = SystemProperties.getInt("persist.sys.sf.demo.cast.bitrate", 4_000_000);
        }

        boolean start() {
            try {
                MediaFormat fmt = MediaFormat.createVideoFormat(MIME, mWidth, mHeight);
                fmt.setInteger(MediaFormat.KEY_COLOR_FORMAT,
                        MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
                fmt.setInteger(MediaFormat.KEY_BIT_RATE, mBitrate);
                fmt.setInteger(MediaFormat.KEY_FRAME_RATE, mFps);
                fmt.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
                mEncoder = MediaCodec.createEncoderByType(MIME);
                mEncoder.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
                mInputSurface = mEncoder.createInputSurface();
                mEncoder.start();
                mMuxer = new MediaMuxer("/data/local/tmp/" + mName + ".mp4",
                        MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
                // 复刻 TYPE_SCREEN_CAPTURE：AUTO_MIRROR + PRESENTATION，不叠加 OWN_CONTENT_ONLY
                int flags = DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR
                        | DisplayManager.VIRTUAL_DISPLAY_FLAG_PRESENTATION;
                VirtualDisplayConfig config = new VirtualDisplayConfig.Builder(
                        mName, mWidth, mHeight, 160)
                        .setSurface(mInputSurface).setFlags(flags)
                        .setDisplayIdToMirror(mSource)
                        .setWindowManagerMirroring(false).build();
                // projection 为 null：由系统签名与 CAPTURE_VIDEO_OUTPUT 通过 DMS 行 1366 校验
                mVirtualDisplay = mDm.createVirtualDisplay(null, config, null, null, null);
                if (mVirtualDisplay == null) { stop(); return false; }
                mRunning = true;
                mDrainThread = new HandlerThread("drain_" + mName);
                mDrainThread.start();
                new Handler(mDrainThread.getLooper()).post(this::drainLoop);
                Log.i(TAG, mName + " displayId=" + mVirtualDisplay.getDisplay().getDisplayId());
                return true;
            } catch (IOException | RuntimeException e) {
                Log.e(TAG, mName + " start failed", e); stop(); return false;
            }
        }

        private void drainLoop() {
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            while (mRunning) {
                int idx = mEncoder.dequeueOutputBuffer(info, 10_000L);
                if (idx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED && !mMuxerStarted) {
                    mTrack = mMuxer.addTrack(mEncoder.getOutputFormat());
                    mMuxer.start(); mMuxerStarted = true;
                } else if (idx >= 0) {
                    ByteBuffer data = mEncoder.getOutputBuffer(idx);
                    if (data != null && mMuxerStarted
                            && (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) == 0) {
                        mMuxer.writeSampleData(mTrack, data, info);
                    }
                    mEncoder.releaseOutputBuffer(idx, false);
                    if ((info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0) break;
                }
            }
        }

        void stop() {
            mRunning = false;
            // 先停生产端，避免 SF 往已关闭的 sink 写（demos/02 的释放顺序坑）
            if (mVirtualDisplay != null) { mVirtualDisplay.release(); mVirtualDisplay = null; }
            if (mEncoder != null) {
                try { mEncoder.signalEndOfInputStream(); mEncoder.stop(); }
                catch (RuntimeException ignored) { }
                mEncoder.release(); mEncoder = null;
            }
            if (mInputSurface != null) { mInputSurface.release(); mInputSurface = null; }
            if (mMuxer != null) {
                if (mMuxerStarted) { try { mMuxer.stop(); } catch (RuntimeException ignored) { } }
                mMuxer.release(); mMuxer = null;
            }
            if (mDrainThread != null) { mDrainThread.quitSafely(); mDrainThread = null; }
        }
    }
}
```

逐段说明：① 属性关时 `start()` 直接 return 0，连对象都不建；② `COLOR_FormatSurface` 保证 `createInputSurface` 可用，`createVirtualDisplay` 返回 null 走清理分支，正面处理 `MediaProjection.java` 行 192 的异步失败；③ muxer 必须在 `INFO_OUTPUT_FORMAT_CHANGED` 后 `addTrack` + `start`，否则 `writeSampleData` 抛 `IllegalStateException`；④ 停止顺序 VirtualDisplay → encoder → inputSurface → muxer，反过来会让 SF 往已释放的 BufferQueue queueBuffer，表现为黑屏残影甚至 SF 重启。

### 5.3 C++ 观测补丁一：虚拟屏创建计数

```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
@@ SurfaceFlinger::processDisplayAdded
     builder.setPixels(resolution);
     builder.setIsSecure(state.isSecure);
     builder.setName(state.displayName);
+    // 厂商定制：虚拟屏创建观测（persist.sys.sf.demo.cast_trace 控制）
+    if (!state.physical &&
+            base::GetBoolProperty("persist.sys.sf.demo.cast_trace", false)) {
+        ALOGD("[Cast] virtual display added name=%s size=%dx%d secure=%d",
+              state.displayName.c_str(), resolution.width, resolution.height,
+              state.isSecure ? 1 : 0);
+        ATRACE_INT("SF.CastVirtualDisplays", static_cast<int32_t>(mDisplays.size()));
+    }
     auto compositionDisplay = getCompositionEngine().createDisplay(builder.build());
```

`SurfaceFlinger.cpp` 行 28 已包含 `<android-base/properties.h>`，`ATRACE_INT` 与 `ALOGD` 本文件已使用，无需新增头文件。补丁只读，属性关时零开销。

### 5.4 C++ 观测补丁二：逐帧合成类型

```diff
--- a/frameworks/native/services/surfaceflinger/DisplayHardware/VirtualDisplaySurface.cpp
+++ b/frameworks/native/services/surfaceflinger/DisplayHardware/VirtualDisplaySurface.cpp
@@ VirtualDisplaySurface::prepareFrame
     mCompositionType = compositionType;
     if (mForceHwcCopy && mCompositionType == CompositionType::Gpu) {
         mCompositionType = CompositionType::Mixed;
     }
+    // 厂商定制：把 Gpu / Hwc / Mixed 打到 trace，用于 A4 与 A7 口径
+    if (base::GetBoolProperty("persist.sys.sf.demo.cast_trace", false)) {
+        ATRACE_INT("SF.CastCompositionType", static_cast<int32_t>(mCompositionType));
+        ALOGD("[Cast] %s compositionType=%s forceHwcCopy=%d",
+              mDisplayName.c_str(), toString(mCompositionType).c_str(),
+              mForceHwcCopy ? 1 : 0);
+    }
     if (mCompositionType != mDebugLastCompositionType) {
```

若报 `GetBoolProperty` 未声明，补 `#include <android-base/properties.h>`；`toString(CompositionType)` 是 `VirtualDisplaySurface.cpp` 行 802 已有函数。`Gpu = 1`、`Hwc = 2`、`Mixed = 3`（`DisplaySurface.h` 行 52），trace 里看到 3 即说明走了 scratch 拷贝。

### 5.5 Android.bp 与 Manifest

```bp
android_app {
    name: "CastDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    manifest: "AndroidManifest.xml",
}
```

```xml
<uses-permission android:name="android.permission.CAPTURE_VIDEO_OUTPUT" />
<uses-permission android:name="android.permission.CAPTURE_SECURE_VIDEO_OUTPUT" />
```

`platform_apis: true` 是硬要求：`setDisplayIdToMirror` 与 `createVirtualDisplay` 的 config 重载都带 `@hide`。`privileged: true` + platform 签名才能让 `CAPTURE_VIDEO_OUTPUT` 生效；否则非 `SYSTEM_UID` 调用会被 `DisplayManagerService.java` 行 1366-1372 抛 `SecurityException`。

---

## 六、集成与编译

```bash
source build/envsetup.sh
lunch aosp-userdebug
mmma packages/apps/CastDemo -j16          # 只改 Java 侧
m libsurfaceflinger -j16                  # 只改 SF 侧 C++ 补丁
m -j24                                    # 推荐整包，避免产物版本错配
adb root && adb remount
adb push out/target/product/aosp/system/priv-app/CastDemo/CastDemo.apk \
         /system/priv-app/CastDemo/CastDemo.apk
adb push out/target/product/aosp/system/bin/surfaceflinger /system/bin/
adb reboot
adb shell setprop persist.sys.sf.demo.cast 1
adb shell setprop persist.sys.sf.demo.cast.trace 1
adb shell setprop persist.sys.sf.demo.cast.dual 1
adb shell setprop persist.sys.sf.demo.cast.source2 2
```

新增 Java 在独立 app 内随 app 编译，不改 `services.jar`；C++ 改动随 `libsurfaceflinger`。**SELinux**：`persist.sys.sf.demo.*` 是新增属性，`user` 版 enforcing 下需给 `system_server` 与 `surfaceflinger` 加 `set_prop`，否则 `setprop` 静默失败。


---

## 七、验证方法

### 7.1 基础链路与预期

```bash
adb shell dumpsys display | grep -A12 cast_main
adb shell dumpsys SurfaceFlinger --displays | grep -i virtual
adb logcat -s SurfaceFlinger | grep "\[Cast\]"
adb pull /data/local/tmp/cast_main.mp4
```

预期：`DisplayDeviceInfo` 中无 `FLAG_OWN_CONTENT_ONLY`；`--displays` 列出虚拟屏且 layerStack 与源显示一致；`[Cast]` 日志顺序为 added → compositionType；mp4 用 `ffprobe` 能读到 H264 流与 30fps 时间基。

### 7.2 帧率与二次合成开销

```bash
adb shell dumpsys SurfaceFlinger --latency "cast_main"
adb shell dumpsys SurfaceFlinger --timestats -dump
adb shell atrace -t 10 -b 8192 gfx sched freq -o /data/local/tmp/cast.trace
```

口径：`录屏帧率 = 60s 内 MediaMuxer 样本数 / 60`；`A4 = atrace 中 RenderEngine 段 P50 差值`；`A3 = present2present 中 > 25ms 桶计数 / 总帧数`。`--timestats` 后必须跟 `-dump`。预期：单路 A4 < 2.0ms，双路 A3 增量 < 1%；`SF.CastCompositionType` 稳定在 2 或 3，长时间为 1 说明该路已退 GPU。

### 7.3 secure 排除与生命周期

```bash
adb shell screenrecord --time-limit 10 /sdcard/native.mp4
ffmpeg -i cast_main.mp4 -vf crop=600:400:100:100 -r 1 frame_%03d.png
adb shell dumpsys SurfaceFlinger --displays | grep -i secure
for i in $(seq 1 1000); do adb shell setprop persist.sys.sf.demo.cast 0; \
  adb shell setprop persist.sys.sf.demo.cast 1; done
adb shell dumpsys SurfaceFlinger --list | grep -ci cast
```

预期：打开带 `FLAG_SECURE` 的界面后，录像中该窗口区域纯黑（2.11 节 `BufferLayer.cpp` 行 188）、其余正常；虚拟屏 secure 字段为 false；1000 次启停后图层计数不增长；关属性后 `dumpsys display` 无 `cast_*` 虚拟屏、`[Cast]` 无新增日志。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 录像全黑 | sink 未就绪，虚拟屏 dormant | `dumpsys display` 看有无 DisplayDevice | 先 `createInputSurface` 再建屏 |
| 只录到主屏 | `AUTO_MIRROR` 只镜像默认显示 | 比对 layerStack | `setDisplayIdToMirror` 指定副屏 displayId |
| 内容无限套娃 | 虚拟屏自身被当成镜像源 | `--displays` 看 layerStack 是否指向自己 | `setWindowManagerMirroring(false)` 走 DM 侧镜像 |
| secure 窗口出现在录像里 | 给虚拟屏加了 SECURE flag | `--displays` 看 secure 字段 | 移除该 flag，非 secure 输出才会黑化 |
| 第三路突然卡顿 | HAL 虚拟屏耗尽退 GPU | `logcat` 搜 `Falling back to GPU virtual display` | 限路数、降第三路规格 |
| `SecurityException` | 非 `SYSTEM_UID` 且无权限 | `logcat` 看 requires 文案 | 声明权限 + platform 签名 + `privileged: true` |
| 返回 null | WMS 与 DM 异步，会话先失败 | `logcat` 看 `WM_DEBUG_CONTENT_RECORDING` | 按 `MediaProjection.java` 行 192 处理 null |
| 停止后黑屏残留 | 释放顺序反了 | `--list` 看虚拟屏是否仍可见 | 严格 VirtualDisplay → encoder → surface → muxer |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 隐私泄露 | 高 | 新增可抓屏通路，配错 secure 会录到敏感内容 | 永不带 SECURE flag；A5 逐帧验收；校验 uid |
| 主屏卡顿 | 高 | 第二次完整合成 + MIXED 拷贝 | A3 / A4 卡口；限路数与规格 |
| HAL 虚拟屏耗尽 | 中 | 多路时静默退 GPU | A7 计数进 CI；日志告警 |
| 与 WMS 会话冲突 | 中 | 两个镜像入口同时生效 | 直连路径显式 `setWindowManagerMirroring(false)` |
| 属性被永久打开 | 中 | `persist` 跨重启保留 | 回退脚本显式置 0；代码加超时自动 stop |

```bash
adb shell setprop persist.sys.sf.demo.cast 0
adb shell setprop persist.sys.sf.demo.cast.dual 0
adb shell setprop persist.sys.sf.demo.cast.trace 0
adb push <原版>/surfaceflinger /system/bin/
adb reboot
```

两个硬要求：**所有定制点被属性包住，属性为 0 时代码路径与原生一致（连日志都不打）**；C++ 补丁只做观测，`mCompositionType` 等合成决策变量一律不写。

---

## 十、延伸问答

### Q1. `AUTO_MIRROR` 与 `OWN_CONTENT_ONLY` 到底互斥在哪一层？


**答案**：

- API 契约层：`DisplayManager.java` 行 246 与 266 双向声明互斥，规定「两者都给时 own-content 生效」；常量为 `1 << 4`（行 288）与 `1 << 3`（行 258）。
- 系统服务层：`DisplayManagerService.java` 行 1338-1339 先由 `PUBLIC` 补 `AUTO_MIRROR`，行 1347-1348 再由 `OWN_CONTENT_ONLY` 清掉，行 1350-1351 顺带清 `OWN_DISPLAY_GROUP`；授权层由 `MediaProjectionManagerService.java` 行 467-487 按三种 type 反向改写，调用点在行 1360，**最终值由授权类型说了算**。
- 设备层：`VirtualDisplayAdapter.java` 行 418-421 翻译成 `FLAG_NEVER_BLANK` 或 `FLAG_OWN_CONTENT_ONLY`，`DisplayManagerService.java` 行 2312 据此决定是否镜像。

**加分项**：`PUBLIC | OWN_CONTENT_ONLY` 是合法组合，最终是 own-content 的公共屏；误以为 `PUBLIC` 一定镜像，实测会录到空白。

### Q2. 三种输出模式的源码依据是什么？为什么 MIXED 是默认？


**答案**：

- 本基线（Android 13 / TP1A）**不存在** `OutputRank` 枚举，`SurfaceFlinger.cpp` 内也不存在 `setDisplaySurface` / `setOutputBuffer`；已迁移到 `DisplaySurface.h` 行 52 的 `CompositionType` 位组合与 `VirtualDisplaySurface.cpp` 行 174 的 `prepareFrame` 分派（2.8 节核实记录）。按 _SPEC 铁律标注「本版本已不存在 / 已迁移」，不得沿用旧文。
- 三模式语义在 `VirtualDisplaySurface.h` 行 53-80 注释；`Mixed = Gpu | Hwc = 0b11`，一帧里同时有 GPU 层与 HWC 层就是 Mixed。
- MIXED 默认三条理由：位运算的自然结果；行 71-80 说明部分 HWC 不能边读边写同一 buffer，必须用 `SOURCE_SCRATCH`（行 104 / 148，实现 `VirtualDisplaySurface.cpp` 行 799）；`mForceHwcCopy` 为真时行 184-193 把纯 Gpu 帧强制改成 Mixed 以换 HWC 做 RGB 到 YUV 转换，该开关默认关闭（`SurfaceFlinger.cpp` 行 405）。

**加分项**：`setOutputBuffer` 真实位置是 `VirtualDisplaySurface.cpp` 行 258 与 779、声明在 `HWComposer.h` 行 172；`setDisplaySurface` 是 `RenderSurfaceCreationArgs.h` 行 71 的 builder 与 `DisplayDevice.cpp` 行 80 的调用。把这条纠正讲出来，比背旧枚举更有说服力。

### Q3. 为什么截屏遇 secure 报错，录屏遇 secure 却是黑块？


**答案**：

- 截屏走 `SurfaceFlinger.cpp` 行 7937 的 `renderScreenImpl`，行 7956-7957 先收集 `capturedSecureLayers`，行 7965-7967 为真且无 `canCaptureBlackoutContent` 权限时直接 `PERMISSION_DENIED`，**渲染前就返回**。
- 录屏走合成路径：虚拟屏 `isSecure=false`（行 3541），`OutputLayer.cpp` 行 309-312 让 secure 层强制 Client 合成，`BufferLayer.cpp` 行 180-181 判定 `blackOutLayer`，行 188 调 `prepareClearClientComposition(layer, true)`，最终 `Layer.cpp` 行 691-700 用 `solidColor = black`、`alpha = 1.0f` 替换 buffer。
- 语义差异：截屏是一次性请求，拒绝零成本；录屏是持续流，不能因一个窗口断流，所以逐层画黑、其余层照常编码。

**加分项**：`demos/09` 里 `Layer.cpp` 行 2500-2503 的 "blacked out on a display" 注释说的正是这个场景；给虚拟屏加 `VIRTUAL_DISPLAY_FLAG_SECURE` 会让黑化条件失效，是必须堵死的产品红线。

### Q4. 车机三路录屏为什么第三路开始卡？怎么量化与缓解？


**答案**：

- `HWComposer.cpp` 行 184-185 的 `getMaxVirtualDisplayCount()` 由 HAL 决定，通常 1-2 个；`SurfaceFlinger.cpp` 行 659-676 的 `acquireVirtualDisplay` 申请不到就打 `Falling back to GPU virtual display`，该路退 RenderEngine 纯 GPU 合成。
- 量化：`logcat` 搜回退日志；`--timestats -dump` 看 `present2present` 右移；`atrace` 对比第三路 RenderEngine 段 P50；A8 用 DDR 计数器看双路约 500MB/s 的额外拷贝。
- 缓解：按 4.2 策略 B，长驻 DVR 两路占 HAL，第三路降 480p15 或分时复用；MTK 分支可用 `SurfaceFlinger.cpp` 行 521 的 `debug.sf.enable_hwc_vds`、行 3520 的 `specificKindDisplay` 与行 6981 的运行时开关把 WFD 单独路由到 HWC。

**加分项**：`mDefaultUseHWCToComposeVirtualDisplay` 默认 1（行 521），但原生 AOSP 没有 `MTK_SF_HWC_VDS_SUPPORT` 这段分支；把厂商补丁行为当成 AOSP 原生结论，是这类问题最常见的高分陷阱。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
