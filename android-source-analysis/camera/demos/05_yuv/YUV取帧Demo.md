# Camera2 YUV 取帧完整 Demo（Demo 05）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/media/java/android/media/ImageReader.java`、`Image.java`、`frameworks/base/graphics/java/android/graphics/ImageFormat.java`、`frameworks/base/core/java/android/hardware/camera2/CameraDevice.java`。
> 一句话摘要：YUV 取帧 = 把 `ImageReader` 的 `YUV_420_888` Surface 加进相机会话，在 `onImageAvailable` 里把三个 Plane 按 `rowStride/pixelStride` 拼成 NV21/NV12；难点不是 API，而是**步长处理、buffer 生命周期和丢帧策略**。

---

## 1. 场景与需求

### 1.1 车载 YUV 场景

| 场景 | 用途 | 典型分辨率 | 关键要求 |
|---|---|---|---|
| 视觉算法输入 | 车道线/行人/障碍物检测 | 1280x720 | 低延迟、格式稳定 |
| DVR 软编 | 无硬件编码器时兜底 | 1280x720 | 吞吐、CPU 可控 |
| 环视拼接 | 四路鱼眼 YUV | 1280x960 | 多路并发、时间戳对齐 |
| 拍照前预览分析 | 曝光/清晰度评估 | 640x480 | 可丢帧 |

### 1.2 功能需求

1. 相机输出 `YUV_420_888`，同时保留预览（可选）。
2. 把 `Image` 正确转换成 NV21 与 NV12 两种布局。
3. 处理 `rowStride != width`、`pixelStride == 1/2`、UV 平面共享 buffer 等情况。
4. 消费慢时有明确丢帧策略，不撑爆 `ImageReader`。
5. 每帧带上相机时间戳，供算法/编码对齐。
6. 属性开关控制，可一键停止取帧。

### 1.3 非功能需求

- `onImageAvailable` 回调线程只做「拷贝 + close」，算法处理放到独立线程。
- 复用 byte[]，避免每帧分配导致 GC。
- 1280x720@30 的 YUV 数据量约 27.6MB/s，必须评估 memcpy 与算法耗时。

---

## 2. AOSP 原生实现全景

### 2.1 YUV 取帧链路

```mermaid
graph TD
    HAL["Camera HAL 出 YUV"]
    CS["Camera3OutputStream"]
    BQ["BufferQueue"]
    IR["ImageReader YUV_420_888"]
    CP["Plane 拷贝与拼装"]
    ALG["算法与编码"]
    HAL --> CS --> BQ --> IR --> CP --> ALG
```

**评述**：`ImageReader` 本质是一个 BufferQueue 的消费者，`Image` 是借出的 buffer；`Image.close()` 才会把 buffer 还给生产者。忘记 close 是最常见的「取几帧后卡死」原因。

### 2.2 `YUV_420_888` 的内存布局

`YUV_420_888` 不保证「YUV 三块连续、UV 交错」；它只保证：

- 3 个 `Plane`：Y、U、V。
- 每个 Plane 有 `rowStride`（一行字节数）与 `pixelStride`（相邻像素间隔）。
- UV 可能各自独立（pixelStride=1），也可能交错共享一块 buffer（pixelStride=2）。

```mermaid
graph LR
    Y["Y 平面 width x height"]
    U["U 平面 width/2 x height/2"]
    V["V 平面 width/2 x height/2"]
    Y --> NV["目标 NV21 或 NV12"]
    U --> NV
    V --> NV
```

### 2.3 关键 API 与锚点

| API | 作用 | 锚点 |
|---|---|---|
| `ImageReader.newInstance` | 创建 YUV 消费者 | `ImageReader.java:137` |
| `ImageReader.getSurface` | 给相机的输出 Surface | `ImageReader.java:470` |
| `setOnImageAvailableListener` | 帧到达回调 | `ImageReader.java:683` |
| `onImageAvailable` | 回调方法 | `ImageReader.java:744` |
| `acquireLatestImage` | 取最新并丢旧 | `ImageReader.java:506` |
| `acquireNextImage` | 逐帧取 | `ImageReader.java:618` |
| `Image.getPlanes` | 取三个平面 | `Image.java:374` |
| `Plane.getRowStride` | 行步长 | `Image.java:483` |
| `Plane.getPixelStride` | 像素步长 | `Image.java:497` |
| `Plane.getBuffer` | 平面数据 | `Image.java:514` |
| `Image.getTimestamp` | 相机时间戳 | `Image.java:210` |
| `Image.close` | 归还 buffer | `Image.java:392` |
| `ImageFormat.YUV_420_888` | 格式常量 | `ImageFormat.java:285` |

