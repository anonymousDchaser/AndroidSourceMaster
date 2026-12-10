# InputChannel 跨进程通道 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/06_input_channel/InputChannel跨进程通道.md`](../06_input_channel/InputChannel跨进程通道.md)（socketpair 原理、面试答案、模块关系在专题；本文只给读码路线与自测问题）
> **前置知识**：读过 [`05_focus_target陪读.md`](05_focus_target陪读.md)，知道 `InputDispatcher` 选完目标后拿到的是 `InputTarget`；知道 `Parcel` 能传 Binder 与文件描述符；知道 `Looper::addFd` 的基本用法。不需要先懂 `InputTransport` 的消息结构。
> **预计时长**：2.5 小时（Stage 1-2 各 25 分钟，Stage 3-4 各 30 分钟，Stage 5 约 25 分钟，Stage 6 约 35 分钟）。
> **源码基线**：`源码根目录`。全部行号由 `ssh aosp-host "grep -n / sed -n"` 实测；本基线 JNI 文件确认为 `android_view_InputChannel.cpp`，头文件在 `frameworks/native/include/input/InputTransport.h`。

**一句话先记住**：**一条通道 = 一对 `socketpair` 端点 + 一个共享 `BBinder` token。server 端留在 system_server 的 dispatcher，client 端经 Binder Parcel（`writeUniqueFileDescriptor`）装进 App；事件 server→client，FINISHED 反向。**

