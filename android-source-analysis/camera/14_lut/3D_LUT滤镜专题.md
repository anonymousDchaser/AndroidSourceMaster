# 3D LUT 滤镜专题（功能 14）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`frameworks/base/opengl/java/android/opengl/GLES20.java`、`GLES30.java`、`GLES11Ext.java`、`frameworks/base/graphics/java/android/graphics/SurfaceTexture.java`、`frameworks/base/core/java/android/hardware/camera2/CameraExtensionCharacteristics.java`。
> 一句话摘要：3D LUT 是把「颜色映射」预先烘焙成一张三维查找表，运行时用一次纹理采样替代一堆手写调色分支；Android 侧没有系统 LUT API，App 要么用 GLES3 的 `sampler3D`，要么把 3D 表平铺成 2D 纹理在 shader 里手动三线性插值。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

**LUT（Look-Up Table，查找表）** 是一张「输入颜色 → 输出颜色」的映射表：

- **1D LUT**：每个通道独立映射，只能做曲线（对比度、Gamma），不能表达跨通道耦合（比如把蓝色阴影压向青色）。
- **3D LUT**：把 RGB 三个通道作为三维坐标，每个格点存一个输出 RGB。常见尺寸 17³、32³、33³、64³；32³ 已经能表达绝大多数电影/胶片风格。
- **.cube**：Adobe 系的文本格式，包含 `LUT_3D_SIZE`、`DOMAIN_MIN`、`DOMAIN_MAX` 和 N³ 行 `r g b` 数据；相机 App、调色软件、GPU shader 都支持。

在相机管线里，LUT 通常放在「相机帧 → 颜色校正 → LUT → 显示/编码」的最后一段：

```mermaid
graph LR
    CAM["Camera2 PRIVATE 帧"]
    ST["SurfaceTexture OES 纹理"]
    PRE["基础校正 曝光与白平衡"]
    LUT["3D LUT 采样"]
    MIX["强度混合"]
    OUT["显示或编码"]
    CAM --> ST --> PRE --> LUT --> MIX --> OUT
```

### 1.2 为什么（Why）——为什么用 LUT 而不是手写 shader

1. **风格与算法解耦**：调色师在 DaVinci/Photoshop 里调好一张 .cube，App 只负责采样；换风格不用改 shader。
2. **跨设备一致**：同一张 LUT 在手机、车机、平板上的颜色映射一致（前提是输入颜色空间一致）。
3. **GPU 成本固定**：一次 3D 采样（或 8 次 2D 采样）替代几十个分支/矩阵运算，片元 shader 更短。
4. **可热更新**：LUT 是资源文件，可以按车型/地区/节日下发，不必发版。
5. **可回退**：LUT 强度是 uniform，调到 0 就回到原图；出问题不用回滚代码。
6. **与美颜/水印正交**：LUT 只改颜色，不碰几何；可以叠在美颜之后、水印之前。

### 1.3 怎么做（How）

一句话：**解析 .cube → 归一化到 0..1 → 上传成 3D 纹理（ES3）或 2D 平铺纹理（ES2 fallback）→ shader 采样 → 用 `uStrength` 与原图混合**。

两条纹理路线：

| 路线 | 前提 | 优点 | 缺点 |
|---|---|---|---|
| GLES3 `GL_TEXTURE_3D` + `sampler3D` | 设备支持 OpenGL ES 3.0 | 硬件三线性插值、shader 最短、采样一次 | 需要 ES3 上下文；老设备/低端车机可能不支持 |
| GLES2 2D 平铺 + 手动插值 | 任意 ES2 | 兼容性最好 | shader 要手动采 8 个点、算两次切片混合 |

### 1.4 两条路线总图

```mermaid
graph TD
    CUBE[".cube 文件"]
    PARSE["解析 归一化"]
    ES3["ES3 3D 纹理 GL_TEXTURE_3D"]
    ES2["ES2 2D 平铺纹理"]
    S3["sampler3D 一次采样"]
    S2["2D 采样 两次切片 手动插值"]
    MIX["uStrength 混合"]
    CUBE --> PARSE
    PARSE -->|支持 ES3| ES3 --> S3 --> MIX
    PARSE -->|仅 ES2| ES2 --> S2 --> MIX
```

**评述**：两条路线解析的是同一份数据，区别只在「纹理布局 + shader 采样方式」；业务层应把 `LutTexture` 抽象成接口，运行时按 `GLES30` 能力选择实现。

