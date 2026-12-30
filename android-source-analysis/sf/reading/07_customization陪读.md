# SurfaceFlinger 深度定制实战 · 源码陪读

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[SurfaceFlinger 深度定制实战](../07_customization/SurfaceFlinger深度定制实战.md)
> 前置知识：已读完 `01`–`06`（尤其 01 的数据/控制两条链路、03 的 VSync、05 的合成协商、06 的分段）；能看懂 C++/Java 方法签名；不需要真的改过厂商源码。
> 预计时长：80–100 分钟（5 个 Stage + 对照 2 个 demo + 一轮验证命令）。
> 源码基线：AOSP 源码根目录（Android 13 / TP1A；含 MTK 厂商宏，定制时务必先确认宏是否被打开）。
> 陪读定位：这是「读码路线 + 提问脚本」，不是把专题的 10 个案例缩写成清单。路线固定为：**先读官方实现 → 再读定制 hook → 再对照 demo 代码 → 再验证命令**。

---

## 0. 先建立地图：五个面向 → 真实源码锚点

| 定制面（专题 1.4） | 官方实现锚点（先读） | 定制 hook（再读） | 对照 demo（最后读） |
|---|---|---|---|
| 图层管理 | `SurfaceFlinger.cpp:2343`（commit）、`5659`（createLayer） | `SurfaceControl.java:1192/2793/3068`、`WindowState.java:5828` | `sf/demos/01_watermark/全局水印完整Demo.md` |
| 合成策略 | `SurfaceFlinger.cpp:2630`（composite）、`2727`（present） | `SurfaceFlinger.cpp:2688`（force client）、`HWComposer.cpp:395` | `sf/demos/05_screenoff_energysave/灭屏省电Demo.md` |
| VSync 调度 | `MessageQueue.cpp:39/51`、`Choreographer.java:290` | `SurfaceFlinger.cpp:2248`、`FrameRateOverrideMappings.cpp:134` | `sf/demos/06_framerate/动态刷新率与全局帧率控制Demo.md` |
| 显示管理 | `SurfaceFlinger.cpp:3492`（processDisplayAdded）、`1421/1448/1563` | `DisplayAreaPolicy.java:49/95/97/117` | `sf/demos/03_multidisplay/多屏异显Demo.md` |
| 缓冲管理 | `BufferQueueCore.cpp:120`（槽数） | Gralloc usage / `BufferQueueDefs::NUM_BUFFER_SLOTS` | `sf/demos/04_splitdisplay/一屏多显setCropDemo.md`（区域裁剪配套） |

**先记住三句话**：①定制不是改算法，是找 hook 注入产品逻辑；②最小侵入优先——能加层就不改合成引擎；③没有开关的定制不许合入。带着这三句话进 Stage 1。

**全景时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant MQ as MessageQueue.cpp 行39 到 65
    participant SF as SurfaceFlinger.cpp 行2343 2630
    participant SC as SurfaceControl.java 行1192 2793
    participant FRO as FrameRateOverrideMappings.cpp 行134
    participant DAP as DisplayAreaPolicy.java 行97 117
    participant Demo as sf demos
    participant ADB as adb dumpsys
    Dev->>MQ: 先读官方主链 dispatchFrame 行39
    MQ->>SF: commit 行56 返回 false 行57 直接 return 没活不画
    MQ->>SF: composite 行60 行2630
    SF->>SF: 行2662 traverseInZOrder 收集层 行2727 present
    SF->>SF: createLayer 行5659 显示注册 processDisplayAdded 行3492
    SF->>SF: setVsyncEnabled 行2248 行4114 开关
    Dev->>SC: 找图层面 hook Builder 行1192 Transaction 行2793
    SC->>SF: Transaction setLayer 行3068 对应 nativeSetLayer 行129
    SC->>SF: Transaction setCrop 行3244 与 Builder setSecure 行1337
    Dev->>SF: 合成策略 hook 行2688 devOptForceClientComposition
    Dev->>FRO: VSync 与帧率 hook setPreferredRefreshRateForUid 行134
    FRO->>SF: 行4058-4064 triggerOnFrameRateOverridesChanged
    Dev->>DAP: 显示归属扩展点 config_deviceSpecificDisplayAreaPolicyProvider 行166-186
    Dev->>Demo: 对照 demo 的 API 与属性开关
    Demo-->>Dev: 水印 persist.sys.demo.watermark 默认 false 行371
    Demo-->>Dev: 灭屏 persist.sys.sf.skip_compose_off 行62 帧率 debug.sf.refresh_rate 行136
    Dev->>ADB: 验证 --list 与 --timestats 与 --frametimeline
    ADB->>SF: dumpsys SurfaceFlinger --list 行6082 行6155-6157
    SF-->>ADB: Z 序输出层名 可 grep watermark
    ADB-->>Dev: 确认新层存在且合成方式未全变 Client
