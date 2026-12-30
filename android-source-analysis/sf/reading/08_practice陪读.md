# 显示定制实战 · 源码陪读

> 导航：[总目录](../../README.md) · [SurfaceFlinger](../README.md) · [← 返回上一层](../README.md)

> 对应专题：[显示定制实战：全局水印 / 专属 Surface / 多屏异显 / 一屏多显](../08_practice/显示定制实战.md)
> 前置知识：已读完 `01`–`05` 与 `07_customization陪读.md`；理解「图层归属 = Layer 归哪个 Display / 区域」，知道 Transaction 批量提交属性；不需要驱动知识。
> 预计时长：90–110 分钟（四个实战共用一条路线 + 对照 4 个 demo + 一轮验证命令）。
> 源码基线：AOSP 源码根目录（Android 13 / TP1A；多屏/合成路径带 MTK 宏，见卡点清单）。
> 陪读定位：这是「读码路线 + 提问脚本」。四个实战共享同一套路：**先读官方实现 → 再读定制 hook → 再对照 demo 代码 → 再验证命令**，不要按专题顺序把四个案例当四篇独立文章读。

---

## 0. 先建立地图：四个实战 → 官方机制锚点

| 实战 | 本质 | 官方实现（先读） | 定制 hook（再读） | 对照 demo |
|---|---|---|---|---|
| 一 全局水印 | 加一个高 Z-order 的层 | `SurfaceFlinger.cpp:2630/2662`、`5659`（createLayer） | `SurfaceControl.java:1192/2793/3068`、`WindowState.java:5828` | `demos/01_watermark/全局水印完整Demo.md` |
| 二 专属 Surface | 区域置顶 / VirtualDisplay 通道 | `WindowState.java:832–833`、`3492`（显示注册） | `SurfaceControl.java:3244/1337/3391`、`DisplayAreaPolicy.java:49/95/117` | `demos/02_exclusive_surface/单应用专属SurfaceDemo.md` |
| 三 多屏异显 | 每屏一个 DisplayDevice + 层归属 | `SurfaceFlinger.cpp:3492`、`1421/1448/1563`、`2727` | `DisplayAreaPolicy.java:97/117/166–186`、`SurfaceFlinger.cpp:2248` | `demos/03_multidisplay/多屏异显Demo.md` |
| 四 一屏多显 | 层裁剪到区域 / 叠加显示 | `SurfaceFlinger.cpp:2662`（Z 序）、`HWComposer.cpp:395` | `SurfaceControl.java:3244`（setCrop）、`WindowState.java:832` | `demos/04_splitdisplay/一屏多显setCropDemo.md` |

**先记住三句话**：①四个实战都在改「图层拓扑」——谁在、排第几、归哪个屏/区域；②显示与输入是两套系统，改显示必须同步改 `touchableRegion`；③SF 不关心「为什么这样归属」，只按 Layer→Display 关系干活。带着这三句话进 Stage 1。