### 1.5 本基线差异与边界

| 项 | 社区 AOSP | 本基线 / 现实 |
|---|---|---|
| 系统 LUT API | 没有 | 没有；LUT 属于 App/GL 后处理 |
| CameraExtension 是否提供 LUT | 公开扩展只有 BOKEH/HDR/NIGHT/FACE_RETOUCH | LUT 不在公开扩展里；厂商私有滤镜不可移植 |
| 3D 纹理支持 | 取决于 GPU/驱动 | 必须运行时查 `GL_MAX_3D_TEXTURE_SIZE`，不能假设 |
| 颜色空间 | 无统一约定 | 相机输出可能是 sRGB/linear/HLG；LUT 必须与输入空间匹配 |

> 结论：LUT 是「App 侧颜色后处理」，不是 Camera2 能力；不要把 LUT 和 CameraExtension 的厂商滤镜混为一谈。

---

## 2. 核心代码剖析

### 2.1 知识点一：.cube 文件格式与解析

.cube 的关键字段：

```text
TITLE "Film Look"
LUT_3D_SIZE 32
DOMAIN_MIN 0.0 0.0 0.0
DOMAIN_MAX 1.0 1.0 1.0
0.000000 0.000000 0.000000
0.032258 0.000000 0.000000
...
```

**数据顺序**：红色索引变化最快，其次绿色，最后蓝色。也就是第 `i` 行对应 `r = i % N`、`g = (i / N) % N`、`b = i / (N*N)`。解析时不要按「蓝最快」写反。

```java
// CubeLut.java
package com.example.lut;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;

public final class CubeLut {
    public final int size;
    public final float[] domainMin = {0f, 0f, 0f};
    public final float[] domainMax = {1f, 1f, 1f};
    public final float[] data;          // 长度 size^3 * 3，RGB 顺序
    public final String title;

    private CubeLut(int size, String title) {
        this.size = size;
        this.title = title;
        this.data = new float[size * size * size * 3];
    }

    public static CubeLut parse(InputStream in) throws IOException {
        int size = -1;
        String title = "";
        float[] min = {0f, 0f, 0f};
        float[] max = {1f, 1f, 1f};
        java.util.ArrayList<float[]> rows = new java.util.ArrayList<>();
        try (BufferedReader br = new BufferedReader(
                new InputStreamReader(in, StandardCharsets.UTF_8))) {
            String line;
            while ((line = br.readLine()) != null) {
                line = line.trim();
                if (line.isEmpty() || line.startsWith("#")) continue;
                if (line.startsWith("TITLE")) {
                    title = line.substring(5).trim().replace("\"", "");
                } else if (line.startsWith("LUT_3D_SIZE")) {
                    size = Integer.parseInt(line.split("\\s+")[1]);
                } else if (line.startsWith("DOMAIN_MIN")) {
                    min = parse3(line);
                } else if (line.startsWith("DOMAIN_MAX")) {
                    max = parse3(line);
                } else if (Character.isDigit(line.charAt(0)) || line.charAt(0) == '-') {
                    rows.add(parse3(line));
                }
            }
        }
        if (size <= 0 || rows.size() != size * size * size) {
            throw new IOException("bad cube: size=" + size + " rows=" + rows.size());
        }
        CubeLut lut = new CubeLut(size, title);
        System.arraycopy(min, 0, lut.domainMin, 0, 3);
        System.arraycopy(max, 0, lut.domainMax, 0, 3);
        for (int i = 0; i < rows.size(); i++) {
            float[] v = rows.get(i);
            lut.data[i * 3] = v[0];
            lut.data[i * 3 + 1] = v[1];
            lut.data[i * 3 + 2] = v[2];
        }
        return lut;
    }

    private static float[] parse3(String line) {
        String[] p = line.split("\\s+");
        return new float[]{Float.parseFloat(p[0]),
                Float.parseFloat(p[1]), Float.parseFloat(p[2])};
    }
}
```

**注意**：

- 有些 .cube 用 `LUT_1D_SIZE`，那是 1D LUT，不能直接当 3D 用；解析时要拒绝或单独实现。
- `DOMAIN_MIN/MAX` 不是 0/1 时，shader 里要先归一化，否则颜色会整体偏。
- 数据可能带科学计数法，`Float.parseFloat` 能处理。

