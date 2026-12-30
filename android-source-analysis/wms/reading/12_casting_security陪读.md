# 投屏虚拟显示与窗口安全 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/12_casting_security/投屏虚拟显示与窗口安全.md`](../12_casting_security/投屏虚拟显示与窗口安全.md)（投屏链路、FLAG_SECURE 语义、面试答案在专题里；本文给读码路线与安全链自测）
> **前置知识**：知道 `SurfaceControl` 是 Java 侧对图层的句柄；知道 `Transaction` 是原子提交图层属性的载体；知道 MediaProjection 需要用户授权；读过 `addWindow` 的 Display 校验（不熟可先读 10 篇 Stage 2）。
> **预计时长**：3 小时（Stage 1 约 20 分钟，Stage 2 约 40 分钟，Stage 3 约 35 分钟，Stage 4 约 40 分钟，Stage 5 约 35 分钟，Stage 6 约 30 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。行号均来自实际 `grep -n` / `sed`。

**关键行号速查表**：

| 落点 | 文件 | 核实行号 |
|---|---|---|
| 窗口 FLAG_SECURE | `WindowManager.java` | 1876 |
| Display FLAG_SECURE | `Display.java` | 214 |
| secure 判定 | `WindowState.java` | 2144-2149 |
| relayout 同步 secure | `WindowManagerService.java` | 2459-2460 |
| setSecure 落地 | `WindowSurfaceController.java` | 210-229（调用 219） |
| 图层 native 边界 | `SurfaceControl.java` | 3391 |
| 容器级截图开关 | `WindowContainer.java` | 3825-3830 |
| MediaProjection 建屏 | `MediaProjection.java` | 49 / 104-119 / 171-200 |
| DMS 建屏入口 | `DisplayManagerService.java` | 1310 / 3207 |
| DMS 权限校验 | 同上 | 1356 / 1359 / 1366 / 1374 / 1382 / 1392 / 1401 / 1411 |
| VirtualDisplay 生命周期 | `VirtualDisplay.java` | 36 / 59 / 82 / 97 / 108-113 |
| 跨 Display 三道闸 | `WindowManagerService.java` | 1512 / 1540 / 1547 |
| Display 访问判定 | `Display.java` | 1612-1619 / 1625-1628 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant APP as App
    participant MP as MediaProjection
    participant DMS as DisplayManagerService
    participant VD as VirtualDisplay
    participant WMS as WindowManagerService
    participant WS as WindowState
    participant WSC as WindowSurfaceController
    participant SF as SurfaceFlinger

    APP->>MP: createVirtualDisplay 行 104-119
    MP->>MP: isSecure 为 true 追加 VIRTUAL_DISPLAY_FLAG_SECURE 行 109-111
    MP->>MP: 按 mImpl token 分流整屏镜像或任务录制 行 171-190
    MP->>DMS: dm.createVirtualDisplay 行 190
    DMS->>DMS: isValidMediaProjection 与 applyVirtualDisplayFlags 行 1356 与 1359
    DMS->>DMS: 按 AUTO_MIRROR 与 SECURE 与 TRUSTED 等 flag 校验 行 1366-1412
    DMS->>VD: 建屏行 1432
    DMS->>DMS: 登记策略控制器 行 1435-1437
    VD-->>APP: 返回 VirtualDisplay 或 null
    APP->>WMS: addWindow 到虚拟屏 行 1480
    WMS->>WMS: displayContent.hasAccess 行 1512
    WMS->>WMS: 校验 Presentation 类型 行 1540 与 1547
    WMS->>WS: isSecureLocked 行 2144-2149
    WS->>WSC: relayout 同步 setSecure 行 2459-2460
    WSC->>SF: Transaction.setSecure 行 219 到 SurfaceControl 行 3391
    SF-->>WMS: 合成时排除 secure 图层
    APP->>VD: release 行 108-113
    VD->>WMS: 强制移除虚拟屏剩余窗口 注释行 102-106