### 2.4 为什么不能直接 `buffer.get(bytes)`

`Plane.getBuffer()` 返回的是「包含整行 padding 的 buffer」，不是紧凑的 `width*height`。如果直接读 `remaining()`：

- 行尾 padding 会被当成有效像素，图像会斜。
- UV 交错时，U/V 顺序与 NV21 不一致，颜色会错。
- 不同厂商的 `rowStride` 可能大于 width（常见 1280 对齐到 1280/1344/1408）。

正确做法是按 `rowStride` 逐行拷贝，按 `pixelStride` 跨步取 UV。

---

## 3. 原生能力边界

### 3.1 原生支持

- `YUV_420_888` 输出尺寸由 `StreamConfigurationMap.getOutputSizes(ImageFormat.YUV_420_888)` 决定。
- 三个 Plane 的步长信息完整。
- 相机时间戳（`Image.getTimestamp`，`:210`）。
- 与预览/JPEG/PRIVATE 多输出并存（受 stream combination 限制）。

### 3.2 原生不负责

| 需求 | 边界 | 本 Demo 处理 |
|---|---|---|
| NV21/NV12 转换 | 只给 Plane | App/算法层转换 |
| 旋转/镜像 | 只给方向信息 | 转换时按方向处理 |
| 零拷贝给 GPU | 需要 AHardwareBuffer/EGL | 本文给 CPU 路径，GPU 另述 |
| 丢帧策略 | 只给 buffer 计数 | App 自己选 latest/next |

### 3.3 本基线差异

| 项 | 说明 |
|---|---|
| HAL | HIDL 2.6，YUV 由 MTK HAL 输出 |
| 步长 | 实机常见 1280 宽输出行步长可能大于 1280，必须按 `rowStride` 读 |
| 格式 | 部分 HAL 对 `YUV_420_888` 只支持有限尺寸，需先查 `getOutputSizes` |

---

## 4. 方案选型

### 4.1 取帧方式

| 方式 | 优点 | 缺点 | 适用 |
|---|---|---|---|
| `acquireLatestImage` | 自动丢旧帧，延迟低 | 会跳帧 | 实时预览/检测 |
| `acquireNextImage` | 每帧都拿到 | 消费慢会堆积 | 录像/逐帧分析 |
| `ImageReader` + `ImageWriter` | 可转交 GPU/其他消费者 | 多一层 | 零拷贝管线 |

车载视觉默认 `acquireLatestImage`：算法要的是「最新画面」，不是「每一帧」。

### 4.2 输出格式

| 格式 | 数据量 | 适用 |
|---|---|---|
| NV21 | w*h*1.5 | Android 相机/编码常用 |
| NV12 | w*h*1.5 | 部分编码器/GPU 纹理 |
| I420 | w*h*1.5 | 软编/算法库 |
| RGBA | w*h*4 | 显示/算法，CPU 拷贝大 |

Demo 同时给 NV21 与 NV12。

### 4.3 转换位置

| 位置 | 优点 | 缺点 |
|---|---|---|
| CPU（本 Demo） | 简单、通用 | 720p@30 约 2~5ms/帧 |
| GPU（GLES shader） | 快、可并行 | 需要 EGL/纹理，代码复杂 |
| HAL/厂商库 | 最快 | 依赖平台，不可移植 |

---

## 5. 完整实现

### 5.1 工程结构

```text
CameraYuvDemo/
  Android.bp
  AndroidManifest.xml
  src/com/demo/camera/yuv/
    YuvActivity.java
    YuvCaptureController.java
    YuvConverter.java
    DemoFlags.java
```

