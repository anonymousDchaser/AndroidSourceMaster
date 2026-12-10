# 开机时间打点与分解 Demo（从 boot_progress 到 bootstat）

> 导航：[总目录](../../../README.md) · [Boot](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；行号由基线源码实测取得。
> 对应专题：`boot/06_boot_optimization/开机优化.md`
> 一句话摘要：开机优化第一步不是改代码，而是**把「开机」拆成可比较的时间段**。Android 原生已经埋好了 `boot_progress_*` EventLog、`bootstat` 持久化与 `SystemServer` 的 `TimingsTraceAndSlog`；本 Demo 给一套可直接跑的采集/解析脚本与验收模板。

## 1. 场景与需求

### 1.1 要回答的问题

- 冷启动从 `init` 到 Launcher 首帧，时间花在哪几段？
- 改了某个服务/预置包后，是变快还是变慢？变在哪一段？
- 某台设备开机慢，是 PKMS 扫描、dexopt、SystemServer 服务，还是 Home 启动？
- 首次开机与二次开机差多少？OTA 后又差多少？

### 1.2 验收指标

| 编号 | 指标 | 数据源 | 口径 |
|---|---|---|---|
| T1 | system_server 起跑 | `boot_progress_system_run` | 相对 `boot_progress_start` |
| T2 | PKMS 扫描段 | `boot_progress_pms_system_scan_start` → `pms_scan_end` | 同一次开机 |
| T3 | PKMS 就绪 | `boot_progress_pms_ready` | 相对 `system_run` |
| T4 | AMS 就绪 | `boot_progress_ams_ready` | 相对 `system_run` |
| T5 | 亮屏 | `boot_progress_enable_screen` | 相对 `system_run` |
| T6 | 历史开机 | `bootstat -p` | 跨重启对比 |

**注意**：这些事件都是 `SystemClock.uptimeMillis()` 口径（除非厂商改成 realtime），可以直接相减；不要拿 `date` 的墙上时间相减。

## 2. AOSP 原生实现全景

### 2.1 事件从哪来

```mermaid
graph LR
    INIT["init / zygote"] --> AR["AndroidRuntime::start 行1184"]
    AR --> BP0["addBootEvent boot_progress_start 行1222"]
    BP0 --> SS["SystemServer.run 行777"]
    SS --> E1["boot_progress_system_run 行155"]
    SS --> PMS["PKMS 扫描"]
    PMS --> E2["boot_progress_pms_* 行162-170"]
    SS --> E3["boot_progress_ams_ready am 行9"]
    SS --> E4["boot_progress_enable_screen am 行11"]
    E1 --> BS["bootstat 持久化 行157"]
    E2 --> BS
    E3 --> BS
    E4 --> BS
```

- `frameworks/base/core/jni/AndroidRuntime.cpp:1184` 的 `addBootEvent`，在 `:1222` 记录 `boot_progress_start`；
- `frameworks/base/services/core/java/com/android/server/EventLogTags.logtags:155` 定义 `boot_progress_system_run`；
- 同文件 `:162-170` 定义 `boot_progress_pms_start/system_scan_start/data_scan_start/scan_end/ready`；
- `frameworks/base/services/core/java/com/android/server/am/EventLogTags.logtags:9/11` 定义 `boot_progress_ams_ready`/`boot_progress_enable_screen`；
- `system/core/bootstat/bootstat.cpp:157` 的 `LogBootEvents` 把事件写入持久化存储，`:187` 支持命令行记录，`:199` 支持打印；
- `system/core/init/perfboot.py:59` 也维护了一份关注事件列表。

### 2.2 SystemServer 的分段计时

`SystemServer.java:778` 创建 `TimingsTraceAndSlog`，`:971` 开始 `StartServices`；三段分别 `traceBegin("startBootstrapServices")`（`:1092-1093`）、`startCoreServices`（`:1387`）、`startOtherServices`（`:1455-1456`）。

这些 trace 会进入 `atrace`/perfetto，也能从 `logcat -s SystemServer` 看到部分段耗时。它比 `boot_progress_*` 更细，适合定位「哪一段 SystemServer 变慢」。

### 2.3 bootstat 持久化

`bootstat` 把每次开机的关键事件写到 `/data/misc/bootstat/`（具体文件随版本），支持：

```bash
adb shell bootstat -p          # 打印历史事件
adb shell bootstat -l          # 把当前事件写入 statsd
adb shell bootstat -r <event>  # 手动记录一个事件
```

> 不同产品可能裁剪 bootstat；命令不存在时以 `logcat -b events` 为准。

### 2.4 事件含义速查

| 事件 | 含义 | 常见变慢原因 |
|---|---|---|
| `boot_progress_start` | AppRuntime 起跑 | 极少单独变慢 |
| `boot_progress_system_run` | SystemServer.run 开始 | Zygote preload、fork |
| `boot_progress_pms_start` | PKMS 开始初始化 | Settings 读取、目录扫描 |
| `boot_progress_pms_system_scan_start` | 系统分区扫描 | 预置包过多、解析慢 |
| `boot_progress_pms_data_scan_start` | `/data/app` 扫描 | 用户安装包多、IO 慢 |
| `boot_progress_pms_scan_end` | PKMS 扫描结束 | 签名校验、split |
| `boot_progress_pms_ready` | PKMS 就绪 | 权限/Settings 后处理 |
| `boot_progress_ams_ready` | AMS 就绪 | 服务初始化、Home 准备 |
| `boot_progress_enable_screen` | 亮屏 | 动画、SystemUI、SF 首帧 |

### 2.5 事件可能缺失的三种情况

1. **产品裁剪**：部分车机/低内存产品会移除 `bootstat` 或部分 logtags；
2. **缓冲区覆盖**：开机日志量大，`logcat -b events` 默认缓冲可能被冲掉，尽量开机后立即采集；
3. **版本迁移**：Android 大版本可能新增/重命名事件，先看当前基线 `EventLogTags.logtags` 再写解析规则。

## 3. 原生能力边界

| 需求 | 原生支持 | 说明 |
|---|---|---|
| 分段事件 | ✅ | `boot_progress_*` 覆盖 init/zygote/system_server/PKMS/AMS/亮屏 |
| 历史对比 | ✅ | `bootstat -p` |
| 函数级细分 | ⚠️ | 需要 perfetto/atrace，不是 EventLog |
| App 首帧 | ⚠️ | 看 `activity_launch_time`/`wm_boot_animation_done`，不在 `boot_progress_*` |
| 厂商私有阶段 | ❌ | 需要自己 `bootstat -r` 或 EventLog 打点 |
| 跨设备绝对时间 | ❌ | uptime 不可跨设备比较，只能比同设备同口径 |

## 4. 方案选型

| 方案 | 粒度 | 成本 | 适用 |
|---|---|---|---|
| A. `logcat -b events` | 阶段级 | 低 | 日常对比、回归 |
| B. `bootstat -p` | 阶段级 + 历史 | 低 | 跨重启趋势 |
| C. perfetto/atrace | 函数/线程级 | 中 | 定位具体服务/锁 |
| D. `SystemServer` TimingsTrace | 服务段 | 中 | 定位 bootstrap/core/other |
| E. bootchart/perfboot | 进程/CPU | 中 | 老工具，按平台支持 |

**选型结论**：先 A+B 建立基线，再用 C+D 下钻；不要一上来抓 perfetto，数据太大且难对比。

## 5. 完整实现

### 5.1 采集脚本

```bash
#!/system/bin/sh
# /data/local/tmp/boot_trace.sh
OUT=/data/local/tmp/boot_trace_$(date +%s).txt

{
  echo "=== boot_progress ==="
  logcat -b events -d -v threadtime | grep -E "boot_progress|boot_animation|sf_stop_bootanim"
  echo "=== bootstat ==="
  bootstat -p 2>/dev/null || echo "bootstat not available"
  echo "=== system_server ==="
  logcat -d -s SystemServer | grep -E "StartServices|startBootstrap|startCore|startOther"
} > "$OUT"

echo "saved to $OUT"
```

主机侧：

```bash
adb push boot_trace.sh /data/local/tmp/
adb shell chmod 755 /data/local/tmp/boot_trace.sh
adb shell /data/local/tmp/boot_trace.sh
adb pull /data/local/tmp/boot_trace_*.txt .
```

### 5.2 解析脚本

```python
#!/usr/bin/env python3
# boot_parse.py：把 boot_progress 事件转成相对时间表
import re
import sys

PAT = re.compile(r"(boot_progress_[a-z_]+):\s*(\d+)")
events = []
for line in open(sys.argv[1], encoding="utf-8", errors="ignore"):
    m = PAT.search(line)
    if m:
        events.append((m.group(1), int(m.group(2))))

if not events:
    print("no boot_progress event found")
    sys.exit(1)

base = events[0][1]
print(f"{'event':36s} {'abs(ms)':>12s} {'delta(ms)':>12s}")
for name, ts in events:
    print(f"{name:36s} {ts:12d} {ts - base:12d}")
```

运行：

```bash
python3 boot_parse.py boot_trace_xxx.txt
```

**输出模板**（数值必须来自真实采集，不要手填）：

```text
event                                  abs(ms)    delta(ms)
boot_progress_start                      12345            0
boot_progress_system_run                 13010          665
boot_progress_pms_start                  13520         1175
boot_progress_pms_system_scan_start      13600         1255
boot_progress_pms_data_scan_start        15000         2655
boot_progress_pms_scan_end               18000         5655
boot_progress_pms_ready                  18500         6155
boot_progress_ams_ready                  21000         8655
boot_progress_enable_screen              24000        11655
```

### 5.3 perfetto 下钻

```bash
adb shell perfetto -o /data/misc/perfetto-traces/boot.perfetto-trace -t 20s \
  sched freq idle am wm gfx view binder_driver hal dalvik res memory
adb pull /data/misc/perfetto-traces/boot.perfetto-trace .
```

在 Perfetto UI 中重点看：

- `StartServices` / `startBootstrapServices` / `startCoreServices` / `startOtherServices`；
- PKMS 的 `installPackagesLI`/`scanPackageOnlyLI`；
- Zygote 的 `ZygoteInit`/`preload`；
- SF 的 `commit`/`composite` 与 HWC `present`。

### 5.4 自定义厂商事件

```bash
# 在关键代码处记录（示例：业务初始化完成）
adb shell bootstat -r vendor_demo_ready
# 或在 Java 里 EventLog.writeEvent(...)，需先在 logtags 定义
```

> 自定义事件要先在 `EventLogTags.logtags` 定义 tag，否则 `logcat -b events` 看不到；`bootstat -r` 只记录名字与可选值。

### 5.5 纯 shell 版（设备上没有 python 时）

```bash
#!/system/bin/sh
# /data/local/tmp/boot_delta.sh：不依赖 python
logcat -b events -d -v threadtime |
  grep -E "boot_progress_(start|system_run|pms_ready|ams_ready|enable_screen)" |
  awk '{
    for (i=1; i<=NF; i++) {
      if ($i ~ /^boot_progress_/) {
        name=$i; sub(":", "", name);
        ts=$(i+1);
        if (base==0) base=ts;
        printf "%-34s %10d %10d\n", name, ts, ts-base;
      }
    }
  }'
```

### 5.6 用 bootstat 做跨重启趋势

```bash
adb shell bootstat -p > bootstat_all.txt
grep -E "boot_progress_(system_run|pms_ready|ams_ready|enable_screen)" bootstat_all.txt
```

如果 `bootstat -p` 输出的是「事件名 + 值」的历史列表，可以直接比较同一事件在多次重启中的值；如果产品裁剪了 bootstat，用 5.1 的脚本每次重启后采集即可。

## 6. 集成编译

脚本无需编译，直接 push；如果要固化到镜像：

```make
# device/<vendor>/<product>/device.mk
PRODUCT_PACKAGES += boot_trace.sh
```

或放进 `vendor` 的 `PRODUCT_COPY_FILES`。生产版不要默认开启高频打点。

### 6.1 量产开关

```bash
# 只在诊断时开启
adb shell setprop persist.sys.boot.demo.trace 1
# 采集完关闭
adb shell setprop persist.sys.boot.demo.trace 0
```

脚本内部先判断属性：

```sh
[ "$(getprop persist.sys.boot.demo.trace)" = "1" ] || exit 0
```

## 7. 验证方法

```bash
# 1. 采集
adb shell /data/local/tmp/boot_trace.sh
adb pull /data/local/tmp/boot_trace_*.txt .

# 2. 解析
python3 boot_parse.py boot_trace_*.txt

# 3. 历史
adb shell bootstat -p

# 4. 复测
adb reboot
# 重复 1-3，比较同设备同口径的 delta
```

**验收**：

- 每次采集至少包含 `boot_progress_start`、`system_run`、`pms_ready`、`ams_ready`、`enable_screen`；
- 同一版本连续 3 次冷启动，各段波动应可解释（首次 dexopt/OTA 除外）；
- 改动前后用同一脚本、同一设备、同一温度/电量条件对比。

### 7.1 基线对比的正确姿势

| 维度 | 要求 |
|---|---|
| 设备 | 同一台，同一存储剩余空间 |
| 版本 | 只改一个变量（包/服务/属性） |
| 次数 | 连续 3 次冷启动，取中位数 |
| 温度 | 冷机/热机分开记录 |
| 首次/二次 | 首次开机与二次开机分开建基线 |
| 日志 | 保留原始 `boot_trace_*.txt` |

**不要**用「最好的一次」对比「最差的一次」；也不要用不同设备的 uptime 直接比较。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 只有 `boot_progress_start` | 后续事件未打/被裁剪 | `logcat -b events` | 确认系统版本与厂商是否保留 |
| 时间戳为 0/跳跃 | 用了 realtime 或事件被重置 | 对比 `uptime` | 统一用 uptime 口径 |
| `bootstat` 不存在 | 产品裁剪 | `which bootstat` | 改用 logcat |
| 数值不可比 | 首次开机 dexopt/OTA | 区分 first boot | 分别建基线 |
| perfetto 太大 | 抓取时间过长 | 缩到 10-20s | 只抓关键 category |
| 解析脚本无输出 | 日志格式不同 | 看原始行 | 调整正则，不要改数据 |

### 8.1 常见误判

- 把 `sys.boot_completed=1` 当成 Launcher 可用；
- 用 `date` 墙上时间相减，遇到 NTP 校时就错；
- 拿首次开机（dexopt）与二次开机直接比；
- 只测一次就宣布优化有效；
- 不同设备比 uptime 绝对值。

## 9. 风险回退

- **脚本**：放 `/data/local/tmp`，不刷机即可删除；不要默认开机自启。
- **属性开关**：`persist.sys.boot.demo.trace=0/1` 控制是否采集。
- **性能影响**：`logcat -b events` 是读缓冲，不是持续抓；perfetto 抓取会占 CPU/存储，测完即停。
- **数据口径**：保留原始 `boot_trace_*.txt`，不要只留解析后的表，便于复核。

### 9.1 证据保留清单

| 文件 | 作用 |
|---|---|
| `boot_trace_*.txt` | 原始 events + bootstat + SystemServer 日志 |
| `boot.perfetto-trace` | 下钻用，按需保留 |
| `boot_parse.py` 输出 | 对比表，可再生成 |
| 设备版本/构建号 | 证明对比条件一致 |
| 温度/电量 | 排除环境变量 |
| 测试步骤 | 证明同条件复测 |

> 证据不全的「优化结论」无法复现，也不能作为量产依据。

## 10. 延伸问答

### Q1. `boot_progress_start` 是谁打的？
A：`AndroidRuntime.cpp:1222` 的 `addBootEvent("boot_progress_start")`，在 AppRuntime 启动 zygote 时记录。

### Q2. 为什么 `sys.boot_completed=1` 不能代表开机完成？
A：它只表示系统启动流程完成；Launcher 首帧、App 初始化可能还在后面，要看 `enable_screen`/`activity_launch_time`。

### Q3. `boot_progress_pms_ready` 和 `pms_scan_end` 差在哪？
A：`scan_end` 是扫描结束；`pms_ready` 还包括 Settings/权限/后续初始化，通常更晚。

### Q4. 首次开机为什么慢？
A：首次要建 `/data`、dexopt、拷贝 profile、初始化 Settings；要与二次开机分开建基线。

### Q5. perfetto 抓哪些 category？
A：至少 `sched freq idle am wm gfx view binder_driver hal dalvik res memory`；按问题再加。

### Q6. 怎么定位某个 SystemService 拖慢？
A：看 `SystemServer` 的 `startBootstrapServices/startCoreServices/startOtherServices` 段，再进 perfetto 看该服务的 `onStart`。

### Q7. 厂商事件怎么加？
A：在 `EventLogTags.logtags` 定义 tag，`EventLog.writeEvent`；或用 `bootstat -r <name>` 记录简单事件。

### Q8. 为什么不同设备的 uptime 不能直接比？
A：uptime 从各自 boot 开始，绝对起点不同；只能比同一设备、同一口径的 delta。

### Q9. 怎么证明优化有效？
A：同设备、同版本、同条件，连续 3 次冷启动，比较各段 delta 的中位数，而不是单次最好值。

### Q10. 这个 Demo 能直接用于量产吗？
A：采集脚本可以；但默认开启 perfetto/高频日志会影响性能与存储，量产应默认关闭，只在台架/售后诊断开启。

---

## 附：本文引用行号汇总

| 锚点 | 文件 | 行号 |
|---|---|---|
| `addBootEvent` | `frameworks/base/core/jni/AndroidRuntime.cpp` | 1184 |
| `boot_progress_start` | 同上 | 1222 |
| `boot_progress_system_run` | `.../server/EventLogTags.logtags` | 155 |
| `boot_progress_pms_*` | 同上 | 162-170 |
| `boot_progress_ams_ready` | `.../am/EventLogTags.logtags` | 9 |
| `boot_progress_enable_screen` | 同上 | 11 |
| `bootstat LogBootEvents` | `system/core/bootstat/bootstat.cpp` | 157 |
| `bootstat RecordBootEventFromCommandLine` | 同上 | 187 |
| `bootstat PrintBootEvents` | 同上 | 199 |
| `SystemServer TimingsTraceAndSlog` | `.../server/SystemServer.java` | 778 |
| `SystemServer StartServices` | 同上 | 971 |

> 行号只对本基线负责；不同 Android 版本/厂商分支会有偏移，落地前用 `grep -n` 复核。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
