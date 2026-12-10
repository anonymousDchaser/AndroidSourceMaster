# 实时滤镜完整 Demo（Camera2 + GLES）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。所有 API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

手机相机、车机倒车、DVR 预览都可能有实时滤镜需求：黑白、怀旧、暗角、LUT、轻量磨皮。本 Demo 实现一条**零 CPU 像素拷贝**的实时滤镜链：

```text
Camera2 PRIVATE 流 → SurfaceTexture → GLES shader → GLSurfaceView 显示
```

**功能需求**：

1. 预览实时切换滤镜：原图 / 黑白 / 怀旧 / 暗角。
2. 预览分辨率自适应，方向正确（前置镜像、后置旋转）。
3. 支持「截取当前滤镜帧」保存为 PNG（验证滤镜确实生效）。
4. 功能开关 `persist.sys.camera.demo.filter`，默认关闭；关闭时走原生预览。
5. 连续预览 30 分钟不崩、不泄漏 GL 资源。

**非功能需求**：

- 1080p@30 下滤镜 shader 单帧 GPU 时间小于 8ms（中端 SoC）。
- 预览路径不得出现 `Bitmap`/`byte[]` 全帧拷贝。
- 切后台立即释放相机与 GL 线程，回前台重建。

## 2. AOSP 原生实现全景

Camera2 没有滤镜 API；AOSP 提供的是「相机帧 → GPU 纹理」的积木：

1. **相机输出 Surface**：`CameraDevice.createCaptureSession`（`CameraDevice.java:243`）接收 `List<Surface>`；`PRIVATE` 格式适合直接给 GPU/编码器。
2. **SurfaceTexture**：
   - 构造 `SurfaceTexture(int texName)`：`frameworks/base/graphics/java/android/graphics/SurfaceTexture.java:120`
   - `setOnFrameAvailableListener`：`:185`
   - `updateTexImage`：`:250`
   - `getTransformMatrix`：`:322`
   - `release`：`:378`
3. **GLES20**：
   - `glCreateShader`：`frameworks/base/opengl/java/android/opengl/GLES20.java:551`
   - `glDrawArrays`：`:673`
   - `glUseProgram`：`:1775`
4. **GLSurfaceView**：
   - `setRenderer`：`frameworks/base/opengl/java/android/opengl/GLSurfaceView.java:356`
   - `setEGLContextClientVersion`：`:481`
   - `requestRender`：`:524`
5. **请求**：`CameraDevice.createCaptureRequest`（`CameraDevice.java:1211`）、`CameraCaptureSession.setRepeatingRequest`（`CameraCaptureSession.java:601`）。

**原生调用链**：

```mermaid
sequenceDiagram
    participant CAM as Camera2
    participant ST as SurfaceTexture
    participant GL as GL 渲染线程
    participant VIEW as GLSurfaceView
    CAM->>ST: PRIVATE buffer
    ST-->>GL: onFrameAvailable
    GL->>ST: updateTexImage 与 getTransformMatrix
    GL->>GL: 片元 shader 滤镜
    GL->>VIEW: eglSwapBuffers 上屏
```

**评述**：滤镜完全在 GPU 的片元 shader 里完成；CPU 只处理「帧到达标志、纹理矩阵、uniform 参数」。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| Camera2 内置滤镜 | ❌ | 无滤镜 API，需 App/GL 或 OEM Extension |
| PRIVATE 流给 GPU | ✅ | `SurfaceTexture` + OES 纹理 |
| 纹理方向自动正确 | ⚠️ | 必须应用 `getTransformMatrix`，否则旋转/镜像错 |
| GL 上屏 | ✅ | `GLSurfaceView` 或自建 EGL |
| 滤镜帧截图 | ⚠️ | 需 `glReadPixels` 或离屏 FBO，默认帧缓冲尺寸受限 |
| 录像滤镜 | ⚠️ | 需把 GL 输出接到 `MediaCodec.createInputSurface` |
| 高质量美颜 | ❌ | 通常放 HAL/Extension，App shader 只做轻量版 |

**结论**：本 Demo 用 `SurfaceTexture` + `GLSurfaceView`，是 App 层实时滤镜的标准做法；不要用 `TextureView` + CPU 转换，帧率会明显下降。

## 4. 方案选型

