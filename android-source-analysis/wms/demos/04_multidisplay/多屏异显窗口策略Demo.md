# WMS Demo 04：多屏异显窗口策略（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [WMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`wms/04` ｜ 机制基础：`wms/02`、`wms/03`
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK + 厂商车机定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayContent.java`、`DisplayAreaPolicy.java`、`TaskDisplayArea.java`、`RootWindowContainer.java`、`ActivityStarter.java`、`ActivityTaskSupervisor.java`、`ActivityRecord.java`、`ActivityTaskManagerService.java`、`DisplayAreaOrganizerController.java`
> 一句话摘要：多屏异显在窗口侧的实质是 **一个 displayId 一棵 DisplayArea 树 + 每棵树至少一个 TaskDisplayArea + 每个 Task 只能属于一个 TDA**；应用落到哪块屏由 `getOrCreateRootTask` 的六级优先级决定，`launchDisplayId` 只是其中一级，且必须同时过 `canPlaceEntityOnDisplay` 与 DWPC 两道闸门。

---

## 一、场景与需求

### 1.1 手机与 DVR 视角

手机的多屏是「同一用户、同一任务树、换一块画布」：HDMI 投屏、折叠屏分区、无线投屏都要求**副屏上新开任务时不打断主屏前台**，主屏任务不能被 pause 或重建。

DVR 的诉求更进一步：录像预览固定在副屏，回放与设置留在中控，预览 Activity 要能反复在副屏重启而不影响中控；倒车影像要求「切屏即出图」，不能等任务栈重建。

### 1.2 车机视角：中控、仪表、副驾

车机与手机最大的区别是「**每块屏角色固定，且不允许互相串**」：

| 屏 | 角色 | 内容 | 关键约束 |
|---|---|---|---|
| 中控 | 主交互 | 导航、音乐、设置、桌面 | 完整 SystemUI 装饰，可下拉通知 |
| 仪表 | 功能安全 | 车速、转速、ADAS、报警 | 不允许第三方应用进入，不允许弹窗遮挡 |
| 副驾 | 娱乐 | 视频、游戏、独立账号 | 独立 TDA，可独立显示，不进主屏 Recents |

三块屏通常是三个物理 displayId，各自一个 `DisplayContent`、各自一棵 `DisplayArea` 树。**仪表屏安全等级最高，任何「应用跑错屏」都是严重问题。**

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 应用落错屏 | 指定了副屏，仍在主屏启动 | `ActivityOptions` 丢失，或调用方无跨屏权限 |
| 任务被复用 | 第二次启动跑到旧屏 | `getOrCreateRootTask` 优先复用候选根任务 |
| 副屏也起桌面 | 插屏后副屏出现 Launcher | `onDisplayAdded` 无条件 `startSystemDecorations` |
| 副屏出现状态栏 | 仪表屏被 SystemUI 装饰遮挡 | 该屏 `isTrusted` 为真，Provider 建了装饰区 |
| 迁移后任务散架 | 迁移后 Activity 数量变了 | 只迁窗口不迁根任务，或迁到错误 TDA |
| 迁移后点不到 | 画面在副屏，触摸进主屏 | Input viewport 与 displayId 未同步 |
| 热插拔崩溃 | 拔屏后 system_server 重启 | DisplayContent 释放与任务回收竞态 |

### 1.4 可量化验收指标

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 跨屏启动成功率 | 100% | 连续 `am start --display N` 100 次全部落目标屏 |
| 串屏次数 | 0 | 每屏连续操作 30 分钟，任务不得出现在非目标屏 |
| 迁移耗时 | P95 ≤ 300ms | `moveRootTaskToDisplay` 到目标屏首帧 |
| 迁移完整性 | taskId 与 Activity 数不变 | 迁移前后 `dumpsys activity activities` 对比 |
| 装饰归属 | 仅中控有 statusbar/navbar | `dumpsys window displays` 每屏 DisplayArea 树 |
| 热插拔恢复 | < 2s 且无 system_server 重启 | 拔插 HDMI 计时 + `pidof system_server` |
| 仪表屏越权 | 0 次 | 白名单外应用启动到仪表屏必须被拒 |

### 1.5 与 `sf/demos/03` 的分工（必读）

两篇都叫「多屏异显」，但切的是同一条链路的不同段，**不要混着改**：

| 层面 | `sf/demos/03` | 本篇 `wms/demos/04` |
|---|---|---|
| 关注对象 | `LogicalDisplay`、`layerStack`、HWC | `DisplayContent`、`DisplayArea`、`TaskDisplayArea`、`Task` |
| 回答的问题 | 这块屏为什么黑、为什么串层、为什么掉帧 | 这个应用为什么去了这块屏、任务为什么搬不过去 |
| 关键动作 | `setLayerStack`、逐屏 composite、`validate/present` | 建树、选 TDA、`getOrCreateRootTask`、`moveRootTaskToDisplay` |
| 失败表现 | 黑屏、层跑到别的屏、副屏掉帧 | 应用落错屏、副屏起桌面、迁移后任务散架 |
| 排错入口 | `dumpsys SurfaceFlinger --displays` | `dumpsys window displays`、`dumpsys activity activities` |

**两篇的接缝只有一处**：`DisplayContent` 的根 Surface 被设成该屏的 layerStack，从此这棵树下的所有 Layer 自动归属该屏。WMS 负责「把 Task 放进哪棵树」，SF 负责「这棵树画到哪块屏」。**树错了是 WMS 的锅，画错了是 SF 的锅。** 所以多屏定制的第一优先级不是「多加几块屏」，而是「把归属讲清楚」。

---

## 二、AOSP 原生实现全景

### 2.1 角色分层

```mermaid
graph TD
    DMS[DisplayManagerService 分配 displayId] --> DC[DisplayContent 每屏一个窗口世界]
    DC --> POLICY[DisplayAreaPolicy 建树策略]
    POLICY --> ROOT[RootDisplayArea 根容器]
    ROOT --> FEAT[Feature 区 放大 挖孔 单手]
    ROOT --> TDA[TaskDisplayArea 任务容器]
    TDA --> RT[RootTask 根任务]
    RT --> TASK[Task 任务]
    TASK --> AR[ActivityRecord]
    ATMS[ActivityTaskManagerService] --> RWC[RootWindowContainer 全局任务树]
    RWC --> DC
    STARTER[ActivityStarter] --> RWC
    STARTER --> TDA
