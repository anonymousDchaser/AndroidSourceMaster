# 美颜 Shader 完整 Demo（Camera2 + GLES）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

手机前置自拍、车机座舱监控、视频会议都需要轻量美颜：磨皮、提亮、锐化、肤色保护。工业界把美颜分成两类：

- **GPU 轻量美颜**：App 层 shader，磨皮 + 肤色掩码 + 锐化，延迟低、可移植，适合预览/录像。
- **HAL/Extension 重美颜**：人脸关键点、瘦脸、大眼、3D 结构光，依赖 OEM 算法，第三方不可假设。

本 Demo 实现 App 层轻量美颜链：

```text
Camera2 PRIVATE → SurfaceTexture → GLES shader（磨皮 + 肤色掩码 + 锐化）→ GLSurfaceView
```

**功能需求**：

1. 磨皮强度 0~1 可调，默认 0.5。
2. 肤色掩码：只磨皮肤，不糊背景/头发/嘴唇。
3. 锐化：补偿磨皮带来的细节损失。
4. 降采样开关：`uSampleStep=2` 时用 2 像素步长采样，降低 GPU 采样次数。
5. 功能开关 `persist.sys.camera.demo.beauty`，默认关闭；关闭时输出原图。
6. 1080p@30 预览稳定，切前后台不崩。

**非功能需求**：

- 1080p@30 下单帧 GPU 时间小于 8ms（中端 SoC，目标值，需实测）。
- 预览路径零 CPU 像素拷贝。
- 磨皮不产生明显「塑料脸」；肤色掩码边缘平滑。

## 2. AOSP 原生实现全景

Camera2 **没有美颜 API**。AOSP 提供的是「相机帧 → GPU 纹理」的积木：

1. **相机输出**：`CameraDevice.createCaptureSession`（`CameraDevice.java:243`）、`createCaptureRequest`（`:1211`）、`CameraCaptureSession.setRepeatingRequest`（`CameraCaptureSession.java:601`）。
2. **SurfaceTexture**：构造（`SurfaceTexture.java:120`）、`setDefaultBufferSize`（`:241`）、`setOnFrameAvailableListener`（`:185`）、`updateTexImage`（`:250`）、`getTransformMatrix`（`:322`）、`release`（`:378`）。
3. **GLES**：`glCreateShader`（`GLES20.java:551`）、`glDrawArrays`（`:673`）、`glUseProgram`（`:1775`）、`glUniform1f`（`:1514`）。
4. **GLSurfaceView**：`setRenderer`（`GLSurfaceView.java:356`）、`setEGLContextClientVersion`（`:481`）。

**调用链**：

```mermaid
sequenceDiagram
    participant CAM as Camera2
    participant ST as SurfaceTexture
    participant GL as GL 渲染线程
    participant VIEW as GLSurfaceView
    CAM->>ST: PRIVATE buffer
    ST-->>GL: onFrameAvailable
    GL->>ST: updateTexImage 与 getTransformMatrix
    GL->>GL: 磨皮 肤色掩码 锐化
    GL->>VIEW: eglSwapBuffers 上屏
```

**评述**：美颜是「在片元 shader 里对邻域采样 + 按肤色权重混合」；它不改变相机链路，只改变最后一步的像素运算。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| Camera2 美颜 API | ❌ | 无；需 App shader 或 OEM Extension |
| 磨皮/锐化 | ❌ | shader 自行实现 |
| 肤色检测 | ❌ | 自行用 YCbCr/HSV 阈值 |
| 人脸关键点/瘦脸 | ❌ | 需要人脸检测模型，通常 OEM 提供 |
| 前置镜像 | ⚠️ | 需按 `LENS_FACING_FRONT` 处理 |
| 录像美颜 | ⚠️ | 需 GL 输出接 `MediaCodec.createInputSurface` |
| OEM 美颜 | ⚠️ | CameraExtension/私有 tag，第三方不可假设 |

**结论**：本 Demo 只做「轻量、可移植」的 shader 美颜；瘦脸/大眼/3D 美颜不在 App 层硬做，交给 OEM。

## 4. 方案选型

