# Boot 调试手册（功能 12）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`system/core/init/init.cpp`、`first_stage_init.cpp`、`service.cpp`、`system/core/rootdir/init.rc`、`frameworks/base/cmds/app_process/app_main.cpp`、`frameworks/base/core/java/com/android/internal/os/ZygoteInit.java`、`frameworks/base/services/java/com/android/server/SystemServer.java`、`system/core/bootstat/bootstat.cpp`。
> 一句话摘要：启动调试必须**按 bootloader → kernel → init → servicemanager → zygote → system_server → AMS/Launcher 分阶段固定证据**；`boot_progress`、`dmesg`、`logcat -b all`、`bootstat`、`getprop` 是五把尺子，不能用下一阶段的日志解释上一阶段的失败。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Android 启动是一条跨进程链，不是单个服务。任何一段失败，最终表现都可能是「黑屏」「卡 logo」「Launcher 不起」「开机慢」。调试启动的关键是**先定位阶段，再定位失败点**。

| 阶段 | 进程 | 第一证据 |
|---|---|---|
| Bootloader | bootloader | `ro.boot.bootreason`、bootstat |
| Kernel | kernel | `dmesg`、`Kernel panic` |
| init first stage | init | `dmesg`、`ro.boottime.init.*` |
| init second stage | init | `logcat -b all -s init`、service 状态 |
| servicemanager | servicemanager | `service list` |
| Zygote | zygote | `logcat -b crash`、tombstone |
| system_server | system_server | `logcat -b crash`、`/data/anr`、Watchdog |
| AMS/Launcher | system_server/App | `sys.boot_completed`、`dumpsys activity` |

### 1.2 为什么（Why）——为什么必须分阶段

1. **init 失败会阻断后续**：服务没起来，Zygote/SystemServer 根本不会跑。
2. **Zygote 崩溃会反复重启**：`System zygote died` 与 system_server crash 是两种不同问题。
3. **boot_progress 是时间尺**：没有它，只能猜「慢在哪」。
4. **属性是触发器**：`on property:` 不匹配，服务永远不启动。
5. **SELinux 是隐形门**：avc denied 不一定让进程崩，但会让服务/文件访问失败。

### 1.3 怎么做（How）

一句话：**先看 `sys.boot_completed` 与 `boot_progress` 定位到阶段；再用 `dmesg`/`logcat -b all` 找该阶段第一条错误；最后用 `service list`、`getprop`、`ls -Z` 验证。**

### 1.4 五阶段证据图

```mermaid
graph TD
    BL["Bootloader"]
    K["Kernel"]
    I["init"]
    SM["servicemanager"]
    Z["Zygote"]
    SS["system_server"]
    HOME["AMS 与 Launcher"]
    BL --> K --> I --> SM --> Z --> SS --> HOME
```

---

## 2. 核心代码剖析

### 2.1 知识点一：init 两个 stage

```cpp
// system/core/init/init.cpp 行 932 / 322 / 1059 已实测
int SecondStageMain(int argc, char** argv) {
    // ...
    StartPropertyService(&property_fd);   // 行 1059
    LoadBootScripts(am, sm);              // 行 1092
}
static void LoadBootScripts(ActionManager& action_manager, ServiceList& service_list) { ... } // 行 322
```

**描述**：first stage 挂载分区、准备环境；second stage 解析 init.rc、启动 property service、执行 trigger、拉起服务。

**调试意义**：first stage 失败通常在 `dmesg`；second stage 失败看 `init` 日志的 `ParseConfig`、`cannot start`。

### 2.2 知识点二：init.rc 的触发与 zygote 启动

```text
# system/core/rootdir/init.rc 行 1037-1038 / 1063 / 1174-1176 已实测
on boot
    ...
    start zygote
    start zygote_secondary
...
on boot
    class_start hal
    class_start core
```

**描述**：`on boot` 触发后，`class_start core` 拉起 core 服务（含 servicemanager/zygote），`start zygote` 显式启动 Zygote。

