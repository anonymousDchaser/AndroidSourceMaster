# DVR 双路录像 Demo

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`camera/09_customization` 案例八「DVR 双路录像」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录。
> **一句话结论**：双路录像本质是「两个 CameraDevice + 两个编码器 + 一套带宽/温度预算」。能不能开起来由 `getConcurrentCameraIds` 与 `isConcurrentSessionConfigurationSupported` 决定，能不能稳住由编码器与 buffer 策略决定。

---

## 1. 场景与需求

### 1.1 业务场景

行车记录仪常见形态：

- 前录 + 后录同时进行，前录 1080p30，后录 720p30。
- 倒车时后录画面同时送中控显示。
- 碰撞锁定片段，需要保留前后各 10 秒。
- 熄火后延时关机，最后一段必须完整落盘。

### 1.2 约束

| 约束 | 典型值 | 影响 |
|---|---|---|
| 并发相机 | 2 路 | 需要 HAL 支持 concurrent streaming |
| 编码能力 | 2 个硬件编码器或 1 硬 1 软 | 软编会吃 CPU |
| 存储带宽 | eMMC/UFS 持续写 | 码率过高会掉帧 |
| 温度 | 车内高温 | 长时间录像会降频 |
| 功耗 | 熄火后电池供电 | 需要低功耗策略 |

### 1.3 验收指标

| 指标 | 目标 |
|---|---|
| 双路同时录制 | 连续 30 分钟不掉流 |
| 单路码率偏差 | ±10% |
| 音视频同步 | ±100ms |
| 掉帧率 | <0.5% |
| 文件可播放 | 断电后最后一段可恢复（moov 前置或分段） |

---

## 2. AOSP 原生实现全景

### 2.1 并发能力查询

```mermaid
sequenceDiagram
    participant App as DVR 应用
    participant CM as CameraManager
    participant CS as CameraService
    participant HAL as CameraHAL
    App->>CM: getConcurrentCameraIds
    CM->>CS: getConcurrentCameraIds
    CS->>HAL: ICameraProvider 2.6 getConcurrentStreamingCameraIds
    HAL-->>CS: 相机 ID 组合列表
    CS-->>App: Set of Set
    App->>CM: isConcurrentSessionConfigurationSupported
    CM->>CS: 查询组合是否支持
    CS->>HAL: isConcurrentStreamCombinationSupported
    HAL-->>App: true 或 false
```

实测锚点：

- `CameraManager.getConcurrentCameraIds`：`frameworks/base/core/java/android/hardware/camera2/CameraManager.java:283`。
- `CameraManager.isConcurrentSessionConfigurationSupported`：同上 `:319`。
- HIDL 2.6 `getConcurrentStreamingCameraIds`：`hardware/interfaces/camera/provider/2.6/ICameraProvider.hal:101`。
- HIDL 2.6 `isConcurrentStreamCombinationSupported`：同上 `:149`。
- `Camera3Device::configureStreams`：`frameworks/av/services/camera/libcameraservice/device3/Camera3Device.cpp:1322`。

### 2.2 双路数据流

```mermaid
graph LR
    C1["Camera 0 前录"] --> S1["Surface 1"]
    C2["Camera 1 后录"] --> S2["Surface 2"]
    S1 --> E1["MediaCodec H264 编码器 1"]
    S2 --> E2["MediaCodec H264 编码器 2"]
    E1 --> M1["MediaMuxer 1"]
    E2 --> M2["MediaMuxer 2"]
    M1 --> F1["前录 mp4"]
    M2 --> F2["后录 mp4"]
```

两路完全独立，只有相机 HAL、内存带宽、编码器资源是共享的。

### 2.3 编码器输入方式

| 方式 | 路径 | 优点 | 缺点 |
|---|---|---|---|
| `MediaRecorder.getSurface` | Camera → MediaRecorder | 简单 | 控制粒度粗（见 `MediaRecorder.java:221`） |
| `MediaCodec.createInputSurface` | Camera → MediaCodec | 可控、可多路（见 `MediaCodec.java:2308`） | 需要自己封装 MediaMuxer |

推荐 `MediaCodec`，便于双路统一管理与断点恢复。