### 5.2 属性开关

```java
// src/com/demo/camera/yuv/DemoFlags.java
package com.demo.camera.yuv;

import android.content.Context;
import android.os.SystemProperties;
import android.provider.Settings;

public final class DemoFlags {
    public static final String PROP_YUV = "persist.sys.camera.demo.yuv.enabled";
    public static final String SETTING_YUV = "camera_demo_yuv_enabled";

    private DemoFlags() {}

    public static boolean yuvEnabled(Context ctx) {
        boolean def = Settings.Global.getInt(ctx.getContentResolver(), SETTING_YUV, 1) == 1;
        return SystemProperties.getBoolean(PROP_YUV, def);
    }
}
```

```bash
adb shell setprop persist.sys.camera.demo.yuv.enabled false
```

### 5.3 YUV 转换器（核心）

```java
// src/com/demo/camera/yuv/YuvConverter.java
package com.demo.camera.yuv;

import android.media.Image;

import java.nio.ByteBuffer;

/**
 * YUV_420_888 -> NV21 / NV12。
 * 关键：按 rowStride 逐行拷 Y，按 pixelStride 跨步取 UV，不能假设紧凑布局。
 */
public final class YuvConverter {
    private YuvConverter() {}

    /** NV21：Y 全量，之后 VU 交错。 */
    public static void toNv21(Image image, byte[] out) {
        convert(image, out, true);
    }

    /** NV12：Y 全量，之后 UV 交错。 */
    public static void toNv12(Image image, byte[] out) {
        convert(image, out, false);
    }

    public static int size(Image image) {
        return image.getWidth() * image.getHeight() * 3 / 2;
    }

    private static void convert(Image image, byte[] out, boolean nv21) {
        final int width = image.getWidth();                                  // :190
        final int height = image.getHeight();                                // :196
        final int ySize = width * height;
        if (out.length < ySize + ySize / 2) {
            throw new IllegalArgumentException("output too small: " + out.length);
        }

        Image.Plane[] planes = image.getPlanes();                            // :374
        Image.Plane yPlane = planes[0];
        Image.Plane uPlane = planes[1];
        Image.Plane vPlane = planes[2];

        copyY(yPlane, width, height, out);
        copyUv(uPlane, vPlane, width, height, out, ySize, nv21);
    }

    private static void copyY(Image.Plane plane, int width, int height, byte[] out) {
        ByteBuffer buf = plane.getBuffer();                                  // :514
        int rowStride = plane.getRowStride();                                // :483
        int base = buf.position();
        for (int row = 0; row < height; row++) {
            buf.position(base + row * rowStride);
            buf.get(out, row * width, width);
        }
    }

    private static void copyUv(Image.Plane uPlane, Image.Plane vPlane,
                               int width, int height, byte[] out, int ySize,
                               boolean nv21) {
        ByteBuffer uBuf = uPlane.getBuffer();                                // :514
        ByteBuffer vBuf = vPlane.getBuffer();
        int uRowStride = uPlane.getRowStride();                              // :483
        int vRowStride = vPlane.getRowStride();
        int uPixelStride = uPlane.getPixelStride();                          // :497
        int vPixelStride = vPlane.getPixelStride();
        int uBase = uBuf.position();
        int vBase = vBuf.position();

        final int uvHeight = height / 2;
        final int uvWidth = width / 2;

        // 快路径：UV 交错且 stride 一致，直接按 2 字节一组读写
        if (uPixelStride == 2 && vPixelStride == 2
                && uRowStride == vRowStride) {
            for (int row = 0; row < uvHeight; row++) {
                // U/V 可能共享同一块 buffer，但两个 Plane 的 position 起点不同
                // （常见 U 起点 0、V 起点 1），绝对 get 必须各用各的 base。
                int uSrc = uBase + row * uRowStride;
                int vSrc = vBase + row * vRowStride;
                int dst = ySize + row * width;
                for (int col = 0; col < uvWidth; col++) {
                    byte u = uBuf.get(uSrc + col * 2);
                    byte v = vBuf.get(vSrc + col * 2);
                    if (nv21) {
                        out[dst + col * 2] = v;
                        out[dst + col * 2 + 1] = u;
                    } else {
                        out[dst + col * 2] = u;
                        out[dst + col * 2 + 1] = v;
                    }
                }
            }
            return;
        }

        // 慢路径：U/V 各自平面，按 pixelStride 跨步取
        for (int row = 0; row < uvHeight; row++) {
            int dst = ySize + row * width;
            int uRow = uBase + row * uRowStride;
            int vRow = vBase + row * vRowStride;
            for (int col = 0; col < uvWidth; col++) {
                byte u = uBuf.get(uRow + col * uPixelStride);
                byte v = vBuf.get(vRow + col * vPixelStride);
                if (nv21) {
                    out[dst + col * 2] = v;
                    out[dst + col * 2 + 1] = u;
                } else {
                    out[dst + col * 2] = u;
                    out[dst + col * 2 + 1] = v;
                }
            }
        }
    }
}
```

