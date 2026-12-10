# Camera2 录像完整 Demo（Demo 03）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/media/java/android/media/MediaRecorder.java`、`MediaCodec.java`、`MediaMuxer.java`、`AudioRecord.java`、`frameworks/base/core/java/android/hardware/camera2/CameraDevice.java`。
> 一句话摘要：录像有两条路——`MediaRecorder` 把「相机 Surface → 编码 → 封装」全包了，适合快速落地；`MediaCodec + MediaMuxer` 把编码器和封装器拆开，适合做码流控制、双路录像、自定义封装。两条路在 Camera2 侧都只是「多一个输出 Surface」。

---

## 1. 场景与需求

### 1.1 车载录像场景

| 场景 | 分辨率/帧率 | 码率 | 特殊要求 |
|---|---|---|---|
| DVR 循环录像 | 1080p@30 | 8~12Mbps | 分段、覆盖旧文件、断电可恢复 |
| 倒车辅助录像 | 720p@30 | 4~6Mbps | 与倒车预览并发，低延迟 |
| 事件取证 | 1080p@30 + 音频 | 8Mbps | 事件前后各 10s 缓存 |
| 座舱监控 | 720p@15 | 2Mbps | 长时间、低功耗、可远程拉流 |

### 1.2 功能需求

1. 预览 + 录像并发，录像时预览不中断。
2. 支持音频录制（MIC），音视频时间戳对齐。
3. 输出 MP4（H.264 + AAC），文件可被标准播放器/`ffprobe` 识别。
4. 支持手动停止、异常停止、分段切换。
5. 提供 `MediaRecorder` 与 `MediaCodec` 两套实现，按场景选型。
6. 属性开关控制，可一键停录并释放相机。

### 1.3 非功能需求

- 编码/封装在独立线程，不阻塞 Camera2 回调线程。
- 长时间录像内存平稳，不累积 `MediaCodec` buffer。
- 停止顺序正确：先停相机请求，再送 EOS，再停封装，最后释放。

---

## 2. AOSP 原生实现全景

### 2.1 两条录像链路

```mermaid
graph TD
    CAM["Camera2 会话"]
    MR["MediaRecorder"]
    MC["MediaCodec 视频编码器"]
    AC["MediaCodec 音频编码器"]
    MX["MediaMuxer 封装"]
    AR["AudioRecord 采集"]
    FILE["MP4 文件"]
    CAM -->|Surface| MR --> FILE
    CAM -->|InputSurface| MC --> MX
    AR --> AC --> MX
    MX --> FILE
```

**评述**：`MediaRecorder` 内部同样走 `MediaCodec` 与 `MediaMuxer`，只是把状态机、音视频轨、封装都封装好了；`MediaCodec` 路线把这三件事暴露给 App，换来码率、关键帧、双路、自定义封装的控制权。

### 2.2 `MediaRecorder` 状态机

```mermaid
stateDiagram-v2
    [*] --> Initial
    Initial --> DataSourceConfigured: setVideoSource 与 setAudioSource
    DataSourceConfigured --> OutputFormatConfigured: setOutputFormat
    OutputFormatConfigured --> EncoderConfigured: setVideoEncoder 与 setAudioEncoder
    EncoderConfigured --> Prepared: prepare
    Prepared --> Recording: start
    Recording --> Prepared: stop
    Prepared --> Initial: reset
    Recording --> Initial: reset
```

顺序不能乱：`setOutputFormat` 之前才能设源；`prepare` 之后才能 `getSurface` 与 `start`（`MediaRecorder.java:221` 注释明确「May only be called after prepare」）。

### 2.3 关键 API 与锚点

| API | 作用 | 锚点 |
|---|---|---|
| `MediaRecorder.setVideoSource` | 视频源设为 SURFACE | `MediaRecorder.java:801` |
| `MediaRecorder.setAudioSource` | 音频源设为 MIC | `MediaRecorder.java:740` |
| `setOutputFormat` | 容器格式 | `MediaRecorder.java:966` |
| `setVideoEncoder` / `setAudioEncoder` | 编码器 | `MediaRecorder.java:1062` / `:1049` |
| `setVideoSize` / `setVideoFrameRate` | 分辨率/帧率 | `MediaRecorder.java:979` / `:995` |
| `setVideoEncodingBitRate` | 码率 | `MediaRecorder.java:1142` |
| `setOrientationHint` | 方向 | `MediaRecorder.java:909` |
| `getSurface` | 给相机用的输入 Surface | `MediaRecorder.java:221` |
| `prepare` | 进入 Prepared | `MediaRecorder.java:1308` |
| `MediaCodec.createEncoderByType` | 创建编码器 | `MediaCodec.java:1930` |
| `MediaCodec.configure` | 配置格式 | `MediaCodec.java:2126` |
| `MediaCodec.createInputSurface` | 编码器输入 Surface | `MediaCodec.java:2308` |
| `MediaCodec.start` / `stop` | 启停 | `MediaCodec.java:2321` / `:2337` |
| `dequeueOutputBuffer` | 取编码输出 | `MediaCodec.java:3564` |
| `MediaMuxer.addTrack` | 加轨 | `MediaMuxer.java:632` |
| `MediaMuxer.start` / `writeSampleData` / `stop` | 封装 | `MediaMuxer.java:460` / `:693` / `:478` |
| `AudioRecord.read` | 读 PCM | `AudioRecord.java:1447` |

