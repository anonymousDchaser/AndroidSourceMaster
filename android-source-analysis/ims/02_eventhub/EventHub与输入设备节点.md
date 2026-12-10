# EventHub 与输入设备节点（功能 02）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录
> 核心文件：`frameworks/native/services/inputflinger/reader/EventHub.cpp`、
> `frameworks/native/services/inputflinger/reader/include/EventHub.h`、
> `frameworks/native/services/inputflinger/reader/InputReaderFactory.cpp`。
> 所有行号均来自真实 Grep/Read；`/dev/input` 驱动内部不在本文范围，只讲 EventHub 侧的 Linux 接口。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**EventHub 是 Android 输入系统唯一的「原始事件源」**：它把内核 evdev 节点（`/dev/input/event*`）上的 `struct input_event` 读出来，转成统一的 `RawEvent`，并向上层 `InputReader` 屏蔽设备热插拔、多设备 fd 管理与内核唤醒锁细节。

`EventHub` 由 `createInputReader`（InputReaderFactory.cpp 行 23-26）在 `make_unique<InputReader>` 的同一表达式里创建（行 25），由 `InputReader` 独占持有，构造发生在 `NativeInputManager` 构造阶段（01 篇 2.5）。

### 1.2 为什么（Why）

1. **为什么用 epoll 而不是逐设备轮询**：一个 epoll fd 同时监听所有输入设备 fd、inotify fd 与唤醒管道（EventHub.cpp 行 714、733、1855），单线程即可高效等待任意设备就绪，避免 N 个设备的 N 次阻塞读。
2. **为什么需要 inotify**：`/dev/input` 下的节点由内核按需创建/删除。EventHub 在构造时 `inotify_add_watch`（行 753、759）监听 `IN_DELETE | IN_CREATE`，热插拔后重新扫描，而不是开机扫一次就固定。
3. **为什么用 EPOLLWAKEUP**：行 711-715 与 1850-1855 都带 `EPOLLWAKEUP`，行 1746-1752 的注释说明——驱动有未读事件时持内核唤醒锁，epoll 在读取期间续住该锁，**保证事件处理完之前系统不休眠**。
4. **为什么合成事件（DEVICE_ADDED 等）混进 RawEvent 流**：让 `InputReader` 用**同一条循环**处理「设备变化」和「数据事件」，无需单独的回调通道。`FIRST_SYNTHETIC_EVENT = DEVICE_ADDED`（EventHub.h 行 239）就是区分两类事件的阈值。
5. **为什么用唤醒管道**：`InputReader::start()` 的唤醒函数就是 `mEventHub->wake()`（InputReader.cpp 行 68）；`wake()` 往管道写 1 字节（EventHub.cpp 行 1805），让阻塞在 `epoll_wait` 的 reader 立即返回，响应配置变化。
6. **为什么时间戳用内核时间**：`processEventTimestamp`（行 177-193）用 `input_event.time` 而非当前时间，注释 178-188 说明这样下游能算出「事件入队到派发」的真实延迟，且 evdev 的 `ktime_get_ts()` 与 `CLOCK_MONOTONIC` 同一时基。

### 1.3 怎么做（How）

一句话：**构造期创建 epoll + inotify + 唤醒管道 → 首次 `getEvents` 扫描 `/dev/input` 并合成 `DEVICE_ADDED`/`FINISHED_DEVICE_SCAN` → 稳态用 `epoll_wait` 等待设备 fd / inotify / 唤醒管道 → 把 `input_event` 转成 `RawEvent` 批量返回 → 设备变化时再次合成事件并重新扫描**。

### 1.4 总体结构图

```mermaid
graph TD
    EV["内核 evdev 节点 /dev/input event 星号"]
    EH["EventHub 本模块"]
    EP["epoll fd 行687"]
    IN["inotify fd 行690"]
    WP["唤醒管道 行717"]
    RB["RawEvent 缓冲区"]
    IR["InputReader 行103 调 getEvents"]
    EV -->|"read input_event"| EH
    EH --> EP
    EH --> IN
    EH --> WP
    EH --> RB
    RB --> IR
    IR -->|"wake 行1800"| WP
```

**知识点评述**：EventHub 是**被动数据源**——它不主动起线程，只在 `InputReader` 线程调用 `getEvents` 时工作。`getEvents` 内部可能阻塞在 `epoll_wait`（行 1760），所以需要外部通过唤醒管道打断。

---

## 2. 核心代码剖析

### 2.1 构造函数：三类 fd 一次就绪

`frameworks/native/services/inputflinger/reader/EventHub.cpp`

```cpp
// 行 675-736（节选）
EventHub::EventHub(void)
      : mBuiltInKeyboardId(NO_BUILT_IN_KEYBOARD),
        mNextDeviceId(1),
        mNeedToSendFinishedDeviceScan(false),
        mNeedToReopenDevices(false),
        mNeedToScanDevices(true),                          // 681：首次必须扫描
        mPendingEventCount(0), mPendingEventIndex(0), mPendingINotify(false) {
    ensureProcessCanBlockSuspend();                        // 685
    mEpollFd = epoll_create1(EPOLL_CLOEXEC);                // 687
    LOG_ALWAYS_FATAL_IF(mEpollFd < 0, ...);
    mINotifyFd = inotify_init1(IN_CLOEXEC);                 // 690
    if (std::filesystem::exists(DEVICE_INPUT_PATH, errorCode)) {
        addDeviceInputInotify();                           // 695：监听 /dev/input
    } else {
        addDeviceInotify();                                // 697：监听 /dev 本身
    }
    struct epoll_event eventItem = {};
    eventItem.events = EPOLLIN | EPOLLWAKEUP;               // 712
    eventItem.data.fd = mINotifyFd;
    epoll_ctl(mEpollFd, EPOLL_CTL_ADD, mINotifyFd, &eventItem); // 714
    int wakeFds[2];
    pipe2(wakeFds, O_CLOEXEC);                             // 718：唤醒管道
    mWakeReadPipeFd = wakeFds[0];
    mWakeWritePipeFd = wakeFds[1];
    fcntl(mWakeReadPipeFd, F_SETFL, O_NONBLOCK);            // 724：读端非阻塞
    eventItem.data.fd = mWakeReadPipeFd;
    epoll_ctl(mEpollFd, EPOLL_CTL_ADD, mWakeReadPipeFd, &eventItem); // 733
}
```

