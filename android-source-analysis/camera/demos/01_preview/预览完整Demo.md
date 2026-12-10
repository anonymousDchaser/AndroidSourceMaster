# Camera2 预览完整 Demo（Demo 01）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/core/java/android/hardware/camera2/CameraManager.java`、`CameraDevice.java`、`CameraCaptureSession.java`、`frameworks/base/core/java/android/view/SurfaceView.java`、`TextureView.java`。
> 一句话摘要：预览的本质是「把相机 HAL 的一路输出 Surface 接到显示控件的 BufferQueue 上」，Camera2 只负责建会话和下重复请求，真正的帧搬运由 BufferQueue 与 HWC 完成。

---

## 1. 场景与需求

### 1.1 业务场景

车载场景的预览有三类典型诉求：

| 场景 | 关键指标 | 特殊约束 |
|---|---|---|
| 倒车影像 | 首帧 < 500ms，端到端延迟 < 100ms | 倒挡触发即开，不能等用户点 App |
| DVR 实时预览 | 720p/1080p@30fps 稳定 | 与录像并发，长时间运行不泄漏 |
| 座舱/乘客监控 | 低功耗、可后台 | 多用户、多屏、权限受控 |

本 Demo 先给一个**最小可用、可长期运行**的 Camera2 预览骨架，后续 Demo 02~12 都在这个骨架上扩展。

### 1.2 功能需求

1. 枚举相机，优先选择后摄（车载通常只有后摄/外摄）。
2. 用 `SurfaceView` 显示预览；同时给出 `TextureView` 方案与选型依据。
3. 打开/关闭相机、会话、请求的完整生命周期，Activity 前后台切换不泄漏。
4. 相机被占用、热插拔、权限拒绝时有明确回调与恢复路径。
5. 所有行为受属性开关控制，可一键回退到「不打开相机」。

### 1.3 非功能需求

- 预览线程与 UI 线程分离，回调统一投递到 `HandlerThread`。
- 不在主线程做 `openCamera`、`createCaptureSession` 等耗时调用。
- 退出时按「请求 → 会话 → 设备 → 线程」的顺序释放，避免 `CameraService` 侧残留 client。

---

## 2. AOSP 原生实现全景

### 2.1 五层链路

```mermaid
graph TD
    APP["预览 App 与 SurfaceView"]
    C2["Camera2 Java API"]
    CS["CameraService 与 cameraserver"]
    PM["CameraProviderManager"]
    HAL["Camera HAL Provider HIDL 2.6"]
    DRV["内核驱动与 ISP"]
    APP -->|openCamera 与 createCaptureSession| C2
    C2 -->|Binder| CS
    CS --> PM
    PM -->|HIDL 调用| HAL
    HAL --> DRV
    HAL -->|processCaptureResult 回帧| CS
    CS -->|BufferQueue| APP
```

**评述**：预览帧不是「Camera2 把图像推给 View」，而是 HAL 把 buffer 归还到 `Camera3OutputStream`，后者 `queueBufferToConsumer` 到 `SurfaceView` 的 `BufferQueue`，显示合成再由 SurfaceFlinger/HWC 完成。Camera2 的 `setRepeatingRequest` 只是让 HAL 持续出帧的「请求节拍器」。

### 2.2 关键对象与职责

| 对象 | 创建者 | 职责 | 关键锚点 |
|---|---|---|---|
| `CameraManager` | App | 枚举相机、打开设备、监听可用性 | `CameraManager.java:216`、`:825`、`:353` |
| `CameraDevice` | `CameraManager.openCamera` 回调 | 代表一个相机设备，创建会话与请求 | `CameraDevice.java:243`、`:1211` |
| `CameraCaptureSession` | `CameraDevice.createCaptureSession` 回调 | 管理一组输出 Surface 与请求队列 | `CameraCaptureSession.java:363`、`:601` |
| `CaptureRequest` | `CameraDevice.createCaptureRequest` | 一次/重复采集的参数包 | `CaptureRequest.java:1369`、`:1598` |
| `Surface` | `SurfaceView`/`TextureView`/`ImageReader` | 帧的消费端 | `SurfaceView.java:302` |