| 方案 | 原理 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. 单 pass 9 tap + 肤色掩码 | 一次采样邻域，按肤色混合 | 实现简单、延迟低 | 磨皮半径有限 | **本 Demo** |
| B. 双边滤波 | 空间+颜色权重 | 保边更好 | 采样多、GPU 重 | 中高端 |
| C. 分离式高斯（横+纵） | 两 pass FBO | 大半径高效 | 需要 FBO/两张纹理 | 高质量 |
| D. 降采样 + 上采样 | 半分辨率磨皮 | 采样少、半径大 | 需要 FBO，边缘需处理 | 量产常用 |
| E. HAL/Extension | OEM 算法 | 效果最好 | 不可移植 | 旗舰 |

**选型结论**：Demo 用 A；量产建议 D（半分辨率 FBO + 上采样），并在 GPU 预算内调半径。

## 5. 完整实现

### 5.1 工程结构

```text
app/src/main/java/com/example/camerabeauty/
  BeautyRenderer.java
  BeautyGLSurfaceView.java
  CameraBeautyController.java
  MainActivity.java
```

### 5.2 美颜 shader

```glsl
#extension GL_OES_EGL_image_external : require
precision mediump float;

uniform samplerExternalOES uTexture;
uniform mat4 uTexMatrix;
uniform vec2 uTexelSize;     // 1/width, 1/height
uniform float uStrength;     // 0..1
uniform float uSharpen;      // 0..1
uniform float uSampleStep;   // 1 或 2（降采样）
varying vec2 vTexCoord;

float luma(vec3 c) { return dot(c, vec3(0.299, 0.587, 0.114)); }

// 肤色掩码：YCbCr 近似，返回 0..1
float skinMask(vec3 c) {
    float y  = luma(c);
    float cb = (c.b - y) * 0.564 + 0.5;
    float cr = (c.r - y) * 0.713 + 0.5;
    float mCb = smoothstep(0.30, 0.38, cb) * (1.0 - smoothstep(0.52, 0.60, cb));
    float mCr = smoothstep(0.52, 0.58, cr) * (1.0 - smoothstep(0.70, 0.78, cr));
    float mY  = smoothstep(0.15, 0.25, y) * (1.0 - smoothstep(0.92, 0.98, y));
    return mCb * mCr * mY;
}

// 9 tap 均值（可换成高斯权重）
vec3 blur9(vec2 uv, vec2 step) {
    vec3 s = vec3(0.0);
    s += texture2D(uTexture, uv + vec2(-1.0, -1.0) * step).rgb;
    s += texture2D(uTexture, uv + vec2( 0.0, -1.0) * step).rgb;
    s += texture2D(uTexture, uv + vec2( 1.0, -1.0) * step).rgb;
    s += texture2D(uTexture, uv + vec2(-1.0,  0.0) * step).rgb;
    s += texture2D(uTexture, uv).rgb;
    s += texture2D(uTexture, uv + vec2( 1.0,  0.0) * step).rgb;
    s += texture2D(uTexture, uv + vec2(-1.0,  1.0) * step).rgb;
    s += texture2D(uTexture, uv + vec2( 0.0,  1.0) * step).rgb;
    s += texture2D(uTexture, uv + vec2( 1.0,  1.0) * step).rgb;
    return s / 9.0;
}

void main() {
    vec2 uv = (uTexMatrix * vec4(vTexCoord, 0.0, 1.0)).xy;
    vec3 src = texture2D(uTexture, uv).rgb;
    vec2 step = uTexelSize * uSampleStep;

    vec3 blurred = blur9(uv, step);
    // 保边：边缘处少磨，平坦处多磨
    float detail = length(src - blurred);
    float edge = smoothstep(0.08, 0.25, detail);   // 实测可调
    vec3 smoothColor = mix(blurred, src, edge);

    // 肤色掩码决定磨皮范围
    float mask = skinMask(src) * uStrength;
    vec3 beauty = mix(src, smoothColor, mask);

    // 锐化补偿
    vec3 sharpened = beauty + (beauty - blurred) * (uSharpen * 0.8);
    gl_FragColor = vec4(clamp(sharpened, 0.0, 1.0), 1.0);
}
```

**参数说明**：

