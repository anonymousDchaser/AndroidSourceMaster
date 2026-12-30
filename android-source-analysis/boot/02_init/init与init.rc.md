# init 与 init.rc（功能 02）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`system/core/init/main.cpp`、`first_stage_init.cpp`、`first_stage_mount.cpp`、`init.cpp`、`service.cpp`、`property_service.cpp`、`ueventd.cpp`、`parser.cpp`、`builtins.cpp`、`selinux.cpp`、`system/core/rootdir/init.rc`、`init.zygote64_32.rc`。
> 一句话摘要：init 是用户态 1 号进程，分两段完成「挂载 + SELinux + 设备节点」和「解析 init.rc + 属性服务 + 按 trigger 拉起服务」；所有 Android 服务（servicemanager、zygote、surfaceflinger、HAL）都从它这里出生。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

`init` 是 Linux 内核启动后的第一个用户态进程（PID 1），在 Android 里承担五件事：

1. **挂载**：按 fstab 挂载 `/system`、`/vendor`、`/data`、`/metadata` 等分区（`first_stage_mount.cpp`）。
2. **SELinux**：在 first/second stage 之间执行 `SetupSelinux`（`selinux.cpp:980`），加载策略并设置 enforcing。
3. **设备节点**：通过 `ueventd`（`ueventd.cpp:323`）监听 uevent，创建设备节点并设置权限/上下文。
4. **属性服务**：`PropertyInit`（`property_service.cpp:1600`）与 `StartPropertyService`（`:1751`）让所有进程能读写 `ro.*`、`persist.*`、`sys.*` 等属性。
5. **服务编排**：解析 `init.rc`，把 `service`/`on`/`import` 变成内存中的 `Service` 与 `Action`，按 trigger 与 class 启动/重启服务。

### 1.2 为什么（Why）——为什么是 init 而不是 system_server

1. **它必须最先存在**：内核只认识 `/system/bin/init`，其他 Android 进程都还没起来；挂载、SELinux、设备节点必须在任何 Java 进程之前完成。
2. **它持有 root 与策略加载权**：SELinux 策略、`/dev` 节点权限、cgroup 设置都需要 root；system_server 是 Java 进程，权限模型不同。
3. **它是「服务租约」的唯一管理者**：服务崩溃后是否重启、重启间隔、critical 服务是否重启设备，只有 init 能决定（`Service::Reap`，`service.cpp:261`）。
4. **属性是跨阶段总线**：`on property:xxx` 让 init 可以在不重启的情况下响应状态变化（如 `sys.boot_completed`、`init.svc.zygote`）。
5. **可裁剪**：产品通过 `init.rc`/`vendor` rc 决定起哪些服务、哪些 class 先起，满足车机/手机不同形态。
6. **可观测**：init 的日志（`init:` tag）是开机早期唯一可靠的证据来源，早于 logcat。

### 1.3 怎么做（How）

一句话：**内核执行 init → `FirstStageMain` 挂载/SELinux/设备 → 重新 exec 进入 `SecondStageMain` → 解析 `init.rc` 建 Service/Action → 启动 property service → 按 `early-init/init/early-fs/fs/post-fs-data/boot` 等 trigger 依次执行动作与 `class_start` → 服务进程被 fork/exec，崩溃后由 `Service::Reap` 决定重启策略**。

### 1.4 init 两段式总图

```mermaid
graph TD
    K["kernel 执行 /system/bin/init"]
    M["main.cpp 行53 参数分派"]
    F["FirstStageMain 行218"]
    S["SetupSelinux 行980"]
    D["SecondStageMain 行932"]
    P["PropertyInit 行1600 与 StartPropertyService 行1751"]
    R["解析 init.rc 行322"]
    T["trigger 与 class_start"]
    SV["Service::Start 行553"]
    K --> M
    M --> F
    F --> S
    S --> D
    D --> P
    D --> R
    R --> T
    T --> SV
```

**评述**：`SetupSelinux` 不是 first stage 的一部分，而是 first 与 second 之间的独立 exec 阶段；它加载策略后重新进入 second stage。很多「init 起不来」的日志就停在这一步。

---

## 2. 核心代码剖析

### 2.1 知识点一：init 入口与参数分派

