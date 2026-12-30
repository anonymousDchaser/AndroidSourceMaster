# Boot 版本演进与 Android 14/15/16 差异（功能 11）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13（TP1A，MTK 定制分支），本基线行号均由 `ssh` 远端源码实测。
> **重要口径**：本文关于 Android 14/15/16 的内容基于公开 AOSP 文档、Android Developers 行为变更页与 AOSP 代码仓库（`android-14/15/16` 分支/tag）整理，**不是本基线实测**；新版源码只给路径与版本 tag，**不编造新版本行号**。落地前请在对应版本源码上复核。
> 核心文件（新版路径同样适用）：`system/core/init/`、`system/core/rootdir/init.rc`、`system/core/rootdir/init.zygote64_32.rc`、`frameworks/base/cmds/app_process/app_main.cpp`、`frameworks/base/core/java/com/android/internal/os/ZygoteInit.java`、`ZygoteServer.java`、`frameworks/base/services/java/com/android/server/SystemServer.java`、`frameworks/base/core/jni/AndroidRuntime.cpp`、`system/core/bootstat/bootstat.cpp`、`system/core/init/perfboot.py`、`frameworks/native/libs/binder/`、`frameworks/native/cmds/servicemanager/`、`frameworks/base/core/java/android/os/Looper.java`、`Handler.java`、`MessageQueue.java`。
> 一句话摘要：Android 14/15/16 没有推翻「init → ServiceManager → Zygote → SystemServer → AMS/PKMS/SF → Launcher」这条主链；**真正的结构性变化集中在 16 KB page size（15 引入、16 强化）、Binder 动态服务/冻结、后台行为与启动优化工具**。迁移时先判断「是链路变了，还是约束/工具变了」。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本文不是某一个源码模块，而是 Boot 体系的**版本演进层**：把本基线（Android 13）的启动链，放到 Android 14、15、16 的时间轴上，回答三个问题：

1. **哪些东西没变**：init → ServiceManager → Zygote → SystemServer → AMS/PKMS/SF → Launcher 的主链，在 14/15/16 仍然是同一条。
2. **哪些东西变了**：16 KB page size、Binder 动态服务与冻结、后台/前台服务限制、启动优化工具与构建校验。
3. **变了之后怎么迁移、怎么排障**：构建 flag、kernel 配置、native 库对齐、init.rc/zygote 配置、兼容属性、日志与命令。

### 1.2 为什么（Why）——为什么要单独做版本演进

1. **避免「用 13 的结论排 15 的故障」**：启动链的类名/阶段名相对稳定，但 16 KB、动态服务、冻结策略会改变失败模式；只背 13 的日志关键字会误判。
2. **避免「看到新版本目录就以为主链重写」**：14/15/16 的 `init`/`Zygote`/`SystemServer` 仍是同一套进程模型；多数变化是约束与工具，不是拓扑。
3. **给定制项目一个迁移 checklist**：kernel 页大小、prebuilt 对齐、native 库、init.rc、sepolicy、兼容属性、测试，逐项可勾。
4. **给排障人员一个版本坐标**：先确认设备是 13/14/15/16、4 KB 还是 16 KB、是否开了兼容模式，再选命令与日志。
5. **给面试一个「版本感」**：能说清 16 KB 的收益与代价、Binder 动态服务为什么出现，比背 13 的行号更有区分度。

### 1.3 怎么做（How）

一句话：**先画「阶段 × 版本」矩阵，再按「构建/内核 → init/zygote → SystemServer → Binder/Handler → 优化/排障」五个面逐项对比；新版只给路径与 tag，结论标注证据等级。**

```mermaid
graph TD
    BASE["Android 13 基线"]
    V14["Android 14 行为与后台约束"]
    V15["Android 15 16KB 支持与动态服务"]
    V16["Android 16 16KB 强化与兼容模式"]
    BASE --> V14 --> V15 --> V16
    V14 --> C1["FGS/BAL/冻结 对启动完成的影响"]
    V15 --> C2["16KB 构建/内核/兼容属性"]
    V15 --> C3["Binder 动态服务与 freezer"]
    V16 --> C4["prebuilt 校验与兼容模式"]
```

### 1.4 版本矩阵（先看结论）

| 维度 | Android 13（本基线） | Android 14 | Android 15 | Android 16 |
|---|---|---|---|---|
| 启动主链 | init → SM → Zygote → SystemServer | 同 | 同 | 同 |
| 页大小 | 4 KB 为主 | 4 KB 为主 | **支持 16 KB 构建** | **16 KB 强化/兼容模式** |
| Zygote 拓扑 | 64/32 双 zygote，USAP | 同 | 同，secondary 常见 lazy preload | 同 |
| SystemServer | Bootstrap/Core/Other + boot phase | 同，行为约束增加 | 同 | 同 |
| Binder | 静态注册为主 | 动态 AIDL 逐步普及 | `LazyServiceRegistrar`/`interface`/`oneshot` 更常见 | 同 |
| Handler | Java Looper + 命名 ServiceThread | 同 | 同 | 同 |
| 优化工具 | boot_progress/bootstat/perfboot | 同 | 16 KB 带来启动收益 | prebuilt 校验/兼容模式 |

> 读法：**先看「主链」列确认没重写，再看「页大小/Binder」列找真正的差异。**

### 1.5 证据等级（本文强制标注）

| 等级 | 含义 | 本文用法 |
|---|---|---|
| A | 本基线源码实测 | Android 13 的行号与行为 |
| B | 官方 AOSP/Android Developers 文档 | 16 KB、动态 AIDL、binder freezer、行为变更 |
| C | AOSP 代码路径/tag + 公开分析 | 具体类/文件位置，未逐行复核 |
| D | 厂商/社区经验 | 只作排查线索，不当结论 |

