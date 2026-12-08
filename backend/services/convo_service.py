"""
Two-way conversational assistant, visitor enrollment dialog, and security Q&A.

Handles spoken (via STT) or typed messages from the dashboard, phone camera,
or host microphone:
  * Recognises replies to Guardian's accompanied-visitor prompt ("who is the
    visitor / should I enroll their face?") and enrols or dismisses cleanly.
  * Answers security, camera, event, recording, and insider questions for
    known insiders and authenticated dashboard operators using live facts.
  * Keeps unrecognised visitors in a strict guard mode that never leaks
    private logs, insider names, or system internals.
"""
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone

from services.ai_service import AIError, ai_service
from services.audio_service import server_audio
from services.camera_service import camera_manager
from services.event_service import event_service
from services.face_service import FaceError, face_service
from services.recording_service import recording_library
from services.settings_service import settings_service
from services.system_service import system_stats

MAX_HISTORY = 40
VISITOR_STATE_TTL = 300

_YES_RE = re.compile(r"^\s*(yes|yeah|yep|yup|sure|please|go ahead|do it|ok|okay|enroll(?:\s+(?:them|him|her))?)\b", re.IGNORECASE)
_NO_RE = re.compile(r"\b(no|nope|nah|don'?t|do not|skip|never ?mind|not now|just visiting|no thanks)\b", re.IGNORECASE)
_RETRY_RE = re.compile(r"\b(try again|retry|capture again|look again)\b", re.IGNORECASE)
_ENROLL_WORD_RE = re.compile(r"\b(enrol+l?|add|save|register)\b", re.IGNORECASE)

_NAME_PATTERNS = [
    re.compile(r"\b(?:enrol+l?|add|save|register)\s+(?:them|him|her|this\s+(?:person|visitor)|the\s+visitor)?\s*(?:as|named|called)\s+([A-Za-z][A-Za-z .'-]{0,40})", re.IGNORECASE),
    re.compile(r"\b(?:enrol+l?|add|save|register)\s+(?!them\b|him\b|her\b|their\b|the\b|this\b|face\b|visitor\b)([A-Za-z][A-Za-z .'-]{0,40})", re.IGNORECASE),
    re.compile(r"\b(?:his|her|their)\s+name\s+is\s+([A-Za-z][A-Za-z .'-]{0,40})", re.IGNORECASE),
    re.compile(r"\b(?:my\s+(?:friend|brother|sister|cousin|colleague|guest|partner|wife|husband|son|daughter|mom|dad|mother|father|neighbour|neighbor)|this\s+is|that'?s|it'?s|i'?m|meet|call\s+(?:him|her|them))\s+(?:is\s+)?([A-Za-z][A-Za-z .'-]{0,40})", re.IGNORECASE),
]
_STOP_WORDS = {
    "yes", "yeah", "yep", "no", "nope", "please", "thanks", "thank", "you", "them", "him", "her", "their",
    "face", "visitor", "person", "guest", "friend", "enrol", "enroll", "add", "save", "register", "name",
    "called", "named", "as", "is", "the", "a", "an", "my", "this", "that", "it", "ok", "okay", "sure",
    "just", "visiting", "now", "here", "with", "me", "today", "guardian", "camera",
    "cousin", "brother", "sister", "colleague", "partner", "wife", "husband", "son", "daughter",
    "mom", "dad", "mother", "father", "neighbour", "neighbor", "buddy", "pal", "mate",
}


def _clean_extracted_name(raw: str) -> str | None:
    # Stop at trailing clauses like ", please enroll" or "and enroll"
    raw = re.split(r"[,;!?]|\b(?:and|please|enroll|enrol|add|save|to|for|who|with)\b", raw, maxsplit=1, flags=re.IGNORECASE)[0]
    words = [w.strip(" .'-") for w in raw.strip().split()]
    words = [w for w in words if w and w.lower() not in _STOP_WORDS]
    if not words or len(words) > 3:
        return None
    candidate = " ".join(w.capitalize() if w.islower() else w for w in words)
    if len(candidate) < 2 or not re.search(r"[A-Za-z]{2,}", candidate):
        return None
    return candidate[:64]


