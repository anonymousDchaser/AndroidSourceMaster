# Demo 03：多屏异显深度版（DMS 到 HWC 的全链路 + 车机三屏配置）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：AOSP 源码根目录（Android 13 / TP1A，含 MTK 补丁）
> 核心文件：`LogicalDisplayMapper.java`、`LogicalDisplay.java`、`RootWindowContainer.java`、`DisplayAreaPolicy.java`、`SurfaceFlinger.cpp`、`HWComposer.cpp`、`HWC2.cpp`
> 一句话：多屏异显不是「多开一个窗口」，而是「DisplayManager 分配 displayId 与 layerStack → WMS 为每屏建一棵 DisplayArea 树 → SF 为每屏跑一遍合成 → HWC 逐屏 validate/present」，四段任何一段错位，表现都是黑屏或串屏。

---

## 一、场景与需求

### 1.1 车机三屏

| 屏 | 角色 | 内容 | 关键指标 |
|---|---|---|---|
| 中控 | 主交互 | 导航、音乐、设置 | 60 Hz，触摸优先 |
| 仪表 | 功能安全 | 车速、转速、ADAS | 稳定 30-60 Hz，不允许卡顿 |
| 副驾 | 娱乐 | 视频、游戏 | 可独立刷新率，可触摸 |

三屏内容完全独立，且**仪表不能被中控拖慢**。

### 1.2 手机 + 外接屏

- HDMI/DP 投屏：手机主屏 + 外接 4K 屏，外接屏可显示桌面模式；
- 折叠屏展开：一块物理屏切成两个逻辑显示区；
- 无线投屏：VirtualDisplay + 编码器（见 Demo 02）。

### 1.3 DVR 多路

- 多路摄像头预览各占一个 Display 或一个通道；
- 回放界面在中控，预览在副屏；
- 要求每路独立分辨率与帧率。

### 1.4 痛点

| 痛点 | 表现 | 根因 |
|---|---|---|
| 应用跑错屏 | 启动后仍在主屏 | 未指定 launchDisplayId，或私有屏权限不足 |
| 系统 UI 串屏 | 状态栏出现在仪表 | DisplayAreaPolicy 默认给所有可信屏加装饰 |
| 触摸跟错屏 | 点副屏，事件进主屏 | Input viewport 与 displayId 未对齐 |
| 异显卡顿 | 开副屏后主屏掉帧 | SF 单线程顺序合成所有 Display |
| 副屏黑屏 | 有 Display 无画面 | HWC 未上报模式，或 layerStack 没内容 |
| 热插拔崩溃 | 拔屏后 system_server 重启 | 未处理 DisplayContent 移除与资源释放 |

### 1.5 验收指标

| 指标 | 目标 | 口径 |
|---|---|---|
| 每屏帧率 | 中控 60、仪表 ≥ 30 | `--latency` 按层统计 |
| 跨屏启动成功率 | 100% | 连续启动 100 次全部落在目标屏 |
| 触摸正确率 | 100% | 每屏点击 50 次，命中该屏窗口 |
| HWC 合成率 | ≥ 90% 层走 DEVICE | `--comp-displays` 统计 |
| 主屏掉帧增量 | < 0.5% | 开/关副屏对比 `--frametimeline` |
| 热插拔恢复 | < 2 s | 拔插 HDMI 后画面恢复时间 |
| 待机功耗增量 | < 5 mA | 副屏熄屏后对比 |

---

## 二、AOSP 原生实现全景

### 2.1 全链路

```mermaid
graph TD
    HAL["Display HAL 上报物理屏"] --> DMS["DisplayManagerService"]
    DMS --> LDM["LogicalDisplayMapper 分配 displayId"]
    LDM --> LD["LogicalDisplay 持有 layerStack"]
    LD --> WMS["WMS onDisplayAdded"]
    WMS --> DC["DisplayContent 建树"]
    DC --> POLICY["DisplayAreaPolicy 生成层级"]
    POLICY --> SF["SurfaceFlinger mDisplays"]
    LD -->|setLayerStack| SF
    SF --> COMP["composite 逐屏合成"]
    COMP --> HWC["HWC validate 与 present"]
```

**点评**：图里有两条并行的「同一件事」：DisplayManager 认为「这块屏的 layerStack 是 N」，SF 认为「这个 DisplayDevice 只接受 layerStack N 的层」。两边靠 `setLayerStack` 对齐。任何一边错，就是黑屏或串屏。

### 2.2 displayId 与 layerStack 的绑定

