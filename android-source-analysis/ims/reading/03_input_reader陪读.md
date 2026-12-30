# InputReader 与事件加工 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/03_input_reader/InputReader与事件加工.md`](../03_input_reader/InputReader与事件加工.md)（设计动机、mapper 家族、面试答案在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：读过 [`02_eventhub陪读.md`](02_eventhub陪读.md)，知道 `RawEvent` 的六个字段与 `FIRST_SYNTHETIC_EVENT` 阈值；知道 `InputMapper` 是「把原始码翻译成语义事件」的插件；了解 C++ 的 lambda 与 `std::vector`。
> **预计时长**：2.5 小时（Stage 1-2 各 25 分钟，Stage 3-5 各 35 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。所有行号由 `ssh aosp-host "grep -n / sed -n"` 实地核出；与专题不一致处已列入「卡点清单」。

**一句话先记住**：reader 的活是「**分流 + 批处理 + 逐事件派给 mapper + 锁外 flush**」。它自己不解析按键码，也不做触摸算法——那些都在 `InputMapper` 里；它也不直接把事件交给 dispatcher，中间隔着 `UnwantedInteractionBlocker` 与 `InputClassifier`。

**关键行号速查表**：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| 构造（`mGeneration=1`、首次拉配置） | `frameworks/native/services/inputflinger/reader/InputReader.cpp` | 43 / 52 / 57 |
| `start()` / `stop()` | 同上 | 63 / 67-68 / 72 |
| `loopOnce` | 同上 | 81（锁 87、取事件 103、flush 142） |
| 存活报告 | 同上 | 107 |
| `processEventsLocked` | 同上 | 145（阈值 149、batch 161、三类合成 164/167/170） |
| `addDeviceLocked` | 同上 | 183 |
| `createDeviceLocked` | 同上 | 270 / 282 / 285 |
| mapper 装配清单 | `.../reader/InputDevice.cpp` | 144（160/165/170/196-197/202/207/209/230） |
| `InputDevice::process` | 同上 | 376（SYN_DROPPED 400-403、派发 405-407） |
| 键盘规范化 | `.../reader/mapper/KeyboardInputMapper.cpp` | 271 / 277 / 346 / 353 / 357 |
| `EventHub::mapKey` | `.../reader/EventHub.cpp` | 985 / 995 / 1003 |
| 入队 / 锁外 flush | `.../InputListener.cpp` | 345 / 347 / 380 / 382 |
| 下游第一棒（blocker） | `frameworks/native/services/inputflinger/UnwantedInteractionBlocker.cpp` | 323 / 328 |
| 下游第二棒（classifier） | `frameworks/native/services/inputflinger/InputClassifier.cpp` | 424 / 430 |
| `EVENT_BUFFER_SIZE` | `.../reader/include/InputReader.h` | 173 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant IR as InputReader
    participant EH as EventHub
    participant DEV as InputDevice
    participant MPR as KeyboardInputMapper
    participant QIL as QueuedInputListener
    participant BLK as UnwantedInteractionBlocker
    participant CLS as InputClassifier
    participant DISP as InputDispatcher
    IR->>IR: loopOnce 算 timeoutMillis 后放锁 行 87 103
    IR->>EH: getEvents 行 103
    EH-->>IR: 返回 RawEvent 数组
    IR->>IR: processEventsLocked 分流 行 145 阈值 行 149
    alt 合成事件
        IR->>IR: addDeviceLocked 行 165 或 removeDeviceLocked 行 168
        IR->>IR: handleConfigurationChangedLocked 行 171
    else 真实事件
        IR->>DEV: 按 deviceId 组 batch 调 processEventsForDeviceLocked 行 151-157
        DEV->>MPR: process 逐事件 for_each_mapper_in_subdevice 行 405-407
        MPR->>QIL: notifyKey 入队 NotifyKeyArgs 行 357
    end
    IR->>IR: 重新持锁执行 processEventsLocked 行 106-110
    IR->>QIL: flush 锁外 行 142
    QIL->>BLK: args notify mInnerListener 行 382
    BLK->>CLS: 转发事件 行 323-328
    CLS->>DISP: 转发事件 行 424-430
    DISP-->>CLS: 分发完成
    IR->>IR: 通知 policy 设备列表变化 行 132
    IR->>IR: mReaderIsAliveCondition notify_all 行 107
