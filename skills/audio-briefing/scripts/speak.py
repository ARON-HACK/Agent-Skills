#!/usr/bin/env python3
"""Turn a spoken-word script into an audio file, locally (audio-briefing skill).

    python3 speak.py doctor
    python3 speak.py setup --yes
    python3 speak.py synth SCRIPT.txt --out briefing.mp3 [--lang en-us|en-gb|zh-tw]
                           [--engine auto|kokoro|say] [--voice NAME] [--speed 1.0]

Engines:
- kokoro: the open-weight Kokoro-82M model (Apache-2.0) through kokoro-onnx, run in its
  own virtualenv under AUDIO_BRIEFING_HOME (default ~/.cache/audio-briefing). `setup`
  creates it and downloads the pinned model files, checking their sha256. English only
  here: its Chinese voices are mainland Mandarin.
- say: the macOS speech synthesizer. Always available on a Mac, offline, robotic.

Script format: plain text. A blank line separates paragraphs (a short pause). A line that
is exactly `[pause]` inserts a longer one. Nothing else is interpreted.

The output is MP3 when ffmpeg is on PATH. Without ffmpeg on a Mac, it is AAC in .m4a
(afconvert), and the path printed says so. Stdlib only in this process; kokoro runs in
the virtualenv's interpreter.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

PARAGRAPH_PAUSE_S = 0.45
LONG_PAUSE_S = 1.0
PAUSE_LINE = "[pause]"

# kokoro-onnx 0.6.1 needs Python <3.14, and the pinned numpy needs >=3.12. Every package
# is pinned to a set tested together on Apple silicon macOS 14+ with Python 3.12
# (onnxruntime 1.32.0 ships no wheel for Intel Macs or older macOS).
KOKORO_PY_MIN, KOKORO_PY_MAX = (3, 12), (3, 13)
VENV_MARKER = ".audio-briefing-venv"
KOKORO_PACKAGES = [
    "kokoro-onnx==0.6.1", "soundfile==0.14.0", "onnxruntime==1.32.0", "numpy==2.5.5",
    "phonemizer==3.6.0", "espeakng-loader==0.2.4", "attrs==26.1.0", "cffi==2.1.1",
    "cloudpickle==3.1.3", "dlinfo==2.0.0", "flatbuffers==25.12.19", "joblib==1.6.0",
    "packaging==26.4", "protobuf==7.36.2", "pycparser==3.12", "typing_extensions==4.16.0",
]
MODEL_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
MODEL_FILES = {
    "kokoro-v1.0.onnx": "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5",
    "voices-v1.0.bin": "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}

LANGS = ("en-us", "en-gb", "zh-tw")
KOKORO_VOICES = {"en-us": "af_heart", "en-gb": "bf_emma"}
SAY_VOICES = {"en-us": "Samantha", "en-gb": "Daniel", "zh-tw": "Meijia"}
VOICE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_ ()\-]{0,63}$")
OUT_SUFFIXES = (".mp3", ".m4a", ".wav")


class SpeakError(Exception):
    """A problem the user must fix; printed without a traceback."""


@dataclass(frozen=True)
class Segment:
    text: str
    pause_after: float


def home() -> Path:
    return Path(os.environ.get("AUDIO_BRIEFING_HOME") or Path.home() / ".cache" / "audio-briefing")


def venv_python() -> Path:
    return home() / "venv" / "bin" / "python"


def model_dir() -> Path:
    return home() / "kokoro"


# ---------- script parsing ----------

def parse_script(text: str) -> list[Segment]:
    """Paragraphs separated by blank lines; a `[pause]` line lengthens the pause before
    the next paragraph. Lines inside a paragraph are joined with spaces."""
    segments: list[Segment] = []
    current: list[str] = []

    def flush() -> None:
        if current:
            segments.append(Segment(" ".join(current), PARAGRAPH_PAUSE_S))
            current.clear()

    for raw in text.splitlines():
        line = raw.strip()
        if line == PAUSE_LINE:
            flush()
            if segments:
                last = segments[-1]
                segments[-1] = Segment(last.text, max(last.pause_after, LONG_PAUSE_S))
        elif not line:
            flush()
        else:
            current.append(line)
    flush()
    if not segments:
        raise SpeakError("the script has no text")
    return segments


def is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def detect_lang(text: str) -> str:
    """zh-tw when CJK characters are at least a third of the letters, else en-us. A
    Chinese name or two inside an English script stays English."""
    letters = [ch for ch in text if ch.isalpha()]
    cjk = sum(1 for ch in letters if is_cjk(ch))
    return "zh-tw" if letters and cjk * 3 >= len(letters) else "en-us"


def spoken_size(segments: list[Segment], lang: str) -> int:
    """Words for English, characters for Chinese, the units the SKILL.md budget uses."""
    text = " ".join(s.text for s in segments)
    if lang == "zh-tw":
        return sum(1 for ch in text if is_cjk(ch))
    return len(text.split())


def say_text(segments: list[Segment]) -> str:
    """One text for `say`, pauses as embedded [[slnc ms]] commands. Brackets in the
    script itself are dropped so the text can't issue its own say commands."""
    parts = []
    for seg in segments:
        clean = seg.text.replace("[[", "").replace("]]", "")
        parts.append(f"{clean} [[slnc {int(seg.pause_after * 1000)}]]")
    return "\n".join(parts)


