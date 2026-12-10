# Camera2 硬编码码流完整 Demo（Demo 06）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/media/java/android/media/MediaCodec.java`、`MediaFormat.java`、`MediaMuxer.java`、`frameworks/base/graphics/java/android/graphics/ImageFormat.java`、`frameworks/base/core/java/android/hardware/camera2/CameraDevice.java`。
> 一句话摘要：把 `MediaCodec.createInputSurface()` 返回的 Surface 交给 Camera2，HAL 的 PRIVATE 输出直接进硬件编码器，实现零拷贝；输出既可以封装成 MP4，也可以直接写 Annex-B 裸 H.264 码流。

---

## 1. 场景与需求

### 1.1 车载硬编码场景

| 场景 | 输出 | 关键要求 |
|---|---|---|
| DVR 录像 | MP4/TS | 稳定、分段、低 CPU |
| 远程监控推流 | 裸 H.264/H.265 | 低延迟、可拿 SPS/PPS |
| 事件回溯 | 环形缓冲裸流 | 关键帧对齐、快速切段 |
| 双路录像 | 两路 MP4 | 硬件编码器资源充足 |

### 1.2 功能需求

1. Camera2 输出 PRIVATE 流到编码器输入 Surface，不经过 CPU。
2. 编码 H.264，支持码率、帧率、I 帧间隔配置。
3. 输出两种形态：MP4（MediaMuxer）与裸 `.h264`（Annex-B）。
4. 支持运行中请求关键帧、动态调码率。
5. 正确识别并处理 `BUFFER_FLAG_CODEC_CONFIG`（SPS/PPS）。
6. 属性开关控制，可一键停编。

### 1.3 非功能需求

- 编码 drain 在独立线程，不阻塞相机回调。
- 长时间运行不累积 buffer、不泄漏 fd。
- 停止时先送 EOS，排空后再 `stop/release`。

---

## 2. AOSP 原生实现全景

### 2.1 零拷贝编码链路

```mermaid
graph TD
    CAM["Camera HAL PRIVATE 输出"]
    SURF["编码器 InputSurface"]
    CODEC["MediaCodec 硬件编码"]
    MUX["MediaMuxer 封装"]
    RAW["H264Writer 裸流"]
    MP4["MP4 文件"]
    H264["h264 文件"]
    CAM -->|gralloc buffer 零拷贝| SURF --> CODEC
    CODEC --> MUX --> MP4
    CODEC --> RAW --> H264
```

**评述**：Camera2 不需要知道编码器的存在，它只看到一路 `Surface`。这路 Surface 的消费者是 `MediaCodec` 的输入队列；HAL 输出的 gralloc buffer 通过 `BufferQueue` 直接交给编码器，CPU 不参与像素搬运。

### 2.2 PRIVATE 格式是什么

`ImageFormat.PRIVATE`（`ImageFormat.java:781`）表示「不透明格式」：App 不解释像素，只把 `Surface` 当搬运通道。相机预览、编码器输入、`SurfaceTexture` 都是 PRIVATE 的典型消费者。

对编码场景，App 不需要创建 `ImageReader(PRIVATE)`；直接把 `codec.createInputSurface()` 的 Surface 传给 `createCaptureSession` 即可。

### 2.3 关键 API 与锚点

