# 全局锁与窗口稳定性 · 源码陪读

> 导航：[总目录](../../README.md) · [WMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`wms/11_lock_stability/全局锁与窗口稳定性.md`](../11_lock_stability/全局锁与窗口稳定性.md)（锁的设计动机、ANR 因果链、面试答案在专题里；本文只给读码路线、诊断脚本与 trace 实操）
> **前置知识**：知道 `synchronized` 的对象锁语义；知道 `system_server` 里 ATMS / WMS / IMS 三个服务的大致职责；了解 `dumpsys window` 能看窗口树；不要求读过 WindowState。
> **预计时长**：3-3.5 小时（Stage 1-2 各 25 分钟，Stage 3 约 45 分钟，Stage 4 约 35 分钟，Stage 5 约 30 分钟，Stage 6 约 50 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。行号均来自实际 `grep -n` / `sed`。

**关键行号速查表**：

| 落点 | 文件 | 核实行号 |
|---|---|---|
| 锁类型（空类） | `WindowManagerGlobalLock.java` | 4-9 |
| ATMS 创建锁 / 别名 / 暴露 | `ActivityTaskManagerService.java` | 374 / 382 / 962-963 |
| SystemServer 持引用 / 取锁 | `SystemServer.java` | 463 / 1168 |
| WMS 字段 / 构造取锁 / 对外暴露 | `WindowManagerService.java` | 597 / 1219 / 7177 |
| addWindow 锁外 / 进锁 | 同上 | 1488 / 1500 |
| relayoutWindow 持锁 | 同上 | 2333 / 2344 |
| pokeDrawLock | 同上 | 2319-2326 |
| setCurrentUser 持锁块 | 同上 | 3694-3717 |
| IMS 回调实现 | `InputManagerCallback.java` | 45 / 76-87 |
| 焦点更新 / 冻结屏幕 | `WindowManagerService.java` | 6144-6149 / 6160-6190 |
| dumpsys 入口 | 同上 | 6941 / 6957 / 6970-7000 |
| dumpsys 分支 | 同上 | 7016 / 7021 / 7026 / 7031 / 7036 |
| ANR 判定入口 | `AnrController.java` | 48 / 63 / 88 / 106 |

**全景时序图**：

```mermaid
sequenceDiagram
    participant ATMS as ActivityTaskManagerService
    participant SS as SystemServer
    participant WMS as WindowManagerService
    participant IMS as InputManagerService
    participant IMC as InputManagerCallback
    participant ANR as AnrController
    participant DUMPSYS as dumpsys window

    ATMS->>ATMS: new WindowManagerGlobalLock 行 374
    ATMS->>ATMS: mGlobalLockWithoutBoost 同对象别名 行 382
    SS->>ATMS: getGlobalLock 行 1168
    SS->>WMS: 传递锁引用
    WMS->>ATMS: 构造取 atm.getGlobalLock 行 1219
    WMS->>WMS: addWindow 锁外 checkAddPermission 行 1488
    WMS->>WMS: 行 1500 进入 synchronized mGlobalLock
    WMS->>WMS: relayoutWindow 行 2344 持锁
    WMS->>WMS: pokeDrawLock 行 2319-2326 持锁查窗口
    WMS->>WMS: setCurrentUser 行 3694-3717 持锁重排
    IMS->>IMC: notifyInputChannelBroken 回调 行 76-87
    IMC->>WMS: synchronized mGlobalLock 入锁 行 81
    IMC->>WMS: windowState.removeIfPossible 行 85
    WMS->>WMS: doStartFreezingDisplay 行 6175 回调 ATMS 行 6188
    WMS->>ATMS: startLaunchPowerMode 行 6188
    ATMS-->>WMS: 返回
    IMS->>ANR: ANR 类回调 行 97-105 不入锁
    DUMPSYS->>WMS: doDump 行 6941 子命令持锁
    WMS-->>DUMPSYS: 输出窗口状态
```

**看图要点**：一把 ATMS 创建的 WindowManagerGlobalLock 串起 WMS 热路径、IMS 回调与 dumpsys，所有排障手段都围绕定位它的持有者与等待者。

---

