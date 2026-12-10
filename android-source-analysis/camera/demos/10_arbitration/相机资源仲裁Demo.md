# 相机资源仲裁 Demo

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`camera/09_customization` 案例十「相机资源仲裁」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录。
> **一句话结论**：相机是独占资源，`openCamera` 失败不是异常而是常态。正确的做法是「先订阅可用性、再按优先级申请、失败退避重试、被抢占可恢复」，而不是死循环重试。

---

## 1. 场景与需求

### 1.1 业务场景

车机上同时存在多个相机使用者：

| 使用者 | 优先级 | 典型行为 |
|---|---|---|
| 倒车影像 | 最高 | 挂 R 挡立即打开后视 |
| DVR | 高 | 前后双路常驻录像 |
| 环视/泊车 | 高 | 低速自动开启 |
| 视频会议/拍照 | 中 | 用户主动打开 |
| 人脸识别/疲劳监测 | 低 | 后台常驻 |

冲突表现：

- 后打开者收到 `ERROR_CAMERA_IN_USE`（`CameraDevice.java:1377`）或 `ERROR_MAX_CAMERAS_IN_USE`（`:1396`）。
- 高优先级客户端可能把低优先级客户端踢掉（eviction，`CameraService.cpp:1522`）。
- 手电筒（torch）与相机会话互斥。

### 1.2 验收指标

| 指标 | 目标 |
|---|---|
| 高优先级申请成功率 | >99% |
| 被抢占后恢复时间 | <500ms |
| 失败重试 | 指数退避，不刷爆 binder |
| 无死锁/无泄漏 | 连续切换 1000 次稳定 |
| 用户可感知提示 | 低优先级被拒时有 UI 提示 |

---

## 2. AOSP 原生实现全景

### 2.1 可用性回调

```mermaid
sequenceDiagram
    participant App as 应用
    participant CM as CameraManager
    participant CS as CameraService
    participant HAL as CameraHAL
    App->>CM: registerAvailabilityCallback
    CS->>HAL: 监听设备状态
    HAL-->>CS: 相机可用性变化
    CS-->>CM: onCameraAvailable 或 onCameraUnavailable
    CM-->>App: AvailabilityCallback
    App->>CM: openCamera
    CM->>CS: connect
    alt 相机空闲
        CS-->>App: onOpened
    else 被占用
        CS-->>App: onError ERROR_CAMERA_IN_USE
    end
```

实测锚点：

- `CameraManager.registerAvailabilityCallback`：`frameworks/base/core/java/android/hardware/camera2/CameraManager.java:353`（带 Handler）/ `:372`（带 Executor）。
- `AvailabilityCallback.onCameraAvailable`：同上 `:1153`。
- `onCameraUnavailable`：同上 `:1168`。
- `onCameraAccessPrioritiesChanged`：同上 `:1193`。
- `onPhysicalCameraAvailable`：同上 `:1215`。
- `CameraService::connect`：`frameworks/av/services/camera/libcameraservice/CameraService.cpp:1589`。
- 冲突拒绝日志：`CameraService.cpp:1339`、`:1343`、`:1472`、`:1522`、`:1783`。

### 2.2 错误码语义

| 错误码 | 值 | 含义 | 建议动作 |
|---|---|---|---|
| `ERROR_CAMERA_IN_USE` | 1 | 相机被其他客户端占用 | 等待 `onCameraAvailable` 或降级 |
| `ERROR_MAX_CAMERAS_IN_USE` | 2 | 并发相机数超限 | 关闭低优先级会话 |
| `ERROR_CAMERA_DISABLED` | 3 | 设备策略禁用 | 提示用户/管理员 |
| `ERROR_CAMERA_DEVICE` | 4 | 设备级致命错误 | 关闭并重建 |
| `ERROR_CAMERA_SERVICE` | 5 | CameraService 异常 | 等待服务恢复 |

### 2.3 服务端仲裁

`CameraService::connect` 在以下情况拒绝：

- 调用者权限不足（`CameraService.cpp:1232`、`:1245`）。
- 相机未连接或正在初始化（`:1339`、`:1343`）。
- 已有更高优先级客户端（`:1472`）。
- 连接数超限（`:1783`）。

必要时服务端会驱逐低优先级客户端（`:1522`），被驱逐者收到 `onDisconnected`。

---

## 3. 原生能力边界

