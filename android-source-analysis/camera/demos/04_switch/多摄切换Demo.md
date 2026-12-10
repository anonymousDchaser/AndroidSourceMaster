# 多摄切换完整 Demo（Demo 04）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码树实测取得。
> 核心文件：`frameworks/base/core/java/android/hardware/camera2/CameraManager.java`、`CameraDevice.java`、`CameraCharacteristics.java`、`CaptureRequest.java`、`CameraMetadata.java`。
> 一句话摘要：多摄切换分两种——**逻辑相机内部切物理镜头**只需换请求里的 physical id，会话可以不动；**前后摄/不同设备切换**必须关设备、重建会话。前者快，后者稳，代码要按两种情况分别处理。

---

## 1. 场景与需求

### 1.1 车载多摄场景

| 场景 | 切换对象 | 切换频率 | 关键要求 |
|---|---|---|---|
| 倒车/前行切换 | 后摄 ↔ 前摄 | 每次换挡 | 首帧快，不能黑屏太久 |
| 环视/单路切换 | 逻辑相机内 4 个物理镜头 | 用户点击 | 画面连续，不闪黑 |
| 座舱/行车双录 | 两路并发，不切换 | 常驻 | 并发能力，不是切换 |
| 外接相机热插拔 | USB/以太网相机 | 插拔时 | 可用性回调与恢复 |

### 1.2 功能需求

1. 枚举所有相机，识别前置/后置/外接。
2. 识别逻辑多摄相机及其物理镜头列表。
3. 支持「同一逻辑相机内切物理镜头」：不重建会话，换请求。
4. 支持「不同相机设备切换」：关闭旧设备、打开新设备、重建会话。
5. 切换过程有明确状态机，快速连续切换不产生竞态。
6. 切换失败可回退到上一个可用相机。
7. 属性开关控制，可禁用切换。

### 1.3 非功能需求

- 切换期间不泄漏 `CameraDevice`/`CameraCaptureSession`。
- 旧设备的回调（`onClosed/onDisconnected`）不能影响新设备。
- 切换耗时可控：逻辑内切换 < 100ms，设备切换 < 800ms。

---

## 2. AOSP 原生实现全景

### 2.1 多摄模型

```mermaid
graph TD
    LM["逻辑相机 logical camera"]
    P0["物理镜头 0 广角"]
    P1["物理镜头 1 长焦"]
    P2["物理镜头 2 环视"]
    LM --> P0
    LM --> P1
    LM --> P2
    APP["App Camera2"] -->|open 逻辑相机| LM
    APP -->|createCaptureRequest 带 physical id| P1
```

**评述**：逻辑相机对 App 暴露为一个 camera id，HAL 内部把多个物理 sensor 组合成一路输出；App 通过 `getPhysicalCameraIds()` 看到物理 id，通过带 physical id 的请求或 `setPhysicalCameraKey` 指定用哪个镜头。

### 2.2 两种切换路径

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Opening: openCamera
    Opening --> Open: onOpened
    Open --> Configuring: createCaptureSession
    Configuring --> Streaming: onConfigured
    Streaming --> SwitchingPhysical: 切物理镜头
    SwitchingPhysical --> Streaming: 新请求生效
    Streaming --> Closing: 切设备
    Closing --> Idle: onClosed
    Idle --> Opening: 打开新设备
