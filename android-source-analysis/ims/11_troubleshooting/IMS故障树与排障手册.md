# IMS 故障树与排障手册（功能 11）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 深度案例库：本文是「症状速查表」；10 个从发现、取证到修复的完整模拟故障复盘见 [perf_debug 深度案例库](../../perf_debug/06_deep_cases/README.md)。

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/base/services/core/java/com/android/server/input/InputManagerService.java`、`frameworks/native/services/inputflinger/reader/InputReader.cpp`、`EventHub.cpp`、`frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`、`frameworks/native/libs/input/`。
> 一句话摘要：输入问题不要一上来就换触摸屏或重刷系统。IMS 的故障几乎都能落到四层——**EventHub 有没有读到事件、InputReader 有没有正确解析、InputDispatcher 有没有找到目标并送达、App/Window 有没有在超时内 ack**。按层取证，比盲试快得多。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

IMS（InputManagerService）负责把内核输入设备的事件，变成 App 能收到的 `MotionEvent`/`KeyEvent`。它由四段组成：

| 段 | 位置 | 职责 |
|---|---|---|
| EventHub | InputReader 进程内 | 从 `/dev/input`、`/dev/uinput` 读原始事件，处理设备热插拔 |
| InputReader | `inputflinger` 线程 | 解析原始事件、做设备映射、生成 `NotifyMotionArgs`/`NotifyKeyArgs` |
| InputDispatcher | `inputflinger` 线程 | 找焦点窗口/触摸目标、入队、通过 InputChannel 派发、等 ack、超时发 ANR |
| App/Window | App 进程 + WMS | `ViewRootImpl` 收事件、分发到 View、ack 回 Dispatcher |

**排障的本质**：判断事件停在了哪一段。停在第 1 段是驱动/设备；第 2 段是映射/配置；第 3 段是焦点/ANR/Channel；第 4 段是 App 主线程或 Window 状态。

### 1.2 为什么（Why）——为什么要按层排障

1. **输入链路跨进程、跨线程**：Reader 与 Dispatcher 在 `inputflinger`，App 在另一个进程；只看 App 日志会漏掉前面三段。
2. **ANR 不等于 App 卡死**：`processAnrsLocked`（`InputDispatcher.cpp:698`）既可能因为 App 没 ack，也可能因为「没有焦点窗口」（`processNoFocusedWindowAnrLocked:672`）。
3. **触摸无响应可能是 WMS 焦点问题**：`findFocusedWindowTargetsLocked`（`:1915`）找不到窗口时，事件不会送达 App。
4. **热插拔有独立路径**：EventHub 的设备增删会走 `notifyInputDevicesChanged`（`InputManagerService.java:2811`），与普通事件不同。
5. **注入事件与真实事件不同**：`injectInputEvent` 走权限与策略校验，失败不一定会出现在 App 日志里。

### 1.3 怎么做（How）

一句话：**先确认事件有没有从内核读出来（getevent）→ 再看 Reader 有没有解析成目标设备（dumpsys input）→ 再看 Dispatcher 有没有找到目标/是否 ANR（dumpsys input + ANR trace）→ 最后看 App 主线程与 Window 状态（dumpsys window + traces）。**

```mermaid
graph TD
    DEV["输入设备 /dev/input"]
    EH["EventHub getEvents 行1533"]
    IR["InputReader loopOnce 行81"]
    ID["InputDispatcher dispatchOnce 行630"]
    FW["findFocusedWindowTargetsLocked 行1915"]
    CH["InputChannel 派发"]
    APP["App ViewRootImpl"]
    ANR["processAnrsLocked 行698"]
    DEV --> EH --> IR --> ID --> FW --> CH --> APP
    ID --> ANR
