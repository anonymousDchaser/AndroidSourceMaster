# 拍照与预览水印完整 Demo

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。所有 API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

车载 DVR、行车拍照、执法记录、工程巡检都有一个共同需求：**照片上要带不可轻易篡改的时间、地点、设备号/工号、Logo 水印**。本 Demo 覆盖两种水印：

| 形态 | 用途 | 关键指标 |
|---|---|---|
| 预览水印 | 取景时就能看到水印位置 | 零掉帧、不阻塞预览 |
| 拍照水印 | 落盘 JPEG 带水印 | 方向正确、字迹清晰、可关闭 |

**功能需求**：

1. 预览画面左下角显示「时间 + 设备号」，右下角显示 Logo。
2. 拍照落盘的 JPEG 同样带水印，且方向与预览一致。
3. 水印内容可配置（时间格式、设备号、Logo 资源）。
4. 功能开关 `persist.sys.camera.demo.watermark`，默认关闭，关闭时完全走原生输出。
5. 连续拍照不 OOM、不阻塞主线程。

**非功能需求**：

- 拍照水印耗时（4000×3000）控制在 300ms 内（中端 SoC）。
- 预览水印不得引入每帧 Bitmap 分配。
- 水印失败时保留原图，不能拍出黑图。

## 2. AOSP 原生实现全景

Android **没有**「给照片加水印」的系统 API。AOSP 里名字相近的 `com.android.server.wm.Watermark` 是 WMS 的**调试水印**（在屏幕上叠一层文字），与拍照水印无关，不要混淆。

原生能提供的是三块积木：

1. **拍照输出**：Camera2 的 `ImageReader` 以 `ImageFormat.JPEG` 拿字节流。
   - `ImageReader.newInstance`：`frameworks/base/media/java/android/media/ImageReader.java:137`
   - `getSurface`：`:470`
   - `acquireLatestImage`：`:506`
2. **图像绘制**：`BitmapFactory` 解码 → `Canvas.drawText` 绘制 → `Bitmap.compress` 编码。
   - `Canvas.drawText`：`frameworks/base/graphics/java/android/graphics/Canvas.java:2111`
   - `Bitmap.compress`：`frameworks/base/graphics/java/android/graphics/Bitmap.java:1434`
3. **方向与元数据**：`CaptureRequest.JPEG_ORIENTATION`（`CaptureRequest.java:2636`）、`CameraCharacteristics.SENSOR_ORIENTATION`（`CameraCharacteristics.java:4372`）、`ExifInterface`（构造 `:1509`、`setAttribute` `:1786`、`saveAttributes` `:2092`、`TAG_ORIENTATION` `:127`）。

**原生调用链**：

```mermaid
sequenceDiagram
    participant APP as 相机 App
    participant CAM as Camera2
    participant IR as ImageReader JPEG
    participant BG as 后处理线程
    participant FS as 文件
    APP->>CAM: createCaptureSession 输出 ImageReader Surface
    APP->>CAM: capture TEMPLATE_STILL_CAPTURE
    CAM-->>IR: JPEG buffer
    IR-->>BG: onImageAvailable
    BG->>BG: 解码 旋转 画水印 编码
    BG->>FS: 写 JPEG 与 EXIF
```

**评述**：原生只给「JPEG 字节」，水印完全由 App 负责；这也意味着水印的位置、字体、透明度、方向都要自己保证。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| 拍照后加水印 | ❌ | 无系统 API，App 自行解码/绘制/编码 |
| 预览叠水印 | ⚠️ 部分 | 可用自定义 View 叠加；系统不提供水印层 |
| 水印写进 EXIF | ❌ | EXIF 没有标准水印字段，只能烧进像素 |
| 方向自动正确 | ⚠️ 部分 | `JPEG_ORIENTATION` 决定像素方向，EXIF 另存方向，需自己对齐 |
| 录像水印 | ❌ | 必须 GL 叠加或编码前处理，见本文 10.3 |
| 防篡改 | ❌ | 普通 JPEG 水印可被 PS；需要签名/区块链/服务端存证 |

**结论**：本 Demo 走「JPEG 后处理」是最稳的拍照水印方案；预览水印用 Overlay View，绝不每帧解码。

## 4. 方案选型