**逐段讲解**：构造做了三件事——① `epoll_create1`（行 687）建主等待集合；② `inotify_init1` + `inotify_add_watch`（行 690、695/697）监听设备节点增删；③ `pipe2`（行 718）建唤醒管道，读端设非阻塞（行 724）后加入 epoll（行 733）。`mNeedToScanDevices = true`（行 681）保证第一次 `getEvents` 一定扫描。注意 `DEVICE_INPUT_PATH = "/dev/input"`、`DEVICE_PATH = "/dev"`（行 68、70）；开发板可能没有 `/dev/input`，所以有 else 分支监听 `/dev` 本身。

| 资源 | 创建行 | 作用 | 唤醒源 |
|---|---|---|---|
| `mEpollFd` | 687 | 统一等待集合 | — |
| `mINotifyFd` | 690 + 753/759 | 设备节点增删 | 是 |
| `mWakeReadPipeFd` | 718 + 733 | 接收外部 wake | 是 |
| 设备 fd | openDeviceLocked 1947 | 读 `input_event` | 是 |

### 2.2 RawEvent：统一的数据契约

`frameworks/native/services/inputflinger/reader/include/EventHub.h`

```cpp
// 行 52-64
/*
 * A raw event as retrieved from the EventHub.
 */
struct RawEvent {
    nsecs_t when;                 // 事件真实发生时间（内核时间戳）
    nsecs_t readTime;             // EventHub 读取时间，仅 input 事件有效
    int32_t deviceId;
    int32_t type;
    int32_t code;
    int32_t value;
};
// 行 229-240：合成事件常量
enum {
    DEVICE_ADDED = 0x10000000,           // 232
    DEVICE_REMOVED = 0x20000000,         // 234
    FINISHED_DEVICE_SCAN = 0x30000000,   // 237
    FIRST_SYNTHETIC_EVENT = DEVICE_ADDED,// 239：区分真实/合成事件的阈值
};
```

**逐段讲解**：`RawEvent` 是 EventHub 与 InputReader 之间的唯一数据契约（行 54-64）。`when` 取内核事件时间戳，`readTime` 是读取时刻——两者之差可用于计算 EventHub 侧的排队延迟（注释 57-58 明确说合成事件的 `readTime` 未定义）。合成事件用 `0x1/0x2/0x30000000` 三段高位值，与内核 `input_event.type`（EV_KEY=0x01、EV_ABS=0x03 等小值）不会冲突；`FIRST_SYNTHETIC_EVENT`（行 239）让 `InputReader::processEventsLocked` 一行判断就能分流（03 篇 2.x）。

| 字段 | 来源 | 语义 |
|---|---|---|
| `when` | `processEventTimestamp(iev)`（行 1699） | 事件入队时刻（内核时间） |
| `readTime` | `systemTime(MONOTONIC)`（行 1700） | EventHub 读取时刻 |
| `deviceId` | `device->id`（行 1694/1701） | EventHub 分配的设备号 |
| `type/code/value` | `iev.type/code/value`（行 1702-1704） | evdev 原始三元组 |

### 2.3 getEvents：一次调用，三类输出

`frameworks/native/services/inputflinger/reader/EventHub.cpp`

```cpp
// 行 1533-1543：真实签名与入口
size_t EventHub::getEvents(int timeoutMillis, RawEvent* buffer, size_t bufferSize) {
    ALOG_ASSERT(bufferSize >= 1);
    std::scoped_lock _l(mLock);
    struct input_event readBuffer[bufferSize];             // 1538：按容量分配读缓冲
    RawEvent* event = buffer;
    size_t capacity = bufferSize;
    bool awoken = false;
    for (;;) {
        nsecs_t now = systemTime(SYSTEM_TIME_MONOTONIC);
// 行 1547-1555：需要重开时先关闭并提前返回
        if (mNeedToReopenDevices) {
            mNeedToReopenDevices = false;
            closeAllDevicesLocked();
            mNeedToScanDevices = true;
            break;                                         // 1554
        }
// 行 1574-1578：首次扫描
        if (mNeedToScanDevices) {
            mNeedToScanDevices = false;
            scanDevicesLocked();                           // 1576
            mNeedToSendFinishedDeviceScan = true;
        }
// 行 1580-1587：把新设备转成 DEVICE_ADDED 合成事件
        while (!mOpeningDevices.empty()) {
            std::unique_ptr<Device> device = std::move(*mOpeningDevices.rbegin());
            mOpeningDevices.pop_back();
            event->when = now;
            event->deviceId = device->id == mBuiltInKeyboardId ? 0 : device->id;
            event->type = DEVICE_ADDED;                    // 1586
            event += 1;
            ...
        }
// 行 1610-1618：扫描结束标记
        if (mNeedToSendFinishedDeviceScan) {
            event->when = now;
            event->type = FINISHED_DEVICE_SCAN;            // 1613
            event += 1;
            mNeedToSendFinishedDeviceScan = false;
        }
```

