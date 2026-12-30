# IMS 启动与体系结构（功能 01）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录（品牌定制的 Android 13 分支）
> 核心文件：`SystemServer.java`、`InputManagerService.java`、`NativeInputManagerService.java`、
> `com_android_server_input_InputManagerService.cpp`、`InputManager.cpp`。
> 所有行号均来自真实 Grep/Read；Native 层只描述接口与调用边界。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**IMS（InputManagerService）是 Android 输入系统的 Java 门面。** 本专题回答：从 `system_server` 启动到「输入系统可以接收触摸/按键」，究竟 new 了哪些对象、谁调用谁、Java→JNI→native 的边界在哪。

IMS 本体（`InputManagerService.java` 行 152）只是 `IInputManager.Stub` 的子类，**自己不读设备、也不派发事件**。真正的读取与分发在 native 的 `inputflinger` 对象树里：

- **Java 层**：`InputManagerService` —— Binder 服务、策略回调汇聚点、设置项观察者；
- **JNI 适配层**：`NativeInputManager` —— 同时实现 Reader/Dispatcher 两套 Policy 接口，把 native 回调转成 Java 调用；
- **Native 管理层**：`InputManager` —— 装配管线并启停两条线程；
- **Native 执行层**：`InputReader` 与 `InputDispatcher` 各占一条线程（详见 03/04 篇）。

### 1.2 为什么（Why）

1. **Java/Native 分层**：高频路径（每帧数百个 motion）避免 JNI 往返与 Java GC；策略（Home 键、键盘布局、指针速度）必须走 Java 才能复用 WMS/Settings。于是 `NativeInputManager` 用一套对象实现两套 Policy 接口（JNI cpp 行 251-254）。
2. **Injector 间接构造**：`InputManagerService.java` 行 420 的测试构造通过 `Injector.getNativeService`（行 406-408）拿到 `NativeImpl`，单测可替换 fake，不真开 `/dev/input`。
3. **start 要等 WMS**：`SystemServer.java` 行 1642 先用 IMS 构造 WMS，行 1675 回填 `wm.getInputManagerCallback()`，行 1676 才 `start()`。reader 一启动就可能读到按键并回调策略，此时必须有 WMS 回调。
4. **两条线程**：`InputManager::start()`（InputManager.cpp 行 73）先启 dispatcher 再启 reader，失败时回滚（行 84）。reader 只产出规范化事件，dispatcher 只管找窗口并等 ACK，互不阻塞。
5. **viewport 单独同步**：触摸坐标换算依赖显示器尺寸/旋转，由 `DisplayManagerService.java` 行 2800 经 `InputManagerInternal` 推送，再经 JNI 落到 native（IMS.java 行 582-587）。

### 1.3 怎么做（How）

一句话：**SystemServer 在 `startOtherServices` 中 new IMS → 构造 WMS 并注册 `"input"` 服务 → 回填 WMS 回调后 `start()` → JNI `nativeInit` 构造 `NativeInputManager` 与 `InputManager` → `nativeStart` 启动 dispatcher 与 reader 两线程 → systemReady 阶段 `systemRunning()` 收尾**。

### 1.4 架构图与关键证据

```mermaid
graph TD
    SS["SystemServer startOtherServices"]
    IMSJ["Java InputManagerService"]
    NIMS["NativeInputManagerService NativeImpl"]
    NIM["JNI NativeInputManager"]
    IM["Native InputManager"]
    ID["InputDispatcher 线程"]
    IR["InputReader 线程"]
    WMS["WindowManagerService"]
    SS -->|"行1626 new"| IMSJ
    SS -->|"行1642 作为参数"| WMS
    SS -->|"行1675 回填 行1676 start"| IMSJ
    IMSJ -->|"行427 持有 mNative"| NIMS
    NIMS -->|"native init 行203"| NIM
    NIM -->|"行424 new InputManager"| IM
    IM -->|"行74"| ID
    IM -->|"行80"| IR
```

**知识点评述**：最容易犯的错是把 `InputManagerService`（Java Binder 服务）与 `InputManager`（native 对象）当成同一个东西。它们靠 `mPtr`（`NativeInputManagerService.java` 行 197）关联，JNI 侧 `getNativeInputManager`（cpp 行 1493-1496）用 `GetLongField` 还原指针。

---

## 2. 核心代码剖析

### 2.1 SystemServer：构造、注册、启动三个时刻

`frameworks/base/services/java/com/android/server/SystemServer.java`

```java
// 行 1625-1627（startOtherServices 内）
t.traceBegin("StartInputManagerService");
inputManager = new InputManagerService(context);      // 1626：直接 new
t.traceEnd();
// 行 1642-1647：WMS 依赖 IMS，并把 IMS 发布为 Binder 服务
wm = WindowManagerService.main(context, inputManager, !mFirstBoot, mOnlyCore,
        new PhoneWindowManager(), mActivityManagerService.mActivityTaskManager);
ServiceManager.addService(Context.WINDOW_SERVICE, wm, ...);
ServiceManager.addService(Context.INPUT_SERVICE, inputManager,
        false, DUMP_FLAG_PRIORITY_CRITICAL);          // 1646-1647：注册 "input"
```

**逐段讲解**：`startOtherServices`（行 1455）是第三阶段，IMS 在这里直接 `new`（不走 `SystemServiceManager`）。行 1642 把 IMS 传给 WMS 构造，这是 WMS 后续能调 `InputManagerInternal` 的入口。行 1646-1647 注册的服务名来自 `Context.INPUT_SERVICE`，即字符串 `"input"`。

```java
// 行 1674-1681
t.traceBegin("StartInputManager");
inputManager.setWindowManagerCallbacks(wm.getInputManagerCallback()); // 1675：先回填
inputManager.start();                                                // 1676：再启动
t.traceEnd();
mDisplayManagerService.windowManagerAndInputReady();                 // 1681
```

**逐段讲解**：**顺序不可颠倒**——`start()` 一旦启动 reader，第一个按键就可能触发 `interceptKeyBeforeQueueing`（cpp 行 1216），该回调要问 WMS「是不是 Home/电源键」。行 1681 让 DMS 开始推送 viewport。

| 时刻 | 行号 | 动作 | 依赖方 |
|---|---|---|---|
| 构造 | 1626 | `new InputManagerService` | WMS、Binder 注册 |
| 注册 | 1646-1647 | `addService("input", ...)` | App 侧 `InputManager` |
| 启动 | 1675-1676 | 回填回调 + `start()` | reader/dispatcher 线程 |
| 就绪 | 3075 | `systemRunning()` | 盖板状态、NotificationManager |

### 2.2 Java IMS：Injector、构造与 NativeImpl

`frameworks/base/services/core/java/com/android/server/input/InputManagerService.java`

