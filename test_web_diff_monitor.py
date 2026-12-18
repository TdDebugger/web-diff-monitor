import json

import httpx
import pytest

from differ import compute_hash, extract_visible_text, generate_diff
from monitor import check_url, main, validate_url
from store import SnapshotStore


def test_extract_visible_text_strips_scripts_styles_svg_and_normalizes_whitespace():
    html = """
    <html>
      <head>
        <title>Pricing</title>
        <style>.btn { color: red; }</style>
      </head>
      <body>
        <script>console.log("ignore me");</script>
        <svg><text>Hidden Icon</text></svg>
        <noscript>Enable JS</noscript>
        <template><p>Template Text</p></template>
        <h1>Plans&nbsp;&amp;&nbsp;Pricing</h1>
        <p>Pro:   $19/mo</p>
        <table><tr><td>Tier</td><td>Value</td></tr></table>
      </body>
    </html>
    """
    extracted = extract_visible_text(
        html, content_type="text/html; charset=utf-8")
    assert extracted == "\n".join(
        [
            "Pricing",
            "Plans & Pricing",
            "Pro: $19/mo",
            "Tier Value",
        ]
    )

    plain = extract_visible_text(
        "  line 1  \n\n\tline   2  ", content_type="text/plain")
    assert plain == "line 1\nline 2"


def test_generate_diff_detects_no_change_and_unified_counts():
    unchanged = generate_diff("Plan: $19/mo", "Plan: $19/mo")
    assert unchanged.changed is False
    assert unchanged.diff_text == ""
    assert unchanged.added_lines == 0
    assert unchanged.removed_lines == 0

    changed = generate_diff(
        "Status: OK\nPlan: $19/mo",
        "Status: OK\nPlan: $29/mo",
    )
    assert changed.changed is True
    assert changed.added_lines == 1
    assert changed.removed_lines == 1
    assert "-Plan: $19/mo" in changed.diff_text
    assert "+Plan: $29/mo" in changed.diff_text

    h1 = compute_hash(extract_visible_text(
        "<script>var t=1;</script><p>Same</p>"))
    h2 = compute_hash(extract_visible_text(
        "<script>var t=9;</script><p>Same</p>"))
    assert len(h1) == 64
    assert h1 == h2


def test_store_persists_snapshots_changes_and_alert_status(tmp_path):
    store = SnapshotStore(tmp_path / "store.db")
    url = "https://example.com/status"

    assert store.get_latest_snapshot(url) is None
    assert store.list_urls() == []

    first = store.save_snapshot(url, "hash-1", "v1", status_code=200)
    second = store.save_snapshot(url, "hash-2", "v2", status_code=200)
    assert store.get_latest_snapshot(url).id == second.id

    change = store.record_change(
        url=url,
        old_snapshot_id=first.id,
        new_snapshot_id=second.id,
        old_hash="hash-1",
        new_hash="hash-2",
        diff_text="-v1\n+v2",
        added_lines=1,
        removed_lines=1,
        alerted=False,
    )
    assert change.alerted is False

    store.mark_change_alerted(change.id)
    records = store.get_recent_changes(url=url, limit=5)
    assert len(records) == 1
    assert records[0].alerted is True

    store.save_snapshot("https://alpha.example.com",
                        "hash-a", "alpha", status_code=200)
    assert store.list_urls() == ["https://alpha.example.com", url]


def test_validate_url_and_invalid_url_handling(tmp_path):
    assert validate_url(
        " https://example.com/docs ") == "https://example.com/docs"
    for bad in ("", "example.com", "ftp://example.com/file"):
        with pytest.raises(ValueError, match="Invalid URL"):
            validate_url(bad)

    store = SnapshotStore(tmp_path / "invalid.db")
    result = check_url("not-a-url", store)
    assert result.status == "error"
    assert "Invalid URL" in (result.error or "")


