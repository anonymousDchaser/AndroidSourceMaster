# Camera 权限、隐私与安全（功能 18）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测取得。
> 核心文件：`frameworks/av/services/camera/libcameraservice/CameraService.cpp`、`CameraService.h`、`common/CameraProviderManager.h/.cpp`、`frameworks/base/core/java/android/app/AppOpsManager.java`、`device/mediatek/sepolicy/base/vendor/mtk_hal_camera.te`、`system/sepolicy/vendor/hal_camera_default.te`。
> 一句话摘要：Camera 的安全不是「一个 CAMERA 权限」：它是 **Linux 权限 + AppOps + 传感器隐私开关 + 系统相机/隐藏安全相机 + SELinux + protected buffer + 注入测试** 的叠加；系统定制最常踩的坑是「权限给了、AppOps 没给」「SELinux 拒了但日志被别的错盖住」「secure camera 被普通 App 枚举到」。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

Camera 的访问控制分六层：

| 层 | 机制 | 典型失败 |
|---|---|---|
| App 声明 | `android.permission.CAMERA` | 安装时无权限、运行时拒绝 |
| 运行时 | AppOps `OP_CAMERA` | 权限有但 AppOps 被禁 |
| 隐私开关 | Sensor Privacy（相机隐私） | 全局隐私开关打开时打不开 |
| 系统相机 | `SYSTEM_CAMERA` 权限 / hidden secure camera | 普通 App 看到不该看的相机 |
| SELinux | `cameraserver`/`hal_camera` 域 | avc denied、open 超时 |
| 内存 | protected buffer / secure camera | 截图/录屏拿到敏感画面 |

### 1.2 为什么（Why）——为什么不能只查 CAMERA 权限

1. **权限与 AppOps 分离**：权限决定「能不能申请」，AppOps 决定「当前是否允许使用」；用户可以在设置里关掉相机访问而不撤销权限。
2. **隐私开关是系统级**：Sensor Privacy 可以在不改变权限的情况下阻断相机，`CameraService` 会在连接时检查（`CameraService.cpp:3450-3452`）。
3. **系统相机不能暴露给普通 App**：`SYSTEM_ONLY_CAMERA` 与 `HIDDEN_SECURE_CAMERA` 由 `SystemCameraKind` 区分（`CameraProviderManager.h:86`），连接时按 UID/权限拒绝（`CameraService.cpp:1621-1657`）。
4. **SELinux 是最后一道门**：即使 Binder 权限通过，HAL 访问 `/dev/video*`、ion、gralloc 仍可能被 SELinux 拒绝。
5. **protected buffer 防截屏**：secure camera 的输出 buffer 带 protected usage，普通合成/截图拿不到内容。

### 1.3 怎么做（How）

一句话：**App 先过 CAMERA 权限，CameraService 再过 AppOps 与传感器隐私，然后按 SystemCameraKind 决定是否拒绝，最后 HAL 在 SELinux 域内访问硬件；secure camera 的输出走 protected buffer，测试用 camera injection 而不是绕过权限**。

### 1.4 六层防线

```mermaid
graph TD
    APP["App 申请 CAMERA 权限"]
    AO["AppOps OP_CAMERA"]
    SP["Sensor Privacy 相机开关"]
    KIND["SystemCameraKind 判定"]
    SEL["SELinux cameraserver 与 hal_camera"]
    BUF["protected buffer 与 secure camera"]
    APP --> AO --> SP --> KIND --> SEL --> BUF
```

**评述**：这六层是「与」关系，不是「或」关系；任何一层拒绝都会导致打不开。排障时要从外到内逐层确认，不能只看 App 有没有权限。

---

## 2. 核心代码剖析