```java
// frameworks/base/services/core/java/com/android/server/display/LogicalDisplay.java:519-528
    public void configureDisplayLocked(SurfaceControl.Transaction t,
            DisplayDevice device,
            boolean isBlanked) {
        // Set the layer stack.
        device.setLayerStackLocked(t, isBlanked ? BLANK_LAYER_STACK : mLayerStack);
        // Also inform whether the device is the same one sent to inputflinger for its layerstack.
        // TODO(b/188914255): Remove once input can dispatch against device vs layerstack.
        device.setDisplayFlagsLocked(t,
                device.getDisplayDeviceInfoLocked().touch != TOUCH_NONE
                        ? SurfaceControl.DISPLAY_RECEIVES_INPUT : 0);
```

**这段在干什么**：把逻辑显示持有的 `mLayerStack` 写进 DisplayDevice 的 `SurfaceControl.setDisplayLayerStack`，同时告诉 Input 这块屏是否接收输入。

**为什么这么设计**：layerStack 是 SF 侧的唯一归属标识，displayId 是 Java 侧的标识。两者在 AOSP 里目前是 1:1（`LogicalDisplayMapper.assignLayerStackLocked` 直接 `return displayId`，行 1028-1032），但接口上分开，是为了将来支持「一屏多显示区」。

**坑**：

1. `isBlanked` 时写 `BLANK_LAYER_STACK`，所有层都不匹配，屏自然黑掉——这是官方的「熄屏」实现，不是关电源。
2. `DISPLAY_RECEIVES_INPUT` 只在 `touch != TOUCH_NONE` 时设置，虚拟屏默认不带。
3. 这段在 `SurfaceControl.Transaction` 里，必须随事务提交才生效。

### 2.3 WMS 侧：监听与建树

WMS 启动时，`RootWindowContainer.setWindowManager`（`RootWindowContainer.java:1308-1323`）会注册 `DisplayManager.DisplayListener`（类声明在行 170 实现该接口），然后对当前已有显示各建一个 `DisplayContent`：一个 displayId 一棵树，开机先全量枚举，之后靠 `onDisplayAdded/Removed/Changed` 增量维护。

热插拔回调：

```java
// frameworks/base/services/core/java/com/android/server/wm/RootWindowContainer.java:2481-2497
    @Override
    public void onDisplayAdded(int displayId) {
        if (DEBUG_ROOT_TASK) Slog.v(TAG, "Display added displayId=" + displayId);
        synchronized (mService.mGlobalLock) {
            final DisplayContent display = getDisplayContentOrCreate(displayId);
            if (display == null) {
                return;
            }
            // Do not start home before booting, or it may accidentally finish booting before it
            // starts. Instead, we expect home activities to be launched when the system is ready
            // (ActivityManagerService#systemReady).
            if (mService.isBooted() || mService.isBooting()) {
                startSystemDecorations(display);
            }
            // Drop any cached DisplayInfos associated with this display id - the values are now
            // out of date given this display added event.
            mWmService.mPossibleDisplayInfoMapper.removePossibleDisplayInfos(displayId);
        }
    }
```

**这段在干什么**：新屏加入时创建 DisplayContent，并在系统已启动后拉起 SystemUI 装饰（状态栏/导航栏/Home）。

**坑**：`startSystemDecorations` 是「串屏」的根源——副屏也会被拉起一套 SystemUI。车机/仪表必须通过 `DisplayAreaPolicy` 或 `DisplayDeviceInfo` 的 flags 限制（见第三章）。

### 2.4 DisplayAreaPolicy：每屏一棵层级树

```java
// frameworks/base/services/core/java/com/android/server/wm/DisplayAreaPolicy.java:95-118
    static final class DefaultProvider implements DisplayAreaPolicy.Provider {
        @Override
        public DisplayAreaPolicy instantiate(WindowManagerService wmService,
                DisplayContent content, RootDisplayArea root,
                DisplayArea.Tokens imeContainer) {
            final TaskDisplayArea defaultTaskDisplayArea = new TaskDisplayArea(content, wmService,
                    "DefaultTaskDisplayArea", FEATURE_DEFAULT_TASK_CONTAINER);
            final List<TaskDisplayArea> tdaList = new ArrayList<>();
            tdaList.add(defaultTaskDisplayArea);

            // Define the features that will be supported under the root of the whole logical
            // display. The policy will build the DisplayArea hierarchy based on this.
            final HierarchyBuilder rootHierarchy = new HierarchyBuilder(root);
            // Set the essential containers (even if the display doesn't support IME).
            rootHierarchy.setImeContainer(imeContainer).setTaskDisplayAreas(tdaList);
            if (content.isTrusted()) {
                // Only trusted display can have system decorations.
                configureTrustedHierarchyBuilder(rootHierarchy, wmService, content);
            }

            // Instantiate the policy with the hierarchy defined above. This will create and attach
            // all the necessary DisplayAreas to the root.
            return new DisplayAreaPolicyBuilder().setRootHierarchy(rootHierarchy).build(wmService);
        }
```

**这段在干什么**：为每个 DisplayContent 生成一棵 DisplayArea 树：根 → 若干 Feature 区（放大、挖孔、单手、全屏放大、IME 占位）→ 默认 TaskDisplayArea。

