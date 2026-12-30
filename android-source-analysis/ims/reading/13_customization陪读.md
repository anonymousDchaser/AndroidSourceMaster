# InputManagerService 深度定制 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/13_customization/InputManagerService深度定制实战.md`](../13_customization/InputManagerService深度定制实战.md)（十个职责面、Top10 案例、风险清单都在专题里；本文按「**先读 hook 点表格 → 再读一个完整案例 → 再对照 demo 代码 → 最后写自己的补丁**」四步带你落地）
> **前置知识**：读过本系列 [`01_launch陪读.md`](01_launch陪读.md)~[`10_latency_perf陪读.md`](10_latency_perf陪读.md) 中至少 01/03/04；知道事件流 `InputReader → UnwantedInteractionBlocker → InputClassifier → InputDispatcher`；会看 `dumpsys input`；不要求写过 Native 代码。
> **预计时长**：3-3.5 小时（Step 1 约 50 分钟，Step 2 约 45 分钟，Step 3 约 40 分钟，Step 4 约 60 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`，Android 13 / TP1A，含 MTK 定制）。行号均由 `ssh aosp-host "grep -n / sed -n"` 实测；与专题不一致处见「卡点清单」。

**一句话先记住**：IMS 定制不是重写输入系统，而是在既有决策链上「**改判定条件、插入过滤阶段、调整时序、替换回调**」；选点的唯一标准是「在哪一段改代价最小、边界最清楚」，并且**必须带属性开关可回退**。

**Demo 库路径速查**（全部相对本文所在目录）：

| 案例 | Demo 文件 |
|---|---|
| 全局输入事件监控 | [`../demos/01_global_monitor/全局输入事件监控Demo.md`](../demos/01_global_monitor/全局输入事件监控Demo.md) |
| 按键重映射 | [`../demos/02_key_remap/按键重映射Demo.md`](../demos/02_key_remap/按键重映射Demo.md) |
| 触摸过滤 / 防误触 | [`../demos/03_touch_filter/触摸过滤Demo.md`](../demos/03_touch_filter/触摸过滤Demo.md) |
| 输入焦点策略 | [`../demos/04_focus_policy/输入焦点策略Demo.md`](../demos/04_focus_policy/输入焦点策略Demo.md) |
| 输入 ANR 定制 | [`../demos/05_input_anr/输入ANR定制Demo.md`](../demos/05_input_anr/输入ANR定制Demo.md) |
| 事件注入通道 | [`../demos/06_injection/事件注入Demo.md`](../demos/06_injection/事件注入Demo.md) |
| 手套模式 | [`../demos/07_glove_mode/手套模式Demo.md`](../demos/07_glove_mode/手套模式Demo.md) |
| 输入延迟优化 | [`../demos/08_latency/输入延迟优化Demo.md`](../demos/08_latency/输入延迟优化Demo.md) |
| 外接设备热插拔 | [`../demos/09_hotplug/外接设备策略Demo.md`](../demos/09_hotplug/外接设备策略Demo.md) |
| 车载输入安全 | [`../demos/10_security/车载输入安全Demo.md`](../demos/10_security/车载输入安全Demo.md) |

**全景时序图**：
```mermaid
sequenceDiagram
    participant EventHub as EventHub
    participant InputReader as InputReader
    participant Blocker as UnwantedInteractionBlocker
    participant Classifier as InputClassifier
    participant Dispatcher as InputDispatcher
    participant Policy as PhoneWindowManager
    participant Focus as InputMonitor
    participant Switch as 属性开关
    EventHub ->> InputReader: 1533 getEvents 采集面 hook 设备白名单
    InputReader ->> Blocker: InputManager.cpp 63-66 装配时 listener 指向 blocker
    Blocker ->> Blocker: 342 notifyMotionLocked 加工面 防误触与手套
    Blocker ->> Classifier: 过滤后送入 classifier
    Classifier ->> Dispatcher: 分类完成后交给 dispatcher
    Dispatcher ->> Dispatcher: 1006 enqueueInboundEventLocked 分发面入队
    Policy ->> Dispatcher: JNI 1216 与 4270 interceptKeyBeforeQueueing 策略面 超 50ms 告警
    alt 注入通道
        Policy ->> Dispatcher: 4215 injectInputEvent 绕过 reader 与 blocker 直接 4379 入队
    end
    Focus ->> Dispatcher: 358 到 458 requestFocus 到 6267 setFocusedWindow 同步输入焦点
    Dispatcher ->> Dispatcher: 5849 onAnrLocked 与 18023 isAnrDeferrable 是 ANR 面
    Dispatcher ->> Dispatcher: 572 与 1060 PerfBoost 与 941 isStaleEvent 是时页面
    alt 定制补丁开启 persist.sys.demo.xxx
        Switch ->> Blocker: 属性为真才进入定制判定分支
    end
    Note over InputReader: InputReaderThread 与 InputDispatcherThread 已无实现 改用 InputThread 加 lambda InputReader.cpp 67-68 与 InputDispatcher.cpp 616-617
    Note over Blocker: 分发关键路径 hook 不能做同步 I/O 超过 50ms 会告警