### 2.1 知识点一：CAMERA 权限与连接校验

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1174 / 1273 实测（节选）
Status CameraService::validateConnectLocked(const String8& cameraId, ...) {
    // ...
    if (!checkPermission(sCameraPermission, clientPid, clientUid)) {   // 行 1273
        return STATUS_PERMISSION_DENIED;
    }
}
```

**这段在做什么**：`connectHelper` 在拿锁后调用 `validateConnectLocked`（`:1791`），后者检查 CAMERA 权限、设备是否存在、是否被占用。`checkPermission` 的实现还会处理 `SYSTEM_CAMERA` 等更高权限（`:643/723/797`）。

**为什么在服务端再查一遍**：App 侧 `checkSelfPermission` 可能被绕过（改包、hook），服务端必须按 `callingUid/callingPid` 重新校验。

### 2.2 知识点二：AppOps 是「运行时开关」

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 3472-3537 实测（节选）
mAppOpsManager->startWatchingMode(AppOpsManager::OP_CAMERA, ...);        // 行 3472
int32_t mode = mAppOpsManager->checkOp(AppOpsManager::OP_CAMERA,
        mClientUid, mClientPackageName);                                 // 行 3477
int32_t mode = mAppOpsManager->startOpNoThrow(AppOpsManager::OP_CAMERA,
        mClientUid, mClientPackageName);                                 // 行 3514
mAppOpsManager->noteOp(AppOpsManager::OP_CAMERA, ...);                   // 行 3537
```

**这段在做什么**：`CameraService::Client` 在打开/开始使用时检查并记录 `OP_CAMERA`。`checkOp` 只看当前模式，`startOpNoThrow` 会启动一次 op（用于前台使用），`noteOp` 只记录不阻断。

**常见坑**：`pm grant` 给了 CAMERA 权限，但 AppOps 仍是 `MODE_IGNORED`，表现就是「权限有、相机打不开」。用 `appops get <pkg> CAMERA` 查。

### 2.3 知识点三：传感器隐私开关

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 3450-3452 实测
bool isCameraPrivacyEnabled =
        sCameraService->mSensorPrivacyPolicy->isCameraPrivacyEnabled();
if (!isUidActive || !isCameraPrivacyEnabled) {
    // 拒绝或延迟
}
```

**这段在做什么**：Sensor Privacy 是系统级开关（下拉快捷开关/设置），可以在不撤销权限的情况下阻断相机。`CameraService` 在客户端使用时检查 `isCameraPrivacyEnabled`。

**排障**：如果 App 有权限、AppOps 也允许，但相机仍打不开，查 `dumpsys sensor_privacy` 或设置里的相机隐私开关。

### 2.4 知识点四：open/close 监听权限

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 131 / 2572 实测
"android.permission.CAMERA_OPEN_CLOSE_LISTENER");                       // 行 131
bool openCloseCallbackAllowed = checkPermission(
        sCameraOpenCloseListenerPermission, callingPid, callingUid);    // 行 2572
```

**这段在做什么**：`CAMERA_OPEN_CLOSE_LISTENER` 允许系统组件监听「谁打开了相机」，常用于隐私指示器、车机倒车联动、DVR 状态。普通 App 不应持有。

**定制场景**：倒车影像需要在相机打开时自动切屏，可以用这个权限做监听，但要限制签名/privileged。

### 2.5 知识点五：系统相机与隐藏安全相机

```cpp
// frameworks/av/services/camera/libcameraservice/common/CameraProviderManager.h 行 80-86 实测
SYSTEM_ONLY_CAMERA,
HIDDEN_SECURE_CAMERA
```

```cpp
// frameworks/av/services/camera/libcameraservice/CameraService.cpp 行 1621-1657 实测（节选）
if (!isVendorListener && (systemCameraKind == SystemCameraKind::HIDDEN_SECURE_CAMERA ||
        (systemCameraKind == SystemCameraKind::SYSTEM_ONLY_CAMERA &&
        !hasPermissionsForSystemCamera(clientPid, clientUid)))) {
    return true;   // skip status updates
}
if (!systemClient && systemCameraKind == SystemCameraKind::HIDDEN_SECURE_CAMERA) {
    ALOGW("Rejecting access to secure hidden camera %s", cameraId.c_str());
    return true;
}
```

**这段在做什么**：`SystemCameraKind` 把相机分成 PUBLIC、SYSTEM_ONLY、HIDDEN_SECURE。系统相机只对持有 `SYSTEM_CAMERA` 的客户端可见；隐藏安全相机对普通客户端完全拒绝。

**定制要点**：
- 车机/DMS 的驾驶员监控相机通常设为 `SYSTEM_ONLY_CAMERA`；
- 涉及隐私的舱内相机可设为 `HIDDEN_SECURE_CAMERA`；
- 不要用「把 camera id 藏起来」代替权限控制，框架仍可能枚举到。

