# AMS 版本演进与 Android 14/15/16 差异（专题 15）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：本文第 1-2 章的「本基线」部分基于 Android 13 / TP1A（MTK 定制分支）实测；Android 14/15/16 部分基于公开 AOSP 源码、官方行为变更文档与 `android.googlesource.com` 分支，**不是本基线实测，行号不保证**。
> 阅读口径：本库其他 AMS 专题讲的是 Android 13 的「现状」；本文讲「更高版本变成什么样、为什么变、对定制和排障有什么影响」。
> 联系邮箱：`lzxDchaser@126.com`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

AMS（ActivityManagerService）是 Android 的「进程与组件运行态」中心：Activity/Service/广播/Provider 的调度、进程优先级与 OOM adj、ANR/Crash、多用户、冻结与退出追踪都在这里。它不是一个稳定的单体：**每一代 Android 都会通过行为变更（Behavior Changes）、兼容性开关（Compat Change）、AOSP 重构（如广播队列）改变它的边界**。

本文回答三个问题：

1. Android 14/15/16 对 AMS 有哪些「会影响定制与排障」的变化？
2. 这些变化变成什么样、为什么、优点和代价是什么？
3. 新版源码在哪个路径、哪个 tag，怎么自己继续读？

### 1.2 为什么（Why）——版本差异为什么必须单独讲

1. **行为变更按 targetSdk 分层**：Android 14 的 FGS 类型、动态广播导出标志、JobScheduler ANR 等，只对 `targetSdk >= 34` 强制；Android 15 的 FGS 超时、BAL 限制只对 `targetSdk >= 35`；但 Android 14 的「缓存进程广播排队」、Android 16 的「有序广播优先级不再全局」等是 **all apps** 生效。定制项目如果只改代码不看 targetSdk，很容易「本地好的、量产炸」。
2. **AOSP 内部重构会改 dumpsys 与日志**：Android 14 广播队列从 4 条传统队列切到 `BroadcastQueueModernImpl` 的按进程队列，`dumpsys activity broadcasts` 的结构、超时日志、`mBroadcastQueues` 形态都变了。照 Android 13 的日志关键字排障会抓不到。
3. **厂商定制点会迁移**：FGS、BAL、冻结、广播队列是车机/手机厂商最常改的地方；新版本把「白名单/豁免」逐步收到系统权限与 compat change 后面，原来的 `persist.sys.*` 旁路可能失效。
4. **API 与 CTS 会卡版本**：Android 14/15/16 对 FGS 类型、JobScheduler、BAL 的 CTS/GTS 用例逐年加严，定制不改可能过不了认证。
5. **排障证据链变了**：Android 15 新增 `Service.onTimeout(int,int)`；Android 16 新增 Job 停止原因、`ApplicationStartInfo`；不掌握新证据点，只能看到「服务被杀/任务没跑」的表象。

### 1.3 怎么做（How）

一句话：**先确认设备 API level 与 App targetSdk，再按「行为变更（all apps / targetSdk）+ AOSP 重构 + 厂商定制」三条线逐项对照；新版只信路径与 tag，不信行号。**

```mermaid
graph TD
    DEV["设备: ro.build.version.sdk / release"]
    TGT["App: targetSdkVersion"]
    ALL["all apps 行为变更"]
    TGTONLY["targetSdk 行为变更"]
    AOSP["AOSP 重构: 广播队列/冻结/Job"]
    OEM["C 平台定制: 白名单/属性/服务"]
    DEV --> ALL
    TGT --> TGTONLY
    DEV --> AOSP
    OEM --> TGTONLY
    ALL --> IMPACT["定制与排障影响"]
    TGTONLY --> IMPACT
    AOSP --> IMPACT
```

### 1.4 版本与基线对照

| 版本 | API | AOSP 分支/tag 示例 | 本文关注点 |
|---|---|---|---|
| Android 13 | 33 | 本基线 TP1A / `android13-release` | 本库现有专题的实测基线 |
| Android 14 | 34 | `android14-release` / `android-14.0.0_r*` | FGS 类型、现代广播队列、动态接收器导出、JobScheduler ANR |
| Android 15 | 35 | `android15-release` / `android-15.0.0_r*` | FGS 超时、BAL/SAW 限制、私有空间、冻结与 Binder |
| Android 16 | 36 | `android16-release` / `android-16.0.0_r*` | Job 配额、有序广播优先级、启动信息、16 KB 页 |

> 版本号与 API 以 `developer.android.com/about/versions/<N>` 与设备 `getprop ro.build.version.sdk` 为准；AOSP tag 以 `android.googlesource.com/platform/frameworks/base` 为准。

---

## 2. 核心代码剖析

> 本章「本基线」引用是 Android 13 实测；「新版」只给路径/tag，不给行号，避免把 13 的行号套到 14/15/16。

### 2.1 知识点一：Android 14 的 FGS 类型强制与 while-in-use 权限

**变成什么样**：

- `targetSdk >= 34` 的前台服务必须声明至少一个 `foregroundServiceType`，并申请对应类型权限（如 `FOREGROUND_SERVICE_CAMERA`、`FOREGROUND_SERVICE_LOCATION`、`FOREGROUND_SERVICE_MICROPHONE`）。
- 使用 while-in-use 权限（相机/位置/麦克风）的 FGS，必须在 App 可见时创建；从后台启动会抛 `SecurityException`。
- 缺少类型或权限时，`startForeground()` 抛异常，服务无法进入前台。

**为什么**：Android 14 把「前台服务」从「一个笼统的保活通道」拆成「有明确用户可见用途的类型」，防止后台滥用相机/麦克风/位置。代价是厂商原来靠 `startForeground()` 无类型保活的方案必须补类型与权限。

**源码位置（新版）**：

| 内容 | 路径 | 版本 |
|---|---|---|
| FGS 类型校验/启动 | `frameworks/base/services/core/java/com/android/server/am/ActiveServices.java` | android14-release |
| FGS 类型常量/权限 | `frameworks/base/core/java/android/content/pm/ServiceInfo.java`、`frameworks/base/core/java/android/app/Service.java` | android14-release |
| 兼容性开关 | `frameworks/base/core/java/android/app/ActivityManager.java`（`FGS_TYPE_*` compat） | android14-release |

**定制/排障影响**：