| 方案 | 原理 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. JPEG 后处理 | 解码 → Canvas → 编码 | 实现简单、水印质量高、可写任意字体/Logo | 一次解码+编码，拍照路径几十到几百 ms | **拍照落盘（本 Demo）** |
| B. GL 预合成 | Camera2 → GL 画水印 → 编码/读回 | 零 CPU 像素拷贝、可实时 | 代码复杂、方向/镜像难调 | 录像、连拍、预览 |
| C. Overlay View | SurfaceView 上叠一层 View | 零拷贝、零延迟 | 只影响显示，不影响落盘；截图/录像不含 | **预览（本 Demo）** |
| D. HAL 内加水印 | 厂商 HAL 出帧前烧录 | 对 App 透明 | 每个项目改厂商代码、难回退 | 车厂深度定制 |

**选型结论**：

- 预览：方案 C（`WatermarkOverlayView`），零掉帧。
- 拍照：方案 A（`WatermarkPainter` + JPEG 后处理），质量可控。
- 录像：方案 B（GL），见 10.3；不在本 Demo 的落盘路径里。

## 5. 完整实现

### 5.1 工程结构

```text
app/src/main/java/com/example/camerawatermark/
  WatermarkConfig.java        // 水印配置
  WatermarkPainter.java       // Canvas 绘制水印
  WatermarkOverlayView.java   // 预览水印
  WatermarkCaptureController.java // Camera2 拍照 + 后处理
  MainActivity.java           // 权限、预览、按钮
app/src/main/res/drawable/logo.png
```

### 5.2 水印配置

```java
// WatermarkConfig.java
package com.example.camerawatermark;

import android.graphics.Color;

public final class WatermarkConfig {
    public String deviceId = "C-PLATFORM-0001";
    public String timePattern = "yyyy-MM-dd HH:mm:ss";
    public int textColor = Color.WHITE;
    public int shadowColor = Color.BLACK;
    public float textSizeSp = 18f;
    public float marginDp = 16f;
    public boolean showLogo = true;
    public int logoResId = R.drawable.logo;
}
```

### 5.3 Canvas 水印绘制

```java
// WatermarkPainter.java
package com.example.camerawatermark;

import android.content.Context;
import android.graphics.*;
import android.util.TypedValue;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

public final class WatermarkPainter {
    private final Context context;
    private final WatermarkConfig config;
    private final Paint textPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint shadowPaint = new Paint(Paint.ANTI_ALIAS_FLAG);

    public WatermarkPainter(Context context, WatermarkConfig config) {
        this.context = context;
        this.config = config;
        float px = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP,
                config.textSizeSp, context.getResources().getDisplayMetrics());
        textPaint.setTextSize(px);
        textPaint.setColor(config.textColor);
        textPaint.setStyle(Paint.Style.FILL);
        textPaint.setTypeface(Typeface.create(Typeface.DEFAULT, Typeface.BOLD));
        shadowPaint.setTextSize(px);
        shadowPaint.setColor(config.shadowColor);
        shadowPaint.setStyle(Paint.Style.FILL);
        shadowPaint.setTypeface(textPaint.getTypeface());
    }

    /** 在已旋正的 Bitmap 上绘制水印，返回同一张 Bitmap（原地修改）。 */
    public Bitmap draw(Bitmap bitmap, Date captureTime) {
        Canvas canvas = new Canvas(bitmap);              // 行：Canvas 构造，绑定 Bitmap
        float margin = dp(config.marginDp);
        String time = new SimpleDateFormat(config.timePattern, Locale.CHINA)
                .format(captureTime);
        String line = time + "  " + config.deviceId;

        float textWidth = textPaint.measureText(line);
        float baseLine = bitmap.getHeight() - margin;
        // 先画阴影再画正文，保证浅色背景也清晰
        canvas.drawText(line, margin + 2, baseLine + 2, shadowPaint); // Canvas.drawText 行 2111
        canvas.drawText(line, margin, baseLine, textPaint);

        if (config.showLogo) {
            Bitmap logo = BitmapFactory.decodeResource(context.getResources(), config.logoResId);
            if (logo != null) {
                int logoSize = (int) dp(48);
                int left = bitmap.getWidth() - logoSize - (int) margin;
                int top = bitmap.getHeight() - logoSize - (int) margin;
                Rect dst = new Rect(left, top, left + logoSize, top + logoSize);
                canvas.drawBitmap(logo, null, dst, null);
                logo.recycle();
            }
        }
        return bitmap;
    }

    private float dp(float value) {
        return TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value,
                context.getResources().getDisplayMetrics());
    }
}
```

