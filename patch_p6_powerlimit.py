"""
Tesla P6 power-limit driver patch for nvlddmkm.sys (driver 582.99), WDDM mode.

WHY A DRIVER PATCH INSTEAD OF A vBIOS FLASH
-------------------------------------------
Editing the P6's physical SPI ROM power table and flashing it makes the card come
up with Code 43: the GP104 rejects a power table that doesn't match what its own
POST expects. The card ROM therefore has to stay byte-for-byte stock.

This is the same situation the Tesla P40 host-RAM project hit, and the same fix:
leave the physical ROM alone and edit the *writable copy of the vBIOS that the
driver builds in host RAM* during initialization, before the driver reads the
power-policy table out of it. The physical firmware authentication path never
sees the change, so the card initializes normally; the driver's in-RAM copy
carries the higher limit.

HOW IT WORKS
------------
At driver init, the RM code that parses the vBIOS BIT structure is entered with
RCX = the 'bios' object. By then the NVGI/NBSI header has already been stripped,
so the writable shadow starts at the PCI ROM image (55 AA). The shadow pointer is
[RCX+0x2E8] and its size is [RCX+0x2F0] (same object layout as the P40's
bios+0x2e8 / bios+0x2f0).

We install an 8-byte detour at the entry of that function (file 0x1798B0,
runtime 0x14017A0B0). The detour runs a small routine in an appended code
section, then executes the 8 stolen prologue bytes and jumps back. The routine:

  1. loads the shadow pointer and size, bails out unless it starts with 55 AA,
  2. scans for the unique power signature 90 5F 01 00 90 5F 01 00
     (default + limit power, both 90000 mW = 90 W) -- it appears exactly once,
  3. rewrites both dwords to the requested wattage,
  4. fixes the 8-bit checksum of PCI image 0 by subtracting the byte-sum delta
     from the compensation byte at (power_pos + 0xB710) -- the same byte an
     offline ROM editor would fix.

Every step is guarded by an exact-byte check, so if the driver layout is ever
different the routine no-ops instead of corrupting anything.

The physical ROM is never touched. Worst case on bad hardware behaviour is a
Code 43 / black screen, recovered by reinstalling the stock 582.99 driver.

WHAT THIS CHANGES IN THE FILE
-----------------------------
  * strips the Authenticode signature (file size changes -> must re-sign anyway),
  * appends one executable section '.nvpl' with the 129-byte routine,
  * bumps NumberOfSections, SizeOfImage and the PE checksum,
  * writes the 8-byte E9 detour at the hook.
The WDDM gate patches (Gate1 @0x7D184, Gate2 @0x1815EB4) and everything else are
left exactly as they are in the input file, so run this on your *already working
WDDM-patched* nvlddmkm.sys. After patching, re-sign with sign_driver.ps1.

USAGE
-----
    python patch_p6_powerlimit.py <source nvlddmkm.sys> <dest nvlddmkm.sys> <watts>
    # watts: 100 or 110 (any 91..130 is accepted; 100 is what this laptop
    #        shipped at with its factory GP104 / Quadro P5000 Mobile)

No third-party modules are required. If Bios_OVerClock/GP104_noheader.rom is
present next to this script, the patch also self-checks by emulating the routine
against the real card ROM and confirming a checksum-valid, correct-wattage image.
"""

import os
import struct
import sys

# ---------------------------------------------------------------- constants ---
HOOK_FILE_OFF = 0x1798B0          # BIT-parser entry (runtime 0x14017A0B0)
HOOK_RVA      = 0x17A0B0
RESUME_RVA    = 0x17A0B8          # resume after the 8 stolen bytes
STOLEN        = bytes.fromhex("405355574883ec40")  # push rbx;push rbp;push rdi;sub rsp,0x40
SIG           = bytes.fromhex("905f0100905f0100")   # 90000 + 90000 mW power signature
POWER_BASE_MW = 90000
CKSUM_REL     = 0xB710            # checksum-comp byte, relative to the power position
NEW_SECTION   = ".nvpl"

