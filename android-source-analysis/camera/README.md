# Android Camera 体系深度分析（Android 13 / TP1A · MTK 定制分支）

> 导航：[总目录](../README.md) · [← 返回上一层](../README.md)

> 一套面向**车载落地与手机影像扩展**的 Camera 源码分析库：从 App 层 Camera2 / CameraNDK，到 cameraserver、Camera HAL，再到车载 AVB 以太网摄像头接入与手机水印/滤镜管线，全部给真实行号、可照抄代码、验证命令与排错表。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支），路径均相对 AOSP 根目录。行号由基线源码实测 `grep -n` / `sed -n` 取得。
> 联系邮箱：`lzxDchaser@126.com`。
>
> 每个编号专题另附第 9 章「维果茨基 ZPD 学习路径与费曼三轮迭代」：三区定位 + 费曼 3 轮（讲给门外汉 / 讲给同事扛追问 / 讲给面试官并迁移）。

## 一、这个体系解决什么问题

Camera 是车载系统里最容易「看起来能跑、实际上不可交付」的模块：预览能出图不代表首帧够快，能拍照不代表长时间录像不热降频，能同时开两路不代表带宽和 buffer 不打架。本体系按五条线展开：

1. **接口线**：App 层 Camera2、CameraNDK、HAL 层 Provider 三套接口各自能做什么、不能做什么。
2. **数据线**：一帧从 sensor/AVB 到 HAL StreamBuffer，再到 CameraService、BufferQueue、App Surface 的完整路径。
3. **性能线**：CPU 占用、首帧延迟、双路并发、长时间运行的测量与优化方法。
4. **车载线**：倒车影像、DVR 双路、夜视曝光、资源仲裁，以及 AVB 以太网摄像头的 HAL/App 两种接入方案。
5. **影像线**：水印、滤镜、美颜、HDR/夜景的落点选择与性能边界，覆盖手机与车机共用的后处理管线。

## 二、知识体系地图

```mermaid
graph LR
    APP["App 层 Camera2 或 CameraNDK"]
    CS["cameraserver 与 CameraService"]
    PM["CameraProviderManager"]
    HAL["Camera HAL Provider HIDL 或 AIDL"]
    DEV["驱动与 ISP 或 AVB 协议栈"]
    APP --> CS --> PM --> HAL --> DEV
    HAL -->|StreamBuffer 与 fence| CS
    CS -->|BufferQueue| APP
```

一句话链路：**App 下发 CaptureRequest → CameraService 校验并转成 HAL 请求 → HAL 填 StreamBuffer 并回 CaptureResult → CameraService 把 buffer 还给 App 的 Surface/ImageReader**。

## 三、目录速查

