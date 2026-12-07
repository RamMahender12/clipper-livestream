"""Videos you upload on the dashboard: Claude picks the best moments from what is said, and each one
goes through the normal render -> review -> post path as the `uploads` channel, which has its own
YouTube channel and Instagram account ([uploads] in config.toml).

Each video is either "approve" (clips wait on the dashboard) or "auto" (clips post on their own,
after the usual undo window).
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import ai, captions, config as config_mod, highlights, pipeline, tools
from .db import DB

log = logging.getLogger(__name__)

CHANNEL = config_mod.UPLOADS
EXTENSIONS = (".mp4", ".mov", ".mkv", ".webm", ".m4v")
MIN_CLIP = 10.0

PICK_PROMPT = """You pick the moments of a long video that will work as standalone vertical shorts.
You get the transcript with the start time of each line in seconds.
Choose moments that make sense to someone who has not seen the video: they open on a strong line,
carry one complete idea, story or exchange, and end on a finished sentence. Moments must not overlap.
For each give start and end in seconds, a score from 1 to 10 and one short sentence on why.
Return fewer moments than asked rather than padding with weak ones."""

PICK_SCHEMA = {
    "type": "object",
    "properties": {"moments": {"type": "array", "items": {
        "type": "object",
        "properties": {"start": {"type": "number"}, "end": {"type": "number"},
                       "score": {"type": "integer"}, "why": {"type": "string"}},
        "required": ["start", "end", "score", "why"],
        "additionalProperties": False,
    }}},
    "required": ["moments"],
    "additionalProperties": False,
}


def uploads_dir(cfg: dict) -> Path:
    d = config_mod.data_dir(cfg) / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save(db: DB, cfg: dict, stream, length: int, name: str, mode: str, count: int, seconds: int,
         note: str) -> int:
    """Write the uploaded bytes to disk and queue the video. ValueError says what's wrong with it."""
    ext = Path(name).suffix.lower()
    if ext not in EXTENSIONS:
        raise ValueError(f"not a video file: use {', '.join(EXTENSIONS)}")
    max_gb = float(cfg.get("uploads", {}).get("max_gb", 4))
    if not 0 < length <= max_gb * 1e9:
        raise ValueError(f"the file must be under {max_gb:g} GB")
    folder = uploads_dir(cfg)
    keep_free = float(cfg.get("retention", {}).get("min_free_gb", 5))
    if shutil.disk_usage(folder).free - length < keep_free * 1e9:
        raise ValueError("not enough free disk space on the server")
    path = folder / f"{uuid.uuid4().hex}{ext}"  # never the uploader's own file name on disk
    try:
        left = length
        with open(path, "wb") as fh:
            while left:
                chunk = stream.read(min(1 << 20, left))
                if not chunk:
                    raise ValueError("the upload was cut off, try again")
                fh.write(chunk)
                left -= len(chunk)
        try:
            tools.video_size(path)
            ok = tools.duration(path) >= MIN_CLIP
        except RuntimeError:
            ok = False
        if not ok:
            raise ValueError(f"not a readable video of at least {MIN_CLIP:g} seconds")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return db.insert(
        "uploads", name=name[:200], path=str(path), mode=mode if mode in ("auto", "save") else "approve",
        status="saved" if mode == "save" else "waiting",  # the worker only takes "waiting"
        count=max(1, min(20, count)), seconds=max(15, min(180, seconds)), note=note[:1000],
        created_at=time.time())


def transcript_lines(words: list, every: float = 8.0) -> str:
    """"[12.0] text" lines, broken at sentence ends or every `every` seconds."""
    lines: list[str] = []
    cur: list = []
    for w in words:
        cur.append(w)
        if w.text.rstrip().endswith((".", "?", "!")) or w.end - cur[0].start >= every:
            lines.append(f"[{cur[0].start:.1f}] " + " ".join(x.text.strip() for x in cur))
            cur = []
    if cur:
        lines.append(f"[{cur[0].start:.1f}] " + " ".join(x.text.strip() for x in cur))
    return "\n".join(lines)