```
**看图要点**：事件流是 `InputReader` → `UnwantedInteractionBlocker` → `InputClassifier` → `InputDispatcher`，定制按十个面选最小 hook；所有补丁必须带默认关的属性开关。

---

## Stage 1（第一步）：先读 hook 点表格——把需求落到事件流的某一段

**打开**（先看装配与线程，再按面跳读）：
- 管线装配：`源码根目录\frameworks\native\services\inputflinger\InputManager.cpp` 行 **56-89**；
- 输入线程：`源码根目录\frameworks\native\services\inputflinger\reader\InputReader.cpp` 行 **63-70**；`.../dispatcher/InputDispatcher.cpp` 行 **612-619**；
- 采集面：`源码根目录\frameworks\native\services\inputflinger\reader\EventHub.cpp` 行 **1533-1586**、**1760**、**1932**、**2400**；
- 加工面：`源码根目录\frameworks\native\services\inputflinger\UnwantedInteractionBlocker.cpp` 行 **328-354**；
- 策略面：`源码根目录\frameworks\base\services\core\jni\com_android_server_input_InputManagerService.cpp` 行 **1216-1246**；`.../server/input/InputManagerService.java` 行 **2986-3004**；
- 分发面：`.../dispatcher/InputDispatcher.cpp` 行 **1006**、**4215-4239**、**5924-5945**；
- 焦点面：`源码根目录\frameworks\base\services\core\java\com\android\server\wm\InputMonitor.java` 行 **324-329**、**358-379**、**458-464**；`WindowManagerService.java` 行 **6144**；
- ANR 面：`.../dispatcher/InputDispatcher.cpp` 行 **5849-5894**；`.../wm/AnrController.java` 行 **63-78**；
- 通道面：`源码根目录\frameworks\base\core\jni\android_view_InputChannel.cpp` 行 **143-170**；
- 时页面：`.../dispatcher/InputDispatcher.cpp` 行 **572-584**、**941-949**、**1060-1075**。

**先看什么（带着问题）**：
1. 本基线的事件流到底是几段？`InputReader` 后面紧接谁？
2. 两条输入线程用什么类创建？旧资料里的 `InputReaderThread` 还在吗？
3. 防误触、按键拦截、焦点强控、ANR 延后分别落在哪一段？
4. 哪些 hook 在分发关键路径上，超过 50ms 会告警？
5. 注入通道为什么也算「分发面」而不是「采集面」？

**答案要点（读完核对）**：
1. `InputManager.cpp` 行 58 注释写明：`InputReader -> UnwantedInteractionBlocker -> InputClassifier -> InputDispatcher`；行 63-66 依次创建 dispatcher、classifier、blocker、reader，reader 的 listener 指向 blocker。
2. 都是通用 `InputThread` + lambda：`InputReader.cpp` 行 67-68、`InputDispatcher.cpp` 行 616-617。`InputReaderThread` / `InputDispatcherThread` 在本基线已无实现，只在 `InputManager.h` 留前向声明；沿用旧方案会编不过。
3. 防误触在 `UnwantedInteractionBlocker::notifyMotion`（行 328）/ `notifyMotionLocked`（行 342）；按键拦截在 JNI `interceptKeyBeforeQueueing`（行 1216）与 `PhoneWindowManager`（行 3659）；焦点在 `InputMonitor.setInputFocusLw`（行 358）→ `InputDispatcher::setFocusedWindow`（行 6267）；ANR 延后在 `AMS.inputDispatchingTimedOut` 的 `isAnrDeferrable`（行 18023-18024）。
4. 分发关键路径上的有：`filterInputEvent`（`InputManagerService.java` 行 2986）、`interceptKeyBeforeQueueing` / `interceptMotionBeforeQueueing`（JNI 行 1216-1246，dispatcher 行 4270/4309），阈值都是 `SLOW_INTERCEPTION_THRESHOLD = 50ms`（`InputDispatcher.cpp` 行 101）。这些位置不能做同步 I/O。
5. 注入是绕过设备驱动、直接把事件塞进 dispatcher 的 inbound 队列（行 4215 → 4379），不经过 reader/blocker，所以归「分发面」。

| 面 | 首选 hook（已核实） | 适合改什么 |
|---|---|---|
| 采集 | `EventHub::getEvents` 1533 / `openDeviceLocked` 1932 | 设备白名单、epoll 超时 |
| 加工 | `UnwantedInteractionBlocker::notifyMotionLocked` 342；`TouchInputMapper` 418 / 737 / 1236 | 防误触、手套、压力阈值 |
| 策略 | JNI `interceptKeyBeforeQueueing` 1216；`PhoneWindowManager` 3659 | 全局按键过滤、重映射 |
| 分发 | `InputDispatcher::injectInputEvent` 4215；`enqueueInboundEventLocked` 1006 | 注入通道、入队策略 |
| 焦点 | `InputMonitor.setInputFocusLw` 358；`requestFocus` 458 | 默认焦点、强制焦点 |
| ANR | `InputDispatcher::onAnrLocked` 5849；`AnrController` 63 | 信息增强、延后分支 |
| 通道 | `android_view_InputChannel.cpp` 143-170 | 通道创建与调试 |
| 时延 | PerfBoost 572-584 / 1060-1075；`isStaleEvent` 941 | 触摸 boost、积压裁剪 |

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant IMgr as InputManager.cpp
    participant EH as EventHub
    participant UIB as UnwantedInteractionBlocker.cpp
    participant JNI as com_android_server_input_InputManagerService.cpp
    participant Disp as InputDispatcher.cpp
    participant Focus as InputMonitor
    participant AMS as ActivityManagerService
    IMgr ->> IMgr: 58 注释写明 InputReader 到 blocker 到 classifier 到 dispatcher
    IMgr ->> Disp: 63-66 依次创建 dispatcher classifier blocker reader
    IMgr ->> UIB: reader 的 listener 指向 blocker
    EH ->> EH: 采集面 hook getEvents 1533 与 openDeviceLocked 1932
    UIB ->> UIB: 加工面 hook notifyMotion 328 与 notifyMotionLocked 342
    JNI ->> JNI: 1216-1246 interceptKeyBeforeQueueing 与 interceptMotionBeforeQueueing
    Disp ->> Disp: 4270 与 4309 调策略拦截 超 SLOW_INTERCEPTION_THRESHOLD 50ms 告警 101
    Disp ->> Disp: 4215 injectInputEvent 归分发面 4379 直接进 inbound 队列
    Focus ->> Disp: 358 setInputFocusLw 到 6267 setFocusedWindow
    AMS ->> AMS: 18023-18024 isAnrDeferrable 是 ANR 面的延后分支
    Note over Disp: InputReaderThread 与 InputDispatcherThread 已无实现 改用 InputThread 加 lambda 见 616-617 与 InputReader.cpp 67-68
```
**看图要点**：装配顺序决定定制落点——采集、加工、策略、分发、焦点、ANR、时延各面对应不同 hook，分发关键路径的 hook 有 50ms 告警阈值。