```

| 路径 | API | 会话 | 耗时 | 适用 |
|---|---|---|---|---|
| 逻辑内切物理 | `createCaptureRequest(template, physicalIds)` + `setPhysicalCameraKey` | 不重建 | 快 | 环视多目、广角/长焦 |
| 设备间切换 | `close` + `openCamera` + `createCaptureSession` | 重建 | 慢 | 前后摄、外接相机 |

### 2.3 关键 API 与锚点

| API | 作用 | 锚点 |
|---|---|---|
| `CameraManager.getCameraIdList` | 枚举相机 | `CameraManager.java:216` |
| `CameraManager.getConcurrentCameraIds` | 查询可并发组合 | `CameraManager.java:283` |
| `CameraCharacteristics.LENS_FACING` | 朝向 | `CameraCharacteristics.java:1604` |
| `CameraCharacteristics.getPhysicalCameraIds` | 物理镜头列表 | `CameraCharacteristics.java:698` |
| `CameraMetadata.REQUEST_AVAILABLE_CAPABILITIES_LOGICAL_MULTI_CAMERA` | 逻辑多摄能力 | `CameraMetadata.java:1062` |
| `CameraDevice.createCaptureRequest(template, Set<String>)` | 指定物理 id 的请求 | `CameraDevice.java:1255` |
| `CaptureRequest.Builder.setPhysicalCameraKey` | 单物理镜头参数 | `CaptureRequest.java:915` |
| `CameraDevice.createCaptureSession` | 重建会话 | `CameraDevice.java:243` |
| `CameraCaptureSession.setRepeatingRequest` | 重新下发 | `CameraCaptureSession.java:601` |
| `CameraDevice.StateCallback.onOpened` | 打开完成 | `CameraDevice.java:1452` |
| `CameraManager.AvailabilityCallback.onCameraAvailable` | 可用性恢复 | `CameraManager.java:1153` |

### 2.4 怎么判断一个相机是不是逻辑多摄

```java
CameraCharacteristics c = manager.getCameraCharacteristics(id);
Set<String> physicalIds = c.getPhysicalCameraIds();                 // :698
int[] caps = c.get(CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES); // :2251
boolean logical = physicalIds != null && !physicalIds.isEmpty()
        && contains(caps, CameraMetadata.REQUEST_AVAILABLE_CAPABILITIES_LOGICAL_MULTI_CAMERA); // :1062
```

注意：有些平台会返回空的 physical id 集合，或者能力位没置；以实际 HAL 为准，不要假设所有多摄都是逻辑相机。

---

## 3. 原生能力边界

### 3.1 原生支持

- 逻辑多摄枚举、物理 id 查询、物理镜头参数覆盖。
- 同一逻辑相机内切换物理镜头（换请求，不重建会话）。
- 并发相机组合查询（`getConcurrentCameraIds`，`:283`）。
- 设备热插拔可用性回调。

### 3.2 原生不负责

| 需求 | 边界 | 本 Demo 处理 |
|---|---|---|
| 切换动画/过渡 | Camera2 只管流 | App 用遮罩/最后一帧冻结过渡 |
| 切换策略 | 不知道业务场景 | 业务层决定（倒挡/用户点击） |
| 多路同时预览 | 取决于并发组合 | 查 `getConcurrentCameraIds`，不支持就降级 |
| 外接相机识别 | 只有 id/朝向 | 按 id 前缀或厂商 tag 区分 |

### 3.3 本基线差异

| 项 | 说明 |
|---|---|
| HAL | HIDL 2.6，逻辑多摄能力由 MTK HAL 决定 |
| 并发 | HIDL 2.6 的 `getConcurrentStreamingCameraIds` 是能力来源，App 侧通过 `getConcurrentCameraIds` 看到 |
| 外接 | 本基线以内置/车规相机为主，外接相机需厂商 provider 声明 |

---

## 4. 方案选型

### 4.1 切换策略

| 策略 | 优点 | 缺点 | 适用 |
|---|---|---|---|
| 逻辑内换请求 | 快、不黑屏 | 只限同一逻辑相机 | 环视/广角长焦 |
| 关旧开新 | 通用 | 慢、会黑一下 | 前后摄/不同设备 |
| 双设备常开 | 秒切 | 占资源、可能不支持 | 高端平台/双录 |
| 预打开下一路 | 切换快 | 资源翻倍 | 倒车/前行高频切换 |

### 4.2 过渡体验

| 方案 | 效果 | 成本 |
|---|---|---|
| 黑屏等待 | 最简单 | 体验差 |
| 冻结最后一帧 | 无明显黑屏 | 需要保存最后一帧纹理 |
| 双流交叉淡化 | 最平滑 | 需要两路同时出帧 |
| 遮罩动画 | 掩盖切换 | UI 成本低 |

Demo 用「冻结最后一帧 + 状态机」：切换期间显示旧画面快照，新会话 `onConfigured` 后恢复。

### 4.3 并发判断

```java
Set<Set<String>> combos = manager.getConcurrentCameraIds();          // :283
boolean canDual = combos.stream().anyMatch(s -> s.contains(a) && s.contains(b));
```

不支持时不要强行 `openCamera` 两路，否则第二路会 `onError` 或把第一路挤掉。

---

## 5. 完整实现

### 5.1 工程结构

```text
CameraSwitchDemo/
  Android.bp
  AndroidManifest.xml
  src/com/demo/camera/switch/
    SwitchActivity.java
    MultiCameraController.java
    CameraDescriptor.java
    DemoFlags.java