| API | 作用 | 锚点 |
|---|---|---|
| `MediaCodec.createEncoderByType` | 创建编码器 | `MediaCodec.java:1930` |
| `MediaCodec.configure` | 配置格式 | `MediaCodec.java:2126` |
| `MediaCodec.createInputSurface` | 输入 Surface | `MediaCodec.java:2308` |
| `MediaCodec.start` | 启动 | `MediaCodec.java:2321` |
| `MediaCodec.dequeueOutputBuffer` | 取编码输出 | `MediaCodec.java:3564` |
| `MediaCodec.getOutputBuffer` | 输出 ByteBuffer | `MediaCodec.java:4096` |
| `MediaCodec.releaseOutputBuffer` | 归还 buffer | `MediaCodec.java:3609` |
| `MediaCodec.signalEndOfInputStream` | 送 EOS | `MediaCodec.java:3704` |
| `PARAMETER_KEY_REQUEST_SYNC_FRAME` | 请求关键帧 | `MediaCodec.java:4454` |
| `PARAMETER_KEY_VIDEO_BITRATE` | 动态码率 | `MediaCodec.java:4406` |
| `BUFFER_FLAG_CODEC_CONFIG` | SPS/PPS 标记 | `MediaCodec.java:1674` |
| `BUFFER_FLAG_KEY_FRAME` | 关键帧标记 | `MediaCodec.java:1668` |
| `MediaMuxer.addTrack` | 加视频轨 | `MediaMuxer.java:632` |
| `MediaMuxer.start` | 启动封装 | `MediaMuxer.java:460` |
| `MediaMuxer.writeSampleData` | 写样本 | `MediaMuxer.java:693` |
| `MediaMuxer.setOrientationHint` | 方向 | `MediaMuxer.java:405` |
| `ImageFormat.PRIVATE` | 不透明格式 | `ImageFormat.java:781` |
| `CameraDevice.TEMPLATE_RECORD` | 录像模板 | `CameraDevice.java:104` |
| `CameraCaptureSession.setRepeatingRequest` | 重复请求 | `CameraCaptureSession.java:601` |

### 2.4 编码输出 buffer 的三种 flag

| flag | 含义 | 处理 |
|---|---|---|
| `BUFFER_FLAG_CODEC_CONFIG` | SPS/PPS 等配置 | MP4 由 muxer 自动带；裸流要写进文件 |
| `BUFFER_FLAG_KEY_FRAME` | 关键帧 | 可做切段/预览定位 |
| `BUFFER_FLAG_END_OF_STREAM` | 结束 | 排空后退出 drain 循环 |

---

## 3. 原生能力边界

### 3.1 原生支持

- H.264/H.265/VP8/VP9 硬件编码（以 `MediaCodecList` 为准）。
- Surface 输入零拷贝。
- 动态码率、请求关键帧、时间戳偏移、暂停输入。
- MP4/WebM/3GP 封装。

### 3.2 原生不负责

| 需求 | 边界 | 本 Demo 处理 |
|---|---|---|
| 裸流封装 | `MediaMuxer` 只出容器 | 自己写 `.h264` |
| 切片/索引 | 不生成关键帧索引 | 记录关键帧 PTS，自建索引 |
| 编码器故障恢复 | 只报 error | 看门狗重建编码器 |
| 音视频同步 | 视频编码器不管音频 | 参见 Demo 03 |

### 3.3 本基线差异

| 项 | 说明 |
|---|---|
| 编码器 | MTK 平台有 c2.mtk/OMX.MTK 硬件编码器，`MediaCodecList` 可查 |
| 相机 HAL | HIDL 2.6，PRIVATE 流由 `Camera3OutputStream` 输出 |
| 并发 | 多路 1080p 编码可能受编码器实例数限制 |

---

## 4. 方案选型

### 4.1 输出形态

| 形态 | 优点 | 缺点 | 适用 |
|---|---|---|---|
| MP4 | 通用、可拖动 | 断电易损坏 | 取证文件 |
| TS | 抗断电、易切段 | 体积略大 | DVR 循环录像 |
| 裸 H.264 | 最省、易推流 | 无容器、需自己解析 | 远程预览/推流 |

### 4.2 输入方式

| 方式 | 拷贝 | 适用 |
|---|---|---|
| `createInputSurface` + Camera2 PRIVATE | 零拷贝 | **推荐** |
| `queueInputBuffer` 喂 YUV | 一次 CPU 拷贝 | 需要预处理（水印/算法） |
| `ImageReader` YUV + 软编 | 两次拷贝 | 无硬件编码器兜底 |

### 4.3 编码器选择

```java
MediaCodecList list = new MediaCodecList(MediaCodecList.REGULAR_CODECS);
for (MediaCodecInfo info : list.getCodecInfos()) {
    if (!info.isEncoder()) continue;
    for (String type : info.getSupportedTypes()) {
        if (type.equals(MediaFormat.MIMETYPE_VIDEO_AVC)) {
            // 优先 hardwareAccelerated，再看 colorFormats 是否含 COLOR_FormatSurface
        }
    }
}
```

