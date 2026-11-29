"""Explicit-store review admission CLI; no ambient routing or automatic retries."""

import argparse
from contextlib import closing
import json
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
_UNRECOGNIZED_ARGUMENTS = re.compile(r"(?i)(unrecognized arguments:\s*)(.*)$")


def _redact_following_value(value, start):
    """Redact a quoted or unquoted value that begins at start; return (text, end)."""
    if start < len(value) and value[start] in "\"'":
        end = _end_of_quoted(value, start)
        return value[start] + "[redacted]" + value[start], end
    token = re.match(r"\S+", value[start:])
    return "[redacted]", start + (len(token.group(0)) if token else 0)


def _redact_cli_payload(payload):
    """Redact argv values in an unrecognized-arguments payload; keep flag names."""
    pieces = []
    index = 0
    length = len(payload)
    while index < length:
        if payload[index].isspace():
            start = index
            while index < length and payload[index].isspace():
                index += 1
            pieces.append(payload[start:index])
            continue
        if payload[index] in "\"'":
            redacted, index = _redact_following_value(payload, index)
            pieces.append(redacted)
            continue
        token = re.match(r"\S+", payload[index:]).group(0)
        if token.startswith("-") and "=" in token:
            name, _sep, _value = token.partition("=")
            pieces.append(name + "=[redacted]")
        elif token.startswith("-"):
            pieces.append(token)
        else:
            pieces.append("[redacted]")
        index += len(token)
    return "".join(pieces)


def _sanitize_string(value):
    if not isinstance(value, str):
        return value
    # Redact an Authorization header through the end of the line, including Digest params.
    value = re.sub(r"(?i)(authorization\s*[:=])[^\n]*", r"\1 [redacted]", value)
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


def _sanitize_argparse_message(message):
    """Sanitize argparse errors and redact every value in unrecognized-arguments payloads."""
    text = _sanitize_string(str(message))
    match = _UNRECOGNIZED_ARGUMENTS.search(text)
    if not match:
        return text
    return text[:match.start(2)] + _redact_cli_payload(match.group(2))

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
        result["grant"] = _safe_fields(dict(row), _GRANT_KEYS)
        result["claim"] = None if claim is None else _safe_fields(claim, _RECEIPT_KEYS)
        receipt = None if claim is None else claim.get("receipt")
        result["receipt"] = None if receipt is None else _safe_fields(receipt, _RECEIPT_KEYS)
    if args.case_id is not None:
        result["receipts"] = [
            _safe_fields(receipt, _RECEIPT_KEYS)
            for receipt in get_case_receipts(args.case_id, store_path=args.store)
        ]
    return result


def cmd_reviewer_admission(args, *, transport=None):
    try:
        if args.admission_command == "issue":
            packet = Path(args.packet).read_bytes()
            expires_at = args.expires_at if args.expires_at is not None else time.time() + args.expires_in
            grant_id = issue_grant(
                store_path=args.store, packet=packet, case_id=args.case_id,
                reviewer_principal=args.reviewer, author_principal=args.author,
                route=_route(args), expires_at=expires_at, max_tokens=args.max_tokens,
            )
            result = {"grant_id": grant_id, "packet_digest": packet_digest(packet)}
        elif args.admission_command == "revoke":
            revoke_grant(args.grant_id, store_path=args.store)
            result = {"grant_id": args.grant_id, "revoked": True}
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
            except Exception:
                # Provider errors can embed credentials or request bodies. Never echo them.
                print(
                    f"reviewer-admission: dispatch failed for request {_sanitize_string(args.request_id)}; "
                    "inspect status and reconcile any unresolved claim; no automatic resend",
                    file=sys.stderr,
                )
                return 1
            result = _safe_fields(receipt, _RECEIPT_KEYS)
        else:
            raise AdmissionDenied("unknown admission command")
    except ReconciliationRequired as exc:
        print(f"reviewer-admission: {_sanitize_string(str(exc))}", file=sys.stderr)
        return 3
    except AdmissionDenied as exc:
        print(f"reviewer-admission: {_sanitize_string(str(exc))}", file=sys.stderr)
        return 1
    except OSError:
        print("reviewer-admission: cannot read packet file", file=sys.stderr)
        return 1
    except sqlite3.Error:
        print("reviewer-admission: admission store cannot be read", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0



def _attach_sanitizing_error(parser):
    """Keep argparse conversion and usage errors from echoing secret-shaped values."""

    def error(message):
        parser.print_usage(sys.stderr)
        parser.exit(2, f"{parser.prog}: error: {_sanitize_argparse_message(message)}\n")

    parser.error = error


def register_reviewer_admission_subparser(subparsers, root_parser=None):
    parser = subparsers.add_parser(
        "reviewer-admission", help="Explicit opt-in private reviewer admission", allow_abbrev=False,
    )
    _attach_sanitizing_error(parser)
    if root_parser is not None:
        # Leftover/unrecognized arguments are reported by the top-level parser.
        _attach_sanitizing_error(root_parser)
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