### 2.3 打开相机的原生时序

```mermaid
sequenceDiagram
    participant App as 预览App
    participant CM as CameraManager
    participant CS as CameraService
    participant HAL as CameraHAL
    App->>CM: getCameraIdList
    CM-->>App: 相机ID列表
    App->>CM: getCameraCharacteristics
    CM-->>App: 能力与朝向
    App->>CM: openCamera
    CM->>CS: connect
    CS->>HAL: open 与 configureStreams
    HAL-->>CS: 会话就绪
    CS-->>App: StateCallback.onOpened
    App->>App: createCaptureSession
    App->>App: createCaptureRequest TEMPLATE_PREVIEW
    App->>App: setRepeatingRequest
    HAL-->>App: 持续出帧到 Surface
```

### 2.4 为什么预览要用重复请求

`setRepeatingRequest`（`CameraCaptureSession.java:601`）把一份 `CaptureRequest` 交给 HAL，HAL 在每个 VSync/曝光周期自动复用，直到 `stopRepeating` 或会话关闭。这样 App 不需要每帧调 Binder，避免了 30fps 下每秒 30 次跨进程往返。原生注释也明确「重复请求会持续采集，直到被停止」。

---

## 3. 原生能力边界

### 3.1 原生已经支持

- 相机枚举、能力查询、热插拔回调（`registerAvailabilityCallback`，`CameraManager.java:353`）。
- 多输出 Surface（预览 + 录像 + ImageReader）在同一会话内并发。
- 自动对焦/曝光/白平衡的连续模式（`CONTROL_AF_MODE_CONTINUOUS_VIDEO` 等）。
- 前后台切换时的设备关闭与重开。

### 3.2 原生不负责

| 需求 | 原生边界 | 本 Demo 的处理 |
|---|---|---|
| 倒挡自动拉起 | Camera2 不感知车辆信号 | 由系统服务监听倒挡，再启动本 Activity |
| 预览方向 | 只给 `SENSOR_ORIENTATION`，不自动旋转 | App 按屏幕方向设置 `Display` 旋转或 `TextureView` 矩阵 |
| 多屏显示 | 由 WMS/DisplayManager 决定 | 指定 `ActivityOptions.setLaunchDisplayId` |
| 长时间后台预览 | Android 对后台相机有前台服务限制 | 用 `FOREGROUND_SERVICE_CAMERA` 前台服务承载 |

### 3.3 本基线差异

| 项 | 社区 AOSP | 本基线 |
|---|---|---|
| Camera HAL | AIDL 接口已提供，厂商需自行实现 | manifest 声明 HIDL `2.6` 的 `internal/1`，产品构建的是 HIDL 厂商实现 |
| 厂商 HAL | 参考实现 `hardware/interfaces/camera/provider/aidl/default` | 本基线使用 MTK `mtkcam3` 的 HIDL provider |
| 并发相机 | AIDL 接口支持 | 需以 HAL 的 `getConcurrentStreamingCameraIds` 为准 |

> HAL 版本只影响「谁能被枚举出来」，不影响 App 侧 Camera2 代码；App 不需要为 HIDL/AIDL 改一行。

---

## 4. 方案选型

### 4.1 SurfaceView vs TextureView

| 维度 | SurfaceView | TextureView |
|---|---|---|
| 渲染路径 | 独立 Surface，直接进 SurfaceFlinger | 作为普通 View 纹理，参与 View 绘制 |
| 延迟 | 低，少一次 GPU 合成 | 高 1~2 帧 |
| 动画/变换 | 不支持 View 动画、圆角、透明度 | 支持缩放、旋转、圆角、alpha |
| 内存 | 省 | 多一份纹理 |
| 车载推荐 | **倒车、DVR 预览优先** | 需要 UI 动效/异形裁剪时 |

结论：车载预览默认 `SurfaceView`；只有需要「预览画面做旋转动画/圆角/叠加特效」时才用 `TextureView`。

### 4.2 会话创建方式

