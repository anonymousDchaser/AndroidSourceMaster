# Demo 09：安全显示与防截屏（DRM / Secure Layer / 受保护合成）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应：`sf/07` 案例 7「安全显示（DRM / Secure layer / 防截屏）」
> 落地方式：WMS 策略注入（Java 补丁）+ SF 采集审计（C++ 补丁）+ 应用侧 API
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 平台分支）
> 一句话：`FLAG_SECURE` 不是开关，而是一条从 **LayoutParams 位标志** 流到 **SF 图层标志**、再分流到 **HWC 合成与截屏路径** 的链路；任何一环漏了，防截屏就是纸糊的。

---

## 一、场景与需求

### 1.1 手机与车机双视角

| 场景 | 典型载体 | 诉求 | 失守后果 |
|---|---|---|---|
| 金融/密码输入 | 银行、支付、锁屏 PIN | 界面不进截图/录屏 | 密码泄露、被远程协助抓屏 |
| 聊天隐私 | IM 阅后即焚图 | 禁止或可感知 | 隐私扩散 |
| DRM 视频 | 长视频、Netflix | 解密帧不可被任何进程读走 | 版权方撤销授权 |
| 车机仪表 | ADAS 告警、车速 | 不被中控截屏服务波及 | 功能安全风险 |
| 车机中控 | 娱乐导航、支付码 | 防截屏 | 支付码泄露 |
| 后排娱乐 | DRM 播放 | secure + 受保护 buffer | 版权违规 |
| DVR | 预览 / 回放 | 写盘允许、预览被录屏禁止 | 两方向冲突，最易做错 |
| 手机投屏车机 | VirtualDisplay + 编码 | 非安全输出必须挡住 secure 层 | 内容外泄 |

验收逻辑很直接：**用户按截屏键，图里不能有敏感像素**；录屏、投屏、无障碍抓屏、第三方 VNC 同理。

最典型的翻车是**中控防住了、副屏和投屏没防住**。`FLAG_SECURE` 保护的是图层，图层能被 mirror 到另一个 Display，漏不漏取决于那块 Display 的 `isSecure`。

### 1.2 痛点

1. 只知道"加个 `FLAG_SECURE`"，不知道 WMS 里还会被 `DevicePolicyCache` 二次改写。
2. 分不清 `LayoutParams.FLAG_SECURE` 与 `Display.FLAG_SECURE`（同名、方向相反）。
3. 以为截屏结果是黑块，实际 AOSP 是**整个请求失败**（`PERMISSION_DENIED`），截屏 App 直接报错。
4. 以为 `setSecure` 能防读回，其实防读回的是 `setProtected`。
5. 多屏/投屏漏防，很多团队从没验证过；想"只遮屏幕中间一块"，但粒度是整个 Window/Surface。

### 1.3 验收指标（可量化）

| 编号 | 指标 | 判定口径 | 目标 |
|---|---|---|---|
| A1 | 截屏泄露像素 | `screencap` 结果在 secure bounds 内非黑像素计数 | 0（请求失败也算通过） |
| A2 | 录屏泄露帧 | 录屏 60s 逐帧检测 | 0 帧 |
| A3 | 投屏泄露 | 镜像到副屏后同 A1 | 0 |
| A4 | DRM 帧率 | TimeStats `present2present` 直方图 | 1080p60 掉帧率 < 1% |
| A5 | 合成开销 | 开关前后 RenderEngine 段 P50 差值 | < 1.5 ms/帧 |
| A7 | 策略生效时延 | 下发到全窗口 secure 位更新 | < 200 ms |
| A8 | 回退一致性 | 关属性后与原生行为对比 | 100% |

A4/A5 必须做：secure 会改变合成路径，不量化就会"为了安全把车机 UI 卡成 PPT"。

### 1.4 需求拆解

```mermaid
graph TD
    REQ["安全显示需求"]
    REQ --> R1["按窗口防截屏"]
    REQ --> R2["按包名强制策略"]
    REQ --> R3["录屏与投屏排除"]
    REQ --> R4["DRM 受保护播放"]
    REQ --> R5["可回退与可观测"]
    R1 --> H1["WMS isSecureLocked"]
    R2 --> H2["WMS 策略注入点"]
    R3 --> H3["Display isSecure 判定"]
    R4 --> H4["MediaCodec 受保护 surface"]
    R5 --> H5["属性开关与审计计数"]
```

五个分支对应第五节的五块代码。

---

## 二、AOSP 原生实现全景

### 2.1 先分清三个 SECURE

| 常量 | 定义（已核实） | 取值 | 作用对象 | 语义 |
|---|---|---|---|---|
| `WindowManager.LayoutParams.FLAG_SECURE` | `WindowManager.java` 行 1876 | `0x00002000` | 一个 Window | 该窗口内容不得进截图/录屏 |
| `Display.FLAG_SECURE` | `Display.java` 行 214 | `1 << 1` = 2 | 一个 Display | **该 Display 可信**，可显示 secure 内容（是"允许"不是"禁止"） |
| `DisplayManager.VIRTUAL_DISPLAY_FLAG_SECURE` | `DisplayManager.java` 行 231 | `1 << 2` = 4 | 一个 VirtualDisplay | 虚拟屏标记为安全，可承载 DRM |

两个 `FLAG_SECURE` 名字一样、方向相反：前者是**对内容的限制**（不许被拍），后者是**对显示器的信任声明**。SF 里对应 `Layer::isSecure()` 与 `DisplayDevice::isSecure()`，合成判定就是二者的组合：

```mermaid
graph LR
    A["Layer isSecure 真"]
    B["Display isSecure 真"]
    C["HWC 直接合成"]
    D["强制 Client 合成"]
    E["DRM buffer 例外"]
    A --> B
    B --> C
    A --> D
    D --> E
```

