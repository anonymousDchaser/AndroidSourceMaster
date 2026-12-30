# 黑屏、绿屏与层级错乱 Top10 案例（功能 04）

> 导航：[总目录](../../README.md) · [性能调试](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`WindowManagerService.java`、`RootWindowContainer.java`、`WindowState.java`、`SurfaceFlinger.cpp`、`BufferQueueProducer/Consumer.cpp`、`BufferLayerConsumer.cpp`、`HWC2.cpp`、`HWComposer.cpp`。
> 一句话摘要：显示异常的本质是「窗口树、Surface、Buffer、合成、上屏」五段契约里某一段没对上；先用 WinScope 看结构，再用 Perfetto 看时间，最后用 dumpsys/logcat 看状态与错误码。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

显示异常可以分成五类：

| 类别 | 典型现象 | 第一嫌疑层 |
|---|---|---|
| 无内容 | 黑屏、白屏、透明 | App/Surface/合成 |
| 内容错 | 绿屏、花屏、条纹、颜色错 | 格式/stride/fence |
| 层级错 | Dialog 被盖、浮层在下面、Z 序乱 | WMS Layer/Transaction |
| 时序错 | 闪烁、撕裂、冻帧 | fence/VSync/present |
| 安全错 | secure/DRM 黑块、截屏黑 | secure layer/虚拟屏 |

### 1.2 为什么（Why）——为什么三工具联合

1. **WinScope**：看窗口树、Layer 树、Transaction、可见性、Z 序、Transition。
2. **Perfetto**：看 queue/acquire/composite/present 的时间与 fence。
3. **dumpsys/logcat**：看 buffer 槽位、format、composition type、display power、HWC 错误。

单看 WinScope 会看到「Layer 在」，但不知道有没有 buffer；单看 dumpsys 会看到「有 buffer」，但不知道 Layer 是否被盖住。

### 1.3 怎么做（How）

五步：

1. 固定现象与操作，记录 display id、Surface 名、包名、时间点。
2. 抓 WinScope + Perfetto + dumpsys/logcat。
3. 按「窗口树 → Layer → Buffer → 合成 → 上屏」逐段排除。
4. 找到第一段不满足契约的地方。
5. 修复后同场景复测。

### 1.4 五段契约图

```mermaid
graph LR
    WMS["WMS 窗口树与可见性"]
    SC["SurfaceControl 与 Layer"]
    BQ["BufferQueue 与 fence"]
    SF["SF commit 与 composite"]
    HWC["HWC validate 与 present"]
    PANEL["面板"]
    WMS --> SC --> BQ --> SF --> HWC --> PANEL
```

**评述**：任何一段断了，最终都表现为「屏幕不对」；排障的关键是找到**第一段**断点。

---

## 2. 核心代码剖析

### 2.1 知识点一：addWindow 的失败分支

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 1480（实测）
public int addWindow(Session session, IWindow client, LayoutParams attrs, int viewVisibility,
        int displayId, int requestUserId, InsetsVisibilitiesRequested insetsVisibilities,
        InputChannel outInputChannel, InsetsState outInsetsState,
        InsetsSourceControl[] outActiveControls, Rect outAttachedFrame,
        float[] outSizeCompatScale) { ... }
```

**描述**：`addWindow` 校验 token、类型、权限、display，创建 `WindowState` 并挂到 `DisplayContent`/`WindowToken`。

**排障**：`BAD_TOKEN`、`ADD_NOT_APP_TOKEN`、`PERMISSION_DENIED`、`INVALID_DISPLAY` 都会导致窗口不显示；`dumpsys window tokens` 看 token，`dumpsys display` 看 display。

### 2.2 知识点二：窗口树与 Surface 生命周期

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowState.java 行 278 / 1297（实测）
public class WindowState extends WindowContainer<WindowState> implements ... { ... } // 行 278
void attach() { ... }                                                              // 行 1297
// frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java 行 785 / 796 / 1002
void performSurfacePlacement() { ... }                                             // 行 785
void performSurfacePlacementNoTrace() { ... }                                      // 行 796
private void applySurfaceChangesTransaction() { ... }                              // 行 1002
```

**描述**：`performSurfacePlacement` 遍历窗口树，计算 frame/层级/可见性，`applySurfaceChangesTransaction` 把变化写进 SurfaceControl 事务。

**排障**：窗口在 `dumpsys window` 里但黑屏，先看 `mHasSurface`、SurfaceControl 是否存在，再看 Layer 是否有 buffer。

### 2.3 知识点三：BufferQueue 的 queue/acquire/release

```cpp
// frameworks/native/libs/gui/BufferQueueProducer.cpp 行 454 / 882（实测）
status_t BufferQueueProducer::dequeueBuffer(...);
status_t BufferQueueProducer::queueBuffer(...);
// frameworks/native/libs/gui/BufferQueueConsumer.cpp 行 78 / 442（实测）
status_t BufferQueueConsumer::acquireBuffer(...);
status_t BufferQueueConsumer::releaseBuffer(...);
```

**描述**：生产者 queue、消费者 acquire/release；槽位耗尽会卡住生产者。

**排障**：绿屏/花屏先看 format/stride；黑屏先看有没有 queue；冻帧先看 release。

### 2.4 知识点四：SF latch 与 fence

```cpp
// frameworks/native/services/surfaceflinger/BufferLayerConsumer.cpp 行 115 / 214（实测）
status_t BufferLayerConsumer::updateTexImage(...);
status_t BufferLayerConsumer::acquireBufferLocked(...);
```

**描述**：SF 作为消费者 latch 最新 buffer；acquire fence 未 signal，latch 就会等。

**排障**：Perfetto 看 `acquireBuffer`/`updateTexImage` 的等待；dumpsys 看 buffer 状态。

### 2.5 知识点五：HWC validate/present

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWC2.cpp 行 543 / 417（实测）
auto intError = mComposer.validateDisplay(...); // 行 543
auto intError = mComposer.presentDisplay(...);  // 行 417
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp 行 516（实测）
status_t HWComposer::presentAndGetReleaseFences(...);
```

**描述**：validate 决定 device/client 合成；present 提交并返回 fence。

**排障**：`dumpsys SurfaceFlinger` 看 composition type；HWC 日志看 `BAD_*`；present fence 不 signal → 冻帧/黑屏。

### 2.6 知识点六：Layer 的 Z 序与父子关系

WinScope 的 Layers 轨道直接展示 `SurfaceControl` 树；Z 序由 `setLayer`、父子关系、`setRelativeLayer` 决定。层级错乱时，先看：

- 目标 Layer 的 parent 是否是预期窗口；
- `setLayer` 是否被动画/系统窗口临时改过；
- 是否有 `TrustedOverlay`/`addTrustedOverlay`（`WindowContainer.java:3902`）插到更高层。

### 2.7 知识点七：五段契约排查表

| 段 | 检查点 | 命令/工具 | 正常表现 | 异常表现 |
|---|---|---|---|---|
| 窗口树 | 窗口是否存在、可见、Z 序 | `dumpsys window`、WinScope | 目标窗口在树中且 visible | 窗口缺失/不可见/被盖 |
| Layer | SurfaceControl 是否存在、父子关系 | WinScope Layers | Layer 在预期 parent 下 | Layer 缺失/挂错父 |
| Buffer | 是否有新 buffer、槽位 | `dumpsys SurfaceFlinger`、Perfetto | 每帧 queue/acquire | 无 buffer/槽位耗尽 |
| 合成 | device/client、validate 结果 | `dumpsys SurfaceFlinger`、HWC 日志 | 按预期合成 | 大量回退/validate 失败 |
| 上屏 | present fence、display power | `--latency`、`dumpsys display` | present 按时 | present 超时/黑屏 |

### 2.8 知识点八：常见错误码与日志关键字

| 关键字 | 所属层 | 含义 | 处理 |
|---|---|---|---|
| `BAD_TOKEN` | WMS | token 失效/Activity 已销毁 | 查窗口生命周期 |
| `ADD_NOT_APP_TOKEN` | WMS | 子窗口缺父 token | 检查 LayoutParams.token |
| `PERMISSION_DENIED` | WMS | 系统窗口权限不足 | 检查权限/类型 |
| `INVALID_DISPLAY` | WMS | displayId 不存在 | `dumpsys display` |
| `dequeueBuffer timed out` | BufferQueue | 槽位耗尽 | 查消费者 release |
| `acquireBuffer` 长等待 | SF | 生产者没 queue/fence 未 signal | 查 App/fence |
| `validateDisplay` 返回 `BAD_*` | HWC | 配置不合法 | 查格式/缩放/plane |
| `presentDisplay` 超时 | HWC/显示 | 面板/DSI/DP 链路 | 查 HWC vendor 日志 |
| `secure` + 黑块 | secure layer | 受保护内容不可捕获 | 确认是否设计行为 |

### 2.9 知识点九：日志取证清单

| 证据 | 命令/路径 | 看什么 |
|---|---|---|
| 窗口状态 | `dumpsys window windows` | 目标窗口是否存在、visible、mHasSurface |
| Token | `dumpsys window tokens` | token 是否有效、父子关系 |
| Layer | `dumpsys SurfaceFlinger` | Layer 是否存在、format、composition type |
| Buffer | `dumpsys SurfaceFlinger` | buffer 槽位、fence、queued 数 |
| present | `dumpsys SurfaceFlinger --latency <Surface>` | queue/acquire/present 时间 |
| display | `dumpsys display` | display power、状态、虚拟屏 |
| 输入 | `dumpsys input` | 焦点窗口与 InputChannel |
| 日志 | `logcat -b all` | `BAD_TOKEN`、`dequeueBuffer`、`presentDisplay` |
| trace | `/data/misc/wmtrace/wm_trace.winscope` | 结构/事务/Transition |
| tombstone | `/data/tombstones/` | SF/HWC crash 栈 |

### 2.10 知识点十：三类「看起来像黑屏」的区分

| 类型 | 特征 | 证据 |
|---|---|---|
| 真无内容 | Layer 无 buffer 或不可见 | WinScope、dumpsys |
| 有内容但全黑 | buffer 内容黑/亮度 0 | 截屏、format |
| 有内容但没上屏 | present 失败/背光关 | present fence、display power |

---

## 3. 执行流程与故障定位（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as App
    participant WMS as WMS
    participant SF as SurfaceFlinger
    participant HWC as HWC
    participant PANEL as 面板
    APP->>WMS: addWindow 与 relayout
    WMS->>SF: SurfaceControl 事务
    APP->>SF: queueBuffer
    SF->>SF: latch 与 composite
    SF->>HWC: validate 与 present
    HWC-->>PANEL: 扫描输出
    Note over APP,PANEL: 任一段失败即表现为黑屏 花屏 或 层级错
```

---

## 4. 典型故障 Top 10 与排查答案

### Q1. 黑屏但有声音/触摸正常，怎么查？
**常考厂商**：车厂 / 电视
**考点**：显示链路分层
**答案**：
- WinScope：看目标 Layer 是否存在、可见、Z 序是否被盖。
- Perfetto：看 `queueBuffer`/`composite`/`present` 是否有活动。
- dumpsys：`dumpsys SurfaceFlinger` 看 display power、composition type；`dumpsys window` 看窗口可见性。
- 根因：无 buffer、Layer 不可见、HWC present 失败、背光/DSI 链路。
- 处理：按五段契约逐段排除。
- 验证：同场景点亮。

### Q2. 白屏/闪白，starting window 什么时候该移除？
**常考厂商**：手机厂
**考点**：starting window 生命周期
**答案**：
- WinScope：看 StartingWindow 与目标窗口的可见性切换。
- Perfetto：看 `addStartingWindow`/`removeStartingWindow` 与首帧时间。
- dumpsys：`dumpsys window` 看 `mStartingWindow`。
- 根因：首帧慢、starting window 移除过早/过晚、主题背景色。
- 处理：优化首帧、正确 remove、避免白底主题。
- 验证：冷启动无闪白。

### Q3. 绿屏/花屏/条纹，格式/stride/fence 怎么区分？
**常考厂商**：MTK / 车厂
**考点**：像素格式
**答案**：
- dumpsys：`dumpsys SurfaceFlinger` 看 format、dataSpace；gralloc 日志看 stride。
- WinScope：看 Layer 的 buffer 格式与 crop。
- Perfetto：看 acquire/release fence 是否按时。
- 根因：NV12/NV21、RGB/BGR、10bit/8bit、stride 未对齐、fence 未等。
- 处理：统一格式与 stride；PRIVATE 不要按 YUV 解读。
- 验证：纯色/渐变测试图。

### Q4. 层级错乱（Dialog 被盖/浮层在下面），怎么定位？
**常考厂商**：小米 / OPPO
**考点**：Z 序
**答案**：
- WinScope：Layers 轨道看父子与 `setLayer` 顺序；WindowManager 轨道看窗口层级。
- Perfetto：看 relayout/Transaction 是否在动画后被覆盖。
- dumpsys：`dumpsys window` 看窗口顺序与 type。
- 根因：setLayer 被覆盖、父子关系错、TrustedOverlay、动画未收尾。
- 处理：统一层级策略、动画结束再改、避免多模块同时 setLayer。
- 验证：反复打开/关闭。

### Q5. 窗口在但 Surface 没 buffer，怎么查？
**常考厂商**：车厂 / 方案商
**考点**：Surface 生命周期
**答案**：
- WinScope：看 Layer 是否存在、是否有 buffer、可见性。
- Perfetto：看 App 是否调用 `queueBuffer`；`dequeueBuffer` 是否卡。
- dumpsys：`dumpsys window` 看 `mHasSurface`；`dumpsys SurfaceFlinger` 看 buffer 状态。
- 根因：App 没绘制、Surface 创建失败、BufferQueue 卡死。
- 处理：查 App 绘制线程、Surface 创建、BufferQueue 背压。
- 验证：Layer 有 buffer。

### Q6. acquire/release fence 超时意味着什么？
**常考厂商**：华为 / 车厂
**考点**：fence 语义
**答案**：
- Perfetto：看 fence 时间线与 GPU/HWC 完成时间。
- dumpsys：`dumpsys SurfaceFlinger` 看 buffer 与 fence 状态。
- WinScope：看 Layer 是否一直等待。
- 根因：GPU 未完成、HWC 未 present、fence fd 泄漏。
- 处理：查 GPU/HWC、释放 fence、避免长时间持有。
- 验证：fence signal 时间恢复正常。

### Q7. HWC 回退 Client 合成，为什么画面会异常？
**常考厂商**：MTK / 高通
**考点**：合成策略
**答案**：
- dumpsys：`dumpsys SurfaceFlinger` 看 composition type 与 layer 数。
- Perfetto：看 RenderEngine/GPU 合成时间。
- WinScope：看 Layer 格式/缩放/secure。
- 根因：plane 不足、格式/缩放不支持、secure。
- 处理：减少 Layer、改格式/缩放、检查 HWC 能力。
- 验证：CLIENT 层数下降。

### Q8. 虚拟屏/录屏黑屏或花屏，怎么查？
**常考厂商**：车厂 / 会议
**考点**：VirtualDisplay
**答案**：
- WinScope：看 virtual display 的 Layer 与 output surface。
- Perfetto：看虚拟屏 composite 与编码输入。
- dumpsys：`dumpsys display`、`dumpsys SurfaceFlinger` 看 virtual display。
- 根因：output surface 错、格式不支持、consumer 不 release、secure 过滤。
- 处理：检查 VirtualDisplay 参数、编码器格式、secure 策略。
- 验证：录屏可播放。

### Q9. secure/DRM 内容黑块，怎么区分正常与异常？
**常考厂商**：车厂 / 内容厂
**考点**：secure layer
**答案**：
- WinScope：看 Layer 是否 secure、是否进入虚拟屏。
- dumpsys：`dumpsys SurfaceFlinger` 看 secure 属性；`dumpsys media.drm` 看 DRM。
- Perfetto：看 secure 路径是否走 HWC。
- 根因：secure layer 禁止截屏/虚拟屏，属正常；异常是 HWC 不支持 secure。
- 处理：确认产品策略；HWC 能力不足时回退。
- 验证：主屏正常、录屏黑块符合预期。

### Q10. SF/HWC crash 后冻屏，怎么取证？
**常考厂商**：车厂 / 方案商
**考点**：crash 取证
**答案**：
- logcat：`surfaceflinger`/` composer` tombstone；`dumpsys SurfaceFlinger` 最后状态。
- `/data/tombstones/`：backtrace、HWC 调用栈。
- Perfetto：crash 前最后几帧的 present/fence。
- 根因：HWC 非法调用、buffer/fence 生命周期、锁竞争。
- 处理：保 tombstone、复现、修 HAL/SF。
- 验证：压测无 crash。

---

## 5. 新手阅读指引

#### 第 1 步：先分清五段契约
- **读什么**：本文 1.4、2.1-2.5。
- **为什么读**：不分层就会乱查。
- **答案要点**：窗口树 → Layer → Buffer → 合成 → 上屏。
- **自测问题**：窗口在但黑屏，先看哪两处？

#### 第 2 步：学会抓三份证据
- **读什么**：`perf_debug/02_tools`、本文第 3 章。
- **为什么读**：结构/时间/状态缺一不可。
- **答案要点**：WinScope 看 Layer，Perfetto 看 fence，dumpsys 看状态。
- **自测问题**：绿屏先看 format 还是 fence？

#### 第 3 步：按案例练手
- **读什么**：Q1-Q10。
- **答案要点**：先找第一段断点，再修。
- **自测问题**：Q5 和 Q6 的区别是什么？

#### 动手验证
```bash
adb shell dumpsys window windows
adb shell dumpsys window tokens
adb shell dumpsys SurfaceFlinger
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell wm tracing start / stop
```

---

## 6. 边界说明

- 深入：WMS 窗口树、SurfaceControl、BufferQueue、SF latch、HWC validate/present。
- 简要：GPU 驱动、面板时序、厂商 HWC 实现只给观测点。
- 不做：不把单个案例根因套到所有项目；不编造错误码。

**常见误判对照**：

| 误判 | 实际情况 | 正确做法 |
|---|---|---|
| Layer 在 = 有画面 | Layer 可能无 buffer/不可见 | 查 buffer 与可见性 |
| 黑屏 = SF 问题 | 可能 display power/背光 | 先看 dumpsys display |
| 绿屏 = 格式错 | 可能 fence/stride | 三样都查 |
| 层级错 = WMS bug | 可能 App setLayer 覆盖 | WinScope 看事务 |
| secure 黑块 = 异常 | 可能是设计 | 查 secure 策略 |

**取证顺序**：先 `dumpsys window` 确认窗口在不在 → WinScope 确认 Layer 在不在 → `dumpsys SurfaceFlinger` 确认 buffer 有没有 → Perfetto 确认 composite/present 有没有 → 最后查 display/背光。任何一步缺失，都不要跳到下一步。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    WMS["WMS 窗口树"]
    SC["SurfaceControl 与 Layer"]
    BQ["BufferQueue"]
    SF["SurfaceFlinger"]
    HWC["HWC"]
    PANEL["面板"]
    WMS --> SC --> BQ --> SF --> HWC --> PANEL
```

| 模块 | 交互点 | 关键类 | 业务 |
|---|---|---|---|
| WMS | addWindow/relayout | `WindowManagerService`、`WindowState` | 窗口与可见性 |
| SurfaceControl | Layer/Transaction | `SurfaceControl.java` | 层级与属性 |
| BufferQueue | queue/acquire/release | `BufferQueue*.cpp` | 帧传递 |
| SF | latch/composite | `BufferLayerConsumer`、`SurfaceFlinger` | 合成 |
| HWC | validate/present | `HWC2`、`HWComposer` | 上屏 |

---

## 8. 教学专家补充

### 8.1 易错点

1. **看到 Layer 就以为有画面**：Layer 可能没有 buffer。
2. **看到黑屏就换 HWC**：先确认 display power/背光/Layer 可见性。
3. **绿屏一律当格式问题**：也可能是 fence 或 stride。
4. **层级错乱只看 dumpsys**：WinScope 的 Layer 树更直观。

### 8.2 调试入口

```bash
adb shell dumpsys window
adb shell dumpsys SurfaceFlinger
adb shell dumpsys display
adb shell wm tracing start / stop
adb shell wm logging enable-text WM_DEBUG_STARTING_WINDOW
```

### 8.3 版本差异

Android 14/15/16 的 WMS/SF/HWC 变化见 `wms/15_version_diff`、`sf/10_version_diff`、`hwc/10_version_diff`；工具与字段以目标版本为准。

### 8.4 面试陷阱

- **陷阱**：「黑屏就是 SF 的问题」。正确回答：先分五段。
- **陷阱**：「secure 黑块是 bug」。正确回答：可能是设计。
- **高分思路**：先讲五段契约，再讲三工具证据，最后讲第一段断点。

### 8.5 五段契约自测表

| 段 | 自测问题 | 答不上来就回读 |
|---|---|---|
| 窗口树 | 窗口在不在？visible？Z 序？ | 2.1、Q4 |
| Layer | SurfaceControl 在不在？parent 对不对？ | 2.2、Q4 |
| Buffer | 有没有新 buffer？槽位满没满？ | 2.3、Q5、Q6 |
| 合成 | device 还是 client？validate 成功吗？ | 2.5、Q7 |
| 上屏 | present 成功吗？fence signal 吗？ | 2.5、Q10 |

### 8.6 一句话总结

显示异常排查 = **先找第一段断点，再谈修复**；没有断点的「全链路优化」多半是浪费。

把五段契约表打印出来贴在工位，每次排障按顺序打勾；打勾的过程就是排除法的过程。

### 8.7 延伸阅读

- 工具命令与 WinScope 用法：`perf_debug/02_tools`。
- 流畅性 Top10：`perf_debug/03_jank_cases`。
- 名词解释：`perf_debug/05_glossary`。
- 版本差异：`wms/15_version_diff`、`sf/10_version_diff`、`hwc/10_version_diff`。

把本文与排障手册配合使用：排障手册给症状，本文给五段契约与三工具证据。

排障时先问自己：我现在缺的是结构、时间还是状态？缺什么抓什么。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 本节不新增案例，而是把「背下五段契约」变成「会找第一段断点」：先用最近发展区（ZPD）定位缺的脚手架，再做费曼三轮——第 1 轮讲给门外汉、第 2 轮讲给同事扛追问、第 3 轮讲给面试官并迁移到新场景。每轮都要能落到「源码证据」。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 黑屏是屏幕没内容；窗口有 Surface、画面有 Layer；dumpsys 能看当前状态 | 不看本文能说出「窗口在、Layer 在、buffer 在」是三件不同的事 | 答不出先补 1.1 分类表与 `sf/02_display_pipeline` |
| 最近发展区（借力可学会） | 五段契约「窗口树 → Layer → Buffer → 合成 → 上屏」、`addWindow` 失败码、`RootWindowContainer.performSurfacePlacement`、BufferQueue 四步、`BufferLayerConsumer` latch、HWC `validateDisplay`/`presentDisplay`、Z 序与 `addTrustedOverlay`、错误码与日志关键字 | 借 2.1-2.10 的源码锚点与五段契约表，能对任一显示异常指出第一段断点并给出下一条命令 | 先看 2.7 契约表 → 合上文档口述五段 → 只卡壳处回看对应源码行 |
| 超出当前区（暂不要求） | GPU 驱动、面板时序、DSI/DP 链路、厂商 HWC 实现、DRM 内部策略 | 知道它们属于观测点之外的边界即可 | 读第 6 章边界说明；后续看 `hwc/` 与 `sf/10_version_diff` |

**先行组织者（读前 30 秒）**：把一帧画面想成一条「五节传送带」：WMS 窗口树决定「谁该在屏幕上」，SurfaceControl/Layer 决定「挂在谁的下面、Z 多少」，BufferQueue 决定「有没有新画面」，SF 决定「什么时候 latch 并合成」，HWC 决定「什么时候真正送上屏」。排障就是顺着传送带找第一段掉链子的地方，别跳过任何一节。

**本专题 3 个源码锚点（记住这 3 处，五段就有落点）**：
1. `WindowManagerService.java:1480` 的 `addWindow`：校验 token/类型/权限/display，失败返回 `BAD_TOKEN`、`ADD_NOT_APP_TOKEN`、`PERMISSION_DENIED`、`INVALID_DISPLAY`。
2. `RootWindowContainer.java:785` / `:1002` 的 `performSurfacePlacement` 与 `applySurfaceChangesTransaction`：遍历窗口树并写 SurfaceControl 事务。
3. `BufferLayerConsumer.cpp:115` / `:214` 的 `updateTexImage` / `acquireBufferLocked`：SF 作为消费者 latch 最新 buffer，acquire fence 未 signal 就会等。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借五段契约起步）**：不用 `SurfaceControl`、`fence`、`validateDisplay` 这些词，把「黑屏/花屏/层级乱该按什么顺序查」讲明白。

**我的 30 秒人话版**：
> 屏幕要出画面，要过五道关：第一，窗口有没有被系统认下来并设成可见；第二，这个窗口对应的图层是不是挂在正确的位置和高度；第三，图层里有没有一块新画好的画面；第四，合成器是不是把这层拼进了整屏；第五，硬件是不是真的把它送上了屏。黑屏、绿屏、层级乱，都是这五道关里某一道没对上。查的时候从第一关开始，缺什么补什么，找到第一处断点，别一上来就换硬件。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 窗口怎么才算「被系统认下来」 | `WindowManagerService.java:1480` 的 `addWindow` 与 2.8 节的 `BAD_TOKEN`/`ADD_NOT_APP_TOKEN`/`PERMISSION_DENIED`/`INVALID_DISPLAY` | 先看 `dumpsys window windows` 里目标窗口在不在、`mViewVisibility`/`mHasSurface` 是多少 |
| 图层为什么可能没画面 | `BufferQueueProducer.cpp:454/882`（`dequeueBuffer`/`queueBuffer`）与 `BufferLayerConsumer.cpp:115/214`（`updateTexImage`/`acquireBufferLocked`） | 窗口在、Layer 在，也要看 Layer 有没有新 buffer 以及 acquire fence 是否 signal |
| 怎么知道是哪一层没合成 | `HWC2.cpp:543` 的 `validateDisplay`、`:417` 的 `presentDisplay`，配合 `dumpsys SurfaceFlinger` 的 composition type | 看是 DEVICE 还是 CLIENT、validate 是否返回 `BAD_*`、present fence 是否 signal |

**本轮过关标准**：合上文档，能用「五关传送带」讲清窗口树、Layer、Buffer、合成、上屏各自负责什么，并说出「Layer 在为什么还可能黑屏」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：`dumpsys window` 里窗口在、`mHasSurface=true`，为什么还是黑屏？
   - **答**：窗口与 Surface 只说明第一、二段在；还要看 Layer 是否有 buffer、是否可见、是否被盖、合成类型与 present。`dumpsys SurfaceFlinger` 看 `buffer=0x0` 或 composition type，Perfetto 看 `queueBuffer`/`composite`/`present` 有没有活动。
   - **源码证据**：2.2 节 `WindowState.java:278/1297`、2.3 节 `BufferQueueProducer.cpp:454/882`、2.4 节 `BufferLayerConsumer.cpp:115/214`、Q5。
2. **追问**：绿屏/花屏怎么区分是格式、stride 还是 fence 问题？
   - **答**：三者都查：`dumpsys SurfaceFlinger` 看 format/dataSpace，gralloc 日志看 stride，Perfetto 看 acquire/release fence 是否按时；WinScope 看 Layer 的 buffer 格式与 crop。常见根因是 NV12/NV21、RGB/BGR、10bit/8bit、stride 未对齐、fence 未等；PRIVATE 不要按 YUV 解读。
   - **源码证据**：2.8 节错误码表、Q3、2.4 节 latch 与 fence 说明。
3. **追问**：层级错乱（Dialog 被盖/浮层在下面）应该看哪里？
   - **答**：WinScope 的 Layers 轨道看父子关系与 `setLayer` 顺序，WindowManager 轨道看窗口层级；dumpsys window 看窗口顺序与 type。常见根因是 `setLayer` 被覆盖、父子关系错、`TrustedOverlay`/`addTrustedOverlay`（`WindowContainer.java:3902`）、动画未收尾。
   - **源码证据**：2.6 节 Layer Z 序与父子关系、Q4、2.8 节。
4. **追问**：`dequeueBuffer timed out` 与 `acquireBuffer` 长等待分别说明什么？
   - **答**：`dequeueBuffer timed out` 属 BufferQueue 层，槽位耗尽，查消费者 release；`acquireBuffer` 长等待属 SF 层，生产者没 queue 或 fence 未 signal，查 App/fence。
   - **源码证据**：2.8 节错误码表两条对应行、2.3 节四步、Q6。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「Layer 在 = 有画面」→ 错。Layer 可能无 buffer、不可见、被盖、未合成或 present 失败（第 6 章误判对照、Q5）。
- **反例 2**：「黑屏就是 SF 的问题」→ 错。可能是 display power/背光、窗口不可见或没 buffer，先按五段顺序查（6 章误判对照、8.4 面试陷阱）。
- **反例 3**：「绿屏一律当格式问题」→ 错。也可能是 fence 或 stride（8.1 节易错点 3）。
- **反例 4**：「secure/DRM 内容黑块就是 bug」→ 错。secure layer 默认不能被截屏/录屏/虚拟屏捕获，属设计行为；异常是 HWC 不支持 secure（Q9、8.4 面试陷阱）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出五段顺序「窗口树 → Layer → Buffer → 合成 → 上屏」→ 回看 1.4、2.7、8.5 自测表。
2. 把 WMS 的 `BAD_TOKEN`/`ADD_NOT_APP_TOKEN`/`PERMISSION_DENIED`/`INVALID_DISPLAY` 与 HWC 的 `BAD_*` 混在一起 → 回看 2.8 错误码表的「所属层」列。
3. 遇到黑屏直接跳去查 HWC，不给 `dumpsys window`/`dumpsys SurfaceFlinger` 证据 → 回看第 6 章取证顺序。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能把五段契约迁移到「录屏黑屏/花屏」或「白屏闪白」等新场景。

**三句话压缩版**：
1. **是什么**：显示异常排查 = 顺着「窗口树 → Layer → Buffer → 合成 → 上屏」五段契约找第一段断点；任何一段失败都表现为屏幕不对。
2. **怎么走**：`dumpsys window windows` 看窗口与 `mHasSurface` → WinScope Layers 看 Layer 与 Z 序 → `dumpsys SurfaceFlinger` 看 buffer/format/composition type → Perfetto 看 `queueBuffer`/`acquireBuffer`/`composite`/`present` → `dumpsys display` 看 display power 与链路。
3. **为什么/边界**：五段契约把结构、数据、时间、硬件分开查；GPU 驱动、面板时序、厂商 HWC 属边界；`addTrustedOverlay`（`WindowContainer.java:3902`）与 secure 策略是常见误判点。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画五节传送带，依次标 `WMS 窗口树`（`addWindow 1480`、`performSurfacePlacement 785`）→ `SurfaceControl/Layer`（`setLayer`、`reparent`）→ `BufferQueue`（`dequeue 454`/`queue 882`、`acquire 78`/`release 442`）→ `SF`（`updateTexImage 115`、`acquireBufferLocked 214`）→ `HWC`（`validateDisplay 543`、`presentDisplay 417`）→ `Panel`；在每节下面写「正常表现 / 异常表现」两行，并用红线标出第一段断点。

**迁移题（换场景仍用同一框架）**：
- 问题：虚拟屏/录屏黑屏或花屏，如何沿用五段契约排查？
- 参考思路：同——仍按五段顺序找断点，先确认虚拟屏的 Layer 与 output surface 存在，再看 buffer 与 format，再看 SF composite 与编码输入；不同——第五段从物理面板换成虚拟屏的 output surface 与编码器，常见根因是 output surface 错、格式不支持、consumer 不 release、secure 过滤。
- **参考思路的正确性提示**：WinScope、`dumpsys display`/`dumpsys SurfaceFlinger` 可给出 virtual display 与 Layer 状态（Q8）；具体 VirtualDisplay 参数与编码器行为需按项目实现核验。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出五段契约并写出每段对应的检查命令与一个正常/异常表现（对照 2.7 表）。
2. 给定「黑屏但有声音/触摸正常」，按五段顺序写出前四条排查命令与可能的四条根因（Q1）。
3. 给定「Dialog 被盖」，说明用 WinScope Layers 与 `dumpsys window` 分别看什么，并指认一个容易误判为 WMS bug 的情况（Q4、6 章误判对照）。

**回到原文补课路径**：
- 五段契约与核心代码：回看 1.4、2.1-2.6。
- 错误码与日志关键字：回看 2.8、2.9。
- 三类「看起来像黑屏」的区分：回看 2.10。
- 案例与取证顺序：回看第 4 章 Q1-Q10、第 6 章；工具用法回看 `perf_debug/02_tools`。