---

## 2. 核心代码剖析

### 2.1 知识点一：16 KB page size 是 14→16 最大的结构性变化

**是什么**：Android 15 起 AOSP 支持把系统构建为 16 KB 内存页（ARM64 `CONFIG_ARM64_16K_PAGES`），Android 16 进一步加入 prebuilt 校验与兼容模式。它不是「换个编译开关」那么简单：kernel、bionic、native 库、prebuilt、APK 的 ELF 对齐都要跟着变。

**关键构建/内核位置（B/C 级，按 tag 复核）**：

| 项 | 路径/配置 | 说明 |
|---|---|---|
| kernel 配置 | `CONFIG_ARM64_16K_PAGES` | 16 KB 页内核；与 4 KB 互斥 |
| 构建 flag | `PRODUCT_MAX_PAGE_SIZE_SUPPORTED := 16384` | 声明产品支持的最大页大小 |
| bionic 宏 | `PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO := true` | 不把页大小写死进 bionic |
| prebuilt 校验 | `PRODUCT_CHECK_PREBUILT_MAX_PAGE_SIZE := true` | Android 16 增加，检查 prebuilt 对齐 |
| 兼容属性 | `bionic.linker.16kb.app_compat.enabled` | 16 KB 内核上允许 4 KB 应用以兼容模式运行 |
| 兼容禁用 | `pm.16kb.app_compat.disabled` | 按包禁用兼容模式 |
| Manifest 属性 | `android:pageSizeCompat` | 应用声明兼容模式 |
| 源码根 | `bionic/`、`build/soong/`、`system/core/init/`、`frameworks/base/` | 需要逐项检查的目录 |

**为什么重要**：

- **启动收益**：公开资料给出的口径是系统启动约快 8%（约 950 ms），应用启动在内存压力下约快 3.16%，相机冷/热启动也有收益；代价是平均内存占用略升。数字随设备/负载变化，不能当固定值。
- **失败模式变化**：4 KB 对齐的 native 库在 16 KB 内核上可能直接加载失败；Android 16 的兼容模式会把这类应用跑起来并给出警告，但**不是所有场景都能兼容**。
- **定制影响**：车机/手机项目如果有大量 prebuilt `.so`、vendor HAL、闭源库，迁移 16 KB 的第一件事不是改 init，而是**全量检查 ELF `PT_LOAD` 对齐**。

**怎么验证（公开口径）**：

```bash
# 构建侧
get_build_var TARGET_MAX_PAGE_SIZE_SUPPORTED
get_build_var TARGET_NO_BIONIC_PAGE_SIZE_MACRO
# 设备侧
adb shell getprop ro.product.cpu.page_size
adb shell getprop bionic.linker.16kb.app_compat.enabled
# ELF 对齐（主机侧）
readelf -lW <lib.so> | grep LOAD
```

> 结论：16 KB 是「构建 + 内核 + native 生态」的联合迁移，不是 init.rc 的一行改动。

### 2.2 知识点二：init/Zygote 主链没有重写，但配置与 preload 策略要按版本看

**没变的部分**：

- init 仍是 PID 1，仍分 first stage / second stage；`init.rc` 仍是服务、trigger、property 的核心。
- Zygote 仍由 `init.zygote64_32.rc` 之类的 rc 拉起 `app_process`，仍通过 socket 接受 fork 请求。
- SystemServer 仍由 Zygote `forkSystemServer` 孵化，仍是 Java 进程。

**要按版本看的部分**：

| 项 | 13 基线 | 14/15/16 注意点 |
|---|---|---|
| `init.zygote64_32.rc` | 64 位 primary + 32 位 secondary | 路径/参数可能随 `ro.zygote` 配置变化；先看设备实际 rc |
| lazy preload | 32 位 secondary 常见 `--enable-lazy-preload` | 该机制早于 15，15 仍沿用；不是 15 新引入 |
| USAP | 预 fork 应用进程池 | 配置/开关随厂商；不要假设一定开启 |
| preload 内容 | classes/resources/HAL/graphics/WebView | 版本间会增加/调整；优化前先量当前版本 |
| 16 KB | 不涉及 | 15/16 要检查 zygote 及其加载的 native 库对齐 |

**为什么容易误判**：网上常说「Android 15 重写了 Zygote」——实际主链没重写；变化主要是 **16 KB 约束、lazy preload 的配置差异、以及 system_server 触发 secondary preload 的时机**。排障时先 `getprop ro.zygote`、看 `/system/etc/init/` 与 `/vendor/etc/init/` 的实际 rc，再下结论。

**源码位置（C 级）**：

- `system/core/rootdir/init.zygote64_32.rc`
- `frameworks/base/cmds/app_process/app_main.cpp`
- `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java`
- `frameworks/base/core/java/com/android/internal/os/ZygoteServer.java`

### 2.3 知识点三：SystemServer 仍是三段式，变化在「启动完成」的行为约束

**没变的部分**（本基线实测，A 级）：

```java
// frameworks/base/services/java/com/android/server/SystemServer.java 行 777-1004（本基线实测，节选）
private void run() {
    Binder.setWarnOnBlocking(true);                 // 行 822
    BinderInternal.setMaxThreads(sMaxBinderThreads); // 行 875
    Looper.prepareMainLooper();                     // 行 881
    SystemServerInitThreadPool tp = SystemServerInitThreadPool.start(); // 行 920
    startBootstrapServices(t);                      // 行 972
    startCoreServices(t);                           // 行 975
    startOtherServices(t);                          // 行 978
    Looper.loop();                                  // 行 1004
}
```

