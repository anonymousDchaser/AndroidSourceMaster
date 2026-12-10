# AMS Demo 04：多用户定制（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13` 案例 4 ｜ 机制基础：`ams/09`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`services/core/java/com/android/server/am/UserController.java`、`UserState.java`、`ActivityManagerService.java`、`ProcessList.java`、`services/core/java/com/android/server/wm/RootWindowContainer.java`、`Task.java`、`core/java/android/os/UserManager.java`、`services/core/java/com/android/server/pm/UserManagerService.java`
> 一句话摘要：多用户不是“多套桌面”，而是**一套按 uid 隔离的进程/数据命名空间，加一个全局唯一的用户状态机，加每个用户各自的任务栈恢复点**；切换慢，慢在状态机推进、FBE 解锁与任务栈恢复，不在切换动画。

---

## 一、场景与需求

### 1.1 手机视角：访客、工作资料、儿童模式

用户点“切换用户”后 1 到 2 秒内完成，且切回时原用户任务栈还在。工作资料与个人资料之间，联系人、相册、文件必须互不可见。这四条对应 **切换时延、状态恢复、数据隔离、资源回收**。

### 1.2 车机 / DVR 视角：驾驶员与乘客同时在线

车机与手机最大的不同是“**同时在线**”而不是“轮流切换”：驾驶员账号绑定座椅、导航与蓝牙电话；乘客账号绑定后排娱乐与耳机；两块屏可能同时点亮，数据目录必须隔离；DVR 录像属于车辆账号，不随驾驶员切换中断，也不能被乘客停止误杀。

因此车机多用户的目标是“**多用户并发 + 关键进程跨用户常驻**”。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 切换慢 | 点击后 3 到 5 秒黑屏 | 串行执行停止旧用户、启动新用户、解锁存储、恢复任务栈 |
| 切回丢现场 | 原用户应用全部重启 | 旧用户被 stop，任务栈只保留根任务恢复点 |
| 数据串号 | 乘客能看到驾驶员相册 | 共享存储或 MediaProvider 未按用户隔离 |
| 后台用户被杀 | 乘客视频在驾驶员操作时中断 | `mMaxRunningUsers` 限制与 LRU 停止策略 |
| 广播时序错乱 | 应用收到 USER_STARTED 时存储还没解锁 | 广播与 `finishUserUnlocking` 异步推进 |
| DVR 被误杀 | 切换用户后录像停 | 录像进程挂在被停止的用户下，或未做系统级常驻 |
| headless 不生效 | system user 仍起 Launcher | 只改了属性，没处理依赖 system user UI 的组件 |

### 1.4 可量化验收指标

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 前台切换耗时 | P95 ≤ 1500ms | `am switch-user` 发起到新用户 Home 首帧 |
| 切回恢复耗时 | P95 ≤ 800ms | 旧用户 `moveUserToForeground` 到首帧 |
| 切换期间黑屏 | ≤ 300ms | 录屏逐帧统计纯黑帧 |
| 数据隔离 | 跨用户读取 0 次成功 | 用另一用户 uid 访问 `/data/user/<id>` 与 MediaProvider |
| 后台用户保留 | 2 个用户同时 unlocked | `dumpsys user` 的 state 字段 |
| 用户进程回收 | 停止后 5s 内该 uid 进程为 0 | `dumpsys activity processes` 按 uid 过滤 |
| 广播完整性 | USER_STARTED/UNLOCKED/SWITCHED 各 1 次且有序 | `logcat -b events` 的 `am_user_state_changed` |
| DVR 连续性 | 切换 10 次丢帧 0 | 录像文件帧号连续性校验 |

### 1.5 一句话结论

**多用户定制的第一优先级是“把状态机与隔离面讲清楚”，第二优先级才是“预加载优化”。** 状态机走错，预加载只会把错误提前。

---

## 二、AOSP 原生实现全景

### 2.1 角色分层

```mermaid
graph TD
    UC[UserController 用户状态机] --> UMS[UserManagerService 数据与限制]
    UC --> AMS[ActivityManagerService 编排]
    UC --> UMI[UserManagerInternal 状态镜像]
    UC --> SM[StorageManager 用户密钥]
    UC --> PMS[PackageManagerService 数据准备]
    UC --> RWC[RootWindowContainer 任务栈恢复]
    AMS --> PL[ProcessList 进程表按 uid]
    AMS --> AS[ActiveServices 组件按用户]
    RWC --> TASK[Task 与 TaskDisplayArea]
    UC --> BROADCAST[广播 USER_STARTED 与 USER_STOPPED]
```

三个关键认知：

1. **`UserController` 是唯一的状态机**。`mStartedUsers`、`mCurrentUserId`、`mUserLru` 都在它内部，外部服务只能通过它推进状态。
2. **`UserManagerService` 不是状态机**，它负责用户创建、限制、序列号与数据目录准备；运行态由 `UserController` 通过 `UserManagerInternal.setUserState` 回写。
3. **AMS 没有 `mUserManager` 字段**。本基线 AMS 持有的是 `mUserController`（`ActivityManagerService.java` 行 717）与 `mProcessList`（行 801），用户能力通过 `LocalServices.getService(UserManagerInternal.class)` 获取（行 14030-14031）。

### 2.2 用户状态机

