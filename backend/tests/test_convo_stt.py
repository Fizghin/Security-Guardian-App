import io
import json
import wave

import numpy as np
import pytest
from fastapi.testclient import TestClient

import api as api_module
from main import app
from models.domain import Detection
from services.convo_service import ConvoService, extract_visitor_name
from services.face_service import FaceError
from services.settings_service import SettingsService
from services.stt_service import STTService


class FakeFaces:
    def __init__(self, should_fail=False):
        self.enrolled = []
        self.should_fail = should_fail
        self.cleared = []

    def list_insiders(self):
        return [{"name": n, "added": 1000.0, "photos": [{"file": "a.jpg", "usable": True}]} for n in self.enrolled]

    def enroll_visitor_candidate(self, camera_id, name, frame=None, threshold=0.36):
        if self.should_fail:
            raise FaceError("No clear face of the visitor was captured yet.")
        self.enrolled.append(name)
        return {"name": name, "file": "abc.jpg", "warning": None}

    def clear_visitor_candidate(self, camera_id):
        self.cleared.append(camera_id)


class FakeBrain:
    def __init__(self):
        self.insiders_in_view = []
        self.visitor_active = False
        self.visitor_status = "idle"
        self.enrolled_names = []
        self.declined = 0
        self.last_msg = None
        self._alerted = False

    def mark_visitor_enrolled(self, name):
        self.visitor_status = "enrolled"
        self.enrolled_names.append(name)

    def mark_visitor_declined(self):
        self.visitor_status = "declined"
        self.declined += 1

    def _set_message(self, text, source):
        self.last_msg = (text, source)


class FakeSpeaker:
    def __init__(self):
        self.said = []

    def say(self, text, rate=165, interrupt=False):
        self.said.append(text)
        return True


class FakeUnit:
    def __init__(self, cam_id="cam1", name="Front door"):
        self.id = cam_id
        self._name = name
        self.brain = FakeBrain()
        self.speaker = FakeSpeaker()
        self.recorder = type("Rec", (), {"active": False})()

    def name(self):
        return self._name

    def latest_raw(self):
        return None


class FakeCameras:
    def __init__(self):
        self.unit = FakeUnit()
        self.units = {"cam1": self.unit}
        self.armed = True
        self.on_visitor_prompt = None

    def first_online(self):
        return self.unit

    def set_armed(self, armed, by=""):
        self.armed = armed

    def reset_alarm(self):
        return False

    def schedule_status(self):
        return {"enabled": False, "active": None, "next_change": None, "waiting": False}

    def status(self):
        return {
            "armed": self.armed,
            "panic": False,
            "threat_level": 0,
            "alarm_cameras": [],
            "cameras": [{
                "id": "cam1",
                "name": "Front door",
                "connected": True,
                "threat_level": 0,
                "threat_label": "Clear",
                "persons": 1 if self.unit.brain.insiders_in_view else 0,
                "insiders_in_view": list(self.unit.brain.insiders_in_view),
                "recording": {"active": False},
                "visitor": {"active": self.unit.brain.visitor_active, "status": self.unit.brain.visitor_status},
            }],
        }


class FakeEvents:
    def __init__(self):
        self.logs = []
        self.items = [
            {
                "id": 1,
                "timestamp": "2026-12-06T12:00:00Z",
                "event_type": "DETECTION",
                "description": "Unrecognised person detected",
                "severity": "LOW",
                "recording": None,
                "camera": "Front door",
                "snapshot": None,
            }
        ]

    def log(self, event_type, description, severity="INFO", recording=None, camera=None, snapshot=None):
        self.logs.append((event_type, description, severity, camera))

    def summary(self, hours):
        return {"hours": hours, "total": len(self.items), "by_type": {"DETECTION": 1}, "by_severity": {"LOW": 1}}

    def query(self, limit=50, offset=0, **filters):
        return {"total": len(self.items), "items": self.items[:limit]}


class FakeRecordings:
    def list(self):
        return [{"file": "clip1.mp4"}]


class FakeAI:
    def __init__(self, reply=None, fail=True):
        self.reply = reply
        self.fail = fail
        self.calls = []

    def chat_reply(self, user_text, history, context_summary, speaker_status="operator", speaker_name=None):
        self.calls.append((user_text, speaker_status, speaker_name, context_summary))
        if self.fail:
            raise RuntimeError("offline")
        return {"text": self.reply, "source": "llm", "model": "test-llm", "latency_ms": 10, "error": None}


