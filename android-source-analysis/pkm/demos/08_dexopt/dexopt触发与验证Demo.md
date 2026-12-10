# dexopt 触发与验证 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

`dexopt` 是把 DEX 字节码编译成更高效的机器码/中间表示的过程，直接影响：

- 应用冷启动时间；
- 首次启动的卡顿；
- 后台 CPU/电量；
- 系统升级后的首启动时间。

本 Demo 覆盖：

| 场景 | 触发方式 | 目标 |
|---|---|---|
| 安装时编译 | `pm.dexopt.install` | 安装后首次启动不要太慢 |
| 手动优化 | `cmd package compile` | 研发/产线验证 |
| 后台优化 | `bg-dexopt-job` | 空闲时把常用应用编译到 speed-profile |
| 启动后 OTA | `pm.dexopt.boot-after-ota` | 升级后尽快恢复性能 |
| 回退 | `cmd package compile -m verify` | 出问题时退回解释执行 |

**验收指标**：

- `cmd package compile -m speed -f <pkg>` 返回成功，`dumpsys package` 中能看到 dexopt 状态变化。
- `speed-profile` 在缺少 profile 时不应让应用崩溃，只是退化为较少优化。
- 冷启动 `am start -W` 的 `TotalTime` 在优化后有可复现的下降（具体数值以实测为准，不编造）。
- 优化失败可回退到 `verify`，应用仍能启动。

## 2. AOSP 原生实现全景

### 2.1 dexopt 主链

```mermaid
sequenceDiagram
    participant CMD as cmd package compile
    participant PSC as PackageManagerShellCommand
    participant DOH as DexOptHelper
    participant PKG as PackageDexOptimizer
    participant INS as Installer
    participant ID as installd
    CMD->>PSC: runCompile 行1771
    PSC->>DOH: performDexOptWithStatus 行405
    DOH->>DOH: performDexOptTraced 行409
    DOH->>PKG: performDexOpt 行216
    PKG->>INS: dexopt 行611
    INS->>ID: installd dexopt
    ID-->>PKG: 返回结果
```

关键锚点：

- `PackageManagerShellCommand.runCompile`：`PackageManagerShellCommand.java:1771`
- 选项解析：`-m`（编译器过滤器）`:1796`、`-f`（强制）`:1793`、`-r`（reason）`:1799`、`--check-prof` `:1805`、`--reset` `:1808`
- `DexOptHelper`：`DexOptHelper.java:80`
- `performDexOptWithStatus`：同上 `:405`
- `performDexOptTraced`：同上 `:409`
- `PackageDexOptimizer.performDexOpt`：`PackageDexOptimizer.java:216`
- `Installer.dexopt`：`Installer.java:611`
- `BackgroundDexOptService`：`BackgroundDexOptService.java:76`
- `runBackgroundDexoptJob`：同上 `:267`

### 2.2 编译器过滤器

`cmd package compile -m <filter>` 的 filter 由 ART 定义，常见：

| filter | 含义 | 适用 |
|---|---|---|
| `verify` | 只校验，不编译 | 最小优化/回退 |
| `quicken` | 旧版快速编译（已弱化） | 兼容旧脚本 |
| `speed` | 全量 AOT 编译 | 启动优先，占用空间大 |
| `speed-profile` | 按 profile 编译热点 | 平衡启动/空间 |
| `everything` | 最大优化 | 调试/特定场景 |

`-r <reason>` 影响使用哪个 `pm.dexopt.*` 属性；reason 列表见 `PackageManagerServiceCompilerMapping.java:30-46`（`first-boot`、`boot-after-ota`、`install`、`bg-dexopt`、`cmdline` 等），属性名由 `getSystemPropertyName`（`:66`）拼成 `pm.dexopt.<reason>`。

### 2.3 profile 从哪来

- 应用运行时由 ART 写 `primary.prof`（常见路径 `/data/misc/profiles/cur/<user>/<pkg>/primary.prof`，以设备实际为准）；
- 系统预置的 reference profile 在 `/system/etc/profiles/` 或 APK 内；
- `speed-profile` 会读取 profile，把热点方法编译成机器码；
- 没有 profile 时，`speed-profile` 可能退化为 `verify`/`quicken`，不会崩溃。

### 2.4 后台任务

`BackgroundDexOptService` 是一个 JobScheduler 任务：

- 触发条件：设备空闲、充电、电量充足；
- 入口：`runBackgroundDexoptJob`（`:267`）；
- 策略：优先常用应用、跳过近期失败/空间不足的包；
- 手动触发：`adb shell cmd package bg-dexopt-job`。

## 3. 原生能力边界

