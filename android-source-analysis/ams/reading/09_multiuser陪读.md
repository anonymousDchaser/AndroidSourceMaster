# 多用户管理 · 源码陪读

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ams/09_multiuser/多用户管理.md`](../09_multiuser/多用户管理.md)（原理、Top10 面试题、模块关系看专题；本文只负责「读码路线 + 提问脚本」）
> **前置知识**：知道 `uid` 是 Linux 的用户标识；知道 `FLAG_RECEIVER_REGISTERED_ONLY` 只发给动态注册接收者；知道 Handler 异步消息会把一个流程拆成多段。
> **预计时长**：约 120–150 分钟（5 个 Stage；Stage 2、Stage 3 是全链路，建议连续读完再自测）。
> **源码基线**：`源码根目录`（Git Bash 前缀 `/path/to/aosp`）；下列行号均在该基线亲自 Grep/Read 核实。
> **一句话路线**：先背 uid 分段与六态 → 读 `startUser` 注释拿到广播地图 → 跟启动/解锁链路 → 拆切换屏障 → 看停止、headless 与 AMS 初始化。

**全景时序图**：

```mermaid
sequenceDiagram
    participant UH as UserHandle
    participant AMS as ActivityManagerService
    participant UC as UserController
    participant SM as StorageManager
    participant PM as PackageManager
    participant FG as FgThread
    Note over UH: uid 等于 userId 乘 100000 加 appId 行 370-372
    AMS->>UC: startUser 行 1446
    UC->>UC: checkCallingPermission 行 1450
    UC->>UC: startUserNoChecks 行 1455
    UC->>UC: startUserInternal 行 1467
    UC->>UC: onBeforeStartUser 行 1635
    UC->>UC: 发 USER_START_MSG 行 1640
    alt foreground 为真
        UC->>UC: moveUserToForeground 行 1673
    else 后台启动
        UC->>UC: finishUserBoot 行 1677
    end
    UC->>SM: isUserKeyUnlocked 行 647
    UC->>PM: startPersistentApps MATCH_DIRECT_BOOT_UNAWARE 行 713-716
    UC->>UC: finishUserUnlocked 发 ACTION_USER_UNLOCKED 行 720
    UC->>FG: post 发 BOOT_COMPLETED 行 846
    AMS->>UC: switchUser 行 1808
    UC->>UC: dispatchUserSwitch 屏障 行 1951
    UC->>UC: moveUserToForeground 行 2079
    UC->>UC: finishUserStopped 最后 forceStopUser 行 1168
```

**看图要点**：多用户的主线就是 `UserController` 的状态机：先 `startUserInternal` 分岔前台/后台，再走解锁三连，切换时用观察者屏障归零才推进，最后停止用户时先广播解除锁定、最后才 `forceStopUser` 杀进程。

---

## Stage 1：地基——uid 分段与六态状态机

- **打开 1**：`源码根目录\frameworks\base\core\java\android\os\UserHandle.java` 行 46、51、59、105、282、370-372、396
- **打开 2**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\UserState.java` 行 39-49、56-57、95-99

**先看什么（带着问题）**：
1. 同一个 app 在 user 0 和 user 10 下 uid 为什么不同？换算公式是什么？
2. `USER_ALL = -1` / `USER_CURRENT = -2` 能拿去算 uid 吗？
3. 为什么用户不能用一个布尔量 `running` 表达，非要六个状态？
4. `setState` 的前置校验体现在哪里？

