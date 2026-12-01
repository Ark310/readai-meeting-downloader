# Read AI Meeting Downloader

> A zero-dependency Windows desktop app that bulk-exports Read AI meetings (recordings, reports and transcripts) into
> one folder per client. It runs its own OAuth 2.1 + PKCE sign-in and keeps credentials encrypted with Windows DPAPI.

![Python](https://img.shields.io/badge/Python-3.10+-blue?logo=python&logoColor=white)
![stdlib only](https://img.shields.io/badge/dependencies-standard%20library%20only-success)
![Tkinter](https://img.shields.io/badge/GUI-Tkinter-informational)
![OAuth](https://img.shields.io/badge/OAuth%202.1-PKCE%20%2B%20loopback-orange)
![DPAPI](https://img.shields.io/badge/credentials-Windows%20DPAPI-0078d6?logo=windows)
![ffmpeg](https://img.shields.io/badge/ffmpeg-lossless%20remux-007808?logo=ffmpeg)
![Tests](https://img.shields.io/badge/tests-14%20unittest-0a9edc)
![License](https://img.shields.io/badge/license-MIT-green)
![Built with Claude Code](https://img.shields.io/badge/Built%20with-Claude%20Code-d97757?logo=anthropic)

<!-- showcase:banner:start -->
> 🧭 Part of **Abdul Raqeeb Khatri's portfolio**: [📂 Hub](https://github.com/Ark310/portfolio) · [🌐 Site](https://portfolio.khatris.ca) · [💼 Experience](https://github.com/Ark310/experience)
<!-- showcase:banner:end -->

## Overview

[Read AI](https://www.read.ai/) records meetings and produces summaries, chapters, action items and transcripts.
Its web app has no practical bulk export, though. Archiving months of client meetings meant opening each meeting
and downloading files one at a time. The recordings also arrived as *fragmented* MP4, so desktop players couldn't
seek in them.

This app is for that job. You sign in once, browse your meeting list, tick the meetings you want, and export. Each
meeting becomes a seekable recording, a Markdown report and a transcript, filed under the right client folder. A
CSV and Markdown index lists everything that was exported. The app was built in two days (19–20 October 2026) for an
internal archive.

No meeting data, transcripts, tokens or client IDs are in this repository.

<!-- showcase:why-impact:start -->
## 💡 Why I Built It

The meeting-notes service had no practical bulk export, so archiving client meetings meant opening and downloading each one by hand. The recordings it served also couldn't be seeked in desktop players. I wanted a one-pass archive, sorted by client, that never stores credentials in plain text.

## 📈 Impact

- Bulk export in one pass: each meeting becomes a recording, a Markdown report and a transcript, filed in a per-client folder with a CSV index
- Recordings made seekable with a lossless ffmpeg remux, at about 1 second per hour of video, with no re-encoding
- No third-party dependencies, credentials encrypted with Windows DPAPI, and 14 offline unit tests passing

`0 dependencies` · `14 tests` · `OAuth 2.1 + PKCE`
<!-- showcase:why-impact:end -->

## Features

- **Its own OAuth 2.1 + PKCE sign-in.** It registers a private OAuth client by dynamic registration and opens Read
  AI's sign-in in the browser. The browser hands the result back to a one-shot callback server on
  `127.0.0.1:53682` (falling back to `53683` and `53684`). The `state` parameter is checked, and an S256 code
  challenge protects the code exchange. If the browser can't redirect back, you can paste the address-bar URL
  instead.
  *Why not the vendor's demo page:* `/oauth/ui` keeps its state in the browser tab, so sign-ins that returned in a
  different tab (common with SSO) failed with "Session Data Not Found".
- **Credentials stay encrypted.** The client ID, client secret and refresh token are stored with Windows **DPAPI**
  (`CryptProtectData`, called through `ctypes`, tied to the Windows user) in
  `%APPDATA%\ReadAIDownloader\credentials.bin`. The 10-minute access tokens refresh automatically. Logs never
  contain tokens.
- **Rate-limit pacing.** The API client paces itself to Read AI's 100 requests per minute and pages through the
  meeting list, 10 meetings per request.
- **Client sorting.** Your `keyword = Client Name` rules are tried first, against titles and attendee e-mails.
  Otherwise the meeting goes to the most common *external* attendee domain, so `fabrikam-bank.co.uk` becomes
  **Fabrikam Bank**. Your own domains, subdomains and free-mail providers are ignored. Meetings with only internal
  attendees go to **Internal**, and anything left goes to **Unsorted**.
- **Tidy, idempotent exports.** Files are named `DD-MMMM-YYYY - Title`, because `/` can't appear in a Windows
  filename. Two same-day meetings with the same title get their start time appended. Re-running an export only
  downloads what is missing.
- **Seekable recordings.** The app reads the MP4's top-level boxes to detect fragmented files (`moof` before `mdat`)
  and losslessly remuxes them with ffmpeg (`-c copy -movflags +faststart`), which takes about a second per hour of
  video. Recordings that were downloaded before this fix are repaired on the next export.
- **Readable reports.** Each Markdown report has the summary, chapters, action items with assignees, key
  questions, topics and metrics. Transcripts are written in speaking order with `[hh:mm:ss] Speaker:` stamps (the
  API returns turns newest-first).
- **Indexes that are safe to share.** `Meeting Index.csv`, `meetings_index.json` and `MEETINGS_INDEX.md` list
  attendee *domains* rather than names or addresses, and mask e-mail addresses in the content, so the index can be
  handed to an AI assistant. You can rebuild the index from the folder after moving or deleting meetings.
- **A desktop GUI** in Tkinter. It has search, date and client filters, a "hide exported" option, sortable columns,
  tick-box selection, a client-rules editor, export options and a progress log with cancel. All work runs on a
  background thread.

## Tech Stack

| Area | Choice |
|---|---|
| Language | Python 3, **standard library only** (`urllib`, `http.server`, `tkinter`, `ctypes`, `hashlib`/`secrets`, `csv`, `struct`) |
| Auth | OAuth 2.1 authorization code + PKCE (S256), dynamic client registration, loopback redirect |
| Secrets at rest | Windows DPAPI via `crypt32.CryptProtectData` |
| Media | Optional ffmpeg (`choco install ffmpeg`) for the lossless remux |
| API | Read AI public API (open beta): `/v1/meetings` with `expand[]` for report fields, transcript and recording |

## Architecture

```
readai_gui.py  (Tkinter)  ──calls──▶  readai_core.py
                                        ├─ Auth         register → PKCE sign-in (127.0.0.1 callback) → token refresh
                                        ├─ SecureStore  DPAPI-encrypted JSON  (%APPDATA%\ReadAIDownloader\credentials.bin)
                                        ├─ ReadAI       paced, paginated API client (100 req/min)
                                        ├─ Classifier   keyword rules → external attendee domain → Internal / Unsorted
                                        ├─ export_meeting  report.md + transcript.txt + recording (+ ffmpeg remux)
                                        └─ indexes     CSV / JSON / Markdown, rebuildable from the folder
```

Output layout:

```
<Save folder>\
  Meeting Index.csv
  Fabrikam Bank\
    19-October-2026 - Q4 Roadmap Review.mp4
    19-October-2026 - Q4 Roadmap Review.md
    19-October-2026 - Q4 Roadmap Review - Transcript.txt
  Internal\
  Unsorted\
```

## Getting Started

You need Windows and Python 3.10 or later. ffmpeg is optional and only needed to make recordings seekable.

```powershell
git clone https://github.com/Ark310/readai-meeting-downloader.git
cd readai-meeting-downloader
pythonw readai_gui.py          # or double-click "Start Read AI Downloader.bat"
```

1. Click **Connect account… → Sign in with Read AI**, sign in, then click **Allow Access**.
2. Click **Refresh meeting list**, tick the meetings you want, pick the **Save to folder**, and click **Download selected**.

If you're in a Read AI *workspace*, an admin has to enable **Downloads** under *Workspace Settings › Reports &
Sharing* before recordings can be downloaded. The full operator guide is in
[`docs/user-guide.md`](docs/user-guide.md).

**Tests** (offline, no account needed):

```powershell
python -m unittest discover -s tests -v
```

## Configuration

| Setting | Where |
|---|---|
| Your company domain(s), client rules, save folder, export options | In the app; saved to `%APPDATA%\ReadAIDownloader\settings.json` |
| OAuth client and tokens | Created at sign-in and stored DPAPI-encrypted. There's nothing to configure, and no client ID ships with the app |
| `READAI_API_BASE`, `READAI_AUTH_URL`, `READAI_TOKEN_URL` | Optional environment overrides for the API and auth endpoints |
| `READAI_APP_DIR` | Optional override for the app-data folder |

## Project Journey

| When | What |
|---|---|
| By 19 Oct, evening | An earlier version relied on Read AI's hosted `/oauth/ui` helper page. The paste fallback still accepts its "Copy Command" text, and clients registered by that version are re-registered automatically. SSO sign-ins came back in a new tab and failed with "Session Data Not Found", so the app got its own PKCE flow with a loopback callback. The user guide and launcher describe this flow. |
| 20 Oct, morning | The final core and GUI: client classification, the fragmented-MP4 diagnosis and remux, newest-first transcript ordering (with a one-time fix for files already exported), and indexes that list attendee domains only. |
| 17 Nov | Portfolio pass: 14 offline unit tests, this README, MIT licence and `.gitignore`. |

History note: the first two commits were rebuilt from the files' modification times, so only the final state of
each file survives. Intermediate edits on 19–20 October were not kept.

## 🤖 Built with AI

Abdul worked out the requirements: no dependencies, no plaintext secrets, per-client folders and recordings that can
be seeked. He tested against a real Read AI account, and the code was developed with AI pair-programming. The code
records two problems that only showed up in real use: the SSO tab problem with the hosted OAuth page, and the
unseekable fragmented MP4 recordings. Each fix is explained in a comment. The session logs from that work stayed on
the workstation where the app was built, so this repo has no session counts and no record of which assistant wrote
which part. The portfolio pass (the 14 offline unit tests, this README, the licence and `.gitignore`) was done with
Claude Code, and all 14 tests pass.

Designed and built by Abdul Raqeeb Khatri, with Claude Code and Codex as AI pair-programmers.

## License

[MIT](LICENSE) © 2026 Abdul Raqeeb Khatri. Not affiliated with Read AI.

<!-- showcase:footer:start -->
---

<p align="center"><a href="https://github.com/Ark310/portfolio">← Back to the portfolio hub</a> · <a href="https://portfolio.khatris.ca">Interactive site</a> · <a href="https://github.com/Ark310/experience">Experience</a></p>

**Related projects:** [Video Transcriber](https://github.com/Ark310/video-transcriber) · [YouTube Video Downloader](https://github.com/Ark310/youtube-video-downloader) · [Enterprise Knowledge Platform](https://github.com/Ark310/enterprise-knowledge-platform)
<!-- showcase:footer:end -->
