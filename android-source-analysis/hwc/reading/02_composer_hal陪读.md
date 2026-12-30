# ComposerHAL 与 AIDL/HIDL · 源码陪读

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> **对应专题**：[`hwc/02_composer_hal/ComposerHAL与AIDL_HIDL.md`](../02_composer_hal/ComposerHAL与AIDL_HIDL.md)
> **前置知识**：知道 AIDL 与 HIDL 的区别；了解「命令缓冲/批处理」的概念；读过专题 01 的 `HWComposer` 封装。
> **预计时长**：50-70 分钟。
> **源码基线**：Android 13 / TP1A（MTK 定制分支）；行号实测。联系邮箱：`lzxDchaser@126.com`。

**关键行号速查表**：

| 环节 | 文件 | 行号 |
|---|---|---|
| Composer 工厂 | `.../DisplayHardware/ComposerHal.cpp` | 28 |
| 纯虚接口 `Composer` | `.../DisplayHardware/ComposerHal.h` | 87 |
| 可选能力 `OptionalFeature` | 同上 | 93 |
| `isSupported` | 同上 | 102 |
| `executeCommands` | 同上 | 115 |
| `validateDisplay` | 同上 | 170 |
| `presentDisplay` | 同上 | 149 |
| AIDL 实现类 | `.../DisplayHardware/AidlComposerHal.h` | 55 |
| HIDL 实现类 | `.../DisplayHardware/HidlComposerHal.h` | 165 |
| 64KiB 写缓冲 | `AidlComposerHal.h` / `HidlComposerHal.h` | 245 / 368 |

**全景时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant F as Composer 工厂
    participant AC as AidlComposerHal
    participant HC as HidlComposerHal
    participant W as CommandWriter
    participant HAL as Composer HAL
    SF->>HWC: 创建 HWComposer
    HWC->>F: Composer create serviceName 行28
    F->>F: AServiceManager_isDeclared 判断 AIDL 服务
    alt AIDL 声明且创建成功
        F->>AC: 创建 AIDL 实现 行55
    else 不存在或创建失败
        F->>HC: 回退 HIDL 2.1-2.4 行165
    end
    HWC->>F: 设定层属性经 Composer 接口写缓冲
    F->>W: 写命令缓冲 初始 64KiB 行245 或 行368
    HWC->>F: validateDisplay 行170 触发 executeCommands 行115
    F->>HAL: 跨进程提交第一批命令
    HAL-->>HWC: 返回 change 列表
    HWC->>F: presentDisplay 行149 再次触发 executeCommands
    F->>HAL: 跨进程提交第二批命令
    HAL-->>HWC: 返回 present fence
    Note over F,HAL: 一帧通常只跨进程两次 validate 与 present
    SF->>SF: 用 OptionalFeature 与 isSupported 行102 判断 HAL 能力
    SF->>SF: 运行态以 manifest lshal dumpsys SurfaceFlinger 为准
```
**看图要点**：选轨只在 `Composer::create` 发生一次；属性命令写入 writer 缓冲，validate 与 present 各触发一次跨进程提交，能力判断靠 `OptionalFeature` 与 `isSupported`。

---

## Stage 1：先看唯一选轨点

**打开**：`源码根目录/frameworks/native/services/surfaceflinger/DisplayHardware/ComposerHal.cpp` 行 **21-60**。

**先看什么（带着问题）**：AIDL 与 HIDL 的判断条件是什么？如果两个服务都声明了，会选谁？失败时怎么回退？

**答案要点（读完核对）**：
1. `Composer::create`（28）先尝试 AIDL composer 服务；`AServiceManager_isDeclared` 判断服务是否存在。
2. 不存在或创建失败时回退 HIDL 2.1-2.4；两条轨道的 `Composer` 纯虚接口相同，所以上层无感。
3. 选轨只发生一次，后续所有命令都走选中的实现；不要在 `HWComposer` 里再做版本判断。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant HWC as HWComposer
    participant F as Composer 工厂
    participant AC as AidlComposerHal
    participant HC as HidlComposerHal
    HWC->>F: Composer create serviceName ComposerHal.cpp 行28
    F->>F: AServiceManager_isDeclared 判断 AIDL 服务是否存在
    alt AIDL 服务已声明且创建成功
        F->>AC: 创建 AIDL 实现 AidlComposerHal 行55
        AC-->>HWC: 返回 Composer 实例
    else 服务不存在或创建失败
        F->>HC: 回退 HIDL 2.1-2.4 HidlComposerHal 行165
        HC-->>HWC: 返回同接口 Composer 实例
    end
    Note over HWC,F: 两条轨道 Composer 纯虚接口相同 ComposerHal.h 行87
    Note over HWC,F: 选轨只发生一次 后续命令都走选中的实现
```
**看图要点**：`Composer::create` 先试 AIDL 服务，不存在或创建失败才回退 HIDL，两层实现共享同一套 `Composer` 纯虚接口。