**答案要点（读完核对）**：
1. `PER_USER_RANGE = 100000`（行 46）；合成 `uid = userId * 100000 + appId % 100000`（行 370-372）；反解 `userId = uid / 100000`（行 282）、`appId = uid % 100000`（行 396）。所以 appId=10086 在 user 0 是 10086，在 user 10 是 1010086。
2. `USER_ALL`（行 51）、`USER_CURRENT`（行 59）是伪 id，用于广播/查询语义；`USER_SYSTEM = 0`（行 105）才是真实系统用户 id。伪 id 不参与 uid 换算。
3. 六态在 `UserState.java` 行 39-49：`BOOTING(0)` / `RUNNING_LOCKED(1)` / `RUNNING_UNLOCKING(2)` / `RUNNING_UNLOCKED(3)` / `STOPPING(4)` / `SHUTDOWN(5)`，初值 `BOOTING`（行 56），`lastState` 也初始化为 `BOOTING`（行 57）。
4. `UserState` 行 95-99 的 `setState` 会校验：不是 BOOTING 不能按启动路径走、SHUTDOWN 不能再变更等，配合 `UserController` 里的 `setState(from, to)` 形成前置状态门禁。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant UH as UserHandle
    participant US as UserState
    participant UC as UserController
    Note over UH: PER_USER_RANGE 100000 行 46
    UH->>UH: 合成 uid userId 乘 100000 加 appId 行 370-372
    UH->>UH: 反解 userId 与 appId 行 282 行 396
    Note over UH: USER_ALL 行 51 与 USER_CURRENT 行 59 为伪 id 不参与换算
    US->>US: 六态 BOOTING 到 SHUTDOWN 行 39-49
    US->>US: 初值 BOOTING 行 56
    UC->>US: setState from to
    US->>US: 前置状态校验 行 95-99
```

**看图要点**：uid 分段只是乘法公式，伪 id 不进换算；真正的约束在 `UserState.setState` 的前置校验，六态不允许跳级。

**自测问题**：
- Q1-1：uid 1010086 属于哪个用户、appId 是多少？（user 10，appId 10086）
- Q1-2：`ACTION_LOCKED_BOOT_COMPLETED` 在哪个状态附近发？（刚进入 `RUNNING_LOCKED`，见 Stage 3）

---

## Stage 2：启动地图——先读方法注释，再读主干

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\UserController.java` 行 1414-1445（**方法注释**）、行 1446-1453（入口）
- **打开 2**：同文件行 1467-1472、1631-1699（`startUserInternal` 主干）

**先看什么（带着问题）**：
1. Google 把广播顺序写在了哪里？为什么先读注释比先读代码高效？
2. `startUser` 入口做了什么权限检查？真正干活的又是谁？
3. 前台启动和后台启动在哪一行分岔？分岔之后还会汇合吗？
4. `ACTION_USER_STARTING` 发给谁、需要什么权限？

**答案要点（读完核对）**：
1. 注释行 1417-1439 直接列出广播顺序：`USER_STARTED` → `USER_BACKGROUND`（仅 `foreground=false`）→ `USER_FOREGROUND` / `USER_SWITCHED`（仅 `foreground=true`）→ `USER_STARTING`（有序）→ `LOCKED_BOOT_COMPLETED`（有序）→ `USER_UNLOCKED` → `PRE_BOOT_COMPLETED`（仅升级后）→ `USER_INITIALIZE`（仅首次）→ `BOOT_COMPLETED`（有序）。这是最权威的一手地图。
2. 入口 `startUser` 行 1446，`checkCallingPermission(INTERACT_ACROSS_USERS_FULL, "startUser")`（行 1450），随后 `startUserNoChecks`（行 1455）→ `startUserInternal`（行 1467）。
3. 主干：BOOTING 时先 `onBeforeStartUser`（行 1635）再发 `USER_START_MSG`（行 1640），注释行 1637-1639 强调它必须排在广播前面；前台额外发 `USER_CURRENT_MSG` / `REPORT_USER_SWITCH_MSG` 并挂 3 秒超时（行 1645-1652）；发 `ACTION_USER_STARTED`（行 1661-1667，仅动态注册者）。
4. **关键分岔在行 1671-1679**：前台走 `moveUserToForeground`（行 1673），后台走 `finishUserBoot`（行 1677）。前台路径最终也会汇入 `finishUserBoot`，只是先切了 Task 栈。
5. `ACTION_USER_STARTING` 行 1683-1697：`FLAG_RECEIVER_REGISTERED_ONLY`、要求 `INTERACT_ACROSS_USERS`（行 1695）、发给 `USER_ALL`（行 1697）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant UC as UserController
    Caller->>UC: startUser 行 1446
    UC->>UC: checkCallingPermission INTERACT_ACROSS_USERS_FULL 行 1450
    UC->>UC: startUserNoChecks 行 1455
    UC->>UC: startUserInternal 行 1467
    UC->>UC: onBeforeStartUser 行 1635
    UC->>UC: 发 USER_START_MSG 行 1640
    alt foreground 为真
        UC->>UC: 发 USER_CURRENT_MSG 并挂 3 秒超时 行 1645-1652
    end
    UC->>UC: 发 ACTION_USER_STARTED 仅动态注册者 行 1661-1667
    alt 行 1671-1679 分岔
        UC->>UC: 前台 moveUserToForeground 行 1673
    else 后台
        UC->>UC: finishUserBoot 行 1677
    end
    UC->>UC: 发 ACTION_USER_STARTING 行 1683-1697
    Note over UC: 广播顺序以注释行 1417-1439 为地图
