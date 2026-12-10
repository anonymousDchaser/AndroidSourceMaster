# Camera 框架 CPU 占用优化 Demo（专项）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`camera/08_performance` 的配套落地篇，独立于 Top10 之外的专项。
> **源码基线**：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录。
> **一句话结论**：相机 CPU 占用高，八成不是「Camera2 本身慢」，而是「多开了一路 YUV」「每帧做软件转换」「请求帧率超过需要」「日志每帧打印」。优化顺序应该是：先量化，再砍路径，最后调参数。

---

## 1. 场景与需求

### 1.1 问题现象

- 相机预览时整机 CPU 占用 20%-40%，发热明显。
- 录像时大核跑满，界面卡顿。
- 多路相机（DVR/环视）同时开，系统出现掉帧、ANR。
- 待机时相机进程仍有周期性唤醒。

### 1.2 优化目标

| 指标 | 目标 |
|---|---|
| 预览 CPU | 相比基线下降 30% 以上 |
| 录像 CPU | 不出现持续 80% 以上单核占用 |
| 首帧时间 | 不因优化变差 |
| 画质 | 主观无可见劣化 |
| 稳定性 | 连续 30 分钟无掉流 |

> 注意：不同平台、分辨率、帧率差异很大，本文只给方法与代码，不给「放之四海皆准」的百分比。

---

## 2. AOSP 原生实现全景

### 2.1 相机路径上的 CPU 消耗点

```mermaid
graph TD
    HAL["Camera HAL 出帧"] --> CS["CameraService 转发"]
    CS --> BQ["BufferQueue"]
    BQ --> SV["SurfaceView 显示"]
    BQ --> IR["ImageReader 取帧"]
    IR --> CV["软件 YUV 转换"]
    BQ --> MC["MediaCodec 编码"]
    CV --> APP["应用处理"]
    APP --> LOG["日志与统计"]
```

| 环节 | 典型开销 | 是否必要 |
|---|---|---|
| HAL 出帧 | ISP/内存带宽 | 必要 |
| CameraService 转发 | Binder + fence | 必要 |
| BufferQueue | 内存拷贝（视格式） | 必要 |
| SurfaceView 显示 | 合成 | 必要 |
| ImageReader YUV | 额外一路流 + 格式转换 | 按需 |
| 软件 YUV→RGB | 每帧数十毫秒 | 通常可避免 |
| MediaCodec | 硬编很低、软编很高 | 按需 |
| 日志 | 每帧打印会显著拖慢 | 可关闭 |

### 2.2 关键锚点

- `CameraManager.openCamera`：`frameworks/base/core/java/android/hardware/camera2/CameraManager.java:825`。
- `CameraDevice.createCaptureSession`：`frameworks/base/core/java/android/hardware/camera2/CameraDevice.java:243`。
- `TEMPLATE_PREVIEW`：同上 `:78`；`TEMPLATE_RECORD`：`:104`。
- `CameraCaptureSession.setRepeatingRequest`：`frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java:601`。
- `ImageReader.newInstance`：`frameworks/base/media/java/android/media/ImageReader.java:137 / 248 / 267`。
- `ImageReader.acquireLatestImage`：同上 `:506`。
- `ImageReader.setOnImageAvailableListener`：同上 `:683`。
- `MediaCodec.createInputSurface`：`frameworks/base/media/java/android/media/MediaCodec.java:2308`。
- `SurfaceView.getHolder`：`frameworks/base/core/java/android/view/SurfaceView.java:302`。
- `Camera3OutputStream::queueBufferToConsumer`：`frameworks/av/services/camera/libcameraservice/device3/Camera3OutputStream.cpp:341`。

### 2.3 先量化，再优化

没有基线的优化都是猜。建议先跑三组数据：

```bash
# 1. 进程级
adb shell top -H -p $(adb shell pidof com.example.camera)

# 2. 系统级
adb shell dumpsys cpuinfo | head -30

# 3. 帧级
adb shell dumpsys gfxinfo com.example.camera framestats
```

