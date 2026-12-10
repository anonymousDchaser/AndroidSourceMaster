# 开机扫描耗时优化 Demo

> 导航：[总目录](../../../README.md) · [PKMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

PKMS 开机扫描是系统启动的关键路径之一：预置应用越多、APK 越大、overlay 越复杂，`boot_progress_pms_scan_end` 越晚，开机时间越长。

本 Demo 解决：

| 问题 | 目标 |
|---|---|
| 开机慢，怀疑 PKMS 扫描 | 用 EventLog 量化各阶段耗时 |
| 不知道哪个包最慢 | 给单包扫描加计时 |
| 预置应用太多 | 裁剪/延迟预装/移到可卸载分区 |
| 扫描并发不足 | 评估并行解析与缓存命中 |
| 优化后是否回退 | 有基线、有对比、有回退方案 |

**验收指标**：

- 能给出 `pms_start → system_scan_start → data_scan_start → scan_end → ready` 五段时间。
- 能定位 Top N 耗时包。
- 优化后 `scan_end - system_scan_start` 有可复现下降（具体数值以实测为准，不编造）。
- 优化不改变应用可见性/权限/组件行为。

## 2. AOSP 原生实现全景

### 2.1 启动阶段

PKMS 启动扫描的关键阶段由 EventLog 打点：

```text
frameworks/base/services/core/java/com/android/server/EventLogTags.logtags 行 162-170 实测
3060 boot_progress_pms_start
3070 boot_progress_pms_system_scan_start
3080 boot_progress_pms_data_scan_start
3090 boot_progress_pms_scan_end
3100 boot_progress_pms_ready
```

对应流程：

```mermaid
sequenceDiagram
    participant SS as SystemServer
    participant PKMS as PackageManagerService
    participant IA as InitAppsHelper
    participant SP as ScanPackageUtils
    SS->>PKMS: 生产构造 行1740
    PKMS->>IA: initSystemApps 行189
    IA->>SP: scanDirTracedLI 行396
    SP->>SP: scanPackageOnlyLI 行117
    PKMS->>IA: initNonSystemApps 行250
    PKMS->>PKMS: systemReady 行4075
```

### 2.2 系统 App 扫描

`InitAppsHelper.initSystemApps`（`InitAppsHelper.java:189`）会：

1. 先扫描 APEX 中的包（`mApexManager.scanApexPackagesTraced`）；
2. 扫描 `framework`、`priv-app`、`app`、`overlay` 等目录（`scanDirTracedLI`，`:396`）；
3. 记录系统扫描耗时（`logSystemAppsScanningTime`，`:225`）；
4. 处理系统 stub 包替换/禁用。

### 2.3 数据 App 扫描

`initNonSystemApps`（`:250`）扫描 `/data/app`，并写 `boot_progress_pms_data_scan_start`；完成后记录 `logNonSystemAppScanningTime`（`:290`）。

### 2.4 单包扫描与缓存

- `ScanPackageUtils.scanPackageOnlyLI`：`ScanPackageUtils.java:117`
- 解析缓存 `PackageCacher`：`.../pm/parsing/PackageCacher.java:42`；缓存命中计数 `sCachedPackageReadCount`（`:49`），每次命中 `incrementAndGet`（`:89`）。

缓存命中率高，说明大部分 APK 没有变化，扫描主要是读缓存；命中率低则解析/签名校验开销大。

### 2.5 关键日志

`logSystemAppsScanningTime` / `logNonSystemAppScanningTime` 会打印：

```text
Finished scanning system apps. Time: <ms>, packageCount: <n>
Finished scanning non-system apps. Time: <ms>, packageCount: <n>
```

配合 EventLog 可以区分「系统扫描」「数据扫描」「总启动」。

## 3. 原生能力边界

| 需求 | 原生支持 | 说明 |
|---|---|---|
| 跳过系统应用扫描 | ❌ | 系统应用必须扫描 |
| 并行扫描多个目录 | ⚠️ | 解析线程池可并行，目录顺序仍受控 |
| 跳过未变化 APK 的解析 | ✅ | `PackageCacher` 缓存 |
| 打印单包扫描耗时 | ❌ | 默认只有阶段总耗时，需要加日志 |
| 延迟预装应用 | ⚠️ | 可通过 `PRODUCT_PACKAGES`/分区/可卸载预装策略实现 |
| 跳过签名校验 | ❌ | 安全设计，不建议 |
| 减少 overlay 扫描 | ⚠️ | 取决于产品 overlay 数量 |

**结论**：能改的是「预置内容」与「可观测性」，不能改「系统应用必须扫描」这个前提。

## 4. 方案选型

| 方案 | 收益 | 风险 | 适用 |
|---|---|---|---|
| 裁剪预置应用 | 直接减少扫描包数 | 功能缺失 | 最优先 |
| 延迟预装/可卸载 | 首启动少扫 | 用户可见性变化 | 中 |
| 单包计时日志 | 可定位热点 | 日志开销（可限流） | 必做 |
| 并行解析调参 | 多核收益 | 线程竞争/内存 | 视设备 |
| 缓存优化 | 减少重复解析 | 缓存失效策略复杂 | 中长期 |
| 关闭开机 dexopt | 首启动快 | 首次运行慢 | 谨慎 |

**建议顺序**：先量化 → 再裁剪 → 再加日志定位 → 最后才动并行/缓存。

## 5. 完整实现

### 5.1 采集开机扫描时间线

```bash
#!/bin/bash
# scan_timeline.sh
set -euo pipefail

OUT="${1:-/tmp/pms_boot_events.txt}"

adb wait-for-device
adb root >/dev/null 2>&1 || true
adb logcat -b events -v time -d | grep -E "boot_progress_pms" > "$OUT" || true

echo "== EventLog =="
cat "$OUT"

echo "== 阶段耗时（ms，按上报顺序） =="
python3 - "$OUT" <<'PY'
import re, sys
rows=[]
for line in open(sys.argv[1], encoding='utf-8', errors='ignore'):
    m=re.search(r'boot_progress_pms_(\w+).*?:\s*(\d+)', line)
    if m:
        rows.append((m.group(1), int(m.group(2))))
if not rows:
    print('未采集到事件；确认已重启并等待开机完成')
    raise SystemExit
base=rows[0][1]
prev=base
for name,ts in rows:
    print(f'{name:22s} +{ts-base:6d} ms  delta={ts-prev:6d} ms')
    prev=ts
PY

echo "== 包数量 =="
adb shell dumpsys package packages | grep -c "Package \[" || true
```

> EventLog 的数值是 uptime 毫秒；不同设备/版本字段略有差异，脚本按最后一个数字解析。

### 5.2 给单包扫描加计时（可回退补丁）

在 `ScanPackageUtils.scanPackageOnlyLI` 入口与返回前加计时：

```java
// frameworks/base/services/core/java/com/android/server/pm/ScanPackageUtils.java 行 117 附近
public static ScanResult scanPackageOnlyLI(@NonNull ScanRequest request, ...) {
    final long scanStart = SystemClock.uptimeMillis();      // 新增
    // ... 原有逻辑 ...
    final long cost = SystemClock.uptimeMillis() - scanStart; // 新增
    if (cost > 50) {                                         // 只打印慢包，避免刷屏
        Slog.i(TAG, "scanPackageOnlyLI " + request.packageName
                + " cost=" + cost + "ms");
    }
    return result;
}
```

> 这是观测补丁，不改行为；量产可保留但建议加阈值/采样。行号以当前基线为准，插入位置在方法返回前。

### 5.3 找大包/多包

```bash
# 系统分区 APK 按大小排序（Top 30）
adb shell 'find /system /system_ext /product /vendor -name "*.apk" -type f 2>/dev/null' \
  | tr -d '\r' | while read -r f; do
      adb shell stat -c "%s %n" "$f" 2>/dev/null
    done | sort -nr | head -30

# 包数量按分区粗估
for d in /system/app /system/priv-app /product/app /product/priv-app /vendor/app; do
  echo -n "$d: "; adb shell "ls $d 2>/dev/null | wc -l"
done
```

### 5.4 预置裁剪示例（构建配置）

```make
# 从 PRODUCT_PACKAGES 移除不需要的预置应用（示例，按项目实际修改）
PRODUCT_PACKAGES := $(filter-out \
    LegacyCamera \
    PrintSpooler \
    , $(PRODUCT_PACKAGES))
```

> 具体变量名与可用包以项目 `device.mk`/`product.mk` 为准；不要在未确认依赖的情况下删除系统组件。

### 5.5 延迟预装/可卸载

- 把非首启动必需的应用放到可卸载预装列表（厂商机制不同，需按项目文档）；
- 用 `PRODUCT_PACKAGES` 与 `PRODUCT_DEXPREOPT_*` 控制是否首启动 dexopt；
- 对车机，倒车/DVR 相关应用应保留首启动可用，娱乐类可延迟。

### 5.6 构建期预置清单审计

扫描耗时首先取决于「扫多少、扫多大」。在改代码前先做一次构建产物审计：

```bash
#!/bin/bash
# audit_preinstalled.sh
set -uo pipefail

OUT="${1:-preinstall_audit.txt}"
: > "$OUT"

for part in system system_ext product vendor odm; do
  echo "== $part ==" | tee -a "$OUT"
  adb shell "find /$part -name '*.apk' -type f 2>/dev/null"     | tr -d '
'     | while read -r f; do
        adb shell stat -c "%s %n" "$f" 2>/dev/null
      done | sort -nr | head -50 | tee -a "$OUT"
done

echo "== 各分区 APK 数量 ==" | tee -a "$OUT"
for part in system system_ext product vendor odm; do
  n=$(adb shell "find /$part -name '*.apk' -type f 2>/dev/null | wc -l" | tr -d '
')
  echo "$part: $n" | tee -a "$OUT"
done

echo "== overlay 数量 ==" | tee -a "$OUT"
for part in system system_ext product vendor odm; do
  n=$(adb shell "find /$part/overlay -maxdepth 2 -type f 2>/dev/null | wc -l" | tr -d '
')
  echo "$part/overlay: $n" | tee -a "$OUT"
done
```

**审计结果怎么用**：

| 发现 | 动作 | 风险 |
|---|---|---|
| 单个 APK 超过 100MB | 拆分资源/移到可卸载预装 | 功能/资源缺失 |
| 某分区 APK 数量异常多 | 复核 `PRODUCT_PACKAGES` 继承链 | 误删依赖 |
| overlay 数量过多 | 合并/裁剪 overlay | 主题/配置变化 |
| 重复包名/多版本 | 查 `PRODUCT_PACKAGES` 冲突 | 覆盖顺序变化 |
| 娱乐类应用首启动预装 | 延迟预装/可卸载 | 用户首次使用需下载 |

> 「超过 100MB」只是经验阈值，不是硬标准；以设备实测扫描耗时为准。

**构建配置审计**：

```bash
# 在源码树中查预置继承（示例，按项目变量名调整）
grep -R "PRODUCT_PACKAGES" device/<厂商>/<产品>/ 2>/dev/null | head -50
grep -R "PRODUCT_PACKAGES" vendor/<厂商>/ 2>/dev/null | head -50
```

**注意**：`PRODUCT_PACKAGES` 可能被多个 `device.mk`/`product.mk`/`vendor.mk` 叠加；删除前用 `git grep` 确认没有其他模块依赖。


### 5.7 优化前后对比模板

| 指标 | 基线 | 优化后 | 变化 | 备注 |
|---|---|---|---|---|
| `pms_start → system_scan_start` | 待填 | 待填 | 待填 | 系统扫描启动延迟 |
| `system_scan_start → data_scan_start` | 待填 | 待填 | 待填 | 系统应用扫描 |
| `data_scan_start → scan_end` | 待填 | 待填 | 待填 | 数据应用扫描 |
| `scan_end → pms_ready` | 待填 | 待填 | 待填 | 收尾/ready |
| 系统应用数 | 待填 | 待填 | 待填 | `dumpsys package packages` |
| `/system` APK 总大小 | 待填 | 待填 | 待填 | `du`/审计脚本 |
| 单包最慢耗时 | 待填 | 待填 | 待填 | `scanPackageOnlyLI` 日志 |

**记录规则**：

- 同一设备、同一版本、同一预置清单，至少 3 次冷启动；
- 取中位数，不用单次最好值；
- 同时记录功能回归（关键应用启动、权限、组件）；
- 优化收益与「包数量/大小」的变化要能对上，否则可能是别的阶段变了。


## 6. 集成编译

**脚本**：`tools/scan_timeline.sh`。

**补丁编译**：

```bash
source build/envsetup.sh
lunch <目标产品>
mmm frameworks/base/services/core -j$(nproc)
# 或整包
make -j$(nproc)
```

**部署**：

```bash
adb root && adb remount
adb push out/target/product/<产品>/system/framework/services.jar /system/framework/
adb reboot
```

> 改 `services.jar` 属于系统级变更，必须整包验证；量产不要只 push 单文件。

## 7. 验证方法

```bash
# 1. 重启并等待开机完成
adb reboot
adb wait-for-device
sleep 30

# 2. 采集时间线
./scan_timeline.sh

# 3. 看阶段日志
adb logcat -d -s PackageManager PackageManagerService | grep -E "Finished scanning|Scanning"

# 4. 看缓存/包数
adb shell dumpsys package packages | grep -c "Package \["

# 5. 对比优化前后
# 同一设备、同一版本、清后台、固定亮度/网络，至少 3 次冷启动取中位数
```

**预期现象**：

- 优化后 `system_scan_start → scan_end` 变短；
- 包数量下降或大包减少；
- 单包日志能定位 Top 慢包；
- 应用可见性、权限、组件无回归。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 采不到 EventLog | 已过开机窗口/缓冲区覆盖 | `logcat -b events -g` | 重启后立即采集 |
| 扫描时间反而变长 | 日志/补丁开销 | 对比无补丁版本 | 加阈值/采样 |
| 包数量没变 | 裁剪未生效 | `pm path <pkg>` | 检查 `PRODUCT_PACKAGES`/分区 |
| 应用消失 | 误删系统组件 | `logcat`/`dumpsys package` | 回滚预置列表 |
| 开机卡在 PKMS | 大包解析/签名慢 | `logcat -s PackageManager` | 定位慢包，拆分/裁剪 |
| 缓存命中率低 | APK 频繁变化/缓存失效 | 看 `PackageCacher` 日志 | 检查构建时间戳/签名 |
| 优化后首启动慢 | 关了 dexopt | `getprop pm.dexopt.*` | 恢复策略或延迟 dexopt |

## 9. 风险回退

- **补丁回退**：删除 `scanPackageOnlyLI` 计时日志，重新编译 `services.jar`。
- **预置回退**：恢复 `PRODUCT_PACKAGES`，整包重刷。
- **属性回退**：恢复 `pm.dexopt.*` 与预装策略。
- **灰度**：先在样机验证 3 次冷启动 + 关键应用启动，再推量产。
- **监控**：保留 `boot_progress_pms_*` 采集脚本，作为回归基线。

## 10. 延伸问答

**Q1. 开机扫描慢一定是 PKMS 吗？**
A：不一定。先用 EventLog 看 `pms_*` 五段，再看 SystemServer/zygote/installd；PKMS 只占其中一段。

**Q2. 为什么系统应用必须扫描？**
A：系统应用参与权限、组件、签名、共享库等系统行为，跳过会导致框架状态不一致。

**Q3. 并行扫描能开多大？**
A：取决于 CPU 核数、内存与 IO；解析线程池过大会争抢 IO/内存，反而变慢，需实测。

**Q4. 缓存命中率怎么提高？**
A：减少 APK 无意义变更（构建时间戳/签名）、保持包路径稳定、避免频繁 overlay 变更。

**Q5. 预置应用越少越好吗？**
A：不是。车机倒车/DVR 等首启动必需应用必须保留；裁剪的是娱乐/低频应用。

**Q6. 关掉开机 dexopt 会怎样？**
A：首启动变快，但应用首次运行可能更慢；需用 `speed-profile`/后台任务补回。

**Q7. 怎么定位单个慢包？**
A：用本 Demo 的 `scanPackageOnlyLI` 计时补丁，或 `perfetto` 看 `pm` 相关 slice。

**Q8. 优化后怎么证明没有功能回归？**
A：对比 `dumpsys package` 的包列表/权限/组件，跑关键应用启动与 CTS 相关用例。

**Q9. OTA 后扫描为什么更慢？**
A：APK 变化导致缓存失效、需要重新解析/签名校验/dexopt；属于预期，需优化增量。

**Q10. 量产最稳的优化顺序？**
A：先量化 → 裁预置 → 加单包计时 → 调并行/缓存 → 最后才动 dexopt。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `InitAppsHelper.initSystemApps` | `frameworks/base/services/core/java/com/android/server/pm/InitAppsHelper.java` | 189 |
| `initNonSystemApps` | 同上 | 250 |
| `scanDirTracedLI` | 同上 | 396 |
| `logSystemAppsScanningTime` | 同上 | 225 |
| `logNonSystemAppScanningTime` | 同上 | 290 |
| `ScanPackageUtils.scanPackageOnlyLI` | `.../pm/ScanPackageUtils.java` | 117 |
| `PackageCacher` | `.../pm/parsing/PackageCacher.java` | 42 |
| `sCachedPackageReadCount` | 同上 | 49 |
| `PackageManagerService` 生产构造 | `.../pm/PackageManagerService.java` | 1740 |
| `systemReady` | 同上 | 4075 |
| `boot_progress_pms_start` | `.../server/EventLogTags.logtags` | 162 |
| `boot_progress_pms_system_scan_start` | 同上 | 164 |
| `boot_progress_pms_data_scan_start` | 同上 | 166 |
| `boot_progress_pms_scan_end` | 同上 | 168 |
| `boot_progress_pms_ready` | 同上 | 170 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [PKMS 版本演进](../../17_version_diff/PKMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [PKMS 调试手册](../../18_debugging/PKMS调试手册.md)。