| 目录 | 内容 | 入口 |
|---|---|---|
| `01_architecture/` | 五层架构、cameraserver 启动、相机枚举与 open 链路 | [Camera系统架构与启动](01_architecture/Camera系统架构与启动.md) |
| `02_camera2_app/` | App 层 Camera2 完整接入：open、session、request、ImageReader | [Camera2应用层接入](02_camera2_app/Camera2应用层接入.md) |
| `03_camera_service/` | CameraService 连接、权限、仲裁、ProviderManager | [CameraService与相机服务](03_camera_service/CameraService与相机服务.md) |
| `04_camera_hal/` | HAL3 契约、HIDL 2.6 与 AIDL、厂商 Provider 接入 | [CameraHAL3与Provider接入](04_camera_hal/CameraHAL3与Provider接入.md) |
| `05_camera_ndk/` | CameraNDK 全套接口与 C++ 实战 | [CameraNDK原生接入](05_camera_ndk/CameraNDK原生接入.md) |
| `06_avb_hal/` | 车载 AVB 摄像头：HAL 层 Provider 与 App 层直连两条路 | [车载AVB摄像头接入](06_avb_hal/车载AVB摄像头接入.md) |
| `07_dataflow/` | StreamBuffer、BufferQueue、fence、零拷贝 | [数据流与Buffer管理](07_dataflow/数据流与Buffer管理.md) |
| `08_performance/` | CPU 占用、首帧延迟、双路并发的测量与优化 | [Camera框架CPU占用优化](08_performance/Camera框架CPU占用优化.md) |
| `09_customization/` | 车载 Camera 深度定制 Top10 与切入点地图 | [Camera深度定制实战](09_customization/Camera深度定制实战.md) |
| `10_multicam_concurrency/` | 多摄、并发流、资源仲裁 | [多摄与并发资源仲裁](10_multicam_concurrency/多摄与并发资源仲裁.md) |
| `11_mobile_imaging/` | 手机影像特色：水印、滤镜、美颜、HDR/夜景的落点 | [手机影像特色能力与水印滤镜](11_mobile_imaging/手机影像特色能力与水印滤镜.md) |
| `12_portrait_bokeh/` | 人像虚化：CameraExtension BOKEH、深度、单摄/双摄边界 | [人像虚化专题](12_portrait_bokeh/人像虚化专题.md) |
| `13_night_multiframe/` | 多帧夜景：NIGHT/HDR、多帧对齐与融合 | [多帧夜景专题](13_night_multiframe/多帧夜景专题.md) |
| `14_lut/` | 3D LUT：.cube、2D 平铺与 3D 纹理 | [3D LUT滤镜专题](14_lut/3D_LUT滤镜专题.md) |
| `15_beauty_shader/` | 美颜 shader：磨皮、肤色掩码、采样预算 | [美颜Shader性能专题](15_beauty_shader/美颜Shader性能专题.md) |
| `16_hal_buffer_manager/` | HAL buffer manager、bufferId、超时与泄漏 | [HAL Buffer管理与bufferId](16_hal_buffer_manager/HAL_Buffer管理与bufferId.md) |
| `17_camera_bringup/` | HAL bring-up、metadata、流组合、vendor tag、CTS/VTS | [Camera_HAL_bringup与新芯片接入](17_camera_bringup/Camera_HAL_bringup与新芯片接入.md) |
| `18_camera_security/` | 权限、AppOps、隐私、SELinux、secure camera | [Camera权限隐私与安全](18_camera_security/Camera权限隐私与安全.md) |
| `19_advanced_session/` | SessionConfiguration、reprocess、offline、多分辨率 | [Camera高级会话与输出](19_advanced_session/Camera高级会话与输出.md) |
| `20_troubleshooting/` | 症状到根因的故障树与命令 | [Camera故障树与排障手册](20_troubleshooting/Camera故障树与排障手册.md) |
| `21_glossary/` | 术语、版本演进、学习地图 | [Camera术语版本演进与学习地图](21_glossary/Camera术语版本演进与学习地图.md) |
| `22_version_diff/` | Android 14/15/16 Camera 差异、优点与源码位置 | [Camera版本演进与Android14-16差异](22_version_diff/Camera版本演进与Android14-16差异.md) |
| `23_debugging/` | dumpsys media.camera、HAL 日志、buffer/fence 调试 | [Camera调试手册](23_debugging/Camera调试手册.md) |
| `demos/` | 10 篇车载高频场景 Demo + 2 篇专项 Demo + 2 篇手机影像 Demo | [Demo 库](demos/README.md) |
| `reading/` | 8 篇源码陪读路线，每篇含全景时序图与每 Stage 局部时序图 | [陪读专区](reading/README.md) |

## 四、三条学习路线

### 路线一：新手打基础

| 顺序 | 文档 | 先建立什么认知 |
|---|---|---|
| 1 | 01 架构与启动 | 五层各自负责什么，一帧经过哪些进程 |
| 2 | 02 Camera2 接入 | App 层最小可用链路 |
| 3 | 03 CameraService | 相机为什么会被占用、被抢占 |
| 4 | 04 HAL 与 Provider | HAL3 的请求/结果契约 |

### 路线二：车载专项

| 顺序 | 文档 | 解决什么问题 |
|---|---|---|
| 1 | 06 AVB 接入 | 以太网摄像头怎么进 Android 相机栈，或者怎么绕过 |
| 2 | 07 数据流与 Buffer | 延迟、掉帧、花屏、buffer 泄漏 |
| 3 | 08 CPU 占用优化 | 预览/录像时 CPU 飙高的定位与优化 |
| 4 | 10 多摄与并发 | 倒车 + DVR 同时开相机的资源仲裁 |

### 路线三：照着改

先看 `09_customization` 的切入点地图与 10 个案例，再进 `demos/` 找对应完整代码。每个 Demo 都有功能开关、编译命令、验证命令和回退方案。

### 路线四：手机影像

| 顺序 | 文档 | 解决什么问题 |
|---|---|---|
| 1 | 11 手机影像特色能力 | 水印/滤镜/美颜/HDR 分别该放 App、GL 还是 HAL |
| 2 | 13 水印 Demo | 拍照落盘水印与预览 Overlay |
| 3 | 14 实时滤镜 Demo | SurfaceTexture + GLES shader 零拷贝滤镜 |
| 4 | 14 / 15 专题 | 3D LUT 文件解析与美颜 shader 性能预算 |
| 5 | 15 / 16 Demo | LUT 与美颜的完整可编译实现 |

### 路线五：HAL 与排障

| 顺序 | 文档 | 解决什么问题 |
|---|---|---|
| 1 | 16 HAL Buffer 管理 | HAL 自管理 buffer、bufferId、超时/泄漏 |
| 2 | 17 HAL bring-up | 新芯片/sensor/metadata/流组合/CTS |
| 3 | 18 权限与安全 | 权限/AppOps/隐私/SELinux/secure camera |
| 4 | 20 故障树 | 黑屏、打不开、掉帧、发热、HAL crash |