---

## 3. 原生能力边界

| 能力 | 原生支持 | 说明 |
|---|---|---|
| 查询并发相机组合 | ✅ | `getConcurrentCameraIds` |
| 查询具体流组合 | ✅ | `isConcurrentSessionConfigurationSupported` |
| 双路硬件编码 | ⚠️ | 取决于芯片编码器数量 |
| 自动降码率 | ❌ | 应用自己实现 |
| 断电文件恢复 | ❌ | 需要分段录制或特殊封装 |
| 音视频同步 | ⚠️ | 需要统一时钟源，Camera 与 AudioRecord 时间戳对齐 |

---

## 4. 方案选型

### 4.1 相机组合

| 方案 | 说明 | 风险 |
|---|---|---|
| 两个独立物理相机 | 前/后各一路 | 需要 HAL 支持并发 |
| logical multi-camera | 一个逻辑相机多物理流 | 取决于厂商实现 |
| 单路 + 裁切 | 只开一路，软件裁两份 | 画质/视角损失 |

优先查 `getConcurrentCameraIds`，拿到组合后再查流配置。

### 4.2 编码策略

| 策略 | CPU | 画质 | 适用 |
|---|---|---|---|
| 双硬编 | 低 | 好 | 旗舰平台 |
| 一硬一软 | 中 | 中 | 硬件编码器不足 |
| 双软编 | 高 | 可调 | 不推荐，除非低分辨率 |

### 4.3 文件策略

| 策略 | 断电恢复 | 复杂度 |
|---|---|---|
| 单文件录制 | 差 | 低 |
| 1 分钟分段 | 好 | 中 |
| 环形缓冲 + 事件锁定 | 最好 | 高 |

推荐 1 分钟分段 + 事件锁定，兼顾可靠性与实现成本。

---

## 5. 完整实现

### 5.1 并发能力检查

```java
// app/src/main/java/com/example/dvr/ConcurrentCameraProbe.java
package com.example.dvr;

import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.params.SessionConfiguration;
import android.util.Log;

import java.util.ArrayList;
import java.util.List;
import java.util.Set;

public final class ConcurrentCameraProbe {
    private static final String TAG = "DvrProbe";

    public static List<String> findPair(CameraManager manager) throws CameraAccessException {
        List<String> result = new ArrayList<>();
        Set<Set<String>> combos = manager.getConcurrentCameraIds();
        for (Set<String> combo : combos) {
            if (combo.size() >= 2) {
                result.addAll(combo);
                Log.i(TAG, "concurrent combo=" + combo);
                return result;
            }
        }
        Log.w(TAG, "no concurrent combo, fallback to sequential");
        return result;
    }

    public static boolean supports(CameraManager manager, String id,
                                   SessionConfiguration config) {
        try {
            return manager.isConcurrentSessionConfigurationSupported(
                    java.util.Collections.singletonMap(id, config));
        } catch (CameraAccessException e) {
            Log.e(TAG, "query failed", e);
            return false;
        }
    }
}
```

> 说明：`isConcurrentSessionConfigurationSupported` 的入参是「cameraId → SessionConfiguration」映射，不同版本签名可能不同，编译前用 IDE 跳转确认。

### 5.2 单路录像器