| 方式 | API | 适用 |
|---|---|---|
| `createCaptureSession(List<Surface>, ...)` | `CameraDevice.java:243` | 兼容老版本，Demo 使用 |
| `createCaptureSession(SessionConfiguration)` | Android 9+ | 需要设置执行器、输入配置、并发相机时 |
| `createReprocessCaptureSession` | Android 9+ | 拍照后重处理 |

### 4.3 线程模型

| 方案 | 优点 | 风险 |
|---|---|---|
| 主线程回调 | 代码简单 | 阻塞 UI，ANR |
| 单独 `HandlerThread` | 回调串行、易释放 | 需保证 `quitSafely` |
| 线程池 | 吞吐高 | 回调乱序，会话状态难保证 |

Demo 选单独 `HandlerThread`：Camera2 的回调本身要求串行，单线程最稳。

---

## 5. 完整实现

### 5.1 工程结构

```text
CameraPreviewDemo/
  Android.bp
  AndroidManifest.xml
  src/com/demo/camera/preview/
    PreviewActivity.java
    PreviewController.java
    DemoFlags.java
```

### 5.2 DemoFlags：属性开关

```java
// src/com/demo/camera/preview/DemoFlags.java
package com.demo.camera.preview;

import android.os.SystemProperties;
import android.provider.Settings;
import android.content.Context;

/** 所有 Camera Demo 的统一开关；默认开启，便于现场一键回退。 */
public final class DemoFlags {
    public static final String PROP_PREVIEW = "persist.sys.camera.demo.preview.enabled";
    public static final String SETTING_PREVIEW = "camera_demo_preview_enabled";

    private DemoFlags() {}

    public static boolean previewEnabled(Context ctx) {
        // 系统属性优先；读不到时回落到 Settings.Global
        boolean def = Settings.Global.getInt(ctx.getContentResolver(), SETTING_PREVIEW, 1) == 1;
        return SystemProperties.getBoolean(PROP_PREVIEW, def);
    }
}
```

属性权限（system 分区）：

```text
# system/etc/selinux/.../property_contexts
persist.sys.camera.demo.  u:object_r:system_prop:s0 exact string
```

现场回退：

```bash
adb root
adb shell setprop persist.sys.camera.demo.preview.enabled false
adb shell settings put global camera_demo_preview_enabled 0
```

### 5.3 PreviewActivity：权限与生命周期

```java
// src/com/demo/camera/preview/PreviewActivity.java
package com.demo.camera.preview;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.view.SurfaceView;
import android.view.WindowManager;
import android.widget.FrameLayout;

public final class PreviewActivity extends Activity {
    private static final int REQ_CAMERA = 1001;
    private SurfaceView mSurfaceView;
    private PreviewController mController;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        // 车载预览常驻：保持屏幕常亮，避免熄屏导致 Surface 被销毁
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        FrameLayout root = new FrameLayout(this);
        mSurfaceView = new SurfaceView(this);
        root.addView(mSurfaceView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));
        setContentView(root);

        mController = new PreviewController(this, mSurfaceView);
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, REQ_CAMERA);
        }
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        super.onRequestPermissionsResult(code, perms, results);
        if (code == REQ_CAMERA && results.length > 0
                && results[0] == PackageManager.PERMISSION_GRANTED) {
            mController.start();
        } else {
            finish(); // 车机通常由系统授权，走到这里说明配置有问题
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        mController.start();
    }

    @Override
    protected void onPause() {
        mController.stop();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        mController.stop();
        super.onDestroy();
    }
}
```

### 5.4 PreviewController：完整预览控制器