**自测问题**：
- 防误触应该改 reader 还是 blocker？（答：blocker，行 342-354。）
- 为什么 `filterInputEvent` 不能同步落盘？（答：在分发关键路径，会直接卡输入。）

---

## Stage 2（第二步）：再读一个完整案例——按键重映射的「两层」实现

选它的原因：它同时覆盖「配置文件级」和「系统回调级」两种定制范式，且链路短、验证直观。对应专题案例 2。

**打开**：
- 映射主入口：`源码根目录\frameworks\native\services\inputflinger\reader\EventHub.cpp` 行 **985-1014**；
- `.kl` 查表：`源码根目录\frameworks\native\libs\input\KeyLayoutMap.cpp` 行 **160-180**；
- `.kcm` 查表与替换：`源码根目录\frameworks\native\libs\input\KeyCharacterMap.cpp` 行 **405-434**、**436-476**；
- 系统层回调：`.../jni/com_android_server_input_InputManagerService.cpp` 行 **1216-1246**；`InputManagerService.java` 行 **3003-3004**；`PhoneWindowManager.java` 行 **3659**；
- 生效入口：`InputManagerService.java` 行 **568-572**（`reloadKeyboardLayouts`）。

**先看什么（带着问题）**：
1. `EventHub::mapKey` 的查找顺序是什么？先查 `.kcm` 还是 `.kl`？
2. `.kl` 命中后写出哪两个字段？查不到返回什么？
3. `tryRemapKey` 在什么之后执行？它改的是 keyCode 还是字符？
4. 如果不想改配置文件，系统层还能在哪一层重写按键？
5. 改完 `.kl` 后为什么要 `reloadKeyboardLayouts`？