不要硬编码 `"video/avc"` 到某个厂商编码器名；用 `createEncoderByType` 让框架选。

---

## 5. 完整实现

### 5.1 工程结构

```text
CameraEncodeDemo/
  Android.bp
  AndroidManifest.xml
  src/com/demo/camera/encode/
    EncodeActivity.java
    SurfaceEncoder.java
    H264Writer.java
    DemoFlags.java
```

### 5.2 属性开关

```java
// src/com/demo/camera/encode/DemoFlags.java
package com.demo.camera.encode;

import android.content.Context;
import android.os.SystemProperties;
import android.provider.Settings;

public final class DemoFlags {
    public static final String PROP_ENCODE = "persist.sys.camera.demo.encode.enabled";
    public static final String SETTING_ENCODE = "camera_demo_encode_enabled";

    private DemoFlags() {}

    public static boolean encodeEnabled(Context ctx) {
        boolean def = Settings.Global.getInt(ctx.getContentResolver(), SETTING_ENCODE, 1) == 1;
        return SystemProperties.getBoolean(PROP_ENCODE, def);
    }
}
```

```bash
adb shell setprop persist.sys.camera.demo.encode.enabled false
```

### 5.3 编码器封装

```java
// src/com/demo/camera/encode/SurfaceEncoder.java
package com.demo.camera.encode;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.media.MediaMuxer;
import android.os.Bundle;
import android.util.Log;
import android.view.Surface;

import java.io.File;
import java.io.IOException;
import java.nio.ByteBuffer;

/**
 * Surface 输入编码器：
 * - muxToMp4=true  -> MediaMuxer 封装 MP4
 * - muxToMp4=false -> 写 Annex-B 裸 H.264
 */
public final class SurfaceEncoder {
    private static final String TAG = "CameraDemoEncode";
    private static final String MIME = MediaFormat.MIMETYPE_VIDEO_AVC;

    private final int mWidth;
    private final int mHeight;
    private final int mBitRate;
    private final int mFrameRate;
    private final boolean mMuxToMp4;
    private final File mOutput;

    private MediaCodec mCodec;
    private Surface mInputSurface;
    private MediaMuxer mMuxer;
    private H264Writer mRawWriter;
    private int mTrackIndex = -1;
    private boolean mMuxerStarted;
    private Thread mDrainThread;
    private volatile boolean mRunning;

    public SurfaceEncoder(File output, int width, int height,
                          int bitRate, int frameRate, boolean muxToMp4) {
        mOutput = output;
        mWidth = width;
        mHeight = height;
        mBitRate = bitRate;
        mFrameRate = frameRate;
        mMuxToMp4 = muxToMp4;
    }

    /** 必须在 createCaptureSession 之前调用。 */
    public Surface prepare() throws IOException {
        MediaFormat format = MediaFormat.createVideoFormat(MIME, mWidth, mHeight);
        format.setInteger(MediaFormat.KEY_COLOR_FORMAT,                            // MediaFormat.java:455
                MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);             // :459
        format.setInteger(MediaFormat.KEY_BIT_RATE, mBitRate);                     // :433
        format.setInteger(MediaFormat.KEY_FRAME_RATE, mFrameRate);                 // :483
        format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);                    // :630

        mCodec = MediaCodec.createEncoderByType(MIME);                             // :1930
        mCodec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);    // :2126
        mInputSurface = mCodec.createInputSurface();                               // :2308
        return mInputSurface;
    }

    public void start() throws IOException {
        if (mMuxToMp4) {
            mMuxer = new MediaMuxer(mOutput.getAbsolutePath(),
                    MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
            mMuxer.setOrientationHint(0);                                          // :405
        } else {
            mRawWriter = new H264Writer(mOutput);
        }
        mCodec.start();                                                            // :2321
        mRunning = true;
        mDrainThread = new Thread(this::drainLoop, "EncodeDrain");
        mDrainThread.start();
    }

    private void drainLoop() {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        boolean eos = false;
        while (mRunning || !eos) {
            int index = mCodec.dequeueOutputBuffer(info, 10_000);                  // :3564
            if (index == MediaCodec.INFO_TRY_AGAIN_LATER) continue;

            if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                onOutputFormatChanged();
                continue;
            }
            if (index < 0) continue;

            ByteBuffer buffer = mCodec.getOutputBuffer(index);                     // :4096
            if (buffer != null && info.size > 0) {
                buffer.position(info.offset);
                buffer.limit(info.offset + info.size);
                writeOutput(buffer, info);
            }
            boolean isEos = (info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0;
            mCodec.releaseOutputBuffer(index, false);                              // :3609
            if (isEos) {
                eos = true;
                break;
            }
        }
        Log.i(TAG, "drain loop exit");
    }

    private void onOutputFormatChanged() {
        if (!mMuxToMp4) return;
        synchronized (this) {
            if (mMuxerStarted) return;
            mTrackIndex = mMuxer.addTrack(mCodec.getOutputFormat());               // :632
            mMuxer.start();                                                        // :460
            mMuxerStarted = true;
            Log.i(TAG, "muxer started track=" + mTrackIndex);
        }
    }

    private synchronized void writeOutput(ByteBuffer buffer, MediaCodec.BufferInfo info) {
        boolean codecConfig = (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0; // :1674
        if (mMuxToMp4) {
            // MP4 由 muxer 从 OutputFormat 取 SPS/PPS，不写 codec-config buffer
            if (!mMuxerStarted || codecConfig) return;
            mMuxer.writeSampleData(mTrackIndex, buffer, info);                     // :693
        } else {
            // 裸流必须把 SPS/PPS 写进去，否则解码器无法初始化
            mRawWriter.write(buffer, info);
        }
    }

    /** 运行中请求一个关键帧，用于切段/快速定位。 */
    public void requestSyncFrame() {
        Bundle params = new Bundle();
        params.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);             // :4454
        try { mCodec.setParameters(params); } catch (IllegalStateException e) {
            Log.w(TAG, "request sync frame failed", e);
        }
    }

    /** 运行中动态调码率。 */
    public void updateBitRate(int bps) {
        Bundle params = new Bundle();
        params.putInt(MediaCodec.PARAMETER_KEY_VIDEO_BITRATE, bps);                // :4406
        try { mCodec.setParameters(params); } catch (IllegalStateException e) {
            Log.w(TAG, "update bitrate failed", e);
        }
    }

    public void stop() {
        if (!mRunning) return;
        mRunning = false;
        try { mCodec.signalEndOfInputStream(); } catch (RuntimeException ignored) { } // :3704
        if (mDrainThread != null) {
            try { mDrainThread.join(2000); } catch (InterruptedException ignored) { }
            mDrainThread = null;
        }
        if (mCodec != null) {
            try { mCodec.stop(); } catch (RuntimeException ignored) { }            // :2337
            mCodec.release();
            mCodec = null;
        }
        if (mInputSurface != null) { mInputSurface.release(); mInputSurface = null; }
        if (mMuxer != null) {
            try { if (mMuxerStarted) mMuxer.stop(); } catch (RuntimeException e) {  // :478
                Log.e(TAG, "muxer stop failed", e);
            }
            mMuxer.release();                                                      // :730
            mMuxer = null;
        }
        if (mRawWriter != null) { mRawWriter.close(); mRawWriter = null; }
        Log.i(TAG, "encoder stopped " + mOutput);
    }
}
```