**为什么这么设计**：层级不是硬编码的，而是「按 Feature 声明区间」构建。每个 Feature 用 `upTo/all/except` 描述自己接管哪些 window type，构建器据此切分 Z 序。这样厂商可以插入自己的 Feature（`FEATURE_VENDOR_FIRST = 10001`，`DisplayAreaOrganizer.java:122`）而不改 AOSP 逻辑。

**坑**：

1. `content.isTrusted()` 才加系统装饰（行 110-113）。不可信屏（部分虚拟屏）没有状态栏，这是有意的。
2. `DefaultProvider` 由 `config_deviceSpecificDisplayAreaPolicyProvider` 指定（`DisplayAreaPolicy.java:184`），车机应在这里替换成自己的 Provider，而不是改 AOSP 默认实现。
3. 一个 DisplayContent 只有一棵树，所有窗口按类型落进不同 Feature 区；「把某个应用放到最上层」本质是给它一个更高的区，而不是改 layer。

### 2.5 窗口怎么归属到指定 Display

三条路径，按可靠性从低到高：

| 路径 | 入口 | 可靠性 | 适用 |
|---|---|---|---|
| 应用自觉 | `ActivityOptions.setLaunchDisplayId`（`ActivityOptions.java:1566`） | 依赖 App | 自家 App、系统 App |
| 系统迁移 | `IActivityTaskManager.moveRootTaskToDisplay`（aidl 行 201） | 高 | 已运行 Task 强制换屏 |
| 策略固化 | 定制 `DisplayAreaPolicy` / 启动时改写 options | 最高 | 车机固定角色 |

`setLaunchDisplayId` 的解析在 `RootWindowContainer.java:2824-2836`：先看 `getLaunchTaskDisplayArea` 的 token，没有 token 才读 `launchDisplayId`，再取该 DisplayContent 的默认 TDA。

**要点**：`launchDisplayId` 最终只是「取该 DisplayContent 的默认 TDA」。所以跨屏启动 = 把 Task 挂到另一棵树的默认 TDA 下；如果目标屏没有默认 TDA（极少数定制），启动会失败并回退。

### 2.6 SF 侧：逐屏合成

```java
// frameworks/native/services/surfaceflinger/SurfaceFlinger.cpp:2645-2661
#ifdef MTK_SF_HWC_VDS_SUPPORT
    // process virtual display first to reduce latency
    for (const auto& [_, display] : displays) {
        if (display->isVirtual()) {
            refreshArgs.outputs.push_back(display->getCompositionDisplay());
        }
    }
    for (const auto& [_, display] : displays) {
        if (!display->isVirtual()) {
            refreshArgs.outputs.push_back(display->getCompositionDisplay());
        }
    }
#else
    for (const auto& [_, display] : displays) {
        refreshArgs.outputs.push_back(display->getCompositionDisplay());
    }
#endif
```

**这段在干什么**：`composite` 把所有 DisplayDevice 的 CompositionDisplay 收进 `refreshArgs.outputs`，随后 CompositionEngine 对每个 output 各跑一遍 prepare/present。

**为什么这么设计**：一次 VSync 内要把所有屏都刷完，所以放在同一个 SF 主线程循环里。好处是全局一致（同一帧时间戳），坏处是**一个屏慢会拖所有屏**。

**关键认知**：本基线带 MTK 补丁，把虚拟屏排到物理屏前面，目的是降低投屏/录屏的端到端延迟。AOSP 原生没有这个重排（`#else` 分支）。这说明「多屏互相影响」是真实存在的问题，厂商是用排序来缓解，不是消除。

**坑**：不要以为「每个 DisplayDevice 独立」就等于「独立线程」。AOSP 的合成是单线程顺序执行，HWC `presentDisplay` 阻塞会直接推迟下一块屏。车机要真隔离，需要 per-display 合成线程或 HWC 侧并行，属于平台级改造。

### 2.7 HWC 侧：每屏一套状态

```cpp
// frameworks/native/services/surfaceflinger/DisplayHardware/HWComposer.cpp:372-392
void HWComposer::setVsyncEnabled(PhysicalDisplayId displayId, hal::Vsync enabled) {
    RETURN_IF_INVALID_DISPLAY(displayId);
    auto& displayData = mDisplayData[displayId];

    // NOTE: we use our own internal lock here because we have to call
    // into the HWC with the lock held, and we want to make sure
    // that even if HWC blocks (which it shouldn't), it won't
    // affect other threads.
    std::lock_guard lock(displayData.vsyncEnabledLock);
    if (enabled == displayData.vsyncEnabled) {
        return;
    }

    ATRACE_CALL();
    auto error = displayData.hwcDisplay->setVsyncEnabled(enabled);
    RETURN_IF_HWC_ERROR(error, displayId);

    displayData.vsyncEnabled = enabled;

    const auto tag = "HW_VSYNC_ON_" + to_string(displayId);
    ATRACE_INT(tag.c_str(), enabled == hal::Vsync::ENABLE ? 1 : 0);
```