```

**看图要点**：`startUser` 只做权限检查后转 `startUserInternal`，行 1671-1679 是前台/后台唯一分岔点，`ACTION_USER_STARTING` 只发给动态注册者。

**自测问题**：
- Q2-1：后台启动一个用户会发 `ACTION_USER_SWITCHED` 吗？（不会，那是前台路径 `sendUserSwitchBroadcasts` 才发，见 Stage 4）
- Q2-2：`USER_UNLOCKED` 和 `BOOT_COMPLETED` 谁先？（`USER_UNLOCKED` 先，见 Stage 3）

---

## Stage 3：Direct Boot 分界线——解锁三连

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\UserController.java` 行 552-620（`finishUserBoot`）
- **打开 2**：同文件行 641-688（`finishUserUnlocking`）、行 694-770（`finishUserUnlocked`）、行 773-863（`finishUserUnlockedCompleted`）

**先看什么（带着问题）**：
1. 为什么存储明明已解锁，状态机还要先进 `RUNNING_LOCKED`？
2. 「陈旧用户」检查 `mStartedUsers.get(userId) != uss` 为什么反复出现？
3. 哪一行的代码证明「不感知 Direct Boot 的应用」直到解锁后才被拉起？
4. `BOOT_COMPLETED` 的三个 flag 各自解决什么问题？

**答案要点（读完核对）**：
1. 行 563-566 的注释明说：必须走完所有生命周期状态以发出一致的开发者事件，所以先 `setState(BOOTING, RUNNING_LOCKED)`（行 567）再继续，不允许跳级。
2. 陈旧检查出现在行 558、650、701、778：流程跨多个 handler 消息，中途用户可能被停止又重建，旧 `UserState` 对象的回调必须丢弃。
3. `finishUserUnlocking` 行 647 用 `StorageManager.isUserKeyUnlocked(userId)` 把关，密钥没解锁直接 `return false`；行 673 才推进到 `RUNNING_UNLOCKING`。
4. `finishUserUnlocked` 行 704 推进到 `RUNNING_UNLOCKED`；**行 713-716** 是关键证据：`startPersistentApps(PackageManager.MATCH_DIRECT_BOOT_UNAWARE)` 与 `installEncryptionUnawareProviders(userId)`，说明 aware 组件在锁定期已跑过，这里补 unaware 的。行 720 发 `ACTION_USER_UNLOCKED`，行 722-723 带 `FLAG_RECEIVER_REGISTERED_ONLY`，静态接收者收不到。
5. profile 特殊处理：行 605-616 父用户没解锁就不解锁自己；行 730-753 解锁后给父用户发 `ACTION_PROFILE_ACCESSIBLE` / `ACTION_MANAGED_PROFILE_UNLOCKED`。
6. `BOOT_COMPLETED` 在 `finishUserUnlockedCompleted`：行 837 构造 intent，行 839-841 三个 flag（`NO_ABORT` / `INCLUDE_BACKGROUND` / `OFFLOAD`），经 `FgThread.getHandler().post`（行 846）与 widget 广播保序，行 855 在 resultReceiver 里才把 `mBootCompleted` 置 true。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant UC as UserController
    participant SM as StorageManager
    participant PM as PackageManager
    participant FG as FgThread
    UC->>UC: finishUserBoot 行 552
    UC->>UC: setState BOOTING 到 RUNNING_LOCKED 行 567
    alt 陈旧用户 mStartedUsers.get 不等于 uss 行 558
        UC-->>UC: 丢弃回调
    end
    UC->>UC: finishUserUnlocking 行 641
    UC->>SM: isUserKeyUnlocked 行 647
    alt 密钥未解锁
        UC-->>UC: return false
    end
    UC->>UC: setState RUNNING_UNLOCKING 行 673
    UC->>UC: finishUserUnlocked 行 694 推进 RUNNING_UNLOCKED 行 704
    UC->>PM: startPersistentApps MATCH_DIRECT_BOOT_UNAWARE 行 713-716
    UC->>UC: 发 ACTION_USER_UNLOCKED 行 720
    UC->>UC: finishUserUnlockedCompleted 行 773
    UC->>FG: post 发 BOOT_COMPLETED 行 846
    UC->>UC: resultReceiver 置 mBootCompleted true 行 855