- 车机 DVR/倒车/监控类服务必须把 `foregroundServiceType` 写对；只加 `FOREGROUND_SERVICE` 不够。
- 排障先看 `dumpsys activity services <pkg>` 的 `foregroundServiceType` 与 `logcat` 的 `SecurityException`，再看 `AppOps`。

### 2.2 知识点二：Android 14 的现代广播队列（BroadcastQueueModernImpl）

**变成什么样**：

- Android 13 及以前，AMS 维护 4 条广播队列（前台/后台/前台 offload/后台 offload）。Android 14 默认开启 modern queue：`mBroadcastQueues` 收敛为一条 `BroadcastQueueModernImpl`（`mBroadcastQueues[0]`），内部按「目标进程」建 `BroadcastProcessQueue`，每条进程队列再分 `mPendingUrgent` / `mPending` / `mPendingOffload` 三个子队列。
- 分发模型从「全局队列 + 顺序扫描」变成「按进程可运行列表 + runnableAt 调度」；冷启动一次只允许一个 `mRunningColdStart`，暖启动先临时解冻进程。
- 无序/动态接收器可以走 `assumeDelivered`（不等回执、不做 ANR 跟踪）；有序广播仍有 soft/hard 超时（前台约 10s/40s，后台约 60s/90s，可调试倍率）。
- Android 14 all apps 还有一条：**缓存进程的 context-registered 广播会排队**，等 App 变成 active 再投递；manifest 广播不受这条影响。

**为什么**：旧的多队列模型在大量进程、大量广播时会出现「全局队头阻塞」；按进程队列能把「某个慢进程」与「其他进程」隔离，冷启动也能按进程状态精细调度。代价是 `dumpsys activity broadcasts` 的输出、超时日志、队列调参项全部变化。

**源码位置（新版）**：

| 内容 | 路径 | 版本 |
|---|---|---|
| 现代队列 | `frameworks/base/services/core/java/com/android/server/am/BroadcastQueueModernImpl.java` | android14-release / android15-release |
| 进程队列 | `frameworks/base/services/core/java/com/android/server/am/BroadcastProcessQueue.java` | android14-release |
| 队列选择 | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`（`mEnableModernQueue`） | android14-release |
| 旧队列 | 同目录 `BroadcastQueueImpl.java` | android14-release（兼容保留） |

> 注意：较新分支（社区资料指向 API 37）出现「现代队列实现合并回 `BroadcastQueueImpl`」的迹象；在 `android16-release` 上请先 `git ls-tree` 确认 `BroadcastQueueModernImpl.java` 是否仍存在，不要照搬本文文件名。

**定制/排障影响**：

- `dumpsys activity broadcasts` 要看进程队列、`runnableAt`、`mRunningColdStart`，不再只看 4 条队列。
- 广播超时/ANR 先区分「有序/无序」「动态/manifest」「前台/后台」，再看 soft/hard 超时。
- 厂商若在 `BroadcastQueue` 里加白名单/旁路，Android 14 需要同时改 `BroadcastQueueModernImpl` 与 `BroadcastProcessQueue`，只改旧 `BroadcastQueue` 无效。

### 2.3 知识点三：Android 14 的动态接收器导出标志与 JobScheduler ANR

**变成什么样**：

- `targetSdk >= 34` 时，`registerReceiver()` 必须显式传 `RECEIVER_EXPORTED` 或 `RECEIVER_NOT_EXPORTED`；不传抛 `SecurityException`。这是为了防止「动态注册的接收器被外部 App 隐式命中」。
- JobScheduler 对 `targetSdk >= 34` 的 App：`onStartJob()`/`onStopJob()` 超过约 8s 会被上报为 ANR（"No response to onStartJob/onStopJob"），并计入 `ApplicationExitInfo` 的 ANR 记录；旧版本这类 ANR 可能不显式上报。
- `killBackgroundProcesses()` 只能杀自己 App 的进程。

**为什么**：动态接收器是隐式广播被滥用的入口；JobScheduler 回调阻塞主线程会拖垮系统调度。代价是「以前靠动态注册 + 不写 flag 的兼容代码」必须改。

**源码位置（新版）**：

| 内容 | 路径 | 版本 |
|---|---|---|
| 动态接收器导出校验 | `frameworks/base/core/java/android/content/ContextImpl.java`、`frameworks/base/core/java/android/app/LoadedApk.java` | android14-release |
| JobScheduler 超时/ANR | JobScheduler APEX：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/JobServiceContext.java` | android14-release |
| 退出原因 | `frameworks/base/core/java/android/app/ApplicationExitInfo.java` | android14-release |

**定制/排障影响**：

- 车机系统 App 大量用动态广播；升级 targetSdk 34 后必须补 `RECEIVER_NOT_EXPORTED`，否则开机就崩。
- JobScheduler ANR 会出现在 `/data/anr` 与 `ApplicationExitInfo`，不要只查 `ActivityManager` 的 Service ANR。

### 2.4 知识点四：Android 15 的 FGS 超时与 BAL/SAW 限制

**变成什么样**：

- `targetSdk >= 35` 时，`dataSync` 与 `mediaProcessing` 两类 FGS 在后台有 **6 小时 / 24 小时** 的累计运行配额（两类分别计算）。配额耗尽后，系统调用新的 `Service.onTimeout(int, int)`；服务必须在几秒内 `stopSelf()`，否则抛 `RemoteServiceException`（"did not stop within its timeout"）。
- `shortService` 仍是约 3 分钟；超时会走 ANR 路径。
- BAL（后台启动 Activity）：Android 15 对 `targetSdk >= 35` 进一步收紧——`PendingIntent` 创建者默认不再继承 BAL 权限；不可见窗口（包括部分 `SYSTEM_ALERT_WINDOW` 覆盖窗）不再算作 BAL 豁免。
- `SYSTEM_ALERT_WINDOW` + 后台启动 FGS：只有当前有可见 overlay 窗口等少数豁免，否则 `startForegroundService()` 抛 `ForegroundServiceStartNotAllowedException`。

**为什么**：Android 15 把「后台长时间跑」与「后台拉起界面」继续收口，鼓励 WorkManager / user-initiated data transfer job；代价是车机长时间 DVR/上传类服务必须重新设计配额与前台交互。

**源码位置（新版）**：

