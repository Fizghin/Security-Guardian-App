"""
Follows people across detection runs so identity decisions are made from
several looks at a face instead of a single frame.

Each track collects votes: a face matching an insider adds to that insider, a
clear face that matches nobody counts against all of them. A track becomes
"known" once an insider has two votes and more votes than "unknown"; it becomes
"unknown" (a stranger) when its face clearly matched nobody twice, or when it
has stayed unidentified for `identify_seconds`. Until then it is "pending",
which lets a resident walking towards the camera be recognised before the
system starts talking to them.
"""
from dataclasses import dataclass, field

from models.domain import Detection

STRONG_MARGIN = 0.18  # score this far above the threshold counts double
STRONG_FLOOR = 0.62   # minimum score to allow instant single-frame identification
MAX_AGE = 2.5         # seconds a track survives without being detected (must exceed identify_seconds)
MAX_VOTES = 6.0       # cap accumulated votes so a swapped person cannot stay stuck as an insider


@dataclass
class FaceEvidence:
    face_visible: bool = False
    quality_ok: bool = False
    name: str | None = None
    score: float = 0.0


@dataclass
class Track:
    id: int
    bbox: list[float]
    first_seen: float
    last_seen: float
    votes: dict[str, float] = field(default_factory=dict)
    unknown_votes: float = 0.0
    consecutive_unknown: int = 0
    identity: str | None = None
    best_score: float = 0.0
    face_seen_at: float = 0.0


def iou(a: list[float], b: list[float]) -> float:
    ix1, iy1, ix2, iy2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _near(a: list[float], b: list[float]) -> bool:
    """Fallback match for people who moved a lot between two detection runs."""
    aw, ah, bw, bh = a[2] - a[0], a[3] - a[1], b[2] - b[0], b[3] - b[1]
    if not (0.5 < (bw * bh) / max(1.0, aw * ah) < 2.0):
        return False
    dx = (a[0] + a[2] - b[0] - b[2]) / 2
    dy = (a[1] + a[3] - b[1] - b[3]) / 2
    return (dx * dx + dy * dy) ** 0.5 < 0.45 * max(aw, bw)


class Tracker:
    def __init__(self):
        self.tracks: dict[int, Track] = {}
        self._next_id = 1

    def reset(self) -> None:
        self.tracks.clear()

    def _assign(self, detections: list[Detection]) -> list[Track | None]:
        pairs = sorted(((iou(d.bbox, t.bbox), i, tid) for i, d in enumerate(detections)
                        for tid, t in self.tracks.items()), reverse=True)
        assigned: list[Track | None] = [None] * len(detections)
        used: set[int] = set()
        for score, i, tid in pairs:
            if score < 0.2:
                break
            if assigned[i] is None and tid not in used:
                assigned[i] = self.tracks[tid]
                used.add(tid)
        for i, d in enumerate(detections):
            if assigned[i] is not None:
                continue
            for tid, t in self.tracks.items():
                if tid not in used and _near(d.bbox, t.bbox):
                    assigned[i] = t
                    used.add(tid)
                    break
        return assigned

    def update(self, detections: list[Detection], evidence: list[FaceEvidence], now: float, threshold: float,
               identify_seconds: float, recognition_active: bool) -> None:
        """Annotates detections in place with track id, identity and status."""
        for tid in [tid for tid, t in self.tracks.items() if now - t.last_seen > MAX_AGE]:
            del self.tracks[tid]

        assigned = self._assign(detections)
        for det, ev, track in zip(detections, evidence, assigned):
            if track is None:
                track = Track(self._next_id, det.bbox, now, now)
                self.tracks[track.id] = track
                self._next_id += 1
            track.bbox, track.last_seen = det.bbox, now

            if ev.face_visible:
                track.face_seen_at = now
            if ev.name:
                if ev.quality_ok:
                    weight = 2.0 if ev.score >= max(threshold + STRONG_MARGIN, STRONG_FLOOR) else 1.0
                    track.consecutive_unknown = 0
                    track.unknown_votes *= 0.7
                else:
                    weight = 0.5
                track.votes[ev.name] = min(MAX_VOTES, track.votes.get(ev.name, 0.0) + weight)
                track.best_score = max(track.best_score, ev.score)
            elif ev.quality_ok:
                track.unknown_votes = min(MAX_VOTES, track.unknown_votes + 1.0)
                track.consecutive_unknown += 1
                for k in list(track.votes):
                    track.votes[k] *= 0.65

            if track.votes:
                name, votes = max(track.votes.items(), key=lambda kv: kv[1])
                required_margin = votes > track.unknown_votes if track.unknown_votes < 0.5 else votes >= track.unknown_votes * 1.5 + 1.0
                if votes >= 2.0 and required_margin:
                    track.identity = name
                elif track.identity and (track.consecutive_unknown >= 2 or track.unknown_votes >= track.votes.get(track.identity, 0.0)):
                    track.identity = None  # clear looks showed someone else
            elif track.identity and track.consecutive_unknown >= 2:
                track.identity = None

            det.track_id = track.id
            det.face_visible = now - track.face_seen_at < 3.0
            det.match_score = round(track.best_score, 2) if track.votes else None
            if track.identity:
                det.known, det.identity, det.status = True, track.identity, "known"
            elif det.simulated or not recognition_active or track.unknown_votes >= 2 \
                    or now - track.first_seen >= identify_seconds:
                det.known, det.identity, det.status = False, None, "unknown"
            else:
                det.known, det.identity, det.status = False, None, "pending"
