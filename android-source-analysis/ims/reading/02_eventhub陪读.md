# EventHub 与输入设备节点 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/02_eventhub/EventHub与输入设备节点.md`](../02_eventhub/EventHub与输入设备节点.md)（设计动机、面试答案、模块关系在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：会读 C++11 的 `std::unique_ptr`/lambda；知道 `epoll`/`inotify`/`pipe` 是 Linux 的等待与通知接口；知道 evdev 的 `struct input_event` 有 `type/code/value/time` 四个关键字段。**不需要**了解内核 input 子系统内部实现。
> **预计时长**：2 小时（Stage 1-2 各 20 分钟，Stage 3-5 各 30 分钟，Stage 6 约 15 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。本文行号全部在本基线实地核出；专题正文个别行号有 1-5 行偏差（如 `readNotifyLocked`），以本文为准。

**一句话先记住**：**EventHub 不是线程、不是服务，它只是 `InputReader` 手里的一个「被动数据源」**：只有 reader 调 `getEvents()` 时它才干活，内部会阻塞在 `epoll_wait`，所以必须有唤醒管道把它踹醒。

**关键行号速查表**：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| `RawEvent` 定义 | `frameworks/native/services/inputflinger/reader/include/EventHub.h` | 54-64（`when` 56、`readTime` 59） |
| 合成事件常量 | 同上 | 232 / 234 / 237 / 239 |
| `EPOLL_MAX_EVENTS` | 同上 | 719 |
| 构造：epoll / inotify / 管道 | `.../reader/EventHub.cpp` | 675 / 687 / 690 / 718 |
| `/dev/input` 是否存在分支 | 同上 | 694-703 |
| 首次扫描标志 | 同上 | 681 / 1574-1578 |
| `getEvents` 签名 | 同上 | 1533 |
| 合成 `DEVICE_REMOVED` / `ADDED` / `FINISHED` | 同上 | 1565 / 1586 / 1613 |
| epoll 三类 fd 分派 | 同上 | 1624 / 1633 / 1649 |
| `input_event → RawEvent` | 同上 | 1697-1707 |
| 容量耗尽回退 | 同上 | 1708-1712 |
| 阻塞等待 | 同上 | 1758 / 1760 / 1762 |
| `wake()` | 同上 | 1800 / 1805 |
| `openDeviceLocked` | 同上 | 1932 / 1947 / 2013 / 2030 / 2054 |
| 设备类别推导 | 同上 | 2070 / 2076 |
| `registerFdForEpoll` | 同上 | 1850 / 1853 |
| `readNotifyLocked` | 同上 | 2424 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant IR as InputReader
    participant EH as EventHub
    participant KRN as 内核设备节点
    participant NOTIFY as inotify
    participant PIPE as 唤醒管道
    IR->>EH: 构造 make_unique EventHub 行 675
    EH->>EH: 创建 epoll fd 行 675
    EH->>NOTIFY: 创建 inotify fd 行 690 并 add_watch 行 753 759
    alt /dev/input 存在
        EH->>NOTIFY: 监听 /dev/input 行 695
    else 不存在
        EH->>NOTIFY: 监听 /dev 本身 行 697
    end
    EH->>PIPE: pipe2 创建唤醒管道 行 718 读端 O_NONBLOCK 行 724
    EH->>EH: mNeedToScanDevices 置 true 行 681
    IR->>EH: getEvents timeoutMillis buffer 行 1533
    EH->>EH: scoped_lock mLock 行 1536
    EH->>EH: 合成 DEVICE_ADDED 行 1586 与 FINISHED_DEVICE_SCAN 行 1613
    EH->>KRN: openDeviceLocked open 行 1947
    EH->>KRN: EVIOCGBIT 读能力位 行 2054-2055
    EH->>EH: 推导 KEYBOARD 行 2070 CURSOR 行 2076
    EH->>EH: registerFdForEpoll 行 1850-1860
    EH->>EH: epoll_wait 前 unlock 行 1758
    KRN-->>EH: epoll 返回可读 fd
    EH->>KRN: read input_event 批量转换 行 1678-1707
    EH->>EH: when 行 1699 readTime 行 1700
    EH-->>IR: 返回 RawEvent 个数
    IR->>PIPE: wake 写 1 字节 行 1805
    PIPE-->>EH: epoll 唤醒 awoken 行 1633
    EH-->>IR: awoken 为真提前返回