## Stage 1：这把锁到底是什么——一个空类的使命

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerGlobalLock.java` 全文（行 **1-9**）；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\ActivityTaskManagerService.java` 行 **373-382**、**962-963**。

**先看什么（带着问题）**：
1. 这个类有几个字段、几个方法？为什么可以这么空？
2. 注释里说的 CPU boost 是什么机制？为什么不用 `new Object()`？
3. `mGlobalLockWithoutBoost` 和 `mGlobalLock` 是同一个对象吗？它存在的意义是什么？

**答案要点（读完核对）**：
1. 行 8 `public class WindowManagerGlobalLock {}`，行 9 直接结束，**没有字段也没有方法**。`synchronized` 只要求非 null 对象，空类完全够用。
2. 注释行 4-6 说明：`frameworks/base/services/core/Android.bp` 里有一段针对 WM 临界区的 CPU boost 模式匹配，需要一个**具体类型**来识别 `synchronized (mGlobalLock)`，因此不能用 `Object`。
3. ATMS 行 374 `final WindowManagerGlobalLock mGlobalLock = new WindowManagerGlobalLock();` 是唯一创建点；行 382 `final Object mGlobalLockWithoutBoost = mGlobalLock;` 是同一对象的 `Object` 类型别名，用于已经处在 boost 作用域内时跳过重复提升（如计算 oom-adj）。行 962-963 `getGlobalLock()` 暴露实例。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ATMS as ActivityTaskManagerService
    participant WGL as WindowManagerGlobalLock
    participant BP as CPU boost 规则

    ATMS->>WGL: new WindowManagerGlobalLock 唯一创建点 行 374
    WGL-->>ATMS: 返回锁实例
    ATMS->>ATMS: mGlobalLockWithoutBoost 赋值为同一对象 行 382
    Note over ATMS: 处于 boost 作用域内可跳过重复提升 如计算 oom-adj
    ATMS-->>ATMS: getGlobalLock 暴露实例 行 962-963
    BP->>WGL: 按具体类型识别 synchronized mGlobalLock 注入 CPU boost 注释行 4-6
    WGL-->>BP: 类型锚点成立
    Note over WGL: 行 8-9 空类 无字段无方法 synchronized 只要求非 null 对象
    Note over ATMS: 两个字段指向同一对象 锁的是对象不是变量名
```

**看图要点**：空类无字段无方法，但它是 CPU boost 注入的类型锚点；mGlobalLockWithoutBoost 只是同一对象的别名，不是第二把锁。

**自测问题**：
- 把 `WindowManagerGlobalLock` 换成 `new Object()` 会破坏什么？（提示：类型锚点与 CPU boost 注入。）
- 两个字段指向同一对象，`synchronized` 它们会互斥吗？（提示：锁的是对象，不是变量名。）

---

## Stage 2：共享链——一把锁如何串起 ATMS / WMS

**打开**：
- `源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 **463**、**1168**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **597**、**1214-1222**、**7177**。

**先看什么（带着问题）**：
1. 锁是谁创建的？SystemServer 是创建者还是搬运工？
2. WMS 的 `mGlobalLock` 在哪一行赋值？它和 ATMS 的字段是同一个对象吗？
3. 为什么 SystemServer 要存一份 `mWindowManagerGlobalLock`？

**答案要点（读完核对）**：
1. 创建者是 ATMS（行 374）。SystemServer 只是启动 ATMS 后取锁：行 1168 `mWindowManagerGlobalLock = atm.getGlobalLock();`，字段声明在行 463。
2. WMS 字段在行 597 `final WindowManagerGlobalLock mGlobalLock;`，构造函数行 1219 `mGlobalLock = atm.getGlobalLock();`（紧邻行 1218 `installLock(this, INDEX_WINDOW)`），拿到的是**同一实例**。
3. SystemServer 存引用是为了在后续启动阶段把锁交给其它服务/工具（以及保持生命周期），它不做窗口决策。
4. WMS 行 7177 还有一个 `getGlobalLock()` 对外返回，供同进程其它组件使用。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ATMS as ActivityTaskManagerService
    participant SS as SystemServer
    participant WMS as WindowManagerService

    ATMS->>ATMS: 创建 WindowManagerGlobalLock 行 374
    SS->>ATMS: atm.getGlobalLock 行 1168
    ATMS-->>SS: 返回同一实例
    SS->>SS: 保存到 mWindowManagerGlobalLock 字段 行 463
    SS->>WMS: 传递锁引用
    WMS->>ATMS: 构造函数 atm.getGlobalLock 行 1219
    ATMS-->>WMS: 返回同一实例
    Note over WMS: 字段声明行 597 final WindowManagerGlobalLock
    WMS-->>SS: getGlobalLock 对外暴露 行 7177
    Note over ATMS,WMS: 同一把锁串起 ATMS 与 WMS 以及 IMS 回调
