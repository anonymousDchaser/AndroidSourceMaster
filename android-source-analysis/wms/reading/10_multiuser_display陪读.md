# 多用户与显示策略 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/10_multiuser_display/多用户与显示策略.md`](../10_multiuser_display/多用户与显示策略.md)（用户坐标、加窗校验、显示策略的原理与面试答案在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 Android 多用户与 profile 的基本概念；知道 `session.mUid` 由 Binder 驱动提供、客户端无法伪造；读过 `DisplayContent` 是「一块屏的窗口容器」；知道 WMS 用 `mGlobalLock` 保护窗口树（不熟可先读 11 篇 Stage 1-2）。
> **预计时长**：2.5-3 小时（Stage 1 约 25 分钟，Stage 2 约 40 分钟，Stage 3 约 40 分钟，Stage 4 约 25 分钟，Stage 5 约 35 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。本文所有行号均为在该基线上真实 `grep -n` / `sed` 核实的结果；与专题正文差 1 行时以本文为准。

**关键行号速查表**（读码时贴在旁边）：

| 落点 | 文件 | 核实行号 |
|---|---|---|
| 当前用户字段 | `WindowManagerService.java` | 547 / 552 |
| 加窗入口与 userId 校验 | 同上 | 1480 / 1554-1566 |
| Display 访问与 Presentation 校验 | 同上 | 1512 / 1540 / 1547 |
| setCurrentProfileIds / setCurrentUser | 同上 | 3688 / 3694-3717 |
| isCurrentProfile | 同上 | 3720 |
| 窗口用户标签 | `WindowState.java` | 307 / 1147 |
| 可见性判定 | 同上 | 3758 / 3807-3826 |
| Activity 侧判定 | `ActivityRecord.java` | 9422 |
| 窗口树重排 | `RootWindowContainer.java` | 1876-1904 |
| 显示策略真实载体 | `DisplayWindowPolicyController.java` | 35 / 109 / 115 / 125 |
| WMS 侧适配层 | `DisplayWindowPolicyControllerHelper.java` | 30 / 53-56 / 69-74 |
| 策略登记 | `DisplayManagerService.java` | 262 / 1435-1437 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant APP as App
    participant UC as UserController
    participant WMS as WindowManagerService
    participant RWC as RootWindowContainer
    participant WS as WindowState
    participant DC as DisplayContent
    participant HEL as DisplayWindowPolicyControllerHelper
    participant DMS as DisplayManagerService

    APP->>WMS: addWindow 行 1480
    WMS->>WMS: checkAddPermission 锁外 行 1488
    WMS->>WMS: 锁内 Display 与 Presentation 校验 行 1512 与 1540 与 1547
    WMS->>WMS: userId 校验 行 1554-1566
    WMS->>WS: 创建 WindowState
    UC->>WMS: 前台 setCurrentUser 行 1582 与 行 3694
    WMS->>WMS: 锁内换用户坐标 行 3696-3697
    WMS->>WMS: mPolicy.setCurrentUserLw 行 3698
    WMS->>RWC: switchUser 行 3702
    RWC->>RWC: 移除 PINNED 栈并遍历 root task 行 1883-1891
    RWC-->>WMS: 新用户栈顶就位
    WMS->>WMS: performSurfacePlacement 立即布局 行 3703
    UC->>WMS: 后台 setCurrentProfileIds 行 1595-1596
    WMS->>WMS: 只换 profile 数组不重排 行 3688-3692
    WS->>WMS: showToCurrentUser 或 isCurrentProfile 行 3807 与 3720
    WMS-->>WS: 返回可见性结果
    DC->>HEL: 取 DisplayWindowPolicyController 行 69-74
    HEL-->>DC: 无控制器默认放行 true
    DMS->>DMS: 虚拟屏创建时登记控制器 行 1435-1437