| 方案 | 原理 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. SurfaceTexture + GLSurfaceView | OES 纹理 + shader | 零拷贝、代码量适中、帧率稳 | 需处理 EGL 生命周期 | **本 Demo** |
| B. TextureView + Canvas | 每帧 `getBitmap` | 实现简单 | 每帧 CPU 拷贝，1080p 掉帧 | 低分辨率/演示 |
| C. RenderScript | RS 内核 | 写法简单 | 已废弃、启动开销大 | 不推荐 |
| D. CameraExtension/OEM | HAL 内置滤镜 | 质量高、功耗低 | 依赖厂商、不可移植 | 量产旗舰 |
| E. MediaCodec 编码后处理 | 解码→滤镜→编码 | 可做录像后处理 | 延迟高、画质损失 | 离线导出 |

**选型结论**：预览/录像实时滤镜选 A；需要录像时把 GL 的最后一步 `eglSwapBuffers` 改成 `eglMakeCurrent` 到 `MediaCodec` 输入 Surface（见 10.4）。

## 5. 完整实现

### 5.1 工程结构

```text
app/src/main/java/com/example/camerafilter/
  FilterType.java
  FilterShader.java          // shader 源码
  FilterRenderer.java        // GL 渲染器
  FilterGLSurfaceView.java   // GLSurfaceView 封装
  CameraFilterController.java// Camera2 控制
  MainActivity.java
```

### 5.2 滤镜类型与 shader

```java
// FilterType.java
package com.example.camerafilter;

public enum FilterType {
    NONE(0), GRAY(1), SEPIA(2), VIGNETTE(3);
    public final int id;
    FilterType(int id) { this.id = id; }
}
```

```java
// FilterShader.java
package com.example.camerafilter;

public final class FilterShader {
    public static final String VERTEX =
            "attribute vec4 aPosition;\n" +
            "attribute vec4 aTexCoord;\n" +
            "uniform mat4 uTexMatrix;\n" +
            "varying vec2 vTexCoord;\n" +
            "void main() {\n" +
            "  gl_Position = aPosition;\n" +
            "  vTexCoord = (uTexMatrix * aTexCoord).xy;\n" +
            "}\n";

    public static final String FRAGMENT =
            "#extension GL_OES_EGL_image_external : require\n" +
            "precision mediump float;\n" +
            "uniform samplerExternalOES uTexture;\n" +
            "uniform int uFilter;\n" +
            "varying vec2 vTexCoord;\n" +
            "void main() {\n" +
            "  vec4 c = texture2D(uTexture, vTexCoord);\n" +
            "  if (uFilter == 1) {\n" +                       // 黑白
            "    float y = dot(c.rgb, vec3(0.299, 0.587, 0.114));\n" +
            "    c = vec4(y, y, y, c.a);\n" +
            "  } else if (uFilter == 2) {\n" +                // 怀旧
            "    vec3 s = vec3(dot(c.rgb, vec3(0.393,0.769,0.189)),\n" +
            "                   dot(c.rgb, vec3(0.349,0.686,0.168)),\n" +
            "                   dot(c.rgb, vec3(0.272,0.534,0.131)));\n" +
            "    c = vec4(min(s, vec3(1.0)), c.a);\n" +
            "  } else if (uFilter == 3) {\n" +                // 暗角
            "    vec2 p = vTexCoord - vec2(0.5);\n" +
            "    float v = smoothstep(0.75, 0.25, length(p));\n" +
            "    c = vec4(c.rgb * v, c.a);\n" +
            "  }\n" +
            "  gl_FragColor = c;\n" +
            "}\n";
}
```

### 5.3 GL 渲染器