```
**看图要点**：EventHub 没有自己的线程，只在 `InputReader` 调用 `getEvents` 时被驱动——构造建好 epoll、inotify、唤醒管道三件套，首次扫描走 `openDeviceLocked` 识别设备，稳态在 `epoll_wait` 前后解锁等待，三类 fd 分别处理。

---

## Stage 1：先认「数据契约」和「三个 fd」，再看代码

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\reader\include\EventHub.h` 行 **52-64**、**229-240**、**715-722**；
- `源码根目录\frameworks\native\services\inputflinger\reader\EventHub.cpp` 行 **675-736**。

**先看什么（带着问题）**：
1. `RawEvent` 有几个字段？`when` 与 `readTime` 谁来自内核？
2. 三个合成事件的数值为什么是 `0x10000000` 这一段？会不会和 `EV_KEY=1` 冲突？
3. `FIRST_SYNTHETIC_EVENT` 的作用是什么（谁在用它）？
4. 构造里创建了哪三类 fd？各自监听什么？
5. 行 694 的 `if/else` 在兼容什么硬件？

**答案要点（读完核对）**：
1. 六个字段：`when`（行 56，内核事件时间戳）、`readTime`（行 59，EventHub 读到它的时刻）、`deviceId`、`type`、`code`、`value`。合成事件的 `readTime` 未定义（头文件注释写明）。
2. 内核 `input_event.type` 都是小整数（`EV_SYN=0`、`EV_KEY=1`、`EV_ABS=3`），`0x1/0x2/0x3 << 28` 高位段不会碰撞，所以能混在同一条流里。
3. `FIRST_SYNTHETIC_EVENT = DEVICE_ADDED`（行 239）是分流阈值；`InputReader::processEventsLocked` 用 `type < FIRST_SYNTHETIC_EVENT` 一行判断（`InputReader.cpp` 行 149）。
4. `mEpollFd`（687）统一等待；`mINotifyFd`（690 + `inotify_add_watch` 753/759）监听设备节点增删；`mWakeReadPipeFd`（718 + epoll 733）接收外部唤醒。`EPOLL_MAX_EVENTS = 16`（头文件 719）限制单次返回。**以上全部在 `InputReader` 线程里执行**，EventHub 自己不起线程。
5. 行 694 判断 `/dev/input` 是否存在：存在就监听 `/dev/input`（`addDeviceInputInotify`，695）；不存在则监听 `/dev` 本身（697），兼容开发板上设备节点直接挂在 `/dev` 的情况。本基线还多一段 V4L 视频设备扫描分支（705-709）。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IR as InputReader
    participant EH as EventHub
    participant NOTIFY as inotify
    participant PIPE as 唤醒管道
    EH->>EH: new EventHub 构造 行 675
    EH->>NOTIFY: 创建 mINotifyFd 行 690
    alt /dev/input 存在
        EH->>NOTIFY: addDeviceInputInotify 监听 /dev/input 行 695
    else 不存在
        EH->>NOTIFY: 监听 /dev 本身 行 697
    end
    EH->>NOTIFY: inotify_add_watch 行 753 759
    EH->>EH: 扫描 V4L 视频设备 行 705-709
    EH->>PIPE: pipe2 创建唤醒管道 行 718 读端 O_NONBLOCK 行 724
    EH->>EH: mEpollFd 统一等待 epoll_ctl 行 733
    EH->>EH: mNeedToScanDevices 置 true 行 681
    Note over EH: 全部在 InputReader 线程执行 EventHub 不起线程