```

**看图要点**：锁由 ATMS 创建，SystemServer 只搬运引用，WMS 构造时取同一实例，三者共享的始终是同一个对象。

**自测问题**：
- 为什么说「全局」不是指「全系统所有锁」，而是指「ATMS/WMS/IMS 回调共用一把」？
- 如果 WMS 自己 `new` 一把锁，`setCurrentUser` 还能保证 Activity 栈与窗口树同时更新吗？

---

## Stage 3：持锁边界——锁外做什么、锁内做什么

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1484-1502**（addWindow 锁外/进锁）、行 **2317-2326**（pokeDrawLock）、行 **2333-2345**（relayoutWindow）、行 **3694-3717**（setCurrentUser）。

**先看什么（带着问题）**：
1. `addWindow` 的 `checkAddPermission` 与 `clearCallingIdentity` 为什么在锁外？
2. `pokeDrawLock` 为什么也必须拿全局锁？
3. `relayoutWindow` 从哪一行开始持锁？它为什么是每帧热点？
4. `setCurrentUser` 在锁内做了哪些「重活」？

**答案要点（读完核对）**：
1. 行 1488 `mPolicy.checkAddPermission(...)` 只读类型权限，失败行 1490-1491 直接返回；行 1495-1497 取 `callingUid/callingPid` 并清 Binder 身份；这些都不碰窗口树，所以放锁外缩短持锁时间。行 1500 才进 `synchronized (mGlobalLock)`。
2. 行 2319-2326：`pokeDrawLock` 是 App 的「我还在画」心跳，要查 `windowForClientLocked` 并调 `window.pokeDrawLockLw(mDrawLockTimeoutMillis)`，必须与窗口删除/布局互斥，否则会操作已销毁窗口。
3. 行 2333 签名，行 2344 `synchronized (mGlobalLock)`；每帧 relayout 都会进来，所以它是锁竞争最热的位置。
4. 行 3695 持锁到 3716：换用户（3696-3697）、通知 Policy（3698）、整树 `switchUser`（3702）、`performSurfacePlacement`（3703）、按用户改密度（3710-3714）。其中布局是重操作，是「切用户卡顿」的主要来源。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant APP as App
    participant UC as UserController
    participant WMS as WindowManagerService

    APP->>WMS: addWindow 行 1484
    WMS->>WMS: mPolicy.checkAddPermission 锁外 行 1488
    alt 权限检查失败
        WMS-->>APP: 直接返回 行 1490-1491
    else 权限通过
        WMS->>WMS: 取 callingUid 与 callingPid 并 clearCallingIdentity 锁外 行 1495-1497
        WMS->>WMS: synchronized mGlobalLock 行 1500
    end
    APP->>WMS: pokeDrawLock 行 2319-2326
    WMS->>WMS: 持锁查 windowForClientLocked 与 pokeDrawLockLw
    APP->>WMS: relayoutWindow 行 2333
    WMS->>WMS: 行 2344 进入 synchronized mGlobalLock 每帧热点
    UC->>WMS: setCurrentUser 行 3694
    WMS->>WMS: 行 3695 到 3716 持锁换用户 switchUser 与布局
    Note over WMS: 锁内重活是切用户卡顿的主要来源 行 3703 performSurfacePlacement
    Note over WMS: 锁内不做 I/O 与跨进程重计算 是 WMS 定制铁律
```

**看图要点**：addWindow 把权限检查与清身份放锁外，pokeDrawLock 与 relayoutWindow 必须持锁，setCurrentUser 的锁内布局是最重的部分。

