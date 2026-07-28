"""Transcript normalization shared by every transcript-reading skill in the pack.

A meeting transcript arrives in one of three shapes and none of them agree:

* **Graph** — what ``workiq_get_meeting_transcript`` returns with
  ``format="segments"``: a list of objects carrying a speaker, some text, and
  relative offsets. The speaker may be nested under ``from.user.displayName``,
  and when tenant policy blocks speaker names it is absent entirely.
* **VTT** — what the Teams transcript download gives you: cue blocks with a
  ``00:00:01.000 --> 00:00:05.000`` timing line and either a ``<v Name>`` tag
  or a bare ``Name: text`` line.
* **Plain text** — what a human pastes: ``Name: text``, one turn per line,
  sometimes with no names at all.

Every engine that reads a transcript reads it through here, so a detector can
never be right about one shape and silently wrong about another.

**Attribution is not assumed.** If the tenant stripped speaker names, that is a
fact about the evidence, not a gap to fill with a guess. ``Transcript.attributed``
is False and the engines say so in their output rather than inventing speakers.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .io import EvidenceError, read_text

__all__ = [
    "Utterance",
    "Transcript",
    "load_transcript",
    "parse_transcript",
    "parse_graph_segments",
    "parse_vtt",
    "parse_speaker_text",
    "iter_sentences",
    "normalize_speaker",
]

SPEAKER_KEYS = ("speaker", "speakerDisplayName", "displayName", "name", "author", "who")
TEXT_KEYS = ("text", "content", "message", "utterance", "body", "spokenText")
START_KEYS = ("startSeconds", "start_seconds", "offsetSeconds", "start", "startTime", "offset", "timestamp")
END_KEYS = ("endSeconds", "end_seconds", "end", "endTime")
COLLECTION_KEYS = ("segments", "utterances", "entries", "transcript", "lines", "items", "value")

# "Alex Chen: we should ship on Friday" — a leading name, then a colon. Bounded so a
# sentence containing a colon mid-clause is not mistaken for a speaker label.
_SPEAKER_LINE = re.compile(r"^\s*(?P<speaker>[^:\n]{1,60}?)\s*:\s+(?P<text>\S.*)$")
_VTT_CUE_TIME = re.compile(r"(?P<start>[\d:.]+)\s*-->\s*(?P<end>[\d:.]+)")
_VTT_VOICE = re.compile(r"<v\s+(?P<speaker>[^>]+)>(?P<text>.*?)(?:</v>)?\s*$", re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_ISO_DURATION = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
# "0:03:12 Alex Chen: ..." and "[00:03:12] Alex Chen: ..." — some exporters prefix each
# turn with a clock. Without stripping it the colon in the timestamp swallows the
# speaker label and every turn lands unattributed.
_LEADING_TIME = re.compile(r"^\s*[\[(]?(?P<clock>\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?)[\])]?\s+(?=\S)")

# Labels a transcript uses when it knows a turn happened but not who took it.
_ANONYMOUS = frozenset({"", "unknown", "unknown speaker", "speaker", "unidentified", "n/a", "none", "-", "--"})


def normalize_speaker(value: Any) -> str | None:
    """Collapse a speaker value to a display name, or None when unattributed.

    Accepts a bare string or Graph's nested identity object. Placeholder labels
    such as ``"Unknown Speaker"`` normalize to None so downstream counts never
    treat "we don't know" as a participant.
    """
    if isinstance(value, dict):
        for key in ("user", "identity", "speaker", "from", "application", "device"):
            nested = value.get(key)
            if isinstance(nested, dict):
                found = normalize_speaker(nested)
                if found:
                    return found
        for key in SPEAKER_KEYS:
            if isinstance(value.get(key), str):
                found = normalize_speaker(value[key])
                if found:
                    return found
        return None
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.replace("\u200b", "").split())
    if cleaned.lower().strip(" .") in _ANONYMOUS:
        return None
    return cleaned or None


def _to_seconds(value: Any) -> float | None:
    """Parse an offset expressed as seconds, ``HH:MM:SS.mmm``, or ISO 8601 duration."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value >= 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    match = _ISO_DURATION.match(text)
    if match and any(match.groupdict().values()):
        parts = {k: float(v) for k, v in match.groupdict().items() if v is not None}
        return (parts.get("days", 0.0) * 86400 + parts.get("hours", 0.0) * 3600
                + parts.get("minutes", 0.0) * 60 + parts.get("seconds", 0.0))

    if ":" in text:
        chunks = text.split(":")
        if len(chunks) > 3:
            return None
        total = 0.0
        for chunk in chunks:
            try:
                total = total * 60 + float(chunk.replace(",", "."))
            except ValueError:
                return None
        return total

    try:
        seconds = float(text)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(_TAG.sub(" ", value).split())