```

**看图要点**：投屏链从 MediaProjection 授权到 DMS 建屏再到 WMS 跨 Display 准入，安全链从窗口 FLAG_SECURE 到 isSecureLocked 再到 Transaction.setSecure 交给 SF。

---

## Stage 1：先认清两个同名 FLAG_SECURE——这是最大的坑

**打开**：
- `源码根目录\frameworks\base\core\java\android\view\WindowManager.java` 行 **1873-1876**；
- `源码根目录\frameworks\base\core\java\android\view\Display.java` 行 **210-216**。

**先看什么（带着问题）**：
1. 两个常量同名，分别属于哪个类？
2. 位值各是多少？bit 位一样吗？
3. 一个管「单个窗口」，一个管「整块屏」，读代码时怎么区分？
4. `WindowManager.java` 行 1873 的注释为什么链接到 `Display#FLAG_SECURE`？

**答案要点（读完核对）**：
1. `WindowManager.LayoutParams.FLAG_SECURE` 在 `WindowManager.java` 行 1876，值为 `0x00002000`（bit 13），是**窗口 flag**，表示「这个窗口的内容不能被截屏/录屏」。
2. `Display.FLAG_SECURE` 在 `Display.java` 行 214，值为 `1 << 1`（bit 1），是**Display flag**，表示「这是一块安全显示设备」。
3. 窗口侧读取点是 `WindowState.isSecureLocked`（行 2144-2149）里的 `mAttrs.flags`；Display 侧读取点在 `Display`/`DisplayInfo` 的 flags 字段，二者不共享位定义。
4. 行 1873 的注释链接是「语义相关但不等价」的提示：窗口 flag 决定单个图层是否 secure，Display flag 决定整块屏的属性，不能互相替代。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant R as 读码者
    participant WM as WindowManager
    participant DISP as Display
    participant WS as WindowState

    R->>WM: 查窗口侧常量 行 1873-1876
    WM-->>R: FLAG_SECURE 0x00002000 管单个窗口内容不可截屏
    R->>DISP: 查显示侧常量 行 210-216
    DISP-->>R: FLAG_SECURE 值为 2 即 bit 1 管整块屏属性
    R->>WS: 查读取点 isSecureLocked 行 2144-2149
    WS-->>R: 读 mAttrs.flags 与 DPM 策略
    Note over R: 行 1873 注释只是语义提示 两者不共享位定义 不能互相替代
```

**看图要点**：两个同名 FLAG_SECURE 分属不同类、位值不同、作用对象不同，读代码时先分清窗口侧还是显示侧。

**自测问题**：
- 把 `Display.FLAG_SECURE`（`1 << 1`）写进窗口 `LayoutParams.flags` 会怎样？（提示：位值撞上的是别的窗口 flag，不是防截屏。）
- 为什么源码不把两者合并成一个常量？（提示：作用对象与生命周期不同。）

---

## Stage 2：从 Java flag 到图层属性——防截屏的最后一公里

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java` 行 **2144-2149**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **2455-2462**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowSurfaceController.java` 行 **210-229**；
- `源码根目录\frameworks\base\core\java\android\view\SurfaceControl.java` 行 **3391**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowContainer.java` 行 **3825-3830**。

**先看什么（带着问题）**：
1. `isSecureLocked` 有哪两条返回 true 的路径？
2. 设备策略（DPM）为什么也参与判定？用的是哪个 userId？
3. `FLAG_SECURE` 能在运行期动态改吗？改完哪一行同步到图层？
4. `setSecure` 最终调用到哪个 native 边界？
5. `setCanScreenshot(true)` 与 `setSecure(true)` 的语义为什么相反？

