# 事件注入与按键映射 · 源码陪读

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`ims/09_injection_keymap/事件注入与按键映射.md`](../09_injection_keymap/事件注入与按键映射.md)（同步模式语义、鉴权设计、映射原理都在专题里；本文只负责「从 Java API 一路走到 Native 注入点，每一步打开哪个文件、看哪几行、怎么自测」）
> **前置知识**：知道 `InputManager` 是 App 能拿到的输入门面；知道 Binder 代理与服务端的分工；了解 JNI 的基本调用形态；读过 [`04_input_dispatcher陪读.md`](04_input_dispatcher陪读.md) 更佳（知道 `enqueueInboundEventLocked`）。
> **预计时长**：2.5-3 小时（Stage 1-2 各 25 分钟，Stage 3 约 20 分钟，Stage 4 约 40 分钟，Stage 5 约 35 分钟，Stage 6 约 35 分钟）。
> **源码基线**：`源码根目录`（Git Bash 下 `/path/to/aosp`）。行号均来自 `ssh aosp-host "grep -n / sed -n"` 实测；与专题不一致处见「卡点清单」。

**一句话先记住**：注入链路是「**Java 校验参数 → Binder 到 IMS 鉴权 → JNI 转对象 → `InputDispatcher::injectInputEvent` 构造 Entry、打 `INJECTED|TRUSTED`、过拦截、入队 → 按同步模式等待 `InjectionState`**」；按键映射是另一条链「`.kl` scanCode→keyCode，`.kcm` keyCode+metaState→字符」。

**关键行号速查表**：

| 落点 | 文件（相对 AOSP 源码根目录） | 核实行号 |
|---|---|---|
| 三种模式常量 | `frameworks/base/core/java/android/hardware/input/InputManager.java` | 225 / 235 / 244 |
| Java 注入入口 | 同上 | 1140（三参）/ 1179（两参） |
| 注入超时 30s | `.../server/input/InputManagerService.java` | 322 |
| 服务端鉴权入口 | 同上 | 869-870 |
| native 调用 | 同上 | 890-892 |
| 结果分派 / 回退 | 同上 | 896-925（909 / 913 / 920） |
| JNI 入口 | `.../services/core/jni/com_android_server_input_InputManagerService.cpp` | 1696 / 1701 |
| JNI 分派 | 同上 | 1714（Key）/ 1727（Motion）/ 2333（注册） |
| Native 注入入口 | `.../dispatcher/InputDispatcher.cpp` | 4215 / 4226 / 4228 / 4236 / 4238 |
| Key 分支 | 同上 | 4243-4278（4246 / 4252 / 4256 / 4270） |
| Motion 分支 | 同上 | 4289-4318（4302 / 4309 / 4317） |
| 入队 + 等待 | 同上 | 4369-4445（4379 / 4394 / 4412 / 4417） |
| 同步/结果枚举 | `.../android/os/InputEventInjectionSync.aidl`、`InputEventInjectionResult.aidl` | Sync 27/32/35；Result 27/30/33/36/39 |
| `.kl` 映射 | `frameworks/native/libs/input/KeyLayoutMap.cpp` | 160 / 167 / 172 |
| `.kcm` 映射 | `frameworks/native/libs/input/KeyCharacterMap.cpp` | 281 / 305 |
| Java 映射 | `frameworks/base/core/java/android/view/KeyCharacterMap.java` | 351 / 355 / 385 / 494 |
| 按键常量 | `frameworks/base/core/java/android/view/KeyEvent.java` | 92 / 105 / 107 / 165 |

---

## Stage 1：Java API——三种同步模式与客户端快速失败

**打开**：`源码根目录\frameworks\base\core\java\android\hardware\input\InputManager.java` 行 **220-245**、**1139-1181**。

**先看什么（带着问题）**：
1. 三个 `INJECT_INPUT_EVENT_MODE_*` 分别对应 AIDL 的哪个值？语义差别是什么？
2. 三参 `injectInputEvent` 在客户端做了哪两项校验？
3. 两参重载的 `targetUid` 默认是什么？表示什么？
4. `WAIT_FOR_RESULT` 的注释说它等到「能判断注入是否被允许」，这等于应用处理完吗？