```java
// 行 152-154：Binder 服务端 + Watchdog 监控
public class InputManagerService extends IInputManager.Stub
        implements Watchdog.Monitor {
    static final String TAG = "InputManager";
// 行 406-408（Injector）
NativeInputManagerService getNativeService(InputManagerService service) {
    return new NativeInputManagerService.NativeImpl(service, mContext, mLooper.getQueue());
}
// 行 415-417：公开构造，Looper 固定为 DisplayThread
public InputManagerService(Context context) {
    this(new Injector(context, DisplayThread.get().getLooper()));
}
// 行 420-440（节选）
InputManagerService(Injector injector) {
    mStaticAssociations = loadStaticInputPortAssociations();          // 423
    mContext = injector.getContext();
    mHandler = new InputManagerHandler(injector.getLooper());          // 426
    mNative = injector.getNativeService(this);                        // 427：触发 native init
    ...
    injector.registerLocalService(new LocalService());                // 439
}
```

**逐段讲解**：类声明说明 IMS 是 Binder 服务端（`IInputManager.Stub`）且纳入 Watchdog（`start()` 里行 480 `addMonitor`）。公开构造把 Looper 固定为 `DisplayThread`，**IMS 的 Handler 跑在 DisplayThread，不是 system_server 主线程**。行 421-422 注释点明 `mStaticAssociations` 必须先于 native 初始化（Java 加载、native 读取）。行 427 让 Java IMS 构造完成时 native 对象树已建好；行 439 注册 `InputManagerInternal` 到 `LocalServices`，供 WMS/DMS 同进程直调。

`frameworks/base/services/core/java/com/android/server/input/NativeInputManagerService.java`

```java
// 行 194-210：JNI 方法宿主
class NativeImpl implements NativeInputManagerService {
    private final long mPtr;                                          // 197：native 对象句柄
    NativeImpl(InputManagerService service, Context context, MessageQueue messageQueue) {
        mPtr = init(service, context, messageQueue);                  // 200
    }
    private native long init(InputManagerService service, Context context,
            MessageQueue messageQueue);                              // 203-204
    @Override public native void start();                             // 207
    @Override public native void setDisplayViewports(DisplayViewport[] viewports); // 210
}
```

**逐段讲解**：`NativeInputManagerService` 是接口 + 内部类组合（接口方法在行 43、45），`NativeImpl` 承载所有 `native` 方法。`mPtr` 标了 `@SuppressWarnings("unused")`（行 196）——Java 只保管不解读，供 JNI 用 `GetLongField` 取回。

```mermaid
flowchart TD
    C["IMS 构造 行415"] --> I["Injector 行389"]
    I --> N["NativeImpl 构造 行199"]
    N --> P["native init 返回 mPtr 行1509"]
    C --> H["Handler 绑定 DisplayThread 行426"]
    C --> L["LocalServices 注册 Internal 行439"]
```

### 2.3 JNI 边界：nativeInit / nativeStart

`frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp`

```cpp
// 行 1498-1510：nativeInit
static jlong nativeInit(JNIEnv* env, jclass, jobject serviceObj, jobject contextObj,
        jobject messageQueueObj) {
    sp<MessageQueue> messageQueue = android_os_MessageQueue_getMessageQueue(env, messageQueueObj);
    if (messageQueue == nullptr) {
        jniThrowRuntimeException(env, "MessageQueue is not initialized.");
        return 0;                                                       // 1503
    }
    NativeInputManager* im = new NativeInputManager(contextObj, serviceObj,
            messageQueue->getLooper());                                 // 1506
    im->incStrong(0);                                                   // 1508
    return reinterpret_cast<jlong>(im);                                 // 1509：作为 mPtr
}
// 行 1512-1519：nativeStart
static void nativeStart(JNIEnv* env, jobject nativeImplObj) {
    NativeInputManager* im = getNativeInputManager(env, nativeImplObj); // 1513
    status_t result = im->getInputManager()->start();                  // 1515：转发
    if (result) jniThrowRuntimeException(env, "Input manager could not be started.");
}
```

**逐段讲解**：nativeInit 做三件事——从 Java `MessageQueue` 取 native `Looper`（行 1500）、构造 `NativeInputManager`（行 1506）、指针转 jlong 返回（行 1509）。`incStrong(0)`（行 1508）保活。`nativeStart` 只转发，真正线程启动在 `InputManager::start()`。

```java
// IMS.java 行 475-480：Java 侧 start
public void start() {
    Slog.i(TAG, "Starting input manager");
    mNative.start();                                                    // 477
    Watchdog.getInstance().addMonitor(this);                            // 480
    ...
}
```

**逐段讲解**：`mNative.start()`（行 477）经 `NativeImpl.start()`（native 声明在 `NativeInputManagerService.java` 行 207）进入 JNI。JNI 方法表在 cpp 行 2308-2316，`init`→`nativeInit`（行 2310）、`start`→`nativeStart`（行 2314）、`setDisplayViewports`→`nativeSetDisplayViewports`（行 2315）。

| Java 方法 | JNI 函数 | cpp 行号 | 作用 |
|---|---|---|---|
| `init` | `nativeInit` | 1498 | 构造 NativeInputManager，返回 mPtr |
| `start` | `nativeStart` | 1512 | 调 `InputManager::start()` |
| `setDisplayViewports` | `nativeSetDisplayViewports` | 1521 | 转发 viewport |
| `getKeyCodeState` | `nativeGetScanCodeState` | 1527 | 查询 reader 按键状态 |

### 2.4 NativeInputManager：两套 Policy 的汇聚点

`frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp`

```cpp
// 行 251-254：一个类实现三套接口
class NativeInputManager : public virtual RefBase,
    public virtual InputReaderPolicyInterface,               // 252
    public virtual InputDispatcherPolicyInterface,           // 253
    public virtual PointerControllerPolicyInterface {        // 254
// 行 406-427（节选构造）
NativeInputManager::NativeInputManager(jobject contextObj, jobject serviceObj,
        const sp<Looper>& looper) : mLooper(looper), mInteractive(true) {
    mServiceObj = env->NewGlobalRef(serviceObj);              // 411：持有 Java IMS
    ...
    InputManager* im = new InputManager(this, this);          // 424：两个 this = 两套 policy
    mInputManager = im;
    defaultServiceManager()->addService(String16("inputflinger"), im); // 426
}
```

**逐段讲解**：cpp 行 424 是 native 对象链的起点——两个 `this` 分别是 ReaderPolicy 与 DispatcherPolicy。行 411 保存 Java IMS 全局引用，所有策略回调经它回 Java。行 426 额外注册 `"inputflinger"` Binder 服务供 dumpsys/测试访问。

