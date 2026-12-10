# InputChannel 跨进程通道（功能06）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A
> 核心文件：`frameworks/native/libs/input/InputTransport.cpp`、`frameworks/native/include/input/InputTransport.h`、`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`、`frameworks/base/core/java/android/view/InputChannel.java`、`frameworks/base/core/jni/android_view_InputChannel.cpp`、`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`、`WindowState.java`、`frameworks/base/services/core/java/com/android/server/input/InputManagerService.java`
> 行号来自真实 Grep/Read。**路径纠正**：本基线 JNI 是 `android_view_InputChannel.cpp`，不存在题述的 `com_android_server_input_InputChannel.cpp`；`InputTransport.h` 位于 `frameworks/native/include/input/`。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

本专题回答：**InputDispatcher 选好目标后，怎么把事件送到另一个进程的 App？**

1. **一对 socket**：`InputChannel::openInputChannelPair`（`InputTransport.cpp` 行 357）用 `socketpair(AF_UNIX, SOCK_SEQPACKET, 0, sockets)`（行 361）创建本地套接字对。
2. **跨进程传递**：client 端 fd 经 Binder Parcel 的 `writeUniqueFileDescriptor`（行 483）传到 App 进程，App 侧 `readFromParcel`（行 492）还原。
3. **发布与消费**：dispatcher 侧 `InputPublisher::publishKeyEvent/publishMotionEvent`（`InputDispatcher.cpp` 行 3287/3333）写 socket；App 侧 `InputConsumer::consume`（`InputTransport.cpp` 行 770）读 socket 构造 `InputEvent`；App 回 FINISHED 握手（`InputTransport.cpp` 行 726）。

### 1.2 为什么（Why）

1. **socketpair 而非 Binder**：Binder 适合控制面，事件流是高频单向数据面；`SOCK_SEQPACKET`（行 361）保留消息边界，一条事件一条 `InputMessage`。
2. **两端共享 token**：`sp<IBinder> token = new BBinder()`（行 376），作为 `mConnectionsByToken` 的键（`InputDispatcher.cpp` 行 5524）。
3. **writeUniqueFileDescriptor**：fd 是进程内资源，Binder 传递时内核在接收进程安装新 fd（行 483/492）。
4. **FINISHED 回执**：`sendFinishedSignal`（`InputTransport.h` 行 501）让 dispatcher 判 ANR（dispatcher 侧 `receiveConsumerResponse`，行 716）。
5. **批量消费**：`consume(..., bool consumeBatches, ...)`（行 490）支持 MOVE 合批，是 07 专题 Choreographer 批处理的底层基础。
6. **两类通道**：`createInputChannel`（行 5501）给窗口，`createInputMonitor`（行 5537）给监视器，`Connection.monitor` 标志不同（行 5519 vs 5555）。

### 1.3 怎么做（How）

一句话：**socketpair 建对（357）→ JNI 包装两个 Java `InputChannel`（JNI 143）→ WMS.addWindow 里 `win.openInputChannel(outInputChannel)`（WMS 1716）→ `WindowState` 经 IMS `createInputChannel`（IMS 784）拿 server 端、`copyTo` 回传 client 端（WindowState 2874/2879）→ dispatcher 用 `InputPublisher` 写（3287/3333）、App 用 `InputConsumer` 读（770）→ 回 FINISHED（501）。**

### 1.4 总览图

```mermaid
graph LR
    WMS["WMS addWindow 行1716"]
    WS["WindowState 行2869"]
    IMS["InputManagerService 行784"]
    ID["InputDispatcher 行5501"]
    SP["socketpair 行361"]
    PUB["InputPublisher 行3287"]
    CON["InputConsumer 行770"]
    APP["App ViewRootImpl"]
    WMS --> WS
    WS --> IMS
    IMS --> ID
    ID --> SP
    SP --> PUB
    SP --> CON
    CON --> APP
    APP -->|FINISHED 行501| PUB
```

**评述**：三个边界——① system_server 内 WMS→IMS→InputDispatcher（Binder）；② native 内 `InputChannel` 持 fd，dispatcher 侧包 `InputPublisher`，App 侧包 `InputConsumer`；③ 跨进程：fd 经 Parcel（行 483/492），事件经 socket（行 394/789）。

---

## 2. 核心代码剖析

### 2.1 知识点一：socketpair 建立一对通道

`frameworks/native/libs/input/InputTransport.cpp`

```cpp
// 行 357-386（InputChannel::openInputChannelPair）
status_t InputChannel::openInputChannelPair(const std::string& name,
                                            std::unique_ptr<InputChannel>& outServerChannel,
                                            std::unique_ptr<InputChannel>& outClientChannel) {
    int sockets[2];
    if (socketpair(AF_UNIX, SOCK_SEQPACKET, 0, sockets)) {                   // 361：核心调用
        status_t result = -errno;
        ALOGE("channel '%s' ~ Could not create socket pair. errno=%s(%d)",
              name.c_str(), strerror(errno), errno);
        outServerChannel.reset();
        outClientChannel.reset();
        return result;
    }
    int bufferSize = SOCKET_BUFFER_SIZE;
    setsockopt(sockets[0], SOL_SOCKET, SO_SNDBUF, &bufferSize, sizeof(bufferSize)); // 371
    setsockopt(sockets[0], SOL_SOCKET, SO_RCVBUF, &bufferSize, sizeof(bufferSize));
    setsockopt(sockets[1], SOL_SOCKET, SO_SNDBUF, &bufferSize, sizeof(bufferSize));
    setsockopt(sockets[1], SOL_SOCKET, SO_RCVBUF, &bufferSize, sizeof(bufferSize));
    sp<IBinder> token = new BBinder();                                      // 376：共享 token
    std::string serverChannelName = name + " (server)";                     // 378
    android::base::unique_fd serverFd(sockets[0]);                          // 379
    outServerChannel = InputChannel::create(serverChannelName, std::move(serverFd), token);
    std::string clientChannelName = name + " (client)";                     // 382
    android::base::unique_fd clientFd(sockets[1]);                          // 383
    outClientChannel = InputChannel::create(clientChannelName, std::move(clientFd), token);
    return OK;                                                              // 385
}
```