### 2.4 相机侧怎么接

Camera2 只认 `Surface`。`MediaRecorder.getSurface()` 与 `MediaCodec.createInputSurface()` 都返回一个 `Surface`，把它和预览 Surface 一起传给 `CameraDevice.createCaptureSession`（`CameraDevice.java:243`），再对录像 Surface 发 `TEMPLATE_RECORD`（`:104`）的重复请求即可。

---

## 3. 原生能力边界

### 3.1 原生支持

- H.264/H.265/VP8 编码（以设备支持的 `MediaCodecList` 为准）。
- AAC 音频编码与 MP4/TS/WebM 封装（`MediaMuxer` 支持 MP4/WebM/3GP）。
- 帧率、码率、关键帧间隔、方向提示。
- 编码器输入 Surface，零拷贝从相机到编码器。

### 3.2 原生不负责

| 需求 | 边界 | 本 Demo 处理 |
|---|---|---|
| 循环覆盖 | 不管理文件生命周期 | DVR 业务层做分段与删除 |
| 断电恢复 | MP4 的 moov 可能没写完 | 定期 `stop/start` 分段，或写 TS |
| 双路录像 | API 不保证并发组合 | 查 HAL 的 stream combination，失败降分辨率 |
| 音视频绝对同步 | 不保证跨设备时钟 | 用 `AudioRecord.getTimestamp` 校正 |
| 码流自定义封装 | `MediaMuxer` 只支持固定容器 | 自己解析编码输出写裸流 |

### 3.3 本基线差异

| 项 | 说明 |
|---|---|
| 编码器 | MTK 平台有硬件 H.264/H.265 编码器，`MediaCodecList` 里按 `OMX.MTK`/`c2.mtk` 前缀识别 |
| 相机 HAL | HIDL 2.6；录像 Surface 走 `Camera3OutputStream` 到 BufferQueue |
| 并发 | 1080p 录像 + 1080p 预览 + JPEG 三路可能不被支持，需降预览分辨率 |

---

## 4. 方案选型

### 4.1 MediaRecorder vs MediaCodec

| 维度 | MediaRecorder | MediaCodec + MediaMuxer |
|---|---|---|
| 代码量 | 少 | 多 |
| 控制粒度 | 低 | 高（码率/关键帧/双路/裸流） |
| 音视频同步 | 内部处理 | 自己做 |
| 双路录像 | 不支持 | 可做（两个编码器） |
| 异常恢复 | 较弱 | 可自己补 |
| 适用 | 快速落地、单路 | DVR、事件取证、远程拉流 |

### 4.2 编码格式

| 格式 | 优点 | 缺点 | 建议 |
|---|---|---|---|
| H.264 | 兼容性最好 | 同画质码率略高 | **默认** |
| H.265 | 省带宽/存储 | 老设备解码兼容性差 | 高端车机可选 |
| MPEG-4 | 低端编码器支持 | 画质差 | 不推荐 |

### 4.3 封装

| 容器 | 特点 | 适用 |
|---|---|---|
| MP4 | 通用、可拖动 | 取证文件 |
| TS | 抗断电、易切段 | DVR 循环录像 |
| 裸 H.264 | 无容器、需自己解析 | 推流/远程 |

Demo 用 MP4，便于验证；DVR 产品建议 TS 或「短 MP4 分段」。

---

## 5. 完整实现

### 5.1 工程结构

```text
CameraRecordDemo/
  Android.bp
  AndroidManifest.xml
  src/com/demo/camera/record/
    RecordActivity.java
    MediaRecorderController.java
    MediaCodecRecorder.java
    DemoFlags.java
```

### 5.2 属性开关