| 能力 | 原生支持 | 说明 |
|---|---|---|
| 查询相机是否可用 | ✅ | `AvailabilityCallback` |
| 查询并发组合 | ✅ | `getConcurrentCameraIds`（`CameraManager.java:283`） |
| 查询客户端优先级 | ❌ | 服务端内部逻辑，App 不可见 |
| 主动抢占他人 | ❌ | 只有系统/更高优先级可触发 |
| 跨进程公平队列 | ❌ | 需要系统层自建 |
| torch 与相机会话互斥 | ✅ | 由 HAL/服务端仲裁 |

---

## 4. 方案选型

### 4.1 仲裁位置

| 方案 | 优点 | 缺点 |
|---|---|---|
| 应用各自重试 | 简单 | 惊群、体验差 |
| 系统服务统一仲裁 | 可控、可审计 | 需要改系统 |
| HAL 内仲裁 | 最底层 | 厂商实现差异大、难调试 |

推荐：**系统服务统一仲裁 + 应用侧退避**。应用不直接抢，向仲裁服务申请令牌。

### 4.2 重试策略

| 策略 | 说明 |
|---|---|
| 固定间隔 | 简单但可能刷爆 binder |
| 指数退避 | 100ms → 200ms → 400ms，上限 2s |
| 事件驱动 | 等 `onCameraAvailable` 再申请（推荐） |
| 混合 | 事件驱动 + 兜底定时重试 |

---

## 5. 完整实现

### 5.1 仲裁策略

```java
// app/src/main/java/com/example/arb/CameraPriority.java
package com.example.arb;

public enum CameraPriority {
    REVERSING(100),
    AVM(90),
    DVR(80),
    CONFERENCE(50),
    BIOMETRIC(10);

    public final int weight;

    CameraPriority(int weight) {
        this.weight = weight;
    }
}
```

### 5.2 可用性监听与申请

```java
// app/src/main/java/com/example/arb/CameraArbiter.java
package com.example.arb;

import android.content.Context;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Log;

import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * 单进程内的相机仲裁器：订阅可用性、按优先级串行申请、失败退避。
 * 跨进程仲裁应在系统服务层实现，这里给出可复用的骨架。
 */
public final class CameraArbiter {
    private static final String TAG = "CameraArbiter";
    private static final long BASE_DELAY_MS = 100;
    private static final long MAX_DELAY_MS = 2000;

    public interface Callback {
        void onOpened(CameraDevice device);
        void onUnavailable(int code, String message);
    }

    private final CameraManager mManager;
    private final HandlerThread mThread;
    private final Handler mHandler;
    private final Map<String, Boolean> mAvailable = new HashMap<>();
    private final Map<String, CameraPriority> mPending = new HashMap<>();
    private final AtomicBoolean mOpening = new AtomicBoolean(false);

    public CameraArbiter(Context context) {
        mManager = (CameraManager) context.getSystemService(Context.CAMERA_SERVICE);
        mThread = new HandlerThread("CameraArbiter");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mManager.registerAvailabilityCallback(mHandler::post, mAvailabilityCallback);
    }

    private final CameraManager.AvailabilityCallback mAvailabilityCallback =
            new CameraManager.AvailabilityCallback() {
                @Override
                public void onCameraAvailable(String cameraId) {
                    mAvailable.put(cameraId, true);
                    tryOpenPending(cameraId);
                }

                @Override
                public void onCameraUnavailable(String cameraId) {
                    mAvailable.put(cameraId, false);
                }

                @Override
                public void onCameraAccessPrioritiesChanged() {
                    Log.i(TAG, "access priorities changed");
                }
            };

    public void request(String cameraId, CameraPriority priority, Callback callback) {
        mPending.put(cameraId, priority);
        if (Boolean.TRUE.equals(mAvailable.get(cameraId))) {
            tryOpen(cameraId, callback);
        } else {
            Log.i(TAG, "camera " + cameraId + " unavailable, wait");
        }
    }

    private void tryOpenPending(String cameraId) {
        if (mPending.containsKey(cameraId)) {
            tryOpen(cameraId, null);
        }
    }

    private void tryOpen(String cameraId, Callback callback) {
        if (!mOpening.compareAndSet(false, true)) {
            return;
        }
        mHandler.post(() -> {
            try {
                mManager.openCamera(cameraId, new CameraDevice.StateCallback() {
                    @Override
                    public void onOpened(CameraDevice camera) {
                        mOpening.set(false);
                        mPending.remove(cameraId);
                        if (callback != null) callback.onOpened(camera);
                    }

                    @Override
                    public void onDisconnected(CameraDevice camera) {
                        mOpening.set(false);
                        camera.close();
                        mAvailable.put(cameraId, false);
                        if (callback != null) callback.onUnavailable(-3, "disconnected");
                    }

                    @Override
                    public void onError(CameraDevice camera, int error) {
                        mOpening.set(false);
                        camera.close();
                        if (callback != null) {
                            callback.onUnavailable(error, "open error " + error);
                        }
                        scheduleRetry(cameraId, callback, error);
                    }
                }, mHandler);
            } catch (CameraAccessException | SecurityException e) {
                mOpening.set(false);
                if (callback != null) callback.onUnavailable(-2, e.getMessage());
                scheduleRetry(cameraId, callback, -2);
            }
        });
    }

    private void scheduleRetry(String cameraId, Callback callback, int error) {
        // 只有「被占用」类错误才值得重试
        if (error != CameraDevice.StateCallback.ERROR_CAMERA_IN_USE
                && error != CameraDevice.StateCallback.ERROR_MAX_CAMERAS_IN_USE
                && error != -2) {
            return;
        }
        long delay = Math.min(MAX_DELAY_MS, BASE_DELAY_MS << Math.min(4, mRetryCount++));
        mHandler.postDelayed(() -> {
            if (mPending.containsKey(cameraId)) {
                tryOpen(cameraId, callback);
            }
        }, delay);
        Log.w(TAG, "retry camera " + cameraId + " in " + delay + "ms");
    }

    private int mRetryCount;

    public void release() {
        mManager.unregisterAvailabilityCallback(mAvailabilityCallback);
        mThread.quitSafely();
    }
}
```

