"""Local review UI: upload a tickets CSV, run the triage, review flagged tickets, export results.

    python server.py [--port 8765] [--load output]

Standard library only. It reuses the same pipeline as main.py, so the UI and the CLI cannot drift.

Safety, because this tool spends API credits and handles customer text:
  * binds to 127.0.0.1 only (there is deliberately no --host option)
  * rejects requests whose Host header is not localhost (DNS-rebinding defence)
  * every POST needs a custom header, which browsers will not send cross-site without a
    CORS preflight that we never answer (CSRF defence)
  * upload size and row count are capped, so one upload cannot run up a bill
  * the API key never leaves the server
  * exported CSV cells are neutralised against spreadsheet formula injection
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from triage import pipeline
from triage.config import ROOT, Settings
from triage.gate import REASON_TEXT
from triage.llm_client import LLMClient, LLMError
from triage.loader import load_tickets
from triage.models import CATEGORIES, PRIORITIES

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_ROWS = 1000
FRONTEND = ROOT / "frontend" / "index.html"
DEFAULT_DATA_DIR = ROOT / "ui_data"


def csv_safe(value) -> str:
    """Stop a spreadsheet from running a ticket field as a formula (=, +, -, @, tab, CR)."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


class Problem(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class App:
    """All server state. One local user, so one session held in memory."""

    def __init__(self, data_dir: Path, settings: Optional[Settings] = None):
        self.data_dir = data_dir
        self.settings = settings
        self.lock = threading.Lock()
        self.allowed_hosts: set[str] = set()
        self.upload: Optional[dict] = None
        self.rows: list[dict] = []
        self.report: Optional[dict] = None
        self.reviews: dict[str, dict] = {}
        self.job: dict = {"state": "idle", "done": 0, "total": 0, "message": ""}
        data_dir.mkdir(parents=True, exist_ok=True)

    # ---- settings ----
    def _settings(self) -> Settings:
        return self.settings or Settings.from_env()

    # ---- upload ----
    def handle_upload(self, body: bytes, filename: str) -> dict:
        if not body:
            raise Problem(400, "The file is empty.")
        try:
            text = body.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise Problem(400, "The file is not valid UTF-8. Re-save it as CSV (UTF-8) and try again.")
        path = self.data_dir / "upload.csv"
        path.write_text(text, encoding="utf-8", newline="")
        try:
            tickets, issues = load_tickets(path)
        except (ValueError, csv.Error) as e:
            raise Problem(400, f"Could not read this CSV: {e}")
        if not tickets:
            raise Problem(400, "No usable tickets found in this file.")
        if len(tickets) > MAX_ROWS:
            raise Problem(413, f"{len(tickets)} tickets is over the {MAX_ROWS}-ticket limit for one upload.")
        with self.lock:
            if self.job["state"] == "running":
                raise Problem(409, "A run is in progress. Wait for it to finish.")
            self.upload = {"filename": filename[:120], "rows": len(tickets), "issues": issues[:20], "issue_count": len(issues),
                           "sample": [{"id": t.id, "subject": t.subject[:80]} for t in tickets[:5]]}
            self.rows, self.report, self.reviews = [], None, {}
            self.job = {"state": "idle", "done": 0, "total": len(tickets), "message": ""}
            return self.upload

    # ---- run ----
    def start_run(self, use_llm: bool) -> None:
        with self.lock:
            if self.upload is None:
                raise Problem(400, "Upload a CSV first.")
            if self.job["state"] == "running":
                raise Problem(409, "A run is already in progress.")
            self.job = {"state": "running", "done": 0, "total": self.upload["rows"], "message": "Starting"}
        threading.Thread(target=self._run, args=(use_llm,), daemon=True).start()

    def _set_job(self, **kw) -> None:
        with self.lock:
            self.job.update(kw)

    def _run(self, use_llm: bool) -> None:
        try:
            s = self._settings()
            llm, note = None, ""
            if use_llm and not s.api_key:
                note = "No API key found in .env, so this run used keyword rules only."
            elif use_llm:
                llm = LLMClient(s)
                self._set_job(message=f"Checking {s.model}")
                try:
                    llm.preflight()
                except LLMError as e:
                    if e.fatal:
                        raise RuntimeError(f"Cannot use model '{s.model}': {e}. Check OPENROUTER_API_KEY and TRIAGE_MODEL in .env.")
            self._set_job(message="Triaging tickets" if llm else "Running keyword rules")
            out = self.data_dir / "out"
            pipeline.run(s, self.data_dir / "upload.csv", out, llm=llm,
                         progress=lambda d, t: self._set_job(done=d, total=t))
            self._load_results(out)
            self._set_job(state="done", message=note)
        except Exception as e:  # report to the UI instead of dying silently in a thread
            self._set_job(state="error", message=str(e)[:400])

    def _load_results(self, out: Path) -> None:
        rows = json.loads((out / "decisions.json").read_text(encoding="utf-8"))
        report = json.loads((out / "report.json").read_text(encoding="utf-8"))
        with self.lock:
            self.rows, self.report, self.reviews = rows, report, {}

    def load_dir(self, out: Path) -> None:
        self._load_results(out)
        with self.lock:
            self.upload = {"filename": f"{out.name}/ (loaded)", "rows": len(self.rows), "issues": [], "issue_count": 0, "sample": [],
                           "loaded": True}  # a preloaded run has no source CSV on disk, so the UI must not offer to re-run it
            self.job = {"state": "done", "done": len(self.rows), "total": len(self.rows), "message": ""}

    # ---- reads ----
    def state(self) -> dict:
        s = self._settings()
        with self.lock:
            return {"upload": self.upload, "job": dict(self.job), "report": self.report, "model": s.model,
                    "has_key": bool(s.api_key), "max_rows": MAX_ROWS, "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
                    "reviewed": len(self.reviews)}

    def tickets(self) -> list[dict]:
        with self.lock:
            rows, reviews = list(self.rows), dict(self.reviews)
        out = []
        for r in rows:
            t, d = r["ticket"], r["decision"]
            out.append({
                "id": t["id"], "subject": t["subject"], "customer": t["customer"], "received_at": t["received_at"],
                "body": t["body"][:20000], "needs_review": d["needs_review"], "category": d["category"], "priority": d["priority"],
                "suggested_category": d["suggested_category"], "suggested_priority": d["suggested_priority"],
                "confidence": d["confidence"], "source": d["source"], "model_reason": d["model_reason"], "error": d["error"],
                "reasons": [{"code": c, "label": REASON_TEXT.get(c, c)} for c in d["reasons"]],
                "signals": d["signals"], "rules": d["rules"], "llm": d["llm"], "human": reviews.get(t["id"]),
            })
        return out

    # ---- review ----
    def review(self, payload: dict) -> dict:
        tid, action = payload.get("id"), payload.get("action")
        with self.lock:
            row = next((r for r in self.rows if r["ticket"]["id"] == tid), None)
            if row is None:
                raise Problem(404, "Unknown ticket id.")
            d = row["decision"]
            if action == "clear":
                self.reviews.pop(tid, None)
                return {"ok": True, "human": None}
            if action == "approve":
                cat, pri = d["suggested_category"], d["suggested_priority"]
                if not cat or not pri:
                    raise Problem(400, "This ticket has no suggestion to approve. Use Override.")
            elif action == "override":
                cat, pri = payload.get("category"), payload.get("priority")
            else:
                raise Problem(400, "Unknown action.")
            if cat not in CATEGORIES or pri not in PRIORITIES:
                raise Problem(400, "Pick a valid category and priority.")
            human = {"action": action, "category": cat, "priority": pri, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            self.reviews[tid] = human
            return {"ok": True, "human": human}

    # ---- export ----
    def export(self, kind: str) -> str:
        with self.lock:
            rows, reviews = list(self.rows), dict(self.reviews)
        if not rows:
            raise Problem(404, "Nothing to export yet. Run a triage first.")
        buf = io.StringIO(newline="")
        w = csv.writer(buf, lineterminator="\r\n")
        if kind == "queue":
            w.writerow(["id", "subject", "suggested_category", "suggested_priority", "confidence", "why_flagged", "status"])
            for r in rows:
                d = r["decision"]
                if d["needs_review"] and r["ticket"]["id"] not in reviews:
                    w.writerow([csv_safe(x) for x in (r["ticket"]["id"], r["ticket"]["subject"], d["suggested_category"],
                                                      d["suggested_priority"], d["confidence"],
                                                      "; ".join(REASON_TEXT.get(c, c) for c in d["reasons"]), "pending")])
            return buf.getvalue()
        w.writerow(["id", "category", "priority", "needs_review", "decided_by"])
        for r in rows:
            d, tid = r["decision"], r["ticket"]["id"]
            if tid in reviews:  # a human decision always wins, including over an auto-handled label
                cells = (tid, reviews[tid]["category"], reviews[tid]["priority"], "no", "human")
            elif not d["needs_review"]:
                cells = (tid, d["category"], d["priority"], "no", "model")
            else:
                cells = (tid, "", "", "yes", "pending")
            w.writerow([csv_safe(x) for x in cells])
        return buf.getvalue()


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TriageUI"

        def log_message(self, *args):  # keep the terminal quiet; tickets are customer data
            pass

        # -- plumbing --
        def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                             "font-src https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                             "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _guard(self, write: bool) -> None:
            if self.headers.get("Host", "") not in app.allowed_hosts:
                raise Problem(403, "Forbidden host.")
            if write and self.headers.get("X-Triage") != "1":
                raise Problem(403, "Missing X-Triage header.")

        def _body(self, limit: int) -> bytes:
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise Problem(400, "Bad Content-Length.")
            if n > limit:
                raise Problem(413, f"That file is over the {limit // (1024 * 1024)} MB limit.")
            return self.rfile.read(n)

        def _dispatch(self, fn) -> None:
            try:
                fn()
            except Problem as p:
                self._json(p.status, {"error": p.message})
            except Exception as e:  # never leak a stack trace to the page
                self._json(500, {"error": f"Server error: {type(e).__name__}"})

        # -- routes --
        def do_GET(self):
            self._dispatch(self._get)

        def do_POST(self):
            self._dispatch(self._post)

        def _get(self):
            self._guard(write=False)
            u = urlparse(self.path)
            if u.path == "/":
                self._send(200, FRONTEND.read_bytes(), "text/html; charset=utf-8")
            elif u.path == "/api/state":
                self._json(200, app.state())
            elif u.path == "/api/tickets":
                self._json(200, app.tickets())
            elif u.path == "/api/export":
                kind = parse_qs(u.query).get("kind", ["results"])[0]
                name = "review_queue.csv" if kind == "queue" else "results.csv"
                self._send(200, app.export(kind).encode("utf-8"), "text/csv; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="{name}"'})
            else:
                raise Problem(404, "Not found.")

        def _post(self):
            self._guard(write=True)
            u = urlparse(self.path)
            if u.path == "/api/upload":
                name = self.headers.get("X-Filename", "tickets.csv")
                self._json(200, app.handle_upload(self._body(MAX_UPLOAD_BYTES), name))
            elif u.path in ("/api/run", "/api/review"):
                try:
                    payload = json.loads(self._body(64 * 1024) or b"{}")
                except ValueError:
                    raise Problem(400, "Body must be JSON.")
                if not isinstance(payload, dict):
                    raise Problem(400, "Body must be a JSON object.")
                if u.path == "/api/run":
                    app.start_run(bool(payload.get("use_llm", True)))
                    self._json(202, {"started": True})
                else:
                    self._json(200, app.review(payload))
            else:
                raise Problem(404, "Not found.")

    return Handler


def serve(app: App, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    real = httpd.server_address[1]
    app.allowed_hosts = {f"127.0.0.1:{real}", f"localhost:{real}"}
    return httpd


def main() -> int:
    p = argparse.ArgumentParser(description="Local ticket-triage review UI")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--load", type=Path, help="preload a finished run folder (needs decisions.json and report.json)")
    args = p.parse_args()
    app = App(DEFAULT_DATA_DIR)
    if args.load:
        app.load_dir(args.load)
    httpd = serve(app, args.port)
    port = httpd.server_address[1]
    s = app._settings()
    print(f"Triage UI on http://localhost:{port}   (local only)")
    print(f"Model: {s.model}   API key: {'found' if s.api_key else 'NOT set, rules-only runs'}   Limit: {MAX_ROWS} tickets per upload")
    print("Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