### 5.4 预览水印 Overlay

```java
// WatermarkOverlayView.java
package com.example.camerawatermark;

import android.content.Context;
import android.graphics.*;
import android.util.AttributeSet;
import android.view.View;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

public final class WatermarkOverlayView extends View {
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint shadow = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final WatermarkConfig config;
    private String text = "";

    public WatermarkOverlayView(Context context, AttributeSet attrs) {
        super(context, attrs);
        this.config = new WatermarkConfig();
        paint.setColor(config.textColor);
        paint.setTextSize(48f);
        paint.setTypeface(Typeface.DEFAULT_BOLD);
        shadow.setColor(config.shadowColor);
        shadow.setTextSize(48f);
        shadow.setTypeface(paint.getTypeface());
        setWillNotDraw(false);
    }

    public void updateText() {
        text = new SimpleDateFormat(config.timePattern, Locale.CHINA)
                .format(new Date()) + "  " + config.deviceId;
        invalidate();
    }

    @Override
    protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        float x = 24f;
        float y = getHeight() - 24f;
        canvas.drawText(text, x + 2, y + 2, shadow);
        canvas.drawText(text, x, y, paint);
    }
}
```

**布局**：`FrameLayout` 里先放 `SurfaceView`，再放 `WatermarkOverlayView`，Overlay 设 `clickable=false`、`focusable=false`，避免抢触摸。

### 5.5 Camera2 拍照与后处理