```java
// src/com/demo/camera/record/DemoFlags.java
package com.demo.camera.record;

import android.content.Context;
import android.os.SystemProperties;
import android.provider.Settings;

public final class DemoFlags {
    public static final String PROP_RECORD = "persist.sys.camera.demo.record.enabled";
    public static final String SETTING_RECORD = "camera_demo_record_enabled";

    private DemoFlags() {}

    public static boolean recordEnabled(Context ctx) {
        boolean def = Settings.Global.getInt(ctx.getContentResolver(), SETTING_RECORD, 1) == 1;
        return SystemProperties.getBoolean(PROP_RECORD, def);
    }
}
```

```bash
adb shell setprop persist.sys.camera.demo.record.enabled false
adb shell setprop persist.sys.camera.demo.record.enabled true
```

### 5.3 方案 A：MediaRecorder 完整实现

```java
// src/com/demo/camera/record/MediaRecorderController.java
package com.demo.camera.record;

import android.content.Context;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.media.MediaRecorder;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.ParcelFileDescriptor;
import android.util.Log;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;

import java.io.File;
import java.io.IOException;
import java.util.Arrays;
import java.util.List;

/** MediaRecorder 路线：预览 + 录像，音视频由框架内部封装。 */
public final class MediaRecorderController implements SurfaceHolder.Callback {
    private static final String TAG = "CameraDemoRecord";
    private static final int WIDTH = 1280;
    private static final int HEIGHT = 720;
    private static final int FPS = 30;
    private static final int BITRATE = 8_000_000;

    private final Context mContext;
    private final SurfaceView mSurfaceView;
    private HandlerThread mThread;
    private Handler mHandler;
    private CameraManager mCameraManager;
    private CameraDevice mDevice;
    private CameraCaptureSession mSession;
    private CaptureRequest.Builder mBuilder;
    private MediaRecorder mRecorder;
    private Surface mPreviewSurface;
    private Surface mRecordSurface;
    private File mOutput;
    private boolean mRecording;
    private boolean mStarted;

    public MediaRecorderController(Context ctx, SurfaceView view) {
        mContext = ctx.getApplicationContext();
        mSurfaceView = view;
        mSurfaceView.getHolder().addCallback(this);
    }

    public void start() {
        if (mStarted || !DemoFlags.recordEnabled(mContext)) return;
        mStarted = true;
        mThread = new HandlerThread("CameraRecord");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mCameraManager = (CameraManager) mContext.getSystemService(Context.CAMERA_SERVICE);
        if (mSurfaceView.getHolder().getSurface().isValid()) openCamera();
    }

    public void stop() {
        if (!mStarted) return;
        stopRecording();
        mStarted = false;
        if (mSession != null) { mSession.close(); mSession = null; }
        if (mDevice != null) { mDevice.close(); mDevice = null; }
        if (mThread != null) {
            mThread.quitSafely();
            try { mThread.join(1000); } catch (InterruptedException ignored) { }
            mThread = null;
            mHandler = null;
        }
    }

    @Override public void surfaceCreated(SurfaceHolder h) { if (mStarted) openCamera(); }
    @Override public void surfaceChanged(SurfaceHolder h, int f, int w, int hgt) { }
    @Override public void surfaceDestroyed(SurfaceHolder h) { stopRecording(); }

    private void openCamera() {
        if (mDevice != null) return;
        try {
            String id = mCameraManager.getCameraIdList()[0];                       // :216
            mCameraManager.openCamera(id, mStateCallback, mHandler);               // :825
        } catch (CameraAccessException | SecurityException e) {
            Log.e(TAG, "openCamera failed", e);
        }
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
        mPreviewSurface = mSurfaceView.getHolder().getSurface();
        try {
            mBuilder = mDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW); // :1211
            mBuilder.addTarget(mPreviewSurface);
            mBuilder.set(CaptureRequest.CONTROL_AF_MODE,
                    CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);              // :1598
            mBuilder.set(CaptureRequest.CONTROL_AE_MODE,
                    CaptureRequest.CONTROL_AE_MODE_ON);                           // :1369
            // 录像未开始时只有预览一路输出
            mDevice.createCaptureSession(Arrays.asList(mPreviewSurface),
                    sessionCallback, mHandler);                                    // :243
        } catch (CameraAccessException e) {
            Log.e(TAG, "createSession failed", e);
        }
    }

    private final CameraCaptureSession.StateCallback sessionCallback =
            new CameraCaptureSession.StateCallback() {
        @Override public void onConfigured(CameraCaptureSession session) {
            mSession = session;
            if (!mRecording) {
                try { session.setRepeatingRequest(mBuilder.build(), null, mHandler); } // :601
                catch (CameraAccessException e) { Log.e(TAG, "preview failed", e); }
            }
        }
        @Override public void onConfigureFailed(CameraCaptureSession session) {
            Log.e(TAG, "configure failed");
        }
    };

    /** 开始录像：新建 MediaRecorder，重建带录像 Surface 的会话。 */
    public boolean startRecording() {
        if (!mStarted || mRecording) return false;
        try {
            mOutput = new File(mContext.getExternalFilesDir(null),
                    "DVR_" + System.currentTimeMillis() + ".mp4");
            mRecorder = new MediaRecorder();
            mRecorder.setVideoSource(MediaRecorder.VideoSource.SURFACE);           // :801
            mRecorder.setAudioSource(MediaRecorder.AudioSource.MIC);               // :740
            mRecorder.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4);          // :966
            mRecorder.setVideoEncoder(MediaRecorder.VideoEncoder.H264);            // :1062
            mRecorder.setAudioEncoder(MediaRecorder.AudioEncoder.AAC);             // :1049
            mRecorder.setVideoSize(WIDTH, HEIGHT);                                 // :979
            mRecorder.setVideoFrameRate(FPS);                                      // :995
            mRecorder.setVideoEncodingBitRate(BITRATE);                            // :1142
            mRecorder.setOrientationHint(0);                                       // :909
            mRecorder.setOutputFile(mOutput.getAbsolutePath());                    // :1259
            mRecorder.prepare();                                                   // :1308
            mRecordSurface = mRecorder.getSurface();                               // :221

            // 预览 + 录像两路输出重建会话
            List<Surface> outputs = Arrays.asList(mPreviewSurface, mRecordSurface);
            mDevice.createCaptureSession(outputs, new CameraCaptureSession.StateCallback() { // :243
                @Override public void onConfigured(CameraCaptureSession session) {
                    mSession = session;
                    try {
                        CaptureRequest.Builder record =
                                mDevice.createCaptureRequest(CameraDevice.TEMPLATE_RECORD); // :104
                        record.addTarget(mPreviewSurface);
                        record.addTarget(mRecordSurface);
                        record.set(CaptureRequest.CONTROL_AF_MODE,
                                CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);
                        record.set(CaptureRequest.CONTROL_AE_MODE,
                                CaptureRequest.CONTROL_AE_MODE_ON);
                        session.setRepeatingRequest(record.build(), null, mHandler);     // :601
                        mRecorder.start();
                        mRecording = true;
                        Log.i(TAG, "recording -> " + mOutput);
                    } catch (CameraAccessException | IllegalStateException e) {
                        Log.e(TAG, "start recording failed", e);
                    }
                }
                @Override public void onConfigureFailed(CameraCaptureSession session) {
                    Log.e(TAG, "record configure failed");
                }
            }, mHandler);
            return true;
        } catch (IOException | IllegalStateException | CameraAccessException e) {
            Log.e(TAG, "prepare recorder failed", e);
            releaseRecorder();
            return false;
        }
    }

    /** 停止录像：先停请求，再停 recorder，最后回预览会话。 */
    public void stopRecording() {
        if (!mRecording) return;
        mRecording = false;
        if (mSession != null) {
            try { mSession.stopRepeating(); } catch (CameraAccessException ignored) { }
        }
        try {
            mRecorder.stop();
            Log.i(TAG, "recording stopped " + mOutput);
        } catch (RuntimeException e) {
            Log.e(TAG, "recorder stop failed, file may be broken", e);
        } finally {
            releaseRecorder();
        }
        // 回到纯预览
        if (mDevice != null && mPreviewSurface != null) {
            try {
                mDevice.createCaptureSession(Arrays.asList(mPreviewSurface),
                        sessionCallback, mHandler);
            } catch (CameraAccessException e) {
                Log.e(TAG, "restore preview failed", e);
            }
        }
    }

    private void releaseRecorder() {
        if (mRecorder != null) {
            try { mRecorder.reset(); } catch (RuntimeException ignored) { }
            mRecorder.release();
            mRecorder = null;
        }
        if (mRecordSurface != null) {
            mRecordSurface.release();
            mRecordSurface = null;
        }
    }
}
```