```

**看图要点**：用户坐标推送、addWindow 三重校验、切用户持锁重排、单窗口可见性、虚拟屏策略五条线在 WMS 汇合。

---

## Stage 1：先建立「用户坐标」——WMS 自己记着当前是谁

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **543-552**（两个字段及注释）、行 **3688-3726**（`setCurrentProfileIds` / `setCurrentUser` / `isCurrentProfile`）。

**先看什么（带着问题）**：
1. `mCurrentUserId` 是谁写进来的？WMS 会主动去 AMS 查吗？
2. 为什么 `mCurrentProfileIds` 是数组，而不是一个 int？
3. `isCurrentProfile` 有哪两条匹配路径？
4. `setCurrentProfileIds` 和 `setCurrentUser` 的差别是什么？

**答案要点（读完核对）**：
1. 行 547 `int mCurrentUserId;`，行 552 `int[] mCurrentProfileIds = new int[] {};`。注释明说「Don't show windows of non-current user」——它是**可见性判定的本地镜像**，由 `UserController` 单向推送（前台走 `setCurrentUser`，后台走 `setCurrentProfileIds`）。
2. 一个主用户可以带多个 profile（工作资料、儿童模式等），它们共享前台；写成数组是为了 `isCurrentProfile` 能一次匹配多个 userId。
3. 行 3720-3726：先判 `userId == mCurrentUserId`，再遍历 `mCurrentProfileIds`，任一命中即返回 true。
4. 行 3688-3692 的 `setCurrentProfileIds` 只换数组、持锁但不重排窗口树；行 3694-3717 的 `setCurrentUser` 换用户 + 通知 Policy + `mRoot.switchUser` + 立即布局 + 按用户改密度。**后台启动只推 profile，不抢前台**。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant UC as UserController
    participant WMS as WindowManagerService
    participant APP as 调用方

    UC->>WMS: 前台 setCurrentUser userId 与 profile 行 3694
    WMS->>WMS: 行 3696 换 mCurrentUserId 行 3697 换 mCurrentProfileIds
    WMS->>WMS: mPolicy.setCurrentUserLw 行 3698
    WMS->>WMS: mRoot.switchUser 与立即布局 行 3702-3703
    WMS->>WMS: 按新用户改密度 行 3710-3717
    UC->>WMS: 后台 setCurrentProfileIds 行 3688
    WMS->>WMS: 只换 profile 数组 行 3688-3692 不重排窗口树
    Note over WMS: 后台启动只推 profile 不抢前台
    APP->>WMS: isCurrentProfile userId 行 3720
    alt userId 等于 mCurrentUserId
        WMS-->>APP: 返回 true 行 3720
    else 遍历 mCurrentProfileIds
        WMS-->>APP: 任一命中返回 true 否则 false 行 3721-3726
    end
    Note over WMS: mCurrentUserId 行 547 与 mCurrentProfileIds 行 552 是本地镜像
```

**看图要点**：WMS 不主动查 AMS，前台 setCurrentUser 与后台 setCurrentProfileIds 两条推送路径决定本地用户坐标，isCurrentProfile 是可见性判定入口。

**自测问题**：
- `mCurrentUserId` 初值是多少？为什么启动早期 `mCurrentProfileIds` 是空数组？（提示：先有「无人可见」的安全初态，再等 AMS 推送。）
- 如果 WMS 每次判可见性都跨进程问 AMS，会付出什么代价？（提示：布局是高频路径。）

---

## Stage 2：addWindow 的四道门——userId 只是其中一道

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1480-1502**（签名、`checkAddPermission`、进锁）、行 **1503-1552**（Display 存在性 / `hasAccess` / 重复添加 / Presentation 类型）、行 **1554-1566**（userId 校验）。

**先看什么（带着问题）**：
1. 哪些校验在 `synchronized (mGlobalLock)` 之外？为什么可以放外面？
2. `requestUserId` 与 `session.mUid` 不一致时，WMS 信谁？
3. Display 不存在、无访问权、userId 非法分别返回什么错误码？
4. `TYPE_PRIVATE_PRESENTATION` 与 `TYPE_PRESENTATION` 各要求什么样的 Display？