```
**看图要点**：Stage 1 只认三个 fd 的来历——epoll 统一等待、inotify 监听设备节点增删并兼容 `/dev` 挂载、唤醒管道接收外部唤醒，`mNeedToScanDevices` 保证首轮必扫。

**自测问题**：
- 为什么 `pipe2` 的读端要设 `O_NONBLOCK`（行 724）？（提示：`wake()` 可连写多次，读端必须能一次读空且不阻塞。）
- `mNeedToScanDevices(true)`（681）保证什么？（答：第一次 `getEvents` 一定扫描设备。）

---

## Stage 2：`getEvents` 的前半段——合成事件优先于真实事件

**打开**：`源码根目录\frameworks\native\services\inputflinger\reader\EventHub.cpp` 行 **1533-1618**。

**先看什么（带着问题）**：
1. 函数签名是什么？返回类型是什么？（别背网文，现场看。）
2. 进入函数第一件事是什么？为什么先加锁？
3. `for(;;)` 每轮按什么优先级产出内容？
4. `mNeedToReopenDevices` 为真时为什么先 `break` 而不继续扫描？
5. `DEVICE_ADDED` 里对内置键盘做了什么特殊处理？

**答案要点（读完核对）**：
1. `size_t EventHub::getEvents(int timeoutMillis, RawEvent* buffer, size_t bufferSize)`（行 1533）。返回写入的 `RawEvent` 个数，`bufferSize` 同时决定栈上 `input_event readBuffer[bufferSize]` 的大小（行 1538）。
2. 行 1536 `std::scoped_lock _l(mLock)`——整个 `getEvents` 期间持锁，只在 `epoll_wait` 前临时释放（Stage 4）。
3. 优先级固定：重开设备（1547，直接 break 让上层重扫）→ 上报移除（1558-1572）→ 首次扫描（1574-1578）→ 上报新增（1580-1608）→ 扫描结束标记（1610-1618）→ 真实事件（1620 之后）。
4. 因为「关闭全部设备 + 置 `mNeedToScanDevices`」之后要先把控制权还给 reader，让它感知设备配置变化；真正的重扫发生在下一轮 `getEvents`。注释 1554 写明 `return to the caller before we actually rescan`。
5. 行 1582-1585：内置键盘的 id 被映射为保留值（`mBuiltInKeyboardId` 命中时用 0 / `BUILT_IN_KEYBOARD_ID`），避免与普通设备 id 冲突；移除路径同样处理（1562-1564）。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IR as InputReader
    participant EH as EventHub
    IR->>EH: getEvents timeoutMillis buffer 行 1533
    EH->>EH: scoped_lock mLock 行 1536
    alt mNeedToReopenDevices 为真
        EH-->>IR: 行 1547 直接 break 先还控制权
    end
    loop for 循环按优先级产出
        EH->>EH: 上报合成 DEVICE_REMOVED 行 1565
        EH->>EH: 首次扫描 mNeedToScanDevices 行 1574-1578
        EH->>EH: 上报合成 DEVICE_ADDED 行 1586 内置键盘映射保留 id 行 1582-1585
        EH->>EH: 合成 FINISHED_DEVICE_SCAN 行 1613
    end
    EH-->>IR: 返回写入的 RawEvent 个数
```
**看图要点**：`getEvents` 前半段按固定优先级产出——重开设备直接返回、移除、首次扫描、新增、扫描结束标记，全部先于真实事件；合成事件和真实事件共用同一条返回流。

**自测问题**：
- 一次 `getEvents` 里能同时返回 `DEVICE_REMOVED` 和 `DEVICE_ADDED` 吗？（答：能，容量够就一直往下填，直到 1618 或真实事件分支。）
- `mNeedToSendFinishedDeviceScan` 什么时候被置 true？（答：移除、添加、扫描三处，1568/1577/1604。）

---

## Stage 3：epoll 分派——三类 fd 与一次批量转换

**打开**：`源码根目录` 的 `EventHub.cpp` 行 **1620-1745**、**1750-1770**。