### 2.2 知识点二：ES3 的 3D 纹理上传

```java
// LutTexture3D.java
package com.example.lut;

import android.opengl.GLES30;
import java.nio.ByteBuffer;

public final class LutTexture3D {
    private int textureId;

    public int upload(CubeLut lut) {
        int n = lut.size;
        ByteBuffer buf = ByteBuffer.allocateDirect(n * n * n * 3);
        for (int i = 0; i < lut.data.length; i++) {
            int v = Math.round(clamp01(lut.data[i]) * 255f);
            buf.put((byte) v);
        }
        buf.position(0);

        int[] ids = new int[1];
        GLES30.glGenTextures(1, ids, 0);
        textureId = ids[0];
        GLES30.glBindTexture(GLES30.GL_TEXTURE_3D, textureId);       // GLES30.java 行 42 常量
        GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_MIN_FILTER, GLES30.GL_LINEAR);
        GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_MAG_FILTER, GLES30.GL_LINEAR);
        GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_WRAP_S, GLES30.GL_CLAMP_TO_EDGE);
        GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_WRAP_T, GLES30.GL_CLAMP_TO_EDGE);
        GLES30.glTexParameteri(GLES30.GL_TEXTURE_3D, GLES30.GL_TEXTURE_WRAP_R, GLES30.GL_CLAMP_TO_EDGE);

        GLES30.glTexImage3D(GLES30.GL_TEXTURE_3D, 0, GLES30.GL_RGB8,   // glTexImage3D 行 368
                n, n, n, 0, GLES30.GL_RGB, GLES30.GL_UNSIGNED_BYTE, buf);
        GLES30.glBindTexture(GLES30.GL_TEXTURE_3D, 0);
        return textureId;
    }

    private static float clamp01(float v) {
        return v < 0f ? 0f : (v > 1f ? 1f : v);
    }

    public int id() { return textureId; }
}
```

**关键点**：

- `glTexImage3D`（`GLES30.java:368`）的 `width/height/depth` 对应 `r/g/b` 轴；数据必须按 `x` 最快、`y` 次之、`z` 最慢排列，正好与 .cube 的 r-fastest 一致。
- 内部格式用 `GL_RGB8`（`GLES30.java:36`）即可；需要更高精度时可用 `GL_RGB16F`/`GL_RGB32F`（`GLES30.java:109`），但要查扩展与线性过滤支持。
- 上传前一定要 `glGetIntegerv(GL_MAX_3D_TEXTURE_SIZE)`，低于 LUT 尺寸就回退 2D 平铺。
- 纹理只上传一次，切滤镜时换纹理绑定，不要每帧 `glTexImage3D`。

### 2.3 知识点三：ES2 的 2D 平铺与手动插值

ES2 没有 3D 纹理，把 N³ 的 LUT 平铺成 `N*N × N` 的 2D 纹理：

- 横向：N 个切片并排，第 b 个切片占 `x ∈ [b*N, (b+1)*N)`；
- 纵向：每个切片内 g 为行、r 为列。

```java
// LutTexture2D.java（ES2 fallback）
public int upload(CubeLut lut) {
    int n = lut.size;
    int width = n * n;
    int height = n;
    ByteBuffer buf = ByteBuffer.allocateDirect(width * height * 3);
    for (int b = 0; b < n; b++) {
        for (int g = 0; g < n; g++) {
            for (int r = 0; r < n; r++) {
                int src = ((b * n + g) * n + r) * 3;   // .cube r-fastest
                for (int c = 0; c < 3; c++) {
                    buf.put((byte) Math.round(clamp01(lut.data[src + c]) * 255f));
                }
            }
        }
    }
    buf.position(0);
    int[] ids = new int[1];
    GLES20.glGenTextures(1, ids, 0);
    textureId = ids[0];
    GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, textureId);
    GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR);
    GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR);
    GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE);
    GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE);
    GLES20.glTexImage2D(GLES20.GL_TEXTURE_2D, 0, GLES20.GL_RGB,   // glTexImage2D 行 1436
            width, height, 0, GLES20.GL_RGB, GLES20.GL_UNSIGNED_BYTE, buf);
    return textureId;
}
```

**ES2 shader**（手动三线性插值：先在同一 b 切片内双线性，再在两个相邻切片间线性混合）：