**安全是"图层属性"与"输出属性"的笛卡尔积，不是单一开关。**

### 2.2 端到端调用链

```mermaid
sequenceDiagram
    participant APP as 应用进程
    participant VRI as ViewRootImpl
    participant WMS as WindowManagerService
    participant WS as WindowState
    participant WSC as WindowSurfaceController
    participant TX as SurfaceControl事务
    participant SF as SurfaceFlinger
    participant HWC as 硬件合成器
    participant CAP as 截屏或录屏服务

    APP->>VRI: addFlags FLAG_SECURE 后 relayout
    VRI->>WMS: relayoutWindow 携带新 flags
    WMS->>WS: 读 mAttrs.flags 判定位标志
    WMS->>WSC: setSecure true
    WSC->>TX: Transaction setSecure
    TX->>SF: setClientStateLocked 写入 eLayerSecure
    SF->>SF: Layer isSecure 置位并向上继承
    SF->>HWC: 安全输出走 Device 合成
    CAP->>SF: captureDisplay
    SF-->>CAP: 检测到 secure 层返回 PERMISSION_DENIED
```

链上 6 个可注入点，第五节改 2 个，其余只观测。

### 2.3 源码片段 1：flag 定义与文档承诺

```java
// frameworks/base/core/java/android/view/WindowManager.java 行 1866-1880
        /** Window flag: turn on dithering when compositing this window to
         *  the screen.
         * @deprecated This flag is no longer used. */
        @Deprecated
        public static final int FLAG_DITHER             = 0x00001000;

        /** Window flag: treat the content of the window as secure, preventing
         * it from appearing in screenshots or from being viewed on non-secure
         * displays.
         *
         * <p>See {@link android.view.Display#FLAG_SECURE} for more details about
         * secure surfaces and secure displays.
         */
        public static final int FLAG_SECURE             = 0x00002000;
```

两个信息量极大的措辞：**"preventing it from appearing in screenshots"** 说的是"不出现在截图里"，没说变黑块；**"or from being viewed on non-secure displays"** 是第二重保护，也是车机多屏场景的官方依据。它是普通 `int` 常量，判断必须写 `(flags & FLAG_SECURE) != 0`。

### 2.4 源码片段 2：唯一的判定源与推送时机

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 2143-2150
    boolean isSecureLocked() {
        if ((mAttrs.flags & WindowManager.LayoutParams.FLAG_SECURE) != 0) {
            return true;
        }
        return !DevicePolicyCache.getInstance().isScreenCaptureAllowed(mShowUserId);
    }
```

**这 8 行是全系统唯一的 secure 判定源**：窗口自带 `FLAG_SECURE`，或设备策略禁止截屏（MDM/EMM 下发的 `DevicePolicyManager`）。企业管控的"全局禁截屏"走同一标志位，不需要改 SF。

关键点：**它是方法不是字段**，调用时实时计算，所以策略变化后只需触发一次刷新即可——这留了天然注入点。推送在 WMS 的 relayout 分支：

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 2459-2461
            if ((flagChanges & FLAG_SECURE) != 0 && winAnimator.mSurfaceController != null) {
                winAnimator.mSurfaceController.setSecure(win.isSecureLocked());
            }
```

**坑**：只在 flag 变化时推送。窗口 flag 没变、设备策略变了，这条路径不执行。AOSP 的补偿入口：

```java
// frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java 行 646-652
    void refreshSecureSurfaceState() {
        forAllWindows((w) -> {
            if (w.mHasSurface) {
                w.mWinAnimator.setSecureLocked(w.isSecureLocked());
            }
        }, true /* traverseTopToBottom */);
    }
```

**这就是做策略下发时应当复用的官方 API**，不用自己写遍历，也不会漏窗口。

### 2.5 源码片段 3：WMS 到 SurfaceControl 的翻译层

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowSurfaceController.java 行 210-231
    void setSecure(boolean isSecure) {
        ProtoLog.i(WM_SHOW_TRANSACTIONS, "SURFACE isSecure=%b: %s", isSecure, title);

        if (mSurfaceControl == null) {
            return;
        }
        if (SHOW_LIGHT_TRANSACTIONS) Slog.i(TAG, ">>> OPEN TRANSACTION setSecureLocked");
        mService.openSurfaceTransaction();
        try {
            getGlobalTransaction().setSecure(mSurfaceControl, isSecure);

            final DisplayContent dc = mAnimator.mWin.mDisplayContent;
            if (dc != null) {
                dc.refreshImeSecureFlag(getGlobalTransaction());
            }
        } finally {
            mService.closeSurfaceTransaction("setSecure");
            if (SHOW_LIGHT_TRANSACTIONS) Slog.i(TAG, "<<< CLOSE TRANSACTION setSecureLocked");
        }
    }
```

1. **`mSurfaceControl == null` 直接返回** —— 允许窗口还没创建 Surface 时被调用，不崩。这是策略刷新能无脑遍历所有窗口的前提。
2. **`getGlobalTransaction()`** —— secure 变更与同批次布局/透明度原子提交，不会出现"窗口已显示但 secure 未生效"的竞态。
3. **`dc.refreshImeSecureFlag(...)`** —— 输入法是特例：IME Surface 归 DisplayContent 的 IME 容器，目标窗口变 secure 时必须跟随，否则密码键盘会被截走。

**第 3 点是整条链最容易被绕过的地方**：某些定制删了 IME 刷新，就会出现"主界面防住了、输入法没防住"的经典漏洞。

### 2.6 源码片段 4：Java 到 native 的最后一跳

```java
// frameworks/base/core/java/android/view/SurfaceControl.java 行 3386-3401
        /**
         * Sets the security of the surface.  Setting the flag is equivalent to creating the
         * Surface with the {@link #SECURE} flag.
         * @hide
         */
        public Transaction setSecure(SurfaceControl sc, boolean isSecure) {
            checkPreconditions(sc);
            if (isSecure) {
                nativeSetFlags(mNativeObject, sc.mNativeObject, SECURE, SECURE);
            } else {
                nativeSetFlags(mNativeObject, sc.mNativeObject, 0, SECURE);
            }
            return this;
        }
