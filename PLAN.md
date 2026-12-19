# #11 Badge for work the agent handled on its own
Branch: agent/feat-11-auto-badge · Base: main · Spec: https://github.com/RubesWorld/devfeed/issues/11

## Done criteria
- [x] `auto_label` is a top-level config key with default `null` in `DEFAULTS`, listed in `config.example.json` as `null` and in the README config table. It works with or without a `board` block.
- [x] `fetch_repo` sets `"auto": true` on a merge item when the closed PR's REST `labels` include `auto_label`. No extra API calls are made.
- [x] `fetch_board` sets `"auto": true` on a card carrying `auto_label`. The label is removed from the card's `labels` chips, the same way `attention_label` is. The badge still shows when the label is also in `hide_labels`.
- [x] When `auto_label` is unset, empty or not a string, no item or card gets `auto`, and feed.json is otherwise unchanged.
- [ ] `public/index.html` shows an "auto" badge on merged timeline rows, merged Ship Log rows and board cards where `auto` is true. A missing `auto` key means no badge. The badge text is always the literal "auto", never the configured label name.
- [x] `digest_model` puts each repo's in-window auto merges into one away event of kind `auto` holding a ref list (ref + url each). The newest of those merges sets the event's sort position. At most 10 refs are shown, then `+N more`.
- [x] The grouped event counts as 1 toward the per-repo (`DIGEST_AWAY`, 10) and total (`DIGEST_AWAY_TOTAL`, 25) away-line caps.
- [x] All-clear digest: the summary sentence is unchanged and auto merges still count in its "N merges". Below it come the per-repo auto-merged lines, newest repo first, capped at `DIGEST_AWAY_TOTAL` lines with `+N more in other repos`. With no auto merges, the all-clear email is byte-identical to today's.
- [x] Text and HTML renderers both show the grouped line. In HTML every ref is escaped and linked only over https, using the existing `link()`/`chip()` helpers. `TAGS` gains `"auto": ("auto-merged", <colour>)`.
- [x] `devfeed.py demo` and `digest --demo` show it. The demo marks storefront `#142` and a new storefront merge `#141`, both within 24h, as auto, plus board card `#150`. `digest --demo` then shows one grouped storefront line with both refs.
- [x] Tests cover: label present/absent/unset in fetch parsing (mocked `gh`), chip removal, the `hide_labels` interaction, grouping, the 10-ref cap and `+N more`, cap accounting, the all-clear lines, and an unchanged digest when no item has `auto`.
- [x] Checks pass: `python3 -m py_compile devfeed.py && python3 -m unittest discover tests` on Python 3.9.

## Edge cases → tests
- `auto_label` unset / `null` / `""` / non-string → tests/test_auto_label.py::FetchRepoTest.test_label_off_values, FetchBoardTest.test_label_off_values
- Label configured but nothing carries it → tests/test_auto_label.py::FetchRepoTest.test_label_absent, tests/test_digest.py::AutoTest.test_no_auto_items_unchanged
- Old feed.json with no `auto` keys (incl. stale fallback) → tests/test_digest.py::AutoTest.test_missing_auto_key_is_manual; manual: page with an old feed shows no badge
- One auto merge in a repo → tests/test_digest.py::AutoTest.test_single_auto_merge_grouped
- More than 10 auto merges → tests/test_digest.py::AutoTest.test_ref_cap_and_more (newest first, `+N more`, still one line)
- Repo with both auto and manual merges → tests/test_digest.py::AutoTest.test_mixed_auto_and_manual_ordered_by_ts
- Cap accounting (per-repo 10, total 25) → tests/test_digest.py::AutoTest.test_group_counts_as_one_line
- All-clear with auto merges → tests/test_digest.py::AutoTest.test_all_clear_lines (+ cap `+N more in other repos`), tests/test_digest_html.py::AutoHtmlTest.test_all_clear_lines
- All-clear with no auto merges is byte-identical → tests/test_digest.py::AutoTest.test_all_clear_unchanged_without_auto, tests/test_digest_html.py::AutoHtmlTest.test_all_clear_unchanged_without_auto
- HTML refs escaped, https-only links → tests/test_digest_html.py::AutoHtmlTest.test_refs_escaped_and_https_only
- Exact, case-sensitive label match → tests/test_auto_label.py::FetchRepoTest.test_case_sensitive
- Card both `needs-human` and auto → tests/test_auto_label.py::FetchBoardTest.test_needs_human_and_auto; manual: page shows "needs you" then "auto"
- Label also in `hide_labels` → tests/test_auto_label.py::FetchBoardTest.test_hidden_label_still_auto
- Long titles at ~400px → manual: demo page at 400px, badge wraps with flags, no overflow
- Unicode label name → tests/test_auto_label.py::FetchBoardTest.test_unicode_label (compared only)
- Board moves in digest unchanged → tests/test_digest.py::AutoTest.test_moves_have_no_auto_marker
- Demo shows it → tests/test_auto_label.py::DemoTest.test_demo_marks_auto, tests/test_digest.py::AutoTest.test_demo_digest_grouped_line

