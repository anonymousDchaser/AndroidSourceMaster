# Handler、Looper 与 MessageQueue（功能 10）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/base/core/java/android/os/Looper.java`、`Handler.java`、`MessageQueue.java`、`Message.java`、`HandlerThread.java`、`frameworks/base/core/java/android/app/ActivityThread.java`、`frameworks/base/core/java/android/view/Choreographer.java`、`ViewRootImpl.java`、`frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`、`frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java`。
> 一句话摘要：Handler 不是「线程」，也不是「定时器」，它只是往**当前线程的 Looper** 的 **MessageQueue** 里投递消息；真正让消息跑起来的是 `Looper.loop` 的无限循环。主线程卡死、ANR、掉帧、内存泄漏，最终都要回到「哪个 Looper 在跑、队列里有什么、当前消息执行了多久」这三件事。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Handler / Looper / MessageQueue 是 Android Java 层的**线程内消息循环**：

- `Looper`：一个线程一个，内部持有 `MessageQueue`，`loop()` 是一个死循环。
- `MessageQueue`：按 `when` 排序的链表，底层用 `nativePollOnce/nativeWake` 做阻塞与唤醒。
- `Handler`：绑定某个 `Looper`，负责 `sendMessage/post` 入队，并在 `dispatchMessage` 里回调业务。
- `Message`：消息对象，带 `what/arg1/arg2/obj/callback/target/when`，支持对象池复用。

它解决的是「**同一个线程内的任务按顺序、可延迟、可取消地执行**」，不是跨线程通信本身。跨线程通信靠的是「A 线程往 B 线程的队列里投递」，入队动作是线程安全的，执行永远在 B 线程。

### 1.2 为什么（Why）——6 个设计要点

1. **一线程一 Looper，避免全局锁**：`Looper.prepare`（`Looper.java:108`）把 Looper 放进 `ThreadLocal`，每个线程独立队列，消息执行天然串行，业务不需要自己加锁。
2. **主线程必须唯一**：`prepareMainLooper`（`:127`）只允许调用一次，`sMainLooper` 是进程级单例；`ActivityThread.main`（`ActivityThread.java:7917`）就是主线程 Looper 的创建点。
3. **阻塞而不是忙等**：`MessageQueue.next`（`MessageQueue.java:319`）先 `nativePollOnce`（`:335`）睡眠，入队时 `nativeWake`（`:598`）唤醒，空闲时不占 CPU。
4. **按时间有序**：`enqueueMessage`（`:549`）按 `when` 插入链表，`next` 只取队首到期消息；延迟消息不需要定时器线程。
5. **同步屏障支持「帧优先」**：`postSyncBarrier`（`:472`）挡住同步消息，只放行异步消息；`ViewRootImpl.scheduleTraversals`（`ViewRootImpl.java:2329`）用它在 VSync 时优先走 traversal。
6. **对象池降低 GC**：`Message.obtain`（`Message.java:153`）从池里取，`recycle`（`:308`）归还；高频消息（触摸、帧回调）不反复分配。

### 1.3 怎么做（How）

一句话：**`Looper.prepare` 建队列 → `Handler.sendMessage/post` 按时间入队 → `Looper.loop` 取队首 → `Handler.dispatchMessage` 回调 → 消息 `recycle` 回池**。延迟、取消、同步屏障、IdleHandler 都是这条主链上的分支。

```mermaid
graph LR
    T["业务线程"] -->|sendMessage 或 post| H["Handler"]
    H -->|enqueueMessage| MQ["MessageQueue 按 when 排序"]
    MQ -->|nativeWake| L["Looper.loop 所在线程"]
    L -->|next 取消息| D["Handler.dispatchMessage"]
    D -->|callback 或 handleMessage| B["业务回调"]
    B -->|recycle| POOL["Message 对象池"]
```

### 1.4 核心对象关系

```mermaid
graph TD
    TH["Thread"] -->|ThreadLocal| LP["Looper"]
    LP -->|持有| MQ["MessageQueue"]
    HD["Handler"] -->|绑定| LP
    HD -->|入队| MQ
    MSG["Message"] -->|target| HD
    MQ -->|链表| MSG
```

**评述**：Handler 不拥有线程，Looper 才和线程绑定；一个线程可以有多个 Handler，但只有一个 Looper/MessageQueue。`Handler` 构造时如果不传 Looper，就用 `Looper.myLooper()`；当前线程没有 Looper 就会在构造/发送时失败。

### 1.5 本基线事实与常见误解

| 常见说法 | 本基线事实 | 证据 |
|---|---|---|
| Handler 是线程 | Handler 只是投递器，执行线程由 Looper 决定 | `Handler.java:255-259` |
| Java Looper 就是 native Looper | 两者不是同一个东西；native Looper 在 `system/core/libutils/Looper.cpp` | `Looper.cpp:181/217` |
| 主线程不能 quit | `MessageQueue.quit` 对 main queue 抛异常 | `MessageQueue.java:425-428` |
| sendMessage 一定立即执行 | 只入队，执行看 Looper 何时取到 | `MessageQueue.java:549-601` |
| 同步屏障是普通消息 | 屏障是 `target == null` 的特殊节点，只放行异步消息 | `MessageQueue.java:342-348` |

---

## 2. 核心代码剖析

### 2.1 知识点一：Looper.prepare 与 prepareMainLooper

