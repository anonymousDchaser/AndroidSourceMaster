# Zygote 与应用进程孵化 · 源码陪读

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`boot/04_zygote/Zygote启动与进程孵化.md`](../../04_zygote/Zygote启动与进程孵化.md)
> **前置知识**：知道 `init` 通过 rc 启动 `app_process`；知道 `fork` 会复制父进程地址空间；了解 ART 的类预加载/写时复制（COW）概念。不需要先读 Zygote 源码。
> **预计时长**：2 小时（Stage 1 约 20 分钟，Stage 2-4 各 30 分钟，Stage 5 约 20 分钟）。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）。行号均为基线源码实测。

**关键行号速查表**：

| 时间点 | 调用方 / 实现方 | 核实行号 |
|---|---|---|
| zygote service | `system/core/rootdir/init.zygote64_32.rc` | 1-6 |
| `app_main` 入口 | `frameworks/base/cmds/app_process/app_main.cpp` `main` | 173 |
| 解析 `--zygote` | 同上 | 266 |
| 解析 `--start-system-server` | 同上 | 269 |
| 启动 Java 类 | 同上 `runtime.start("...ZygoteInit")` | 336 |
| `ZygoteInit.main` | `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` | 883 |
| 预加载 | 同上 `preload` | 164 |
| 懒预加载 | 同上 `lazyPreload` | 196 |
| 创建 ZygoteServer | 同上 | 981 |
| fork system_server | 同上 `forkSystemServer` | 727 / 814 |
| 进入 accept 循环 | 同上 `runSelectLoop` | 1002 |
| ZygoteServer 类 | `.../ZygoteServer.java` | 48 / 172 / 198 |
| accept 循环 | 同上 | 442 |
| 处理 app 请求 | `.../ZygoteConnection.java` `processCommand` | 120 |
| fork app | 同上 `Zygote.forkAndSpecialize` | 256 |
| 子进程入口 | 同上 `handleChildProc` | 517 |
| fork 系统服务 | `.../Zygote.java` `forkSystemServer` | 485 |

---

## Stage 1：从 init.rc 到 app_process

**打开**：`源码根目录\system\core\rootdir\init.zygote64_32.rc` 行 **1-24**；`frameworks/base/cmds/app_process/app_main.cpp` 行 **173-342**。

**先看什么（带着问题）**：zygote 的进程名是什么？`--zygote` 与 `--start-system-server` 分别控制什么？为什么有两个 zygote（64/32）？

**答案要点（读完核对）**：
1. rc 定义 `service zygote /system/bin/app_process64 -Xzygote /system/bin --zygote --start-system-server --socket-name=zygote`（`init.zygote64_32.rc:1`），`class main`（:2），`socket zygote stream 660 root system`（:6）。
2. `app_main` 的 `main`（`app_main.cpp:173`）解析参数：`--zygote`（266）置 `zygote=true`，`--start-system-server`（269）追加 `start-system-server` 参数，最终 `runtime.start("com.android.internal.os.ZygoteInit", args, zygote)`（336）。
3. 64/32 双 zygote 是为了同时支持 64 位与 32 位 App；`zygote_secondary` 在 :19-24 定义，ABI 列表由 `ro.zygote` 决定。
4. init 只负责 fork/exec 与监督；真正的 Java 世界从 `ZygoteInit.main` 开始。

**自测问题**：`--start-system-server` 是谁解析的？如果去掉它，system_server 还会起来吗？

---

## Stage 2：ZygoteInit.main 的三件事

**打开**：`源码根目录\frameworks\base\core\java\com\android\internal\os\ZygoteInit.java` 行 **883-1010**；预加载 `preload` 行 **164-200**。

**先看什么（带着问题）**：`main` 里先做什么、后做什么？预加载了什么？`--enable-lazy-preload` 改变了什么？

**答案要点（读完核对）**：
1. `main`（883）先 `registerZygoteSocket`（创建/绑定 socket），再 `preload`（954）加载常用类/资源/共享库，然后 `new ZygoteServer`（981），最后 `runSelectLoop`（1002）。
2. `preload`（164）分 `preloadClasses`、`preloadResources`、`preloadSharedLibraries`、`preloadTextResources`；目的是让 App fork 后直接命中已加载的类，减少启动时间。
3. `--enable-lazy-preload`（917）时走 `lazyPreload`（196），把部分预加载推迟到第一次使用时；能缩短 zygote 启动，但首次 App 启动可能变慢。
4. 预加载发生在 fork 之前，因此子进程通过 COW 共享这些页；这是 Android 进程启动快的核心。

**自测问题**：为什么预加载必须在 fork 之前？如果在 fork 之后加载，COW 还能省内存吗？

---

## Stage 3：fork system_server——开机的第一个 Java 子进程

**打开**：`ZygoteInit.java` 行 **727-830**（`forkSystemServer`），`Zygote.java` 行 **485**（`forkSystemServer`）。

**先看什么（带着问题）**：system_server 的 uid/gid 是多少？fork 之后子进程怎么进入 `SystemServer.main`？为什么 system_server 不能走普通 App 的 fork 路径？

**答案要点（读完核对）**：
1. `forkSystemServer`（727）先准备 `uid=SYSTEM_UID`、`gid=SYSTEM_GID`、capabilities、runtime flags，再调 `Zygote.forkSystemServer`（814）。
2. `Zygote.forkSystemServer`（`Zygote.java:485`）走 native fork，子进程返回 0，父进程返回 pid。
3. 子进程在 `handleSystemServerProcess` 里把剩余参数传给 `SystemServer.main`（`SystemServer.java:664`）；system_server 不使用普通 App 的 `handleChildProc`。
4. system_server 是 zygote 的**第一个** Java 子进程（`--start-system-server`），它再启动 AMS/PKMS/WMS 等服务。