### 5.4 裸 H.264 写入器

```java
// src/com/demo/camera/encode/H264Writer.java
package com.demo.camera.encode;

import android.media.MediaCodec;

import java.io.BufferedOutputStream;
import java.io.Closeable;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.ByteBuffer;

/**
 * 写 Annex-B 裸流：编码器输出的 buffer 已经带 00 00 00 01 起始码，
 * 直接按顺序写即可；SPS/PPS（CODEC_CONFIG）必须写在最前面。
 */
public final class H264Writer implements Closeable {
    private final BufferedOutputStream mOut;

    public H264Writer(File file) throws IOException {
        mOut = new BufferedOutputStream(new FileOutputStream(file), 1 << 16);
    }

    public synchronized void write(ByteBuffer buffer, MediaCodec.BufferInfo info) {
        if (info.size <= 0) return;
        try {
            byte[] data = new byte[info.size];
            buffer.get(data);
            mOut.write(data);
        } catch (IOException e) {
            android.util.Log.e("CameraDemoEncode", "write h264 failed", e);
        }
    }

    @Override public synchronized void close() {
        try { mOut.flush(); mOut.close(); } catch (IOException ignored) { }
    }
}
```

### 5.5 Camera2 接入

```java
// src/com/demo/camera/encode/EncodeActivity.java
package com.demo.camera.encode;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.widget.FrameLayout;

import java.io.File;
import java.util.Arrays;
import java.util.List;

public final class EncodeActivity extends Activity {
    private static final int W = 1280, H = 720, FPS = 30, BITRATE = 8_000_000;

    private SurfaceView mPreview;
    private HandlerThread mThread;
    private Handler mHandler;
    private CameraDevice mDevice;
    private CameraCaptureSession mSession;
    private SurfaceEncoder mEncoder;
    private boolean mRaw = false;   // false=MP4, true=裸 h264

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        FrameLayout root = new FrameLayout(this);
        mPreview = new SurfaceView(this);
        root.addView(mPreview, new FrameLayout.LayoutParams(-1, -1));
        setContentView(root);

        mThread = new HandlerThread("CameraEncode");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mPreview.getHolder().addCallback(new SurfaceHolder.Callback() {
            @Override public void surfaceCreated(SurfaceHolder holder) { startAll(); }
            @Override public void surfaceChanged(SurfaceHolder h, int f, int w, int hh) { }
            @Override public void surfaceDestroyed(SurfaceHolder holder) { stopAll(); }
        });
        if (checkSelfPermission(Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, 1001);
        }
    }

    private void startAll() {
        if (!DemoFlags.encodeEnabled(this)) return;
        try {
            File out = new File(getExternalFilesDir(null),
                    mRaw ? "camera_" + System.currentTimeMillis() + ".h264"
                         : "camera_" + System.currentTimeMillis() + ".mp4");
            mEncoder = new SurfaceEncoder(out, W, H, BITRATE, FPS, !mRaw);
            Surface encoderSurface = mEncoder.prepare();
            mEncoder.start();

            CameraManager cm = (CameraManager) getSystemService(CAMERA_SERVICE);
            cm.openCamera(cm.getCameraIdList()[0], new CameraDevice.StateCallback() {
                @Override public void onOpened(CameraDevice camera) {
                    mDevice = camera;
                    createSession(camera, encoderSurface);
                }
                @Override public void onDisconnected(CameraDevice camera) { camera.close(); }
                @Override public void onError(CameraDevice camera, int error) {
                    camera.close();
                }
            }, mHandler);
        } catch (Exception e) {
            android.util.Log.e("CameraDemoEncode", "start failed", e);
        }
    }

    private void createSession(CameraDevice device, Surface encoderSurface) {
        Surface preview = mPreview.getHolder().getSurface();
        List<Surface> outputs = Arrays.asList(preview, encoderSurface);
        try {
            device.createCaptureSession(outputs, new CameraCaptureSession.StateCallback() {
                @Override public void onConfigured(CameraCaptureSession session) {
                    mSession = session;
                    try {
                        CaptureRequest.Builder b =
                                device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD); // :104
                        b.addTarget(preview);
                        b.addTarget(encoderSurface);
                        b.set(CaptureRequest.CONTROL_AF_MODE,
                                CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);
                        b.set(CaptureRequest.CONTROL_AE_MODE,
                                CaptureRequest.CONTROL_AE_MODE_ON);
                        session.setRepeatingRequest(b.build(), null, mHandler);          // :601
                    } catch (CameraAccessException e) {
                        android.util.Log.e("CameraDemoEncode", "repeating failed", e);
                    }
                }
                @Override public void onConfigureFailed(CameraCaptureSession session) { }
            }, mHandler);
        } catch (CameraAccessException e) {
            android.util.Log.e("CameraDemoEncode", "session failed", e);
        }
    }

    private void stopAll() {
        if (mSession != null) { mSession.close(); mSession = null; }
        if (mDevice != null) { mDevice.close(); mDevice = null; }
        if (mEncoder != null) { mEncoder.stop(); mEncoder = null; }
    }

    @Override protected void onDestroy() {
        stopAll();
        if (mThread != null) { mThread.quitSafely(); mThread = null; }
        super.onDestroy();
    }
}
```

