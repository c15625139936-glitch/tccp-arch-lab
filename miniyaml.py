#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
miniyaml —— 只认本项目用到的那部分 YAML 子集，零依赖。

为什么不用 pyyaml：
  macOS + Homebrew Python 3.12+ 默认 EXTERNALLY-MANAGED，pip install 会被拦；
  为了一个 yaml 逼用户建 venv、每次开会话先 activate，不值得。

支持：嵌套映射、块序列（含 - 开头的多行映射项）、流式映射 {}、流式列表 []、
      单双引号字符串、行内 # 注释、布尔、整数、浮点。
不支持（本项目也不用）：多文档、锚点/别名、多行标量 | >、复杂键。

安全网：全部脚本通过 ylib.load_spec() 读取，它会打印解析摘要；
       摘要与仓库里 arch/spec.digest.json 的参考值不一致就直接中止，
       不会出现"解析歪了但数字照算"的静默错误。
"""


def _strip_comment(line):
    out, q = [], None
    for i, ch in enumerate(line):
        if q:
            out.append(ch)
            if ch == q:
                q = None
        elif ch in "\"'":
            q = ch
            out.append(ch)
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()


def _scalar(tok):
    t = tok.strip()
    if t == "" or t in ("null", "~", "Null", "NULL"):
        return None
    if len(t) >= 2 and t[0] in "\"'" and t[-1] == t[0]:
        return t[1:-1]
    if t in ("true", "True", "TRUE"):
        return True
    if t in ("false", "False", "FALSE"):
        return False
    try:
        if t.lstrip("+-").isdigit():
            return int(t)
    except ValueError:
        pass
    try:
        return float(t)
    except ValueError:
        return t


def _split_top(s, sep, maxsplit=-1):
    """在括号外、引号外的 sep 处切分。"""
    parts, buf, depth, q, n = [], [], 0, None, 0
    for ch in s:
        if q:
            buf.append(ch)
            if ch == q:
                q = None
            continue
        if ch in "\"'":
            q = ch
            buf.append(ch)
        elif ch in "{[(":
            depth += 1
            buf.append(ch)
        elif ch in "}])":
            depth -= 1
            buf.append(ch)
        elif ch == sep and depth == 0 and (maxsplit < 0 or n < maxsplit):
            parts.append("".join(buf))
            buf = []
            n += 1
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def _split_kv(s):
    seg = _split_top(s, ":", 1)
    if len(seg) == 1:
        return _scalar(seg[0]), ""      # 纯标量项（序列里的 - foo）
    k, v = seg[0].strip(), seg[1].strip()
    k = _scalar(k)
    return k, v


def _has_top_colon(s):
    return len(_split_top(s, ":", 1)) == 2


def _flow(s):
    s = s.strip()
    if s.startswith("{") and s.endswith("}"):
        d = {}
        for part in _split_top(s[1:-1], ","):
            if not part.strip():
                continue
            k, v = _split_kv(part)
            d[k] = _flow(v) if v != "" else None
        return d
    if s.startswith("[") and s.endswith("]"):
        return [_flow(x) for x in _split_top(s[1:-1], ",") if x.strip() != ""]
    return _scalar(s)


def _parse_block(lines, i, indent):
    if i >= len(lines):
        return None, i
    if lines[i][1].startswith("- "):
        return _parse_seq(lines, i, indent)
    return _parse_map(lines, i, indent)


def _parse_map(lines, i, indent):
    d = {}
    while i < len(lines):
        ind, txt = lines[i]
        if ind != indent or txt.startswith("- "):
            break
        k, v = _split_kv(txt)
        i += 1
        if v != "":
            d[k] = _flow(v)
        elif i < len(lines) and lines[i][0] > indent:
            d[k], i = _parse_block(lines, i, lines[i][0])
        else:
            d[k] = None
    return d, i


def _parse_seq(lines, i, indent):
    out = []
    while i < len(lines):
        ind, txt = lines[i]
        if ind != indent or not txt.startswith("- "):
            break
        body = txt[2:].strip()
        i += 1
        if body.startswith("{") or body.startswith("["):
            out.append(_flow(body))
            while i < len(lines) and lines[i][0] > indent:
                i += 1                      # 流式项后面不该有续行，有就跳过
            continue
        if _has_top_colon(body):
            item = {}
            k, v = _split_kv(body)
            if v != "":
                item[k] = _flow(v)
            elif i < len(lines) and lines[i][0] > indent:
                item[k], i = _parse_block(lines, i, lines[i][0])
            else:
                item[k] = None
            while i < len(lines) and lines[i][0] > indent:
                ind2, txt2 = lines[i]
                k2, v2 = _split_kv(txt2)
                i += 1
                if v2 != "":
                    item[k2] = _flow(v2)
                elif i < len(lines) and lines[i][0] > ind2:
                    item[k2], i = _parse_block(lines, i, lines[i][0])
                else:
                    item[k2] = None
            out.append(item)
        else:
            out.append(_flow(body))
            while i < len(lines) and lines[i][0] > indent:
                i += 1
    return out, i


def _depth(s):
    """返回 (括号深度, 是否还在引号里)，用来识别跨行的流式集合。"""
    d, q = 0, None
    for ch in s:
        if q:
            if ch == q:
                q = None
        elif ch in "\"'":
            q = ch
        elif ch in "{[(":
            d += 1
        elif ch in "}])":
            d -= 1
    return d, q is not None


def load(text):
    raw = []
    for line in text.splitlines():
        s = _strip_comment(line)
        if not s.strip():
            continue
        raw.append((len(s) - len(s.lstrip(" ")), s.strip()))

    # 把跨行的流式集合（[ ... 或 { ... 没在本行闭合）合并成一行
    lines, i = [], 0
    while i < len(raw):
        ind, txt = raw[i]
        d, inq = _depth(txt)
        while (d > 0 or inq) and i + 1 < len(raw):
            i += 1
            txt = txt + " " + raw[i][1]
            d, inq = _depth(txt)
        lines.append((ind, txt))
        i += 1

    if not lines:
        return None
    val, _ = _parse_block(lines, 0, lines[0][0])
    return val
