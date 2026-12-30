# Handler、Looper 与 MessageQueue 源码陪读

> 导航：[总目录](../../../README.md) · [Boot](../../README.md) · [源码陪读](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[Handler、Looper 与 MessageQueue](../../10_handler/Handler_Looper与MessageQueue.md)
> 前置知识：Java Thread/ThreadLocal、基本链表、生产者消费者模型；了解 `synchronized` 与 `native` 方法。
> 预计时长：60-90 分钟。
> 源码基线：Android 13 / TP1A（MTK 定制分支），行号均在该基线实测。

## 读码目标

读完能回答四个问题：

1. 一个线程为什么只能有一个 Looper？主线程 Looper 在哪创建？
2. 消息如何按时间入队、如何阻塞与唤醒？
3. 同步屏障为什么只放行异步消息？它和 VSync/Traversal 什么关系？
4. 主线程卡顿/ANR 时，应该看哪些代码与日志？

**全景时序图**：

```mermaid
sequenceDiagram
    participant TH as Thread
    participant LP as Looper
    participant MQ as MessageQueue
    participant HD as Handler
    participant MS as Message
    participant CH as Choreographer
    participant VR as ViewRootImpl
    participant AMS as AMS

    TH->>LP: prepare 行108 创建 Looper 并写入 ThreadLocal
    LP->>MQ: new MessageQueue
    HD->>LP: Handler 构造取 Looper 行255 到 259
    HD->>MQ: 持有 mLooper 与 mQueue
    HD->>MS: obtain 行153 从消息池取
    HD->>MQ: enqueueMessage 按 when 插入
    LP->>MQ: next 行350 取队首消息
    MQ->>MQ: 无消息时 nativePollOnce 传 -1 阻塞
    LP->>HD: loopOnce 行159 分发消息 打印 Dispatching 日志
    HD->>MS: dispatchMessage
    MS-->>LP: 分发完成 打印 Finished 日志
    VR->>MQ: scheduleTraversals 行2329 投同步屏障
    CH->>CH: onVsync 行1278 sendMessageAtTime 包 doFrame
    CH->>MQ: 异步消息入队 行1296 执行
    MQ->>MQ: 跳过同步消息 只放行异步消息
    VR->>MQ: doTraversal 后移除屏障 行2346
    AMS->>AMS: ANR 时 dumpStackTraces 行3458 写入 data anr
```

**看图要点**：线程经 Looper 与 MessageQueue 构成消息循环，Handler 按 when 入队，Looper 阻塞唤醒后分发；同步屏障只放行异步消息，ANR 时由 AMS dump 堆栈。

## Stage 1：对象关系与 Looper 创建

**打开**：
- `frameworks/base/core/java/android/os/Looper.java` 行 108-135、260-292
- `frameworks/base/core/java/android/os/Handler.java` 行 97-108、255-259

**先看什么**：
1. `prepare` 为什么用 `ThreadLocal`？重复 prepare 会怎样？
2. `prepareMainLooper` 与 `prepare` 的 `quitAllowed` 差异？
3. `Handler` 构造如何拿到 Looper？不传会怎样？

**答案要点**：
- `ThreadLocal` 保证一线程一 Looper；重复 prepare 抛 `RuntimeException`（`Looper.java:108` 附近）。
- `prepareMainLooper` 调 `prepare(false)`，主线程队列不可 quit（`:127`）。
- `Handler` 主构造保存 `mLooper/mQueue`（`Handler.java:255-259`）；隐式构造已 deprecated（`:142-149`）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant TH as Thread
    participant TL as ThreadLocal
    participant LP as Looper
    participant HD as Handler
    participant MQ as MessageQueue

    TH->>LP: prepare 行108
    LP->>TL: set 保存当前线程 Looper
    alt 重复 prepare
        LP-->>TH: 抛 RuntimeException
    else 首次准备
        LP->>MQ: 创建 MessageQueue 与 quitAllowed 标志
        LP-->>TH: Looper 就绪
    end
    TH->>LP: prepareMainLooper 行127 调 prepare false
    Note over LP: 主线程队列不可 quit
    HD->>LP: myLooper 获取当前线程 Looper 行97 到 108
    alt 当前线程无 Looper
        HD-->>TH: 报 No Looper 错误
    else 有 Looper
        HD->>LP: 主构造保存 mLooper 与 mQueue 行255 到 259
    end
```

**看图要点**：ThreadLocal 保证一线程一 Looper，重复 prepare 抛异常；prepareMainLooper 传 quitAllowed=false，Handler 构造必须拿到当前线程 Looper。

**自测问题**：
- 子线程 `new Handler()` 一定崩溃吗？什么情况下不崩？

## Stage 2：入队与阻塞

**打开**：
- `frameworks/base/core/java/android/os/MessageQueue.java` 行 319-423、549-601
- `frameworks/base/core/java/android/os/Message.java` 行 153、308、374

**先看什么**：
1. `enqueueMessage` 如何按 `when` 找插入点？`when=0` 走哪？
2. `next` 的 `nativePollOnce` 参数怎么算？没有消息时传什么？
3. `mQuitting` 时入队为什么不是抛异常？

**答案要点**：
- 按 `when` 升序插入；`when=0` 或小于队首时插队首（`MessageQueue.java:571-575`）。
- `next` 用 `msg.when - now` 作为超时；无消息传 -1 永久阻塞（`:350-368`）。
- `mQuitting` 时打日志、`recycle`、返回 false（`:559-564`），调用方不检查就静默丢失。
- `Message.obtain` 从池取，`recycle` 归还（`Message.java:153/308`）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant HD as Handler
    participant MQ as MessageQueue
    participant MS as Message
    participant NAT as nativePollOnce

    HD->>MS: obtain 行153 从池取
    HD->>MQ: enqueueMessage 行319
    alt when 为 0 或小于队首
        MQ->>MQ: 插入队首 行571 到 575
    else 普通时间
        MQ->>MQ: 按 when 升序插入
    end
    alt mQuitting 为 true
        MQ->>MS: recycle 行308 并打日志
        MQ-->>HD: 返回 false
    else 正常入队
        MQ-->>HD: 返回 true
    end
    MQ->>NAT: next 行350 到 368 传 msg.when 减 now
    alt 队列为空
        NAT->>NAT: 传 -1 永久阻塞
    end
    NAT-->>MQ: 有消息或到期时唤醒
```

**看图要点**：enqueueMessage 按 when 升序插入，when=0 或小于队首时插队首；next 用 when-now 作为超时，无消息传 -1 永久阻塞，mQuitting 时打日志并回收。

**自测问题**：
- 延迟 10 秒的消息会创建 Timer 吗？为什么？

## Stage 3：分发、屏障与 IdleHandler

**打开**：
- `frameworks/base/core/java/android/os/Looper.java` 行 159-215
- `frameworks/base/core/java/android/os/MessageQueue.java` 行 342-348、377-421、472、517
- `frameworks/base/core/java/android/view/ViewRootImpl.java` 行 2329、2346

**先看什么**：
1. `loopOnce` 的 Printer 打点在哪？慢日志阈值从哪来？
2. 屏障节点的 `target` 是什么？`next` 如何跳过同步消息？
3. `IdleHandler` 在什么条件下执行？返回值含义？

**答案要点**：
- `loopOnce` 在分发前后打 `>>>>> Dispatching` / `<<<<< Finished`（`Looper.java:168-171`）。
- 屏障是 `target == null` 节点；`next` 只找 `isAsynchronous()`（`MessageQueue.java:342-348`）。
- `IdleHandler` 在队列空或队首未到期时执行，返回 false 表示移除（`:377-421`）。
- `ViewRootImpl.scheduleTraversals` 投屏障（`:2329`），`doTraversal` 后移除（`:2346`）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant LP as Looper
    participant MQ as MessageQueue
    participant HD as Handler
    participant VR as ViewRootImpl
    participant IH as IdleHandler

    LP->>LP: loopOnce 行159
    LP->>LP: 分发前打 Dispatching 日志 行168 到 171
    LP->>MQ: next 取消息
    alt 队首是屏障 target 为 null
        MQ->>MQ: 跳过同步消息 只找 isAsynchronous 行342 到 348
    end
    MQ-->>LP: 返回消息
    LP->>HD: dispatchMessage
    LP->>LP: 分发后打 Finished 日志
    alt 队列空或队首未到期
        MQ->>IH: queueIdle 行377 到 421
        alt 返回 false
            IH-->>MQ: 移除该 IdleHandler
        else 返回 true
            IH-->>MQ: 保留 IdleHandler
        end
    end
    VR->>MQ: scheduleTraversals 行2329 投屏障
    VR->>MQ: doTraversal 后移除屏障 行2346
```

**看图要点**：loopOnce 在分发前后打日志，屏障节点 target 为 null 只放行异步消息，IdleHandler 在队列空或队首未到期时执行并按返回值决定是否移除。

**自测问题**：
- 屏障未移除会表现为什么？线程会 ANR 吗？

## Stage 4：HandlerThread、主线程与系统服务

**打开**：
- `frameworks/base/core/java/android/os/HandlerThread.java` 行 28-100
- `frameworks/base/core/java/android/app/ActivityThread.java` 行 7895-7946
- `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 2411-2420
- `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` 行 749、756、5363

**先看什么**：
1. `HandlerThread.run` 的顺序？`getLooper` 为什么可能阻塞？
2. `ActivityThread.main` 在哪创建主 Looper、在哪 loop？
3. AMS 为什么另起 `ServiceThread`？WMS 的 `mH` 与 `mAnimationHandler` 为什么分开？

**答案要点**：
- `run`：`Looper.prepare` → 通知 `mLooper` → `onLooperPrepared` → `Looper.loop`（`HandlerThread.java:58-68`）。
- `getLooper` 在 Looper 未建好时 `wait`（`:77-93`）；线程未 start 返回 null。
- `ActivityThread.main`：`prepareMainLooper`（`:7917`）→ `attach`（`:7931`）→ `Looper.loop`（`:7946`）。
- AMS `mHandlerThread` + `mHandler`（`:2411-2414`）；WMS `mH`（`:749`）与动画 Handler（`:756`）分线程避免互相拖慢。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant HT as HandlerThread
    participant LP as Looper
    participant AT as ActivityThread
    participant AMS as AMS
    participant WMS as WMS

    HT->>LP: run 行58 到 68 先 Looper.prepare
    HT->>HT: 通知 mLooper 并回调 onLooperPrepared
    HT->>LP: Looper.loop
    Note over HT: getLooper 行77 到 93 在 Looper 未建好时 wait
    AT->>LP: main 行7917 prepareMainLooper
    AT->>AT: 行7931 attach
    AT->>LP: 行7946 Looper.loop
    AMS->>AMS: 行2411 到 2414 mHandlerThread 与 mHandler
    WMS->>WMS: 行749 mH 与行756 mAnimationHandler 分线程
    Note over AMS: 避免动画与窗口消息互相拖慢
```

**看图要点**：HandlerThread.run 按 prepare、通知 mLooper、onLooperPrepared、loop 顺序执行；ActivityThread 用 prepareMainLooper 建主线程循环，AMS/WMS 另起线程隔离消息处理。

**自测问题**：
- `HandlerThread.quitSafely()` 后还能 `getLooper()` 吗？再发消息会怎样？

## Stage 5：Choreographer、VSync 与排障

**打开**：
- `frameworks/base/core/java/android/view/Choreographer.java` 行 1244、1278、1296、752、999
- `frameworks/base/core/java/android/os/Looper.java` 行 277-283、294-304、345
- `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` 行 510、3458

**先看什么**：
1. `onVsync` 是直接 `doFrame` 吗？消息怎么入队？
2. 慢日志属性名与打印格式？
3. ANR 堆栈写到哪里？谁 dump？

**答案要点**：
- `onVsync` 把 `doFrame` 包成消息 `sendMessageAtTime`（`Choreographer.java:1278`），在 `:1296` 执行。
- 慢日志属性 `log.looper.<uid>.<thread>.slow`（`Looper.java:277-283`），打印 `Slow dispatch/delivery`（`:294-304`）。
- ANR trace 目录 `/data/anr`（`ActivityManagerService.java:510`），`dumpStackTraces`（`:3458`）。

**本 Stage 时序图**：

```mermaid
sequenceDiagram
    participant SF as VSync 信号
    participant CH as Choreographer
    participant MQ as MessageQueue
    participant LP as Looper
    participant AMS as AMS
    participant DEV as 开发者

    SF->>CH: 触发 onVsync 行1244
    CH->>CH: 行1278 sendMessageAtTime 包 doFrame
    CH->>MQ: doFrame 消息入队
    LP->>CH: 行1296 执行 doFrame
    DEV->>LP: setprop log.looper.uid.thread.slow 1 行277 到 283
    alt 单条消息超阈值
        LP->>DEV: 打印 Slow dispatch 与 Slow delivery 行294 到 304
    end
    DEV->>LP: logcat -s Looper
    DEV->>AMS: ANR 时读取 data anr 目录 行510
    AMS->>AMS: dumpStackTraces 行3458
    DEV->>DEV: 检查 VSync 入队 屏障配对 与消息耗时三环节
```

**看图要点**：onVsync 不直接 doFrame，而是经 sendMessageAtTime 排入消息队列到点执行；慢日志靠 log.looper 属性开关，ANR 堆栈由 AMS dumpStackTraces 写入 data/anr。

**自测问题**：
- VSync 到了但没绘制，可能卡在哪几个环节？

## 常见日志与证据速查

| 关键字 | 含义 | 出处 |
|---|---|---|
| `>>>>> Dispatching to` | 开始分发某条消息 | `Looper.java:170-171` |
| `Slow dispatch took` | 单条消息执行超过阈值 | `Looper.java:294-304` |
| `sending message to a Handler on a dead thread` | 队列已 quit，消息被丢弃 | `MessageQueue.java:559-564` |
| `Main thread not allowed to quit` | 主线程队列被 quit | `MessageQueue.java:425-428` |
| `No Looper; Looper.prepare() wasn't called` | 子线程直接 new Handler | `Looper.java:262-264` |

```bash
# 主线程慢消息
adb shell setprop log.looper.<uid>.main.slow 1
adb logcat -s Looper

# ANR 堆栈
adb shell ls /data/anr/
adb shell cat /data/anr/traces.txt
```

## 卡点清单

1. **Java Looper ≠ native Looper**：Java 在 `android.os.Looper`，native 在 `system/core/libutils/Looper.cpp`；两者都基于阻塞唤醒，但不是同一个类。
2. **屏障不是普通消息**：`target == null`；只放行异步消息；必须配对移除。
3. **主线程不可 quit**：`prepareMainLooper` 传 `false`；`MessageQueue.quit` 会抛异常。
4. **quit 后 send 不崩**：只打日志并丢消息；关键路径要检查 `sendMessage` 返回值。
5. **Handler 泄漏**：非静态内部类持有 Activity；消息未处理完就泄漏。

## 通关标准

- 能画出「Thread → Looper → MessageQueue → Handler → Message」关系图。
- 能指出 `enqueueMessage`、`next`、`loopOnce`、`dispatchMessage` 四个关键行号。
- 能解释同步屏障与 `ViewRootImpl`/Choreographer 的关系。
- 能说出主线程卡顿的至少三种证据：慢日志、`/data/anr`、`dumpsys activity`。

## 回到专题

- 对象模型与设计理念：专题第 1 章。
- 入队/阻塞/屏障/分发：专题 2.3-2.6。
- HandlerThread 与系统服务：专题 2.7-2.8。
- 排障与面试：专题第 4、8 章。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