**自测问题**：
- `mDrawLockTimeoutMillis` 从哪来？厂商能否改？（提示：行 557 字段、行 1233-1234 读资源 `config_drawLockTimeoutMillis`。）
- 为什么「锁内不做 I/O、不做跨进程重计算」是 WMS 定制铁律？

---

## Stage 4：IMS 回调、焦点与冻结屏幕——锁嵌套点

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputManagerCallback.java` 行 **45**、**76-87**、**97-105**、**116**、**243**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **6144-6149**、**6155-6200**。

**先看什么（带着问题）**：
1. IMS 自己持有 `mGlobalLock` 吗？它怎么「共享」？
2. `notifyInputChannelBroken` 在锁里做了什么？ANR 通知为什么反而不用锁？
3. `updateFocusedWindowLocked` 的 Trace tag 是什么？为什么可观测很重要？
4. `doStartFreezingDisplay` 在持锁时回调了谁？这为什么是死锁风险点？

**答案要点（读完核对）**：
1. IMS **不直接持有**锁。它只保存 `WindowManagerCallbacks` 引用并回调；WMS 侧实现是 `InputManagerCallback implements InputManagerService.WindowManagerCallbacks`（行 45）。需要改窗口树的回调由 WMS 侧 `synchronized (mService.mGlobalLock)` 入锁（行 81）。
2. 行 76-87：`notifyInputChannelBroken` 在行 81 入锁，从 `mService.mInputToWindowMap.get(token)` 取窗口（行 82），`windowState.removeIfPossible()`（行 85）。ANR 类回调行 97-105 只转给 `mAnrController`，不改窗口树，所以不入锁。
3. 行 6144-6149 `updateFocusedWindowLocked`，Trace tag 为 `wmUpdateFocus`；systrace 里能直接看到这段耗时。
4. 行 6160 是 4 参 `startFreezingDisplay`，行 6174 `Trace.traceBegin(..., "WMS.doStartFreezingDisplay")`，行 6175 调 `doStartFreezingDisplay`（声明在行 6179）；行 6185 `mScreenFrozenLock.acquire()`，行 6188 `mAtmService.startLaunchPowerMode(...)`，行 6190 `mDisplayFrozen = true`。**WMS 持全局锁回调 ATMS**，若 ATMS 侧反向等待 WMS 的其它锁，就构成环。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant IMS as InputManagerService
    participant IMC as InputManagerCallback
    participant WMS as WindowManagerService
    participant ANR as AnrController
    participant ATMS as ActivityTaskManagerService

    IMS->>IMC: notifyInputChannelBroken 回调 行 76-87
    IMC->>WMS: synchronized mService.mGlobalLock 入锁 行 81
    IMC->>WMS: mInputToWindowMap.get token 行 82
    WMS-->>IMC: 返回 WindowState
    IMC->>WMS: windowState.removeIfPossible 行 85
    IMS->>IMC: ANR 类回调 行 97-105
    IMC->>ANR: 转给 mAnrController 不入锁
    ANR-->>IMC: 处理完成
    WMS->>WMS: updateFocusedWindowLocked 行 6144 Trace tag wmUpdateFocus
    WMS->>WMS: startFreezingDisplay 行 6160 与 doStartFreezingDisplay 行 6175
    WMS->>WMS: mScreenFrozenLock.acquire 行 6185
    WMS->>ATMS: startLaunchPowerMode 行 6188
    ATMS-->>WMS: 返回
    WMS->>WMS: mDisplayFrozen 置 true 行 6190
    Note over WMS: 持全局锁回调 ATMS 是死锁风险点
```

**看图要点**：IMS 不持锁，入锁的是 WMS 侧 InputManagerCallback；ANR 回调不入锁，冻结屏幕在持全局锁时回调 ATMS 是死锁风险点。

**自测问题**：
- 为什么说「IMS 与 WMS 共享锁」这个说法只说对了一半？
- 冻结屏幕期间为什么只允许跟踪一个 Display？（提示：行 6193-6194 注释。）

---

