# 窗口 Surface 生命周期与 BLAST · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/07_surface_lifecycle/窗口Surface生命周期与BLAST.md`](../07_surface_lifecycle/窗口Surface生命周期与BLAST.md)（Surface 生命周期原理、BLAST 设计动机、面试答案在专题里；本文只给读码路线与自测脚本）
> **前置知识**：知道 `SurfaceControl` 是「图层句柄」、`Surface` 是「可绘制/可入队缓冲的接口」；知道 App 通过 `ViewRootImpl` 管理窗口；了解 Binder 单向/双向调用与 `SurfaceControl.Transaction` 的批量提交。BLAST 的 native 实现不要求预先掌握。
> **预计时长**：3.5 小时（Stage 1-2 各 30 分钟，Stage 3-5 各 40 分钟，Stage 6 约 25 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。行号均来自实际 `grep -n` / `sed`；与专题不一致处以本文为准。BLAST 的 Java 壳在 `frameworks/base/graphics/java/android/graphics/BLASTBufferQueue.java`。

**关键行号速查表**：

| 落点 | 文件 | 核实行号 |
|---|---|---|
| App 侧 relayout 入口 | `ViewRootImpl.java` | 8179 |
| 跨进程 `IWindowSession.relayout` | 同上 | 8252 |
| 计算 Surface 尺寸 | 同上 | 8278 |
| BBQ 更新 / 重建 | 同上 | 2177 / 2192-2197 |
| 销毁 Surface | 同上 | 2235（BBQ 2244） |
| Binder 代理 | `Session.java` | 267 |
| WMS relayout 主流程 | `WindowManagerService.java` | 2333 |
| 建 SurfaceControl | 同上 | 2516 / 2743 |
| 单窗口建 Surface | `WindowStateAnimator.java` | 296（335 new WSC） |
| WSC 构造 / BLAST 判定 | `WindowSurfaceController.java` | 79 / 101 |
| BLAST 队列 update | `BLASTBufferQueue.java` | 127 |
| 同 Control 判定 | 同上 | 177 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant App as ViewRootImpl
    participant Session as Session
    participant WMS as WindowManagerService
    participant WSA as WindowStateAnimator
    participant WSC as WindowSurfaceController
    participant BBQ as BLASTBufferQueue
    participant SF as SurfaceFlinger
    App->>App: relayoutWindow 行 8179 与 computeSurfaceSize 行 8278
    App->>Session: relayout 行 8252
    Session->>WMS: relayoutWindow 行 267 与 2333
    WMS->>WMS: createSurfaceControl 早于布局 行 2516 与 2743
    alt 非 win.mHasSurface
        WMS->>WMS: result 置 RELAYOUT_RES_SURFACE_CHANGED 行 2745-2746
    end
    WMS->>WSA: createSurfaceLocked 行 2752 与 296
    WSA->>WSC: new WindowSurfaceController 行 335
    WSC->>WSC: 判定 useBLAST 行 101 与 setBLASTLayer
    WSC-->>WMS: getSurfaceControl 回填 行 2757
    WMS->>WMS: performSurfacePlacement force 行 2530
    WMS-->>Session: 返回 relayout 结果
    Session-->>App: 回填 SurfaceControl 与 insets
    App->>App: updateBlastSurfaceIfNeeded 行 2177
    alt isSameSurfaceControl 为真 行 2182
        App->>BBQ: update sc width height format 行 2183-2185
    else SurfaceControl 换了
        App->>BBQ: destroy 旧队列 行 2192 与 new 行 2194
        App->>BBQ: createSurface 行 2197 与 transferFrom 行 2200
    end
    App->>App: destroySurface 行 2235 先 release Surface 行 2240 与 SurfaceControl 行 2241
    App->>BBQ: destroy 行 2243-2245
    WSC->>WSC: destroy 事务 remove mSurfaceControl 行 137 与 142
    WSC->>SF: 提交事务删除图层
