# 自定义 SystemService Demo（挂进 SystemServer 启动阶段）

> 导航：[总目录](../../../README.md) · [Boot](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；行号由基线源码实测取得。
> 对应专题：`boot/05_systemserver/SystemServer启动流程.md`
> 一句话摘要：SystemService 不是「写个 Binder 服务就行」，它必须挂进 **SystemServer 的启动阶段**，在 `onStart` 发布 Binder/LocalService，在 `onBootPhase` 等依赖就绪，在 `onUserStarting` 处理用户态；放错阶段就会拿到 null 依赖或拖慢开机。

## 1. 场景与需求

产品需要一个只有系统进程能访问的服务，例如：

- 车机配置中心：读取车型/配置，供其他系统服务查询；
- 设备状态聚合：汇总 DVR/摄像头/传感器状态；
- 厂商策略服务：给 SystemUI/Launcher 提供开关。

需求：

1. 随 system_server 启动，早于 App；
2. 对其他系统服务提供 Binder 与本地（同进程）两种访问方式；
3. 等 PKMS/AMS/UserManager 就绪后再做重活；
4. 可单独关闭，不影响 system_server 启动；
5. 能通过 `service list`/`dumpsys` 观察。

## 2. AOSP 原生实现全景

### 2.1 SystemServer 的三段启动

```mermaid
graph TD
    M["SystemServer.main 行664"] --> R["run 行777"]
    R --> C["createSystemContext 行1077"]
    C --> B["startBootstrapServices 行1092"]
    B --> CO["startCoreServices 行1387"]
    CO --> O["startOtherServices 行1455"]
    O --> P["startBootPhase 各阶段"]
    P --> H["启动 Home / SystemUI"]
```

- `SystemServer.java:664`：`main`；
- `SystemServer.java:777`：`run`，真正启动服务；
- `SystemServer.java:1092/1387/1455`：bootstrap/core/other 三段；
- `SystemServiceManager.java:207/243`：`startService` 反射构造并调用 `onStart`；
- `SystemServiceManager.java:279`：`startBootPhase` 广播阶段。

### 2.2 SystemService 的生命周期

```mermaid
stateDiagram-v2
    [*] --> CONSTRUCTED: SystemServiceManager 反射构造
    CONSTRUCTED --> STARTED: onStart
    STARTED --> PHASE_100: PHASE_WAIT_FOR_DEFAULT_DISPLAY
    PHASE_100 --> PHASE_480: PHASE_LOCK_SETTINGS_READY
    PHASE_480 --> PHASE_500: PHASE_SYSTEM_SERVICES_READY
    PHASE_500 --> PHASE_550: PHASE_ACTIVITY_MANAGER_READY
    PHASE_550 --> PHASE_600: PHASE_THIRD_PARTY_APPS_CAN_START
    PHASE_600 --> PHASE_1000: PHASE_BOOT_COMPLETED
```

阶段常量在 `SystemService.java`：

| 阶段 | 行号 | 含义 |
|---|---|---|
| `PHASE_WAIT_FOR_DEFAULT_DISPLAY` | 77 | 默认显示就绪 |
| `PHASE_LOCK_SETTINGS_READY` | 90 | 锁屏设置可读 |
| `PHASE_SYSTEM_SERVICES_READY` | 96 | 核心系统服务就绪 |
| `PHASE_ACTIVITY_MANAGER_READY` | 106 | AMS 就绪 |
| `PHASE_THIRD_PARTY_APPS_CAN_START` | 112 | 第三方 App 可启动 |
| `PHASE_BOOT_COMPLETED` | 121 | 开机完成 |

`SystemService` 的回调：`onStart` 行 357、`onBootPhase` 行 365、`onUserStarting` 行 410。

### 2.3 三段启动的职责边界

| 阶段 | 入口 | 典型服务 | 本 Demo 能否放 |
|---|---|---|---|
| bootstrap | `startBootstrapServices` 行 1092 | Installer、ATMS、PowerManager、DisplayManager | ❌ 依赖太重，别放 |
| core | `startCoreServices` 行 1387 | Battery、UsageStats、WebViewUpdate | ⚠️ 仅无依赖的轻服务 |
| other | `startOtherServices` 行 1455 | WMS、IMS、Network、厂商服务 | ✅ 本 Demo 放这里 |

**判断规则**：如果服务依赖 PKMS/AMS/UserManager，必须放 `startOtherServices` 或更晚的 boot phase；放在 bootstrap 会在依赖还没建好时拿到 null。

## 3. 原生能力边界

| 需求 | 原生支持 | 说明 |
|---|---|---|
| 随 system_server 启动 | ✅ | 在 SystemServer 注册 |
| Binder 对外 | ✅ | `publishBinderService` 行 523 |
| 同进程 LocalService | ✅ | `publishLocalService` 行 570 |
| 等依赖就绪 | ✅ | `onBootPhase` 阶段回调 |
| 用户态初始化 | ✅ | `onUserStarting` 行 410 |
| 任意阶段插队 | ❌ | 阶段顺序由 SystemServer 固定 |
| 在 `onStart` 做重活 | ⚠️ | 会阻塞主线程，拖慢开机 |

**关键边界**：`onStart` 运行在 system_server 主线程；任何 IO/扫描/大循环都必须移到 `onBootPhase` 之后或后台线程，否则直接拉长 `boot_progress_system_run`。

**安全边界**：SystemService 默认只有 system 进程能拿到 Binder；如果允许 App 调用，必须在 AIDL 方法里做 UID/权限校验，并补 SELinux `service_manager find` 与 `binder call` 规则。不要把「系统服务」当成「默认安全」。

## 4. 方案选型

| 方案 | 访问方式 | 生命周期 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|---|
| A. SystemService + Binder | 跨进程 | SystemServer 管 | 标准、可 dump、可阶段化 | 要改 SystemServer | 系统级服务（本 Demo） |
| B. LocalServices | 同进程 | 调用方自己管 | 简单、无 Binder 开销 | 不能跨进程 | 仅 system_server 内部 |
| C. 普通 Binder Service | 跨进程 | 自己 fork/线程 | 不改 SystemServer | 无启动阶段、无 dump 规范 | 独立 daemon |
| D. init service | 跨进程 | init 管 | 最早、可 native | 无 Java 生态 | native daemon |

**选型结论**：需要 Java 生态 + 跨进程 + 启动阶段，选 A；只在 system_server 内部用，选 B 作为补充。

## 5. 完整实现

### 5.1 目录结构

```text
frameworks/base/services/core/java/com/android/server/vendordemo/
├── VendorDemoService.java
├── VendorDemoInternal.java
└── IVendorDemo.aidl
```

### 5.2 AIDL

```aidl
// frameworks/base/services/core/java/com/android/server/vendordemo/IVendorDemo.aidl
package com.android.server.vendordemo;

interface IVendorDemo {
    String getVersion();
    void setEnabled(boolean enabled);
}
```

### 5.3 SystemService 实现

```java
// frameworks/base/services/core/java/com/android/server/vendordemo/VendorDemoService.java
package com.android.server.vendordemo;

import android.content.Context;
import android.os.Binder;
import android.os.IBinder;
import android.os.SystemProperties;
import android.util.Slog;
import com.android.server.LocalServices;
import com.android.server.SystemService;

public final class VendorDemoService extends SystemService {
    private static final String TAG = "VendorDemoService";
    private static final String PROP_ENABLE = "persist.sys.boot.demo.service";

    private final VendorDemoInternal mInternal = new VendorDemoInternal();
    private final IVendorDemo.Stub mBinder = new IVendorDemo.Stub() {
        @Override public String getVersion() { return "1.0"; }
        @Override public void setEnabled(boolean enabled) {
            mInternal.setEnabled(enabled);
            Slog.i(TAG, "setEnabled=" + enabled);
        }
    };

    public VendorDemoService(Context context) {
        super(context);
    }

    @Override
    public void onStart() {
        if (!SystemProperties.getBoolean(PROP_ENABLE, true)) {
            Slog.i(TAG, "disabled by property");
            return;
        }
        // 只做轻量发布；重活放到 onBootPhase
        publishBinderService("vendor_demo", mBinder);   // 行 523
        publishLocalService(VendorDemoInternal.class, mInternal); // 行 570
        Slog.i(TAG, "published vendor_demo");
    }

    @Override
    public void onBootPhase(int phase) {
        if (phase == SystemService.PHASE_SYSTEM_SERVICES_READY) { // 行 96
            // 此时 PKMS/AMS/UserManager 基本就绪，可做依赖型初始化
            mInternal.onSystemServicesReady();
            Slog.i(TAG, "phase SYSTEM_SERVICES_READY");
        } else if (phase == SystemService.PHASE_BOOT_COMPLETED) {  // 行 121
            mInternal.onBootCompleted();
            Slog.i(TAG, "phase BOOT_COMPLETED");
        }
    }

    @Override
    public void onUserStarting(TargetUser user) {                 // 行 410
        Slog.i(TAG, "user starting: " + user.getUserHandle());
    }
}
```

```java
// frameworks/base/services/core/java/com/android/server/vendordemo/VendorDemoInternal.java
package com.android.server.vendordemo;

public final class VendorDemoInternal {
    private volatile boolean mEnabled = true;

    public void setEnabled(boolean enabled) { mEnabled = enabled; }
    public boolean isEnabled() { return mEnabled; }
    public void onSystemServicesReady() { /* 依赖型初始化 */ }
    public void onBootCompleted() { /* 开机完成后的补偿 */ }
}
```

### 5.4 注册到 SystemServer

```java
// frameworks/base/services/java/com/android/server/SystemServer.java 行 1455 startOtherServices 内
mSystemServiceManager.startService(VendorDemoService.class); // 行 207/243 的反射入口
```

如果不想改 SystemServer.java，也可以在已有厂商注入点（`sMtkSystemServerIns` 之类）注册；但**不要**在 `startBootstrapServices` 里注册依赖 PKMS 的服务，否则会拿到 null。

### 5.5 属性开关与回退

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.boot.demo.service` | 1 | 服务总开关；`0` 时 `onStart` 直接返回 |
| `persist.sys.boot.demo.trace` | 0 | 打阶段日志 |

回退：

```bash
adb shell setprop persist.sys.boot.demo.service 0
adb shell stop && adb shell start   # 仅台架；量产用重启
```

### 5.6 dump 与权限校验骨架

```java
// VendorDemoService.java 内，替换匿名 Stub
private final IVendorDemo.Stub mBinder = new IVendorDemo.Stub() {
    @Override public String getVersion() { return "1.0"; }

    @Override public void setEnabled(boolean enabled) {
        // 只允许 system/root 调用；真实项目按 UID/权限细化
        mContext.enforceCallingOrSelfPermission(
                android.Manifest.permission.WRITE_SECURE_SETTINGS, "vendor_demo");
        mInternal.setEnabled(enabled);
    }

    @Override public void dump(java.io.FileDescriptor fd,
            java.io.PrintWriter pw, String[] args) {
        pw.println("VendorDemoService:");
        pw.println("  enabled=" + mInternal.isEnabled());
    }
};
```

**为什么 dump 重要**：现场排障第一反应是 `dumpsys vendor_demo`；没有 dump 就只能猜。`publishBinderService` 会把 Binder 注册进 ServiceManager，`dumpsys` 才能找到它。

### 5.7 台架快速验证（不刷整包）

```bash
adb root
adb shell stop
adb shell start
sleep 5
adb shell service list | grep vendor_demo
adb shell dumpsys vendor_demo
adb logcat -d -s VendorDemoService | tail -20
```

> `stop/start` 会重启 framework，仅台架可用；量产验证必须走整机重启，避免掩盖 init/Zygote 阶段的问题。

## 6. 集成编译

```bash
# services.jar 会包含 core/java 下的类；若项目显式列 srcs，需要加目录
mmm frameworks/base/services -j$(nproc)
make -j$(nproc)
```

AIDL 若单独模块，按项目规则加入 `aidl_interface` 或 `srcs`；本 Demo 放在 services 内部，随 services.jar 编译。

## 7. 验证方法

```bash
# 1. 服务是否注册
adb shell service list | grep vendor_demo
adb shell dumpsys vendor_demo

# 2. 阶段日志
adb logcat -s VendorDemoService SystemServer

# 3. 属性开关
adb shell setprop persist.sys.boot.demo.service 0
adb shell stop && adb shell start
adb shell service list | grep vendor_demo   # 期望为空

# 4. 开机阶段
adb logcat -b events -d | grep boot_progress
```

**预期**：`service list` 有 `vendor_demo`；日志按 `onStart → SYSTEM_SERVICES_READY → BOOT_COMPLETED` 顺序出现；关闭属性后服务不发布。

### 7.1 用 SystemServer 计时看它是否拖慢启动

```bash
adb logcat -s SystemServer | grep -i "vendor\|StartServices"
adb shell dumpsys SurfaceFlinger --latency 2>/dev/null | head
adb logcat -b events -d | grep -E "boot_progress_system_run|boot_progress_ams_ready"
```

`SystemServer.java:778` 的 `TimingsTraceAndSlog` 会把 `startBootstrapServices`/`startCoreServices`/`startOtherServices` 分段写进 trace；如果 `startOtherServices` 明显变长，优先检查本服务 `onStart` 是否做了重活。

### 7.2 关键日志关键字

| 关键字 | 来源 | 含义 |
|---|---|---|
| `VendorDemoService` | 本服务 | 服务自身阶段日志 |
| `StartServices` | `SystemServer` | 三段服务启动总段 |
| `boot_progress_system_run` | EventLog | system_server 起跑 |
| `boot_progress_ams_ready` | EventLog | AMS 就绪 |
| `boot_progress_enable_screen` | EventLog | 亮屏 |
| `boot_progress_pms_ready` | EventLog | PKMS 就绪 |
| `Watchdog` | `Watchdog` | system_server 卡死 |
| `DeadObjectException` | Binder 客户端 | system_server 重启或服务死亡 |

> 排障顺序：先看 `boot_progress_*` 定位阶段，再看 `SystemServer` 分段，最后才看本服务日志；不要一上来就怀疑业务代码。
>
> 如果 `boot_progress_pms_ready` 明显变晚，优先查 PKMS 扫描；如果 `ams_ready` 变晚，优先查 AMS/Home 启动。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| `service list` 没有 | `onStart` 提前 return/未注册 | logcat `VendorDemoService` | 检查属性与 SystemServer 注册行 |
| system_server 启动变慢 | `onStart` 做重活 | `boot_progress_system_run` | 移到 `onBootPhase`/后台线程 |
| `NullPointerException` | 依赖服务未就绪 | 堆栈 | 延后到正确 phase |
| `onBootPhase` 没回调 | 服务未注册成功/阶段已过 | logcat | 确认注册在 phase 之前 |
| Binder 调用 `DeadObject` | system_server 崩溃/重启 | `logcat` | 查 Watchdog/崩溃根因 |
| 用户态回调重复 | 多用户/重启 | `onUserStarting` 日志 | 按 `UserHandle` 去重 |
| `dumpsys` 无输出 | 未实现 dump | `service list` | 给 Binder 实现 `dump` |

## 9. 风险回退

- **属性开关**：`persist.sys.boot.demo.service=0`，`onStart` 不发布。
- **代码回退**：删除 SystemServer 注册行；或把 `startService` 包在属性判断里。
- **阶段回退**：把重活从 `onStart` 移到 `PHASE_BOOT_COMPLETED`，先恢复开机速度。
- **紧急处置**：`adb shell stop`/`start` 只用于台架；量产不要依赖。

## 10. 延伸问答

### Q1. SystemService 与普通 Binder Service 的区别？
A：SystemService 由 `SystemServiceManager` 反射构造并管生命周期，能收到 boot phase/用户回调；普通 Binder Service 要自己 fork/线程/注册。

### Q2. `onStart` 里能做什么？
A：只做轻量发布（`publishBinderService`/`publishLocalService`）与字段初始化；IO、扫描、依赖型初始化放到 `onBootPhase`。

### Q3. 为什么 `onStart` 拿到 PKMS 会 null？
A：SystemServer 按 bootstrap/core/other 顺序启动；在 PKMS 之前注册的服务不能假设它已存在。

### Q4. `publishBinderService` 和 `publishLocalService` 怎么选？
A：跨进程用 Binder；只在 system_server 内部用 LocalService，省 Binder 开销。

### Q5. `PHASE_SYSTEM_SERVICES_READY` 和 `PHASE_BOOT_COMPLETED` 差在哪？
A：前者核心服务就绪，后者开机完成（广播/Launcher 阶段）；依赖用户态的逻辑放后者。

### Q6. `onUserStarting` 和 `onBootPhase` 谁先？
A：`onBootPhase` 是系统阶段；`onUserStarting` 在用户启动时回调，可能多次（多用户），要按 UserHandle 去重。

### Q7. 服务注册后怎么让 App 调用？
A：通过 `ServiceManager.getService("vendor_demo")` + AIDL；需要 SELinux `allow appdomain vendor_demo:service_manager find` 等策略。

### Q8. 为什么 `dumpsys vendor_demo` 没内容？
A：Binder 没实现 `dump`；在 `IVendorDemo.Stub` 里覆写 `dump(FileDescriptor, PrintWriter, String[])`。

### Q9. 服务拖慢开机怎么定位？
A：看 `boot_progress_system_run` 与 `SystemServer` 的 `TimingsTraceAndSlog` 分段；把重活移出 `onStart`。

### Q10. 这个 Demo 能直接量产吗？
A：不能。需补：AIDL 权限校验、SELinux 策略、dump 实现、异常恢复、属性权限、长时间稳定性测试。

---

## 附：本文引用行号汇总

| 锚点 | 文件 | 行号 |
|---|---|---|
| `SystemServer.main` | `frameworks/base/services/java/com/android/server/SystemServer.java` | 664 |
| `SystemServer.run` | 同上 | 777 |
| `startBootstrapServices` | 同上 | 1092 |
| `startCoreServices` | 同上 | 1387 |
| `startOtherServices` | 同上 | 1455 |
| `SystemServiceManager.startService` | `.../server/SystemServiceManager.java` | 207 / 243 |
| `startBootPhase` | 同上 | 279 |
| `SystemService.onStart` | `.../server/SystemService.java` | 357 |
| `SystemService.onBootPhase` | 同上 | 365 |
| `SystemService.onUserStarting` | 同上 | 410 |
| `publishBinderService` | 同上 | 523 |
| `publishLocalService` | 同上 | 570 |
| `PHASE_SYSTEM_SERVICES_READY` | 同上 | 96 |
| `PHASE_BOOT_COMPLETED` | 同上 | 121 |

> 行号只对本基线负责；不同 Android 版本/厂商分支会有偏移，落地前用 `grep -n` 复核。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