```

`nativeSetFlags(t, sc, mask, value)` 的语义是 `newFlags = (oldFlags & ~mask) | value`：置位传 `(SECURE, SECURE)`，清位传 `(0, SECURE)`，其它位不受影响。

`SECURE` 在行 526 是 `0x00000080`，一路投影到 `LayerState.h` 行 132 的 `eLayerSecure = 0x80`，再在 `Layer.cpp` 行 112 被翻译成 layer flags（`if (args.flags & ISurfaceComposerClient::eSecure) layerFlags |= layer_state_t::eLayerSecure;`）。

**三处 0x80 是同一个位在不同层的投影**。哪一层改了数值没同步，secure 就静默失效——排查"加了 FLAG_SECURE 还能截图"时第一个要核对的东西。

`Builder.setSecure`（行 1337）与 `Transaction.setSecure`（行 3391）：前者创建期一次性设置，后者运行期可反复切换。车机"倒车时临时禁止预览被录屏"必须用后者。

### 2.7 源码片段 5：采集路径如何排除 secure 层

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 7946-7976
    traverseLayers([&](Layer* layer) {
        captureResults.capturedSecureLayers =
                captureResults.capturedSecureLayers || (layer->isVisible() && layer->isSecure());
    });

    const bool useProtected = buffer->getUsage() & GRALLOC_USAGE_PROTECTED;

    // We allow the system server to take screenshots of secure layers for
    // use in situations like the Screen-rotation animation and place
    // the impetus on WindowManager to not persist them.
    if (captureResults.capturedSecureLayers && !canCaptureBlackoutContent) {
        ALOGW("[SurfaceFlinger] FB is protected: PERMISSION_DENIED");
        return ftl::yield<FenceResult>(base::unexpected(PERMISSION_DENIED)).share();
    }

    captureResults.buffer = buffer->getBuffer();
    auto dataspace = renderArea.getReqDataSpace();
    auto parent = renderArea.getParentLayer();
    auto renderIntent = RenderIntent::TONE_MAP_COLORIMETRIC;
    auto sdrWhitePointNits = DisplayDevice::sDefaultMaxLumiance;
    auto displayBrightnessNits = DisplayDevice::sDefaultMaxLumiance;
```

**这段推翻了"截屏会得到黑块"的流行说法**：先遍历 RenderArea 覆盖的所有可见图层，任一 `isSecure()` 为真则 `capturedSecureLayers = true`；调用方若无"可拍黑屏内容"权限（`canCaptureBlackoutContent`），**整个请求直接 `PERMISSION_DENIED`**。检查在渲染**之前**，根本没走到画图，所以不可能是黑块。

`canCaptureBlackoutContent` 来自 `hasCaptureBlackoutContentPermission()`（行 7887 / 7707 调用，实现在行 7485 附近），判定 `AID_GRAPHICS`、`AID_SYSTEM` 或持有 `android.permission.CAPTURE_BLACKOUT_CONTENT`。注释说明了给 system_server 开后门的原因：转屏动画要拍含 secure 层的画面做过渡，责任转嫁 WMS"不要落盘"。

这也解释了第三方截屏 App 遇到 secure 窗口**报错而不是出黑图**，以及 `adb shell screencap` 在锁屏界面失败（走 `ScreenshotClient::captureDisplay`，`screencap.cpp` 行 189，shell 无黑屏权限）。

`captureLayers` 还有更早的闸门：

```cpp
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp 行 7718-7721
        if (!canCaptureBlackoutContent &&
            parent->getDrawingState().flags & layer_state_t::eLayerSecure) {
            ALOGW("[SurfaceFlinger] Attempting to capture secure layer: PERMISSION_DENIED");
            return PERMISSION_DENIED;
        }
```

即便打开 `captureSecureLayers`，父层是 secure 一样被拒。**两层防御，不是一层。**

### 2.8 合成分流与继承语义

`Layer::isSecure()`（`Layer.cpp` 行 745-753）会**向上继承**：子层没标 secure，但 `mDrawingParent` 标了，`p->isSecure()` 返回真——所以**不能靠"给子层清 secure"局部放行**。

合成阶段的判定在 `OutputLayer::updateCompositionState`：

```cpp
// frameworks/native/services/surfaceflinger/CompositionEngine/src/OutputLayer.cpp 行 309-312
        if ((layerFEState->isSecure && !outputState.isSecure) ||
            (state.bufferTransform & ui::Transform::ROT_INVALID)) {
            state.forceClientComposition = true;
        }
```

**secure 层在非安全输出上强制 Client（GPU）合成，永远不下发 HWC。** HWC overlay 通道拿不到这层内容，录屏/投屏依赖的显示通路自然拿不到。

DRM 还有第二重：`Output::updateProtectedContentState`（`Output.cpp` 行 1259-1279）仅在输出 `isSecure` 且 RenderEngine 支持受保护内容时，才为 `hasProtectedContent` 图层切到受保护上下文与受保护 back buffer（行 1263-1274），输出变非安全立刻 `useProtectedContext(false)`（行 1275）。受保护 buffer 在非受保护上下文里根本采不到样——画不出来是"物理上读不到"，不是"画成黑色"。