```cpp
// system/core/init/main.cpp 行 53-80（实测，节选）
int main(int argc, char** argv) {
    if (!strcmp(basename(argv[0]), "ueventd")) {
        return ueventd_main(argc, argv);
    }
    if (argc > 1) {
        if (!strcmp(argv[1], "subcontext")) { ... }
        if (!strcmp(argv[1], "selinux_setup")) {
            return SetupSelinux(argv);
        }
        if (!strcmp(argv[1], "second_stage")) {
            return SecondStageMain(argc, argv);
        }
    }
    return FirstStageMain(argc, argv);
}
```

**描述**：init 二进制根据 `argv[0]/argv[1]` 扮演四种角色：`ueventd`、`subcontext`、`selinux_setup`、`second_stage`，默认是 first stage。这样不需要多个二进制，靠参数切换阶段。

**为什么**：减少早期启动的二进制数量与依赖；每个阶段只链接自己需要的库。

### 2.2 知识点二：first stage 挂载与设备准备

```cpp
// system/core/init/first_stage_init.cpp 行 218 起（实测，节选）
int FirstStageMain(int argc, char** argv) {
    ...
    if (!DoFirstStageMount(!created_devices)) {      // 行 417
        LOG(FATAL) << "Failed to mount required partitions early ...";
    }
    ...
}
```

**描述**：first stage 负责创建 `/dev`、`/proc`、`/sys` 基础节点，按 fstab 挂载 system/vendor 等分区（`first_stage_mount.cpp` 的 `FirstStageMount::DoFirstStageMount`），并处理 dm-verity/AVB。

**失败后果**：挂载失败会 `LOG(FATAL)`，设备通常停在 bootloader 之后的黑屏或重启；`dmesg` 里能看到 `Failed to mount`。

### 2.3 知识点三：SELinux 初始化

```cpp
// system/core/init/selinux.cpp 行 980 起（实测）
int SetupSelinux(char** argv) {
    ...
    // 加载 /system/etc/selinux、/vendor/etc/selinux 策略
    // 设置 enforcing，初始化 selabel
    ...
}
```

**描述**：`SetupSelinux` 在 first/second stage 之间执行，加载平台与厂商策略、设置文件上下文、初始化 `selabel`。如果策略缺失/不匹配，会在这里 fatal。

**排障**：`avc: denied` 大量出现但系统能起，是策略放行问题；如果 init 直接死在 `selinux_setup`，先看 `dmesg` 与 `/sys/fs/selinux`。

### 2.4 知识点四：second stage 与属性服务

```cpp
// system/core/init/init.cpp 行 932-1104（实测，节选）
int SecondStageMain(int argc, char** argv) {
    ...
    PropertyInit();                              // 行 1019
    ...
    StartPropertyService(&property_fd);          // 行 1059
    ...
    LoadBootScripts(am, sm);                     // 行 1092
    ...
}
```

```cpp
// system/core/init/property_service.cpp 行 1600 / 1751（实测）
void PropertyInit() { ... }
void StartPropertyService(int* epoll_socket) { ... }
```

**描述**：second stage 先初始化属性区（`PropertyInit`），再启动属性服务（`StartPropertyService`），然后加载 rc。属性服务通过 `/dev/__properties__` 共享内存 + socket 提供 `getprop/setprop`。

**为什么先属性后 rc**：rc 里的 `on property:xxx`、`${ro.hardware}` 展开、`setprop` 内置命令都需要属性服务已就绪。

### 2.5 知识点五：init.rc 的解析与 import

```text
# system/core/rootdir/init.rc 行 10-12（实测）
import /vendor/etc/init/hw/init.${ro.hardware}.rc
import /system/etc/init/hw/init.usb.configfs.rc
import /system/etc/init/hw/init.${ro.zygote}.rc
```

```cpp
// system/core/init/parser.cpp 行 211 / 238（实测）
bool Parser::ParseConfigDir(const std::string& path) { ... }
bool Parser::ParseConfig(const std::string& path) { ... }
```

**描述**：`LoadBootScripts`（`init.cpp:322`）先解析 `/system/etc/init/hw/init.rc`，遇到 `import` 再递归解析厂商/zygote rc。每条 `service` 变成 `Service` 对象，每个 `on` 变成 `Action`，`class_start`/`start` 等是 builtin。

**关键点**：`init.${ro.zygote}.rc` 决定 32/64 位 zygote 服务；`ro.zygote` 由产品配置，写错会导致 zygote 服务不存在。

### 2.6 知识点六：Service 的启动与重启

