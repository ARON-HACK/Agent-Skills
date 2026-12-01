"""Tests for the audio-briefing speak.py script.

The engines themselves (Kokoro, macOS say, ffmpeg) are not run here: CI has none of
them. These pin the parts that decide what gets spoken and where it goes: script
parsing and pauses, the say-command escape, engine and voice choice, output-path and
voice-name checks, the conversion command, and setup's refusal without --yes.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parent.parent / "skills" / "audio-briefing"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look the module up while it loads
    spec.loader.exec_module(module)
    return module


sp = load(SKILL / "scripts" / "speak.py", "speak")


def test_paragraphs_and_pauses():
    segs = sp.parse_script("Good morning.\nThree things.\n\nFirst.\n[pause]\n\nSecond.\n")
    assert [s.text for s in segs] == ["Good morning. Three things.", "First.", "Second."]
    assert segs[0].pause_after == sp.PARAGRAPH_PAUSE_S
    assert segs[1].pause_after == sp.LONG_PAUSE_S
    assert segs[2].pause_after == sp.PARAGRAPH_PAUSE_S


def test_leading_pause_and_empty_script():
    assert [s.text for s in sp.parse_script("[pause]\nHello.")] == ["Hello."]
    with pytest.raises(sp.SpeakError):
        sp.parse_script("\n[pause]\n\n")


def test_say_text_strips_embedded_commands():
    segs = sp.parse_script("Hi [[rate 400]] there.")
    out = sp.say_text(segs)
    assert "[[rate" not in out
    assert out.endswith("[[slnc 450]]")


def test_language_detection_needs_a_real_share_of_chinese():
    assert sp.detect_lang("今天有三件事要處理") == "zh-tw"
    assert sp.detect_lang("Three things today.") == "en-us"
    assert sp.detect_lang("The upload form says 檔案 in one place, otherwise English.") == "en-us"


def test_spoken_size_counts_words_or_characters():
    assert sp.spoken_size(sp.parse_script("One two.\n[pause]\nThree."), "en-us") == 3
    assert sp.spoken_size(sp.parse_script("今天有三件事。"), "zh-tw") == 6


@pytest.mark.parametrize("engine,lang,kokoro_ok,say_ok,expected", [
    ("auto", "en-us", True, True, "kokoro"),
    ("auto", "en-us", False, True, "say"),
    ("auto", "zh-tw", True, True, "say"),
    ("say", "en-gb", True, True, "say"),
    ("kokoro", "en-gb", True, False, "kokoro"),
])
def test_choose_engine(engine, lang, kokoro_ok, say_ok, expected):
    assert sp.choose_engine(engine, lang, kokoro_ok, say_ok) == expected


@pytest.mark.parametrize("engine,lang,kokoro_ok,say_ok", [
    ("kokoro", "zh-tw", True, True),
    ("kokoro", "en-us", False, True),
    ("say", "en-us", True, False),
    ("auto", "en-us", False, False),
    ("auto", "zh-tw", True, False),
])
def test_choose_engine_refuses(engine, lang, kokoro_ok, say_ok):
    with pytest.raises(sp.SpeakError):
        sp.choose_engine(engine, lang, kokoro_ok, say_ok)


def test_default_voices():
    assert sp.default_voice("kokoro", "en-gb") == "bf_emma"
    assert sp.default_voice("say", "zh-tw") == "Meijia"


@pytest.mark.parametrize("voice", ["af_heart", "Flo (English (US))", "Meijia"])
def test_voice_names_accepted(voice):
    assert sp.check_voice(voice) == voice


@pytest.mark.parametrize("voice", ["-o /tmp/x", "a;rm", "", "x" * 80])
def test_voice_names_refused(voice):
    with pytest.raises(sp.SpeakError):
        sp.check_voice(voice)


def test_out_path_checks(tmp_path):
    assert sp.check_out(str(tmp_path / "a.mp3")) == tmp_path / "a.mp3"
    with pytest.raises(sp.SpeakError):
        sp.check_out(str(tmp_path / "a.txt"))
    with pytest.raises(sp.SpeakError):
        sp.check_out(str(tmp_path / "missing" / "a.mp3"))


def test_convert_prefers_ffmpeg(tmp_path):
    cmd, written = sp.convert_cmd(tmp_path / "r.wav", tmp_path / "b.mp3", "/bin/ffmpeg", "/bin/afconvert")
    assert cmd[0] == "/bin/ffmpeg" and "libmp3lame" in cmd and written == tmp_path / "b.mp3"


def test_convert_falls_back_to_m4a(tmp_path):
    cmd, written = sp.convert_cmd(tmp_path / "r.aiff", tmp_path / "b.mp3", None, "/bin/afconvert")
    assert cmd[0] == "/bin/afconvert" and written == tmp_path / "b.m4a"


def test_convert_needs_a_tool(tmp_path):
    with pytest.raises(sp.SpeakError):
        sp.convert_cmd(tmp_path / "r.wav", tmp_path / "b.mp3", None, None)


def test_setup_without_yes_changes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AUDIO_BRIEFING_HOME", str(tmp_path / "home"))
    assert sp.main(["setup"]) == 2
    assert "--yes" in capsys.readouterr().out
    assert not (tmp_path / "home").exists()


def test_doctor_reports_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AUDIO_BRIEFING_HOME", str(tmp_path))
    sp.main(["doctor"])
    report = json.loads(capsys.readouterr().out)
    assert report["kokoro"] is False and report["home"] == str(tmp_path)


def test_model_pins_are_sha256():
    assert set(sp.MODEL_FILES) == {"kokoro-v1.0.onnx", "voices-v1.0.bin"}
    assert all(len(d) == 64 and int(d, 16) >= 0 for d in sp.MODEL_FILES.values())


# ---------- setup: interpreter choice and downloads ----------

def test_pick_python_uses_this_interpreter_in_range():
    assert sp.pick_python("/py", which=lambda n: None, version=lambda p: (3, 12)) == ["/py", "-m", "venv"]


def test_pick_python_finds_a_supported_one_on_path():
    found = {"python3.12": "/opt/python3.12"}
    versions = {"/py": (3, 15), "/opt/python3.12": (3, 12)}
    cmd = sp.pick_python("/py", which=found.get, version=versions.get)
    assert cmd == ["/opt/python3.12", "-m", "venv"]


def test_pick_python_falls_back_to_uv_then_refuses():
    cmd = sp.pick_python("/py", which={"uv": "/bin/uv"}.get, version=lambda p: (3, 15))
    assert cmd[:2] == ["/bin/uv", "venv"] and "3.12" in cmd
    with pytest.raises(sp.SpeakError):
        sp.pick_python("/py", which=lambda n: None, version=lambda p: (3, 9))


class _Resp:
    def __init__(self, data):
        self.data, self.done = data, False

    def read(self, n=-1):
        if self.done:
            return b""
        self.done = True
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_bad_hash_keeps_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIO_BRIEFING_HOME", str(tmp_path))
    sp.model_dir().mkdir(parents=True)
    with pytest.raises(sp.SpeakError, match="sha256"):
        sp.download_model("voices-v1.0.bin", "0" * 64, opener=lambda url, timeout: _Resp(b"tampered"))
    assert list(sp.model_dir().iterdir()) == []


def test_download_good_hash_and_network_error(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.setenv("AUDIO_BRIEFING_HOME", str(tmp_path))
    sp.model_dir().mkdir(parents=True)
    data = b"model bytes"
    sp.download_model("m.bin", hashlib.sha256(data).hexdigest(), opener=lambda url, timeout: _Resp(data))
    assert (sp.model_dir() / "m.bin").read_bytes() == data

    def fail(url, timeout):
        raise OSError("network down")
    with pytest.raises(sp.SpeakError, match="network down"):
        sp.download_model("n.bin", "0" * 64, opener=fail)
    assert sorted(p.name for p in sp.model_dir().iterdir()) == ["m.bin"]


# ---------- synth wiring, with the engine and converter faked ----------

@pytest.fixture
def fake_mac(tmp_path, monkeypatch):
    """`say` and afconvert present, no ffmpeg, kokoro not set up. Records commands."""
    monkeypatch.setenv("AUDIO_BRIEFING_HOME", str(tmp_path / "home"))
    tools = {"say": "/usr/bin/say", "afconvert": "/usr/bin/afconvert"}
    monkeypatch.setattr(sp.shutil, "which", tools.get)
    calls = {"synth": [], "run": []}
    monkeypatch.setattr(sp, "synth_say", lambda segs, voice, speed, raw: calls["synth"].append(voice))
    monkeypatch.setattr(sp, "run", lambda cmd: calls["run"].append(cmd))
    return calls


def test_synth_without_ffmpeg_writes_m4a(tmp_path, fake_mac, capsys):
    script = tmp_path / "s.txt"
    script.write_text("Three things today.", encoding="utf-8")
    assert sp.main(["synth", str(script), "--out", str(tmp_path / "b.mp3")]) == 0
    report = __import__("json").loads(capsys.readouterr().out)
    assert report["out"].endswith("b.m4a") and report["engine"] == "say" and report["words"] == 3
    assert fake_mac["run"][0][0] == "/usr/bin/afconvert"


def test_synth_detects_chinese_and_uses_meijia(tmp_path, fake_mac, capsys):
    script = tmp_path / "s.txt"
    script.write_text("今天有三件事。", encoding="utf-8")
    assert sp.main(["synth", str(script), "--out", str(tmp_path / "b.mp3")]) == 0
    report = __import__("json").loads(capsys.readouterr().out)
    assert report["lang"] == "zh-tw" and fake_mac["synth"] == ["Meijia"] and report["characters"] == 6


def test_synth_refuses_bad_speed_before_any_work(tmp_path, fake_mac):
    script = tmp_path / "s.txt"
    script.write_text("Hello.", encoding="utf-8")
    assert sp.main(["synth", str(script), "--out", str(tmp_path / "b.mp3"), "--speed", "3"]) == 2
    assert fake_mac["synth"] == [] and fake_mac["run"] == []


@pytest.mark.parametrize("content", [None, b"\xff\xfe bad"])
def test_synth_unreadable_script_is_a_clean_error(tmp_path, fake_mac, content, capsys):
    script = tmp_path / "s.txt"
    if content is not None:
        script.write_bytes(content)
    assert sp.main(["synth", str(script), "--out", str(tmp_path / "b.mp3")]) == 2
    assert "can't read the script" in capsys.readouterr().err


def test_python_window_is_312_to_313():
    assert not sp.in_range((3, 11)) and sp.in_range((3, 12)) and sp.in_range((3, 13)) and not sp.in_range((3, 14))
    with pytest.raises(sp.SpeakError):
        sp.pick_python("/py", which=lambda n: None, version=lambda p: (3, 11))


# ---------- ensure_venv: the only code that deletes anything ----------

@pytest.fixture
def venv_env(tmp_path, monkeypatch):
    """A fake `python -m venv` that creates bin/python; records how often it ran."""
    monkeypatch.setenv("AUDIO_BRIEFING_HOME", str(tmp_path))
    made = []

    def fake_run(cmd):
        venv = Path(cmd[-1])
        (venv / "bin").mkdir(parents=True, exist_ok=True)
        (venv / "bin" / "python").write_text("", encoding="utf-8")
        made.append(venv)

    monkeypatch.setattr(sp, "run", fake_run)
    return made


def picker(current):
    return ["/py", "-m", "venv"]


def test_ensure_venv_creates_and_marks(venv_env):
    sp.ensure_venv(version=lambda p: (3, 12), picker=picker)
    assert len(venv_env) == 1 and (sp.home() / "venv" / sp.VENV_MARKER).exists()


def test_ensure_venv_keeps_a_healthy_one(venv_env):
    sp.ensure_venv(version=lambda p: (3, 12), picker=picker)
    (sp.home() / "venv" / "keep.txt").write_text("x", encoding="utf-8")
    sp.ensure_venv(version=lambda p: (3, 13), picker=picker)
    assert len(venv_env) == 1 and (sp.home() / "venv" / "keep.txt").exists()


def test_ensure_venv_rebuilds_its_own_wrong_version(venv_env):
    sp.ensure_venv(version=lambda p: (3, 12), picker=picker)
    (sp.home() / "venv" / "old.txt").write_text("x", encoding="utf-8")
    sp.ensure_venv(version=lambda p: (3, 11), picker=picker)
    assert len(venv_env) == 2 and not (sp.home() / "venv" / "old.txt").exists()


def test_ensure_venv_rebuilds_its_own_dangling_python(venv_env):
    sp.ensure_venv(version=lambda p: (3, 12), picker=picker)
    py = sp.venv_python()
    py.unlink()
    py.symlink_to(sp.home() / "gone" / "python3.12")
    assert not py.exists() and py.is_symlink()
    sp.ensure_venv(version=lambda p: (3, 12), picker=picker)
    assert len(venv_env) == 2 and sp.venv_python().exists()


def test_ensure_venv_leaves_a_foreign_folder_alone(venv_env):
    foreign = sp.home() / "venv"
    (foreign / "bin").mkdir(parents=True)
    (foreign / "pyvenv.cfg").write_text("", encoding="utf-8")
    (foreign / "bin" / "python").write_text("", encoding="utf-8")
    with pytest.raises(sp.SpeakError, match="wasn't made by this script"):
        sp.ensure_venv(version=lambda p: (3, 11), picker=picker)
    assert (foreign / "pyvenv.cfg").exists() and venv_env == []


def test_run_reports_a_missing_program():
    with pytest.raises(sp.SpeakError, match="couldn't start"):
        sp.run(["/nonexistent/program-xyz"])


def test_download_incomplete_read_is_clean(tmp_path, monkeypatch):
    import http.client
    monkeypatch.setenv("AUDIO_BRIEFING_HOME", str(tmp_path))
    sp.model_dir().mkdir(parents=True)

    def drop(url, timeout):
        raise http.client.IncompleteRead(b"part")
    with pytest.raises(sp.SpeakError, match="downloading"):
        sp.download_model("x.bin", "0" * 64, opener=drop)
    assert list(sp.model_dir().iterdir()) == []