```mermaid
stateDiagram-v2
    [*] --> BOOTING
    BOOTING --> RUNNING_LOCKED: USER_START_MSG 完成
    RUNNING_LOCKED --> RUNNING_UNLOCKING: 密钥已解锁
    RUNNING_UNLOCKING --> RUNNING_UNLOCKED: onBeforeUnlockUser 完成
    RUNNING_UNLOCKED --> STOPPING: stopUser
    STOPPING --> SHUTDOWN: ACTION_SHUTDOWN 完成
    SHUTDOWN --> [*]: ACTION_USER_STOPPED 与进程清理
    STOPPING --> RUNNING_UNLOCKED: 停止过程中被重新启动
```

状态常量在 `UserState.java` 行 39-49：`STATE_BOOTING=0`、`STATE_RUNNING_LOCKED=1`、`STATE_RUNNING_UNLOCKING=2`、`STATE_RUNNING_UNLOCKED=3`、`STATE_STOPPING=4`、`STATE_SHUTDOWN=5`。

`setState` 是**带校验的迁移**（`UserState.java` 行 92-108）：`setState(old, new)` 只有当前状态等于 `old` 才迁移，否则打警告并返回 false。这解释了为什么“并发切换”不会把状态机踩乱，也解释了为什么厂商补丁必须复用 `setState` 而不是直接改 `state` 字段。

### 2.3 端到端时序

```mermaid
sequenceDiagram
    participant SH as adb shell 或 SystemUI
    participant UC as UserController
    participant UMS as UserManagerService
    participant SM as StorageManager
    participant RWC as RootWindowContainer
    participant AMS as ActivityManagerService
    participant APP as 应用进程

    SH->>UC: switchUser targetUserId
    UC->>UC: 校验 supportsSwitchTo 与 isProfile
    UC->>UC: mTargetUserId 赋值
    alt 启用切换界面
        UC->>SH: 弹出用户切换对话框
        SH->>UC: startUserInForeground
    else 无界面
        UC->>UC: START_USER_SWITCH_FG_MSG
    end
    UC->>UC: startUserInternal
    UC->>UMS: onBeforeStartUser 准备数据与限制
    UC->>UC: mStartedUsers 放入 UserState
    UC->>APP: 广播 USER_STARTED
    UC->>RWC: moveUserToForeground
    RWC->>RWC: 保存旧用户 root task 并切换 mCurrentUser
    UC->>APP: 广播 USER_BACKGROUND 与 USER_FOREGROUND 与 USER_SWITCHED
    UC->>SM: 解锁用户密钥
    UC->>UC: RUNNING_LOCKED 到 RUNNING_UNLOCKING
    UC->>APP: 广播 USER_UNLOCKED
    UC->>UC: RUNNING_UNLOCKED
```

注意顺序：**USER_STARTED 早于存储解锁，USER_UNLOCKED 晚于存储解锁**。应用若在 USER_STARTED 里读用户加密目录，必然失败；正确时机是 USER_UNLOCKED。

### 2.4 源码点 1：switchUser 只做校验与派发

```java
// frameworks/base/services/core/java/com/android/server/am/UserController.java 行 1808-1842
    boolean switchUser(final int targetUserId) {
        enforceShellRestriction(UserManager.DISALLOW_DEBUGGING_FEATURES, targetUserId);
        EventLog.writeEvent(EventLogTags.UC_SWITCH_USER, targetUserId);
        int currentUserId = getCurrentUserId();
        UserInfo targetUserInfo = getUserInfo(targetUserId);
        if (targetUserId == currentUserId) {
            Slogf.i(TAG, "user #" + targetUserId + " is already the current user");
            return true;
        }
        if (targetUserInfo == null) {
            Slogf.w(TAG, "No user info for user #" + targetUserId);
            return false;
        }
        if (!targetUserInfo.supportsSwitchTo()) {
            Slogf.w(TAG, "Cannot switch to User #" + targetUserId + ": not supported");
            return false;
        }
        if (targetUserInfo.isProfile()) {
            Slogf.w(TAG, "Cannot switch to User #" + targetUserId + ": not a full user");
            return false;
        }
        if (FactoryResetter.isFactoryResetting()) {
            Slogf.w(TAG, "Cannot switch to User #" + targetUserId + ": factory reset in progress");
            return false;
        }
        boolean userSwitchUiEnabled;
        synchronized (mLock) {
            if (!mInitialized) {
                Slogf.e(TAG, "Cannot switch to User #" + targetUserId
                        + ": UserController not ready yet");
                return false;
            }
            mTargetUserId = targetUserId;
            userSwitchUiEnabled = mUserSwitchUiEnabled;
        }
```

逐段拆：

- **五个前置拒绝**：同用户、用户不存在、不支持切换、是 profile、正在恢复出厂。任何一条命中都直接返回，不做任何状态变更。
- **`mTargetUserId` 是并发屏障**（行 1840）。它先于后续所有异步消息写入，后来者会覆盖它，但真正的 `startUserInternal` 以消息参数为准，所以不会出现“半切换”。
- **UI 与非 UI 两条路**（行 1843-1852）：有切换界面时先弹对话框，由对话框回调 `startUserInForeground`；无界面时直接发 `START_USER_SWITCH_FG_MSG`，在 `handleMessage` 行 2801-2806 调 `startUserInForeground`（行 1714）。
- **本基线没有 `mSwitchUserInProgress` 字段**。旧网文常提这个字段，本基线用 `mTargetUserId` + 消息串行化，不应再按旧字段写补丁。

### 2.5 源码点 2：startUserInternal 建立 UserState