### 2.6 知识点六：SELinux 域与 avc denied

本基线相关策略文件：

| 文件 | 作用 |
|---|---|
| `device/mediatek/sepolicy/base/private/cameraserver.te` | cameraserver 域 |
| `device/mediatek/sepolicy/base/vendor/mtk_hal_camera.te` | 厂商 camera HAL 域 |
| `system/sepolicy/vendor/hal_camera_default.te` | AOSP 默认 camera HAL 域 |

**常见 avc denied**：

```text
avc: denied { read write } for pid=... comm="cameraserver" name="video0" dev="tmpfs" ...
avc: denied { ioctl } for ... scontext=u:r:hal_camera_default:s0 ...
avc: denied { call } for ... scontext=u:r:cameraserver:s0 tcontext=u:r:vendor_camera:s0 ...
```

**排查**：

```bash
adb logcat -b all | grep -i "avc.*camera"
adb shell dmesg | grep -i avc
adb shell ls -Z /dev/video*
```

**处理**：按最小权限补 `allow` 规则；不要用 `permissive` 长期放行。

### 2.7 知识点七：protected buffer 与 camera injection

**protected buffer**：secure camera 的输出用带 protected usage 的 gralloc buffer，普通合成/截屏/录屏拿不到内容。验证时要确认：
- HAL 在 `configureStreams` 里对 secure 流设置 protected usage；
- SurfaceFlinger 的 secure layer 不被截图；
- 录屏/投屏对 secure 内容做黑屏/排除。

**camera injection**：测试专用，允许测试 App 向相机注入帧（`CameraInjectionSession`），用于 CTS/自动化。它不是「绕过权限」的后门：仍需要系统权限/测试签名，普通 App 不可用。

### 2.8 知识点八：六层联合排查表

相机打不开时，按下面顺序逐层排除，不要一上来就怀疑 HAL：

| 层 | 命令 | 正常表现 | 异常处理 |
|---|---|---|---|
| 权限 | `pm list permissions -g -d`、`dumpsys package <pkg>` | 有 `android.permission.CAMERA` | `pm grant` 或改 Manifest |
| AppOps | `appops get <pkg> CAMERA` | `allow` | `appops set <pkg> CAMERA allow`（仅调试） |
| 隐私 | `dumpsys sensor_privacy`、设置里的相机开关 | 未被阻断 | 关闭隐私开关/加白名单 |
| 系统相机 | `dumpsys media.camera` 的 `SystemCameraKind` | 普通 App 只看到 PUBLIC | 改用系统签名或调整相机类型 |
| SELinux | `logcat -b all \| grep -i avc` | 无相机相关 denied | 补 sepolicy |
| buffer/secure | `dumpsys media.camera` 的 secure 标志 | 普通流非 secure | 检查 protected usage |

**一次 avc denied 复盘**：

- 现象：系统 App 有 CAMERA 权限、AppOps 允许，`openCamera` 仍返回 `ERROR_CAMERA_DISABLED`。
- 排查：`logcat -b all | grep avc` 发现 `hal_camera_default` 访问 `/dev/video0` 被拒。
- 根因：新平台把 camera HAL 放进了 `hal_camera_default` 域，但 sepolicy 只允许 `mtk_hal_camera` 访问该节点。
- 修复：给实际域补最小 `allow`，或把 HAL 进程切到正确域；不要用 `permissive` 掩盖。
- 验证：`lshal`、`dumpsys media.camera`、连续开关相机 100 次无 avc。

**结论**：权限问题先看「权限/AppOps/隐私」，再看「SystemCameraKind」，最后看「SELinux/buffer」；每一层都有独立命令，不要用「重启试试」代替定位。

### 2.9 知识点九：定制相机权限的验收清单

