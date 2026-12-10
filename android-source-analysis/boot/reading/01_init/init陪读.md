# init 与 init.rc · 源码陪读

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`boot/02_init/init与init.rc.md`](../../02_init/init与init.rc.md)（原理、面试答案、模块关系都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 Linux 用户态第一个进程是 `init`；了解 `init.rc` 的基本语法（`on` / `service` / `class_start` / `trigger`）；知道 SELinux 在 Android 上会限制服务能做什么。不需要预先读过 init 源码。
> **预计时长**：2 小时（Stage 1 约 25 分钟，Stage 2-4 各 25-30 分钟，Stage 5 约 20 分钟）。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）。行号均为基线源码实测；与专题正文差 1 行时以本文为准。

**关键行号速查表**：

| 时间点 | 调用方 / 实现方 | 核实行号 |
|---|---|---|
| 进程入口 | `system/core/init/main.cpp` `main` | 53 |
| 第二阶段分流 | 同上 `SecondStageMain` 调用 | 78 |
| 第一阶段 | `system/core/init/first_stage_init.cpp` `FirstStageMain` | 218 |
| 第二阶段 | `system/core/init/init.cpp` `SecondStageMain` | 932 |
| 解析 rc | 同上 `LoadBootScripts` | 322 |
| 属性服务 | 同上 `StartPropertyService` | 1059 |
| 服务启动 | `system/core/init/service.cpp` `Service::Start` | 553 |
| 按需启动 | 同上 `Service::StartIfNotDisabled` | 738 |
| 服务回收 | 同上 `Service::Reap` | 261 |
| 启动 zygote | `system/core/rootdir/init.rc` | 1037 / 1038 |
| `on boot` | 同上 | 1063 |
| `class_start core/main` | 同上 | 1174 / 1176 |

---

## Stage 1：main 只做「分流」，真正的初始化在第一/第二阶段

**打开**：`源码根目录\system\core\init\main.cpp` 行 **53-82**；`first_stage_init.cpp` 行 **218** 起；`init.cpp` 行 **932** 起。

**先看什么（带着问题）**：`main` 里为什么有 `FirstStageMain` 和 `SecondStageMain` 两个返回值？第一阶段结束时，哪些东西已经就绪、哪些还没有？

**答案要点（读完核对）**：
1. `main`（`main.cpp:53`）按参数分流：带 `subcontext` 进子上下文，否则走第二阶段（`:78`）；默认走第一阶段（`:82`）。
2. `FirstStageMain`（`first_stage_init.cpp:218`）只做「挂载 + 设备 + SELinux 早期准备」：mount `/proc`、`/sys`、`/dev`，创建 `/dev/console`，加载 SELinux policy，最后 `execv` 重新进入 init 的第二阶段。它**不解析 init.rc**。
3. `SecondStageMain`（`init.cpp:932`）才是我们常说的 init：初始化属性、解析 rc、启动服务、进入 `epoll` 循环。
4. 所以「init 启动服务」这句话只对第二阶段成立；第一阶段失败会直接 panic/重启，不会走到 rc。

**自测问题**：为什么第一阶段要 `execv` 自己重新进第二阶段，而不是在同一个进程里继续跑？（提示：SELinux policy、mount namespace、`/dev` 都换了一套。）

---

## Stage 2：第二阶段先起属性服务，再解析 rc

**打开**：`源码根目录\system\core\init\init.cpp` 行 **932-1100**，重点看 `StartPropertyService`（1059）与 `LoadBootScripts`（1092 调用，定义在 322）。

**先看什么（带着问题）**：属性和 rc 谁先？为什么 `on property:xxx=yyy` 能触发动作？`LoadBootScripts` 解析了哪些文件？

