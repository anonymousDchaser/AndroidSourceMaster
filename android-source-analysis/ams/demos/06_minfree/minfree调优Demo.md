# AMS Demo 06：minfree 调优（深度版，完整可照抄）

> 导航：[总目录](../../../README.md) · [AMS](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 对应专题：`ams/13` 案例 6 ｜ 机制基础：`ams/07` 的内存与 OOM 章节
> 源码基线：AOSP 源码根目录（Android 13 / TP1A，MTK 定制分支；行号均来自本基线真实 grep/sed）
> 核心文件：`services/core/java/com/android/server/am/ProcessList.java`、`ActivityManagerConstants.java`、`system/memory/lmkd/lmkd.cpp`、`system/memory/lmkd/reaper.cpp`、`core/res/res/values/config.xml`
> 一句话摘要：minfree 只是“**给 lmkd 的一组水位线**”，它决定“内存低到什么程度开始杀”，不决定“先杀谁”；在 A13 默认 PSI 策略下，**改 minfree 甚至不会改变 lmkd 的选择**。

---

## 一、场景与需求

### 1.1 手机视角：别杀我的导航和相机

用户开着导航、切到相机拍照、再回微信，整个过程不能出现相机黑屏、导航重启、桌面重载。系统要在“保留足够 cached 应用提升冷启动速度”和“留足空闲内存避免 direct reclaim 卡顿”之间取平衡，这个平衡点就是 minfree：太低会卡，太高会杀。

### 1.2 车机 / DVR 视角：多屏、多用户、长时间驻留

车机的内存形态与手机不同：

- 同时存在中控、仪表、后排三块屏，SurfaceFlinger 的 buffer 占用是手机的数倍。
- 多用户常驻，cached 进程数量天然更多。
- DVR 持续录像，相机/编码器需要大块连续内存，最怕 direct reclaim。
- 熄火后长时间待机，不能靠“频繁杀进程”换内存，否则唤醒即卡。

因此车机的 minfree 目标不是“跑分好看”，而是**在录像与导航峰值下，仍然保留足够 free 与 file cache，且不误杀关键进程**。

### 1.3 业务痛点

| 痛点 | 现象 | 根因方向 |
|---|---|---|
| 改了 minfree 没效果 | `getprop` 变了，杀进程行为没变 | lmkd 默认走 PSI，不读 minfree |
| 相机黑屏 | 打开相机瞬间可用内存不足 | minfree 过高，file cache 被清空 |
| 导航重启 | 切后台后被当 cached 杀掉 | 关键进程 adj 仍为 900，minfree 只加速了死亡 |
| 桌面重载 | Launcher 被回收 | empty 进程数量超限，与 minfree 无关 |
| 开机卡顿 | 开机阶段大量 direct reclaim | 预留不足或 minfree 档位不合理 |
| 多 SKU 一套值 | 2GB 与 8GB 设备体验差异大 | 默认算法在 >700MB 后不再缩放 |
| 误杀率上升 | 调大后 cached 频繁重建 | 水位线过高，回收过于激进 |

### 1.4 可量化验收指标

| 指标 | 目标值 | 测量口径 |
|---|---|---|
| 关键进程误杀 | 0 次/天 | `dumpsys activity lmk` 按 adj 段计数 |
| 可用内存 P5 | ≥ 目标水位 | `dumpsys meminfo` 的 Free RAM |
| direct reclaim | 每分钟 0 次 | `/proc/vmstat` 的 `pgscan_direct` 增量 |
| PSI some avg10 | ≤ 5% | `/proc/pressure/memory` |
| 相机首帧 | ≤ 800ms | 打开相机到预览首帧 |
| 桌面重载 | 0 次/小时 | Launcher 进程 pid 变化 |
| 开机时间 | 不劣化 > 5% | `boot_progress` 时间戳 |
| 多 SKU 一致 | 同档位差异 ≤ 10% | 各 SKU 同口径压测 |

### 1.5 一句话结论

**先确认 lmkd 用的是哪条策略，再谈 minfree。** 在 PSI 模式下，minfree 只影响 `ActivityManager.MemoryInfo` 的阈值，不影响杀谁。

---

## 二、AOSP 原生实现全景

### 2.1 分层

```mermaid
graph TD
    CFG[config 资源与系统属性] --> PL[ProcessList 计算六档水位]
    PL -->|LMK_TARGET| SOCK[lmkd socket]
    PL -->|sys.sysctl.extra_free_kbytes| KERNEL[内核水位]
    SOCK --> LMKD[lmkd]
    LMKD -->|PSI 模式| PSI[按压力与 thrashing 选择]
    LMKD -->|minfree 模式| WATER[按 minfree 与 adj 选择]
    PSI --> REAP[reaper 杀进程]
    WATER --> REAP
    PL --> MI[ActivityManager.MemoryInfo 阈值]
    AMS[ActivityManagerConstants] --> EMPTY[empty 进程数量上限]
```

两条独立链路必须分清：

- **杀进程链路**：`ProcessList` 算水位 → 通过 `LMK_TARGET` 发给 lmkd → lmkd 决策。
- **内存状态链路**：`ProcessList.getMemLevel` 把同一组水位映射成 `MemoryInfo.threshold`，供应用判断 `lowMemory`。

### 2.2 六槽水位与 adj 的对应

`ProcessList` 的 `mOomAdj` 只有六档（行 384-389）：

| 槽位 | adj 常量 | 数值 | 含义 |
|---|---|---|---|
| 0 | `FOREGROUND_APP_ADJ` | 0 | 前台 |
| 1 | `VISIBLE_APP_ADJ` | 100 | 可见 |
| 2 | `PERCEPTIBLE_APP_ADJ` | 200 | 可感知 |
| 3 | `PERCEPTIBLE_LOW_APP_ADJ` | 250 | 低可感知 |
| 4 | `CACHED_APP_MIN_ADJ` | 900 | cached 起点 |
| 5 | `CACHED_APP_LMK_FIRST_ADJ` | 950 | cached 优先死 |

对应的默认水位（KB）与页数（4KB 页）：

| 槽位 | adj | 默认 high KB | 64 位修正 | 页数 |
|---|---|---|---|---|
| 0 | 0 | 73728 | 73728 | 18432 |
| 1 | 100 | 92160 | 92160 | 23040 |
| 2 | 200 | 110592 | 110592 | 27648 |
| 3 | 250 | 129024 | 129024 | 32256 |
| 4 | 900 | 147456 | 221184 | 55296 |
| 5 | 950 | 184320 | 322560 | 80640 |

64 位修正来自 `updateOomLevels`：槽位 4 乘 1.5，槽位 5 乘 1.75（行 927-933）。

### 2.3 源码点 1：三组数组

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 384-401
    private final int[] mOomAdj = new int[] {
            FOREGROUND_APP_ADJ, VISIBLE_APP_ADJ, PERCEPTIBLE_APP_ADJ,
            PERCEPTIBLE_LOW_APP_ADJ, CACHED_APP_MIN_ADJ, CACHED_APP_LMK_FIRST_ADJ
    };
    // These are the low-end OOM level limits.  This is appropriate for an
    // HVGA or smaller phone with less than 512MB.  Values are in KB.
    private final int[] mOomMinFreeLow = new int[] {
            12288, 18432, 24576,
            36864, 43008, 49152
    };
    // These are the high-end OOM level limits.  This is appropriate for a
    // 1280x800 or larger screen with around 1GB RAM.  Values are in KB.
    private final int[] mOomMinFreeHigh = new int[] {
            73728, 92160, 110592,
            129024, 147456, 184320
    };
    // The actual OOM killer memory levels we are using.
    private final int[] mOomMinFree = new int[mOomAdj.length];
```

三个要点：

1. **只有六档**，因为旧内核 OOM killer 只支持六个槽位，这个限制一直保留。
2. **Low/High 是插值端点**，不是两套配置；实际值由内存与屏幕尺寸算出的 `scale` 插值。
3. **`mOomMinFree` 是运行值**，所有下发与 `MemoryInfo` 都读它，改配置最终要落到这个数组。

### 2.4 源码点 2：scale 算法与“为什么 8GB 和 2GB 一样”

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 896-926
    private void updateOomLevels(int displayWidth, int displayHeight, boolean write) {
        // Scale buckets from avail memory: at 300MB we use the lowest values to
        // 700MB or more for the top values.
        float scaleMem = ((float) (mTotalMemMb - 350)) / (700 - 350);

        // Scale buckets from screen size.
        int minSize = 480 * 800;  //  384000
        int maxSize = 1280 * 800; // 1024000  230400 870400  .264
        float scaleDisp = ((float)(displayWidth * displayHeight) - minSize) / (maxSize - minSize);
        if (false) {
            Slog.i("XXXXXX", "scaleMem=" + scaleMem);
            Slog.i("XXXXXX", "scaleDisp=" + scaleDisp + " dw=" + displayWidth
                    + " dh=" + displayHeight);
        }

        float scale = scaleMem > scaleDisp ? scaleMem : scaleDisp;
        if (scale < 0) scale = 0;
        else if (scale > 1) scale = 1;
        int minfree_adj = Resources.getSystem().getInteger(
                com.android.internal.R.integer.config_lowMemoryKillerMinFreeKbytesAdjust);
        int minfree_abs = Resources.getSystem().getInteger(
                com.android.internal.R.integer.config_lowMemoryKillerMinFreeKbytesAbsolute);
        if (false) {
            Slog.i("XXXXXX", "minfree_adj=" + minfree_adj + " minfree_abs=" + minfree_abs);
        }

        final boolean is64bit = Build.SUPPORTED_64_BIT_ABIS.length > 0;

        for (int i = 0; i < mOomAdj.length; i++) {
            int low = mOomMinFreeLow[i];
            int high = mOomMinFreeHigh[i];
```

这是全篇最容易被忽略的一段：

- `scaleMem = (总内存MB - 350) / 350`，**总内存 ≥ 700MB 时就被 clamp 到 1**。
- `scaleDisp = (像素数 - 384000) / 640000`，**1280x800 以上也被 clamp 到 1**。
- 因此现代设备（≥ 1GB、≥ 720p）的 `scale` 恒为 1，`mOomMinFree` 就等于 `mOomMinFreeHigh`（含 64 位修正）。

结论：**默认算法在 2GB、4GB、8GB 设备上给出同一组水位**。想让 8GB 车机多留内存，必须用 `config_lowMemoryKillerMinFreeKbytesAbsolute` 或厂商覆盖，不能指望 scale。

`minfree_abs` 的语义也要说清（行 935-940）：

```text
mOomMinFree[i] = minfree_abs * 默认[i] / 默认[最后一档]
```

它是“**最后一档的总水位**”，其余档按比例缩放，不是给每一档单独赋值。

### 2.5 源码点 3：下发的是页数，不是 KB

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 976-990
        if (write) {
            ByteBuffer buf = ByteBuffer.allocate(4 * (2 * mOomAdj.length + 1));
            buf.putInt(LMK_TARGET);
            for (int i = 0; i < mOomAdj.length; i++) {
                buf.putInt((mOomMinFree[i] * 1024)/PAGE_SIZE);
                buf.putInt(mOomAdj[i]);
            }

            writeLmkd(buf, null);
            SystemProperties.set("sys.sysctl.extra_free_kbytes", Integer.toString(reserve));
            mOomLevelsSet = true;
        }
        // GB: 2048,3072,4096,6144,7168,8192
        // HC: 8192,10240,12288,14336,16384,20480
    }