```cpp
// 行 1216-1251（节选）：策略回调往返
void NativeInputManager::interceptKeyBeforeQueueing(const KeyEvent* keyEvent,
        uint32_t& policyFlags) {
    bool interactive = mInteractive.load();
    if (interactive) policyFlags |= POLICY_FLAG_INTERACTIVE;  // 1225
    if ((policyFlags & POLICY_FLAG_TRUSTED)) {                // 1227
        jobject keyEventObj = android_view_KeyEvent_fromNative(env, keyEvent);
        jint wmActions = env->CallIntMethod(mServiceObj,
                gServiceClassInfo.interceptKeyBeforeQueueing, keyEventObj, policyFlags); // 1233-1235
        handleInterceptActions(wmActions, when, policyFlags); // 1246
    } else if (interactive) {
        policyFlags |= POLICY_FLAG_PASS_TO_USER;              // 1249
    }
}
// 行 1288-1297
void NativeInputManager::handleInterceptActions(jint wmActions, nsecs_t when,
        uint32_t& policyFlags) {
    if (wmActions & WM_ACTION_PASS_TO_USER)                   // WM_ACTION 定义于行239
        policyFlags |= POLICY_FLAG_PASS_TO_USER;              // 1291
}
```

**逐段讲解**：这是 Java→Native 边界最典型的例子。只有 trusted 事件（行 1227）才回调 Java/WMS；untrusted 注入事件在 interactive 时直接放行（行 1248-1250）。WMS 返回 `WM_ACTION_PASS_TO_USER` 后，行 1291 翻译成 `POLICY_FLAG_PASS_TO_USER`，该标志决定事件在 dispatcher 里被丢弃还是继续派发（04 篇展开）。

```mermaid
sequenceDiagram
    participant KD as InputDispatcher 线程
    participant NIM as NativeInputManager
    participant IMSJ as Java IMS
    participant WMS as WindowManagerService
    KD->>NIM: interceptKeyBeforeQueueing
    NIM->>NIM: 检查 POLICY_FLAG_TRUSTED 行1227
    NIM->>IMSJ: CallIntMethod 行1233
    IMSJ->>WMS: 查询按键策略
    WMS-->>IMSJ: wmActions
    IMSJ-->>NIM: wmActions
    NIM->>NIM: handleInterceptActions 行1246
    NIM-->>KD: policyFlags 含 PASS_TO_USER 行1291
```

### 2.5 Native InputManager：装配管线并启动线程

`frameworks/native/services/inputflinger/InputManager.cpp`

```cpp
// 行 60-67：从下游往上游装配
InputManager::InputManager(const sp<InputReaderPolicyInterface>& readerPolicy,
        const sp<InputDispatcherPolicyInterface>& dispatcherPolicy) {
    mDispatcher = createInputDispatcher(dispatcherPolicy);              // 63
    mClassifier = std::make_unique<InputClassifier>(*mDispatcher);     // 64
    mBlocker = std::make_unique<UnwantedInteractionBlocker>(*mClassifier); // 65
    mReader = createInputReader(readerPolicy, *mBlocker);             // 66
}
// 行 73-89：先 dispatcher 后 reader，失败回滚
status_t InputManager::start() {
    status_t result = mDispatcher->start();
    if (result) return result;                                          // 77
    result = mReader->start();                                          // 80
    if (result) { mDispatcher->stop(); return result; }                 // 84：回滚
    return OK;
}
```

**逐段讲解**：本基线管线比经典 AOSP 多两级——`UnwantedInteractionBlocker`（行 65，误触抑制）与 `InputClassifier`（行 64，手势分类）。装配顺序从下游往上游，因为 reader 的 listener 参数是 `*mBlocker`（行 66）。启动顺序相反：先 dispatcher（行 74）后 reader（行 80），失败回滚（行 84）；停止顺序也相反（行 94 先停 reader，行 100 后停 dispatcher）。

`frameworks/native/services/inputflinger/InputThread.cpp`

```cpp
// 行 42-46：通用线程封装
InputThread::InputThread(std::string name, std::function<void()> loop, std::function<void()> wake)
      : mName(name), mThreadWake(wake) {
    mThread = new InputThreadImpl(loop);                                // 44
    mThread->run(mName.c_str(), ANDROID_PRIORITY_URGENT_DISPLAY);       // 45
}
// InputReader.cpp 行 67-68
mThread = std::make_unique<InputThread>(
        "InputReader", [this]() { loopOnce(); }, [this]() { mEventHub->wake(); });
// InputDispatcher.cpp 行 616-617
mThread = std::make_unique<InputThread>(
        "InputDispatcher", [this]() { dispatchOnce(); }, [this]() { mLooper->wake(); });
```

**逐段讲解**：两条线程都用 `InputThread`（内部 `InputThreadImpl : public Thread`，行 24-38），差异只在线程名、循环体与唤醒函数；都以 `ANDROID_PRIORITY_URGENT_DISPLAY` 运行（行 45），属显示关键路径。**本基线没有 `InputReaderThread`/`InputDispatcherThread` 类实现**，只有 `InputManager.h` 行 42 一处残留前向声明。

| 线程 | 创建点 | 循环体 | 唤醒函数 |
|---|---|---|---|
| InputReader | `InputReader.cpp` 行 67-68 | `loopOnce()` | `mEventHub->wake()` |
| InputDispatcher | `InputDispatcher.cpp` 行 616-617 | `dispatchOnce()` | `mLooper->wake()` |

### 2.6 Display viewport 与 systemRunning 收尾

`frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java`

```java
// 行 2788-2802（MSG_UPDATE_VIEWPORT）
case MSG_UPDATE_VIEWPORT: {
    final boolean changed;
    synchronized (mSyncRoot) {
        changed = !mTempViewports.equals(mViewports);                   // 2791
        if (changed) {
            mTempViewports.clear();
            for (DisplayViewport d : mViewports) mTempViewports.add(d.makeCopy()); // 2795
        }
    }
    if (changed) mInputManagerInternal.setDisplayViewports(mTempViewports); // 2800
    break;
}
```

**逐段讲解**：DMS 在 `mSyncRoot` 锁内比较新旧（行 2791），有变化才深拷贝（行 2795）并推送（行 2800）。`mInputManagerInternal` 由 `LocalServices.getService(InputManagerInternal.class)` 获取（DMS 行 623），同进程直调。

`frameworks/base/services/core/java/com/android/server/input/InputManagerService.java`

```java
// 行 582-597
private void setDisplayViewportsInternal(List<DisplayViewport> viewports) {
    final DisplayViewport[] vArray = new DisplayViewport[viewports.size()];
    for (int i = viewports.size() - 1; i >= 0; --i) vArray[i] = viewports.get(i);
    mNative.setDisplayViewports(vArray);                               // 587：跨 JNI
    final int pointerDisplayId = mWindowManagerCallbacks.getPointerDisplayId(); // 591
    synchronized (mAdditionalDisplayInputPropertiesLock) {
        if (mOverriddenPointerDisplayId == Display.INVALID_DISPLAY)
            updatePointerDisplayIdLocked(pointerDisplayId);            // 594
    }
}
// 行 508-516（systemRunning 节选）
public void systemRunning() {
    mNotificationManager = (NotificationManager)mContext.getSystemService(
            Context.NOTIFICATION_SERVICE);                             // 512-513
    synchronized (mLidSwitchLock) {
        mSystemReady = true;                                            // 516
        int switchState = getSwitchState(-1, InputDevice.SOURCE_ANY, SW_LID);
        ... // 补发盖板初始状态
    }
}
```

