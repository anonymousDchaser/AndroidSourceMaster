# Demo 02：单应用专属 Surface 深度版（VirtualDisplay 通道独占 + 区域置顶）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录（Android 13 / TP1A，含 MTK 补丁）
> 核心文件：`DisplayManager.java`、`DisplayManagerService.java`、`VirtualDisplayAdapter.java`、`SurfaceFlinger.cpp`、`CompositionEngine/src/Output.cpp`、`Layer.cpp`
> 一句话：专属 Surface 有两条完全不同的路——**换层栈**（VirtualDisplay / own-content）和**换 Z 序**（专用 DisplayArea 置顶）；前者是内容隔离，后者只是排队靠前，不能混为一谈。

---

## 一、场景与需求

### 1.1 手机视角

- **工作资料隔离投屏**：企业 App 画面只进一个虚拟通道，通知、短信、个人相册不进通道；
- **游戏/直播独占采集**：游戏画面单独进编码器，系统弹窗不污染直播流；
- **应用分身/隐私空间**：第二个实例跑在独立 Display，前台切换不重建进程。

共同点：需要的是**内容边界**，不是「盖在最上面」。

### 1.2 车机 / DVR 视角

- **导航独占副驾屏**：导航 App 只输出到副驾，主屏继续放音乐；
- **DVR 预览通道**：摄像头预览进独立通道，直接送编码器，不经过中控 UI；
- **仪表投射**：手机导航投到仪表，仪表只显示该通道，不显示通知。

车机多一条：**仪表通道不能被中控的卡顿拖住**。这决定了它必须走独立 Display，而不是在主屏上叠一层。

### 1.3 痛点

| 痛点 | 表现 | 根因 |
|---|---|---|
| 普通窗口会被遮挡 | 系统弹窗、输入法、状态栏压在上面 | 同一 Display 内共享 Z 序 |
| 录屏混入无关内容 | 通知、来电浮层进画面 | 采集的是整屏而不是某个通道 |
| 应用无法只投自己的内容 | 只能整屏镜像 | 没有内容边界 |
| 硬置顶被覆盖 | `setLayer` 设了又被还原 | WMS 每次布局重算层级 |
| 虚拟屏黑屏 | Surface 没人消费 / 尺寸不合法 | 生产者消费者模型没建对 |

### 1.4 验收指标

| 指标 | 目标 | 口径 |
|---|---|---|
| 隔离性 | 无关窗口泄漏 0 个 | 通道内截图只含目标应用 |
| 通道延迟 | ≤ 2 帧 | 应用首帧到消费者 `Image.timestamp` |
| 分辨率/DPI | 与配置一致 | `dumpsys display` 中 width/height/densityDpi |
| 并发通道数 | ≥ 2（受 HAL 限制） | `dumpsys SurfaceFlinger --displays` |
| GPU 回退 | 0（优先 HWC） | `dumpsys SurfaceFlinger` 中虚拟屏合成方式 |
| 内存 | 每通道 ≤ 3 个目标尺寸 buffer | `dumpsys meminfo` |
| 置顶稳定性 | 连续 100 次布局不塌 | 反复开关应用后 Z 序不变 |

---

## 二、AOSP 原生实现全景

### 2.1 从 Java 到 SF 的路径

```mermaid
graph TD
    APP["系统服务或系统 App"] --> DM["DisplayManager.createVirtualDisplay"]
    DM --> DMS["DisplayManagerService"]
    DMS --> VDA["VirtualDisplayAdapter"]
    VDA --> SC["SurfaceControl.createDisplay"]
    VDA --> LDM["LogicalDisplayMapper 分配 displayId 与 layerStack"]
    LDM --> WMS["WMS 创建 DisplayContent"]
    SC --> SF["SurfaceFlinger processDisplayAdded"]
    SF --> VDS["VirtualDisplaySurface 包装 sink"]
    VDS --> HWC["HWC 或 GPU 合成"]
```

**点评**：注意这里有两条独立的下发路径。`displayId/layerStack` 走 DisplayManagerService → LogicalDisplayMapper → WMS；显示设备的创建走 `SurfaceControl.createDisplay` → SF `processDisplayAdded`。两条路径最后在 SF 的 `mDisplays` 与会话的 layerStack 上汇合。

### 2.2 flags 的语义：mirror 与 own-content 是互斥的

```java
// frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java:1338-1352
        if ((flags & VIRTUAL_DISPLAY_FLAG_PUBLIC) != 0) {
            flags |= VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR;

            // Public displays can't be allowed to show content when locked.
            if ((flags & VIRTUAL_DISPLAY_FLAG_CAN_SHOW_WITH_INSECURE_KEYGUARD) != 0) {
                throw new IllegalArgumentException(
                        "Public display must not be marked as SHOW_WHEN_LOCKED_INSECURE");
            }
        }
        if ((flags & VIRTUAL_DISPLAY_FLAG_OWN_CONTENT_ONLY) != 0) {
            flags &= ~VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR;
        }
        if ((flags & VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR) != 0) {
            flags &= ~VIRTUAL_DISPLAY_FLAG_OWN_DISPLAY_GROUP;
        }
```

**这段在干什么**：对 flags 做归一化。`PUBLIC` 默认带出 `AUTO_MIRROR`；一旦显式给了 `OWN_CONTENT_ONLY`，就把 `AUTO_MIRROR` 清掉。两者互斥。

