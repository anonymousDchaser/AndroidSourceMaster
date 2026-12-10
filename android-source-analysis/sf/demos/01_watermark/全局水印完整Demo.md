# Demo 01：全局水印深度版（AOSP 官方实现解剖 + 动态增强）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录（Android 13 / TP1A，含 MTK 补丁）
> 核心文件：`WindowManagerService.java`、`Watermark.java`、`InputMonitor.java`、`SurfaceFlinger.cpp`、`InputDispatcher.cpp`
> 一句话：水印不是画在某个 App 上，而是在 WMS 里造一个挂在 `Display Overlays` 容器下的独立 Layer，由 BLAST 提交缓冲，SF 按 Z 序合成，Input 侧用 trusted overlay 把它从遮挡判定里摘掉。

---

## 一、场景与需求

### 1.1 手机视角：合规与溯源

政企/金融/医疗设备要求「任何界面被拍照后可追溯到人」。落地形态是全屏平铺的浅色文字：员工号 + 时间 + 随机码。三个隐含约束决定了它不能是普通 App：

1. **必须覆盖所有界面**，含锁屏、设置、其他 App、系统弹窗；
2. **不能被下层 App 感知为遮挡**，否则触发 `onWindowOcclusionChanged`，游戏/视频类 App 会降分辨率、停动画；
3. **不能吃掉触摸**。

### 1.2 车机 / DVR 视角

- DVR 录像叠加设备编号与通道号，防止外流后无法定位来源；
- 车机中控与仪表各显示不同水印，两屏内容独立；
- 商显叠加投放编号，用于内容审计。

车机多一条硬指标：**水印不能影响仪表屏帧率**。仪表掉帧是功能安全红线，刷新必须与主渲染解耦。

### 1.3 痛点

| 痛点 | 表现 | 根因 |
|---|---|---|
| App 做不到全局 | 盖不住状态栏/锁屏/其他 App | 无跨进程 Z 序权限 |
| 悬浮窗挡输入 | 全屏窗口吃掉点击 | Window 层级 + Input 命中 |
| 截屏策略冲突 | 拍照要可见、截屏要不可见 | Secure 是二选一 |
| 动态刷新掉帧 | 每秒重绘拖慢窗口动画 | 绘制与 WMS 主线程耦合 |
| 多屏缺失 | 副屏空白 | 官方源码写明 TODO |

### 1.4 验收指标

| 指标 | 目标 | 测量口径 |
|---|---|---|
| 覆盖率 | 100% 可见窗口 | 任意界面截图可见；`--list` 有层 |
| 输入延迟增量 | ≤ 1 ms | `dumpsys input` 同一次点击时间戳对比 |
| 输入丢失 | 0 | 全屏水印下连点 100 次全部命中 |
| 刷新频率 | 1 Hz ± 50 ms | 两次 `--latency` 的帧时间差 |
| 掉帧 | jank 增量 < 0.1% | `--frametimeline` 前后对比 |
| 内存 | < 3 MB | 720x1600 RGBA 单缓冲约 4.6 MB |
| CPU | < 0.3% 单核 | `top -H` 对比 |
| 首帧可见 | < 100 ms | 日志到 present |

---

## 二、AOSP 原生实现全景

### 2.1 分层总览

```mermaid
graph TD
    APP["普通应用窗口"] --> WMS["WindowManagerService"]
    WMS --> WM["Watermark 类"]
    WM --> SC["SurfaceControl 图层"]
    SC --> OVL["Display Overlays 容器"]
    OVL --> SF["SurfaceFlinger 合成"]
    WM --> BQ["BLASTBufferQueue"]
    BQ --> SF
    WMS --> IM["InputMonitor"]
    IM --> ID["InputDispatcher"]
    SF --> HWC["HWC 硬件合成"]
```

**点评**：两个容易看错的地方。第一，水印 Layer 的父节点是 `Display Overlays`，不是根节点——「最高层级」来自父容器。第二，输入语义是 WMS 主动写进 SF 的 `InputWindowInfo`，再转给 InputDispatcher，不是 Input 自己去问 SF。

### 2.2 入口：WindowManagerService.createWatermark

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java:6363-6384
    void createWatermark() {
        if (mWatermark != null) {
            return;
        }

        File file = new File("/system/etc/setup.conf");
        FileInputStream in = null;
        DataInputStream ind = null;
        try {
            in = new FileInputStream(file);
            ind = new DataInputStream(in);
            String line = ind.readLine();
            if (line != null) {
                String[] toks = line.split("%");
                if (toks != null && toks.length > 0) {
                    // TODO(multi-display): Show watermarks on secondary displays.
                    final DisplayContent displayContent = getDefaultDisplayContentLocked();
                    mWatermark = new Watermark(displayContent, displayContent.mRealDisplayMetrics,
                            toks, mTransaction);
                    mTransaction.apply();
                }
            }
        } catch (FileNotFoundException e) {
        } catch (IOException e) {
        } finally {
            // ... 关闭流
        }
    }
