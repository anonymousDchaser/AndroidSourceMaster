# IMS 启动与体系结构 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/01_launch/IMS启动与体系结构.md`](../01_launch/IMS启动与体系结构.md)（原理推导、面试答案、模块关系都在专题里；本文只负责「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」）
> **前置知识**：知道 `system_server` 是 Zygote fork 的第一个 Java 进程；知道 `SystemServiceManager.startService` 靠反射造服务；了解 JNI 里 `native` 方法通过 `JNINativeMethod` 表注册。**不需要**预先知道 `inputflinger` 的对象树。
> **预计时长**：2.5 小时（Stage 1-2 各 25 分钟，Stage 3-4 各 40 分钟，Stage 5 约 20 分钟，Stage 6 约 20 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。本文行号全部由 `ssh aosp-host "grep -n / sed -n"` 在本基线实地核出；与专题正文有出入处以本文为准，差异已汇总在「卡点清单」。

**一句话先记住**：**`InputManagerService`（Java，Binder 门面）≠ `NativeInputManager`（JNI，策略适配器）≠ `InputManager`（native，管线装配者）。** 三个名字都带 "InputManager"，跨了 Java→JNI→C++ 三界，读的时候每跳一次都要问一句「现在是哪种语言、跑在哪条线程」。

**关键行号速查表**：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| 直接 `new`（不走 SystemServiceManager） | `frameworks/base/services/java/com/android/server/SystemServer.java` | 1626 |
| 传给 WMS.main | 同上 | 1642-1643 |
| 注册 Binder 服务 `"input"` | 同上 | 1646-1647 |
| 回填回调 + `start()` | 同上 | 1675 / 1676 |
| `systemRunning()` | 同上 | 3075 |
| IMS 类声明 / 公开构造 | `frameworks/base/services/core/java/com/android/server/input/InputManagerService.java` | 152 / 415-416 |
| 构造内部（Handler / mNative / LocalService） | 同上 | 423 / 426 / 427 / 439 |
| `start()` + Watchdog | 同上 | 475 / 477 / 480 |
| `NativeImpl` 与 `mPtr` | `.../input/NativeInputManagerService.java` | 194 / 197 / 200 / 203 |
| `nativeInit` / `nativeStart` | `frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp` | 1498 / 1512 |
| JNI 方法表 | 同上 | 2308-2316 |
| NativeInputManager 三接口 | 同上 | 251-254 |
| `new InputManager(this, this)` | 同上 | 424 |
| 管线装配 | `frameworks/native/services/inputflinger/InputManager.cpp` | 63-66 |
| 启停顺序 | 同上 | 73 / 74 / 80 / 84 / 91 / 94 / 100 |
| 通用线程封装 | `frameworks/native/services/inputflinger/InputThread.cpp` | 24 / 42 / 45 |
| reader 线程创建 | `frameworks/native/services/inputflinger/reader/InputReader.cpp` | 63 / 67-68 |
| dispatcher 线程创建 | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` | 612 / 616-617 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant WMS as WindowManagerService
    participant IMS as InputManagerService
    participant NIMS as NativeInputManagerService
    participant JNI as NativeInputManager
    participant IM as InputManager
    participant DISP as InputDispatcher
    participant RD as InputReader
    SS->>IMS: new InputManagerService 行 1626 不走 SystemServiceManager
    IMS->>IMS: 构造使用 DisplayThread Looper 行 415-416
    IMS->>IMS: registerLocalService 行 439
    IMS->>NIMS: init 行 427
    NIMS->>JNI: nativeInit 行 1498 传入 MessageQueue
    JNI->>JNI: incStrong 保住 native 对象 行 1508
    JNI->>IM: new InputManager this this 行 424
    IM->>DISP: createInputDispatcher 行 63
    IM->>IM: 链式装配 blocker 与 classifier 行 63-66
    IM->>RD: 最后创建 InputReader 抓住 blocker 行 66
    JNI-->>NIMS: 返回 native 指针 mPtr 行 1506
    SS->>WMS: main 传入 IMS 实例 行 1642
    WMS-->>IMS: 回填 InputManagerCallback 行 1675
    SS->>IMS: start 行 1676
    IMS->>NIMS: nativeStart 行 1512
    NIMS->>IM: getInputManager start 行 1512
    IM->>DISP: mDispatcher start 行 74
    DISP->>DISP: 创建 InputThread 行 616-617
    IM->>RD: mReader start 行 80
    RD->>RD: 创建 InputThread 行 67-68
    SS->>IMS: systemRunning 行 3075
    IMS-->>IMS: mSystemReady 置位 补发 Lid Switch
```
**看图要点**：横跨 Java 门面、JNI 策略适配器、native 管线装配者三层——构造时先往下建到 `InputManager` 并完成四级管线装配，再由 SystemServer 回填 WMS 回调后 `start` 起两条 native 线程，最后 `systemRunning` 才置就绪。