**为什么这么设计**：`PUBLIC` 的语义是「别人也能往上放窗口的公共屏」，默认行为是镜像主屏；`OWN_CONTENT_ONLY` 的语义是「只显示自己发起的内容」。如果同时为真，DisplayManager 无法判断该镜像还是该隔离，所以用「后者覆盖前者」的规则消歧。

**坑**：

1. 传 `PUBLIC | OWN_CONTENT_ONLY` 是合法组合，最终是 own-content 的公共屏；但很多人误以为 PUBLIC 一定镜像。
2. `AUTO_MIRROR` 与 `OWN_DISPLAY_GROUP` 也互斥（行 1350-1352）。
3. `AUTO_MIRROR` 对非 `SYSTEM_UID` 调用者会额外检查 `CAPTURE_VIDEO_OUTPUT` 权限（行 1366-1372），系统服务不受限。

### 2.3 DisplayDeviceInfo：把 flags 翻译成上层可见属性

```java
// frameworks/base/services/core/java/com/android/server/display/VirtualDisplayAdapter.java:413-426
                mInfo.flags = 0;
                if ((mFlags & VIRTUAL_DISPLAY_FLAG_PUBLIC) == 0) {
                    mInfo.flags |= DisplayDeviceInfo.FLAG_PRIVATE
                            | DisplayDeviceInfo.FLAG_NEVER_BLANK;
                }
                if ((mFlags & VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR) != 0) {
                    mInfo.flags &= ~DisplayDeviceInfo.FLAG_NEVER_BLANK;
                } else {
                    mInfo.flags |= DisplayDeviceInfo.FLAG_OWN_CONTENT_ONLY;

                    if ((mFlags & VIRTUAL_DISPLAY_FLAG_OWN_DISPLAY_GROUP) != 0) {
                        mInfo.flags |= FLAG_OWN_DISPLAY_GROUP;
                    }
                }
```

**这段在干什么**：把 `VirtualDisplay` 的 flags 翻译成 `DisplayDeviceInfo.FLAG_*`，供 DisplayManager、WMS、SF 共同判断这块屏的行为。

**关键点**：`FLAG_OWN_CONTENT_ONLY`（`DisplayDeviceInfo.java:94`）是后面所有隔离逻辑的总开关。DisplayManagerService 的 `configureDisplayLocked` 就是靠它决定「这块屏是否共用主屏的 layerStack」。

**坑**：`FLAG_PRIVATE + FLAG_NEVER_BLANK` 的组合意味着私有屏不会自动熄灭，车机上如果忘了在空闲时释放，会持续耗电。

### 2.4 SF 侧：VirtualDisplay 怎么变成一层

```java
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp:3515-3545
    compositionengine::DisplayCreationArgsBuilder builder;
    if (const auto& physical = state.physical) {
        builder.setId(physical->id);
    } else {
#ifdef MTK_SF_HWC_VDS_SUPPORT
        bool isWFD = specificKindDisplay(state.displayName);
        if (mForceWhichHWToComposeVirtualDisplay ||
            // if mForceWhichHWToComposeVirtualDisplay is true, we depends on whether hal exists
            (mDefaultUseHWCToComposeVirtualDisplay || isWFD)) {
            builder.setId(acquireVirtualDisplay(resolution, pixelFormat));
        } else {
            // use gpu to compose
            const auto id = mVirtualDisplayIdGenerators.gpu.generateId();
            LOG_ALWAYS_FATAL_IF(!id, "Failed to generate ID for GPU virtual display");
            builder.setId(*id);
        }
#else
        builder.setId(acquireVirtualDisplay(resolution, pixelFormat));
#endif
    }

    builder.setPixels(resolution);
    builder.setIsSecure(state.isSecure);
    builder.setPowerAdvisor(mPowerAdvisor.get());
    builder.setName(state.displayName);
    auto compositionDisplay = getCompositionEngine().createDisplay(builder.build());
    compositionDisplay->setLayerCachingEnabled(mLayerCachingEnabled);
```

**这段在干什么**：`processDisplayAdded` 收到一个显示设备添加请求。物理屏直接用物理 displayId；虚拟屏要么向 HAL 申请一个虚拟显示 id，要么退到 GPU 虚拟显示 id。然后创建 CompositionEngine 的 Display 对象。

**为什么这么设计**：

- 虚拟屏在 SF 里**不是 Layer**，而是一个独立的 **DisplayDevice + CompositionEngine Display**，有自己的 layerStack 过滤器和输出 Surface。它「看起来像一层」，是因为它的内容最终被合成进 sink Surface，再由消费者当成一个 buffer 用。
- 先申请 HAL 虚拟屏，是因为 HAL 虚拟屏可以走 HWC 硬件合成，省 GPU；申请不到才退 GPU（`acquireVirtualDisplay` 的 ALOGW 就是这条路径）。

**坑**：

1. 本基线带 MTK 补丁：`MTK_SF_HWC_VDS_SUPPORT` 下可以用属性强制「虚拟屏走 GPU 或 HWC」。AOSP 原生只有 `acquireVirtualDisplay` 一条路。
2. `LOG_ALWAYS_FATAL_IF` 表示 GPU 虚拟屏 id 耗尽会直接 fatal，不是返回错误。
3. `state.surface` 为空时函数会提前 return（行 3509-3513），虚拟屏变成 dormant，不创建 DisplayDevice。消费者没准备好 Surface 就会看到这个分支。

