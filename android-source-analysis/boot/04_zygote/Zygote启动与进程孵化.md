# Zygote 启动与进程孵化（功能 04）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`system/core/rootdir/init.zygote64_32.rc`、`frameworks/base/cmds/app_process/app_main.cpp`、`frameworks/base/core/jni/AndroidRuntime.cpp`、`frameworks/base/core/java/com/android/internal/os/ZygoteInit.java`、`ZygoteServer.java`、`Zygote.java`。
> 一句话摘要：zygote 是「App 与 system_server 的母体」——它先 preload 常用类/资源，再监听 socket，收到请求后 fork 出子进程；`system_server` 就是它在 `--start-system-server` 参数下 fork 的第一个特殊子进程。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

zygote 是 Android 里所有 Java 应用进程的祖先，做三件事：

1. **预加载（preload）**：把常用类、资源、共享库加载进内存（`ZygoteInit.preload`，行 164）。
2. **监听（listen）**：创建 `ZygoteServer`，在 `zygote` socket 上等待 fork 请求（`ZygoteServer.runSelectLoop`，行 442）。
3. **孵化（fork）**：收到请求后 `forkAndSpecialize`（应用）或 `forkSystemServer`（系统服务），子进程继承 preload 的内存页。

### 1.2 为什么（Why）——为什么要 zygote 而不是每个 App 独立启动

1. **启动速度**：App 启动时不用重新加载 framework 类/资源，COW 共享 zygote 的页，冷启动快很多。
2. **内存共享**：大量只读类/资源页在 zygote 与所有 App 间共享，显著降低总内存。
3. **统一运行时**：所有 App 用同一个 ART 实例模板，避免每个进程重复初始化。
4. **权限隔离**：fork 后子进程通过 `setuid/setgid` 降到应用 UID，zygote 本身保持 root。
5. **system_server 特化**：`--start-system-server` 让 zygote fork 出 system_server，保证它与 App 共享 preload 但拥有系统权限。
6. **USAP 池**：预 fork 一批空进程，进一步降低 App 启动延迟（`ZygoteServer` 的 usap 相关常量，行 69/88/100/125）。

### 1.3 怎么做（How）

一句话：**init 按 `init.zygote64_32.rc` 启动 `app_process64 --zygote --start-system-server` → app_main 解析参数 → AndroidRuntime::start 起 ART → ZygoteInit.main preload → ZygoteServer 监听 socket → 收到请求 forkAndSpecialize/forkSystemServer → 子进程进入 App 或 SystemServer.main**。

### 1.4 zygote 孵化总图

```mermaid
graph TD
    I["init 读取 init.zygote64_32.rc"]
    A["app_process64 --zygote"]
    R["AndroidRuntime::start"]
    ZI["ZygoteInit.main 行883"]
    P["preload 行164"]
    ZS["ZygoteServer 行981"]
    L["runSelectLoop 行1002"]
    F1["forkAndSpecialize 行357"]
    F2["forkSystemServer 行485"]
    APP["App 进程"]
    SS["system_server"]
    I --> A --> R --> ZI --> P --> ZS --> L
    L --> F1 --> APP
    L --> F2 --> SS
```

**评述**：`system_server` 不是特殊二进制，它也是 zygote fork 出来的 Java 进程；区别只是 fork 后执行 `SystemServer.main` 而不是 App 的 `ActivityThread.main`。

---

## 2. 核心代码剖析

### 2.1 知识点一：init 如何定义 zygote 服务

```text
# system/core/rootdir/init.zygote64_32.rc 行 1-6 / 19-26（实测）
service zygote /system/bin/app_process64 -Xzygote /system/bin --zygote --start-system-server --socket-name=zygote
    class main
    priority -20
    user root
    group root readproc reserved_disk
    socket zygote stream 660 root system
    socket usap_pool_primary stream 660 root system
...
service zygote_secondary /system/bin/app_process32 -Xzygote /system/bin --zygote --socket-name=zygote_secondary --enable-lazy-preload
    class main
    ...
```

**描述**：主 zygote 用 `app_process64`，带 `--start-system-server`；secondary 用 `app_process32`，没有 `--start-system-server`，只服务 32 位 App。两者都创建 `zygote`/`usap_pool` socket。

**关键点**：`--start-system-server` 只在主 zygote 上，保证 system_server 只 fork 一次；`--socket-name` 决定客户端连接哪个 socket。