```

**看图要点**：解锁是 `finishUserBoot → finishUserUnlocking → finishUserUnlocked → finishUserUnlockedCompleted` 四段 handler 接力，每一段都要重查陈旧用户和密钥状态；unaware 应用直到 `finishUserUnlocked` 才被拉起。

**自测问题**：
- Q3-1：为什么 `finishUserUnlocked` 用 `MATCH_DIRECT_BOOT_UNAWARE` 而不是 `MATCH_ALL`？（aware 的已在 RUNNING_LOCKED 拉起，这里只补 unaware）
- Q3-2：`FLAG_RECEIVER_OFFLOAD` 解决了什么问题？（开机大量自启不挤占主广播队列）

---

## Stage 4：切换——观察者屏障与会话有效性

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\UserController.java` 行 1808-1855（`switchUser`）
- **打开 2**：同文件行 149、155、1951-2016（`dispatchUserSwitch`）、行 2019-2023、2027-2044、2079-2088、2090-2144

**先看什么（带着问题）**：
1. `switchUser` 本身干活吗？前置校验有哪些？
2. `AtomicInteger` 计数屏障怎么工作？为什么还要判断会话对象是否相等？
3. 观察者超时会中断切换吗？两个超时阈值分别是多少？
4. 切换完成后给旧/新用户发的广播有什么权限差异？

**答案要点（读完核对）**：
1. `switchUser` 行 1808 只做校验与发消息；`USER_SWITCH_TIMEOUT_MS = 3 * 1000`（行 149），单观察者告警阈值 `LONG_USER_SWITCH_OBSERVER_WARNING_TIME_MS = 500`（行 155，注意不是 3000）。
2. `dispatchUserSwitch` 行 1957 `beginBroadcast()`；行 1964 `new AtomicInteger(observerCount)`；每个 `sendResult` 回调里行 1980 做单观察者告警、行 1988 做总超时告警（**只打日志不中断**），行 1997 `decrementAndGet()`，行 1998-1999 检查 `curWaitingUserSwitchCallbacks == mCurWaitingUserSwitchCallbacks`，归零且会话仍有效才 `sendContinueUserSwitchLU`（行 2000）。没有观察者时行 2011 直接继续。
3. 会话检查防止用户连续切换时旧会话的错误回调推进到过期目标。
4. `continueUserSwitch`（行 2027）之后 `moveUserToForeground`（行 2079）：`taskSupervisorSwitchUser`（行 2080）→ 有栈则 `taskSupervisorResumeFocusedStackTopActivity`（行 2084），没栈则 `startHomeActivity`（行 2082），再 `sendUserSwitchBroadcasts`（行 2087）。`ACTION_USER_SWITCHED` 发给 `USER_ALL` 且要求 `MANAGE_USERS`（行 2142-2144），普通应用收不到。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant UC as UserController
    participant OBS as 观察者
    Caller->>UC: switchUser 行 1808
    UC->>UC: 校验后发消息
    UC->>UC: dispatchUserSwitch 行 1951
    UC->>OBS: beginBroadcast 行 1957
    UC->>UC: new AtomicInteger observerCount 行 1964
    loop 每个观察者回调
        OBS->>UC: sendResult
        alt 单观察者超过 500 毫秒 行 155
            UC->>UC: 单观察者告警 行 1980
        end
        UC->>UC: decrementAndGet 行 1997
    end
    alt 计数归零且会话对象相等 行 1998-2000
        UC->>UC: sendContinueUserSwitchLU 行 2000
    end
    UC->>UC: continueUserSwitch 行 2027
    UC->>UC: moveUserToForeground 行 2079
    UC->>UC: taskSupervisorSwitchUser 行 2080
    UC->>UC: sendUserSwitchBroadcasts 行 2087
    Note over UC: 总超时 3000 毫秒 行 149 只打日志不中断
