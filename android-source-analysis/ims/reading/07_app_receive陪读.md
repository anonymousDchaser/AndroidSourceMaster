# 应用侧事件接收与分发 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/07_app_receive/应用侧事件接收与分发.md`](../07_app_receive/应用侧事件接收与分发.md)（原理、面试答案、模块关系在专题；本文只给读码路线与自测问题）
> **前置知识**：读过 [`06_input_channel陪读.md`](06_input_channel陪读.md)，知道 App 手里是 client 端 fd；知道 `InputConsumer::consume` 能把 socket 字节变成 `InputEvent*`；知道 `Looper` / `MessageQueue` 的基本关系。不要求先懂 `InputStage` 责任链。
> **预计时长**：3 小时（Stage 1-2 各 25 分钟，Stage 3-4 各 35 分钟，Stage 5 约 35 分钟，Stage 6 约 40 分钟）。
> **源码基线**：`源码根目录`。全部行号由 `ssh aosp-host "grep -n / sed -n"` 实测；专题开篇纠正的「9217 是判断、9218 才是调用」在本基线成立。

**一句话先记住**：**JNI 在 App 主线程 Looper 上把事件读出来，回调到 Java 后只做一件事——按「到达顺序」入队；真正的分发由 `doProcessInputEvents` 逐条走 `InputStage` 责任链，最后交给 `DecorView` → View 树；处理完必须 `finishInputEvent` 回执，否则下一条进不来。**

**关键行号速查表**：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| 创建 receiver（绑定主线程） | `frameworks/base/core/java/android/view/ViewRootImpl.java` | 1365 / 1370-1371 |
| `WindowInputEventReceiver` 类 | 同上 | 9234 / 9240 |
| 入队（按到达顺序） | 同上 | 8979 / 9003-9013 / 9038-9042 |
| 排空队列 | 同上 | 9054 / 9084 |
| 选 InputStage 起点 | 同上 | 9095 / 9115-9121 / 9133 / 9135 |
| 回执入口 | 同上 | 9142（`finishInputEvent(QueuedInputEvent)`） |
| 批处理调度 | 同上 | 9188 / 9191 / 9215 / 9217 / 9218 / 9355 / 9359 |
| batch 通知入口 | 同上 | 9270 / 9281 |
| 外部注入入口 | 同上 | 9497 / 9502，落到 5709-5715 |
| Java 接收桥 | `frameworks/base/core/java/android/view/InputEventReceiver.java` | 53 / 59 / 77-80 / 132-133 |
| `dispatchInputEvent` 回调 | 同上 | 265-267 |
| `finishInputEvent` | 同上 | 201 / 209-215 |
| JNI 消费 | `frameworks/base/core/jni/android_view_InputEventReceiver.cpp` | 302 / 322 / 330-357 |
| JNI 回调 Java | 同上 | 450-451 |
| JNI 回执 | 同上 | 157 / 166 / 215 / 222 / 533 |
| DecorView 桥梁 | `frameworks/base/core/java/com/android/internal/policy/DecorView.java` | 376 / 402-403 / 457 / 460 / 501-502 |

---

## Stage 1：先定线程——receiver 建在哪，回调就在哪

**打开**：`源码根目录\frameworks\base\core\java\android\view\ViewRootImpl.java` 行 **1360-1376**、**9234-9240**；`源码根目录\frameworks\base\core\java\android\view\InputEventReceiver.java` 行 **51-80**。

**先看什么（带着问题）**：
1. `WindowInputEventReceiver` 在哪个方法里创建？传入的 `Looper` 是谁？
2. 为什么必须传 `Looper.myLooper()` 而不是新建一个线程？
3. `nativeInit` 传了哪三样东西？`WeakReference` 解决什么问题？
4. `mReceiverPtr` 与 `mInputChannel` 谁是真正的 native 资源？
5. 没有 `inputChannel` 的窗口会怎样？

**答案要点（读完核对）**：
1. 行 1365 `if (inputChannel != null)` 内，行 1370-1371 `new WindowInputEventReceiver(inputChannel, Looper.myLooper())`；`setView` 在主线程调用，所以回调线程是 **App 主线程**。
2. 事件处理要碰 View 树，只能在主线程；绑定 `looper.getQueue()`（行 78）后，native 侧把 fd 事件投递到同一个 `MessageQueue`，不需要额外线程。
3. 行 79-80：`WeakReference<InputEventReceiver>`、`inputChannel`、`mMessageQueue`。弱引用避免 native（`mReceiverWeakGlobal`）长期强持有 Java 对象造成泄漏。
4. `mReceiverPtr`（行 79）是 native `NativeInputEventReceiver` 的指针；`mInputChannel` 只是构造参数，native 侧会持有。
5. 没有通道就没有 receiver，事件也不可能到达该窗口（例如 `INPUT_FEATURE_NO_INPUT_CHANNEL`）。