**关键行号速查表**：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| 建 socketpair | `frameworks/native/libs/input/InputTransport.cpp` | 357 / 361 / 376 / 380 / 384 |
| 写/读 socket | 同上 | 388-405（send 在 394） |
| Parcel 传 fd | 同上 | 477-493（482 / 483 / 491 / 492） |
| Consumer 消费 | 同上 | 770 / 789 / 809-816 |
| 回执解析 | 同上 | 716-731（726 / 729 / 730） |
| FINISHED 发送 | 同上 | 1268 |
| `InputChannel` 类 | `frameworks/native/include/input/InputTransport.h` | 237 / 239 |
| `InputConsumer` 接口 | 同上 | 456 / 490 / 501 |
| 窗口通道创建 | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` | 5501 / 5508 / 5519 / 5524 / 5529 / 5534 |
| 监视器通道创建 | 同上 | 5537 / 5542 / 5555 |
| 文件内包装函数 | 同上 | 366-373 |
| 发布事件 | 同上 | 3260 / 3273-3275 / 3287 / 3333 |
| Java 壳 | `frameworks/base/core/java/android/view/InputChannel.java` | 35 / 59 / 61 / 109 / 118 / 180 / 191 |
| JNI 建对 | `frameworks/base/core/jni/android_view_InputChannel.cpp` | 143 / 150 / 165 / 170 |
| JNI Parcel | 同上 | 200 / 207 / 216 / 230 |
| WMS 回传判定 | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 1713-1714 / 1716 |
| WindowState 持有 server | `.../wm/WindowState.java` | 2869 / 2874 / 2875 / 2877 / 2879 |
| IMS 转发 | `frameworks/base/services/core/java/com/android/server/input/InputManagerService.java` | 784-785 |

---

## Stage 1：先建一对端点——`openInputChannelPair`

**打开**：`源码根目录\frameworks\native\libs\input\InputTransport.cpp` 行 **357-386**；`源码根目录\frameworks\native\include\input\InputTransport.h` 行 **237-260**。

**先看什么（带着问题）**：
1. 用的是哪种 socket 类型？为什么不是 `SOCK_STREAM`？
2. 两端各设置了什么缓冲？缓冲大小常量在哪一行？
3. 行 376 的 `BBinder` 有什么用？两端是不是同一个对象？
4. server/client 的命名后缀有什么实际用途？
5. 这个函数返回时，两个 fd 的所有权在谁手里？

**答案要点（读完核对）**：
1. 行 361 `socketpair(AF_UNIX, SOCK_SEQPACKET, 0, sockets)`。`SEQPACKET` 保留消息边界，一条 `InputMessage` 对应一次收发，不需要应用层分包。
2. 行 370-374 对 `sockets[0]`/`sockets[1]` 各设 `SO_SNDBUF`/`SO_RCVBUF`；大小是 `SOCKET_BUFFER_SIZE = 32 * 1024`（行 70）。
3. 行 376 `sp<IBinder> token = new BBinder()`，作为 dispatcher 的 `mConnectionsByToken` 键与 WMS 的 `mInputToWindowMap` 键。行 380/384 两端 `InputChannel::create(..., token)` 传的是**同一个** sp，所以两端 token 相同。
4. 行 378/382 拼 `" (server)"` / `" (client)"`，`dumpsys input` 与日志里能直接看出是哪一端。
5. 行 379/383 用 `unique_fd` 接管原始 fd，再 `std::move` 进 `InputChannel::create`（`InputTransport.h` 行 239）；函数返回后 fd 归两个 `InputChannel` 所有。

**边界**：纯 **C++**。这个函数本身不关心谁调用；实际调用点在 Stage 3，运行在 **system_server 里发起 addWindow 的那个线程**（native 侧）。

**自测问题**：
- `SEQPACKET` 写满会怎样？（答：`sendMessage` 返回 `WOULD_BLOCK`，见 Stage 6。）
- 为什么不用两个单向 pipe？（答：需要双向——事件下行、FINISHED 上行。）

---

## Stage 2：Java 只是壳——三层包装与 JNI

**打开（Java）**：`源码根目录\frameworks\base\core\java\android\view\InputChannel.java` 行 **35-66**、**109-124**、**180-200**。
**打开（JNI）**：`源码根目录\frameworks\base\core\jni\android_view_InputChannel.cpp` 行 **143-177**、**283-292**。

**先看什么（带着问题）**：
1. Java 的 `InputChannel` 持有什么？真正的 fd 在哪？
2. `nativeOpenInputChannelPair` 返回的 `long[2]` 是什么？
3. 行 165/170 为什么要把 `unique_ptr` 包成 `NativeInputChannel`？
4. Java 对象被 GC 时 fd 怎么释放？
5. `readFromParcel` / `writeToParcel` 的 Java 与 JNI 行号怎么对应？

**答案要点（读完核对）**：
1. 只有 `private long mPtr`（行 59），指向 native 的 `NativeInputChannel`；fd 与 token 都在 native `InputChannel` 里（`InputTransport.h` 行 237-260）。
2. 两个 native 指针，行 165/170 分别由 `android_view_InputChannel_createInputChannel`（行 115）创建并回填。
3. 统一生命周期管理：`NativeInputChannel` 里放 `unique_ptr<InputChannel>`，Java 侧 `setNativeInputChannel` 绑定时用 `NativeAllocationRegistry` 注册回收器。
4. 通过 `NativeAllocationRegistry` 的清理回调（JNI 行 187-189 附近的 finalizer 路径）释放；主动释放走 `dispose()`（Java 行 140-141）。
5. 建对：Java 109 / JNI 143；读 Parcel：Java 180 / JNI 200；写 Parcel：Java 191 / JNI 216；释放：Java 140 / JNI 191。JNI 注册表在行 283-292。

**边界**：Java（App 进程或 system_server）↔ **JNI** ↔ C++。这一段没有 Binder 事务，只有函数调用与指针转换。

**自测问题**：
- 为什么 JNI 用 `NewLongArray` 而不是直接返回对象？（答：Java 侧要构造两个 `InputChannel`，指针数组最直接。）
- `mPtr == 0` 代表什么？（答：未初始化或已 dispose。）

---

## Stage 3：native 两处创建点——窗口通道 vs 监视器通道

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **5501-5535**、**366-374**、**5537-5570**。

**先看什么（带着问题）**：
1. `createInputChannel`（5501）拿到一对端点后，自己留哪一端、返回哪一端？
2. `Connection` 构造的 `monitor` 参数在这一行是什么值？
3. server fd 注册到哪个 Looper？回调是谁？
4. `createInputMonitor`（5537）为什么多包一层 `openInputChannelPair`（366）？
5. 包装函数把 `unique_ptr` 转成 `shared_ptr`（行 371），为什么 monitor 需要共享？

**答案要点（读完核对）**：
1. 行 5508 建对；行 5519 用 `serverChannel` 构造 `Connection`，行 5534 `return clientChannel`——**server 留 system_server，client 返给调用方**。
2. 行 5519 `new Connection(std::move(serverChannel), false /*monitor*/, mIdGenerator)`；监视器通道在行 5555 用 `true /*monitor*/`。
3. 行 5529 `mLooper->addFd(fd, 0, ALOOPER_EVENT_INPUT, new LooperEventCallback(callback), nullptr)`，回调绑定 `handleReceiveCallback`（行 5526-5527）与 token；App 的 FINISHED 就是从这个 fd 读回来的。
4. 行 5542 调文件内包装（行 366），包装内部再调 `InputChannel::openInputChannelPair`（行 369），并把 server 从 `unique_ptr` 提升为 `shared_ptr`（行 371）。
5. monitor 通道可能同时被 `Connection` 与上层 monitor 逻辑持有，`unique_ptr` 不够；普通窗口通道只有 `Connection` 一个持有者。

**边界**：C++ / dispatcher 线程（创建时可能持 `mLock`，行 5515）。注意 `createInputChannel` 里的 `mLooper->wake()`（5533）是在锁外。

**自测问题**：
- 5508 与 5542 是同一个函数吗？（答：不是；前者直接调底层，后者调包装再转调。）
- token 在哪一行被登记？（答：5524 `mConnectionsByToken.emplace`；monitor 在 5562。）

---

## Stage 4：client 端怎么回到 App——`WMS.addWindow` 的回传

**打开（Java）**：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowManagerService.java` 行 **1710-1718**；`...\wm\WindowState.java` 行 **2869-2885**；`...\input\InputManagerService.java` 行 **784-785**。

