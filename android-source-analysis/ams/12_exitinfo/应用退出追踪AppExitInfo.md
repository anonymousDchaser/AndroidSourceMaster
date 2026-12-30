# 应用退出追踪 AppExitInfo（功能⑫）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / SDK 33 / TP1A
> 核心文件：
> - `frameworks/base/services/core/java/com/android/server/am/AppExitInfoTracker.java`
> - `frameworks/base/services/core/java/com/android/server/am/ProcessList.java`
> - `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`
> - `frameworks/base/core/java/android/app/ApplicationExitInfo.java`
> 所有行号均来自上述文件真实读取，未做任何猜测。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**AppExitInfo** 是 Android 11（API 30）引入、在 Android 13 上已趋于完善的机制：系统把「每个应用进程为何退出」结构化地记录下来，供应用自身（及开发者）通过 `ActivityManager.getHistoricalProcessExitReasons` 查询。它解决了「App 莫名其妙闪退，logcat 一刷而过找不到原因」的痛点。

### 1.2 为什么（Why）

1. **为什么由系统统一记录而非 App 上报**：崩溃/被杀时 App 进程可能已不可用（连自杀前的上报都来不及），只有系统侧（AMS/zygote/lmkd）能可靠感知（点 1）。
2. **为什么多数据源交叉校验**：单一来源可能误判——zygote 知道「是否正常退出」，lmkd 知道「低内存杀」，合并才能得出准确原因（点 2）。
3. **为什么异步解耦**：死亡事件处理涉及 zygote/lmkd 查询与落盘 IO，不能阻塞 AMS 主线程（点 3）。
4. **为什么要落盘持久化**：进程退出后若系统重启，内存记录会丢——写 proto 到 `procexitstore` 才能让「上次闪退原因」在下次启动后仍可查（点 4）。
5. **为什么保留上限**：无限记录会写爆存储，每包保留最近 N 条（默认 16）是平衡（点 5）。

### 1.3 怎么做（How）

一句话：**进程死亡 → AMS `noteProcessDiedLocked`/`noteAppKill` 入队 → 后台线程向 zygote/lmkd 交叉校验 → 合并退出原因 → 写内存 + 定时落盘 proto → 应用经 `getHistoricalProcessExitReasons` 查询**。细节见第 2 章（代码）、第 3 章（时序）、第 7 章（模块关系）。

### 1.4 关键设计点与源码证据

**关键设计点（来自真实代码）：**

1. **记录由系统统一产生，不依赖 App 自己上报。** 进程死亡时 AMS 经 `ProcessList.noteProcessDiedLocked`（行 5081）调 `scheduleNoteProcessDied`（行 5093）；AMS 主动杀进程调 `scheduleNoteAppKill`（行 295），与进程真实生命周期强绑定。

2. **多数据源交叉校验，得出最准确原因。** `handleNoteProcessDiedLocked`（行 370）还向 zygote、lmkd 两个外部源（`mAppExitInfoSourceZygote` / `mAppExitInfoSourceLmkd`，行 211/217）查询，把 `REASON_LOW_MEMORY` 或退出状态合并进记录（行 391-398）。

3. **异步解耦：独立 KillHandler 线程。** 死亡事件经 `MSG_PROC_DIED=4103`、`MSG_APP_KILL=4104`、`MSG_LMKD_PROC_KILLED=4101`、`MSG_CHILD_PROC_DIED=4102`（行 1608-1611）投递到后台线程（行 1607-1655），不阻塞 AMS 主线程。

4. **落盘持久化，重启后仍在。** 先写内存 `mData`（行 164），再经 `schedulePersistProcessExitInfo`（行 757，默认 30 分钟 行 104）序列化为 proto 存入 `procexitstore/procexitinfo`（行 121-124）；`onSystemReady`（行 272）时 `loadExistingProcessExitInfo`（行 651）回载。

5. **保留上限与多维度查询。** 每包保留最近 N 条（默认 16，`config_app_exit_info_history_list_size`，`config.xml` 行 4968）；`getExitInfo`（行 526）按包名/uid/pid 过滤，慢路径对所有包排序取最近（行 538-561）。

---

## 2. 核心代码剖析

### 2.0 先看一张图：退出原因从「发生」到「可查询」的完整链路

```mermaid
graph TD
    DIE["进程死亡 或 AMS 主动杀"]
    NOTE["noteProcessDiedLocked noteAppKill"]
    ZYG["zygote 退出状态"]
    LMKD["lmkd 低内存杀"]
    MERGE["handleNoteProcessDiedLocked 合并"]
    MEM["内存 mData 记录"]
    PERSIST["schedulePersistProcessExitInfo 落盘"]
    QUERY["getHistoricalProcessExitReasons 查询"]
    DIE --> NOTE
    NOTE -->|查询| ZYG
    NOTE -->|查询| LMKD
    ZYG --> MERGE
    LMKD --> MERGE
    MERGE -->|写内存| MEM
    MEM -->|定时 30 分钟| PERSIST
    MEM -->|按包名 uid 过滤| QUERY
    PERSIST -->|重启回载| MEM
```

**知识点评述（先理解再读码）**：第 2 章 2.1-2.x 沿「死亡/杀进程入口 → 多源交叉校验 → 合并原因 → 内存记录 → 落盘 → 查询」展开。**读代码时抓住两个要点**：一是「**多源交叉校验**」——zygote 与 lmkd 两个外部源提供补充信息（`REASON_LOW_MEMORY` 等），合并逻辑在 `handleNoteProcessDiedLocked`（2.x）；二是「**内存 + 落盘双份**」——内存 `mData` 供实时查询，proto 落盘保证重启后仍可查（2.x 的 `loadExistingProcessExitInfo` 回载）。

### 2.1 入口：进程死亡与主动杀进程

`源码根目录\frameworks\base\services\core\java\com\android\server\am\ProcessList.java`