- `uStrength`：整体磨皮强度；0 原图，1 全磨。
- `uSharpen`：锐化量；磨皮越强，锐化可略增。
- `uSampleStep`：1 为全分辨率采样，2 为隔像素采样（降低采样次数，但磨皮半径变大、边缘略糊）。
- `edge` 的阈值是经验值，必须用真实人脸/背景样本调；不同机型/镜头要重新标定。

### 5.3 渲染器

```java
// BeautyRenderer.java
package com.example.camerabeauty;

import android.content.Context;
import android.graphics.SurfaceTexture;
import android.opengl.*;
import java.io.*;
import java.nio.*;
import javax.microedition.khronos.egl.EGLConfig;
import javax.microedition.khronos.opengles.GL10;

public final class BeautyRenderer implements GLSurfaceView.Renderer,
        SurfaceTexture.OnFrameAvailableListener {
    private final Context context;
    private static final float[] QUAD = {
            -1f, -1f, 0f, 0f,
             1f, -1f, 1f, 0f,
            -1f,  1f, 0f, 1f,
             1f,  1f, 1f, 1f,
    };

    private final int[] cameraTex = new int[1];
    private SurfaceTexture surfaceTexture;
    private int program;
    private int aPosition, aTexCoord, uTexMatrix, uTexture;
    private int uTexelSize, uStrength, uSharpen, uSampleStep;
    private final float[] texMatrix = new float[16];
    private FloatBuffer quad;
    private volatile boolean frameAvailable;

    private volatile float strength = 0.5f;
    private volatile float sharpen = 0.15f;
    private volatile float sampleStep = 1f;
    private int width = 1920, height = 1080;

    public BeautyRenderer(Context context) { this.context = context; }

    public SurfaceTexture getSurfaceTexture() { return surfaceTexture; }
    public void setStrength(float v) { strength = clamp01(v); }
    public void setSharpen(float v) { sharpen = clamp01(v); }
    public void setSampleStep(float v) { sampleStep = (v >= 2f) ? 2f : 1f; }
    public void setBufferSize(int w, int h) { width = w; height = h; }

    @Override
    public void onSurfaceCreated(GL10 unused, EGLConfig config) {
        GLES20.glClearColor(0f, 0f, 0f, 1f);
        program = buildProgram();
        aPosition = GLES20.glGetAttribLocation(program, "aPosition");
        aTexCoord = GLES20.glGetAttribLocation(program, "aTexCoord");
        uTexMatrix = GLES20.glGetUniformLocation(program, "uTexMatrix");
        uTexture = GLES20.glGetUniformLocation(program, "uTexture");
        uTexelSize = GLES20.glGetUniformLocation(program, "uTexelSize");
        uStrength = GLES20.glGetUniformLocation(program, "uStrength");
        uSharpen = GLES20.glGetUniformLocation(program, "uSharpen");
        uSampleStep = GLES20.glGetUniformLocation(program, "uSampleStep");

        ByteBuffer bb = ByteBuffer.allocateDirect(QUAD.length * 4)
                .order(ByteOrder.nativeOrder());
        quad = bb.asFloatBuffer();
        quad.put(QUAD).position(0);

        GLES20.glGenTextures(1, cameraTex, 0);
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, cameraTex[0]);
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES,
                GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR);
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES,
                GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR);
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES,
                GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE);
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES,
                GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE);

        surfaceTexture = new SurfaceTexture(cameraTex[0]); // 行 120
        surfaceTexture.setDefaultBufferSize(width, height); // 行 241
        surfaceTexture.setOnFrameAvailableListener(this);  // 行 185
    }

    @Override
    public void onSurfaceChanged(GL10 unused, int w, int h) {
        GLES20.glViewport(0, 0, w, h);
    }

    @Override
    public void onDrawFrame(GL10 unused) {
        if (frameAvailable && surfaceTexture != null) {
            surfaceTexture.updateTexImage();                // 行 250
            surfaceTexture.getTransformMatrix(texMatrix);   // 行 322
            frameAvailable = false;
        }
        GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT);
        GLES20.glUseProgram(program);
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0);
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, cameraTex[0]);
        GLES20.glUniform1i(uTexture, 0);
        GLES20.glUniformMatrix4fv(uTexMatrix, 1, false, texMatrix, 0);
        GLES20.glUniform2f(uTexelSize, 1f / width, 1f / height);
        GLES20.glUniform1f(uStrength, strength);           // GLES20.java:1514
        GLES20.glUniform1f(uSharpen, sharpen);
        GLES20.glUniform1f(uSampleStep, sampleStep);

        quad.position(0);
        GLES20.glEnableVertexAttribArray(aPosition);
        GLES20.glVertexAttribPointer(aPosition, 2, GLES20.GL_FLOAT, false, 16, quad);
        quad.position(2);
        GLES20.glEnableVertexAttribArray(aTexCoord);
        GLES20.glVertexAttribPointer(aTexCoord, 2, GLES20.GL_FLOAT, false, 16, quad);
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4); // GLES20.java:673
        GLES20.glDisableVertexAttribArray(aPosition);
        GLES20.glDisableVertexAttribArray(aTexCoord);
    }

    @Override public void onFrameAvailable(SurfaceTexture st) { frameAvailable = true; }

    private int buildProgram() {
        int vs = compile(GLES20.GL_VERTEX_SHADER, VERTEX);
        int fs = compile(GLES20.GL_FRAGMENT_SHADER, loadAsset("beauty_frag.glsl"));
        int p = GLES20.glCreateProgram();
        GLES20.glAttachShader(p, vs);
        GLES20.glAttachShader(p, fs);
        GLES20.glLinkProgram(p);
        GLES20.glUseProgram(p);                            // GLES20.java:1775
        return p;
    }

    private static int compile(int type, String src) {
        int s = GLES20.glCreateShader(type);               // GLES20.java:551
        GLES20.glShaderSource(s, src);
        GLES20.glCompileShader(s);
        int[] ok = new int[1];
        GLES20.glGetShaderiv(s, GLES20.GL_COMPILE_STATUS, ok, 0);
        if (ok[0] == 0) {
            String log = GLES20.glGetShaderInfoLog(s);
            GLES20.glDeleteShader(s);
            throw new RuntimeException("shader compile failed: " + log);
        }
        return s;
    }

    private static float clamp01(float v) { return Math.max(0f, Math.min(1f, v)); }

    private static final String VERTEX =
            "attribute vec4 aPosition; attribute vec4 aTexCoord; varying vec2 vTexCoord;" +
            "void main(){ gl_Position=aPosition; vTexCoord=aTexCoord.xy; }";

    /** shader 原文放 assets/beauty_frag.glsl，内容与 5.2 一致。 */
    private String loadAsset(String name) {
        try (InputStream in = context.getAssets().open(name);
             ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buf = new byte[4096];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            return out.toString("UTF-8");
        } catch (IOException e) {
            throw new RuntimeException("load shader failed: " + name, e);
        }
    }
}
```