---

## Stage 1：SystemServer 的四个时刻——IMS 不是「被启动的服务」

**打开**：`源码根目录\frameworks\base\services\java\com\android\server\SystemServer.java` 行 **1620-1650**、**1670-1685**、**3070-3080**。三段都只看方法调用，跳过 `try`/`trace`。

**先看什么（带着问题）**：
1. IMS 是 `mSystemServiceManager.startService(...)` 拉起来的吗？
2. 行 1642 为什么把 `inputManager` 当成参数传给 `WindowManagerService.main`，而不是反过来？
3. 行 1646 注册的服务名是谁（常量还是字面量）？
4. 行 1675 与 1676 能不能调换？
5. 行 3075 的 `systemRunning()` 和 1676 的 `start()` 是同一件事吗？

**答案要点（读完核对）**：
1. 行 1626 是**直接 `new InputManagerService(context)`**，前面只有 `traceBegin("StartInputManagerService")`，没有 `SystemServiceManager`。所以 IMS 没有 `onStart`/`onBootPhase` 生命周期。
2. 顺序是被依赖关系钉死的：WMS 构造需要 IMS 实例（行 1642-1643），WMS 起来后才能把 `InputManagerCallback` 交回 IMS（行 1675）。反向传参做不到，因为 1626 时 WMS 还不存在。
3. 行 1646 用 `Context.INPUT_SERVICE`，其值就是字符串 `"input"`；`allowIsolated=false`，dump 优先级 `DUMP_FLAG_PRIORITY_CRITICAL`。
4. 不能。`start()` 一执行就拉起 native reader 线程，第一个按键可能立刻触发 `interceptKeyBeforeQueueing` 回调 WMS；没回填回调会拿不到 Java 侧对象。
5. 不是。`start()`（1676）只启动两个 native 线程；`systemRunning()`（3075）才置 `mSystemReady`、补发盖板（Lid Switch）初始状态。**线程先跑，系统后就绪**。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant SM as ServiceManager
    participant IMS as InputManagerService
    participant WMS as WindowManagerService
    SS->>IMS: new InputManagerService 行 1626
    SS->>SM: addService input 行 1646-1647
    Note over SS: 服务名 Context.INPUT_SERVICE 即 input
    SS->>WMS: WindowManagerService.main 传 inputManager 行 1642-1643
    WMS-->>IMS: 回填 InputManagerCallback 行 1675
    Note over SS,WMS: 顺序被依赖钉死 WMS 构造需要 IMS 实例
    SS->>IMS: start 行 1676
    IMS->>IMS: 拉起 native reader 与 dispatcher 线程
    SS->>IMS: systemRunning 行 3075
    IMS-->>IMS: 置 mSystemReady 补发 Lid Switch