### 2.2 知识点二：app_process 的参数解析

```cpp
// frameworks/base/cmds/app_process/app_main.cpp 行 173-202（实测，节选）
int main(int argc, char* const argv[]) {
    AppRuntime runtime(argv[0], computeArgBlockSize(argc, argv));   // 行 185
    ...
    // --zygote : Start in zygote mode
    // --start-system-server : Start the system server.
    // --application : Start in application (stand alone, non zygote) mode.
    // --nice-name : The nice name for this process.
    ...
}
```

**描述**：`app_process` 是 zygote 与普通 Java 进程的共用入口。它解析 `--zygote`、`--start-system-server`、`--application`、`--nice-name`，决定是进入 zygote 模式还是直接跑某个 main class。

**排障**：如果 rc 里参数写错（比如漏了 `--zygote`），进程会以普通 Java 模式运行，表现为「zygote 起来了但没有 socket」。

### 2.3 知识点三：AndroidRuntime 启动 ART

```cpp
// frameworks/base/core/jni/AndroidRuntime.cpp 行 1203 / 1261（实测）
void AndroidRuntime::start(const char* className, const Vector<String8>& options, bool zygote) {
    ...
    if (startVm(&mJavaVM, &env, zygote, primary_zygote) != 0) {   // 行 1261
        return;
    }
    ...
}
```

**描述**：`AndroidRuntime::start` 负责创建 ART VM、注册 JNI、调用 Java 侧入口。zygote 模式下 `className` 是 `com.android.internal.os.ZygoteInit`，普通 App 模式则是 `ActivityThread`。

**关键点**：ART 启动失败通常表现为 zygote 进程直接退出，`init` 会按 `critical/restart` 策略反复拉起，logcat 里能看到 `AndroidRuntime: FATAL EXCEPTION` 或 `Unable to start VM`。

### 2.4 知识点四：ZygoteInit.main 与 preload

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java 行 883-1002（实测，节选）
public static void main(String[] argv) {
    ZygoteServer zygoteServer = null;
    ZygoteHooks.startZygoteNoThreadCreation();       // 行 888
    ...
    preload(bootTimingsTraceLog);                    // 行 954
    ...
    zygoteServer = new ZygoteServer(isPrimaryZygote); // 行 981
    if (startSystemServer) {
        Runnable r = forkSystemServer(abiList, zygoteSocketName, zygoteServer); // 行 988
        ...
    }
    caller = zygoteServer.runSelectLoop(abiList);    // 行 1002
}
```

```java
// 行 164-185（实测，节选）
static void preload(TimingsTraceLog bootTimingsTraceLog) {
    preloadClasses();              // 行 170 / 实现 277
    preloadResources();            // 行 176 / 实现 445
    preloadSharedLibraries();      // 行 184
    preloadTextResources();        // 行 185
}
```

**描述**：`main` 先禁止线程创建（zygote 必须单线程 fork），再 preload 类/资源/库，创建 `ZygoteServer`；如果带 `--start-system-server`，先 fork system_server，再进入 `runSelectLoop` 等待 App 请求。

**为什么 preload 在 fork 前**：fork 后子进程继承已加载的页；preload 放在 fork 前才能让所有 App 共享。

### 2.5 知识点五：ZygoteServer 的监听循环

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteServer.java 行 48 / 172 / 198 / 442（实测）
class ZygoteServer {
    ...
    ZygoteServer(boolean isPrimaryZygote) { ... }        // 行 172
    ZygoteServer(String socketName, String usapSocketName) { ... } // 行 198
    ...
    Runnable runSelectLoop(String abiList) { ... }       // 行 442
}
```

**描述**：`ZygoteServer` 管理 `zygote`/`usap_pool` 两个 socket。`runSelectLoop` 用 `poll` 等待客户端连接，读到 `ZygoteArguments`（uid/gid/niceName/targetSdk 等），再调 `ZygoteConnection` 处理 fork。

**关键点**：socket 是 `SOCK_STREAM`，权限 `660 root system`；普通 App 不能直接连，只有 system_server/AMS 通过 `ZygoteProcess` 发请求。

### 2.6 知识点六：forkAndSpecialize 与 forkSystemServer