```

**评述**：图中 `ANR` 不是一条独立支路，而是 Dispatcher 在等待 ack 超时后的判定；所以排查 ANR 时既要看 App 主线程，也要看 Dispatcher 的等待队列。

---

## 2. 核心代码剖析

### 2.1 知识点一：EventHub 是「有没有事件」的第一现场

```cpp
// frameworks/native/services/inputflinger/reader/EventHub.cpp 行 1533（实测）
size_t EventHub::getEvents(int timeoutMillis, RawEvent* buffer, size_t bufferSize) {
    // 从 epoll 等待设备 fd，把 input_event 转成 RawEvent
}
```

**这段在做什么**：EventHub 用 epoll 监听所有输入设备 fd，把内核 `input_event` 读成 `RawEvent`，并处理 `DEV_ADD/DEV_REMOVE` 等元事件。

**排障用法**：

```bash
# 1. 看内核有没有事件（绕过 Android 框架）
adb shell getevent -lt /dev/input/eventX
# 2. 看 Android 认到了哪些设备
adb shell dumpsys input | sed -n '/Input Devices/,/Input Reader/p'
```

**判据**：

- `getevent` 有事件、`dumpsys input` 没有对应设备 → 设备节点权限/SELinux/EventHub 过滤。
- `getevent` 没事件 → 驱动、设备树、供电、I2C/SPI 总线问题，先别查 IMS。

### 2.2 知识点二：InputReader 的解析与设备映射

```cpp
// frameworks/native/services/inputflinger/reader/InputReader.cpp 行 81-110（实测）
void InputReader::loopOnce() {
    size_t count = mEventHub->getEvents(timeoutMillis, mEventBuffer, EVENT_BUFFER_SIZE); // 行 103
    if (count) {
        processEventsLocked(mEventBuffer, count);   // 行 110
    }
}
```

**这段在做什么**：Reader 把 RawEvent 按设备分类，交给 `MultiTouchInputMapper`、`KeyboardInputMapper`、`SwitchInputMapper` 等 mapper，生成 Android 输入事件。

**常见故障**：

| 现象 | 可能原因 | 证据 |
|---|---|---|
| 触摸坐标整体偏移 | 触摸屏标定/`IDC` 配置错误 | `dumpsys input` 的 device 配置、`/vendor/usr/idc/*.idc` |
| 多点触控只认一个点 | `IDC` 的 `touch.touchSize`/slot 协议不匹配 | `getevent` 看 `ABS_MT_SLOT/TRACKING_ID` |
| 按键全变 HOME | keylayout 映射错误 | `/vendor/usr/keylayout/*.kl`、`dumpsys input` |
| 手套模式无效 | 厂商触摸驱动/策略未启用 | `dumpsys input` 设备能力、厂商节点 |

**评述**：Reader 层的问题通常表现为「事件有，但坐标/键值/多点不对」，而不是完全没事件。

### 2.3 知识点三：Dispatcher 的找目标与派发

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 630-746（实测）
void InputDispatcher::dispatchOnce() {
    // ...
    dispatchOnceInnerLocked(&nextWakeupTime);       // 行 639
}
void InputDispatcher::dispatchOnceInnerLocked(nsecs_t* nextWakeupTime) {
    // ...
    findFocusedWindowTargetsLocked(currentTime, *entry, inputTargets, nextWakeupTime); // 行 1611/1713
}
```

```cpp
// 行 1915、3260（实测）
InputEventInjectionResult InputDispatcher::findFocusedWindowTargetsLocked(...);
void InputDispatcher::startDispatchCycleLocked(nsecs_t currentTime, ...);
```

**这段在做什么**：Dispatcher 从队列取事件，按类型找目标（焦点窗口、触摸窗口、无障碍窗口），把事件写进目标 `InputChannel`，然后等 App ack。

**常见故障**：

- 点击位置对、但事件送到了错误的窗口 → 焦点/触摸区域（`touchableRegion`）问题，回到 WMS 查。
- 事件在 Dispatcher 队列里堆积 → App 主线程慢或 Channel 阻塞。
- `startDispatchCycleLocked` 报 Channel 已关闭 → App 进程死亡/窗口移除，事件被丢弃。

**关键日志**：

```bash
adb logcat -s InputDispatcher InputReader InputManagerService
# 常见关键字：channel is broken、Dropping event、Waiting for application to become ready
```

### 2.4 知识点四：ANR 的两条路径

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 672-730（实测）
void InputDispatcher::processNoFocusedWindowAnrLocked() { ... onAnrLocked(mAwaitedFocusedApplication); } // 行 672-690
nsecs_t InputDispatcher::processAnrsLocked() {
    // 连接等待超时
    connection->responsive = false;   // 行 726
    onAnrLocked(connection);          // 行 729
}
```

```cpp
// 行 5849 / 5884（实测）
void InputDispatcher::onAnrLocked(const sp<Connection>& connection);
void InputDispatcher::onAnrLocked(std::shared_ptr<InputApplicationHandle> application);
```

**两条 ANR**：

1. **Connection ANR**：事件已派发，App 超过窗口超时没 ack。看 App 主线程 trace。
2. **No focused window ANR**：有焦点应用但没有焦点窗口，Dispatcher 等窗口超时。看 WMS 焦点/窗口添加。

**取证**：

```bash
adb shell dumpsys input | sed -n '/Input Dispatcher State/,/Input Dispatcher State/p'
adb shell ls /data/anr/
adb shell cat /data/anr/anr_* | head -100
```

**评述**：`processAnrsLocked` 的 `mAnrTracker` 是「谁在等、等了多久」的核心表；`updateLastAnrStateLocked`（`:5896`）会把最后状态写进 ANR 报告，排障时优先看这段。

### 2.5 知识点五：InputChannel 与注入事件

```java
// frameworks/base/services/core/java/com/android/server/input/InputManagerService.java 行 696（实测）
public InputChannel monitorInput(String inputChannelName, int displayId) { ... }
// 行 2811（实测）
private void notifyInputDevicesChanged(InputDevice[] inputDevices) { ... }
```

**InputChannel**：Dispatcher 与 App 之间的一对 socketpair。App 端 `ViewRootImpl` 持有 client 端；窗口移除/进程死亡会导致 channel broken。

**注入事件**：

```bash
adb shell input tap 500 500
adb shell input keyevent 3
```

**常见失败**：

- `input` 命令无权限 → shell 权限/SELinux。
- 注入事件被策略拦截 → `InputManagerService.injectInputEvent` 的权限校验。
- 注入事件到了错误 display → `--display` 参数/多屏焦点。

---

## 3. 执行流程与故障定位（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant DEV as 输入设备
    participant EH as EventHub
    participant IR as InputReader
    participant ID as InputDispatcher
    participant WMS as WMS 焦点
    participant APP as App
    DEV->>EH: input_event
    EH->>IR: RawEvent
    IR->>ID: NotifyMotionArgs 或 NotifyKeyArgs
    ID->>WMS: 查询焦点窗口
    WMS-->>ID: 目标窗口与 Channel
    ID->>APP: 通过 InputChannel 派发
    APP-->>ID: finish ack
    Note over ID: 超时未 ack 则 onAnrLocked
```

**定位顺序**：

1. `getevent`：内核有没有事件。
2. `dumpsys input`：设备在不在、mapper 配置对不对。
3. `dumpsys input` 的 Dispatcher 段：队列是否堆积、焦点窗口是谁、等待哪个 connection。
4. `dumpsys window`：焦点窗口/触摸区域是否符合预期。
5. `/data/anr` + App traces：主线程是否阻塞。
6. `dumpsys SurfaceFlinger --latency`：如果「点击有反应但画面不动」，可能不是 IMS。

---

## 4. 典型故障 Top 10 与排查答案

### Q1. 触摸完全无响应，怎么定位？
**常考厂商**：小米 / OPPO / 车厂
**考点**：分层取证
**答案**：
- 先 `getevent -lt` 看内核有没有事件；没有则查驱动/供电/设备树。
- 有事件但 `dumpsys input` 没有设备 → EventHub 打开失败/权限/SELinux。
- 设备在、Dispatcher 队列有事件但没送达 → 查焦点窗口与 Channel。
- **加分项**：`dumpsys input` 的 `Input Reader State` 会列出每个设备的 mapper 与能力。

### Q2. 点击位置偏移，怎么判断是 Reader 还是 WMS？
**常考厂商**：vivo / 荣耀
**考点**：坐标链路
**答案**：
- `getevent` 看原始 `ABS_MT_POSITION_X/Y` 是否与屏幕比例一致。
- `dumpsys input` 看设备 `X/Y scale`、`touch.orientation`、`IDC` 配置。
- 原始坐标正确但事件落到错误窗口 → WMS `touchableRegion`/显示变换。
- **加分项**：多屏/旋转时，Dispatcher 会做 display 变换，不能只按单屏坐标判断。

### Q3. 按键全变成 HOME/返回，怎么查？
**常考厂商**：车厂 / 电视
**考点**：keylayout
**答案**：
- 看 `/vendor/usr/keylayout/*.kl` 是否把扫描码映射错。
- `dumpsys input` 的 `KeyLayout` 段确认加载的是哪个文件。
- `getevent` 看扫描码，`input keyevent` 反向验证。
- **加分项**：车机方向盘按键常走 CAN→uinput，需同时查 uinput 注入端。

### Q4. InputDispatcher ANR 和 App ANR 是一回事吗？
**常考厂商**：字节 / 美团
**考点**：ANR 归因
**答案**：
- 不是。InputDispatcher ANR 是「事件等待 ack 超时」或「没有焦点窗口」；App ANR 还可能由 AMS 的 Service/Broadcast 超时触发。
- 看 `/data/anr` 的 `Subject` 与 `Input dispatching timed out` 关键字。
- `processAnrsLocked`（698）与 `onAnrLocked`（5849/5884）是输入侧入口。
- **加分项**：`updateLastAnrStateLocked`（5896）会记录最后焦点窗口与 Channel 状态。

### Q5. 为什么「有焦点应用但没有焦点窗口」也会 ANR？
**常考厂商**：华为 / 车厂
**考点**：焦点窗口
**答案**：
- `processNoFocusedWindowAnrLocked`（672）在等待焦点窗口超时后触发。
- 常见于窗口添加慢、启动白屏、Surface 未就绪、WMS 事务卡住。
- 查 `dumpsys window` 的 `mCurrentFocus`、`mFocusedApp` 与窗口可见性。
- **加分项**：这不是 App 主线程问题，杀 App 不能解决。

### Q6. InputChannel broken 是什么原因？
**常考厂商**：OPPO / vivo
**考点**：Channel 生命周期
**答案**：
- App 进程死亡、窗口移除、`ViewRootImpl` 销毁都会关闭 client 端。
- Dispatcher 写 channel 失败会丢弃事件并打印 `channel is broken`。
- 查 `dumpsys input` 的 connection 状态与 `dumpsys window` 的窗口是否还在。
- **加分项**：热插拔/多屏切换时窗口重建，旧 channel 会被关闭，属正常现象。

### Q7. 事件延迟高，怎么量化？
**常考厂商**：字节 / 游戏厂
**考点**：延迟分解
**答案**：
- 用 `perfetto`/`systrace` 抓 `input` tag：从 `deliverInputEvent` 到 `aq`/`finish`。
- `dumpsys input` 看 Dispatcher 队列深度与等待时间。
- `dumpsys SurfaceFlinger --latency` 看显示延迟，排除渲染侧。
- **加分项**：区分「输入延迟」与「显示延迟」，别把掉帧当输入慢。

### Q8. 热插拔后设备不识别，怎么查？
**常考厂商**：车厂 / 平板
**考点**：EventHub 热插拔
**答案**：
- `getevent -lt` 插拔时看是否有 `add device/remove device`。
- `dumpsys input` 看设备列表是否更新；`notifyInputDevicesChanged`（2811）会通知 WMS/App。
- 查 uevent/驱动/SELinux；USB 设备还要看 `usbhid`。
- **加分项**：部分车机输入走 MCU→uinput，需查 uinput 注入进程。

### Q9. 注入事件（input tap）无效，怎么查？
**常考厂商**：测试 / 车厂
**考点**：inject 权限与策略
**答案**：
- 先确认 shell 有 `INJECT_EVENTS` 权限（userdebug/eng）。
- 查 `InputManagerService.injectInputEvent` 的权限校验与 `dumpsys input` 是否收到。
- 多屏加 `--display`；注入到无焦点 display 会被丢弃。
- **加分项**：`input` 命令与 `Instrumentation.sendPointerSync` 走的策略不同。

### Q10. 多屏/旋转后触摸错位，怎么定位？
**常考厂商**：车厂 / 折叠屏
**考点**：display 变换
**答案**：
- `dumpsys input` 看每个 display 的 `Viewport` 与 `displayId`。
- `dumpsys window displays` 看显示尺寸/旋转/裁剪。
- 原始坐标正确但目标窗口错 → WMS `touchableRegion` 与 display transform。
- **加分项**：虚拟屏/投屏还要看 `DisplayContent` 的 `mDisplayFrames`。

---

## 5. 新手阅读指引

#### 第 1 步：先跑命令，建立证据链
- **读什么**：本文第 3 章定位顺序。
- **为什么读**：输入问题最怕「凭感觉」。
- **答案要点**：getevent → dumpsys input → dumpsys window → traces。
- **自测问题**：`getevent` 有事件但 App 收不到，至少还要查哪两层？

#### 第 2 步：读 Reader
- **读什么**：`InputReader.cpp:81/145`、`EventHub.cpp:1533`。
- **为什么读**：坐标/键值/多点问题都在这里。
- **答案要点**：mapper 按设备类型解析；IDC/keylayout 决定映射。
- **自测问题**：多点触控只认一个点，先看哪个协议字段？

#### 第 3 步：读 Dispatcher
- **读什么**：`InputDispatcher.cpp:630/746/1915/3260/698/5849`。
- **为什么读**：焦点、队列、ANR 都在这。
- **答案要点**：先找目标，再派发，再等 ack；超时两条 ANR 路径。
- **自测问题**：`processNoFocusedWindowAnrLocked` 与 `processAnrsLocked` 的区别？

#### 第 4 步：读 WMS 焦点
- **读什么**：`wms/06_input_focus`、`dumpsys window`。
- **为什么读**：Dispatcher 的目标来自 WMS。
- **答案要点**：焦点窗口/触摸区域/显示变换。
- **自测问题**：点击位置对但事件落到别的窗口，先查什么？

#### 动手验证
```bash
adb shell getevent -lt
adb shell dumpsys input
adb shell dumpsys window | grep -E "mCurrentFocus|mFocusedApp"
adb shell ls /data/anr && adb shell cat /data/anr/anr_* | head -80
adb logcat -s InputDispatcher InputReader InputManagerService
```

---

## 6. 边界说明

**深入分析**：
- EventHub/Reader/Dispatcher 的主链路、ANR 两条路径、Channel 生命周期、焦点与触摸区域。

**简要说明**：
- 触摸驱动、I2C/SPI、MCU→uinput 的厂商实现只讲排查入口，不展开驱动代码。
- WMS 的窗口层级/事务细节见 `wms/` 对应专题，本文只讲与输入的交界。
- 无障碍/手势导航的策略细节只讲对输入分发的影响。

**明确不做**：
- 不把「触摸无响应」一律归因于 IMS；驱动、WMS、App 主线程都可能。
- 不声称所有设备都走 `/dev/input`；车机可能走 uinput/MCU。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["IMS 故障树"]
    SELF --> EH["EventHub 与驱动"]
    SELF --> IR["InputReader"]
    SELF --> ID["InputDispatcher"]
    SELF --> WMS["WMS 焦点与窗口"]
    SELF --> APP["App ViewRootImpl"]
    SELF --> ANR["ANR 与 traces"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| EventHub/驱动 | 原始事件、热插拔 | `EventHub.cpp:1533` | 设备发现与读取 |
| InputReader | 解析/映射 | `InputReader.cpp:81/145` | 坐标、键值、多点 |
| InputDispatcher | 找目标/派发/ANR | `InputDispatcher.cpp:630/1915/698` | 事件路由与超时 |
| WMS | 焦点窗口/触摸区域 | `dumpsys window`、`wms/06_input_focus` | 决定事件给谁 |
| App | 消费/ack | `ViewRootImpl`、`InputChannel` | 业务处理 |
| AMS | ANR 记录/杀进程 | `/data/anr`、`ActivityManagerService` | ANR 归因与处置 |

**逐模块业务说明**：
- **EventHub/驱动**：只负责「有没有原始事件」，不解释语义。
- **InputReader**：把原始事件翻译成 Android 事件；配置错会导致坐标/键值错。
- **InputDispatcher**：决定事件去哪、等多久；它不执行业务。
- **WMS**：提供焦点与触摸区域；窗口状态不对，Dispatcher 再正确也送错。
- **App**：消费事件并 ack；主线程阻塞会反压 Dispatcher。
- **AMS**：记录 ANR、决定是否杀进程；输入 ANR 只是其中一类。

---

## 8. 教学专家补充

### 8.1 易错点

1. **只看 App 日志**：Reader/Dispatcher 在另一个进程，必须先看 `dumpsys input`。
2. **把「无焦点窗口 ANR」当 App 卡死**：它可能是 WMS/窗口添加慢。
3. **忽略 IDC/keylayout**：坐标偏移/按键错乱大多是配置，不是框架 bug。
4. **把显示掉帧当输入延迟**：用 `SurfaceFlinger --latency` 分开看。
5. **多屏只按主屏坐标算**：display transform 会让坐标对不上。

### 8.2 调试入口

```bash
adb shell dumpsys input
adb shell getevent -lt
adb shell dumpsys window | grep -E "mCurrentFocus|mFocusedApp"
adb shell dumpsys activity processes | grep -i anr
adb shell ls /data/anr && adb shell cat /data/anr/anr_* | head -120
adb logcat -s InputDispatcher InputReader InputManagerService ActivityManager
```

### 8.3 版本差异

- Android 13 的 InputDispatcher 在 `inputflinger/dispatcher/`，老版本路径/类名不同。
- `processAnrsLocked` 与 `onAnrLocked` 的分工在新版本有调整；以本基线为准。
- 手势导航/多屏输入策略随版本变化，命令相同但日志关键字可能不同。

### 8.4 面试陷阱

- **陷阱**：「触摸没反应就是触摸屏坏了」——先 getevent。
- **陷阱**：「ANR 就是 App 主线程卡」——输入 ANR 还有「无焦点窗口」路径。
- **高分思路**：按 EventHub → Reader → Dispatcher → WMS → App 五层，每层给一个命令与判据。

### 8.5 与其他专题的衔接

- 输入分发主链路见 `ims/04_input_dispatcher`。
- 焦点与窗口见 `ims/05_focus_target` 与 `wms/06_input_focus`。
- ANR 记录见 `ams/08_error_anr`。
- 显示延迟见 `sf/06_performance`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
