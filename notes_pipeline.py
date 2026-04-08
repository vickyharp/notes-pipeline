#!/usr/bin/env python3
"""
notes_pipeline.py

Batch job (not a filesystem watcher): processes whatever audio files sit in
``<Drive>/Notes/_pipeline/Recordings/`` and whatever text transcripts sit in
``<Drive>/Notes/_pipeline/Transcripts/`` when the script runs (for example every
30 minutes via launchd). Only files in those directories themselves are picked up;
subfolders (Processed/) are ignored.

For each audio recording:

  1. **Whisper (large-v3, CPU, int8)** — Full transcription; model is loaded once
     and reused if multiple files run in the same invocation.
  2. **Claude (slug prompt)** — Proposes a URL-safe filename stem from the first
     ~2000 characters of the transcript plus today's date context.
  3. **Slug allocation** — If that stem would collide with an existing Inbox note,
     Meetings note, transcript, or processed audio, append ``-2``, ``-3``, …
  4. **Claude (note prompt + optional proper nouns + roster + vault index)** — Rewrites
     the full transcript into polished markdown; optional ``_pipeline/proper_nouns.md``
     in the vault for technical terms; ``People/roster.md`` for names and disambiguation;
     Topics/ and Customers/ are scanned to inject a live index of known topics so Claude
     can emit [[wikilinks]] for concepts it recognises.
  5. **Write** — Raw transcript under ``_pipeline/Transcripts/``, cleaned note under
     ``Inbox/`` (manual triage before moving to ``Meetings/``).
  6. **Archive** — Audio moved to ``Recordings/Processed/``; transcript copied to
     ``Transcripts/Processed/`` and removed from the active Transcripts folder.

For each pre-existing text transcript (e.g. a Zoom transcript pasted as .txt):

  Steps 1 (Whisper) and 5 (write transcript) are skipped. The .txt file is read
  directly, then steps 2-4 and 6 run as normal. The original .txt is archived to
  ``Transcripts/Processed/`` under the generated slug.

  To use: paste or save a plain-text transcript as a .txt file in
  ``_pipeline/Transcripts/`` (top level only, not in Processed/).
  The pipeline will pick it up on the next run (or when run manually).

Configuration: ``NOTES_PIPELINE_DRIVE_ROOT`` (absolute path to the Drive ``Notes``
folder) is **required** — set it in ``.env`` beside this script (see ``.env.example``).
Secrets and optional overrides also live in ``.env`` (``ANTHROPIC_API_KEY``, etc.).

Run manually: ``.venv/bin/python3 notes_pipeline.py``
"""

import anthropic
import os
import re
import shutil
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import Optional
from faster_whisper import WhisperModel

# ---------------------------------------------------------------------------
# Load .env
# ---------------------------------------------------------------------------
# Simple KEY=value parser (no shell quoting rules). Uses setdefault so values
# already set in the environment (e.g. launchd, CI) win over .env.

def load_env():
    """Populate os.environ from .env next to this script if the file exists."""
    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())

load_env()

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
# Paths are resolved at import time so the rest of the module uses one consistent
# DRIVE_ROOT. Set NOTES_PIPELINE_DRIVE_ROOT in .env (absolute path to Notes vault).

def _drive_root() -> Path:
    """Notes vault root from NOTES_PIPELINE_DRIVE_ROOT (required)."""
    raw = os.environ.get("NOTES_PIPELINE_DRIVE_ROOT", "").strip()
    if not raw:
        print(
            "ERROR: NOTES_PIPELINE_DRIVE_ROOT is not set.\n"
            "Add it to .env beside this script (see .env.example): the absolute path "
            'to your synced "Notes" folder (vault root).',
            file=sys.stderr,
        )
        sys.exit(1)
    return Path(raw).expanduser().resolve()


DRIVE_ROOT = _drive_root()