| 需求 | 原生支持 | 说明 |
|---|---|---|
| 手动指定 filter | ✅ | `cmd package compile -m` |
| 按 profile 优化 | ✅ | `speed-profile` |
| 后台自动优化 | ✅ | `bg-dexopt-job` |
| 按用户优化 | ❌ | dexopt 是包级/设备级，不分用户 |
| 优化失败自动回退 | ⚠️ | 部分场景回退到解释执行，需自己验证 |
| 立即生效 | ✅ | 编译后下次启动生效 |
| 无 profile 也优化 | ⚠️ | `speed` 可以，`speed-profile` 效果差 |
| 普通 App 触发 | ❌ | `cmd package compile` 需要 shell/root |

**关键边界**：dexopt 不是「越多越好」。`speed` 会增大 odex/vdex 占用，低存储设备可能触发空间不足；量产通常用 `speed-profile` + 后台任务。

## 4. 方案选型

| 方案 | 触发时机 | 优点 | 缺点 |
|---|---|---|---|
| 安装时 `pm.dexopt.install` | 安装 | 首次启动快 | 安装变慢、占空间 |
| `cmd package compile` | 研发/产线 | 可控、可复现 | 需要 shell/root |
| `bg-dexopt-job` | 空闲 | 不打扰用户 | 生效慢、受电量/温度限制 |
| Boot/OTA reason | 开机/升级 | 系统级恢复性能 | 首启动变慢 |
| 不优化（verify） | 回退 | 省空间、启动可预测 | 运行慢 |

本 Demo 用「脚本手动触发 + 前后启动耗时对比 + 回退」三件事。

## 5. 完整实现

### 5.1 dexopt 脚本

```bash
#!/bin/bash
# dexopt_demo.sh
set -euo pipefail

PKG="${1:-com.example.pkmsdemo}"
ACTIVITY="${2:-$PKG/.MainActivity}"

startup_time() {
  # 连续 5 次冷启动，取 TotalTime
  adb shell am force-stop "$PKG"
  for i in 1 2 3 4 5; do
    adb shell am start -W -n "$ACTIVITY" | awk '/TotalTime/ {print $2}'
    adb shell am force-stop "$PKG"
  done
}

compile() {
  local filter="$1"
  echo "== compile -m $filter -f =="
  adb shell cmd package compile -m "$filter" -f "$PKG"
}

case "${3:-}" in
  baseline)
    echo "== baseline (当前状态) =="
    startup_time
    ;;
  verify)
    compile verify
    startup_time
    ;;
  speed)
    compile speed
    startup_time
    ;;
  profile)
    compile speed-profile
    startup_time
    ;;
  bg)
    adb shell cmd package bg-dexopt-job
    ;;
  check)
    adb shell cmd package compile -m speed-profile --check-prof true -f "$PKG"
    ;;
  *)
    echo "用法: $0 <pkg> <activity> baseline|verify|speed|profile|bg|check"
    exit 1
    ;;
esac
```

### 5.2 读 dexopt 状态

```bash
# 包级信息（不同基线输出字段略有差异）
adb shell dumpsys package "$PKG" | grep -i -A12 "dexopt\|Dexopt"

# 强制重新编译并看返回
adb shell cmd package compile -m speed -f "$PKG"; echo "rc=$?"

# 清理 profile 后重测（谨慎：会丢热点数据）
adb shell cmd package compile --reset "$PKG"

# 验证 profile 是否存在
adb shell ls -l /data/misc/profiles/cur/0/"$PKG"/ 2>/dev/null || true
```

### 5.3 应用侧：配合 profile

应用不需要直接调 dexopt；能做的是「产出高质量 profile」：

```java
// 在关键路径结束后触发 profile 落盘（Android 有 ProfileInstaller/AndroidX 封装）
// 这里用平台 API 示意：写 profile 由 ART/ProfileInstaller 负责，App 只需保证
// 关键方法在启动路径上被真实执行，profile 才有热点。
public final class StartupWarmup {
    public static void warmup() {
        // 触发首页关键路径：解析配置、建索引、预加载图片占位
        // 不要为了 profile 做无意义的空转
    }
}
```

> 生产项目优先使用 AndroidX `ProfileInstaller` 或平台推荐的 baseline profile 机制；不要自己写 `/data/misc/profiles`。

### 5.4 前后对比记录表

| 轮次 | filter | TotalTime 第 1 次 | 第 3 次 | 第 5 次 | 备注 |
|---|---|---|---|---|---|
| baseline | 当前 | 待填 | 待填 | 待填 | 关闭其他应用 |
| verify | verify | 待填 | 待填 | 待填 | 回退基线 |
| speed | speed | 待填 | 待填 | 待填 | 空间换启动 |
| profile | speed-profile | 待填 | 待填 | 待填 | 需先跑出 profile |