```

两个单位陷阱：

1. **Java 侧是 KB，lmkd 侧是页**。`mOomMinFree[i] * 1024 / PAGE_SIZE` 完成换算，4KB 页下 322560KB = 80640 页。
2. **`LMK_TARGET` 是 socket 协议**，不是写 sysfs。`writeLmkd` 在行 1483-1497，连接失败会重试三次。

同时写入 `sys.sysctl.extra_free_kbytes`（行 985），值是 `reserve`：

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 959
        int reserve = displayWidth * displayHeight * 4 * 3 / 1024;
```

1920x1080 下约 24300KB，即 23.7MB。它的含义是“留出 3 个全屏 32bpp buffer 的空间，避免分配时进入 direct reclaim”。**这条链路影响内核水位，不经过 lmkd**。

### 2.6 源码点 4：getMemLevel 与 MemoryInfo 阈值

```java
// frameworks/base/services/core/java/com/android/server/am/ProcessList.java 行 1366-1376
        return now + delay;
    }

    long getMemLevel(int adjustment) {
        for (int i = 0; i < mOomAdj.length; i++) {
            if (adjustment <= mOomAdj[i]) {
                return mOomMinFree[i] * 1024;
            }
        }
        return mOomMinFree[mOomAdj.length - 1] * 1024;
    }
```