**全景时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant SF as SurfaceFlinger.cpp 行5659 2630
    participant SC as SurfaceControl.java 行1192 3244
    participant WMS as WindowState.java 行832 5828
    participant DAP as DisplayAreaPolicy.java 行166-186
    participant Demo as sf demos
    participant ADB as adb dumpsys 与 input
    Dev->>SF: 读官方底座 commit 行2343 与 composite 行2630
    SF->>SF: 行2662 mDrawingState.traverseInZOrder 决定层序
    SF->>SF: 行5659 createLayer 创建入口
    SF->>SF: 行3492 processDisplayAdded 行1421 1448 1563 遍历 mDisplays
    SF->>SF: 行2727 mCompositionEngine present 各 Display 进入合成链
    Dev->>WMS: 实战一 全局水印看官方置顶惯用例 行5828 t.setLayer Integer.MAX_VALUE
    WMS->>WMS: 行832-833 检查 mSurfaceControl 并 t.setPosition
    Dev->>SC: 实战一 建层 Builder 行1192 Transaction 行2793 setLayer 行3068
    SC->>SF: nativeCreate 行105 nativeSetLayer 行129
    Dev->>SC: 实战二 区域独占 setCrop 行3244 与 setSecure 行1337 3391
    Dev->>DAP: 实战二 层重定向 DefaultProvider instantiate 行97 行117
    Dev->>SF: 实战三 多屏注册 与实战四 一屏多显 setCrop
    DAP-->>Dev: 行166-186 config_deviceSpecificDisplayAreaPolicyProvider 厂商扩展点
    Dev->>Demo: 对照四个 demo 的 API 与属性开关
    Demo-->>Dev: 水印 persist.sys.demo.watermark 默认 false 行371
    Dev->>ADB: 验证 --list 与 dumpsys display 与 dumpsys window displays 与 dumpsys input
    ADB->>SF: dumpsys SurfaceFlinger --list 行6082 行6155-6157
    SF-->>ADB: Z 序层名 确认 watermark 存在
    ADB-->>Dev: 对齐显示 窗口 输入三方 含 touchableRegion 与 setCrop
```
**看图要点**：四个实战共用同一条底座，即 createLayer 行 5659、traverseInZOrder 行 2662、processDisplayAdded 行 3492 与 mDisplays 遍历行 1421 到 1563，差异在 hook 落在 SurfaceControl、WindowState 还是 DisplayAreaPolicy，验证必须显示与输入三方对齐。

---

## Stage 1：先读官方实现——四个实战共用的底座

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
  - `源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`
- **行号区间**：`SurfaceFlinger.cpp` 行 2343、2630、2662、2727、5659、3492、1421/1448/1563；`HWComposer.cpp` 行 395、516
- **先看什么（带着问题）**：
  1. Layer 是怎么被创建的？创建后按什么顺序进入合成？
  2. 多屏遍历在哪里？每个 Display 是不是独立跑一遍合成？
  3. 「加层」这个动作在官方代码里最小的落点是什么？
- **答案要点（读完核对）**：
  1. `SurfaceFlinger.cpp` 行 2343 `commit` → 行 2630 `composite`；行 2662 `mDrawingState.traverseInZOrder` 决定层序——**「谁盖谁」完全由 layer 值决定，这正是水印/置顶的理论依据**；行 5659 `createLayer` 是 SF 侧创建入口。
  2. 行 3492 `processDisplayAdded` 注册显示，行 1421/1448/1563 遍历 `mDisplays`；行 2727 `mCompositionEngine->present(refreshArgs)` 对每个输出执行合成。多屏的「独立合成」在代码里就是**多个 Display 各自进入这条链**。
  3. 最小落点是「用 `SurfaceControl.Builder` 建一个句柄 + `Transaction.setLayer` 设层级」——不需要改 `composite`（见 07 陪读的「能加层就不改合成引擎」）。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant SF as SurfaceFlinger.cpp
    participant SC as SurfaceControl
    SF->>SF: 行2343 commit 行2630 composite
    SF->>SF: 行2662 mDrawingState.traverseInZOrder 决定谁盖谁
    SF->>SF: 行5659 createLayer SF 侧创建入口
    SF->>SF: 行3492 processDisplayAdded 注册显示
    SF->>SF: 行1421 1448 1563 遍历 mDisplays 多屏各自独立进入合成链
    SF->>SF: 行2727 mCompositionEngine present refreshArgs
    Dev->>SF: 读底座 行2343 2630 2662 2727 5659 3492
    Dev->>SC: 加层最小落点 Builder 建句柄 加 Transaction.setLayer 设层级
    Note over Dev: 不需要改 composite 能加层就不改合成引擎
    Note over SF: 水印层 Integer.MAX_VALUE 在 traverseInZOrder 最后遍历即最上层
```
**看图要点**：四个实战共用的底座是行 2343 commit、行 2630 composite、行 2662 Z 序遍历、行 5659 createLayer 与行 3492 显示注册，多屏的独立合成体现为行 1421 到 1563 遍历 mDisplays 后各自走到行 2727 的 present。