- Android 14/15/16 仍是 Bootstrap/Core/Other 三段 + boot phase；`SystemServiceManager.startBootPhase` 仍是订阅机制。
- `PHASE_BOOT_COMPLETED` 仍是「系统认为启动完成」的信号；AMS `systemReady` 仍会置 `sys.boot_completed`。

**变的部分**：

| 版本 | 与启动完成相关的约束 |
|---|---|
| Android 14 | 前台服务类型、后台启动限制更严；启动完成后违规会以 ANR/崩溃/被拒的形式暴露 |
| Android 15 | 缓存应用广播排队、待机桶、停止状态等行为继续收紧；启动完成后的后台任务要按新约束设计 |
| Android 16 | 16 KB 兼容模式/预编译校验影响启动时的 native 加载；行为变更以官方页为准 |

**排障含义**：如果「`sys.boot_completed=1` 但功能异常」，不一定是 SystemServer 没起来，可能是 14/15/16 的后台/权限/冻结约束让某个服务在启动后被拦。先看 `dumpsys activity`、`logcat` 的 `ActivityManager`/`BackgroundStartPrivileges`/`FGS` 关键字，再回到 Boot 阶段。

### 2.4 知识点四：Binder 从「静态注册」走向「动态服务 + 冻结感知」

**变化主线**：

1. **动态 AIDL 服务**：Android 14 前后，`LazyServiceRegistrar`、init 的 `interface`/`disabled`/`oneshot` 指令、`ctl.interface_start` 控制消息越来越常见。服务不再全部在 boot 时拉起，而是**首次被使用时按需启动**。优点是缩短开机、降低常驻内存；代价是首次调用延迟、服务发现失败的模式变了。
2. **Binder 冻结**：系统会冻结 cached app；系统服务调用冻结进程前要感知冻结状态，否则可能超时/崩溃。官方文档提到 `IBinder.addFrozenStateChangeCallback`、`ActivityManager.addOnUidImportanceListener` 等接口。
3. **阻塞告警/线程上限**：`Binder.setWarnOnBlocking(true)`、`BinderInternal.setMaxThreads(...)` 在 13 就有；14/15/16 仍相关，但不是新 API。

**源码位置（C 级）**：

| 项 | 路径 |
|---|---|
| servicemanager | `frameworks/native/cmds/servicemanager/` |
| hwservicemanager | `system/hwservicemanager/` |
| Binder 用户态 | `frameworks/native/libs/binder/` |
| 动态服务 | `frameworks/native/libs/binder/LazyServiceRegistrar.cpp`、`IServiceManager.cpp` |
| init 指令 | `system/core/init/`（`interface`/`disabled`/`oneshot` 解析） |
| 冻结 | `frameworks/base/core/java/android/os/IBinder.java`、`ActivityManager` 相关接口 |

**排障含义**：

- `service list` 看不到某个服务，不一定是没注册，可能是 **lazy/disabled**，首次调用才起。
- 首次调用超时，可能是服务正在按需启动，而不是 Binder 坏了。
- 调用冻结应用超时，要看 freezer/importance，不要只查 Binder 线程池。

### 2.5 知识点五：Handler/Looper 没有版本级重写，但「线程模型」仍是排障核心

**没变的部分**：

- Java 层仍是 `Looper.prepareMainLooper` → `Handler`/`MessageQueue` → `Looper.loop`。
- SystemServer 仍在主线程 `Looper.loop()`，并用命名 `ServiceThread`（如 `android.ui`、`android.display`、`android.anim`、`android.io`、`android.perm`）承载不同域的消息。
- Binder 线程池线程**不是** Looper 线程：它们在 `onTransact` 里执行，不跑 `Looper.loop()`。

**版本注意点**：

| 项 | 说明 |
|---|---|
| 命名 ServiceThread | 名称/数量随版本/厂商可能变化；以 `dumpsys activity`/traces 实际线程名为准 |
| 慢消息日志 | `log.looper.<uid>.<thread>.slow` 等属性在 13 已有；14/15/16 仍可用，阈值/格式按版本确认 |
| ANR trace | `/data/anr/` 仍是主证据；14/15/16 对后台/冻结的判定更复杂，要结合 `dumpsys activity` |
| 16 KB | Handler 本身不受影响；它加载的 native 库受影响 |

**源码位置**：

- `frameworks/base/core/java/android/os/Looper.java`
- `Handler.java`、`MessageQueue.java`、`HandlerThread.java`
- `frameworks/base/core/java/android/app/ActivityThread.java`

### 2.6 知识点六：开机优化工具与事件在 14/15/16 的延续

**仍然有效的测量链**：

| 证据 | 13 基线位置 | 14/15/16 用法 |
|---|---|---|
| `boot_progress_start` | `frameworks/base/core/jni/AndroidRuntime.cpp` | 仍是 Zygote/ART 起点 |
| `boot_progress_system_run` | `services/core/java/com/android/server/EventLogTags.logtags` | SystemServer 起点 |
| `boot_progress_pms_*` | 同上 | PKMS 扫描/就绪 |
| `boot_progress_ams_ready` | `services/core/java/com/android/server/am/EventLogTags.logtags` | AMS 就绪 |
| `boot_progress_enable_screen` | 同上 | 亮屏/用户可见 |
| `bootstat` | `system/core/bootstat/bootstat.cpp` | 事件落盘/统计 |
| `perfboot.py` | `system/core/init/perfboot.py` | 事件列表/采集 |

**新增/强化的点**：