```java
// app/src/main/java/com/example/dvr/VideoRecorder.java
package com.example.dvr;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.media.MediaMuxer;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Log;
import android.view.Surface;

import java.io.File;
import java.io.IOException;
import java.nio.ByteBuffer;

public final class VideoRecorder {
    private static final String TAG = "DvrRecorder";
    private static final String MIME = MediaFormat.MIMETYPE_VIDEO_AVC;

    private final int mWidth;
    private final int mHeight;
    private final int mBitRate;
    private final int mFrameRate;

    private MediaCodec mCodec;
    private MediaMuxer mMuxer;
    private Surface mInputSurface;
    private HandlerThread mThread;
    private Handler mHandler;
    private int mTrackIndex = -1;
    private boolean mMuxerStarted;
    private long mLastPtsUs;

    public VideoRecorder(int width, int height, int bitRate, int frameRate) {
        mWidth = width;
        mHeight = height;
        mBitRate = bitRate;
        mFrameRate = frameRate;
    }

    public Surface prepare(File output) throws IOException {
        MediaFormat format = MediaFormat.createVideoFormat(MIME, mWidth, mHeight);
        format.setInteger(MediaFormat.KEY_COLOR_FORMAT,
                MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        format.setInteger(MediaFormat.KEY_BIT_RATE, mBitRate);
        format.setInteger(MediaFormat.KEY_FRAME_RATE, mFrameRate);
        format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
        format.setInteger(MediaFormat.KEY_BITRATE_MODE,
                MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_VBR);

        mCodec = MediaCodec.createEncoderByType(MIME);
        mCodec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        mInputSurface = mCodec.createInputSurface();
        mCodec.start();

        mMuxer = new MediaMuxer(output.getAbsolutePath(),
                MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
        mMuxerStarted = false;
        mTrackIndex = -1;
        mLastPtsUs = 0;

        mThread = new HandlerThread("DvrEncoder");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mHandler.post(this::drainLoop);
        return mInputSurface;
    }

    private void drainLoop() {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        while (true) {
            int index = mCodec.dequeueOutputBuffer(info, 10_000);
            if (index == MediaCodec.INFO_TRY_AGAIN_LATER) {
                continue;
            }
            if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                if (!mMuxerStarted) {
                    mTrackIndex = mMuxer.addTrack(mCodec.getOutputFormat());
                    mMuxer.start();
                    mMuxerStarted = true;
                }
                continue;
            }
            if (index < 0) {
                continue;
            }
            ByteBuffer buffer = mCodec.getOutputBuffer(index);
            if (buffer != null && info.size > 0) {
                if ((info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) == 0) {
                    buffer.position(info.offset);
                    buffer.limit(info.offset + info.size);
                    if (mMuxerStarted) {
                        mMuxer.writeSampleData(mTrackIndex, buffer, info);
                        mLastPtsUs = info.presentationTimeUs;
                    }
                }
            }
            mCodec.releaseOutputBuffer(index, false);
        }
    }

    public void stop() {
        try {
            if (mCodec != null) {
                mCodec.signalEndOfInputStream();
            }
        } catch (IllegalStateException ignored) {
        }
        if (mHandler != null) {
            mHandler.post(() -> {
                if (mCodec != null) {
                    mCodec.stop();
                    mCodec.release();
                    mCodec = null;
                }
                if (mMuxer != null && mMuxerStarted) {
                    mMuxer.stop();
                    mMuxer.release();
                    mMuxer = null;
                }
                if (mThread != null) {
                    mThread.quitSafely();
                }
            });
        }
    }

    public long lastPtsUs() {
        return mLastPtsUs;
    }
}
```

### 5.3 双路控制器

