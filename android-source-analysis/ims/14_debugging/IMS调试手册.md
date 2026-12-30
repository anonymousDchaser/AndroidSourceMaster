# IMS 调试手册（功能 14）

> 导航：[总目录](../../README.md) · [IMS](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测。
> 核心文件：`InputManager.cpp`、`InputDispatcher.cpp`、`InputReader.cpp`、`EventHub.cpp`、`InputManagerService.java`、`InputMonitor.java`。
> 一句话摘要：IMS 调试的主线是**「事件有没有进来（EventHub/Reader）→ 找到了谁（Dispatcher 焦点/命中）→ 有没有送到（Channel/App）」**；`dumpsys input` 给状态，`getevent` 给原始事件，Perfetto/ANR 给时间线。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

IMS 把 `/dev/input` 的原始事件加工成 `KeyEvent`/`MotionEvent`，按焦点与触摸目标派发给 App。调试对象是四段：

1. EventHub：设备节点有没有事件；
2. InputReader：事件解析、设备映射、坐标变换；
3. InputDispatcher：焦点/命中/队列/超时；
4. InputChannel/App：事件有没有被消费。

### 1.2 为什么先看 EventHub

如果 `getevent` 都没有事件，后面所有分析都是空的。先确认「硬件/驱动/节点」这一层，再谈 WMS/App。

### 1.3 调试入口地图

```mermaid
graph TD
    S["现象: 无响应/偏移/按键错"]
    E["getevent -lt"]
    D["dumpsys input"]
    A["/data/anr 与 InputDispatcher 日志"]
    P["Perfetto input/gfx"]
    S --> E --> D --> A --> P
```

---

## 2. 核心代码剖析

### 2.1 知识点一：`dumpsys input` 的入口

```cpp
// frameworks/native/services/inputflinger/InputManager.cpp 行 156 实测
status_t InputManager::dump(int fd, const Vector<String16>& args) {
    // 依次 dump InputDispatcher、InputReader、EventHub
}
```

```cpp
// frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp 行 6216 实测
void InputDispatcher::dump(std::string& dump) {
    dumpDispatchStateLocked(dump);
    dumpMonitors(dump, mMonitors);
}
```

### 2.2 知识点二：`dumpsys input` 关键段

| 段 | 看什么 | 异常判断 |
|---|---|---|
| `Input Dispatcher State` | `FocusedApplications`、`FocusedWindows`、`TouchStates` | 焦点窗口不对 → 点击错 |
| `RecentQueue` | 最近事件与目标 | 事件堆积 → 派发慢/ANR |
| `PendingEvent` | 正在等待的 event | 长时间 pending → 目标无响应 |
| `InboundQueue`/`OutboundQueue` | 队列长度 | 持续增长 → App/Channel 卡 |
| `WaitQueue` | 等待 ack 的事件 | 超时 → ANR |
| `Input Reader State` | 设备列表、当前配置 | 设备缺失 → EventHub/驱动 |
| `Device` | 设备 id、类、keylayout、触摸参数 | 映射错 → 按键/坐标错 |

### 2.3 知识点三：`getevent` 是原始事件的第一现场

```bash
adb shell getevent -p            # 设备能力与节点
adb shell getevent -lt /dev/input/eventX
```

读法：

- `EV_KEY`/`EV_ABS`/`EV_SYN` 是事件类型；
- `ABS_MT_POSITION_X/Y` 是触摸坐标；
- 有 `SYN_REPORT` 才是一帧完整事件；
- 如果 `getevent` 有、`dumpsys input` 无，查 InputReader 设备配置/权限。

### 2.4 知识点四：InputDispatcher 的 ANR 证据

`dumpsys input` 的 `PendingEvent`/`WaitQueue` 与 logcat：

```bash
adb logcat -s InputDispatcher InputReader
adb shell dumpsys input | grep -A40 "PendingEvent\|WaitQueue"
```

关键日志：

- `Waiting because no window has focus`；
- `Application is not responding`；
- `Dropping event because ...`；
- `channel '...' ~ Channel is unrecoverably broken`。

### 2.5 知识点五：InputChannel 与注入

- `InputChannel` 是 socketpair + fd，跨进程传给 App；
- `input tap/swipe/keyevent` 走 `InputManager.injectInputEvent`；
- 注入失败先看权限（`INJECT_EVENTS`）与目标窗口。

### 2.6 知识点六：多屏/旋转坐标

触摸坐标要经过 Display 的 transform；`dumpsys input` 的 `Viewport`/`Display` 段与 WMS 的 `dumpsys window displays` 对齐，才能判断是 Reader 坐标错还是 WMS 窗口位置错。

---

## 3. 调试流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant U as 复现
    participant E as getevent
    participant R as InputReader
    participant D as InputDispatcher
    participant A as App
    U->>E: 有原始事件吗
    E-->>R: EV_ABS/EV_KEY
    R-->>D: MotionEvent/KeyEvent
    D->>D: 找焦点/触摸目标
    D-->>A: InputChannel
    A-->>D: finish/ack
    D-->>U: dumpsys input 队列与焦点
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 触摸完全无响应，怎么分四层定位？
**常考厂商**：小米 / 车厂
**考点**：输入四段
**答案**：
- `getevent -lt` 看 EventHub 是否有事件；
- `dumpsys input` 看 Reader 是否识别设备；
- 看 Dispatcher `FocusedWindow`/`TouchStates` 是否有目标；
- 看 App `InputChannel` 是否 broken。
- **加分项**：四层证据按时间顺序对齐，不要跳层。

### Q2. 点击位置偏移，怎么判断是 Reader 还是 WMS？
**常考厂商**：OPPO / vivo
**考点**：坐标变换
**答案**：
- `getevent` 的 ABS 坐标与屏幕坐标是否一致；
- `dumpsys input` 的 Viewport/Display 与 `dumpsys window displays` 的 frame 对齐；
- 若原始坐标对、窗口位置错 → WMS；若原始坐标就偏 → Reader/驱动。
- **加分项**：多屏/旋转时看 transform。

### Q3. 按键全变成 HOME/返回，怎么查？
**常考厂商**：车厂 / 传音
**考点**：keylayout/keycharacter
**答案**：
- `dumpsys input` 看设备的 `KeyLayoutFile`/`KeyCharacterMap`；
- `getevent -lt` 看 scancode；
- 检查 `/system/usr/keylayout/*.kl`、`/vendor/usr/keylayout/*.kl` 与 `Generic.kl`。
- **加分项**：`EV_KEY` 的 code 与 kl 映射是两回事。

### Q4. InputDispatcher ANR 和 App ANR 是一回事吗？
**常考厂商**：字节 / 美团
**考点**：ANR 来源
**答案**：
- InputDispatcher ANR 是「事件发出后 App 在超时内没 ack」；App ANR 是主线程卡住。
- 证据：`dumpsys input` 的 `PendingEvent`/`WaitQueue` + `/data/anr` 主线程栈。
- **加分项**：两者可能同时出现，但根因可能不同。

### Q5. 为什么「有焦点应用但没有焦点窗口」也会 ANR？
**常考厂商**：华为 / 荣耀
**考点**：焦点链
**答案**：
- Dispatcher 需要 `FocusedWindow` 才能派发；只有 `FocusedApplication` 没有 window 时事件无处可去。
- 查 WMS 的 `mCurrentFocus` 与 InputMonitor 的焦点更新。
- **加分项**：窗口 add/remove 与焦点更新是两条链。

### Q6. InputChannel broken 是什么原因？
**常考厂商**：OPPO / 车厂
**考点**：Channel
**答案**：
- App 进程死亡、窗口销毁、fd 关闭、Binder 死亡。
- `dumpsys input` 看 channel 状态；logcat 看 `Channel is unrecoverably broken`。
- **加分项**：App 端 `InputEventReceiver` 未 finish 也会导致队列异常。

### Q7. 事件延迟高，怎么量化？
**常考厂商**：Google / 快手
**考点**：延迟
**答案**：
- Perfetto 的 `input`/`gfx` 标签；`dumpsys input` 的队列长度；
- `getevent` 时间戳与 App 收到时间对比；
- 分段：驱动→Reader→Dispatcher→Channel→App。
- **加分项**：不要只看端到端，要分段找瓶颈。

### Q8. 热插拔后设备不识别，怎么查？
**常考厂商**：车厂 / 比亚迪
**考点**：EventHub
**答案**：
- `getevent -p` 看设备是否出现；
- `dumpsys input` 看 `Device` 列表；
- 检查 ueventd/权限/SELinux、`/dev/input` 节点。
- **加分项**：设备出现但无事件，查驱动/节点。

### Q9. 注入事件（input tap）无效，怎么查？
**常考厂商**：字节 / 腾讯
**考点**：注入
**答案**：
- 权限 `INJECT_EVENTS`；目标窗口/焦点；
- `dumpsys input` 看事件是否进入 Dispatcher；
- 注入坐标是否在窗口内。
- **加分项**：`input` 命令与 `InputManager.injectInputEvent` 是两条路径。

### Q10. 多屏/旋转后触摸错位，怎么定位？
**常考厂商**：车厂 / 荣耀
**考点**：多屏输入
**答案**：
- `dumpsys input` 的 Viewport 与 `dumpsys window displays` 对齐；
- 查 Display transform、窗口 frame、touchableRegion；
- 区分 Reader 坐标与 WMS 窗口坐标。
- **加分项**：虚拟屏/投屏的输入映射是单独一条链。

---

## 5. 新手阅读指引

#### 第 1 步：先确认有事件
- **读什么**：`getevent -lt`。
- **为什么读**：没有原始事件，后面都不用看。
- **答案要点**：EV_KEY/EV_ABS/EV_SYN。
- **自测问题**：有 ABS 但没有 SYN_REPORT，说明什么？

#### 第 2 步：再看设备与 Reader
- **读什么**：`dumpsys input` 的 `Input Reader State`/`Device`。
- **为什么读**：设备识别/映射错会导致按键/坐标错。
- **答案要点**：KeyLayout、KeyCharacterMap、触摸参数。
- **自测问题**：设备在列表里但无事件，查哪一层？

#### 第 3 步：再看 Dispatcher
- **读什么**：`FocusedApplications`/`FocusedWindows`/`TouchStates`/`PendingEvent`。
- **为什么读**：焦点/命中决定事件去哪。
- **答案要点**：焦点窗口必须存在且可触摸。
- **自测问题**：`FocusedApplication` 有、`FocusedWindow` 无，事件会怎样？

#### 第 4 步：最后看 App/Channel
- **读什么**：logcat `InputDispatcher`、App `InputEventReceiver`。
- **为什么读**：Channel broken/未 finish 会导致队列异常。
- **答案要点**：channel 状态与 ANR 栈。
- **自测问题**：Channel broken 后 Dispatcher 会怎么处理后续事件？

#### 动手验证
```bash
adb shell getevent -p > ge.txt
adb shell getevent -lt > ge_live.txt
adb shell dumpsys input > input.txt
adb logcat -s InputDispatcher InputReader > input_log.txt
```

---

## 6. 边界说明

**深入分析**：
- EventHub/Reader/Dispatcher/Channel 四段、`dumpsys input` 字段、getevent、ANR 证据。

**简要说明**：
- 驱动/固件细节只给排查入口。
- 厂商私有输入设备/手势只给方法。
- 新版 IMS 差异见 `ims/12_version_diff`。

**明确不做**：
- 不在量产机长期开 `log.tag.InputDispatcher=DEBUG`。
- 不把 `getevent` 全量贴进问题单。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["IMS 调试"]
    SELF --> EH["EventHub 与驱动"]
    SELF --> IR["InputReader"]
    SELF --> ID["InputDispatcher"]
    SELF --> W["WMS 焦点与窗口"]
    SELF --> APP["App InputEventReceiver"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理业务 |
|---|---|---|---|
| EventHub | 设备节点/事件 | `EventHub.cpp` | 原始事件 |
| InputReader | 解析/映射 | `InputReader.cpp` | Key/Motion |
| InputDispatcher | 焦点/派发 | `InputDispatcher.cpp` | 目标选择 |
| WMS | 焦点/窗口 | `InputMonitor.java` | 输入目标 |
| App | 消费/ack | `InputEventReceiver.java` | 事件处理 |

---

## 8. 教学专家补充

### 8.1 案例一：触摸完全无响应

**取证**：
```bash
adb shell getevent -lt
adb shell dumpsys input | grep -A30 "Input Reader State\|Device"
adb shell dumpsys input | grep -A20 "FocusedWindow"
```

**判断**：无 `getevent` → 驱动/节点；有 `getevent` 无 Device → Reader 配置；有 Device 无 FocusedWindow → WMS/焦点；有 FocusedWindow 但 App 无响应 → Channel/ANR。

**处理**：按四段修；不要直接改 WMS。

### 8.2 案例二：点击坐标偏移

**取证**：
```bash
adb shell getevent -lt
adb shell dumpsys input | grep -A20 "Viewport\|Display"
adb shell dumpsys window displays | grep -A10 "Display:"
```

**判断**：原始 ABS 与屏幕比例是否一致；Reader Viewport 与 WMS Display frame 是否一致；多屏/旋转 transform 是否应用。

**处理**：Reader 坐标错查 IDC/驱动；窗口坐标错查 WMS transform。

### 8.3 案例三：按键映射错乱

**取证**：
```bash
adb shell getevent -lt
adb shell dumpsys input | grep -A10 "KeyLayoutFile\|KeyCharacterMap"
adb shell dumpsys input | grep -A20 "Device"
```

**判断**：scancode 与 kl 映射；`Generic.kl`/厂商 kl 覆盖顺序；keycharacter 影响字符。

**处理**：修 kl/kcm；确认分区与 SELinux 可读。

### 8.4 命令速查表

| 目的 | 命令 |
|---|---|
| 设备能力 | `getevent -p` |
| 实时事件 | `getevent -lt` |
| 输入状态 | `dumpsys input` |
| 焦点 | `dumpsys input | grep -A20 Focused` |
| 队列 | `dumpsys input | grep -A30 PendingEvent` |
| 日志 | `logcat -s InputDispatcher InputReader` |
| trace | Perfetto `input`/`gfx` |

### 8.5 易错点

1. **跳过 getevent**：没有原始事件就分析 Dispatcher。
2. **把 FocusedApplication 当 FocusedWindow**：两者不是一回事。
3. **只看坐标不看 transform**：多屏/旋转必查。
4. **长期开 DEBUG 日志**：有开销。
5. **忽略 Channel broken**：后续事件会被丢。

### 8.6 与其他专题的衔接

- 输入链路：`ims/02`、`ims/03`、`ims/04`、`ims/06`。
- 故障树：`ims/11_troubleshooting`。
- 工具：`perf_debug/02_tools`。
- 新版差异：`ims/12_version_diff`。

### 8.7 `dumpsys input` 输出逐段解析

```text
Input Dispatcher State:
  FocusedApplications:
    displayId=0, name='com.example', pid=1234
  FocusedWindows:
    displayId=0, name='com.example/com.example.MainActivity'
  TouchStates:
    displayId=0, pointerId=0, x=..., y=...
  PendingEvent: ...
  WaitQueue: ...
```

- `FocusedApplications` 是应用级焦点，`FocusedWindows` 是窗口级焦点；派发看后者。
- `TouchStates` 记录当前触摸的窗口与坐标。
- `PendingEvent`/`WaitQueue` 有内容且长期不消失 → 目标 App 未 ack。
- `RecentQueue` 是最近派发历史，可倒推「事件给了谁」。

```text
Input Reader State:
  Device 3: name='...', sources=0x... 
    KeyLayoutFile: /system/usr/keylayout/Generic.kl
    KeyCharacterMapFile: /system/usr/keychars/Generic.kcm
```

- `sources` 决定设备类别（触摸/键盘/鼠标）；
- `KeyLayoutFile`/`KeyCharacterMapFile` 决定按键映射；
- 设备存在但无事件，查节点/权限/驱动。

### 8.8 trace 标签与时间线

| 标签 | 看什么 |
|---|---|
| `input` | InputReader/Dispatcher 的读/派发 |
| `gfx` | App/SF 的绘制与合成 |
| `view` | View 测量/布局/绘制 |
| `binder_driver` | Binder 事务阻塞 |
| `sched`/`freq` | CPU 调度/频率 |

**读法**：先看 `input` 的 reader→dispatcher 时间，再看 `gfx/view` 的 App 处理时间，最后看 `binder_driver` 是否阻塞。不要只看端到端。

### 8.9 常见误判

1. **把 `FocusedApplication` 当 `FocusedWindow`**：派发看窗口。
2. **只看 `getevent` 不看 `dumpsys input`**：Reader 可能没识别设备。
3. **把 Channel broken 当 App 卡**：先看 channel 状态。
4. **忽略多屏 transform**：坐标偏移先查 Viewport/Display。
5. **长期开 DEBUG 日志**：有性能开销。

### 8.10 现场取证清单

| 顺序 | 取证项 | 命令/文件 | 目的 |
|---|---|---|---|
| 1 | 原始事件 | `getevent -lt` | 驱动/节点是否有事件 |
| 2 | 设备列表 | `getevent -p` / `dumpsys input` | Reader 是否识别设备 |
| 3 | 焦点 | `dumpsys input` 的 Focused* | 事件该给谁 |
| 4 | 队列 | `dumpsys input` 的 Pending/Wait/Recent | 是否堆积/未 ack |
| 5 | Channel | logcat `InputDispatcher` | 是否 broken |
| 6 | ANR 栈 | `/data/anr` | App 主线程卡在哪 |
| 7 | 时间线 | Perfetto `input`/`gfx` | 分段延迟 |
| 8 | 窗口 | `dumpsys window` | 焦点/窗口是否一致 |

> 输入问题最常见的误判是「跳过 getevent 直接看 dumpsys」；先确认硬件层有事件，再谈派发。

### 8.11 最小复现与回退

1. **最小复现**：固定单设备/单窗口，关闭手势/多指干扰。
2. **先硬件后软件**：`getevent` 确认原始事件，再查 Reader/Dispatcher。
3. **一次只改一层**：不要同时改 keylayout 与窗口。
4. **回退**：恢复 kl/kcm、关闭 DEBUG 日志、重启 inputflinger。
5. **验收**：同一操作重复 20 次，确认焦点/坐标/按键稳定。

### 8.12 常用开关

| 开关 | 作用 | 风险 |
|---|---|---|
| `log.tag.InputDispatcher` | Dispatcher 日志级别 | DEBUG 有开销 |
| `log.tag.InputReader` | Reader 日志级别 | 同上 |
| `getevent -p` | 设备能力 | 只读 |
| `dumpsys input` | 输入状态 | 只读 |
| `input tap/swipe/keyevent` | 注入事件 | 需要权限，量产慎用 |
| Perfetto `input` 标签 | 时间线 | 有开销 |

> 以上开关只用于调试/台架；量产设备必须恢复默认，并在问题单里记录改动与回退方式。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把命令表再背一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼学习法循环 3 轮——第 1 轮讲给门外汉，第 2 轮讲给同事扛追问，第 3 轮讲给面试官并迁移到新场景。每轮都标出「卡壳点 → 回填源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | `adb` 基本命令；`getevent`、`dumpsys input`、`logcat` 能跑；知道输入分 EventHub/Reader/Dispatcher/App 四段 | 不看本文能说出「调试输入先确认有没有原始事件」 | 答不出先补 `ims/02`、`ims/03`、`ims/04` |
| 最近发展区（借力可学会） | `dumpsys input` 的 Dispatcher/Reader 段逐段读法（`FocusedApplications`/`FocusedWindows`/`TouchStates`/`PendingEvent`/`WaitQueue`/`RecentQueue`/`Device`/`KeyLayoutFile`/`KeyCharacterMap`/`Viewport`）、`getevent` 的 `EV_KEY`/`EV_ABS`/`EV_SYN` 与 `SYN_REPORT` 读法、四层定位、ANR 证据、注入失败排查、Perfetto `input`/`gfx` 标签 | 借助第 2、8 章的字段与命令锚点，拿到「无响应 / 偏移 / 按键错 / 延迟高」任一症状能给出四段取证链 | 先看 2.2/2.3/8.7/8.10 → 合上文档口述四段顺序与每段命令 → 只卡壳处回看对应节 |
| 超出当前区（暂不要求） | 驱动/固件实现细节、厂商私有输入设备与手势、新版 IMS 差异 | 知道它们属于驱动/厂商/版本边界，只要求给出排查入口 | 读第 6 章边界说明与 `ims/12_version_diff` |

**先行组织者（读前 30 秒）**：把 IMS 调试想成「三问定位法」——事件有没有进来（`getevent` / `Input Reader State`）→ 找到了谁（`FocusedWindows` / `TouchStates`）→ 有没有送到（`PendingEvent` / `WaitQueue` / Channel / App）。每问只对应一组字段和命令，证据按时间顺序对齐，不跳层。

**本专题 3 个代码/命令锚点（记住这 3 处，调试主线就散不了）**：
1. `InputManager.cpp` 行 156 的 `InputManager::dump`：依次 dump InputDispatcher、InputReader、EventHub。
2. `InputDispatcher.cpp` 行 6216 的 `InputDispatcher::dump`：`dumpDispatchStateLocked` + `dumpMonitors`。
3. `getevent -lt` 的原始字段（`EV_KEY` / `EV_ABS` / `EV_SYN`、`ABS_MT_POSITION_X/Y`、`SYN_REPORT`）与 `dumpsys input` 的 `Input Dispatcher State` / `Input Reader State` 两段。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借命令锚点起步）**：不用 `InputChannel`、`PendingEvent`、`ANR` 这些词，把「输入问题现场怎么抓证据」讲明白。

**我的 30 秒人话版**：
> 屏幕点了没反应，先别猜谁坏了。第一步，用 `getevent` 看硬件有没有把「按下、抬起、坐标」报给系统，而且要有完整的一帧结束标志才算数。第二步，用 `dumpsys input` 看系统认没认得这台设备、按键表和触摸参数加载的是哪个文件。第三步，看系统找到该接收 touch 的窗口了吗、事件是不是卡在等应用回话的队列里。第四步，看日志有没有连接断开、应用没响应的字样，再看崩溃栈文件里应用卡在哪。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| `dumpsys input` 到底输出了什么 | `InputManager.cpp` 行 156 的 `InputManager::dump` 依次 dump InputDispatcher、InputReader、EventHub；`InputDispatcher.cpp` 行 6216 的 `InputDispatcher::dump` 调 `dumpDispatchStateLocked` 与 `dumpMonitors` | 一条命令覆盖 Dispatch/Reader/EventHub 三段，不用分开找 |
| Dispatcher 段该看哪几个字段 | 2.2 表：`FocusedApplications`、`FocusedWindows`、`TouchStates` 看焦点与触摸；`RecentQueue`、`PendingEvent`、`InboundQueue`/`OutboundQueue`、`WaitQueue` 看堆积与超时 | `FocusedApplications` 是应用级焦点，派发看 `FocusedWindows` |
| `getevent` 怎么算一帧完整事件 | 8.3/2.3：`EV_KEY`/`EV_ABS`/`EV_SYN` 是事件类型，`ABS_MT_POSITION_X/Y` 是触摸坐标，有 `SYN_REPORT` 才是一帧完整事件 | 有坐标但没有 `SYN_REPORT` 说明这一帧还没收完 |
| 怎么确认是 ANR | 2.4 关键日志 `Waiting because no window has focus`、`Application is not responding`、`Dropping event because ...`、`channel '...' ~ Channel is unrecoverably broken`；配合 `dumpsys input` 的 `PendingEvent`/`WaitQueue` 与 `/data/anr` | 日志、队列字段、ANR 栈三样互相对照，不能只看一条 |

**本轮过关标准**：合上文档，能按 8.10 的现场取证清单前 6 项口述「命令 → 看什么 → 判断什么」，并能区分 `FocusedApplication` 与 `FocusedWindow`。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：为什么调试输入一定要先跑 `getevent`，直接看 `dumpsys input` 不行吗？
   - **答**：没有原始事件，后面的 Reader/Dispatcher 分析都是空的（1.2 节「如果 `getevent` 都没有事件，后面所有分析都是空的」）；`getevent` 有事件但 `dumpsys input` 无对应设备，则查 Reader 设备配置/权限（2.3 节）。先确认硬件/驱动/节点层，再谈 WMS/App。
   - **源码证据**：2.3 节读法；`EventHub.cpp` 对应的 EventHub 层是原始事件第一现场（详见 `ims/11_troubleshooting` 2.1）。
2. **追问**：`FocusedApplications` 和 `FocusedWindows` 有什么区别？哪个缺了会出现什么日志？
   - **答**：8.7 节明确 `FocusedApplications` 是应用级焦点、`FocusedWindows` 是窗口级焦点，派发看后者；只有应用级焦点没有窗口时会等待/无焦点窗口超时，关键日志 `Waiting because no window has focus`（2.4 节），Q5 也说明「有焦点应用但没有焦点窗口」也会 ANR。
   - **源码证据**：8.7 节 `dumpsys input` 输出逐段解析；2.4 节关键日志；Q5。
3. **追问**：触摸无响应，怎么按四层给出一条证据链？
   - **答**：Q1 与 8.1：`getevent -lt` 看 EventHub 是否有事件；`dumpsys input` 看 Reader 是否识别设备；看 Dispatcher `FocusedWindow`/`TouchStates` 是否有目标；看 App `InputChannel` 是否 broken；四层证据按时间顺序对齐，不要跳层。
   - **源码证据**：Q1；8.1 节案例一取证命令与判断；8.10 现场取证清单。
4. **追问**：点击坐标偏移，怎么区分是 Reader 还是 WMS？
   - **答**：Q2 与 8.2：`getevent` 的 ABS 坐标与屏幕比例是否一致；`dumpsys input` 的 `Viewport`/`Display` 与 `dumpsys window displays` 的 frame 对齐；原始坐标对、窗口位置错 → WMS，原始坐标就偏 → Reader/驱动；多屏/旋转时看 transform。
   - **源码证据**：2.6 节多屏/旋转坐标；Q2；8.2 节案例二命令。
5. **追问**：`input tap` 注入无效怎么查？和 `getevent` 看到的真实事件有何不同？
   - **答**：Q9：先看权限 `INJECT_EVENTS`、目标窗口/焦点，再看 `dumpsys input` 是否收到，注入坐标是否在窗口内；`input` 命令与 `InputManager.injectInputEvent` 是两条路径（加分项）。日志里还要看 `Dropping event because ...`（2.4 节）。
   - **源码证据**：2.5 节知识点五；Q9；2.4 节日志关键字。
6. **追问**：延迟高为什么要用 Perfetto 的 `input`/`gfx`/`view`/`binder_driver` 分段看？
   - **答**：8.8 节：先看 `input` 的 reader→dispatcher 时间，再看 `gfx/view` 的 App 处理时间，最后看 `binder_driver` 是否阻塞；Q7 强调不要只看端到端，要分段找瓶颈；8.12 也提示 Perfetto `input` 标签有开销，只用于调试。
   - **源码证据**：8.8 节 trace 标签表与读法；Q7；8.12 常用开关。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「跳过 `getevent` 直接看 `dumpsys`」→ 没有原始事件时 Dispatcher 分析无意义；先确认硬件层有事件。
- **反例 2**：「`FocusedApplication` 有就等于窗口有焦点」→ 错，两者不是一回事，派发看 `FocusedWindows`。
- **反例 3**：「`Channel is unrecoverably broken` 就是 App 卡」→ 先看 channel 状态：App 进程死亡、窗口销毁、fd 关闭、Binder 死亡都会导致；不能直接当主线程卡。
- **反例 4**：「长期开 `log.tag.InputDispatcher=DEBUG` 抓问题」→ DEBUG 有性能开销，只用于调试/台架，量产必须恢复默认。
- **反例 5**：「延迟高只看端到端一个数」→ 要按驱动→Reader→Dispatcher→Channel→App 分段，用 trace 对齐。
- **反例 6**：「一次同时改 keylayout 与窗口」→ 8.11 要求一次只改一层；回退时恢复 kl/kcm、关 DEBUG 日志、重启 inputflinger。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 能背命令却不知道 `dumpsys input` 每段看哪个字段 → 回看 2.2、8.7、8.10。
2. 说不出四层定位顺序与每层判据 → 回看 Q1、8.1、8.10。
3. 把 `input` 注入当真实事件、或把 `Channel broken` 当 App 主线程卡 → 回看 2.4、Q6、Q9。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清 IMS 调试法，并能把「四段取证 + 现场清单 + 最小复现回退」迁移到多屏、车机外接设备等新场景。

**三句话压缩版**：
1. **是什么**：IMS 调试是用 `getevent`、`dumpsys input`、`logcat`、`/data/anr` 与 Perfetto，把输入问题定位到 EventHub、InputReader、InputDispatcher、InputChannel/App 四段之一的取证方法。
2. **怎么走**：`getevent -lt` 看原始事件 → `dumpsys input` 的 `Input Reader State`/`Device` 看设备与映射、`Input Dispatcher State` 看 `FocusedWindows`/`TouchStates`/`PendingEvent`/`WaitQueue` → `logcat -s InputDispatcher InputReader` 看 `Channel is unrecoverably broken` 等关键字 → `/data/anr` 与 Perfetto `input`/`gfx` 收口。
3. **为什么/边界**：先硬件后软件、一次只改一层、证据按时间对齐；驱动/固件、厂商私有设备、新版 IMS 差异属于边界外（新版见 `ims/12_version_diff`）。

**口述版板书（不看源码，在纸上按顺序画）**：
- 从左到右画四段「EventHub → InputReader → InputDispatcher → InputChannel/App」；在每段下方写一条命令：`getevent -lt`、`dumpsys input | grep -A30 "Input Reader State\|Device"`、`dumpsys input | grep -A20 "FocusedWindow"`、`logcat -s InputDispatcher InputReader`；底部画 8.10 的 8 项现场取证清单顺序，并标「先 `getevent`，后 `dumpsys`」。

**迁移题（换场景仍用同一框架）**：
- 问题：多屏或旋转后触摸错位，怎样复用这套调试步骤？
- 参考思路：同——仍先 `getevent -lt` 确认原始 ABS 坐标是否与屏幕比例一致，再看 `dumpsys input` 的 `Viewport`/`Display` 与 `dumpsys window displays` 的 `Display:` frame 是否对齐；不同——要额外判断多屏/旋转的 transform 是否应用、虚拟屏/投屏的输入映射是单独一条链（Q10 加分项），区分 Reader 坐标与 WMS 窗口坐标后再决定改 IDC/驱动还是查 WMS transform。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，按顺序写出 `dumpsys input` 三个大段（Dispatcher/Reader/EventHub）里要看的字段，以及每个字段异常时对应哪一层。
2. 给定「触摸无响应」「点击偏移」「按键映射错乱」三个症状，各写出 `getevent`、`dumpsys input`、`dumpsys window` 该看什么与判断结论。
3. 说出 `getevent` 中 `EV_KEY`/`EV_ABS`/`EV_SYN`、`SYN_REPORT`、`ABS_MT_POSITION_X/Y` 的含义，并说明为什么没有 `SYN_REPORT` 不算完整一帧。

**回到原文补课路径**：
- 命令与字段：回看 2.2、2.3、8.4、8.7。
- 四层定位与案例：回看第 3 章、Q1、8.1-8.3、8.10。
- ANR/Channel/注入：回看 2.4、2.5、Q4-Q6、Q9。
- 时间线与回退：回看 8.8、8.11、8.12 与 `perf_debug/02_tools`。