### 2.5 sink 与三种合成模式

```java
// frameworks/native/services/surfaceflinger/DisplayHardware/VirtualDisplaySurface.h:53-70
 * If h/w composer might be used, then each frame will fall into one of three
 * configurations: GPU-only, HWC-only, and MIXED composition. In all of these,
 * we must provide a FB target buffer and output buffer for the HWC set() call.
 *
 * In GPU-only composition, the GPU driver is given a buffer from the sink to
 * render into. When the GPU driver queues the buffer to the
 * VirtualDisplaySurface, the VirtualDisplaySurface holds onto it instead of
 * immediately queueing it to the sink. The buffer is used as both the FB
 * target and output buffer for HWC, though on these frames the HWC doesn't
 * do any work for this display and doesn't write to the output buffer. After
 * composition is complete, the buffer is queued to the sink.
 *
 * In HWC-only composition, the VirtualDisplaySurface dequeues a buffer from
 * the sink and passes it to HWC as both the FB target buffer and output
 * buffer. The HWC doesn't need to read from the FB target buffer, but does
 * write to the output buffer. After composition is complete, the buffer is
 * queued to the sink.
 *
 * On MIXED frames, things become more complicated, since some h/w composer
 * implementations can't read from and write to the same buffer.
```

**这段在讲什么**：`VirtualDisplaySurface` 是 SF 与 sink 之间的适配层，要同时满足 GPU 渲染和 HWC 写入两种路径，因此有三种模式：

| 模式 | GPU 写哪 | HWC 写哪 | 代价 |
|---|---|---|---|
| GPU-only | sink buffer | 不写 | 全 GPU，功耗高 |
| HWC-only | 不写 | sink buffer | 最省，要求全部层可硬件叠合 |
| MIXED | scratch buffer | sink buffer | 多一次拷贝，最复杂 |

**为什么需要 scratch**：部分 HWC 不能对同一个 buffer 边读边写，MIXED 必须用内部 BufferQueue 的临时 buffer 当 FB target。

**坑**：`VirtualDisplaySurface` 会持有一个内部 BufferQueue 作为 scratch 池，**这是额外的内存与一次拷贝**。车机上如果虚拟屏长期存在，要按最坏情况估内存。

### 2.6 层归属：own-content 与 mirror 的真正差别

每个输出（Display）持有一个 `layerFilter`，合成时只接受 filter 匹配的层：`Output::includesLayer` 把 `layerFE` 的 `outputFilter` 与 output 的 `layerFilter` 做匹配（`Output.cpp:408-415`）。

链路是这样的：

1. `DisplayDevice.setLayerStack` 把 filter 设成 `{stack, isInternal}`（`DisplayDevice.cpp:272-277`）；
2. 每个 Layer 的 `getOutputFilter()` 返回 `{getLayerStack(), isInternalDisplayOverlay}`（`Layer.h:694-698`）；
3. `Layer::getLayerStack()` 会**沿父节点向上继承**（`Layer.cpp:1148-1153`）；
4. WMS 只把 `DisplayContent` 的根容器 Surface 设成 `mDisplayId`（`DisplayContent.java:1183`），子树自动继承。

**所以 own-content 与 mirror 的差别是**：

- own-content：这块虚拟屏拿到自己的 displayId，`LogicalDisplayMapper.assignLayerStackLocked` 直接把 displayId 当 layerStack（`LogicalDisplayMapper.java:1028-1032`），只有明确放到该 displayId 的窗口才进这个通道；
- mirror：`DisplayManagerService.configureDisplayLocked`（行 2311-2332）发现 `ownContent == false` 且没有自己的内容时，把 display 换成主屏的 LogicalDisplay，于是**同一 layerStack 被两个 DisplayDevice 各合成一遍**——画面一样，但合成成本翻倍。

```mermaid
graph LR
    L1["目标应用 Layer"] -->|layerStack 2| O1["own-content 输出 2"]
    L2["主屏所有 Layer"] -->|layerStack 0| O2["主屏输出 0"]
    L2 -->|同一 layerStack 0| O3["mirror 输出 0"]
```

**坑**：

1. mirror 不是零成本，它是「同一批层合成两次」，多屏镜像时 GPU/HWC 压力按屏数线性增长。
2. 判断当前是哪种模式，看 `dumpsys display` 里该屏的 `FLAG_OWN_CONTENT_ONLY`，或直接看 `dumpsys SurfaceFlinger --displays` 的 layerStack 是否与主屏相同。

### 2.7 虚拟屏数量上限与 GPU 回退

```java
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp:659-678
VirtualDisplayId SurfaceFlinger::acquireVirtualDisplay(ui::Size resolution,
                                                       ui::PixelFormat format) {
    if (auto& generator = mVirtualDisplayIdGenerators.hal) {
        if (const auto id = generator->generateId()) {
            if (getHwComposer().allocateVirtualDisplay(*id, resolution, &format)) {
                return *id;
            }

            generator->releaseId(*id);
        } else {
            ALOGW("[SurfaceFlinger] %s: Exhausted HAL virtual displays", __func__);
        }

        ALOGW("[SurfaceFlinger] %s: Falling back to GPU virtual display", __func__);
    }

    const auto id = mVirtualDisplayIdGenerators.gpu.generateId();
    LOG_ALWAYS_FATAL_IF(!id, "Failed to generate ID for GPU virtual display");
    return *id;
}
```