```java
// frameworks/base/core/java/com/android/internal/os/Zygote.java 行 357 / 485（实测）
static int forkAndSpecialize(int uid, int gid, int[] gids, int runtimeFlags,
        int[][] rlimits, int mountExternal, String seInfo, String niceName,
        int[] fdsToClose, int[] fdsToIgnore, boolean startChildZygote,
        String instructionSet, String appDataDir, boolean isTopApp, ...) { ... }

static int forkSystemServer(int uid, int gid, int[] gids, int runtimeFlags,
        int[][] rlimits, long permittedCapabilities, long effectiveCapabilities) { ... }
```

**描述**：`forkAndSpecialize` 在 fork 后设置 UID/GID、SELinux context、rlimits、nice name、挂载命名空间等，把子进程变成目标 App；`forkSystemServer` 则保留系统权限，fork 后进入 `SystemServer.main`。

**关键点**：fork 后子进程只保留一个线程；任何在 zygote 里创建的线程都会在子进程消失，所以 `ZygoteHooks.startZygoteNoThreadCreation()`（行 888）必须先执行。

### 2.7 知识点七：USAP 池

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteServer.java 行 69 / 88 / 100 / 125（实测，注释）
private static final String USAP_POOL_REFILL_DELAY_MS_DEFAULT = "3000";
// Setting this value to false will disable the creation, maintenance, and use of the USAP pool.
// The name of the unspecialized app process pool socket to use if the USAP pool is enabled.
// The runtime-adjustable maximum USAP pool size.
```

**描述**：USAP（Unspecialized App Process）是预 fork 的空进程池。AMS 请求启动 App 时，如果池里有空闲 USAP，直接「特化」它，省掉一次 fork；池空时再 fork 新进程并异步补充。

**好处/代价**：降低启动延迟，但池中进程占内存；产品可通过属性关闭或调小池。

### 2.8 知识点八：zygote 崩溃的后果

**描述**：zygote 是所有 App 的父进程，崩溃会导致：

- 所有 App 进程被内核/init 清理；
- `init` 看到 `zygote` 退出，按 `critical` 策略重启 zygote；
- system_server 也会被带走（它是 zygote 的子进程），表现为「系统重启/开机动画重来」。

**排障**：`logcat` 里 zygote crash 通常是 `Fatal signal`/`FATAL EXCEPTION in system process`；`init.svc.zygote` 会变成 `restarting`。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant I as init
    participant A as app_process
    participant R as AndroidRuntime
    participant Z as ZygoteInit
    participant S as ZygoteServer
    participant SS as system_server
    I->>A: 启动 zygote 服务
    A->>R: AndroidRuntime::start
    R->>Z: ZygoteInit.main
    Z->>Z: preload 类与资源
    Z->>S: new ZygoteServer
    Z->>SS: forkSystemServer
    Z->>S: runSelectLoop
    S-->>Z: 收到 App fork 请求
    Z->>Z: forkAndSpecialize
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. zygote 的作用是什么？
**常考厂商**：字节 / 小米
**考点**：zygote 定位
**答案**：
- preload 类/资源/库（`ZygoteInit.java:164/277/445`），监听 socket（`ZygoteServer.java:442`），fork App 与 system_server（`Zygote.java:357/485`）。
- **加分项**：它本身不是 App，也不处理业务。

### Q2. zygote 是怎么被启动的？
**常考厂商**：OPPO / vivo
**考点**：init.rc
**答案**：
- `init.zygote64_32.rc:1` 定义 `service zygote /system/bin/app_process64 ... --zygote --start-system-server`。
- init 在 `zygote-start` trigger 下 `start zygote`（`init.rc:1037`）。
- **加分项**：`--start-system-server` 只在主 zygote 上。

### Q3. preload 做了什么？为什么重要？
**常考厂商**：华为 / 荣耀
**考点**：启动优化
**答案**：
- `preloadClasses`（277）、`preloadResources`（445）、`preloadSharedLibraries`（215）、`preloadTextResources`（239）。
- fork 后 COW 共享，降低 App 启动时间与内存。
- **加分项**：preload 失败会导致所有 App 起不来。

### Q4. system_server 是怎么来的？
**常考厂商**：腾讯 / 阿里
**考点**：forkSystemServer
**答案**：
- zygote 带 `--start-system-server`，`ZygoteInit.java:987-988` 调 `forkSystemServer`。
- 最终 `Zygote.forkSystemServer`（`Zygote.java:485`）。
- **加分项**：system_server 与 App 共享 preload，但保留系统权限。

### Q5. forkAndSpecialize 做了哪些事？
**常考厂商**：美团 / 字节
**考点**：进程特化
**答案**：
- fork 后设置 UID/GID、SELinux context、rlimits、nice name、挂载命名空间、关闭多余 fd。
- `Zygote.java:357`。
- **加分项**：fork 后只剩一个线程，zygote 必须先禁止线程创建。

### Q6. 为什么 zygote 要单线程？
**常考厂商**：小米 / OPPO
**考点**：fork 语义
**答案**：
- `fork` 只复制调用线程；其他线程在子进程不存在，锁状态可能不一致。
- `ZygoteHooks.startZygoteNoThreadCreation()`（`ZygoteInit.java:888`）。
- **加分项**：所以 preload 阶段不能起线程池。

### Q7. USAP 池是什么？
**常考厂商**：vivo / 车厂
**考点**：启动优化
**答案**：
- 预 fork 的空进程池，AMS 启动 App 时直接特化，省一次 fork。
- `ZygoteServer.java:69/88/100/125`。
- **加分项**：池大小可调，关闭会回到普通 fork。

### Q8. zygote 崩溃会怎样？
**常考厂商**：华为 / 比亚迪
**考点**：稳定性
**答案**：
- 所有 App 与 system_server 都是它的子进程，会一起被杀；init 按 critical 重启 zygote。
- 表现为系统重启/开机动画重来。
- **加分项**：`init.svc.zygote` 变 restarting，logcat 有 fatal signal。

### Q9. 32 位和 64 位 zygote 怎么共存？
**常考厂商**：OPPO / 车厂
**考点**：多 ABI
**答案**：
- `init.zygote64_32.rc` 定义 `zygote`（64）与 `zygote_secondary`（32），各自 socket。
- App 按 ABI 连接对应 socket。
- **加分项**：secondary 没有 `--start-system-server`。

### Q10. App 启动时 zygote 的完整链路？
**常考厂商**：字节 / 美团
**考点**：端到端
**答案**：
- AMS 通过 `ZygoteProcess` 连 zygote socket → 发 fork 参数 → `runSelectLoop` 收到 → `forkAndSpecialize` → 子进程 `ActivityThread.main`。
- **加分项**：USAP 命中时跳过 fork，直接特化。

---

## 5. 新手阅读指引

#### 第 1 步：读 init.rc
- **读什么**：`init.zygote64_32.rc:1-26`、`init.rc:1031-1038`。
- **为什么读**：zygote 的启动参数与 socket。
- **答案要点**：`--zygote --start-system-server`、主/次 zygote。
- **自测问题**：secondary 为什么没有 `--start-system-server`？

#### 第 2 步：读 app_process
- **读什么**：`app_main.cpp:173-202/292`。
- **为什么读**：参数如何变成 zygote 模式。
- **答案要点**：`--zygote`、`--application`、`--nice-name`。
- **自测问题**：漏了 `--zygote` 会怎样？

#### 第 3 步：读 ZygoteInit
- **读什么**：`ZygoteInit.java:883/954/981/988/1002`、`Zygote.java:357/485`。
- **为什么读**：preload、fork、监听。
- **答案要点**：preload 在 fork 前、forkSystemServer、runSelectLoop。
- **自测问题**：为什么 preload 必须在 fork 前？

#### 第 4 步：动手验证
```bash
adb shell getprop init.svc.zygote
adb shell ps -A | grep zygote
adb shell cat /proc/$(pidof zygote)/status | head
adb logcat -b all | grep -E "Zygote|zygote"
```

---

## 6. 边界说明

**深入分析**：
- init.rc、app_process、AndroidRuntime、ZygoteInit、ZygoteServer、fork、USAP。

**简要说明**：
- ART VM 内部（GC、JIT）只讲作用，不展开。
- 厂商对 preload 列表、USAP 池的定制只给定位方法。

**明确不做**：
- 不把 zygote 当成 system_server；两者是父子进程。
- 不声称所有 App 都走 USAP，命中率依赖池状态。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Zygote"]
    SELF --> INIT["init 与 rc"]
    SELF --> ART["AndroidRuntime 与 ART"]
    SELF --> AMS["AMS 与 ZygoteProcess"]
    SELF --> SS["system_server"]
    SELF --> APP["App 进程"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| init | 启动服务、socket | `init.zygote64_32.rc` | 进程生命周期 |
| ART | VM 创建、preload | `AndroidRuntime.cpp:1203` | Java 运行时 |
| AMS | fork 请求 | `ZygoteProcess`、`ZygoteServer` | 启动 App |
| system_server | forkSystemServer | `Zygote.java:485` | 系统服务进程 |
| App | forkAndSpecialize | `Zygote.java:357` | 应用进程 |

**逐模块业务说明**：
- **init**：只负责把 zygote 拉起来并监控；不参与 fork。
- **ART**：提供 VM 与 preload 的类加载能力。
- **AMS**：通过 socket 发 fork 参数，决定 App 的 UID/进程名。
- **system_server**：特殊子进程，进入 SystemServer.main。
- **App**：普通子进程，进入 ActivityThread.main。

---

## 8. 教学专家补充

### 8.1 易错点

1. **以为 system_server 由 init 启动**：实际由 zygote fork。
2. **以为 zygote 是多线程**：fork 前必须单线程。
3. **把 `zygote_secondary` 当成备份**：它是 32 位 zygote，不是主 zygote 的备胎。
4. **忽略 `--start-system-server`**：漏了就没有 system_server。
5. **把 USAP 当成缓存**：它是预 fork 的进程池，不是内存缓存。

### 8.2 调试入口

```bash
adb shell getprop init.svc.zygote
adb shell getprop init.svc.zygote_secondary
adb shell ps -AZ | grep zygote
adb logcat -b all | grep -E "Zygote|zygote|AndroidRuntime"
adb shell dumpsys activity processes | head
```

### 8.3 版本差异

- Android 10+ USAP 池逐步默认开启；不同版本属性名/默认值可能不同。
- `init.zygote*.rc` 的路径与位数随产品配置变化。
- ART 的 preload 列表随版本变化，不能用旧版本的类列表判断。

### 8.4 面试陷阱

- **陷阱**：「zygote 是 system_server 的一部分」——反过来，system_server 是 zygote 的子进程。
- **陷阱**：「preload 越多越好」——preload 会拖慢 zygote 启动并占内存。
- **高分思路**：把「init rc → app_process → AndroidRuntime → ZygoteInit → fork」串成一条线。

### 8.5 与其他专题的衔接

- 启动总览见 `boot/01_overview`。
- init 服务见 `boot/02_init`。
- SystemServer 见 `boot/05_systemserver`。
- AMS 进程管理见 `ams/06_process`。

### 8.6 Zygote 启动失败对照表

| 现象 | 先查 | 常见根因 | 处理 |
|---|---|---|---|
| `init.svc.zygote=stopped` | `logcat`/`dmesg` | rc 参数错/二进制缺失 | 检查 `init.zygote*.rc` |
| `zygote` 反复 restarting | `logcat -b all` | preload 失败/ART 启动失败 | 看 `AndroidRuntime` 异常 |
| 无 system_server | `ps -A`、`init.svc.zygote` | 漏 `--start-system-server` | 修 rc 参数 |
| App 起不来但 zygote 在 | `dumpsys activity processes` | fork 失败/UID 切换失败 | 看 `Zygote` fork 日志 |
| 32 位 App 起不来 | `init.svc.zygote_secondary` | secondary 未启动/ABI 不匹配 | 查 32 位 rc 与库 |
| zygote crash 后系统重启 | `init` 日志 | critical 服务退出 | 先修 crash，再看 critical 策略 |
| preload 很慢 | `Zygote64Timing` 日志 | 类/资源过多 | 裁剪 preload 列表 |
| USAP 不生效 | `ZygoteServer` 日志/属性 | 池关闭/池为空 | 检查 USAP 属性与池大小 |

### 8.7 关键锚点速查

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ZygoteInit.main` | `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` | 883 |
| `preload` | 同上 | 164 |
| `forkSystemServer` | 同上 | 988 |
| `runSelectLoop` | `.../ZygoteServer.java` | 442 |
| `forkAndSpecialize` | `.../Zygote.java` | 357 |
| `forkSystemServer` | 同上 | 485 |
| zygote 服务定义 | `system/core/rootdir/init.zygote64_32.rc` | 1 |

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把 zygote 的流程再复述一遍，而是把「知道它 fork 进程」变成「能讲清为什么 preload、为什么单线程、USAP 是什么」：先用 ZPD 找到缺失的脚手架，再用费曼三轮——第 1 轮讲给门外汉，第 2 轮扛同事追问，第 3 轮讲给面试官并迁移到 App 启动场景。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 进程与 fork 的基本概念；Java 类加载与资源的概念；App 是一个独立进程 | 不看本文能说出「为什么不开机时给每个 App 单独起一套运行时」 | 答不出先补 `boot/01_overview` 的 zygote 阶段 |
| 最近发展区（借力可学会） | `init.zygote64_32.rc` 参数、`app_process` 参数解析、`AndroidRuntime::start`、`ZygoteInit.main` 的 preload / ZygoteServer / runSelectLoop、`forkAndSpecialize` 与 `forkSystemServer`、单线程约束、USAP 池 | 借助 2.1-2.8 锚点，能复述「rc → app_process → ART → preload → 监听 → fork」全链路 | 先看 1.4 图 → 合上文档口述 → 卡壳处回看对应行 |
| 超出当前区（暂不要求） | ART VM 内部（GC、JIT）、厂商对 preload 列表与 USAP 池的定制 | 知道它们属于运行时与产品配置即可，不要求能改 | 读第 6 章边界说明；后续看 `boot/06_boot_optimization` |