**答案要点（读完核对）**：
1. 行 225 `ASYNC = InputEventInjectionSync.NONE`；行 235-236 `WAIT_FOR_RESULT`；行 244-245 `WAIT_FOR_FINISH`。对应 AIDL 值 0/1/2（`InputEventInjectionSync.aidl` 行 27/32/35）。
2. 行 1142 空事件抛 `IllegalArgumentException`；行 1147 非法 `mode` 抛异常。两者都在客户端就拒绝，避免无谓 Binder 调用。
3. 行 1179-1181 转调三参重载，uid 传 `Process.INVALID_UID`，表示注入到所有窗口。
4. 不等。注释（行 228-232）明确只等到「dispatcher 能根据当前焦点判断注入是否被允许」，要等应用 `finishInputEvent` 必须用 `WAIT_FOR_FINISHED`。

**自测问题**：
- 哪个模式会等 `pendingForegroundDispatches` 归零？（答：`WAIT_FOR_FINISHED`，Stage 5 验证。）
- 客户端校验能否替代服务端鉴权？（答：不能，Binder 调用方可以绕过客户端。）

---

## Stage 2：Binder 服务端——鉴权、30 秒超时与 TARGET_MISMATCH 回退

**打开**：`源码根目录\frameworks\base\services\core\java\com\android\server\input\InputManagerService.java` 行 **318-326**、**860-925**。

**先看什么（带着问题）**：
1. 服务端为什么还要再查一次 `INJECT_EVENTS`？`checkCallingPermission` 的第三个参数是什么？
2. `INJECTION_TIMEOUT_MILLIS` 是多少？它乘 `HW_TIMEOUT_MULTIPLIER` 吗？
3. `clearCallingIdentity` 在这里的作用是什么？
4. `TARGET_MISMATCH` 为什么可以「回退成注入所有窗口」？递归会不会无限？
5. 传入 native 的 `policyFlags` 是什么？

**答案要点（读完核对）**：
1. 行 870-871 `checkCallingPermission(INJECT_EVENTS, "injectInputEvent()", true /*checkInstrumentationSource*/)`。Binder 边界必须自己校验，不能信任客户端；第三个参数把 instrumentation 来源也算进去。
2. 行 322 `INJECTION_TIMEOUT_MILLIS = 30 * 1000`，是固定 30 秒，**不乘**倍率（与输入 ANR 的 5 秒×倍率不同）。
3. 行 886 `clearCallingIdentity()` 让后续 JNI 调用以 system_server 身份执行，行 894 `restoreCallingIdentity` 再恢复，避免调用方身份影响 native 侧。
4. 行 899-913：带 uid 注入若返回 `TARGET_MISMATCH`，且有 `INJECT_EVENTS` 权限，就递归调 `injectInputEventToTarget(event, mode, Process.INVALID_UID)`（行 913），变成「注入所有窗口」。回退后 `injectIntoUid=false`，再次 mismatch 会走异常分支，不会无限递归。
5. 行 890-892 调 `mNative.injectInputEvent`，并传 `WindowManagerPolicy.FLAG_DISABLE_KEY_REPEAT`，禁止注入按键触发系统按键重复。

**自测问题**：
- 注入超时后服务端返回什么？（答：`TIMED_OUT` 分支打日志并返回 false，行 920。）
- 为什么说「有 INJECT_EVENTS 就能注入任意 uid」？（答：服务端不校验 targetUid 与 callingUid 是否匹配，注释在行 876-877。）

---

## Stage 3：JNI 桥——把 Java 对象变成 Native 事件

**打开**：`源码根目录\frameworks\base\services\core\jni\com_android_server_input_InputManagerService.cpp` 行 **1696-1737**、**2333**。

**先看什么（带着问题）**：
1. `injectIntoUid` 这个布尔在 JNI 变成了什么类型？为什么不用 `-1` 表示无效？
2. `KeyEvent` 和 `MotionEvent` 的转换方式有什么不同？
3. 两条分支最终都调到哪个函数？
4. JNI 注册表里这个方法的签名是什么？