def test_check_url_lifecycle_baseline_unchanged_changed_and_noise_suppression(tmp_path):
    url = "https://example.com/pricing"
    store = SnapshotStore(tmp_path / "lifecycle.db")
    state = {"html": "<script>var t=1;</script><h1>Status</h1><p>Price: $10</p>"}
    alerts = []

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=state["html"],
            headers={"content-type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        r1 = check_url(url, store, client=client, alert_hook=alerts.append)
        assert r1.status == "baseline"
        assert r1.alert_sent is False
        assert len(alerts) == 0

        state["html"] = "<script>var t=2;</script><h1>Status</h1><p>Price: $10</p>"
        r2 = check_url(url, store, client=client, alert_hook=alerts.append)
        assert r2.status == "unchanged"
        assert r2.alert_sent is False
        assert len(alerts) == 0

        state["html"] = "<script>var t=3;</script><h1>Status</h1><p>Price: $20</p>"
        r3 = check_url(url, store, client=client, alert_hook=alerts.append)
        assert r3.status == "changed"
        assert r3.added_lines == 1
        assert r3.removed_lines == 1
        assert "-Price: $10" in r3.diff_text
        assert "+Price: $20" in r3.diff_text
        assert r3.alert_sent is True
        assert len(alerts) == 1

    records = store.get_recent_changes(url=url)
    assert len(records) == 1
    assert records[0].alerted is True


def test_check_url_sends_webhook_payload_and_records_webhook_failure(tmp_path):
    page_url = "https://example.com/pricing"
    webhook_url = "https://hooks.example.com/alert"
    store = SnapshotStore(tmp_path / "webhook.db")
    state = {"html": "<p>$15</p>", "webhook_code": 200}
    sent_payloads = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            sent_payloads.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(state["webhook_code"], json={"ok": True})
        return httpx.Response(
            200,
            text=state["html"],
            headers={"content-type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        baseline = check_url(page_url, store, client=client,
                             webhook_url=webhook_url)
        assert baseline.status == "baseline"
        assert sent_payloads == []

        state["html"] = "<p>$25</p>"
        ok_res = check_url(page_url, store, client=client,
                           webhook_url=webhook_url)
        assert ok_res.status == "changed"
        assert ok_res.alert_sent is True
        assert ok_res.alert_error is None
        assert len(sent_payloads) == 1
        assert sent_payloads[0]["event"] == "webpage_changed"
        assert "+$25" in sent_payloads[0]["diff"]

        state["html"] = "<p>$35</p>"
        state["webhook_code"] = 500
        fail_res = check_url(page_url, store, client=client,
                             webhook_url=webhook_url)
        assert fail_res.status == "changed"
        assert fail_res.alert_sent is False
        assert "Webhook failed" in (fail_res.alert_error or "")

    records = store.get_recent_changes(url=page_url)
    assert len(records) == 2
    assert records[0].alerted is False
    assert records[1].alerted is True


def test_check_url_handles_http_errors_and_alert_hook_exceptions(tmp_path):
    url = "https://example.com/health"
    store = SnapshotStore(tmp_path / "errors.db")
    state = {"status": 503, "html": "<p>ok</p>"}

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            state["status"],
            text=state["html"],
            headers={"content-type": "text/html"},
        )

    def broken_hook(_res):
        raise RuntimeError("console pipe closed")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        err = check_url(url, store, client=client)
        assert err.status == "error"
        assert "Fetch failed" in (err.error or "")

        state["status"] = 200
        assert check_url(url, store, client=client).status == "baseline"

        state["html"] = "<p>degraded</p>"
        changed = check_url(url, store, client=client, alert_hook=broken_hook)
        assert changed.status == "changed"
        assert changed.alert_sent is False
        assert "Alert hook failed" in (changed.alert_error or "")


def test_cli_check_list_history_and_no_alert_modes(tmp_path, capsys):
    db_path = str(tmp_path / "cli.db")
    url = "https://example.com/feed"
    state = {"status": 200, "html": "<p>Version 1</p>"}

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            state["status"],
            text=state["html"],
            headers={"content-type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert main(["check", url, "--db", db_path,
                    "--json"], client=client) == 0
        baseline_json = json.loads(capsys.readouterr().out)
        assert baseline_json[0]["status"] == "baseline"

        assert main(["check", url, "--db", db_path], client=client) == 0
        assert "[UNCHANGED]" in capsys.readouterr().out

        state["html"] = "<p>Version 2</p>"
        assert main(["check", url, "--db", db_path,
                    "--no-alert"], client=client) == 0
        no_alert_out = capsys.readouterr().out
        assert "[CHANGED]" in no_alert_out
        assert "alerts disabled" in no_alert_out

        state["html"] = "<p>Version 3</p>"
        assert main(["check", url, "--db", db_path], client=client) == 0
        assert "=== Webpage Change Alert ===" in capsys.readouterr().out

        assert main(["list", "--db", db_path, "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == [url]

        assert main(["history", "--url", url, "--db", db_path, "--json"]) == 0
        hist = json.loads(capsys.readouterr().out)
        assert len(hist) == 2
        assert hist[0]["alerted"] is True
        assert hist[1]["alerted"] is False

        assert main(["history", "--url", url, "--db", db_path]) == 0
        hist_text = capsys.readouterr().out
        assert "(alerted)" in hist_text
        assert "(unalerted)" in hist_text

        state["status"] = 404
        assert main(["check", url, "--db", db_path], client=client) == 1
        assert "[ERROR]" in capsys.readouterr().err
