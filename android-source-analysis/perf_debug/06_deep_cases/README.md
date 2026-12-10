# 深度案例库：从现象到根因的完整取证

> 导航：[总目录](../../README.md) · [性能调试](../README.md) · [← 返回上一层](../README.md)

> **教学模拟声明**：本目录的案例是「自己出题、自己解题」的模拟故障。dumpsys、WinScope、Perfetto 的数值与日志为**构造数据**，用于演示分析过程；命令、字段名、源码路径与行为语义均按 Android 13 / TP1A 基线真实核对。真实项目请以设备实际输出为准。
>
> 源码基线：Android 13 / TP1A，MTK 定制分支。平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 一、这个案例库和 Top10 有什么区别

| 文档 | 定位 | 适合谁 |
|---|---|---|
| `03_jank_cases` / `04_display_cases` | **问题索引 + 面试问答**：每个现象给方向、关键证据、快速判断 | 先建立排查地图 |
| `06_deep_cases` | **完整案例复盘**：从复现、取证、假设、排除到修复、验证 | 要真正学会「怎么破案」 |

Top10 回答「可能是什么」，深度案例回答「这一次到底怎么查出来的」。

## 二、案例索引

| # | 症状 | 目录 | 工具组合 | 关键证据 |
|---|---|---|---|---|
| 01 | 列表滑动卡顿、掉帧 | [列表滑动卡顿](01_scroll_jank/列表滑动卡顿深度案例.md) | Perfetto + gfxinfo + WinScope | 主线程 `onBindViewHolder` 长耗时、RenderThread 排队 |
| 02 | 界面切换/转场不流畅、动画被打断 | [界面切换不流畅](02_transition_jank/界面切换不流畅深度案例.md) | WinScope Transition + Perfetto + ProtoLog | Transition 状态机、`mergeAnimation`、buffer 提交延迟 |
| 03 | 启动黑屏、首帧慢 | [冷启动黑屏](03_black_screen/冷启动黑屏深度案例.md) | Perfetto + dumpsys window/SF + logcat | startingWindow 缺失、App 首次 draw 延迟 |
| 04 | 花屏/绿屏、颜色错、条纹 | [视频层绿屏](04_green_screen/视频层绿屏深度案例.md) | dumpsys SF + HWC 日志 + Perfetto | Layer format/dataspace、HWC 回退、fence |
| 05 | 层级错乱、地图盖状态栏、点击错窗口 | [车载桌面层级错乱](05_layer_misorder/车载桌面层级错乱深度案例.md) | WinScope Layer + SF dump + dumpsys window/input | `setLayer` 越界、touchable region 全屏 |
| 06 | ANR、主线程锁等待 | [ANR主线程锁等待](06_ams_anr/ANR主线程锁等待深度案例.md) | `/data/anr` + dumpsys activity + Perfetto | 主线程锁、Binder 等待、`am_anr` |
| 07 | 覆盖安装失败、签名/版本/会话异常 | [应用覆盖安装失败](07_pkm_install/应用覆盖安装失败深度案例.md) | dumpsys package + logcat + packages.xml | `INSTALL_FAILED_*`、session 状态、签名比较 |
| 08 | 开机循环重启、system_server crash | [开机服务崩溃循环](08_boot_loop/开机服务崩溃循环深度案例.md) | logcat -b all/crash + dmesg + bootstat | init.svc 状态、FATAL 栈、zygote 重启 |
| 09 | 触摸无响应、点击无反应 | [触摸无响应](09_ims_touch/触摸无响应深度案例.md) | dumpsys input + getevent + Perfetto | FocusedWindows/TouchStates、Input ANR |
| 10 | 相机打开失败、倒车影像黑屏 | [相机打开失败](10_camera_open_fail/相机打开失败深度案例.md) | dumpsys media.camera + HAL 日志 + Perfetto | `ERROR_CAMERA_IN_USE`、session/stream 配置 |

> 所有案例均为「教学模拟」：数值/日志为构造，命令、字段、源码路径真实。每个案例都含 WinScope/Perfetto/dumpsys 证据链与 ASCII 时间线。

## 三、从症状选案例