**答案要点（读完核对）**：
1. 行 2144-2149：第一条 `(mAttrs.flags & WindowManager.LayoutParams.FLAG_SECURE) != 0` 直接 true；第二条 `!DevicePolicyCache.getInstance().isScreenCaptureAllowed(mShowUserId)`，即企业策略禁止该用户截屏时也 true。
2. 用的是 `mShowUserId`（行 307 声明、行 1147 赋值），所以安全策略是**按展示用户**生效的，切用户后判定可能变化。
3. 能。`relayoutWindow` 检测 `flagChanges`，行 2459-2460 `if ((flagChanges & FLAG_SECURE) != 0 && winAnimator.mSurfaceController != null) winAnimator.mSurfaceController.setSecure(win.isSecureLocked());`，不需要重建窗口。
4. `WindowSurfaceController.setSecure` 行 210 起，行 219 `getGlobalTransaction().setSecure(mSurfaceControl, isSecure)`，行 226 `closeSurfaceTransaction("setSecure")` 提交；最终到 `SurfaceControl.Transaction.setSecure`（行 3391）的 native 实现。
5. `WindowContainer.setCanScreenshot(t, canScreenshot)` 行 3825-3830 传的是「能否截图」，所以内部写 `t.setSecure(mSurfaceControl, !canScreenshot)`（行 3829）——**反向语义**，读代码时不要看反。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant WS as WindowState
    participant WSC as WindowSurfaceController
    participant TX as Transaction
    participant SC as SurfaceControl
    participant WC as WindowContainer

    WMS->>WS: relayoutWindow 检测 flagChanges 行 2455-2462
    WS->>WS: isSecureLocked 行 2144-2149
    alt 窗口带 FLAG_SECURE
        WS-->>WMS: 返回 true
    else DPM 禁止该展示用户截屏
        WS->>WS: isScreenCaptureAllowed mShowUserId 行 2148
        WS-->>WMS: 返回 true
    else 两条都不满足
        WS-->>WMS: 返回 false
    end
    alt flagChanges 含 FLAG_SECURE 且 mSurfaceController 非空
        WMS->>WSC: setSecure win.isSecureLocked 行 2459-2460
        WSC->>TX: getGlobalTransaction 与 setSecure mSurfaceControl 行 219
        WSC->>WSC: closeSurfaceTransaction 行 226
        TX->>SC: Transaction.setSecure native 边界 行 3391
    else 无 secure 变化
        WMS->>WMS: 不改图层 secure 属性
    end
    Note over WC: setCanScreenshot 内部写 setSecure 取反 行 3825-3830
    Note over WS: DPM 按 mShowUserId 判定 切用户后结果可能变化
```

**看图要点**：isSecureLocked 有窗口 flag 与 DPM 两条为真路径，relayout 检测 flagChanges 后经 WindowSurfaceController 用 Transaction 把属性提交到 native 边界。

**自测问题**：
- 只在 App 里改 `LayoutParams.flags` 但不走 relayout，图层会变 secure 吗？
- 为什么 secure 属性必须通过 `Transaction` 提交，而不是直接改 Java 字段？

---

## Stage 3：MediaProjection——投屏的授权与建屏起点

**打开**：
- `源码根目录\frameworks\base\media\java\android\media\projection\MediaProjection.java` 行 **49**、**104-119**、**171-200**。

**先看什么（带着问题）**：
1. 这个类在哪个包？按旧路径 `core/java/android/media/projection` 能找到吗？
2. `createVirtualDisplay` 默认带哪些 flag？`isSecure=true` 额外加了什么？
3. 屏幕录制与任务录制在建屏时怎么分流？
4. 为什么建屏可能返回 null？

**答案要点（读完核对）**：
1. 类声明在行 49，路径是 `frameworks/base/media/java/android/media/projection/MediaProjection.java`，**不在** `core/java` 下。
2. 行 107-108 默认 `VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR | VIRTUAL_DISPLAY_FLAG_PRESENTATION`；行 109-111 `isSecure` 为 true 时追加 `VIRTUAL_DISPLAY_FLAG_SECURE`。
3. 行 171 起的核心重载先取 `mImpl.getTaskRecordingWindowContainerToken()`：为空走 `createDisplaySession(...)`（整屏镜像），非空走 `createTaskSession(...)`（单任务录制）。
4. 行 188 `virtualDisplayConfig.setWindowManagerMirroring(true)` 告诉 WMS 接管镜像内容；行 190 `dm.createVirtualDisplay(this, ...)` 下到系统。WMS 处理新 Display 与 DMS 创建 VirtualDisplay 是异步的，可能返回 null（源码注释在行 192-197 附近）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant APP as App
    participant MP as MediaProjection
    participant DMS as DisplayManagerService
    participant VD as VirtualDisplay

    APP->>MP: createVirtualDisplay 行 104-119
    MP->>MP: 默认加 AUTO_MIRROR 与 PRESENTATION 行 107-108
    alt isSecure 为 true
        MP->>MP: 追加 VIRTUAL_DISPLAY_FLAG_SECURE 行 109-111
    end
    MP->>MP: 取 mImpl.getTaskRecordingWindowContainerToken 行 171
    alt token 为空
        MP->>MP: createDisplaySession 整屏镜像
    else token 非空
        MP->>MP: createTaskSession 单任务录制
    end
    MP->>MP: setWindowManagerMirroring true 行 188
    MP->>DMS: dm.createVirtualDisplay 行 190
    DMS-->>MP: 异步建屏可能返回 null 注释行 192-197
    MP-->>APP: 返回 VirtualDisplay 或 null
    Note over MP: 类位于 frameworks/base/media/java 下 行 49 不在 core/java
```