- **自测问题**：把水印层设为 `Integer.MAX_VALUE` 后，它在 `traverseInZOrder` 的遍历里排第几个？（最后一个，即最上层。）

---

## Stage 2：实战一 / 二的 hook——加层、置顶、裁剪、归属

- **打开哪个文件**：
  - `源码根目录\frameworks\base\core\java\android\view\SurfaceControl.java`
  - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\WindowState.java`
  - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayAreaPolicy.java`
- **行号区间**：`SurfaceControl.java` 行 105/129、1192、1461、2793、3068、3244、1337、3391；`WindowState.java` 行 832–833、5828；`DisplayAreaPolicy.java` 行 49/95/97/117
- **先看什么（带着问题）**：
  1. 创建水印层的代码骨架，每个方法对应 native 层的哪一行？
  2. AOSP 自己有没有「盖过一切」的用例？在哪里？
  3. 实战二的三种方案（区域独占 / 通道独占 / 层重定向）分别对应哪个 API？
- **答案要点（读完核对）**：
  1. `SurfaceControl.java` 行 105 `nativeCreate`、行 129 `nativeSetLayer`；行 1192 `Builder`、行 1461 `setBLASTLayer()`、行 2793 `Transaction`、行 3068 `setLayer` ——专题的「创建 + 置顶」逐行都能对上。行 1337 `Builder.setSecure` / 行 3391 `Transaction.setSecure` 对应「水印要不要出现在截屏里」的产品决策。
  2. 有：`WindowState.java` 行 5828 `t.setLayer(mSurfaceControl, Integer.MAX_VALUE)`（启动窗口场景）。水印层照抄这个惯用法即可，但要补 `FLAG_NOT_TOUCHABLE`。
  3. 区域独占 = `Transaction.setLayer` + `setPosition` + `SurfaceControl.java:3244 setCrop`；通道独占 = `VirtualDisplay` + 显示归属；层重定向 = `DisplayAreaPolicy.java:49/95/97/117`（`DefaultProvider.instantiate` → `build(wmService)`）。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant SC as SurfaceControl.java
    participant SF as SurfaceFlinger
    participant WMS as WindowState.java
    participant DAP as DisplayAreaPolicy.java
    Dev->>SC: 读 SurfaceControl.java 行105 nativeCreate 行129 nativeSetLayer
    SC->>SC: 行1192 Builder 行1461 setBLASTLayer 行2793 Transaction 行3068 setLayer
    SC->>SF: nativeSetLayer 设层级
    SC->>SF: 行3244 setCrop 区域裁剪
    SC->>SF: 行1337 Builder.setSecure 行3391 Transaction.setSecure 截屏可见性
    WMS->>WMS: 行5828 t.setLayer mSurfaceControl Integer.MAX_VALUE 启动窗口用例
    WMS->>SC: 行832-833 检查有效性并 t.setPosition
    alt 实战二 三种方案
        Dev->>SC: 区域独占 setLayer 加 setPosition 加 setCrop 行3244
        Dev->>SF: 通道独占 VirtualDisplay 加显示归属
        Dev->>DAP: 层重定向 DisplayAreaPolicy 行49 95 97 117
    end
    Note over Dev: 水印置顶要补 FLAG_NOT_TOUCHABLE 且 setCrop 后同步 touchableRegion