```
**看图要点**：定制路线固定为先读官方锚点、再找图层面与合成面与显示面的 hook、再对照 demo 的属性开关、最后用 dumpsys 验证，所有定制都要默认关且可回退。

---

## Stage 1：先读官方实现——把五条主链走一遍

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\MessageQueue.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
  - `源码根目录\frameworks\native\libs\gui\BufferQueueCore.cpp`
- **行号区间**：`MessageQueue.cpp` 行 39–65；`SurfaceFlinger.cpp` 行 2343、2630–2670、2727、2248、3492、1421/1448/1563；`BufferQueueCore.cpp` 行 120
- **先看什么（带着问题）**：
  1. 一帧的官方主链是什么？哪一步是「什么都没变就不画」的早退？
  2. 图层创建、显示注册、VSync 开关分别在哪三个方法？
  3. 缓冲槽数的默认值藏在哪一行？为什么它算「全局参数」？
- **答案要点（读完核对）**：
  1. `MessageQueue.cpp` 行 39–45 `dispatchFrame` 攒批，行 56 `commit` → 行 60 `composite` → 行 61 `sample`；行 57 `if (!commit(...)) return` 就是**「没活不画」的官方省电分支**——所有「跳过合成」定制都是在这条链上做文章。
  2. `SurfaceFlinger.cpp` 行 2343 `commit`、行 2630 `composite`（行 2662 `traverseInZOrder` 收集层、行 2727 `mCompositionEngine->present`）、行 2248 `setVsyncEnabled(bool)`、行 3492 `processDisplayAdded`；多屏遍历在行 1421/1448/1563 的 `mDisplays`。
  3. `BufferQueueCore.cpp` 行 120 `mMaxBufferCount(BufferQueueDefs::NUM_BUFFER_SLOTS)` 是类成员初始化列表里的默认值——**改动影响所有 BufferQueue**，所以必须可回退。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant MQ as MessageQueue.cpp
    participant SF as SurfaceFlinger.cpp
    participant Core as BufferQueueCore.cpp
    Dev->>MQ: 读 MessageQueue.cpp 行39-65
    MQ->>MQ: dispatchFrame 行39-45 攒批
    MQ->>SF: commit 行56 调 SurfaceFlinger commit 行2343
    alt commit 返回 false 行57
        MQ->>SF: 直接 return 没活不画
    else commit 成功
        MQ->>SF: composite 行60 行2630
        SF->>SF: 行2662 traverseInZOrder 收集层
        SF->>SF: 行2727 mCompositionEngine present
        MQ->>SF: sample 行61
    end
    Dev->>SF: 读 setVsyncEnabled 行2248 与 processDisplayAdded 行3492
    SF->>SF: 行1421 1448 1563 遍历 mDisplays 多屏
    Dev->>Core: 读 BufferQueueCore.cpp 行120 mMaxBufferCount 默认值
    Note over Core: 改动影响所有 BufferQueue 必须可回退
```
**看图要点**：官方五条主链里 MessageQueue 行 39 到 65 的 commit 返回 false 早退是「没活不画」分支，图层面看 SurfaceFlinger 行 2343、2630、2662、2727，显示面看行 3492 与行 1421 到 1563，缓冲面看 BufferQueueCore 行 120。

- **自测问题**：为什么「灭屏跳过合成」不应去改 `Output::present`，而应在 `composite` 入口判断？（present 是提交动作，跳过合成要在「决定画不画」的上游做；见 `SurfaceFlinger.cpp:2630` 入口。）

---

## Stage 2：定制 hook（图层面）——官方对象怎么被「加层 / 改属性」

