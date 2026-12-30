# Binder 机制与跨进程通信（功能 09）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；用户态路径相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/native/libs/binder/ProcessState.cpp`、`IPCThreadState.cpp`、`BpBinder.cpp`、`Binder.cpp`、`Parcel.cpp`、`IServiceManager.cpp`、`frameworks/native/cmds/servicemanager/main.cpp`、`ServiceManager.cpp`、`frameworks/base/core/java/android/os/ServiceManager.java`、`IBinder.java`、`BinderProxy.java`、`system/hwservicemanager/service.cpp`。
> 一句话摘要：Binder 不是「一个函数调用」，而是**内核驱动 + 用户态库 + servicemanager 名字服务 + AIDL/HIDL 契约**四层组成的跨进程对象系统；一次 transact 的本质是「把对象引用和参数打包成 Parcel，经 `/dev/binder` 一次拷贝送到目标进程的线程池，由 BBinder 分派到业务方法」。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Binder 是 Android 的主 IPC 机制。它要解决的不是「两个进程怎么传字节」，而是：

1. **对象寻址**：客户端拿到的是 `IBinder` 代理，不是裸 socket；代理里存的是「句柄（handle）」。
2. **名字服务**：服务端把 `IBinder` 注册到 `servicemanager`，客户端按字符串名字取回代理。
3. **权限与身份**：内核在每次 transaction 时带上调用方 UID/PID，服务端可以据此鉴权。
4. **生命周期**：`linkToDeath` 让客户端感知服务端进程死亡。
5. **线程模型**：服务端用 Binder 线程池并发处理请求，客户端同步等待或 oneway 异步发送。

本基线至少有三套 Binder 域：

| 域 | 设备节点 | 名字服务 | 典型用途 |
|---|---|---|---|
| 系统 Binder | `/dev/binder` | `servicemanager` | framework 系统服务（AMS/WMS/PKMS…） |
| Vendor Binder | `/dev/vndbinder` | `vndservicemanager` | vendor 进程间 |
| HIDL Binder | `/dev/hwbinder` | `hwservicemanager` | HIDL HAL（`android.hardware.*@x.y`） |

### 1.2 为什么（Why）——6 个设计要点

1. **一次拷贝**：`Parcel` 在内核里只做一次数据拷贝（发送方用户态 → 内核缓冲区 → 接收方 mmap 区），比 socket/pipe 的多次拷贝省 CPU；`ProcessState` 在初始化时 `mmap` 一块 `BINDER_VM_SIZE`（`ProcessState.cpp:47`，约 1MB 减两页），后续 transaction 复用这块映射。
2. **对象化寻址**：`BpBinder` 只持有 `int32_t handle`（`BpBinder.cpp:275` 的 `transact`），内核用 handle 找到目标进程的 `binder_node`；客户端不需要知道服务端 PID/端口。
3. **名字与实现解耦**：服务端 `addService("activity", binder)`，客户端 `getService("activity")`；服务重启后重新注册，客户端重新获取即可。名字服务本身也是 Binder 服务（`servicemanager` 把自己注册为 `"manager"`，`main.cpp:129`）。
4. **身份随包携带**：内核在 `binder_transaction` 里填 `sender_euid`/`sender_pid`，服务端用 `IPCThreadState::getCallingUid()` 鉴权；这是 Android 权限模型的底座。
5. **死亡通知**：`BpBinder::linkToDeath`（`:326`）把 `DeathRecipient` 登记到内核；服务端进程死亡时内核发 `BR_DEAD_BINDER`，客户端 `sendObituary`（`:400`）回调。
6. **线程池隔离**：服务端默认最多 15 个 Binder 线程（`ProcessState.cpp:48` 的 `DEFAULT_MAX_BINDER_THREADS`），慢请求不会无限占用调用方线程；oneway 调用直接入队，不阻塞客户端。

### 1.3 怎么做（How）

一句话：**客户端拿 `IBinder` 代理 → `Parcel` 写接口 token/参数 → `IPCThreadState::transact` 发 `BC_TRANSACTION` → 内核按 handle 找到目标进程 → 目标 Binder 线程读 `BR_TRANSACTION` → `BBinder::onTransact` 按 code 分派 → 结果写回 reply Parcel**。服务注册则是 `servicemanager` 维护「名字 → handle」表，`addService/getService` 都是对这个表的 Binder 调用。

### 1.4 四层结构总图

```mermaid
graph TD
    APP["客户端进程 IBinder 代理"]
    LIB["libbinder ProcessState 与 IPCThreadState"]
    DRV["内核 binder 驱动"]
    SM["servicemanager 名字服务"]
    SRV["服务端进程 BBinder"]
    APP -->|transact Parcel| LIB
    LIB -->|ioctl BC_TRANSACTION| DRV
    DRV -->|BR_TRANSACTION| SRV
    SRV -->|reply Parcel| DRV
    DRV -->|BR_REPLY| LIB
    LIB --> APP
    APP -->|getService 名字| SM
    SRV -->|addService 名字| SM
```

