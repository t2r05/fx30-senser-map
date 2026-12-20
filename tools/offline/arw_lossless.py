# -*- coding: utf-8 -*-
"""Sony 无损 ARW（SOF3, 256x256x4 分量/块）解析与编解码原型。

结构（来自 TR_01509.ARW 实测）：
  strip = 多个独立无损 JPEG 流拼接，每流:
    SOI | SOF3(prec,h=256,w=256,ncomp=4) | DHT(DC0) | SOS(4 comps, Ss=1, Se=0, AhAl=0) | 熵 | EOI
  每块 4 个 256x256 分量 = 512x512 Bayer tile 的 4 个相位 (RGGB)。
  块数 = (W/512)*(H/512) = 117。
"""
import os, struct, sys

import numpy as np

# ---------------- TIFF helpers ----------------

TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}


def read_entries(d, off, bo):
    n = struct.unpack_from(bo + "H", d, off)[0]
    out = {}
    order = []
    for i in range(n):
        e = off + 2 + i * 12
        tag, typ, cnt = struct.unpack_from(bo + "HHI", d, e)
        size = TYPE_SIZE.get(typ, 1) * cnt
        if size <= 4:
            raw = d[e + 8:e + 8 + size]
        else:
            p = struct.unpack_from(bo + "I", d, e + 8)[0]
            raw = d[p:p + size]
        if typ == 3:
            val = struct.unpack(bo + "%dH" % cnt, raw)
        elif typ == 4:
            val = struct.unpack(bo + "%dI" % cnt, raw)
        elif typ == 1:
            val = tuple(raw)
        elif typ == 6:
            val = struct.unpack(bo + "%db" % cnt, raw)
        elif typ == 9:
            val = struct.unpack(bo + "%di" % cnt, raw)
        elif typ == 2:
            val = raw.rstrip(b"\0")
        else:
            val = (raw,)
        out[tag] = val
        order.append((tag, typ, cnt, e, size))
    nxt = struct.unpack_from(bo + "I", d, off + 2 + n * 12)[0]
    return out, nxt, order


def find_raw_ifd(d):
    bo = "<" if d[:2] == b"II" else ">"
    ifd0 = struct.unpack_from(bo + "I", d, 4)[0]
    seen = set(); queue = [ifd0]; raw = None; raw_off = None
    while queue:
        off = queue.pop(0)
        if off in seen or off <= 0 or off + 2 > len(d):
            continue
        seen.add(off)
        try:
            t, nxt, _ = read_entries(d, off, bo)
        except Exception:
            continue
        if nxt:
            queue.append(nxt)
        if 0x14A in t:
            v = t[0x14A]
            queue.extend(v if isinstance(v, tuple) else [v])
        if t.get(0xFE, (1,))[0] == 0 and 0x111 in t and 0x100 in t:
            w = t[0x100][0]
            h = t[0x101][0]
            if raw is None or w * h > raw[0x100][0] * raw[0x101][0]:
                raw = t; raw_off = off
    return bo, raw, raw_off


# ---------------- Huffman / bit reader ----------------

def build_huff(counts, symbols):
    """Return dict (length, code) -> symbol and max length."""
    codes = {}
    code = 0
    k = 0
    for ln in range(1, 17):
        for _ in range(counts[ln - 1]):
            codes[(ln, code)] = symbols[k]
            code += 1
            k += 1
        code <<= 1
    return codes


class BitReader:
    __slots__ = ("buf", "pos", "n", "bitbuf", "bitcnt")

    def __init__(self, buf, pos, end):
        self.buf = buf; self.pos = pos; self.n = end
        self.bitbuf = 0; self.bitcnt = 0

    def fill(self, need):
        buf = self.buf; pos = self.pos; n = self.n
        bb = self.bitbuf; bc = self.bitcnt
        while bc < need and pos < n:
            b = buf[pos]; pos += 1
            if b == 0xFF:
                b2 = buf[pos] if pos < n else 0
                if b2 == 0x00:
                    pos += 1
                elif 0xD0 <= b2 <= 0xD7:
                    pos += 1
                    continue
                else:
                    # marker：流结束
                    pos = n
                    break
            bb = (bb << 8) | b
            bc += 8
        self.pos = pos; self.bitbuf = bb; self.bitcnt = bc

    def get_bits(self, k):
        if k == 0:
            return 0
        if self.bitcnt < k:
            self.fill(k)
            if self.bitcnt < k:
                raise EOFError("bitstream overrun (need %d have %d)" % (k, self.bitcnt))
        self.bitcnt -= k
        v = (self.bitbuf >> self.bitcnt) & ((1 << k) - 1)
        self.bitbuf &= (1 << self.bitcnt) - 1
        return v

    def get_huff(self, codes, maxlen=16):
        if self.bitcnt < maxlen:
            self.fill(maxlen)
        code = 0
        lim = min(maxlen, self.bitcnt)
        for ln in range(1, lim + 1):
            bit = (self.bitbuf >> (self.bitcnt - ln)) & 1
            code = (code << 1) | bit
            s = codes.get((ln, code))
            if s is not None:
                self.bitcnt -= ln
                self.bitbuf &= (1 << self.bitcnt) - 1
                return s
        raise ValueError("bad huffman code")


