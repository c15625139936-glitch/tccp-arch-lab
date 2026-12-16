#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ylib.load_spec —— 所有脚本统一从这里读架构声明。

行为：
  1. 有 pyyaml 就用 pyyaml，没有就退到 miniyaml（零依赖）。
  2. 解析后算摘要（规范化 JSON 的 sha256），和 arch/spec.digest.json 的参考值比对。
     不一致 = 两个解析器对同一份文件读出了不同结构 → 直接中止。
     这道保险是为了防止"解析歪了但数字照算"的静默错误。
  3. 摘要一致则按参考值放行，无论是哪个引擎解析的。

用法：
  from ylib import load_spec
  y = load_spec("arch/topology.yaml")
"""
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DIGEST_FILE = ROOT / "arch" / "spec.digest.json"


def digest(obj):
    blob = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _engine():
    try:
        import yaml  # noqa
        return "pyyaml", lambda t: yaml.safe_load(t)
    except ImportError:
        import miniyaml
        return "miniyaml", miniyaml.load


def load_spec(path, quiet=False):
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    name = p.name
    engine, parser = _engine()
    spec = parser(p.read_text(encoding="utf-8"))
    if not isinstance(spec, dict):
        raise SystemExit(f"[spec] 解析结果不是映射，文件有问题：{p}")
    d = digest(spec)

    ref = {}
    if DIGEST_FILE.exists():
        try:
            ref = json.loads(DIGEST_FILE.read_text(encoding="utf-8"))
        except Exception:
            ref = {}
    expect = ref.get(name)
    if expect and d != expect:
        raise SystemExit(
            f"[spec] 解析摘要对不上：{name}\n"
            f"       {engine} 解析得到 {d}，参考值 {expect}\n"
            f"       这说明解析结果和设计不一致，后面的数字全部不可信，已中止。\n"
            f"       修法：确认 topology 确实被正确解析，再更新 arch/spec.digest.json")
    if not quiet:
        print(f"[spec] {name}  engine={engine}  digest={d}"
              + ("  ✅ 与参考值一致" if expect else "  （无参考值，跳过比对）"))
    return spec


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("用法: python3 -B ylib.py <spec.yaml> [--write-digest]")
    if "--write-digest" in sys.argv:
        p = Path(sys.argv[1])
        spec = _engine()[1](p.read_text(encoding="utf-8"))
        ref = json.loads(DIGEST_FILE.read_text(encoding="utf-8")) if DIGEST_FILE.exists() else {}
        ref[p.name] = digest(spec)
        DIGEST_FILE.write_text(json.dumps(ref, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[spec] 已写入参考摘要 {p.name} = {ref[p.name]}（engine={_engine()[0]}）")
    else:
        load_spec(sys.argv[1])