```java
// WatermarkCaptureController.java
package com.example.camerawatermark;

import android.content.Context;
import android.graphics.*;
import android.hardware.camera2.*;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.*;
import android.os.*;
import android.util.Size;
import android.view.Surface;
import android.view.SurfaceHolder;
import java.io.*;
import java.util.*;

public final class WatermarkCaptureController {
    private static final String TAG = "WatermarkCapture";
    private static final int MAX_IMAGES = 2;

    private final Context context;
    private final WatermarkConfig config;
    private final WatermarkPainter painter;
    private final HandlerThread bgThread = new HandlerThread("watermark-bg");
    private Handler bgHandler;
    private CameraDevice camera;
    private CameraCaptureSession session;
    private ImageReader jpegReader;
    private Size jpegSize;
    private int sensorOrientation;

    public WatermarkCaptureController(Context context, WatermarkConfig config) {
        this.context = context;
        this.config = config;
        this.painter = new WatermarkPainter(context, config);
        bgThread.start();
        bgHandler = new Handler(bgThread.getLooper());
    }

    public void open(String cameraId, SurfaceHolder previewHolder, Runnable onReady) throws CameraAccessException {
        CameraManager cm = (CameraManager) context.getSystemService(Context.CAMERA_SERVICE);
        CameraCharacteristics chars = cm.getCameraCharacteristics(cameraId);
        sensorOrientation = chars.get(CameraCharacteristics.SENSOR_ORIENTATION); // 行 4372
        StreamConfigurationMap map = chars.get(
                CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
        jpegSize = chooseJpegSize(map.getOutputSizes(ImageFormat.JPEG));

        jpegReader = ImageReader.newInstance(jpegSize.getWidth(), jpegSize.getHeight(),
                ImageFormat.JPEG, MAX_IMAGES);                            // 行 137
        jpegReader.setOnImageAvailableListener(this::onJpegAvailable, bgHandler);

        cm.openCamera(cameraId, new CameraDevice.StateCallback() {        // 行 825
            @Override public void onOpened(CameraDevice d) {
                camera = d;
                try {
                    Surface preview = previewHolder.getSurface();
                    List<Surface> outputs = Arrays.asList(preview,
                            jpegReader.getSurface());                     // 行 470
                    d.createCaptureSession(outputs, new CameraCaptureSession.StateCallback() {
                        @Override public void onConfigured(CameraCaptureSession s) {
                            session = s;
                            if (onReady != null) onReady.run();
                        }
                        @Override public void onConfigureFailed(CameraCaptureSession s) { }
                    }, bgHandler);                                            // 行 243
                } catch (CameraAccessException e) {
                    throw new RuntimeException(e);
                }
            }
            @Override public void onDisconnected(CameraDevice d) { d.close(); }
            @Override public void onError(CameraDevice d, int error) { d.close(); }
        }, bgHandler);
    }

    public void capture(File outFile, int displayRotation) throws CameraAccessException {
        if (camera == null || session == null) return;
        CaptureRequest.Builder builder =
                camera.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE); // 行 1211
        builder.addTarget(jpegReader.getSurface());
        builder.set(CaptureRequest.JPEG_ORIENTATION,
                computeJpegOrientation(displayRotation));                        // 行 2636
        builder.set(CaptureRequest.JPEG_QUALITY, (byte) 95);                    // 行 2650
        pendingFile = outFile;                                                   // 先登记目标文件，避免回帧早于赋值
        session.capture(builder.build(), null, bgHandler);                       // 行 363
    }

    private File pendingFile;
    private final Date pendingTime = new Date();

    private void onJpegAvailable(ImageReader reader) {
        Image image = null;
        try {
            image = reader.acquireLatestImage();                              // 行 506
            if (image == null) return;
            ByteBuffer buf = image.getPlanes()[0].getBuffer();
            byte[] jpeg = new byte[buf.remaining()];
            buf.get(jpeg);
            File target = pendingFile;
            if (target == null) return;
            bgHandler.post(() -> postProcess(jpeg, target));
        } finally {
            if (image != null) image.close();
        }
    }

    private void postProcess(byte[] jpeg, File outFile) {
        Bitmap bitmap = null;
        try {
            bitmap = BitmapFactory.decodeByteArray(jpeg, 0, jpeg.length);
            if (bitmap == null) {
                writeRaw(jpeg, outFile);
                return;
            }
            bitmap = rotateByExifIfNeeded(bitmap, jpeg); // 先按 EXIF 旋正，再画字
            painter.draw(bitmap, new Date());            // 画水印
            try (OutputStream os = new FileOutputStream(outFile)) {
                bitmap.compress(Bitmap.CompressFormat.JPEG, 95, os); // 行 1434
            }
            fixExif(outFile);
        } catch (Throwable t) {
            writeRaw(jpeg, outFile);                    // 失败保留原图
        } finally {
            if (bitmap != null) bitmap.recycle();
        }
    }

    private Bitmap rotateByExifIfNeeded(Bitmap src, byte[] jpeg) {
        try {
            ExifInterface exif = new ExifInterface(new ByteArrayInputStream(jpeg)); // 行 1586
            int orientation = exif.getAttributeInt(ExifInterface.TAG_ORIENTATION,  // 行 127
                    ExifInterface.ORIENTATION_NORMAL);
            Matrix matrix = new Matrix();
            switch (orientation) {
                case ExifInterface.ORIENTATION_ROTATE_90:  matrix.postRotate(90); break;
                case ExifInterface.ORIENTATION_ROTATE_180: matrix.postRotate(180); break;
                case ExifInterface.ORIENTATION_ROTATE_270: matrix.postRotate(270); break;
                case ExifInterface.ORIENTATION_FLIP_HORIZONTAL: matrix.postScale(-1, 1); break;
                case ExifInterface.ORIENTATION_FLIP_VERTICAL:   matrix.postScale(1, -1); break;
                case ExifInterface.ORIENTATION_TRANSPOSE:
                    matrix.postRotate(90); matrix.postScale(-1, 1); break;
                case ExifInterface.ORIENTATION_TRANSVERSE:
                    matrix.postRotate(270); matrix.postScale(-1, 1); break;
                default: return src;
            }
            Bitmap rotated = Bitmap.createBitmap(src, 0, 0,
                    src.getWidth(), src.getHeight(), matrix, true);
            if (rotated != src) src.recycle();
            return rotated;
        } catch (Throwable t) {
            return src;                                  // EXIF 异常时保留原图
        }
    }

    private void fixExif(File file) {
        try {
            ExifInterface exif = new ExifInterface(file.getAbsolutePath()); // 行 1509
            exif.setAttribute(ExifInterface.TAG_ORIENTATION, "0");           // 行 1786
            exif.setAttribute(ExifInterface.TAG_DATETIME,
                    new java.text.SimpleDateFormat("yyyy:MM:dd HH:mm:ss", Locale.US)
                            .format(new Date()));
            exif.saveAttributes();                                           // 行 2092
        } catch (IOException ignored) { }
    }

    private int computeJpegOrientation(int displayRotation) {
        int deviceRotation = displayRotation * 90;
        if (isFrontCamera()) {
            return (sensorOrientation + deviceRotation) % 360;
        }
        return (sensorOrientation - deviceRotation + 360) % 360;
    }

    private boolean isFrontCamera() {
        // 简化：由 open 时传入；示例默认后摄
        return false;
    }

    private Size chooseJpegSize(Size[] sizes) {
        Size best = sizes[0];
        for (Size s : sizes) {
            if (s.getWidth() * s.getHeight() > best.getWidth() * best.getHeight()) best = s;
        }
        return best;
    }

    private void writeRaw(byte[] data, File file) {
        try (OutputStream os = new FileOutputStream(file)) { os.write(data); }
        catch (IOException ignored) { }
    }

    public void close() {
        if (session != null) { session.close(); session = null; }
        if (camera != null) { camera.close(); camera = null; }
        if (jpegReader != null) { jpegReader.close(); jpegReader = null; }
        bgThread.quitSafely();
    }
}
```