```

**看图要点**：SurfaceControl 由 WMS 侧经 `WindowSurfaceController` 创建并回填，Surface 与 BLASTBufferQueue 由 App 侧 `ViewRootImpl` 创建；同 Control 只 `update`，换 Control 才销毁重建，销毁统一走事务。

---

## Stage 1：从 App 侧看——relayout 到底要什么

**打开**：`源码根目录\frameworks\base\core\java\android\view\ViewRootImpl.java` 行 **8179-8290**。

**先看什么（带着问题）**：
1. `relayoutWindow` 的入参里，哪些是「请求」，哪些是「回填」？
2. 跨进程调用发生在哪一行？调用前后各做了什么？
3. `mSurfaceSize` 是谁算的？由谁保证和 WMS 的窗口尺寸一致？
4. 返回的 `relayoutResult` 位掩码里，哪个位表示「SurfaceControl 换了」？

**答案要点（读完核对）**：
1. 行 8179 方法入口；`params`、`requestedWidth/Height`、`viewVisibility` 是请求；`mTmpFrames`、`mSurfaceControl`、`mTempInsets`、`mTempControls` 是回填容器。
2. 行 8252 `mWindowSession.relayout(mWindow, params, ...)`——这是 App → system_server 的 Binder 往返；回填的 `mSurfaceControl` 就是 WMS 创建的图层句柄。
3. 行 8278 `WindowLayout.computeSurfaceSize(...)` 在拿到 WMS 回的 frame 后计算 buffer 尺寸，结果写入 `mSurfaceSize`；后续 BLAST 队列的 width/height 用它。
4. `relayoutResult & RELAYOUT_RES_SURFACE_CHANGED` 表示图层换了，App 侧要重建 BBQ / 重新绑定 `ThreadedRenderer`；对应 WMS 侧行 2746 置位。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant VR as ViewRootImpl
    participant Session as IWindowSession
    participant WMS as WindowManagerService
    VR->>VR: relayoutWindow 行 8179 入口
    VR->>Session: relayout 行 8252 传 params 与 requestedWidth
    Session->>WMS: 跨进程往返到 system_server
    WMS-->>Session: 回填 frame 与 mSurfaceControl 与 insets
    Session-->>VR: 返回 relayoutResult
    alt relayoutResult 含 RELAYOUT_RES_SURFACE_CHANGED
        VR->>VR: 重建 BBQ 与 ThreadedRenderer
    end
    VR->>VR: computeSurfaceSize 行 8278 写 mSurfaceSize
    Note over VR: 一次往返保证同一布局代际一致
```

**看图要点**：`relayoutWindow` 用一次 Binder 往返拿回 frame、SurfaceControl 与 insets，再用回填的 frame 计算 `mSurfaceSize`，并通过结果位判断是否需要重建 BBQ。

**自测问题**：
- 为什么 `relayout` 要一次往返拿回「frame + SurfaceControl + insets」而不是分多次 Binder？（提示：保证同一布局代际的一致性。）
- `computeSurfaceSize` 为什么不直接用 `requestedWidth/Height`？（提示：还要考虑 display 旋转、兼容缩放、decor frame。）

---

## Stage 2：Binder 代理与 WMS 主流程——SurfaceControl 在哪一行诞生

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\Session.java` 行 **258-275**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **2333-2360**、行 **2500-2530**、行 **2743-2762**。

**先看什么（带着问题）**：
1. `Session.relayout` 自己做事吗？
2. WMS 在 relayout 里什么时候创建 SurfaceControl？为什么在 `performSurfacePlacement` 之前？
3. `createSurfaceControl` 的返回值是什么？SurfaceControl 怎么回到 App？
4. `RELAYOUT_RES_SURFACE_CHANGED` 在哪一行置位？

**答案要点（读完核对）**：
1. 行 267 `int res = mService.relayoutWindow(this, window, attrs, ...)`——`Session` 只是带 trace 的转发层。
2. 行 2333 `WMS.relayoutWindow(...)` 是主流程；行 2516 `result = createSurfaceControl(outSurfaceControl, result, win, winAnimator)`，注释明确「Create surfaceControl before surface placement otherwise layout will be skipped」——没有 Surface 时 `isGoneForLayout()` 为 true，布局会被跳过。
3. 行 2743 `createSurfaceControl(...)`：行 2745-2747 若 `!win.mHasSurface` 则 `result |= RELAYOUT_RES_SURFACE_CHANGED`；行 2752 `winAnimator.createSurfaceLocked()`；行 2757 `surfaceController.getSurfaceControl(outSurfaceControl)` 把句柄拷进回填对象。
4. relayout 结束前（行 2530）调 `mWindowPlacerLocked.performSurfacePlacement(true /* force */)`，注释说明「客户端现在就要新的 out 值，必须强制布局」——保证本帧布局用上新图层。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Session as Session
    participant WMS as WindowManagerService
    participant WSA as WindowStateAnimator
    participant WSC as WindowSurfaceController
    Session->>WMS: relayoutWindow 行 267 与 2333
    WMS->>WMS: createSurfaceControl 早于 surface placement 行 2516
    WMS->>WMS: 调用 createSurfaceControl 行 2743
    alt !win.mHasSurface
        WMS->>WMS: result 置 RELAYOUT_RES_SURFACE_CHANGED 行 2745-2747
    end
    WMS->>WSA: createSurfaceLocked 行 2752
    WSA-->>WMS: 返回 surfaceController
    WMS->>WSC: getSurfaceControl 拷进 out 行 2757
    WMS->>WMS: performSurfacePlacement true 行 2530
    opt createSurfaceLocked 返回 null
        WMS->>WMS: 释放 outSurfaceControl 行 2760 起
    end
    WMS-->>Session: 返回 out 值
```