def ext_diff(bits, s):
    if s == 0:
        return 0
    v = bits & ((1 << s) - 1)
    if v < (1 << (s - 1)):
        v -= (1 << s) - 1
    return v


# ---------------- block parse / decode ----------------

class JBlock:
    pass


def parse_block(d, off):
    """off 指向 SOI (FF D8)。返回 JBlock（含熵范围与 EOI 后填充）。"""
    if d[off:off + 2] != b"\xff\xd8":
        raise ValueError("no SOI at %#x" % off)
    b = JBlock(); b.start = off
    pos = off + 2
    prec = w = h = ns = None
    counts = symbols = None
    b.ss = 1; b.se = 0
    while True:
        if d[pos] != 0xFF:
            raise ValueError("expected marker at %#x got %02x" % (pos, d[pos]))
        while d[pos] == 0xFF:
            pos += 1
        m = d[pos]; pos += 1
        if m == 0xD9:
            raise ValueError("unexpected EOI before SOS")
        ln = struct.unpack_from(">H", d, pos)[0]
        body = d[pos + 2:pos + ln]
        if m == 0xC3:
            prec = body[0]; h, w = struct.unpack_from(">HH", body, 1); ns = body[5]
            # comp ids
            comps = [(body[6 + 3 * i], body[7 + 3 * i] >> 4, body[7 + 3 * i] & 15) for i in range(ns)]
            b.comps = comps
        elif m == 0xC4:
            k = 0
            while k < len(body):
                tc_th = body[k]; cnts = list(body[k + 1:k + 17]); total = sum(cnts)
                syms = list(body[k + 17:k + 17 + total])
                k += 17 + total
                if tc_th == 0:
                    counts, symbols = cnts, syms
                else:
                    raise ValueError("non-DC huffman table")
        elif m == 0xDA:
            nsel = body[0]
            sels = [(body[1 + 2 * i], body[2 + 2 * i]) for i in range(nsel)]
            b.ss, b.se, ahal = body[1 + 2 * nsel], body[2 + 2 * nsel], body[3 + 2 * nsel]
            pos += ln
            b.ent_start = pos
            # scan entropy: FF00 and RSTn allowed; other FFxx ends
            p = pos
            n = len(d)
            while p < n - 1:
                if d[p] == 0xFF:
                    q = p + 1
                    while q < n and d[q] == 0xFF:
                        q += 1
                    if q >= n:
                        p = q; break
                    m2 = d[q]
                    if m2 == 0x00 or (0xD0 <= m2 <= 0xD7):
                        p = q + 1
                        continue
                    break
                p += 1
            b.ent_end = p
            # expect EOI at p (may be preceded by extra FFs)
            if d[p:p + 2] != b"\xff\xd9":
                raise ValueError("expected EOI at %#x got %s" % (p, d[p:p + 4].hex()))
            b.end = p + 2
            break
        pos += ln
    b.prec = prec; b.w = w; b.h = h; b.ns = ns
    b.huff = build_huff(counts, symbols)
    b.counts = counts; b.symbols = symbols
    b.maxlen = max(i + 1 for i, c in enumerate(counts) if c > 0)
    return b


def find_blocks(d, strip_off, strip_len):
    """按 SOI+SOF3 找到 strip 内全部块并解析。"""
    blks = []
    pos = strip_off
    end = strip_off + strip_len
    pat = b"\xff\xd8\xff\xc3"
    while True:
        i = d.find(pat, pos, end)
        if i < 0:
            break
        try:
            b = parse_block(d, i)
        except Exception as ex:
            print("parse fail at", hex(i), ex)
            pos = i + 4
            continue
        blks.append(b)
        pos = i + 4
    return blks