**这段在干什么**：按物理 displayId 从 `mDisplayData` 取该屏的 HWC 句柄，设 VSync 开关，并用**每屏一把锁**保护。

**为什么这么设计**：HWC 调用可能阻塞，如果全局一把锁，一个屏卡住会锁死所有屏。每屏一把 `vsyncEnabledLock` 是最小隔离。

**坑**：`RETURN_IF_INVALID_DISPLAY` 会在 displayId 无效时静默返回；热插拔竞态下可能出现「设了但没生效」，需要靠 `--displays` 复核。

合成三步在 HWC2 层：`validateDisplay`（`HWC2.cpp:543`）→ 取 `getChangedCompositionTypes`（行 161）→ `presentDisplay`（行 417）。每块物理屏都要各走一遍。

### 2.8 从插屏到出图

```mermaid
sequenceDiagram
    participant HAL as DisplayHAL
    participant DMS as DisplayManagerService
    participant WMS as WMS
    participant SF as SurfaceFlinger
    participant HWC as HWC
    HAL->>DMS: 热插拔事件 带 EDID 与模式
    DMS->>DMS: 建 DisplayDevice 与 LogicalDisplay
    DMS->>WMS: onDisplayAdded
    WMS->>WMS: 建 DisplayContent 与 DisplayArea 树
    DMS->>SF: setDisplayLayerStack
    SF->>SF: processDisplayAdded 建 DisplayDevice
    SF->>HWC: validateDisplay
    HWC-->>SF: 合成方式与变更层
    SF->>HWC: presentDisplay
```

---

## 三、原生能力边界

### 3.1 能做

| 能力 | 依据 |
|---|---|
| 多物理屏各自 displayId/layerStack | `LogicalDisplay.java:523`、`LogicalDisplayMapper.java:1028` |
| 每屏独立 DisplayArea 树 | `DisplayAreaPolicy.java:95-118` |
| 应用跨屏启动 | `ActivityOptions.java:1566` + `RootWindowContainer.java:2829` |
| 已运行 Task 换屏 | `ActivityTaskManagerService.java:2979` |
| 每屏独立 VSync 开关 | `HWComposer.cpp:372` |
| 厂商自定义层级 | `FEATURE_VENDOR_FIRST = 10001` |

### 3.2 做不到，以及为什么

| 做不到 | 源码依据 | 原因 |
|---|---|---|
| 真正的「每屏独立合成线程」 | `SurfaceFlinger.cpp:2645-2661` 单循环 | 所有 output 在同一个 composite 调用里顺序处理 |
| 副屏默认不带系统 UI 的精细控制 | `RootWindowContainer.java:2492` 直接 `startSystemDecorations` | 是否可信由 `DisplayDeviceInfo` 决定，粒度粗 |
| 无限制加物理屏 | HWC 能力与面板驱动 | SF 只是消费者，屏数由 HAL 与硬件决定 |
| 触摸自动跟屏 | `VirtualDisplayAdapter.java:467` 默认 TOUCH_NONE；物理屏靠 Input viewport | 需要 Input 子系统按 displayId 路由 |
| 应用无感知地强制换屏 | 需 `INTERNAL_SYSTEM_WINDOW` 权限 | 普通 App 只能对自己启动的 Activity 指定 display |
| 跨屏动画一致性 | 各 Display 独立 VSync/刷新率 | 没有全局帧同步机制 |

### 3.3 边界的正当性

「单线程合成所有屏」不是实现偷懒，而是为了保证**同一帧内所有屏看到同一个系统状态**。如果每屏一个线程，转屏、动画、截屏都会出现「不同屏不同帧」的一致性问题。厂商的折中是「排序 + 局部并行」，而不是彻底拆线程。

---

## 四、定制方案设计与选型

### 4.1 方案 A：应用自觉指定 displayId

系统 App/自家 App 在 `ActivityOptions` 里设 `setLaunchDisplayId`。

- 优点：零系统改动、官方支持；
- 缺点：依赖每个 App 配合，第三方应用无法强制。

### 4.2 方案 B：系统强制路由（推荐）

系统服务维护「包名 → displayId」策略，启动后或运行中调用 `moveRootTaskToDisplay` 迁移 Task。

- 优点：不依赖 App；可运营、可配置；
- 缺点：需要系统权限；迁移瞬间有重建/闪烁。

### 4.3 方案 C：定制 DisplayAreaPolicy（车机首选）

按屏类型定制层级树：仪表屏不给 SystemUI、副驾屏加独立 TDA、主屏保留完整装饰。