| 你看到的现象 | 先看哪个案例 | 第一刀 |
|---|---|---|
| 滑动列表一卡一卡 | 01 滑动卡顿 | `dumpsys gfxinfo <pkg> framestats` 找超 16.6ms 的帧 |
| 点开新页面卡一下/闪一下 | 02 转场 | WinScope 看 Transition 是否被打断、是否 `mergeAnimation` |
| 点图标后黑屏 1s 才出画面 | 03 黑屏 | `dumpsys window` 看有没有 startingWindow；Perfetto 看首帧 |
| 视频/相机预览绿屏、条纹 | 04 花屏 | `dumpsys SurfaceFlinger` 看 Layer format/dataspace |
| 弹窗被盖、状态栏被盖、点错窗口 | 05 层级 | SF layer 值 + `dumpsys window` touchable region |

## 四、通用取证命令

```bash
# 结构：窗口 + Layer + 输入
adb shell dumpsys window windows > /sdcard/wm.txt
adb shell dumpsys SurfaceFlinger --list > /sdcard/sf_list.txt
adb shell dumpsys SurfaceFlinger > /sdcard/sf.txt
adb shell dumpsys input > /sdcard/input.txt

# 时间：WinScope + Perfetto
adb shell wm tracing start
# 复现
adb shell wm tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope
adb shell perfetto -o /data/misc/perfetto-traces/case.pftrace -t 8s \
  -s gfx sched freq idle wm view binder_driver
adb pull /data/misc/perfetto-traces/case.pftrace

# 日志：ProtoLog + logcat
adb shell wm logging start
adb shell wm logging enable-text WM_DEBUG_WINDOW_MOVEMENT WM_DEBUG_ADD_REMOVE
# 复现
adb shell wm logging stop
adb pull /data/misc/wmtrace/wm_log.winscope
adb logcat -d -v threadtime > /sdcard/logcat.txt
```

## 五、每个深度案例的固定结构

1. **背景与现象**：环境、复现步骤、影响面、先给结论。
2. **证据采集**：命令、时间对齐、工具分工。
3. **WinScope 解析**：Layer 树、Transaction 时间线、关键发现。
4. **Systrace/Perfetto 解析**：轨道、切片、SQL、结论。
5. **dumpsys/日志解析**：字段含义、错误码、缺失证据。
6. **假设与根因**：H1-H4、验证矩阵、根因链、为什么其他修法不够。
7. **修复与验证**：代码/补丁、前后对比、回归清单。
8. **复盘与问答**：误判、预防清单、同类排查表、10 问。

## 六、使用建议

1. **先自己做一遍**：只看「现象」和证据，先写你的假设，再看根因。
2. **对齐时间**：Perfetto 的切片时间要能在 WinScope Transaction 里找到同一时刻。
3. **接受「没有异常」的证据**：例如层级案例里 Perfetto 没有掉帧，这本身就是结论——问题不在性能。
4. **修完复抓**：同一命令、同一场景，对比 before/after，而不是只看「感觉好了」。

## 七、案例目录结构

```text
06_deep_cases/
├── README.md                         本索引
├── 01_scroll_jank/                   列表滑动卡顿
├── 02_transition_jank/               界面切换/动画打断
├── 03_black_screen/                  启动黑屏/首帧慢
├── 04_green_screen/                  花屏/绿屏/颜色错
└── 05_layer_misorder/                层级错乱/点击错窗口
```

## 八、常用术语速查

| 术语 | 一句话解释 | 本目录哪里用到 |
|---|---|---|
| jank | 一帧超过帧预算（60Hz 为 16.6ms） | 01、02 |
| FrameTimeline | 系统给出的每帧起止与 jank 类型 | 01、02 |
| Transaction | SurfaceControl 的属性/层级/父子变更批次 | 02、05 |
| Transition | 窗口/Activity 切换的动画与状态机 | 02 |
| dataspace | buffer 的颜色空间/传输特性 | 04 |
| touchable region | 窗口可接收触摸的区域 | 05 |
| trusted overlay | 系统受信浮层，受系统窗口层级约束 | 05 |

## 九、边界

- 本目录不替代真实设备日志；模拟数据的数值不能作为性能承诺。
- 厂商私有 trace tag、HWC 日志、dumpsys 字段可能随项目不同，需按实际设备确认。
- 新版 Android 的 Transition/工具差异见各体系 `*_version_diff`，本目录以 Android 13 为主。
- 案例里的修复代码是「最小示意」，量产要补异常处理、线程安全、资源释放与灰度开关。