**先看什么（带着问题）**：
1. `mPendingEventItems` 里的 fd 分几种？各自的处理动作是什么？
2. inotify 事件为什么不立刻处理？
3. `read()` 一次能拿几个 `input_event`？容量不够怎么办？
4. `when` 与 `readTime` 分别在哪一行赋值？为什么不能用同一个时间？
5. 什么条件下 `getEvents` 才返回？`epoll_wait` 前后为什么要解锁？

**答案要点（读完核对）**：
1. 四类：inotify fd（1624，只置 `mPendingINotify`）、唤醒管道（1633，读空管道并置 `awoken`）、视频设备 fd（1656，`readAndQueueFrames`）、普通设备 fd（1649 + 1677）。前三类都 `continue`。
2. 行 1726-1728 注释：`readNotifyLocked` 会改设备链表（关设备），必须等**所有 pending 事件处理完**再做，否则会漏读即将被关闭设备的剩余事件。所以延后到 1729-1733。
3. 行 1678-1679 一次 `read` 读 `sizeof(input_event) * capacity`，行 1696 算出条数后逐条转换。容量耗尽时行 1711 `mPendingEventIndex -= 1` 回退一个 fd，下一轮重读同一设备——**这是不丢事件的关键**。
4. `when = processEventTimestamp(iev)`（1699）取内核时间；`readTime = systemTime(MONOTONIC)`（1700）取当前时间。前者反映「事件何时发生」，后者反映「何时被读到」，差值即 EventHub 侧排队延迟。
5. 只有 `event != buffer`（已填了数据）或 `awoken` 才 `break`（1741）；否则继续循环，无事件时在 1760 `epoll_wait`。调用前 1758 `mLock.unlock()`、返回后 1762 `mLock.lock()`，让 `requestReopenDevices()` 等外部调用能抢到锁。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IR as InputReader
    participant EH as EventHub
    IR->>EH: getEvents 行 1533
    EH->>EH: 无事件时 unlock 行 1758 再 epoll_wait 行 1760
    EH->>EH: 返回前重新 lock 行 1762
    alt inotify fd
        EH->>EH: 只置 mPendingINotify 行 1624
    else 唤醒管道 fd
        EH->>EH: 读空管道并置 awoken 行 1633
    else 视频设备 fd
        EH->>EH: readAndQueueFrames 行 1656
    else 普通设备 fd
        EH->>EH: read 批量读 input_event 行 1678-1679
        EH->>EH: 逐条转换 when 行 1699 readTime 行 1700
        alt 容量耗尽
            EH->>EH: mPendingEventIndex 减 1 回退行 1711
        end
    end
    EH->>EH: 事件处理完延后 readNotifyLocked 行 1729-1733
    EH-->>IR: 返回已填 RawEvent 数
