# Camera2 拍照完整 Demo（Demo 02）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/core/java/android/hardware/camera2/CameraDevice.java`、`CameraCaptureSession.java`、`CaptureRequest.java`、`frameworks/base/media/java/android/media/ImageReader.java`、`MediaActionSound.java`。
> 一句话摘要：拍照 = 在已配置好的会话里提交一次 `TEMPLATE_STILL_CAPTURE` 请求，让 HAL 把 JPEG 写进 `ImageReader` 的 Surface，App 收到 `Image` 后落盘；关键在方向、质量、闪光灯和连续拍照的会话复用。

---

## 1. 场景与需求

### 1.1 车载拍照场景

| 场景 | 需求 | 约束 |
|---|---|---|
| 倒车/泊车取证 | 单张高清、带时间水印 | 抓拍快，不能阻塞预览 |
| DVR 事件抓拍 | 连续 3~5 张 | 复用会话，避免黑屏 |
| 座舱人脸/疲劳检测 | 低分辨率高频抓拍 | 不能长时间占相机 |
| 行车记录截图 | 与录像并发 | 会话里已有录像 Surface |

### 1.2 功能需求

1. 在预览会话基础上增加 JPEG 输出，拍照时预览不中断。
2. 正确处理 `SENSOR_ORIENTATION` 与屏幕旋转，输出方向正确的 JPEG。
3. 支持自动闪光、强制闪光、关闪光三种模式。
4. 支持连续拍照与连拍，单张失败不影响后续。
5. 图片落到 App 私有目录，避免存储权限与 Scoped Storage 问题。
6. 受属性开关控制，可一键关闭拍照输出。

### 1.3 非功能需求

- `ImageReader` 的 `maxImages` 只开 2，拍完立即 `close`，防止 buffer 耗尽。
- 图片编码/落盘在后台线程，不阻塞 Camera2 回调线程。
- 连续拍照复用同一个 `CameraCaptureSession`，不重建会话。

---

## 2. AOSP 原生实现全景

### 2.1 拍照链路

```mermaid
sequenceDiagram
    participant App as 拍照App
    participant Dev as CameraDevice
    participant Ses as CameraCaptureSession
    participant HAL as CameraHAL
    participant IR as ImageReader
    App->>Dev: createCaptureRequest TEMPLATE_STILL_CAPTURE
    App->>Ses: capture
    Ses->>HAL: processCaptureRequest
    HAL->>HAL: 3A 收敛与 JPEG 编码
    HAL->>IR: queueBuffer JPEG
    IR-->>App: onImageAvailable
    App->>App: acquireNextImage 落盘
    HAL-->>Ses: processCaptureResult 元数据
```

**评述**：JPEG 不是 App 自己编码的，HAL 内部完成 3A 收敛、去马赛克、YUV→JPEG。App 拿到的 `Image` 已经是压缩码流，只需要读 `Plane[0]` 落盘。

### 2.2 关键 API 与锚点

| API | 作用 | 锚点 |
|---|---|---|
| `CameraDevice.TEMPLATE_STILL_CAPTURE` | 拍照请求模板 | `CameraDevice.java:90` |
| `createCaptureSession` | 把 JPEG Surface 加进会话 | `CameraDevice.java:243` |
| `CameraCaptureSession.capture` | 提交单次请求 | `CameraCaptureSession.java:363` |
| `CameraCaptureSession.captureBurst` | 连拍 | `CameraCaptureSession.java:478` |
| `ImageReader.newInstance` | 创建 JPEG 消费者 | `ImageReader.java:137` |
| `ImageReader.getSurface` | 给相机的输出 Surface | `ImageReader.java:470` |
| `ImageReader.acquireNextImage` | 取下一张 | `ImageReader.java:618` |
| `ImageReader.acquireLatestImage` | 取最新一张并丢旧帧 | `ImageReader.java:506` |
| `CaptureRequest.JPEG_ORIENTATION` | JPEG 方向 | `CaptureRequest.java:2636` |
| `CaptureRequest.JPEG_QUALITY` | JPEG 质量 | `CaptureRequest.java:2650` |
| `CaptureRequest.FLASH_MODE` | 闪光灯模式 | `CaptureRequest.java:2515` |
| `CameraCharacteristics.SENSOR_ORIENTATION` | 传感器安装方向 | `CameraCharacteristics.java:4372` |