**先行组织者（读前 30 秒）**：把 zygote 想成「复印机 + 母版」——它先把所有 App 都要用的常用类、资源、库印在母版上（preload），然后守着请求窗口（socket）；每来一个 App 请求，就复制一份母版（fork）再按请求改身份（UID/SELinux），复制品天然共享母版里的页。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `system/core/rootdir/init.zygote64_32.rc` 行 1 的 `app_process64 ... --zygote --start-system-server`，行 19 的 secondary 没有 `--start-system-server`。
2. `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` 行 883 的 `main`：行 888 `startZygoteNoThreadCreation`、行 954 `preload`、行 981 `new ZygoteServer`、行 1002 `runSelectLoop`。
3. `frameworks/base/core/java/com/android/internal/os/Zygote.java` 行 357 `forkAndSpecialize` 与行 485 `forkSystemServer`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 ART、COW、socket 这些词，讲清「为什么所有 App 都从一个母体里复制出来」。

**我的 30 秒人话版**：
> 手机里每个 App 都要用一大堆公共代码和资源。如果每个 App 都自己从头装一遍，又慢又占内存。于是系统先准备一个「母体」，把公共部分一次性装好、摆在手边；以后要开新 App，就从母体复制一份，再把复制品的身份改成那个 App 的权限。系统总管 system_server 也是这么复制出来的，只是复制后保留系统权限、去启动系统服务。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 母体是怎么被叫起来的 | `init.zygote64_32.rc` 行 1、`app_main.cpp` 行 173-202（2.1、2.2 节） | init 按 rc 启动 `app_process64 --zygote --start-system-server`，参数决定进入 zygote 模式 |
| 公共部分什么时候装、为什么要单线程 | `ZygoteInit.java` 行 888、行 954；`preload` 行 164-185（2.4、2.6 节） | 必须先禁止建线程再 preload，因为 fork 只复制调用线程，母体多线程会让子线程状态不一致 |
| 母体怎么知道外面要开新 App | `ZygoteServer.java` 行 442 的 `runSelectLoop`、`ZygoteInit.java` 行 1002（2.5 节） | 它在 socket 上轮询等待，收到请求参数后调 `forkAndSpecialize` 或 `forkSystemServer` |