```java
// frameworks/base/services/core/java/com/android/server/am/UserController.java 行 1539-1559
            t.traceBegin("updateStartedUserArrayStarting");
            synchronized (mLock) {
                uss = mStartedUsers.get(userId);
                if (uss == null) {
                    uss = new UserState(UserHandle.of(userId));
                    uss.mUnlockProgress.addListener(new UserProgressListener());
                    mStartedUsers.put(userId, uss);
                    updateStartedUserArrayLU();
                    needStart = true;
                    updateUmState = true;
                } else if (uss.state == UserState.STATE_SHUTDOWN && !isCallingOnHandlerThread()) {
                    Slogf.i(TAG, "User #" + userId
                            + " is shutting down - will start after full stop");
                    mHandler.post(() -> startUser(userId, foreground, unlockListener));
                    t.traceEnd(); // updateStartedUserArrayStarting
                    return true;
                }
                final Integer userIdInt = userId;
                mUserLru.remove(userIdInt);
                mUserLru.add(userIdInt);
            }
```

三个要点：

1. **`mStartedUsers` 是运行态唯一真相**。没有 UserState 就新建，有就复用；`needStart` 决定后面是否发 USER_STARTED 与 USER_STARTING。
2. **`STATE_SHUTDOWN` 的重新启动被推迟**（行 1549-1554）。这不是 bug，而是避免“停止到一半又被拉起”导致广播乱序；先让 stop 走完，再重新 start。
3. **`mUserLru` 是停止候选顺序**。每次 start 都把用户移到 LRU 尾部（行 1557-1559），`stopRunningUsersLU` 从头部挑人，所以“最久未用”的用户先被停。

前台启动时还会推进全局当前用户（行 1576）：`mCurrentUserId = userId`，并把 `mTargetUserId` 复位为 `USER_NULL`。这是整个系统“当前用户”的唯一赋值点之一，任何定制都不能绕开它。

### 2.6 源码点 3：moveUserToForeground 只做三件事

```java
// frameworks/base/services/core/java/com/android/server/am/UserController.java 行 2079-2089
    private void moveUserToForeground(UserState uss, int oldUserId, int newUserId) {
        boolean homeInFront = mInjector.taskSupervisorSwitchUser(newUserId, uss);
        if (homeInFront) {
            mInjector.startHomeActivity(newUserId, "moveUserToForeground");
        } else {
            mInjector.taskSupervisorResumeFocusedStackTopActivity();
        }
        EventLogTags.writeAmSwitchUser(newUserId);
        sendUserSwitchBroadcasts(oldUserId, newUserId);
    }
```

它把“窗口侧切换”交给 `taskSupervisorSwitchUser`，把“是否补起 Home”交给返回值，最后发 `USER_BACKGROUND`、`USER_FOREGROUND`、`USER_SWITCHED` 三类广播。**它不负责存储解锁，也不负责杀旧用户进程**，这两件事分别在 `finishUserUnlocking` 与 `stopSingleUserLU` 里。

### 2.7 源码点 4：任务栈的“按用户恢复点”

```java
// frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java 行 1876-1904
    boolean switchUser(int userId, UserState uss) {
        final Task topFocusedRootTask = getTopDisplayFocusedRootTask();
        final int focusRootTaskId = topFocusedRootTask != null
                ? topFocusedRootTask.getRootTaskId() : INVALID_TASK_ID;
        // Also dismiss the pinned root task whenever we switch users. Removing the pinned root task
        // will also cause all tasks to be moved to the fullscreen root task at a position that is
        // appropriate.
        removeRootTasksInWindowingModes(WINDOWING_MODE_PINNED);

        mUserRootTaskInFront.put(mCurrentUser, focusRootTaskId);
        mCurrentUser = userId;

        mTaskSupervisor.mStartingUsers.add(uss);
        forAllRootTasks(rootTask -> {
            rootTask.switchUser(userId);
        });

        final int restoreRootTaskId = mUserRootTaskInFront.get(userId);
        Task rootTask = getRootTask(restoreRootTaskId);
        if (rootTask == null) {
            rootTask = getDefaultTaskDisplayArea().getOrCreateRootHomeTask();
        }
        final boolean homeInFront = rootTask.isActivityTypeHome();
        if (rootTask.isOnHomeDisplay()) {
            rootTask.moveToFront("switchUserOnHomeDisplay");
        } else {
            // Root task was moved to another display while user was swapped out.
            resumeHomeActivity(null, "switchUserOnOtherDisplay", getDefaultTaskDisplayArea());
        }
        return homeInFront;
    }
```

这段是“切回丢现场”问题的核心：

- **`mUserRootTaskInFront` 按 userId 保存“上次在前台的根任务 id”**（行 1885），切走时写入，切回时读取（行 1893）。
- **`mCurrentUser` 是单值**（行 1886）。所以“两个用户同时前台”在窗口层面不存在；车机双屏同时可见，靠的是**同一个 current user 的任务分布在不同 Display**，或第二个用户以 `visible` 但非 current 的方式显示（需厂商扩展）。
- **恢复点只到“根任务”粒度**（行 1893-1897）。根任务被系统回收后，只能回 Home，这就是“任务栈没保住”的边界。

### 2.8 源码点 5：停止链与 USER_STOPPED

