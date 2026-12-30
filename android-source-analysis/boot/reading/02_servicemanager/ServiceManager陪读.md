# ServiceManager 与 Binder 服务注册 · 源码陪读

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`boot/03_servicemanager/ServiceManager与Binder服务注册.md`](../../03_servicemanager/ServiceManager与Binder服务注册.md)
> **前置知识**：知道 Binder 是 Android 的跨进程通信机制；知道 `servicemanager` 是 Binder 的「电话总机」；了解 `addService` / `getService` 这两个动作。不需要先读 Binder 驱动。
> **预计时长**：1.5-2 小时（Stage 1 约 20 分钟，Stage 2-4 各 25 分钟，Stage 5 约 20 分钟）。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）。行号均为基线源码实测。

**关键行号速查表**：

| 时间点 | 调用方 / 实现方 | 核实行号 |
|---|---|---|
| 服务进程入口 | `frameworks/native/cmds/servicemanager/main.cpp` `main` | 113 |
| 打开 binder 驱动 | 同上 `ProcessState::initWithDriver` | 124 |
| 自注册 manager | 同上 `addService("manager")` | 129 |
| 成为 context manager | 同上 `becomeContextManager` | 134 |
| 事件循环 | 同上 `looper->pollAll` | 141-142 |
| 查询服务 | `.../servicemanager/ServiceManager.cpp` `getService` | 232 |
| 注册服务 | 同上 `addService` | 295 |
| 列出服务 | 同上 `listServices` | 349 |
| Java 查询 | `frameworks/base/core/java/android/os/ServiceManager.java` `getService` | 141 |
| Java 注册 | 同上 `addService` | 179 / 194 |
| Java 列表 | 同上 `listServices` | 318 |
| native 默认句柄 | `frameworks/native/libs/binder/IServiceManager.cpp` `defaultServiceManager` | 140 |

---

**全景时序图**：

```mermaid
sequenceDiagram
    participant SM as servicemanager
    participant DRV as Binder 驱动
    participant CLI as 客户端进程
    participant JS as Java ServiceManager
    participant SYS as SystemServer
    participant AMS as ActivityManagerService

    SM->>DRV: main 行113 调 initWithDriver 行124
    SM->>SM: addService manager 自注册 行129
    SM->>DRV: becomeContextManager 行134 认领 handle 0
    SM->>SM: looper pollAll 行141 阻塞等请求
    CLI->>SM: 向 handle 0 查询服务名
    SM->>DRV: 查表后返回 binder handle
    DRV-->>CLI: 转成代理 sp IBinder
    SYS->>SM: SystemServer 行1571 注册 package
    SM->>SM: ServiceManager addService 行295 校验重名与权限
    AMS->>SM: ActivityManagerService 行1887 注册 activity
    SM-->>AMS: 名字可查但业务未必就绪
    JS->>SM: Java getService 行141 经 IServiceManager
    SM-->>JS: 返回 sp IBinder 或 null
    CLI->>SM: service list 触发 listServices 行349
    SM-->>CLI: 返回服务名列表
    CLI->>DRV: 拿到代理后直接 transact 不经过 servicemanager
```

**看图要点**：servicemanager 只维护名字到 handle 的映射并处理注册查询；真正的跨进程业务调用由客户端经 Binder 驱动直达服务端。

## Stage 1：为什么需要 ServiceManager

**打开**：`frameworks/native/cmds/servicemanager/main.cpp` 行 **113-142**。

**先看什么（带着问题）**：Binder 驱动只知道「谁发给谁」，为什么还需要一个用户态进程？`becomeContextManager` 到底改了什么？

**答案要点（读完核对）**：
1. Binder 驱动用 `handle 0` 表示「context manager」，但驱动不知道哪个进程是它；`servicemanager` 通过 `becomeContextManager()`（`main.cpp:134`）把自己注册成 handle 0 的持有者。
2. 其他进程要拿服务，先向 handle 0 查名字；`servicemanager` 维护「服务名 → binder handle」的映射。
3. `main` 先 `ProcessState::initWithDriver("/dev/binder")`（124），再创建 `ServiceManager` 并自注册 `"manager"`（129），最后 `looper->pollAll(-1)`（141）阻塞等请求。
4. 所以 `servicemanager` 不是「服务本身」，而是「服务目录」；它挂了，所有按名字查服务的进程都会失败。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant M as main.cpp
    participant PS as ProcessState
    participant SM as ServiceManager
    participant L as Looper
    participant CLI as 其他进程

    M->>PS: 行113 main 调 initWithDriver 行124
    PS-->>M: 打开 dev binder 完成进程级初始化
    M->>SM: 创建 servicemanager 实例
    SM->>SM: addService manager 行129
    M->>SM: becomeContextManager 行134
    SM-->>CLI: 成为 handle 0 的持有者
    M->>L: pollAll 行141 阻塞等待请求
    CLI->>SM: 向 handle 0 按名字查服务
    SM-->>CLI: 返回服务名到 handle 的映射结果