### 2.3 为什么拍照要单独建一个 Surface

`CameraCaptureSession` 的输出集合在创建时就固定了。拍照需要 JPEG 格式的输出，预览需要 `SurfaceView` 的 PRIVATE 输出，两者格式/用途不同，必须各自一个 `Surface`。把 JPEG Surface 提前加进会话，拍照时只提交请求，不需要重建会话，预览因此不黑屏。

---

## 3. 原生能力边界

### 3.1 原生支持

- JPEG 输出、质量、方向、闪光灯、缩略图。
- 单拍、连拍、重复请求（录像模板）。
- 3A 预捕获：`CONTROL_AE_PRECAPTURE_TRIGGER`（`CaptureRequest.java:1555`）可以让 AE 先收敛再拍。
- 拍照回调 `CameraCaptureSession.CaptureCallback` 的 `onCaptureStarted/onCaptureCompleted`。

### 3.2 原生不负责

| 需求 | 边界 | 本 Demo 处理 |
|---|---|---|
| 水印/时间戳 | Camera2 不画水印 | 落盘后用 Canvas 叠加，或在 HAL/GPU 侧处理 |
| 连拍选帧 | 只给每一张，不评分 | App 自己按清晰度/曝光选 |
| 存储归档 | 不感知业务 | App 写私有目录/MediaStore |
| 拍照音策略 | `MediaActionSound` 只播放系统音 | 车载按法规与产品策略决定是否静音 |

### 3.3 本基线差异

| 项 | 说明 |
|---|---|
| HAL 版本 | manifest 声明 HIDL 2.6，JPEG 编码在 MTK HAL 内部完成 |
| 多摄 | 逻辑相机的物理 id 通过 `getPhysicalCameraIds` 获取（`CameraCharacteristics.java:698`） |
| 并发 | 拍照与录像并发能力取决于 HAL 的 stream combination，不是 API 保证 |

---

## 4. 方案选型

### 4.1 输出方式

| 方案 | 优点 | 缺点 | 适用 |
|---|---|---|---|
| `ImageReader` JPEG | 拿到原始 JPEG，可控 | 需管理 Image 生命周期 | **推荐** |
| `MediaStore.ACTION_IMAGE_CAPTURE` | 几行代码 | 拉起系统相机，不可定制 | 非车机定制场景 |
| `CameraCaptureSession` + `YUV` 自编码 | 可做算法处理 | CPU 高、画质难调 | 需要 AI 预处理 |

### 4.2 连拍方式

| 方式 | API | 特点 |
|---|---|---|
| 连续 `capture` | `capture()` 多次 | 简单，间隔由 App 控制 |
| `captureBurst` | `captureBurst()` | HAL 排队，吞吐高，队列深度受限 |
| 重复请求 + 定时停止 | `setRepeatingRequest` | 适合高频抓拍，但要自己控节奏 |

车载取证选「连续 `capture` + 单张回调」，逻辑简单、失败可重试。

### 4.3 存储方式

| 方式 | 权限 | 适用 |
|---|---|---|
| App 私有目录 | 无 | 内部取证、上传前暂存 |
| `MediaStore` | Android 10+ 无需存储权限 | 用户可见相册 |
| 系统分区固定目录 | 平台签名 | DVR 事件锁定文件 |

Demo 用 App 私有目录，避免权限与 Scoped Storage 干扰。

---

## 5. 完整实现

### 5.1 工程结构

```text
CameraCaptureDemo/
  Android.bp
  AndroidManifest.xml
  src/com/demo/camera/capture/
    CaptureActivity.java
    CaptureController.java
    JpegSaver.java
    DemoFlags.java
```

### 5.2 属性开关

```java
// src/com/demo/camera/capture/DemoFlags.java
package com.demo.camera.capture;

import android.content.Context;
import android.os.SystemProperties;
import android.provider.Settings;

public final class DemoFlags {
    public static final String PROP_CAPTURE = "persist.sys.camera.demo.capture.enabled";
    public static final String SETTING_CAPTURE = "camera_demo_capture_enabled";

    private DemoFlags() {}

    public static boolean captureEnabled(Context ctx) {
        boolean def = Settings.Global.getInt(ctx.getContentResolver(), SETTING_CAPTURE, 1) == 1;
        return SystemProperties.getBoolean(PROP_CAPTURE, def);
    }
}
```

