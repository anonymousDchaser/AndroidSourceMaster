# HWC 深度定制实战 · 源码陪读

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`hwc/08_customization/HWC深度定制实战.md`](../08_customization/HWC深度定制实战.md)
> **前置知识**：读完 01-07；知道 DEVICE/CLIENT 合成、validate/present、VSync/电源、虚拟屏；能看懂 `dumpsys SurfaceFlinger`。
> **预计时长**：90-120 分钟。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）；行号实测。联系邮箱：`lzxDchaser@126.com`。

**关键行号速查表**：

| 场景 | 文件 | 行号 |
|---|---|---|
| 强制 Client | `CompositionEngine/src/OutputLayer.cpp` | `writeCompositionTypeToHWC` 649-673、`isClientCompositionForced` 764-767 |
| plane 调试 | `DisplayHardware/HWC2.cpp` | `getChangedCompositionTypes` 161-189 |
| 虚拟屏 GPU | `SurfaceFlinger.cpp` | 916-924、`enableHalVirtualDisplays` 648-657、3519-3528 |
| VSync period | `DisplayHardware/HWComposer.cpp` | `getDisplayVsyncPeriod` 333-347、`setVsyncEnabled` 372-393 |
| secure 白名单 | `CompositionEngine/src/OutputLayer.cpp` | 309-311 |
| 热插拔拦截 | `DisplayHardware/HWComposer.cpp` | `shouldIgnoreHotplugConnect` 885-900 |
| layer 采样 | `CompositionEngine/src/Output.cpp` | 793-820、851 |
| PowerHint | `DisplayHardware/PowerAdvisor.cpp` | 187、220-232 |
| 帧率白名单 | `DisplayHardware/HWComposer.cpp` | `getModes` 267-293、`setActiveModeWithConstraints` 605-616 |
| DOZE 覆盖 | `DisplayHardware/HWComposer.cpp` | `setPowerMode` 555-603 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant OL as OutputLayer
    participant O as Output
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant HAL as Composer HAL
    participant PA as PowerAdvisor
    Note over SF,HAL: 定制分 SF 决策层与 HAL 接口层 改错层会被覆盖
    SF->>OL: 强制 Client 定制点 writeCompositionTypeToHWC 行649-673
    OL->>OL: isClientCompositionForced 行764-767 判 forceClientComposition 或圆角层
    OL->>OL: 命中则 requestedCompositionType 改 CLIENT 行656 再去重 行662-663
    SF->>SF: 虚拟屏路径 enableHalVirtualDisplays 行916-924 行648-657 行3519-3528
    alt 不启用 HAL 虚拟屏
        SF->>OL: acquireVirtualDisplay 落到 GPU 生成器
    end
    HWC->>HWC: shouldIgnoreHotplugConnect 行885-900 过滤无 identification 或 legacy 超两屏
    HWC->>C2D: getDisplayVsyncPeriod 行333 先判 isVsyncPeriodSwitchSupported 行337
    C2D->>HAL: setVsyncEnabled 行372-393
    HWC->>HWC: getModes 行267-293 与 setActiveModeWithConstraints 行605-616 帧率白名单
    HWC->>C2D: setPowerMode 行555-603 覆盖 DOZE 支持
    C2D->>HAL: 下发电源模式 必须有属性开关与回退
    OL->>OL: secure 层与 ROT_INVALID 触发 force client 行309-311
    SF->>PA: PowerAdvisor 行187 行220-232
    C2D->>C2D: getChangedCompositionTypes 行161-189 plane 调试
    O->>O: 采样日志限流 行793-820 行851
    Note over SF,OL: 开关放判定函数最外层 关闭时完全走原生分支