```

**在干什么**：读 `/system/etc/setup.conf` 第一行，按 `%` 切 token，只对**默认显示屏**创建一个 `Watermark`，最后 apply 一次事务。

**为什么这么设计**：

- 放在 WMS 而非系统 App，因为只有 WMS 持有 `DisplayContent.makeOverlay()` 与 `SurfaceControl.Transaction`，能往 `Display Overlays` 加层；
- 用文件而非属性，是为了「刷机预置、运行期不可改」——水印内容属于出厂配置；
- 静默 catch `FileNotFoundException`：没有配置就当作不需要水印，不影响开机。

**坑**：

1. `getDefaultDisplayContentLocked()` 写死，6378 行的 TODO 就是官方承认副屏没有水印；
2. 只在启动时读一次文件，运行期改 setup.conf 不生效；`apply()` 后要等下一帧才可见。

调用点在 `WindowManagerService.java:1434`，属 WMS 启动早期，此时显示尺寸未最终确定，所以后面还要靠 `positionSurface` 补尺寸。

### 2.3 图层创建：Watermark 构造函数

```java
// frameworks/base/services/core/java/com/android/server/wm/Watermark.java:113-131
        SurfaceControl ctrl = null;
        try {
            ctrl = dc.makeOverlay()
                    .setName(TITLE)
                    .setBLASTLayer()
                    .setFormat(PixelFormat.TRANSLUCENT)
                    .setCallsite(TITLE)
                    .build();
            t.setLayer(ctrl, WindowManagerPolicyConstants.WATERMARK_LAYER)
                    .setPosition(ctrl, 0, 0)
                    .show(ctrl);
            // Ensure we aren't considered as obscuring for Input purposes.
            InputMonitor.setTrustedOverlayInputInfo(ctrl, t, dc.getDisplayId(), TITLE);
        } catch (OutOfResourcesException e) {
        }
        mSurfaceControl = ctrl;
        mBlastBufferQueue = new BLASTBufferQueue(TITLE, mSurfaceControl, 1 /* width */,
                1 /* height */, PixelFormat.RGBA_8888);
        mSurface = mBlastBufferQueue.createSurface();
