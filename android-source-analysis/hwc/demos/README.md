# HWC 定制实战 Demo 库（可照抄落地）

> 导航：[总目录](../../README.md) · [HWC](../README.md) · [← 返回上一层](../README.md)

> 本目录是 `hwc/08_customization`（深度定制实战）的**可执行配套**：10 个案例各一份独立文档，固定 10 章结构——场景与需求、AOSP 原生实现全景、原生能力边界、方案选型、完整实现、集成编译、验证方法、排错表、风险回退、延伸问答。
>
> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录。所有行号均由远端源码实测取得。

## 一、Demo 清单

| # | Demo | 核心落点 | 技术路线 | 风险 | 行数 |
|---|---|---|---|---|---|
| 01 | [强制 Client 合成开关](01_force_client/强制Client合成开关Demo.md) | `OutputLayer.cpp:764-767` | 属性开关 + 判定函数入口 | 中 | 596 |
| 02 | [虚拟屏强制 GPU 路径](02_virtual_display_gpu/虚拟屏强制GPU路径Demo.md) | `SurfaceFlinger.cpp:648-657` | 已有属性 + 名称白名单 | 中 | 531 |
| 03 | [VSync 周期覆盖](03_vsync_period_override/VSync周期覆盖Demo.md) | `HWComposer.cpp:333-347` | config 白名单 + 调试覆盖 | 高 | 515 |
| 04 | [热插拔拦截](04_hotplug_filter/热插拔拦截Demo.md) | `HWComposer.cpp:885-900` | HWDisplayId 白名单 | 高 | 532 |
| 05 | [plane 回退观测](05_plane_debug/plane回退观测Demo.md) | `HWC2.cpp:161-189` | 计数器 + 汇总日志 | 低 | 473 |
| 06 | [secure 显示白名单](06_secure_whitelist/secure显示白名单Demo.md) | `OutputLayer.cpp:309-311` | 层名前缀白名单 + 审计 | **极高** | 462 |
| 07 | [layer 采样日志](07_layer_sampling/layer采样日志Demo.md) | `Output.cpp:793-830` | 限流采样 + 紧凑格式 | 低 | 485 |
| 08 | [PowerHint 场景白名单](08_powerhint_scene/PowerHint场景白名单Demo.md) | `PowerAdvisor.cpp:186-190` | 场景判定 + 刷新率阈值 | 中 | 467 |
| 09 | [帧率 config 白名单](09_refresh_whitelist/帧率config白名单Demo.md) | `HWComposer.cpp:267-293` | vsyncPeriod 白名单 | 中 | 515 |
| 10 | [DOZE 能力覆盖](10_doze_override/DOZE能力覆盖Demo.md) | `HWComposer.cpp:555-603` | 分模式覆盖 + 强告警 | **极高** | 517 |

> **按风险排序使用建议**：05、07、01、02 可以放心开；03、04、08、09 需产品确认；06、10 必须拿到硬件规格书并做长期验证。

## 二、十个案例的共同结构

每篇都回答同样六个问题，便于横向对比：

1. **改哪里**：给出文件、方法、真实行号，并说明为什么是这里而不是别处。
2. **原生怎么做的**：完整调用链与时序图，先讲清机制再动手。
3. **原生边界**：明确写出「原生已经支持什么」「缺什么」「为什么不做」，避免重复造轮子。
4. **为什么这样选**：至少两个方案的对比表，含被否决方案的具体缺陷。
5. **怎么验证**：`adb` 命令 + 预期现象 + 数据口径，不只给命令。
6. **怎么回退**：属性开关 + 代码回退 + 紧急处置。

## 三、环境准备（通用）

**前置**：能编译系统镜像的环境（源码树已同步、`lunch` 完成），目标机可 `adb root`。

```bash
# 1. 源码树
cd /path/to/aosp
source build/envsetup.sh
lunch <目标产品>

# 2. 编 SF 与 CompositionEngine
mmm frameworks/native/services/surfaceflinger -j$(nproc)

# 3. 部署
adb root && adb remount
adb push out/target/product/<产品>/system/bin/surfaceflinger /system/bin/
adb shell stop surfaceflinger && adb shell start surfaceflinger
```

**属性权限**：所有 demo 用 `persist.sys.sf.demo.*` 前缀，需要在 `property_contexts` 声明：

```
persist.sys.sf.demo. u:object_r:system_prop:s0 exact string
```

## 四、案例索引（按问题类型）

| 你想解决 | 看哪篇 |
|---|---|
| 画面异常，怀疑硬件合成 | [01 强制 Client 合成](01_force_client/强制Client合成开关Demo.md) |
| 录屏/投屏走哪条路径 | [02 虚拟屏强制 GPU](02_virtual_display_gpu/虚拟屏强制GPU路径Demo.md) |
| 想固定或覆盖刷新率 | [03 VSync 周期覆盖](03_vsync_period_override/VSync周期覆盖Demo.md) |
| 插了不该插的屏 | [04 热插拔拦截](04_hotplug_filter/热插拔拦截Demo.md) |
| 层被 GPU 合成了，不知道为什么 | [05 plane 回退观测](05_plane_debug/plane回退观测Demo.md) |
| DRM/secure 内容回退问题 | [06 secure 显示白名单](06_secure_whitelist/secure显示白名单Demo.md) |
| 现场卡顿，需要图层快照 | [07 layer 采样日志](07_layer_sampling/layer采样日志Demo.md) |
| ADPF 调频不想要 | [08 PowerHint 场景白名单](08_powerhint_scene/PowerHint场景白名单Demo.md) |
| 限制可选帧率档位 | [09 帧率 config 白名单](09_refresh_whitelist/帧率config白名单Demo.md) |
| AOD / 待机不进 DOZE | [10 DOZE 能力覆盖](10_doze_override/DOZE能力覆盖Demo.md) |

## 五、与专题的对应关系

| Demo | 依赖的机制专题 |
|---|---|
| 01 | `hwc/04` validate 与 present、`hwc/05` 合成决策 |
| 02 | `hwc/06` FramebufferSurface 与 VirtualDisplay |
| 03 / 09 | `hwc/07` VSync 与电源管理 |
| 04 | `hwc/01` 体系架构、`hwc/03` Layer 与 Display 生命周期 |
| 05 | `hwc/02` ComposerHAL、`hwc/04` validate |
| 06 | `hwc/05` 合成决策 |
| 07 | `hwc/04` validate 与 present |
| 08 | `hwc/07` VSync 与电源管理 |
| 10 | `hwc/07` VSync 与电源管理 |
