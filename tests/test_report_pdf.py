import base64
import importlib
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from odoo_mcp.odoo_client import OdooClient
from odoo_mcp.tool_helpers import resolve_report_name
from tests.test_batch_write import FakeCtx

PDF_BYTES = b"%PDF-1.4 fake quotation"


class ReportClient:
    def __init__(self, content=PDF_BYTES, found=True):
        self.content = content
        self.found = found
        self.rendered = []
        self.portal = []

    def execute_method(self, model, method, *args, **kwargs):
        assert method == "read"
        if not self.found:
            return []
        return [{"id": args[0][0], "display_name": "S17830"}]

    def fetch_report_pdf(self, report_name, record_ids):
        self.rendered.append((report_name, record_ids))
        return self.content

    def fetch_portal_pdf(self, model, record_id):
        self.portal.append((model, record_id))
        return self.content


def test_get_report_pdf_uses_model_default_and_returns_content():
    server = importlib.import_module("odoo_mcp.server")
    client = ReportClient()

    report = server.get_report_pdf(FakeCtx(client), "sale.order", 17830)

    assert report["success"] is True
    assert report["report_name"] == "sale.report_saleorder"
    assert report["filename"] == "S17830.pdf"
    assert report["file_size"] == len(PDF_BYTES)
    assert base64.b64decode(report["data_base64"]) == PDF_BYTES
    assert report["source"] == "portal"
    assert client.portal == [("sale.order", 17830)]
    assert client.rendered == []


def test_get_report_pdf_uses_web_session_for_non_portal_models():
    server = importlib.import_module("odoo_mcp.server")
    client = ReportClient()

    report = server.get_report_pdf(FakeCtx(client), "stock.picking", 5)

    assert report["success"] is True
    assert report["source"] == "web_session"
    assert client.rendered == [("stock.report_deliveryslip", [5])]
    assert client.portal == []


def test_get_report_pdf_named_report_on_portal_model_uses_web_session():
    server = importlib.import_module("odoo_mcp.server")
    client = ReportClient()

    report = server.get_report_pdf(
        FakeCtx(client), "sale.order", 5, report_name="sale.report_saleorder_pro_forma"
    )

    assert report["source"] == "web_session"
    assert client.rendered == [("sale.report_saleorder_pro_forma", [5])]


def test_get_report_pdf_accepts_explicit_report_name():
    server = importlib.import_module("odoo_mcp.server")
    client = ReportClient()

    report = server.get_report_pdf(
        FakeCtx(client), "stock.picking", 5, report_name="stock.report_picking"
    )

    assert report["success"] is True
    assert client.rendered == [("stock.report_picking", [5])]


def test_get_report_pdf_omits_content_over_cap(monkeypatch):
    monkeypatch.setenv("ODOO_MCP_MAX_ATTACHMENT_BYTES", "8")
    server = importlib.import_module("odoo_mcp.server")

    report = server.get_report_pdf(FakeCtx(ReportClient()), "account.move", 4)

    assert report["success"] is True
    assert report["data_included"] is False
    assert report["data_base64"] is None
    assert "cap is 8" in report["warnings"][0]


def test_get_report_pdf_rejects_bad_input_and_missing_records():
    server = importlib.import_module("odoo_mcp.server")
    client = ReportClient()

    no_default = server.get_report_pdf(FakeCtx(client), "res.partner", 1)
    assert no_default["success"] is False
    assert "No default report" in no_default["error"]

    bad_name = server.get_report_pdf(
        FakeCtx(client), "sale.order", 1, report_name="../web/login"
    )
    assert bad_name["success"] is False
    assert "Invalid report name" in bad_name["error"]

    bad_id = server.get_report_pdf(FakeCtx(client), "sale.order", 0)
    assert bad_id["success"] is False

    missing = server.get_report_pdf(FakeCtx(ReportClient(found=False)), "sale.order", 9)
    assert missing["success"] is False
    assert "Record not found" in missing["error"]
    assert client.rendered == []
    assert client.portal == []


def test_resolve_report_name_defaults_and_validation():
    assert resolve_report_name("account.move", None) == "account.report_invoice"
    assert resolve_report_name("x.y", " sale.report_saleorder ") == (
        "sale.report_saleorder"
    )
    with pytest.raises(ValueError):
        resolve_report_name("sale.order", "no_dot")


class _OdooWebHandler(BaseHTTPRequestHandler):
    accept_login = True
    pdf = PDF_BYTES

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        params = json.loads(self.rfile.read(length))["params"]
        ok = self.accept_login and params["password"] == "secret"
        body = json.dumps({"result": {"uid": 7 if ok else False}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if ok:
            self.send_header("Set-Cookie", "session_id=abc; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if "session_id=abc" not in (self.headers.get("Cookie") or ""):
            self.send_response(403)
            self.end_headers()
            return
        self.server.paths.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.end_headers()
        self.wfile.write(self.pdf)


@pytest.fixture
def odoo_web():
    httpd = HTTPServer(("127.0.0.1", 0), _OdooWebHandler)
    httpd.paths = []
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def _client(httpd, password="secret"):
    client = OdooClient.__new__(OdooClient)
    client.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    client.db = "db"
    client.username = "user"
    client.password = password
    client.timeout = 5
    client.verify_ssl = True
    return client


def test_fetch_report_pdf_logs_in_and_downloads(odoo_web):
    content = _client(odoo_web).fetch_report_pdf("sale.report_saleorder", [3, 4])

    assert content == PDF_BYTES
    assert odoo_web.paths == ["/report/pdf/sale.report_saleorder/3,4"]


def test_fetch_report_pdf_reports_refused_login(odoo_web):
    with pytest.raises(ValueError, match="web login was refused"):
        _client(odoo_web, password="api-key").fetch_report_pdf(
            "sale.report_saleorder", [3]
        )
    assert odoo_web.paths == []


def test_fetch_report_pdf_rejects_non_pdf(odoo_web, monkeypatch):
    monkeypatch.setattr(_OdooWebHandler, "pdf", b"<html>login</html>")
    with pytest.raises(ValueError, match="did not return a PDF"):
        _client(odoo_web).fetch_report_pdf("sale.report_saleorder", [3])


def test_fetch_portal_pdf_uses_share_link_without_login(odoo_web, monkeypatch):
    client = _client(odoo_web, password="api-key")
    calls = []

    def fake_execute(model, method, *args, **kwargs):
        calls.append((model, method, args, kwargs))
        return "/my/orders/3?access_token=tok&report_type=pdf"

    client.execute_method = fake_execute
    monkeypatch.setattr(
        _OdooWebHandler,
        "do_GET",
        lambda self: (
            self.server.paths.append(self.path),
            self.send_response(200),
            self.end_headers(),
            self.wfile.write(PDF_BYTES),
        ),
    )

    assert client.fetch_portal_pdf("sale.order", 3) == PDF_BYTES
    assert calls == [("sale.order", "get_portal_url", ([3],), {"report_type": "pdf"})]
    assert odoo_web.paths == ["/my/orders/3?access_token=tok&report_type=pdf"]


def test_fetch_portal_pdf_rejects_missing_link(odoo_web):
    client = _client(odoo_web)
    client.execute_method = lambda *args, **kwargs: False
    with pytest.raises(ValueError, match="no portal link"):
        client.fetch_portal_pdf("sale.order", 3)