**答案要点（读完核对）**：
1. 行 1701 转成 `std::optional<int32_t>`：有值表示注入指定 uid，`nullopt` 表示所有窗口。用 optional 是为了让 Native 明确区分「未指定」与「uid 恰为 -1」。
2. `KeyEvent` 用 `android_view_KeyEvent_toNative`（行 1707）完整拷贝内容；`MotionEvent` 用 `android_view_MotionEvent_getNativePtr`（行 1720）直接取 native peer 指针。
3. 行 1714 与行 1727 都调 `getDispatcher().injectInputEvent(...)`，只是对象类型不同。
4. 行 2333：`{"injectInputEvent", "(Landroid/view/InputEvent;ZIIII)I", (void*)nativeInjectInputEvent}`。

**自测问题**：
- 为什么 MotionEvent 不需要拷贝？（答：它本身持有 native 指针。）
- 传错事件类型会怎样？（答：行 1734 抛运行时异常并返回 FAILED。）

---

## Stage 4：Native 执行体——打标记、过拦截、构造 Entry

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **4215-4318**。

**先看什么（带着问题）**：
1. 入口第一件事算的 `endTime` 是什么？后面哪些等待都靠它？
2. 为什么注入事件要打 `POLICY_FLAG_INJECTED | POLICY_FLAG_TRUSTED`？
3. 注入事件的 `deviceId` 默认是什么？什么情况下保留原 id？
4. Key 分支做了哪些额外处理？无障碍注入加什么标志？
5. 拦截回调在什么条件下调用？超过多少毫秒告警？

**答案要点（读完核对）**：
1. 行 4226 `endTime = now() + timeout`，是整次注入的统一 deadline；Stage 5 的两段等待都用 `endTime - now()` 算剩余时间。
2. 行 4228 `policyFlags |= POLICY_FLAG_INJECTED | POLICY_FLAG_TRUSTED`。不加 `TRUSTED` 会被当成不可信触摸拦截。
3. 行 4236 `resolvedDeviceId = VIRTUAL_KEYBOARD_ID`；行 4237-4238 若带 `POLICY_FLAG_FILTERED`（经过 InputFilter）则用 `event->getDeviceId()` 保留原设备。
4. Key 分支：行 4246 `validateKeyEvent`；行 4256 `accelerateMetaShortcuts` 加速元数据快捷键；行 4252 无障碍注入加 `AKEY_EVENT_FLAG_IS_ACCESSIBILITY_EVENT`；行 4270 调 `interceptKeyBeforeQueueing`。
5. 行 4269 左右先判断 `!(policyFlags & POLICY_FLAG_FILTERED)`，未过滤才调拦截；用 `android::base::Timer` 计时，超过 `SLOW_INTERCEPTION_THRESHOLD = 50ms`（行 101）告警（行 4271）。Motion 分支对应行 4309 / 4310。

**自测问题**：
- 注入的按键为什么不会触发系统自动重复？（答：`FLAG_DISABLE_KEY_REPEAT`，见 Stage 2。）
- Motion 事件没有 displayId 时补成什么？（答：行 4295-4297 补 `ADISPLAY_ID_DEFAULT`。）

---

## Stage 5：入队与三种同步模式——谁在等、等什么、何时超时

**打开**：`源码根目录\frameworks\native\services\inputflinger\dispatcher\InputDispatcher.cpp` 行 **4369-4445**；`源码根目录\frameworks\native\services\inputflinger\dispatcher\InjectionState.cpp` 行 **21-40**。

**先看什么（带着问题）**：
1. `InjectionState` 挂在哪个 entry 上？初始 `refCount`、`injectionResult`、`pendingForegroundDispatches` 各是多少？
2. `NONE` 模式为什么能立即返回 `SUCCEEDED`？
3. `WAIT_FOR_RESULT` 的循环退出条件是什么？超时怎么算？
4. `WAIT_FOR_FINISHED` 比上一档多等什么？
5. `release()` 为什么用引用计数？