```

四个关键认知：

1. **`DisplayContent` 是「一块屏的窗口世界」**，一个 displayId 一个实例，持有自己的 `DisplayAreaPolicy`（`DisplayContent.java` 行 330 字段、行 1149-1156 实例化）。
2. **DisplayArea 树不是硬编码的**，由 `DisplayAreaPolicy.Provider` 按 Feature 描述构建（`DisplayAreaPolicy.java` 行 95-118）；厂商插层级靠替换 Provider，不改 AOSP 分支。
3. **`TaskDisplayArea` 是任务容器边界**。Task 只能挂在一个 TDA 下，TDA 只能属于一棵 DisplayContent 树；**跨屏 = 换 TDA，不是换窗口坐标**。
4. **`RootWindowContainer` 是全局唯一任务树根**，所有屏的 DisplayContent 都是它的子节点，因此迁移任务在它内部完成（`RootWindowContainer.java` 行 1971-1979）。

### 2.2 建树：DisplayContent 只做一次策略实例化

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayContent.java 行 1145-1156
        final SurfaceControl.Builder b = mWmService.makeSurfaceBuilder(mSession)
                .setOpaque(true)
                .setContainerLayer()
                .setCallsite("DisplayContent");
        mSurfaceControl = b.setName(getName()).setContainerLayer().build();

        if (mDisplayAreaPolicy == null) {
            // Setup the policy and build the display area hierarchy.
            // Build the hierarchy only after creating the surface so it is reparented correctly
            mDisplayAreaPolicy = mWmService.getDisplayAreaPolicyProvider().instantiate(
                    mWmService, this /* content */, this /* root */,
                    mImeWindowsContainer);
        }
```

- **先建 Surface，再建树**。树里每个 DisplayArea 都要把 Surface reparent 到根，根没建就没法挂。
- **`mDisplayAreaPolicy == null` 只判一次**。运行期改层级必须走 Organizer，不能指望重建。
- **`getDisplayAreaPolicyProvider()` 是唯一策略入口**（`DisplayAreaPolicy.java` 行 184 读 `config_deviceSpecificDisplayAreaPolicyProvider`）。车机换 Provider 只改这个字符串资源。
- **`mImeWindowsContainer` 是 IME 占位容器**，即使屏不支持 IME 也要塞进去，否则输入法窗口没有合法父节点。