**答案要点（读完核对）**：
1. `EventHub.cpp` 行 985 起 `mapKey`：先尝试 `KeyCharacterMap::mapKey`（对应 `KeyCharacterMap.cpp` 行 405），未命中再查 `keyLayoutMap->mapKey`（`EventHub.cpp` 行 1003）。即 KCM 优先、KL 兜底。
2. `KeyLayoutMap::mapKey`（行 160-180）：命中写 `*outKeyCode = key->keyCode`（行 172）与 `*outFlags = key->flags`（行 173）；查不到置 `AKEYCODE_UNKNOWN`（行 167）并返回 `NAME_NOT_FOUND`。
3. `EventHub.cpp` 行 1010 调 `kcm->tryRemapKey(...)`，位置在 KL/KCM 主映射之后，属于「按 metaState 的二次重映射」；它改的是最终 keyCode（`KeyCharacterMap.cpp` 行 436-476，`replacementKeyCode` 在 444-445），不是字符。
4. 可以。系统层有两条：入队前 JNI `NativeInputManager::interceptKeyBeforeQueueing`（行 1216-1246）→ Java `InputManagerService.interceptKeyBeforeQueueing`（行 3003-3004）→ `PhoneWindowManager.interceptKeyBeforeQueueing`（行 3659）；分发前还有 `InputDispatcher::doInterceptKeyBeforeDispatchingCommand`（行 5924-5945），返回值可 SKIP / CONTINUE / TRY_AGAIN_LATER。
5. `.kl` 在设备打开/配置时解析并缓存；覆盖文件后必须让 reader 重新加载，入口就是 `InputManagerService.reloadKeyboardLayouts`（行 568-572），最终调 native（行 572）。

