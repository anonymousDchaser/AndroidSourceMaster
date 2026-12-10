# IMS 版本演进与 Android 14-16 差异（版本专题 12）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：本库正文以 Android 13 / TP1A（MTK 定制分支）为准；本篇专门对比 **Android 14 / 15 / 16** 的输入系统变化。
> 重要前提：本机只有 Android 13 源码树，**本篇不冒充新版实测**。新版内容来自公开 AOSP 路径、官方文档与社区源码分析，统一标注「公开资料，需在对应版本源码复核」；不编造新版本行号。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 功能说明与设计理念

### 1.1 是什么（What）

这不是一篇「某个 API 怎么用」的专题，而是输入系统的**版本坐标系**：

- Android 13：本库正文的基线，`InputClassifier` + `InputDispatcher` + `AnrTracker` + `TouchState` 的形态。
- Android 14：`InputClassifier` 被 `InputProcessor` 取代，输入 HAL 迁到 AIDL；分发超时改用 `std::chrono`。
- Android 15：输入管线变成多层 listener 链，加入 `UnwantedInteractionBlocker`、`PointerChoreographer`、`InputDeviceMetricsCollector`、`InputFilter` 等阶段。
- Android 16：指针转移（pointer transfer）修复、untrusted touch occlusion 安全修复、桌面窗口化输入契约、16 KB 页大小对 native 库的要求。

**为什么单独写**：输入系统横跨 Java（`InputManagerService`）、JNI、native（`libinputflinger`）、HAL（`IInputProcessor`）与 WMS（`InputMonitor`）。版本升级时，类名、阶段顺序、HAL 接口、超时类型、安全策略都可能变；只看 Android 13 的代码去改 15/16，很容易「照着旧函数名找不到代码」。

### 1.2 为什么（Why）——输入系统为什么频繁演进

1. **安全边界越来越细**：untrusted touch occlusion、注入鉴权、pointer capture、InputFilter 都把「谁能看/改/注入事件」拆得更细。
2. **设备形态变多**：多屏、折叠、桌面模式、外接键鼠、触控笔、手套/湿手，单一 `InputDispatcher` 很难同时表达这些策略。
3. **可扩展性**：把 palm rejection、stylus 优先级、指标采集拆成独立 listener，厂商可以替换/组合，而不是在 `InputDispatcher` 里加 `#ifdef`。
4. **可观测性**：`InputDeviceMetricsCollector`、Perfetto、ANR 文档化，让「输入延迟/丢失」从玄学变成可测量。
5. **HAL 标准化**：`InputClassifier` HIDL → `IInputProcessor` AIDL，接口更通用（分类之外还能 reset、按设备 reset）。

### 1.3 怎么做（How）

一句话：**先按「事件从内核到 App」的链路建立版本地图，再按「组件替换/阶段增加/接口迁移/安全策略」四类变化逐项对照**。

```mermaid
graph LR
    K["kernel evdev"]
    EH["EventHub"]
    IR["InputReader"]
    MID["14-16 新增中间层"]
    ID["InputDispatcher"]
    IC["InputChannel"]
    APP["App ViewRootImpl"]
    WMS["WMS InputMonitor"]
    K --> EH --> IR --> MID --> ID --> IC --> APP
    WMS -->|窗口信息| ID
```

### 1.4 版本演进总图

```mermaid
graph TD
    V13["Android 13 基线"]
    V14["Android 14"]
    V15["Android 15"]
    V16["Android 16"]
    V13 -->|"InputClassifier 改名 InputProcessor"| V14
    V14 -->|"多层 listener 链与 metrics"| V15
    V15 -->|"pointer transfer 与安全修复"| V16
    V13 --> C13["InputClassifier.cpp"]
    V14 --> C14["InputProcessor.cpp + IInputProcessor.aidl"]
    V15 --> C15["UnwantedInteractionBlocker 与 PointerChoreographer"]
    V16 --> C16["桌面窗口化输入与 16KB 页"]
```

### 1.5 证据分级（先看这一节，避免把分析当源码）

