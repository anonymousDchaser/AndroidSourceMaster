# 开机优化实战 Demo（init / Zygote / SystemServer / PKMS / AMS / SF 全链路）

> 导航：[总目录](../../../README.md) · [Boot](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；行号由基线源码实测取得。
> 对应专题：`boot/06_boot_optimization/开机优化.md`
> 相关专题：`ams/01_launch`、`ams/08_error_anr`、`pkm/02_install`、`pkm/10_dexopt`、`sf/02_display_pipeline`、`hwc/04_validate_present`
> 一句话摘要：开机优化不是「把服务都改成并行」，而是**先用 `boot_progress` 找出关键路径，再决定删掉、并行、延后还是预计算**。本 Demo 给六段可落地手段，每段都有属性开关、测量口径与回退。

## 1. 场景与需求

### 1.1 目标

车机/手机冷启动，从按下电源到「Launcher 可交互」或「倒车影像出图」。不同产品的目标不同：

| 产品 | 关键目标 | 可接受的后台耗时 |
|---|---|---|
| 手机 | Launcher 首帧 ≤ 基线 − 20% | 娱乐服务可延后 10s |
| 车机 | 倒挡影像 ≤ 2s，仪表告警 ≤ 1.5s | Launcher 可 8s |
| DVR | 首帧录像 ≤ 3s | 娱乐系统可更晚 |

### 1.2 不能做的事

- 不能为了快而砍掉安全/告警服务；
- 不能把有依赖的服务随意并行；
- 不能把首次开机（dexopt/建数据）与二次开机混在一起比；
- 不能只看 `sys.boot_completed=1`，它不代表 Launcher 已可交互。

### 1.3 验收指标

| 指标 | 数据源 | 目标 |
|---|---|---|
| system_server 起跑 | `boot_progress_system_run` | 不退化 |
| PKMS 扫描 | `pms_system_scan_start` → `pms_scan_end` | 降 ≥ 10% |
| PKMS 就绪 | `pms_ready` | 降 ≥ 10% |
| AMS 就绪 | `ams_ready` | 降 ≥ 15% |
| 亮屏 | `enable_screen` | 降 ≥ 10% |
| Home 首帧 | `activity_launch_time` | ≤ 基线 − 500ms |
| 开机 ANR | `am_anr` | ≤ 0.5% |

## 2. AOSP 原生实现全景

### 2.1 六段关键路径

```mermaid
graph LR
    INIT["init 服务与 class_start"] --> ZY["Zygote preload 与 fork"]
    ZY --> SS["SystemServer bootstrap/core/other"]
    SS --> PMS["PKMS 扫描与 Settings"]
    PMS --> DEX["dexopt / profile"]
    SS --> AMS["AMS/ATMS systemReady 与 Home"]
    AMS --> SF["SF/HWC 首帧与亮屏"]
```

任何优化都要落到这六段之一；否则只是把耗时挪到了别处。

### 2.2 各段锚点

| 段 | 锚点 | 说明 |
|---|---|---|
| init | `init.rc:1176` `class_start core`、`:1063` `on boot`、`Service::Start` 553 | 服务启动与 class 顺序 |
| Zygote | `ZygoteInit.preload` 164、`preloadClasses` 277、`preloadResources` 445 | 预加载类/资源 |
| SystemServer | `SystemServer.run` 777、`startBootstrap` 1092、`startCore` 1387、`startOther` 1455 | 三段服务 |
| 并行池 | `SystemServerInitThreadPool.submit` 79、`shutdown` 144 | 可并行任务 |
| PKMS | `performDexOptUpgrade` 114、`performDexOptTraced` 409 | 扫描与 dexopt |
| AMS/Home | `ams/01_launch`、`PHASE_ACTIVITY_MANAGER_READY` 106 | Home 启动 |
| SF/HWC | `sf/02_display_pipeline`、`hwc/04_validate_present` | 首帧与合成 |

### 2.3 各段典型耗时来源

| 段 | 常见耗时 | 先看什么 |
|---|---|---|
| init | 服务多、`class core` 重、exec 失败重试 | `boot_progress` + `dmesg` |
| Zygote | preload 类/资源多、fork 慢 | `ZygoteInit` 日志、perfetto |
| SystemServer | 服务构造/`onStart` 重、依赖等待 | `TimingsTraceAndSlog` |
| PKMS | 预置包多、签名校验、`/data/app` 扫描 | `pms_*` 事件 |
| dexopt | 首次开机全量编译 | `performDexOptUpgrade` 日志 |
| AMS/Home | Home 启动、Provider 初始化、广播 | `activity_launch_time` |
| SF/HWC | validate 回退、present 超时、bootanimation | `dumpsys SurfaceFlinger` |

### 2.4 三个时间口径别混用

| 口径 | 来源 | 用途 |
|---|---|---|
| uptime | `SystemClock.uptimeMillis` | `boot_progress` 段间相减 |
| realtime | `System.currentTimeMillis` | 跨设备/日志墙上时间 |
| bootstat 值 | 持久化事件 | 跨重启趋势 |

**不要**用 realtime 相减算 boot 段，NTP 校时会跳；也不要跨设备比 uptime 绝对值。

## 3. 原生能力边界

| 手段 | 原生支持 | 风险 |
|---|---|---|
| 改 init class/trigger | ✅ | 依赖顺序、功能晚可用 |
| SystemServer 并行池 | ✅ | 线程安全、锁竞争 |
| 延迟非关键服务 | ✅ | 调用方拿到 null |
| 裁剪 preload | ✅ | App 启动变慢、兼容性 |
| 跳过 boot dexopt | ✅ | 首次运行变慢 |
| 预置包裁剪 | ✅ | 功能缺失 |
| 改 SF/HWC 首帧 | ⚠️ | 黑屏/花屏/CTS |

### 3.1 先做依赖分析，再谈并行/延后

对每个要动的服务问三个问题：

1. **谁在它之前调用它**？调用方是否在关键路径？
2. **它依赖谁**？依赖服务是否已经 `onStart`/`onBootPhase`？
3. **失败能否重试**？不能重试的强依赖不能延后。

把答案画成 DAG，再决定：

- 无依赖 → 可并行/延后；
- 有强依赖 → 保持顺序，或改调用方重试；
- 有弱依赖 → 用属性/回调等待。

## 4. 方案选型

| 方案 | 收益 | 代价 | 推荐度 |
|---|---|---|---|
| A. 关键路径裁剪（删/延后） | 高 | 功能变化 | ★★★★★ |
| B. 并行化 | 中 | 锁/竞态 | ★★★ |
| C. 预计算/预置 | 中 | 镜像变大 | ★★★★ |
| D. 降级/跳过 dexopt | 中 | 首次运行慢 | ★★★ |
| E. 改 SF/HWC | 低-中 | 显示风险 | ★★ |

**结论**：先做 A，再做 C/D，最后才碰 B/E；B 必须有锁与依赖分析。

## 5. 完整实现

### 5.1 init：把非关键服务挪出关键路径

```text
# 改前：class core，和 zygote 抢启动
service vendor.demo /vendor/bin/vendor.demo
    class core
    seclabel u:r:vendor_demo:s0

# 改后：late_start + 开机完成触发
service vendor.demo /vendor/bin/vendor.demo
    class late_start
    disabled
    seclabel u:r:vendor_demo:s0

on property:sys.boot_completed=1
    start vendor.demo
```

**判断标准**：该服务是否被 `core` 阶段的其他服务同步依赖？没有就后移；有就先解依赖（属性/重试），不要硬并行。

### 5.2 SystemServer：只并行无依赖任务

```java
// frameworks/base/services/java/com/android/server/SystemServer.java 行 1455 startOtherServices 内
SystemServerInitThreadPool.submit(() -> {
    // 只做无跨服务依赖的初始化：读配置、预热缓存、预解析资源
    VendorBootPreload.preload(getSystemContext());
}, "vendor_boot_preload");   // 行 79 submit(Runnable, String)
```

**禁止**：在并行任务里调用尚未启动的服务、修改全局单例、持有 `mLock` 做 IO。并行池在 `:144` `shutdown` 后不再接受任务。

### 5.3 PKMS：扫描与 dexopt 分开

```bash
# 首次开机不要把所有包都 speed 编译；用 verify 降低 boot 段
adb shell setprop pm.dexopt.first-boot verify
adb shell setprop pm.dexopt.boot verify
# 后台再编译
adb shell cmd package compile -m speed-profile -f <包名>
```

对应源码：`DexOptHelper.performDexOptUpgrade`（`:114`）在 boot 路径；`performDexOptTraced`（`:409`）可被 `cmd package compile` 触发。**不要**在 `SystemServer` 主线程同步跑全量 dexopt。

### 5.4 Zygote：裁剪 preload，但别乱删

```java
// frameworks/base/core/java/com/android/internal/os/ZygoteInit.java 行 164 preload
private static void preload(TimingsTraceLog bootTimingsTraceLog) {
    preloadClasses();      // 行 277
    preloadResources();    // 行 445
    // ...
}
```

可做的：

- 移除确认不再使用的 preload 类/资源；
- 把大资源改为按需加载；
- 用 `LOG_BOOT_PROGRESS_PRELOAD_START/END`（`:98/99`）量化收益。

不能做的：为了快把 App 依赖的类删掉，导致每个 App 启动都重新加载，整体体验变差。

### 5.5 AMS/Home：先让关键画面起来

- 关键路径只保留「Home 可启动 + 输入可用」；
- 非关键广播/服务延后到 `PHASE_BOOT_COMPLETED`；
- 车机把倒车/仪表进程设为高优先级，娱乐服务后移；
- 参考 `ams/01_launch` 的 `systemReady` 与 Home 启动顺序。

### 5.6 SF/HWC：首帧不是越早越好

- 先保证 bootanimation 能上屏，再谈 Launcher 首帧；
- HWC `validate/present` 失败会回退 GPU，首帧变慢；用 `hwc/04_validate_present` 的方法确认；
- 不要为了首帧关闭 VSync/合成校验，容易黑屏/花屏；
- 参考 `sf/02_display_pipeline` 的五阶段与 `hwc/09_troubleshooting`。

### 5.7 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.boot.demo.opt` | 0 | 总开关 |
| `persist.sys.boot.demo.defer_list` | 空 | 延后的服务类名 |
| `persist.sys.boot.demo.parallel` | 0 | 是否启用并行预热 |
| `persist.sys.boot.demo.trace` | 0 | 打点 |

所有优化必须能通过属性关闭；关闭后行为与原生一致。

### 5.8 开机动画与亮屏

- bootanimation 本身会占 CPU/GPU，但它是用户感知的「有反馈」；不要为了省几百毫秒直接关掉；
- 确保 bootanimation 先于 Launcher 首帧上屏，避免白屏；
- `boot_progress_enable_screen` 是亮屏锚点，不是 Launcher 可交互锚点；
- SF 的首帧问题看 `sf/02_display_pipeline`，HWC 的 validate/present 问题看 `hwc/04_validate_present` 与 `hwc/09_troubleshooting`。

### 5.9 init 服务裁剪清单

| 动作 | 做法 | 风险 |
|---|---|---|
| 删除未使用服务 | 从产品 rc/`PRODUCT_PACKAGES` 移除 | 功能缺失 |
| 改 `late_start` | class 调整 | 依赖方早于服务 |
| 改 `oneshot` | 一次性任务不再常驻 | 需要重跑时无服务 |
| 改属性触发 | `on property:sys.boot_completed=1` | 属性时序 |
| 延迟 probe | 设备探测放用户态 | 首次访问慢 |

裁剪前先 `getprop init.svc.*` 与 `ps -A` 建立服务清单，避免删到关键服务。

## 6. 集成编译

```bash
# init.rc/服务：随 vendor 镜像
mmm vendor/acme/demo -j$(nproc)
# SystemServer/Java：services.jar
mmm frameworks/base/services -j$(nproc)
# 整包
make -j$(nproc)
```

### 6.1 预置 profile / 预编译

```bash
# 生成/拉取 profile 后，随包预置
adb shell cmd package compile -m speed-profile -f <包名>
# 检查编译状态
adb shell dumpsys package <包名> | grep -A3 "Dexopt"
```

把 profile 随 APK 预置（`assets/dexopt/baseline.prof`）可让首次安装就按热点编译，减少首次启动的 JIT/解释执行。**不要**在 boot 关键路径同步跑全量 `speed` 编译。

## 7. 验证方法

```bash
# 1. 基线（改动前）
adb reboot
adb shell /data/local/tmp/boot_trace.sh
adb pull /data/local/tmp/boot_trace_*.txt baseline.txt

# 2. 改动后
adb reboot
adb shell /data/local/tmp/boot_trace.sh
adb pull /data/local/tmp/boot_trace_*.txt after.txt

# 3. 对比
python3 boot_parse.py baseline.txt > baseline.csv
python3 boot_parse.py after.txt > after.csv
diff -u baseline.csv after.csv
```

**验收**：同一设备、同一版本、连续 3 次冷启动取中位数；首次/二次开机分开；开机 ANR 不增加。

### 7.1 A/B 对比模板

| 轮次 | 版本 | `system_run` | `pms_ready` | `ams_ready` | `enable_screen` | Home 首帧 | 开机 ANR |
|---|---|---|---|---|---|---|---|
| 1 | baseline | 待填 | 待填 | 待填 | 待填 | 待填 | 待填 |
| 2 | baseline | 待填 | 待填 | 待填 | 待填 | 待填 | 待填 |
| 3 | baseline | 待填 | 待填 | 待填 | 待填 | 待填 | 待填 |
| 1 | 优化后 | 待填 | 待填 | 待填 | 待填 | 待填 | 待填 |
| 2 | 优化后 | 待填 | 待填 | 待填 | 待填 | 待填 | 待填 |
| 3 | 优化后 | 待填 | 待填 | 待填 | 待填 | 待填 | 待填 |

**只填真实测量值；没有数据就留「待填」，不要编造。**

### 7.2 回归清单

| 类别 | 检查项 |
|---|---|
| 功能 | 倒车/仪表/DVR/Launcher/设置/相机 |
| 稳定性 | 连续 20 次冷启动无 ANR/崩溃 |
| 性能 | 各段中位数、Home 首帧、开机 ANR 率 |
| 兼容 | CTS/VTS 关键项、第三方 App 启动 |
| 功耗 | 待机电流不异常 |
| 回退 | 所有开关关闭后与基线一致 |

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 功能起来但报 null | 依赖服务被延后 | logcat NPE | 调整顺序或加重试 |
| 并行后更慢 | 锁竞争/IO 抢占 | perfetto | 减少并行或改串行 |
| 首次启动更慢 | 跳过 dexopt | `cmd package compile` | 后台编译/预置 profile |
| App 启动变慢 | preload 裁剪过度 | `dex2oat`/logcat | 恢复关键类 |
| 黑屏/花屏 | SF/HWC 改坏 | `dumpsys SurfaceFlinger` | 回退显示改动 |
| 开机 ANR 增加 | 关键服务被延后 | `/data/anr` | 恢复关键路径 |
| 属性不生效 | 未声明/SELinux | `getprop`/avc | 补 property_contexts |
| 开机动画后白屏 | SF/HWC 首帧未就绪 | `dumpsys SurfaceFlinger` | 回退显示改动，先保 bootanimation |

### 8.1 常见误区

- 「并行一定快」：锁/IO/单线程服务会让并行更慢；
- 「`sys.boot_completed=1` 就是开机完成」：Launcher 可能还没首帧；
- 「首次开机和二次开机可以直接比」：首次有 dexopt/建数据；
- 「砍 preload 越多越好」：App 启动会变慢；
- 「关掉 bootanimation 就快」：白屏体验更差，且不是关键路径大头。
- 「先改代码再测」：没有基线就无法判断是优化还是回退。

> 正确顺序始终是：测量 → 分段 → 选手段 → 小步改 → 同条件复测。

## 9. 风险回退

- **总开关**：`persist.sys.boot.demo.opt=0`，所有优化回到原生路径。
- **分段开关**：init/SystemServer/PKMS/Zygote/SF 各自属性独立，出问题只回退一段。
- **代码回退**：保留原始 `init.rc`/`SystemServer.java` diff，按段回滚。
- **紧急处置**：车机先保倒车/仪表，娱乐服务全部后移；手机先保 Launcher，后台服务延后。

### 9.1 灰度与开关

- 先按项目/机型开，观察开机 ANR、崩溃、关键功能；
- 每段独立属性，便于只回退一段；
- 灰度期保留「一键关闭」入口（`persist.sys.boot.demo.opt=0`）；
- 不要用「改默认值」替代开关，否则回退要重新发版。
- 灰度过期后，把验证有效的项固化成默认值，再移除临时开关。

## 10. 延伸问答

### Q1. 开机优化第一步做什么？
A：采集 `boot_progress` 与 `bootstat`，建立基线；没有基线的优化不可信。

### Q2. 为什么并行不一定快？
A：瓶颈常在 IO、锁、单线程服务；并行会增加抢占与竞态。

### Q3. 哪些服务可以延后？
A：不被关键路径同步依赖、失败可重试、用户晚点感知的服务；安全/告警不能延。

### Q4. 跳过 dexopt 有什么代价？
A：首次运行/首次启动变慢，可能触发 JIT；用后台 `speed-profile` 补偿。

### Q5. Zygote preload 能删吗？
A：能，但要确认没有 App/系统服务依赖；删错会导致全局启动变慢。

### Q6. `sys.boot_completed=1` 能作为验收点吗？
A：不能单独用；它早于 Launcher 可交互，必须配合 `enable_screen`/Home 首帧。

### Q7. 车机开机优化和手机有什么不同？
A：车机分级：倒车/仪表进关键路径，娱乐后移；手机更看 Launcher 首帧。

### Q8. 怎么证明没有引入新问题？
A：同条件 A/B、连续冷启动、开机 ANR/崩溃率、关键功能回归、CTS/VTS。

### Q9. SF/HWC 首帧能怎么优化？
A：先看 validate/present 是否回退、bootanimation 与 SF 启动顺序；不要盲目关 VSync。

### Q10. 这个 Demo 能直接量产吗？
A：不能。需要按产品分级、补依赖分析、SELinux、异常恢复、长时间稳定性与 A/B 回归。

---

## 附：本文引用行号汇总

| 锚点 | 文件 | 行号 |
|---|---|---|
| `class_start core` | `system/core/rootdir/init.rc` | 1176 |
| `on boot` | 同上 | 1063 |
| `Service::Start` | `system/core/init/service.cpp` | 553 |
| `ZygoteInit.preload` | `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` | 164 |
| `preloadClasses` | 同上 | 277 |
| `preloadResources` | 同上 | 445 |
| `SystemServer.run` | `.../server/SystemServer.java` | 777 |
| `startBootstrapServices` | 同上 | 1092 |
| `startOtherServices` | 同上 | 1455 |
| `SystemServerInitThreadPool.submit` | `.../server/SystemServerInitThreadPool.java` | 79 |
| `DexOptHelper.performDexOptUpgrade` | `.../pm/DexOptHelper.java` | 114 |
| `DexOptHelper.performDexOptTraced` | 同上 | 409 |
| `PHASE_ACTIVITY_MANAGER_READY` | `.../server/SystemService.java` | 106 |
| `boot_progress_system_run` | `.../server/EventLogTags.logtags` | 155 |
| `boot_progress_pms_*` | 同上 | 162-170 |
| `boot_progress_ams_ready` | `.../am/EventLogTags.logtags` | 9 |
| `boot_progress_enable_screen` | 同上 | 11 |

> 行号只对本基线负责；不同 Android 版本/厂商分支会有偏移，落地前用 `grep -n` 复核。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