### 5.6 功能开关

```java
// 系统 App 可用 SystemProperties；普通 App 改用 Settings.Global
static boolean watermarkEnabled() {
    try {
        Class<?> sp = Class.forName("android.os.SystemProperties");
        return (Boolean) sp.getMethod("getBoolean", String.class, boolean.class)
                .invoke(null, "persist.sys.camera.demo.watermark", false);
    } catch (Throwable t) {
        return false;
    }
}
```

关闭时 `WatermarkCaptureController` 直接把 `ImageReader` 的 JPEG 原样落盘，不做解码/绘制/编码。

## 6. 集成编译

**普通 App（Android Studio）**：

```gradle
android {
    compileSdk 33
    defaultConfig { minSdk 30; targetSdk 33 }
}
dependencies {
    implementation "androidx.exifinterface:exifinterface:1.3.6"
}
```

**系统 App（源码树内）**：

```bp
android_app {
    name: "CameraWatermarkDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    jni_libs: [],
}
```

**属性声明**（`system/sepolicy/private/property_contexts` 或厂商对应文件）：

```text
persist.sys.camera.demo.watermark u:object_r:system_prop:s0 exact bool
```

**权限**（`AndroidManifest.xml`）：

```xml
<uses-permission android:name="android.permission.CAMERA"/>
<uses-permission android:name="android.permission.READ_EXTERNAL_STORAGE"/>
<uses-permission android:name="android.permission.WRITE_EXTERNAL_STORAGE"/>
```

## 7. 验证方法

```bash
# 1. 打开开关
adb root
adb shell setprop persist.sys.camera.demo.watermark true
adb shell getprop persist.sys.camera.demo.watermark

# 2. 拍一张，拉回来
adb shell ls /sdcard/DCIM/Camera/
adb pull /sdcard/DCIM/Camera/<最新>.jpg ./

# 3. 看 EXIF 方向与时间
exiftool <文件>.jpg | grep -E "Orientation|Date"

# 4. 看像素尺寸与文件大小
python -c "from PIL import Image; im=Image.open('<文件>.jpg'); print(im.size, im.mode)"
```

**预期现象**：

- 预览左下角有时间 + 设备号，右下角 Logo；预览帧率与关闭开关时一致（Overlay 零拷贝）。
- 落盘 JPEG 同样带水印，方向与预览一致；EXIF Orientation 为 0 或与像素一致。
- 关闭开关后，照片无水印，文件大小与原生一致。
- 连续拍 20 张不 OOM、不 ANR。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 水印字倒了 | 先画字后旋转，或 EXIF 又被加了一次方向 | 看 `JPEG_ORIENTATION` 与 `TAG_ORIENTATION` | 先旋正 Bitmap 再画，写回方向 0 |
| 水印左右反 | 前置摄像头镜像未处理 | 对比预览与成片 | 前置按镜像矩阵翻转 |
| 拍照黑图 | 后处理异常吞掉原图 | 看 logcat 与文件大小 | catch 里回退 `writeRaw` |
| OOM | 4000×3000 Bitmap 占用约 48MB，连续拍未回收 | `dumpsys meminfo` | 及时 `recycle`，限制并发，按需采样 |
| 预览卡顿 | 在预览路径做了解码/绘制 | `dumpsys gfxinfo` | 预览只用 Overlay View |
| 水印位置随屏幕变 | 用了屏幕坐标而非图片坐标 | 对比不同分辨率 | 按 Bitmap 宽高比例计算 |
| 开关不生效 | 属性未声明/SELinux 拒绝 | `logcat -b all | grep avc` | 补 `property_contexts` 与 sepolicy |
| EXIF 时间被覆盖 | `saveAttributes` 前的字段被重写 | exiftool 对比 | 只改需要的字段，其余保留 |