**讲解**：① `AF_UNIX` + `SOCK_SEQPACKET`（行 361）保留消息边界；② 两端设置 `SO_SNDBUF`/`SO_RCVBUF`（行 370-374）；③ 行 376 的 `BBinder` 是 05 专题 `FocusResolver` 追踪的 token；④ 行 378-384 用 `(server)`/`(client)` 命名，方便 `dumpsys input`；⑤ `InputChannel::create`（`InputTransport.h` 行 239）封装 fd 与 token。

```mermaid
flowchart TD
    A["openInputChannelPair 行357"] --> B["socketpair 行361"]
    B -->|失败| C["reset 并返回错误"]
    B -->|成功| D["设置两端缓冲 行370"]
    D --> E["创建 BBinder token 行376"]
    E --> F["server fd0 行379"]
    E --> G["client fd1 行383"]
```

### 2.2 知识点二：Java 层 InputChannel 与 JNI 桥

`frameworks/base/core/java/android/view/InputChannel.java`

```java
// 行 35/59/61/109-124（Java 层壳与 openInputChannelPair）
public final class InputChannel implements Parcelable {                    // 35
    private long mPtr; // used by native code                               // 59
    private static native long[] nativeOpenInputChannelPair(String name);   // 61
    public static InputChannel[] openInputChannelPair(String name) {        // 109
        if (name == null) throw new IllegalArgumentException("name must not be null");
        InputChannel channels[] = new InputChannel[2];                     // 117
        long[] nativeChannels = nativeOpenInputChannelPair(name);          // 118：进入 JNI
        for (int i = 0; i < 2; i++) {
            channels[i] = new InputChannel();                              // 120
            channels[i].setNativeInputChannel(nativeChannels[i]);          // 121：绑定 native 指针
        }
        return channels;                                                   // 123
    }
```

`frameworks/base/core/jni/android_view_InputChannel.cpp`

```cpp
// 行 143-177（JNI nativeOpenInputChannelPair）
static jlongArray android_view_InputChannel_nativeOpenInputChannelPair(JNIEnv* env,
        jclass clazz, jstring nameObj) {
    ScopedUtfChars nameChars(env, nameObj);
    std::string name = nameChars.c_str();                                  // 146
    std::unique_ptr<InputChannel> serverChannel;
    std::unique_ptr<InputChannel> clientChannel;
    status_t result = InputChannel::openInputChannelPair(name, serverChannel, clientChannel); // 150
    if (result) {
        jniThrowRuntimeException(env, "Could not open input channel pair");
        return nullptr;                                                    // 152-157
    }
    jlongArray channelPair = env->NewLongArray(2);                         // 159
    jlong* outArray = env->GetLongArrayElements(channelPair, 0);           // 164
    outArray[0] = android_view_InputChannel_createInputChannel(env, std::move(serverChannel)); // 165
    outArray[1] = android_view_InputChannel_createInputChannel(env, std::move(clientChannel)); // 170
    env->ReleaseLongArrayElements(channelPair, outArray, 0);               // 174
    return channelPair;                                                    // 176
}
```

**讲解**：① Java `InputChannel` 只是 native 指针的壳，`setNativeInputChannel`（行 87-99）用 `NativeAllocationRegistry` 注册回收（行 97）；② 行 118 调 native 返回 `long[2]`；③ JNI 行 150 调 2.1 的函数，行 165/170 包成 `NativeInputChannel` 返回指针；④ JNI 注册表在行 283-298。

| Java 方法 | 行号 | JNI 实现 | JNI 行号 |
|---|---|---|---|
| `openInputChannelPair` | 109 | `nativeOpenInputChannelPair` | 143 |
| `readFromParcel` | 180 | `nativeReadFromParcel` | 200 |
| `writeToParcel` | 191 | `nativeWriteToParcel` | 216 |
| `dispose` | 140 | `nativeDispose` | 191 |

### 2.3 知识点三：native 两处创建点

`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`

