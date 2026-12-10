# AMS Demo 07：开机预加载（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13_customization/ActivityManagerService深度定制实战.md` 案例 7 ｜ 机制基础：`ams/01` 启动流程、`ams/06` 进程启动
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK + 厂商车机定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`core/java/com/android/internal/os/ZygoteInit.java`、`services/core/java/com/android/server/pm/InitAppsHelper.java`、`pm/DexOptHelper.java`、`pm/PackageManagerService.java`、`services/java/com/android/server/SystemServer.java`、`core/java/android/app/ActivityThread.java`、`services/core/java/com/android/server/am/ActivityManagerService.java`、`core/java/android/app/ActivityManagerInternal.java`
> 一句话摘要：预加载不是「让 App 提前跑起来」，而是**把「fork 进程 + 加载 dex + 跑 Application.onCreate」这段固定成本，从用户点击那一刻挪到开机后的空闲窗口**；它必然拿开机时间与内存换首次体验，所以必须先量化、再限额。

---

## 一、场景与需求

### 1.1 手机视角：预加载是「用开机时间换第一次点击」

用户对开机的感知是「亮屏到能滑动」，对预加载的感知是「第一次点开相机/地图有多快」。两者抢同一份 CPU、IO、内存。

常见错误是「开机把所有常用 App 都拉起来」，结果是开机动画变长、Launcher 首帧抖动、cached 进程飙升、lmkd 提前开杀——用户既觉得开机慢，又觉得点了还是卡。问题不在方向，而在**没区分「预加载什么」**：

| 对象 | 成本 | 收益 | 结论 |
|---|---|---|---|
| Zygote 类与资源 | 一次性，全体 COW 共享 | 所有 App 启动都快 | AOSP 已做，别动 |
| 包扫描与 dexopt | 线性于 APK 数 + 首启 CPU | 包可解析、首次不解释 | 构建期做，只减不增 |
| 进程 + Application.onCreate | 单次 100-800ms | 省掉进程冷启动 | 只对 1-3 个应用做 |
| 应用内业务类 | 取决于 App | 首帧再省 100-300ms | 需 App 配合 |

### 1.2 车机 / DVR 视角：常驻与预加载必须分开

车机的高频应用是固定的（导航、音乐、倒车、DVR、仪表），预加载命中率接近 100%，但内存与功耗预算更紧，且不允许开机卡顿被用户看到。

| 诉求 | 目标 | 与预加载的关系 |
|---|---|---|
| 挂倒挡 2s 出影像 | ACC ON 到首帧 ≤ 2s | 倒车必须常驻，不能靠预加载 |
| 点火即录制 | DVR 首帧 ≤ 3s | 走 persistent，不走预加载 |
| 导航与音乐秒开 | 首帧 ≤ 800ms / 600ms | 预加载首选与次选 |
| 开机不卡、内存可控 | Launcher 不劣化、增量 ≤ 10% | 延后到 boot_completed + 预算闸门 |

分级结论：**安全件走常驻**（`android:persistent`，由 `startPersistentApps` 拉起，`ActivityManagerService.java` 行 6587）；**体验件走预加载**（开机完成后拉进程，占 cached 档，可被回收）；其余不预加载。

本基线就是车机分支：`ActivityManagerService.java` 行 6594 读 `ro.vendor.systemui.package`，行 6612 给每个 persistent 应用加 1000ms 串行延迟。这就是「常驻应用也要排队，避免同时初始化打爆内存」的现成证据。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 预加载后开机更慢 | `boot_progress_enable_screen` 后移 1-3s | 与 Launcher 抢 CPU/IO |
| 预加载后内存紧张、对象被连夜回收 | 白预加载 | 没有内存闸门 |
| 点了还是慢 / 预热进程活不过 1 分钟 | 进程在但首帧没快，或 `ps` 里找不到 | 只拉进程没预热类；无组件进程 adj=empty |
| 首次开机 40s | 首次 dexopt 在 boot 路径 | `performDexOptUpgrade` |
| 改 `preloadResources` 编译不过 | 找不到方法 | 本基线已无该方法 |

### 1.4 可量化验收指标

| 编号 | 指标 | 口径 | 目标 |
|---|---|---|---|
| P1 | 冷启动 TotalTime | `am start -W`，先 force-stop | 降 ≥ 30% |
| P2 | 首帧 | `wm_activity_launch_time` 事件 30009 | 降 ≥ 200ms |
| P3 | 预热进程存在性 | `ps -A` 查目标进程 | 存在且存活 ≥ 60s |
| P4 | 内存增量 | `dumpsys meminfo` 的 TOTAL PSS | 单应用 ≤ 80MB |
| P5 | 整机可用内存 | `dumpsys meminfo` 的 Free RAM | ≥ 基线 − 200MB |
| P6 | 开机总时长与 Launcher 首帧 | `boot_progress_enable_screen`、30009 | 不劣化 |
| P7 | 预热耗时 | 日志 `preload process cost=` | P95 ≤ 1200ms |

P1 与 P2 必须同时看：`TotalTime` 是应用报告「已显示」，30009 是系统侧打点，二者起止点不同，只有一个下降说明测量有问题。

### 1.5 一句话结论

**先回答「预加载哪个应用、到哪一层、允许多少内存」，再写代码。** 顺序反了，一定做出「开机更慢、点击没快」的负收益版本。

---

## 二、AOSP 原生实现全景

### 2.1 五层预加载地图

