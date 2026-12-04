# BRAW decoder for ffmpeg: plan

Status: **superseded the same day by ffmpeg-braw** (see section 0). The rest
of this file is the original plan for an SDK wrapper (`brawdec`), kept for
history. Written 2026-12-04.

## 0. What was built instead (2026-12-04)

The studio wrote its own BRAW decoder inside an FFmpeg fork:
`Editing\ffmpeg-braw`, public at
<https://github.com/The-Creators-Club/ffmpeg-braw>. It needs nothing from
Blackmagic, so the `brawdec` + pipe design below is not needed: ffmpeg-braw
decodes and encodes in one process (it carries NVENC, AAC and the mov muxer).

**How ccsync uses it** (companion, `braw_tools.py`):

- Setting `braw_proxies_ffmpeg` (off by default): Settings, SYNCING,
  "Make BRAW proxies with ffmpeg-braw (experimental)". Ticking it on a
  computer with no usable build asks first, then downloads the pinned
  release asset (`braw-win64-2026-12-05`, `ffmpeg-braw-win64.zip`, sha256 in
  `braw_tools.PINNED_ASSETS`) into `<tools dir>\ffmpeg-braw\`, checks it
  runs, and only then saves the switch. `braw_ffmpeg_path` names an own build
  instead (never replaced by a download); `braw_ffmpeg_hwaccel = "vulkan"`
  decodes on the GPU only, `"cpu"` never (default: GPU first, CPU as the retry).
- "Usable" means: the file exists, `-decoders` lists `braw`, `-encoders`
  lists `hevc_nvenc` (the build has no CPU HEVC encoder), and `ffprobe` sits
  beside it. A machine where it is not usable behaves exactly as before:
  BRAW goes to the Blackmagic Proxy Generator.
- `proxy_scan` queues `.braw` as an ordinary own-footage clip when the
  generator says ffmpeg-braw is usable (`braw_generate`), so it leaves the
  needs-Resolve count and BPG's watch list. R3D and CRM are unchanged.
- `proxy_gen` probes a `.braw` with ffmpeg-braw's own ffprobe (the stock one
  sees only the container), encodes it with `own_proxy_cmd` at ffmpeg-braw
  (NVENC, preset p3) and verifies the proxy with the normal ffmpeg. Half-size
  decoding (`-lowres 1`) whenever half the clip's height is still at least
  the proxy's. First attempt on the GPU where the build has that path
  (`braw_tools.gpu_capable`: Vulkan + libplacebo): Vulkan decode, libplacebo
  Lanczos to 1080p and BT.709 10-bit 4:2:0, then download (`proxy_args`).
  Retry on the CPU: the same half-size decode, swscale with an explicit
  BT.709 limited-range matrix (`rgb_source=True`; swscale's default would be
  BT.601). The stream is tagged bt709 either way.
- A new build: `braw_tools` records the release it installed
  (`release.txt`, `installed_release()`); nothing offers an update yet.
- The picture is the clip's own look (its gamma and gamut, `.sidecar`
  honoured), which is what Resolve shows for the original.

**Speed (2026-12-05, creator-1: RTX 3080, Intel Core Ultra 7 270K, 24
threads).** One clip, `A007_08090854_C137.braw`: PYXIS 6K, 33 s, 990 frames,
3.0 GB, to a 1080p HEVC 10-bit proxy at 7 Mbit/s. Times include ffmpeg's
start (about 0.6 s; the first run after a while about 2 s more).

| Path | Time | |
|---|---|---|
| CPU decode, full size (the first version) | 28-39 s | |
| CPU decode, half size (`-lowres 1`), the fallback | 14 s | |
| GPU: Vulkan decode full size, libplacebo, NVENC p5 | 5.6 s | |
| **GPU: Vulkan decode half size, libplacebo, NVENC p3 (what ccsync runs)** | **3.35 s** | ~295 fps, ~10x real time |
| the same from the NAS (P:), also for clips not read before | 3.3-3.4 s | the NAS delivered 520-850 MB/s; not the limit |
| two clips at once | 3.0 s a clip | the GPU is the limit; three at once gain nothing more |
| Blackmagic Proxy Generator, same clip, local | 3.35 s of encoding + ~3 s start | its log: "Progressive transcode" to the last write; its proxy is 1920x1080 for this 3:2 clip |

The half-size decode reads only bitstream partitions 0 and 1 and develops a
quarter of the pixels (`Editingfmpeg-braw`, `-lowres 1`). Its picture
against a full decode shrunk 2:1: 55.6 dB PSNR; the proxy against one made
from the full decode with a Lanczos downscale: SSIM 29.4 dB against 29.9 dB,
no visible difference. NVENC p1-p5 give the same quality on this footage
(44.0 dB luma at 7 Mbit/s); p3 is the fastest.

**The Blackmagic Proxy Generator on creator-1 often dies on start** (Resolve
Studio 21.0.1, `-pg`): its log stops after the licence check (`LeManager`)
with no crash dump. Seen 2026-12-04 15:20, 17:13, 18:12, 19:45, 21:10 and
twice of three tries on 2026-12-05 (once from Python, once from PowerShell).
The companion's BPG launches there have probably been failing too; not
investigated further.

Not yet done: test 4 below (`LinkProxyMedia` on a live project) and a
companion release carrying this. The half-size path is untested on bitstream
v1/v2 clips (none on creator-1); the 12K decodes at full size.

To update the build: publish a new release asset on the public repo, then
bump `RELEASE_TAG` and the sha256 in `braw_tools.py` (checked against a real
download, as for `sidecar_tools`).

## 1. Why

ffmpeg cannot decode Blackmagic RAW, and several of our tools run into that:

- `proxy_gen` tells the editor "Run the Blackmagic Proxy Generator on them"
  for every BRAW clip, because it cannot make those proxies itself
  (`companion/src/ccsync_companion/proxy_gen.py`, around line 1531).
- B-roll ingest records `edit_proxy: null` with "needs Resolve" for BRAW
  (`BROLL_PROXY_TIERS_PLAN.md` phase 2, item 4), so BRAW inserts get the preview only.
- Camera proxies (`Proxy/<clip>.mp4`) are often 1 to 24 frames short of the
  BRAW. `LinkProxyMedia` refuses them, and each one has to be padded by hand
  with `tpad`.
- Any frame grab, contact sheet or look test of a BRAW clip has to go through
  Resolve.

The goal is a decoder that turns a `.braw` into frames ffmpeg can encode. It
must give the exact frame count and timecode that Resolve reports, so its
proxies link on the first try.

## 2. What we already know (checked 2026-12-04)

**ffmpeg can read the container but cannot decode the picture.** `ffprobe` on
`A007_08090854_C137.braw` (Base Drone B-roll):

| stream | what ffmpeg sees |
|---|---|
| 0 video | `codec_name=unknown`, tag `brlt`, 6064x4048, 30/1, 990 frames, timecode 08:54:35:10 |
| 1 data | `tmcd` |
| 2 audio | `pcm_s24le`, 48 kHz, 2 ch. **Decodes fine today** |
| 3, 4 data | `mebx` (per-frame metadata) |

So the mov demuxer already handles sound, timecode and frame count. The only
missing piece is the picture. The container also reports the coded size
(6064x4048), not the picture size (6048x4032 according to Blackmagic's
decoder). Take the output size from the decoder, never from ffprobe.

**Blackmagic's decoder is already on every editing machine.** Resolve ships
`BlackmagicRawAPI.dll` (plus `DecoderCUDA.dll` and `DecoderOpenCL.dll`) in
its install folder. The DLL carries a COM type library.
`tools/spikes/grading_frames/braw_probe.py` already drives it from Python
(comtypes, CPU pipeline, quarter resolution) and decodes frames with
repeatable hashes (`GRADING_FRAMES.md` section 2.2). Codec variants seen
on the NAS: `brlt` 139, `brst` 16, `brxq` 2 (a sweep of 157 clips).

**The decoder works on whole clips, not on packets.** Interfaces in
Resolve's DLL that matter here:

- `IBlackmagicRaw.OpenClip(path)` → `IBlackmagicRawClip` (frame count,
  rate, timecode, `CreateJobReadFrame`), with async `ReadComplete`,
  `ProcessComplete` callbacks.
- `IBlackmagicRawFrame.SetResolutionScale` (Full/Half/Quarter/Eighth). BRAW
  decodes at reduced size natively, so a 1080p proxy from 6K costs a
  fraction of a full decode.
- `SetResourceFormat`: RGBA/BGRA U8, RGB(A) U16, F16, F32, planar variants.
- `IBlackmagicRawClipProcessingAttributes`: gamma, gamut, ISO and so on, and
  the `.sidecar` is honoured.
- `IBlackmagicRawManualDecoderFlow2.CreateJobDecode(frameState, bitStream, …)`
  does take a raw bitstream buffer. But the `frameState` comes from
  `PopulateFrameStateBuffer(frame, …)`, which needs an `IBlackmagicRawFrame`
  read from an open clip. **The decoder cannot decode a packet without the
  clip it came from.**

That last point decides the design (section 3).

## 3. Options

| | Shape | Verdict |
|---|---|---|
| A | A libavcodec decoder (`libbraw`, in the style of the libdav1d wrapper) fed mov packets | **Rejected.** A decoder only receives packets, but the SDK needs the open clip for each frame's state. The only workaround is passing the file path into the codec through a side channel, which is fragile and fights ffmpeg's design. |
| B | A libavformat demuxer `libbraw` that opens the clip with the SDK and emits `rawvideo` + `pcm` + timecode. This is the pattern ffmpeg's own `avisynth` and `vapoursynth` demuxers use | Works and gives a real `ffmpeg -i clip.braw`. Costs: we maintain our own ffmpeg build and rebase it each release, and the build is `nonfree`, so it must not be redistributed. **Phase 3, only if needed.** |
| C | A small standalone `brawdec` that writes decoded frames to stdout, piped into the stock ffmpeg. ffmpeg takes sound and timecode from the `.braw` as a second input | Works with the ffmpeg 8.1 build we already run. No fork, no rebuild of ffmpeg, swappable. **Recommended, phases 1 and 2.** |

## 4. Phase 1: `brawdec`

### 4.1 What it is

A small C++ command-line tool (MSVC, x64) against the Blackmagic RAW API.
It needs headers from one of two places:

1. The **Blackmagic RAW SDK** download (free, behind Blackmagic's
   registration form). It has `BlackmagicRawAPI.h` and the dispatch source.
   This is preferred, because it is the documented route and also covers
   Linux and macOS.
2. MSVC's `#import "BlackmagicRawAPI.dll"`, which generates the headers from
   the type library in the DLL Resolve already installs. It needs no download,
   so it is the fallback if the SDK route stalls.