# _pipeline: ingest (Recordings + Transcripts), working area, and Processed archives.
PIPELINE_DIR    = DRIVE_ROOT / "_pipeline"
RECORDINGS_DIR  = PIPELINE_DIR / "Recordings"   # Drop new audio here (top level only).
TRANSCRIPTS_DIR = PIPELINE_DIR / "Transcripts"  # Drop pre-existing .txt here, or Whisper writes here.
INBOX_DIR       = DRIVE_ROOT / "Inbox"           # Pipeline output; triage before Meetings/.
MEETINGS_DIR    = DRIVE_ROOT / "Meetings"        # Checked for slug collisions only.
TOPICS_DIR      = DRIVE_ROOT / "Topics"          # Scanned for vault index injection.
CUSTOMERS_DIR   = DRIVE_ROOT / "Customers"       # Scanned for vault index injection.
PROCESSED_AUDIO = RECORDINGS_DIR / "Processed"
PROCESSED_TX    = TRANSCRIPTS_DIR / "Processed"

AUDIO_EXTENSIONS   = {".m4a", ".mp4", ".mp3", ".wav", ".ogg"}
WHISPER_MODEL_SIZE = "large-v3"  # Downloaded/cached by faster-whisper on first use.
CLAUDE_MODEL       = "claude-sonnet-4-20250514"

_PROMPTS_DIR = Path(__file__).parent / "prompts"  # slug.txt, note.txt in repo.
# Technical proper nouns for note cleanup — optional; lives in the vault (not the repo).
_PROPER_NOUNS_PATH = PIPELINE_DIR / "proper_nouns.md"

# Roster lives in the vault (People/roster.md), not in the pipeline repo, so it is never
# source controlled. Falls back to context/roster.md for backward compatibility.
_VAULT_ROSTER_PATH  = DRIVE_ROOT / "People" / "roster.md"
_LEGACY_ROSTER_PATH = Path(__file__).parent / "context" / "roster.md"
ROSTER_PATH = _VAULT_ROSTER_PATH if _VAULT_ROSTER_PATH.exists() else _LEGACY_ROSTER_PATH


def _load_prompt(name: str) -> str:
    path = _PROMPTS_DIR / name
    if not path.is_file():
        raise FileNotFoundError(f"Missing prompt file: {path}")
    return path.read_text(encoding="utf-8")


# Slug prompt must include {today} for get_slug(); note prompt is the system prompt for cleanup.
SLUG_PROMPT = _load_prompt("slug.txt")
NOTE_PROMPT = _load_prompt("note.txt")


# ---------------------------------------------------------------------------
# Vault index
# ---------------------------------------------------------------------------

def _extract_frontmatter_value(text: str, key: str) -> str:
    """Return the value of a frontmatter key, or '' if not found.

    Handles both scalar (title: Foo) and list (tags: [a, b]) values; returns
    the raw string after the colon, stripped of whitespace and brackets.
    """
    match = re.search(rf"^{key}:\s*(.+)$", text, re.MULTILINE)
    if not match:
        return ""
    return match.group(1).strip().strip("[]")


def build_vault_index() -> str:
    """Scan Topics/ and Customers/ and return a formatted index string for prompt injection.

    Each entry is one line:  slug (Title, alias1, alias2)
    - slug: the filename without .md — this is the wikilink target
    - Title: from the 'title' frontmatter field, if present
    - aliases: from the 'aliases' frontmatter field, if present (comma-separated list)

    If neither Topics/ nor Customers/ exist yet, returns an empty string silently.
    """
    entries = []

    for folder in [TOPICS_DIR, CUSTOMERS_DIR]:
        if not folder.exists():
            continue
        for md_file in sorted(folder.glob("*.md")):
            slug = md_file.stem
            try:
                text = md_file.read_text(encoding="utf-8")
            except OSError:
                continue

            # Extract title and aliases from frontmatter (between first --- pair).
            fm_match = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
            fm_text = fm_match.group(1) if fm_match else ""

            title   = _extract_frontmatter_value(fm_text, "title")
            aliases = _extract_frontmatter_value(fm_text, "aliases")

            # Build label: slug (Title, alias1, alias2) — omit empty parts.
            parts = [p.strip() for p in [title, aliases] if p.strip()]
            label = f"{slug} ({', '.join(parts)})" if parts else slug
            entries.append(f"- {label}")

    if not entries:
        return ""

    lines = [
        "VAULT TOPICS AND CUSTOMERS (for wikilink injection — use exact slugs):",
        *entries,
    ]
    return "\n".join(lines)


