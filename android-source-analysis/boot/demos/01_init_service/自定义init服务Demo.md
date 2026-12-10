# 自定义 init 服务 Demo（vendor daemon 随开机启动）

> 导航：[总目录](../../../README.md) · [Boot](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；行号由基线源码实测取得。
> 对应专题：`boot/02_init/init与init.rc.md`
> 一句话摘要：新增一个开机常驻服务，不是「写个可执行文件丢进 /vendor/bin」就完了；它需要 **init.rc 的 service 定义 + 正确的 class/trigger + SELinux 域 + 编译安装规则**，缺一项就会表现为「进程没起来」「起来就死」「权限被拒」。

## 1. 场景与需求

产品需要在开机时拉起一个 C 平台定制 daemon，例如：

- 车机 DVR 的摄像头守护进程；
- 车身信号转发服务；
- 自定义传感器/执行器管理服务。

需求：

1. 开机后自动启动，不依赖 App；
2. 进程异常退出后能被 init 重新拉起（或明确 oneshot）；
3. 只允许访问特定设备节点与属性；
4. 可单独关闭/回退，不影响系统启动；
5. 能通过 `getprop init.svc.*` 与 `ps -Z` 观察状态。

失败后果：服务没起来会导致 DVR/车身功能整体不可用；SELinux 配错会导致「进程存在但打不开设备」，比直接崩溃更难查。

## 2. AOSP 原生实现全景

### 2.1 init 的两个阶段

```mermaid
graph TD
    K["kernel 启动 /init"] --> F["FirstStageMain 行218"]
    F --> M["mount / 与 /system 等"]
    M --> S["SecondStageMain 行932"]
    S --> P["StartPropertyService 行1059"]
    S --> L["LoadBootScripts 行322"]
    L --> A["解析 init.rc 与 /vendor/etc/init"]
    A --> C["class_start core 行1176"]
    C --> Z["start zygote 行1037"]
```

- `system/core/init/first_stage_init.cpp:218`：挂载分区、准备 `/dev`、`/proc`；
- `system/core/init/init.cpp:932`：第二阶段主循环；
- `init.cpp:322`：`LoadBootScripts` 解析 `init.rc` 与各分区 `*.rc`；
- `init.cpp:1059`：启动 property service；
- `system/core/rootdir/init.rc:1176`：`class_start core`；
- `init.rc:1037`：`start zygote`。

### 2.2 service 的生命周期

```mermaid
stateDiagram-v2
    [*] --> DISABLED: 解析 service 且 disabled
    DISABLED --> STARTING: start 或 class_start
    STARTING --> RUNNING: fork/exec 成功
    RUNNING --> STOPPING: stop 或进程退出
    STOPPING --> RESTARTING: restart 且非 oneshot
    RESTARTING --> STARTING: 重新拉起
    STOPPING --> [*]: oneshot 或 disabled
```

- `system/core/init/service.cpp:553`：`Service::Start` 做前置检查、fork、exec；
- `service.cpp:738`：`StartIfNotDisabled` 处理 `disabled` 标志；
- `service.cpp:261`：`Service::Reap` 处理子进程退出与重启策略。

### 2.3 一个 service 定义包含什么

```text
service vendor.demo /vendor/bin/vendor.demo
    class late_start
    user system
    group system
    oneshot
    disabled
    seclabel u:r:vendor_demo:s0
```

| 字段 | 作用 | 常见坑 |
|---|---|---|
| `class` | 决定何时被 `class_start` 拉起 | 放 `core` 会拖慢关键路径；放 `late_start` 要等 |
| `user/group` | 降权运行 | 用 root 跑业务会被安全评审拒绝 |
| `oneshot` | 退出后不自动重启 | 常驻服务不能加 |
| `disabled` | 不随 class 自动启动 | 必须配 trigger 或手动 start |
| `seclabel` | SELinux 域 | 不写会用默认域，通常打不开设备 |

### 2.4 常用 class 与 trigger 速查

| 写法 | 触发时刻 | 适用 |
|---|---|---|
| `class core` | `class_start core`（`init.rc:1176`） | 关键基础服务 |
| `class main` | `class_start main` | 常规 native 服务 |
| `class late_start` | 开机后段 | 大多数 vendor daemon |
| `on boot` | `init.rc:1063` 的 boot 触发 | 早期初始化动作 |
| `on property:sys.boot_completed=1` | 系统启动完成 | 非关键业务 |
| `on property:init.svc.xxx=running` | 某服务就绪 | 有明确前驱依赖 |

> `class_start` 的顺序不等于服务依赖顺序；init 没有通用 DAG 调度，跨服务依赖要用属性或代码重试。

## 3. 原生能力边界

| 需求 | 原生支持 | 说明 |
|---|---|---|
| 开机自动启动 | ✅ | `class_start` 或 `on property` 触发 |
| 崩溃自动重启 | ✅ | 默认 restart；`oneshot` 除外 |
| 依赖其他服务 | ⚠️ 部分 | 用 `on property`/`wait_for_prop`，不要假设顺序 |
| 动态加载新 rc | ❌ | 必须重新解析/重启，不能热插 rc |
| 访问设备节点 | ⚠️ | 需要 SELinux `allow` 与 DAC 权限 |
| 以 App 身份运行 | ❌ | init service 不是 App，不能用 App 权限模型 |

## 4. 方案选型

| 方案 | 启动时机 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. `class core` | 最早 | 起得快 | 拖慢关键路径，失败影响大 | 强依赖基础服务 |
| B. `class late_start` | 较晚 | 不拖关键路径 | 可能晚于业务 | 大多数 vendor daemon |
| C. `on property:sys.boot_completed=1` | 开机完成 | 不抢启动 | 依赖属性时序 | 非关键业务 |
| D. App/前台服务 | 用户解锁后 | 权限模型简单 | 不能先于 App | 纯应用逻辑 |

**选型结论**：本 Demo 用 **B + `disabled` + property trigger**，既不影响关键路径，又能明确控制启动时刻；需要更晚时改成 `sys.boot_completed=1`。

## 5. 完整实现

### 5.1 目录结构

```text
vendor/acme/demo/
├── Android.bp
├── vendor.demo.rc
├── sepolicy/
│   ├── vendor_demo.te
│   └── file_contexts
└── src/vendor_demo.cpp
```

### 5.2 daemon 代码

```cpp
// vendor/acme/demo/src/vendor_demo.cpp
#include <log/log.h>
#include <unistd.h>

int main() {
    ALOGI("vendor.demo started, pid=%d", getpid());
    // 业务主循环：这里只做示例，真实项目应处理 SIGTERM/属性变化
    while (true) {
        // do work
        sleep(1);
    }
    return 0;
}
```

### 5.3 init.rc

```text
# vendor/acme/demo/vendor.demo.rc
service vendor.demo /vendor/bin/vendor.demo
    class late_start
    user system
    group system
    disabled
    seclabel u:r:vendor_demo:s0

# 开机完成后再拉起，避免抢关键路径
on property:sys.boot_completed=1
    start vendor.demo

# 需要停止/重启时：
#   setprop ctl.stop vendor.demo
#   setprop ctl.restart vendor.demo
```

### 5.4 SELinux

```te
# vendor/acme/demo/sepolicy/vendor_demo.te
type vendor_demo, domain;
type vendor_demo_exec, exec_type, vendor_file_type, file_type;

init_daemon_domain(vendor_demo)

# 如需访问设备节点，按实际路径最小化授权：
# allow vendor_demo vendor_device:chr_file { open read write ioctl };
```

```text
# vendor/acme/demo/sepolicy/file_contexts
/vendor/bin/vendor\.demo    u:object_r:vendor_demo_exec:s0
```

### 5.5 编译与安装

```bp
// vendor/acme/demo/Android.bp
cc_binary {
    name: "vendor.demo",
    srcs: ["src/vendor_demo.cpp"],
    vendor: true,
    shared_libs: ["liblog"],
    init_rc: ["vendor.demo.rc"],
}

sepolicy {
    name: "vendor_demo_sepolicy",
    srcs: ["sepolicy/vendor_demo.te"],
    sub_dir: "vendor",
}
```

```make
# device/<vendor>/<product>/device.mk
PRODUCT_PACKAGES += vendor.demo
BOARD_VENDOR_SEPOLICY_DIRS += vendor/acme/demo/sepolicy
```

### 5.6 关闭/回退开关

在 rc 里用属性控制是否启动：

```text
on property:sys.boot_completed=1
    start vendor.demo
```

回退方式：

```bash
adb shell setprop ctl.stop vendor.demo
adb shell setprop persist.vendor.demo.enabled false
```

> 若要在代码里判断属性，可在 daemon 启动后读取 `persist.vendor.demo.enabled`，为 `false` 时主动退出；这样不用改 rc 就能关闭业务。

### 5.7 更完整的 daemon 骨架（信号 + 属性 + 退出）

```cpp
// vendor/acme/demo/src/vendor_demo.cpp
#include <fcntl.h>
#include <log/log.h>
#include <signal.h>
#include <sys/stat.h>
#include <unistd.h>
#include <atomic>
#include <chrono>
#include <thread>

static std::atomic<bool> g_running{true};

static void onSignal(int) { g_running = false; }

int main() {
    signal(SIGTERM, onSignal);
    signal(SIGINT, onSignal);
    ALOGI("vendor.demo started, pid=%d", getpid());

    while (g_running) {
        // 真实项目在这里做业务；sleep 只为演示可退出
        std::this_thread::sleep_for(std::chrono::seconds(1));
    }
    ALOGI("vendor.demo exiting");
    return 0;
}
```

**为什么一定要处理 SIGTERM**：`setprop ctl.stop vendor.demo` 与关机时 init 会发 SIGTERM；不处理会等到 SIGKILL，导致文件/设备没释放，表现为「关机慢」或「下次启动设备被占用」。

### 5.8 属性控制启动/停止

```bash
# 关闭业务（daemon 自己读属性退出，rc 不用改）
adb shell setprop persist.vendor.demo.enabled false
adb shell setprop ctl.restart vendor.demo

# 重新打开
adb shell setprop persist.vendor.demo.enabled true
adb shell setprop ctl.start vendor.demo
```

> 注意：`ctl.start/stop/restart` 是 init 的 property 触发器，不是普通属性；不要写进持久化配置。

## 6. 集成编译

```bash
source build/envsetup.sh
lunch <product>
mmm vendor/acme/demo -j$(nproc)
# 整包
make -j$(nproc)
```

部署：

```bash
adb root && adb remount
adb push out/target/product/<product>/vendor/bin/vendor.demo /vendor/bin/
adb push out/target/product/<product>/vendor/etc/init/vendor.demo.rc /vendor/etc/init/
adb reboot
```

## 7. 验证方法

```bash
# 1. init 是否识别并启动
adb shell getprop init.svc.vendor.demo
# 期望 running；如果是 stopped，看 dmesg/logcat

# 2. 进程与 SELinux 域
adb shell ps -A -Z | grep vendor.demo
# 期望 u:r:vendor_demo:s0

# 3. 服务日志
adb logcat -s vendor.demo init

# 4. 手动控制
adb shell setprop ctl.stop vendor.demo
adb shell getprop init.svc.vendor.demo
adb shell setprop ctl.start vendor.demo

# 5. 检查 avc denied
adb shell dmesg | grep avc
adb logcat -b all | grep avc
```

**预期**：`init.svc.vendor.demo=running`，`ps -Z` 显示正确域，日志有启动行；`setprop ctl.stop` 后状态变 `stopped`。

### 7.1 用 boot_progress 观察它是否拖慢开机

```bash
adb logcat -b events -d | grep -E "boot_progress|init.svc"
```

如果服务的启动日志出现在 `boot_progress_enable_screen` 之前，说明它落在关键路径上；把它改成 `late_start` 或 `on property:sys.boot_completed=1` 后再对比同一段耗时。**不要只看 `sys.boot_completed`，它不代表 Launcher 已可交互。**

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| `init.svc.vendor.demo=stopped` | rc 未解析/路径错 | `dmesg | grep vendor.demo` | 检查 `/vendor/etc/init/*.rc` 与可执行文件路径 |
| 进程起来就死 | 缺 so/权限/SEGV | `logcat`、`dmesg` | 补依赖库、检查 SELinux |
| `avc: denied` | 域/规则缺失 | `dmesg | grep avc` | 按最小权限补 `allow` |
| `Permission denied` 打开设备 | DAC 或 SELinux | `ls -lZ` | 改 `user/group` 或补规则 |
| 一直不启动 | `disabled` 且无 trigger | `getprop init.svc.*` | 加 `on property` 或 `class_start` |
| 重启风暴 | 服务立即退出且非 oneshot | `dmesg` 重启计数 | 修根因或改 `oneshot` |
| 开机变慢 | 放 `class core` | `boot_progress` | 改 `late_start`/property 触发 |
| 改 rc 不生效 | 没重新解析/没重启 | `getprop` | `adb reboot` 或 `ctl.restart`（仅对已解析服务） |

## 9. 风险回退

- **功能开关**：`persist.vendor.demo.enabled`，daemon 启动后读取，`false` 直接退出。
- **rc 回退**：删除 `vendor.demo.rc` 或注释 `start vendor.demo`，重启后不再启动。
- **SELinux 回退**：删除新增 `.te` 与 `file_contexts`，恢复原策略；不要长期用 `permissive`。
- **紧急处置**：`setprop ctl.stop vendor.demo` 先止血，再改包。

## 10. 延伸问答

### Q1. 为什么不用 App 做开机守护？
A：App 要等用户解锁/Launcher，不能先于系统；且 App 权限模型拿不到很多设备节点。init service 才能最早运行。

### Q2. `class core` 和 `late_start` 差在哪？
A：`core` 在 `class_start core`（`init.rc:1176`）时启动，属于关键路径；`late_start` 更晚，适合非关键业务。

### Q3. `oneshot` 和默认 restart 怎么选？
A：常驻服务不要 `oneshot`；一次性初始化任务用 `oneshot`，避免退出后反复拉起。

### Q4. 为什么加了 `seclabel` 还是 avc denied？
A：`seclabel` 只指定域；还需要 `init_daemon_domain` 与具体 `allow` 规则，且文件要有正确 `file_contexts`。

### Q5. 服务依赖另一个服务，怎么保证顺序？
A：不要假设 `class_start` 顺序；用 `on property` 等对方就绪属性，或在代码里重试。init 没有通用依赖图。

### Q6. 怎么让服务在开机完成后启动？
A：`on property:sys.boot_completed=1` + `start vendor.demo`；注意该属性只表示系统启动完成，不代表 Launcher 已可交互。

### Q7. 改了 rc 一定要重启吗？
A：新增/修改 service 定义通常要重启 init 解析；已解析的服务可用 `setprop ctl.restart`，但不要依赖热更新。

### Q8. 怎么确认是 SELinux 还是 DAC 问题？
A：先看 `dmesg | grep avc`；有 avc 是 SELinux；没有 avc 但 `Permission denied`，看 `ls -lZ` 的 owner/mode。

### Q9. 服务日志去哪看？
A：`logcat -s vendor.demo` 看 stdout/stderr（需 `logwrapper` 或直接 `ALOGI`）；`dmesg` 看 init fork/exec 失败。

### Q10. 这个 Demo 能直接量产吗？
A：不能直接量产。需要补：真实业务、信号处理、看门狗、属性变更监听、SELinux 最小权限、长时间稳定性与异常恢复测试。

---

## 附：本文引用行号汇总

| 锚点 | 文件 | 行号 |
|---|---|---|
| `FirstStageMain` | `system/core/init/first_stage_init.cpp` | 218 |
| `SecondStageMain` | `system/core/init/init.cpp` | 932 |
| `LoadBootScripts` | `system/core/init/init.cpp` | 322 |
| `StartPropertyService` | `system/core/init/init.cpp` | 1059 |
| `start zygote` | `system/core/rootdir/init.rc` | 1037 |
| `class_start core` | `system/core/rootdir/init.rc` | 1176 |
| `Service::Start` | `system/core/init/service.cpp` | 553 |
| `Service::StartIfNotDisabled` | `system/core/init/service.cpp` | 738 |
| `Service::Reap` | `system/core/init/service.cpp` | 261 |

> 行号只对本基线负责；不同 Android 版本/厂商分支会有偏移，落地前用 `grep -n` 复核。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
