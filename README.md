# notes-pipeline

A personal automation tool that converts voice recordings and text transcripts into clean, structured Obsidian-compatible markdown notes using [Whisper](https://github.com/openai/whisper) and [Claude](https://www.anthropic.com/claude).

Designed for people who take handwritten or verbal notes and want them digitized, organized, and linked into an Obsidian vault automatically.

## How it works

**Audio path** — drop a voice recording into `_pipeline/Recordings/`:
1. Whisper (large-v3, runs locally) transcribes the audio
2. Claude generates a smart filename slug from the content
3. Claude cleans the transcript into structured markdown with frontmatter, action items, and wikilinks to existing vault topics
4. Note lands in `Inbox/` for human review before filing

**Transcript path** — drop a `.txt` file into `_pipeline/Transcripts/`:
- Same as above but skips Whisper — useful for Zoom transcripts, pasted meeting notes, or any pre-existing text

## Requirements

- macOS (uses launchd for scheduling; the Python script itself is cross-platform)
- Python 3.9+
- An [Anthropic API key](https://console.anthropic.com)
- Google Drive (or any folder sync tool) for vault storage — optional but assumed by the default setup

## Quick start

```bash
# 1. Clone and enter the repo
git clone https://github.com/yourname/notes-pipeline.git
cd notes-pipeline

# 2. Create a virtualenv and install dependencies
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 3. Configure
cp .env.example .env
# Edit .env: set NOTES_PIPELINE_DRIVE_ROOT and ANTHROPIC_API_KEY

# 4. Set up your vault folder structure (see Vault Setup below)

# 5. Run manually to test
.venv/bin/python3 notes_pipeline.py
```

See [SETUP.md](SETUP.md) for full installation instructions including launchd scheduling.

## Vault setup

The pipeline expects this folder structure in your Notes vault. Create it once before first use — the pipeline will create `Processed/` subdirs automatically, but the top-level folders need to exist.

```
Notes/                          <- your vault root (set as NOTES_PIPELINE_DRIVE_ROOT)
  Inbox/                        <- pipeline output lands here
  Meetings/                     <- filed meeting notes (move from Inbox after review)
  Topics/                       <- evergreen topic notes (for wikilink injection)
  Customers/                    <- customer/account notes (for wikilink injection)
  People/
    roster.md                   <- names, titles, disambiguation rules (see below)
  _pipeline/
    proper_nouns.md             <- technical terms to spell consistently (see below)
    Recordings/                 <- drop audio files here
    Transcripts/                <- drop pre-existing .txt transcripts here
```

You can create this structure with:

```bash
VAULT=/path/to/your/Notes
mkdir -p "$VAULT/Inbox"
mkdir -p "$VAULT/Meetings"
mkdir -p "$VAULT/Topics"
mkdir -p "$VAULT/Customers"
mkdir -p "$VAULT/People"
mkdir -p "$VAULT/_pipeline/Recordings"
mkdir -p "$VAULT/_pipeline/Transcripts"
```

## Configuration files

These live in your vault (not this repo) so they are never source-controlled:

**`People/roster.md`** — people Claude should recognize: names, titles, and disambiguation rules for spoken names that could mean more than one person. The pipeline appends this to the note cleanup prompt on every run.

**`_pipeline/proper_nouns.md`** — technical terms, product names, and acronyms that should be spelled and capitalized consistently. Copy from `prompts/proper_nouns.md.example` to get started.

**`.env`** — API key and vault path (see `.env.example`). Optional: set `NOTES_PIPELINE_NOTETAKER_LINE` to a one-line description of yourself (name, role, org) for the Attendees section of notes.

## Wikilinks and topic injection

At runtime the pipeline scans your `Topics/` and `Customers/` folders and injects a live index into the note cleanup prompt. When a concept in the transcript matches a topic name or alias, Claude emits an Obsidian wikilink (`[[topic-slug]]`) on first mention. To improve matching, add an `aliases` frontmatter field to topic notes:

```yaml
---
title: Hybrid Logical Clock
aliases: HLC, logical clock, clock skew
---
```

## Prompt tuning

- `prompts/note.txt` — note cleanup instructions and output format
- `prompts/slug.txt` — filename slug generation (keep the `{today}` placeholder)
- `Notes/_pipeline/proper_nouns.md` — domain-specific vocabulary (in vault, not repo)

Prompts are loaded fresh on every run, so editing them takes effect immediately.

## Re-processing a file

Move the audio from `Recordings/Processed/` back to `Recordings/` and run the pipeline again. Transcripts are archived separately so you can also edit a transcript and drop it into `Transcripts/` for reprocessing without re-running Whisper.

## License

MIT