| 内容 | 路径 | 版本 |
|---|---|---|
| FGS 超时/`onTimeout` | `frameworks/base/core/java/android/app/Service.java`、`frameworks/base/services/core/java/com/android/server/am/ActiveServices.java` | android15-release |
| FGS 配额 | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerConstants.java` | android15-release |
| BAL/SAW | `frameworks/base/services/core/java/com/android/server/wm/ActivityStarter.java`、`.../wm/BackgroundActivityStartController.java` | android15-release |

**定制/排障影响**：

- 车机长时间录像/上传如果还用 `dataSync`，要改成 `mediaProcessing` 或 user-initiated job，或申请厂商特权白名单；先看 `dumpsys activity services` 的 `fgsTimeout` 与 `logcat` 的 `ForegroundServiceStartNotAllowedException`。
- BAL 问题看 `dumpsys activity activities` 的 `mBackgroundLaunch` 相关字段与 `ActivityTaskManager` 日志；不要只查 `WindowManager`。

### 2.5 知识点五：Android 15 的私有空间与多用户

**变成什么样**：

- Android 15 新增私有空间（Private Space），用户类型为 `android.os.usertype.profile.PRIVATE`，开发接口 `UserManager.USER_TYPE_PROFILE_PRIVATE`。
- 私有空间锁定时对应 profile user 被 **stopped**（无后台、无通知、无最近任务）；解锁后 started。
- 每台设备只允许一个私有空间，且只能挂在 main user 下；可与工作资料、克隆资料共存。
- 管理侧可通过 `DISALLOW_ADD_PRIVATE_PROFILE` 禁用。

**为什么**：把「隐私隔离」做成多用户 profile，而不是新的一套沙箱；复用 UserManager/AMS 的 user 生命周期。代价是厂商多用户定制要处理新的 user type、锁定时停止、Launcher 入口隐藏。

**源码位置（新版）**：

| 内容 | 路径 | 版本 |
|---|---|---|
| user type 常量 | `frameworks/base/core/java/android/os/UserManager.java` | android15-release |
| 用户生命周期 | `frameworks/base/services/core/java/com/android/server/pm/UserManagerService.java`、`frameworks/base/services/core/java/com/android/server/am/UserController.java` | android15-release |
| 私有空间策略 | `frameworks/base/services/core/java/com/android/server/pm/UserSystemPackageInstaller.java`、`frameworks/base/core/res/res/values/config.xml` | android15-release |

**定制/排障影响**：

- `dumpsys activity users` / `dumpsys user` 会多出 private profile；排障先确认 user 是否 stopped。
- 厂商的「应用双开/隐私空间」如果与 AOSP private space 冲突，需要决定复用还是禁用。

### 2.6 知识点六：Android 15/16 的冻结与 Binder freezer

**变成什么样**：

- 缓存进程冻结继续使用 cgroup v2 freezer；AMS 在广播队列里跟踪进程 `freezable` 状态，冻结进程的广播会被延迟/暂停，解冻后重算 `runnableAt`。
- 对冻结进程的 **同步 Binder 调用会导致远端进程被杀**；oneway/async 调用会被缓冲，可能溢出或产生旧事件。Android 15 提供 `IBinder.addFrozenStateChangeCallback` 与 `RemoteCallbackList` 的 frozen-callee 策略（DROP / ENQUEUE_MOST_RECENT / ENQUEUE_ALL）。
- Android 16 继续强化 Job 与 FGS 的配额联动（见 2.7），冻结/解冻证据仍是 `dumpsys activity` 的 "Apps frozen" 与 `logcat` 的 `freezing|froze`。

**为什么**：冻结能省电，但会让「依赖 Binder 回调」的服务出现「调用方以为成功、被调用方已被冻结/杀死」的假象。代价是系统服务必须显式处理 frozen callee。

**源码位置（新版）**：

| 内容 | 路径 | 版本 |
|---|---|---|
| 冻结器 | `frameworks/base/services/core/java/com/android/server/am/CachedAppOptimizer.java` | android14-release / android15-release |
| Binder frozen 回调 | `frameworks/base/core/java/android/os/IBinder.java`、`frameworks/native/libs/binder/Binder.cpp` | android15-release |
| 广播 freezable | `frameworks/base/services/core/java/com/android/server/am/BroadcastProcessQueue.java` | android14-release / android15-release |

**定制/排障影响**：

- 车机常驻服务不要假设「Binder 回调一定到」；对可冻结进程用 oneway + 状态查询，或注册 frozen 回调。
- 排障看 `dumpsys activity | grep -i frozen`、`logcat -b all | grep -E "freez|froze"`。

### 2.7 知识点七：Android 16 的 Job 配额与有序广播优先级

**变成什么样**：

- Android 16（all apps）调整 JobScheduler 运行时配额：
  - 按 App standby bucket 计入配额，active bucket 也有上限（以前 active 基本不限制）。
  - App 在 top 时启动、之后转不可见的 Job，继续受运行时配额约束。
  - 与前台服务并发运行的 Job，也不再无限额。
  - `JobInfo#setImportantWhileForeground` 变成 no-op；新增 `STOP_REASON_TIMEOUT_ABANDONED` 与 `JobScheduler#getPendingJobReasonsHistory`。
- 有序广播优先级不再全局生效：manifest/`IntentFilter#setPriority` 的优先级只在**同一 App 进程内**生效，跨进程顺序不再保证；优先级被夹在 `(SYSTEM_LOW_PRIORITY+1, SYSTEM_HIGH_PRIORITY-1)`，只有系统组件能设边界值。
- 新增 `ApplicationStartInfo`、`ProfilingManager` ANR 触发等调试/可观测能力。

**为什么**：Android 16 把「Job 配额」从「按 App 总量」细化到「按 standby/可见性/FGS 并发」，防止用 FGS 给 Job 开后门；有序广播优先级的全局化会被滥用做跨进程排序，收口到进程内。代价是「靠广播优先级做跨 App 顺序」的定制方案要改用显式 Binder/Job 协调。

**源码位置（新版）**：

| 内容 | 路径 | 版本 |
|---|---|---|
| Job 配额/停止原因 | JobScheduler APEX：`frameworks/base/apex/jobscheduler/service/java/com/android/server/job/` | android16-release |
| 有序广播优先级 | `frameworks/base/services/core/java/com/android/server/am/BroadcastQueueImpl.java`（或该分支实际队列实现） | android16-release |
| 启动信息 | `frameworks/base/core/java/android/app/ApplicationStartInfo.java` | android16-release |