## Slices
- [x] 1. Config + collector: `auto_label` in `DEFAULTS`, `fetch_repo`/`collect` mark merge items, `fetch_board` marks cards and drops the chip; `config.example.json`; README config table + board labels paragraph | files: devfeed.py, config.example.json, README.md, tests/test_auto_label.py | done: `python3 -m py_compile devfeed.py && python3 -m unittest tests.test_auto_label` | [local]
- [x] 2. Digest grouping: `digest_model` auto event + caps + all-clear lines, `away_text`, `render_digest`, `TAGS["auto"]`, `render_digest_html`; README digest paragraph | files: devfeed.py, README.md, tests/test_digest.py, tests/test_digest_html.py | done: `python3 -m unittest tests.test_digest tests.test_digest_html tests.test_digest_hostile tests.test_html_digest_hostile` | [local] ⚠️ email
- [x] 3. Demo data: storefront `#142` + new `#141` auto, card `#150` auto with `factory:auto` handled like a real card | files: devfeed.py, tests/test_auto_label.py, tests/test_digest.py | done: `python3 -m unittest discover tests` and `python3 devfeed.py digest --demo` shows `Storefront · auto-merged #142, #141` | [local]
- [x] 4. Page badge: Feed timeline merged rows, Ship Log merged rows (light theme), board card flags after "needs you"; CSS for both themes | files: public/index.html | done: `python3 devfeed.py demo` + browser check of Verify steps 1–2 at desktop and ~400px | [claude]

## Log
- Spec checked against 637d62e: 2 commits since the spec, none conflict. (#14 swipe adds `item`/`advance` to `fetch_board` and a transient "moving to…" flag that `openWorkRow` prepends ahead of all flags; the auto badge still follows "needs you" in the card's own flags.)
- Local session (no SSH), no tmux warning needed.
- Factory building through ⚠️ email (allowed for this repo)
- Slice 1: also touched tests/test_digest_hostile.py (a fetch_repo stub needed the new `auto_label` arg). Signatures: `fetch_repo(repo, since, auto_label=None)`, `fetch_board(board, auto_label=None)`.
- Slice 4: browser check NOT done (Playwright permission denied unattended). Verified only that the demo server's feed.json has `auto: true` and index.html serves the badge code. Manual: demo page at desktop and ~400px (timeline, Ship Log, card "needs you" then "auto").
- local-candidate: slice 3 | first-try pass: yes | ~30 lines
- ⚠️ slice 2 built unattended (risk:email)
- local-candidate: slice 2 | first-try pass: no (test fixture mistakes only) | ~110 lines
- local-candidate: slice 1 | first-try pass: no (stub signature in an old test) | ~60 lines
