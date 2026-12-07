"""
Add a GPU hardware ID to an NVIDIA driver .inf so Windows will bind the driver
to a card the stock package doesn't list (e.g. Tesla P6, DEV_1BB4).

How it works
------------
It does NOT invent an install section. For every "models" section in the INF
(any section that already contains a `PCI\VEN_10DE&DEV_xxxx` device line) it
reuses the install section of the FIRST NVIDIA device already present there, and
appends one new device line for your card next to it. That guarantees the new
card uses a known-good, correctly-decorated install section in each section.
It then adds the display string to [Strings].

Idempotent: if the hardware ID is already in the INF, it changes nothing.
Encoding (UTF-16 / UTF-8 / ANSI) is detected and preserved. A .bak backup of
the original INF is written next to it the first time.

Matching tip (read this before choosing --subsys)
--------------------------------------------------
Windows binds on the MOST specific hardware ID that matches. Your card reports a
subsystem ID (GPU-Z: "10DE 1BB4 - 1028 07B1" -> SUBSYS_07B11028). You can either:

  * match that exact subsystem:   --dev 1BB4 --subsys 07B11028
  * match the chip regardless of OEM subsystem (simplest, recommended):
                                  --dev 1BB4            (no --subsys)

If you pass --subsys it MUST equal your card's real subsystem (Device Manager ->
card -> Details -> "Hardware Ids"), or the line won't match anything.

Usage
-----
    python add_inf_device.py <driver.inf> [--dev 1BB4] [--subsys 07B11028]
                             [--name "NVIDIA Tesla P6"] [--install-section SEC]

Defaults: --dev 1BB4, --name "NVIDIA Tesla P6", no subsys (bare DEV match).
"""

import argparse
import os
import re
import sys

VEN = "10DE"  # NVIDIA

# A models-section device line:  %StringKey% = InstallSection, PCI\VEN_...DEV_...
DEVICE_LINE = re.compile(
    r'^(?P<indent>\s*)%(?P<key>[^%]+)%\s*=\s*'
    r'(?P<install>[^,]+?)\s*,\s*(?P<hwids>.*\S)\s*$'
)
SECTION_HEADER = re.compile(r'^\s*\[(?P<name>[^\]]+)\]\s*$')


def read_inf(path):
    """Return (text, encoding) with the BOM/encoding detected and stripped."""
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16"), "utf-16"
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("cp1252"), "cp1252"


def write_inf(path, text, encoding):
    with open(path, "wb") as f:
        f.write(text.encode(encoding))


def guess_eol(lines):
    for ln in lines:
        if ln.endswith("\r\n"):
            return "\r\n"
        if ln.endswith("\n"):
            return "\n"
    return "\r\n"


def build_identity(dev, subsys):
    dev = dev.upper()
    if subsys:
        subsys = subsys.upper()
        if len(subsys) != 8 or not re.fullmatch(r"[0-9A-F]{8}", subsys):
            raise ValueError(
                f"--subsys must be 8 hex digits (subdevice+subvendor), got {subsys!r}")
        hwid = f"PCI\\VEN_{VEN}&DEV_{dev}&SUBSYS_{subsys}"
        key = f"NVIDIA_DEV.{dev}.{subsys[:4]}.{subsys[4:]}"
    else:
        hwid = f"PCI\\VEN_{VEN}&DEV_{dev}"
        key = f"NVIDIA_DEV.{dev}"
    return hwid, key


def section_spans(lines):
    """Yield (name, start_idx, end_idx) for each [Section]; body is start..end-1."""
    spans = []
    cur_name, cur_start = None, None
    for i, ln in enumerate(lines):
        m = SECTION_HEADER.match(ln)
        if m:
            if cur_name is not None:
                spans.append((cur_name, cur_start, i))
            cur_name, cur_start = m.group("name").strip(), i + 1
    if cur_name is not None:
        spans.append((cur_name, cur_start, len(lines)))
    return spans