**一条完整链**（建议在纸上画）：
```
物理键 scanCode
  → EventHub::mapKey（985）
  → KeyCharacterMap::mapKey（405）或 KeyLayoutMap::mapKey（160）
  → KeyCharacterMap::tryRemapKey（436）
  → 得到 keyCode
  → （可选）interceptKeyBeforeQueueing（JNI 1216 → PWM 3659）改写
  → InputDispatcher 找焦点窗口（findFocusedWindowTargetsLocked 1915）
  → 应用收到 KeyEvent
```

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant EventHub as EventHub.cpp
    participant KCM as KeyCharacterMap.cpp
    participant KLM as KeyLayoutMap.cpp
    participant JNI as NativeInputManager
    participant IMS as InputManagerService
    participant PWM as PhoneWindowManager
    participant Disp as InputDispatcher
    EventHub ->> EventHub: 985 mapKey 进入
    EventHub ->> KCM: 先试 KeyCharacterMap.mapKey 405 对应 KCM 优先
    alt KCM 命中
        KCM -->> EventHub: 返回映射结果
    else 未命中
        EventHub ->> KLM: 1003 再查 keyLayoutMap.mapKey 160 兜底
        KLM ->> EventHub: 172-173 写 outKeyCode 与 outFlags 查不到置 AKEYCODE_UNKNOWN 167
    end
    EventHub ->> KCM: 1010 tryRemapKey 436 按 metaState 二次重映射 keyCode
    EventHub ->> JNI: 可选策略层 interceptKeyBeforeQueueing 1216-1246
    JNI ->> IMS: 3003-3004 转调 Java 层
    IMS ->> PWM: 3659 interceptKeyBeforeQueueing 决定是否放行或改写
    PWM ->> Disp: 放行后由 findFocusedWindowTargetsLocked 1915 找焦点窗口
    Disp ->> Disp: 5924-5945 doInterceptKeyBeforeDispatchingCommand 返回 SKIP 或 CONTINUE 或 TRY_AGAIN_LATER
    Note over IMS: 改完 .kl 调 reloadKeyboardLayouts 568-572 让 reader 重新加载
```
**看图要点**：映射层先查 `.kcm` 再 `.kl` 兜底，之后 `tryRemapKey` 只改 keyCode；策略层在 `interceptKeyBeforeQueueing` 按系统状态决定放行或改写。

**自测问题**：
- `.kl` 和 `.kcm` 谁决定「字符」？（答：`.kcm`；`.kl` 只到 keyCode。）
- `tryRemapKey` 与 `interceptKeyBeforeQueueing` 的区别是什么？（答：前者在映射阶段按 metaState 替换 keyCode，后者在策略阶段按系统状态决定是否放行/改写。）

---

## Stage 3（第三步）：再对照 demo 代码——看真实补丁长什么样

**打开**：
- 主 Demo：[`../demos/02_key_remap/按键重映射Demo.md`](../demos/02_key_remap/按键重映射Demo.md)（A 版 `.kl`、B 版属性覆盖）；
- 对照 Demo：[`../demos/03_touch_filter/触摸过滤Demo.md`](../demos/03_touch_filter/触摸过滤Demo.md)、[`../demos/05_input_anr/输入ANR定制Demo.md`](../demos/05_input_anr/输入ANR定制Demo.md)、[`../demos/08_latency/输入延迟优化Demo.md`](../demos/08_latency/输入延迟优化Demo.md)。

**先看什么（带着问题）**：
1. Demo 02 的 A 版和 B 版分别改哪里？为什么 A 版优先推荐？
2. B 版把覆盖插在 `EventHub::mapKey` 的哪个位置？为什么不是更早？
3. 属性开关的命名规则是什么？默认值是什么？
4. Demo 03 的过滤为什么必须成对处理 DOWN / UP？
5. Demo 05 为什么不直接改死超时值，而是复用 `isAnrDeferrable`？

**答案要点（读完核对）**：
1. A 版只放 `.kl` 文件，零代码、可整包回退；B 版在 `EventHub::mapKey`（Demo 标注 985-1003）末尾用 `persist.sys.ims.demo.key_remap.*` 属性覆盖。A 版优先因为不改代码、风险最低。
2. Demo 02 把 B 版插在 `tryRemapKey` 之后（约行 1014 之后），作为「最终裁决」，优先级高于 KL/KCM。放更早会被后续映射覆盖。
3. 统一用 `persist.sys.demo.xxx` / `persist.sys.ims.demo.xxx`，默认 `0`/关闭；开启才走定制分支，保证线上可一键回退。
4. 触摸过滤若只丢 DOWN 不丢 UP，会留下「卡住的指针」；所以过滤逻辑必须按指针 id 成对处理，并在 `notifyMotionLocked`（`UnwantedInteractionBlocker.cpp` 行 342）统一裁决。
5. 改死超时会掩盖真死锁、影响所有进程；`isAnrDeferrable`（`AMS.java` 行 18023-18024）是厂商已有的扩展点，只对白名单场景延后，边界清楚。

| 你要验证的点 | 源码/命令 |
|---|---|
| 属性是否生效 | `adb shell getprop persist.sys.demo.key_remap.enable` |
| 最终 keyCode | `adb shell getevent -il` + `adb logcat -s InputReader:*` |
| 分发是否到达 | `adb shell dumpsys input` 看 focused window / waitQueue |
| 过滤计数 | Demo 里扩展的 dump 字段（按各 Demo 文档） |

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 开发者
    participant Demo02 as Demo02 按键重映射
    participant EventHub as EventHub
    participant Demo03 as Demo03 触摸过滤
    participant UIB as UnwantedInteractionBlocker
    participant Demo05 as Demo05 输入 ANR
    participant AMS as ActivityManagerService
    Dev ->> Demo02: 优先选 A 版 .kl 配置文件 零代码可整包回退
    Demo02 ->> EventHub: B 版插在 mapKey 985-1003 末尾 tryRemapKey 之后 约 1014
    Note over EventHub: 放更早会被后续映射覆盖 放 tryRemapKey 之后作为最终裁决
    Dev ->> Demo03: 对照触摸过滤 demo
    Demo03 ->> UIB: notifyMotionLocked 342 按 pointer id 成对处理 DOWN 与 UP
    Note over UIB: 只丢 DOWN 不丢 UP 会留下卡住的指针
    Dev ->> Demo05: 对照输入 ANR demo
    Demo05 ->> AMS: 复用 18023-18024 isAnrDeferrable 不直接改死超时
    Note over Dev: 开关统一 persist.sys.demo.xxx 默认 0 开启才走定制分支
    Dev ->> Dev: 验证 getprop 看开关 getevent -il 看 keyCode dumpsys input 看 focused window 与 waitQueue
    Dev ->> EventHub: 回退 A 版时恢复备份 .kl 并 reloadKeyboardLayouts
```
**看图要点**：Demo 02 的 A 版改 `.kl` 零代码、B 版插在 `tryRemapKey` 之后作最终裁决；Demo 03 必须成对处理 DOWN 与 UP；Demo 05 复用 `isAnrDeferrable` 而不改死超时。