**先看什么（带着问题）**：
1. 什么条件下才创建输入通道？两个条件分别是什么？
2. `WindowState.openInputChannel` 拿到的是 server 还是 client？
3. `mInputChannelToken` 为什么要存到 `mInputToWindowMap`？
4. `copyTo` 写回的是同一个 fd 还是复制品？
5. 没有 `outInputChannel` 时走哪条分支？

**答案要点（读完核对）**：
1. 行 1713-1714：`outInputChannel != null` **且** `(attrs.inputFeatures & INPUT_FEATURE_NO_INPUT_CHANNEL) == 0`。两者都满足才调 `win.openInputChannel(outInputChannel)`（行 1716）。
2. 行 2874 `mWmService.mInputManager.createInputChannel(name)` 返回的是 **client 端**（对应 native 5534），`WindowState` 把它当作「自己的通道」保存；server 端已在 native `Connection` 里。
3. 行 2875 取 token，行 2877 `mInputToWindowMap.put(mInputChannelToken, this)`，用于「输入 token → WindowState」反查（ANR、焦点、调试都要用）。
4. 行 2879 `mInputChannel.copyTo(outInputChannel)`：native `InputChannel::copyTo`（`InputTransport.cpp` 行 470-474）拷名字、`dupFd()` 复制 fd、拷 token，写进调用方的 `out` 参数，随后随 Binder 回复传回 App。
5. 行 2884 `new DeadWindowEventReceiver(mInputChannel)`：没有 App 侧接收者时，由 WMS 自己盯着通道死亡。

**边界**：Java（system_server，WMS 的 binder 线程）→ **Binder** → native（dispatcher）。这里同时跨语言与跨线程，是全文最需要标注的一跳。

**自测问题**：
- server 端到底在哪个进程？（答：system_server，native `Connection` 里。）
- App 最终拿到的 fd 与 server fd 是同一个整数吗？（答：不是，内核在接收进程安装了新 fd，但指向同一 socket 端点。）

---

## Stage 5：fd 怎么跨进程——Parcel 里的 `writeUniqueFileDescriptor`