## Stage 5：诊断入口——dumpsys window 的权威清单

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **6870-6871**（`dumpLastANRLocked`）、**6941-6957**（`doDump` 与权限）、**6970-7000**（帮助文本）、**7016-7046**（子命令分支）。

**先看什么（带着问题）**：
1. `dumpsys window` 的帮助文本在哪几行？它列了哪些子命令？
2. 每个子命令分支为什么都 `synchronized (mGlobalLock)`？这会有什么副作用？
3. 排查 ANR 应该先看哪个子命令？
4. `-a` 与 `--proto` 分别走哪条路？

**答案要点（读完核对）**：
1. 行 6941 `doDump`；行 6957 `DumpUtils.checkDumpPermission(...)` 是权限门槛；行 6970-7000 是帮助文本，列出 `lastanr / policy / animator / sessions / surfaces / displays / tokens / windows / package-config / trace`。
2. 行 7000-7006 proto 分支在 `synchronized (mGlobalLock)` 内 `dumpDebugLocked`；行 7016 `lastanr`、7021 `policy`、7026 `animator`、7031 `sessions`、7036 `displays`、7041 `tokens`、7046 `windows` 每个分支都持锁。**dump 是只读观察，但会阻塞 addWindow/relayout/pokeDrawLock**，线上避免频繁 `-a`。
3. 先看 `adb shell dumpsys window lastanr`（行 7016-7019 调 `dumpLastANRLocked`，实现行 6870），它直接给最后一次 ANR 的窗口现场。
4. `-a` 走 `dumpAll = true`，输出全量状态；`--proto` 走行 7000-7006 的 `ProtoOutputStream`。两者持锁时间都更长。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant WMS as WindowManagerService
    participant DUTIL as DumpUtils
    participant PO as ProtoOutputStream

    ADB->>WMS: dumpsys window 子命令
    WMS->>WMS: doDump 行 6941
    WMS->>DUTIL: checkDumpPermission 行 6957
    DUTIL-->>WMS: 权限通过
    alt 子命令为 lastanr
        WMS->>WMS: synchronized mGlobalLock 行 7016
        WMS->>WMS: dumpLastANRLocked 行 6870
        WMS-->>ADB: 最后一次 ANR 的窗口现场
    else 子命令为 policy 或 windows 或 displays 等
        WMS->>WMS: 各分支 synchronized mGlobalLock 行 7021 到 7046
        WMS-->>ADB: 对应窗口状态
    else 参数为 proto
        WMS->>PO: dumpDebugLocked 行 7000-7006
        PO-->>WMS: 写入 proto 数据
        WMS-->>ADB: ProtoOutputStream 输出
    end
    Note over WMS: 帮助文本行 6970-7000 列出 lastanr policy animator sessions surfaces displays tokens windows
    Note over WMS: dump 持锁会阻塞 addWindow 与 relayout 线上避免频繁 -a
```

**看图要点**：dumpsys window 必须先过 dump 权限，各子命令分支都在全局锁内输出，线上排查优先用 lastanr 或精准子命令而不是 -a。

**自测问题**：
- 为什么 `dumpsys window displays` 比 `dumpsys window -a` 更适合线上排查？
- `lastanr` 的输出来自哪个方法？它需要权限吗？

---

## Stage 6：拿真实 traces 找持锁点（实操）

> 这一节不引用任何虚构 trace 行号。你要做的是在**自己的设备**上抓一份 trace，再按下面的检查表定位。抓不到就退回到 `dumpsys window lastanr`，不要猜。

**打开**：不需要源码；准备一台可 `adb root` 的工程机或 userdebug 设备。

**先看什么（带着问题）**：
1. trace 里哪个线程是 WMS 主线程？哪个是 system_server 主线程？
2. 「waiting to lock」和「held by tid」分别代表谁在等、谁在占？
3. 占用者当前栈顶停在 WMS 的哪个方法？这个方法是否在 Stage 3/4 的持锁清单里？
4. 等待者是不是 `relayoutWindow` / `pokeDrawLock` / `notifyInputChannelBroken`？

**操作步骤**：
```bash
# 1) 先拿 ANR 现场（最轻量，优先）
adb shell dumpsys window lastanr > lastanr.txt