```

**看图要点**：servicemanager 启动时先打开驱动、自注册 manager、becomeContextManager 认领 handle 0，再进入 pollAll 循环对外提供名字目录服务。

**自测问题**：`servicemanager` 自己为什么也注册成 `"manager"`？如果它不注册，客户端还能拿到它吗？

---

## Stage 2：addService / getService 的映射与权限

**打开**：`frameworks/native/cmds/servicemanager/ServiceManager.cpp` 行 **232-380**。

**先看什么（带着问题）**：`addService` 为什么有 `allowIsolated` 参数？同名服务重复注册会怎样？`getService` 返回的是「服务对象」还是「句柄」？

**答案要点（读完核对）**：
1. `addService`（295）把 `name → sp<IBinder>` 存进内部 map；同名重复注册默认失败，除非调用方有替换权限（`Access` 控制）。
2. `allowIsolated` 决定 isolated 进程能否查到该服务；系统服务通常 `false`，避免被隔离进程滥用。
3. `getService`（232）按名字查 map，返回 `sp<IBinder>`；跨进程时 Binder 驱动把它转成 handle，客户端拿到的是代理。
4. `listServices`（349）按 dump priority 返回服务名列表；`service list` 命令走的就是它。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant C as 调用方
    participant SM as ServiceManager
    participant MAP as 内部 map
    participant DRV as Binder 驱动

    C->>SM: addService 行295 传 name 与 sp IBinder
    SM->>MAP: 查同名是否已存在
    alt 同名且无替换权限
        SM-->>C: 重复注册失败
    else 允许注册
        SM->>MAP: 写入 name 到 sp IBinder
        SM->>SM: 记录 allowIsolated 可见性
        SM-->>C: 注册成功
    end
    C->>SM: getService 行232 按名字查询
    SM->>MAP: 查找名字
    alt 找到服务
        MAP-->>C: 返回 sp IBinder 跨进程为 handle 代理
    else 找不到
        SM-->>C: 返回 null
    end
    C->>SM: listServices 行349
    SM-->>C: 按 dump priority 返回服务名列表
```

**看图要点**：addService 受重名与 Access 权限控制，getService 返回的是 sp IBinder 代理，listServices 走 dump priority 排序。

**自测问题**：为什么 `getService` 返回 `sp<IBinder>` 而不是直接返回服务实现？跨进程时这个 `sp` 指向什么？

---

## Stage 3：Java 侧怎么注册/查询

**打开**：`frameworks/base/core/java/android/os/ServiceManager.java` 行 **123-220、318**；`frameworks/native/libs/binder/IServiceManager.cpp` 行 **140**。

**先看什么（带着问题）**：Java 的 `ServiceManager.addService` 最终走到哪？`sServiceManager` 为什么要缓存？`getService` 失败返回什么？

**答案要点（读完核对）**：
1. `getService`（141）先拿 `sServiceManager`（123-130），再调 `IServiceManager.getService`；`sServiceManager` 是进程内单例，避免每次都跨进程拿总机句柄。
2. `addService`（179/194/210）有三个重载，最终都调到 `IServiceManager.addService`；系统服务常用 `allowIsolated=false`。
3. native 侧 `defaultServiceManager()`（`IServiceManager.cpp:140`）做同样的事：拿 handle 0 的代理并缓存。
4. `getService` 查不到返回 `null`；`getServiceOrThrow`（161）才抛 `ServiceNotFoundException`。系统代码里大量 `checkService` 是「查不到不报错」的变体。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant APP as Java 调用方
    participant JSM as android.os.ServiceManager
    participant ISM as IServiceManager
    participant NP as native defaultServiceManager
    participant SM as servicemanager

    APP->>JSM: getService 行141
    JSM->>JSM: 取进程内单例 sServiceManager 行123 到 130
    alt 首次调用
        JSM->>SM: 获取 handle 0 总机代理并缓存
    end
    JSM->>ISM: 调 getService
    ISM->>SM: 跨进程查询服务名
    SM-->>JSM: 返回代理 IBinder
    alt 查不到
        JSM-->>APP: 返回 null 而不是抛异常
    else getServiceOrThrow 行161
        JSM-->>APP: 抛出 ServiceNotFoundException
    end
    APP->>JSM: addService 行179 行194
    JSM->>ISM: 最终都走 IServiceManager addService
    NP->>ISM: native defaultServiceManager 行140 同样缓存