The DLL is loaded at runtime from a path that comes from config or the
environment (`BRAW_API_DLL`). If that is unset, the tool looks in the Resolve
install folder from the registry. No absolute paths in code.

```
brawdec <clip.braw> [--scale full|half|quarter|eighth|auto:<max-height>]
                    [--format rgb48|rgba8|gbrpf32]
                    [--gamma <name>] [--gamut <name>]     (default: clip's own, incl. sidecar)
                    [--pipeline cuda|opencl|cpu|auto]
                    [--frames <first>-<last>]
                    [--probe]                              (JSON: size at scale, rate, frames, TC, camera, SDK version)
```

`--probe` prints what the wrapper needs to build the ffmpeg command. Without
it, the tool writes frames in order to stdout as raw pixels.

### 4.2 How it decodes

- It submits `CreateJobReadFrame` for N frames ahead (N from config,
  default about 2x the pipeline depth), decodes and processes them in the
  callbacks, and puts the results in a small ring buffer **reordered by
  frame index**. The main thread writes frame k only after frames 0 to k-1.
- `auto:<h>` uses `IBlackmagicRawClipResolutions.GetClosestScaleForResolution`
  to pick the smallest scale whose height is at least `<h>`. For a 1080p
  proxy that means Quarter for 6K and Half for 4K. Never upscale.