```java
// src/com/demo/camera/preview/PreviewController.java
package com.demo.camera.preview;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.graphics.ImageFormat;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Log;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;

import java.util.Collections;

/**
 * 最小可用预览控制器。
 * 生命周期：start -> surfaceCreated -> openCamera -> onOpened -> createSession
 *          -> onConfigured -> setRepeatingRequest -> stop
 */
public final class PreviewController implements SurfaceHolder.Callback {
    private static final String TAG = "CameraDemoPreview";
    private final Context mContext;
    private final SurfaceView mSurfaceView;

    private HandlerThread mThread;
    private Handler mHandler;
    private CameraManager mCameraManager;
    private CameraDevice mCameraDevice;
    private CameraCaptureSession mSession;
    private CaptureRequest.Builder mBuilder;
    private String mCameraId;
    private boolean mStarted;

    public PreviewController(Context context, SurfaceView surfaceView) {
        mContext = context.getApplicationContext();
        mSurfaceView = surfaceView;
        mSurfaceView.getHolder().addCallback(this); // SurfaceView.java:302
    }

    public void start() {
        if (mStarted) return;
        if (!DemoFlags.previewEnabled(mContext)) {
            Log.i(TAG, "preview disabled by property");
            return;
        }
        if (mContext.checkSelfPermission(Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            Log.w(TAG, "no CAMERA permission");
            return;
        }
        mStarted = true;
        mThread = new HandlerThread("CameraPreview");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mCameraManager = (CameraManager) mContext.getSystemService(Context.CAMERA_SERVICE);
        try {
            mCameraManager.registerAvailabilityCallback(mAvailability, mHandler); // :353
        } catch (RuntimeException e) {
            Log.e(TAG, "registerAvailabilityCallback failed", e);
        }
        if (mSurfaceView.getHolder().getSurface().isValid()) {
            openCamera();
        }
    }

    public void stop() {
        if (!mStarted) return;
        mStarted = false;
        closeSession();
        closeDevice();
        if (mCameraManager != null) {
            try {
                mCameraManager.unregisterAvailabilityCallback(mAvailability);
            } catch (RuntimeException ignored) { }
        }
        if (mThread != null) {
            mThread.quitSafely();
            try { mThread.join(1000); } catch (InterruptedException ignored) { }
            mThread = null;
            mHandler = null;
        }
    }

    // ---------- Surface 生命周期 ----------

    @Override
    public void surfaceCreated(SurfaceHolder holder) {
        if (mStarted) openCamera();
    }

    @Override
    public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
        // 分辨率变化不需要重建会话；Camera2 会按 Surface 尺寸出帧
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        // Surface 没了就必须关会话，否则 HAL 会持续往无效 BufferQueue 写
        closeSession();
    }

    // ---------- 打开相机 ----------

    private void openCamera() {
        if (mCameraDevice != null || mCameraManager == null) return;
        try {
            mCameraId = pickCameraId();
            if (mCameraId == null) {
                Log.e(TAG, "no camera available");
                return;
            }
            mCameraManager.openCamera(mCameraId, mStateCallback, mHandler); // :825
        } catch (CameraAccessException | SecurityException e) {
            Log.e(TAG, "openCamera failed", e);
        }
    }

    private String pickCameraId() throws CameraAccessException {
        String[] ids = mCameraManager.getCameraIdList(); // :216
        String fallback = null;
        for (String id : ids) {
            CameraCharacteristics c = mCameraManager.getCameraCharacteristics(id); // :567
            Integer facing = c.get(CameraCharacteristics.LENS_FACING); // :1604
            if (facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) {
                return id;
            }
            if (fallback == null) fallback = id;
        }
        return fallback;
    }

    private final CameraDevice.StateCallback mStateCallback = new CameraDevice.StateCallback() {
        @Override
        public void onOpened(CameraDevice camera) { // :1452
            mCameraDevice = camera;
            createSession();
        }

        @Override
        public void onDisconnected(CameraDevice camera) { // :1497
            Log.w(TAG, "camera disconnected");
            camera.close();
            mCameraDevice = null;
        }

        @Override
        public void onError(CameraDevice camera, int error) { // :1526
            Log.e(TAG, "camera error=" + error);
            camera.close();
            mCameraDevice = null;
        }
    };

    // ---------- 创建会话与重复请求 ----------

    private void createSession() {
        Surface surface = mSurfaceView.getHolder().getSurface();
        if (surface == null || !surface.isValid()) {
            Log.e(TAG, "surface invalid");
            return;
        }
        try {
            mBuilder = mCameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW); // :1211
            mBuilder.addTarget(surface);
            mBuilder.set(CaptureRequest.CONTROL_AF_MODE,
                    CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO); // :1598
            mBuilder.set(CaptureRequest.CONTROL_AE_MODE,
                    CaptureRequest.CONTROL_AE_MODE_ON); // :1369

            mCameraDevice.createCaptureSession(Collections.singletonList(surface), // :243
                    new CameraCaptureSession.StateCallback() {
                        @Override
                        public void onConfigured(CameraCaptureSession session) {
                            mSession = session;
                            try {
                                session.setRepeatingRequest(mBuilder.build(), null, mHandler); // :601
                                Log.i(TAG, "preview started, camera=" + mCameraId);
                            } catch (CameraAccessException e) {
                                Log.e(TAG, "setRepeatingRequest failed", e);
                            }
                        }

                        @Override
                        public void onConfigureFailed(CameraCaptureSession session) {
                            Log.e(TAG, "session configure failed");
                        }
                    }, mHandler);
        } catch (CameraAccessException e) {
            Log.e(TAG, "createCaptureSession failed", e);
        }
    }

    private void closeSession() {
        if (mSession != null) {
            try { mSession.stopRepeating(); } catch (CameraAccessException ignored) { }
            mSession.close();
            mSession = null;
        }
    }

    private void closeDevice() {
        if (mCameraDevice != null) {
            mCameraDevice.close();
            mCameraDevice = null;
        }
    }

    private final CameraManager.AvailabilityCallback mAvailability =
            new CameraManager.AvailabilityCallback() {
        @Override
        public void onCameraAvailable(String cameraId) { // :1153
            Log.i(TAG, "camera available " + cameraId);
            if (mStarted && cameraId.equals(mCameraId) && mCameraDevice == null) {
                openCamera();
            }
        }

        @Override
        public void onCameraUnavailable(String cameraId) { // :1168
            Log.w(TAG, "camera unavailable " + cameraId);
        }
    };
}
```