```

**看图要点**：Java 侧通过 sServiceManager 进程级缓存复用总机代理，查不到返回 null；native 侧 defaultServiceManager 做同样的 handle 0 代理缓存。

**自测问题**：为什么 `SystemServer` 里注册服务用 `ServiceManager.addService("activity", this)`，而不是直接 `new` 一个给 App？

---

## Stage 4：服务注册的时机——谁先谁后

**打开**：`frameworks/base/services/java/com/android/server/SystemServer.java` 行 **1571-1576**（PKMS 注册）、`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 **1887**（AMS 注册）。

**先看什么（带着问题）**：为什么 PKMS/AMS 要在 `SystemServer` 的 early 阶段注册？服务注册与 `systemReady` 是什么关系？

**答案要点（读完核对）**：
1. PKMS 在 `main` 返回前就 `ServiceManager.addService("package", iPackageManager)`（`SystemServer` 附近；PKMS 自己的 `addService` 在 `PackageManagerService.java:1572`）。
2. AMS 在 `start()` 里 `ServiceManager.addService("activity", this)`（`ActivityManagerService.java:1887`），此时 AMS 还没 `systemReady`。
3. 注册只代表「名字可查」，不代表「服务可用」；客户端拿到代理后调用，可能遇到 `IllegalStateException`/`RemoteException`，要等对应 `PHASE_*`。
4. 所以排障时「`service list` 能看到服务」不等于「服务已就绪」，还要看 `dumpsys`/启动阶段。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant PKMS as PackageManagerService
    participant AMS as ActivityManagerService
    participant SM as ServiceManager
    participant APP as App 客户端

    SS->>PKMS: 在 main 返回前调 PKMS main
    PKMS->>SM: addService package 行1572
    SS->>AMS: Lifecycle.startService 传 atm
    AMS->>SM: addService activity 行1887
    Note over AMS: 此时 AMS 还没 systemReady
    APP->>SM: getService activity 拿到代理
    APP->>AMS: 调用接口
    alt 业务尚未就绪
        AMS-->>APP: 抛出 IllegalStateException 或 RemoteException
    else 等对应 PHASE 完成
        AMS-->>APP: 正常返回
    end
    APP->>SM: service list 能看到名字
    Note over APP: 名字可查不等于服务已就绪
```

**看图要点**：PKMS/AMS 在 early 阶段先注册名字，注册只代表名字可查，业务可用要等对应 PHASE_* 与 systemReady。

**自测问题**：如果 AMS 注册了但还没 `systemReady`，App 调 `getRunningAppProcesses` 会发生什么？

---

## Stage 5：调试与排障入口

**打开**：无需源码，直接在设备上验证；对应实现见 `ServiceManager.cpp:349` 与 `ServiceManager.java:318`。

**先看什么（带着问题）**：`service list` 看的是什么？`dumpsys -l` 与 `service list` 有什么区别？HIDL/AIDL 服务为什么不在 `service list` 里？

**答案要点（读完核对）**：
1. `adb shell service list` 调 `listServices`，列出的是 **Binder 名字服务**里的服务；`dumpsys -l` 列出的是实现了 `Dumpable` 的服务。
2. HIDL 服务走 `hwservicemanager`，AIDL 服务可走 `servicemanager` 或 `hwservicemanager`（看 manifest/transport）；`lshal` 查 HIDL/AIDL HAL，`service list` 查 binder 服务。
3. `servicemanager` 自己的日志 tag 是 `servicemanager`；服务注册失败通常看 `ServiceManager: addService ... failed` 或 `SELinux avc`。
4. 常见问题：服务名拼错、SELinux 拒绝 `add`、服务进程没起来、注册早于 `servicemanager` 就绪。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant DEV as 开发者
    participant ADB as adb shell
    participant SM as servicemanager
    participant HS as hwservicemanager
    participant LOG as logcat

    DEV->>ADB: service list
    ADB->>SM: listServices 行349
    SM-->>ADB: 返回 Binder 名字服务列表
    DEV->>ADB: dumpsys -l
    ADB-->>DEV: 列出实现 Dumpable 的服务
    DEV->>ADB: lshal
    ADB->>HS: 查询 HIDL 与 AIDL HAL
    HS-->>ADB: 返回 HAL 列表
    ADB-->>DEV: 对比 lshal 与 service list 差异
    DEV->>LOG: logcat -s servicemanager
    LOG-->>DEV: 查 addService failed 与 avc 日志
    Note over DEV: 排查方向 服务名拼错 SELinux 拒绝 进程未起 早于 servicemanager 就绪
```