- Pipeline: CUDA on creator-1 and razer, CPU as the fallback. The chosen
  pipeline and the SDK version (`IBlackmagicRawConfiguration.GetVersion`) go
  to stderr on every run, so a behaviour change after a Resolve update can be
  traced.
- **Failure is loud.** If a read or process fails, the tool exits non-zero
  with the frame index. It never pads, skips or repeats a frame.

### 4.3 The ffmpeg side (wrapper)

A Python function in the shared `ffmpeg_tools` module builds the pipeline:

```
brawdec clip.braw --scale auto:1080 --format rgb48 \
 | ffmpeg -nostdin -f rawvideo -pix_fmt rgb48le -s <WxH from --probe> -r <rate> -i pipe:0 \
          -i clip.braw -map 0:v -map 1:a? \
          -timecode <TC> <existing own-footage proxy recipe>
```

- **Rate.** Use the exact rational from the mov stream (`r_frame_rate` /
  stts), not the SDK's float. Clips at 28.999 and 29.000 fps exist
  (PYXIS 6K, see the camera-proxy notes). The proxy's frame count and rate
  must match what Resolve's `Frames` says, or `LinkProxyMedia` refuses it.
- **Sound** comes straight from the `.braw` through ffmpeg's mov demuxer,
  which already decodes it. `brawdec` does no audio.
