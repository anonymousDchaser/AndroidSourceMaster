# 窗口添加与跨进程会话 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/02_window_add/窗口添加与跨进程会话.md`](../02_window_add/窗口添加与跨进程会话.md)（链路原理、面试答案都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：写过 `WindowManager.LayoutParams`；知道 `IWindowSession` 是 AIDL 接口、`Session` 是它的服务端实现；理解 Binder 的 `out` 参数是「客户端预分配、服务端填充、回程拷贝」；知道 `ViewRootImpl` 是 View 树与 WMS 的桥。
> **预计时长**：3 小时（Stage 1 约 30 分钟，Stage 2-4 各 40 分钟，Stage 5 约 30 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`。所有行号均由作者在本基线用 `grep -n` / `sed -n` 核实；与专题正文不一致处以本文为准（差异见卡点清单）。

**关键行号速查表**：

| 环节 | 类 / 方法 | 核实行号 |
|---|---|---|
| 客户端发起 | `ViewRootImpl.setView` 三参 / 四参 | 1123 / 1130 |
| 建通道容器 | `new InputChannel()` | 1233 |
| 跨进程调用 | `addToDisplayAsUser` | 1252 |
| 会话单例 | `WindowManagerGlobal.sWindowSession` / `getWindowSession` / `openSession` | 120 / 177 / 186 |
| AIDL 契约 | `interface IWindowSession` / 三个 add | 49 / 50、54、58 |
| 服务端会话 | `class Session` / 构造 / `addToDisplayAsUser` | 97 / 130 / 211 |
| 服务端入口 | `WMS.addWindow` / 持锁 / `checkAddPermission` | 1480 / 1500 / 1488 |
| 校验段 | Display / 重复 / 子窗口 / token | 1505 / 1520 / 1525 / 1572 |
| 落地 | `new WindowState` / `openInputChannel` / `attach` | 1685 / 1716 / 1830 |
| 输入通道 | `WindowState.openInputChannel` / `createInputChannel` | 2869 / 2874 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant App as ViewRootImpl
    participant WMG as WindowManagerGlobal
    participant Session as Session
    participant WMS as WindowManagerService
    participant Policy as DisplayPolicy
    participant WS as WindowState
    participant IMS as InputManagerService
    App->>WMG: getWindowSession 行 177
    WMG->>Session: openSession 行 186 与 5760
    Note over App,Session: 会话是进程级单例 行 120
    App->>App: setView 三参转四参 行 1123 与 1130
    App->>App: new InputChannel 行 1233
    App->>Session: addToDisplayAsUser 行 1252
    Session->>WMS: addWindow 行 211
    WMS->>Policy: checkAddPermission 行 1488 锁外
    Policy-->>WMS: 返回 res
    WMS->>WMS: synchronized mGlobalLock 行 1500
    alt 四组校验失败
        WMS-->>Session: 错误码 1510 到 1620
    else 校验通过
        WMS->>WS: new WindowState 行 1685
        WMS->>WS: openInputChannel 行 1716
        WS->>IMS: createInputChannel 行 2874
        IMS-->>WS: 返回 InputChannel
        WMS->>WS: attach 行 1830
        WMS->>WMS: mWindowMap.put 行 1831
        WMS->>WMS: mToken.addWindow 行 1843
        WMS->>Policy: addWindowLw 行 1844
    end
    WMS-->>Session: 返回结果
    Session-->>App: 回填 InputChannel 与 insets
```

**看图要点**：主链只有两处跨进程——`openSession` 建进程级会话、`addToDisplayAsUser` 发起请求；服务端严格按「锁外权限 → 锁内四组校验 → 落地三件事」推进。

---

## Stage 1：先认清两个进程——App 侧只做三件事

**打开**：
- `源码根目录\frameworks\base\core\java\android\view\ViewRootImpl.java` 行 **1123-1145**、**1226-1256**；
- `源码根目录\frameworks\base\core\java\android\view\WindowManagerGlobal.java` 行 **118-122**、**177-198**；
- `源码根目录\frameworks\base\core\java\android\view\IWindowSession.aidl` 行 **42-61**。

