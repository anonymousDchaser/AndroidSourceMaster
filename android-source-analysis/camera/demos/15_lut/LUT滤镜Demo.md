# LUT 滤镜完整 Demo（Camera2 + GLES）

> 导航：[总目录](../../../README.md) · [Camera](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

手机相机、车机倒车、DVR 预览常需要「风格化调色」：电影感、暖调、冷调、品牌色。工业界通用做法是 **3D LUT（Look-Up Table）**：把一组 RGB→RGB 的映射预先算好，运行时只在 GPU 上查表 + 插值。

本 Demo 实现：

```text
Camera2 PRIVATE → SurfaceTexture → GLES shader（.cube LUT 三线性插值）→ GLSurfaceView
```

**功能需求**：

1. 加载标准 `.cube` 文件（`LUT_3D_SIZE` 常见 17/32/33）。
2. 预览实时套用 LUT，支持强度 0~1 调节。
3. 兼容 GLES2：把 3D LUT 平铺成 2D 纹理；GLES3 可用 `GL_TEXTURE_3D` 分支。
4. 切换 LUT 不重建相机会话。
5. 功能开关 `persist.sys.camera.demo.lut`，默认关闭；关闭时走原图预览。
6. 连续预览 30 分钟不崩、不泄漏纹理。

**非功能需求**：

- 1080p@30 下单帧 GPU 时间小于 8ms（中端 SoC）。
- LUT 上传只在切换时发生，预览路径不做像素拷贝。
- `.cube` 解析失败时回退原图，不崩溃。

## 2. AOSP 原生实现全景

Camera2 **没有 LUT 滤镜 API**。AOSP 提供的是「相机帧 → GPU 外部纹理」的积木：

1. **相机输出**：`CameraDevice.createCaptureSession`（`CameraDevice.java:243`）接收 `Surface`；`createCaptureRequest`（`:1211`）创建 `TEMPLATE_PREVIEW` 请求；`CameraCaptureSession.setRepeatingRequest`（`CameraCaptureSession.java:601`）持续出帧。
2. **SurfaceTexture**：
   - 构造 `SurfaceTexture(int texName)`：`SurfaceTexture.java:120`
   - `setDefaultBufferSize`：`:241`
   - `setOnFrameAvailableListener`：`:185`
   - `updateTexImage`：`:250`
   - `getTransformMatrix`：`:322`
   - `release`：`:378`
3. **GLES 纹理**：
   - `GLES20.glTexImage2D`：`GLES20.java:1436`
   - `GLES30.glTexImage3D`：`GLES30.java:368`
   - `GLES11Ext.GL_TEXTURE_EXTERNAL_OES`：`GLES11Ext.java:128`
4. **GLSurfaceView**：`setRenderer`（`GLSurfaceView.java:356`）、`setEGLContextClientVersion`（`:481`）。

**调用链**：

```mermaid
sequenceDiagram
    participant CAM as Camera2
    participant ST as SurfaceTexture
    participant GL as GL 渲染线程
    participant LUT as LUT 纹理
    CAM->>ST: PRIVATE buffer
    ST-->>GL: onFrameAvailable
    GL->>ST: updateTexImage 与 getTransformMatrix
    GL->>LUT: 采样两个蓝色切片
    GL->>GL: 三线性插值 mix 原图
    GL->>GL: eglSwapBuffers 上屏
```

**评述**：LUT 不是「一层滤镜参数」，而是一张颜色映射表；GPU 每像素做 2 次纹理采样（两个蓝色切片）加若干次线性插值，成本远低于 CPU 逐像素查表。

## 3. 原生能力边界

| 需求 | 原生是否支持 | 说明 |
|---|---|---|
| Camera2 内置 LUT | ❌ | 无 LUT API；需 App shader 或 OEM CameraExtension |
| `.cube` 解析 | ❌ | 文件格式解析由 App 负责 |
| GLES2 3D 纹理 | ❌ | GLES2 不支持 `GL_TEXTURE_3D`，需 2D 平铺 |
| GLES3 3D 纹理 | ✅ | `GLES30.glTexImage3D`（368） |
| OES 外部纹理 | ✅ | `GL_TEXTURE_EXTERNAL_OES`（128） |
| 强度调节 | ❌ | shader 里 `mix` 原图与 LUT 结果 |
| 录像套 LUT | ⚠️ | 需把 GL 输出接到 `MediaCodec.createInputSurface` |
| 厂商风格滤镜 | ⚠️ | CameraExtension/私有 tag，第三方不可假设 |

**结论**：本 Demo 用 GLES2 2D 平铺为主，兼容性最好；有 GLES3 时走 3D 纹理分支，代码量更小。

## 4. 方案选型

| 方案 | 原理 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. 2D 平铺 LUT（GLES2） | N×N 切片拼成 N²×N 纹理 | 兼容所有 GLES2 设备 | 需要正确计算切片坐标 | **本 Demo 主路径** |
| B. 3D 纹理 LUT（GLES3） | `GL_TEXTURE_3D` + `texture3D` | shader 简洁、硬件三线性 | GLES2 不可用 | GLES3 设备 |
| C. CPU 查表 | 每像素 Java/C++ 查表 | 实现简单 | 1080p 每帧百万级查表，必掉帧 | 离线导出 |
| D. MediaCodec 后处理 | 解码→LUT→编码 | 可做录像后处理 | 延迟高、画质损失 | 离线导出 |
| E. CameraExtension | OEM 内置 | 质量/功耗好 | 依赖厂商 | 量产旗舰 |

**选型结论**：预览/录像实时 LUT 选 A 或 B；本 Demo 先做 A，再给 B 的分支代码。

## 5. 完整实现

### 5.1 工程结构

`CubeLut.java`（解析与平铺）、`LutRenderer.java`（GL 与 shader）、`LutGLSurfaceView.java`（GLSurfaceView 封装）、`CameraLutController.java`（Camera2）、`MainActivity.java`；`.cube` 放 `assets/luts/`。

### 5.2 `.cube` 解析

`.cube` 是 Adobe/Resolve 通用的 3D LUT 文本格式：

```text
TITLE "Rec709"
LUT_3D_SIZE 33
DOMAIN_MIN 0.0 0.0 0.0
DOMAIN_MAX 1.0 1.0 1.0
0.000000 0.000000 0.000000
1.000000 0.000000 0.000000
...
```

数据顺序：**R 变化最快，其次 G，最后 B**。解析后要按「蓝色切片」平铺成 2D 纹理。

```java
// CubeLut.java
package com.example.cameralut;

import android.content.res.AssetManager;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.FloatBuffer;

public final class CubeLut {
    public final int size;          // LUT_3D_SIZE，常见 17/32/33
    public final float[] domainMin; // 3
    public final float[] domainMax; // 3
    public final float[] data;      // size^3 * 3，原始顺序 R 最快

    private CubeLut(int size, float[] min, float[] max, float[] data) {
        this.size = size;
        this.domainMin = min;
        this.domainMax = max;
        this.data = data;
    }

    /** 从 assets 读取 .cube；失败抛 IOException，由调用方回退原图。 */
    public static CubeLut load(AssetManager assets, String path) throws Exception {
        int size = 0;
        float[] min = {0f, 0f, 0f};
        float[] max = {1f, 1f, 1f};
        FloatBuffer values = FloatBuffer.allocate(64 * 64 * 64 * 3);
        try (BufferedReader reader = new BufferedReader(
                new InputStreamReader(assets.open(path)))) {
            String line;
            while ((line = reader.readLine()) != null) {
                line = line.trim();
                if (line.isEmpty() || line.startsWith("#")) continue;
                if (line.startsWith("TITLE")) continue;
                if (line.startsWith("LUT_3D_SIZE")) {
                    size = Integer.parseInt(line.split("\\s+")[1]);
                    continue;
                }
                if (line.startsWith("DOMAIN_MIN")) {
                    String[] p = line.split("\\s+");
                    min = new float[]{Float.parseFloat(p[1]), Float.parseFloat(p[2]), Float.parseFloat(p[3])};
                    continue;
                }
                if (line.startsWith("DOMAIN_MAX")) {
                    String[] p = line.split("\\s+");
                    max = new float[]{Float.parseFloat(p[1]), Float.parseFloat(p[2]), Float.parseFloat(p[3])};
                    continue;
                }
                if (line.startsWith("LUT_1D_SIZE")) {
                    throw new IllegalArgumentException("仅支持 3D LUT");
                }
                String[] p = line.split("\\s+");
                if (p.length >= 3) {
                    values.put(Float.parseFloat(p[0]));
                    values.put(Float.parseFloat(p[1]));
                    values.put(Float.parseFloat(p[2]));
                }
            }
        }
        if (size <= 0) throw new IllegalArgumentException("缺少 LUT_3D_SIZE");
        int expected = size * size * size * 3;
        if (values.position() < expected) {
            throw new IllegalArgumentException("LUT 数据不足: " + values.position() + "/" + expected);
        }
        float[] data = new float[expected];
        values.position(0);
        values.get(data, 0, expected);
        return new CubeLut(size, min, max, data);
    }

    /** 平铺成 2D 纹理：宽 = size*size，高 = size，RGBA8。 */
    public ByteBuffer tileRgba8() {
        int width = size * size;
        int height = size;
        ByteBuffer buf = ByteBuffer.allocateDirect(width * height * 4)
                .order(ByteOrder.nativeOrder());
        byte[] row = new byte[width * 4];
        // data 顺序：b 外层，g 中层，r 内层
        for (int b = 0; b < size; b++) {
            // 每个蓝色切片压成一行：x = g*N + r，宽 N*N
            for (int g = 0; g < size; g++) {
                for (int r = 0; r < size; r++) {
                    int src = ((b * size + g) * size + r) * 3;
                    int dst = (g * size + r) * 4;
                    row[dst]     = (byte) clamp255(data[src] * 255f);
                    row[dst + 1] = (byte) clamp255(data[src + 1] * 255f);
                    row[dst + 2] = (byte) clamp255(data[src + 2] * 255f);
                    row[dst + 3] = (byte) 255;
                }
            }
            buf.put(row);   // 每个蓝色切片写一行，高度 = N
        }
        buf.position(0);
        return buf;
    }

    private static int clamp255(float v) {
        return Math.max(0, Math.min(255, Math.round(v)));
    }
}
```

> 上面 `tileRgba8` 把「每个蓝色切片压成一行」：纹理宽 `N*N`、高 `N`，第 b 个切片占一行，行内 `x = g*N + r`。所以 shader 的 v 坐标是 `(b+0.5)/N`，u 坐标是 `(g*N+r+0.5)/(N*N)`。

### 5.3 LUT shader（GLES2 2D 平铺）

```glsl
// lut_fragment.glsl（GLES2，OES 外部纹理）
#extension GL_OES_EGL_image_external : require
precision mediump float;

uniform samplerExternalOES uTexture;
uniform sampler2D uLut;
uniform mat4 uTexMatrix;
uniform float uLutSize;
uniform float uStrength;
varying vec2 vTexCoord;

vec3 texel(float g, float r, float b) {
    float x = (g * uLutSize + r + 0.5) / (uLutSize * uLutSize);
    float y = (b + 0.5) / uLutSize;
    return texture2D(uLut, vec2(x, y)).rgb;
}

vec3 sampleSlice(vec3 rgb, float b) {
    float r = clamp(rgb.r, 0.0, 1.0) * (uLutSize - 1.0);
    float g = clamp(rgb.g, 0.0, 1.0) * (uLutSize - 1.0);
    float r0 = floor(r), r1 = min(r0 + 1.0, uLutSize - 1.0);
    float g0 = floor(g), g1 = min(g0 + 1.0, uLutSize - 1.0);
    float fr = r - r0, fg = g - g0;
    vec3 c00 = texel(g0, r0, b);
    vec3 c10 = texel(g0, r1, b);
    vec3 c01 = texel(g1, r0, b);
    vec3 c11 = texel(g1, r1, b);
    return mix(mix(c00, c10, fr), mix(c01, c11, fr), fg);
}

void main() {
    vec4 src = texture2D(uTexture, (uTexMatrix * vec4(vTexCoord, 0.0, 1.0)).xy);
    float blue = clamp(src.b, 0.0, 1.0) * (uLutSize - 1.0);
    float b0 = floor(blue);
    float b1 = min(b0 + 1.0, uLutSize - 1.0);
    float f = blue - b0;
    vec3 c0 = sampleSlice(src.rgb, b0);
    vec3 c1 = sampleSlice(src.rgb, b1);
    vec3 lut = mix(c0, c1, f);
    gl_FragColor = vec4(mix(src.rgb, lut, uStrength), src.a);
}
```

**说明**：`uLutSize` 是 LUT 的 N。2D 平铺时纹理设为 `GL_NEAREST`，由 shader 手动对 r/g 做双线性，避免相邻 tile 的边界被硬件线性过滤混色；外层再对 b 做线性，合起来就是三线性插值。`uStrength=0` 时输出原图。

### 5.4 GLES3 3D 纹理分支

GLES3 可直接上传 `GL_TEXTURE_3D`，shader 用 `texture(uLut3d, rgb)` 一行完成三线性：

```java
// 仅在 GLES3 上下文调用
GLES30.glBindTexture(GLES30.GL_TEXTURE_3D, texture3d);
GLES30.glTexImage3D(GLES30.GL_TEXTURE_3D, 0, GLES30.GL_RGB8,
        size, size, size, 0, GLES30.GL_RGB, GLES30.GL_UNSIGNED_BYTE, data); // GLES30.java:368
GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_MIN_FILTER, GLES30.GL_LINEAR);
GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_MAG_FILTER, GLES30.GL_LINEAR);
GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_WRAP_S, GLES30.GL_CLAMP_TO_EDGE);
GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_WRAP_T, GLES30.GL_CLAMP_TO_EDGE);
GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_WRAP_R, GLES30.GL_CLAMP_TO_EDGE);
```

GLES3 设备可直接用 `GL_TEXTURE_3D` 上传（见 5.4 的 `glTexImage3D`），片元只需 `vec3 lut = texture(uLut3d, clamp(src.rgb, 0.0, 1.0)).rgb;` 再与原图 mix。

### 5.5 渲染器

```java
// LutRenderer.java
package com.example.cameralut;

import android.content.Context;
import android.graphics.SurfaceTexture;
import android.opengl.*;
import java.io.*;
import java.nio.*;
import javax.microedition.khronos.egl.EGLConfig;
import javax.microedition.khronos.opengles.GL10;

public final class LutRenderer implements GLSurfaceView.Renderer,
        SurfaceTexture.OnFrameAvailableListener {
    private final Context context;
    private static final float[] QUAD = {
            -1f, -1f, 0f, 0f,
             1f, -1f, 1f, 0f,
            -1f,  1f, 0f, 1f,
             1f,  1f, 1f, 1f,
    };

    private final int[] cameraTex = new int[1];
    private final int[] lutTex = new int[1];
    private SurfaceTexture surfaceTexture;
    private int program;
    private int aPosition, aTexCoord, uTexMatrix, uTexture, uLut, uLutSize, uStrength;
    private final float[] texMatrix = new float[16];
    private FloatBuffer quad;
    private volatile boolean frameAvailable;
    private volatile float strength = 1f;
    private CubeLut lut;

    public LutRenderer(Context context) { this.context = context; }

    public SurfaceTexture getSurfaceTexture() { return surfaceTexture; }

    public void setStrength(float value) { strength = Math.max(0f, Math.min(1f, value)); }

    public void setLut(CubeLut newLut) { lut = newLut; }

    @Override
    public void onSurfaceCreated(GL10 unused, EGLConfig config) {
        GLES20.glClearColor(0f, 0f, 0f, 1f);
        program = buildProgram();
        aPosition = GLES20.glGetAttribLocation(program, "aPosition");
        aTexCoord = GLES20.glGetAttribLocation(program, "aTexCoord");
        uTexMatrix = GLES20.glGetUniformLocation(program, "uTexMatrix");
        uTexture = GLES20.glGetUniformLocation(program, "uTexture");
        uLut = GLES20.glGetUniformLocation(program, "uLut");
        uLutSize = GLES20.glGetUniformLocation(program, "uLutSize");
        uStrength = GLES20.glGetUniformLocation(program, "uStrength");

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
        surfaceTexture.setDefaultBufferSize(1920, 1080);   // 行 241
        surfaceTexture.setOnFrameAvailableListener(this);  // 行 185

        if (lut != null) uploadLut(lut);
    }

    private void uploadLut(CubeLut lut) {
        if (lutTex[0] == 0) GLES20.glGenTextures(1, lutTex, 0);
        ByteBuffer pixels = lut.tileRgba8();
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, lutTex[0]);
        GLES20.glTexImage2D(GLES20.GL_TEXTURE_2D, 0, GLES20.GL_RGBA,
                lut.size * lut.size, lut.size, 0,
                GLES20.GL_RGBA, GLES20.GL_UNSIGNED_BYTE, pixels); // 行 1436
        // 手动插值：NEAREST 避免 2D 平铺跨 tile 混色
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_NEAREST);
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_NEAREST);
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE);
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE);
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
        GLES20.glActiveTexture(GLES20.GL_TEXTURE1);
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, lutTex[0]);
        GLES20.glUniform1i(uLut, 1);
        GLES20.glUniformMatrix4fv(uTexMatrix, 1, false, texMatrix, 0);
        if (lut != null) GLES20.glUniform1f(uLutSize, lut.size); // GLES20.java:1514
        GLES20.glUniform1f(uStrength, strength);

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
    @Override public void onSurfaceChanged(GL10 unused, int w, int h) { GLES20.glViewport(0, 0, w, h); }

    private int buildProgram() {
        int vs = compile(GLES20.GL_VERTEX_SHADER, VERTEX);
        int fs = compile(GLES20.GL_FRAGMENT_SHADER, loadAsset("lut_frag.glsl"));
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

    private static final String VERTEX =
            "attribute vec4 aPosition;\n" +
            "attribute vec4 aTexCoord;\n" +
            "varying vec2 vTexCoord;\n" +
            "void main(){ gl_Position=aPosition; vTexCoord=aTexCoord.xy; }\n";

    /** shader 原文见 5.3，放 assets/lut_frag.glsl；运行时读取，避免超长字符串。 */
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

### 5.6 Camera2 控制器与 Activity

```java
// CameraLutController.java（核心片段）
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

```java
// MainActivity 片段
@Override protected void onResume() {
    super.onResume();
    glView.onResume();
    glView.getRenderer().setLut(loadLutOrDefault());
    glView.getRenderer().setOnFrameAvailableListener(st -> {
        try { controller.start("0", st); } catch (Exception e) { Log.e(TAG, "start", e); }
    });
}
```

> `setOnFrameAvailableListener` 在 `SurfaceTexture` 已创建时会立即回调；生产代码要把「纹理就绪」与「相机打开」做成状态机，避免重复 `openCamera`。

### 5.7 功能开关

```java
static boolean lutEnabled() {
    try {
        Class<?> sp = Class.forName("android.os.SystemProperties");
        return (Boolean) sp.getMethod("getBoolean", String.class, boolean.class)
                .invoke(null, "persist.sys.camera.demo.lut", false);
    } catch (Throwable t) { return false; }
}
```

关闭时 `LutRenderer` 仍然走 GL 预览，但 `uStrength=0`；或直接不创建 LUT 纹理，输出原图。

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
    name: "CameraLutDemo",
    srcs: ["src/**/*.java"],
    platform_apis: true,
    certificate: "platform",
}
```

**资源**：`.cube` 放 `app/src/main/assets/luts/`，用 `AssetManager` 读取；大 LUT（33³）约 100KB 文本，建议压缩或预转二进制。

**属性声明**：

```text
persist.sys.camera.demo.lut u:object_r:system_prop:s0 exact bool
```

## 7. 验证方法

```bash
# 1. 打开开关
adb root
adb shell setprop persist.sys.camera.demo.lut true