```cpp
// 行 5501-5534（createInputChannel：窗口通道）
Result<std::unique_ptr<InputChannel>> InputDispatcher::createInputChannel(const std::string& name) {
    std::unique_ptr<InputChannel> serverChannel;
    std::unique_ptr<InputChannel> clientChannel;
    status_t result = InputChannel::openInputChannelPair(name, serverChannel, clientChannel); // 5508
    if (result) return base::Error(result) << "Failed to open input channel pair ...";
    { // acquire lock
        std::scoped_lock _l(mLock);                                        // 5515
        const sp<IBinder>& token = serverChannel->getConnectionToken();    // 5516
        int fd = serverChannel->getFd();                                   // 5517
        sp<Connection> connection =
                new Connection(std::move(serverChannel), false /*monitor*/, mIdGenerator); // 5519
        mConnectionsByToken.emplace(token, connection);                    // 5524
        std::function<int(int events)> callback = std::bind(
                &InputDispatcher::handleReceiveCallback, this,
                std::placeholders::_1, token);                             // 5526-5527
        mLooper->addFd(fd, 0, ALOOPER_EVENT_INPUT,
                       new LooperEventCallback(callback), nullptr);       // 5529
    }
    mLooper->wake();                                                       // 5533
    return clientChannel;                                                  // 5534：返回 client 端
}
```

**讲解**：① 行 5508 直接调 `InputChannel::openInputChannelPair`；② 行 5519 创建 `Connection(..., false /*monitor*/)`，行 5524 用 token 建索引，行 5526-5529 把 server fd 注册到 `mLooper`，回调 `handleReceiveCallback`（App 的 FINISHED）；③ 行 5534 只返回 client 端。

**对照**：`createInputMonitor`（行 5537）在行 5542 调**文件内包装函数** `openInputChannelPair`（行 366-373），后者内部再调 `InputChannel::openInputChannelPair`（行 369）并把 server 从 `unique_ptr` 转 `shared_ptr`（行 371）；`Connection` 用 `true /*monitor*/`（行 5555）。这就是行 5508 与 5542 的准确区别。

```mermaid
flowchart TD
    A["createInputChannel 行5501"] --> B["InputChannel openPair 行5508"]
    C["createInputMonitor 行5537"] --> D["包装函数 行5542 到 行366"]
    D --> E["转 shared_ptr 行371"]
    B --> F["Connection monitor false 行5519"]
    E --> G["Connection monitor true 行5555"]
    F --> H["token 索引 行5524"]
    G --> H
    H --> I["注册 mLooper 行5529"]
```

### 2.4 知识点四：WMS.addWindow 回传 client 端

`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`

```java
// 行 1713-1717（addWindow 中的通道回传判断）
final boolean openInputChannels = (outInputChannel != null
        && (attrs.inputFeatures & INPUT_FEATURE_NO_INPUT_CHANNEL) == 0);   // 1713-1714
if  (openInputChannels) {
    win.openInputChannel(outInputChannel);                                  // 1716：关键回传
}
```

`frameworks/base/services/core/java/com/android/server/wm/WindowState.java`

```java
// 行 2869-2885（WindowState.openInputChannel）
void openInputChannel(InputChannel outInputChannel) {
    if (mInputChannel != null) {
        throw new IllegalStateException("Window already has an input channel."); // 2870-2872
    }
    String name = getName();                                                // 2873
    mInputChannel = mWmService.mInputManager.createInputChannel(name);      // 2874：拿 server 端
    mInputChannelToken = mInputChannel.getToken();                          // 2875
    mInputWindowHandle.setToken(mInputChannelToken);                        // 2876
    mWmService.mInputToWindowMap.put(mInputChannelToken, this);             // 2877：反查表
    if (outInputChannel != null) {
        mInputChannel.copyTo(outInputChannel);                              // 2879：写回 App out 参数
    } else {
        mDeadWindowEventReceiver = new DeadWindowEventReceiver(mInputChannel); // 2884
    }
}
```

**讲解**：① 双条件（行 1713-1714）：提供 `outInputChannel` 且无 `INPUT_FEATURE_NO_INPUT_CHANNEL`；② 行 2874 拿 server 端，`mInputChannelToken`（行 2875）是 05 专题 `FocusResolver` 追踪的 token；③ 行 2877 `mInputToWindowMap` 是 token→WindowState 反查表；④ 行 2879 `copyTo` 把同一通道 dup 一份写进 App 的 out 参数；⑤ IMS `createInputChannel`（行 784）调 `mNative.createInputChannel(name)`（行 785）转发到 native 行 5501。

```mermaid
sequenceDiagram
    participant APP as App 进程
    participant WMS as WindowManagerService
    participant WS as WindowState
    participant ID as InputDispatcher
    APP->>WMS: addWindow 带 outInputChannel
    WMS->>WS: openInputChannel 行1716
    WS->>ID: createInputChannel 行2874 经 IMS 行785
    ID-->>WS: server 端 channel
    WS->>WS: 存 token 与反查表 行2875 至 2877
    WS->>APP: copyTo outInputChannel 行2879
```

### 2.5 知识点五：Binder Parcel 传递 fd

`frameworks/native/libs/input/InputTransport.cpp`

```cpp
// 行 477-493（writeToParcel / readFromParcel）
status_t InputChannel::writeToParcel(android::Parcel* parcel) const {
    if (parcel == nullptr) {
        ALOGE("%s: Null parcel", __func__);
        return BAD_VALUE;                                                   // 478-481
    }
    return parcel->writeStrongBinder(mToken)                               // 482：共享 token
            ?: parcel->writeUtf8AsUtf16(mName)                              // 483：名字
            ?: parcel->writeUniqueFileDescriptor(mFd);                     // 483：fd 跨进程安装
}

status_t InputChannel::readFromParcel(const android::Parcel* parcel) {
    if (parcel == nullptr) return BAD_VALUE;                                // 487-490
    mToken = parcel->readStrongBinder();                                    // 491
    return parcel->readUtf8FromUtf16(&mName)                                // 492
            ?: parcel->readUniqueFileDescriptor(&mFd);                     // 492：接收端 fd
}
```