**自测问题**：为什么 system_server 的 fork 要单独一条 `forkSystemServer`，而不是复用 `forkAndSpecialize`？（提示：uid、capabilities、runtime flags、debug 模式都不同。）

---

## Stage 4：fork 普通 App——accept 循环与 specialization

**打开**：`ZygoteServer.java` 行 **442-520**（`runSelectLoop`）；`ZygoteConnection.java` 行 **120-300**（`processCommand`），行 **517**（`handleChildProc`）；`Zygote.java` 行 **357**（`forkAndSpecialize`）。

**先看什么（带着问题）**：AMS 通过什么告诉 zygote「给我 fork 一个 App」？uid/gid/包名/ABI 从哪来？fork 之后子进程怎么执行 `ActivityThread.main`？

**答案要点（读完核对）**：
1. `runSelectLoop`（442）在 zygote socket 上 `accept`，每个连接交给 `ZygoteConnection.processCommand`（120）。
2. `processCommand` 解析 `ZygoteArguments`（uid/gid/gids/runtimeFlags/ABI/包名等），调 `Zygote.forkAndSpecialize`（256）→ `Zygote.java:357`。
3. 子进程走 `handleChildProc`（517），设置进程名、关闭 socket、调用 `RuntimeInit`，最终反射执行 `ActivityThread.main`。
4. 父进程继续 accept；fork 失败/子进程崩溃不会带走 zygote（除非 zygote 自身异常）。

**自测问题**：为什么 App 进程不直接由 AMS fork，而要绕 zygote？（提示：预加载类/资源的 COW、权限降级、统一进程模板。）

---

## Stage 5：USAP 与 lazy preload——启动优化相关

**打开**：`ZygoteInit.java` 行 **196-205、853-880**；`ZygoteServer.java` 行 **198**（USAP socket）。

**先看什么（带着问题）**：USAP 是什么？它和普通 zygote fork 有什么区别？为什么车机/低内存设备更关心它？

**答案要点（读完核对）**：
1. USAP（Unspecialized App Process）是预 fork 的「空壳」进程池，App 启动时直接 specialization，省掉 fork/预加载时间。
2. `ZygoteInit` 通过 `usapSocketName` 创建 USAP pool（`ZygoteServer` 198）；池大小由属性/配置控制。
3. lazy preload（196）把部分预加载延后，缩短 zygote 启动但可能增加首次 App 启动延迟；量产要按场景权衡。
4. 优化 Zygote 时先测 `boot_progress_preload_start/end`，不要凭感觉改预加载列表。

**自测问题**：USAP 池越大越好吗？为什么低内存设备要限制池大小？

---

## 常见误读对照

| 常见说法 | 本基线事实 | 证据 |
|---|---|---|
| zygote 就是 system_server | zygote 是模板进程，system_server 是它 fork 的第一个子进程 | `ZygoteInit.java:727/814` |
| 预加载在 fork 之后 | 必须在 fork 前，子进程才能 COW 共享 | `ZygoteInit.java:164/954` |
| 所有子进程走同一条 fork | system_server 与普通 App 走不同 uid/capabilities 路径 | `Zygote.java:357/485` |
| lazy preload 只快不慢 | zygote 快，首次 App 可能慢 | `ZygoteInit.java:196` |
| USAP 池越大越好 | 受内存与低内存策略限制 | `ZygoteServer.java:198` |

## 读码练习

1. 在 `app_main.cpp` 找 `--zygote` 与 `--start-system-server` 的解析点。
2. 说明 `preload` 加载的四类内容。
3. 对比 `forkSystemServer` 与 `forkAndSpecialize` 的参数差异。
4. 用 `adb shell getprop ro.zygote` 确认本机 ABI 组合。

## 延伸阅读

- `frameworks/base/core/java/com/android/internal/os/ZygoteConnection.java`：App fork 请求的解析与子进程入口。
- `frameworks/base/core/java/com/android/internal/os/ZygoteArguments.java`：uid/gid/ABI 等参数。
- `frameworks/base/core/java/com/android/internal/os/RuntimeInit.java`：子进程通用初始化。
- `frameworks/base/cmds/app_process/app_main.cpp`：参数解析与 `runtime.start`。
- `boot/04_zygote` 专题：USAP、lazy preload 与启动优化。

## 卡点清单

1. **zygote 不是 system_server**：zygote 是模板进程，system_server 是它 fork 的第一个 Java 子进程。
2. **预加载在 fork 之前**：这是 COW 省内存/提速的前提。
3. **两条 fork 路径**：`forkSystemServer` 与 `forkAndSpecialize` 的 uid/capabilities 不同。
4. **`--enable-lazy-preload` 不是免费午餐**：zygote 启动变快，首次 App 启动可能变慢。
5. **USAP 池不是越大越好**：受内存与低内存设备策略限制。
6. 本基线 MTK 可能调整 `ro.zygote` 与预加载列表；读不到某个 ABI 时先看 `getprop ro.zygote`。

## 通关标准

- 能画出 `init.rc → app_process → ZygoteInit.main → preload → ZygoteServer → forkSystemServer/forkAndSpecialize` 的主链。
- 能解释预加载、COW、两条 fork 路径、USAP 四个关键点。
- 能说出 App 启动时 AMS 与 zygote 的交互顺序。
- 能回答本文 5 个自测问题。

## 回到专题

回看 [`boot/04_zygote/Zygote启动与进程孵化.md`](../../04_zygote/Zygote启动与进程孵化.md) 的「2. 核心代码剖析」；再读 [`boot/05_systemserver/SystemServer启动与阶段.md`](../../05_systemserver/SystemServer启动与阶段.md) 看 system_server 起来后做什么。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
