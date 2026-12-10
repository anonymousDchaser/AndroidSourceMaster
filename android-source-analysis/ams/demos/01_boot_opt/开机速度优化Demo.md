# Demo 01：开机速度优化（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13_customization/ActivityManagerService深度定制实战.md` 案例 1
> 机制基础：`ams/01` 启动流程
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 Read/grep）
> 核心文件：`services/java/com/android/server/SystemServer.java`、`services/core/java/com/android/server/SystemServiceManager.java`、`services/core/java/com/android/server/am/ActivityManagerService.java`、`services/core/java/com/android/server/am/ActivityManagerConstants.java`、`services/core/java/com/android/server/pm/PackageManagerService.java`、`services/core/java/com/android/server/pm/DexOptHelper.java`
> 一句话摘要：开机慢不是「AMS 启动慢」，而是 **system_server 在主线程上串行做完「服务初始化 + 包扫描 + dexopt + Home 启动」**；优化只能减工作量或把工作量挪出关键路径。

---

## 一、场景与需求

### 1.1 手机视角：从电源键到「能用」

用户感知的是三个瞬间：亮屏出开机动画、动画消失出现图标（`boot_progress_enable_screen`）、Launcher 首帧可滑动。三者之间任何一段被拉长，就是「开机慢」。最容易被误判的是最后一段：图标已出现但点击无响应，本质是 Home 进程已 fork、主线程还在跑 `Application.onCreate` 与 Provider 初始化，这段不在 AMS 的启动计时里。

### 1.2 车机 / DVR 视角：不是「快」，而是「先出关键画面」

| 诉求 | 量化目标 | 原因 |
|---|---|---|
| 挂倒挡 2s 内出影像 | ACC ON 到摄像头首帧 ≤ 2s | 安全，不能等 Launcher |
| 点火即录制 | DVR 首帧写入 ≤ 3s | 事故取证窗口 |
| 仪表告警先起 | ≤ 1.5s | 功能安全 |
| 娱乐系统后起 | Launcher 可 8s | 体验让位于安全 |
| 冷启动一次成功 | 开机 ANR 率 < 0.5% | 车机不允许「重启试试」 |

所以车机的开机优化不是「把所有服务提前」，而是**分级：安全件进关键路径，娱乐件全部后移**。本 Demo 的「延迟启动」在车机上恰是主方案。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 加了并行反而更慢 | CPU 抢占，扫描与 dexopt 互拖 | 瓶颈是 IO 与锁，不是 CPU 空转 |
| 服务延后后功能坏了 | 某模块 `getService` 拿到 null | 延迟了「被依赖者」 |
| 首次开机 40s、二次 12s | 首次要做 dexopt / 拷贝 profile | `performDexOptUpgrade` 在 boot 路径 |
| 开机动画卡十几秒 | 包扫描 + 服务初始化 | PKMS 扫描在 `startBootstrapServices` 内 |
| `sys.boot_completed=1` 很早但桌面很晚 | 该属性在 `finishBooting` 设置 | 它不代表「可用」 |
| 优化后开机 ANR 变多 | 延迟服务仍被同步调用 | 调用方没判空/重试 |

### 1.4 验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| B1 | system_server 启动段 | `boot_progress_system_run` → `pms_ready` | 降 ≥ 15% |
| B2 | 包扫描段 | `pms_system_scan_start` → `pms_scan_end` | 降 ≥ 10% |
| B3 | AMS ready 偏移 | `boot_progress_ams_ready` 相对 `system_run` | 降 ≥ 20% |
| B4 | 亮屏时刻 | `boot_progress_enable_screen` 偏移 | 降 ≥ 10% |
| B5 | Launcher 首帧 | `activity_launch_time` 中 Home 那条 | ≤ 基线 − 500ms |
| B6 | 首次 dexopt | `performDexOptUpgrade` 日志耗时 | 不增加 |
| B7 | 开机 ANR 率 | 开机 60s 内 `am_anr` 条数 / 开机次数 | ≤ 0.5% |
| B8 | 延迟服务就绪 | 延迟服务 `onStart` 完成时刻 | ≤ 亮屏后 10s |

B1-B5 同源（`SystemClock.uptimeMillis`），可直接相减。

### 1.5 一句话结论

**开机优化的本质是「关键路径裁剪」：先量化每一段，再决定删掉、并行还是延后。** 没有度量的优化，多半是把问题从一个阶段搬到另一个阶段。

---

## 二、AOSP 原生实现全景

### 2.1 阶段划分与角色

```mermaid
graph TD
    INIT[init 启动 zygote] --> SS[SystemServer.run]
    SS --> BS[startBootstrapServices]
    BS --> AMS[创建 ActivityManagerService]
    BS --> PKMS[创建 PKMS 并扫描]
    SS --> CS[startCoreServices]
    SS --> OS[startOtherServices]
    OS --> SYSRDY[AMS.systemReady]
    SYSRDY --> PHASE550[PHASE_ACTIVITY_MANAGER_READY]
    PHASE550 --> SUI[startSystemUi]
    SUI --> FB[AMS.finishBooting]
    FB --> PHASE1000[PHASE_BOOT_COMPLETED]
    PHASE1000 --> ES[enableScreenAfterBoot]
    ES --> HOME[Home 首帧]
```