def main():
    ap = argparse.ArgumentParser(description="Add a GPU hardware ID to an NVIDIA INF.")
    ap.add_argument("inf", help="Path to the driver .inf")
    ap.add_argument("--dev", default="1BB4", help="Device ID hex, default 1BB4 (Tesla P6)")
    ap.add_argument("--subsys", default=None,
                    help="Subsystem id, 8 hex = subdevice+subvendor (e.g. 07B11028). "
                         "Omit to match the chip regardless of OEM subsystem.")
    ap.add_argument("--name", default="NVIDIA Tesla P6", help="Display name")
    ap.add_argument("--install-section", default=None,
                    help="Force this install section instead of cloning an existing "
                         "card's. Advanced; usually leave unset.")
    args = ap.parse_args()

    if not os.path.exists(args.inf):
        print(f"[-] INF not found: {args.inf}")
        return 1

    try:
        new_hwid, new_key = build_identity(args.dev, args.subsys)
    except ValueError as e:
        print(f"[-] {e}")
        return 1

    text, enc = read_inf(args.inf)
    lines = text.splitlines(keepends=True)
    eol = guess_eol(lines)
    print(f"[i] INF encoding: {enc}, {len(lines)} lines.")
    print(f"[i] New hardware id: {new_hwid}")
    print(f"[i] New string key:  {new_key}")

    # Idempotency: already present?
    if re.search(re.escape(new_hwid) + r'(?![0-9A-Za-z_])', text, re.IGNORECASE):
        print(f"[!] {new_hwid} is already in the INF. Nothing to do.")
        return 0

    spans = section_spans(lines)

    # Collect insertions as (line_index_to_insert_before, text) to apply later.
    device_insertions = []  # into models sections
    sections_touched = 0

    for name, start, end in spans:
        if name.lower().startswith("strings"):
            continue
        # Find the first NVIDIA device line in this section -> template.
        template = None
        for i in range(start, end):
            m = DEVICE_LINE.match(lines[i])
            if not m:
                continue
            if re.search(rf'PCI\\VEN_{VEN}&DEV_[0-9A-Fa-f]{{4}}', m.group("hwids")):
                template = (i, m)
                break
        if not template:
            continue

        ti, m = template
        indent = m.group("indent")
        install = args.install_section if args.install_section else m.group("install").strip()
        line_eol = "\r\n" if lines[ti].endswith("\r\n") else ("\n" if lines[ti].endswith("\n") else eol)
        new_line = f"{indent}%{new_key}% = {install}, {new_hwid}{line_eol}"
        # Insert right after the template line.
        device_insertions.append((ti + 1, new_line))
        sections_touched += 1

    if sections_touched == 0:
        print("[-] ABORT: no NVIDIA models section found (no existing "
              f"PCI\\VEN_{VEN}&DEV_xxxx line). Is this the right INF?")
        return 1

    # Find the [Strings] section to add the display name.
    strings_span = None
    for name, start, end in spans:
        if name.lower() == "strings":
            strings_span = (start, end)
            break
    if strings_span is None:
        # fall back to first section whose name starts with "strings"
        for name, start, end in spans:
            if name.lower().startswith("strings"):
                strings_span = (start, end)
                break

    string_line = f'{new_key} = "{args.name}"{eol}'
    string_insertion = None  # (index, text) or ("append_section", None)
    if strings_span is not None:
        s_start, s_end = strings_span
        # Skip trailing blank lines so it reads tidy.
        insert_at = s_end
        while insert_at > s_start and lines[insert_at - 1].strip() == "":
            insert_at -= 1
        string_insertion = (insert_at, string_line)
    else:
        string_insertion = ("append", f"{eol}[Strings]{eol}{string_line}")

    # Backup once.
    bak = args.inf + ".bak"
    if not os.path.exists(bak):
        write_inf(bak, text, enc)
        print(f"[+] Backup written: {bak}")
    else:
        print(f"[i] Backup already exists, keeping it: {bak}")

    # Apply all insertions. Device insertions + the (possibly earlier) string
    # insertion share one index space, so apply from highest index to lowest.
    all_ins = list(device_insertions)
    if string_insertion[0] == "append":
        append_text = string_insertion[1]
    else:
        append_text = None
        all_ins.append(string_insertion)
    for idx, txt in sorted(all_ins, key=lambda t: t[0], reverse=True):
        lines.insert(idx, txt)
    if append_text is not None:
        if lines and not lines[-1].endswith(("\n", "\r\n")):
            lines[-1] += eol
        lines.append(append_text)

    new_text = "".join(lines)
    write_inf(args.inf, new_text, enc)

    # Verify.
    check_text, _ = read_inf(args.inf)
    ok = (new_hwid.lower() in check_text.lower()) and (new_key in check_text) \
        and (f'"{args.name}"' in check_text)
    print(f"[+] Added device line to {sections_touched} models section(s).")
    print(f"[+] Added string: {new_key} = \"{args.name}\"")
    if ok:
        print(f"\n[+] Done. {args.inf} updated. Original saved as {bak}.")
        print("    Next: re-run sign_driver.ps1 so the signed .sys/.cat match, then")
        print("    install via Device Manager -> Have Disk.")
        return 0
    print("\n[-] VERIFICATION FAILED: expected text not found after write. "
          f"Restore from {bak} and check manually.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