```
**看图要点**：SystemServer 的四个时刻各司其职——`new`、注册 `input`、回填回调后 `start`、最后 `systemRunning`，其中 1675 必须早于 1676。

**自测问题**：
- 若把 1646 的注册挪到 1676 之后，App 侧 `InputManager.getInstance()` 会怎样？（提示：服务名在构造之后就可注册，与 start 无关；真正不能挪的是 1675。）
- `systemRunning` 晚于 `start` 的意义是什么？（提示：`mSystemReady == false` 时 `registerLidSwitchCallbackInternal` 不发初始回调，因为只能拿到 `KEY_STATE_UNKNOWN`。）

---

## Stage 2：Java 侧构造——Handler 在 DisplayThread，`mPtr` 只是句柄

**打开**：
- `源码根目录\frameworks\base\services\core\java\com\android\server\input\InputManagerService.java` 行 **415-440**、**475-490**；
- `源码根目录\frameworks\base\services\core\java\com\android\server\input\NativeInputManagerService.java` 行 **194-212**。

**先看什么（带着问题）**：
1. `InputManagerService(Context)` 这个公开构造把 Looper 固定成了哪条线程的？
2. 行 423 的 `mStaticAssociations` 为什么必须排在 427 之前？
3. `mNative` 是什么类型？`mPtr` 由谁读写？
4. 行 439 注册的 `LocalService` 和行 1646 注册的 Binder 服务，分别给谁用？
5. `NativeImpl` 里哪些方法是 `native`？Java 侧能不能看到它们的返回值含义？

**答案要点（读完核对）**：
1. 行 415-416：`this(new Injector(context, DisplayThread.get().getLooper()))`。**IMS 的 Handler 跑在 DisplayThread**，既不是 system_server 主线程，也不是 reader/dispatcher 线程。
2. 行 421-422 注释写明：静态端口关联表 Java 与 native 都要读，必须在 native 服务初始化（行 427）之前加载完。
3. `mNative` 是 `NativeInputManagerService` 接口；`mPtr`（`NativeInputManagerService.java` 行 197）是 `long`，由 native `init` 返回（行 200、203-204），Java 只保管不解释，JNI 侧用 `GetLongField` 还原。
4. 行 439 的 `registerLocalService(new LocalService())` 把 `InputManagerInternal` 放进 `LocalServices`——**同进程直调**，供 WMS/DMS 使用；行 1646 的 `"input"` 是跨进程 Binder，供 App 使用。
5. 只有 `init`（203）、`start`（207）、`setDisplayViewports`（210）等少数几个是 `native`。`mPtr` 标了 `@SuppressWarnings("unused")`，语义完全在 native。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant IMS as InputManagerService
    participant NIMS as NativeInputManagerService
    participant NAT as native 层
    SS->>IMS: new InputManagerService context
    IMS->>IMS: Injector 固定 DisplayThread Looper 行 415-416
    IMS->>IMS: 加载 mStaticAssociations 行 421-423
    IMS->>NIMS: 构造 NativeImpl 行 426
    NIMS->>NAT: native init 行 427
    NAT-->>NIMS: 返回 native 指针 存 mPtr 行 203-204
    Note over NIMS: mPtr 是 long 行 197 Java 只保管不解释
    IMS->>IMS: registerLocalService 注册 LocalService 行 439
    Note over IMS: LocalServices 同进程直调 供 WMS DMS 使用
    IMS-->>SS: 返回 IMS 实例
```
**看图要点**：Java 构造只做三件事——把 Handler 钉在 DisplayThread、先加载静态关联表再初始化 native 服务、注册同进程 `LocalService`；`mPtr` 只是 native 指针的保管位。

**自测问题**：
- IMS 的 Handler 消息（如设备变化）跑在哪条线程？为什么不能放主线程？（提示：行 416；设备热插拔/键盘布局查询会阻塞。）
- `mPtr == 0` 意味着什么？（提示：`nativeInit` 在 MessageQueue 为空时返回 0，后续还原空指针会崩。）

---

## Stage 3：JNI 一跳——`nativeInit` 造出 native 对象树