**看图要点**：service list 查 Binder 名字服务、dumpsys -l 查 Dumpable 服务、lshal 查 HIDL/AIDL HAL，三张表要分开看。

**自测问题**：`lshal` 能看到 `android.hardware.camera.provider`，为什么 `service list` 里可能看不到？

---

## 常见误读对照

| 常见说法 | 本基线事实 | 证据 |
|---|---|---|
| ServiceManager 就是 Binder 驱动 | 它是用户态目录服务，handle 0 的持有者 | `main.cpp:134` |
| addService 后服务立刻可用 | 只代表名字可查，业务可用要等 systemReady/phase | AMS `1887`、PKMS `1572` |
| getService 返回服务实现 | 返回 `sp<IBinder>` 代理，跨进程是 handle | `ServiceManager.cpp:232` |
| 所有服务都在 service list 里 | HIDL/AIDL HAL 可能只在 `lshal`/hwservicemanager | `lshal` vs `service list` |
| allowIsolated 没有影响 | 它决定 isolated 进程能否查到该服务 | `ServiceManager.cpp:295` |

## 读码练习

1. 找两个系统服务，分别用 `allowIsolated=true/false` 注册，说明理由。
2. 用 `adb shell service list` 找一个服务，再用 `dumpsys -l` 确认它是否可 dump。
3. 解释为什么 `getService` 失败返回 null 而不是抛异常。
4. 用 `lshal` 找一个 HAL，说明它为什么不在 `service list`。

## 延伸阅读

- `frameworks/native/cmds/servicemanager/Access.cpp`：服务可见性/权限控制。
- `frameworks/native/libs/binder/IServiceManager.cpp`：客户端代理与 `defaultServiceManager`。
- `frameworks/base/core/java/android/os/ServiceManager.java`：Java 侧封装。
- `frameworks/native/cmds/servicemanager/servicemanager.rc`：服务启动参数与 SELinux 域。
- `boot/03_servicemanager` 专题：注册时机与排障表。

## 卡点清单

1. **ServiceManager 不是 Binder 驱动**：它是用户态目录服务，handle 0 的持有者。
2. **注册 ≠ 就绪**：`addService` 只让名字可查，业务可用要等 `systemReady`/`PHASE_*`。
3. **HIDL/AIDL 与 binder 名字服务不是同一张表**：`lshal` 与 `service list` 要分开看。
4. **`allowIsolated` 影响可见性**：不是所有进程都能查到所有服务。
5. **Java 的 `sServiceManager` 是进程级缓存**：多进程 App 各自有一份，不是全局单例。

## 通关标准

- 能画出 `servicemanager main → becomeContextManager → addService/getService → looper` 的主链。
- 能解释 `handle 0`、`allowIsolated`、`getService` 返回代理三件事。
- 能区分 `service list`、`lshal`、`dumpsys -l` 三张表。
- 能回答本文 5 个自测问题。

## 回到专题

回看 [`boot/03_servicemanager/ServiceManager与Binder服务注册.md`](../../03_servicemanager/ServiceManager与Binder服务注册.md) 的「2. 核心代码剖析」；再读 [`boot/05_systemserver/SystemServer启动与阶段.md`](../../05_systemserver/SystemServer启动与阶段.md) 看 SystemServer 如何批量注册服务。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
