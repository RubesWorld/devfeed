#!/usr/bin/env python3
"""devfeed — one page for what shipped and what's waiting, across all your GitHub repos.

A few commands, standard library only, GitHub access through the gh CLI:

    python3 devfeed.py collect   # fetch once and write public/feed.json
    python3 devfeed.py serve     # serve the page and re-collect every few minutes
                                 # (--no-collect if cron runs collect instead)
    python3 devfeed.py demo      # serve made-up data, no GitHub needed
    python3 devfeed.py digest    # collect once and email a morning digest
                                 # (--dry-run prints it, --demo renders made-up data)

Which repos to watch is discovered, not configured: every non-archived,
non-fork repo of each owner pushed within `active_days`, plus any `pin`ned in
config.json (which otherwise only holds display names, colour slots and
`hide`s). Per repo it fetches recent commits and merged PRs, open PRs (with
check and review state) and branches with recent commits but no PR yet, and
optionally one GitHub Projects board (which column each card is in, and since
when).

feed.json is regenerated wholesale each run, so there is no state to corrupt.
If any fetch fails the previous feed.json is left untouched rather than
overwritten with a partial view; the page shows "updated Xm ago" and turns it
red when it goes stale, so a broken collector is visible on the page itself.
"""

import argparse
import base64
import functools
import http.server
import json
import os
import re
import shutil
import smtplib
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from html import escape

ROOT = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(ROOT, "public")
OUT_PATH = os.path.join(PUBLIC, "feed.json")

DEFAULTS = {
    "bind": "127.0.0.1",
    "port": 8300,
    "interval_minutes": 5,
    "days": 30,
    "spark_days": 14,
    "active_days": 14,
    "hide": [],
    "ignore_branches": [],
    "board": None,
    "auto_label": None,
    "repos": [],
}

MAX_ITEMS_PER_REPO = 30
SLOTS = 8                 # colour slots in index.html
BRANCH_DAYS = 7           # a branch with no commit for this long is not "in progress"
BOARD_DONE_DAYS = 7       # Done cards older than this are history, not context
MAX_BOARD_CARDS = 500     # pages of 100 fetched until this many cards
SIZE_ORDER = ["xs", "s", "m", "l", "xl"]


def log(msg):
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"[{ts}] devfeed: {msg}", file=sys.stderr, flush=True)


def load_config(path):
    with open(path) as f:
        cfg = {**DEFAULTS, **json.load(f)}
    owners = cfg.get("owners") or cfg.get("owner")
    if not owners:
        sys.exit(f"{path}: set \"owner\" (a GitHub user or org) or \"owners\" (a list)")
    cfg["owners"] = [owners] if isinstance(owners, str) else list(owners)
    return cfg