**答案要点（读完核对）**：
1. `SecondStageMain` 先 `property_init()`、`StartPropertyService(&property_fd)`（1059），把属性服务 fd 注册进 epoll；之后才 `LoadBootScripts`（1092）。
2. `LoadBootScripts`（322）按顺序解析 `/system/etc/init/hw/init.rc`、`/system/etc/init`、`/vendor/etc/init`、`/odm/etc/init` 等目录；`import` 语句会递归加载。
3. `on property:foo=bar` 不是轮询：属性写入时 property service 会触发对应 trigger，init 在 epoll 循环里执行匹配的 Action。
4. `on boot`（`init.rc:1063`）是第二阶段后期的一个 trigger；`class_start core/main`（1174/1176）按 class 批量拉起服务。

**自测问题**：如果 `StartPropertyService` 失败，`on property` 动作还会执行吗？为什么？

---

## Stage 3：service 不是「启动一次」，而是有状态机

**打开**：`源码根目录\system\core\init\service.cpp` 行 **553-760**（`Service::Start`、`StartIfNotDisabled`），以及 `init.rc` 里 zygote 的 service 定义（`system/core/rootdir/init.zygote64_32.rc:1-6`）。

**先看什么（带着问题）**：`Service::Start` 里 fork 之前做了哪些检查？`oneshot`、`disabled`、`onrestart` 分别在哪生效？为什么 zygote 要 `class main`、`socket zygote`？

**答案要点（读完核对）**：
1. `Service::Start`（553）先检查 `disabled`、`oneshot` 已启动、依赖服务、可执行文件是否存在，再 fork/exec；`StartIfNotDisabled`（738）是 `start` 命令的入口。
2. `oneshot` 服务退出后不再重启；非 oneshot 由 `Service::Reap`（261）在 SIGCHLD 时决定是否重启，`onrestart` 动作在此触发。
3. zygote 的 rc（`init.zygote64_32.rc:1`）声明 `service zygote /system/bin/app_process64 ... --zygote --start-system-server`，`class main`（:2），`socket zygote stream 660 root system`（:6）。`socket` 让 init 创建并传递 fd，Zygote 才能在固定 socket 上 accept。
4. `init.rc:1037` 的 `start zygote` 是 trigger 动作，不是 service 定义；service 定义在 zygote 专属 rc 里。

**自测问题**：zygote 崩溃后为什么会自动重启？`onrestart` 里为什么还要 `restart audioserver/cameraserver`？（提示：它们依赖 zygote 提供的进程模型/服务。）

---

## Stage 4：属性触发与 class 启动——开机顺序的真正来源

**打开**：`源码根目录\system\core\rootdir\init.rc` 行 **1030-1180**；再打开 `system/core/init/action.cpp` / `builtins.cpp` 里 `class_start` 的实现（方法级即可）。

**先看什么（带着问题）**：`on zygote-start`、`on boot`、`class_start core` 谁先谁后？为什么有的服务在 `on boot` 之前就起来了？

**答案要点（读完核对）**：
1. `on zygote-start`（1031/1040/1049 三个加密分支）在 `start zygote` 之前先 `start statsd/netd`，并等待 `odsign.verification.done`。
2. `on boot`（1063）做网络、hostname、sysctl 等基础配置；`class_start hal`（1174）与 `class_start core`（1176）在 `on boot` 的后续动作里批量拉起 HAL/core 服务。
3. 顺序不是「rc 文件从上到下」这么简单：trigger、`class_start`、`exec_start`、`wait_for_prop` 共同决定时序；`on early-init/init/early-fs/fs/post-fs-data` 等早期 trigger 先于 `boot`。
4. 自定义服务要挂对 class/trigger，否则会出现「服务定义了但没起来」——这是最常见的 init.rc 定制错误。

**自测问题**：把自定义服务写成 `service mysvc ... class late_start`，它会在 `on boot` 里被拉起吗？为什么？

---

## Stage 5：从 init 交棒给 Zygote

**打开**：`init.rc:1037`、`init.zygote64_32.rc:1-6`、`frameworks/base/cmds/app_process/app_main.cpp:173`。

**先看什么（带着问题）**：init 怎么知道 zygote 起来了？zygote 的 `--start-system-server` 参数是谁传的？