**答案要点（读完核对）**：
1. 行 1488 `mPolicy.checkAddPermission(...)` 是只读类型鉴权，行 1495-1497 取 `callingUid/callingPid` 并 `clearCallingIdentity`，都在锁外；行 1500 才 `synchronized (mGlobalLock)`。这样缩短持锁时间。
2. 行 1554 `UserHandle.getUserId(session.mUid)` 从 Binder 会话反解真实用户；行 1555 若与 `requestUserId` 一致直接采用（热点零跨进程）；不一致才走行 1557 `mAmInternal.handleIncomingUser(...)`，失败返回 `ADD_INVALID_USER`（行 1562），通过后才采用客户端值（行 1565）。
3. Display 为空 → `ADD_INVALID_DISPLAY`（行 1510）；`!displayContent.hasAccess(session.mUid)` → `ADD_INVALID_DISPLAY`（行 1512-1518）；重复添加 → `ADD_DUPLICATE_ADD`（行 1520-1523）；私有 Presentation 落非私有屏 → `ADD_PERMISSION_DENIED`（行 1540-1545）；公共 Presentation 落非公共演示屏 → `ADD_INVALID_DISPLAY`（行 1547-1552）。
4. `TYPE_PRIVATE_PRESENTATION` 要求 `displayContent.isPrivate()`；`TYPE_PRESENTATION` 要求 `displayContent.getDisplay().isPublicPresentation()`。这两道是「窗口类型必须与屏的能力匹配」。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant APP as App
    participant WMS as WindowManagerService
    participant AMI as ActivityManagerInternal

    APP->>WMS: addWindow 行 1480
    WMS->>WMS: mPolicy.checkAddPermission 锁外 行 1488
    WMS->>WMS: 取 callingUid 与 callingPid 并 clearCallingIdentity 行 1495-1497
    WMS->>WMS: synchronized mGlobalLock 行 1500
    alt Display 为空或 hasAccess 失败
        WMS-->>APP: ADD_INVALID_DISPLAY 行 1510 与 1512-1518
    else 重复添加
        WMS-->>APP: ADD_DUPLICATE_ADD 行 1520-1523
    else 私有 Presentation 落非私有屏
        WMS-->>APP: ADD_PERMISSION_DENIED 行 1540-1545
    else 公共 Presentation 落非公共演示屏
        WMS-->>APP: ADD_INVALID_DISPLAY 行 1547-1552
    else 其余校验通过
        WMS->>WMS: UserHandle.getUserId session.mUid 行 1554
        alt requestUserId 与 session.mUid 用户一致
            WMS->>WMS: 直接采用 零跨进程 行 1555
        else 不一致
            WMS->>AMI: handleIncomingUser 行 1557
            alt 校验失败
                WMS-->>APP: ADD_INVALID_USER 行 1562
            else 校验通过
                WMS->>WMS: 采用客户端 userId 行 1565
            end
        end
        WMS-->>APP: 加窗成功
    end