**调试意义**：Zygote 没起来先看 `init.rc` 是否执行到 `on boot`、属性是否匹配、服务是否 disabled。

### 2.3 知识点三：Service::Start/Reap 决定服务生死

```cpp
// system/core/init/service.cpp 行 553 / 261 / 738 已实测
Result<void> Service::Start() { ... }
void Service::Reap(const siginfo_t& siginfo) { ... }
Result<void> Service::StartIfNotDisabled() { ... }
```

**描述**：init 根据 `service` 定义的 class/oneshot/restart 策略启动与回收。`Reap` 处理子进程退出，决定是否重启。

**调试意义**：服务反复重启看 `Reap` 的退出码与 `oneshot/restart`；`StartIfNotDisabled` 解释为什么 disabled 服务不启动。

### 2.4 知识点四：Zygote 主链

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java 行 883 / 954 / 981 / 1002 已实测
public static void main(String[] argv) {
    // ...
    preload(bootTimingsTraceLog);          // 行 954
    zygoteServer = new ZygoteServer(isPrimaryZygote); // 行 981
    caller = zygoteServer.runSelectLoop(abiList);      // 行 1002
}
```

**描述**：app_process 进入 ZygoteInit，preload 类和资源，创建 ZygoteServer，进入 select loop；收到 fork 请求后 fork 出 App/system_server。

**调试意义**：Zygote 崩溃看 `logcat -b crash`/tombstone；preload 失败会直接起不来；`runSelectLoop` 退出意味着 Zygote 死亡。

### 2.5 知识点五：SystemServer 三阶段与 boot phase

```java
// frameworks/base/services/java/com/android/server/SystemServer.java 行 664 / 777 / 1092 / 1387 / 1455 已实测
public static void main(String[] args) { ... }        // 664
private void run() { ... }                           // 777
private void startBootstrapServices(...) { ... }     // 1092
private void startCoreServices(...) { ... }          // 1387
private void startOtherServices(...) { ... }         // 1455
```

**描述**：SystemServer 先 bootstrap（AMS/ATMS/PKMS 等），再 core（Battery/Usage 等），再 other（WMS/SF 等），期间调用 `SystemServiceManager.startBootPhase` 推进阶段。

**调试意义**：卡在哪个 phase 看 `SystemServer` 日志与 `startBootPhase`；`sys.boot_completed` 由 AMS 在 `systemReady` 后置位。

### 2.6 知识点六：boot_progress 与 bootstat 是时间尺

```cpp
// frameworks/base/core/jni/AndroidRuntime.cpp 行 1222 已实测
addBootEvent("boot_progress_start");
```

```text
# frameworks/base/services/core/java/com/android/server/EventLogTags.logtags 行 155 / 162-170
3010 boot_progress_system_run
3060 boot_progress_pms_start
3070 boot_progress_pms_system_scan_start
3080 boot_progress_pms_data_scan_start
3090 boot_progress_pms_scan_end
3100 boot_progress_pms_ready
```

**描述**：`boot_progress_*` 是 EventLog 事件，`bootstat` 持久化启动事件；两者一起构成开机时间线。

**调试意义**：先看缺失的事件定位卡住阶段；再看相邻事件差值定位耗时。

### 2.7 知识点七：属性与 SELinux 是隐形门

```bash
# 属性触发与服务状态
adb shell getprop | grep -E "init.svc|ro.boot|sys.boot"
adb shell dmesg | grep avc
```

**描述**：`on property:xxx=yyy` 依赖属性值；SELinux 拒绝会出现在 dmesg，不一定让进程崩。

**调试意义**：服务不启动先看 `getprop init.svc.<name>` 与属性值；文件/服务访问失败看 avc。

---

## 3. 调试决策流程（Mermaid）

```mermaid
flowchart TD
    A["开机异常"] --> B{"sys.boot_completed=1 吗"}
    B -->|否| C{"init 服务起来了吗"}
    C -->|否| D["查 init.rc/属性/SELinux"]
    C -->|是| E{"Zygote 活着吗"}
    E -->|否| F["查 crash/tombstone/preload"]
    E -->|是| G{"system_server 活着吗"}
    G -->|否| H["查 crash/anr/Watchdog"]
    G -->|是| I["查 AMS/PKMS/SF/Launcher 阶段"]
    B -->|是| J["查首帧/Launcher 与优化"]
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 开机黑屏，怎么分阶段定位？
**常考厂商**：车厂 / 小米
**考点**：五阶段
**答案**：
- 先 `getprop sys.boot_completed`；再看 `logcat -b events | grep boot_progress` 缺失项。
- `service list` 看关键服务；`ps -A` 看 zygote/system_server。
- **加分项**：黑屏不一定是显示，可能 Launcher/AMS 没起。