### 5.4 方案 B：MediaCodec + MediaMuxer 完整实现

```java
// src/com/demo/camera/record/MediaCodecRecorder.java
package com.demo.camera.record;

import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.media.MediaMuxer;
import android.media.MediaRecorder;
import android.os.SystemClock;
import android.util.Log;
import android.view.Surface;

import java.io.File;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * MediaCodec 路线：视频走 Surface 输入，音频走 AudioRecord + AAC 编码，
 * 两个轨道共用 MediaMuxer。所有 PTS 归一化到各自首帧，保证相对同步。
 */
public final class MediaCodecRecorder {
    private static final String TAG = "CameraDemoCodecRec";
    private static final String MIME_VIDEO = MediaFormat.MIMETYPE_VIDEO_AVC;
    private static final String MIME_AUDIO = MediaFormat.MIMETYPE_AUDIO_AAC;
    private static final int SAMPLE_RATE = 48000;
    private static final int CHANNEL_COUNT = 1;

    private final File mOutput;
    private final int mWidth;
    private final int mHeight;
    private final int mBitRate;
    private final int mFrameRate;

    private MediaCodec mVideoCodec;
    private MediaCodec mAudioCodec;
    private MediaMuxer mMuxer;
    private Surface mInputSurface;
    private AudioRecord mAudioRecord;

    private final AtomicBoolean mRunning = new AtomicBoolean(false);
    private Thread mVideoDrainThread;
    private Thread mAudioThread;
    private int mVideoTrack = -1;
    private int mAudioTrack = -1;
    private boolean mMuxerStarted;
    private long mFirstVideoPtsUs = -1;
    private long mFirstAudioPtsUs = -1;
    private long mAudioSamples;

    public MediaCodecRecorder(File output, int width, int height, int bitRate, int fps) {
        mOutput = output;
        mWidth = width;
        mHeight = height;
        mBitRate = bitRate;
        mFrameRate = fps;
    }

    /** 必须在 Camera2 createCaptureSession 之前调用，拿到输入 Surface。 */
    public Surface prepareVideo() throws IOException {
        MediaFormat format = MediaFormat.createVideoFormat(MIME_VIDEO, mWidth, mHeight);
        format.setInteger(MediaFormat.KEY_COLOR_FORMAT,                            // MediaFormat.java:455
                MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);             // :459
        format.setInteger(MediaFormat.KEY_BIT_RATE, mBitRate);                     // :433
        format.setInteger(MediaFormat.KEY_FRAME_RATE, mFrameRate);                 // :483
        format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);                    // :630
        mVideoCodec = MediaCodec.createEncoderByType(MIME_VIDEO);                  // :1930
        mVideoCodec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE); // :2126
        mInputSurface = mVideoCodec.createInputSurface();                          // :2308
        return mInputSurface;
    }

    public void start() throws IOException {
        mMuxer = new MediaMuxer(mOutput.getAbsolutePath(),
                MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
        mVideoCodec.start();                                                       // :2321
        mRunning.set(true);

        mVideoDrainThread = new Thread(this::drainVideoLoop, "VideoDrain");
        mVideoDrainThread.start();

        prepareAudio();
        mAudioThread = new Thread(this::audioLoop, "AudioCapture");
        mAudioThread.start();
    }

    private void prepareAudio() {
        int minBuf = AudioRecord.getMinBufferSize(SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
        int bufSize = Math.max(minBuf * 2, 4096);
        mAudioRecord = new AudioRecord(MediaRecorder.AudioSource.MIC,             // :316
                SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT, bufSize);
        MediaFormat format = MediaFormat.createAudioFormat(MIME_AUDIO, SAMPLE_RATE,
                CHANNEL_COUNT);
        format.setInteger(MediaFormat.KEY_AAC_PROFILE,
                MediaCodecInfo.CodecProfileLevel.AACObjectLC);
        format.setInteger(MediaFormat.KEY_BIT_RATE, 128_000);
        try {
            mAudioCodec = MediaCodec.createEncoderByType(MIME_AUDIO);
            mAudioCodec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            mAudioCodec.start();
        } catch (IOException e) {
            throw new IllegalStateException("AAC encoder unavailable", e);
        }
    }

    // ---------- 视频编码输出 ----------

    private void drainVideoLoop() {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        boolean eos = false;
        // stop 后 mRunning=false，但仍要继续排空直到 EOS，否则尾帧丢失
        while (mRunning.get() || !eos) {
            int index = mVideoCodec.dequeueOutputBuffer(info, 10_000);             // :3564
            if (index == MediaCodec.INFO_TRY_AGAIN_LATER) continue;
            if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                synchronized (this) {
                    mVideoTrack = mMuxer.addTrack(mVideoCodec.getOutputFormat());  // :632
                    tryStartMuxer();
                }
                continue;
            }
            if (index < 0) continue;
            ByteBuffer buffer = mVideoCodec.getOutputBuffer(index);               // :4096
            if (buffer != null && info.size > 0) {
                buffer.position(info.offset);
                buffer.limit(info.offset + info.size);
                writeSample(true, buffer, info);
            }
            eos = (info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0;
            mVideoCodec.releaseOutputBuffer(index, false);                        // :3609
        }
    }

    // ---------- 音频采集与编码 ----------

    private void audioLoop() {
        byte[] pcm = new byte[4096];
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        mAudioRecord.startRecording();                                             // :1355
        while (mRunning.get()) {
            int read = mAudioRecord.read(pcm, 0, pcm.length);                      // :1447
            if (read <= 0) continue;
            feedAudio(pcm, read);

            int index;
            while ((index = mAudioCodec.dequeueOutputBuffer(info, 0)) >= 0) {
                if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    synchronized (this) {
                        mAudioTrack = mMuxer.addTrack(mAudioCodec.getOutputFormat());
                        tryStartMuxer();
                    }
                    continue;
                }
                ByteBuffer out = mAudioCodec.getOutputBuffer(index);
                if (out != null && info.size > 0) {
                    out.position(info.offset);
                    out.limit(info.offset + info.size);
                    writeSample(false, out, info);
                }
                mAudioCodec.releaseOutputBuffer(index, false);
            }
        }
        mAudioRecord.stop();                                                       // :1398
        mAudioRecord.release();                                                    // :1101
    }

    private void feedAudio(byte[] pcm, int size) {
        int index = mAudioCodec.dequeueInputBuffer(10_000);
        if (index < 0) return;
        ByteBuffer in = mAudioCodec.getInputBuffer(index);
        if (in == null) return;
        in.clear();
        in.put(pcm, 0, size);
        long ptsUs = mAudioSamples * 1_000_000L / SAMPLE_RATE;
        mAudioSamples += size / 2; // 16bit 单声道
        mAudioCodec.queueInputBuffer(index, 0, size, ptsUs, 0);                   // :2658
    }

    // ---------- 封装 ----------

    private void tryStartMuxer() {
        if (mMuxerStarted || mVideoTrack < 0 || mAudioTrack < 0) return;
        mMuxer.start();                                                            // :460
        mMuxerStarted = true;
        Log.i(TAG, "muxer started, videoTrack=" + mVideoTrack + " audioTrack=" + mAudioTrack);
    }

    /** 两个轨道的 PTS 各自减去首帧，避免相机 CLOCK_MONOTONIC 与音频从 0 起算的错位。 */
    private synchronized void writeSample(boolean video, ByteBuffer buffer,
                                          MediaCodec.BufferInfo info) {
        if (!mMuxerStarted || info.size <= 0) return;
        long pts = info.presentationTimeUs;
        if (video) {
            if (mFirstVideoPtsUs < 0) mFirstVideoPtsUs = pts;
            info.presentationTimeUs = Math.max(0, pts - mFirstVideoPtsUs);
            mMuxer.writeSampleData(mVideoTrack, buffer, info);                     // :693
        } else {
            if (mFirstAudioPtsUs < 0) mFirstAudioPtsUs = pts;
            info.presentationTimeUs = Math.max(0, pts - mFirstAudioPtsUs);
            mMuxer.writeSampleData(mAudioTrack, buffer, info);
        }
    }

    public void stop() {
        if (!mRunning.getAndSet(false)) return;
        try { mVideoCodec.signalEndOfInputStream(); } catch (RuntimeException ignored) { }
        join(mVideoDrainThread);
        join(mAudioThread);
        if (mAudioCodec != null) {
            try { mAudioCodec.stop(); } catch (RuntimeException ignored) { }
            mAudioCodec.release();
            mAudioCodec = null;
        }
        if (mVideoCodec != null) {
            try { mVideoCodec.stop(); } catch (RuntimeException ignored) { }       // :2337
            mVideoCodec.release();
            mVideoCodec = null;
        }
        if (mInputSurface != null) { mInputSurface.release(); mInputSurface = null; }
        if (mMuxer != null) {
            try { if (mMuxerStarted) mMuxer.stop(); } catch (RuntimeException e) {
                Log.e(TAG, "muxer stop failed", e);
            }
            mMuxer.release();                                                     // :730
            mMuxer = null;
        }
        Log.i(TAG, "recorder stopped " + mOutput);
    }

    private static void join(Thread t) {
        if (t == null) return;
        try { t.join(2000); } catch (InterruptedException ignored) { }
    }
}
```