**先看什么（带着问题）**：
1. `setView` 为什么有两个签名？三参版本把 userId 补成了什么？
2. `InputChannel` 是在什么时候 `new` 的？条件是什么？
3. 行 1252 调用的到底是 `addToDisplay` 还是 `addToDisplayAsUser`？
4. `sWindowSession` 为什么是 static？一个进程会建几个会话？
5. AIDL 的三个 `addXxx` 方法，参数差异分别是什么？

**答案要点（读完核对）**：
1. 行 1123 三参 `setView` 直接调行 1130 四参版本，用 `UserHandle.myUserId()` 补 userId。
2. 行 1231-1234：只有未设置 `INPUT_FEATURE_NO_INPUT_CHANNEL` 时才 `inputChannel = new InputChannel()`（行 1233），作为 out 容器。
3. 行 1252 `res = mWindowSession.addToDisplayAsUser(mWindow, mWindowAttributes, getHostVisibility(), mDisplay.getDisplayId(), userId, ..., inputChannel, mTempInsets, mTempControls)`——**本基线 `setView` 走的是 `addToDisplayAsUser`**。
4. `WindowManagerGlobal` 行 120 `private static IWindowSession sWindowSession;` 是进程级单例；行 177 `getWindowSession()` 判空后行 186 `sWindowSession = windowManager.openSession(...)`，之后所有 ViewRootImpl 复用。
5. AIDL：行 49 `interface IWindowSession`；行 50-53 `addToDisplay`（无 userId）；行 54-57 `addToDisplayAsUser`（多 `in int userId`，行 55）；行 58-59 `addToDisplayWithoutInputChannel`（无 userId、无 InputChannel）。接口注释在行 45：「System private per-application interface」。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant VR as ViewRootImpl
    participant WMG as WindowManagerGlobal
    participant WMS as WindowManagerService
    participant AIDL as IWindowSession.aidl
    VR->>VR: setView 三参 行 1123
    VR->>VR: 转发四参 行 1130 用 myUserId 补 userId
    alt 未设置 INPUT_FEATURE_NO_INPUT_CHANNEL
        VR->>VR: new InputChannel 行 1233
    end
    VR->>WMG: getWindowSession 行 177
    alt sWindowSession 为 null
        WMG->>WMS: openSession 行 186
        WMS-->>WMG: 返回会话并存入 sWindowSession 行 120
    end
    WMG-->>VR: 返回进程级会话
    VR->>AIDL: addToDisplayAsUser 行 1252
    AIDL-->>VR: 回填 inputChannel 与 insets
    Note over VR,AIDL: 本基线 setView 走 addToDisplayAsUser 不是 addToDisplay
```

**看图要点**：App 侧只做三件事——建 out 容器 `InputChannel`、取进程级 `Session` 单例、调用 `addToDisplayAsUser`，真正的校验都在服务端。

**自测问题**：
1. 一个 App 里有 3 个 Activity、5 个窗口，会有几个 `Session`？（答：1 个，进程级单例。）
2. `addToDisplayAsUser` 比 `addToDisplay` 多出的参数解决了什么问题？（答：多用户下显式指定窗口归属用户，`Binder.getCallingUid()` 推不出来。）

---

## Stage 2：`Session`——身份与权限的「快照」

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\Session.java` 行 **93-101**、**130-141**、**199-226**、**707-736**。

**先看什么（带着问题）**：
1. `Session` 的类注释说它是「每进程一个」，代码里靠什么保证？
2. `mUid` / `mPid` 是在什么时候捕获的？为什么不在每次 `addWindow` 时取？
3. `mCanAddInternalSystemWindow` 缓存了什么权限？后面谁在用？
4. 三个 `addXxx` 方法里，`addToDisplay` 的 userId 从哪来？
5. `windowAddedLocked` 在第一个窗口加入时做了哪几件事？

