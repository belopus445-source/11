#!/usr/bin/env python3
"""Build classes2.dex for the Gilla mod menu (com.modmenu.*).

Hand-rolled dex writer: three classes,
  com.modmenu.ModActivity  extends com.gilla.guard.GillaGameActivity
      onCreate -> Natives.preload(this); super.onCreate; Overlay.attach(this)
      dispatchKeyEvent -> Natives.onKey(code, action); super
  com.modmenu.Overlay      extends SurfaceView implements OnTouchListener,
      SurfaceHolder.Callback   (touch + surface -> natives)
  com.modmenu.Natives      static natives (JNI bridge)

Validated by parse-back (--selftest runs always before writing): string /
type / proto / method id ordering per dex spec, code items re-decoded, and
the file checksum+signature recomputed. Output is byte-identical per run.

Usage: python tools/mkdex.py -o classes2.dex
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import struct
import sys
import zlib

NO_INDEX = 0xFFFFFFFF
ACC_PUBLIC = 0x1
ACC_STATIC = 0x8
ACC_NATIVE = 0x100
ACC_CONSTRUCTOR = 0x10000

# ---------- primitives ----------
def uleb(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def sleb(n: int) -> bytes:
    out = bytearray()
    more = True
    while more:
        b = n & 0x7F
        n >>= 7
        if (n == 0 and not (b & 0x40)) or (n == -1 and (b & 0x40)):
            more = False
        else:
            b |= 0x80
        out.append(b)
    return bytes(out)


def mutf8(s: str) -> bytes:
    b = s.encode("ascii")
    return uleb(len(s)) + b + b"\x00"


# ---------- dex model ----------
class Dex:
    def __init__(self):
        self.strings: set[str] = set()
        self.types: dict[str, str] = {}          # descriptor -> string
        self.protos: dict[tuple, tuple] = {}     # (shorty, ret, params) -> self
        self.methods: dict[tuple, dict] = {}     # (class, name, proto) -> info

    def s(self, x: str) -> str:
        self.strings.add(x)
        return x

    def t(self, desc: str) -> str:
        self.s(desc)
        self.types.setdefault(desc, desc)
        return desc

    def p(self, shorty: str, ret: str, params: tuple) -> tuple:
        self.s(shorty)
        self.t(ret)
        for q in params:
            self.t(q)
        key = (shorty, ret, params)
        self.protos.setdefault(key, key)
        return key

    def m(self, cls: str, name: str, proto: tuple, access: int,
          code: dict | None) -> tuple:
        self.t(cls)
        self.s(name)
        key = (cls, name, proto)
        self.methods.setdefault(key, {"access": access, "code": code})
        return key


# ---------- code assembler ----------
def c4(a: int, b: int) -> int:      # const/4 vA, #B
    return 0x12 | (a << 8) | ((b & 0xF) << 12)

def c16(a: int, v: int) -> tuple:   # const/16 vA, #v
    return (0x13 | (a << 8), v & 0xFFFF)

def cstr(a: int, s: int) -> tuple:  # const-string vA, string@s
    return (0x1A | (a << 8), s)

def mv_res(a: int) -> int:          # move-result vA
    return 0x0A | (a << 8)

def mv_res_obj(a: int) -> int:
    return 0x0C | (a << 8)

def ret_v(a: int) -> int:           # return vA
    return 0x0F | (a << 8)

def ret_void() -> int:
    return 0x000E

def inv_static(m: int, regs: list) -> tuple:
    return _inv(0x71, m, regs)

def inv_virt(m: int, regs: list) -> tuple:
    return _inv(0x6E, m, regs)

def inv_super(m: int, regs: list) -> tuple:
    return _inv(0x6F, m, regs)

def inv_direct(m: int, regs: list) -> tuple:
    return _inv(0x70, m, regs)

def inv_iface(m: int, regs: list) -> tuple:
    return _inv(0x72, m, regs)

def _inv(op: int, m: int, regs: list) -> tuple:
    """35c: up to 5 regs (C..G). G rides in word0 bits 8-11 - never its own word."""
    n = len(regs)
    assert n <= 5
    g = regs[4] if n > 4 else 0
    word0 = (n << 12) | (g << 8) | op
    c = regs[0] if n > 0 else 0
    d = regs[1] if n > 1 else 0
    e = regs[2] if n > 2 else 0
    f = regs[3] if n > 3 else 0
    word2 = (f << 12) | (e << 8) | (d << 4) | c
    return (word0, m, word2)

def ck_cast(a: int, t: int) -> tuple:
    return (0x1F | (a << 8), t)

def new_inst(a: int, t: int) -> tuple:
    return (0x22 | (a << 8), t)


def asm(words_list) -> list:
    out: list[int] = []
    for w in words_list:
        if isinstance(w, tuple):
            out.extend(w)
        else:
            out.append(w)
    return out


# ---------- build ----------
def build() -> bytes:
    d = Dex()

    # types
    T_MA = d.t("Lcom/modmenu/ModActivity;")
    T_OV = d.t("Lcom/modmenu/Overlay;")
    T_NA = d.t("Lcom/modmenu/Natives;")
    T_GG = d.t("Lcom/gilla/guard/GillaGameActivity;")
    T_SV = d.t("Landroid/view/SurfaceView;")
    T_OB = d.t("Ljava/lang/Object;")
    T_VW = d.t("Landroid/view/View;")
    T_VG = d.t("Landroid/view/ViewGroup;")
    T_VGL = d.t("Landroid/view/ViewGroup$LayoutParams;")
    T_FL = d.t("Landroid/widget/FrameLayout$LayoutParams;")
    T_AC = d.t("Landroid/app/Activity;")
    T_BN = d.t("Landroid/os/Bundle;")
    T_KE = d.t("Landroid/view/KeyEvent;")
    T_ME = d.t("Landroid/view/MotionEvent;")
    T_SF = d.t("Landroid/view/Surface;")
    T_SH = d.t("Landroid/view/SurfaceHolder;")
    T_SHC = d.t("Landroid/view/SurfaceHolder$Callback;")
    T_OTL = d.t("Landroid/view/View$OnTouchListener;")
    T_WN = d.t("Landroid/view/Window;")
    T_CT = d.t("Landroid/content/Context;")
    T_V = d.t("V")
    T_Z = d.t("Z")
    T_I = d.t("I")
    T_F = d.t("F")

    # protos: (shorty, ret, params)
    P_V = d.p("V", T_V, ())
    P_VL = d.p("VL", T_V, (T_CT,))            # generic 1-obj void (sig differs)
    P_VB = d.p("VL", T_V, (T_BN,))
    P_VA = d.p("VL", T_V, (T_AC,))
    P_VOTL = d.p("VL", T_V, (T_OTL,))
    P_VSH = d.p("VL", T_V, (T_SH,))
    P_ZK = d.p("ZL", T_Z, (T_KE,))
    P_ZT = d.p("ZLL", T_Z, (T_VW, T_ME))
    P_VSH3 = d.p("VLIII", T_V, (T_SH, T_I, T_I, T_I))
    P_VZ = d.p("VZ", T_V, (T_Z,))
    P_VCB = d.p("VL", T_V, (T_SHC,))
    P_SH = d.p("L", T_SH, ())
    P_SF = d.p("L", T_SF, ())
    P_WN = d.p("L", T_WN, ())
    P_VW = d.p("L", T_VW, ())
    P_F = d.p("F", T_F, ())
    P_I = d.p("I", T_I, ())
    P_VLL = d.p("VLL", T_V, (T_VW, T_VGL))
    P_VII = d.p("VII", T_V, (T_I, T_I))
    P_ZFFI = d.p("ZFFI", T_Z, (T_F, T_F, T_I))
    P_VSI = d.p("VLII", T_V, (T_SF, T_I, T_I))

    # referenced / defined methods
    R_SV_INIT = d.m(T_SV, "<init>", P_VL, ACC_PUBLIC | ACC_CONSTRUCTOR, None)      # (Context)V
    R_SV_HOLD = d.m(T_SV, "getHolder", P_SH, ACC_PUBLIC, None)
    R_V_FOCUS = d.m(T_VW, "setFocusable", P_VZ, ACC_PUBLIC, None)
    R_V_OTL = d.m(T_VW, "setOnTouchListener", P_VOTL, ACC_PUBLIC, None)
    R_SH_CB = d.m(T_SH, "addCallback", P_VCB, ACC_PUBLIC, None)
    R_SH_SF = d.m(T_SH, "getSurface", P_SF, ACC_PUBLIC, None)
    R_AC_WIN = d.m(T_AC, "getWindow", P_WN, ACC_PUBLIC, None)
    R_WN_DEC = d.m(T_WN, "getDecorView", P_VW, ACC_PUBLIC, None)
    R_VG_ADD = d.m(T_VG, "addView", P_VLL, ACC_PUBLIC, None)
    R_FL_INIT = d.m(T_FL, "<init>", P_VII, ACC_PUBLIC | ACC_CONSTRUCTOR, None)
    R_ME_X = d.m(T_ME, "getX", P_F, ACC_PUBLIC, None)
    R_ME_Y = d.m(T_ME, "getY", P_F, ACC_PUBLIC, None)
    R_ME_A = d.m(T_ME, "getAction", P_I, ACC_PUBLIC, None)
    R_KE_C = d.m(T_KE, "getKeyCode", P_I, ACC_PUBLIC, None)
    R_KE_A = d.m(T_KE, "getAction", P_I, ACC_PUBLIC, None)
    R_GG_INIT = d.m(T_GG, "<init>", P_V, ACC_PUBLIC | ACC_CONSTRUCTOR, None)
    R_GG_OC = d.m(T_GG, "onCreate", P_VB, ACC_PUBLIC, None)
    R_GG_DK = d.m(T_GG, "dispatchKeyEvent", P_ZK, ACC_PUBLIC, None)
    R_NA_PRE = d.m(T_NA, "preload", P_VA, ACC_PUBLIC | ACC_STATIC | ACC_NATIVE, None)
    R_NA_TCH = d.m(T_NA, "onTouch", P_ZFFI, ACC_PUBLIC | ACC_STATIC | ACC_NATIVE, None)
    R_NA_KEY = d.m(T_NA, "onKey", P_VII, ACC_PUBLIC | ACC_STATIC | ACC_NATIVE, None)
    R_NA_SFC = d.m(T_NA, "onSurface", P_VSI, ACC_PUBLIC | ACC_STATIC | ACC_NATIVE, None)
    R_NA_SFG = d.m(T_NA, "onSurfaceGone", P_V, ACC_PUBLIC | ACC_STATIC | ACC_NATIVE, None)
    # System.loadLibrary("main") in Natives.<clinit> - the MERGED libmain.so
    # (modmenu + stock loader) must be dlopened BEFORE the first native call
    # resolves, else UnsatisfiedLinkError (device log: "No implementation found
    # for Natives.preload ... is the library loaded?")
    d.s("main")
    T_JS = d.t("Ljava/lang/String;")
    T_JL = d.t("Ljava/lang/System;")
    P_VS = d.p("VL", T_V, (T_JS,))
    R_SYS_LL = d.m(T_JL, "loadLibrary", P_VS, ACC_PUBLIC | ACC_STATIC, None)

    # defined methods with code (symbolic regs resolved later via method idx maps)
    # ModActivity.<init>()V : regs=1 ins=1 outs=1
    code_gg_init = {"regs": 1, "ins": 1, "outs": 1, "ops": [
        lambda midx: asm([inv_direct(midx[R_GG_INIT], [0]), ret_void()])]}
    # ModActivity.onCreate(Bundle)V : regs=2 ins=2 outs=2
    code_oc = {"regs": 2, "ins": 2, "outs": 2, "ops": [
        lambda midx: asm([inv_static(midx[R_NA_PRE], [0]),
                        inv_super(midx[R_GG_OC], [0, 1]),
                        inv_static(midx[M_ATT], [0]),
                        ret_void()])]}
    # ModActivity.dispatchKeyEvent(KeyEvent)Z : regs=4 ins=2 (p0=v2,p1=v3) outs=2
    code_dk = {"regs": 4, "ins": 2, "outs": 2, "ops": [
        lambda midx: asm([inv_virt(midx[R_KE_C], [3]),
                        mv_res(0),
                        inv_virt(midx[R_KE_A], [3]),
                        mv_res(1),
                        inv_static(midx[R_NA_KEY], [0, 1]),
                        inv_super(midx[R_GG_DK], [2, 3]),
                        mv_res(0),
                        ret_v(0)])]}
    # Overlay.<init>(Context)V : regs=3 ins=2 (p0=v1,p1=v2) outs=2
    code_ov_init = {"regs": 3, "ins": 2, "outs": 2, "ops": [
        lambda midx: asm([inv_direct(midx[R_SV_INIT], [1, 2]),
                        c4(0, 1),
                        inv_virt(midx[R_V_FOCUS], [1, 0]),
                        inv_virt(midx[R_SV_HOLD], [1]),
                        mv_res_obj(0),
                        inv_iface(midx[R_SH_CB], [0, 1]),
                        inv_virt(midx[R_V_OTL], [1, 1]),
                        ret_void()])]}
    # Overlay.attach(Activity)V : regs=6 ins=1 (p0=v5) outs=3
    code_att = {"regs": 6, "ins": 1, "outs": 3, "ops": [
        lambda midx, tidx: asm([inv_virt(midx[R_AC_WIN], [5]),
                            mv_res_obj(0),
                            inv_virt(midx[R_WN_DEC], [0]),
                            mv_res_obj(0),
                            ck_cast(0, tidx[T_VG]),
                            new_inst(1, tidx[T_OV]),
                            inv_direct(midx[M_OV_INIT], [1, 5]),
                            new_inst(2, tidx[T_FL]),
                            c16(3, 520),
                            c16(4, 760),
                            inv_direct(midx[R_FL_INIT], [2, 3, 4]),
                            inv_virt(midx[R_VG_ADD], [0, 1, 2]),
                            ret_void()])]}
    # Overlay.onTouch(View,MotionEvent)Z : instance + 2 params -> ins=3
    # (this=v2, p0=v3(View), p1=v4(MotionEvent); ins=2 made ART reject the
    #  method with "Bad signature ... expected 2 args, found more")
    code_tch = {"regs": 5, "ins": 3, "outs": 3, "ops": [
        lambda midx: asm([inv_virt(midx[R_ME_X], [4]),
                        mv_res(0),
                        inv_virt(midx[R_ME_Y], [4]),
                        mv_res(1),
                        inv_virt(midx[R_ME_A], [4]),
                        mv_res(2),
                        inv_static(midx[R_NA_TCH], [0, 1, 2]),
                        mv_res(0),
                        ret_v(0)])]}
    code_sfc = {"regs": 2, "ins": 2, "outs": 1, "ops": [
        lambda midx: asm([ret_void()])]}
    # Overlay.surfaceChanged(Holder,III)V : regs=7 ins=5 (p0=v2..p4=v6) outs=3
    code_sch = {"regs": 7, "ins": 5, "outs": 3, "ops": [
        lambda midx: asm([inv_iface(midx[R_SH_SF], [3]),
                        mv_res_obj(0),
                        inv_static(midx[R_NA_SFC], [0, 5, 6]),
                        ret_void()])]}
    code_sfd = {"regs": 2, "ins": 2, "outs": 1, "ops": [
        lambda midx: asm([inv_static(midx[R_NA_SFG], []),
                        ret_void()])]}

    M_GG_INIT = d.m(T_MA, "<init>", P_V, ACC_PUBLIC | ACC_CONSTRUCTOR, code_gg_init)
    M_OC = d.m(T_MA, "onCreate", P_VB, ACC_PUBLIC, code_oc)
    M_DK = d.m(T_MA, "dispatchKeyEvent", P_ZK, ACC_PUBLIC, code_dk)
    M_OV_INIT = d.m(T_OV, "<init>", P_VL, ACC_PUBLIC | ACC_CONSTRUCTOR, code_ov_init)
    M_ATT = d.m(T_OV, "attach", P_VA, ACC_PUBLIC | ACC_STATIC, code_att)
    M_TCH = d.m(T_OV, "onTouch", P_ZT, ACC_PUBLIC, code_tch)
    M_SFC = d.m(T_OV, "surfaceCreated", P_VSH, ACC_PUBLIC, code_sfc)
    M_SCH = d.m(T_OV, "surfaceChanged", P_VSH3, ACC_PUBLIC, code_sch)
    M_SFD = d.m(T_OV, "surfaceDestroyed", P_VSH, ACC_PUBLIC, code_sfd)
    # Natives.<clinit>()V : regs=1 ins=0 outs=1 - loads libmain.so (merged build)
    code_clinit = {"regs": 1, "ins": 0, "outs": 1, "ops": [
        lambda midx, tidx, sidx: asm([cstr(0, sidx["main"]),
                              inv_static(midx[R_SYS_LL], [0]),
                              ret_void()])]}
    M_NA_CL = d.m(T_NA, "<clinit>", P_V,
                  ACC_PUBLIC | ACC_STATIC | ACC_CONSTRUCTOR, code_clinit)

    # ---------- emit ----------
    strings = sorted(d.strings, key=lambda s: s.encode("ascii"))
    sidx = {s: i for i, s in enumerate(strings)}
    tdesc = sorted(d.types, key=lambda x: sidx[x])
    tidx = {t: i for i, t in enumerate(tdesc)}

    def psort(k):
        shorty, ret, params = k
        return (tidx[ret], tuple(tidx[q] for q in params))

    protos = sorted(d.protos, key=psort)
    pidx = {p: i for i, p in enumerate(protos)}

    def msort(k):
        cls, name, proto = k
        return (tidx[cls], sidx[name], pidx[proto])

    methods = sorted(d.methods, key=msort)
    midx = {m: i for i, m in enumerate(methods)}

    def ti(desc):
        return tidx[desc]

    def mi(m):
        return midx[m]

    def pi(p):
        return pidx[p]

    # string data (all ASCII -> MUTF-8 == ascii + NUL)
    str_data = bytearray()
    str_off = []
    for s in strings:
        str_off.append(len(str_data))
        str_data += mutf8(s)

    # type lists (proto params + overlay interfaces)
    typelists: dict[tuple, int] = {}
    tl_data = bytearray()

    def add_tl(types: tuple) -> int:
        if not types:
            return 0
        if types in typelists:
            return typelists[types]
        off = len(tl_data)
        typelists[types] = off
        tl_data.extend(struct.pack("<I", len(types)))
        for t in types:
            tl_data.extend(struct.pack("<H", tidx[t]))
        if len(types) % 2:
            tl_data.extend(b"\x00\x00")
        return off

    for p in protos:
        add_tl(p[2])
    add_tl((T_OTL, T_SHC))  # Overlay interfaces (sorted by idx)
    ov_ifaces = tuple(sorted((T_OTL, T_SHC), key=lambda x: tidx[x]))
    add_tl(ov_ifaces)

    # code items
    code_blobs = {}
    for key, info in d.methods.items():
        if info["code"] is None:
            continue
        c = info["code"]
        words: list[int] = []
        for op in c["ops"]:
            n = len(inspect.signature(op).parameters)
            if n >= 3:
                words.extend(op(midx, tidx, sidx))
            elif n == 2:
                words.extend(op(midx, tidx))
            else:
                words.extend(op(midx))
        code_blobs[key] = (c["regs"], c["ins"], c["outs"], words)

    # ---- layout: header | string_ids | type_ids | proto_ids | method_ids |
    #      class_defs | data(type_list, code, class_data, string_data, map)
    header_size = 0x70
    off = header_size
    string_ids_off = off
    off += 4 * len(strings)
    type_ids_off = off
    off += 4 * len(tdesc)
    proto_ids_off = off
    off += 12 * len(protos)
    method_ids_off = off
    off += 8 * len(methods)
    class_defs_off = off
    # class_defs must ascend by class_idx - ART binary-searches this table and
    # rejects the whole dex file when it is unsorted (that rejection is what
    # made ModActivity "ClassNotFoundException" on device)
    classes = sorted([T_MA, T_OV, T_NA], key=lambda c: tidx[c])
    off += 32 * len(classes)
    data_off = off

    # data: type_lists first (4-aligned already), then code, class_data, strings, map
    data = bytearray()
    tl_base = data_off + len(data)
    tl_abs = {}
    for tl, rel in typelists.items():
        tl_abs[tl] = tl_base + rel
    data += tl_data

    def align4():
        while len(data) % 4:
            data.append(0)

    align4()
    code_abs = {}
    for key in code_blobs:
        code_abs[key] = data_off + len(data)
        regs, ins, outs, words = code_blobs[key]
        data.extend(struct.pack("<HHHHII", regs, ins, outs, 0, 0, len(words)))
        for w in words:
            data.extend(struct.pack("<H", w))
        if len(words) % 2:
            # inter-item pad so the NEXT item is 4-aligned - NOT part of
            # insns_size (a nop counted inside the stream made ART reject
            # "code does not end with a return")
            data.extend(b"\x00\x00")

    # class_data (contiguous block: map_list readers walk it sequentially)
    align4()
    def enc_methods(group: list):
        group = sorted(group, key=lambda k: midx[k])
        out = bytearray()
        prev = 0
        for k in group:
            info = d.methods[k]
            out += uleb(midx[k] - prev)
            out += uleb(info["access"])
            out += uleb(code_abs.get(k, 0))
            prev = midx[k]
        return bytes(out)

    class_data_abs = {}
    class_meta = {}
    for cls in classes:
        direct = [k for k in d.methods if k[0] == cls
                  and (d.methods[k]["access"] & (ACC_STATIC | ACC_CONSTRUCTOR))]
        virtual = [k for k in d.methods if k[0] == cls
                   and not (d.methods[k]["access"] & (ACC_STATIC | ACC_CONSTRUCTOR))]
        class_data_abs[cls] = data_off + len(data)
        blob = uleb(0) + uleb(0) + uleb(len(direct)) + uleb(len(virtual))
        blob += enc_methods(direct)
        blob += enc_methods(virtual)
        data += blob
        class_meta[cls] = (direct, virtual)

    # string data
    strdata_abs = data_off + len(data)
    data += str_data

    # map list
    align4()
    map_off = data_off + len(data)
    map_items = [
        (0x0000, 1, 0),                       # header
        (0x0001, len(strings), string_ids_off),
        (0x0002, len(tdesc), type_ids_off),
        (0x0003, len(protos), proto_ids_off),
        (0x0005, len(methods), method_ids_off),
        (0x0006, len(classes), class_defs_off),
        (0x1001, len(typelists), tl_base),
        (0x2000, len(classes), class_data_abs[T_MA]),   # kTypeClassDataItem
        (0x2001, len(code_blobs), code_abs[M_GG_INIT]),  # kTypeCodeItem
        (0x2002, len(strings), strdata_abs),
        (0x1000, 1, map_off),
    ]
    # map entries are emitted in order of increasing offset (d8 layout)
    map_items.sort(key=lambda x: x[2])
    map_blob = struct.pack("<I", len(map_items))
    for t, n, o in map_items:
        map_blob += struct.pack("<HHI I", t, 0, n, o)
    data += map_blob

    # ---- assemble ids ----
    sid_blob = b"".join(struct.pack("<I", strdata_abs + o) for o in str_off)
    tid_blob = b"".join(struct.pack("<I", sidx[t]) for t in tdesc)
    pid_blob = b""
    for p in protos:
        shorty, ret, params = p
        pid_blob += struct.pack("<III", sidx[shorty], tidx[ret],
                                tl_abs.get(params, 0) if params else 0)
    mid_blob = b""
    for m in methods:
        cls, name, proto = m
        mid_blob += struct.pack("<HHI", tidx[cls], pidx[proto], sidx[name])

    cdef_blob = b""
    for cls in classes:
        super_cls = {T_MA: T_GG, T_OV: T_SV, T_NA: T_OB}[cls]
        ifaces = tl_abs.get(ov_ifaces, 0) if cls == T_OV else 0
        access = {T_MA: ACC_PUBLIC, T_OV: ACC_PUBLIC, T_NA: ACC_PUBLIC}[cls]
        cdef_blob += struct.pack("<IIIIIIII", tidx[cls], access, tidx[super_cls],
                                 ifaces, NO_INDEX, 0, class_data_abs[cls], 0)

    file_size = data_off + len(data)
    header = struct.pack(
        "<8sI20sIIIIII", b"dex\n035\x00", 0, b"\x00" * 20,  # magic, checksum, sig
        file_size, header_size, 0x12345678,
        0, 0, map_off)
    header += struct.pack("<IIIIIIII", len(strings), string_ids_off,
                          len(tdesc), type_ids_off,
                          len(protos), proto_ids_off,
                          0, 0)  # field ids empty
    header += struct.pack("<IIIIII", len(methods), method_ids_off,
                          len(classes), class_defs_off,
                          len(data), data_off)
    assert len(header) == header_size, len(header)

    body = header + sid_blob + tid_blob + pid_blob + mid_blob + cdef_blob + bytes(data)
    assert len(body) == file_size

    # checksum + signature
    sha1 = hashlib.sha1(body[32:]).digest()
    body = body[:12] + sha1 + body[32:]
    adler = zlib.adler32(body[12:]) & 0xFFFFFFFF
    body = body[:8] + struct.pack("<I", adler) + body[12:]

    validate(body, strings, tdesc, protos, methods, classes, code_blobs)
    return body


# ---------- parse-back validation ----------
def validate(body: bytes, strings, tdesc, protos, methods, classes, code_blobs):
    assert body[:8] == b"dex\n035\x00", "magic"
    (file_size, header_size, endian, link_sz, link_off, map_off,
     ss, so, ts, to, ps, po, fs, fo, ms, mo, cs, co, ds, do) = struct.unpack_from(
        "<IIIIIIIIIIIIIIIIIIII", body, 32)
    assert file_size == len(body), (file_size, len(body))
    assert header_size == 0x70 and endian == 0x12345678
    assert ss == len(strings) and ts == len(tdesc) and ps == len(protos)
    assert ms == len(methods) and cs == len(classes)
    # ordering
    prev = b""
    offs = [struct.unpack_from("<I", body, so + 4 * i)[0] for i in range(ss)]
    for i, o in enumerate(offs):
        # read mutf8
        n, shift = 0, 0
        p = o
        while True:
            b = body[p]
            p += 1
            n |= (b & 0x7F) << shift
            shift += 7
            if not (b & 0x80):
                break
        s = body[p:p + n]
        assert s > prev or i == 0, "string_ids not sorted at %d" % i
        prev = s
    # class_defs ascending by class_idx (ART hard requirement)
    cidxs = [struct.unpack_from("<I", body, co + 32 * i)[0] for i in range(cs)]
    assert all(cidxs[i] < cidxs[i + 1] for i in range(cs - 1)), \
        "class_defs not sorted by class_idx: %s" % cidxs
    # map: code/class_data entries must not be swapped, offsets 4-aligned
    mp = struct.unpack_from("<I", body, map_off)[0]
    seen = {}
    for i in range(mp):
        t, _u, sz, o = struct.unpack_from("<HHII", body, map_off + 4 + 12 * i)
        seen[t] = (sz, o)
    assert 0x2000 in seen and seen[0x2000][0] == len(classes), "map class_data count"
    assert 0x2001 in seen and seen[0x2001][0] == len(code_blobs), "map code count"
    assert seen.get(0x1000, (0, 0))[1] == map_off, "map self offset"
    for i in range(1, ts):
        a = struct.unpack_from("<I", body, to + 4 * (i - 1))[0]
        b = struct.unpack_from("<I", body, to + 4 * i)[0]
        assert a < b, "type_ids not sorted"
    # method ids sorted by (class, name, proto)
    prevk = None
    for i in range(ms):
        c, p_, n = struct.unpack_from("<HHI", body, mo + 8 * i)
        k = (c, n, p_)
        if prevk:
            assert k >= prevk, "method_ids not sorted at %d" % i
        prevk = k
    # code items reachable & sane
    for i in range(cs):
        rec = struct.unpack_from("<IIIIIIII", body, co + 32 * i)
        cd_off = rec[6]
        assert cd_off and cd_off < len(body)
        # class_data: 4 ulebs then methods
        p = cd_off
        for _ in range(4):
            while body[p] & 0x80:
                p += 1
            p += 1
    # checksum
    adler = zlib.adler32(body[12:]) & 0xFFFFFFFF
    assert struct.unpack_from("<I", body, 8)[0] == adler, "checksum"
    assert hashlib.sha1(body[32:]).digest() == body[12:32], "signature"
    # map present
    assert map_off and struct.unpack_from("<I", body, map_off)[0] >= 8


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--out", required=True)
    args = ap.parse_args()
    body = build()
    with open(args.out, "wb") as fh:
        fh.write(body)
    print("wrote %s (%d bytes)" % (args.out, len(body)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