```bash
adb shell setprop persist.sys.camera.demo.capture.enabled false   # 关闭拍照
adb shell setprop persist.sys.camera.demo.capture.enabled true    # 恢复
```

### 5.3 拍照控制器

```java
// src/com/demo/camera/capture/CaptureController.java
package com.demo.camera.capture;

import android.content.Context;
import android.graphics.ImageFormat;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.CaptureResult;
import android.hardware.camera2.TotalCaptureResult;
import android.media.Image;
import android.media.ImageReader;
import android.media.MediaActionSound;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Log;
import android.util.Size;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;

import java.io.File;
import java.util.Arrays;
import java.util.List;

/** 预览 + JPEG 输出的拍照控制器。 */
public final class CaptureController implements SurfaceHolder.Callback {
    private static final String TAG = "CameraDemoCapture";
    private static final int MAX_JPEG_IMAGES = 2;

    private final Context mContext;
    private final SurfaceView mSurfaceView;
    private final JpegSaver mSaver = new JpegSaver();

    private HandlerThread mThread;
    private Handler mHandler;
    private CameraManager mCameraManager;
    private CameraDevice mDevice;
    private CameraCaptureSession mSession;
    private CaptureRequest.Builder mPreviewBuilder;
    private ImageReader mJpegReader;
    private Surface mPreviewSurface;
    private String mCameraId;
    private int mSensorOrientation;
    private boolean mFrontFacing;
    private boolean mStarted;

    public CaptureController(Context ctx, SurfaceView view) {
        mContext = ctx.getApplicationContext();
        mSurfaceView = view;
        mSurfaceView.getHolder().addCallback(this);
    }

    public void start() {
        if (mStarted || !DemoFlags.captureEnabled(mContext)) return;
        mStarted = true;
        mThread = new HandlerThread("CameraCapture");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mCameraManager = (CameraManager) mContext.getSystemService(Context.CAMERA_SERVICE);
        if (mSurfaceView.getHolder().getSurface().isValid()) openCamera();
    }

    public void stop() {
        if (!mStarted) return;
        mStarted = false;
        closeSession();
        if (mDevice != null) { mDevice.close(); mDevice = null; }
        if (mJpegReader != null) { mJpegReader.close(); mJpegReader = null; }
        if (mThread != null) {
            mThread.quitSafely();
            try { mThread.join(1000); } catch (InterruptedException ignored) { }
            mThread = null;
            mHandler = null;
        }
    }

    @Override public void surfaceCreated(SurfaceHolder h) { if (mStarted) openCamera(); }
    @Override public void surfaceChanged(SurfaceHolder h, int f, int w, int hgt) { }
    @Override public void surfaceDestroyed(SurfaceHolder h) { closeSession(); }

    // ---------- 打开相机 ----------

    private void openCamera() {
        if (mDevice != null) return;
        try {
            mCameraId = pickBackCamera();
            CameraCharacteristics c = mCameraManager.getCameraCharacteristics(mCameraId);
            mSensorOrientation = c.get(CameraCharacteristics.SENSOR_ORIENTATION); // :4372
            Integer facing = c.get(CameraCharacteristics.LENS_FACING);           // :1604
            mFrontFacing = facing != null
                    && facing == CameraCharacteristics.LENS_FACING_FRONT;
            Size jpegSize = pickJpegSize(c);
            mJpegReader = ImageReader.newInstance(                                 // :137
                    jpegSize.getWidth(), jpegSize.getHeight(),
                    ImageFormat.JPEG, MAX_JPEG_IMAGES);
            mJpegReader.setOnImageAvailableListener(mJpegListener, mHandler);     // :683
            mCameraManager.openCamera(mCameraId, mStateCallback, mHandler);       // :825
        } catch (CameraAccessException | SecurityException e) {
            Log.e(TAG, "openCamera failed", e);
        }
    }

    private String pickBackCamera() throws CameraAccessException {
        for (String id : mCameraManager.getCameraIdList()) {                       // :216
            Integer facing = mCameraManager.getCameraCharacteristics(id)
                    .get(CameraCharacteristics.LENS_FACING);
            if (facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) return id;
        }
        return mCameraManager.getCameraIdList()[0];
    }

    private Size pickJpegSize(CameraCharacteristics c) {
        // JPEG 输出尺寸只能从 StreamConfigurationMap 取，不能自己臆造
        android.hardware.camera2.params.StreamConfigurationMap map =
                c.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
        Size[] jpegSizes = map == null ? null : map.getOutputSizes(ImageFormat.JPEG);
        if (jpegSizes == null || jpegSizes.length == 0) return new Size(1280, 720);
        return Arrays.stream(jpegSizes)
                .filter(s -> s.getWidth() <= 1920 && s.getHeight() <= 1080)
                .max((a, b) -> Long.compare((long) a.getWidth() * a.getHeight(),
                        (long) b.getWidth() * b.getHeight()))
                .orElse(jpegSizes[0]);
    }

    private final CameraDevice.StateCallback mStateCallback = new CameraDevice.StateCallback() {
        @Override public void onOpened(CameraDevice camera) {                       // :1452
            mDevice = camera;
            createSession();
        }

        @Override public void onDisconnected(CameraDevice camera) {                 // :1497
            camera.close();
            mDevice = null;
        }

        @Override public void onError(CameraDevice camera, int error) {             // :1526
            Log.e(TAG, "camera error=" + error);
            camera.close();
            mDevice = null;
        }
    };

    // ---------- 会话：预览 + JPEG 双输出 ----------

    private void createSession() {
        mPreviewSurface = mSurfaceView.getHolder().getSurface();
        List<Surface> outputs = Arrays.asList(mPreviewSurface, mJpegReader.getSurface()); // :470
        try {
            mPreviewBuilder = mDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW); // :1211
            mPreviewBuilder.addTarget(mPreviewSurface);
            mPreviewBuilder.set(CaptureRequest.CONTROL_AF_MODE,
                    CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);                  // :1598
            mPreviewBuilder.set(CaptureRequest.CONTROL_AE_MODE,
                    CaptureRequest.CONTROL_AE_MODE_ON);                               // :1369

            mDevice.createCaptureSession(outputs, new CameraCaptureSession.StateCallback() { // :243
                @Override public void onConfigured(CameraCaptureSession session) {
                    mSession = session;
                    try {
                        session.setRepeatingRequest(mPreviewBuilder.build(), null, mHandler); // :601
                    } catch (CameraAccessException e) {
                        Log.e(TAG, "preview repeating failed", e);
                    }
                }

                @Override public void onConfigureFailed(CameraCaptureSession session) {
                    Log.e(TAG, "configure failed");
                }
            }, mHandler);
        } catch (CameraAccessException e) {
            Log.e(TAG, "createCaptureSession failed", e);
        }
    }

    // ---------- 拍照 ----------

    /** 单张拍照；可在预览期间任意调用。 */
    public void takePicture() {
        if (!mStarted || mSession == null) {
            Log.w(TAG, "session not ready");
            return;
        }
        try {
            CaptureRequest.Builder still =
                    mDevice.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE); // :90
            still.addTarget(mJpegReader.getSurface());
            still.set(CaptureRequest.CONTROL_AF_MODE,
                    CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE);
            still.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON);
            still.set(CaptureRequest.FLASH_MODE, autoFlashMode());                  // :2515
            still.set(CaptureRequest.JPEG_ORIENTATION, computeJpegOrientation());  // :2636
            still.set(CaptureRequest.JPEG_QUALITY, (byte) 92);                     // :2650
            mSession.capture(still.build(), mCaptureCallback, mHandler);           // :363
        } catch (CameraAccessException e) {
            Log.e(TAG, "capture failed", e);
        }
    }

    /** 连拍 N 张：逐张提交，复用同一个会话。 */
    public void burst(int count) {
        for (int i = 0; i < count; i++) takePicture();
    }

    private int autoFlashMode() {
        // 车载夜间取证默认自动闪光；可由属性覆盖为 TORCH/OFF
        String mode = android.os.SystemProperties.get(
                "persist.sys.camera.demo.capture.flash", "auto");
        switch (mode) {
            case "on":   return CaptureRequest.FLASH_MODE_SINGLE;
            case "off":  return CaptureRequest.FLASH_MODE_OFF;
            case "torch":return CaptureRequest.FLASH_MODE_TORCH;
            default:     return CaptureRequest.FLASH_MODE_SINGLE;
        }
    }

    /** 传感器方向 + 屏幕旋转 -> JPEG 方向。 */
    private int computeJpegOrientation() {
        int deviceDegrees = 0;
        android.view.WindowManager wm =
                (android.view.WindowManager) mContext.getSystemService(Context.WINDOW_SERVICE);
        int rotation = wm == null || wm.getDefaultDisplay() == null
                ? Surface.ROTATION_0 : wm.getDefaultDisplay().getRotation();
        switch (rotation) {
            case Surface.ROTATION_90:  deviceDegrees = 90;  break;
            case Surface.ROTATION_180: deviceDegrees = 180; break;
            case Surface.ROTATION_270: deviceDegrees = 270; break;
            default:                   deviceDegrees = 0;   break;
        }
        if (mFrontFacing) {
            return (mSensorOrientation - deviceDegrees + 360) % 360;
        }
        return (mSensorOrientation + deviceDegrees) % 360;
    }

    private final CameraCaptureSession.CaptureCallback mCaptureCallback =
            new CameraCaptureSession.CaptureCallback() {
        @Override
        public void onCaptureCompleted(CameraCaptureSession session,
                                       CaptureRequest request,
                                       TotalCaptureResult result) {
            Integer af = result.get(CaptureResult.CONTROL_AF_STATE);
            Log.d(TAG, "capture completed, afState=" + af);
        }
    };

    // ---------- JPEG 回调 ----------

    private final ImageReader.OnImageAvailableListener mJpegListener = reader -> { // :744
        Image image = null;
        try {
            image = reader.acquireNextImage();                                     // :618
            if (image == null) return;
            byte[] jpeg = new byte[image.getPlanes()[0].getBuffer().remaining()];
            image.getPlanes()[0].getBuffer().get(jpeg);                            // :514
            File file = mSaver.nextFile(mContext);
            mSaver.save(file, jpeg);
            new MediaActionSound().play(MediaActionSound.SHUTTER_CLICK);           // :238
            Log.i(TAG, "saved " + file + " bytes=" + jpeg.length);
        } catch (Throwable t) {
            Log.e(TAG, "save jpeg failed", t);
        } finally {
            if (image != null) image.close();                                      // :392
        }
    };

    private void closeSession() {
        if (mSession != null) {
            try { mSession.stopRepeating(); } catch (CameraAccessException ignored) { }
            mSession.close();
            mSession = null;
        }
    }
}
```

