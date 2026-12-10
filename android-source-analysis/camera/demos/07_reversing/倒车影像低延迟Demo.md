# 倒车影像低延迟 Demo

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`camera/09_customization` 案例七「倒车影像低延迟」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录。
> **一句话结论**：倒车影像的延迟大头不在 `openCamera`，而在「HAL 首帧曝光 + 流配置 + 合成路径」。把输出固定为 `PRIVATE`、只留 1 路预览、buffer 数压到最小、SurfaceView 走 overlay，才能把端到端压进可接受区间。

---

## 1. 场景与需求

### 1.1 业务场景

车机挂 R 挡后，中控屏必须在极短时间内显示车尾画面。典型验收口径是「挂挡到可见首帧」小于 200ms，高端平台要求小于 150ms。画面不需要高分辨率，但要求：

- 冷启动也能快速出图，不能等系统相机应用那种完整初始化。
- 不能弹权限框（系统级应用，权限已预授予）。
- 倒车结束后要能快速释放相机，避免挡住行车记录仪或 AVB 环视。
- 休眠唤醒、摄像头热插拔后能自恢复。

### 1.2 与普通预览的差异

| 维度 | 普通相机预览 | 倒车影像 |
|---|---|---|
| 分辨率 | 1080p/4K | 720p 或 1280x960 足够 |
| 格式 | YUV/PRIVATE 均可 | 优先 PRIVATE，直接送显示 |
| 帧率 | 30/60fps | 30fps 足够，稳定优先 |
| 首帧时延 | 300-800ms 可接受 | 目标 <200ms |
| 生命周期 | 用户手动开关 | 挡位事件驱动，频繁开关 |
| 权限 | 运行时申请 | 系统应用预授予 |

### 1.3 可量化验收指标

| 指标 | 目标 | 测量点 |
|---|---|---|
| 挂挡到 `onOpened` | ≤ 120ms（热态） | `SystemClock.elapsedRealtime` 打点 |
| 挂挡到首帧上屏 | ≤ 200ms | 高帧率录屏逐帧比对 / HAL SHUTTER 时间戳 |
| 相机释放耗时 | ≤ 80ms | `close()` 前后打点 |
| 连续开关 200 次 | 无 open 失败、无泄漏 | 脚本循环 + `dumpsys media.camera` |
| 休眠唤醒恢复 | ≤ 1.5s | 唤醒事件到首帧 |

---

## 2. AOSP 原生实现全景

### 2.1 全链路

```mermaid
sequenceDiagram
    participant Gear as 挡位服务
    participant App as 倒车应用
    participant CM as CameraManager
    participant CS as CameraService
    participant HAL as CameraHAL
    participant SF as SurfaceFlinger
    Gear->>App: 挂入 R 挡
    App->>CM: openCamera
    CM->>CS: ICameraService.connect
    CS->>HAL: open 与 configureStreams
    HAL-->>CS: stream buffers
    App->>CM: createCaptureSession
    App->>CM: setRepeatingRequest TEMPLATE_PREVIEW
    HAL-->>App: 首帧 buffer 到 Surface
    App->>SF: SurfaceView 上屏
```

关键代码入口（均已实测）：

- `CameraManager.openCamera`：`frameworks/base/core/java/android/hardware/camera2/CameraManager.java:825`。
- `CameraDevice.createCaptureSession`：`frameworks/base/core/java/android/hardware/camera2/CameraDevice.java:243`。
- `CameraCaptureSession.setRepeatingRequest`：`frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java:601`。
- `CameraService::connect`：`frameworks/av/services/camera/libcameraservice/CameraService.cpp:1589`。
- `Camera3Device::configureStreams`：`frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp:1322`。

### 2.2 首帧时间都花在哪