### 5.5 TextureView 方案

`TextureView` 把预览作为 View 纹理参与合成，代码差异只在「Surface 来源」：

```java
// TextureView.java:848 setSurfaceTexture / :898 setSurfaceTextureListener
mTextureView.setSurfaceTextureListener(new TextureView.SurfaceTextureListener() {
    @Override
    public void onSurfaceTextureAvailable(SurfaceTexture st, int w, int h) {
        mSurface = new Surface(st);       // 用 SurfaceTexture 构造 Surface
        openCamera();
    }

    @Override
    public void onSurfaceTextureSizeChanged(SurfaceTexture st, int w, int h) { }

    @Override
    public boolean onSurfaceTextureDestroyed(SurfaceTexture st) {
        closeSession();
        mSurface.release();
        mSurface = null;
        return true;                      // true 表示由 App 释放
    }

    @Override
    public void onSurfaceTextureUpdated(SurfaceTexture st) { }
});
```

> 注意：`TextureView` 在 `onSurfaceTextureDestroyed` 返回 `true` 时，框架不再接管 `SurfaceTexture`，必须自己 `release`，否则会泄漏图形缓冲。

### 5.6 AndroidManifest

```xml
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.demo.camera.preview">
    <uses-permission android:name="android.permission.CAMERA"/>
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE"/>
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE_CAMERA"/>
    <uses-feature android:name="android.hardware.camera.any" android:required="true"/>

    <application android:label="CameraPreviewDemo" android:persistent="false">
        <activity android:name=".PreviewActivity"
            android:exported="true"
            android:screenOrientation="landscape">
            <intent-filter>
                <action android:name="android.intent.action.MAIN"/>
                <category android:name="android.intent.category.LAUNCHER"/>
            </intent-filter>
        </activity>
    </application>
</manifest>
```

### 5.7 关键设计说明