### 5.6 关键设计说明

1. **PRIVATE 是「不透明」不是「私有格式」**：相机和编码器只交换 gralloc handle，App 不解释像素。
2. **`BUFFER_FLAG_CODEC_CONFIG` 必须区别对待**：MP4 的 muxer 会从 `OutputFormat` 取 SPS/PPS，重复写会污染；裸流必须写，否则播放器无法解码。
3. **EOS 之后再 `stop`**：`signalEndOfInputStream`（`:3704`）让编码器排空最后一帧；直接 `stop` 会丢尾帧。
4. **关键帧请求是「尽快」不是「立刻」**：`PARAMETER_KEY_REQUEST_SYNC_FRAME`（`:4454`）由编码器决定何时插入。
5. **drain 线程与相机回调线程分离**：编码输出可能阻塞，不能卡住 Camera2 的 `onCaptureCompleted`。

---

## 6. 集成编译

### 6.1 Android.bp

```python
android_app {
    name: "CameraEncodeDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    product_specific: true,
}
```

```bash
source build/envsetup.sh && lunch <目标产品>-userdebug
mmm packages/apps/CameraEncodeDemo -j$(nproc)
adb root && adb remount
adb push $OUT/product/priv-app/CameraEncodeDemo/CameraEncodeDemo.apk \
    /product/priv-app/CameraEncodeDemo/
adb shell stop && adb shell start
```

