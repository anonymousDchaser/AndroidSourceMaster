# ContentProvider 管理（功能⑤）

> 导航：[总目录](../../README.md) · [AMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录
> 核心文件：
> - `frameworks/base/services/core/java/com/android/server/am/ContentProviderHelper.java`（1899 行）
> - `ContentProviderRecord.java` / `ContentProviderConnection.java` / `ProviderMap.java`
> - `ActivityManagerService.java`
> - `frameworks/base/core/java/android/app/ActivityThread.java`（8039 行）
> - `frameworks/base/core/java/android/app/ContextImpl.java`
> - `frameworks/base/core/java/android/content/ContentResolver.java`
> - `frameworks/base/core/java/android/content/ContentProvider.java`
>
> **一句话摘要**：ContentProvider 是「AMS 托管的、按 authority 索引的、带 stable/unstable 双引用计数的跨进程单例」。`getContentProviderImpl` 用三条分支（已发布 / 已在启动中 / 需拉起进程）统一处理所有获取请求，未就绪时由「客户端挂起 + AMS 反向通知」完成异步等待。
>
> **版本形态提示（与网文的重要差异）**：
> 1. Provider 逻辑已从 `ActivityManagerService.java` **整体抽离**到独立的 `ContentProviderHelper.java`（AMS 里 `getContentProvider`，`ActivityManagerService.java` 行 6638-6647，只剩 trace 包装 + 转发 `mCpHelper`）。网上绝大多数文章仍在 AMS 里找 `getContentProviderImpl`，本基线找不到。
> 2. **应用进程的等待点已从 system_server 挪回客户端**。老文章描述的「调用方 Binder 线程在 AMS 里 `cpr.wait()` 挂住」，本基线**只对 `caller == null` 的外部调用者成立**（`ContentProviderHelper.java` 行 573-605）；普通 App 走「AMS 立刻返回空 holder（行 564）→ 客户端 `ActivityThread.acquireProvider` 里 `key.mLock.wait()`（行 7090）→ AMS 反向 `notifyContentProviderPublishStatus` 唤醒（行 1924-1934）」。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

ContentProvider 是 Android **跨进程数据共享的标准通道**：一个进程用字符串 authority 声明「我能提供某类数据」，其它进程用 `ContentResolver` 通过同一 authority 访问（query/insert/update/delete）。本专题回答「AMS 怎么把 authority 解析成具体进程里的**全局唯一**实例、进程没起来怎么办、进程死了怎么办、谁来计数释放」。

### 1.2 为什么（Why）

1. **为什么用两级索引**：一个 Provider 可声明多个 authority（按名字找），同一个类不能实例化两次（按类名去重），且要按 userId 分桶隔离——四张表各管一件事（见 1.4 点 1）。
2. **为什么 `getContentProviderImpl` 只有三条出口**：已发布直接用 / 拉进程等发布 / `canRunHere` 同进程直接 new——三种情况的等待策略与超时完全不同，必须显式分支（见 1.4 点 2）。
3. **为什么需要「正在启动中」列表**：多个调用方可能同时触发同一 Provider，若不合并就会重复拉起进程、破坏单实例；挂到同一 `cpr` 等待是关键保障（见 1.4 点 3）。
4. **为什么 stable/unstable 分离**：stable 是强依赖（Provider 死了持 stable 引用的客户端也被杀，保证数据一致），unstable 只是借用（只收死亡回调）——这是进程模型里显式的「依赖声明」（见 1.4 点 5）。
5. **为什么双层延迟释放**：抑制「释放后马上又获取」导致的进程反复启停，是性能与稳定性的平衡（见 1.4 点 7）。

### 1.3 怎么做（How）

一句话：**调用方 `query` → `ActivityThread.acquireProvider` → AMS `getContentProviderImpl` 解析 authority → 三分支（已发布 / 拉进程等 publish / 同进程 new）→ 跨进程 bind 到 Provider 进程 → `ContentProviderClient` 计数持有 → 释放走双层延迟 → 进程死亡按 stable/unstable 分别处置**。细节见第 2 章（代码）、第 3 章（时序）、第 7 章（模块关系）。

### 1.4 关键设计点与源码证据

**ContentProvider 要解决的核心矛盾**：调用方只有一个字符串 authority，既不知道 Provider 在哪个进程、也不知道那个进程活没活着；而 Provider 又必须是「全局唯一实例」，否则数据会被并发写坏。AMS 把「解析 → 唯一化 → 拉起 → 等待发布 → 计数持有 → 死亡清理」六件事全揽下来。

1. **两级索引**：`ProviderMap.java` 行 56-63 同时维护四张表（`mSingletonByName`/`mSingletonByClass` 跨用户单例，`mProvidersByNamePerUser`/`mProvidersByClassPerUser` 按 userId 分桶）。名字索引解决「一个 Provider 可声明多个 authority」（`publishContentProviders` 行 682-685 按 `;` 拆分逐个注册），类名索引解决「同一类不能实例化两次」。
2. **`getContentProviderImpl` 是心脏，只有三条出口分支**（方法行 158-626）：A 进程活着且已发布（行 230-314）；B 需新建 `ContentProviderRecord` 并拉起/复用进程（行 316-529）；C `canRunHere` 命中，让调用方自己 new（行 233-245 与行 415-421）。
3. **「正在启动中」用专门列表去重**：`mLaunchingProviders`（行 100）保存「进程已拉起、但 Provider 还没 publish」的记录，行 431-440 先线性查这张表，命中就**不再启动进程**，挂到同一 `cpr` 等待。这是 Provider 单实例的关键保障。
4. **进程启动隐形触发点：Provider 安装早于 `Application.onCreate`**。`ActivityThread.handleBindApplication`（行 6522）顺序固定：行 6792 `makeApplicationInner`（`attachBaseContext` 已执行）→ 行 6816 `installContentProviders` → 行 6831 `callApplicationOnCreate`。故 **Provider `onCreate` 一定在 `Application.onCreate` 之前、`attachBaseContext` 之后**（Q1 高频考点）。
5. **stable 与 unstable 语义完全不同**：`ContentProviderConnection.java` 行 48/50 各持一计数。stable =「我依赖你，你死我也活不了」——Provider 进程死亡时持 stable 引用的客户端被 `killLocked`（`ContentProviderHelper.java` 行 1751-1762）；unstable =「借用一下」——只收 `unstableProviderDied` 回调（行 1763-1765）。`ContentResolver.query` 标准写法：先 unstable 试、`DeadObjectException` 后换 stable 重试（行 1203-1232）。
6. **两级超时，数值与后果都不同**：`ContentResolver.java` 行 786-795，`CONTENT_PROVIDER_PUBLISH_TIMEOUT_MILLIS = 10s × HW_MULT`（进程 10s 内没 publish → **杀进程**），`CONTENT_PROVIDER_READY_TIMEOUT_MILLIS = PUBLISH + 10s × HW_MULT`（默认 20s，客户端等不到 → **返回 null**）。
7. **释放是「双层延迟」**：客户端 `releaseProvider` 延后 `CONTENT_PROVIDER_RETAIN_TIME = 1000`ms（行 288、行 7315）；AMS `decProviderCountLocked` 再延后 5s（行 1427-1432）。目的都是抑制「释放后马上又获取」造成的进程反复启停。

---

## 2. 核心代码剖析

### 2.0 先看一张图：从 authority 到 Provider 实例的完整路径

```mermaid
graph TD
    RES["ContentResolver 调用方"]
    ACT["ActivityThread 主线程"]
    AMS["AMS getContentProviderImpl"]
    PM["ProviderMap 两级索引"]
    LP["mLaunchingProviders 等待列表"]
    CPP["ContentProviderClient 计数持有"]
    PROVIDER["Provider 进程 ContentProviderRecord"]
    C["canRunHere 同进程直接 new"]
    RES -->|query 抽象方法| ACT
    ACT -->|acquireProvider Binder| AMS
    AMS -->|查名字与类名索引| PM
    AMS -->|进程已拉起未发布 挂等待| LP
    LP -->|publish 后继续| AMS
    AMS -->|跨进程 bind 拉起| PROVIDER
    AMS -->|canRunHere 命中| C
    AMS -->|返回 ContentProviderClient| ACT
    ACT -->|stable 或 unstable 计数| CPP
```

**知识点评述（先理解再读码）**：第 2 章 2.1-2.x 沿「客户端入口 → 本地缓存 → AMS 解析 → 三分支启动/等待 → 计数持有 → 释放」这条主链展开。**读代码时抓住两个分支点**：一是 `getContentProviderImpl` 的三出口（已发布 / 拉进程 / canRunHere），它是整篇的心脏；二是客户端 `acquireProvider` 的 `stable` 布尔参数——同一个方法，true/false 决定了死亡后「你陪葬」还是「你被通知」。**「先查缓存再走 Binder」也是重点**：Provider 是高频访问，不可能每次跨进程。

### 2.1 客户端入口：ContentResolver 四个抽象方法落到 ActivityThread

`ContextImpl.java`

```java
3395:    private static final class ApplicationContentResolver extends ContentResolver {
3406:        protected IContentProvider acquireProvider(Context context, String auth) {
3409:            return mMainThread.acquireProvider(context, ..., resolveUserIdFromAuthority(auth), true); // stable
3425:        protected IContentProvider acquireUnstableProvider(Context c, String auth) {
3426:            return mMainThread.acquireProvider(c, ..., false);   // stable = false
3437:        public void unstableProviderDied(IContentProvider icp) {
3438:            mMainThread.handleUnstableProviderDied(icp.asBinder(), true);
```

**要点**：stable 与 unstable 走**同一个** `acquireProvider`，只差最后布尔参数。authority 可带 `userId@` 前缀，此处被 `getAuthorityWithoutUserId` 剥掉并转成 userId——跨用户访问入口就在这两行。

### 2.2 客户端本地缓存：先查 ProviderRefCount，再走 Binder

`ActivityThread.java`

```java
7207:    public final IContentProvider acquireExistingProvider(Context c, String auth, int userId, boolean stable) {
7210:        final ProviderKey key = new ProviderKey(auth, userId);
7211:        final ProviderClientRecord pr = mProviderMap.get(key);
7212:        if (pr == null) return null;
7217:        IBinder jBinder = provider.asBinder();
7218:        if (!jBinder.isBinderAlive()) { handleUnstableProviderDiedLocked(jBinder, true); return null; }
7230:        if ((prc = mProviderRefCountMap.get(jBinder)) != null) incProviderRefLocked(prc, stable);
7233:        return provider;
```

**要点**：**命中率最高的快路径，完全不走 Binder**。`isBinderAlive()` 本地判断，比对端死亡更早发现。`mProviderRefCountMap`（行 497，key 是 Binder 对象）保证同一 Provider 在客户端只有一个 `IContentProvider` 代理。

### 2.3 客户端慢路径：串行化 + 等待发布

```java
7062:    public final IContentProvider acquireProvider(Context c, String auth, int userId, boolean stable) {
7064:        final IContentProvider provider = acquireExistingProvider(c, auth, userId, stable);
7076:        final ProviderKey key = getGetProviderKey(auth, userId);
7078:            synchronized (key) {
7079:                holder = ActivityManager.getService().getContentProvider(getApplicationThread(), ..., auth, userId, stable);
7083:                if (holder != null && holder.provider == null && !holder.mLocal) {
7084:                    synchronized (key.mLock) {
7090:                        key.mLock.wait(ContentResolver.CONTENT_PROVIDER_READY_TIMEOUT_MILLIS);
7092:                        holder = key.mHolder;
7096:                        if (holder != null && holder.provider == null) holder = null;  // 超时
7121:        holder = installProvider(c, holder, holder.info, true, holder.noReleaseNeeded, stable);
7123:        return holder.provider;
```

**要点**（本基线与老版本最大差异）：
- `synchronized (key)`（行 7078）是 b/74523247 的修复：同一进程内同 `authority+userId` 的并发 `getContentProvider` 被串行化（靠 `mGetProviderKeys` 行 510 保证 key 唯一）。
- **等待发生在客户端，不在 system_server**。`holder.provider == null` 意味着 AMS 已受理但 Provider 未 publish，线程挂起子 `key.mLock`，最长 `CONTENT_PROVIDER_READY_TIMEOUT_MILLIS`。
- 唤醒来自 AMS 反向 Binder：

```java
1924:        public void notifyContentProviderPublishStatus(ContentProviderHolder holder, String authorities, int userId, boolean published) {
1927:            for (String auth : authorities.split(";")) {
1928:                final ProviderKey key = getGetProviderKey(auth, userId);
1929:                synchronized (key.mLock) { key.mHolder = holder; key.mLock.notifyAll(); }
```

### 2.4 AMS 入口与分支 A：Provider 已在运行

`ContentProviderHelper.java`

```java
158:    private ContentProviderHolder getContentProviderImpl(IApplicationThread caller, String name, IBinder token,
164:        synchronized (mService) {
184:            cpr = mProviderMap.getProviderByName(name, userId);
188:            if (cpr == null && userId != USER_SYSTEM) cpr = mProviderMap.getProviderByName(name, USER_SYSTEM);
216:            providerRunning = cpr != null && cpr.proc != null && !cpr.proc.isKilled();
230:            if (providerRunning) {
233:                if (r != null && cpr.canRunHere(r)) {
241:                    ContentProviderHolder holder = cpr.newHolder(null, true);
243:                    holder.provider = null;       // 让调用方自己 new
244:                    return holder;
264:                conn = incProviderCountLocked(r, cpr, token, callingUid, callingPackage, callingTag, stable, true, startTime, ...);
270:                boolean success = mService.updateOomAdjLocked(cpr.proc, OOM_ADJ_REASON_GET_PROVIDER);
290:                if (!success) {
297:                    boolean lastRef = decProviderCountLocked(conn, cpr, token, stable, ...);
305:                    providerRunning = false;      // 降级到分支 B，重新拉进程
```

**要点**：行 216 用 `isKilled()` 而非 `proc == null` 判定存活；行 223-227 处理「AM 已发 kill、`appDiedLocked` 还没跑」的空窗期，记成 `dyingProc` 强制重建记录（行 382）。行 233 `canRunHere` 是 `multiprocess=true` 或同 UID 同进程名——AMS 不建连接，返回 `provider == null` 的 holder，客户端 `installProvider` 行 7475 判 `holder.provider == null` 走本地实例化。行 270 `updateOomAdjLocked` 顺带提优先级并**二次确认进程存活**（行 277-280 读 `/proc/pid/stat`，见行 1621-1648），失败就地降级分支 B。

### 2.5 分支 B：解析 → 去重 → 拉起进程 → 挂进 mLaunchingProviders

```java
316:            if (!providerRunning) {
319:                cpi = AppGlobals.getPackageManager().resolveContentProvider(name, STOCK_PM_FLAGS | GET_URI_PERMISSION_PATTERNS, userId);
326:                if (cpi == null) return null;
345:                if (!mService.mProcessesReady && !cpi.processName.equals("system")) throw new IllegalArgumentException("Attempt to launch content provider before system ready");
374:                cpr = mProviderMap.getProviderByClass(comp, userId);
382:                boolean firstClass = cpr == null || (dyingProc == cpr.proc && dyingProc != null);
405:                if (firstClass) cpr = new ContentProviderRecord(mService, cpi, ai, comp, singleton);
415:                if (r != null && cpr.canRunHere(r)) return cpr.newHolder(null, true);
431:                for (i = 0; i < numLaunchingProviders; i++)
434:                    if (mLaunchingProviders.get(i) == cpr) break;  // 已在启动中，不再重复拉
440:                if (i >= numLaunchingProviders) {
454:                    AppGlobals.getPackageManager().setPackageStoppedState(cpr.appInfo.packageName, false, userId);
465:                    ProcessRecord proc = mService.getProcessRecordLocked(cpi.processName, cpr.appInfo.uid);
468:                    if (proc != null && (thread = proc.getThread()) != null && !proc.isKilled()) {
478:                        if (!pr.hasProvider(cpi.name)) { pr.installProvider(cpi.name, cpr); thread.scheduleInstallProvider(cpi); }
482:                    } else {
492:                        proc = mService.startProcessLocked(cpi.processName, cpr.appInfo, false, 0,
494:                            new HostingRecord(HOSTING_TYPE_CONTENT_PROVIDER, new ComponentName(...)), ...);
500:                        if (proc == null) return null;
507:                    }
508:                    cpr.launchingApp = proc;
509:                    mLaunchingProviders.add(cpr);
523:                    mProviderMap.putProviderByName(name, cpr);
524:                    conn = incProviderCountLocked(r, cpr, token, callingUid, callingPackage, callingTag, stable, false, startTime, mService.mProcessList, expectedUserId);
527:                    if (conn != null) conn.waiting = true;
```

**要点**：行 454 `setPackageStoppedState(false)` 把应用从「强停」状态拉出（Provider 能拉活被强停应用的源码依据）。**两种拉起方式**：进程已存在但没装该 Provider → `scheduleInstallProvider`（行 478，`handleInstallProvider` 行 4072）；进程不存在 → `startProcessLocked` + `HOSTING_TYPE_CONTENT_PROVIDER`（行 494）。行 485-491 是 MTK DuraSpeed 定制，可 `suppressAction == "skipped"` 阻止拉起（AOSP 无）。行 508-509 是**去重登记动作**：先设 `launchingApp` 再入 `mLaunchingProviders`。

### 2.6 两种等待方式：App 客户端异步 vs 外部调用者同步阻塞

```java
535:            if (caller != null) {
537:                synchronized (cpr) {
538:                    if (cpr.provider == null) {
539:                        if (cpr.launchingApp == null) return null;
552:                        conn.waiting = true;
554:                        Message msg = mService.mHandler.obtainMessage(WAIT_FOR_CONTENT_PROVIDER_TIMEOUT_MSG);
557:                        mService.mHandler.sendMessageDelayed(msg, CONTENT_PROVIDER_READY_TIMEOUT_MILLIS);
564:                    }
565:                return cpr.newHolder(conn, false);   // provider 可能 null，客户端自己等
566:            }
570:            final long timeout = SystemClock.uptimeMillis() + CONTENT_PROVIDER_READY_TIMEOUT_MILLIS;
573:            synchronized (cpr) {
574:                while (cpr.provider == null) {
575:                    if (cpr.launchingApp == null) return null;
593:                    cpr.wait(wait);
594:                    if (cpr.provider == null) { timedOut = true; break; }
605:                }
```

**要点**：本段最需纠正网文。行 535 `caller != null` 分支（普通 App）：**不阻塞 Binder 线程**，只挂 `WAIT_FOR_CONTENT_PROVIDER_TIMEOUT_MSG` 定时器后立刻返回，定时器到点执行 `onProviderPublishStatusLocked(false)`（`ActivityManagerService.java` 行 1866-1870）反向通知客户端。行 568 之后（`caller == null`，即 `getContentProviderExternal`、adb `content` 命令）：注意此时**已退出 `synchronized (mService)`**（行 566 闭合）才在 `cpr` 上 `wait`，否则 system_server 会被卡死 20s。

### 2.7 发布：ActivityThread 侧实例化 + AMS 侧唤醒

`ActivityThread.java`

```java
7032:    private void installContentProviders(Context context, List<ProviderInfo> providers) {
7036:        for (ProviderInfo cpi : providers) {
7045:            ContentProviderHolder cph = installProvider(context, null, cpi, false, true, true);
7054:            ActivityManager.getService().publishContentProviders(getApplicationThread(), results);
7522:            localProvider = packageInfo.getAppFactory().instantiateProvider(cl, info.name);
7524:            provider = localProvider.getIContentProvider();
7534:            localProvider.attachInfo(c, info);    // 内部 ContentProvider.java 行 2451 同步调 onCreate
```

AMS 侧收尾：

```java
645:    void publishContentProviders(IApplicationThread caller, List<ContentProviderHolder> providers) {
682:            String[] names = dst.info.authority.split(";");
683:            for (int j = 0; j < names.length; j++) mProviderMap.putProviderByName(names[j], dst);
688:            for (int j = 0, numLaunching = mLaunchingProviders.size(); j < numLaunching; j++)
689:                if (mLaunchingProviders.get(j) == dst) { mLaunchingProviders.remove(j); wasInLaunchingProviders = true; }
697:                mService.mHandler.removeMessages(WAIT_FOR_CONTENT_PROVIDER_TIMEOUT_MSG, dst);
709:            synchronized (dst) {
710:                dst.provider = src.provider;
711:                dst.setProcess(r);
712:                dst.notifyAll();                           // 唤醒外部调用者
713:                dst.onProviderPublishStatusLocked(true);   // 通知 App 客户端
723:            mService.updateOomAdjLocked(r, OOM_ADJ_REASON_GET_PROVIDER);
```

**要点**：行 712、713 是**两条并列唤醒通道**，对应 2.6 的两种等待。`onProviderPublishStatusLocked`（`ContentProviderRecord.java` 行 190-220）遍历所有 `conn.waiting == true` 的连接逐个调 `thread.notifyContentProviderPublishStatus`。

### 2.8 引用计数：AMS 侧与客户端侧各一套

```java
1368:    private ContentProviderConnection incProviderCountLocked(ProcessRecord r, ...) {
1379:        for (int i = 0, size = pr.numberOfProviderConnections(); i < size; i++) {
1382:            if (pr.getProviderConnectionAt(i).provider == cpr) { conn.incrementCount(stable); return conn; } // 复用同一 conn
1388:        ContentProviderConnection conn = new ContentProviderConnection(cpr, r, callingPackage, expectedUserId);
1391:        conn.initializeCount(stable);
1415:    private boolean decProviderCountLocked(ContentProviderConnection conn, ...) {
1423:        if (conn.totalRefCount() > 1) { conn.decrementCount(stable); return false; }
1427:        if (enforceDelay) BackgroundThread.getHandler().postDelayed(() -> handleProviderRemoval(conn, stable, updateOomAdj), 5 * 1000);
```

客户端侧对应 `ProviderRefCount`（`ActivityThread.java` 行 5151-5171），只有**本进程某类计数从 0→1 或 1→0** 时才跨进程调 `refContentProvider`（行 7167 等）——典型「本地计数 + 边沿触发上报」，避免每次 `query` 打 Binder。**特例**：`installContentProviders` 自己发布的 Provider 赋 `new ProviderRefCount(holder, client, 1000, 1000)`（行 7596），初值大得离谱保证**永不被释放**。

### 2.9 死亡与超时清理

```java
1706:    boolean removeDyingProviderLocked(ProcessRecord proc, ContentProviderRecord cpr, boolean always) {
1709:        if (inLaunching && !always && ++cpr.mRestartCount > ContentProviderRecord.MAX_RETRY_COUNT) always = true;
1714:        if (!inLaunching || always) {
1716:            cpr.launchingApp = null; cpr.notifyAll(); cpr.onProviderPublishStatusLocked(false);
1738:        for (int i = cpr.connections.size() - 1; i >= 0; i--) {
1750:            conn.dead = true;
1751:            if (conn.stableCount() > 0) {
1755:                capp.killLocked("depends on provider " + cpr.name.flattenToShortString(), REASON_DEPENDENCY_DIED, ...);
1763:            } else if (thread != null && conn.provider.provider != null) {
1765:                thread.unstableProviderDied(conn.provider.provider.asBinder());
1770:            cpr.connections.remove(i);
```

**要点**：行 1751 是「Provider 进程死了、我的进程也被杀」的唯一答案——持有 **stable** 引用且非 persistent 进程会被 `REASON_DEPENDENCY_DIED` 杀掉；持 unstable 只收 `unstableProviderDied`（行 1765）。

发布超时：

```java
1159:    void processContentProviderPublishTimedOutLocked(ProcessRecord app) {
1160:        cleanupAppInLaunchingProvidersLocked(app, true);
1161:        mService.mProcessList.removeProcessLocked(app, false, true, REASON_INITIALIZATION_FAILURE, ..., "timeout publishing content providers");
```

该定时器由 `attachApplicationLocked` 埋下（`ActivityManagerService.java` 行 4885-4890），仅当新进程「确实有人等它的 Provider」（`checkAppInLaunchingProvidersLocked`）时才埋。10s 内没 publish → **进程被直接移除**。

---

## 3. 执行流程（Mermaid）

### 3.1 主链路：从 query 到 onCreate 再到唤醒

```mermaid
sequenceDiagram
    participant App as 调用方App
    participant CR as ContentResolver
    participant AT1 as 调用方ActivityThread
    participant AMS as ContentProviderHelper
    participant PL as ProcessList
    participant AT2 as Provider进程ActivityThread
    participant CP as ContentProvider

    App->>CR: query uri
    CR->>CR: acquireUnstableProvider 行 1203
    CR->>AT1: acquireProvider stable false 行 3426
    AT1->>AT1: acquireExistingProvider 行 7207
    alt 本地已有代理且 binder 存活
        AT1-->>CR: 直接返回 provider 行 7233
    else 本地没有
        AT1->>AMS: getContentProvider 行 7079
        AMS->>AMS: getContentProviderImpl 行 158
        alt 分支A 进程活着且已发布
            AMS->>AMS: incProviderCountLocked 行 264
            AMS-->>AT1: holder 带 provider 行 564
        else 分支B 需要拉起
            AMS->>AMS: resolveContentProvider 行 319
            AMS->>AMS: 查 mLaunchingProviders 去重 行 431-437
            AMS->>PL: startProcessLocked 行 492
            AMS->>AMS: mLaunchingProviders.add 行 509 + 埋超时 行 554
            AMS-->>AT1: holder 且 provider 为 null 行 564
            AT1->>AT1: key.mLock.wait 行 7090
            PL-->>AMS: attachApplication 埋 publish 超时 行 4886
            AT2->>AT2: handleBindApplication 行 6522
            AT2->>AT2: makeApplicationInner 行 6792
            AT2->>AT2: installContentProviders 行 6816
            AT2->>CP: instantiateProvider 行 7522 再 attachInfo 行 7534
            CP->>CP: onCreate 行 2451
            AT2->>AMS: publishContentProviders 行 7054
            AMS->>AMS: 移出 mLaunchingProviders 行 690
            AMS->>AT1: notifyContentProviderPublishStatus 行 713
            AT1->>AT1: key.mLock.notifyAll 行 1931
            AT2->>AT2: callApplicationOnCreate 行 6831
        end
        AT1->>AT1: installProvider 行 7121
        AT1-->>CR: provider
    end
    CR->>CP: 跨进程 query 行 1219
```

### 3.2 ContentProviderRecord 的状态流转

```mermaid
stateDiagram-v2
    [*] --> NotExist
    NotExist --> Launching: 分支B 建记录并 add 到 mLaunchingProviders 行 509
    NotExist --> Published: generateApplicationProvidersLocked 预建 行 1167
    Launching --> Published: publishContentProviders 行 710
    Launching --> Retry: 进程死 且 mRestartCount 未超 3 行 1815
    Retry --> Launching: 下次 getContentProviderImpl 重新拉起
    Launching --> Removed: publish 超时 10 秒 行 1160
    Launching --> Removed: mRestartCount 超过 MAX_RETRY_COUNT 行 1709
    Published --> Removed: removeDyingProviderLocked always 行 1714
    Published --> Published: incProviderCountLocked 行 1382
    Removed --> [*]
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. ContentProvider 的 onCreate 和 Application 的 onCreate 谁先执行？为什么？
**常考厂商**：字节 / 腾讯 / 小米 / 美团 **考点**：进程初始化顺序、SDK 无侵入初始化
**答案**：Provider `onCreate` **早于** `Application.onCreate`，**晚于** `attachBaseContext`。证据 `ActivityThread.handleBindApplication`（行 6522）固定顺序：行 6792 `makeApplicationInner` → 行 6816 `installContentProviders` → 行 6831 `callApplicationOnCreate`。`onCreate` 由 `ContentProvider.attachInfo` 行 2451 同步触发，调用栈 `installContentProviders`(7032) → `installProvider`(7470) → `attachInfo`(7534) → `onCreate`。
**追问**：为什么不能在 Provider onCreate 做耗时？→ 它占「进程启动关键路径」，且有 10s publish 超时（`ContentResolver.java` 行 786），超时走 `processContentProviderPublishTimedOutLocked`（行 1159）**直接移除进程**，表现为启动即闪退。

### Q2. `getContentProviderImpl` 有几条分支？分别什么情况走？
**常考厂商**：字节 / 阿里 / 华为 **考点**：获取决策树
**答案**：三条。（1）**已运行已发布**（行 230-314）：`cpr.proc != null && !isKilled()`，直接 `incProviderCountLocked`(264)+`updateOomAdjLocked`(270) 返回带 provider 的 holder。（2）**需拉起/正拉起**（行 316-529）：`resolveContentProvider`(319) → 查 `mLaunchingProviders` 去重(431-437) → 未命中才 `startProcessLocked`(492) 或 `scheduleInstallProvider`(478)。（3）**`canRunHere` 本地实例化**（行 233-245、415-421）：`multiprocess=true` 或同 UID 同进程名，AMS 不建连接，返回 `provider == null && mLocal==true` 的 holder，客户端自己 new。
**追问**：分支 1 里 `updateOomAdjLocked` 返回 false？→ 行 290-307：Provider 进程正在崩溃，先 `decProviderCountLocked` 回滚，置 `providerRunning=false`，**当场降级分支 2 重新拉进程**。

### Q3. 多线程 / 多进程同时首次访问同一 Provider，如何保证只建一个实例？
**常考厂商**：字节 / 小米 / OPPO **考点**：三层去重
**答案**：三道锁叠加。（1）**进程内**：`acquireProvider` 行 7076-7078 用 `mGetProviderKeys`(510) 取全局唯一 `ProviderKey` 再 `synchronized(key)` 串行化。（2）**AMS 内**：整个分支判定在 `synchronized(mService)`(166) 里；`mLaunchingProviders`(100)+行 431-437 线性查找保证同一 `cpr` 不被拉两次。（3）**发布阶段**：`installProvider` 行 7551 `synchronized(mProviderMap)` + 行 7557-7563「lost the race, using existing local provider」兜底。
**追问**：`mGetProviderKeys` 为何从不删元素？→ 行 507-508 注释：authority+user 组合有限，泄漏可控，删除反而引入锁竞争与 ABA。

### Q4. stable 和 unstable 引用区别？何时用？
**常考厂商**：字节 / 华为 / vivo **考点**：Provider 进程死亡连带影响
**答案**：数据结构 `ContentProviderConnection.java` 行 48/50 两独立计数。死亡差别在 `removeDyingProviderLocked`：行 1751 `conn.stableCount()>0` → `killLocked(REASON_DEPENDENCY_DIED)`，**客户端被连坐杀**；否则行 1763-1765 只调 `unstableProviderDied`，客户端存活。`ContentResolver` 标准用法「先 unstable 再降级 stable」：`query` 行 1203 先 `acquireUnstableProvider`，捕获 `DeadObjectException` 后行 1225-1226 `unstableProviderDied`+`acquireProvider`(stable) 重试。
**追问**：为何 query 多此一举先 unstable？→ Provider 常驻别的应用进程（通讯录、媒体库），一律 stable 会让对方被 LMK 杀掉时把调用方一起带走；unstable 让「读一次数据」这种弱依赖不赔进程。

### Q5. 访问未启动应用的 Provider 会怎样？为何能「拉活」被强停应用？
**常考厂商**：华为 / OPPO / vivo / 小米 **考点**：Provider 作为启动触发点
**答案**：走分支 B：`startProcessLocked` + `HOSTING_TYPE_CONTENT_PROVIDER`(492-497) 冷启动。**强停解除**在行 454 `setPackageStoppedState(pkg, false, userId)`，合法访问清掉 `FLAG_STOPPED`，此后能收静态广播。本基线 MTK 定制拦截点行 485-491 `mAmsExt.onReadyToStartComponent` 返回 `"skipped"` 时把 `proc` 置 null，最终行 500-505 返回 null（AOSP 无）。
**追问**：为何很多保活方案失效？→ 一是 `checkContentProviderPermission`(1487)+`android:exported="false"` 收紧；二是厂商 `mAmsExt` 扩展点拦截；三是行 365-370 检查目标 user 是否 running。

### Q6. 客户端等 Provider 发布时阻塞在哪？AMS 的 Binder 线程被占住吗？
**常考厂商**：字节 / 腾讯 / 大疆 **考点**：本基线与旧版本架构差异（高区分度）
**答案**：**普通 App 不占 AMS 的 Binder 线程**。AMS 侧行 535-565：`caller != null` 只发 `WAIT_FOR_CONTENT_PROVIDER_TIMEOUT_MSG`(554-558)，行 564 立刻 `return cpr.newHolder(conn,false)`（provider 为 null）。客户端 `acquireProvider` 行 7083-7093 识别 `holder.provider==null && !holder.mLocal` 后 `key.mLock.wait(READY_TIMEOUT)`(7090)——**阻塞调用方自己线程**。唤醒：`publishContentProviders` 行 713 `onProviderPublishStatusLocked(true)` → `ContentProviderRecord.java` 行 217 `thread.notifyContentProviderPublishStatus` → `ActivityThread.java` 行 1930-1931 `key.mHolder=holder; key.mLock.notifyAll()`。**唯一还在 AMS 里 `cpr.wait()` 的是 `caller==null` 外部调用者**(行 573-605)，且退出 `synchronized(mService)`(566) 后才等。
**追问**：为何先释放 AMS 大锁？→ 否则 20s 等待占死 system_server 的 AMS 锁，所有 Activity/Service/广播卡住，必触发 watchdog。

### Q7. Provider 相关几个超时？数值与后果？
**常考厂商**：小米 / 华为 / 荣耀 **考点**：常量出处与后果差异
**答案**：两个，都在 `ContentResolver.java`，均乘 `Build.HW_TIMEOUT_MULTIPLIER`。

| 常量 | 行号 | 默认值 | 触发者 | 后果 |
|---|---|---|---|---|
| `CONTENT_PROVIDER_PUBLISH_TIMEOUT_MILLIS` | 786-787 | 10s×倍率 | `attachApplicationLocked` 行 4886 | `processContentProviderPublishTimedOutLocked` 行 1159 → **移除进程** |
| `CONTENT_PROVIDER_READY_TIMEOUT_MILLIS` | 794-795 | PUBLISH+10s×倍率(默认20s) | AMS 行 557 / 客户端 7090 | `onProviderPublishStatusLocked(false)` → **acquireProvider 返回 null** |

另有 `MAX_RETRY_COUNT=3`（`ContentProviderRecord.java` 行 43）限制拉起重试，超后行 1709 强制 `always=true` 放弃。
**追问**：Provider 方法执行太久会 ANR 吗？→ 会，但非上述超时。`appNotRespondingViaProvider`(908-930) 由客户端上报，最终 `mService.mAnrHelper.appNotResponding(host, "ContentProvider not responding")`(929)——ANR 记在 **Provider 宿主进程**头上。

### Q8. 一个 Provider 声明多个 authority？跨用户访问怎么走？
**常考厂商**：小米 / OPPO / 华为 **考点**：ProviderMap 双索引与多用户
**答案**：多 authority：`publishContentProviders` 行 682-685 `split(";")` 后逐个 `putProviderByName`，**所有名字指向同一 `ContentProviderRecord`**（单实例）。类名索引 `putProviderByClass`(681) 保证唯一。多用户：`ProviderMap.java` 行 56-63 四张表（`mSingletonByName`/`mSingletonByClass` 跨用户单例，`mProvidersByNamePerUser`/`mProvidersByClassPerUser` 按 userId 分桶）。跨用户查找行 184-212：先按调用者 userId 查，查不到退 `USER_SYSTEM`，命中须满足 `isSingleton && isValidSingletonCall`(192-195) 才复用，否则行 208-209 置 `cpr=null`。
**追问**：Clone Profile（应用分身）？→ 行 198-206：`isAuthorityRedirectedForCloneProfile(name)` 命中且当前 user 是 clone profile 时，把 userId 重定向到 `getProfileParentId`，分身共用主用户 Provider（较新版本才加）。

### Q9. `releaseProvider` 后 Provider 进程会立刻回收吗？
**常考厂商**：字节 / 美团 / 快手 **考点**：双层延迟释放
**答案**：不会，至少两层。（1）**客户端侧**：`releaseProvider` 行 7305-7315，最后一引用归零不立即通知 AMS，而是 `sendMessageDelayed(msg, CONTENT_PROVIDER_RETAIN_TIME)`（行 288=1000ms）。期间重新 acquire，`incProviderRefLocked` 行 7154-7157 把 `removePending` 置 false 撤销移除（注释 "snatched provider from the jaws of death"）。（2）**AMS 侧**：`decProviderCountLocked` 行 1427-1432，`enforceDelay` 时 `postDelayed(...,5*1000)` 到 BackgroundThread，5s 后才 `handleProviderRemoval`(1449)。真正断开后行 1475-1478 `updateOomAdjLocked(..., OOM_ADJ_REASON_REMOVE_PROVIDER)` 把 Provider 进程降级。
**追问**：系统 Provider（Settings）为何从不释放？→ `installContentProviders` 自发布的 Provider 在 `installProvider` 行 7595-7596 赋 `new ProviderRefCount(holder, client, 1000, 1000)`，计数永归零；AMS 侧 `noReleaseNeeded`（`ContentProviderRecord.java` 行 75-76，uid 0 或 SYSTEM_UID 时为 true）。

### Q10. Provider 宿主进程被杀后 AMS 做了哪些清理？为何「连锁杀进程」？
**常考厂商**：华为 / 小米 / 荣耀 **考点**：死亡清理与依赖传播
**答案**：入口 `removeDyingProviderLocked`(1706)。（1）行 1708-1712：判是否还在 `mLaunchingProviders`，在且重试超 `MAX_RETRY_COUNT` 强制 `always=true` 放弃。（2）行 1714-1735：`launchingApp=null`+`notifyAll()`+`onProviderPublishStatusLocked(false)` 唤醒等待者，然后从两张索引表移除（均做 `==cpr` 身份校验）。（3）行 1738-1779 遍历连接：`conn.dead=true`；**stable>0 → `killLocked(REASON_DEPENDENCY_DIED)`(1751-1762)** 即连锁杀；否则 `unstableProviderDied`(1765) 并摘除。（4）行 1781-1785：launching 且 always 时从 `mLaunchingProviders` 移除并 `mRestartCount` 清零。另有 `cleanupAppInLaunchingProvidersLocked`(1799-1822) 负责「进程死在 publish 前」场景。
**追问**：persistent 进程会被连坐吗？→ 不会，行 1753 显式排除 `capp.isPersistent()`，同时排除 `pid==MY_PID`（system_server 自己）。

---

## 5. 新手阅读指引

### 阶段一：鸟瞰——先认清四个数据结构
不要一上来啃 470 行 `getContentProviderImpl`。先看四个结构的字段：

| 结构 | 位置 | 作用 | 关键字段 |
|---|---|---|---|
| `ContentProviderRecord` | `ContentProviderRecord.java` 行 41 | AMS 里「一个 Provider 实例」 | `provider`(51, null=未发布)、`proc`(62, 宿主)、`launchingApp`(63, 正在启动)、`connections`(54)、`mRestartCount`(61) |
| `ContentProviderConnection` | `ContentProviderConnection.java` 行 35 | 一条「客户端↔Provider」边 | `mStableCount`/`mUnstableCount`(48/50)、`waiting`(53)、`dead`(55) |
| `ProviderMap` | `ProviderMap.java` 行 56-63 | 双索引+多用户分桶 | 四张 Map |
| `ProviderRefCount` | `ActivityThread.java` 行 5151 | 客户端进程内本地计数 | `stableCount`/`unstableCount`/`removePending` |

口诀：`cpr.provider==null`=「没发布」，`cpr.launchingApp!=null`=「正在启动」，两者同时成立则该 cpr 一定在 `mLaunchingProviders`。

### 阶段二：主链路——跟一次冷启动的 query
单向读，中途别跳进权限检查：
1. `ContentResolver.query` 行 1203（acquireUnstableProvider）
2. `ContextImpl.java` 行 3425 → `ActivityThread.acquireProvider` 行 7062
3. `acquireExistingProvider` 行 7207（第一次必返回 null）
4. Binder 到 `ActivityManagerService.getContentProvider` 行 6638 → `ContentProviderHelper.getContentProvider` 行 113 → `getContentProviderImpl` 行 158
5. 行 184 查不到 → 行 316 分支 B → 行 319 查 PMS → 行 405 建记录 → 行 492 拉进程 → 行 509 入 `mLaunchingProviders` → 行 554 埋超时 → 行 564 返回空 holder
6. 客户端行 7090 `wait`
7. 新进程：`handleBindApplication` 行 6522 → 行 6816 `installContentProviders` → 行 7045 `installProvider` → 行 7522 实例化 → 行 7534 `attachInfo` → `ContentProvider.java` 行 2451 `onCreate`
8. 行 7054 `publishContentProviders` → AMS 行 645 → 行 690 出队 → 行 712 `notifyAll` → 行 713 通知客户端 → `ActivityThread.java` 行 1931 `notifyAll` 唤醒
9. 客户端行 7121 `installProvider` 建本地代理与计数 → 返回

读完一遍掌握 80% Provider 机制。

### 阶段三：细节——计数、延迟与死亡
- **两套账**：先看 `ContentProviderConnection` 行 174/194/219/243（AMS 侧），再看 `ActivityThread` 行 7138 `incProviderRefLocked` 与行 7238 `releaseProvider`（客户端侧）。重点理解**只有边沿才上报**：0→1 或 1→0 才调 `refContentProvider`。
- **延迟释放**：客户端 1s（行 7315+288），AMS 5s（行 1430-1432）。画时间轴标出「1s 内重新 acquire」（行 7154-7157 撤销移除）。
- **死亡路径**：`removeDyingProviderLocked` 行 1706 四段结构（去重判断/清索引/遍历连接/收尾），尤其行 1751 与 1763 这对分支。

### 阶段四：动手验证
1. **onCreate 顺序**：自定义 Provider+Application，在 `attachBaseContext`/Provider `onCreate`/`Application.onCreate` 三处打日志看顺序。
2. **publish 超时**：Provider `onCreate` 里 `Thread.sleep(15000)`，冷启动看 logcat "timeout publishing content providers"(行 1164)。
3. **stable 连坐**：A 用 `acquireProvider`(stable) 持有 B 的 Provider，`adb shell am force-stop B`，看 A 是否被杀（搜 "depends on provider" 行 1756）；换 `acquireUnstableProvider` 对比。
4. **去重**：`adb shell dumpsys activity providers` 看同类的多 authority 是否指向同一条记录；多线程并发 `query` 未启动 Provider，确认 `onCreate` 只调一次。

---

## 6. 边界说明

### 深入分析（与 Provider 强耦合，本文已给调用点与行号）
- **进程启动**：`startProcessLocked`(`ContentProviderHelper.java` 行 492) 与 `attachApplicationLocked`(`ActivityManagerService.java` 行 4880-4890) 的 Provider 部分已展开；Zygote fork 细节属「进程管理」专题。
- **OomAdj**：只标注三个调用点——`OOM_ADJ_REASON_GET_PROVIDER`(行 271、723) 与 `OOM_ADJ_REASON_REMOVE_PROVIDER`(行 1477)，adj 计算属「内存与 OOM」专题。
- **系统 Provider 特殊时机**：`installSystemProviders`(行 1273-1303) 在 system_server 同步安装后置 `mSystemProvidersInstalled=true`(1295)；行 356-360 对「系统 Provider 未装完就访问」直接抛 `IllegalStateException`。
- **`generateApplicationProvidersLocked`**(行 1167-1238)：进程 attach 时预建本进程所有 Provider 的 `ContentProviderRecord` 并 `putProviderByClass`(1220)，解释为何部分记录在 publish 前已存在 ProviderMap。

### 简要说明（弱相关，一句话带过）
- **权限校验**：`checkContentProviderPermission`(1487)、`checkContentProviderAssociation`(1562)、URI 权限授予 `grantUriPermission` 属「权限与 URI Permission」专题。
- **`ContentObserver`/`notifyChange`**：由 `ContentService`（不在 `am` 包）实现，与 AMS 的 Provider 托管是两套机制。
- **`CursorWindow` 与跨进程传输**：`ContentProvider.Transport`(`ContentProvider.java` 行 225) 之下的 Binder 序列化属「Binder 与 Cursor」专题。
- **`getContentProviderExternal`**：仅供 `ACCESS_CONTENT_PROVIDERS_EXTERNALLY` 权限持有者（adb `content` 命令、备份）使用，本文只在 2.6 对比同步等待路径。
- **SDK Sandbox 限制**：行 116-122 对 `isSdkSandboxUid` 只打警告不拦截，注释 TODO(b/226318628)，后续版本收紧。


---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图（Mermaid）

```mermaid
graph TD
    CP["ContentProvider管理 CPH"]
    AMS["ActivityManagerService"]
    PKMS["PackageManagerService"]
    UGMS["UriGrantsManagerService"]
    AT["客户端 ActivityThread"]
    CPClient["客户端 ContentProvider"]
    PL["ProcessList"]
    UC["UserController"]
    PMI["PackageManagerInternal"]

    CP -->|"委托 publish 与 get 转发"| AMS
    AMS -->|"持有并转发所有 Provider 接口"| CP
    CP -->|"resolveContentProvider 查 authority"| PKMS
    CP -->|"getApplicationInfo 取 appInfo"| PKMS
    CP -->|"setPackageStoppedState 拉活强停"| PKMS
    CP -->|"checkAuthorityGrants 校验 URI 授权"| UGMS
    UGMS -->|"取包信息辅助判定"| PMI
    CP -->|"startProcessLocked 冷拉进程"| PL
    PL -->|"fork 后 attachApplication"| AMS
    CP -->|"跨用户合法性判定"| UC
    AT -->|"publishContentProviders 上报实例"| CP
    CP -->|"notifyContentProviderPublishStatus 唤醒"| AT
    AT -->|"installProvider 本地实例化"| CPClient
    CPClient -->|"Transport.query 跨进程查询"| AT
```

> 图例说明：方框为模块，箭头为「主动调用 / 数据流向」。`CP` 即本模块 `ContentProviderHelper`（AMS 内部成员 `mCpHelper`，本基线已独立于 `ActivityManagerService` 之外，见 `ActivityManagerService.java` 行 1178、行 2465 `mCpHelper = new ContentProviderHelper(this, true)`）。`UGMS` 的物理路径在 `com/android/server/uri/` 包，并非 `am` 包，但它是本模块做 URI 授权校验的实际后端。

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件(相对 AOSP 根) | 处理的主要业务 |
|---|---|---|---|
| ActivityManagerService (AMS) | 持有 `mCpHelper`，把所有 Provider 相关 Binder 接口（get/publish/ref/remove）转发给它；在进程 attach、死亡、包卸载、ANR 时反向调用 CPH 的清理 | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` | 进程生命周期编排、attachApplication 时埋 publish 超时、cleanupAppInLaunchingProvidersLocked 死亡清理、包卸载时移除 record |
| PackageManagerService (PKMS) | CPH 经 `AppGlobals.getPackageManager()` / `LocalServices.getService(PackageManagerInternal.class)` 查 Provider 声明、authority、appInfo，并解除强停状态 | `frameworks/base/services/core/java/com/android/server/pm/PackageManagerService.java`、`PackageManagerInternal.java` | authority 解析（`resolveContentProvider`）、Provider 声明与权限元数据来源、`setPackageStoppedState` 拉活被强停应用 |
| UriGrantsManagerService | CPH 经 `mService.mUgmInternal.checkAuthorityGrants` 校验跨用户/URI 授权；自己的 `checkContentProviderUriPermission` 也会临时 `getContentProviderExternalUnchecked` 取 holder 再查 | `frameworks/base/services/core/java/com/android/server/uri/UriGrantsManagerService.java`、`UriGrantsManagerInternal.java` | 按 authority/uri 维度判定是否授予访问（`UriGrantsManagerService.java` 行 522 `checkAuthorityGrantsLocked`、行 1533 LocalService 包装）、`grantUriPermission` 授权 |
| 客户端 ActivityThread | 客户端 `acquireProvider` 发起 Binder 调用；`installContentProviders`/`installProvider` 实例化并 `publishContentProviders` 上报；等待发布的 `key.mLock.wait` 与 AMS 反向 `notifyAll` 唤醒 | `frameworks/base/core/java/android/app/ActivityThread.java` | 进程内 Provider 缓存与引用计数（`ProviderRefCount`）、本地实例化（`canRunHere`）、发布上报、异步等待 |
| 客户端 ContentProvider | 实现侧：`Transport`（`ContentProvider.java` 行 225）承接 query/insert 等跨进程调用，并在 `attachInfo`（行 2424/2451 `onCreate`）完成初始化 | `frameworks/base/core/java/android/content/ContentProvider.java` | Provider 业务逻辑的真正执行体；`enforceReadPermissionInner`（行 802）做单次方法级权限校验 |
| ProcessList | CPH 分支 B 走 `mService.startProcessLocked(...HOSTING_TYPE_CONTENT_PROVIDER...)` 冷拉 Provider 进程 | `frameworks/base/services/core/java/com/android/server/am/ProcessList.java` | 实际 fork/Zygote 启动目标进程 |
| UserController | CPH 在 `getContentProviderImpl` 解析阶段用 `mService.mUserController` 做 incoming user 转换与跨用户合法性判定 | `frameworks/base/services/core/java/com/android/server/am/UserController.java` | 多用户隔离的 user 转换（`handleIncomingUser`）、跨用户调用合法性 |

### 7.3 逐模块业务说明

**ActivityManagerService（对上承接、对下编排）**。本基线里 AMS 自身**不再实现** `getContentProviderImpl`——`ActivityManagerService.java` 行 6639 `getContentProvider` 仅做 trace 包装后转发 `mCpHelper.getContentProvider`（行 6644）；`publishContentProviders` 行 6692 同样转发到 `mCpHelper.publishContentProviders`（行 6720）。AMS 与 CPH 之间是「壳-核」关系：AMS 提供 `mService`（ActivityManagerService 自身）引用，CPH 借它访问 `mUserController`、`mProcessList`、`mUgmInternal` 等。AMS 主动回调 CPH 的入口主要有三处：① 进程 attach 时 `attachApplicationLocked` 行 4883 调 `generateApplicationProvidersLocked` 预建 record、行 4886 判定是否埋 10s publish 超时；② 进程死亡时 `cleanupAppInLaunchingProvidersLocked`（行 4716）与 `removeDyingProviderLocked`（行 4501/4643）；③ 包卸载时 `collectPackageProvidersLocked` + `removeDyingProviderLocked(...true)`（行 4498、4635）。**业务边界**：AMS 负责「何时需要 Provider、进程生死」，CPH 负责「Provider 实例本身的状态与计数」。

**PackageManagerService（声明与元数据的唯一真相源）**。CPH 在 `getContentProviderImpl` 行 319 用 `AppGlobals.getPackageManager().resolveContentProvider(name, STOCK_PM_FLAGS | GET_URI_PERMISSION_PATTERNS, userId)` 把 authority 翻译成 `ProviderInfo`（含 processName、exported、readPermission、multiprocess、flags 等）；行 396 `getApplicationInfo` 取 `ApplicationInfo` 决定单例/多用户；行 454 `setPackageStoppedState(pkg, false, userId)` 把被强停应用拉回可启动态。CPH 还要通过 `PackageManagerInternal` 取包信息做权限校验（`checkContentProviderUriPermission` 行 1127）。**业务边界**：PKMS 只回答「这个 authority 对应哪个组件、什么属性、在哪个包」，不参与任何运行期实例生命周期，也不持有 `ContentProviderRecord`。CPH 把「解析 + 拉活强停」交给 PKMS，把「实例托管」留给自己——这是 Provider 能冷拉被强停应用的根本依据（见 Q5）。

**UriGrantsManagerService（URI 维度的授权后端）**。CPH 的 `checkContentProviderPermission`（行 1487）在判定跨用户/跨包访问时，先尝试 `mService.mUgmInternal.checkAuthorityGrants(callingUid, cpi, tmpTargetUserId, checkUser)`（行 1494、行 1543）。该调用最终落到 `UriGrantsManagerService.java` 行 522 `checkAuthorityGrantsLocked`：遍历 `mGrantedUriPermissions.get(callingUid)`，按 `matchesProvider` 匹配 authority 与 sourceUserId，命中即放行（LocalService 包装见行 1533）。此外 `checkContentProviderUriPermission`（行 1112）会临时 `getContentProviderExternalUnchecked`（行 152）拿 holder，再调 `holder.provider.checkUriPermission`（行 1137）做单次 uri 级校验。**业务边界**：`UriGrantsManagerService` 只管「某 uid 是否被某 Provider 的 authority 授权过」（来自 `grantUriPermission`/Intent 携带的 grant），不管 Provider 是否发布、进程是否活着；它依赖 `PackageManagerInternal` 取包名（行 275），与 CPH 是「授权查询」关系而非「实例托管」关系。注意它位于 `com/android/server/uri/` 包，本模块通过 `ActivityManagerService.java` 行 2388/2486 的 `LocalServices.getService(UriGrantsManagerInternal.class)` 取本地服务引用。

**客户端 ActivityThread 与 ContentProvider（实现侧的两端）**。客户端 `acquireProvider`（`ActivityThread.java` 行 7062）是本模块的「调用方入口」，先本地 `acquireExistingProvider`（行 7207）命中缓存，未命中才跨进程 `getContentProvider`；拿到 `holder.provider == null` 的半成品后，在 `key.mLock.wait`（行 7090）异步等发布。`installContentProviders`（行 7032）与 `installProvider`（行 7470）是「发布方入口」：`instantiateProvider`（行 7522）→ `attachInfo`（行 7534）→ `ContentProvider.this.onCreate()`（`ContentProvider.java` 行 2451）完成初始化，再 `publishContentProviders`（行 7054）上报 AMS。客户端 `ContentProvider` 真正的执行体是 `Transport`（`ContentProvider.java` 行 225），其 `query`（行 241）会先 `enforceReadPermission`（行 246/705），每次方法级再校验一次。**业务边界**：客户端侧用 `ProviderRefCount`/`ProviderClientRecord` 维护「进程内本地计数 + 边沿上报」，AMS 侧用 `ContentProviderConnection` 维护「跨进程 stable/unstable 双计数」；两者的计数独立，只有 0→1 / 1→0 边沿才跨进程 `refContentProvider`（`ActivityManagerService.java` 行 6727）。`canRunHere` 命中时 AMS 返回 `provider == null && mLocal==true` 的 holder，客户端自己 `new` 实例（`installProvider` 行 7475 分支）——此时既不经 Binder 代理、也不产生 `ContentProviderConnection`。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **多用户隔离不是「天然互通」**。`getContentProviderImpl` 行 184-212 的跨用户回退有严格前提：仅当 `isSingleton(...)` 且 `isValidSingletonCall(...)`（行 192-195）同时成立，才把 userId 重定向到 `USER_SYSTEM`；否则 `cpr = null` 重新按调用者 userId 查。声明 `android:singleUser`（`FLAG_SINGLE_USER`）与声明单例（`android:exported` + 单例进程）语义不同，前者由 `ContentProvider.java` 行 2441 `mSingleUser` 决定同名在不同 user 各一份。误区：「跨用户访问一定走到 user 0」是错误的，只有单例 Provider 才如此。
2. **anon / 隔离进程共享的不是 Provider 实例，是 CursorWindow 的共享内存**。本模块里 Provider 进程与调用方进程通过 `ContentProvider.Transport` 跨进程调用，结果集经 `CursorWindow`（ashmem / 新版本 `ParcelFileDescriptor`）共享内存传递，两边各持一份 `IContentProvider` Binder 代理，但 `ContentProviderRecord` 始终唯一挂在 AMS。误区：「anon 共享」指 Provider 被多进程共用同一对象——其实每个调用进程只在本地 `installProvider` 出一个代理壳，真正的单例只存在于 AMS 的 `ProviderMap`。
3. **publish 超时（10s）与 ready 超时（默认 20s）后果完全不同**。10s 内进程没 `publishContentProviders` → `processContentProviderPublishTimedOutLocked`（`ContentProviderHelper.java` 行 1159）→ **直接移除进程**（表现为启动即闪退）；而客户端 `CONTENT_PROVIDER_READY_TIMEOUT_MILLIS`（默认 20s）到期只让 `acquireProvider` 返回 null，进程本身还在。误区：把两个超时混为一谈，以为「等不到就杀进程」。

### 8.2 真实可用的调试命令

```text
# 列出全部已发布 / 正在启动中的 Provider 及其连接计数
adb shell dumpsys activity providers

# 只看某个 authority 或包名（AMS 内部用 ItemMatcher 匹配，见 ActivityManagerService.java 行 9849）
adb shell dumpsys activity providers com.android.providers.media
adb shell dumpsys activity providers -p com.example.app

# 展开单条 Provider 详细字段（ActivityManagerService.java 行 9661 "provider" 分支）
adb shell dumpsys activity provider com.android.contacts

# 看 publish 超时是否埋上（看 CONTENT_PROVIDER_PUBLISH_TIMEOUT_MSG 是否在处理）
adb shell dumpsys activity providers | grep -i "launching\|published"
```

`dumpsys activity providers` 的实际实现在 `ContentProviderHelper.java` 行 1844 `dumpProvidersLocked`，其中 `mLaunchingProviders`（行 1860 起）会单独列出「进程已拉起但还没 publish」的记录——这是判断「卡在冷启动等待」的关键。

### 8.3 版本差异（本基线现状）

- 本基线（`源码根目录`）**已把 Provider 逻辑整体抽离**到 `ContentProviderHelper.java`（1899 行），`ActivityManagerService.java` 仅做 trace + 转发（`mCpHelper`，行 1178/2465）。老网文在 AMS 里找 `getContentProviderImpl` 在本基线找不到，正确位置是 `ContentProviderHelper.java` 行 158。
- 等待点已挪回客户端：`caller != null` 时 AMS 不阻塞 Binder 线程，只发 `WAIT_FOR_CONTENT_PROVIDER_TIMEOUT_MSG`（行 554）；仅 `caller == null` 的外部调用者（adb `content` 命令等）才在 `cpr.wait()`（行 573-605），且必须退出 `synchronized (mService)` 后等。
- `Clone Profile`（应用分身）重定向：`isAuthorityRedirectedForCloneProfile`（行 198、`ContentProvider.java`）命中且当前 user 是 clone profile 时，把 userId 重定向到 `getProfileParentId`，分身共用主用户 Provider。
- `UriGrantsManagerService` 位于 `com/android/server/uri/` 而非 `am/` 包——查阅时注意路径差异。

### 8.4 面试陷阱

- 「Provider 进程死了，调用方一定被连坐杀？」不一定——仅当持有 **stable** 引用且非 persistent 才 `killLocked(REASON_DEPENDENCY_DIED)`（`ContentProviderHelper.java` 行 1751）；unstable 只收 `unstableProviderDied`（行 1763）。
- 「stable 比 unstable 更安全所以都用 stable？」错误。标准写法先 unstable 试，`DeadObjectException` 再降级 stable（`ContentResolver` 行 1203/1225），否则普通读操作会把常驻 Provider 进程被 LMK 杀时一并带走调用方。
- 「`releaseProvider` 立刻回收？」不会，客户端延迟 1s（`ActivityThread.java` 行 7315/`CONTENT_PROVIDER_RETAIN_TIME`）、AMS 再延迟 5s（`ContentProviderHelper.java` 行 1427 `postDelayed(...,5*1000)`）。

### 8.5 与其它专题衔接

- 多用户隔离与 `isValidSingletonCall` 的完整规则、**Clone Profile** 重定向：**详见 `ams/09_multiuser`**。
- 进程冷拉（`startProcessLocked` + `HOSTING_TYPE_CONTENT_PROVIDER`）、attach 流程、死亡清理的连锁效应：**详见 `ams/06_process` 与 `ams/08_error_anr`**（ANR 上报经 `appNotRespondingViaProvider` → `mAnrHelper.appNotResponding`，记在 Provider 宿主进程）。
- OOM 调整三个调用点（`OOM_ADJ_REASON_GET_PROVIDER` / `REMOVE_PROVIDER`）：**详见 `ams/07_memory_oom`**。
- 权限与 `grantUriPermission` 的授予侧（`UriGrantsManagerService` 之外）：**详见 `ams/08_error_anr`** 的权限异常部分，以及权限专题。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | ContentProvider / ContentResolver 的基本用法；authority；`query`/`insert`/`update`/`delete`；知道它是四大组件之一、用于跨进程共享数据 | 不看本文能说出「调用方用 authority 找 Provider，AMS 负责把它和进程对上号」 | 答不出先补 1.1 与 1.2 |
| 最近发展区（借力可学会） | `ContentProviderHelper` 是业务 owner（AMS 只剩转发壳）、`ProviderMap` 两级索引与多用户分桶、`getContentProviderImpl` 三条出口、`mLaunchingProviders` 去重、Provider `onCreate` 早于 `Application.onCreate`、客户端挂起 + AMS 反向唤醒、stable/unstable 双计数、10s/20s 两级超时、双层延迟释放 | 借助 2.1-2.9 的代码锚点与 3.1 时序图，能复述一次冷启动 `query` 从解析到唤醒的完整往返 | 先看第 1 章摘要与 2.0 的图 → 合上文档口述主链 → 只卡壳处回看对应小节与行号 |
| 超出当前区（暂不要求） | Binder 序列化与 `CursorWindow` 共享内存细节、`UriGrantsManagerService` 授权规则细节、PKMS `resolveContentProvider` 内部、Clone Profile 重定向细节、SDK Sandbox 限制 | 知道它们属于 Binder/权限/PKMS/多用户边界即可，不要求能改 | 读第 6 章与 7.3 第 3 段；后续看 `ams/09_multiuser` 与权限专题 |

**先行组织者（读前 30 秒）**：把 ContentProvider 想成「某个房间里唯一的资料员」：调用方手里只有房间名（authority），前台（`ContentProviderHelper`）查登记簿（`ProviderMap`）看资料员在不在、在哪个房间；在就直接开单借阅（`incProviderCountLocked`）；不在就贴「正在请人」的告示（`mLaunchingProviders`）、派人去请（`startProcessLocked`）。普通读者留下联系方式先走（客户端 `key.mLock.wait`），外部访客（`caller == null`）在前台干等；资料员报到（`publishContentProviders`）后前台按名单逐一回电（`notifyContentProviderPublishStatus`）。借阅分「押证件」（stable，资料员出事读者也被牵连）与「过路借」（unstable，只通知一声）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `ContentProviderHelper.java` 行 158 的 `getContentProviderImpl` 与三条出口：已发布（行 230-314）、需拉起（行 316-529）、`canRunHere`（行 233-245 与行 415-421）。
2. `ActivityThread.java` 行 7079-7096（`getContentProvider` + 行 7090 `key.mLock.wait`）与 AMS 反向 `notifyContentProviderPublishStatus`（行 1924-1934）。
3. `ContentProviderHelper.java` 行 1706 的 `removeDyingProviderLocked`：行 1751 判 `conn.stableCount() > 0` 连坐杀、行 1763-1765 仅对 unstable 回调 `unstableProviderDied`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Binder、`ProviderMap`、`ContentProviderRecord` 这些词，把「一个 App 怎么拿到另一个 App 里的数据通道」讲明白。

**我的 30 秒人话版**：
> 每个 Provider 是某个房间里唯一的资料员，门外只挂一个房间名（authority）。调用方报出房间名，前台（`ContentProviderHelper`）先查登记簿：资料员在，就直接开单借阅；不在，就贴一张「正在请人」的告示、派人去请（拉起进程）。等着用的普通读者先留下联系方式回去干别的，等资料员到了前台再按名单回电；只有外部访客（比如 adb 的 `content` 命令）会在前台坐着干等。资料员入职前要先报到——而且报到发生在 App 自己的 `onCreate` 之前；借阅还分两种：押证件的（stable，资料员离职你也要跟着走）和过路的（unstable，只通知你一声）。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么普通读者不用在前台干等 | 2.6：`caller != null` 分支（`ContentProviderHelper.java` 行 535-565）只发 `WAIT_FOR_CONTENT_PROVIDER_TIMEOUT_MSG`（行 554-557）后行 564 立刻返回空 holder；客户端 `key.mLock.wait`（`ActivityThread.java` 行 7090） | 等待已挪回客户端，AMS 不阻塞 Binder 线程；只有 `caller == null` 才在 `cpr.wait`（行 573-605），且已退出 `synchronized (mService)`（行 566） |
| 为什么同一个资料员不会被请两次 | `mLaunchingProviders`（`ContentProviderHelper.java` 行 100）去重：行 431-437 线性查表，命中就不再拉进程；`publishContentProviders` 行 688-690 再移出 | 进程已拉起但未发布时挂在同一份等待记录上，这是单实例的关键保障（1.4 点 3） |
| 为什么资料员报到比 App 的 onCreate 还早 | `ActivityThread.handleBindApplication`（行 6522）：行 6792 `makeApplicationInner` → 行 6816 `installContentProviders` → 行 6831 `callApplicationOnCreate`；`onCreate` 由 `ContentProvider.attachInfo` 行 2451 同步触发 | 顺序固定为「`attachBaseContext` 之后、`Application.onCreate` 之前」，所以 Provider `onCreate` 不能耗时（Q1） |

**本轮过关标准**：合上文档，能用「登记簿 + 请人 + 留联系方式/干等 + 回电」讲清一次冷启动 `query` 的解析、等待与唤醒，并说出 10 秒 publish 超时与 20 秒 ready 超时后果不同。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：普通 App 等 Provider 发布时阻塞在哪？AMS 的 Binder 线程会被占住吗？
   - **答**：不会。`caller != null` 时 AMS 只发 `WAIT_FOR_CONTENT_PROVIDER_TIMEOUT_MSG`（行 554-557）并在行 564 立刻返回 `provider` 为 null 的 holder；客户端 `acquireProvider` 在行 7083-7093 识别后 `key.mLock.wait(READY_TIMEOUT)`（行 7090）阻塞调用方自己的线程。唤醒由 `publishContentProviders` 行 713 `onProviderPublishStatusLocked(true)` → `ContentProviderRecord.java` 行 217 `thread.notifyContentProviderPublishStatus` → `ActivityThread.java` 行 1930-1931 `notifyAll` 完成。唯一还在 AMS 里 `cpr.wait()` 的是 `caller == null` 外部调用者（行 573-605），且必须先退出 `synchronized (mService)`（行 566）。
   - **源码证据**：2.6 节、2.7 节、Q6；`ContentProviderHelper.java` 行 535-565、行 1924-1934；`ActivityThread.java` 行 7090。
2. **追问**：多线程 / 多进程同时首次访问同一 Provider，如何保证只建一个实例？
   - **答**：三层去重。进程内：`acquireProvider` 行 7076-7078 取全局唯一 `ProviderKey`（`mGetProviderKeys` 行 510）后 `synchronized (key)` 串行化；AMS 内：分支判定在 `synchronized (mService)`（行 166）里，`mLaunchingProviders`（行 100）+ 行 431-437 线性查找保证同一 `cpr` 不被拉两次；发布阶段：`installProvider` 行 7551 `synchronized (mProviderMap)` + 行 7557-7563「lost the race, using existing local provider」兜底。
   - **源码证据**：2.5 节、2.7 节、Q3。
3. **追问**：stable 和 unstable 有什么区别？Provider 进程死了调用方会怎样？
   - **答**：`ContentProviderConnection.java` 行 48/50 各持一个计数。`removeDyingProviderLocked`（行 1706）里：`conn.stableCount() > 0` 且非 persistent 时 `killLocked("depends on provider ...", REASON_DEPENDENCY_DIED)`（行 1751-1755），客户端被连坐杀；否则行 1763-1765 只调 `unstableProviderDied`。`ContentResolver.query` 标准写法先 `acquireUnstableProvider`（行 1203），捕获 `DeadObjectException` 后 `unstableProviderDied` + 降级 stable 重试（行 1225-1226，见 Q4）。
   - **源码证据**：2.9 节、Q4、Q10、8.4。
4. **追问**：publish 超时 10 秒与 ready 超时 20 秒，后果有什么不同？
   - **答**：两者都在 `ContentResolver.java` 行 786-795，均乘 `Build.HW_TIMEOUT_MULTIPLIER`。`CONTENT_PROVIDER_PUBLISH_TIMEOUT_MILLIS` 默认 10s，由 `attachApplicationLocked` 埋下（AMS 行 4885-4890），到点 `processContentProviderPublishTimedOutLocked`（`ContentProviderHelper.java` 行 1159-1161）调 `removeProcessLocked(..., REASON_INITIALIZATION_FAILURE, ..., "timeout publishing content providers")` **直接移除进程**；`CONTENT_PROVIDER_READY_TIMEOUT_MILLIS` 默认 20s（PUBLISH + 10s），到期只触发 `onProviderPublishStatusLocked(false)`，`acquireProvider` 返回 null，进程还在。重试上限 `MAX_RETRY_COUNT = 3`（`ContentProviderRecord.java` 行 43），行 1709 超限后 `always = true` 放弃。
   - **源码证据**：1.4 点 6、2.9 节、Q7、8.1 第 3 条。
5. **追问**：Provider 的 `onCreate` 和 `Application.onCreate` 谁先执行？
   - **答**：Provider 先，且晚于 `attachBaseContext`。`handleBindApplication`（行 6522）顺序固定：行 6792 `makeApplicationInner` → 行 6816 `installContentProviders` → 行 6831 `callApplicationOnCreate`；Provider `onCreate` 由 `ContentProvider.attachInfo`（`ContentProvider.java` 行 2451）同步触发。这也是「Provider `onCreate` 不能耗时」的原因（10s publish 超时）。
   - **源码证据**：1.4 点 4、2.7 节、Q1。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「调用方 Binder 线程在 AMS 里 `cpr.wait()` 挂住」→ 本基线只对 `caller == null` 的外部调用者成立（行 573-605），普通 App 由客户端 `key.mLock.wait`（行 7090）等待（版本形态提示第 2 条、2.6、Q6）。
- **反例 2**：「Provider 进程死了，调用方一定被连坐杀」→ 不一定。只有持 stable 引用且非 persistent（行 1751-1755 排除 `isPersistent()` 与 `MY_PID`，见 Q10）才 `killLocked(REASON_DEPENDENCY_DIED)`；unstable 只收 `unstableProviderDied`（行 1763-1765）。
- **反例 3**：「两个超时都是等不到就杀进程」→ 错。10s publish 超时移除进程（行 1159-1161），20s ready 超时只让 `acquireProvider` 返回 null（Q7、8.1 第 3 条）。
- **反例 4**：「跨用户访问一定走到 user 0」→ 错。只有 `isSingleton(...)` 且 `isValidSingletonCall(...)`（行 192-195）同时成立才回退 `USER_SYSTEM`，否则行 208-209 置 `cpr = null` 重查（8.1 第 1 条、Q8）。
- **反例 5**：「`releaseProvider` 立刻回收」→ 不会。客户端延迟 1s（`ActivityThread.java` 行 7315 / `CONTENT_PROVIDER_RETAIN_TIME` 行 288），AMS 再延迟 5s（`ContentProviderHelper.java` 行 1427-1432）（Q9、8.4）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 还在 AMS 里找 `getContentProviderImpl`，或说不出 `ContentProviderHelper` 与 AMS 的「壳-核」关系 → 回看版本形态提示、2.4、7.3 第 1 段。
2. 讲不清两条唤醒通道（行 712 `dst.notifyAll` / 行 713 `onProviderPublishStatusLocked`）与两种等待（`caller` 分支）→ 回看 2.6、2.7、Q6。
3. 把 stable/unstable 说成「强弱计数」却讲不出死亡后果差异 → 回看 2.9、Q4、Q10、8.4。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把「单实例 + 等待发布 + 依赖死亡传播」迁移到实际排障场景。

**三句话压缩版**：
1. **是什么**：ContentProvider 是 AMS（实际业务在 `ContentProviderHelper`）按 authority 索引、以 `ContentProviderRecord` 托管的跨进程单例，用 stable/unstable 双引用计数表达依赖强度。
2. **怎么走**：`ContentResolver.query` 行 1203 → `ActivityThread.acquireProvider` 行 7062 → 本地缓存 `acquireExistingProvider` 行 7207 未命中才 `getContentProvider` 行 7079 → `getContentProviderImpl` 行 158 三分支（已发布 行 230 / 需拉起 行 316 / `canRunHere` 行 233）→ `resolveContentProvider` 行 319 → `mLaunchingProviders` 去重 行 431-437 → `startProcessLocked` 行 492 → 入表 行 509 → 埋超时 行 554 → 客户端 `key.mLock.wait` 行 7090 → 新进程 `handleBindApplication` 行 6522 → `installContentProviders` 行 6816 → `onCreate`（`ContentProvider.java` 行 2451）→ `publishContentProviders` 行 7054 → AMS 行 689-713 唤醒 → 计数持有。
3. **为什么/边界**：三条分支因为等待策略与超时不同；`mLaunchingProviders` 保证进程只起一次；等待挪回客户端避免占死 AMS 锁（行 535-565 对行 566-605）；两级超时 10s 杀进程 / 20s 返回 null；双层延迟 1s + 5s 抑制进程抖启停；Binder 序列化、URI 授权、PKMS 内部、Clone Profile 属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 中间画 `getContentProviderImpl`（158）的三叉树：左叉「已发布 230」，中叉「需拉起 316」，右叉「`canRunHere` 233」；树下写 `ProviderMap` 四张表（56-63）与等待列表 `mLaunchingProviders`（100）；中叉往右画 `startProcessLocked`（492）→ `ActivityThread.handleBindApplication`（6522，内部 6792 → 6816 → 6831）→ `publishContentProviders`（7054）；中间画一条向左的唤醒箭头「`notifyContentProviderPublishStatus` 1924」，一条向右的等待箭头「客户端 `key.mLock.wait` 7090」；上方标两个超时「publish 10s / ready 20s」，下方标「1s + 5s 双层延迟」与「stable → 1751 连坐 / unstable → 1765 回调」。

**迁移题（换场景仍用同一框架）**：
- 问题：线上出现「App 访问某个系统 Provider 后，对方进程被杀，App 也一起挂了」，怎么用本专题框架排查？
- 参考思路：同——调用链仍是 `acquireProvider` → `ContentProviderConnection` → `removeDyingProviderLocked`；不同——`ContentResolver.query` 标准写法先 unstable（行 1203）、`DeadObjectException` 后才降级 stable（行 1225-1226 见 Q4），只有降级后持 stable 才会在行 1751-1755 被 `killLocked(REASON_DEPENDENCY_DIED)`；persistent 进程与 `MY_PID` 被排除（行 1753），所以能挂的只有普通 App。排查用 `adb shell dumpsys activity providers` 看连接计数，日志里搜 "depends on provider"（行 1756 文案，见第 5 章阶段四第 3 条）。
- **参考思路的正确性提示**：行 1225-1226 的行号引自 Q4 原文；`dumpsys activity providers` 的实现见 8.2（`ContentProviderHelper.java` 行 1844）。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出 `getContentProviderImpl` 三条分支并标出 `ContentProviderHelper.java` 行 158 / 230 / 316 与 `ProviderMap` 行 56-63。
2. 解释「普通 App 等 Provider 发布时不占 AMS Binder 线程」，写出两条唤醒通道（行 712 / 713）并标出客户端 `key.mLock.wait` 行 7090 与 AMS 行 1924-1934。
3. 给定「Provider 进程冷启动即闪退」，按 `ContentResolver.java` 行 786 → AMS 行 4886 → `ContentProviderHelper.java` 行 1159 说明它与 Provider `onCreate`（`ContentProvider.java` 行 2451）耗时过长的因果关系。

**回到原文补课路径**：
- 数据结构与通道：回看 1.4 七个设计点、第 5 章阶段一四结构。
- 冷启动主链：回看第 5 章阶段二 1-9 步、3.1 时序图。
- 等待与唤醒：回看 2.6-2.7、Q6。
- 引用计数与释放：回看 2.8、Q9、8.4。
- 死亡清理与多用户：回看 2.9、Q4、Q7、Q8、Q10、8.1。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../16_debugging/AMS调试手册.md)。