再用 Perfetto 抓 10 秒：

```bash
adb shell perfetto -o /data/misc/perfetto-traces/cam.pftrace -t 10s \
  -a 'camera' -a 'gfx' -a 'sched' -a 'freq'
adb pull /data/misc/perfetto-traces/cam.pftrace
```

在 Perfetto 里重点看：

- CameraService 的 `processCaptureRequest` 与 `processCaptureResult` 频率。
- 应用线程的 `YUV`/`convert`/`copy` 调用。
- 大核频率与调度延迟。

---

## 3. 原生能力边界

| 优化点 | 原生支持 | 说明 |
|---|---|---|
| `PRIVATE` 格式预览 | ✅ | 直接送显示，避免 CPU 读像素 |
| 控制请求帧率 | ⚠️ | 通过 `CONTROL_AE_TARGET_FPS_RANGE`，不一定精确 |
| 控制 buffer 数 | ⚠️ | 不能直接指定，受 HAL/Session 配置影响 |
| 硬件编码 | ✅ | `MediaCodec` + Surface 输入 |
| 关闭日志 | ⚠️ | 需要系统属性或代码开关 |
| 线程优先级 | ✅ | `Process.setThreadPriority` |

---

## 4. 方案选型

### 4.1 预览路径

| 方案 | CPU | 延迟 | 适用 |
|---|---|---|---|
| SurfaceView + PRIVATE | 最低 | 最低 | 只看画面（推荐） |
| TextureView + PRIVATE | 中 | 中 | 需要做动画/变换 |
| ImageReader YUV + 软件渲染 | 最高 | 高 | 必须做图像处理 |

### 4.2 取帧路径

| 方案 | 说明 |
|---|---|
| 只在需要时开 ImageReader | 不用时关闭，避免常驻一路流 |
| `maxImages=2` | 够用即可，过大增加内存与延迟 |
| `acquireLatestImage` | 丢弃积压帧，避免越积越多 |
| 独立 HandlerThread | 不阻塞相机回调线程 |

### 4.3 编码路径

| 方案 | CPU |
|---|---|
| `MediaCodec` Surface 输入 + 硬编 | 最低 |
| `MediaRecorder` | 低 |
| 软件编码 | 高，尽量避免 |

---

## 5. 完整实现

### 5.1 优化后的预览控制器

