"""App-bound review transport for the pinned adapter bundle (c165c88d, 95,252 bytes).

No credentials, environment changes or shared-gh fallback. Future App capabilities
are outside this boundary; this candidate exposes only review COMMENT and reads.

EXECUTION_REPOSITORIES is the only gate on where a write may go, and it refuses
before the adapter process starts, so no credential is read for a refused repo.
The installation set reported by the adapter is recorded, never judged.
"""
import hashlib
import json
from pathlib import Path
import re
import subprocess

SHA256 = "02420d37ae7466361919ac7ee1520ad59d9cf1ab45cf6b9540524f4f8c4923b1"
APP_ID = 5687106
INSTALLATION_ID = 180305629
SLUG = "reviewinboxoppiexyz"
ACTOR = SLUG + "[bot]"
# Installation is an identity boundary, not a grant to publish to every repo.
EXECUTION_REPOSITORIES = {"good-night-oppie/MontClip": 1441621868,
                          "good-night-oppie/MontClip-Cindy": 1446532339}
# One constant, one gate: the same set is used for the execute check and audit.
REPOS = frozenset(EXECUTION_REPOSITORIES)
# The only installation permission this transport needs. Everything else in the
# reported permission map is informational, not an execution decision.
REQUIRED_PERMISSION = ("pull_requests", "write")
MARKER = re.compile(r"<!-- reviewinbox:[0-9a-f]{32} -->")


