# Binder 源码陪读

> 导航：[总目录](../../../README.md) · [Boot](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[Binder 机制与跨进程通信](../../09_binder/Binder机制与跨进程通信.md)
> 前置知识：Linux fd/mmap 基础、C++ 类与虚函数、AIDL 基本用法
> 预计时长：90-120 分钟
> 源码基线：Android 13 / TP1A，MTK 定制分支

## 读前准备

Binder 的代码横跨内核、native、Java 三层。本陪读只读用户态，内核部分只建立机制模型：

- 内核：`binder_ioctl` 负责读写命令、`binder_transaction` 负责一次拷贝与 handle 翻译；本基线未带内核源码，不读行号。
- 用户态：`ProcessState`（进程级）、`IPCThreadState`（线程级）、`BpBinder`/`BBinder`（对象级）、`Parcel`（数据级）、`servicemanager`（名字级）。

---

## Stage 1：进程级初始化——ProcessState 与 mmap

**打开哪个文件**：`frameworks/native/libs/binder/ProcessState.cpp`

**行号区间**：47-48、79、84、177、191、293、503

**先看什么（带着问题）**：

1. 一个进程第一次用 Binder 时做了什么？
2. `BINDER_VM_SIZE` 为什么是 1MB 减两页？
3. 线程池默认多少个线程？

**答案要点（读完核对）**：

1. `ProcessState::self()`（行 79）是单例入口；`initWithDriver`（行 84）打开 `/dev/binder` 并 `mmap`（行 503）。
2. `BINDER_VM_SIZE`（行 47）是进程接收映射大小，预留两页给内核元数据；它不是单次事务上限。
3. `DEFAULT_MAX_BINDER_THREADS`（行 48）默认 15；`startThreadPool`（行 177）拉起线程池。
4. `becomeContextManager`（行 191）只由 servicemanager 调用，普通进程不调用。

**自测问题**：

- 发送 2MB bitmap 为什么失败？应该改用什么？
- 为什么每个进程都要 mmap，而不是每次 transact 都拷贝？

---

## Stage 2：线程级发送——IPCThreadState::transact

**打开哪个文件**：`frameworks/native/libs/binder/IPCThreadState.cpp`

**行号区间**：638、706、997、1147

**先看什么（带着问题）**：

1. 同步 transact 和 oneway 的分叉点在哪？
2. `talkWithDriver` 什么时候返回？
3. 收到 `BR_TRANSACTION` 后谁分派？

**答案要点（读完核对）**：

1. `transact`（行 706）把 `BC_TRANSACTION` 写进驱动；`TF_ONE_WAY` 时写完即返回，否则等 `BR_REPLY`。
2. `talkWithDriver`（行 997）是 ioctl 循环；`executeCommand`（行 1147）处理 `BR_TRANSACTION`/`BR_REPLY`/`BR_DEAD_BINDER`。
3. `joinThreadPool`（行 638）是服务端 Binder 线程的入口，循环读命令。

**自测问题**：

- 同步调用为什么可能阻塞主线程？
- `BR_DEAD_BINDER` 在哪个函数里被处理？

---

## Stage 3：对象级——BpBinder、BBinder、Parcel

**打开哪个文件**：
- `frameworks/native/libs/binder/BpBinder.cpp`
- `frameworks/native/libs/binder/Binder.cpp`
- `frameworks/native/libs/binder/Parcel.cpp`

**行号区间**：BpBinder 275/326/363/400；Binder 314/322/595；Parcel 1203/1240/1903

**先看什么（带着问题）**：

1. 代理和本地对象的区别是什么？
2. 一个 `IBinder` 怎么跨进程变成 handle？
3. fd 怎么传？

**答案要点（读完核对）**：

1. `BpBinder::transact`（行 275）只带 `handle`，没有业务代码；`BBinder::onTransact`（Binder.cpp:595）按 `code` 分派。
2. `Parcel::writeStrongBinder`（1203）写 flat_binder_object，内核翻译成目标进程 handle；`readStrongBinder`（1903）还原代理。
3. `writeFileDescriptor`（1240）把 fd 复制到目标进程；适合大 buffer。
4. `BpBinder::linkToDeath`（326）注册死亡通知；`sendObituary`（400）回调。

**自测问题**：

- AIDL 生成的 `Stub` 和 `Proxy` 分别对应哪个类？
- 为什么 Binder 能传 fd，不能传指针？

---

## Stage 4：名字级——servicemanager

**打开哪个文件**：
- `frameworks/native/cmds/servicemanager/main.cpp`
- `frameworks/native/cmds/servicemanager/ServiceManager.cpp`

**行号区间**：main 113-142；ServiceManager 232/295/349

**先看什么（带着问题）**：

1. servicemanager 自己怎么注册？
2. `addService` 做了哪些检查？
3. `service list` 的数据从哪来？

**答案要点（读完核对）**：

1. `main`（113）初始化驱动（124），把自己注册为 `"manager"`（129），`becomeContextManager`（134），`pollAll`（141）循环。
2. `addService`（295）检查重名/权限/allowIsolated，登记名字到 handle。
3. `getService`（232）返回代理；`listServices`（349）供 `service list`/`dumpsys`。
4. 业务调用不经过 servicemanager，只经过内核驱动。

**自测问题**：

- 服务端重启后客户端旧代理为什么失效？
- `service list` 有名字但调用失败，可能是什么原因？

---

## Stage 5：AIDL/HIDL 与现场排障

**打开哪个文件**：
- `frameworks/base/core/java/android/os/ServiceManager.java`
- `frameworks/base/core/java/android/os/BinderProxy.java`
- `system/hwservicemanager/service.cpp`

**行号区间**：ServiceManager 210/318；BinderProxy 526/619；hwservicemanager 141/168

**先看什么（带着问题）**：

1. Java 侧怎么注册/获取服务？
2. HIDL 服务为什么不走 servicemanager？
3. 现场怎么判断服务是否活着？

**答案要点（读完核对）**：

1. Java `ServiceManager.addService`（210）是隐藏 API，系统 App 用；`listServices`（318）对应 `service list`。
2. Java 代理调用最终到 `BinderProxy.transact`（526）；死亡通知 `linkToDeath`（619）。
3. HIDL 走 `/dev/hwbinder` + `hwservicemanager`；其 `main`（141）注册自己，并置 `hwservicemanager.ready`（168）。
4. 排障：`service list`、`lshal`、`dumpsys -l`、`logcat -b all -s Binder`、`/sys/kernel/debug/binder/stats`。

**自测问题**：

- AIDL 和 HIDL 的名字服务分别是谁？
- 怎么确认客户端拿到的是活代理而不是死代理？

---

## 卡点清单

1. **别把 servicemanager 当数据转发器**：它只做名字服务。
2. **别把 Binder 当事务流**：它是对象引用 + 事务。
3. **别在主线程做同步 Binder 调用**：服务端慢会 ANR。
4. **别用 Binder 传大对象**：改 `SharedMemory`/fd。
5. **内核源码不在本基线**：不要编造 `binder.c` 行号；只写机制。

## 通关标准

- 能画出「客户端代理 → 驱动 → 服务端 BBinder → reply」的完整链路。
- 能指出 `ProcessState`、`IPCThreadState`、`BpBinder`、`BBinder`、`Parcel`、`ServiceManager` 各自职责。
- 能解释一次同步调用为什么可能 ANR。
- 能用 `service list`/`lshal`/`logcat` 判断服务是否注册成功。

## 回到专题

- 机制细节：`boot/09_binder/Binder机制与跨进程通信.md` 第 2 章。
- 启动中的名字服务：`boot/03_servicemanager/ServiceManager与Binder服务注册.md`。
- 自定义服务 Demo：`boot/demos/05_binder_service/自定义Binder服务Demo.md`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
