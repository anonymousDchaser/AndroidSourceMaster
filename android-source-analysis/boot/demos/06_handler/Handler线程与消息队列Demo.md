# Handler 线程与消息队列完整 Demo

> 导航：[总目录](../../../README.md) · [Boot](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；API/行号均在基线源码实测。平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

系统服务/车机 App 里常见三类需求：

1. **后台串行任务**：多个采集/解析任务必须按顺序执行，但不能占用主线程。
2. **主线程回调**：后台结果要切回主线程更新 UI。
3. **卡顿取证**：主线程某条消息执行过久，要能打出「哪条消息、多久」。

本 Demo 实现一个可复用的 `HandlerWorker` + 主线程分发 + 卡顿检测 + IdleHandler + 同步屏障演示。

**功能需求**：

- 后台 `HandlerThread` 串行执行任务，支持延迟、取消、退出。
- 主线程 `Handler` 接收结果并更新 UI。
- 主线程消息执行超过阈值时打印 `>>>>> Dispatching` 到 `<<<<< Finished` 的耗时。
- 空闲时执行低优先级任务（IdleHandler）。
- 演示同步屏障只放行异步消息，且必须配对移除。
- 功能开关 `persist.sys.boot.demo.handler`，默认关闭。

**非功能需求**：

- 不泄漏 Activity/Context；退出时 `quitSafely` + `join`。
- 卡顿检测只在 debug/属性开启时安装，避免线上开销。
- 同步屏障演示最长 500ms，超时强制移除，避免卡死。

## 2. AOSP 原生实现全景

相关源码：

- `frameworks/base/core/java/android/os/Looper.java`：`prepare` 108、`prepareMainLooper` 127、`loop` 260、`loopOnce` 159。
- `frameworks/base/core/java/android/os/Handler.java`：`dispatchMessage` 97、构造 255、`post` 426、`sendMessage` 634。
- `frameworks/base/core/java/android/os/MessageQueue.java`：`next` 319、`postSyncBarrier` 472、`removeSyncBarrier` 517、`enqueueMessage` 549、`addIdleHandler` 124。
- `frameworks/base/core/java/android/os/HandlerThread.java`：类 28、`run` 58、`getLooper` 77。
- `frameworks/base/core/java/android/app/ActivityThread.java`：`main` 7895、`prepareMainLooper` 7917、`loop` 7946。
- `frameworks/base/core/java/android/view/Choreographer.java`：`onVsync` 1244、`sendMessageAtTime` 1278、`doFrame` 1296。

**调用链**：

```mermaid
sequenceDiagram
    participant BG as 后台任务
    participant HW as HandlerWorker 的 Handler
    participant HT as HandlerThread Looper
    participant MH as 主线程 Handler
    participant UI as UI
    BG->>HW: sendMessage
    HW->>HT: enqueueMessage
    HT->>HW: dispatchMessage
    HW->>MH: post 结果
    MH->>UI: 更新界面
```

**评述**：后台任务与主线程更新是两条独立 Looper；不要用同一个 Handler 跨线程「直接调用」，必须通过目标线程的 Handler 投递。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| 线程内串行队列 | ✅ | Looper/MessageQueue |
| 延迟/定时 | ✅ | `sendMessageDelayed`/`postDelayed` |
| 取消单条/全部 | ✅ | `removeMessages`/`removeCallbacksAndMessages` |
| 任务优先级 | ❌ | 只有同步屏障；没有优先级队列 |
| 卡顿检测 | ❌ | 需自己接 `Looper.setMessageLogging` 或 Perfetto |
| 任务返回值/Future | ❌ | Handler 是单向投递，需自己包 Future |
| 协程/结构化并发 | ❌ | 需 Kotlin Coroutines 或 Executor |

**结论**：Handler 适合「串行、延迟、线程绑定」；需要并行/返回值/取消组合时，用 Executor/Coroutine 更合适。

## 4. 方案选型

| 方案 | 原理 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. HandlerThread + Handler | 独立 Looper 串行 | 简单、顺序确定、易调试 | 单线程吞吐有限 | **本 Demo** |
| B. ExecutorService | 线程池 | 并行、Future、超时 | 顺序需额外保证 | 批量 IO/并行任务 |
| C. Kotlin Coroutines | 挂起/结构化并发 | 取消/异常传播好 | 需 Kotlin | 新代码 |
| D. Thread + BlockingQueue | 手写队列 | 完全可控 | 重复造轮子 | 特殊场景 |

**选型结论**：系统服务里的「串行状态机 + 延迟消息」用 A；需要并行/返回值用 B；不要用裸 Thread 重复实现 Handler。

## 5. 完整实现

### 5.1 工程结构

```text
app/src/main/java/com/example/handlerdemo/
  HandlerWorker.java
  MainThreadPoster.java
  BlockDetector.java
  IdleTaskScheduler.java
  SyncBarrierDemo.java
  DemoSwitch.java
  MainActivity.java
```

### 5.2 后台串行 Worker

```java
// HandlerWorker.java
package com.example.handlerdemo;

import android.os.Handler;
import android.os.HandlerThread;
import android.os.Message;
import android.os.Process;
import android.os.SystemClock;
import androidx.annotation.NonNull;

public final class HandlerWorker {
    public interface Callback {
        void onTask(int what, Object obj, long costMs);
    }

    private final HandlerThread thread;
    private final Handler handler;
    private final Callback callback;

    public HandlerWorker(String name, Callback callback) {
        this.callback = callback;
        // 后台线程优先级略低于主线程，避免与 UI 抢 CPU
        thread = new HandlerThread(name, Process.THREAD_PRIORITY_BACKGROUND);
        thread.start();
        handler = new Handler(thread.getLooper(), this::handleMessage);
    }

    private boolean handleMessage(@NonNull Message msg) {
        long start = SystemClock.uptimeMillis();
        try {
            // 真实业务：解析/采集/写文件
            if (msg.obj instanceof Runnable) {
                ((Runnable) msg.obj).run();
            }
        } finally {
            long cost = SystemClock.uptimeMillis() - start;
            if (callback != null) callback.onTask(msg.what, msg.obj, cost);
        }
        return true;
    }

    public void execute(int what, Object obj, long delayMs) {
        Message msg = Message.obtain(handler, what, obj); // 复用对象池
        if (delayMs <= 0) {
            handler.sendMessage(msg);
        } else {
            handler.sendMessageDelayed(msg, delayMs);
        }
    }

    public void cancel(int what) {
        handler.removeMessages(what);
    }

    public void quit() {
        handler.removeCallbacksAndMessages(null);
        thread.quitSafely();          // 只清未来消息
        try {
            thread.join(1000);        // 等线程退出，避免泄漏
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }
}
```

**关键点**：

- `HandlerThread` 的 Looper 在 `run` 里创建（`HandlerThread.java:58-68`），`getLooper` 会阻塞到就绪。
- `quitSafely` 只清未来消息；`removeCallbacksAndMessages(null)` 先清全部再退出。
- `Message.obtain(Handler, int, Object)` 直接绑定 target，避免重复设置。

### 5.3 主线程分发

```java
// MainThreadPoster.java
package com.example.handlerdemo;

import android.os.Handler;
import android.os.Looper;

public final class MainThreadPoster {
    private final Handler main = new Handler(Looper.getMainLooper());

    public void post(Runnable r) {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            r.run();                  // 已在主线程，直接执行，避免多一次入队
        } else {
            main.post(r);
        }
    }

    public void postDelayed(Runnable r, long delayMs) {
        main.postDelayed(r, delayMs);
    }

    public void remove(Runnable r) {
        main.removeCallbacks(r);
    }
}
```

**为什么判断当前线程**：主线程调用 `post` 会多一次入队延迟；直接执行更符合「同步语义」，但注意不要在递归中无限展开。

### 5.4 主线程卡顿检测

```java
// BlockDetector.java
package com.example.handlerdemo;

import android.os.Looper;
import android.os.SystemClock;
import android.util.Log;
import android.util.Printer;

public final class BlockDetector implements Printer {
    private static final String TAG = "BlockDetector";
    private final long thresholdMs;
    private long dispatchStart;
    private boolean installed;

    public BlockDetector(long thresholdMs) {
        this.thresholdMs = thresholdMs;
    }

    public void start() {
        if (installed) return;
        Looper.getMainLooper().setMessageLogging(this); // Looper.java 行 345
        installed = true;
    }

    public void stop() {
        if (!installed) return;
        Looper.getMainLooper().setMessageLogging(null);
        installed = false;
    }

    @Override
    public void println(String x) {
        long now = SystemClock.uptimeMillis();
        if (x.startsWith(">>>>> Dispatching")) {       // Looper.java 行 170-171
            dispatchStart = now;
        } else if (x.startsWith("<<<<< Finished")) {
            long cost = now - dispatchStart;
            if (cost >= thresholdMs) {
                Log.w(TAG, "main thread blocked " + cost + "ms: " + x);
            }
        }
    }
}
```

**注意**：`setMessageLogging` 的打印是同步的，线上开启会增加开销；只在 debug/属性开启时安装，并在 `onDestroy` 调 `stop()`。

### 5.5 IdleHandler

```java
// IdleTaskScheduler.java
package com.example.handlerdemo;

import android.os.Looper;
import android.os.MessageQueue;

public final class IdleTaskScheduler {
    public static void scheduleOnce(Runnable task) {
        MessageQueue queue = Looper.getMainLooper().getQueue();
        queue.addIdleHandler(() -> {     // MessageQueue.java 行 124
            task.run();
            return false;                // false：执行一次后移除
        });
    }

    public static void scheduleRepeating(Runnable task) {
        MessageQueue queue = Looper.getMainLooper().getQueue();
        queue.addIdleHandler(() -> {
            task.run();
            return true;                 // true：保留，下次空闲继续
        });
    }
}
```

**边界**：IdleHandler 只在「队列空或队首未到期」时执行；主线程持续有消息时可能很久不跑，不能用来做实时任务。

### 5.6 同步屏障演示

```java
// SyncBarrierDemo.java
package com.example.handlerdemo;

import android.os.Handler;
import android.os.Looper;
import android.os.MessageQueue;
import android.util.Log;

public final class SyncBarrierDemo {
    private static final String TAG = "SyncBarrier";

    public static void run() {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            throw new IllegalStateException("run on a worker thread, not main");
        }
        MessageQueue queue = Looper.getMainLooper().getQueue();
        int token = queue.postSyncBarrier();      // MessageQueue.java 行 472
        Handler async = Handler.createAsync(Looper.getMainLooper()); // 行 275
        try {
            // 屏障期间：同步消息被挡住，异步消息仍执行
            async.post(() -> Log.d(TAG, "async message runs through barrier"));
            Thread.sleep(300);                    // 仅演示；调用方必须在工作线程
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } finally {
            queue.removeSyncBarrier(token);       // 必须配对移除 行 517
        }
    }
}
```

**警告**：不要在业务代码里随意用同步屏障；屏障期间主线程的同步消息（包括生命周期/输入）会被挡住。Demo 只在独立线程 sleep 演示，且最终一定移除。

### 5.7 功能开关

```java
// DemoSwitch.java
package com.example.handlerdemo;

public final class DemoSwitch {
    public static boolean enabled() {
        try {
            Class<?> sp = Class.forName("android.os.SystemProperties");
            return (Boolean) sp.getMethod("getBoolean", String.class, boolean.class)
                    .invoke(null, "persist.sys.boot.demo.handler", false);
        } catch (Throwable t) {
            return false;
        }
    }
}
```

### 5.8 MainActivity 关键代码

```java
public final class MainActivity extends Activity {
    private HandlerWorker worker;
    private MainThreadPoster poster;
    private BlockDetector detector;

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        poster = new MainThreadPoster();
        if (DemoSwitch.enabled()) {
            detector = new BlockDetector(50);
            detector.start();
        }
        worker = new HandlerWorker("demo-worker", (what, obj, cost) ->
                poster.post(() -> {
                    // 更新 UI
                }));
        worker.execute(1, () -> {
            // 后台任务
        }, 0);
        IdleTaskScheduler.scheduleOnce(() -> {
            // 空闲任务
        });
    }

    @Override protected void onDestroy() {
        if (detector != null) detector.stop();
        if (worker != null) worker.quit();
        super.onDestroy();
    }
}
```

## 6. 集成编译

**普通 App**：

```gradle
android {
    compileSdk 33
    defaultConfig { minSdk 30; targetSdk 33 }
}
```

**系统 App（源码树内）**：

```bp
android_app {
    name: "HandlerDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
}
```

**属性声明**（`property_contexts`）：

```text
persist.sys.boot.demo.handler u:object_r:system_prop:s0 exact bool
```

## 7. 验证方法

```bash
# 1. 打开 Demo 开关
adb root
adb shell setprop persist.sys.boot.demo.handler true
adb shell getprop persist.sys.boot.demo.handler

# 2. 看卡顿日志（属性开启后）
adb logcat -s BlockDetector Looper

# 3. 看主线程慢消息（系统属性）
adb shell setprop log.looper.$(adb shell ps -A | grep com.example.handlerdemo | awk '{print $2}' | head -1).main.slow 1
adb logcat -s Looper

# 4. ANR 取证
adb shell ls /data/anr/
adb shell cat /data/anr/traces.txt
```

**预期现象**：

- 后台任务按提交顺序执行；延迟任务在指定时间后执行。
- 主线程长任务超过 50ms 时，`BlockDetector` 打印耗时。
- IdleHandler 在界面空闲时执行，持续有消息时延后。
- 同步屏障演示期间异步消息执行、同步消息等待；300ms 后屏障移除，同步消息恢复。
- 退出页面后 `HandlerThread` 结束，`ps -T` 看不到 `demo-worker`。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 子线程 new Handler 崩溃 | 线程没有 Looper | 看异常 `No Looper` | 用 HandlerThread 或显式传 Looper |
| 消息不执行 | 线程已 quit / Handler 绑错 Looper | logcat 搜 `dead thread` | 检查 `quitSafely` 时机，重建 Worker |
| 主线程卡顿 | 消息回调里做 IO/等锁 | `BlockDetector`/`log.looper` | 移到后台线程，拆小消息 |
| 界面不动但无 ANR | 同步屏障未移除 | `dumpsys activity` 看 barrier | 确保 `removeSyncBarrier` 在 finally |
| IdleHandler 不跑 | 主线程一直有消息 | 打点队列状态 | 改为延迟消息/后台任务 |
| 内存泄漏 | Handler 持有 Activity | LeakCanary | 静态类 + WeakReference，及时 remove |
| 退出后线程还在 | 未 quit/join | `ps -T` | `removeCallbacksAndMessages` + `quitSafely` + `join` |
| 延迟时间不准 | 用了 `sendMessageAtTime` 的错时间基 | 检查 uptimeMillis | 统一用 `SystemClock.uptimeMillis` |

## 9. 风险回退

- **功能开关**：`persist.sys.boot.demo.handler`，默认 `false`；关闭时不安装 `BlockDetector`、不启用屏障演示。
- **代码回退**：删除 `BlockDetector.start()`；`HandlerWorker` 改用 Executor。
- **紧急处置**：
  - 屏障卡死：`removeSyncBarrier(token)`，或重启进程。
  - 线程泄漏：`quitSafely` + `join`，必要时 `interrupt`。
- **灰度**：先在一台台架开启卡顿检测，观察日志量/CPU 开销，再决定是否上线。

## 10. 延伸问答

**Q1. HandlerThread 和普通 Thread 有什么区别？**
A：HandlerThread 在 `run` 里自动 `Looper.prepare` + `loop`，并提供 `getLooper` 同步等待；普通 Thread 需要自己建 Looper。

**Q2. 为什么 `Handler` 构造推荐显式传 Looper？**
A：隐式构造依赖当前线程的 ThreadLocal，容易在无 Looper 线程崩溃或绑错线程；Android 13 已标记 deprecated（`Handler.java:142-149`）。

**Q3. 主线程为什么不能 quit？**
A：`prepareMainLooper` 以 `quitAllowed=false` 创建（`Looper.java:127`），`MessageQueue.quit` 对主队列抛异常（`MessageQueue.java:425-428`）。

**Q4. 同步屏障会不会导致 ANR？**
A：屏障本身不触发 ANR，但同步消息被长期挡住会表现为界面无响应；AMS 的输入/生命周期消息也是同步消息，最终可能触发 ANR。

**Q5. IdleHandler 能做什么？**
A：适合低优先级、可延后的任务（预加载、日志落盘、资源回收）；不能保证执行时间。

**Q6. 卡顿检测为什么用 `setMessageLogging`？**
A：`Looper.loopOnce` 在分发前后调用 `Printer`（`Looper.java:168-171`），这是无侵入测量单条消息耗时的官方入口。

**Q7. `sendMessage` 返回 false 意味着什么？**
A：消息未入队，常见于队列已 quit；`MessageQueue.enqueueMessage` 会打 `sending message to a Handler on a dead thread` 并回收消息（`MessageQueue.java:559-564`）。

**Q8. Handler 能保证实时性吗？**
A：不能。它只保证顺序与延迟；前面有长消息时，后面的消息只能等。

**Q9. 为什么 `Message.obtain` 比 `new Message` 好？**
A：对象池复用，减少 GC；高频消息（触摸/帧）尤其明显（`Message.java:153/308`）。

**Q10. 这个 Demo 能直接量产吗？**
A：不能。需补：线程命名/优先级规范、异常兜底、卡顿上报采样、屏障使用的代码评审、长时间压测。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