### 5.4 JpegSaver：落盘与命名

```java
// src/com/demo/camera/capture/JpegSaver.java
package com.demo.camera.capture;

import android.content.Context;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicInteger;

public final class JpegSaver {
    private final AtomicInteger mSeq = new AtomicInteger();
    private final SimpleDateFormat mFmt =
            new SimpleDateFormat("yyyyMMdd_HHmmss_SSS", Locale.US);

    public synchronized File nextFile(Context ctx) {
        File dir = new File(ctx.getExternalFilesDir(null), "capture");
        if (!dir.exists() && !dir.mkdirs()) {
            throw new IllegalStateException("mkdir failed: " + dir);
        }
        return new File(dir, "IMG_" + mFmt.format(new Date())
                + "_" + mSeq.getAndIncrement() + ".jpg");
    }

    public void save(File file, byte[] jpeg) throws IOException {
        try (FileOutputStream out = new FileOutputStream(file)) {
            out.write(jpeg);
            out.getFD().sync();
        }
    }
}
```

### 5.5 Activity 调用

```java
// src/com/demo/camera/capture/CaptureActivity.java
package com.demo.camera.capture;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.view.SurfaceView;
import android.widget.Button;
import android.widget.FrameLayout;

public final class CaptureActivity extends Activity {
    private CaptureController mController;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        FrameLayout root = new FrameLayout(this);
        SurfaceView preview = new SurfaceView(this);
        Button shutter = new Button(this);
        shutter.setText("拍照");
        root.addView(preview, new FrameLayout.LayoutParams(-1, -1));
        root.addView(shutter, new FrameLayout.LayoutParams(240, 120));
        setContentView(root);

        mController = new CaptureController(this, preview);
        shutter.setOnClickListener(v -> mController.takePicture());
        if (checkSelfPermission(Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, 1001);
        }
    }

    @Override protected void onResume() { super.onResume(); mController.start(); }
    @Override protected void onPause() { mController.stop(); super.onPause(); }
}
```

