# 美颜 Shader 性能专题（功能 15）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支；路径均相对 AOSP 根目录，行号由基线源码实测 `grep -n` 与带行号 `sed` 取得。
> 核心文件：`frameworks/base/opengl/java/android/opengl/GLES20.java`、`GLES30.java`、`frameworks/base/graphics/java/android/graphics/SurfaceTexture.java`、`frameworks/base/core/java/android/hardware/camera2/CameraExtensionCharacteristics.java`。
> 一句话摘要：美颜不是「一个滤镜」，而是**肤色掩码 + 磨皮 + 美白 + 锐化**的组合；它的性能瓶颈不在算法是否正确，而在「每帧多少像素 × 每像素多少次采样 × 多少 pass」，一旦超过 16.6ms/33.3ms 的帧预算，就会掉帧、发热、降频。

---

## 1. 功能说明与设计理念

### 1.1 是什么（What）

手机/车机美颜通常包含四类处理：

| 能力 | 作用 | 典型实现 |
|---|---|---|
| 肤色检测 | 只对皮肤区域处理，避免背景糊掉 | YCbCr/HSV 阈值 + 平滑掩码 |
| 磨皮 | 去除痘印、噪点、细纹 | 高斯模糊、双边滤波、导向滤波 |
| 美白/提亮 | 提亮肤色、去黄 | 曲线/增益 + 掩码混合 |
| 锐化 | 恢复眼睛、眉毛、唇线细节 | 非锐化掩蔽（USM） |
| 瘦脸/大眼 | 几何形变 | 人脸关键点 + 网格变形（本文不展开） |

在 Android 上，美颜有两个落点：

- **App 侧 GL shader**：Camera2 PRIVATE → SurfaceTexture → 美颜 shader → 显示/编码；可控、可回退，但算力受限。
- **CameraExtension / OEM HAL**：`EXTENSION_FACE_RETOUCH`（`CameraExtensionCharacteristics.java:100`，旧名 `EXTENSION_BEAUTY` 行 108）由厂商在 HAL 内完成，质量高、功耗低，但依赖机型。

### 1.2 为什么（Why）——为什么美颜必须算性能

1. **像素量固定且大**：1080p 一帧约 207 万像素，30fps 就是每秒 6200 万像素；每个像素多一次采样，就是每秒多 6200 万次纹理读取。
2. **移动 GPU 的带宽/填充率有限**：低端车机/入门手机的 GPU 填充率远低于旗舰；全分辨率双边滤波很容易吃满。
3. **帧预算硬**：预览 30fps 是 33.3ms，60fps 是 16.6ms；美颜通常只能占 1/4 到 1/3 的预算。
4. **发热与降频**：持续高 GPU 占用会触发温控降频，越拍越卡；车机长时间倒车/DVR 更敏感。
5. **算法质量与成本非线性**：采样数从 9 增到 25，画质提升有限，成本接近 3 倍；必须做取舍。
6. **可回退**：美颜强度、降采样、跳帧都应是运行时开关，出问题能立刻退回原图。

### 1.3 怎么做（How）

一句话：**先在低分辨率上做磨皮，再上采样回全分辨率；肤色掩码控制混合范围；美白/锐化放在最后；所有 pass 的采样次数固定，不做动态循环。**

```mermaid
graph LR
    CAM["Camera2 PRIVATE 帧"]
    ST["SurfaceTexture OES"]
    HALF["降采样到 1/2 或 1/4"]
    BLUR["磨皮 高斯或双边"]
    UP["上采样回全分辨率"]
    MASK["肤色掩码"]
    MIX["掩码混合 磨皮原图"]
    WHITE["美白与锐化"]
    OUT["显示或编码"]
    CAM --> ST --> HALF --> BLUR --> UP --> MIX
    ST --> MASK --> MIX
    MIX --> WHITE --> OUT
```

### 1.4 成本地图

| 方案 | 每像素采样 | 1080p@30 相对成本 | 画质 | 适用 |
|---|---|---|---|---|
| 全分辨率 9-tap 高斯（两 pass） | 18 | 1.0（基准） | 中 | 中端以上 |
| 全分辨率 9-tap 双边 | 9 + 范围计算 | 约 0.7 | 较好（保边） | 中端 |
| 半分辨率 9-tap 高斯 + 上采样 | 18/4 ≈ 4.5 | 约 0.25 | 够用 | **推荐默认** |
| 1/4 分辨率 9-tap 高斯 | 18/16 ≈ 1.1 | 约 0.06 | 偏软 | 低端/车机 |
| 25-tap 双边全分辨率 | 25 | 约 2.0 | 好 | 旗舰 |
| CameraExtension FACE_RETOUCH | HAL 内部 | 不由 App 承担 | 最好 | 支持的机型 |

> 表中「相对成本」只按采样次数估算，不含带宽/指令开销；实际必须用 GPU 计数器/Perfetto 测。

### 1.5 与 CameraExtension 的边界