**打开**：`源码根目录\frameworks\base\services\core\jni\com_android_server_input_InputManagerService.cpp` 行 **1498-1519**、**2308-2316**、**406-427**、**251-254**。

**先看什么（带着问题）**：
1. `nativeInit` 的三个参数分别是什么 Java 对象？为什么要取 `MessageQueue`？
2. `incStrong(0)` 在这一跳起什么作用？
3. `NativeInputManager` 为什么同时实现三套接口？`new InputManager(this, this)` 的两个 `this` 各是什么？
4. 行 426 额外注册的 `"inputflinger"` 服务给谁用？
5. 语言边界：这一跳之后，执行流还在原来那条线程上吗？

**答案要点（读完核对）**：
1. 参数是 `InputManagerService`、`Context`、`MessageQueue`；JNI 用 `android_os_MessageQueue_getMessageQueue` 取出 native `Looper`（行 1500），因为 native 侧要往同一条消息队列 post。
2. 行 1508 `im->incStrong(0)` 把引用计数抬起来，保证对象活到 Java 侧 `mPtr` 释放为止。
3. 行 251-254：`NativeInputManager` 继承 `InputReaderPolicyInterface`、`InputDispatcherPolicyInterface`、`PointerControllerPolicyInterface`——它是**策略适配器**，把 native 的策略询问翻译成 Java 调用。行 424 `new InputManager(this, this)` 的两个 `this` 分别填 reader policy 与 dispatcher policy 两个槽。
4. 行 426 `addService(String16("inputflinger"), im)`，供 dumpsys 与 native 测试直接访问；与 Java 的 `"input"` 是两套入口。
5. **还在原线程**。`nativeInit` 由 Java 构造（system_server 主线程）同步调用，`NativeInputManager` 构造函数里 `new InputManager` 也只是建对象、装配指针，**没有起线程**。线程要等 `nativeStart`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IMS as InputManagerService
    participant JNI as NativeInputManager
    participant IM as InputManager
    participant SM as ServiceManager
    IMS->>JNI: nativeInit 行 1498
    JNI->>JNI: android_os_MessageQueue_getMessageQueue 行 1500
    JNI->>JNI: im 执行 incStrong 0 行 1508
    JNI->>JNI: new NativeInputManager 实现三套策略接口 行 251-254
    JNI->>IM: new InputManager this this 行 424
    IM->>IM: 只装配指针 不起线程 行 63-66
    JNI->>SM: addService inputflinger 行 426
    JNI-->>IMS: 返回 native 对象指针 行 1506
    IMS->>JNI: nativeStart 行 1512
    JNI->>IM: getInputManager start 行 1512-1519
    Note over IMS,IM: 仍在 system_server 主线程同步执行