**逐段讲解**：`getEvents` 的真实签名是 `size_t EventHub::getEvents(int timeoutMillis, RawEvent* buffer, size_t bufferSize)`（行 1533）——**不是网上常见的 `const RawEvent*` 或返回 `ssize_t` 版本**。它在持有 `mLock` 的情况下进入 `for(;;)` 循环（行 1543），每次循环按固定优先级产出三类内容：重开请求（1547）、设备移除（1558-1572）、首次扫描（1574）、设备添加（1580）、扫描结束标记（1610）。`DEVICE_ADDED` 的 deviceId 对内置键盘做特殊处理（行 1585 映射为 0），避免与保留 ID 冲突。

```mermaid
flowchart TD
    A["getEvents 行1533 持锁"] --> B{"mNeedToReopenDevices"}
    B -->|是| C["关闭全部设备并 break 行1552"]
    B -->|否| D{"mNeedToScanDevices"}
    D -->|是| E["scanDevicesLocked 行1576"]
    E --> F["合成 DEVICE_ADDED 行1586"]
    F --> G["合成 FINISHED_DEVICE_SCAN 行1613"]
    D -->|否| H["处理 epoll 事件 行1622"]
    G --> H
    H --> I{"有事件或 awoken"}
    I -->|是| J["返回 event 减 buffer"]
    I -->|否| K["epoll_wait 行1760"]
    K --> H
```

### 2.4 epoll 事件处理：从 `input_event` 到 `RawEvent`

`frameworks/native/services/inputflinger/reader/EventHub.cpp`

```cpp
// 行 1622-1655：pending 事件分派
while (mPendingEventIndex < mPendingEventCount) {
    const struct epoll_event& eventItem = mPendingEventItems[mPendingEventIndex++];
    if (eventItem.data.fd == mINotifyFd) {
        if (eventItem.events & EPOLLIN) mPendingINotify = true;  // 1626
        continue;
    }
    if (eventItem.data.fd == mWakeReadPipeFd) {
        if (eventItem.events & EPOLLIN) {
            awoken = true;                                      // 1636
            char wakeReadBuffer[16];
            ssize_t nRead;
            do { nRead = read(mWakeReadPipeFd, wakeReadBuffer, sizeof(wakeReadBuffer)); }
            while ((nRead == -1 && errno == EINTR) || nRead == sizeof(wakeReadBuffer));
        }
        continue;
    }
    Device* device = getDeviceByFdLocked(eventItem.data.fd);    // 1649
    if (device == nullptr) { ... continue; }
// 行 1677-1714：读取 input_event 并转换
    if (eventItem.events & EPOLLIN) {
        int32_t readSize = read(device->fd, readBuffer,
                sizeof(struct input_event) * capacity);         // 1678-1679
        } else {
            int32_t deviceId = device->id == mBuiltInKeyboardId ? 0 : device->id;
            size_t count = size_t(readSize) / sizeof(struct input_event);
            for (size_t i = 0; i < count; i++) {
                struct input_event& iev = readBuffer[i];
                event->when = processEventTimestamp(iev);       // 1699
                event->readTime = systemTime(SYSTEM_TIME_MONOTONIC); // 1700
                event->deviceId = deviceId;
                event->type = iev.type;                         // 1702
                event->code = iev.code;
                event->value = iev.value;
                event += 1;
                capacity -= 1;
            }
        }
    }
}
```

**逐段讲解**：`mPendingEventItems` 里的 fd 分三类：inotify fd（行 1624，只置 `mPendingINotify` 标志，延后到行 1729 处理）、唤醒管道（行 1633，读空管道后置 `awoken`）、设备 fd（行 1649，通过 `getDeviceByFdLocked` 反查 `Device`）。真正的转换在 1697-1707：一次 `read` 可拿到多个 `input_event`（批量），逐个转成 `RawEvent`，`type/code/value` 原样拷贝（行 1702-1704）。容量耗尽时行 1708-1712 `mPendingEventIndex -= 1`，下次循环重读同一设备——**保证不丢事件**。

`processEventTimestamp`（行 177-193）用内核 `event.time.tv_sec/tv_usec`（行 190-191）打时；注释 178-188 说明 evdev 的 `ktime_get_ts()` 与 `CLOCK_MONOTONIC` 同基，能反映「事件入队时刻」而非「读到的时刻」。

| epoll fd 类型 | 处理行 | 动作 |
|---|---|---|
| `mINotifyFd` | 1624-1630 | 置 `mPendingINotify`，延后处理 |
| `mWakeReadPipeFd` | 1633-1647 | 读空管道，置 `awoken = true` |
| 设备 fd | 1649-1724 | `read` + `input_event` → `RawEvent` |
| video 设备 fd | 1656-1675 | `readAndQueueFrames`（V4L 触摸） |

### 2.5 openDeviceLocked：识别设备并分类

`frameworks/native/services/inputflinger/reader/EventHub.cpp`

```cpp
// 行 1932-1951（节选）
void EventHub::openDeviceLocked(const std::string& devicePath) {
    for (const auto& [deviceId, device] : mDevices) {
        if (device->path == devicePath) return;            // 1938：防重复注册
    }
    int fd = open(devicePath.c_str(), O_RDWR | O_CLOEXEC | O_NONBLOCK); // 1947
    if (fd < 0) { ALOGE("could not open %s, %s\n", ...); return; }
    InputDeviceIdentifier identifier;
    if (ioctl(fd, EVIOCGNAME(sizeof(buffer) - 1), &buffer) < 1) { ... }
    else { buffer[sizeof(buffer) - 1] = '\0'; identifier.name = buffer; } // 1960
    for (size_t i = 0; i < mExcludedDevices.size(); i++) {
        if (identifier.name == mExcludedDevices[i]) { close(fd); return; } // 1966-1969
    }
// 行 1982-1991：设备 ID 信息
    struct input_id inputId;
    ioctl(fd, EVIOCGID, &inputId);                         // 1983
    identifier.bus = inputId.bustype;
    identifier.product = inputId.product;
    identifier.vendor = inputId.vendor;
    identifier.version = inputId.version;
// 行 2013-2014：分配 Device
    int32_t deviceId = mNextDeviceId++;                    // 2013
    std::unique_ptr<Device> device = std::make_unique<Device>(fd, deviceId, devicePath, identifier);
    device->loadConfigurationLocked();                    // 2030：加载 .idc 配置
// 行 2053-2061：位掩码决定设备类别
    device->readDeviceBitMask(EVIOCGBIT(EV_KEY, 0), device->keyBitmask);
    device->readDeviceBitMask(EVIOCGBIT(EV_ABS, 0), device->absBitmask);
    ...
// 行 2231：注册进 epoll
    if (registerDeviceForEpollLocked(*device) != OK) { ... }
}
```