**评述**：图中 `servicemanager` 只在「拿代理」时参与；真正调用业务方法时，客户端与服务端直接通过内核驱动通信，不经过 servicemanager。这是初学者最容易误解的一点。

### 1.5 本基线差异与边界

| 项 | 说明 |
|---|---|
| 内核源码 | 本基线源码树未包含 `drivers/android/binder.c`；本文只写机制（ioctl、BC_/BR_ 命令、mmap、红黑树、death notification），不编内核行号 |
| 三套域 | `/dev/binder`、`/dev/vndbinder`、`/dev/hwbinder` 并存；AIDL 默认走 `/dev/binder`，HIDL 走 `/dev/hwbinder` |
| AIDL 与 HIDL | Android 13 新接口优先 AIDL；HIDL 仍用于既有 HAL。两者都建立在 Binder 之上，但稳定性/版本机制不同 |
| `service list` | 列出的是 `servicemanager` 里的系统 Binder 服务；HIDL 服务要用 `lshal` 看 |

---

## 2. 核心代码剖析

### 2.1 知识点一：ProcessState 初始化与 mmap

```cpp
// frameworks/native/libs/binder/ProcessState.cpp 行 47-48、84、503 实测
#define BINDER_VM_SIZE ((1 * 1024 * 1024) - sysconf(_SC_PAGE_SIZE) * 2) // 行 47
#define DEFAULT_MAX_BINDER_THREADS 15                                   // 行 48

sp<ProcessState> ProcessState::initWithDriver(const char* driver) {      // 行 84
    // ...
    mVMStart = mmap(nullptr, BINDER_VM_SIZE, PROT_READ,
            MAP_PRIVATE | MAP_NORESERVE, mDriverFD, 0);                 // 行 503
    // ...
}
```

**这段在做什么**：每个使用 Binder 的进程在第一次调用 `ProcessState::self()` 时打开驱动、`mmap` 一块接收缓冲区。之后内核把发给本进程的 transaction 数据写进这块映射，接收方不需要再 `read()` 拷贝。

**为什么是 1MB 减两页**：`BINDER_VM_SIZE` 是进程级接收缓冲上限，不是单次事务上限；单次事务还受内核 `binder_transaction` 的 buffer 大小限制（常见约 1MB 的 1/2 或 128KB，随内核配置）。发送大 bitmap 用 Binder 会失败，正确做法是用 `ashmem`/`SharedMemory`/fd 传递。

### 2.2 知识点二：transact 的发送路径

```cpp
// frameworks/native/libs/binder/IPCThreadState.cpp 行 706、997 实测
status_t IPCThreadState::transact(int32_t handle, uint32_t code,
        const Parcel& data, Parcel* reply, uint32_t flags) {             // 行 706
    // ...
    err = talkWithDriver();                                             // 行 997 附近
    // ...
}
```

**这段在做什么**：`transact` 把 `BC_TRANSACTION` 命令和 `Parcel` 数据写进驱动；如果是同步调用，接着 `talkWithDriver` 等 `BR_REPLY`；如果是 `TF_ONE_WAY`，写完就返回。

**前后接谁**：上游是 `BpBinder::transact`（`BpBinder.cpp:275`）或 Java `BinderProxy.transact`（`BinderProxy.java:526`）；下游是内核 `binder_ioctl` 的 `BINDER_WRITE_READ`。

### 2.3 知识点三：BBinder 的分派

```cpp
// frameworks/native/libs/binder/Binder.cpp 行 595 实测
status_t BBinder::onTransact(uint32_t code, const Parcel& data,
        Parcel* reply, uint32_t flags) {                                // 行 595
    switch (code) {
        case INTERFACE_TRANSACTION:
            // 返回接口描述符
        // ...
    }
}
```

**这段在做什么**：服务端 Binder 线程收到 `BR_TRANSACTION` 后，调用目标 `BBinder::onTransact`；AIDL 生成的 `BnXxx::onTransact` 会按 `code` 从 `data` 读参数、调用业务方法、把返回值写进 `reply`。

**为什么用 code 而不是函数指针**：跨进程不能传指针；`code` 是接口内稳定的整数，AIDL 编译器生成常量，保证两端一致。

### 2.4 知识点四：Parcel 是「对象引用 + 参数」的序列化容器

```cpp
// frameworks/native/libs/binder/Parcel.cpp 行 1203、1240、1903 实测
status_t Parcel::writeStrongBinder(const sp<IBinder>& val) { ... }      // 行 1203
status_t Parcel::writeFileDescriptor(int fd, bool takeOwnership) { ... }// 行 1240
status_t Parcel::readStrongBinder(sp<IBinder>* val) const { ... }       // 行 1903
```