def clean_moments(moments: list[dict], total: float, count: int, seconds: int) -> list[dict]:
    """The best `count` moments, inside the video, MIN_CLIP..seconds long and not overlapping."""
    picked: list[dict] = []
    for m in sorted(moments, key=lambda m: m["score"], reverse=True):
        start = max(0.0, float(m["start"]))
        end = min(float(m["end"]), start + seconds, total)
        if end - start < MIN_CLIP or any(start < p["end"] and end > p["start"] for p in picked):
            continue
        picked.append({**m, "start": round(start, 2), "end": round(end, 2)})
        if len(picked) >= count:
            break
    return sorted(picked, key=lambda m: m["start"])


def fallback_moments(path: Path, total: float, count: int, seconds: int) -> list[dict]:
    """Without a transcript or Claude: the loudest moments, else evenly spaced cuts."""
    peaks = highlights.find_moments(highlights.loudness_series(path), top=count, cooldown=seconds)
    starts = [(max(0.0, p.at - seconds / 2), "loud moment") for p in peaks]
    if not starts:
        n = max(1, min(count, int(total // seconds)))
        starts = [(i * total / n, "evenly spaced cut") for i in range(n)]
    return clean_moments([{"start": s, "end": s + seconds, "score": 5, "why": why} for s, why in starts],
                         total, count, seconds)


def pick_moments(cfg: dict, up: dict) -> tuple[list[dict], bool]:
    """(moments, whether Claude chose them)."""
    path = Path(up["path"])
    total = tools.duration(path)
    count, seconds = int(up["count"]), int(up["seconds"])
    if total <= seconds:  # already short enough: use all of it
        return [{"start": 0.0, "end": total, "score": 7, "why": "the whole video"}], True
    model = config_mod.resolve(cfg, cfg["paths"]["whisper_model"])
    words: list = []
    if model.exists():
        try:
            words = captions.transcribe(path, model, 0.0, total)
        except Exception as exc:
            log.warning("upload %s: transcription failed: %s", up["id"], exc)
    if words:
        user = (f"Pick up to {count} moments, each 20 to {seconds} seconds long.\n"
                f"About the video: {up['note'] or '(not given)'}\n"
                f"Video length: {total:.0f} seconds\n"
                f"<transcript>\n{transcript_lines(words)}\n</transcript>")
        data, _ = ai.call_json(cfg, PICK_PROMPT, user, PICK_SCHEMA, purpose="upload-picks",
                               model=cfg["auto_approve"].get("model"), effort="medium")
        if data and (moments := clean_moments(data["moments"], total, count, seconds)):
            return moments, True
    return fallback_moments(path, total, count, seconds), False


def process(db: DB, cfg: dict, up: dict) -> int:
    """Pick the moments of one upload and queue them for rendering. Returns how many."""
    ai.set_channel(CHANNEL)
    moments, by_ai = pick_moments(cfg, up)
    if not moments:
        raise RuntimeError("no usable moments in this video")
    if not by_ai and up["mode"] == "auto":  # rough cuts never post without you
        db.update("uploads", up["id"], mode="approve",
                  error="AI couldn't pick the moments (no speech, or AI unavailable): approve these by hand")
    for m in moments:
        cid = pipeline.queue_clip(db, cfg, channel=CHANNEL, source=Path(up["path"]), start_s=m["start"],
                                  duration_s=round(m["end"] - m["start"], 2), score=m["score"])
        db.update("clips", cid, source_note=" | ".join(filter(None, [up["note"], m["why"]]))[:1500])
    return len(moments)


class UploadWorker(threading.Thread):
    def __init__(self, db: DB, cfg: dict, stop: threading.Event):
        super().__init__(daemon=True, name="uploads")
        self.db, self.cfg, self.stop_event = db, cfg, stop

    def run(self) -> None:
        self.db.execute("UPDATE uploads SET status = 'waiting' WHERE status = 'working'")  # interrupted
        while not self.stop_event.is_set():
            row = self.db.one("SELECT * FROM uploads WHERE status = 'waiting' ORDER BY id LIMIT 1")
            if not row:
                self.stop_event.wait(5)
                continue
            self.db.update("uploads", row["id"], status="working")
            try:
                n = process(self.db, self.cfg, dict(row))
                self.db.update("uploads", row["id"], status="done", clips=n)
            except Exception as exc:
                log.exception("upload %s failed", row["id"])
                Path(row["path"]).unlink(missing_ok=True)
                self.db.update("uploads", row["id"], status="failed", error=str(exc)[:500])
