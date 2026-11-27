import csv
import http.client
import io
import json
import threading
import time
from pathlib import Path

import pytest

import server
from triage.config import Settings


@pytest.fixture()
def srv(tmp_path: Path):
    app = server.App(tmp_path / "ui", Settings(api_key=""))  # no key: rules-only, no network
    httpd = server.serve(app, 0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield app, httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def call(port, method, path, body=None, headers=None, host=None):
    h = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest(method, path, skip_host=True)
    for k, v in h.items():
        conn.putheader(k, v)
    if body is not None:
        conn.putheader("Content-Length", str(len(body)))
    conn.endheaders(body)
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, data, dict(r.getheaders())


def post(port, path, body, **kw):
    headers = {"X-Triage": "1", **kw.pop("headers", {})}
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
    return call(port, "POST", path, body, headers, **kw)


def csv_bytes(rows, header=("id", "received_at", "customer", "subject", "body")):
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8")


def tickets(n=12):
    return csv_bytes([[f"T-{i:03d}", "d", "c", f"Invoice {i}", f"please send invoice number {i} for my records"] for i in range(n)])


def wait_done(port, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        st = json.loads(call(port, "GET", "/api/state")[1])
        if st["job"]["state"] in ("done", "error"):
            return st
        time.sleep(0.1)
    raise AssertionError("run did not finish")


# ---------- security guards ----------
def test_rejects_foreign_host(srv):
    _, port = srv
    assert call(port, "GET", "/api/state", host="evil.example")[0] == 403


def test_post_needs_custom_header(srv):
    _, port = srv
    s, _, _ = call(port, "POST", "/api/upload", tickets(), {"Content-Type": "text/csv"})  # no X-Triage
    assert s == 403


def test_security_headers_and_no_cors(srv):
    _, port = srv
    _, _, h = call(port, "GET", "/api/state")
    low = {k.lower(): v for k, v in h.items()}
    assert "frame-ancestors 'none'" in low["content-security-policy"]
    assert low["x-content-type-options"] == "nosniff"
    assert "access-control-allow-origin" not in low


# ---------- upload validation ----------
def test_upload_rejects_bad_files(srv):
    _, port = srv
    assert post(port, "/api/upload", b"")[0] == 400
    assert post(port, "/api/upload", b"\xff\xfe\x00bad")[0] == 400
    s, data, _ = post(port, "/api/upload", csv_bytes([["1", "x"]], header=("a", "b")))
    assert s == 400 and "missing required columns" in json.loads(data)["error"]


def test_upload_row_cap(srv, monkeypatch):
    _, port = srv
    monkeypatch.setattr(server, "MAX_ROWS", 5)
    assert post(port, "/api/upload", tickets(6))[0] == 413
    assert post(port, "/api/upload", tickets(5))[0] == 200


def test_upload_size_cap(srv, monkeypatch):
    _, port = srv
    monkeypatch.setattr(server, "MAX_UPLOAD_BYTES", 100)
    assert post(port, "/api/upload", tickets(20))[0] == 413


# ---------- full flow ----------
def test_full_flow_rules_only(srv):
    app, port = srv
    s, data, _ = post(port, "/api/upload", tickets(12), headers={"X-Filename": "mine.csv"})
    prev = json.loads(data)
    assert s == 200 and prev["rows"] == 12 and prev["filename"] == "mine.csv"

    assert post(port, "/api/run", {"use_llm": False})[0] == 202
    st = wait_done(port)
    assert st["job"]["state"] == "done" and st["report"]["totals"]["tickets"] == 12

    rows = json.loads(call(port, "GET", "/api/tickets")[1])
    assert len(rows) == 12 and all(r["needs_review"] for r in rows)  # rules-only: everything to a human
    tid = rows[0]["id"]

    # approve the suggestion, then override another, then reject a bad override
    s, data, _ = post(port, "/api/review", {"id": tid, "action": "approve"})
    assert s == 200 and json.loads(data)["human"]["category"] == rows[0]["suggested_category"]
    assert post(port, "/api/review", {"id": rows[1]["id"], "action": "override", "category": "Other", "priority": "Low"})[0] == 200
    assert post(port, "/api/review", {"id": rows[2]["id"], "action": "override", "category": "Nonsense", "priority": "Low"})[0] == 400
    assert post(port, "/api/review", {"id": "T-nope", "action": "approve"})[0] == 404

    s, data, h = call(port, "GET", "/api/export?kind=results")
    out = list(csv.DictReader(io.StringIO(data.decode())))
    assert s == 200 and "results.csv" in h.get("Content-Disposition", "")
    assert list(out[0].keys()) == ["id", "category", "priority", "needs_review", "decided_by"]
    by_id = {r["id"]: r for r in out}
    assert by_id[tid]["decided_by"] == "human" and by_id[tid]["needs_review"] == "no" and by_id[tid]["category"]
    assert by_id[rows[1]["id"]]["category"] == "Other"
    assert by_id[rows[3]["id"]] == {"id": rows[3]["id"], "category": "", "priority": "", "needs_review": "yes", "decided_by": "pending"}

    q = list(csv.DictReader(io.StringIO(call(port, "GET", "/api/export?kind=queue")[1].decode())))
    assert len(q) == 10  # 12 flagged minus 2 already decided


def test_clear_review_returns_ticket_to_pending(srv):
    _, port = srv
    post(port, "/api/upload", tickets(3))
    post(port, "/api/run", {"use_llm": False})
    wait_done(port)
    tid = json.loads(call(port, "GET", "/api/tickets")[1])[0]["id"]
    post(port, "/api/review", {"id": tid, "action": "approve"})
    post(port, "/api/review", {"id": tid, "action": "clear"})
    assert json.loads(call(port, "GET", "/api/tickets")[1])[0]["human"] is None


def test_run_without_upload_and_without_key(srv):
    _, port = srv
    assert post(port, "/api/run", {})[0] == 400
    post(port, "/api/upload", tickets(2))
    post(port, "/api/run", {"use_llm": True})  # asks for the model but there is no key
    st = wait_done(port)
    assert st["job"]["state"] == "done" and "No API key" in st["job"]["message"]


def test_second_upload_resets_previous_results(srv):
    _, port = srv
    post(port, "/api/upload", tickets(3))
    post(port, "/api/run", {"use_llm": False})
    wait_done(port)
    post(port, "/api/upload", tickets(4))
    st = json.loads(call(port, "GET", "/api/state")[1])
    assert st["report"] is None and st["upload"]["rows"] == 4
    assert json.loads(call(port, "GET", "/api/tickets")[1]) == []


# ---------- export safety ----------
def test_export_neutralises_formula_injection(srv):
    _, port = srv
    evil = csv_bytes([["=cmd|calc", "d", "c", '=HYPERLINK("http://x")', "please send invoice for my records"],
                      ["+1", "d", "c", "@SUM(A1)", "invoice please"]])
    post(port, "/api/upload", evil)
    post(port, "/api/run", {"use_llm": False})
    wait_done(port)
    for kind in ("results", "queue"):
        text = call(port, "GET", f"/api/export?kind={kind}")[1].decode()
        for row in csv.reader(io.StringIO(text)):
            for cell in row:
                assert cell[:1] not in ("=", "+", "@", "-"), (kind, cell)


def test_csv_safe_unit():
    assert server.csv_safe("=1+1") == "'=1+1" and server.csv_safe("hello") == "hello"
    assert server.csv_safe("-5") == "'-5" and server.csv_safe(None) == "" and server.csv_safe("\tx") == "'\tx"


def test_export_before_any_run_is_404(srv):
    _, port = srv
    assert call(port, "GET", "/api/export")[0] == 404