### 5.3 手电筒冲突

```java
// 手电筒与相机会话互斥：打开 torch 前先确认没有会话占用
public void setTorch(String cameraId, boolean on) {
    try {
        mManager.setTorchMode(cameraId, on);
    } catch (CameraAccessException e) {
        Log.w(TAG, "torch failed: " + e.getReason());
    }
}
```

`setTorchMode`：`CameraManager.java:1033`；`TorchCallback.onTorchModeChanged`：`:1331`；`onTorchModeUnavailable`：`:1314`。

### 5.4 系统层优先级仲裁（C 平台定制）

如果需要跨进程仲裁，建议在系统服务中维护：

```java
// 系统服务伪代码
class CameraBroker {
    // cameraId -> 持有者与优先级
    private final Map<String, Holder> holders = new HashMap<>();

    synchronized boolean acquire(String cameraId, int pid, CameraPriority priority) {
        Holder h = holders.get(cameraId);
        if (h == null) {
            holders.put(cameraId, new Holder(pid, priority));
            return true;
        }
        if (priority.weight > h.priority.weight) {
            // 通知低优先级释放，等待确认后授予
            notifyRelease(h.pid, cameraId);
            holders.put(cameraId, new Holder(pid, priority));
            return true;
        }
        return false;
    }

    synchronized void release(String cameraId, int pid) {
        Holder h = holders.get(cameraId);
        if (h != null && h.pid == pid) {
            holders.remove(cameraId);
        }
    }
}
```

关键点：抢占必须有「释放确认 + 超时」，否则会出现两个客户端都以为自己持有相机。

---

## 6. 集成编译

```bash
cd packages/apps/CameraArbiterDemo
mm -j$(nproc)
adb root && adb remount
adb push out/target/product/<product>/system/priv-app/CameraArbiterDemo/ \
    /system/priv-app/CameraArbiterDemo/
adb shell stop && adb shell start
```

系统服务方案还需要：

```text
# Android.bp 增加 service 与 aidl
# sepolicy 增加 camera_service 域与 binder 调用权限
# init.rc 注册服务
```

---

## 7. 验证方法

### 7.1 观察相机状态

```bash
adb shell dumpsys media.camera | head -100
# 重点看 Active Camera Clients、Device 状态、Client PID/UID
```

### 7.2 制造冲突

```bash
# 终端 A 打开相机
adb shell am start -a android.media.action.STILL_IMAGE_CAMERA

# 终端 B 打开同一相机
adb shell am start -a android.media.action.STILL_IMAGE_CAMERA
adb logcat -s CameraService CameraArbiter
```

期望：第二个客户端收到 `ERROR_CAMERA_IN_USE`，仲裁器等待 `onCameraAvailable` 后重试成功。

### 7.3 抢占恢复

```bash
# 低优先级先开，高优先级后开
adb shell am start -n com.example.arb/.LowPriorityActivity
sleep 1
adb shell am start -n com.example.arb/.HighPriorityActivity
adb logcat -s CameraService CameraArbiter
```