```
**看图要点**：三类 fd 分派各不相同且 inotify 延后到所有 pending 事件处理完再 `readNotifyLocked`，避免关设备前漏读；容量耗尽回退一个 fd 是「不丢事件」的关键。

**自测问题**：
- 设备在 inotify 通知之前就被拔掉，`read` 会返回什么？代码怎么兜底？（答：`readSize == 0` 或 `readSize < 0 && errno == ENODEV`，1680-1686 置 `deviceChanged` 并关设备。）
- 为什么 `awoken` 为真也要返回？（答：外部有配置变更要处理，不能继续睡。）

---

## Stage 4：设备识别——内核能力位如何变成 Android 设备类别

**打开**：`源码根目录\frameworks\native\services\inputflinger\reader\EventHub.cpp` 行 **1932-2077**、**1850-1860**。

**先看什么（带着问题）**：
1. 打开设备用了哪些 flag？为什么必须 `O_NONBLOCK`？
2. 开头那段「按 path 去重」在防什么？
3. 设备身份由哪几个 ioctl 读出？分别是什么含义？
4. `device->classes` 是怎么推出来的？`KEYBOARD`/`CURSOR` 的判定条件分别是什么？
5. 设备 fd 什么时候进 epoll？

**答案要点（读完核对）**：
1. 行 1947 `open(devicePath, O_RDWR | O_CLOEXEC | O_NONBLOCK)`。`O_NONBLOCK` 保证 `read` 在无数据时立刻返回 `EAGAIN`，不会把 reader 线程卡在某个异常设备上；`O_CLOEXEC` 防止 fd 泄漏给子进程。
2. 去重在行 1937-1941：inotify 回调与定时/首次扫描可能同时发现同一节点，不去重会重复 `open` 同一设备。
3. `EVIOCGNAME`（名字）、`EVIOCGID`（bus/vendor/product/version）、`EVIOCGPHYS`（物理位置）、`EVIOCGUNIQ`（唯一 ID）。名字还会与 `mExcludedDevices` 比对，命中直接关闭。
4. 行 2054-2055 用 `EVIOCGBIT` 读 key/abs 位图；行 2070 有键盘键或手柄键 → `KEYBOARD`；行 2076 `BTN_MOUSE + REL_X + REL_Y` → `CURSOR`。这些 `classes` 是下一站 `InputDevice::addEventHubDevice` 装配 mapper 的唯一依据。
5. 行 2013 分配 `mNextDeviceId++`，行 2030 `loadConfigurationLocked()` 读 `.idc`，最后由 `registerFdForEpoll`（1850-1860）以 `EPOLLIN | EPOLLWAKEUP`（1853）加入 epoll。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IR as InputReader
    participant EH as EventHub
    participant KRN as 内核设备节点
    IR->>EH: 触发 openDeviceLocked 行 1932
    EH->>EH: 按 path 去重 行 1937-1941
    EH->>KRN: open O_RDWR O_CLOEXEC O_NONBLOCK 行 1947
    EH->>KRN: EVIOCGNAME EVIOCGID EVIOCGPHYS EVIOCGUNIQ
    Note over EH: 名字与 mExcludedDevices 比对 行 1966
    EH->>EH: mNextDeviceId 递增 行 2013
    EH->>EH: loadConfigurationLocked 读 idc 行 2030
    EH->>KRN: EVIOCGBIT 读 key abs 位图 行 2054-2055
    EH->>EH: 推导 KEYBOARD 行 2070 与 CURSOR 行 2076
    EH->>EH: registerFdForEpoll 行 1850-1860
    EH->>EH: epoll_ctl 加入 EPOLLIN EPOLLWAKEUP 行 1853
    EH-->>IR: 设备进 mOpeningDevices 合成 DEVICE_ADDED 行 1586
```
**看图要点**：`openDeviceLocked` 把内核身份与能力位翻译成 `classes`，去重、排除名单、`.idc` 配置、epoll 注册依次落定，设备类别只在 EventHub 这一层推导。

**自测问题**：
- `mNextDeviceId` 从几开始？在哪递增？（答：构造 677 初始化为 1；2013 递增。）
- 为什么设备类别不在 `InputReader` 里判断？（提示：能力位只有 EventHub 读过，分层职责。）

---

## Stage 5：热插拔与唤醒——两条「打断阻塞」的路

**打开**：`源码根目录\frameworks\native\services\inputflinger\reader\EventHub.cpp` 行 **2424-2470**、**1726-1745**、**1800-1811**、**1750-1770**。

**先看什么（带着问题）**：
1. `readNotifyLocked` 怎么区分监听的是 `/dev/input` 还是 `/dev`？
2. `IN_DELETE` 与 `IN_CREATE` 分别触发什么？
3. `wake()` 写了几个字节？写失败会怎样？
4. 外部调用 `requestReopenDevices()` 为什么要等 `epoll_wait` 释放锁？
5. `getEvents` 的 `timeoutMillis` 从哪来？超时返回什么？