def gh_bin():
    found = shutil.which("gh") or next(
        (p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh") if os.path.exists(p)), None)
    if not found:
        sys.exit("devfeed needs the GitHub CLI: https://cli.github.com, then `gh auth login`")
    return found


class EmptyRepo(RuntimeError):
    """GitHub answers 409 "Git Repository is empty." for a repo with no commits
    yet. That is a fact about the repo, not a failed fetch."""


def gh(*args, parse=True):
    r = subprocess.run([gh_bin(), *args], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        msg = f"gh {' '.join(args[:2])}: {r.stderr.strip()[:200]}"
        if "Git Repository is empty" in r.stderr:
            raise EmptyRepo(msg)
        raise RuntimeError(msg)
    return json.loads(r.stdout) if parse else r.stdout


def utc_cutoff(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def auto_name(auto_label):
    """The configured auto label, or None when unset, empty or not a string."""
    return auto_label if isinstance(auto_label, str) and auto_label else None


def fetch_repo(repo, since, auto_label=None):
    auto_label = auto_name(auto_label)
    # A freshly created repo has no commits, and GitHub says so with a 409.
    # Raising here would fail the whole run and freeze every other repo's feed.
    try:
        commits = gh("api", f"repos/{repo}/commits?per_page=60")
    except EmptyRepo:
        commits = []
    pulls = gh("api", f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=20")

    merges = []
    merged_prs = set()
    merged_titles = set()
    for pr in pulls:
        if not pr.get("merged_at"):
            continue
        ts = pr["merged_at"]
        if ts < since:
            continue
        merged_prs.add(pr["number"])
        merged_titles.add(pr["title"].strip())
        merge = {
            "type": "merge",
            "title": pr["title"],
            "ref": f"#{pr['number']}",
            "ts": ts,
            "url": pr["html_url"],
        }
        labels = pr.get("labels")
        if auto_label and isinstance(labels, list) and any(
                isinstance(l, dict) and l.get("name") == auto_label for l in labels):
            merge["auto"] = True
        merges.append(merge)

    pushes = []
    commit_ts = []
    for c in commits:
        ts = (c.get("commit", {}).get("committer") or {}).get("date", "")
        if not ts or ts < since:
            continue
        commit_ts.append(ts)
        msg = c["commit"]["message"].split("\n")[0]
        # Three shapes duplicate a PR's own merge entry: the merge commit
        # ("Merge pull request #N ..."), a squash commit ("... (#N)"), and —
        # for merge-commit PRs whose title is the branch commit's subject —
        # the branch commit itself. Skip all three from the item list; they
        # still count toward the sparkline via commit_ts.
        if msg.strip() in merged_titles:
            continue
        n = None
        if msg.startswith("Merge pull request #"):
            try:
                n = int(msg.split("#")[1].split()[0])
            except (IndexError, ValueError):
                pass
        elif msg.endswith(")") and "(#" in msg:
            try:
                n = int(msg.rsplit("(#", 1)[1][:-1])
            except ValueError:
                pass
        if n in merged_prs:
            continue
        pushes.append({
            "type": "push",
            "title": msg,
            "ref": c["sha"][:7],
            "ts": ts,
            "url": c["html_url"],
        })

    items = sorted(merges + pushes, key=lambda i: i["ts"], reverse=True)
    return items[:MAX_ITEMS_PER_REPO], commit_ts


OPEN_WORK_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    pullRequests(states: OPEN, first: 20, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number title url isDraft createdAt updatedAt headRefName reviewDecision
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
    refs(refPrefix: "refs/heads/", first: 20,
         orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) {
      nodes {
        name
        associatedPullRequests(first: 1) { totalCount }
        target { ... on Commit { committedDate messageHeadline url } }
      }
    }
  }
}
"""


def fetch_open_work(repo, ignored_branches):
    """Open PRs (what's waiting for review) and branches with recent commits
    but no PR yet (what's being built). Merged work is fetch_repo's job."""
    owner, name = repo.split("/")
    data = gh("api", "graphql", "-f", f"query={OPEN_WORK_QUERY}",
              "-F", f"owner={owner}", "-F", f"name={name}")["data"]["repository"]

    prs = []
    for pr in data["pullRequests"]["nodes"]:
        last = pr["commits"]["nodes"]
        rollup = last[0]["commit"]["statusCheckRollup"] if last else None
        prs.append({
            "title": pr["title"],
            "ref": f"#{pr['number']}",
            "url": pr["url"],
            "branch": pr["headRefName"],
            "draft": pr["isDraft"],
            "opened": pr["createdAt"],
            "ts": pr["updatedAt"],
            "review": pr["reviewDecision"],          # APPROVED / CHANGES_REQUESTED / None
            "checks": rollup["state"] if rollup else None,  # SUCCESS / FAILURE / PENDING / None
        })

    default = (data["defaultBranchRef"] or {}).get("name")
    cutoff = utc_cutoff(BRANCH_DAYS)
    # A branch with any PR is covered elsewhere: open ones are in prs, and
    # merged/closed ones are done even if nobody deleted the branch.
    branches = []
    for ref in data["refs"]["nodes"]:
        c = ref["target"] or {}
        ts = c.get("committedDate")
        if (ref["name"] == default or ref["name"] in ignored_branches
                or ref["associatedPullRequests"]["totalCount"] or not ts or ts < cutoff):
            continue
        branches.append({
            "title": c["messageHeadline"],
            "branch": ref["name"],
            "ts": ts,
            "url": f"https://github.com/{repo}/tree/{ref['name']}",
        })
    return prs, branches


BOARD_QUERY = """
query($owner: String!, $number: Int!, $after: String) {
  repositoryOwner(login: $owner) {
    ... on ProjectV2Owner {
      projectV2(number: $number) {
        title url
        field(name: "Status") {
          ... on ProjectV2SingleSelectField { options { name } }
        }
        items(first: 100, after: $after) {
          pageInfo { hasNextPage endCursor }
          nodes {
            id
            status: fieldValueByName(name: "Status") {
              ... on ProjectV2ItemFieldSingleSelectValue { name updatedAt }
            }
            content {
              ... on Issue {
                number title url state body
                repository { nameWithOwner }
                labels(first: 20) { nodes { name color } }
              }
            }
          }
        }
      }
    }
  }
}
"""


def fetch_board(board, auto_label=None):
    """A GitHub Projects board: every card not Done, plus cards Done in the last
    week. `since` is when the card moved into its current column, which is what
    "moved since you last looked" and "stuck in progress" are measured from."""
    nodes, after = [], None
    while True:
        args = ["api", "graphql", "-f", f"query={BOARD_QUERY}",
                "-F", f"owner={board['owner']}", "-F", f"number={board['number']}"]
        if after:
            args += ["-f", f"after={after}"]
        data = gh(*args)
        project = (data["data"]["repositoryOwner"] or {}).get("projectV2")
        if not project:
            raise RuntimeError(f"board {board['owner']}#{board['number']} not found "
                               "(gh needs the read:project scope: gh auth refresh -s read:project)")
        page = project["items"]
        nodes += page["nodes"]
        if not page["pageInfo"]["hasNextPage"] or len(nodes) >= MAX_BOARD_CARDS:
            break
        after = page["pageInfo"]["endCursor"]
    nu = board.get("next_up") or {}
    done = board.get("done_column", "Done")
    attention = board.get("attention_label", "needs-human")
    hidden_labels = set(board.get("hide_labels", []))
    auto_label = auto_name(auto_label)
    columns = [o["name"] for o in (project.get("field") or {}).get("options", [])
               if o["name"] != done]
    cutoff = utc_cutoff(BOARD_DONE_DAYS)
    cards = []
    for item in nodes:
        c, st = item["content"], item["status"]
        if not c or not c.get("number"):      # draft notes and PR cards: not tracked here
            continue
        status = st["name"] if st else "No status"
        since = st["updatedAt"] if st else None
        if status == done and (since or "") < cutoff:
            continue
        labels = c["labels"]["nodes"]
        repo = c["repository"]["nameWithOwner"]
        body = c.get("body") or ""
        touches = parse_paths(section(body, nu.get("touches_heading", "Touches")))
        listed = bool(touches)
        touches = touches or mentioned_paths(body)
        card = {
            "title": c["title"].strip(),
            "url": c["url"],
            "item": item["id"],      # the board item, for POST /api/advance
            "repo": c["repository"]["nameWithOwner"],
            "ref": f"#{c['number']}",
            "status": "Done" if status == done else status,
            "since": since,
            "closed": c["state"] != "OPEN",
            "needs_human": any(l["name"] == attention for l in labels),
            # The card's own labels, in GitHub's colours. The attention and auto
            # labels are shown as "needs you" / "auto" instead, so they aren't
            # repeated here.
            "labels": [{"name": l["name"], "color": l["color"]} for l in labels
                       if l["name"] != attention and l["name"] != auto_label
                       and l["name"] not in hidden_labels],
            # From the issue body, for next_up(): which cards this one builds on,
            # and which files it changes.
            "depends_on": parse_refs(section(body, nu.get("depends_heading", "Depends on")), repo),
            "touches": touches,
            "touches_listed": listed,
            "held": any(l["name"] == attention or held_label(l["name"], nu) for l in labels),
            "size": next((l["name"][len(nu.get("size_prefix", "size:")):] for l in labels
                          if l["name"].startswith(nu.get("size_prefix", "size:"))), None),
        }
        if auto_label and any(l["name"] == auto_label for l in labels):
            card["auto"] = True
        cards.append(card)
    return {
        "title": board.get("title") or project["title"],
        "url": project["url"],
        "columns": columns,
        "active_columns": board.get("active_columns", columns[-2:]),
        "count_only_columns": board.get("count_only_columns", []),
        # Which column a swipe may move a card to, from which (see advance()).
        "advance": {k: r["to"] for k, r in advance_rules(board).items()
                    if k in columns and r["to"] in columns + [done]},
        "cards": cards,
    }


# ------------------------------------------------------------------ next up
# Feature priority is the owner's call (the order of the board's columns says
# it). What the board doesn't show is structure: which card others stand on,
# and which cards will collide. next_up() answers "what should go next so the
# rest gets easier", per repo, from two optional sections in each issue body:
#
#   ## Depends on            ## Touches
#   - #12: needs its table   - `src/db/schema.ts`
#                            - `src/app/connect/`

def section(body, heading):
    """The lines under `## <heading>` in a markdown body, up to the next heading."""
    m = re.search(r"^#{2,3}\s*" + re.escape(heading) + r"\s*$(.*?)(?=^#{1,3}\s|\Z)",
                  body, re.M | re.S | re.I)
    return m.group(1) if m else ""


def parse_refs(text, repo):
    """`#12`, `owner/name#12` -> ["owner/name#12", ...], in order, no duplicates."""
    refs = []
    for owner_repo, n in re.findall(r"(?:([\w.-]+/[\w.-]+))?#(\d+)", text):
        ref = f"{owner_repo or repo}#{n}"
        if ref not in refs:
            refs.append(ref)
    return refs


def parse_paths(text):
    """One path per bullet: the first `backticked` span, else the first word."""
    paths = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith(("-", "*")):
            continue
        line = line[1:].strip()
        m = re.search(r"`([^`]+)`", line)
        p = (m.group(1) if m else (line.split() or [""])[0]).strip().lstrip("./")
        if p and p.lower() != "none" and ("/" in p or "." in p) and p not in paths:
            paths.append(p)
    return paths


def mentioned_paths(body):
    """Fallback for issues without a Touches section: `backticked` spans that
    look like repo paths (have a slash), minus URLs and :line suffixes."""
    paths = []
    for span in re.findall(r"`([^`\s]+)`", body):
        p = re.sub(r":\d+(-\d+)?$", "", span).lstrip("./")
        if ("/" in p and "://" not in span and re.fullmatch(r"[\w.\-/\[\]]+", p)
                and p not in paths):
            paths.append(p)
    return paths


def held_label(name, nu):
    """hold_labels entries ending in ':' match as a prefix (`risk:` holds `risk:auth`)."""
    return any(name.startswith(h) if h.endswith(":") else name == h
               for h in nu.get("hold_labels", []))


def overlaps(a, b, nested):
    a, b = a.rstrip("/"), b.rstrip("/")
    return a == b or (nested and (a.startswith(b + "/") or b.startswith(a + "/")))


def shared_paths(x, y):
    """Paths both cards change. A directory covers the files under it only when
    both cards list it under Touches; paths guessed from the body (a passing
    mention of `src/app/`) only count when they're the same file."""
    nested = x.get("touches_listed") and y.get("touches_listed")
    return [p for p in x["touches"] if any(overlaps(p, q, nested) for q in y["touches"])]


def next_up(board, cfg_board):
    """Per repo: the card to build next and why, cards waiting on unfinished
    work, held cards that others wait on, and pairs that shouldn't be built at
    the same time because they change the same files."""
    nu = cfg_board.get("next_up") or {}
    columns, active = board["columns"], board["active_columns"]
    first_active = min((columns.index(c) for c in active if c in columns), default=len(columns))
    candidates_cols = nu.get("columns") or columns[max(first_active - 1, 0):first_active]
    key = lambda c: c["repo"] + c["ref"]
    open_cards = {key(c): c for c in board["cards"] if c["status"] != "Done" and not c["closed"]}

    dependents = {}
    for c in open_cards.values():
        for d in c["depends_on"]:
            dependents.setdefault(d, []).append(key(c))

    def unblocks(k):
        seen, todo = [], list(dependents.get(k, []))
        while todo:
            n = todo.pop(0)
            if n not in seen and n != k:
                seen.append(n)
                todo += dependents.get(n, [])
        return seen

    def short(k, repo):
        return k[len(repo):] if k.startswith(repo + "#") else k

    def brief(c):
        return {"ref": c["ref"], "title": c["title"], "url": c["url"], "status": c["status"],
                "item": c.get("item")}

    out = []
    for repo in sorted({c["repo"] for c in open_cards.values()}):
        cards = [c for c in open_cards.values() if c["repo"] == repo]
        cands = [c for c in cards if c["status"] in candidates_cols]
        ready, waiting, held = [], [], []
        for c in cands:
            blockers = [d for d in c["depends_on"] if d in open_cards]
            row = dict(brief(c), unblocks=[short(k, repo) for k in unblocks(key(c))],
                       shares=[], blocked_by=[short(d, repo) for d in blockers])
            for other in cards:
                if other is not c and shared_paths(c, other):
                    row["shares"].append({"ref": short(key(other), repo),
                                          "paths": shared_paths(c, other)})
            size = c.get("size")
            row["_rank"] = (-len(row["unblocks"]), -len(row["shares"]),
                            SIZE_ORDER.index(size) if size in SIZE_ORDER else 2,
                            -columns.index(c["status"]), c.get("since") or "")
            (waiting if blockers else held if c["held"] else ready).append(row)
        for rows in (ready, held):
            rows.sort(key=lambda r: r["_rank"])

        # Pairs in candidate or active columns changing the same files, unless
        # one already builds on the other (then the order is decided).
        busy = [c for c in cards if c["status"] in candidates_cols or c["status"] in active]
        conflicts = []
        for i, x in enumerate(busy):
            for y in busy[i + 1:]:
                if key(y) in x["depends_on"] or key(x) in y["depends_on"]:
                    continue
                paths = shared_paths(x, y)
                if paths:
                    conflicts.append({"a": brief(x), "b": brief(y), "paths": paths})

        top = ready[0]["ref"] if ready else None
        conflicts.sort(key=lambda p: top not in (p["a"]["ref"], p["b"]["ref"]))
        for r in ready + held + waiting:
            r.pop("_rank", None)
        if ready or waiting or conflicts or any(h["unblocks"] for h in held):
            out.append({
                "repo": repo,
                "build_next": ready[0] if ready else None,
                "then": [{"ref": r["ref"], "title": r["title"]} for r in ready[1:3]],
                "needs_you": [h for h in held if h["unblocks"]][:2],
                "waiting": waiting[:3],
                "conflicts": conflicts[:3],
            })
    return out


def discover(cfg):
    """Repos to show: recently pushed ones plus pins, minus hides, most recent first."""
    overrides = {r["repo"]: r for r in cfg["repos"]}
    hidden = set(cfg["hide"])
    cutoff = utc_cutoff(cfg["active_days"])
    pushed = {}
    for owner in cfg["owners"]:
        listed = gh("repo", "list", owner, "--limit", "200", "--no-archived", "--source",
                    "--json", "nameWithOwner,pushedAt")
        # GitHub sometimes answers with an empty list instead of an error. Treat
        # it as a failed fetch, or pins alone would replace a good feed.
        if not listed:
            raise RuntimeError(f"gh repo list {owner}: no repos returned; keeping the previous feed")
        for r in listed:
            pushed[r["nameWithOwner"]] = r["pushedAt"]
    names = {n for n, ts in pushed.items() if ts and ts >= cutoff}
    names |= {n for n, o in overrides.items() if o.get("pin")}
    names -= hidden
    return [
        {
            "repo": n,
            "display": overrides.get(n, {}).get("display") or n.split("/")[1],
            # Pinned slot if configured, else derived from the name, so a repo
            # keeps its colour however the list reorders.
            "slot": overrides.get(n, {}).get("slot") or zlib.crc32(n.encode()) % SLOTS + 1,
        }
        for n in sorted(names, key=lambda n: pushed.get(n) or "", reverse=True)
    ]


def daily_counts(commit_ts, days):
    """Commit counts per local day for the sparkline, oldest first."""
    today = datetime.now().astimezone().date()
    buckets = {today - timedelta(days=n): 0 for n in range(days)}
    for ts in commit_ts:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().date()
        if d in buckets:
            buckets[d] += 1
    return [buckets[d] for d in sorted(buckets)]


def collect(cfg):
    # Stamped before fetching, so anything that lands mid-run falls in the next digest's window.
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    since = utc_cutoff(cfg["days"])
    ignored = set(cfg["ignore_branches"])

    repos_out = []
    for r in discover(cfg):
        items, commit_ts = fetch_repo(r["repo"], since, cfg.get("auto_label"))
        open_prs, branches = fetch_open_work(r["repo"], ignored)
        repos_out.append({
            "repo": r["repo"],
            "display": r["display"],
            "slot": r["slot"],
            "last_activity": max([i["ts"] for i in items[:1] + open_prs + branches],
                                 default=None),
            "spark": daily_counts(commit_ts, cfg["spark_days"]),
            "items": items,
            "open_prs": open_prs,
            "branches": branches,
        })

    feed = {
        "generated_at": generated_at,
        "interval_minutes": cfg["interval_minutes"],
        "spark_days": cfg["spark_days"],
        "days": cfg["days"],
        "repos": repos_out,
        "board": fetch_board(cfg["board"], cfg.get("auto_label")) if cfg.get("board") else None,
    }
    if feed["board"]:
        feed["next_up"] = next_up(feed["board"], cfg["board"])
    os.makedirs(PUBLIC, exist_ok=True)
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(feed, f)
    os.replace(tmp, OUT_PATH)

    total = sum(len(r["items"]) for r in repos_out)
    prs = sum(len(r["open_prs"]) for r in repos_out)
    log(f"feed regenerated ({len(repos_out)} repos, {total} items, {prs} open PRs)")


def collect_safely(cfg):
    try:
        collect(cfg)
        return True
    except Exception as e:
        log(f"ERROR: {e}")
        return False


DEMO_AUTO_LABEL = "factory:auto"
DEMO_AUTO_MERGES = {("acme/storefront", "#142"), ("acme/storefront", "#141")}


def demo_feed():
    """A made-up feed with timestamps relative to now, for trying the page
    (and taking screenshots) without a GitHub account."""
    now = datetime.now(timezone.utc)

    def ago(hours):
        return (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def item(kind, title, ref, hours, repo):
        url = f"https://github.com/{repo}/" + ("pull/" + ref[1:] if kind == "merge" else "commit/" + ref)
        return {"type": kind, "title": title, "ref": ref, "ts": ago(hours), "url": url}

    projects = [
        ("acme/storefront", "Storefront", 1, [
            ("merge", "Checkout: remember the last shipping address", "#142", 2),
            ("push", "Tighten the cart drawer on small screens", "a1c9e02", 5),
            ("merge", "Order confirmation emails in plain text", "#141", 6),
            ("merge", "Stripe webhooks retry with backoff", "#139", 26),
            ("push", "Seed data for the holiday collection", "77de1b4", 50),
        ], [("Product reviews with photos", "#145", 30, "PENDING", None)],
           [("Wishlist sharing links", "feat/wishlist-share", 8)]),
        ("acme/mobile", "Mobile app", 3, [
            ("merge", "Offline mode for saved lists", "#58", 4),
            ("push", "Bump Expo SDK", "3f0a9c1", 28),
            ("merge", "Push notification opt-in screen", "#55", 74),
        ], [("Dark mode for settings", "#60", 200, "FAILURE", None)], []),
        ("acme/api", "API", 4, [
            ("merge", "Rate limit the search endpoint", "#311", 20),
            ("push", "Log slow queries over 200 ms", "c45e7d0", 30),
            ("push", "Drop the legacy v1 auth route", "9b1d3aa", 98),
        ], [("Postgres 17 upgrade", "#314", 6, "SUCCESS", "APPROVED")], []),
        ("acme/docs", "Docs", 5, [
            ("push", "Quickstart rewrite", "e0d2b77", 240),
        ], [], []),
    ]
    repos = []
    for repo, display, slot, items, prs, branches in projects:
        its = [item(k, t, r, h, repo) for k, t, r, h in items]
        for it in its:
            if (repo, it["ref"]) in DEMO_AUTO_MERGES:
                it["auto"] = True
        open_prs = [{"title": t, "ref": r, "url": f"https://github.com/{repo}/pull/{r[1:]}",
                     "branch": "feat/" + r[1:], "draft": False, "opened": ago(h), "ts": ago(h / 2),
                     "review": rv, "checks": ck} for t, r, h, ck, rv in prs]
        brs = [{"title": t, "branch": b, "ts": ago(h),
                "url": f"https://github.com/{repo}/tree/{b}"} for t, b, h in branches]
        spark = [zlib.crc32(f"{repo}{d}".encode()) % 5 for d in range(14)]
        repos.append({"repo": repo, "display": display, "slot": slot,
                      "last_activity": its[0]["ts"], "spark": spark, "items": its,
                      "open_prs": open_prs, "branches": brs})
    feature, bug, grey = ("feature", "a2eeef"), ("bug", "d73a4a"), "ededed"
    # (depends on, touches) per card, for Next up.
    structure = {
        "#150": ([], ["src/checkout/"]),
        "#151": ([], ["src/checkout/", "src/db/schema.ts"]),
        "#152": (["acme/storefront#151"], ["src/orders/"]),
        "#153": (["acme/storefront#151"], ["src/account/credit.tsx"]),
        "#62": ([], ["src/lists/"]),
        "#61": (["acme/mobile#62"], ["src/widgets/"]),
    }
    cards = [
        ("Gift cards at checkout", "acme/storefront", "#150", "In Progress", 90, False,
         [feature, ("size:m", grey), ("payments", "fbca04"), (DEMO_AUTO_LABEL, "0e8a16")]),
        ("Saved payment methods", "acme/storefront", "#151", "Ready", 20, False,
         [feature, ("size:s", grey), ("payments", "fbca04")]),
        ("One-click reorder", "acme/storefront", "#152", "Inbox", 60, False, [feature]),
        ("Pay with store credit", "acme/storefront", "#153", "Inbox", 70, False, [feature]),
        ("Product reviews with photos", "acme/storefront", "#144", "Review", 30, False,
         [feature, ("size:l", grey)]),
        ("Decide on a search provider", "acme/api", "#309", "Ready", 40, True,
         [("question", "d876e3")]),
        ("Crash when a saved list is empty", "acme/mobile", "#62", "Ready", 10, False,
         [bug, ("priority:high", "b60205")]),
        ("Widget for the home screen", "acme/mobile", "#61", "Inbox", 200, False,
         [feature, ("design", "0e8a16"), ("ios", "5319e7"), ("android", "1d76db")]),
        ("Rate limit the search endpoint", "acme/api", "#305", "Done", 20, False, [feature]),
    ]
    board = {"title": "Roadmap", "url": "https://github.com/orgs/acme/projects/1",
             "columns": ["Inbox", "Ready", "In Progress", "Review"],
             "active_columns": ["In Progress", "Review"],
             "advance": {"Inbox": "Ready"},
             "cards": [{"title": t, "url": f"https://github.com/{r}/issues/{n[1:]}", "repo": r,
                        "item": f"demo-{r.split('/')[1]}-{n[1:]}",
                        "ref": n, "status": st, "since": ago(h), "closed": st == "Done",
                        "needs_human": nh,
                        # Like fetch_board: the auto label becomes the badge, not a chip.
                        "labels": [{"name": ln, "color": lc} for ln, lc in labels
                                   if ln != DEMO_AUTO_LABEL],
                        **({"auto": True} if any(ln == DEMO_AUTO_LABEL for ln, _ in labels) else {}),
                        "depends_on": structure.get(n, ([], []))[0],
                        "touches": structure.get(n, ([], []))[1],
                        "touches_listed": n in structure, "held": nh,
                        "size": next((ln[5:] for ln, _ in labels if ln.startswith("size:")), None)}
                       for t, r, n, st, h, nh, labels in cards]}
    return {"generated_at": ago(0), "interval_minutes": 5, "spark_days": 14, "days": 30,
            "repos": repos, "board": board, "next_up": next_up(board, {}), "demo": True}


DIGEST_TITLE = 80         # characters before a title is cut with …
DIGEST_WAITING = 5        # waiting items shown per repo
DIGEST_AWAY = 10          # "while you were away" items shown per repo
DIGEST_REPOS = 15
DIGEST_AWAY_TOTAL = 25    # "while you were away" lines across all repos
DIGEST_AUTO_REFS = 10     # refs listed on a repo's auto-merged line


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def local_time(dt):
    return dt.astimezone().strftime("%a %d %b %H:%M")


def pr_verb(p):
    if p.get("review") == "CHANGES_REQUESTED" or p.get("checks") == "FAILURE":
        return "fix"
    if p.get("review") == "APPROVED" and p.get("checks") == "SUCCESS":
        return "merge"
    return "review"


def digest_model(feed, since, now, active_days=7, stale_hours=None):
    """Everything the digest shows, as plain data, from a feed and the window
    start. Pure: no I/O. The text and HTML renderers both read this."""
    end = parse_ts(feed["generated_at"])
    active_cutoff = now - timedelta(days=active_days)
    board = feed.get("board") or {}
    build_next = {n["repo"]: n["build_next"] for n in feed.get("next_up") or [] if n.get("build_next")}

    def cut(title):
        return title if len(title) <= DIGEST_TITLE else title[:DIGEST_TITLE - 1] + "…"

    def row(kind, ref, title, url):
        return {"kind": kind, "ref": ref, "title": cut(title), "url": url}

    def in_window(s):
        return bool(s) and since < parse_ts(s) <= end

    # Cards can name repos the feed doesn't list (no recent pushes), so
    # everything is keyed by repo name, with the feed's entry when there is one.
    repos = {r["repo"]: r for r in feed["repos"]}
    blocks = {}

    def block(name):
        if name not in blocks:
            r = repos.get(name) or {"repo": name, "display": name.split("/")[-1], "slot": SLOTS,
                                    "last_activity": None, "items": [], "open_prs": [],
                                    "branches": []}
            blocks[name] = {"repo": r, "waiting": [], "away": []}
        return blocks[name]

    def head(r):
        return {"repo": r["repo"], "display": r["display"], "slot": r.get("slot") or SLOTS,
                "url": f"https://github.com/{r['repo']}"}

    counts = {"merge": 0, "pr": 0, "move": 0}
    for r in feed["repos"]:
        b = block(r["repo"])
        autos = []
        for p in r["open_prs"]:
            if not p["draft"]:
                b["waiting"].append(row(pr_verb(p), p["ref"], p["title"], p["url"]))
        for i in r["items"]:
            if i["type"] == "merge" and in_window(i["ts"]):
                counts["merge"] += 1
                if i.get("auto") is True:
                    autos.append((i["ts"], {"ref": i["ref"], "url": i["url"]}))
                else:
                    b["away"].append((i["ts"], row("merged", i["ref"], i["title"], i["url"])))
        if autos:
            # One line per repo: the newest auto merge sets where it sorts.
            autos.sort(key=lambda a: a[0], reverse=True)
            b["away"].append((autos[0][0], {
                "kind": "auto", "refs": [a[1] for a in autos[:DIGEST_AUTO_REFS]],
                "more": max(len(autos) - DIGEST_AUTO_REFS, 0)}))
        for p in r["open_prs"]:
            if in_window(p.get("opened")):
                b["away"].append((p["opened"], row("new PR", p["ref"], p["title"], p["url"])))
                counts["pr"] += 1
    for c in board.get("cards") or []:
        if c.get("needs_human") and c["status"] != "Done" and not c["closed"]:
            block(c["repo"])["waiting"].append(row("issue", c["ref"], c["title"], c["url"]))
        if in_window(c.get("since")):
            block(c["repo"])["away"].append((c["since"], row("moved", c["ref"], c["status"], c["url"])))
            counts["move"] += 1

    waiting_total = sum(len(b["waiting"]) for b in blocks.values())
    day = now.astimezone().strftime("%a %d %b")
    model = {
        "subject": f"devfeed: {waiting_total} need you · {day}" if waiting_total
        else f"devfeed: all clear · {day}",
        "day": day, "since": local_time(since), "stale_hours": stale_hours,
        "waiting_total": waiting_total, "summary": None,
        "repos": [], "more_repos": 0, "quiet": [], "more_quiet": 0, "away": [],
        "auto": [], "more_auto": 0,
    }
    if not waiting_total:
        if any(counts.values()):
            parts = [f"{counts['merge']} merge{'s' * (counts['merge'] != 1)}",
                     f"{counts['pr']} new PR{'s' * (counts['pr'] != 1)}",
                     f"{counts['move']} board move{'s' * (counts['move'] != 1)}"]
            model["summary"] = f"Nothing needs you. Since {model['since']}: {', '.join(parts)}."
        else:
            model["summary"] = f"Nothing needs you, and nothing changed since {model['since']}."
        # The all-clear email lists only what handled itself: one line per repo.
        grouped = [(e_ts, b, e) for b in blocks.values() for e_ts, e in b["away"] if e["kind"] == "auto"]
        grouped.sort(key=lambda g: g[0], reverse=True)
        model["auto"] = [{**head(b["repo"]), "event": e} for _, b, e in grouped[:DIGEST_AWAY_TOTAL]]
        model["more_auto"] = max(len(grouped) - DIGEST_AWAY_TOTAL, 0)
        return model

    def recent(b):
        return b["repo"]["last_activity"] or ""

    active = [b for b in blocks.values() if b["waiting"]
              or (b["repo"]["last_activity"] and parse_ts(b["repo"]["last_activity"]) >= active_cutoff)]
    active.sort(key=recent, reverse=True)
    active.sort(key=lambda b: not b["waiting"])
    full, quiet = [], []
    for b in active:
        r = b["repo"]
        # Next only when it says something the waiting rows don't: a waiting PR
        # would just repeat the first row, so it's the build-next card or nothing.
        bn = build_next.get(r["repo"])
        nxt = row("build", bn["ref"], bn["title"], bn["url"]) \
            if bn and not any(not p["draft"] for p in r["open_prs"]) else None
        if not b["waiting"] and not nxt:
            quiet.append(head(r))
            continue
        last = (r["branches"][:1] and r["branches"][0]) or (r["items"][:1] and r["items"][0])
        left_off = {"title": cut(last["title"]), "where": last.get("branch") or last["ref"],
                    "url": last["url"]} if last else None
        full.append({**head(r), "left_off": left_off, "next": nxt,
                     "waiting_count": len(b["waiting"]),
                     "waiting": b["waiting"][:DIGEST_WAITING],
                     "more": max(len(b["waiting"]) - DIGEST_WAITING, 0)})
    model["repos"], model["more_repos"] = full[:DIGEST_REPOS], max(len(full) - DIGEST_REPOS, 0)
    model["quiet"], model["more_quiet"] = quiet[:DIGEST_REPOS], max(len(quiet) - DIGEST_REPOS, 0)

    away = [b for b in blocks.values() if b["away"]]
    away.sort(key=lambda b: max(a[0] for a in b["away"]), reverse=True)
    room, model["more_away"] = DIGEST_AWAY_TOTAL, 0
    for b in away:
        events = [e for _, e in sorted(b["away"], key=lambda a: a[0], reverse=True)]
        shown = events[:min(DIGEST_AWAY, room)]
        if not shown:
            model["more_away"] += len(events)
            continue
        room -= len(shown)
        model["away"].append({**head(b["repo"]), "events": shown,
                              "more": len(events) - len(shown)})
    return model


def away_text(e):
    if e["kind"] == "auto":
        more = f" +{e['more']} more" if e["more"] else ""
        return f"auto-merged {', '.join(r['ref'] for r in e['refs'])}{more}"
    if e["kind"] == "moved":
        return f"{e['ref']} → {e['title']}"
    return f"{e['kind']} {e['ref']} {e['title']}"


def row_text(w):
    return f"{w['ref']} {w['title']}" if w["kind"] == "issue" else f"{w['kind']} {w['ref']} {w['title']}"


def render_digest(feed, since, now, active_days=7, stale_hours=None):
    """The digest email as (subject, plain-text body). Pure: no I/O."""
    m = digest_model(feed, since, now, active_days, stale_hours)
    lines = [f"Couldn't refresh from GitHub; this is {stale_hours}h old."] \
        if stale_hours is not None else []
    if m["summary"]:
        lines.append(m["summary"])
        lines += [f"{a['display']} · {away_text(a['event'])}" for a in m["auto"]]
        if m["more_auto"]:
            lines.append(f"+{m['more_auto']} more in other repos")
        return m["subject"], "\n".join(lines) + "\n"
    if lines:
        lines.append("")
    for r in m["repos"]:
        waiting = f" · {r['waiting_count']} waiting" if r["waiting_count"] else ""
        lines.append(f"{r['display']} ({r['repo']}){waiting}")
        if r["left_off"]:
            lines.append(f"  Left off: {r['left_off']['title']} ({r['left_off']['where']})")
        if r["next"]:
            lines += [f"  Next: {row_text(r['next'])}", f"    {r['next']['url']}"]
        for w in r["waiting"]:
            lines += [f"  - {row_text(w)}", f"    {w['url']}"]
        if r["more"]:
            lines.append(f"  +{r['more']} more")
        lines.append("")
    if m["more_repos"]:
        lines += [f"+{m['more_repos']} more repos", ""]
    if m["quiet"]:
        more = f" +{m['more_quiet']} more" if m["more_quiet"] else ""
        lines += [f"Also active: {', '.join(q['display'] for q in m['quiet'])}{more}", ""]

    lines.append(f"While you were away (since {m['since']})")
    for a in m["away"]:
        lines += [f"  {a['display']} · {away_text(e)}" for e in a["events"]]
        if a["more"]:
            lines.append(f"  {a['display']} · +{a['more']} more")
    if m["more_away"]:
        lines.append(f"  +{m['more_away']} more in other repos")
    if not m["away"]:
        lines.append("  Nothing changed.")
    return m["subject"], "\n".join(lines) + "\n"


# The page's dark Feed view (public/index.html), as inline styles: email
# clients drop <style> blocks and external fonts often enough not to rely on
# them. The sans stack is set once on the wrapper and inherited.
INK, INK2, MUTED, PAGE, SURFACE, GRID = "#ffffff", "#c3c2b7", "#898781", "#0d0d0d", "#1a1a19", "#2c2c2a"
GOOD, CRITICAL, WARN, NEW = "#0ca30c", "#d03b3b", "#c98500", "#3987e5"
SLOT_DARK = {1: "#3987e5", 2: "#d95926", 3: "#199e70", 4: "#c98500",
             5: "#9b6fe0", 6: "#d9468f", 7: "#2fa7b8", 8: "#8a9a3a"}
SANS = "'Space Grotesk',system-ui,-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
MONO = "'IBM Plex Mono',ui-monospace,Menlo,Consolas,monospace"
CHIP_MONO = "'IBM Plex Mono',Menlo,monospace"   # short: chips repeat on every row
TAGS = {"review": ("review", NEW), "fix": ("fix", CRITICAL), "merge": ("merge", GOOD),
        "issue": ("needs you", WARN), "build": ("build next", MUTED),
        "merged": ("merged", GOOD), "new PR": ("new PR", NEW), "moved": ("moved", MUTED),
        "auto": ("auto-merged", INK2)}
TABLE = 'width="100%" cellpadding="0" cellspacing="0" role="presentation"'


def slot_color(slot):
    try:
        n = int(slot or SLOTS)  # config.json may say "3" or 2.5
    except (TypeError, ValueError):
        n = SLOTS
    return SLOT_DARK[(n - 1) % SLOTS + 1]


def tint(color, alpha=0.18, bg=SURFACE):
    """`color` laid over `bg` at `alpha`, as a solid hex (no rgba in email)."""
    c, b = (tuple(int(h[i:i + 2], 16) for i in (1, 3, 5)) for h in (color, bg))
    return "#" + "".join(f"{round(x * alpha + y * (1 - alpha)):02x}" for x, y in zip(c, b))


def link(text, url, color, schemes=("https://",)):
    """Escaped link text; the href only for the allowed schemes, else plain text."""
    if url.startswith(schemes):
        return f'<a href="{escape(url)}" style="color:{color};text-decoration:none">{escape(text)}</a>'
    return f'<span style="color:{color}">{escape(text)}</span>'


def chip(text, color, bg=None):
    """A small mono label: bordered like the page's pills, or filled like its #ref badges."""
    look = f"background:{bg}" if bg else f"border:1px solid {color}"
    return (f'<span style="padding:1px 6px;{look};border-radius:4px;font:11px {CHIP_MONO};'
            f'color:{color}">{escape(text).replace(" ", "&nbsp;")}</span>')


def tag(kind):
    return chip(*TAGS[kind])


def render_digest_html(feed, since, now, active_days=7, stale_hours=None, page_url=None):
    """The digest email's HTML part, styled like the page's Feed view: tables
    and inline styles only, every string escaped, https links only. Pure."""
    m = digest_model(feed, since, now, active_days, stale_hours)
    out = []
    add = out.append
    meta = f"font:12px/1.5 {MONO};color:{MUTED}"
    if page_url and page_url.startswith(("https://", "http://")):
        opened = " · " + link("open devfeed ↗", page_url, INK2, ("https://", "http://"))
    else:
        opened = ""
    dot = CRITICAL if m["waiting_total"] else GOOD
    pill = f"{m['waiting_total']} need you" if m["waiting_total"] else "all clear"
    add(f'<tr><td style="padding:0 0 18px"><table {TABLE}><tr><td width="38">'
        f'<div style="width:36px;line-height:36px;text-align:center;background:{SURFACE};'
        f'border:1px solid {GRID};border-radius:9px;font-size:18px">◆</div></td>'
        f'<td style="padding-left:10px"><div style="font-size:19px;font-weight:600;line-height:1.2">Dev Feed</div>'
        f'<div style="{meta}">{escape(m["day"])}{opened}</div></td>'
        f'<td align="right" style="white-space:nowrap"><span style="display:inline-block;padding:5px 11px;'
        f'background:{SURFACE};border:1px solid {GRID};border-radius:99px;font:12px {MONO};color:{INK2}">'
        f'<span style="color:{dot}">●</span> {pill}</span></td></tr></table></td></tr>')
    if stale_hours is not None:
        add(f'<tr><td style="padding:0 0 12px;font-size:13px;color:{CRITICAL}">'
            f'{escape(f"Couldn{chr(39)}t refresh from GitHub; this is {stale_hours}h old.")}</td></tr>')

    card = f'{TABLE} bgcolor="{SURFACE}" style="background:{SURFACE};border:1px solid {GRID};border-radius:10px'
    if m["summary"]:
        add(f'<tr><td><table {card}"><tr><td style="padding:16px;font-size:14px;color:{INK2}">'
            f'{escape(m["summary"])}</td></tr></table></td></tr>')

    line = f"border-top:1px solid {GRID}"
    for r in m["repos"]:
        slot = slot_color(r["slot"])
        count = (f'<td align="right" style="padding:13px 16px 4px 0;font:12px {MONO};color:{WARN};'
                 f'white-space:nowrap">{r["waiting_count"]} waiting</td>') if r["waiting_count"] else "<td></td>"
        rows = [f'<tr><td colspan="2" style="padding:13px 0 4px 14px;font-size:16px;font-weight:600">'
                f'{link(r["display"], r["url"], INK)}</td>{count}</tr>']
        if r["left_off"]:
            lo = r["left_off"]
            rows.append(f'<tr><td colspan="3" style="padding:0 16px 10px 14px;{meta}">Left off '
                        f'{link(lo["title"], lo["url"], INK2)} · {escape(lo["where"])}</td></tr>')
        for w in ([r["next"]] if r["next"] else []) + r["waiting"]:
            rows.append(f'<tr><td width="1" nowrap valign="top" style="padding:9px 10px 9px 14px;{line}">'
                        f'{tag(w["kind"])}</td><td valign="top" style="padding:8px 0;{line};font-size:14px">'
                        f'{link(w["title"], w["url"], INK)}</td><td width="1" nowrap valign="top" '
                        f'style="padding:9px 16px 9px 10px;{line}">{chip(w["ref"], slot, tint(slot))}</td></tr>')
        if r["more"]:
            rows.append(f'<tr><td colspan="3" style="padding:8px 14px;{line};{meta}">+{r["more"]} more</td></tr>')
        add(f'<tr><td style="padding:0 0 12px"><table {card};border-left:3px solid {slot}">'
            f'{"".join(rows)}<tr><td colspan="3" height="4"></td></tr></table></td></tr>')
    if m["more_repos"]:
        add(f'<tr><td style="padding:0 0 12px;{meta}">+{m["more_repos"]} more repos</td></tr>')

    def section(title):
        return (f'<tr><td style="padding:10px 0 8px;font:500 11px {MONO};letter-spacing:0.12em;'
                f'text-transform:uppercase;color:{MUTED}">{title}</td></tr>')

    if m["quiet"]:
        names = ", ".join(link(q["display"], q["url"], slot_color(q["slot"])) for q in m["quiet"])
        more = f' <span style="color:{MUTED}">+{m["more_quiet"]} more</span>' if m["more_quiet"] else ""
        add(section("Also active"))
        add(f'<tr><td style="padding:0 0 12px;font-size:14px;color:{INK2}">{names}{more}</td></tr>')

    def auto_line(a, e):
        name = f'<b>{link(a["display"], a["url"], slot_color(a["slot"]))}</b>'
        refs = ", ".join(link(r["ref"], r["url"], INK2) for r in e["refs"])
        more = f' <span style="color:{MUTED}">+{e["more"]} more</span>' if e["more"] else ""
        return f"{name} {tag('auto')} {refs}{more}"

    if m["summary"] and m["auto"]:
        add(section("Auto-merged"))
        lines = [auto_line(a, a["event"]) for a in m["auto"]]
        if m["more_auto"]:
            lines.append(f'<span style="color:{MUTED}">+{m["more_auto"]} more in other repos</span>')
        add("".join(f'<tr><td style="padding:4px 0;font-size:13px;color:{INK2}">{x}</td></tr>' for x in lines))

    if not m["summary"]:
        add(section(f"While you were away · since {escape(m['since'])}"))
        lines = []
        for a in m["away"]:
            name = f'<b>{link(a["display"], a["url"], slot_color(a["slot"]))}</b>'
            for e in a["events"]:
                if e["kind"] == "auto":
                    lines.append(auto_line(a, e))
                    continue
                text = f"{e['ref']} → {e['title']}" if e["kind"] == "moved" else f"{e['ref']} {e['title']}"
                lines.append(f"{name} {tag(e['kind'])} {link(text, e['url'], INK2)}")
            if a["more"]:
                lines.append(f'{name} <span style="color:{MUTED}">+{a["more"]} more</span>')
        if m["more_away"]:
            lines.append(f'<span style="color:{MUTED}">+{m["more_away"]} more in other repos</span>')
        if not lines:
            lines.append(f'<span style="color:{MUTED}">Nothing changed.</span>')
        add("".join(f'<tr><td style="padding:4px 0;font-size:13px;color:{INK2}">{x}</td></tr>' for x in lines))

    add(f'<tr><td style="padding:22px 0 0;font:11px {MONO};color:{MUTED}">devfeed · window since '
        f'{escape(m["since"])}</td></tr>')
    return (f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="color-scheme" content="dark"><meta name="supported-color-schemes" content="dark">'
            f'<title>{escape(m["subject"])}</title></head>'
            f'<body bgcolor="{PAGE}" style="margin:0;padding:0;background:{PAGE}">'
            f'<table {TABLE} bgcolor="{PAGE}" style="background:{PAGE}"><tr>'
            f'<td align="center" style="padding:24px 12px;font-family:{SANS};line-height:1.45;color:{INK}">'
            f'<table {TABLE} style="max-width:600px;font-family:{SANS};color:{INK}">'
            f'{"".join(out)}</table></td></tr></table></body></html>\n')


def digest_settings(cfg):
    """Who to mail and how, from config.json's `digest` block. Exits with one
    line naming the first missing key."""
    d = cfg.get("digest")
    if not isinstance(d, dict):
        sys.exit("digest: add a \"digest\" block to config.json (see config.example.json)")
    smtp = d.get("smtp") or {}
    to = d.get("to")
    to = [to] if isinstance(to, str) else to or []
    if not isinstance(to, list) or not all(isinstance(a, str) for a in to):
        sys.exit("digest: digest.to must be an address or a list of addresses")
    to = [a.strip() for a in to if a.strip()]
    if not to:
        sys.exit("digest: config.json is missing digest.to")
    for key in ("host", "user"):
        if not smtp.get(key):
            sys.exit(f"digest: config.json is missing digest.smtp.{key}")
    password = os.environ.get("DEVFEED_SMTP_PASSWORD") or smtp.get("password")
    if not password:
        sys.exit("digest: no SMTP password: set DEVFEED_SMTP_PASSWORD or digest.smtp.password")
    return {"to": to, "from": smtp.get("from") or smtp["user"], "host": smtp["host"],
            "port": config_int(smtp.get("port") or 587, "digest.smtp.port"), "user": smtp["user"],
            "password": password, "active_days": digest_active_days(cfg)}


def config_int(value, key):
    try:
        if isinstance(value, bool):
            raise ValueError
        return int(value)
    except (TypeError, ValueError):
        sys.exit(f"digest: {key} must be a whole number, not {value!r}")


def digest_page_url(cfg):
    """Optional link to your own devfeed page, shown in the email's header."""
    url = (cfg.get("digest") or {}).get("page_url")
    if url is None or url == "":
        return None
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        sys.exit("digest: digest.page_url must start with http:// or https://")
    return url


def digest_active_days(cfg):
    return config_int((cfg.get("digest") or {}).get("active_days", 7), "digest.active_days")


def digest_state_path(config_path):
    # Next to the config, never in public/, so it is never served.
    return os.path.join(os.path.dirname(os.path.abspath(config_path)), "digest-state.json")


def read_window_start(path, end):
    """Where "while you were away" starts: the last sent digest's window end,
    or 24h before `end` when there is no usable state."""
    fallback = end - timedelta(hours=24)
    if not os.path.exists(path):
        return fallback
    try:
        with open(path) as f:
            since = parse_ts(json.load(f)["last_window_end"])
        if since.tzinfo is None:
            raise ValueError("timestamp without a zone")
    except Exception as e:
        log(f"digest: ignoring {path} ({type(e).__name__}); window is the last 24h")
        return fallback
    if since > end:
        log(f"digest: {path} is in the future; window is the last 24h")
        return fallback
    return since


def write_state(path, window_end, sent_at):
    """Atomic, and never moves the window backwards: when an overlapping run
    with a newer feed already wrote, its window end stays."""
    try:
        with open(path) as f:
            if parse_ts(json.load(f)["last_window_end"]) >= parse_ts(window_end):
                return
    except Exception:
        pass
    # A tmp file per run, so overlapping runs never replace each other's.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                               prefix=os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"last_window_end": window_end,
                       "last_sent_at": sent_at.strftime("%Y-%m-%dT%H:%M:%SZ")}, f)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def build_message(subject, body, settings, now, html=None):
    msg = EmailMessage()
    msg["From"] = settings["from"]
    msg["To"] = ", ".join(settings["to"])
    msg["Subject"] = subject
    msg["Date"] = format_datetime(now)
    # An explicit domain: make_msgid's default looks up the host name, which can hang.
    msg["Message-ID"] = make_msgid(domain=settings["from"].rpartition("@")[2] or "devfeed")
    msg.set_content(body, charset="utf-8")
    if html:
        msg.add_alternative(html, subtype="html", charset="utf-8")
    return msg


def send_digest(msg, settings):
    host, port = settings["host"], settings["port"]
    # smtplib's default context skips certificate checks; this one verifies the server.
    context = ssl.create_default_context()
    if port == 465:
        conn = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
    else:
        conn = smtplib.SMTP(host, port, timeout=30)
    sent = False
    try:
        with conn as s:
            if port != 465:
                s.starttls(context=context)
            s.login(settings["user"], settings["password"])
            s.send_message(msg)
            sent = True
    except Exception as e:
        if not sent:
            raise
        # The server already accepted the mail; only the goodbye failed.
        log(f"digest: sent, but closing the connection failed ({type(e).__name__})")


def scrub(text, password, user):
    """`text` with the password hidden, including the escaped and base64
    forms a server response or a bytes repr can carry."""
    forms = {password, repr(password)[1:-1], repr(password.encode())[2:-1],
             base64.b64encode(password.encode()).decode(),
             base64.b64encode(f"\0{user}\0{password}".encode()).decode()}
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, "***")
    return text


def digest(cfg, config_path, dry_run, html=False):
    """Collect once, render the digest and send it (or print it). Returns the
    exit code. State is only written after the mail server accepted it."""
    settings = None if dry_run else digest_settings(cfg)
    active_days = digest_active_days(cfg)
    page_url = digest_page_url(cfg)
    try:
        collected = collect_safely(cfg)
    except SystemExit as e:
        # gh missing: still worth mailing the last feed, marked stale.
        log(f"ERROR: {e.code}")
        collected = False
    try:
        with open(OUT_PATH) as f:
            feed = json.load(f)
        end = parse_ts(feed["generated_at"])
    except Exception as e:
        log(f"digest: no feed to send ({type(e).__name__}: {OUT_PATH})")
        return 1
    if feed.get("demo"):
        log(f"digest: {OUT_PATH} holds demo data (from `devfeed.py demo`); not sending it")
        return 1
    now = datetime.now(timezone.utc)
    stale = None if collected else max(round((now - end).total_seconds() / 3600), 0)
    state = digest_state_path(config_path)
    since = read_window_start(state, end)
    subject, body = render_digest(feed, since, now, active_days, stale)
    page = None
    if html or not dry_run:
        try:
            page = render_digest_html(feed, since, now, active_days, stale, page_url)
        except Exception as e:
            # The text part is enough on its own; don't lose the whole email.
            log(f"digest: HTML part failed ({type(e).__name__}: {e}); sending text only")
            if html:
                return 1
    if dry_run:
        print(page if html else f"Subject: {subject}\n\n{body}", end="")
        return 0
    try:
        send_digest(build_message(subject, body, settings, now, page), settings)
    except Exception as e:
        # Never let the password reach the log, whatever the server echoed back.
        log(f"digest: send failed: {type(e).__name__}: "
            f"{scrub(str(e), settings['password'], settings['user'])}")
        return 1
    try:
        write_state(state, feed["generated_at"], now)
    except OSError as e:
        log(f"digest: sent, but couldn't save {state} ({type(e).__name__}); "
            "the next digest will repeat this window")
        return 1
    log(f"digest sent to {', '.join(settings['to'])}: {subject}")
    return 0

# ------------------------------------------------------------------ advance
# The page's only write: swipe a board card one step along an allowlist the
# owner configured, e.g.
#
#   "advance": { "Spec'd": "Ready",
#                "Backlog": { "to": "Inbox", "add_labels": ["inbox"], "remove_labels": ["backlog"] } }
#
# Off unless `board.advance` is set. Everything the page sends is re-checked
# here against GitHub: the card is on this board, still in that column, open,
# and not held. Labels change before the column, so automation keyed on labels
# sees a consistent card.

ITEM_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on ProjectV2Item {
      project {
        id number
        owner { ... on User { login } ... on Organization { login } }
        field(name: "Status") { ... on ProjectV2SingleSelectField { id options { id name } } }
      }
      status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
      content {
        ... on Issue { number state repository { nameWithOwner } labels(first: 50) { nodes { name } } }
      }
    }
  }
}
"""

SET_STATUS = """
mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field,
                                        value: {singleSelectOptionId: $option}}) {
    projectV2Item { id }
  }
}
"""

ITEM_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


class Refused(Exception):
    """An advance the server won't make; `code` is the HTTP status to answer with."""

    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def advance_rules(board):
    """`board.advance` normalised to {from: {to, add_labels, remove_labels}}."""
    rules = {}
    for frm, rule in ((board or {}).get("advance") or {}).items():
        if isinstance(rule, str):
            rule = {"to": rule}
        if not isinstance(rule, dict) or not isinstance(rule.get("to"), str) or rule["to"] == frm:
            continue
        rules[frm] = {"to": rule["to"],
                      "add_labels": list(rule.get("add_labels") or []),
                      "remove_labels": list(rule.get("remove_labels") or [])}
    return rules