- 优点：从根上解决串屏，最稳定；
- 缺点：改动大，影响所有窗口，升级成本高。

### 4.4 对比

| 维度 | A 应用自觉 | B 系统强制 | C 策略定制 |
|---|---|---|---|
| 改动量 | 0 | 中（服务 + 权限） | 大（Policy + 配置） |
| 风险 | 低 | 中（迁移闪烁） | 高（全局层级） |
| 兼容性 | 好 | 好 | 差（随 AOSP 升级） |
| 覆盖率 | 仅配合的 App | 全部 | 全部 |
| 车机适用 | 辅助 | 主力 | 座舱固定角色 |
| 可回退 | 改 App | 属性开关 | 回滚 Policy |

### 4.5 选定架构（B + C）

```mermaid
graph TD
    CFG["属性 persist.sys.sf.demo.display.map"] --> SVC["MultiDisplayService"]
    SVC --> ATM["ActivityTaskManager moveRootTaskToDisplay"]
    CFG --> WMS["DisplayRoutingController"]
    WMS --> POLICY["VendorDisplayAreaPolicy"]
    POLICY --> MAIN["主屏 完整装饰"]
    POLICY --> CLUSTER["仪表 无装饰 固定 TDA"]
    POLICY --> PASS["副驾 独立 TDA"]
```

**分工**：C 负责「屏的角色与层级」，B 负责「某个包该去哪个屏」。两者用同一份配置，避免策略分裂。

### 4.6 影响面

| 模块 | 影响 | 验证 |
|---|---|---|
| DisplayManagerService | 无（只读 display 列表） | `dumpsys display` |
| WMS | 多一套路由与层级规则 | 启动、转屏、分屏回归 |
| SF | 无新增，仅 layerStack 分配变化 | `--displays` |
| Input | 跨屏迁移后焦点与 viewport 变化 | 每屏点击测试 |
| SystemUI | 副屏是否起装饰 | 目视 + `dumpsys window` |
| 功耗 | 多屏常亮 | 待机电流 |

---

## 五、完整实现

### 5.1 属性开关

| 属性 | 默认 | 作用 |
|---|---|---|
| `persist.sys.sf.demo.display.route` | false | 强制路由总开关 |
| `persist.sys.sf.demo.display.map` | 空 | 形如 `pkg:displayId,pkg:displayId` |
| `persist.sys.sf.demo.display.cluster` | 1 | 仪表屏 displayId |
| `persist.sys.sf.demo.display.passenger` | 2 | 副驾屏 displayId |
| `persist.sys.sf.demo.display.nodecor` | true | 副屏是否禁用系统装饰 |

### 5.2 多屏监听与路由服务

放系统 App（platform 签名），或 system_server 内服务。

```java
package com.demo.multidisplay;

import android.app.ActivityOptions;
import android.app.ActivityTaskManager;
import android.app.IActivityTaskManager;
import android.content.Context;
import android.content.Intent;
import android.hardware.display.DisplayManager;
import android.os.Handler;
import android.os.Looper;
import android.os.RemoteException;
import android.os.SystemProperties;
import android.os.UserHandle;
import android.util.Log;
import android.view.Display;

import java.util.HashMap;
import java.util.Map;

/** 监听多屏插拔，并按包名策略把应用路由到指定 Display。 */
public final class MultiDisplayService {
    private static final String TAG = "MultiDisplay";
    private static final String PROP_ROUTE = "persist.sys.sf.demo.display.route";
    private static final String PROP_MAP = "persist.sys.sf.demo.display.map";

    private final Context mContext;
    private final DisplayManager mDm;
    private final Map<String, Integer> mPolicy = new HashMap<>();

    public MultiDisplayService(Context context) {
        mContext = context;
        mDm = context.getSystemService(DisplayManager.class);
    }

    public void start() {
        reloadPolicy();
        mDm.registerDisplayListener(new DisplayManager.DisplayListener() {
            @Override
            public void onDisplayAdded(int displayId) {
                final Display d = mDm.getDisplay(displayId);
                if (d != null) {
                    Log.i(TAG, "added id=" + displayId + " name=" + d.getName()
                            + " state=" + d.getState() + " flags=" + d.getFlags());
                }
            }

            @Override
            public void onDisplayRemoved(int displayId) {
                Log.i(TAG, "removed id=" + displayId);
            }

            @Override
            public void onDisplayChanged(int displayId) {
                Log.i(TAG, "changed id=" + displayId);
            }
        }, new Handler(Looper.getMainLooper()),
                DisplayManager.EVENT_FLAG_DISPLAY_ADDED
                        | DisplayManager.EVENT_FLAG_DISPLAY_REMOVED
                        | DisplayManager.EVENT_FLAG_DISPLAY_CHANGED);
    }

    /** 解析 pkg:displayId 列表，属性变更后调用即可热更新 */
    public void reloadPolicy() {
        mPolicy.clear();
        final String raw = SystemProperties.get(PROP_MAP, "");
        for (String pair : raw.split(",")) {
            final String[] kv = pair.split(":");
            if (kv.length == 2) {
                try {
                    mPolicy.put(kv[0].trim(), Integer.parseInt(kv[1].trim()));
                } catch (NumberFormatException ignored) {
                }
            }
        }
        Log.i(TAG, "policy size=" + mPolicy.size());
    }

    public void launch(String pkg) {
        final Integer displayId = mPolicy.get(pkg);
        if (displayId == null) return;
        final Intent intent = mContext.getPackageManager().getLaunchIntentForPackage(pkg);
        if (intent == null) return;
        final ActivityOptions options = ActivityOptions.makeBasic();
        options.setLaunchDisplayId(displayId);
        mContext.startActivityAsUser(intent, options.toBundle(), UserHandle.CURRENT);
    }

    /** 已运行 Task 强制换屏；需要 INTERNAL_SYSTEM_WINDOW 权限 */
    public boolean moveTask(int taskId, int displayId) {
        if (!SystemProperties.getBoolean(PROP_ROUTE, false)) return false;
        try {
            final IActivityTaskManager atm = ActivityTaskManager.getService();
            atm.moveRootTaskToDisplay(taskId, displayId);
            return true;
        } catch (RemoteException | SecurityException e) {
            Log.e(TAG, "moveTask failed", e);
            return false;
        }
    }
}
```