```glsl
precision mediump float;
uniform sampler2D uTexture;
uniform sampler2D uLut;
uniform float uLutSize;      // N
uniform float uStrength;
varying vec2 vTexCoord;

vec3 sampleSlice(float b, vec2 rg) {
    // rg: 0..1 的 r/g 归一化坐标
    vec2 uv = vec2((b * uLutSize + rg.x * (uLutSize - 1.0) + 0.5) /
                   (uLutSize * uLutSize),
                   (rg.y * (uLutSize - 1.0) + 0.5) / uLutSize);
    return texture2D(uLut, uv).rgb;
}

void main() {
    vec3 src = texture2D(uTexture, vTexCoord).rgb;
    float slice = clamp(src.b, 0.0, 1.0) * (uLutSize - 1.0);
    float b0 = floor(slice);
    float b1 = min(b0 + 1.0, uLutSize - 1.0);
    float f = slice - b0;
    vec3 c0 = sampleSlice(b0, src.rg);
    vec3 c1 = sampleSlice(b1, src.rg);
    vec3 graded = mix(c0, c1, f);
    gl_FragColor = vec4(mix(src, graded, uStrength), 1.0);
}
```

**注意**：`sampleSlice` 里已经做了 r/g 的双线性（依赖纹理 `GL_LINEAR`），所以整条是「两次双线性 + 一次切片线性」= 三线性。若把 `GL_LINEAR` 换成 `GL_NEAREST`，就必须手动采 8 个格点。

### 2.4 知识点四：ES3 shader 与强度混合

```glsl
#version 300 es
precision mediump float;
uniform sampler2D uTexture;
uniform sampler3D uLut;
uniform float uStrength;
uniform vec3 uDomainMin;
uniform vec3 uDomainMax;
in vec2 vTexCoord;
out vec4 fragColor;

void main() {
    vec3 src = texture(uTexture, vTexCoord).rgb;
    vec3 coord = clamp(src, 0.0, 1.0);      // 若 DOMAIN_MIN/MAX 非 0/1，先归一化
    vec3 graded = texture(uLut, coord).rgb;
    fragColor = vec4(mix(src, graded, uStrength), 1.0);
}
```

**强度混合**：`uStrength=0` 原图，`1` 全量 LUT；中间值用于「轻度风格」。不要用 `graded * strength`，那会把暗部整体压黑；必须与原图 `mix`。

**域归一化**（当 `DOMAIN_MIN/MAX` 不是 0/1）：

```glsl
vec3 coord = (src - uDomainMin) / (uDomainMax - uDomainMin);
```

把 `uDomainMin/uDomainMax` 作为 `uniform vec3` 传入，避免在 shader 里写死。

### 2.5 知识点五：颜色空间与精度

| 问题 | 现象 | 处理 |
|---|---|---|
| sRGB vs linear | LUT 在 sRGB 空间生成，却在 linear 空间采样，颜色整体发灰/发暗 | 明确 LUT 的输入空间；必要时在 shader 里做 sRGB↔linear 转换 |
| DOMAIN_MIN/MAX 非 0/1 | 暗部/亮部被截断，肤色偏 | 先归一化再采样 |
| 8-bit 精度 | 大面积渐变出现色带 | 用 `GL_RGB16F`/`GL_RGB32F`，或加抖动 |
| LUT 尺寸过小 | 高饱和区域出现块状 | 32³ 起步；64³ 更平滑但内存 ×8 |
| 纹理 wrap 模式 | 边缘颜色被邻切片污染 | `GL_CLAMP_TO_EDGE`，不要 `REPEAT` |

**内存与采样成本**（按 RGB8 估算）：

| 尺寸 | 数据量 | 手动三线性采样次数/像素 |
|---|---|---|
| 17³ | 14.7 KB | 8 |
| 32³ | 96 KB | 8 |
| 33³ | 105 KB | 8 |
| 64³ | 768 KB | 8 |

ES3 的 `sampler3D` 由硬件做三线性，shader 只写一次 `texture`；ES2 的 8 次采样在 1080p@30 下是 2.07M × 8 × 30 ≈ 5 亿次/秒，必须确保纹理在 GPU 缓存里，且不要在片元里做动态循环。

### 2.6 知识点六：LUT 与 Camera2/GL 链路的接法