### 5.5 Camera2 接入 MediaCodec 输入 Surface

```java
// 关键片段：把编码器 Surface 加进会话
Surface encoderSurface = recorder.prepareVideo();          // MediaCodec 输入
List<Surface> outputs = Arrays.asList(previewSurface, encoderSurface);
device.createCaptureSession(outputs, new CameraCaptureSession.StateCallback() {
    @Override public void onConfigured(CameraCaptureSession session) {
        CaptureRequest.Builder b =
                device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);    // :104
        b.addTarget(previewSurface);
        b.addTarget(encoderSurface);
        session.setRepeatingRequest(b.build(), null, handler);                // :601
        recorder.start();                                                     // 编码器开始排空
    }
    @Override public void onConfigureFailed(CameraCaptureSession session) { }
}, handler);
```

### 5.6 音视频同步要点

| 问题 | 原因 | 处理 |
|---|---|---|
| 音画不同步 | 视频 PTS 来自相机时钟，音频从 0 起算 | 两条轨各自减去首帧 PTS（本 Demo） |
| 长时间漂移 | 音频采样时钟与视频时钟有 ppm 偏差 | 用 `AudioRecord.getTimestamp` 把帧位置映射到 `nanoTime`，周期性校正 |
| 音频超前/滞后 | 先启动视频后启动音频 | 同一时刻启动两者，或记录启动偏差补偿 |
| 封装报错 | 两条轨都拿到 format 前就 `start` | `tryStartMuxer` 等两个 track 都就绪 |

