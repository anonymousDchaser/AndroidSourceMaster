# ServiceManager 与 Binder 服务注册（功能 03）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/native/cmds/servicemanager/main.cpp`、`ServiceManager.cpp`、`Access.cpp`、`servicemanager.rc`、`vndservicemanager.rc`、`system/hwservicemanager/service.cpp`、`frameworks/native/libs/binder/IServiceManager.cpp`、`LazyServiceRegistrar.cpp`、`frameworks/native/libs/binder/ndk/service_manager.cpp`。
> 一句话摘要：ServiceManager 是 Binder 的「电话簿」——它不执行业务，只维护「服务名 → Binder 句柄」的映射；servicemanager、vndservicemanager、hwservicemanager 三套实例分别服务 system、vendor、HAL 三个域。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

ServiceManager 是 Android Binder 机制的**服务发现中心**：

- 每个 Binder 服务启动后调用 `addService(name, binder)` 注册；
- 客户端调用 `getService(name)` 拿到 Binder 代理；
- 它自己也是一个 Binder 服务，注册名是 `"manager"`；
- 它通过 `becomeContextManager()` 成为 binder 驱动的 0 号节点（context manager）。

Android 里有三套实例：

| 实例 | 驱动 | 服务的域 | 典型服务 |
|---|---|---|---|
| `servicemanager` | `/dev/binder` | 系统/App | `activity`、`package`、`window` |
| `vndservicemanager` | `/dev/vndbinder` | vendor 进程 | vendor 私有服务 |
| `hwservicemanager` | `/dev/hwbinder` | HIDL HAL | `android.hardware.camera.provider@2.6::ICameraProvider` |

### 1.2 为什么（Why）——为什么要独立的服务发现进程

1. **Binder 需要一个「根」**：客户端只知道服务名，不知道对方进程/句柄；context manager 把名字解析成内核 binder 节点。
2. **权限与隔离**：servicemanager 可以在 `addService/getService` 时做 UID/SELinux 检查（`Access.cpp`），阻止越权注册/查找。
3. **进程生命周期解耦**：服务可以晚于客户端启动；客户端 `getService` 等到服务出现即可，不需要硬编码 PID。
4. **多域隔离**：system/vendor/HAL 用不同 binder 驱动与不同 manager，避免 vendor 服务污染 system 名字空间。
5. **lazy service**：HAL 可以按需启动，ServiceManager 记录「已声明但未启动」的状态，客户端第一次查找时触发启动。
6. **可观测**：`service list`、`dumpsys`、`lshal` 都基于这张表，是排障的第一站。

### 1.3 怎么做（How）

一句话：**servicemanager 打开 binder 驱动 → 把自己注册为 `"manager"` → `becomeContextManager()` → 进入 looper 循环 → 服务方 `addService`、客户端 `getService`、调试方 `listServices` 都通过 binder 调用它**。

### 1.4 三套 ServiceManager 总图

```mermaid
graph TD
    APP["App 与 system_server"]
    VND["vendor 进程"]
    HAL["HIDL HAL"]
    SM["servicemanager /dev/binder"]
    VSM["vndservicemanager /dev/vndbinder"]
    HSM["hwservicemanager /dev/hwbinder"]
    APP -->|addService/getService| SM
    VND -->|addService/getService| VSM
    HAL -->|addService/getService| HSM
```

**评述**：三套 manager 不是主从关系，而是三个独立的名字空间；一个服务注册在哪个 manager，取决于它打开的是哪个 binder 驱动。App 默认看不到 vendor/HAL 服务，除非通过特定接口转发。

---

## 2. 核心代码剖析

### 2.1 知识点一：servicemanager 的启动

```cpp
// frameworks/native/cmds/servicemanager/main.cpp 行 113-142（实测）
int main(int argc, char** argv) {
    const char* driver = argc == 2 ? argv[1] : "/dev/binder";        // 行 122
    sp<ProcessState> ps = ProcessState::initWithDriver(driver);      // 行 124
    ps->setThreadPoolMaxThreadCount(0);
    ps->setCallRestriction(ProcessState::CallRestriction::FATAL_IF_NOT_ONEWAY);

    sp<ServiceManager> manager = sp<ServiceManager>::make(std::make_unique<Access>());
    manager->addService("manager", manager, false, ...);             // 行 129

    IPCThreadState::self()->setTheContextObject(manager);
    ps->becomeContextManager();                                      // 行 134

    sp<Looper> looper = Looper::prepare(false);
    BinderCallback::setupTo(looper);
    ClientCallbackCallback::setupTo(looper, manager);
    while (true) { looper->pollAll(-1); }                            // 行 141-142
}
```