> 生产代码请把 5.2 的 shader 原文完整放进 `FRAGMENT` 常量；这里为控制篇幅只留占位注释。

### 5.4 GLSurfaceView 封装

```java
// BeautyGLSurfaceView.java
package com.example.camerabeauty;

import android.content.Context;
import android.opengl.GLSurfaceView;

public final class BeautyGLSurfaceView extends GLSurfaceView {
    public BeautyGLSurfaceView(Context context) {
        super(context);
        setEGLContextClientVersion(2);          // GLSurfaceView.java 行 481
        setRenderer(new BeautyRenderer(context)); // 行 356
    }
}
```

### 5.5 Camera2 控制器

```java
// CameraBeautyController.java（核心片段）
public void start(String cameraId, SurfaceTexture texture) throws CameraAccessException {
    Surface surface = new Surface(texture);
    CameraManager cm = (CameraManager) context.getSystemService(Context.CAMERA_SERVICE);
    cm.openCamera(cameraId, new CameraDevice.StateCallback() {          // CameraManager.java:825
        @Override public void onOpened(CameraDevice d) {
            camera = d;
            try {
                d.createCaptureSession(Collections.singletonList(surface),
                        new CameraCaptureSession.StateCallback() {
                    @Override public void onConfigured(CameraCaptureSession s) {
                        session = s;
                        try {
                            CaptureRequest.Builder b = d.createCaptureRequest(
                                    CameraDevice.TEMPLATE_PREVIEW);     // CameraDevice.java:1211
                            b.addTarget(surface);
                            s.setRepeatingRequest(b.build(), null, handler); // :601
                        } catch (CameraAccessException e) { throw new RuntimeException(e); }
                    }
                    @Override public void onConfigureFailed(CameraCaptureSession s) { }
                }, handler);                                            // CameraDevice.java:243
            } catch (CameraAccessException e) { throw new RuntimeException(e); }
        }
        @Override public void onDisconnected(CameraDevice d) { d.close(); }
        @Override public void onError(CameraDevice d, int error) { d.close(); }
    }, handler);
}
```

