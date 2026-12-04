# -*- coding: utf-8 -*-
import json
from collections import defaultdict

ROOT = "~/aosp"
PATH = {
 "AMS.java": "frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java",
 "ActivityManagerService.java": "frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java",
 "ActivityRecord.java": "frameworks/base/services/core/java/com/android/server/wm/ActivityRecord.java",
 "ActivityTaskManagerService.java": "frameworks/base/services/core/java/com/android/server/wm/ActivityTaskManagerService.java",
 "AnrController.java": "frameworks/base/services/core/java/com/android/server/wm/AnrController.java",
 "AnrTracker.cpp": "frameworks/native/services/inputflinger/dispatcher/AnrTracker.cpp",
 "AnrTracker.h": "frameworks/native/services/inputflinger/dispatcher/AnrTracker.h",
 "DecorView.java": "frameworks/base/core/java/com/android/internal/policy/DecorView.java",
 "DisplayManagerService.java": "frameworks/base/services/core/java/com/android/server/display/DisplayManagerService.java",
 "EventHub.cpp": "frameworks/native/services/inputflinger/reader/EventHub.cpp",
 "EventHub.h": "frameworks/native/services/inputflinger/reader/include/EventHub.h",
 "FocusResolver.cpp": "frameworks/native/services/inputflinger/dispatcher/FocusResolver.cpp",
 "FocusResolver.h": "frameworks/native/services/inputflinger/dispatcher/FocusResolver.h",
 "FrameTimeline.cpp": "frameworks/native/services/surfaceflinger/FrameTimeline/FrameTimeline.cpp",
 "IInputConstants.aidl": "frameworks/native/libs/input/android/os/IInputConstants.aidl",
 "IMS.java": "frameworks/base/services/core/java/com/android/server/input/InputManagerService.java",
 "InputManagerService.java": "frameworks/base/services/core/java/com/android/server/input/InputManagerService.java",
 "NativeInputManagerService.java": "frameworks/base/services/core/java/com/android/server/input/NativeInputManagerService.java",
 "InjectionState.cpp": "frameworks/native/services/inputflinger/dispatcher/InjectionState.cpp",
 "Input.h": "frameworks/native/include/input/Input.h",
 "InputChannel.java": "frameworks/base/core/java/android/view/InputChannel.java",
 "InputConstants.java": "frameworks/base/core/java/android/os/InputConstants.java",
 "InputDevice.cpp": "frameworks/native/services/inputflinger/reader/InputDevice.cpp",
 "InputDevice.h": "frameworks/native/services/inputflinger/reader/include/InputDevice.h",
 "InputDispatcher.cpp": "frameworks/native/services/inputflinger/dispatcher/InputDispatcher.cpp",
 "InputDispatcher.h": "frameworks/native/services/inputflinger/dispatcher/InputDispatcher.h",
 "InputDispatcherFactory.cpp": "frameworks/native/services/inputflinger/dispatcher/InputDispatcherFactory.cpp",
 "InputEventInjectionResult.aidl": "frameworks/native/libs/input/android/os/InputEventInjectionResult.aidl",
 "InputEventInjectionSync.aidl": "frameworks/native/libs/input/android/os/InputEventInjectionSync.aidl",
 "InputEventReceiver.java": "frameworks/base/core/java/android/view/InputEventReceiver.java",
 "InputEventTimeline.cpp": "frameworks/native/services/inputflinger/dispatcher/InputEventTimeline.cpp",
 "InputEventTimeline.h": "frameworks/native/services/inputflinger/dispatcher/InputEventTimeline.h",
 "InputListener.cpp": "frameworks/native/services/inputflinger/InputListener.cpp",
 "InputManager.cpp": "frameworks/native/services/inputflinger/InputManager.cpp",
 "InputManager.h": "frameworks/native/services/inputflinger/InputManager.h",
 "InputManager.java": "frameworks/base/core/java/android/hardware/input/InputManager.java",
 "InputManagerCallback.java": "frameworks/base/services/core/java/com/android/server/wm/InputManagerCallback.java",
 "InputMonitor.java": "frameworks/base/core/java/android/view/InputMonitor.java",
 "InputReader.cpp": "frameworks/native/services/inputflinger/reader/InputReader.cpp",
 "InputReader.h": "frameworks/native/services/inputflinger/reader/include/InputReader.h",
 "InputReaderFactory.cpp": "frameworks/native/services/inputflinger/reader/InputReaderFactory.cpp",
 "InputState.cpp": "frameworks/native/services/inputflinger/dispatcher/InputState.cpp",
 "InputState.h": "frameworks/native/services/inputflinger/dispatcher/InputState.h",
 "InputThread.cpp": "frameworks/native/services/inputflinger/InputThread.cpp",
 "InputTransport.cpp": "frameworks/native/libs/input/InputTransport.cpp",
 "InputTransport.h": "frameworks/native/include/input/InputTransport.h",
 "KeyCharacterMap.cpp": "frameworks/native/libs/input/KeyCharacterMap.cpp",
 "KeyCharacterMap.java": "frameworks/base/core/java/android/view/KeyCharacterMap.java",
 "KeyEvent.java": "frameworks/base/core/java/android/view/KeyEvent.java",
 "KeyLayoutMap.cpp": "frameworks/native/libs/input/KeyLayoutMap.cpp",
 "KeyboardInputMapper.cpp": "frameworks/native/services/inputflinger/reader/mapper/KeyboardInputMapper.cpp",
 "LatencyAggregator.cpp": "frameworks/native/services/inputflinger/dispatcher/LatencyAggregator.cpp",
 "LatencyAggregator.h": "frameworks/native/services/inputflinger/dispatcher/LatencyAggregator.h",
 "LatencyTracker.cpp": "frameworks/native/services/inputflinger/dispatcher/LatencyTracker.cpp",
 "LatencyTracker.h": "frameworks/native/services/inputflinger/dispatcher/LatencyTracker.h",
 "PhoneWindowManager.java": "frameworks/base/services/core/java/com/android/server/policy/PhoneWindowManager.java",
 "SurfaceControl.java": "frameworks/base/core/java/android/view/SurfaceControl.java",
 "SystemServer.java": "frameworks/base/services/java/com/android/server/SystemServer.java",
 "TouchInputMapper.cpp": "frameworks/native/services/inputflinger/reader/mapper/TouchInputMapper.cpp",
 "TouchState.h": "frameworks/native/services/inputflinger/dispatcher/TouchState.h",
 "TouchedWindow.h": "frameworks/native/services/inputflinger/dispatcher/TouchedWindow.h",
 "UnwantedInteractionBlocker.cpp": "frameworks/native/services/inputflinger/UnwantedInteractionBlocker.cpp",
 "ViewRootImpl.java": "frameworks/base/core/java/android/view/ViewRootImpl.java",
 "WindowManagerService.java": "frameworks/base/services/core/java/com/android/server/wm/WindowManagerService.java",
 "WindowProcessController.java": "frameworks/base/services/core/java/com/android/server/wm/WindowProcessController.java",
 "WindowState.java": "frameworks/base/services/core/java/com/android/server/wm/WindowState.java",
 "android_view_InputChannel.cpp": "frameworks/base/core/jni/android_view_InputChannel.cpp",
 "android_view_InputEventReceiver.cpp": "frameworks/base/core/jni/android_view_InputEventReceiver.cpp",
 "com_android_server_input_InputManagerService.cpp": "frameworks/base/services/core/jni/com_android_server_input_InputManagerService.cpp",
}

refs = json.load(open("_refs.json", encoding="utf-8"))
bysrc = defaultdict(set)
for r in refs:
    bysrc[r["src"]].add(r["num"])

out = []
out.append("#!/bin/bash")
for src in sorted(bysrc):
    if src not in PATH:
        out.append(f'echo "###MISSINGPATH: {src}"')
        continue
    nums = sorted(bysrc[src])
    sel = ";".join(f"{n}p" for n in nums)
    out.append(f'echo "###SRC: {src}  ({len(nums)} anchors)"')
    out.append(f'ssh aosp-host "nl -ba {ROOT}/{PATH[src]} | sed -n \'{sel}\'" 2>&1 | grep -v WARNING')
open("_verify.sh","w",encoding="utf-8",newline="\n").write("\n".join(out))
print("written _verify.sh, srcs:", len(bysrc))
