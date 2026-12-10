# 自定义 Binder 服务完整 Demo

> 导航：[总目录](../../../README.md) · [Boot](../../README.md) · [Demo 索引](../README.md) · [← 返回上一层](../README.md)

> 源码基线：Android 13 / TP1A，MTK 定制分支。所有 API 与行号均在基线源码实测取得；平台定制统一称「C 平台定制」。
> 联系邮箱：`lzxDchaser@126.com`。

## 1. 场景与需求

系统定制经常需要「自己做一个系统服务，让别的进程能调」：

- 车机厂新增一个车辆信号服务，给多个 App 提供查询接口；
- DVR 新增一个录像控制服务，给设置 App 调用；
- 调试工具新增一个诊断服务，读取内部状态。

本 Demo 用 **AIDL + Java 系统服务** 实现一个最小可用的 Binder 服务 `vendor.demo.binder`：

1. 服务端是系统 App（`platform_apis` + platform 签名），在 `Service.onCreate` 里把 Binder 注册到 `servicemanager`。
2. 客户端按名字 `getService` 拿代理，调用 `add/get/registerCallback`。
3. 支持死亡通知：服务端进程死亡，客户端收到 `binderDied`。
4. 带属性开关 `persist.sys.demo.binder`，默认关闭；关闭时不注册服务。
5. 给出 SELinux/权限/验证/回退的完整闭环。

## 2. AOSP 原生实现全景

AOSP 提供三块积木：

1. **名字服务**：`servicemanager` 维护「名字 → handle」表。
   - 服务端：`ServiceManager.addService`（`frameworks/base/core/java/android/os/ServiceManager.java:210`）
   - 客户端：`ServiceManager.getService`（Java 隐藏 API，系统 App 可用）
   - 列表：`ServiceManager.listServices`（`:318`）
2. **Binder 对象**：`IBinder`/`Binder`/`BinderProxy`。
   - Java 代理调用：`BinderProxy.transact`（`frameworks/base/core/java/android/os/BinderProxy.java:526`）
   - 死亡通知：`BinderProxy.linkToDeath`（`:619`）、`IBinder.linkToDeath`（`IBinder.java:340`）
3. **AIDL 代码生成**：`.aidl` 生成 `Stub`（继承 `Binder`）与 `Proxy`（持有 `IBinder`），`onTransact` 按 code 分派。

**调用链**：

```mermaid
sequenceDiagram
    participant SRV as DemoBinderService
    participant SM as servicemanager
    participant CLI as 客户端 App
    SRV->>SM: addService vendor.demo.binder
    CLI->>SM: getService vendor.demo.binder
    SM-->>CLI: IBinder 代理
    CLI->>SRV: transact add 与参数
    SRV-->>CLI: reply 结果
```

**评述**：注册只发生一次；业务调用直接走客户端 ↔ 驱动 ↔ 服务端，不经过 servicemanager。

## 3. 原生能力边界

| 需求 | 原生支持 | 说明 |
|---|---|---|
| 按名字注册/获取 | ✅ | `ServiceManager.addService/getService` |
| 跨进程回调 | ✅ | AIDL callback 接口 + `RemoteCallbackList` |
| 死亡通知 | ✅ | `linkToDeath` |
| 权限校验 | ⚠️ | 服务端自己查 `Binder.getCallingUid()` + `checkPermission` |
| SELinux | ⚠️ | 需要 `service_contexts` 与 `allow` 规则 |
| 大对象传输 | ❌ | 受事务上限，改用 `SharedMemory`/fd |
| 服务自动拉起 | ⚠️ | Java 服务依赖所在进程；native 服务靠 init.rc |

## 4. 方案选型

| 方案 | 实现 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. Java 系统 App 服务 | `Service` + AIDL + `ServiceManager.addService` | 代码少、调试方便 | 依赖 App 进程存活；SELinux 需配置 | **本 Demo** |
| B. Native 服务 | `defaultServiceManager()->addService` + init.rc | 开机自启、不依赖 App | C++ 代码多、需 selinux/init.rc | 车机底层服务 |
| C. HIDL/AIDL HAL | `@VintfStability` AIDL + hwservicemanager | 跨 system/vendor、稳定接口 | 配置复杂、需 VINTF | HAL 层 |
| D. Messenger | 基于 Binder 的消息队列 | 简单 | 只适合消息，不适合复杂接口 | 轻量通信 |