**边界**：Java（App 主线程）→ **JNI**（`android_view_InputEventReceiver.cpp` 的 `nativeInit`，行 496）→ C++。线程归属在此刻确定，后面不再变。

**自测问题**：
- JNI 回调发生在 binder 线程吗？（答：不是，是 App 主线程 Looper。）
- `WeakReference` 取不到对象时 JNI 返回什么？（答：`DEAD_OBJECT`，见 Stage 2。）

---

## Stage 2：JNI 怎么把字节读成事件——`consumeEvents`

**打开**：`源码根目录\frameworks\base\core\jni\android_view_InputEventReceiver.cpp` 行 **302-357**、**440-458**。

**先看什么（带着问题）**：
1. `consumeEvents` 的循环靠什么退出？哪些 status 算「正常」？
2. `WOULD_BLOCK` 时为什么还要回调 Java？回调的是哪个方法？
3. `consumeBatches` 参数影响哪一行？
4. `mBatchedInputEventPending` 什么时候置 true、什么时候清？
5. 回调 Java 时为什么要带 `seq`？

**答案要点（读完核对）**：
1. 行 322 调 `mInputConsumer.consume(...)`；`status != OK && status != WOULD_BLOCK` 直接 return（行 324-328）。每成功构造一个 `InputEvent` 就回调一次，循环继续直到 `WOULD_BLOCK`。
2. 行 331：`!skipCallbacks && !mBatchedInputEventPending && mInputConsumer.hasPendingBatch()` 时，说明「还有 MOVE 批次没消费」，行 349-351 回调 `onBatchedInputEventPending`，让 Java 去安排下一帧消费（Stage 6）。
3. 行 308-310：`consumeBatches == true` 时先把 `mBatchedInputEventPending` 清掉，表示这次是「主动来收批」。
4. 行 343 置 true；回调抛异常时行 353 复位；下一次以 `consumeBatches=true` 进入时在行 310 复位。
5. `seq` 是 dispatcher 分配的序号，Java 行 266 存进 `mSeqMap`，回执时用它匹配（Stage 6）。

**边界**：C++ / **App 主线程**。`InputConsumer::consume` 内部在 `InputTransport.cpp` 行 770，是 06 的接缝。

**自测问题**：
- `hasPendingBatch()` 为真但 `consumeBatches=false` 时会怎样？（答：不返回事件，回调通知，等下一帧。）
- 一次 `consumeEvents` 可能回调 Java 几次？（答：循环里每个事件一次，直到 `WOULD_BLOCK`。）

---

## Stage 3：两条 `dispatchInputEvent` 不要混

**打开（JNI 回调）**：`android_view_InputEventReceiver.cpp` 行 **450-451**；`InputEventReceiver.java` 行 **262-267**；`ViewRootImpl.java` 行 **9240-9266**。
**打开（外部注入）**：`ViewRootImpl.java` 行 **9497-9509**、**5709-5715**。

**先看什么（带着问题）**：
1. JNI 调的是哪个类的 `dispatchInputEvent`？签名是什么？
2. `InputEventReceiver.dispatchInputEvent` 除了转调还做了什么？
3. `ViewRootImpl.dispatchInputEvent` 为什么又是另一个同名方法？它是同步还是异步？
4. 两条路最终汇合在哪一行？
5. `onInputEvent` 里的兼容性三分支各走哪条？

**答案要点（读完核对）**：
1. 行 450-451 调 `gInputEventReceiverClassInfo.dispatchInputEvent`，即 Java `InputEventReceiver.dispatchInputEvent(int seq, InputEvent)`（行 265）。
2. 行 266 `mSeqMap.put(event.getSequenceNumber(), seq)` 记录映射，行 267 调 `onInputEvent(event)`。
3. `ViewRootImpl.dispatchInputEvent(InputEvent, InputEventReceiver)`（行 9502）是**外部注入接口**（测试/无障碍），行 9503-9507 包成 `MSG_DISPATCH_INPUT_EVENT` 异步消息，`setAsynchronous(true)`；在 `handleMessage` 行 5709-5715 才 `enqueueInputEvent(event, receiver, 0, true)`。
4. 都汇入 `ViewRootImpl.enqueueInputEvent`（行 8979 的四参重载）。
5. 行 9249 `mInputCompatProcessor.processInputEventForCompatibility`：返回 null → 行 9265 常规入队；空列表 → 行 9256 `finishInputEvent(event, true)`；非空 → 行 9259-9261 逐条按 `FLAG_MODIFIED_FOR_COMPATIBILITY` 入队。