1. **`surfaceCreated` 与 `start` 的先后**：两者都可能先到。`start` 里检查 `isValid`，`surfaceCreated` 里检查 `mStarted`，避免重复打开。
2. **`surfaceDestroyed` 必须关会话**：否则 HAL 继续往已销毁的 BufferQueue 写，轻则报错刷屏，重则 HAL 卡死。
3. **回调线程唯一**：`openCamera`、`createCaptureSession`、`setRepeatingRequest` 全部投到同一个 `HandlerThread`，保证状态机串行。
4. **释放顺序**：`stopRepeating → session.close → device.close → thread.quitSafely`，与 CameraService 的 client 生命周期一致。
5. **可用性回调**：相机被别的进程抢走后 `onCameraUnavailable`，释放后 `onCameraAvailable` 再重开；这是车载多应用争抢相机的兜底。

---

## 6. 集成编译

### 6.1 平台内编译（Android.bp）

```python
// Android.bp
android_app {
    name: "CameraPreviewDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,          // 使用 SystemProperties 等隐藏 API
    certificate: "platform",
    privileged: true,
    product_specific: true,
    optimize: { enabled: false },
}
```

```bash
source build/envsetup.sh
lunch <目标产品>-userdebug
mmm packages/apps/CameraPreviewDemo -j$(nproc)
adb root && adb remount
adb push $OUT/product/priv-app/CameraPreviewDemo/CameraPreviewDemo.apk /product/priv-app/CameraPreviewDemo/
adb shell stop && adb shell start
```

### 6.2 Android Studio 独立编译

`build.gradle` 只依赖公开 API；`SystemProperties` 需要反射或改为 `Settings.Global`：

```gradle
android {
    compileSdk 33
    defaultConfig { minSdk 30 targetSdk 33 }
}
dependencies { implementation "androidx.annotation:annotation:1.6.0" }
```

---

## 7. 验证方法

### 7.1 基础验证

```bash
# 1. 相机是否被枚举
adb shell dumpsys media.camera | grep -E "Camera ID|Device [0-9]+|Number of camera devices"

# 2. 当前 client 是否连上
adb shell dumpsys media.camera | grep -A5 "Active Camera Clients"

# 3. 预览是否真的出帧
adb shell dumpsys media.camera | grep -E "Stream|frameCount|requestCount"

# 4. Surface 是否在合成
adb shell dumpsys SurfaceFlinger --list | grep -i CameraPreviewDemo

# 5. 日志
adb logcat -s CameraDemoPreview CameraService Camera2Client Camera3-Device
```

### 7.2 预期现象

| 检查项 | 正常表现 |
|---|---|
| `dumpsys media.camera` | 出现目标 camera ID，client 状态为 active |
| logcat | `preview started, camera=0`，无 `onError` |
| 画面 | 预览流畅，无黑屏/花屏 |
| 退出 App | `Active Camera Clients` 中对应 client 消失 |
| 属性关 | 日志出现 `preview disabled by property`，相机不被打开 |

### 7.3 压力验证

```bash
# 连续 200 次前后台切换，观察是否泄漏 client / fd
for i in $(seq 1 200); do
  adb shell input keyevent KEYCODE_HOME
  adb shell am start -n com.demo.camera.preview/.PreviewActivity
done
adb shell dumpsys media.camera | grep -c "Camera ID"
adb shell ls /proc/$(adb shell pidof com.demo.camera.preview)/fd | wc -l
```

---

## 8. 排错表

| 现象 | 可能原因 | 定位 | 处理 |
|---|---|---|---|
| `SecurityException` | 没授 CAMERA 权限 | logcat 关键字 `Permission Denial` | 系统预置授权或运行时申请 |
| `openCamera failed 0x80000000` | 相机被占用/HAL 未就绪 | `dumpsys media.camera` 看 Active Clients | 关掉占用进程，等 `onCameraAvailable` |
| `session configure failed` | Surface 无效或格式不支持 | 检查 `surface.isValid()`、分辨率 | 等 `surfaceCreated` 再建会话 |
| 黑屏但有日志 | Surface 尺寸为 0 / BufferQueue 未连 | `dumpsys SurfaceFlinger --list` | 确认 View 已布局，或换 `TextureView` |
| 画面拉伸 | 预览尺寸与 View 比例不一致 | 对比 `SCALER_STREAM_CONFIGURATION_MAP` | 用 `Matrix` 做 center-crop |
| 切后台再回来黑屏 | `surfaceDestroyed` 没关会话/没重建 | 看 `onCameraAvailable` 是否触发 | 按本 Demo 的顺序关闭并重开 |
| 多次进出后打不开 | client 泄漏 | `dumpsys media.camera` 看残留 client | 检查 `stop()` 是否被调用 |