```java
// app/src/main/java/com/example/opt/OptimizedPreview.java
package com.example.opt;

import android.content.Context;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Process;
import android.os.SystemClock;
import android.util.Log;
import android.util.Range;
import android.view.Surface;

import java.util.Collections;

public final class OptimizedPreview {
    private static final String TAG = "OptPreview";
    private static final long LOG_INTERVAL_MS = 5000;

    private final CameraManager mManager;
    private final HandlerThread mThread;
    private final Handler mHandler;
    private CameraDevice mDevice;
    private CameraCaptureSession mSession;
    private long mLastLogMs;

    public OptimizedPreview(Context context) {
        mManager = (CameraManager) context.getSystemService(Context.CAMERA_SERVICE);
        mThread = new HandlerThread("OptPreview", Process.THREAD_PRIORITY_DISPLAY);
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
    }

    public void start(String cameraId, Surface surface) throws Exception {
        mManager.openCamera(cameraId, new CameraDevice.StateCallback() {
            @Override
            public void onOpened(CameraDevice camera) {
                mDevice = camera;
                createSession(surface);
            }

            @Override
            public void onDisconnected(CameraDevice camera) {
                camera.close();
                mDevice = null;
            }

            @Override
            public void onError(CameraDevice camera, int error) {
                camera.close();
                mDevice = null;
                Log.e(TAG, "camera error " + error);
            }
        }, mHandler);
    }

    private void createSession(Surface surface) {
        try {
            mDevice.createCaptureSession(Collections.singletonList(surface),
                    new CameraCaptureSession.StateCallback() {
                        @Override
                        public void onConfigured(CameraCaptureSession session) {
                            mSession = session;
                            submit(surface);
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

    private void submit(Surface surface) {
        try {
            CaptureRequest.Builder builder =
                    mDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
            builder.addTarget(surface);
            // 只显示时用 PRIVATE，不要额外开 YUV
            builder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, new Range<>(30, 30));
            builder.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON);
            builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE);

            mSession.setRepeatingRequest(builder.build(),
                    new CameraCaptureSession.CaptureCallback() {
                        @Override
                        public void onCaptureCompleted(CameraCaptureSession session,
                                                       CaptureRequest request,
                                                       android.hardware.camera2.TotalCaptureResult result) {
                            // 限流日志：每 5 秒最多一条
                            long now = SystemClock.elapsedRealtime();
                            if (now - mLastLogMs > LOG_INTERVAL_MS) {
                                mLastLogMs = now;
                                Long ts = result.get(android.hardware.camera2.CaptureResult.SENSOR_TIMESTAMP);
                                Log.d(TAG, "frame ts=" + ts);
                            }
                        }
                    }, mHandler);
        } catch (Exception e) {
            Log.e(TAG, "submit failed", e);
        }
    }

    public void stop() {
        if (mSession != null) {
            try {
                mSession.stopRepeating();
                mSession.close();
            } catch (Exception ignored) {
            }
        }
        if (mDevice != null) {
            mDevice.close();
            mDevice = null;
        }
        mThread.quitSafely();
    }
}
```

### 5.2 按需 YUV 取帧（用完即关）

```java
// app/src/main/java/com/example/opt/OnDemandYuvReader.java
package com.example.opt;

import android.media.Image;
import android.media.ImageReader;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Log;

import java.nio.ByteBuffer;

public final class OnDemandYuvReader {
    private static final String TAG = "YuvReader";

    private ImageReader mReader;
    private HandlerThread mThread;
    private Handler mHandler;
    private long mFrameCount;
    private long mLastReportMs;

    public ImageReader open(int width, int height) {
        // maxImages=2：一帧处理、一帧排队，足够且不积压
        mReader = ImageReader.newInstance(width, height,
                android.graphics.ImageFormat.YUV_420_888, 2);
        mThread = new HandlerThread("YuvReader");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mReader.setOnImageAvailableListener(reader -> {
            Image image = null;
            try {
                image = reader.acquireLatestImage(); // 丢弃积压帧
                if (image == null) return;
                // 只做必要处理；不要每帧 new 大数组
                ByteBuffer y = image.getPlanes()[0].getBuffer();
                int ySize = y.remaining();
                mFrameCount++;
                long now = System.currentTimeMillis();
                if (now - mLastReportMs > 5000) {
                    mLastReportMs = now;
                    Log.i(TAG, "frames=" + mFrameCount + " ySize=" + ySize);
                }
            } catch (Exception e) {
                Log.e(TAG, "image failed", e);
            } finally {
                if (image != null) image.close();
            }
        }, mHandler);
        return mReader;
    }

    public void close() {
        if (mReader != null) {
            mReader.close();
            mReader = null;
        }
        if (mThread != null) {
            mThread.quitSafely();
            mThread = null;
        }
    }
}
```

### 5.3 硬编码录像（Surface 输入）

```java
// app/src/main/java/com/example/opt/HardwareEncoder.java
package com.example.opt;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.view.Surface;

public final class HardwareEncoder {
    private MediaCodec mCodec;

    public Surface prepare(int width, int height, int bitRate, int fps) throws Exception {
        MediaFormat format = MediaFormat.createVideoFormat(
                MediaFormat.MIMETYPE_VIDEO_AVC, width, height);
        format.setInteger(MediaFormat.KEY_COLOR_FORMAT,
                MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        format.setInteger(MediaFormat.KEY_BIT_RATE, bitRate);
        format.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
        format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);

        mCodec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
        mCodec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        Surface surface = mCodec.createInputSurface();
        mCodec.start();
        return surface;
    }

    public void stop() {
        if (mCodec != null) {
            mCodec.stop();
            mCodec.release();
            mCodec = null;
        }
    }
}
```