**答案要点（读完核对）**：
1. 行 97 `class Session extends IWindowSession.Stub implements IBinder.DeathRecipient`；客户端侧由 `WindowManagerGlobal` 的 static 字段保证每进程一个。
2. 行 130 构造函数；行 133 `mUid = Binder.getCallingUid()`、行 134 `mPid = Binder.getCallingPid()`——在会话建立时捕获身份，避免后续调用身份漂移。
3. 行 136-137 `mCanAddInternalSystemWindow = service.mContext.checkCallingOrSelfPermission(INTERNAL_SYSTEM_WINDOW) == PERMISSION_GRANTED` 是权限快照，传给 `WindowToken.Builder.setOwnerCanManageAppTokens(...)`。行 139-141 还缓存了 `HIDE_NON_SYSTEM_OVERLAY_WINDOWS`。
4. 行 201 `addToDisplay(...)` 内部用 `UserHandle.getUserId(mUid)` 推 userId；行 211 `addToDisplayAsUser(...)` 直接透传参数；行 220 `addToDisplayWithoutInputChannel(...)` 传 null 通道。三者都薄转发到 `mService.addWindow`。
5. 行 707 `windowAddedLocked()`：行 723 `mSurfaceSession = new SurfaceSession()`（仅首次）、行 725 `mService.mSessions.add(this)`、行 730 `mNumWindow++`；行 733 `windowRemovedLocked()` 负责自减并在归零后回收。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant S as Session
    participant Binder as Binder
    participant WMS as WindowManagerService
    participant SS as SurfaceSession
    S->>Binder: getCallingUid 行 133
    S->>Binder: getCallingPid 行 134
    S->>S: checkCallingOrSelfPermission INTERNAL_SYSTEM_WINDOW 行 136-137
    S->>S: 缓存 HIDE_NON_SYSTEM_OVERLAY_WINDOWS 行 139-141
    S->>WMS: addToDisplay 用 mUid 推 userId 行 201
    S->>WMS: addToDisplayAsUser 透传参数 行 211
    S->>WMS: addToDisplayWithoutInputChannel 传 null 通道 行 220
    Note over S,WMS: 三者均薄转发到 mService.addWindow
    S->>S: windowAddedLocked 行 707
    opt 首次加入窗口
        S->>SS: new SurfaceSession 行 723
    end
    S->>S: mService.mSessions.add this 行 725
    S->>S: mNumWindow 自增 行 730