**答案要点（读完核对）**：
1. 行 4375 挂在 `injectedEntries.back()` 上（最后一个 entry）。`InjectionState.cpp` 构造里 `refCount=1`、`injectionResult=PENDING`、`injectionIsAsync=false`、`pendingForegroundDispatches=0`；行 4371 在 `NONE` 时把 `injectionIsAsync` 置 true。
2. 行 4393-4394：`NONE` 直接 `injectionResult = SUCCEEDED`，不进入等待。
3. 行 4396-4412：循环读 `injectionState->injectionResult`，非 `PENDING` 就 break；否则 `remainingTimeout = endTime - now()`，`<= 0` 就置 `TIMED_OUT`（行 4408），否则 `mInjectionResultAvailable.wait_for(...)`（行 4412）。
4. 行 4417-4433：在已 `SUCCEEDED` 且模式为 `WAIT_FOR_FINISHED` 时，再等 `pendingForegroundDispatches == 0`，同样受 `endTime` 约束。
5. 状态对象可能被多个 entry 共享（一个 MotionEvent 的多个历史样本），派发过程也持有引用（行 4374）；引用计数保证异步模式下不会提前销毁，行 4437 `release()` 归零才 delete。

**自测问题**：
- 30 秒超时后事件还在队列里吗？（答：在；`release()` 只释放状态对象，事件按正常流程走完。）
- `WAIT_FOR_RESULT` 与 `WAIT_FOR_FINISHED` 的返回值分别代表什么？（答：前者是派发决策，后者是应用已处理完。）

> **演算**：`now = 1,000ms`、`timeout = 30,000ms` → `endTime = 31,000ms`（行 4226）。若 `t=5,000ms` 就拿到 `SUCCEEDED` 且模式为 `WAIT_FOR_FINISHED`，继续等 `pendingForegroundDispatches` 归零或到 31,000ms；若到 31,000ms 仍 `PENDING`，`remaining=0` → 返回 `TIMED_OUT`（AIDL 值 3）。

---

## Stage 6：按键映射——`.kl` 管到 keyCode，`.kcm` 管到字符

**打开**：
- `源码根目录\frameworks\native\libs\input\KeyLayoutMap.cpp` 行 **160-180**；
- `源码根目录\frameworks\native\libs\input\KeyCharacterMap.cpp` 行 **273-312**；
- `源码根目录\frameworks\base\core\java\android\view\KeyCharacterMap.java` 行 **351-362**、**385-390**、**494-496**；
- `源码根目录\frameworks\base\core\java\android\view\KeyEvent.java` 行 **92 / 105 / 107 / 165**。

**先看什么（带着问题）**：
1. `.kl` 的 `mapKey` 输入输出分别是什么？查不到时返回什么？
2. `.kcm` 的 `getDisplayLabel` 与 `getCharacter` 有什么区别？
3. Java 侧 `KeyCharacterMap.load(deviceId)` 找不到设备时回退到什么？
4. `KEYCODE_HOME`、`KEYCODE_BACK`、`KEYCODE_A` 的值是多少？
5. 同一 scanCode 在不同语言键盘上字符不同，是 `.kl` 还是 `.kcm` 决定的？

**答案要点（读完核对）**：
1. 行 160 `mapKey(scanCode, usageCode, outKeyCode, outFlags)`；行 167 查不到置 `AKEYCODE_UNKNOWN` 并返回 `NAME_NOT_FOUND`；行 172-173 命中则写 `key->keyCode` 与 `key->flags`。
2. `getDisplayLabel`（行 281-291）取键帽标签；`getCharacter(keyCode, metaState)`（行 305）结合修饰键取实际字符。前者不随 Shift 变化，后者会。
3. 行 351-362：设备不存在时 `inputDevice = im.getInputDevice(VIRTUAL_KEYBOARD)`（行 355），所以注入事件用虚拟键盘也能查到字符表。
4. 行 92 `KEYCODE_UNKNOWN = 0`；行 105 `KEYCODE_HOME = 3`；行 107 `KEYCODE_BACK = 4`；行 165 `KEYCODE_A = 29`。
5. `.kcm`。`.kl` 只负责 scanCode/usageCode → keyCode，与语言无关；语言差异在 `KeyCharacterMap` 的 `.kcm` 表里。