三条硬事实：包扫描在 `startBootstrapServices` 内完成；`systemReady` 是**同步**回调链；`PHASE_BOOT_COMPLETED` 由 AMS 的 `finishBooting` 发出，不在 SystemServer。

### 2.2 端到端时序

```mermaid
sequenceDiagram
    participant INIT as init
    participant SS as SystemServer
    participant SSM as SystemServiceManager
    participant PKMS as PackageManagerService
    participant AMS as ActivityManagerService
    participant ATMS as ActivityTaskManagerService
    participant SUI as SystemUI
    participant APP as Launcher

    INIT->>SS: 启动 system_server
    SS->>SSM: startBootstrapServices
    SSM->>AMS: 创建 AMS
    SSM->>PKMS: 创建 PKMS 并扫描包
    PKMS-->>SSM: 写 boot_progress_pms_ready
    SS->>SSM: startCoreServices
    SS->>SSM: startOtherServices
    SS->>AMS: systemReady 传入 goingCallback
    AMS->>AMS: mProcessesReady 置真 写 boot_progress_ams_ready
    AMS->>SSM: startBootPhase PHASE_ACTIVITY_MANAGER_READY
    AMS->>SS: goingCallback.run
    SS->>SUI: startSystemUi
    SS->>AMS: finishBooting 条件满足
    AMS->>SSM: startBootPhase PHASE_BOOT_COMPLETED
    AMS->>AMS: sys.boot_completed 置 1
    AMS->>ATMS: enableScreenAfterBoot
    ATMS->>ATMS: 写 boot_progress_enable_screen
    ATMS->>APP: startHomeOnAllDisplays
    APP-->>AMS: Home 首帧 activity_launch_time
```

关键顺序：**`systemReady` 在 `startSystemUi` 之前完成，`finishBooting` 在其之后**。这决定了延迟服务最安全的挂点是 `finishBooting` 之后。

### 2.3 源码点 1：启动序列就是关键路径

```java
// frameworks/base/services/java/com/android/server/SystemServer.java 行 969-986
        // Start services.
        try {
            t.traceBegin("StartServices");
            startBootstrapServices(t);
            /// M: For mtk systemserver
            sMtkSystemServerIns.startMtkBootstrapServices();
            startCoreServices(t);
            /// M: for mtk other service.
            sMtkSystemServerIns.startMtkCoreServices();
            startOtherServices(t);
            startApexServices(t);
        } catch (Throwable ex) {
            Slog.e("System", "******************************************");
            Slog.e("System", "************ Failure starting system services", ex);
            throw ex;
        } finally {
            t.traceEnd(); // StartServices
        }
```

这段是**单线程顺序执行**，四步之间没有任何并发。所谓「并行化开机」只能做在每步内部，而每步内部依赖 `startService` 的顺序语义（`SystemServiceManager.java` 行 243-262）：`onStart` 抛出的 `RuntimeException` 会被原样包装抛出，最终让 SystemServer 崩掉；去重集合 `mServiceClassnames` 是普通 `Set`，多线程并发 `startService` 会重复启动或抛并发修改异常。**这就是不能简单并发 `startService` 的源码级原因。**