- **打开哪个文件**：
  - `源码根目录\frameworks\base\core\java\android\view\SurfaceControl.java`
  - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java`
- **行号区间**：`SurfaceControl.java` 行 105、129、1192、1461、2793、3068、3244、1337、3391；`WindowState.java` 行 832–833、5828
- **先看什么（带着问题）**：
  1. Java 侧创建图层的最小骨架是哪几行？native 方法从哪里开始？
  2. `setLayer` / `setCrop` / `setSecure` 分别是怎么到达 native 的？
  3. WMS 侧拿到的到底是什么对象——像素还是句柄？
- **答案要点（读完核对）**：
  1. `SurfaceControl.java` 行 105 `nativeCreate` 是第一个 native 方法声明，行 129 `nativeSetLayer` 紧随其后；行 1192 `public static class Builder` 是构建入口，行 1461 `setBLASTLayer()`（走 BLAST 缓冲通道），行 2793 `public static class Transaction` 是属性批处理入口。
  2. 行 3068 `Transaction.setLayer(sc, z)` → 行 129 `nativeSetLayer`；行 3244 `Transaction.setCrop(sc, Rect)` 用于区域裁剪（一屏多显的基础）；行 1337 `Builder.setSecure(boolean)`、行 3391 `Transaction.setSecure(...)` 是安全层的开关。
  3. `WindowState.java` 行 832 检查 `mSurfaceControl` 有效性，行 833 `t.setPosition(mSurfaceControl, ...)`；**WMS 只持有句柄、只发属性**，不碰像素。行 5828 `t.setLayer(mSurfaceControl, Integer.MAX_VALUE)` 就是「盖过一切」在 AOSP 自身的真实用例（启动窗口场景）——水印层的惯用法有官方出处。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant SC as SurfaceControl.java
    participant WMS as WindowState.java
    participant SF as SurfaceFlinger
    Dev->>SC: 读 SurfaceControl.java 最小创建骨架
    SC->>SC: 行105 nativeCreate 行129 nativeSetLayer
    SC->>SC: 行1192 Builder 行1461 setBLASTLayer 行2793 Transaction
    SC->>SF: 行3068 Transaction.setLayer 调行129 nativeSetLayer
    SC->>SF: 行3244 Transaction.setCrop 区域裁剪
    SC->>SF: 行1337 Builder.setSecure 与行3391 Transaction.setSecure
    WMS->>WMS: 行832 检查 mSurfaceControl 有效 行833 t.setPosition
    WMS->>SC: 行5828 t.setLayer mSurfaceControl Integer.MAX_VALUE 启动窗口惯用法
    WMS->>SF: 只发属性不碰像素
    Note over WMS: 水印层置顶需补 FLAG_NOT_TOUCHABLE 且多 Display 各自设层
```
**看图要点**：SurfaceControl 行 105 与行 129、行 1192 Builder、行 2793 Transaction、行 3068 setLayer 是图层面 hook 的骨架，WindowState 行 5828 是官方置顶惯用法，但必须补 FLAG_NOT_TOUCHABLE。

- **自测问题**：`setLayer(Integer.MAX_VALUE)` 一定能保证不被遮挡吗？（层级上是的；但全屏层会吃触摸，必须配 `FLAG_NOT_TOUCHABLE` / 空 `touchableRegion`，且多 Display 要各自设层。）

---

## Stage 3：定制 hook（合成 / VSync / 显示面）——改策略与改注册点

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\Scheduler\FrameRateOverrideMappings.cpp`
  - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayAreaPolicy.java`
- **行号区间**：`SurfaceFlinger.cpp` 行 2630/2688、2248/4114、4058–4064、3492、1421/1448/1563；`FrameRateOverrideMappings.cpp` 行 22/54/86/110/124/134；`DisplayAreaPolicy.java` 行 49/95/97/117/166–186
- **先看什么（带着问题）**：
  1. 「强制某合成方式」在官方代码里有没有现成开关？它适合做产品定制吗？
  2. 刷新率覆盖的 setter/getter 在哪？通知链怎么走？
  3. 多屏的「层归属」在 SF 还是 WMS？厂商替换点在哪？