`getMemoryInfo`（行 1530-1541）用它算：

| 字段 | 取值 | 默认 64 位结果 |
|---|---|---|
| `threshold` | `getMemLevel(HOME_APP_ADJ)` | `HOME_APP_ADJ=600` 落到 900 槽，约 216MB |
| `hiddenAppThreshold` | `getMemLevel(CACHED_APP_MIN_ADJ)` | 约 216MB |
| `secondaryServerThreshold` | `getMemLevel(SERVICE_ADJ)` | `SERVICE_ADJ=500` 也落到 900 槽 |
| `visibleAppThreshold` | `getMemLevel(VISIBLE_APP_ADJ)` | 约 90MB |
| `foregroundAppThreshold` | `getMemLevel(FOREGROUND_APP_ADJ)` | 约 72MB |

关键细节：**`HOME_APP_ADJ=600` 不在 `mOomAdj` 里**，所以它会落到第一个 ≥ 600 的槽位 900。也就是说，`MemoryInfo.threshold` 实际等于 cached 档水位，而不是独立的 home 档。

`lowMemory` 的判定（行 1536-1538）是 `availMem < homeAppMem + (cachedAppMem - homeAppMem)/2`；在本基线二者同槽，等价于 `availMem < threshold`。所以**调大 minfree 会让更多应用认为系统低内存**，从而主动释放资源。这是 minfree 的第二个副作用。

### 2.7 empty 进程上限：另一条与 minfree 无关的线

`ActivityManagerConstants` 的 `MAX_CACHED_PROCESSES` 默认 32（行 149），`computeEmptyProcessLimit` 返回一半（行 1134-1136），`CUR_TRIM_EMPTY_PROCESSES` 再取一半（行 752）。所以“cached 太多”时，AMS 会先主动杀 empty，**不等 lmkd**。这也是“调 minfree 没用”的常见原因：进程是被数量上限杀的，不是被 LMKD 杀的。

### 2.8 源码点 5：lmkd 的 minfree 模式

```cpp
// system/memory/lmkd/lmkd.cpp 行 3021-3048 节选
    if (use_minfree_levels) {
        int i;

        other_free = mi.field.nr_free_pages - zi.totalreserve_pages;
        if (mi.field.nr_file_pages > (mi.field.shmem + mi.field.unevictable + mi.field.swap_cached)) {
            other_file = (mi.field.nr_file_pages - mi.field.shmem -
                          mi.field.unevictable - mi.field.swap_cached);
        } else {
            other_file = 0;
        }

        min_score_adj = OOM_SCORE_ADJ_MAX + 1;
        for (i = 0; i < lowmem_targets_size; i++) {
            minfree = lowmem_minfree[i];
            if (other_free < minfree && other_file < minfree) {
                min_score_adj = lowmem_adj[i];
                break;
            }
        }

        if (min_score_adj == OOM_SCORE_ADJ_MAX + 1) {
            return;
        }

        goto do_kill;
    }
```

