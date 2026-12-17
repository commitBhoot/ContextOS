# Environment facts (verified 2026-12-15)

## 1. Largest .jsonl under ~\.claude\projects
- Files found: 10. Largest: 1.57 MB, 213 lines, 0 parse errors.
- Top-level `type` counts: assistant 33, user 22, attachment 25, data-flow-records 21, api-request-route 15, api-request 15, api-request-blob 12, custom-title 12, atis-latch 12, agent-name 11, last-prompt 13, tools-used 8, queue-operation 4, api-request-shape 4, file-history-snapshot 2, system 2, cost-state 1, file-history-delta 1.
- `message.content` block types: tool_result 27, tool_use 26, text 18, thinking 13, string content 1.
- Assistant `text` blocks: present, 3 (of 18 text blocks; the other 15 sit outside assistant lines). Max 3232 chars, median 1488 chars.
- tool_result blocks: 27; truncation markers found: 0 (heuristic regex, so "unknown" for markers outside its patterns).

## 2. node:sqlite (Node v26.15.0, in-memory)
- FTS5: yes. trigram tokenizer: yes. JSON functions: yes (json_extract works).
- WAL: `PRAGMA journal_mode=WAL` returned `memory` on :memory:, so WAL unverified on a file DB.

## 3. Python and pip
- `python --version`: Python 3.15.2. Working.
- `where python` lists `WindowsApps\python.exe` first, plus `Local\Python\bin\python.exe`. Which one resolved is unknown; Store stub not ruled out by this check.
- pip 26.2.2 works (under Local\Python\pythoncore-3.15-64).

## 4. Git and GPU
- Git: installed, 2.56.1.windows.2.
- GPU: Intel UHD Graphics; NVIDIA GeForce RTX 3050 Laptop GPU. `nvidia-smi.exe` present in System32. Driver health and CUDA version: unknown (not queried).

## 5. Resources
- Free space on C:: 339.4 GB.
- Total RAM: 15.74 GB (GiB, from Win32_ComputerSystem).