```

**看图要点**：`Session` 在构造时捕获并缓存 uid、pid 与权限快照，三个 `addXxx` 都是薄转发；首个窗口加入时才创建 `SurfaceSession` 并记入 `mSessions`。

**自测问题**：
1. 为什么 `Session` 不做窗口类型校验？（答：它只管身份绑定、死亡监听与会话记账，策略校验归 WMS/DisplayPolicy。）
2. `mNumWindow` 归零意味着什么？（答：该会话已无窗口，可以销毁 `SurfaceSession` 并从 `mSessions` 摘除。）

---

## Stage 3：`addWindow` 的入口关——锁外权限、锁内四组校验

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1480-1540**、**1570-1626**。

**先看什么（带着问题）**：
1. 行 1488 的 `checkAddPermission` 在 `synchronized` 之前还是之后？为什么？
2. 行 1497 `Binder.clearCallingIdentity()` 的目的是什么？
3. 持锁后第一组校验是什么？用的是什么错误码？
4. Display 不存在与「无权访问 Display」为什么返回同一个错误码？
5. 子窗口的 token 必须满足什么条件？应用窗口的 token 必须是什么类型？

**答案要点（读完核对）**：
1. 行 1480-1483 是十参签名；行 1484 `Arrays.fill(outActiveControls, null)` 先清空 out 数组，保证失败路径返回值确定。
2. 行 1486-1487 读 `PRIVATE_FLAG_IS_ROUNDED_CORNERS_OVERLAY`；行 1488 `res = mPolicy.checkAddPermission(attrs.type, isRoundedCornerOverlay, attrs.packageName, appOp)` —— 在锁**外**，失败直接 return。
3. 行 1495 `callingUid`、行 1496 `callingPid`、行 1497 `clearCallingIdentity()`；行 1500 `synchronized (mGlobalLock)`；行 1501-1502 `if (!mDisplayReady) throw new IllegalStateException(...)`。
4. Display 组：行 1505 `getDisplayContentOrCreate(displayId, attrs.token)`，为空行 1510 `ADD_INVALID_DISPLAY`；行 1512 `!displayContent.hasAccess(session.mUid)`，失败行 1517 同样 `ADD_INVALID_DISPLAY`（不泄露 Display 是否存在）。
5. 重复组：行 1520 `mWindowMap.containsKey(client.asBinder())` → 行 1522 `ADD_DUPLICATE_ADD`。
6. 子窗口组：行 1525 判断 `type` 落在 `FIRST_SUB_WINDOW..LAST_SUB_WINDOW`；父窗口为空行 1530 `ADD_BAD_SUBWINDOW_TOKEN`；父窗口本身也是子窗口行 1536 同码。
7. token 组：行 1572-1573 按 `attrs.token` 查（子窗口用父 token）；行 1576 `rootType = hasParent ? parentWindow.mAttrs.type : type`；token 为空时行 1583 `unprivilegedAppCanCreateTokenWith(...)` 不通过则行 1585 `ADD_BAD_APP_TOKEN`；普通分支在行 1603-1608 新建（builder 在 1604、build 在 1608，另有 windowContext 分支在 1595-1601）；应用窗口（行 1610-1611）要求行 1612 `token.asActivityRecord() != null`，否则行 1616 `ADD_NOT_APP_TOKEN`；行 1617 `activity.getParent() == null` 则行 1620 `ADD_APP_EXITING`。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant Policy as DisplayPolicy
    participant DC as DisplayContent
    WMS->>WMS: Arrays.fill outActiveControls null 行 1484
    WMS->>Policy: checkAddPermission 行 1488 锁外
    Policy-->>WMS: 失败直接 return
    WMS->>WMS: clearCallingIdentity 行 1497
    WMS->>WMS: synchronized mGlobalLock 行 1500
    alt mDisplayReady 为 false
        WMS->>WMS: throw IllegalStateException 行 1501-1502
    end
    WMS->>DC: getDisplayContentOrCreate 行 1505
    alt Display 不存在或 hasAccess 失败
        WMS->>WMS: ADD_INVALID_DISPLAY 行 1510 与 1517
    end
    alt mWindowMap 已含 client.asBinder
        WMS->>WMS: ADD_DUPLICATE_ADD 行 1522
    end
    alt 子窗口父为空或父也是子窗口
        WMS->>WMS: ADD_BAD_SUBWINDOW_TOKEN 行 1530 与 1536
    end
    alt token 为空且 unprivilegedAppCanCreateTokenWith 不通过
        WMS->>WMS: ADD_BAD_APP_TOKEN 行 1585
    end
    alt 应用窗口 token 非 ActivityRecord 或 activity 父为空
        WMS->>WMS: ADD_NOT_APP_TOKEN 行 1616 或 ADD_APP_EXITING 行 1620
    end
```

**看图要点**：权限检查在锁外，进入 `mGlobalLock` 后按 Display、重复、子窗口、token 四组顺序校验，每组失败都映射到固定错误码。

**自测问题**：
1. `addWindow` 里第一处可能抛异常（而不是返回错误码）的检查是哪一行？（答：1501-1502 的 `mDisplayReady`。）
2. Dialog 在 Activity `finish()` 之后 `show()` 为什么抛 `BadTokenException`？（答：token 对应 ActivityRecord 的 parent 已空，行 1620 返回 `ADD_APP_EXITING`。）

---