```

**看图要点**：addWindow 的四道门按 Display 存在性、访问权与类型匹配、userId 校验依次展开，热点路径上 userId 一致时零跨进程。

**自测问题**：
- 客户端能否伪造 userId 往别的用户屏幕塞窗口？哪一行挡住了？
- 为什么 `checkAddPermission` 放锁外不会破坏一致性？（提示：它不读写窗口树。）

---

## Stage 3：切换用户——从 UserController 到整棵窗口树

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\am\UserController.java` 行 **1570-1602**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **3694-3717**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\RootWindowContainer.java` 行 **1876-1904**。

**先看什么（带着问题）**：
1. `UserController` 的前台/后台分支各做什么？哪一行真正调到 WMS？
2. `setCurrentUser` 在锁里做了几件事？顺序能否打乱？
3. `RootWindowContainer.switchUser` 对 PINNED 栈、旧用户栈顶、新用户栈顶分别做了什么？
4. 为什么切完要立刻 `performSurfacePlacement()`？

**答案要点（读完核对）**：
1. 行 1581 前台分支：`updateCurrentProfileIds()` 后行 1582 `mInjector.getWindowManager().setCurrentUser(userId, getCurrentProfileIds())`；随后行 1587 `setSwitchingUser(true)`、设备有安全锁时行 1590 `lockNow(null)`。后台分支行 1595-1596 只 `setCurrentProfileIds(...)`，不换当前用户。
2. WMS 行 3695 `synchronized (mGlobalLock)`，依次：3696 换 `mCurrentUserId`、3697 换 profile 数组、3698 `mPolicy.setCurrentUserLw(newUserId)`、3702 `mRoot.switchUser(newUserId)`、3703 `mWindowPlacerLocked.performSurfacePlacement()`、3710-3714 按新用户改 forced density。顺序是「先改坐标，再通知策略，再重排，再布局」。
3. `RootWindowContainer` 行 1883 `removeRootTasksInWindowingModes(WINDOWING_MODE_PINNED)` 移除画中画；行 1885 把旧用户栈顶存进 `mUserRootTaskInFront`；行 1889-1891 遍历所有 root task 调 `switchUser(userId)`；行 1893 取新用户旧栈顶，取不到就用 Home（行 1895-1897），最后 moveToFront 或恢复 Home（行 1899-1903）。
4. 行 3703 当帧重排布局，避免旧用户窗口在新用户画面里多留一帧；这也是「切用户会卡一下」的直接来源（持锁做全量布局）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant UC as UserController
    participant WMS as WindowManagerService
    participant POL as PhoneWindowManager
    participant RWC as RootWindowContainer

    UC->>WMS: setCurrentUser userId 与 profile 行 1582
    Note over UC: 前台分支先 updateCurrentProfileIds 行 1581 再 setSwitchingUser true 行 1587 有安全锁时 lockNow 行 1590
    WMS->>WMS: synchronized mGlobalLock 行 3695
    WMS->>WMS: 换 mCurrentUserId 与 profile 数组 行 3696-3697
    WMS->>POL: setCurrentUserLw 行 3698
    WMS->>RWC: switchUser 行 3702
    RWC->>RWC: removeRootTasksInWindowingModes PINNED 行 1883
    RWC->>RWC: 旧用户栈顶存入 mUserRootTaskInFront 行 1885
    RWC->>RWC: 所有 root task 调 switchUser 行 1889-1891
    RWC->>RWC: 取新用户旧栈顶 取不到用 Home 行 1893-1897
    RWC->>RWC: moveToFront 或恢复 Home 行 1899-1903
    RWC-->>WMS: 完成
    WMS->>WMS: performSurfacePlacement 当帧布局 行 3703
    WMS->>WMS: 按新用户改 forced density 行 3710-3714
    WMS-->>UC: 返回
```

**看图要点**：setCurrentUser 在锁内按改坐标、通知策略、重排窗口树、立即布局的顺序执行，顺序不能打乱，重排布局也是切用户卡顿的来源。

**自测问题**：
- 后台启动一个用户，`mCurrentUserId` 会变吗？旧用户窗口会消失吗？
- 切回旧用户为什么能快速恢复原来的栈顶？（提示：`mUserRootTaskInFront`。）

---

## Stage 4：单个窗口的可见性——mShowUserId 与两条豁免

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java` 行 **307**、**1147**、**3758-3804**（`showForAllUsers`）、**3807-3826**（`showToCurrentUser`）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityRecord.java` 行 **9422-9424**。

**先看什么（带着问题）**：
1. `mShowUserId` 在哪里赋值？它等于窗口 uid 吗？
2. `showToCurrentUser` 的「全屏特例」判的是什么？
3. `showForAllUsers()` 为真意味着什么？哪些窗口会命中？
4. ActivityRecord 的判定与 WindowState 有何对应关系？