```
**看图要点**：reader 的主链是「锁内算超时、放锁取事件、锁内分流加工并组 batch、逐事件派给 mapper、`QueuedInputListener` 入队后锁外 flush」，下游依次经过 `UnwantedInteractionBlocker` 与 `InputClassifier` 才到 dispatcher。

---

## Stage 1：构造与启动——`EventHub` 是注入的，listener 是 blocker

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\reader\InputReader.cpp` 行 **43-79**；
- `源码根目录\frameworks\native\services\inputflinger\reader\InputReaderFactory.cpp` 行 **23-26**。

**先看什么（带着问题）**：
1. 构造的三个入参分别由谁提供？
2. 行 57 `refreshConfigurationLocked(0)` 会跨到 Java 吗？跑在哪条线程？
3. `mGeneration` 初值是多少？它表示什么？
4. `start()` 里的 lambda 捕获了 `this`，唤醒函数绑到谁？
5. `stop()` 为什么第一条判断是「不能从自己线程停自己」？

**答案要点（读完核对）**：
1. `createInputReader`（Factory 行 23-25）在同一表达式里 `make_unique<EventHub>()`，并把 `policy`（来自 `NativeInputManager`）与 `listener`（本基线是 `UnwantedInteractionBlocker`，`InputManager.cpp` 行 65-66）传进来。**EventHub 由 reader 独占**。
2. 会跨。`refreshConfigurationLocked` 内部调 `mPolicy->getReaderConfiguration`，实现者是 JNI 的 `NativeInputManager`，最终问到 Java IMS。此刻跑在**调用 `new InputManager` 的那条线程**（system_server 主线程），不是 reader 线程——因为线程还没起。
3. `mGeneration(1)`（行 52），是**设备列表版本号**，设备增删时 bump；不是设备 ID。
4. 行 67-68：`std::make_unique<InputThread>("InputReader", [this]{ loopOnce(); }, [this]{ mEventHub->wake(); })`。唤醒函数直接绑 EventHub 的唤醒管道。
5. 行 72-79：`mThread->isCallingThread()` 为真说明在 reader 线程里调 `stop()`，`mThread.reset()` 会 join 自己造成死锁，所以直接返回 `INVALID_OPERATION`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant FACT as InputReaderFactory
    participant IR as InputReader
    participant EH as EventHub
    participant NIM as NativeInputManager
    participant IT as InputThread
    FACT->>EH: make_unique EventHub 行 23-25
    FACT->>IR: createInputReader 传 policy 与 listener 行 23-25
    IR->>IR: mGeneration 置 1 行 52
    IR->>IR: mQueuedListener 保存 blocker 行 49
    IR->>NIM: refreshConfigurationLocked 行 57 调 getReaderConfiguration
    NIM-->>IR: 返回 reader 配置 跨到 Java IMS
    IR->>IT: make_unique InputThread 名字 InputReader 行 67-68
    IT->>EH: 唤醒函数绑定 mEventHub wake 行 67-68
    Note over IR: 配置拉取跑在 system_server 主线程 线程还没起
    IR->>IR: stop 时先检查 isCallingThread 行 72-79