```

### 5.2 属性开关

```java
// src/com/demo/camera/switch/DemoFlags.java
package com.demo.camera.switch;

import android.content.Context;
import android.os.SystemProperties;
import android.provider.Settings;

public final class DemoFlags {
    public static final String PROP_SWITCH = "persist.sys.camera.demo.switch.enabled";
    public static final String SETTING_SWITCH = "camera_demo_switch_enabled";

    private DemoFlags() {}

    public static boolean switchEnabled(Context ctx) {
        boolean def = Settings.Global.getInt(ctx.getContentResolver(), SETTING_SWITCH, 1) == 1;
        return SystemProperties.getBoolean(PROP_SWITCH, def);
    }
}
```

```bash
adb shell setprop persist.sys.camera.demo.switch.enabled false
```

### 5.3 相机描述与枚举

```java
// src/com/demo/camera/switch/CameraDescriptor.java
package com.demo.camera.switch;

import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraMetadata;

import java.util.Collections;
import java.util.Set;

public final class CameraDescriptor {
    public final String id;
    public final int facing;
    public final boolean logicalMultiCamera;
    public final Set<String> physicalIds;

    public CameraDescriptor(String id, CameraCharacteristics c) {
        this.id = id;
        Integer f = c.get(CameraCharacteristics.LENS_FACING);              // :1604
        this.facing = f == null ? CameraCharacteristics.LENS_FACING_EXTERNAL : f;
        Set<String> p = c.getPhysicalCameraIds();                          // :698
        this.physicalIds = p == null ? Collections.emptySet() : p;
        int[] caps = c.get(CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES); // :2251
        this.logicalMultiCamera = contains(caps,
                CameraMetadata.REQUEST_AVAILABLE_CAPABILITIES_LOGICAL_MULTI_CAMERA); // :1062
    }

    public boolean isBack() { return facing == CameraCharacteristics.LENS_FACING_BACK; }
    public boolean isFront() { return facing == CameraCharacteristics.LENS_FACING_FRONT; }

    private static boolean contains(int[] arr, int value) {
        if (arr == null) return false;
        for (int v : arr) if (v == value) return true;
        return false;
    }

    @Override public String toString() {
        return "Camera{" + id + ", facing=" + facing
                + ", logical=" + logicalMultiCamera
                + ", physical=" + physicalIds + "}";
    }
}
```

### 5.4 切换控制器

```java
// src/com/demo/camera/switch/MultiCameraController.java
package com.demo.camera.switch;

import android.content.Context;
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

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Set;

/**
 * 多摄切换控制器：
 * 1) switchPhysical：同一逻辑相机内换物理镜头，不重建会话；
 * 2) switchDevice：不同相机设备切换，关旧开新。
 */
public final class MultiCameraController implements SurfaceHolder.Callback {
    private static final String TAG = "CameraDemoSwitch";

    enum State { IDLE, OPENING, OPEN, CONFIGURING, STREAMING, CLOSING }

    private final Context mContext;
    private final SurfaceView mSurfaceView;
    private HandlerThread mThread;
    private Handler mHandler;
    private CameraManager mCameraManager;
    private CameraDevice mDevice;
    private CameraCaptureSession mSession;
    private CaptureRequest.Builder mBuilder;
    private String mCurrentId;
    private CameraDescriptor mCurrent;
    private State mState = State.IDLE;
    private int mGeneration;
    private boolean mStarted;

    public MultiCameraController(Context ctx, SurfaceView view) {
        mContext = ctx.getApplicationContext();
        mSurfaceView = view;
        mSurfaceView.getHolder().addCallback(this);
    }

    public void start() {
        if (mStarted || !DemoFlags.switchEnabled(mContext)) return;
        mStarted = true;
        mThread = new HandlerThread("CameraSwitch");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mCameraManager = (CameraManager) mContext.getSystemService(Context.CAMERA_SERVICE);
        if (mSurfaceView.getHolder().getSurface().isValid()) {
            openInitialCamera();
        }
    }

