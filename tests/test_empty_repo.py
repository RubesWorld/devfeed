"""An empty repo (no commits yet) answers the commits call with HTTP 409. That
must read as "no activity", not as a failed fetch: a failed fetch keeps the old
feed, so one new empty repo froze every other repo's feed for days.
Run: python3 -m unittest discover tests"""
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import devfeed  # noqa: E402

EMPTY_STDERR = "gh: Git Repository is empty. (HTTP 409)\n"


def completed(returncode, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class EmptyRepo(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(devfeed, "gh_bin", return_value="gh")
        p.start()
        self.addCleanup(p.stop)

    def test_gh_raises_empty_repo_on_409(self):
        with mock.patch.object(devfeed.subprocess, "run",
                               return_value=completed(1, stderr=EMPTY_STDERR)):
            with self.assertRaises(devfeed.EmptyRepo):
                devfeed.gh("api", "repos/me/new/commits")

    def test_other_errors_still_raise_plain_runtime_error(self):
        with mock.patch.object(devfeed.subprocess, "run",
                               return_value=completed(1, stderr="HTTP 502")):
            with self.assertRaises(RuntimeError) as e:
                devfeed.gh("api", "repos/me/app/commits")
        self.assertNotIsInstance(e.exception, devfeed.EmptyRepo)

    def test_fetch_repo_treats_empty_repo_as_no_commits(self):
        def fake_run(cmd, **kw):
            url = cmd[-1]
            if "/commits" in url:
                return completed(1, stderr=EMPTY_STDERR)
            return completed(0, stdout="[]")
        with mock.patch.object(devfeed.subprocess, "run", side_effect=fake_run):
            items, commit_ts = devfeed.fetch_repo("me/new", "2020-01-01T00:00:00Z")
        self.assertEqual((items, commit_ts), ([], []))

    def test_fetch_repo_still_fails_on_real_errors(self):
        with mock.patch.object(devfeed.subprocess, "run",
                               return_value=completed(1, stderr="HTTP 502")):
            with self.assertRaises(RuntimeError):
                devfeed.fetch_repo("me/app", "2020-01-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