| # | 验收项 | 方法 | 通过标准 |
|---|---|---|---|
| 1 | 普通 App 只能看 PUBLIC 相机 | 第三方 App 调 `getCameraIdList` | 看不到系统/安全相机 |
| 2 | 系统 App 能看 SYSTEM_ONLY | 系统签名 App 调 `getCameraIdList` | 能看到并打开 |
| 3 | 隐藏安全相机对普通 App 拒绝 | 普通 App 直接按 id 打开 | 返回拒绝，不崩溃 |
| 4 | AppOps 关闭后打不开 | `appops set <pkg> CAMERA ignore` | 返回权限/禁用错误 |
| 5 | 隐私开关关闭后打不开 | 打开相机隐私开关 | 返回禁用/无帧 |
| 6 | SELinux 无相机 avc | 连续开关 100 次 + `logcat -b all \| grep avc` | 0 条相机相关 denied |
| 7 | secure 内容不可截图 | `screencap`/录屏 | 黑屏或排除 |
| 8 | 监听权限只给系统组件 | `dumpsys package` 查 `CAMERA_OPEN_CLOSE_LISTENER` | 普通 App 未持有 |

> 这份清单建议直接放进项目的 Camera 定制验收用例；每改一次 `SystemCameraKind`、sepolicy 或 secure 配置都重跑。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as App
    participant CS as CameraService
    participant AO as AppOps
    participant SP as SensorPrivacy
    participant HAL as Camera HAL
    participant SEL as SELinux
    APP->>CS: connectDevice
    CS->>CS: validateConnectLocked 权限
    CS->>AO: checkOp OP_CAMERA
    CS->>SP: isCameraPrivacyEnabled
    CS->>CS: SystemCameraKind 判定
    CS->>HAL: open session
    HAL->>SEL: 访问 video/ion/gralloc
    SEL-->>HAL: allow 或 avc denied
