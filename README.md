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

The helper binds to `127.0.0.1:27341` only. It builds a `wget` command with
`-c` (resume partial downloads), `--content-disposition` (honor the
server-provided filename), `--header "Cookie: …"` plus any other headers,
`--post-data` for POST bodies, and `--directory-prefix=<Downloads dir>` so
the file lands in your `~/Downloads`. It then opens a new terminal window to
run it.

> We deliberately do **not** use `-O`: `-O` overrides `--content-disposition`,
> so we set the output directory via `--directory-prefix` and let wget pick
> the filename from the `Content-Disposition` header (falling back to the URL).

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
    ├── run.sh               # wrapper to start it
    ├── wget-helper.service  # systemd *user* unit (start at login)
    └── install-autostart.sh # copies the unit in + enables it
```