**逐段讲解**：行 587 经 `NativeImpl.setDisplayViewports`（声明在 `NativeInputManagerService.java` 行 210）进入 JNI `nativeSetDisplayViewports`（cpp 行 1521-1525）。行 591-594 更新指针显示 ID，刻意放在 JNI 调用之后且不在内部锁里（注释 589-590：避免持锁回调 WMS 死锁）。`systemRunning()` 由 SystemServer 行 3075 调用，置 `mSystemReady`（行 516）并补发盖板状态——就绪前 `registerLidSwitchCallbackInternal`（行 454-467）刻意跳过初始回调，因为那时只能拿到 `KEY_STATE_UNKNOWN`。

```mermaid
flowchart LR
    D["DisplayManagerService 行2800"] -->|LocalServices| I["IMS 行582"]
    I -->|"mNative 行587"| J["JNI nativeSetDisplayViewports 行1521"]
    J --> N["NativeInputManager 行265"]
    N --> R["InputReader 坐标换算 03篇"]
```

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant IMSJ as Java IMS
    participant NIMS as NativeImpl
    participant JNI as NativeInputManager
    participant IM as Native InputManager
    participant WMS as WindowManagerService
    participant DMS as DisplayManagerService

    SS->>IMSJ: new InputManagerService 行1626
    IMSJ->>IMSJ: loadStaticInputPortAssociations 行423
    IMSJ->>NIMS: new NativeImpl 行427
    NIMS->>JNI: nativeInit 行1506
    JNI->>IM: new InputManager 行424
    JNI->>JNI: addService inputflinger 行426
    JNI-->>NIMS: mPtr 行1509
    SS->>WMS: WMS.main 传入 inputManager 行1642
    SS->>SS: addService input 行1646
    SS->>IMSJ: setWindowManagerCallbacks 行1675
    SS->>IMSJ: start 行1676
    IMSJ->>NIMS: native start 行477
    NIMS->>JNI: nativeStart 行1515
    JNI->>IM: start 行74
    IM->>IM: dispatcher 线程 行616
    IM->>IM: reader 线程 行67
    IMSJ->>IMSJ: Watchdog addMonitor 行480
    DMS->>IMSJ: setDisplayViewports 行2800
    IMSJ->>JNI: nativeSetDisplayViewports 行1521
    SS->>IMSJ: systemRunning 行3075
```

```mermaid
stateDiagram-v2
    [*] --> 构造: new InputManagerService 行1626
    构造 --> Native就绪: nativeInit 与 new InputManager 行1506 与 行424
    Native就绪 --> 服务注册: addService input 行1646
    服务注册 --> 线程启动: start 行1676
    线程启动 --> 运行中: dispatcher 与 reader 均启动
    运行中 --> 系统就绪: systemRunning 行3075
    系统就绪 --> [*]
    note right of 线程启动
        先 dispatcher 后 reader
        失败回滚 stop dispatcher 行84
    end note
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. IMS 是怎么启动的？完整链路是什么？
**常考厂商**：华为 / 小米 / 字节跳动 / OPPO
**考点**：Java Binder 服务与 Native 对象树的先后关系。

**答案**：
1. `startOtherServices`（`SystemServer.java` 行 1455）行 1626 `new InputManagerService(context)`，直接 new。
2. Java 构造（IMS.java 行 420-440）先加载静态端口关联（行 423），建 `InputManagerHandler`（行 426），`injector.getNativeService(this)`（行 427）。
3. `NativeImpl` 构造（`NativeInputManagerService.java` 行 199-201）调 native `init`；JNI `nativeInit`（cpp 行 1498-1510）new `NativeInputManager`，其构造（cpp 行 406-427）又 `new InputManager(this, this)`（行 424）。
4. SystemServer 行 1642 把 IMS 传给 WMS；行 1646-1647 注册 `"input"`。
5. 行 1675 回填回调、行 1676 `start()` → JNI `nativeStart`（cpp 行 1512）→ `InputManager::start()`（行 73）启两线程。
6. systemReady 回调里行 3075 `systemRunning()`（IMS.java 行 508）收尾。

**加分项 / 面试官追问**：追问「为什么 start 前先 setWindowManagerCallbacks？」→ native 线程一启动就可能读到按键并触发 `interceptKeyBeforeQueueing`（cpp 行 1216），该回调要问 WMS；没回填会 NPE。

### Q2. 为什么 native 层要实现两套 Policy 接口？
**常考厂商**：字节跳动 / 华为 / 小米
**考点**：Java/Native 分工与性能权衡。

**答案**：
1. `NativeInputManager` 同时继承 `InputReaderPolicyInterface` 与 `InputDispatcherPolicyInterface`（cpp 行 252-253）。
2. 高频路径留 native，避免 JNI 往返与 GC；低频策略回调 Java，复用 WMS/Settings。
3. 往返示例：`interceptKeyBeforeQueueing`（cpp 行 1216-1251）把 native 事件转 Java 对象（行 1230），`CallIntMethod`（行 1233-1235）问 WMS，再用 `handleInterceptActions`（行 1288-1297）翻译成 `POLICY_FLAG_PASS_TO_USER`。
4. 只有 trusted 事件回调 Java（行 1227），untrusted 在 interactive 时直接放行（行 1248-1250）。

**加分项 / 面试官追问**：追问「`mServiceObj` 哪来的？」→ JNI 构造时 `NewGlobalRef(serviceObj)`（cpp 行 411）持有 Java IMS 全局引用。

### Q3. `InputReaderThread` / `InputDispatcherThread` 在哪？
**常考厂商**：所有（版本辨别题）
**考点**：本基线是否已迁移到通用线程封装。

**答案**：
1. **本基线已不存在这两个类的实现**。全目录检索只有 `InputManager.h` 行 42 一句 `class InputDispatcherThread;` 残留声明。
2. 实际用通用 `InputThread`（`InputThread.cpp` 行 42-46），内部 `InputThreadImpl : public Thread`（行 24-38）以 `std::function<void()>` 承载循环体。
3. reader：`InputReader.cpp` 行 67-68 `make_unique<InputThread>("InputReader", [this]{ loopOnce(); }, ...)`。
4. dispatcher：`InputDispatcher.cpp` 行 616-617 用 `"InputDispatcher"` + `dispatchOnce()` + `mLooper->wake()`。
5. 两者都以 `ANDROID_PRIORITY_URGENT_DISPLAY` 运行（InputThread.cpp 行 45）。