**答案要点（读完核对）**：
1. 行 307 声明 `final int mShowUserId;`，行 1147 构造时由传入的 `showUserId` 赋值。它是「这个窗口展示给哪个用户」的标签，不等同于进程 uid。
2. 行 3813-3822：若窗口类型小于 `FIRST_SYSTEM_WINDOW`、Activity 标记 `mShowForAllUsers`，且窗口 frame 完全覆盖 display frame，则直接返回 true（注释「Is a fullscreen window, like the clock alarm. Show to everyone.」）。
3. 行 3758 起的 `showForAllUsers()` 按窗口 type 白名单判断，最后要求 `mOwnerCanAddInternalSystemWindow`——只有系统能创建对所有用户可见的窗口。
4. 行 3825-3826 最终判定：`win.showForAllUsers() || mWmService.isCurrentProfile(win.mShowUserId)`；`ActivityRecord.java` 行 9422-9424 是同款 `mShowForAllUsers || mWmService.isCurrentProfile(mUserId)`。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AR as ActivityRecord
    participant WS as WindowState
    participant WMS as WindowManagerService

    AR->>WS: 传入 showUserId 赋值 mShowUserId 行 307 与 行 1147
    WS->>WS: showToCurrentUser 行 3807
    alt 小于 FIRST_SYSTEM_WINDOW 且 mShowForAllUsers 且 frame 覆盖 display
        WS-->>AR: 直接返回 true 行 3813-3822
    else 常规路径
        WS->>WS: showForAllUsers 检查 type 白名单与 mOwnerCanAddInternalSystemWindow 行 3758
        alt showForAllUsers 为 true
            WS-->>AR: 对所有用户可见
        else 走当前用户判定
            WS->>WMS: isCurrentProfile mShowUserId 行 3720
            alt userId 等于 mCurrentUserId 或在 profile 数组
                WMS-->>WS: 返回 true
                WS-->>AR: 窗口可见
            else 非当前 profile
                WMS-->>WS: 返回 false
                WS-->>AR: 窗口不可见
            end
        end
    end
    Note over AR: ActivityRecord 行 9422-9424 同款判定 mShowForAllUsers 或 isCurrentProfile
```

**看图要点**：窗口可见性有全屏特例与 type 白名单两条豁免，最终都落到 win.showForAllUsers 或 isCurrentProfile(mShowUserId)。

**自测问题**：
- 设了 `showForAllUsers` 但窗口不是全屏，是否一定对所有人可见？（提示：还要看 type 白名单与内部系统窗口权限。）
- 工作资料窗口为什么能和主用户同屏？（提示：`isCurrentProfile` 遍历 profile 数组。）

---

## Stage 5：显示策略的真实载体——不是 DisplayWindowPolicy

**打开**：
- `源码根目录\frameworks\base\core\java\android\window\DisplayWindowPolicyController.java` 行 **35**、**59-63**（默认窗口模式）、**85-90**、**98-104**、**109-131**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayWindowPolicyControllerHelper.java` 行 **30**、**53-56**、**69-74**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java` 行 **706-708**、**2749**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\display\DisplayManagerService.java` 行 **262**、**1310**、**1435-1437**。

**先看什么（带着问题）**：
1. 本基线到底有没有 `DisplayWindowPolicy.java`？如果没有，真实类叫什么、在哪个包？
2. 控制器默认支持哪些窗口模式？怎么放开分屏/小窗？
3. Helper 在控制器为 null 时返回什么？为什么这样设计？
4. 控制器是什么时候、按什么键登记的？
5. `keepActivityOnWindowFlagsChanged` 返回 false 的后果是什么？