```
**看图要点**：水印层走行 1192 Builder 与行 3068 setLayer，置顶照抄 WindowState 行 5828，setCrop 行 3244 与 setSecure 行 1337 和 3391 分别是区域与截屏策略，实战二的三种方案落在区域、通道、层重定向三个 API 上。

- **自测问题**：`setCrop` 之后触摸区域会自动跟着变吗？（不会。必须同步 `InputWindowHandle.touchableRegion`，否则「画一块、摸一块」——见卡点清单第 3 条。）

---

## Stage 3：实战三 / 四的 hook——多屏注册与区域裁剪

- **打开哪个文件**：
  - `源码根目录\frameworks\native\services\surfaceflinger\SurfaceFlinger.cpp`
  - `源码根目录\frameworks\base\services\core\java\com\android\server\wm\DisplayAreaPolicy.java`
  - `源码根目录\frameworks\base\core\java\android\view\SurfaceControl.java`
  - `源码根目录\frameworks\native\services\surfaceflinger\DisplayHardware\HWComposer.cpp`
- **行号区间**：`SurfaceFlinger.cpp` 行 3492、3625、3647、1421/1448/1563、2248、2727；`DisplayAreaPolicy.java` 行 166–186；`SurfaceControl.java` 行 3244；`HWComposer.cpp` 行 395/516
- **先看什么（带着问题）**：
  1. 显示加入/移除的源码锚点在哪？热插拔时谁调用它们？
  2. 厂商想替换「窗口归哪个屏」的策略，AOSP 留了什么扩展点？
  3. 一屏多显为什么用 `setCrop` 而不是「改物理屏刷新率」做 PiP 低帧率？
- **答案要点（读完核对）**：
  1. `SurfaceFlinger.cpp` 行 3492 `processDisplayAdded` 注册；行 3625 `mDisplays.try_emplace` 插入、行 3647 `mDisplays.erase` 移除；调用点在行 3695/3781（显示热插拔事件路径）。遍历合成在行 1421/1448/1563。
  2. `DisplayAreaPolicy.java` 行 166–186：通过 `config_deviceSpecificDisplayAreaPolicyProvider` 字符串反射加载厂商实现（行 184 读 string、行 186 默认 `DefaultProvider`、行 192–194 错误处理）——这是官方留给厂商的**多屏/分屏归属扩展点**，不必改 framework 主干。
  3. `SurfaceControl.java:3244 setCrop` 是「只显示层的某区域」，不会改变物理屏属性；一块物理屏只有一个刷新率，PiP/副屏低帧率要用「隔帧更新」，不是给同一屏设两个刷新率。`HWComposer.cpp:395/516` 说明叠加显示最终仍走同一 HWC 提交与 fence 收尾。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant SF as SurfaceFlinger.cpp
    participant DAP as DisplayAreaPolicy.java
    participant SC as SurfaceControl.java
    Dev->>SF: 读显示加入与移除
    SF->>SF: 行3492 processDisplayAdded 注册
    SF->>SF: 行3625 mDisplays.try_emplace 插入 行3647 mDisplays.erase 移除
    SF->>SF: 调用点行3695 3781 显示热插拔事件路径
    SF->>SF: 行1421 1448 1563 遍历 mDisplays
    DAP->>DAP: 行166-186 config_deviceSpecificDisplayAreaPolicyProvider 行184 读 string 行186 默认 DefaultProvider
    DAP-->>Dev: 行192-194 错误处理 官方留给厂商的归属扩展点 不改 framework 主干
    Dev->>SC: 读 setCrop 行3244 只显示层的某区域 不改物理屏属性
    SC-->>Dev: 一块物理屏只有一个刷新率 PiP 低帧率用隔帧更新
    Dev->>SF: 行2248 setVsyncEnabled 与行2727 present 都走同一 HWC 提交与 fence 收尾
    Note over SF: 三屏异显排查多屏卡顿看行1421 1448 1563 遍历是否引入跨 Display 全局长锁
```
**看图要点**：显示加入与移除在行 3492 与行 3625 插入和行 3647 移除，热插拔调用点在行 3695 与 3781，多屏归属的厂商扩展点是 DisplayAreaPolicy 行 166 到 186，setCrop 行 3244 不会改变物理屏属性。