- **答案要点（读完核对）**：
  1. `SurfaceFlinger.cpp` 行 2688 `refreshArgs.devOptForceClientComposition = mDebugDisableHWC`，行 2690–2693 `mDebugFlashDelay` 也会强制 Client——**这是调试开关，不是产品接口**，照搬做「全局强制合成」要走产品化封装（属性开关 + 白名单）。
  2. `FrameRateOverrideMappings.cpp` 行 22 `getFrameRateOverrideForUid`、行 54 `getAllFrameRateOverrides`、行 86 `dump`、行 110 `updateFrameRateOverridesByContent`、行 124 `setGameModeRefreshRateForUid`、行 134 `setPreferredRefreshRateForUid`；`SurfaceFlinger.cpp` 行 4058–4064 `triggerOnFrameRateOverridesChanged` → `mScheduler->onFrameRateOverridesChanged(...)` 把变更通知到 App 连接。
  3. SF 侧只按 `DisplayDevice` 合成（行 3492 注册、行 1421/1448/1563 遍历）；归属策略在 `DisplayAreaPolicy.java`：行 49 抽象类、行 95 `DefaultProvider`、行 97 `instantiate`、行 117 `new DisplayAreaPolicyBuilder()...build(wmService)`；行 166–186 明确支持用 `config_deviceSpecificDisplayAreaPolicyProvider` 替换厂商实现——**这是多屏定制的官方扩展点**。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant SF as SurfaceFlinger.cpp
    participant FRO as FrameRateOverrideMappings.cpp
    participant App as App 连接
    participant DAP as DisplayAreaPolicy.java
    Dev->>SF: 读强制合成开关 行2688 devOptForceClientComposition 等于 mDebugDisableHWC
    SF->>SF: 行2690-2693 mDebugFlashDelay 也强制 Client
    Note over SF: 属调试开关 做产品定制需属性开关与白名单
    Dev->>FRO: 读 setPreferredRefreshRateForUid 行134 与 setGameModeRefreshRateForUid 行124
    FRO->>FRO: 行22 getFrameRateOverrideForUid 行54 getAllFrameRateOverrides 行110 updateFrameRateOverridesByContent 行86 dump
    SF->>SF: 行4058-4064 triggerOnFrameRateOverridesChanged 调 mScheduler onFrameRateOverridesChanged
    SF->>App: 把帧率变更通知 App 连接
    alt 多屏显示
        SF->>SF: 行3492 processDisplayAdded 注册 行1421 1448 1563 遍历 mDisplays
        DAP->>DAP: 行49 抽象类 行95 DefaultProvider 行97 instantiate 行117 build wmService
        DAP->>SF: 行166-186 config_deviceSpecificDisplayAreaPolicyProvider 反射加载厂商实现
    end
    Note over SF: SF 只按 DisplayDevice 合成 归属策略在 system_server
```
**看图要点**：强制合成开关行 2688 与 2690 只是调试用途，帧率覆盖由 FrameRateOverrideMappings 行 22、54、86、110、124、134 决定并只做请求，多屏归属扩展点在 DisplayAreaPolicy 行 166 到 186。

- **自测问题**：「动态刷新率」定制为什么不能只改 `setVsyncEnabled`？（它只管 SF 是否被唤醒；目标 fps 的映射由 `FrameRateOverrideMappings` 决定，面板实际切频还在驱动，SF 只能「请求」。）

---

## Stage 4：对照 demo 代码——从思路落到可照抄的实现

- **打开哪个文件**（只读对照，不修改）：
  - `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\sf\demos\01_watermark\全局水印完整Demo.md`
  - `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\sf\demos\05_screenoff_energysave\灭屏省电Demo.md`
  - `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\sf\demos\06_framerate\动态刷新率与全局帧率控制Demo.md`
  - 索引：`D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\sf\demos\README.md`
- **行号区间（demo 文档内部）**：`01_watermark` 行 339（读 `persist.sys.demo.employee`）、行 371（开关 `persist.sys.demo.watermark`）、行 400（关闭命令）；`05_screenoff_energysave` 行 62（`persist.sys.sf.skip_compose_off`）、行 74；`06_framerate` 行 130/136（`debug.sf.show_refresh_rate` / `debug.sf.refresh_rate`）
- **先看什么（带着问题）**：
  1. demo 里的属性开关叫什么？默认值是开还是关？
  2. demo 用的 API 能在 Stage 2/3 的源码里找到对应声明吗？
  3. demo 的 C++ 补丁插入点，对应 Stage 1 的哪一行？
- **答案要点（读完核对）**：
  1. 水印 demo 用 `persist.sys.demo.watermark`（行 371 默认 `false`）——**默认关、可回退**，正是专题 3.1 的定制铁律；灭屏省电 demo 用 `persist.sys.sf.skip_compose_off`（行 62），帧率 demo 用 `debug.sf.refresh_rate`（行 136，0 表示恢复自动）。
  2. 水印 demo 的 `SurfaceControl.Builder` / `Transaction.setLayer` 对应 `SurfaceControl.java:1192/3068`；灭屏补丁的 `composite` 插入点对应 `SurfaceFlinger.cpp:2630`；帧率控制对应 `FrameRateOverrideMappings.cpp:134`。**API 全部能在官方源码里核实**，这是判断 demo 可信度的标准。
  3. `demos/README.md:62` 明确要求「生产环境务必加属性开关，默认关、可回退」——这是 07 定制规范的落地检查项。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant Demo as sf demos
    participant SC as SurfaceControl.java
    participant SF as SurfaceFlinger.cpp
    participant FRO as FrameRateOverrideMappings.cpp
    Dev->>Demo: 读 sf demos README 索引 行62 生产环境必须属性开关默认关可回退
    Demo-->>Dev: 水印 demo 用 persist.sys.demo.watermark 行371 默认 false 行400 关闭命令
    Demo-->>Dev: 读 persist.sys.demo.employee 行339 随用户切换更新内容
    Demo-->>Dev: 灭屏 demo 用 persist.sys.sf.skip_compose_off 行62
    Demo-->>Dev: 帧率 demo 用 debug.sf.show_refresh_rate 行130 与 debug.sf.refresh_rate 行136 0 恢复自动
    Dev->>SC: 核对 Builder 与 Transaction.setLayer API
    SC-->>Dev: 对应 SurfaceControl.java 行1192 与 行3068
    Dev->>SF: 核对 composite 插入点
    SF-->>Dev: 对应 SurfaceFlinger.cpp 行2630
    Dev->>FRO: 核对帧率控制 API
    FRO-->>Dev: 对应 FrameRateOverrideMappings.cpp 行134
    Dev->>Dev: 确认每个 API 都能在官方源码 Grep 到声明
```
**看图要点**：水印、灭屏省电、帧率三个 demo 的属性开关都在答案要点给出，每个 API 都能回到 SurfaceControl 行 1192 与 3068、SurfaceFlinger 行 2630、FrameRateOverrideMappings 行 134 核实。