def advance(board, item, frm, run=None):
    """Move one card from `frm` to the column the allowlist says. `run` is gh
    (swappable for tests). Returns {"ref", "status"}; raises Refused."""
    run = run or gh
    rule = advance_rules(board).get(frm) if isinstance(frm, str) else None
    if not rule:
        raise Refused(403, f"moving cards out of {frm!r} isn't allowed (board.advance)")
    if not isinstance(item, str) or not ITEM_ID.match(item):
        raise Refused(400, "bad item id")
    node = (run("api", "graphql", "-f", f"query={ITEM_QUERY}", "-f", f"id={item}")
            .get("data") or {}).get("node")
    if not node or not node.get("project"):
        raise Refused(404, "no such card")
    project, content = node["project"], node.get("content") or {}
    owner = ((project.get("owner") or {}).get("login") or "").lower()
    if project.get("number") != board.get("number") or owner != str(board.get("owner", "")).lower():
        raise Refused(403, "that card isn't on the configured board")
    if not content.get("number"):
        raise Refused(409, "only issue cards can be moved")
    repo, number = content["repository"]["nameWithOwner"], content["number"]
    ref = f"{repo}#{number}"
    status = (node.get("status") or {}).get("name")
    if status != frm:
        raise Refused(409, f"{ref} is in {status or 'no column'} now, not {frm}")
    if content.get("state") != "OPEN":
        raise Refused(409, f"{ref} is closed")
    nu = board.get("next_up") or {}
    attention = board.get("attention_label", "needs-human")
    held = [l["name"] for l in content["labels"]["nodes"]
            if l["name"] == attention or held_label(l["name"], nu)]
    if held:
        raise Refused(409, f"{ref} is held ({', '.join(held)})")
    field = project.get("field") or {}
    option = next((o["id"] for o in field.get("options") or [] if o["name"] == rule["to"]), None)
    if not option:
        raise Refused(500, f"the board has no {rule['to']!r} column")
    edits = [x for name in rule["add_labels"] for x in ("--add-label", name)]
    edits += [x for name in rule["remove_labels"] for x in ("--remove-label", name)]
    if edits:
        run("issue", "edit", str(number), "--repo", repo, *edits, parse=False)
    run("api", "graphql", "-f", f"query={SET_STATUS}", "-f", f"project={project['id']}",
        "-f", f"item={item}", "-f", f"field={field['id']}", "-f", f"option={option}")
    log(f"advanced {ref}: {frm} -> {rule['to']}")
    return {"ref": ref, "status": rule["to"]}