# 2) 抓 Java trace（userdebug/root）
adb root
adb shell kill -3 $(adb shell pidof system_server)
adb shell ls -lt /data/anr/ | head
adb pull /data/anr/  ./anr_traces/

# 3) 或者直接抓 system_server 的 Java 栈（设备支持时）
adb shell debuggerd -j $(adb shell pidof system_server) > system_server_java.txt

# 4) 需要时间线时配合 atrace
adb shell atrace wm am input --time=5 > wm_trace.txt
```

**解析检查表**：
1. 先找线程名：WMS 的内部动画/布局工作跑在 `android.display`（`DisplayThread`，`DisplayThread.java` 行 38 命名）；外部 Binder 调用落在 `Binder:xxxx_y` 线程；system_server 主线程是 `main`。`setCurrentUser` 由 UserController 本地调用时通常在 `main` 上执行。
2. 在 trace 里搜 `WindowManagerGlobalLock`，会看到类似下面的**结构模板**（尖括号是占位符，不是真实数值）：
   ```
   "Binder:1234_5" ... Blocked
     - waiting to lock <0xXXXX> (a com.android.server.wm.WindowManagerGlobalLock) held by tid=<A>
   "main" ... Runnable
     - locked <0xXXXX> (a com.android.server.wm.WindowManagerGlobalLock)
       at com.android.server.wm.WindowManagerService.setCurrentUser(...)
   ```
3. 把 `<A>` 的 tid 反查线程名，得到「谁持有」；再看它的栈顶方法：若是 `setCurrentUser` / `performSurfacePlacement` / `doStartFreezingDisplay`，就命中本文 Stage 3/4 的重操作。
4. 看等待者的栈：若是 `relayoutWindow`，说明应用每帧布局被卡；若是 `pokeDrawLock`，说明绘制心跳被卡，draw lock 超时后可能被判无响应；若是 `InputManagerCallback.notifyInputChannelBroken`，说明输入侧删窗口被卡。
5. 用 `atrace` 的 `wmUpdateFocus` / `WMS.doStartFreezingDisplay` / `performSurfacePlacement` 段核对时间窗口，确认 trace 里的阻塞与 systrace 的耗时段对得上。
6. 最后回到 `lastanr.txt`，看 ANR reason 指向的窗口/进程是否就是等待链上的那个。

**答案要点（读完核对）**：
1. 锁对象在 trace 里显示为 `com.android.server.wm.WindowManagerGlobalLock`，这是最可靠的检索词；不要搜 `mGlobalLock`（字段名不会出现在 monitor 描述里）。
2. `waiting to lock ... held by tid=N` 是**等待者**视角；持有者线程块里会有 `locked <0x...>` 或直接停在临界区方法上。
3. 只有把「持有者栈顶方法」映射回源码行，才能判断是正常长操作还是异常卡死；映射方法就是本文 Stage 3/4 的清单。
4. 如果 trace 里根本找不到 `WindowManagerGlobalLock`，说明这次卡顿不是这把锁造成，转去查 Binder、AMS 锁或 SF。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant SS as system_server
    participant AT as atrace
    participant TR as trace 文本
    participant WMS as WindowManagerService

    ADB->>ADB: dumpsys window lastanr 先拿 ANR 现场 行 7016
    ADB->>SS: adb root 与 kill -3 抓 Java trace
    SS-->>ADB: 生成 /data/anr 转储
    ADB->>AT: atrace wm am input --time=5
    AT-->>ADB: 输出 wm_trace 时间线
    ADB->>TR: 搜索 WindowManagerGlobalLock
    TR-->>ADB: waiting to lock 与 held by tid 记录
    ADB->>SS: 按 tid 反查持有者线程名
    SS-->>ADB: 返回线程名与栈顶方法
    alt 栈顶是 setCurrentUser 或 performSurfacePlacement 或 doStartFreezingDisplay
        ADB->>WMS: 映射回 Stage 3 与 Stage 4 持锁清单
    else 等待者是 relayoutWindow 或 pokeDrawLock 或 notifyInputChannelBroken
        ADB->>WMS: 判断应用每帧布局或绘制心跳被卡
    end
    WMS-->>ADB: 定位持有者与等待方
    Note over ADB: 找不到 WindowManagerGlobalLock 则不是这把锁造成 转查 Binder 或 AMS 或 SF
```

