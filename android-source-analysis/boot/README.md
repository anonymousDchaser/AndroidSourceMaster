# Android 系统启动体系深度分析（Android 13 / TP1A · MTK 定制分支）

> 导航：[总目录](../README.md) · [← 返回上一层](../README.md)

> 一套面向**开机定制与启动排障**的源码分析库：从 bootloader/kernel 交给 init 的第一行代码，到 ServiceManager、Zygote、SystemServer、AMS/PKMS/SF 起来、Launcher 首帧，全部给真实行号、可照抄代码、验证命令与排错表。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。行号由基线源码实测 `grep -n` / `sed -n` 取得。
> 联系邮箱：`lzxDchaser@126.com`。
>
> 每个编号专题另附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」：三区定位 + 费曼 3 轮（讲给门外汉 / 讲给同事扛追问 / 讲给面试官并迁移）。

## 一、这个体系解决什么问题

开机慢、开机卡、服务起不来、Zygote 崩、system_server 崩、Launcher 不出现——这些问题的共同点是：**它们跨进程、跨阶段，单看一个模块永远定位不到**。本体系按「阶段 + 证据」组织：

1. **链路线**：bootloader → kernel → init → servicemanager → zygote → system_server → AMS/ATMS → Launcher。
2. **基础线**：Binder 提供跨进程服务发现与调用；Handler/Looper 提供 Java 层消息循环。
3. **优化线**：boot_progress、bootstat、perfetto、阶段分解与可落地优化。
4. **排障线**：症状 → 阶段 → 命令 → 日志关键字 → 根因。
5. **定制线**：init.rc 服务、SystemService、属性触发、开机动画、服务裁剪与回退。

## 二、启动链路总图

```mermaid
graph LR
    BL["Bootloader"]
    KERNEL["Kernel"]
    INIT["init 第一/第二阶段"]
    SM["servicemanager"]
    ZY["Zygote"]
    SS["system_server"]
    AMS["AMS 与 ATMS"]
    HOME["Launcher 首帧"]
    BL --> KERNEL --> INIT --> SM --> ZY --> SS --> AMS --> HOME
    SS --> PKMS["PKMS 与 WMS 与 SF"]
    BINDER["Binder 驱动与服务发现"] -.-> SM
    BINDER -.-> ZY
    BINDER -.-> SS
    HANDLER["Handler 与 Looper"] -.-> SS
    HANDLER -.-> AMS
```

**一句话链路**：init 拉起 servicemanager 与 zygote；zygote 孵化 system_server；system_server 按 bootstrap/core/other 三阶段启动 AMS/ATMS/PKMS/WMS/SF 等；AMS `systemReady` 后启动 Home，SurfaceFlinger/HWC 把首帧送上屏。

## 三、目录速查