最后一道在 `Layer.cpp` 行 2500-2503：`!displayIsSecure && isSecure()` 时给窗口信息打 `DROP_INPUT`。注释原文写着 "blacked out on a display"——这是 AOSP 唯一承认"变黑"的地方，且只发生在"投到非安全 Display"这个场景，不是普通截屏，排错时必须分清。

---

## 三、原生能力边界

### 3.1 能做

| 能力 | 依据 |
|---|---|
| 单窗口整窗防截屏/录屏 | `isSecureLocked` → `Layer::isSecure` → `captureScreenCommon` 拒绝 |
| 企业策略全局禁截屏 | `isSecureLocked` 第二个 return 读 `DevicePolicyCache` |
| 输入法跟随目标窗口保护 | `WindowSurfaceController.setSecure` → `refreshImeSecureFlag`（行 223） |
| secure 层不上 HWC | `OutputLayer.cpp` 行 309-312 |
| DRM buffer 仅安全输出可采样 | `Output::updateProtectedContentState` 行 1263 |
| 非安全屏丢弃 secure 输入 | `Layer.cpp` 行 2502 |

### 3.2 做不到

1. **做不到部分遮罩**：粒度是 Layer/Window，`eLayerSecure` 是整层布尔量，没有区域概念。
2. **做不到"截屏得黑图"**：原生是 `PERMISSION_DENIED`（行 7965-7968），要黑图得自己做（5.6）。
3. **`setSecure` 不等于防读回**：`Builder.setSecure` 注释（行 1333-1335）明写 "not a complete prevention of readback as `setProtected`"。
4. **防不住物理拍摄**，也防不住 root/内核层读 framebuffer。
5. **不能保证跨 Display 自动安全**：mirror 到非安全 Display 只做"强制 Client 合成 + 丢输入"，若通路 buffer 非受保护，内容仍可能被读走。
6. **不阻止"App 截自己"**：`validateScreenshotPermissions`（行 7490-7505）有 `if (captureArgs.uid == uid) return OK;`。
7. **不提供审计**：只在被拒时打一条 `ALOGW`。

**为什么这样设计**：用"拒绝"而非"黑块"，是因为黑块要 SF 额外做像素填充（GPU 开销 + 分辨率适配），拒绝零成本且语义明确；secure 层强制 Client 合成，是因为 HWC overlay 一旦交给 DPU，输出可能被 writeback 等通路读到，而 GPU 合成后只存在于合成目标，目标是否受保护由 `isSecure` 控制；`isSecureLocked` 查设备策略，则是让 MDM 作为上级策略覆盖下级声明，所以做成"或"而不是独立字段。

---

## 四、定制方案设计与选型

### 4.1 能力矩阵

| 能力 | A 原生 FLAG_SECURE | B 系统策略中心 | C 采集侧黑块 | D DRM 安全通道 |
|---|---|---|---|---|
| 按窗口防截屏 | 是 | 是 | 是 | 是 |
| 按包名强制（App 不配合） | 否 | **是** | 否 | 否 |
| 截屏得黑图而非报错 | 否 | 否 | **是** | 否 |
| 录屏排除 | 是 | 是 | 部分 | 是 |
| DRM 受保护播放 | 否 | 否 | 否 | **是** |
| 审计与上报 | 否 | 部分 | **是** | 部分 |
| 可回退 | 天生 | 属性开关 | 属性开关 | 属性开关 |
| 需改 AOSP | 否 | 是（WMS） | 是（服务侧） | 是（App + 配置） |

### 4.2 成本 / 风险

| 方案 | 改动量 | 性能影响 | 安全风险 | 适用 |
|---|---|---|---|---|
| A | 0 | 0 | 依赖 App 自觉 | 通用基线，必须有 |
| B | 中（1 方法 + 1 刷新调用） | 可忽略 | 策略误判误伤截屏 | 企业管控、车机合规 |
| C | 中高（截屏服务改造） | 一次额外位图分配 | 实现不当反而泄露 | 产品要求黑图 |
| D | 高（App + 编解码 + 显示通路） | 受保护合成有开销 | 配错会黑屏 | 版权内容 |

### 4.3 选定：B 主干 + C 补充，D 独立

B 改动面最小（`isSecureLocked` 加判断 + 复用 `refreshSecureSurfaceState`），天然覆盖所有窗口类型；C 在应用层解决，不动 SF 采集主逻辑；D 是内容保护，语义与防截屏不同，混在一起会让验收口径混乱。

```mermaid
graph TD
    CFG["策略配置 包名清单 属性开关"]
    POL["SecureDisplayPolicy 判定中心"]
    WMS["WMS isSecureLocked"]
    REF["RootWindowContainer 刷新"]
    WSC["WindowSurfaceController"]
    SF["SurfaceFlinger Layer"]
    CAP["截屏代理 黑块合成"]
    AUD["SF 采集审计计数"]
    UP["合规上报通道"]
    CFG --> POL
    POL --> WMS
    POL --> REF
    REF --> WSC
    WMS --> WSC
    WSC --> SF
    SF --> CAP
    SF --> AUD
    AUD --> UP
    CAP --> UP
```

### 4.4 影响面

| 模块 | 文件 | 改动 | 回归点 |
|---|---|---|---|
| WMS 判定 | `WindowState.java` | `isSecureLocked` 加策略分支 | 普通窗口截屏仍可用 |
| WMS 刷新 | `RootWindowContainer.java` | 不改，调现成方法 | 刷新无卡顿、无漏窗 |
| SF 采集 | `SurfaceFlinger.cpp` | 加计数与日志 | 截屏耗时增量 < 0.1 ms |
| 截屏服务 | 新增 Java 类 | 失败转黑图 | 无 secure 层时行为不变 |