**描述**：先打开 binder 驱动，创建 `ServiceManager` 并把自己注册为 `"manager"`，再 `becomeContextManager()` 告诉内核「我是 0 号节点」。之后进入 looper，处理 `addService/getService/listServices`。

**为什么线程池设为 0**：servicemanager 是单线程事件循环，避免多线程竞争名字表；所有请求串行处理。

### 2.2 知识点二：addService / getService / listServices

```cpp
// frameworks/native/cmds/servicemanager/ServiceManager.cpp 行 232 / 295 / 349（实测）
Status ServiceManager::getService(const std::string& name, sp<IBinder>* outBinder) { ... }
Status ServiceManager::addService(const std::string& name, const sp<IBinder>& binder,
        bool allowIsolated, int32_t dumpPriority) { ... }
Status ServiceManager::listServices(int32_t dumpPriority, std::vector<std::string>* outList) { ... }
```

**描述**：
- `addService` 把名字与 binder 句柄写入映射，检查是否重复、是否允许 isolated 进程访问。
- `getService` 按名字查句柄；找不到返回 null（不是抛异常）。
- `listServices` 返回当前注册的所有名字，`service list` 就是它。

**关键点**：名字是全局唯一的；重复 `addService` 会失败。服务崩溃后，binder 驱动会通知 manager 清理死亡节点，客户端下次 `getService` 会拿到 null 或重新等待。

### 2.3 知识点三：三套 manager 的分工

```text
# frameworks/native/cmds/servicemanager/servicemanager.rc（实测）
service servicemanager /system/bin/servicemanager
    class core animation
    critical
    onrestart class_restart --only-enabled main
```

```text
# frameworks/native/cmds/servicemanager/vndservicemanager.rc（实测）
service vndservicemanager /vendor/bin/vndservicemanager /dev/vndbinder
    class core
    onrestart class_restart main
```

```text
# system/hwservicemanager/hwservicemanager.rc 行 1-12（实测）
service hwservicemanager /system/bin/hwservicemanager
    class animation
    critical
    onrestart class_restart --only-enabled hal
```

**描述**：三者都是 `critical`，退出会触发对应 class 重启。`servicemanager` 管 `/dev/binder`，`vndservicemanager` 管 `/dev/vndbinder`，`hwservicemanager` 管 `/dev/hwbinder`。HAL 服务注册在 hwservicemanager，App 通过 `hwbinder` 或 framework 转发访问。

### 2.4 知识点四：HIDL/AIDL 服务注册

```cpp
// system/hwservicemanager/service.cpp 行 141-168（实测，节选）
int main() {
    sp<ServiceManager> manager = new ServiceManager();
    if (!manager->add(serviceName, manager).withDefault(false)) { ... }
    sp<IBinder> binder = toBinder<IServiceManager>(manager);
    IPCThreadState::self()->setTheContextObject(service);
    ProcessState::self()->becomeContextManager();
    property_set("hwservicemanager.ready", "true");
}
```

```cpp
// frameworks/native/libs/binder/ndk/service_manager.cpp 行 34 / 43（实测）
binder_exception_t AServiceManager_addService(AIBinder* binder, const char* instance) { ... }
AIBinder* AServiceManager_checkService(const char* instance) { ... }
```

**描述**：HIDL 服务通过 `hwservicemanager` 注册，注册成功后设置 `hwservicemanager.ready=true`；AIDL/NDK 服务通过 `AServiceManager_addService` 注册到 `servicemanager`。名字格式不同：HIDL 是 `package@version::interface/instance`，AIDL 是 `package.interface/instance`。

**排障**：`lshal` 看 HIDL，`service list` 看 AIDL/native；两边都没有，说明服务没注册或 manager 没起来。

### 2.5 知识点五：lazy service

```cpp
// frameworks/native/libs/binder/LazyServiceRegistrar.cpp 行 318-348（实测，节选）
LazyServiceRegistrar::LazyServiceRegistrar() { ... }
LazyServiceRegistrar& LazyServiceRegistrar::getInstance() { ... }
status_t LazyServiceRegistrar::registerService(const sp<IBinder>& service,
        const std::string& name, ...) { ... }
bool LazyServiceRegistrar::tryUnregister() { ... }
```