### Q2. init 服务起不来，怎么查？
**常考厂商**：OPPO / 车厂
**考点**：init.rc/Service
**答案**：
- `getprop init.svc.<name>` 状态；`logcat -b all -s init` 看 `ParseConfig`/`cannot start`。
- 查 service 定义、class、oneshot、user/group、seclabel。
- **加分项**：属性 trigger 不匹配也会导致不启动。

### Q3. Zygote 崩了会怎样？
**常考厂商**：华为 / 车厂
**考点**：Zygote 生命周期
**答案**：
- Zygote 死亡会导致后续 App/system_server 无法 fork；系统可能重启。
- 看 `logcat -b crash`、`/data/tombstones`、`System zygote died`。
- **加分项**：preload 失败也会表现为 Zygote 起不来。

### Q4. system_server 卡死怎么发现？
**常考厂商**：字节 / 车厂
**考点**：Watchdog
**答案**：
- `logcat -b crash`/`/data/anr`；Watchdog 日志 `*** WATCHDOG KILLING SYSTEM PROCESS`。
- `dumpsys activity`/`dumpsys window` 是否可响应。
- **加分项**：Watchdog 是症状，根因常在锁/ binder 阻塞。

### Q5. 服务进程存在但 `service list` 看不到，为什么？
**常考厂商**：通用
**考点**：Binder 注册
**答案**：
- 进程起来 ≠ 服务已 `addService`；看服务初始化是否完成。
- `service list` 查的是 servicemanager；HIDL 服务在 `lshal`。
- **加分项**：AIDL 服务名与实例名要对。

### Q6. 新增 init 服务后开机失败，怎么排查？
**常考厂商**：车厂
**考点**：init.rc
**答案**：
- 先看 `init` 日志的解析错误；再 `getprop init.svc.<name>`。
- 查 user/group/seclabel/权限；`dmesg | grep avc`。
- **加分项**：oneshot 服务退出不代表失败，要看退出码。

### Q7. 属性触发的动作不执行，为什么？
**常考厂商**：OPPO / 车厂
**考点**：property trigger
**答案**：
- `getprop <name>` 值是否与 `on property:` 完全匹配；属性是否已声明。
- 触发时机是否早于属性设置；`on boot` 与 `on property` 顺序。
- **加分项**：`persist.*` 与 `ro.*` 的写入时机不同。

### Q8. boot loop 怎么留证据？
**常考厂商**：通用
**考点**：现场取证
**答案**：
- 串口/`dmesg` 抓 kernel/init；`logcat -b all` 抓 Java；`/data/tombstones`、`/data/anr`。
- bootloader 的 `ro.boot.bootreason`/last kmsg。
- **加分项**：boot loop 可能来不及起来，优先串口/ramoops。

### Q9. 首帧黑屏但 `sys.boot_completed=1`，怎么查？
**常考厂商**：车厂 / 大疆
**考点**：显示链路
**答案**：
- `dumpsys SurfaceFlinger` 看 display/layer；`dumpsys activity` 看 Home。
- 查 SF/HWC 与 Launcher；perfetto 看首帧。
- **加分项**：boot_completed 只代表 AMS 就绪，不代表首帧上屏。