| 项 | App shader 美颜 | CameraExtension FACE_RETOUCH |
|---|---|---|
| 可控性 | 完全可控、可调参、可回退 | 黑盒，只能选强度/开关 |
| 画质 | 受算力限制 | 厂商 ISP/多帧，质量高 |
| 功耗 | App GPU 承担 | HAL/ISP 承担，通常更低 |
| 可移植 | 所有 Camera2 设备 | 依赖 OEM 是否实现 |
| 适用 | 车机、第三方 App、轻量美颜 | 手机系统相机、旗舰机型 |

> 结论：**能拿到 FACE_RETOUCH 就用它；拿不到或需要自定义风格，再用 App shader。** 两者不要在同一个 session 里重复做。

---

## 2. 核心代码剖析

### 2.1 知识点一：肤色掩码——先决定「哪里能磨」

肤色检测的常用近似是 YCbCr 阈值：

- `Y = 0.299R + 0.587G + 0.114B`
- `Cb = -0.169R - 0.331G + 0.500B + 0.5`
- `Cr = 0.500R - 0.419G - 0.081B + 0.5`

经验范围：`Cb ∈ [77,127]`、`Cr ∈ [133,173]`（0..255 口径）。为了避免硬边，用 `smoothstep` 做软掩码：

```glsl
precision mediump float;
varying vec2 vTexCoord;
uniform sampler2D uTexture;

float skinMask(vec3 c) {
    float y  = dot(c, vec3(0.299, 0.587, 0.114));
    float cb = dot(c, vec3(-0.169, -0.331, 0.500)) + 0.5;
    float cr = dot(c, vec3(0.500, -0.419, -0.081)) + 0.5;
    float mCb = smoothstep(0.27, 0.32, cb) * (1.0 - smoothstep(0.47, 0.52, cb));
    float mCr = smoothstep(0.49, 0.53, cr) * (1.0 - smoothstep(0.65, 0.70, cr));
    float mY  = smoothstep(0.10, 0.18, y) * (1.0 - smoothstep(0.92, 0.98, y));
    return mCb * mCr * mY;
}

void main() {
    vec4 src = texture2D(uTexture, vTexCoord);
    float mask = skinMask(src.rgb);
    gl_FragColor = vec4(mask, mask, mask, 1.0);
}
```

**要点**：

- 阈值是近似值，不同肤色/灯光需要调；不要用一套阈值打天下。
- 掩码边缘要软，否则脸和背景之间会出现一圈「磨皮边界」。
- 掩码本身也是逐像素计算，尽量与磨皮结果合并在一个 pass，减少一次全屏读写。

### 2.2 知识点二：可分离高斯——两 pass 替代二维卷积

二维 9×9 高斯直接算是 81 次采样；可分离高斯拆成「水平 9 tap + 垂直 9 tap」，只要 18 次，效果等价（线性可分离核）。

```glsl
// 水平 pass；垂直 pass 把 offset 换成 (0, step)
precision mediump float;
varying vec2 vTexCoord;
uniform sampler2D uTexture;
uniform vec2 uTexelSize;     // 1/width, 1/height
uniform float uStep;         // 采样步长，半分辨率时可为 2

void main() {
    vec2 d = vec2(uTexelSize.x * uStep, 0.0);
    vec3 c = texture2D(uTexture, vTexCoord).rgb * 0.227027;
    c += (texture2D(uTexture, vTexCoord + d * 1.0).rgb +
          texture2D(uTexture, vTexCoord - d * 1.0).rgb) * 0.1945946;
    c += (texture2D(uTexture, vTexCoord + d * 2.0).rgb +
          texture2D(uTexture, vTexCoord - d * 2.0).rgb) * 0.1216216;
    c += (texture2D(uTexture, vTexCoord + d * 3.0).rgb +
          texture2D(uTexture, vTexCoord - d * 3.0).rgb) * 0.054054;
    c += (texture2D(uTexture, vTexCoord + d * 4.0).rgb +
          texture2D(uTexture, vTexCoord - d * 4.0).rgb) * 0.016216;
    gl_FragColor = vec4(c, 1.0);
}
```

**权重**：上面是 9-tap 近似高斯（中心 0.227，向外递减），总和约 1.0。换核时保证权重和为 1，否则整体亮度会变。

**优化**：

- 半分辨率做两 pass，成本降到 1/4。
- 用 `GL_LINEAR` 时可以把两个相邻 tap 合并成一次采样（双线性加权），但实现复杂，先不展开。
- 不要在大 shader 里同时做 4 个方向的高斯；能分离就分离。

### 2.3 知识点三：双边滤波——保边磨皮

双边滤波在空间权重之外再加「颜色差」权重，边缘处不混色：

```glsl
precision mediump float;
varying vec2 vTexCoord;
uniform sampler2D uTexture;
uniform vec2 uTexelSize;
uniform float uRangeSigma;   // 颜色差容忍度

void main() {
    vec3 center = texture2D(uTexture, vTexCoord).rgb;
    vec3 sum = center;
    float wsum = 1.0;
    for (int y = -2; y <= 2; y++) {
        for (int x = -2; x <= 2; x++) {
            if (x == 0 && y == 0) continue;
            vec2 uv = vTexCoord + vec2(float(x), float(y)) * uTexelSize;
            vec3 c = texture2D(uTexture, uv).rgb;
            float spatial = exp(-float(x * x + y * y) / 8.0);
            float range = exp(-dot(c - center, c - center) / (2.0 * uRangeSigma * uRangeSigma));
            float w = spatial * range;
            sum += c * w;
            wsum += w;
        }
    }
    gl_FragColor = vec4(sum / wsum, 1.0);
}
```