**逐段说明**：

1. **监听三件套**：`onDisplayAdded/Removed/Changed` 分别对应 `RootWindowContainer.java:2481`、`onDisplayRemoved`、`onDisplayChanged`。这里只做日志与策略重载，真正的建树在 WMS 内部。
2. **策略用属性存**：`pkg:displayId` 逗号分隔，便于产线写入与热更新；产品化应换成 Settings 或 DevicePolicy。
3. **`moveRootTaskToDisplay`**：走 `IActivityTaskManager`（aidl 行 201），最终到 `ActivityTaskManagerService.java:2979` 与 `RootWindowContainer.java:1971`。普通 App 无权限，必须系统签名 + `INTERNAL_SYSTEM_WINDOW`。

**坑**：

1. `launch` 对已在运行的 App 不一定生效，必须配合 `moveTask`。
2. 迁移 Task 会触发配置变更与重建，视频类应用可能黑一帧，产品上要加过渡。
3. 迁移后 Input 焦点不会自动跟随，需要 `InputManager` 层把焦点切到目标 display。

### 5.3 WMS 侧：按屏定制层级

在 `frameworks/base/services/core/java/com/android/server/wm/` 新增控制器，并在自定义 Policy Provider 里使用。

```java
package com.android.server.wm;

import android.os.SystemProperties;
import android.view.Display;

/** 车机角色屏的层级策略：仪表与副驾不挂系统装饰。 */
final class DisplayRoutingController {
    private static final String PROP_NODECOR = "persist.sys.sf.demo.display.nodecor";
    private static final String PROP_CLUSTER = "persist.sys.sf.demo.display.cluster";

    private DisplayRoutingController() {
    }

    static boolean isClusterDisplay(int displayId) {
        return displayId == SystemProperties.getInt(PROP_CLUSTER, 1);
    }

    /** 是否允许该屏挂 SystemUI 装饰 */
    static boolean allowSystemDecorations(DisplayContent dc) {
        if (!SystemProperties.getBoolean(PROP_NODECOR, true)) return true;
        return dc.getDisplayId() == Display.DEFAULT_DISPLAY;
    }
}
```

接入点在自定义 Provider（由 `config_deviceSpecificDisplayAreaPolicyProvider` 指定，见 `DisplayAreaPolicy.java:184`）：

```java
// 自定义 Provider 的 instantiate 内，替换默认的 isTrusted 判断
            if (content.isTrusted() && DisplayRoutingController.allowSystemDecorations(content)) {
                configureTrustedHierarchyBuilder(rootHierarchy, wmService, content);
            }
```

**为什么这样能解决串屏**：装饰区不是靠运行时隐藏，而是**根本不建**。副屏没有 StatusBar/NavBar 的 DisplayArea，SystemUI 即使启动也没有落点，从根上避免。

**坑**：

1. `allowSystemDecorations` 只影响层级，不影响 SystemUI 是否启动；还需在 SystemUI 侧按 display 过滤。
2. 仪表屏若完全不给装饰，音量条、Toast 也会没有落点，需在产品层确认。
3. 这段是全局策略，必须用属性开关包住，默认走 AOSP 原逻辑。

### 5.4 车机角色映射