**看图要点**：isSecure 只在建屏时追加 VIRTUAL_DISPLAY_FLAG_SECURE，任务 token 决定走整屏镜像还是单任务录制，建屏异步可能拿到 null。

**自测问题**：
- `isSecure=false` 的投屏能否抓到设置了 `FLAG_SECURE` 的窗口？为什么？
- 任务录制与整屏录制在 `ContentRecordingSession` 上有什么区别？

---

## Stage 4：DMS 的权限闸门——按 flag 分层放行

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\display\DisplayManagerService.java` 行 **1310-1315**（入口）、**1350-1360**（projection 校验）、**1364-1380**（AUTO_MIRROR / SECURE）、**1382-1409**（TRUSTED / OWN_DISPLAY_GROUP / ALWAYS_UNLOCKED）、**1411-1427**（系统装饰）、**1432-1437**（建屏与策略登记）、**3207**（Binder 入口）。

**先看什么（带着问题）**：
1. 为什么先校验 `IMediaProjection`，再 `applyVirtualDisplayFlags`？谁有权收紧 flag？
2. 非系统 uid 要 `AUTO_MIRROR` 需要什么？要 `SECURE` 又需要什么？
3. `TRUSTED`、`OWN_DISPLAY_GROUP`、`ALWAYS_UNLOCKED` 各要什么权限？
4. 系统装饰（`SHOULD_SHOW_SYSTEM_DECORATIONS`）为什么只能给 TRUSTED 屏？
5. 建屏成功后策略控制器在哪一行登记？

**答案要点（读完核对）**：
1. 行 1356 `getProjectionService().isValidMediaProjection(projection)` 校验授权 token；行 1359 `flags = projection.applyVirtualDisplayFlags(flags)` 让**授权方**覆盖/收紧 flags，防止应用自行加能力。
2. 行 1366-1372：非 `SYSTEM_UID` 且带 `AUTO_MIRROR`，要 `canProjectVideo(projection)`（行 1271 起，含 `CAPTURE_VIDEO_OUTPUT` 或有效 projection）。行 1374-1380：带 `SECURE` 要 `canProjectSecureVideo(projection)`（行 1287 起，含 `CAPTURE_SECURE_VIDEO_OUTPUT` 或有效 projection）。
3. 行 1382-1389 `TRUSTED` 要 `ADD_TRUSTED_DISPLAY`；行 1392-1399 `OWN_DISPLAY_GROUP` 在非默认 DisplayGroup 时也要 `ADD_TRUSTED_DISPLAY`；行 1401-1409 `ALWAYS_UNLOCKED` 要 `ADD_ALWAYS_UNLOCKED_DISPLAY`。
4. 行 1411-1412：非 TRUSTED 一律清掉 `SHOULD_SHOW_SYSTEM_DECORATIONS`；行 1418-1427 注释说明系统装饰可能含用户敏感信息，应用能从 surface 读到，因此只有 TRUSTED 屏或持有 `INTERNAL_SYSTEM_WINDOW` 才允许。
5. 行 1432 建屏，行 1435-1437 `mDisplayWindowPolicyControllers.put(displayId, Pair.create(virtualDevice, dwpc))` 登记策略控制器（Map 初始化在行 262）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant MP as MediaProjection
    participant DMS as DisplayManagerService
    participant DPS as MediaProjectionService
    participant VD as VirtualDevice

    MP->>DMS: createVirtualDisplay 行 1310
    DMS->>DPS: isValidMediaProjection projection 行 1356
    DPS-->>DMS: 授权有效
    DMS->>MP: applyVirtualDisplayFlags flags 行 1359
    MP-->>DMS: 返回收紧后的 flags
    alt 非 SYSTEM_UID 且带 AUTO_MIRROR
        DMS->>DMS: canProjectVideo projection 行 1366-1372
    else 带 SECURE
        DMS->>DMS: canProjectSecureVideo projection 行 1374-1380
    end
    alt 带 TRUSTED 或 OWN_DISPLAY_GROUP
        DMS->>DMS: 检查 ADD_TRUSTED_DISPLAY 行 1382-1399
    else 带 ALWAYS_UNLOCKED
        DMS->>DMS: 检查 ADD_ALWAYS_UNLOCKED_DISPLAY 行 1401-1409
    end
    alt 非 TRUSTED 屏
        DMS->>DMS: 清除 SHOULD_SHOW_SYSTEM_DECORATIONS 行 1411-1412
    end
    DMS->>VD: 建屏行 1432
    DMS->>DMS: mDisplayWindowPolicyControllers.put displayId 与 dwpc 行 1435-1437
    Note over DMS: 系统装饰可能含用户敏感信息 只有 TRUSTED 屏或持 INTERNAL_SYSTEM_WINDOW 才允许
```