**这段在干什么**：优先向 HAL 要虚拟屏 id，拿不到就打 ALOGW 并退到 GPU 虚拟屏。

**为什么这是性能分水岭**：HAL 虚拟屏可以走 HWC 硬件合成；GPU 虚拟屏必须由 RenderEngine 渲染，功耗和延迟都高一个档。HAL 能支持几个虚拟屏由 `HWComposer::getMaxVirtualDisplayCount`（`HWComposer.cpp:184-186`）决定，通常只有 1-2 个。

**坑**：产品上「多路投屏」经常在第 3 路开始悄悄变卡，就是因为前两路是 HWC、后面全退 GPU。验收时必须看 `dumpsys SurfaceFlinger` 中虚拟屏的合成方式。

### 2.8 创建与出帧时序

```mermaid
sequenceDiagram
    participant SVC as 系统服务
    participant DM as DisplayManager
    participant DMS as DisplayManagerService
    participant SF as SurfaceFlinger
    participant WMS as WMS
    participant CONS as 消费者线程
    SVC->>DM: createVirtualDisplay 带 sink Surface
    DM->>DMS: createVirtualDisplayInternal
    DMS->>DMS: flags 归一化 校验权限
    DMS->>SF: createDisplay 建显示设备
    SF->>SF: processDisplayAdded 建 DisplayDevice
    DMS->>WMS: onDisplayAdded 回调
    WMS->>WMS: 建 DisplayContent 设 layerStack
    SVC->>SVC: startActivity 指定 displayId
    SF->>CONS: 合成结果 queue 到 sink
    CONS->>CONS: acquireLatestImage 取帧
```

---

## 三、原生能力边界

### 3.1 能做

| 能力 | 依据 |
|---|---|
| 独立 displayId 与 layerStack | `LogicalDisplayMapper.java:1028` |
| 独立分辨率/DPI/刷新率 | `VirtualDisplayAdapter.java:405-412` |
| 内容隔离，别的窗口进不来 | `FLAG_OWN_CONTENT_ONLY` + layerFilter |
| 输出可接 ImageReader/编码器/物理口 | sink Surface 由调用方决定 |
| 可标记 secure | `VIRTUAL_DISPLAY_FLAG_SECURE`（`VirtualDisplayAdapter.java:428`） |
| 支持触摸（需额外配置） | `VIRTUAL_DISPLAY_FLAG_SUPPORTS_TOUCH`（行 467-468） |

### 3.2 做不到，以及为什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 默认不支持触摸 | `VirtualDisplayAdapter.java:467-468` 默认 `TOUCH_NONE` | 虚拟屏没有物理输入设备，必须显式声明并做 viewport 映射 |
| 无限开通道 | `HWComposer.cpp:184` + `acquireVirtualDisplay` 回退 | HAL 虚拟屏数量有限，超出退 GPU，性能骤降 |
| 阻止系统装饰 | `FLAG_SHOULD_SHOW_SYSTEM_DECORATIONS`（行 453） | PUBLIC 屏默认可挂 SystemUI，需要产品策略限制 |
| 防止他人镜像 | DisplayManager 全局可见 | 只要有 `CAPTURE_VIDEO_OUTPUT` 就能再镜像一层 |
| 真正的「同屏置顶」 | 见 3.3 | VirtualDisplay 是换层栈，不是改 Z 序 |

### 3.3 为什么 `setLayer` 置顶会被还原

这是本 demo 最容易踩的坑，必须先讲清楚：

1. WMS 每次布局会调 `WindowContainer.assignChildLayers`（`WindowContainer.java:2522-2543`），按 `mChildren` 顺序从 0 开始重新分配 layer；
2. `assignLayer` 里只要 layer 值变了就 `setLayer`（行 2462-2475）；
3. 所以你在外面手工 `setLayer(sc, 1000000)`，下一次 traversal 就被覆盖回 0..n；
4. 唯一的官方「提升」机制是 `needsZBoost()`（行 2550-2558），但 `WindowState.needsZBoost()` 只处理 IME 与 replace 动画（`WindowState.java:5554-5563`），不认外部标志。

**结论**：同屏置顶不能靠 `setLayer`，要么改 `assignChildLayers` 的排序输入，要么换一个更高的 DisplayArea（见第四章方案 B）。

---

## 四、定制方案设计与选型

### 4.1 方案 A：VirtualDisplay 通道独占（内容隔离，推荐）

给目标应用一个 own-content 虚拟屏，应用启动到该 displayId，输出接 `ImageReader` 或编码器。

- 解决：内容边界、录屏纯净、分辨率独立；
- 不解决：同屏遮挡（它根本不在主屏上）。

### 4.2 方案 B：专用置顶 TaskDisplayArea（同屏置顶）

在 `DisplayAreaPolicy` 里加一个位于默认 TDA 之上的 `TaskDisplayArea`，把目标 Task 放进去。

- 解决：稳定置顶，不受 `assignChildLayers` 影响；
- 不解决：内容隔离；
- 依据：`DisplayAreaPolicy.DefaultProvider` 的 TDA 列表（`DisplayAreaPolicy.java:100-109`）、`FEATURE_VENDOR_FIRST = 10001`（`DisplayAreaOrganizer.java:122`）。