class Server(http.server.ThreadingHTTPServer):
    """HTTPServer.server_bind does a reverse-DNS lookup of the bind address,
    which can hang for a long time when DNS is slow. Nothing here needs it."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class NoCacheHandler(http.server.SimpleHTTPRequestHandler):
    """Static files, but never cached, so a changed page shows up on the next load."""

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, *args):
        pass


class Handler(NoCacheHandler):
    """The static page, plus POST /api/advance when the board allows it.

    A write needs Content-Type: application/json and an X-Devfeed header, which
    no cross-site form or simple fetch can send without a CORS preflight this
    server never answers. The Host header must be one we serve under (so a
    rebinding DNS name can't reach it), and an Origin, when sent, must match."""

    cfg = {}

    def do_POST(self):
        try:
            self.reply(200, self.advance_request())
        except Refused as e:
            self.reply(e.code, {"error": str(e)})
        except Exception as e:   # gh failed: say why, the page shows it
            log(f"advance failed: {e}")
            self.reply(502, {"error": str(e)[:300]})

    def advance_request(self):
        if self.path != "/api/advance":
            raise Refused(404, "not found")
        hosts = allowed_hosts(self.cfg)
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if host not in hosts or (origin is not None and origin != f"http://{host}"):
            raise Refused(403, "wrong host")
        if (self.headers.get("X-Devfeed") != "1"
                or self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json"):
            raise Refused(403, "not from the page")
        length = self.headers.get("Content-Length", "")
        length = int(length) if length.isdigit() else 0
        if not 0 < length <= 2048:
            raise Refused(400, "bad request")
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            raise Refused(400, "bad request")
        if not isinstance(body, dict):
            raise Refused(400, "bad request")
        return advance(self.cfg.get("board") or {}, body.get("item"), body.get("from"))

    def reply(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def allowed_hosts(cfg):
    """Host headers a write may arrive under: the bind address, localhost when
    bound to loopback, and any names listed in `hosts` (e.g. a tailnet name)."""
    port = cfg["port"]
    names = [cfg["bind"]] + list(cfg.get("hosts") or [])
    if cfg["bind"] in ("127.0.0.1", "::1", "localhost"):
        names += ["localhost", "127.0.0.1"]
    return {f"[{n}]:{port}" if ":" in n else f"{n}:{port}" for n in names}


def serve(cfg, collecting=True, demo=False):
    def loop():
        while True:
            collect_safely(cfg)
            time.sleep(cfg["interval_minutes"] * 60)

    if collecting:
        threading.Thread(target=loop, daemon=True).start()
    handler = functools.partial(type("ConfiguredHandler", (Handler,), {"cfg": cfg}),
                                directory=PUBLIC)
    server = Server((cfg["bind"], cfg["port"]), handler)
    log(f"serving http://{cfg['bind']}:{cfg['port']} " + (
        "(demo data)" if demo else f"(collecting every {cfg['interval_minutes']} min)"
        if collecting else "(not collecting)") + (
        "; swipe moves on" if advance_rules(cfg.get("board")) else ""))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("command", choices=["collect", "serve", "demo", "digest"])
    p.add_argument("--config", default=os.environ.get("DEVFEED_CONFIG")
                   or os.path.join(ROOT, "config.json"),
                   help="path to config.json (default: next to this script)")
    p.add_argument("--port", type=int, help="override the port from config.json")
    p.add_argument("--dry-run", action="store_true", help="digest: print the email, don't send it")
    p.add_argument("--demo", action="store_true", help="digest: render made-up data, no GitHub")
    p.add_argument("--no-collect", action="store_true",
                   help="serve: only serve the page; something else runs collect")
    p.add_argument("--html", action="store_true",
                   help="digest, with --demo or --dry-run: print the HTML part instead of the text")
    args = p.parse_args()
    if args.html and not (args.command == "digest" and (args.demo or args.dry_run)):
        sys.exit("--html only previews: use it with digest --demo or digest --dry-run")
    if args.command == "digest" and args.demo:
        f = demo_feed()
        end = parse_ts(f["generated_at"])
        if args.html:
            print(render_digest_html(f, end - timedelta(hours=24), end), end="")
        else:
            subject, body = render_digest(f, end - timedelta(hours=24), end)
            print(f"Subject: {subject}\n\n{body}", end="")
        return
    if args.command == "demo":
        os.makedirs(PUBLIC, exist_ok=True)
        with open(OUT_PATH, "w") as f:
            json.dump(demo_feed(), f)
        serve({**DEFAULTS, "port": args.port or DEFAULTS["port"]}, collecting=False, demo=True)
        return
    if not os.path.exists(args.config):
        sys.exit(f"No config at {args.config}. Start from config.example.json.")
    cfg = load_config(args.config)
    if args.port:
        cfg["port"] = args.port
    if args.command == "collect":
        sys.exit(0 if collect_safely(cfg) else 1)
    if args.command == "digest":
        sys.exit(digest(cfg, args.config, args.dry_run, args.html))
    serve(cfg, collecting=not args.no_collect)


if __name__ == "__main__":
    main()