**性能警告**：

- 5×5 双边是 25 次采样 + 25 次 `exp`，比 9-tap 高斯贵得多；1080p 全分辨率很容易超预算。
- 常见折中：半分辨率 + 3×3 双边；或「高斯磨皮 + 边缘掩码」近似双边。
- `exp` 是超越函数，低端 GPU 上成本高；可以用多项式近似或查表。

### 2.4 知识点四：半分辨率 FBO 与上采样

半分辨率磨皮需要离屏渲染（FBO）：

```java
// BeautyFbo.java
package com.example.beauty;

import android.opengl.GLES20;
import java.nio.ByteBuffer;

public final class BeautyFbo {
    private int fbo;
    private int texture;
    private int width, height;

    public void create(int width, int height) {
        this.width = width;
        this.height = height;
        int[] ids = new int[1];
        GLES20.glGenTextures(1, ids, 0);
        texture = ids[0];
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, texture);
        GLES20.glTexImage2D(GLES20.GL_TEXTURE_2D, 0, GLES20.GL_RGBA,    // 行 1436
                width, height, 0, GLES20.GL_RGBA, GLES20.GL_UNSIGNED_BYTE, null);
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR);
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR);
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE);
        GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE);

        int[] fb = new int[1];
        GLES20.glGenFramebuffers(1, fb, 0);                          // 行 767
        fbo = fb[0];
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, fbo);        // 行 368
        GLES20.glFramebufferTexture2D(GLES20.GL_FRAMEBUFFER,         // 行 730
                GLES20.GL_COLOR_ATTACHMENT0, GLES20.GL_TEXTURE_2D, texture, 0);
        int status = GLES20.glCheckFramebufferStatus(GLES20.GL_FRAMEBUFFER); // 行 445
        if (status != GLES20.GL_FRAMEBUFFER_COMPLETE) {
            throw new IllegalStateException("FBO incomplete: " + status);
        }
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0);
    }

    public void bind() {
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, fbo);
        GLES20.glViewport(0, 0, width, height);
    }

    public void unbind() {
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0);
    }

    public int texture() { return texture; }
    public int width() { return width; }
    public int height() { return height; }
}
```

**上采样**：把半分辨率磨皮纹理用 `GL_LINEAR` 采样回全分辨率，与肤色掩码、原图混合；`GL_LINEAR` 的双线性上采样通常够用，边缘发虚可再加一次锐化。

### 2.5 知识点五：美白、锐化与合成

**美白**不要直接 `c * 1.1`（会过曝），常用「提亮 + 降饱和 + 保留高光」：

```glsl
vec3 whiten(vec3 c, float amount) {
    float luma = dot(c, vec3(0.299, 0.587, 0.114));
    vec3 lifted = c + (1.0 - c) * amount * 0.15;       // 提亮暗部
    vec3 desat = mix(vec3(luma), lifted, 0.92);        // 轻微降饱和
    return mix(c, desat, amount);
}
```

**锐化**用非锐化掩蔽（USM）：`sharp = c + (c - blur) * amount`，blur 可以复用磨皮前的低频。

**最终合成**：

```glsl
vec4 src = texture2D(uTexture, vTexCoord);
vec3 smoothColor = texture2D(uSmooth, vTexCoord).rgb;
float mask = skinMask(src.rgb);
vec3 beauty = mix(src.rgb, smoothColor, mask * uSmoothStrength);
beauty = whiten(beauty, mask * uWhitenStrength);
beauty = sharpen(beauty, uSharpenStrength);
gl_FragColor = vec4(beauty, src.a);
```

**原则**：掩码只控制「磨皮/美白」的权重，锐化通常全图轻量应用，避免五官被磨平。

### 2.6 知识点六：性能预算与测量

**像素成本公式**：

```text
每帧采样次数 = 像素数 × Σ(每 pass 每像素采样数)
每秒采样次数 = 每帧采样次数 × 帧率
```

以 1080p@30、半分辨率 9-tap 高斯两 pass 为例：

- 半分辨率像素 = 207 万 / 4 ≈ 52 万；
- 每像素 9 tap × 2 pass = 18；
- 每帧约 930 万次采样；30fps 约 2.8 亿次/秒。

对比全分辨率双边 5×5：207 万 × 25 × 30 ≈ 15.5 亿次/秒，差 5 倍以上。

**预算口径**（不是实测值）：

| 项 | 目标 |
|---|---|
| 单帧总预算 | 33.3ms（30fps）或 16.6ms（60fps） |
| 美颜 GPU 时间 | ≤ 8ms（30fps），≤ 4ms（60fps） |
| 掉帧率 | < 1% |
| 温控 | 连续 10 分钟不触发降频 |

**测量方法**：