**自测问题**：如果设备同时声明 AIDL 与 HIDL composer，但 AIDL 服务启动失败，SF 会怎么办？（提示：看 `create` 的异常分支。）

---

## Stage 2：Composer 纯虚接口的「命令缓冲」契约

**打开**：`.../DisplayHardware/ComposerHal.h` 行 **87-180**。

**先看什么（带着问题）**：为什么 `setLayer*` 方法大多没有返回值？`executeCommands` 什么时候被调用？`OptionalFeature` 解决什么问题？

**答案要点（读完核对）**：
1. `Composer` 把「设置属性」和「提交」分开：`setLayerCompositionType` 等只把命令写进 writer 缓冲，`executeCommands`（115）才真正跨进程提交。
2. `validateDisplay`（170）与 `presentDisplay`（149）内部会触发 `executeCommands`；所以一帧通常只跨进程两次（validate、present），而不是每个属性一次。
3. `OptionalFeature`（93）+ `isSupported`（102）让 SF 按 HAL 能力走不同分支，避免硬编码「某版本一定支持某功能」。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant HWC as HWComposer
    participant C as Composer 接口
    participant W as CommandWriter
    participant HAL as Composer HAL
    HWC->>C: setLayerCompositionType 等 setLayer 属性
    C->>W: 只把命令写进 writer 缓冲 不跨进程
    Note over C,W: 连续设置多个 layer 属性只写缓冲 不逐条跨进程
    HWC->>C: validateDisplay 行170
    C->>W: 触发提交 executeCommands 行115
    W->>HAL: 一次跨进程提交本帧属性
    HAL-->>HWC: 返回校验结果
    HWC->>C: presentDisplay 行149
    C->>W: 再次触发 executeCommands 行115
    W->>HAL: 第二次跨进程提交
    HAL-->>HWC: 返回 present 结果
    HWC->>C: isSupported OptionalFeature 行93 行102
    C-->>HWC: 返回是否支持 按能力走分支
```
**看图要点**：`setLayer*` 只写缓冲，`executeCommands` 才是跨进程提交点；validate 与 present 各提交一次，能力判断通过 `isSupported` 查 `OptionalFeature`。

**自测问题**：如果在一帧里连续设置 100 个 layer 属性，会跨进程 100 次吗？（提示：看 writer 的批量提交。）

---

## Stage 3：AIDL 与 HIDL 的实现差异

**打开**：`.../DisplayHardware/AidlComposerHal.h` 行 **55-260**；`.../DisplayHardware/HidlComposerHal.h` 行 **165-380**。

**先看什么（带着问题）**：两边的命令缓冲分别是什么类型？64KiB 常量为什么一样？AIDL 的强类型命令列表比 HIDL 的二进制流多了什么开销/好处？

**答案要点（读完核对）**：
1. AIDL 用 `ComposerClientWriter` + `DisplayCommand` 强类型列表；HIDL 用 `CommandWriterBase` + 二进制命令流。
2. 两边的 `kWriterInitialSize` 都是 `64 * 1024 / sizeof(uint32_t) - 16`（245/368），为读写指针预留空间；这是历史约定，不是巧合。
3. AIDL 强类型更易调试、跨版本兼容更好；HIDL 二进制更紧凑，但解析耦合在 `CommandReader` 里。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant HWC as HWComposer
    participant AC as AidlComposerHal
    participant HC as HidlComposerHal
    participant CW as ComposerClientWriter
    participant DC as DisplayCommand
    participant BW as CommandWriterBase
    participant CR as CommandReader
    HWC->>AC: executeCommands 提交命令缓冲
    AC->>CW: 使用 ComposerClientWriter 写强类型命令
    CW->>DC: 生成 DisplayCommand 强类型列表
    HWC->>HC: executeCommands 提交命令缓冲
    HC->>BW: 使用 CommandWriterBase 写二进制命令流
    BW->>CR: HAL 侧 CommandReader 解析二进制流
    Note over AC,HC: 两边 kWriterInitialSize 均为 64KiB 计算式 行245 与 行368
    alt 需要调试或跨版本兼容
        AC->>AC: 强类型更易调试 跨版本兼容更好
    else 追求紧凑
        HC->>HC: 二进制流更紧凑 解析耦合在 CommandReader
    end
    Note over HWC: executeCommands 返回错误不可忽略 HAL 可能拒绝某层 composition type 需要回退
```
**看图要点**：AIDL 走 `ComposerClientWriter` 加 `DisplayCommand` 强类型列表，HIDL 走 `CommandWriterBase` 二进制流，64KiB 常量两边一致但类型不同。