**自测问题**：
- 为什么 B 版要放在 `tryRemapKey` 之后？（答：否则会被 KCM 的二次重映射覆盖。）
- A 版如何回退？（答：恢复备份的 `.kl` 并 `reloadKeyboardLayouts`。）

---

## Stage 4（第四步）：最后写自己的补丁——模板、开关、回归

**打开**（以「触摸过滤」为例，换需求时按 Stage 1 表格换文件）：
- `源码根目录\frameworks\native\services\inputflinger\UnwantedInteractionBlocker.cpp` 行 **328-354**；
- `源码根目录\frameworks\native\services\inputflinger\reader\mapper\TouchInputMapper.cpp` 行 **418-470**、**737-747**、**1236**；
- 参考 Demo：[`../demos/03_touch_filter/触摸过滤Demo.md`](../demos/03_touch_filter/触摸过滤Demo.md)、[`../demos/07_glove_mode/手套模式Demo.md`](../demos/07_glove_mode/手套模式Demo.md)。

**写补丁的六步法**：
1. **定位面**：需求属于采集/加工/策略/分发/焦点/ANR/通道/时页/热插拔/安全哪一面（Stage 1 表）。触摸过滤 = 加工面。
2. **选最小 hook**：优先改 `UnwantedInteractionBlocker::notifyMotionLocked`（行 342），不要改 App 层，也不要塞进 reader 的 mapper。
3. **判定条件**：在 `notifyMotionLocked` 里按 `args->source`、坐标、接触面积、`deviceId` 过滤；手套模式再配合 `TouchInputMapper` 的 `mPressureScale`（行 737-747）与 `touch.pressure.scale`（行 1236）。
4. **属性开关**：`property_get_bool("persist.sys.demo.touch_filter.enable", false)`，默认关；需要参数时再加 `persist.sys.demo.touch_filter.edge` 等。
5. **成对与边界**：DOWN/UP/CANCEL 按 pointer id 成对处理；多指与手写笔并发要回归；过滤后要保证剩余指针序列合法。
6. **可观测与回归**：扩展 `dump`（`UnwantedInteractionBlocker.cpp` 行 426 附近）输出过滤计数；用 `dumpsys input`、`getevent`、`logcat -s InputDispatcher InputReader` 对照；横竖屏、锁屏、输入法、多设备四类场景必测。