**打开**：`源码根目录\frameworks\native\libs\input\InputTransport.cpp` 行 **477-493**；`源码根目录\frameworks\base\core\jni\android_view_InputChannel.cpp` 行 **200-232**。

**先看什么（带着问题）**：
1. `writeToParcel` 依次写了哪三样东西？
2. `writeUniqueFileDescriptor` 与直接写 int 有什么区别？
3. Java 侧为什么先写一个 `initialized` 标志？
4. 接收端 `readFromParcel` 还原出什么？
5. 如果对端进程已死，读 fd 会怎样？

**答案要点（读完核对）**：
1. 行 482 共享 token（`writeStrongBinder`）→ 行 483 名字（`writeUtf8AsUtf16`）→ 行 483 同一行的 fd（`writeUniqueFileDescriptor`）。
2. Binder 驱动在**接收进程**安装一个指向同一 socket 端点的新 fd；整数 fd 只在原进程有意义，直接传会指错对象。
3. JNI 行 230 先 `writeInt32(1)` 表示已初始化，行 204 读回；为 0 时 Java 侧不构造 native 对象（对应 `nativeReadFromParcel` 返回 0）。
4. 行 491 `readStrongBinder` 还原 token，行 492 还原名字与 fd（`readUniqueFileDescriptor`）；三者与发送端一一对应。
5. 得到无效 fd 或后续 `send` 返回 `DEAD_OBJECT`（`InputTransport.cpp` 行 403-404 附近），对应 `DeadWindowEventReceiver` 场景。

**边界**：C++ 序列化 + **Binder 驱动**（内核）+ Java Parcel。Binder 驱动内部不在源码范围内，只需记住「安装新 fd」这一语义。

**自测问题**：
- token 是 Parcel 里必须的吗？（答：是，`mConnectionsByToken` 靠它索引；两端必须相同。）
- 为什么用 `writeUtf8AsUtf16` 而不是 `writeString16`？（答：本基线的新字符串 API；结论以行 483 为准。）

---

## Stage 6：事件怎么走完一个来回——publish / consume / FINISHED

**打开（发布）**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **3260-3295**；`InputTransport.cpp` 行 **388-405**、**523-530**、**566-575**。
**打开（消费与回执）**：`InputTransport.cpp` 行 **770-820**、**716-731**、**1268-1290**；`InputTransport.h` 行 **456-501**。

**先看什么（带着问题）**：
1. dispatcher 在发布前先设了哪两个时间？它们与 ANR 什么关系？
2. `publishKeyEvent` 最终写到哪一行？
3. 写 socket 是非阻塞的吗？写满返回什么？
4. `consume` 如何知道「这次只拿到半条 batch」？
5. App 回执走哪个函数？dispatcher 在哪一行识别 FINISHED？

**答案要点（读完核对）**：
1. 行 3273 `deliveryTime = currentTime`，行 3275 `timeoutTime = currentTime + getDispatchingTimeoutLocked(connection)`；后者就是 ANR 的到期时刻（04 陪读 Stage 5）。
2. 行 3287 `publishKeyEvent`（motion 在 3333），内部组装 `InputMessage` 后调 `mChannel->sendMessage`（`InputTransport.cpp` 行 563/646），最终到行 394 的 `::send`。
3. 行 394 `MSG_DONTWAIT | MSG_NOSIGNAL`；`EAGAIN/EWOULDBLOCK` 返回 `WOULD_BLOCK`（行 403-404），`EPIPE/ENOTCONN` 返回 `DEAD_OBJECT`。
4. 行 789 `receiveMessage` 拿到一条消息；若还有 pending batch 且 `consumeBatches == false`，通过 `mMsgDeferred`（行 783-786）把消息留给下一次调用，并让 `hasPendingBatch()` 为真（07 陪读 Stage 2 会用到）。
5. App 侧 `InputConsumer::sendFinishedSignal`（行 1268）写回 FINISHED；dispatcher 侧 `InputPublisher::receiveConsumerResponse`（行 716）在行 726 识别类型，取 `handled`（729）与 `consumeTime`（730）。