### 4.3 方案 C：直接 setLayer 硬置顶（反例）

一行代码就能「看起来成功」，但下一次布局被还原，且会破坏动画/层级一致性。**只用于验证，不进产品**。

### 4.4 对比

| 维度 | A VirtualDisplay | B 专用 TDA | C setLayer |
|---|---|---|---|
| 目标 | 内容隔离 | 同屏置顶 | 快速验证 |
| 改动量 | 新增服务类 + 权限 | 改 DisplayAreaPolicy + 控制器 | 1 行 |
| 风险 | 中（HAL 上限、输入） | 中（影响全局层级树） | 高（行为不稳定） |
| 兼容性 | 好 | 中 | 差 |
| 性能 | 每通道一次合成 | 无额外合成 | 无 |
| 稳定性 | 好 | 好 | 差（被覆盖） |
| 可回退 | 属性开关 | 属性开关 | 删代码 |

### 4.5 选定架构（A + B 组合）

```mermaid
graph TD
    PROP["persist.sys.sf.demo.exclusive"] --> SVC["ExclusiveDisplayService"]
    PROP2["persist.sys.sf.demo.toparea"] --> TDA["ExclusiveTopAreaController"]
    SVC --> VD["VirtualDisplay own-content"]
    VD --> IR["ImageReader sink"]
    IR --> ENC["编码器或转发"]
    TDA --> POLICY["DisplayAreaPolicy 定制"]
    POLICY --> TOP["TopTaskDisplayArea"]
    TOP --> TASK["目标 Task"]
```

**组合原则**：要「只显示它」用 A；要「它总在最上面」用 B；两者不叠加使用，否则会把「隔离」与「置顶」的语义混在一起，排查困难。

### 4.6 影响面

| 模块 | A 的影响 | B 的影响 |
|---|---|---|
| DisplayManagerService | 多一个 DisplayDevice | 无 |
| WMS | 多一个 DisplayContent | 层级树多一个 TDA |
| SF | 多一个 DisplayDevice + sink | 无 |
| Input | 需要 viewport 映射 | Z 序变化影响命中顺序 |
| 内存与功耗 | 每通道 2-3 buffer；mirror 时合成翻倍 | 无 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.sf.demo.exclusive` | false | 通道独占总开关 |
| `persist.sys.sf.demo.exclusive.pkg` | 空 | 目标包名 |
| `persist.sys.sf.demo.exclusive.width` | 1280 | 通道宽 |
| `persist.sys.sf.demo.exclusive.height` | 720 | 通道高 |
| `persist.sys.sf.demo.exclusive.dpi` | 160 | 通道 DPI |
| `persist.sys.sf.demo.toparea` | false | 置顶 TDA 开关 |
| `persist.sys.sf.demo.toparea.pkg` | 空 | 置顶目标包名 |

### 5.2 通道独占：ExclusiveDisplayService.java

放 `packages/apps/ExclusiveDisplay/src/com/demo/exclusive/`，platform 签名。

```java
package com.demo.exclusive;

import android.app.ActivityOptions;
import android.content.Context;
import android.content.Intent;
import android.graphics.PixelFormat;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.Image;
import android.media.ImageReader;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemProperties;
import android.os.UserHandle;
import android.util.Log;
import android.view.Surface;

/**
 * 给指定包名一个 own-content 虚拟屏通道，输出由 ImageReader 消费。
 * 想接编码器/物理副屏，只换 createVirtualDisplay 的 sink Surface 即可。
 */
public final class ExclusiveDisplayService {
    private static final String TAG = "ExclusiveDisplay";
    private static final String NAME = "ExclusiveDisplay";
    private static final String PKG_PROP = "persist.sys.sf.demo.exclusive.pkg";

    private final Context mContext;
    private final DisplayManager mDm;
    private VirtualDisplay mVirtualDisplay;
    private ImageReader mReader;
    private Surface mSink;
    private HandlerThread mThread;
    private Handler mHandler;

    public ExclusiveDisplayService(Context context) {
        mContext = context;
        mDm = context.getSystemService(DisplayManager.class);
    }

    public boolean start() {
        if (mVirtualDisplay != null) return true;
        if (!SystemProperties.getBoolean("persist.sys.sf.demo.exclusive", false)) return false;

        final int w = SystemProperties.getInt("persist.sys.sf.demo.exclusive.width", 1280);
        final int h = SystemProperties.getInt("persist.sys.sf.demo.exclusive.height", 720);
        final int dpi = SystemProperties.getInt("persist.sys.sf.demo.exclusive.dpi", 160);

        // maxImages = 3：与三缓冲对齐，避免 acquire 时丢帧
        mReader = ImageReader.newInstance(w, h, PixelFormat.RGBA_8888, 3);
        mSink = mReader.getSurface();

        mThread = new HandlerThread("exclusive-sink");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mReader.setOnImageAvailableListener(reader -> {
            try (Image image = reader.acquireLatestImage()) {
                if (image != null) {
                    // 这里就是「通道消费者」：转发、编码、检测都从这里取
                    Log.d(TAG, "frame ts=" + image.getTimestamp());
                }
            } catch (IllegalStateException e) {
                Log.e(TAG, "acquire failed", e);
            }
        }, mHandler);

        // 关键：PUBLIC 会带出 AUTO_MIRROR，OWN_CONTENT_ONLY 再把它清掉
        mVirtualDisplay = mDm.createVirtualDisplay(NAME, w, h, dpi, mSink,
                DisplayManager.VIRTUAL_DISPLAY_FLAG_PUBLIC
                        | DisplayManager.VIRTUAL_DISPLAY_FLAG_OWN_CONTENT_ONLY);
        if (mVirtualDisplay == null) {
            Log.e(TAG, "createVirtualDisplay failed");
            release();
            return false;
        }
        Log.i(TAG, "displayId=" + mVirtualDisplay.getDisplay().getDisplayId());
        return true;
    }

