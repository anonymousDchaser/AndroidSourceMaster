# Boot 体系源码锚点清单（内部使用，不生成 HTML）

> 文件名以下划线开头，`build_html.py` 跳过。所有行号为 Android 13 / TP1A 基线实测；写作时新锚点必须自己再 `grep -n` 核实。

## 0. 口径

- 源码基线：Android 13（TP1A），MTK 定制分支；路径相对 AOSP 根目录。
- 禁止内网服务器名/目录名；平台定制统一「C 平台定制」；邮箱 `lzxDchaser@126.com`。
- 专题 8 章、Demo 10 章、陪读 3-6 Stage；Mermaid 标签禁 `()[]{}<>;#` 与引号；LF。
- **boot 不是单个进程**：bootloader → kernel → init → servicemanager → zygote → system_server → Launcher 是一条跨进程链，排障必须按阶段定位。

## 1. init

| 锚点 | 文件 | 行号 |
|---|---|---|
| `main` | `system/core/init/init.cpp` | 入口在 `main.cpp`/`init.cpp`，写作时按基线确认 |
| `FirstStageMain` | `system/core/init/first_stage_init.cpp` | 218 |
| `SecondStageMain` | `system/core/init/init.cpp` | 932 |
| `LoadBootScripts` | 同上 | 322 |
| `StartPropertyService` | 同上 | 1059 |
| `Service::Start` | `system/core/init/service.cpp` | 553 |
| `Service::StartIfNotDisabled` | 同上 | 738 |
| `Service::Reap` | 同上 | 261 |
| `init.rc` 启动 zygote | `system/core/rootdir/init.rc` | 1037 / 1038 |
| `on boot` | 同上 | 1063 |
| `class_start core/main` | 同上 | 1174 / 1176 |
| `class_start early_hal` | 同上 | 634 |

## 2. ServiceManager

| 锚点 | 文件 | 行号 |
|---|---|---|
| `main` | `frameworks/native/cmds/servicemanager/main.cpp` | 113 |
| `ProcessState::initWithDriver` | 同上 | 124 |
| `addService("manager")` | 同上 | 129 |
| `becomeContextManager` | 同上 | 134 |
| `looper->pollAll` | 同上 | 141-142 |
| `ServiceManager::getService` | `.../servicemanager/ServiceManager.cpp` | 232 |
| `ServiceManager::addService` | 同上 | 295 |
| `ServiceManager::listServices` | 同上 | 349 |

## 3. Zygote

| 锚点 | 文件 | 行号 |
|---|---|---|
| `app_main` `main` | `frameworks/base/cmds/app_process/app_main.cpp` | 173 |
| `setClassNameAndArgs` | 同上 | 43 |
| `ZygoteInit.main` | `frameworks/base/core/java/com/android/internal/os/ZygoteInit.java` | 883 |
| `preload` | 同上 | 164 |
| `new ZygoteServer` | 同上 | 981 |
| `runSelectLoop` | 同上 | 1002 |
| `ZygoteServer` 类 | `.../ZygoteServer.java` | 48 |
| `ZygoteServer` 构造 | 同上 | 172 / 198 |
| `ZygoteServer.runSelectLoop` | 同上 | 442 |
| `Zygote.forkAndSpecialize` | `.../Zygote.java` | 357 |
| `Zygote.forkSystemServer` | 同上 | 485 |

## 4. SystemServer

| 锚点 | 文件 | 行号 |
|---|---|---|
| `main` | `frameworks/base/services/java/com/android/server/SystemServer.java` | 664 |
| `run` | 同上 | 777 |
| `createSystemContext` | 同上 | 1077 |
| `startBootstrapServices` | 同上 | 1092 |
| `startCoreServices` | 同上 | 1387 |
| `startOtherServices` | 同上 | 1455 |
| `PHASE_WAIT_FOR_DEFAULT_DISPLAY` | `.../server/SystemService.java` | 77 |
| `PHASE_LOCK_SETTINGS_READY` | 同上 | 90 |
| `PHASE_SYSTEM_SERVICES_READY` | 同上 | 96 |
| `PHASE_ACTIVITY_MANAGER_READY` | 同上 | 106 |
| `PHASE_THIRD_PARTY_APPS_CAN_START` | 同上 | 112 |
| `PHASE_BOOT_COMPLETED` | 同上 | 121 |
| `SystemServiceManager.startService` | `.../server/SystemServiceManager.java` | 207 / 243 |
| `startBootPhase` | 同上 | 279 |
| `SystemServerInitThreadPool` | `.../server/SystemServerInitThreadPool.java` | 49 / 79 / 144 |
| Watchdog | `.../server/Watchdog.java` | 85 / 751 |

## 5. 开机打点与优化

| 锚点 | 文件 | 行号 |
|---|---|---|
| `boot_progress_system_run` | `frameworks/base/services/core/java/com/android/server/EventLogTags.logtags` | 155 |
| `boot_progress_ams_ready` | `.../am/EventLogTags.logtags` | 9 |
| `boot_progress_enable_screen` | 同上 | 11 |
| `boot_progress_pms_*` | `.../server/EventLogTags.logtags` | 162-170 |
| `addBootEvent("boot_progress_start")` | `frameworks/base/core/jni/AndroidRuntime.cpp` | 1222 |
| `bootstat` 主流程 | `system/core/bootstat/bootstat.cpp` | 157 / 187 / 199 |
| `perfboot.py` 事件列表 | `system/core/init/perfboot.py` | 59 |
| `SystemServer` 计时 | `frameworks/base/services/java/com/android/server/SystemServer.java` | 778 / 971 |
| `TimingsTraceAndSlog` | `frameworks/base/services/core/java/com/android/server/utils/TimingsTraceAndSlog.java` | 类存在，写作时补行号 |