**选型结论**：业务型系统服务优先 A；需要开机自启/不依赖 App 的用 B；跨分区 HAL 用 C。

## 5. 完整实现

### 5.1 工程结构

```text
DemoBinderService/
  src/com/example/demobinder/
    IDemoBinder.aidl
    DemoBinderService.java
    DemoBinderClient.java
    DemoBinderManager.java
  Android.bp
  sepolicy/demo_binder.te
  sepolicy/service_contexts
```

### 5.2 AIDL 接口

```aidl
// src/com/example/demobinder/IDemoBinder.aidl
package com.example.demobinder;

import com.example.demobinder.IDemoCallback;

interface IDemoBinder {
    int add(int a, int b);
    String getVersion();
    void registerCallback(IDemoCallback cb);
    void unregisterCallback(IDemoCallback cb);
}
```

```aidl
// src/com/example/demobinder/IDemoCallback.aidl
package com.example.demobinder;

interface IDemoCallback {
    void onEvent(int code, String message);
}
```

### 5.3 服务端

```java
// src/com/example/demobinder/DemoBinderService.java
package com.example.demobinder;

import android.app.Service;
import android.content.Intent;
import android.os.IBinder;
import android.os.RemoteCallbackList;
import android.os.RemoteException;
import android.os.ServiceManager;
import android.util.Log;

public final class DemoBinderService extends Service {
    private static final String TAG = "DemoBinderService";
    public static final String SERVICE_NAME = "vendor.demo.binder";

    private final RemoteCallbackList<IDemoCallback> callbacks =
            new RemoteCallbackList<>();

    private final IDemoBinder.Stub binder = new IDemoBinder.Stub() {
        @Override public int add(int a, int b) {
            enforceCaller();
            return a + b;
        }

        @Override public String getVersion() {
            enforceCaller();
            return "1.0";
        }

        @Override public void registerCallback(IDemoCallback cb) {
            enforceCaller();
            if (cb != null) callbacks.register(cb);
        }

        @Override public void unregisterCallback(IDemoCallback cb) {
            if (cb != null) callbacks.unregister(cb);
        }
    };

    @Override public void onCreate() {
        super.onCreate();
        if (!enabled()) {
            Log.i(TAG, "disabled by property");
            return;
        }
        // 行 210：把 Binder 注册到 servicemanager
        ServiceManager.addService(SERVICE_NAME, binder, false /*allowIsolated*/);
        Log.i(TAG, "registered " + SERVICE_NAME);
    }

    @Override public IBinder onBind(Intent intent) {
        return binder;
    }

    private boolean enabled() {
        try {
            Class<?> sp = Class.forName("android.os.SystemProperties");
            return (Boolean) sp.getMethod("getBoolean", String.class, boolean.class)
                    .invoke(null, "persist.sys.demo.binder", false);
        } catch (Throwable t) {
            return false;
        }
    }

    private void enforceCaller() {
        // 生产环境应校验 UID/权限；这里只做示例
        int uid = android.os.Binder.getCallingUid();
        if (uid != android.os.Process.myUid()
                && getPackageManager().checkSignatures(uid, android.os.Process.myUid())
                != android.content.pm.PackageManager.SIGNATURE_MATCH) {
            throw new SecurityException("caller uid " + uid + " not allowed");
        }
    }

    public void notifyEvent(int code, String msg) {
        int n = callbacks.beginBroadcast();
        try {
            for (int i = 0; i < n; i++) {
                try {
                    callbacks.getBroadcastItem(i).onEvent(code, msg);
                } catch (RemoteException ignored) { }
            }
        } finally {
            callbacks.finishBroadcast();
        }
    }
}
```

> `ServiceManager.addService` 是 `@hide` 系统 API，普通 App 编译不过；本 Demo 按系统 App（`platform_apis: true` + platform 签名）编写。

### 5.4 客户端