**加分项 / 面试官追问**：追问「为什么改 lambda？」→ 线程骨架一致，用 `std::function` 注入循环体可消除重复（AOSP 10+ 重构）。

### Q4. 为什么先启 dispatcher 再启 reader？
**常考厂商**：小米 / OPPO / 车厂
**考点**：启动顺序与失败回滚。

**答案**：
1. `InputManager.cpp` 行 74 `mDispatcher->start()`，行 80 `mReader->start()`。
2. reader 一启动就读 `/dev/input` 产出事件；dispatcher 没起来会导致事件堆积。
3. reader 失败时行 84 `mDispatcher->stop()` 回滚，不留半启动状态。
4. 停止顺序相反：行 94 先停 reader，行 100 后停 dispatcher。

**加分项 / 面试官追问**：追问「inbound 队列在哪端？」→ dispatcher 端（InputDispatcher.cpp 行 1006-1008 `enqueueInboundEventLocked`）；reader 通过 `QueuedInputListener.flush()`（`InputListener.cpp` 行 380-385）批量推给下游。

### Q5. `mPtr` 是什么？为什么 Java 侧从不读它？
**常考厂商**：字节跳动 / 华为
**考点**：JNI 对象生命周期。

**答案**：
1. 声明在 `NativeInputManagerService.java` 行 197，类型 long，由 native `init` 返回（行 200、203-204）。
2. JNI `nativeInit`（cpp 行 1506-1509）new `NativeInputManager`，`incStrong(0)` 后转 jlong 返回。
3. `getNativeInputManager`（cpp 行 1493-1496）用 `GetLongField` + `reinterpret_cast` 还原。
4. Java 标 `@SuppressWarnings("unused", "FieldCanBeLocal")`（行 196）——纯 native 句柄，Java 只保管。
5. 字段 ID 在 JNI 注册时缓存（cpp 行 2419-2420）。

**加分项 / 面试官追问**：追问「mPtr 为 0 会怎样？」→ `nativeInit` 在 MessageQueue 为空时返回 0（cpp 行 1501-1504），后续还原空指针会崩，所以该路径抛异常终止。

### Q6. IMS 的 Handler 跑在哪条线程？
**常考厂商**：小米 / OPPO / 字节跳动
**考点**：线程模型细节。

**答案**：
1. 公开构造（IMS.java 行 415-417）传入 `DisplayThread.get().getLooper()`。
2. 测试构造里 `mHandler = new InputManagerHandler(injector.getLooper())`（行 426）。
3. 所以 IMS Handler 消息（如 `MSG_DELIVER_INPUT_DEVICES_CHANGED`，行 163）在 DisplayThread，**不是主线程，也不是 reader/dispatcher 线程**。
4. `setDisplayViewportsInternal`（行 582）刻意不在锁内调 WMS（注释 589-590），防止 DisplayThread 回调与 reader 线程互等。

**加分项 / 面试官追问**：追问「为什么不用主线程？」→ 设备热插拔、键盘布局切换涉及 native 查询（会阻塞），放主线程会拖慢 system_server。

### Q7. display viewport 怎么传到 native？
**常考厂商**：华为 / 车厂 / 大疆
**考点**：多显示器输入坐标的跨模块链路。

**答案**：
1. DMS `MSG_UPDATE_VIEWPORT`（行 2788）在 `mSyncRoot` 锁内比较（行 2791），变化时深拷贝（行 2795）并调 `setDisplayViewports`（行 2800）。
2. `mInputManagerInternal` 来自 `LocalServices.getService`（DMS 行 623），同进程直调。
3. IMS `setDisplayViewportsInternal`（行 582-597）转数组（行 583-586），`mNative.setDisplayViewports(vArray)`（行 587）。
4. JNI `nativeSetDisplayViewports`（cpp 行 1521-1525）转发到 `NativeInputManager::setDisplayViewports`（cpp 行 265 声明）。
5. 之后用 `getPointerDisplayId()` 更新指针显示 ID（行 591-594），放在锁外。

**加分项 / 面试官追问**：追问「为什么在 DMS 比较 changed？」→ viewport 更新频繁（旋转/多屏），源头比较可避免无谓 JNI 调用。

### Q8. IMS 注册了哪些 Binder 服务？
**常考厂商**：所有（基础必问）
**考点**：对外服务名字与位置。

**答案**：
1. **Java**：`SystemServer.java` 行 1646-1647 `addService(Context.INPUT_SERVICE, inputManager, ...)`，即 `"input"`；App 侧 `InputManager.getInstance()` 拿它。
2. **Native**：cpp 行 426 `addService(String16("inputflinger"), im)`，供 dumpsys/测试访问 native 状态。
3. **内部**：IMS 构造末尾 `registerLocalService(new LocalService())`（行 439），把 `InputManagerInternal` 注册到 `LocalServices`。
4. 分工：App 用 Binder `"input"`；系统服务用 LocalService；native 调试用 `"inputflinger"`。

**加分项 / 面试官追问**：追问「`service list` 能看到几个？」→ 能看到 `input` 与 `inputflinger`；LocalService 不走 Binder，不在列表里。

### Q9. 为什么要加 `InputClassifier` 和 `UnwantedInteractionBlocker`？
**常考厂商**：字节跳动 / 小米 / 车厂
**考点**：本基线管线与经典 AOSP 的差异。

**答案**：
1. `InputManager.cpp` 行 63-66 装配：dispatcher → classifier → blocker → reader。
2. `UnwantedInteractionBlocker`（行 65）做误触抑制（palm rejection）。
3. `InputClassifier`（行 64）做手势分类。
4. reader 的 listener 是 `*mBlocker`（行 66），事件流：reader → blocker → classifier → dispatcher。
5. 这两级是 Android 12+ 引入的，老博客「reader 直连 dispatcher」的图对本基线不成立。

**加分项 / 面试官追问**：追问「能关掉 blocker 吗？」→ 本基线无条件装配；定制误触策略应在该层而非 reader 层改。

### Q10. Watchdog 与 IMS 什么关系？
**常考厂商**：华为 / 小米
**考点**：健壮性边界。

**答案**：
1. IMS `implements Watchdog.Monitor`（IMS.java 行 153）。
2. `start()` 里 `Watchdog.getInstance().addMonitor(this)`（行 480）。
3. Watchdog 周期性调 `monitor()` 尝试获取 IMS 锁，超时判定死锁并重启 system_server。
4. native 侧另有存活检测：`InputReader.cpp` 行 107 `mReaderIsAliveCondition.notify_all()`、`InputDispatcher.cpp` 行 634 `mDispatcherIsAlive.notify_all()`；`InputManager::monitor()`（InputManager.cpp 行 125-130）逐个询问子模块。

