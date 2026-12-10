# Boot 实战 Demo 库（可照抄落地）

> 导航：[总目录](../../README.md) · [Boot](../README.md) · [← 返回上一层](../README.md)

> 本目录是 `boot/` 体系的**可执行配套**：6 篇开机定制、打点、优化、Binder、Handler Demo。每篇固定 10 章——场景与需求、AOSP 原生实现全景、原生能力边界、方案选型、完整实现、集成编译、验证方法、排错表、风险回退、延伸问答。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支）。平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 一、Demo 清单

| # | Demo | 核心落点 | 技术路线 | 风险 | 入口 |
|---|---|---|---|---|---|
| 01 | 自定义 init 服务 | `init.rc` / `Service::Start` | service/class/oneshot/trigger | 中 | [自定义init服务Demo](01_init_service/自定义init服务Demo.md) |
| 02 | 自定义 SystemService | `SystemServiceManager.startService` | SystemService + boot phase | 中 | [自定义SystemServiceDemo](02_system_service/自定义SystemServiceDemo.md) |
| 03 | 开机时间打点与分解 | `boot_progress` / `bootstat` | EventLog + perfetto | 低 | [开机时间打点与分解Demo](03_boot_trace/开机时间打点与分解Demo.md) |
| 04 | 开机优化实战 | init/SystemServer/PKMS/SF | 并行、延迟、裁剪、预加载 | 高 | [开机优化实战Demo](04_boot_opt/开机优化实战Demo.md) |
| 05 | 自定义 Binder 服务 | `ServiceManager.addService` | AIDL + servicemanager | 高 | [自定义Binder服务Demo](05_binder_service/自定义Binder服务Demo.md) |
| 06 | Handler 线程与消息队列 | `Looper/MessageQueue/Handler` | HandlerThread + 同步屏障 | 中 | [Handler线程与消息队列Demo](06_handler/Handler线程与消息队列Demo.md) |

> **风险排序使用建议**：03 可以直接照抄；01、02、06 需结合产品权限模型；04、05 涉及 init/SystemServer/Binder 与 SELinux，先在台架压测并准备救砖方案。

## 二、六个 Demo 的共同结构

每篇都回答七个问题：

1. **场景与需求**：开机阶段、失败后果、验收指标。
2. **原生怎么做**：完整调用链与时序图。
3. **原生边界**：哪些能改、哪些不能改、为什么。
4. **方案选型**：至少两个方案对比，含被否决方案缺陷。
5. **完整实现**：脚本/Java/C++/rc/sepolicy 可直接照抄。
6. **怎么验证**：`adb`/`logcat`/`bootstat`/`dumpsys` 命令 + 预期现象。
7. **怎么回退**：属性开关、注释/删除、recovery 步骤。

## 三、环境准备

```bash
adb root
adb remount
# 开机事件
adb shell bootstat
adb logcat -b events | grep boot_progress
# 启动阶段
adb shell dmesg | grep -E "init|zygote|system_server"
adb shell getprop sys.boot_completed
```

**系统分区改动**：init.rc/sepolicy 需要重新编译镜像或 `adb remount` 后 push；量产必须走 OTA。

## 四、验证命令速查

```bash
adb shell service list
adb shell lshal
adb shell dumpsys activity | head -50
adb shell ps -A | grep -E "init|zygote|system_server"
adb shell cat /proc/bootconfig
adb shell bootstat -p
```

## 五、按问题类型索引

| 你遇到的问题 | 先看 |
|---|---|
| init 服务起不来/重启循环 | 01 |
| 想在 SystemServer 加一个服务 | 02 |
| 不知道开机慢在哪一段 | 03、04 |
| 开机时间要压到目标值 | 04 |
| 自定义 Binder 服务注册失败 | 05 |
| 主线程卡顿/消息队列堆积 | 06 |