`startOtherServices` 里的 AMS 回调同样是同步的：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java 行 2883-2887
        mActivityManagerService.systemReady(() -> {
            Slog.i(TAG, "Making services ready");
            t.traceBegin("StartActivityManagerReadyPhase");
            mSystemServiceManager.startBootPhase(t, SystemService.PHASE_ACTIVITY_MANAGER_READY);
            t.traceEnd();
```

把耗时逻辑塞进这个 lambda，等于直接加在关键路径上。

### 2.4 源码点 2：systemReady 做了什么、慢在哪

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 8219-8251
    public void systemReady(final Runnable goingCallback, @NonNull TimingsTraceAndSlog t) {
        /// M: Boot time profiling @{
        sMtkSystemServerIns.addBootEvent("AMS:systemReady");
        /// M: @}
        t.traceBegin("PhaseActivityManagerReady");

        /// M: onSystemReady @{
        // phase 0: On start of AMS systemReady
        mAmsExt.onSystemReady(mContext);
        /// M: onSystemReady @}

        mSystemServiceManager.preSystemReady();
        synchronized(this) {
            if (mSystemReady) {
                if (goingCallback != null) {
                    goingCallback.run();
                }
                t.traceEnd(); // PhaseActivityManagerReady
                return;
            }

            t.traceBegin("controllersReady");
            mLocalDeviceIdleController =
                    LocalServices.getService(DeviceIdleInternal.class);
            mActivityTaskManager.onSystemReady();
            mUserController.onSystemReady();
            mAppOpsService.systemReady();
            mProcessList.onSystemReady();
            mAppRestrictionController.onSystemReady();
            mSystemReady = true;
            t.traceEnd();
        }
```

三个可优化点全在这 33 行：`mAmsExt.onSystemReady`（MTK 私有初始化，最易塞 IO）、`controllersReady` 里的顺序调用（`mUserController` 与 `mAppRestrictionController` 较重）、以及 `mSystemReady` 的幂等开关（第二次进入直接走 `goingCallback` 并 return，无法用它做「二次加载」）。

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 8287-8296
            // Now that we have cleaned up any update processes, we
            // are ready to start launching real processes and know that
            // we won't trample on them any more.
            mProcessesReady = true;
        }
        t.traceEnd(); // KillProcesses

        Slog.i(TAG, "System now ready");

        EventLogTags.writeBootProgressAmsReady(SystemClock.uptimeMillis());
```

`mProcessesReady=true` 是「可启动普通应用进程」的门槛；`writeBootProgressAmsReady` 是 AMS 段唯一的官方时间戳，做分解必须拿它当锚点。

Home 启动被 MTK 改过顺序（行 8322-8330：`config_startHomeFirstOnBoot` 为真时 Home 在其他 App 之前启动）。车机若要求「先出倒车影像」，正确做法是把倒车 Activity 放进同一优先序列，而不是延后 Launcher（那会拉长 B4/B5）。

### 2.5 源码点 3：finishBooting 才是「开机完成」

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 5237-5268
        // Let system services know.
        mSystemServiceManager.startBootPhase(t, SystemService.PHASE_BOOT_COMPLETED);

        synchronized (this) {
            final int NP = mProcessesOnHold.size();
            if (NP > 0) {
                ArrayList<ProcessRecord> procs = new ArrayList<ProcessRecord>(mProcessesOnHold);
                for (int ip = 0; ip < NP; ip++) {
                    mProcessList.startProcessLocked(procs.get(ip),
                            new HostingRecord(HostingRecord.HOSTING_TYPE_ON_HOLD),
                            ZYGOTE_POLICY_FLAG_BATCH_LAUNCH);
                }
            }
            if (mFactoryTest == FactoryTest.FACTORY_TEST_LOW_LEVEL) {
                return;
            }
            Message nmsg = mHandler.obtainMessage(CHECK_EXCESSIVE_POWER_USE_MSG);
            mHandler.sendMessageDelayed(nmsg, mConstants.POWER_CHECK_INTERVAL);
            if (InitProperties.userspace_reboot_in_progress().orElse(false)) {
                UserspaceRebootLogger.noteUserspaceRebootSuccess();
            }
            // Tell anyone interested that we are done booting!
            SystemProperties.set("sys.boot_completed", "1");
```

顺序是**先发 `PHASE_BOOT_COMPLETED`，再置 `sys.boot_completed`**。所以监听阶段的服务跑在属性之前；而 `enableScreenAfterBoot` 还在更后面，两者都不等于「Home 已显示」。

触发时机由 `ensureBootCompleted`（行 5375-5392）控制：`mBooting` 为真时调 `finishBooting`，`!mBooted` 时调 `enableScreenAfterBoot`。坑：开机动画没结束，`finishBooting` 就不执行。「服务都起来了但桌面迟迟不出」多半卡在 bootanimation/SF，不在 AMS。

### 2.6 源码点 4：包扫描是最大固定成本

```java
// frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java 行 1980-1990
            long startTime = SystemClock.uptimeMillis();

            EventLog.writeEvent(EventLogTags.BOOT_PROGRESS_PMS_SYSTEM_SCAN_START,
                    startTime);
            /// M: Add for Mtprof tool
            sMtkSystemServerIns.addBootEvent("Android:PMS_scan_START");

            /// M: Removable system app support
            sPmsExt.initBeforeScan();

            final String bootClassPath = System.getenv("BOOTCLASSPATH");
            final String systemServerClassPath = System.getenv("SYSTEMSERVERCLASSPATH");
```

配合行 1759（`PMS_START`）、2107（`SCAN_END`）、2187（`PMS_READY`），四个点就能切出 PKMS 全段。扫描按目录推进，`InitAppsHelper.scanDirTracedLI`（行 396-410）用 `Trace.traceBegin("scanDir [路径]")` 包住 `installPackagesFromDir`，可在 Perfetto 里按目录聚合。**预置应用数量是线性成本**——这就是「预置白名单」的真正含义：减少开机必须解析的包，而不是让某个 App 优先启动。

### 2.7 源码点 5：首次开机的 dexopt

```java
// frameworks/base/services/core/java/com/android/server/pm/DexOptHelper.java 行 114-135
    public int[] performDexOptUpgrade(List<AndroidPackage> pkgs, boolean showDialog,
            final int compilationReason, boolean bootComplete) {

        int numberOfPackagesVisited = 0;
        int numberOfPackagesOptimized = 0;
        int numberOfPackagesSkipped = 0;
        int numberOfPackagesFailed = 0;
        final int numberOfPackagesToDexopt = pkgs.size();

        for (AndroidPackage pkg : pkgs) {
            numberOfPackagesVisited++;

            boolean useProfileForDexopt = false;

            if ((mPm.isFirstBoot() || mPm.isDeviceUpgrading()) && pkg.isSystem()) {
                // Copy over initial preopt profiles since we won't get any JIT samples for methods
                // that are already compiled.
                File profileFile = new File(getPrebuildProfilePath(pkg));
                // Copy profile if it exists.
                if (profileFile.exists()) {
                    try {
                        if (!mPm.mInstaller.copySystemProfile(profileFile.getAbsolutePath(),
                                pkg.getUid(), pkg.getPackageName(),
                                ArtManager.getProfileName(null))) {
                            Log.e(TAG, "Installer failed to copy system profile!");
```

调用点在行 352-354，编译原因用 `REASON_FIRST_BOOT` / `REASON_BOOT_AFTER_OTA`。**只有首次开机与 OTA 后执行**：二次开机慢别查 dexopt；首次开机慢，它往往是最大单项。`DexOptHelper.java` 行 229-230 的注释还给出了属性名证据（`pm.dexopt.boot`）。

### 2.8 开机耗时分解的测量方法

`boot_progress_*` 的 tag 定义在 `frameworks/base/services/core/java/com/android/server/EventLogTags.logtags` 行 155-170：

| tag | 事件 | 写入点 |
|---|---|---|
| 3010 | `boot_progress_system_run` | SystemServer.run |
| 3060 | `boot_progress_pms_start` | `PackageManagerService.java` 行 1759 |
| 3070 | `boot_progress_pms_system_scan_start` | 行 1982 |
| 3080 | `boot_progress_pms_data_scan_start` | `InitAppsHelper.java` 行 253 |
| 3090 | `boot_progress_pms_scan_end` | `PackageManagerService.java` 行 2107 |
| 3100 | `boot_progress_pms_ready` | 行 2187 |
| 3040 | `boot_progress_ams_ready` | `ActivityManagerService.java` 行 8296 |
| 3050 | `boot_progress_enable_screen` | `ActivityTaskManagerService.java` 行 5747 |

```bash
adb logcat -b events -v epoch -d | grep boot_progress | awk '
/3060/ {pms=$2} /3070/ {scan=$2} /3090/ {scanend=$2}
/3100/ {pmsready=$2} /3040/ {ams=$2} /3050/ {screen=$2}
END {
  printf "扫描启动 %.0f ms\n", (scan-pms)*1000;
  printf "系统扫描 %.0f ms\n", (scanend-scan)*1000;
  printf "扫描到 ready %.0f ms\n", (pmsready-scanend)*1000;
  printf "PMS 到 AMS %.0f ms\n", (ams-pmsready)*1000;
  printf "AMS 到亮屏 %.0f ms\n", (screen-ams)*1000;
}'
```

再抓 trace 看 system_server 内部谁慢（`StartServices`、`startBootstrapServices`、`PhaseActivityManagerReady`）：

```bash
adb shell atrace -t 20 -b 16384 sched freq am wm binder_driver -o /data/local/tmp/boot.trace
adb pull /data/local/tmp/boot.trace
```

最后用 `adb shell dumpsys activity settings | grep boot_time_temp_allowlist_duration` 确认常量是否被 DeviceConfig 改过。

### 2.9 ActivityManagerConstants 默认值（影响开机的部分）

| 常量 | 默认 | 行号 | 影响 |
|---|---|---|---|
| `DEFAULT_MAX_CACHED_PROCESSES` | 32 | `ActivityManagerConstants.java` 行 149 | 缓存进程上限 |
| `DEFAULT_BOOT_TIME_TEMP_ALLOWLIST_DURATION` | 20000 ms | 行 187 | 开机广播临时白名单时长 |
| `DEFAULT_PROCESS_START_ASYNC` | true | 行 178 | 进程启动已异步化 |

`DEFAULT_PROCESS_START_ASYNC=true` 说明 AOSP 已在进程启动侧异步化，再手写线程池收益远小于把服务整体挪走。

### 2.10 结论：三段可优化区

| 区段 | 成本性质 | 手段 | 风险 |
|---|---|---|---|
| PKMS 扫描 | 线性于 APK 数 + IO | 减预置、预编译 | 高，漏包 |
| dexopt | 一次性 CPU | 出厂预编译、改过滤器 | 中，影响首启流畅度 |
| 服务初始化 | 固定 + 厂商私有 | 延迟、裁剪私有逻辑 | 中，依赖链 |
| Home 启动 | 受动画与 SF 影响 | 提前关键画面 | 低，收益有限 |

本 Demo 选「服务延迟」为主方案：改动局部、可回退、可度量；扫描与 dexopt 作为构建期配套。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 依据 | 说明 |
|---|---|---|
| 精确切分阶段 | `EventLogTags.logtags` 行 155-170 | 8 个时间戳 |
| 每段 trace | `SystemServer.java` 行 971、2885 | Perfetto 可看 |
| 控制 MTK 私有初始化 | `mAmsExt.onSystemReady` 行 8228 | 厂商入口 |
| 改变 Home 优先顺序 | `config_startHomeFirstOnBoot` 行 8323 | MTK 开关 |
| 延迟任意 SystemService | `SystemServiceManager.startService` 行 207 | 公开 API |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 让 `systemReady` 提前返回 | 同步执行 `controllersReady` 与 `goingCallback` | 行 8242-8251、8344 |
| 随意并发 `startService` | 去重 Set 非线程安全，异常击穿 SystemServer | 行 243-262 |
| 绕过扫描起应用 | `mProcessesReady` 之前只能起白名单进程 | 行 8290 |
| 让 `sys.boot_completed` 等于可用 | 它在 `finishBooting` 设置，Home 更晚 | 行 5268、5390 |
| 控制开机动画时长 | 属于 bootanimation 与 SF | 不在 AMS |
| 让首次 dexopt 消失 | 只有预编译能省 | `DexOptHelper` 行 128 |

### 3.3 为什么边界在这里

AMS 在开机链路里是「阶段推进器 + 准入闸门」：负责在正确时刻发 `PHASE_*`、打开 `mProcessesReady`、拉起 Home，但不负责服务内部初始化快不快。因此优化只有三条路：减闸门前的活、把活挪到闸门后、减少必须解析的包。任何「让 AMS 自己变快」的改法（例如把 `systemReady` 里的调用异步化）都会破坏服务 ready 顺序契约。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：非关键服务怎么处理

| 方案 | 做法 | 收益 | 风险 | 适用 |
|---|---|---|---|---|
| A. 延迟启动 | 关键路径只留依赖链，其余在 `boot_completed` 后串行起 | 中高 | 调用方拿到 null | 手机、车机 |
| B. 并行启动 | 多服务 `onStart` 丢线程池 | 低 | 高，`startService` 非线程安全 | 不推荐 |
| C. 裁剪初始化 | 把重活挪到首次使用 | 中 | 需逐服务改 | 自有服务 |
| D. 编译期禁用 | 直接去掉服务 | 高 | 功能缺失 | 低配 SKU |

选 **A 为主、C 为辅**。

### 4.2 方案对比二：dexopt 与扫描

| 方案 | 做法 | 首次 | 二次 | 风险 |
|---|---|---|---|---|
| A. 默认 | 默认过滤器 | 慢 | 正常 | 无 |
| B. 出厂预编译 | 构建时生成 odex/vdex | 快 10-30s | 正常 | 镜像变大 |
| C. 降级过滤器 | 首次只 verify | 快 | 首启略卡 | 体验下降 |
| D. 减预置 | 裁掉非必要 APK | 快 | 快 | 产品功能 |

选 **B + D**：只改构建产物与预置清单，不动运行期行为。

### 4.3 选定架构

```mermaid
graph TD
    BOOT[system_server 启动] --> CRIT[关键路径 保持原序]
    BOOT --> WAIT[BootDeferDispatcher 启动]
    WAIT --> POLL[判断 sys.boot_completed]
    POLL -->|未完成且未超时| POLL
    POLL -->|已完成| SERIAL[串行启动延迟服务]
    POLL -->|超时 60s| SERIAL
    SERIAL --> S1[服务 A onStart]
    S1 --> S2[服务 B onStart]
    S2 --> LOG[逐服务耗时日志]
    CRIT --> HOME[Home 首帧]
```

核心：**延迟器本身不进关键路径**，只登记任务；真正启动发生在另一个线程，且等 `sys.boot_completed`。

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| SystemServer | 末尾加一行 | 极低 | 属性关时 return |
| 被延迟服务 | 启动时刻后移 | 依赖方拿不到 | 只延迟无上游依赖者 |
| 内存 | 峰值后移 | 与 Launcher 叠加 | 串行 + 间隔 |
| 开机广播 | 接收者可能依赖服务 | NPE | 关键服务不延迟 |
| 车机安全件 | 误延迟倒车链路 | 严重 | 安全件禁止入列 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.boot_defer` | 0 | 总开关 |
| `persist.sys.ams.demo.boot_defer_list` | 空 | 逗号分隔的 SystemService 全限定类名 |
| `persist.sys.ams.demo.boot_defer_delay_ms` | 3000 | 注册后延迟多久开始轮询 |
| `persist.sys.ams.demo.boot_defer_timeout_ms` | 60000 | 等 `sys.boot_completed` 上限 |
| `persist.sys.ams.demo.boot_defer_gap_ms` | 200 | 服务之间的间隔 |
| `persist.sys.ams.demo.boot_defer_trace` | 0 | 打日志与 trace |

### 5.2 新增 `BootDeferDispatcher.java`

放在 `frameworks/base/services/core/java/com/android/server/BootDeferDispatcher.java`，与 `SystemServer` 同包。

```java
// frameworks/base/services/core/java/com/android/server/BootDeferDispatcher.java
package com.android.server;

import android.content.Context;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Process;
import android.os.SystemClock;
import android.os.SystemProperties;
import android.os.Trace;
import android.text.TextUtils;
import android.util.Slog;

/** 厂商定制：把非关键 SystemService 挪出开机关键路径。属性关闭时零副作用。 */
public final class BootDeferDispatcher {
    private static final String TAG = "BootDefer";
    private static final String PROP_ENABLE = "persist.sys.ams.demo.boot_defer";
    private static final String PROP_LIST = "persist.sys.ams.demo.boot_defer_list";
    private static final String PROP_DELAY = "persist.sys.ams.demo.boot_defer_delay_ms";
    private static final String PROP_TIMEOUT = "persist.sys.ams.demo.boot_defer_timeout_ms";
    private static final String PROP_GAP = "persist.sys.ams.demo.boot_defer_gap_ms";
    private static final String PROP_TRACE = "persist.sys.ams.demo.boot_defer_trace";
    private static final long POLL_INTERVAL_MS = 200L;

    private final SystemServiceManager mManager;
    private final Handler mHandler;
    private final long mDeadlineUptime;
    private int mIndex;
    private String[] mPending = new String[0];

    private BootDeferDispatcher(SystemServiceManager manager) {
        mManager = manager;
        // 后台优先级：不与 Home 启动抢 CPU
        HandlerThread thread = new HandlerThread("boot-defer", Process.THREAD_PRIORITY_BACKGROUND);
        thread.start();
        mHandler = new Handler(thread.getLooper());
        mDeadlineUptime = SystemClock.uptimeMillis()
                + SystemProperties.getInt(PROP_TIMEOUT, 60000);
    }

    /** 唯一入口：SystemServer 在 startOtherServices 末尾调用。 */
    public static void start(SystemServiceManager manager) {
        if (!SystemProperties.getBoolean(PROP_ENABLE, false)) {
            return;
        }
        String list = SystemProperties.get(PROP_LIST, "");
        if (TextUtils.isEmpty(list)) {
            Slog.w(TAG, "boot_defer enabled but list is empty");
            return;
        }
        BootDeferDispatcher d = new BootDeferDispatcher(manager);
        d.mPending = list.split(",");
        d.mHandler.postDelayed(d.mPoll, SystemProperties.getInt(PROP_DELAY, 3000));
        Slog.i(TAG, "scheduled " + d.mPending.length + " deferred services");
    }

    private final Runnable mPoll = new Runnable() {
        @Override
        public void run() {
            boolean booted = "1".equals(SystemProperties.get("sys.boot_completed", "0"));
            boolean expired = SystemClock.uptimeMillis() > mDeadlineUptime;
            if (!booted && !expired) {
                mHandler.postDelayed(this, POLL_INTERVAL_MS);
                return;
            }
            if (expired && !booted) {
                Slog.w(TAG, "sys.boot_completed not set in time, start anyway");
            }
            startNext();
        }
    };

    private void startNext() {
        while (mIndex < mPending.length) {
            String name = mPending[mIndex].trim();
            mIndex++;
            if (TextUtils.isEmpty(name)) {
                continue;
            }
            startOne(name);
            // 串行 + 间隔：避免延迟服务同时初始化造成 CPU/IO 风暴
            mHandler.postDelayed(this::startNext,
                    SystemProperties.getInt(PROP_GAP, 200));
            return;
        }
        Slog.i(TAG, "all deferred services started");
    }

    private void startOne(String className) {
        final boolean trace = SystemProperties.getBoolean(PROP_TRACE, false);
        final long begin = SystemClock.uptimeMillis();
        final String simpleName = className.substring(className.lastIndexOf('.') + 1);
        if (trace) {
            Trace.beginSection("BootDefer " + simpleName);
        }
        try {
            Class<?> clazz = Class.forName(className);
            mManager.startService(clazz.asSubclass(SystemService.class));
            Slog.i(TAG, "started " + simpleName + " in "
                    + (SystemClock.uptimeMillis() - begin) + "ms");
        } catch (Throwable t) {
            // 延迟服务失败不能影响 system_server 存活
            Slog.e(TAG, "failed to start " + className, t);
        } finally {
            if (trace) {
                Trace.endSection();
            }
        }
    }
}
```

逐段说明：

1. **构造段**：用 `HandlerThread` 获得「延迟 + 顺序」两种能力，优先级设为后台，保证 Launcher 抢得到 CPU。
2. **`start` 段**：属性关闭时连线程都不创建，这是可回退的硬要求。
3. **`mPoll` 段**：等 `sys.boot_completed` 比固定 sleep 可靠（由 `finishBooting` 行 5268 设置），同时设 60s 上限。
4. **`startNext` 段**：一次只起一个并留间隔，避免延迟服务把 Launcher 阶段的内存/IO 打满。
5. **`startOne` 段**：`catch (Throwable)` 必须——`startService` 会把 `onStart` 的异常原样抛出，不捕获会打死 system_server。

### 5.3 SystemServer 补丁

```diff
--- a/frameworks/base/services/java/com/android/server/SystemServer.java
+++ b/frameworks/base/services/java/com/android/server/SystemServer.java
@@ -3150,6 +3150,9 @@
         t.traceBegin("StartSystemUI");
         try {
             startSystemUi(context, windowManagerF);
         } catch (Throwable e) {
             reportWtf("starting System UI", e);
         }
         t.traceEnd();
+
+        // 厂商定制：非关键服务延迟启动（persist.sys.ams.demo.boot_defer 控制）
+        BootDeferDispatcher.start(mSystemServiceManager);
 
         t.traceBegin("StartProcessManagerService ");
```

放在这里而不是 `systemReady` 回调里：后者是同步执行，等于加在关键路径；`startSystemUi` 之后已是关键路径末端，此处只是登记任务。

### 5.4 让被延迟的服务「用前可用」

```java
// 调用方标准写法
private static IDeferredService getDeferred() {
    IBinder b = ServiceManager.getService(Context.DEFERRED_SERVICE);
    if (b == null) {
        Slog.w(TAG, "deferred service not ready, fallback");
        return null;   // 降级，而不是崩溃
    }
    return IDeferredService.Stub.asInterface(b);
}
```

三条硬约束：延迟服务必须在 `onStart` 内 `publishBinderService`；调用方判空并降级；延迟清单只包含「无上游依赖」的服务。

### 5.5 构建期配套

```bash
# 1) 查看编译过滤器现状（属性名有 DexOptHelper 行 229-230 注释佐证）
adb shell getprop | grep -E "pm.dexopt|dalvik.vm"
# 2) 统计预置 APK，评估扫描成本
adb shell pm list packages -s | wc -l
# 3) 在 device/<vendor>/<product>/system.prop 中按产品实测结论配置首次编译过滤器
```

具体取值必须用本产品镜像实测「首次开机耗时 + 首启流畅度」，不要照抄网文；默认值不在 AOSP Java 层。

MTK 在关键节点插了 `sMtkSystemServerIns.addBootEvent(...)`（`ActivityManagerService.java` 行 8221、8299；`PackageManagerService.java` 行 1985），做对比时优先复用厂商打点，避免自插桩影响时序。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/BootDeferDispatcher.java` | 新增 | 延迟调度器 |
| `.../server/SystemServer.java` | 修改 | 末尾加一行调用 |

新增类在 `services.core` 的 `com.android.server` 包，随 `services.jar` 编译，不需要改 `Android.bp`。

```bash
source build/envsetup.sh
lunch aosp-userdebug
m services -j16
adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot
```

SELinux：`persist.sys.ams.demo.*` 需给 `system_server` 的 `set_prop` 权限，否则 `setprop` 静默失败：

```bash
adb shell getprop persist.sys.ams.demo.boot_defer
adb logcat -b all | grep avc | grep ams.demo
```

---

## 七、验证方法

### 7.1 基线采集

```bash
adb logcat -b events -c
adb reboot
sleep 45
adb logcat -b events -v epoch -d | grep boot_progress > /tmp/boot_base.txt
```

用 2.8 的 awk 脚本记录 B1-B5。**没有基线就没有优化。**

### 7.2 打开延迟并复测

```bash
adb shell setprop persist.sys.ams.demo.boot_defer 1
adb shell setprop persist.sys.ams.demo.boot_defer_list \
  "com.android.server.display.DisplayManagerService\$Lifecycle"
adb shell setprop persist.sys.ams.demo.boot_defer_trace 1
adb reboot
adb logcat -s BootDefer
```

预期：`scheduled 1 deferred services` → `started DisplayManagerService$Lifecycle in Nms` → `all deferred services started`。

### 7.3 判断「真的变快」而不是「搬走了」

| 检查项 | 命令 | 通过标准 |
|---|---|---|
| 关键路径变短 | 7.1 的 B1-B4 | 有下降 |
| 总开机没变长 | `boot_progress_enable_screen` | 不增加 |
| 延迟服务已起 | 服务自身 dumpsys | running |
| 无新增 ANR | `logcat -b events -d \| grep am_anr` | 不增加 |
| Launcher 首帧 | `logcat -b events \| grep activity_launch_time` | Home 不劣化 |

### 7.4 逐服务耗时与 Perfetto

```bash
adb logcat -s BootDefer | grep "started"
adb shell atrace -t 15 -b 16384 sched freq am wm binder_driver -o /data/local/tmp/boot2.trace
adb pull /data/local/tmp/boot2.trace
```

口径：`started` 的毫秒数是从 `Class.forName` 到 `startService` 返回，包含类加载与 `onStart`，这就是「延迟收益」上限。Perfetto 里看 `startOtherServices` 总宽是否变窄，`BootDefer <服务名>` 是否落在 `sys.boot_completed` 之后。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 开了属性无日志 | SELinux 拒 / 拼写错 | `getprop \| grep ams.demo`；`logcat -b all \| grep avc` | 补 sepolicy，或改 `ro.` 属性重编 |
| scheduled 但无 started | `sys.boot_completed` 未置 1 | `adb shell getprop sys.boot_completed` | 等 60s 超时；查是否卡 bootanimation |
| 服务起了但功能 NPE | 调用方 boot 阶段就取服务 | 崩溃栈看 `ServiceManager.getService` | 移出延迟清单，或加判空 |
| 开机反而更慢 | 延迟服务与 Launcher 抢资源 | Perfetto 看两段是否重叠 | 增大 `gap_ms`，降优先级 |
| system_server 重启 | `onStart` 异常未捕获 | `logcat -b crash` 看 `Failed to start service` | 确认使用 5.2 的 catch 版本 |
| 开机 ANR 增多 | 延迟服务 `onStart` 里同步 binder | `logcat -b events \| grep am_anr` | binder 调用挪到 `onBootPhase` 后 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 依赖链判断错误 | 高 | 延迟被依赖服务导致 NPE | 先做依赖表，灰度只延迟 1 个 |
| 厂商服务不可延迟 | 高 | 隐含顺序 | 只延迟 AOSP 且确认无上游依赖 |
| 首次 dexopt 未优化 | 低 | 只优化了二次开机 | 配套构建期预编译 |

```bash
# 1) 关开关（立即生效）
adb shell setprop persist.sys.ams.demo.boot_defer 0
adb shell setprop persist.sys.ams.demo.boot_defer_list ""
# 2) 验证不再有 BootDefer 日志
adb reboot && adb logcat -s BootDefer
# 3) 彻底回退
adb push <原版>/services.jar /system/framework/ && adb reboot
```

硬要求：属性为 0 时 `start` 第一行 return，不创建线程、不读列表、不打日志。

---

## 十、延伸问答

### Q1：为什么不能在 `startOtherServices` 里直接并发 `startService`？

**考点**：`SystemServiceManager` 的线程安全与异常传播。

**答案**：

- `mServiceClassnames` 去重集合没有同步（`SystemServiceManager.java` 行 245-249），多线程会重复启动或抛并发修改异常。
- `onStart` 的 `RuntimeException` 被原样包装抛出（行 253-260），在 `SystemServer.run` 的 `catch (Throwable)`（行 980-983）里直接终止 system_server。
- 服务之间有隐含顺序：后起服务在 `onStart` 里 `LocalServices.getService` 取前面的服务。

**加分项**：AOSP 自己只用 `PHASE_*` 批量回调控制顺序，从不并发。

### Q2：`sys.boot_completed=1` 代表什么？为什么早于桌面？

**考点**：是否读过 `finishBooting`。

**答案**：

- 它在 `finishBooting` 设置（行 5268），由 `ensureBootCompleted`（行 5375-5392）在 `mBooting` 为真时触发。
- 之前先发 `PHASE_BOOT_COMPLETED`（行 5238），之后才 `enableScreenAfterBoot`（行 5390）。
- 所以它表示「系统服务初始化完成」，不代表 Home 可见。

**加分项**：`boot_progress_enable_screen` 由 `ActivityTaskManagerService.enableScreenAfterBoot` 写入（行 5747），更接近用户感知。

### Q3：首次 40s、二次 12s，差在哪？怎么证明？

**考点**：dexopt 与扫描的区别。

**答案**：

- 首次多出 `performDexOptUpgrade`（`DexOptHelper.java` 行 114），仅在 `isFirstBoot()` 或 `isDeviceUpgrading()` 且系统应用时执行（行 128）。
- 证明：对比两次 `pms_scan_end` → `pms_ready` 区间，首次明显更长，且 `logcat -s PackageManager` 有 dexopt 日志。
- 二次慢要看 `startOtherServices` 内各服务耗时，与 dexopt 无关。

**加分项**：`DexOptHelper.java` 行 229-230 说明 `pm.dexopt.boot` 与 `pm.dexopt.bg-dexopt` 语义不同，改过滤器要分别验证。

### Q4：要求「倒车影像 2s 出图」，AMS 侧能做什么？

**考点**：职责边界。

**答案**：

- 能做：利用 `config_startHomeFirstOnBoot`（行 8323）把关键 Activity 放进优先序列；延迟非关键服务缩短到 `mProcessesReady` 的时间。
- 不能做：摄像头 sensor 上电、HWC 首帧合成、bootanimation 退出时机。
- 拆法：AMS 定「进程与 Activity 尽早可起」指标（B3），显示链路定首帧指标。

**加分项**：常见做法是给倒车影像独立 persistent 进程 + 独立 display，绕开 Launcher 顺序。

---

> **与其它文档的衔接**：AMS 启动机制见 `ams/01`；后台限制对开机广播的影响见 `02_bg_whitelist`；开机阶段卡死见 `03_anr`；进程预热见 `07_preload`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
