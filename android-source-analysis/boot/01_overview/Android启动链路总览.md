# Android 启动链路总览（功能 01）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`system/core/init/main.cpp`、`system/core/init/init.cpp`、`system/core/init/first_stage_init.cpp`、`system/core/rootdir/init.rc`、`system/core/rootdir/init.zygote64_32.rc`、`frameworks/native/cmds/servicemanager/main.cpp`、`frameworks/base/cmds/app_process/app_main.cpp`、`frameworks/base/core/java/com/android/internal/os/ZygoteInit.java`、`frameworks/base/services/java/com/android/server/SystemServer.java`、`frameworks/native/services/surfaceflinger/surfaceflinger.rc`。
> 一句话摘要：Android 开机不是「一个进程启动」，而是一条**七段式跨进程链**——bootloader → kernel → init → servicemanager → zygote → system_server → AMS/Launcher；每一段的失败症状、日志和排查命令都不同，排障必须先定位「死在哪一段」。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

从按下电源到桌面可交互，Android 经历七个阶段：

| 阶段 | 进程/组件 | 主要职责 | 典型日志/证据 |
|---|---|---|---|
| 0 | BootROM / bootloader | 校验、加载 kernel、传 cmdline | bootloader 日志、`/proc/cmdline` |
| 1 | Linux kernel | 初始化 CPU/内存/驱动，挂载根文件系统，起 `init` | `dmesg`、`/proc/last_kmsg` |
| 2 | init 第一段 | 挂载 `/system` `/vendor`、加载 SELinux、准备设备节点 | `init: First stage`、`avc` |
| 3 | init 第二段 | 解析 `init.rc`、启动 property service、按 trigger 拉起服务 | `init: Parsing file`、`init: starting service` |
| 4 | servicemanager | 成为 binder context manager，维护服务名表 | `servicemanager: Starting`、`service list` |
| 5 | zygote | 预加载类/资源，监听 socket，fork 应用与 system_server | `Zygote: Preloading`、`Zygote: Forked` |
| 6 | system_server | 启动 AMS/ATMS/PKMS/WMS 等系统服务，进入各 boot phase | `boot_progress_*`、`SystemServerTiming` |
| 7 | AMS / Launcher | `systemReady` 后启动 Home，首帧上屏 | `boot_progress_ams_ready`、`boot_progress_enable_screen` |

**关键认知**：`init`、`servicemanager`、`zygote`、`system_server` 是**四个不同进程**，不是同一个进程的四个函数。把它们混成一层，是初学者排障时最常见的错误。

### 1.2 为什么（Why）——为什么要拆成七段

1. **权限边界**：`init` 以 root 运行，负责挂载、设备节点、SELinux；`zygote` 以 root 启动但 fork 出的 App 会降到应用 UID；`system_server` 持有系统权限。拆开才能做最小权限。
2. **启动顺序依赖**：`init.rc` 必须先解析完、property service 必须先起来，`zygote` 才能读属性决定 32/64 位与 preload 策略；`servicemanager` 必须先成为 context manager，`system_server` 才能注册 Binder 服务。
3. **故障隔离**：`system_server` 崩溃可以只重启框架（zygote 还在）；`zygote` 崩溃会导致所有 App 重启；`init` 崩溃直接重启设备。分层让故障半径可控。
4. **可裁剪/可定制**：车机/手机可以按产品裁剪 `init.rc` 服务、zygote 位数、system_server 服务集合，而不改内核。
5. **可观测**：每一段都有独立的日志与打点（`boot_progress_*`、`init` 日志、`Zygote` 日志、`SystemServerTiming`），优化和排障可以分段归因。
6. **SELinux 与属性系统**：`init` 是 property service 的宿主，属性是各阶段之间最轻量的「配置/状态总线」；`on property:xxx` 触发器把启动流程串起来。

### 1.3 怎么做（How）

一句话：**bootloader 把 kernel 拉起来 → kernel 执行 `/system/bin/init` → init 两段式完成挂载/SELinux/property → 解析 `init.rc` 并按 trigger 启动 `servicemanager`、`zygote`、`surfaceflinger` 等 → zygote preload 后 fork 出 `system_server` → SystemServer 分 bootstrap/core/other 启动系统服务 → AMS.systemReady 启动 Home → 首帧上屏**。详见第 2、3 章。

### 1.4 七段链路总图