**自测问题**：为什么 `executeCommands` 的返回错误不能简单忽略？（提示：HAL 可能拒绝某个 layer 的 composition type，需要回退。）

---

## Stage 4：validate → present 的两次提交

**打开**：`.../DisplayHardware/HWC2.cpp` 行 **121-190**、**383-470**、**539-570**；`HWComposer.cpp` 行 **516-560**。

**先看什么（带着问题）**：`validateDisplay` 返回的 change 列表是什么？`acceptChanges` 为什么必须在 present 之前？release fence 从哪来？

**答案要点（读完核对）**：
1. `Display::validate`（539）触发 HAL 校验，`getChangedCompositionTypes`（161）拿回 HAL 改过的 composition type；SF 据此决定哪些层回退 GPU。
2. `Display::acceptChanges`（121）把校验结果固化；不调用就 present，HAL 会认为状态不一致。
3. `Display::present`（414）返回 present fence；`getReleaseFences`（383）拿每个 layer 的 release fence，`HWComposer::presentAndGetReleaseFences`（516）统一收口。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant SF as SurfaceFlinger
    participant HWC as HWComposer
    participant D as Hwc2 Display
    participant HAL as Composer HAL
    SF->>HWC: composite 一帧
    HWC->>D: Display validate 行539 触发 HAL 校验
    D->>HAL: 校验 plane 与 layer 状态
    HAL-->>D: 返回 change 列表
    HWC->>D: getChangedCompositionTypes 行161 取 HAL 改过的 composition type
    D-->>HWC: 返回变更层与新类型
    HWC->>D: Display acceptChanges 行121 固化校验结果
    Note over HWC,D: 不调用 acceptChanges 就 present HAL 会认为状态不一致
    HWC->>D: Display present 行414
    D-->>HWC: 返回 present fence
    HWC->>D: getReleaseFences 行383 拿每个 layer 的 release fence
    D-->>HWC: 返回 release fences
    HWC->>HWC: HWComposer presentAndGetReleaseFences 行516 统一收口
    HWC-->>SF: 返回 present 与 release fence