```bash
# 帧率与掉帧
adb shell dumpsys gfxinfo <包名>
adb shell dumpsys SurfaceFlinger --latency <Surface名>

# GPU 频率/负载（厂商节点，路径因平台而异）
adb shell cat /sys/class/devfreq/*/cur_freq

# Perfetto 抓 GPU/相机
adb shell perfetto -o /data/misc/perfetto-traces/beauty.pftrace -t 10s \
  sched freq idle am wm gfx view camera
```

**评述**：不要用「我觉得变快了」作为验收；必须给 P90/P99 帧时间与掉帧率，且在同一台机器、同一亮度/温度下对比。

### 2.7 知识点七：运行时开关与降级

| 开关 | 作用 | 默认 |
|---|---|---|
| `persist.sys.camera.demo.beauty` | 美颜总开关 | false |
| `beauty.strength` | 磨皮强度 0..1 | 0.5 |
| `beauty.whiten` | 美白强度 | 0.3 |
| `beauty.sharpen` | 锐化强度 | 0.2 |
| `beauty.halfres` | 半分辨率磨皮 | true |
| `beauty.maxfps` | 美颜最高帧率（低端机降帧） | 30 |

**降级顺序**：

1. 降磨皮强度/关闭美白；
2. 半分辨率 → 1/4 分辨率；
3. 降低美颜处理帧率（每两帧处理一次）；
4. 整体关闭，回退原生预览。

> 所有开关都要有 `property_contexts` 声明与 SELinux 权限；普通 App 用 `Settings.Global` 替代 `SystemProperties`。

---

## 3. 执行流程（Mermaid 时序图）

```mermaid
sequenceDiagram
    participant CAM as Camera2
    participant ST as SurfaceTexture
    participant HALF as 半分辨率 FBO
    participant BLUR as 高斯或双边
    participant MAIN as 合成 pass
    participant OUT as 显示或编码
    CAM->>ST: PRIVATE 帧
    ST-->>HALF: 降采样
    HALF->>BLUR: 水平 pass
    BLUR->>BLUR: 垂直 pass
    BLUR->>MAIN: 磨皮结果与肤色掩码
    ST->>MAIN: 原图
    MAIN->>OUT: 美白与锐化后输出
```

**评述**：整条链路只有「降采样、两次模糊、一次合成」四次全屏 pass；每多一次 pass，就多一次全屏读写，低端 GPU 上成本很明显。

---

## 4. 大厂面试题 Top 10 与源码级答案

### Q1. 美颜为什么不能每帧用 CPU 做？
**常考厂商**：OPPO / vivo / 美图
**考点**：像素吞吐
**答案**：
- 1080p@30 每秒 6200 万像素，CPU 做高斯/双边要做数十亿次乘加，还要 YUV↔RGB 转换。
- 会打满大核、发热降频，预览直接掉帧。
- GPU 的并行填充率适合逐像素处理；CPU 只做控制与参数。
- **加分项**：低端设备也要用 GPU，只是降低分辨率/采样数。

### Q2. 肤色检测的常用方法是什么？
**常考厂商**：小米 / 传音
**考点**：颜色空间
**答案**：
- YCbCr 阈值：`Cb ∈ [77,127]`、`Cr ∈ [133,173]`，再用 `smoothstep` 做软掩码。
- 也可用 HSV/椭圆模型；关键是「软掩码」，避免磨皮边界。
- **加分项**：不同肤色/灯光要调阈值；掩码可与磨皮合并在一个 pass，减少读写。

### Q3. 高斯模糊为什么可以拆成两 pass？
**常考厂商**：字节 / 腾讯
**考点**：可分离核
**答案**：
- 二维高斯核 `G(x,y)=G(x)G(y)`，可分离；先水平 9 tap，再垂直 9 tap，效果等价。
- 直接二维 9×9 是 81 次采样，可分离只要 18 次。
- **加分项**：权重和必须为 1；半分辨率再做两 pass，成本降到 1/4。

### Q4. 双边滤波比高斯好在哪里？代价是什么？
**常考厂商**：华为 / 荣耀
**考点**：保边
**答案**：
- 双边在空间权重外加速度/颜色范围权重，边缘处不混色，能保住五官轮廓。
- 代价：每像素要做 `exp` 与更多采样；5×5 双边 25 次采样，1080p 全分辨率很贵。
- **加分项**：常见折中是半分辨率 3×3 双边，或高斯 + 边缘掩码近似。

### Q5. 为什么要半分辨率磨皮？
**常考厂商**：OPPO / 比亚迪
**考点**：性能预算
**答案**：
- 磨皮是低频操作，半分辨率损失的高频细节可以由后续锐化补回。
- 像素数降到 1/4，采样成本同步降到 1/4。
- **加分项**：上采样用 `GL_LINEAR`；边缘发虚可加一次轻量锐化。

### Q6. FBO 是什么？为什么美颜需要它？
**常考厂商**：字节 / 快手
**考点**：离屏渲染
**答案**：
- FBO（Frame Buffer Object）把渲染结果写进纹理而不是屏幕。
- 半分辨率磨皮、两 pass 高斯、保存中间结果都需要 FBO。
- 关键 API：`glGenFramebuffers`（`GLES20.java:767`）、`glBindFramebuffer`（368）、`glFramebufferTexture2D`（730）、`glCheckFramebufferStatus`（445）。
- **加分项**：FBO 不完整要检查状态并回退，不能假设一定成功。