`frameworks/base/core/jni/android_view_InputChannel.cpp`

```cpp
// 行 200-216（JNI Parcel 读写，节选）
static jlong android_view_InputChannel_nativeReadFromParcel(JNIEnv* env, jobject obj,
        jobject parcelObj) {
    Parcel* parcel = parcelForJavaObject(env, parcelObj);                   // 202
    if (parcel) {
        bool isInitialized = parcel->readInt32();                          // 204：标志位
        if (isInitialized) {
            std::unique_ptr<InputChannel> inputChannel = std::make_unique<InputChannel>();
            inputChannel->readFromParcel(parcel);                           // 207 → native 486
            NativeInputChannel* nativeInputChannel =
                    new NativeInputChannel(std::move(inputChannel));        // 208-209
            return reinterpret_cast<jlong>(nativeInputChannel);             // 210
        }
    }
    return 0;
}
```

**讲解**：① `writeUniqueFileDescriptor`（行 483）不是传整数 fd，而是让 Binder 驱动在接收进程安装指向同一 socket 端点的新 fd——这是 client 端能在 App 进程收发事件的根本原因；② `mToken` 经 `writeStrongBinder`（行 482）传递，两端 token 相同；③ JNI 行 204/230 先读写 `initialized` 标志，再调 native 读写；④ Java `writeToParcel`（`InputChannel.java` 行 191）在 `PARCELABLE_WRITE_RETURN_VALUE` 时 `dispose()`（行 198-200）。

| 传递内容 | 写入 | 行号 | 读取 | 行号 |
|---|---|---|---|---|
| 初始化标志 | `writeInt32(1)` | JNI 230 | `readInt32` | JNI 204 |
| 共享 token | `writeStrongBinder` | 482 | `readStrongBinder` | 491 |
| socket fd | `writeUniqueFileDescriptor` | 483 | `readUniqueFileDescriptor` | 492 |

### 2.6 知识点六：InputPublisher 发布事件

`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`

```cpp
// 行 3260-3295（startDispatchCycleLocked 的 KEY 分支）
void InputDispatcher::startDispatchCycleLocked(nsecs_t currentTime,
                                               const sp<Connection>& connection) {
    if (ATRACE_ENABLED()) {
        std::string message = StringPrintf("startDispatchCycleLocked(inputChannel=%s)",
                                           connection->getInputChannelName().c_str());
        ATRACE_NAME(message.c_str());                                      // 3262-3265
    }
    while (connection->status == Connection::Status::NORMAL &&
           !connection->outboundQueue.empty()) {
        DispatchEntry* dispatchEntry = connection->outboundQueue.front();  // 3272
        dispatchEntry->deliveryTime = currentTime;
        const std::chrono::nanoseconds timeout = getDispatchingTimeoutLocked(connection);
        dispatchEntry->timeoutTime = currentTime + timeout.count();        // 3274-3275
        status_t status;
        const EventEntry& eventEntry = *(dispatchEntry->eventEntry);
        switch (eventEntry.type) {
            case EventEntry::Type::KEY: {
                const KeyEntry& keyEntry = static_cast<const KeyEntry&>(eventEntry);
                std::array<uint8_t, 32> hmac = getSignature(keyEntry, *dispatchEntry); // 3283
                status = connection->inputPublisher
                                 .publishKeyEvent(dispatchEntry->seq, ...); // 3286-3294
                break;
            }
```

`frameworks/native/libs/input/InputTransport.cpp`

```cpp
// 行 388-405（InputChannel::sendMessage：写 socket）
status_t InputChannel::sendMessage(const InputMessage* msg) {
    const size_t msgLength = msg->size();                                  // 389
    InputMessage cleanMsg;
    msg->getSanitizedCopy(&cleanMsg);                                      // 391：清理未初始化字段
    ssize_t nWrite;
    do {
        nWrite = ::send(getFd(), &cleanMsg, msgLength, MSG_DONTWAIT | MSG_NOSIGNAL); // 394
    } while (nWrite == -1 && errno == EINTR);
    if (nWrite < 0) {
        int error = errno;
        ...
        if (error == EAGAIN || error == EWOULDBLOCK) return WOULD_BLOCK;   // 403-404
    }
```

**讲解**：① 行 3271-3275 从 `outboundQueue` 取队首，设 `deliveryTime` 与 `timeoutTime`（ANR 起点）；② 行 3283 计算 `hmac` 供 App 校验；③ 行 3287 `publishKeyEvent`、行 3333 `publishMotionEvent`，都走 `mChannel->sendMessage(&msg)`（`InputTransport.cpp` 行 563/646）；④ 行 394 用 `MSG_DONTWAIT | MSG_NOSIGNAL` 非阻塞写，满时返回 `WOULD_BLOCK`（行 403-404）；⑤ `publishMotionEvent`（行 566）`msg.header.type = MOTION`（行 608）、`seq`（行 609）。