**答案要点（读完核对）**：
1. 用 `event->wd` 比对 `mDeviceInputWd`（753）与 `mDeviceWd`（759），据此拼出完整路径。
2. `IN_DELETE` → `closeDeviceByPathLocked`（2448），设备进 `mClosingDevices`，下次 `getEvents` 合成 `DEVICE_REMOVED`（1565）；`IN_CREATE` → `openDeviceLocked`（2445），进 `mOpeningDevices`，合成 `DEVICE_ADDED`（1586）。
3. 行 1805 `write(mWakeWritePipeFd, "W", 1)`，只写 1 字节；`EINTR` 重试，其它错误 `ALOGW`。读端非阻塞 + 读空循环（1639-1641）保证多次 wake 不会积压。
4. 因为 `requestReopenDevices()` 需要拿 `mLock` 改 `mNeedToReopenDevices`；若 `epoll_wait` 期间持锁，这个请求会被拖到下一次有事件时才生效（可能是永久）。
5. 来自 `InputReader::loopOnce`（`InputReader.cpp` 行 95/99）：有配置变更给 0，否则按 `mNextTimeout` 换算；超时 `pollResult == 0` 时把 `mPendingEventCount` 清零并返回 0。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant KRN as 内核设备节点
    participant NOTIFY as inotify
    participant EH as EventHub
    participant IR as InputReader
    participant PIPE as 唤醒管道
    participant EXT as 外部调用方
    KRN->>NOTIFY: 设备节点新增或删除
    NOTIFY-->>EH: epoll 通知 inotify fd
    IR->>EH: getEvents 行 1533
    EH->>EH: 读 inotify 置 mPendingINotify 行 1624
    EH->>EH: 事件处理完调 readNotifyLocked 行 2424
    alt IN_DELETE
        EH->>EH: closeDeviceByPathLocked 行 2448 进 mClosingDevices
    else IN_CREATE
        EH->>EH: openDeviceLocked 行 2445 进 mOpeningDevices
    end
    EH-->>IR: continue 回到循环头上报增删 行 1736-1738
    Note over EH,IR: 下次合成 DEVICE_REMOVED 行 1565 或 DEVICE_ADDED 行 1586
    EXT->>EH: requestReopenDevices 需要拿 mLock
    EH-->>EXT: epoll_wait 期间已 unlock 行 1758
    EXT->>EH: 置 mNeedToReopenDevices 并 wake
    EH->>PIPE: write 1 字节 行 1805
    PIPE-->>EH: epoll 唤醒 awoken 行 1633
    EH->>EH: 读空管道 行 1639-1641
    EH-->>IR: awoken 为真返回 让上层重扫
```
**看图要点**：热插拔走 inotify 延后处理并靠合成事件通知上层，外部唤醒走 `wake` 写 1 字节管道打断 `epoll_wait`，两者都依赖 `epoll_wait` 前后释放锁才生效。

**自测问题**：
- 设备热插拔后，reader 是靠返回值还是靠合成事件知道的？（答：靠合成事件；返回值只表示「有 N 条 RawEvent」。）
- 为什么 `readNotifyLocked` 之后要 `continue`？（答：设备链表变了，必须回到循环头部先上报增删，1736-1738。）

---

## Stage 6：动手验证——把 dump 与 `/dev/input` 对上

**打开**：不需要新源码。

```bash
adb shell dumpsys input | sed -n '/Event Hub State/,/Input Reader State/p'  # 对应 EventHub::dump
adb shell ls -l /dev/input/                                               # 对应 694 的判断对象
adb shell getevent -il /dev/input/event0                                  # 对应 2054 的 EVIOCGBIT
adb shell getevent -lt /dev/input/event0                                  # 对照 RawEvent 的 type/code/value
```

**观察重点**：`getevent -il` 打印的 KEY/ABS/REL 能力位，就是 `openDeviceLocked` 里 `EVIOCGBIT` 读出来的位图；`getevent -lt` 的时间戳列对应 `RawEvent.when`（内核时间），不是打印时刻。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant DEV as 开发者
    participant ADB as adb shell
    participant EH as EventHub
    participant KRN as 内核设备节点
    DEV->>ADB: dumpsys input 截取 Event Hub State
    ADB->>EH: EventHub dump
    EH-->>ADB: 返回设备列表与 Classes
    ADB-->>DEV: 对照 openDeviceLocked 推导结果
    DEV->>ADB: ls -l /dev/input
    ADB-->>DEV: 对应行 694 的判断对象
    DEV->>ADB: getevent -il /dev/input/event0
    ADB->>KRN: EVIOCGBIT 读能力位
    KRN-->>ADB: 返回 KEY ABS REL 位图
    ADB-->>DEV: 对应行 2054 的能力位读取
    DEV->>ADB: getevent -lt /dev/input/event0
    ADB-->>DEV: type code value 与内核时间戳
    Note over DEV,ADB: 时间戳列对应 RawEvent.when 不是打印时刻
```
**看图要点**：`getevent -il` 打印的能力位就是 `openDeviceLocked` 里 `EVIOCGBIT` 读出的位图，`getevent -lt` 的时间戳对应 `RawEvent.when`，与 `dumpsys input` 的 `Classes` 对不上时先查 `.idc` 覆盖或 `mExcludedDevices`。