## Stage 4：落地三件事——建 `WindowState`、开通道、挂树

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1680-1720**、**1826-1846**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java` 行 **2869-2885**。

**先看什么（带着问题）**：
1. `WindowState` 构造参数里哪几个决定了它的归属与权限？
2. 行 1688 的 `mDeathRecipient == null` 代表什么？
3. `DisplayPolicy` 在行 1702-1708 做了哪几件事？
4. 开 InputChannel 的条件在客户端和服务端是如何「对称」的？
5. `attach()`、`mWindowMap.put()`、`mToken.addWindow()` 三者的顺序能换吗？

**答案要点（读完核对）**：
1. 行 1685-1687 `new WindowState(this, session, client, token, parentWindow, appOp[0], attrs, viewVisibility, session.mUid, userId, session.mCanAddInternalSystemWindow)`。
2. 行 1688-1693：`win.mDeathRecipient == null` 说明客户端 Binder 已死，返回 `ADD_APP_EXITING`。
3. 行 1702 `displayPolicy.adjustWindowParamsLw(win, win.mAttrs)`；行 1703 `sanitizeFlagSlippery(...)`；行 1704-1705 `sanitizeSpyWindow(...)`；行 1706 `win.setRequestedVisibilities(...)`；行 1708 `validateAddingWindowLw(attrs, callingPid, callingUid)` 是第二道策略校验。
4. 行 1713-1714 `openInputChannels = (outInputChannel != null && (attrs.inputFeatures & INPUT_FEATURE_NO_INPUT_CHANNEL) == 0)`；行 1716 `win.openInputChannel(outInputChannel)`。这与客户端行 1231-1234 的判断对称。
5. `WindowState.openInputChannel`（行 2869）：行 2874 `mInputChannel = mWmService.mInputManager.createInputChannel(name)`；行 2875 取 token；行 2876 设进 `mInputWindowHandle`；行 2877 `mInputToWindowMap.put(token, this)`；行 2879 `mInputChannel.copyTo(outInputChannel)` 回传客户端；`outInputChannel == null` 时行 2884 建 `DeadWindowEventReceiver`。
6. 顺序：行 1830 `win.attach()`（会话记账）→ 行 1831 `mWindowMap.put(...)`（可按 IWindow 反查）→ 行 1843 `win.mToken.addWindow(win)`（挂进 token 子树）→ 行 1844 `displayPolicy.addWindowLw(win, attrs)`。先登记再挂树，保证异常时状态可回收。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant WMS as WindowManagerService
    participant WS as WindowState
    participant DP as DisplayPolicy
    participant IMS as InputManagerService
    WMS->>WS: new WindowState 行 1685
    alt mDeathRecipient 为空
        WMS->>WMS: 返回 ADD_APP_EXITING 行 1688-1693
    end
    WMS->>DP: adjustWindowParamsLw 行 1702
    WMS->>DP: sanitizeFlagSlippery 与 sanitizeSpyWindow 行 1703-1705
    WMS->>WS: setRequestedVisibilities 行 1706
    WMS->>DP: validateAddingWindowLw 行 1708
    opt outInputChannel 非空且未设 INPUT_FEATURE_NO_INPUT_CHANNEL 行 1713
        WMS->>WS: openInputChannel 行 1716
        WS->>IMS: createInputChannel 行 2874
        IMS-->>WS: 返回 mInputChannel
        WS->>WS: mInputToWindowMap.put 行 2877
        WS->>WMS: copyTo outInputChannel 行 2879
    end
    WMS->>WS: attach 行 1830
    WMS->>WMS: mWindowMap.put 行 1831
    WMS->>WS: mToken.addWindow 行 1843
    WMS->>DP: addWindowLw 行 1844
```

**看图要点**：落地三件事按「先登记会话、再记入 `mWindowMap`、最后挂 token 子树」的顺序完成，InputChannel 在 `addWindow` 阶段就已开好而不是 `relayout`。

**自测问题**：
1. `InputChannel` 是在 `relayout` 时创建的吗？（答：不是，`addWindow` 阶段就行 1716 → 2874。）
2. `mWindowMap` 的 key 是什么？（答：`client.asBinder()`，即 `IWindow` 的 Binder。）

---