```
**看图要点**：`nativeInit` 只是在原线程上同步造出 `NativeInputManager` 与整棵 native 对象树并注册 `inputflinger`，真正的线程启动要等 `nativeStart`。

**自测问题**：
- `nativeStart`（行 1512-1519）自己做了什么业务？（答：只转发 `im->getInputManager()->start()`，并在失败时抛 Java 异常。）
- 为什么策略回调必须回 Java，而事件处理不回 Java？（提示：高频路径避免 JNI 往返与 GC；策略要复用 WMS/Settings。）

---

## Stage 4：Native 装配——从下游往上游连，从上游往下游启

**打开**：`源码根目录\frameworks\native\services\inputflinger\InputManager.cpp` 行 **56-67**、**73-107**；`源码根目录\frameworks\native\services\inputflinger\InputThread.cpp` 行 **24-46**。

**先看什么（带着问题）**：
1. 行 56-59 的注释写的事件流顺序是什么？
2. 装配为什么从 `createInputDispatcher` 开始，而不是从 reader 开始？
3. `start()` 里为什么先 dispatcher 后 reader？失败时怎么回滚？
4. `stop()` 的顺序和 `start()` 一样吗？
5. `InputThread` 的线程体与优先级分别在哪定义？

**答案要点（读完核对）**：
1. 注释原文：`InputReader -> UnwantedInteractionBlocker -> InputClassifier -> InputDispatcher`。本基线**不是**「reader 直连 dispatcher」。
2. 行 63-66 是链式构造：dispatcher 先建，classifier 拿 dispatcher 引用，blocker 拿 classifier 引用，reader 最后拿 blocker 引用（`*mBlocker`）。**下游先存在，上游才能拿到引用**。
3. 行 74 先 `mDispatcher->start()`；行 80 再 `mReader->start()`；reader 失败时行 84 `mDispatcher->stop()` 回滚，不留半启动状态。
4. 相反：行 94 先停 reader，行 100 再停 dispatcher——先断事件源，再停消费者。
5. `InputThreadImpl : public Thread`（行 24），构造时 `run(mName, ANDROID_PRIORITY_URGENT_DISPLAY)`（行 45）——属显示关键路径优先级；循环体与唤醒函数用 `std::function` 注入（行 42）。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IM as InputManager
    participant DISP as InputDispatcher
    participant CLS as InputClassifier
    participant BLK as UnwantedInteractionBlocker
    participant RD as InputReader
    IM->>DISP: createInputDispatcher 行 63
    IM->>CLS: 构造 classifier 持有 dispatcher 引用 行 64
    IM->>BLK: 构造 blocker 持有 classifier 引用 行 65
    IM->>RD: createInputReader 持有 blocker 引用 行 66
    Note over IM: 下游先存在 上游才能拿引用 行 56-66
    IM->>DISP: start 行 74
    DISP->>DISP: 创建 InputThread 行 616-617
    IM->>RD: start 行 80
    RD->>RD: 创建 InputThread 行 67-68
    alt reader start 失败
        IM->>DISP: stop 回滚 行 84
    end
    opt stop 顺序
        IM->>RD: 先停 reader 行 94
        IM->>DISP: 再停 dispatcher 行 100
    end
    Note over IM: InputThread 优先级 ANDROID_PRIORITY_URGENT_DISPLAY 行 45
```
**看图要点**：装配从下游往上游链式构造，启动从上游往下游先 dispatcher 后 reader，停止则相反先断事件源；reader 失败要回滚已启动的 dispatcher。

**自测问题**：
- 如果把行 74 和 80 对调，会有什么后果？（提示：reader 先产出事件，dispatcher 未启动，事件在 inbound 侧堆积/唤醒丢失。）
- 为什么 `mBlocker` 能直接 `*mBlocker` 传给 `createInputReader`？（提示：它实现了 `InputListenerInterface`。）

---

## Stage 5：两条线程的诞生——`InputThread` + lambda，不是 `XxxThread` 类

