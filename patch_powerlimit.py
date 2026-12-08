"""
Power-limit driver patch for nvlddmkm.sys (driver 582.99), WDDM mode.
Supports multiple Pascal cards through profiles.  Tesla P6 (GP104) and
Tesla P40 (GP102) are built in.

WHY A DRIVER PATCH INSTEAD OF A vBIOS FLASH
-------------------------------------------
Flashing an edited power table makes the card come up with Code 43: the GPU's
POST rejects a physical ROM whose power policy differs from what it expects. So
the ROM must stay stock. Instead we leave the ROM alone and edit the writable
copy of the vBIOS the driver builds in host RAM during init, before it reads the
power policy out of that copy -- the same approach the Tesla P40 host-RAM project
used on Linux. The firmware authentication path never sees the change; only the
driver's RAM copy carries the higher limit.

HOW IT WORKS
------------
Driver 582.99 is one unified binary for all archs, so the hook is identical for
every Pascal card. At the entry of the vBIOS BIT parser (file 0x1798B0, runtime
0x14017A0B0) RCX = the 'bios' object; the writable shadow is [RCX+0x2E8], its
size [RCX+0x2F0], and by then the NVGI header has been stripped so the shadow
starts at the PCI image (55 AA). An 8-byte E9 detour jumps into an appended
'.nvpl' code section whose routine:

  1. loads the shadow pointer/size, bails unless it starts with 55 AA,
  2. scans for a card-specific power signature (default+max, two adjacent equal
     uint32 in mW) -- unique in every stock image,
  3. rewrites both dwords to the requested wattage,
  4. subtracts the byte-sum delta from the checksum compensation byte at
     (power_pos + checksum_rel), keeping the containing image's additive 8-bit
     checksum unchanged,
  5. runs the 8 original stolen bytes verbatim and jumps back.

Guarded by exact-byte checks, idempotent, register-safe. The physical ROM is
never touched; worst case is a BSOD/Code 43 recovered by reinstalling the stock
driver.

Per card, only four immediates in the routine change: the scan signature, the
target, the checksum-comp offset, and the delta. Everything else -- the hook,
the object offsets, the PE surgery -- is shared.

USAGE
-----
    python patch_powerlimit.py <source .sys> <dest .sys> <card> <watts>
      card : p6  (Tesla P6 / GP104, stock 90 W)   watts 91..130  (100 or 110)
             p40 (Tesla P40 / GP102, stock 250 W)  watts 251..300 (300)

Run it on your already-WDDM-working nvlddmkm.sys. No third-party modules needed.
If the profile's reference ROM is present under Bios_OVerClock/, the build also
self-checks by emulating the routine against the real card image. Re-sign the
result with sign_driver.ps1 before installing.
"""

import os
import struct
import sys

# ------------------------------------------------------------- shared detour ---
HOOK_FILE_OFF = 0x1798B0
HOOK_RVA      = 0x17A0B0
RESUME_RVA    = 0x17A0B8
STOLEN        = bytes.fromhex("405355574883ec40")   # push rbx;push rbp;push rdi;sub rsp,0x40
NEW_SECTION   = ".nvpl"

# 130-byte routine, assembled once (P6/100 W values baked). Variable immediates
# are patched per card/wattage at the offsets below. Trailing E9 jumps to RESUME.
TEMPLATE_HEX = (
    "9c505152565741504151488bb1e80200004885f67455448b89f00200004183f910724866813e55aa"
    "75414589c84183e80831d2813c16905f0100750a817c1604905f01007409ffc24439c276e6eb1cc7"
    "0416a0860100c7441604a08601004889f04801d080a810b700006e415941585f5e5a59589d405355"
    "574883ec40e936005ef9")
SIG_OFFS   = (54, 64)    # two cmp imm32: the signature value (stock default/max mW)
TGT_OFFS   = (82, 90)    # two mov imm32: the target value (watts*1000)
REL_OFF    = 102         # disp32 of 'sub byte[rax+rel], delta': checksum-comp offset
DELTA_OFF  = 106         # imm8 of that sub: the byte-sum delta

# --------------------------------------------------------------- card profiles ---
PROFILES = {
    "p6": dict(
        desc="Tesla P6 (GP104, DEV_1BB4)", base_mw=90000, checksum_rel=0xB710,
        min_w=91, max_w=130, power_pos=0x1FCEF, region=(0x00000, 0x2BE00),
        ref="Bios_OVerClock/GP104_noheader.rom",
    ),
    "p40": dict(
        desc="Tesla P40 (GP102, DEV_1B38)", base_mw=250000, checksum_rel=0x7D4D,
        min_w=251, max_w=300, power_pos=0x302B2, region=(0x2D500, 0x38000),
        ref="Bios_OVerClock/GP102_noheader.rom",
    ),
}