- **16 KB 的启动收益**：官方口径约 8% 系统启动提升；但要用同一设备、同一负载做 A/B，不能拿别家数字。
- **prebuilt 校验**：Android 16 的 `PRODUCT_CHECK_PREBUILT_MAX_PAGE_SIZE` 会在构建期暴露未对齐的 prebuilt，减少「开机才发现 native 崩」。
- **兼容模式**：16 KB 内核上，4 KB 应用可能以兼容模式启动并弹警告；排障时要先确认兼容模式是否开启，否则会把「兼容层行为」当成应用 bug。

**优化方法不变**：并行/延迟/裁剪 init 服务、SystemServerInitThreadPool、PKMS 扫描/dexopt、Zygote preload、AMS 启动 Home、SF/HWC 首帧。版本变化只影响「哪一段变快/变慢」和「哪些约束不能碰」。

### 2.7 知识点七：启动排障的版本差异清单

| 症状 | 13 常见根因 | 14/15/16 新增/变化 |
|---|---|---|
| 开机卡在 native 库加载 | 库缺失/ABI 不匹配 | **16 KB ELF 未对齐**；兼容模式是否开启 |
| 服务 `service list` 看不到 | 未注册/init 失败 | **lazy/disabled/oneshot**，首次调用才起 |
| 首次调用超时 | Binder 线程池/服务忙 | 动态服务按需启动 + **冻结应用** |
| `sys.boot_completed=1` 但功能异常 | 服务未 ready | FGS/BAL/后台约束在启动后拦截 |
| 开机变慢 | init/PKMS/zygote | 16 KB 兼容模式、prebuilt 校验、行为变更 |
| Native crash | 库/驱动 | 16 KB 页对齐/兼容层；`readelf -lW` 先查 |

### 2.8 知识点八：迁移 checklist（按顺序做）

1. **确认目标版本与页大小**：`ro.build.version.release`、`ro.product.cpu.page_size`、`bionic.linker.16kb.app_compat.enabled`。
2. **构建配置**：kernel `CONFIG_ARM64_16K_PAGES`、`PRODUCT_MAX_PAGE_SIZE_SUPPORTED`、`PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO`；Android 16 加 `PRODUCT_CHECK_PREBUILT_MAX_PAGE_SIZE`。
3. **native/prebuilt 全量对齐**：`readelf -lW` 检查 `PT_LOAD` 对齐；闭源库找厂商要 16 KB 版本。
4. **init.rc/zygote**：确认 `ro.zygote` 与实际 rc；lazy preload/USAP 是否开启；动态服务指令是否影响启动顺序。
5. **SystemServer/服务**：按 14/15/16 的后台/FGS/BAL 约束检查启动后行为；不要假设「boot_completed 就万事大吉」。
6. **Binder**：lazy/disabled 服务的首次调用超时、冻结感知、death recipient。
7. **Handler**：主线程/命名 ServiceThread 的阻塞；用 traces/ANR 证据，不要只看线程名。
8. **回归**：开机时间 A/B、16 KB 兼容模式开关、CTS/VTS/GTS、长时间稳定性。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant K as Kernel
    participant I as init
    participant Z as Zygote
    participant S as SystemServer
    participant B as Binder
    participant H as Handler
    K->>I: 16KB 或 4KB 页内核启动
    I->>I: first stage 挂载与属性
    I->>Z: 按 init.zygote rc 启动 app_process
    Z->>Z: preload 或 lazy preload
    Z->>S: forkSystemServer
    S->>B: 设置线程上限与阻塞告警
    S->>H: prepareMainLooper
    S->>S: Bootstrap Core Other
    S->>B: 注册或按需启动服务
    S->>H: Looper.loop
    Note over S,H: 14/15/16 的差异主要在页大小 Binder 动态服务 冻结 与后台约束