**打开**：
- `源码根目录\frameworks\native\services\inputflinger\reader\InputReader.cpp` 行 **63-70**；
- `源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **612-620**；
- `源码根目录\frameworks\native\services\inputflinger\InputManager.h` 行 **40-44**。

**先看什么（带着问题）**：
1. 本基线还有 `InputReaderThread` / `InputDispatcherThread` 的实现文件吗？
2. 两条线程的差异只有哪三处？
3. 线程名是什么？`ps -T` 能看到吗？
4. reader 的唤醒函数为什么是 `mEventHub->wake()`，dispatcher 的是 `mLooper->wake()`？
5. 这两个 lambda 捕获 `this`，对象析构时谁负责停线程？

**答案要点（读完核对）**：
1. **没有实现**。`reader/` 与 `dispatcher/` 下都不存在 `InputReaderThread.cpp`/`InputDispatcherThread.cpp`；全目录只剩 `InputManager.h` 行 42 一句 `class InputDispatcherThread;` 前向声明（无定义、无使用）。
2. 行 67-68 与 616-617 对比：差异只有线程名（`"InputReader"` / `"InputDispatcher"`）、循环体（`loopOnce` / `dispatchOnce`）、唤醒函数（`mEventHub->wake` / `mLooper->wake`）。
3. 名字就是传给 `InputThread` 的字符串，`adb shell ps -T -A | grep -E "InputReader|InputDispatcher"` 可直接对上。
4. reader 阻塞在 `epoll_wait`（EventHub 内部），只能写唤醒管道打断；dispatcher 阻塞在 `Looper::pollOnce`，用 Looper 自己的 `wake()`。
5. `InputReader::stop()`（行 72-79）先检查「不能从自己线程停自己」，再 `mThread.reset()`；dispatcher 同理。`InputManager::~InputManager()` 调 `stop()`。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IM as InputManager
    participant IT as InputThread
    participant RD as InputReader
    participant EH as EventHub
    participant DISP as InputDispatcher
    participant LOOP as Looper
    IM->>RD: createInputReader 行 63-70
    RD->>IT: new InputThread 名字 InputReader 行 67-68
    IT->>IT: run 设置 URGENT_DISPLAY 优先级 行 45
    loop reader 线程循环
        IT->>RD: loopOnce
        RD->>EH: getEvents 阻塞在 epoll_wait
        EH-->>RD: 返回 RawEvent
        RD->>EH: mEventHub wake 写唤醒管道
    end
    IM->>DISP: createInputDispatcher 行 612-620
    DISP->>IT: new InputThread 名字 InputDispatcher 行 616-617
    loop dispatcher 线程循环
        IT->>DISP: dispatchOnce
        DISP->>LOOP: pollOnce
        DISP->>LOOP: wake 打断等待
    end
    IM->>RD: stop 先检查 isCallingThread 行 72-79
    Note over RD: 不能从自己线程停自己 否则 join 死锁
    IM->>DISP: stop
    IM->>IM: 析构 ~InputManager 调 stop
```
**看图要点**：本基线没有独立的 `InputReaderThread` 类，两条线程都用 `InputThread` 加 lambda 生成，差异只在名字、循环体与唤醒函数三处。

**自测问题**：
- 为什么本基线要改成通用 `InputThread`？（提示：线程骨架一致，用 `std::function` 消除重复。）
- `ANDROID_PRIORITY_URGENT_DISPLAY` 在哪一行设置？（答：`InputThread.cpp` 行 45。）

---

## Stage 6：动手验证——把源码和运行时对上号

**打开**：不需要新源码，用 adb 观察 Stage 1/5 的落点。

```bash
adb shell service list | grep -iE "input|inputflinger"   # 对应 SystemServer 1646 与 JNI 426
adb shell ps -T -A | grep -iE "InputReader|InputDispatcher"  # 对应 InputReader.cpp 67 与 InputDispatcher.cpp 616
adb shell dumpsys input | sed -n '/Input Manager State/,/^$/p'
adb logcat -d -s InputManager                            # TAG 见 IMS.java 行 154
```

**观察重点**：`service list` 能同时看到 `input`（Java）与 `inputflinger`（native）；`ps -T` 的两条线程名就是 Stage 5 传入的字符串，**不存在** `InputReaderThread` 这种名字。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant DEV as 开发者
    participant ADB as adb shell
    participant SS as system_server
    participant IMS as InputManagerService
    participant NIM as NativeInputManager
    DEV->>ADB: service list grep input inputflinger
    ADB->>SS: 查询已注册服务
    SS-->>ADB: 返回 input 与 inputflinger
    ADB-->>DEV: 对应 SystemServer 行 1646 与 JNI 行 426
    DEV->>ADB: ps -T -A grep InputReader InputDispatcher
    ADB->>SS: 列出线程
    SS-->>ADB: 线程名 InputReader 与 InputDispatcher
    ADB-->>DEV: 对应 InputReader.cpp 行 67 与 InputDispatcher.cpp 行 616
    DEV->>ADB: dumpsys input 截取 Input Manager State
    ADB->>NIM: NativeInputManager dump 行 435
    NIM-->>ADB: 返回 Input Manager State 段
    ADB-->>DEV: 与源码落点对上号