| 级别 | 含义 | 本文用法 |
|---|---|---|
| A | AOSP 源码路径 + tag 可查 | 给路径、tag、类名；不给新版本行号 |
| B | 官方文档/Release Notes | 给链接与结论；标注需复核 |
| C | 社区源码分析/博客 | 只作为线索，结论必须回到 A 级源码确认 |
| D | 推测 | 不写 |

> 本文的「新版源码位置」全部按 A 级路径给出；涉及行为结论时，优先引用 B 级官方文档。凡是社区分析独有的结论，文中会写「社区分析，需复核」。

---

## 2. 核心代码剖析

### 2.1 知识点一：Android 14 把 InputClassifier 改成 InputProcessor

**变化**：Android 12/13 的输入分类阶段叫 `InputClassifier`，Android 14 起改名为 `InputProcessor`，底层 HAL 从 HIDL 迁到 AIDL 的 `IInputProcessor`。

**为什么改**：

- `InputClassifier` 的职责被扩展：不再只做「触摸分类」，还要支持 `reset`、`resetDevice`、按设备处理等能力。
- HAL 迁 AIDL 后，接口更通用，vendor 实现不再绑定 HIDL 版本。
- 名称从「Classifier」改成「Processor」，表达「对输入事件做处理」而不是「只做分类」。

**新版源码位置**：

| 内容 | 路径 | 版本 |
|---|---|---|
| 输入管线装配 | `frameworks/native/services/inputflinger/InputManager.cpp` | android-14.0.0_r1 起 |
| 新阶段实现 | `frameworks/native/services/inputflinger/InputProcessor.cpp` | android-14.0.0_r1 起 |
| HAL 接口 | `hardware/interfaces/input/processor/aidl/android/hardware/input/processor/IInputProcessor.aidl` | android-14.0.0_r1 起 |
| 旧阶段（13 基线） | `frameworks/native/services/inputflinger/InputClassifier.cpp` | android-13.0.0_r* |

**对定制的影响**：

- 还在改 `InputClassifier.cpp` 的厂商补丁，升到 14 后要迁到 `InputProcessor.cpp`。
- 自定义 HAL 要按 `IInputProcessor.aidl` 重写，不能再按 HIDL `IInputClassifier` 的接口。
- `dumpsys input` / logcat 里的 tag 可能从 `InputClassifier` 变成 `InputProcessor`，排障脚本要兼容。

**排障提示**：如果 14 上看到 `InputProcessor` 相关错误，先确认 vendor 的 `IInputProcessor` 服务是否注册、SELinux 是否放行；不要按 13 的 `InputClassifier` 服务名去找。

### 2.2 知识点二：Android 14 的超时与 TouchState 重构

**变化（社区源码分析，需在 android-14.0.0_r1 复核）**：

- 分发超时从整数毫秒改成 `std::chrono` 类型，默认仍是 5000ms，但类型更安全。
- `TouchState` 从 `InputDispatcher` 内部状态拆成独立类，目标选择方法从 `findTouchedWindowTargetsLocked()` 迁到 `TouchState::findTouchedWindowTargets()`。
- `AnrTracker` 继续用 `std::multiset<std::pair<timeout, token>>` 做 O(1) 最近超时查询。

**为什么**：

- 超时类型统一后，倍率、调试倍率、不同阶段的超时不容易混用单位。
- `TouchState` 独立后，触摸状态机可以单独测试，`InputDispatcher` 不再承载所有触摸细节。
- `AnrTracker` 让每个连接（包括 gesture monitor）都能参与 ANR 判定。

**新版源码位置**：

| 内容 | 路径 |
|---|---|
| 分发循环与超时 | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` |
| 触摸状态 | `frameworks/native/services/inputflinger/dispatcher/TouchState.cpp` |
| ANR 计时 | `frameworks/native/services/inputflinger/dispatcher/AnrTracker.cpp` |
| 官方 ANR 说明 | `frameworks/native/services/inputflinger/docs/anr.md` |

**对定制/排障的影响**：

- 自定义「触摸目标选择」补丁要跟着 `TouchState` 走，不能再只改 `InputDispatcher`。
- 看 ANR 时，`AnrTracker` 的 token 集合与 `InputDispatcher` 的 wait queue 要一起看。
- `dumpsys input` 的 TouchStates 段落字段可能变化，排障脚本要按版本适配。

### 2.3 知识点三：Android 15 的多层 listener 链

**变化**：Android 15 的 `InputManager` 把输入管线拆成多层 listener，典型顺序为：

```text
InputReader
  → UnwantedInteractionBlocker
  → InputFilter
  → PointerChoreographer
  → InputProcessor
  → InputDeviceMetricsCollector
  → InputDispatcher