```mermaid
flowchart TD
    A["startDispatchCycleLocked 行3260"] --> B["取队首 行3272"]
    B --> C["设 timeoutTime 行3275"]
    C --> D{"事件类型"}
    D -->|KEY| E["publishKeyEvent 行3287"]
    D -->|MOTION| F["publishMotionEvent 行3333"]
    E --> G["sendMessage 行388"]
    F --> G
    G --> H["send fd 行394"]
    H --> I{"成功"}
    I -->|是| J["等 FINISHED"]
    I -->|EAGAIN| K["WOULD_BLOCK 行404"]
```

### 2.7 知识点七：InputConsumer 消费与 FINISHED 握手

`frameworks/native/include/input/InputTransport.h`

```cpp
// 行 456-501（InputConsumer 接口与 consume 语义）
class InputConsumer {                                                       // 456
public:
    explicit InputConsumer(const std::shared_ptr<InputChannel>& channel);   // 459
    ~InputConsumer();
    inline std::shared_ptr<InputChannel> getChannel() { return mChannel; }  // 465
    /* Consumes an input event ... Tries to combine a series of move events into larger batches.
     * If consumeBatches is false, then defers consuming pending batched events ...
     * The frameTime parameter specifies the time when the current display frame started rendering
     * Returns WOULD_BLOCK if there is no event present. */
    status_t consume(InputEventFactoryInterface* factory, bool consumeBatches, nsecs_t frameTime,
                     uint32_t* outSeq, InputEvent** outEvent);              // 490-491
    status_t sendFinishedSignal(uint32_t seq, bool handled);                // 501
```

`frameworks/native/libs/input/InputTransport.cpp`

```cpp
// 行 770-805（InputConsumer::consume：读 socket 并构造事件）
status_t InputConsumer::consume(InputEventFactoryInterface* factory, bool consumeBatches,
                                nsecs_t frameTime, uint32_t* outSeq, InputEvent** outEvent) {
    *outSeq = 0;
    *outEvent = nullptr;                                                    // 777-778
    while (!*outEvent) {                                                    // 782
        if (mMsgDeferred) {
            mMsgDeferred = false;                                           // 786：用上轮缓存
        } else {
            status_t result = mChannel->receiveMessage(&mMsg);              // 789：读 socket
            if (result == OK) {
                mConsumeTimes.emplace(mMsg.header.seq, systemTime(SYSTEM_TIME_MONOTONIC)); // 791
            }
            if (result) {
                if (consumeBatches || result != WOULD_BLOCK) {
                    result = consumeBatch(factory, frameTime, outSeq, outEvent); // 796
                    if (*outEvent) break;                                   // 797-803
                }
                return result;                                              // 805
            }
        }
        switch (mMsg.header.type) {                                         // 809
            case InputMessage::Type::KEY: {
                KeyEvent* keyEvent = factory->createKeyEvent();             // 811
                initializeKeyEvent(keyEvent, &mMsg);                        // 814
                *outSeq = mMsg.header.seq;                                  // 815
                *outEvent = keyEvent;                                       // 816
                break;
            }
```

```cpp
// 行 716-732（InputPublisher::receiveConsumerResponse：接收回执）
android::base::Result<InputPublisher::ConsumerResponse>
InputPublisher::receiveConsumerResponse() {
    InputMessage msg;
    status_t result = mChannel->receiveMessage(&msg);                      // 722
    if (result) return android::base::Error(result);
    if (msg.header.type == InputMessage::Type::FINISHED) {                 // 726
        return Finished{ .seq = msg.header.seq,
                .handled = msg.body.finished.handled,                      // 729
                .consumeTime = msg.body.finished.consumeTime };             // 730
    }
}
```

**讲解**：① 行 789 调 `receiveMessage`（`InputTransport.cpp` 行 427）读 socket；② `mMsgDeferred`（行 783-786）缓存消息配合 batch；③ 行 811-816 通过 `factory->createKeyEvent()` 构造事件并回填 `seq`；④ `sendFinishedSignal`（头文件行 501）由 App 回写，`handled` 告诉 dispatcher 是否被消费；⑤ 行 726 识别 FINISHED，取 `handled`（729）/`consumeTime`（730），是 ANR 与延迟统计输入。

> **本基线厂商定制**：`InputConsumer` 构造（`InputTransport.cpp` 行 748-754）含 `/// M: MTK_ARC @{` 标记，创建 `MTKArcDispatcher`（行 751），析构时释放（行 758-762）。

```mermaid
sequenceDiagram
    participant ID as InputDispatcher
    participant PUB as InputPublisher
    participant SK as socketpair
    participant CON as InputConsumer
    participant APP as App
    ID->>PUB: publishKeyEvent 行3287
    PUB->>SK: sendMessage 行394
    SK->>CON: receiveMessage 行789
    CON->>APP: outEvent 交上层
    APP->>CON: sendFinishedSignal 行501
    CON->>SK: 回写 FINISHED
    SK->>PUB: receiveConsumerResponse 行722
    PUB->>ID: handled 与 consumeTime
```

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 通道建立到首次事件（三进程视角）