**硬约束**：WMS 改动在 system_server，`isSecureLocked` 抛异常会崩窗口系统。策略判定必须"读缓存 + 永不抛异常"，绝不能在里做 IO 或 binder。

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 含义 | 默认 | 回退行为 |
|---|---|---|---|
| `persist.sys.sf.demo.secure_policy` | 启用策略中心 | `0` | 与原生 100% 一致 |
| `persist.sys.sf.demo.secure_blackout` | 截屏失败转黑图 | `0` | 恢复原生报错 |
| `persist.sys.sf.demo.secure_audit` | SF 采集审计 | `0` | 无日志无计数 |
| `persist.sys.sf.demo.secure_pkgs` | 强制 secure 包名 | 空 | 空即不生效 |

统一 `persist.sys.sf.demo.` 前缀，便于 `getprop | grep sf.demo` 一次性核查残留。

### 5.2 Java：策略判定中心（可编译）

```java
// frameworks/base/services/core/java/com/android/server/wm/SecureDisplayPolicy.java
package com.android.server.wm;

import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.Slog;

/** 厂商定制：按包名强制 SECURE。约束：主线程可调用、禁止 IO/binder/加锁、异常不得外抛。 */
public final class SecureDisplayPolicy {
    private static final String TAG = "SecureDisplayPolicy";
    private static final String PROP_ENABLE = "persist.sys.sf.demo.secure_policy";
    private static final String PROP_PKGS = "persist.sys.sf.demo.secure_pkgs";

    private SecureDisplayPolicy() {}

    /** 该包名是否强制 secure，任何异常返回 false。 */
    static boolean isForceSecure(String packageName) {
        if (!SystemProperties.getBoolean(PROP_ENABLE, false) || TextUtils.isEmpty(packageName)) {
            return false;
        }
        try {
            for (String p : SystemProperties.get(PROP_PKGS, "").split(",")) {
                if (packageName.equals(p.trim())) {
                    return true;
                }
            }
        } catch (Throwable t) {
            // 主线程安全第一：策略失败绝不拖垮窗口系统
            Slog.w(TAG, "isForceSecure failed, fallback to false", t);
        }
        return false;
    }
}
```

- **调用频率**：只在 relayout / 可见性变化时调用，不是每帧，每次 split 一个短字符串可接受；嫌贵可加 volatile 缓存，但要处理缓存失效时机。
- **`catch (Throwable)` 不是偷懒**：该方法在 WMS 锁内调用，抛异常会击穿窗口事务，用户看到"桌面重启"。宁可策略失效也不能崩。
- **不做文件监听**：车机策略通常由 `Settings.Global` 或厂商 agent 下发，`setprop` 触发即可，避免 system_server 里加 FileObserver 的 fd 与线程负担。

### 5.3 WMS 补丁：接进唯一判定源

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/WindowState.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/WindowState.java
@@ -2143,9 +2143,15 @@
     boolean isSecureLocked() {
         if ((mAttrs.flags & WindowManager.LayoutParams.FLAG_SECURE) != 0) {
             return true;
         }
+        // 厂商定制：按包名强制 secure（persist.sys.sf.demo.secure_policy 控制）
+        // 此处位于 WMS 锁内，isForceSecure 必须无锁无 IO 且不抛异常
+        if (SecureDisplayPolicy.isForceSecure(mAttrs.packageName)) {
+            return true;
+        }
         return !DevicePolicyCache.getInstance().isScreenCaptureAllowed(mShowUserId);
     }
```

**为什么改这里而不是 relayout**：`isSecureLocked` 有 6 处调用者（窗口信息填充、IME 判定、全量刷新等），改一处全部受益；改 relayout 只能覆盖"用户主动改 flag"，策略下发时不会触发。

### 5.4 策略下发后的全量刷新

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java
// 新增：供策略中心调用的入口（由 SettingsObserver 或厂商 agent 触发）
    void onSecurePolicyChanged() {
        synchronized (mGlobalLock) {
            mRoot.refreshSecureSurfaceState();   // 行 646 已核实的官方方法
            requestTraversal();                   // 触发事务提交
        }
    }
```

`mRoot` 是 `RootWindowContainer`；`requestTraversal()` 保证 transaction 被提交，否则只改了 Java 侧状态。方式一还需一个轻量监听（如 `SystemProperties.addChangeCallback`），回调里不要做重活。

```bash
# 方式一：setprop 后由 agent 广播触发（推荐，无需轮询）
adb shell setprop persist.sys.sf.demo.secure_pkgs com.example.bank,com.example.pay

# 方式二：注册 Settings.Global 观察者
adb shell settings put global vendor_secure_pkgs com.example.bank
```

### 5.5 C++ 补丁：SF 采集侧审计

原生只有一条 `ALOGW`，合规审计拿不到"谁在何时试图截 secure 屏"。补原子计数：

```diff
--- a/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
+++ b/frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp
@@ -7953,6 +7953,22 @@
     traverseLayers([&](Layer* layer) {
         captureResults.capturedSecureLayers =
                 captureResults.capturedSecureLayers || (layer->isVisible() && layer->isSecure());
     });
 
+    // 厂商定制：secure 采集审计（persist.sys.sf.demo.secure_audit 控制）
+    // 只做观测，不改变任何安全判定
+    if (captureResults.capturedSecureLayers) {
+        static std::atomic<uint64_t> sSecureCaptureAttempts{0};
+        const uint64_t attempts = sSecureCaptureAttempts.fetch_add(1) + 1;
+        if (base::GetBoolProperty("persist.sys.sf.demo.secure_audit", false)) {
+            const int32_t callingUid = IPCThreadState::self()->getCallingUid();
+            ALOGW("[SecureAudit] secure capture attempt #%" PRIu64
+                  " uid=%d allowed=%d",
+                  attempts, callingUid, canCaptureBlackoutContent ? 1 : 0);
+        }
+    }
+
     const bool useProtected = buffer->getUsage() & GRALLOC_USAGE_PROTECTED;
```

