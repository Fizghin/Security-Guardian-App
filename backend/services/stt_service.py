"""
Local speech-to-text (STT) service.

Transcribes spoken audio clips uploaded from the dashboard or phone camera
using, in priority order:
  1. A configured OpenAI-compatible /audio/transcriptions endpoint (`stt_url`),
  2. In-process faster-whisper (warm WhisperModel kept in memory for fast,
     accurate offline transcription with zero subprocess startup delay), or
  3. The local transcribe.py worker (Windows built-in SAPI fallback).

Also supports an optional hands-free host microphone listener on Windows when
`server_mic_enabled` is turned on in settings.
"""
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

import httpx
import numpy as np

from config import BACKEND_DIR, MODELS_DIR
from services.settings_service import settings_service
from services.siren_service import siren_service
from services.tts_service import tts_service

TRANSCRIBE_SCRIPT = BACKEND_DIR / "scripts" / "transcribe.py"
ALLOWED_EXTS = {".webm", ".wav", ".ogg", ".mp3", ".mp4", ".m4a", ".flac"}
DEFAULT_WHISPER_MODEL = os.getenv("GUARDIAN_WHISPER_MODEL", "base")


class STTError(RuntimeError):
    pass


class STTService:
    def __init__(self, settings=settings_service):
        self.settings = settings
        self._lock = threading.Lock()
        self._whisper = None
        self._whisper_failed = False
        self.available: bool | None = None
        self.engine: str | None = None
        self.error: str | None = None
        self.last_latency_ms: int | None = None
        self._mic_thread: threading.Thread | None = None
        self._mic_stop = threading.Event()
        self._mic_proc: subprocess.Popen | None = None
        self._mic_callback: Callable[[str], None] | None = None
        self._last_tts_end = 0.0
        self._was_speaking = False
        self.mic_listening = False

    def _ensure_whisper(self):
        with self._lock:
            if self._whisper is not None:
                return self._whisper
            if self._whisper_failed:
                return None
            try:
                from faster_whisper import WhisperModel
                whisper_dir = MODELS_DIR / "whisper"
                whisper_dir.mkdir(parents=True, exist_ok=True)
                threads = max(2, (os.cpu_count() or 4) // 2)
                self._whisper = WhisperModel(
                    DEFAULT_WHISPER_MODEL,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=threads,
                    download_root=str(whisper_dir),
                )
                return self._whisper
            except Exception as exc:
                self._whisper_failed = True
                print(f"[stt] faster-whisper unavailable ({exc}), falling back")
                return None

    def check(self) -> None:
        stt_url = self.settings.get().ai.stt_url.strip()
        if stt_url:
            self.available, self.engine, self.error = True, f"endpoint ({stt_url})", None
            return
        if self._ensure_whisper() is not None:
            self.available, self.engine, self.error = True, f"faster-whisper ({DEFAULT_WHISPER_MODEL})", None
            print(f"[stt] Speech recognition engine: {self.engine}")
            return
        try:
            out = subprocess.run([sys.executable, str(TRANSCRIBE_SCRIPT), "--check"],
                                 capture_output=True, text=True, timeout=20)
            info = json.loads(out.stdout.strip().splitlines()[-1])
            self.available, self.engine, self.error = info["ok"], info["engine"], info["error"]
        except Exception as exc:
            self.available, self.engine, self.error = False, None, str(exc)
        if self.available:
            print(f"[stt] Speech recognition engine: {self.engine}")
        else:
            print(f"[stt] No local STT engine available: {self.error}")

    def check_async(self) -> None:
        threading.Thread(target=self.check, daemon=True, name="stt-check").start()

    def transcribe_bytes(self, data: bytes, filename: str = "audio.webm", prompt_hint: str = "") -> dict:
        if not data:
            raise STTError("Empty audio clip")
        started = time.time()
        stt_url = self.settings.get().ai.stt_url.strip()
        if stt_url:
            text, engine = self._transcribe_remote(stt_url, data, filename)
        elif (model := self._ensure_whisper()) is not None:
            text, engine = self._transcribe_whisper(model, data, filename, prompt_hint)
        else:
            text, engine = self._transcribe_local(data, filename)
        self.last_latency_ms = int((time.time() - started) * 1000)
        return {"text": text.strip(), "engine": engine, "latency_ms": self.last_latency_ms}

    def _ffmpeg_exe(self) -> str | None:
        exe = shutil.which("ffmpeg")
        if exe:
            return exe
        try:
            import imageio_ffmpeg
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            return None

    def _decode_audio(self, data: bytes, filename: str) -> np.ndarray:
        from faster_whisper.audio import decode_audio
        ext = Path(filename or "audio.webm").suffix.lower()
        if ext not in ALLOWED_EXTS:
            ext = ".webm"

        # Fast in-memory path for streamable containers; MP4/M4A often need file seeking for the moov atom.
        if ext not in (".mp4", ".m4a"):
            try:
                audio = decode_audio(io.BytesIO(data), sampling_rate=16000)
                if audio is not None and len(audio) > 0:
                    return audio
            except Exception:
                pass

        with tempfile.TemporaryDirectory(prefix="guardian-stt-dec-") as tmp:
            src = Path(tmp) / f"clip{ext}"
            src.write_bytes(data)
            ffmpeg = self._ffmpeg_exe()
            if ffmpeg:
                proc = subprocess.run(
                    [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
                     "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"],
                    capture_output=True, timeout=30,
                )
                if proc.returncode == 0 and proc.stdout:
                    return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
                err = (proc.stderr or b"").decode("utf-8", "replace").strip()
                # Fall through to PyAV file-path decode if ffmpeg failed
            else:
                err = ""
            try:
                audio = decode_audio(str(src), sampling_rate=16000)
                if audio is not None and len(audio) > 0:
                    return audio
            except Exception as exc:
                detail = f"{err}; {exc}" if err else str(exc)
                raise STTError(f"Could not decode audio: {detail}") from exc
            raise STTError(f"Could not decode audio{': ' + err if err else ''}")

    def _transcribe_whisper(self, model, data: bytes, filename: str = "audio.webm", prompt_hint: str = "") -> tuple[str, str]:
        audio = self._decode_audio(data, filename)
        prompt = (
            "Guardian home security assistant. Enroll visitor face, intruder alert, camera status, "
            "insiders, armed, disarmed. " + (prompt_hint or "")
        ).strip()
        with self._lock:
            segments, _ = model.transcribe(
                audio,
                language="en",
                beam_size=2,
                vad_filter=True,
                initial_prompt=prompt,
            )
            text = " ".join(seg.text.strip() for seg in segments if seg.text).strip()
        return text, f"faster-whisper ({DEFAULT_WHISPER_MODEL})"

    def _transcribe_remote(self, url: str, data: bytes, filename: str) -> tuple[str, str]:
        cfg = self.settings.get().ai
        headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
        ext = Path(filename or "audio.webm").suffix.lower()
        if ext not in ALLOWED_EXTS:
            ext = ".webm"
        try:
            r = httpx.post(
                url,
                headers=headers,
                files={"file": (f"clip{ext}", data, "application/octet-stream")},
                data={"model": os.getenv("GUARDIAN_WHISPER_MODEL", "whisper-1")},
                timeout=30,
            )
            r.raise_for_status()
            payload = r.json()
            return (payload.get("text") or "").strip(), "whisper-api"
        except httpx.HTTPError as exc:
            raise STTError(f"STT server error: {exc}") from exc
        except ValueError as exc:
            raise STTError(f"Invalid STT server response: {exc}") from exc

    def _transcribe_local(self, data: bytes, filename: str) -> tuple[str, str]:
        ext = Path(filename or "audio.webm").suffix.lower()
        if ext not in ALLOWED_EXTS:
            ext = ".webm"
        with tempfile.TemporaryDirectory(prefix="guardian-stt-in-") as tmp:
            audio_path = Path(tmp) / f"clip{ext}"
            audio_path.write_bytes(data)
            try:
                proc = subprocess.run(
                    [sys.executable, str(TRANSCRIBE_SCRIPT), str(audio_path)],
                    capture_output=True, text=True, timeout=45,
                )
            except subprocess.TimeoutExpired as exc:
                raise STTError("Speech recognition timed out") from exc
        lines = (proc.stdout or "").strip().splitlines()
        if not lines:
            err = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
            raise STTError(f"Speech recognition failed: {err}")
        try:
            info = json.loads(lines[-1])
        except ValueError as exc:
            raise STTError(f"Unexpected STT output: {lines[-1]}") from exc
        if not info.get("ok"):
            raise STTError(info.get("error") or "Speech recognition failed")
        return info.get("text", ""), info.get("engine") or "local"

    # ---- optional host microphone listener (Windows SAPI) --------------------
    def start_host_mic(self, on_transcript: Callable[[str], None]) -> bool:
        if platform.system() != "Windows":
            return False
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if not ps:
            return False
        with self._lock:
            self._mic_callback = on_transcript
            if self._mic_thread and self._mic_thread.is_alive():
                return True
            self._mic_stop.clear()
            self._mic_thread = threading.Thread(target=self._run_host_mic, args=(ps,), daemon=True, name="stt-mic")
            self._mic_thread.start()
            return True

    def stop_host_mic(self) -> None:
        self._mic_stop.set()
        proc = self._mic_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        self.mic_listening = False

    def _run_host_mic(self, ps: str) -> None:
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$r = New-Object System.Speech.Recognition.SpeechRecognitionEngine; "
            "$r.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar)); "
            "try { $r.SetInputToDefaultAudioDevice() } catch { Write-Output 'MIC_ERR'; exit 1 }; "
            "Write-Output 'MIC_READY'; "
            "while ($true) { "
            "  $res = $r.Recognize([System.TimeSpan]::FromSeconds(2)); "
            "  if ($null -ne $res -and $res.Text -and $res.Confidence -ge 0.35) { "
            "    Write-Output ('TEXT:' + $res.Text) "
            "  } "
            "}"
        )
        try:
            self._mic_proc = subprocess.Popen(
                [ps, "-NoProfile", "-NonInteractive", "-Command", script],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
            )
            assert self._mic_proc.stdout is not None
            for line in self._mic_proc.stdout:
                if self._mic_stop.is_set():
                    break
                line = line.strip()
                if line == "MIC_READY":
                    self.mic_listening = True
                    continue
                if line == "MIC_ERR":
                    break
                if not line.startswith("TEXT:"):
                    continue
                text = line[5:].strip()
                if not text:
                    continue
                now = time.time()
                if tts_service.speaking or siren_service.active:
                    self._was_speaking = True
                    continue
                if self._was_speaking:
                    self._was_speaking = False
                    self._last_tts_end = now
                if now - self._last_tts_end < 1.5:
                    continue
                cb = self._mic_callback
                if cb:
                    try:
                        cb(text)
                    except Exception as exc:
                        print(f"[stt] Mic transcript callback failed: {exc}")
        except Exception as exc:
            print(f"[stt] Host mic stopped: {exc}")
        finally:
            self.mic_listening = False
            if self._mic_proc and self._mic_proc.poll() is None:
                try:
                    self._mic_proc.terminate()
                except OSError:
                    pass
            self._mic_proc = None

    def status(self) -> dict:
        return {
            "available": self.available,
            "engine": self.engine,
            "error": self.error,
            "last_latency_ms": self.last_latency_ms,
            "mic_listening": self.mic_listening,
        }


stt_service = STTService()