```mermaid
graph TD
    ZYG[Zygote preload 类与资源] --> APP[所有应用进程]
    PM[PMS 包扫描 解析 APK] --> DEX[dexopt 编译产物]
    DEX --> APP
    SS[SystemServer 异步预热 WebView 与副 zygote] --> SYS[system_server 自身]
    PER[persistent 应用 开机即拉] --> PROC[常驻进程]
    PRE[厂商预加载 进程与业务类] --> PROC
    PROC --> FIRST[首次点击的首帧]
    APP --> FIRST
```

只有最后一层是「可选加速」，前四层是基础能力。把五层混为一谈，就会写出「在 Zygote 预加载业务类」这种既无效又危险的做法。

### 2.2 端到端时序

```mermaid
sequenceDiagram
    participant INIT as init
    participant ZYG as Zygote
    participant SS as SystemServer
    participant PKMS as PackageManagerService
    participant AMS as ActivityManagerService
    participant APP as 目标应用

    INIT->>ZYG: 启动 zygote
    ZYG->>ZYG: preloadClasses 与 preloadResources
    ZYG->>SS: fork system_server
    SS->>PKMS: startBootstrapServices 扫描包
    PKMS->>PKMS: scanDirTracedLI 逐目录扫描
    PKMS->>PKMS: performDexOptUpgrade 首启或 OTA
    SS->>SS: 异步预热 WebView 与副 zygote
    SS->>AMS: systemReady 打开 mProcessesReady
    AMS->>AMS: startPersistentApps 拉起常驻应用
    AMS->>AMS: finishBooting 置 sys.boot_completed
    AMS-->>APP: 厂商预加载 startProcess
    APP->>APP: makeApplication 与 onCreate
    APP-->>AMS: attachApplication 完成
```

关键顺序：**`sys.boot_completed` 晚于 `startPersistentApps`，厂商预加载必须晚于 `sys.boot_completed`**。本 Demo 全部时序都由此推导。