**本轮过关标准**：合上文档，能用「母版 + 复制 + 改身份 + 守窗口」讲清 zygote 的职责，并说出「system_server 和普通 App 在复制方式上的唯一区别」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲错的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 zygote 在 fork 前必须是单线程？
   - **答**：`fork` 只复制调用线程，其他线程在子进程里不存在，锁状态可能不一致；所以 `ZygoteHooks.startZygoteNoThreadCreation()` 在 `main` 开头就执行，preload 阶段也不能起线程池。
   - **源码证据**：2.6 节、Q6；`ZygoteInit.java:888`。
2. **追问**：为什么 preload 必须放在 fork 之前？
   - **答**：fork 后子进程继承已经加载的页；preload 放在 fork 前，所有 App 才能通过写时复制共享这些内存页，既减少启动加载时间也降低总内存。
   - **源码证据**：2.4 节、Q3；`ZygoteInit.java:954`、`preload` 行 164 与 `preloadClasses` 行 277、`preloadResources` 行 445。
3. **追问**：`forkAndSpecialize` 和 `forkSystemServer` 到底差在哪？USAP 又属于哪种？
   - **答**：`forkAndSpecialize` fork 后设置 UID/GID、SELinux context、rlimits、nice name、挂载命名空间等，把子进程变成目标 App；`forkSystemServer` 保留系统权限，fork 后进入 `SystemServer.main`；USAP 是预 fork 的空进程池，AMS 请求启动 App 时若池里有空闲进程就直接「特化」，省掉一次 fork。
   - **源码证据**：2.6、2.7 节；`Zygote.java:357/485`、`ZygoteServer.java:69/88/100/125`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「zygote 是 system_server 的一部分」→ 错。反过来，system_server 是 zygote fork 出来的子进程（8.4 节）。
