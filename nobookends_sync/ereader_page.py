"""The page where a user makes the sign in for their e-reader."""

from __future__ import annotations

import base64
import hashlib

_STYLE = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; background: #1b1c1e; color: #ececec; font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 30rem; margin: 0 auto; padding: 2.5rem 1.25rem 4rem; }
h1 { font-size: 1.6rem; line-height: 1.2; margin: 0 0 .75rem; }
h2 { font-size: 1.15rem; margin: 2rem 0 .5rem; }
p, ol { color: #c3c4c7; margin: 0 0 1rem; }
ol { padding-left: 1.25rem; }
li { margin-bottom: .4rem; }
label { display: block; margin: 0 0 1rem; font-weight: 600; }
input { display: block; width: 100%; margin-top: .35rem; padding: .7rem .8rem; font: inherit; font-weight: 400;
  color: #fff; background: #27282b; border: 1px solid #4b4d52; border-radius: 8px; }
button { font: inherit; font-weight: 600; padding: .7rem 1.1rem; border-radius: 8px; border: 0; cursor: pointer; }
button:disabled { opacity: .6; cursor: default; }
#connect { background: #ec703e; color: #1b1c1e; }
#disconnect, .copy { background: #36383c; color: #ececec; }
:focus-visible { outline: 3px solid #fff; outline-offset: 2px; }
.row { display: flex; flex-wrap: wrap; gap: .75rem; }
details { margin: 0 0 1.25rem; }
summary { cursor: pointer; margin-bottom: .75rem; }
#error { color: #ffb4a4; min-height: 1.5rem; margin-top: 1rem; }
dl { margin: 0 0 1.25rem; }
dt { font-weight: 600; }
dd { margin: .15rem 0 1rem; display: flex; gap: .75rem; align-items: center; justify-content: space-between; }
dd code { font: 1.15rem ui-monospace, Menlo, Consolas, monospace; overflow-wrap: anywhere; }
.copy { padding: .4rem .8rem; flex: none; }
[hidden] { display: none; }
"""

_SCRIPT = """
const $ = (id) => document.getElementById(id);
const base = location.href.split(/[?#]/)[0].replace(/\\/ereader\\/?$/, '');

async function send(action) {
  const body = { username: $('username').value.trim(), password: $('password').value, apiKey: $('apikey').value.trim() };
  $('error').textContent = '';
  $('connect').disabled = $('disconnect').disabled = true;
  try {
    const r = await fetch(base + '/api/v1/ereader/' + action, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const d = await r.json();
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Check what you entered, then try again.');
    $('password').value = $('apikey').value = '';
    return d;
  } catch (e) {
    $('error').textContent = e instanceof TypeError || e instanceof SyntaxError
      ? 'The server did not answer. Try again in a moment.' : e.message;
    return null;
  } finally {
    $('connect').disabled = $('disconnect').disabled = false;
  }
}
$('form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const d = await send('connect');
  if (!d) return;
  $('r-address').textContent = base + '/kosync';
  $('r-username').textContent = d.username;
  $('r-password').textContent = d.password;
  $('r-library').textContent = base + '/opds';
  $('books').hidden = !d.booksPerWeek;
  $('per-week').textContent = d.booksPerWeek === 1 ? '1 new book' : d.booksPerWeek + ' new books';
  $('signin').hidden = true;
  $('result').hidden = false;
  $('result-title').focus();
});
$('disconnect').addEventListener('click', async () => {
  if (!$('form').reportValidity()) return;
  const d = await send('disconnect');
  if (d) $('error').textContent = d.removed ? 'Your e-reader is disconnected.' : 'No e-reader was connected.';
});
$('apikey').addEventListener('input', () => {
  $('username').required = $('password').required = !$('apikey').value.trim();
});
for (const b of document.querySelectorAll('.copy')) {
  if (!navigator.clipboard) { b.hidden = true; continue; }
  b.addEventListener('click', async () => {
    await navigator.clipboard.writeText($(b.dataset.of).textContent);
    b.textContent = 'Copied';
    setTimeout(() => { b.textContent = 'Copy'; }, 1500);
  });
}
"""

PAGE = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Connect your e-reader</title>
<style>{_STYLE}</style>
</head>
<body>
<main>
<section id="signin">
<h1>Connect your e-reader</h1>
<p>Stop reading on your e-reader and the audiobook continues from that sentence. Listen on, and your
e-reader offers the page you got to. Works with KOReader and CrossPoint.</p>
<form id="form">
<label>Audiobookshelf user name
<input id="username" autocomplete="username" autocapitalize="none" spellcheck="false" required></label>
<label>Audiobookshelf password
<input id="password" type="password" autocomplete="current-password" required></label>
<details>
<summary>Use an API key instead</summary>
<label>Audiobookshelf API key
<input id="apikey" type="password" autocomplete="off" spellcheck="false"></label>
<p>For accounts that sign in without a password. An Audiobookshelf admin can make a key for your account.</p>
</details>
<div class="row">
<button id="connect" type="submit">Connect e-reader</button>
<button id="disconnect" type="button">Disconnect e-reader</button>
</div>
<p id="error" role="status"></p>
</form>
<p>Your password is only used to sign in to Audiobookshelf now and is not kept. Your e-reader gets a
password of its own. Connecting again replaces it.</p>
</section>
<section id="result" hidden>
<h1 id="result-title" tabindex="-1">Enter this on your e-reader</h1>
<dl>
<dt>Server address</dt>
<dd><code id="r-address"></code><button class="copy" type="button" data-of="r-address">Copy</button></dd>
<dt>User name</dt>
<dd><code id="r-username"></code><button class="copy" type="button" data-of="r-username">Copy</button></dd>
<dt>Password</dt>
<dd><code id="r-password"></code><button class="copy" type="button" data-of="r-password">Copy</button></dd>
</dl>
<p>The password is shown only once. If you lose it, connect again for a new one.</p>
<h2>CrossPoint</h2>
<ol>
<li>In Settings, open CrossPoint Sync and enter the three values above.</li>
<li>Set Server Type to KoSync and Document Matching to Binary.</li>
<li>Choose Authenticate. After that, use Sync Progress in a book.</li>
</ol>
<h2>KOReader</h2>
<ol>
<li>In a book, open Tools, then Progress sync, and set the custom sync server to the address.</li>
<li>Log in with the user name and password. Do not register.</li>
<li>Keep the document matching method on Binary.</li>
</ol>
<div id="books" hidden>
<h2>Get books on your e-reader</h2>
<p>Your e-reader can download from your library, <span id="per-week"></span> a week. Getting a book again
does not count. Add this as an OPDS catalog, with the same user name and password:</p>
<dl>
<dt>Library address</dt>
<dd><code id="r-library"></code><button class="copy" type="button" data-of="r-library">Copy</button></dd>
</dl>
<ol>
<li>CrossPoint: Settings, Connectivity, OPDS Servers, Add Server.</li>
<li>KOReader: the search menu, OPDS catalog, then the plus sign.</li>
</ol>
</div>
<p>Use the EPUB from Audiobookshelf without converting it, so both sides have the same book.</p>
</section>
</main>
<script>{_SCRIPT}</script>
</body>
</html>
"""


def _hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


CSP = (f"default-src 'none'; style-src {_hash(_STYLE)}; script-src {_hash(_SCRIPT)}; connect-src 'self'; "
       "form-action 'none'; base-uri 'none'; frame-ancestors 'none'")