def fields_for(card, watts):
    p = PROFILES[card]
    base, tgt = p["base_mw"], int(watts) * 1000
    delta = (2 * (sum(struct.pack("<I", tgt)) - sum(struct.pack("<I", base)))) & 0xFF
    return base, tgt, delta, p["checksum_rel"]


def build_routine(card, watts):
    p = PROFILES[card]
    base, tgt, delta, rel = fields_for(card, watts)
    code = bytearray.fromhex(TEMPLATE_HEX)
    for o in SIG_OFFS:
        struct.pack_into("<I", code, o, base)
    for o in TGT_OFFS:
        struct.pack_into("<I", code, o, tgt)
    struct.pack_into("<I", code, REL_OFF, rel)
    code[DELTA_OFF] = delta
    return bytes(code), base, tgt, delta, rel


# ----------------------------------------------------------- PE primitives ---
def _sections(d):
    pe = struct.unpack("<I", d[0x3C:0x40])[0]
    nsec = struct.unpack("<H", d[pe + 6:pe + 8])[0]
    optsz = struct.unpack("<H", d[pe + 0x14:pe + 0x16])[0]
    opt = pe + 0x18
    sectab = opt + optsz
    secs = []
    for i in range(nsec):
        b = d[sectab + i * 40:sectab + i * 40 + 40]
        name = b[:8].rstrip(b"\0").decode("latin1")
        vsz, va, rawsz, raw = struct.unpack("<IIII", b[8:24])
        ch = struct.unpack("<I", b[36:40])[0]
        secs.append(dict(name=name, vsz=vsz, va=va, rawsz=rawsz, raw=raw, ch=ch))
    return pe, opt, sectab, nsec, secs


def _align(x, a):
    return (x + a - 1) & ~(a - 1)


def _pe_checksum(d):
    pe = struct.unpack("<I", d[0x3C:0x40])[0]
    cks = pe + 0x18 + 0x40
    s = 0
    for i in range(0, len(d) & ~1, 2):
        if i == cks or i == cks + 2:
            continue
        s += struct.unpack("<H", d[i:i + 2])[0]
        s = (s & 0xffff) + (s >> 16)
    if len(d) & 1:
        s += d[-1]
        s = (s & 0xffff) + (s >> 16)
    s = (s & 0xffff) + (s >> 16)
    return (s + len(d)) & 0xffffffff


def _strip_signature(d):
    d = bytearray(d)
    pe = struct.unpack("<I", d[0x3C:0x40])[0]
    sec_dir = pe + 0x18 + 0x90
    off, size = struct.unpack("<II", d[sec_dir:sec_dir + 8])
    if off and size and off + size <= len(d):
        if off + size == len(d):
            d = d[:off]
        struct.pack_into("<II", d, sec_dir, 0, 0)
    return bytes(d)


def _add_code_section(d, name, code):
    d = bytearray(_strip_signature(d))
    pe, opt, sectab, nsec, secs = _sections(d)
    sect_align = struct.unpack("<I", d[opt + 0x20:opt + 0x24])[0]
    file_align = struct.unpack("<I", d[opt + 0x24:opt + 0x28])[0]
    new_hdr = sectab + nsec * 40
    first_raw = min(s["raw"] for s in secs if s["raw"] > 0)
    if new_hdr + 40 > first_raw:
        raise RuntimeError("no room for a new section header")
    last = max(secs, key=lambda s: s["va"])
    new_va = _align(last["va"] + last["vsz"], sect_align)
    new_raw = _align(len(d), file_align)
    raw_sz = _align(len(code), file_align)
    nameb = name.encode().ljust(8, b"\0")[:8]
    CH = 0x68000020  # CNT_CODE | NOT_PAGED | EXECUTE | READ
    hdr = nameb + struct.pack("<IIII", len(code), new_va, raw_sz, new_raw) \
        + struct.pack("<IIHH", 0, 0, 0, 0) + struct.pack("<I", CH)
    d[new_hdr:new_hdr + 40] = hdr
    struct.pack_into("<H", d, pe + 6, nsec + 1)
    struct.pack_into("<I", d, opt + 0x38, _align(new_va + len(code), sect_align))
    if len(d) < new_raw:
        d += b"\0" * (new_raw - len(d))
    d += bytes(code) + b"\0" * (raw_sz - len(code))
    struct.pack_into("<I", d, opt + 0x40, 0)
    struct.pack_into("<I", d, opt + 0x40, _pe_checksum(d))
    return bytes(d), new_va, new_raw