```java
// 行 5081 起：noteProcessDiedLocked（进程真正死亡时）
void noteProcessDiedLocked(final ProcessRecord app) {
    mAppExitInfoTracker.scheduleNoteProcessDied(app);    // 行 5093：交 Tracker 记录
}
```

`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java`

```java
// 行 283 起：scheduleNoteProcessDied（未加载完不记录 行 288）
void scheduleNoteProcessDied(final ProcessRecord app) {
    if (app == null || app.info == null) return;
    if (!mAppExitInfoLoaded.get()) return;
    mKillHandler.obtainMessage(KillHandler.MSG_PROC_DIED,   // 行 291-292 发到后台线程
            obtainRawRecord(app, System.currentTimeMillis())).sendToTarget();
}

// 行 295 起：AMS 主动杀进程时记录原因（reason/subReason/description）
void scheduleNoteAppKill(final ProcessRecord app, final @Reason int reason,
        final @SubReason int subReason, final String msg) {
    if (!mAppExitInfoLoaded.get()) return;
    ApplicationExitInfo raw = obtainRawRecord(app, System.currentTimeMillis());
    raw.setReason(reason); raw.setSubReason(subReason); raw.setDescription(msg);
    mKillHandler.obtainMessage(KillHandler.MSG_APP_KILL, raw).sendToTarget();
}
```

### 2.2 死亡主流程：交叉校验原因

`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java`

```java
// 行 370 起：handleNoteProcessDiedLocked
void handleNoteProcessDiedLocked(final ApplicationExitInfo raw) {
    ApplicationExitInfo info = getExitInfoLocked(raw.getPackageName(), raw.getPid());  // 行 377-378
    // 行 381-384：向 zygote / lmkd 取外部信息
    Pair<Long, Object> zygote = mAppExitInfoSourceZygote.remove(raw.getPid(), raw.getRealUid());
    Pair<Long, Object> lmkd = mAppExitInfoSourceLmkd.remove(raw.getPid(), raw.getRealUid());
    if (info == null) info = addExitInfoLocked(raw);     // 行 388
    if (lmkd != null) {
        updateExistingExitInfoRecordLocked(info, null, REASON_LOW_MEMORY);  // 行 392-393 低内存杀
    } else if (zygote != null) {
        updateExistingExitInfoRecordLocked(info, (Integer) zygote.second, null);  // 行 395
    } else {
        scheduleLogToStatsdLocked(info, false);          // 行 397
    }
}
```

### 2.3 新增与合并记录的细节

`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java`

```java
// 行 425 起：addExitInfoLocked（首次出现该 pid 的死亡）
private ApplicationExitInfo addExitInfoLocked(ApplicationExitInfo raw) {
    if (!mAppExitInfoLoaded.get()) return null;          // 行 426
    final ApplicationExitInfo info = new ApplicationExitInfo(raw);
    // 行 434-442：isolated uid 映射回真实 uid，再按包名逐个登记
    for (int i = 0; i < packages.length; i++) {
        addExitInfoInnerLocked(packages[i], uid, info);
    }
    schedulePersistProcessExitInfo(false);               // 行 444：触发落盘
    return info;
}

// 行 452 起：updateExistingExitInfoRecordLocked（isFresh 行 455 防 pid 复用误判）
private void updateExistingExitInfoRecordLocked(ApplicationExitInfo info,
        Integer status, Integer reason) {
    if (info == null || !isFresh(info.getTimestamp())) return;
    if (status != null) {
        if (OsConstants.WIFEXITED(status)) {
            info.setReason(REASON_EXIT_SELF);            // 行 462：正常退出
            info.setStatus(WEXITSTATUS(status));
        } else if (OsConstants.WIFSIGNALED(status)) {
            if (info.getReason() == REASON_UNKNOWN)
                info.setReason(REASON_SIGNALED);         // 行 467：被信号杀死
            else if (info.getReason() == REASON_CRASH_NATIVE)
                info.setStatus(WTERMSIG(status));        // 行 470：native 崩溃
        }
    }
    if (reason != null) info.setReason(reason);          // 行 476：如 REASON_LOW_MEMORY
}
```

### 2.4 持久化与加载（proto 文件）

`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java`

```java
// 行 651 起：loadExistingProcessExitInfo（开机回载）
void loadExistingProcessExitInfo() {
    if (!mProcExitInfoFile.canRead()) { mAppExitInfoLoaded.set(true); return; }  // 行 652
    // 行 659-676：ProtoInputStream 读 AppsExitInfoProto；行 688 pruneAnrTraces
    mAppExitInfoLoaded.set(true);                   // 行 689：标记加载完成
}

// 行 721 起：persistProcessExitInfo（写盘，遍历 mData 写 proto 行 727-742）
void persistProcessExitInfo() {
    AtomicFile af = new AtomicFile(mProcExitInfoFile);  // 行 722
    af.finishWrite(out);
}

// 行 757 起：schedulePersistProcessExitInfo（IoThread 延迟 30 分钟或立即落盘 行 764-765）
void schedulePersistProcessExitInfo(boolean immediately) {
    IoThread.getHandler().postDelayed(mAppExitInfoPersistTask,
            immediately ? 0 : APP_EXIT_INFO_PERSIST_INTERVAL);
}
```

### 2.5 KillHandler 消息分发

`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java`

```java
// 行 1607 起：KillHandler，消息常量见行 1608-1612
final class KillHandler extends Handler {
    static final int MSG_LMKD_PROC_KILLED = 4101;   // 行 1608
    static final int MSG_CHILD_PROC_DIED = 4102;    // 行 1609
    static final int MSG_PROC_DIED = 4103;          // 行 1610：普通进程死亡
    static final int MSG_APP_KILL = 4104;           // 行 1611：AMS 主动杀
    static final int MSG_STATSD_LOG = 4105;         // 行 1612

    public void handleMessage(Message msg) {        // 行 1619
        switch (msg.what) {
            case MSG_PROC_DIED:                     // 行 1629
                handleNoteProcessDiedLocked((ApplicationExitInfo) msg.obj); break;
            case MSG_APP_KILL:                      // 行 1637
                handleNoteAppKillLocked((ApplicationExitInfo) msg.obj); break;
            case MSG_STATSD_LOG:                    // 行 1645
                performLogToStatsdLocked((ApplicationExitInfo) msg.obj); break;
        }
    }
}
```