**看图要点**：`createSurfaceControl` 必须早于 `performSurfacePlacement`，否则没有 Surface 时布局会被跳过；`RELAYOUT_RES_SURFACE_CHANGED` 只在原本没有 Surface 时置位。

**自测问题**：
- 如果 `createSurfaceLocked` 返回 null，App 会收到什么？（提示：行 2760 起释放 `outSurfaceControl` 并打错误日志，App 侧 Surface 无效。）
- 为什么 `mHasSurface` 的判断要放在创建之前？（提示：区分「首次创建」与「重建」的 result 位。）

---

## Stage 3：WindowStateAnimator.createSurfaceLocked——一个窗口的图层参数

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowStateAnimator.java` 行 **296-380**。

**先看什么（带着问题）**：
1. 已经有 `mSurfaceController` 时会怎样？
2. 创建前把 `mHasSurface` 设成什么？为什么先设 false？
3. 哪些窗口属性会变成 `SurfaceControl` 的 flags？
4. 真正 `new WindowSurfaceController` 是哪一行？之后还做了什么？

**答案要点（读完核对）**：
1. 行 296 入口；行 298-300 若 `mSurfaceController != null` 直接复用，保证幂等。
2. 行 303 `w.setHasSurface(false)`，行 307 `resetDrawState()`——先进入「无可用 Surface」状态，防止并发路径误用旧图层。
3. 行 311 `flags = SurfaceControl.HIDDEN`；行 314-316 安全窗口加 `SECURE`；行 318-320 圆角覆盖层加 `SKIP_SCREENSHOT`。
4. 行 335 `mSurfaceController = new WindowSurfaceController(attrs.getTitle().toString(), format, flags, this, attrs.type)`；行 340 `w.setHasSurface(true)`；行 343 `w.mInputWindowHandle.forceChange()` 让输入信息重新写到新 Surface。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant WSA as WindowStateAnimator
    participant W as WindowState
    participant WSC as WindowSurfaceController
    participant IN as InputWindowHandle
    WSA->>WSA: createSurfaceLocked 行 296
    alt mSurfaceController 非空
        WSA-->>WSA: 直接复用返回 行 298-300
    end
    WSA->>W: setHasSurface false 行 303
    WSA->>W: resetDrawState 行 307
    WSA->>WSA: flags 初始 SurfaceControl.HIDDEN 行 311
    opt 安全窗口
        WSA->>WSA: flags 加 SECURE 行 314-316
    end
    opt 圆角覆盖层
        WSA->>WSA: flags 加 SKIP_SCREENSHOT 行 318-320
    end
    WSA->>WSC: new WindowSurfaceController 行 335
    WSA->>W: setHasSurface true 行 340
    WSA->>IN: forceChange 行 343
```

**看图要点**：已有控制器直接复用保持幂等，创建前先把 `mHasSurface` 置 false 防止误用旧图层，建好后立刻 `forceChange` 让输入信息重写到新 Surface。

**自测问题**：
- 为什么安全窗口要加 `SECURE`？（提示：禁止截屏/录屏把内容带出。）
- `forceChange()` 和 06 专题的输入刷新是什么关系？（提示：图层换了，输入信息必须重写。）

---