- **`static std::atomic`**：`renderScreenImpl` 可能被多个 binder 线程并发进入，原子计数无需加锁，也不污染类定义（diff 小、回退容易）。
- **位置在遍历之后、拒绝之前**："被拒"和"被放行"都能记到，才能评估"有多少次合法截屏被 secure 挡住"。
- **属性判定包住 ALOGW**：计数永远累加（零成本），日志受属性控制。

若编译报 `atomic` 未声明补 `#include <atomic>`；`PRIu64` 需要 `inttypes.h`（该文件通常已有）。

### 5.6 Java：截屏代理（把报错变成黑图）

原生返回 `PERMISSION_DENIED` 后，`SurfaceControl.captureDisplay(DisplayCaptureArgs)`（行 2498）返回 `null`。产品要求"截屏成功但敏感区域黑"就在这里补：

```java
// frameworks/base/services/core/java/com/android/server/wm/SecureScreenshotProxy.java
package com.android.server.wm;

import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.os.SystemProperties;
import android.util.Slog;
import android.view.SurfaceControl;

/** 厂商定制：截屏失败时合成黑图；仅当 persist.sys.sf.demo.secure_blackout=1 生效。 */
final class SecureScreenshotProxy {
    private static final String TAG = "SecureScreenshotProxy";
    private static final String PROP_BLACKOUT = "persist.sys.sf.demo.secure_blackout";

    /** 成功返回 bitmap；失败且开关关闭返回 null，由调用方按原逻辑处理。 */
    static Bitmap captureDisplayOrBlack(SurfaceControl.DisplayCaptureArgs args,
                                        int width, int height) {
        // 1) 先走原生路径，绝大多数情况会成功
        SurfaceControl.ScreenshotHardwareBuffer hb = SurfaceControl.captureDisplay(args);
        if (hb != null) {
            return Bitmap.wrapHardwareBuffer(hb.getHardwareBuffer(), hb.getColorSpace());
        }
        // 2) 原生失败：只有开关打开时才降级
        if (!SystemProperties.getBoolean(PROP_BLACKOUT, false)) {
            return null;
        }
        Slog.i(TAG, "capture denied, fallback to black " + width + "x" + height);
        try {
            Bitmap bmp = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888);
            new Canvas(bmp).drawColor(Color.BLACK);
            return bmp;
        } catch (Throwable t) {
            Slog.w(TAG, "black fallback failed", t);
            return null;
        }
    }

    private SecureScreenshotProxy() {}
}
```

- **先调原生，不预判**：Java 侧无法知道"有没有 secure 层"，`capturedSecureLayers` 是 SF 内部字段，不过 binder 返回。
- **`hb == null` 是唯一可靠失败信号**（`SurfaceControl.java` 行 2502-2504：`status != 0` 直接返回 null）。
- **黑图尺寸由调用方传入**，不要用 `args` 的宽高（可能为 0 表示"用显示区域原尺寸"，见 `SurfaceFlinger.cpp` 行 7616-7618）；降级后调用方无法区分"本来就是黑"和"被策略挡了"，建议叠提示条。

### 5.7 DRM 播放侧三件事

```java
// 1) SurfaceView 标记 secure —— 必须在 attach 到 window 之前
SurfaceView sv = findViewById(R.id.drm_view);
sv.setSecure(true);   // SurfaceView.java 行 733

// 2) 选支持受保护内容的解码器
MediaCodecInfo.CodecCapabilities caps = pickCodec(type);
boolean ok = caps.isFeatureSupported(
        MediaCodecInfo.CodecCapabilities.FEATURE_ProtectedContent);

// 3) secure surface 交给解码器，buffer 直接进受保护通路
//    mediaCodec.configure(format, sv.getHolder().getSurface(), null, 0);
```

`setSecure` 只设 flag，真正生效在 `updateSurface`（`SurfaceView.java` 行 1291 `.setSecure(mBlastSurfaceControl, ...)`）。**必须在 attach 之前调用**（注释行 725-727 明写 "must be set before ... attached to the window manager"）。attach 后再调，`mSurfaceFlags` 变了但 BLAST 层不会重建，secure 不生效——这是 DRM 防截屏失效的第一大原因。

### 5.8 三类场景完整策略

| 维度 | 场景一 防截屏 | 场景二 录屏排除 | 场景三 DRM 播放 |
|---|---|---|---|
| 目标 | 截图拿不到内容 | 录屏/投屏拿不到内容 | 解密帧不可被读 |
| 手段 | `FLAG_SECURE` | `FLAG_SECURE` + Display `isSecure=false` | `setSecure` + `FEATURE_ProtectedContent` + 受保护 buffer |
| 系统侧 | `isSecureLocked` 为真 | 非安全输出强制 Client 合成 | `updateProtectedContentState` 切受保护上下文 |
| 失败表现 | 返回 `PERMISSION_DENIED` | 区域为黑/无内容 | 解码器初始化失败或黑屏 |
| 验收 | 泄露像素 0 | 泄露帧 0 | 掉帧率 < 1% |
| 常见坑 | IME 未跟随 | 副屏/投屏漏配 | SurfaceView 未在 attach 前设置 |

**三者不能互相替代**：只开 `FLAG_SECURE` 挡不住 DRM 内容被 GPU 读回；只开受保护 buffer 挡不住普通截屏（截屏走 SF 采集路径，不是 GPU 采样）。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/wm/SecureDisplayPolicy.java` | 新增 | 策略判定中心 |
| `.../server/wm/SecureScreenshotProxy.java` | 新增 | 截屏黑图降级 |

| `.../server/wm/WindowState.java` | 修改 | `isSecureLocked` 注入 |
| `.../server/wm/WindowManagerService.java` | 修改 | 新增 `onSecurePolicyChanged` |
| `frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp` | 修改 | 采集审计 |

新增 Java 文件在 `wm` 包内属 `services.core`，随 `services.jar` 编译，无需改 `Android.bp`。

```bash
m services          # Java 改动
m surfaceflinger    # C++ 改动
m -j24              # 推荐整包，避免 services 与 SF 版本不一致