**逐段讲解**：`openDeviceLocked` 是设备识别的全过程：先用路径去重（行 1937-1941，注释说明 inotify 与 scan 可能同时发现同一节点），`open` 用 `O_NONBLOCK`（行 1947）以免无事件时阻塞；再用 `EVIOCGNAME`/`EVIOCGID`/`EVIOCGPHYS`/`EVIOCGUNIQ`（行 1956、1983、1994、2002）读取设备身份；`mExcludedDevices` 命中则跳过（行 1964-1970）；`mNextDeviceId++`（行 2013）分配 EventHub ID；`loadConfigurationLocked`（行 2030）加载 .idc；最后用 `EVIOCGBIT` 位掩码（行 2053-2061）判断类别。

```cpp
// 行 2063-2077（节选）：由位掩码推导 InputDeviceClass
bool haveKeyboardKeys = device->keyBitmask.any(0, BTN_MISC) || ...;
if (haveKeyboardKeys || haveGamepadButtons) device->classes |= InputDeviceClass::KEYBOARD; // 2070
if (device->keyBitmask.test(BTN_MOUSE) && device->relBitmask.test(REL_X) &&
    device->relBitmask.test(REL_Y)) device->classes |= InputDeviceClass::CURSOR;          // 2076
// 行 1850-1860：把设备 fd 加入 epoll
status_t EventHub::registerFdForEpoll(int fd) {
    struct epoll_event eventItem = {};
    eventItem.events = EPOLLIN | EPOLLWAKEUP;              // 1853
    eventItem.data.fd = fd;
    return epoll_ctl(mEpollFd, EPOLL_CTL_ADD, fd, &eventItem) ? -errno : OK; // 1855
}
```

**逐段讲解**：这一段是「内核能力 → Android 设备类别」的映射源头。`KEYBOARD`/`CURSOR` 的判定（行 2070、2076）来自 `EVIOCGBIT` 读出的位图，结果存进 `device->classes`；`InputReader::createDeviceLocked` 正是根据这些 classes 决定给设备挂哪些 `InputMapper`（03 篇 2.x）。`registerFdForEpoll`（行 1850-1860）把设备 fd 加入 epoll，`EPOLLWAKEUP`（行 1853）保证处理期间系统不休眠。

```mermaid
flowchart TD
    A["scanDirLocked 行2473"] --> B["openDeviceLocked 行1932"]
    B --> C["路径去重 行1938"]
    C --> D["open O_NONBLOCK 行1947"]
    D --> E["ioctl 读取身份 行1956 至 2006"]
    E --> F["mNextDeviceId++ 行2013"]
    F --> G["loadConfigurationLocked 行2030"]
    G --> H["EVIOCGBIT 位掩码 行2053"]
    H --> I["classes KEYBOARD CURSOR 行2070 2076"]
    I --> J["registerFdForEpoll 行1855"]
    J --> K["mOpeningDevices 等待 getEvents 合成 DEVICE_ADDED"]
```

### 2.6 inotify 热插拔与 wake：打破阻塞

`frameworks/native/services/inputflinger/reader/EventHub.cpp`

```cpp
// 行 1729-1743：延后处理 inotify
if (mPendingINotify && mPendingEventIndex >= mPendingEventCount) {
    mPendingINotify = false;
    readNotifyLocked();                                    // 1731
    deviceChanged = true;
}
if (deviceChanged) continue;                               // 1737：立即再循环，上报设备变化
if (event != buffer || awoken) break;                      // 1741：有数据或被唤醒则返回
// 行 1756-1767：无事件则阻塞等待
mPendingEventIndex = 0;
mLock.unlock();                                            // 1758：poll 前释放锁
int pollResult = epoll_wait(mEpollFd, mPendingEventItems, EPOLL_MAX_EVENTS, timeoutMillis); // 1760
mLock.lock();                                              // 1762：重新加锁
if (pollResult == 0) { mPendingEventCount = 0; break; }     // 超时
// 行 1800-1811：wake 实现
void EventHub::wake() {
    ssize_t nWrite;
    do { nWrite = write(mWakeWritePipeFd, "W", 1); }        // 1805
    while (nWrite == -1 && errno == EINTR);
    if (nWrite != 1 && errno != EAGAIN) ALOGW(...);
}
```

**逐段讲解**：`getEvents` 在没有任何事件时进入 `epoll_wait`（行 1760），**调用前先释放 `mLock`（行 1758）、返回后重取（行 1762）**——这样 `requestReopenDevices()`（行 2493-2498）等外部调用能拿到锁修改状态。`wake()`（行 1800-1811）往管道写 1 字节，让 epoll 立刻返回；`InputReader::start()` 的唤醒回调正是它（InputReader.cpp 行 68）。`EPOLL_MAX_EVENTS = 16`（EventHub.h 行 719）限制单次 `epoll_wait` 的事件数。

`readNotifyLocked`（行 2429 起）解析 inotify 事件：

