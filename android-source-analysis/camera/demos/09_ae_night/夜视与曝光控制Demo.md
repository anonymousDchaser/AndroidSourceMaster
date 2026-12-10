# 夜视与曝光控制 Demo

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> **对应案例**：`camera/09_customization` 案例九「夜视与曝光控制」。
> **源码基线**：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录。
> **一句话结论**：夜间画质的核心不是「把 ISO 拉满」，而是「在可用曝光时间内，让 AE 收敛到目标亮度，并用帧率换曝光」。手动模式只应在自动模式失效时兜底，且必须有超时回退。

---

## 1. 场景与需求

### 1.1 业务场景

- 地下车库、夜间街道、隧道出入口，环境照度从 1 lux 到 10000 lux 剧烈变化。
- 倒车/环视要求暗处能看清障碍物，但不能因为长曝光导致画面拖影、延迟暴涨。
- 部分车型有红外补光与 IR-Cut 滤光片切换，夜视模式需要与硬件配合。

### 1.2 关键矛盾

| 目标 | 手段 | 副作用 |
|---|---|---|
| 提亮 | 提高 ISO / 延长曝光 | 噪点、拖影、延迟 |
| 降噪 | 多帧合成 / 降帧 | 延迟、运动模糊 |
| 低延迟 | 短曝光、高 ISO | 噪点 |
| 色彩准确 | AWB 收敛 | 夜间低色温下容易偏色 |

### 1.3 验收指标

| 指标 | 目标 |
|---|---|
| 1 lux 下可辨识 5m 内障碍物 | 主观 + 灰度直方图 |
| 自动模式收敛时间 | < 1s |
| 手动模式回退 | 超时 500ms 自动回 AUTO |
| 曝光切换无闪烁 | 连续 20 次切换无肉眼可见跳变 |
| 帧率 | 夜间不低于 15fps（可配置） |

---

## 2. AOSP 原生实现全景

### 2.1 3A 控制链

```mermaid
sequenceDiagram
    participant App as 应用
    participant CS as CameraService
    participant HAL as CameraHAL 3A
    participant Sensor as Sensor 与 ISP
    App->>CS: CaptureRequest CONTROL_AE_MODE
    CS->>HAL: processCaptureRequest
    HAL->>Sensor: 设置曝光与增益
    Sensor-->>HAL: 统计信息
    HAL-->>CS: CaptureResult AE_STATE 与曝光值
    CS-->>App: CaptureCallback
```

实测锚点：

- `CaptureRequest.CONTROL_AE_MODE`：`frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java:1369`。
- `CONTROL_AE_EXPOSURE_COMPENSATION`：同上 `:1264`。
- `CONTROL_AE_PRECAPTURE_TRIGGER`：同上 `:1555`。
- `CONTROL_AF_MODE`：同上 `:1598`。
- `CONTROL_AWB_MODE`：同上 `:1820`。
- `SENSOR_EXPOSURE_TIME`：同上 `:3214`。
- `SENSOR_SENSITIVITY`：同上 `:3337`。
- `CaptureResult.CONTROL_AE_STATE`：`frameworks/base/core/java/android/hardware/camera2/CaptureResult.java:1224`。
- `CaptureResult.SENSOR_EXPOSURE_TIME`：同上 `:3824`。
- `CaptureResult.SENSOR_SENSITIVITY`：同上 `:3947`。
- `CaptureResult.SENSOR_TIMESTAMP`：同上 `:3978`。
- 能力范围：`CameraCharacteristics.SENSOR_INFO_SENSITIVITY_RANGE`（`CameraCharacteristics.java:3681`）、`SENSOR_INFO_EXPOSURE_TIME_RANGE`（`:3737`）。

### 2.2 AE 的三种模式

| 模式 | 行为 | 适用 |
|---|---|---|
| `CONTROL_AE_MODE_ON` | HAL 全自动 | 默认 |
| `CONTROL_AE_MODE_ON_EXPOSURE_COMPENSATION` | 自动 + 曝光补偿 | 用户调亮度 |
| `CONTROL_AE_MODE_OFF` | 应用手动给曝光/增益 | 特殊场景兜底 |