```
**看图要点**：一帧是 validate 预演 → 取 change 列表 → acceptChanges 固化 → present 翻转，present fence 和每层 release fence 由 `presentAndGetReleaseFences` 一起收口。

**自测问题**：`validateDisplay` 之后、`presentDisplay` 之前，SF 还能改 layer 属性吗？（提示：change 列表已经固化，改了要重新 validate。）

---

## Stage 5：本基线怎么确认走的是 AIDL 还是 HIDL

**打开**：设备上的 `lshal` / `dumpsys SurfaceFlinger`；源码侧 `device/*/manifest.xml` 与 `hardware/interfaces/graphics/composer/`。

**先看什么（带着问题）**：manifest 声明了哪些 composer 实例？`dumpsys SurfaceFlinger` 里 HWC 的版本/服务名是什么？

**答案要点（读完核对）**：
1. `hardware/interfaces/graphics/composer/` 在本基线同时有 `2.1`-`2.4` 与 `aidl`；运行期只加载一条。
2. `dumpsys SurfaceFlinger` 的 HWC 段会打印 composer 服务名与版本；`lshal | grep composer` 看服务实例。
3. 不要凭源码目录判断运行态；以设备 manifest + `lshal` + dumpsys 为准。

**本 Stage 时序图**：
```mermaid
sequenceDiagram
    participant ADB as adb shell
    participant LH as lshal
    participant DS as dumpsys SurfaceFlinger
    participant MF as manifest.xml
    participant SRC as 源码目录
    participant SF as SurfaceFlinger
    ADB->>LH: lshal 查看 composer 服务实例
    LH-->>ADB: 列出声明的 composer 服务
    ADB->>DS: dumpsys SurfaceFlinger
    DS-->>ADB: HWC 段打印 composer 服务名与版本
    ADB->>MF: 查 device manifest.xml 声明了哪些 composer 实例
    MF-->>ADB: 返回声明列表
    Note over SRC: hardware interfaces graphics composer 同时有 2.1-2.4 与 aidl 运行期只加载一条
    alt lshal 看不到 AIDL composer
        SF->>SF: 走 Composer create 行28 回退 HIDL 2.1-2.4
    else lshal 能看到 AIDL composer
        SF->>SF: 走 AIDL composer 实现
    end
    Note over ADB: 不要凭源码目录判断运行态 以 manifest lshal dumpsys 为准
```
**看图要点**：源码目录不能代表运行态，必须用 `lshal`、设备 `manifest.xml` 与 `dumpsys SurfaceFlinger` 三处互相印证。

**自测问题**：如果 `lshal` 看不到 AIDL composer，但源码目录存在，SF 会走哪条？（提示：HIDL 回退。）

---

## 读码练习：把选轨与批处理讲清楚

1. 不看文档，说出 AIDL/HIDL 的选轨条件与回退顺序。
   - 参考：先 AIDL，`AServiceManager_isDeclared` 不满足则 HIDL；失败再回退。
2. 如果两个 composer 服务都声明，SF 一定选 AIDL 吗？
   - 参考：先尝试 AIDL；创建失败才回退，不是「无条件优先」。
3. 如果一帧设置 1000 个属性，命令缓冲会溢出吗？
   - 参考：writer 会扩容/分批；64KiB 只是初始大小，溢出会触发额外提交。
4. 如果 `executeCommands` 返回错误，SF 还能继续 present 吗？
   - 参考：不能，状态未提交；SF 会记录错误并走回退/重试。
5. `OptionalFeature` 与版本号判断有什么区别？
   - 参考：能力查询优先于版本假设，HAL 可选择性支持某功能。

| 现象 | 先看 | 可能根因 |
|---|---|---|
| 花屏/错层 | `executeCommands` 返回 | 命令未提交、类型映射错 |
| 某功能不生效 | `isSupported` | HAL 不支持该 OptionalFeature |
| 跨进程频繁 | writer 缓冲 | 每属性一次提交、未批量 |
| 版本判断错 | `Composer::create` | 服务声明与实际实现不一致 |

## 读码时间盒与产出物

建议把每个 Stage 控制在 15-20 分钟，读完必须留下「可复述的一句话 + 一个行号」：

| Stage | 时间盒 | 读完产出物 |
|---|---|---|
| 1 选轨 | 20 分钟 | 一句主链概括 + 1 个关键行号 |
| 2 命令缓冲 | 20 分钟 | 一张对象关系图 + 1 个分支条件 |
| 3 AIDL/HIDL | 20 分钟 | 一条失败路径 + 1 个排查命令 |
| 4 validate/present | 20 分钟 | 一个可验证的 dumpsys/log 字段 |
| 5 运行态确认 | 20 分钟 | 一个可回退的定制点 |

**产出物检查**：

- 能否不看文档，用 30 秒讲清本 Stage 的主链？
- 能否在源码里指出「改这里会影响谁」？
- 能否说出一个「如果这里失败，现象是什么」？

## 卡点清单

- **`ComposerHal.h` 与 `ComposerHal.cpp` 不是同一个类**：头文件是接口，cpp 只有工厂与少量公共逻辑。
- **AIDL/HIDL 的 writer 常量相同但类型不同**：不要照抄到另一条轨道。
- **change 列表是「HAL 建议」不是「SF 决定」**：最终 composition type 由 SF 的 CompositionEngine 定。
- **本基线厂商可能改 `Composer::create`**：MTK 可能在选轨前后插厂商 composer；以实际 `dumpsys` 为准。

## 通关标准

1. 能指出选轨唯一入口（`ComposerHal.cpp:28`）。
2. 能讲清「命令写入缓冲、validate/present 才提交」的两阶段模型。
3. 能说出 AIDL/HIDL 实现类与 64KiB 常量的位置。
4. 能回答本文 5 个自测问题。

## 回到专题

回看 [`hwc/02_composer_hal/ComposerHAL与AIDL_HIDL.md`](../02_composer_hal/ComposerHAL与AIDL_HIDL.md) 的 2.1-2.5；下一站读 [03 Layer 与 Display 陪读](03_layer_display陪读.md)。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [HWC 版本演进](../10_version_diff/HWC版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [HWC 调试手册](../11_debugging/HWC调试手册.md)。