adb root && adb remount
adb push out/target/product/<device>/system/framework/services.jar /system/framework/
adb push out/target/product/<device>/system/bin/surfaceflinger /system/bin/
adb reboot

# 先只开策略与审计，便于对比原生行为
adb shell setprop persist.sys.sf.demo.secure_policy 1
adb shell setprop persist.sys.sf.demo.secure_pkgs com.example.bank
adb shell setprop persist.sys.sf.demo.secure_audit 1
# 需要黑图时再开
adb shell setprop persist.sys.sf.demo.secure_blackout 1
```

**SELinux**：`persist.sys.sf.demo.*` 是新增属性，`user` 版本 enforcing 下需给 `system_server` 与 `surfaceflinger` 加 `set_prop` 权限，否则 `setprop` 静默失败。

```bash
adb shell getprop persist.sys.sf.demo.secure_policy   # 返回空 → 很可能被 SELinux 拒
adb logcat -b all | grep avc | grep sf.demo
```

| 编译报错 | 原因 | 处理 |
|---|---|---|
| `cannot find symbol SecureDisplayPolicy` | 新文件未参与编译 | 确认包名与目录一致 |
| `atomic was not declared` | 缺头文件 | `#include <atomic>` 与 `inttypes.h` |

---

## 七、验证方法

```bash
# 1) 列出图层（本基线无 --layer 参数，只有 --list）
adb shell dumpsys SurfaceFlinger --list | grep -i SecureLayer
# 预期：能列出层名（--list 只给名字与 id，不给属性）

# 2) 确认 secure 标志落到 Layer
adb shell dumpsys SurfaceFlinger --comp-displays | grep -A3 -i "isSecure"
# 预期：目标图层段出现 isSecure=true（LayerFECompositionState.cpp 行 53 输出该字段）

# 3) 截屏：未开 blackout 时应失败
adb shell screencap -p /sdcard/s.png
# 预期：文件不存在或 0 字节；logcat 有 "[SurfaceFlinger] FB is protected: PERMISSION_DENIED"

# 4) 打开 blackout 后再截
adb shell setprop persist.sys.sf.demo.secure_blackout 1
adb shell screencap -p /sdcard/s.png && adb pull /sdcard/s.png
# 预期：文件存在，安全区域纯黑

# 5) 录屏
adb shell screenrecord --time-limit 10 /sdcard/r.mp4
# 预期：secure 窗口区域为黑

# 6) 审计
adb logcat -s SurfaceFlinger | grep SecureAudit
# 预期：每次截 secure 屏一条 "[SecureAudit] secure capture attempt #N uid=... allowed=0"

# 7) 多屏
adb shell dumpsys SurfaceFlinger --displays | grep -i secure
# 预期：物理屏 secure=true（SurfaceFlinger.cpp 行 3343 默认行为）；虚拟屏 secure=false
```

| 指标 | 采集方式 | 口径 |
|---|---|---|
| A1 泄露像素 | 拉回 PNG，裁 secure bounds 统计非黑像素 | 排除状态栏/导航栏 |
| A2 泄露帧 | `ffmpeg -i r.mp4 -vf crop=...` 逐帧 | 静态画面抽样 1 fps |
| A4 掉帧率 | `--timestats -dump` 的 `present2present` 直方图 | `> (1000/60)*1.5 ms` 桶计数 / 总帧数 |
| A5 合成开销 | `atrace` 抓 RenderEngine 段，对比开关前后 | 取 P50，不用均值 |

**命令细节**：`--timestats` 后必须跟 `-dump` 才有输出，依据是 `TimeStats::parseArgs`（`TimeStats.cpp` 行 261-292）只在 `argsMap.count("-dump")` 时调 `dump()`。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 加了 `FLAG_SECURE` 截图仍可见 | 在 attach 之后才设 flag，Surface 已创建 | `--comp-displays` 看 isSecure | attach 前设置；`SurfaceView` 提前 `setSecure` |
| 截屏报错，产品要黑图 | 原生行为就是 `PERMISSION_DENIED` | logcat 搜 `FB is protected` | 开 `secure_blackout=1` 走 5.6 |
| 主界面防住，输入法没防住 | `refreshImeSecureFlag` 链路断了 | 找 `InputMethod` 层看 isSecure | 检查 `WindowSurfaceController` 行 223 |
| 策略 setprop 后无效果 | SELinux 拒绝属性写入 | `logcat -b all \| grep avc` | 补 `system_prop` / `vendor_prop`，并确认走了 `onSecurePolicyChanged` |
| DRM 黑屏 | SurfaceView 未在 attach 前 `setSecure`，或解码器不支持 protected | `dumpsys media.player`、解码器日志 | 提前设置；换支持 protected 的解码器 |
| secure 层存在时整机掉帧 | 强制 Client 合成，GPU 负担上升 | atrace 看 RenderEngine 段 | 限制 secure 层刷新率，避免全屏 secure 动画 |
| 副屏/投屏能看到 secure 内容 | 该 Display `isSecure` 被配成 true，或通路绕过 SF | `--displays` 看 secure 字段 | 虚拟屏必须 `isSecure=false` |
| 编译后 crash | 只 push 了 services.jar 没 push SF | `logcat \| grep surfaceflinger` | 两个产物一起 push 或整包刷 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 策略误伤正常截屏 | 高 | 包名配错会挡掉普通 App | 灰度下发；先只开审计观察一周 |
| `isSecureLocked` 抛异常崩 system_server | 高 | 锁内高频调用 | 5.2 的 `catch (Throwable)` 硬性要求 |
| 黑图引发投诉 | 中 | 用户以为截屏坏了 | 叠提示条或设置内说明 |
| secure 层拉高 GPU 负载 | 中 | 强制 Client 合成，单帧 +1~3 ms | A5 卡 < 1.5 ms/帧 |
| 属性被永久打开 | 中 | `persist` 跨重启保留 | 回退脚本显式置 0 |
| 多屏漏配 | 高 | 车机最常见翻车 | 7 章多屏用例进 CI |