> 只填真实测量值；没有实测就保留「待填」，不要编造数字。

### 5.5 profile 导入与 check-prof

`speed-profile` 的效果取决于 profile 质量。常用手段：

1. **baseline profile**：随 APK/系统预置 reference profile，首次安装即可按热点编译；
2. **运行时 profile**：用户真实使用后由 ART 写 `primary.prof`；
3. **手动 check**：`cmd package compile --check-prof true -m speed-profile -f <pkg>`，编译前校验 profile 是否可用。

```bash
# 校验 profile 并编译（check-prof true 表示 profile 不合法就失败）
adb shell cmd package compile --check-prof true -m speed-profile -f com.example.pkmsdemo

# 不校验，允许退化
adb shell cmd package compile --check-prof false -m speed-profile -f com.example.pkmsdemo

# 清理 profile 后重新积累（谨慎）
adb shell cmd package compile --reset com.example.pkmsdemo
```

**reason 与属性对照**（属性名由 `PackageManagerServiceCompilerMapping.java:66` 拼成）：

| `-r` reason | 属性 | 典型场景 |
|---|---|---|
| `install` | `pm.dexopt.install` | 安装时 |
| `bg-dexopt` | `pm.dexopt.bg-dexopt` | 后台任务 |
| `boot-after-ota` | `pm.dexopt.boot-after-ota` | OTA 后首启动 |
| `first-boot` | `pm.dexopt.first-boot` | 首次开机 |
| `cmdline` | `pm.dexopt.cmdline` | 手动命令 |

> 属性值以设备 `getprop | grep pm.dexopt` 为准；不同厂商可能覆盖默认值。

### 5.6 测量脚本的坑

- **必须 force-stop**：否则 `am start -W` 测到的是热启动；
- **固定条件**：亮度、网络、后台应用、电量/温度尽量一致；
- **多次取中位数**：单次受调度影响大，至少 5 次；
- **区分首次与稳定态**：首次启动可能触发 JIT/profile 写入；
- **记录空间**：`speed` 的收益可能以 `/data` 占用为代价。


### 5.7 最小验证清单

每次改 dexopt 策略，至少跑完下面 6 项，缺一项都可能把「启动变快」误判成「功能正常」：

| # | 检查 | 命令 | 通过标准 |
|---|---|---|---|
| 1 | 编译成功 | `cmd package compile -m <filter> -f <pkg>` | 返回 0 |
| 2 | 启动成功 | `am start -W -n <activity>` | 无 crash，TotalTime 有记录 |
| 3 | 关键功能 | 手工/自动化跑核心页面 | 无 ANR/崩溃 |
| 4 | 空间 | `df -h /data` | 不低于项目阈值 |
| 5 | 崩溃率 | `logcat`/崩溃平台 | 与基线持平 |
| 6 | 回退 | `compile -m verify` | 应用仍可启动 |

> 只测「启动变快」不测功能，是 dexopt 调优最常见的翻车方式。


## 6. 集成编译

**脚本**：放 `tools/dexopt_demo.sh`，`chmod +x`。

**系统 App/预置应用**：dexopt 策略在 `device.mk`/`product.mk` 或 `odm/etc` 属性中配置，例如：

```make
PRODUCT_PROPERTY_OVERRIDES += \
    pm.dexopt.install=speed-profile \
    pm.dexopt.bg-dexopt=speed-profile
```

> 属性名与可用值以设备 `getprop | grep pm.dexopt` 和基线 `PackageManagerServiceCompilerMapping` 为准；不同 Android 版本/厂商可能不同。

**调试**：

```bash
adb root
adb shell setprop pm.dexopt.install speed-profile
adb shell getprop | grep pm.dexopt
```

## 7. 验证方法

```bash
# 1. 基线
./dexopt_demo.sh com.example.pkmsdemo com.example.pkmsdemo/.MainActivity baseline

# 2. 回退到 verify
./dexopt_demo.sh com.example.pkmsdemo com.example.pkmsdemo/.MainActivity verify

# 3. 全量 speed
./dexopt_demo.sh com.example.pkmsdemo com.example.pkmsdemo/.MainActivity speed

# 4. speed-profile（先正常使用应用产生 profile）
./dexopt_demo.sh com.example.pkmsdemo com.example.pkmsdemo/.MainActivity profile

# 5. 后台任务
adb shell cmd package bg-dexopt-job
adb logcat -s BackgroundDexOptService DexOptHelper PackageDexOptimizer

# 6. 看空间变化
adb shell df -h /data
```

**预期现象**：