```mermaid
graph TD
    BL["BootROM 与 bootloader"]
    K["Linux kernel"]
    I1["init 第一段"]
    I2["init 第二段 与 init.rc"]
    SM["servicemanager"]
    Z["zygote"]
    SS["system_server"]
    AMS["AMS 与 ATMS"]
    HOME["Launcher 首帧"]
    BL --> K --> I1 --> I2
    I2 -->|class_start core| SM
    I2 -->|start zygote| Z
    Z -->|forkSystemServer| SS
    SS -->|startService| AMS
    AMS -->|systemReady| HOME
```

**评述**：图中 `servicemanager` 与 `zygote` 是并列的，不是「zygote 启动 servicemanager」。`system_server` 由 zygote fork，但 `servicemanager` 必须先就绪，否则 system_server 里的 Binder 服务注册会失败。

### 1.5 本基线事实（先对齐口径）

| 事实 | 证据 |
|---|---|
| init 入口在 `system/core/init/main.cpp:53`，按参数分派到 first/second stage | `main.cpp:53`、`init.cpp:932` |
| first stage 入口 `FirstStageMain` | `first_stage_init.cpp:218` |
| 第二段 `SecondStageMain` | `init.cpp:932` |
| `init.rc` 导入 `init.${ro.zygote}.rc` | `init.rc:12` |
| zygote 服务定义在 `init.zygote64_32.rc:1`，secondary 在 `:19` | `init.zygote64_32.rc` |
| servicemanager 服务是 `critical`，重启会 class_restart main/hal | `servicemanager.rc:1-10` |
| surfaceflinger 服务由 init 以 `class core animation` 拉起 | `surfaceflinger.rc:1-2` |
| SystemServer 分 bootstrap/core/other 三段 | `SystemServer.java:1092/1387/1455` |

---

## 2. 核心代码剖析

### 2.1 知识点一：init 的入口与两段式分派

```cpp
// system/core/init/main.cpp 行 53 起（实测）
int main(int argc, char** argv) {
    if (!strcmp(basename(argv[0]), "ueventd")) {
        return ueventd_main(argc, argv);          // 独立 ueventd 模式
    }
    if (argc > 1) {
        if (!strcmp(argv[1], "subcontext")) { ... }
        if (!strcmp(argv[1], "selinux_setup")) {
            return SetupSelinux(argv);            // SELinux 初始化
        }
        if (!strcmp(argv[1], "second_stage")) {
            return SecondStageMain(argc, argv);   // 第二段
        }
    }
    return FirstStageMain(argc, argv);            // 默认第一段
}
```

**描述**：`init` 是内核启动的第一个用户态进程（PID 1）。它先以 `FirstStageMain` 完成最小挂载与设备准备，再重新执行自己进入 `SecondStageMain`；`selinux_setup` 是两者之间的 SELinux 策略加载阶段。

**为什么两段**：第一段时 `/system` 可能还没挂载、SELinux 策略还没加载，只能做最基础的事；第二段才能解析 `init.rc`、启动服务。拆开是为了让「挂载/策略」与「服务编排」各自有清晰的失败边界。

### 2.2 知识点二：init.rc 如何启动 zygote

```text
# system/core/rootdir/init.rc 行 12 / 1031-1038 / 1176（实测）
import /system/etc/init/hw/init.${ro.zygote}.rc      # 行 12
on zygote-start && property:ro.crypto.state=unencrypted
    start zygote                                      # 行 1037
    start zygote_secondary                            # 行 1038
...
on boot
    class_start core                                  # 行 1176
```

```text
# system/core/rootdir/init.zygote64_32.rc 行 1-6（实测）
service zygote /system/bin/app_process64 -Xzygote /system/bin --zygote --start-system-server --socket-name=zygote
    class main
    priority -20
    user root
    group root readproc reserved_disk
    socket zygote stream 660 root system
```

**描述**：`init.rc` 先 import 对应位数的 zygote rc，再在 `zygote-start` trigger 下 `start zygote`；zygote 服务本身以 `app_process64` 启动，带 `--zygote --start-system-server --socket-name=zygote` 参数。

**关键点**：`--start-system-server` 决定了 zygote 在 preload 完成后会 fork 出 `system_server`；如果这个参数丢了，系统会停在 zygote，没有 system_server，表现为「开机卡在开机动画」。

### 2.3 知识点三：servicemanager 成为 binder context manager