- **自测问题**：三屏异显里仪表屏被中控卡顿拖慢，应该从哪个源码点排查？（行 1421/1448/1563 的遍历与各 Display 独立合成路径，重点查是否引入跨 Display 的 SF 全局长锁。）

---

## Stage 4：对照 demo 代码——四个实战的可照抄实现

- **打开哪个文件**（只读对照，不修改）：
  - `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\sf\demos\01_watermark\全局水印完整Demo.md`（行 339 读 `persist.sys.demo.employee`，行 371/400 开关 `persist.sys.demo.watermark`）
  - `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\sf\demos\02_exclusive_surface\单应用专属SurfaceDemo.md`
  - `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\sf\demos\03_multidisplay\多屏异显Demo.md`
  - `D:\lzxDChaserGithub\AndroidSourceMaster\android-source-analysis\sf\demos\04_splitdisplay\一屏多显setCropDemo.md`
- **行号区间**：按上面各 demo 的「关键源码点 / 实现步骤」章节定位；用 Stage 2/3 的行号逐条核对 demo 引用的 API。
- **先看什么（带着问题）**：
  1. 四个 demo 分别用了哪些 API？每一个都能在 Stage 2/3 的源码里 Grep 到吗？
  2. 水印 demo 的开关叫什么、默认开还是关？
  3. 一屏多显 demo 的 `setCrop` 有没有配套 `touchableRegion`？
- **答案要点（读完核对）**：
  1. 水印用 `SurfaceControl.Builder` / `Transaction.setLayer`（`SurfaceControl.java:1192/3068`）；专属 Surface 用 `setLayer`/`setPosition`/`setCrop`（行 3068/2983/3244）与 VirtualDisplay；多屏用 `DisplayAreaPolicy`（`DisplayAreaPolicy.java:49/117`）与 `processDisplayAdded`（`SurfaceFlinger.cpp:3492`）；一屏多显用 `setCrop`（行 3244）。**API 全部可核实**。
  2. `persist.sys.demo.watermark`，行 371 默认 `false`——默认关、可回退；同时行 339 用 `persist.sys.demo.employee` 读员工号（随用户切换更新内容）。
  3. 有：demo 的实现要点里把裁剪与 `InputWindowHandle.touchableRegion` 同步列出，对应专题 5.4 的要点 2 与卡点清单第 3 条——**这是 demo 可信的关键证据**，缺这一步的方案不要照抄。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant Demo as sf demos
    participant SC as SurfaceControl.java
    participant SF as SurfaceFlinger.cpp
    Dev->>Demo: 读四个 demo 对照 Stage 2 与 Stage 3 源码行号
    Demo-->>Dev: demo01 水印 persist.sys.demo.watermark 行371 默认 false 与行339 员工号
    Demo-->>Dev: demo02 专属 Surface 用 setLayer setPosition setCrop 行3068 2983 3244 与 VirtualDisplay
    Demo-->>Dev: demo03 多屏用 DisplayAreaPolicy 行49 117 与 processDisplayAdded 行3492
    Demo-->>Dev: demo04 一屏多显用 setCrop 行3244
    Dev->>SC: 核对 API 是否都在官方源码可 Grep
    SC-->>Dev: Builder 行1192 Transaction 行3068 setPosition 行2983 setCrop 行3244
    Dev->>SF: 核对 processDisplayAdded 行3492
    SF-->>Dev: 对应官方显示注册入口
    Demo-->>Dev: demo04 把 setCrop 与 InputWindowHandle.touchableRegion 同步列出 缺此步不要照抄
    Note over Dev: 多屏异显必须同时出现 DisplayAreaPolicy 与 InputManagerService 前者定归属后者定触摸路由