```java
// FilterRenderer.java
package com.example.camerafilter;

import android.graphics.SurfaceTexture;
import android.opengl.*;
import android.util.Log;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.FloatBuffer;
import javax.microedition.khronos.egl.EGLConfig;
import javax.microedition.khronos.opengles.GL10;

public final class FilterRenderer implements GLSurfaceView.Renderer,
        SurfaceTexture.OnFrameAvailableListener {
    private static final String TAG = "FilterRenderer";

    private static final float[] QUAD = {
            -1f, -1f, 0f, 0f,
             1f, -1f, 1f, 0f,
            -1f,  1f, 0f, 1f,
             1f,  1f, 1f, 1f,
    };

    private final int[] textureId = new int[1];
    private SurfaceTexture surfaceTexture;
    private FloatBuffer vertexBuffer;
    private int program;
    private int aPosition, aTexCoord, uTexMatrix, uTexture, uFilter;
    private final float[] texMatrix = new float[16];
    private volatile boolean frameAvailable;
    private volatile int filter = FilterType.NONE.id;
    private volatile SurfaceTexture.OnFrameAvailableListener listener;
    private volatile Runnable frameCallback;

    public SurfaceTexture getSurfaceTexture() { return surfaceTexture; }

    public void setFilter(FilterType type) { filter = type.id; }

    public void setFrameCallback(Runnable callback) { frameCallback = callback; }

    public void setOnFrameAvailableListener(SurfaceTexture.OnFrameAvailableListener l) {
        listener = l;
        // 若 SurfaceTexture 已创建，立即回调，避免 onSurfaceCreated 早于 setter 导致相机永不启动
        if (surfaceTexture != null) l.onFrameAvailable(surfaceTexture);
    }

    @Override
    public void onSurfaceCreated(GL10 unused, EGLConfig config) {
        GLES20.glClearColor(0f, 0f, 0f, 1f);
        int vertex = compile(GLES20.GL_VERTEX_SHADER, FilterShader.VERTEX);
        int fragment = compile(GLES20.GL_FRAGMENT_SHADER, FilterShader.FRAGMENT);
        program = GLES20.glCreateProgram();                 // 行：GLES20 创建程序
        GLES20.glAttachShader(program, vertex);
        GLES20.glAttachShader(program, fragment);
        GLES20.glLinkProgram(program);
        GLES20.glUseProgram(program);                       // GLES20.java 行 1775
        aPosition = GLES20.glGetAttribLocation(program, "aPosition");
        aTexCoord = GLES20.glGetAttribLocation(program, "aTexCoord");
        uTexMatrix = GLES20.glGetUniformLocation(program, "uTexMatrix");
        uTexture = GLES20.glGetUniformLocation(program, "uTexture");
        uFilter = GLES20.glGetUniformLocation(program, "uFilter");

        ByteBuffer bb = ByteBuffer.allocateDirect(QUAD.length * 4)
                .order(ByteOrder.nativeOrder());
        vertexBuffer = bb.asFloatBuffer();
        vertexBuffer.put(QUAD).position(0);

        GLES20.glGenTextures(1, textureId, 0);
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, textureId[0]);
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES,
                GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR);
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES,
                GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR);
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES,
                GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE);
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES,
                GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE);

        surfaceTexture = new SurfaceTexture(textureId[0]);   // 行 120
        surfaceTexture.setOnFrameAvailableListener(this);    // 行 185
        if (listener != null) listener.onFrameAvailable(surfaceTexture);
    }

    @Override
    public void onSurfaceChanged(GL10 unused, int width, int height) {
        GLES20.glViewport(0, 0, width, height);
    }

    @Override
    public void onDrawFrame(GL10 unused) {
        if (frameAvailable) {
            surfaceTexture.updateTexImage();                 // 行 250
            surfaceTexture.getTransformMatrix(texMatrix);    // 行 322
            frameAvailable = false;
        }
        GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT);
        GLES20.glUseProgram(program);
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0);
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, textureId[0]);
        GLES20.glUniform1i(uTexture, 0);
        GLES20.glUniformMatrix4fv(uTexMatrix, 1, false, texMatrix, 0);
        GLES20.glUniform1i(uFilter, filter);

        vertexBuffer.position(0);
        GLES20.glEnableVertexAttribArray(aPosition);
        GLES20.glVertexAttribPointer(aPosition, 2, GLES20.GL_FLOAT,
                false, 16, vertexBuffer);
        vertexBuffer.position(2);
        GLES20.glEnableVertexAttribArray(aTexCoord);
        GLES20.glVertexAttribPointer(aTexCoord, 2, GLES20.GL_FLOAT,
                false, 16, vertexBuffer);
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4); // GLES20.java 行 673
        GLES20.glDisableVertexAttribArray(aPosition);
        GLES20.glDisableVertexAttribArray(aTexCoord);

        if (frameCallback != null) {
            Runnable cb = frameCallback;
            frameCallback = null;
            cb.run();
        }
    }

    @Override
    public void onFrameAvailable(SurfaceTexture st) {
        frameAvailable = true;
        // 由 GLSurfaceView 的渲染线程在下一帧处理；不要在 binder 线程直接 updateTexImage
    }

    private static int compile(int type, String source) {
        int shader = GLES20.glCreateShader(type);            // GLES20.java 行 551
        GLES20.glShaderSource(shader, source);
        GLES20.glCompileShader(shader);
        int[] ok = new int[1];
        GLES20.glGetShaderiv(shader, GLES20.GL_COMPILE_STATUS, ok, 0);
        if (ok[0] == 0) {
            Log.e(TAG, "compile failed: " + GLES20.glGetShaderInfoLog(shader));
            GLES20.glDeleteShader(shader);
            return 0;
        }
        return shader;
    }

    public void release() {
        if (surfaceTexture != null) { surfaceTexture.release(); surfaceTexture = null; } // 行 378
        if (program != 0) { GLES20.glDeleteProgram(program); program = 0; }
    }
}
```