```java
// frameworks/base/services/core/java/com/android/server/am/UserController.java 行 1085-1118
                // Whoops, we are being started back up.  Abort, abort!
                logUserLifecycleEvent(userId, USER_LIFECYCLE_EVENT_STOP_USER,
                        USER_LIFECYCLE_EVENT_STATE_NONE);
                clearSessionId(userId);
                return;
            }
            uss.setState(UserState.STATE_SHUTDOWN);
        }
        mInjector.getUserManagerInternal().setUserState(userId, uss.state);
        mInjector.batteryStatsServiceNoteEvent(
                BatteryStats.HistoryItem.EVENT_USER_RUNNING_FINISH,
                Integer.toString(userId), userId);
        mInjector.getSystemServiceManager().onUserStopping(userId);

        Runnable finishUserStoppedAsync = () ->
                mHandler.post(() -> finishUserStopped(uss, allowDelayedLocking));
        if (mInjector.getUserManager().isPreCreated(userId)) {
            finishUserStoppedAsync.run();
            return;
        }

        // Fire the shutdown intent.
        final Intent shutdownIntent = new Intent(Intent.ACTION_SHUTDOWN);
        // This is the result receiver for the final shutdown broadcast.
        final IIntentReceiver shutdownReceiver = new IIntentReceiver.Stub() {
            @Override
            public void performReceive(Intent intent, int resultCode, String data,
                    Bundle extras, boolean ordered, boolean sticky, int sendingUser) {
                finishUserStoppedAsync.run();
            }
        };
```

停止不是一步完成，而是 **STOPPING → 发 ACTION_USER_STOPPING → 发 ACTION_SHUTDOWN → SHUTDOWN → finishUserStopped**。`finishUserStopped`（行 1125-1163）做三件关键事：

1. 从 `mStartedUsers` 移除并更新 `mUserLru`；
2. 调 `activityManagerOnUserStopped` 让 AMS 清理该用户状态；
3. 调 `forceStopUser`（行 1288-1305），最终由 AMS 杀掉该 uid 的所有进程，并发 `ACTION_USER_STOPPED`。

所以“停止用户”等价于“**该 uid 全量杀进程**”。任何挂在被停用户下的 DVR 进程都会死，这是车机必须把关键服务放到系统用户或独立 uid 的原因。

### 2.9 多用户隔离面：到底隔离在哪

| 隔离对象 | 数据结构 / 机制 | 源码依据 | 隔离粒度 |
|---|---|---|---|
| 用户状态 | `mStartedUsers`、`mUserLru`、`mCurrentUserId` | `UserController.java` 行 1538-1560、1576 | userId |
| 进程 | `mProcessNames` 二级表，第二级 key 是 uid | `ProcessList.java` 行 1511-1531 | uid，天然含 userId |
| 活跃 uid | `SparseArray<UidRecord>` | `ActiveUids.java` 行 30-38 | uid |
| 任务栈 | `Task.mUserId` 与 `mUserRootTaskInFront` | `Task.java` 行 436、`RootWindowContainer.java` 行 1885 | userId |
| 数据 | FBE 用户密钥与 `/data/user/<id>` | `UserController.java` 行 641-673 | userId |
| 包数据 | `prepareUserData` 与 `reconcileAppsData` | `UserManagerService.java` 行 5262-5288 | userId |

关键结论：**AMS 不做“按用户分区”的进程表**。它是“全局一张表，key 里带 uid”。因此：

- 查进程必须带 uid，不能只按进程名（否则跨用户串号）。
- 同一个包在两个用户下是**两个 ProcessRecord**，adj、oom、冻结状态各自独立。
- 杀用户就是按 uid 扫表杀，不需要额外维护“用户进程列表”。

### 2.10 版本纠正：A13 没有 ActivityStack

在本基线执行 `find ~/aosp/frameworks/base/services -name 'ActivityStack.java'` **无结果**。Android 13 已完成 Stack 到 Task 的重构：

- `ActivityStack` 不存在，由 `Task`、`TaskFragment`、`TaskDisplayArea` 承担。
- 用户与任务栈的对应关系不再写在 `ActivityStack.mUserId`，而在 `Task.mUserId`（`Task.java` 行 436）与 `RootWindowContainer.mUserRootTaskInFront`（行 1885）。
- 因此旧结论不适用。本基线对应关系是：USER_STARTED 只登记 root task 恢复点；USER_SWITCHED 对应 `RootWindowContainer.switchUser` 完成任务栈切换；USER_STOPPED 只杀进程，恢复点保留到 ATMS 调 `removeUser`（行 1908）删除用户时才清理。

### 2.11 原生切换为什么慢

| 阶段 | 主要开销 | 是否可异步 | 源码依据 |
|---|---|---|---|
| 校验与派发 | 可忽略 | 否 | `switchUser` 行 1808-1852 |
| 停止旧用户 | 发广播、杀进程、卸载密钥 | 部分 | `stopSingleUserLU` 行 976、`finishUserStopped` 行 1125 |
| 启动新用户 | PMS 数据准备、限制下发 | 否 | `UserManagerService.onBeforeStartUser` 行 5262 |
| 解锁存储 | FBE 密钥派生与解锁 | 否，必须等 | `finishUserUnlocking` 行 641-673 |
| 恢复任务栈 | 根任务切用户、补 Home | 否 | `RootWindowContainer.switchUser` 行 1876 |
| 应用冷启动 | 新用户下所有进程都是冷启动 | 部分 | `ProcessList` 按 uid 建进程 |