```
**看图要点**：`EventHub` 由 `createInputReader` 同一表达式创建并注入，policy 来自 `NativeInputManager`、listener 是 blocker；配置拉取发生在构造期、跑在调用线程而非 reader 线程。

**自测问题**：
- 为什么配置拉取放在构造里，而不是等线程起来再拉？（提示：mapper 需要配置才能初始化，构造完必须可用。）
- `mQueuedListener(listener)`（行 49）保存的是谁？（答：blocker；`flush()` 时逐条 `notify` 给它。）

---

## Stage 2：`loopOnce`——一轮心跳的五个动作

**打开**：`源码根目录\frameworks\native\services\inputflinger\reader\InputReader.cpp` 行 **81-143**；`源码根目录\frameworks\native\services\inputflinger\reader\include\InputReader.h` 行 **170-175**。

**先看什么（带着问题）**：
1. 为什么先持锁算 `timeoutMillis`，然后**放锁**去 `getEvents`？
2. 有配置变更时 `timeoutMillis` 为什么设 0？
3. 行 107 的 `notify_all` 是给谁看的？
4. `processEventsLocked` 在锁内还是锁外执行？
5. 行 142 的 `flush()` 为什么必须在锁外？注释怎么说的？

**答案要点（读完核对）**：
1. 行 87 持锁只做「读状态、算超时」，行 103 调 `getEvents` 时必须放锁——否则 EventHub 内部 `epoll_wait` 期间 reader 锁被长期占用，其它线程（policy 回调、`getScanCodeState`）会全部阻塞。
2. 行 95 `timeoutMillis = 0`：让 `getEvents` 不要阻塞，立刻返回，好让本轮把新配置应用到 mapper。
3. `mReaderIsAliveCondition.notify_all()`，配合 `InputReader::monitor()`（行 877）与 `InputManager::monitor()`（`InputManager.cpp` 行 125-129），是 native 侧的存活心跳（Java 的 Watchdog 是另一套）。
4. 锁内。行 106 重新 `scoped_lock`，行 110 调 `processEventsLocked`；整个事件加工过程持锁，保证设备增删与事件处理不交错。
5. 注释 135-141 原文：listener 可能回调 reader 的 `getScanCodeState`，或阻塞在另一条同样想拿 reader 锁的线程上，**持锁 flush 会死锁**。所以入队在锁内、推送在锁外。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IT as InputThread
    participant IR as InputReader
    participant EH as EventHub
    participant BLK as UnwantedInteractionBlocker
    IT->>IR: loopOnce 行 81
    IR->>IR: 持锁读状态算 timeoutMillis 行 87
    alt 有配置变更
        IR->>IR: timeoutMillis 置 0 行 95
    end
    IR->>IR: 放锁 行 103
    IR->>EH: getEvents timeoutMillis buffer 256 条
    EH-->>IR: 返回 RawEvent
    IR->>IR: 重新加锁 行 106
    IR->>IR: mReaderIsAliveCondition notify_all 行 107
    IR->>IR: processEventsLocked 行 110
    alt oldGeneration 变化
        IR->>IR: 取新设备列表 行 124-126
        IR->>BLK: 锁外通知 policy 行 132
    end
    IR->>BLK: flush 锁外 行 142
    Note over IR: 持锁 flush 会死锁 注释 行 135-141
```
**看图要点**：`loopOnce` 一轮五个动作——锁内算超时、放锁取事件、重新持锁加工、按 generation 变化通知、锁外 flush；`EVENT_BUFFER_SIZE` 为 256。

**自测问题**：
- 一轮最多处理多少个 `RawEvent`？（答：`EVENT_BUFFER_SIZE = 256`，InputReader.h 行 173。）
- 行 124-126 比较 `oldGeneration` 的目的是什么？（答：设备列表变了就取新列表，行 132 在锁外通知 policy。）

---

## Stage 3：`processEventsLocked`——唯一的分岔口

**打开**：`源码根目录\frameworks\native\services\inputflinger\reader\InputReader.cpp` 行 **145-181**；对照 `EventHub.h` 行 **229-240**。

**先看什么（带着问题）**：
1. 分流的唯一依据是什么？
2. 为什么真实事件要「按 deviceId 组 batch」？遇到什么就截断？
3. 三类合成事件分别调用谁？
4. `FINISHED_DEVICE_SCAN` 为什么要单独触发一次「全局 meta 状态重算」？
5. `count` 与 `rawEvent` 指针怎么推进？会不会漏事件？