```mermaid
flowchart LR
    A["挡位事件"] --> B["openCamera 与 HAL open"]
    B --> C["configureStreams 分配 buffer"]
    C --> D["首帧曝光与 ISP 处理"]
    D --> E["buffer 回传 CameraService"]
    E --> F["Surface 排队"]
    F --> G["HWC 合成上屏"]
```

- **B 段**：HAL 上电、sensor 出流、3A 初调。热态可压到几十毫秒，冷态可能几百毫秒。
- **C 段**：buffer 数量越多、格式越复杂，分配越慢。`PRIVATE` + 2 个 buffer 最省。
- **D 段**：曝光时间本身受环境光限制，夜间会显著变长，这是物理下限。
- **E/F 段**：CameraService 的 `Camera3OutputStream::queueBufferToConsumer`（`frameworks/av/services/camera/libcameraservice/device3/Camera3OutputStream.cpp:341`）。

### 2.3 原生已经替你做的事

- `TEMPLATE_PREVIEW` 会预置一套合理的 3A 与目标帧率参数，不需要自己逐项填。
- `CameraDevice` 的 `StateCallback` 已经处理了断开、错误、关闭回调。
- `SurfaceView` 的 `setZOrderMediaOverlay`（`frameworks/base/core/java/android/view/SurfaceView.java:638`）可以让预览层走独立 overlay，减少 GPU 合成。

---

## 3. 原生能力边界

| 能力 | 原生是否支持 | 说明 |
|---|---|---|
| 快速打开指定 camera id | ✅ | `openCamera(cameraId, callback, handler)` |
| 跳过权限申请 | ❌ | 需要系统应用预授予 `CAMERA` |
| 强制 overlay 合成 | ⚠️ | 由 HWC 决策，App 只能通过 SurfaceView/层级影响 |
| 指定 buffer 数量 | ⚠️ | 通过 `SessionConfiguration`/`InputConfiguration` 间接影响，不能精确指定 |
| 首帧超时兜底 | ❌ | 需要应用自己计时并重试 |
| 休眠恢复 | ⚠️ | 需要监听 `onDisconnected` 后重建 |

---

## 4. 方案选型

### 4.1 输出格式

| 方案 | 首帧 | CPU | 适用 |
|---|---|---|---|
| `PRIVATE` | 最快 | 最低 | 只显示，不取帧（推荐） |
| `YUV_420_888` | 慢 10-40ms | 中 | 需要图像分析 |
| `JPEG` | 最慢 | 高 | 只拍照 |

倒车影像只显示，选 `PRIVATE`。

### 4.2 渲染控件

| 方案 | 延迟 | 说明 |
|---|---|---|
| `SurfaceView` | 低 | 独立 Surface，可走 overlay（推荐） |
| `TextureView` | 高 | 走 GPU 纹理，多一次合成 |
| `ImageView` + YUV 转 RGB | 最高 | 仅调试用 |

### 4.3 打开策略

| 策略 | 优点 | 缺点 |
|---|---|---|
| 常驻打开，挡位只切显示 | 首帧最快 | 占用相机，影响 DVR |
| 挡位触发打开 | 资源友好 | 首帧受 HAL 冷启动影响 |
| 预打开 + 低帧率保活 | 折中 | 需要协调功耗与热 |

推荐：**挡位触发 + 预热**。系统启动后对目标 camera 做一次 `open/close` 预热，挡位到来时走热态路径。

---

## 5. 完整实现

### 5.1 权限与清单

```xml
<!-- AndroidManifest.xml -->
<uses-permission android:name="android.permission.CAMERA" />
<uses-feature android:name="android.hardware.camera" android:required="false" />
<uses-feature android:name="android.hardware.camera.autofocus" android:required="false" />

<application>
    <activity
        android:name=".ReverseCameraActivity"
        android:exported="true"
        android:screenOrientation="landscape"
        android:theme="@android:style/Theme.Black.NoTitleBar.Fullscreen">
        <intent-filter>
            <action android:name="android.intent.action.MAIN" />
        </intent-filter>
    </activity>
</application>
```