## Stage 4：WindowSurfaceController——图层父子关系与 BLAST 开关

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowSurfaceController.java` 行 **79-110**。

**先看什么（带着问题）**：
1. 新图层的 parent 是谁？为什么必须挂在窗口自己的 SurfaceControl 下？
2. Builder 上除了 name/format/flags，还写了哪些 metadata？
3. `useBLAST` 由哪两个条件共同决定？
4. 满足 BLAST 时调了哪个 Builder 方法？

**答案要点（读完核对）**：
1. 行 79 构造；行 91 `win.makeSurface()` 起链式配置，行 92 `.setParent(win.getSurfaceControl())`——窗口图层挂在 `WindowState` 的 SurfaceControl 下，保证移动/裁剪/动画沿层级传播。
2. 行 96-99 写入 `METADATA_WINDOW_TYPE`、`METADATA_OWNER_UID`、`METADATA_OWNER_PID` 与 `setCallsite("WindowSurfaceController")`，供 SF 统计与调试定位。
3. 行 101 `final boolean useBLAST = mService.mUseBLAST && ((win.getAttrs().privateFlags & PRIVATE_FLAG_USE_BLAST) != 0);`——**全局开关 + 窗口私有标志**同时满足才走 BLAST。
4. 行 101-106 区间 `if (useBLAST) b.setBLASTLayer();` 然后 `mSurfaceControl = b.build()`。BLAST 图层由 SF 侧用 BLAST 队列消费 buffer；非 BLAST 仍走传统 BufferQueue。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant WSC as WindowSurfaceController
    participant B as SurfaceControl.Builder
    participant W as WindowState
    WSC->>W: makeSurface 行 91
    WSC->>B: setParent win.getSurfaceControl 行 92
    WSC->>B: 写 METADATA_WINDOW_TYPE 与 OWNER_UID 与 OWNER_PID 行 96-99
    WSC->>B: setCallsite WindowSurfaceController
    WSC->>WSC: 计算 useBLAST 行 101 全局开关与 PRIVATE_FLAG_USE_BLAST
    alt useBLAST 为真
        WSC->>B: setBLASTLayer
    end
    WSC->>B: build 行 101-106
    B-->>WSC: 返回 mSurfaceControl
    Note over WSC: 非 BLAST 仍走传统 BufferQueue
```

**看图要点**：新图层挂在窗口自己的 SurfaceControl 下保证层级传播，`useBLAST` 由全局开关与窗口私有标志共同决定，缺一不可。

**自测问题**：
- 为什么 BLAST 要做成「开关 + 私有标志」而不是全量强制？（提示：兼容旧 App / 旧路径，便于回退。）
- `mUseBLAST` 的值从哪读？（提示：WMS 行 1264 读 Settings.Global，见 Stage 6。）

---

## Stage 5：App 侧 BLASTBufferQueue——何时 update、何时重建

**打开**：
- `源码根目录\frameworks\base\core\java\android\view\ViewRootImpl.java` 行 **2177-2201**；
- `源码根目录\frameworks\base\graphics\java\android\graphics\BLASTBufferQueue.java` 行 **27-75**、行 **127-129**、行 **177-179**。

**先看什么（带着问题）**：
1. 同一个 SurfaceControl 只是尺寸变了，会不会重建队列？
2. 什么情况下必须 `destroy` + `new`？
3. `createSurface()` 与 `transferFrom` 各做什么？
4. `BLASTBufferQueue` 的 Java 类负责什么、不负责什么？

**答案要点（读完核对）**：
1. 行 2177 `updateBlastSurfaceIfNeeded()`；行 2182 `mBlastBufferQueue.isSameSurfaceControl(mSurfaceControl)` 为真时，行 2183-2185 只 `update(sc, width, height, format)` 并返回——旋转/改尺寸不重建。
2. 只有 SurfaceControl 真换了（窗口重建）才走行 2192 `destroy()`、行 2194 `new BLASTBufferQueue(...)`；注释写明要重置 BQ/BBQ 状态。
3. 行 2197 `createSurface()` 拿到 `Surface`，行 2200 `mSurface.transferFrom(blastSurface)` 把它桥接成 App 的绘制入口；注释强调只在 Surface 变了才 transfer，避免 generation ID 自增导致 EGL 资源重建。
4. `BLASTBufferQueue.java` 行 27 类声明；行 54 带尺寸的构造器；行 72 `createSurface()` 直接走 `nativeGetSurface`（行 73）；行 127 `update` 走 `nativeUpdate`（行 128）；行 177 `isSameSurfaceControl` 走 native 比较。**Java 层是壳，队列实现在 `frameworks/native/libs/gui/BLASTBufferQueue.cpp`**。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant VR as ViewRootImpl
    participant SC as SurfaceControl
    participant BBQ as BLASTBufferQueue
    participant S as Surface
    VR->>VR: updateBlastSurfaceIfNeeded 行 2177
    alt isSameSurfaceControl 为真 行 2182
        VR->>BBQ: update sc width height format 行 2183-2185
        Note over VR: 尺寸或旋转变化不重建
    else SurfaceControl 换了
        VR->>BBQ: destroy 旧队列 行 2192
        VR->>BBQ: new BLASTBufferQueue 行 2194
        VR->>BBQ: createSurface 走 nativeGetSurface 行 2197 与 72-73
        BBQ-->>VR: 返回 blastSurface
        VR->>S: mSurface.transferFrom blastSurface 行 2200
    end
    VR->>VR: 标记需要重新绑定渲染入口
    Note over BBQ: Java 层是壳 队列实现在 native BLASTBufferQueue.cpp