- **反例 2**：「`zygote_secondary` 是主 zygote 的备胎」→ 错。它是 32 位 zygote，不是备份（8.1 节）。
- **反例 3**：「preload 越多越好」→ 错。preload 会拖慢 zygote 启动并占内存，preload 失败还会让所有 App 起不来（8.4 节、Q3）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `--start-system-server` 只写在主 zygote 上、丢了会怎样 → 回看 2.1、Q2、8.6 表。
2. 解释不了「fork 只复制调用线程」与单线程约束的关系 → 回看 2.6、Q6。
3. 把 USAP 当成缓存，说不清「特化」二字 → 回看 2.7、Q7。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 zygote，并能把同一框架迁移到「App 启动慢或 32 位 App 起不来」的排障场景。

**三句话压缩版**：
1. **是什么**：zygote 是所有 Java 进程的祖先，做三件事——preload 类/资源/库、监听 socket、按请求 fork App 或 system_server。
2. **怎么走**：init 按 `init.zygote64_32.rc:1` 启动 `app_process64` → `app_main.cpp:173` 解析参数 → `AndroidRuntime.cpp:1203` 起 ART → `ZygoteInit.java:883` 禁线程（888）→ preload（954）→ `ZygoteServer`（981）→ 先 `forkSystemServer`（988）再 `runSelectLoop`（1002）→ `Zygote.java:357/485`。
3. **为什么/边界**：preload 换来 COW 共享与启动速度；fork 前必须单线程；USAP 是预 fork 池；ART 内部与厂商 preload 定制属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画一条竖线：顶部 `init (init.zygote64_32.rc:1)` → `app_process64` → `AndroidRuntime::start` → `ZygoteInit.main 883`；在 `main` 旁边依次标 `禁线程 888`、`preload 954`（引出 `preloadClasses 277` / `preloadResources 445`）、`ZygoteServer 981`；从 `ZygoteServer` 分出两条箭头：一条 `forkSystemServer 485` → `system_server`，一条进入 `runSelectLoop 1002` → `forkAndSpecialize 357` → App；旁边画一个小方框 `USAP 池` 指向 App 分支。