```

> 注：AOSP 头文件注释与构造函数实际顺序在不同版本可能略有差异；以 `InputManager.cpp` 的构造代码为准（社区分析，需复核）。

**各层职责**：

| 层 | 职责 | 为什么单独拆 |
|---|---|---|
| `UnwantedInteractionBlocker` | 过滤不想要的交互：palm rejection、stylus 与 finger 冲突 | 终端形态多，策略不应写死在 Dispatcher |
| `InputFilter` | 输入过滤/转换（无障碍、系统策略）；Android 15 起部分版本为 Rust 实现 | 把「过滤」与「分发」解耦 |
| `PointerChoreographer` | 鼠标/触控笔指针图标、光标位置、视觉状态 | 指针视觉与事件分发解耦 |
| `InputProcessor` | 输入分类/处理（14 起替代 InputClassifier） | HAL 能力扩展 |
| `InputDeviceMetricsCollector` | 设备使用指标采集（编译开关控制） | 可观测性 |
| `InputDispatcher` | 目标选择、队列、ANR、注入 | 最终分发 |

**为什么用 listener 链**：

- 每层只做一件事，厂商可以替换其中一层，而不是在 `InputDispatcher` 里加分支。
- 每层都包成 `TracedInputListener`，Perfetto 能看到每段耗时。
- 但代价是链路更长、调试时要先确认「事件停在哪一层」。

**新版源码位置**：

| 内容 | 路径 |
|---|---|
| 管线装配 | `frameworks/native/services/inputflinger/InputManager.cpp` |
| 不想要交互过滤 | `frameworks/native/services/inputflinger/UnwantedInteractionBlocker.cpp` |
| 指针编排 | `frameworks/native/services/inputflinger/PointerChoreographer.cpp` |
| 指标采集 | `frameworks/native/services/inputflinger/InputDeviceMetricsCollector.cpp` |
| 输入过滤 | `frameworks/native/services/inputflinger/InputFilter.cpp` 与 `InputFilterCallbacks.cpp`（15+ 部分实现为 Rust，见 `InputFilter.h`） |

**排障提示**：15 上「触摸被吞」不再只查 `InputDispatcher`，要按链路逐层看；`UnwantedInteractionBlocker` 与 `InputFilter` 是最常见的「事件没到 Dispatcher」的位置。

### 2.4 知识点四：NotifyArgs 与 stale event 策略

**变化**：

- `InputDispatcher` 的通知参数从「多个重载方法」转向 `NotifyArgs` 家族（`NotifyKeyArgs`、`NotifyMotionArgs`、`NotifySensorArgs` 等），用 visitor/类型分发。
- Android 15 起，stale event（过期事件）判定下沉到 policy 的 `isStaleEvent(currentTime, eventTime)`。

**为什么**：

- 类型化参数减少「参数顺序写错」这类低级错误。
- stale 判定放 policy，方便不同产品定义「多旧算旧」，也方便测试。

**对定制的影响**：

- 自定义 `InputDispatcher` 通知路径要按 `NotifyArgs` 类型改，不能照抄 13 的 `notifyMotion(...)` 参数列表。
- 如果产品要改「过期事件丢弃阈值」，优先找 policy 的 stale 判定，而不是在 Dispatcher 里改常量。

**新版源码位置**：

- `frameworks/native/libs/input/InputListener.h`（`NotifyArgs` 定义）
- `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`
- `frameworks/native/services/inputflinger/dispatcher/InputDispatcherPolicyInterface.h`

### 2.5 知识点五：Android 14-16 的 untrusted touch 与注入安全

**背景**：Android 12 起默认阻止「被其他 UID 的 overlay 遮挡、透明度 ≥ 0.8 的窗口」接收触摸，logcat 关键字：

```text
Untrusted touch due to occlusion by <window>
```

相关常量/开关（13 基线已有，14-16 继续演进）：

- `InputManager.DEFAULT_BLOCK_UNTRUSTED_TOUCHES_MODE`
- `DEFAULT_MAXIMUM_OBSCURING_OPACITY_FOR_TOUCH = 0.8f`
- `BLOCK_UNTRUSTED_TOUCHES` compat 开关
- `adb shell am compat disable BLOCK_UNTRUSTED_TOUCHES <pkg>`

**14-16 的变化（公开资料，需按版本复核）**：

- Android 14：继续默认阻止，并强化注入鉴权；`InputFilter`/`InputProcessor` 参与过滤链。
- Android 15：`InputFilter` 在 listener 链中更明确（部分版本实现迁到 Rust），注入事件的路径更清晰。
- Android 16：公开 CVE-2026-59054 指出 `updateWindowHandlesForDisplayLocked` 的 occlusion 检查存在逻辑错误，可在 16/17 上绕过；修复在 2026-12 安全公告。

**为什么重要**：车机/桌面模式常叠加悬浮窗、DVR 预览、导航浮层；一旦 overlay 透明度超过阈值，触摸会被判为 untrusted，表现为「按钮点不动但事件有到」。

**排障步骤**：

1. `adb logcat | grep -i "Untrusted touch"` 确认是否 occlusion。
2. `dumpsys window` 看 overlay 窗口的 `mAttrs.alpha`、`TYPE_APPLICATION_OVERLAY`、UID。
3. 临时验证：`adb shell am compat disable BLOCK_UNTRUSTED_TOUCHES <pkg>`。
4. 正解：降低 overlay 透明度、去掉 `FLAG_DIM_BEHIND`、改用 `TYPE_ACCESSIBILITY_OVERLAY` 或让系统窗口 trusted。

### 2.6 知识点六：Android 16 的 pointer transfer 与桌面窗口化

**变化 1：pointer transfer 修复（b/397979572，Chromium 兼容提交与社区分析，需复核）**

- 旧行为：已有触摸序列时，新 pointer-down 可能被路由到错误的窗口（例如 Chrome 的 Browser 窗口而不是 Viz）。
- Android 16 修复后，新 pointer 直接落到当前正确的窗口；但修复在 16 周期较晚，部分 OEM 可能未合入。

**变化 2：desktop windowing 的输入契约**

- Android 16 的桌面模式（desktop windowing）让键盘/鼠标成为一等输入：
  - 需要有明确的初始焦点与 Tab 顺序；
  - hover、右键、滚轮、指针捕获要按桌面习惯；
  - 窗口失焦/跨显示移动时，pointer capture 会被释放。
- 对 IMS 的影响：焦点窗口、display 关联、pointer capture 状态更关键；多窗口下「按键发给谁」取决于 focused window，而不是触摸位置。

**新版源码位置**：

- `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp`
- `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.h`（`PointerCaptureRequest`、`setPointerCaptureLocked`、`disablePointerCaptureForcedLocked`）
- `frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java`
- `frameworks/base/core/java/android/view/View.java`（`requestPointerCapture`）

**排障提示**：桌面模式下「鼠标点得动、键盘不响应」优先查 focused window 与 `InputDispatcher` 的 focused display；「拖拽跨窗口丢 pointer」查 pointer capture 是否在失焦时被释放。

### 2.7 知识点七：16 KB 页大小对输入 native 库的影响

Android 15 起支持 16 KB 页，Android 16 进一步推进；对输入系统的影响主要在 native 层：

- `libinputflinger`、`libinput`、`libutils` 等 ELF 段对齐要满足 16 KB（`p_align >= 0x4000`）。
- 构建开关：`PRODUCT_MAX_PAGE_SIZE_SUPPORTED := 16384`、`PRODUCT_NO_BIONIC_PAGE_SIZE_MACRO := true`。
- 验证：`get_build_var TARGET_MAX_PAGE_SIZE_SUPPORTED`、`/proc/maps`、`showmap`、`strace`。

**为什么重要**：输入 native 库如果按 4 KB 对齐，在 16 KB 设备上可能 mmap 失败或启动崩溃；表现为 `init`/`system_server` 起不来，或 `libinputflinger` 加载失败。

**排障提示**：16 KB 设备上出现 native crash，先看 tombstone 的 `p_align` 与 `mmap` 错误，再查输入库是否重编。

### 2.8 知识点八：多屏输入路由与 IME（10+ 稳定，14-16 继续沿用）

**机制**：

- `/vendor/etc/input-port-associations.xml` 把 input port 与 display 关联。
- 触摸设备只路由到关联 display；没有匹配 display 时设备被禁用。
- IME 默认显示在目标 App 的 display；虚拟显示默认不显示 IME（安全限制）。

**14-16 的变化**：没有推翻这套机制，但桌面模式/多屏场景让「display 关联」更重要；错误配置会导致「触摸在副屏无效」或「键盘输入到错误屏幕」。

**排障**：

```bash
adb shell dumpsys input | grep -A5 -i "port"
adb shell getevent -pl
adb shell dumpsys window displays
```

---

## 3. 执行流程（版本迁移与排障路径）

### 3.1 升级排查路径

```mermaid
sequenceDiagram
    participant DEV as 开发者
    participant SRC as 新版 AOSP
    participant DEVICE as 设备
    DEV->>SRC: 确认版本 tag 与 InputManager.cpp
    SRC-->>DEV: 看 listener 链与组件名
    DEV->>DEVICE: dumpsys input 与 logcat
    DEVICE-->>DEV: 事件停在哪一层
    DEV->>DEVICE: 对照 13 基线定位差异
    DEV-->>DEV: 迁移补丁或改配置