**答案要点（读完核对）**：
1. `type < EventHubInterface::FIRST_SYNTHETIC_EVENT`（行 149）。阈值是 `DEVICE_ADDED = 0x10000000`（EventHub.h 行 232/239）。
2. 行 151-157：同一设备、且后续事件仍是非合成事件才并入 batch；一旦换设备或遇到合成事件立即 `break`。这样一次 `SYN_REPORT` 周期内的三元组能一起交给同一个 mapper，保持原子性。
3. `DEVICE_ADDED` → `addDeviceLocked`（行 165）；`DEVICE_REMOVED` → `removeDeviceLocked`（行 168）；`FINISHED_DEVICE_SCAN` → `handleConfigurationChangedLocked`（行 171）。
4. `handleConfigurationChangedLocked`（行 330-337）做两件事：`updateGlobalMetaStateLocked()` 重算全局 meta 状态（它依赖当前所有设备的集合，扫描结束才完整），再入队 `NotifyConfigurationChangedArgs`（行 335-336）通知下游。**不是**重新读 `.idc`——`.idc` 在 EventHub 打开设备时就加载了。
5. 行 192-193 `count -= batchSize; rawEvent += batchSize;`，与开头 `for (const RawEvent* rawEvent = rawEvents; count;)` 配合，指针与剩余数同步推进，不会重复也不会漏。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IR as InputReader
    participant DEV as InputDevice
    IR->>IR: processEventsLocked 行 145
    loop 遍历 rawEvent 与 count 行 192-193
        alt type 小于 FIRST_SYNTHETIC_EVENT 行 149
            IR->>IR: 同设备连续事件组 batch 行 151-157
            IR->>DEV: processEventsForDeviceLocked 只传 batchSize
        else DEVICE_ADDED 行 164
            IR->>IR: addDeviceLocked 行 165
        else DEVICE_REMOVED
            IR->>IR: removeDeviceLocked 行 168
        else FINISHED_DEVICE_SCAN
            IR->>IR: handleConfigurationChangedLocked 行 171
            IR->>IR: updateGlobalMetaStateLocked 并入队通知 行 330-337
        end
        IR->>IR: count 减 batchSize 指针前移 行 192-193
    end
```
**看图要点**：唯一分岔口是 `type` 与 `FIRST_SYNTHETIC_EVENT` 阈值——真实事件按 deviceId 组 batch 交给 `InputDevice`，三类合成事件分别走增删设备与扫描结束重算全局 meta 状态。

**自测问题**：
- 若 batch 里混进一个 `DEVICE_ADDED`，会发生什么？（答：batch 在它之前截断，它自己走合成事件分支。）
- 为什么 `processEventsForDeviceLocked` 只传 `batchSize` 而不是整个 `count`？（答：一个 batch 只对应一个设备，mapper 不能看到别的设备的事件。）

---

## Stage 4：设备与 mapper——descriptor 复用 + 按 classes 装配

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\reader\InputReader.cpp` 行 **183-190**、**270-287**；
- `源码根目录\frameworks\native\services\inputflinger\reader\InputDevice.cpp` 行 **144-231**。

**先看什么（带着问题）**：
1. `addDeviceLocked` 第一件事为什么是按 `eventHubId` 判重？
2. `createDeviceLocked` 按什么字段找「同一物理设备」？找到后做什么？
3. 没找到时 `deviceId` 怎么定？为什么 `eventHubId < END_RESERVED_ID` 时直接复用？
4. 一个设备能挂几个 mapper？`TOUCH_MT` 与 `TOUCH` 会同时挂吗？
5. 装配完为什么一定要 `bumpGeneration()`？