```

**看图要点**：同 SurfaceControl 只 `update` 不重建，只有真正换了 Control 才 `destroy` 后新建 BBQ，并且只在 Surface 变化时 `transferFrom` 以免 generation ID 自增。

**自测问题**：
- 分屏拖动改变窗口大小，BBQ 会重建吗？（提示：行 2182 的同 Control 判定。）
- 为什么 `transferFrom` 会导致 EGL 资源重建？（提示：Surface generation ID 变化。）

---

## Stage 6：销毁与验证——谁先 release，如何用 dump 确认

**打开**：
- `ViewRootImpl.java` 行 **2235-2252**；
- `WindowSurfaceController.java` 行 **137-160**；
- `WindowManagerService.java` 行 **670 / 1264 / 5766**（BLAST 开关读取）。

**先看什么（带着问题）**：
1. App 侧销毁顺序是什么？先释放 Surface 还是先销毁 BBQ？
2. WMS 侧 `destroy` 接收什么参数？为什么不直接 `release()`？
3. `mUseBLAST` 的默认值从哪个 Settings 键来？
4. 怎么确认某个窗口当前有没有 Surface？

**答案要点（读完核对）**：
1. 行 2235 `destroySurface()`：行 2240 `mSurface.release()`、行 2241 `mSurfaceControl.release()`，行 2243-2245 `mBlastBufferQueue.destroy()` 并置 null，行 2248-2250 清 `ThreadedRenderer` 的 SurfaceControl/BBQ。
2. 行 137 `WindowSurfaceController.destroy(SurfaceControl.Transaction t)`——销毁也走事务，保证与同帧其它图层变更原子生效；行 142 `t.remove(mSurfaceControl)`，行 147-148 复位显示状态并置空引用，异常只记日志。
3. WMS 行 670 `final boolean mUseBLAST;`，行 1264-1265 `mUseBLAST = Settings.Global.getInt(resolver, Settings.Global.DEVELOPMENT_USE_BLAST_ADAPTER_VR, 1) == 1`（默认开）；行 5766 的 getter 供 `WindowSurfaceController` 行 101 使用。
4. 验证命令：
```bash
adb shell dumpsys SurfaceFlinger --list | grep -i <窗口名>
adb shell dumpsys window windows | grep -iE "Window\{|mHasSurface"
adb shell settings get global use_blast_adapter_vr   # 常量 DEVELOPMENT_USE_BLAST_ADAPTER_VR 的键值，对应 WMS 行 1264
```
- `mHasSurface=true` 但 SF 列表里没有对应 layer，说明图层已销毁或事务未提交。
- 若怀疑 BLAST 事务挂起，看 `dumpsys SurfaceFlinger --timestats` 与 `BLASTSyncEngine` 相关日志。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant VR as ViewRootImpl
    participant S as Surface
    participant SC as SurfaceControl
    participant BBQ as BLASTBufferQueue
    participant WSC as WindowSurfaceController
    participant adb as adb shell
    participant WMS as WindowManagerService
    participant SF as SurfaceFlinger
    VR->>S: mSurface.release 行 2240
    VR->>SC: mSurfaceControl.release 行 2241
    VR->>BBQ: destroy 并置 null 行 2243-2245
    VR->>VR: 清 ThreadedRenderer 引用 行 2248-2250
    WSC->>WSC: destroy t 行 137
    WSC->>SC: t.remove mSurfaceControl 行 142
    WSC->>WSC: 复位显示状态置空引用 行 147-148
    adb->>WMS: dumpsys window windows grep mHasSurface
    WMS-->>adb: mHasSurface 状态 行 303 与 340
    adb->>SF: dumpsys SurfaceFlinger --list grep 窗口名
    SF-->>adb: 图层列表
    adb->>WMS: settings get global use_blast_adapter_vr
    WMS-->>adb: 默认值 1 对应 行 1264-1265
    Note over adb: mHasSurface 为 true 但 SF 无图层说明已销毁或事务未提交
```

