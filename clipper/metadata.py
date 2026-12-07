"""Hooks, titles, captions and a spoiler/safety check for each clip, written by Claude.

This is the "originality layer": platforms demote plain re-uploads, so every
clip gets its own hook, captions and a suggested one-line take. Without an
API key it falls back to simple templates so the pipeline still runs.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field

from .ai import call_json

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """You write packaging for short vertical clips (TikTok, Reels, Shorts) cut from live Twitch streams of GTA 6 during its launch weeks. A human reviews everything you write before it is posted.

What you get: the streamer's credit line, the clip transcript (auto-generated, may contain errors), what chat was spamming at that moment, and the campaign rules for this clip, if any.

Write:
- hook: on-screen text for the first 3 seconds, at most 7 words. It must make a scrolling viewer stop, and it must be true to what happens in the clip. No clickbait that the clip doesn't pay off.
- title: at most 70 characters, for YouTube Shorts. Include "GTA 6".
- caption: 1-2 short lines for TikTok/Instagram, ending with a short question to the viewer about this moment that invites a comment (e.g. "would you have hit the brakes?"), then the credit line on its own line. If the campaign requires a disclosure (for example "#ad"), put it at the very start of the caption.
- hashtags: 3-5 tags without spaces, always including gta6. Include any tags the campaign requires.
- take: the page's own commentary, at most 80 characters, shown on screen for the rest of the clip after the hook, and first in the YouTube description. A reaction, opinion or bit of game context in your own voice that adds something; never a restatement of the hook or of what happens. Same clean-language rules as the hook: no swearing, no violence or crime words, no spoilers.
- spoiler_risk: "high" if the clip or your text reveals story events (mission outcomes, character deaths or betrayals, plot twists, the ending, or an isolated cutscene); "low" if it shows early story context; otherwise "none". Rockstar has spoiler footage taken down, and spoilers make viewers angry, so when unsure choose the higher level. Never put spoilers in the hook, title or caption.
- Keep the hook, title and caption clean: YouTube age-restricts Shorts whose text swears or frames the clip as violence or a real crime. No swear words, and none of kill, murder, rob, robbery, jumped, beat up, shoot, stab or similar; describe the funny game outcome instead (the plan failing fast, the unexpected thing that happened), never the crime or the violence. Write about what happens in THIS clip, in your own words.
- unsafe: true if the clip itself contains slurs, harassment of a real person, sexual content, or anything that breaks TikTok, Instagram or YouTube community guidelines.
- quality: 1-10, how likely a stranger who doesn't know this streamer watches to the end. An empty or meaningless transcript with weak chat signals scores low.
- why: one short sentence on what the moment is.

Keep the voice short, punchy and funny, never mean. Don't invent events that the transcript and chat don't support."""

UPLOAD_PROMPT = """You write packaging for short vertical clips (Reels, Shorts) cut from a longer video the page owner uploaded.

What you get: what the owner said about the video and why this moment was picked, and the clip transcript (auto-generated, may contain errors).

Write:
- hook: on-screen text for the first 3 seconds, at most 7 words. It must make a scrolling viewer stop and be true to the clip.
- title: at most 70 characters, for YouTube Shorts.
- caption: 1-2 short lines for Instagram, ending with a short question to the viewer that invites a comment.
- hashtags: 3-5 relevant tags without spaces.
- take: the page's own one-line commentary, at most 80 characters, shown on screen after the hook. It adds something; it never restates the hook.
- spoiler_risk: "none" unless the clip gives away the ending of a film, show or game.
- unsafe: true if the clip contains slurs, harassment of a real person, sexual content, or anything that breaks Instagram or YouTube community guidelines.
- quality: 1-10, how likely a stranger watches to the end.
- why: one short sentence on what the moment is.

Don't invent anything the transcript and the owner's note don't support."""