```

### 3.2 版本差异速查表

| 维度 | Android 13 基线 | Android 14 | Android 15 | Android 16 |
|---|---|---|---|---|
| 分类阶段 | `InputClassifier` | `InputProcessor` | `InputProcessor` | `InputProcessor` |
| HAL | HIDL `IInputClassifier` | AIDL `IInputProcessor` | AIDL | AIDL |
| 管线 | Reader → Classifier → Dispatcher | Reader → Processor → Dispatcher | 多层 listener 链 | 多层 listener 链 |
| 超时类型 | 整数 ms | `std::chrono` | `std::chrono` | `std::chrono` |
| 触摸状态 | Dispatcher 内 | `TouchState` 独立 | `TouchState` | `TouchState` |
| 安全 | untrusted touch | 强化 | `InputFilter` 链 | occlusion 修复 |
| 形态 | 手机/车机 | 多屏 | 多屏/桌面预览 | 桌面窗口化 |
| native | 4 KB | 4 KB | 16 KB 支持 | 16 KB 推进 |

> 表中「13 基线」是本文实测；14-16 是公开资料结论，需按具体 tag 复核。不同 OEM 可能把某些阶段提前/回移。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. Android 14 的 InputClassifier 去哪了？
**常考厂商**：小米 / OPPO / vivo
**考点**：输入阶段改名与 HAL 迁移
**答案**：
- Android 14 起 `InputClassifier` 改名为 `InputProcessor`，实现文件从 `InputClassifier.cpp` 变为 `InputProcessor.cpp`。
- 底层 HAL 从 HIDL `IInputClassifier` 迁到 AIDL `IInputProcessor`。
- **加分项**：改名不只是换名字，职责也从「分类」扩展到 reset、按设备处理等。

### Q2. 为什么输入 HAL 要迁到 AIDL？
**常考厂商**：华为 / 荣耀
**考点**：HIDL→AIDL
**答案**：
- AIDL 是 Android 14+ 的主推 HAL 形态，工具链/版本管理更统一。
- `IInputProcessor` 接口更通用，支持 reset/resetDevice 等能力。
- **加分项**：迁移后 vendor 要重写 HAL 实现，旧 HIDL 服务名不再适用。

### Q3. Android 15 的输入管线多了哪些层？
**常考厂商**：字节 / 腾讯
**考点**：listener 链
**答案**：
- 典型链路：`InputReader → UnwantedInteractionBlocker → InputFilter → PointerChoreographer → InputProcessor → InputDeviceMetricsCollector → InputDispatcher`。
- 每层包成 `TracedInputListener`，便于 Perfetto 观测。
- **加分项**：具体顺序以 `InputManager.cpp` 构造代码为准，头文件注释可能滞后。

### Q4. UnwantedInteractionBlocker 解决什么问题？
**常考厂商**：比亚迪 / 车厂
**考点**：palm rejection 与 stylus 优先级
**答案**：
- 过滤不想要的交互：手掌误触、stylus 与 finger 冲突。
- 通过 `PreferStylusOverTouchBlocker` 等策略，在 stylus 活动时取消/丢弃 touch。
- **加分项**：车机手套/湿手/多点误触可以在这里做策略，而不是改 Dispatcher。

### Q5. PointerChoreographer 负责什么？
**常考厂商**：小米 / 三星
**考点**：指针视觉与光标
**答案**：
- 管理鼠标/触控笔的指针图标、光标位置、视觉状态。
- 与事件分发解耦，避免把「画光标」混进 `InputDispatcher`。
- **加分项**：桌面模式下光标跨屏/捕获释放与它相关。

### Q6. NotifyArgs 有什么好处？
**常考厂商**：OPPO / vivo
**考点**：类型化通知
**答案**：
- 用 `NotifyKeyArgs`/`NotifyMotionArgs` 等类型替代多个重载方法，减少参数顺序错误。
- visitor/类型分发让新增事件类型更安全。
- **加分项**：自定义 Dispatcher 通知路径要按新类型改，不能照抄 13 的参数列表。

### Q7. TouchState 为什么从 InputDispatcher 拆出来？
**常考厂商**：字节 / 美团
**考点**：状态机与可测试性
**答案**：
- 触摸目标选择是独立状态机，拆出后可以单独测试。
- 方法从 `findTouchedWindowTargetsLocked()` 迁到 `TouchState::findTouchedWindowTargets()`。
- **加分项**：定制触摸目标策略要改 TouchState，不要只改 Dispatcher。

### Q8. Android 16 的 pointer transfer 修了什么？
**常考厂商**：腾讯 / 阿里
**考点**：多窗口指针路由
**答案**：
- 旧行为：已有触摸序列时，新 pointer-down 可能被路由到错误窗口。
- Android 16 修复后，新 pointer 落到正确窗口；但部分 OEM 可能未合入。
- **加分项**：桌面/多窗口应用要做兼容，不要假设所有 16 设备都有该修复。

### Q9. untrusted touch occlusion 怎么排查？
**常考厂商**：车厂 / Tier1
**考点**：overlay 安全
**答案**：
- logcat 搜 `Untrusted touch due to occlusion`。
- `dumpsys window` 看 overlay 的 alpha、类型、UID。
- 临时用 `am compat disable BLOCK_UNTRUSTED_TOUCHES <pkg>` 验证。
- **加分项**：正解是降低透明度/改窗口类型，不是长期关 compat。

### Q10. 16 KB 页大小对输入系统有什么影响？
**常考厂商**：芯片厂 / 车厂
**考点**：native 库对齐
**答案**：
- `libinputflinger` 等 native ELF 段要满足 16 KB 对齐。
- 构建开关 `PRODUCT_MAX_PAGE_SIZE_SUPPORTED=16384`，验证 `/proc/maps`/`showmap`。
- **加分项**：4 KB 对齐的库在 16 KB 设备上可能 mmap 失败，表现为启动崩溃。

---

## 5. 新手阅读指引

### 第 1 步：先确认版本 tag

- **读什么**：`android-14.0.0_r1`、`android-15.0.0_r1`、`android-16.0.0_r1` 的 `frameworks/native/services/inputflinger/InputManager.cpp`。
- **为什么读**：listener 链的装配顺序是版本差异的「总开关」。
- **答案要点**：13 是 Reader→Classifier→Dispatcher；14 起 Processor；15 起多层链。
- **自测问题**：15 的链里 `InputFilter` 在 `InputProcessor` 前还是后？以构造代码为准。

### 第 2 步：对比组件文件是否存在

- **读什么**：`InputClassifier.cpp`（13）、`InputProcessor.cpp`（14+）、`UnwantedInteractionBlocker.cpp`（15+）、`PointerChoreographer.cpp`（15+）。
- **为什么读**：文件是否存在，比记忆可靠。
- **答案要点**：14 起 Classifier 消失；15 起多出 Blocker/Choreographer。
- **自测问题**：14 上还能找到 `InputClassifier.cpp` 吗？

### 第 3 步：读安全与 ANR

- **读什么**：`InputDispatcher.cpp`、`TouchState.cpp`、`AnrTracker.cpp`、`docs/anr.md`；`InputManager.java` 的 untrusted touch 常量。
- **为什么读**：输入问题一半是「事件没到」，一半是「到了但被安全策略拦了」。
- **答案要点**：untrusted touch、pointer capture、ANR 超时都要按版本看。
- **自测问题**：logcat 出现 `Untrusted touch` 时，先看哪个窗口属性？

### 第 4 步：动手验证

```bash
adb shell dumpsys input | head -80
adb shell getevent -pl
adb logcat -s InputDispatcher InputReader InputProcessor UnwantedInteractionBlocker
```

---

## 6. 边界说明

**深入分析**：

- 输入管线组件替换、listener 链、TouchState/AnrTracker、untrusted touch、pointer transfer、桌面窗口化输入契约。

**简要说明**：

- 内核 evdev 驱动、具体触摸 IC 的固件行为只讲接口，不展开。
- 厂商 `InputProcessor` HAL 的内部算法不猜测。
- 16 KB 页的内核/链接器细节只讲对 native 库的要求。

**明确不做**：

- 不声称所有 OEM 的 14/15/16 都与 AOSP 一致；OEM 可能回移/裁剪。
- 不给新版本行号；行号只对 13 基线负责。
- 不把社区分析当成官方结论；关键结论需回到对应 tag 源码复核。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["IMS 版本演进"]
    SELF --> WMS["WMS InputMonitor 与焦点"]
    SELF --> APP["App ViewRootImpl 与 InputEventReceiver"]
    SELF --> SF["SF 与显示/VSync"]
    SELF --> HAL["IInputProcessor HAL"]
    SELF --> SEC["Permission 与 SELinux"]
    SELF --> PERF["Perfetto 与 dumpsys"]
```