```

**评述**：图里没有「Android 15 新增一个阶段」——主链没变；差异在每一段的**约束与实现细节**。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 15 的 16 KB page size 到底改变了什么？
**常考厂商**：Google / 小米 / OPPO / 车厂
**考点**：16 KB 的构建、内核、native 生态
**答案**：
- Android 15 起 AOSP 支持 16 KB 页构建：kernel `CONFIG_ARM64_16K_PAGES`，构建 `PRODUCT_MAX_PAGE_SIZE_SUPPORTED := 16384`、`PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO := true`。
- 影响 init/zygote/SystemServer 加载的所有 native 库与 prebuilt；ELF `PT_LOAD` 必须按 16 KB 对齐。
- **加分项**：Android 16 增加 `PRODUCT_CHECK_PREBUILT_MAX_PAGE_SIZE` 构建期校验；还有 `bionic.linker.16kb.app_compat.enabled`/`android:pageSizeCompat` 兼容模式。

### Q2. 16 KB 的收益和代价是什么？
**常考厂商**：Google / 荣耀
**考点**：性能权衡
**答案**：
- 收益：公开口径系统启动约快 8%，应用启动在内存压力下约快 3.16%，相机启动也有收益。
- 代价：平均内存占用略升；prebuilt/native 库迁移成本；4 KB 应用需要兼容模式。
- **加分项**：收益随设备/负载变化，必须同设备 A/B；不能拿公开数字当项目承诺。

### Q3. Android 15 有没有重写 Zygote/init 主链？
**常考厂商**：字节 / 腾讯
**考点**：版本变化的边界
**答案**：
- 没有。仍是 init → zygote → forkSystemServer → SystemServer 的主链。
- 15 的差异主要是 16 KB 约束、lazy preload 配置、secondary zygote 触发时机，以及 Binder 动态服务/冻结。
- **加分项**：先 `getprop ro.zygote`、看设备实际 rc，再谈版本差异。

### Q4. SystemServer 在 14/15/16 还是三段式吗？
**常考厂商**：小米 / vivo
**考点**：SystemServer 阶段
**答案**：
- 是。Bootstrap/Core/Other + `SystemServiceManager.startBootPhase` 仍是主结构。
- 14/15/16 的变化主要在启动后的行为约束（FGS/BAL/后台/冻结）与 16 KB native 加载。
- **加分项**：`PHASE_BOOT_COMPLETED` 不等于所有功能可用；要看具体服务与约束。

### Q5. Binder 动态服务是什么？为什么 14/15/16 更常见？
**常考厂商**：华为 / 车厂
**考点**：LazyServiceRegistrar/init 指令
**答案**：
- 通过 `LazyServiceRegistrar`、init `interface`/`disabled`/`oneshot`、`ctl.interface_start` 按需启动服务。
- 优点：缩短开机、降低常驻内存；代价：首次调用延迟、服务发现失败模式变化。
- **加分项**：`service list` 看不到不等于没注册；先触发一次再查。

### Q6. Binder 线程和 Handler 线程有什么区别？
**常考厂商**：字节 / 阿里
**考点**：线程模型
**答案**：
- Binder 线程跑 `onTransact`，不跑 `Looper.loop`；Handler 线程必须有 Looper。
- SystemServer 主线程跑 `Looper.loop`，并用命名 ServiceThread 承载不同域。
- **加分项**：ANR 里看到 Binder 线程阻塞，不要按 Handler 消息堆积去查。

### Q7. Android 15/16 开机优化怎么测？
**常考厂商**：OPPO / 车厂
**考点**：boot_progress/bootstat
**答案**：
- 仍用 `boot_progress_*`、`bootstat`、`perfboot.py`、perfetto/systrace。
- 先固定版本/页大小/负载，再做 A/B；16 KB 的收益要单独测。
- **加分项**：`sys.boot_completed` 只代表系统认为完成，用户感知还要看 Launcher/SF 首帧。

### Q8. 16 KB 兼容模式怎么判断？
**常考厂商**：Google / 荣耀
**考点**：兼容属性
**答案**：
- 看 `bionic.linker.16kb.app_compat.enabled`、`pm.16kb.app_compat.disabled`、manifest `android:pageSizeCompat`。
- 兼容模式能让部分 4 KB 应用跑起来，但不是所有 native 场景都兼容。
- **加分项**：排障先确认是否兼容模式，避免把兼容层行为当应用 bug。

### Q9. 14/15/16 的启动排障最容易误判什么？
**常考厂商**：小米 / 比亚迪
**考点**：版本差异
**答案**：
- 把「动态服务首次调用超时」当 Binder 坏了。
- 把「冻结应用调用超时」当服务端卡死。
- 把「16 KB 兼容模式警告/加载失败」当应用逻辑 bug。
- **加分项**：先确认版本、页大小、服务是否 lazy、应用是否 frozen。

### Q10. 从 Android 13 迁到 15/16，启动相关要改什么？
**常考厂商**：车厂 / Tier1
**考点**：迁移 checklist
**答案**：
- 构建/内核：16 KB 配置与 prebuilt 校验。
- native：全量 ELF 对齐；闭源库找厂商。
- init/zygote：确认 rc、lazy preload、USAP。
- SystemServer/Binder：动态服务、冻结、后台约束。
- 回归：开机 A/B、CTS/VTS/GTS、长时间稳定性。
- **加分项**：先做「不改变行为」的迁移，再做优化；每步留回退。

---

## 5. 新手阅读指引

#### 第 1 步：先确认版本与页大小
- **读什么**：`ro.build.version.release`、`ro.product.cpu.page_size`、`ro.zygote`、`bionic.linker.16kb.app_compat.enabled`。
- **为什么读**：版本/页大小决定后面所有命令与失败模式。
- **答案要点**：13/14/15/16、4 KB/16 KB、64/32 zygote、兼容模式是否开启。
- **自测问题**：这台设备是 16 KB 内核吗？zygote 配置是什么？

#### 第 2 步：对比主链
- **读什么**：`boot/01_overview` 的七段链路 + 本文 1.4 矩阵。
- **为什么读**：先确认「哪些没变」，避免过度解读版本差异。
- **答案要点**：init/zygote/SystemServer 主链没重写；变化在约束/工具/页大小。
- **自测问题**：Android 15 有没有新增启动阶段？

#### 第 3 步：读 16 KB 与 Binder 变化
- **读什么**：本文 2.1/2.4；AOSP `bionic/`、`build/soong/`、`frameworks/native/libs/binder/`、`system/core/init/`。
- **为什么读**：这是 14/15/16 最容易让定制项目翻车的两块。
- **答案要点**：ELF 对齐、兼容属性、LazyServiceRegistrar、freezer。
- **自测问题**：`service list` 看不到服务，可能是哪两种原因？

#### 第 4 步：读优化与排障
- **读什么**：`boot/06_boot_optimization`、`boot/07_troubleshooting` + 本文 2.6/2.7。
- **为什么读**：把版本差异落到测量与故障树。
- **答案要点**：boot_progress/bootstat 仍有效；16 KB 收益要 A/B；兼容模式要先确认。
- **自测问题**：16 KB 设备上 native 库加载失败，先查什么？

#### 动手验证
```bash
adb shell getprop ro.build.version.release
adb shell getprop ro.product.cpu.page_size
adb shell getprop ro.zygote
adb shell getprop bionic.linker.16kb.app_compat.enabled
adb shell bootstat
adb logcat -b events | grep boot_progress
```

---

## 6. 边界说明

**深入分析**：
- 16 KB 的构建/内核/native 生态影响；Binder 动态服务与冻结；SystemServer 启动阶段与行为约束；开机测量工具。

**简要说明**：
- Android 14/15/16 的具体行为变更以官方 `behavior-changes` 页为准；本文只挑与启动/定制/排障强相关的部分。
- kernel/bootloader 内部实现不在 AOSP 源码树内，本文只讲与用户态交接点。
- 厂商私有 `init`/`SystemServer` 扩展（如 MTK 定制）不展开，按项目实际代码为准。

**明确不做**：
- 不给 Android 14/15/16 编造源码行号；只给路径与 tag。
- 不把公开性能数字当项目承诺；必须同设备 A/B。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Boot 版本演进"]
    SELF --> INIT["init 与 init.rc"]
    SELF --> ZY["Zygote"]
    SELF --> SS["SystemServer"]
    SELF --> BINDER["Binder 与 ServiceManager"]
    SELF --> HANDLER["Handler 与 Looper"]
    SELF --> PKMS["PKMS 扫描与 dexopt"]
    SELF --> SF["SurfaceFlinger 首帧"]
    SELF --> AMS["AMS 启动 Home"]
```