SCHEMA = {
    "type": "object",
    "properties": {
        "hook": {"type": "string"},
        "title": {"type": "string"},
        "caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "take": {"type": "string"},
        "spoiler_risk": {"type": "string", "enum": ["none", "low", "high"]},
        "unsafe": {"type": "boolean"},
        "quality": {"type": "integer"},
        "why": {"type": "string"},
    },
    "required": ["hook", "title", "caption", "hashtags", "take", "spoiler_risk", "unsafe", "quality", "why"],
    "additionalProperties": False,
}


@dataclass
class ClipMeta:
    hook: str
    title: str
    caption: str
    hashtags: list[str] = field(default_factory=list)
    take: str = ""
    spoiler_risk: str = "unknown"
    unsafe: bool = False
    quality: int = 0
    why: str = ""
    source: str = "template"
    ai_error: str = ""  # why Claude didn't write it (call_json's reason), when source is "template"

    def to_json(self) -> str:
        return json.dumps(asdict(self))


def _credit_line(channel_cfg: dict) -> str:
    credit = channel_cfg.get("credit") or f"twitch.tv/{channel_cfg.get('login', '')}"
    return f"Credit: {credit}"


def required_tags(channel_cfg: dict, campaign: dict | None) -> list[str]:
    """Hashtags the campaign or the channel's brief demands (without '#'), in order."""
    out: list[str] = []
    for t in list((campaign or {}).get("required_tags", [])) + list(channel_cfg.get("required_tags", [])):
        if t.startswith("#") and t[1:] and t[1:] not in out:
            out.append(t[1:])
    return out


QUESTIONS = ["Would you have done the same? 👇", "What would you have done here? 👇", "Rate this moment 1-10 👇",
             "Who else saw that coming? 👇", "Worst or best GTA 6 moment so far? 👇"]


def with_question(caption: str, clip_id: int) -> str:
    """Comments push a post further: a caption without a question gets one, just above the credit line."""
    if "?" in caption:
        return caption
    q = QUESTIONS[clip_id % len(QUESTIONS)]
    lines = caption.split("\n")
    at = next((i for i, l in enumerate(lines) if l.startswith("Credit:")), len(lines))
    return "\n".join(lines[:at] + [q] + lines[at:])


def enforce_caption(caption: str, channel_cfg: dict) -> str:
    """Append any text the brief says every caption must contain (e.g. the streamer's name)."""
    for text in channel_cfg.get("caption_must_include", []):
        if text and text not in caption:
            caption = f"{caption}\n{text}"
    return caption


def _merge_tags(required: list[str], others: list[str], limit: int = 6) -> list[str]:
    tags = list(required)
    for t in others:
        if t and t not in tags:
            tags.append(t)
    return tags[:max(limit, len(required))]


def template_meta(channel_cfg: dict, campaign: dict | None, top_terms: list[str], transcript: str) -> ClipMeta:
    name = channel_cfg.get("display_name") or channel_cfg.get("login", "streamer")
    terms = {t.lower() for t in top_terms}
    if terms & {"kekw", "lul", "lmao", "lmfao", "omegalul", "icant", "dead", "lol"}:
        hook = "Chat could not stop laughing"
    elif terms & {"wtf", "???", "no way", "noway", "holy", "omg"}:
        hook = "Nobody expected this"
    elif terms & {"clip", "w", "pog", "poggers", "insane"}:
        hook = "Chat said clip it instantly"
    else:
        hook = f"{name} in GTA 6"
    disclosure = (campaign or {}).get("disclosure", "")
    lines = [disclosure, f"{name} on GTA 6 launch week", _credit_line(channel_cfg)]
    tags = _merge_tags(required_tags(channel_cfg, campaign), ["gta6", "gtavi", "gaming"])
    return ClipMeta(
        hook=hook,
        title=f"{name} in GTA 6"[:70],
        caption=enforce_caption("\n".join(l for l in lines if l), channel_cfg),
        hashtags=tags,
        take="",
        spoiler_risk="unknown",
        quality=3 if transcript.strip() else 1,
        why="template (no ANTHROPIC_API_KEY)",
    )


