"""OBS replay -> 1080x1920 vertical clip in one ffmpeg pass."""

import ctypes
import functools
import logging
import os
import subprocess
import sys
import tempfile
import time
import winreg
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from PIL import Image

from ezclipping.hud import Box, box_for_res

log = logging.getLogger("ezclipping")

WINGET_INSTALL = ["install", "--id", "Gyan.FFmpeg.Essentials", "-e", "--source", "winget",
                  "--accept-package-agreements", "--accept-source-agreements"]
# Replays are only ever real video files. Anything else (playlists, concat lists) could make ffmpeg open other
# files or network shares, so only these demuxers and the plain file protocol are allowed for the input.
INPUT_ALLOW = ["-protocol_whitelist", "file", "-format_whitelist", "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,flv,mpegts"]
RECHECK_AFTER = 30  # s before looking for a missing ffmpeg again
ENCODERS = ("h264_nvenc", "h264_amf", "h264_qsv", "libx264")
ENCODER_ARGS = {"h264_nvenc": ["-preset", "p5"], "libx264": ["-preset", "veryfast"]}
NO_WINDOW = subprocess.CREATE_NO_WINDOW
PROCESS_TERMINATE, PROCESS_SET_QUOTA, PROCESS_SUSPEND_RESUME = 0x0001, 0x0100, 0x0800
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 0x2000, 9

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # own instances: don't touch ctypes.windll's
_ntdll = ctypes.WinDLL("ntdll")
_kernel32.OpenProcess.restype = ctypes.c_void_p
_kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
_kernel32.CreateJobObjectW.restype = ctypes.c_void_p
_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
_kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
_kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_ntdll.NtSuspendProcess.argtypes = _ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]


class _BasicLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32)]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


@functools.cache
def _kill_on_exit_job() -> int:
    """A Windows job object that kills every ffmpeg in it when ezClipping exits, even on a hard kill."""
    job = _kernel32.CreateJobObjectW(None, None)
    info = _ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    _kernel32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info),
                                      ctypes.sizeof(info))
    return job