**看图要点**：App 侧先断开绘制入口再拆队列，WMS 侧销毁走事务与同帧变更原子生效；验证时用 `mHasSurface` 与 SF 图层列表交叉确认，并可查 `use_blast_adapter_vr` 确认 BLAST 开关。

**自测问题**：
- 为什么 App 侧先 release Surface 再 destroy BBQ？（提示：先断开绘制入口，再拆队列。）
- WMS 销毁为什么要带 `Transaction`？（提示：与同帧图层变更一起提交，避免闪一下。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **SurfaceControl 与 Surface 分属两侧**：`SurfaceControl` 由 WMS 创建（Stage 2/3），`Surface` + `BLASTBufferQueue` 由 App 在 `ViewRootImpl` 创建（Stage 5）。把两者都说成「WMS 创建 Surface」是常见错误。
2. **`mUseBLAST` 是双条件**：全局 Settings 开关（WMS 行 1264）+ 窗口 `PRIVATE_FLAG_USE_BLAST`（WSC 行 101），缺一不可。
3. **同 Control 只 update，换 Control 才重建**：判定在 `ViewRootImpl` 行 2182，实现依据在 `BLASTBufferQueue` 行 177。
4. **`RELAYOUT_RES_SURFACE_CHANGED` 的语义**：不是「尺寸变了」，而是「SurfaceControl 换了」（WMS 行 2745-2746）。
5. **创建必须早于布局**：WMS 行 2516 的注释说明，没有 Surface 时 `isGoneForLayout()` 为 true，会跳过布局。
6. **BLAST Sync 是另一条路径**：本基线 WMS 行 672 有 `mUseBLASTSync = true`，行 2652 按 `win.useBLASTSync()` 分支；`WindowStateAnimator` 行 443 `isInBlastSync()`、行 254 `merge(postDrawTransaction)`。不要把它和「BLASTBufferQueue」混为一谈。
7. **native 边界**：`BLASTBufferQueue.java` 全部方法最终进 `native*`；队列如何合并事务、如何与 frameNumber 绑定，属于 `libs/gui` + SF，本文只到 Java 接口。
8. **行号风险点**：本基线 `ViewRootImpl` 与社区 Android 13 代码基本一致，但 `WindowSurfaceController` 构造函数在行 79（部分文章写 78），以本文为准。
9. **本基线 BLAST 默认开启**：`use_blast_adapter_vr` 默认值为 1（WMS 行 1264-1265），绝大多数窗口会走 BLAST 分支；不要把 BLAST 当可选实验特性，排查时优先按 BLAST 路径看。

---

## 通关标准

- 能讲出主链：**ViewRootImpl.relayoutWindow → Session.relayout → WMS.relayoutWindow → createSurfaceControl → WindowStateAnimator.createSurfaceLocked → new WindowSurfaceController（可能 setBLASTLayer）→ 回填 SurfaceControl → App new BLASTBufferQueue → createSurface → transferFrom → 绘制入队**。
- 能指出关键分支：`mHasSurface` 与 result 位（行 2745）、`useBLAST` 双条件（行 101）、同 Control update vs 换 Control 重建（行 2182）、销毁走事务（WSC 行 137）。
- 能回答全部自测问题，尤其是「SurfaceControl 谁创建、Surface 谁创建」。
- 能用 Stage 6 的命令确认窗口 Surface 是否存在。

---

## 回到专题

读完回到 [`窗口Surface生命周期与BLAST.md`](../07_surface_lifecycle/窗口Surface生命周期与BLAST.md)：

- 第 1.4 节「角色与对象总图」——用 Stage 2/4/5 的实际代码把图上的箭头一一对应。
- 第 2.1-2.6 节——逐段对照本文 Stage 1-5；专题 2.6 的 `ViewRootImpl` 行号（2177-2201、2194、2200）本文已复核一致。
- 第 3.1 节「首次创建 Surface 时序」与 3.2「一帧绘制与事务提交」——重点看两次跨进程/跨 native 的分界。
- 第 4 章 Q1-Q10——重点用 Q1（谁创建）、Q2（BLAST 为什么取代 BufferQueue）、Q4（尺寸变化是否重建）、Q8（mUseBLAST 来源）自测。
- 第 6 章「边界说明」——确认 native BLAST 队列与 SF 的职责边界。
- 第 8.3 节「版本差异」——对照本文卡点 6/7。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