**迁移题（换场景仍用同一框架）**：
- 问题：一台设备「32 位 App 起不来，但 64 位 App 正常」，按 zygote 模型怎么定位？
- 参考思路：先看 `getprop init.svc.zygote_secondary` 与 `ps -AZ | grep zygote`，确认 32 位 zygote 是否启动；再查 `init.zygote64_32.rc:19` 的 secondary 定义与 ABI 配置、32 位库是否齐全；若 secondary 在但 App 仍起不来，看 `Zygote` fork 日志与 `dumpsys activity processes`；对照 8.6 表的「32 位 App 起不来」一行。
- **参考思路的正确性提示**：判据与命令来自 8.6 表、8.2 节与 Q9。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出从 `init.zygote64_32.rc` 到 `forkAndSpecialize` 的主链，并标出至少 5 个行号。
2. 解释「为什么 fork 前必须单线程」「为什么 preload 在 fork 前」，以及丢掉 `--start-system-server` 的后果。
3. 给定「zygote 反复 restarting」，按 rc 参数、preload、ART 启动、ABI 四步写出排查顺序。

**回到原文补课路径**：
- 启动定义与参数：回看 2.1、2.2、Q2。
- preload 与监听：回看 2.4、2.5、Q3。
- fork 与 USAP：回看 2.6、2.7、Q5、Q7。
- 失败对照与锚点：回看 8.6、8.7；App 启动细节见 `boot/01_overview`、`boot/05_systemserver`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../12_debugging/Boot调试手册.md)。