逐段拆：

- **`other_free` 扣掉 `totalreserve_pages`**，即内核保留页不算可用。
- **`other_file` 是真正的 file cache**，扣掉 shmem、unevictable、swap_cached。
- **必须 free 与 file 同时低于水位**才触发，只有一个低不算。
- **从第 0 档向上找，命中即停**，所以 `min_score_adj` 是“当前压力对应的最大可杀 adj”。

`lowmem_minfree` 与 `lowmem_adj` 来自 `cmd_target`（行 1376-1424），即 ProcessList 发来的 `LMK_TARGET`。`cmd_target` 还会把结果写到 `sys.lmk.minfree_levels`（行 1424），这就是验证命令能读到的那条属性。

另外，只有内核模块存在时，lmkd 才会写 `/sys/module/lowmemorykiller/parameters/minfree`（行 103-104、1440-1445）：

```text
snprintf(val, sizeof(val), "%d", use_inkernel_interface ? lowmem_minfree[i] : 0);
...
writefilestring(INKERNEL_MINFREE_PATH, minfreestr, true);
```

若 `has_inkernel_module` 为 false，该 sysfs 节点不存在或写入无效；A13 的 GKI 设备必须先 `ls` 确认，不能假设 `/sys/module/lowmemorykiller/parameters/minfree` 一定存在。

### 2.9 PSI 模式：默认走的是这条

```text
// system/memory/lmkd/lmkd.cpp 行 3241-3247
bool use_new_strategy =
    GET_LMK_PROPERTY(bool, "use_new_strategy", low_ram_device || !use_minfree_levels);
if (!use_new_strategy && memcg_version() != MemcgVersion::kV1) {
    ALOGE("Old kill strategy can only be used with v1 cgroup hierarchy");
    return false;
}
```

`GET_LMK_PROPERTY` 的读取顺序是 `persist.device_config.lmkd_native.<name>` 优先，其次 `ro.lmk.<name>`（行 126-129）。所以：

- 默认 `use_minfree_levels=false`，非 low_ram 设备 `use_new_strategy=true`。
- **默认走 PSI，`LMK_TARGET` 基本不参与杀谁**。
- 只有 `ro.lmk.use_minfree_levels=1` 才回到水位线模式。

PSI 阈值（行 220-226）：

| 压力级别 | stall 类型 | 运行默认 | 说明 |
|---|---|---|---|
| LOW | 不使用 | 关闭 | `level_oomadj` 默认 `OOM_MAX+1` |
| MEDIUM | PSI_SOME | 70ms/1s | `ro.lmk.psi_partial_stall_ms` 默认 70，低内存设备 200 |
| CRITICAL | PSI_FULL | 700ms/1s | `ro.lmk.psi_complete_stall_ms` 默认 700 |

静态数组在行 220-226 给的是 100ms/70ms，但 `init_mp_psi` 在行 3248-3252 会用属性值覆盖为 70/700；不要拿数组初值当运行值。

`level_oomadj` 默认值在行 3742-3746：LOW 关闭、MEDIUM 800、CRITICAL 0。注意这是**旧策略**的兜底；PSI 新策略会在 `mp_event_psi`（行 2595）里按 thrashing 动态算 `min_score_adj`，并在 critical stall 时直接降到 0（行 2870）。

### 2.10 决策链

```mermaid
sequenceDiagram
    participant K as 内核
    participant L as lmkd
    participant CFG as 配置与属性
    participant P as 进程表

    K->>L: 内存压力事件
    L->>CFG: 读 use_minfree_levels 与 PSI 阈值
    alt minfree 模式
        L->>L: 比较 other_free 与 other_file
        L->>L: 取 lowmem_adj 作为 min_score_adj
    else PSI 模式
        L->>L: 读 PSI stall 与 thrashing
        L->>L: 动态计算 min_score_adj
    end
    L->>P: 扫描 adj 大于等于阈值的进程
    P-->>L: 返回候选
    L->>K: SIGKILL 并记录 kill 统计
```

### 2.11 “调 minfree 不等于调 lmkd”

| 你以为 | 实际 | 依据 |
|---|---|---|
| 改 `config_lowMemoryKillerMinFreeKbytesAbsolute` 就会改变杀进程 | 只在 lmkd 使用水位线模式时生效 | `lmkd.cpp` 行 3021、3241 |
| 改 `mOomMinFreeHigh` 就能立刻生效 | 要等 `applyDisplaySize` 触发 `updateOomLevels` 且 `write=true` | `ProcessList.java` 行 861-868 |
| 直接写 `/sys/module/.../minfree` | GKI 无该节点或不生效 | `lmkd.cpp` 行 103、1440 |
| 调大 minfree 就少杀关键进程 | 关键进程 adj 不变，仍按 adj 排序 | `ProcessList.java` 行 384 |
| 调 minfree 只影响杀进程 | 还影响 `MemoryInfo.threshold` 与 `lowMemory` | `ProcessList.java` 行 1530 |
| 调 minfree 能控制 cached 数量 | 数量由 AMS 的 32/16 上限控制 | `ActivityManagerConstants` 行 149、1134 |