## Stage 5：会话记账与 Z 序入口——`attach` 之后发生了什么

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\Session.java` 行 **707-736**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowToken.java` 行 **284-306**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java` 行 **1297-1311**。

**先看什么（带着问题）**：
1. `WindowState.attach()` 主体只有一行，为什么还要单独存在？
2. `SurfaceSession` 何时首次创建？它和窗口的 Surface 是一回事吗？
3. `WindowToken.addWindow` 为什么对子窗口直接 `return`？
4. 窗口在 token 下的顺序由谁决定？

**答案要点（读完核对）**：
1. 行 1297 `void attach()`；行 1309 `mSession.windowAddedLocked()`。行 1298-1307 是本基线 MSync 扩展（`mWmsExt.getMaxRefreshRate` 设置 `mMaxFPS`），首次阅读可跳过。
2. `windowAddedLocked`（行 707）首次执行时行 723 `new SurfaceSession()`；它是会话级的 Surface 句柄容器，不是某个窗口的 Surface——窗口 Surface 要等 relayout（专题 07）。
3. 行 284 `void addWindow(final WindowState win)`；行 288-291 `if (win.isChildWindow()) return;` 子窗口由父窗口管理，不重复挂进 token 的 `mChildren`。
4. 行 293-298：`mSurfaceControl == null` 时行 295 `createSurfaceControl(true)`、行 298 `reassignLayer(getSyncTransaction())`，为 token 建图层节点；行 302 `addChild(win, mWindowComparator)` 按比较器插入；行 303 `mWmService.mWindowsChanged = true`。比较器 `mWindowComparator` 在行 180，按 `mBaseLayer` 决定上下。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant WS as WindowState
    participant S as Session
    participant SS as SurfaceSession
    participant WT as WindowToken
    participant WMS as WindowManagerService
    WS->>WS: attach 行 1297
    Note over WS: 行 1298-1307 的 MSync 扩展可跳过
    WS->>S: windowAddedLocked 行 1309 与 707
    opt 首次加入窗口
        S->>SS: new SurfaceSession 行 723
    end
    S->>S: mNumWindow 自增 行 730
    WMS->>WT: mToken.addWindow win 行 1843
    alt win.isChildWindow 为真
        WT-->>WMS: 直接 return 行 288-291
    else 普通窗口
        opt mSurfaceControl 为 null
            WT->>WT: createSurfaceControl true 行 295
            WT->>WT: reassignLayer 行 298
        end
        WT->>WT: addChild win mWindowComparator 行 302
        WT->>WMS: mWindowsChanged 置 true 行 303
    end
    Note over WT: 比较器按 mBaseLayer 排序 行 278-281
```

**看图要点**：`attach` 改的是会话记账与 `SurfaceSession`，`WindowToken.addWindow` 改的是窗口树 `mChildren`，两者各管一份状态且子窗口直接早退。

**自测问题**：
1. `attach()` 与 `mToken.addWindow()` 分别改的是哪份状态？（答：前者改会话记账 `mNumWindow`/`SurfaceSession`；后者改窗口树 `mChildren`。）
2. 子窗口没有进 token 的 `mChildren`，层级遍历时怎么找到它？（答：`WindowState` 构造里行 1243-1245 调 `parentWindow.addChild(this, sWindowSubLayerComparator)`，它挂到父窗口的 `mChildren` 下，层级位置跟随父窗口。）

---

## Stage 6：动手验证——用 dump 反推校验分支

**打开**：不需要新源码。

**先看什么（带着问题）**：
1. `dumpsys window windows` 里每个窗口的 `mAttrs.type`、`mToken`、`mViewVisibility` 分别对应哪段校验的输入？
2. `dumpsys input` 里能否看到 `InputChannel` token？
3. 日志里出现 `Attempted to add window` 时，如何快速定位是哪个错误码？

**答案要点（读完核对）**：
```bash
adb shell dumpsys window windows > wins.txt           # 每个 WindowState 的 attrs/token/visibility
adb shell dumpsys input | grep -iE "InputChannel|WindowState"   # 输入通道映射（对应 2877）
adb shell dumpsys window sessions 2>/dev/null        # 会话与 SurfaceSession（对应 723）
adb logcat -d | grep -iE "Attempted to add window|BadTokenException|ADD_"
adb shell settings get system WINDOW_SWITCH_INFO     # 本基线厂商埋点（见卡点 5）
```
1. `mAttrs.type` 对应行 1488 的策略检查与 1525 的子窗口判断；`mToken` 对应行 1572；`mViewVisibility` 对应 `WindowState` 构造参数。
2. `dumpsys input` 里的 channel 名与 `WindowState.getName()` 一致，token 对应行 2877 的映射。
3. `Attempted to add window ... Aborting` 后面的原因文本直接对应 1510/1517/1522/1530/1536/1585/1616/1620 等分支。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant adb as adb shell
    participant WMS as WindowManagerService
    participant Input as dumpsys输入
    participant Log as logcat
    adb->>WMS: dumpsys window windows 写入 wins.txt
    WMS-->>adb: mAttrs.type 与 mToken 与 mViewVisibility
    Note over adb: type 对应 行 1488 与 1525 token 对应 行 1572
    adb->>Input: dumpsys input grep InputChannel
    Input-->>adb: channel 名与 getName 一致 对应 行 2877
    adb->>WMS: dumpsys window sessions
    WMS-->>adb: 会话与 SurfaceSession 对应 行 723
    adb->>Log: logcat grep Attempted to add window
    Log-->>adb: 原因文本对应 1510 1517 1522 1530 1536 1585 1616 1620
    adb->>WMS: settings get system WINDOW_SWITCH_INFO
    WMS-->>adb: 厂商埋点 行 1821 常量行 363