```cpp
// 行 2429-2463（节选）
struct inotify_event* event;
...
event = (struct inotify_event*)(event_buf + event_pos);     // 2440
if (event->wd == mDeviceInputWd || event->wd == mDeviceWd) {
    std::string filename = std::string(DEVICE_INPUT_PATH) + "/" + event->name; // 2443
    if (event->mask & IN_DELETE) {
        ALOGI("Removing device '%s' due to inotify event\n", filename.c_str()); // 2447
        ...
    }
}
```

**逐段讲解**：inotify 事件的 `wd` 字段区分监听的是 `/dev/input`（`mDeviceInputWd`，行 753）还是 `/dev`（`mDeviceWd`，行 759），据此拼出完整路径（行 2443）。删除事件触发设备关闭并放入 `mClosingDevices`，下一次 `getEvents` 循环会合成 `DEVICE_REMOVED`（行 1565）。

---

## 3. 执行流程（Mermaid 时序图）

### 3.1 首次扫描到首批 RawEvent

```mermaid
sequenceDiagram
    participant IR as InputReader 线程
    participant EH as EventHub
    participant FS as 文件系统 /dev/input
    participant K as 内核 evdev 节点

    IR->>EH: getEvents timeout 行103
    EH->>EH: 持 mLock 行1536
    EH->>EH: mNeedToScanDevices 为真 行1574
    EH->>FS: scanDevicesLocked 行1813
    FS-->>EH: event0 event1 等节点
    EH->>K: openDeviceLocked open 行1947
    EH->>K: ioctl EVIOCGNAME EVIOCGID 行1956
    K-->>EH: 设备身份与位掩码
    EH->>EH: registerFdForEpoll 行1855
    EH-->>IR: DEVICE_ADDED 与 FINISHED_DEVICE_SCAN 行1586 1613
    Note over IR,EH: 第二批 getEvents 进入稳态
    IR->>EH: getEvents 行103
    EH->>K: epoll_wait 行1760
    K-->>EH: EPOLLIN
    EH->>K: read input_event 行1678
    K-->>EH: type code value time
    EH-->>IR: RawEvent 批量 行1697 至 1707
```

### 3.2 设备热插拔与唤醒

