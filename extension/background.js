/**
 * wget-helper — background service worker (Manifest V3).
 *
 * Strategy:
 *   1. chrome.webRequest.onBeforeRequest (with requestBody) fires as the
 *      browser initiates a request. We cache {method, body} keyed by URL.
 *   2. chrome.webRequest.onBeforeSendHeaders fires once the outgoing
 *      request headers are prepared. We cache requestHeaders (which
 *      includes the Cookie header) keyed by URL.
 *   3. chrome.downloads.onChanged fires when a download enters
 *      in_progress. We look the download's URL up in the cache. If we
 *      have a confident match, we cancel Chrome's download and POST the
 *      full request context to the local helper, which re-issues it via
 *      wget. If we have NO match (e.g. a redirect, or the SW restarted),
 *      we leave Chrome's download alone — safety valve.
 *   4. A right-click "Download with wget" context menu handles links the
 *      webRequest listeners never saw (e.g. a link the user never
 *      clicked). Cookies come from chrome.cookies for that origin.
 */

const HELPER_URL = "http://127.0.0.1:27341/";

// URL -> { method, headers, body }
// Headers are stored as a flat { name: value } map (last value wins).
const cache = new Map();

// We only trust a cache entry if it was written within this many ms of
// the download event. Older entries are considered stale.
const CACHE_TTL_MS = 5 * 60 * 1000;



/**
 * Convert a chrome.webRequest requestBody into a string suitable for
 * wget --post-data. Returns null if there is no usable body.
 *
 *   requestBody.formData: { key: [v1, v2] }   (form-encoded POST)
 *   requestBody.raw:      UploadData[]         (other bodies; .data is b64)
 */
function extractBody(requestBody) {
  if (!requestBody) return null;

  if (requestBody.formData) {
    const params = new URLSearchParams();
    for (const [key, values] of Object.entries(requestBody.formData)) {
      for (const value of values) params.append(key, value);
    }
    return params.toString();
  }

  if (Array.isArray(requestBody.raw) && requestBody.raw.length > 0) {
    // UploadData[]: each element has { type, fileName, data } where data
    // is a base64 string. Concatenate the decoded bytes.
    let body = "";
    for (const part of requestBody.raw) {
      if (part && part.data) {
        body += atob(part.data);
      }
    }
    return body || null;
  }

  return null;
}

/**
 * Merge a header array [{name, value}] into a flat {Name: value} map.
 * We keep the last value for each name (case-insensitive) to match how
 * the browser sends them.
 */
function headersToMap(headerList) {
  const map = {};
  if (!Array.isArray(headerList)) return map;
  for (const h of headerList) {
    if (h && h.name) map[h.name.toLowerCase()] = h.value;
  }
  return map;
}

/**
 * Store a request's context in the cache, keyed by URL.
 */
function remember(url, method, body, headers) {
  const entry = cache.get(url);
  const now = Date.now();
  if (entry) {
    if (method) entry.method = method;
    if (body !== null) entry.body = body;
    if (headers) Object.assign(entry.headers, headers);
    entry.timestamp = now;
  } else {
    cache.set(url, {
      method: method || "GET",
      body: body !== null ? body : null,
      headers: headers || {},
      timestamp: now,
    });
  }
}

function lookup(url) {
  const entry = cache.get(url);
  if (!entry) return null;
  if (Date.now() - entry.timestamp > CACHE_TTL_MS) {
    cache.delete(url);
    return null;
  }
  return entry;
}

/**
 * POST the download context to the local helper.
 * Returns true if the helper acknowledged.
 */
async function sendToHelper(payload) {
  try {
    const resp = await fetch(HELPER_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      console.warn("wget-helper: helper returned", resp.status);
      return false;
    }
    return true;
  } catch (err) {
    // Helper not running / network error. Leave the download alone.
    console.warn("wget-helper: could not reach helper:", err);
    return false;
  }
}

// ---------------------------------------------------------------------------
// webRequest listeners
// ---------------------------------------------------------------------------

chrome.webRequest.onBeforeRequest.addListener(
  (details) => {
    // Only cache requests that could plausibly become downloads.
    // Caching everything would fill the map with noise.
    const body = extractBody(details.requestBody);
    remember(details.url, details.method, body, null);
  },
  { urls: ["<all_urls>"] },
  ["requestBody"]
);