    /** 把目标应用启动到通道；已在运行则用 moveRootTaskToDisplay 迁移 */
    public void launchTarget() {
        if (mVirtualDisplay == null) return;
        final String pkg = SystemProperties.get(PKG_PROP, "");
        if (pkg.isEmpty()) {
            Log.w(TAG, "no target package");
            return;
        }
        final Intent intent = mContext.getPackageManager().getLaunchIntentForPackage(pkg);
        if (intent == null) {
            Log.e(TAG, "no launch intent for " + pkg);
            return;
        }
        final ActivityOptions options = ActivityOptions.makeBasic();
        options.setLaunchDisplayId(mVirtualDisplay.getDisplay().getDisplayId());
        mContext.startActivityAsUser(intent, options.toBundle(), UserHandle.CURRENT);
    }

    public void release() {
        if (mVirtualDisplay != null) {
            mVirtualDisplay.release();
            mVirtualDisplay = null;
        }
        if (mReader != null) {
            mReader.close();
            mReader = null;
        }
        if (mThread != null) {
            mThread.quitSafely();
            mThread = null;
        }
        mSink = null;
    }
}
```

**逐段说明**：

1. **`ImageReader` 3 张**：与 SF 侧三缓冲对齐；小于 3 会在慢消费者时频繁丢帧，大于 3 只是浪费内存。
2. **`PUBLIC | OWN_CONTENT_ONLY`**：最容易写错的一行。只写 `OWN_CONTENT_ONLY` 得到私有屏，`dumpsys display` 里能看到 `FLAG_PRIVATE`，部分系统组件不会把它当可用显示。
3. **sink 线程独立 + `setLaunchDisplayId`**：`acquireLatestImage` 会阻塞，必须离开主线程；`try-with-resources` 保证 Image 一定 close；启动归属最终由 `RootWindowContainer.java:2829-2834` 解析。

**坑**：

1. 应用如果已经在前台，`startActivity` 不一定会迁移已有 Task，需要在系统服务里补 `moveRootTaskToDisplay`（见 Demo 03）。
2. `ImageReader` 的 `maxImages` 与 `VirtualDisplay` 的 buffer 数不是一回事，前者是消费者侧缓存。
3. 释放顺序必须是「先 release VirtualDisplay，再 close ImageReader」，否则 SF 可能往已关闭的 sink 写。

### 5.3 区域置顶：ExclusiveTopAreaController + Policy 定制

**第一步**，在 `DisplayAreaPolicy.DefaultProvider.instantiate` 里多加一个 TDA（改 `DisplayAreaPolicy.java:100-109`）：

```java
// DisplayAreaPolicy.java:100-109 修改后
            final TaskDisplayArea defaultTaskDisplayArea = new TaskDisplayArea(content, wmService,
                    "DefaultTaskDisplayArea", FEATURE_DEFAULT_TASK_CONTAINER);
            final TaskDisplayArea topTaskDisplayArea = new TaskDisplayArea(content, wmService,
                    "VendorTopTaskDisplayArea", FEATURE_VENDOR_FIRST);
            final List<TaskDisplayArea> tdaList = new ArrayList<>();
            tdaList.add(defaultTaskDisplayArea);   // 先加的在下面
            tdaList.add(topTaskDisplayArea);       // 后加的在上面
```

`FEATURE_VENDOR_FIRST` 来自 `DisplayAreaOrganizer.java:122`，值 10001，是官方留给厂商的编号区间起点。

**第二步**，WMS 侧控制器：

```java
// 文件：frameworks/base/services/core/java/com/android/server/wm/ExclusiveTopAreaController.java 新增类
package com.android.server.wm;

import static android.window.DisplayAreaOrganizer.FEATURE_VENDOR_FIRST;

import android.os.SystemProperties;
import android.view.Display;

import java.util.List;

/** 把命中包名的 Task 迁移到 VendorTopTaskDisplayArea。 */
final class ExclusiveTopAreaController {
    private static final String PROP = "persist.sys.sf.demo.toparea";
    private static final String PROP_PKG = "persist.sys.sf.demo.toparea.pkg";

    private TaskDisplayArea mTopArea;
    private String mPkg;

    void onDisplayAreaReady(DisplayContent dc) {
        if (dc.getDisplayId() != Display.DEFAULT_DISPLAY) return;
        if (!SystemProperties.getBoolean(PROP, false)) return;
        mPkg = SystemProperties.get(PROP_PKG, "");
        final List<DisplayArea<? extends WindowContainer>> areas =
                dc.mDisplayAreaPolicy.getDisplayAreas(FEATURE_VENDOR_FIRST);
        for (DisplayArea<? extends WindowContainer> area : areas) {
            if (area instanceof TaskDisplayArea) {
                mTopArea = (TaskDisplayArea) area;
                break;
            }
        }
    }

