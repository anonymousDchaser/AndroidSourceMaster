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