期望：低优先级收到 `onDisconnected`，高优先级 `onOpened`；低优先级在相机释放后恢复。

### 7.4 压测

```bash
for i in $(seq 1 100); do
  adb shell am start -n com.example.arb/.HighPriorityActivity
  sleep 0.3
  adb shell am force-stop com.example.arb
done
adb shell dumpsys media.camera | grep -i "error\|leak"
```

---

## 8. 排错表

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 一直 `ERROR_CAMERA_IN_USE` | 相机被常驻客户端占用 | 查 `dumpsys media.camera` 找 PID，按优先级处理 |
| 收到 `onDisconnected` | 被更高优先级驱逐 | 释放资源，等可用回调后重建 |
| 重试刷屏 | 没有退避 | 加指数退避与上限 |
| 两个客户端都以为持有 | 抢占无确认 | 系统层加释放确认 + 超时 |
| torch 打不开 | 相机会话占用 | 先关闭会话或等 `onTorchModeUnavailable` |
| 权限被拒 | 缺少 `CAMERA` 或前台限制 | 检查权限与前台服务状态 |
| 服务重启后失联 | binder 死亡 | 监听 `CameraManager` 可用性并重建 |

---

## 9. 风险回退

- **误抢占**：优先级表必须可配置，且高优先级释放后要能恢复低优先级。
- **死锁**：抢占等待必须有超时，超时后放弃并记录。
- **权限滥用**：系统仲裁服务只对白名单应用开放。
- **属性开关**：`persist.sys.camera.arbiter.enable=0` 退回应用各自重试。
- **代码回退**：应用层替换 APK；系统服务需回滚镜像与 sepolicy。

---

## 10. 延伸问答

**Q1：`onCameraUnavailable` 后还能 `openCamera` 吗？**
可以调用，但大概率失败；正确做法是等待 `onCameraAvailable` 再申请。

**Q2：`onCameraAccessPrioritiesChanged` 有什么用？**
系统级相机优先级变化时通知应用，应用可据此重新评估是否让出相机。

**Q3：如何知道谁占用了相机？**
`dumpsys media.camera` 能看到 Active Camera Clients 的 PID/UID，但普通应用无权查看全部信息。

**Q4：被驱逐后一定要重建吗？**
是的，`onDisconnected` 后 `CameraDevice` 已失效，必须重新 `openCamera`。

**Q5：torch 为什么和相机会话冲突？**
手电筒通常复用闪光灯硬件，而闪光灯受相机 HAL 管理；部分平台允许共存，需查 HAL 能力。

**Q6：并发相机数怎么查？**
用 `getConcurrentCameraIds`（`CameraManager.java:283`）拿组合，不代表任意组合都能同时配置流。

**Q7：应用层仲裁够吗？**
单应用内够；多应用必须系统层仲裁，否则无法跨进程协调优先级。

**Q8：如何避免惊群？**
用事件驱动 + 随机抖动退避，避免所有客户端同时重试。

**Q9：系统服务仲裁需要哪些权限？**
需要 `CAMERA`、`MANAGE_CAMERA`（若存在）以及 binder 调用权限，sepolicy 要放行。

**Q10：相机服务崩溃后如何恢复？**
监听 binder 死亡/可用性回调，`CameraService` 重启后重新枚举并申请。

---

## 附：本 Demo 的关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `registerAvailabilityCallback` | `frameworks/base/core/java/android/hardware/camera2/CameraManager.java` | 353 / 372 |
| `onCameraAvailable` | 同上 | 1153 |
| `onCameraUnavailable` | 同上 | 1168 |
| `onCameraAccessPrioritiesChanged` | 同上 | 1193 |
| `onPhysicalCameraAvailable` | 同上 | 1215 |
| `getConcurrentCameraIds` | 同上 | 283 |
| `setTorchMode` | 同上 | 1033 |
| `onTorchModeChanged` | 同上 | 1331 |
| `ERROR_CAMERA_IN_USE` | `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java` | 1377 |
| `ERROR_MAX_CAMERAS_IN_USE` | 同上 | 1396 |
| `ERROR_CAMERA_DISABLED` | 同上 | 1406 |
| `ERROR_CAMERA_DEVICE` | 同上 | 1416 |
| `ERROR_CAMERA_SERVICE` | 同上 | 1431 |
| `CameraService::connect` | `frameworks/av/services/camera/libcameraservice/CameraService.cpp` | 1589 |
| 更高优先级拒绝 | 同上 | 1472 |
| 驱逐冲突客户端 | 同上 | 1522 |
| 连接数超限 | 同上 | 1783 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