`AudioRecord.getTimestamp` 的用法（API 24+）：

```java
AudioTimestamp ts = new AudioTimestamp();
if (audioRecord.getTimestamp(ts, AudioTimestamp.TIMEBASE_MONOTONIC) == AudioRecord.SUCCESS) {
    long frameNs = ts.nanoTime + (framesSinceTs * 1_000_000_000L / SAMPLE_RATE);
    long ptsUs = (frameNs - mStartNs) / 1000;
}
```

### 5.7 长时间录像的工程约束

1. **分段**：每 1~5 分钟 `stop/start` 一次，降低单文件损坏风险。
2. **磁盘水位**：剩余空间低于阈值时删最旧文件，删除前先 `stop`。
3. **温度**：编码器长时间满载会触发降频，监听 `ThermalService` 或 `PowerManager` 热状态，必要时降码率/帧率。
4. **前台服务**：Android 11+ 后台录像必须 `FOREGROUND_SERVICE_CAMERA` + `FOREGROUND_SERVICE_MICROPHONE`。
5. **断电保护**：MP4 的 `moov` 在 `stop` 时写；DVR 建议 TS 或周期性分段。

---

## 6. 集成编译

### 6.1 Android.bp

```python
android_app {
    name: "CameraRecordDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    product_specific: true,
}
```