- `compile` 返回 0；失败时看 `logcat -s PackageDexOptimizer Installer`。
- `speed` 后 `/data` 占用增加，启动时间通常下降（以实测为准）。
- `speed-profile` 在 profile 存在时效果接近 `speed`，占用更小。
- `verify` 后启动变慢但最省空间，可作为回退。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| `compile` 失败 | 包名错/应用未安装 | `pm list packages` | 确认包名与用户 |
| `speed-profile` 无效果 | 没有 profile | 看 `/data/misc/profiles` | 先正常使用/导入 baseline profile |
| 编译后仍慢 | 启动瓶颈不在 DEX | `perfetto`/`am start -W` 分段 | 查 IO/渲染/初始化 |
| `/data` 空间不足 | `speed` 体积大 | `df -h /data` | 改 `speed-profile`/清理 |
| 后台任务不跑 | 未充电/未空闲/电量低 | `dumpsys jobscheduler` | 手动 `bg-dexopt-job` |
| 编译后崩溃 | 编译器/ART 问题 | `logcat` tombstone | `compile -m verify` 回退 |
| OTA 后首启动慢 | 未完成 boot-after-ota dexopt | `getprop pm.dexopt.boot-after-ota` | 等待/手动触发 |
| 不同用户表现不同 | dexopt 是包级共享 | 对比同一设备用户 | 不是 per-user 优化 |

## 9. 风险回退

- **回退命令**：`cmd package compile -m verify -f <pkg>`，最保守。
- **清理 profile**：`cmd package compile --reset <pkg>`（会丢热点，谨慎）。
- **属性回退**：把 `pm.dexopt.*` 改回基线值，重启生效。
- **空间保护**：低存储设备不要默认 `speed`；用 `speed-profile` 或安装时 `quicken/verify`。
- **灰度**：先在少量设备验证启动/崩溃/空间，再全量。

## 10. 延伸问答

**Q1. dexopt 和 AOT/JIT 是什么关系？**
A：dexopt 是把 DEX 编译成机器码/中间表示的过程；`speed` 接近全 AOT，`speed-profile` 按热点 AOT，运行时仍有 JIT。

**Q2. 为什么 `speed-profile` 需要 profile？**
A：它只编译 profile 里的热点方法；没有 profile 就没有热点信息，优化效果差甚至退化为 verify。

**Q3. dexopt 是 per-user 的吗？**
A：不是。APK/odex 是包级共享；不同用户共享同一份编译产物。

**Q4. `cmd package compile -m speed` 会影响所有用户吗？**
A：会。编译产物是包级的，所有用户共享。

**Q5. 后台 dexopt 什么时候跑？**
A：`BackgroundDexOptService` 由 JobScheduler 调度，通常在空闲/充电时；可手动 `bg-dexopt-job`。

**Q6. 安装时 dexopt 越强越好吗？**
A：不是。`speed` 会增加安装时间与存储占用；量产多用 `speed-profile` 或按设备能力分级。

**Q7. dexopt 失败会怎样？**
A：应用通常仍可解释执行；严重时启动变慢或崩溃，需要 `verify` 回退并看 ART 日志。

**Q8. 怎么衡量优化收益？**
A：固定设备、固定版本、清后台，连续 `am start -W` 取 `TotalTime` 中位数；同时记录 `/data` 占用与崩溃率。

**Q9. `pm.dexopt.*` 属性改了要重启吗？**
A：属性在下一次 dexopt 触发时生效；是否重启取决于触发时机，建议重启验证。

**Q10. 量产最容易踩的坑？**
A：默认开 `speed` 导致低存储设备空间不足、没有 profile 却配 `speed-profile`、OTA 后未触发 boot-after-ota 导致首启动慢。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `PackageManagerShellCommand.runCompile` | `frameworks/base/services/core/java/com/android/server/pm/PackageManagerShellCommand.java` | 1771 |
| `compile -m` 解析 | 同上 | 1796 |
| `compile -f` 解析 | 同上 | 1793 |
| `compile --check-prof` | 同上 | 1805 |
| `DexOptHelper` | `.../pm/DexOptHelper.java` | 80 |
| `performDexOptWithStatus` | 同上 | 405 |
| `performDexOptTraced` | 同上 | 409 |
| `PackageDexOptimizer.performDexOpt` | `.../pm/PackageDexOptimizer.java` | 216 |
| `Installer.dexopt` | `.../pm/Installer.java` | 611 |
| `BackgroundDexOptService` | `.../pm/BackgroundDexOptService.java` | 76 |
| `runBackgroundDexoptJob` | 同上 | 267 |
| `REASON_STRINGS` | `.../pm/PackageManagerServiceCompilerMapping.java` | 30-46 |
| `getSystemPropertyName` | 同上 | 66 |
| `PackageManagerService.performDexOptWithStatusByOption` | `.../pm/PackageManagerService.java` | 5371 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
