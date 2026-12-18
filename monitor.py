import argparse
from collections.abc import Callable
from dataclasses import asdict, dataclass
import json
import sys
from urllib.parse import urlparse

import httpx

from differ import compute_hash, extract_visible_text, generate_diff
from store import DEFAULT_DB_PATH, SnapshotStore

DEFAULT_TIMEOUT = 15.0
DEFAULT_HEADERS = {"User-Agent": "web-diff-monitor/1.0"}


@dataclass
class CheckResult:
    url: str
    status: str  # "baseline" | "unchanged" | "changed" | "error"
    status_code: int | None = None
    content_hash: str | None = None
    previous_hash: str | None = None
    diff_text: str = ""
    added_lines: int = 0
    removed_lines: int = 0
    change_id: int | None = None
    alert_sent: bool = False
    alert_error: str | None = None
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def validate_url(url: str) -> str:
    """Validate that url is an absolute http or https URL."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Invalid URL '{url}'. Use a full http:// or https:// URL.")
    return cleaned


def fetch_page(
    url: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, str, str]:
    """Fetch a URL and return (status_code, content_type, response_text)."""
    target = validate_url(url)
    if client is not None:
        response = client.get(target, follow_redirects=True, timeout=timeout)
        response.raise_for_status()
        return (
            response.status_code,
            response.headers.get("content-type", "text/html"),
            response.text,
        )

    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers=DEFAULT_HEADERS,
    ) as temp_client:
        response = temp_client.get(target)
        response.raise_for_status()
        return (
            response.status_code,
            response.headers.get("content-type", "text/html"),
            response.text,
        )


def format_console_alert(result: CheckResult) -> str:
    """Format a readable terminal alert banner and unified diff."""
    old_short = (result.previous_hash or "")[:8]
    new_short = (result.content_hash or "")[:8]
    return "\n".join(
        [
            "=== Webpage Change Alert ===",
            f"URL:     {result.url}",
            f"Change:  #{result.change_id} (+{result.added_lines} / -{result.removed_lines})",
            f"Hash:    {old_short} -> {new_short}",
            "",
            result.diff_text,
        ]
    )


def send_webhook_alert(
    webhook_url: str,
    result: CheckResult,
    *,
    client: httpx.Client | None = None,
    timeout: float = 10.0,
) -> bool:
    """POST a JSON change notification payload to a webhook endpoint."""
    target = validate_url(webhook_url)
    payload = {
        "event": "webpage_changed",
        "url": result.url,
        "status_code": result.status_code,
        "change_id": result.change_id,
        "previous_hash": result.previous_hash,
        "content_hash": result.content_hash,
        "added_lines": result.added_lines,
        "removed_lines": result.removed_lines,
        "diff": result.diff_text,
    }

    if client is not None:
        response = client.post(target, json=payload, timeout=timeout)
        response.raise_for_status()
        return True

    with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS) as temp_client:
        response = temp_client.post(target, json=payload)
        response.raise_for_status()
        return True


def check_url(
    url: str,
    store: SnapshotStore,
    *,
    client: httpx.Client | None = None,
    webhook_url: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    alert_hook: Callable[[CheckResult], None] | None = None,
) -> CheckResult:
    """Fetch one URL, compare against its latest snapshot, and trigger alerts on diff."""
    try:
        target = validate_url(url)
    except ValueError as exc:
        return CheckResult(url=url.strip(), status="error", error=str(exc))

    try:
        status_code, content_type, body = fetch_page(
            target, client=client, timeout=timeout
        )
    except httpx.HTTPError as exc:
        return CheckResult(url=target, status="error", error=f"Fetch failed: {exc}")

    normalized_text = extract_visible_text(body, content_type=content_type)
    content_hash = compute_hash(normalized_text)
    latest = store.get_latest_snapshot(target)

    if latest is None:
        store.save_snapshot(target, content_hash, normalized_text, status_code)
        return CheckResult(
            url=target,
            status="baseline",
            status_code=status_code,
            content_hash=content_hash,
        )

    if latest.content_hash == content_hash:
        return CheckResult(
            url=target,
            status="unchanged",
            status_code=status_code,
            content_hash=content_hash,
            previous_hash=latest.content_hash,
        )

    diff = generate_diff(
        latest.text_content,
        normalized_text,
        from_label="previous",
        to_label="current",
    )
    new_snapshot = store.save_snapshot(
        target, content_hash, normalized_text, status_code
    )
    change = store.record_change(
        url=target,
        old_snapshot_id=latest.id,
        new_snapshot_id=new_snapshot.id,
        old_hash=latest.content_hash,
        new_hash=content_hash,
        diff_text=diff.diff_text,
        added_lines=diff.added_lines,
        removed_lines=diff.removed_lines,
        alerted=False,
    )

    result = CheckResult(
        url=target,
        status="changed",
        status_code=status_code,
        content_hash=content_hash,
        previous_hash=latest.content_hash,
        diff_text=diff.diff_text,
        added_lines=diff.added_lines,
        removed_lines=diff.removed_lines,
        change_id=change.id,
    )

    if webhook_url or alert_hook:
        webhook_ok = True
        hook_ok = True
        errors: list[str] = []

        if webhook_url:
            try:
                send_webhook_alert(
                    webhook_url, result, client=client, timeout=timeout
                )
            except (httpx.HTTPError, ValueError) as exc:
                webhook_ok = False
                errors.append(f"Webhook failed: {exc}")

        if alert_hook:
            try:
                alert_hook(result)
            except Exception as exc:
                hook_ok = False
                errors.append(f"Alert hook failed: {exc}")

        if errors:
            result.alert_error = "; ".join(errors)

        if webhook_ok and hook_ok:
            store.mark_change_alerted(change.id)
            result.alert_sent = True

    return result


def check_urls(
    urls: list[str],
    store: SnapshotStore,
    *,
    client: httpx.Client | None = None,
    webhook_url: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    alert_hook: Callable[[CheckResult], None] | None = None,
) -> list[CheckResult]:
    """Check multiple URLs sequentially while reusing one HTTP client."""
    if client is not None:
        return [
            check_url(
                url,
                store,
                client=client,
                webhook_url=webhook_url,
                timeout=timeout,
                alert_hook=alert_hook,
            )
            for url in urls
        ]

    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers=DEFAULT_HEADERS,
    ) as shared_client:
        return [
            check_url(
                url,
                store,
                client=shared_client,
                webhook_url=webhook_url,
                timeout=timeout,
                alert_hook=alert_hook,
            )
            for url in urls
        ]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="web-diff-monitor",
        description="Track webpage changes with SHA-256 SQLite snapshots and diffs.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser(
        "check", help="Fetch one or more URLs and detect changes."
    )
    check_parser.add_argument(
        "urls", nargs="+", help="One or more http(s) URLs.")
    check_parser.add_argument(
        "--db", default=str(DEFAULT_DB_PATH), help="Path to SQLite snapshot DB."
    )
    check_parser.add_argument(
        "--webhook", default=None, help="Optional webhook URL for JSON alerts."
    )
    check_parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    check_parser.add_argument(
        "--no-alert",
        action="store_true",
        help="Record changes without printing alert banners or sending webhooks.",
    )
    check_parser.add_argument(
        "--json", action="store_true", help="Print results as JSON."
    )

    history_parser = subparsers.add_parser(
        "history", help="Show recorded change diffs."
    )
    history_parser.add_argument("--url", default=None, help="Filter by URL.")
    history_parser.add_argument(
        "--limit", type=int, default=10, help="Max changes to display (default: 10)."
    )
    history_parser.add_argument(
        "--db", default=str(DEFAULT_DB_PATH), help="Path to SQLite snapshot DB."
    )
    history_parser.add_argument(
        "--json", action="store_true", help="Print history as JSON."
    )

    list_parser = subparsers.add_parser("list", help="List tracked URLs.")
    list_parser.add_argument(
        "--db", default=str(DEFAULT_DB_PATH), help="Path to SQLite snapshot DB."
    )
    list_parser.add_argument(
        "--json", action="store_true", help="Print URLs as JSON."
    )

    return parser


def main(
    argv: list[str] | None = None,
    *,
    client: httpx.Client | None = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    store = SnapshotStore(args.db)

    if args.command == "list":
        urls = store.list_urls()
        if args.json:
            print(json.dumps(urls, indent=2))
        elif not urls:
            print("No tracked URLs yet.")
        else:
            for url in urls:
                print(url)
        return 0

    if args.command == "history":
        records = store.get_recent_changes(url=args.url, limit=args.limit)
        if args.json:
            print(json.dumps([asdict(rec) for rec in records], indent=2))
        elif not records:
            print("No recorded changes yet.")
        else:
            for rec in records:
                alert_flag = "alerted" if rec.alerted else "unalerted"
                print(
                    f"[#{rec.id}] {rec.detected_at} | {rec.url} | "
                    f"+{rec.added_lines}/-{rec.removed_lines} ({alert_flag})"
                )
        return 0

    webhook_url = None if args.no_alert else args.webhook
    console_hook = (
        None
        if (args.json or args.no_alert)
        else (lambda res: print(format_console_alert(res)))
    )

    results = check_urls(
        args.urls,
        store,
        client=client,
        webhook_url=webhook_url,
        timeout=args.timeout,
        alert_hook=console_hook,
    )

    if args.json:
        print(json.dumps([res.to_dict() for res in results], indent=2))
    else:
        for res in results:
            if res.status == "baseline":
                print(
                    f"[BASELINE]  {res.url} (hash {(res.content_hash or '')[:8]})")
            elif res.status == "unchanged":
                print(f"[UNCHANGED] {res.url} (no change)")
            elif res.status == "changed" and args.no_alert:
                print(
                    f"[CHANGED]   {res.url} "
                    f"(+{res.added_lines}/-{res.removed_lines}, alerts disabled)"
                )
            elif res.status == "error":
                print(f"[ERROR]     {res.url} -> {res.error}", file=sys.stderr)

            if res.alert_error:
                print(
                    f"[ALERT ERR] {res.url} -> {res.alert_error}", file=sys.stderr)

    has_failure = any(res.status == "error" or bool(res.alert_error)
                      for res in results)
    return 1 if has_failure else 0


if __name__ == "__main__":
    raise SystemExit(main())