```java
// src/com/example/demobinder/DemoBinderManager.java
package com.example.demobinder;

import android.os.IBinder;
import android.os.RemoteException;
import android.os.ServiceManager;
import android.util.Log;

public final class DemoBinderManager {
    private static final String TAG = "DemoBinderClient";
    private IDemoBinder service;
    private IBinder.DeathRecipient death;

    public boolean connect() {
        IBinder binder = ServiceManager.getService(DemoBinderService.SERVICE_NAME);
        if (binder == null) {
            Log.w(TAG, "service not found");
            return false;
        }
        try {
            binder.linkToDeath(() -> {
                Log.w(TAG, "service died");
                service = null;
            }, 0);
        } catch (RemoteException e) {
            return false;
        }
        service = IDemoBinder.Stub.asInterface(binder);
        return true;
    }

    public int add(int a, int b) {
        if (service == null) throw new IllegalStateException("not connected");
        try {
            return service.add(a, b);
        } catch (RemoteException e) {
            service = null;
            throw new IllegalStateException("binder died", e);
        }
    }

    public String version() {
        if (service == null) return "disconnected";
        try { return service.getVersion(); }
        catch (RemoteException e) { service = null; return "dead"; }
    }
}
```

### 5.5 编译配置

```bp
// Android.bp
android_app {
    name: "DemoBinderService",
    srcs: ["src/**/*.java", "src/**/*.aidl"],
    platform_apis: true,
    certificate: "platform",
    privileged: true,
    sepolicy: [":demo_binder_sepolicy"],
}

se_policy {
    name: "demo_binder_sepolicy",
    srcs: ["sepolicy/demo_binder.te"],
}
```

### 5.6 SELinux 与 manifest

```text
# sepolicy/service_contexts
vendor.demo.binder u:object_r:demo_binder_service:s0
```

```te
# sepolicy/demo_binder.te（示意，需按基线策略调整）
type demo_binder_service, service_manager_type;

allow platform_app demo_binder_service:service_manager { add find };
allow untrusted_app demo_binder_service:service_manager find;
```

```xml
<!-- AndroidManifest.xml -->
<manifest package="com.example.demobinder">
    <application android:persistent="true">
        <service android:name=".DemoBinderService"
                 android:exported="false"
                 android:directBootAware="true"/>
    </application>
</manifest>
```

**Native 方案补充**（若选 B）：在 `init.rc` 增加

```text
service demo_binder /vendor/bin/hw/demo_binder
    class hal
    user system
    group system
    seclabel u:r:demo_binder:s0
```

并在 native 服务里调用 `defaultServiceManager()->addService(String16("vendor.demo.binder"), binder)`。

## 6. 集成编译

```bash
# 编译
mmm packages/apps/DemoBinderService -j$(nproc)

# 部署（系统 App）
adb root && adb remount
adb push out/target/product/<产品>/system/priv-app/DemoBinderService/DemoBinderService.apk \
    /system/priv-app/DemoBinderService/
adb shell stop && adb shell start
```

**属性开关**：

```bash
adb shell setprop persist.sys.demo.binder true
adb shell getprop persist.sys.demo.binder
```

## 7. 验证方法

```bash
# 1. 服务是否注册
adb shell service list | grep vendor.demo.binder

# 2. 服务端日志
adb logcat -s DemoBinderService DemoBinderClient

# 3. 客户端调用（Demo App/测试按钮）
adb shell am start -n com.example.demobinder/.DemoActivity

# 4. Binder 驱动统计
adb shell cat /sys/kernel/debug/binder/stats 2>/dev/null | head

# 5. 死亡通知
adb shell am force-stop com.example.demobinder
adb logcat -s DemoBinderClient | grep "service died"
```

**预期**：

- `service list` 能看到 `vendor.demo.binder`；
- 客户端 `add(1,2)` 返回 3；
- 杀掉服务进程后客户端打印 `service died`，后续调用抛 `IllegalStateException`；
- 关闭属性并重启服务后，`service list` 不再出现该名字。

## 8. 排错表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| `service list` 没有服务 | 属性关/服务未启动/注册抛异常 | 看 `logcat`、`getprop` | 打开属性、确认 `onCreate` 执行 |
| `SecurityException` | SELinux 拒绝 add/find | `logcat -b all | grep avc` | 补 `service_contexts` 与 allow |
| 客户端 `getService` 为 null | 服务名不一致/注册失败 | 对比常量与 `service list` | 统一名字，检查注册日志 |
| `DeadObjectException` | 服务进程死亡 | 看 `binderDied` 日志 | 重新 `getService`，加重连 |
| 调用卡住/ANR | 服务端 Binder 线程被慢业务占满 | `dumpsys binder`、traces | 慢业务移出 Binder 线程/改 oneway |
| `TransactionTooLargeException` | 参数过大 | 看异常堆栈 | 改用 `SharedMemory`/fd |
| 回调不生效 | `RemoteCallbackList` 未 begin/finish | 看服务端日志 | 按规范遍历回调 |
| 多用户下 App 调不到 | 服务端未在目标用户启动 | `dumpsys activity services --user` | 按用户启动/注册 |