# ---------- engine choice ----------

def kokoro_ready() -> bool:
    return venv_python().exists() and all((model_dir() / f).exists() for f in MODEL_FILES)


def choose_engine(engine: str, lang: str, kokoro_ok: bool, say_ok: bool) -> str:
    if engine == "kokoro":
        if lang == "zh-tw":
            raise SpeakError("kokoro is set up for English only here; use --engine say for zh-tw")
        if not kokoro_ok:
            raise SpeakError("kokoro is not set up; run `speak.py setup --yes` (downloads about 350 MB)")
        return "kokoro"
    if engine == "say":
        if not say_ok:
            raise SpeakError("`say` is not available (it is macOS only)")
        return "say"
    if lang != "zh-tw" and kokoro_ok:
        return "kokoro"
    if say_ok:
        return "say"
    raise SpeakError("no engine available: run `speak.py setup --yes` for kokoro, or use a Mac for `say`")


def default_voice(engine: str, lang: str) -> str:
    table = KOKORO_VOICES if engine == "kokoro" else SAY_VOICES
    return table[lang]


def check_voice(voice: str) -> str:
    if not VOICE_RE.match(voice):
        raise SpeakError(f"voice name {voice!r} has unexpected characters")
    return voice


def check_out(out: str) -> Path:
    path = Path(out).expanduser().resolve()  # absolute, so it can't be read as an option
    if path.suffix.lower() not in OUT_SUFFIXES:
        raise SpeakError(f"--out must end in one of {', '.join(OUT_SUFFIXES)}")
    if not path.parent.is_dir():
        raise SpeakError(f"output folder does not exist: {path.parent}")
    return path


# ---------- conversion ----------

def convert_cmd(src: Path, out: Path, ffmpeg: str | None, afconvert: str | None) -> tuple[list[str], Path]:
    """The command that turns a WAV/AIFF into the requested file, and the path it writes.
    Without ffmpeg an .mp3 request becomes .m4a via afconvert."""
    suffix = out.suffix.lower()
    if suffix == ".wav":
        if ffmpeg:
            return [ffmpeg, "-loglevel", "error", "-y", "-i", str(src), str(out)], out
        if afconvert:
            return [afconvert, "-f", "WAVE", "-d", "LEI16", str(src), str(out)], out
    if ffmpeg:
        codec = ["-codec:a", "libmp3lame", "-b:a", "80k"] if suffix == ".mp3" else ["-codec:a", "aac", "-b:a", "96k"]
        return [ffmpeg, "-loglevel", "error", "-y", "-i", str(src), *codec, str(out)], out
    if afconvert:
        m4a = out.with_suffix(".m4a")
        return [afconvert, "-f", "m4af", "-d", "aac", str(src), str(m4a)], m4a
    raise SpeakError("need ffmpeg (or macOS afconvert) to write the audio file")


def run(cmd: list[str]) -> None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise SpeakError(f"couldn't start {Path(cmd[0]).name}: {exc}") from exc
    if proc.returncode != 0:
        raise SpeakError(f"{Path(cmd[0]).name} failed: {proc.stderr.strip()[-800:]}")


