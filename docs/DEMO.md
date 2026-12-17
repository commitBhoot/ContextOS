# ContextOS demo (3 minutes)

> **Status: not rehearsed.** The commands below exist in the code; this script has not been run end to
> end. Rehearse it before presenting.

## Setup

Follow the README [Quickstart](../README.md#quickstart), then from the project folder (PowerShell):

```powershell
.\.venv\Scripts\python.exe -m contextos.handoff install
```

## Script

**0:00 - The problem (15 s)**
Say: "When an agent session ends, the next one starts without its memory."

**0:15 - Local context package (45 s)**
Run the two Quickstart commands: ingest the sample session as project `atlas`, then `tools/demo.py`.
A second client connects over MCP and receives a package compiled from the local store.

**1:00 - Build some history (60 s)**
Open Claude Code in the project folder and give it a small, real task.

**2:00 - Clear and restore (40 s)**
Type `/clear`, then ask: "what were we doing?" The `SessionStart` hook adds the handoff note saved on
this machine.

**2:40 - Sharing (15 s)**
Run the dry run, which prints the note and sends nothing:

```powershell
.\.venv\Scripts\python.exe -m contextos.handoff share
```

Uploading (`share --send`) and fetching (`pull`) need `MEKO_API_KEY` and `MEKO_DATAPACK_ID`. Read the
dry run first: do not upload a note with anything private in it.

**2:55 - Close (5 s)**
Say: "Same project, fresh window. The next session knows what we were doing."

## Do not claim

- No token savings.
- No accuracy or recall numbers.
- No claim that the handoff note is complete or always right.
- No claim that redaction catches every secret.

## If something fails on stage

- If the hook does not fire, say so and open the saved `note.md` under `~/.contextos/handoff`.
- If the answer is wrong, point to the note and say the handoff is a prototype.