**补丁模板（diff 风格，示意，落地前先按本基线方法名核对）**：

```cpp
// UnwantedInteractionBlocker.cpp，插在 notifyMotionLocked 行 342 的过滤链里
// 行 342：void UnwantedInteractionBlocker::notifyMotionLocked(const NotifyMotionArgs* args)
+ if (property_get_bool("persist.sys.demo.touch_filter.enable", false)
+         && isFromTouchscreen(args->source)
+         && shouldDropByEdge(args)) {          // 自建判定：边缘/面积/压力
+     mFilteredCount++;                          // 供 dump 观测
+     return;                                    // 丢弃本次 motion
+ }
```

> 说明：上面只给插入位置与判定骨架，`shouldDropByEdge` 需你按硬件坐标标定实现，不是 AOSP 现有 API；不要照抄常量阈值。手套模式本基线**没有**现成 `glove` 开关（专题已 Grep 确认），必须自建属性 + `.idc` 压力标定。

**验证命令（本基线真实可用）**：
```bash
adb shell getprop persist.sys.demo.touch_filter.enable
adb shell setprop persist.sys.demo.touch_filter.enable true
adb shell dumpsys input
adb shell getevent -il
adb logcat -s InputDispatcher:* InputReader:* InputManagerService:*
```

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 开发者
    participant Map as 需求分面
    participant UIB as UnwantedInteractionBlocker.cpp
    participant Touch as TouchInputMapper.cpp
    participant Prop as 属性开关
    participant Dump as dumpsys input
    participant Log as getevent 与 logcat
    Dev ->> Map: 第一步定位面 触摸过滤属于加工面 对照 Stage 1 表
    Map ->> UIB: 第二步选最小 hook notifyMotionLocked 342
    UIB ->> UIB: 第三步按 args 的 source 与坐标面积 deviceId 过滤
    UIB ->> UIB: 第四步插 property_get_bool persist.sys.demo.touch_filter.enable 默认 false
    alt 开关为 true 且满足应过滤条件
        UIB ->> UIB: 第五步 mFilteredCount 加一 并 return 丢弃本次 motion
    else 不满足
        UIB ->> UIB: 正常向下转发
    end
    Note over Touch: 手套模式配合 mPressureScale 737-747 与 touch.pressure.scale 1236 本基线无现成 glove 开关
    UIB ->> UIB: DOWN UP CANCEL 按 pointer id 成对处理 保证剩余指针序列合法
    Dev ->> Dump: 第六步扩展 dump 426 附近输出过滤计数
    Dev ->> Prop: setprop persist.sys.demo.touch_filter.enable true
    Prop -->> UIB: 属性生效后进入定制判定分支
    Dev ->> Log: 用 dumpsys input getevent -il logcat 对照回归
    Note over Dev: 横竖屏 锁屏 输入法 多设备 四类场景必测