### 5.4 取帧控制器

```java
// src/com/demo/camera/yuv/YuvCaptureController.java
package com.demo.camera.yuv;

import android.content.Context;
import android.graphics.ImageFormat;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.Image;
import android.media.ImageReader;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Log;
import android.util.Size;
import android.view.Surface;

import java.util.Arrays;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicLong;

/** Camera2 YUV 取帧：ImageReader 只做拷贝，算法在独立线程消费。 */
public final class YuvCaptureController {
    private static final String TAG = "CameraDemoYuv";
    private static final int MAX_IMAGES = 3;

    public interface FrameListener {
        void onFrame(byte[] nv21, int width, int height, long timestampNs, long seq);
        void onDropped(long totalDropped);
    }

    private final Context mContext;
    private final FrameListener mListener;
    private ExecutorService mConsumer;
    private final AtomicLong mSeq = new AtomicLong();
    private final AtomicLong mDropped = new AtomicLong();

    private HandlerThread mThread;
    private Handler mHandler;
    private CameraManager mCameraManager;
    private CameraDevice mDevice;
    private CameraCaptureSession mSession;
    private CaptureRequest.Builder mBuilder;
    private ImageReader mReader;
    private Surface mPreviewSurface;   // 可为 null
    private volatile boolean mRunning;
    private int mWidth;
    private int mHeight;

    public YuvCaptureController(Context ctx, Surface previewSurface, FrameListener listener) {
        mContext = ctx.getApplicationContext();
        mPreviewSurface = previewSurface;
        mListener = listener;
    }

    public void start() {
        if (mRunning || !DemoFlags.yuvEnabled(mContext)) return;
        mRunning = true;
        mConsumer = Executors.newSingleThreadExecutor();
        mThread = new HandlerThread("CameraYuv");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mCameraManager = (CameraManager) mContext.getSystemService(Context.CAMERA_SERVICE);
        openCamera();
    }

    public void stop() {
        if (!mRunning) return;
        mRunning = false;
        if (mSession != null) { mSession.close(); mSession = null; }
        if (mDevice != null) { mDevice.close(); mDevice = null; }
        if (mReader != null) { mReader.close(); mReader = null; }
        if (mThread != null) {
            mThread.quitSafely();
            try { mThread.join(1000); } catch (InterruptedException ignored) { }
            mThread = null;
            mHandler = null;
        }
        if (mConsumer != null) {
            mConsumer.shutdown();
            mConsumer = null;
        }
    }

    private void openCamera() {
        try {
            String id = mCameraManager.getCameraIdList()[0];                       // :216
            CameraCharacteristics c = mCameraManager.getCameraCharacteristics(id);
            StreamConfigurationMap map =
                    c.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
            Size[] sizes = map == null ? null
                    : map.getOutputSizes(ImageFormat.YUV_420_888);
            Size size = pickSize(sizes);
            mWidth = size.getWidth();
            mHeight = size.getHeight();
            mReader = ImageReader.newInstance(mWidth, mHeight,                      // :137
                    ImageFormat.YUV_420_888, MAX_IMAGES);                          // ImageFormat.java:285
            mReader.setOnImageAvailableListener(this::onImageAvailable, mHandler); // :683
            mCameraManager.openCamera(id, mStateCallback, mHandler);               // :825
        } catch (CameraAccessException | SecurityException e) {
            Log.e(TAG, "openCamera failed", e);
        }
    }

    private static Size pickSize(Size[] sizes) {
        if (sizes == null || sizes.length == 0) return new Size(1280, 720);
        Size best = sizes[0];
        for (Size s : sizes) {
            if (s.getWidth() <= 1280 && s.getHeight() <= 720
                    && s.getWidth() * s.getHeight() > best.getWidth() * best.getHeight()) {
                best = s;
            }
        }
        return best;
    }

    private final CameraDevice.StateCallback mStateCallback = new CameraDevice.StateCallback() {
        @Override public void onOpened(CameraDevice camera) { mDevice = camera; createSession(); }
        @Override public void onDisconnected(CameraDevice camera) { camera.close(); mDevice = null; }
        @Override public void onError(CameraDevice camera, int error) {
            Log.e(TAG, "camera error=" + error);
            camera.close();
            mDevice = null;
        }
    };

    private void createSession() {
        try {
            mBuilder = mDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW); // :1211
            mBuilder.addTarget(mReader.getSurface());                              // :470
            if (mPreviewSurface != null && mPreviewSurface.isValid()) {
                mBuilder.addTarget(mPreviewSurface);
            }
            mBuilder.set(CaptureRequest.CONTROL_AF_MODE,
                    CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);              // :1598
            mBuilder.set(CaptureRequest.CONTROL_AE_MODE,
                    CaptureRequest.CONTROL_AE_MODE_ON);                           // :1369

            List<Surface> outputs = mPreviewSurface == null
                    ? Arrays.asList(mReader.getSurface())
                    : Arrays.asList(mReader.getSurface(), mPreviewSurface);

            mDevice.createCaptureSession(outputs, new CameraCaptureSession.StateCallback() { // :243
                @Override public void onConfigured(CameraCaptureSession session) {
                    mSession = session;
                    try {
                        session.setRepeatingRequest(mBuilder.build(), null, mHandler); // :601
                        Log.i(TAG, "YUV streaming " + mWidth + "x" + mHeight);
                    } catch (CameraAccessException e) {
                        Log.e(TAG, "setRepeatingRequest failed", e);
                    }
                }
                @Override public void onConfigureFailed(CameraCaptureSession session) {
                    Log.e(TAG, "configure failed");
                }
            }, mHandler);
        } catch (CameraAccessException e) {
            Log.e(TAG, "createSession failed", e);
        }
    }

    // ---------- 帧回调：只做拷贝 + close ----------

    private void onImageAvailable(ImageReader reader) {                            // :744
        Image image = null;
        try {
            // 实时算法要最新帧：latest 会自动关闭更旧的 Image，天然丢帧
            image = reader.acquireLatestImage();                                   // :506
            if (image == null) return;
            long timestampNs = image.getTimestamp();                               // :210
            int w = image.getWidth();
            int h = image.getHeight();
            int need = w * h * 3 / 2;
            // 注意：不能用成员 mBuffer 复用——拷贝完就 close 后，下一帧会覆盖
            // 正在被算法线程读取的数据。这里每帧分配；量产可用 3~4 个缓冲的帧池。
            byte[] frame = new byte[need];
            YuvConverter.toNv21(image, frame);                                     // 拷贝到帧缓冲
            long seq = mSeq.getAndIncrement();
            // 拷贝完立即 close，把 buffer 还给生产者；算法用独立线程
            image.close();                                                         // :392
            image = null;
            mConsumer.execute(() -> {
                try {
                    mListener.onFrame(frame, w, h, timestampNs, seq);
                } catch (Throwable t) {
                    Log.e(TAG, "consumer failed", t);
                }
            });
        } catch (Throwable t) {
            Log.e(TAG, "onImageAvailable failed", t);
        } finally {
            if (image != null) image.close();
        }
    }

    /**
     * 如果你需要「每一帧都不丢」：把 acquireLatestImage 换成 acquireNextImage，
     * 并自己维护一个固定长度的帧队列；队列满时丢最旧帧并累计 mDropped。
     * 注意 acquireNextImage 不会自动关旧帧，必须每帧 close，否则 ImageReader 很快耗尽。
     */
}
```