```

**看图要点**：屏障靠 `AtomicInteger` 计数归零加上会话对象相等两个条件才推进，超时只告警不中断，所以卡住的观察者会把切换拖住。

**自测问题**：
- Q4-1：某个观察者卡住 10 秒，切换会失败吗？（不会失败，会卡住直到它回调；超时只产生 error 日志）
- Q4-2：为什么必须有会话有效性检查？（连切两次时，旧会话的计数归零不应推进新目标）

---

## Stage 5：停止、headless 与 AMS 初始化

- **打开 1**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\UserController.java` 行 926（`stopUsersLU`）、行 1035-1069、行 1125-1169、行 2171（`handleIncomingUser`）、行 2341-2359（`sendBootCompleted`）、行 2361-2364（`onSystemReady`）
- **打开 2**：`源码根目录\frameworks\base\core\java\android\os\UserManager.java` 行 2029-2037
- **打开 3**：`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 行 8203-8209、8247

**先看什么（带着问题）**：
1. 停止用户是先杀进程还是先广播？中间留了什么窗口？
2. 延迟上锁（`delayUserDataLocking`）在哪里参与决策？
3. headless 模式下 system user 的 `BOOT_COMPLETED` 会发吗？
4. AMS 把哪三个资源项传给 `UserController`？

**答案要点（读完核对）**：
1. 停止顺序：行 1037 `setState(STOPPING)` → 行 1038 同步 UMS → 行 1051-1066 发 `ACTION_USER_STOPPING`（带 `EXTRA_SHUTDOWN_USERSPACE_ONLY`）→ 行 1069 `clearBroadcastQueueForUser` 清陈旧广播 → `ACTION_SHUTDOWN` → `finishUserStopped`（行 1125）。
2. `finishUserStopped` 行 1143 校验状态必须是 SHUTDOWN 且对象未换；行 1148-1149 从 `mStartedUsers` / `mUserLru` 移除；行 1157 `updateUserToLockLU` 决定是否重新上锁（返回 `USER_NULL` 则不锁）；**最后**行 1168 `forceStopUser(userId, "finish user")` 杀进程。所以有保存数据的窗口。
3. `isHeadlessSystemUserMode()` 在 `UserManager.java` 行 2035-2037 读 `RoSystemProperties.MULTIUSER_HEADLESS_SYSTEM_USER`。`sendBootCompleted` 行 2349-2356：headless 且是 system user 时只发 `sendLockedBootCompletedBroadcast` 然后 `return`——车机 user 0 不会收到完整 `ACTION_BOOT_COMPLETED`。
4. AMS 行 8204-8209 读 `config_customUserSwitchUi` / `config_multiuserMaxRunningUsers` / `config_multiuserDelayUserDataLocking` 并 `setInitialConfig`；行 8247 `mUserController.onSystemReady()`，而 `onSystemReady`（行 2361-2364）本身很轻，只更新 profile 集合并上报唤醒事件。
5. 跨用户权限入口 `handleIncomingUser`（行 2171）把伪 userId 归一化并做权限校验，AMS 大量 Binder 入口都过它。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant AMS as ActivityManagerService
    participant UC as UserController
    participant UM as UserManager
    AMS->>UC: stopUsersLU 行 926
    UC->>UC: setState STOPPING 行 1037
    UC->>UC: 同步 UMS 行 1038
    UC->>UC: 发 ACTION_USER_STOPPING 行 1051-1066
    UC->>UC: clearBroadcastQueueForUser 行 1069
    UC->>UC: finishUserStopped 行 1125
    UC->>UC: updateUserToLockLU 行 1157
    UC->>UC: forceStopUser finish user 行 1168
    UC->>UM: isHeadlessSystemUserMode 行 2035
    alt headless 且是 system user 行 2349-2356
        UC->>UC: sendLockedBootCompletedBroadcast 后 return
    end
    AMS->>UC: setInitialConfig 行 8204-8209
    AMS->>UC: onSystemReady 行 8247
    Note over UC: handleIncomingUser 归一化伪 userId 行 2171
```