```

**看图要点**：用 dump 输出里的 `type`、`token` 与错误日志文本反推窗口走的是哪条校验分支，再用 sessions 与 settings 命令核对会话与厂商埋点。

**自测问题**：
1. `dumpsys window windows` 中某窗口 `mToken` 为空，说明它走的是哪条分支？（答：token 为 null 且允许自建，行 1603-1608 新建。）
2. 为什么 `settings get system WINDOW_SWITCH_INFO` 读的是 `WINDOW_SWITCH_INFO` 而不是 `KEY_WINDOW_SWITCH_INFO`？（答：后者只是 Java 常量名，值是前者，见行 363。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **`setView` 调的是 `addToDisplayAsUser`**（行 1252），不是 `addToDisplay`。照老文章找 `addToDisplay` 会以为读错文件。
2. **`openSession` 在行 5760**（本文核实），专题正文写 5761，属 1 行偏移；以 5760 为准。
3. **`Session` 是每进程一个**，不是每窗口一个；客户端由 `WindowManagerGlobal.sWindowSession`（行 120）保证。
4. **权限检查有两层**：`Session` 构造时的 `INTERNAL_SYSTEM_WINDOW` 快照（行 136-137）与 `WMS.addWindow` 里的 `checkAddPermission`（行 1488），不要混为一谈。
5. **本基线厂商埋点**：`addWindow` 行 1792-1828 插入了「应用切换检测」，把 `from=...,to=...,event=window_added` 写入 `Settings.System`；常量在行 363，**值为 `"WINDOW_SWITCH_INFO"`**，实际写入在行 1821。专题正文写「键 `KEY_WINDOW_SWITCH_INFO`、行 1817-1823」，以本文为准。
6. **`addWindow` 多了净化步骤**：行 1702-1706 的 `adjustWindowParamsLw` / `sanitizeFlagSlippery` / `sanitizeSpyWindow` 是较新版本与基线特性，社区旧文没有。
7. **out 参数先清空**：行 1484 `Arrays.fill(outActiveControls, null)`，失败路径不会残留上一轮数据。
8. **子窗口不在 token 的 `mChildren` 里**：`WindowToken.addWindow` 行 288-291 直接返回；子窗口在 `WindowState` 构造时由行 1243-1245 `parentWindow.addChild(this, sWindowSubLayerComparator)` 挂到父窗口下。

---

## 通关标准

- 能用自己的话讲出主链：**`getWindowSession` 取进程级会话 → `setView` 建 InputChannel 并发 `addToDisplayAsUser`（1252）→ `Session` 捕获身份并转发 → `WMS.addWindow` 锁外权限、锁内四组校验 → 建 `WindowState`、开通道、`attach`、登记 `mWindowMap`、挂 token 子树**。
- 能在源码里指出关键分支：`addToDisplayAsUser`（1252）、`synchronized`（1500）、四组错误码（1510/1522/1530/1585/1616/1620）、开通道条件（1713）、挂树（1843）。
- 能回答全部自测问题，尤其是「跨进程发生在哪两处」与「token 校验在防什么」。
- 能用 `dumpsys window windows` 把某个窗口的 `type/token` 对回源码里的校验分支。

---

## 回到专题

- 第 1 章 1.4 全链路图——对照 Stage 1/3/4，确认 A→K 每一段落在哪个文件。
- 第 2 章 2.1-2.8——按 Stage 1-5 逐段复核；重点看 2.5-2.7 的校验顺序表。
- 第 3 章 3.1 时序图——只保留两处跨进程箭头（`openSession`、`addToDisplayAsUser`）。
- 第 4 章 Q1/Q4/Q5/Q6/Q7——检验能否说出错误码与行号。
- 第 6 章「边界说明」——确认 Binder、IMS、SF 的职责边界。
- 第 8 章 8.3「版本差异」——对照本文卡点 2/5/6。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