**看图要点**：DMS 先校验 projection 授权再由授权方收紧 flags，随后按 AUTO_MIRROR、SECURE、TRUSTED 等 flag 分层放行，最后才建屏并登记策略控制器。

**自测问题**：
- 应用只申请 `AUTO_MIRROR` 不申请 `SECURE`，能抓到安全窗口吗？
- 为什么 `SYSTEM_UID` 在多处校验里被豁免？这会不会成为攻击面？

---

## Stage 5：VirtualDisplay 生命周期与跨 Display 归属

**打开**：
- `源码根目录\frameworks\base\core\java\android\hardware\display\VirtualDisplay.java` 行 **36**、**59**、**82**、**97**、**102-113**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1512-1518**、**1540-1552**；
- `源码根目录\frameworks\base\core\java\android\view\Display.java` 行 **1612-1619**、**1625-1628**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java` 行 **2519-2528**。

**先看什么（带着问题）**：
1. `VirtualDisplay.release()` 除了断开连接，还会对窗口做什么？
2. 应用能往任意 Display 加窗口吗？`hasAccess` 的四条放行路径是什么？
3. `TYPE_PRIVATE_PRESENTATION` 与 `TYPE_PRESENTATION` 各要求什么屏？
4. `DisplayContent` 对 `Display` 的封装只是转发吗？

**答案要点（读完核对）**：
1. 行 108-113 `release()` 调 `mGlobal.releaseVirtualDisplay(mToken)` 并置空；文档注释行 102-106 明确「该虚拟屏上所有剩余窗口会被强制移除」——这是投屏结束后的最终清理。
2. 不能。WMS 行 1512 `if (!displayContent.hasAccess(session.mUid)) return ADD_INVALID_DISPLAY;`；`Display.hasAccess` 行 1612-1619 四条路径：非私有屏、ownerUid、`SYSTEM_UID`、uid 0、`isUidPresentOnDisplay(uid, displayId)` 为真。
3. 行 1540-1545 `TYPE_PRIVATE_PRESENTATION` 要求 `displayContent.isPrivate()`，否则 `ADD_PERMISSION_DENIED`；行 1547-1552 `TYPE_PRESENTATION` 要求 `displayContent.getDisplay().isPublicPresentation()`（`Display.java` 行 1625-1628：有 `FLAG_PRESENTATION` 且无 `FLAG_PRIVATE`），否则 `ADD_INVALID_DISPLAY`。
4. `DisplayContent.hasAccess/isPrivate/isTrusted`（行 2519-2528）是薄封装，真正判定在 `Display.java`；跨进程调用最终落到 `DisplayManagerGlobal.isUidPresentOnDisplay`。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant APP as App
    participant VD as VirtualDisplay
    participant DMG as DisplayManagerGlobal
    participant WMS as WindowManagerService
    participant DC as DisplayContent
    participant DISP as Display

    APP->>VD: release 行 108-113
    VD->>DMG: releaseVirtualDisplay mToken
    DMG->>WMS: 强制移除虚拟屏剩余窗口 注释行 102-106
    APP->>WMS: addWindow 行 1480
    WMS->>DC: hasAccess session.mUid 行 1512
    DC-->>WMS: 薄封装转发到 Display.hasAccess 行 2519-2528
    WMS->>DISP: 判断四条放行路径 行 1612-1619
    alt 非私有屏或 ownerUid 或 SYSTEM_UID 或 uid 0 或 isUidPresentOnDisplay
        DISP-->>WMS: 允许访问
        alt 类型为 TYPE_PRIVATE_PRESENTATION
            WMS->>WMS: 要求 isPrivate 否则 ADD_PERMISSION_DENIED 行 1540-1545
        else 类型为 TYPE_PRESENTATION
            WMS->>WMS: 要求 isPublicPresentation 否则 ADD_INVALID_DISPLAY 行 1547-1552
        end
    else 无访问权
        DISP-->>WMS: 返回 ADD_INVALID_DISPLAY 行 1512-1518
    end
```