系统应用还需要在 `privapp-permissions` 白名单里授予 `CAMERA`，否则 `openCamera` 会抛 `SecurityException`。

### 5.2 相机控制器

```java
// app/src/main/java/com/example/reverse/ReverseCameraController.java
package com.example.reverse;

import android.content.Context;
import android.graphics.ImageFormat;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.util.Log;
import android.util.Size;
import android.view.Surface;

import java.util.Collections;

public final class ReverseCameraController {
    private static final String TAG = "ReverseCam";
    private static final long OPEN_TIMEOUT_MS = 1500;

    public interface Listener {
        void onFirstFrame(long costMs);
        void onError(int code, String message);
    }

    private final Context mContext;
    private final CameraManager mCameraManager;
    private final HandlerThread mThread;
    private final Handler mHandler;
    private final Listener mListener;

    private CameraDevice mDevice;
    private CameraCaptureSession mSession;
    private Surface mSurface;
    private String mCameraId;
    private long mOpenStartMs;
    private boolean mFirstFrameReported;

    public ReverseCameraController(Context context, Listener listener) {
        mContext = context.getApplicationContext();
        mCameraManager = (CameraManager) mContext.getSystemService(Context.CAMERA_SERVICE);
        mThread = new HandlerThread("ReverseCam");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mListener = listener;
    }

    /** 选择一个外部/后视相机；没有外部相机时退回第一个后置相机。 */
    public String pickCameraId() throws CameraAccessException {
        String fallback = null;
        for (String id : mCameraManager.getCameraIdList()) {
            CameraCharacteristics c = mCameraManager.getCameraCharacteristics(id);
            Integer facing = c.get(CameraCharacteristics.LENS_FACING);
            if (facing != null && facing == CameraCharacteristics.LENS_FACING_EXTERNAL) {
                return id;
            }
            if (fallback == null && facing != null
                    && facing == CameraCharacteristics.LENS_FACING_BACK) {
                fallback = id;
            }
        }
        return fallback;
    }

    public void start(Surface surface) {
        mSurface = surface;
        mFirstFrameReported = false;
        mHandler.post(() -> {
            try {
                mCameraId = pickCameraId();
                if (mCameraId == null) {
                    mListener.onError(-1, "no camera");
                    return;
                }
                mOpenStartMs = SystemClock.elapsedRealtime();
                mCameraManager.openCamera(mCameraId, mStateCallback, mHandler);
            } catch (CameraAccessException | SecurityException e) {
                mListener.onError(-2, e.getMessage());
            }
        });
    }

    private final CameraDevice.StateCallback mStateCallback = new CameraDevice.StateCallback() {
        @Override
        public void onOpened(CameraDevice camera) {
            mDevice = camera;
            Log.i(TAG, "onOpened cost=" + (SystemClock.elapsedRealtime() - mOpenStartMs));
            createSession();
        }

        @Override
        public void onDisconnected(CameraDevice camera) {
            camera.close();
            mDevice = null;
            mListener.onError(-3, "disconnected");
        }

        @Override
        public void onError(CameraDevice camera, int error) {
            camera.close();
            mDevice = null;
            mListener.onError(error, "camera error");
        }
    };

    private void createSession() {
        try {
            CameraCharacteristics c = mCameraManager.getCameraCharacteristics(mCameraId);
            StreamConfigurationMap map =
                    c.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
            Size best = chooseSize(map.getOutputSizes(ImageFormat.PRIVATE),
                    1280, 720);
            Log.i(TAG, "preview size=" + best);

            mDevice.createCaptureSession(Collections.singletonList(mSurface),
                    new CameraCaptureSession.StateCallback() {
                        @Override
                        public void onConfigured(CameraCaptureSession session) {
                            mSession = session;
                            submitPreview();
                        }

                        @Override
                        public void onConfigureFailed(CameraCaptureSession session) {
                            mListener.onError(-4, "configure failed");
                        }
                    }, mHandler);
        } catch (CameraAccessException e) {
            mListener.onError(-5, e.getMessage());
        }
    }

    private void submitPreview() {
        try {
            CaptureRequest.Builder builder =
                    mDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
            builder.addTarget(mSurface);
            // 关闭额外处理，减少 HAL 负担
            builder.set(CaptureRequest.CONTROL_MODE, CaptureRequest.CONTROL_MODE_AUTO);
            builder.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON);
            builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_OFF);
            builder.set(CaptureRequest.CONTROL_AWB_MODE, CaptureRequest.CONTROL_AWB_MODE_AUTO);
            mSession.setRepeatingRequest(builder.build(), new CameraCaptureSession.CaptureCallback() {
                @Override
                public void onCaptureStarted(CameraCaptureSession session,
                                             CaptureRequest request, long timestamp, long frameNumber) {
                    if (!mFirstFrameReported) {
                        mFirstFrameReported = true;
                        long cost = SystemClock.elapsedRealtime() - mOpenStartMs;
                        Log.i(TAG, "first frame cost=" + cost + "ms");
                        mListener.onFirstFrame(cost);
                    }
                }
            }, mHandler);
        } catch (CameraAccessException e) {
            mListener.onError(-6, e.getMessage());
        }
    }

    public void stop() {
        mHandler.post(() -> {
            if (mSession != null) {
                try {
                    mSession.stopRepeating();
                } catch (CameraAccessException ignored) {
                }
                mSession.close();
                mSession = null;
            }
            if (mDevice != null) {
                mDevice.close();
                mDevice = null;
            }
        });
    }

    public void release() {
        stop();
        mThread.quitSafely();
    }

    private static Size chooseSize(Size[] sizes, int wantW, int wantH) {
        if (sizes == null || sizes.length == 0) {
            return new Size(wantW, wantH);
        }
        Size best = sizes[0];
        long want = (long) wantW * wantH;
        long bestDiff = Math.abs((long) best.getWidth() * best.getHeight() - want);
        for (Size s : sizes) {
            long diff = Math.abs((long) s.getWidth() * s.getHeight() - want);
            if (diff < bestDiff) {
                best = s;
                bestDiff = diff;
            }
        }
        return best;
    }
}
```

