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

> **Fastest path:** run `patch_driver.ps1` (right-click → Run with PowerShell). It extracts
> the driver, applies the WDDM **and** power-limit patches, signs, and installs — in a few
> prompts. See [Quick start (interactive)](#quick-start-interactive). The manual steps below
> are what it automates and what the power-limit patch builds on.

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

## Tesla P6 vBIOS: raising the power limit (90 → 100/110 W)

> **Status: tested, does not work.** Flashed by programmer on a Dell Tesla P6 with
> driver 582.99, both the image with the NVGI header (`PL110_raw512k`) and the one
> without it (`PL110_noheader_raw512k`) give **Code 43**. The card still enumerates, but
> the driver fails to start it. The stock image works. The only difference is the 5 bytes
> below, and the checksums are valid. So the card or the driver rejects any edit to the
> power table. This matches the Tesla P40 research in
> `Bios_OVerClock/p40-ram-shadow-overclock-main` ("Multiple direct physical VBIOS edits
> failed during initialization"). That research raised the P40 limit from 250 to 300 W by
> editing the driver's in-RAM copy of the vBIOS instead of the flash, on Linux. The rest
> of this section documents what was tried, so nobody has to repeat it.
>
> **The same idea is now implemented for Windows** — a small detour added to
> `nvlddmkm.sys` that rewrites the power limit in the driver's RAM copy of the vBIOS, so
> the physical ROM stays stock and the card's POST integrity check is never involved. See
> [Raising the power limit via a driver patch](#raising-the-power-limit-via-a-driver-patch-tesla-p6-and-p40-working).

The Dell Tesla P6 (vBIOS `86.04.68.00.01`) ships with a 90 W power limit (minimum 70 W).
`nvidia-smi -pl` cannot go above the vBIOS maximum, so the only way to raise the limit is
to edit the vBIOS. These images change **only the power limit**. Clock, voltage and memory
tables stay byte-identical to stock.

Why only the power limit: with a fixed power budget the card throttles on power before it
reaches its clock ceiling, so higher clocks in the vBIOS gain little. Spend the extra
watts with reversible runtime clock offsets instead, if your overclocking tool can attach
to the card in WDDM mode.

### What is changed

Five bytes, all inside the **Power Policy Table**. The table is found through the BIT
(BIOS Information Table): token `0x50` (`PERF_PTRS` v2), field 11 "Power Policy Table
Pointer". It starts at file offset `0x20667`. File offsets below are for a file that
begins with the NVGI header (an nvflash `.rom` or a full chip dump):

| File offset | Field | Stock | 100 W image | 110 W image |
|---|---|---|---|---|
| `0x206EB` | minimum | 70 000 mW | unchanged | unchanged |
| `0x206EF` | default | 90 000 mW | 100 000 mW | 110 000 mW |
| `0x206F3` | maximum | 90 000 mW | 100 000 mW | 110 000 mW |
| `0x2BDFF` | checksum compensation byte | `0x83` | `0x15` | `0xA7` |

The values are little-endian `uint32` in milliwatts. The byte at `0x2BDFF` keeps the 8-bit
checksum of PCI image 0 (`0xA00`–`0x2C7FF`) at zero. In every file, both PCI images
(legacy and UEFI) sum to zero. The offsets are only valid for this exact vBIOS; for any
other version, locate the Power Policy Table through the BIT first.

Leave these alone:

- The other `90 000` values in the dump (around `0x40xxx`) are InfoROM black-box
  records. Each one carries a timestamp, so they are logs, not settings.
- The values 60/55/50/45 W just before the table are left at stock. They look like
  platform step-down levels (battery/thermal), but that is not verified.

### Files (`Bios_OVerClock/`)

| File | Size | Use |
|---|---|---|
| `p6_stock.rom` | 301 568 B | stock, from `nvflash --save` (recovery via nvflash) |
| `p6_pl100.rom`, `p6_pl110.rom` | 301 568 B | for nvflash |
| `Tesla/W25Q40EW1.8V_ori.BIN` | 524 368 B | stock chip dump (recovery via programmer) |
| `Tesla/W25Q40EW1.8V_PL100.BIN`, `..._PL110.BIN` | 524 368 B | programmer, same format as the dump |
| `Tesla/W25Q40EW1.8V_PL100_raw512k.bin`, `..._PL110_raw512k.bin` | 524 288 B | programmer, exactly the chip size |
| `Tesla/W25Q40EW1.8V_PL100_noheader_raw512k.bin`, `..._PL110_noheader_raw512k.bin` | 524 288 B | programmer, NVGI header removed (fallback, see below) |

The chip is a 512 KiB W25Q40EW (1.8 V). The programmer software appends an 80-byte
`-Configuration-` trailer to its dumps, which makes them 524 368 B instead of 524 288 B.
The trailer is not part of the chip. Use the full-dump files with the same programmer
software that made the dump, and the `raw512k` files with anything else.

### The NVGI header: keep it or remove it

Every file of this vBIOS starts with a `0xA00`-byte block with the signature `NVGI`. The
standard PCI expansion ROM (`55 AA` … `PCIR`) starts after it, at `0xA00`. NVIDIA's BIT
documentation only says that a firmware file "may contain data for HW consumption
preceding the PCI Expansion ROM". On this card the block contains a list of register
writes (addresses `0x0008xxxx`, including the IDs `10DE:11C6`) followed by a code-like
region. No CRC32, MD5, SHA-1, SHA-256 or SHA-384 of the image was found in it.

The tweaker's author recommends removing the header ("keeping the vbios header might
result in a bricked card"), but gives no reason and says testing was limited. The
evidence on this card does not settle it either way:

- The stock chip contains the header, and the card works with it. The "keep" images
  differ from that working layout by the 5 bytes above only.
- A header-less image did not stop the card from enumerating. Code 43 is a driver error
  on a device that Windows has found. That image also had modified clocks, so it proves
  nothing about the header on its own.
- BIT pointers are relative to the start of the PCI image (`55 AA`), not to the start of
  the file. Removing the header therefore does not break references inside the vBIOS.

Result: both variants give Code 43, so the header is not what decides it. The edited
power table is rejected either way.

### Flashing

**Programmer (reliable).** Write the chosen image to the W25Q40EW with a 1.8 V adapter.
Keep `Tesla/W25Q40EW1.8V_ori.BIN` for recovery.

**nvflash (no disassembly, not working yet).**

- Stock `nvflashk` rejects the edited image with `Invalid firmware image detected`.
- OMGVflash v5.780 (a fully patched nvflash) accepts the image, and `-6` overrides the
  subsystem ID mismatch.
- The write itself then failed with `PROGRAMMING ERROR: EEPROM Program failed`, most likely
  because of flash write protection. Whether `--protectoff` can lift it on this module is
  not known yet. If it can't, the protection is in hardware and only a programmer will do.

```
OMGVflash.exe --protectoff
OMGVflash.exe -6 p6_pl100.rom
```

### Verify

- `nvidia-smi -q -d POWER`: `Max Power Limit` should read 100 W (or 110 W).
- Device Manager: no Code 43.
- Watch temperatures under sustained load. The test laptop originally shipped with a
  Quadro P5000 Mobile (also GP104) rated at 100 W, so 100 W is within what its cooling
  and MXM power delivery were designed for. 110 W is above that.
- If `Max Power Limit` is right but the card still caps lower under load, the platform
  step-down levels mentioned above are the next thing to check.

### Why not use Nvidia-vBIOS-Clock-Power-Tweaker as shipped

The first attempt used the tweaker as shipped, and the card came back with Code 43. That
output differed from stock in 28 bytes, after accounting for the removed header:

- **The header was removed.** "Remove" was the default.
- **The base clock was raised above the stock boost.** The P6 has only two distinct
  clocks (1012 and 1506 MHz). The tool labelled them "boost" and "max" and left "base"
  empty, so raising "boost" actually wrote a base clock of 1582 MHz, above the stock boost
  of 1506 MHz. The order check could not catch this.
- **Unrelated bytes were rewritten.** The tool rewrote the power-slider bytes and set
  arbitrary VP limits.

The tweaker's checksum fix was correct, so the checksum was not the cause. The copy in
`Bios_OVerClock/Nvidia-vBIOS-Clock-Power-Tweaker-main` has these bugs fixed (see the
"Local changes" section of its README). A power-only edit saved with the fixed tool is
byte-identical to `p6_pl100.rom`.

## Raising the power limit via a driver patch (Tesla P6 and P40, working)

Because flashing an edited power table gives Code 43 (above), the power limit is raised
the same way the Tesla P40 research did it on Linux: **leave the physical ROM stock and
edit the writable copy of the vBIOS that the driver builds in host RAM** during init,
before it reads the Power Policy Table out of that copy. The card's own firmware
authentication never sees the change, so it initializes normally; only the driver's RAM
copy carries the higher limit.

`patch_powerlimit.py` does this as a second patch on top of the WDDM-patched
`nvlddmkm.sys` (driver `582.99`). Driver 582.99 is one unified binary for every Pascal
card, so the hook and object layout are identical across cards; only four immediates in
the injected routine differ per card (the scan signature, the target, the checksum-comp
offset and the delta). Two profiles are built in:

| Profile | Card | Stock → target | Scan signature | Checksum byte |
|---|---|---|---|---|
| `p6`  | Tesla P6 (GP104, `DEV_1BB4`)  | 90 W → 100/110 W | `90 5F 01 00` ×2 (90 000 mW) | `power_pos + 0xB710` |
| `p40` | Tesla P40 (GP102, `DEV_1B38`) | 250 W → 300 W    | `90 D0 03 00` ×2 (250 000 mW) | `power_pos + 0x7D4D` |

(`patch_p6_powerlimit.py` is the older P6-only equivalent; `patch_powerlimit.py`
supersedes it and produces byte-identical P6 output.)

### Quick start (interactive)

`patch_driver.ps1` does the whole flow in a few prompts: right-click it → **Run with
PowerShell** (it self-elevates for signing/installing). It:

1. finds Python;
2. gets the 582.99 driver — either an **already-extracted `Display.Driver` folder**, or it
   **extracts one from the NVIDIA installer `.exe`** for you (NVIDIA installers are 7-Zip
   self-extracting archives, so this needs [7-Zip](https://www.7-zip.org/); install it with
   `winget install 7zip.7zip` if you don't have it). Extraction lands in `_nvidia_extracted\`;
3. asks the card (P6/P40) and the wattage;
4. copies the folder and patches `nvlddmkm.sys` — WDDM gate patch (`patch_p40_wddm.py`,
   skipped if already applied) then the power-limit patch (`patch_powerlimit.py`);
5. signs the `.sys` and `.cat` (`sign_driver.ps1`);
6. offers to install it (`pnputil /add-driver /install`) and run the WDDM enable script,
   after checking that Test Mode is on.

Everything in the manual sections below is what it automates.

Prebuilt, ready-to-sign driver folders are also included:
`Display.Driver_PL100`, `Display.Driver_PL110` (P6) and `Display.Driver_P40_PL300` (P40) —
sign one with `sign_driver.ps1 -DriverDir <folder>` and install it.

### How it works

The RM function that parses the vBIOS BIT structure is entered with `RCX` = the `bios`
object. By then the NVGI header has been stripped, so the shadow starts at the PCI image
(`55 AA`). The shadow pointer is `[RCX+0x2E8]` and its size `[RCX+0x2F0]` — the **same
object layout** as the P40's `bios+0x2e8` / `bios+0x2f0`.

The patch installs an 8-byte detour (`E9 rel32`) at that function's entry (file
`0x1798B0`, runtime `0x14017A0B0`) into a new executable section `.nvpl` (130 bytes). The
routine there:

1. loads the shadow pointer and size, and bails out unless the shadow starts with `55 AA`;
2. scans for the card's power signature — the two adjacent equal uint32 of the default and
   maximum power (P6: `90 5F 01 00` ×2 = 90 000 mW; P40: `90 D0 03 00` ×2 = 250 000 mW),
   which occurs exactly once in a stock image;
3. rewrites both dwords to the requested wattage;
4. subtracts the byte-sum delta from the checksum compensation byte at
   `power_pos + checksum_rel` (P6 `0xB710`, P40 `0x7D4D`), so the additive 8-bit checksum
   of the containing image is unchanged — the same byte an offline ROM editor fixes;
5. runs the 8 original stolen bytes verbatim (`40 53 55 57 48 83 EC 40` =
   `push rbx; push rbp; push rdi; sub rsp,0x40`) and jumps back to `0x14017A0B8`.

Every step is guarded by an exact-byte check, so on a card whose signature is absent (or
on any other layout) the routine no-ops instead of corrupting the shadow — a P6 build run
on a P40 simply does nothing, and vice versa. It is idempotent (after the first run the
signature is gone, so a re-entry finds nothing) and register-safe (it saves and restores
flags and every register it touches, and preserves `RCX`).

The in-file edits are: strip the Authenticode signature (the size changes, so it has to be
re-signed anyway), append the `.nvpl` section, bump `NumberOfSections` / `SizeOfImage` /
the PE checksum, and write the 8-byte detour. The WDDM gate patches and everything else
are left byte-for-byte unchanged.

### Build

```
# Tesla P6 (GP104)
python patch_powerlimit.py Display.Driver\nvlddmkm.sys PowerLimit\pl100\nvlddmkm.sys p6 100
python patch_powerlimit.py Display.Driver\nvlddmkm.sys PowerLimit\pl110\nvlddmkm.sys p6 110
# Tesla P40 (GP102)
python patch_powerlimit.py Display.Driver\nvlddmkm.sys PowerLimit\p40_pl300\nvlddmkm.sys p40 300
```

Run it on your already-WDDM-patched `nvlddmkm.sys`. No third-party Python modules are
needed. Before writing, the script verifies the output itself:

- structural PE checks (section added and executable, detour is `E9` to `.nvpl`, stolen
  bytes verbatim, routine jumps back to the resume address, signature/target/checksum-rel
  immediates correct, **both WDDM gates still intact**);
- a logic self-check that **emulates the routine against the real card ROM**
  (`Bios_OVerClock/GP104_noheader.rom` for the P6, `GP102_noheader.rom` for the P40):
  the signature must be unique and land at the expected offset, the power fields must read
  the requested wattage, and the additive checksum of the containing image must be
  unchanged (for the P6 that image sums to 0; the check verifies the sum is preserved
  either way, and that both the power bytes and the pad byte lie in the same region).

Prebuilt results are in `PowerLimit/pl100/`, `PowerLimit/pl110/` and `PowerLimit/p40_pl300/`.

### Install

1. `python patch_powerlimit.py ...` to produce the patched `nvlddmkm.sys`.
2. Copy the whole `Display.Driver` folder, drop the patched `.sys` over its `nvlddmkm.sys`,
   then re-sign the `.sys` and the `.cat` and trust the cert:
   `powershell -ExecutionPolicy Bypass -File sign_driver.ps1 -DriverDir <that folder>`
   (the stale `.cat` hash is tolerated in Test Mode because the `.sys` carries a valid
   embedded signature from the trusted test cert).
3. Test Mode on (`bcdedit /set testsigning on`, reboot), Secure Boot / HVCI off — same
   requirements as the WDDM patch.
4. Install the driver package (Device Manager → Update driver → Have Disk → `nv_dispwi.inf`),
   then run the WDDM enable script (`enable_wddm_p6.bat` for the P6).

### Verify

- `nvidia-smi -q -d POWER` → `Max Power Limit` should read the new wattage (P6 100/110 W,
  P40 300 W) and `Default Power Limit` should match (both the default and the max are
  raised, so the limit applies without an `nvidia-smi -pl` call — which WDDM often refuses
  anyway).
- No Code 43 in Device Manager; the card initializes normally.
- Under sustained load, confirm the card actually **draws** above its stock limit — a
  higher reported limit that never translates into higher measured power is not a win (the
  distinction the P40 `METHOD.md` draws between a policy readback and a loaded result).
  `nvidia-smi dmon -s p` while a GPU workload runs shows the `pwr` column.

For the P6, 100 W is within what this laptop's cooling and MXM power delivery were built
for (it shipped with a 100 W Quadro P5000 Mobile, also GP104); 110 W is above that. For the
P40, 250 → 300 W is what the Linux host-RAM research used. Watch temperatures.

### Status and recovery

**Tesla P6 — confirmed working on a Dell Tesla P6**, driver `582.99`, WDDM. `nvidia-smi -q
-d POWER` reports `Max / Default / Current = 100.00 W` (`pl100`) or `110.00 W` (`pl110`),
`Min 70.00 W`, no Code 43. Under a FurMark load the `pwr` column reaches **103–106 W** at
100 % utilisation (temp ~55 °C), so the higher limit is real draw, not just a readback.
110 W going through means there is no 100 W platform/SBIOS cap on the reported limit on
this chassis.

**Tesla P40 — built and verified offline**, derived and self-checked against a real P40
vBIOS (`86.04.?? / 24576.161020`, same table layout as the Linux research card: stock
clock values `0x02fd` / `0x02fd8bf6` match, and the `0x37fff` checksum byte and `0x302b2`
power table line up). An on-hardware test is the remaining step for the P40.

Both are also verified offline before each build (PE re-parse, end-to-end disassembly, and
the ROM-logic emulation above). Because the physical ROM is untouched, the worst case from
a bad build is a BSOD or Code 43 during init, undone by reinstalling the stock `582.99`
driver.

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
- ~~Raise the Tesla P6 power limit (90 → 100/110 W) without flashing.~~ **Done** — see
  [Raising the power limit via a driver patch](#raising-the-power-limit-via-a-driver-patch-tesla-p6-and-p40-working)
  and `patch_powerlimit.py`. The host-RAM shadow method from
  `Bios_OVerClock/p40-ram-shadow-overclock-main` is ported to Windows as a detour on
  `nvlddmkm.sys`: it edits the driver's in-RAM copy of the vBIOS (shadow at `bios+0x2E8`,
  size at `bios+0x2F0`, same layout as the P40) and leaves the physical ROM stock. Confirmed
  on the P6: `nvidia-smi` reports 100/110 W and FurMark pulls 103–106 W under load. The same
  tool has a `p40` profile (250 → 300 W), derived and verified offline against a real P40
  vBIOS; an on-hardware P40 test is the only open item.

## Credits

Ghidra 12.2 (NSA) for disassembly/decompilation. Research and patch development
through a mix of manual Ghidra work and AI-assisted analysis (Claude for structural
verification and sanity-checking offsets against the raw binary, other tools for
decompiler exploration and script generation). The `AllowWddmOnTesla` string was
found by searching the binary for "tesla" by hand.

## License

MIT