# Pre-assembled routine, 100 W baked in. Variable fields are patched per wattage:
#   bytes [82:86] and [90:94] = target power dword (LE mW)
#   byte  [106]              = checksum byte-sum delta (imm8 of 'sub byte [rax+0xB710], d')
# The trailing 'E9 rel32' jumps back to RESUME_RVA and is layout-constant.
# Assembly source is in the module docstring / project README.
TEMPLATE_HEX = (
    "9c505152565741504151488bb1e80200004885f67455448b89f00200004183f910724866813e55aa"
    "75414589c84183e80831d2813c16905f0100750a817c1604905f01007409ffc24439c276e6eb1cc7"
    "0416a0860100c7441604a08601004889f04801d080a810b700006e415941585f5e5a59589d405355"
    "574883ec40e936005ef9")
TPL_TARGET_OFFS = (82, 90)
TPL_DELTA_OFF   = 106


def fields_for_watts(watts):
    """Return (target_dword_mw, checksum_delta) for a requested wattage."""
    mw = int(watts) * 1000
    tgt = mw
    base_sum = sum(struct.pack("<I", POWER_BASE_MW))
    tgt_sum  = sum(struct.pack("<I", tgt))
    delta = (2 * (tgt_sum - base_sum)) & 0xFF   # two dwords change by the same amount
    return tgt, delta


def build_routine(watts):
    code = bytearray.fromhex(TEMPLATE_HEX)
    tgt, delta = fields_for_watts(watts)
    for o in TPL_TARGET_OFFS:
        struct.pack_into("<I", code, o, tgt)
    code[TPL_DELTA_OFF] = delta
    return bytes(code), tgt, delta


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
    sec_dir = pe + 0x18 + 0x90          # PE32+ data directory #4 (SECURITY)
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
def emulate(shadow, watts):
    """Mirror exactly what the routine does to the RAM shadow, for verification."""
    tgt, delta = fields_for_watts(watts)
    p = shadow.find(SIG)
    if p < 0:
        return None, None
    out = bytearray(shadow)
    struct.pack_into("<I", out, p, tgt)
    struct.pack_into("<I", out, p + 4, tgt)
    out[p + CKSUM_REL] = (out[p + CKSUM_REL] - delta) & 0xFF
    return bytes(out), p


def _self_check_against_rom(watts):
    rom = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "Bios_OVerClock", "GP104_noheader.rom")
    if not os.path.isfile(rom):
        print(f"[i] reference ROM not found ({rom}); skipping ROM emulation self-check.")
        return True
    nh = open(rom, "rb").read()
    patched, ppos = emulate(nh, watts)
    if patched is None:
        print("[-] SELF-CHECK FAILED: power signature not found in reference ROM.")
        return False
    img0 = patched[0:0x2BE00]                      # PCI image 0 (header-stripped layout)
    cks = sum(img0) & 0xFF
    t = struct.unpack("<I", patched[ppos:ppos + 4])[0]
    l = struct.unpack("<I", patched[ppos + 4:ppos + 8])[0]
    ok = (cks == 0 and t == watts * 1000 and l == watts * 1000)
    print(f"[{'+' if ok else '-'}] ROM emulation: sig@0x{ppos:X}  power={t//1000}/{l//1000}W  "
          f"image0 checksum%256={cks} (0=valid)")
    return ok