**看图要点**：先拿 lastanr 与 Java trace，再在 trace 里搜 WindowManagerGlobalLock 找 waiting to lock 与 held by tid，把持有者栈顶映射回 Stage 3 与 Stage 4 的持锁清单。

**自测问题**：
- trace 显示 `main` 在 `setCurrentUser` 持锁，某个 `Binder:` 线程在 `relayoutWindow` 等待，这解释了什么用户现象？
- 为什么不能只凭「waiting to lock」就断定是 WMS 的锅？（提示：还要看持有者栈顶与持锁时长。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **IMS 不持锁**：IMS 只保存 `WindowManagerCallbacks`，真正 `synchronized (mService.mGlobalLock)` 的是 WMS 侧的 `InputManagerCallback`（行 81）。说「IMS 持有 WMS 锁」是错的。
2. **空类不是废类**：`WindowManagerGlobalLock` 行 8-9 为空，但它是 CPU boost 注入的类型锚点（注释行 4-6），删掉会破坏临界区识别。
3. **1 行偏移**：专题写 `mScreenFrozenLock.acquire` 行 6184、`startLaunchPowerMode` 行 6187、`mDisplayFrozen = true` 行 6189；本基线实际为 **6185 / 6188 / 6190**，`doStartFreezingDisplay` 声明在 **6179**。以本文为准。
4. **draw lock 超时 ≠ 一定 ANR**：还要看 `AnrController` 的综合判定（入口 `AnrController.java` 行 63/88/106）。
5. **dumpsys 有副作用**：所有子命令分支都持锁（行 7016/7021/7026/7031/7036/7041/7046），`-a` 持锁更久，线上优先用精准子命令。
6. **`lastanr` 是快照不是实时**：它来自 `dumpLastANRLocked`（行 6870），只能看最后一次 ANR；持续卡顿要抓 trace。
7. **锁内回调 Policy 是设计内行为**：`setCurrentUser` 行 3698 通知 `PhoneWindowManager.setCurrentUserLw`（行 5605），不是 bug；风险在于回调链拉长持锁时间。
8. **`mGlobalLockWithoutBoost` 不是另一把锁**：它与 `mGlobalLock` 同对象（ATMS 行 382），只是跳过重复 boost。

---

## 通关标准

- 能用自己的话讲出主链：**ATMS 创建 WindowManagerGlobalLock → SystemServer 取锁 → WMS 构造取同一实例 → addWindow/relayout/setCurrentUser 持锁改窗口树 → IMS 回调经 InputManagerCallback 入锁 → 出问题用 dumpsys window / trace 定位**。
- 能在源码里指出关键分支：锁外权限检查（行 1488）vs 锁内插入（行 1500）、draw lock 心跳（行 2319）、切用户持锁块（行 3694-3717）、冻结屏幕回调 ATMS（行 6188）。
- 能独立完成 Stage 6：抓一份 trace，找到 `WindowManagerGlobalLock` 的持有者与等待者，并把持有者栈顶映射回本文的持锁清单。
- 能回答本文全部自测问题，尤其是「IMS 到底持不持锁」与「dumpsys 为什么也会卡」。

---

## 回到专题

读完回到 [`全局锁与窗口稳定性.md`](../11_lock_stability/全局锁与窗口稳定性.md)，按章节复核：

- 第 1 章「功能说明与设计理念」——对照「为什么用空类」「为什么共享一把锁」两条动机。
- 第 2 章 2.1-2.7——逐段对照本文 Stage 1-5；2.4 的 draw lock 因果链要能自己复述。
- 第 3 章「执行流程」——用三张图复核「输入回调 → ANR」「锁竞争 → 卡顿」「切用户持锁区间」。
- 第 4 章 Q1/Q2/Q4/Q6/Q7——重点检验能否用本文核实行号作答。
- 第 8 章 8.1 易错点——与本文卡点清单互相印证，尤其是行号偏移与「IMS 不持锁」。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [WMS 版本演进](../15_version_diff/WMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [WMS 调试手册](../16_debugging/WMS调试手册.md)。
