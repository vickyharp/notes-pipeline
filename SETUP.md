# Notes Pipeline - Setup & Usage

## What this does

On each launchd run, processes any new audio files in `_pipeline/Recordings/` and
any `.txt` transcripts in `_pipeline/Transcripts/` in your vault. For each file:
transcribes audio with Whisper (or reads text directly), generates a smart filename
slug, cleans the transcript into a formatted markdown note via Claude, and files
everything into `Inbox/` for review.

## First-time setup

### 1. Move this folder to its permanent home

Move `notes-pipeline/` wherever you want to keep it (e.g. `~/code/notes-pipeline`).
Update the paths in the plist file to match before installing it.

### 2. Create your vault folder structure

The pipeline expects certain folders to exist in your Notes vault. Run this once,
substituting your actual vault path:

```bash
VAULT="/path/to/your/Notes"
mkdir -p "$VAULT/Inbox"
mkdir -p "$VAULT/Meetings"
mkdir -p "$VAULT/Topics"
mkdir -p "$VAULT/Customers"
mkdir -p "$VAULT/People"
mkdir -p "$VAULT/_pipeline/Recordings"
mkdir -p "$VAULT/_pipeline/Transcripts"
```

The pipeline creates `Recordings/Processed/` and `Transcripts/Processed/`
automatically on first run.

### 3. Point the script at your vault

Set the absolute path to your vault root in `.env`:

```
NOTES_PIPELINE_DRIVE_ROOT=/absolute/path/to/Notes
```

Copy `.env.example` to `.env` and fill in the values.

### 4. Create a venv and install dependencies

```bash
cd /path/to/notes-pipeline
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Whisper large-v3 (~3GB) is downloaded and cached on first use.

### 5. Add your Anthropic API key

In `.env`:

```
ANTHROPIC_API_KEY=sk-ant-api03-...
```

Get a key at: https://console.anthropic.com

### 6. Optional: configure vault context files

**`Notes/People/roster.md`** — list people Claude should recognize (name, title, org)
and disambiguation rules for spoken names. Appended to the note cleanup prompt on
every run. Not source-controlled.

**`Notes/_pipeline/proper_nouns.md`** — technical terms to spell consistently.
Copy from `prompts/proper_nouns.md.example` to get started. Not source-controlled.

**`NOTES_PIPELINE_NOTETAKER_LINE`** in `.env` — optional one-line description of
yourself (e.g. `Jane Smith, Senior PM at Acme Corp`) used in the Attendees section
of notes.

### 7. Install the launchd agent

Copy `notes-pipeline.launchd.plist.example` to a new file, replace every
`/path/to/notes-pipeline` with your real repo path, set a unique `Label`
(e.g. `com.yourname.notes-pipeline`), save it to
`~/Library/LaunchAgents/<label>.plist`, then:

```bash
launchctl load ~/Library/LaunchAgents/<label>.plist
```

### 8. Grant Full Disk Access

System Settings → Privacy & Security → Full Disk Access → +

Add: `/path/to/notes-pipeline/.venv/bin/python3`

Required for launchd-launched processes to access Google Drive or other
synced folders.

## Vault folder structure

After setup, your Notes vault should look like this:

```
Notes/
  Inbox/                        <- pipeline output lands here (review before filing)
  Meetings/                     <- filed meeting notes
  Topics/                       <- evergreen topic notes
  Customers/                    <- customer/account notes
  People/
    roster.md                   <- people context (not source-controlled)
  _pipeline/
    proper_nouns.md             <- technical vocabulary (not source-controlled)
    Recordings/
      *.m4a / *.mp3 / ...       <- drop audio files here
      Processed/                <- moved here after processing
    Transcripts/
      *.txt                     <- drop pre-existing transcripts here
      Processed/                <- archived here after processing
```

## Run manually

```bash
cd /path/to/notes-pipeline
.venv/bin/python3 notes_pipeline.py
```

## Useful launchctl commands

```bash
# Check it is loaded (use your Label string)
launchctl list | grep notes-pipeline

# Trigger a run right now
launchctl start com.yourname.notes-pipeline

# Watch the log in real time
tail -f pipeline.log

# Stop and unload (e.g. to edit the plist)
launchctl unload ~/Library/LaunchAgents/com.yourname.notes-pipeline.plist

# Reload after edits to the plist
launchctl unload ~/Library/LaunchAgents/com.yourname.notes-pipeline.plist
launchctl load ~/Library/LaunchAgents/com.yourname.notes-pipeline.plist
```

## Change the schedule

Edit `StartInterval` in the plist (seconds), then reload:

```
900  = every 15 minutes
1800 = every 30 minutes (default)
3600 = every hour
```

## Re-process a file

**Audio:** move the file from `Recordings/Processed/` back to `Recordings/`
and run again.

**Transcript:** edit the archived `.txt` in `Transcripts/Processed/`, copy it
back to `Transcripts/`, and run again. This lets you fix transcription errors
and regenerate the note without re-running Whisper.