### 5.5 Activity 与帧消费

```java
// src/com/demo/camera/yuv/YuvActivity.java
package com.demo.camera.yuv;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.util.Log;
import android.widget.FrameLayout;

public final class YuvActivity extends Activity implements YuvCaptureController.FrameListener {
    private static final String TAG = "CameraDemoYuv";
    private YuvCaptureController mController;
    private long mLastLogMs;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        setContentView(new FrameLayout(this));
        mController = new YuvCaptureController(this, null, this);
        if (checkSelfPermission(Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, 1001);
        }
    }

    @Override public void onFrame(byte[] nv21, int width, int height,
                                  long timestampNs, long seq) {
        // 这里放算法：检测/编码/上传。Demo 只打日志限流。
        long now = android.os.SystemClock.uptimeMillis();
        if (now - mLastLogMs > 1000) {
            mLastLogMs = now;
            Log.i(TAG, "frame seq=" + seq + " " + width + "x" + height
                    + " ts=" + timestampNs + " bytes=" + nv21.length);
        }
    }

    @Override public void onDropped(long totalDropped) {
        Log.w(TAG, "dropped=" + totalDropped);
    }

    @Override protected void onResume() { super.onResume(); mController.start(); }
    @Override protected void onPause() { mController.stop(); super.onPause(); }
}
```