```
**看图要点**：四个 demo 引用的 API 都能回到 SurfaceControl 行 1192、2983、3068、3244 与 SurfaceFlinger 行 3492 核实，其中 demo04 同步列出 setCrop 与 touchableRegion 是可信关键证据。

- **自测问题**：为什么「多屏异显 demo」必须同时出现 `DisplayAreaPolicy` 和 `InputManagerService`？（前者定归属、后者定触摸路由；只改前者会得到「显示对了但摸错了」的系统。）

---

## Stage 5：验证命令——显示 / 窗口 / 输入三方对齐

- **打开哪个文件**：无需再开源码；对照 `SurfaceFlinger.cpp` 行 6074–6096（dumpsys 选项表）、行 6155–6157（`listLayersLocked`）。
- **行号区间**：`SurfaceFlinger.cpp` 行 6082/6085/6092、6155–6157
- **先看什么（带着问题）**：
  1. 怎么确认层存在、归哪个 Display、裁剪区域对不对？
  2. 怎么确认触摸区域与裁剪区域一致？
  3. `--layer <名称>` 在本基线能用吗？
- **答案要点（读完核对）**：
  1. `adb shell dumpsys SurfaceFlinger --list` → 行 6082 注册、行 6155–6157 按 Z 序输出层名；`adb shell dumpsys display` 看物理屏与 DisplayId；`adb shell dumpsys window displays` 看窗口归属。
  2. `adb shell dumpsys input | grep -i touchable` 看 `touchableRegion`；把它和 `setCrop` 的区域对照——不一致就是典型 bug。
  3. **不可用**：`SurfaceFlinger.cpp:6074-6096` 的 dumpers 表没有 `--layer`，参数落到行 6118 `dumpAllLocked`，后者只识别 `--color`（行 6418）。用 `--list` + `grep` 代替。
**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant Dev as 定制开发者
    participant ADB as adb shell
    participant SF as SurfaceFlinger
    Dev->>ADB: dumpsys SurfaceFlinger --list 并 grep watermark
    ADB->>SF: 请求 --list 行6082 注册
    SF->>SF: 行6155-6157 listLayersLocked 按 Z 序输出层名
    SF-->>ADB: 返回层名
    ADB-->>Dev: 确认层存在 归 Display 与裁剪区域需继续查
    Dev->>ADB: dumpsys display 与 dumpsys window displays
    ADB-->>Dev: 物理屏 DisplayId 与窗口归属
    Dev->>ADB: dumpsys input 并 grep touchable
    ADB-->>Dev: 返回 touchableRegion 与 setCrop 区域对照 不一致即典型 bug
    opt 尝试 --layer 名称
        ADB->>SF: dumpsys SurfaceFlinger --layer 名称
        SF-->>ADB: dumpers 表行6074-6096 无此项 落到行6118 dumpAllLocked 只识别 --color 行6418 全量输出
    end
    Note over Dev: 水印层存在但截屏看不到 可能是 setSecure true 在 captureDisplay 被排除
```
**看图要点**：--list 走行 6082 与 6155 到 6157 按 Z 序输出层名，归属与输入区域要靠 dumpsys display、dumpsys window displays、dumpsys input 三方对齐，--layer 未在行 6074 到 6096 注册会落到行 6118 全量 dump。

- **自测问题**：水印层在 `--list` 里存在但截屏里看不到，可能是什么原因？（水印层被 `setSecure(true)`——secure 层在 `captureDisplay` 路径里被排除；这是专题提到的产品策略取舍，不是技术故障。）

```bash
adb shell dumpsys SurfaceFlinger --list | grep -i watermark
adb shell dumpsys SurfaceFlinger | grep -iE "client composition|device composition"
adb shell dumpsys display
adb shell dumpsys window displays
adb shell dumpsys input | grep -i touchable
adb shell getprop persist.sys.demo.watermark
```

---

## 卡点清单（本基线最容易看漏 / 看错的点）