手机场景的大头是“应用冷启动”；车机场景的大头是“存储解锁 + 数据准备”。优化必须对症。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 创建/删除用户、设置限制 | `UserManagerService.java` 行 5262、`UserManager.java` 行 2035 | 标准多用户 API |
| 前台切换与后台启动 | `UserController.startUser` 行 1410、`switchUser` 行 1808 | 支持 foreground 标记 |
| 限制同时运行用户数 | `UserController.mMaxRunningUsers` 行 278、`canStartMoreUsers` 行 542 | 超过后按 LRU 停止 |
| 控制切换时是否停旧用户 | `UserController.java` 行 478 的 `fw.stop_bg_users_on_switch` | 属性级开关 |
| headless system user | `UserManager.java` 行 2035-2036 | 读 `RoSystemProperties.MULTIUSER_HEADLESS_SYSTEM_USER` |
| 按 uid 杀用户全部进程 | `UserController.forceStopUser` 行 1288 | stop 用户即全杀 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 真正的“两个 current user” | `mCurrentUser` 是单值 | `RootWindowContainer.java` 行 1886 |
| 切换时零黑屏 | 必须停止旧用户、恢复新用户根任务 | `moveUserToForeground` 行 2079、`switchUser` 行 1876 |
| 绕过凭据直接解锁 | 解锁必须走 `StorageManager.unlockUserKey` | `UserController.unlockUserCleared` 行 1750 |
| 保留被停用户的进程 | stop 用户会全量杀进程 | `forceStopUser` 行 1288-1305 |
| 保证任务栈完整恢复 | 只保存根任务 id，不保存整棵任务树 | `mUserRootTaskInFront` 行 1885-1893 |
| 让 USER_STARTED 时存储已解锁 | 广播顺序固定 | `startUserInternal` 行 1660、`finishUserUnlocking` 行 641 |

### 3.3 为什么边界在这里

多用户的设计目标是“**隔离优先于并发**”。Android 的手机形态默认只有一个前台用户，所以 `mCurrentUser` 单值、切换要停旧用户、任务只存根 id，都是为了用最小状态复杂度换取最强隔离。

车机要求“并发”，就必须在三个地方做厂商扩展：**保留后台用户 unlocked**、**把关键服务移出被停用户**、**让第二个用户的任务在另一块 Display 可见**。这三件事都不在原生的“单前台”模型里。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：切换策略

| 方案 | 做法 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. 原生串行 | 不改代码 | 稳定、可回退 | 切换 3 到 5 秒 | 基线 |
| B. 目标用户预加载 | 切 UI 前先 `startUser(target, false)` 并预解锁 | 切换时省掉启动与解锁 | 抢占 CPU/IO；预加载错用户会白做 | 手机、车机 |
| C. 双用户常驻 | 提高 `mMaxRunningUsers`，关闭切换停旧用户 | 切回几乎瞬时 | 内存翻倍；后台耗电 | 车机 |
| D. 虚拟用户空间 | 应用层多账号，不建系统用户 | 无系统开销 | 隔离弱，无法隔离系统服务 | 轻量场景 |

选 **B + C 组合**：默认 B；车机在内存 ≥ 6GB 时开 C，且只允许 2 个用户常驻。

### 4.2 方案对比二：headless system user

| 维度 | 配置法 | 代码强制法 |
|---|---|---|
| 做法 | `ro.fw.mu.headless_system_user=true` | 改 `RoSystemProperties` 常量 |
| 可回退 | 改属性重启 | 必须改代码重编 |
| 风险 | 低 | 高，影响所有 `isSystemUser` 判断 |
| 推荐 | 是 | 否，除非产品固化 |

`UserManager.isHeadlessSystemUserMode()`（行 2035-2036）只读 `RoSystemProperties.MULTIUSER_HEADLESS_SYSTEM_USER`，而该常量在 `core/java/com/android/internal/os/RoSystemProperties.java` 行 54-55 读取的属性名是 **`ro.fw.mu.headless_system_user`**，不是网传的 `ro.multiuser.headless_system_user`。所以配置法就够了，不要动代码。

### 4.3 选定架构

```mermaid
graph TD
    CLICK[用户点击切换] --> POLICY[MultiUserPolicy 判定]
    POLICY -->|允许预加载| PRE[预启动目标用户 foreground false]
    POLICY -->|禁止| NATIVE[走原生 switchUser]
    PRE --> UNLOCK[预解锁目标用户存储]
    PRE --> SWITCH[原生 switchUser]
    NATIVE --> SWITCH
    SWITCH --> RWC[RootWindowContainer.switchUser]
    RWC --> HOME[恢复目标用户根任务]
    POLICY -->|车机常驻| KEEP[保留后台用户 unlocked]
    KEEP --> LIMIT[提高 mMaxRunningUsers]
```

核心思想：**预加载只做“启动用户 + 解锁存储”，不做“切前台”**。切前台仍由原生 `switchUser` 完成，保证状态机只有一条主路径。

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| 切换时延 | 预加载目标用户 | 预加载错用户浪费资源 | 只在 `mTargetUserId` 确定后触发 |
| 内存 | 多用户常驻 | 内存上涨 300MB 到 800MB | 按总内存与 SKU 配置上限 |
| 功耗 | 后台用户进程存活 | 待机电流上升 | 后台用户禁止 FGS，冻结非活跃进程 |
| 广播时序 | 预加载会产生 USER_STARTED | 应用提前初始化 | 应用只认 USER_UNLOCKED |
| 存储 | 预解锁占用密钥槽 | 解锁用户数上限 | 与 `mMaxRunningUsers` 对齐 |
| DVR | 录像进程归属 | 切换被杀 | 移到系统用户或独立 uid |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.multiuser` | 0 | 多用户定制总开关 |
| `persist.sys.ams.demo.multiuser_preload` | 0 | 切换前预加载目标用户 |
| `persist.sys.ams.demo.multiuser_keep` | 0 | 保留后台用户 unlocked |
| `persist.sys.ams.demo.multiuser_max` | 2 | 允许同时运行的用户数 |
| `persist.sys.ams.demo.multiuser_trace` | 0 | 状态机与耗时追踪 |

全部带 `persist.sys.ams.demo.` 前缀，便于 `getprop | grep ams.demo` 一次核查。

### 5.2 策略类 MultiUserPolicy

```java
// 文件：frameworks/base/services/core/java/com/android/server/am/MultiUserPolicy.java
package com.android.server.am;