```

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 有 CAMERA 权限为什么还打不开相机？
**常考厂商**：小米 / OPPO / 车厂
**考点**：多层访问控制
**答案**：
- 权限只是第一层；还要看 AppOps `OP_CAMERA`（`CameraService.cpp:3477`）、Sensor Privacy（`:3450`）、SystemCameraKind、SELinux。
- **加分项**：用 `appops get`、`dumpsys sensor_privacy`、`logcat -b all | grep avc` 逐层查。

### Q2. AppOps 和权限有什么区别？
**常考厂商**：华为 / vivo
**考点**：运行时控制
**答案**：
- 权限是「能不能申请」，AppOps 是「当前是否允许使用」。
- 用户可以在不撤销权限的情况下关掉相机；服务端用 `checkOp/startOpNoThrow` 判定。
- **加分项**：`noteOp` 只记录，不阻断。

### Q3. Sensor Privacy 怎么影响相机？
**常考厂商**：Google / 三星
**考点**：隐私开关
**答案**：
- 系统级开关，可以在不撤销权限的情况下阻断相机。
- `CameraService` 检查 `mSensorPrivacyPolicy->isCameraPrivacyEnabled()`（`:3450`）。
- **加分项**：隐私指示器/状态栏绿点也依赖同一套状态。

### Q4. SYSTEM_ONLY_CAMERA 和 HIDDEN_SECURE_CAMERA 区别？
**常考厂商**：车厂 / Tier1
**考点**：系统相机
**答案**：
- SYSTEM_ONLY：只对持有 `SYSTEM_CAMERA` 的客户端可见/可连。
- HIDDEN_SECURE：对普通客户端完全拒绝，通常还配 protected buffer。
- 代码在 `CameraProviderManager.h:80-86`、`CameraService.cpp:1621-1657`。

### Q5. CAMERA_OPEN_CLOSE_LISTENER 能做什么？
**常考厂商**：车厂 / DVR
**考点**：相机状态监听
**答案**：
- 监听相机打开/关闭，用于倒车联动、隐私指示器、DVR 状态。
- 需要该权限（`CameraService.cpp:131/2572`），普通 App 不应持有。
- **加分项**：监听不等于能拿画面。

### Q6. avc denied 导致相机打不开怎么查？
**常考厂商**：MTK / 展锐
**考点**：SELinux
**答案**：
- `logcat -b all | grep avc`、`dmesg | grep avc`。
- 看 `scontext/tcontext` 与访问的节点（video/ion/gralloc）。
- 按最小权限补 sepolicy，不要长期 permissive。
- **加分项**：先确认是不是 avc，别把 HAL 卡死误判成 SELinux。

### Q7. secure camera 的 buffer 有什么特殊？
**常考厂商**：华为 / 小米
**考点**：protected buffer
**答案**：
- 输出走 protected usage 的 gralloc buffer，普通合成/截图拿不到。
- SurfaceFlinger 对 secure layer 做保护，录屏/投屏排除。
- **加分项**：secure 不是「加个 flag」，要 HAL、gralloc、SF 全链路配合。

### Q8. Camera Injection 是安全漏洞吗？
**常考厂商**：Google / 车厂
**考点**：测试接口
**答案**：
- 它是测试接口（`CameraInjectionSession`），需要系统权限/测试签名，普通 App 不可用。
- 用于 CTS/自动化注入帧，不是绕过权限的后门。
- **加分项**：量产要确认 injection 服务未被普通 App 调用。

### Q9. 系统相机怎么防止被第三方 App 枚举？
**常考厂商**：车厂 / Tier1
**考点**：可见性
**答案**：
- 用 `SYSTEM_ONLY_CAMERA`/`HIDDEN_SECURE_CAMERA`，由 `SystemCameraKind` 与权限判定。
- 不要只靠「不返回 id」；框架仍可能通过其他路径拿到。
- **加分项**：`shouldSkipStatusUpdates` 也会过滤状态回调。

### Q10. 定制相机权限的最小验证清单？
**常考厂商**：车厂 / Tier1
**考点**：验收
**答案**：
- 权限：`pm list permissions`、`appops get`；
- 隐私：Sensor Privacy 开/关；
- 系统相机：普通 App/系统 App 各测一次；
- SELinux：`logcat -b all | grep avc`；
- secure：截图/录屏验证黑屏。
- **加分项**：每次改 sepolicy 或 SystemCameraKind 都跑一遍。

---

## 5. 新手阅读指引

#### 第 1 步：先建立六层模型
- **读什么**：本文 1.1/1.4。
- **为什么读**：只查权限会漏掉 AppOps/隐私/SELinux。
- **答案要点**：六层是「与」关系。
- **自测问题**：权限有、AppOps 允许，还可能被什么挡住？

#### 第 2 步：读权限与 AppOps
- **读什么**：`CameraService.cpp:1174/1273`、`:3472-3537`。
- **为什么读**：这是最常遇到的拒绝点。
- **答案要点**：服务端按 callingUid 重新校验；AppOps 是运行时开关。
- **自测问题**：`checkOp` 和 `startOpNoThrow` 区别？

#### 第 3 步：读系统相机与隐私
- **读什么**：`CameraProviderManager.h:80-86`、`CameraService.cpp:1621-1657`、`:3450`。
- **为什么读**：车机/DMS 常把相机设为系统/安全相机。
- **答案要点**：SYSTEM_ONLY 看权限，HIDDEN_SECURE 直接拒绝。
- **自测问题**：普通 App 能看到 HIDDEN_SECURE 相机吗？

#### 第 4 步：读 SELinux 与 protected buffer
- **读什么**：`mtk_hal_camera.te`、`hal_camera_default.te`；`logcat -b all | grep avc`。
- **为什么读**：SELinux 是最后一道门，secure 是数据面保护。
- **答案要点**：按最小权限补规则；secure 要全链路。
- **自测问题**：avc denied 和 HAL 卡死怎么区分？

#### 动手验证
```bash
adb shell appops get <包名> CAMERA
adb shell dumpsys sensor_privacy
adb shell dumpsys media.camera | grep -i secure
adb logcat -b all | grep -i avc
adb shell screencap -p > /data/local/tmp/s.png   # secure 场景应拿不到内容
```

---

## 6. 边界说明

**深入分析**：
- CAMERA 权限、AppOps、Sensor Privacy、CAMERA_OPEN_CLOSE_LISTENER、SystemCameraKind、SELinux、protected buffer、camera injection。

**简要说明**：
- gralloc protected usage 的驱动实现、SurfaceFlinger secure layer 的合成细节只讲作用。
- 不同平台的 sepolicy 文件名与域不同，按项目实际文件调整。

**明确不做**：
- 不提供绕过权限/隐藏相机的方法；所有定制都应在权限与审计框架内。
- 不把 camera injection 描述成普通 App 可用的接口。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["Camera 权限隐私与安全"]
    SELF --> CS["CameraService 权限与 AppOps"]
    SELF --> SP["SensorPrivacyService"]
    SELF --> PM["PackageManager 权限"]
    SELF --> SEL["SELinux 与 sepolicy"]
    SELF --> SF["SurfaceFlinger secure layer"]
    SELF --> HAL["Camera HAL protected buffer"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| CameraService | 连接校验/AppOps | `CameraService.cpp:1174/3472` | 拒绝或放行相机连接 |
| SensorPrivacyService | 相机隐私开关 | `isCameraPrivacyEnabled` | 系统级阻断 |
| PackageManager | 权限授予 | `CAMERA`、`SYSTEM_CAMERA` | 权限模型 |
| SELinux | 域与节点访问 | `mtk_hal_camera.te` | 最后一道访问控制 |
| SurfaceFlinger | secure layer | secure 合成/截图排除 | 防截屏 |
| Camera HAL | protected buffer | gralloc usage | 数据面保护 |

**逐模块业务说明**：
- **CameraService**：把权限、AppOps、隐私、SystemCameraKind 组合成最终放行/拒绝。
- **SensorPrivacyService**：提供系统级相机开关，不改变权限。
- **PackageManager**：定义与授予权限；`SYSTEM_CAMERA` 只给系统组件。
- **SELinux**：控制 HAL 对硬件节点的访问，Binder 权限通过也不代表 SELinux 放行。
- **SurfaceFlinger**：对 secure layer 做保护，截图/录屏拿不到内容。
- **Camera HAL**：按 secure 流设置 protected usage，保证数据面安全。

---

## 8. 教学专家补充

### 8.1 易错点

1. **只查 CAMERA 权限**：漏掉 AppOps/隐私/SELinux。
2. **把 AppOps 当权限**：两者独立，用户可单独关。
3. **用隐藏 camera id 代替权限**：框架仍可能枚举到。
4. **长期 permissive**：掩盖真实 sepolicy 缺口。
5. **secure 只加 flag**：gralloc/SF/HAL 不配合，仍然会泄漏。

### 8.2 调试入口

```bash
adb shell appops get <包名> CAMERA
adb shell dumpsys sensor_privacy
adb shell dumpsys media.camera | grep -i -E "secure|system"
adb logcat -b all | grep -i avc
adb shell cmd package resolve-activity --brief -a android.media.action.IMAGE_CAPTURE
```

### 8.3 版本差异

- Android 12+ 强化了隐私指示器与 Sensor Privacy。
- `HIDDEN_SECURE_CAMERA` 的判定在 `CameraProviderManager`/`CameraService` 中逐步细化。
- AIDL Camera HAL 的 secure 流语义与 HIDL 一致，但字段/接口名不同。

### 8.4 面试陷阱

- **陷阱**：「有权限就能用相机」——还有 AppOps/隐私/SELinux。
- **陷阱**：「secure camera 就是不可见」——可见性与数据保护是两件事。
- **高分思路**：按「权限 → AppOps → 隐私 → SystemCameraKind → SELinux → buffer」六层回答。

### 8.5 与其他专题的衔接

- 相机打开链路见 `03_camera_service`。
- HAL 契约见 `04_camera_hal`。
- bring-up 见 `17_camera_bringup`。
- 故障树见 `20_troubleshooting`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节把六层防线从「记住表」变成「会排障」：先用 ZPD 找到自己习惯漏掉的那一层，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮扛追问与反例、第 3 轮压缩成三句话并迁移到其它敏感权限。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 Android 运行时权限、会用 `adb shell`、听说过 SELinux | 不看本文能说出「有权限不代表一定能用」 | 答不出先补 1.1 六层表 |
| 最近发展区（借力可学会） | CAMERA 权限、`OP_CAMERA` AppOps、Sensor Privacy、SystemCameraKind、SELinux avc、protected buffer 与 camera injection 六层 | 借助 2.1-2.7 的 `CameraService.cpp:1273`、`:3477`、`:3450`，能按六层顺序说出每层的命令 | 先看 2.1/2.2 → 合上文档口述 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | gralloc protected usage 驱动实现、SurfaceFlinger secure layer 合成细节、各平台 sepolicy 文件差异 | 知道它们属于数据面与平台策略边界即可 | 读第 6 章边界说明；按项目实际 sepolicy 调整 |

**先行组织者（读前 30 秒）**：相机访问控制像机场六道安检——先查登机牌（`CAMERA` 权限），再过闸机看是否被临时关闭（AppOps `OP_CAMERA`），再看隐私告示牌（Sensor Privacy），前台核对你能进哪间候机室（SystemCameraKind），机房门口刷门禁卡（SELinux），最后给敏感画面加防偷窥遮罩（protected buffer）。六道是「与」关系，任何一道不过都打不开。

**本专题 3 个代码锚点（记住这 3 处，排查就不会乱）**：
1. `validateConnectLocked`（`CameraService.cpp:1174`）里的 `checkPermission`（`:1273`）：连接前的权限门。
2. `mAppOpsManager->checkOp`（`:3477`）与 `startOpNoThrow`（`:3514`）：运行时开关门。
3. `SystemCameraKind`（`CameraProviderManager.h:80-86`）与 `CameraService.cpp:1621-1657`：系统/隐藏安全相机的可见性门。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 AppOps、SELinux、protected buffer 这些词，把「为什么给了相机权限仍可能打不开、以及怎么防截屏」讲明白。

**我的 30 秒人话版**：
> 手机里的摄像头不是每个 App 都能碰。系统设了六道关：安装时拿到的许可、用户在设置里随时能关的开关、一个全局的相机隐私开关、系统内部把摄像头分成公开/仅系统/保密三类、操作系统内核那层的访问许可证、以及敏感画面防截屏的遮罩。这六道必须全部通过；所以「权限给了还打不开」很正常，要从外到内一层层查。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 「设置里能关的开关」和权限差在哪 | `checkOp`（`:3477`）只看当前模式，`startOpNoThrow`（`:3514`）启动一次 op，`noteOp`（`:3537`）只记录不阻断（2.2 节） | 权限决定「能不能申请」，AppOps 决定「当前是否允许使用」 |
| 「全局隐私开关」谁检查 | `isCameraPrivacyEnabled`（`CameraService.cpp:3450-3452`） | Sensor Privacy 能在不撤销权限的情况下阻断相机（2.3 节） |
| 「仅系统/保密相机」怎么区分 | `CameraProviderManager.h:80-86` 的 `SYSTEM_ONLY_CAMERA`、`HIDDEN_SECURE_CAMERA`；`CameraService.cpp:1621-1657`（2.5 节） | SYSTEM_ONLY 看权限，HIDDEN_SECURE 对普通客户端直接拒绝 |

**本轮过关标准**：合上文档，能用「六道安检」讲清相机打不开的六种可能，并说出「为什么光查 `pm list permissions` 不够」。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：扛住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：App 已经调过 `checkSelfPermission` 了，服务端为什么还要再查一遍？
   - **答**：App 侧检查可能被改包或 hook 绕过；服务端必须按 `callingUid/callingPid` 重新校验，连接时走 `connectHelper`（`:1791`）调 `validateConnectLocked`（`:1174`）。
   - **源码证据**：`CameraService.cpp` 行 1174 / 行 1273（2.1 节）。
2. **追问**：`checkOp`、`startOpNoThrow`、`noteOp` 三个 AppOps 调用有什么区别？
   - **答**：`checkOp` 只看当前模式；`startOpNoThrow` 会启动一次 op（用于前台使用）；`noteOp` 只记录不阻断。
   - **源码证据**：`CameraService.cpp:3472-3537`，行 3477、行 3514、行 3537（2.2 节、Q2）。
3. **追问**：权限、AppOps、隐私开关都放行，相机还是打不开，还可能堵在哪？
   - **答**：`SystemCameraKind`（普通客户端连 `HIDDEN_SECURE_CAMERA` 会被 `Rejecting access to secure hidden camera` 拒绝）或 SELinux avc denied。
   - **源码证据**：`CameraService.cpp:1621-1657`、`CameraProviderManager.h:80-86`；策略文件 `mtk_hal_camera.te`、`hal_camera_default.te`（2.5、2.6 节）。
4. **追问**：怎么证明根因是 avc denied，而不是 HAL 卡死？
   - **答**：`adb logcat -b all | grep -i "avc.*camera"` 看 `scontext=u:r:hal_camera_default:s0` 等上下文与访问节点（video/ion/gralloc）；按最小权限补 `allow`，或用 `adb shell ls -Z /dev/video*` 核对域，不能用长期 `permissive` 掩盖。
   - **源码证据**：2.6 节的 avc 日志样例与三条排查命令（Q6、2.8 节复盘）。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「有 CAMERA 权限就能用相机」→ 错。权限只是第一层，后面还有 AppOps、Sensor Privacy、SystemCameraKind、SELinux、protected buffer（1.4 节、8.4 节）。
- **反例 2**：「AppOps 就是权限」→ 错。两者独立，用户可以只关 AppOps 不撤销权限，用 `appops get <包名> CAMERA` 可查（2.2 节）。
- **反例 3**：「把 camera id 藏起来就能防第三方枚举」→ 错。框架仍可能枚举到，必须用 `SYSTEM_ONLY_CAMERA`/`HIDDEN_SECURE_CAMERA` 与权限判定（Q9）。
- **反例 4**：「secure camera 就是加个 flag」→ 错。HAL、gralloc、SurfaceFlinger 要全链路配合，用 `screencap` 验黑屏（2.7 节、Q7）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 排障只会说「重启试试 / 查权限」，说不出 AppOps 与 Sensor Privacy 的检查点 → 回看 2.2、2.3。
2. 把 `SYSTEM_ONLY_CAMERA` 与 `HIDDEN_SECURE_CAMERA` 说反 → 回看 2.5、Q4。
3. 说不出 avc denied 的排查命令或打算长期 permissive → 回看 2.6、Q6、8.1 节。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清六层防线，并能把同一套「权限 ≠ 运行时开关 ≠ 系统策略 ≠ 服务端校验」框架迁移到麦克风、位置等敏感权限。

**三句话压缩版**：
1. **是什么**：Camera 安全是 CAMERA 权限、AppOps `OP_CAMERA`、Sensor Privacy、SystemCameraKind、SELinux、protected buffer 六层「与」门叠加，不是单个权限。
2. **怎么走**：`validateConnectLocked`（`:1174`）查权限（`:1273`）→ `checkOp`/`startOpNoThrow`（`:3477`/`:3514`）查 AppOps → `isCameraPrivacyEnabled`（`:3450`）查隐私 → `SystemCameraKind`（`CameraProviderManager.h:80-86`）判可见性 → HAL 访问节点受 SELinux 约束 → secure 输出走 protected buffer。
3. **为什么/边界**：每层都能独立拒绝，排障必须从外到内；gralloc/SF 合成细节与平台 sepolicy 差异属边界之外，用 `adb logcat -b all | grep -i avc`、`adb shell appops get <包名> CAMERA`、`adb shell dumpsys sensor_privacy` 取证。

**口述版板书（不看源码，在纸上按顺序画）**：
- 画六个从上到下的门框：`CAMERA 权限` → `AppOps OP_CAMERA` → `Sensor Privacy` → `SystemCameraKind` → `SELinux` → `protected buffer`。每个门框旁标一个命令（`appops get`、`dumpsys sensor_privacy`、`dumpsys media.camera | grep -i secure`、`logcat -b all | grep -i avc`）。再在旁边补一句「任一层拒绝 = 打不开」。

**迁移题（换场景仍用同一框架）**：
- 问题：把这里的六层思路迁移到麦克风权限，哪些层一一对应、哪些要改？
- 参考思路：对应的是「权限 → AppOps op → 隐私开关 → 服务端 connect 校验 → SELinux」的分层排查；要改的是 camera 特有的 `SystemCameraKind` 与 protected buffer 换成音频侧的设备可见性与音频策略。核心方法论不变：权限只是第一层，服务端必须重查。
- **参考思路的正确性提示**：本文只实测了 Camera 栈六层；麦克风侧具体类名与策略本文未核，按同样分层思路去查对应源码。

**最终通关自测（3 题，全部能答才算学会）**：
1. 不看文档，画出六层防线并给每层配一个验证命令。
2. 解释「有权限、AppOps 允许仍打不开」的三种可能，并说出各自证据。
3. 给定 `openCamera` 返回 `ERROR_CAMERA_DISABLED`，按六层排查表给出排查顺序。

**回到原文补课路径**：
- 权限与 AppOps：回看 2.1、2.2、Q1、Q2。
- 隐私与系统相机：回看 2.3、2.5、Q3、Q4。
- SELinux 与 secure：回看 2.6、2.7、Q6、Q7。
- 验收清单：回看 2.8、2.9；故障排查见 `20_troubleshooting`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