### 6.2 权限

```xml
<uses-permission android:name="android.permission.CAMERA"/>
```

---

## 7. 验证方法

### 7.1 MP4 验证

```bash
adb shell ls -l /sdcard/Android/data/com.demo.camera.encode/files/
adb shell ffprobe -hide_banner /sdcard/Android/data/com.demo.camera.encode/files/camera_*.mp4
# 期望：Video: h264, 1280x720, 30 fps
adb logcat -s CameraDemoEncode MediaCodec MediaMuxer Camera3-Device
```

### 7.2 裸流验证

```bash
adb pull /sdcard/Android/data/com.demo.camera.encode/files/camera_xxx.h264 .
ffprobe camera_xxx.h264
# 期望识别为 h264，分辨率 1280x720
ffplay -f h264 camera_xxx.h264
```

### 7.3 关键帧/码率验证

```bash
# 请求关键帧后，ffprobe 看关键帧间隔
ffprobe -select_streams v -show_frames -show_entries frame=pict_type,pts_time \
        -of csv camera_xxx.mp4 | grep -n "I"
# 动态码率：看文件增长速率变化
watch -n 1 'adb shell ls -l /sdcard/Android/data/com.demo.camera.encode/files/'
```

### 7.4 预期现象

| 检查项 | 正常表现 |
|---|---|
| MP4 | 可播放，时长与录制一致 |
| 裸流 | ffprobe 识别 h264，首帧为 I |
| CPU | 硬编路径 CPU 明显低于软编 |
| 停止 | 文件完整，无 0 字节 |
| 关键帧请求 | 1s 内出现 I 帧 |

---

## 8. 排错表