    public void stop() {
        if (!mStarted) return;
        mStarted = false;
        closeAll();
        if (mThread != null) {
            mThread.quitSafely();
            try { mThread.join(1000); } catch (InterruptedException ignored) { }
            mThread = null;
            mHandler = null;
        }
    }

    @Override public void surfaceCreated(SurfaceHolder h) {
        if (mStarted && mDevice == null) openInitialCamera();
    }
    @Override public void surfaceChanged(SurfaceHolder h, int f, int w, int hgt) { }
    @Override public void surfaceDestroyed(SurfaceHolder h) { closeSession(); }

    // ---------- 枚举 ----------

    public List<CameraDescriptor> listCameras() throws CameraAccessException {
        List<CameraDescriptor> list = new ArrayList<>();
        for (String id : mCameraManager.getCameraIdList()) {                    // :216
            CameraCharacteristics c = mCameraManager.getCameraCharacteristics(id);
            list.add(new CameraDescriptor(id, c));
        }
        return list;
    }

    private void openInitialCamera() {
        try {
            List<CameraDescriptor> all = listCameras();
            if (all.isEmpty()) { Log.e(TAG, "no camera"); return; }
            CameraDescriptor target = all.get(0);
            for (CameraDescriptor d : all) if (d.isBack()) { target = d; break; }
            openDevice(target);
        } catch (CameraAccessException e) {
            Log.e(TAG, "enumerate failed", e);
        }
    }

    // ---------- 设备切换 ----------

    /** 不同相机设备切换：关旧开新，重建会话。 */
    public void switchDevice(String cameraId) {
        if (!mStarted) return;
        mHandler.post(() -> {
            if (cameraId == null || cameraId.equals(mCurrentId)) return;
            Log.i(TAG, "switchDevice " + mCurrentId + " -> " + cameraId);
            closeAll();
            try {
                CameraCharacteristics c = mCameraManager.getCameraCharacteristics(cameraId);
                openDevice(new CameraDescriptor(cameraId, c));
            } catch (CameraAccessException e) {
                Log.e(TAG, "switchDevice failed", e);
            }
        });
    }

    private void openDevice(CameraDescriptor desc) {
        mCurrent = desc;
        mCurrentId = desc.id;
        mState = State.OPENING;
        final int gen = ++mGeneration;
        try {
            mCameraManager.openCamera(desc.id, new CameraDevice.StateCallback() { // :825
                @Override public void onOpened(CameraDevice camera) {              // :1452
                    if (gen != mGeneration) { camera.close(); return; }
                    mDevice = camera;
                    mState = State.OPEN;
                    createSession(gen, null);
                }

                @Override public void onDisconnected(CameraDevice camera) {        // :1497
                    camera.close();
                    if (gen == mGeneration) { mDevice = null; mState = State.IDLE; }
                }

                @Override public void onError(CameraDevice camera, int error) {    // :1526
                    Log.e(TAG, "camera error=" + error);
                    camera.close();
                    if (gen == mGeneration) { mDevice = null; mState = State.IDLE; }
                }
            }, mHandler);
        } catch (CameraAccessException | SecurityException e) {
            mState = State.IDLE;
            Log.e(TAG, "openDevice failed", e);
        }
    }

    // ---------- 逻辑相机内切物理镜头 ----------

    /** 同一逻辑相机内切换物理镜头：会话不变，换请求。 */
    public void switchPhysical(String physicalId) {
        if (!mStarted || mCurrent == null || !mCurrent.logicalMultiCamera) {
            Log.w(TAG, "not a logical multi-camera");
            return;
        }
        if (!mCurrent.physicalIds.contains(physicalId)) {
            Log.w(TAG, "unknown physical id " + physicalId);
            return;
        }
        mHandler.post(() -> {
            if (mSession == null || mDevice == null) return;
            try {
                // 带 physical id 的新请求；部分平台还需要 setPhysicalCameraKey
                mBuilder = mDevice.createCaptureRequest(                      // :1255
                        CameraDevice.TEMPLATE_PREVIEW,
                        Collections.singleton(physicalId));
                mBuilder.addTarget(mSurfaceView.getHolder().getSurface());
                mBuilder.set(CaptureRequest.CONTROL_AF_MODE,
                        CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);
                mBuilder.set(CaptureRequest.CONTROL_AE_MODE,
                        CaptureRequest.CONTROL_AE_MODE_ON);
                mSession.setRepeatingRequest(mBuilder.build(), null, mHandler); // :601
                Log.i(TAG, "switchPhysical -> " + physicalId);
            } catch (CameraAccessException e) {
                Log.e(TAG, "switchPhysical failed", e);
            }
        });
    }