```
**看图要点**：十个案例分为合成、VSync 与帧率、电源、虚拟屏与热插拔、secure、观测六类，分别落在 SF 决策层与 HAL 接口层；强制 Client 加在 `isClientCompositionForced` 复用去重，高风险 hook 都要属性开关加回退。

---

## Stage 1：先建立「职责面 → hook 点」的映射

**打开**：`hwc/08_customization/HWC深度定制实战.md` 的 1.4 定制切入点地图、2.1 hook 点总表。

**先看什么（带着问题）**：十个案例分别落在哪个职责面（合成/VSync/电源/虚拟屏/secure/观测）？哪些是「SF 决策层」，哪些是「HAL 接口层」？

**答案要点（读完核对）**：
1. 合成类（强制 Client、plane 调试、secure）落在 CompositionEngine/OutputLayer/HWC2。
2. VSync/帧率/电源类落在 HWComposer/Scheduler/PowerAdvisor。
3. 虚拟屏/热插拔落在 SurfaceFlinger/HWComposer 的显示管理。
4. 观测类落在 Output/HWC2 的写状态路径。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant OL as OutputLayer
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant SCH as Scheduler
    participant PA as PowerAdvisor
    SF->>OL: 合成类 hook 强制 Client plane 调试 secure
    OL-->>SF: isClientCompositionForced 行764-767
    SF->>HWC: 电源与 VSync 类 hook
    HWC->>SCH: getDisplayVsyncPeriod 行333 setVsyncEnabled 行372
    HWC->>PA: PowerAdvisor 行187 行220-232
    SF->>SF: 虚拟屏与热插拔类 hook 落在 SurfaceFlinger 与 HWComposer 显示管理
    HWC->>C2D: shouldIgnoreHotplugConnect 行885-900
    SF->>SF: 观测类 hook 落在 Output 与 HWC2 写状态路径
    C2D->>C2D: getChangedCompositionTypes 行161-189
    Note over SF,HWC: 强制 Client 不直接改 HAL 因 HAL 只给建议 SF 才是决策者
```
**看图要点**：先按职责面定位 hook 层——强制 Client、plane、secure 在 CompositionEngine/OutputLayer/HWC2，VSync 与电源在 HWComposer/Scheduler/PowerAdvisor，虚拟屏与热插拔在 SurfaceFlinger/HWComposer。

**自测问题**：为什么「强制 Client」不直接改 HAL，而要改 `isClientCompositionForced`？（提示：HAL 只给建议，SF 才是决策者。）

---

## Stage 2：读「强制 Client」这条最短的定制链

**打开**：`CompositionEngine/src/OutputLayer.cpp` 行 **649-673**、**764-767**。

**先看什么（带着问题）**：`writeCompositionTypeToHWC` 在什么时候把类型覆写成 CLIENT？`isClientCompositionForced` 的两个条件是什么？为什么开关要加在判定函数里？

**答案要点（读完核对）**：
1. 649-673：`isClientCompositionForced` 命中就把 `requestedCompositionType` 改为 `CLIENT`（656），再走 662-663 的去重。
2. 764-767：`forceClientComposition` 或「圆角层且非 peek-through」会强制 CLIENT。
3. 开关加在 764-767，能复用去重逻辑，且不影响 validate/present 握手；加在 666 之后会绕过去重、每帧重发。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant OL as OutputLayer
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    OL->>OL: writeCompositionTypeToHWC 行649-673
    OL->>OL: isClientCompositionForced 行764-767
    alt forceClientComposition 为真
        OL->>OL: 强制 CLIENT
    else 圆角层且非 peek-through
        OL->>OL: 强制 CLIENT
    else 普通层
        OL->>OL: 保留 requestedCompositionType
    end
    OL->>OL: 命中则 requestedCompositionType 改为 CLIENT 行656
    OL->>OL: 走行662-663 的去重逻辑
    OL->>HWC: 写状态进 HWC 命令缓冲
    HWC->>C2D: validate 与 present 握手
    Note over OL: 开关加在 764-767 复用去重且不影响握手 加在 666 之后会绕过去重每帧重发
```
**看图要点**：`writeCompositionTypeToHWC` 中调用 `isClientCompositionForced`，命中则把 `requestedCompositionType` 改成 CLIENT 再走去重；开关放在 764-767 才能复用去重且不影响 validate/present 握手。

**自测问题**：如果只改 `setCompositionType` 的调用参数，会有什么副作用？（提示：change 列表与去重。）

---

## Stage 3：读「虚拟屏 GPU」与「热插拔」两个显示管理 hook

**打开**：`SurfaceFlinger.cpp` 行 **916-924**、**648-657**、**3519-3528**；`HWComposer.cpp` 行 **885-900**。

**先看什么（带着问题）**：虚拟屏走 HWC 还是 GPU 由谁决定？`enableHalVirtualDisplays` 的 inUse 告警说明什么？热插拔过滤的两个条件是什么？

**答案要点（读完核对）**：
1. 916-924 决定是否 `enableHalVirtualDisplays(true)`；不启用时 `acquireVirtualDisplay` 不从 HAL 生成器取 id，虚拟屏落到 GPU。
2. 648-657 的 `generator->inUse()` 告警：使用中强关会丢帧，开关只应在 init 期生效。
3. 885-900：没有 identification 数据、或 legacy 模式超过两个 display，会忽略 hotplug。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant GEN as VirtualDisplay生成器
    participant HWC as HWComposer
    SF->>SF: 决定是否 enableHalVirtualDisplays true 行916-924
    alt 启用 HAL 虚拟屏
        SF->>GEN: acquireVirtualDisplay 从 HAL 生成器取 id
    else 不启用
        SF->>SF: 虚拟屏落到 GPU 生成器
    end
    Note over SF,GEN: 行648-657 generator inUse 告警 使用中强关会丢帧 开关只在 init 期生效
    SF->>HWC: 显示管理 hook
    HWC->>HWC: shouldIgnoreHotplugConnect 行885-900
    alt 没有 identification 数据
        HWC->>HWC: 忽略 hotplug
    else legacy 模式超过两个 display
        HWC->>HWC: 忽略 hotplug
    end
    Note over SF: 按包名切虚拟屏路径要同步 setNextDisplayUsage 决定 buffer 分配与合成路径
```
**看图要点**：是否 `enableHalVirtualDisplays` 决定虚拟屏走 HAL 生成器还是 GPU 生成器，开关只能在 init 期生效；`shouldIgnoreHotplugConnect` 过滤无 identification 或 legacy 超过两个 display 的热插拔。