**答案要点（读完核对）**：
1. 本基线**不存在** `DisplayWindowPolicy.java`（`find` 无结果）。真实载体是 `android.window.DisplayWindowPolicyController`，类声明在 `frameworks/base/core/java/android/window/DisplayWindowPolicyController.java` 行 35。
2. 构造函数行 59-63 默认只加入 `WINDOWING_MODE_FULLSCREEN`；行 98-104 `setSupportedWindowingModes(Set<Integer>)` 可整体替换支持集合；行 85-90 `isWindowingModeSupported` 查询。
3. Helper 行 53-56 构造时通过 `mDisplayManagerInternal.getDisplayWindowPolicyController(displayId)` 取实例；行 69-74 若为 null 直接返回 true——**普通屏不受影响，策略是「默认放行 + 注入式约束」**。
4. `DisplayContent.java` 行 2749 创建 Helper；`DisplayManagerService.java` 行 262 初始化 `mDisplayWindowPolicyControllers`，行 1435-1437 在 `createVirtualDisplayInternal`（行 1310）里按 displayId `put(displayId, Pair.create(virtualDevice, dwpc))`。
5. 抽象方法行 125-127 `keepActivityOnWindowFlagsChanged`，文档注释行 122-123 说明返回 false 时 Activity 不能留在该屏，task 会被移回默认 Display——这是策略产生强制力的地方。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DMS as DisplayManagerService
    participant VD as VirtualDevice
    participant DWPC as DisplayWindowPolicyController
    participant DC as DisplayContent
    participant HEL as DisplayWindowPolicyControllerHelper
    participant DMI as DisplayManagerInternal

    DMS->>DMS: 初始化 mDisplayWindowPolicyControllers 行 262
    DMS->>VD: createVirtualDisplayInternal 行 1310
    DMS->>DWPC: 构造时默认只加 WINDOWING_MODE_FULLSCREEN 行 59-63
    DMS->>DMS: put displayId 与 virtualDevice 和 dwpc 对 行 1435-1437
    DC->>HEL: 创建 Helper 行 2749
    HEL->>DMI: getDisplayWindowPolicyController displayId 行 53-56
    DMI-->>HEL: 返回控制器或 null
    alt 控制器为 null
        HEL-->>DC: 方法直接返回 true 放行 行 69-74
    else 已有控制器
        DC->>DWPC: isWindowingModeSupported 行 85-90
        DWPC-->>DC: 返回是否支持该窗口模式
        DC->>DWPC: keepActivityOnWindowFlagsChanged 行 125-127
        alt 返回 false
            DWPC-->>DC: task 移回默认 Display
        else 返回 true
            DWPC-->>DC: Activity 留在该屏
        end
    end
    Note over DWPC: setSupportedWindowingModes 可整体替换支持集合 行 98-104
```

**看图要点**：真实策略载体是 android.window 包的 DisplayWindowPolicyController，Helper 在控制器为 null 时默认放行，只有虚拟屏登记控制器后才产生限制。

**自测问题**：
- 为什么车机后排屏适合用这个控制器，而不是在 App 里判断？
- 如果某块虚拟屏没有注册控制器，`canContainActivities` 会放行还是拒绝？

---

## Stage 6：动手验证——把源码和运行时对上号

**打开**：不需要新源码；用 `adb` 对照 Stage 1/3/4 的落点。

**先看什么（带着问题）**：
1. `dumpsys window windows` 每行末尾的 `u0` / `u10` 对应哪个字段？
2. 切用户前后，非当前用户窗口是消失还是只是不可见？
3. `dumpsys display` 能否看到策略控制器？

**答案要点（读完核对）**：
```bash
adb shell dumpsys activity users
adb shell dumpsys window windows | grep -E "u[0-9]+|Window #"
adb shell dumpsys window displays
adb shell dumpsys display | grep -A 6 DisplayWindowPolicyController
adb logcat -c
adb shell am switch-user 10
adb logcat -s WindowManagerService | grep -iE "switchUser|setCurrentUser"
```
- `u10` 就是 `WindowState.mShowUserId` 的 dump 输出（`WindowState.java` 行 4572）。
- 切用户后非当前用户窗口仍在窗口树里，只是可见性判定为 false（`showToCurrentUser` 行 3807）。
- `dumpsys display` 的策略段对应 `DisplayManagerService` 的 `mDisplayWindowPolicyControllers`（行 2578-2584 的 dump 代码）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant DA as dumpsys activity users
    participant DW as dumpsys window
    participant DD as dumpsys display
    participant AM as am 命令
    participant LC as logcat

    ADB->>DA: dumpsys activity users
    DA-->>ADB: 当前用户与 profile 列表
    ADB->>DW: dumpsys window windows 过滤 u 数字与 Window
    DW-->>ADB: 每窗口 u 后缀对应 mShowUserId 行 4572
    ADB->>ADB: 对照当前用户判断可见性
    ADB->>DW: dumpsys window displays
    DW-->>ADB: 显示与虚拟屏信息
    ADB->>DD: dumpsys display 过滤 DisplayWindowPolicyController
    DD-->>ADB: mDisplayWindowPolicyControllers dump 行 2578-2584
    ADB->>LC: logcat -c 清空日志
    ADB->>AM: am switch-user 10
    AM->>LC: 触发用户切换
    ADB->>LC: 读取 WindowManagerService 日志 switchUser 与 setCurrentUser
    LC-->>ADB: 切换日志
    Note over ADB: u10 窗口仍在窗口树 只是 showToCurrentUser 返回 false
```