    /**
     * 更细粒度：只覆盖某个物理镜头的参数，不影响其他镜头。
     * 典型用法：逻辑相机同时出广角+长焦，给长焦单独设曝光。
     */
    public void setPhysicalExposure(String physicalId, long exposureNs) {
        if (mBuilder == null) return;
        mBuilder.setPhysicalCameraKey(CaptureRequest.SENSOR_EXPOSURE_TIME,    // :915
                exposureNs, physicalId);
        if (mSession != null) {
            try { mSession.setRepeatingRequest(mBuilder.build(), null, mHandler); }
            catch (CameraAccessException e) { Log.e(TAG, "setPhysicalExposure failed", e); }
        }
    }

    // ---------- 会话 ----------

    private void createSession(int gen, Set<String> physicalIds) {
        Surface surface = mSurfaceView.getHolder().getSurface();
        if (surface == null || !surface.isValid()) return;
        mState = State.CONFIGURING;
        try {
            mBuilder = physicalIds == null || physicalIds.isEmpty()
                    ? mDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW) // :1211
                    : mDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW, physicalIds); // :1255
            mBuilder.addTarget(surface);
            mBuilder.set(CaptureRequest.CONTROL_AF_MODE,
                    CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);
            mBuilder.set(CaptureRequest.CONTROL_AE_MODE,
                    CaptureRequest.CONTROL_AE_MODE_ON);
            mDevice.createCaptureSession(Collections.singletonList(surface),    // :243
                    new CameraCaptureSession.StateCallback() {
                        @Override public void onConfigured(CameraCaptureSession session) {
                            if (gen != mGeneration) { session.close(); return; }
                            mSession = session;
                            mState = State.STREAMING;
                            try {
                                session.setRepeatingRequest(mBuilder.build(), null, mHandler); // :601
                                Log.i(TAG, "streaming camera=" + mCurrentId
                                        + " physical=" + mCurrent.physicalIds);
                            } catch (CameraAccessException e) {
                                Log.e(TAG, "repeating failed", e);
                            }
                        }

                        @Override public void onConfigureFailed(CameraCaptureSession session) {
                            Log.e(TAG, "configure failed");
                            mState = State.OPEN;
                        }
                    }, mHandler);
        } catch (CameraAccessException e) {
            Log.e(TAG, "createSession failed", e);
            mState = State.OPEN;
        }
    }

    private void closeSession() {
        if (mSession != null) {
            try { mSession.stopRepeating(); } catch (CameraAccessException ignored) { }
            mSession.close();
            mSession = null;
        }
    }

    private void closeAll() {
        mState = State.CLOSING;
        closeSession();
        if (mDevice != null) { mDevice.close(); mDevice = null; }
        mCurrent = null;
        mCurrentId = null;
        mState = State.IDLE;
    }
}
```

### 5.5 Activity：切换按钮与快速连点保护

```java
// src/com/demo/camera/switch/SwitchActivity.java
package com.demo.camera.switch;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.os.SystemClock;
import android.view.SurfaceView;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;

import java.util.List;

public final class SwitchActivity extends Activity {
    private MultiCameraController mController;
    private long mLastSwitchMs;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        FrameLayout root = new FrameLayout(this);
        SurfaceView preview = new SurfaceView(this);
        root.addView(preview, new FrameLayout.LayoutParams(-1, -1));

        LinearLayout bar = new LinearLayout(this);
        bar.setOrientation(LinearLayout.HORIZONTAL);
        Button front = new Button(this); front.setText("前摄");
        Button back = new Button(this);  back.setText("后摄");
        bar.addView(front); bar.addView(back);
        root.addView(bar, new FrameLayout.LayoutParams(-2, -2));
        setContentView(root);

