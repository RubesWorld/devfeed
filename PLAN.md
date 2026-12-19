# #12 Install devfeed on my phone like an app
Branch: agent/feat-12-install-like-app · Base: main · Spec: https://github.com/RubesWorld/devfeed/issues/12

## Done criteria
- [x] New `public/manifest.json` with: `name` "Dev Feed", `short_name` "Dev Feed", `id` "./", `start_url` "./", `scope` "./", `display` "standalone", `background_color` "#0d0d0d", `theme_color` "#0d0d0d", and `icons` for 192 and 512 PNG (`purpose: any`) plus a 512 PNG with `purpose: maskable`. No `orientation` key.
- [x] Every path in the manifest is relative: no leading `/` and no scheme. This makes it work at `/` locally and at `/devfeed/` on GitHub Pages.
- [x] New PNG files in `public/`: `icon-192.png` (192×192), `icon-512.png` (512×512), `icon-maskable-512.png` (512×512, glyph inside the central 80% safe zone), `apple-touch-icon.png` (180×180).
- [x] All icons are opaque and full-bleed square (the OS rounds the corners): a white ◆ on `#1a1a19`, matching the existing inline SVG favicon.
- [x] `public/index.html` `<head>` gains:
  - `<link rel="manifest" href="manifest.json">`
  - `<link rel="apple-touch-icon" href="apple-touch-icon.png">`
  - `<meta name="theme-color" content="#0d0d0d">`
  - `<meta name="apple-mobile-web-app-capable" content="yes">` and `<meta name="mobile-web-app-capable" content="yes">`
  - `<meta name="apple-mobile-web-app-title" content="Dev Feed">`
  - `<meta name="apple-mobile-web-app-status-bar-style" content="black">`
- [x] The viewport meta stays exactly as it is (no `viewport-fit=cover`), so content never goes under the notch or status bar.
- [x] The existing render/setView path updates the `theme-color` meta to `#0d0d0d` (feed) or `#f7f4ee` (shiplog), including on first render.
- [x] New `tests/test_manifest.py` (stdlib only) checks:
  - the manifest parses and has the required keys
  - every icon file exists, has a PNG signature, and its IHDR width/height match its declared `sizes`
  - every manifest path is relative
  - `index.html` references `manifest.json` and `apple-touch-icon.png`, and that file exists
- [x] `.github/workflows/check.yml` demo step also fetches `/manifest.json` and `/icon-192.png` from the demo server and gets 200 for both.
- [x] `.github/workflows/demo.yml` copies `manifest.json` and the icon PNGs into `site/` along with `index.html`.
- [x] README gets a short "On your phone" note: how to add to the home screen on iOS and Android. It also says Android Chrome only installs full-screen from HTTPS, e.g. `tailscale serve` in front of the default `127.0.0.1` bind; over plain http it makes a shortcut that opens with a URL bar.
- [x] `devfeed.py` is unchanged. `python3 -m py_compile devfeed.py && python3 -m unittest discover tests` passes.