```mermaid
sequenceDiagram
    participant CAM as Camera2
    participant ST as SurfaceTexture
    participant GL as GL 渲染线程
    participant LUT as LUT 纹理
    CAM->>ST: PRIVATE 帧
    ST-->>GL: onFrameAvailable
    GL->>ST: updateTexImage 与 getTransformMatrix
    GL->>LUT: 绑定 3D 或 2D LUT
    GL->>GL: 采样 强度混合
    GL-->>CAM: eglSwapBuffers 或编码 Surface
```

**接法要点**：

- LUT 纹理与相机 OES 纹理是两个纹理单元：`GL_TEXTURE0` 给相机，`GL_TEXTURE1` 给 LUT；`glUniform1i`（`GLES20.java:1538`）分别设为 0/1。
- `uStrength` 用 `glUniform1f`（`GLES20.java:1514`）每帧或按用户设置更新。
- 相机纹理矩阵用 `getTransformMatrix`（`SurfaceTexture.java:322`）应用，LUT 的坐标不要乘这个矩阵。
- 录像时把 `eglSwapBuffers` 换成 `MediaCodec` 输入 Surface（`MediaCodec.java:2308`），LUT 仍在 GL 里完成。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant APP as App
    participant PARSE as Cube 解析
    participant GL as GL 线程
    participant CAM as Camera2
    APP->>PARSE: 读取 .cube
    PARSE-->>APP: size 与 RGB 数据
    APP->>GL: 上传 3D 或 2D 纹理
    APP->>CAM: 打开相机与 GL Surface
    CAM-->>GL: 帧到达
    GL->>GL: 采样 LUT 与强度混合
    GL-->>APP: 显示或编码