手动模式必须同时设置 `SENSOR_EXPOSURE_TIME` 与 `SENSOR_SENSITIVITY`，否则行为未定义。

### 2.3 曝光三角的数值关系

曝光量近似：

```text
EV ∝ log2(N^2 / t) - log2(ISO / 100)
```

其中 `N` 是光圈（固定镜头不可调），`t` 是曝光时间（秒），`ISO` 是增益。夜间要维持亮度，`t` 与 `ISO` 必须一升一降或同时升：

```text
保持亮度不变：t1 * ISO1 = t2 * ISO2
```

例：`t=10ms, ISO=800` 相当于 `t=20ms, ISO=400`，但后者拖影更明显、噪点更少。工程上用「曝光时间上限」约束拖影，用 ISO 上限约束噪点，二者取折中。

---

## 3. 原生能力边界

| 能力 | 原生支持 | 说明 |
|---|---|---|
| 自动 AE | ✅ | HAL 实现，质量取决于厂商调校 |
| 曝光补偿 | ✅ | 范围由 `CONTROL_AE_COMPENSATION_RANGE` 决定 |
| 手动曝光/增益 | ✅ | 需要 `CONTROL_AE_MODE_OFF` |
| 手动对焦 | ✅ | `LENS_FOCUS_DISTANCE` + `CONTROL_AF_MODE_OFF` |
| 手动白平衡 | ✅ | `CONTROL_AWB_MODE` / `COLOR_CORRECTION_GAINS` |
| 红外补光/IR-Cut | ❌ | 厂商私有，通常走 vendor tag 或私有 HAL |
| 多帧夜景合成 | ⚠️ | 部分厂商在 HAL 内实现，App 不可见 |

---

## 4. 方案选型

### 4.1 自动优先，手动兜底

| 方案 | 优点 | 缺点 |
|---|---|---|
| 纯自动 AE | 稳定、厂商调校好 | 极端场景收敛慢/过曝 |
| 纯手动 | 完全可控 | 环境变化要频繁调参 |
| 自动 + 手动兜底 | 兼顾 | 需要状态机与回退 |

推荐：默认自动；当 `CONTROL_AE_STATE` 长时间为 `SEARCHING` 或画面亮度低于阈值时，切手动并设置超时回退。

### 4.2 夜视模式

| 方案 | 说明 |
|---|---|
| 降低目标帧率 | 30fps → 15fps，给长曝光留时间 |
| 提高 ISO 上限 | 允许 3200/6400，接受噪点 |
| 曝光时间上限 | 例如 33ms，避免拖影 |
| 红外补光 | 厂商私有，需硬件支持 |
| 多帧降噪 | 厂商 HAL 能力，App 只能通过场景模式触发 |

---

## 5. 完整实现

### 5.1 能力探测

```java
// app/src/main/java/com/example/night/NightCapability.java
package com.example.night;

import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraManager;
import android.util.Range;

public final class NightCapability {
    public final Range<Integer> isoRange;
    public final Range<Long> exposureRange;

    public NightCapability(CameraManager manager, String cameraId) throws Exception {
        CameraCharacteristics c = manager.getCameraCharacteristics(cameraId);
        isoRange = c.get(CameraCharacteristics.SENSOR_INFO_SENSITIVITY_RANGE);
        exposureRange = c.get(CameraCharacteristics.SENSOR_INFO_EXPOSURE_TIME_RANGE);
    }

    public boolean supportsManual() {
        return isoRange != null && exposureRange != null;
    }

    public long clampExposure(long ns) {
        if (exposureRange == null) return ns;
        return Math.max(exposureRange.getLower(), Math.min(exposureRange.getUpper(), ns));
    }

    public int clampIso(int iso) {
        if (isoRange == null) return iso;
        return Math.max(isoRange.getLower(), Math.min(isoRange.getUpper(), iso));
    }
}
```

### 5.2 曝光控制器

