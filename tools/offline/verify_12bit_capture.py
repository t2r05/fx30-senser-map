# -*- coding: utf-8 -*-
"""一键盘后验证：读一张 ARW，判断它是「14bit 读出 / 12bit 读出×4 / 真 12bit 无损(prec12) / 16bit 容器」。

用途：reg35=2 RAM 试验拍完一张后，直接跑：
    python scripts/verify_12bit_capture.py <拍的.ARW> [<其它.ARW> ...] [--band lo:hi]

判据（与 research 12-10 一致）：在亮部斜率=1 区间，
  - 14bit 读出：distinct 值 GCD=1，每整数可达
  - 12bit 读出左移 2（进 14bit 容器，SOF3 prec=14）：所有值 %4==0，GCD=4
  - 真 12bit 无损文件：SOF3 prec=12、WhiteLevel=4095，值域 0..4095
SOF3 precision / WhiteLevel / BlackLevel 来自文件标签本身（不依赖解码器默认值）。
"""
import argparse, os, sys
from functools import reduce
from math import gcd

HERE = os.path.dirname(os.path.abspath(__file__))
PYLIB = os.path.normpath(os.path.join(HERE, "..", "tmp", "pylib"))
if PYLIB not in sys.path:
    sys.path.insert(0, PYLIB)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import numpy as np
import arw_lossless as A


def header_info(path):
    with open(path, "rb") as f:
        d = f.read()
    bo, raw, roff = A.find_raw_ifd(d)
    if raw is None:
        return {"error": "no raw IFD"}
    off, cnt = raw[0x111][0], raw[0x117][0]
    blks = A.find_blocks(d, off, cnt)
    h = d[off:off + 64]
    m = h.find(b"\xff\xc3")
    prec_sof = h[m + 4] if m >= 0 else None
    return {
        "size": len(d),
        "w": raw[0x100][0], "h": raw[0x101][0],
        "comp": raw[0x103][0], "bps": raw[0x102][0],
        "white": raw.get(0xc61d, (None,))[0],
        "black": list(raw.get(0x7310, ())),
        "tiles": len(blks), "sof3_prec": prec_sof if prec_sof is not None else (blks[0].prec if blks else None),
    }


def band_metrics(a, lo, hi):
    a = a.astype(np.int64)
    m = (a >= lo) & (a < hi)
    n = int(m.sum())
    if n < 1000:
        return None
    sub = a[m]
    vals = np.unique(sub)
    grid = int(reduce(gcd, vals.tolist()))
    steps = np.diff(vals)
    return {
        "n": n, "unique": int(vals.size), "grid": grid,
        "minstep": int(steps.min()) if steps.size else 0,
        "div4": float((sub % 4 == 0).sum() / sub.size),
        "div2": float((sub % 2 == 0).sum() / sub.size),
        "hi_val": int(vals[-1]),
    }


def analyze(path, band_arg=None):
    info = header_info(path)
    import rawpy
    with rawpy.imread(path) as rp:
        a = rp.raw_image.copy()
    dmax = int(a.max())
    prec = info.get("sof3_prec")
    # 选带：按位深/实际最大值挑默认亮部区间
    if band_arg:
        bands = [tuple(int(x) for x in band_arg.split(":"))]
    elif prec == 12 or dmax <= 4200:
        bands = [(550, 1000), (300, 2600), (120, 900)]
    elif prec == 16 or dmax > 20000:
        bands = [(8800, 16000), (4000, 20000), (1000, 8000)]
    else:
        bands = [(2200, 4000), (800, 4200), (300, 2200)]
    bm = None; used = None
    for b in bands:
        bm = band_metrics(a, b[0], b[1])
        if bm:
            used = b
            break
    distinct = int(np.unique(a).size)
    all_vals = np.unique(a)

    # 结论
    out = {"file": os.path.basename(path), "size": info["size"], "w": info["w"], "h": info["h"],
           "comp": info["comp"], "bps": info["bps"], "sof3_prec": prec,
           "white": info["white"], "black": info["black"], "tiles": info["tiles"],
           "max": dmax, "distinct": distinct, "band": used, "band_stats": bm}
    if info["comp"] != 7:
        out["verdict"] = "不是无损压缩 RAW（Compression=%s）" % info["comp"]
    elif prec == 12 and info["white"] == 4095 and dmax <= 4095:
        out["verdict"] = "真 12bit 无损文件：SOF3 prec=12，WhiteLevel=4095，值域 0..%d" % dmax
    elif prec == 14 and bm and bm["grid"] >= 4 and bm["div4"] > 0.999:
        out["verdict"] = "12bit 读出左移 2（14bit 容器内步长 %d；reg35=2 生效特征）" % bm["grid"]
    elif prec == 14 and dmax <= 4120:
        out["verdict"] = "12bit 值域(0..%d) 在 prec=14 容器：读出已是 12bit，但值未左移（编码器/传感器未按 4 格点）" % dmax
    elif prec == 14 and bm and bm["grid"] == 1:
        out["verdict"] = "14bit 读出（原厂状态：整数格点）"
    elif prec == 16:
        out["verdict"] = "16bit 容器（SOF3 prec=16，WhiteLevel=%s）" % info["white"]
    else:
        out["verdict"] = "未归类：prec=%s grid=%s max=%d" % (prec, bm["grid"] if bm else None, dmax)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--band", default=None, help="亮部区间 lo:hi（默认按文件位深自动选）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    res = []
    for f in args.files:
        try:
            r = analyze(f, args.band)
        except Exception as e:
            print("%-34s ERROR %s: %s" % (os.path.basename(f), type(e).__name__, e))
            continue
        res.append(r)
        bm = r["band_stats"]
        print("== %s" % r["file"])
        print("   file: size=%d  6656x4608? %s  comp=%s bps=%s  SOF3prec=%s  white=%s  black=%s"
              % (r["size"], (r["w"], r["h"]), r["comp"], r["bps"], r["sof3_prec"], r["white"], r["black"]))
        print("   raw : max=%d distinct=%d" % (r["max"], r["distinct"]))
        if bm:
            print("   band %s: n=%d unique=%d grid=%d minstep=%d div4=%.4f div2=%.4f"
                  % (r["band"], bm["n"], bm["unique"], bm["grid"], bm["minstep"], bm["div4"], bm["div2"]))
        else:
            print("   band: 区间内像素不足（用 --band 指定亮部区间）")
        print("   -> %s" % r["verdict"])
    if args.json:
        import json
        print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