## Edge cases → tests
- ~400px phone width, no horizontal scroll / nothing under status bar → tests/test_manifest.py::test_viewport_unchanged (no `viewport-fit=cover`) + manual: 400px emulation, no horizontal scroll
- Foldable ~673–904px, no orientation lock → tests/test_manifest.py::test_manifest_required_keys (asserts no `orientation` key) + manual: 720px/880px emulation, both views, header not clipped
- iPhone landscape with notch, content in safe area → tests/test_manifest.py::test_viewport_unchanged
- No pull-to-refresh in iOS standalone → manual: existing `setInterval(refresh, 60000)` and `visibilitychange` handler left untouched (diff review)
- Server unreachable → manual: existing "Could not load feed.json" banner unchanged; no service worker added (tests/test_manifest.py::test_no_service_worker greps index.html for `serviceWorker`)
- Separate iOS localStorage → accepted, no test (no code path)
- Stale icon/manifest after update → manual: `curl -sI` on manifest.json shows `Cache-Control: no-cache` (existing NoCacheHandler)
- Served under subpath `/devfeed/` → tests/test_manifest.py::test_manifest_paths_relative and ::test_index_links_relative
- Python 3.9 MIME types (`manifest.json`, not `.webmanifest`) → tests/test_manifest.py::test_manifest_filename_is_json + CI demo step curls `/manifest.json` on 3.9 and 3.13
- Android over plain http → README note (manual: read README "On your phone")
- External links open outside the app → manual: existing `target="_blank"` links unchanged
- Privacy: no repo data in manifest/icons, nothing served outside `public/` → tests/test_manifest.py::test_manifest_required_keys (exact key set) + `git diff main -- devfeed.py` empty
- First render sets theme-color, view switch updates it → tests/test_manifest.py::test_render_sets_theme_color (render() body sets theme-color before the `if (!feed) return`, with both colours) + manual: toggle Feed ↔ Ship Log in demo and inspect the meta

## Slices
- [x] 1. Icons + manifest + manifest tests: stdlib generator `tools/make_icons.py` (outside `public/`, zlib+struct PNG writer, geometric white ◆ on #1a1a19, maskable glyph within central 80%), committed PNGs, `public/manifest.json`, `tests/test_manifest.py` (manifest keys, no orientation, relative paths, PNG signature + IHDR sizes, opaque colour type, filename) | files: tools/make_icons.py, public/icon-192.png, public/icon-512.png, public/icon-maskable-512.png, public/apple-touch-icon.png, public/manifest.json, tests/test_manifest.py | done: `python3 -m py_compile devfeed.py && python3 -m unittest discover tests` | [local]
- [x] 2. Page head + dynamic theme-color: add the head tags, keep viewport byte-identical, set `meta[name=theme-color]` at the top of `render()` (before the `!feed` early return) so first render and `setView` both update it; tests for head refs, apple-touch-icon file existence, viewport unchanged, no service worker, theme-color in render | files: public/index.html, tests/test_manifest.py | done: `python3 -m unittest discover tests` and the CI "page script parses" extraction + `node --check` | [local]
- [x] 3. CI + Pages: check.yml demo step curls `/manifest.json` and `/icon-192.png` (`curl -sf`); demo.yml copies `manifest.json` and `*.png` into `site/` | files: .github/workflows/check.yml, .github/workflows/demo.yml | done: run `python3 devfeed.py demo --port 8399` in background, then `curl -sf http://127.0.0.1:8399/manifest.json | python3 -m json.tool` and `curl -sI http://127.0.0.1:8399/icon-192.png` shows 200 + image/png | [claude]
- [x] 4. README "On your phone" note (iOS Share → Add to Home Screen; Android Chrome install needs HTTPS, e.g. `tailscale serve` in front of the 127.0.0.1 bind; plain http gives a shortcut with a URL bar; iOS may keep an old icon until re-added) | files: README.md | done: `grep -n "On your phone" README.md` and `git diff main -- devfeed.py` is empty | [local]

## Log
- Spec checked against 637d62e: 2 commits since the spec, none conflict. (#14 touched public/index.html and README.md, but not the head, viewport, render/setView theme path or static-asset layout.)
- Session check: local session (no SSH_CONNECTION), nothing to warn.
- local-candidate: slice 1 | first-try pass: yes | ~190 lines
- local-candidate: slice 2 | first-try pass: yes | ~55 lines
- local-candidate: slice 4 | first-try pass: yes | ~12 lines
- Slice 3 verified locally: demo server returns 200 for /manifest.json and /icon-192.png (image/png, no-cache). Slice 2 tests were written together with the change, not seen failing first.
- Manual checks (400px/720px/880px emulation, view toggle in browser, iOS/Android install) not run unattended; left unticked.
- No ⚠️ slices: nothing touches `devfeed.py`, `serve`, the bind or served paths; new files are static assets under the existing `public/`.