**自测问题**：`dumpsys input` 里某个设备的 `Classes` 与 `getevent -il` 的能力位对不上，最可能是哪一步没走？（提示：`.idc` 覆盖或 `mExcludedDevices`，行 2030/1966。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **EventHub 没有线程**：它被 `InputReader` 独占（`InputReaderFactory.cpp` 行 25 同一表达式创建），只在 `loopOnce` 调用时工作。把它当「独立采集线程」是最常见的误解。
2. **`getEvents` 返回 `size_t`**（1533），不是 `ssize_t`，也不是 `const RawEvent*`。老博客的签名对本基线不成立。
3. **`RawEvent` 有 `readTime`**（EventHub.h 行 59）：本基线新增字段，老资料的六字段版本已过时。
4. **合成事件混在真实事件流里**：`DEVICE_ADDED/REMOVED/FINISHED_DEVICE_SCAN` 不是回调，是 `getEvents` 返回值的一部分。
5. **`when` ≠ 读到的时间**：`when` 来自内核（1699），`readTime` 才是读取时刻（1700）。
6. **epoll 里不止设备 fd**：还有 inotify（714）与唤醒管道（733）；本基线还可能有视频设备 fd（1656）。
7. **`epoll_wait` 前后解锁**（1758/1762）：这是「外部能改状态」的前提，不是随手写的。
8. **`readNotifyLocked` 行号**：本文核实为 **2424**，专题写 2429（方法体内某行），查函数定义时用 2424。
9. **本基线 V4L 分支**：构造 705-709 与分派 1656-1675 是视频触摸（V4L2）支持，非所有机型都开；读不通时可先跳过。

---

## 通关标准

- 能讲出主链：**构造建 epoll+inotify+管道 → 首次 `getEvents` 扫描并合成 `DEVICE_ADDED`/`FINISHED_DEVICE_SCAN` → 稳态 `epoll_wait` → 设备 fd `read` 批量转 `RawEvent` → 容量不足回退 → inotify 延后处理并重扫**。
- 能指出关键分支：`FIRST_SYNTHETIC_EVENT` 阈值（239/149）、三类 fd（1624/1633/1649）、容量回退（1711）、解锁等待（1758/1762）。
- 能说清「为什么不会丢事件」和「为什么唤醒管道的读端要非阻塞」。
- 能完成 Stage 6 的 `getevent` 与 `dumpsys input` 对照。

---

## 回到专题

读完回到 [`EventHub与输入设备节点.md`](../02_eventhub/EventHub与输入设备节点.md)：

- 第 1.2 节「为什么」——六条设计动机逐条用本文 Stage 1/3/5 的行号验证。
- 第 2.1-2.6 节——按 Stage 1→5 顺序重读；注意 2.3 的流程图与本文 Stage 2 的优先级一致。
- 第 3 章两张时序图——对照「首次扫描」与「热插拔」两条路。
- 第 4 章 Q2/Q4/Q5/Q8——重点检验签名、fd 分类、字段转换、热插拔。
- 第 6 章「边界说明」——确认哪些属内核、哪些属 reader。
- 第 8.3 节「版本差异」——与本文卡点 2/3/9 对照。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