**描述**：lazy service 不是「不注册」，而是注册一个可被回收的代理；当没有客户端时，ServiceManager 可以通知服务退出，下次 `getService` 再拉起。它降低常驻 HAL 的内存占用。

**注意**：lazy 服务的 `getService` 可能触发启动，首次调用延迟更高；排障时不要把它当「服务不存在」。

### 2.6 知识点六：访问控制

```cpp
// frameworks/native/cmds/servicemanager/Access.cpp 行 100-117（实测）
Access::CallingContext Access::getCallingContext() { ... }
bool Access::canFind(const CallingContext& ctx, const std::string& name) { ... }
bool Access::canAdd(const CallingContext& ctx, const std::string& name) { ... }
```

**描述**：servicemanager 在 `addService/getService` 时取调用方 UID/PID/SELinux context，按 `Access` 规则判断能否注册/查找。普通 App 默认不能注册系统服务名，也不能查找部分系统服务。

**排障**：`getService` 返回 null 不一定是服务没起，可能是权限拒绝；看 `logcat` 的 `servicemanager` 日志与 `avc denied`。

### 2.7 知识点七：默认 ServiceManager 与 shim

```cpp
// frameworks/native/libs/binder/IServiceManager.cpp 行 69 / 140-152（实测）
class ServiceManagerShim : public IServiceManager { ... }
sp<IServiceManager> defaultServiceManager() {
    ...
    gDefaultServiceManager = sp<ServiceManagerShim>::make(sm);
    ...
}
```

**描述**：`defaultServiceManager()` 返回进程内单例的 `IServiceManager`，内部用 `ServiceManagerShim` 适配 AIDL 接口。所有 `defaultServiceManager()->getService()` 最终都走到 servicemanager 的 binder 调用。

### 2.8 知识点八：调试命令

```bash
adb shell service list                 # 所有 AIDL/native 服务
adb shell service list | grep camera   # 按名字过滤
adb shell lshal                        # HIDL 服务与版本
adb shell dumpsys -l                   # 可 dump 的服务
adb shell getprop hwservicemanager.ready
```

**描述**：`service list` 来自 `listServices`；`lshal` 来自 hwservicemanager；`dumpsys -l` 是可 dump 的服务清单。三者的口径不同，排障时要一起看。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant I as init
    participant SM as servicemanager
    participant S as 服务进程
    participant C as 客户端
    I->>SM: 启动 servicemanager
    SM->>SM: becomeContextManager
    S->>SM: addService 名称与 Binder
    SM-->>S: 注册结果
    C->>SM: getService 名称
    SM-->>C: Binder 代理
    C->>S: 业务调用
    S-->>SM: 进程死亡 驱动通知
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. ServiceManager 的作用是什么？
**常考厂商**：字节 / 小米
**考点**：Binder 服务发现
**答案**：
- 维护「服务名 → Binder 句柄」映射；`addService`（`ServiceManager.cpp:295`）、`getService`（`:232`）、`listServices`（`:349`）。
- 自己是 `"manager"` 服务，`main.cpp:129` 注册。
- **加分项**：它不是业务服务，不处理相机/Activity 逻辑。

### Q2. servicemanager 怎么成为 context manager？
**常考厂商**：腾讯 / 阿里
**考点**：binder 驱动
**答案**：
- `ProcessState::initWithDriver("/dev/binder")`（`main.cpp:124`）。
- `ps->becomeContextManager()`（`:134`）把 0 号节点交给它。
- **加分项**：之后所有 `getService` 都由它解析。

### Q3. servicemanager、vndservicemanager、hwservicemanager 有什么区别？
**常考厂商**：华为 / 车厂
**考点**：三套 manager
**答案**：
- servicemanager → `/dev/binder`，system/App 服务。
- vndservicemanager → `/dev/vndbinder`，vendor 服务。
- hwservicemanager → `/dev/hwbinder`，HIDL HAL。
- **加分项**：三者都是 critical，退出会 class_restart 对应 class。