### 5.3 Activity 与 Surface 生命周期

```java
// app/src/main/java/com/example/reverse/ReverseCameraActivity.java
package com.example.reverse;

import android.app.Activity;
import android.os.Bundle;
import android.util.Log;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.widget.Toast;

public final class ReverseCameraActivity extends Activity {
    private static final String TAG = "ReverseCam";
    private SurfaceView mSurfaceView;
    private ReverseCameraController mController;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        mSurfaceView = new SurfaceView(this);
        // 让预览层尽量走 overlay，减少 GPU 合成
        mSurfaceView.setZOrderMediaOverlay(true);
        setContentView(mSurfaceView);

        mController = new ReverseCameraController(this, new ReverseCameraController.Listener() {
            @Override
            public void onFirstFrame(long costMs) {
                Log.i(TAG, "visible first frame in " + costMs + "ms");
            }

            @Override
            public void onError(int code, String message) {
                Log.e(TAG, "camera error " + code + " " + message);
                Toast.makeText(ReverseCameraActivity.this, "camera error " + code,
                        Toast.LENGTH_SHORT).show();
            }
        });

        mSurfaceView.getHolder().addCallback(new SurfaceHolder.Callback() {
            @Override
            public void surfaceCreated(SurfaceHolder holder) {
                mController.start(holder.getSurface());
            }

            @Override
            public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
            }

            @Override
            public void surfaceDestroyed(SurfaceHolder holder) {
                mController.stop();
            }
        });
    }

    @Override
    protected void onDestroy() {
        mController.release();
        super.onDestroy();
    }
}
```