**答案要点（读完核对）**：
1. 行 184-187：合成事件可能重复上报（inotify + 扫描），已存在就告警返回，避免覆盖正在使用的设备对象。
2. 按 `identifier.descriptor`（272-275）在 `mDevices` 里查找；命中则复用同一个 `InputDevice`（行 279），只把新的 event 节点挂上去。这就是「一个物理键盘有多个 event 节点」时仍表现为一个逻辑设备的原因。
3. 行 281-283：`eventHubId < END_RESERVED_ID` 时直接用 `eventHubId`（保留 ID 段语义固定），否则 `nextInputDeviceIdLocked()` 分配新 ID，并 `bumpGenerationLocked()`。
4. 可以挂多个（switch、键盘、触摸可并存）。`TOUCH_MT` 与 `TOUCH` 是 `if / else if`（InputDevice.cpp 行 206-210），互斥；段末行 230 `bumpGeneration()` 标记设备已变化。
5. 让 reader 在 `loopOnce` 行 124 检测到 generation 变化，进而在行 132 通知 Java 设备列表更新；不 bump 则上层永远看不到新设备。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IR as InputReader
    participant DEV as InputDevice
    participant EH as EventHub
    IR->>IR: addDeviceLocked 按 eventHubId 判重 行 184-187
    IR->>IR: createDeviceLocked 行 270
    IR->>EH: 按 identifier.descriptor 查找已有设备 行 272-275
    alt 命中同一物理设备
        EH-->>IR: 复用 InputDevice 只挂新 event 节点 行 279
    else 未命中
        IR->>IR: eventHubId 小于 END_RESERVED_ID 直接复用 行 281-283
        IR->>IR: 否则 nextInputDeviceIdLocked 并 bumpGenerationLocked
    end
    IR->>DEV: addEventHubDevice 按 classes 装配 mapper 行 144-231
    Note over DEV: TOUCH_MT 与 TOUCH 是 if else if 互斥 行 206-210
    IR->>IR: bumpGeneration 标记设备变化 行 230
    Note over IR: loopOnce 行 124 检测 generation 变化 再通知 Java
```
**看图要点**：设备按 descriptor 复用逻辑对象、按 classes 装配多个 mapper；`TOUCH_MT` 与 `TOUCH` 互斥；装配完 `bumpGeneration` 才会被 `loopOnce` 感知并通知上层。

**自测问题**：
- `classes` 从哪来？（答：EventHub 用 `EVIOCGBIT` 推导，见 02 篇 Stage 4。）
- 为什么 `addEventHubDevice` 里对每个 event 节点单独建 `InputDeviceContext`？（提示：每个节点的 fd、能力位、`.idc` 可能不同。）

---

## Stage 5：逐事件派发 + 规范化 + 入队

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\reader\InputDevice.cpp` 行 **376-411**；
- `源码根目录\frameworks\native\services\inputflinger\reader\mapper\KeyboardInputMapper.cpp` 行 **271-282**、**338-358**；
- `源码根目录\frameworks\native\services\inputflinger\reader\EventHub.cpp` 行 **985-1010**；
- `源码根目录\frameworks\native\services\inputflinger\InputListener.cpp` 行 **345-353**、**380-386**。

**先看什么（带着问题）**：
1. `InputDevice::process` 为什么逐事件遍历，而不是让每个 mapper 批量处理全部事件？
2. 遇到 `SYN_DROPPED` 后，哪些事件被丢？什么时候恢复？
3. `policyFlags` 的第一层来源是什么文件？第二层由谁补？
4. `NotifyKeyArgs` 在哪一行打包、哪一行入队？
5. `flush()` 把事件推给谁？为什么这一步不能在 mapper 里做？