1. **MTK 宏改变多屏/合成路径**：`SurfaceFlinger.cpp` 行 2645–2661 的 `MTK_SF_HWC_VDS_SUPPORT` 让虚拟显示先于物理显示进入 `refreshArgs.outputs`；行 2702–2704/2706–2721 的 `MTK_VDS_EXPECTED_PRESENT_TIME` / `MTK_SF_MSYNC` 影响时间戳与同步。做多屏定制时先确认宏开关，否则层序与时序判断会偏。
2. **本基线无 AOSP 同名 `onMessageRefresh`**：只有 `SurfaceFlinger.cpp:2709/2718` 的 MSync 钩子；主链入口仍是 `MessageQueue.cpp:56/60`（见 01/05 陪读）。
3. **裁剪 ≠ 触摸裁剪**：`SurfaceControl.java:3244 setCrop` 只改绘制区域，`touchableRegion` 需要单独同步——专题 5.6 把它列为第一大坑。
4. **`--layer` 未注册**：见 Stage 5，误用会得到全量 dump 而非过滤结果。
5. **一屏一刷新率**：PiP/副屏低帧率用「隔帧更新」，不要尝试给同一物理屏设两个刷新率；切物理屏刷新率还涉及面板驱动与闪烁（`FrameRateOverrideMappings.cpp:110/134` 只做请求）。
6. **防截屏与水印可见是产品取舍**：`SurfaceControl.java:1337/3391` 的 secure 开关决定水印是否出现在截屏里；常见选择是「水印层不 secure，截屏也带水印」——水印意义就在照片里可见。
7. **多屏归属跨两个进程**：`DisplayAreaPolicy.java:97/117` 在 system_server，`SurfaceFlinger.cpp:3492/1421/1448/1563` 在 SF 进程；只改一边会出现「层跑到错误的屏」或「触摸对不上」。
8. **层的所有权与回收**：`SurfaceFlinger.cpp:3647 mDisplays.erase` 对应显示移除；VirtualDisplay / 专属通道在应用退出时必须 release，否则泄漏（见 demo 02 的生命周期章节）。

---

## 通关标准

- 能用自己的话讲出四个实战的主链：**需求翻译成层归属 → 官方底座（createLayer / traverseInZOrder / processDisplayAdded / mDisplays）→ hook（SurfaceControl / Transaction / DisplayAreaPolicy / setCrop）→ demo 代码 → dumpsys + input 三方验证**。
- 能在源码里指出关键分支：置顶惯用法（`WindowState.java:5828`）、区域裁剪（`SurfaceControl.java:3244`）、显示注册与移除（`SurfaceFlinger.cpp:3492/3647`）、厂商归属扩展点（`DisplayAreaPolicy.java:166-186`）、Z 序收集（`SurfaceFlinger.cpp:2662`）。
- 能回答全部 5 个 Stage 自测问题，并说明「为什么裁剪后必须同步 touchableRegion」。
- 能独立核实一个 demo：把它的每个 API 在 `源码根目录` 里 Grep 到声明，再用 `dumpsys display` + `dumpsys input` 说出验证时该看什么。

---

## 回到专题

- 1.1/1.2 是什么/为什么 → 本文第 0 节、Stage 1
- 2 实战一全局水印 → Stage 2（并对照 demo 01）
- 3 实战二专属 Surface → Stage 2（并对照 demo 02）
- 4 实战三多屏异显 → Stage 3（并对照 demo 03）
- 5 实战四一屏多显 → Stage 3（并对照 demo 04）
- 2.5/3.5/4.5/5.6 验证与风险 → Stage 5、卡点清单第 3、5、6 条
- 6 边界说明 → 卡点清单第 1、7 条
- 7 模块关系图 / 8.1 选型速查表 → 本文第 0 节
- 定制方法论与更多案例 → `07_customization陪读.md` 与 `sf/demos/README.md`
- 合成与 HWC 基础 → `05_composition陪读.md`

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../11_debugging/SF调试手册.md)。