**看图要点**：VirtualDisplay.release 会强制移除虚拟屏剩余窗口，跨 Display 加窗先过 hasAccess 四条放行路径，再按 Presentation 类型校验屏能力。

**自测问题**：
- 投屏释放后，残留在虚拟屏上的窗口由谁移除？
- 私有屏上的投屏窗口应该用哪个 type？用错了会返回什么？

---

## Stage 6：三角关系与 SF 分工——VirtualDisplay / MediaProjection / FLAG_SECURE

**打开**：不需要新源码；把 Stage 1-5 的链路画成一张图，再用 adb 验证。

**先看什么（带着问题）**：
1. `VIRTUAL_DISPLAY_FLAG_SECURE` 与窗口 `FLAG_SECURE` 是同一个东西吗？
2. 普通镜像屏为什么看不到 secure 窗口？这个排除规则在 framework 还是 SF？
3. DMS 允许建屏后，WMS 为什么还要再校验一次？
4. `SurfaceControl.Transaction.setSecure` 之后，framework 还能控制合成吗？

**答案要点（读完核对）**：
1. 不是。`VIRTUAL_DISPLAY_FLAG_SECURE` 是**虚拟屏能力**（能否捕获安全内容，DMS 行 1374-1380 校验）；窗口 `FLAG_SECURE` 是**单个图层不可截获**（`WindowState.isSecureLocked` 行 2144-2149）。二者在投屏链上配合，但语义与层不同。
2. 普通镜像屏（未带 `VIRTUAL_DISPLAY_FLAG_SECURE`）在合成时排除 secure 图层；framework 侧只负责把窗口标成 secure（行 219 → 行 3391），**真正的合成排除规则在 SurfaceFlinger/Native 层**，不在 WMS 里。
3. DMS 管「这块虚拟屏能不能建、有什么能力」；WMS 管「窗口能不能进这块屏、类型是否匹配」。建屏成功不等于任意窗口可加，仍要过 `hasAccess`（行 1512）与 Presentation 类型（行 1540/1547）。
4. 不能。`Transaction.setSecure` 提交后，图层属性由 SF 消费；WMS 只能改属性，不能决定 SF 如何合成。这是 WMS 与 SF 的职责边界。

**动手验证**：
```bash
adb shell dumpsys window displays          # 看虚拟屏与上面的窗口
adb shell dumpsys display | grep -iE "VirtualDisplay|FLAG_SECURE|displayId"
adb shell dumpsys media_projection         # 若服务存在，看 projection 授权
adb shell dumpsys SurfaceFlinger --list    # 看图层名，确认投屏/水印层
adb shell screencap -p /sdcard/s.png       # 验证 secure 窗口是否被排除
```
观察重点：`dumpsys window displays` 里虚拟屏的窗口列表；若 secure 窗口未出现或被黑块替代，说明 `SurfaceControl.setSecure`（行 3391）已生效。**不要**用 `screencap` 去验证「secure 窗口是否还在」，因为截屏接口本身就会排除它。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant APP as App
    participant MP as MediaProjection
    participant DMS as DisplayManagerService
    participant WMS as WindowManagerService
    participant WSC as WindowSurfaceController
    participant SF as SurfaceFlinger
    participant ADB as adb shell

    APP->>WMS: 窗口 FLAG_SECURE 由 isSecureLocked 判定 行 2144-2149
    WMS->>WSC: relayout 同步 setSecure 行 2459-2460
    WSC->>SF: Transaction.setSecure 行 219 与 行 3391
    SF-->>WSC: 属性由 SF 消费 合成排除在 Native 层
    MP->>DMS: VIRTUAL_DISPLAY_FLAG_SECURE 建屏能力校验 行 1374-1380
    DMS-->>MP: 允许或拒绝建屏
    ADB->>WMS: dumpsys window displays
    WMS-->>ADB: 虚拟屏与窗口列表
    ADB->>DMS: dumpsys display 过滤 VirtualDisplay
    DMS-->>ADB: 虚拟屏能力与 displayId
    ADB->>SF: dumpsys SurfaceFlinger --list
    SF-->>ADB: 图层名列表
    ADB->>SF: screencap 验证 secure 窗口被排除
    SF-->>ADB: 截图黑块或缺失
    Note over SF: 真正的合成排除规则在 SurfaceFlinger 与 Native 层
    Note over DMS: DMS 管虚拟屏能否建 WMS 管窗口能否进屏 hasAccess 行 1512