- **Frame count truth.** Before encoding, check that
  `GetFrameCount == mov nb_frames == tmcd duration`. If they disagree, stop
  and say so. After encoding, run the existing verify step (frame count +
  timecode).
- The pipe's bandwidth is fine at proxy sizes (1512x1008 rgb48 is about
  9 MB a frame). A full-resolution 6K pipe is not a proxy use case. If one
  turns up, use `--format rgba8` or measure first.

### 4.4 Refusals (one sentence each, naming the cause)

- **A hollow copy** (`GRADING_FRAMES.md`; "a hollow copy is never the
  footage"): detect the marker `free` atom, then refuse. It must never become
  a proxy.
- Multicard clips (`GetMulticardFileCount > 1`) when a card is missing,
  immersive (`IBlackmagicRawClipImmersiveVideo`) and multi-video clips:
  refused in v1.
- `_S00n.braw` single-frame stills: decode the one frame as a still if
  asked, never as a video proxy.

## 5. Phase 2: wire it into ccsync

1. **`proxy_gen`:** when `brawdec --probe` works on this machine, BRAW
   clips leave the "needs Resolve" count and go into the normal queue. The
   toast stops saying "Run the Blackmagic Proxy Generator" there. Machines
   without the DLL behave exactly as today.
2. **B-roll ingest:** BRAW gets a real `edit_proxy` through the same
   `own_proxy_cmd` recipe. Only the input half of the argv differs.
3. **Camera proxies that are too short:** instead of `tpad`-padding the
   camera proxy, generate a proxy from the BRAW. Its count is exact by
   construction. Keep the pad recipe for machines that cannot see the
   original.
4. **`bpg.py`** (Blackmagic Proxy Generator hand-off): keep it as the
   fallback for a while, then retire it once `brawdec` proxies have linked
   cleanly across a full episode.
5. Packaging: `brawdec.exe` ships with the companion. The Blackmagic DLL
   does **not**; it is found in the local Resolve install (see section 7).

## 6. Phase 3 (optional): `ffmpeg -i clip.braw`

Do this only if something needs a plain `ffmpeg -i` (a third-party tool,
or `ffplay`), or if the pipe turns out to be a bottleneck.

- A demuxer `libavformat/libbraw.c` modelled on `avisynth.c`: `LoadLibrary`
  at open time, so ffmpeg does not link against the SDK. It emits `rawvideo`
  (`rgb48le` / `gbrpf32le`) and the clip's PCM, sets the timecode, and seeks
  by frame index. AVOptions: `-braw_scale`, `-braw_format`, `-braw_gamma`,
  `-braw_pipeline`.
- `configure`: `--enable-libbraw`, flagged **nonfree**. An in-house build,
  never redistributed.
- Pin it to ffmpeg 8.1, the version our effects pipeline is verified on
  (FF5 finals lessons). Build with the same MSYS2/gcc toolchain as the
  gyan.dev build, and keep the patch as one rebased commit.

## 7. Licence

- **Blackmagic RAW SDK licence:** read the SDK's licence text before
  shipping anything that bundles the DLL. Until then, we bundle nothing and
  `brawdec` uses the copy Resolve installed on that machine, as the spike
  does. `GRADING_FRAMES.md` already flagged "a licence to ship it" as open.
- **ffmpeg:** phases 1 and 2 do not touch ffmpeg's licence (separate
  processes). Phase 3 makes a nonfree build.