| 关联模块 | 交互点 | 关键路径 | 版本注意点 |
|---|---|---|---|
| init | 服务/trigger/属性/16 KB | `system/core/init/`、`system/core/rootdir/init.rc` | 动态服务指令、16 KB |
| Zygote | preload/fork/USAP | `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` | lazy preload、16 KB native |
| SystemServer | 三段启动/boot phase | `frameworks/base/services/java/com/android/server/SystemServer.java` | 14/15/16 行为约束 |
| Binder | 服务注册/冻结 | `frameworks/native/libs/binder/`、`servicemanager/` | 动态服务、freezer |
| Handler | 主线程/命名线程 | `frameworks/base/core/java/android/os/Looper.java` | 线程模型未重写 |
| PKMS | 扫描/dexopt | `frameworks/base/services/core/java/com/android/server/pm/` | 影响启动长尾 |
| SF | 首帧 | `frameworks/native/services/surfaceflinger/` | 16 KB/native |
| AMS | 启动 Home | `frameworks/base/services/core/java/com/android/server/am/` | FGS/BAL |

**逐模块业务说明**：
- **init**：决定「谁在什么时候起来」；14/15/16 的动态服务指令会改变启动顺序与首次调用时机。
- **Zygote**：决定「应用进程怎么来」；16 KB 主要影响它加载的 native 库。
- **SystemServer**：决定「系统服务怎么编排」；三段式没变，变的是启动后的行为约束。
- **Binder**：决定「服务怎么被发现/调用」；动态服务与冻结改变了失败模式。
- **Handler**：决定「Java 层消息怎么跑」；版本间没有重写，但线程名/日志要按版本确认。
- **PKMS/SF/AMS**：决定「开机长尾与用户感知」；优化仍按 `boot/06` 的方法做。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 16 KB 当成 init.rc 开关**：它是构建+内核+native 生态的联合迁移。
2. **把 Android 15 当 Zygote 重写**：主链没变，变的是约束/工具/页大小。
3. **把 `service list` 当唯一真相**：lazy/disabled 服务首次调用才起。
4. **把 Binder 线程当 Handler 线程**：前者跑 `onTransact`，后者必须有 Looper。
5. **把公开性能数字当项目承诺**：必须同设备/同负载 A/B。

### 8.2 调试入口

```bash
# 版本/页大小/zygote
adb shell getprop ro.build.version.release
adb shell getprop ro.product.cpu.page_size
adb shell getprop ro.zygote
adb shell getprop bionic.linker.16kb.app_compat.enabled
# 开机事件
adb shell bootstat
adb logcat -b events | grep boot_progress
# 服务
adb shell service list
adb shell dumpsys activity | head -60
# native 对齐
readelf -lW <lib.so> | grep LOAD
```

### 8.3 版本差异速记

| 版本 | 一句话 |
|---|---|
| Android 14 | 行为/后台约束收紧，启动主链不变 |
| Android 15 | 16 KB 支持；Binder 动态服务/冻结更常见；主链不变 |
| Android 16 | 16 KB prebuilt 校验/兼容模式强化；主链不变 |

### 8.4 面试陷阱

- **陷阱**：「Android 15 重写了 Zygote」——没有；先看 `ro.zygote` 与实际 rc。
- **陷阱**：「16 KB 只是编译开关」——还会影响 prebuilt/native/兼容模式。
- **高分思路**：先讲「主链没变」，再讲「16 KB + Binder 动态服务 + 行为约束」三块真正变化，最后给迁移 checklist。

### 8.5 与其他专题的衔接

- 启动链细节：`boot/01`-`boot/05`。
- 开机优化：`boot/06`、`boot/reading/05`。
- Binder/Handler：`boot/09`、`boot/10`。
- PKMS/SF/AMS：`pkm/03`、`pkm/10`、`sf/01`、`ams/01`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把版本差异表再念一遍，而是把「知道 14/15/16 有变化」变成「能区分主链与约束、能按证据等级下结论、能做迁移 checklist」：先用 ZPD 找到缺失的脚手架，再用费曼三轮——第 1 轮讲给门外汉，第 2 轮扛同事追问，第 3 轮讲给面试官并迁移到 16 KB 设备的启动排障。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 Android 有 13/14/15/16 多个版本；升级会带来行为变更；会看构建变量与 `getprop` | 不看本文能说出「版本升级不等于启动链重写」 | 答不出先补 `boot/01_overview` 的七段链路 |
| 最近发展区（借力可学会） | 版本矩阵、「主链未变」的判断、16 KB page size 的构建/内核/native 影响、Binder 动态服务与冻结、启动后的行为约束、测量工具延续、A/B/C/D 证据等级、迁移 checklist | 借助 1.4 矩阵与 2.1-2.8 锚点，能对任一版本变化说出「变的是链路还是约束 / 工具」 | 先看 1.4 矩阵 → 合上文档口述 → 卡壳处回看对应行 |
| 超出当前区（暂不要求） | Android 14/15/16 的具体源码行号、厂商在新版本的私有实现、官方行为变更页全部细则 | 知道本文只给路径与 tag、新版行号不编造、以官方页为准即可 | 读第 6 章边界说明与 1.5 证据等级 |