def duration_s(path: Path) -> float | None:
    probe = shutil.which("ffprobe")
    if not probe:
        return None
    proc = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration",
                           "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, check=False)
    try:
        return round(float(proc.stdout.strip()), 1)
    except ValueError:
        return None


# ---------- engines ----------

def synth_say(segments: list[Segment], voice: str, speed: float, wav_path: Path) -> None:
    rate = str(int(175 * speed))
    with tempfile.TemporaryDirectory() as tmp:
        txt = Path(tmp) / "script.txt"
        txt.write_text(say_text(segments), encoding="utf-8")
        aiff = Path(tmp) / "out.aiff"
        run(["say", "-v", voice, "-r", rate, "-f", str(txt), "-o", str(aiff)])
        shutil.move(str(aiff), wav_path)


def synth_kokoro(segments: list[Segment], voice: str, speed: float, lang: str, wav_path: Path) -> None:
    payload = json.dumps({"segments": [[s.text, s.pause_after] for s in segments], "voice": voice,
                          "speed": speed, "lang": lang, "out": str(wav_path), "models": str(model_dir())})
    proc = subprocess.run([str(venv_python()), "-I", str(Path(__file__).resolve()), "_kokoro"],
                          input=payload, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise SpeakError(f"kokoro failed: {proc.stderr.strip()[-500:]}")


def kokoro_worker() -> None:  # runs inside the virtualenv
    import numpy as np
    import soundfile as sf
    from kokoro_onnx import Kokoro

    job = json.loads(sys.stdin.read())
    models = Path(job["models"])
    k = Kokoro(str(models / "kokoro-v1.0.onnx"), str(models / "voices-v1.0.bin"))
    if job["voice"] not in k.get_voices():
        sys.exit(f"unknown kokoro voice {job['voice']!r}")
    parts, rate = [], 24000
    for text, pause in job["segments"]:
        audio, rate = k.create(text, voice=job["voice"], speed=job["speed"], lang=job["lang"])
        parts += [audio, np.zeros(int(rate * pause), dtype=audio.dtype)]
    sf.write(job["out"], np.concatenate(parts), rate, format="WAV")


# ---------- commands ----------

def cmd_doctor(_: argparse.Namespace) -> int:
    report = {
        "home": str(home()),
        "kokoro": kokoro_ready(),
        "say": bool(shutil.which("say")),
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "afconvert": bool(shutil.which("afconvert")),
    }
    print(json.dumps(report, indent=2))
    return 0 if (report["kokoro"] or report["say"]) and (report["ffmpeg"] or report["afconvert"]) else 1


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def py_version(python: str) -> tuple[int, int] | None:
    try:
        proc = subprocess.run([python, "-c", "import sys; print(*sys.version_info[:2])"],
                              capture_output=True, text=True, check=False, timeout=30)
        major, minor = proc.stdout.split()
        return int(major), int(minor)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def in_range(version: tuple[int, int] | None) -> bool:
    return version is not None and KOKORO_PY_MIN <= version <= KOKORO_PY_MAX


def pick_python(current: str, which=shutil.which, version=py_version) -> list[str]:
    """The command that creates the kokoro venv with a supported Python: this
    interpreter if in range, else python3.13 or python3.12 on PATH, else uv (which can
    fetch a Python itself)."""
    if in_range(version(current)):
        return [current, "-m", "venv"]
    for minor in range(KOKORO_PY_MAX[1], KOKORO_PY_MIN[1] - 1, -1):
        found = which(f"python3.{minor}")
        if found and in_range(version(found)):
            return [found, "-m", "venv"]
    uv = which("uv")
    if uv:
        return [uv, "venv", "--seed", "--python", "3.12"]
    raise SpeakError("kokoro needs Python 3.12 or 3.13 and none was found; install one "
                     "(for example `brew install python@3.12`) or install uv")


def ensure_venv(version=py_version, picker=pick_python) -> None:
    """Make home/venv a working virtualenv with a supported Python. A venv this script
    made (it carries VENV_MARKER) is rebuilt when its Python is missing, dangling or out
    of range; any other folder in the way is left alone and reported."""
    venv = home() / "venv"
    python = venv_python()
    if venv.exists() or venv.is_symlink():
        healthy = python.exists() and in_range(version(str(python)))
        if healthy:
            return
        if not (venv / VENV_MARKER).exists():
            raise SpeakError(f"{venv} exists but wasn't made by this script, and its Python is missing "
                             "or not 3.12/3.13; move it away and re-run setup")
        shutil.rmtree(venv)
    run([*picker(sys.executable), str(venv)])
    (venv / VENV_MARKER).write_text("made by audio-briefing speak.py setup\n", encoding="utf-8")


def download_model(name: str, digest: str, opener=urllib.request.urlopen) -> None:
    dest = model_dir() / name
    if dest.exists() and sha256(dest) == digest:
        return
    part = dest.with_suffix(dest.suffix + ".part")
    try:
        with opener(MODEL_BASE + name, timeout=60) as resp, part.open("wb") as f:
            shutil.copyfileobj(resp, f)
        if sha256(part) != digest:
            raise SpeakError(f"{name} failed its sha256 check; nothing kept")
        part.replace(dest)
    except (OSError, http.client.HTTPException) as exc:
        raise SpeakError(f"downloading {name} failed: {exc!r}") from exc
    finally:
        part.unlink(missing_ok=True)


def cmd_setup(args: argparse.Namespace) -> int:
    plan = (f"Create (or rebuild) a virtualenv at {home() / 'venv'} with Python 3.12 or 3.13, install "
            f"{len(KOKORO_PACKAGES)} pinned packages (kokoro-onnx 0.6.1 and its dependencies), "
            f"and download {len(MODEL_FILES)} model files (about 350 MB) to {model_dir()}.")
    if not args.yes:
        print(plan + "\nRe-run with --yes to do it.")
        return 2
    print(plan, file=sys.stderr)
    ensure_venv()
    try:
        run([str(venv_python()), "-m", "pip", "install", "-q", *KOKORO_PACKAGES])
    except SpeakError as exc:
        raise SpeakError(f"{exc}\nThe pins are tested on Apple silicon macOS 14+; elsewhere use "
                         "`--engine say` or adjust KOKORO_PACKAGES.") from exc
    model_dir().mkdir(parents=True, exist_ok=True)
    for name, digest in MODEL_FILES.items():
        download_model(name, digest)
    print(json.dumps({"kokoro": kokoro_ready(), "home": str(home())}))
    return 0


def cmd_synth(args: argparse.Namespace) -> int:
    try:
        text = Path(args.script).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SpeakError(f"can't read the script: {exc}") from exc
    segments = parse_script(text)
    lang = args.lang or detect_lang(text)
    engine = choose_engine(args.engine, lang, kokoro_ready(), bool(shutil.which("say")))
    voice = check_voice(args.voice or default_voice(engine, lang))
    if not 0.5 <= args.speed <= 2.0:
        raise SpeakError("--speed must be between 0.5 and 2.0")
    out = check_out(args.out)
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / ("raw.wav" if engine == "kokoro" else "raw.aiff")
        if engine == "kokoro":
            synth_kokoro(segments, voice, args.speed, lang, raw)
        else:
            synth_say(segments, voice, args.speed, raw)
        cmd, written = convert_cmd(raw, out, shutil.which("ffmpeg"), shutil.which("afconvert"))
        run(cmd)
    size_key = "characters" if lang == "zh-tw" else "words"
    print(json.dumps({"out": str(written), "engine": engine, "voice": voice, "lang": lang,
                      "paragraphs": len(segments), size_key: spoken_size(segments, lang),
                      "seconds": duration_s(written)}))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_kokoro"]:
        kokoro_worker()
        return 0
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="which engines and converters are available").set_defaults(fn=cmd_doctor)
    s = sub.add_parser("setup", help="install kokoro and its model (about 350 MB)")
    s.add_argument("--yes", action="store_true", help="actually do it")
    s.set_defaults(fn=cmd_setup)
    y = sub.add_parser("synth", help="script -> audio file")
    y.add_argument("script")
    y.add_argument("--out", required=True)
    y.add_argument("--lang", choices=LANGS)
    y.add_argument("--engine", choices=("auto", "kokoro", "say"), default="auto")
    y.add_argument("--voice")
    y.add_argument("--speed", type=float, default=1.0)
    y.set_defaults(fn=cmd_synth)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except SpeakError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