| 关联模块 | 交互点 | 关键类/文件 | 业务 |
|---|---|---|---|
| WMS | 输入窗口信息、焦点 | `InputMonitor.java`、`InputDispatcher` | 决定事件发给哪个窗口 |
| App | InputChannel、ViewRootImpl | `InputEventReceiver.java`、`ViewRootImpl.java` | 接收与分发到 View 树 |
| SF/Display | display 关联、VSync | `DisplayManager`、`SurfaceFlinger` | 多屏/刷新与输入路由 |
| HAL | 输入分类/处理 | `IInputProcessor.aidl` | 厂商事件处理 |
| 安全 | 注入鉴权、overlay | `InputManager.java`、`SELinux` | 防注入/防遮挡 |
| 观测 | 延迟/ANR | `LatencyTracker`、`AnrTracker`、Perfetto | 定位卡顿/ANR |

**逐模块业务说明**：

- **WMS**：提供窗口的 touchable region、focused window、display 关联；IMS 只按这些信息做目标选择，不自己决定窗口层级。
- **App**：通过 InputChannel 收事件，ViewRootImpl 负责批处理与分发；版本升级时 `InputEventReceiver` 的 native 通道可能变（如 SOCK_SEQPACKET），但 App API 基本稳定。
- **SF/Display**：多屏/桌面模式下 display 关联决定触摸去哪块屏；VSync 影响输入采样与延迟统计。
- **HAL**：14 起 `IInputProcessor` 是厂商扩展点；分类/处理逻辑在 HAL，框架只调用。
- **安全**：untrusted touch、注入鉴权、SELinux 域共同决定「事件能不能进、能不能注入」。
- **观测**：Perfetto/dumpsys 是版本迁移的第一手证据；不要只靠记忆判断链路。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 InputClassifier 当成永久类名**：14 起已改名 `InputProcessor`。
2. **以为 15 的链路还是 Reader→Dispatcher**：中间多了 Blocker/Filter/Choreographer/Processor/Metrics。
3. **在 14+ 找 `findTouchedWindowTargetsLocked`**：已迁到 `TouchState`。
4. **把 untrusted touch 当成 IMS bug**：先看 overlay 窗口属性与 compat 开关。
5. **忽略 OEM 差异**：AOSP 15/16 的改动不保证所有 OEM 都合入；排障要以设备实际 `dumpsys` 为准。