**看图要点**：dumpsys 输出的 u 后缀就是 mShowUserId，切用户后非当前用户窗口仍在窗口树但可见性为 false，卡顿优先怀疑 setCurrentUser 锁内重排。

**自测问题**：
- dump 里某窗口显示 `u10`，但当前用户是 0，它为什么还存在于列表里？
- 切用户后画面卡顿，应该优先怀疑哪一段持锁操作？（提示：Stage 3 的 3702-3703。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **类名迁移**：网上大量文章写 `DisplayWindowPolicy`，本基线已迁移为 `android.window.DisplayWindowPolicyController`（行 35），路径在 `core/java/android/window/`，不在 `services/core/.../wm/`。按旧名找必然落空。
2. **`mCurrentUserId` 不是查询结果**：它是 AMS 推送的本地镜像；`UserController.java` 行 1582 前台推、行 1596 后台只推 profile。
3. **后台启动不换用户**：`setCurrentProfileIds`（行 3688）只改数组，不触发 `switchUser`，别把它当成 `setCurrentUser`。
4. **userId 校验不是无条件跨进程**：只有 `requestUserId != session.mUid` 的用户时才调 `handleIncomingUser`（行 1555-1557），一致时零开销。
5. **`mShowUserId` 不是 uid**：它是展示用户标签；`isCurrentProfile` 才是判定入口。
6. **Profile 窗口本就该显示**：`isCurrentProfile` 行 3720-3726 明确把 profile 算当前用户，不要误判为 bug。
7. **策略默认放行**：Helper 行 69-74 在无控制器时返回 true；只有虚拟屏/车机屏注入控制器后才产生限制。
8. **厂商行号漂移**：本基线 `setCurrentUser` 行 3694、`switchUser` 行 1876、`addWindow` 行 1480 与专题正文一致；但 `ActivityRecord.showToCurrentUser` 实际在行 9422（专题写 9421-9424 为块范围），以方法名检索为准。

---

## 通关标准

- 能用自己的话讲出主链：**UserController 推用户坐标 → WMS 存本地镜像 → addWindow 做 Display/类型/userId 三重校验 → setCurrentUser 持锁重排窗口树并立即布局 → WindowState 按 mShowUserId 判可见性 → 虚拟屏策略控制器决定「什么能放」**。
- 能在源码里指出关键分支：前台/后台切换（`UserController` 行 1581 vs 1595）、userId 一致/不一致（WMS 行 1555）、Presentation 两种类型（行 1540/1547）、控制器 null 放行（Helper 行 71）。
- 能回答本文全部自测问题，尤其是「DisplayWindowPolicy 在哪」与「后台启动为什么不换用户」。
- 能独立完成 Stage 6 的 adb 验证，并说清 `u10` 来自哪个字段。

---

## 回到专题

读完回到 [`多用户与显示策略.md`](../10_multiuser_display/多用户与显示策略.md)，按章节把路线串成原理：

- 第 1 章「功能说明与设计理念」——核对「用户维度」与「Display 维度」两条正交线。
- 第 2 章 2.1-2.6——逐段对照本文 Stage 1-5 的代码；2.4 是切换交汇点，2.6 是策略载体。
- 第 3 章「执行流程」——用两张时序图复核调用顺序，注意前台/后台分支。
- 第 4 章 Q1/Q2/Q3/Q5/Q7——检验能否用本文核实的行号作答。
- 第 8 章 8.1 易错点——与本文卡点清单互相印证。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