| 目录 | 内容 | 入口 |
|---|---|---|
| `01_overview/` | 全链路、各阶段进程/职责/日志/失败后果 | [Android启动链路总览](01_overview/Android启动链路总览.md) |
| `02_init/` | 两个 stage、init.rc、property、ueventd、SELinux、Service 生命周期 | [init与init.rc](02_init/init与init.rc.md) |
| `03_servicemanager/` | binder 驱动、context manager、服务注册/查询、三种 servicemanager | [ServiceManager与Binder服务注册](03_servicemanager/ServiceManager与Binder服务注册.md) |
| `04_zygote/` | app_process、ZygoteInit、preload、fork、USAP、32/64 位 | [Zygote启动与进程孵化](04_zygote/Zygote启动与进程孵化.md) |
| `05_systemserver/` | main/run、三阶段、SystemServiceManager、boot phase、Watchdog | [SystemServer启动与阶段](05_systemserver/SystemServer启动与阶段.md) |
| `06_boot_optimization/` | 开机测量、阶段分解、并行/延迟/裁剪/预加载、AMS/SF 优化 | [开机优化详解](06_boot_optimization/开机优化详解.md) |
| `07_troubleshooting/` | 启动故障树：boot loop、zygote/system_server crash、service 缺失 | [启动故障树与排障手册](07_troubleshooting/启动故障树与排障手册.md) |
| `08_customization/` | init.rc 服务、SystemService、开机动画、服务裁剪与回退 | [启动定制实战](08_customization/启动定制实战.md) |
| `09_binder/` | Binder 驱动、事务、Parcel、death、线程池、AIDL/HIDL | [Binder机制与跨进程通信](09_binder/Binder机制与跨进程通信.md) |
| `10_handler/` | Looper/MessageQueue/Handler、同步屏障、HandlerThread、AMS/WMS 消息循环 | [Handler_Looper与MessageQueue](10_handler/Handler_Looper与MessageQueue.md) |
| `11_version_diff/` | Android 14/15/16 启动链、16KB、init/Zygote/SystemServer 差异 | [Boot版本演进与Android14-16差异](11_version_diff/Boot版本演进与Android14-16差异.md) |
| `12_debugging/` | logcat -b all、dmesg、bootstat、init/Zygote/SystemServer 调试 | [Boot调试手册](12_debugging/Boot调试手册.md) |
| `demos/` | 6 篇可落地 Demo | [Demo 库](demos/README.md) |
| `reading/` | 7 篇源码陪读，每篇含全景时序图与每 Stage 局部时序图 | [陪读专区](reading/README.md) |

## 四、四条学习路线

### 路线一：第一次跟开机

| 顺序 | 文档 | 先建立什么认知 |
|---|---|---|
| 1 | 01 总览 | 开机经过哪些进程、各自负责什么 |
| 2 | 02 init | init.rc 如何拉起服务、`on boot` 与 `class_start` |
| 3 | 03 ServiceManager | 服务如何被注册与发现 |
| 4 | 04 Zygote | system_server 从哪来 |
| 5 | 05 SystemServer | AMS/PKMS/SF 在哪个阶段起来 |

### 路线二：开机优化

先读 06 的测量方法与阶段分解，再按瓶颈回到 02/04/05，以及 `pkm/10_dexopt`、`ams/01_launch`、`sf/01_overview`。

### 路线三：启动排障

先看 07 的故障树，再用 `bootstat`、`logcat -b all`、`dmesg`、`dumpsys`、`lshal` 固定证据；必要时回到 02/04/05 读失败路径。

### 路线四：定制开发

先看 08 的 init.rc/SystemService 模板，再进 `demos/` 抄代码；所有改动都要求属性开关与回退。

## 五、跨体系基础

- **Binder**：09 讲清 `/dev/binder`、context manager、BC/BR 事务、Parcel、death recipient、fd passing、AIDL/HIDL 与三种 servicemanager；它是 ServiceManager/Zygote/SystemServer 之间通信的地基。
- **Handler**：10 讲清 Java 层 Looper/MessageQueue/Handler、同步屏障、IdleHandler、HandlerThread，以及 AMS/WMS 为什么要专用 Handler 线程；它是 SystemServer 与 App 主线程消息模型的地基。

## 六、文档规范

所有文档遵循 [`../_SPEC.md`](../_SPEC.md)：代码片段标真实行号；专题 8 章；Demo 10 章；Mermaid 节点标签禁用 `()[]{}<>;#` 与引号；换行 LF；与社区 AOSP 的差异在「本基线差异」中显式标注。

## 七、当前完成度

| 项 | 状态 |
|---|---|
| 12 篇专题（01-12） | ✅ 完成 |
| 6 篇实战 Demo | ✅ 完成 |
| 7 篇源码陪读 | ✅ 完成 |
| 行号与链接校验 | ✅ 完成（见 .workbuddy 工作日志） |

> 全体系共 **26 篇 / 8,719 行**（10 专题 + 6 Demo + 7 陪读 + 3 README）；统计数字以仓库实际文件为准，本 README 不含内网环境信息。

> 深度案例：10 个从发现、取证（WinScope/Systrace/Perfetto/dumpsys）到修复的完整故障复盘见 [perf_debug 深度案例库](../perf_debug/06_deep_cases/README.md)。