### 5.6 方向与水印说明

- `JPEG_ORIENTATION` 只写 EXIF 方向，不旋转像素；看图软件会按 EXIF 摆正。
- 如果业务要求「像素真的转正」（例如后续做人脸检测），需要解码后旋转，或让 HAL 按 `ANDROID_JPEG_ORIENTATION` 处理（多数 HAL 只写 EXIF）。
- 水印建议在落盘后叠加：解码 → Canvas 画时间/工号 → 重新编码；不要在拍照回调线程做，交给独立线程池。

---

## 6. 集成编译

### 6.1 Android.bp

```python
android_app {
    name: "CameraCaptureDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    product_specific: true,
}
```

```bash
source build/envsetup.sh && lunch <目标产品>-userdebug
mmm packages/apps/CameraCaptureDemo -j$(nproc)
adb root && adb remount
adb push $OUT/product/priv-app/CameraCaptureDemo/CameraCaptureDemo.apk \
    /product/priv-app/CameraCaptureDemo/
adb shell stop && adb shell start
```

### 6.2 独立 App

```gradle
android {
    compileSdk 33
    defaultConfig { minSdk 30 targetSdk 33 }
}
```

`SystemProperties` 在普通 App 不可用，改用 `Settings.Global`：

```java
boolean enabled = Settings.Global.getInt(getContentResolver(),
        "camera_demo_capture_enabled", 1) == 1;
```