车机不要自己猜「哪块屏是仪表」。AOSP Car 有官方角色服务：`CarOccupantZoneService.getDisplayIdForDriver`（`CarOccupantZoneService.java:538`），按 `DISPLAY_TYPE_INSTRUMENT_CLUSTER` 等类型返回 displayId；`getDisplayType(int displayId)`（行 640）做反查。

推荐流程：

1. 启动时用 `getDisplayIdForDriver` 拿到仪表/副驾 displayId；
2. 写入 `persist.sys.sf.demo.display.cluster` 等属性，供 WMS 策略使用；
3. 应用侧只认「角色」，不认具体 id。

这样换硬件、换屏序时，上层策略不用改。

---

## 六、集成与编译

```bash
# 1. 系统 App
mkdir -p packages/apps/MultiDisplay/src/com/demo/multidisplay
# 放入 MultiDisplayService.java + AndroidManifest.xml + Android.bp

# 2. WMS 侧改动（DisplayRoutingController + 自定义 Provider）
#    放到 frameworks/base/services/core/java/com/android/server/wm/
#    并在 config.xml 里把 config_deviceSpecificDisplayAreaPolicyProvider 指向新 Provider

# 3. 编译
source build/envsetup.sh && lunch <product>-userdebug
m MultiDisplay -j16
m framework -j16

# 4. 推送
adb root && adb remount
adb push out/target/product/<product>/system/app/MultiDisplay/MultiDisplay.apk \
        /system/app/MultiDisplay/
adb push out/target/product/<product>/system/framework/services.jar /system/framework/

# 5. 重启
adb reboot
```

打开：

```bash
adb shell setprop persist.sys.sf.demo.display.route true
adb shell setprop persist.sys.sf.demo.display.map "com.example.nav:2,com.example.dash:1"
adb shell setprop persist.sys.sf.demo.display.cluster 1
adb shell setprop persist.sys.sf.demo.display.passenger 2
adb reboot
```

---

## 七、验证方法

```bash
# 1. 物理屏与逻辑屏清单
adb shell dumpsys display | grep -E "DisplayDeviceInfo|mDisplayId|layerStack|FLAG_"

# 2. SF 侧每屏的 layerStack 与模式
adb shell dumpsys SurfaceFlinger --displays

# 3. 每屏包含哪些层（判断串屏/漏层）
adb shell dumpsys SurfaceFlinger --comp-displays

# 4. 应用归属
adb shell dumpsys activity activities | grep -iE "displayId|mDisplayId"

# 5. 每屏帧率与掉帧
adb shell dumpsys SurfaceFlinger --latency <层名>
adb shell dumpsys SurfaceFlinger --frametimeline

# 6. 热插拔
adb logcat -s MultiDisplay SurfaceFlinger DisplayManager

# 7. 显示标识（EDID/端口）
adb shell dumpsys SurfaceFlinger --display-id
```

**判定口径**：

- `--displays` 中每块屏的 layerStack 互不相同 → 归属正确；
- `--comp-displays` 中每屏只出现自己的层 → 无串屏；
- 打开副屏前后主屏 jank 增量 < 0.5% → 合成压力可接受；
- 副屏 `--comp-displays` 中 DEVICE 层占比 ≥ 90% → HWC 合成正常；
- 拔插后 2 s 内画面恢复且无 system_server 重启 → 热插拔健壮。

---

## 八、排错表

| 现象 | 可能原因 | 定位方法 | 解决 |
|---|---|---|---|
| 副屏黑屏 | layerStack 无内容 / 未设 layerStack | `--displays` 对比 layerStack；`--comp-displays` 看层 | 确认 DisplayContent 已建、layerStack 已下发 |
| 应用仍在主屏 | 未指定 displayId 或无权限 | `dumpsys activity` 看 mDisplayId | 用 `moveRootTaskToDisplay` 或系统策略 |
| 状态栏跑到副屏 | 默认 Provider 给可信屏加装饰 | `dumpsys window displays` 看 DisplayArea | 定制 Provider，副屏不建装饰区 |
| 触摸进错屏 | viewport 未按 display 映射 | `dumpsys input` 看 viewport 与 displayId | 修 Input 映射或 `DISPLAY_RECEIVES_INPUT` |
| 开副屏后主屏掉帧 | SF 单线程顺序合成 | `systrace` 看 composite 时长 | 降副屏分辨率/帧率；平台级并行改造 |
| 副屏帧率上不去 | HWC 未接管，走 GPU | `--comp-displays` 看合成方式 | 检查层是否可硬件叠合、HWC 能力 |
| 热插拔后崩溃 | DisplayContent 未正确移除 | `logcat` 看 NPE / IllegalState | 补 onDisplayRemoved 资源释放 |
| 迁移 Task 后黑一帧 | 配置变更重建 | 录屏逐帧看 | 加过渡动画或延后迁移 |
| 副屏待机耗电高 | 未熄屏/常亮 | `dumpsys display` 看 state | 空闲时 `setDisplayPowerMode` 熄屏 |
| 双屏刷新不同步 | 各自 VSync 相位不同 | `--dispsync` 看相位 | 产品接受或统一 VSync 源 |