def note_system_prompt() -> str:
    """Return the note cleanup system prompt, appended with roster and vault index.

    Append order:
      1. Base NOTE_PROMPT (instructions + output format)
      2. Optional NOTES_PIPELINE_NOTETAKER_LINE from .env (who usually takes notes)
      3. Optional ``_pipeline/proper_nouns.md`` in the vault — technical terms, spelling
      4. Roster (People/roster.md) — names, titles, disambiguation
      5. Vault index (Topics/ + Customers/) — known slugs for wikilink injection

    Each section is skipped silently if its source is missing or empty.
    """
    text = NOTE_PROMPT

    notetaker = os.environ.get("NOTES_PIPELINE_NOTETAKER_LINE", "").strip()
    if notetaker:
        text += (
            "\n\n---\n\n"
            "NOTETAKER (use when filling **Attendees** if the transcript implies you):\n"
            f"{notetaker}\n"
        )

    # Local proper nouns (not source controlled)
    if _PROPER_NOUNS_PATH.is_file():
        pn = _PROPER_NOUNS_PATH.read_text(encoding="utf-8").strip()
        if pn:
            text += (
                "\n\n---\n\n"
                "KNOWN PROPER NOUNS AND TERMS (apply correct spelling and capitalization):\n\n"
                + pn
            )

    # Roster
    if ROSTER_PATH.is_file():
        extra = ROSTER_PATH.read_text(encoding="utf-8").strip()
        if extra:
            text += (
                "\n\n---\n\n"
                "ROSTER AND DISAMBIGUATION (use for spelling, titles, and resolving ambiguous names):\n\n"
                + extra
            )

    # Vault index
    index = build_vault_index()
    if index:
        text += "\n\n---\n\n" + index

    return text


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def ensure_dirs():
    """Create expected vault folders if missing so writes and moves do not fail."""
    for d in [RECORDINGS_DIR, TRANSCRIPTS_DIR, INBOX_DIR, MEETINGS_DIR,
              PROCESSED_AUDIO, PROCESSED_TX]:
        d.mkdir(parents=True, exist_ok=True)


def find_unprocessed_audio():
    """Return audio files directly in RECORDINGS_DIR (not in subdirs).

    Files already moved to Processed/ are not in this listing; nested folders are
    skipped so only top-level drops are processed.
    """
    return [
        f for f in RECORDINGS_DIR.iterdir()
        if f.is_file() and f.suffix.lower() in AUDIO_EXTENSIONS
    ]


def find_unprocessed_transcripts():
    """Return .txt files directly in TRANSCRIPTS_DIR (not in subdirs).

    These are pre-existing transcripts dropped here manually (e.g. Zoom transcripts)
    rather than Whisper output, which is written and immediately archived in the same
    run. Top-level .txt files are always externally dropped; Processed/ is excluded.
    """
    return [
        f for f in TRANSCRIPTS_DIR.iterdir()
        if f.is_file() and f.suffix.lower() == ".txt"
    ]


# ---------------------------------------------------------------------------
# Whisper
# ---------------------------------------------------------------------------
# Single process-global model: first transcription pays load cost; subsequent
# files in the same run reuse it.

_whisper_model = None

def get_whisper_model():
    """Lazily load faster-whisper once (CPU, int8) and return the shared instance."""
    global _whisper_model
    if _whisper_model is None:
        print(f"  Loading Whisper model ({WHISPER_MODEL_SIZE})...", flush=True)
        _whisper_model = WhisperModel(WHISPER_MODEL_SIZE, device="cpu", compute_type="int8")
        print("  Whisper model ready.", flush=True)
    return _whisper_model


def transcribe(audio_path: Path) -> str:
    model = get_whisper_model()
    # Log bars only when stderr is a TTY so launchd logs stay clean.
    show_whisper_progress = sys.stderr.isatty()
    print(f"  Transcribing {audio_path.name} (Whisper)...", flush=True)
    t0 = time.perf_counter()
    # faster-whisper's mel/STFT path can emit NumPy RuntimeWarnings (divide by zero,
    # overflow in matmul) on near-silent frames; output is still usable.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        segments, info = model.transcribe(
            str(audio_path),
            beam_size=5,
            log_progress=show_whisper_progress,
        )
    elapsed = time.perf_counter() - t0
    print(
        f"  Language: {info.language} ({info.language_probability:.0%}), "
        f"{elapsed:.1f}s elapsed",
        flush=True,
    )
    # Join segment texts with newlines (Whisper may split on pauses/chunks).
    lines = [s.text.strip() for s in segments if s.text.strip()]
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------