```cpp
// system/core/init/service.cpp 行 553 / 738（实测，节选）
Result<void> Service::Start() {
    if (is_updatable() && !ServiceList::GetInstance().IsServicesUpdated()) {
        ServiceList::GetInstance().DelayService(*this);
        return Error() << "Cannot start an updatable service ...";
    }
    ...
}
Result<void> Service::StartIfNotDisabled() { ... }
```

```cpp
// system/core/init/service.cpp 行 261 起（实测，节选）
void Service::Reap(const siginfo_t& siginfo) {
    if (!(flags_ & SVC_ONESHOT) || (flags_ & SVC_RESTART)) {
        KillProcessGroup(SIGKILL, false);
    }
    ...
}
```

**描述**：`Service::Start` 负责 fork/exec、设置 UID/GID/SELinux 上下文、创建 socket；`Reap` 在服务退出时清理进程组/socket，并根据 `oneshot`、`restart`、`critical` 决定是否重启或重启设备。

**典型现象**：
- 服务反复重启：`init: Service xxx has been restarted too many times`，说明它启动后立刻退出。
- `critical` 服务退出：触发 `reboot`，表现为开机循环。

### 2.7 知识点七：trigger 与 class_start

```text
# system/core/rootdir/init.rc 行 1031-1038 / 1176（实测）
on zygote-start && property:ro.crypto.state=unencrypted
    start zygote
    start zygote_secondary
...
on boot
    class_start core
```

```cpp
// system/core/init/builtins.cpp 行 163 / 761（实测）
static Result<void> do_class_start(const BuiltinArguments& args) { ... }
static Result<void> do_start(const BuiltinArguments& args) { ... }
```

**描述**：`trigger` 是 init 的事件；`on boot`、`on zygote-start`、`on property:xxx` 都是 trigger。`class_start core` 会启动所有 `class core` 的服务（servicemanager、surfaceflinger 等），`start zygote` 启动指定服务。

**为什么 Android 能并行启动**：`class_start` 只是把服务标记为启动，实际 fork 是异步的；init 继续处理后续 action，所以多个服务可以并行起来。

### 2.8 知识点八：ueventd 与设备节点

```cpp
// system/core/init/ueventd.cpp 行 323 起（实测）
int ueventd_main(int argc, char** argv) {
    ...
}
```

**描述**：`ueventd` 监听内核 uevent，按 `ueventd.rc` 创建设备节点、设置 owner/group/mode 与 SELinux 上下文。它是 init 的「设备节点管家」，常以独立服务或 init 内建模式运行。

**排障**：设备节点缺失/权限错，先看 `ueventd.rc` 与 `ls -Z /dev/xxx`；`avc denied` 里出现 `ueventd` 往往是节点上下文配错。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant K as kernel
    participant I as init
    participant SEL as SELinux
    participant P as property service
    participant S as Service
    K->>I: exec /system/bin/init
    I->>I: FirstStageMain 挂载与设备
    I->>SEL: selinux_setup 加载策略
    SEL->>I: 重新 exec second_stage
    I->>P: PropertyInit 与 StartPropertyService
    I->>I: LoadBootScripts 解析 init.rc
    I->>S: trigger 与 class_start
    S-->>I: fork/exec 服务进程
    S-->>I: 退出后 Reap 决定重启
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. init 的第一段和第二段分别做什么？
**常考厂商**：小米 / OPPO
**考点**：init 两段式
**答案**：
- 第一段 `FirstStageMain`（`first_stage_init.cpp:218`）：挂载、设备节点、`DoFirstStageMount`（`:417`）。
- 第二段 `SecondStageMain`（`init.cpp:932`）：属性服务、解析 rc、启动服务。
- 中间 `SetupSelinux`（`selinux.cpp:980`）。
- **加分项**：两段之间通过 `selinux_setup` 重新 exec。

### Q2. init.rc 的 import 是怎么工作的？
**常考厂商**：华为 / 荣耀
**考点**：rc 解析
**答案**：
- `init.rc:10-12` import 厂商 rc、usb rc、`init.${ro.zygote}.rc`。
- `LoadBootScripts`（`init.cpp:322`）解析；`Parser::ParseConfig`（`parser.cpp:238`）递归。
- **加分项**：`ro.zygote` 写错会导致 zygote 服务不存在。