---

## 7. 验证方法

### 7.1 功能验证

```bash
# 1. 触发拍照（Activity 内按钮或广播）
adb shell input tap 200 200

# 2. 看落盘
adb shell ls -l /sdcard/Android/data/com.demo.camera.capture/files/capture/

# 3. 校验 JPEG 头与尺寸
adb shell "head -c 4 /sdcard/Android/data/com.demo.camera.capture/files/capture/IMG_*.jpg | od -An -tx1"
# 期望 ff d8 ff e0 或 ff d8 ff e1

# 4. 看相机状态
adb shell dumpsys media.camera | grep -E "Stream|JPEG|requestCount"

# 5. 日志
adb logcat -s CameraDemoCapture CameraService Camera3-Device
```

### 7.2 预期现象

| 检查项 | 正常表现 |
|---|---|
| 日志 | `saved .../IMG_xxx.jpg bytes=NNNN` |
| 文件 | 大小 200KB~5MB（取决于分辨率/质量） |
| 画面 | 拍照瞬间预览不黑屏 |
| 连续 10 张 | 全部落盘，无 `ImageReader` 满 |
| 方向 | 看图软件按车辆实际方向显示 |

### 7.3 压测

```bash
for i in $(seq 1 50); do adb shell input tap 200 200; sleep 0.5; done
adb shell ls /sdcard/Android/data/com.demo.camera.capture/files/capture/ | wc -l
adb shell dumpsys media.camera | grep -i "buffer"
```

---

## 8. 排错表

| 现象 | 原因 | 定位 | 处理 |
|---|---|---|---|
| 无 JPEG 回调 | 会话没包含 JPEG Surface | logcat `configure failed` | 创建会话时把 `jpegReader.getSurface()` 加进 outputs |
| 回调一次后不再有 | `Image` 没 close，buffer 耗尽 | `ImageReader` 满 2 张 | `finally` 里 `image.close()` |
| JPEG 全绿/花屏 | 尺寸不在 `getOutputSizes(JPEG)` 里 | 检查尺寸 | 从 StreamConfigurationMap 选合法尺寸 |
| 方向反了 | 前置/后置公式用反 | 对比 `SENSOR_ORIENTATION` | 用本 Demo 的 `computeJpegOrientation` |
| 拍照后预览卡住 | 在回调线程做重活 | logcat 主线程超时 | 落盘/水印移出回调线程 |
| `CameraAccessException: CAMERA_IN_USE` | 相机被占 | `dumpsys media.camera` | 等 `onCameraAvailable` 再打开 |
| 文件 0 字节 | 写盘失败/路径无权限 | `IOException` | 用 App 私有目录，检查 `mkdirs` |