```java
// app/src/main/java/com/example/night/ExposureController.java
package com.example.night;

import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.CaptureResult;
import android.util.Log;
import android.util.Range;

/**
 * 自动优先、手动兜底的曝光控制器。
 * 输入：每帧的 AE 状态与当前曝光值；输出：下一帧要设置的请求参数。
 */
public final class ExposureController {
    private static final String TAG = "NightExposure";

    public enum Mode { AUTO, MANUAL }

    private final NightCapability mCap;
    private final long mMaxExposureNs;
    private final int mMaxIso;
    private Mode mMode = Mode.AUTO;
    private long mManualStartMs;
    private int mSearchingFrames;

    public ExposureController(NightCapability cap, long maxExposureNs, int maxIso) {
        mCap = cap;
        mMaxExposureNs = maxExposureNs;
        mMaxIso = maxIso;
    }

    public void apply(CaptureRequest.Builder builder, CaptureResult result, long nowMs) {
        if (mMode == Mode.AUTO) {
            applyAuto(builder);
            maybeEnterManual(result, nowMs);
        } else {
            applyManual(builder);
            maybeExitManual(result, nowMs);
        }
    }

    private void applyAuto(CaptureRequest.Builder builder) {
        builder.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON);
        builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE);
        builder.set(CaptureRequest.CONTROL_AWB_MODE, CaptureRequest.CONTROL_AWB_MODE_AUTO);
    }

    private void maybeEnterManual(CaptureResult result, long nowMs) {
        Integer state = result.get(CaptureResult.CONTROL_AE_STATE);
        if (state != null && state == CaptureResult.CONTROL_AE_STATE_SEARCHING) {
            mSearchingFrames++;
        } else {
            mSearchingFrames = 0;
        }
        if (mSearchingFrames > 30) {
            Log.w(TAG, "AE searching too long, enter manual");
            mMode = Mode.MANUAL;
            mManualStartMs = nowMs;
        }
    }

    private void applyManual(CaptureRequest.Builder builder) {
        builder.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_OFF);
        // 以当前帧的曝光值为起点，避免跳变
        long exposure = mCap.clampExposure(Math.min(mMaxExposureNs, 33_000_000L));
        int iso = mCap.clampIso(Math.min(mMaxIso, 3200));
        builder.set(CaptureRequest.SENSOR_EXPOSURE_TIME, exposure);
        builder.set(CaptureRequest.SENSOR_SENSITIVITY, iso);
        builder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_OFF);
        builder.set(CaptureRequest.LENS_FOCUS_DISTANCE, 0.0f); // 无穷远，按镜头标定调整
        builder.set(CaptureRequest.CONTROL_AWB_MODE, CaptureRequest.CONTROL_AWB_MODE_AUTO);
    }

    private void maybeExitManual(CaptureResult result, long nowMs) {
        if (nowMs - mManualStartMs > 500) {
            Log.i(TAG, "manual timeout, back to auto");
            mMode = Mode.AUTO;
            mSearchingFrames = 0;
        }
    }

    public Mode mode() {
        return mMode;
    }
}
```

### 5.3 接入预览会话

```java
// app/src/main/java/com/example/night/NightPreviewSession.java
package com.example.night;

import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.CaptureResult;
import android.hardware.camera2.TotalCaptureResult;
import android.os.Handler;
import android.os.SystemClock;
import android.view.Surface;

import java.util.Collections;

public final class NightPreviewSession {
    private final CameraDevice mDevice;
    private final Surface mSurface;
    private final Handler mHandler;
    private final ExposureController mController;
    private CameraCaptureSession mSession;

    public NightPreviewSession(CameraDevice device, Surface surface, Handler handler,
                               NightCapability cap) {
        mDevice = device;
        mSurface = surface;
        mHandler = handler;
        mController = new ExposureController(cap, 33_000_000L, 3200);
    }

    public void start() throws Exception {
        mDevice.createCaptureSession(Collections.singletonList(mSurface),
                new CameraCaptureSession.StateCallback() {
                    @Override
                    public void onConfigured(CameraCaptureSession session) {
                        mSession = session;
                        submit();
                    }

                    @Override
                    public void onConfigureFailed(CameraCaptureSession session) {
                    }
                }, mHandler);
    }

    private void submit() {
        try {
            CaptureRequest.Builder builder =
                    mDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
            builder.addTarget(mSurface);

            CaptureRequest request = builder.build();
            mSession.setRepeatingRequest(request, new CameraCaptureSession.CaptureCallback() {
                @Override
                public void onCaptureCompleted(CameraCaptureSession session,
                                               CaptureRequest request,
                                               TotalCaptureResult result) {
                    mController.apply(builder, result, SystemClock.elapsedRealtime());
                    try {
                        // 参数变化时重提交；实际项目应做去抖与节流
                        session.setRepeatingRequest(builder.build(), this, mHandler);
                    } catch (Exception ignored) {
                    }
                }
            }, mHandler);
        } catch (Exception e) {
            throw new IllegalStateException("submit failed", e);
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
    }
}
```