def _off_to_rva(d, off):
    _, _, _, _, secs = _sections(d)
    for s in secs:
        if s["raw"] <= off < s["raw"] + s["rawsz"]:
            return s["va"] + (off - s["raw"])
    return None


def _install_detour(d, hook_off, stolen_len, target_rva):
    d = bytearray(d)
    src_rva = _off_to_rva(d, hook_off)
    rel = (target_rva - (src_rva + 5)) & 0xffffffff
    stolen = bytes(d[hook_off:hook_off + stolen_len])
    d[hook_off:hook_off + 5] = b"\xE9" + struct.pack("<I", rel)
    for i in range(5, stolen_len):
        d[hook_off + i] = 0x90
    pe = struct.unpack("<I", d[0x3C:0x40])[0]
    struct.pack_into("<I", d, pe + 0x18 + 0x40, 0)
    struct.pack_into("<I", d, pe + 0x18 + 0x40, _pe_checksum(d))
    return bytes(d), stolen


# ---------------------------------------------------- correctness emulation ---
def emulate(shadow, card, watts):
    """Mirror the routine: scan for the signature, rewrite, fix the checksum byte.
    Returns (patched, power_pos) or (None, None)."""
    base, tgt, delta, rel = fields_for(card, watts)
    sig = struct.pack("<II", base, base)
    p = shadow.find(sig)
    if p < 0:
        return None, None
    out = bytearray(shadow)
    struct.pack_into("<I", out, p, tgt)
    struct.pack_into("<I", out, p + 4, tgt)
    out[p + rel] = (out[p + rel] - delta) & 0xFF
    return bytes(out), p


def _self_check(card, watts):
    p = PROFILES[card]
    ref = os.path.join(os.path.dirname(os.path.abspath(__file__)), p["ref"])
    if not os.path.isfile(ref):
        print(f"[i] reference ROM {p['ref']} not found; skipping ROM emulation self-check.")
        return True
    nh = open(ref, "rb").read()
    base = p["base_mw"]
    # signature must be unique
    nsig = nh.count(struct.pack("<II", base, base))
    patched, pos = emulate(nh, card, watts)
    if patched is None:
        print("[-] SELF-CHECK FAILED: signature not found in reference ROM.")
        return False
    pad = pos + p["checksum_rel"]
    rs, re = p["region"]
    pw0 = struct.unpack("<I", patched[pos:pos + 4])[0]
    pw1 = struct.unpack("<I", patched[pos + 4:pos + 8])[0]
    stock_sum = sum(nh[rs:re]) & 0xFF
    new_sum = sum(patched[rs:re]) & 0xFF
    ok = (nsig == 1 and pos == p["power_pos"] and rs <= pos < re and rs <= pad < re
          and pw0 == watts * 1000 and pw1 == watts * 1000 and stock_sum == new_sum)
    print(f"[{'+' if ok else '-'}] ROM emulation: sig x{nsig} @0x{pos:X} (expect 0x{p['power_pos']:X}) "
          f"power={pw0//1000}/{pw1//1000}W  pad@0x{pad:X} in-region={rs<=pad<re}  "
          f"checksum[0x{rs:X},0x{re:X}] {stock_sum:#04x}->{new_sum:#04x} preserved={stock_sum==new_sum}")
    return ok