```mermaid
sequenceDiagram
    participant APP as App 进程
    participant WMS as WMS system_server
    participant IMS as InputManagerService
    participant ID as InputDispatcher native
    participant SF as socketpair
    APP->>WMS: addWindow 带 outInputChannel
    WMS->>WMS: openInputChannels 判定 行1713
    WMS->>IMS: win.openInputChannel 行1716
    IMS->>ID: createInputChannel 行785
    ID->>SF: openInputChannelPair 行5508 到 行361
    SF-->>ID: server 与 client fd
    ID->>ID: Connection 与 token 索引 行5519 至 5524
    ID->>IMS: 返回 client 端 行5534
    WMS->>APP: copyTo outInputChannel 行2879
    APP->>APP: readFromParcel 行180 取得 fd
    ID->>SF: publishKeyEvent 行3287
    SF->>APP: consume 行789
```

> **注意**：server 端留 system_server（行 2874），App 拿 client 端（行 2879）。事件流向 server→client（fd0→fd1），FINISHED 走反方向。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. InputChannel 底层是什么？为什么不用 Binder 直接传事件？
**常考厂商**：华为 / 小米 / 字节跳动
**考点**：socketpair 与数据面/控制面分离。
**答案**：① 底层 `socketpair(AF_UNIX, SOCK_SEQPACKET, 0, sockets)`（`InputTransport.cpp` 行 361），保留消息边界；② Binder 用于 WMS→IMS 控制面，事件走 socket 数据面；③ `sendMessage` 非阻塞写（行 394），避免高频事件阻塞系统线程。
**加分项 / 追问**：为何不用 `SOCK_STREAM`？流套接字无消息边界，需额外分包；SEQPACKET 天然一条消息一条事件。

### Q2. 一对 InputChannel 怎么创建？三处创建点有何区别？
**常考厂商**：字节跳动 / 小米 / OPPO
**考点**：行 366/5508/5542。
**答案**：① 底层 `openInputChannelPair`（行 357），`createInputChannel` 行 5508 直接调用；② `createInputMonitor`（行 5537）行 5542 调文件内包装（行 366），后者内部再调底层（行 369）；③ `Connection.monitor` 标志：普通 false（行 5519），监视器 true（行 5555）。
**加分项 / 追问**：包装为何把 `unique_ptr` 转 `shared_ptr`（行 371）？monitor 通道要被 `Monitor` 与 `Connection` 同时持有。

### Q3. client 端 fd 怎么跨进程传到 App？
**常考厂商**：所有厂商（高频）
**考点**：Binder Parcel 的 fd 传递。
**答案**：① `writeToParcel`（行 477）用 `writeUniqueFileDescriptor(mFd)`（行 483）；② Binder 驱动在接收进程安装指向同一 socket 的新 fd；③ App 侧 `readFromParcel`（行 486）`readUniqueFileDescriptor`（行 492）还原；④ JNI 先读写 `initialized` 标志（行 204/230）。
**加分项 / 追问**：传的是整数 fd 吗？不是，整数 fd 只在进程内有意义，内核会在接收进程安装新 fd。

### Q4. WMS.addWindow 里通道怎么回传给 App？
**常考厂商**：华为 / OPPO / 车厂
**考点**：`outInputChannel` 与 `copyTo`。
**答案**：① 双条件（WMS 行 1713-1714）满足才调 `win.openInputChannel`（行 1716）；② `WindowState.openInputChannel`（行 2869）向 IMS 要 server 端（行 2874 → IMS 行 785），存 token（行 2875/2877）；③ `copyTo(outInputChannel)`（行 2879）dup 一份写回 App。
**加分项 / 追问**：server/client 分别在哪？server 留 system_server（行 2874），App 拿 client（行 2879）。

### Q5. JNI 文件在哪？本基线有什么路径差异？
**常考厂商**：小米 / 字节跳动
**考点**：纠正网文旧路径。
**答案**：① 本基线 JNI 是 `frameworks/base/core/jni/android_view_InputChannel.cpp`，**无** `com_android_server_input_InputChannel.cpp`；② `nativeOpenInputChannelPair`（行 143）调底层（行 150）；③ `InputTransport.h` 在 `frameworks/native/include/input/`。
**加分项 / 追问**：`mPtr` 是什么？`InputChannel.java` 行 59 的 native 指针，`setNativeInputChannel`（行 87-99）用 `NativeAllocationRegistry` 回收（行 97）。

### Q6. InputPublisher 和 InputConsumer 分别在哪个进程？
**常考厂商**：腾讯 / 阿里 / 字节跳动
**考点**：收发两端归属。
**答案**：① `InputPublisher` 在 dispatcher 侧，`startDispatchCycleLocked`（行 3260）行 3287/3333 调 publish；② `InputConsumer` 在 App 侧，`consume`（行 770）构造 `InputEvent`（行 811-816）；③ 二者共享一对 socket、token 相同（行 376）。
**加分项 / 追问**：`seq` 作用？写入 `msg.header.seq`（行 609），`consume` 回填 `outSeq`（行 815），FINISHED 按 seq 匹配。

### Q7. FINISHED 回执为什么重要？
**常考厂商**：小米 / OPPO / 荣耀
**考点**：消费确认与 ANR。
**答案**：① App 侧 `sendFinishedSignal`（`InputTransport.h` 行 501）回写 `handled`/`consumeTime`；② dispatcher 侧 `receiveConsumerResponse`（行 716）行 726 识别 FINISHED，取 `handled`（729）/`consumeTime`（730）；③ 未回执则按 `timeoutTime`（行 3275）判 ANR。
**加分项 / 追问**：TIMELINE 消息？行 734-739 携带 `GraphicsTimeline`，用于帧延迟统计。

