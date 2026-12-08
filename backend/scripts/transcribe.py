"""
Transcribe a short spoken audio clip to text locally.

Runs as a separate process so speech recognition engines (faster-whisper or
Windows System.Speech) never block or destabilise the server.

Engine priority:
  1. faster-whisper (if installed)
  2. Windows built-in System.Speech (SAPI5 dictation grammar, offline)

Non-WAV inputs (e.g. WebM/Opus or MP4 from a browser microphone) are converted
to 16 kHz 16-bit mono PCM WAV via imageio-ffmpeg before transcription.

    python transcribe.py --check
    python transcribe.py path/to/audio.webm
"""
import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SYSTEM = platform.system()


def _ffmpeg_exe() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _has_faster_whisper() -> bool:
    try:
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def _windows_sapi_usable() -> tuple[bool, str]:
    if SYSTEM != "Windows":
        return False, "Windows System.Speech only available on Windows"
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        return False, "PowerShell not found"
    cmd = (
        "Add-Type -AssemblyName System.Speech; "
        "$r = New-Object System.Speech.Recognition.SpeechRecognitionEngine; "
        "$r.RecognizerInfo.Name; $r.Dispose()"
    )
    try:
        proc = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", cmd],
                              capture_output=True, text=True, timeout=15)
        name = (proc.stdout or "").strip().splitlines()
        if proc.returncode == 0 and name:
            return True, f"Windows Speech ({name[-1]})"
        return False, (proc.stderr or "No Windows speech recognizer installed").strip()[-200:]
    except Exception as exc:
        return False, f"Windows Speech check failed: {exc}"


def check() -> dict:
    errors = []
    if _has_faster_whisper():
        return {"ok": True, "engine": "faster-whisper", "error": None}
    if SYSTEM == "Windows":
        ok, info = _windows_sapi_usable()
        if ok:
            return {"ok": True, "engine": info, "error": None}
        errors.append(info)
    else:
        errors.append("Install faster-whisper (or configure a Whisper endpoint) for server-side STT")
    return {"ok": False, "engine": None, "error": "; ".join(errors)}


def _to_wav(src: Path, dest: Path) -> None:
    if src.suffix.lower() == ".wav":
        # Re-encode anyway if ffmpeg is available so sample rate/channels are always 16kHz mono PCM
        ffmpeg = _ffmpeg_exe()
        if not ffmpeg:
            shutil.copy2(src, dest)
            return
    else:
        ffmpeg = _ffmpeg_exe()
        if not ffmpeg:
            raise RuntimeError("ffmpeg is required to decode browser audio (install imageio-ffmpeg)")
    proc = subprocess.run(
        [ffmpeg, "-y", "-i", str(src), "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", str(dest)],
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        err = (proc.stderr or "").strip().splitlines()[-1] if proc.stderr else f"exit code {proc.returncode}"
        raise RuntimeError(f"Audio conversion failed: {err}")


def _transcribe_faster_whisper(wav_path: Path) -> str:
    from faster_whisper import WhisperModel
    model_name = os.getenv("GUARDIAN_WHISPER_MODEL", "base")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(str(wav_path), language="en", vad_filter=True)
    return " ".join(seg.text.strip() for seg in segments if seg.text).strip()


def _transcribe_windows_sapi(wav_path: Path) -> str:
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        raise RuntimeError("PowerShell not found")
    escaped = str(wav_path).replace("'", "''")
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$r = New-Object System.Speech.Recognition.SpeechRecognitionEngine; "
        "$r.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar)); "
        f"$r.SetInputToWaveFile('{escaped}'); "
        "$res = $r.Recognize(); "
        "$r.Dispose(); "
        "if ($null -ne $res -and $res.Text) { Write-Output $res.Text }"
    )
    proc = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[-200:] or f"exit code {proc.returncode}"
        raise RuntimeError(f"Windows Speech failed: {err}")
    return (proc.stdout or "").strip()


def transcribe(audio_path: Path) -> tuple[str, str]:
    with tempfile.TemporaryDirectory(prefix="guardian-stt-") as tmp:
        wav_path = Path(tmp) / "clip.wav"
        _to_wav(audio_path, wav_path)
        if _has_faster_whisper():
            return _transcribe_faster_whisper(wav_path), "faster-whisper"
        if SYSTEM == "Windows":
            return _transcribe_windows_sapi(wav_path), "windows-sapi"
    raise RuntimeError("No local speech recognition engine available (install faster-whisper)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("audio", nargs="?")
    args = parser.parse_args()

    if args.check:
        print(json.dumps(check()))
        return 0
    if not args.audio:
        parser.error("audio file path is required")
    path = Path(args.audio)
    if not path.is_file():
        print(json.dumps({"ok": False, "text": "", "error": "Audio file not found"}))
        return 1
    try:
        text, engine = transcribe(path)
        print(json.dumps({"ok": True, "text": text, "engine": engine, "error": None}))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "text": "", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