@pytest.mark.parametrize("text, bare, expected", [
    ("Yes, enroll him as John", False, "John"),
    ("Please enroll Sarah Lee", False, "Sarah Lee"),
    ("This is my friend Mike, enroll him", False, "Mike"),
    ("Her name is Priya", False, "Priya"),
    ("Alex", True, "Alex"),
    ("No thanks", True, None),
])
def test_extract_visitor_name(text, bare, expected):
    assert extract_visitor_name(text, allow_bare=bare) == expected


def test_convo_visitor_enrollment_flows(tmp_path):
    settings = SettingsService(tmp_path / "settings.json")
    cams = FakeCameras()
    faces = FakeFaces()
    events = FakeEvents()
    convo = ConvoService(cameras=cams, faces=faces, ai=FakeAI(), events=events,
                         recordings=FakeRecordings(), settings=settings)

    # 1. Direct enrollment reply
    cams.unit.brain.insiders_in_view = ["Fizan"]
    convo.on_visitor_prompt("cam1", ["Fizan"], "Welcome back Fizan! Who is your visitor and should I enroll them?")
    res = convo.handle_message("Yes, enroll him as John", camera_id="cam1", origin="mic")
    assert res["action"] == "visitor_enrolled"
    assert "John" in faces.enrolled
    assert cams.unit.brain.enrolled_names == ["John"]
    assert "John" in res["reply"]["text"]

    # 2. Two-step enrollment: "Yes" -> "What is their name?" -> "Sarah"
    convo.on_visitor_prompt("cam1", ["Fizan"], "Who is with you?")
    r1 = convo.handle_message("Yes please", camera_id="cam1", origin="mic")
    assert r1["action"] == "visitor_ask_name"
    r2 = convo.handle_message("Sarah", camera_id="cam1", origin="mic")
    assert r2["action"] == "visitor_enrolled"
    assert "Sarah" in faces.enrolled

    # 3. Introduction then confirm: "This is Priya" -> "Should I enroll Priya?" -> "Yes"
    convo.on_visitor_prompt("cam1", ["Fizan"], "Who is with you?")
    r3 = convo.handle_message("This is my cousin Priya", camera_id="cam1", origin="mic")
    assert r3["action"] == "visitor_confirm"
    r4 = convo.handle_message("Yes go ahead", camera_id="cam1", origin="mic")
    assert r4["action"] == "visitor_enrolled"
    assert "Priya" in faces.enrolled

    # 4. Decline enrollment
    convo.on_visitor_prompt("cam1", ["Fizan"], "Who is with you?")
    r5 = convo.handle_message("No, they're just visiting", camera_id="cam1", origin="mic")
    assert r5["action"] == "visitor_declined"
    assert cams.unit.brain.declined == 1


def test_known_person_security_qa_and_unknown_privacy_guard(tmp_path):
    settings = SettingsService(tmp_path / "settings.json")
    cams = FakeCameras()
    faces = FakeFaces()
    faces.enrolled = ["Fizan", "Alex"]
    events = FakeEvents()
    convo = ConvoService(cameras=cams, faces=faces, ai=FakeAI(), events=events,
                         recordings=FakeRecordings(), settings=settings)

    # Known insider asks about intruders & enrolled people
    cams.unit.brain.insiders_in_view = ["Fizan"]
    r1 = convo.handle_message("Were there any intruders today?", camera_id="cam1", origin="mic")
    assert r1["user"]["speaker_status"] == "known"
    assert "Unrecognised person detected" in r1["reply"]["text"]

    r2 = convo.handle_message("Who is enrolled?", camera_id="cam1", origin="mic")
    assert "Fizan" in r2["reply"]["text"] and "Alex" in r2["reply"]["text"]

    # Unknown person on phone/mic cannot view private logs or disarm
    cams.unit.brain.insiders_in_view = []
    r3 = convo.handle_message("Who are the insiders and what is the log history?", camera_id="cam1", origin="phone")
    assert r3["user"]["speaker_status"] == "unknown"
    assert "Fizan" not in r3["reply"]["text"]
    assert "cannot share" in r3["reply"]["text"].lower()

    r4 = convo.handle_message("Disarm the system now", camera_id="cam1", origin="phone")
    assert cams.armed is True, "unrecognised visitor must not disarm the system"