### 8.2 调试入口

```bash
adb shell dumpsys input
adb shell getevent -pl
adb logcat -s InputDispatcher InputReader InputProcessor UnwantedInteractionBlocker PointerChoreographer
adb shell dumpsys window | grep -i -A3 overlay
adb shell am compat disable BLOCK_UNTRUSTED_TOUCHES <pkg>
```

### 8.3 新版源码位置索引

| 版本 | 路径 | 说明 |
|---|---|---|
| 13 | `frameworks/native/services/inputflinger/InputClassifier.cpp` | 基线分类阶段 |
| 14+ | `frameworks/native/services/inputflinger/InputProcessor.cpp` | 替代 Classifier |
| 14+ | `hardware/interfaces/input/processor/aidl/android/hardware/input/processor/IInputProcessor.aidl` | AIDL HAL |
| 15+ | `frameworks/native/services/inputflinger/UnwantedInteractionBlocker.cpp` | palm/stylus 过滤 |
| 15+ | `frameworks/native/services/inputflinger/PointerChoreographer.cpp` | 指针视觉 |
| 15+ | `frameworks/native/services/inputflinger/InputDeviceMetricsCollector.cpp` | 指标采集 |
| 15+ | `frameworks/native/services/inputflinger/InputFilter.cpp` | 输入过滤 |
| 14+ | `frameworks/native/services/inputflinger/dispatcher/TouchState.cpp` | 触摸状态机 |
| 14+ | `frameworks/native/services/inputflinger/dispatcher/AnrTracker.cpp` | ANR 计时 |
| 16 | `frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp` | pointer transfer/occlusion |
| 16 | `frameworks/base/services/core/java/com/android/server/wm/InputMonitor.java` | 窗口/焦点信息 |
| 16 | `frameworks/base/core/java/android/view/View.java` | pointer capture |
| 15+ | `frameworks/base/core/java/android/hardware/input/InputManager.java` | untrusted touch 常量 |
| 15+ | `frameworks/base/core/java/android/view/InputEventReceiver.java` | App 侧接收 |