```

**看图要点**：framework 只负责把窗口属性标成 secure 并经 Transaction 提交，真正的合成排除在 SF 与 Native 层，DMS 管建屏能力而 WMS 管窗口准入。

**自测问题**：
- 投屏黑屏但音频正常，优先查哪三层？（提示：授权层、DMS flag 层、窗口 secure 层。）
- 为什么说「framework 只设置属性，SF 才决定能不能截」？

---

## 卡点清单（最容易看漏 / 看错的点）

1. **两个 FLAG_SECURE 位值不同**：窗口是 `0x00002000`（bit 13），Display 是 `1 << 1`（bit 1）。混用会得到完全不同的行为。
2. **MediaProjection 不在 core/java**：真实路径是 `frameworks/base/media/java/android/media/projection/MediaProjection.java`，按旧路径找会失败。
3. **`isSecureLocked` 有 DPM 分支**：不只看窗口 flag，还看 `isScreenCaptureAllowed(mShowUserId)`（行 2148），企业设备上即使 App 没设 flag 也可能 secure。
4. **`setCanScreenshot` 是反向语义**：传 `true` 表示能截图，内部写 `setSecure(..., false)`（行 3829）。
5. **DMS 与 WMS 是两道闸**：DMS 校验「能不能建屏」，WMS 校验「窗口能不能进屏」；只过一道不够。
6. **release 会强制移除窗口**：`VirtualDisplay` 文档注释行 102-106 明确写了，别以为只是断开 surface。
7. **`WindowSurfaceController.setSecure` 范围**：本基线是行 210-229（专题写 210-227），`closeSurfaceTransaction` 在行 226；以方法名检索为准。
8. **SF 边界**：`SurfaceControl.Transaction.setSecure` 行 3391 是 Java 侧最后一行，之后的合成排除属 Native，不在本文展开。

---

## 通关标准

- 能用自己的话讲出两条链：**投屏链**（MediaProjection 授权 → VirtualDisplay 建屏 → DMS 按 flag 校验 → WMS 跨 Display 准入）与**安全链**（窗口 FLAG_SECURE → isSecureLocked → relayout 同步 → Transaction.setSecure → SF 图层）。
- 能在源码里指出关键分支：两个 FLAG_SECURE（行 1876 vs 行 214）、DPM 分支（行 2148）、SECURE flag 转换（MediaProjection 行 110）、DMS 的 SECURE 校验（行 1374）、WMS 的 hasAccess（行 1512）。
- 能回答本文全部自测问题，尤其是「两个 FLAG_SECURE 的区别」与「framework 与 SF 的分工」。
- 能独立完成 Stage 6 的 adb 验证，并解释为什么 `screencap` 看不到 secure 窗口不等于窗口不存在。

---

## 回到专题

读完回到 [`投屏虚拟显示与窗口安全.md`](../12_casting_security/投屏虚拟显示与窗口安全.md)，按章节复核：

- 第 1 章「功能说明与设计理念」——对照「两条链在 WindowState 交汇」的全景图。
- 第 2 章 2.1-2.7——逐段对照本文 Stage 1-5；2.3 是防截屏落地，2.5 是 DMS 权限模型。
- 第 3 章「执行流程」——用三张图复核投屏建屏、FLAG_SECURE 生效、虚拟屏生命周期。
- 第 4 章 Q1/Q2/Q3/Q5/Q7——检验能否用本文核实行号作答。
- 第 8 章 8.1 易错点——与本文卡点清单互相印证。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