def iter_sentences(text: str) -> Iterator[str]:
    """Split an utterance into sentences. Crude on purpose — speech lacks punctuation."""
    for piece in _SENTENCE_SPLIT.split(text or ""):
        cleaned = piece.strip()
        if cleaned:
            yield cleaned


@dataclass(frozen=True, slots=True)
class Utterance:
    """One turn. ``speaker`` is None when the transcript did not attribute it."""

    index: int
    text: str
    speaker: str | None = None
    start: float | None = None
    end: float | None = None

    @property
    def duration(self) -> float | None:
        if self.start is None or self.end is None or self.end < self.start:
            return None
        return self.end - self.start

    @property
    def words(self) -> int:
        return len(self.text.split())

    def to_dict(self) -> dict[str, Any]:
        return {
            "duration": self.duration,
            "end": self.end,
            "index": self.index,
            "speaker": self.speaker,
            "start": self.start,
            "text": self.text,
            "words": self.words,
        }


@dataclass
class Transcript:
    """A normalized transcript plus honest metadata about what it does and doesn't carry."""

    utterances: list[Utterance] = field(default_factory=list)
    source_format: str = "unknown"
    title: str = ""

    def __len__(self) -> int:
        return len(self.utterances)

    def __iter__(self) -> Iterator[Utterance]:
        return iter(self.utterances)

    @property
    def speakers(self) -> tuple[str, ...]:
        """Distinct attributed speakers, ordered by first appearance."""
        seen: list[str] = []
        for utterance in self.utterances:
            if utterance.speaker and utterance.speaker not in seen:
                seen.append(utterance.speaker)
        return tuple(seen)

    @property
    def attributed(self) -> bool:
        """True when at least one turn carries a speaker."""
        return any(u.speaker for u in self.utterances)

    @property
    def fully_attributed(self) -> bool:
        return bool(self.utterances) and all(u.speaker for u in self.utterances)

    @property
    def timed(self) -> bool:
        return any(u.start is not None for u in self.utterances)

    @property
    def unattributed_turns(self) -> int:
        return sum(1 for u in self.utterances if not u.speaker)

    @property
    def total_words(self) -> int:
        return sum(u.words for u in self.utterances)

    @property
    def duration(self) -> float | None:
        """Wall-clock span from the first start to the last end, when timed."""
        starts = [u.start for u in self.utterances if u.start is not None]
        ends = [u.end for u in self.utterances if u.end is not None]
        if not starts:
            return None
        last = max(ends) if ends else max(starts)
        return max(last - min(starts), 0.0)

    def speaking_seconds(self) -> dict[str, float]:
        """Attributed speaking time per speaker. Empty when the transcript is untimed."""
        totals: dict[str, float] = {}
        for utterance in self.utterances:
            span = utterance.duration
            if utterance.speaker and span is not None:
                totals[utterance.speaker] = totals.get(utterance.speaker, 0.0) + span
        return totals

    def word_counts(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for utterance in self.utterances:
            if utterance.speaker:
                totals[utterance.speaker] = totals.get(utterance.speaker, 0) + utterance.words
        return totals

    def turn_counts(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for utterance in self.utterances:
            if utterance.speaker:
                totals[utterance.speaker] = totals.get(utterance.speaker, 0) + 1
        return totals

    def text(self) -> str:
        return "\n".join(u.text for u in self.utterances)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attributed": self.attributed,
            "duration": self.duration,
            "source_format": self.source_format,
            "speakers": list(self.speakers),
            "timed": self.timed,
            "title": self.title,
            "turns": len(self.utterances),
            "unattributed_turns": self.unattributed_turns,
            "words": self.total_words,
        }


def _build(rows: list[dict[str, Any]], source_format: str, title: str = "") -> Transcript:
    utterances: list[Utterance] = []
    for row in rows:
        text = _clean_text(row.get("text"))
        if not text:
            continue
        utterances.append(
            Utterance(
                index=len(utterances),
                text=text,
                speaker=row.get("speaker"),
                start=row.get("start"),
                end=row.get("end"),
            )
        )
    return Transcript(utterances=utterances, source_format=source_format, title=title)


def _first(record: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in record and record[key] not in (None, ""):
            return record[key]
    return None


def parse_graph_segments(payload: Any) -> Transcript:
    """Normalize the JSON shape ``workiq_get_meeting_transcript`` returns."""
    title = ""
    if isinstance(payload, dict):
        title = str(payload.get("subject") or payload.get("title") or "")
        for key in COLLECTION_KEYS:
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            raise EvidenceError(
                "transcript JSON has no segment list; expected one of: " + ", ".join(COLLECTION_KEYS)
            )
    if not isinstance(payload, list):
        raise EvidenceError("transcript JSON must be a list of segments or an object containing one")

    rows: list[dict[str, Any]] = []
    for item in payload:
        if isinstance(item, str):
            rows.append({"text": item, "speaker": None, "start": None, "end": None})
            continue
        if not isinstance(item, dict):
            raise EvidenceError("each transcript segment must be an object or a string")
        speaker = normalize_speaker(_first(item, SPEAKER_KEYS)) or normalize_speaker(item.get("from"))
        start = _to_seconds(_first(item, START_KEYS))
        end = _to_seconds(_first(item, END_KEYS))
        if end is None:
            span = _to_seconds(item.get("duration") or item.get("durationSeconds"))
            if span is not None and start is not None:
                end = start + span
        rows.append({"text": _first(item, TEXT_KEYS), "speaker": speaker, "start": start, "end": end})
    return _build(rows, "graph", title)


def parse_vtt(text: str) -> Transcript:
    """Normalize a WebVTT transcript, honoring ``<v Speaker>`` voice tags."""
    rows: list[dict[str, Any]] = []
    start = end = None
    buffer: list[str] = []
    speaker: str | None = None

    def flush() -> None:
        nonlocal start, end, buffer, speaker
        if buffer:
            rows.append({"text": " ".join(buffer), "speaker": speaker, "start": start, "end": end})
        buffer, speaker = [], None

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            flush()
            start = end = None
            continue
        if line.upper().startswith("WEBVTT") or line.upper().startswith("NOTE"):
            continue
        timing = _VTT_CUE_TIME.search(line)
        if timing:
            flush()
            start = _to_seconds(timing.group("start"))
            end = _to_seconds(timing.group("end"))
            continue
        # A bare cue identifier (a number or GUID) on its own line carries no content.
        if not buffer and speaker is None and re.fullmatch(r"[0-9a-fA-F-]{1,64}", line) and start is None:
            continue
        voice = _VTT_VOICE.match(line)
        if voice:
            speaker = normalize_speaker(voice.group("speaker"))
            content = _clean_text(voice.group("text"))
            if content:
                buffer.append(content)
            continue
        labeled = _SPEAKER_LINE.match(line)
        if labeled and not buffer:
            speaker = normalize_speaker(labeled.group("speaker"))
            buffer.append(_clean_text(labeled.group("text")))
            continue
        buffer.append(_clean_text(line))
    flush()
    return _build(rows, "vtt")


def parse_speaker_text(text: str) -> Transcript:
    """Normalize plain ``Speaker: text`` lines, merging a speaker's wrapped lines.

    A leading clock prefix is stripped and kept as the turn's start offset.
    """
    rows: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        start = None
        clock = _LEADING_TIME.match(line)
        if clock:
            start = _to_seconds(clock.group("clock"))
            line = line[clock.end():]
        match = _SPEAKER_LINE.match(line)
        if match:
            rows.append({
                "text": _clean_text(match.group("text")),
                "speaker": normalize_speaker(match.group("speaker")),
                "start": start,
                "end": None,
            })
        elif rows:
            rows[-1]["text"] = f"{rows[-1]['text']} {_clean_text(line)}".strip()
        else:
            rows.append({"text": _clean_text(line), "speaker": None, "start": start, "end": None})
    return _build(rows, "text")


def parse_transcript(raw: str) -> Transcript:
    """Sniff the format of a transcript string and normalize it."""
    stripped = raw.lstrip()
    if not stripped.strip():
        raise EvidenceError("transcript is empty")
    if stripped[:1] in "[{":
        try:
            return parse_graph_segments(json.loads(stripped))
        except json.JSONDecodeError as exc:
            raise EvidenceError(f"invalid transcript JSON: {exc}") from exc
    if stripped.upper().startswith("WEBVTT") or _VTT_CUE_TIME.search(stripped[:2000]):
        return parse_vtt(raw)
    return parse_speaker_text(raw)


def load_transcript(path: str | Path) -> Transcript:
    """Read and normalize a transcript file of any supported shape."""
    p = Path(path)
    if not p.is_file():
        raise EvidenceError(f"no such transcript file: {p}")
    transcript = parse_transcript(read_text(p))
    if not transcript.utterances:
        raise EvidenceError(f"no utterances found in {p}")
    if not transcript.title:
        transcript.title = p.stem
    return transcript