### 5.4 日志限流工具

```java
// app/src/main/java/com/example/opt/RateLog.java
package com.example.opt;

import android.util.Log;

public final class RateLog {
    private final String mTag;
    private final long mIntervalMs;
    private long mLastMs;

    public RateLog(String tag, long intervalMs) {
        mTag = tag;
        mIntervalMs = intervalMs;
    }

    public void d(String msg) {
        long now = android.os.SystemClock.elapsedRealtime();
        if (now - mLastMs >= mIntervalMs) {
            mLastMs = now;
            Log.d(mTag, msg);
        }
    }
}
```

### 5.5 属性开关

```java
// 便于线上开关与回退
public static boolean enabled() {
    try {
        Class<?> sp = Class.forName("android.os.SystemProperties");
        java.lang.reflect.Method get = sp.getMethod("getBoolean", String.class, boolean.class);
        return (Boolean) get.invoke(null, "persist.sys.camera.opt.enable", true);
    } catch (Exception e) {
        return true;
    }
}
```

---

## 6. 集成编译

```bash
cd packages/apps/OptCamera
mm -j$(nproc)
adb root && adb remount
adb push out/target/product/<product>/system/priv-app/OptCamera/OptCamera.apk \
    /system/priv-app/OptCamera/
adb shell stop && adb shell start
```

系统属性权限（若读 `persist.sys.*`）：

```text
# vendor/etc/selinux 或 system/sepolicy 中放行应用域读取
```

---

## 7. 验证方法

### 7.1 基线采集

```bash
# 清理缓存与后台
adb shell am force-stop com.example.camera

# 记录 60 秒 CPU
adb shell top -b -n 60 -d 1 -p $(adb shell pidof com.example.camera) \
  > /data/local/tmp/cpu_before.txt
adb pull /data/local/tmp/cpu_before.txt
```

### 7.2 优化后采集

```bash
adb shell setprop persist.sys.camera.opt.enable 1
# 同样的 60 秒采集
adb shell top -b -n 60 -d 1 -p $(adb shell pidof com.example.camera) \
  > /data/local/tmp/cpu_after.txt
```

### 7.3 对比表模板

| 指标 | 优化前 | 优化后 | 变化 |
|---|---|---|---|
| 进程 CPU 平均 | 待填 | 待填 | 待填 |
| 单核峰值 | 待填 | 待填 | 待填 |
| 大核占用 | 待填 | 待填 | 待填 |
| 掉帧率 | 待填 | 待填 | 待填 |
| 首帧时间 | 待填 | 待填 | 待填 |

> 表格只填真实测量值；没有实测就保留「待填」，不要编造数字。

### 7.4 帧级验证

```bash
adb shell dumpsys gfxinfo com.example.camera framestats > /data/local/tmp/gfx.txt
adb pull /data/local/tmp/gfx.txt
```

看 `Draw`/`Prepare`/`Process`/`Execute` 各阶段耗时是否下降。

### 7.5 功耗辅助验证

```bash
adb shell dumpsys batterystats --reset
# 运行 10 分钟
adb shell dumpsys batterystats | grep -i camera
```

---