```java
// frameworks/base/core/java/android/os/Looper.java 行 108-135 实测（节选）
public static void prepare() {                 // 行 108
    prepare(true);
}

private static void prepare(boolean quitAllowed) {
    if (sThreadLocal.get() != null) {
        throw new RuntimeException("Only one Looper may be created per thread");
    }
    sThreadLocal.set(new Looper(quitAllowed)); // 行 116
}

public static void prepareMainLooper() {       // 行 127
    prepare(false);
    synchronized (Looper.class) {
        if (sMainLooper != null) {
            throw new IllegalStateException("The main Looper has already been prepared.");
        }
        sMainLooper = myLooper();              // 行 133
    }
}
```

**描述**：`prepare` 用 `ThreadLocal` 保证「一个线程只能有一个 Looper」；`prepareMainLooper` 额外把主线程 Looper 存进静态字段，并设置 `quitAllowed=false`，所以主线程队列不能被 `quit`。

**为什么**：如果允许一个线程多个 Looper，消息顺序就无法定义；如果允许主线程 quit，进程会失去 UI 消息循环，等于自杀。

**图**：

```mermaid
flowchart TD
    A["Thread 调用 prepare"] --> B{"ThreadLocal 已有 Looper"}
    B -->|是| C["抛 RuntimeException"]
    B -->|否| D["new Looper 存入 ThreadLocal"]
    D --> E{"是否 prepareMainLooper"}
    E -->|是| F["sMainLooper 赋值 且 quitAllowed=false"]
    E -->|否| G["普通 Looper quitAllowed=true"]
```

### 2.2 知识点二：Looper.loop 与 loopOnce

```java
// frameworks/base/core/java/android/os/Looper.java 行 159-215、260-292 实测（节选）
public static void loop() {                    // 行 260
    final Looper me = myLooper();
    if (me == null) {
        throw new RuntimeException("No Looper; Looper.prepare() wasn't called on this thread.");
    }
    // ...
    for (;;) {
        if (!loopOnce(me, ident, thresholdOverride)) {
            return;                            // 行 288-290
        }
    }
}

private static boolean loopOnce(final Looper me, final long ident,
        final int thresholdOverride) {         // 行 159
    Message msg = me.mQueue.next();            // 行 161 可能阻塞
    if (msg == null) return false;
    final Printer logging = me.mLogging;
    if (logging != null) {
        logging.println(">>>>> Dispatching to " + msg.target + " "
                + msg.callback + ": " + msg.what); // 行 170-171
    }
    // ...
    msg.target.dispatchMessage(msg);           // 行 201
    // ...
}
```

**描述**：`loop` 本身只做「取消息 → 分发 → 再取」；真正的阻塞在 `MessageQueue.next`。`loopOnce` 在分发前后给 `Printer` 打点（`:168-171`），这是 BlockCanary/矩阵等卡顿监控的入口。

**慢日志**：`loop` 读取 `log.looper.<uid>.<线程名>.slow` 属性（`:277-283`），超过阈值会打印 `Slow dispatch/delivery`（`:294-304`）。主线程卡顿现场可以直接 `adb shell setprop log.looper.<uid>.main.slow 1` 后复现。

**为什么拆 `loopOnce`**：把「一次取消息 + 分发 + 打点」封装，便于统一处理 quit、trace、observer、慢日志；`loop` 只负责循环控制。

### 2.3 知识点三：MessageQueue.enqueueMessage 的有序插入

```java
// frameworks/base/core/java/android/os/MessageQueue.java 行 549-601 实测（节选）
boolean enqueueMessage(Message msg, long when) {
    if (msg.target == null) {
        throw new IllegalArgumentException("Message must have a target.");
    }
    synchronized (this) {
        if (msg.isInUse()) {
            throw new IllegalStateException(msg + " This message is already in use.");
        }
        if (mQuitting) {
            IllegalStateException e = new IllegalStateException(
                    msg.target + " sending message to a Handler on a dead thread");
            Log.w(TAG, e.getMessage(), e);
            msg.recycle();                     // 行 563
            return false;
        }
        msg.markInUse();
        msg.when = when;
        Message p = mMessages;
        boolean needWake;
        if (p == null || when == 0 || when < p.when) {
            msg.next = p;                      // 行 573 插队首
            mMessages = msg;
            needWake = mBlocked;
        } else {
            needWake = mBlocked && p.target == null && msg.isAsynchronous();
            // 按 when 找插入点 ...
        }
        if (needWake) nativeWake(mPtr);        // 行 598
    }
    return true;
}
```

**描述**：入队只在队列锁内做「链表插入 + 必要时唤醒」；消息按 `when` 升序，`when=0` 直接插队首。`mQuitting` 时不会抛给调用方，而是打日志、回收消息、返回 false——所以「往已 quit 的线程发消息」表现为**静默丢失 + logcat 警告**，不是崩溃。

**为什么用链表**：消息数量通常不大，链表插入 O(n) 足够；避免数组扩容与整体搬移。高频场景应复用 `Message.obtain`，减少分配。

**坑**：同一个 `Message` 重复 `sendMessage` 会命中 `isInUse` 检查（`:555-557`）；如果要重发，必须重新 `obtain` 或先 `recycle`。

### 2.4 知识点四：MessageQueue.next 的阻塞、屏障与 IdleHandler