### Q10. 开机优化怎么保证可回退？
**常考厂商**：车厂 / 通用
**考点**：优化工程化
**答案**：
- 每个优化加属性开关；记录优化前后 `boot_progress` 差值与 P90。
- 先并行/延迟低风险项，再动 init/SystemServer 关键路径。
- **加分项**：没有测量的优化不是优化，是换 bug。

---

## 5. 新手阅读指引

#### 第 1 步：建立阶段模型
- **读什么**：本文 1.1-1.4；`boot/01_overview`。
- **为什么读**：不分阶段就无法归属日志。
- **答案要点**：bootloader/kernel/init/servicemanager/zygote/system_server/AMS。
- **自测问题**：`sys.boot_completed` 由谁置位？

#### 第 2 步：读 init
- **读什么**：`init.cpp:932/322/1059`、`service.cpp:553/261`、`init.rc:1037/1063/1176`。
- **为什么读**：服务起不来都在这。
- **答案要点**：两 stage、trigger、class_start、Start/Reap。
- **自测问题**：服务 disabled 会启动吗？

#### 第 3 步：读 Zygote/SystemServer
- **读什么**：`ZygoteInit.java:883/954/981/1002`、`SystemServer.java:664/777/1092/1387/1455`。
- **为什么读**：system_server 从哪来、卡在哪阶段。
- **答案要点**：preload、fork、三阶段、boot phase。
- **自测问题**：Zygote 死亡会影响谁？

#### 第 4 步：动手
```bash
adb shell getprop sys.boot_completed
adb shell logcat -b events -d | grep boot_progress
adb shell bootstat
adb shell dmesg | grep -E "init|avc|panic"
```

---

## 6. 边界说明

**深入分析**：init/Service、init.rc、Zygote、SystemServer、boot_progress/bootstat。

**简要说明**：bootloader/kernel 内部、厂商 init 扩展只给排查入口。

