"""auto_label: PRs and board cards the agent handled on its own get "auto": true."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import devfeed  # noqa: E402

SINCE = "2000-01-01T00:00:00Z"


def pr(n, labels=()):
    return {"number": n, "title": f"PR {n}", "merged_at": "2026-01-01T00:00:00Z",
            "html_url": f"https://github.com/o/r/pull/{n}",
            "labels": [{"name": l} for l in labels]}


def repo_gh(pulls):
    def fake(*args, **kw):
        return pulls if "/pulls" in args[1] else []
    return fake


def merges(auto_label, pulls):
    with mock.patch.object(devfeed, "gh", side_effect=repo_gh(pulls)):
        items, _ = devfeed.fetch_repo("o/r", SINCE, auto_label)
    return {i["ref"]: i for i in items}


class FetchRepoTest(unittest.TestCase):
    def test_label_present(self):
        got = merges("factory:auto", [pr(1, ["factory:auto", "x"]), pr(2, ["x"])])
        self.assertTrue(got["#1"]["auto"])
        self.assertNotIn("auto", got["#2"])

    def test_label_absent(self):
        got = merges("factory:auto", [pr(1, ["x"]), pr(2)])
        self.assertTrue(all("auto" not in i for i in got.values()))

    def test_label_off_values(self):
        for off in (None, "", 5, ["factory:auto"]):
            got = merges(off, [pr(1, ["factory:auto"])])
            self.assertNotIn("auto", got["#1"], off)

    def test_case_sensitive(self):
        got = merges("factory:auto", [pr(1, ["Factory:Auto"])])
        self.assertNotIn("auto", got["#1"])

    def test_no_labels_key(self):
        p = pr(1)
        del p["labels"]
        self.assertNotIn("auto", merges("factory:auto", [p])["#1"])

    def test_default_arg_off(self):
        with mock.patch.object(devfeed, "gh", side_effect=repo_gh([pr(1, ["factory:auto"])])):
            items, _ = devfeed.fetch_repo("o/r", SINCE)
        self.assertNotIn("auto", items[0])


def node(n, labels):
    return {"id": f"I{n}", "status": {"name": "Ready", "updatedAt": "2026-01-01T00:00:00Z"},
            "content": {"number": n, "title": f"Card {n}", "url": f"https://x/{n}",
                        "state": "OPEN", "body": "",
                        "repository": {"nameWithOwner": "o/r"},
                        "labels": {"nodes": [{"name": l, "color": "ffffff"} for l in labels]}}}


def board(nodes, auto_label, **extra):
    data = {"data": {"repositoryOwner": {"projectV2": {
        "title": "B", "url": "https://x", "field": {"options": [{"name": "Ready"}, {"name": "Done"}]},
        "items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}}
    with mock.patch.object(devfeed, "gh", return_value=data):
        out = devfeed.fetch_board({"owner": "o", "number": 1, **extra}, auto_label)
    return {c["ref"]: c for c in out["cards"]}


class FetchBoardTest(unittest.TestCase):
    def test_marks_and_drops_chip(self):
        got = board([node(1, ["factory:auto", "bug"]), node(2, ["bug"])], "factory:auto")
        self.assertTrue(got["#1"]["auto"])
        self.assertEqual([l["name"] for l in got["#1"]["labels"]], ["bug"])
        self.assertNotIn("auto", got["#2"])

    def test_label_off_values(self):
        for off in (None, "", 5):
            got = board([node(1, ["factory:auto"])], off)
            self.assertNotIn("auto", got["#1"], off)
            self.assertEqual([l["name"] for l in got["#1"]["labels"]], ["factory:auto"])

    def test_hidden_label_still_auto(self):
        got = board([node(1, ["factory:auto"])], "factory:auto", hide_labels=["factory:auto"])
        self.assertTrue(got["#1"]["auto"])
        self.assertEqual(got["#1"]["labels"], [])

    def test_needs_human_and_auto(self):
        got = board([node(1, ["needs-human", "factory:auto"])], "factory:auto")
        self.assertTrue(got["#1"]["auto"])
        self.assertTrue(got["#1"]["needs_human"])

    def test_unicode_label(self):
        got = board([node(1, ["automático ✓"]), node(2, ["automatico"])], "automático ✓")
        self.assertTrue(got["#1"]["auto"])
        self.assertNotIn("auto", got["#2"])


class DemoTest(unittest.TestCase):
    def test_demo_marks_auto(self):
        f = devfeed.demo_feed()
        merges = {i["ref"]: i for r in f["repos"] if r["repo"] == "acme/storefront"
                  for i in r["items"] if i["type"] == "merge"}
        self.assertTrue(merges["#142"]["auto"])
        self.assertTrue(merges["#141"]["auto"])
        self.assertNotIn("auto", merges["#139"])
        cards = {c["ref"]: c for c in f["board"]["cards"]}
        self.assertTrue(cards["#150"]["auto"])
        self.assertNotIn("factory:auto", [l["name"] for l in cards["#150"]["labels"]])
        self.assertEqual([c["ref"] for c in f["board"]["cards"] if c.get("auto")], ["#150"])

    def test_demo_merges_within_a_day(self):
        f = devfeed.demo_feed()
        end = devfeed.parse_ts(f["generated_at"])
        for r in f["repos"]:
            for i in r["items"]:
                if i.get("auto"):
                    self.assertLess(end - devfeed.parse_ts(i["ts"]), devfeed.timedelta(hours=24))


class CollectTest(unittest.TestCase):
    def test_collect_passes_label_without_board(self):
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        cfg = {**devfeed.DEFAULTS, "owners": ["o"], "auto_label": "factory:auto"}
        self.assertIsNone(devfeed.DEFAULTS["auto_label"])
        with mock.patch.object(devfeed, "OUT_PATH", os.path.join(d.name, "feed.json")), \
                mock.patch.object(devfeed, "PUBLIC", d.name), \
                mock.patch.object(devfeed, "discover",
                                  return_value=[{"repo": "o/r", "display": "r", "slot": 1}]), \
                mock.patch.object(devfeed, "fetch_repo", return_value=([], [])) as fr, \
                mock.patch.object(devfeed, "fetch_open_work", return_value=([], [])), \
                mock.patch.object(devfeed, "log"):
            devfeed.collect(cfg)
        self.assertEqual(fr.call_args[0][2], "factory:auto")


if __name__ == "__main__":
    unittest.main()
