"""Installed-repository breadth must never widen the two-repository publisher.

QQ's boundary on sglang-review-inbox#10: the execution allowlist is the only
gate, and it refuses before the adapter process (therefore before any
credential read) is started. The installation set is recorded, never judged:
pinning a topology that legitimately changed twice already stopped the service.
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from inbox import config, review_app  # noqa: E402

REPO = "good-night-oppie/MontClip"
CINDY = "good-night-oppie/MontClip-Cindy"
OTHER = "good-night-oppie/other"
PINNED = "02420d37ae7466361919ac7ee1520ad59d9cf1ab45cf6b9540524f4f8c4923b1"
# The live installation now covers 59 repositories; only two may be executed.
INSTALLED = [REPO, CINDY, "good-night-oppie/montclip-rsi", "good-night-oppie/rsi-playbooks",
             "good-night-oppie/oppie-github", "good-night-oppie/sglang-review-inbox"] \
    + [f"good-night-oppie/sample-{index}" for index in range(53)]
ROOT = Path(__file__).resolve().parents[1]


def identity(**changes):
    """The identity result emitted by the pinned c165c88d bundle."""
    value = {"app_id": 5687106, "app_slug": "reviewinboxoppiexyz", "owner": "good-night-oppie",
             "installation_id": 180305629, "installationRepositorySelection": "all",
             "installationPermissions": {"contents": "write", "metadata": "read", "issues": "write",
                                        "pull_requests": "write", "administration": "write"},
             "availableOperations": ["identity", "get_pull", "submit_review"],
             "scopeRevision": 3, "scopeConfigSource": "default", "scopeConfigDigest": "0" * 64,
             "repository": {"id": 1441621868, "full_name": REPO},
             "installationRepositories": {"complete": True, "repositories": list(INSTALLED)},
             "expires_at": "2026-12-07T00:10:00Z"}
    value.update(changes)
    return value


class FakeTransport:
    """Stands in for subprocess.run so no request can reach GitHub unnoticed."""

    def __init__(self, response=None, error=None):
        self.calls = []
        self.response = response
        self.error = error

    def __call__(self, argv, *args, **kwargs):
        self.calls.append(list(argv))
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.response), "")

    @property
    def launches(self):
        return len(self.calls)


def settings(tmp, *, bundle=b"pinned bundle", claim=PINNED):
    path = Path(tmp) / "review-request.cjs"
    path.write_bytes(bundle)
    return {"entry": str(path), "real_entry": str(path), "sha256": claim,
            "node_executable": sys.executable}


class AdapterPinTest(unittest.TestCase):
    def test_pin_is_the_currently_installed_bundle_everywhere(self):
        self.assertEqual(review_app.SHA256, PINNED)
        self.assertEqual(config.DEFAULTS["review_app"]["sha256"], PINNED)
        self.assertEqual(json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
                         ["review_app"]["sha256"], PINNED)

    def test_modified_bundle_is_refused_before_the_process_starts(self):
        transport = FakeTransport()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(subprocess, "run", transport):
            client = review_app.Client(settings(tmp, bundle=b"review-request bundle v2"))
            with self.assertRaises(review_app.AppError) as ctx:
                client.request(REPO, "identity", {})
            self.assertEqual(str(ctx.exception), "APP_ADAPTER_PIN_MISMATCH")
            self.assertEqual(transport.launches, 0)

    def test_stale_configured_hash_is_refused_even_for_a_matching_file(self):
        transport = FakeTransport()
        stale = "3b683d5d" + PINNED[8:]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(subprocess, "run", transport):
            with self.assertRaises(review_app.AppError) as ctx:
                review_app.Client(settings(tmp, claim=stale)).request(REPO, "identity", {})
            self.assertEqual(str(ctx.exception), "APP_ADAPTER_PIN_MISMATCH")
            self.assertEqual(transport.launches, 0)

    def test_distinct_entry_and_real_entry_are_refused(self):
        transport = FakeTransport()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(subprocess, "run", transport):
            configured = settings(tmp)
            elsewhere = Path(tmp) / "elsewhere.cjs"
            elsewhere.write_bytes(b"pinned bundle")
            configured["real_entry"] = str(elsewhere)
            with self.assertRaises(review_app.AppError) as ctx:
                review_app.Client(configured).request(REPO, "identity", {})
            self.assertEqual(str(ctx.exception), "APP_ADAPTER_PIN_MISMATCH")
            self.assertEqual(transport.launches, 0)


class IdentityReceiptTest(unittest.TestCase):
    def assert_refused(self, result):
        with mock.patch.object(review_app.Client, "request", return_value=result):
            with self.assertRaises(review_app.AppError) as ctx:
                review_app.Client().identity(REPO)
            self.assertEqual(str(ctx.exception), "APP_IDENTITY_MISMATCH")

    def assert_accepted(self, result):
        with mock.patch.object(review_app.Client, "request", return_value=result):
            review_app.Client().identity(REPO)

    def test_current_receipt_shape_is_accepted(self):
        self.assert_accepted(identity())

    def test_installation_superset_is_recorded_not_judged(self):
        for installed in (list(INSTALLED), INSTALLED[:2], [], None,
                          [{"full_name": REPO, "id": 1441621868}],
                          {"complete": False, "repositories": INSTALLED[:7]}):
            with self.subTest(installed=installed):
                self.assert_accepted(identity(installationRepositories=installed))

    def test_identity_properties_are_still_enforced(self):
        for changes in ({"app_slug": "qqoppiexyz"}, {"app_slug": None},
                        {"app_id": 5665946}, {"app_id": "5687106"},
                        {"installation_id": 179806330}, {"installation_id": None},
                        {"installationPermissions": {"contents": "write", "pull_requests": "read"}},
                        {"installationPermissions": {"contents": "write"}},
                        {"installationPermissions": None},
                        {"owner": "other-org"}):
            with self.subTest(changes=changes):
                self.assert_refused(identity(**changes))

    def test_legacy_receipt_without_installation_id_is_no_longer_trusted(self):
        legacy = identity(installation_id=None)
        legacy.pop("installation_id")
        self.assert_refused(legacy)


class ExecutionAllowlistTest(unittest.TestCase):
    def test_allowlist_is_a_single_source_of_truth(self):
        self.assertEqual(review_app.REPOS, frozenset({REPO, CINDY}))
        self.assertEqual(review_app.REPOS, frozenset(review_app.EXECUTION_REPOSITORIES))
        self.assertFalse(hasattr(review_app, "INSTALLATION_REPOSITORIES"))

    def test_write_outside_the_allowlist_refuses_without_any_request(self):
        transport = FakeTransport()
        with mock.patch.object(subprocess, "run", transport):
            for repo in [OTHER] + [name for name in INSTALLED if name not in (REPO, CINDY)]:
                with self.subTest(repo=repo), self.assertRaises(review_app.AppError) as ctx:
                    review_app.Client().submit(repo, 1, "a" * 40, "body", [], "<!-- reviewinbox:" + "1" * 32 + " -->")
                self.assertEqual(str(ctx.exception), "APP_SCOPE_REFUSED")
            self.assertEqual(transport.launches, 0)

    def test_empty_allowlist_refuses_every_write(self):
        transport = FakeTransport(identity())
        with mock.patch.object(subprocess, "run", transport), \
                mock.patch.object(review_app, "REPOS", frozenset()):
            for operation in ("submit_review", "get_pull", "list_reviews", "identity"):
                with self.subTest(operation=operation):
                    with self.assertRaises(review_app.AppError) as ctx:
                        review_app.Client().request(REPO, operation, {"event": "COMMENT"})
                    self.assertEqual(str(ctx.exception), "APP_SCOPE_REFUSED")
            self.assertEqual(transport.launches, 0)

    def test_installed_only_repositories_are_refused_before_process_launch(self):
        # Neither a broader config claim nor the installation list is execution authorization.
        client = review_app.Client({"repositories": list(INSTALLED)})
        with mock.patch.object(client, "_entry") as entry:
            for repo in [name for name in INSTALLED if name not in (REPO, CINDY)]:
                with self.subTest(repo=repo), self.assertRaises(review_app.AppError):
                    client.request(repo, "get_pull", {"number": 1})
            entry.assert_not_called()

    def test_approve_stays_refused_before_process_launch(self):
        transport = FakeTransport()
        with mock.patch.object(subprocess, "run", transport):
            with self.assertRaises(review_app.AppError) as ctx:
                review_app.Client().request(REPO, "submit_review", {"event": "APPROVE"})
            self.assertEqual(str(ctx.exception), "COMMENT_ONLY")
            self.assertEqual(transport.launches, 0)


if __name__ == "__main__":
    unittest.main()
