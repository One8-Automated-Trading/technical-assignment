---
name: session-log
description: Session log export for a take-home assignment - collects the candidate's AI sessions whole (prompts, the AI's replies, tool calls and their output) from the local session files of AI coding tools (Claude Code, Codex, Gemini CLI, Cursor, Copilot, Aider, OpenCode, Cline/Roo and others) into submission/sessions.zip, with a readable index of the sessions and the prompts typed in them, sessions.md. Load it when the candidate asks to export, collect or hand in their sessions, prompts or AI usage, or when the assignment is being wrapped up for submission. Not for live logging.
---

# Session log

The assignment allows AI tools and asks the candidate to hand in the AI sessions behind the work,
whole. This skill produces that record once, at the end of the work: every session that belongs
to the assignment folder, as the app stored it, plus an index the candidate can read.

The reviewers read the sessions to see how the candidate worked with AI: what they asked, what
the AI proposed, what they took, changed or turned down. A complete and unedited record is worth
more than a tidy one. The record rests on the candidate's honesty; nothing here tries to prove it.
Three boundaries hold the whole way through:

- Session files are copied, not written. Do not retype, summarise, translate, tidy or reconstruct
  anything in them; the script copies the bytes. An altered session makes the whole record
  untrustworthy to the reader.
- Only sessions that touched the assignment are exported. A session counts when it was started
  in the assignment folder, when it worked there at any point, or when its file names the folder
  (a file its tools read or wrote there, a command run there). Other sessions stay on the machine.
  A session that counts goes in whole, also the parts about other things: the index shows which
  prompts were typed while the session worked elsewhere.
- Nothing is removed quietly. The script lists strings that look like passwords, keys or tokens;
  what to do about them is the candidate's decision, and a removal is something they mention in
  their submission.

## Things that go wrong

- **You are one of the apps.** The session you are running in is still being written, so run
  the export as the last step. Re-running is safe: the outputs are rebuilt from the session
  files each time.
- **Work in a folder with another name is found only if a session names the assignment folder.**
  A git worktree or copy elsewhere, or the folder's old location before it was moved or renamed:
  pass each with `--also`.
- **A zero is not proof of absence.** Apps change their storage formats. The summary marks each
  reader as `verified against real files` or `best effort from documentation`; when the
  candidate used an app and the summary shows no or implausibly few sessions for it, treat that
  app as unknown (below) instead of accepting the count.
- **Sessions hold what the AI read.** Tool output includes file contents and command output,
  which can include credentials or personal data from outside the assignment. The secret list
  in the summary is the starting point, not a guarantee.
- **Web chats leave no files.** Prompts typed into a browser chat reach the record only through
  the hand-filled file, or a chat export the candidate adds themselves.
- **Hand edits to the outputs are lost** on the next run. Additions go in `prompts_manual.md` or
  `prompts_extra.jsonl`, which the export merges every time.

## Running the export

Use the script bundled with this skill (Python 3.9+, standard library only; on Windows the
interpreter is usually `py -3` or `python`):

```
python3 <this skill's folder>/scripts/export_sessions.py --project <assignment folder>
```

Options: `--out <dir>` (default `<assignment folder>/submission`), `--also <dir>` (repeatable),
`--since` / `--until` with ISO dates to cut the record to the assignment period (a session is kept
when one of its prompts falls in the window).

It writes:

- `sessions.zip`: every session in scope, as the app stored it, under `<app>/files/<its place
  below the home folder>`. Claude Code sessions bring their folder of sub-agent transcripts and
  stored tool results. Apps that keep every project in one database (Cursor, Copilot Chat,
  OpenCode's database) get that session's rows as JSON under `<app>/extracted/`.
- `sessions.md`: the index. Per session: why it is in scope, how it was started, its files in the
  zip, and the prompts typed in it, marked when typed while the session worked elsewhere.
- `prompts.jsonl`: the typed prompts, one JSON object per line.

It also creates an empty `prompts_manual.md` template if there is none, and prints a summary:
per app the sessions and prompts found, the archive's size, credential-looking strings with their
file and line, files it could not parse, and the known apps with nothing exported. Exit code 0
with an empty archive means nothing was found, not that the script failed.

## Checking completeness with the candidate

The script cannot know which tools were used, so ask: which AI apps did they use for this
assignment, including browser chats and editor plug-ins? Then compare with the summary.

| Situation | What to do |
|---|---|
| App used, sessions listed, count plausible to the candidate | Done for that app. |
| App used, summary shows "no data folder" or "none for this folder" | Check `--also` cases first; otherwise treat as an unknown app. |
| App used, no reader for it, or a best-effort reader returned nothing sensible | Unknown app, below. |
| Browser chat | Hand-filled file, below. |

## An app the script does not know

Find that app's own session files for this project and add them.

1. Locate them. Agents keep session files under the home directory (dot-folders, the platform's
   application-data folder) or in the project folder; the app's documentation or its own
   "resume / history" feature usually names the place. If you are that app, you can often find
   your current session by searching those folders for a distinctive phrase from this
   conversation.
2. Keep only sessions you can tie to the assignment folder; ask the candidate when unsure.
3. Copy those files, unchanged, into `<out>/other-sessions/<app>/`, and tell the candidate to hand
   that folder in next to `sessions.zip`.
4. For the index, extract the human's typed prompts with a small script into
   `<out>/prompts_extra.jsonl`, one JSON object per line. Passing prompts through your own output
   instead risks paraphrasing them.

   ```
   {"ts": "2026-01-15T14:30:00Z", "app": "app-name", "session": "session id", "source_file": "~/path/to/log", "text": "the prompt exactly as typed"}
   ```

   `ts` is ISO-8601 UTC, or `null` when the log has no time for the prompt; do not estimate one.
5. Run the export again; it validates and merges the file and reports lines it rejected.

If the app's storage is not readable (encrypted or binary), say so to the candidate; their prompts
from that app go in the hand-filled file, copied from the app's own history view.

## Web chats

If the chat service offers an export of the conversation (ChatGPT, claude.ai and Gemini do, from
their settings), the candidate adds the exported conversations about the assignment to
`<out>/other-sessions/<service>/`. Otherwise they paste their own prompts into
`<out>/prompts_manual.md`; the template explains the format. Each prompt starts with a heading
line, and everything up to the next heading is the prompt:

```
## 2026-01-15 14:30 | ChatGPT | optional chat title
The prompt, exactly as typed. It may span many lines.

## | Claude web
A prompt whose time is not known.
```

Times are the candidate's local time. A pasted prompt that itself contains a line starting with
`## ` and holding a `|` would be split at that line, so compare the merged count with the number
of prompts pasted. This file is theirs to fill: you may set up the headings, but the prompt text
comes from the candidate's chat history, pasted by them, not from your recollection of what
they probably asked. Run the export again afterwards.

## What to report

Tell the candidate, in a few lines: what to hand in (`sessions.zip`, `sessions.md`,
`prompts.jsonl`, and `other-sessions/` if you made one), the sessions and prompts per app and
which came from best-effort readers, the archive's size, anything the script could not parse,
and which apps they named that are still missing. If the summary lists possible secrets, show
them the list (file and line, not the value) and ask them to look; do not edit session files
yourself. Do not paste session contents into the chat. Suggest they skim `sessions.md` before
submitting.
