"""Explicit-store review admission CLI; no ambient routing or automatic retries."""

import argparse
from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urlsplit

from hermes_cli.reviewer_admission import (
    AdmissionDenied, ReconciliationRequired, ReviewResult, ReviewRoute,
    ReviewSession, dispatch_private_review, get_case_receipts, get_claim,
    issue_grant, packet_digest, revoke_grant,
)


_GRANT_KEYS = (
    "grant_id", "packet_digest", "case_id", "reviewer_principal",
    "author_principal", "route_id", "account_id", "model", "max_tokens",
    "tools_allowed", "fallback_allowed", "parent_allowed", "expires_at", "revoked_at",
)
_RECEIPT_KEYS = (
    "grant_id", "request_id", "case_id", "packet_digest", "reviewer_principal",
    "author_principal", "route_id", "account_id", "model", "session_id",
    "claimed_at", "text", "served_model", "timestamp",
)
_CREDENTIAL_NAME = re.compile(
    r"(?i)(?:api[_-]?key|access[_-]?token|(?<![A-Za-z0-9_])token(?![A-Za-z0-9_])|secret|password|authorization)"
)
_ASSIGNMENT = re.compile(
    r"(?i)(?:([\"'])(api[_-]?key|access[_-]?token|token|secret|password|authorization)\1"
    r"|(api[_-]?key|access[_-]?token|(?<![A-Za-z0-9_])token(?![A-Za-z0-9_])|secret|password|authorization))"
    r"\s*[:=]\s*"
)


def _end_of_quoted(value, start):
    """Index just after a quoted span that starts at start, honoring backslash escapes."""
    quote = value[start]
    index = start + 1
    while index < len(value):
        if value[index] == "\\" and index + 1 < len(value):
            index += 2
            continue
        if value[index] == quote:
            return index + 1
        index += 1
    return len(value)


_FLAG = re.compile(
    r"(?i)(--?" + _CREDENTIAL_NAME.pattern[len("(?i)"):] + r")(?=\s)"
)


def _redact_following_value(value, start):
    """Redact a quoted or unquoted value that begins at start; return (text, end)."""
    if start < len(value) and value[start] in "\"'`":
        end = _end_of_quoted(value, start)
        return value[start] + "[redacted]" + value[start], end
    token = re.match(r"\S+", value[start:])
    return "[redacted]", start + (len(token.group(0)) if token else 0)



_URL_AUTHORITY = re.compile(r"(?i)(https?://)([^/?#\s]+)")


def _redact_url_userinfo(value):
    """Redact the password in http(s) URL userinfo, splitting at the first colon."""

    def replace(match):
        prefix, authority = match.group(1), match.group(2)
        if "@" not in authority:
            return match.group(0)
        userinfo, _sep, host = authority.rpartition("@")
        if ":" not in userinfo:
            return match.group(0)
        user, _sep, _password = userinfo.partition(":")
        return prefix + user + ":[redacted]@" + host

    return _URL_AUTHORITY.sub(replace, value)


def _sanitize_string(value):
    if not isinstance(value, str):
        return value
    # Redact an Authorization header through the end of the line, including Digest params.
    value = re.sub(r"(?i)(authorization\s*[:=])[^\n]*", r"\1 [redacted]", value)
    value = _redact_url_userinfo(value)
    pieces = []
    cursor = 0
    for match in _ASSIGNMENT.finditer(value):
        # Skip names that were already swallowed by the Authorization-line pass.
        if match.start() < cursor:
            continue
        pieces.append(value[cursor:match.end()])
        redacted, cursor = _redact_following_value(value, match.end())
        pieces.append(redacted)
    pieces.append(value[cursor:])
    value = "".join(pieces)
    # Space-delimited CLI flags: --api-key VALUE / --access-token 'quoted value'
    pieces = []
    cursor = 0
    for match in _FLAG.finditer(value):
        if match.start() < cursor:
            continue
        space = re.match(r"\s+", value[match.end():])
        if not space:
            continue
        index = match.end() + space.end()
        pieces.append(value[cursor:index])
        redacted, cursor = _redact_following_value(value, index)
        pieces.append(redacted)
    pieces.append(value[cursor:])
    return "".join(pieces)


def _sanitize_argparse_message(_message):
    """Never echo argparse message bodies; they routinely include user-supplied values."""
    return "invalid or unrecognized arguments"