**这段在做什么**：`writeStrongBinder` 把 `IBinder` 写成「flat_binder_object」，内核会把它翻译成目标进程的 handle；`writeFileDescriptor` 把 fd 复制到目标进程；`readStrongBinder` 在接收端还原成代理。

**关键结论**：Binder 能传「对象引用」和「fd」，这是它比 socket 更适合做系统服务总线的原因；但传的是引用/fd，不是任意大对象本体。

### 2.5 知识点五：servicemanager 的三个核心方法

```cpp
// frameworks/native/cmds/servicemanager/ServiceManager.cpp 行 232、295、349 实测
Status ServiceManager::getService(const std::string& name, sp<IBinder>* outBinder) { // 行 232
    // 查 mNameToService，返回 handle
}
Status ServiceManager::addService(const std::string& name, const sp<IBinder>& binder,
        bool allowIsolated, int32_t dumpPriority) {                     // 行 295
    // 检查重名、权限，登记名字 → handle
}
Status ServiceManager::listServices(int32_t dumpPriority,
        std::vector<std::string>* outList) {                            // 行 349
    // 列出所有服务名
}
```

**这段在做什么**：`servicemanager` 维护一张全局名字表。`addService` 做重名/权限检查后登记；`getService` 把 handle 返回给客户端；`listServices` 供 `service list`/`dumpsys` 使用。

**启动时的自举**：`main.cpp:113` 起进程，`ProcessState::initWithDriver("/dev/binder")`（`:124`），把自己注册为 `"manager"`（`:129`），再 `becomeContextManager`（`:134`）成为 Binder 上下文管理者，最后 `looper->pollAll`（`:141`）循环。

**权限边界**：`allowIsolated` 决定 isolated 进程能否拿到该服务；`dumpPriority` 决定 `dumpsys` 优先级。名字不是随便起的，SELinux 的 `service_contexts` 会给服务名打标签，`service_manager` 域按标签鉴权。

### 2.6 知识点六：死亡通知

```cpp
// frameworks/native/libs/binder/BpBinder.cpp 行 326、400 实测
status_t BpBinder::linkToDeath(const sp<DeathRecipient>& recipient,
        void* cookie, uint32_t flags) {                                 // 行 326
    // 把 recipient 登记到 mObituaries，并向内核注册
}
void BpBinder::sendObituary() {                                         // 行 400
    // 内核报 BR_DEAD_BINDER 后，逐个回调 recipient->binderDied()
}
```

**这段在做什么**：客户端调用 `linkToDeath` 后，服务端进程死亡时内核通知客户端；`sendObituary` 遍历登记表回调。AMS 监听应用进程死亡、WMS 监听 SurfaceFlinger 死亡都靠这条链。

**易错点**：`linkToDeath` 必须在拿到代理后、使用前注册；服务端已经死亡时注册会立刻收到死亡通知，不能假设「注册成功就代表服务活着」。

### 2.7 知识点七：oneway、线程池与事务上限

- **oneway**：`TF_ONE_WAY` 标志让 `transact` 只写不读，客户端不阻塞；服务端仍然在 Binder 线程里执行。适合日志、通知、状态上报。
- **线程池**：服务端 `ProcessState::startThreadPool`（`ProcessState.cpp:177`）拉起线程池，最多 `DEFAULT_MAX_BINDER_THREADS`（15）个线程；所有线程都忙时新请求排队，客户端同步调用会等待。
- **事务上限**：`BINDER_VM_SIZE` 是进程接收缓冲；单次 transaction 还受内核 buffer 限制。大对象要改用 `SharedMemory`/fd，不能硬塞 Parcel。
- **重入**：同一个 Binder 线程可以同步调用另一个服务；跨服务循环调用可能死锁，设计上要避免「A 持锁调 B，B 回调 A」。

### 2.8 知识点八：AIDL、HIDL 与三套名字服务

| 机制 | 设备 | 名字服务 | 接口描述 | 稳定性 |
|---|---|---|---|---|
| AIDL | `/dev/binder` | `servicemanager` | `.aidl` + 生成的 Stub/Proxy | `@VintfStability` 可跨 system/vendor |
| HIDL | `/dev/hwbinder` | `hwservicemanager` | `.hal` + HIDL 生成 | 版本化 `@1.0/@2.0` |
| Vendor AIDL | `/dev/vndbinder` | `vndservicemanager` | `.aidl` | vendor 内部 |

`hwservicemanager` 的 `main` 在 `system/hwservicemanager/service.cpp:141`，它把自己注册进 hwbinder 名字服务，并把 `hwservicemanager.ready` 属性置 true（`:168`），init 的后续阶段据此判断 HAL 是否就绪。

### 2.9 知识点九：Binder 失败模式速查