**答案要点（读完核对）**：
1. init 通过 `socket zygote` 创建 socket 并 fork/exec `app_process64`；zygote 启动后 init 只负责监督（`Service::Reap`），不再参与 Java 世界。
2. `--start-system-server` 来自 zygote 的 rc 命令行（`init.zygote64_32.rc:1`）；`app_main`（`app_main.cpp:173`）解析 `--zygote`、`--start-system-server`，最终 `runtime.start("com.android.internal.os.ZygoteInit", args, zygote)`（约 `:336`）。
3. 从这一刻起，开机链进入 Java 层：Zygote → SystemServer → AMS/PKMS/SF 等。

**自测问题**：init 能看到 system_server 的日志吗？为什么 `logcat` 里 `init` 和 `system_server` 的 tag 是分开的？

---

## 常见误读对照

| 常见说法 | 本基线事实 | 证据 |
|---|---|---|
| init 是一个进程，从头跑到尾 | 分 first/second 两个阶段，第一阶段会 `execv` 重进 | `main.cpp:78/82`、`first_stage_init.cpp:218` |
| init.rc 从上到下顺序执行 | trigger/class/exec 决定顺序，文件顺序只是解析顺序 | `init.rc:1031/1063/1174` |
| start zygote 就是定义 zygote | 定义在 `init.zygote64_32.rc:1`，`on zygote-start` 里才是启动动作 | `init.rc:1037` |
| 服务退出一定会重启 | `oneshot` 不重启；非 oneshot 才走 `Service::Reap` | `service.cpp:261/553` |
| 属性服务在 rc 之后启动 | 先 `StartPropertyService`，再 `LoadBootScripts` | `init.cpp:1059/1092` |

## 读码练习

1. 在 `init.rc` 里找一条 `on property:` 动作，说明它由谁触发。
2. 找一条 `oneshot` 服务，解释它退出后为什么不重启。
3. 把 `class_start core` 与 `class_start main` 的顺序调换，列出可能受影响的 3 个服务。
4. 用 `adb shell getprop init.svc.<服务名>` 验证一个服务的运行状态。

## 延伸阅读

- `system/core/init/README.md`：rc 语法与 trigger 的官方说明。
- `system/core/init/builtins.cpp`：`start`、`class_start`、`exec_start` 的实现。
- `system/core/init/property_service.cpp`：属性写入与 trigger 的衔接。
- `system/core/init/ueventd.cpp`：设备节点与权限，常与 init.rc 的 `chown/chmod` 一起看。
- `boot/02_init` 专题：init.rc 定制的 hook 点与回退。

## 卡点清单

1. **不要把 `init` 当成一个阶段**：第一阶段只挂载/加载 SELinux，第二阶段才解析 rc。
2. **`start zygote` 与 `service zygote` 是两回事**：前者是 trigger 动作，后者是 service 定义。
3. **`class_start` 的顺序不等于文件顺序**：要看 trigger 与 class。
4. **`oneshot` 服务退出不重启**；非 oneshot 才走 `Service::Reap` 的重启逻辑。
5. **SELinux 在第二阶段才完整生效**：第一阶段失败通常是 mount/AVB/加密问题，不是 rc 写错。
6. 本基线 MTK 会在 `init.rc` 前后追加厂商 rc；读不到某个服务时先 `grep -r` 厂商目录，不要断定 AOSP 没定义。

## 通关标准

- 能画出 `main → FirstStageMain → execv → SecondStageMain → StartPropertyService → LoadBootScripts → trigger/class_start → zygote` 的主链。
- 能在源码里指出「第一阶段不解析 rc」「属性和 rc 的先后」「oneshot 与 restart」三个关键分支。
- 能解释一条自定义 service 为什么没起来（class/trigger/disabled/SELinux 四选一）。
- 能回答本文 5 个自测问题。

## 回到专题

回看 [`boot/02_init/init与init.rc.md`](../../02_init/init与init.rc.md) 的「2. 核心代码剖析」与「3. 执行流程」；再读 [`boot/04_zygote/Zygote启动与进程孵化.md`](../../04_zygote/Zygote启动与进程孵化.md) 理解 init 交棒后的下一段。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