> 注意：Android 16 的广播队列实现文件名在社区资料中存在 `BroadcastQueueImpl` / `BroadcastQueueModernImpl` 两种说法；请以 `android16-release` 分支实际文件为准。

### 2.8 一张表看懂 14/15/16 的 AMS 变化

| 能力 | Android 13（本基线） | Android 14 | Android 15 | Android 16 |
|---|---|---|---|---|
| FGS 类型 | 可选/宽松 | targetSdk 34 强制类型+权限 | 增加 dataSync/mediaProcessing 6h 配额 | 与 Job 配额联动 |
| 广播队列 | 4 条传统队列 | 默认 modern queue，按进程队列 | 继续 modern，freezable 联动 | 有序优先级不再全局 |
| 动态接收器 | 不强制 export flag | targetSdk 34 强制 flag | 延续 | 延续 |
| BAL | 较宽 | 继续收紧 | SAW/PendingIntent 收紧 | 延续 |
| 冻结 | cgroup v2 freezer | 广播队列跟踪 freezable | Binder frozen 回调 | 与 Job 配额联动 |
| 多用户 | 标准 profile | 延续 | 私有空间 private profile | 延续 |
| Job/ANR | Job 回调无显式 ANR | targetSdk 34 Job ANR 上报 | FGS onTimeout | 配额/停止原因增强 |

---

## 3. 执行流程（版本迁移与影响定位）

```mermaid
sequenceDiagram
    participant DEV as 设备
    participant APP as App
    participant AMS as AMS
    participant JOB as JobScheduler
    participant USER as UserManager
    DEV->>APP: ro.build.version.sdk
    APP->>APP: targetSdkVersion
    APP->>AMS: startForegroundService 带 type
    AMS->>AMS: 校验 type 与 while-in-use
    AMS-->>APP: 允许或 SecurityException
    APP->>JOB: 调度 Job
    JOB->>JOB: 按 standby/top/FGS 计配额
    JOB-->>APP: onStartJob 或停止原因
    APP->>USER: 查询 private profile
    USER-->>APP: stopped/started
```

**迁移排查顺序**：

1. 读 `ro.build.version.sdk` 与 App `targetSdkVersion`；
2. 对照「all apps」与「targetSdk」两类行为变更；
3. 用 `dumpsys activity services/broadcasts/processes` 看新结构；
4. 用 `logcat` 搜新异常（`SecurityException`、`ForegroundServiceStartNotAllowedException`、`RemoteServiceException`）；
5. 最后才怀疑厂商定制。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 14 的 FGS 类型强制是什么？为什么？
**常考厂商**：小米 / OPPO / 比亚迪
**考点**：FGS 类型与权限
**答案**：
- `targetSdk >= 34` 必须声明 `foregroundServiceType` 并申请类型权限；否则 `startForeground()` 抛异常。
- while-in-use 权限（相机/位置/麦克风）要求 App 可见时启动。
- 源码入口在 `ActiveServices` 的 FGS 校验；新版路径 `frameworks/base/services/core/java/com/android/server/am/ActiveServices.java`。

### Q2. Android 14 广播队列改了什么？
**常考厂商**：字节 / 美团
**考点**：BroadcastQueueModernImpl
**答案**：
- 4 条传统队列收敛为一条 `BroadcastQueueModernImpl`，内部按目标进程建 `BroadcastProcessQueue`，分 urgent/pending/offload 三个子队列。
- 冷启动一次只允许一个，暖启动先临时解冻。
- `dumpsys activity broadcasts` 结构与调参项变化；厂商白名单要改新实现。

### Q3. 动态注册广播为什么在 Android 14 崩了？
**常考厂商**：腾讯 / 阿里
**考点**：RECEIVER_EXPORTED/NOT_EXPORTED
**答案**：
- `targetSdk >= 34` 的 `registerReceiver()` 必须显式指定导出标志，否则 `SecurityException`。
- 只给系统/同 App 用的接收器写 `RECEIVER_NOT_EXPORTED`。
- 这是 all apps 之外的 targetSdk 行为变更，升级 targetSdk 时必须改。

### Q4. Android 15 的 FGS 超时怎么工作？
**常考厂商**：vivo / 荣耀
**考点**：dataSync/mediaProcessing 6h 配额
**答案**：
- `targetSdk >= 35` 的 `dataSync`/`mediaProcessing` 在后台有 6h/24h 配额，两类分开计算。
- 耗尽调用 `Service.onTimeout(int,int)`，几秒内不 `stopSelf()` 抛 `RemoteServiceException`。
- 测试可用 `adb shell am compat enable FGS_INTRODUCE_TIME_LIMITS <pkg>`。

### Q5. Android 15 的 BAL/SAW 限制是什么？
**常考厂商**：华为 / 车厂
**考点**：后台启动 Activity / 悬浮窗
**答案**：
- `PendingIntent` 创建者默认不继承 BAL 权限；不可见窗口不再算豁免。
- 持有 `SYSTEM_ALERT_WINDOW` 的 App 只有当前有可见 overlay 才能从后台起 FGS。
- 排查看 `BackgroundActivityStartController` 与 `ForegroundServiceStartNotAllowedException`。

### Q6. Android 15 私有空间是什么？
**常考厂商**：小米 / OPPO
**考点**：多用户 profile
**答案**：
- 新 user type `android.os.usertype.profile.PRIVATE`，接口 `UserManager.USER_TYPE_PROFILE_PRIVATE`。
- 锁定时 profile user 被 stopped；每设备一个，只能挂 main user。
- 复用 UserManager/AMS 生命周期，不是新沙箱。

### Q7. 冻结进程为什么会让 Binder 调用失败？
**常考厂商**：字节 / 车厂
**考点**：cgroup freezer / Binder frozen
**答案**：
- 同步 Binder 调用到冻结进程会触发系统杀远端；oneway 会缓冲，可能溢出/旧事件。
- Android 15 提供 `IBinder.addFrozenStateChangeCallback` 与 `RemoteCallbackList` frozen 策略。
- 排查看 `dumpsys activity | grep frozen` 与 `logcat` 的 `freezing|froze`。