```

**在干什么**：建一个 BLAST 类型 SurfaceControl，挂到当前 DisplayContent 的 overlay 容器，设层级/位置/可见，再挂 `BLASTBufferQueue` 拿可绘制 `Surface`。

**为什么这么设计**：

- `makeOverlay()` 的实现是 `setParent(getOverlayLayer())`（`DisplayContent.java:5072`）。而 `mOverlayLayer` 的层级是 `Integer.MAX_VALUE`（`DisplayContent.java:1185`）。**所以「水印盖过一切」的真正原因是父容器，不是 `WATERMARK_LAYER` 本身。**
- `WATERMARK_LAYER = TYPE_LAYER_MULTIPLIER * 100 = 1,000,000`（`WindowManagerPolicyConstants.java:219, 244`），只在 overlay 容器内部排序，压不过 `STRICT_MODE_LAYER = 1,010,000`（行 245）与 `WINDOW_FREEZE_LAYER = 2,000,000`（行 246）。
- `setBLASTLayer()` 走 BufferStateLayer 路径，支持「事务 + buffer」原子提交；
- 1x1 初始化是为了先建队列、后按真实尺寸 `update`。

**坑**：

1. `OutOfResourcesException` 被吞掉后 `ctrl` 可能为 null，随后 `new BLASTBufferQueue(TITLE, null, ...)` 会走 native 空指针。官方假定不失败，产品化必须判空。
2. `TRANSLUCENT` + `drawColor(0, CLEAR)` 才能透出下层，缺一不可。
3. `WATERMARK_LAYER` 不等于「一定在最顶」，动画/冻结/严格模式层仍在它之上。

### 2.4 尺寸同步与绘制

尺寸同步在 `Watermark.positionSurface`（`Watermark.java:134-141`）：宽高变化时 `setBufferSize` 并置 `mDrawNeeded`。调用点在 `RootWindowContainer.java:1006-1013`，取的是 `defaultInfo.logicalWidth/logicalHeight`——逻辑可视区而非物理分辨率，旋转时自动互换、水印自动重排。

**为什么用逻辑宽高**：水印要覆盖的是去掉 cutout 后的可视区，不是物理分辨率；旋转时逻辑宽高互换，水印自动重排。

绘制触发在 `WindowAnimator.java:181-183`：窗口动画帧里调用 `drawIfNeeded`，所以静态水印稳态下不产生额外绘制。核心绘制逻辑如下：

```java
// frameworks/base/services/core/java/com/android/server/wm/Watermark.java:143-172
    void drawIfNeeded() {
        if (!mDrawNeeded) {
            return;
        }

        final int dw = mLastDW;
        final int dh = mLastDH;

        mDrawNeeded = false;
        mBlastBufferQueue.update(mSurfaceControl, dw, dh, PixelFormat.RGBA_8888);
        Canvas c = null;
        try {
            c = mSurface.lockCanvas(null);
        } catch (IllegalArgumentException | OutOfResourcesException e) {
        }
        if (c != null) {
            c.drawColor(0, PorterDuff.Mode.CLEAR);

            int deltaX = mDeltaX;
            int deltaY = mDeltaY;

            // deltaX shouldn't be close to a round fraction of our
            // x step, or else things will line up too much.
            int div = (dw + mTextWidth) / deltaX;
            int rem = (dw + mTextWidth) - (div * deltaX);
            int qdelta = deltaX / 4;
            if (rem < qdelta || rem > (deltaX - qdelta)) {
                deltaX += deltaX / 3;
            }
            // ... 双重循环逐行平铺 drawText
```

**在干什么**：只有 `mDrawNeeded` 为 true 才重绘。先 `update` 同步 buffer 尺寸，再 `lockCanvas` 取画布、清屏，最后双重循环铺满整屏。

**为什么这么设计**：

- 静态水印只画一次，`mDrawNeeded` 稳态为 false，`WindowAnimator` 每帧调用几乎零开销——这是「静态水印不影响帧率」的关键；
- `rem` 判断是为了避免文字列对齐成整齐网格：余量落在步长附近时把 `deltaX` 增大 1/3，让图案更随机，防止被按周期抹掉；
- 起点 `x = -mTextWidth`、`y = -mTextHeight`，从屏幕外开始画，保证左上角有半个字、不留空白边。

**坑**：

1. `drawIfNeeded()` 跑在 WMS 主线程（`WindowAnimator` 的 `animateLocked` 路径），一旦 `lockCanvas` 阻塞，整个窗口系统卡住。动态水印绝不能照抄这个线程模型。
2. `mSurfaceControl` 未判空。
3. `mDrawNeeded` 无并发保护，因为只在主线程访问；挪线程后必须重设计。

### 2.5 输入语义：为什么不吃触摸、也不算遮挡

```java
// frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java:681-696
    /**
     * Helper function to generate an InputInfo with type SECURE_SYSTEM_OVERLAY. This input
     * info will not have an input channel or be touchable, but is used to omit Surfaces
     * from occlusion detection, so that System global overlays like the Watermark aren't
     * counted by the InputDispatcher as occluding applications below.
     */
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

`populateOverlayInputInfo`（`InputMonitor.java:663-679`）再做四件事：`setFocusable(false)`、`setToken(null)`、`clearTouchableRegion()`、input config 设成 `FLAG_NOT_TOUCHABLE | INPUT_FEATURE_NO_INPUT_CHANNEL`。

**为什么能不吃触摸**：InputDispatcher 命中测试只考虑有 input channel 且 touchableRegion 非空的窗口，水印两者都没有。

**为什么还要 trusted overlay**：这是第二个问题——遮挡判定。见 `InputDispatcher.cpp:2722`：

```java
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp:2718-2727
    } else if (info->ownerUid == otherInfo->ownerUid) {
        // If ownerUid is the same we don't generate occlusion events as there
        // is no security boundary within an uid.
        return false;
    } else if (otherInfo->inputConfig.test(gui::WindowInfo::InputConfig::TRUSTED_OVERLAY)) {
        return false;
    } else if (otherInfo->displayId != info->displayId) {
        return false;
    }
    return true;
```

**在干什么**：判断「otherInfo 是否遮挡当前窗口」，带 `TRUSTED_OVERLAY` 直接返回 false。

**为什么这么设计**：水印全屏，不打标记的话所有 App 都认为自己被完全遮挡，触发 occlusion 回调、停动画、降分辨率。trusted overlay 是系统给「它在但不该影响业务」的全局覆盖层开的后门。

**坑**：

1. trusted overlay 只影响遮挡**判定**，不影响 Z 序，它仍然可见、仍然盖在上面；
2. 这是信任语义，只有系统进程能设（`SurfaceControl.java:3935`），普通 App 设了不被接受；
3. 部分区域覆盖的自定义层也建议打标记，否则被覆盖的 App 仍会收到回调。

### 2.6 从 apply 到上屏

```mermaid
sequenceDiagram
    participant WM as WMS主线程
    participant SC as SurfaceControl
    participant SF as SurfaceFlinger
    participant HWC as HWC
    participant ID as InputDispatcher
    WM->>SC: setLayer 设层级
    WM->>SC: setBufferSize 设尺寸
    WM->>SC: setTrustedOverlay 写输入语义
    WM->>SF: setTransactionState 提交事务
    SF->>SF: commit 合并DrawingState
    SF->>SF: composite 遍历mDisplays
    SF->>SF: includesLayer 按layerStack过滤
    SF->>HWC: validateDisplay
    HWC-->>SF: 返回合成方式
    SF->>HWC: presentDisplay
    SF->>ID: updateInputFlinger 下发WindowInfo
```

**点评**：注意 `composite` 之前的 `commit`。WMS 提交的事务只进 SF 的 pending 队列，必须等下一个 VSync 的 `MessageQueue::Handler::handleMessage`（`Scheduler/MessageQueue.cpp:51-61`）先 commit 再 composite，才参与这一帧。所以「apply 后多久可见」= 一个 VSync 周期 + 合成耗时。

水印与普通窗口在同一事务提交才会同帧生效；分两次 apply 可能出现一帧闪烁。

### 2.7 层级数值对照

| 层 | 计算 | 数值 | 说明 |
|---|---|---|---|
| 应用窗口 | 2 × 10000 + 1000 | 21,000 | `WindowManagerPolicyConstants.java:191, 219`；`WindowState.java:1212-1213` |
| 状态栏 | 15 × 10000 + 1000 | 151,000 | `TYPE_STATUS_BAR` 返回 15 |
| 导航栏 | 24 × 10000 + 1000 | 241,000 | `TYPE_NAVIGATION_BAR` 返回 24 |
| 水印 | `WATERMARK_LAYER` | 1,000,000 | 仅在 overlay 容器内比较 |
| 严格模式闪烁 | `STRICT_MODE_LAYER` | 1,010,000 | 比水印高 |
| 屏幕冻结 | `WINDOW_FREEZE_LAYER` | 2,000,000 | 比水印高 |
| Overlay 容器 | `Integer.MAX_VALUE` | 2,147,483,647 | 决定整体在最上层 |

**点评**：这张表解释了一个常见误解——水印没有用 `Integer.MAX_VALUE`，用的是 1,000,000；真正 MAX 的是父容器。所以「水印被冻结层盖住」是设计使然，不是 bug。

---

## 三、原生能力边界

### 3.1 能做

| 能力 | 依据 |
|---|---|
| 全屏静态文字平铺 | `Watermark.drawIfNeeded` 行 174-183 |
| 不拦截输入、不触发遮挡回调 | `InputMonitor.java:687`、`InputDispatcher.cpp:2722` |
| 盖住普通应用与系统 UI | `DisplayContent.java:1185` |
| 随旋转/尺寸重排、零代码启用 | `RootWindowContainer.java:1011`、`setup.conf` |

### 3.2 做不到，以及为什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 副屏水印 | `WindowManagerService.java:6378`、`RootWindowContainer.java:1006` 的 TODO | 只取 `getDefaultDisplayContentLocked()`，从未遍历 `mRoot` |
| 动态内容 | `Watermark.java:57` 构造期解析后 `mText` 为 final | 运行期无更新入口 |
| 定时刷新 | 全文件无 Handler/Timer，唯一触发是 `WindowAnimator` | 静止时根本不重绘 |
| 每应用不同水印 | 全局只有一个 `mWatermark` 字段（行 642） | 数据结构是单例 |
| 水印不进截屏 | 建层时没有 `setSecure(true)` | 默认非 secure |
| 运行期改文字 | `createWatermark` 只读一次文件（行 6368-6374） | 无重载路径 |
| 指定区域 | `setPosition(ctrl, 0, 0)` + 全屏 buffer | 无区域参数 |

### 3.3 正当性

官方目标函数不同：它要的是「出厂预置、零维护、不影响性能」的合规水印，所以选择静态、单屏、单例。需求一旦变成动态、多屏、可运营，就必须新增管理者。本 demo 的原则：**不改 `Watermark.java`，新增 `DynamicWatermark`，属性开关二选一**。

---

## 四、定制方案设计与选型

### 4.1 候选方案

- **A 改官方 Watermark**：加 Handler 每秒改文字。改动小，但 `mText` 是 final、绘制仍在主线程、不支持多屏、升级冲突。
- **B 新增 DynamicWatermark + 属性开关（推荐）**：复用 makeOverlay + BLAST + trusted overlay，但用 HandlerThread 绘制、每秒一次、遍历所有 DisplayContent、默认关。
- **C App 侧悬浮窗**：不碰系统代码，但盖不住状态栏/锁屏，覆盖率不达标。

### 4.2 对比

| 维度 | A 改官方 | B 新增类 | C 悬浮窗 |
|---|---|---|---|
| 改动量 | 约 40 行 | 新增 1 类 + 接线 20 行 | 0 行系统代码 |
| 风险 | 中（动官方类） | 低（默认关） | 低但功能不达标 |
| 兼容性 | 差（升级冲突） | 好（独立文件） | 好 |
| 性能 | 差（主线程） | 好（独立线程 1fps） | 中 |
| 多屏 | 否 | 是 | 否 |
| 回退 | 回滚代码 | setprop | 卸载 |
| 覆盖率 | 100% | 100% | < 100% |

### 4.3 选定架构

```mermaid
graph TD
    PROP["属性开关 persist.sys.sf.demo.watermark"] --> WMS["WindowManagerService"]
    WMS --> CTRL["DynamicWatermark 列表"]
    CTRL --> D1["主屏实例"]
    CTRL --> D2["副屏实例"]
    D1 --> T1["HandlerThread 绘制线程"]
    D2 --> T2["HandlerThread 绘制线程"]
    T1 --> BQ1["BLASTBufferQueue"]
    T2 --> BQ2["BLASTBufferQueue"]
    BQ1 --> SF["SurfaceFlinger"]
    BQ2 --> SF
```

**为什么每屏一个线程**：共用线程时主屏一次 `lockCanvas` 阻塞会连带副屏不刷新；分线程后仪表屏与中控完全解耦。

### 4.4 影响面

| 模块 | 影响 | 验证 |
|---|---|---|
| WMS 主线程 | 只多一次构造与尺寸设置 | 开机时间、动画帧率 |
| SF | 每 Display 多 1 个 Layer | `--list` 层数、合成耗时 |
| InputDispatcher | 多 1 份 trusted overlay | 点击命中、遮挡回调 |
| 内存与功耗 | 每屏 2-3 个 RGBA buffer，1fps 唤醒 | `meminfo`、待机电流 |
| 截屏与多用户 | 水印会进截屏；与用户无关 | 产品策略确认 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 类型 | 默认 | 作用 |
|---|---|---|---|
| `persist.sys.sf.demo.watermark` | bool | false | 总开关 |
| `persist.sys.sf.demo.watermark.employee` | string | DEV0001 | 工号 |
| `persist.sys.sf.demo.watermark.interval` | int | 1000 | 刷新间隔 ms |
| `persist.sys.sf.demo.watermark.multidisplay` | bool | true | 每屏一份 |

### 5.2 完整类：DynamicWatermark.java

放 `frameworks/base/services/core/java/com/android/server/wm/DynamicWatermark.java`。包名必须是 `com.android.server.wm`，才能用包内可见的 `makeOverlay` 与 `InputMonitor.setTrustedOverlayInputInfo`。

```java
package com.android.server.wm;

import android.graphics.BLASTBufferQueue;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.PixelFormat;
import android.graphics.PorterDuff;
import android.graphics.Typeface;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemProperties;
import android.util.DisplayMetrics;
import android.view.Surface;
import android.view.SurfaceControl;
import android.view.WindowManagerPolicyConstants;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicBoolean;

/** 动态水印：每个 DisplayContent 一份，独立线程，默认 1 秒刷新。 */
final class DynamicWatermark {
    private static final String TITLE_PREFIX = "DynamicWatermark-";

    private final DisplayContent mDisplayContent;
    private final String mTitle;
    private final Paint mPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final SurfaceControl mSurfaceControl;
    private final BLASTBufferQueue mBufferQueue;
    private final Surface mSurface;
    private final HandlerThread mThread;
    private final Handler mHandler;
    private final AtomicBoolean mDrawing = new AtomicBoolean(false);

    private volatile int mWidth;
    private volatile int mHeight;
    private volatile boolean mStopped;
    private final int mIntervalMs;

    DynamicWatermark(DisplayContent dc, DisplayMetrics dm, SurfaceControl.Transaction t) {
        mDisplayContent = dc;
        mTitle = TITLE_PREFIX + dc.getDisplayId();
        mIntervalMs = Math.max(200,
                SystemProperties.getInt("persist.sys.sf.demo.watermark.interval", 1000));

        mPaint.setTextSize(20 * dm.density);
        mPaint.setTypeface(Typeface.create(Typeface.SANS_SERIF, Typeface.BOLD));
        mPaint.setColor(0x60ffffff);
        mPaint.setShadowLayer(7f, 0f, 0f, 0xb0000000);

        SurfaceControl ctrl = null;
        try {
            ctrl = dc.makeOverlay()
                    .setName(mTitle)
                    .setBLASTLayer()
                    .setFormat(PixelFormat.TRANSLUCENT)
                    .setCallsite(mTitle)
                    .build();
            t.setLayer(ctrl, WindowManagerPolicyConstants.WATERMARK_LAYER)
                    .setPosition(ctrl, 0, 0)
                    .show(ctrl);
            InputMonitor.setTrustedOverlayInputInfo(ctrl, t, dc.getDisplayId(), mTitle);
        } catch (Surface.OutOfResourcesException e) {
            // 建层失败则整个对象不可用，由调用方判空
        }
        mSurfaceControl = ctrl;
        if (ctrl == null) {
            mBufferQueue = null;
            mSurface = null;
            mThread = null;
            mHandler = null;
            return;
        }
        mBufferQueue = new BLASTBufferQueue(mTitle, mSurfaceControl, 1, 1,
                PixelFormat.RGBA_8888);
        mSurface = mBufferQueue.createSurface();

        // 独立线程：lockCanvas 可能阻塞，绝不能占用 WMS 主线程
        mThread = new HandlerThread(mTitle);
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
    }

    boolean isValid() {
        return mSurfaceControl != null;
    }

    DisplayContent getDisplayContent() {
        return mDisplayContent;
    }

    void positionSurface(int width, int height) {
        if (!isValid() || width <= 0 || height <= 0) return;
        if (width == mWidth && height == mHeight) return;
        mWidth = width;
        mHeight = height;
        mHandler.post(() -> {
            mBufferQueue.update(mSurfaceControl, width, height, PixelFormat.RGBA_8888);
            drawOnce();
        });
    }

    void start() {
        if (isValid()) mHandler.post(mRefresh);
    }

    void stop() {
        mStopped = true;
        if (mHandler != null) mHandler.removeCallbacksAndMessages(null);
        if (mThread != null) mThread.quitSafely();
        if (mBufferQueue != null) mBufferQueue.destroy();
    }

    private final Runnable mRefresh = new Runnable() {
        @Override
        public void run() {
            if (mStopped) return;
            drawOnce();
            mHandler.postDelayed(this, mIntervalMs);
        }
    };

    private void drawOnce() {
        if (!mDrawing.compareAndSet(false, true)) return;
        Canvas c = null;
        try {
            c = mSurface.lockCanvas(null);
            if (c == null) return;
            c.drawColor(0, PorterDuff.Mode.CLEAR);

            final String text = buildText();
            final float textWidth = mPaint.measureText(text);
            final Paint.FontMetrics fm = mPaint.getFontMetrics();
            final int lineHeight = (int) (fm.descent - fm.ascent);
            final int deltaX = Math.max((int) (textWidth * 1.5f), 1);
            final int deltaY = Math.max(lineHeight * 3, 1);

            int y = -lineHeight;
            int x = -deltaX;
            while (y < mHeight + lineHeight) {
                c.drawText(text, x, y, mPaint);
                x += deltaX;
                if (x >= mWidth) {
                    x = -deltaX;
                    y += deltaY;
                }
            }
        } catch (IllegalArgumentException | Surface.OutOfResourcesException e) {
            // 尺寸切换瞬间可能失败，下一轮重试
        } finally {
            if (c != null) mSurface.unlockCanvasAndPost(c);
            mDrawing.set(false);
        }
    }

    private String buildText() {
        final String employee = SystemProperties.get(
                "persist.sys.sf.demo.watermark.employee", "DEV0001");
        final String time = new SimpleDateFormat("MM-dd HH:mm:ss", Locale.US)
                .format(new Date());
        final String code = String.format(Locale.US, "%04d",
                (int) (System.currentTimeMillis() % 10000));
        return employee + "  |  " + time + "  |  " + code;
    }
}
```

**逐段说明**：

1. **1x1 BLAST + positionSurface**：先建队列后按真实尺寸 `update`，且先 update 再 draw，保证首帧尺寸正确。
2. **独立 HandlerThread**：`lockCanvas` 可能阻塞，放主线程会拖垮窗口系统，这是与官方最大的工程差异。
3. **`mDrawing` CAS 与 stop 里 destroy**：前者防尺寸切换与定时刷新撞车，后者防 BLAST 泄漏 GraphicBuffer。

### 5.3 WMS 接线

```java
// WindowManagerService.java —— 新增字段
    private final java.util.ArrayList<DynamicWatermark> mDynamicWatermarks =
            new java.util.ArrayList<>();

// WindowManagerService.java —— 新增方法
    private void createDynamicWatermarksIfNeeded() {
        if (!SystemProperties.getBoolean("persist.sys.sf.demo.watermark", false)) {
            return;   // 默认关，保证可回退
        }
        if (!mDynamicWatermarks.isEmpty()) return;
        final boolean multi = SystemProperties.getBoolean(
                "persist.sys.sf.demo.watermark.multidisplay", true);
        final int count = multi ? mRoot.getChildCount() : 1;
        for (int i = 0; i < count; i++) {
            final DisplayContent dc = (DisplayContent) mRoot.getChildAt(i);
            final DynamicWatermark wm =
                    new DynamicWatermark(dc, dc.mRealDisplayMetrics, mTransaction);
            if (!wm.isValid()) continue;
            mDynamicWatermarks.add(wm);
            mTransaction.apply();
            final DisplayInfo info = dc.getDisplayInfo();
            wm.positionSurface(info.logicalWidth, info.logicalHeight);
            wm.start();
        }
        Slog.i(TAG, "dynamic watermark count=" + mDynamicWatermarks.size());
    }
```

调用点（`WindowManagerService.java:1434` 附近）：

```java
        createWatermark();
        createDynamicWatermarksIfNeeded();   // 新增
```

尺寸变化同步（`RootWindowContainer.java:1013` 之后）：

```java
        for (int i = 0; i < mWmService.mDynamicWatermarks.size(); i++) {
            final DynamicWatermark wm = mWmService.mDynamicWatermarks.get(i);
            final DisplayInfo info = wm.getDisplayContent().getDisplayInfo();
            wm.positionSurface(info.logicalWidth, info.logicalHeight);
        }
```

### 5.4 setup.conf 编码

官方文字是 16 进制反码：每字符取 `255 - code` 再转两位十六进制。生成后写入 `/system/etc/setup.conf`，后续段依次是字号、水平/垂直间距、阴影色、文字色、阴影半径与偏移，解析在 `WindowManagerService.getPropertyInt`（行 6344-6361）。

```bash
python3 -c 'print("".join("%02X" % (255-ord(c)) for c in "my_company_watermark"))'
adb root && adb remount && adb shell "echo 'XXXX' > /system/etc/setup.conf" && adb reboot
```

---

## 六、集成与编译

放文件 → 编译 → 推送 → 重启：

```bash
# 1. 文件放置
# DynamicWatermark.java  -> frameworks/base/services/core/java/com/android/server/wm/
# 同时改 WindowManagerService.java 与 RootWindowContainer.java

# 2. 编译 framework
source build/envsetup.sh
lunch <product>-userdebug
m framework -j16

# 3. 推送
adb root && adb remount
adb push out/target/product/<product>/system/framework/services.jar /system/framework/

# 4. 生效
adb shell stop && adb shell start
```

> 只重启 system_server 可用 `adb shell killall system_server`，但换了 `services.jar` 后稳妥做法是重启设备，让 ART 重新校验。

打开开关：

```bash
adb shell setprop persist.sys.sf.demo.watermark true
adb shell setprop persist.sys.sf.demo.watermark.employee E12345
adb shell stop && adb shell start
```

---

## 七、验证方法

```bash
# 1. 层是否存在（每屏一条 DynamicWatermark-N）
adb shell dumpsys SurfaceFlinger --list | grep -i dynamicwatermark

# 2. 合成方式与可见性
adb shell dumpsys SurfaceFlinger --comp-displays | grep -A2 -i watermark

# 3. 刷新是否在跑：两次计数应差约 3 帧
adb shell dumpsys SurfaceFlinger --latency DynamicWatermark-0

# 4. 输入语义：touchableRegion 为空、无 input channel、trustedOverlay=true
adb shell dumpsys input | grep -A6 -i watermark

# 5. 掉帧对比
adb shell dumpsys SurfaceFlinger --frametimeline > /data/local/tmp/after.txt
```

> 本基线 `dumpsys SurfaceFlinger` 参数见 `SurfaceFlinger.cpp:6072-6090`，只有 `--list`、`--displays`、`--comp-displays`、`--display-id` 等，**没有 `--layer`**；网传的 `--layer xxx` 会走默认全量 dump。

**判定口径**：层名存在且每屏一条 → 覆盖到位；`--latency` 两次计数差约 3 → 1 Hz 刷新成立；`dumpsys input` 中 trusted overlay 为 true 且 touchableRegion 为空 → 不吃输入、不算遮挡；`--frametimeline` 的 jank 占比增量 < 0.1% → 性能达标。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| `--list` 无水印层 | 属性没开 / 未重启 system_server | `getprop`；`ps -A | grep system_server` 看启动时间 | 开属性后 stop/start |
| 层在但看不到 | buffer 尺寸为 0 / 全透明 | `--comp-displays` 看 crop 与尺寸 | 确认 `positionSurface` 被调用 |
| 屏幕全黑 | 格式用了 OPAQUE，或没清屏 | 看层格式与首帧 | 改 TRANSLUCENT，绘制前 CLEAR |
| 被状态栏盖住 | 层级低于系统 UI | `--list` 对比顺序 | 确认父容器为 Overlays；提高层级 |
| 触摸全失效 | 没设 trusted overlay 且无 input channel 配置 | `dumpsys input` 看 input channel | 补 `setTrustedOverlayInputInfo` |
| App 收到遮挡回调 | 没设 trusted overlay | `dumpsys input` 看 trustedOverlay | 同上 |
| 副屏无水印 | multidisplay=false 或只取默认屏 | `--displays` 数量 | 开属性；遍历 mRoot |
| 开机首帧位置偏 | 构造时尺寸未定 | 看 `positionSurface` 调用时机 | 布局阶段补一次 |

---

## 九、风险与回退

### 9.1 风险

1. **主线程阻塞**：误把绘制放回 WMS 主线程，`lockCanvas` 阻塞会表现为整机卡死。review 时必须确认没有主线程调用 `drawOnce`。
2. **内存泄漏**：BLASTBufferQueue 与 Surface 都是 native 资源，`stop()` 必须成对释放。
3. **输入语义被破坏**：删改 `setTrustedOverlayInputInfo` 会让全屏水印变成全屏遮挡，触发大量 App 降级。
4. **截屏合规**：默认进水印。要「截屏不带」必须 `setSecure(true)`，但拍照也拍不到，属产品决策。
5. **多屏功耗与升级冲突**：每屏 1fps 唤醒，三屏三倍，熄屏后应主动 `stop()`；`WindowManagerService.java:1434` 与 `RootWindowContainer.java:1011` 是高频改动区，接线要收敛。

### 9.2 回退

```bash
adb shell setprop persist.sys.sf.demo.watermark false
adb shell stop && adb shell start
adb shell dumpsys SurfaceFlinger --list | grep -i dynamicwatermark   # 应为空
# 彻底移除：删类 + 回滚两处接线 + 重编 services.jar 并刷回
```

回退后必须验证：官方静态水印（若 setup.conf 存在）仍正常、输入与遮挡行为恢复。

---

## 十、延伸问答

### Q1. 水印为什么不会被 Input 拦截？请从 buffer 与 input 两条链路说。

- **input 链路**：`InputMonitor.setTrustedOverlayInputInfo`（行 687-696）写入 `setToken(null)`、`clearTouchableRegion()`、`FLAG_NOT_TOUCHABLE | INPUT_FEATURE_NO_INPUT_CHANNEL`（行 663-679）。命中测试只考虑有 channel 且 touchableRegion 非空的窗口，所以它不参与。
- **buffer 链路**：它仍是正常 BufferStateLayer，有 BLAST 队列、有 buffer、参与合成，只是不参与输入。
- **追问**：为什么还要 trusted overlay？「不拦截」和「不算遮挡」是两件事；没有它，`InputDispatcher.cpp:2722` 会把它算作遮挡层，下层 App 收到 occlusion 回调。

### Q2. 「盖过一切」是靠 `Integer.MAX_VALUE` 吗？

不是。`WATERMARK_LAYER` 只有 1,000,000，低于 `WINDOW_FREEZE_LAYER` 的 2,000,000。真正让它整体在最上层的是父容器：`DisplayContent.java:1185` 把 `mOverlayLayer` 设为 `Integer.MAX_VALUE`，而 `makeOverlay` 的 parent 就是它（行 5072）。所以「被冻结层盖住」符合设计；要盖住冻结帧就把水印提到更上层。

### Q3. 静态水印为什么几乎不影响帧率？动态怎么做到 1 Hz 不掉帧？

- 静态：`drawIfNeeded` 第一行 `if (!mDrawNeeded) return;`（行 144-146），稳态只有几次字段比较。
- 动态：独立 HandlerThread + BLAST，每秒一次 `lockCanvas/unlockCanvasAndPost`，绘制不在主线程，1 Hz 只有 60 Hz 的 1/60 负载。
- **追问**：为什么不用 Choreographer？水印不需要跟 VSync 对齐，固定 1 Hz 更省电。

### Q4. 水印 buffer 怎么流转？至少说出四个角色。

1. 生产者：`Surface.lockCanvas` / `unlockCanvasAndPost`；
2. 队列：`BLASTBufferQueue`，`setMaxDequeuedBufferCount(2)`（`frameworks/native/libs/gui/BLASTBufferQueue.cpp:157`），配 1 个 queued 形成三缓冲；
3. 消费者：SF 的 BufferStateLayer，在 `commit` 阶段 latch；
4. 合成：`composite` 遍历 `mDisplays`，按 layerStack 过滤后交 HWC `validateDisplay/presentDisplay`；
5. 显示：HWC 送面板。

**加分项**：BLAST 的「事务 + buffer」原子提交避免「先改层级后上帧」的撕裂。

### Q5. 「水印不进截屏，但拍照能看到」能做到吗？

能，用 `setSecure(true)`。截屏走 SF 的 `captureDisplay`，会跳过 secure 层；拍照是相机拍真实像素，不经过 SF。反过来「截屏可见、拍照不可见」做不到。代价是 secure 层合成路径受限，部分 HWC 不支持会掉到 CLIENT 合成。

### Q6. 多屏水印官方为什么不做？怎么改？

`createWatermark` 只取 `getDefaultDisplayContentLocked()`（行 6379），`RootWindowContainer.java:1006` 明确 TODO；`mWatermark` 还是单例字段（行 642）。改法：单例换以 displayId 为 key 的列表，遍历 `mRoot` 的 DisplayContent，`positionSurface` 与 `stop` 按 displayId 分发；本 demo 的 `mDynamicWatermarks` 就是最小实现。车机还要在仪表屏熄屏时停掉该屏水印，否则熄屏后仍 1 Hz 唤醒，增加暗电流。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