| 现象 | 原因 | 定位 | 处理 |
|---|---|---|---|
| 无编码输出 | 编码器 Surface 没加进会话 | `configure failed` | 把 `encoderSurface` 加进 outputs |
| 绿屏/花屏 | 颜色格式不对 | `MediaCodec` 日志 | Surface 输入必须 `COLOR_FormatSurface` |
| MP4 无法播放 | muxer 没 start/没 stop | `muxer` 日志 | 等 `INFO_OUTPUT_FORMAT_CHANGED` 再 start |
| 裸流无法解码 | 缺 SPS/PPS | `ffprobe` 报错 | 把 CODEC_CONFIG buffer 写进文件 |
| 文件越来越大但无画面 | 只写了 config/空帧 | 文件头检查 | 过滤 `info.size<=0` |
| `stop` 卡住 | drain 线程没退出 | 线程栈 | EOS 后 join 超时，强制 release |
| 编码器创建失败 | 实例数被占满 | `MediaCodecList` | 释放其他编码器，降分辨率 |
| 关键帧请求无效 | 编码器不支持运行中请求 | 日志 | 改用 `KEY_I_FRAME_INTERVAL` 固定间隔 |

---

## 9. 风险回退

| 风险 | 影响 | 回退 |
|---|---|---|
| 编码器卡死 | 录像停止、文件损坏 | 看门狗 2s 无输出则重建 |
| 裸流切段错位 | 片段无法解码 | 切段前请求关键帧，等 I 帧再切 |
| 多路编码资源不足 | 第二路失败 | 降分辨率/帧率，或改软编 |
| 文件写满 | 录像失败 | 水位清理，属性关闭编码 |

```bash
adb shell setprop persist.sys.camera.demo.encode.enabled false
adb shell am force-stop com.demo.camera.encode
```

---

## 10. 延伸问答

**Q1：`ImageFormat.PRIVATE` 和编码器 Surface 是什么关系？**
A：PRIVATE 表示不透明像素格式；编码器 Surface 就是它的消费者。App 不需要创建 ImageReader，直接把 Surface 交给相机。

**Q2：为什么这条路径是零拷贝？**
A：相机 HAL 输出的 gralloc buffer 通过 BufferQueue 直接交给编码器，编码器按 GraphicBuffer 读取，CPU 不碰像素。

**Q3：MP4 和裸流对 SPS/PPS 的处理为什么不同？**
A：MP4 的 `MediaMuxer` 从 `OutputFormat` 里取 SPS/PPS 写进 `avcC`；裸流没有容器，必须把 `CODEC_CONFIG` buffer 原样写进文件。

**Q4：`INFO_OUTPUT_FORMAT_CHANGED` 之前能拿到数据吗？**
A：可能拿到 codec-config，但没有有效图像帧；必须等 format changed 后 `addTrack/start` 才能写样本。

**Q5：`signalEndOfInputStream` 之后还要做什么？**
A：继续 drain 直到看到 `BUFFER_FLAG_END_OF_STREAM`，再 `stop/release`；否则尾帧丢失。

**Q6：怎么动态切码率？**
A：`setParameters` 传 `PARAMETER_KEY_VIDEO_BITRATE`（`:4406`），部分编码器需要 1~2 个 GOP 才生效。

**Q7：怎么保证切段从关键帧开始？**
A：切段前 `requestSyncFrame`，在输出里等到 `BUFFER_FLAG_KEY_FRAME` 再关闭当前文件、开新文件。

**Q8：硬编和软编怎么选？**
A：优先硬编（CPU 低、功耗低）；硬编不支持的分辨率/格式或需要特殊 ROI 时用软编兜底。

**Q9：编码器输入 Surface 能同时给预览吗？**
A：不能，一个 Surface 只能有一个消费者；预览和编码各用一个 Surface，一起加进会话。

**Q10：裸流文件怎么快速校验完整性？**
A：`ffprobe` 能识别分辨率/帧数；再抽查首尾 NAL 是否有 `00 00 00 01` 起始码，首包应含 SPS/PPS。

---

## 附：与后续 Demo 的衔接

- 录像封装：MP4 + 音频轨见 Demo 03。
- CPU 优化：硬编是最大的 CPU 优化项（Demo 11）。
- 绕过 Camera2：AVB 摄像头也可以把帧填进编码器 Surface（Demo 12）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