# --------------------------------------------------------------------- main ---
def patch(src_path, dst_path, watts):
    if not os.path.isfile(src_path):
        print(f"[-] source not found: {src_path}")
        return False
    if not (91 <= int(watts) <= 130):
        print(f"[-] refusing watts={watts}: out of the sane 91..130 range.")
        return False

    d0 = open(src_path, "rb").read()
    if d0[HOOK_FILE_OFF:HOOK_FILE_OFF + 8] != STOLEN:
        print(f"[-] ABORT: bytes at hook 0x{HOOK_FILE_OFF:X} are "
              f"{d0[HOOK_FILE_OFF:HOOK_FILE_OFF+8].hex(' ')}, expected "
              f"{STOLEN.hex(' ')}.\n    -> Not driver 582.99, or already detoured. Nothing written.")
        return False

    routine, tgt, delta = build_routine(watts)
    d1, sec_rva, sec_off = _add_code_section(d0, NEW_SECTION, routine)
    d2, stolen = _install_detour(d1, HOOK_FILE_OFF, len(STOLEN), sec_rva)
    assert stolen == STOLEN

    # ---- structural verification on the output bytes (pure Python) ----
    ok = True
    pe, opt, _, nsec, secs = _sections(d2)
    _, _, _, nsec0, _ = _sections(d0)
    e9 = d2[HOOK_FILE_OFF]
    rel = struct.unpack("<i", d2[HOOK_FILE_OFF + 1:HOOK_FILE_OFF + 5])[0]
    detour_tgt = (HOOK_RVA + 5 + rel) & 0xFFFFFFFF
    back_rel = struct.unpack("<i", routine[-4:])[0]
    back_tgt = (sec_rva + len(routine) + back_rel) & 0xFFFFFFFF
    # power immediates as written in the file
    wrote_t = struct.unpack("<I", d2[sec_off + TPL_TARGET_OFFS[0]:sec_off + TPL_TARGET_OFFS[0] + 4])[0]
    wrote_l = struct.unpack("<I", d2[sec_off + TPL_TARGET_OFFS[1]:sec_off + TPL_TARGET_OFFS[1] + 4])[0]

    checks = [
        ("new section added", nsec == nsec0 + 1 and secs[-1]["name"] == NEW_SECTION),
        ("section executable", bool(secs[-1]["ch"] & 0x20000000)),
        ("detour is E9 -> section", e9 == 0xE9 and detour_tgt == sec_rva),
        ("stolen bytes preserved in routine", routine[-13:-5] == STOLEN),
        ("routine jumps back to resume", back_tgt == RESUME_RVA),
        ("power immediates == request", wrote_t == watts * 1000 and wrote_l == watts * 1000),
        ("WDDM Gate1 intact (B8 00)", d2[0x7D184:0x7D186] == bytes.fromhex("b800")),
        ("WDDM Gate2 intact (JZ 84)", d2[0x1815EB4] == 0x84),
    ]
    for name, cond in checks:
        print(f"[{'+' if cond else '-'}] {name}")
        ok = ok and cond

    ok = _self_check_against_rom(watts) and ok

    if not ok:
        print("\n[-] Verification failed -- nothing written.")
        return False

    same = os.path.abspath(src_path) == os.path.abspath(dst_path)
    if not same and os.path.exists(dst_path):
        print(f"[-] destination exists, not overwriting: {dst_path}")
        return False
    os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
    open(dst_path, "wb").write(d2)
    print(f"\n[+] {watts} W: power dword 0x{tgt:X} ({tgt} mW), checksum delta 0x{delta:X}")
    print(f"[+] section {NEW_SECTION} @rva 0x{sec_rva:X} (file 0x{sec_off:X}), routine {len(routine)} B")
    print(f"[+] size {len(d0)} -> {len(d2)} (cert stripped, section added)")
    print(f"[+] written: {dst_path}")
    print(f"[!] Re-sign before installing:  powershell -ExecutionPolicy Bypass -File sign_driver.ps1")
    return True


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print("Usage: python patch_p6_powerlimit.py <source nvlddmkm.sys> "
              "<dest nvlddmkm.sys> <watts>")
        sys.exit(1)
    sys.exit(0 if patch(sys.argv[1], sys.argv[2], int(sys.argv[3])) else 1)