### 2.3 源码点 1：Zygote preload 是全局共享的第一层

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java 行 164-194
    static void preload(TimingsTraceLog bootTimingsTraceLog) {
        Log.d(TAG, "begin preload");
        bootTimingsTraceLog.traceBegin("BeginPreload");
        beginPreload();
        bootTimingsTraceLog.traceEnd(); // BeginPreload
        bootTimingsTraceLog.traceBegin("PreloadClasses");
        preloadClasses();
        bootTimingsTraceLog.traceEnd(); // PreloadClasses
        bootTimingsTraceLog.traceBegin("CacheNonBootClasspathClassLoaders");
        cacheNonBootClasspathClassLoaders();
        bootTimingsTraceLog.traceEnd(); // CacheNonBootClasspathClassLoaders
        bootTimingsTraceLog.traceBegin("PreloadResources");
        preloadResources();
        bootTimingsTraceLog.traceEnd(); // PreloadResources
        // ... nativePreloadAppProcessHALs 与 maybePreloadGraphicsDriver 略
        preloadSharedLibraries();
        preloadTextResources();
        // Ask the WebViewFactory to do any initialization that must run in the zygote process,
        // for memory sharing purposes.
        WebViewFactory.prepareWebViewInZygote();
        endPreload();
        warmUpJcaProviders();
        Log.d(TAG, "end preload");
```

Zygote 在 fork 出任何进程之前，把类、资源、HAL、图形驱动、共享库、文本资源、WebView 地址空间全部预加载。之后所有应用进程都是 fork，这些内存以 COW 共享，物理内存只算一份。

其中 `preloadClasses` 加载 `/system/etc/preloaded-classes`，`preloadResources` 预加载 drawable 与 color state list，`prepareWebViewInZygote` 预留 WebView JNI 地址空间；这三步任一失败，代价都从「开机一次性」变成「每个应用各自付一遍」。**这一层已是 AOSP 最优解**：往 `preloaded-classes` 塞业务类，会让所有进程多占内存、多花启动时间，是典型负优化。

清单来自 `/system/etc/preloaded-classes`（`ZygoteInit.java` 行 116），由构建期工具按产品实际使用生成，车机与手机不应相同。类加载完还有 `runtime.preloadDexCaches()`（行 370，trace 名 `PreloadDexCaches`）把类、字段、方法的解析结果填进 dex cache，fork 后直接继承——**日志里 `...preloaded N classes in Xms` 只是加载耗时，真实收益在后续每次方法调用**。

### 2.4 源码点 2：preloadResources，以及 ActivityThread 已无 preloadResources

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java 行 445-470
    private static void preloadResources() {
        try {
            mResources = Resources.getSystem();
            mResources.startPreloading();
            if (PRELOAD_RESOURCES) {
                Log.i(TAG, "Preloading resources...");
                long startTime = SystemClock.uptimeMillis();
                TypedArray ar = mResources.obtainTypedArray(
                        com.android.internal.R.array.preloaded_drawables);
                int N = preloadDrawables(ar);
                ar.recycle();
                Log.i(TAG, "...preloaded " + N + " resources in "
                        + (SystemClock.uptimeMillis() - startTime) + "ms.");
                startTime = SystemClock.uptimeMillis();
                ar = mResources.obtainTypedArray(
                        com.android.internal.R.array.preloaded_color_state_lists);
                N = preloadColorStateLists(ar);
                ar.recycle();
```

清单来自 `preloaded_drawables` 与 `preloaded_color_state_lists` 两个数组，同样构建期生成；行 459-462 还有 MTK 的 `addBootEvent` 打点，做开机分解可直接复用。

**必须纠正的旧结论**：很多资料写「改 `ActivityThread.preloadResources` / `preloadClass`」。本基线实测：

```bash
ssh aosp-host "grep -n 'preloadResources\|preloadClass\|preloadDrawables' \
  ~/aosp/frameworks/base/core/java/android/app/ActivityThread.java"   # 输出为空
```

即 **`ActivityThread` 在本基线已无这三个符号**，资源预加载全部收敛到 `ZygoteInit.preloadResources`。按旧资料改，连编译都过不了。

`ActivityThread` 里与界面首帧直接相关的预热只剩 `HardwareRenderer.preload()`（行 3842，位于 `handleLaunchActivity` 行 3821 内），这是每个进程首次启动硬件加速 Activity 的固定成本，也是「只拉进程不预热渲染」首帧依然慢的原因之一。

### 2.5 源码点 3：包扫描是线性成本，入口已不在 PMS

```java
// frameworks/base/services/core/java/com/android/server/pm/InitAppsHelper.java 行 396-410
    @GuardedBy({"mPm.mInstallLock", "mPm.mLock"})
    public void scanDirTracedLI(File scanDir, List<File> frameworkSplits,
            int parseFlags, int scanFlags,
            PackageParser2 packageParser, ExecutorService executorService) {
        Trace.traceBegin(TRACE_TAG_PACKAGE_MANAGER, "scanDir [" + scanDir.getAbsolutePath() + "]");
        try {
            if ((scanFlags & SCAN_AS_APK_IN_APEX) != 0) {
                // when scanning apk in apexes, we want to check the maxSdkVersion
                parseFlags |= PARSE_APK_IN_APEX;
            }
            mInstallPackageHelper.installPackagesFromDir(scanDir, frameworkSplits, parseFlags,
                    scanFlags, packageParser, executorService);
        } finally {
            Trace.traceEnd(TRACE_TAG_PACKAGE_MANAGER);
        }
    }
```

同样要纠正：本基线执行 `grep -n 'performDexOptUpgrade\|scanDirTracedLI' PackageManagerService.java` **输出为空**，两者已分别迁移到 `InitAppsHelper` 行 396 与 `DexOptHelper` 行 114。PMS 只留四个开机打点：行 1759 `PMS_START`、1982 `SYSTEM_SCAN_START`、2107 `SCAN_END`、2187 `PMS_READY`，四点即可切出扫描全段。

扫描是 `scanDir` 粒度 trace，可在 Perfetto 按 `/system/app`、`/system/priv-app`、`/product/app`、`/vendor/app`、`/data/app` 聚合。**预置 APK 数是线性成本**，所以「减预置」永远比「预加载某个 App」有效。

### 2.6 源码点 4：dexopt 只在首启与 OTA 跑

```java
// frameworks/base/services/core/java/com/android/server/pm/DexOptHelper.java 行 114-131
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
```

调用前置条件在行 339-341：`!causeUpgrade && !causeFirstBoot` 直接 return，所以**二次开机慢不要查 dexopt**。真实调用在行 353-355，编译原因用 `REASON_FIRST_BOOT` / `REASON_BOOT_AFTER_OTA`；过滤器由属性控制，行 229-231 的注释直接给出了 `pm.dexopt.boot=speed-profile` 与 `bg-dexopt` 行为不同的证据。

| 过滤器 | 首次执行 | 首启耗时 | 空间 | 适用 |
|---|---|---|---|---|
| `verify` | 最慢，解释执行 | 最快 | 最小 | 低配应急 |
| `quicken` | 中 | 中 | 小 | AOSP 折中 |
| `speed-profile` | 快，热点已编译 | 中 | 中 | 出厂带 profile |
| `speed` | 最快 | 最慢 | 最大 | 关键系统应用单独指定 |

**dexopt 是「构建期/首启一次性」杠杆，不属于运行期预加载。** 混在一起，会让「开机慢」和「点击慢」互相甩锅。

### 2.7 源码点 5：SystemServer 自己也在异步预热

```java
// frameworks/base/services/java/com/android/server/SystemServer.java 行 2904-2918
            // No dependency on Webview preparation in system server. But this should
            // be completed before allowing 3rd party
            final String WEBVIEW_PREPARATION = "WebViewFactoryPreparation";
            Future<?> webviewPrep = null;
            if (!mOnlyCore && mWebViewUpdateService != null) {
                webviewPrep = SystemServerInitThreadPool.submit(() -> {
                    Slog.i(TAG, WEBVIEW_PREPARATION);
                    TimingsTraceAndSlog traceLog = TimingsTraceAndSlog.newAsyncLog();
                    traceLog.traceBegin(WEBVIEW_PREPARATION);
                    ConcurrentUtils.waitForFutureNoInterrupt(mZygotePreload, "Zygote preload");
                    mZygotePreload = null;
                    mWebViewUpdateService.prepareWebViewInSystemServer();
                    traceLog.traceEnd();
                }, WEBVIEW_PREPARATION);
            }
```

这段示范了 AOSP 的「预加载三原则」，本 Demo 全部照抄：**不阻塞主线程**（丢 `SystemServerInitThreadPool`）、**有依赖门**（先等 `mZygotePreload`）、**有边界**（`!mOnlyCore` 且服务存在）。

副 zygote 预加载在行 1508-1521，调用 `Process.ZYGOTE_PROCESS.preloadDefault(abis32[0])`（`ZygoteProcess.java` 行 1298）。zygote 侧 WebView 只预留地址空间：`WebViewFactory.prepareWebViewInZygote`（行 540-547）在 `try` 里调 `reserveAddressSpaceInZygote`，`catch (Throwable)` 只记日志——**预加载代码永远不能把宿主搞挂**，本 Demo 每个 `catch` 都源于此。

### 2.8 源码点 6：一次冷启动到底花在哪

```java
// frameworks/base/core/java/android/app/ActivityThread.java 行 6786-6818
        Application app;
        final StrictMode.ThreadPolicy savedPolicy = StrictMode.allowThreadDiskWrites();
        final StrictMode.ThreadPolicy writesAllowedPolicy = StrictMode.getThreadPolicy();
        try {
            // If the app is being launched for full backup or restore, bring it up in
            // a restricted environment with the base application class.
            app = data.info.makeApplicationInner(data.restrictedBackupMode, null);

            // Propagate autofill compat state
            app.setAutofillOptions(data.autofillOptions);

            // Propagate Content Capture options
            app.setContentCaptureOptions(data.contentCaptureOptions);
            sendMessage(H.SET_CONTENT_CAPTURE_OPTIONS_CALLBACK, data.appInfo.packageName);

            mInitialApplication = app;
            // ... updateHttpProxy 与 autofill 选项同步略
            // don't bring up providers in restricted mode; they may depend on the
            // app's custom Application class
            if (!data.restrictedBackupMode) {
                if (!ArrayUtils.isEmpty(data.providers)) {
                    installContentProviders(app, data.providers);
                }
            }
```

入口是 `handleBindApplication`（行 6522）。这段是进程冷启动的全部固定成本：`makeApplicationInner` 反射构造 Application 并执行 `attachBaseContext`，`installContentProviders` 依次 `onCreate` 所有 Provider，最后行 6831 `mInstrumentation.callApplicationOnCreate(app)` 执行 `Application.onCreate`。

分解口径：fork 与 specialize 10-40ms（不可预加载）；绑定 Application 20-60ms、`makeApplicationInner` 10-50ms、Provider onCreate 0-300ms、`Application.onCreate` 10-500ms（以上可预加载）；Activity 创建与首帧 100-800ms（只能部分预热）。

**预加载只能吃掉前五段的一部分**。若 App 在 `Application.onCreate` 里发网络请求，预加载只是把这段提前，首帧仍要等。

### 2.9 源码点 7：AOSP 自带的「预加载」是 persistent 应用

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 6590-6610
        synchronized (this) {
            try {
                final List<ApplicationInfo> apps = AppGlobals.getPackageManager()
                        .getPersistentApplications(STOCK_PM_FLAGS | matchFlags).getList();
                final String vendorSystemUI = SystemProperties.get("ro.vendor.systemui.package", "com.vendor.systemui");
                for (ApplicationInfo app : apps) {
                    if (!"android".equals(app.packageName)) {
                        //20260205 Modify by Joey. Let vendor SystemUI start direct. {@
                        if (!TextUtils.isEmpty(vendorSystemUI) && vendorSystemUI.equals(app.packageName)) {
                            synchronized (ActivityManagerService.this) {
                            final ProcessRecord proc = addAppLocked(
                                    app, null, false, null /* ABI override */,
                                    ZYGOTE_POLICY_FLAG_BATCH_LAUNCH);
                                if (proc != null) {
                                    proc.mProfile.addHostingComponentType(
                                            HOSTING_COMPONENT_TYPE_PERSISTENT);
                                }
                            }
                            continue;
                        }
```

这是车机分支的真实定制：**厂商 SystemUI 直接起，其余 persistent 应用走行 6612 的 `postDelayed(..., 1000)` 串行排队**。它解决「多个常驻应用同时初始化导致峰值内存爆掉」，代价是最后一个晚 1s 起。**串行 + 间隔不是保守，而是必需**，本 Demo 的 `gap_ms` 就来自这里。

被调用的底层入口是 `ActivityManagerInternal.startProcess`（声明在 `frameworks/base/core/java/android/app/ActivityManagerInternal.java` 行 483），AMS 实现在 `ActivityManagerService.java` 行 17521-17541：加锁后调 `startProcessLocked(processName, info, knownToBeDead, 0, new HostingRecord(hostingType, hostingName, isTop), ZYGOTE_POLICY_FLAG_LATENCY_SENSITIVE, false, false)`。

**这是本 Demo 唯一需要新增调用的系统 API**：不改 AMS 逻辑，只从外部调用既有 internal 接口，比「在 AMS 里塞 preload 方法」风险低一个数量级。`hostingType` 会进入 `am_proc_start`（事件 30014）的 `Type` 字段，便于日志过滤；Statsd 对未知字符串走 `default`，映射为 `HOSTING_TYPE_UNKNOWN`（`HostingRecord.java` 行 266-267）。

测量口径固定为：`收益 = T_baseline 冷启动 TotalTime − T_preload 冷启动 TotalTime`，`代价 = boot_progress_enable_screen 偏移 + 预加载进程 PSS 增量`；每用例 5 次取中位数并剔除第一次。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 依据 | 说明 |
|---|---|---|
| 全局类与资源预热 | `ZygoteInit.java` 行 164-194 | fork 前完成，全体共享 |
| 构建期 dexopt | `DexOptHelper.java` 行 114、353 | 首启/OTA 编译 |
| 扫描 trace 与系统侧异步预热 | `InitAppsHelper.java` 行 399、`SystemServer.java` 行 2909 | Perfetto 可聚合 |
| 常驻拉起与外部拉进程 | `ActivityManagerService.java` 行 6587、`ActivityManagerInternal.java` 行 483 | 一个给 persistent，一个给预加载 |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 在 `ActivityThread` 加 `preloadResources`、在 PMS 找 `scanDirTracedLI` | 均已迁移 | 两处 grep 为空 |
| 让预热进程永久存活 | 无组件即 empty 档 | adj 由组件决定 |
| 只拉进程就加快首帧 | 还取决于 Activity 与渲染 | `ActivityThread.java` 行 3839-3844 |
| 绕过后台启动限制 | 仍走 `ActiveServices` 校验 | 见 `demos/05` |
| 跳过 `Application.onCreate`、消除首次 dexopt | attach 即执行、只能构建期预编译 | `ActivityThread.java` 行 6831、`DexOptHelper.java` 行 128 |

### 3.3 为什么边界在这里

AMS 只是「进程工厂 + 准入闸门」：能按包名 fork 进程并 attach，但**不能替应用决定加载哪些类**，也不能让无组件进程长期占内存。因此厂商只有三个自由度：**选谁**（包名）、**选何时**（boot_completed 之后）、**选保持多久**（绑定或放任回收）。

任何声称「预加载后应用永久常驻」的方案，实质都是 `persistent` 或 `maxAdj`，属于 `demos/05`，不是预加载。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：预加载做到哪一层

| 方案 | 做法 | 收益 | 风险 | 适用 |
|---|---|---|---|---|
| A. 只拉进程 | `startProcess` | 省 fork 与 Application 初始化 | 可能很快被回收 | 全部白名单 |
| B. 进程 + 绑定服务 | `bindServiceAsUser` | 进程保持 SERVICE 档，可预热业务类 | 需 App 配合 | 导航、音乐 |
| C. 进程 + 预取 Provider | `acquireContentProviderClient` | 触发 Provider 初始化 | Provider 可能做重活 | 有 Provider 的应用 |
| D. 改 persistent | `android:persistent` | 永久在场 | 不可回收，需系统签名 | 安全件 |

选 **A 为默认、B 为增强**；C 个别补充；D 不用于体验件。

### 4.2 方案对比二：挂点选哪

| 挂点 | 时机 | 优点 | 缺点 | 结论 |
|---|---|---|---|---|
| `systemReady` lambda 内 | AMS ready | 早 | 同步链，直接加在关键路径 | 禁止 |
| `finishBooting` 内 | boot_completed 前后 | 语义清晰 | 仍在主线程，需另起线程 | 可用 |
| `startOtherServices` 末尾 | 服务都起完 | 改动最小 | 需自己等 boot_completed | 本 Demo |
| App 侧 `BOOT_COMPLETED` | 广播投递后 | 不改 framework | 易受厂商广播策略影响 | 备选 |

### 4.3 选定架构

```mermaid
graph TD
    SS[SystemServer startOtherServices] --> REG[BootPreloadDispatcher.start]
    REG -->|属性关闭| NOP[直接 return 零副作用]
    REG -->|属性开启| TH[HandlerThread boot-preload]
    TH --> POLL[轮询 sys.boot_completed 与截止时间]
    POLL -->|未完成且未超时| POLL
    POLL -->|已完成或超时| GATE[内存闸门检查]
    GATE -->|内存不足| SKIP[跳过并记日志]
    GATE -->|内存充足| ONE[逐个 startProcess]
    ONE --> BIND[可选绑定预热]
    BIND --> LOG[记录耗时与 PSS]
    LOG --> GAP[间隔 gap_ms 后下一个]
```

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| SystemServer 与 AMS | 加一行调用，AMS 零改动 | 极低 | 属性关立即 return |
| 内存 | 预热进程常驻 cached | 中 | 闸门 + 包数量 ≤ 3 |
| 开机时长 | 与 Launcher 抢资源 | 中 | boot_completed + 延迟 + 间隔 |
| 目标应用与统计 | 多一次进程启动、多出 preload 类型 | 低 | `onCreate` 需幂等；类型便于识别 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.preload` | 0 | 总开关 |
| `persist.sys.ams.demo.preload_pkgs` | 空 | 逗号分隔包名 |
| `persist.sys.ams.demo.preload_delay_ms` | 8000 | boot_completed 后再等多久 |
| `persist.sys.ams.demo.preload_timeout_ms` | 90000 | 等 boot_completed 上限 |
| `persist.sys.ams.demo.preload_gap_ms` | 1500 | 应用之间的间隔 |
| `persist.sys.ams.demo.preload_min_avail_mb` | 800 | 低于该可用内存则跳过 |

### 5.2 新增 `BootPreloadDispatcher.java`

放 `frameworks/base/services/core/java/com/android/server/BootPreloadDispatcher.java`，与 `SystemServer` 同包。

```java
// frameworks/base/services/core/java/com/android/server/BootPreloadDispatcher.java
package com.android.server;

import android.app.ActivityManager;
import android.app.ActivityManagerInternal;
import android.content.ComponentName;
import android.content.Context;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Process;
import android.os.SystemClock;
import android.os.SystemProperties;
import android.os.UserHandle;
import android.text.TextUtils;
import android.util.Slog;

/** 厂商定制：开机完成后预热白名单应用。属性关闭零副作用，永不阻塞主线程。 */
public final class BootPreloadDispatcher {
    private static final String TAG = "BootPreload";
    private static final String PROP_ENABLE = "persist.sys.ams.demo.preload";
    private static final String PROP_PKGS = "persist.sys.ams.demo.preload_pkgs";
    private static final String PROP_DELAY = "persist.sys.ams.demo.preload_delay_ms";
    private static final String PROP_TIMEOUT = "persist.sys.ams.demo.preload_timeout_ms";
    private static final String PROP_GAP = "persist.sys.ams.demo.preload_gap_ms";
    private static final String PROP_MIN_AVAIL = "persist.sys.ams.demo.preload_min_avail_mb";
    // 自定义 hosting 类型：会写进 am_proc_start 事件，便于日志过滤
    private static final String HOSTING_TYPE = "preload";
    private static final long POLL_INTERVAL_MS = 500L;

    private final Context mContext;
    private final ActivityManagerInternal mAmInternal;
    private final Handler mHandler;
    private final long mDeadlineUptime;
    private final int mUserId;
    private final int mMinAvailMb;
    private String[] mPending = new String[0];
    private int mIndex;

    private BootPreloadDispatcher(Context context) {
        mContext = context;
        mAmInternal = LocalServices.getService(ActivityManagerInternal.class);
        mUserId = ActivityManager.getCurrentUser();
        mMinAvailMb = SystemProperties.getInt(PROP_MIN_AVAIL, 800);
        // 后台优先级：不与 Launcher 抢 CPU
        HandlerThread thread = new HandlerThread("boot-preload", Process.THREAD_PRIORITY_BACKGROUND);
        thread.start();
        mHandler = new Handler(thread.getLooper());
        mDeadlineUptime = SystemClock.uptimeMillis()
                + SystemProperties.getInt(PROP_TIMEOUT, 90000);
    }

    /** 唯一入口：SystemServer 在 startOtherServices 末尾调用。 */
    public static void start(Context context) {
        if (!SystemProperties.getBoolean(PROP_ENABLE, false)) {
            return;   // 属性关闭：不建线程、不读列表、不打日志
        }
        String list = SystemProperties.get(PROP_PKGS, "");
        if (TextUtils.isEmpty(list)) {
            Slog.w(TAG, "preload enabled but pkg list is empty");
            return;
        }
        BootPreloadDispatcher d = new BootPreloadDispatcher(context);
        if (d.mAmInternal == null) {
            Slog.w(TAG, "ActivityManagerInternal not ready, skip preload");
            return;
        }
        d.mPending = list.split(",");
        d.mHandler.postDelayed(d.mPoll, SystemProperties.getInt(PROP_DELAY, 8000));
        Slog.i(TAG, "scheduled " + d.mPending.length + " packages");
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
                Slog.w(TAG, "sys.boot_completed not set in time, preload anyway");
            }
            preloadNext();
        }
    };

    private void preloadNext() {
        while (mIndex < mPending.length) {
            String pkg = mPending[mIndex].trim();
            mIndex++;
            if (TextUtils.isEmpty(pkg)) {
                continue;
            }
            preloadOne(pkg);
            mHandler.postDelayed(this::preloadNext,
                    SystemProperties.getInt(PROP_GAP, 1500));
            return;   // 串行：一次只处理一个
        }
        Slog.i(TAG, "all preload tasks finished");
    }

    private void preloadOne(String pkg) {
        final long begin = SystemClock.uptimeMillis();
        try {
            if (!hasMemoryBudget()) {
                Slog.w(TAG, "skip " + pkg + " due to low memory");
                return;
            }
            ApplicationInfo info = mContext.getPackageManager().getApplicationInfoAsUser(
                    pkg, 0 /* flags */, UserHandle.of(mUserId));
            String processName = TextUtils.isEmpty(info.processName)
                    ? info.packageName : info.processName;
            mAmInternal.startProcess(processName, info, true /* knownToBeDead */,
                    false /* isTop */, HOSTING_TYPE, (ComponentName) null);
            Slog.i(TAG, "preload process " + processName + " cost="
                    + (SystemClock.uptimeMillis() - begin) + "ms");
        } catch (PackageManager.NameNotFoundException e) {
            Slog.w(TAG, "package not found: " + pkg);
        } catch (Throwable t) {
            // 预热失败绝不能影响 system_server 存活
            Slog.e(TAG, "preload failed: " + pkg, t);
        }
    }

    /** 内存闸门：可用内存不足时跳过，避免把 Launcher 挤进低内存。 */
    private boolean hasMemoryBudget() {
        ActivityManager.MemoryInfo mi = new ActivityManager.MemoryInfo();
        try {
            mContext.getSystemService(ActivityManager.class).getMemoryInfo(mi);
        } catch (Throwable t) {
            return false;   // 查询失败按无预算处理，保守
        }
        long availMb = mi.availMem / (1024 * 1024);
        return !mi.lowMemory && availMb >= mMinAvailMb;
    }
}
```

### 5.3 可选扩展：绑定 warmup 服务

若目标应用愿意配合，可把「只拉进程」升级为「拉进程 + 预热业务类」：在 `preloadOne` 成功后用 `mContext.bindServiceAsUser(new Intent("com.vendor.action.PRELOAD_WARMUP").setPackage(pkg), conn, Context.BIND_AUTO_CREATE | Context.BIND_NOT_FOREGROUND, UserHandle.of(mUserId))`（`Context.java` 行 3713 的 @hide API）绑定它声明的 warmup 服务，在 `onServiceConnected` 里延迟若干秒后 `unbindService`。应用侧只在该服务 `onCreate` 里做 `Class.forName` 类预热，服务须 `exported` 且加签名级权限。绑定期进程处于 SERVICE 档，解绑后仍会回落——**这是「稳一点」，不是「常驻」**。本 Demo 主代码只实现第一层，此段为扩展说明。

### 5.4 SystemServer 补丁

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
+        // 厂商定制：开机完成后预热白名单应用（persist.sys.ams.demo.preload 控制）
+        BootPreloadDispatcher.start(mSystemContext);
 
         t.traceBegin("StartProcessManagerService ");
```

放 `startSystemUi` 之后而非 `systemReady` 的 lambda 里：后者是同步执行链，加进去就是加在关键路径。

### 5.5 逐段说明与预算算法

1. **构造段**：`HandlerThread` 提供「延迟 + 串行」，优先级 `THREAD_PRIORITY_BACKGROUND`，保证 Launcher 抢得到 CPU；`mUserId` 取当前用户，避免给错误用户拉进程。
2. **`start` 段**：属性关闭时第一行 return，不建线程、不读列表——这是可回退的硬要求。
3. **`mPoll` 段**：等 `sys.boot_completed`（由 `ActivityManagerService.finishBooting` 行 5268 设置），并设 90s 上限，比固定 sleep 可靠。
4. **`preloadNext` 段**：一次只处理一个，处理完再 `postDelayed` 下一个，与 `startPersistentApps` 行 6612 的 1000ms 串行延迟同源。
5. **`preloadOne` 段**：`getApplicationInfoAsUser` 用 `PackageManager.java` 行 5489 的 SystemApi 重载，系统 uid 具备 `INTERACT_ACROSS_USERS`；随后调 `startProcess`。
6. **`hasMemoryBudget` 段**：`ActivityManager.getMemoryInfo`（`ActivityManager.java` 行 2910）给出系统级可用内存与 `lowMemory`；查询异常按无预算处理，宁可少预加载。

预算算法（可演算）：

```text
可用预算 = availMem − lowMemoryThreshold；预加载上限 = 可用预算 × 10%
可预加载个数 = floor(预加载上限 / 单应用 PSS)
示例：availMem 1600MB − 300MB = 1300MB → 上限 130MB → 单应用 55MB 时最多 2 个
```

这就是 `min_avail_mb` 默认 800 的原因：低于 800MB 时任何预加载都可能把系统推到 lowMemory，触发 lmkd 反杀，最终「预加载的和正在用的同归于尽」。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/BootPreloadDispatcher.java` | 新增 | 预加载调度器 |
| `.../server/SystemServer.java` | 修改 | 末尾加一行调用 |
| `packages/apps/VendorNav` | 可选 | warmup 服务 |

`BootPreloadDispatcher` 在 `services.core` 的 `com.android.server` 包内，随 `services.jar` 编译，**不需要改 `Android.bp`**；`LocalServices` 与 `ActivityManagerInternal` 均在同模块可见。

```bash
source build/envsetup.sh
lunch aosp-userdebug
m services -j16
adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot

# warmup 服务侧
mmma packages/apps/VendorNav -j16
adb push out/target/product/aosp/system/app/VendorNav/VendorNav.apk /system/app/VendorNav/
```

SELinux 检查：`adb shell getprop persist.sys.ams.demo.preload`，以及 `adb logcat -b all | grep avc | grep ams.demo`。本 Demo 只读属性，`system_server` 需 `get_prop` 权限；若后续要写属性还需 `set_prop`。

---

## 七、验证方法

### 7.1 基线采集

```bash
adb shell am force-stop com.vendor.nav
adb shell am start -W -n com.vendor.nav/.MainActivity   # 记 TotalTime，5 次取中位数
adb shell dumpsys meminfo com.vendor.nav | grep -E "TOTAL|Native Heap"
adb logcat -b events -v epoch -d | grep boot_progress_enable_screen
```

### 7.2 打开预加载并复测

```bash
adb shell setprop persist.sys.ams.demo.preload 1
adb shell setprop persist.sys.ams.demo.preload_pkgs "com.vendor.nav"
adb reboot
adb logcat -s BootPreload
```

预期日志：`scheduled 1 packages` → `preload process com.vendor.nav cost=NNNms` → `all preload tasks finished`。

```bash
adb shell ps -A | grep com.vendor.nav
adb shell dumpsys activity processes | grep -A15 com.vendor.nav
adb shell cat /proc/$(adb shell pidof com.vendor.nav)/oom_score_adj
```

预期：进程存在且 `curAdj` 在 empty/cached 档——说明它是「可回收的预热」，不是常驻。

### 7.3 判断「真的变快」而不是「搬走了」

| 检查项 | 命令 | 通过标准 |
|---|---|---|
| 冷启动变快 | `am start -W` | `TotalTime` 降 ≥ 30% |
| 首帧变快 | `logcat -b events \| grep wm_activity_launch_time` | 目标应用下降 |
| 开机与 Launcher 没劣化 | `boot_progress_enable_screen`、30009 事件 | 偏移 ≤ +300ms |
| 内存没爆 | `dumpsys meminfo` 的 Free RAM | ≥ 基线 − 200MB |
| 预热可识别 | `logcat -b events \| grep am_proc_start \| grep preload` | 出现 `Type=preload` |

### 7.4 数据口径

- `TotalTime`：从 `startActivity` 到应用报告首帧绘制完成，单位 ms，比较统一用它；`wm_activity_launch_time`（30009，`wm/EventLogTags.logtags` 行 24）是系统侧打点，起止点不同，**只做趋势对比**。
- `am_proc_start`（30014）字段顺序 `User, PID, UID, Process Name, Type, Component`（`am/EventLogTags.logtags` 行 25）；内存用 `TOTAL PSS`；开机指标基于 `uptimeMillis`，可直接相减。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 无 `BootPreload` 日志 | 属性没生效 / 拼写错 | `getprop \| grep preload` | 核对 `persist.` 命名空间 |
| `scheduled` 但无 `preload process` | `sys.boot_completed` 为 0 | `getprop sys.boot_completed` | 查开机动画是否卡住，等 90s 超时 |
| 有日志但进程不存在 | 拉起后立刻被回收 | `dumpsys activity processes` 看 curAdj | 正常；要常驻改用 `demos/05` |
| `package not found` | 包名/用户错 | `pm list packages \| grep 名字` | 修正包名，确认用户 |
| 首帧没变快 | 只拉进程未预热类 | 对比 `Application.onCreate` 耗时 | 按 5.3 做绑定预热 + App 实现 warmup |
| 开机变慢 / 内存告警 | 与 Launcher 重叠、闸门阈值过低 | Perfetto 看重叠、`dumpsys meminfo` | 增大 `delay_ms`、`gap_ms`，提高 `min_avail_mb` |
| `avc denied` | 无 `get_prop` | `logcat -b all \| grep avc` | 补 sepolicy |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 开机变慢 | 中 | 与 Launcher 抢 IO/CPU | boot_completed + 延迟 + 串行 |
| 内存挤占 | 高 | 预热进程占满 cached | 闸门 + 包数量 ≤ 3 |
| 预热对象被反杀 | 低 | empty 档被回收 | 接受，或改用绑定 |
| App `onCreate` 不幂等、跨用户拉错进程 | 中 | 二次初始化异常；`mUserId` 取值 | 上线前确认幂等，固定当前用户 |
| 属性跨 OTA 残留 | 低 | 新版仍生效 | 版本化配置，默认 0 |

```bash
adb shell setprop persist.sys.ams.demo.preload 0
adb shell setprop persist.sys.ams.demo.preload_pkgs ""
adb reboot
adb logcat -s BootPreload   # 预期无任何输出
```

属性为 0 时 `start` 第一行 return，不创建线程、不占资源，行为与未定制一致。

---

## 十、延伸问答

### Q1：为什么不能在 `ActivityThread` 里加 `preloadResources`？

**考点**：是否读过本基线源码。

**答案**：

- 本基线 `ActivityThread.java` 中 `preloadResources` / `preloadClass` / `preloadDrawables` 全部不存在（grep 为空）；资源预加载已收敛到 `ZygoteInit.preloadResources`（行 445），清单来自 `preloaded_drawables` 与 `preloaded_color_state_lists`。
- `ActivityThread` 里与首帧相关的预热只剩 `HardwareRenderer.preload()`（行 3842），发生在 Activity 启动时。

**加分项**：追问「App 启动时资源初始化在哪」，答 `ResourcesManager` 与 `LoadedApk`，不在此处。

### Q2：预加载一个应用，到底省了哪几段？

**考点**：冷启动分解。

**答案**：

- 省 fork/specialize（10-40ms）、`handleBindApplication`（行 6522）、`makeApplicationInner`（行 6792）、Provider `onCreate`（行 6816）、`Application.onCreate`（行 6831）。
- 不省 Activity 创建与首帧渲染（行 3821 起），只能靠 `HardwareRenderer.preload`（行 3842）与 App 自身优化；因此「预加载后还是慢」通常说明瓶颈在 Activity 创建或业务首屏。

**加分项**：若 `Application.onCreate` 里有网络请求，预加载只把这段提前，首帧仍要等。

### Q3：为什么 dexopt 不能算作「预加载」？

**考点**：机制边界。

**答案**：

- 只在 `isFirstBoot()` 或 `isDeviceUpgrading()` 时执行（`DexOptHelper.java` 行 339-341、353-355），属首启一次性行为；它改变「字节码是否已编译」，不改变「进程是否已存在」。
- 收益体现在方法执行而非进程启动，所以二次开机慢与 dexopt 无关，查它只会浪费时间。

**加分项**：`pm.dexopt.boot` 与 `pm.dexopt.bg-dexopt` 语义不同（行 229-231），改过滤器要分别验证首启与后台编译。

### Q4：预热进程为什么活不久？怎么让它稳一点？

**考点**：adj 与组件。

**答案**：

- 只 `startProcess` 不启动组件，进程没有组件持有者，adj 落到 empty/cached，LMKD 随时可回收。
- 想稳就绑定服务：`bindServiceAsUser` 期间进程约 SERVICE 档，比 empty 稳，但仍不是常驻。
- 真正常驻要 `persistent` + `maxAdj`，属 `demos/05` 方案。

**加分项**：给预热进程设 `maxAdj=-700` 是常见错误——把「可放弃的预热」变成「不可回收」，与设计初衷矛盾。

### Q5：车机上预加载应选几个应用？依据是什么？

**考点**：工程取舍。

**答案**：

- 依据内存预算：`上限 = 可用预算 × 10%`，个数 = 上限 / 单应用 PSS；4GB 车机、单应用 55MB 时约 2 个。选择标准是「开机后必然被点击」：导航、音乐；倒车与 DVR 是安全件，走 persistent，不占名额。
- 必须串行 + 间隔，参考 `startPersistentApps` 行 6612 对每个 persistent 应用延迟 1000ms 的做法。

**加分项**：用命中率加权——预热 5 个但用户只用 1 个，等于用 5 份内存换 1 份体验。

---

> **与其它文档的衔接**：开机阶段分解见 `demos/01_boot_opt`；常驻与 maxAdj 见 `demos/05_process_keepalive`；后台启动限制见 `demos/02_bg_whitelist`；进程启动链路见 `ams/06`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