### Q7. 美颜 shader 的性能瓶颈怎么定位？
**常考厂商**：华为 / 小米
**考点**：测量方法
**答案**：
- 先看帧时间/掉帧：`dumpsys gfxinfo`、`SurfaceFlinger --latency`。
- 再看 GPU 频率/负载与 Perfetto 的 GPU/相机轨道。
- 逐 pass 关闭（磨皮/美白/锐化）做 A/B，定位最贵的 pass。
- **加分项**：不要只报平均帧率，要看 P90/P99 与温控后的持续表现。

### Q8. 美颜强度怎么做到可调且不突变？
**常考厂商**：vivo / 传音
**考点**：参数与混合
**答案**：
- 强度作为 uniform（`glUniform1f`，`GLES20.java:1514`），不要重编译 shader。
- 用 `mix(original, smoothed, strength * mask)`，强度 0 回到原图。
- 参数变化做一阶低通/时间平滑，避免滑杆拖动时闪烁。
- **加分项**：强度、美白、锐化各自独立开关，便于降级。

### Q9. 美颜和 LUT 能叠加吗？顺序怎么定？
**常考厂商**：OPPO / 美图
**考点**：管线顺序
**答案**：
- 可以。推荐「磨皮/美白 → LUT → 锐化/水印」，避免 LUT 把肤色掩码算过的区域再次拉偏。
- 若 LUT 在美颜前，磨皮会把 LUT 的强对比边缘糊掉。
- **加分项**：两次全屏 pass 能合并就合并，减少带宽。

### Q10. App shader 美颜和 CameraExtension FACE_RETOUCH 怎么选？
**常考厂商**：荣耀 / 三星
**考点**：能力边界
**答案**：
- `EXTENSION_FACE_RETOUCH`（`CameraExtensionCharacteristics.java:100`）由 OEM HAL 完成，质量/功耗通常更好，但依赖机型。
- App shader 可控、可移植、可回退，适合车机/第三方 App/轻量美颜。
- 用 `isExtensionSupported`（467）先查，再决定走哪条。
- **加分项**：不要在 Extension 已美颜的画面上再叠一层 App 美颜，会过度磨皮。

---

## 5. 新手阅读指引

#### 第 1 步：先建立「掩码 + 磨皮 + 合成」三段
- **读什么**：本章 1.3 管线图与 1.4 成本表。
- **为什么读**：不知道哪段最贵，就会盲目调算法。
- **答案要点**：磨皮最贵；掩码控制范围；合成只是一次 mix。
- **自测问题**：为什么不能对全图无差别磨皮？

#### 第 2 步：读肤色掩码 shader
- **读什么**：本章 2.1。
- **为什么读**：掩码错了，脸和背景一起糊。
- **答案要点**：YCbCr 阈值 + `smoothstep`；阈值可调。
- **自测问题**：硬阈值会产生什么视觉问题？

#### 第 3 步：读可分离高斯与双边
- **读什么**：本章 2.2、2.3。
- **为什么读**：这是性能差异最大的两种磨皮。
- **答案要点**：高斯 18 次采样；双边 25 次 + `exp`；半分辨率降 4 倍。
- **自测问题**：为什么双边更贵但更保边？

#### 第 4 步：读 FBO 与合成
- **读什么**：本章 2.4、2.5；`GLES20.java:767/368/730/445`。
- **为什么读**：半分辨率与多 pass 都依赖 FBO。
- **答案要点**：FBO 写纹理；检查 completeness；上采样用 `GL_LINEAR`。
- **自测问题**：FBO 不完整会有什么现象？

#### 动手验证
```bash
adb shell dumpsys gfxinfo <包名>
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell perfetto -o /data/misc/perfetto-traces/beauty.pftrace -t 10s sched freq gfx camera
```

---

## 6. 边界说明

**深入分析**：
- 肤色掩码、可分离高斯、双边滤波、半分辨率 FBO、合成与性能预算。

**简要说明**：
- 人脸关键点、瘦脸/大眼等几何变形不在本文范围；它们需要人脸检测与网格变形。
- CameraExtension 的内部多帧/ISP 实现不展开，只讲接口与边界。
- 具体 GPU 型号的填充率/带宽差异很大，必须真机测量。

**明确不做**：
- 不声称 App shader 能媲美 OEM 多帧美颜。
- 不给出「某机型一定能在 X ms 内完成」的结论；只给公式与验收口径。

---

## 7. 模块关系图与关联模块业务

```mermaid
graph TD
    SELF["美颜 Shader"]
    SELF --> CAM["Camera2 PRIVATE 流"]
    SELF --> ST["SurfaceTexture OES"]
    SELF --> FBO["半分辨率 FBO 与多 pass"]
    SELF --> EXT["CameraExtension FACE_RETOUCH"]
    SELF --> ENC["MediaCodec 编码"]
    SELF --> UI["强度与开关 UI"]
```