### Q8. batch 消费与 consumeBatches 参数什么意思？
**常考厂商**：字节跳动 / 快手 / 腾讯
**考点**：批量事件。
**答案**：① `consume(factory, consumeBatches, frameTime, ...)`（头文件行 490）注释：false 时延后消费 pending batch，true 时 channel 耗尽即消费（`InputTransport.cpp` 行 795-796）；② `mMsgDeferred`（行 783-786）缓存消息；③ `consumeBatch`（行 796）把多个 MOVE 合成 batch。
**加分项 / 追问**：`frameTime` 哪来的？头文件行 479-480 注释：当前显示帧开始渲染的时间，由 App 侧 Choreographer 传入（见 07 专题）。

### Q9. 通道什么时候建立、什么时候关闭？
**常考厂商**：华为 / 车厂 / OPPO
**考点**：生命周期与回收。
**答案**：① 建立：addWindow → `openInputChannel`（WMS 行 1716）→ native `createInputChannel`（行 5501）；② Java `dispose()`（`InputChannel.java` 行 140）调 `nativeDispose`（JNI 行 191）；③ `WindowState` 死亡时 dispose（行 2909-2910）；④ `writeToParcel` 在 `PARCELABLE_WRITE_RETURN_VALUE` 时也 dispose（行 198-200）。
**加分项 / 追问**：不 dispose 会怎样？`NativeAllocationRegistry`（行 39-42）在 GC 时由 finalizer 回收（JNI 行 187-189）。

### Q10. 「事件发到 App 但 App 没收到」怎么排查？
**常考厂商**：字节跳动 / 快手 / 车厂
**考点**：通道链路定位。
**答案**：① 看通道是否建立：WMS 行 1713 条件与 `INPUT_FEATURE_NO_INPUT_CHANNEL`；② 看 server 注册：`mConnectionsByToken.emplace`（行 5524）/`addFd`（行 5529）；③ 看 client 回传：`copyTo`（行 2879）与 JNI `readFromParcel`（行 207）；④ 看写 socket：`sendMessage` 是否 `WOULD_BLOCK`（行 403-404）；⑤ `dumpsys input`。
**加分项 / 追问**：`DEAD_OBJECT` 说明什么？对端已关闭，App 可能已死——对应 `DeadWindowEventReceiver`（行 2884）。

---

## 5. 新手阅读指引

### 阶段一：建立通道坐标系（30 分钟）

#### 第 1 步：分清控制面与数据面
- **读什么**：本文 1.4 图 + `InputTransport.cpp` 行 357-386。
- **答案要点**：WMS→IMS 是控制面（Binder），事件走 socket 数据面；`socketpair` 在行 361。
- **自测**：两端共享什么？（`BBinder` token，行 376。）

#### 第 2 步：认识 InputChannel 三层包装
- **读什么**：`InputTransport.h` 行 237-260、`InputChannel.java` 行 35-61、`android_view_InputChannel.cpp` 行 143-177。
- **答案要点**：native 持 fd+token；Java 只持 `mPtr`；JNI 负责转换。
- **自测**：`mPtr` 是什么？（native 指针，行 59。）

### 阶段二：跟一次通道建立（1-2 小时）

#### 第 3 步：addWindow 回传
- **读什么**：`WindowManagerService.java` 行 1713-1717、`WindowState.java` 行 2869-2886、`InputManagerService.java` 行 784-785。
- **答案要点**：① 双条件（1713-1714）；② 拿 server 端（2874）；③ token 反查表（2877）；④ `copyTo`（2879）。
- **自测**：App 拿到哪一端？（client 端。）

#### 第 4 步：fd 跨进程
- **读什么**：`InputTransport.cpp` 行 477-493、JNI 行 200-232。
- **答案要点**：`writeUniqueFileDescriptor`（483）/`readUniqueFileDescriptor`（492）；`initialized` 标志（JNI 204/230）。
- **自测**：传的是整数 fd 吗？（不是，内核安装新 fd。）

### 阶段三：跟一次事件收发（1 小时）

#### 第 5 步：发布端
- **读什么**：`InputDispatcher.cpp` 行 3260-3295、3333；`InputTransport.cpp` 行 388-405、566-609。
- **答案要点**：① 取队首设超时（3272-3275）；② publish（3287/3333）；③ `sendMessage`（394）。
- **自测**：写满怎么办？（`WOULD_BLOCK`，行 403-404。）

#### 第 6 步：消费端与回执
- **读什么**：`InputTransport.cpp` 行 770-820、716-744；`InputTransport.h` 行 456-501。
- **答案要点**：① `consume`（770）读 socket（789）；② 构造 `InputEvent`（811-816）；③ `sendFinishedSignal`（501）；④ `receiveConsumerResponse`（722）。
- **自测**：`seq` 作用？（匹配事件与回执。）

### 阶段四：动手验证（30 分钟）

```bash
adb shell dumpsys input                          # 通道名与连接状态
adb shell dumpsys window windows                 # 窗口与 channel 关联
adb shell input keyevent KEYCODE_HOME            # 触发收发
adb shell atrace input --time=5                  # startDispatchCycleLocked 行3262
```


---

## 6. 边界说明

### 深入分析（强耦合的跨进程/Native 环节）