### 2.6 查询入口：getHistoricalProcessExitReasons

`源码根目录\frameworks\base\services\core\java\com\android\server\am\ActivityManagerService.java` 的 `getHistoricalProcessExitReasons`（行 9255）是 Binder 入口：校验非 isolated 调用（行 9257）、拒绝 `USER_ALL`/`USER_CURRENT`（行 9260-9262）、按包名校验权限后取 uid（行 9274-9281），未指定包名则用 callingUid（行 9282-9287），最终转 `AppExitInfoTracker.getExitInfo` 并调 `NativeTombstoneManager.collectTombstones` 补充 tombstone（行 9280/9286/9289）。真正查询核心如下：

`源码根目录\frameworks\base\services\core\java\com\android\server\am\AppExitInfoTracker.java`

```java
// 行 526 起：getExitInfo（查询核心）
void getExitInfo(String packageName, int filterUid, int filterPid,
        int maxNum, ArrayList<ApplicationExitInfo> results) {
    synchronized (mLock) {
        if (!TextUtils.isEmpty(packageName)) {
            // 行 534-537：快路径——直接取该包 container
            AppExitInfoContainer container = mData.get(packageName, filterUid);
            if (container != null) container.getExitInfoLocked(filterPid, maxNum, results);
        } else {
            // 行 538-561：慢路径——遍历所有包，按时间戳倒序，取前 maxNum 条
            Collections.sort(list, (a, b) -> Long.compare(b.getTimestamp(), a.getTimestamp()));
        }
    }
}
```

### 2.7 ApplicationExitInfo 的 REASON 常量全表

`源码根目录\frameworks\base\core\java\android\app\ApplicationExitInfo.java`

```java
// 行 65-162：REASON_*（退出的主因，0~14）
REASON_UNKNOWN = 0            // 行 65：未知
REASON_EXIT_SELF = 1          // 行 74：自身 exit()
REASON_SIGNALED = 2           // 行 81：被信号杀死
REASON_LOW_MEMORY = 3         // 行 98：lmkd 低内存杀
REASON_CRASH = 4              // 行 103：Java 崩溃
REASON_CRASH_NATIVE = 5       // 行 108：native 崩溃
REASON_ANR = 6                // 行 113：ANR
REASON_INITIALIZATION_FAILURE = 7   // 行 120
REASON_PERMISSION_CHANGE = 8  // 行 125
REASON_EXCESSIVE_RESOURCE_USAGE = 9 // 行 130
REASON_USER_REQUESTED = 10    // 行 137：用户请求（force-stop）
REASON_USER_STOPPED = 11      // 行 143
REASON_DEPENDENCY_DIED = 12   // 行 149
REASON_OTHER = 13             // 行 156：配合 SUBREASON
REASON_FREEZER = 14           // 行 162：冻结冲突（见功能⑪）

// 行 170-417：SUBREASON_*（细化原因，0~26；厂商自定义从 1000 起）
SUBREASON_UNKNOWN = 0                          // 行 170
SUBREASON_WAIT_FOR_DEBUGGER = 1                // 行 179
SUBREASON_TOO_MANY_CACHED = 2                  // 行 188：后台缓存过多（配 REASON_OTHER）
SUBREASON_TOO_MANY_EMPTY = 3                   // 行 197
SUBREASON_TRIM_EMPTY = 4                       // 行 207
SUBREASON_LARGE_CACHED = 5                     // 行 217
SUBREASON_MEMORY_PRESSURE = 6                   // 行 227
SUBREASON_EXCESSIVE_CPU = 7                     // 行 236：配 REASON_EXCESSIVE_RESOURCE_USAGE
SUBREASON_SYSTEM_UPDATE_DONE = 8                // 行 245
SUBREASON_KILL_ALL_FG = 9                       // 行 255
SUBREASON_KILL_ALL_BG_EXCEPT = 10               // 行 265
SUBREASON_KILL_UID = 11                         // 行 275：按 uid 清理
SUBREASON_KILL_PID = 12                         // 行 285
SUBREASON_INVALID_START = 13                    // 行 294
SUBREASON_INVALID_STATE = 14                    // 行 304
SUBREASON_IMPERCEPTIBLE = 15                    // 行 314
SUBREASON_REMOVE_LRU = 16                       // 行 323
SUBREASON_ISOLATED_NOT_NEEDED = 17              // 行 332
SUBREASON_CACHED_IDLE_FORCED_APP_STANDBY = 18   // 行 341
SUBREASON_FREEZER_BINDER_IOCTL = 19             // 行 351：冻结 ioctl 冲突
SUBREASON_FREEZER_BINDER_TRANSACTION = 20       // 行 361：冻结事务冲突
SUBREASON_FORCE_STOP = 21                       // 行 371：配 REASON_USER_REQUESTED
SUBREASON_REMOVE_TASK = 22                      // 行 380
SUBREASON_STOP_APP = 23                         // 行 389
SUBREASON_KILL_BACKGROUND = 24                  // 行 399
SUBREASON_PACKAGE_UPDATE = 25                   // 行 408
SUBREASON_UNDELIVERED_BROADCAST = 26            // 行 417
```

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 进程死亡到记录与落盘