- **自测问题**：为什么 demo 要带属性开关而不是直接改死？（线上出问题可一键回退；SF 改动影响全系统显示，没有回退路径风险极高。）

---

## Stage 5：验证命令——把定制效果落到 dumpsys

- **打开哪个文件**：无需再开源码；对照 `SurfaceFlinger.cpp` 行 6074–6096（dumpsys 选项表）、行 6155–6157（`listLayersLocked`）。
- **行号区间**：`SurfaceFlinger.cpp` 行 6082/6085/6092、6155–6157
- **先看什么（带着问题）**：
  1. 怎么确认「新增的层」真的存在？
  2. 怎么确认定制没有把合成方式全变成 Client？
  3. `--layer <名称>` 在本基线可用吗？
- **答案要点（读完核对）**：
  1. `adb shell dumpsys SurfaceFlinger --list` → 行 6082 注册，行 6155–6157 用 `mCurrentState.traverseInZOrder` 输出层名，`grep -i watermark` 可确认。
  2. `adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"` 看合成方式；`--timestats`（行 6085）看分段；`--frametimeline`（行 6092）看帧时间线。
  3. **不可用**：dumpers 表（行 6074–6096）没有 `--layer`，它会落到行 6118 `dumpAllLocked`，而后者只识别 `--color`（行 6418）。改用 `--list` + 文本 `grep`，或直接在默认 dump 输出里找层名。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant ADB as adb shell
    participant SF as SurfaceFlinger
    Dev->>ADB: dumpsys SurfaceFlinger --list 并 grep watermark
    ADB->>SF: 请求 --list 行6082 注册
    SF->>SF: 行6155-6157 listLayersLocked 用 mCurrentState.traverseInZOrder
    SF-->>ADB: 返回层名
    ADB-->>Dev: 确认新增水印层存在
    Dev->>ADB: dumpsys grep client composition 与 device composition
    ADB->>SF: 请求默认 dump
    SF-->>ADB: 返回合成方式
    ADB->>SF: 请求 --timestats 行6085 与 --frametimeline 行6092
    SF-->>ADB: 返回分段与帧时间线
    opt 尝试 --layer 名称
        ADB->>SF: dumpsys SurfaceFlinger --layer 名称
        SF-->>ADB: dumpers 表行6074-6096 无此项 落到行6118 dumpAllLocked 全量输出
    end
    ADB-->>Dev: 若全 Client 占比上升 先查层数增加或强制 GPU 的层