### Q3. 属性服务为什么必须在 rc 之前启动？
**常考厂商**：字节 / 阿里
**考点**：property service
**答案**：
- `PropertyInit`（`property_service.cpp:1600`）建共享内存，`StartPropertyService`（`:1751`）起 socket。
- rc 里的 `${ro.hardware}`、`on property:xxx`、`setprop` 都依赖它。
- **加分项**：属性是跨进程启动的总线，不是简单的 key-value 文件。

### Q4. 一个服务起不来，init 会怎么处理？
**常考厂商**：腾讯 / 美团
**考点**：Service 生命周期
**答案**：
- `Service::Start`（`service.cpp:553`）fork/exec；失败打 `init: cannot execve`。
- 退出后 `Service::Reap`（`:261`）清理；`oneshot` 不重启，`critical` 可能重启设备。
- **加分项**：`init.svc.<name>` 属性反映状态（running/restarting/stopped）。

### Q5. class_start 和 start 有什么区别？
**常考厂商**：vivo / 车厂
**考点**：builtin
**答案**：
- `start <service>` 启动单个服务；`class_start <class>` 启动该 class 下所有服务。
- `builtins.cpp:163`（do_class_start）、`:761`（do_start）。
- **加分项**：`class_start core` 会拉起 servicemanager、surfaceflinger 等一批服务。

### Q6. ueventd 是做什么的？
**常考厂商**：大疆 / 车厂
**考点**：设备节点
**答案**：
- `ueventd_main`（`ueventd.cpp:323`）监听 uevent，按 rc 创建设备节点、设置权限与 SELinux 上下文。
- **加分项**：节点权限/上下文错误会导致 HAL 打不开设备。

### Q7. SELinux 在 init 的哪个阶段加载？
**常考厂商**：华为 / 比亚迪
**考点**：SELinux 启动
**答案**：
- `main.cpp:74` 分派到 `selinux_setup`，`SetupSelinux`（`selinux.cpp:980`）加载策略。
- 在 first 与 second stage 之间。
- **加分项**：策略缺失会 fatal，设备可能黑屏/重启。

### Q8. 为什么 init 是 PID 1，它崩了会怎样？
**常考厂商**：字节 / 小米
**考点**：init 地位
**答案**：
- 内核启动的第一个用户态进程；PID 1 退出会触发 kernel panic/reboot。
- 所以 init 的 critical 服务与 `LOG(FATAL)` 都极其关键。
- **加分项**：init 不管理 Android 业务，但管理所有服务的生死。

### Q9. 服务反复重启怎么排查？
**常考厂商**：OPPO / 车厂
**考点**：启动排障
**答案**：
- 看 `logcat -b all | grep "init:"`，找 `Service xxx has been restarted too many times`。
- 看 `getprop init.svc.xxx` 与 `dmesg`。
- 常见原因：二进制缺失、依赖库缺失、SELinux 拒绝、权限/目录不存在。
- **加分项**：`oneshot` 服务退出不重启是正常的，不要误判。

### Q10. 定制一个开机服务要改哪些文件？
**常考厂商**：车厂 / Tier1
**考点**：定制
**答案**：
- 新增 `xxx.rc`（`service` + `on boot`/`class_start`），放到 `/vendor/etc/init` 或 `/system/etc/init`。
- 配置 SELinux 域与文件上下文；必要时加 `init.rc` import。
- **加分项**：用 `class` 与 `disabled` 控制启动时机，避免拖慢开机。

---

## 5. 新手阅读指引

#### 第 1 步：读入口分派
- **读什么**：`system/core/init/main.cpp:53-80`。
- **为什么读**：理解 init 的四种角色。
- **答案要点**：ueventd/subcontext/selinux_setup/second_stage。
- **自测问题**：second stage 是怎么被执行的？

#### 第 2 步：读 first stage 与 SELinux
- **读什么**：`first_stage_init.cpp:218/417`、`selinux.cpp:980`。
- **为什么读**：开机最早失败点。
- **答案要点**：挂载失败 fatal、SELinux 策略加载。
- **自测问题**：`DoFirstStageMount` 失败会怎样？

#### 第 3 步：读 second stage 与 rc
- **读什么**：`init.cpp:932/1019/1059/1092`、`parser.cpp:211/238`、`init.rc:10-12/1031-1038/1176`。
- **为什么读**：服务编排的核心。
- **答案要点**：属性先行、import、trigger、class_start。
- **自测问题**：`on boot` 与 `on zygote-start` 谁先？

