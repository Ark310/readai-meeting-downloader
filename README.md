# Read AI Meeting Downloader

Browse your Read AI meetings, tick the ones you want, and export recordings, reports and transcripts into one folder.
Requires only Python 3 (already installed) — no extra packages.

**Start:** double-click `Start Read AI Downloader.bat`.

## One-time connection (in the app: "Connect account…")

Click **Sign in with Read AI**, sign in in the browser, click **Allow Access**. The browser hands the result straight
back to the app on `http://127.0.0.1:53682` (or 53683/53684), so nothing has to be copied.

Behind the scenes the app registers a private OAuth client (`POST https://api.read.ai/oauth/register`) and runs the
OAuth 2.1 + PKCE flow itself. It does **not** use Read AI's `/oauth/ui` demo page: that page keeps its state in the
browser tab, so sign-ins that came back in a different tab or window (common with SSO) failed with "Session Data Not Found".

If the browser doesn't return to the app, paste the address from the browser's address bar (contains `code=`) into
the box in the sign-in window. The app then keeps itself signed in (access tokens last 10 minutes and are refreshed automatically).
Diagnostics are written to `%APPDATA%\ReadAIDownloader\app.log` (no tokens or secrets).
Credentials are stored encrypted with Windows DPAPI in `%APPDATA%\ReadAIDownloader\credentials.bin`.

**Prerequisite:** the API is available on every Read AI plan, including Free. If you are in a Read AI *workspace*, an admin
must enable **Downloads** under *Workspace Settings › Reports & Sharing*. You can only export reports you can open in Read AI.

## Output

```
<Save folder>\
  Meeting Index.csv                          <- every exported meeting (opens in Excel)
  Acme Corp\
    19-October-2026 - Q4 Roadmap Review.mp4
    19-October-2026 - Q4 Roadmap Review.md   <- summary, chapters, action items, questions, topics
    19-October-2026 - Q4 Roadmap Review - Transcript.txt
```

- Windows filenames can't contain `/`, so dates are written as `DD-MMMM-YYYY`.
- Two same-day meetings with the same title get the start time appended, e.g. `(1430)`.
- Re-running an export only downloads files that are missing.

## Client sorting

1. **Client rules…** (`keyword = Client Name`) are checked first, against titles and attendee emails.
2. Otherwise the most common attendee email domain outside **Your company domain(s)** is used (`acme-corp.com` → *Acme Corp*).
   Personal email domains (Gmail, Outlook, …) are ignored.
3. Only internal attendees → *Internal*. No attendee info → *Unsorted*.

## Recordings & ffmpeg

Read AI serves recordings as *fragmented* MP4 (streaming format, duration 0 in the header), which desktop players
can't seek in. After each download the app losslessly remuxes the file with ffmpeg (`-c copy -movflags +faststart`,
no re-encoding, ~1 s per hour of video) into a normal, seekable MP4. Recordings already downloaded unfixed are
repaired automatically the next time that meeting is exported.

ffmpeg is installed with `choco install ffmpeg`. Without it, downloads still work but are marked "not seekable".

## Limits

- Read AI allows 100 API requests per minute; the app paces itself. The list loads 10 meetings per request (~6 s per 100 meetings).
- The Read AI API is an open beta. If recordings come back as "no recording available", check that Downloads is enabled (see above).