### Q8. Android 16 的 Job 配额改了什么？
**常考厂商**：美团 / 快手
**考点**：JobScheduler quota
**答案**：
- 按 standby bucket 计配额，active 也有上限；top 启动后转不可见、与 FGS 并发的 Job 都受配额。
- `setImportantWhileForeground` 变成 no-op；新增 `getPendingJobReasonsHistory` 与 `STOP_REASON_TIMEOUT_ABANDONED`。
- 用 WorkManager 时看 `WorkInfo.getStopReason()`。

### Q9. Android 16 为什么「有序广播优先级」不可靠了？
**常考厂商**：阿里 / 腾讯
**考点**：ordered broadcast priority
**答案**：
- 优先级只在同一 App 进程内生效，跨进程顺序不保证；边界值只允许系统组件设置。
- 依赖跨 App 广播顺序的方案要改成显式 Binder/Job/统一协调服务。
- 排查看 `dumpsys activity broadcasts` 与 `BroadcastQueueImpl`。

### Q10. 怎么自己读 Android 14/15/16 的 AMS 源码？
**常考厂商**：通用
**考点**：AOSP 源码定位
**答案**：
- 用 `android.googlesource.com/platform/frameworks/base` 的 `android14-release`/`android15-release`/`android16-release` 分支，或 `android-14.0.0_r*` tag。
- 按路径找：`services/core/java/com/android/server/am/`（ActivityManagerService、BroadcastQueue*、OomAdjuster、CachedAppOptimizer、ActiveServices、AnrHelper）。
- 新版不要套 13 的行号；用方法名/类名定位，再结合 `dumpsys` 与 `logcat`。

---

## 5. 新手阅读指引

### 第 1 步：先确认版本
- **读什么**：`getprop ro.build.version.sdk`、`getprop ro.build.version.release`、App `targetSdkVersion`。
- **为什么读**：all apps 与 targetSdk 两类变更影响完全不同。
- **答案要点**：14=34，15=35，16=36；targetSdk 决定是否触发强制行为。

### 第 2 步：读官方行为变更
- **读什么**：`developer.android.com/about/versions/14/behavior-changes-all`、`behavior-changes-14`；15/16 同理。
- **为什么读**：这是「变成什么样」的权威来源，比二手文章可靠。
- **答案要点**：FGS、BAL、广播、Job、多用户、ANR 是 AMS 相关的高频条目。

### 第 3 步：读 AOSP 新版源码
- **读什么**：`android14-release`/`android15-release`/`android16-release` 的 `services/core/java/com/android/server/am/`。
- **为什么读**：确认实现是否真的改了、改成什么。
- **答案要点**：先看文件是否存在（`BroadcastQueueModernImpl` vs `BroadcastQueueImpl`），再看类/方法，不要套行号。

### 第 4 步：用命令验证
```bash
adb shell getprop ro.build.version.sdk
adb shell dumpsys activity services | grep -i foreground
adb shell dumpsys activity broadcasts | head -80
adb shell dumpsys activity | grep -i frozen
adb logcat -b all | grep -E "ForegroundService|SecurityException|RemoteServiceException|freezing|froze"
```

---

## 6. 边界说明

**深入分析**：
- Android 14/15/16 与 AMS 直接相关的行为变更、广播队列重构、FGS、BAL、冻结、多用户、Job 配额。

**简要说明**：
- 厂商私有 AMS 扩展（MTK/高通/车厂）不在公开 AOSP 中，本文只给「在新版本哪里找」的方法，不猜测实现。
- 新版行号一律不写；不同 tag、不同厂商分支会有偏移。
- 性能数字不给，避免把某台设备的实测值当成通用结论。

**明确不做**：
- 不把 Android 13 的实测行号套到 14/15/16。
- 不声称所有厂商都实现了 AOSP 行为变更；以设备 `dumpsys`/`logcat` 为准。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    AMS["AMS 与 ATMS"]
    AMS --> PKMS["PKMS: 包/权限/用户"]
    AMS --> USER["UserManager: 多用户/私有空间"]
    AMS --> JOB["JobScheduler: 配额/ANR"]
    AMS --> BQ["BroadcastQueue: 现代队列"]
    AMS --> FREEZE["CachedAppOptimizer: 冻结"]
    AMS --> WM["WMS: BAL/窗口可见性"]
    AMS --> SF["SF/HWC: 首帧"]