**加分项 / 面试官追问**：追问「两种卡死怎么区分？」→ 前者是 system_server 主线程锁检测；后者是 native 输入线程存活报告，机制独立。

---

## 5. 新手阅读指引

### 阶段一：鸟瞰（30 分钟）

#### 第 1 步：SystemServer 的四个调用点
- **读什么**：`SystemServer.java` 行 1625-1627、1642-1647、1674-1677、3071-3080，只看这四段。
- **为什么读**：建立「IMS 被 SystemServer 直接 new，不是服务管理器拉起」的坐标系。
- **答案要点**：构造在 1626；注册 `"input"` 在 1646-1647；`start()` 前先回填（1675）；`systemRunning()` 在 3075。
- **自测问题**：跳过 1675 直接 start 会怎样？（答：策略回调拿不到 WMS 回调对象。）

#### 第 2 步：认准三个同名对象
- **读什么**：本文 1.4 架构图 + Q1。
- **为什么读**：`InputManagerService`（Java）、`InputManager`（native）、`NativeInputManager`（JNI）名字接近但职责不同。
- **答案要点**：Java 是 Binder 门面；JNI 是策略适配器；native 是管线装配者。
- **自测问题**：`new InputManager(this, this)` 在哪？（答：cpp 行 424，两个 this 是两套 policy。）

### 阶段二：跟着 Java 构造走（1 小时）

#### 第 3 步：IMS 构造函数与 NativeImpl
- **读什么**：`InputManagerService.java` 行 389-440 + `NativeInputManagerService.java` 行 194-210。
- **为什么读**：这一小段同时确定 Handler 线程、native 创建时机、LocalService 注册时机。
- **答案要点**：DisplayThread Looper（行 416）；`mStaticAssociations` 先加载（行 423）；`mNative` 触发 init（行 427）；`mPtr` 由 Java 保管（行 197）。
- **自测问题**：JNI 如何还原 Java 对象？（答：`GetLongField` 取 mPtr，cpp 行 1493-1496。）

### 阶段三：跟着 Native 走（1 小时）

#### 第 4 步：JNI 构造与管线装配
- **读什么**：cpp 行 406-427、1498-1519；`InputManager.cpp` 行 60-107；`InputThread.cpp` 行 42-46。
- **为什么读**：理解 native 对象链、管线装配与线程模型。
- **答案要点**：`NewGlobalRef`（cpp 行 411）；`new InputManager(this, this)`（行 424）；装配顺序 dispatcher→reader（InputManager.cpp 行 63-66）；启动先 dispatcher 后 reader（行 74/80）；无 `InputReaderThread` 类。
- **自测问题**：停止顺序和启动一样吗？（答：相反，行 94/100。）

### 阶段四：动手验证（30 分钟）

```bash
# 确认 "input" 与 "inputflinger" 两个 Binder 服务
adb shell service list | grep -iE "input|inputflinger"
# 输入系统全量 dump：设备、策略、队列、ANR 历史
adb shell dumpsys input > input.txt
# 只看 Input Manager State 段（对应 NativeInputManager::dump，cpp 行435）
adb shell dumpsys input | sed -n '/Input Manager State/,/^$/p'
# 看 IMS 启动日志（TAG = InputManager，IMS.java 行154）
adb logcat -d -s InputManager
# 看两条 native 线程（线程名来自 InputReader.cpp 行67 与 InputDispatcher.cpp 行616）
adb shell ps -T -A | grep -iE "InputReader|InputDispatcher"
# 看当前 viewport 信息
adb shell dumpsys display | grep -i "viewport"
```

**观察重点**：`ps -T` 里的 `InputReader` 与 `InputDispatcher` 就是 2.5 节 `InputThread` 传入的线程名（InputReader.cpp 行 67、InputDispatcher.cpp 行 616）。

---

## 6. 边界说明

### 深入分析（强耦合的 Native 环节）
- **JNI 对象生命周期**：`NativeInputManager` 用 `NewGlobalRef(serviceObj)`（cpp 行 411）持有 Java IMS，Java 用 `mPtr`（NativeInputManagerService.java 行 197）持有 native 指针；本文只描述调用点，不展开引用计数细节。
- **Java 策略回调**：WMS 经 `WindowManagerCallbacks`（IMS.java 行 442-448）提供拦截决策；JNI 在 cpp 行 1233-1235 调回 Java。WMS 内部如何判定 Home 键属窗口管理策略，详见 05 篇。
- **Native 线程**：`InputThread` 基于 `libutils::Thread`（InputThread.cpp 行 24-38），循环体分别在 03/04 篇展开。

### 简要说明（弱相关）
- **Binder 驱动**：`addService("input", ...)` 与 `addService("inputflinger", ...)` 依赖 Binder，驱动内部 handle 映射不在本文范围。
- **Settings/系统属性**：指针速度等来自 SettingsProvider，IMS 在 `start()` 注册观察者（行 482-504），只列调用点。
- **EventHub/reader/dispatcher 内部**：分别属 02/03/04 篇。

---

## 7. 模块关系图与关联模块业务

### 7.1 模块关系图

```mermaid
graph TD
    SELF["本模块 IMS 启动与体系结构"]
    SS["SystemServer 引导器"]
    WMS["WindowManagerService"]
    DMS["DisplayManagerService"]
    NIM["NativeInputManager JNI"]
    IM["Native InputManager"]
    WD["Watchdog 看门狗"]
    SM["ServiceManager"]
    SS -->|"构造并 start"| SELF
    SELF -->|"setWindowManagerCallbacks 行1675"| WMS
    WMS -->|"按键策略回调"| SELF
    DMS -->|"推送 viewport 行2800"| SELF
    SELF -->|"mPtr 与 native 方法"| NIM
    NIM -->|"new InputManager 行424"| IM
    SELF -->|"addMonitor 行480"| WD
    SELF -->|"注册 input 行1646"| SM
    NIM -->|"注册 inputflinger 行426"| SM
```

### 7.2 关联模块清单

| 关联模块 | 与本模块的交互点 | 关键类/文件(相对 AOSP 根) | 处理的主要业务 |
|---|---|---|---|
| SystemServer | `startOtherServices` 构造 IMS、注册服务、调 start 与 systemRunning | `frameworks/base/services/java/com/android/server/SystemServer.java` | 服务引导编排、启动顺序 |
| WindowManagerService | 作为参数传入；回填 `WindowManagerCallbacks`；查询按键策略 | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 焦点窗口、按键拦截决策 |
| DisplayManagerService | 经 `InputManagerInternal.setDisplayViewports` 推送 viewport | `frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java` | 显示器配置、坐标变换参数 |
| NativeInputManager（JNI） | 实现两套 Policy，通过 `mPtr` 与 Java IMS 互操作 | `frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp` | Java↔native 策略桥 |
| Native InputManager | 装配管线并启停线程 | `frameworks/native/services/inputflinger/InputManager.cpp` | 管线装配、线程启停 |
| Watchdog | IMS 实现 `Monitor`，`start()` 中注册 | `frameworks/base/services/core/java/com/android/server/Watchdog.java` | 死锁监控、软重启 |

