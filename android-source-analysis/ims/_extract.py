# -*- coding: utf-8 -*-
import re, os, json, sys

BASE = r"D:/lzxDChaserGithub/AndroidSourceMaster/android-source-analysis/ims"
FILES = [
 "01_launch/IMS启动与体系结构.md",
 "02_eventhub/EventHub与输入设备节点.md",
 "03_input_reader/InputReader与事件加工.md",
 "04_input_dispatcher/InputDispatcher分发机制.md",
 "05_focus_target/焦点与窗口目标选择.md",
 "06_input_channel/InputChannel跨进程通道.md",
 "07_app_receive/应用侧事件接收与分发.md",
 "08_input_anr/输入ANR与超时机制.md",
 "09_injection_keymap/事件注入与按键映射.md",
 "10_latency_perf/输入延迟与性能分析.md",
 "13_customization/InputManagerService深度定制实战.md",
]

pat1 = re.compile(r'([A-Za-z0-9_]+\.(?:java|cpp|h|aidl|xml))\D{0,6}(\d{2,5})')
pat2 = re.compile(r'行\s*(\d{2,5})')

allrefs = {}  # (file, src, lineno) -> list of (mdline, context)
for rel in FILES:
    p = os.path.join(BASE, rel)
    with open(p, 'r', encoding='utf-8', errors='replace') as f:
        lines = f.readlines()
    for i, ln in enumerate(lines, 1):
        text = ln.rstrip('\r\n')
        for m in pat1.finditer(text):
            src, num = m.group(1), int(m.group(2))
            allrefs.setdefault((rel, src, num), []).append((i, text.strip()[:120]))

# print grouped by source file
by_src = {}
for (rel, src, num), occ in allrefs.items():
    by_src.setdefault(src, []).append((rel, num, occ))

for src in sorted(by_src):
    print("="*80)
    print("SRC:", src)
    entries = by_src[src]
    seen = set()
    for rel, num, occ in sorted(entries, key=lambda x: x[1]):
        key=(rel,num)
        if key in seen: continue
        seen.add(key)
        mdline, ctx = occ[0]
        print(f"  [{rel.split('/')[0]}] L{mdline} -> {num} | {ctx}")