## 五、Demo 库（10 + 2 + 4）

| # | Demo | 场景 |
|---|---|---|
| 01 | [预览](demos/01_preview/预览完整Demo.md) | Camera2 + SurfaceView/TextureView |
| 02 | [拍照](demos/02_capture/拍照完整Demo.md) | JPEG ImageReader、连续拍照 |
| 03 | [录像](demos/03_record/录像完整Demo.md) | MediaRecorder 与 MediaCodec 两条路 |
| 04 | [多摄切换](demos/04_switch/多摄切换Demo.md) | 前后摄/逻辑多摄切换 |
| 05 | [YUV 取帧](demos/05_yuv/YUV取帧Demo.md) | YUV_420_888 与 stride 处理 |
| 06 | [硬编码](demos/06_encode/硬编码码流Demo.md) | MediaCodec Surface 输入 |
| 07 | [倒车影像](demos/07_reversing/倒车影像低延迟Demo.md) | 首帧延迟与快速启动 |
| 08 | [DVR 双路](demos/08_dvr_dual/DVR双路录像Demo.md) | 双相机并发录像 |
| 09 | [夜视曝光](demos/09_ae_night/夜视与曝光控制Demo.md) | AE/AWB/曝光手动控制 |
| 10 | [资源仲裁](demos/10_arbitration/相机资源仲裁Demo.md) | 占用、抢占、torch 冲突 |
| 11 | [CPU 优化](demos/11_cpu_opt/Camera框架CPU占用优化Demo.md) | **专项**：测量 + 优化 |
| 12 | [绕过 Camera2](demos/12_bypass_camera2/绕过Camera2取流Demo.md) | **专项**：CameraNDK 与 AVB HAL 取流 |
| 13 | [水印](demos/13_watermark/水印完整Demo.md) | **手机影像**：拍照与预览水印、EXIF 方向 |
| 14 | [实时滤镜](demos/14_filter/实时滤镜Demo.md) | **手机影像**：SurfaceTexture + GLES shader |
| 15 | [LUT 滤镜](demos/15_lut/LUT滤镜Demo.md) | **手机影像**：.cube 解析 + 3D LUT |
| 16 | [美颜 Shader](demos/16_beauty/美颜ShaderDemo.md) | **手机影像**：磨皮 + 肤色掩码 |

## 六、关于 AVB 接入的口径

本基线源码树中**没有内置 AVB Camera HAL 实现**，`hardware/interfaces/camera` 下也没有 AVB provider。`06_avb_hal/` 与 Demo 12 里讲的是**按标准 Camera HAL 契约落地 AVB 摄像头**的方案设计：

- HAL 层：实现 `ICameraProvider` / `ICameraDevice` / `ICameraDeviceSession`，把 AVB 帧填进 `StreamBuffer`，框架侧仍按普通相机枚举。
- App 层：私有 AIDL 服务或 JNI 直连 AVB 协议栈，自己渲染/编码，不经过 CameraService。
- CameraNDK：只是把 Camera2 的调用换成 C 接口，**仍然经过 CameraService 与 HAL**，不等于绕过框架。

AVB/TSN、AVTP、AAF/MJPEG 的协议细节与芯片相关，文档中凡涉及厂商协议栈的地方都会标注「需按芯片/协议栈手册核实」，不冒充源码事实。

## 七、文档规范

所有文档遵循 [`../_SPEC.md`](../_SPEC.md)：代码片段标真实行号；专题 8 章；Demo 10 章；Mermaid 节点标签禁用 `()[]{}<>;#` 与引号；换行 LF；与社区 AOSP 的差异在「本基线差异」中显式标注。

## 八、当前完成度

| 项 | 状态 |
|---|---|
| 23 篇专题（01-23） | ✅ 完成 |
| 10 篇车载高频 Demo | ✅ 完成 |
| 2 篇专项 Demo（CPU 优化 / 绕过 Camera2） | ✅ 完成 |
| 2 篇手机影像 Demo（水印 / 实时滤镜） | ✅ 完成 |
| 2 篇手机影像进阶 Demo（LUT / 美颜） | ✅ 完成 |
| 8 篇源码陪读 | ✅ 完成 |
| 行号与链接校验 | ✅ 完成（见 .workbuddy 工作日志） |

> 全体系共 **48 篇 / 23,890 行**（21 专题 + 16 Demo + 8 陪读 + 3 README）；统计数字以仓库实际文件为准，本 README 不含内网环境信息。

> 深度案例：10 个从发现、取证（WinScope/Systrace/Perfetto/dumpsys）到修复的完整故障复盘见 [perf_debug 深度案例库](../perf_debug/06_deep_cases/README.md)。
