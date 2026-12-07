# NVIDIA Tesla P40 / P6 WDDM Feature-Gate Bypass (Driver 582.99)

Patches two feature-gates in `nvlddmkm.sys` that block WDDM mode on Tesla P40 (GP102).
Driver 582.99 is the last official NVIDIA branch with Pascal support, so this is the
version this repo targets going forward. Earlier writeups for 551.86 have been removed;
the method and tooling are the same, only the offsets differ between driver builds.

The same patch is confirmed working on the **Tesla P6 (GP104)** — the driver binary is
shared across all GPUs in the package and the WDDM gate isn't model-specific, so only
the install steps differ slightly. See [Tesla P6 (GP104)](#tesla-p6-gp104) below.

## Background

Up to driver 551.61, WDDM worked on the P40 purely via registry values
(`AdapterType=1`, `GridLicensedFeatures=7`). Starting with 551.86, NVIDIA added a
license/whitelist check in the kernel driver that blocks this path for Tesla cards
without an active GRID Enterprise license, resulting in Windows Error 43.

The registry key `AllowWddmOnTesla` already existed internally before this change
(it's present even in 551.61), but had no real effect until the new check was wired
up. It reads as an internal NVIDIA override meant for their own testing/enterprise
deployment scenarios — this project just forces that override's success path instead
of actually satisfying the license check.

**Note for anyone following an older P40-WDDM registry-bypass tutorial:** most of
those predate 551.86 and only claim to work "up to 551.61". With the driver patch in
this repo applied first, the same registry values those tutorials set
(`AdapterType=1`, `GridLicensedFeatures=7`, etc.) work again on 582.99 — the patch is
what removes the block those older guides don't account for. You don't need a
different registry procedure, just the patched driver underneath it.

## What's patched and why

Two independent changes in the kernel driver, 6 bytes total out of ~110 MB, nothing
else touched:

| Gate | Function | File offset | Original | Patched | What it does |
|---|---|---|---|---|---|
| 1 | Display driver init | `0x7D184` | `B8 56 00 00 00` | `B8 00 00 00 00` | `MOV EAX, 0x56` → `MOV EAX, 0x00`. Forces this init function's return value from an internal error code to success. |
| 2 | `FUN_1414375a0`-equivalent | `0x1815EB4` | `0F 85 5C 01 00 00` | `0F 84 5C 01 00 00` | `JNZ` → `JZ` (one nibble: `85`→`84`). Inverts the branch condition that gates WDDM-on-Tesla. |

**Why Gate 2 is a condition-flip and not a `JMP` rewrite:** this instruction sits
inside a loop. Overwriting it with an unconditional `JMP` (as an earlier, abandoned
approach for 551.86 did) would also remove the loop's normal iteration/exit logic,
not just the one check it was meant to bypass — that risks corrupting unrelated
control flow instead of just the gate. Flipping `JNZ` to `JZ` keeps the instruction
byte-length and the surrounding branch structure identical; only the condition it
tests is inverted. Since the `AllowWddmOnTesla` flag is 0 by default, the inverted
jump now always lands on the success branch.

Gate 1 is not inside a loop, so a direct return-value patch there is safe as-is.

Both offsets were independently verified against the raw driver binary (exact bytes
at the stated file offsets, not just taken from a decompiler listing) before being
used.

## Requirements

- Tesla P40 or Tesla P6, driver 582.99 (for P6 see the [Tesla P6](#tesla-p6-gp104) section)
- Windows, administrator rights
- Test signing enabled (`bcdedit /set testsigning on`), reboot required
- Secure Boot and HVCI/Memory Integrity must be disabled — the patched driver won't
  load without this even though it's signed, since the signature isn't from NVIDIA

## How to apply

### 1. Enable test signing

```
bcdedit /set testsigning on
```
Reboot.

### 2. Extract the driver

Use 7-Zip to extract the official `582.99` installer into a working folder. You need
`Display.Driver\nvlddmkm.sys` from inside it.

### 3. Patch the driver

```
python patch_p40_wddm.py "Display.Driver\nvlddmkm.sys" "Display.Driver\nvlddmkm.sys"
```

The script verifies the exact original bytes are present at both offsets before
writing anything. If they don't match (wrong driver version, already patched, etc.)
it aborts and writes nothing. Output file is byte-identical to the input except for
the 6 patched bytes — same size, same PE headers.

### 4. Sign the driver

```
powershell -ExecutionPolicy Bypass -File .\sign_driver.ps1 -DriverDir "Display.Driver"
```

Creates a self-signed code-signing certificate (`CN=nv_mod`) in the local machine
store, trusts it, and signs both `nvlddmkm.sys` and the driver's `.cat` file. Both
signing steps must report `Valid`.

### 5. Install the patched driver

Device Manager → Display adapters → NVIDIA Tesla P40 → Update driver → Browse my
computer for drivers → Let me pick from a list → Have Disk → point it at the patched
`Display.Driver` folder → accept the untrusted-publisher warning.

### 6. Enable WDDM in the registry

```
enable_wddm.bat
```

Finds the correct GPU registry subkey automatically and sets `AdapterType=1`,
`GridLicensedFeatures=7`, `EnableMsHybrid=1`, `AllowWddmOnTesla=1`, then resets the
device so the values take effect without a full reboot.

> **Tesla P6:** use `enable_wddm_p6.bat` instead — it's identical but matches
> `"Tesla P6"` in the device name. See the [Tesla P6](#tesla-p6-gp104) section.

The script finds the card by matching `"Tesla P40"` specifically — in the registry
subkey's `DriverDesc` for the registry step, and via WMI (`Win32_PnPSignedDriver`,
filtered on device name and NVIDIA as manufacturer) for the PnP reset step — instead
of a hardcoded instance ID. This means it works regardless of which PCIe slot the
card is in or how Windows numbered the device this boot, without editing the script,
but it deliberately only matches a P40. If you have other NVIDIA Tesla cards
installed alongside it (M40, P100, etc.), they're ignored; only the P40 gets
touched. Using WMI instead of parsing `pnputil`'s own text output also avoids a
locale problem: `pnputil`'s field labels (e.g. `"Instance ID:"` vs. `"Instanz-ID:"`
on German Windows) differ by display language, while WMI property names don't.

If the script can't find a P40 (wrong driver, device not yet installed, or a name
string your vendor customized), or you want to adapt this for a different Tesla
card, you'll need to adjust the match strings in `enable_wddm.bat`. To find the
right values manually:

- **Registry subkey:** `HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}`,
  then check each `000x` subkey's `DriverDesc` value in Registry Editor until you find
  your card.
- **PnP instance ID:** run `pnputil /enum-devices /connected` and look for your card's
  entry (vendor `VEN_10DE` = NVIDIA); the `Instance ID` line is what you need.

### 7. Verify

```
nvidia-smi
```

Should show `Tesla P40` (not a generic/garbled name) with `WDDM` in the
`Driver-Model` column, not `TCC`.

For a second, independent confirmation, GPU-Z (`gpuz.png`) also correctly identifies
the card after patching — driver `582.99`, name `NVIDIA Tesla P40`, no generic/garbled
identification:

![GPU-Z showing NVIDIA Tesla P40 on driver 582.99](gpuz.png)

## Tesla P6 (GP104)

![GPU-Z showing NVIDIA Tesla P6 on driver 582.99](TeslaP6.png)

The patch works on the Tesla P6 as well, confirmed on a Dell P6 (GP104): driver
`582.99`, GPU-Z correctly identifies `NVIDIA Tesla P6` with no generic/garbled name
after patching.


**The kernel patch is unchanged.** `nvlddmkm.sys` is a single binary shared by every
GPU in the package, and Gate 2 disables the Tesla-WDDM license check for *any* card
that hits it, not just the P40 — so the exact 6-byte patch applies byte-for-byte on
the P6. Run `patch_p40_wddm.py` as-is; the read-verification will pass on an unmodified
582.99 `nvlddmkm.sys` regardless of which Tesla card you have.

Two card-specific things differ from the P40 procedure:

### 1. Add the P6's hardware ID to the INF

Driver 582.99 *does* list the Tesla P6, but only for NVIDIA's reference board subsystem
`PCI\VEN_10DE&DEV_1BB4&SUBSYS_11C610DE`. OEM P6 modules report a different subsystem —
a Dell P6, for example, is `PCI\VEN_10DE&DEV_1BB4&SUBSYS_07B11028`. If your card's
subsystem isn't in the INF, Windows won't bind the driver to it (there is no bare
`PCI\VEN_10DE&DEV_1BB4` hardware ID to fall back on).

Find your card's exact hardware ID in Device Manager → the card → Details →
"Hardware Ids" (or GPU-Z). Then add a matching line to the device list in
`Display.Driver\nv_dispwi.inf`, reusing the same `Section026` install section the
existing P6/P40 entries use, plus a string in `[Strings]`:

```ini
; in the [NVIDIA_Devices.NTamd64.10.0...] device-list section:
%NVIDIA_DEV.1BB4.07B1.1028% = Section026, PCI\VEN_10DE&DEV_1BB4&SUBSYS_07B11028
; in the [Strings] section:
NVIDIA_DEV.1BB4.07B1.1028 = "NVIDIA Tesla P6"
```

Replace `07B1` (subsystem device) and `1028` (subsystem vendor) with your card's values
if different — note the hardware-ID order is `SUBSYS_<subdevice><subvendor>`. A helper
script can do this for you and preserve the INF's encoding:

```
python add_inf_device.py "Display.Driver\nv_dispwi.inf" --dev 1BB4 --subsys 07B11028
```

Because you edited the INF, the stock `.cat` no longer matches it. In Test Mode with the
untrusted-publisher override, the embedded signature on `nvlddmkm.sys` is enough to
install. If Windows refuses with *"hash for the file is not present in the catalog"*,
regenerate the catalog from the edited INF and re-sign:

```
inf2cat /driver:"Display.Driver" /os:10_X64
powershell -ExecutionPolicy Bypass -File .\sign_driver.ps1 -DriverDir "Display.Driver"
```

### 2. Use `enable_wddm_p6.bat`

Identical to `enable_wddm.bat` except it matches `"Tesla P6"` (both in the registry
`DriverDesc` scan and the WMI PnP-reset step). Everything else is the same: enable test
signing, disable Secure Boot / HVCI, patch, sign, install via Have Disk, then verify.

### Order of operations for the P6

1. `patch_p40_wddm.py` on `Display.Driver\nvlddmkm.sys` (unchanged).
2. Add the hardware ID to `nv_dispwi.inf` (`add_inf_device.py`, or by hand).
3. `sign_driver.ps1` **after** 1 and 2, so the embedded signature covers the patched `.sys`.
4. Install via Device Manager → Have Disk → the `Display.Driver` folder.
5. `enable_wddm_p6.bat`, then `nvidia-smi`.

## Known limitations

- Specific to 582.99. Porting to other versions means re-locating both offsets;
  `AllowWddmOnTesla` is a stable string anchor to start from in Ghidra, but exact
  offsets and surrounding bytes will differ per build.
- Gate 2's `JNZ`→`JZ` flip forces success unconditionally for any card hitting this
  check, not just the P40 — it doesn't discriminate by GPU model. Anyone using this
  patch is implicitly bypassing the license check for Tesla-class WDDM entirely, not
  specifically whitelisting the P40.
- Kernel-mode binary patching. No WHQL certification, test-signing requirement,
  standard risks apply. Use at your own risk.

## TODO (low priority)

- Check whether WDDM can be enabled the "normal" way via `nvidia-smi -dm 0`, the way
  it already works on cards like the M40, instead of requiring the registry hack at
  all.
- Replace the Gate 2 patch with something that doesn't blanket-bypass the license
  check for all GRID-capable cards — e.g. an actual P40-specific condition — so the
  bypass is scoped to this GPU rather than acting as a general license-check
  defeat for anyone with any Tesla/GRID card. Until this is done, treat this patch
  as "disables the Tesla WDDM license check entirely," not as "a P40-specific fix."

## Credits

Ghidra 12.2 (NSA) for disassembly/decompilation. Research and patch development
through a mix of manual Ghidra work and AI-assisted analysis (Claude for structural
verification and sanity-checking offsets against the raw binary, other tools for
decompiler exploration and script generation). The `AllowWddmOnTesla` string was
found by searching the binary for "tesla" by hand.

## License

MIT