// "requestHeaders" is REQUIRED for details.requestHeaders to be populated
// at all — without it the field is undefined and we capture no headers.
// "extraHeaders" is REQUIRED for Chrome to include the headers it hides
// by default since Chrome 72: Referer, Accept-Language, Accept-Encoding,
// Cookie. (Perf cost per the docs; we need it for the Referer we want.)
chrome.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    const headers = headersToMap(details.requestHeaders);
    remember(details.url, null, null, headers);
  },
  { urls: ["<all_urls>"] },
  ["requestHeaders", "extraHeaders"]
);

// ---------------------------------------------------------------------------
// downloads.onChanged
// ---------------------------------------------------------------------------

chrome.downloads.onCreated.addListener(async (download) => {
  const targetUrl = download.finalUrl || download.url;
  if (!targetUrl) return;

  const entry = lookup(targetUrl);
  if (!entry) {
    // Safety valve: no confident match. Let Chrome handle it.
    console.warn("wget-helper: no match for", targetUrl);
    return;
  }

  // CANCEL FIRST, then hand off.  If we wait for the helper round-trip
  // before canceling, Chrome's download advances to in_progress first and
  // the download bar shows a "Download canceled" notice.  Canceling while
  // the download is still pending (before the UI is notified of it) means
  // no notice appears.
  try {
    await chrome.downloads.cancel(download.id);
  } catch (err) {
    console.warn("wget-helper: failed to cancel download:", err);
    return;
  }

  // Pull the cookies for this host from chrome.cookies.  webRequest does NOT
  // expose the Cookie header, so the cache's entry.headers has no cookie —
  // we have to ask chrome.cookies directly, keyed by the URL's host.
  const host = new URL(targetUrl).hostname.toLowerCase();
  const allCookies = await chrome.cookies.getAll({});
  const cookies = {};
  for (const c of allCookies) {
    const cd = c.domain.replace(/^\./, "").toLowerCase();
    if (host === cd || host.endsWith("." + cd)) {
      cookies[c.name] = c.value;
    }
  }

  const payload = {
    url: targetUrl,
    method: entry.method,
    headers: entry.headers,
    cookies: cookies,
    post_data: entry.body,
    download_id: download.id,
  };

  sendToHelper(payload).then((ok) => {
    if (ok) {
      console.log("wget-helper: routed", targetUrl);
    } else {
      // Helper unreachable. The download is already canceled; notify the
      // user that the handoff failed rather than re-queuing for Chrome.
      console.warn("wget-helper: helper unreachable; notifying user");
      chrome.notifications.create("wget-helper-error", {
        type: "error",
        iconUrl: chrome.runtime.getURL("icons/icon-128.png"),
        title: "wget-helper",
        message: "Helper not running — download was canceled.",
      }).catch((err) => console.warn("wget-helper: notification failed:", err));
    }
  });
});

// ---------------------------------------------------------------------------
// Right-click context menu
// ---------------------------------------------------------------------------

chrome.runtime.onInstalled.addListener(() => {
  // Idempotent: clear this extension's menus, then recreate.  Without this a
  // reload fires onInstalled again and create() throws "already exists".
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "wget-menu",
      contexts: ["link"],
      title: "Download with wget",
    });
  });
});

chrome.contextMenus.onClicked.addListener((info, params) => {
  if (info.menuItemId !== "wget-menu") return;
  const url = params.linkUrl || info.linkUrl;
  if (!url) return;

  // Best-effort: pull cookies for the origin so wget can re-auth.
  const origin = new URL(url).origin;
  chrome.cookies.getAll({}).then((all) => {
    const cookies = {};
    for (const c of all) {
      // Rough origin match: cookie domain matches the URL host.
      const host = new URL(url).hostname;
      if (c.domain === host || c.domain === "." + host) {
        cookies[c.name] = c.value;
      }
    }
    sendToHelper({
      url: url,
      method: "GET",
      headers: {},
      cookies: cookies,
      post_data: null,
      download_id: "context-" + Date.now(),
    });
  }).catch((err) => {
    console.warn("wget-helper: cookie lookup failed:", err);
    sendToHelper({
      url: url, method: "GET", headers: {}, cookies: {},
      post_data: null, download_id: "context-" + Date.now(),
    });
  });
});