```mermaid
sequenceDiagram
    participant K as 内核
    participant EH as EventHub
    participant IR as InputReader 线程
    participant CFG as 外部配置变更

    K->>EH: inotify IN_CREATE 或 IN_DELETE
    EH->>EH: getEvents 中置 mPendingINotify 行1626
    EH->>EH: readNotifyLocked 行1731
    EH->>EH: deviceChanged 为真 continue 行1737
    EH-->>IR: DEVICE_REMOVED 或 DEVICE_ADDED 行1565 1586
    CFG->>EH: wake 行1800 写管道
    EH->>EH: epoll_wait 返回 awoken 行1636
    EH-->>IR: getEvents 返回 行1741
    IR->>IR: loopOnce 处理配置与 flush 行110 142
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. EventHub 是干什么的？它在输入链路的什么位置？
**常考厂商**：华为 / 小米 / 字节跳动
**考点**：原始事件源的定位，区分 EventHub 与 InputReader。

**答案**：
1. EventHub 是 Android 输入系统唯一原始事件源，把 `/dev/input/event*` 的 `struct input_event` 转成 `RawEvent`（EventHub.cpp 行 1697-1707）。
2. 它由 `createInputReader`（InputReaderFactory.cpp 行 25）创建，由 `InputReader` 独占，构造发生在 native IMS 初始化阶段。
3. 它自己不起线程，只在 `InputReader::loopOnce` 调 `getEvents` 时工作（InputReader.cpp 行 103）。
4. 它还负责设备热插拔（inotify，行 753/759）、epoll 管理（行 687）与唤醒管道（行 718）。

**加分项 / 面试官追问**：追问「EventHub 读的是驱动实现吗？」→ 不是。它只调用标准 evdev 接口（`open`/`ioctl`/`read`/`epoll`），驱动内部如何实现不在 Android 框架层。

### Q2. `getEvents` 的真实签名是什么？
**常考厂商**：字节跳动 / OPPO / 车厂
**考点**：版本辨别，网上老博客签名已过时。

**答案**：
1. 本基线签名：`size_t EventHub::getEvents(int timeoutMillis, RawEvent* buffer, size_t bufferSize)`（行 1533）。
2. 返回 `size_t` 即写入的 `RawEvent` 个数；`bufferSize` 同时决定 `input_event` 读缓冲大小（行 1538）。
3. 老版本常见 `const RawEvent*` 或不同返回类型，以本基线为准。
4. 它持锁进入 `for(;;)`（行 1536、1543），产出真实事件与合成事件，有数据或 `awoken` 才返回（行 1741）。

**加分项 / 面试官追问**：追问「timeoutMillis 怎么来的？」→ `InputReader::loopOnce` 根据 `mConfigurationChangesToRefresh` 与 `mNextTimeout` 算出（InputReader.cpp 行 92-100），超时只作建议（EventHub.cpp 行 1754-1755 注释）。

### Q3. 为什么 `DEVICE_ADDED` 要混进事件流？
**常考厂商**：小米 / OPPO / 字节跳动
**考点**：合成事件的设计动机。

**答案**：
1. 合成事件常量：`DEVICE_ADDED = 0x10000000`、`DEVICE_REMOVED = 0x20000000`、`FINISHED_DEVICE_SCAN = 0x30000000`（EventHub.h 行 232/234/237）。
2. `FIRST_SYNTHETIC_EVENT = DEVICE_ADDED`（行 239）是分流阈值。
3. `InputReader::processEventsLocked`（InputReader.cpp 行 145-181）据此把真实事件批给 mapper、把合成事件转成设备增删。
4. 好处：reader 只需一条循环，不需要额外回调通道；设备变化与数据事件保持时序一致。

**加分项 / 面试官追问**：追问「内置键盘为什么要特殊处理？」→ `DEVICE_ADDED` 时 `deviceId == mBuiltInKeyboardId` 映射为 0（行 1585），避免与保留 ID 冲突。

### Q4. epoll 里到底监听了哪些 fd？
**常考厂商**：所有（基础必问）
**考点**：三类 fd 的分工。

**答案**：
1. `mINotifyFd`（行 690，加入 epoll 在行 714）：设备节点增删，触发时只置 `mPendingINotify`（行 1626），延后到 `readNotifyLocked`（行 1731）。
2. `mWakeReadPipeFd`（行 718，加入 epoll 在行 733）：外部 `wake()` 写管道（行 1805），置 `awoken` 并读空管道（行 1633-1641）。
3. 各输入设备 fd：`openDeviceLocked` 里 `registerFdForEpoll`（行 1855），`EPOLLIN | EPOLLWAKEUP`。
4. video 设备 fd（V4L 触摸）也走 `registerFdForEpoll`，但在 1656-1675 分支用 `readAndQueueFrames` 处理。

**加分项 / 面试官追问**：追问「为什么用 `EPOLLWAKEUP`？」→ 行 1746-1752 注释：驱动有未读事件时持唤醒锁，epoll 在事件处理期间续住，保证不休眠；`ensureProcessCanBlockSuspend()`（行 685）配合让 process 可阻塞休眠。

### Q5. `input_event` 是怎么变成 `RawEvent` 的？
**常考厂商**：华为 / 车厂 / 大疆
**考点**：字段级数据转换。

**答案**：
1. `read(device->fd, readBuffer, sizeof(input_event) * capacity)`（行 1678-1679），一次读多个事件。
2. 逐项转换（行 1697-1707）：`when = processEventTimestamp(iev)`、`readTime = systemTime(MONOTONIC)`、`deviceId/type/code/value` 直接拷贝。
3. `processEventTimestamp`（行 177-193）用内核 `event.time.tv_sec/tv_usec`（行 190-191），不用当前时间。
4. 容量耗尽时 `mPendingEventIndex -= 1`（行 1711），下次重读该设备，不丢事件。

**加分项 / 面试官追问**：追问「`readTime` 对合成事件有效吗？」→ 无效，EventHub.h 行 57-58 注释明确说明合成事件的 `readTime` 未定义。

### Q6. `openDeviceLocked` 如何判断设备类别？
**常考厂商**：小米 / OPPO / 车厂
**考点**：内核能力位 → Android `InputDeviceClass` 的映射。

**答案**：
1. `open` 时用 `O_RDWR | O_CLOEXEC | O_NONBLOCK`（行 1947）。
2. `ioctl EVIOCGNAME`（行 1956）取名字，`EVIOCGID`（行 1983）取 bus/vendor/product/version，`EVIOCGPHYS`/`EVIOCGUNIQ`（行 1994/2002）取位置与唯一 ID。
3. `EVIOCGBIT` 读 key/abs/rel/sw/led 等位掩码（行 2053-2061）。
4. 由位掩码推导类别：有键盘按键或游戏手柄按键 → `KEYBOARD`（行 2065-2071）；`BTN_MOUSE + REL_X + REL_Y` → `CURSOR`（行 2073-2077）。
5. 结果存 `device->classes`，供 `InputReader::createDeviceLocked` 选择 mapper（03 篇）。

**加分项 / 面试官追问**：追问「为什么开头要按路径去重？」→ 注释 1933-1936 说 inotify 回调与扫描可能同时发现同一节点，不去重会重复注册。

### Q7. `wake()` 为什么必要？
**常考厂商**：字节跳动 / 华为
**考点**：阻塞式事件源的唤醒机制。

**答案**：
1. `getEvents` 无事件时阻塞在 `epoll_wait`（行 1760）。
2. `InputReader::start()` 的唤醒函数是 `[this]() { mEventHub->wake(); }`（InputReader.cpp 行 68）。
3. `wake()` 往 `mWakeWritePipeFd` 写 1 字节（行 1805），epoll 返回后置 `awoken = true`（行 1636）。
4. 行 1741 `if (event != buffer || awoken) break` 让 `getEvents` 立即返回，reader 得以处理配置变化。

**加分项 / 面试官追问**：追问「epoll_wait 前为什么要解锁？」→ 行 1758 释放 `mLock`、行 1762 重取，否则 `requestReopenDevices()`（行 2493-2498）等外部调用拿不到锁，状态变更会被阻塞到下一次事件。

### Q8. 设备热插拔是怎么被发现的？
**常考厂商**：所有（高频）
**考点**：inotify + 重扫描机制。

**答案**：
1. 构造时按 `/dev/input` 是否存在选择 `addDeviceInputInotify()`（行 752-755）或 `addDeviceInotify()`（行 758-761），监听 `IN_DELETE | IN_CREATE`。
2. `getEvents` 遇到 inotify fd 只置 `mPendingINotify`（行 1626），等所有 pending 事件处理完后调 `readNotifyLocked()`（行 1729-1733）。
3. `readNotifyLocked` 解析 `struct inotify_event`（行 2429-2440），按 `wd` 区分路径（行 2443）。
4. 删除触发 `closeDeviceLocked` 并放入 `mClosingDevices`，`getEvents` 合成 `DEVICE_REMOVED`（行 1565）；新增触发 `openDeviceLocked`，合成 `DEVICE_ADDED`（行 1586）。
5. `deviceChanged` 为真时 `continue`（行 1737），立即再循环上报变化。

**加分项 / 面试官追问**：追问「没有 `/dev/input` 的开发板怎么办？」→ 行 694-703 的 else 分支监听 `/dev` 本身，注释 747-750 说明这是为开发板预留。

### Q9. `RawEvent` 里 `when` 和 `readTime` 有什么区别？
**常考厂商**：字节跳动 / 大疆 / 车厂
**考点**：延迟统计的时间基准。

**答案**：
1. `when` 来自 `processEventTimestamp(iev)`（行 1699），取内核 `event.time`（行 190-191）。
2. `readTime` 是 `systemTime(SYSTEM_TIME_MONOTONIC)`（行 1700），即 EventHub 实际读到它的时刻。
3. 注释 178-188 说明 evdev 的 `ktime_get_ts()` 与 `CLOCK_MONOTONIC` 同基，可作延迟计算。
4. 两者之差反映事件在内核缓冲区的排队时间；合成事件的 `readTime` 未定义（EventHub.h 行 57-58）。

**加分项 / 面试官追问**：追问「这对 latency 统计有什么用？」→ 下游可用 `when` 作为事件起点，避免把「系统忙导致读取晚」误算成 App 处理慢。

### Q10. `dumpsys input` 里的 `Event Hub State` 对应哪段代码？
**常考厂商**：小米 / 华为 / OPPO
**考点**：调试入口与源码对应。

**答案**：
1. `EventHub::dump`（行 2500 起）以 `"Event Hub State:\n"` 开头（行 2501）。
2. 它列出每个 `Device` 的 id、name、classes、descriptor 等（见 `InputDevice::dump`，InputDevice.cpp 行 92 起）。
3. NativeInputManager::dump（cpp 行 435 起）把 EventHub 状态与其它 IMS 状态拼在一起输出。
4. 调试命令：`adb shell dumpsys input`，关注 `Event Hub State` 段，能直接看到本基线扫描到的设备列表。

**加分项 / 面试官追问**：追问「设备名来自哪里？」→ `EVIOCGNAME` ioctl（行 1956），存进 `identifier.name`（行 1960）。

---

## 5. 新手阅读指引

### 阶段一：鸟瞰（30 分钟）

#### 第 1 步：先看 EventHub 的对外接口
- **读什么**：`EventHub.h` 行 54-64（`RawEvent`）、行 229-240（合成常量）、行 435（`class EventHub`）、行 719（`EPOLL_MAX_EVENTS`）。
- **为什么读**：先知道 EventHub 向上交付什么，再读它怎么交付。
- **答案要点**：`RawEvent` 六个字段；三类合成事件常量；`FIRST_SYNTHETIC_EVENT` 阈值；`EPOLL_MAX_EVENTS = 16`。
- **自测问题**：`DEVICE_ADDED` 的数值是多少？（答：`0x10000000`，EventHub.h 行 232。）

#### 第 2 步：定位 getEvents
- **读什么**：`EventHub.cpp` 行 1533-1543（签名与循环入口）。
- **为什么读**：这是 EventHub 唯一的业务入口，其余方法都是它的辅助。
- **答案要点**：返回 size_t；持锁；`for(;;)` 循环；`mNeedToScanDevices` 首次为真。
- **自测问题**：getEvents 会自己起线程吗？（答：不会，由 InputReader 线程调用。）

### 阶段二：跟一次完整的数据流（1 小时）

#### 第 3 步：构造与首次扫描
- **读什么**：行 675-736（构造）、行 1813-1834（scanDevicesLocked）、行 2473-2477（scanDirLocked）。
- **为什么读**：理解 epoll/inotify/唤醒管道三类 fd 如何建立，以及首次扫描的触发条件。
- **答案要点**：三个 fd 的创建行（687/690/718）；`mNeedToScanDevices = true`（行 681）；`/dev/input` 与 `/dev` 的分支（行 694-703）。
- **自测问题**：构造里为什么用 `pipe2` 而不是 socketpair？（答：只需单向 1 字节唤醒，管道最轻。）

#### 第 4 步：设备识别与 epoll 注册
- **读什么**：行 1932-1951、1982-2014、2053-2077、1850-1860。
- **为什么读**：这是「内核设备 → Android 设备类别」的映射源头，决定后续挂哪些 mapper。
- **答案要点**：路径去重（行 1938）；`open O_NONBLOCK`（行 1947）；`EVIOCGBIT` 位掩码（行 2053）；`KEYBOARD`/`CURSOR` 判定（行 2070/2076）；`registerFdForEpoll`（行 1855）。
- **自测问题**：`mNextDeviceId` 在哪里递增？（答：行 2013。）

### 阶段三：稳态与热插拔（1 小时）

#### 第 5 步：事件转换与阻塞
- **读什么**：行 1622-1743（epoll 分派、转换、等待）。
- **为什么读**：这是每帧输入事件的核心路径。
- **答案要点**：三类 fd 分支（1624/1633/1649）；`read` + 批量转换（1678/1697）；容量耗尽回退（1711）；`epoll_wait` 前后解锁/加锁（1758/1762）。
- **自测问题**：为什么 inotify 事件不立即处理？（答：要先读完该设备剩余事件，行 1726-1728 注释。）

### 阶段四：动手验证（30 分钟）

```bash
# 1. 看 EventHub 扫描到的设备列表（对应 dump 行2500）
adb shell dumpsys input | sed -n '/Event Hub State/,/Input Reader State/p'