```bash
source build/envsetup.sh && lunch <目标产品>-userdebug
mmm packages/apps/CameraRecordDemo -j$(nproc)
adb root && adb remount
adb push $OUT/product/priv-app/CameraRecordDemo/CameraRecordDemo.apk \
    /product/priv-app/CameraRecordDemo/
adb shell stop && adb shell start
```

### 6.2 权限

```xml
<uses-permission android:name="android.permission.CAMERA"/>
<uses-permission android:name="android.permission.RECORD_AUDIO"/>
<uses-permission android:name="android.permission.FOREGROUND_SERVICE"/>
<uses-permission android:name="android.permission.FOREGROUND_SERVICE_CAMERA"/>
<uses-permission android:name="android.permission.FOREGROUND_SERVICE_MICROPHONE"/>
```

---

## 7. 验证方法

### 7.1 功能验证

```bash
# 1. 录像文件
adb shell ls -l /sdcard/Android/data/com.demo.camera.record/files/

# 2. 容器/轨道信息（设备上有 ffprobe 时）
adb shell ffprobe -hide_banner /sdcard/Android/data/com.demo.camera.record/files/DVR_*.mp4
# 期望：Video h264 1280x720 30fps，Audio aac 48000Hz mono

# 3. 时长与首帧
adb shell dumpsys media.codec | grep -i "codec"
adb logcat -s CameraDemoRecord CameraDemoCodecRec MediaCodec MediaMuxer Camera3-Device

# 4. 相机流
adb shell dumpsys media.camera | grep -E "Stream|RECORD|requestCount"
```

### 7.2 预期现象

| 检查项 | 正常表现 |
|---|---|
| 文件 | 有 `.mp4`，大小随时间增长 |
| ffprobe | 视频/音频两条轨，时长误差 < 200ms |
| 预览 | 录像开始/停止时预览短暂重建但不黑屏 |
| 停止 | `recorder stopped`，文件可播放 |
| 断录 | `stopRecording` 后文件仍可播放（MediaRecorder 路线） |

### 7.3 压测

```bash
# 连续录 1 小时，检查内存/fd/文件增长
adb shell dumpsys meminfo com.demo.camera.record | grep -E "TOTAL|Native"
adb shell ls /proc/$(adb shell pidof com.demo.camera.record)/fd | wc -l
adb shell df -h /sdcard
```