def _open(pid: int, access: int) -> int:
    handle = _kernel32.OpenProcess(access, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


# Your SE.Live "Vertical" scene, copied from OBS: HUD pieces as (x, y, w, h in the 2560x1440 canvas),
# (w, h out), (x, y out). The first four are drawn under the cam, the last two over its bottom edge.
# ponytail: a copy, not read from SE.Live, so moving things in OBS needs these numbers updated.
SELIVE_HUD = [
    ((2005, 1290, 500, 130), (440, 114), (624, 1391)),  # weapons
    ((60, 1290, 530, 100), (716, 135), (182, 1520)),  # own health bar
    ((60, 1096, 360, 68), (450, 85), (315, 1649)),  # teammate 1
    ((60, 1172, 360, 68), (450, 85), (315, 1730)),  # teammate 2
    ((1925, 100, 450, 50), (562, 62), (147, 557)),  # kills / assists / damage
    ((2400, 0, 145, 155), (182, 194), (764, 432)),  # rank badge
]
HUD_MASK = Path(os.environ.get("APPDATA", "")) / "obs-studio" / "vertical-masks" / "hud_mask.png"  # traced in OBS

# Outline of the health-bar card inside its box (fractions), clockwise. Angled ends, flat top/bottom.
CARD = [(0.043, 0.073), (0.914, 0.073), (0.996, 0.81), (0.969, 0.948), (0.094, 0.948), (0.008, 0.25)]


def card_mask_expr() -> str:
    """geq expression: 255 inside the convex CARD outline, 0 outside."""
    edges = zip(CARD, CARD[1:] + CARD[:1])
    tests = [f"gte({x2 - x1:.4f}*(Y/H-{y1})-({y2 - y1:.4f})*(X/W-{x1}),0)" for (x1, y1), (x2, y2) in edges]
    return "255*" + "*".join(tests)


def _crop(x: float, y: float, w: float, h: float) -> str:
    """crop for a box given in pixels of the 2560x1440 OBS canvas, as fractions so any replay size works."""
    return f"crop=iw*{w / 2560:.6f}:ih*{h / 1440:.6f}:iw*{x / 2560:.6f}:ih*{y / 1440:.6f}"


def cam_graph(cam: Box, masked: bool) -> str:
    """The SE.Live 'Vertical' scene: blurred cover background, cam on top (no snow), gameplay below it, traced
    HUD pieces. masked: input 1 is the HUD mask, else the pieces are plain rectangles."""
    cx, cy, cw, ch = cam
    pieces = "".join(f"[h{i}]{_crop(*src)},scale={w}:{h}[p{i}];" for i, (src, (w, h), _) in enumerate(SELIVE_HUD))
    split = "split=6" + "".join(f"[h{i}]" for i in range(6)) + ";"
    hud = ("[d]split[dref][dimg];[1:v]format=rgba,alphaextract,loop=loop=-1:size=1[m0];[m0][dref]scale=rw:rh[m];"
           f"[dimg][m]alphamerge,{split}") if masked else f"[d]{split}"
    stack, last = "", "v0"
    for name, (x, y) in [*[(f"p{i}", SELIVE_HUD[i][2]) for i in range(4)], ("cam", (0, 0)),
                         *[(f"p{i}", SELIVE_HUD[i][2]) for i in (4, 5)]]:
        stack += f"[{last}][{name}]overlay={x}:{y}:shortest=1[{name}o];"
        last = f"{name}o"
    return (
        "[0:v]fps=60,format=yuv420p,split=4[a][b][c][d];"  # GPU decode gives nv12: odd crops break its chroma
        "[a]scale=64:36:flags=area,scale=160:90:flags=bicubic,scale=-2:1920,crop=1080:1920[bg];"
        # SE.Live shows 460-2100, but the replay has the cam and chat from x 1920: the widest centered crop
        # left of them, at the same 1080x948
        f"[b]{_crop(640, 158, 1280, 1124)},scale=1080:948[game];"
        # SE.Live crops 20 and 29 of the cam's 1080 rows; 4 px in at the sides, as crop rounds x down to even.
        # Snow: swap pixels much brighter than their area's median for the median. median leaves its last
        # columns black unless the width is a multiple of 16, hence 640.
        f"[c]crop=iw*{cw}-8:ih*{ch * 1031 / 1080:.6f}:iw*{cx}+4:ih*{cy + ch * 20 / 1080:.6f},scale=640:-2,format=gbrp,"
        "split[co][cq];[cq]median=radius=2[cm];[co][cm]blend=all_expr='if(gt(A,B+12),B,A)',"
        "format=yuv420p,scale=1080:580:force_original_aspect_ratio=increase,crop=1080:580[cam];"
        + hud + pieces +
        "[bg][game]overlay=0:580[v0];" + stack + f"[{last}]format=yuv420p[out]"
    )


def filter_graph(box: Box, cam: Box | None = None, masked: bool = False) -> str:
    """Blurred cover background + center half of the frame + enlarged, card-shaped health bar.
    With a cam box (the webcam's spot in the frame): your SE.Live vertical layout instead, see cam_graph."""
    if cam:
        return cam_graph(cam, masked)
    x, y, w, h = box
    layout = (
        "[a]crop=ih*9/16:ih,scale=270:480,boxblur=4:2,scale=1080:1920[bg];"
        "[b]crop=iw/2:ih,scale=1080:-2[mid];"
        "[bg][mid]overlay=0:(H-h)/2[v];"
    )
    return (
        "[0:v]fps=60,format=yuv420p,split=3[a][b][c];"  # GPU decode gives nv12: odd crops break its chroma
        + layout +
        f"[c]crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale=756:-2,split[hb][hbref];"
        # mask is drawn once (1 frame, 2x size for smooth edges), then looped and fitted to the bar
        f"nullsrc=s=1512x284,format=gray,geq=lum='{card_mask_expr()}',trim=end_frame=1,"
        "loop=loop=-1:size=1[m0];"
        "[m0][hbref]scale=rw:rh[m];"
        "[hb][m]alphamerge[card];"
        "[v][card]overlay=(W-w)/2:H*0.72-h/2:shortest=1,format=yuv420p[out]"
    )


def ffmpeg_candidates() -> list[Path]:
    """Where an installed ffmpeg.exe may be: PATH, the user PATH as saved in the registry (fresh right after a
    winget install, unlike our own copy), and winget's folders. Never the current folder or a relative path."""
    dirs = os.environ.get("PATH", "").split(os.pathsep)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            dirs += os.path.expandvars(winreg.QueryValueEx(key, "Path")[0]).split(os.pathsep)
    except OSError:
        pass
    found = [Path(d) / "ffmpeg.exe" for d in dirs if len(Path(d).drive) == 2 and Path(d).is_absolute()]
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet"
    found.append(winget / "Links" / "ffmpeg.exe")
    found += sorted(winget.glob("Packages/Gyan.FFmpeg*/*/bin/ffmpeg.exe"), reverse=True)  # newest version first
    return found


def usable(exe: Path) -> bool:
    """It runs and can do what the layout needs: scale to a second input's size (ffmpeg 7.1+)."""
    test = [str(exe), "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:d=0.1", "-f", "lavfi",
            "-i", "color=s=16x16:d=0.1", "-filter_complex", "[0][1]scale=rw:rh", "-frames:v", "1", "-f", "null", "-"]
    try:
        return subprocess.run(test, check=False, capture_output=True, creationflags=NO_WINDOW,
                              timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def find_ffmpeg(candidates: list[Path] | None = None) -> str | None:
    tried = set()
    for exe in ffmpeg_candidates() if candidates is None else candidates:
        if not exe.is_absolute() or str(exe).lower() in tried or not exe.is_file():  # relative = current folder
            continue
        tried.add(str(exe).lower())
        if usable(exe):
            return str(exe)
    return None


_found: dict = {"path": None, "at": -RECHECK_AFTER}


def ffmpeg(recheck: bool = False) -> str:
    """Path of a usable ffmpeg. FileNotFoundError if none is installed (looked for again every 30 s)."""
    if _found["path"] is not None and not os.path.isfile(_found["path"]):
        _found["path"], recheck = None, True  # uninstalled, or moved by a winget upgrade: look again now
    if _found["path"] is None and (recheck or time.monotonic() - _found["at"] >= RECHECK_AFTER):
        _found["path"], _found["at"] = find_ffmpeg(), time.monotonic()
    if _found["path"] is None:
        raise FileNotFoundError("ffmpeg 7.1 or newer isn't installed")
    return _found["path"]


def has_ffmpeg(recheck: bool = False) -> bool:
    try:
        ffmpeg(recheck)
    except FileNotFoundError:
        return False
    return True


@functools.cache
def detect_encoder(candidates: tuple[str, ...] = ENCODERS) -> str:
    """First H.264 encoder that actually works on this PC (GPU ones first)."""
    for enc in candidates:
        test = [ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=s=256x256:d=0.1", "-frames:v", "1",
                "-c:v", enc, "-f", "null", "-"]
        if subprocess.run(test, check=False, capture_output=True, creationflags=NO_WINDOW).returncode == 0:
            return enc
    raise RuntimeError("No working H.264 encoder found")


def output_path(src: Path) -> Path:
    return src.parent / "vertical" / f"{src.stem}_vertical.mp4"


def free_path(path: Path) -> Path:
    """path, or 'name (2).mp4', 'name (3).mp4'... if taken: never overwrite a finished clip."""
    n = 2
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return candidate


@dataclass
class Job:
    src: Path
    proc: subprocess.Popen
    part: Path  # ffmpeg writes here, renamed to dst only when it succeeds
    dst: Path
    errors: IO[bytes]  # ffmpeg's stderr (a file, so a chatty ffmpeg can't block on a full pipe)


def mask_input(cam: Box | None) -> list[str]:
    """ffmpeg input 1: the HUD mask traced in OBS, when the cam layout is on and the file is there."""
    if not cam:
        return []
    try:
        if not HUD_MASK.is_absolute():  # no APPDATA: never read whatever sits in the current folder
            raise OSError("not an absolute path")
        with Image.open(HUD_MASK) as img:
            if img.format != "PNG":
                raise OSError(f"{img.format} file, not a PNG")
            img.verify()  # missing, empty or half-written: plain rectangles beat failing every clip
    except (OSError, SyntaxError, Image.DecompressionBombError) as e:
        log.warning("No usable HUD mask at %s (%s): the HUD pieces are plain rectangles", HUD_MASK, e)
        return []
    # png_pipe reads exactly this one file: image2 would take a %d in the path as a numbered sequence
    return ["-protocol_whitelist", "file", "-f", "png_pipe", "-i", str(HUD_MASK)]


def start(src: str | Path, box: Box, cam: Box | None = None) -> Job:
    """Start rendering src to <src folder>/vertical/<name>_vertical.mp4 at idle priority. Never touches src."""
    src = Path(src)
    dst = free_path(output_path(src))
    dst.parent.mkdir(exist_ok=True)
    part = dst.with_suffix(".part.mp4")
    enc = detect_encoder()
    mask = mask_input(cam)
    cmd = [
        ffmpeg(), "-v", "error", "-nostdin", "-y", "-hwaccel", "d3d11va", *INPUT_ALLOW, "-i", str(src), *mask,
        "-filter_complex", filter_graph(box, cam, bool(mask)), "-map", "[out]", "-map", "0:a:0?",
        "-c:v", enc, *ENCODER_ARGS.get(enc, []), "-b:v", "20M", "-maxrate", "30M", "-bufsize", "40M",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-f", "mp4", str(part),
    ]
    errors = tempfile.TemporaryFile()  # noqa: SIM115 - lives as long as the job, closed in finish()/cancel()
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
                            creationflags=NO_WINDOW | subprocess.IDLE_PRIORITY_CLASS)
    try:
        handle = _open(proc.pid, PROCESS_SET_QUOTA | PROCESS_TERMINATE)
        _kernel32.AssignProcessToJobObject(_kill_on_exit_job(), handle)
        _kernel32.CloseHandle(handle)
    except OSError:
        pass  # ffmpeg already exited (bad input): finish() reports it
    return Job(src, proc, part, dst, errors)


def finish(job: Job) -> Path:
    """Wait for the render, then move the .part file to its final name. RuntimeError if ffmpeg failed."""
    code = job.proc.wait()
    job.errors.seek(0)
    stderr = job.errors.read().decode(errors="replace").strip()
    job.errors.close()
    if code:
        job.part.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg exited {code}: {stderr[-800:]}")
    job.part.replace(job.dst)
    return job.dst


def cancel(job: Job) -> None:
    """Stop a running (or paused) render and delete its half-written file."""
    job.proc.kill()
    try:
        job.proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # stuck in a GPU driver call: it dies when that returns, don't wait for it
        pass
    job.errors.close()
    job.part.unlink(missing_ok=True)


def _nt(call: str, job: Job) -> None:
    handle = _open(job.proc.pid, PROCESS_SUSPEND_RESUME)
    try:
        getattr(_ntdll, call)(handle)
    finally:
        _kernel32.CloseHandle(handle)


def suspend(job: Job) -> None:
    """Freeze ffmpeg in place: 0% CPU/GPU until resume(), nothing lost."""
    _nt("NtSuspendProcess", job)


def resume(job: Job) -> None:
    _nt("NtResumeProcess", job)


def render(src: str | Path, box: Box, cam: Box | None = None) -> Path:
    return finish(start(src, box, cam))


def preview(frame: Image.Image, box: Box, cam: Box | None = None) -> Image.Image:
    """One 1080x1920 frame of the vertical layout made from a screenshot, with the same filter graph."""
    with tempfile.TemporaryDirectory() as tmp:
        src, out = Path(tmp) / "frame.png", Path(tmp) / "preview.png"
        frame.convert("RGB").save(src)
        mask = mask_input(cam)
        subprocess.run([ffmpeg(), "-v", "error", "-i", str(src), *mask,
                        "-filter_complex", filter_graph(box, cam, bool(mask)), "-map", "[out]", "-frames:v", "1",
                        str(out)],
                       check=True, capture_output=True, creationflags=NO_WINDOW)
        with Image.open(out) as img:
            return img.copy()


if __name__ == "__main__":
    # python -m ezclipping.render <replay> [in-game WxH, default 2200x1440]
    res = sys.argv[2] if len(sys.argv) > 2 else "2200x1440"
    gw, gh = map(int, res.lower().split("x"))
    t0 = time.perf_counter()
    print(render(sys.argv[1], box_for_res(gw, gh)), f"{time.perf_counter() - t0:.1f}s")