### 7.3 逐模块业务说明

**1. SystemServer —— 编排者。** IMS 的四个关键时刻全由它触发：构造（行 1626）、注册（行 1646-1647）、start（行 1676）、systemRunning（行 3075）。**业务边界**：启动顺序归 SystemServer；IMS 只装配子系统、发布服务、启线程。

**2. WindowManagerService —— 策略提供者兼构造参数。** WMS 在 `WindowManagerService.main`（SystemServer.java 行 1642）收到 IMS 实例，行 1675 回灌回调。运行期 `NativeInputManager::interceptKeyBeforeQueueing`（cpp 行 1216）经 JNI 问 WMS。**业务边界**：窗口焦点、按键策略归 WMS；IMS 只转发请求并接收 `wmActions`（cpp 行 1233-1235）。

**3. DisplayManagerService —— 坐标参数来源。** DMS 比较 viewport（行 2791）后经 `InputManagerInternal`（行 2800）推给 IMS，再经 JNI 落 native。**业务边界**：显示器物理属性归 DMS；IMS 只接收结果供 reader 换算（03 篇）。

**4. NativeInputManager（JNI）—— 双向适配器。** 向上用 `mServiceObj`（cpp 行 411）调 Java；向下实现两套 Policy（cpp 行 252-253），把 native 事件转成 Java 对象（行 1230）。**业务边界**：协议翻译归 JNI；策略判定归 Java/WMS；事件处理归 native reader/dispatcher。

**5. Native InputManager —— 管线装配者。** `InputManager.cpp` 行 60-67 装配四级管线，行 73-89 管启停。**业务边界**：只连接组件并启停，不读设备（EventHub）、不做坐标映射（InputMapper）、不做窗口查找（InputDispatcher）。`monitor()`（行 125-130）是 Watchdog 外的另一层健康检查。

---

## 8. 教学专家补充（核心要点）

### 8.1 易错点
1. **「IMS 在 native 进程」——错。** IMS 是 `system_server` 里的 Java Binder 服务；native 对象在同一进程，只是额外注册了 `"inputflinger"`（cpp 行 426）。
2. **「start 由 SystemServiceManager 调用」——不准确。** 本基线由 SystemServer 行 1676 直接调，没有 Lifecycle/onStart。
3. **「reader 直连 dispatcher」——本基线不成立。** 中间还有 blocker/classifier（InputManager.cpp 行 64-65）。
4. **「有 `InputReaderThread` 类」——已迁移。** 实际是 `InputThread` + lambda（InputReader.cpp 行 67-68）。
5. **`systemRunning` 与 `start` 是两种就绪**：线程在 `start()`（行 1676）就运行，`mSystemReady` 到 `systemRunning()`（行 516）才置位。

### 8.2 调试命令
```bash
adb shell service list | grep -iE "input|inputflinger"
adb shell dumpsys input
adb logcat -d -s InputManager
adb shell ps -T -A | grep -iE "InputReader|InputDispatcher"
```

### 8.3 版本差异（本基线现状）
- 管线多两级 blocker/classifier（InputManager.cpp 行 64-65），老图「reader → dispatcher」需修正。
- `InputReaderThread`/`InputDispatcherThread` 无实现，仅 `InputManager.h` 行 42 残留前向声明。

### 8.4 面试陷阱
- 问「IMS 怎么启动」只答「SystemServer 启动的」会露怯——必须补 1626/1675/1676 与 `nativeInit`/`nativeStart`。

### 8.5 与其它专题衔接
- EventHub 与设备节点：`ims/02_eventhub`；reader 加工：`ims/03_input_reader`；dispatcher 队列：`ims/04_input_dispatcher`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把原理再讲一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | system_server 启动系统服务、Binder 服务注册、Java 调 native 的基本概念 | 不看本文能说出「Java 层通过 JNI 调到 native 对象」 | 答不出先补 `SystemServer.java` 行 1626 附近与 JNI 基础 |
| 最近发展区（借力可学会） | 构造/注册/启动三个时刻、`InputManagerService` 与 `InputManager` 两个同名对象、`nativeInit`/`nativeStart`、`NativeInputManager` 两套 Policy、管线装配与线程启停、viewport 推送 | 借助 2.1-2.6 的代码锚点，能复述「new IMS → 注册 input → 回填 WMS 回调 → start → 启两线程」 | 先看 2.1/2.3/2.5 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | reader/dispatcher 内部加工与分发（02/03/04 篇）、WMS 按键策略细节、Binder 驱动、Watchdog 内部实现 | 知道它们属于后续专题或系统底层即可 | 读第 6 章边界说明；后续看 `ims/02_eventhub`、`ims/03_input_reader`、`ims/04_input_dispatcher` |

**先行组织者（读前 30 秒）**：把输入系统想成一家物流公司——Java IMS 是前台，只接单、问策略；`NativeInputManager` 是翻译兼主管；native `InputManager` 是仓库，装好「reader→blocker→classifier→dispatcher」流水线并雇两名工人（两条 `InputThread`）。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. `SystemServer.java` 行 1626 / 1646-1647 / 1675 / 1676：构造、注册 `"input"`、回填回调、启动。
2. `com_android_server_input_InputManagerService.cpp` 行 424 与 1509：`new InputManager(this, this)` 与 `mPtr` 返回。
3. `InputManager.cpp` 行 63-66 与 74 / 80：装配四级管线，先启 dispatcher 后启 reader。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 JNI、Binder、Policy 这些词，把「输入系统开机时怎么被搭起来」讲明白。

**我的 30 秒人话版**：
> 系统开机时，主程序（SystemServer）先亲手造了一个「输入前台」（InputManagerService），把它登记成对外窗口，再把「要不要放行电源键」这类规则问它的人（WMS）介绍给它；介绍完才让它开工。前台自己不动手：它让翻译把一张「仓库地址」（mPtr）带回来，仓库就是 native 的 InputManager；仓库里提前装好四道工序（dispatcher、classifier、blocker、reader）并雇好两个工人，按先派件、后收件的顺序开工。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么是直接 new，不是服务管理器拉起 | `SystemServer.java` 行 1626；无 `SystemServiceManager` 调用 | IMS 在 `startOtherServices` 里被直接 new（2.1 节） |
| 为什么 start 前要回填 WMS 回调 | 行 1675 先 `setWindowManagerCallbacks`，行 1676 再 `start()`；cpp 行 1216 `interceptKeyBeforeQueueing` | reader 一启动就可能读按键并回调策略，没回填会拿到空回调 |
| 前台和仓库是不是一个东西 | `NativeInputManagerService.java` 行 197 的 `mPtr`、cpp 行 1509 返回、cpp 行 1493-1496 `GetLongField` 还原 | 两个对象靠 `mPtr` 关联：Java 只保管，native 负责解释（Q5） |
| reader 是不是直接交给 dispatcher | `InputManager.cpp` 行 64-65 装配了 classifier 与 blocker | 本基线是四道工序，老图「reader→dispatcher」不成立 |