---

## 8. 排错表

| 现象 | 原因 | 定位 | 处理 |
|---|---|---|---|
| `prepare failed` | 参数顺序错/分辨率不支持 | logcat `MediaRecorder` | 按状态机顺序，查编码器支持的尺寸 |
| `start failed -19` | 编码器/HAL 资源不足 | `dumpsys media.codec` | 降分辨率/码率，关其他相机 |
| 文件 0 字节 | 没 `stop` 或异常退出 | 日志 | 确保 `stop` 在 `release` 前 |
| 无音频轨 | 没设 `setAudioSource`/权限 | `ffprobe` | 加 RECORD_AUDIO，按顺序设源 |
| 音画不同步 | PTS 原点不同 | 看两条轨首帧 PTS | 用本 Demo 的归一化/时间戳校正 |
| 花屏/绿屏 | 编码器颜色格式不匹配 | `MediaCodec` 日志 | Surface 输入用 `COLOR_FormatSurface` |
| `muxer stop failed` | 轨道没写完整/重复 stop | 日志 | 等 EOS 排空再 stop |
| 录像中预览卡顿 | 三路输出超带宽 | `dumpsys media.camera` | 降预览分辨率或帧率 |

---

## 9. 风险回退

| 风险 | 影响 | 回退 |
|---|---|---|
| 编码器崩溃 | 录像中断、文件损坏 | 分段录像；看门狗重启编码器 |
| 存储写满 | 录像失败、系统告警 | 水位清理；属性关闭录像 |
| 热降频 | 掉帧、花屏 | 动态降码率/帧率 |
| 相机被抢 | 录像中断 | `onDisconnected` 立即 stop 并保存 |

```bash
adb shell setprop persist.sys.camera.demo.record.enabled false
adb shell am force-stop com.demo.camera.record
```

---

## 10. 延伸问答

**Q1：`MediaRecorder.getSurface()` 什么时候能调？**
A：必须在 `prepare()` 之后（`MediaRecorder.java:221` 注释），且 `VideoSource` 为 `SURFACE`；提前调会抛 `IllegalStateException`。

**Q2：为什么录像要重建会话？**
A：会话的输出 Surface 集合在创建时固定；录像多了一路 Surface，必须 `createCaptureSession` 重建。停止录像后再建回纯预览会话。

**Q3：`MediaCodec` 的输入 Surface 为什么能零拷贝？**
A：相机 HAL 输出的 gralloc buffer 直接进编码器的输入队列，编码器按 `COLOR_FormatSurface` 读取 GraphicBuffer，不经过 CPU 拷贝。

**Q4：音视频 PTS 为什么要归一化？**
A：视频 PTS 来自相机/系统单调时钟，音频 PTS 从 0 起算；直接混写会让播放器把音轨放到很晚。两条轨各自减首帧，保证都从 0 开始。

**Q5：长时间录像怎么防文件损坏？**
A：MP4 的 `moov` 在 `stop` 时写，异常断电会丢；DVR 用 TS 封装或每 1~5 分钟分段 MP4。

**Q6：录像和拍照能同时吗？**
A：可以，但要在同一个会话里同时有录像 Surface 和 JPEG Surface；HAL 的 stream combination 必须支持，分辨率可能被裁剪。

**Q7：双路录像怎么做？**
A：两个 `CameraDevice` + 两个编码器 + 两个 `MediaMuxer`；能否并发打开取决于 HAL 的并发流能力，失败时降分辨率/帧率。

**Q8：`MediaCodec` 异步模式比同步模式好吗？**
A：异步回调减少轮询延迟，但代码复杂；DVR 常用同步 + 独立 drain 线程，逻辑直观、易排错。

**Q9：录像方向怎么处理？**
A：`MediaRecorder.setOrientationHint` 只写容器旋转信息；`MediaCodec` 路线要自己写 `MediaFormat.KEY_ROTATION` 或在播放端处理。

**Q10：怎么判断录像真的在出帧？**
A：看 `dumpsys media.camera` 的 requestCount 增长、`MediaCodec` 输出 buffer 数、文件大小增长；三者任一不动就是链路卡住。

---

## 附：与后续 Demo 的衔接

- 硬编码/裸流：把 `MediaMuxer` 换成自己写 `.h264`（Demo 06）。
- DVR 双路：两个 `MediaCodecRecorder` 实例 + 两个相机（Demo 08）。
- CPU 优化：码率、分辨率、编码器选择、drain 线程模型（Demo 11）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