| 关联模块 | 交互点 | 关键类/文件 | 处理的主要业务 |
|---|---|---|---|
| Camera2 | 输出 PRIVATE 帧 | `CameraCaptureSession.setRepeatingRequest` 601 | 提供相机流 |
| SurfaceTexture/GLES | OES 纹理、纹理矩阵 | `SurfaceTexture.updateTexImage` 250、`getTransformMatrix` 322 | 帧到 GPU |
| FBO | 半分辨率/多 pass | `GLES20.glGenFramebuffers` 767、`glFramebufferTexture2D` 730 | 离屏磨皮 |
| CameraExtension | 厂商美颜 | `EXTENSION_FACE_RETOUCH` 100、`isExtensionSupported` 467 | 高质量美颜 |
| MediaCodec | 编码输入 Surface | `createInputSurface` 2308 | 录像落盘 |
| UI | 强度/开关 | App 层 | 参数与降级 |

**逐模块业务说明**：
- **Camera2**：只提供帧；美颜不改变 3A 请求（除非同时调曝光）。
- **SurfaceTexture/GLES**：帧到纹理；美颜是纹理上的逐像素处理。
- **FBO**：承载半分辨率与多 pass 中间结果；FBO 生命周期要跟 GL 上下文一致。
- **CameraExtension**：厂商黑盒美颜；与 App shader 二选一，避免叠加。
- **MediaCodec**：录像时美颜在 GL 完成，编码器只收结果。
- **UI**：强度、美白、锐化、降采样开关；出问题按降级顺序退回。

---

## 8. 教学专家补充

### 8.1 易错点

1. **全分辨率 5×5 双边**：1080p 上极易超预算，先上半分辨率。
2. **肤色掩码硬阈值**：边界会出现「磨皮圈」，必须 `smoothstep`。
3. **忘记检查 FBO 完整性**：`GL_FRAMEBUFFER_INCOMPLETE_ATTACHMENT` 会直接黑屏。
4. **每帧重建 FBO/纹理**：GL 资源泄漏、帧率抖动；上下文创建时建一次。
5. **美颜与 LUT 顺序反了**：LUT 后再磨皮会把风格边缘糊掉。
6. **用平均帧率验收**：要看 P90/P99 与长时间温控表现。

### 8.2 调试入口

```bash
# 掉帧/帧时间
adb shell dumpsys gfxinfo <包名>
adb shell dumpsys SurfaceFlinger --latency <Surface名>

# GL 错误
adb logcat -s Adreno-GSL mali_gralloc OpenGLRenderer

# GPU 频率（路径因平台而异）
adb shell cat /sys/class/devfreq/*/cur_freq

# Perfetto
adb shell perfetto -o /data/misc/perfetto-traces/beauty.pftrace -t 10s sched freq gfx camera
```

### 8.3 版本差异

- OpenGL ES 2.0 没有 3D 纹理/FBO 扩展的差异要按设备查；FBO 在 ES2 需要 `GL_OES_framebuffer_object`（现代设备基本都有）。
- Android 13 的 CameraExtension 公开美颜是 `EXTENSION_FACE_RETOUCH`（100），旧名 `EXTENSION_BEAUTY`（108）已废弃。
- 厂商私有美颜接口不保证跨项目可用。

### 8.4 面试陷阱

- **陷阱**：「采样越多画质越好」——超过一定 tap 数收益递减，成本线性增长。
- **陷阱**：「美颜放 HAL 最省电」——HAL 也要算，只是从 App GPU 转移到 ISP；是否更省取决于实现。
- **高分思路**：先给管线与成本公式，再给降级顺序，最后给测量口径。

### 8.5 与其他专题的衔接

- 手机影像落点见 `11_mobile_imaging`。
- LUT 见 `14_lut`。
- 实时滤镜 GL 链路见 `demos/14_filter`。
- 数据流/零拷贝见 `07_dataflow`。
- CPU/GPU 优化见 `08_performance` 与 `demos/11_cpu_opt`。

---

## 9. 维果茨基 ZPD 学习路径与费曼三轮迭代

> 这一节不是把 shader 再贴一遍，而是把「读会」变成「讲得出」：先用 ZPD（最近发展区）判断自己缺哪块脚手架，再用费曼三轮——第 1 轮讲给门外汉、第 2 轮接住同事追问、第 3 轮压缩成面试答复并迁移到录像等新场景。每轮卡壳都回填到本专题的源码锚点。

### 9.1 ZPD 三区定位：你现在站在哪一格

| 区域 | 本专题对应内容 | 判断标准（能否独立做到） | 脚手架与撤除方式 |
|---|---|---|---|
| 已会区（独立完成） | 知道 GPU shader 逐像素执行、高斯模糊概念、FBO 是离屏渲染；知道 30fps 对应 33.3ms | 不看本文能说出「为什么 1080p 每帧多做几次采样就会超预算」 | 答不出先补 1.2 与 1.4 成本表 |
| 最近发展区（借力可学会） | 美颜管线「肤色掩码 → 半分辨率磨皮 → 上采样 → 合成 → 美白 / 锐化」、可分离高斯 18 次 vs 81 次、双边 25 次 + `exp`、FBO 完整性、成本公式与降级顺序 | 借助 2.1-2.6 的 shader 与 FBO 锚点，能算出每帧采样量并说出降级顺序 | 先看 1.3/1.4 → 合上文档手写 4 个 pass 与成本公式 → 只卡壳处回看对应行 |
| 超出当前区（暂不要求） | 人脸关键点 / 瘦脸大眼网格变形、OEM `FACE_RETOUCH` 内部算法、具体 GPU 填充率表 | 知道属于算法与厂商域即可，不要求能实现 | 读第 6 章边界说明；具体 GPU 必须真机测量 |