**答案要点（读完核对）**：
1. 注释 377-381：mapper 有必须按接收顺序交错的副作用（摇杆移动与手柄按键由不同 mapper 处理，但顺序必须保持）。所以逐事件 `for_each_mapper_in_subdevice`（405-407）。
2. 行 400-403：`EV_SYN/SYN_DROPPED` 表示内核缓冲溢出，置 `mDropUntilNextSync = true` 并 `reset(when)`；之后普通事件被静默丢弃（389-399），直到 `EV_SYN/SYN_REPORT` 清除标志（390-391）。**宁可丢一整帧，不处理半包状态**。
3. 第一层来自 `.kl` 键盘布局文件：`KeyboardInputMapper::processKey` 行 277 调 `mapKey(..., &policyFlags)`，最终到 `EventHub::mapKey`，KCM 命中时 flags 为 0（995），否则 `keyLayoutMap->mapKey(..., outFlags)`（1003）。第二层是 `POLICY_FLAG_PASS_TO_USER`，由 dispatcher 入队前的 JNI 策略回调补（04 篇 Stage 6），reader 不产生。
4. 行 344-347 对外部键盘按下追加 `POLICY_FLAG_WAKE`；行 353-356 构造 `NotifyKeyArgs`；行 357 `getListener().notifyKey(&args)` 入队。
5. `QueuedInputListener::flush()`（380-385）逐条 `args->notify(mInnerListener)`（382），推到 blocker。不能在 mapper 里直接推——那时 reader 还持着 `mLock`（Stage 2 第 5 点）。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant DEV as InputDevice
    participant MPR as KeyboardInputMapper
    participant EH as EventHub
    participant QIL as QueuedInputListener
    participant BLK as UnwantedInteractionBlocker
    DEV->>DEV: process 逐事件遍历 行 376-411
    alt EV_SYN 且 SYN_DROPPED
        DEV->>DEV: mDropUntilNextSync 置 true 并 reset 行 400-403
    else EV_SYN 且 SYN_REPORT
        DEV->>DEV: 清除 mDropUntilNextSync 行 390-391
    else 普通事件
        DEV->>MPR: for_each_mapper_in_subdevice 行 405-407
        MPR->>EH: processKey 调 mapKey 取 policyFlags 行 277 行 1003
        EH-->>MPR: 返回 keyCode 与 outFlags
        MPR->>MPR: 封装 NotifyKeyArgs 行 353-356 追加 POLICY_FLAG_WAKE 行 344-347
        MPR->>QIL: getListener notifyKey 入队 行 357
    end
    QIL->>BLK: flush 锁外 args notify mInnerListener 行 380-385
    Note over QIL: 不能在 mapper 里直接推 reader 还持着 mLock
```
**看图要点**：`InputDevice::process` 逐事件保证 mapper 副作用顺序，`SYN_DROPPED` 触发丢弃到下一个 `SYN_REPORT`；`policyFlags` 第一层来自 `mapKey`，入队后由 `QueuedInputListener` 在锁外 flush 推给 blocker。

**自测问题**：
- 映射失败（`mapKey` 返回非 0）时 `keyCode` 与 `policyFlags` 分别是什么？（答：`AKEYCODE_UNKNOWN`、0，行 279-281。）
- 为什么按键重复标志 `POLICY_FLAG_DISABLE_KEY_REPEAT` 在 reader 侧加？（提示：由设备参数 `handlesKeyRepeat` 决定，行 349-351。）

---

## Stage 6：动手验证——把「原始三元组」和「语义事件」对上

**打开**：不需要新源码。

```bash
adb shell dumpsys input | sed -n '/Input Reader State/,/Input Dispatcher State/p'  # 设备/classes/mapper
adb shell getevent -lt /dev/input/event0                                          # RawEvent 侧
adb shell dumpsys input | grep -iE "KeyLayoutFile|KeyCharacterMapFile"            # policyFlags 来源
adb shell dumpsys input | grep -i "Generation"                                    # 设备列表版本
```

**观察重点**：`getevent` 的 `type/code/value` 是 mapper 的**输入**；`dumpsys input` 里设备条目下的 `Sources`/`KeyboardType`/mapper 名称是装配结果（Stage 4）；两者对照就能看出「规范化」到底改了什么。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant DEV as 开发者
    participant ADB as adb shell
    participant IR as InputReader
    participant KRN as 输入设备节点
    DEV->>ADB: dumpsys input 截取 Input Reader State
    ADB->>IR: dump 设备与 mapper 信息
    IR-->>ADB: 返回 Sources KeyboardType 与 mapper 名称
    ADB-->>DEV: 对应 Stage 4 的装配结果
    DEV->>ADB: getevent -lt /dev/input/event0
    ADB->>KRN: 读取原始 input_event
    KRN-->>ADB: type code value
    ADB-->>DEV: 对应 mapper 的输入侧
    DEV->>ADB: dumpsys input grep KeyLayoutFile
    ADB-->>DEV: 返回 policyFlags 来源与 Generation
    DEV->>ADB: dumpsys input grep Generation
    ADB-->>DEV: 核对 InputReader.cpp 行 282 与 InputDevice.cpp 行 230
    Note over DEV,ADB: 两侧对照看出规范化到底改了什么
```
**看图要点**：`getevent` 给出 mapper 的原始输入，`dumpsys input` 给出装配后的 `Sources`、`KeyboardType`、mapper 名称与 `Generation`，两边对照即可验证规范化与设备版本核对。