def get_slug(client, transcript: str) -> str:
    """Ask Claude for a short filename stem; sanitize to [a-z0-9-] only.

    Only the first 2000 characters of the transcript are sent to keep the slug
    call small and biased toward the opening topic.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=64,
        messages=[{
            "role": "user",
            "content": SLUG_PROMPT.format(today=today) + "\n\nTranscript:\n" + transcript[:2000]
        }]
    )
    slug = response.content[0].text.strip()
    slug = re.sub(r"[^a-z0-9\-]", "", slug.lower())
    return slug


def allocate_slug(base_slug: str) -> str:
    """Return a unique stem: base_slug, or base_slug-2, base_slug-3, …

    Conflicts are detected across Inbox, Meetings, active and processed transcripts,
    and processed audio filenames so a new run never overwrites existing artifacts.
    """
    base = (base_slug or "").strip()
    base = re.sub(r"[^a-z0-9\-]", "", base.lower())
    if not base:
        base = datetime.now().strftime("%Y-%m-%d") + "-note"
    slug = base
    n = 2
    while _slug_paths_conflict(slug):
        slug = f"{base}-{n}"
        n += 1
    return slug


def _slug_paths_conflict(slug: str) -> bool:
    # Inbox + Meetings: avoid duplicate note titles; transcripts + Processed: avoid clobbering archives.
    if (INBOX_DIR / f"{slug}.md").exists():
        return True
    if (MEETINGS_DIR / f"{slug}.md").exists():
        return True
    if (TRANSCRIPTS_DIR / f"{slug}.txt").exists():
        return True
    if (PROCESSED_TX / f"{slug}.txt").exists():
        return True
    for ext in AUDIO_EXTENSIONS:
        if (PROCESSED_AUDIO / f"{slug}{ext}").exists():
            return True
    return False


def cleanup_note(client, transcript: str) -> str:
    """Rewrite the raw transcript into markdown using NOTE_PROMPT + roster + vault index."""
    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=16384,
        system=note_system_prompt(),
        messages=[{
            "role": "user",
            "content": f"Please clean up this transcript into a polished note:\n\n{transcript}"
        }]
    )
    return response.content[0].text

# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def process_audio_file(audio_path: Path, client: anthropic.Anthropic):
    """Transcribe an audio file with Whisper, then run the full note pipeline.

    On empty transcript, exit early without moving the file so it can be retried
    or removed manually. After success, the recording only exists under Processed/.
    """
    print(f"\nProcessing audio: {audio_path.name}", flush=True)

    # 1. Transcribe — full audio to plain text (Whisper).
    transcript = transcribe(audio_path)
    if not transcript.strip():
        print("  Warning: empty transcript, skipping.", flush=True)
        return

    # 2-5. Shared note pipeline (slug → cleanup → write).
    slug = _run_note_pipeline(client, transcript)
    if not slug:
        return

    # 6. Archive audio — rename to slug + original extension under Processed/.
    dest_audio = PROCESSED_AUDIO / f"{slug}{audio_path.suffix}"
    shutil.move(str(audio_path), str(dest_audio))
    print(f"  Audio moved to Processed/{dest_audio.name}", flush=True)

    # 7. Archive transcript — copy to Transcripts/Processed/, remove from active Transcripts/.
    _archive_transcript(slug)

    print(f"  Done: {slug}", flush=True)


def process_transcript_file(tx_path: Path, client: anthropic.Anthropic):
    """Process a pre-existing .txt transcript, skipping Whisper entirely.

    The .txt file is read directly from Transcripts/ (where it was dropped manually),
    then runs through the same slug → cleanup → write pipeline as audio. The original
    .txt is archived to Transcripts/Processed/ under the generated slug.

    This handles Zoom transcripts, pasted text, or any other pre-existing transcript.
    """
    print(f"\nProcessing transcript: {tx_path.name}", flush=True)

    transcript = tx_path.read_text(encoding="utf-8").strip()
    if not transcript:
        print("  Warning: empty transcript, skipping.", flush=True)
        return

    # Rename the drop-in file to its slug after we generate it, then archive normally.
    slug = _run_note_pipeline(client, transcript)
    if not slug:
        return

    # The drop-in file may have any name; move it to the slug name then archive.
    slug_tx_path = TRANSCRIPTS_DIR / f"{slug}.txt"
    if tx_path != slug_tx_path:
        shutil.move(str(tx_path), str(slug_tx_path))

    _archive_transcript(slug)

    print(f"  Done: {slug}", flush=True)


def _run_note_pipeline(client: anthropic.Anthropic, transcript: str) -> Optional[str]:
    """Shared steps 2-5: slug → note cleanup → write transcript + Inbox note.

    Returns the allocated slug on success, or None if something went wrong.
    Called by both process_audio_file and process_transcript_file.
    """
    # 2. Slug — Claude proposes a stem; allocate_slug ensures no on-disk collision.
    print("  Generating filename slug (Claude)...", flush=True)
    t_slug = time.perf_counter()
    slug = allocate_slug(get_slug(client, transcript))
    print(f"  Slug: {slug} ({time.perf_counter() - t_slug:.1f}s)", flush=True)

    # 3. Note — second Claude call with full transcript (not truncated).
    print("  Cleaning transcript into note (Claude)...", flush=True)
    t_note = time.perf_counter()
    note = cleanup_note(client, transcript)
    print(f"  Claude finished note ({time.perf_counter() - t_note:.1f}s)", flush=True)

    # 4. Persist raw transcript.
    tx_path = TRANSCRIPTS_DIR / f"{slug}.txt"
    tx_path.write_text(transcript, encoding="utf-8")
    print(f"  Transcript saved: {tx_path.name}", flush=True)

    # 5. Write note to Inbox.
    note_path = INBOX_DIR / f"{slug}.md"
    note_path.write_text(note, encoding="utf-8")
    print(f"  Note saved to Inbox: {note_path.name}", flush=True)

    return slug


def _archive_transcript(slug: str):
    """Copy Transcripts/<slug>.txt to Transcripts/Processed/ and remove the original."""
    tx_path = TRANSCRIPTS_DIR / f"{slug}.txt"
    processed_tx_path = PROCESSED_TX / f"{slug}.txt"
    shutil.copy(str(tx_path), str(processed_tx_path))
    tx_path.unlink()
    print(f"  Transcript archived to Processed/{processed_tx_path.name}", flush=True)


def main():
    """Entry point: validate vault, ensure dirs, process transcripts then recordings.

    Transcripts (pre-existing .txt drops) are processed before audio so that any
    slug written by a transcript run is visible to the collision check when audio
    runs immediately after.

    Fail fast if DRIVE_ROOT is missing (misconfigured path or Drive not synced).
    Per-file errors are logged; one failure does not stop remaining files.
    """
    print(f"Notes pipeline starting - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    if not DRIVE_ROOT.exists():
        print(
            f"ERROR: Google Drive Notes folder not found:\n  {DRIVE_ROOT}\n"
            "Set NOTES_PIPELINE_DRIVE_ROOT in .env to the absolute path of your "
            "Drive \"Notes\" folder, or create/sync that folder.",
            file=sys.stderr,
        )
        sys.exit(1)
    ensure_dirs()

    transcript_files = find_unprocessed_transcripts()
    audio_files      = find_unprocessed_audio()

    if not transcript_files and not audio_files:
        print("No new recordings or transcripts found.", flush=True)
        return

    client = anthropic.Anthropic()

    if transcript_files:
        print(f"Found {len(transcript_files)} transcript(s) to process.", flush=True)
        for tx_path in sorted(transcript_files):
            try:
                process_transcript_file(tx_path, client)
            except Exception as e:
                print(f"  ERROR processing {tx_path.name}: {e}", file=sys.stderr)

    if audio_files:
        print(f"Found {len(audio_files)} audio file(s) to process.", flush=True)
        for audio_path in sorted(audio_files):
            try:
                process_audio_file(audio_path, client)
            except Exception as e:
                print(f"  ERROR processing {audio_path.name}: {e}", file=sys.stderr)

    print(f"\nPipeline complete - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)


if __name__ == "__main__":
    main()