**先行组织者（读前 30 秒）**：美颜像「化妆」：先认出哪里是皮肤（肤色掩码，YCbCr 阈值 + `smoothstep` 软边），再只在皮肤上做「磨皮」（模糊），提亮美白，最后轻量锐化把眼睛眉毛找回。但 GPU 的账很硬：每帧像素数 × 每像素采样次数 × pass 数；1080p@30 每秒 6200 万像素，随便多一次采样就是几千万次读取，所以默认半分辨率磨皮（像素 1/4）、可分离高斯（两 pass 共 18 次而非 81 次）、采样次数固定不写动态循环。

**本专题 3 个代码锚点（记住这 3 处，主链就散不了）**：
1. 肤色掩码与可分离高斯（2.1/2.2）：YCbCr 阈值 + `smoothstep`；9-tap 两 pass 权重 0.227027 / 0.1945946 / 0.1216216 / 0.054054 / 0.016216。
2. FBO：`glGenFramebuffers`（`GLES20.java:767`）、`glBindFramebuffer` 368、`glFramebufferTexture2D` 730、`glCheckFramebufferStatus` 445、`glTexImage2D` 1436。
3. 合成与开关：`glUniform1f`（`GLES20.java:1514`）传强度；`SurfaceTexture` 250/322、`MediaCodec.createInputSurface` 2308、`EXTENSION_FACE_RETOUCH` 100 / `EXTENSION_BEAUTY` 108、`isExtensionSupported` 467。

### 9.2 费曼第 1 轮：讲给门外汉（去术语）

**目标（ZPD：最近发展区入口，借代码锚点起步）**：不用 shader、FBO、采样这些词，把「美颜为什么是像素生意」讲明白。

**我的 30 秒人话版**：
> 美颜不是一层滤镜，而是几步：先认出皮肤（不然背景也给你糊了），把皮肤区域磨平痘印细纹，提亮美白，最后轻轻锐化让五官清楚。手机上这些每帧都要算，账是：像素数乘每像素采样次数乘 pass 数。1080p 一帧两百多万像素，一秒三十帧，随便多采样几次就是每秒几亿次读取，很容易超过一帧 33 毫秒的预算。所以常见做法是在一半分辨率上磨皮（成本只四分之一），模糊拆成横竖两步做，再把结果放大回全图混合。

**卡壳点自检（哪一句讲不下去，就回源码补哪一处）**：

| 讲不清的地方 | 回填的源码证据 | 回填后的一句修正 |
|---|---|---|
| 为什么高斯能拆两 pass、成本差多少 | 2.2：二维 9×9 是 81 次采样，可分离先水平 9 tap 再垂直 9 tap 共 18 次，权重和约 1.0 | 权重和必须为 1，否则整体亮度会变 |
| 为什么半分辨率磨皮不糊 | 2.5/1.3：磨皮是低频操作，半分辨率像素 1/4，细节由后续锐化补回；上采样用 `GL_LINEAR` | 成本同步降到 1/4 |
| 半分辨率和多 pass 靠什么承载 | `glGenFramebuffers`（`GLES20.java:767`）、`glFramebufferTexture2D`（730）、`glCheckFramebufferStatus`（445）（2.4） | FBO 写纹理，不完备要回退 |

**本轮过关标准**：合上文档，能背出成本公式，说出「降采样、两次模糊、一次合成」四次全屏 pass 与半分辨率的取舍。

### 9.3 费曼第 2 轮：讲给同事（追问与反例）

**目标（ZPD：最近发展区中段，脚手架减半）**：接住 3 个「为什么 / 如果」追问，能指出最容易讲反的边界。

**追问脚本（先自己答，再对照源码）**：
1. **追问**：双边滤波比高斯好在哪、为什么默认不用它？
   - **答**：双边在空间权重外加颜色范围权重（`exp(-dot(c - center, c - center) / (2.0 * uRangeSigma * uRangeSigma))`）能保边；但 5×5 是 25 次采样 + 25 次 `exp`，比 9-tap 高斯贵得多；折中是半分辨率 3×3 双边或高斯 + 边缘掩码。
   - **源码证据**：2.3 节、Q4、1.4 成本表。
2. **追问**：为什么需要 FBO、不完整会怎样？
   - **答**：半分辨率 / 两 pass 要把结果写进纹理而不是屏幕，用 `glGenFramebuffers`（`GLES20.java:767`）、`glBindFramebuffer`（368）、`glFramebufferTexture2D`（730），必须检查 `glCheckFramebufferStatus`（445）等于 `GL_FRAMEBUFFER_COMPLETE`，否则黑屏。
   - **源码证据**：2.4 节、Q6、第 8 章 8.1。