def decode_block(d, b, comps_out=None):
    """解码一块（逐像素交错 4 分量）。返回 [comp0, comp1, comp2, comp3]，各为 h*w 行优先 list。"""
    br = BitReader(d, b.ent_start, b.ent_end)
    P = b.prec
    w, h = b.w, b.h
    ns = b.ns
    codes = b.huff; ml = b.maxlen
    mask = (1 << P) - 1
    half = 1 << (P - 1)
    outs = [[0] * (w * h) for _ in range(ns)]
    prev = [half] * ns               # 各分量上一行首样本
    for r in range(h):
        cur0 = [0] * ns
        base = r * w
        for c in range(w):
            for k in range(ns):
                s = br.get_huff(codes, ml)
                if s:
                    v = br.get_bits(s)
                    diff = v - ((1 << s) - 1) if v < (1 << (s - 1)) else v
                else:
                    diff = 0
                if r == 0:
                    pred = half if c == 0 else outs[k][base + c - 1]
                elif c == 0:
                    pred = prev[k]
                else:
                    pred = outs[k][base + c - 1]
                val = (pred + diff) & mask
                outs[k][base + c] = val
        for k in range(ns):
            prev[k] = outs[k][base]
    return outs


# ---------------- 编码器（原型） ----------------

ORIG_COUNTS = [0, 1, 4, 2, 3, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0]
ORIG_SYMBOLS = [7, 8, 6, 5, 9, 4, 10, 3, 11, 2, 0, 1, 12, 13, 14]
# 16bit 用表：在 len=11 加 2 个码字给类别 15、16（Kraft 和正好 1.0）
WIDE_COUNTS = [0, 1, 4, 2, 3, 1, 1, 1, 1, 1, 2, 0, 0, 0, 0, 0]
WIDE_SYMBOLS = ORIG_SYMBOLS + [15, 16]


def make_encode_table(counts, symbols):
    enc = {}
    code = 0
    k = 0
    for ln in range(1, 17):
        for _ in range(counts[ln - 1]):
            enc[symbols[k]] = (ln, code)
            code += 1
            k += 1
        code <<= 1
    return enc


def build_header(P, counts, symbols, w=256, h=256, ss=1):
    body = bytes([P]) + struct.pack(">HH", h, w) + bytes([4]) + \
        b"".join(bytes([i + 1, 0x11, 0x00]) for i in range(4))
    sof = b"\xff\xc3" + struct.pack(">H", 2 + len(body)) + body
    body = bytes([0]) + bytes(counts) + bytes(symbols)
    dht = b"\xff\xc4" + struct.pack(">H", 2 + len(body)) + body
    body = bytes([4]) + b"".join(bytes([i + 1, 0]) for i in range(4)) + bytes([ss, 0, 0])
    sos = b"\xff\xda" + struct.pack(">H", 2 + len(body)) + body
    return b"\xff\xd8" + sof + dht + sos


def encode_block(mosaic, P, enc_tab, w=256, h=256):
    """mosaic: (512,512) uint16；返回该块的熵编码字节（不含头尾 marker）。"""
    half = 1 << (P - 1)
    comps = []
    for k in range(4):
        dy, dx = k >> 1, k & 1
        comps.append(mosaic[dy::2, dx::2].reshape(-1).tolist())
    out = bytearray()
    acc = 0
    nb = 0
    for r in range(h):
        base = r * w
        for c in range(w):
            idx = base + c
            for k in range(4):
                a = comps[k]
                v = a[idx]
                if c == 0:
                    pred = half if r == 0 else a[base - w]
                else:
                    pred = a[idx - 1]
                diff = v - pred
                if diff == 0:
                    ln, cd = enc_tab[0]
                    acc = (acc << ln) | cd
                    nb += ln
                else:
                    if diff > 0:
                        s = diff.bit_length()
                        vv = diff
                    else:
                        s = (-diff).bit_length()
                        vv = diff + (1 << s) - 1
                    ln, cd = enc_tab[s]
                    acc = (acc << (ln + s)) | (cd << s) | vv
                    nb += ln + s
                while nb >= 8:
                    nb -= 8
                    by = (acc >> nb) & 0xFF
                    out.append(by)
                    if by == 0xFF:
                        out.append(0)
                    acc &= (1 << nb) - 1
    if nb:
        pad = 8 - nb
        by = ((acc << pad) | ((1 << pad) - 1)) & 0xFF
        out.append(by)
        if by == 0xFF:
            out.append(0)
    return bytes(out)


# ---------------- 整文件转换 ----------------

def _set_u16(d, off, v):
    struct.pack_into("<H", d, off, v)


def _set_u32(d, off, v):
    struct.pack_into("<I", d, off, v)