**边界**：JNI → Java 回调在 **App 主线程**；外部注入也是 post 到主线程 Handler，线程一致、时序不同。

**自测问题**：
- 哪条入口带 `seq`？（答：native 回调那条，行 265。）
- 兼容层直接消费时回执什么？（答：`handled=true`，行 9256。）

---

## Stage 4：入队与排空——为什么不能按时间戳排序

**打开**：`源码根目录\frameworks\base\core\java\android\view\ViewRootImpl.java` 行 **8979-9015**、**9038-9051**、**9054-9090**、**9115-9136**；队列字段行 **656-657**。

**先看什么（带着问题）**：
1. `enqueueInputEvent` 用什么数据结构？头尾指针在哪？
2. 注释（行 8998-9002）为什么说不能信时间戳？
3. `processImmediately` 为 true / false 分别走哪条？
4. `doProcessInputEvents` 的循环条件是什么？每轮做哪些事？
5. stage 起点三选一的判据分别是什么？

**答案要点（读完核对）**：
1. 单链表 `mPendingInputEventHead` / `mPendingInputEventTail`（行 656-657），节点是 `QueuedInputEvent`。行 9003-9013 尾插并 `mPendingInputEventCount += 1`。
2. App 或 IME 可能在处理触摸时注入按键，注入事件的时间戳不保证单调；若按时间戳排序会打乱因果关系，所以**按到达顺序**。
3. 行 9038-9042：true → 当前回调里同步 `doProcessInputEvents()`；false → `scheduleProcessInputEvents()` 发 `MSG_PROCESS_INPUT_EVENTS` 异步消息（行 9045-9051，`setAsynchronous(true)` 避开同步屏障）。
4. 行 9056 `while (mPendingInputEventHead != null)`：取头、摘链、计数减一、必要时做 Surface 缩放（厂商逻辑），然后行 9084 `deliverInputEvent(q)`。
5. 行 9115-9121：`shouldSendToSynthesizer()` → `mSyntheticInputStage`；否则 `shouldSkipIme()` → `mFirstPostImeInputStage`，再否则 `mFirstInputStage`。行 9133 `stage.deliver(q)`，无 stage 则行 9135 直接回执。

**边界**：纯 Java / **App 主线程**。队列不跨进程，也不跨线程。

**自测问题**：
- 一条事件入队后一定会在本次 `onInputEvent` 里处理完吗？（答：`processImmediately=true` 时是同步排空；外部注入走异步。）
- 为什么 `MSG_PROCESS_INPUT_EVENTS` 要异步？（答：避免被同步屏障挡住，保证输入优先。）

---

## Stage 5：从责任链到 View 树——`InputStage` 与 `DecorView`

**打开**：`ViewRootImpl.java` 行 **9054-9090**、**9095-9140**；`源码根目录\frameworks\base\core\java\com\android\internal\policy\DecorView.java` 行 **376-380**、**400-406**、**455-463**、**499-504**。

**先看什么（带着问题）**：
1. `InputStage` 是链表还是数组？谁负责 `forward`？
2. `stage.deliver(q)` 之后，事件在哪一步真正到达 `View`？
3. `DecorView.dispatchKeyEvent` 优先给谁？`mFeatureId < 0` 什么意思？
4. `dispatchTouchEvent` 与 `superDispatchTouchEvent` 的区别？
5. `handled` 标志存在哪里？谁读它？

