# 车载桌面嵌入地图完整 Demo（SurfaceControlViewHost + WMS/SF 协作）

> 导航：[总目录](../../../README.md) · [SurfaceFlinger](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。所有 API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。
> 一句话结论：车载桌面里的「地图卡片」不是把地图 Activity 塞进 Launcher，而是让地图进程把一棵 View 树渲染到 `SurfaceControlViewHost`，通过 `SurfacePackage` 跨进程交给 Launcher 的 `SurfaceView` 重挂载；WMS 管 token/层级/输入，SF 管 Layer 合成。
---

## 1. 场景与需求

### 1.1 车载桌面长什么样

典型车机 Launcher 是「卡片式」布局：

- 左侧地图卡片（导航/路况），持续刷新；
- 中间媒体卡片（音乐/电台）；
- 右侧车辆卡片（车门/空调/胎压）；
- 底部 Dock（电话/设置/全景影像）。

地图不是全屏 Activity，而是 Launcher 里的一个**可触摸、可缩放、可切换显示**的区域。它必须满足：

| 需求 | 指标 |
|---|---|
| 实时性 | 地图滑动跟手，≤ 2 帧延迟 |
| 输入 | 点击/拖动/双指缩放都落到地图，不被 Launcher 拦截 |
| 尺寸 | 跟随卡片布局变化，旋转/分屏不黑屏 |
| 生命周期 | Launcher 重建、地图进程被杀后可恢复 |
| 性能 | 不因为地图刷新拖垮 Launcher 主线程 |
| 安全 | 地图服务只对白名单 Launcher 开放 |

### 1.2 为什么不能直接「把地图 Activity 放进 Launcher」

三条常见但错误的做法：

1. **把 MapView 直接 new 在 Launcher 进程**：地图 SDK 的渲染、网络、缓存全压到 Launcher，Launcher 一卡全车机卡；地图进程崩溃会拖死桌面。
2. **用 `startActivity` 把地图 Activity 显示在卡片区域**：Activity 属于 Task/Window 体系，尺寸、圆角、层级、输入焦点都按窗口走，很难做成「卡片内嵌」；旋转/分屏时 Task 归属也会乱。
3. **把地图 Surface 直接 `reparent` 到 Launcher 的 Layer 上**：能显示，但输入 token、无障碍层级、生命周期都没有绑定，容易出现「看得到点不到」「关闭后 Surface 泄漏」。

正确做法是 **Surface 级嵌入**：地图进程自己渲染，Launcher 只持有它的 `SurfacePackage`，WMS/SF 负责把 Layer 挂到正确的位置。

### 1.3 角色与术语

| 术语 | 含义 |
|---|---|
| **Host（宿主）** | 拥有 View 树、真正渲染地图的进程（地图 App/服务） |
| **Embedder（嵌入方）** | 显示地图卡片的进程（Launcher） |
| **SurfaceControlViewHost** | Host 侧用来把一棵 View 树渲染到独立 SurfaceControl 的类 |
| **SurfacePackage** | 跨进程传递的包裹：SurfaceControl + 输入 token + 无障碍连接 |
| **hostToken** | Embedder 的 `SurfaceView` 提供的输入 token，Host 创建 SurfacePackage 时必须带上 |
| **Layer** | SF 侧的合成单元；地图最终是 Launcher 窗口 Layer 下的一棵子树 |

---

## 2. AOSP 原生实现全景

### 2.1 全链路总图

```mermaid
graph TD
    MAP["地图进程 MapSurfaceService"]
    SCVH["SurfaceControlViewHost 行303"]
    VR["ViewRootImpl 与 WindowlessWindowManager"]
    PKG["SurfacePackage 行118"]
    BINDER["Binder 跨进程"]
    LAUNCHER["Launcher EmbeddedMapView"]
    SV["SurfaceView.setChildSurfacePackage 行1810"]
    WMS["WMS hostToken 与层级"]
    SF["SurfaceFlinger Layer 合成"]
    HWC["HWC 上屏"]
    MAP --> SCVH --> VR
    SCVH --> PKG --> BINDER --> LAUNCHER
    LAUNCHER --> SV --> WMS --> SF --> HWC
```

**评述**：地图进程只负责「渲染出一棵 SurfaceControl 子树」，Launcher 负责「把这棵子树挂到自己的 SurfaceView 下」。WMS 校验 token、维护层级与输入通道；SF 只认 Layer 树与 buffer。

### 2.2 Host 侧：SurfaceControlViewHost 做了什么

```java
// frameworks/base/core/java/android/view/SurfaceControlViewHost.java 行 303-319（实测）
public SurfaceControlViewHost(@NonNull Context context, @NonNull Display display,
        @Nullable IBinder hostToken) {
    mSurfaceControl = new SurfaceControl.Builder()
            .setContainerLayer()
            .setName("SurfaceControlViewHost")
            .setCallsite("SurfaceControlViewHost")
            .build();                                             // 行 305-309：建容器 Layer
    mWm = new WindowlessWindowManager(context.getResources().getConfiguration(),
            mSurfaceControl, hostToken);                          // 行 310-311：无窗口 WMS 代理
    mViewRoot = new ViewRootImpl(context, display, mWm);          // 行 313
    addConfigCallback(context, display);                          // 行 314
    WindowManagerGlobal.getInstance().addWindowlessRoot(mViewRoot); // 行 316
    mAccessibilityEmbeddedConnection = mViewRoot.getAccessibilityEmbeddedConnection(); // 行 318
}
```

**这段在做什么**：

- 创建一个**容器 SurfaceControl**，它是地图 View 树的根；
- 用 `WindowlessWindowManager` 冒充 WMS 会话，让 `ViewRootImpl` 可以在没有真实窗口的情况下完成 measure/layout/draw；
- `hostToken` 来自 Embedder 的 `SurfaceView.getHostToken()`，用于 WMS 把输入与 ANR 归属关联到宿主窗口。

**为什么这么设计**：地图进程不需要一个真正的 `Window`，但它的 View 树仍然要走 Android 的绘制管线（Choreographer、RenderThread、BLAST）。`WindowlessWindowManager` 把「窗口会话」替换成「SurfaceControl 父子关系」，从而复用整套 View 渲染能力。

### 2.3 SurfacePackage：跨进程的「Layer 句柄 + 输入 token」

```java
// frameworks/base/core/java/android/view/SurfaceControlViewHost.java 行 118-258（实测）
public static final class SurfacePackage implements Parcelable {
    public @NonNull SurfaceControl getSurfaceControl() { ... }   // 行 168
    public IBinder getInputToken() { ... }                       // 行 258
}

public @Nullable SurfacePackage getSurfacePackage() {            // 行 352
    if (mSurfaceControl != null && mAccessibilityEmbeddedConnection != null) {
        return new SurfacePackage(new SurfaceControl(mSurfaceControl, "getSurfacePackage"),
            mAccessibilityEmbeddedConnection,
            mWm.getFocusGrantToken(), mRemoteInterface);          // 行 354-356
    }
    return null;
}
```

**关键点**：

- `SurfacePackage` 不是「一块像素」，而是「一棵 Layer 子树的句柄 + 输入/无障碍元数据」；
- 它实现 `Parcelable`，可以走 Binder/AIDL 跨进程；
- `getInputToken()` 是地图区域能收到触摸的关键，Embedder 不能自己伪造。

### 2.4 Embedder 侧：SurfaceView.setChildSurfacePackage

```java
// frameworks/base/core/java/android/view/SurfaceView.java 行 1810-1834（实测）
public void setChildSurfacePackage(@NonNull SurfaceControlViewHost.SurfacePackage p) {
    final SurfaceControl lastSc = mSurfacePackage != null ?
            mSurfacePackage.getSurfaceControl() : null;
    final SurfaceControl.Transaction transaction = new Transaction();
    if (mSurfaceControl != null) {
        if (lastSc != null) {
            transaction.reparent(lastSc, null);                    // 行 1816：先摘旧包
            mSurfacePackage.release();                             // 行 1817
        }
        reparentSurfacePackage(transaction, p);                    // 行 1819
        applyTransactionOnVriDraw(transaction);                    // 行 1820
    }
    mSurfacePackage = p;
    invalidate();
}

private void reparentSurfacePackage(SurfaceControl.Transaction t,
        SurfaceControlViewHost.SurfacePackage p) {
    final SurfaceControl sc = p.getSurfaceControl();
    if (sc == null || !sc.isValid()) return;
    initEmbeddedHierarchyForAccessibility(p);                      // 行 1832：接无障碍层级
    t.reparent(sc, mBlastSurfaceControl).show(sc);                 // 行 1833：挂到 BLAST 根下
}
```

**这段在做什么**：

- 把地图的 SurfaceControl 挂到 Launcher `SurfaceView` 的 `mBlastSurfaceControl` 下；
- 同时建立无障碍层级（`initEmbeddedHierarchyForAccessibility`）；
- 旧包先 `reparent(null)` 再 `release()`，避免 Layer 泄漏。

**为什么必须用 `setChildSurfacePackage` 而不是自己 `reparent`**：它同时处理了 **Layer 父子关系、输入 token、无障碍连接、旧包释放** 四件事；直接 `reparent` 只做了第一件。

### 2.5 WMS：hostToken 如何变成层级与输入

```java
// frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java 行 2892-2916（实测）
public Configuration attachWindowContextToDisplayArea(IBinder clientToken, int type,
        int displayId, Bundle options) {
    ...
    final DisplayContent dc = mRoot.getDisplayContentOrCreate(displayId);   // 行 2903
    final DisplayArea<?> da = dc.findAreaForWindowType(type, options,
            callerCanManageAppTokens, false /* roundedCornerOverlay */);    // 行 2911
    mWindowContextListenerController.registerWindowContainerListener(clientToken, da, ...); // 行 2913
    return da.getConfiguration();
}
```

**说明**：

- 对「Window Context」型嵌入（如系统桌面卡片想绑定某个 DisplayArea），WMS 通过 `attachWindowContextToDisplayArea` 把 client token 注册到目标 DisplayArea；
- 对「SurfaceView + SurfaceControlViewHost」型嵌入，Embedder 的 `SurfaceView` 本身已经在某个窗口里，WMS 通过 hostToken 把输入通道与宿主窗口关联，地图 Layer 的父节点就是该 SurfaceView 的 BLAST Layer；
- WMS 不关心地图画了什么，只关心「这棵 Layer 子树属于哪个窗口、输入怎么路由、配置变化通知谁」。

### 2.6 AMS：地图进程怎么被拉起、何时被杀

- 如果地图是一个 **Service**（推荐）：Launcher `bindService`，AMS 按 `BIND_AUTO_CREATE` 拉起地图进程，按 service 的 oomAdj 保活；Launcher 退出时 `unbindService`/`stopService`。
- 如果地图是一个 **Activity**：可用 `ActivityOptions.setLaunchDisplayId`（`ActivityOptions.java:1566`）指定 Display，但 Activity 属于 Task，不适合做卡片内嵌；只适合「点击卡片全屏打开地图」。
- AMS 负责进程生死，WMS/SF 负责显示；**地图进程被杀时，Launcher 必须收到 Binder death 并清理 SurfacePackage**，否则会出现「黑卡片 + Layer 残留」。

### 2.7 SF：地图最终是一棵 Layer 子树

- 地图的 `SurfaceControlViewHost` 容器 Layer 下挂 MapView 的渲染 Layer；
- `setChildSurfacePackage` 把它 reparent 到 Launcher SurfaceView 的 BLAST Layer；
- SF 在合成时把整棵子树按 Z 序、alpha、crop、transform 合成；
- `dumpsys SurfaceFlinger` 能看到 `SurfaceControlViewHost` 与 `SurfaceView` 的父子关系；
- 地图的 buffer 生产/消费仍然走 BufferQueue，fence 语义与普通 Surface 一致。

---

## 3. 原生能力边界

| 能力 | 原生是否支持 | 说明 |
|---|---|---|
| 跨进程嵌入 View 树 | ✅ | `SurfaceControlViewHost` + `SurfacePackage` |
| 输入事件路由 | ✅ | `SurfacePackage.getInputToken` + `setChildSurfacePackage` |
| 无障碍层级 | ✅ | `initEmbeddedHierarchyForAccessibility` |
| 自动跟随 Resize | ❌ | 需要 Host 调 `setView(view, width, height)` |
| 跨 Display 嵌入 | ⚠️ | 同 Display 最稳；跨 Display 建议 VirtualDisplay/Activity 方案 |
| 地图渲染/瓦片/网络 | ❌ | 由地图 SDK/服务自己负责 |
| 生命周期托管 | ❌ | Host/Embedder 自己处理 bind/unbind、Binder death |
| 安全隔离 | ⚠️ | 需要自定义 signature 权限、UID 校验、SELinux（系统服务时） |
| 截图/录屏内容过滤 | ⚠️ | 父 Layer 的 secure 属性会影响子树，需单独验证 |

**结论**：原生只解决「Surface 级嵌入 + 输入 + 无障碍」，不解决「地图业务、生命周期、安全、跨屏」。Demo 要把这几块补齐。

---

## 4. 方案选型

| 方案 | 原理 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| **A. SurfaceControlViewHost + SurfacePackage** | Host 渲染到独立 Layer，Embedder `setChildSurfacePackage` | 跨进程、输入/无障碍完整、生命周期清晰 | 需要 Binder/AIDL、hostToken、手动 Resize | **车载桌面地图（本 Demo）** |
| B. 直接 `SurfaceControl.Transaction.reparent` | Host 把 `SurfaceView.getSurfaceControl()` 传给 Embedder，自己 reparent | 代码短、延迟低 | 丢输入 token/无障碍；需自己管父子/释放；易泄漏 | 临时验证、同进程优化 |
| C. 同进程 `SurfaceView`/`TextureView` | Launcher 直接 new MapView | 最简单 | 地图 SDK 压 Launcher；崩溃连带 | 轻量地图/静态图 |
| D. Activity/Task 嵌入 | `ActivityOptions.setLaunchDisplayId` / Task 嵌入 | 复用 Activity 生命周期 | 不适合卡片内嵌；尺寸/层级/输入难控 | 点击卡片全屏地图 |

**选型结论**（ActivityView 在本基线源码树未找到，Demo 不采用该路线，避免编造 API）：

- 卡片内嵌：方案 A；
- 只做「地图 Surface 预览」且能接受无输入/无无障碍：方案 B；
- 地图 SDK 很轻、可接受同进程：方案 C；
- 全屏地图：方案 D。

**多模块职责表**：

| 模块 | 职责 | 本 Demo 落点 |
|---|---|---|
| AMS | 拉起/保活地图进程、Binder death | `bindService` + `IBinder.DeathRecipient` |
| WMS | hostToken、Layer 父节点、输入路由、配置变化 | `SurfaceView.getHostToken`、`setChildSurfacePackage` |
| SF | Layer 子树合成、buffer/fence、Z 序 | `SurfaceControlViewHost` 容器 Layer |
| 地图 App | 渲染地图、Resize、释放 | `MapSurfaceService` + `MapRenderView` |

---

## 5. 完整实现

### 5.1 工程结构

```text
map-embed-demo/
  aidl/com/example/mapembed/IMapSurfaceHost.aidl
  mapapp/src/com/example/mapapp/MapSurfaceService.java
  mapapp/src/com/example/mapapp/MapRenderView.java
  launcher/src/com/example/launcher/EmbeddedMapView.java
  launcher/src/com/example/launcher/MainActivity.java
```

### 5.2 AIDL：跨进程拿 SurfacePackage

```aidl
// aidl/com/example/mapembed/IMapSurfaceHost.aidl
package com.example.mapembed;

import android.view.SurfaceControlViewHost;

interface IMapSurfaceHost {
    // hostToken 来自 Launcher 的 SurfaceView.getHostToken()
    SurfaceControlViewHost.SurfacePackage createSurface(
            in IBinder hostToken, int width, int height);
    void releaseSurface();
}
```

> `SurfacePackage` 是 `Parcelable`，AIDL 可直接传；如果编译报「unknown parcelable」，在 `aidl` 同级加 `SurfaceControlViewHost.aidl` 声明或改用 `Parcel` 手动读写。

### 5.3 地图进程：MapSurfaceService

```java
// mapapp/src/com/example/mapapp/MapSurfaceService.java
package com.example.mapapp;

import android.app.Service;
import android.content.Intent;
import android.hardware.display.DisplayManager;
import android.os.IBinder;
import android.view.Display;
import android.view.SurfaceControlViewHost;
import android.view.View;
import com.example.mapembed.IMapSurfaceHost;

public final class MapSurfaceService extends Service {
    private SurfaceControlViewHost mHost;
    private MapRenderView mMapView;

    private final IMapSurfaceHost.Stub mBinder = new IMapSurfaceHost.Stub() {
        @Override
        public SurfaceControlViewHost.SurfacePackage createSurface(
                IBinder hostToken, int width, int height) {
            releaseInternal();
            DisplayManager dm = getSystemService(DisplayManager.class);
            Display display = dm.getDisplay(Display.DEFAULT_DISPLAY);
            // hostToken 为空时无法建立输入/无障碍关联，直接失败
            if (hostToken == null || display == null) return null;
            mHost = new SurfaceControlViewHost(MapSurfaceService.this, display, hostToken);
            mMapView = new MapRenderView(MapSurfaceService.this);
            mHost.setView(mMapView, width, height);
            return mHost.getSurfacePackage();
        }

        @Override
        public void releaseSurface() {
            releaseInternal();
        }
    };

    @Override
    public IBinder onBind(Intent intent) {
        return mBinder;
    }

    private void releaseInternal() {
        if (mHost != null) {
            mHost.release();       // 释放容器 Layer 与 ViewRootImpl
            mHost = null;
        }
        mMapView = null;
    }

    @Override
    public void onDestroy() {
        releaseInternal();
        super.onDestroy();
    }
}
```

**说明**：

- `new SurfaceControlViewHost(context, display, hostToken)` 是公开构造（行 303）；
- `setView(view, width, height)` 决定地图 View 的布局尺寸（行 371/382）；
- `getSurfacePackage()` 返回可跨进程的包裹（行 352）；
- `release()` 必须调用，否则 `ViewRootImpl` 与 Layer 泄漏（行 449）。

### 5.4 地图 View（可替换为 MapView/Map SDK）

```java
// mapapp/src/com/example/mapapp/MapRenderView.java
package com.example.mapapp;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.view.View;

/** 占位地图：真实项目替换为 MapView/地图 SDK 的 View。 */
public final class MapRenderView extends View {
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);

    public MapRenderView(Context context) {
        super(context);
        paint.setColor(Color.rgb(30, 120, 200));
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        canvas.drawColor(Color.rgb(230, 240, 250));
        canvas.drawCircle(getWidth() / 2f, getHeight() / 2f,
                Math.min(getWidth(), getHeight()) / 3f, paint);
    }
}
```

### 5.5 Launcher：EmbeddedMapView

```java
// launcher/src/com/example/launcher/EmbeddedMapView.java
package com.example.launcher;

import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.ServiceConnection;
import android.os.IBinder;
import android.os.RemoteException;
import android.util.AttributeSet;
import android.view.SurfaceControlViewHost;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.widget.FrameLayout;
import com.example.mapembed.IMapSurfaceHost;

public final class EmbeddedMapView extends FrameLayout {
    private final SurfaceView mSurfaceView;
    private IMapSurfaceHost mHost;
    private SurfaceControlViewHost.SurfacePackage mPackage;
    private boolean mBound;

    private final ServiceConnection mConn = new ServiceConnection() {
        @Override public void onServiceConnected(ComponentName name, IBinder binder) {
            mHost = IMapSurfaceHost.Stub.asInterface(binder);
            bindDeath(binder);
            requestSurface();
        }
        @Override public void onServiceDisconnected(ComponentName name) {
            releasePackage();
            mHost = null;
        }
    };

    public EmbeddedMapView(Context context, AttributeSet attrs) {
        super(context, attrs);
        mSurfaceView = new SurfaceView(context);
        addView(mSurfaceView);
        mSurfaceView.getHolder().addCallback(new SurfaceHolder.Callback() {
            @Override public void surfaceCreated(SurfaceHolder holder) { requestSurface(); }
            @Override public void surfaceChanged(SurfaceHolder holder, int f, int w, int h) { requestSurface(); }
            @Override public void surfaceDestroyed(SurfaceHolder holder) { releasePackage(); }
        });
    }

    @Override protected void onAttachedToWindow() {
        super.onAttachedToWindow();
        Intent intent = new Intent("com.example.mapapp.MAP_SURFACE")
                .setPackage("com.example.mapapp");
        mBound = getContext().bindService(intent, mConn, Context.BIND_AUTO_CREATE);
    }

    @Override protected void onDetachedFromWindow() {
        releasePackage();
        if (mBound) { getContext().unbindService(mConn); mBound = false; }
        super.onDetachedFromWindow();
    }

    private void requestSurface() {
        if (mHost == null) return;
        IBinder hostToken = mSurfaceView.getHostToken();   // 行 1735
        if (hostToken == null) return;                     // Surface 未就绪
        try {
            SurfaceControlViewHost.SurfacePackage p =
                    mHost.createSurface(hostToken, getWidth(), getHeight());
            if (p == null) return;
            releasePackage();
            mPackage = p;
            mSurfaceView.setChildSurfacePackage(p);        // 行 1810
        } catch (RemoteException ignored) { }
    }

    private void releasePackage() {
        if (mPackage != null) {
            mPackage.release();                            // 行 246
            mPackage = null;
        }
    }

    private void bindDeath(IBinder binder) {
        try {
            binder.linkToDeath(() -> {
                releasePackage();
                mHost = null;
            }, 0);
        } catch (RemoteException ignored) { }
    }
}
```

**关键顺序**：

1. `SurfaceView` 必须先 `surfaceCreated`，`getHostToken()` 才非空；
2. Launcher 把 hostToken + 卡片宽高传给地图服务；
3. 地图服务创建 `SurfaceControlViewHost` 并返回 `SurfacePackage`；
4. Launcher `setChildSurfacePackage` 完成挂载；
5. 卡片尺寸变化时重新 `createSurface`（或让 Host `setView` 新尺寸，见 5.6）。

### 5.6 Resize：不要只改 Launcher 布局

```java
// 方案 A：重新 createSurface（简单，但会重建 ViewRootImpl）
// 方案 B：AIDL 增加 resize(width,height)，Host 调 mHost.setView(mMapView, w, h)
public void resize(int width, int height) {
    if (mHost != null && mMapView != null) {
        mHost.setView(mMapView, width, height);   // 行 382
    }
}
```

**建议**：卡片频繁拖拽/分屏时用方案 B，避免每次重建 Surface；旋转/Display 切换时用方案 A，重新拿 hostToken。

### 5.7 方案 B：直接 reparent（仅供对比）

```java
// 地图进程把 SurfaceView 的 SurfaceControl 通过 Binder 传出
SurfaceControl mapSc = mapSurfaceView.getSurfaceControl();   // 行 1725

// Launcher 侧
SurfaceControl.Transaction t = new SurfaceControl.Transaction();
t.reparent(mapSc, containerSurfaceControl)                    // 行 3350
 .setPosition(mapSc, x, y)                                    // 行 2983
 .setLayer(mapSc, 0)                                          // 行 3068
 .setAlpha(mapSc, 1f)                                         // 行 3102
 .show(mapSc)
 .apply();
```

**缺点**：没有 `SurfacePackage` 的输入 token/无障碍连接；SurfaceControl 跨进程后生命周期与有效性要自己保证；父 Layer 销毁时容易残留。只建议做底层验证，不建议量产。

---

## 6. 集成编译

### 6.1 地图 App（普通 App / 系统 App）

```gradle
android {
    compileSdk 33
    defaultConfig { minSdk 30; targetSdk 33 }
}
```

```xml
<service
    android:name=".MapSurfaceService"
    android:exported="true"
    android:permission="com.example.mapapp.permission.EMBED_MAP">
    <intent-filter>
        <action android:name="com.example.mapapp.MAP_SURFACE"/>
    </intent-filter>
</service>
```

```xml
<permission
    android:name="com.example.mapapp.permission.EMBED_MAP"
    android:protectionLevel="signature"/>
```

### 6.2 Launcher

```xml
<uses-permission android:name="com.example.mapapp.permission.EMBED_MAP"/>
```

如果 Launcher 是系统 App，`Android.bp`：

```bp
android_app {
    name: "CarLauncherMapDemo",
    srcs: ["src/**/*.java", "aidl/**/*.aidl"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
}
```

### 6.3 系统服务场景的 SELinux（可选）

如果地图不是普通 App 而是系统服务，需要：

- `service_contexts` 声明 binder 服务类型；
- `.te` 给 Launcher 域 `binder { call }`、`allow ... service_manager find`；
- `init.rc` 启动服务（非必须，bindService 也可）。

普通 App 的 Binder service 不需要改 sepolicy。

---

## 7. 验证方法

### 7.1 基础验证

```bash
# 1. 服务是否被拉起
adb shell dumpsys activity services com.example.mapapp

# 2. 窗口层级里是否有地图 SurfaceView
adb shell dumpsys window windows | grep -i -A5 embedded

# 3. SF 里是否有 SurfaceControlViewHost 图层
adb shell dumpsys SurfaceFlinger --list | grep -i -E "SurfaceControlViewHost|SurfaceView"

# 4. 地图层延迟
adb shell dumpsys SurfaceFlinger --latency "SurfaceView[com.example.launcher]"
```

**预期**：

- 服务处于 `bound` 状态；
- SF 列表出现 `SurfaceControlViewHost` 与 Launcher 的 `SurfaceView`；
- 手指拖动地图时 `--latency` 的 P90 在 2 帧内；
- 卡片关闭后图层从列表消失，无残留。

### 7.2 WinScope

```bash
adb shell wm tracing start
# 操作：打开桌面 → 拖动地图 → 旋转屏幕 → 关闭卡片
adb shell wm tracing stop
adb pull /data/misc/wmtrace/wm_trace.winscope
# 用 development/tools/winscope/adb_proxy/winscope_proxy.py 或 prebuilts/misc/common/winscope/winscope.html 打开
```

**看什么**：

- 地图 Layer 的父节点是否是 Launcher 的 `SurfaceView`；
- 旋转时 Layer 是否被正确 reparent/重建；
- 关闭时是否还有 `SurfaceControlViewHost` 节点。

### 7.3 ProtoLog

```bash
adb shell wm logging start
adb shell wm logging enable-text WM_DEBUG_ADD_REMOVE WM_DEBUG_WINDOW_MOVEMENT
# 操作卡片开关/旋转
adb shell wm logging stop
adb pull /data/misc/wmtrace/wm_log.winscope
```

**看什么**：`addWindow/removeWindow`、`reparent`、`setView` 相关日志是否成对；关闭后是否还有未移除的 embedded window。

### 7.4 性能与内存

```bash
adb shell dumpsys gfxinfo com.example.launcher
adb shell dumpsys meminfo com.example.mapapp
adb shell dumpsys SurfaceFlinger --timestats -dump
```

**预期**：Launcher 主线程帧时间不因地图刷新升高；地图进程内存随卡片关闭回落。

---

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| 卡片黑屏 | hostToken 为空 / Surface 未创建 | 看 `getHostToken()` 是否 null；`dumpsys window` | 在 `surfaceCreated` 后再请求 |
| 看得到点不到 | 未用 `setChildSurfacePackage` / input token 丢失 | `SurfacePackage.getInputToken()`；ProtoLog | 改用 `setChildSurfacePackage`，不要裸 reparent |
| 地图尺寸不对 | `setView` 宽高与卡片不一致 | 对比 `dumpsys window` 与 `setView` 参数 | Resize 时调 `setView` 或重建 |
| 旋转后黑屏 | 旧 hostToken/Display 失效 | WinScope 看 Layer 父子 | 重建 SurfaceControlViewHost |
| 关闭卡片后 Layer 残留 | `SurfacePackage.release()` 未调 | `dumpsys SurfaceFlinger --list` | 在 `surfaceDestroyed`/`onDetachedFromWindow` 释放 |
| 地图进程被杀后卡片不恢复 | 未监听 Binder death | `dumpsys activity services`；logcat | `linkToDeath` 后重新 bind |
| 跨屏后地图消失 | 跨 Display 嵌入未支持 | 地图 Host 的 Display 与 Launcher 不一致 | 同 Display 嵌入，或改用 VirtualDisplay/Activity |
| 无障碍焦点错乱 | 未走 `initEmbeddedHierarchyForAccessibility` | 对比 `setChildSurfacePackage` 路径 | 使用官方 API，不要手动 reparent |
| 录屏/截图黑块 | secure 属性从父 Layer 继承 | `dumpsys SurfaceFlinger` 看 secure | 单独验证 secure 策略，必要时调整父 Layer |
| 权限拒绝 | service 未导出/权限不匹配 | logcat `SecurityException` | 配 signature 权限或系统签名 |

---

## 9. 风险回退

- **功能开关**：`Settings.Global.EMBEDDED_MAP_ENABLED` 或系统属性 `persist.sys.launcher.embedded_map`，默认开；关闭时显示静态地图占位图。
- **降级**：
  - 地图服务 bind 失败 → 显示占位图 + 重试；
  - `SurfacePackage` 为空 → 回退同进程静态图；
  - 跨屏失败 → 回退全屏地图 Activity。
- **回退顺序**：`release SurfacePackage` → `unbindService` → 移除 `SurfaceView` → 恢复占位图。
- **风险**：
  - `SurfacePackage` 泄漏会导致 SF Layer 与 gralloc 内存泄漏；
  - 裸 `reparent` 可能绕过输入/无障碍，量产禁用；
  - 跨 Display 嵌入兼容性差，必须按项目验证；
  - 地图进程崩溃要能被 Launcher 感知并恢复。

---

## 10. 延伸问答

### Q1. 为什么不能把 MapView 直接放在 Launcher 里？
地图 SDK 的渲染、网络、缓存会压到 Launcher 主进程；地图崩溃会拖死桌面；大内存地图还会拉高 Launcher 的 oomAdj。跨进程嵌入把风险隔离在地图进程。

### Q2. `SurfaceControlViewHost` 和 `SurfaceView` 是什么关系？
`SurfaceControlViewHost` 是 Host 侧的「无窗口 ViewRoot」；`SurfaceView` 是 Embedder 侧的「承载 Layer 的洞」。前者通过 `SurfacePackage` 把自己的 Layer 子树交给后者。

### Q3. 为什么必须传 hostToken？
hostToken 让 WMS 把地图 Layer 的输入通道、ANR 归属、配置变化关联到宿主窗口；没有它，地图可能显示但收不到触摸，或旋转时不同步。

### Q4. `SurfacePackage` 里到底有什么？
SurfaceControl 句柄、输入 token、无障碍连接、focus grant token。它不是像素拷贝，跨进程只传句柄与元数据。

### Q5. 直接 `Transaction.reparent` 和 `setChildSurfacePackage` 差在哪？
前者只改 Layer 父子；后者还建立输入/无障碍关联、处理旧包释放。量产应使用后者。

### Q6. 地图进程被杀，Launcher 怎么知道？
通过 `IBinder.linkToDeath` 监听服务 binder；死亡后释放 `SurfacePackage`、清理 SurfaceView、重新 bind 或显示占位图。

### Q7. 卡片 Resize 时应该重建还是 `setView`？
频繁小尺寸变化用 `setView(view, w, h)`；旋转/Display 切换/跨屏用重建 `SurfaceControlViewHost` 并重新拿 hostToken。

### Q8. 跨 Display 嵌入为什么难？
Layer 的父节点与输入通道绑定在某个 Display 的窗口上；跨 Display 需要 VirtualDisplay/Task 级方案，Surface 级嵌入兼容性差。

### Q9. 怎么确认地图 Layer 真的挂到了 Launcher 下？
用 `dumpsys SurfaceFlinger --list` 看父子关系，或用 WinScope 打开 `wm_trace.winscope` 看 Layer 树；ProtoLog 的 `WM_DEBUG_ADD_REMOVE` 也能看到 reparent。

### Q10. 这个 Demo 能直接量产吗？
不能直接量产。需要补：地图 SDK 接入、卡片拖拽/分屏/旋转、跨屏策略、Binder death 恢复、内存/Layer 泄漏压测、secure/录屏策略、SELinux 与权限白名单。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [SurfaceFlinger 调试手册](../../11_debugging/SF调试手册.md)。