3. **追问**：美颜和 LUT 叠加顺序怎么定、怎么降级？
   - **答**：推荐磨皮 / 美白 → LUT → 锐化 / 水印；LUT 在前会把风格边缘糊掉。强度用 `glUniform1f`（`GLES20.java:1514`）传 uniform 不重编译；降级顺序：降强度 / 关美白 → 半分辨率到 1/4 → 降处理帧率（`beauty.maxfps`）→ 关闭回原图。
   - **源码证据**：2.5、2.7 节、Q9/Q10。

**反例与边界（最容易讲错的地方）**：
- **反例 1**：「采样越多画质越好」→ 错。9 到 25 成本近 3 倍收益递减；全分辨率 5×5 双边 15.5 亿次/秒 vs 半分辨率 9-tap 2.8 亿次/秒（2.6、8.4）。
- **反例 2**：「美白直接 `c * 1.1`」→ 错。会过曝，应提亮暗部 + 轻降饱和 + 保留高光（2.5）。
- **反例 3**：「肤色掩码硬阈值」→ 错。会出现磨皮圈，必须 `smoothstep` 软边（2.1、8.1）。

**讲不清的 3 个信号（命中任意一个就回看对应章节）**：
1. 说不出成本公式或 pass 数量 → 回看 2.6、第 3 章、1.3。
2. 不知道 FBO 完整性检查，或每帧重建 FBO → 回看 2.4、Q6、8.1。
3. 讲不清 `FACE_RETOUCH` 与 App shader 二选一 → 回看 1.5、Q10。

### 9.4 费曼第 3 轮：讲给面试官 / 教给别人（压缩与迁移）

**目标（ZPD：撤掉脚手架，独立输出）**：用「三句话 + 一张手绘板书」讲清本专题，并能迁移到录像 + LUT 叠加等新场景。

**三句话压缩版**：
1. **是什么**：美颜是「肤色掩码 + 磨皮 + 美白 + 锐化」的 GPU 逐像素管线，性能由像素数 × 每像素采样 × pass 数决定；也可交给 OEM 的 `EXTENSION_FACE_RETOUCH`（100）。
2. **怎么走**：Camera2 PRIVATE 帧 → `SurfaceTexture.updateTexImage`（250）/ `getTransformMatrix`（322）→ 降采样到半分辨率 FBO（`glBindFramebuffer` 368）→ 水平 / 垂直 9-tap 高斯 → 上采样回全分辨率 → 肤色掩码 `mix` 合成（`glUniform1f` 1514 传强度）→ 美白 / 锐化 → 显示或 `MediaCodec.createInputSurface`（2308）。
3. **为什么/边界**：帧预算 33.3ms / 16.6ms 与温控是硬约束，半分辨率 / 可分离 / 固定采样是默认解；人脸关键点变形与 HAL 内部算法属边界之外。

**口述版板书（不看源码，在纸上按顺序画）**：
- 从左到右：`SurfaceTexture`（250）→ 降采样半分辨率 → 水平 9-tap（2.2 权重）→ 垂直 9-tap → 上采样。
- 下方画原图分支与肤色掩码（`smoothstep`）→ 合成 `mix(src, smooth, mask * strength)`（`glUniform1f` 1514）→ 美白 `whiten` → 锐化 USM → 输出（显示或 `MediaCodec` 2308）。
- 底部写成本公式与 4 个 FBO API 行号（767/368/730/445）；右上角标 `EXTENSION_FACE_RETOUCH`（100）与 `isExtensionSupported`（467）。

**迁移题（换场景仍用同一框架）**：
- 问题：把现有美颜 shader 接到「录像 + LUT」链路，同时保证低端车机不超预算，怎么改？
- 参考思路：同——磨皮 / 合成 / 美白链路不变，强度仍走 uniform（1514）；不同——输出从显示换成 `MediaCodec.createInputSurface`（2308），与 `14_lut` 叠加时顺序按「磨皮 / 美白 → LUT → 锐化 / 水印」，低端机走降级顺序（半分辨率 → 1/4 → `beauty.maxfps` 降帧 → 关闭），开关 `persist.sys.camera.demo.beauty` 默认 false。
- **参考思路的正确性提示**：LUT 细节见 `14_lut`，GL 链路见 `demos/14_filter`。

**最终通关自测（3 题，全部能答才算学会）**：
1. 写出 1080p@30 半分辨率 9-tap 两 pass 的每帧采样数与每秒采样数，并对比全分辨率 5×5 双边。
2. 画出 4 个全屏 pass 与 FBO 关系，标出 767、368、730、445。
3. 给定「美颜后画面出现磨皮边界圈」，从掩码阈值、`smoothstep`、混合权重三处给出排查顺序。

**回到原文补课路径**：
- 管线与成本：回看 1.3、1.4。
- 肤色掩码：回看 2.1。
- 高斯 / 双边：回看 2.2、2.3。
- FBO：回看 2.4。
- 美白 / 锐化 / 合成：回看 2.5。
- 预算与测量：回看 2.6。
- 开关与降级：回看 2.7、第 8 章易错点。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Camera 版本演进](../22_version_diff/Camera版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Camera 调试手册](../23_debugging/Camera调试手册.md)。
