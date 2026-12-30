# Boot 源码陪读专区

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 陪读文档回答「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」，不是专题的缩写。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支）。平台定制统一称「C 平台定制」。
>
> 每篇陪读均配 1 张全景时序图（Stage 1 之前，覆盖全文主线）+ 每个 Stage 1 张局部时序图；「动手验证」类 Stage 画验证流程。

## 一、陪读清单

| # | 陪读 | 对应专题 | 预计时长 | 入口 |
|---|---|---|---|---|
| 01 | init | 02 init | 45 分钟 | [init陪读](01_init/init陪读.md) |
| 02 | ServiceManager | 03 ServiceManager | 40 分钟 | [ServiceManager陪读](02_servicemanager/ServiceManager陪读.md) |
| 03 | Zygote | 04 Zygote | 45 分钟 | [Zygote陪读](03_zygote/Zygote陪读.md) |
| 04 | SystemServer | 05 SystemServer | 60 分钟 | [SystemServer陪读](04_systemserver/SystemServer陪读.md) |
| 05 | 开机优化 | 06 开机优化 | 50 分钟 | [开机优化陪读](05_boot_optimization/开机优化陪读.md) |
| 06 | Binder | 09 Binder | 60 分钟 | [Binder陪读](06_binder/Binder陪读.md) |
| 07 | Handler | 10 Handler | 45 分钟 | [Handler陪读](07_handler/Handler陪读.md) |

## 二、建议顺序

1. **先跑通再读码**：先 `adb shell bootstat` / `logcat -b events` 看真实开机事件，再读 01。
2. **按启动链读**：01 → 02 → 03 → 04 → 05，把 init 到 system_server 串起来。
3. **基础补课**：Binder（06）与 Handler（07）可以在读 ServiceManager/SystemServer 前先看。
4. **优化按证据读**：先读 05 开机优化陪读，再回到 02/04/05 找瓶颈。

## 三、读码纪律

- 行号只对本基线负责；社区 AOSP 会有偏移。
- 本基线源码树未包含内核 `drivers/android/binder.c`，Binder 陪读只读用户态与 servicemanager；内核侧按机制描述，不编造行号。
- 不要把 Java Handler/Looper 与 native Looper 混为一谈。