**明确不做**：不编造 bootloader/kernel 行号；不把 `boot_completed` 当首帧完成。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Boot 调试"]
    SELF --> INIT["init 与服务"]
    SELF --> ZY["Zygote"]
    SELF --> SS["SystemServer"]
    SELF --> PKMS["PKMS 扫描"]
    SELF --> SF["SurfaceFlinger 首帧"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理业务 |
|---|---|---|---|
| init | 服务/触发 | `init.cpp`、`init.rc` | 拉起进程 |
| Zygote | fork/App | `ZygoteInit.java` | 进程孵化 |
| SystemServer | 服务阶段 | `SystemServer.java` | 系统服务启动 |
| PKMS | 包扫描 | `InitAppsHelper` | 开机扫描 |
| SF/HWC | 首帧 | `SurfaceFlinger` | 显示上屏 |

---

## 8. 教学专家补充

### 8.1 三个真实故障案例

**案例 A：卡在 init，Zygote 未启动**
- 证据：`getprop init.svc.zygote` 为空；`logcat -b all -s init` 显示 `ParseConfig` 错误；`dmesg` 有 avc。
- 根因：init.rc 语法/属性/权限。
- 处理：修 rc/sepolicy；先 `init` 语法检查，再上机。
- 验证：zygote 启动，system_server fork。

**案例 B：Zygote 反复死亡**
- 证据：`logcat -b crash` 有 `System zygote died`；tombstone 指向 preload/native。
- 根因：preload 资源/库/ABI 问题。
- 处理：查 preload 列表、native 库、16KB/ABI；回退最近改动。
- 验证：Zygote 稳定，App 可 fork。

**案例 C：boot_completed=1 但黑屏**
- 证据：`dumpsys SurfaceFlinger` 无 layer/display；`dumpsys activity` Home 存在。
- 根因：SF/HWC/显示链路，不是 AMS。
- 处理：查 composer/display/首帧；perfetto 看 SF。
- 验证：首帧上屏，Launcher 可见。

### 8.2 命令速查

| 目的 | 命令 |
|---|---|
| 启动完成 | `getprop sys.boot_completed` |
| 启动事件 | `logcat -b events -d | grep boot_progress` |
| bootstat | `bootstat`、`bootstat -p` |
| init 日志 | `logcat -b all -s init` |
| 服务状态 | `getprop init.svc.<name>`、`service list` |
| 崩溃 | `logcat -b crash`、`/data/tombstones` |
| SELinux | `dmesg | grep avc` |

### 8.3 易错点

1. **`boot_completed=1` ≠ 首帧完成**。
2. **进程存在 ≠ 服务已注册**。
3. **oneshot 退出 ≠ 服务失败**。
4. **属性 trigger 必须值完全匹配**。
5. **boot loop 优先串口/ramoops，不要等 logcat**。


### 8.4 Android 14-16 对 Boot 调试的影响

| 版本 | 变化 | 调试影响 |
|---|---|---|
| Android 14 | 启动主链未重写；FGS/BAL 等行为变更影响 system_server 启动后的服务 | 启动卡住先看 init/zygote/SystemServer，不要先怀疑新行为 |
| Android 15 | 16KB page size 支持（`CONFIG_ARM64_16K_PAGES`、`PRODUCT_MAX_PAGE_SIZE_SUPPORTED`）；lazy preload 配置 | 16KB 设备上 native 库/预编译包不兼容会表现为 Zygote/进程启动失败；查 ELF 对齐 |
| Android 16 | 16KB 兼容属性（`bionic.linker.16kb.app_compat.enabled`、`pm.16kb.app_compat.disabled`、`android:pageSizeCompat`）；预编译检查 | 老 App 在 16KB 设备启动失败先看兼容开关与 pageSizeCompat |

**口径**：以上基于公开 AOSP/官方文档，非 Android 13 基线实测；新版不写行号。详见 `boot/11_version_diff`。

### 8.5 日志字段怎么读

启动日志按阶段读，字段语义如下：

| 字段/关键字 | 出处 | 含义 | 误判点 |
|---|---|---|---|
| `ro.boottime.init.*` | init/property | init 各阶段耗时 | 不是总开机时间 |
| `boot_progress_*` | EventLog | 启动里程碑 | 缺失才说明卡住 |
| `init: ParseConfig`/`cannot start` | init | rc/服务失败 | 不是内核问题 |
| `System zygote died` | logcat crash | Zygote 死亡 | 不是普通 App crash |
| `WATCHDOG KILLING SYSTEM PROCESS` | Watchdog | system_server 卡死 | 是症状不是根因 |
| `avc: denied` | dmesg | SELinux | 不一定崩，但会阻断 |
| `sys.boot_completed` | property | AMS 就绪 | 不代表首帧上屏 |

**读法**：先按时间顺序确认「上一条正常日志 → 第一条错误日志」，再看错误属于 init/Zygote/SystemServer/SELinux 哪类；不要用后续阶段的日志解释前面的失败。

### 8.6 调试检查清单

1. `sys.boot_completed` 是什么值？缺失还是延迟？
2. `boot_progress` 缺哪一项？对应哪个阶段？
3. init 服务状态 `init.svc.<name>` 正常吗？
4. Zygote 活着吗？有 tombstone/`System zygote died` 吗？
5. system_server 活着吗？有 Watchdog/ANR 吗？
6. PKMS 扫描完成了吗？`pms_scan_end` 有吗？
7. AMS 启动 Home 了吗？`dumpsys activity` 有 Launcher 吗？
8. SF/HWC 有 display/layer 吗？首帧上了吗？
9. `dmesg` 有 avc/panic/IO 错误吗？
10. 16KB 设备上 native 库/预编译包对齐吗？


### 8.7 五分钟现场排障剧本

1. **固定现象**：卡 logo/黑屏/重启/boot_completed 不置位/开机慢。
2. **查完成位**：`getprop sys.boot_completed`、`getprop init.svc.zygote`。
3. **查时间线**：`logcat -b events -d | grep boot_progress`；`bootstat`。
4. **查 init**：`logcat -b all -s init` 的 ParseConfig/cannot start；`dmesg`。
5. **查 Zygote**：`logcat -b crash`、tombstone、`System zygote died`。
6. **查 system_server**：crash/ANR/Watchdog；`dumpsys activity` 是否可响应。
7. **查服务**：`service list` 关键服务；`getprop init.svc.<name>`。
8. **查 SELinux/属性**：`dmesg | grep avc`；`getprop` 触发值。
9. **查首帧**：`dumpsys SurfaceFlinger` display/layer；perfetto。
10. **留证**：dmesg + logcat -b all + bootstat + tombstone，优先串口/ramoops。


### 8.8 字段速查

| 字段 | 含义 | 异常时说明什么 |
|---|---|---|
| `sys.boot_completed` | AMS 就绪 | 空/0 说明未完成 |
| `init.svc.<name>` | init 服务状态 | running/stopped/restarting |
| `ro.boottime.init.*` | init 阶段耗时 | 单项异常大 |
| `boot_progress_*` | 启动里程碑 | 缺失即卡住 |
| `ro.boot.bootreason` | 重启原因 | 判断异常重启 |
| `service.bootanim.exit` | 开机动画退出 | 不退/早退 |

> 属性名以本基线 `getprop` 实际输出为准；新版可能新增。


### 8.9 三条误判提醒

1. **`sys.boot_completed=1` 不等于首帧上屏**：它只代表 AMS 就绪，显示问题继续查 SF/HWC/Launcher。
2. **进程存在不等于服务可用**：Binder 注册、初始化完成、SELinux 都可能让服务不可用。
3. **oneshot 服务退出不等于失败**：要看退出码与设计意图，不要只看进程消失。

4. **boot loop 的日志可能不完整**：优先串口/ramoops/last kmsg，不要只依赖已起来后的 logcat。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把调试命令再列一遍，而是把「知道要分阶段看日志」变成「能按五把尺子固定证据、按字段排除误判」：先用 ZPD 找到缺失的脚手架，再用费曼三轮——第 1 轮讲给门外汉，第 2 轮扛同事追问，第 3 轮讲给面试官并迁移到五分钟现场排障。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 会连 `adb`、看 `logcat` 与 `dmesg`；知道黑屏 / 卡 logo / 重启是不同的现象 | 不看本文能说出「为什么不能只看 logcat」 | 答不出先补 `boot/01_overview` 的七段链路 |
| 最近发展区（借力可学会） | 分阶段固定证据、五把尺子（`boot_progress`、`dmesg`、`logcat -b all`、`bootstat`、`getprop`）、init 两个 stage 与 `Service::Start/Reap`、Zygote 主链、SystemServer 三阶段与 boot phase、属性与 SELinux 隐形门、日志字段读法、检查清单、五分钟排障剧本、三条误判提醒 | 借助 1.1 表与 2.1-2.7 锚点，能对任意现象写出「先查什么、再查什么、什么算正常」 | 先看 1.4 阶段图与 8.7 剧本 → 合上文档口述 → 卡壳处回看对应行 |
| 超出当前区（暂不要求） | bootloader / kernel 内部机制、厂商 init 扩展、16 KB 新版本源码行号 | 知道它们属于厂商 / 新版本边界即可，不要求能改 | 读第 6 章边界说明与 8.4 口径；后续看 `boot/11_version_diff` |

**先行组织者（读前 30 秒）**：把启动调试想成「拿着五把尺子逐段体检」——`getprop sys.boot_completed` 先看生命体征，`boot_progress` 看时间线缺哪一环，`dmesg` 看底层与 avc，`logcat -b all` 看各进程的第一条错误，`bootstat` 对账落盘事件；每段只用它自己的尺子，不拿下一段的尺子量上一段。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `system/core/init/init.cpp` 行 932 的 `SecondStageMain`（行 1059 `StartPropertyService`、行 1092 `LoadBootScripts`）与行 322 的 `LoadBootScripts` 定义。
2. `system/core/init/service.cpp` 行 553 的 `Service::Start`、行 261 的 `Service::Reap`、行 738 的 `Service::StartIfNotDisabled`。
3. `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` 行 883 的 `main`（行 954 `preload`、行 981 `new ZygoteServer`、行 1002 `runSelectLoop`）与 `SystemServer.java` 行 664/777/1092/1387/1455。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 EventLog、BootPhase、tombstone 这些词，讲清「为什么调试开机要分段、每段看什么」。

**我的 30 秒人话版**：
> 手机开机是一条跨很多程序的流水线，任何一段停住，表现出来都可能是黑屏或重启。调试时先别急着刷机，而是先问「完成信号到了吗、时间线走到哪一步」，再按段查：第一个管家有没有把服务叫起来，App 母体有没有崩溃日志，系统总管有没有被看门狗抓到卡死，最后才是屏幕有没有第一帧。每一段有自己的证据，不能拿后一段的日志解释前一段的失败。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| init 在第一段还是第二段失败 | `SecondStageMain`（`init.cpp:932`）、`StartPropertyService` 行 1059、`LoadBootScripts` 行 1092/322（2.1、2.2 节） | first stage 失败通常在 `dmesg`；second stage 失败看 init 日志的 `ParseConfig`、`cannot start` |
| 服务为什么起不来或反复重启 | `Service::Start`（`service.cpp:553`）、`Service::Reap` 行 261、`StartIfNotDisabled` 行 738（2.3 节） | 看 `init.svc.<name>` 状态，再看 `Reap` 的退出码与 `oneshot/restart` 策略，`disabled` 服务不随 class 自动起 |
| 为什么 `boot_completed=1` 还能黑屏 | `ActivityManagerService` 之后还有 SF / Launcher 首帧；三条误判提醒第 1 条（8.9 节） | `sys.boot_completed=1` 只代表 AMS 就绪，显示继续查 `dumpsys SurfaceFlinger` 与 Home |

**本轮过关标准**：合上文档，能用「五把尺子 + 每段第一证据」讲清分阶段调试，并说出「`sys.boot_completed=1`、进程存在、oneshot 退出」这三件事各自不等于什么。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲错的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么一定要「先定阶段，再看该阶段第一条错误」？
   - **答**：启动跨进程，上一段没起来会让下一段出现连带现象；日志字段表明确要求按时间顺序确认「上一条正常日志 → 第一条错误日志」，再看错误属于 init / Zygote / SystemServer / SELinux 哪类，不要用后续阶段的日志解释前面的失败。
   - **源码证据**：1.2 节第 1、2 条、8.5 节读法；`init.cpp:322/932/1092`、`ZygoteInit.java:883`。
2. **追问**：服务进程存在，但 `service list` 看不到它，为什么？
   - **答**：进程起来不等于服务已 `addService`，要看服务初始化是否完成；`service list` 查的是 servicemanager，HIDL 服务在 `lshal`；AIDL 服务名与实例名也要对。
   - **源码证据**：Q5、8.1 案例 A、8.9 节第 2 条。
3. **追问**：`sys.boot_completed=1` 了还黑屏，怎么查？
   - **答**：先 `dumpsys SurfaceFlinger` 看 display / layer，再 `dumpsys activity` 看 Home；看 `wm_boot_animation_done` 与 `sf_stop_bootanim` 是否出现；对照案例 C：根因可能在 SF / HWC / 显示链路，不是 AMS。
   - **源码证据**：Q9、8.1 案例 C、8.6 清单第 8 项。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「`sys.boot_completed=1` 就是首帧完成」→ 错。它只代表 AMS 就绪（8.9 节第 1 条、8.3 节）。
- **反例 2**：「服务进程还在，服务就可用」→ 错。Binder 注册、初始化完成、SELinux 都可能让它不可用（8.9 节第 2 条、Q5）。
- **反例 3**：「oneshot 服务进程消失就是失败」→ 错。要看退出码与设计意图（8.9 节第 3 条、8.3 节）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只会说「看 logcat」，说不出另外四把尺子 → 回看 1.1、8.2、8.7。
2. 把 `init.svc.<name>`、`sys.boot_completed`、`service.bootanim.exit` 的含义混淆 → 回看 8.8 字段速查。
3. 遇到 boot loop 还在等 logcat → 回看 8.9 节第 4 条、Q8。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 Boot 调试，并能把同一框架迁移到五分钟现场排障。

**三句话压缩版**：
1. **是什么**：启动调试是按 bootloader → kernel → init → servicemanager → zygote → system_server → AMS/Launcher 分阶段固定证据，五把尺子是 `boot_progress`、`dmesg`、`logcat -b all`、`bootstat`、`getprop`。
2. **怎么走**：先看 `sys.boot_completed` 与 `boot_progress` 定位阶段 → `dmesg` 找 kernel / init / avc → `logcat -b all -s init` 与 `init.svc.<name>` 看服务（`service.cpp:553/261`）→ `logcat -b crash` / tombstone / `/data/anr` / Watchdog 看 zygote 与 system_server → `service list`、`getprop` → `dumpsys SurfaceFlinger` / `dumpsys activity` 看首帧与 Home。
3. **为什么/边界**：不能用下一阶段日志解释上一阶段失败；三条误判提醒要牢记；bootloader/kernel 内部与新版行号属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画一条竖轴七个节点：Bootloader → Kernel → init → servicemanager → Zygote → system_server → AMS/Launcher；每个节点右侧写第一证据；左边画五个方框写五把尺子，并连线到对应节点；最下面画一个流程图：`boot_completed?` → 否 → `init 服务?` → `Zygote?` → `system_server?` → `AMS/PKMS/SF`；是 → `首帧/Launcher`；右下角用红笔写三条误判。

**迁移题（换场景仍用同一框架）**：
- 问题：现场同事反馈「开机卡 logo，没有 `sys.boot_completed`」，给你五分钟，按什么顺序排查？
- 参考思路：按 8.7 剧本：固定现象 → `getprop sys.boot_completed` 与 `getprop init.svc.zygote` → `logcat -b events -d | grep boot_progress` 与 `bootstat` 看时间线缺哪一项 → `logcat -b all -s init` 的 ParseConfig / cannot start 与 `dmesg` → `logcat -b crash`、tombstone、`System zygote died` → crash / ANR / Watchdog 与 `dumpsys activity` → `service list` 与 `getprop init.svc.<name>` → `dmesg | grep avc` 与属性触发值 → `dumpsys SurfaceFlinger` → 最后固定 dmesg + logcat -b all + bootstat + tombstone，优先串口 / ramoops。
- **参考思路的正确性提示**：步骤与命令均来自 8.7 五分钟现场排障剧本与 8.6 检查清单。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，写出五把尺子各自看什么、对应哪个阶段，以及至少 3 个代码锚点。
2. 解释三条误判（`boot_completed=1`、进程存在、oneshot 退出），并各给一个反例场景。
3. 给定「Zygote 反复死亡」，按 `logcat -b crash`、tombstone、preload、native 库 / ABI 写出排查顺序。

**回到原文补课路径**：
- 阶段与五把尺子：回看 1.1-1.4、8.2、8.8。
- init 与 Service：回看 2.1-2.3、Q2、Q6。
- Zygote / SystemServer：回看 2.4、2.5、Q3、Q4。
- 时间线、属性与误判：回看 2.6、2.7、8.5、8.9、Q7、Q9。
- 现场剧本与清单：回看 8.6、8.7；专题见 `boot/07_troubleshooting`、`boot/11_version_diff`。

---