```cpp
// frameworks/native/cmds/servicemanager/main.cpp 行 113-142（实测）
int main(int argc, char** argv) {
    const char* driver = argc == 2 ? argv[1] : "/dev/binder";       // 行 122
    sp<ProcessState> ps = ProcessState::initWithDriver(driver);     // 行 124
    ps->setThreadPoolMaxThreadCount(0);
    sp<ServiceManager> manager = sp<ServiceManager>::make(std::make_unique<Access>());
    manager->addService("manager", manager, false, ...);            // 行 129
    IPCThreadState::self()->setTheContextObject(manager);
    ps->becomeContextManager();                                     // 行 134
    sp<Looper> looper = Looper::prepare(false);
    while (true) { looper->pollAll(-1); }                           // 行 141-142
}
```

**描述**：servicemanager 打开 `/dev/binder`，把自己注册为 `"manager"`，然后 `becomeContextManager()` 告诉 binder 驱动「我是 0 号节点」，从此所有 `addService/getService` 都走它。

**为什么必须最先启动**：system_server、zygote fork 出的 App、HAL 服务都要通过名字找 Binder；context manager 没起来，`getService` 会阻塞或返回 null，表现为「服务明明起了却拿不到」。

### 2.4 知识点四：zygote 的 preload 与 fork

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java 行 883-1002（实测）
public static void main(String[] argv) {
    ZygoteServer zygoteServer = null;
    ...
    preload(bootTimingsTraceLog);                 // 行 954
    ...
    zygoteServer = new ZygoteServer(isPrimaryZygote); // 行 981
    ...
    caller = zygoteServer.runSelectLoop(abiList); // 行 1002
}
```

**描述**：zygote 先 `preload` 类/资源/共享库（`preloadClasses` 277、`preloadResources` 445），再创建 `ZygoteServer` 监听 socket，进入 `runSelectLoop` 等待 fork 请求。`system_server` 不是被 init 直接启动，而是 zygote 在 `--start-system-server` 下 fork 出来的。

**为什么 preload**：App 启动时不用再加载一遍常用类/资源，直接 COW 共享 zygote 的内存页，降低启动时间与内存占用；代价是 zygote 自身启动变慢，preload 失败会导致所有 App 起不来。

### 2.5 知识点五：SystemServer 的三段启动

```java
// frameworks/base/services/java/com/android/server/SystemServer.java 行 777-978（实测，节选）
private void run() {
    ...
    createSystemContext();                        // 行 903
    mSystemServiceManager = new SystemServiceManager(mSystemContext); // 行 913
    ...
    startBootstrapServices(t);                    // 行 972
    startCoreServices(t);                         // 行 975
    startOtherServices(t);                        // 行 978
}
```

**描述**：`startBootstrapServices`（1092）启动 AMS/ATMS/PKMS/Power 等强依赖服务；`startCoreServices`（1387）启动 Battery/UsageStats 等；`startOtherServices`（1455）启动 WMS/IMS/网络/SystemUI 等。每一段都包在 `TimingsTraceAndSlog` 里，systrace 里能看到 `startBootstrapServices` 等切片。

**为什么分三段**：bootstrap 阶段服务之间有强依赖（AMS 依赖 ATMS、PKMS 依赖 Installer），必须先串行；core/other 阶段可以并行/延迟，给开机优化留空间。

### 2.6 知识点六：AMS.systemReady 与 Home 启动

```java
// SystemServer.java 行 2883（实测）
mActivityManagerService.systemReady(() -> {
    ...
});
```

```java
// ActivityManagerService.java 行 8323-8327 / 8405-8406（实测）
final boolean startHomeFirstOnBoot = mContext.getResources().getBoolean(
        com.android.internal.R.bool.config_startHomeFirstOnBoot);
if (startHomeFirstOnBoot) {
    mAtmInternal.startHomeOnAllDisplays(mUserController.getCurrentUserId(), "systemReady");
}
...
t.traceBegin("startHomeOnAllDisplays");
mAtmInternal.startHomeOnAllDisplays(currentUserId, "systemReady");
```

**描述**：`systemReady` 是「系统服务全部就绪」的总闸；AMS 在这里启动 Home。`boot_progress_ams_ready`（`am/EventLogTags.logtags:9`）和 `boot_progress_enable_screen`（`:11`）是开机时间统计的关键锚点。

### 2.7 知识点七：SurfaceFlinger 的启动位置

```text
# frameworks/native/services/surfaceflinger/surfaceflinger.rc 行 1-6（实测）
service surfaceflinger /system/bin/surfaceflinger
    class core animation
    user system
    group graphics drmrpc readproc
    capabilities SYS_NICE
    onrestart restart --only-if-running zygote