```java
// frameworks/base/core/java/android/os/MessageQueue.java 行 319-423 实测（节选）
Message next() {
    int pendingIdleHandlerCount = -1;
    int nextPollTimeoutMillis = 0;
    for (;;) {
        if (nextPollTimeoutMillis != 0) Binder.flushPendingCommands();
        nativePollOnce(ptr, nextPollTimeoutMillis);   // 行 335 阻塞等待
        synchronized (this) {
            final long now = SystemClock.uptimeMillis();
            Message prevMsg = null;
            Message msg = mMessages;
            if (msg != null && msg.target == null) {   // 行 342 同步屏障
                do {
                    prevMsg = msg;
                    msg = msg.next;
                } while (msg != null && !msg.isAsynchronous());
            }
            if (msg != null) {
                if (now < msg.when) {
                    nextPollTimeoutMillis = (int) Math.min(msg.when - now, Integer.MAX_VALUE);
                } else {
                    // 摘链并返回 ...
                    return msg;                        // 行 364
                }
            } else {
                nextPollTimeoutMillis = -1;
            }
            if (mQuitting) { dispose(); return null; }
            if (pendingIdleHandlerCount < 0
                    && (mMessages == null || now < mMessages.when)) {
                pendingIdleHandlerCount = mIdleHandlers.size(); // 行 380-383
            }
            if (pendingIdleHandlerCount <= 0) {
                mBlocked = true;
                continue;                              // 行 385-388
            }
            // ...
        }
        for (int i = 0; i < pendingIdleHandlerCount; i++) {
            boolean keep = idler.queueIdle();          // 行 404
            if (!keep) mIdleHandlers.remove(idler);
        }
        pendingIdleHandlerCount = 0;
        nextPollTimeoutMillis = 0;
    }
}
```

**描述**：`next` 是整个消息循环的核心：

- `nativePollOnce` 没有消息时睡眠，有消息/延迟到期时被 `nativeWake` 唤醒；
- 如果队首是 `target == null` 的屏障，跳过所有同步消息，只找异步消息（`:342-348`）；
- 队列空或队首未到期时，执行 `IdleHandler.queueIdle()`（`:377-421`），返回值 false 表示一次性移除；
- `mQuitting` 时 `dispose` 并返回 null，`loop` 退出。

**为什么屏障只放行异步消息**：VSync 到来时，渲染 traversal 必须优先于普通同步消息；`ViewRootImpl.scheduleTraversals`（`ViewRootImpl.java:2329`）投屏障，`doTraversal` 后 `removeSyncBarrier`（`:2346`）。如果屏障没配对移除，同步消息会永久卡住——这是「界面卡死但线程没 ANR」的经典原因。

### 2.5 知识点五：Handler.dispatchMessage 的三级分派

```java
// frameworks/base/core/java/android/os/Handler.java 行 97-108 实测
public void dispatchMessage(@NonNull Message msg) {
    if (msg.callback != null) {
        handleCallback(msg);          // post(Runnable) 走这里
    } else {
        if (mCallback != null) {
            if (mCallback.handleMessage(msg)) {
                return;               // Callback 拦截，不再走 handleMessage
            }
        }
        handleMessage(msg);           // 子类重写
    }
}
```

**描述**：优先级是「Message 自带 callback > Handler 的 Callback > 子类 handleMessage」。`post(Runnable)` 会把 Runnable 包成 Message 的 callback，所以不会走 `handleMessage`；`Handler.Callback` 返回 true 表示已处理，阻断后续。

**为什么这样设计**：一个 Handler 可以同时处理「Runnable 任务」和「what 消息」，又允许外部 Callback 统一拦截（如 Activity 的 `mCallback` 处理屏幕键盘/菜单键）。

**表：三种投递方式**

| 方式 | 入队对象 | 回调入口 | 典型用途 |
|---|---|---|---|
| `post(runnable)` | Message.callback | `handleCallback` | 延迟任务、切线程 |
| `sendMessage(msg)` | Message.what | `handleMessage` | 状态机消息 |
| `sendMessageAtTime` | Message.when | `handleMessage` | 定时/帧对齐 |

### 2.6 知识点六：同步屏障、异步消息与 Choreographer

```java
// frameworks/base/core/java/android/view/ViewRootImpl.java 行 2329-2360 实测（节选）
mTraversalBarrier = mHandler.getLooper().getQueue().postSyncBarrier(); // 行 2329
// ...
mHandler.getLooper().getQueue().removeSyncBarrier(mTraversalBarrier);  // 行 2346
```

```java
// frameworks/base/core/java/android/view/Choreographer.java 行 1244-1296 实测（节选）
public void onVsync(long timestampNanos, long physicalDisplayId, int frame,
        DisplayEventReceiver.VsyncEventData vsyncEventData) {          // 行 1244
    // ...
    mHandler.sendMessageAtTime(msg, timestampNanos / TimeUtils.NANOS_PER_MS); // 行 1278
}
// ...
doFrame(mTimestampNanos, mFrame, mLastVsyncEventData);                 // 行 1296
```

**描述**：Choreographer 的 `onVsync` 并不直接执行 `doFrame`，而是把 `doFrame` 包成消息投到主线程 Handler（`:1278`），等 Looper 调度到才执行（`:1296`）。`ViewRootImpl` 在 `scheduleTraversals` 时投同步屏障（`:2329`），保证 traversal 消息优先于普通同步消息；traversal 完成后移除屏障（`:2346`）。

**为什么重要**：这解释了「VSync 来了但没及时绘制」：VSync 只是把消息入队，真正执行仍受主线程队列前面消息的影响。主线程有一个 200ms 的同步消息，屏障也救不了它。

**图**：

```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant CD as DisplayEventReceiver
    participant CH as Choreographer
    participant MQ as 主线程 MessageQueue
    participant VR as ViewRootImpl
    SF-->>CD: VSync
    CD-->>CH: onVsync 行1244
    CH->>MQ: sendMessageAtTime 行1278
    VR->>MQ: postSyncBarrier 行2329
    MQ-->>CH: doFrame 行1296
    CH-->>VR: traversal
    VR->>MQ: removeSyncBarrier 行2346
```