def _safe_fields(value, keys):
    # Do not recursively print unknown blobs, even under an otherwise known key.
    # Also redact credential-like substrings inside otherwise allowed strings
    # such as receipt text.
    result = {}
    for key in keys:
        if key not in value:
            continue
        item = value[key]
        if item is None or type(item) in (int, float, bool):
            result[key] = item
        elif type(item) is str:
            result[key] = _sanitize_string(item)
    return result


_PUBLIC_ID_KEYS = ("grant_id", "packet_digest", "session_id")
_PUBLIC_NUMERIC_KEYS = (
    "max_tokens", "tools_allowed", "fallback_allowed", "parent_allowed",
    "expires_at", "revoked_at", "claimed_at", "timestamp",
)
_HEX_ID = re.compile(r"^[A-Fa-f0-9]{32,64}$")
_FIXED_ERRORS = {
    "admission_denied": "reviewer-admission: admission denied",
    "reconciliation_required": (
        "reviewer-admission: reconciliation required; inspect status and "
        "reconcile any unresolved claim; no automatic resend"
    ),
    "dispatch_failed": (
        "reviewer-admission: dispatch failed; inspect status and "
        "reconcile any unresolved claim; no automatic resend"
    ),
    "packet_unreadable": "reviewer-admission: cannot read packet file",
    "store_unreadable": "reviewer-admission: admission store cannot be read",
    "unexpected_error": "reviewer-admission: unexpected error",
}


def _is_public_id(value):
    return type(value) is str and _HEX_ID.fullmatch(value) is not None


def _public_fields(value):
    """Allowlist-only projection: generated ids and numeric fields, never free-form text."""
    result = {}
    if not isinstance(value, dict):
        return result
    for key in _PUBLIC_ID_KEYS:
        item = value.get(key)
        if _is_public_id(item):
            result[key] = item
    for key in _PUBLIC_NUMERIC_KEYS:
        if key not in value:
            continue
        item = value[key]
        if item is None or type(item) in (int, float, bool):
            result[key] = item
    return result


def _grant_state(grant, claim):
    if grant and grant.get("revoked_at") is not None:
        return "revoked"
    receipt = None if not claim else claim.get("receipt")
    if receipt:
        return "completed"
    if claim is not None:
        return "claimed"
    return "issued"