### 2.12 车机内存规划

**第一步，算预留。** 三块屏的 buffer 与系统水位：

```text
预留 = 三块屏 buffer 之和 + 相机/编码器峰值 + 系统保留
单屏 1920x1080 32bpp 三缓冲 = 1920*1080*4*3/1024 ≈ 23.7MB
三块屏 ≈ 71MB
```

`ProcessList` 只按主屏算 `reserve`（行 959），多屏车机必须在产品配置里额外补足，否则主屏水位够了，副屏分配仍会 direct reclaim。

**第二步，按总内存给最后一档水位。** 以下是起始值，不是结论：

| 总内存 | 最后一档 KB | 页数 | 首次建议 |
|---|---|---|---|
| 2GB | 184320 | 46080 | 保持默认 |
| 4GB | 307200 | 76800 | 观察 PSI |
| 6GB | 409600 | 102400 | 观察误杀 |
| 8GB | 512000 | 128000 | 结合相机峰值 |

**第三步，验证不误杀。** 三个口径必须同时看：

- `dumpsys activity lmk`：各 adj 段的 kill 计数，关键进程段必须为 0。
- `/proc/pressure/memory`：`some avg10` 与 `full avg10` 是否长期高位。
- `/proc/vmstat` 的 `pgscan_direct` 增量：是否仍有 direct reclaim。

只盯“可用内存”会误判：可用内存高但 PSI 高，说明回收跟不上分配，应该继续调水位或查泄漏。

---

## 三、原生能力边界

### 3.1 能做到的

| 能力 | 源码依据 | 说明 |
|---|---|---|
| 六档水位配置 | `ProcessList.java` 行 384-401 | 编译期或资源覆盖 |
| 运行时按比例调整 | `ProcessList.java` 行 914-948 | `config_*Adjust` 与 `Absolute` |
| 下发 LMK_TARGET | `ProcessList.java` 行 976-984 | socket 协议 |
| 设置内核预留 | `ProcessList.java` 行 985 | `sys.sysctl.extra_free_kbytes` |
| 切换 lmkd 策略 | `lmkd.cpp` 行 3762-3763 | `ro.lmk.use_minfree_levels` |
| 调 PSI 阈值 | `lmkd.cpp` 行 220-226 | `ro.lmk.psi_*` |

### 3.2 做不到的

| 做不到 | 原因 | 依据 |
|---|---|---|
| 用 minfree 指定“杀哪个包” | 只按 adj 选，不认包名 | `ProcessList.java` 行 384 |
| 在 PSI 模式下靠 minfree 改变行为 | 默认不读水位线 | `lmkd.cpp` 行 3241 |
| 保证改完立即生效 | 需 `write=true` 的 `updateOomLevels` | `ProcessList.java` 行 861-868 |
| 控制 cached 数量 | 由 AMS 上限控制 | `ActivityManagerConstants` 行 149 |
| 阻止 critical stall 杀可感知进程 | `min_score_adj` 可降到 0 | `lmkd.cpp` 行 2870 |
| 在无内核模块时写 sysfs | 节点不存在 | `lmkd.cpp` 行 1440 |

### 3.3 为什么边界在这里

minfree 是一组**全局水位**，不是策略引擎。它的设计目标是“用最少的配置覆盖大多数设备”，所以只有六档、只按 adj 排序、只在内存压力事件上触发。

真正的策略在 lmkd：PSI、thrashing、swap、per-app memcg。Android 10 以后逐步把“什么时候杀”从 minfree 迁移到 PSI，就是为了避免“水位线调高导致过度回收、调低导致卡顿”的两难。

---

## 四、定制方案设计与选型

### 4.1 方案对比一：调参入口

| 方案 | 做法 | 生效时机 | 风险 | 适用 |
|---|---|---|---|---|
| A. 资源覆盖 | `config_lowMemoryKillerMinFreeKbytesAbsolute` | 开机 `applyDisplaySize` | 低 | 首选 |
| B. ProcessList 注入 | 读属性覆盖 `mOomMinFree` | 下次 `updateOomLevels` | 中 | 需要运行时调 |
| C. lmkd 属性 | `ro.lmk.use_minfree_levels` 与 PSI 阈值 | lmkd 重启 | 中 | 需要改策略 |
| D. 内核 sysfs | 直接写 minfree | 立即 | 高，且常无效 | 不推荐 |

### 4.2 方案对比二：PSI 与水位线

| 维度 | PSI 模式 | minfree 模式 |
|---|---|---|
| 默认 | 是 | 否 |
| 决策依据 | stall 与 thrashing | free 与 file 水位 |
| 可预测性 | 中 | 高 |
| 抗突发分配 | 好 | 差 |
| 调参难度 | 高 | 低 |
| 适用 | 手机、车机通用 | 固定内存 SKU、回归测试 |

选 **A + PSI 为主**：用资源覆盖给出合理水位，同时保留 PSI 的自适应能力；只有在需要确定性行为的产线测试场景，才切 minfree 模式。

### 4.3 选定架构