```
**看图要点**：adb 四条命令把服务名、线程名、`Input Manager State` 与 logcat TAG 分别对回 SystemServer、`InputThread` 创建行与 `NativeInputManager::dump`。

**自测问题**：`dumpsys input` 的 `Input Manager State` 段是哪一层打印的？（提示：`NativeInputManager::dump`，JNI cpp 行 435 起。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **IMS 不是 `SystemService`**：行 1626 直接 `new`，没有 `onStart`/`onBootPhase`。按「所有系统服务都走 SystemServiceManager」的直觉找会落空。
2. **三个 "InputManager" 必须分清**：Java `InputManagerService`（Binder 门面）、JNI `NativeInputManager`（策略适配器）、native `InputManager`（管线装配者）。靠 `mPtr` 关联。
3. **本基线线程类已迁移**：`InputReaderThread`/`InputDispatcherThread` 无实现，只剩 `InputManager.h` 行 42 的前向声明。实际是 `InputThread` + lambda（`InputReader.cpp` 67-68、`InputDispatcher.cpp` 616-617）。
4. **管线多两级**：`InputReader → UnwantedInteractionBlocker → InputClassifier → InputDispatcher`（`InputManager.cpp` 56-59 注释、63-66 代码）。老图「reader 直连 dispatcher」对本基线不成立。
5. **`start` 前必须回填回调**：SystemServer 1675 早于 1676，顺序不可交换。
6. **`mPtr` 方向**：Java 持有 native 指针，不是 native 持有 Java 对象；反向那条是 `NewGlobalRef(serviceObj)`（cpp 行 411）。
7. **JNI 文件位置别走错**：IMS 的 JNI 适配在 `frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp`；而 `InputChannel` 的 JNI 在 `frameworks/base/core/jni/android_view_InputChannel.cpp`（本基线**不存在** `com_android_server_input_InputChannel.cpp`）。两处容易混。
8. **厂商定制点**：本基线 `InputDispatcher` 构造里插了 `/// M:PerfBoost init`（`InputDispatcher.cpp` 572-584，`dlopen` 加载 `PowerHal_TouchBoost`），首次阅读可整段跳过，不影响启动语义。

---

## 通关标准

- 能用自己的话讲出主链：**SystemServer new IMS → Java 构造（DisplayThread Handler + NativeImpl）→ JNI `nativeInit` 造 `NativeInputManager` → `new InputManager` 装配四级管线 → 注册 `"input"` → 回填回调后 `start()` → `nativeStart` → dispatcher 先起、reader 后起 → `systemRunning()` 收尾**。
- 能在源码里指出关键分支：1626（new）、1646（注册）、1675/1676（顺序）、1506（JNI 造对象）、424（`new InputManager`）、63-66（装配顺序）、74/80（启动顺序）、67-68/616-617（线程）。
- 能回答全部自测问题，尤其是「三个 InputManager 的区别」和「为什么没有 `InputReaderThread` 类」。
- 能完成 Stage 6 的 adb 验证，并说明 `ps -T` 里两个线程名来自哪两行代码。

---

## 回到专题

读完回到 [`IMS启动与体系结构.md`](../01_launch/IMS启动与体系结构.md)：

- 第 1 章「功能说明与设计理念」——用 Stage 1 的四个时刻复核「为什么 start 要等 WMS」。
- 第 2.1-2.6 节——逐段对照 Stage 2-5；注意 2.5 节表格里的线程创建行号与本文一致。
- 第 3 章时序图——对着 Stage 3/4 的调用顺序再走一遍。
- 第 4 章 Q1/Q3/Q5/Q9——重点检验启动链、线程迁移、`mPtr`、两级过滤。
- 第 6 章「边界说明」——确认哪些属 JNI 生命周期、哪些属 WMS 策略。
- 第 8.3 节「版本差异」——与本篇卡点 3/4/7 对照。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