## 8. Tests and acceptance

| # | Test | Pass |
|---|---|---|
| 1 | Frame 495 of `A007_08090854_C137.braw` at Quarter, RGBA U8, CPU | The same SHA-1 as `braw_probe.py` produces |
| 2 | Frame count on 麥村長 C067 | 82846, which equals Resolve's `Frames` and the tmcd duration |
| 3 | One clip each of `brlt`, `brst`, `brxq`, plus a 28.999 fps PYXIS clip | Proxy frame count and timecode match the original |
| 4 | **The real test:** `LinkProxyMedia` on a `brawdec` proxy in a live project | Accepted on the first call, for every clip in one interview |
| 5 | A hollow copy as input | Refused with the sentence; no output file |
| 6 | Kill ffmpeg mid-pipe | `brawdec` exits on a broken pipe; no orphaned process, no partial proxy left under the final name (`.partial`, then rename) |
| 7 | Speed, 1080p proxy from 6K, CUDA on creator-1 and CPU on razer | Measured and written here. There is no target until the first measurement |

## 9. Open questions for the owner

1. **Where does the code live?** Suggested: a new nested repo
   `Editing\braw-decode` (C++ tool + tests). The ccsync wrapper stays in
   ccsync. Alternatives: inside `ccsync/tools/`, or inside `footage-sorter`.
2. **The proxy look.** Should proxies use the clip's own gamma and gamut,
   as recorded plus the sidecar (what Resolve shows with "Camera" raw
   settings), or Rec.709 for viewing? Check what Blackmagic Proxy Generator
   and the camera's own proxies use, and match that.
3. **The NAS.** The SDK has a Linux library, so NAS-side ingest could make
   BRAW proxies too, on CPU only, at a speed to be measured. That needs the
   SDK in the container image, which depends on the licence answer.

## 10. Steps

| Step | What | Done when |
|---|---|---|
| 1 | Get the SDK, or generate headers via `#import`; build `brawdec --probe` | Prints a correct JSON for test 2's clip |
| 2 | Frame output, reorder buffer, scales, formats, CPU + CUDA | Tests 1, 5, 6 pass |
| 3 | `ffmpeg_tools` wrapper + verify | Tests 2, 3 pass; speed measured (test 7) |
| 4 | One live interview's proxies made by `brawdec` | Test 4 passes |
| 5 | ccsync wiring (section 5), companion release | `proxy_gen` makes BRAW proxies by itself on creator-1 |
| 6 | (Optional) phase 3 demuxer | `ffmpeg -i clip.braw` encodes a proxy that passes test 4 |