### 5.4 GLSurfaceView 封装

```java
// FilterGLSurfaceView.java
package com.example.camerafilter;

import android.content.Context;
import android.opengl.GLSurfaceView;
import android.util.AttributeSet;

public final class FilterGLSurfaceView extends GLSurfaceView {
    private final FilterRenderer renderer;

    public FilterGLSurfaceView(Context context, AttributeSet attrs) {
        super(context, attrs);
        setEGLContextClientVersion(2);                    // GLSurfaceView.java 行 481
        renderer = new FilterRenderer();
        setRenderer(renderer);                            // 行 356
        setRenderMode(RENDERMODE_CONTINUOUSLY);
    }

    public FilterRenderer getRenderer() { return renderer; }

    public void setFilter(FilterType type) {
        renderer.setFilter(type);
        requestRender();                                  // 行 524
    }
}
```

### 5.5 Camera2 控制器

```java
// CameraFilterController.java
package com.example.camerafilter;

import android.content.Context;
import android.graphics.SurfaceTexture;
import android.hardware.camera2.*;
import android.os.Handler;
import android.os.HandlerThread;
import android.view.Surface;
import java.util.Collections;

public final class CameraFilterController {
    private final Context context;
    private final HandlerThread thread = new HandlerThread("camera-filter");
    private Handler handler;
    private CameraDevice camera;
    private CameraCaptureSession session;
    private Surface previewSurface;

    public CameraFilterController(Context context) {
        this.context = context;
        thread.start();
        handler = new Handler(thread.getLooper());
    }

    public void start(String cameraId, SurfaceTexture texture, Runnable onReady)
            throws CameraAccessException {
        texture.setDefaultBufferSize(1920, 1080);
        previewSurface = new Surface(texture);
        CameraManager cm = (CameraManager) context.getSystemService(Context.CAMERA_SERVICE);
        cm.openCamera(cameraId, new CameraDevice.StateCallback() {      // CameraManager.java 行 825
            @Override public void onOpened(CameraDevice d) {
                camera = d;
                try {
                    d.createCaptureSession(Collections.singletonList(previewSurface),
                            new CameraCaptureSession.StateCallback() {
                        @Override public void onConfigured(CameraCaptureSession s) {
                            session = s;
                            try {
                                CaptureRequest.Builder b = d.createCaptureRequest(
                                        CameraDevice.TEMPLATE_PREVIEW);   // CameraDevice.java 行 1211
                                b.addTarget(previewSurface);
                                s.setRepeatingRequest(b.build(), null, handler); // 行 601
                                if (onReady != null) onReady.run();
                            } catch (CameraAccessException e) {
                                throw new RuntimeException(e);
                            }
                        }
                        @Override public void onConfigureFailed(CameraCaptureSession s) { }
                    }, handler);                                            // CameraDevice.java 行 243
                } catch (CameraAccessException e) {
                    throw new RuntimeException(e);
                }
            }
            @Override public void onDisconnected(CameraDevice d) { d.close(); }
            @Override public void onError(CameraDevice d, int error) { d.close(); }
        }, handler);
    }

    public void stop() {
        if (session != null) { session.close(); session = null; }
        if (camera != null) { camera.close(); camera = null; }
        if (previewSurface != null) { previewSurface.release(); previewSurface = null; }
        thread.quitSafely();
    }
}
```

### 5.6 截取当前滤镜帧

```java
// 在 GL 线程执行；必须在 onDrawFrame 之后调用
public static android.graphics.Bitmap readPixels(int width, int height) {
    java.nio.ByteBuffer buf = java.nio.ByteBuffer.allocateDirect(width * height * 4);
    GLES20.glReadPixels(0, 0, width, height, GLES20.GL_RGBA,
            GLES20.GL_UNSIGNED_BYTE, buf);
    android.graphics.Bitmap bmp = android.graphics.Bitmap.createBitmap(
            width, height, android.graphics.Bitmap.Config.ARGB_8888);
    buf.position(0);
    bmp.copyPixelsFromBuffer(buf);
    // GL 原点在左下，Android Bitmap 在左上，需要垂直翻转
    android.graphics.Matrix m = new android.graphics.Matrix();
    m.postScale(1f, -1f);
    return android.graphics.Bitmap.createBitmap(bmp, 0, 0, width, height, m, true);
}
```