def test_convo_uses_llm_when_available_with_trusted_context(tmp_path):
    settings = SettingsService(tmp_path / "settings.json")
    cams = FakeCameras()
    faces = FakeFaces()
    faces.enrolled = ["Fizan"]
    ai = FakeAI(reply="All clear Fizan, 1 detection earlier today.", fail=False)
    convo = ConvoService(cameras=cams, faces=faces, ai=ai, events=FakeEvents(),
                         recordings=FakeRecordings(), settings=settings)
    cams.unit.brain.insiders_in_view = ["Fizan"]
    res = convo.handle_message("How is security looking?", camera_id="cam1", origin="mic")
    assert res["reply"]["source"] == "llm"
    assert "All clear Fizan" in res["reply"]["text"]
    assert "Enrolled insiders (1): Fizan" in ai.calls[0][3]


def test_stt_empty_audio_raises_error(tmp_path):
    stt = STTService(SettingsService(tmp_path / "settings.json"))
    with pytest.raises(Exception):
        stt.transcribe_bytes(b"")


def test_stt_decodes_mp4_aac_container_via_ffmpeg(tmp_path):
    import shutil
    import subprocess
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        try:
            import imageio_ffmpeg
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pytest.skip("ffmpeg not available")
    wav_path = tmp_path / "in.wav"
    mp4_path = tmp_path / "safari.mp4"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(np.zeros(8000, dtype=np.int16).tobytes())
    subprocess.run([ffmpeg, "-y", "-i", str(wav_path), "-c:a", "aac", str(mp4_path)], check=True, capture_output=True)
    stt = STTService(SettingsService(tmp_path / "settings.json"))
    audio = stt._decode_audio(mp4_path.read_bytes(), "speech.mp4")
    assert len(audio) > 0 and audio.dtype == np.float32



def test_api_convo_and_transcribe_endpoints(monkeypatch):
    with TestClient(app) as client:
        # Chat message via dashboard API
        r = client.post("/api/convo/message", json={"text": "System status", "speak": False})
        assert r.status_code == 200
        data = r.json()
        assert data["reply"]["role"] == "assistant"
        assert "Guardian" in data["reply"]["text"] or "armed" in data["reply"]["text"].lower()

        # History endpoint
        h = client.get("/api/convo").json()
        assert len(h["messages"]) >= 2

        # Transcribe endpoint (monkeypatching stt_service.transcribe_bytes)
        monkeypatch.setattr(api_module.stt_service, "transcribe_bytes",
                            lambda b, fn, hint="": {"text": "Who is enrolled?", "engine": "test-stt", "latency_ms": 5})
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(np.zeros(1600, dtype=np.int16).tobytes())
        tr = client.post(
            "/api/convo/transcribe",
            files={"audio": ("clip.wav", buf.getvalue(), "audio/wav")},
            data={"reply": "true", "speak": "false"},
        )
        assert tr.status_code == 200
        body = tr.json()
        assert body["text"] == "Who is enrolled?"
        assert body["convo"]["reply"]["text"]

        # Status includes stt field
        status = client.get("/api/status").json()
        assert "stt" in status


def test_face_service_caches_and_enrolls_visitor_candidate(tmp_path, monkeypatch):
    import cv2
    from services.face_service import FaceService

    svc = FaceService(tmp_path / "faces", tmp_path / "models")
    (tmp_path / "faces").mkdir()
    insider_feat = np.array([1.0, 0.0, 0.0, 0.0], np.float32)
    stranger_feat = np.array([0.0, 0.0, 1.0, 0.0], np.float32)
    svc._recognizer = object()
    svc._gallery = {"Alex": [("a.jpg", insider_feat)]}

    def fake_detect(img):
        # Two 80x80 faces: Alex on left, visitor on right
        def row(x, y):
            return np.array([x, y, 80, 80, x + 24, y + 32, x + 56, y + 32, x + 40, y + 48, x + 28, y + 64, x + 52, y + 64, 0.95], np.float32)
        return [row(100, 100), row(400, 100)]

    def fake_embed(img, row):
        return (insider_feat if row[0] < 250 else stranger_feat), 120.0

    monkeypatch.setattr(svc, "_detect", fake_detect)
    monkeypatch.setattr(svc, "_embed", fake_embed)

    frame = np.zeros((300, 600, 3), np.uint8)
    cv2.rectangle(frame, (400, 100), (480, 180), (0, 255, 0), -1)

    cand = svc.cache_visitor_candidate("cam1", frame, 0.36)
    assert cand is not None and cand["thumbnail"].startswith("data:image/jpeg;base64,")
    assert svc.visitor_candidate_info("cam1") is not None

    saved = svc.enroll_visitor_candidate("cam1", "Priya")
    assert saved["name"] == "Priya"
    assert "Priya" in svc._gallery
    assert svc.visitor_candidate_info("cam1") is None