### 5.6 功能开关

```java
static boolean beautyEnabled() {
    try {
        Class<?> sp = Class.forName("android.os.SystemProperties");
        return (Boolean) sp.getMethod("getBoolean", String.class, boolean.class)
                .invoke(null, "persist.sys.camera.demo.beauty", false);
    } catch (Throwable t) { return false; }
}
```

关闭时 `uStrength=0` 且 `uSharpen=0`，输出原图；或直接跳过 GL 链走原生预览。

### 5.7 降采样的两种做法

- **采样步长版（本 Demo）**：`uSampleStep=2`，每个 tap 间隔 2 像素。实现简单，但磨皮半径变大、细节损失更明显。
- **FBO 半分辨率版（量产推荐）**：把相机帧先渲染到 `width/2 × height/2` 的 FBO，做 9 tap 磨皮，再上采样回全分辨率与原图混合。采样数降到 1/4，半径翻倍；需要额外一张纹理和两次 draw call。

## 6. 集成编译

**普通 App**：

```gradle
android {
    compileSdk 33
    defaultConfig { minSdk 30; targetSdk 33 }
}
```

**系统 App**：

```bp
android_app {
    name: "CameraBeautyDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
}
```

**属性声明**：

```text
persist.sys.camera.demo.beauty u:object_r:system_prop:s0 exact bool
```

## 7. 验证方法

```bash
# 1. 打开开关
adb root
adb shell setprop persist.sys.camera.demo.beauty true

# 2. 调强度（若做了调试属性）
adb shell setprop persist.sys.camera.demo.beauty.strength 0.5

# 3. 帧率/GPU
adb shell dumpsys gfxinfo <包名>
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell top -H -p $(pidof cameraserver)

# 4. shader 编译/GL 错误
adb logcat -s BeautyRenderer Adreno-GSL mali_gralloc
```

**验收口径（目标值，需实测）**：

| 项 | 口径 |
|---|---|
| 预览帧率 | 1080p@30 丢帧率 < 1% |
| 单帧 GPU | 8ms 以内（中端 SoC，用 timer query/perfetto 测） |
| 磨皮效果 | 肤色区域平滑、背景/头发边缘保留、无明显塑料感 |
| 长时间 | 30 分钟预览无内存增长、无 GL 泄漏 |
| 关闭开关 | 画面与原生预览一致 |

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 全脸糊成一片 | 肤色掩码范围过宽/edge 阈值过低 | 关掉 mask 单独看 blur | 收窄 Cb/Cr 阈值，提高 edge |
| 磨皮无效果 | `uStrength=0` 或 mask 全 0 | 输出 mask 可视化 | 检查 YCbCr 公式与阈值 |
| 画面偏色 | 在非线性空间做混合 | 检查是否 sRGB 直接混 | 需要时先转线性再混 |
| 边缘光晕 | 锐化过强 | 降 `uSharpen` | 锐化限制在 0.2 内 |
| 前置画面反 | 未处理 facing | 对比预览/成片 | 前置翻转 X |
| 帧率下降 | 采样步长 1 + 大分辨率 | `dumpsys gfxinfo` | 改 `uSampleStep=2` 或 FBO 半分辨率 |
| shader 编译失败 | GLSL 语法/精度 | 看编译日志 | 修正 shader，保留日志 |
| 切后台崩溃 | GL 线程销毁后相机回调 | 生命周期顺序 | 先停相机再 `onPause` |
| 内存增长 | 纹理/Program 未释放 | `dumpsys meminfo` | `release()` 释放 |