**先行组织者（读前 30 秒）**：把版本演进想成「同一个小区换了新规」——先确认楼栋和道路没变（init → ServiceManager → Zygote → SystemServer 主链），再看真正变的三件事：门框变宽了（16 KB 页大小，所有 native 家具都要重新对齐）、服务从「全部先请进门」变成「按需上门」（动态服务与冻结）、物业管得更严了（后台/FGS/BAL 约束）；最后确认尺子还在（`boot_progress` / `bootstat` / `perfboot.py`）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `frameworks/base/services/java/com/android/server/SystemServer.java` 行 777-1004 的 `run`：行 881 `Looper.prepareMainLooper()`、行 972/975/978 的三段启动、行 1004 `Looper.loop()` —— 证明主链与线程模型未重写。
2. `PRODUCT_MAX_PAGE_SIZE_SUPPORTED := 16384`、`CONFIG_ARM64_16K_PAGES`、`PRODUCT_CHECK_PREBUILT_MAX_PAGE_SIZE`（2.1 表的构建 / 内核配置）。
3. `frameworks/native/libs/binder/LazyServiceRegistrar.cpp`、`IServiceManager.cpp` 与 init 的 `interface`/`disabled`/`oneshot`、`ctl.interface_start`（2.4 节动态服务的路径）。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 page size、AIDL、freezer 这些词，讲清「新版本 Android 开机到底变了什么、没变什么」。

**我的 30 秒人话版**：
> 从 Android 13 到 16，开机的流水线顺序没变：还是第一个管家 init、服务登记处、App 母体、系统总管、最后桌面。真正变的是三件事：第一，系统内存的「最小格子」从 4 KB 变成 16 KB，所有底层库都要按新格子对齐，不然加载就失败；第二，很多服务不再开机就全部站起来，而是等第一次被用到才起来，第一次调用会慢一点；第三，系统对后台程序管得更严，开机完成后某些服务可能被拦。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「16 KB 页大小」只是编译开关吗 | `CONFIG_ARM64_16K_PAGES`、`PRODUCT_MAX_PAGE_SIZE_SUPPORTED`、`PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO`、`PRODUCT_CHECK_PREBUILT_MAX_PAGE_SIZE`、`readelf -lW`（2.1 节） | 它是构建 + 内核 + native 生态的联合迁移：kernel、bionic、native 库、prebuilt、APK 的 ELF 对齐都要跟着变 |
| 为什么有的服务 `service list` 看不到 | `LazyServiceRegistrar`、init 的 `interface`/`disabled`/`oneshot`、`ctl.interface_start`（2.4 节） | 服务可能改为「首次被使用时按需启动」，不是没注册 |
| 新版本怎么量开机时间 | `boot_progress_*`、`bootstat`、`perfboot.py`、perfetto / systrace（2.6 节、1.4 矩阵） | 测量链在 14/15/16 继续有效；先固定版本 / 页大小 / 负载再做 A/B |

**本轮过关标准**：合上文档，能用「主链没变 + 三块真变化 + 尺子还在」讲清版本演进，并说出「为什么不能把 13 的结论直接套到 15 的故障上」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲错的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：Android 15 有没有重写 Zygote / init 主链？
   - **答**：没有。仍是 init → zygote → `forkSystemServer` → SystemServer 的主链；15 的差异主要是 16 KB 约束、lazy preload 配置、secondary zygote 触发时机，以及 Binder 动态服务与冻结；排障先 `getprop ro.zygote`、看 `/system/etc/init/` 与 `/vendor/etc/init/` 的实际 rc，再下结论。
   - **源码证据**：2.2 节、Q3、1.4 矩阵；`system/core/rootdir/init.zygote64_32.rc`、`app_main.cpp`、`ZygoteInit.java`。
2. **追问**：16 KB page size 到底改变了什么？在设备上怎么验证？
   - **答**：Android 15 起支持 16 KB 构建（`CONFIG_ARM64_16K_PAGES`、`PRODUCT_MAX_PAGE_SIZE_SUPPORTED := 16384`），影响 init/zygote/SystemServer 加载的所有 native 库与 prebuilt，ELF `PT_LOAD` 必须对齐；16 增加 `PRODUCT_CHECK_PREBUILT_MAX_PAGE_SIZE` 构建期校验。验证：构建侧 `get_build_var TARGET_MAX_PAGE_SIZE_SUPPORTED`，设备侧 `getprop ro.product.cpu.page_size`、`bionic.linker.16kb.app_compat.enabled`，主机侧 `readelf -lW` 看 `LOAD`。
   - **源码证据**：2.1 节、Q1、Q8。