    boolean shouldPin(WindowContainer wc) {
        if (mTopArea == null || mPkg == null || mPkg.isEmpty()) return false;
        final Task task = wc.asTask();
        if (task == null) return false;
        final ActivityRecord root = task.getRootActivity();
        return root != null && mPkg.equals(root.packageName);
    }

    void maybeMoveToTop(Task task) {
        if (mTopArea != null && shouldPin(task)) {
            task.reparent(mTopArea, true /* onTop */);
        }
    }
}
```

> 说明：`getDisplayAreas` 的返回类型是 `List<DisplayArea<? extends WindowContainer>>`（`DisplayAreaPolicy.java:84`）；`Task.getRootActivity` 在 `Task.java:1367`；`ActivityRecord.packageName` 是 public final 字段（`ActivityRecord.java:446`）；`Task.reparent(TaskDisplayArea, boolean)` 在 `Task.java:6072`。

**第三步**，在 `WindowContainer.assignChildLayers` 的两轮循环里插入 pin 判断：

```java
// WindowContainer.java:2522-2543 修改要点
    void assignChildLayers(Transaction t) {
        int layer = 0;
        for (int j = 0; j < mChildren.size(); ++j) {
            final WindowContainer wc = mChildren.get(j);
            wc.assignChildLayers(t);
            if (!wc.needsZBoost() && !isPinned(wc)) {
                wc.assignLayer(t, layer++);
            }
        }
        for (int j = 0; j < mChildren.size(); ++j) {
            final WindowContainer wc = mChildren.get(j);
            if (wc.needsZBoost() || isPinned(wc)) {
                wc.assignLayer(t, layer++);
            }
        }
        // ...
    }

    private boolean isPinned(WindowContainer wc) {
        return mWmService != null && mWmService.mExclusiveTopArea.shouldPin(wc);
    }
```

**为什么这样改能稳定**：置顶发生在**布局重算的同一处**，每次 traversal 都会重新应用，不会被下一次 `assignLayer` 覆盖。这正是 3.3 里 `setLayer` 失败的原因。

**坑**：

1. `assignChildLayers` 是全局热路径，加判断要注意开销；`SystemProperties.get` 每帧读属性太贵，应在构造时缓存。
2. pin 到父容器的末尾只能保证「同父之下最上」，要跨父容器置顶必须换 DisplayArea（方案 B 的本意）。
3. 上线前必须验证：分屏、画中画、IME、转屏四种场景下不会出现层级错乱。

### 5.4 WMS 接线

```java
// WindowManagerService.java 新增字段
    final ExclusiveTopAreaController mExclusiveTopArea = new ExclusiveTopAreaController(this);

// DisplayContent.java 构造/configureSurfaces 之后
    mWmService.mExclusiveTopArea.onDisplayAreaReady(this);
```

通道独占服务如果是系统 App，不需要改 WMS；如果是 system_server 内服务，则用一个 `SystemService` 包装并在 `SystemServer.startOtherServices` 里启动。

---

## 六、集成与编译

```bash
# 1. 系统 App 方式（推荐，改动最小）
mkdir -p packages/apps/ExclusiveDisplay/src/com/demo/exclusive
# 放入 ExclusiveDisplayService.java 与 AndroidManifest.xml、Android.bp

# 2. 编译
source build/envsetup.sh && lunch <product>-userdebug
m ExclusiveDisplay -j16

# 3. 推送
adb root && adb remount
adb push out/target/product/<product>/system/app/ExclusiveDisplay/ExclusiveDisplay.apk \
        /system/app/ExclusiveDisplay/

# 4. 若改了 DisplayAreaPolicy / WindowContainer，需要重编 framework
m framework -j16
adb push out/target/product/<product>/system/framework/services.jar /system/framework/

# 5. 重启
adb reboot
```

打开：

```bash
adb shell setprop persist.sys.sf.demo.exclusive true
adb shell setprop persist.sys.sf.demo.exclusive.pkg com.example.nav
adb shell setprop persist.sys.sf.demo.toparea true
adb shell setprop persist.sys.sf.demo.toparea.pkg com.example.nav
adb reboot
```

---

## 七、验证方法

```bash
# 1. 虚拟屏是否存在，分辨率/DPI 是否正确
adb shell dumpsys display | grep -A12 ExclusiveDisplay

# 2. own-content 是否生效：应看到 FLAG_OWN_CONTENT_ONLY，而不是镜像
adb shell dumpsys display | grep -i "own_content\|mirror"

# 3. 目标应用是否跑在专属 displayId
adb shell dumpsys activity activities | grep -iE "displayId|mDisplayId"

# 4. SF 侧该屏的 layerStack 与合成方式
adb shell dumpsys SurfaceFlinger --displays

# 5. 该屏包含哪些层（应为空或只有目标应用）
adb shell dumpsys SurfaceFlinger --comp-displays | grep -A20 "layerStack"

# 6. 通道是否真的在出帧
adb logcat -s ExclusiveDisplay