# 2. 直接看内核暴露的设备节点（EventHub 扫描源，行68/70）
adb shell ls -l /dev/input/

# 3. 用一个节点看原始 input_event 能力（对应 EVIOCG* ioctl 行1956起）
adb shell getevent -il /dev/input/event0

# 4. 实时抓原始事件（对照 RawEvent 的 type/code/value）

# 5. 看唤醒管道是否工作：配置变化后 reader 是否立刻响应
```

**观察重点**：`getevent -il` 输出的位能力（KEY/ABS/REL）正是 `openDeviceLocked` 里 `EVIOCGBIT`（行 2053-2061）读到的内容；`getevent` 实时输出的 `type/code/value` 三元组就是 `RawEvent` 相应字段（行 1702-1704）的来源。

---

## 6. 边界说明

### 深入分析（强耦合的 Native 环节）
- **唤醒锁**：`EPOLLWAKEUP`（行 712、1853）与 `ensureProcessCanBlockSuspend()`（行 663、685）涉及内核 suspend 阻断机制，本文只描述调用点与意图。
- **设备配置**：`.idc` 文件由 `loadConfigurationLocked`（行 2030）加载，属于 InputReader 配置体系（03 篇）。

### 简要说明（弱相关）
- **InputReader 后续加工**：`RawEvent` 到 `MotionEvent`/`KeyEvent` 的转换属 03 篇。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 EventHub"]
    IR["InputReader 线程"]
    K["内核 evdev 节点"]
    INO["inotify 设备节点变化"]
    WP["唤醒管道"]
    CFG["InputReader 配置变更"]
    ID["InputDevice 与 InputMapper"]
    SELF -->|"getEvents 行1533"| IR
    K -->|"read input_event 行1678"| SELF
    INO -->|"IN_CREATE 与 IN_DELETE 行753"| SELF
    CFG -->|"wake 行1800"| WP
    WP -->|"epoll 唤醒 行1633"| SELF
    IR -->|"RawEvent 加工 03篇"| ID
    SELF -->|"classes 与 descriptor 行2070"| ID
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件(相对 AOSP 根) | 处理的主要业务 |
|---|---|---|---|
| InputReader | 调用 `getEvents`，提供 timeout 与缓冲区 | `frameworks/native/services/inputflinger/reader/InputReader.cpp` | 事件加工、mapper 调度、flush |
| 内核 evdev | `open`/`ioctl`/`read`/`epoll` | `frameworks/native/services/inputflinger/reader/EventHub.cpp` | 原始输入事件与设备身份 |
| InputDevice / InputMapper | 消费 `classes`/`descriptor`，接收 RawEvent | `frameworks/native/services/inputflinger/reader/InputDevice.cpp` | 设备分类、按键映射、坐标换算 |
| NativeInputManager | 创建 InputReader 时间接创建 EventHub | `frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp` | 对象生命周期、策略回调 |
| inotify / epoll | 设备节点监听与统一等待 | Linux 内核接口（EventHub.cpp 行 687/690/714） | 热插拔通知、阻塞等待 |

### 7.3 逐模块业务说明

**1. InputReader —— 唯一调用者。** `InputReader::loopOnce`（行 103）调用 `getEvents(timeoutMillis, mEventBuffer, EVENT_BUFFER_SIZE)`；返回的 `RawEvent` 经 `processEventsLocked`（行 110）分流。**业务边界**：EventHub 只负责「拿到原始事件」，不解析语义；按键码映射、触摸坐标换算全部归 InputReader/mapper。

**2. 内核 evdev —— 数据源。** EventHub 通过 `open`（行 1947）、`EVIOCG*` ioctl（行 1956-2006）、`read`（行 1678）与节点交互。**业务边界**：驱动如何产生事件、如何打时间戳属内核；EventHub 只消费标准接口，不猜驱动实现。

**3. InputDevice / InputMapper —— 下游消费者。** `openDeviceLocked` 写入的 `device->classes`（行 2070/2076）与 `descriptor`（行 2010）决定 `InputReader::createDeviceLocked` 给设备挂哪些 mapper（03 篇）。**业务边界**：设备「是什么」由 EventHub 判定，设备「怎么解释事件」由 mapper 负责。

**4. NativeInputManager —— 创建者。** JNI 构造（cpp 行 424）`new InputManager`，后者经 `createInputReader`（InputReaderFactory.cpp 行 25）创建 EventHub。**业务边界**：IMS 启动链决定 EventHub 何时被构造；EventHub 不感知 Java 层。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点
1. **「EventHub 是独立进程/线程」——错。** 它是被 InputReader 持有的 native 对象，没有自己的线程。
2. **「getEvents 返回 `ssize_t`」——本基线不成立。** 真实签名返回 `size_t`（行 1533）。
3. **「设备添加走单独回调」——错。** 通过合成事件 `DEVICE_ADDED`（行 1586）混入同一事件流。
4. **「`when` 是读到事件的时间」——错。** `when` 是内核事件时间戳（行 1699），`readTime` 才是读取时刻（行 1700）。
5. **「epoll 里只有设备 fd」——错。** 还有 inotify fd 与唤醒管道 fd（行 714/733）。

### 8.2 调试命令
```bash
adb shell dumpsys input | sed -n '/Event Hub State/,/Input Reader State/p'
adb shell ls -l /dev/input/
adb shell getevent -il /dev/input/event0
```

### 8.3 版本差异（本基线现状）
- `getEvents` 返回 `size_t`（行 1533），且新增 `readTime` 字段（EventHub.h 行 59）——老版本 `RawEvent` 无此字段。
- 构造里用 `std::filesystem::exists` 判断 `/dev/input`（行 694），老版本常见 `access()` 或直接 `opendir`。

### 8.4 面试陷阱
- 问「EventHub 怎么知道设备插拔」→ 必须答 inotify 监听 `/dev/input`（行 753/759）+ `readNotifyLocked`（行 1731）+ 合成事件，只答「扫描 /dev/input」会被追问。
- 问「为什么不会丢事件」→ 容量耗尽时 `mPendingEventIndex -= 1`（行 1711）下次重读。

### 8.5 与其它专题衔接
- 启动链路与 EventHub 创建时机：`ims/01_launch`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