3. **追问**：在 14/15/16 上 `service list` 看不到某个服务，多了哪些可能？
   - **答**：除了未注册、注册失败、注册到别的 manager，还可能是 lazy / disabled / oneshot 的动态服务首次调用才起；首次调用超时也可能是服务正在按需启动，或调用冻结应用超时，不能直接判 Binder 坏了。
   - **源码证据**：2.4 节、2.7 表、Q5、Q9；`LazyServiceRegistrar.cpp`、`IServiceManager.cpp`、`ctl.interface_start`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「16 KB 只是 init.rc 里的一个开关」→ 错。它是构建 + 内核 + native 生态的联合迁移（8.1 节第 1 条、2.1 节）。
- **反例 2**：「Android 15 把 Zygote 重写了」→ 错。主链没变，变的是约束 / 工具 / 页大小（8.1 节第 2 条、Q3）。
- **反例 3**：「`service list` 是唯一真相」→ 错。lazy / disabled 服务首次调用才起（8.1 节第 3 条、2.4 节）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出「主链」和「约束 / 工具」的区别 → 回看 1.2、1.4 矩阵、Q3。
2. 把 16 KB 的影响只说成「内核」而漏掉 native / prebuilt / 兼容模式 → 回看 2.1、Q2、Q8。
3. 把「首次调用超时」直接判成 Binder 故障 → 回看 2.4、2.7 表、Q9。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清版本演进，并能把同一框架迁移到 16 KB 设备的启动排障。

**三句话压缩版**：
1. **是什么**：Android 14/15/16 没有推翻 init → ServiceManager → Zygote → SystemServer → AMS/PKMS/SF → Launcher 主链，变化集中在 16 KB page size、Binder 动态服务与冻结、后台行为约束与启动工具。
2. **怎么走**：`SystemServer.java:777-1004`（行 881 `prepareMainLooper`、972/975/978 三段、1004 `Looper.loop`）仍是同一套编排；`boot_progress_*`、`bootstat`、`perfboot.py` 仍可测量；16 KB 要查 `CONFIG_ARM64_16K_PAGES`、`PRODUCT_MAX_PAGE_SIZE_SUPPORTED`、`readelf -lW`。
3. **为什么/边界**：判断「链路变了还是约束 / 工具变了」；新版只给路径与 tag、不编造行号；公开性能数字不能当项目承诺。

**口述版板书（不看源码，在纸上按顺序画）**：
- 上半部画四列矩阵：13 / 14 / 15 / 16，行写「主链（四列相同）」「页大小（15 起 16 KB）」「Zygote」「SystemServer」「Binder」「工具」；下半部画三个方框：「16 KB（构建 + 内核 + native + 兼容模式）」「动态服务 / 冻结（LazyServiceRegistrar、interface、ctl.interface_start）」「行为约束（FGS / BAL / 后台）」；在右侧竖着写证据等级 A/B/C/D。

**迁移题（换场景仍用同一框架）**：
- 问题：一台 16 KB 页大小的设备开机卡在 native 库加载，怎么把 13 的故障树迁移过来排查？
- 参考思路：先确认版本与页大小（`getprop ro.build.version.release`、`ro.product.cpu.page_size`、`bionic.linker.16kb.app_compat.enabled`）；按 2.7 表判断是 16 KB ELF 未对齐还是兼容模式问题，用 `readelf -lW` 检查 `PT_LOAD` 对齐；再看是否 lazy / disabled 服务导致的「服务看不到」；排障仍按 boot/07 的阶段模型，但把「native 库加载失败」归到新增根因；迁移 checklist 按 2.8 的顺序逐项做。
- **参考思路的正确性提示**：16 KB 相关结论为 B/C 级（官方文档与 AOSP 路径），落地前需在对应版本源码复核；命令来自 2.1、2.7、2.8。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出 13/14/15/16 版本矩阵中「未变」与「变化」的各三项，并说明各自证据等级。
2. 解释 16 KB 的收益、代价与验证方法，以及「兼容模式」相关属性。
3. 给定「16 KB 设备上 `sys.boot_completed=1` 但功能异常」，按 16 KB native 加载、动态服务、后台约束三条线写出排查顺序。

**回到原文补课路径**：
- 版本矩阵与证据等级：回看 1.4、1.5、Q1、Q2。
- 16 KB 与 native：回看 2.1、Q1、Q2、Q8。
- 主链与动态服务：回看 2.2-2.5、Q3-Q6。
- 测量、排障与迁移：回看 2.6-2.8、Q7、Q9、Q10；细节见 `boot/01_overview`、`boot/06_boot_optimization`、`boot/12_debugging`。

---

## 参考来源（公开资料，2026-12 整理）

- AOSP：16 KB page size 概览与兼容选项  
  https://source.android.com/docs/core/architecture/16kb-page-size/16kb  
  https://source.android.com/docs/core/architecture/16kb-page-size/16kb-backcompat-option
- Android Developers：支持 16 KB 页面大小  
  https://developer.android.com/guide/practices/page-sizes
- AOSP：Zygote 进程简介  
  https://source.android.com/docs/core/runtime/zygote
- AOSP：动态 AIDL 服务  
  https://source.android.com/docs/core/architecture/aidl/dynamic-aidl
- AOSP：Binder freezer 与缓存/冻结应用  
  https://source.android.com/docs/core/architecture/ipc/binder-freezer
- Android Developers：Android 16 行为变更（所有应用）  
  https://developer.android.com/about/versions/16/behavior-changes-all
- Android Developers：Android 15 行为变更（所有应用）  
  https://developer.android.com/about/versions/15/behavior-changes-all
- Android Developers：Android 14 行为变更（所有应用）  
  https://developer.android.com/about/versions/14/behavior-changes-all

> 以上链接与结论以官方页面为准；本文只做与 Boot 定制/排障相关的提炼，不替代对应版本源码复核。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../12_debugging/Boot调试手册.md)。
