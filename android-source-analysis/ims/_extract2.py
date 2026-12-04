# -*- coding: utf-8 -*-
import re, os, json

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

refs = []
for rel in FILES:
    p = os.path.join(BASE, rel)
    with open(p, 'r', encoding='utf-8', errors='replace') as f:
        for i, ln in enumerate(f, 1):
            text = ln.rstrip('\r\n')
            for m in pat1.finditer(text):
                src, num = m.group(1), int(m.group(2))
                # capture a window after the match up to 60 chars for symbol hint
                after = text[m.end():m.end()+60]
                before = text[max(0,m.start()-40):m.start()]
                refs.append({"md": rel, "mdline": i, "src": src, "num": num,
                             "before": before, "after": after, "full": text.strip()})

json.dump(refs, open(os.path.join(BASE,"_refs.json"),"w",encoding="utf-8"), ensure_ascii=False, indent=0)

# unique per src
from collections import defaultdict
bysrc = defaultdict(set)
for r in refs:
    bysrc[r["src"]].add(r["num"])
print("total refs:", len(refs))
print("src files:", len(bysrc))
print("unique (src,line):", sum(len(v) for v in bysrc.values()))
