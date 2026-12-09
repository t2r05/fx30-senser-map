# FX30 6.01 · 4K 3:2 Open Gate 50p — minimal reproducible payload set

Scope: ILME-FX30, firmware **6.01**, PAL. 3840x2560 (3:2), XAVC HS 4K,
HEVC Main10 4:2:0, 50p. RAM-only; nothing here writes to the camera's
filesystem or firmware.

This is the smallest set that both (a) runs as-is and (b) can be rebuilt from
source. Nothing is held back: the headers are the compile inputs, so the
design JSON that generated them is not needed to reproduce the build.

## Files

| File | Step key | SHA-256 | Role |
|---|---|---|---|
| `libJit_fx30_L19_50p.so` | **N100** | `a44867abaf9549e58f222d4e8c3057e8cdcd0560aae8700df58cff482e0f18d8` | encoder side: L19 design + p50 group (3840x2560, UseCore=2, level 6.0) |
| `libJit_fx30_L20_50p.so` | **N101** | `76a2ac0f74e8bd728fa453f400acfda9d7efdc961c6c6695dbd12f4049051496` | put-back counterpart of N100 |
| `libJit_fx30_L5_50p_sensor.so` | — | `388f14e1af244d0d3681f890ab4c7f6389d25b551019c9651cfd460d5effb5e6` | sensor side, mode 0x830 (used in the verified run; 6.00/6.01 addressing is shared) |
| `libJit_fx30_L6_50p_sensor.so` | — | `98996e2efe708f2b9b6ff266f695bb6032c6631a4542ce01c9a817eb3217db4a` | put-back counterpart of the sensor step |
| `expected_mp_ogfile50p_fx30_v1.h` | — | `b12fbe9e38f8f47a9c94fc409dda2d2ac0fd7318cbc2344b9ed213738962293c` | encode-side site/guard table (506 av-cam + 21 libmpr sites, 527 total) |
| `expected_sites_ogsq50_fx30_v1.h` | — | `cdd5f96ca1a8f9387af01d46bc71fa20e309e1e09ae56082cda680719c3d1589` | sensor-side 50p site table |
| `D-50p-rec-830.json` | — | `a25c9b9a9b3ef0fe9eeb82fc63ca58403972896f4c7c28d63776cc24abb3cbb1` | 0x830 stored drive-parameter record |

## Version gate — read this before using any file

The 6.01 files are address-specific. Do **not** substitute the 6.00 pair
(`libJit_fx30_L19_50p_relink.so` / `L20_50p_relink.so`, step keys N102/N103 in
the 6.00 recipe). Their guards expect 6.00 addressing and are rejected on
6.01. Conversely, do not use the N100/N101 pair here on a 6.00 body.

Verify by SHA-256 before use. A matching hash means you have the same bytes
that produced the results in #29.

## Recipe (verified)

All steps RAM-only. From a clean state:

```
check --remove-library          # clear leftovers; 101 sites should read stock
apply: L5 + L16 + N100 + S16    # sensor window, output size, encoder, rear screen
```

Then select `XAVC HS 4K` / 50p in the camera menu and record.

Ordering note: N100's guard expects stock `libmpr` at site `0x21ff60`. Do not
apply an L19-only encoder step before N100, or the guard rejects the write
(`OUTCOME: NOTHING WRITTEN`).

Put-back:

```
N101                            # encoder put-back
L6_50p_sensor                   # sensor put-back
check --remove-library          # clear helper residue
```

Power note: after a short power-off (about 10 s, battery in) the AP side keeps
its patch while CP resets — the file is still 3840x2560 but only the top 16:9
area has picture. Pull the battery for 10 s for a full reset, then re-apply.

## Runner and Mac

Use the kit's own `fx30_run.py` / `fx30_apply.py`; N100 and N101 are registered
there by SHA pin. Use a recent upstream `main` — the macOS USB-claim fixes
(commits `441f4436` and `a6be968a2`, both 2026-12-05) are already merged.

On macOS the launcher is `macos/run.sh`; run `macos/setup.command` once to
create `.venv`. A live run needs `sudo` because macOS keeps its own mass
storage driver on the camera. `--dry-run` and `--selftest` need no sudo and
send nothing. There is no 50p-specific `.command` in that folder, so supply
the steps through the generic `run.sh apply` path.

## Rebuilding the two encoder libraries from source

The compile input is the header, not the design JSON. The upstream kit already
contains `helper/readcheck.c`, `helper_fx30/gen_fx30_write.py` and
`helper_fx30/build_fx30_write.sh`. With `expected_mp_ogfile50p_fx30_v1.h`
placed in `helper/`, the N100 build is the same compiler invocation as the
standard L19 step, with the header swapped:

```
CC=(python -m ziglang cc -target aarch64-linux-gnu -std=gnu11 -O1 \
    -fPIC -shared -nostdlib -ffreestanding -fno-stack-protector \
    -fno-builtin -fno-asynchronous-unwind-tables \
    -Wl,-soname,libJit.so -Wl,--no-undefined -Wl,-z,now -g0 -s \
    -Wl,-z,max-page-size=4096)
"${CC[@]}" -DLEVEL=19 '-DMP_H="expected_mp_ogfile50p_fx30_v1.h"' \
    -DAVCAM_PHYS=0x401000000UL readcheck.c -o libJit_fx30_L19_50p.so
```

N101 is the same with `-DLEVEL=20`. Rebuilds are byte-identical with the same
zig version; different zig versions can change the section-header bytes
outside `PT_LOAD` without changing runtime behaviour, so compare the loaded
segments, not only the whole-file SHA.

The sensor-side header and the 0x830 record are supplied above; their build
uses the kit's standard `expected_sites_*` path with `MULTI_REC` set.

## Known boundaries

- No independent menu entry. `3.8K OG` is an in-place label rename (#28).
- XML sidecar still writes 2160 / 16:9.
- In-camera 3:2 playback and HDMI output are separate items (#27, #28).
- Two-format coexistence and switch lifecycle are not verified.
- HEVC 4:2:2 10-bit at 50p / 2560 rows restarts on record; all verified clips
  are 4:2:0 10-bit. AVC 4:2:2 10-bit at 50p does record. Root cause open.