### 5.6 保存一帧做离线校验

```java
// 在 onFrame 里按需保存
java.io.File f = new java.io.File(getExternalFilesDir(null), "frame_" + seq + ".nv21");
try (java.io.FileOutputStream out = new java.io.FileOutputStream(f)) {
    out.write(nv21);
}
```

主机侧校验：

```python
# 期望文件大小 = width * height * 3 / 2
import os
w, h = 1280, 720
p = "frame_0.nv21"
print(os.path.getsize(p), w * h * 3 // 2)
# 用 ffmpeg 转 PNG 看颜色
# ffmpeg -f rawvideo -pix_fmt nv21 -s 1280x720 -i frame_0.nv21 frame_0.png
```

---

## 6. 集成编译

### 6.1 Android.bp

```python
android_app {
    name: "CameraYuvDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    product_specific: true,
}
```

```bash
source build/envsetup.sh && lunch <目标产品>-userdebug
mmm packages/apps/CameraYuvDemo -j$(nproc)
adb root && adb remount
adb push $OUT/product/priv-app/CameraYuvDemo/CameraYuvDemo.apk \
    /product/priv-app/CameraYuvDemo/
adb shell stop && adb shell start
```

### 6.2 权限

```xml
<uses-permission android:name="android.permission.CAMERA"/>
```

算法若要把帧写到公共目录，用 MediaStore，不要申请 `WRITE_EXTERNAL_STORAGE`。

---

## 7. 验证方法

### 7.1 功能验证

```bash
# 1. 帧日志
adb logcat -s CameraDemoYuv | grep "frame seq"

# 2. 相机流
adb shell dumpsys media.camera | grep -E "Stream|YUV|requestCount"

# 3. 拉一帧校验大小与颜色
adb pull /sdcard/Android/data/com.demo.camera.yuv/files/frame_0.nv21 .
python -c "import os;print(os.path.getsize('frame_0.nv21'), 1280*720*3//2)"
ffmpeg -f rawvideo -pix_fmt nv21 -s 1280x720 -i frame_0.nv21 -frames:v 1 frame_0.png
```

### 7.2 预期现象

| 检查项 | 正常表现 |
|---|---|
| 日志 | 每秒约 10 条限流日志，seq 递增 |
| 文件大小 | `w*h*3/2` 字节 |
| 图像 | 颜色正常，无斜纹/绿边 |
| CPU | 720p@30 CPU 占用在可接受范围 |
| 退出 | `ImageReader` 无残留，相机 client 消失 |

### 7.3 压测

```bash
# 连续运行 30 分钟，看内存与丢帧
adb shell dumpsys meminfo com.demo.camera.yuv | grep -E "TOTAL|Native"
adb logcat -s CameraDemoYuv | grep -c "frame seq"
```