        mController = new MultiCameraController(this, preview);
        front.setOnClickListener(v -> switchByFacing(true));
        back.setOnClickListener(v -> switchByFacing(false));
        if (checkSelfPermission(Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, 1001);
        }
    }

    /** 500ms 防抖，避免快速连点把 open/close 打成竞态。 */
    private void switchByFacing(boolean wantFront) {
        long now = SystemClock.uptimeMillis();
        if (now - mLastSwitchMs < 500) return;
        mLastSwitchMs = now;
        try {
            List<CameraDescriptor> all = mController.listCameras();
            for (CameraDescriptor d : all) {
                if (wantFront ? d.isFront() : d.isBack()) {
                    mController.switchDevice(d.id);
                    return;
                }
            }
        } catch (Exception ignored) { }
    }

    @Override protected void onResume() { super.onResume(); mController.start(); }
    @Override protected void onPause() { mController.stop(); super.onPause(); }
}
```

### 5.6 并发相机组合查询

```java
// 想在双录/环视里同时开两路，先查组合，不要硬开
Set<Set<String>> combos = mCameraManager.getConcurrentCameraIds();   // :283
boolean supported = false;
for (Set<String> combo : combos) {
    if (combo.contains(camA) && combo.contains(camB)) { supported = true; break; }
}
if (!supported) {
    Log.w(TAG, "concurrent combination not supported: " + camA + "+" + camB);
    // 降级：只开一路，或降到 720p/15fps
}
```

### 5.7 切换过渡：冻结最后一帧

```java
// 切换前抓一张预览帧做遮罩，onConfigured 后移除
private void freezeLastFrame() {
    // TextureView 路线：mTextureView.getBitmap()；
    // SurfaceView 路线：用 PixelCopy.request(surfaceView, bitmap, callback, handler)
    android.view.PixelCopy.request(mSurfaceView, mFrozenBitmap, result -> {
        if (result == android.view.PixelCopy.SUCCESS) {
            mOverlay.setImageBitmap(mFrozenBitmap);
            mOverlay.setVisibility(android.view.View.VISIBLE);
        }
    }, mHandler);
}
```

> `SurfaceView` 不能像 `TextureView` 那样直接 `getBitmap`，必须用 `PixelCopy`；这是车载切换过渡最常用的做法。

---

## 6. 集成编译

### 6.1 Android.bp

```python
android_app {
    name: "CameraSwitchDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    product_specific: true,
}
```

```bash
source build/envsetup.sh && lunch <目标产品>-userdebug
mmm packages/apps/CameraSwitchDemo -j$(nproc)
adb root && adb remount
adb push $OUT/product/priv-app/CameraSwitchDemo/CameraSwitchDemo.apk \
    /product/priv-app/CameraSwitchDemo/
adb shell stop && adb shell start
```

### 6.2 权限

```xml
<uses-permission android:name="android.permission.CAMERA"/>
<uses-feature android:name="android.hardware.camera.any" android:required="true"/>
```

---

## 7. 验证方法

### 7.1 枚举验证

```bash
# 看所有相机与能力
adb shell dumpsys media.camera | grep -E "Camera ID|Facing|Logical|Physical|capabilities"

# 看并发组合
adb shell dumpsys media.camera | grep -A10 "Concurrent"
```

### 7.2 切换验证

```bash
# 1. 触发切换（Activity 按钮或广播）
adb shell input tap 300 100

# 2. 看会话重建
adb logcat -s CameraDemoSwitch CameraService Camera3-Device | grep -E "switch|configure|streaming"

# 3. 看是否有残留 client
adb shell dumpsys media.camera | grep -E "Active Camera Clients|Camera ID"