# Only values the pinned adapter can emit are copied from a plugin receipt into
# errors and records; anything else becomes UNRECOGNIZED / unrecognized.
#
# Source: the pinned bundle itself (review-request.cjs, sha256 = SHA256 above,
# c165c88d, 95,252 bytes). Its failure receipt is
#   {ok: false, errorCode: e instanceof CoreError ? e.code : "INTERNAL_ERROR",
#    execution: e instanceof CoreError ? e.execution : "not_executed"}
# plus the two top-level refusals INPUT_TOO_LARGE and REVIEW_REQUEST_REFUSED.
# PLUGIN_ERROR_CODES is every upper-snake string literal in that bundle (codes
# passed to CoreError/bad/error and the keyring codes it re-throws), minus
# REQUEST_CHANGES (a review event, not a code) and the "GITHUB_HTTP_" prefix,
# which is only accepted as "GITHUB_HTTP_" + a 3-digit HTTP status
# (CoreError("GITHUB_HTTP_" + response.status)). CoreError's execution is
# "not_executed" by default, "unknown" where a write may have landed, and
# receipts use "completed". Re-derive both sets when the pin changes.
PLUGIN_ERROR_CODES = frozenset("""
ACCOUNT_EXISTS ACCOUNT_METADATA_MISMATCH ACCOUNT_NOT_CONNECTED ACCOUNT_REQUIRED ALREADY_IN_MERGE_QUEUE
APP_IDENTITY_MISMATCH ASSISTED_BY_REQUIRED BLOB_SHA_MISMATCH BRANCH_EXISTS CONTENT_BASELINE_MISMATCH
CONTENT_SHA256_MISMATCH CREDENTIAL_UNAVAILABLE DECRYPT_FAILED DEFAULT_BRANCH_WRITE_REFUSED DELETE_TARGET_MISSING
DEPENDENCY_REQUIRED DUPLICATE_PATH EXECUTION_REPOSITORY_SCOPE_MISMATCH FILE_TOO_LARGE INPUT_TOO_LARGE
INSTALLATION_MISMATCH INSTALLATION_NOT_FOUND INSTALLATION_PERMISSION_MISSING INTERNAL_ERROR INVALID_API_RESPONSE
INVALID_API_ROUTE INVALID_ARGUMENTS INVALID_AUTHORIZATION_NONCE INVALID_CHANGES INVALID_CHANGE_SOURCE
INVALID_CIPHERTEXT INVALID_COMMIT_RESPONSE INVALID_CONTENT INVALID_EDITS INVALID_EXPECTED_FINGERPRINT
INVALID_EXPECTED_HEAD INVALID_FILE INVALID_FILE_BASELINE INVALID_FILE_ENCODING INVALID_INSTALLATION_TOKEN
INVALID_KEYRING_NAMESPACE INVALID_KEY_CONTEXT INVALID_KEY_DATA INVALID_MERGE_PARENT INVALID_MODE INVALID_NONCE
INVALID_OR_UNSAFE_STORE INVALID_PARENT INVALID_PATH INVALID_PEM_PATH INVALID_PRIVATE_FILE INVALID_PRIVATE_KEY
INVALID_REF INVALID_REF_RESPONSE INVALID_RESOLVER INVALID_RESULT_SHA256 INVALID_RSA_KEY
INVALID_SCOPE_CONFIGURATION INVALID_SCOPE_KEY INVALID_STORE INVALID_TREE_RESPONSE KEYRING_AMBIGUOUS KEYRING_BUSY
KEYRING_KEY_MISSING KEYRING_LOCKED KEYRING_MISSING KEYRING_PROMPT_REQUIRED KEY_CHANGED_DURING_IMPORT
KEY_IMPORTED_FOR_OTHER_APP KEY_IMPORT_FAILED KEY_UNAVAILABLE LINUX_REQUIRED LOCAL_FILE_DISABLED
MERGE_PARENT_REQUIRES_EXISTING_BRANCH NETWORK_ERROR NOT_FAST_FORWARD NO_CHANGES OBJECT_WRITE_FAILED
OWNER_AUTHORIZATION_REPLAYED OWNER_AUTHORIZATION_REQUIRED OWNER_CONFIRMATION_REQUIRED OWNER_REFERENCE_SCOPE
OWNER_REFERENCE_UNVERIFIED PARENT_REQUIRED PATCH_CONFLICT PATH_CONFLICT PR_NOT_REVIEWABLE QUEUE_HEAD_MISMATCH
QUEUE_NOT_QUEUED_AFTER_UNKNOWN_WRITE QUEUE_PERMISSION_DENIED QUEUE_REJECTED QUEUE_RESULT_UNCONFIRMED
REDIRECT_REFUSED RENAME_SOURCE_MISSING RENAME_TARGET_EXISTS REPOSITORY_NOT_ALLOWED REPOSITORY_NOT_INSTALLED
REPOSITORY_REQUIRED REPOSITORY_RESOLUTION_FAILED REQUEST_TOO_LARGE REVIEW_REQUEST_REFUSED
RULESET_CHANGE_TOO_LARGE SECURE_STORAGE_UNAVAILABLE STALE_FILE STALE_HEAD STALE_OR_UNQUEUEABLE_HEAD
STORE_WRITE_FAILED TOKEN_PERMISSION_MISMATCH TREE_TRUNCATED UNKNOWN_ACCOUNT UNKNOWN_OPERATION
UNSAFE_NONCE_STORE UNSAFE_STORE UNSAFE_STORE_ACL UNSUPPORTED_PLATFORM WINDOWS_REQUIRED WRITE_OUTCOME_UNKNOWN
""".split())
GITHUB_HTTP_CODE = re.compile(r"GITHUB_HTTP_[1-5][0-9]{2}")
EXECUTION_VALUES = frozenset({"completed", "not_executed", "unknown"})
# This transport's own codes and the adapter operations it calls (the steps).
APP_ERROR_CODES = frozenset("""
APP_ADAPTER_PIN_MISMATCH APP_ADAPTER_UNAVAILABLE APP_DRAFT_EXPLICIT_REQUEST_REQUIRED APP_DRAFT_SOURCE_INVALID
APP_IDENTITY_MISMATCH APP_INPUT_TOO_LARGE APP_INVALID_RESPONSE APP_INVALID_REVIEW_TARGET APP_NODE_UNAVAILABLE
APP_READBACK_HEAD_MOVED APP_READBACK_LIMIT APP_RECEIPT_MISMATCH APP_REQUEST_FAILED APP_REVIEW_READBACK_INVALID
APP_REVIEW_RECEIPT_INVALID APP_REVIEW_RECEIPT_MISMATCH APP_REVIEW_UNRESOLVED APP_RUNTIME_PATH_UNCONFIGURED
APP_SCOPE_REFUSED APP_STALE_OR_UNREVIEWABLE_HEAD APP_TRANSPORT_UNCERTAIN COMMENT_ONLY
""".split())
OPERATIONS = frozenset({"identity", "get_pull", "list_reviews", "submit_review"})