def extract_visitor_name(text: str, allow_bare: bool = False) -> str | None:
    for pat in _NAME_PATTERNS:
        m = pat.search(text)
        if m:
            name = _clean_extracted_name(m.group(1))
            if name:
                return name
    if allow_bare:
        cleaned = _clean_extracted_name(text)
        if cleaned:
            return cleaned
    return None


def _fmt_time_ago(ts: str | None) -> str:
    if not ts:
        return "recently"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        secs = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        if secs < 60:
            return f"{secs}s ago"
        if secs < 3600:
            return f"{secs // 60}m ago"
        if secs < 86400:
            return f"{secs // 3600}h ago"
        return f"{secs // 86400}d ago"
    except ValueError:
        return ts


class ConvoService:
    def __init__(self, cameras=camera_manager, faces=face_service, ai=ai_service, events=event_service,
                 recordings=recording_library, settings=settings_service):
        self.cameras = cameras
        self.faces = faces
        self.ai = ai
        self.events = events
        self.recordings = recordings
        self.settings = settings
        self._lock = threading.RLock()
        self._next_id = 1
        self._history: dict[str, deque[dict]] = {}
        self._visitor: dict[str, dict] = {}
        self.cameras.on_visitor_prompt = self.on_visitor_prompt

    def _key(self, camera_id: str | None) -> str:
        if camera_id and camera_id in self.cameras.units:
            return camera_id
        first = self.cameras.first_online()
        if first:
            return first.id
        if self.cameras.units:
            return next(iter(self.cameras.units))
        return camera_id or "default"

    def _append(self, key: str, role: str, text: str, speaker: str | None, speaker_status: str,
                source: str, camera_id: str | None, action: str | None = None) -> dict:
        with self._lock:
            msg = {
                "id": self._next_id,
                "role": role,
                "text": text,
                "speaker": speaker,
                "speaker_status": speaker_status,
                "source": source,
                "timestamp": time.time(),
                "camera_id": camera_id,
                "action": action,
            }
            self._next_id += 1
            self._history.setdefault(key, deque(maxlen=MAX_HISTORY)).append(msg)
            return msg

    def on_visitor_prompt(self, camera_id: str, hosts: list[str], text: str) -> None:
        key = camera_id or "default"
        with self._lock:
            self._visitor[key] = {
                "active": True,
                "stage": "asking",
                "suggested_name": None,
                "hosts": list(hosts),
                "updated_at": time.time(),
            }
        self._append(key, "assistant", text, "Guardian", "assistant", "visitor_greeting", camera_id, action="visitor_prompt")

    def history(self, camera_id: str | None = None) -> dict:
        key = self._key(camera_id)
        with self._lock:
            items = list(self._history.get(key, ()))
            vis = dict(self._visitor.get(key) or {"active": False, "stage": "idle"})
        if vis.get("active") and time.time() - vis.get("updated_at", 0) > VISITOR_STATE_TTL:
            vis = {"active": False, "stage": "idle"}
        return {"camera_id": key, "messages": items, "visitor_dialog": vis}

    def clear(self, camera_id: str | None = None) -> None:
        with self._lock:
            if camera_id:
                self._history.pop(camera_id, None)
                self._visitor.pop(camera_id, None)
            else:
                self._history.clear()
                self._visitor.clear()

    # ---- visitor enrollment actions -------------------------------------------
    def enroll_visitor(self, camera_id: str, name: str) -> dict:
        unit = self.cameras.units.get(camera_id)
        frame = unit.latest_raw() if unit else None
        threshold = self.settings.get().detection.face_match_threshold
        saved = self.faces.enroll_visitor_candidate(camera_id, name, frame=frame, threshold=threshold)
        if unit:
            unit.brain.mark_visitor_enrolled(saved["name"])
        else:
            self.events.log("VISITOR", f"Enrolled visitor {saved['name']}", "INFO")
        with self._lock:
            self._visitor[camera_id] = {
                "active": False,
                "stage": "enrolled",
                "suggested_name": saved["name"],
                "hosts": (self._visitor.get(camera_id) or {}).get("hosts", []),
                "updated_at": time.time(),
            }
        return saved

    def decline_visitor(self, camera_id: str) -> None:
        unit = self.cameras.units.get(camera_id)
        if unit:
            unit.brain.mark_visitor_declined()
        self.faces.clear_visitor_candidate(camera_id)
        with self._lock:
            self._visitor[camera_id] = {
                "active": False,
                "stage": "declined",
                "suggested_name": None,
                "hosts": (self._visitor.get(camera_id) or {}).get("hosts", []),
                "updated_at": time.time(),
            }

    def _try_visitor_action(self, text: str, key: str) -> tuple[str, str] | None:
        """Handles visitor enrollment replies if a prompt is active or enrollment is explicitly requested.
        Returns (reply_text, action) or None."""
        with self._lock:
            vis = dict(self._visitor.get(key) or {})
        unit = self.cameras.units.get(key)
        brain_asking = bool(unit and unit.brain.visitor_active and unit.brain.visitor_status == "asking")
        if vis.get("active") and time.time() - vis.get("updated_at", 0) > VISITOR_STATE_TTL:
            vis["active"] = False
        active = bool(vis.get("active") or brain_asking)
        stage = vis.get("stage", "asking") if active else "idle"
        suggested = vis.get("suggested_name")

        explicit_enroll = bool(_ENROLL_WORD_RE.search(text))
        if not active and not explicit_enroll:
            return None

        if active and _NO_RE.search(text) and not explicit_enroll:
            self.decline_visitor(key)
            return "No problem, I won't enroll their face. Enjoy your visit!", "visitor_declined"

        if active and suggested and _RETRY_RE.search(text):
            return self._perform_enroll(key, suggested)

        if stage == "awaiting_confirm" and suggested and _YES_RE.search(text):
            return self._perform_enroll(key, suggested)

        name = extract_visitor_name(text, allow_bare=(stage == "awaiting_name"))
        if name:
            if explicit_enroll or stage in ("awaiting_name", "awaiting_confirm") or _YES_RE.search(text):
                return self._perform_enroll(key, name)
            with self._lock:
                self._visitor[key] = {
                    **vis, "active": True, "stage": "awaiting_confirm",
                    "suggested_name": name, "updated_at": time.time(),
                }
            return f"Nice to meet you, {name}! Should I go ahead and enroll {name}'s face?", "visitor_confirm"

        if active and _YES_RE.search(text):
            with self._lock:
                self._visitor[key] = {
                    **vis, "active": True, "stage": "awaiting_name",
                    "suggested_name": None, "updated_at": time.time(),
                }
            return "Sure! What is the visitor's name so I can save their face?", "visitor_ask_name"

        return None

    def _perform_enroll(self, key: str, name: str) -> tuple[str, str]:
        try:
            saved = self.enroll_visitor(key, name)
            reply = f"Done! I've enrolled {saved['name']}'s face as an insider. Welcome, {saved['name']}!"
            if saved.get("warning"):
                reply += f" Note: {saved['warning']}."
            return reply, "visitor_enrolled"
        except FaceError as exc:
            with self._lock:
                vis = dict(self._visitor.get(key) or {})
                self._visitor[key] = {
                    **vis, "active": True, "stage": "awaiting_confirm",
                    "suggested_name": name, "updated_at": time.time(),
                }
            return (f"I couldn't enrol {name} yet: {exc} Have them face the camera and say try again.",
                    "visitor_retry")

    # ---- trusted commands -----------------------------------------------------
    def _try_security_command(self, text: str) -> tuple[str, str] | None:
        low = text.lower().strip()
        if re.search(r"\bdisarm\b.*\b(system|guardian|alarm|cameras?)\b|\bdisarm\s+now\b", low):
            self.cameras.set_armed(False, by="by voice")
            return "System disarmed. Detections will not raise alarms.", "disarmed"
        if re.search(r"\barm\b.*\b(system|guardian|cameras?)\b|\barm\s+now\b", low):
            self.cameras.set_armed(True, by="by voice")
            return "System armed and watching all active cameras.", "armed"
        if re.search(r"\b(reset|stop|silence|clear)\b.*\b(alarm|siren)\b", low):
            was = self.cameras.reset_alarm()
            return ("Alarm and siren reset." if was else "No alarm was active."), "alarm_reset"
        return None

    # ---- live factual context for LLM & fallback Q&A -------------------------
    def _security_context(self, key: str, trusted: bool) -> str:
        status = self.cameras.status()
        cfg = self.settings.get()
        unit = self.cameras.units.get(key)
        if not trusted:
            cam_name = unit.name() if unit else "this camera"
            rec = bool(unit and unit.recorder.active)
            alerted = bool(unit and unit.brain._alerted)
            lines = [
                f"Camera location: {cam_name}",
                f"System armed: {'yes' if status['armed'] else 'no'}",
                f"Recording active: {'yes' if rec else 'no'}",
                f"Owner alerted: {'yes' if alerted else 'no'}",
            ]
            if unit and unit.brain.visitor_active:
                lines.append("A known resident is accompanying this visitor.")
            return "\n".join(lines)

        insiders = [i["name"] for i in self.faces.list_insiders()]
        summary = self.events.summary(24)
        recent = self.events.query(limit=8)["items"]
        recs = self.recordings.list()
        sched = self.cameras.schedule_status()
        cam_lines = []
        for c in status["cameras"]:
            people = f"{c['persons']} person(s)" if c["persons"] else "nobody"
            if c["insiders_in_view"]:
                people += f" (recognised: {', '.join(c['insiders_in_view'])})"
            if c.get("visitor", {}).get("active"):
                people += f" [visitor {c['visitor']['status']}]"
            cam_lines.append(
                f"- {c['name']}: {'online' if c['connected'] else 'offline'}, "
                f"threat level {c['threat_level']} ({c['threat_label']}), {people}, "
                f"recording: {'yes' if c['recording']['active'] else 'no'}"
            )
        ev_lines = [
            f"- {_fmt_time_ago(e['timestamp'])} [{e['severity']}] {e['event_type']}"
            f"{' (' + e['camera'] + ')' if e['camera'] else ''}: {e['description']}"
            for e in recent[:6]
        ]
        lines = [
            f"System armed: {'yes' if status['armed'] else 'no'}",
            f"Panic active: {'yes' if status['panic'] else 'no'}",
            f"Highest threat level: {status['threat_level']} of 4",
            f"Schedule: {'enabled' if sched['enabled'] else 'off'}"
            + (f", next change {sched['next_change']}" if sched.get("next_change") else ""),
            f"Enrolled insiders ({len(insiders)}): {', '.join(insiders) if insiders else 'none'}",
            f"Saved recordings: {len(recs)}",
            f"Last 24h events: {summary['total']} total "
            f"(by type: {', '.join(f'{k}={v}' for k, v in list(summary['by_type'].items())[:5]) or 'none'})",
            f"Voice alerts enabled: {'yes' if cfg.ai.voice_enabled else 'no'}",
            "Cameras:\n" + ("\n".join(cam_lines) if cam_lines else "- none configured"),
            "Recent events:\n" + ("\n".join(ev_lines) if ev_lines else "- none"),
        ]
        return "\n".join(lines)

    def _direct_security_answer(self, text: str, key: str, trusted: bool) -> str | None:
        """Fast, exact factual answers for common security queries without waiting on a slow CPU LLM."""
        low = text.lower()
        if not trusted:
            if any(w in low for w in ("insider", "enrolled", "log", "history", "password", "owner")):
                return "For security reasons I cannot share private property details with an unrecognised visitor."
            return None
        if re.search(r"\b(intruders?|alerts?|events?|activity|suspicious|happened|anyone come)\b", low):
            return self._fallback_reply(text, key, trusted, None)
        if re.search(r"\b(who is on|who's on|who is at|who's at|on camera|cameras? online|cameras? status)\b", low):
            return self._fallback_reply(text, key, trusted, None)
        if re.search(r"\b(enrolled|insiders?|known faces|known people)\b", low):
            return self._fallback_reply(text, key, trusted, None)
        if re.search(r"\b(recordings?|clips?|footage)\b", low):
            return self._fallback_reply(text, key, trusted, None)
        if re.search(r"\b(schedules?|armed|disarmed|threat level|system status)\b", low):
            return self._fallback_reply(text, key, trusted, None)
        return None

    def _fallback_reply(self, text: str, key: str, trusted: bool, speaker_name: str | None) -> str:
        low = text.lower()
        unit = self.cameras.units.get(key)
        if not trusted:
            cam_name = unit.name() if unit else "this property"
            if any(w in low for w in ("who", "name", "owner", "log", "history", "insider", "password")):
                return "For security reasons I cannot share private property details with an unrecognised visitor."
            if any(w in low for w in ("record", "camera", "watch")):
                rec = "is currently recording" if (unit and unit.recorder.active) else "is monitoring"
                return f"This camera at {cam_name} {rec} the entrance. Please state who you are here to see."
            return f"Hello. You are on camera at {cam_name}. Please identify yourself or wait for a resident."

        status = self.cameras.status()
        summary = self.events.summary(24)
        recent = self.events.query(limit=5)["items"]
        insiders = [i["name"] for i in self.faces.list_insiders()]
        recs = self.recordings.list()
        sched = self.cameras.schedule_status()

        if any(w in low for w in ("intruder", "alert", "event", "happen", "activity", "today", "recent", "suspicious", "anyone come")):
            intrusions = summary["by_type"].get("DETECTION", 0) + summary["by_type"].get("ALERT", 0)
            if not recent:
                return "Everything is quiet. There are no recorded security events yet."
            latest = recent[0]
            latest_desc = f"The latest event was {_fmt_time_ago(latest['timestamp'])}: {latest['description']}."
            if intrusions:
                return f"In the last 24 hours there were {summary['total']} events including {intrusions} detection or alert events. {latest_desc}"
            return f"No intruder alerts in the last 24 hours ({summary['total']} total events). {latest_desc}"

        if any(w in low for w in ("insider", "enrolled", "known", "faces")):
            if not insiders:
                return "No insiders are enrolled yet. You can add them on the Insiders page or introduce a visitor on camera."
            return f"There are {len(insiders)} enrolled insiders: {', '.join(insiders)}."

        if any(w in low for w in ("camera", "who is on", "who's on", "who is at", "who's at", "who is there", "who's there", "in view", "watching", "see", "online", "offline")):
            if not status["cameras"]:
                return "There are no cameras active right now."
            parts = []
            for c in status["cameras"]:
                if not c["connected"]:
                    parts.append(f"{c['name']} is offline")
                elif c["insiders_in_view"]:
                    parts.append(f"{c['name']} sees {', '.join(c['insiders_in_view'])}")
                elif c["persons"]:
                    parts.append(f"{c['name']} sees {c['persons']} unrecognised person(s)")
                else:
                    parts.append(f"{c['name']} is online and clear")
            return "; ".join(parts) + "."

        if any(w in low for w in ("record", "clip", "video", "footage")):
            active = [c["name"] for c in status["cameras"] if c["recording"]["active"]]
            rec_str = f" Currently recording on {', '.join(active)}." if active else ""
            return f"There are {len(recs)} saved recording clips.{rec_str}"

        if "schedule" in low:
            if not sched["enabled"]:
                return "The arming schedule is currently turned off."
            nxt = f" Next change is at {sched['next_change']}." if sched.get("next_change") else ""
            return f"The schedule is active.{nxt}"

        if any(w in low for w in ("system", "cpu", "memory", "disk", "health", "status", "armed", "threat")):
            stats = system_stats()
            armed_txt = "armed" if status["armed"] else "disarmed"
            return (
                f"Guardian is {armed_txt} at threat level {status['threat_level']} of 4. "
                f"CPU is at {round(stats['cpu_percent'])}% and memory is at {round(stats['memory_percent'])}%."
            )

        if any(w in low for w in ("help", "what can", "who are you")):
            return (
                "I'm Guardian, your local security assistant. You can ask me about recent intruders or events, "
                "who is on camera, enrolled insiders, recordings, system status, or ask me to enroll a visitor."
            )

        who = f" {speaker_name}" if speaker_name and speaker_name != "You" else ""
        armed_txt = "armed" if status["armed"] else "disarmed"
        return (
            f"Hi{who}. Guardian is {armed_txt} and threat level is {status['threat_level']} of 4, "
            f"with {summary['total']} events in the last 24 hours. Ask me about cameras, intruders, insiders, or recordings."
        )

    # ---- main conversation turn -----------------------------------------------
    def handle_message(self, text: str, camera_id: str | None = None, origin: str = "dashboard",
                       speaker_name: str | None = None, speaker_status: str | None = None,
                       speak: bool = True) -> dict:
        cleaned = " ".join((text or "").split())[:500]
        if not cleaned:
            raise ValueError("Message cannot be empty")
        key = self._key(camera_id)
        unit = self.cameras.units.get(key)

        if not speaker_status:
            if unit and unit.brain.insiders_in_view:
                speaker_status = "known"
                speaker_name = speaker_name or ", ".join(unit.brain.insiders_in_view)
            elif origin == "dashboard":
                speaker_status = "operator"
                speaker_name = speaker_name or "You"
            else:
                speaker_status = "unknown"
                speaker_name = speaker_name or "Visitor"
        trusted = speaker_status in ("known", "operator")

        with self._lock:
            prior_history = list(self._history.get(key, ()))
        user_msg = self._append(key, "user", cleaned, speaker_name, speaker_status, origin, key)

        reply_text = ""
        source = "assistant"
        action = None

        if trusted:
            visitor_res = self._try_visitor_action(cleaned, key)
            if visitor_res:
                reply_text, action = visitor_res
            else:
                cmd_res = self._try_security_command(cleaned)
                if cmd_res:
                    reply_text, action = cmd_res

        if not reply_text:
            direct = self._direct_security_answer(cleaned, key, trusted)
            if direct:
                reply_text = direct
                source = "assistant"
            else:
                cfg = self.settings.get().ai
                if cfg.convo_enabled:
                    ctx = self._security_context(key, trusted)
                    try:
                        res = self.ai.chat_reply(cleaned, prior_history, ctx, speaker_status, speaker_name)
                        reply_text = res["text"]
                        source = "llm"
                    except (AIError, Exception):
                        reply_text = self._fallback_reply(cleaned, key, trusted, speaker_name)
                        source = "assistant"
                else:
                    reply_text = self._fallback_reply(cleaned, key, trusted, speaker_name)
                    source = "assistant"

        reply_msg = self._append(key, "assistant", reply_text, "Guardian", "assistant", source, key, action=action)
        if unit:
            unit.brain._set_message(reply_text, "convo")
        self.events.log("CONVO", f"{speaker_name or speaker_status}: {cleaned} -> {reply_text}", "INFO",
                        camera=unit.name() if unit else None)

        spoken = False
        cfg_ai = self.settings.get().ai
        if speak and cfg_ai.voice_enabled:
            if unit:
                spoken = unit.speaker.say(reply_text, cfg_ai.voice_rate, interrupt=False)
            else:
                spoken = server_audio.say(reply_text, cfg_ai.voice_rate, interrupt=False)

        with self._lock:
            vis = dict(self._visitor.get(key) or {"active": False, "stage": "idle"})
        return {
            "camera_id": key,
            "user": user_msg,
            "reply": reply_msg,
            "spoken": spoken,
            "action": action,
            "visitor_dialog": vis,
        }


convo_service = ConvoService()