### 2.7 知识点七：HandlerThread 的生命周期

```java
// frameworks/base/core/java/android/os/HandlerThread.java 行 28-100 实测（节选）
public class HandlerThread extends Thread {        // 行 28
    protected void onLooperPrepared() { }          // 行 54
    @Override
    public void run() {
        mTid = Process.myTid();
        Looper.prepare();                          // 行 60
        synchronized (this) {
            mLooper = Looper.myLooper();
            notifyAll();                           // 行 63
        }
        Process.setThreadPriority(mPriority);
        onLooperPrepared();                        // 行 66
        Looper.loop();                             // 行 67
        mTid = -1;
    }
    public Looper getLooper() {                    // 行 77
        if (!isAlive()) return null;
        synchronized (this) {
            while (isAlive() && mLooper == null) wait(); // 行 86-88
        }
        // ...
    }
}
```

**描述**：`HandlerThread` 把「建 Looper → 通知等待者 → 回调 onLooperPrepared → loop」封装进 `run`。`getLooper` 会阻塞到 Looper 创建完成；如果线程还没 start 或已结束，返回 null。

**坑**：`getLooper()` 在 `start()` 之前调用会返回 null；在 `quitSafely()` 之后调用可能返回已退出的 Looper，再发消息会命中 `mQuitting` 静默丢弃。正确顺序是 `start()` → `getLooper()` → 使用 → `quitSafely()` → `join()`。

### 2.8 知识点八：主线程与系统服务的 Handler 模型

```java
// frameworks/base/core/java/android/app/ActivityThread.java 行 7895-7946 实测（节选）
public static void main(String[] args) {           // 行 7895
    // ...
    Looper.prepareMainLooper();                    // 行 7917
    ActivityThread thread = new ActivityThread();
    thread.attach(false, startSeq);                // 行 7931
    if (sMainThreadHandler == null) {
        sMainThreadHandler = thread.getHandler();  // 行 7934
    }
    // ...
    Looper.loop();                                 // 行 7946
}
```

```java
// frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java 行 2411-2420 实测
mHandlerThread = new ServiceThread(TAG, THREAD_PRIORITY_FOREGROUND, false /*allowIo*/);
mHandlerThread.start();                            // 行 2413
mHandler = new MainHandler(mHandlerThread.getLooper()); // 行 2414
mUiHandler = mInjector.getUiHandler(this);         // 行 2415
```

**描述**：App 主线程的 Looper 在 `ActivityThread.main` 创建；AMS 自己另起 `ServiceThread` 跑 `MainHandler`，`mUiHandler` 则挂到主线程/系统 UI 的 Looper。WMS 的 `mH`（`WindowManagerService.java:749`）和 `mAnimationHandler`（`:756`）也是独立 Handler/线程。

**为什么系统服务不都用主线程**：主线程要处理 UI 与输入，系统服务的大量消息（进程启动、窗口事务）如果都挤在主线程，会直接拖慢 UI。分线程 + Handler 是「串行化但隔离」的标准做法。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as 业务线程
    participant H as Handler
    participant MQ as MessageQueue
    participant L as Looper 线程
    participant B as 业务回调
    APP->>H: sendMessage 或 post
    H->>MQ: enqueueMessage 按 when 插入
    MQ-->>L: nativeWake 唤醒阻塞
    L->>MQ: next 取队首
    MQ-->>L: Message
    L->>H: dispatchMessage
    H->>B: handleMessage 或 Runnable
    B-->>L: 返回
    L->>MQ: 下一轮 next