def _debug_log(store, event, detail=""):
    """Append operator detail to a 600 sibling log; never print it."""
    if store is None:
        return
    path = Path(str(store) + ".debug.log")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            line = event if not detail else event + " " + _sanitize_string(str(detail))
            os.write(fd, (line.rstrip() + "\n").encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except OSError:
        return


def _reject(code, store=None, detail=""):
    _debug_log(store, code, detail)
    print(_FIXED_ERRORS[code], file=sys.stderr)
    return 3 if code == "reconciliation_required" else 1


def _receipt_artifact_path(store, grant_id, session_id):
    if store is None or not _is_public_id(grant_id) or not _is_public_id(session_id):
        return None
    return Path(str(store) + ".receipts") / f"{grant_id}-{session_id}.json"


def _write_receipt_artifact(store, receipt):
    grant_id = receipt.get("grant_id")
    session_id = receipt.get("session_id")
    path = _receipt_artifact_path(store, grant_id, session_id)
    if path is None:
        return False
    directory = path.parent
    directory.mkdir(mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    payload = {
        "grant_id": grant_id,
        "session_id": session_id,
        "text": receipt.get("text"),
        "served_model": receipt.get("served_model"),
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return True


def _public_receipt(receipt, store=None, write=False):
    if not receipt:
        return None
    result = _public_fields(receipt)
    text = receipt.get("text")
    result["text_present"] = type(text) is str
    if type(text) is str:
        result["text_chars"] = len(text)
    if write and store is not None:
        result["receipt_written"] = _write_receipt_artifact(store, receipt)
    else:
        path = _receipt_artifact_path(store, receipt.get("grant_id"), receipt.get("session_id"))
        result["receipt_written"] = bool(path and path.is_file())
    return result


_SDK_LOGGER_NAMES = (
    "openai", "openai._base_client", "openai._http_client",
    "httpx", "httpcore", "httpcore.http11", "httpcore.connection",
)


@contextmanager
def _quiet_sdk_logging():
    """Keep OpenAI/httpx debug output off stderr for one dispatch attempt."""
    previous = os.environ.pop("OPENAI_LOG", None)
    saved = []
    for name in _SDK_LOGGER_NAMES:
        logger = logging.getLogger(name)
        saved.append((logger, logger.level))
        logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        for logger, level in saved:
            logger.setLevel(level)
        if previous is None:
            os.environ.pop("OPENAI_LOG", None)
        else:
            os.environ["OPENAI_LOG"] = previous


def _single_attempt_complete(session):
    # Explicit route configuration is independent of profiles and ordinary chat.
    # Each route entry pins account_id/model/base_url and names an api_key_env.
    try:
        routes = json.loads(os.environ.get("HERMES_REVIEWER_ADMISSION_ROUTES", "{}"))
        binding = routes[session.route.route_id]
        if (binding["account_id"] != session.route.account_id
                or binding["model"] != session.route.model):
            raise ValueError("route binding mismatch")
        base_url = binding["base_url"]
        url = urlsplit(base_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.query or url.fragment):
            raise ValueError("explicit HTTPS endpoint required")
        api_key = os.environ[binding["api_key_env"]]
        if not api_key:
            raise ValueError("missing credential")
    except (KeyError, TypeError, ValueError, AttributeError):
        raise RuntimeError("trusted reviewer route is unavailable or does not match") from None

    # Unsupported binary text fails before opening a client; digesting stays byte-exact.
    content = session.packet.decode("utf-8")
    with _quiet_sdk_logging():
        import httpx
        from openai import OpenAI

        with httpx.Client(follow_redirects=False, trust_env=False, timeout=60.0) as http_client:
            with OpenAI(
                api_key=api_key, base_url=base_url, max_retries=0, timeout=60.0,
                organization="", project="", http_client=http_client,
            ) as client:
                return client.chat.completions.create(
                    model=session.route.model,
                    messages=[{"role": "user", "content": content}],
                    max_tokens=session.max_tokens,
                )


def trusted_review_transport(session: ReviewSession, *, complete=None) -> ReviewResult:
    if (session.tools != [] or session.parent_session_id is not None
            or session.thread_id is not None or session.history != ()
            or session.fallback_routes != () or not isinstance(session.packet, bytes)
            or type(session.max_tokens) is not int or session.max_tokens <= 0
            or session.route.included is not True or session.route.fallback_routes != ()):
        raise AdmissionDenied("review transport requires an isolated included session")
    response = (complete if complete is not None else _single_attempt_complete)(session)
    text = response.choices[0].message.content
    served_model = response.model
    if (not isinstance(text, str) or not isinstance(served_model, str)
            or not served_model or served_model != served_model.strip()):
        raise RuntimeError("review response requires text and an actual served model")
    return ReviewResult(text=text, served_model=served_model)


def _route(args):
    if args.included is not True:
        raise AdmissionDenied("only an included primary route without fallback is allowed")
    return ReviewRoute(args.route_id, args.account_id, args.model, included=True, fallback_routes=())


def _status(args):
    result = {}
    if args.grant_id is not None:
        claim = get_claim(args.grant_id, store_path=args.store)
        # The public API returns None for BOTH unclaimed and unknown grants.
        # This read-only inspection supplies metadata without changing admission rules.
        with closing(sqlite3.connect(
            Path(args.store).absolute().as_uri() + "?mode=ro", uri=True,
        )) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT " + ", ".join(_GRANT_KEYS) + " FROM reviewer_grants WHERE grant_id = ?",
                (args.grant_id,),
            ).fetchone()
        if row is None:
            raise AdmissionDenied("unknown grant")
        grant = dict(row)
        result["grant"] = _public_fields(grant)
        result["grant"]["state"] = _grant_state(grant, claim)
        result["claim"] = None if claim is None else _public_fields(claim)
        receipt = None if claim is None else claim.get("receipt")
        result["receipt"] = _public_receipt(receipt, store=args.store, write=False)
    if args.case_id is not None:
        receipts = [
            _public_receipt(receipt, store=args.store, write=False)
            for receipt in get_case_receipts(args.case_id, store_path=args.store)
        ]
        result["receipts"] = receipts
        result["receipt_count"] = len(receipts)
    return result


def cmd_reviewer_admission(args, *, transport=None):
    store = getattr(args, "store", None)
    try:
        if args.admission_command == "issue":
            packet = Path(args.packet).read_bytes()
            expires_at = args.expires_at if args.expires_at is not None else time.time() + args.expires_in
            grant_id = issue_grant(
                store_path=args.store, packet=packet, case_id=args.case_id,
                reviewer_principal=args.reviewer, author_principal=args.author,
                route=_route(args), expires_at=expires_at, max_tokens=args.max_tokens,
            )
            result = _public_fields({"grant_id": grant_id, "packet_digest": packet_digest(packet)})
        elif args.admission_command == "revoke":
            revoke_grant(args.grant_id, store_path=args.store)
            result = {"revoked": True}
            if _is_public_id(args.grant_id):
                result["grant_id"] = args.grant_id
        elif args.admission_command == "status":
            if args.grant_id is None and args.case_id is None:
                raise AdmissionDenied("status requires --grant-id and/or --case-id")
            result = _status(args)
        elif args.admission_command == "dispatch":
            if getattr(args, "fallback_available", False) is not False:
                raise AdmissionDenied("fallback availability must be explicitly false")
            packet = Path(args.packet).read_bytes()
            route = _route(args)
            try:
                receipt = dispatch_private_review(
                    store_path=args.store, grant_id=args.grant_id, packet=packet,
                    case_id=args.case_id, reviewer_principal=args.reviewer,
                    route=route, fallback_available=False, request_id=args.request_id,
                    transport=trusted_review_transport if transport is None else transport,
                )
            except ReconciliationRequired:
                raise
            except AdmissionDenied:
                raise
            except Exception as exc:
                # Provider errors can embed credentials or request bodies. Never echo them.
                return _reject("dispatch_failed", store, type(exc).__name__)
            result = _public_receipt(receipt, store=args.store, write=True)
        else:
            raise AdmissionDenied("unknown admission command")
    except ReconciliationRequired as exc:
        return _reject("reconciliation_required", store, type(exc).__name__)
    except AdmissionDenied as exc:
        return _reject("admission_denied", store, type(exc).__name__)
    except OSError as exc:
        return _reject("packet_unreadable", store, type(exc).__name__)
    except sqlite3.Error as exc:
        return _reject("store_unreadable", store, type(exc).__name__)
    except Exception as exc:
        return _reject("unexpected_error", store, type(exc).__name__)
    print(json.dumps(result, indent=2))
    return 0



def _attach_sanitizing_error(parser):
    """Keep argparse conversion and usage errors from echoing secret-shaped values."""

    def error(message):
        parser.print_usage(sys.stderr)
        parser.exit(2, f"{parser.prog}: error: {_sanitize_argparse_message(message)}\n")

    parser.error = error
    # Unrecognized leftovers are otherwise reported by the top-level hermes
    # parser. Fail here so the hook stays on this subparser only.
    original = parser.parse_known_args

    def parse_known_args(args=None, namespace=None):
        namespace, extras = original(args, namespace)
        if extras:
            parser.error("unrecognized arguments: " + " ".join(str(item) for item in extras))
        return namespace, extras

    parser.parse_known_args = parse_known_args


def register_reviewer_admission_subparser(subparsers):
    parser = subparsers.add_parser(
        "reviewer-admission", help="Explicit opt-in private reviewer admission", allow_abbrev=False,
    )
    _attach_sanitizing_error(parser)
    commands = parser.add_subparsers(dest="admission_command", required=True)
    for name in ("issue", "revoke", "status", "dispatch"):
        command = commands.add_parser(name, allow_abbrev=False)
        _attach_sanitizing_error(command)
        command.add_argument("--store", required=True, type=Path)
        command.set_defaults(func=cmd_reviewer_admission)
        if name in ("revoke", "dispatch"):
            command.add_argument("--grant-id", required=True)
        if name == "status":
            command.add_argument("--grant-id")
            command.add_argument("--case-id")
        if name in ("issue", "dispatch"):
            command.add_argument("--packet", required=True, type=Path)
            for flag in ("case-id", "reviewer", "route-id", "account-id", "model"):
                command.add_argument("--" + flag, required=True)
            command.add_argument("--included", required=True, action="store_true")
        if name == "issue":
            command.add_argument("--author", required=True)
            expiry = command.add_mutually_exclusive_group(required=True)
            expiry.add_argument("--expires-at", type=float)
            expiry.add_argument("--expires-in", type=float)
            command.add_argument("--max-tokens", type=int, default=1024)
        if name == "dispatch":
            command.add_argument("--request-id", required=True)
    return parser


__all__ = [
    "register_reviewer_admission_subparser", "cmd_reviewer_admission", "trusted_review_transport",
]