**自测问题**：
- `.kl` 命中最終写出的两个字段是什么？（答：`keyCode` 与 `flags`。）
- Java 侧 `KeyCharacterMap` 在哪个包？（答：`android.view`，不是 `android.hardware.input`。）

---

## 卡点清单（最容易看漏 / 看错的点）

1. **注入超时不是 5 秒×倍率**：是固定 30 秒（`InputManagerService.java` 行 322），不随 `ro.hw_timeout_multiplier` 变化。
2. **`WAIT_FOR_RESULT` ≠ 应用处理完**：它只等派发决策；要等 `finishInputEvent` 必须 `WAIT_FOR_FINISHED`（行 4417）。
3. **客户端校验不够**：服务端行 870 必须再查 `INJECT_EVENTS`，`checkInstrumentationSource=true`。
4. **KeyEvent 拷贝、MotionEvent 取指针**：JNI 两条分支不同（行 1707 vs 1720），别以为都拷贝。
5. **注入 deviceId 是虚拟键盘**（行 4236），只有经过 InputFilter 才保留原 id（行 4238）；依赖真实设备 id 的逻辑会受影响。
6. **`.kl` 不决定字符**：只到 keyCode；字符在 `.kcm`（行 305）。语言切换不影响 `.kl`。
7. **TARGET_MISMATCH 回退带 TODO**：行 904-908 注释说明是历史兼容，未来可能移除；跨版本讨论要注明。
8. **JNI 注册签名**：`(Landroid/view/InputEvent;ZIIII)I`（行 2333），改参数时别忘同步。
9. **注入事件不进延迟统计**：被 `isSynthesized()` 过滤（见 `ims/10_latency_perf`），自动化测试测不到真实触摸延迟。
10. **行号偏移**：专题正文 `interceptMotionBeforeQueueing` 写 4309，本文实测也是 4309；但 `case AINPUT_EVENT_TYPE_KEY` 实际从 4243 开始，引用时以方法名 + 实测行为准。

---

## 通关标准

- 能不看代码画出完整链：**`InputManager.injectInputEvent`（1140）→ `injectInputEventToTarget`（869）→ 鉴权（870）→ `nativeInjectInputEvent`（1696）→ `InputDispatcher::injectInputEvent`（4215）→ 打标记（4228）→ 入队（4379）→ 按模式等待（4394/4412/4417）→ 返回结果**。
- 能在源码里指出三个「易错分界」：30 秒 vs 5 秒×倍率、`WAIT_FOR_RESULT` vs `WAIT_FOR_FINISHED`、`.kl` vs `.kcm`。
- 能独立说出 `KeyEvent` 与 `MotionEvent` 在 JNI 的两种转换方式及原因。
- 能回答全部自测问题，尤其是 `TARGET_MISMATCH` 回退为何不会无限递归。

---

## 回到专题

读完回到 [`事件注入与按键映射.md`](../09_injection_keymap/事件注入与按键映射.md)：

- 第 1 章「功能说明与设计理念」——对照 Stage 1-2，核对「为什么必须鉴权」「三种模式为什么必要」。
- 第 2 章 2.1-2.6——逐段对照本文 Stage 1-6 的真实行号；2.5 的同步等待与本文 Stage 5 互为校验。
- 第 3 章「执行流程」——用时序图复核 Java→Binder→JNI→Native 的完整调用顺序。
- 第 4 章 Q1/Q2/Q3/Q5/Q6——重点检验同步模式、鉴权、JNI 差异、30 秒超时、映射两级表。
- 第 8 章 8.3「版本差异」——看 `targetUid` 三参重载、AIDL 枚举、`TARGET_MISMATCH` TODO。
- 相邻专题：ANR 见 `ims/08_input_anr`，通道见 `ims/06_input_channel`，延迟过滤见 `ims/10_latency_perf`，定制案例见 `ims/13_customization`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [IMS 版本演进](../12_version_diff/IMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