```mermaid
sequenceDiagram
    participant AMS as ActivityManagerService
    participant PL as ProcessList
    participant Tracker as AppExitInfoTracker
    participant KH as KillHandler
    participant Zygote as zygote lmkd 源
    participant Disk as procexitstore 文件

    AMS ->> PL: noteProcessDiedLocked app
    PL ->> Tracker: scheduleNoteProcessDied app
    Tracker ->> KH: MSG_PROC_DIED raw
    KH ->> Tracker: handleNoteProcessDiedLocked
    Tracker ->> Zygote: 查 zygote lmkd 原因
    Zygote -->> Tracker: status 或 REASON_LOW_MEMORY
    Tracker ->> Tracker: addExitInfoLocked 或 updateExisting
    Tracker ->> Disk: schedulePersistProcessExitInfo 30分钟
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. AppExitInfo 是什么？解决什么问题？
**常考厂商**：字节 / 小米 / OPPO
**考点**：机制定位与价值。
**答案**：
- 系统把每个应用进程退出的「原因、子原因、时间戳、状态、描述」结构化记录，应用经 `ActivityManager.getHistoricalProcessExitReasons` 查询，定位闪退/被杀。
- 记录由 AMS 在进程死亡（`ProcessList.noteProcessDiedLocked` 行 5081 → `scheduleNoteProcessDied` 行 5093）与主动杀（`scheduleNoteAppKill` 行 295）时产生，不依赖 App 自报。
- **加分项/追问**：为何比看 logcat 好？答：持久化、结构化原因码、跨重启保留。

### Q2. 系统如何确定退出原因？会不会误判？
**常考厂商**：腾讯 / 阿里 / 华为
**考点**：多源交叉校验。
**答案**：
- `handleNoteProcessDiedLocked`（行 370）同时问 zygote（退出状态）和 lmkd（是否低内存杀）。
- zygote 给 `EXIT_SELF`（行 462）或 `SIGNALED`（行 467）；lmkd 给 `REASON_LOW_MEMORY`（行 392-393）。

### Q3. REASON 和 SUBREASON 有什么区别？
**常考厂商**：OPPO / vivo / 荣耀
**考点**：常量体系。
**答案**：
- `REASON_*` 是主因（0-14）：`REASON_CRASH=4`、`REASON_LOW_MEMORY=3`、`REASON_ANR=6`、`REASON_FREEZER=14` 等。
- `SUBREASON_*` 是细化（0-26，厂商自定义从 1000 起）：`SUBREASON_TOO_MANY_CACHED=2`、`SUBREASON_KILL_UID=11`、`SUBREASON_FREEZER_BINDER_TRANSACTION=20`，均在 `ApplicationExitInfo.java`（行 65-417）。

### Q4. 应用怎么查询自己的退出历史？给代码示例
**常考厂商**：小米 / 快手 / 美团
**考点**：API 使用。
**答案**：
- `ActivityManager.getHistoricalProcessExitReasons(packageName, pid, maxNum, userId)`（行 9255），返回 `List<ApplicationExitInfo>`；可进一步 `getTraceInputStream()` 拿 trace。查他人需 `DUMP` 权限。

### Q5. 数据存在哪里？重启还在吗？
**常考厂商**：阿里 / 华为 / 荣耀
**考点**：持久化。
**答案**：
- 内存态 `mData`（ProcessMap，行 164），磁盘文件 `procexitstore/procexitinfo`（行 121-124），以 proto 格式序列化；开机 `loadExistingProcessExitInfo`（行 651）回载。

### Q6. 每条记录保留多久/多少条？
**常考厂商**：字节 / OPPO / vivo
**考点**：保留策略。
**答案**：
- 每包保留最近 N 条，默认 16（`config_app_exit_info_history_list_size`，`config.xml` 行 4968；Tracker 行 158/269）；慢路径按时间戳倒序取前 `maxNum` 条（行 552-560），超出由 container 裁剪。

### Q7. 为什么用独立 KillHandler 线程？
**常考厂商**：腾讯 / 大疆 / 比亚迪
**考点**：线程模型与解耦。
**答案**：
- 死亡事件经 `MSG_PROC_DIED`(4103)/`MSG_APP_KILL`(4104) 投递到 `KillHandler`（行 1607）后台线程，避免阻塞 AMS 主线程；落盘与 statsd 上报（MSG_STATSD_LOG 4105）同样异步。

### Q8. zygote / lmkd 怎么把信息喂给 Tracker？
**常考厂商**：华为 / 小米 / OPPO
**考点**：外部源对接。
**答案**：
- `mAppExitInfoSourceZygote`（行 211）和 `mAppExitInfoSourceLmkd`（行 217）记录 pid→状态；zygote 子进程退出发 `MSG_CHILD_PROC_DIED`（4102 行 1609），lmkd 低内存杀发 `MSG_LMKD_PROC_KILLED`（4101 行 1608）；死亡时 `handleNoteProcessDiedLocked` 用 `remove` 取出（行 381-384）。

### Q9. 开发者能用它做什么？（排查实战）
**常考厂商**：美团 / 阿里 / 字节
**考点**：应用价值。
**答案**：
- 线上崩溃率统计：聚合 `REASON_CRASH` / `REASON_CRASH_NATIVE` / `REASON_ANR` 定位高频退出。
- 低内存治理：出现 `REASON_LOW_MEMORY` 说明设备压力大，需优化内存。
- 结合 `getTraceInputStream` 拉取 ANR/tombstone 详情。
- **加分项/追问**：后台被杀算哪种？答：多为 `REASON_OTHER` + `SUBREASON_TOO_MANY_CACHED`(2)/`KILL_UID`(11)/`KILL_BACKGROUND`(24)。

### Q10. 与功能⑪冻结崩溃如何关联？
**常考厂商**：OPPO / 荣耀 / vivo
**考点**：跨模块联动。
**答案**：
- 冻结冲突杀进程时（`unfreezeAppInternalLSP` 行 1090），原因码 `REASON_FREEZER`(14) + `SUBREASON_FREEZER_BINDER_TRANSACTION`(20)，由 `scheduleNoteAppKill` 记录。
- 开发者查 `REASON_FREEZER` 即可判断是冻结相关崩溃，而非普通 native crash。
- **加分项/追问**：区分 `FREEZER_BINDER_IOCTL`(19) 与 `_TRANSACTION`(20)？答：前者 ioctl 阶段冲突，后者事务收发阶段冲突，由 `unfreezeProcess` 判定。

---

## 5. 新手阅读指引

#### 第 1 步：建立全局认知——谁产生、谁消费
- **读什么**：`ActivityManagerService.getHistoricalProcessExitReasons`（行 9255）、`ProcessList.noteProcessDiedLocked`（行 5081）。
- **为什么读**：一端是「写」，一端是「读」，先看清数据闭环。
- **答案要点**：
  1. 死亡/被杀 → Tracker 写记录。
  2. 应用查询 → AMS 读 `getExitInfo`。
  3. 中间用 KillHandler 异步解耦。
- **自测问题**：应用查询接口在哪一层？（答：AMS Binder 接口，转 `AppExitInfoTracker.getExitInfo`。）

#### 第 2 步：读懂「原因怎么来」的交叉校验
- **读什么**：`AppExitInfoTracker.handleNoteProcessDiedLocked`（行 370）、`updateExistingExitInfoRecordLocked`（行 452）。
- **为什么读**：这是最容易问「为什么我的崩溃被归成 low memory」的地方。
- **答案要点**：
  1. 先取 zygote / lmkd 外部源。
  2. lmkd → `REASON_LOW_MEMORY`；zygote → `EXIT_SELF`/`SIGNALED`。
  3. `isFresh` 防 pid 复用误判。
- **自测问题**：lmkd 来源优先级如何？（答：直接覆盖为 `REASON_LOW_MEMORY`。）

#### 第 3 步：看清存储与恢复
- **读什么**：`loadExistingProcessExitInfo`（行 651）、`persistProcessExitInfo`（行 721）、`schedulePersistProcessExitInfo`（行 757）。
- **为什么读**：理解「为什么重启后还能查到」。
- **答案要点**：
  1. 内存 `mData`，磁盘 `procexitstore/procexitinfo`（proto）。
  2. 开机回载；默认 30 分钟落盘一次。
  3. 加载完成前不记录（`mAppExitInfoLoaded` 行 175/288）。
- **自测问题**：未加载完成时进程死亡会记录吗？（答：不会，`scheduleNoteProcessDied` 行 288 直接 return。）

#### 第 4 步：动手验证
- **命令**：`adb shell dumpsys activity exit-info <包名>` —— 直接看已记录的退出信息（AMS 行 9532/9924 的 dump 入口）。
- **命令**：`adb shell getprop persist.sys.lmk.reportkills` —— 确认 lmkd 是否上报 kills。
- **代码**：在 App 中调用 `getSystemService(ActivityManager.class).getHistoricalProcessExitReasons(getPackageName(), 0, 10, android.os.UserHandle.myUserId())` 遍历打印 `getReason()`。

---

## 6. 边界说明

**深入分析（强耦合）：**

- **zygote / lmkd 对接**：`AppExitInfoExternalSource` 数据来自 zygote 与 lmkd 经 socket / 系统属性上报，本文只描述 AMS 侧如何 `remove` 消费，不展开其内部采集实现。
- **NativeTombstoneManager**：`getHistoricalProcessExitReasons` 调 `collectTombstones`（AMS 行 9280/9286）把 native tombstone 关联到 `ApplicationExitInfo`，读取 `/data/tombstones`，属独立子系统。
- **包/用户清理**：`onPackageRemoved`（行 597）、`onUserRemoved`（行 586）在卸载/删用户时清理记录，与 `PackageManager` / `UserController` 联动。

**简要说明（弱相关）：**

- **statsd 上报**：`scheduleLogToStatsdLocked`（行 866，15 秒去抖 行 118）上报 statsd 用于平台遥测，不在应用查询路径内。
- **setProcessStateSummary**：`setProcessStateSummary`（AMS 行 9293 → Tracker 行 1031）允许应用写入状态摘要，死亡时归属到记录，属可选增强。
- **冻结关联**：`REASON_FREEZER` 产生机制见功能⑪，本文仅在常量表与面试题引用。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块: 应用退出追踪 AppExitInfo"]
    PL["ProcessList 进程死亡通知"]
    ZYG["zygote 退出状态"]
    LMKD["lmkd 低内存杀事件"]
    DB["DropBox 日志关联"]
    US["UsageStats 使用统计"]
    APP["ApplicationExitInfo 客户端 API"]
    STORE["procexitstore 落盘"]
    SELF -->|noteProcessDiedLocked 触发| PL
    SELF -->|查询退出状态| ZYG
    SELF -->|订阅 LMK 杀事件| LMKD
    SELF -->|trace 片段写入| DB
    SELF -->|上报统计| US
    SELF -->|返回历史记录| APP
    SELF -->|序列化持久化| STORE
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| ProcessList | 进程死亡/主动杀的触发入口 | .../am/ProcessList.java | `noteProcessDiedLocked`（行 5081）、`noteAppKill`（行 5100） |
| zygote | 进程退出状态查询 | frameworks/base/core/java/android/os/Process.java（zygote 侧） | 区分正常退出/异常 |
| lmkd | 低内存杀事件订阅 | system/memory/lmkd（Native） | `REASON_LOW_MEMORY` 判定 |
| DropBoxManager | 崩溃日志关联 | frameworks/base/core/java/android/os/DropBoxManager.java | trace 片段写入与关联 |
| UsageStats | 退出事件统计上报 | .../usage/UsageStatsService.java | 平台遥测 |
| ApplicationExitInfo | 客户端查询 API | frameworks/base/core/java/android/app/ApplicationExitInfo.java | `getHistoricalProcessExitReasons` 数据载体 |
| procexitstore | proto 持久化 | 系统数据目录 `/data/system/procexitstore/` | 重启后回载 |

### 7.3 逐模块业务说明

**ProcessList（触发入口）**：本模块的触发完全绑定进程生命周期——进程死亡经 `noteProcessDiedLocked`（`ProcessList.java:5081`）→ `scheduleNoteProcessDied`（行 5093）；AMS 主动杀进程走 `scheduleNoteAppKill`（行 295）。**业务边界：进程生命周期管理在 ProcessList/AMS（详见 06），本模块只「消费」死亡事件并记录原因。**

**zygote + lmkd（外部数据源）**：`handleNoteProcessDiedLocked`（行 370）向 `mAppExitInfoSourceZygote`/`mAppExitInfoSourceLmkd`（行 211/217）两个源查询，把退出状态与 `REASON_LOW_MEMORY` 合并进记录（行 391-398）。**业务边界：zygote 管「进程怎么死的」，lmkd 管「是不是低内存杀的」，本模块负责汇总。**

**DropBoxManager + UsageStats（旁路记录）**：ANR 场景在 `AppExitInfoTracker` 行 1059 保存 trace 片段到 DropBox；`scheduleLogToStatsdLocked`（行 866）上报 statsd。**这些是辅助定位，不是查询主路径。**

**procexitstore（持久化）**：内存 `mData`（行 164）之外，`schedulePersistProcessExitInfo`（行 757，30 分钟去抖）序列化为 proto 存入 `procexitstore/procexitinfo`（行 121-124），`onSystemReady`（行 272）回载——**这是「重启后还能查到上次退出原因」的关键**。

**与其它专题的衔接**：被杀原因来源——低内存见 `ams/07_memory_oom`、冻结冲突见 `ams/11_freezer_phantom`、ANR 见 `ams/08_error_anr`、FGS 限制见 `ams/10_fgs_bgstart`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「AppExitInfo 只有崩溃才记录」——错**：正常退出（`REASON_EXIT_SELF`）、被杀（`REASON_SIGNALED`）、低内存（`REASON_LOW_MEMORY`）、冻结冲突（`REASON_FREEZER`）等都会记录。
2. **「记录是 App 自己写的」——错**：由系统统一产生（AMS/zygote/lmkd 交叉校验），App 只读。
3. **「查不到就是没退出」——可能是历史被裁剪**：每包默认只保留最近 16 条（`config_app_exit_info_history_list_size`），太久远的会被覆盖。
4. **「重启后记录就没了」——错**：proto 落盘（`procexitstore`），重启回载。

### 8.2 调试命令（本基线真实可用）

```bash
# 查看某应用的退出历史（REASON 与时间戳）
adb shell dumpsys activity exit-info <包名>
# 或通过 am 命令
adb shell am get-exit-info <包名>
# 查看落盘目录（需 root）
adb shell ls /data/system/procexitstore/
# 观察退出原因日志
adb logcat -s ActivityManager | grep -iE "exit|kill|died"
```

### 8.3 版本差异（本基线现状）

- **Android 11 引入、13 完善**：早期版本只有崩溃信息，13 起多源交叉校验、落盘持久化、`setProcessStateSummary`（行 1031）等增强。
- **lmkd 订阅 kill 事件**：`mAppExitInfoSourceLmkd`（行 217）通过 `LMK_SUBSCRIBE` 订阅（`ProcessList.java:352`），低内存杀进程的原因才能被记录。
- **保留上限可配置**：`config_app_exit_info_history_list_size`（默认 16）由 config.xml 控制。

### 8.4 面试陷阱速查

- 问「如何区分 App 是被系统杀的还是自己退的」→ 看 `ApplicationExitInfo.getReason()`：`REASON_EXIT_SELF` vs `REASON_SIGNALED`/`REASON_LOW_MEMORY` 等。
- 问「低内存杀进程怎么知道原因」→ lmkd 订阅 `LMK_SUBSCRIBE`，`REASON_LOW_MEMORY` 由 `mAppExitInfoSourceLmkd` 合并（行 391-398）。
- 问「记录会无限增长吗」→ 不会，每包上限 16 条且持久化去抖 30 分钟。
- 问「冻结冲突杀的进程原因是什么」→ `REASON_FREEZER`（来自 11 的冻结机制）。

### 8.5 与其它专题衔接

- 低内存杀进程：`ams/07_memory_oom`。
- 冻结冲突杀进程：`ams/11_freezer_phantom`。
- ANR/Crash 上报：`ams/08_error_anr`。
- FGS 限制导致的杀进程：`ams/10_fgs_bgstart`。
- 进程死亡回收：`ams/06_process`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 本节把「知道有个退出原因接口」推进到「讲得出多源交叉校验、内存加落盘双份、原因码体系」：先用 ZPD 定位缺口，再用费曼三轮逐层压实；每轮标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
| --- | --- | --- | --- |
| 已会区（独立完成） | 知道 Android 11+ 能查进程退出原因、应用能拿到 `ApplicationExitInfo`；知道进程被杀有很多种原因 | 不看本文能说出「为什么这个记录不能让 App 自己上报」 | 答不出先回 1.2 的要点 1 |
| 最近发展区（借力可学会） | `scheduleNoteProcessDied` / `scheduleNoteAppKill` 两个入口、`handleNoteProcessDiedLocked` 的 zygote/lmkd 双源合并、`isFresh` 防 pid 复用、`REASON_*` / `SUBREASON_*` 体系、内存 `mData` + proto 落盘 + 开机回载、每包 16 条上限、`KillHandler` 异步线程 | 借助 2.1-2.4 的锚点，能复述一次进程死亡的记录路径 | 先读 2.1-2.4 → 合上口述 → 卡壳处只回看对应行 |
| 超出当前区（暂不要求） | zygote / lmkd 经 socket 与系统属性上报的内部实现、`NativeTombstoneManager` 读 `/data/tombstones`、statsd 上报通路 | 知道它们是外部源与旁路，本文只讲 AMS 侧消费即可 | 读第 6 章边界说明；`collectTombstones`（AMS 行 9280/9286）只当锚点 |

**先行组织者（读前 30 秒）**：把 AppExitInfo 想成「退房登记簿」——房客（进程）走时，前台（AMS）先记一笔原始信息，再去问门卫（zygote）和保安（lmkd）有没有补充；汇总后写进登记簿（内存 `mData`），定时拍照存档（proto 落盘）；下次开门先把存档读回来（`loadExistingProcessExitInfo`）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `ProcessList.java` 行 5081 的 `noteProcessDiedLocked` 与行 5093 的 `scheduleNoteProcessDied` 调用；`AppExitInfoTracker.java` 行 283 是 `scheduleNoteProcessDied` 的定义。
2. `AppExitInfoTracker.java` 行 370 的 `handleNoteProcessDiedLocked` 与行 381-384 从 `mAppExitInfoSourceZygote` / `mAppExitInfoSourceLmkd` 取值。
3. `AppExitInfoTracker.java` 行 121-124 的 `procexitstore/procexitinfo` 与行 651 的 `loadExistingProcessExitInfo`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借退房登记簿的比喻起步）**：不用 proto、statsd 这些词，把「系统怎么知道 App 是怎么没的、为什么重启还能查到」讲明白。

**我的 30 秒人话版**：
> 进程不管怎么没的，系统都会记一条「退出原因」：正常退出、被信号杀、崩溃、内存不足被杀……这条记录不是 App 自己报的，是系统在进程死时记的，还会去问 zygote 和 lmkd 补充信息。记录先放内存，隔一段时间写进文件，重启后还能读回来；每个应用只留最近十几条。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
| --- | --- | --- |
| 为什么 App 自己正常退出也有记录 | `scheduleNoteProcessDied` 行 283 在死亡时记录；`handleNoteProcessDiedLocked` 行 370 合并；`updateExistingExitInfoRecordLocked` 行 452，行 461-463 的 `WIFEXITED` 设 `REASON_EXIT_SELF` | 记录由系统在进程死亡时产生，不依赖 App 上报 |
| 低内存被杀怎么知道 | `mAppExitInfoSourceLmkd`（行 217）与 `handleNoteProcessDiedLocked` 行 392-393 设 `REASON_LOW_MEMORY`；`ProcessList.java:352` 的 `LMK_SUBSCRIBE` 订阅 | lmkd 把 kill 事件喂给 Tracker，死亡时被 `remove` 取出合并 |
| 重启后为什么还在 | `persistProcessExitInfo` 行 721 用 `AtomicFile`（行 722）写 `procexitstore/procexitinfo`（行 121-124）；`schedulePersistProcessExitInfo` 行 757 默认 30 分钟（行 104）；开机 `loadExistingProcessExitInfo` 行 651 | proto 落盘，重启后 `loadExistingProcessExitInfo` 回载，行 689 标记加载完成 |
| 为什么要单独线程 | `KillHandler` 行 1607-1655；消息 `MSG_LMKD_PROC_KILLED=4101`、`MSG_CHILD_PROC_DIED=4102`、`MSG_PROC_DIED=4103`、`MSG_APP_KILL=4104`（行 1608-1611） | 死亡处理涉及查询与落盘 IO，不能阻塞 AMS 主线程 |
| 每个应用保留多少条 | `config_app_exit_info_history_list_size` 默认 16（`config.xml` 行 4968；Tracker 行 158/269）；慢路径 `getExitInfo` 行 526、行 538-561 按时间倒序取 | 每包保留最近 16 条，超出裁剪 |

**本轮过关标准**：合上文档，能说出记录由谁产生、两个外部源分别是什么、为什么能跨重启保留、为什么用独立线程。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 5 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：怎么避免 pid 复用把两个进程的记录混在一起？
   - **答**：`updateExistingExitInfoRecordLocked`（行 452）一开头用 `isFresh(info.getTimestamp())`（行 455）判断记录是否还新鲜，不新鲜直接 return；查询时 `getExitInfoLocked`（行 377-378）按包名与 pid 定位，慢路径再按时间戳排序。
   - **源码证据**：`AppExitInfoTracker.java` 行 452、行 455、行 377-378、行 538-561；2.3 节。
2. **追问**：zygote 和 lmkd 同时有信息时以谁为准？
   - **答**：`if (lmkd != null)` 优先把原因设为 `REASON_LOW_MEMORY`（行 392-393），`else if (zygote != null)` 才用 zygote 的 status（行 395），两者都无则 `scheduleLogToStatsdLocked(info, false)`（行 397）。
   - **源码证据**：`AppExitInfoTracker.java` 行 370、行 381-384、行 391-398；2.2 节。
3. **追问**：`REASON_*` 和 `SUBREASON_*` 是什么关系？各举一例。
   - **答**：`REASON_*` 是主因（0-14）：`REASON_CRASH=4`、`REASON_LOW_MEMORY=3`、`REASON_ANR=6`、`REASON_FREEZER=14`；`SUBREASON_*` 是细化（0-26，厂商自定义从 1000 起）：`SUBREASON_TOO_MANY_CACHED=2`、`SUBREASON_KILL_UID=11`、`SUBREASON_FREEZER_BINDER_TRANSACTION=20`、`SUBREASON_KILL_BACKGROUND=24`，定义在 `ApplicationExitInfo.java` 行 65-417。
   - **源码证据**：`ApplicationExitInfo.java` 行 65-417；Q3。
4. **追问**：应用怎么查询？能查别人的吗？native 崩溃的 tombstone 怎么关联？
   - **答**：`ActivityManager.getHistoricalProcessExitReasons`（AMS 行 9255）返回 `List<ApplicationExitInfo>`，查他人需 `DUMP` 权限；`collectTombstones`（AMS 行 9280/9286）把 native tombstone 关联到记录；应用可用 `setProcessStateSummary`（AMS 行 9293 → Tracker 行 1031）写入状态摘要，死亡时归属到记录。
   - **源码证据**：`ActivityManagerService.java` 行 9255、行 9280、行 9286、行 9293；`AppExitInfoTracker.java` 行 1031；Q4、第 6 章。
5. **追问**：冻结冲突杀的进程怎么在 AppExitInfo 里体现？
   - **答**：冻结冲突由 `unfreezeAppInternalLSP` 行 1090 杀进程，原因码 `REASON_FREEZER`(14) + `SUBREASON_FREEZER_BINDER_TRANSACTION`(20)，经 `scheduleNoteAppKill`（行 295）记录；开发者查 `REASON_FREEZER` 即可判断是冻结相关而不是普通 native crash。`SUBREASON_FREEZER_BINDER_IOCTL`(19) 与 `_TRANSACTION`(20) 由 `unfreezeProcess` 判定区分。
   - **源码证据**：`AppExitInfoTracker.java` 行 295；`ApplicationExitInfo.java` 行 65-417；Q10。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「只有崩溃才记录」→ 错，正常退出 `REASON_EXIT_SELF`（行 462）、被信号杀 `REASON_SIGNALED`（行 467）、低内存 `REASON_LOW_MEMORY`、冻结冲突 `REASON_FREEZER` 都会记录（8.1）。
- **反例 2**：「记录是 App 自己写的」→ 错，由系统统一产生（AMS/zygote/lmkd 交叉校验），App 只读（8.1）。
- **反例 3**：「查不到就是没退出」→ 可能是历史被裁剪，每包默认只留 16 条（8.1）。
- **反例 4**：「重启后记录就没了」→ 错，proto 落盘在 `procexitstore/procexitinfo`（行 121-124），重启回载（8.1）。
- **反例 5**：「后台被杀就一定是 `REASON_LOW_MEMORY`」→ 后台被杀多为 `REASON_OTHER` 加 `SUBREASON_TOO_MANY_CACHED`(2) / `KILL_UID`(11) / `KILL_BACKGROUND`(24)（Q9 追问）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不清 zygote 与 lmkd 分别贡献什么信息 → 回看 2.2 与 Q2、Q8。
2. 说不出落盘时机（30 分钟，行 104）与落盘文件（`procexitstore`，行 121-124）→ 回看 2.4 与 Q5。
3. 把 `REASON_*` 与 `SUBREASON_*` 混成一层 → 回看 Q3 与 `ApplicationExitInfo.java` 行 65-417。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 AppExitInfo，并能把「入口 → 多源合并 → 持久化 → 查询」迁移到其他退出/崩溃追踪场景。

**三句话压缩版**：
1. **是什么**：AppExitInfo 是系统在进程死亡/被杀时统一生成、跨重启持久化的结构化退出记录，查询入口是 `getHistoricalProcessExitReasons`（AMS 行 9255）。
2. **怎么走**：`ProcessList.noteProcessDiedLocked` 行 5081 → `scheduleNoteProcessDied` 行 5093 调 `AppExitInfoTracker` 行 283 发 `MSG_PROC_DIED=4103` → `KillHandler` → `handleNoteProcessDiedLocked` 行 370 合并 zygote/lmkd → `addExitInfoLocked` 行 425 写 `mData`（行 164）→ `schedulePersistProcessExitInfo` 行 757 定时落 proto 到 `procexitstore/procexitinfo`（行 121-124）；主动杀走 `scheduleNoteAppKill` 行 295 发 `MSG_APP_KILL=4104`。
3. **为什么/边界**：App 自己来不及上报；单一来源会误判，所以要双源合并；落盘 IO 不能阻塞 AMS，所以用独立 `KillHandler`；每包限 16 条控存储；zygote/lmkd 内部采集、`NativeTombstoneManager`、statsd 属边界外（第 6 章）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左边画两个入口：进程死亡 `noteProcessDiedLocked` 行 5081、主动杀 `scheduleNoteAppKill` 行 295 → 中间 `KillHandler`（`MSG_PROC_DIED=4103` / `MSG_APP_KILL=4104`）→ 旁边两个外部源方框 zygote（`mAppExitInfoSourceZygote`）与 lmkd（`mAppExitInfoSourceLmkd`）→ 汇入 `handleNoteProcessDiedLocked` 行 370 → 内存 `mData` → 向右画虚线「30 分钟」到 `procexitstore/procexitinfo` → 再画一条回载箭头 `loadExistingProcessExitInfo` 行 651。

**迁移题（换场景仍用同一框架）**：
- 问题：后台进程频繁消失，App 查到 `REASON_OTHER` 加 `SUBREASON_TOO_MANY_CACHED`，接下来怎么定位？
- 参考思路：先确认不是 `REASON_LOW_MEMORY`（否则是 lmkd，行 392-393）；`SUBREASON_TOO_MANY_CACHED`(2) 说明是缓存进程过多被回收，结合 `ams/07_memory_oom` 的 minfree 与 `ams/10_fgs_bgstart` 的后台限制查；若带 `REASON_FREEZER` 去 `ams/11_freezer_phantom`。命令用 `adb shell dumpsys activity exit-info <包名>`（8.2）看时间与原因码，注意历史可能已被裁剪到 16 条。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档写出 `MSG_PROC_DIED=4103`、`MSG_APP_KILL=4104` 与两个外部源字段，并说明各自作用。
2. 说明 `handleNoteProcessDiedLocked` 的分支顺序（lmkd / zygote / 都无）与 `isFresh` 的作用。
3. 给定「重启后想查上次闪退原因」，说出开机回载路径（`loadExistingProcessExitInfo` 行 651）与文件位置（`procexitstore/procexitinfo`，行 121-124）。

**回到原文补课路径**：
- 入口与双源合并：回看 2.1-2.3 与 Q2、Q8。
- 持久化与回载：回看 2.4 与 Q5。
- 原因码与查询 API：回看 Q3、Q4、Q9、Q10。
- 命令与易错点：回看 8.1-8.4。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