```mermaid
graph TD
    SKU[产品 SKU 配置] --> RES[config 资源 Absolute 与 Adjust]
    RES --> PL[ProcessList 计算六档]
    PROP[persist.sys.ams.demo.minfree] --> TUN[MinfreeTuner 覆盖]
    TUN --> PL
    PL --> SOCK[LMK_TARGET 下发]
    PL --> MI[MemoryInfo 阈值]
    SOCK --> LMKD[lmkd]
    PSIP[ro.lmk.psi 阈值] --> LMKD
    LMKD --> KILL[按 adj 杀进程]
    MI --> APP[应用低内存回调]
```

### 4.4 影响面分析

| 影响面 | 改动 | 风险 | 缓解 |
|---|---|---|---|
| 内存 | 水位变化 | 过高误杀、过低卡顿 | ±20% 步进，压测回归 |
| 应用行为 | `lowMemory` 阈值变化 | 应用提前释放缓存 | 灰度观察 |
| 开机 | 水位初始化 | 开机阶段杀进程 | 开机白名单与延迟生效 |
| 多屏 | reserve 只按主屏 | 副屏 direct reclaim | 产品配置补足 |
| 多用户 | cached 数量翻倍 | 数量上限先触发 | 同步调 `max_cached_processes` |
| lmkd | 策略切换 | 行为不可预测 | 固定 SKU 才切 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.ams.demo.minfree` | 空 | 六档 KB，逗号分隔，空则用默认 |
| `persist.sys.ams.demo.minfree_scale` | 100 | 百分比缩放，100 表示不变 |
| `persist.sys.ams.demo.minfree_trace` | 0 | 打印最终六档 |
| `ro.lmk.use_minfree_levels` | 0 | 是否启用 lmkd 水位线模式 |
| `ro.lmk.psi_partial_stall_ms` | 70 | PSI 部分停顿阈值 |
| `ro.lmk.psi_complete_stall_ms` | 700 | PSI 完全停顿阈值 |

前三个是厂商属性，后三个是 lmkd 属性，必须在 `product.prop` 或 `system.prop` 固化，`setprop` 对 `ro.` 无效。

### 5.2 MinfreeTuner：运行时覆盖

```java
// 文件：frameworks/base/services/core/java/com/android/server/am/MinfreeTuner.java
package com.android.server.am;

import android.os.SystemProperties;
import android.text.TextUtils;
import android.util.Slog;

/** 厂商定制：minfree 六档覆盖。只读属性，禁止 IO。 */
final class MinfreeTuner {
    private static final String TAG = "MinfreeTuner";
    private static final String PROP_VALUES = "persist.sys.ams.demo.minfree";
    private static final String PROP_SCALE = "persist.sys.ams.demo.minfree_scale";
    private static final String PROP_TRACE = "persist.sys.ams.demo.minfree_trace";

    private MinfreeTuner() {}

    /** 返回 true 表示已覆盖，调用方不要再走默认插值。 */
    static boolean apply(int[] minFree) {
        if (minFree == null || minFree.length != 6) {
            return false;
        }
        boolean changed = false;
        String raw = SystemProperties.get(PROP_VALUES, "");
        if (!TextUtils.isEmpty(raw)) {
            String[] parts = raw.split(",");
            if (parts.length == 6) {
                try {
                    for (int i = 0; i < 6; i++) {
                        int kb = Integer.parseInt(parts[i].trim());
                        if (kb <= 0) {
                            return false;
                        }
                        minFree[i] = kb;
                    }
                    changed = true;
                } catch (NumberFormatException e) {
                    Slog.w(TAG, "bad minfree list: " + raw, e);
                    return false;
                }
            }
        }
        int scale = SystemProperties.getInt(PROP_SCALE, 100);
        if (!changed && scale == 100) {
            return false;
        }
        if (scale != 100) {
            for (int i = 0; i < 6; i++) {
                minFree[i] = Math.max(1024, minFree[i] * scale / 100);
            }
            changed = true;
        }
        if (SystemProperties.getBoolean(PROP_TRACE, false)) {
            Slog.i(TAG, "minfree=" + minFree[0] + "," + minFree[1] + "," + minFree[2]
                    + "," + minFree[3] + "," + minFree[4] + "," + minFree[5]);
        }
        return changed;
    }
}
```

约束：

- **只做整数运算**，避免浮点误差导致六档不单调。
- **任一档非法就整体放弃**，不做部分覆盖，避免出现“第 4 档比第 5 档大”的倒挂。
- **最小值 1024KB**，防止配置成 0 导致 lmkd 立刻杀进程。

### 5.3 ProcessList 补丁：在写 lmkd 之前覆盖

```diff
--- a/frameworks/base/services/core/java/com/android/server/am/ProcessList.java
+++ b/frameworks/base/services/core/java/com/android/server/am/ProcessList.java
@@ updateOomLevels 行 942 之后
         if (minfree_adj != 0) {
             for (int i = 0; i < mOomAdj.length; i++) {
                 mOomMinFree[i] += (int)((float) minfree_adj * mOomMinFree[i]
                         / mOomMinFree[mOomAdj.length - 1]);
                 if (mOomMinFree[i] < 0) {
                     mOomMinFree[i] = 0;
                 }
             }
         }
 
