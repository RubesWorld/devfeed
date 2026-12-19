"""Hostile-review cases for #11 (auto_label): malformed PR labels must not
break the fetch, and the digest chip must not reuse the merged green."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import devfeed  # noqa: E402

SINCE = "2000-01-01T00:00:00Z"


def pulls_with_labels(labels):
    return [{"number": 1, "title": "PR 1", "merged_at": "2026-01-01T00:00:00Z",
             "html_url": "https://github.com/o/r/pull/1", "labels": labels},
            {"number": 2, "title": "PR 2", "merged_at": "2026-01-01T00:00:00Z",
             "html_url": "https://github.com/o/r/pull/2", "labels": [{"name": "factory:auto"}]}]


class FetchRepoOddLabels(unittest.TestCase):
    """One malformed `labels` entry on one PR raises AttributeError out of
    fetch_repo -> collect() -> collect_safely() returns False, so the WHOLE feed
    (every repo) freezes on the previous run for as long as that PR is in the
    last 20 closed. Only happens once auto_label is set (short-circuit when off)."""

    def fetch(self, labels):
        pulls = pulls_with_labels(labels)

        def fake(*a, **k):
            return pulls if "/pulls" in a[1] else []
        with mock.patch.object(devfeed, "gh", side_effect=fake):
            items, _ = devfeed.fetch_repo("o/r", SINCE, "factory:auto")
        return {i["ref"]: i for i in items}

    def test_null_label_entry_does_not_kill_fetch(self):
        got = self.fetch([None])
        self.assertNotIn("auto", got["#1"])
        self.assertTrue(got["#2"]["auto"])

    def test_string_label_entries_do_not_kill_fetch(self):
        got = self.fetch(["bug", "factory:auto"])
        self.assertIn("#2", got)

    def test_labels_as_object_does_not_kill_fetch(self):
        got = self.fetch({"name": "factory:auto"})
        self.assertIn("#2", got)


class DigestChipColour(unittest.TestCase):
    def test_auto_chip_is_not_the_merged_green(self):
        # Spec (Assumptions): the digest chip "uses MUTED or INK2, not GOOD, so it
        # stands apart from the green `merged` chip". devfeed.py:951 uses GOOD.
        colour = devfeed.TAGS["auto"][1]
        self.assertNotEqual(colour, devfeed.TAGS["merged"][1])
        self.assertIn(colour, (devfeed.MUTED, devfeed.INK2))


if __name__ == "__main__":
    unittest.main()