def convert_arw(src_path, dst_path, bits, mode="quant", pre_raw=None):
    """把无损 ARW 重编码为指定位深。
    bits=14 mode=identity: 自检（应和原文件等大/字节级一致）
    bits=12 mode=quant:     v12 = (v14+2)>>2   （12bit 无损原型）
    bits=16 mode=shift:     v16 = v14<<2       （16bit 容器原型，信息量仍 14bit）
    pre_raw: 若给出 (H,W) uint16 数组，则跳过解码直接用该值编码（bits 仍决定 P/标签变换）
    返回 (新文件大小, 旧 strip 长, 新 strip 长)
    """
    d = open(src_path, "rb").read()
    bo, raw, roff = find_raw_ifd(d)
    W, H = raw[0x100][0], raw[0x101][0]
    soff = raw[0x111][0]
    slen = raw[0x117][0]
    blks = find_blocks(d, soff, slen)
    ntx, nty = W // 512, H // 512
    assert len(blks) == ntx * nty, (len(blks), ntx, nty)
    nblock = len(blks)

    if pre_raw is not None:
        raw_img = np.asarray(pre_raw, dtype=np.uint16)
    else:
        # 解码原图
        raw_img = np.zeros((H, W), dtype=np.uint16)
        for bi, b in enumerate(blks):
            comps = decode_block(d, b)
            ty, tx = bi % nty, bi // nty
            tile = raw_img[ty * 512:(ty + 1) * 512, tx * 512:(tx + 1) * 512]
            for k in range(4):
                dy, dx = k >> 1, k & 1
                tile[dy::2, dx::2] = np.asarray(comps[k], dtype=np.uint16).reshape(256, 256)

    # 位深变换
    if bits == 12:
        if mode == "quant":
            v = ((raw_img.astype(np.uint32) + 2) >> 2).astype(np.uint16)
        else:  # shift (bit-depth container only)
            v = (raw_img.astype(np.uint32) >> 2).astype(np.uint16)
        P = 12
        counts, symbols = ORIG_COUNTS, ORIG_SYMBOLS
    elif bits == 14:
        v = raw_img
        P = 14
        counts, symbols = ORIG_COUNTS, ORIG_SYMBOLS
    elif bits == 16:
        v = (raw_img.astype(np.uint32) << 2).astype(np.uint16)
        P = 16
        counts, symbols = WIDE_COUNTS, WIDE_SYMBOLS
    else:
        raise ValueError("bits must be 12/14/16")

    # 编码所有块（文件顺序）
    head = bytearray(d[:soff])
    strip = bytearray()
    new_starts = []
    enc_tab = make_encode_table(counts, symbols)
    hdr = build_header(P, counts, symbols)
    for bi in range(nblock):
        ty, tx = bi % nty, bi // nty
        tile = v[ty * 512:(ty + 1) * 512, tx * 512:(tx + 1) * 512]
        ent = encode_block(tile, P, enc_tab)
        new_starts.append(soff + len(strip))
        blk = hdr + ent + b"\xff\xd9"
        strip += blk
        r = len(strip) % 16
        if r:
            strip += b"\xff" * (16 - r)
    new_slen = len(strip)

    # 更新 TIFF 标签
    _, _, order = read_entries(d, roff, bo)
    ent_infos = {tag: (typ, cnt, e, size) for (tag, typ, cnt, e, size) in order}
    def value_off(tag):
        typ, cnt, e, size = ent_infos[tag]
        if size <= 4:
            return e + 8
        return struct.unpack_from(bo + "I", d, e + 8)[0]

    # 0x144/0x145：按原表顺序映射到块
    old_off = raw[0x144]
    old_cnt = raw[0x145]
    off_map = {b.start: i for i, b in enumerate(blks)}
    # 新块跨度（下一块起点 - 本块起点，末块用 strip 尾）
    new_span = []
    for i in range(nblock):
        s = new_starts[i]
        e = new_starts[i + 1] if i + 1 < nblock else soff + new_slen
        new_span.append(e - s)
    poff144 = value_off(0x144)
    poff145 = value_off(0x145)
    for j in range(len(old_off)):
        bi = off_map[old_off[j]]
        _set_u32(head, poff144 + 4 * j, new_starts[bi])
        _set_u32(head, poff145 + 4 * j, new_span[bi])
    # 0x111/0x117 总长
    _set_u32(head, ent_infos[0x111][2] + 8, soff)
    _set_u32(head, ent_infos[0x117][2] + 8, new_slen)

    # 位深相关标签
    def scale(vals, fn):
        return [fn(x) for x in vals]
    # 0x7310 BlackLevel (4 x u16)
    _, cnt, e, size = ent_infos[0x7310]
    p_bl = (e + 8) if size <= 4 else value_off(0x7310)
    bl = raw[0x7310]
    new_bl = scale(bl, (lambda x: (x + 2) >> 2) if (bits == 12 and mode == "quant")
                   else ((lambda x: x >> 2) if bits == 12 else ((lambda x: x << 2) if bits == 16 else (lambda x: x))))
    for i, x in enumerate(new_bl):
        _set_u16(head, p_bl + 2 * i, x)
    # 0xc61d WhiteLevel (inline u16)
    _, cnt, e, size = ent_infos[0xc61d]
    wl = raw[0xc61d][0]
    new_wl = ((wl + 2) >> 2) if (bits == 12 and mode == "quant") else ((wl >> 2) if bits == 12 else ((wl << 2) if bits == 16 else wl))
    _set_u16(head, e + 8, new_wl)
    # 0x0102 BitsPerSample：原文件名义就是 12；16bit 原型写 16
    _, cnt, e, size = ent_infos[0x102]
    if bits == 16:
        _set_u16(head, e + 8, 16)

    out = bytes(head) + bytes(strip)
    pad = (16 - len(out) % 16) % 16
    out += b"\x00" * pad
    open(dst_path, "wb").write(out)
    return len(out), slen, new_slen