# 7. 置顶是否稳定
adb shell dumpsys window displays | grep -i "VendorTop\|TaskDisplayArea"
```

**判定口径**：`FLAG_OWN_CONTENT_ONLY` 存在且 layerStack 与主屏不同 → 隔离成立；`--comp-displays` 中该 layerStack 下只有目标应用层 → 无泄漏；连续开关目标应用 100 次后 `VendorTopTaskDisplayArea` 始终在 `DefaultTaskDisplayArea` 之上 → 置顶稳定；虚拟屏合成方式为 GPU 而产品要求低功耗 → HAL 虚拟屏已耗尽。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| VirtualDisplay 创建失败 | 权限不足 / 尺寸非法 / flags 冲突 | `logcat` 看 SecurityException 或 IllegalArgumentException | platform 签名；宽高 ≥ 1；避免 OWN_CONTENT_ONLY 与 AUTO_MIRROR 同传 |
| 通道黑屏 | sink 没有消费者 / Surface 已释放 | `dumpsys display` 看 state；日志看是否有帧 | 保证 `ImageReader` 常驻并 close Image |
| 目标应用仍在主屏 | `setLaunchDisplayId` 被忽略 | `dumpsys activity` 看 displayId | 确认 Android 10+；改 `moveRootTaskToDisplay` |
| 虚拟屏越来越卡 | HAL 虚拟屏耗尽，退 GPU | `logcat` 搜 Falling back to GPU | 减少并发通道；或接受 GPU 成本 |
| 触摸无响应 | 默认 TOUCH_NONE | `dumpsys input` 看 viewport | 加 SUPPORTS_TOUCH 并做输入映射 |
| 置顶无效 | 用了 setLayer 硬置顶 | 反复布局后看层号是否回 0 | 改 assignChildLayers 或专用 TDA |
| 置顶后输入错位 | Z 序变了，touchableRegion 没变 | `dumpsys input` 对比窗口顺序 | 同步调整 input 区域或改用 TDA 方案 |
| 释放后内存不降 | 先 close Reader 后 release Display | `dumpsys meminfo` | 调换释放顺序 |

---

## 九、风险与回退

### 9.1 风险

1. **HAL 虚拟屏耗尽**：第 3 路开始退 GPU，功耗与延迟骤增，且日志只有一行 ALOGW，很容易漏看。
2. **flags 组合错误**：`OWN_CONTENT_ONLY` 与 `AUTO_MIRROR` 同时存在时后者被清，产品预期是镜像却得到隔离（或反之）。
3. **释放顺序错误**：先 close Reader 会让 SF 写已关闭 sink，表现为 native crash。
4. **置顶破坏层级树**：改 `assignChildLayers` 会影响所有窗口，分屏/PiP/IME 场景必须回归；Z 序变化也不影响 `touchableRegion`，置顶窗口可能「看得见摸不到」。
5. **安全边界**：VirtualDisplay 不阻止其他有权限的进程再镜像，不能当作 DRM 级隔离。

### 9.2 回退

```bash
adb shell setprop persist.sys.sf.demo.exclusive false
adb shell setprop persist.sys.sf.demo.toparea false
adb reboot
```

彻底移除：卸载 `ExclusiveDisplay`、回滚 `DisplayAreaPolicy` 与 `WindowContainer` 改动、重编 `services.jar`。回退后验证：主屏窗口层级、输入命中、分屏行为恢复正常。

---

## 十、延伸问答

### Q1. VirtualDisplay 在 SF 里是一层 Layer 吗？

不是。它是一个 **DisplayDevice + CompositionEngine Display**，有自己的 layerStack 过滤器与输出 Surface（`SurfaceFlinger.cpp:3515-3545`）。它「像一层」是因为合成结果被写进 sink Surface，消费者把它当一个 buffer。真正的 Layer 是应用窗口，它们通过 layerStack 被路由到这个 Display。

### Q2. mirror 与 own-content 的本质差别是什么？源码依据在哪？

差别是**是否共用 layerStack**。own-content 屏拿到自己的 displayId 并直接当 layerStack（`LogicalDisplayMapper.java:1028`），只有显式放进去的窗口才可见；mirror 屏在 `DisplayManagerService.configureDisplayLocked`（行 2311-2332）里被换成主屏的 LogicalDisplay，于是同一 layerStack 被两个 Output 各合成一遍。

**追问**：mirror 的性能成本？不是零，是按屏数线性增长的重复合成。

### Q3. 为什么手工 `setLayer` 置顶会被还原？

WMS 每次布局都会走 `WindowContainer.assignChildLayers`（行 2522-2543），按子节点顺序从 0 重新 `assignLayer`，你设的值下一次就被覆盖。官方唯一的提升机制是 `needsZBoost`，但 `WindowState.needsZBoost` 只认 IME 与 replace 动画（行 5554-5563）。稳定置顶必须改排序输入或换 DisplayArea。

### Q4. 虚拟屏为什么第 3 路开始变卡？

`acquireVirtualDisplay`（`SurfaceFlinger.cpp:659-678`）优先申请 HAL 虚拟屏，耗尽后打 ALOGW 退到 GPU。HAL 虚拟屏能走 HWC 硬件合成，GPU 虚拟屏必须 RenderEngine 渲染。HAL 上限由 `HWComposer::getMaxVirtualDisplayCount`（`HWComposer.cpp:184`）决定，通常 1-2 个。

### Q5. 专属通道要不要开 secure？

看内容。若通道里是 DRM 视频，必须 `VIRTUAL_DISPLAY_FLAG_SECURE`，否则解密后的帧可能落到非安全路径；若只是普通导航，开 secure 反而会让截图/录屏拿不到，影响调试与用户分享。这是产品与合规的取舍，不是纯技术选择。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