def generate(
    cfg: dict,
    channel_cfg: dict,
    campaign: dict | None,
    transcript: str,
    top_terms: list[str],
    chat_sample: list[str],
    context: str = "",
) -> ClipMeta:
    ai = cfg["ai"]
    if channel_cfg.get("login") == "uploads":
        return _generate_upload(cfg, transcript, context)
    rules = "none (unpaid)"
    req = required_tags(channel_cfg, campaign)
    if campaign or req or channel_cfg.get("rules"):
        rules = json.dumps({
            "campaign": (campaign or {}).get("name", (campaign or {}).get("id", "")),
            "required_tags": ["#" + t for t in req],
            "caption_must_include": channel_cfg.get("caption_must_include", []),
            "disclosure": (campaign or {}).get("disclosure", ""),
            "notes": " ".join(filter(None, [(campaign or {}).get("notes", ""), channel_cfg.get("rules", "")])),
        })
    user = (
        f"Page: {ai.get('page_handle')} ({ai.get('niche')}). Voice: {ai.get('voice')}.\n"
        f"Streamer: {channel_cfg.get('display_name') or channel_cfg.get('login')}\n"
        f"Credit line (put it in the caption exactly): {_credit_line(channel_cfg)}\n"
        f"Campaign rules: {rules}\n"
        f"Chat was spamming: {', '.join(top_terms) or 'n/a'}\n"
        f"{('How this moment was found: ' + context + chr(10)) if context else ''}"
        f"Sample chat lines: {json.dumps(chat_sample[:10])}\n"
        f"Transcript:\n<transcript>\n{transcript.strip() or '(no speech detected)'}\n</transcript>"
    )
    data, model = call_json(cfg, SYSTEM_PROMPT, user, SCHEMA, purpose="packaging",
                            thinking=cfg["ai"].get("thinking", "off"))
    if data is None:
        meta = template_meta(channel_cfg, campaign, top_terms, transcript)
        meta.ai_error = model
        if model == "refusal":
            meta.unsafe = True
            meta.why = "model declined to write copy for this clip; review manually"
        return meta

    caption = data["caption"]
    credit = _credit_line(channel_cfg)
    if credit not in caption:
        caption = f"{caption}\n{credit}"
    disclosure = (campaign or {}).get("disclosure", "")
    if disclosure and disclosure not in caption:
        caption = f"{disclosure} {caption}"
    caption = enforce_caption(caption, channel_cfg)
    tags = _merge_tags(req, [t.lstrip("#").replace(" ", "") for t in data["hashtags"] if t.strip()])
    return ClipMeta(
        hook=data["hook"][:60],
        title=data["title"][:100],
        caption=caption,
        hashtags=tags,
        take=data["take"],
        spoiler_risk=data["spoiler_risk"],
        unsafe=bool(data["unsafe"]),
        quality=max(0, min(10, int(data["quality"]))),
        why=data["why"],
        source=model,
    )


def _generate_upload(cfg: dict, transcript: str, context: str) -> ClipMeta:
    user = (f"About the video and moment: {context or '(not given)'}\n"
            f"Transcript:\n<transcript>\n{transcript.strip() or '(no speech detected)'}\n</transcript>")
    data, model = call_json(cfg, UPLOAD_PROMPT, user, SCHEMA, purpose="packaging",
                            thinking=cfg["ai"].get("thinking", "off"))
    if data is None:  # held for you: filler never posts
        return ClipMeta(hook="Watch this", title="Watch this", caption="Watch till the end", hashtags=["shorts"],
                        unsafe=model == "refusal", quality=3, why="template (AI unavailable)", ai_error=model)
    return ClipMeta(
        hook=data["hook"][:60], title=data["title"][:100], caption=data["caption"],
        hashtags=[t.lstrip("#").replace(" ", "") for t in data["hashtags"] if t.strip()][:6],
        take=data["take"], spoiler_risk=data["spoiler_risk"], unsafe=bool(data["unsafe"]),
        quality=max(0, min(10, int(data["quality"]))), why=data["why"], source=model)