## 8. 排错表

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 优化后画面卡顿 | 帧率限制过低 | 调整 `CONTROL_AE_TARGET_FPS_RANGE` |
| CPU 没降 | 仍开了 YUV 或软件转换 | 检查输出 Surface 列表与格式 |
| 画面变糊 | 分辨率被降 | 确认 `getOutputSizes` 选择逻辑 |
| 录像花屏 | 编码器格式不匹配 | 用 `COLOR_FormatSurface` + Surface 输入 |
| 日志仍刷屏 | 未替换为限流日志 | 全局搜 `Log.d`/`Log.i` |
| 首帧变慢 | 初始化顺序改变 | 先建 Surface 再开相机，复用线程 |
| 内存上涨 | Image 未 close | `finally` 中关闭 |
| 多路时崩溃 | 线程/编码器资源不足 | 限制并发数、复用编码器 |

---

## 9. 风险回退

- **画质回退**：分辨率/帧率调整必须可配置，保留原参数。
- **功能回退**：属性 `persist.sys.camera.opt.enable=0` 关掉优化路径。
- **兼容性**：不同 HAL 对 `PRIVATE`/小 buffer 支持不同，逐平台验证。
- **稳定性**：压测 30 分钟以上再上线，关注内存与 fd 泄漏。
- **代码回退**：应用层替换 APK；系统层改动需回滚镜像。

---

## 10. 延伸问答

**Q1：为什么 `PRIVATE` 比 `YUV_420_888` 省 CPU？**
`PRIVATE` 是给显示/编码用的不透明格式，不需要 CPU 映射像素；YUV 需要把三块 plane 暴露给应用，通常伴随额外拷贝。

**Q2：`maxImages` 越大越好吗？**
不是。越大内存占用越高、延迟越大；预览取帧 2 个足够，处理慢时可适当增加但要及时丢帧。

**Q3：为什么 `acquireLatestImage` 比 `acquireNextImage` 好？**
前者直接丢弃积压帧，避免处理延迟越滚越大；后者按顺序取，容易积压。

**Q4：硬编和软编差多少？**
硬编走专用硬件，CPU 占用通常低一个数量级；软编吃大核，1080p 就可能跑满。

**Q5：如何判断是相机 HAL 还是应用在吃 CPU？**
看 `top -H` 的线程名与 `dumpsys media.camera`；HAL 线程在 `camerahalserver`，应用线程在自己进程。

**Q6：减少请求帧率会影响 AE 吗？**
会。帧率降低后 AE 收敛变慢，夜间尤其明显，需要权衡。

**Q7：日志真的会影响性能吗？**
每帧打印字符串会触发格式化、锁与 logd 写入，高帧率下非常明显；限流或关闭能省不少。

**Q8：SurfaceView 一定比 TextureView 省吗？**
多数情况是，因为少一次 GPU 纹理合成；但 SurfaceView 的层级/裁剪能力弱，需按场景选。

**Q9：优化后如何保证画质？**
用固定场景拍对比图，做客观指标（噪声、清晰度）与主观评审，不能只看 CPU。

**Q10：多路相机怎么优化？**
优先降分辨率/帧率、复用编码器、错峰启动；必要时用 HAL 的并发能力而不是软件拼接。

---

## 附：本 Demo 的关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `openCamera` | `frameworks/base/core/java/android/hardware/camera2/CameraManager.java` | 825 |
| `createCaptureSession` | `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java` | 243 |
| `TEMPLATE_PREVIEW` | 同上 | 78 |
| `TEMPLATE_RECORD` | 同上 | 104 |
| `setRepeatingRequest` | `frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java` | 601 |
| `ImageReader.newInstance` | `frameworks/base/media/java/android/media/ImageReader.java` | 137 / 248 / 267 |
| `acquireLatestImage` | 同上 | 506 |
| `setOnImageAvailableListener` | 同上 | 683 |
| `MediaCodec.createInputSurface` | `frameworks/base/media/java/android/media/MediaCodec.java` | 2308 |
| `SurfaceView.getHolder` | `frameworks/base/core/java/android/view/SurfaceView.java` | 302 |
| `Camera3OutputStream::queueBufferToConsumer` | `.../device3/Camera3OutputStream.cpp` | 341 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