```

| 关联模块 | 交互点 | 新版关键路径 | 处理业务 |
|---|---|---|---|
| PKMS | 包/权限/用户状态 | `services/core/java/com/android/server/pm/` | 安装、权限、user 状态 |
| UserManager | 多用户/私有空间 | `services/core/java/com/android/server/pm/UserManagerService.java` | user 生命周期 |
| JobScheduler | Job 配额/ANR | `apex/jobscheduler/service/java/com/android/server/job/` | 后台任务调度 |
| WMS | BAL/窗口可见性 | `services/core/java/com/android/server/wm/` | 窗口与 Activity 启动 |
| CachedAppOptimizer | 冻结/解冻 | `services/core/java/com/android/server/am/CachedAppOptimizer.java` | 缓存进程省电 |
| SF/HWC | 首帧/显示 | `frameworks/native/services/surfaceflinger/` | 上屏 |

**逐模块业务说明**：
- **PKMS/UserManager**：AMS 只编排 user 生命周期与组件运行态，包与权限归 PKMS，user 类型与 profile 归 UserManager；私有空间是 UserManager 新增 type，不是 AMS 新子系统。
- **JobScheduler**：Job 配额与 ANR 由 JobScheduler APEX 自己管，AMS 只提供 `appNotResponding` 与进程状态；不要把 Job ANR 当成 Service ANR 查。
- **WMS**：BAL 的「可见窗口」判定在 WMS/ATMS，AMS 只做最终调度；排障要同时看 `dumpsys activity` 与 `dumpsys window`。
- **CachedAppOptimizer**：冻结由 AMS 触发，Binder/广播是「冻结后的副作用」；不要把「Binder 超时」直接归因到 AMS。
- **SF/HWC**：AMS 负责启动 Home，首帧由 SF/HWC 完成；开机优化要跨 AMS 与 SF 看。

---

## 8. 教学专家补充

### 8.1 高置信 vs 需复核

| 结论 | 置信度 | 复核方式 |
|---|---|---|
| Android 14 FGS 类型强制 | 高 | 官方 behavior-changes-14 |
| Android 14 modern broadcast queue | 高 | AOSP `BroadcastQueueModernImpl` + commit |
| Android 14 动态接收器 export flag | 高 | 官方 behavior-changes-14 |
| Android 15 FGS 6h 配额 + `onTimeout(int,int)` | 高 | 官方 FGS timeout 文档 |
| Android 15 BAL/SAW 收紧 | 高 | 官方 behavior-changes-15 |
| Android 15 私有空间 | 高 | source.android.com private-space |
| Android 16 Job 配额/有序广播优先级 | 高 | 官方 behavior-changes-all 16 |
| Android 16 广播队列文件名 | 中 | `android16-release` 实际文件 |
| 厂商私有 AMS 扩展 | 低 | 以厂商源码为准 |

### 8.2 易错点

1. **把 all apps 变更当成 targetSdk 变更**：缓存广播排队、Android 16 Job 配额/有序广播优先级是 all apps；FGS 类型、动态接收器 flag 是 targetSdk。
2. **用 Android 13 行号读 Android 14**：广播队列重构后行号/文件都变了，必须按 tag 重新定位。
3. **把 Job ANR 当 Service ANR**：Android 14 起 JobScheduler 回调超时会显式 ANR，证据在 JobScheduler APEX 与 `ApplicationExitInfo`。
4. **忽略私有空间的 user 状态**：private profile 锁定时 user 是 stopped，不是「App 被杀了」。
5. **Binder 冻结误判**：同步调用到冻结进程会被杀，不是 Binder 驱动坏了。

### 8.3 调试入口

```bash
adb shell getprop ro.build.version.sdk
adb shell dumpsys activity services | grep -i -A3 foreground
adb shell dumpsys activity broadcasts | head -100
adb shell dumpsys activity | grep -i -A3 frozen
adb shell dumpsys user
adb logcat -b all | grep -E "ForegroundService|SecurityException|RemoteServiceException|freez|froze|JobScheduler"
```

### 8.4 版本差异速记

- **14**：FGS 类型、现代广播队列、动态接收器 flag、Job ANR。
- **15**：FGS 6h 配额/`onTimeout`、BAL/SAW、私有空间、Binder frozen 回调。
- **16**：Job 配额细化、有序广播优先级进程内、启动信息/Profiling 增强。

### 8.5 新版源码位置索引

| 主题 | 路径 | 分支 |
|---|---|---|
| AMS 主类 | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` | android14/15/16-release |
| 现代广播队列 | `.../am/BroadcastQueueModernImpl.java`、`BroadcastProcessQueue.java` | android14/15-release |
| 广播队列（新分支） | `.../am/BroadcastQueueImpl.java` | android16-release（以实际文件为准） |
| FGS/Service | `.../am/ActiveServices.java`、`frameworks/base/core/java/android/app/Service.java` | android14/15-release |
| 冻结 | `.../am/CachedAppOptimizer.java` | android14/15-release |
| OOM/进程 | `.../am/OomAdjuster.java`、`ProcessList.java` | android14/15/16-release |
| 多用户 | `.../am/UserController.java`、`.../pm/UserManagerService.java` | android14/15/16-release |
| JobScheduler | `frameworks/base/apex/jobscheduler/service/java/com/android/server/job/` | android14/15/16-release |
| 退出信息 | `frameworks/base/core/java/android/app/ApplicationExitInfo.java` | android14/15/16-release |

### 8.6 参考来源

- Android 14 行为变更：`https://developer.android.com/about/versions/14/behavior-changes-14`、`.../behavior-changes-all`
- Android 15 行为变更：`https://developer.android.com/about/versions/15/behavior-changes-15`
- Android 15 FGS 超时：`https://developer.android.com/develop/background-work/services/fgs/timeout`
- Android 16 行为变更：`https://developer.android.com/about/versions/16/behavior-changes-all`
- Android 15 私有空间：`https://source.android.com/docs/security/features/private-space`
- AOSP 源码：`https://android.googlesource.com/platform/frameworks/base/+/refs/heads/android14-release/`
- 冻结器：`https://source.android.com/docs/core/perf/cached-apps-freezer`
- Binder frozen：`https://source.android.com/docs/core/architecture/ipc/binder-freezer`

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 本节把「知道有 Android 14/15/16」推进到「能按版本 tag 与行为变更判断定制和排障影响」：先用 ZPD 定位缺口，再用费曼三轮逐层压实；每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
| --- | --- | --- | --- |
| 已会区（独立完成） | 知道有 Android 14 / 15 / 16，知道有 targetSdk 与行为变更的概念 | 不看本文能说出「为什么同一个限制有的 App 中招、有的不中」 | 答不出先回 1.2 第 1 条 |
| 最近发展区（借力可学会） | Android 14 的 FGS 类型强制、`BroadcastQueueModernImpl` 按进程队列、动态接收器导出标志、JobScheduler ANR；Android 15 的 `Service.onTimeout(int,int)` 与 dataSync/mediaProcessing 配额、BAL/SAW 收紧、私有空间、Binder frozen 回调；Android 16 的 Job 配额细化、有序广播优先级进程内、`ApplicationStartInfo` | 能按「设备 API + App targetSdk + AOSP 重构 + 厂商」四条线，对照本文 2.8 的汇总表说出某条能力属于哪一版 | 先读 1.3、1.4 与 2.8 表 → 再按 2.1-2.7 逐个知识点对照 → 合上复述 |
| 超出当前区（暂不要求） | 各 tag 的具体行号与实现细节、厂商私有 AMS 扩展（MTK/高通/车厂） | 知道「新版只信路径与 tag，不信行号」即可 | 读第 6 章；8.1 的复核方式与 8.5 的源码位置索引 |

**先行组织者（读前 30 秒）**：把版本差异想成「规则每年换一版」——先看设备支持到第几版（`adb shell getprop ro.build.version.sdk`），再看 App 的 `targetSdkVersion` 决定新规则是否对它强制；新版本还会把底层实现（广播队列、冻结）整个重做，所以排障用的 dumpsys 与日志关键字也要跟着换。