## 9. 风险回退

- **功能开关**：`persist.sys.camera.demo.beauty`，默认 `false`。
- **代码回退**：`uStrength=0`、`uSharpen=0`，或直接走 `SurfaceView` 原生预览。
- **降级**：
  - shader 编译失败：记录日志，输出原图。
  - 高温/低电量：`uSampleStep=2` 或降分辨率。
  - 前置/后置效果差异大：按 `LENS_FACING` 分别配置阈值。
- **灰度**：按机型/项目开关，压测 30 分钟 + 前后台切换 + 不同光照。

## 10. 延伸问答

**Q1. 为什么美颜要肤色掩码？**
A：只磨皮肤，避免把背景、头发、嘴唇、眼睛磨糊；YCbCr 的 Cb/Cr 范围是轻量近似，量产常用人脸分割模型。

**Q2. 磨皮为什么会导致「塑料脸」？**
A：过度平均丢失高频细节。用 edge 权重保边、加少量锐化、控制强度，可以缓解。

**Q3. 9 tap 和高斯模糊的区别？**
A：9 tap 是均值/近似高斯；真正高斯需要权重与更大半径。9 tap 成本低，适合预览。

**Q4. 降采样为什么能省 GPU？**
A：半分辨率像素数是 1/4，同样 9 tap 的采样总数降到 1/4；上采样时再与原图混合。

**Q5. 美颜放在 YUV 还是 RGB 做？**
A：GPU 预览通常是 RGB；肤色检测用 YCbCr 公式在 shader 里算即可。若在 YUV 域做，要注意 UV 分辨率减半。

**Q6. 录像美颜怎么做？**
A：GL 输出接 `MediaCodec.createInputSurface`（`MediaCodec.java:2308`），不要编码后再解压。

**Q7. 前置摄像头美颜要注意什么？**
A：镜像方向、肤色阈值（不同光照）、以及成片与预览的一致性。

**Q8. 怎么测 shader 的真实 GPU 时间？**
A：`GL_EXT_disjoint_timer_query`（GLES3）或 `perfetto` 的 GPU 计数器；`dumpsys gfxinfo` 只能看帧级，不够细。

**Q9. 美颜和 CameraExtension 的关系？**
A：CameraExtension 的 `EXTENSION_FACE_RETOUCH` 是 OEM 重美颜；App shader 是轻量替代，二者不冲突，可按机型选择。

**Q10. 这个 Demo 能直接量产吗？**
A：不能。需补：人脸检测/分割、前后置差异、录像编码、GPU 预算调优、长时间压测、异常恢复。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `SurfaceTexture` 构造 | `frameworks/base/graphics/java/android/graphics/SurfaceTexture.java` | 120 |
| `setDefaultBufferSize` | 同上 | 241 |
| `setOnFrameAvailableListener` | 同上 | 185 |
| `updateTexImage` | 同上 | 250 |
| `getTransformMatrix` | 同上 | 322 |
| `GLES20.glCreateShader` | `frameworks/base/opengl/java/android/opengl/GLES20.java` | 551 |
| `GLES20.glDrawArrays` | 同上 | 673 |
| `GLES20.glUniform1f` | 同上 | 1514 |
| `GLES20.glUseProgram` | 同上 | 1775 |
| `GLES11Ext.GL_TEXTURE_EXTERNAL_OES` | `frameworks/base/opengl/java/android/opengl/GLES11Ext.java` | 128 |
| `GLSurfaceView.setRenderer` | `frameworks/base/opengl/java/android/opengl/GLSurfaceView.java` | 356 |
| `GLSurfaceView.setEGLContextClientVersion` | 同上 | 481 |
| `CameraManager.openCamera` | `frameworks/base/core/java/android/hardware/camera2/CameraManager.java` | 825 |
| `CameraDevice.createCaptureSession` | `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java` | 243 |
| `CameraDevice.createCaptureRequest` | 同上 | 1211 |
| `CameraCaptureSession.setRepeatingRequest` | `frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java` | 601 |
| `MediaCodec.createInputSurface` | `frameworks/base/media/java/android/media/MediaCodec.java` | 2308 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