```

**评述**：LUT 的上传只发生一次；每帧只做「绑定纹理 + 采样 + mix」，不要把解析/上传放进渲染循环。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 3D LUT 是什么？为什么不用 1D LUT？
**常考厂商**：OPPO / vivo / 字节
**考点**：颜色映射本质
**答案**：
- 1D LUT 每个通道独立映射，只能做曲线；3D LUT 以 RGB 为三维坐标，能表达跨通道耦合（如阴影偏青、高光偏暖）。
- 常见 17³/32³/33³/64³；32³ 约 96KB（RGB8），足够表达大多数风格。
- **加分项**：3D LUT 的输入必须是归一化 RGB；DOMAIN_MIN/MAX 非 0/1 时要先归一化。

### Q2. .cube 的数据顺序是什么？
**常考厂商**：小米 / 传音
**考点**：格式细节
**答案**：
- 红色索引变化最快，其次绿色，最后蓝色：第 i 行 `r=i%N, g=(i/N)%N, b=i/(N*N)`。
- 字段包括 `LUT_3D_SIZE`、`DOMAIN_MIN`、`DOMAIN_MAX`、`TITLE`。
- **加分项**：写反会导致颜色通道错位，表现为「红蓝互换/整体偏色」，不是 LUT 质量问题。

### Q3. ES3 和 ES2 的 LUT 实现有什么区别？
**常考厂商**：华为 / 荣耀
**考点**：GLES 版本差异
**答案**：
- ES3 用 `GL_TEXTURE_3D`（`GLES30.java:42`）+ `glTexImage3D`（`:368`）+ `sampler3D`，硬件三线性，一次采样。
- ES2 把 N³ 平铺成 `N*N × N` 的 2D 纹理，shader 采两个相邻切片各一次双线性，再按 `f` 混合。
- **加分项**：ES2 的 `GL_LINEAR` 只做 2D 双线性，切片方向必须手动 `mix`。

### Q4. 三线性插值具体怎么算？
**常考厂商**：字节 / 快手
**考点**：采样数学
**答案**：
- 对输入颜色 `c`，先算 `b = c.b*(N-1)`，取 `b0=floor(b)`、`b1=min(b0+1,N-1)`、`f=b-b0`。
- 在 `b0` 与 `b1` 两个切片内分别用 r/g 双线性采样，得到 `c0/c1`。
- 最终 `graded = mix(c0, c1, f)`。
- **加分项**：`GL_LINEAR` 已经做了 r/g 双线性；若用 `GL_NEAREST`，要手动采 8 个格点。

### Q5. LUT 应该放在 sRGB 还是 linear 空间？
**常考厂商**：OPPO / 美图
**考点**：颜色空间
**答案**：
- 取决于 LUT 制作时的输入空间；DaVinci 常用线性/Log，手机滤镜常用 sRGB。
- 若 LUT 在 sRGB 生成，却在 linear 采样，暗部会被过度提亮，整体发灰。
- **加分项**：在 shader 里统一做 `sRGBToLinear/LinearToSrgb`，并保证相机输出、LUT、显示三端一致。

### Q6. 为什么 LUT 强度要用 mix 而不是乘法？
**常考厂商**：vivo / 传音
**考点**：混合语义
**答案**：
- `graded * strength` 会把所有颜色（包括黑）乘小，暗部变黑，不是「风格减弱」。
- `mix(src, graded, strength)` 才是线性插值：0 原图，1 全量，中间平滑过渡。
- **加分项**：强度变化应每帧读 uniform，不要在 shader 里写死。

### Q7. LUT 纹理为什么要 `CLAMP_TO_EDGE`？
**常考厂商**：小米 / 比亚迪
**考点**：纹理边界
**答案**：
- `REPEAT` 会在边界采到另一侧切片/另一行，产生颜色污染。
- `CLAMP_TO_EDGE` 保证超出 0..1 的坐标取边缘值，避免越界。
- **加分项**：输入颜色要先 `clamp(c,0,1)`，尤其是 HDR/超范围数据。

### Q8. 8-bit LUT 够不够？什么时候要 16-bit？
**常考厂商**：华为 / 三星
**考点**：精度与色带
**答案**：
- 8-bit 在 32³ 下通常够用；大面积渐变（天空、肤色）可能出现色带。
- 需要更高精度时用 `GL_RGB16F`/`GL_RGB32F`（`GLES30.java:109`），但要查线性过滤扩展。
- **加分项**：也可以加轻微抖动（dither）掩盖色带，成本比 16-bit 低。

### Q9. LUT 的性能瓶颈在哪？
**常考厂商**：字节 / 腾讯
**考点**：GPU 采样成本
**答案**：
- ES3 一次 3D 采样；ES2 每像素 8 次 2D 采样。
- 1080p@30 下 ES2 约 5 亿次采样/秒，纹理缓存命中率是关键。
- 优化：LUT 只上传一次、用 `GL_LINEAR`、避免动态循环、必要时降分辨率。
- **加分项**：LUT 与美颜叠加时，先做美颜再采 LUT，避免对中间结果重复采样。

### Q10. LUT 和 CameraExtension 的厂商滤镜是什么关系？
**常考厂商**：OPPO / 荣耀
**考点**：能力边界
**答案**：
- LUT 是 App 侧颜色后处理，完全可控、可热更新、可回退。
- CameraExtension 的公开扩展只有 BOKEH/HDR/NIGHT/FACE_RETOUCH（`CameraExtensionCharacteristics.java:114/120/126/100`），没有 LUT。
- 厂商私有滤镜可能走 vendor tag/私有服务，跨项目不可移植。
- **加分项**：需要「和系统相机一致的风格」时，优先向厂商要 LUT 资源，而不是自己调 shader。

---

## 5. 新手阅读指引

#### 第 1 步：先理解 LUT 是「颜色坐标映射」
- **读什么**：本章 1.1 与 Q1。
- **为什么读**：不理解 3D 坐标，就看不懂 .cube 的数据顺序。
- **答案要点**：输入 RGB 是三维坐标，输出是格点颜色；1D 只能做曲线。
- **自测问题**：为什么 1D LUT 不能做「阴影偏青」？

#### 第 2 步：读 .cube 解析
- **读什么**：本章 2.1 的 `CubeLut.parse`。
- **为什么读**：格式错一位，颜色全错。
- **答案要点**：r 最快、g 次之、b 最慢；DOMAIN 要归一化。
- **自测问题**：`LUT_3D_SIZE 32` 应该有多少行数据？

#### 第 3 步：读两条纹理路线
- **读什么**：本章 2.2/2.3；`GLES30.java:368`、`GLES20.java:1436`。
- **为什么读**：决定兼容性与性能。
- **答案要点**：ES3 用 3D 纹理 + `sampler3D`；ES2 用 2D 平铺 + 手动切片混合。
- **自测问题**：ES2 的 2D 纹理尺寸为什么是 `N*N × N`？

#### 第 4 步：读 shader 与混合
- **读什么**：本章 2.4 的 ES3 shader、2.3 的 ES2 shader。
- **为什么读**：这是实际出图的地方。
- **答案要点**：`texture(uLut, coord)`；`mix(src, graded, uStrength)`；`CLAMP_TO_EDGE`。
- **自测问题**：为什么强度不能用乘法？

#### 动手验证
```bash
adb shell dumpsys gfxinfo <包名>
adb logcat -s Adreno-GSL mali_gralloc
adb exec-out screencap -p > lut.png
```

---

## 6. 边界说明

**深入分析**：
- .cube 解析、纹理布局、ES3/ES2 两条采样路线、强度混合、颜色空间与精度。

**简要说明**：
- LUT 的制作（DaVinci/Photoshop）不在本文范围；本文只讲「拿到 .cube 后怎么在 Android 上跑」。
- HDR/Log 颜色空间的完整管线只给原则，具体转换曲线依赖内容与显示标准。
- 厂商私有滤镜/LUT 下发通道不展开，跨项目不可移植。

**明确不做**：
- 不声称 Android 有系统 LUT API。
- 不声称所有设备都支持 `GL_TEXTURE_3D`；必须运行时查询。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["3D LUT 滤镜"]
    SELF --> CAM["Camera2 PRIVATE 流"]
    SELF --> ST["SurfaceTexture 与 GLES"]
    SELF --> LUT["LUT 纹理与 shader"]
    SELF --> ENC["MediaCodec 编码"]
    SELF --> UI["滤镜选择与强度 UI"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| Camera2 | 输出 PRIVATE 帧 | `CameraCaptureSession.setRepeatingRequest` 601 | 提供相机流 |
| SurfaceTexture/GLES | OES 纹理、纹理矩阵 | `SurfaceTexture.updateTexImage` 250、`getTransformMatrix` 322 | 帧到 GPU |
| LUT 纹理 | 3D/2D 纹理上传与采样 | `GLES30.glTexImage3D` 368、`GLES20.glTexImage2D` 1436 | 颜色映射 |
| MediaCodec | 编码输入 Surface | `createInputSurface` 2308 | 录像落盘 |
| UI | 滤镜列表、强度滑杆 | App 层 | 资源选择与参数 |

**逐模块业务说明**：
- **Camera2**：只提供帧，不理解 LUT；LUT 不改变请求参数。
- **SurfaceTexture/GLES**：把帧变纹理；LUT 是第二个纹理单元，二者独立。
- **LUT 纹理**：解析与上传只做一次；每帧只采样。
- **MediaCodec**：录像时 LUT 在 GL 里完成，编码器只收结果。
- **UI**：负责选 .cube 与调强度；强度是 uniform，不需要重编译 shader。

---

## 8. 教学专家补充

### 8.1 易错点

1. **把 .cube 数据顺序写反**：r 最快，不是 b 最快。
2. **忘记归一化 DOMAIN**：非 0/1 的 LUT 会整体偏色。
3. **强度用乘法**：暗部被压黑，应该用 `mix`。
4. **每帧上传 LUT**：纹理上传是重操作，只做一次。
5. **在 linear 空间采 sRGB LUT**：颜色发灰，先确认空间。
6. **假设所有设备支持 3D 纹理**：低端车机可能只到 ES2，必须 fallback。

### 8.2 调试入口

```bash
# GL 错误与驱动日志
adb logcat -s Adreno-GSL mali_gralloc OpenGLRenderer

# 帧率/掉帧
adb shell dumpsys gfxinfo <包名>

# 截图对比
adb exec-out screencap -p > lut.png
```

### 8.3 版本差异

- OpenGL ES 3.0 才保证 `GL_TEXTURE_3D`；ES2 设备只能用 2D 平铺。
- `GL_RGB16F/GL_RGB32F` 的线性过滤依赖扩展，不能假设。
- Android 13 的 CameraExtension 没有 LUT 扩展；厂商私有实现不在公开契约内。

### 8.4 面试陷阱

- **陷阱**：「LUT 越大越好」——64³ 内存是 32³ 的 8 倍，收益未必抵成本。
- **陷阱**：「LUT 可以替代 3A」——LUT 只做颜色映射，不改变曝光/对焦/白平衡。
- **高分思路**：先讲数据格式与坐标，再讲两条纹理路线，最后讲强度、颜色空间与性能。

### 8.5 与其他专题的衔接

- 手机影像落点见 `11_mobile_imaging`。
- GL 链路见 `demos/14_filter`。
- 数据流/零拷贝见 `07_dataflow`。
- 录像编码见 `demos/03_record`。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