## 6. 与 AMS/SF 的衔接

- AMS：`ams/01_launch` 的 SystemServer 启动 AMS/ATMS、`systemReady`、启动 Home。
- SF：`sf/01_overview`、`sf/02_display_pipeline` 的 SF 初始化与首帧。
- WMS：`wms/01_launch` 的窗口服务启动。
- PKMS：`pkm/01_architecture` 的 PKMS `main`/`systemReady`。
- 开机优化需要把这些体系的启动阶段串起来，而不是只看 `init` 或 `SystemServer` 单点。

## 7. 写作纪律

1. 行号必须实测；不确定写方法级并标注。
2. 不能把 `init`、`Zygote`、`SystemServer`、`ServiceManager` 混成一层：它们分属不同进程/阶段。
3. 开机优化必须给「测量方法 + 阶段分解 + 可落地手段 + 回退」，不得只写“并行启动”。
4. 启动排障必须给「阶段 → 证据 → 命令 → 根因」。

## 8. Binder（本轮补充）

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ProcessState::initWithDriver` | `frameworks/native/libs/binder/ProcessState.cpp` | 84 |
| `ProcessState::self` | 同上 | 79 |
| `ProcessState::startThreadPool` | 同上 | 177 |
| `ProcessState::becomeContextManager` | 同上 | 191 |
| `ProcessState::getStrongProxyForHandle` | 同上 | 293 |
| `IPCThreadState::transact` | `frameworks/native/libs/binder/IPCThreadState.cpp` | 706 |
| `IPCThreadState::joinThreadPool` | 同上 | 638 |
| `IPCThreadState::talkWithDriver` | 同上 | 997 |
| `IPCThreadState::executeCommand` | 同上 | 1147 |
| `BpBinder::transact` | `frameworks/native/libs/binder/BpBinder.cpp` | 275 |
| `BpBinder::linkToDeath` | 同上 | 326 |
| `BBinder::linkToDeath` | `frameworks/native/libs/binder/Binder.cpp` | 314 |
| `BBinder::onTransact` | 同上 | 595 |
| `Parcel::writeStrongBinder` | `frameworks/native/libs/binder/Parcel.cpp` | 1203 |
| `Parcel::readStrongBinder` | 同上 | 1903 |
| `Parcel::writeFileDescriptor` | 同上 | 1240 |
| `ServiceManager::getService` | `frameworks/native/cmds/servicemanager/ServiceManager.cpp` | 232 |
| `ServiceManager::addService` | 同上 | 295 |
| `ServiceManager::listServices` | 同上 | 349 |
| Java `ServiceManager.addService` | `frameworks/base/core/java/android/os/ServiceManager.java` | 210 |
| Java `ServiceManager.listServices` | 同上 | 318 |
| Java `BinderProxy.transact` | `frameworks/base/core/java/android/os/BinderProxy.java` | 526 |
| Java `BinderProxy.linkToDeath` | 同上 | 619 |
| `IServiceManager` 接口 | `frameworks/native/libs/binder/IServiceManager.cpp` | 74/76/78 |
| hwservicemanager 服务 | `system/hwservicemanager/service.cpp` | 类存在，写作时补行号 |

> 注意：本基线源码树未包含内核 `drivers/android/binder.c`，内核侧只写机制（ioctl、BC_/BR_ 命令、mmap、red-black tree、death notification），不编造内核行号；用户态行号以上表为准。

## 9. Handler / Looper / MessageQueue（本轮补充）

| 锚点 | 文件 | 行号 |
|---|---|---|
| `Looper.prepare` | `frameworks/base/core/java/android/os/Looper.java` | 108 |
| `Looper.prepareMainLooper` | 同上 | 127 |
| `Looper.loop` | 同上 | 260 |
| `Looper.myLooper` | 同上 | 311 |
| `Looper.quit` / `quitSafely` | 同上 | 380 / 396 |
| `Handler.handleMessage` | `frameworks/base/core/java/android/os/Handler.java` | 91 |
| `Handler.dispatchMessage` | 同上 | 97 |
| `Handler` 构造 | 同上 | 128 / 161 / 255 |
| `Handler.post` | 同上 | 426 |
| `Handler.postDelayed` | 同上 | 498 |
| `MessageQueue.addIdleHandler` | `frameworks/base/core/java/android/os/MessageQueue.java` | 124 |
| `MessageQueue.next` | 同上 | 319 |
| `MessageQueue.postSyncBarrier` | 同上 | 472 |
| `MessageQueue.removeSyncBarrier` | 同上 | 517 |
| `MessageQueue.enqueueMessage` | 同上 | 549 |
| `HandlerThread` | `frameworks/base/core/java/android/os/HandlerThread.java` | 28 |
| `HandlerThread.onLooperPrepared` | 同上 | 54 |
| `HandlerThread.getLooper` | 同上 | 77 |
| `ActivityThread.main` | `frameworks/base/core/java/android/app/ActivityThread.java` | 7895 |
| `Looper.prepareMainLooper` 调用 | 同上 | 7917 |
| `Looper.loop` 调用 | 同上 | 7946 |
| AMS `mHandlerThread` / `mUiHandler` | `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java` | 1548 / 1550 / 2411 / 2415 |
| WMS `mH` / `mAnimationHandler` | `frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java` | 749 / 756 |

> Handler 是 Java 层消息循环；与 native Looper（`system/core/libutils/Looper.cpp`）不是同一个东西。不要混为一谈。