### Q4. addService 重复注册会怎样？
**常考厂商**：OPPO / vivo
**考点**：名字空间
**答案**：
- 同一 manager 内名字唯一，重复会失败；服务要先 `getService` 检查或换名字。
- **加分项**：HIDL 名字带版本与 instance，AIDL 名字是 `package.interface/instance`。

### Q5. getService 返回 null 有哪些原因？
**常考厂商**：小米 / 美团
**考点**：排障
**答案**：
- 服务没注册、服务已死亡、manager 没起来、权限拒绝（Access）。
- 看 `service list`/`lshal`、`logcat` servicemanager、`avc denied`。
- **加分项**：lazy service 的第一次 getService 可能会触发启动，延迟高但不是 null。

### Q6. HIDL 和 AIDL 服务注册路径有什么不同？
**常考厂商**：华为 / 比亚迪
**考点**：HIDL/AIDL
**答案**：
- HIDL 走 `hwservicemanager`（`service.cpp:141`），注册后设 `hwservicemanager.ready=true`。
- AIDL/NDK 走 `AServiceManager_addService`（`ndk/service_manager.cpp:34`）。
- **加分项**：App 通常不直接访问 HAL，由 framework 转发。

### Q7. lazy service 是什么？
**常考厂商**：字节 / 车厂
**考点**：HAL 资源优化
**答案**：
- `LazyServiceRegistrar`（`LazyServiceRegistrar.cpp:318/327`）注册可回收服务，无客户端时可退出，下次查找再拉起。
- **加分项**：首次调用有启动延迟，排障时别误判为「服务不存在」。

### Q8. 服务进程死了，ServiceManager 怎么知道？
**常考厂商**：腾讯 / OPPO
**考点**：binder 死亡通知
**答案**：
- binder 驱动在进程死亡时清理节点，manager 收到死亡通知并移除映射。
- 客户端持有的代理会收到 `DEAD_OBJECT`。
- **加分项**：客户端要注册 `DeathRecipient` 做重连。

### Q9. 为什么 servicemanager 是单线程？
**常考厂商**：阿里 / 美团
**考点**：并发
**答案**：
- `setThreadPoolMaxThreadCount(0)`（`main.cpp:125`），looper 单线程串行处理。
- 名字表操作简单，单线程避免锁竞争；请求量不大。
- **加分项**：真正的并发在客户端与服务端，不在名字查找。

### Q10. 怎么排查「服务明明起了却 getService 不到」？
**常考厂商**：车厂 / Tier1
**考点**：现场排障
**答案**：
- 先确认注册在哪个 manager：`service list` 还是 `lshal`。
- 看服务日志是否 `addService` 成功；看 `Access`/`avc` 是否拒绝。
- 看客户端是否打开正确 binder 驱动。
- **加分项**：lazy 服务要等首次查找触发启动。

---

## 5. 新手阅读指引

#### 第 1 步：读 servicemanager 启动
- **读什么**：`main.cpp:113-142`。
- **为什么读**：理解 context manager。
- **答案要点**：initWithDriver、addService("manager")、becomeContextManager。
- **自测问题**：为什么要先注册自己？

#### 第 2 步：读三个方法
- **读什么**：`ServiceManager.cpp:232/295/349`。
- **为什么读**：名字表的核心 API。
- **答案要点**：add/get/list 的语义与失败条件。
- **自测问题**：重复 addService 会怎样？

#### 第 3 步：读三套 manager
- **读什么**：`servicemanager.rc`、`vndservicemanager.rc`、`hwservicemanager/service.cpp:141`。
- **为什么读**：区分 system/vendor/HAL 域。
- **答案要点**：驱动不同、class 不同、重启策略不同。
- **自测问题**：HAL 服务注册在哪个 manager？

#### 第 4 步：动手验证
```bash
adb shell service list | head
adb shell service list | grep activity
adb shell lshal | head
adb shell getprop hwservicemanager.ready
adb logcat -s servicemanager hwservicemanager
```

---

## 6. 边界说明

**深入分析**：
- servicemanager 启动、名字表、三套 manager、HIDL/AIDL 注册、lazy service、访问控制。

**简要说明**：
- binder 驱动内部（红黑树、节点引用计数）只讲作用，不展开内核实现。
- 厂商私有 manager/服务只给定位方法。