## 9. 风险回退

- **功能开关**：`persist.sys.camera.demo.watermark`，默认 `false`；关闭即走原生 JPEG 落盘。
- **代码回退**：`WatermarkCaptureController.postProcess` 直接 `writeRaw`；或把 `painter.draw` 注释掉。
- **降级策略**：
  - Logo 资源缺失：只画文字，不崩溃。
  - 解码失败/OOM：保留原图。
  - EXIF 写入失败：照片仍可用，只是元数据不全。
- **灰度**：按机型/项目配置开关，先在台架跑 20 张连拍 + 1 小时预览。

## 10. 延伸问答

**Q1. 水印为什么不做在 HAL？**
A：HAL 加业务水印会让每个项目改厂商代码，升级/回退都困难；App 后处理可配置、可关闭。

**Q2. 预览水印为什么不用同一套 Canvas？**
A：预览 30fps，每帧解码/绘制/编码会打满 CPU；Overlay View 只画一层文字，零像素拷贝。

**Q3. 录像水印怎么做？**
A：Camera2 `PRIVATE` → `SurfaceTexture` → GL shader 叠水印 → `MediaCodec.createInputSurface`（`MediaCodec.java:2308`）。不要编码后再解压。

**Q4. 水印能防篡改吗？**
A：不能。普通 JPEG 水印可被 PS；需要服务端存证、数字签名或区块链。水印只是「可见标识」。

**Q5. 为什么 EXIF 方向要写 0？**
A：像素已经旋正，再保留非 0 方向会被看图软件二次旋转。写 0 表示「像素即最终方向」。

**Q6. 前置摄像头水印为什么镜像？**
A：前置预览通常镜像，成片不镜像；如果按预览坐标画字，成片会左右反。要在成片坐标系画，或按镜像矩阵翻转。

**Q7. 连续拍照怎么避免 OOM？**
A：`ImageReader` `maxImages` 设 2、及时 `close`、Bitmap 及时 `recycle`、后处理串行化，不要每张起新线程。

**Q8. 水印字体大小怎么适配不同分辨率？**
A：按图片短边比例计算，不要写死 px；例如 `textSize = shortSide * 0.025f`。

**Q9. 水印透明度怎么调？**
A：`Paint.setAlpha`；但 JPEG 不支持透明，最终会与背景混合，建议先画半透明黑底再画白字。

**Q10. 这个 Demo 能直接用于车机量产吗？**
A：不能直接量产。需要补：多摄像头适配、前后置镜像、GPS/时间来源、存储权限与文件命名、异常恢复、长时间压测。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ImageReader.newInstance` | `frameworks/base/media/java/android/media/ImageReader.java` | 137 |
| `ImageReader.getSurface` | 同上 | 470 |
| `ImageReader.acquireLatestImage` | 同上 | 506 |
| `CameraManager.openCamera` | `frameworks/base/core/java/android/hardware/camera2/CameraManager.java` | 825 |
| `CameraDevice.createCaptureSession` | `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java` | 243 |
| `CameraDevice.createCaptureRequest` | 同上 | 1211 |
| `CameraCaptureSession.capture` | `frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java` | 363 |
| `CaptureRequest.JPEG_ORIENTATION` | `frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java` | 2636 |
| `CaptureRequest.JPEG_QUALITY` | 同上 | 2650 |
| `CameraCharacteristics.SENSOR_ORIENTATION` | `frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java` | 4372 |
| `Canvas.drawText` | `frameworks/base/graphics/java/android/graphics/Canvas.java` | 2111 |
| `Bitmap.compress` | `frameworks/base/graphics/java/android/graphics/Bitmap.java` | 1434 |
| `ExifInterface` 构造 | `frameworks/base/media/java/android/media/ExifInterface.java` | 1509 |
| `ExifInterface.setAttribute` | 同上 | 1786 |
| `ExifInterface.saveAttributes` | 同上 | 2092 |
| `ExifInterface.TAG_ORIENTATION` | 同上 | 127 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