import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.Slog;

/** 厂商定制：多用户预加载与常驻策略。约束：锁内可调用，禁止 IO 与 binder。 */
final class MultiUserPolicy {
    private static final String TAG = "MultiUserPolicy";
    private static final String PROP_ENABLE = "persist.sys.ams.demo.multiuser";
    private static final String PROP_PRELOAD = "persist.sys.ams.demo.multiuser_preload";
    private static final String PROP_KEEP = "persist.sys.ams.demo.multiuser_keep";
    private static final String PROP_MAX = "persist.sys.ams.demo.multiuser_max";
    private static final String PROP_TRACE = "persist.sys.ams.demo.multiuser_trace";

    private MultiUserPolicy() {}

    static boolean enabled() {
        return SystemProperties.getBoolean(PROP_ENABLE, false);
    }

    static boolean preloadEnabled() {
        return enabled() && SystemProperties.getBoolean(PROP_PRELOAD, false);
    }

    static boolean keepUsersEnabled() {
        return enabled() && SystemProperties.getBoolean(PROP_KEEP, false);
    }

    static boolean traceEnabled() {
        return enabled() && SystemProperties.getBoolean(PROP_TRACE, false);
    }

    /** 只允许预加载“完整用户”，profile 与 system user 不预加载。 */
    static boolean shouldPreload(int userId, boolean isProfile, boolean isSystemUser) {
        if (!preloadEnabled() || userId < 0 || isProfile || isSystemUser) {
            return false;
        }
        return true;
    }

    static int maxRunningUsers(int fallback) {
        if (!keepUsersEnabled()) {
            return fallback;
        }
        int value = SystemProperties.getInt(PROP_MAX, fallback);
        // 硬上限 4，避免配置错误把设备拖死
        return Math.max(1, Math.min(4, value));
    }