**自测问题**：`dumpsys input` 里 `Generation` 不变，但确实插了新设备，最可能是哪一行没执行？（提示：`bumpGenerationLocked` / `bumpGeneration`，InputReader.cpp 282、InputDevice.cpp 230。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **reader 不直连 dispatcher**：下游是 `UnwantedInteractionBlocker`（`UnwantedInteractionBlocker.cpp` 行 323/328）→ `InputClassifier`（`InputClassifier.cpp` 行 424/430）→ dispatcher。装配见 `InputManager.cpp` 行 63-66。
2. **本基线没有 `InputReaderThread` 类**：线程是 `InputThread` + lambda（`InputReader.cpp` 67-68）。按老博客找 `InputReaderThread.cpp` 会失败。
3. **`PASS_TO_USER` 不是 mapper 设的**：mapper 只产出 `.kl` 带来的初级 flags；`PASS_TO_USER` 由 JNI 策略回调在 dispatcher 入队前补。
4. **`flush` 在锁外是硬约束**（注释 135-141），不是优化。
5. **`SYN_DROPPED` 是恢复信号，不是错误事件**：它触发「丢弃到下一个 `SYN_REPORT`」。
6. **`mGeneration` 是设备列表版本号**，不是设备 ID，也不是事件序号。
7. **合成事件与真实事件走两条完全不同的路**：合成事件只改 `mDevices`，不产生 `NotifyXxxArgs`。
8. **`processEventsLocked` 的 case 行号**：本文核实 `case DEVICE_ADDED` 在 **164**、实际调用在 165；专题写 165 指调用行，两者不冲突，但查 `case` 标签时用 164。
9. **下行链路文件路径**：blocker/classifier 在 `frameworks/native/services/inputflinger/` 根目录（不是 `reader/` 子目录），容易在 `reader/` 里白找。

---

## 通关标准

- 能讲出主链：**`loopOnce` 算超时 → `getEvents` → `processEventsLocked` 分流 → 合成事件改设备 / 真实事件按 deviceId 组 batch → `InputDevice::process` 逐事件 → mapper 规范化并附 policyFlags → `QueuedInputListener` 入队 → 锁外 `flush`**。
- 能指出关键分支：阈值 149、batch 151-157、descriptor 复用 272-279、mapper 装配 160-224、`SYN_DROPPED` 400-403、锁外 flush 142。
- 能说清「为什么 batch」「为什么 flush 在锁外」「policyFlags 的两层来源」。
- 能完成 Stage 6 的 `getevent` 与 `dumpsys input` 对照。

---

## 回到专题

读完回到 [`InputReader与事件加工.md`](../03_input_reader/InputReader与事件加工.md)：

- 第 1.2 节六条「为什么」——逐条用本文 Stage 1-5 的行号验证。
- 第 2.1-2.6 节——按 Stage 顺序重读；2.6 的 policyFlags 链路要对照本文 Stage 5 第 3 点。
- 第 3.1 节时序图——确认触摸事件走的是 `MultiTouchInputMapper` 分支。
- 第 4 章 Q1/Q2/Q3/Q6/Q8——重点检验分工、loopOnce 结构、分流、`SYN_DROPPED`、flush 死锁。
- 第 6 章「边界说明」——确认 JNI 策略回调与 mapper 内部算法的归属。
- 第 8.3 节「版本差异」——与本文卡点 1/2 对照。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