**本专题 3 个「命令 / 版本锚点」（无统一源码行号，记住这 3 处，主线就散不了）**：
1. 版本口径：`getprop ro.build.version.sdk` 得 33 / 34 / 35 / 36 分别对应 Android 13 / 14 / 15 / 16（1.4 表、第 5 章第 1 步）。
2. Android 14 广播队列：路径 `frameworks/base/services/core/java/com/android/server/am/BroadcastQueueModernImpl.java` 与 `BroadcastProcessQueue.java`（`android14-release` / `android15-release`），`mBroadcastQueues` 收敛为一条，内部按进程分 `mPendingUrgent` / `mPending` / `mPendingOffload`（2.2）。
3. Android 15 FGS 超时：`Service.onTimeout(int,int)` 与 `dataSync` / `mediaProcessing` 的 6h / 24h 配额（2.4），排障看 `dumpsys activity services` 的 `fgsTimeout`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借「设备版本 + targetSdk」两条线起步）**：不用 compat change、AOSP 重构这些词，把「为什么换个系统版本，App 的行为和排障方法都要跟着变」讲明白。

**我的 30 秒人话版**：
> 新版本不是只加功能：有些新规矩看设备升没升级，所有人都得遵守；有些还要看 App 自己声明「我兼容到第几版」才生效。还有些底层实现被整个重写（比如广播从四条全局队列变成按进程排队），所以老版本记的日志关键字和 dumpsys 输出到新版本要对一下。判断影响，先看设备 API 和 App 的 targetSdk，再按官方行为变更逐条对照。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
| --- | --- | --- |
| 怎么知道设备是哪个版本 | `adb shell getprop ro.build.version.sdk` 与 `getprop ro.build.version.release`（第 5 章第 1 步、8.3） | 14=34、15=35、16=36；版本号与 API 以官方页面和 `getprop` 为准（1.4 注） |
| 为什么同一个限制有的 App 中招有的不中 | 1.2 第 1 条：行为变更按 `targetSdk` 分层；缓存广播排队、Android 16 Job 配额/有序广播优先级是 all apps，FGS 类型、动态接收器 flag 是 targetSdk（8.2 第 1 条） | 先分 all apps 还是 targetSdk，再谈影响 |
| Android 14 广播队列怎么变了 | 2.2：4 条传统队列收敛为 `BroadcastQueueModernImpl`，内部按目标进程建 `BroadcastProcessQueue`，分 urgent / pending / offload 三个子队列；冷启动一次一个 `mRunningColdStart`；无序/动态可 `assumeDelivered`；按 `runnableAt` 调度 | `dumpsys activity broadcasts` 要看进程队列与 `runnableAt`，不再只看 4 条队列 |
| Android 15 的 6 小时配额是什么 | 2.4：`targetSdk >= 35` 的 `dataSync` 与 `mediaProcessing` 在后台各有 6h / 24h 累计配额，耗尽调 `Service.onTimeout(int,int)`，几秒内不 `stopSelf()` 抛 `RemoteServiceException`（"did not stop within its timeout"）；`shortService` 约 3 分钟 | 两类分别计算，超时走 ANR 路径之外的新证据点 |
| Android 16 有序广播优先级怎么变 | 2.7：`IntentFilter#setPriority` 只在同一 App 进程内生效，跨进程顺序不再保证；优先级被夹在 `SYSTEM_LOW_PRIORITY+1` 与 `SYSTEM_HIGH_PRIORITY-1` 之间，只有系统组件能设边界值 | 靠广播优先级做跨 App 排序的方案要改用显式 Binder / Job 协调 |

**本轮过关标准**：合上文档，能说出设备 API 版本怎么看、all apps 与 targetSdk 各举两例、Android 14 广播队列与 Android 15 FGS 超时的最大变化。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 6 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么本文对新版本只给路径与 tag、不给行号？
   - **答**：第 2 章开头明确「本基线引用是 Android 13 实测，新版只给路径/tag，避免把 13 的行号套到 14/15/16」；第 6 章也写明「新版行号一律不写，不同 tag、不同厂商分支会有偏移」。
   - **源码证据**：第 2 章导语、第 6 章边界说明；8.1 的「用 Android 13 行号读 Android 14」列为易错点。
2. **追问**：动态注册广播在 Android 14 为什么会崩？
   - **答**：`targetSdk >= 34` 时 `registerReceiver()` 必须显式传 `RECEIVER_EXPORTED` 或 `RECEIVER_NOT_EXPORTED`，否则抛 `SecurityException`；只给系统或同 App 用的接收器写 `RECEIVER_NOT_EXPORTED`。源码位置在 `ContextImpl.java` 与 `LoadedApk.java`（`android14-release`）。
   - **源码证据**：2.3 的变成什么样与源码位置表；Q3；第 5 章第 4 步的 `logcat` 关键字 `SecurityException`。
3. **追问**：Android 15 的 BAL / SAW 收紧具体收紧在哪？
   - **答**：`PendingIntent` 创建者默认不再继承 BAL 权限；不可见窗口（包括部分 `SYSTEM_ALERT_WINDOW` 覆盖窗）不再算 BAL 豁免；持有 `SYSTEM_ALERT_WINDOW` 的 App 只有当前有可见 overlay 才能从后台起 FGS，否则 `startForegroundService()` 抛 `ForegroundServiceStartNotAllowedException`。排查看 `BackgroundActivityStartController` 与 `dumpsys activity activities` 的 `mBackgroundLaunch` 相关字段。
   - **源码证据**：2.4 的变成什么样与排障影响；Q5。
4. **追问**：Android 15 的私有空间和普通 profile 有什么区别？
   - **答**：新 user type `android.os.usertype.profile.PRIVATE`，接口 `UserManager.USER_TYPE_PROFILE_PRIVATE`；锁定时 profile user 被 stopped（无后台、无通知、无最近任务），解锁后 started；每台设备只允许一个、只能挂 main user，可与工作资料共存，可用 `DISALLOW_ADD_PRIVATE_PROFILE` 禁用。排查时 `dumpsys user` 会多出 private profile，先确认 user 是否 stopped。
   - **源码证据**：2.5；Q6；8.2 第 4 条「忽略私有空间的 user 状态」。
5. **追问**：冻结进程为什么会让 Binder 调用失败？Android 15 提供了什么新手段？
   - **答**：同步 Binder 调用到冻结进程会触发系统杀远端进程；oneway / async 调用会被缓冲，可能溢出或产生旧事件。Android 15 提供 `IBinder.addFrozenStateChangeCallback` 与 `RemoteCallbackList` 的 frozen-callee 策略（DROP / ENQUEUE_MOST_RECENT / ENQUEUE_ALL）。排查看 `dumpsys activity` 的 "Apps frozen" 与 `logcat` 的 `freezing|froze`。
   - **源码证据**：2.6；Q7；8.3 的 `adb shell dumpsys activity` 过滤 `frozen`。