**答案要点（读完核对）**：
1. 责任链：每个 `InputStage` 持有 `mNext`（行 5941），`deliver` 里调 `onProcess`，结果由 `apply`（行 6001）分派为 `forward`/`finish`。`forward`（行 5995）→ `onDeliverToNext`（行 6026）→ 行 6029-6030 `mNext.deliver(q)`；没有下一个 stage 时行 6032 `finishInputEvent(q)`。链在行 1394-1404 按 `Synthetic → ViewPostIme → NativePostIme → EarlyPostIme → Ime → ViewPreIme → NativePreIme` 倒序拼好，`mFirstInputStage = nativePreImeStage`（1402），`mFirstPostImeInputStage = earlyPostImeStage`（1403）。
2. 链末端（`Synthetic` 之前）是 `ViewPostImeInputStage`（行 6509），`onProcess`（行 6514）按键走 `processKeyEvent` → `mView.dispatchKeyEvent`（行 6656），指针走 `processPointerEvent` → `mView.dispatchPointerEvent`（行 6740），最终进入 `DecorView` 与 View 树。本文只追到调用点，View 内部 `onTouchEvent` 不展开。
3. 行 376 起：行 401 取 `Window.Callback`，行 402 `cb != null && mFeatureId < 0 ? cb.dispatchKeyEvent(event) : super.dispatchKeyEvent(event)`。`mFeatureId < 0` 表示主窗口（非 Dialog/非子窗口），主窗口才优先给 Activity。
4. 行 457 `dispatchTouchEvent`：行 459-460 优先 `cb.dispatchTouchEvent(ev)`，否则 `super.dispatchTouchEvent(ev)`（进 `DecorView` 的 `ViewGroup` 逻辑）。行 501-502 `superDispatchTouchEvent` 强制走 `super`，供 `PhoneWindow` 直接进 View 树。
5. `handled` 写进 `QueuedInputEvent.mFlags` 的 `FLAG_FINISHED_HANDLED`；行 9144 `finishInputEvent(q)` 读出后回执。

**边界**：Java / App 主线程；跨进程边界在 Stage 2 已经结束，这里全是进程内调用。

**自测问题**：
- 事件在 `InputStage` 链中被某个 stage 消费后还会继续往后传吗？（答：不会，`finish(q)` 终止链。）
- Dialog 的 `dispatchTouchEvent` 会优先给 Activity 吗？（答：不会，`mFeatureId >= 0` 时走 `super`。）

---

## Stage 6：收尾——`finishInputEvent` 与 Choreographer 批处理

**打开（回执）**：`ViewRootImpl.java` 行 **9142-9150**；`InputEventReceiver.java` 行 **195-219**；`android_view_InputEventReceiver.cpp` 行 **157-168**、**215-255**、**533-546**。
**打开（批处理）**：`ViewRootImpl.java` 行 **9188-9192**、**9215-9222**、**9270-9282**、**9355-9366**。

**先看什么（带着问题）**：
1. Java 侧回执前做了什么？`seq` 从哪来？
2. JNI 的 `finishInputEvent` 是直接写 socket 吗？
3. 写 socket 遇到 `WOULD_BLOCK` 时怎么保证 FINISHED 不丢？
4. `scheduleConsumeBatchedInput` 把任务 post 到哪个回调阶段？
5. `doConsumeBatchedInput` 里行 9217 与 9218 各是什么？

**答案要点（读完核对）**：
1. 行 209 `mSeqMap.indexOfKey(event.getSequenceNumber())` 找下标，行 213 取值、行 214 删除、行 215 `nativeFinishInputEvent(mReceiverPtr, seq, handled)`；最后行 218 `recycleIfNeededAfterDispatch()`。
2. 不是。JNI `nativeFinishInputEvent`（行 533）调 `NativeInputEventReceiver::finishInputEvent`（行 157），行 166 把 `Finish{seq,handled}` 塞进 `mOutboundQueue`，再 `processOutboundEvents()`（行 215）；行 222 才 `mInputConsumer.sendFinishedSignal`。**本基线是「出站队列」模型**，不是直接写。
3. 行 236-242：`WOULD_BLOCK` 时保留队首、`setFdEvents(ALOOPER_EVENT_INPUT | ALOOPER_EVENT_OUTPUT)`，等 fd 可写再重试；`DEAD_OBJECT` 则放弃。
4. 行 9191 `mChoreographer.postCallback(Choreographer.CALLBACK_INPUT, mConsumedBatchedInputRunnable, null)`，与绘制同帧节拍。
5. 行 9217 是 `if (mInputEventReceiver != null)` 条件判断，行 9218 才是 `consumeBatchedInputEvents(frameTimeNanos)`；行 9222 随后 `doProcessInputEvents()`。`ConsumeBatchedInputRunnable.run`（行 9357）用 `getFrameTimeNanos()`（行 9359），本帧消费到 batch 就再 post 一帧（行 9364），避免饿死。

**边界**：回执从 Java 主线程进入 JNI，再写 socket；消费端仍在同一主线程，只是延后到 `CALLBACK_INPUT`。