```
**看图要点**：--list 走行 6082 与行 6155 到 6157 按 Z 序输出层名，合成方式与分段时间看默认 dump 和行 6085、6092，--layer 在行 6074 到 6096 的 dumpers 表里未注册只会落到行 6118 全量输出。

- **自测问题**：改完定制后全 Client 合成占比上升，第一反应应该查什么？（层数是否变多、是否引入模糊/圆角等强制 GPU 的层；用 `--timestats` 确认 SF 段耗时。）

```bash
adb shell dumpsys SurfaceFlinger --list | grep -i watermark
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"
adb shell dumpsys SurfaceFlinger --timestats
adb shell getprop persist.sys.demo.watermark
adb shell setprop persist.sys.demo.watermark false
```

---

## 卡点清单（本基线最容易看漏 / 看错的点）

1. **MTK 宏改变主链**：`SurfaceFlinger.cpp` 行 2706–2721（`MTK_SF_MSYNC`）、2828–2834（`MTK_DYNAMIC_DURATION` / `MTK_CUTTLESTONE`；厂商分支还给 `modulateVsync` 多传 `mDrawingDecoupleMode`），`MessageQueue.cpp:33-35` 也包含 MSync 头文件。**定制前先确认宏是否打开**，否则补丁可能只对半条分支生效。
2. **本基线没有 AOSP 同名 `onMessageRefresh`**：只有 `SurfaceFlinger.cpp:2709/2718` 的 MSync 钩子；真正的入口是 `MessageQueue.cpp:56/60`。搜网上的「在 onMessageRefresh 里加层」会扑空。
3. **`--layer` 未注册**（详见 Stage 5）：`dumpsys SurfaceFlinger --layer X` 不会过滤图层，只会输出全量 dump。
4. **强制 Client 的现成开关是 debug 用途**：`SurfaceFlinger.cpp:2688 mDebugDisableHWC` / `2690 mDebugFlashDelay`，直接拿来做产品策略缺少开关与白名单，需自行封装。
5. **层归属跨两个进程**：`DisplayAreaPolicy.java:97/117` 在 `system_server` 决定归属，SF 只按结果合成（行 3492/1421/1448/1563）；多屏定制只改一边会「画出来了但摸不到」或「层跑到错误的屏」。
6. **加层必须处理输入**：`SurfaceControl.java:1337/3391 setSecure`、`FLAG_NOT_TOUCHABLE` / `touchableRegion`（见 08 陪读）配套，否则全屏水印吃掉触摸。
7. **槽数与 Gralloc usage 是全局改动**：`BufferQueueCore.cpp:120` 影响所有队列，改前必须有基线数据（帧耗时、janky 数、内存），改后必须回归三缓冲平滑性。
8. **"观测定制"风险最低**：FrameTimeline 的 `registerDataSource`（`FrameTimeline.cpp:785`）与 `dump`（行 42/431）只加统计不改行为；团队第一个定制建议从这里入手（专题案例 10）。

---

## 通关标准

- 能用自己的话讲出定制主链：**需求归类到五面 → 读官方实现锚点 → 找 hook（SurfaceControl / Transaction / composite / setVsyncEnabled / DisplayAreaPolicy）→ 对照 demo 的 API 与开关 → 用 dumpsys 验证**。
- 能在源码里指出关键 hook：加层（`SurfaceControl.java:1192/2793/3068`）、置顶（`WindowState.java:5828`）、跳过合成（入口 `SurfaceFlinger.cpp:2630`）、VSync 开关（行 2248）、帧率覆盖（`FrameRateOverrideMappings.cpp:134`）、多屏注册（行 3492）、归属扩展点（`DisplayAreaPolicy.java:166-186`）。
- 能回答全部 5 个 Stage 自测问题，并说明「为什么定制必须带属性开关」。
- 能独立核实一个 demo：把 demo 用到的每个 API 在 `源码根目录` 里 Grep 到声明，并说出它对应的官方实现行号。

---

## 回到专题

- 1.4 定制切入点地图 → 本文第 0 节
- 2.1–2.5 五个面向的 hook 点 → Stage 2、Stage 3
- 3.1 定制需求落地流程 → Stage 1–5 的整体路线
- 4 实战 Top10 案例 1/3/8/10 → Stage 2（案例 1）、Stage 3（案例 3/8）、卡点清单第 8 条（案例 10）
- 5 新手定制指引 → Stage 1、Stage 4
- 6 边界说明 → 卡点清单第 1、5、7 条
- 7 模块关系图 / 8 定制前五问 → Stage 0、Stage 5
- 实战四方案的代码落地 → `08_practice陪读.md` 与 `sf/demos/`

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