**自测问题**：为什么「按包名切虚拟屏路径」要同步 `setNextDisplayUsage`？（提示：usage 决定 buffer 分配与合成路径。）

---

## Stage 4：读「VSync/帧率/电源」三个高险 hook

**打开**：`HWComposer.cpp` 行 **333-347**、**372-393**、**267-293**、**605-616**、**555-603**；`PowerAdvisor.cpp` 行 **187**、**220-232**。

**先看什么（带着问题）**：VSync period 覆盖的能力闸门在哪？帧率白名单过滤的是 configId 还是 mode？DOZE 覆盖为什么风险最高？

**答案要点（读完核对）**：
1. `getDisplayVsyncPeriod`（333）先判 `isVsyncPeriodSwitchSupported`（337），不支持直接返回 `INVALID_OPERATION`；覆盖要放在能力闸门之后。
2. `getModes`（267）与 `setActiveModeWithConstraints`（605）是帧率 config 的白名单落点；过滤错会让显示模式不匹配。
3. `setPowerMode`（555）覆盖 DOZE 支持会直接影响息屏/AOD，风险最高；必须有属性开关与回退。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    participant HAL as Composer HAL
    SF->>HWC: getDisplayVsyncPeriod 行333
    HWC->>HWC: 判 isVsyncPeriodSwitchSupported 行337
    alt 不支持
        HWC-->>SF: 返回 INVALID_OPERATION 覆盖必须放能力闸门之后
    else 支持
        HWC->>C2D: 读取或覆盖 period
    end
    SF->>HWC: setVsyncEnabled 行372-393 同步周期 使能状态与相位
    HWC->>C2D: getModes 行267-293 与 setActiveModeWithConstraints 行605-616 帧率白名单
    C2D->>HAL: 过滤 configId 与 mode 避免显示模式不匹配
    HWC->>C2D: setPowerMode 行555-603 覆盖 DOZE 支持
    C2D->>HAL: 下发电源模式 影响息屏与 AOD 风险最高 必须有属性开关与回退
```
**看图要点**：`getDisplayVsyncPeriod` 先过 `isVsyncPeriodSwitchSupported` 能力闸门；帧率白名单落在 `getModes` 与 `setActiveModeWithConstraints`；`setPowerMode` 覆盖 DOZE 风险最高。

**自测问题**：VSync period 覆盖为什么要同时考虑 `setVsyncEnabled`？（提示：周期变了，使能状态/相位要同步。）

---

## Stage 5：读「secure/采样/观测」与回退模板

**打开**：`OutputLayer.cpp` 行 **309-311**；`Output.cpp` 行 **793-820**、**851**；`HWC2.cpp` 行 **161-189**；`08` 专题的 2.7 属性开关模板。

**先看什么（带着问题）**：secure 层为什么必须回退 CLIENT？layer 采样日志加在哪不会拖慢主链？属性开关应该放在判定前还是判定后？

**答案要点（读完核对）**：
1. 309-311：secure 层与 `ROT_INVALID` 会触发 force client；放宽 secure 白名单会带来安全风险。
2. 793-820/851：采样日志应在写状态路径做限流，不要每层每帧全量打印。
3. 开关放在判定函数最外层，关闭时完全走原生分支；同时准备 `persist.sys.hwc.*` 与代码回退两层。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant OL as OutputLayer
    participant O as Output
    participant HWC as HWComposer
    participant C2D as Hwc2 Display
    OL->>OL: 读 secure 行309-311
    alt secure 层或 ROT_INVALID
        OL->>OL: 触发 force client 回退 CLIENT 保护受保护内容
    else 普通层
        OL->>OL: 走正常 HWC 能力判定
    end
    Note over OL: 放宽 secure 白名单会让受保护内容被 GPU 读到普通内存 属极高风险
    O->>O: layer 采样日志 行793-820 行851
    alt 采样开关打开且命中限流
        O->>C2D: 输出采样日志
    else 未命中限流
        O->>O: 跳过打印 不拖慢主链
    end
    SF->>SF: 属性开关 persist.sys.hwc 放判定函数最外层 关闭时走原生分支
    HWC->>C2D: getChangedCompositionTypes 行161-189 观测变化
    Note over SF,OL: 回退两层 属性开关与代码回退 灰度上线
```
**看图要点**：secure 层与 `ROT_INVALID` 强制 CLIENT，白名单放宽属极高风险；采样日志走限流，属性开关放判定最外层并配合代码回退两层。