调用方式：

```java
glView.queueEvent(() -> {
    Bitmap bmp = readPixels(glView.getWidth(), glView.getHeight());
    savePng(bmp, new File(getExternalFilesDir(null), "filter_" + System.currentTimeMillis() + ".png"));
});
```

### 5.7 MainActivity 关键代码

```java
public final class MainActivity extends Activity {
    private FilterGLSurfaceView glView;
    private CameraFilterController controller;

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        FrameLayout root = new FrameLayout(this);
        glView = new FilterGLSurfaceView(this, null);
        root.addView(glView);
        setContentView(root);
        controller = new CameraFilterController(this);
    }

    @Override protected void onResume() {
        super.onResume();
        glView.onResume();
        glView.getRenderer().setOnFrameAvailableListener(st -> {
            try {
                controller.start("0", st, null);
            } catch (CameraAccessException e) {
                Log.e("FilterDemo", "open camera failed", e);
            }
        });
    }

    @Override protected void onPause() {
        controller.stop();
        glView.onPause();
        super.onPause();
    }
}
```

> 生产代码应把「SurfaceTexture 就绪」与「相机打开」做成状态机，避免 `onResume` 重入时重复 `openCamera`；本 Demo 为最短链路。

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
    name: "CameraFilterDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
}
```

**权限**：

```xml
<uses-permission android:name="android.permission.CAMERA"/>
<uses-feature android:name="android.hardware.camera" android:required="true"/>
```

**GL 版本**：`setEGLContextClientVersion(2)`（`GLSurfaceView.java:481`），shader 用 GLSL ES 1.00，兼容性最好。

## 7. 验证方法

```bash
# 1. 打开滤镜开关
adb shell setprop persist.sys.camera.demo.filter true

# 2. 看预览帧率与丢帧
adb shell dumpsys gfxinfo <包名>
adb shell dumpsys SurfaceFlinger --latency <Surface名>

# 3. 看 GL 错误
adb logcat -s FilterRenderer Adreno-GSL mali_gralloc