**本轮过关标准**：合上文档，能用「前台 + 翻译 + 仓库 + 两个工人」讲清启动顺序，并说出「为什么先启 dispatcher 再启 reader」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么 native 层要实现 Reader 与 Dispatcher 两套 Policy 接口，而不是全走 Java？
   - **答**：高频路径留在 native 避免 JNI 往返与 GC；低频策略（Home 键、键盘布局）回调 Java 复用 WMS/Settings，`NativeInputManager` 用同一个对象实现两套接口。
   - **源码证据**：cpp 行 251-254（两套接口），cpp 行 424 `new InputManager(this, this)`（两个 this 即两套 Policy）。
2. **追问**：为什么 `InputManager::start()` 要先启 dispatcher 再启 reader？失败了怎么办？
   - **答**：reader 一启动就会从设备产出事件，dispatcher 必须先就绪；reader 启动失败时回滚停掉 dispatcher；停止顺序相反。
   - **源码证据**：`InputManager.cpp` 行 74 / 80 启动顺序，行 84 `mDispatcher->stop()` 回滚，行 94 / 100 停止顺序（Q4）。
3. **追问**：Java 侧 `mPtr` 为什么从不读它？JNI 怎么还原对象？
   - **答**：`mPtr` 只是 native 指针句柄，Java 只保管；native 构造后 `incStrong` 保活，JNI 用 `GetLongField` 再 `reinterpret_cast` 还原。
   - **源码证据**：`NativeInputManagerService.java` 行 197 / 200；cpp 行 1508-1509 与 1493-1496（Q5）。
4. **追问**：触摸坐标依赖屏幕尺寸与旋转，viewport 怎么到 native？
   - **答**：DMS 在锁内比较新旧，变化才深拷贝，经 `InputManagerInternal` 直调 IMS，再经 JNI 落到 native。
   - **源码证据**：`DisplayManagerService.java` 行 2791 / 2795 / 2800；`InputManagerService.java` 行 582-587；cpp 行 1521。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「本基线还有 `InputReaderThread` / `InputDispatcherThread` 类」→ 错。实际是通用 `InputThread`（`InputThread.cpp` 行 42-46），只有 `InputManager.h` 行 42 残留前向声明（Q3）。
- **反例 2**：「IMS 的 Handler 跑在 system_server 主线程」→ 错。公开构造传入 `DisplayThread` 的 Looper（`InputManagerService.java` 行 415-417，行 426），AIDL 回调与设备变化消息都在 DisplayThread（Q6）。
- **反例 3**：「IMS 只注册了 `"input"` 一个服务」→ 不完整。native 还注册 `"inputflinger"`（cpp 行 426），`LocalServices` 里还有 `InputManagerInternal`（IMS.java 行 439，Q8）。
- **反例 4**：「`start()` 完成后输入系统就绪了」→ 不准确。线程在行 1676 已运行，`mSystemReady` 要等 `systemRunning()`（行 3075 → IMS.java 行 516）才置位。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 只答「SystemServer 启动的」，说不出行 1626 / 1675 / 1676 三个时刻 → 回看 2.1。
2. 把 `InputManagerService` 与 `InputManager` 混为一谈，说不出 `mPtr` 与 `NativeInputManager` 的分工 → 回看 1.4、2.2-2.4、Q1、Q5。
3. 不知道本基线管线多出 blocker/classifier，仍按「reader 直连 dispatcher」讲 → 回看 2.5、Q9、8.1 节。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把同一「Java 门面 + JNI 适配 + native 管线」框架迁移到 viewport 等其他跨层链路。

**三句话压缩版**：
1. **是什么**：`InputManagerService` 是 system_server 里的 Java Binder 门面；native `InputManager` 负责装配 reader/blocker/classifier/dispatcher 管线并启停两条线程。
2. **怎么走**：`SystemServer.java` 行 1626 new → 行 1646-1647 注册 `"input"` → 行 1675 回填 WMS 回调 → 行 1676 `start()` → JNI `nativeInit`（cpp 行 1498/1506）建 `NativeInputManager` 与 `InputManager` → `InputManager.cpp` 行 74/80 先启 dispatcher 再启 reader。
3. **为什么/边界**：Java 管策略、native 管高频路径；启动顺序与失败回滚保证不留半启动状态；reader/dispatcher 内部加工与分发在 02/03/04 篇，Watchdog 细节见 Q10。

**口述版板书（不看源码，在纸上按顺序画）**：
- 左上写 `SystemServer`，按顺序标四个点：`1626` new、`1646` 注册 `input`、`1675` 回填、`1676` start → 右边画 `Java IMS`（标 DisplayThread Handler、`mPtr` 197）→ 向下箭头到 `NativeInputManager`（标两套 Policy、cpp 行 252-253）→ 再向下到 `InputManager`（标 `dispatcher→classifier→blocker→reader`，行 63-66）→ 底部画两条 `InputThread`：`InputDispatcher`（行 616-617）与 `InputReader`（行 67-68），并标启动顺序 74→80、回滚 84。

**迁移题（换场景仍用同一框架）**：
- 问题：DMS 推送 viewport 到 reader，横跨了哪些层？用本专题的「Java 服务 → LocalServices/JNI → native」框架复述。
- 参考思路：同——仍是 Java 服务发起的跨层调用；不同——不走 Binder `"input"`，而是 `LocalServices` 拿到 `InputManagerInternal`（DMS 行 623）同进程直调，IMS 行 582-587 转数组后跨 JNI，`NativeInputManager` 行 265 落到 native 再进 reader 坐标换算。
- **参考思路的正确性提示**：viewport 在 native 侧的具体消费属 03 篇，本文只核实 DMS 行 2791/2795/2800、IMS 行 587 与 cpp 行 1521 的调用点。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，按顺序写出构造、注册、回填、启动、就绪五个时刻的调用点与行号。
2. 解释 `mPtr` 从哪来、谁保活、JNI 如何还原，并说明 `NativeInputManager` 为什么实现两套 Policy。
3. 画出 native 四级管线与两条线程，说明启动/停止顺序及回滚点。

**回到原文补课路径**：
- 启动链路：回看 2.1、2.2、2.3 与 Q1。
- JNI 与 native 装配：回看 2.4-2.5、Q5、Q9。
- 线程与就绪：回看 2.5、2.6、Q6、Q10；全链路衔接见 `ims/02_eventhub`、`ims/03_input_reader`、`ims/04_input_dispatcher`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