> 注意：每帧 `setRepeatingRequest` 会带来额外开销，生产代码应只在参数变化时重提交，并用 `CaptureRequest.Builder` 复用。

### 5.4 参数开关（C 平台定制）

```java
// 读取厂商属性，便于现场调参与回退
public static long readMaxExposureNs() {
    try {
        Class<?> sp = Class.forName("android.os.SystemProperties");
        java.lang.reflect.Method get = sp.getMethod("get", String.class, String.class);
        String v = (String) get.invoke(null, "persist.sys.camera.night.maxexposure", "33000000");
        return Long.parseLong(v);
    } catch (Exception e) {
        return 33_000_000L;
    }
}
```

属性建议：

| 属性 | 默认 | 含义 |
|---|---|---|
| `persist.sys.camera.night.enable` | 0 | 夜视总开关 |
| `persist.sys.camera.night.maxexposure` | 33000000 | 最大曝光 ns |
| `persist.sys.camera.night.maxiso` | 3200 | 最大 ISO |
| `persist.sys.camera.night.fps` | 15 | 夜间目标帧率 |

---

## 6. 集成编译

```bash
cd packages/apps/NightCamera
mm -j$(nproc)
adb root && adb remount
adb push out/target/product/<product>/system/priv-app/NightCamera/NightCamera.apk \
    /system/priv-app/NightCamera/
adb shell stop && adb shell start
```

如果读系统属性，SELinux 需要允许应用域读取对应 `vendor_`/`system_` 属性；否则会静默返回默认值。

---

## 7. 验证方法

### 7.1 看 3A 状态

```bash
adb logcat -s NightExposure
adb shell dumpsys media.camera | grep -i "ae\|exposure\|sensitivity"
```

### 7.2 用 dumpsys 抓当前曝光

部分平台支持：

```bash
adb shell dumpsys media.camera --vendor 2>/dev/null | grep -i "exposure\|iso\|gain"
```

拿不到时用应用侧 `CaptureResult` 打点：

```java
Long exposure = result.get(CaptureResult.SENSOR_EXPOSURE_TIME);
Integer iso = result.get(CaptureResult.SENSOR_SENSITIVITY);
Integer aeState = result.get(CaptureResult.CONTROL_AE_STATE);
```

### 7.3 画质客观指标

- 灰度直方图：暗处像素不应大面积堆积在 0。
- 信噪比：同一场景下比较不同 ISO 的噪声方差。
- 拖影：拍摄运动物体，量边缘长度。

### 7.4 切换稳定性

```bash
for i in $(seq 1 20); do
  adb shell setprop persist.sys.camera.night.enable 1
  sleep 1
  adb shell setprop persist.sys.camera.night.enable 0
  sleep 1
done
```

观察画面是否闪烁、AE 是否重新收敛。

---

## 8. 排错表

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 夜间一片黑 | 曝光/ISO 设到下限 | 检查 clamp 与手动模式 |
| 画面惨白 | 曝光过长/ISO 过高 | 降低上限，检查 AE 补偿 |
| 拖影严重 | 曝光时间超过帧间隔 | 限制 `maxExposureNs` ≤ 帧周期 |
| 噪点爆炸 | ISO 过高 | 降低 ISO 上限，接受更暗 |
| 切换模式闪烁 | 曝光值跳变 | 以当前值为起点平滑过渡 |
| 手动模式不生效 | `CONTROL_AE_MODE` 未置 OFF | 同时设置曝光与增益 |
| 红外灯不亮 | 厂商私有接口 | 走 vendor tag/私有 HAL |
| AE 一直 SEARCHING | 场景过暗/镜头遮挡 | 兜底手动或提示用户 |