---

## 九、风险与回退

### 9.1 风险

1. **单线程合成放大卡顿**：一块屏的 HWC present 阻塞会推迟所有屏，仪表屏可能被中控拖累。
2. **层级策略影响全局**：改 `DisplayAreaPolicy` 会影响所有窗口，分屏/PiP/IME/转屏必须全量回归。
3. **跨屏迁移闪烁**：Task 迁移触发配置变更，视频/游戏可能黑帧或重启画面。
4. **Input 不同步**：迁移后焦点与 viewport 可能仍指向原屏，出现「看得见点不到」。
5. **热插拔竞态**：displayId 复用与 DisplayContent 释放不同步，可能 NPE 或野指针。
6. **功耗**：多屏常亮 + 高刷，待机电流显著上升。

### 9.2 回退

```bash
adb shell setprop persist.sys.sf.demo.display.route false
adb shell setprop persist.sys.sf.demo.display.nodecor false
adb reboot
```

彻底移除：卸载 `MultiDisplay`、把 `config_deviceSpecificDisplayAreaPolicyProvider` 改回默认、回滚 `DisplayRoutingController`、重编 `services.jar`。回退后验证：每屏 layerStack、SystemUI 分布、跨屏启动、触摸命中四项恢复。

---

## 十、延伸问答

### Q1. 一块物理屏在系统里对应几个对象？

至少四个：`DisplayDevice`（DisplayManager 侧，描述硬件能力）、`LogicalDisplay`（逻辑显示，持有 layerStack）、`DisplayContent`（WMS 侧窗口世界）、`DisplayDevice + CompositionEngine Display`（SF 侧合成单元）。它们靠 displayId 与 layerStack 对齐。

**加分项**：镜像场景下，一个 LogicalDisplay 可以被多个 DisplayDevice 使用，于是同一 layerStack 被合成多次。

### Q2. 窗口是怎么「归属」到某块屏的？

三层机制：Task 挂在某个 `TaskDisplayArea` 下（`RootWindowContainer.java:2829-2834` 由 launchDisplayId 选 TDA）；TDA 属于某个 DisplayContent；DisplayContent 的根容器 Surface 被设成该屏的 layerStack（`DisplayContent.java:1183`）。Layer 的 layerStack 沿父节点继承（`Layer.cpp:1148-1153`），所以整棵子树的层自动归属该屏。

**追问**：改单个窗口的 layerStack 行不行？技术上可以，但会脱离 WMS 的树管理，动画/输入/截屏都会错乱。

### Q3. 异显时 HWC 的合成压力体现在哪？

三处：每屏都要 `validateDisplay`（`HWC2.cpp:543`）与 `presentDisplay`（行 417）；每屏的层都要做硬件叠合判定，叠不下就退 CLIENT；虚拟屏还有 HAL 数量上限，超出退 GPU（`SurfaceFlinger.cpp:659-678`）。所以「多屏」不是免费的，成本按屏数和层数增长。

**加分项**：本基线把虚拟屏排在物理屏前合成（`SurfaceFlinger.cpp:2645-2656`，MTK 补丁），就是为了压低投屏延迟。

### Q4. 为什么说「每屏独立 DisplayDevice」不等于「独立合成线程」？

`composite` 里是一个 `for` 循环把所有 output 塞进 `refreshArgs.outputs`（行 2645-2661），随后顺序 prepare/present。DisplayDevice 只是数据与状态的隔离，执行仍在 SF 主线程。要真隔离必须改造成 per-display 线程或让 HWC 并行，属于平台级改造。

### Q5. 车机三屏怎么配置最稳？

分三层：硬件层在 HWC/设备树里把三块面板配成三个物理 displayId；系统层用 `CarOccupantZoneService.getDisplayIdForDriver`（行 538）把角色映射成 displayId；窗口层用自定义 `DisplayAreaPolicy` 给仪表/副驾建「无装饰」的树，再用属性把包名路由到对应屏。

**追问**：为什么不直接用 `setLaunchDisplayId`？因为第三方应用不会配合，车机必须系统强制。

### Q6. 热插拔为什么容易崩？怎么防？

三个竞态：displayId 被复用但旧 DisplayContent 未释放；Input 还在向已移除的 display 派发；SurfaceControl 的 displayToken 已失效但事务仍提交。防法：在 `onDisplayRemoved` 里先停 Input 派发、再销毁 DisplayContent、最后释放 SF DisplayDevice；所有跨进程调用加有效性判断，事务提交前检查 token 是否 valid。

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [SurfaceFlinger 版本演进](../../10_version_diff/SurfaceFlinger版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