def main_dump(path):
    d = open(path, "rb").read()
    bo, raw, raw_off = find_raw_ifd(d)
    print("raw ifd", hex(raw_off), "w,h", raw[0x100], raw[0x101], "comp", raw[0x103], "bps", raw[0x102],
          "strip", raw[0x111], raw[0x117])
    blks = find_blocks(d, raw[0x111][0], raw[0x117][0])
    print("blocks found:", len(blks))
    pads = []
    for i, b in enumerate(blks[:6]):
        print(i, "off", b.start, "prec", b.prec, "w,h,ns", b.w, b.h, b.ns, "ss,se", b.ss, b.se,
              "ent", hex(b.ent_start), hex(b.ent_end), "len", b.ent_end - b.ent_start,
              "end", b.end, "dht", b.counts, b.symbols, "maxlen", b.maxlen)
    if len(blks) > 1:
        gaps = [blks[i + 1].start - blks[i].end for i in range(len(blks) - 1)]
        print("gaps head:", gaps[:10], "tail:", gaps[-5:], "min/max", min(gaps), max(gaps))
        print("tail bytes:", d[blks[-1].end:raw[0x111][0] + raw[0x117][0]][:32].hex(" "))
    # decode first block
    b = blks[0]
    comps = decode_block(d, b)
    for i, c in enumerate(comps):
        print("comp", i, "min", min(c), "max", max(c), "first8", c[:8])
    return blks


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("用法: arw_lossless.py dump|info|convert ...")
        print("  dump <in.ARW>")
        print("  info <in.ARW>")
        print("  convert <in.ARW> <out.ARW> --bits 12|14|16 [--mode quant|shift|identity]")
        return 2
    cmd = argv[0]
    if cmd == "dump":
        main_dump(argv[1])
        return 0
    if cmd == "info":
        d = open(argv[1], "rb").read()
        bo, raw, roff = find_raw_ifd(d)
        blks = find_blocks(d, raw[0x111][0], raw[0x117][0])
        print("size=%d w=%d h=%d comp=%d bps=%d white=%s black=%s tiles=%d(x%dx%d) sof3_prec=%s"
              % (len(d), raw[0x100][0], raw[0x101][0], raw[0x103][0], raw[0x102][0],
                 raw[0xc61d][0], raw[0x7310], len(blks), raw[0x100][0] // 512, raw[0x101][0] // 512,
                 blks[0].prec if blks else None))
        return 0
    if cmd == "convert":
        src, dst = argv[1], argv[2]
        bits = int(argv[argv.index("--bits") + 1]) if "--bits" in argv else 12
        if "--mode" in argv:
            mode = argv[argv.index("--mode") + 1]
        else:
            mode = "quant" if bits == 12 else ("shift" if bits == 16 else "identity")
        t0 = __import__("time").time()
        out_size, old_slen, new_slen = convert_arw(src, dst, bits, mode)
        print("convert done in %.1fs: out_size=%d old_strip=%d new_strip=%d ratio=%.4f bits=%d mode=%s"
              % (__import__("time").time() - t0, out_size, old_slen, new_slen, new_slen / old_slen, bits, mode))
        return 0
    print("unknown command", cmd)
    return 2


if __name__ == "__main__":
    sys.exit(main())