> 在 cs.android.com 上把 tag 换成 `android-14.0.0_r1` / `android-15.0.0_r1` / `android-16.0.0_r1` 即可查看对应版本；路径可能随版本微调，先按目录搜类名。

### 8.4 参考来源

- AOSP `frameworks/native/services/inputflinger`（android-14/15/16 tag）：
  `https://android.googlesource.com/platform/frameworks/native/+/refs/tags/android-15.0.0_r1/services/inputflinger/`
- AOSP ANR 说明：`frameworks/native/services/inputflinger/docs/anr.md`
- AOSP 输入 HAL：`hardware/interfaces/input/processor/aidl`
- 官方输入总览：`https://source.android.com/docs/core/interaction/input`
- 官方多屏输入路由：`https://source.android.com/docs/core/display/multi_display/input-routing`
- 官方 IME 多屏：`https://source.android.com/docs/core/display/multi_display/ime-support`
- 官方 16 KB 页：`https://source.android.com/docs/core/architecture/16kb-page-size/16kb`
- cs.android.com：把 tag 换成 `android-14.0.0_r1` / `android-15.0.0_r1` / `android-16.0.0_r1` 搜索类名
- 社区分析：Gracker/android-internals-wiki 的 Input 版本边界章节（C 级线索，需回源码复核）
- CVE-2026-59054（untrusted touch occlusion，16/17）

### 8.5 与其他专题的衔接

- 13 基线机制见 `ims/01_launch`、`ims/04_input_dispatcher`、`ims/08_input_anr`、`ims/10_latency_perf`。
- 定制/排障见 `ims/11_troubleshooting`、`ims/13_customization`。
- 多屏/窗口见 `wms/04_display_content`、`wms/06_input_focus`。
- 开机启动见 `boot/05_systemserver`、`boot/10_handler`。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [IMS 调试手册](../14_debugging/IMS调试手册.md)。