```java
// app/src/main/java/com/example/dvr/DualCameraRecorder.java
package com.example.dvr;

import android.content.Context;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Log;
import android.view.Surface;

import java.io.File;
import java.io.IOException;
import java.util.ArrayList;
import java.util.List;

public final class DualCameraRecorder {
    private static final String TAG = "DvrDual";

    private final CameraManager mManager;
    private final Context mContext;
    private final HandlerThread mThread;
    private final Handler mHandler;
    private final List<CameraDevice> mDevices = new ArrayList<>();
    private final List<CameraCaptureSession> mSessions = new ArrayList<>();
    private final List<VideoRecorder> mRecorders = new ArrayList<>();

    public DualCameraRecorder(Context context) {
        mContext = context.getApplicationContext();
        mManager = (CameraManager) mContext.getSystemService(Context.CAMERA_SERVICE);
        mThread = new HandlerThread("DvrDual");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
    }

    public void start(File frontFile, File rearFile) throws Exception {
        List<String> ids = ConcurrentCameraProbe.findPair(mManager);
        if (ids.size() < 2) {
            throw new IllegalStateException("no concurrent camera pair");
        }
        startOne(ids.get(0), frontFile, 1920, 1080);
        startOne(ids.get(1), rearFile, 1280, 720);
    }

    private void startOne(String id, File file, int w, int h) throws Exception {
        VideoRecorder recorder = new VideoRecorder(w, h, 8_000_000, 30);
        Surface surface = recorder.prepare(file);
        mRecorders.add(recorder);

        mManager.openCamera(id, new CameraDevice.StateCallback() {
            @Override
            public void onOpened(CameraDevice camera) {
                mDevices.add(camera);
                createSession(camera, surface);
            }

            @Override
            public void onDisconnected(CameraDevice camera) {
                camera.close();
                Log.w(TAG, "disconnected " + id);
            }

            @Override
            public void onError(CameraDevice camera, int error) {
                camera.close();
                Log.e(TAG, "error " + id + " code=" + error);
            }
        }, mHandler);
    }

    private void createSession(CameraDevice camera, Surface surface) {
        try {
            camera.createCaptureSession(java.util.Collections.singletonList(surface),
                    new CameraCaptureSession.StateCallback() {
                        @Override
                        public void onConfigured(CameraCaptureSession session) {
                            mSessions.add(session);
                            try {
                                CaptureRequest.Builder builder =
                                        camera.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
                                builder.addTarget(surface);
                                session.setRepeatingRequest(builder.build(), null, mHandler);
                            } catch (Exception e) {
                                Log.e(TAG, "submit failed", e);
                            }
                        }

                        @Override
                        public void onConfigureFailed(CameraCaptureSession session) {
                            Log.e(TAG, "configure failed");
                        }
                    }, mHandler);
        } catch (Exception e) {
            Log.e(TAG, "createSession failed", e);
        }
    }

    public void stop() {
        for (CameraCaptureSession session : mSessions) {
            try {
                session.stopRepeating();
                session.close();
            } catch (Exception ignored) {
            }
        }
        mSessions.clear();
        for (CameraDevice device : mDevices) {
            device.close();
        }
        mDevices.clear();
        for (VideoRecorder recorder : mRecorders) {
            recorder.stop();
        }
        mRecorders.clear();
        mThread.quitSafely();
    }
}
```

### 5.4 温度与码率自适应

```java
// 简化策略：温度越高，码率越低、帧率越稳
public int adjustBitRate(int base, float tempC) {
    if (tempC < 60) return base;
    if (tempC < 75) return (int) (base * 0.75f);
    return (int) (base * 0.5f);
}
```

温度可从 `ThermalService`/`ThermalManager` 或厂商节点读取；C 平台定制通常有独立的热管理服务。

---

## 6. 集成编译

```bash
cd packages/apps/DvrApp
mm -j$(nproc)
adb root && adb remount
adb push out/target/product/<product>/system/priv-app/DvrApp/DvrApp.apk \
    /system/priv-app/DvrApp/
adb shell stop && adb shell start
```

系统应用权限：

```xml
<uses-permission android:name="android.permission.CAMERA" />
<uses-permission android:name="android.permission.RECORD_AUDIO" />
<uses-permission android:name="android.permission.WRITE_EXTERNAL_STORAGE" />
```

如果访问外部存储，Android 13 建议使用 `MANAGE_EXTERNAL_STORAGE` 或 MediaStore。

---

## 7. 验证方法

### 7.1 并发能力

```bash
adb shell dumpsys media.camera | grep -i "concurrent\|logical"
```

### 7.2 码流与掉帧

```bash
# 录制 5 分钟后检查文件
adb shell ls -l /sdcard/DCIM/DVR/
adb pull /sdcard/DCIM/DVR/front.mp4
ffprobe -v error -show_streams -show_format front.mp4
```

看 `nb_frames`、`avg_frame_rate`、`bit_rate` 是否达标。

### 7.3 温度与降频

```bash
adb shell dumpsys thermalservice | head -60
adb shell top -m 10
```

### 7.4 断电恢复

录制定时拔电，重新上电后检查：

```bash
ffprobe -v error -show_format last_segment.mp4
```

能读出时长即说明封装可恢复。

---

## 8. 排错表

