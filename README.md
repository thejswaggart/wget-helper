# wget-helper

Route your browser's downloads to `wget` in a **new terminal window**, preserving
the HTTP context (cookies, headers, POST body) that `wget` would otherwise lack.

- **Chrome extension** (Manifest V3, sideloaded) — watches your traffic and
  intercepts downloads.
- **Python helper** — a tiny local HTTP server that receives the download
  context and spawns a terminal window running `wget`.

## How it works

1. As your browser makes requests, `chrome.webRequest` fires:
   - `onBeforeRequest` (with `requestBody`) → we cache the **method** and
     **POST body** keyed by URL.
   - `onBeforeSendHeaders` → we cache the outgoing **request headers**
     (including the `Cookie` header) keyed by URL.
2. When a download enters `in_progress` (`chrome.downloads.onChanged`), we
   look the download's URL up in that cache:
   - **Match found** → we `chrome.downloads.cancel()` Chrome's download and
     POST the full context to the helper, which re-issues the request via
     `wget` in a new terminal window.
   - **No match** (safety valve) → we leave Chrome's download alone and let it
     finish normally. This covers redirects and any case where the cache
     missed.
3. A right-click **"Download with wget"** menu handles links the
   `webRequest` listeners never saw (e.g. a link you never clicked). Cookies
   come from `chrome.cookies` for that origin.

The helper binds to `127.0.0.1:27341` only. It opens a new terminal window
running `wget` with your cookies, headers and POST body. Files land in
`~/Downloads`, under the name the server supplies in `Content-Disposition`
(falling back to the URL).

### Resuming, including from a different server

The filename may only be known once the server has answered, which is too late
to ask for a byte range. So before starting `wget`, the terminal window:

1. Sends a GET with `Range: bytes=0-0` to learn the name, the total size and
   whether the server supports ranges. If the name is missing, it reads the
   headers of a plain GET and hangs up.
2. Looks for that file (and `name.1`, `name.2`, …) in the download directory.
   If there is none, the download simply starts.
3. Otherwise compares each file's recorded size (see below) and up to five
   64 KB samples, from its start to its end, with the server's copy. It then
   lists what it found and asks:

```
You already have:
  big.iso  (1.9 MB of 4.8 MB)
      in use by wget (PID 1234)
  big.iso.1  (1.9 MB of 4.8 MB)
      can be resumed: samples match the server

  [1] Resume big.iso.1
  [n] Download a separate new copy
  [t] Check again
  [q] Cancel  (default)
Your choice [q]:
```

Pressing Enter resumes the file with the original name if that is possible.
Otherwise it cancels: a secondary file such as `big.iso.1` is only resumed or
created if you choose it.

Nothing is resumed and no second copy is made without your answer. Only files
that match and are not in use are offered for resuming. If the check fails, or
the download is a POST (never probed), `wget` runs with `-nc` so it refuses to
make a second copy, and you are asked if the name turns out to be taken.

Closing the terminal window stops its `wget`, as does Ctrl+C. The partial file
stays, ready to resume.

While a download is unfinished, a hidden `.NAME.wget-helper` file beside it
records the total size, the start date, and each server's address and `ETag`.
It never holds cookies or URLs, and is deleted when the download completes. If
the recorded size differs from the server's, it is a different file and can't
be resumed. If only the `ETag` changed on the same server, you can still
resume, but Enter cancels. Without a meta file (older partials, POST
downloads, servers that give no size) only the samples are compared.

These checks catch most different files with the same name, but they are not a
full integrity check. Verify a checksum if one is published.

## Setup

### 1. Install the Python helper

No third-party dependencies — just Python 3 (3.8+). Verify:

```bash
python3 --version
```

### 2. Load the extension (sideload)

1. Unpack this repo (or copy the `extension/` directory) somewhere.
2. Open `chrome://extensions`.
3. Toggle **Developer mode** (top-right).
4. Click **Load unpacked** and select the `extension/` folder.
5. Confirm the `wget-helper` extension is enabled.

### 3. Start the helper

**Manual (one-off):**

```bash
helper/run.sh
```

It prints `wget-helper listening on http://127.0.0.1:27341`. Leave it running.
Logs go to `~/.wget-helper/log.jsonl` (and stderr).

**Start at login (recommended):**

```bash
helper/install-autostart.sh
```

This installs `helper/wget-helper.service` as a **systemd user service**
(starts at login, restarts on failure, no root needed). It targets
`graphical-session.target` so the terminal windows it spawns have a
`DISPLAY`.

Useful commands:

```bash
systemctl --user status  wget-helper.service   # check status
systemctl --user stop    wget-helper.service   # stop
systemctl --user disable wget-helper.service   # stop auto-start
journalctl --user -u wget-helper.service -f    # live logs
```

### 4. Download

Click any file link in Chrome. The extension cancels Chrome's download and a
new terminal window opens running `wget` with your cookies/headers.

## Configuration

The helper reads an optional `~/.wget-helper/config.json`. It supports two
keys:

```json
{
  "terminal": "gnome-terminal",
  "download_dir": "~/Downloads"
}
```

- `terminal` forces a specific terminal instead of auto-detection.
- `download_dir` overrides where files land (default: `~/Downloads`).

Terminal auto-detection order:

1. `~/.wget-helper/config.json` → `terminal`
2. `/etc/alternatives/x-terminal-emulator` (strips a `.wrapper` suffix and only
   trusts the name if it's a known terminal in `PATH`)
3. First available of: `gnome-terminal`, `konsole`, `xfce4-terminal`, `xterm`
4. Fallback: `xterm`

## Honest limitations

These are limits of the Chrome extension APIs, not bugs:

- **`Authorization` header is not exposed.** `chrome.webRequest` does not
  surface `Authorization` (or `Cache-Control`, `Connection`, `Host`,
  `If-Modified-Since`, `If-None-Match`, `If-Range`, `Partial-Data`, `Pragma`,
  `Proxy-Authorization`, `Proxy-Connection`, `Transfer-Encoding`) to
  `onBeforeSendHeaders`. **Cookies are exposed** (via the `Cookie` header),
  which is the common case. Bearer-token auth will not be replayed.
- **Matching is by URL.** `chrome.downloads.download` has no `requestId`, so
  we match a download to a cached request by URL. If two different requests
  hit the same URL, or a request redirects, the match can be ambiguous or
  miss. The safety valve means a miss just lets Chrome handle it normally
  (no wrong file).
- **Service-worker restart clears the cache.** The MV3 service worker can be
  terminated and restarted; in-memory cache is lost on restart. A request made
  just before a restart won't be in the cache (so that download falls through
  to Chrome's normal handling).
- **Redirected downloads** are matched on `finalUrl`; if the request you
  actually want to replay is the pre-redirect one, we match on the final URL
  and may miss.

## Layout

```
wget-helper/
├── extension/
│   ├── manifest.json        # MV3 manifest
│   ├── background.js        # service worker
│   └── icons/icon-128.png
└── helper/
    ├── wget_helper.py       # the local HTTP helper
    ├── fetch.py             # runs in the terminal: asks you, then runs wget
    ├── meta.py              # the hidden notes beside unfinished downloads
    ├── resume.py            # checks which existing files can be resumed
    ├── run.sh               # wrapper to start it
    ├── wget-helper.service  # systemd *user* unit (start at login)
    └── install-autostart.sh # copies the unit in + enables it
```