**自测问题**：为什么 secure 白名单属于「极高风险」？（提示：受保护内容可能被 GPU 读到普通内存。）

---

## 读码练习：把 hook 选择讲清楚

1. 不看文档，把 10 个案例映射到职责面。
   - 参考：合成/VSync/电源/虚拟屏/secure/观测六类。
2. 强制 Client 为什么改 `isClientCompositionForced`？
   - 参考：复用去重、不影响 validate/present 握手。
3. 虚拟屏开关为什么只能在 init 期？
   - 参考：`generator->inUse()` 时强关会丢帧。
4. 哪些 hook 属于极高风险？
   - 参考：secure 白名单、DOZE 覆盖、热插拔拦截、VSync period。
5. 回退方案至少要有哪两层？
   - 参考：属性开关 + 代码回退/灰度。

| 现象 | 先看 | 可能根因 |
|---|---|---|
| 开关不生效 | hook 位置 | 加在去重之后/被 HAL 覆盖 |
| 使用中切虚拟屏丢帧 | `enableHalVirtualDisplays` | inUse 强关 |
| secure 内容被截 | OutputLayer 309-311 | 白名单放宽 |
| 息屏异常 | setPowerMode | DOZE 覆盖与 HAL 能力冲突 |

## 读码时间盒与产出物

建议把每个 Stage 控制在 15-20 分钟，读完必须留下「可复述的一句话 + 一个行号」：

| Stage | 时间盒 | 读完产出物 |
|---|---|---|
| 1 职责面映射 | 20 分钟 | 一句主链概括 + 1 个关键行号 |
| 2 强制 Client | 20 分钟 | 一张对象关系图 + 1 个分支条件 |
| 3 虚拟屏/热插拔 | 20 分钟 | 一条失败路径 + 1 个排查命令 |
| 4 VSync/电源 | 20 分钟 | 一个可验证的 dumpsys/log 字段 |
| 5 回退模板 | 20 分钟 | 一个可回退的定制点 |

**产出物检查**：

- 能否不看文档，用 30 秒讲清本 Stage 的主链？
- 能否在源码里指出「改这里会影响谁」？
- 能否说出一个「如果这里失败，现象是什么」？

## 卡点清单

- **hook 点分两类**：SF 决策层（OutputLayer/CompositionEngine）与 HAL 接口层（HWComposer/HWC2）；改错层会导致「看起来生效、实际被覆盖」。
- **开关位置决定是否复用去重**：强制 Client 必须加在 `isClientCompositionForced`。
- **虚拟屏开关只应在 init 期**：`inUse` 时强关会丢帧。
- **VSync/帧率/DOZE 是高风险区**：必须有属性开关、灰度与回退。
- **本基线 MTK 有 `#ifdef MTK_*` 分支**：读主链时先跳过厂商块，定制时再按分支定位。

## 通关标准

1. 能把 10 个案例映射到职责面与文件/行号。
2. 能讲清「强制 Client」为什么改 `isClientCompositionForced`。
3. 能说出虚拟屏 GPU 路径的开关与风险。
4. 能给出至少 3 个高风险 hook 的回退方案。
5. 能回答本文 5 个自测问题。

## 回到专题

回看 [`hwc/08_customization/HWC深度定制实战.md`](../08_customization/HWC深度定制实战.md) 的 1.4、2.1-2.7；配套代码去 [`hwc/demos/`](../demos/README.md) 找对应 10 章 Demo。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