**看图要点**：停止用户是先置 STOPPING、发广播清队列，最后才 `forceStopUser` 杀进程，中间留出保存数据的窗口；headless 模式下 system user 收不到完整 `ACTION_BOOT_COMPLETED`。

**自测问题**：
- Q5-1：`clearBroadcastQueueForUser` 为什么必要？（用户停止后接收者进程可能已被杀，避免投递陈旧广播）
- Q5-2：车机上「应用装了却起不来」先查什么？（`am start` 默认作用于 current user，常是 10 而不是 0）

---

## 卡点清单（最容易看漏/看错）

1. **不要把 `startUser` 的注释当代码**：行 1414-1445 是文档，真正的入口在 1446，主干在 1467。广播顺序以注释为准，但实现位置要去 `finishUserBoot` / `finishUserUnlocked` / `finishUserUnlockedCompleted` 找。
2. **陈旧检查不是冗余**：行 558/650/701/778 反复出现，漏掉就会误以为状态机可以跳步。
3. **两个超时阈值别混**：总超时 3000ms（行 149），单观察者告警 500ms（行 155）；且超时不中断切换，只写日志。
4. **本基线有厂商定制痕迹**：`UserController.java` 行 580 有 `/// M: Reduce WTF for userdebug and eng load`（MTK 风格标记），说明 `finishUserBoot` 的 WTF 日志被厂商改过；比对 AOSP 时这里会有差异。
5. **headless 是配置驱动**：`isHeadlessSystemUserMode` 背后是只读系统属性，车机常见为 true；不要默认按手机 user 0 行为推理。
6. **Native 边界**：`StorageManager.isUserKeyUnlocked`（行 647/698）背后是 vold/FBE 密钥，本文只读接口语义，不展开 keymaster。
7. **WMS/ATMS 是转发**：`taskSupervisorSwitchUser` 等通过 `mInjector` 转到 `com.android.server.wm`，本 Stage 只认调用点。

---

## 通关标准

- 能不看文档讲出主链：`startUser` → `startUserInternal` → `finishUserBoot` → `finishUserUnlocking` → `finishUserUnlocked` → `finishUserUnlockedCompleted` → `BOOT_COMPLETED`。
- 能在源码里指出三个关键分支：前台/后台分岔（1671-1679）、Direct Boot 分界（713-716）、观察者屏障归零（1997-2000）。
- 能回答全部 10 道自测题，并解释为什么 `ACTION_BOOT_COMPLETED` 在车机 user 0 上可能收不到。

---

## 回到专题

- 回看设计要点：专题 `## 1. 功能说明与设计理念`（尤其 1.4 五个设计要点）
- 回看代码剖析：专题 `## 2. 核心代码剖析`（2.1 uid 分段、2.2-2.4 状态机与广播、2.5 观察者屏障、2.8 headless）
- 回看时序图：专题 `## 3. 执行流程`（3.1 状态机、3.2 前台启动、3.3 切换屏障）
- 回看面试答案：专题 `## 4. 大厂面试题 Top 10`（Q1/Q3/Q5/Q10）
- 回看车机提示：专题 `## 8. 教学专家补充`（8.3 版本差异）

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
