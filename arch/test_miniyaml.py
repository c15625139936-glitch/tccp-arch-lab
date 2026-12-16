#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
解析器自检：miniyaml 与 pyyaml 对同一份声明必须读出完全一致的结构。

机器上装了 pyyaml 才跑；没装就跳过（这本身不算失败——正式链路走 miniyaml）。
CI 里会跑，用来保证"零依赖降级"不会悄悄改变数字。

用法：python3 -B arch/test_miniyaml.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import miniyaml  # noqa: E402

try:
    import yaml
except ImportError:
    print("[skip] 本机没有 pyyaml，跳过一致性自检（正式链路用 miniyaml，已有摘要比对兜底）")
    raise SystemExit(0)

SPECS = sorted((ROOT / "arch").glob("*.yaml"))
bad = 0
for p in SPECS:
    txt = p.read_text(encoding="utf-8")
    a, b = yaml.safe_load(txt), miniyaml.load(txt)
    same = a == b
    print(f"{'OK  ' if same else 'DIFF'} {p.name}"
          f"（pyyaml {len(json.dumps(a, ensure_ascii=False))} 字节）")
    if not same:
        bad += 1
        keys_a, keys_b = set(a or {}), set(b or {})
        if keys_a != keys_b:
            print("   顶层键差异:", keys_a ^ keys_b)
print(f"--- {len(SPECS) - bad}/{len(SPECS)} 一致")
raise SystemExit(0 if bad == 0 else 1)