```
**看图要点**：六步法落到触摸过滤就是「定位加工面 → 选 `notifyMotionLocked` → 判定条件 → 默认关属性开关 → 指针状态成对处理 → dump 计数加四类场景回归」。

**自测问题**：
- 为什么开关必须默认关？（答：输入是最高频路径，误判会导致全局点不动，线上要能回退。）
- 只改 `filterInputEvent` 能不能实现「按坐标过滤触摸」？（答：能拿到事件，但它在分发关键路径且不掌握指针成对状态，不如 blocker 合适。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **旧线程类已不存在**：`InputReaderThread` / `InputDispatcherThread` 在本基线无实现，只有 `InputManager.h` 前向声明；用通用 `InputThread` + lambda（`InputReader.cpp` 67-68、`InputDispatcher.cpp` 616-617）。
2. **reader 与 dispatcher 之间还有两段**：`UnwantedInteractionBlocker` 与 `InputClassifier`（`InputManager.cpp` 64-65）；防误触改 blocker（342），不要硬塞 reader。
3. **只改视觉焦点会「看得见点不动」**：视觉焦点在 `WMS.updateFocusedWindowLocked`（6144），输入焦点在 `InputMonitor.setInputFocusLw`（358）→ `requestFocus`（458）→ `InputDispatcher::setFocusedWindow`（6267），必须同步。
4. **JNI 文件名不是旧资料那个**：InputChannel 的 JNI 是 `frameworks/base/core/jni/android_view_InputChannel.cpp`（143-170），不是 `com_android_server_input_InputChannel.cpp`。
5. **`KeyCharacterMap.java` 在 `android/view/`**（行 385/494），不在 `android/hardware/input/`。
6. **超时常量名**：本基线是 `UNMULTIPLIED_DEFAULT_DISPATCHING_TIMEOUT_MILLIS`（`IInputConstants.aidl` 行 26，值 5000），不是 `INPUT_DISPATCHING_TIMEOUT_MILLIS`；有效值还要乘 `HwTimeoutMultiplier()`（`InputDispatcher.cpp` 86-88）。
7. **注入不是「免检通道」**：`injectInputEventToTarget` 必须过 `INJECT_EVENTS`（`InputManagerService.java` 870）；注入事件带 `POLICY_FLAG_TRUSTED`（`InputDispatcher.cpp` 4228），权限一旦放开就是全局伪造入口。
8. **ANR 不要直接改死超时**：优先复用 `isAnrDeferrable`（`AMS.java` 18023-18024），并保留 `waitQueue` 复查（`InputDispatcher.cpp` 5855）。
9. **手套模式无现成开关**：本基线没有 `glove` 实现，需自建属性 + `.idc` 压力标定（`TouchInputMapper.cpp` 1236）。
10. **所有定制必须带开关**：`persist.sys.demo.xxx` 默认关；没有回退方案的补丁不要合入。

---

## 通关标准

- 能拿到任意一个 IMS 需求，30 秒内说出它属于哪个面、首选 hook 文件与行号、风险点。
- 能完整讲出按键重映射的两层链（`.kl`/`.kcm` 映射层 + `interceptKeyBeforeQueueing` 策略层），并指出 `tryRemapKey` 的位置与作用。
- 能对照至少一个 Demo（02/03/05/08）说出它的插入点、属性开关、验证命令与回退方式。
- 能按「六步法」写出一个带开关、可观测、可回退的最小补丁，并列出四类必测场景。
- 能回答全部自测问题，尤其是「为什么防误触改 blocker」「为什么只改视觉焦点会点不动」。

---

## 回到专题

读完回到 [`InputManagerService深度定制实战.md`](../13_customization/InputManagerService深度定制实战.md)：

- 第 1 章 1.4「定制切入点地图」——对照 Stage 1 的表格，建立「需求 → 面 → hook」的映射。
- 第 2 章 2.0「hook 点总表」与 2.1-2.9——逐段对照本文 Stage 1 的实测行号；2.3 触摸过滤、2.4 按键重映射与 Stage 2/4 直接对应。
- 第 3 章「执行流程」——用两张图复核「怎么改」与「改在哪」。
- 第 4 章 Top10——先读案例 2/3/5/8，再按需读其余；每个案例末尾都有 Demo 跳转。
- 第 6 章「边界说明」——确认哪些环节不要碰（分发锁内回调、JNI 高频开销、内核驱动）。
- 第 8 章 8.2「定制十大坑」与 8.4「面试/汇报加分思路」——把本文 Stage 4 的六步法与之对齐。
- 配套 Demo：从 [`../demos/README.md`](../demos/README.md) 进入，按案例编号逐个对照。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