```

**评述**：整条链路里只有 `enqueueMessage` 和 `next` 两处加锁；业务回调不在锁内执行，所以回调里可以继续 `sendMessage`，不会死锁（但会排到后面）。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Handler、Looper、MessageQueue 三者的关系是什么？
**常考厂商**：字节 / 小米 / OPPO
**考点**：基本对象模型
**答案**：
- `Looper.prepare`（`Looper.java:108`）为当前线程创建唯一 Looper，并持有 MessageQueue；`prepareMainLooper`（`:127`）创建主线程 Looper。
- `Handler` 构造时绑定 Looper（`Handler.java:255-259`），发送消息时调用 `MessageQueue.enqueueMessage`（`MessageQueue.java:549`）。
- `Looper.loop`（`:260`）不断 `next` 取消息并 `dispatchMessage`（`:201`）。
- **加分项**：一个线程一个 Looper，但可以有多个 Handler；Handler 不拥有线程。

### Q2. 为什么主线程不能 quit？
**常考厂商**：腾讯 / 阿里
**考点**：main Looper 约束
**答案**：
- `prepareMainLooper` 用 `prepare(false)` 创建，`quitAllowed=false`（`Looper.java:127` 附近）。
- `MessageQueue.quit` 对 main queue 抛 `IllegalStateException("Main thread not allowed to quit.")`（`MessageQueue.java:425-428`）。
- 主线程退出意味着 UI/输入/生命周期消息全部停止，进程等同死亡。
- **加分项**：`Looper.loop` 正常退出后 `ActivityThread.main` 会抛 `RuntimeException("Main thread loop unexpectedly exited")`（`ActivityThread.java:7946-7948`）。

### Q3. `post` 和 `sendMessage` 有什么区别？
**常考厂商**：美团 / 快手
**考点**：dispatch 分派
**答案**：
- `post` 把 Runnable 包成 Message 的 `callback`；`sendMessage` 设置 `what`。
- `dispatchMessage`（`Handler.java:97-108`）优先走 `msg.callback`，其次 `Handler.Callback`，最后 `handleMessage`。
- 所以 `post` 不会进 `handleMessage`；`Handler.Callback` 返回 true 可以拦截 `handleMessage`。
- **加分项**：`post` 的 Runnable 也可以被 `removeCallbacks` 按对象取消。

### Q4. 同步屏障是什么？为什么会导致界面卡死？
**常考厂商**：华为 / 荣耀
**考点**：屏障与异步消息
**答案**：
- `postSyncBarrier`（`MessageQueue.java:472`）插入 `target == null` 的节点；`next` 遇到屏障只找 `isAsynchronous()` 消息（`:342-348`）。
- `ViewRootImpl.scheduleTraversals` 投屏障（`ViewRootImpl.java:2329`），traversal 后移除（`:2346`），保证渲染优先。
- 如果屏障未配对移除，后续同步消息永远取不到，表现为「线程没 ANR、界面不动」。
- **加分项**：`Handler.createAsync`（`Handler.java:275`）创建异步 Handler，绕过屏障。

### Q5. 延迟消息是怎么实现的？需要定时器线程吗？
**常考厂商**：字节 / 滴滴
**考点**：时间轮/有序链表
**答案**：
- 不需要定时器线程。`enqueueMessage` 按 `when` 插入有序链表（`MessageQueue.java:549-601`）。
- `next` 计算 `nextPollTimeoutMillis = msg.when - now`，交给 `nativePollOnce` 睡眠（`:335/350-352`）；到期由内核/管道唤醒。
- 新消息插到队首或更早时会 `nativeWake`（`:598`）。
- **加分项**：大量延迟消息会让链表插入变慢，但不会创建大量 Timer。

### Q6. 为什么往已退出的 HandlerThread 发消息不崩溃？
**常考厂商**：小米 / vivo
**考点**：quit 后行为
**答案**：
- `enqueueMessage` 检查 `mQuitting`，打 `sending message to a Handler on a dead thread` 警告，`msg.recycle()` 后返回 false（`MessageQueue.java:559-564`）。
- 调用方通常不检查返回值，所以表现为「消息静默丢失」。
- **加分项**：`Handler.sendMessage` 返回 boolean，关键路径应检查；`Looper.quitSafely`（`:396`）只清未来消息，已到期消息仍会执行。

### Q7. Handler 内存泄漏的根因是什么？怎么避免？
**常考厂商**：阿里 / 美团
**考点**：生命周期
**答案**：
- 非静态内部类 Handler 隐式持有 Activity；消息队列持有 Message → Handler → Activity，Activity 销毁后消息未处理完就泄漏。
- 解决：静态内部类 + `WeakReference`，或 `removeCallbacksAndMessages(null)`，或使用生命周期感知的 Executor。
- **加分项**：`Message` 对象池也会持有 `target`，`recycle` 前要清空；LeakCanary 抓的是引用链，不是队列本身。

### Q8. 主线程卡顿怎么定位？`log.looper` 属性怎么用？
**常考厂商**：字节 / 腾讯
**考点**：慢日志与 ANR
**答案**：
- `Looper.loop` 读取 `log.looper.<uid>.<线程名>.slow`（`Looper.java:277-283`），超过阈值打印 `Slow dispatch`/`Slow delivery`（`:294-304`）。
- 主线程可 `adb shell setprop log.looper.<uid>.main.slow 1` 后复现，看 `>>>>> Dispatching` 到 `<<<<< Finished` 的间隔。
- ANR 时看 `/data/anr/traces.txt`（`ActivityManagerService.java:510`）与 `dumpStackTraces`（`:3458`）。
- **加分项**：`Looper.setMessageLogging`（`:345`）可接自定义 Printer 做线上卡顿监控。

### Q9. Choreographer 和 Handler 是什么关系？
**常考厂商**：OPPO / vivo
**考点**：VSync 与消息循环
**答案**：
- Choreographer 绑定主线程 Looper；`FrameDisplayEventReceiver.onVsync`（`Choreographer.java:1244`）收到 VSync 后，把 `doFrame` 包成消息 `sendMessageAtTime`（`:1278`）投到主线程队列。
- `doFrame` 真正执行在 `:1296`，仍受主线程前面消息影响。
- `ViewRootImpl` 用同步屏障（`ViewRootImpl.java:2329`）保证 traversal 优先。
- **加分项**：VSync 只保证「消息按时入队」，不保证「立即执行」。

### Q10. Java Looper 和 native Looper 有什么区别？
**常考厂商**：华为 / 比亚迪
**考点**：框架分层
**答案**：
- Java Looper 在 `frameworks/base/core/java/android/os/Looper.java`，服务 Java 层 Handler/MessageQueue。
- native Looper 在 `system/core/libutils/Looper.cpp`（`pollOnce` 181、`pollInner` 217），服务 Native 层（InputDispatcher、SurfaceFlinger 等）。
- 两者都基于 epoll/pipe 的「阻塞 + 唤醒」，但对象、API、使用场景不同，不能互相替代。
- **加分项**：Java MessageQueue 底层通过 JNI 调 native `nativePollOnce`，不是直接复用 native Looper 类。

---

## 5. 新手阅读指引

#### 第 1 步：先立起三个对象
- **读什么**：`Looper.java` 行 108-135、260-292；`Handler.java` 行 97-108、255-259；`MessageQueue.java` 行 319-423。
- **为什么读**：先搞清楚「谁持有谁、谁在哪个线程跑」。
- **答案要点**：一线程一 Looper；Handler 绑定 Looper；MessageQueue 是临界区；loop 在 Looper 线程。
- **自测问题**：一个线程能有几个 Handler？几个 Looper？

#### 第 2 步：跟一遍消息的一生
- **读什么**：`MessageQueue.enqueueMessage` 549-601、`next` 319-423、`Looper.loopOnce` 159-215。
- **为什么读**：入队、阻塞、唤醒、分发是主链。
- **答案要点**：按 when 排序；nativePollOnce 阻塞；屏障只放异步；IdleHandler 在空闲跑。
- **自测问题**：延迟消息需要定时器线程吗？

#### 第 3 步：看主线程与系统服务
- **读什么**：`ActivityThread.main` 7895-7946；AMS 2411-2420；WMS 749/756；`Choreographer` 1244/1278/1296；`ViewRootImpl` 2329/2346。
- **为什么读**：把 Handler 放回真实系统，理解 UI/VSync/ANR。
- **答案要点**：主线程 Looper 在 ActivityThread；AMS 用 ServiceThread；VSync 通过消息入队；屏障保证 traversal 优先。
- **自测问题**：VSync 到了为什么还会掉帧？

#### 动手验证
```bash
adb shell dumpsys activity | grep -i "main thread"
adb shell setprop log.looper.$(adb shell stat -c %u /data/local/tmp 2>/dev/null || echo 1000).main.slow 1
adb logcat -s Looper ActivityManager
adb shell cat /data/anr/traces.txt
```

> 属性名里的 uid 以目标进程实际 uid 为准；不确定时用 `adb shell ps -A | grep <进程>` 查。

---

## 6. 边界说明

**深入分析**：
- Java Looper/MessageQueue/Handler 的入队、阻塞、屏障、分发、IdleHandler、HandlerThread。

**简要说明**：
- native Looper 只讲与 Java 层的对应关系，不展开 epoll 实现。
- Choreographer/VSync 只讲与 Handler 的衔接，帧调度细节见 `sf/03_vsync_sync`。
- AMS/WMS 只讲 Handler 线程模型，业务细节见 `ams/`、`wms/`。

**明确不做**：
- 不把 Java Looper 与 native Looper 混为一谈。
- 不声称 Handler 能保证实时性；它只保证顺序与延迟，不保证截止时间。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Handler 与 Looper"]
    SELF --> APP["App 主线程 ActivityThread"]
    SELF --> AMS["AMS ServiceThread 与 mUiHandler"]
    SELF --> WMS["WMS mH 与动画线程"]
    SELF --> CH["Choreographer 与 VSync"]
    SELF --> ANR["ANR 与 traces"]
    SELF --> BINDER["Binder 线程池"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| App 主线程 | 主 Looper 创建与 loop | `ActivityThread.java:7895/7917/7946` | 生命周期、输入、绘制的串行调度 |
| AMS | `mHandlerThread`/`mUiHandler` | `ActivityManagerService.java:2411-2415` | 进程启动、OOM adj、UI 回调 |
| WMS | `mH`/`mAnimationHandler` | `WindowManagerService.java:749/756` | 窗口事务、动画帧 |
| Choreographer | VSync 消息入队 | `Choreographer.java:1244/1278/1296` | 帧回调与 traversal |
| ANR | 主线程堆栈 | `ActivityManagerService.java:510/3458` | ANR 取证 |
| Binder | 线程池与消息循环解耦 | `IPCThreadState` | 跨进程调用不阻塞 Looper |

**逐模块业务说明**：
- **App 主线程**：`ActivityThread.main` 建主 Looper，所有生命周期/输入/绘制消息在这里串行执行；任何长任务都会直接阻塞 UI。
- **AMS**：把进程管理消息放到 `ServiceThread`，避免与 UI 抢主线程；`mUiHandler` 只做需要 UI 上下文的回调。
- **WMS**：`mH` 处理窗口事务，`mAnimationHandler` 跑动画；两者分开避免动画帧拖慢窗口事务。
- **Choreographer**：把 VSync 转成主线程消息，是「显示节拍」进入 Java 世界的入口。
- **ANR**：主线程阻塞到阈值后，AMS dump 主线程堆栈到 `/data/anr`，这是排障的第一手证据。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 Handler 当线程**：Handler 只是投递器，执行线程由 Looper 决定。
2. **在子线程 new Handler()**：当前线程没有 Looper 会抛 `RuntimeException`；应显式传 Looper 或用 HandlerThread。
3. **主线程做 IO/等锁**：Handler 只保证顺序，不保证不阻塞；主线程任何长任务都会掉帧/ANR。
4. **同步屏障不配对**：`postSyncBarrier` 必须 `removeSyncBarrier`，否则同步消息永久卡住。
5. **quit 后继续 send**：消息静默丢失，只留一条 logcat 警告。
6. **Handler 泄漏**：非静态内部类持有 Activity；用静态类 + WeakReference 或及时移除消息。

### 8.2 调试入口

```bash
# 主线程慢消息
adb shell setprop log.looper.<uid>.main.slow 1
adb logcat -s Looper