**自测问题**：
- 不调用 `finishInputEvent` 会怎样？（答：dispatcher 认为上一条未完成，新事件进不来，最终超时 ANR——`InputEventReceiver.java` 行 124-129 注释。）
- `onBatchedInputEventPending` 什么条件下立即消费？（答：`mUnbufferedInputDispatch` 或 source 命中 unbuffered，行 9271-9278。）

---

## 卡点清单（最容易看漏 / 看错）

1. **回调线程是 App 主线程**，由 `nativeInit` 绑定 `MessageQueue` 决定（`InputEventReceiver.java` 行 78-80），不是 binder 线程。
2. **9217 是判断，9218 才是调用**；专题开篇的纠正在本基线成立。
3. **两条同名 `dispatchInputEvent`**：`InputEventReceiver` 行 265 是 native 回调；`ViewRootImpl` 行 9502 是外部注入。看栈时先确认类名。
4. **按到达顺序入队**（行 8998-9002），不要写成「按时间戳排序」。
5. **默认 `onInputEvent` 回执 false**（`InputEventReceiver.java` 行 132-133），子类必须 override，否则事件等于没处理。
6. **JNI 回执不是直写 socket**：`finishInputEvent`（157）→ `mOutboundQueue.push_back`（166）→ `processOutboundEvents`（215）→ `sendFinishedSignal`（222）。按专题旧片段找 `if (finish.seq != 0)` 会对不上。
7. **`mSeqMap` 的键是 `event.getSequenceNumber()`，值是 native `seq`**，两者不是一回事（行 266 / 213）。
8. **batch 的触发源在 JNI**（`hasPendingBatch`，331），Java 侧只是被通知后安排帧（9281）。
9. **`mInputCompatProcessor` 可能直接吞掉事件并回执 true**（9256），别以为所有事件都会进 View 树。
10. **厂商定制**：`ViewDebugManager.debugInputEventStart/Finished`（9243 / 9149）与 `MET enqueueInputEvent`（9020 附近）只用于 ANR dump，跳过不影响主链。

---

## 通关标准

- 能画出五步主链：**JNI `consumeEvents`（302）→ Java `dispatchInputEvent`（265）→ `onInputEvent`（9240）→ `enqueueInputEvent`（8979）→ `doProcessInputEvents`（9054）→ `InputStage`（9133）→ `DecorView`（457/460）→ View 树 → `finishInputEvent`（9142 → 201 → 215 → JNI 222）**。
- 能指出三个线程/语言边界：**socket 读取在 C++/主线程 → 回调进 Java/主线程 → 回执再回 C++/主线程**，全程不换线程。
- 能解释「为什么入队而不是直接分发」：注入事件时间戳不可信（8998-9002）。
- 能解释「为什么不 finish 就没有下一条」：dispatcher 的 `waitQueue` 与 ANR 计时（06/04 专题）。
- 能说清 Choreographer 只接入两个点：`postCallback(CALLBACK_INPUT)`（9191）与 `getFrameTimeNanos()`（9359）。
- 能区分 `mFirstInputStage` / `mFirstPostImeInputStage` / `mSyntheticInputStage` 三个起点。

**动手验证**：

```bash
adb shell dumpsys input | grep -i "pending"        # 队列与连接状态
adb shell input tap 200 200                        # 触发一次完整触摸链路
adb shell input keyevent KEYCODE_A                 # 触发按键链路
adb shell atrace view input --time=5               # 看 deliverInputEvent 与 consumeEvents
adb logcat -d | grep -i "InputEventReceiver"       # 回执异常/已 dispose 的告警
```

---

## 回到专题

读完回到 [`应用侧事件接收与分发.md`](../07_app_receive/应用侧事件接收与分发.md)：

- 第 1.1-1.3 节——对照 Stage 1-3，核对 receiver 创建点（1370）与两条入口。
- 第 2.1-2.3 节——对照 Stage 1-3；`dispatchInputEvent` 的类名务必区分。
- 第 2.4 节——对照 Stage 4，重点是「按到达顺序」与 `processImmediately` 分流。
- 第 2.5 节——对照 Stage 5；`DecorView` 行号以 376/402/457/460/501 为准。
- 第 2.6 节——对照 Stage 6 前半；**JNI 回执片段请以本文卡点 6 为准**（基线是 outbound 队列，不是 `finish.seq != 0` 直写）。
- 第 2.7 节与 Q7——对照 Stage 6 后半；9217/9218 的区分保持。
- 第 6 章「边界说明」——确认 Choreographer 只讲调用点，VSync 与绘制不在本文范围。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