# 2. 切 LUT 并截图对比
adb exec-out screencap -p > lut_on.png

# 3. 抓 GL 错误
adb logcat -s LutRenderer Adreno-GSL mali_gralloc

# 4. 看帧率/丢帧
adb shell dumpsys gfxinfo <包名>
adb shell dumpsys SurfaceFlinger --latency <Surface名>
```

**预期现象**：

- 切换 LUT 后颜色立即变化；强度 0 时与原图一致。
- 灰阶/肤色不出现明显色带（三线性插值正常）。
- 1080p@30 预览无明显掉帧；`dumpsys meminfo` 无持续增长。
- 关闭开关后画面与原图一致。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 画面全黑 | LUT 纹理未绑定/尺寸为 0 | `glGetError`、日志 | 确认 `LUT_3D_SIZE` 与数据量 |
| 颜色偏色/错位 | 平铺布局或 r/g/b 顺序错 | 用纯色测试图逐个通道验证 | 按「R 最快、B 最慢」重排 |
| 有色带 | 纹理过滤不是 LINEAR | 检查 `GL_TEXTURE_MIN/MAG_FILTER` | 设为 `GL_LINEAR` |
| 切 LUT 卡顿 | 每帧重新上传 | 检查上传调用位置 | 只在切换时上传 |
| 画面倒置 | 未应用 `getTransformMatrix` | 对比原图 | shader 里乘 `uTexMatrix` |
| 前置镜像反 | 未处理 facing | 对比预览/成片 | 前置翻转 X |
| shader 编译失败 | GLES2 不支持 3D 纹理 | 看编译日志 | 走 2D 平铺分支 |
| 内存增长 | 纹理/Program 未释放 | `dumpsys meminfo` | 切 LUT 时删除旧纹理 |
| 录像无 LUT | 输出没接编码器 | 检查 Surface 链 | 接 `MediaCodec.createInputSurface` |

## 9. 风险回退

- **功能开关**：`persist.sys.camera.demo.lut`，默认 `false`；关闭时 `uStrength=0` 或绕过 LUT。
- **代码回退**：`LutRenderer` 不加载 LUT 纹理，直接输出原图。
- **降级**：
  - `.cube` 解析失败：日志 + 原图。
  - GLES2 设备：走 2D 平铺；GLES3 才走 3D 纹理。
  - 高温/低电量：自动降低预览分辨率或关闭 LUT。
- **灰度**：按机型/项目开关，压测 30 分钟预览 + 反复切前后台 + 切 LUT。

## 10. 延伸问答

**Q1. 为什么 LUT 要用三线性插值？**
A：3D LUT 是离散采样；R/G/B 三个方向都要插值，否则会出现色带。2D 平铺时，r/g 由纹理双线性完成，b 由 shader 手动 lerp，合起来是三线性。

**Q2. `.cube` 的数据顺序是什么？**
A：R 变化最快，G 次之，B 最慢；解析后按 B 切片平铺。

**Q3. GLES2 为什么不能直接用 3D 纹理？**
A：GLES2 没有 `GL_TEXTURE_3D`；只有 GLES3 才有 `glTexImage3D`（`GLES30.java:368`）。

**Q4. LUT 强度怎么实现？**
A：`mix(original, lutColor, strength)`，strength=0 原图，1 全量。

**Q5. LUT 会不会很耗 GPU？**
A：每像素 2 次纹理采样 + 若干插值，通常远低于高斯模糊；但 4K/60fps 仍要按帧预算实测。

**Q6. 录像怎么套 LUT？**
A：GL 输出接 `MediaCodec.createInputSurface`（`MediaCodec.java:2308`），不要编码后再处理。

**Q7. 前置摄像头 LUT 会反吗？**
A：LUT 只改颜色不改几何；如果画面镜像反了，是纹理矩阵/坐标问题，不是 LUT。

**Q8. LUT 文件很大怎么办？**
A：33³ 的 `.cube` 约 100KB 文本；可预转二进制、压缩、或降到 17³。上传只在切换时发生。

**Q9. 多个 LUT 怎么管理？**
A：每个 LUT 一张纹理；切换时删除旧纹理再上传新纹理，避免显存泄漏。

**Q10. 这个 Demo 能直接量产吗？**
A：不能。需补：多摄像头、前后置镜像、录像编码、LUT 版权/签名、异常恢复、长时间压测。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `SurfaceTexture` 构造 | `frameworks/base/graphics/java/android/graphics/SurfaceTexture.java` | 120 |
| `setDefaultBufferSize` | 同上 | 241 |
| `setOnFrameAvailableListener` | 同上 | 185 |
| `updateTexImage` | 同上 | 250 |
| `getTransformMatrix` | 同上 | 322 |
| `GLES20.glTexImage2D` | `frameworks/base/opengl/java/android/opengl/GLES20.java` | 1436 |
| `GLES20.glUniform1f` | 同上 | 1514 |
| `GLES20.glCreateShader` | 同上 | 551 |
| `GLES20.glDrawArrays` | 同上 | 673 |
| `GLES20.glUseProgram` | 同上 | 1775 |
| `GLES30.glTexImage3D` | `frameworks/base/opengl/java/android/opengl/GLES30.java` | 368 |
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