+        // 厂商定制：属性覆盖优先于资源插值，便于同包不同 SKU 调参
+        MinfreeTuner.apply(mOomMinFree);
+
         // The maximum size we will restore a process from cached to background, when under
```

注意位置：必须在 `minfree_adj` 之后、`mCachedRestoreLevel` 之前。因为 `mCachedRestoreLevel` 也依赖 `mOomMinFree`（行 955），覆盖晚了会导致“水位新、恢复阈值旧”。

### 5.4 lmkd 侧：按 SKU 选择策略

```properties
# device/<vendor>/<product>/product.prop
# 默认 PSI，适合大多数车机
ro.lmk.psi_partial_stall_ms=70
ro.lmk.psi_complete_stall_ms=700

# 需要确定性行为的产线测试 SKU 才打开
# ro.lmk.use_minfree_levels=1
```

如果打开 `use_minfree_levels=1`，lmkd 还要满足 cgroup v1 条件（行 3243-3246），否则会拒绝旧策略并回退。这一点必须在 bringup 阶段确认，否则“改了没效果”。

### 5.5 按内存档位生成配置

```xml
<!-- device/<vendor>/<product>/overlay/frameworks/base/core/res/res/values/config.xml -->
<resources>
    <!-- 8GB 车机：最后一档约 500MB，其余按默认比例缩放 -->
    <integer name="config_lowMemoryKillerMinFreeKbytesAbsolute">512000</integer>
    <!-- 正数表示在比例缩放后整体加码，负数表示减码 -->
    <integer name="config_lowMemoryKillerMinFreeKbytesAdjust">0</integer>
</resources>
```

`Absolute` 与 `Adjust` 不能同时乱配：`Absolute` 先把最后一档拉到目标值并按比例缩放，`Adjust` 再按同一比例加减。两者叠加会放大误差。

### 5.6 多屏车机的 reserve 补足

`ProcessList` 只按主屏算 `reserve`（行 959）。三屏车机建议在 init 脚本里补足副屏 buffer，例如 `write /proc/sys/vm/extra_free_kbytes 98304`，98304KB 约 96MB，是“三屏 72MB + 余量”。具体值必须按实际分辨率与像素格式重算，不能照抄。

---

## 六、集成与编译

| 文件 | 类型 | 说明 |
|---|---|---|
| `.../server/am/MinfreeTuner.java` | 新增 | 属性覆盖 |
| `.../server/am/ProcessList.java` | 修改 | 调用覆盖 |
| `device/.../overlay/.../config.xml` | 修改 | 按 SKU 配置 Absolute |
| `device/.../product.prop` | 修改 | lmkd 策略与 PSI 阈值 |

```bash
source build/envsetup.sh
lunch aosp-userdebug
m services -j16
adb root && adb remount
adb push out/target/product/aosp/system/framework/services.jar /system/framework/
adb reboot