6. **追问**：Android 16 的 Job 配额改了什么？怎么查停止原因？
   - **答**：按 App standby bucket 计配额，active bucket 也有上限；top 时启动、之后转不可见的 Job 继续受配额约束；与 FGS 并发运行的 Job 不再无限额；`JobInfo#setImportantWhileForeground` 变 no-op；新增 `STOP_REASON_TIMEOUT_ABANDONED` 与 `JobScheduler#getPendingJobReasonsHistory`。证据在 JobScheduler APEX（`android16-release`）。
   - **源码证据**：2.7；2.8 表；8.3 的 `logcat` 过滤 `JobScheduler`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「Android 14 的缓存广播排队是 targetSdk 变更」→ 错，它是 all apps 生效；FGS 类型、动态接收器 flag 才是 targetSdk 变更（8.2 第 1 条）。
- **反例 2**：「拿 Android 13 的行号去读 Android 14 的 `BroadcastQueue`」→ 错，广播队列重构后行号与文件都变了，必须按 tag 重新定位（8.2 第 2 条）。
- **反例 3**：「JobScheduler 超时也是 Service ANR，查 `ActiveServices` 就行」→ 错，Android 14 起 JobScheduler 回调超时会显式 ANR（约 8s 的 `onStartJob` / `onStopJob`），证据在 JobScheduler APEX 与 `ApplicationExitInfo`（2.3、8.2 第 3 条）。
- **反例 4**：「私有空间锁定后 App 被杀了」→ 错，是 private profile 的 user 处于 stopped，不是进程崩溃（8.2 第 4 条）。
- **反例 5**：「同步调用冻结进程失败是 Binder 驱动坏了」→ 是同步事务到冻结进程会被杀（2.6、8.2 第 5 条）。
- **反例 6**：「Android 16 的广播队列文件一定叫 `BroadcastQueueModernImpl.java`」→ 社区资料有 `BroadcastQueueImpl` / `BroadcastQueueModernImpl` 两种说法，应以 `android16-release` 实际文件为准（2.2、2.7 的注意）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 分不清 all apps 与 targetSdk 两类变更 → 回看 1.2 第 1 条与 8.2 第 1 条。
2. 说不出 14 / 15 / 16 各一条代表性变化及其源码路径 → 回看 2.8 汇总表与 8.4 速记。
3. 说不出 `BroadcastQueueModernImpl` 与 `BroadcastProcessQueue` 的分工、或把 Job ANR 当 Service ANR → 回看 2.2、2.3。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 AMS 版本演进，并能把「设备 API + targetSdk + AOSP 重构 + 厂商定制」迁移到任意一次系统升级评估。

**三句话压缩版**：
1. **是什么**：AMS 每代都通过行为变更（all apps / targetSdk）、AOSP 重构（广播队列、冻结）与厂商定制改变边界；本文对照 14 / 15 / 16 的「变成什么样、为什么、源码在哪」。
2. **怎么走**：先确认设备 API 与 App targetSdk（`getprop ro.build.version.sdk`、`targetSdkVersion`）→ 按「行为变更 + AOSP 重构 + 厂商定制」三条线对照（1.3 图）→ 新版只信路径与 tag（`android14-release` / `android15-release` / `android16-release`），并用 `dumpsys activity services` / `broadcasts`、`dumpsys user`、`logcat -b all` 验证（第 5 章第 4 步、8.3）。
3. **为什么/边界**：all apps 与 targetSdk 影响范围不同；AOSP 重构会改 dumpsys 与日志关键字；定制项目不看 targetSdk 容易「本地好的、量产炸」；厂商私有扩展不在公开 AOSP，不猜测实现（第 6 章）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 先画一条版本轴：API 33（本基线）/ 34 / 35 / 36，对应 `android13-release` 到 `android16-release`；在 34 下标「FGS 类型、现代广播队列、动态接收器 flag、Job ANR」，35 下标「FGS 6h 配额 / `onTimeout`、BAL / SAW、私有空间、Binder frozen 回调」，36 下标「Job 配额、有序广播优先级、`ApplicationStartInfo`」；上方画两个圈「all apps」与「targetSdk」，用箭头指向轴上的条目；左下写验证命令 `dumpsys activity services` / `broadcasts` / `dumpsys user`。

**迁移题（换场景仍用同一框架）**：
- 问题：项目从 Android 13 基线升级到 Android 15，怎么评估 AMS 相关改动工作量？
- 参考思路：先 `getprop ro.build.version.sdk` 确认设备为 35；按 2.8 表中的 FGS、广播队列、动态接收器、BAL、冻结、多用户、Job / ANR 逐项对照：FGS 类型（2.1）与 6h 配额（2.4）、`BroadcastQueueModernImpl` 与 `BroadcastProcessQueue`（2.2）、动态接收器 flag（2.3）、private profile user type（2.5）、`IBinder.addFrozenStateChangeCallback`（2.6）。厂商白名单若在 `BroadcastQueue` 里，Android 14 起要同时改 `BroadcastQueueModernImpl` 与 `BroadcastProcessQueue`（2.2 定制影响）。验证用 8.3 的命令，FGS 配额可用 `adb shell am compat enable FGS_INTRODUCE_TIME_LIMITS <pkg>`（Q4）。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档列出 14 / 15 / 16 各三个 AMS 相关变化与对应的分支 / tag。
2. 区分 all apps 与 targetSdk 各两项，并各举一个本文中的例子。
3. 给定「车机 DVR 长录像，升级到 targetSdk 35」，用 dataSync / mediaProcessing 配额、`Service.onTimeout(int,int)` 与 `RemoteServiceException` 给出方案与验证命令。

**回到原文补课路径**：
- 版本口径与阅读方法：回看 1.2-1.4。
- Android 14：回看 2.1-2.3 与 Q1-Q3。
- Android 15：回看 2.4-2.6 与 Q4-Q7。
- Android 16：回看 2.7。
- 汇总与索引：回看 2.8、8.1、8.4、8.5。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