- **Binder 驱动传 fd**：`writeUniqueFileDescriptor`（行 483）内部在内核 Binder 驱动，本文只描述作用与调用点。
- **socketpair 内核对象**：`socketpair`（行 361）由内核创建，本文只描述外部语义。
- **NativeAllocationRegistry**：`InputChannel.java` 行 39-42 与 JNI finalizer（行 187-189）属 ART/native 桥边界。
- **InputDispatcher 主循环**：`startDispatchCycleLocked`（行 3260）由 `dispatchOnceInnerLocked`（行 3024/3723/3783/5821）调用，属 05 专题。

### 简要说明（弱相关）

- **MTK_ARC 定制**：`InputConsumer` 里的 `MTKArcDispatcher`（行 751/758-762），属厂商扩展。
- **InputMessage 结构**：定义于 `InputTransport.h` 行 100-227，本文只引用 `seq`/`FINISHED` 等字段。
- **DeadWindowEventReceiver**：`WindowState.java` 行 2884，属窗口生命周期专题。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 InputChannel 跨进程通道"]
    WMS["WMS addWindow"]
    WS["WindowState"]
    IMS["InputManagerService"]
    ID["InputDispatcher"]
    TR["InputTransport socketpair"]
    JNI["JNI 桥"]
    PUB["InputPublisher"]
    CON["InputConsumer"]
    APP["App ViewRootImpl"]
    WMS -->|openInputChannel 行1716| WS
    WS -->|createInputChannel 行2874| IMS
    IMS -->|mNative 行785| ID
    ID -->|openInputChannelPair 行5508| TR
    JNI -->|nativeOpenInputChannelPair 行143| TR
    TR --> PUB
    TR --> CON
    PUB --> ID
    CON --> APP
    APP -->|FINISHED 行501| PUB
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件（相对 AOSP 根） | 处理的主要业务 |
|---|---|---|---|
| WMS | addWindow 回传 client 端 | `.../wm/WindowManagerService.java` | 通道建立时机（行 1713-1717） |
| WindowState | 持有 server 端与 token | `.../wm/WindowState.java` | openInputChannel、copyTo（行 2869-2886） |
| InputManagerService | Java→native 桥 | `.../input/InputManagerService.java` | createInputChannel（行 784-785） |
| InputDispatcher | 创建连接与发布 | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` | 行 366/5501/5537/3260 |
| InputTransport | socketpair 与收发 | `frameworks/native/libs/input/InputTransport.cpp`、`include/input/InputTransport.h` | openPair、send/receive、consume |
| JNI 桥 | Java/native 指针互转 | `frameworks/base/core/jni/android_view_InputChannel.cpp` | 行 143/200/216/283 |
| App ViewRootImpl | 消费端宿主 | `frameworks/base/core/java/android/view/ViewRootImpl.java` | 接收与分发，见 07 专题 |

### 7.3 逐模块业务说明

**1. WMS —— 建立发起者。** addWindow 判断 `outInputChannel != null` 且无 `NO_INPUT_CHANNEL`（行 1713-1714），调 `win.openInputChannel`（行 1716）。**边界**：不创建 socket，只决定时机。

**2. WindowState —— server 端持有者。** 向 IMS 要通道（行 2874）、存 token 与反查表（行 2875-2877）、`copyTo` 回传（行 2879）。**边界**：不参与收发。

**3. InputManagerService —— 跨语言桥。** `createInputChannel`（行 784）调 `mNative.createInputChannel`（行 785）。**边界**：只转发。

**4. InputDispatcher —— server 端与发布者。** 建 socketpair（行 5508/5542）、注册 Connection 与 Looper（行 5519/5524/5529）、发布（行 3260/3287/3333）。**边界**：不管 App 怎么消费。

**7. App ViewRootImpl —— 消费端宿主。** 创建 `WindowInputEventReceiver`（见 07 专题）。**边界**：本文到 `InputConsumer::consume`（行 770）为止。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点与常见误解

1. **「InputChannel 是 Binder 对象」——不准确。** Java 是 Parcelable 壳（`InputChannel.java` 行 35），native 是 socket fd + token（`InputTransport.h` 行 237-260）。Binder 只传 fd。
2. **「两端各建一个 socket」——错。** 一次 `socketpair`（行 361）产出一对端点，共享 token（行 376）。
3. **「App 拿到 server 端」——错。** server 留 system_server（行 2874），App 拿 client（行 2879）。
4. **「行 5508 和 5542 是同一个调用」——不准确。** 5508 直接调底层，5542 调包装（行 366）再转调。
5. **「事件发出就完事」——错。** 必须等 FINISHED（行 501→722），否则 ANR。

### 8.3 版本差异与厂商痕迹（本基线现状）

- **JNI 路径**：本基线为 `android_view_InputChannel.cpp`，无 `com_android_server_input_InputChannel.cpp`。
- **`InputTransport.h` 位置**：`frameworks/native/include/input/InputTransport.h`。
- **MTK_ARC 定制**：`InputConsumer` 含 `/// M: MTK_ARC @{`（行 750/757），创建 `MTKArcDispatcher`（行 751）。
- **`writeUtf8AsUtf16`**：行 483 使用较新字符串编码 API。

### 8.4 面试陷阱速查

- 衔接：目标选择在 `ims/05_focus_target`；App 消费见 `ims/07_app_receive`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