```bash
# 1) 关所有开关（立即生效，无需重启）
adb shell setprop persist.sys.sf.demo.secure_policy 0
adb shell setprop persist.sys.sf.demo.secure_blackout 0
adb shell setprop persist.sys.sf.demo.secure_audit 0
adb shell setprop persist.sys.sf.demo.secure_pkgs ""

# 2) 验证：应只剩原生 FLAG_SECURE 的窗口
adb shell dumpsys SurfaceFlinger --comp-displays | grep -c "isSecure=true"

# 3) 彻底回退
adb push <原版>/services.jar /system/framework/
adb push <原版>/surfaceflinger /system/bin/
adb reboot
```

两个硬要求：所有定制点被属性包住，属性为 0 时代码路径与原生一致（连日志都不打）；不允许"属性关了但代码仍改了数据"——审计计数累加可以，策略判定绝对不能在属性关时改变返回值。

---

## 十、延伸问答

### Q1. `FLAG_SECURE`、`setSecure`、`setProtected` 有什么区别？
**考点**：三个概念分层。
**答案**：
- `FLAG_SECURE` 是 **Window 级**声明，由 WMS 翻译成 `SurfaceControl` 的 `SECURE` 位（`WindowSurfaceController` 行 219），落到 SF 的 `eLayerSecure`（`LayerState.h` 行 132），作用是禁止截屏/录屏。
- `SurfaceControl.setSecure` 是**图层级**的同一位，可绕过 Window 直接给自建 Surface 加（如 `SurfaceView.setSecure`）。
- `setProtected` / `GRALLOC_USAGE_PROTECTED` 是**buffer 级**保护，防 GPU 读回，用于 DRM。`Builder.setSecure` 注释明说它 "not a complete prevention of readback as setProtected"。
- 追问：只设 secure 不设 protected 能被读回吗？能，本进程或同 uid 仍可采样自己的 buffer。

### Q2. 为什么 `FLAG_SECURE` 窗口截屏会报错而不是黑块？
**考点**：是否真读过采集代码。
**答案**：
- `captureScreenCommon` 在渲染**之前**先收集 `capturedSecureLayers`（行 7956-7958），为真且无 `canCaptureBlackoutContent` 权限时直接 `return PERMISSION_DENIED`（行 7965-7968），根本没走到画图。
- 网上"黑块"说法，要么厂商改过，要么把"录屏虚拟屏上 secure 层被强制 Client 合成后视觉变黑"（`Layer.cpp` 行 2500 注释）与截屏混为一谈。
- 加分项：给 system_server 开后门是为转屏动画（`ScreenRotationAnimation` 行 199 也调 `setSecure`），责任转嫁 WMS 不落盘。

### Q3. 多屏场景如何防止 secure 内容漏到副屏？
**考点**：两个 `isSecure` 的组合。
**答案**：
- 判定在 `OutputLayer::updateCompositionState` 行 309：`layer.isSecure && !output.isSecure` → `forceClientComposition = true`，不下发 HWC。
- 物理屏默认 `isSecure = true`（`SurfaceFlinger.cpp` 行 3343 注释），虚拟屏由创建参数决定（行 622、3394）；录屏/投屏的 VirtualDisplay 必须 `isSecure=false`，此时 secure 层被 GPU 合成，而受保护 buffer 在非安全输出上采不到（`Output.cpp` 行 1275）。
- 追问：若 secure 层装的是普通 buffer 呢？GPU 采得到，理论上会漏——所以纯 `FLAG_SECURE` 在投屏上必须靠 Display 策略兜底。

### Q4. MDM 禁截屏怎么实现？要改 SF 吗？
**考点**：`isSecureLocked` 的第二分支。
**答案**：
- 不用改 SF。行 2148 直接 `return !DevicePolicyCache.getInstance().isScreenCaptureAllowed(mShowUserId);`
- 策略变化由 `RootWindowContainer.refreshSecureSurfaceState`（行 646）全量刷新所有窗口的 secure 位。
- 启示：**"按包名强制 secure"完全可复用同一条链路**，只需加分支 + 调刷新，不用碰 SF。这就是方案 B 的由来。

### Q5. 为什么 secure 层会掉帧？怎么量化？
**考点**：合成路径代价。
**答案**：
- secure 层在非安全输出被 `forceClientComposition = true`（`OutputLayer.cpp` 行 311），从 HWC overlay 退化为 GPU 合成，要申请 render target、跑 shader、多一次 fence 同步，单帧成本通常 +1~3 ms。
- 量化：`atrace -t 5 gfx` 抓 `RenderEngine` 与 `composition` 段对比开关前后 P50/P95；或看 `--timestats -dump` 的 `present2present` 直方图右移量。
- 缓解：secure 限制在必要区域；DRM 播放走 HWC secure 通道而非 GPU。

---

> **与其它文档的衔接**：图层属性如何传到 SF 见 `sf/02` 全链路；多屏与 VirtualDisplay 合成见 `demos/04`；DRM 编解码链路见 `sf/07` 案例 7 的边界说明。本文只负责"安全标志如何生效"这一段。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