**明确不做**：
- 不把 ServiceManager 当成业务服务。
- 不声称某个服务一定注册在某个 manager，必须看驱动与 rc。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["ServiceManager"]
    SELF --> BINDER["binder 驱动"]
    SELF --> INIT["init 与 rc"]
    SELF --> SVC["系统服务与 HAL"]
    SELF --> APP["App 与 system_server"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| binder 驱动 | 节点、context manager | `/dev/binder`、`ProcessState` | 跨进程通信 |
| init | 启动 manager | `servicemanager.rc` | 进程生命周期 |
| 系统服务/HAL | addService | `ServiceManager.cpp:295` | 服务注册 |
| App/system_server | getService | `ServiceManager.cpp:232` | 服务查找 |

**逐模块业务说明**：
- **binder 驱动**：提供节点与死亡通知；manager 只是 0 号节点的持有者。
- **init**：决定 manager 何时起、崩了怎么重启。
- **服务方**：注册名字与句柄，不关心客户端。
- **客户端**：按名字查找，拿到代理后直接调用。

---

## 8. 教学专家补充

### 8.1 易错点

1. **以为 ServiceManager 是 system_server 的一部分**：它是独立进程。
2. **以为所有服务都在一个 manager**：system/vendor/HAL 三套。
3. **把 `getService` 返回 null 当成服务没起**：可能是权限或 lazy。
4. **忽略 `hwservicemanager.ready`**：HAL 起不来先看这个属性。
5. **用 `service list` 查 HAL**：HAL 在 `lshal`，不在 `service list`。

### 8.2 调试入口

```bash
adb shell service list
adb shell lshal
adb shell getprop hwservicemanager.ready
adb logcat -b all | grep -E "servicemanager|hwservicemanager|avc"
adb shell dumpsys -l
```

### 8.3 版本差异

- Android 8+ 引入 hwbinder/hwservicemanager；Android 11+ AIDL HAL 增多，部分 HAL 走 servicemanager。
- lazy service 的默认策略随版本/产品变化。
- `service list` 的输出格式与过滤参数可能不同。

### 8.4 面试陷阱

- **陷阱**：「ServiceManager 执行业务」——它只做名字解析。
- **陷阱**：「HAL 服务在 service list 里」——HIDL 在 lshal。
- **高分思路**：先讲三套 manager，再讲 add/get/list，最后讲 lazy 与死亡通知。

### 8.5 与其他专题的衔接

- 启动链见 `boot/01_overview`。
- init 启动服务见 `boot/02_init`。
- HAL 注册与 Camera/PKMS 的 Binder 服务见各自专题。

### 8.6 一站式排障表

| 现象 | 先查 | 常见根因 | 处理 |
|---|---|---|---|
| `service list` 为空 | `getprop init.svc.servicemanager` | manager 没起来/崩溃 | 看 init 日志与 `dmesg` |
| `getService` 返回 null | `service list`/`lshal` | 服务没注册/已死亡/权限拒绝 | 看服务日志与 `avc denied` |
| HAL 服务看不到 | `lshal`、`hwservicemanager.ready` | hwservicemanager 没起/注册失败 | 查 `hwservicemanager` 日志 |
| 重复注册失败 | `service list` 同名 | 名字冲突/服务重启残留 | 换名字或先清理旧服务 |
| 客户端 `DEAD_OBJECT` | 服务进程是否存活 | 服务崩溃/被杀 | 加 `DeathRecipient` 重连 |
| lazy 服务首次调用慢 | `LazyServiceRegistrar` 日志 | 首次查找触发启动 | 预热或改常驻 |
| vendor 服务 App 找不到 | 驱动是否是 `/dev/vndbinder` | 跨域不可见 | 通过 framework 转发 |
| 服务注册成功但调用失败 | 接口版本/权限 | 版本不匹配/UID 校验 | 查 `lshal` 版本与 Access |

### 8.7 关键锚点速查

| 锚点 | 文件 | 行号 |
|---|---|---|
| `main` | `frameworks/native/cmds/servicemanager/main.cpp` | 113 |
| `becomeContextManager` | 同上 | 134 |
| `getService` | `.../ServiceManager.cpp` | 232 |
| `addService` | 同上 | 295 |
| `listServices` | 同上 | 349 |
| `hwservicemanager main` | `system/hwservicemanager/service.cpp` | 141 |
| `AServiceManager_addService` | `frameworks/native/libs/binder/ndk/service_manager.cpp` | 34 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../12_debugging/Boot调试手册.md)。