# 确认最终水位
adb shell getprop sys.lmk.minfree_levels
adb shell dumpsys activity oom | head -20
```

SELinux：`persist.sys.ams.demo.minfree*` 需要 `system_server` 的 `set_prop`；`ro.lmk.*` 属于 init 属性，只能随镜像固化。

---

## 七、验证方法

### 7.1 确认 lmkd 实际水位

```bash
adb shell getprop sys.lmk.minfree_levels
adb shell getprop ro.lmk.use_minfree_levels
adb shell dumpsys activity oom | grep -E "oom|minfree|adj"
```

预期：`sys.lmk.minfree_levels` 输出 `页数:adj` 对，例如 `18432:0,23040:100,...`；若为空，说明 `LMK_TARGET` 没下发成功或 lmkd 未连接。

### 7.2 确认策略

```bash
adb shell getprop ro.lmk.use_minfree_levels
adb shell getprop ro.lmk.psi_partial_stall_ms
adb shell getprop ro.lmk.psi_complete_stall_ms
adb shell logcat -s lmkd | head -20
```

口径：`use_minfree_levels=0` 时，minfree 只影响 `MemoryInfo`；要验证杀进程行为必须看 PSI 与 thrashing。

### 7.3 压力测试

```bash
# 逐步占内存，观察开始杀进程的水位
adb shell dd if=/dev/zero of=/data/local/tmp/fill bs=1M count=2048
adb shell dumpsys activity lmk
adb shell cat /proc/pressure/memory
adb shell grep -E "pgscan_direct|pgsteal_direct" /proc/vmstat
```

预期：`dumpsys activity lmk` 的 kill 计数随压力上升；`pgscan_direct` 增量应接近 0；`some avg10` 不超过 5%。

### 7.4 误杀与多 SKU 对比

```bash
adb shell dumpsys activity oom | grep -A3 com.example.nav
adb shell dumpsys activity lmk
adb shell getprop sys.lmk.minfree_levels
adb shell dumpsys meminfo | grep -E "Total RAM|Free RAM"
```

口径：导航 `curAdj` 在 200 以下时不应出现在 kill 统计里；若被杀，先查 adj 是否被降到 900，而不是先改 minfree。8GB 设备最后一档应高于 4GB；若相同，说明 `Absolute` 没生效，仍走默认 clamp。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 改 minfree 无效果 | lmkd 走 PSI | `getprop ro.lmk.use_minfree_levels` | 接受 PSI，或切水位线模式 |
| `sys.lmk.minfree_levels` 为空 | lmkd 未连接或未下发 | `logcat -s lmkd` | 检查 `writeLmkd` 与 socket |
| 六档倒挂 | 属性配置错误 | `dumpsys activity oom` | 校验单调递增 |
| 8GB 与 4GB 一样 | scale 被 clamp 到 1 | 看 `sys.lmk.minfree_levels` | 用 `Absolute` 覆盖 |
| 相机黑屏 | 水位过高清空 file cache | `dumpsys meminfo`、`pgscan_direct` | 降最后一档或增加 reserve |
| 桌面频繁重载 | empty 数量上限先触发 | `dumpsys activity processes` | 调 `max_cached_processes` |
| 开机被杀 | 开机阶段水位过早生效 | `logcat` 与 `dumpsys activity lmk` | 延迟生效或加开机白名单 |
| 多屏仍卡 | reserve 只按主屏 | `/proc/sys/vm/extra_free_kbytes` | 补足副屏预留 |

---

## 九、风险与回退

| 风险 | 等级 | 说明 | 缓解 |
|---|---|---|---|
| 误杀关键应用 | 高 | 水位过高导致 cached 被清 | 关键进程先降 adj，再调水位 |
| 卡顿 | 高 | 水位过低导致 direct reclaim | 观察 PSI 与 `pgscan_direct` |
| 策略切换不可预测 | 中 | minfree 与 PSI 行为差异大 | 固定 SKU 才切，灰度验证 |
| 多 SKU 配置漂移 | 中 | 手改值不一致 | 用 overlay 按内存档位生成 |
| 属性残留 | 中 | `persist` 跨 OTA | 回退脚本显式清空 |
| 内核参数冲突 | 中 | init 与 ProcessList 都写 reserve | 只保留一个写入点 |

回退步骤：

```bash
adb shell setprop persist.sys.ams.demo.minfree ""
adb shell setprop persist.sys.ams.demo.minfree_scale 100
adb shell setprop persist.sys.ams.demo.minfree_trace 0
adb reboot
```

`ro.lmk.*` 无法运行时回退，必须回滚镜像。回退后确认 `sys.lmk.minfree_levels` 与基线一致。

---

## 十、延伸问答

### Q1：为什么改了 minfree，杀进程行为没变？

**考点**：策略选择。

**答案**：

- A13 默认 `use_minfree_levels=false`，非 low_ram 设备 `use_new_strategy=true`（`lmkd.cpp` 行 3241-3242），走 PSI。
- PSI 模式按 stall 与 thrashing 计算 `min_score_adj`（行 2595、2870），不读 `LMK_TARGET`。
- 加分项：此时 minfree 仍影响 `MemoryInfo.threshold`（`ProcessList.java` 行 1530），所以应用的低内存回调会变，但杀进程不会变。

### Q2：`config_lowMemoryKillerMinFreeKbytesAbsolute` 到底改的是哪一档？

**考点**：算法。

**答案**：

- 它是最后一档的目标值，其余档按 `默认[i] / 默认[最后]` 等比缩放（`ProcessList.java` 行 935-940）。
- 不是给六档分别赋值；要精确控制每一档，只能用厂商覆盖或改数组。
- 加分项：`Adjust` 是在缩放后按同比例加减（行 942-948），与 `Absolute` 叠加会放大误差。

### Q3：为什么 2GB 和 8GB 设备的默认 minfree 一样？

**考点**：scale clamp。

**答案**：

- `scaleMem = (总内存MB - 350) / 350`，≥700MB 时结果为 1，被 clamp（`ProcessList.java` 行 899、910-911）。
- `scaleDisp` 在 1280x800 以上也为 1，所以 `scale` 恒为 1。
- 结果就是所有现代设备都取 `mOomMinFreeHigh`，与总内存无关。这是必须用 `Absolute` 的根本原因。

### Q4：调 minfree 和调 lmkd 的边界在哪？

**考点**：模块职责。

**答案**：

- minfree 是“水位线输入”，由 `ProcessList` 计算并通过 `LMK_TARGET` 下发（行 976-984）。
- lmkd 是“决策器”，决定用 PSI 还是水位线、什么时候杀、杀哪个 adj 段（`lmkd.cpp` 行 3021、3241）。
- 边界：**minfree 只能改输入，不能改决策逻辑**；要改逻辑必须动 `ro.lmk.*` 或 lmkd 代码。

### Q5：车机多屏应该怎么配 reserve？

**考点**：工程落地。

**答案**：

- `ProcessList` 只按主屏算 `reserve = w*h*4*3/1024`（行 959），三屏车机会低估。
- 需要额外补足副屏 buffer，例如三屏 1080p 约 72MB，再留 20% 余量。
- 验证看 `/proc/pressure/memory` 与 `pgscan_direct`，不能只看 Free RAM。

---

> **与其它文档的衔接**：adj 等级与冻结见 `demos/05_process_keepalive`；OOM 评分与 `OomAdjuster` 细节见 `ams/07`；多用户下 cached 数量翻倍的影响见 `demos/04_multiuser`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [AMS 版本演进](../../15_version_diff/AMS版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [AMS 调试手册](../../16_debugging/AMS调试手册.md)。
