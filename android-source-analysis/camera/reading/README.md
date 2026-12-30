# Camera 源码陪读专区

> 导航：[总目录](../../README.md) · [Camera](../README.md) · [← 返回上一层](../README.md)

> 陪读文档不是专题的缩写，而是「下一步打开哪个文件、看哪几行、带着什么问题看、看完怎么自测」的读码路线。
>
> 源码基线：Android 13 / TP1A（MTK 定制分支）。所有行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
>
> 每篇陪读均配 1 张全景时序图（Stage 1 之前，覆盖全文主线）+ 每个 Stage 1 张局部时序图；「动手验证」类 Stage 画验证流程。

## 一、陪读清单

| # | 陪读 | 对应专题 | 预计时长 | 入口 |
|---|---|---|---|---|
| 01 | 打开相机 | 02 Camera2 接入 | 40 分钟 | [打开相机陪读](01_camera2_open/打开相机陪读.md) |
| 02 | 创建会话与请求 | 02 / 04 | 50 分钟 | [创建会话与请求陪读](02_session/创建会话与请求陪读.md) |
| 03 | CameraService 连接 | 03 相机服务 | 45 分钟 | [CameraService连接陪读](03_camera_service/CameraService连接陪读.md) |
| 04 | Camera3Device 请求下发 | 03 / 04 | 60 分钟 | [Camera3Device请求下发陪读](04_camera3device/Camera3Device请求下发陪读.md) |
| 05 | Camera HAL Provider | 04 HAL 与 Provider | 50 分钟 | [CameraHALProvider陪读](05_hal_provider/CameraHALProvider陪读.md) |
| 06 | CameraNDK | 05 CameraNDK | 40 分钟 | [CameraNDK陪读](06_ndk/CameraNDK陪读.md) |
| 07 | ImageReader 与 Buffer | 07 数据流 | 45 分钟 | [ImageReader与Buffer陪读](07_buffer/ImageReader与Buffer陪读.md) |
| 08 | AVB 摄像头接入 | 06 AVB 接入 | 30 分钟 | [AVB摄像头接入陪读](08_avb/AVB摄像头接入陪读.md) |

## 二、建议顺序

1. **先跑通再读码**：先跑 `demos/01_preview`，确认设备能出图，再进陪读 01。
2. **按进程分层读**：App 进程（01、02）→ cameraserver（03、04）→ HAL 进程（05）→ 数据面（07）。
3. **专项按需**：只做 NDK 的读 06；要接 AVB 相机的读 08。
4. **每篇读完做自测题**：答不出来就回到对应 Stage 重读，不要跳。

## 三、读码纪律

- 行号只对本基线负责；社区 AOSP 会有偏移，先确认版本。
- 遇到 `hidl` 与 `aidl` 两套目录并存时，先确认设备 manifest 声明的是哪一套，再决定读哪条链。
- AVB 相关内容没有现成源码可读，陪读 08 读的是「标准 HAL 契约」，不是「AVB 实现」。