def known_plugin_code(value):
    """A plugin errorCode the pinned bundle can emit, else UNRECOGNIZED (None stays None)."""
    if value is None:
        return None
    if isinstance(value, str) and (value in PLUGIN_ERROR_CODES or GITHUB_HTTP_CODE.fullmatch(value)):
        return value
    return "UNRECOGNIZED"


def known_execution(value):
    if value is None:
        return None
    return value if isinstance(value, str) and value in EXECUTION_VALUES else "unrecognized"


class AppError(RuntimeError):
    """unknown=True means a review might exist; never release its ledger claim.

    str() stays the bare code. details() is the whitelisted record of where it
    failed: step (the adapter operation), plugin_code / execution (from the
    plugin receipt, shape-checked) and cause (the code a reconcile collapsed).
    """

    def __init__(self, code, unknown=False, *, step=None, plugin_code=None, execution=None, cause=None):
        super().__init__(code)
        self.code = code
        self.unknown = unknown
        self.step = step
        self.plugin_code = known_plugin_code(plugin_code)
        self.execution = known_execution(execution)
        self.cause = cause

    def details(self):
        fields = {"code": self.code, "step": self.step, "cause": self.cause,
                  "plugin_code": self.plugin_code, "execution": self.execution}
        return {k: v for k, v in fields.items() if v is not None}