## 9. 风险回退

- **属性开关**：`persist.sys.demo.binder`，默认 `false`；关闭后不注册服务。
- **代码回退**：注释 `ServiceManager.addService` 一行；保留 AIDL 不影响其他模块。
- **SELinux 回退**：删除 `service_contexts` 条目与 `.te` 规则，恢复原策略。
- **崩溃隔离**：服务端 `enforceCaller` 抛异常要在客户端捕获；回调用 `RemoteCallbackList` 防野指针。
- **灰度**：先只在调试版开启，压测 24 小时；确认无 Binder 线程泄漏再上量产。

## 10. 延伸问答

**Q1. 为什么 `ServiceManager.addService` 是隐藏 API？**
A：它直接改全局名字表，普通 App 滥用会污染系统服务命名空间；只允许系统/特权进程使用。

**Q2. Java 服务和 native 服务怎么选？**
A：业务逻辑多、需要 framework API 用 Java；开机早、无 Java 运行时依赖用 native + init.rc。

**Q3. 服务名怎么起？**
A：用反向域名 + 模块名，如 `vendor.demo.binder`；避免与 AOSP 的 `activity`/`window`/`package` 冲突。

**Q4. 客户端怎么处理服务重启？**
A：`linkToDeath` + 重连；不要缓存 `IBinder` 永久使用。

**Q5. 回调接口要注意什么？**
A：用 `RemoteCallbackList` 管理；回调线程是 Binder 线程，不能做重活；客户端死亡要自动清理。

**Q6. 为什么 `service list` 有名字但调用失败？**
A：名字注册成功不代表业务可用；可能 SELinux 拒绝 `find`、服务端线程池满、接口版本不匹配。

**Q7. 怎么限制只有系统 App 能调？**
A：服务端 `Binder.getCallingUid()` + `checkSignatures`/`checkPermission`；SELinux 再按域限制。

**Q8. Binder 服务能传文件吗？**
A：传 fd（`ParcelFileDescriptor`/`SharedMemory`），不要传大 byte[]。

**Q9. 多用户下服务怎么隔离？**
A：服务注册是全局的；业务层按 `Binder.getCallingUserId()` 区分，或每个用户起独立服务进程。

**Q10. 这个 Demo 能直接量产吗？**
A：不能。需补：权限模型、SELinux 完整策略、死亡重连、线程池监控、压力测试、多用户策略。

---

## 附：本 Demo 关键锚点

| 锚点 | 文件 | 行号 |
|---|---|---|
| `ServiceManager.addService` | `frameworks/base/core/java/android/os/ServiceManager.java` | 210 |
| `ServiceManager.listServices` | 同上 | 318 |
| `BinderProxy.transact` | `frameworks/base/core/java/android/os/BinderProxy.java` | 526 |
| `BinderProxy.linkToDeath` | 同上 | 619 |
| `IBinder.transact` | `frameworks/base/core/java/android/os/IBinder.java` | 301 |
| `IBinder.linkToDeath` | 同上 | 340 |
| `ServiceManager::addService` | `frameworks/native/cmds/servicemanager/ServiceManager.cpp` | 295 |
| `ServiceManager::getService` | 同上 | 232 |
| `ServiceManager::listServices` | 同上 | 349 |
| `ProcessState::initWithDriver` | `frameworks/native/libs/binder/ProcessState.cpp` | 84 |
| `IPCThreadState::transact` | `frameworks/native/libs/binder/IPCThreadState.cpp` | 706 |
| `BpBinder::transact` | `frameworks/native/libs/binder/BpBinder.cpp` | 275 |
| `BBinder::onTransact` | `frameworks/native/libs/binder/Binder.cpp` | 595 |
| `Parcel::writeStrongBinder` | `frameworks/native/libs/binder/Parcel.cpp` | 1203 |
| `Parcel::readStrongBinder` | 同上 | 1903 |

---

> 版本差异：本文以 Android 13 为基线；Android 14/15/16 的变化、优点与源码位置见 [Boot 版本演进](../../11_version_diff/Boot版本演进与Android14-16差异.md)。

---

> 模块调试：本模块的 dumpsys、ProtoLog、日志字段解析与排障剧本见 [Boot 调试手册](../../12_debugging/Boot调试手册.md)。