| 现象 | 可能原因 | 处理 |
|---|---|---|
| `getConcurrentCameraIds` 为空 | HAL 未声明并发组合 | 换组合或降级单路 |
| 第二路 `openCamera` 失败 | 并发相机数超限 | 检查 `ERROR_MAX_CAMERAS_IN_USE`（`CameraDevice.java:1396`） |
| 编码器创建失败 | 硬件编码器不足 | 降分辨率/帧率，或改软编 |
| 录制文件无 moov | 未正常 stop | 分段录制 + 定时 flush |
| 音画不同步 | 时钟源不一致 | 统一用 `elapsedRealtimeNanos` 对齐 |
| 长时间录制掉帧 | 存储带宽/温度 | 降码率、分段、检查 UFS 写入 |
| 倒车时后录中断 | 相机被抢占 | 系统层做优先级仲裁 |

---

## 9. 风险回退

- **并发不可用**：退回单路前录 + 后录低频抓拍，或使用厂商环视通道。
- **硬件编码器不足**：第二路改软编并降分辨率，CPU 占用上升需要监控。
- **温度过高**：按温度阈值逐级降码率/帧率，必要时暂停后录。
- **属性开关**：`persist.sys.dvr.dual.enable=1`，关闭后退回单路。
- **代码回退**：应用层改动可直接替换 APK；HAL 层若改并发声明，需要回滚 manifest 与 HAL 配置。

---

## 10. 延伸问答

**Q1：双路录像一定要两个 CameraDevice 吗？**
不一定。logical multi-camera 可以在一个逻辑相机下开多路物理流，但取决于厂商 HAL 是否实现；通用做法仍是两个 device。

**Q2：`getConcurrentCameraIds` 返回组合就一定能开吗？**
不代表具体流组合一定支持，还要用 `isConcurrentSessionConfigurationSupported` 验证分辨率/格式/帧率组合。

**Q3：为什么推荐 MediaCodec 而不是 MediaRecorder？**
MediaCodec 能拿到编码后的原始码流，便于双路统一封装、分段、断点恢复；MediaRecorder 更像黑盒。

**Q4：双路都用 1080p 可以吗？**
取决于芯片编码器数量与内存带宽，很多平台只能一硬一软或降分辨率；先用 `MediaCodecList` 查能力。

**Q5：录制中如何保证音视频同步？**
Camera 的 `SENSOR_TIMESTAMP` 与 AudioRecord 的 `getTimestamp` 都换算到同一时钟域，封装时用统一基准。

**Q6：断电后文件为什么打不开？**
MP4 的 moov 通常在文件尾，未正常 stop 就不会写入；分段录制或使用支持流式封装的格式可规避。

**Q7：温度高时先降码率还是先降帧率？**
优先降码率，帧率下降会影响取证流畅度；但温度极高时要两者都降。

**Q8：双路录像会影响倒车影像吗？**
会抢相机与带宽。建议系统层做优先级：倒车 > 前录 > 后录，倒车时后录降级或暂停。

**Q9：如何验证没有丢帧？**
对比编码器输入帧数与输出 `nb_frames`，并看 Camera 的 `CaptureResult` 统计；也可用 Perfetto 看 buffer 排队。

**Q10：软编会不会导致系统卡顿？**
会。软编吃 CPU 与大核，建议限制分辨率/帧率，并绑定到小核或独立线程池。

---

## 附：本 Demo 的关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `getConcurrentCameraIds` | `frameworks/base/core/java/android/hardware/camera2/CameraManager.java` | 283 |
| `isConcurrentSessionConfigurationSupported` | 同上 | 319 |
| `openCamera` | 同上 | 825 |
| `createCaptureSession` | `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java` | 243 |
| `TEMPLATE_RECORD` | 同上 | 104 |
| `setRepeatingRequest` | `frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java` | 601 |
| `MediaCodec.configure` | `frameworks/base/media/java/android/media/MediaCodec.java` | 2126 |
| `MediaCodec.createInputSurface` | 同上 | 2308 |
| `MediaRecorder.getSurface` | `frameworks/base/media/java/android/media/MediaRecorder.java` | 221 |
| HIDL 2.6 并发查询 | `hardware/interfaces/camera/provider/2.6/ICameraProvider.hal` | 101 / 149 |
| `Camera3Device::configureStreams` | `.../device3/Camera3Device.cpp` | 1322 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