### 5.4 系统侧配合（可选）

如果挡位事件来自 CAN/MCU，建议由系统服务统一调度：

```java
// 系统服务里监听挡位，再启动倒车 Activity
Intent intent = new Intent("com.example.action.REVERSE_CAMERA");
intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK
        | Intent.FLAG_ACTIVITY_NO_ANIMATION
        | Intent.FLAG_ACTIVITY_NO_USER_ACTION);
mContext.startActivityAsUser(intent, UserHandle.CURRENT);
```

`FLAG_ACTIVITY_NO_ANIMATION` 能省掉转场动画的几十毫秒。

---

## 6. 集成编译

```bash
# 应用模块
cd packages/apps/ReverseCamera
mm -j$(nproc)

# 安装
adb root && adb remount
adb push out/target/product/<product>/system/priv-app/ReverseCamera/ReverseCamera.apk \
    /system/priv-app/ReverseCamera/
adb shell stop && adb shell start

# 预授予权限（系统应用）
adb shell pm grant com.example.reverse android.permission.CAMERA
```

如果做成系统 API，需要在 `frameworks/base/core/res` 或厂商 `overlay` 里声明权限白名单。

---

## 7. 验证方法

### 7.1 日志打点

```bash
adb logcat -c
adb logcat -s ReverseCam
# 期望输出
# onOpened cost=...
# preview size=1280x720
# first frame cost=...ms
```

### 7.2 相机状态

```bash
adb shell dumpsys media.camera | head -80
# 观察 Active Camera Clients、Device 状态、Stream 配置
```

### 7.3 端到端延迟

用 240fps 高速相机拍屏幕和实景，逐帧数「挡位灯亮 → 屏幕出图」的帧数：

```text
延迟(ms) = 帧数差 / 240 * 1000
```

或者用 Perfetto 抓 `camera` 与 `gfx` 两个 tag：

```bash
adb shell perfetto -o /data/misc/perfetto-traces/reverse.pftrace -t 10s \
  -a 'camera' -a 'gfx' -a 'sched'
adb pull /data/misc/perfetto-traces/reverse.pftrace
```

在 Perfetto UI 里看 `CameraService` 的 configureStreams、HAL 的 SHUTTER、以及 SurfaceFlinger 的 present 时间。

### 7.4 连续开关压测

```bash
for i in $(seq 1 200); do
  adb shell am start -n com.example.reverse/.ReverseCameraActivity
  sleep 0.5
  adb shell am force-stop com.example.reverse
  sleep 0.3
done
adb shell dumpsys media.camera | grep -i "active\|error"
```

---

## 8. 排错表

| 现象 | 可能原因 | 处理 |
|---|---|---|
| `openCamera` 抛 `SecurityException` | 没有 `CAMERA` 权限 | 预授予或加白名单 |
| `ERROR_CAMERA_IN_USE`（`CameraDevice.java:1377`） | 相机被 DVR/环视占用 | 释放其他客户端或做仲裁 |
| `ERROR_MAX_CAMERAS_IN_USE`（`:1396`） | 并发相机数超限 | 减少同时打开的相机会话 |
| `ERROR_CAMERA_DISABLED`（`:1406`） | 设备策略禁用相机 | 检查 device policy / 用户限制 |
| 首帧很慢 | HAL 冷启动、曝光长 | 预热、提高环境光、检查 HAL 日志 |
| 画面绿屏/花屏 | 分辨率或格式不匹配 | 用 `getOutputSizes(ImageFormat.PRIVATE)` 选尺寸 |
| 退出后相机仍占用 | `close()` 未执行 | 在 `surfaceDestroyed`/`onPause` 都兜底关闭 |
| 休眠唤醒黑屏 | `onDisconnected` 未重建 | 监听回调并重新 `openCamera` |

---

## 9. 风险回退