| 现象/异常 | 触发条件 | 根因层 | 先看什么 |
|---|---|---|---|
| `TransactionTooLargeException` | 单次 Parcel 超过事务上限 | 用户态 + 内核 | 参数大小、`BINDER_VM_SIZE`、改 fd/SharedMemory |
| `DeadObjectException` / `DEAD_OBJECT` | 服务端进程死亡 | 驱动 + 服务端 | `linkToDeath`、服务端 crash 日志、`service list` |
| `SecurityException` / `PERMISSION_DENIED` | UID/权限/SELinux 拒绝 | 服务端 + SELinux | `Binder.getCallingUid`、`avc: denied` |
| `FAILED_TRANSACTION` | 驱动拒绝（handle 无效/内存不足） | 驱动 | `dmesg`、`/sys/kernel/debug/binder/stats` |
| 调用卡住/超时 | 服务端 Binder 线程池耗尽 | 服务端 | `dumpsys binder`、服务端线程栈、慢业务 |
| oneway 丢失 | 线程池满/进程死亡 | 服务端 | 改同步确认或加序列号 |

**排障顺序**：先确认服务是否注册（`service list`）→ 再确认客户端拿到的是活代理（`linkToDeath`）→ 再看权限/SELinux → 最后看线程池与事务大小。不要一上来就怀疑驱动。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant CLI as 客户端
    participant SM as servicemanager
    participant DRV as binder 驱动
    participant SRV as 服务端
    CLI->>SM: getService activity
    SM-->>CLI: handle 与代理
    CLI->>DRV: BC_TRANSACTION code 与 Parcel
    DRV->>SRV: BR_TRANSACTION
    SRV->>SRV: onTransact 分派业务
    SRV-->>DRV: BC_REPLY 与 Parcel
    DRV-->>CLI: BR_REPLY