**边界**：发布端在 **C++ / dispatcher 线程**；消费端在 **C++ / App 主线程**（经 JNI，见 07）；中间只经过 socket，没有 Binder 事务。

**自测问题**：
- 一条事件发给了 3 个窗口，会有几条 FINISHED？（答：3 条，每个 `Connection` 各自回执。）
- `seq` 的作用？（答：匹配 publish 与 FINISHED，`InputTransport.cpp` 行 815 回填。）

---

## 卡点清单（最容易看漏 / 看错）

1. **JNI 文件是 `android_view_InputChannel.cpp`**（`frameworks/base/core/jni/`），本基线没有 `com_android_server_input_InputChannel.cpp`。
2. **`InputTransport.h` 在 `frameworks/native/include/input/`**，不在 `libs/input/`。
3. **server 端留 system_server，App 拿 client 端**。WMS 行 2874 拿到的就是 client；别按「WMS 持有 server」去理解。
4. **5508 与 5542 不是同一个调用**：前者直接调底层，后者调文件内包装（366）再转调，并把 server 提升为 `shared_ptr`。
5. **`createInputMonitor` 的 `Connection` 是 `true /*monitor*/`（5555）**，普通窗口是 `false`（5519）。
6. **fd 不是整数传递**：`writeUniqueFileDescriptor`（483）由内核在接收进程装新 fd。
7. **写 socket 可能失败但不算错误**：`WOULD_BLOCK` 是正常背压，`DEAD_OBJECT` 才是对端没了。
8. **`sendFinishedSignal` 的声明在头文件 501，实现在 `InputTransport.cpp` 1268**；引用时别只写头文件。
9. **`copyTo` 之后 Java 侧还可能 `dispose`**：`writeToParcel` 在 `PARCELABLE_WRITE_RETURN_VALUE` 时会释放本地副本（`InputChannel.java` 行 196 附近），别误以为 App 与 WMS 共用同一个 fd 整数。
10. **`InputConsumer` 构造里有 MTK 定制**（`InputTransport.cpp` 行 748-753，`/// M: MTK_ARC`），首次阅读整段跳过不影响主链。

---

## 通关标准

- 能画出三进程视图：**App（client fd）↔ socketpair ↔ system_server native（server fd + `Connection`）**，并指出 WMS/IMS 只负责「把 client fd 送回 App」。
- 能说清建对的每一步：`socketpair`（361）→ 两端缓冲（370-374）→ 共享 token（376）→ 两个 `InputChannel::create`（380/384）。
- 能指出两处创建点的差异，并解释 `shared_ptr` 包装的原因。
- 能背出 Parcel 三件套：token / name / fd（482-483、491-492）。
- 能解释「事件下行、FINISHED 上行」以及 `WOULD_BLOCK` 与 `DEAD_OBJECT` 的区别。
- 能在 `dumpsys input` 里找到通道名并对应到 `(server)` / `(client)`。

**动手验证**：

```bash
adb shell dumpsys input | grep -i "channel"        # 通道名与连接状态
adb shell dumpsys window windows | grep -i "input" # 窗口与 channel 关联
adb shell input keyevent KEYCODE_HOME              # 触发一次完整收发
adb shell atrace input --time=5                    # startDispatchCycleLocked 的 ATRACE
```

---

## 回到专题

读完回到 [`InputChannel跨进程通道.md`](../06_input_channel/InputChannel跨进程通道.md)：

- 第 2.1 节——对照 Stage 1，重点核 361/376/380/384。
- 第 2.2-2.3 节——对照 Stage 2-3；`createInputChannel` 的返回值方向以 5534 为准。
- 第 2.4 节——对照 Stage 4；注意 `WindowState` 保存的是 client 端。
- 第 2.5 节——对照 Stage 5，三件套行号 482/483/491/492。
- 第 2.6-2.7 节——对照 Stage 6；`sendFinishedSignal` 的实现行号补上 1268。
- 第 4 章 Q2/Q3/Q4——用 Stage 3-5 的行号复述，尤其 Q2 的「5508 vs 5542」。
- 第 8.1 节易错点——与本文卡点 1-6 完全对应，可当复习清单。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