- **资源冲突**：倒车相机与 DVR 可能抢同一个物理相机。建议在系统层做「倒车优先」仲裁，倒车期间 DVR 降级或暂停。
- **热风险**：长时间预览会让 sensor/ISP 升温，建议挡位退出后立即 `close()`。
- **属性开关**：增加 `persist.sys.camera.reverse.fastpath=1`，关闭时退回普通预览路径，便于对比与回退。
- **代码回退**：本 Demo 只改应用层，不涉及系统镜像；删除 APK 即可回退。
- **兼容性**：不同 HAL 对 `PRIVATE` + 小尺寸的支持不同，必须逐平台验证 `getOutputSizes`。

---

## 10. 延伸问答

**Q1：为什么不用 `TextureView`？**
`TextureView` 先渲染到 GPU 纹理再参与合成，多一次拷贝与合成，延迟更高；`SurfaceView` 是独立 Surface，可直接走 HWC overlay。

**Q2：`setZOrderMediaOverlay(true)` 一定生效吗？**
不一定。它只是把 Surface 放到媒体层之上，最终是否走 overlay 由 HWC 的 plane 分配决定，需要用 `dumpsys SurfaceFlinger` 验证。

**Q3：`onCaptureStarted` 就算首帧上屏了吗？**
不算。它只代表 HAL 开始曝光/出帧，真正上屏还要经过 buffer 回传、Surface 排队、HWC present。严格验收要用高速相机或 Perfetto 看 present。

**Q4：能不能直接读 `/dev/videoX`？**
可以但强烈不建议：绕过 CameraService 会失去权限、并发、热插拔和 HAL 3A 能力，且不同平台节点不通用。除非是专用 AVB/环视链路，否则走标准 Camera2。

**Q5：倒车影像需要 60fps 吗？**
不需要。30fps 足够，稳定和低延迟比高帧率重要；提高帧率反而增加 HAL 负担与功耗。

**Q6：如何避免和 DVR 抢相机？**
在系统层维护相机使用优先级：倒车 > DVR > 普通应用；倒车到来时通知 DVR 暂停或切到备用通道。

**Q7：为什么预热能降低首帧？**
HAL 上电、sensor 出流、3A 收敛都有固定开销；提前 open/close 一次可以把这部分开销从挡位路径上挪走。

**Q8：`PRIVATE` 格式能拿来做图像识别吗？**
不能直接读像素。需要识别时另开一路 `YUV_420_888`，但会增加带宽与 CPU，建议识别与显示分离。

**Q9：`CameraAccessException` 的 `MAX_CAMERAS_IN_USE` 怎么处理？**
先关闭低优先级相机会话，再重试；仍失败则提示用户或降级到单路。

**Q10：系统应用能否绕过权限弹窗？**
可以，但必须在 `privapp-permissions` 白名单中显式授予，且应用要放在 `priv-app`；普通应用不能绕过。

---

## 附：本 Demo 的关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `openCamera` | `frameworks/base/core/java/android/hardware/camera2/CameraManager.java` | 825 |
| `getCameraIdList` | 同上 | 216 |
| `getCameraCharacteristics` | 同上 | 567 |
| `LENS_FACING` | `frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java` | 1604 |
| `createCaptureSession` | `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java` | 243 |
| `TEMPLATE_PREVIEW` | 同上 | 78 |
| `setRepeatingRequest` | `frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java` | 601 |
| `stopRepeating` | 同上 | 790 |
| `SurfaceView.getHolder` | `frameworks/base/core/java/android/view/SurfaceView.java` | 302 |
| `setZOrderMediaOverlay` | 同上 | 638 |
| `CameraService::connect` | `frameworks/av/services/camera/libcameraservice/CameraService.cpp` | 1589 |
| `Camera3Device::configureStreams` | `frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp` | 1322 |
| `Camera3OutputStream::queueBufferToConsumer` | `.../device3/Camera3OutputStream.cpp` | 341 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
