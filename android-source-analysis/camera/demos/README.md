# Camera 车载实战 Demo 库（可照抄落地）

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 本目录是 `camera/` 体系的**可执行配套**：10 篇车载高频场景 Demo + 2 篇专项 Demo + 4 篇手机影像特色 Demo。每篇固定 10 章——场景与需求、AOSP 原生实现全景、原生能力边界、方案选型、完整实现、集成编译、验证方法、排错表、风险回退、延伸问答。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支）。所有 API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 一、Demo 清单

| # | Demo | 核心落点 | 技术路线 | 风险 | 入口 |
|---|---|---|---|---|---|
| 01 | 预览 | `CameraDevice.createCaptureSession` | Camera2 + SurfaceView/TextureView | 低 | [预览完整Demo](01_preview/预览完整Demo.md) |
| 02 | 拍照 | `ImageReader.newInstance` | Camera2 + JPEG ImageReader | 低 | [拍照完整Demo](02_capture/拍照完整Demo.md) |
| 03 | 录像 | `MediaRecorder.getSurface` / `MediaCodec.createInputSurface` | MediaRecorder 与 MediaCodec+MediaMuxer | 中 | [录像完整Demo](03_record/录像完整Demo.md) |
| 04 | 多摄切换 | `CameraCharacteristics.getPhysicalCameraIds` | logical multi-camera + session 重建 | 中 | [多摄切换Demo](04_switch/多摄切换Demo.md) |
| 05 | YUV 取帧 | `ImageReader.acquireLatestImage` | YUV_420_888 + stride 处理 | 低 | [YUV取帧Demo](05_yuv/YUV取帧Demo.md) |
| 06 | 硬编码码流 | `MediaCodec.createInputSurface` | Camera2 PRIVATE → MediaCodec | 中 | [硬编码码流Demo](06_encode/硬编码码流Demo.md) |
| 07 | 倒车影像 | 快速 open + PRIVATE + 最小 buffer | 首帧延迟优化 | 中 | [倒车影像低延迟Demo](07_reversing/倒车影像低延迟Demo.md) |
| 08 | DVR 双路 | 双 CameraDevice + 双 MediaCodec | 并发流 + 带宽/温度约束 | 高 | [DVR双路录像Demo](08_dvr_dual/DVR双路录像Demo.md) |
| 09 | 夜视曝光 | `CONTROL_AE_MODE` / `SENSOR_EXPOSURE_TIME` | 3A 手动与降帧 | 中 | [夜视与曝光控制Demo](09_ae_night/夜视与曝光控制Demo.md) |
| 10 | 资源仲裁 | `CameraManager.AvailabilityCallback` | 占用/抢占/torch 冲突 | 中 | [相机资源仲裁Demo](10_arbitration/相机资源仲裁Demo.md) |
| 11 | **CPU 优化（专项）** | ImageReader/MediaCodec/请求帧率 | 测量 + 分层优化 | 中 | [Camera框架CPU占用优化Demo](11_cpu_opt/Camera框架CPU占用优化Demo.md) |
| 12 | **绕过 Camera2（专项）** | CameraNDK / AVB HAL / 私有 AIDL | 三条取流路径 | **高** | [绕过Camera2取流Demo](12_bypass_camera2/绕过Camera2取流Demo.md) |
| 13 | **水印（手机影像）** | `Canvas.drawText` / `Bitmap.compress` | JPEG 后处理 + Overlay 预览 | 低 | [水印完整Demo](13_watermark/水印完整Demo.md) |
| 14 | **实时滤镜（手机影像）** | `SurfaceTexture` / `GLES20` | OES 纹理 + 片元 shader | 中 | [实时滤镜Demo](14_filter/实时滤镜Demo.md) |
| 15 | **LUT 滤镜（手机影像）** | `.cube` / `GLES20.glTexImage2D` / `GLES30.glTexImage3D` | 2D 平铺 + 三线性插值 | 中 | [LUT滤镜Demo](15_lut/LUT滤镜Demo.md) |
| 16 | **美颜 Shader（手机影像）** | 磨皮/肤色掩码/锐化 shader | 9 tap + 降采样 | 中 | [美颜ShaderDemo](16_beauty/美颜ShaderDemo.md) |

> **风险排序使用建议**：01、02、05、13 可以直接照抄；03、04、06、09、11、14、15、16 需结合产品形态调整；07、08、10 涉及系统资源与竞态，先在台架压测；12 涉及 HAL/协议栈与安全边界，必须拿到硬件与协议栈手册后单独评审。

## 二、十六个 Demo 的共同结构

每篇都回答同样七个问题，便于横向对比：

1. **场景与需求**：车载场景下的功能边界、性能指标、失败后果。
2. **原生怎么做**：完整调用链与时序图，先讲清机制再动手。
3. **原生边界**：明确写出「原生已经支持什么」「缺什么」「为什么不做」。
4. **为什么这样选**：至少两个方案的对比表，含被否决方案的具体缺陷。
5. **完整实现**：可编译/可照抄代码，Java 侧给完整类，Native 侧给 `Android.bp`/`CMakeLists` 或 diff 补丁。
6. **怎么验证**：`adb` 命令 + 预期现象 + 数据口径，不只给命令。
7. **怎么回退**：功能开关/属性开关 + 代码回退 + 紧急处置。

## 三、环境准备（通用）

**前置**：能编译系统镜像的源码树、已完成 `lunch`、目标机可 `adb root`。

```bash
# 1. 源码树
cd /path/to/aosp
source build/envsetup.sh
lunch <目标产品>

# 2. 编相机相关模块（按需选择）
mmm frameworks/av/services/camera/libcameraservice -j$(nproc)
mmm frameworks/av/camera/ndk -j$(nproc)
mmm packages/apps/Camera2 -j$(nproc)

# 3. 部署
adb root && adb remount
adb push out/target/product/<产品>/system/bin/cameraserver /system/bin/
adb shell stop cameraserver && adb shell start cameraserver
```

**属性开关**：所有 Demo 使用 `persist.sys.camera.demo.*` 前缀，需在 `property_contexts` 声明：

```
persist.sys.camera.demo. u:object_r:system_prop:s0 exact string
```

## 四、验证命令速查

```bash
# 相机服务与设备状态
adb shell dumpsys media.camera
adb shell dumpsys media.camera -h

# 相机相关日志
adb logcat -s CameraService Camera3Device Camera2Client CameraHal

# 帧率/性能
adb shell dumpsys SurfaceFlinger --latency <Surface名>
adb shell top -H -p $(pidof cameraserver)
```

## 五、按问题类型索引

| 你遇到的问题 | 先看 |
|---|---|
| 预览黑屏/花屏/绿屏 | 01、05、07 |
| 拍照方向/EXIF 不对 | 02 |
| 录像音画不同步/文件损坏 | 03、06 |
| 多摄切换闪黑/失败 | 04、10 |
| YUV stride 错位 | 05 |
| 倒车首帧慢 | 07 |
| 双路录像掉帧/过热 | 08 |
| 夜间画面过暗/噪点 | 09 |
| 相机被占用打不开 | 10 |
| CPU 占用高/发热 | 11 |
| 拍照/预览要加水印 | 13 |
| 实时滤镜/美颜/GL 花屏 | 14、16 |
| 需要 3D LUT 调色 | 15 |
| 不想走 Camera2 / 接 AVB 相机 | 12、`../06_avb_hal/` |