```

**评述**：`getService` 只发生在第一次拿代理；后续调用直接走客户端 ↔ 驱动 ↔ 服务端。服务端重启后旧代理会收到死亡通知，客户端必须重新 `getService`。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Binder 为什么比 socket/pipe 快？
**常考厂商**：小米 / OPPO / 字节
**考点**：一次拷贝与 mmap
**答案**：
- Binder 用 `mmap` 把内核缓冲区映射到接收进程（`ProcessState.cpp:503`），数据从发送方用户态拷到内核后，接收方直接读映射，避免 socket 的多次拷贝。
- `Parcel` 是紧凑序列化，减少解析开销。
- **加分项**：快是相对的；大对象传输反而受事务上限限制，应该用 `SharedMemory`/fd。

### Q2. `BINDER_VM_SIZE` 是什么？为什么不是 1MB 整？
**常考厂商**：华为 / 荣耀
**考点**：进程接收缓冲
**答案**：
- `ProcessState.cpp:47` 定义 `((1 * 1024 * 1024) - sysconf(_SC_PAGE_SIZE) * 2)`，预留两页给内核元数据。
- 它是**进程级接收映射大小**，不是单次事务上限；单次事务还受内核 buffer 限制。
- **加分项**：发送大 bitmap 失败时，先看 `FAILED_TRANSACTION`/`TransactionTooLargeException`，再改 fd 传递。

### Q3. `BpBinder` 和 `BBinder` 有什么区别？
**常考厂商**：腾讯 / 阿里
**考点**：代理 vs 本地对象
**答案**：
- `BpBinder` 是客户端代理，持有 `int32_t handle`，`transact`（`BpBinder.cpp:275`）把请求发给内核。
- `BBinder` 是服务端本地对象，`onTransact`（`Binder.cpp:595`）按 code 分派业务。
- AIDL 生成的 `Stub` 继承 `BBinder`，`Proxy` 持有 `IBinder` 并调用 `transact`。

### Q4. servicemanager 在调用链里什么时候参与？
**常考厂商**：字节 / 美团
**考点**：名字服务与数据面
**答案**：
- 只在 `addService`/`getService`/`listServices` 时参与（`ServiceManager.cpp:232/295/349`）。
- 业务调用由客户端直接经 `/dev/binder` 到服务端，不经过 servicemanager。
- **加分项**：服务端重启后旧代理失效，客户端要重新 `getService` 并重新 `linkToDeath`。

### Q5. Binder 怎么传递文件描述符？
**常考厂商**：OPPO / vivo
**考点**：fd passing
**答案**：
- `Parcel::writeFileDescriptor`（`Parcel.cpp:1240`）把 fd 写入 Parcel；内核在目标进程复制一份 fd，并替换 Parcel 里的值。
- 接收端 `readFileDescriptor` 得到目标进程可用的 fd。
- **加分项**：fd 传递适合大 buffer（gralloc/ashmem），避免 Parcel 事务上限。

### Q6. `linkToDeath` 的原理是什么？
**常考厂商**：小米 / 比亚迪
**考点**：死亡通知
**答案**：
- 客户端 `BpBinder::linkToDeath`（`:326`）把 `DeathRecipient` 登记到本地表并向内核注册。
- 服务端进程死亡，内核发 `BR_DEAD_BINDER`，`sendObituary`（`:400`）回调 `binderDied`。
- **加分项**：注册时服务已死会立即回调；回调线程是 Binder 线程，不能做重活。

### Q7. 同步 Binder 调用为什么会 ANR？怎么排查？
**常考厂商**：阿里 / 快手
**考点**：线程池与阻塞
**答案**：
- 客户端同步 `transact` 等 `BR_REPLY`；服务端 Binder 线程池（默认 15，`ProcessState.cpp:48`）被慢请求占满时，新请求排队。
- 如果调用发生在主线程，超过输入/服务超时就会 ANR。
- 排查：`dumpsys binder`/`/sys/kernel/debug/binder`、`traces.txt`、`logcat` 的 `binder` 关键字、`dumpsys activity` 看主线程栈。
- **加分项**：服务端慢业务要改 oneway 或丢到工作线程，不能占 Binder 线程做 I/O。

### Q8. oneway 调用有什么坑？
**常考厂商**：腾讯 / 美团
**考点**：异步语义
**答案**：
- oneway 只保证「发出」，不保证服务端已执行；返回时业务可能还没跑。
- 服务端 Binder 线程池满时，oneway 也会排队；大量 oneway 可能丢/延迟。
- **加分项**：需要可靠性时用同步 + 超时，或加序列号/回调确认。

### Q9. AIDL 和 HIDL 都走 Binder，有什么区别？
**常考厂商**：华为 / 荣耀
**考点**：接口稳定性
**答案**：
- AIDL 用 `.aidl`，`@VintfStability` 可跨 system/vendor；HIDL 用 `.hal`，按 `@1.0/@2.0` 版本化。
- AIDL 默认 `/dev/binder`，HIDL 默认 `/dev/hwbinder`；名字服务分别是 `servicemanager` 与 `hwservicemanager`。
- **加分项**：Android 13 新接口优先 AIDL，HIDL 处于维护状态。

### Q10. 怎么判断一个 Binder 服务是否注册成功？
**常考厂商**：车厂 / Tier1
**考点**：现场排障
**答案**：
- 系统 Binder：`adb shell service list | grep <名字>`；再看 `dumpsys -l`。
- HIDL：`adb shell lshal | grep <接口>`。
- 失败看 `logcat -b all | grep -i binder`、`dmesg | grep binder`、服务端进程是否起来、SELinux `avc: denied`。
- **加分项**：`service list` 有名字不代表业务可用，还要 `transact` 一次或看服务端日志。

---

## 5. 新手阅读指引

#### 第 1 步：先建立「代理 / 驱动 / 本地对象」三层模型
- **读什么**：本文 1.4 图 + 2.1-2.3。
- **为什么读**：不建立模型就会把 `transact` 当成普通函数调用。
- **答案要点**：客户端拿代理（handle），内核按 handle 找目标，服务端 `BBinder` 分派。
- **自测问题**：`servicemanager` 会在每次业务调用时参与吗？

#### 第 2 步：读用户态发送链
- **读什么**：`BpBinder.cpp:275`、`IPCThreadState.cpp:706/997`、`Parcel.cpp:1203/1903`。
- **为什么读**：这是「一次调用」的全部用户态路径。
- **答案要点**：Parcel 序列化 → BC_TRANSACTION → 等 BR_REPLY；oneway 不等。
- **自测问题**：fd 是怎么跨进程的？

#### 第 3 步：读名字服务
- **读什么**：`servicemanager/main.cpp:113-142`、`ServiceManager.cpp:232/295/349`。
- **为什么读**：服务注册/获取是系统启动与排障的入口。
- **答案要点**：`addService` 登记名字 → handle；`getService` 取代理；`listServices` 供 `service list`。
- **自测问题**：`servicemanager` 自己是怎么注册的？

#### 第 4 步：读死亡通知与线程池
- **读什么**：`BpBinder.cpp:326/400`、`ProcessState.cpp:177/48`。
- **为什么读**：系统服务稳定性大量依赖死亡通知与线程池。
- **答案要点**：linkToDeath → BR_DEAD_BINDER → binderDied；线程池默认 15。
- **自测问题**：为什么同步 Binder 调用会 ANR？

#### 动手验证
```bash
adb shell service list | head -30
adb shell service list | grep activity
adb shell dumpsys -l | head
adb shell lshal | head -20
adb logcat -b all -s Binder:BinderDriver
adb shell cat /sys/kernel/debug/binder/stats 2>/dev/null | head
```

---

## 6. 边界说明

**深入分析**：
- 用户态 `ProcessState`/`IPCThreadState`/`BpBinder`/`BBinder`/`Parcel`/`ServiceManager` 的调用链与数据结构。

**简要说明**：
- 内核 `binder.c` 的 `binder_ioctl`、`binder_transaction`、红黑树、death notification：只讲机制，不展开内核实现（本基线未带内核源码）。
- HIDL/AIDL 编译器生成代码的细节只讲作用。

**明确不做**：
- 不声称 Binder 适合传大文件；大对象请用 `SharedMemory`/fd。
- 不把 Java `Handler` 的消息队列与 Binder 线程池混为一谈。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Binder 跨进程通信"]
    SELF --> SM["servicemanager 名字服务"]
    SELF --> HWSM["hwservicemanager 与 vndservicemanager"]
    SELF --> ZYG["Zygote 与 app_process"]
    SELF --> SS["SystemServer 系统服务注册"]
    SELF --> APP["App 进程 Binder 代理"]
    SELF --> KERN["内核 binder 驱动"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| servicemanager | add/get/list | `ServiceManager.cpp:232/295/349` | 名字到 handle 的映射 |
| hwservicemanager | HIDL 服务注册 | `system/hwservicemanager/service.cpp:141` | HIDL HAL 名字服务 |
| Zygote | fork 后继承 Binder 线程池 | `Zygote.forkAndSpecialize` 357 | 新进程的 Binder 初始化 |
| SystemServer | 注册 AMS/WMS/PKMS 等 | `ServiceManager.addService` Java 210 | 系统服务对外暴露 |
| App | 获取系统服务代理 | `ServiceManager.getService`、`BinderProxy.transact` 526 | 跨进程调用 |
| 内核驱动 | ioctl/mmap/transaction | 本基线未带源码 | 数据拷贝、句柄翻译、死亡通知 |

**逐模块业务说明**：
- **servicemanager**：只做「名字 ↔ handle」的注册与查询，不转发业务数据。
- **hwservicemanager**：HIDL 世界的名字服务；`hwservicemanager.ready` 属性是 init 判断 HAL 就绪的信号。
- **Zygote**：fork 出的 App 进程继承 Binder 驱动 fd 与线程池配置；App 首次使用时初始化 `ProcessState`。
- **SystemServer**：把 AMS/WMS/PKMS 等注册进 servicemanager，App 才能 `getService`。
- **App**：通过代理调用系统服务；`BinderProxy.transact` 是 Java 侧入口。
- **内核驱动**：负责一次拷贝、handle 翻译、UID/PID 携带、死亡通知。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 Binder 当成 socket**：Binder 是对象引用 + 事务模型，不是字节流。
2. **以为 servicemanager 转发数据**：它只做名字服务，业务数据走客户端 ↔ 驱动 ↔ 服务端。
3. **在主线程做同步 Binder 调用**：服务端慢时主线程阻塞，直接 ANR。
4. **用 Binder 传大 bitmap**：触发事务上限；改用 `SharedMemory`/fd。
5. **忘记 linkToDeath**：服务端重启后旧代理一直报 `DEAD_OBJECT`。

### 8.2 调试入口

```bash
adb shell service list
adb shell dumpsys -l
adb shell lshal
adb shell cat /sys/kernel/debug/binder/stats
adb logcat -b all -s Binder:BinderDriver
adb shell dmesg | grep -i binder
```

### 8.3 版本差异

- Android 8+ 引入 `/dev/binder`、`/dev/hwbinder`、`/dev/vndbinder` 三套域。
- Android 10+ 推进 AIDL 跨 system/vendor；Android 13 新接口优先 AIDL。
- `binderfs` 让每个进程有独立 binder 设备节点，排障时注意 `/dev/binderfs/`。

### 8.4 面试陷阱

- **陷阱**：「Binder 只有一次拷贝，所以传什么都快」——大对象受事务上限，且拷贝仍是 O(n)。
- **陷阱**：「oneway 一定不丢」——线程池满/进程死亡仍会丢。
- **高分思路**：先讲四层模型，再讲一次 transact 的用户态/内核路径，最后讲死亡通知与线程池。

### 8.5 与其他专题的衔接

- 名字服务启动见 `boot/03_servicemanager`。
- Zygote 与 App 进程见 `boot/04_zygote`。
- SystemServer 注册系统服务见 `boot/05_systemserver`。
- AMS/WMS 的 Binder 调用见 `ams/01_launch`、`wms/01_launch`。

### 8.6 与 Handler 的边界

Binder 线程池与 Java `Looper` 是两套线程模型：Binder 线程处理 IPC 事务，`Handler` 线程处理消息队列。服务端在 Binder 线程里收到回调后，如果要更新 UI 或访问主线程状态，必须 `Handler.post` 切回目标线程；反过来，主线程做同步 Binder 调用会阻塞消息队列。两者混用是 ANR 与死锁的高发区，详见 `boot/10_handler`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把 Binder 的四层结构再复述一遍，而是把「知道有 transact」变成「能讲清代理 / 驱动 / 本地对象、一次拷贝与失败模式」：先用 ZPD 找到缺失的脚手架，再用费曼三轮——第 1 轮讲给门外汉，第 2 轮扛同事追问，第 3 轮讲给面试官并迁移到 ANR / DEAD_OBJECT 排障。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 进程间通信的基本概念；客户端 / 服务端模型；函数调用与序列化的直觉 | 不看本文能说出「跨进程为什么不能直接传指针」 | 答不出先补 `boot/03_servicemanager` 的名字服务 |
| 最近发展区（借力可学会） | `ProcessState` 初始化与 `mmap`、`BINDER_VM_SIZE` 与默认 15 线程、`transact` 发送路径、`BBinder::onTransact` 分派、`Parcel` 的 `writeStrongBinder`/`writeFileDescriptor`、`servicemanager` 三个方法、`linkToDeath`、oneway、AIDL/HIDL 与三套名字服务、失败模式表 | 借助 1.4 图与 2.1-2.9 锚点，能复述「一次调用在用户态与内核之间怎么走」 | 先看 1.4 图 → 合上文档口述 → 卡壳处回看对应行 |
| 超出当前区（暂不要求） | 内核 `binder.c` 的 `binder_ioctl`、`binder_transaction`、红黑树、`binder_node` 实现 | 知道本基线未带内核源码、只需讲机制即可 | 读 1.5 节与第 6 章边界说明；后续看 `boot/03_servicemanager` |

**先行组织者（读前 30 秒）**：把 Binder 想成「带身份与对象引用的快递系统」——寄件人（客户端）手里只有收件人的编号（handle），把要办的事写成一张标准清单（Parcel）交给快递（内核）；快递按编号找到收件人进程里的柜台（`BBinder`），柜台按清单上的业务编号（code）分派给具体办事员，办完把回执寄回。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `frameworks/native/libs/binder/ProcessState.cpp` 行 47 的 `BINDER_VM_SIZE`、行 48 的 `DEFAULT_MAX_BINDER_THREADS 15`、行 503 的 `mmap`。
2. `frameworks/native/libs/binder/BpBinder.cpp` 行 275 的 `transact`、`IPCThreadState.cpp` 行 706 的 `transact`、`Binder.cpp` 行 595 的 `BBinder::onTransact`。
3. `frameworks/native/libs/binder/Parcel.cpp` 行 1203 `writeStrongBinder`、行 1240 `writeFileDescriptor`、行 1903 `readStrongBinder`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Parcel、handle、mmap 这些词，讲清「两个程序怎么像调本地函数一样互相调用」。

**我的 30 秒人话版**：
> 两个程序不能直接调对方的函数，因为各自有各自的内存。于是系统规定：每个程序先把一块公共收件区准备好；调用方把「要找谁、要办哪件事、带什么参数」打包成一份清单，交给内核里的快递；快递照着编号找到对方，对方从自己的收件区读出清单，按清单上的编号分派给对应处理函数，再把结果打包寄回。找「谁是谁」的电话簿只在第一次查地址时用，后面办事不经过它。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么说「一次拷贝」 | `ProcessState.cpp:47/503` 的 `mmap`、`Parcel` 的紧凑序列化（2.1、2.4 节、Q1） | 数据从发送方用户态拷进内核一次，接收方直接读映射区，省掉 socket 的多次拷贝；但大对象仍受事务上限 |
| 服务端怎么知道要执行哪个方法 | 看 `BBinder::onTransact`（`Binder.cpp:595`）与 code 分派（2.3 节） | 跨进程不能传函数指针，接口内用稳定的整数 `code` 区分方法 |
| 服务进程死了客户端会怎样 | `BpBinder::linkToDeath`（`:326`）与 `sendObituary`（`:400`）、`DEAD_OBJECT`（2.6 节、Q6） | 内核发 `BR_DEAD_BINDER`，客户端回调 `binderDied`；旧代理失效，必须重新 `getService` |

**本轮过关标准**：合上文档，能用「编号 + 清单 + 收件区 + 回执」讲清一次 transact，并说出「servicemanager 只在什么时候参与」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲错的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 Binder 比 socket/pipe 快？快在哪、边界在哪？
   - **答**：`ProcessState` 用 `mmap` 把内核缓冲区映射到接收进程（`ProcessState.cpp:503`），数据只需一次拷贝；`Parcel` 紧凑序列化减少解析开销。但快是相对的：`BINDER_VM_SIZE` 是进程级接收映射大小，不是单次事务上限，大对象受内核 buffer 限制，应改用 `SharedMemory`/fd。
   - **源码证据**：2.1 节、Q1、Q2；`ProcessState.cpp:47/503`。
2. **追问**：业务调用时 servicemanager 参与吗？它到底做什么？
   - **答**：只在 `addService` / `getService` / `listServices` 时参与（`ServiceManager.cpp:232/295/349`）；业务调用由客户端直接经 `/dev/binder` 到服务端，不经过 servicemanager；服务端重启后旧代理失效，客户端要重新 `getService` 并重新 `linkToDeath`。
   - **源码证据**：1.4 节评述、2.5 节、Q4；`ServiceManager.cpp:232/295/349`、`main.cpp:129/134`。
3. **追问**：`linkToDeath` 有什么边界？注册成功就代表服务活着吗？
   - **答**：不是。`linkToDeath` 必须在拿到代理后、使用前注册；服务端已经死亡时注册会立刻收到死亡通知；死亡回调运行在 Binder 线程，不能做重活；回调后旧代理一直报 `DEAD_OBJECT`，需要重新获取。
   - **源码证据**：2.6 节、Q6；`BpBinder.cpp:326/400`。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「Binder 是另一种 socket」→ 错。它是对象引用 + 事务模型，不是字节流（8.1 节）。
- **反例 2**：「servicemanager 转发业务数据」→ 错。它只做名字到 handle 的映射（8.1 节、Q4）。
- **反例 3**：「oneway 一定不丢」→ 错。线程池满或进程死亡时 oneway 也会排队、丢失或延迟（8.4 节、Q8）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出 `BpBinder`（代理，持有 handle）与 `BBinder`（本地对象，`onTransact`）的分工 → 回看 2.3、Q3。
2. 把 `BINDER_VM_SIZE` 当成单次事务上限 → 回看 2.1、Q2。
3. 拿到 `TransactionTooLargeException` 只会加内存 → 回看 2.9 表、Q2、Q5 的 fd 传递。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 Binder，并能把同一框架迁移到「主线程同步 Binder 调用导致 ANR」的排查。

**三句话压缩版**：
1. **是什么**：Binder 是内核驱动 + 用户态库 + servicemanager 名字服务 + AIDL/HIDL 契约组成的跨进程对象系统。
2. **怎么走**：客户端拿 `IBinder` 代理 → `Parcel` 写参数（`Parcel.cpp:1203/1240`）→ `BpBinder::transact`（275）→ `IPCThreadState::transact`（706）发 `BC_TRANSACTION` → 内核按 handle 找目标 → 服务端 `BBinder::onTransact`（`Binder.cpp:595`）按 code 分派 → 回执走 `BR_REPLY`；注册走 `ServiceManager.cpp:232/295/349`。
3. **为什么/边界**：一次拷贝 + 对象/fd 传递换来高效与身份携带；默认 15 线程、大对象受事务上限、oneway 不可靠；内核 binder.c 实现属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左边画客户端方框（写「IBinder 代理 / BpBinder handle」），中间画内核方框（写「binder 驱动：一次拷贝、handle 翻译、死亡通知」），右边画服务端方框（写「Binder 线程池 / BBinder::onTransact 595」）；三条横向箭头：`BC_TRANSACTION`、`BR_TRANSACTION`、`BR_REPLY`；在左下方画一个电话簿小框 `servicemanager`，只连 `addService 295` 与 `getService 232` 两条虚线；在客户端侧画 `linkToDeath 326 → sendObituary 400` 一条弧线。

**迁移题（换场景仍用同一框架）**：
- 问题：一个 App 在主线程同步调用某个系统服务后频繁 ANR，怎么用 Binder 模型定位？
- 参考思路：同步 `transact` 会等 `BR_REPLY`；若服务端 Binder 线程池（默认 15，`ProcessState.cpp:48`）被慢请求占满，新请求就排队；调用发生在主线程且超过输入/服务超时就会 ANR。排查看 `dumpsys binder`、`/sys/kernel/debug/binder`、`/data/anr/traces.txt`、`logcat` 的 `binder` 关键字、`dumpsys activity` 主线程栈；服务端慢业务要改 oneway 或丢到工作线程。另注意 Binder 线程与 Java `Looper` 是两套线程模型，回调要切回目标线程。
- **参考思路的正确性提示**：判据与命令来自 Q7、2.9 节、8.2 节与 8.6 节。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出一次 transact 的用户态 / 内核路径，并标出至少 5 个行号。
2. 解释 `BINDER_VM_SIZE`、默认 15 线程、`linkToDeath` 分别解决什么问题、各自边界是什么。
3. 给定「调用返回 `DEAD_OBJECT`」，按 `service list`、`linkToDeath`、服务端 crash 日志、重连的步骤写出排查与修复。

**回到原文补课路径**：
- 四层结构与初始化：回看 1.4 图、2.1-2.3。
- Parcel 与名字服务：回看 2.4、2.5、2.8。
- 死亡通知、oneway 与失败模式：回看 2.6、2.7、2.9、Q6、Q8。
- 调试与边界：回看 8.2、8.6；名字服务见 `boot/03_servicemanager`，消息循环见 `boot/10_handler`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../12_debugging/Boot调试手册.md)。