#### 第 4 步：读 Service 生命周期
- **读什么**：`service.cpp:553/738/261`、`builtins.cpp:163/761`。
- **为什么读**：服务起不来/重启循环的根因。
- **答案要点**：fork/exec、oneshot/restart/critical、Reap。
- **自测问题**：critical 服务退出为什么会导致重启？

#### 动手验证
```bash
adb shell getprop init.svc.zygote
adb shell getprop init.svc.surfaceflinger
adb shell dmesg | grep -i "init:"
adb logcat -b all | grep "init:"
adb shell ls -Z /dev | head
```

---

## 6. 边界说明

**深入分析**：
- init 两段、SELinux 加载、rc 解析、属性服务、Service 生命周期、ueventd。

**简要说明**：
- 具体 fstab、AVB/dm-verity 校验、厂商 rc 内容依赖产品；本文只讲机制与定位方法。
- SELinux 策略语法只讲作用，不展开完整 te 文件。

**明确不做**：
- 不把 init 当成 Android Framework 的一部分；它是 Linux 用户态进程。
- 不声称某个 rc 服务一定存在，必须按产品确认。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["init 与 init.rc"]
    SELF --> K["kernel 与 uevent"]
    SELF --> SEL["SELinux"]
    SELF --> P["property service"]
    SELF --> SM["servicemanager"]
    SELF --> Z["zygote"]
    SELF --> SF["surfaceflinger"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| kernel | uevent、cmdline | `ueventd.cpp`、`/proc/cmdline` | 设备节点与启动参数 |
| SELinux | 策略加载、上下文 | `selinux.cpp`、`seapp_contexts` | 强制访问控制 |
| property service | get/set prop | `property_service.cpp` | 跨进程配置/状态 |
| servicemanager | 服务启动 | `servicemanager.rc` | Binder 名字表 |
| zygote | 服务启动、preload | `init.zygote64_32.rc` | App/system_server 孵化 |
| surfaceflinger | 服务启动 | `surfaceflinger.rc` | 显示合成 |

**逐模块业务说明**：
- **kernel**：提供 uevent 与 cmdline；init 只消费，不修改内核。
- **SELinux**：init 加载策略并设置上下文；策略错会导致服务打不开文件/设备。
- **property service**：init 是宿主；所有进程通过它共享启动状态。
- **servicemanager/zygote/SF**：都是 init 的「子服务」，由 rc 决定何时起、崩了怎么重启。

---

## 8. 教学专家补充

### 8.1 易错点

1. **以为 init.rc 是 shell 脚本**：它是 Android init 的自定义 DSL，不是 bash。
2. **以为 `start` 是同步的**：fork/exec 后 init 继续执行，服务可能还没起来。
3. **把 `oneshot` 服务退出当故障**：oneshot 本来就不重启。
4. **忽略 `init.svc.*` 属性**：它是判断服务状态最快的方式。
5. **SELinux 与 Unix 权限混淆**：`chmod` 过了不代表 SELinux 放行。

### 8.2 调试入口

```bash
adb shell getprop | grep init.svc
adb shell dmesg | grep -E "init:|avc:"
adb logcat -b all | grep -E "init:|Service"
adb shell ls -Z /dev | grep <设备>
adb shell ps -AZ | grep <服务>
```

### 8.3 版本差异

- Android 10+ 的 `init.rc` 更依赖 `import` 与 APEX；不同版本 rc 路径可能不同。
- `ueventd` 可能是独立二进制或 init 内建模式，取决于产品配置。
- SELinux 策略分区（system_ext/product/vendor）随版本增加，排障要看完整策略来源。

### 8.4 面试陷阱

- **陷阱**：「init 启动 system_server」——实际是 zygote fork。
- **陷阱**：「服务退出一定会重启」——oneshot 不会。
- **高分思路**：把「解析 rc → trigger → class_start → Service::Start → Reap」串成一条线。

### 8.5 与其他专题的衔接

- 启动总览见 `boot/01_overview`。
- zygote 细节见 `boot/04_zygote`。
- SystemServer 见 `boot/05_systemserver`。
- 开机优化见 `boot/06_boot_optimization`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把 init 的功能再列一遍，而是把「知道 init 管五件事」变成「能讲清它什么时候做、失败边界在哪」：先用 ZPD 找到自己缺的脚手架，再用费曼三轮——第 1 轮讲给门外汉，第 2 轮扛同事追问，第 3 轮讲给面试官并迁移到新增服务场景。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 进程与 PID 1 概念；内核启动用户态进程；服务重启的基本含义 | 不看本文能说出「为什么挂载、SELinux 必须早于 Java 进程」 | 答不出先补 `boot/01_overview` 的七段模型 |
| 最近发展区（借力可学会） | init 的四种角色分派、两段式与 `selinux_setup`、属性服务先于 rc、rc 的 import / parser、`Service::Start` 与 `Service::Reap`、trigger 与 `class_start`、ueventd | 借助 2.1-2.8 锚点，能复述「内核 → first stage → selinux_setup → second stage → rc → service」的完整顺序 | 先看 1.4 图 → 合上文档口述 → 卡壳处回看对应行 |
| 超出当前区（暂不要求） | fstab / AVB / dm-verity 校验细节、SELinux 策略完整语法、厂商私有 rc 内容 | 知道它们属于产品与安全策略细节即可 | 读第 6 章边界说明；后续看 `boot/08_customization` |

**先行组织者（读前 30 秒）**：把 init 想成「一人分饰四角的大管家」——它靠启动参数决定自己今天当 first stage 的搬运工、`selinux_setup` 的门禁安装员、`second stage` 的调度员，还是 `ueventd` 的设备管家；调度员先装好「广播系统」（属性服务），再读名单（init.rc），最后按批次（class）喊人上班。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `system/core/init/main.cpp` 行 53-80 的四角色分派：`selinux_setup` 在 `main.cpp` 行 74、`second_stage` 在行 78、默认 `FirstStageMain`。
2. `system/core/init/init.cpp` 行 932 的 `SecondStageMain`：行 1019 `PropertyInit`、行 1059 `StartPropertyService`、行 1092 `LoadBootScripts`。
3. `system/core/init/service.cpp` 行 553 的 `Service::Start` 与行 261 的 `Service::Reap`：服务的出生与死亡回收。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 SELinux、property、epoll 这些词，讲清「第一个醒来的程序」怎么把系统一圈圈点起来。

**我的 30 秒人话版**：
> 内核醒来后只会叫醒一个程序，名叫 init。init 先干粗活：把系统要用的分区挂好、把设备名单准备好、把安全门禁装好；然后它重新以「调度员」身份跑一遍，先开一个大家都能读写的公告板（属性服务），再拿着一份叫 init.rc 的名单，按顺序把该上班的服务一个个叫起来。谁倒下、要不要重新叫、要不要重启整机，都由它决定。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么 first stage 和 second stage 分开 | `FirstStageMain`（`first_stage_init.cpp` 行 218）、`DoFirstStageMount` 行 417、`SecondStageMain`（`init.cpp` 行 932）（2.2、2.4 节） | 第一段时分区还没挂好、策略还没加载，只能做最基础的挂载与设备准备；第二段才读 rc、起服务 |
| 门禁是谁装的 | `main.cpp` 行 74 分派 `selinux_setup`、`SetupSelinux`（`selinux.cpp` 行 980）（1.4、2.3 节） | 它在 first 与 second 之间独立执行，加载策略后再重新进入 second stage |
| 服务退出后为什么有的会重来有的不会 | `Service::Reap`（`service.cpp` 行 261）、`oneshot` 语义（2.6、8.1 节） | `oneshot` 退出不重启，常驻服务与 `critical` 服务才按策略回收或重启 |

**本轮过关标准**：合上文档，能用「四角色 + 两段 + 公告板 + 名单 + 回收」讲清 init 的一生，并说出「为什么属性服务必须先于 rc 解析」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲错的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 `selinux_setup` 要单独 exec 一段，而不是塞进 first stage？
   - **答**：first stage 的目标是尽快把分区挂起来并准备好设备，SELinux 策略的加载与 enforcing 设置是独立的一步；拆成独立阶段后，「挂载失败」与「策略失败」有清晰的日志边界，日志停在哪一步就知道是挂载还是 SELinux 的问题。
   - **源码证据**：1.4 节评述、2.3 节；`main.cpp:74`、`selinux.cpp:980`。
2. **追问**：为什么 `PropertyInit` 与 `StartPropertyService` 必须在 `LoadBootScripts` 之前？
   - **答**：rc 里的 `on property:name=value` 条件、`${ro.hardware}` 变量展开、`setprop` 内置命令都依赖属性服务已经就绪；属性服务通过共享内存加 socket 提供 `getprop/setprop`，不是普通文件。
   - **源码证据**：2.4 节、Q3；`init.cpp:1019/1059/1092`、`property_service.cpp:1600/1751`。
3. **追问**：一个服务反复重启或根本起不来，靠什么区分？
   - **答**：先用 `getprop init.svc.<name>` 看状态（running / restarting / stopped），再用 `logcat -b all | grep "init:"` 找 `init: cannot execve`、`Service ... has been restarted too many times` 或 rc 解析错误；启动失败先查 `Service::Start` 的 fork/exec、二进制缺失、依赖库、SELinux 拒绝；退出后行为由 `Reap` 的 `oneshot`/`restart`/`critical` 决定。
   - **源码证据**：2.6 节、Q4、Q9；`service.cpp:553/261`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「init.rc 是 shell 脚本」→ 错。它是 Android init 的自定义 DSL，不是 bash（8.1 节）。
- **反例 2**：「`start` 是同步的，执行完下一行服务就已经起来」→ 错。init 只是标记并 fork/exec，随后继续处理后续 action（8.1 节、2.7 节）。
- **反例 3**：「服务退出一定会重启」→ 错。`oneshot` 服务退出本来就不重启，不要误判为故障（8.4 节、Q4）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不清「first stage → selinux_setup → second stage」的顺序与入口 → 回看 1.4、2.1-2.4。
2. 把 `class_start` 与 `start` 混为一谈 → 回看 2.7、`builtins.cpp:163/761`。
3. 解释不了「rc 语法正确但服务就是没起」→ 回看 2.6、Q9 与属性触发条件。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 init，并能把同一框架迁移到「新增一个开机服务要改什么」。

**三句话压缩版**：
1. **是什么**：init 是用户态 PID 1，一个二进制靠参数分饰四角，负责挂载、SELinux、设备节点、属性服务与服务编排。
2. **怎么走**：`main.cpp:53` 分派 → `FirstStageMain` 行 218 挂载与设备 → `selinux_setup` 行 980 加载策略 → `SecondStageMain` 行 932 先起属性服务（行 1019/1059）再 `LoadBootScripts`（行 1092）→ trigger 与 `class_start` → `Service::Start` 行 553 → 退出走 `Service::Reap` 行 261。
3. **为什么/边界**：init 不理解业务，只按 rc 与属性编排；fstab/AVB 校验与完整 SELinux 策略语法属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 先写一个大框 `init (PID 1)`，左上标名字分派 `ueventd / selinux_setup / second_stage / 默认 first`；框内从上到下画五个小框：挂载（`first_stage_init.cpp:218`）→ 策略（`selinux.cpp:980`）→ 属性（`init.cpp:1019/1059`）→ 解析 rc（`init.cpp:1092`）→ trigger / `class_start`；最右侧画一个循环箭头 `Service::Start 553 → 退出 → Reap 261`，并在旁边标 `init.svc.<name>`。

**迁移题（换场景仍用同一框架）**：
- 问题：产品要新增一个开机自启的 native 服务，要改哪些文件、怎么验证？
- 参考思路：在 `myboot.rc` 里写 `service`（名字 + 可执行文件 + 参数），按需加 `class`、`user/group`、`socket`、`oneshot`、`disabled`，放到 `/vendor/etc/init` 或 `/system/etc/init` 并由 `init.rc` import；配置对应的 SELinux 域与文件上下文；用 `class` 与 `disabled` 控制启动时机避免拖慢开机；验证看 `getprop init.svc.<name>` 与 `logcat -b all | grep "init:"`。
- **参考思路的正确性提示**：模板与验证命令来自本文 Q10、5 节动手验证与 8.2 节。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出 init 的四种角色与对应入口，并说明 `selinux_setup` 处在哪个位置。
2. 解释 `Service::Start`、`Service::Reap` 与 `oneshot`/`critical` 的关系，并说出服务反复重启时先查什么。
3. 给定「新增服务后开机卡住」，列出从 rc 解析、属性触发、SELinux 到服务状态的四步排查顺序。

**回到原文补课路径**：
- 入口与两段式：回看 2.1-2.4、1.4 图。
- rc 解析与 trigger：回看 2.5、2.7、Q2、Q5。
- 服务生命周期与排障：回看 2.6、8.1、Q4、Q9。
- 专题衔接：`boot/04_zygote`、`boot/08_customization`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../12_debugging/Boot调试手册.md)。