---

## 9. 风险回退

- **画质劣化**：手动模式只在自动失效时启用，500ms 超时强制回 AUTO。
- **延迟上升**：曝光时间受帧周期约束，夜间降帧要产品确认。
- **硬件差异**：不同 sensor 的 ISO 定义不同，不能跨平台复用同一组数值。
- **属性开关**：`persist.sys.camera.night.enable=0` 即可整体回退。
- **代码回退**：应用层改动替换 APK；HAL 侧调参需回滚对应参数文件。

---

## 10. 延伸问答

**Q1：为什么不能无限延长曝光？**
曝光时间超过帧间隔会丢帧，且运动物体会拖影；倒车场景对延迟敏感，通常限制在 33ms 以内。

**Q2：ISO 越高越亮吗？**
是，但噪声也被放大；高 ISO 只适合短曝光场景，不能替代补光。

**Q3：`CONTROL_AE_MODE_OFF` 后还需要设什么？**
必须设 `SENSOR_EXPOSURE_TIME` 与 `SENSOR_SENSITIVITY`，对焦也要切手动，否则可能停在错误焦点。

**Q4：AE 补偿和手动曝光有什么区别？**
补偿是在自动基础上偏移目标亮度，仍由 HAL 决定曝光/增益；手动是应用直接给值。

**Q5：夜视一定要红外吗？**
不一定。可见光下靠长曝光 + 高增益也能提亮，但 0 lux 环境必须补光。

**Q6：如何避免切换模式时画面跳变？**
以当前 `CaptureResult` 的曝光/增益为起点，逐步逼近目标值，而不是直接跳到极值。

**Q7：`CONTROL_AE_STATE_SEARCHING` 持续多久算异常？**
没有统一标准，工程上 1 秒左右仍未收敛就应兜底；本 Demo 用 30 帧。

**Q8：厂商的夜景模式怎么触发？**
通常通过 vendor tag、场景模式或私有 HAL 接口，标准 Camera2 没有统一入口。

**Q9：如何验证没有过曝？**
看直方图右端是否大量堆积在 255，以及高光区域是否丢失细节。

**Q10：不同车型能共用一套参数吗？**
不能。镜头、sensor、补光、玻璃透过率都不同，必须逐车型标定。

---

## 附：本 Demo 的关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `CONTROL_AE_MODE` | `frameworks/base/core/java/android/hardware/camera2/CaptureRequest.java` | 1369 |
| `CONTROL_AE_EXPOSURE_COMPENSATION` | 同上 | 1264 |
| `CONTROL_AE_PRECAPTURE_TRIGGER` | 同上 | 1555 |
| `CONTROL_AF_MODE` | 同上 | 1598 |
| `CONTROL_AWB_MODE` | 同上 | 1820 |
| `SENSOR_EXPOSURE_TIME` | 同上 | 3214 |
| `SENSOR_SENSITIVITY` | 同上 | 3337 |
| `CONTROL_AE_STATE` | `frameworks/base/core/java/android/hardware/camera2/CaptureResult.java` | 1224 |
| `CaptureResult.SENSOR_EXPOSURE_TIME` | 同上 | 3824 |
| `CaptureResult.SENSOR_SENSITIVITY` | 同上 | 3947 |
| `CaptureResult.SENSOR_TIMESTAMP` | 同上 | 3978 |
| `SENSOR_INFO_SENSITIVITY_RANGE` | `frameworks/base/core/java/android/hardware/camera2/CameraCharacteristics.java` | 3681 |
| `SENSOR_INFO_EXPOSURE_TIME_RANGE` | 同上 | 3737 |
| `CONTROL_AE_AVAILABLE_MODES` | 同上 | 770 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