# 主线程堆栈
adb shell dumpsys activity | grep -A20 "main thread"
adb shell cat /data/anr/traces.txt

# 消息队列/屏障（dumpsys 输出因版本而异）
adb shell dumpsys activity processes
```

### 8.3 版本差异

- Android 13 的 `Handler` 隐式构造已标记 deprecated（`Handler.java:142-149`），推荐显式 Looper 或 Executor。
- `Handler.createAsync`（`:275`）是异步消息的标准入口；旧代码常用反射设置 `mAsynchronous`，不要沿用。
- `Looper.loop` 的慢日志属性 `log.looper.<uid>.<thread>.slow` 在本基线可用（`:277-283`）。

### 8.4 面试陷阱

- **陷阱**：「Handler 是线程」——不是，Looper 才和线程绑定。
- **陷阱**：「post 一定比 sendMessage 快」——只是分派路径不同，入队成本一样。
- **陷阱**：「同步屏障是黑科技」——它是框架内部机制，App 不应随意使用；滥用会导致系统消息饥饿。
- **高分思路**：从「对象关系 → 入队/阻塞 → 分发 → 真实系统（VSync/ANR）→ 排障」五段讲，每段给一个行号。

### 8.5 与其他专题的衔接

- Binder 线程池与 Looper 的关系见 `boot/09_binder`。
- VSync/Choreographer 细节见 `sf/03_vsync_sync`。
- ANR 取证见 `ams/08_error_anr` 与 `boot/07_troubleshooting`。
- 主线程卡顿优化见 `boot/06_boot_optimization`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把 Handler 的 API 再讲一遍，而是把「知道 post/sendMessage」变成「能讲清谁持有谁、消息怎么排队、主线程为什么卡」：先用 ZPD 找到缺失的脚手架，再用费曼三轮——第 1 轮讲给门外汉，第 2 轮扛同事追问，第 3 轮讲给面试官并迁移到卡顿 / ANR 取证。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 线程与主线程的概念；回调 / 任务队列的基本直觉；知道 ANR 与主线程阻塞有关 | 不看本文能说出「为什么 UI 操作必须在主线程」 | 答不出先补 `boot/09_binder` 的线程模型 |
| 最近发展区（借力可学会） | 一线程一 Looper、`prepareMainLooper`、`Looper.loop` 与 `loopOnce`、`MessageQueue.enqueueMessage` 的有序插入、`next` 的 `nativePollOnce` / 同步屏障 / IdleHandler、`dispatchMessage` 三级分派、HandlerThread、Choreographer 与 VSync、`log.looper` 慢日志、系统服务的 ServiceThread | 借助 1.4 对象关系与 2.1-2.8 锚点，能复述消息从入队到回调的完整一生 | 先看 1.3、1.4 图 → 合上文档口述 → 卡壳处回看对应行 |
| 超出当前区（暂不要求） | native Looper 的 epoll 实现细节、Choreographer 帧调度细节（`sf/03_vsync_sync`）、AMS/WMS 具体业务 | 知道它们属于 native / SF / 业务专题即可 | 读第 6 章边界说明；后续看 `boot/09_binder`、`boot/07_troubleshooting` |

**先行组织者（读前 30 秒）**：把 Looper 想成「每个线程自带的一个排队窗口」——Looper 是窗口本身，MessageQueue 是按「何时该办」排好的队伍，Handler 是投递员（只负责往某个窗口塞单子），Message 是单子；窗口只有一个人（Looper 所在线程），按队伍顺序一张张叫号，轮到谁就由投递员交给对应窗口办。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `frameworks/base/core/java/android/os/Looper.java` 行 108 的 `prepare`、行 127 的 `prepareMainLooper`、行 159 的 `loopOnce`、行 260 的 `loop`。
2. `frameworks/base/core/java/android/os/MessageQueue.java` 行 319 的 `next`（行 335 `nativePollOnce`、行 342-348 同步屏障）、行 549-601 的 `enqueueMessage`（行 598 `nativeWake`）。
3. `frameworks/base/core/java/android/os/Handler.java` 行 97-108 的 `dispatchMessage`；主线程入口在 `ActivityThread.java` 行 7917 的 `Looper.prepareMainLooper()` 与行 7946 的 `Looper.loop()`。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 Looper、MessageQueue、nativePollOnce 这些词，讲清「为什么一个线程里的任务能按顺序、可延迟地执行」。

**我的 30 秒人话版**：
> 每个线程都可以有一个「排队窗口」，窗口只有一个人办事，所以任务天然按顺序来，不用到处加锁。别的线程想让它干活，不是直接冲进去做，而是把一张写着「干什么、什么时候办」的单子交到投递员（Handler）手里，投递员按时间把单子插进队伍（MessageQueue）。窗口没单子时就睡觉，不耗电；有新单子插进来就把窗口叫醒。窗口取到单子就按单子类型交给对应的人处理。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 窗口为什么会睡觉、又有谁叫醒 | `MessageQueue.next` 的 `nativePollOnce`（行 335）、`enqueueMessage` 的 `nativeWake`（行 598）（2.4、2.3 节） | 没消息时睡眠；新消息插到队首或更早时 `nativeWake` 唤醒，空闲不占 CPU |
| 一个线程能有几个窗口 | `Looper.prepare`（行 108）用 `ThreadLocal` 存 Looper，行 116 写入（2.1 节） | 一个线程只能一个 Looper；但可以有多个 Handler 投递到同一个 Looper |
| 为什么主线程不能被 quit | `prepareMainLooper`（行 127）用 `prepare(false)`；`MessageQueue.quit` 对 main queue 抛异常（行 425-428）（Q2） | 主线程退出意味着 UI / 输入 / 生命周期消息全部停止，进程等同死亡 |

**本轮过关标准**：合上文档，能用「窗口 + 队伍 + 投递员 + 单子」讲清 Handler/Looper/MessageQueue 的关系，并说出「为什么一个线程可以有很多 Handler 但只能有一个 Looper」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲错的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：延迟消息需要额外的定时器线程吗？如果不需要，靠什么醒来？
   - **答**：不需要。`enqueueMessage` 按 `when` 插入有序链表（`MessageQueue.java:549-601`），`next` 算出 `nextPollTimeoutMillis = msg.when - now` 交给 `nativePollOnce` 睡眠（`:335`）；新消息插到队首或更早时会 `nativeWake`（`:598`），到期由内核 / 管道唤醒。
   - **源码证据**：2.3、2.4 节、Q5；`MessageQueue.java:549-601/335/598`。
2. **追问**：同步屏障是什么？为什么会让「线程没 ANR、界面却不动」？
   - **答**：`postSyncBarrier`（`MessageQueue.java:472`）插入 `target == null` 的特殊节点，`next` 遇到它只放行 `isAsynchronous()` 消息（`:342-348`）；`ViewRootImpl.scheduleTraversals` 投屏障（行 2329）、traversal 后移除（行 2346），保证渲染优先。若屏障未配对移除，后续同步消息永远取不到。
   - **源码证据**：2.4、2.6 节、Q4；`MessageQueue.java:342-348/472`、`ViewRootImpl.java:2329/2346`。
3. **追问**：往已经退出的 HandlerThread 发消息会崩溃吗？为什么调用方常常不知道？
   - **答**：不会崩。`enqueueMessage` 检查 `mQuitting`，打 `sending message to a Handler on a dead thread` 警告后调用 `msg.recycle()` 并返回 false；调用方通常不检查 `sendMessage` 的返回值，所以表现为消息静默丢失。
   - **源码证据**：2.3 节、Q6；`MessageQueue.java:559-564`、`Looper.quitSafely` 行 396。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「Handler 就是线程」→ 错。Handler 只是投递器，执行线程由 Looper 决定（1.5 表、8.1 节第 1 条）。
- **反例 2**：「`sendMessage` 一定立即执行」→ 错。它只入队，执行看 Looper 何时取到（1.5 表、2.3 节）。
- **反例 3**：「VSync 来了就一定会立刻绘制」→ 错。Choreographer 的 `onVsync` 只是把 `doFrame` 包成消息 `sendMessageAtTime` 投到主线程队列（行 1278），真正执行在行 1296，仍受前面消息影响（2.6 节、Q9）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不清 `Looper.prepare`、`prepareMainLooper`、`loop` 三者的关系 → 回看 2.1、2.2、Q1。
2. 把 `post` 和 `sendMessage` 的分派路径说成一回事 → 回看 2.5、Q3。
3. 解释不了 `nativePollOnce` 与 `nativeWake` 的配合 → 回看 2.3、2.4、Q5。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 Handler 体系，并能把同一框架迁移到「主线程卡顿定位」。

**三句话压缩版**：
1. **是什么**：Handler/Looper/MessageQueue 是 Android Java 层的线程内消息循环：Looper 与线程一对一，Handler 绑定 Looper 投递，MessageQueue 按 `when` 排序。
2. **怎么走**：`Looper.prepare`（108）→ `enqueueMessage`（549-601）按 `when` 插入并在需要时 `nativeWake`（598）→ `next`（319）经 `nativePollOnce`（335）取队首、遇屏障只放异步 → `Looper.loopOnce`（159）分发 → `dispatchMessage`（97-108）三级分派 → `Message.recycle`（308）回池。
3. **为什么/边界**：一线程一 Looper 带来无锁串行；延迟消息靠有序链表 + 睡眠唤醒而非定时器；`nativePollOnce` 底层、Choreographer 帧细节属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 中间画一个方框「线程」；框内画 `Looper (ThreadLocal)`，下面连 `MessageQueue（按 when 排序的链表）`；外面画多个 Handler 箭头指向 MessageQueue，每条标 `sendMessage / post`；从 MessageQueue 向左下画 `nativePollOnce 335` / `nativeWake 598`，向右画 `onVsync 1244 → sendMessageAtTime 1278 → doFrame 1296`，向右下画 `postSyncBarrier 472 / removeSyncBarrier 2346` 的屏障虚线；右侧标 `log.looper.<uid>.<线程名>.slow`（`:277-283`）。

**迁移题（换场景仍用同一框架）**：
- 问题：用户反馈「滑动时掉帧，但没 ANR」，怎么用主线程消息循环定位？
- 参考思路：先怀疑主线程队列前面有长同步消息；用 `adb shell setprop log.looper.<uid>.main.slow 1` 后复现，看 `>>>>> Dispatching` 到 `<<<<< Finished` 的间隔与 `Slow dispatch/delivery` 慢日志（`Looper.java:277-283/294-304`）；再看是否有同步屏障未配对移除（`MessageQueue.java:472`、`ViewRootImpl.java:2329/2346`）；检查 Choreographer 的 `doFrame` 是否被前面消息拖延（`:1278/1296`），以及 IdleHandler 是否做过重活。
- **参考思路的正确性提示**：属性名里的 uid 以目标进程实际 uid 为准，命令来自 Q8、2.2、2.4 节。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出 Handler → MessageQueue → Looper 的对象关系与 `enqueueMessage 549` / `next 319` / `loop 260` 三处锚点。
2. 解释延迟消息、同步屏障、消息回收各自的实现位置与边界。
3. 给定「主线程卡顿但没 ANR」，按慢日志、同步屏障、Choreographer、IdleHandler 写出排查顺序。

**回到原文补课路径**：
- 对象模型与 prepare：回看 2.1、2.2、Q1、Q2。
- 入队、阻塞、屏障与 IdleHandler：回看 2.3、2.4、Q4、Q5。
- 分发与 HandlerThread：回看 2.5-2.7、Q3、Q6。
- 真实系统与调试：回看 2.8、Q8-Q10、8.2 节；Binder 线程模型见 `boot/09_binder`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../12_debugging/Boot调试手册.md)。