# --------------------------------------------------------------------- main ---
def patch(src_path, dst_path, card, watts):
    if card not in PROFILES:
        print(f"[-] unknown card '{card}'. Known: {', '.join(PROFILES)}")
        return False
    p = PROFILES[card]
    if not (p["min_w"] <= int(watts) <= p["max_w"]):
        print(f"[-] refusing watts={watts} for {card}: outside {p['min_w']}..{p['max_w']}.")
        return False
    if not os.path.isfile(src_path):
        print(f"[-] source not found: {src_path}")
        return False

    d0 = open(src_path, "rb").read()
    if d0[HOOK_FILE_OFF:HOOK_FILE_OFF + 8] != STOLEN:
        print(f"[-] ABORT: bytes at hook 0x{HOOK_FILE_OFF:X} are "
              f"{d0[HOOK_FILE_OFF:HOOK_FILE_OFF+8].hex(' ')}, expected {STOLEN.hex(' ')}.\n"
              f"    -> Not driver 582.99, or already detoured. Nothing written.")
        return False

    routine, base, tgt, delta, rel = build_routine(card, watts)
    d1, sec_rva, sec_off = _add_code_section(d0, NEW_SECTION, routine)
    d2, stolen = _install_detour(d1, HOOK_FILE_OFF, len(STOLEN), sec_rva)
    assert stolen == STOLEN

    # ---- structural verification (pure Python) ----
    pe, opt, _, nsec, secs = _sections(d2)
    _, _, _, nsec0, _ = _sections(d0)
    e9 = d2[HOOK_FILE_OFF]
    drel = struct.unpack("<i", d2[HOOK_FILE_OFF + 1:HOOK_FILE_OFF + 5])[0]
    detour_tgt = (HOOK_RVA + 5 + drel) & 0xFFFFFFFF
    back_tgt = (sec_rva + len(routine) + struct.unpack("<i", routine[-4:])[0]) & 0xFFFFFFFF
    wrote_sig = struct.unpack("<I", d2[sec_off + SIG_OFFS[0]:sec_off + SIG_OFFS[0] + 4])[0]
    wrote_tgt = struct.unpack("<I", d2[sec_off + TGT_OFFS[0]:sec_off + TGT_OFFS[0] + 4])[0]
    wrote_rel = struct.unpack("<I", d2[sec_off + REL_OFF:sec_off + REL_OFF + 4])[0]
    checks = [
        ("new section added",            nsec == nsec0 + 1 and secs[-1]["name"] == NEW_SECTION),
        ("section executable",           bool(secs[-1]["ch"] & 0x20000000)),
        ("detour is E9 -> section",      e9 == 0xE9 and detour_tgt == sec_rva),
        ("stolen bytes verbatim",        routine[-13:-5] == STOLEN),
        ("routine jumps back to resume", back_tgt == RESUME_RVA),
        ("signature == stock power",     wrote_sig == base),
        ("target == requested watts",    wrote_tgt == watts * 1000),
        ("checksum-rel immediate",       wrote_rel == rel),
        # the power patch must not disturb the WDDM gate bytes (whatever their state)
        ("WDDM gate bytes unchanged",    d2[0x7D184:0x7D186] == d0[0x7D184:0x7D186]
                                         and d2[0x1815EB4] == d0[0x1815EB4]),
    ]
    ok = True
    for name, cond in checks:
        print(f"[{'+' if cond else '-'}] {name}")
        ok = ok and cond
    # WDDM state is informational: this tool does not apply it, only preserves it
    g1 = d2[0x7D184:0x7D186] == bytes.fromhex("b800")
    g2 = d2[0x1815EB4] == 0x84
    print(f"[i] WDDM gates: Gate1={'patched' if g1 else 'stock'} Gate2={'patched' if g2 else 'stock'}"
          + ("" if (g1 and g2) else "  (run patch_p40_wddm.py first — a Tesla needs WDDM)"))
    ok = _self_check(card, watts) and ok
    if not ok:
        print("\n[-] Verification failed -- nothing written.")
        return False

    same = os.path.abspath(src_path) == os.path.abspath(dst_path)
    if not same and os.path.exists(dst_path):
        print(f"[-] destination exists, not overwriting: {dst_path}")
        return False
    os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
    open(dst_path, "wb").write(d2)
    print(f"\n[+] {p['desc']} -> {watts} W")
    print(f"[+] signature {base} mW, target {tgt} mW, checksum-rel 0x{rel:X}, delta 0x{delta:X}")
    print(f"[+] section {NEW_SECTION} @rva 0x{sec_rva:X} (file 0x{sec_off:X}), routine {len(routine)} B")
    print(f"[+] size {len(d0)} -> {len(d2)}; WDDM patches preserved")
    print(f"[+] written: {dst_path}")
    print(f"[!] Re-sign before installing:  powershell -ExecutionPolicy Bypass -File sign_driver.ps1 -DriverDir <folder>")
    return True


if __name__ == "__main__":
    if len(sys.argv) != 5:
        print("Usage: python patch_powerlimit.py <source nvlddmkm.sys> "
              "<dest nvlddmkm.sys> <p6|p40> <watts>")
        sys.exit(1)
    sys.exit(0 if patch(sys.argv[1], sys.argv[2], sys.argv[3].lower(), int(sys.argv[4])) else 1)