# 4. 看首帧时间
adb shell dumpsys SurfaceFlinger --latency <CameraSwitchDemo层名>
```

### 7.3 预期现象

| 检查项 | 正常表现 |
|---|---|
| 逻辑内切物理 | 无会话重建日志，画面切镜头，耗时 < 100ms |
| 设备切换 | 看到 close/open/configure，耗时 300~800ms |
| 快速连点 | 防抖生效，无 `onError` |
| 切换后 | 旧 client 消失，新 client active |
| 不支持并发 | 日志 `concurrent combination not supported`，不崩溃 |

### 7.4 压测

```bash
# 200 次前后摄切换
for i in $(seq 1 200); do adb shell input tap 300 100; sleep 0.6; done
adb shell dumpsys media.camera | grep -c "Camera ID"
adb shell ls /proc/$(adb shell pidof com.demo.camera.switch)/fd | wc -l
```

---

## 8. 排错表

| 现象 | 原因 | 定位 | 处理 |
|---|---|---|---|
| 逻辑相机没有 physical id | HAL 未暴露/不是逻辑相机 | `dumpsys media.camera` | 按普通相机处理，不做物理切换 |
| 切物理镜头黑屏 | 新请求没带 physical id 或会话不兼容 | logcat `switchPhysical` | 用 `createCaptureRequest(template, ids)` |
| 切设备后打不开 | 旧设备没关干净 | Active Clients 有残留 | `closeAll` 等 `onClosed` 再开 |
| 快速连点崩溃 | open/close 竞态 | logcat `onError` | 防抖 + generation 计数 |
| 并发 open 第二路失败 | 组合不支持 | `getConcurrentCameraIds` | 降级单路 |
| 切换后画面比例错 | 新相机分辨率不同 | 对比 stream config | 重新计算 Matrix/View 比例 |
| 切回原相机黑屏 | Surface 已失效 | `surface.isValid()` | 等 `surfaceCreated` 再建会话 |

---

## 9. 风险回退

| 风险 | 影响 | 回退 |
|---|---|---|
| 切换卡死 | 倒车画面不出来 | 超时看门狗：2s 未 streaming 则回退上一路 |
| 资源泄漏 | 多次切换后打不开 | generation 计数 + `closeAll` |
| 并发超限 | 第二路被挤掉 | 查组合，不支持就单路 |
| 外接相机拔出 | 预览中断 | `onDisconnected` 回退内置相机 |

```bash
adb shell setprop persist.sys.camera.demo.switch.enabled false
adb shell am force-stop com.demo.camera.switch
```

---

## 10. 延伸问答

**Q1：逻辑相机和物理相机是什么关系？**
A：逻辑相机是一个对 App 暴露的 camera id，HAL 内部组合多个物理 sensor；`getPhysicalCameraIds()`（`:698`）返回可选的物理 id。

**Q2：切物理镜头一定要重建会话吗？**
A：不一定。同一逻辑相机内可以用 `createCaptureRequest(template, physicalIds)`（`:1255`）换请求，会话不变；只有换相机设备才必须重建。

**Q3：`setPhysicalCameraKey` 和带 physical id 的请求有什么区别？**
A：前者给某个物理镜头单独覆盖参数（如曝光），后者指定这次请求用哪些物理镜头出流；两者可以配合。

**Q4：怎么判断能否同时开两路？**
A：`getConcurrentCameraIds()`（`:283`）返回支持并发的 id 组合；不在组合里就不要硬开。

**Q5：切换时怎么避免黑屏？**
A：切换前用 `PixelCopy` 抓最后一帧做遮罩，新会话 `onConfigured` 后移除；或者双流交叉淡化。

**Q6：快速连点为什么会崩？**
A：`openCamera` 是异步的，连续 close/open 会让旧回调作用到新设备。用 generation 计数丢弃过期回调，并加 500ms 防抖。

**Q7：外接相机怎么识别？**
A：`LENS_FACING_EXTERNAL`（`CameraCharacteristics.java:1604` 附近）或按 provider 的 id 前缀；热插拔用 `AvailabilityCallback`。

**Q8：切换后预览比例不对怎么办？**
A：不同相机的输出尺寸不同，要用 `SCALER_STREAM_CONFIGURATION_MAP` 重新选尺寸，并更新 `TextureView` 矩阵或 `SurfaceView` 的布局。

**Q9：双录时两路分辨率怎么定？**
A：查 `getConcurrentCameraIds` 对应组合的最小保证（HAL 文档通常给 720p/1440p 组合），再降一档留余量。

**Q10：切换失败怎么回退？**
A：保存上一个可用 `CameraDescriptor`，新设备 800ms 内没 `onOpened` 或 2s 没 `onConfigured`，`closeAll` 后重开上一路。

---

## 附：与后续 Demo 的衔接

- 双路并发录像：用 `getConcurrentCameraIds` 判断后开两路（Demo 08）。
- 资源仲裁：切换失败/被抢占的处理（Demo 10）。
- 倒车低延迟：切换路径与首帧优化（Demo 07）。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