---

## 9. 风险回退

| 风险 | 影响 | 回退 |
|---|---|---|
| 拍照阻塞预览 | 倒车画面卡顿 | 属性关闭拍照；拍照降分辨率 |
| JPEG buffer 泄漏 | 相机 HAL 卡死 | 看门狗监控 `ImageReader` 可用数 |
| 存储写满 | 拍照失败、系统告警 | 限制目录大小，定期清理 |
| 闪光灯策略违规 | 法规/体验问题 | `persist.sys.camera.demo.capture.flash=off` |

```bash
adb shell setprop persist.sys.camera.demo.capture.enabled false
adb shell setprop persist.sys.camera.demo.capture.flash off
```

---

## 10. 延伸问答

**Q1：为什么 `ImageReader` 的 `maxImages` 只开 2？**
A：`maxImages` 是同时可 acquire 的上限（`ImageReader.java:137` 注释），开大会占内存并让 HAL 持有更多 buffer；拍照场景 2 张足够「当前 + 下一张」。

**Q2：`acquireNextImage` 和 `acquireLatestImage` 怎么选？**
A：连拍逐张处理用 `acquireNextImage`（`:618`）；只关心最新画面（如预览抓帧）用 `acquireLatestImage`（`:506`），它会自动关闭更旧的 Image。

**Q3：拍照必须停掉预览重复请求吗？**
A：不需要。`capture()` 是单次请求，插在重复请求之间执行；HAL 会按请求队列调度，预览不中断。

**Q4：`JPEG_ORIENTATION` 和 `SENSOR_ORIENTATION` 的关系？**
A：`SENSOR_ORIENTATION` 是传感器相对自然方向的安装角；`JPEG_ORIENTATION` 是希望写进 EXIF 的最终方向。后置一般 `sensor + device`，前置一般 `sensor - device`。

**Q5：连拍为什么不用 `setRepeatingRequest`？**
A：重复请求会持续出帧，不适合「按一次拍 N 张」；`captureBurst`（`:478`）或连续 `capture` 更可控。

**Q6：怎么保证 AE 收敛后再拍？**
A：先发 `CONTROL_AE_PRECAPTURE_TRIGGER`（`:1555`），在 `onCaptureCompleted` 里看到 `CONTROL_AE_STATE_CONVERGED/LOCKED` 再提交 still 请求；对焦同理用 AF trigger。

**Q7：拍照与录像并发要注意什么？**
A：会话的 stream combination 必须被 HAL 支持；同时占预览+录像+JPEG 三路时，分辨率和帧率会被裁剪，需查 `SCALER_STREAM_CONFIGURATION_MAP` 的组合能力。

**Q8：为什么图片存 App 私有目录？**
A：Android 10+ Scoped Storage 下访问公共相册要走 MediaStore；私有目录零权限、卸载即清理，适合取证前暂存。

**Q9：水印怎么加不卡预览？**
A：在 JPEG 落盘后异步处理：解码 → Canvas 画 → 重新编码；不要在 `onImageAvailable` 里做，否则会拖慢 ImageReader 回收。

**Q10：怎么确认 JPEG 是 HAL 编的而不是 App 编的？**
A：App 代码只读 `Plane[0]`，没有任何编码调用；`dumpsys media.camera` 里能看到 JPEG stream 的 HAL 输出统计。

---

## 附：与后续 Demo 的衔接

- 录像：把 JPEG Surface 换成 `MediaRecorder.getSurface()` 或 `MediaCodec.createInputSurface()`（Demo 03、06）。
- 多摄：拍照前按 `getPhysicalCameraIds` 切物理镜头（Demo 04）。
- CPU 优化：JPEG 质量、分辨率、落盘线程都会影响 CPU（Demo 11）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