---

## 9. 风险回退

| 风险 | 影响 | 回退/缓解 |
|---|---|---|
| 相机被长时间占用 | 其他 ADAS/DVR 功能拿不到相机 | 属性开关关闭预览；空闲 30s 自动关 |
| HAL 卡死 | 预览黑屏、CameraService 无响应 | 看门狗：连续 N 秒无帧则 `close` 重开 |
| 功耗高 | 车机熄屏后仍出帧 | 监听熄屏广播，主动 `stop` |
| 属性误关 | 预览功能整体不可用 | `setprop` 改回 true，无需重启 |

紧急回退：

```bash
adb shell setprop persist.sys.camera.demo.preview.enabled false
adb shell am force-stop com.demo.camera.preview
```

---

## 10. 延伸问答

**Q1：为什么 `setRepeatingRequest` 之后不需要每帧再调？**
A：重复请求由 HAL 在每个采集周期复用，Binder 只在建立/停止时往返一次；`CameraCaptureSession.java:601` 的方法注释明确「持续采集直到 stopRepeating/会话关闭」。

**Q2：`SurfaceView` 和 `TextureView` 的延迟差在哪？**
A：`SurfaceView` 的 Surface 直接进 SurfaceFlinger 合成，App 进程不参与；`TextureView` 先作为纹理进 App 的 RenderThread，再多一次 GPU 采样/合成，通常多 1~2 帧。

**Q3：`surfaceDestroyed` 为什么必须关会话？**
A：会话的输出 Surface 已失效，HAL 继续 `queueBuffer` 会失败并可能卡住 pipeline；CameraService 侧的 stream 也需要 `configureStreams` 重新建立。

**Q4：相机被抢走后怎么恢复？**
A：`CameraManager.AvailabilityCallback.onCameraUnavailable`（`:1168`）先收到；对方释放后 `onCameraAvailable`（`:1153`）再回调，本 Demo 在这里重开。

**Q5：预览分辨率怎么选？**
A：从 `CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP` 取 `getOutputSizes(SurfaceTexture.class)`，选不超过 View 尺寸且最接近的一档；车载优先 1280x720。

**Q6：为什么回调要放同一个 HandlerThread？**
A：Camera2 的 open/session/request 状态机要求串行；多线程回调会出现「会话还没 configured 就 setRepeatingRequest」的竞态。

**Q7：预览能不能和录像共用一路流？**
A：不能直接共用 `Surface`，但可以共用同一个 `CameraCaptureSession`，把预览 Surface 和录像 Surface 一起传给 `createCaptureSession`，由 HAL 分流。

**Q8：`FLAG_KEEP_SCREEN_ON` 够不够防止熄屏？**
A：只防本 Activity 前台时熄屏；系统级 DVR 还要拿 `WakeLock` 或由车机电源策略保活，且要受 `FOREGROUND_SERVICE_CAMERA` 约束。

**Q9：多屏场景怎么让预览上副屏？**
A：`ActivityOptions.setLaunchDisplayId(displayId)` 启动 Activity；Surface 会跟随 Activity 所在 Display 合成。

**Q10：怎么确认帧真的到了 App 而不是只停在 HAL？**
A：在 `SurfaceHolder.Callback2` 里用 `registerFrameCommitCallback`（API 29+）或抓 `dumpsys SurfaceFlinger --latency <layer>` 看帧时间戳。

---

## 附：与后续 Demo 的衔接

- 拍照：在同一个会话里增加 `ImageReader` 输出（Demo 02）。
- 录像：增加 `MediaRecorder.getSurface()` 或 `MediaCodec.createInputSurface()`（Demo 03、06）。
- 多摄：`getCameraIdList` 里选逻辑相机，切物理 id（Demo 04）。
- CPU 优化：预览格式、请求帧率、日志与拷贝路径（Demo 11）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