    static void trace(String msg) {
        if (traceEnabled()) {
            Slog.i(TAG, msg);
        }
    }
}
```

设计约束说明：

- **只用 `SystemProperties`，不读文件、不查 PMS**：这些方法会在 `mLock` 内被调用，binder 或 IO 会放大锁竞争。
- **`shouldPreload` 排掉 system user**：headless 模式下 system user 没有 UI，预加载它是纯浪费。
- **`maxRunningUsers` 硬上限 4**：车机最多“驾驶员 + 乘客 + 车辆 + 访客”，再多内存必爆。

### 5.3 UserController 补丁：切换前预加载

```diff
--- a/frameworks/base/services/core/java/com/android/server/am/UserController.java
+++ b/frameworks/base/services/core/java/com/android/server/am/UserController.java
@@ switchUser 行 1808
     boolean switchUser(final int targetUserId) {
         enforceShellRestriction(UserManager.DISALLOW_DEBUGGING_FEATURES, targetUserId);
         EventLog.writeEvent(EventLogTags.UC_SWITCH_USER, targetUserId);
         int currentUserId = getCurrentUserId();
         UserInfo targetUserInfo = getUserInfo(targetUserId);
@@ 校验通过后
         if (FactoryResetter.isFactoryResetting()) {
             Slogf.w(TAG, "Cannot switch to User #" + targetUserId + ": factory reset in progress");
             return false;
         }
+        // 厂商定制：在弹 UI 或切前台之前，先把目标用户启动到后台并尝试解锁
+        // 目的：把“启动 + 数据准备 + 密钥解锁”从切换关键路径里挪走
+        if (MultiUserPolicy.shouldPreload(targetUserId,
+                targetUserInfo.isProfile(), targetUserInfo.id == UserHandle.USER_SYSTEM)) {
+            preloadUserForSwitch(targetUserId);
+        }
         boolean userSwitchUiEnabled;
@@ switchUser 结尾附近新增
+    private void preloadUserForSwitch(final int userId) {
+        final long begin = SystemClock.uptimeMillis();
+        mHandler.post(() -> {
+            // foreground=false：只启动，不抢当前前台，不触发切换动画
+            boolean started = startUser(userId, /* foreground= */ false);
+            MultiUserPolicy.trace("preload startUser user=" + userId
+                    + " started=" + started
+                    + " cost=" + (SystemClock.uptimeMillis() - begin));
+            if (started) {
+                // 无锁屏密码的用户可直接解锁；有密码则失败，交给正常切换流程
+                maybeUnlockUser(userId);
+            }
+        });
+    }
```

为什么放在 `switchUser` 里而不是 UI 对话框回调里：

- `switchUser` 是所有切换入口的汇合点，`am switch-user`、SystemUI、车机账号服务都走它。
- 放在 UI 回调里只能覆盖“有切换界面”的路径，无界面切换会漏。
- `foreground=false` 保证预加载**不会**改变 `mCurrentUserId`，也就不可能把状态机推到“半切换”。

**幂等性**：`startUser` 对已运行用户会走 `oldUserId == userId` 分支（行 1480-1499），已 `RUNNING_UNLOCKED` 时直接 `notifyFinished` 并返回 true，所以重复预加载不会重复广播。

### 5.4 保留后台用户：只改上限，不改停止逻辑

```diff
--- a/frameworks/base/services/core/java/com/android/server/am/UserController.java
+++ b/frameworks/base/services/core/java/com/android/server/am/UserController.java
@@ setInitialConfig 行 431
     void setInitialConfig(boolean userSwitchUiEnabled, int maxRunningUsers,
             boolean delayUserDataLocking) {
         synchronized (mLock) {
             mUserSwitchUiEnabled = userSwitchUiEnabled;
-            mMaxRunningUsers = maxRunningUsers;
+            // 厂商定制：车机允许更多用户同时 unlocked
+            mMaxRunningUsers = MultiUserPolicy.maxRunningUsers(maxRunningUsers);
             mDelayUserDataLocking = delayUserDataLocking;
             mInitialized = true;
         }
     }
```

只改上限，不动 `stopRunningUsersLU`（行 517-538），因为那段还负责“system user 与 current user 永不停止”的保护，改它风险远大于收益。

如果产品要求“切换时完全不停旧用户”，再叠加平台属性：

```bash
# 切换时不停后台用户，也不延迟锁密钥
adb shell setprop fw.stop_bg_users_on_switch 0
```

该属性在 `UserController.shouldStopUserOnSwitch` 行 478 读取，并在 `stopUserOnSwitchIfEnforced` 行 1911 参与判定：返回 false 时，切换后不会主动停止旧用户。

### 5.5 车机账号与服务的归属约定

| 组件 | 归属用户 | 理由 |
|---|---|---|
| 中控 Launcher | 驾驶员用户 | 跟随 current user |
| 后排娱乐 | 乘客用户 | 数据隔离 |
| DVR 录像服务 | system user 或独立 uid | 不随乘客/驾驶员停止 |
| 车辆设置 | system user | 全车共享 |
| 蓝牙电话 | 驾驶员用户 | 隐私隔离 |

DVR 服务不要放在乘客用户下。`stopSingleUserLU` 最终会 `forceStopUser`（行 1288），按 uid 全杀，没有“豁免名单”。如果必须放在业务用户下，只能把 uid 拆成独立系统 uid，并用 `android:persistent` 常驻（见 Demo 05）。

### 5.6 定制后的切换时序

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> PRELOADING: switchUser 且开关开启
    PRELOADING --> SWITCHING: 预加载完成或超时
    IDLE --> SWITCHING: 开关关闭
    SWITCHING --> FOREGROUND: startUserInternal 完成
    FOREGROUND --> UNLOCKING: 密钥解锁
    UNLOCKING --> READY: USER_UNLOCKED
    READY --> [*]
```

预加载必须带超时：如果 PMS 数据准备卡住，`startUser` 会长时间占用 handler。建议在 `preloadUserForSwitch` 外加 3 秒看门狗，超时只记日志，不取消原生切换。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/am/MultiUserPolicy.java` | 新增 | 属性与策略判定 |
| `.../server/am/UserController.java` | 修改 | 预加载 + 用户上限 |
| `device/.../system.prop` | 修改 | `ro.fw.mu.headless_system_user=true` |

```bash
source build/envsetup.sh
lunch aosp-userdebug
m services -j16
adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot
adb shell getprop ro.fw.mu.headless_system_user
```

SELinux：新增 `persist.sys.ams.demo.*` 属性，user 版本 enforcing 下需给 `system_server` 的 `set_prop` 权限，否则 `setprop` 静默失败。

```bash
adb shell getprop persist.sys.ams.demo.multiuser   # 空值多半是被 SELinux 拒
adb logcat -b all | grep avc | grep ams.demo
```

---

## 七、验证方法

### 7.1 用户与状态

```bash
adb shell pm list users
adb shell dumpsys user | grep -E "UserInfo|state|Current user"
adb shell am switch-user 10
adb shell dumpsys user | grep -E "Current user|RUNNING"
```

预期：目标用户 `state=RUNNING_UNLOCKED`；旧用户若未开常驻则变为 `NOT_RUNNING`；开了 `multiuser_keep` 后仍为 `RUNNING_UNLOCKED`。

### 7.2 切换耗时

```bash
adb shell setprop persist.sys.ams.demo.multiuser_trace 1
adb shell am switch-user 10
adb logcat -s MultiUserPolicy
adb shell dumpsys activity activities | grep -E "mCurrentUser|RootTask"
```

口径：`preload startUser` 的 `cost` 是预加载耗时；用户感知耗时从 `am switch-user` 返回开始，到新用户 Home 首帧。建议用 `atrace -t 5 am wm` 抓 `moveUserToForeground` 与 `switchUser` 两段。

### 7.3 隔离、进程与广播

```bash
adb shell am switch-user 10
adb shell run-as com.example.demo sh -c 'echo test > files/secret.txt'
adb shell am switch-user 0
adb shell run-as com.example.demo ls files/secret.txt
adb shell dumpsys activity processes | grep -A3 com.example.demo
adb logcat -b events | grep -E "am_user_state_changed|am_switch_user"
```

预期：跨用户读取报 `No such file or directory`；同一包在两个用户下出现两个不同 uid 的进程，停止用户后 5 秒内消失；广播顺序为 `USER_STARTED` → `USER_SWITCHED` → `USER_UNLOCKED`。若 `USER_UNLOCKED` 先出现，说明有厂商补丁把解锁提前，属于高风险改动。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 切换后黑屏很久 | 旧用户停止链阻塞 | `dumpsys user` 看 STOPPING 卡住 | 检查是否有应用在 USER_STOPPING 广播里做长耗时 |
| 预加载无效果 | 目标用户已是 RUNNING 或属性为 0 | `logcat -s MultiUserPolicy` | 确认属性与目标用户状态 |
| 切回应用全重启 | 根任务被回收 | `dumpsys activity activities` 看 root task | 接受原生边界，或做应用状态持久化 |
| DVR 中断 | 录像服务挂在被停用户 | `dumpsys activity processes` 看 uid | 移到 system user 或独立 uid |
| headless 无效 | 属性未生效或组件依赖 system user | `getprop`、`dumpsys user` | 检查 `ro.fw.mu.headless_system_user` |
| 数据串号 | 使用了共享存储 | 检查应用路径与 MediaProvider | 改为用户隔离目录 |
| 切换卡在 STOPPING | 应用广播超时 | `dumpsys activity broadcasts` | 给广播加超时或改注册式 |
| 内存暴涨 | 常驻用户过多 | `dumpsys meminfo` 对比 | 降低 `multiuser_max`，限制后台 FGS |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 预加载抢占资源 | 中 | 切换瞬间 CPU/IO 峰值 | 限频、超时、只预加载系统高频 |
| 后台用户耗电 | 高 | 多用户常驻导致待机电流上升 | 后台用户禁止 FGS，冻结非活跃进程 |
| 状态机被绕过 | 高 | 直接改 `mCurrentUserId` 会广播错乱 | 所有路径必须走 `switchUser` |
| 数据隔离不完整 | 高 | 共享存储与 ContentProvider 漏配 | 验收加跨用户读取用例 |
| 广播时序变化 | 中 | 应用提前初始化 | 应用只认 USER_UNLOCKED |
| 属性残留 | 中 | `persist` 跨重启 | 回退脚本显式置 0 |

回退步骤：

```bash
adb shell setprop persist.sys.ams.demo.multiuser 0
adb shell setprop persist.sys.ams.demo.multiuser_preload 0
adb shell setprop persist.sys.ams.demo.multiuser_keep 0
adb shell setprop fw.stop_bg_users_on_switch -1
adb reboot
```

回退必须做到“不改代码也能关”：所有入口先读 `MultiUserPolicy.enabled()`，为 false 时与原生完全一致。

---

## 十、延伸问答

### Q1：AMS 里到底有没有 `mUserManager`？多用户是谁在管？

**考点**：模块归属。

**答案**：

- 本基线 AMS **没有** `mUserManager` 字段，只有 `mUserController`（行 717）与 `mProcessList`（行 801）。
- 用户状态机在 `UserController`，用户数据与限制在 `UserManagerService`，AMS 通过 `UserManagerInternal` 取状态（行 14030-14031）。
- 加分项：`UserController` 不是简单包装，它持有 `mStartedUsers`、`mUserLru`、`mCurrentUserId`，是运行态唯一真相。

### Q2：为什么 USER_STARTED 时读不到用户加密目录？

**考点**：广播顺序。

**答案**：

- `startUserInternal` 在行 1660 发 `USER_STARTED`，此时只完成了 `onBeforeStartUser` 的数据准备。
- 密钥解锁在 `finishUserUnlocking`（行 641-673），完成后才发 `USER_UNLOCKED`（行 716-723）。
- 所以应用初始化应等 `USER_UNLOCKED`；`USER_STARTED` 只适合做与存储无关的注册。

### Q3：车机如何做到两个用户同时在线？

**考点**：原生边界与厂商扩展。

**答案**：

- 原生 `mCurrentUser` 是单值（`RootWindowContainer.java` 行 1886），不存在两个 current user。
- 可行路径是：提高 `mMaxRunningUsers`（行 278、436），切换时不停旧用户（`fw.stop_bg_users_on_switch=0`，行 478），并让第二个用户的任务显示在另一块 Display。
- 必须同时限制后台用户 FGS 与冻结策略，否则内存与功耗失控。

### Q4：切换用户时任务栈是怎么恢复的？为什么只恢复根任务？

**考点**：A13 任务模型。

**答案**：

- `RootWindowContainer.switchUser` 在切走时把当前焦点根任务 id 存入 `mUserRootTaskInFront`（行 1885），切回时读取（行 1893）。
- 只保存根任务 id，是为了避免为每个用户持久化整棵任务树，降低状态复杂度与内存。
- 加分项：A13 没有 `ActivityStack`，不要引用旧类；对应实现是 `Task` 与 `TaskFragment`。

### Q5：预加载用户会不会导致重复广播或状态错乱？

**考点**：幂等与状态机。

**答案**：

- `startUser` 对同一用户且已 `RUNNING_UNLOCKED` 时走 `notifyFinished` 并直接返回 true（行 1480-1499），不会重复发 `USER_STARTED`。
- 预加载用 `foreground=false`，不改 `mCurrentUserId`，因此不会推进“切换”语义。
- 加分项：所有状态迁移都走 `UserState.setState(old, new)`（行 92-108），非法迁移会被拒绝并打日志。

---

> **与其它文档的衔接**：进程保活与 persistent 机制见 `demos/05_process_keepalive`；用户停止后的内存回收与 minfree 见 `demos/06_minfree`；任务栈与 Display 的关系见 WMS 专题。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