### 2.3 策略：DefaultProvider 如何切出一棵树

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicy.java 行 95-118
    static final class DefaultProvider implements DisplayAreaPolicy.Provider {
        @Override
        public DisplayAreaPolicy instantiate(WindowManagerService wmService,
                DisplayContent content, RootDisplayArea root,
                DisplayArea.Tokens imeContainer) {
            final TaskDisplayArea defaultTaskDisplayArea = new TaskDisplayArea(content, wmService,
                    "DefaultTaskDisplayArea", FEATURE_DEFAULT_TASK_CONTAINER);
            final List<TaskDisplayArea> tdaList = new ArrayList<>();
            tdaList.add(defaultTaskDisplayArea);

            // Define the features that will be supported under the root of the whole logical
            // display. The policy will build the DisplayArea hierarchy based on this.
            final HierarchyBuilder rootHierarchy = new HierarchyBuilder(root);
            // Set the essential containers (even if the display doesn't support IME).
            rootHierarchy.setImeContainer(imeContainer).setTaskDisplayAreas(tdaList);
            if (content.isTrusted()) {
                // Only trusted display can have system decorations.
                configureTrustedHierarchyBuilder(rootHierarchy, wmService, content);
            }

            // Instantiate the policy with the hierarchy defined above. This will create and attach
            // all the necessary DisplayAreas to the root.
            return new DisplayAreaPolicyBuilder().setRootHierarchy(rootHierarchy).build(wmService);
        }
```

1. **每块屏默认只建一个 TDA**，名字固定 `DefaultTaskDisplayArea`，feature 为 `FEATURE_DEFAULT_TASK_CONTAINER`（`DisplayAreaOrganizer.java` 行 63 定义为 `FEATURE_SYSTEM_FIRST + 1`）。**「每屏独立 TDA」在原生就成立**；厂商要新建的是「同一块屏里再切一个 TDA」。
2. **`content.isTrusted()` 决定有没有系统装饰**（行 110-113）。不可信屏根本没有 StatusBar/NavBar 落点，这是「副屏没有状态栏」的官方实现。
3. **TDA 是 `setTaskDisplayAreas` 传进去的**，不是建完树再 add；顺序错了会出现「TDA 存在但不接受任务」。`TaskDisplayArea` 构造器为包可见重载（`TaskDisplayArea.java` 行 190-213），最终 `super(service, Type.ANY, name, displayAreaFeature)`，本身不限制窗口类型。

### 2.4 启动判定链的核心：getOrCreateRootTask 的六级优先级

```java
// frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java 行 2819-2847
        // Next preference goes to the TaskDisplayArea candidate from launchParams
        // or activity options.
        TaskDisplayArea taskDisplayArea = null;
        if (launchParams != null && launchParams.mPreferredTaskDisplayArea != null) {
            taskDisplayArea = launchParams.mPreferredTaskDisplayArea;
        } else if (options != null) {
            final WindowContainerToken daToken = options.getLaunchTaskDisplayArea();
            taskDisplayArea = daToken != null
                    ? (TaskDisplayArea) WindowContainer.fromBinder(daToken.asBinder()) : null;
            if (taskDisplayArea == null) {
                final int launchDisplayId = options.getLaunchDisplayId();
                if (launchDisplayId != INVALID_DISPLAY) {
                    final DisplayContent displayContent = getDisplayContent(launchDisplayId);
                    if (displayContent != null) {
                        taskDisplayArea = displayContent.getDefaultTaskDisplayArea();
                    }
                }
            }
        }

        final int activityType = resolveActivityType(r, options, candidateTask);
        if (taskDisplayArea != null) {
            if (canLaunchOnDisplay(r, taskDisplayArea.getDisplayId())) {
                return taskDisplayArea.getOrCreateRootTask(r, options, candidateTask,
                        sourceTask, launchParams, launchFlags, activityType, onTop);
            } else {
                taskDisplayArea = null;
            }
        }
```

这是「应用为什么去了那块屏」的唯一答案，逐条拆：

- **`launchDisplayId` 只落到该屏的默认 TDA**（行 2829-2834）。车机自建 `CarPassengerTDA` 时，`setLaunchDisplayId` 进不去。
- **`launchParams.mPreferredTaskDisplayArea` 优先级更高**（行 2822-2823）。它来自 `LaunchParamsController`，意味着系统内部策略可以压过 App 的 options。
- **`canLaunchOnDisplay` 是硬闸门**（行 2841）。不通过就把 `taskDisplayArea` 置空，继续走候选任务复用——**这就是「指定副屏却回主屏」的典型路径：不是没解析，是解析后被拒后静默回退**。
- **完整优先级**：`options.getLaunchRootTask()`（行 2796-2801）＞ `launchTaskDisplayArea` ＞ `launchDisplayId` ＞ 候选任务所在 TDA ＞ 输入任务所在 TDA ＞ 默认 TDA。
- **`resolveActivityType` 在选 TDA 之后才算**（行 2839），因为类型要结合 candidateTask 推断。

### 2.5 两道闸门：canPlaceEntityOnDisplay 与 DWPC

```java
// frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java 行 2888-2912
    private boolean canLaunchOnDisplay(ActivityRecord r, Task task) {
        if (task == null) {
            Slog.w(TAG, "canLaunchOnDisplay(), invalid task: " + task);
            return false;
        }

        if (!task.isAttached()) {
            Slog.w(TAG, "canLaunchOnDisplay(), Task is not attached: " + task);
            return false;
        }

        return canLaunchOnDisplay(r, task.getTaskDisplayArea().getDisplayId());
    }

    /** @return true if activity record is null or can be launched on provided display. */
    private boolean canLaunchOnDisplay(ActivityRecord r, int displayId) {
        if (r == null) {
            return true;
        }
        if (!r.canBeLaunchedOnDisplay(displayId)) {
            Slog.w(TAG, "Not allow to launch " + r + " on display " + displayId);
            return false;
        }
        return true;
    }
```

`r.canBeLaunchedOnDisplay`（`ActivityRecord.java` 行 3114-3118）只做转发，真正判定在 `ActivityTaskSupervisor.canPlaceEntityOnDisplay`（行 381-413）：

- **默认屏永不限制**（行 385-387）。所以「主屏能起、副屏起不来」先怀疑权限，不要怀疑任务栈。
- **`mSupportsMultiDisplay` 是设备能力开关**，关掉后副屏启动全被拒，只有一行 warning。
- **`isCallerAllowedToLaunchOnDisplay` 拒绝时静默 `return false`**（行 393-398），回落到候选任务所在屏。
- **DWPC 是最后一道业务闸门**（行 400-413）。`mDwpcHelper.hasController()` 只对虚拟屏成立，**物理副屏走不到这里**——车机物理屏必须靠「启动前路由 + 权限」，不能指望 DWPC 拦截。
- 另一处独立拦截在 `ActivityStarter` 行 2047-2065，返回 `START_ABORTED` 而不是抛异常，避免把第三方 App 崩掉。

### 2.6 新屏加入：onDisplayAdded 只做三件事

```java
// frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java 行 2481-2503
    @Override
    public void onDisplayAdded(int displayId) {
        if (DEBUG_ROOT_TASK) Slog.v(TAG, "Display added displayId=" + displayId);
        synchronized (mService.mGlobalLock) {
            final DisplayContent display = getDisplayContentOrCreate(displayId);
            if (display == null) {
                return;
            }
            // Do not start home before booting, or it may accidentally finish booting before it
            // starts. Instead, we expect home activities to be launched when the system is ready
            // (ActivityManagerService#systemReady).
            if (mService.isBooted() || mService.isBooting()) {
                startSystemDecorations(display);
            }
            // Drop any cached DisplayInfos associated with this display id - the values are now
            // out of date given this display added event.
            mWmService.mPossibleDisplayInfoMapper.removePossibleDisplayInfos(displayId);
        }
    }

    private void startSystemDecorations(final DisplayContent displayContent) {
        startHomeOnDisplay(mCurrentUser, "displayAdded", displayContent.getDisplayId());
        displayContent.getDisplayPolicy().notifyDisplayReady();
    }
```

**这是「副屏插上就出现桌面 + 状态栏」的根源**：

- `getDisplayContentOrCreate` 一进来就建 DisplayContent 与整棵 DisplayArea 树；
- `startSystemDecorations` 无条件给这块屏起 Home（行 2501），**没有任何角色判断**；
- `notifyDisplayReady` 让 DisplayPolicy 开始布局，SystemUI 若已监听该 display 就会 attach 状态栏/导航栏。

正确拦截点按风险从低到高：**SystemUI 按 display 过滤 ＜ Provider 不建装饰区 ＜ 改 `startSystemDecorations` 调用条件**。改最后一处会影响投屏/折叠的正常 Home 行为，本 Demo 不这么做。

### 2.7 迁移与归属的三条硬事实

- `RootWindowContainer.moveRootTaskToDisplay`（行 1971-1979）**只接受 rootTaskId**，内部 `moveRootTaskToTaskDisplayArea(rootTaskId, displayContent.getDefaultTaskDisplayArea(), onTop)`；传子任务 id 会在行 1937 抛异常。
- 对外入口 `ActivityTaskManagerService.moveRootTaskToDisplay`（行 2979-2991）校验 `INTERNAL_SYSTEM_WINDOW`，且 `ON_TOP` 硬编码，**没有「迁到副屏但不置顶」的入口**。
- `ActivityRecord.getDisplayId()`（行 6819-6825）返回 `getRootTask().getDisplayId()`；`TaskFragment.getDisplayId()`（行 500-503）返回 `getDisplayContent().mDisplayId`。**ActivityRecord 没有独立 displayId 字段，永远跟着根任务走**——所以迁任务就是迁 Activity，只改 Layer 不改归属。

### 2.8 端到端时序

```mermaid
sequenceDiagram
    participant APP as 应用
    participant AS as ActivityStarter
    participant LPC as LaunchParamsController
    participant RWC as RootWindowContainer
    participant ATS as ActivityTaskSupervisor
    participant DC as DisplayContent
    participant SF as SurfaceFlinger

    APP->>AS: startActivity 携带 ActivityOptions
    AS->>LPC: calculate 计算 LaunchParams
    LPC-->>AS: mPreferredTaskDisplayArea 或空
    AS->>AS: computeLaunchParams 赋值目标 TDA
    AS->>RWC: getOrCreateRootTask
    RWC->>RWC: 尝试 launchRootTask 与 TDA token 与 launchDisplayId
    RWC->>ATS: canPlaceEntityOnDisplay
    ATS-->>RWC: 允许或拒绝
    RWC->>DC: 在目标 TDA 建根任务
    DC-->>RWC: RootTask
    RWC-->>AS: 目标根任务
    AS->>SF: 新窗口事务提交
    SF-->>APP: 目标屏首帧
```

注意第 3 步：**`computeLaunchParams` 早于 `getOrCreateRootTask`**（`ActivityStarter.java` 行 1989-1999），所以系统侧改写目标屏的最佳切入点就在这里，改完 TDA 后面整条链自然跟着走。

### 2.9 车机三屏与多 TDA

原生「一屏一 TDA」；车机常见「一屏多 TDA」：

```mermaid
graph TD
    DC0[中控 DisplayContent 0] --> TDA0[DefaultTaskDisplayArea]
    DC0 --> TDA0B[CarLeftTDA 左半屏]
    DC1[仪表 DisplayContent 1] --> TDA1[DefaultTaskDisplayArea 仪表专用]
    DC2[副驾 DisplayContent 2] --> TDA2[DefaultTaskDisplayArea]
    TDA2 --> TDA2B[CarPassengerTDA 副驾娱乐]
```

对应 `DisplayAreaPolicyBuilder` 官方注释的多 RootDisplayArea 示例（`DisplayAreaPolicyBuilder.java` 行 60-100）：先建多个 `RootDisplayArea`、各自 `setTaskDisplayAreas`，再用 `selectRootForWindowFunc` 决定窗口挂哪个根。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 每屏独立 DisplayContent 与 DisplayArea 树 | `DisplayContent.java` 行 1149-1156 | 插屏即建 |
| 每屏独立 TDA | `DisplayAreaPolicy.java` 行 100-107 | 默认 `DefaultTaskDisplayArea` |
| 同屏多 TDA | `DisplayAreaOrganizerController.java` 行 197-250 | 系统服务申请，持久 TDA |
| 启动到指定屏或指定 TDA | `ActivityOptions.java` 行 1566、1588 | 屏级或 TDA 级 |
| 已运行任务换屏 | `ActivityTaskManagerService.java` 行 2979 | rootTask 粒度，权限受限 |

### 3.2 做不到的，以及为什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 任意 taskId 直接换屏 | `RootWindowContainer.java` 行 1933-1949 | 只接受 rootTaskId |
| 迁到自建 TDA | `RootWindowContainer.java` 行 1978 | 写死默认 TDA |
| 迁到副屏且不置顶 | `ActivityTaskManagerService.java` 行 2987 | `ON_TOP` 硬编码 |
| 普通 App 强制别的 App 换屏 | `ActivityTaskManagerService.java` 行 2980 | 需要 `INTERNAL_SYSTEM_WINDOW` |
| 无权限 App 启动到物理副屏 | `ActivityTaskSupervisor.java` 行 393-398 | 权限校验拒绝 |
| 副屏不出现桌面 | `RootWindowContainer.java` 行 2500 | `startSystemDecorations` 无条件 |
| 迁屏不重建画面 | `ActivityRecord.java` 行 6819 | 归属变更必然触发配置变更 |

### 3.3 为什么边界在这里

多屏的设计目标是「**一块屏一个世界，世界之间只通过任务迁移交互**」：树必须独立，否则层级互相影响；TDA 必须从属，否则任务没有唯一归属；迁移必须以根任务为单位，否则任务内部会出现跨屏 Activity；迁移必须提权，否则任意应用都能劫持别人的界面。这些约束是为了让「归属」成为**单值、可判定、可调试**的状态。厂商只能在「谁来决定归属」这一层加策略，不能改「归属必须单值」这条底层假设。

### 3.4 本基线命名纠正

全量 grep `moveTaskToDisplay` **无任何结果**（`services/core/java/com/android/server/wm/` 与 `core/java/android/app/` 均无）。本基线只有：`ActivityTaskManagerService.moveRootTaskToDisplay`（行 2979）、`RootWindowContainer.moveRootTaskToDisplay`（行 1971）、`RootWindowContainer.moveRootTaskToTaskDisplayArea`（行 1933，包内可见）。网传的 `moveTaskToDisplay` 是旧版本 API 记忆，**不要引用**；迁子任务时先取根任务。

---

## 四、定制方案设计与选型

| 方案 | 做法 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A 应用自觉 | `setLaunchDisplayId` / `am start --display` | 零系统改动，官方 API | 依赖 App；无权限时静默失败 | 自家导航/音乐/视频 |
| B 系统强制路由 | 启动链改写 TDA + 已运行任务迁移 | 不依赖 App，可热更新 | 需改 WMS；迁移有重建 | 车机固定角色屏 |
| C 策略定制 | 定制 Provider、多 TDA、装饰过滤 | 从根上解决串屏 | 改动大，升级成本高 | 座舱硬件形态固定 |

**选 B + C**：C 定「屏的角色与层级」，B 定「某个包去哪个屏」，两者共用同一份属性配置，避免策略分裂。

```mermaid
graph TD
    PROP[属性 persist.sys.wms.demo.multidisplay] --> POLICY[MultiDisplayRoutingPolicy]
    POLICY --> STARTER[ActivityStarter.computeLaunchParams 改写 TDA]
    POLICY --> SVC[CarDisplayRouter 系统服务]
    SVC --> ATMS[ActivityTaskManagerService.moveRootTaskToDisplay]
    ATMS --> RWC[RootWindowContainer 迁移根任务]
    POLICY --> PROVIDER[VendorDisplayAreaPolicy 可选]
    PROVIDER --> MAIN[中控 完整装饰]
    PROVIDER --> CLUSTER[仪表 无装饰 单 TDA]
    PROVIDER --> PASS[副驾 默认 TDA 加娱乐 TDA]
```

串屏根因清单：

| 根因 | 触发条件 | 源码依据 | 表现 |
|---|---|---|---|
| 目标被更高优先级覆盖 | 同时传了 launchRootTask 或 launchTaskDisplayArea | `RootWindowContainer.java` 行 2794-2837 | displayId 被忽略 |
| 权限不足被静默拒绝 | 第三方 App 启动到物理副屏 | `ActivityTaskSupervisor.java` 行 393-398 | 回落候选屏 |
| 复用候选任务 | 同 taskAffinity 任务已存在 | `getOrCreateRootTask` 内部候选逻辑 | 第二次启动回旧屏 |
| 迁到了默认 TDA | 自建 TDA 场景用 moveRootTaskToDisplay | `RootWindowContainer.java` 行 1978 | 任务进 DefaultTaskDisplayArea |
| 迁窗口没迁任务 | 直接改 Layer 或 Surface | `ActivityRecord.java` 行 6819 | 画面在副屏，触摸在主屏 |
| 新屏自动起 Home | 插屏即 startSystemDecorations | `RootWindowContainer.java` 行 2500 | 副屏桌面压住业务 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.wms.demo.multidisplay` | 0 | 总开关，0 时与原生完全一致 |
| `persist.sys.wms.demo.multidisplay.map` | 空 | 形如 `com.example.nav:2,com.example.dash:1` |
| `persist.sys.wms.demo.multidisplay.force` | 0 | 已运行任务是否强制迁移 |

### 5.2 策略类 MultiDisplayRoutingPolicy

放到 `frameworks/base/services/core/java/com/android/server/wm/MultiDisplayRoutingPolicy.java`。

```java
/*
 * 车机多屏路由策略：包名 -> displayId。
 * 约束：可能被 ActivityStarter 在持有 mGlobalLock 时调用，
 *       因此只允许读 SystemProperties，禁止 binder、文件 IO、PMS 查询。
 */
package com.android.server.wm;

import android.content.pm.ActivityInfo;
import android.os.SystemProperties;
import android.util.Slog;
import android.view.Display;

import java.util.HashMap;
import java.util.Map;

final class MultiDisplayRoutingPolicy {
    private static final String TAG = "WmsDemoMultiDisplay";
    private static final String PROP_ENABLE = "persist.sys.wms.demo.multidisplay";
    private static final String PROP_MAP = "persist.sys.wms.demo.multidisplay.map";

    private static String sRaw;
    private static final Map<String, Integer> sMap = new HashMap<>();

    private MultiDisplayRoutingPolicy() {}

    static boolean enabled() {
        return SystemProperties.getBoolean(PROP_ENABLE, false);
    }

    /** 解析 pkg:displayId 列表；属性不变时复用缓存，避免锁内重复 split。 */
    private static void refreshLocked() {
        final String raw = SystemProperties.get(PROP_MAP, "");
        if (raw.equals(sRaw)) {
            return;
        }
        sRaw = raw;
        sMap.clear();
        for (String pair : raw.split(",")) {
            final String[] kv = pair.split(":");
            if (kv.length != 2) {
                continue;
            }
            try {
                sMap.put(kv[0].trim(), Integer.parseInt(kv[1].trim()));
            } catch (NumberFormatException e) {
                Slog.w(TAG, "bad entry " + pair);
            }
        }
    }

    /**
     * 返回目标 displayId；INVALID_DISPLAY 表示不接管。
     * 只做「包名 -> id」映射，能否放行仍交给原生 canLaunchOnDisplay。
     */
    static int resolveDisplayId(ActivityInfo info, int currentDisplayId) {
        if (!enabled() || info == null || info.applicationInfo == null) {
            return Display.INVALID_DISPLAY;
        }
        synchronized (MultiDisplayRoutingPolicy.class) {
            refreshLocked();
            final Integer target = sMap.get(info.applicationInfo.packageName);
            if (target == null || target == currentDisplayId) {
                return Display.INVALID_DISPLAY;
            }
            Slog.i(TAG, "route " + info.applicationInfo.packageName
                    + " from " + currentDisplayId + " to " + target);
            return target;
        }
    }
}
```

设计约束：**不做权限判断**（权限仍归原生闸门，避免两套真相）；**缓存以属性字符串为 key**，属性变了自动重建；**不用 `ActivityTaskManager` 反查任务**，会重入 `mGlobalLock`。

### 5.3 启动链补丁：改 computeLaunchParams

```diff
--- a/frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java
+++ b/frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java
@@ 行 1989-1999 computeLaunchParams
     private void computeLaunchParams(ActivityRecord r, ActivityRecord sourceRecord,
             Task targetTask) {
         mSupervisor.getLaunchParamsController().calculate(targetTask, r.info.windowLayout, r,
                 sourceRecord, mOptions, mRequest, PHASE_BOUNDS, mLaunchParams);
         mPreferredTaskDisplayArea = mLaunchParams.hasPreferredTaskDisplayArea()
                 ? mLaunchParams.mPreferredTaskDisplayArea
                 : mRootWindowContainer.getDefaultTaskDisplayArea();
+        // 厂商定制：属性开启时用包名策略覆盖目标 TDA。
+        // 位置早于 getOrCreateRootTask、晚于 LaunchParams 计算，
+        // 既能压过 ActivityOptions，又不破坏 launchRootTask 的语义。
+        if (MultiDisplayRoutingPolicy.enabled() && r != null) {
+            final int routed = MultiDisplayRoutingPolicy.resolveDisplayId(
+                    r.info, mPreferredTaskDisplayArea.getDisplayId());
+            if (routed != android.view.Display.INVALID_DISPLAY) {
+                final DisplayContent dc =
+                        mRootWindowContainer.getDisplayContentOrCreate(routed);
+                if (dc != null) {
+                    mPreferredTaskDisplayArea = dc.getDefaultTaskDisplayArea();
+                }
+            }
+        }
         mPreferredWindowingMode = mLaunchParams.windowingMode;
     }
```

为什么选这里：能覆盖第三方 App；保留 `launchRootTask` 最高优先级；后面 `canLaunchOnDisplay` 与 DWPC 仍在，不绕过权限。

### 5.4 已运行任务的强制迁移

```java
// 文件：packages/apps/CarDisplayRouter/src/com/demo/car/CarDisplayRouter.java
/** 系统应用：把已在运行的任务迁到目标屏。需要 platform 签名与 INTERNAL_SYSTEM_WINDOW。 */
public static boolean moveToDisplay(int taskId, int displayId) {
    if (!SystemProperties.getBoolean("persist.sys.wms.demo.multidisplay", false)) {
        return false;
    }
    try {
        final IActivityTaskManager atm = ActivityTaskManager.getService();
        final TaskInfo info = atm.getTaskInfo(taskId);
        if (info == null) {
            return false;
        }
        // 原生只接受根任务 id，传子任务 id 会抛 IllegalArgumentException
        atm.moveRootTaskToDisplay(info.getRootTaskId(), displayId);
        Log.i(TAG, "moved rootTask " + info.getRootTaskId() + " to display " + displayId);
        return true;
    } catch (RemoteException | SecurityException e) {
        Log.e(TAG, "move failed", e);
        return false;
    }
}
```

### 5.5 同屏多 TDA 的创建

```java
// 系统服务内：为副驾屏再建一个娱乐 TDA
final DisplayAreaOrganizer organizer = new DisplayAreaOrganizer(mHandler) {
    @Override public void onDisplayAreaAppeared(DisplayAreaInfo info, SurfaceControl leash) { }
    @Override public void onDisplayAreaVanished(DisplayAreaInfo info) { }
    @Override public void onDisplayAreaInfoChanged(DisplayAreaInfo info) { }
};
// 1) 先注册根，拿到根 DisplayArea
organizer.registerOrganizer(DisplayAreaOrganizer.FEATURE_ROOT);
// 2) 在副驾屏的根下建 TDA，token 可直接用于 setLaunchTaskDisplayArea
final DisplayAreaAppearedInfo tda = organizer.createTaskDisplayArea(
        passengerDisplayId, DisplayAreaOrganizer.FEATURE_ROOT, "CarPassengerTDA");
final WindowContainerToken tdaToken = tda.getDisplayAreaInfo().token;
```

这是车机「一块屏分区」的唯一正规入口：`createTaskDisplayArea`（`DisplayAreaOrganizer.java` 行 208）→ `DisplayAreaOrganizerController.createTaskDisplayArea`（行 197-250），要求 `MANAGE_ACTIVITY_TASKS` 且目标屏 trusted。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/wm/MultiDisplayRoutingPolicy.java` | 新增 | 属性与包名映射 |
| `.../server/wm/ActivityStarter.java` | 修改 | `computeLaunchParams` 改写 TDA |
| `packages/apps/CarDisplayRouter/` | 新增 | 已运行任务迁移入口 |
| `device/.../system.prop` | 修改 | 预置 `persist.sys.wms.demo.multidisplay` |

```bash
cd /path/to/aosp
source build/envsetup.sh && lunch aosp-userdebug
m services -j16 && m CarDisplayRouter -j16

adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb push out/target/product/aosp/system/app/CarDisplayRouter/CarDisplayRouter.apk \
        /system/app/CarDisplayRouter/
adb reboot
```

```bash
adb shell setprop persist.sys.wms.demo.multidisplay 1
adb shell setprop persist.sys.wms.demo.multidisplay.map "com.example.nav:2,com.example.dash:1"
adb reboot
```

SELinux：新增 `persist.sys.wms.demo.*` 属性，user 版本 enforcing 下需给 `system_server` 与 `CarDisplayRouter` 的 `set_prop` 权限，否则 `setprop` 静默失败；用 `adb logcat -b all | grep avc | grep wms.demo` 确认。

---

## 七、验证方法

### 7.1 屏与树

```bash
adb shell dumpsys window displays | grep -E "Display: mDisplayId|rootTasks="
adb shell dumpsys window displays | grep -E "DisplayArea|TaskDisplayArea|FEATURE_"
adb shell dumpsys SurfaceFlinger --displays    # 跨篇核对 layerStack
```

预期：每屏一行 `Display: mDisplayId=N rootTasks=M`（`DisplayContent.java` 行 3413）；仪表屏树里没有 StatusBar/NavBar 对应的 Feature 区。

### 7.2 启动归属

```bash
adb shell am start --display 1 -n com.example.dash/.MainActivity
adb shell dumpsys activity activities | grep -E "Display #|rootTaskId|Hist"
adb logcat -s WmsDemoMultiDisplay
```

预期：日志 `route com.example.dash from 0 to 1`；任务出现在 `Display #1` 段；`rootTaskId` 是新建而非复用。

**数据口径**：`dumpsys activity activities` 按 Display 分段，段头来自 `DisplayContent.dump` 的 `Display: mDisplayId=`（行 3413），任务行开头是 `rootTaskId=`（`Task.java` 行 3712）。不要用 Activity 名字猜屏，一定看段头。

### 7.3 迁移与装饰

```bash
adb shell dumpsys activity activities | grep -A20 "Display #0" > /tmp/before.txt
# 用 5.4 的入口迁移，或产品自带的 am task move 命令
adb shell dumpsys activity activities | grep -A20 "Display #1"
adb shell dumpsys window displays | grep -iE "mStatusBar|mNavigationBar|mLastDisableFlags"
adb shell dumpsys input | grep -i "displayId"
adb shell dumpsys activity activities | grep -E "ACTIVITY_TYPE_HOME"
```

预期：任务整体出现在 `Display #1`，Activity 数不变、`rootTaskId` 不变；只有中控段有 `mStatusBar`；Input 中该窗口 displayId 同步为 1；仪表段无 Home 任务。跨屏成功率用脚本循环 100 次统计，迁移耗时用 `atrace -t 3 wm` 看 `moveRootTaskToDisplay`，P95 ≤ 300ms。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 指定副屏仍在主屏 | 调用方无跨屏权限被静默拒绝 | `logcat` 搜 `Not allow to launch` | 系统签名或改系统侧路由 |
| 第二次启动回旧屏 | 候选任务被复用 | 看 taskAffinity 与 rootTaskId | 加 `FLAG_ACTIVITY_MULTIPLE_TASK` 或迁移已有任务 |
| 自建 TDA 里没有任务 | 用了 `moveRootTaskToDisplay` | 日志对比 TDA 名 | 改用 `setLaunchTaskDisplayArea` 或 reparent |
| 迁移抛 IllegalArgumentException | 传了子任务 id | 看异常里的 rootTask 名 | 先 `getRootTaskId()` |
| 副屏出现桌面 | `startSystemDecorations` 无条件执行 | `dumpsys activity` 看 Home 任务 | Provider 或 SystemUI 拦截 |
| 副屏出现状态栏 | 该屏 trusted 且 Provider 未过滤 | `dumpsys window displays` 看 Feature | 定制 Provider 不建装饰区 |
| 画面在副屏但点不到 | Input viewport 未跟随 | `dumpsys input` 看 displayId | 迁移后同步焦点与 viewport |
| 迁移后任务散架 | 只迁了一个子任务 | 迁移前后 Activity 数对比 | 迁根任务 |
| 属性改了不生效 | SELinux 拒绝或未重启 | `getprop` + `logcat avc` | 补 sepolicy 或重启 |
| 热插拔 system_server 重启 | DisplayContent 释放竞态 | `logcat` 看 NPE | 先停 Input 再销毁 DC |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 启动链变慢 | 中 | 每次启动多一次属性解析 | 缓存 raw 字符串，命中即返回 |
| 策略误伤主屏 | 高 | 映射写错导致主屏应用被搬走 | 只允许非 0 displayId，且校验 display 存在 |
| 迁移打断前台 | 中 | 目标屏任务被顶掉 | 迁移前记录原根任务，失败回滚 |
| 装饰缺失 | 中 | 副屏 Toast/音量条无落点 | 只对指定角色屏关闭装饰 |
| 输入不同步 | 高 | 看得见点不到 | 迁移后主动切焦点并校验 |
| 多用户越权 | 高 | 跨用户迁移任务 | 只允许同 userId，校验 `Task.mUserId` |

```bash
adb shell setprop persist.sys.wms.demo.multidisplay 0
adb shell setprop persist.sys.wms.demo.multidisplay.map ""
adb reboot
```

回退必须做到「不改代码也能关」：`computeLaunchParams` 补丁第一行就是 `MultiDisplayRoutingPolicy.enabled()`，为 false 时与原生逐行等价。

---

## 十、延伸问答

### Q1：`launchDisplayId` 到底是怎么变成「任务归属」的？

**考点**：启动链。

**答案**：

- `setLaunchDisplayId`（`ActivityOptions.java` 行 1566）只写 Bundle；
- `getOrCreateRootTask` 行 2829-2834 读它，取 `getDisplayContent(launchDisplayId).getDefaultTaskDisplayArea()`；
- 在该 TDA 下建根任务；`ActivityRecord.getDisplayId()`（行 6819）再反查根任务的 displayId。

**加分项**：它只落到默认 TDA，精确到自建 TDA 必须用 `setLaunchTaskDisplayArea`。

### Q2：为什么「指定了副屏却回到主屏」，日志只有一行 warning？

**考点**：静默回退。

**答案**：

- `canLaunchOnDisplay` 拒绝后把 `taskDisplayArea` 置空（`RootWindowContainer.java` 行 2844-2846），继续走候选任务复用；
- 拒绝原因在 `ActivityTaskSupervisor.canPlaceEntityOnDisplay`：非默认屏、`mSupportsMultiDisplay` 为假、无权限、DWPC 拒绝；
- 只有 `Slog.w(TAG, "Not allow to launch ...")`，不抛异常——避免第三方 App 因 `startActivity` 崩掉。

### Q3：一块物理屏能不能有两个 TaskDisplayArea？怎么建？

**考点**：多 TDA。

**答案**：

- 能。`DisplayAreaOrganizer.createTaskDisplayArea`（行 208）→ `DisplayAreaOrganizerController.createTaskDisplayArea`（行 197-250）；
- 需要 `MANAGE_ACTIVITY_TASKS`，目标 display 必须 trusted（行 211-214）；
- 建完拿 token，用 `setLaunchTaskDisplayArea` 投放。

**加分项**：`moveRootTaskToDisplay` 永远只进默认 TDA（行 1978），自建 TDA 必须用 `moveRootTaskToTaskDisplayArea`。

### Q4：插入副屏后为什么自动出现桌面和状态栏？该在哪拦？

**考点**：onDisplayAdded。

**答案**：

- `onDisplayAdded`（行 2481-2496）建 DisplayContent 后调 `startSystemDecorations`；
- `startSystemDecorations`（行 2500-2503）无条件 `startHomeOnDisplay` 并 `notifyDisplayReady`；
- 状态栏来自 `DisplayAreaPolicy.DefaultProvider` 的 `content.isTrusted()` 分支（行 110-113）。

**加分项**：三个拦截点风险从低到高是「SystemUI 按 display 过滤 ＜ Provider 不建装饰区 ＜ 改 startSystemDecorations 条件」。

### Q5：迁移任务后为什么「看得见点不到」？

**考点**：归属与输入。

**答案**：

- 任务归属变了，Input 的焦点与 viewport 仍指向原 display；
- `ActivityRecord.getDisplayId` 跟着根任务走（行 6819），窗口 Layer 跟着树走，所以画面正确；
- Input 的 display 映射通常在配置变更后异步完成。

**加分项**：验收必须同时看 `dumpsys window displays` 与 `dumpsys input`，只看画面会漏。

### Q6：车机三屏怎么配最稳？

**考点**：综合方案。

**答案**：

- 硬件层：三块面板三个物理 displayId，不做 mirror；
- 系统层：仪表屏 Provider 不建装饰区，副驾屏按需建第二个 TDA；
- 路由层：属性映射包名到 displayId，`computeLaunchParams` 改写 TDA；
- 兜底层：`canLaunchOnDisplay` 与 DWPC 保留，防越权；
- 验收层：跨屏 100 次、迁移 100 次、热插拔 20 次。

**加分项**：不要用 `setLaunchDisplayId` 解决第三方 App 落屏，它不可强制且无权限时静默失败。

---

> **与其它文档的衔接**：SF 侧 layerStack 与逐屏合成见 `sf/demos/03_multidisplay`；系统栏与 insets 见 `wms/demos/05_systembar`；转场与远程动画见 `wms/demos/06_transition`；多用户与任务栈恢复见 `ams/demos/04_multiuser`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../../16_debugging/WMS调试手册.md)。