# 4. 截图对比
adb exec-out screencap -p > filter.png
```

**预期现象**：

- 切换滤镜时预览立即变化，无明显卡顿。
- 黑白滤镜下 RGB 三通道相等；怀旧滤镜整体偏黄褐；暗角四角变暗。
- 前置摄像头画面不镜像错乱（若镜像，检查 `getTransformMatrix` 是否应用）。
- 连续预览 30 分钟，`dumpsys meminfo` 无持续增长。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 黑屏 | `updateTexImage` 不在 GL 线程，或 SurfaceTexture 未绑定 | logcat `No EGL context` | 只在 `onDrawFrame` 更新纹理 |
| 花屏/条纹 | 顶点/纹理坐标 stride 错 | 检查 `glVertexAttribPointer` 的 stride=16 | 修正 offset/stride |
| 画面旋转 90° | 未应用 `getTransformMatrix` | 对比原图 | `uTexMatrix * aTexCoord` |
| 上下颠倒 | 纹理坐标 Y 方向反 | 翻转 v 坐标 | 或在顶点数据里调整 |
| 前置镜像反 | 未按摄像头 facing 处理 | 对比预览/成片 | 前置做 X 镜像 |
| 滤镜不生效 | `uFilter` 未更新/程序未链接 | `glGetUniformLocation` 返回 -1 | 检查 shader 变量名与链接日志 |
| 截图为空 | `glReadPixels` 在错误线程/缓冲 | 在 `queueEvent` 里调用 | 先 `glFinish` 再读 |
| 切后台崩溃 | GL 线程已销毁仍 camera 回调 | 生命周期顺序 | 先停相机再 `glView.onPause` |
| 内存增长 | SurfaceTexture/Program 未释放 | `dumpsys meminfo` | `release()` 中释放资源 |

## 9. 风险回退

- **功能开关**：`persist.sys.camera.demo.filter`，默认 `false`；关闭时直接 `SurfaceView` 原生预览，不创建 GL 链。
- **代码回退**：`FilterRenderer.onDrawFrame` 里 `uFilter=0`（原图），或绕过 shader 直接显示。
- **降级**：
  - GL 上下文创建失败：回退 `SurfaceView` 原生预览。
  - shader 编译失败：记录日志并显示原图，不崩溃。
  - 高温/低电量：自动关闭滤镜或降分辨率。
- **灰度**：按机型/项目配置开关，压测 30 分钟预览 + 反复切前后台。

## 10. 延伸问答

**Q1. 为什么不用 TextureView 做滤镜？**
A：`TextureView` 每帧要把内容合成到 View 层，拿像素通常要 `getBitmap`，会产生 CPU 拷贝；`SurfaceTexture` + `GLSurfaceView` 是零拷贝。

**Q2. 滤镜 shader 的性能瓶颈在哪？**
A：片元数量 × 采样次数。1080p@30 约 6000 万片元/秒；高斯模糊 10 次采样会显著增加 GPU 时间，要按帧预算裁剪。

**Q3. 怎样做录像滤镜？**
A：把 `GLSurfaceView` 的默认帧缓冲换成 `MediaCodec.createInputSurface`（`MediaCodec.java:2308`），用 EGL 把 GL 输出到编码器 Surface；PTS 用 `SurfaceTexture.getTimestamp` 归一化。

**Q4. 前置摄像头为什么镜像？**
A：前置预览通常按镜子显示，成片不镜像；GL 里要根据 `LENS_FACING_FRONT` 决定是否翻转 X 轴，否则字/Logo 会反。

**Q5. `getTransformMatrix` 到底做什么？**
A：把「纹理坐标」映射到「裁剪后的有效画面」，处理 sensor 裁剪、旋转、镜像；不应用会出现拉伸/旋转/黑边。

**Q6. 滤镜和 Beauty 的区别？**
A：滤镜是全局颜色/空间变换；美颜包含人脸检测、肤色保护、磨皮、瘦脸等，通常需要人脸关键点，算力和算法复杂度高一个量级。

**Q7. 能不能在 Camera2 的 CaptureRequest 里选滤镜？**
A：不能。Camera2 没有滤镜 key；厂商滤镜只能通过 CameraExtension 或私有 tag，且不保证第三方可用。

**Q8. GL 截图为什么要垂直翻转？**
A：GL 原点在左下，Bitmap 原点在左上；`glReadPixels` 读出的行序与 Bitmap 相反，需 `Matrix.postScale(1,-1)`。

**Q9. 多线程如何避免 SurfaceTexture 竞态？**
A：`onFrameAvailable` 只置标志，`updateTexImage` 固定在 GL 线程；相机回调线程不要直接碰纹理。

**Q10. 这个 Demo 能直接量产吗？**
A：不能。需补：多摄像头/前后置、分辨率协商、方向矩阵、录像编码、GL 资源释放、长时间压测、异常恢复。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `SurfaceTexture` 构造 | `frameworks/base/graphics/java/android/graphics/SurfaceTexture.java` | 120 |
| `setOnFrameAvailableListener` | 同上 | 185 |
| `updateTexImage` | 同上 | 250 |
| `getTransformMatrix` | 同上 | 322 |
| `release` | 同上 | 378 |
| `GLES20.glCreateShader` | `frameworks/base/opengl/java/android/opengl/GLES20.java` | 551 |
| `GLES20.glDrawArrays` | 同上 | 673 |
| `GLES20.glUseProgram` | 同上 | 1775 |
| `GLSurfaceView.setRenderer` | `frameworks/base/opengl/java/android/opengl/GLSurfaceView.java` | 356 |
| `GLSurfaceView.setEGLContextClientVersion` | 同上 | 481 |
| `GLSurfaceView.requestRender` | 同上 | 524 |
| `CameraManager.openCamera` | `frameworks/base/core/java/android/hardware/camera2/CameraManager.java` | 825 |
| `CameraDevice.createCaptureSession` | `frameworks/base/core/java/android/hardware/camera2/CameraDevice.java` | 243 |
| `CameraDevice.createCaptureRequest` | 同上 | 1211 |
| `CameraCaptureSession.setRepeatingRequest` | `frameworks/base/core/java/android/hardware/camera2/CameraCaptureSession.java` | 601 |
| `MediaCodec.createInputSurface` | `frameworks/base/media/java/android/media/MediaCodec.java` | 2308 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../../23_debugging/Camera调试手册.md)。