---

## 8. 排错表

| 现象 | 原因 | 定位 | 处理 |
|---|---|---|---|
| 图像斜纹/错位 | 没按 `rowStride` 逐行拷 | 对比 `rowStride` 与 width | 用本 Demo 的 `copyY` |
| 颜色偏绿/红蓝反 | NV21/NV12 UV 顺序搞反 | 检查输出格式 | NV21=VU，NV12=UV |
| 取几帧后卡死 | `Image` 没 close | `ImageReader` 可用数 | `finally` 里 close |
| `IllegalArgumentException: output too small` | 缓冲按 w*h 分配 | 日志 | 按 `w*h*3/2` 分配 |
| 分辨率不支持 | 尺寸不在 `getOutputSizes` | 枚举日志 | 从 StreamConfigurationMap 选 |
| 预览与 YUV 同时开失败 | stream combination 不支持 | `configure failed` | 降分辨率或去掉预览 |
| 帧时间戳不连续 | HAL 丢帧/重复 | `Image.getTimestamp` | 用 seq/时间戳检测并告警 |

---

## 9. 风险回退

| 风险 | 影响 | 回退 |
|---|---|---|
| 转换耗时高 | 掉帧、CPU 高 | 降分辨率/帧率，改 GPU 转换 |
| 缓冲复用竞争 | 算法读到半帧 | 双缓冲/帧池，或每帧拷贝后移交 |
| 相机被抢占 | 取帧中断 | `onDisconnected` 停止并告警 |
| 内存上涨 | OOM | 固定 maxImages + 复用 byte[] |

```bash
adb shell setprop persist.sys.camera.demo.yuv.enabled false
adb shell am force-stop com.demo.camera.yuv
```

---

## 10. 延伸问答

**Q1：为什么 `YUV_420_888` 不能直接 `buffer.get()`？**
A：Plane 的 buffer 含行 padding，`remaining()` 不等于 `width*height`；必须按 `rowStride` 逐行拷。

**Q2：`pixelStride` 是什么？**
A：相邻像素在同一 Plane 里的字节间隔。UV 交错时通常为 2，独立平面时为 1。

**Q3：怎么判断 UV 是否交错？**
A：看 `planes[1].getPixelStride() == 2`，且 U/V 的 `rowStride` 一致；不同厂商可能有差异。

**Q4：NV21 和 NV12 的区别？**
A：NV21 是 VU 交错，NV12 是 UV 交错；Y 平面相同，UV 顺序相反。

**Q5：`acquireLatestImage` 会丢帧吗？**
A：会。它关闭更旧的 Image，只返回最新一张（`:506` 注释），适合实时算法，不适合逐帧录像。

**Q6：`Image.close()` 到底做了什么？**
A：把 buffer 还给 BufferQueue 生产者；不 close 会导致 `ImageReader` 可用 buffer 耗尽，相机停止出帧。

**Q7：怎么做到零拷贝？**
A：用 `AHardwareBuffer`/`ImageWriter` 把相机 buffer 直接交给 GPU/编码器，或让 HAL 输出 PRIVATE 格式给 Surface；CPU 读 YUV 天然有一次拷贝。

**Q8：多路 YUV 怎么对齐时间戳？**
A：每路 `Image.getTimestamp` 都是相机时钟；以同一时钟基准做差，或让 HAL 用同一 sensor 触发。

**Q9：为什么算法线程要用单线程？**
A：帧有顺序，单线程保证顺序与背压；多线程会乱序，且难以控制内存。

**Q10：转换能不能用 RenderScript/NEON？**
A：可以；NEON 批量处理 `rowStride` 拷贝与 UV 交织，720p 可降到 1ms 级；RenderScript 已废弃，不建议新用。

---

## 附：与后续 Demo 的衔接

- 硬编码：把 YUV 送 `MediaCodec` 输入 buffer（Demo 06）。
- CPU 优化：转换、拷贝、分辨率是主要热点（Demo 11）。
- 绕过 Camera2：AVB 摄像头也可以输出同样的 YUV 布局（Demo 12）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