```

**描述**：SF 由 init 以 `class core animation` 启动，和 servicemanager 同属 core class；它不依赖 system_server，但 system_server 里的 WMS 需要 SF 的 binder 服务。`onrestart restart zygote` 表示 SF 重启会把 zygote 一起重启，避免显示与 App 状态不一致。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant BL as Bootloader
    participant K as Kernel
    participant I as init
    participant SM as servicemanager
    participant Z as zygote
    participant SS as system_server
    participant AMS as AMS 与 ATMS
    BL->>K: 加载 kernel 与 cmdline
    K->>I: 执行 /system/bin/init
    I->>I: FirstStageMain 挂载与 SELinux
    I->>I: SecondStageMain 解析 init.rc
    I->>SM: class_start core 启动 servicemanager
    I->>Z: start zygote
    Z->>Z: preload 类与资源
    Z->>SS: forkSystemServer
    SS->>SS: startBootstrapServices
    SS->>AMS: 启动 AMS 与 ATMS
    SS->>SS: startCoreServices 与 startOtherServices
    SS->>AMS: systemReady
    AMS-->>AMS: startHomeOnAllDisplays
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 开机从按下电源到桌面，经历哪些阶段？
**常考厂商**：字节 / 小米 / OPPO
**考点**：启动链全局
**答案**：
- bootloader → kernel → init 第一段 → init 第二段 → servicemanager → zygote → system_server → AMS/Launcher。
- init 入口 `main.cpp:53`，first stage `first_stage_init.cpp:218`，second stage `init.cpp:932`。
- zygote 由 `init.zygote64_32.rc:1` 定义，system_server 由 zygote fork。
- **加分项**：每一段的失败症状不同，排障先定位阶段。

### Q2. init 为什么要分两段？
**常考厂商**：华为 / 荣耀
**考点**：init 设计
**答案**：
- 第一段做最小挂载、设备节点、SELinux 准备；第二段解析 `init.rc`、启动 property service 和服务。
- 入口分派在 `main.cpp:53`，`selinux_setup` 在 first/second 之间。
- **加分项**：两段式让「挂载/策略失败」与「服务编排失败」边界清晰。

### Q3. servicemanager 在启动链里为什么关键？
**常考厂商**：腾讯 / 阿里
**考点**：Binder 服务发现
**答案**：
- 它是 binder context manager，`main.cpp:134` 的 `becomeContextManager()` 注册 0 号节点。
- 所有 `addService/getService` 都走它；没起来时 system_server 注册服务会失败。
- **加分项**：`servicemanager` 是 `critical` 服务，重启会 class_restart main/hal。

### Q4. zygote 的 preload 做了什么？为什么要 preload？
**常考厂商**：字节 / 美团
**考点**：zygote 启动优化
**答案**：
- `ZygoteInit.main:883` 调 `preload`（164），内部 `preloadClasses`（277）、`preloadResources`（445）、`preloadSharedLibraries`（215）。
- App fork 后 COW 共享这些页，减少启动时间与内存。
- **加分项**：preload 失败会导致所有 App 起不来，是开机黑屏/崩溃的高危点。

### Q5. system_server 是谁启动的？
**常考厂商**：小米 / vivo
**考点**：zygote 与 system_server 关系
**答案**：
- 不是 init 直接启动，而是 zygote 在 `--start-system-server` 参数下 fork。
- `init.zygote64_32.rc:1` 的 `app_process64 ... --start-system-server`。
- `Zygote.forkSystemServer`（`Zygote.java:485`）。
- **加分项**：所以 zygote 崩溃会带走 system_server，system_server 崩溃不一定带走 zygote。

### Q6. SystemServer 的三段启动分别做什么？
**常考厂商**：OPPO / 比亚迪
**考点**：SystemServer 阶段
**答案**：
- bootstrap（`SystemServer.java:1092`）：AMS/ATMS/PKMS/Power 等强依赖服务。
- core（1387）：Battery/UsageStats 等。
- other（1455）：WMS/IMS/网络/SystemUI。
- **加分项**：三段都包在 `TimingsTraceAndSlog` 里，systrace 可按切片归因。

### Q7. `systemReady` 之后才启动 Launcher，为什么？
**常考厂商**：华为 / 车厂
**考点**：AMS 就绪
**答案**：
- `SystemServer.java:2883` 调 `AMS.systemReady`；AMS 在 `8327/8406` 调 `startHomeOnAllDisplays`。
- Home 需要 PKMS 能查包、WMS 能建窗、SF 能合成，必须等这些就绪。
- **加分项**：`boot_progress_ams_ready` 与 `boot_progress_enable_screen` 是开机时间关键点。

### Q8. SurfaceFlinger 和 system_server 谁先起来？
**常考厂商**：大疆 / 车厂
**考点**：显示链路启动
**答案**：
- SF 由 init 以 `class core animation` 启动（`surfaceflinger.rc:1-2`），与 servicemanager 同批。
- system_server 由 zygote fork，晚于 SF；WMS 启动时 SF 已经可用。
- **加分项**：SF 的 `onrestart restart zygote` 说明显示异常会联动重启 zygote。

### Q9. 开机卡在开机动画，怎么分段定位？
**常考厂商**：小米 / OPPO
**考点**：启动排障
**答案**：
- 先看 `logcat` 是否有 `boot_progress_system_run`（`server/EventLogTags.logtags:155`）；没有说明 system_server 没起来。
- 有 `system_run` 但无 `boot_progress_ams_ready`，问题在 SystemServer 服务启动。
- 有 `ams_ready` 但无 `enable_screen`，问题在 WMS/SF/Launcher。
- **加分项**：结合 `dmesg` 看 init/kernel，结合 `service list` 看 servicemanager。

### Q10. 开机优化应该从哪几段下手？
**常考厂商**：车厂 / Tier1
**考点**：开机优化
**答案**：
- 按阶段测量：bootloader/kernel/init/zygote/system_server/AMS/Launcher。
- 常用手段：裁剪 init.rc 服务、减少 preload、并行/延迟 SystemServer 服务、PKMS 扫描优化、dexopt、SF/HWC 首帧。
- **加分项**：任何优化都要有回退开关与量化口径，不能只看「感觉快了」。

---

## 5. 新手阅读指引

#### 第 1 步：先建立七段模型
- **读什么**：本文 1.1 表 + 1.4 图。
- **为什么读**：没有阶段模型，后面所有日志都对不上。
- **答案要点**：init/servicemanager/zygote/system_server 是四个进程。
- **自测问题**：system_server 是谁 fork 的？

#### 第 2 步：读 init 入口
- **读什么**：`system/core/init/main.cpp:53`、`init.cpp:932`、`first_stage_init.cpp:218`。
- **为什么读**：理解 first/second stage 与 SELinux 的分界。
- **答案要点**：参数分派、两段式、`selinux_setup`。
- **自测问题**：为什么 second stage 才能解析 init.rc？

#### 第 3 步：读 zygote 与 SystemServer
- **读什么**：`app_main.cpp:173`、`ZygoteInit.java:883/164/1002`、`SystemServer.java:777/1092/1387/1455`。
- **为什么读**：这是「App 与系统服务如何被孵化」的核心。
- **答案要点**：preload、runSelectLoop、forkSystemServer、三段启动。
- **自测问题**：`--start-system-server` 丢了会怎样？

#### 第 4 步：动手验证
```bash
adb shell getprop sys.boot_completed
adb shell service list | head
adb shell dumpsys activity | head
adb logcat -b events | grep boot_progress
adb shell cat /proc/cmdline
```

---

## 6. 边界说明

**深入分析**：
- init 两段、init.rc、servicemanager、zygote、SystemServer、AMS/ATMS 就绪、SF 启动位置。

**简要说明**：
- bootloader 与 kernel 的具体实现依赖芯片/产品，不在 AOSP 源码树内；本文只讲它们与用户态的交接点（cmdline、`/proc`、`init`）。
- 厂商在 init.rc、zygote、SystemServer 中的私有服务只给定位方法，不展开厂商代码。

**明确不做**：
- 不把 bootloader/kernel 当成 AOSP 可改代码。
- 不声称某个阶段「一定」是瓶颈，必须用数据测量。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Boot 启动链路"]
    SELF --> INIT["init 与 property service"]
    SELF --> SM["servicemanager"]
    SELF --> Z["zygote"]
    SELF --> SS["system_server"]
    SELF --> AMS["AMS 与 ATMS"]
    SELF --> SF["SurfaceFlinger"]
    SELF --> PKMS["PKMS"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| init | 服务定义、trigger、property | `init.rc`、`init.zygote64_32.rc`、`service.cpp` | 拉起 servicemanager/zygote/SF |
| servicemanager | Binder 服务注册/查询 | `main.cpp`、`ServiceManager.cpp` | 维护服务名表 |
| zygote | preload、fork | `ZygoteInit.java`、`ZygoteServer.java` | 孵化 App 与 system_server |
| system_server | 系统服务编排 | `SystemServer.java`、`SystemServiceManager.java` | 启动 AMS/PKMS/WMS 等 |
| AMS/ATMS | systemReady、Home | `ActivityManagerService.java` | 启动 Launcher |
| SF | 首帧合成 | `surfaceflinger.rc`、`SurfaceFlinger.cpp` | 显示首帧 |
| PKMS | 包扫描/就绪 | `PackageManagerService.java` | 提供包信息 |

**逐模块业务说明**：
- **init**：只负责「按 rc 拉起进程」，不理解 Android 业务；服务起不来先看 rc 与 SELinux。
- **servicemanager**：只负责「名字到 Binder」的映射，不理解服务内容；`getService` 失败先看服务是否注册。
- **zygote**：只负责「preload + fork」，不理解 App 业务；App 起不来先看 zygote 日志与 preload。
- **system_server**：负责系统服务编排；卡住先看 `SystemServerTiming` 与 boot phase。
- **AMS/ATMS**：负责 Activity/进程/生命周期；Home 起不来先看 `systemReady`。
- **SF**：负责首帧合成；黑屏先看 SF/HWC 日志。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 init 当成 Android 框架的一部分**：它是 Linux 用户态 1 号进程，读的是 `init.rc`，不是 Java。
2. **以为 system_server 由 init 启动**：实际由 zygote fork。
3. **以为 servicemanager 只给 App 用**：system_server、HAL、native 服务都用它。
4. **只看 logcat 不看 dmesg**：kernel/init 早期失败在 logcat 之前。
5. **把开机慢全归因于 SystemServer**：bootloader/kernel/init/zygote 都可能占大头。

### 8.2 调试入口

```bash
adb shell cat /proc/cmdline
adb shell dmesg | head -100
adb logcat -b all | grep -E "init:|Zygote|SystemServer|boot_progress"
adb shell getprop | grep -E "init.svc|sys.boot_completed|ro.zygote"
adb shell service list
adb shell ps -A | grep -E "init|zygote|system_server|surfaceflinger"
```

### 8.3 版本差异

- Android 10+ 强化了 APEX 与 init.rc 的 `import`；不同版本 rc 目录可能不同。
- Android 12+ 的 SystemServer 启动阶段与 `SystemService` phase 常量可能调整，引用前先确认基线。
- 厂商可能把 `surfaceflinger`、`zygote` 的 rc 放在 `vendor`/`device` 目录，路径需按项目确认。

### 8.4 面试陷阱

- **陷阱**：「init 启动 system_server」——实际是 zygote fork。
- **陷阱**：「servicemanager 挂了只影响 App」——system_server 注册服务也会失败。
- **高分思路**：先给七段模型，再给每段一个真实锚点，最后讲失败症状与排查命令。

### 8.5 与其他专题的衔接

- AMS 启动细节见 `ams/01_launch`。
- SF 初始化见 `sf/01_overview`。
- WMS 启动见 `wms/01_launch`。
- PKMS 启动见 `pkm/01_architecture`。
- 开机优化见 `boot/06_boot_optimization`，启动排障见 `boot/07_troubleshooting`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把七段链路再背一遍，而是把「知道有哪几段」变成「能按段定位、能讲清依赖」：先用 ZPD 判断自己缺哪块脚手架，再用费曼三轮——第 1 轮讲给门外汉，第 2 轮扛同事追问，第 3 轮讲给面试官并迁移到新故障场景。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 进程、PID、fork 的基本概念；知道「开机慢 / 黑屏」要查日志 | 不看本文能说出「为什么开机需要多个进程分工」 | 答不出先补第 7 章模块关系图 |
| 最近发展区（借力可学会） | 七段链路（Bootloader → kernel → init → servicemanager → zygote → system_server → AMS/Launcher）、每段证据源、四个进程的边界 | 借助 1.1 表与 2.1-2.6 锚点，能说出每段的入口函数与失败症状 | 先看 1.4 图 → 合上文档口述 → 卡壳处回看对应行 |
| 超出当前区（暂不要求） | bootloader / kernel 的内部实现、厂商在 init.rc / SystemServer 的私有扩展 | 知道它们属于芯片 / 产品边界即可，不要求能改 | 读第 6 章边界说明；后续看 `boot/06_boot_optimization` |

**先行组织者（读前 30 秒）**：把开机想成一场「七棒接力」——bootloader 把棒交给 kernel，kernel 交给 init，init 分别把棒交给 servicemanager 和 zygote，zygote 再把 system_server 这一棒跑出去，最后由 AMS 把棒交给 Launcher；每一棒交接失败，症状都不同。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `system/core/init/main.cpp` 行 53 的入口分派：默认进 `FirstStageMain`（`first_stage_init.cpp` 行 218），带 `second_stage` 参数进 `SecondStageMain`（`init.cpp` 行 932）。
2. `frameworks/native/cmds/servicemanager/main.cpp` 行 129 注册 `"manager"`、行 134 `becomeContextManager()`：Binder 名字服务从此就位。
3. `system/core/rootdir/init.zygote64_32.rc` 行 1 的 `--start-system-server` 与 `ZygoteInit.java` 行 1002 的 `runSelectLoop`：决定 system_server 由 zygote fork 出来。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Binder、fork、SELinux 这些词，把「手机开机是先叫醒几个负责不同工作的管家」讲明白。

**我的 30 秒人话版**：
> 按下电源后，最先干活的是一段芯片里的程序，它把操作系统内核叫醒；内核叫醒第一个「大管家」init。init 先把系统分区挂好、把安全规矩装好，再按一份名单（init.rc）把几个关键角色叫起来：一个负责「谁是谁」的电话簿（servicemanager）、一个负责生孩子的母体（zygote）。母体先把常用东西准备好，再复制出系统总管 system_server；系统总管把一百多个部门逐个拉起，最后通知桌面程序上班，屏幕才有画面。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么 init 要分两段 | `main.cpp` 行 53 分派，`init.cpp` 行 932 才解析 rc（2.1、2.2 节） | 第一段时 `/system` 和 SELinux 策略还没就位，只能做挂载与设备准备；第二段才能读 rc、起服务 |
| 「电话簿」什么时候必须就位 | `servicemanager/main.cpp` 行 134 的 `becomeContextManager()`（2.3 节） | 它必须先成为 0 号节点，否则 system_server 注册 Binder 服务会失败 |
| 系统总管是谁生的 | `init.zygote64_32.rc` 行 1 的 `--start-system-server`、`ZygoteInit.java` 行 1002（2.2、2.4 节） | 不是 init 直接起，而是 zygote preload 之后 fork 出来的 |

**本轮过关标准**：合上文档，能用「七个角色 + 谁把谁叫醒 + 每个角色起不来时看哪类日志」讲清整条链路，并说出「为什么 servicemanager 与 zygote 是并列的」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲混的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么不把 init、servicemanager、zygote、system_server 合并成一个进程？
   - **答**：权限边界、启动顺序依赖与故障隔离三条决定必须拆开；init 以 root 做挂载与策略，zygote fork 出的 App 要降到应用 UID，system_server 崩溃可只重启框架（zygote 还在），init 崩溃则直接重启设备。
   - **源码证据**：1.1 节「四个不同进程」、1.2 节设计要点；`main.cpp` 行 53、`ZygoteInit.java` 行 883、`SystemServer.java` 行 1092/1387/1455。
2. **追问**：system_server 和 zygote 都挂了，现象为什么不一样？
   - **答**：system_server 是 zygote 在 `--start-system-server` 下 fork 的子进程，崩溃后只重启框架；zygote 是所有 Java 进程的祖先，崩溃会带走 App 并触发重启流程；`surfaceflinger.rc` 行 1-6 还写明 `onrestart restart --only-if-running zygote`，显示服务重启也会联动 zygote。
   - **源码证据**：1.4 节评述、2.7 节、Q5；`Zygote.java:485`、`surfaceflinger.rc:1-6`。
3. **追问**：logcat 里没有 `boot_progress_ams_ready`，能说明什么？
   - **答**：说明 AMS 还没走完 `systemReady`，问题在 system_server 服务启动链；若已有 `boot_progress_ams_ready` 却没有 `boot_progress_enable_screen`，问题才转到 WMS/SF/Launcher。
   - **源码证据**：Q9、2.6 节；`server/EventLogTags.logtags:155` 的 `boot_progress_system_run`、`am/EventLogTags.logtags:9` 与 `:11`、`ActivityManagerService.java:8323-8327`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「init 启动 system_server」→ 错。init.rc 只负责 `start zygote`（`init.rc:1031-1038`），system_server 由 zygote fork（Q5、8.4 节）。
- **反例 2**：「zygote 负责启动 servicemanager」→ 错。两者在 1.4 图里是并列关系，servicemanager 由 `class_start core`（`init.rc:1176`）拉起。
- **反例 3**：「有 `boot_progress_ams_ready` 就算开机完成」→ 错。它只代表 AMS 就绪，后面还有 `boot_progress_enable_screen`（Q9、2.6 节）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出四段入口（`main.cpp:53`、`servicemanager main.cpp:134`、`ZygoteInit.java:1002`、`SystemServer.java:777`）→ 回看 2.1-2.5。
2. 把 system_server 说成 init 的子进程 → 回看 2.2、2.4、8.4。
3. 分不清 `boot_progress_ams_ready` 与 `boot_progress_enable_screen` → 回看 2.6、Q9。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清七段链路，并能把同一框架迁移到「开机卡住怎么分段定位」。

**三句话压缩版**：
1. **是什么**：Android 开机是一条七段跨进程链，init、servicemanager、zygote、system_server 是四个独立进程。
2. **怎么走**：kernel 起 init（`main.cpp:53`）→ 两段式完成挂载与 rc 解析 → `class_start core` 起 servicemanager、`start zygote` 起 zygote（`init.rc:1037/1176`）→ zygote preload 后 fork system_server（`ZygoteInit.java:1002`）→ SystemServer 三段启动（`SystemServer.java:1092/1387/1455`）→ AMS `systemReady` 起 Home。
3. **为什么/边界**：拆分换来权限边界与故障隔离；bootloader/kernel 内部与厂商私有服务属边界之外；每段都要用自己的证据源。

**口述版板书（不看源码，在纸上按顺序画）**：
- 横轴画七个方框：Bootloader → Kernel → init → servicemanager / zygote（并列）→ system_server → AMS/Launcher；在 init 与 zygote 之间标 `start zygote`，在 zygote 与 system_server 之间标 `forkSystemServer`，在系统总管下方标三段 `Bootstrap/Core/Other`；每个方框下面写一个证据：`dmesg`、`init: starting service`、`service list`、`Zygote: Forked`、`boot_progress_*`。

**迁移题（换场景仍用同一框架）**：
- 问题：一台设备「开机黑屏，怀疑是 system_server 崩了」，怎么用七段模型快速收敛范围？
- 参考思路：先看 `logcat -b events` 有没有 `boot_progress_system_run`（`server/EventLogTags.logtags:155`）判断 system_server 是否起来；再按 1.1 的失败症状表检查 zygote 是否在（`ps -A`）、servicemanager 是否有服务（`service list`）；若 `boot_progress_ams_ready` 已有而无 `boot_progress_enable_screen`，转向 WMS/SF/Launcher。注意 system_server 崩溃只重启框架，不重走 bootloader/kernel。
- **参考思路的正确性提示**：分段判据与命令均来自本文 1.1、Q9、8.2。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出四段入口与所在文件，并说明 servicemanager 为什么必须先于 system_server 就绪。
2. 解释 zygote 与 system_server 的父子关系，以及两者崩溃后现象为何不同。
3. 给定「卡在开机动画、无 `boot_progress_ams_ready`」，按七段模型写出排查顺序与每段证据源。

**回到原文补课路径**：
- 七段模型与依赖：回看 1.1-1.4。
- init/servicemanager/zygote/SystemServer 入口：回看 2.1-2.5。
- AMS 与 SF 启动位置：回看 2.6、2.7、Q7、Q8。
- 排障命令与版本差异：回看 8.2、8.3；专题细节见 `boot/02_init`、`boot/05_systemserver`、`boot/07_troubleshooting`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../12_debugging/Boot调试手册.md)。