class Client:
    def __init__(self, settings=None):
        self.settings = settings or {}

    def _configured_path(self, key):
        value = self.settings.get(key)
        if not isinstance(value, str) or not value or not Path(value).is_absolute():
            raise AppError("APP_RUNTIME_PATH_UNCONFIGURED")
        return Path(value).resolve(strict=True)

    def _entry(self):
        try:
            entry = self._configured_path("entry")
            if (entry != self._configured_path("real_entry") or self.settings.get("sha256") != SHA256
                    or hashlib.sha256(entry.read_bytes()).hexdigest() != SHA256):
                raise AppError("APP_ADAPTER_PIN_MISMATCH")
            return entry
        except OSError:
            raise AppError("APP_ADAPTER_UNAVAILABLE") from None

    def _node(self):
        try:
            node = self._configured_path("node_executable")
            if not node.is_file():
                raise AppError("APP_NODE_UNAVAILABLE")
            return node
        except OSError:
            raise AppError("APP_NODE_UNAVAILABLE") from None

    def request(self, repo, operation, args):
        """One bounded request; no retry. Only explicit not_executed is retryable."""
        try:
            return self._request(repo, operation, args)
        except AppError as exc:
            if exc.step is None:
                exc.step = operation
            raise

    def _step(self, step, check):
        """Run a local check that belongs to `step`, so its failure names the step."""
        try:
            return check()
        except AppError as exc:
            if exc.step is None:
                exc.step = step
            raise

    def _request(self, repo, operation, args):
        if repo not in REPOS or operation not in OPERATIONS:
            raise AppError("APP_SCOPE_REFUSED")
        write = operation == "submit_review"
        if write and args.get("event") != "COMMENT":
            raise AppError("COMMENT_ONLY")
        data = json.dumps({"repo": repo.split("/")[1], "operation": operation, "args": args}, ensure_ascii=False)
        if len(data.encode("utf-8")) > 262144:
            raise AppError("APP_INPUT_TOO_LARGE")
        entry = self._entry()  # Failure here proves that no process was started.
        node = self._node()
        try:
            proc = subprocess.run([str(node), str(entry)], input=data, capture_output=True,
                                  text=True, encoding="utf-8", errors="strict", timeout=120,
                                  cwd=str(entry.parent), shell=False)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            # An OSError can also occur after process creation / pipe setup.
            raise AppError("APP_TRANSPORT_UNCERTAIN", unknown=write) from None
        try:
            if len(proc.stdout.encode("utf-8")) > 3_000_000:
                raise ValueError()
            response = json.loads(proc.stdout)
            if not isinstance(response, dict):
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise AppError("APP_INVALID_RESPONSE", unknown=write) from None
        if response.get("ok") is not True:
            # Do not include stdout/stderr or arbitrary remote text in logs.
            raise AppError("APP_REQUEST_FAILED", unknown=write and response.get("execution") != "not_executed",
                           plugin_code=response.get("errorCode"), execution=response.get("execution"))
        receipt = response.get("receipt") or {}
        expected = {"account": "reviewinbox", "app_slug": SLUG, "installation_id": INSTALLATION_ID,
                    "repo": repo, "operation": operation, "execution": "completed"}
        if proc.returncode != 0 or not isinstance(receipt, dict) or any(receipt.get(k) != v for k, v in expected.items()):
            raise AppError("APP_RECEIPT_MISMATCH", unknown=write)
        return response.get("result")

    def identity(self, repo):
        """Assert stable identity properties; record the changing topology only.

        Comparing the installation set property-by-property treated a topology
        that legitimately changes as a contract, and stopped the service twice
        (a new account file, then a wider installation). Only the App, its
        installation, the account home and this transport's one required write
        permission are judged now; repository lists are returned for audit.
        """
        return self._step("identity", lambda: self._identity(repo))

    def _identity(self, repo):
        result = self.request(repo, "identity", {})
        if not isinstance(result, dict):
            raise AppError("APP_IDENTITY_MISMATCH")
        permissions = result.get("installationPermissions")
        if permissions is None:
            permissions = result.get("permissions")
        home = result.get("home") or result.get("app_slug")
        if (home != SLUG or type(result.get("app_id")) is not int or result["app_id"] != APP_ID
                or type(result.get("installation_id")) is not int
                or result["installation_id"] != INSTALLATION_ID
                or result.get("owner") != "good-night-oppie"
                or not isinstance(permissions, dict)
                or permissions.get(REQUIRED_PERMISSION[0]) != REQUIRED_PERMISSION[1]):
            raise AppError("APP_IDENTITY_MISMATCH")
        return {"app_slug": SLUG, "installation_id": INSTALLATION_ID,
                "installed_repositories": self._recorded_repositories(result.get("installationRepositories"))}

    @staticmethod
    def _recorded_repositories(reported):
        """Repository names for audit only; their shape and count are not a contract."""
        names = reported.get("repositories") if isinstance(reported, dict) else reported
        if not isinstance(names, list):
            return []
        return [item.get("full_name") if isinstance(item, dict) else item
                for item in names if isinstance(item, (dict, str))]

    @staticmethod
    def _validate(repo, number, head, marker):
        if repo not in REPOS:
            raise AppError("APP_SCOPE_REFUSED")
        if (type(number) is not int or number < 1
                or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head)
                or not isinstance(marker, str) or not MARKER.fullmatch(marker)):
            raise AppError("APP_INVALID_REVIEW_TARGET")

    @staticmethod
    def _match(item, head, marker):
        if not isinstance(item, dict):
            return False
        user = item.get("user") or {}
        app = item.get("performed_via_github_app")
        return (isinstance(user, dict) and user.get("login") == ACTOR and user.get("type") == "Bot"
                and (app is None or (isinstance(app, dict) and app.get("id") == APP_ID))
                and item.get("commit_id") == head and item.get("state") == "COMMENTED"
                and isinstance(item.get("body"), str) and marker in item["body"].splitlines())

    @staticmethod
    def _result(repo, number, item, marker):
        ident, url = item.get("id"), item.get("html_url")
        if (type(ident) is not int or ident < 1
                or url != f"https://github.com/{repo}/pull/{number}#pullrequestreview-{ident}"):
            raise AppError("APP_REVIEW_RECEIPT_INVALID", unknown=True)
        return {"id": ident, "url": url, "marker": marker, "actor": ACTOR,
                "app_id": APP_ID, "installation_id": INSTALLATION_ID}

    def submit(self, repo, number, head, body, comments, marker, *, draft_request=None):
        self._validate(repo, number, head, marker)
        if draft_request is not None:
            valid = isinstance(draft_request, str) and (
                draft_request == f"manual:{repo}#{number}"
                or re.fullmatch(r"slack:[A-Z0-9]+:[A-Z0-9]+:[0-9]+(?:\.[0-9]+)?", draft_request)
                or re.fullmatch(re.escape(f"action:{repo}#{number}:{head}:") + r"[0-9a-f]{32}", draft_request))
            if not valid:
                raise AppError("APP_DRAFT_SOURCE_INVALID")
        self.identity(repo)
        snap = self.request(repo, "get_pull", {"number": number})
        if (not isinstance(snap, dict) or (snap.get("head") or {}).get("sha") != head
                or snap.get("state") != "open"):
            raise AppError("APP_STALE_OR_UNREVIEWABLE_HEAD", step="get_pull")
        payload = {"number": number, "commit_id": head, "event": "COMMENT",
                   "body": body + "\n\n" + marker, "comments": list(comments)}
        if snap.get("draft"):
            if not draft_request:
                raise AppError("APP_DRAFT_EXPLICIT_REQUEST_REQUIRED", step="get_pull")
            # The pinned 1.2.4 bundle still rejects draft_request. Draft posting
            # remains fail-closed until plugin PRs #1 and #4 are integrated,
            # the resulting bundle is re-pinned, and identity is re-verified.
            payload["draft_request"] = draft_request
        item = self.request(repo, "submit_review", payload)
        if not self._match(item, head, marker):
            raise AppError("APP_REVIEW_RECEIPT_MISMATCH", unknown=True, step="submit_review")
        return self._step("submit_review", lambda: self._result(repo, number, item, marker))

    def reconcile(self, repo, number, head, marker):
        """Read-only lookup of an unresolved review; absence never permits repost."""
        self._validate(repo, number, head, marker)
        try:
            self.identity(repo)
            snap = self.request(repo, "get_pull", {"number": number})
            if not isinstance(snap, dict) or (snap.get("head") or {}).get("sha") != head or snap.get("state") != "open":
                raise AppError("APP_READBACK_HEAD_MOVED", unknown=True, step="get_pull")
            found = []
            for page in range(1, 101):
                items = self.request(repo, "list_reviews", {"number": number, "page": page, "per_page": 100})
                if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                    raise AppError("APP_REVIEW_READBACK_INVALID", unknown=True, step="list_reviews")
                found.extend(item for item in items if self._match(item, head, marker))
                if len(items) < 100:
                    if len(found) == 1:
                        return self._step("list_reviews", lambda: self._result(repo, number, found[0], marker))
                    raise AppError("APP_REVIEW_UNRESOLVED", unknown=True, step="list_reviews")
            raise AppError("APP_READBACK_LIMIT", unknown=True, step="list_reviews")
        except AppError as exc:
            # The code stays APP_REVIEW_UNRESOLVED; the record keeps where and why.
            raise AppError("APP_REVIEW_UNRESOLVED", unknown=True, step=exc.step, plugin_code=exc.plugin_code,
                           execution=exc.execution,
                           cause=exc.code if exc.code != "APP_REVIEW_UNRESOLVED" else None) from None
