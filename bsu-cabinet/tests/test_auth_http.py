"""Tests for bsu-auth and bsu-http fail-closed guard, cookie storage, and read-back."""

from __future__ import annotations

import http.server
import io
import json
import os
import stat
import sys
import threading
from pathlib import Path
from typing import ClassVar

import pytest

from bsu_cabinet import auth, dump, http_client


class _FakeCabinetHandler(http.server.BaseHTTPRequestHandler):
    log_requests: ClassVar[list[tuple[str, str, bytes]]] = []
    pages: ClassVar[list[str]] = []
    auth_ok: ClassVar[bool] = True
    not_authorize: ClassVar[bool] = False

    def log_message(self, format: str, *args) -> None:
        return

    def do_GET(self) -> None:
        self.log_requests.append(("GET", self.path, b""))
        if not self.auth_ok and self.path != "/Login":
            self.send_response(302)
            self.send_header("Location", "/Login")
            self.end_headers()
            return
        page = self.pages.pop(0) if self.pages else f"<html><body>page:{self.path}</body></html>"
        body = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Set-Cookie", "ASP.NET_SessionId=fake123; Path=/; HttpOnly")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        self.log_requests.append(("POST", self.path, raw))
        if self.not_authorize:
            body = json.dumps("NotAuthorize").encode()
        else:
            body = json.dumps({"Status": "OK", "Title": "ok", "obj": {"Key": "k1"}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def fake_server():
    _FakeCabinetHandler.log_requests = []
    _FakeCabinetHandler.pages = []
    _FakeCabinetHandler.auth_ok = True
    _FakeCabinetHandler.not_authorize = False
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeCabinetHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", _FakeCabinetHandler
    finally:
        srv.shutdown()
        srv.server_close()


def test_save_cookies_chmod_600(tmp_path: Path):
    cookie_file = tmp_path / "cookies.json"
    auth.save_cookies([{"name": "ASP.NET_SessionId", "value": "abc", "domain": "127.0.0.1"}], cookie_file)
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(cookie_file).st_mode) == 0o600
    jar = auth.load_cookie_jar(cookie_file)
    assert len(jar) == 1


@pytest.mark.parametrize(
    "action",
    [
        "Teacher/PersonalPlanSaveTable",
        "Teacher/PersonalPlanMainAdd",
        "Teacher/PersonalPlanMainSave",
        "Teacher/PersonalPlanChangeStatus/1",
        "Teacher/CardOneSave",
        "Teacher/UnknownEndpoint",
    ],
)
def test_mutating_post_blocked_without_apply(tmp_path: Path, fake_server, action: str):
    base_url, handler = fake_server
    client = http_client.BsuHttpClient(cookie_file=tmp_path / "cookies.json", base_url=base_url)
    with pytest.raises(http_client.WriteBlockedError):
        client.post(action, {"Key": "1"})
    assert handler.log_requests == []


def test_readonly_post_allowed_without_apply(tmp_path: Path, fake_server):
    base_url, handler = fake_server
    client = http_client.BsuHttpClient(cookie_file=tmp_path / "cookies.json", base_url=base_url)
    res = client.post("Teacher/PersonalPlanTable4/0", {})
    assert res["mutating"] is False
    assert res["response"]["Status"] == "OK"
    assert len(handler.log_requests) == 1


def test_mutating_post_with_apply_does_mandatory_readback_and_audit(tmp_path: Path, fake_server, monkeypatch):
    monkeypatch.setenv("BSU_STATE_DIR", str(tmp_path))
    base_url, handler = fake_server
    client = http_client.BsuHttpClient(cookie_file=tmp_path / "cookies.json", base_url=base_url)
    res = client.post("Teacher/PersonalPlanSaveTable", {"Table": 2, "Oper": "add", "Text": "x"}, apply=True)
    assert res["mutating"] is True
    assert res["verify_get"]["status"] == 200
    assert res["verify_get"]["path"] == "/Teacher/PersonalPlan"
    assert [m for m, _, _ in handler.log_requests] == ["POST", "GET"]
    audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(audit) == 1
    assert json.loads(audit[0])["action"] == "Teacher/PersonalPlanSaveTable"
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(tmp_path / "audit.jsonl").st_mode) == 0o600


def test_not_authorize_raises_auth_expired(tmp_path: Path, fake_server):
    base_url, handler = fake_server
    handler.not_authorize = True
    client = http_client.BsuHttpClient(cookie_file=tmp_path / "cookies.json", base_url=base_url)
    with pytest.raises(http_client.AuthExpiredError):
        client.post("Teacher/PersonalPlanTable4/0", {})


def test_redirect_to_login_raises_auth_expired(tmp_path: Path, fake_server):
    base_url, handler = fake_server
    handler.auth_ok = False
    client = http_client.BsuHttpClient(cookie_file=tmp_path / "cookies.json", base_url=base_url)
    with pytest.raises(http_client.AuthExpiredError):
        client.get("/Teacher/PersonalPlan")


def test_rating_default_verify_path_and_error_access_detection():
    assert http_client.default_verify_path("RatingPTS/DataInputSave") == "/RatingPTS/DataInput"
    assert http_client.default_verify_path("RatingPTS/DataInputStatus") == "/RatingPTS/DataInput"
    assert http_client.default_verify_path("Teacher/CardOneSave") == "/Teacher/CardOne"
    assert http_client._is_auth_expired_path("/ErrorAccess") is True
    assert http_client._is_auth_expired_path("/TimeOut/ErrorTimeOut") is True
    assert http_client._is_auth_expired_path("/PersonalCabinet") is False


def test_redirected_utf8_payload(monkeypatch):
    text = '{"план":"тест"}'
    for stream in (io.StringIO(text), io.TextIOWrapper(io.BytesIO(text.encode()), encoding="cp1252")):
        monkeypatch.setattr(sys, "stdin", stream)
        assert http_client._load_payload(None, "-") == {"план": "тест"}


@pytest.mark.parametrize("raw", [b"\xff\xfe", b'{"Text":"\xff"}', b'{"incomplete":'])
def test_invalid_payload_blocks_post(raw, tmp_path, fake_server, monkeypatch, capsys):
    base_url, handler = fake_server
    monkeypatch.setenv("BSU_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BSU_BASE_URL", base_url)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252"))
    assert http_client.main(["post", "RatingPTS/DataInputSave", "--data-file", "-", "--apply"]) == 2
    error = json.loads(capsys.readouterr().err)
    assert error["blocked"] and error["error"]
    assert not handler.log_requests


def test_finish_sms_reads_utf8_pipe(monkeypatch):
    # Unicode whitespace must be stripped after UTF-8 decoding, not as cp1252.
    raw = "\u20034242\n".encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252"))
    codes = []
    monkeypatch.setattr(auth, "finish_sms_http", codes.append)
    assert auth.main(["finish-sms", "--stdin"]) == 0
    assert codes == ["4242"]


def test_cli_blocks_write_with_exit_code_2(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BSU_STATE_DIR", str(tmp_path))
    rc = http_client.main(["post", "RatingPTS/DataInputSave", "--data", '{"Key":"1.1.3"}'])
    assert rc == 2


def test_base_url_helper_resolves_env_dynamically(monkeypatch):
    monkeypatch.delenv("BSU_BASE_URL", raising=False)
    assert hasattr(auth, "DEFAULT_BASE_URL")
    assert hasattr(auth, "base_url")
    assert auth.DEFAULT_BASE_URL == "https://teacher-cabinet.bsu.by"
    assert auth.base_url() == "https://teacher-cabinet.bsu.by"

    monkeypatch.setenv("BSU_BASE_URL", "http://127.0.0.1:8123/")
    assert auth.base_url() == "http://127.0.0.1:8123"

    monkeypatch.setenv("BSU_BASE_URL", "https://mirror.bsu.local:8443///")
    assert auth.base_url() == "https://mirror.bsu.local:8443"


def test_cookie_fallback_domain_derived_from_base_url(tmp_path: Path, monkeypatch):
    cookie_file = tmp_path / "cookies.json"
    monkeypatch.setenv("BSU_BASE_URL", "http://127.0.0.1:8123/")
    auth.save_cookies([{"name": "ASP.NET_SessionId", "value": "tok123"}], cookie_file)
    saved = json.loads(cookie_file.read_text(encoding="utf-8"))
    assert saved["base_url"] == "http://127.0.0.1:8123"

    jar = auth.load_cookie_jar(cookie_file)
    cookies = list(jar)
    assert len(cookies) == 1
    assert cookies[0].domain == "127.0.0.1"
    assert cookies[0].secure is False

    monkeypatch.setenv("BSU_BASE_URL", "https://portal.example.test:8443")
    jar_https = auth.load_cookie_jar(cookie_file)
    cookies_https = list(jar_https)
    assert len(cookies_https) == 1
    assert cookies_https[0].domain == "portal.example.test"
    assert cookies_https[0].secure is True


def test_http_client_uses_dynamic_bsu_base_url_when_none(tmp_path: Path, fake_server, monkeypatch):
    base_url, handler = fake_server
    monkeypatch.setenv("BSU_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BSU_BASE_URL", f"{base_url}/")

    client = http_client.BsuHttpClient(base_url=None)
    assert client.base_url == base_url
    res = client.get("/PersonalCabinet")
    assert res["status"] == 200
    assert handler.log_requests[-1][1] == "/PersonalCabinet"


def test_card_one_pdf_readonly_while_writes_still_blocked(tmp_path: Path, fake_server, monkeypatch):
    base_url, _handler = fake_server
    monkeypatch.setenv("BSU_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("BSU_BASE_URL", base_url)
    client = http_client.BsuHttpClient()

    pdf_res = client.post("Teacher/CardOnePdf", {"Key": "plan-fall-1", "Status": 0})
    assert pdf_res["mutating"] is False
    assert pdf_res["response"]["Status"] == "OK"

    for write_action in (
        "Teacher/CardOneSave",
        "Teacher/CardOneSaveRemark",
        "RatingPTS/DataInputSave",
        "RatingPTS/DataInputStatus",
        "RatingPTS/DataInputSaveRate",
    ):
        with pytest.raises(http_client.WriteBlockedError):
            client.post(write_action, {"Key": "1"})


@pytest.fixture()
def post_cli(fake_server, tmp_path, monkeypatch, capsys):
    """Drive the CLI against scripted before/after pages, recording actual HTTP traffic."""
    base_url, handler = fake_server
    monkeypatch.setenv("BSU_BASE_URL", base_url)
    monkeypatch.setenv("BSU_STATE_DIR", str(tmp_path))

    def post(action, payload, *flags, pages=(), blocked=False, apply=True):
        handler.log_requests.clear()
        handler.pages = list(pages)
        argv = ["post", action, "--data", json.dumps(payload), *flags]
        if apply:
            argv.append("--apply")
        rc = http_client.main(argv)
        out, err = capsys.readouterr()
        calls = [(method, path) for method, path, _ in handler.log_requests]
        assert rc == (2 if blocked else 0), (out, err, calls)
        if blocked:
            assert all(method == "GET" for method, _ in calls)
            assert json.loads(err)["blocked"] is True
        return json.loads(err if blocked else out), calls

    return post


def _staff(staff):
    return f'<select id="IdEmpStaff"><option value="{staff}" selected>staff</option></select>'


def _card_page(staff="9101", rows="", remark="X"):
    table = "" if rows is None else f'<table id="tbl-1" class="table-card"><tbody>{rows}</tbody></table>'
    return (
        _staff(staff) + '<script src="CardOne.js"></script>'
        '<div class="main-tree"><div vl="course">Course</div></div>'
        f'<span id="remark-course">{remark}</span>{table}'
    )


def _plan_page(status=2, staff="9101", value="2"):
    lock = "" if status is None else f"<script>window.StatusPlan = {status};</script>"
    return _staff(staff) + lock + f"""
    <table id="tbl-0"><tbody>
      <tr key="fall"><td class="zone-result">4</td></tr>
      <tr class="res-b"><td class="zone-result" kv="Exam">4</td></tr>
    </tbody></table>
    <table id="tbl-10"><tbody>
      <tr key="spring"><td class="Exam">{value}</td><td class="zone-result">{value}</td></tr>
      <tr class="res-b"><td class="zone-result" kv="Exam">{value}</td></tr>
    </tbody></table>
    <table id="tbl-20"><tr vl="year"><td class="ValueResult">{value}</td></tr></table>
    <table id="tbl-2"><tr key="task"><td>Draft</td><td>01-09-2026</td><td></td></tr></table>
    """


_CARD = {"Key": "course", "Status": "1", "Items": []}
_ADD = {"Table": 2, "Oper": "add", "Text": "New task"}
_RESULT_A = {"Key": "spring", "Semestr": 0, "Result": 4}
_RESULT_B = {"Key": "Exam", "Semestr": "1", "Result": 4}


def test_apply_first_and_normalized_routes(post_cli):
    error, calls = post_cli("Teacher/CardOneSave?x=1", {}, blocked=True, apply=False)
    assert not calls and "--apply" in error["error"]
    for route in (
        "//RatingPTS/DataInputStatus", "///RatingPTS/DataInputStatus/", "RatingPTS/DataInputStatus/",
        "ratingpts/DATAINPUTSTATUS/",
    ):
        error, calls = post_cli(route, {"table": " 3 "}, blocked=True)
        assert not calls and "--allow-head-section" in error["error"]
    _, calls = post_cli("RatingPTS/DataInputStatus", [], "--allow-head-section", blocked=True)
    assert not calls
    _, calls = post_cli("///RatingPTS/DataInputStatus/", {"table": 3}, "--allow-head-section")
    assert calls == [("POST", "/RatingPTS/DataInputStatus/"), ("GET", "/RatingPTS/DataInput")]
    for action in (
        "Teacher/CardOneSave?x=1", "Teacher/PersonalPlanSaveTable/?x=1", "Teacher/CardOneSave#x",
        "Teacher/../Teacher/CardOneSave", r"Teacher\CardOneSave",
    ):
        _, calls = post_cli(action, _CARD, "--allow-cardone-delete", blocked=True)
        assert not calls


def test_unknown_write_still_requires_apply_and_readback(post_cli):
    _, calls = post_cli("Teacher/Unknown", {}, "--no-preflight", blocked=True, apply=False)
    assert not calls
    result, calls = post_cli("Teacher/Unknown", {})
    assert result["readback_diff"] is None
    assert calls == [("POST", "/Teacher/Unknown"), ("GET", "/PersonalCabinet")]


def test_card_schema_always_checked_before_io(post_cli):
    valid = dict.fromkeys(dump.CARD_ONE_FIELDS, "") | {"dl": False, "ready": True, "hours": 2.5, "normTime": 0}
    for field, invalid in (
        ("Key", {"Key": " "}), ("Items", {"Items": {}}), ("Items", {"Items": [None]}),
        ("statusExamB", {"Items": [{k: v for k, v in valid.items() if k != "statusExamB"}]}),
        *(("Status", {"Status": s}) for s in (True, -1, 9, 1.0, "01", "١", "1 ", None)),
        *((k, {"Items": [valid | {k: v}]}) for k, v in (("dl", 0), ("ready", "true"), ("hours", True), ("normTime", "0"))),
    ):
        error, calls = post_cli("//teacher/CardOneSave/", _CARD | invalid, "--allow-cardone-delete", blocked=True)
        assert not calls and field in error["error"]
    _, calls = post_cli("Teacher/CardOneSave", [], blocked=True)
    assert not calls
    result, calls = post_cli("Teacher/CardOneSave", {}, "--no-preflight", pages=[_card_page()])
    assert calls == [("POST", "/Teacher/CardOneSave"), ("GET", "/Teacher/CardOne")]
    assert result["readback_diff"] is None


def test_card_multiset_requires_all_existing_identities(post_cli):
    row = '<tr vl="course"><td>Lab  A</td><td class="a-dt">01-09-2026</td><td class="a-group">2</td></tr>'
    page = _card_page(rows=row * 2)
    items = dump.parse_html(page)["card_one"]["tables"]["1"]["course"]
    for change in ({"title": "Lab A"}, {"dt": ""}, {"group": "1"}):
        payload = _CARD | {"Items": [items[0], items[1] | change]}
        error, calls = post_cli("Teacher/CardOneSave", payload, pages=[page], blocked=True)
        assert calls == [("GET", "/Teacher/CardOne")]
        assert "--allow-cardone-delete" in error["error"]
    result, _ = post_cli("Teacher/CardOneSave", _CARD | {"Items": items}, pages=[page, page])
    assert result["readback_diff"]["delta"] == 0


def test_unavailable_card_state_is_not_a_verified_empty_table(post_cli):
    action = "Teacher/CardOneSave"
    empty = _card_page()
    for rows in (None, "<tr><td>Unidentified lesson</td></tr>", '<tr vl=" "><td><input type="checkbox"></td></tr>'):
        unknown = _card_page(rows=rows)
        _, calls = post_cli(action, _CARD, pages=[unknown], blocked=True)
        assert calls == [("GET", "/Teacher/CardOne")]
        result, _ = post_cli(action, _CARD, "--allow-cardone-delete", pages=[unknown, empty])
        assert result["readback_diff"] == {
            "module": "card_one", "key": "course", "status": 1, "rows_after": 0, "baseline_available": False,
        }
        result, _ = post_cli(action, _CARD, pages=[empty, unknown])
        assert result["readback_diff"] is None
    result, _ = post_cli(action, _CARD, pages=[empty, empty])
    diff = result["readback_diff"]
    assert diff["baseline_available"] and diff["rows_before"] == diff["rows_after"] == diff["delta"] == 0


@pytest.mark.parametrize("action,payload,override,path,page", [
    ("CardOneSave", _CARD, "--allow-cardone-delete", "CardOne", _card_page()),
    ("CardOneSaveRemark", {"Key": "course"}, "--allow-cardone-delete", "CardOne", _card_page()),
    ("PersonalPlanMainSave", {"Key": "spring", "Exam": 4}, "--allow-locked-plan", "PersonalPlan", _plan_page(0)),
])
def test_overrides_cannot_skip_module_staff_or_key_binding(post_cli, action, payload, override, path, page):
    route = f"Teacher/{action}"
    target = f"/Teacher/{path}"
    for bad_path in ("/PersonalCabinet", target + "/9102/other", target + "?x=1", target + "#key", target + "/.."):
        _, calls = post_cli(route, payload, override, "--verify-get", bad_path, pages=[page], blocked=True)
        assert not calls
    for html in ("<html>generic</html>", page, page.replace(" selected", "")):
        _, calls = post_cli(route, payload, override, "--verify-get", target + "/9102", pages=[html], blocked=True)
        assert calls == [("GET", target + "/9102")]
    _, calls = post_cli(route, payload, override, blocked=True)  # generic 200, no explicit staff
    assert calls == [("GET", target)]
    _, calls = post_cli(route, payload | {"Key": "foreign"}, override, pages=[page], blocked=True)
    assert calls == [("GET", target)]
    for flags in ((), ("--verify-get", target + "/9101")):
        result, _ = post_cli(route, payload, *flags, pages=[page, page.replace("9101", "9102")])
        assert result["readback_diff"] is None and result["readback_staff_mismatch"] is True


def test_both_get_requests_use_chosen_context(post_cli):
    second_card = _card_page("9102", '<tr vl="course"><td>Lab</td></tr>')
    second_plan = _plan_page(1, "9102")
    for action, payload, target, override, default, selected in (
        ("CardOneSave", _CARD, "CardOne", "--allow-cardone-delete", _card_page(), second_card),
        ("PersonalPlanSaveTable", _ADD, "PersonalPlan", "--allow-locked-plan", _plan_page(0), second_plan),
    ):
        route = f"Teacher/{action}"
        path = f"/Teacher/{target}/9102"
        post_cli(route, payload, pages=[default, default])
        _, calls = post_cli(route, payload, "--verify-get", path, pages=[selected], blocked=True)
        assert calls == [("GET", path)]
        result, calls = post_cli(route, payload, "--verify-get", path, override, pages=[selected, selected])
        assert calls == [("GET", path), ("POST", f"/{route}"), ("GET", path)]
        assert result["readback_diff"]["baseline_available"] is True


def test_legacy_custom_verify_get_and_cli_opt_out(post_cli, fake_server):
    _, handler = fake_server
    path = "/PersonalCabinet"
    action = "Teacher/PersonalPlanSaveTable"
    result = http_client.BsuHttpClient().post(action, _ADD, apply=True, verify_get=path)
    expected = [("POST", "/" + action), ("GET", path)]
    assert [(m, p) for m, p, _ in handler.log_requests] == expected
    assert result["readback_diff"] is None
    result, calls = post_cli(action, _ADD, "--verify-get", path, "--no-preflight")
    assert calls == expected and result["readback_diff"] is None
    _, calls = post_cli(action, _ADD, "--verify-get", path, blocked=True)
    assert not calls


def test_remark_readback_never_invents_a_baseline(post_cli, tmp_path):
    route = "Teacher/CardOneSaveRemark"
    for text in ("X", "Y"):
        payload = {"Key": "course", "Remark": text}
        after = _card_page(remark=text)
        expected = {"module": "card_one_remark", "key": "course", "remark_after": text, "baseline_available": False}
        result, calls = post_cli(route, payload, "--no-preflight", pages=[after])
        assert result["readback_diff"] == expected
        assert calls == [("POST", "/" + route), ("GET", "/Teacher/CardOne")]
        result, calls = post_cli(route, payload, pages=[_card_page(), after])
        assert result["readback_diff"] == expected | {
            "baseline_available": True, "remark_before": "X", "changed": text != "X",
        }
        assert result["response"]["Status"] == "OK" and result["verify_get"]["status"] == 200
        assert [method for method, _ in calls] == ["GET", "POST", "GET"]
    audit = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert len(audit) == 4
    assert all(set(entry) == {"ts", "action", "payload", "response_status", "verify_get"} for entry in audit)


def test_plan_dates_lock_and_missing_status(post_cli):
    action = "Teacher/PersonalPlanSaveTable"
    for field in ("DtStart", "DtEnd"):
        for date in ("2026-09-01", "1-09-2026", "29-02-2025", "31-04-2026", "01-09-2026 "):
            error, calls = post_cli(action, _ADD | {field: date}, "--allow-locked-plan", blocked=True)
            assert not calls and field in error["error"]
    for status in (None, 1, 2, 6):
        before = _plan_page(status)
        error, calls = post_cli(action, _ADD, pages=[before], blocked=True)
        assert calls == [("GET", "/Teacher/PersonalPlan")] and "StatusPlan" in error["error"]
        result, _ = post_cli(action, _ADD, "--allow-locked-plan", pages=[before, _plan_page(3)])
        diff = result["readback_diff"]
        assert diff["baseline_available"] is (status is not None)
        assert ("status_plan_before" in diff) is ("row_deltas" in diff) is (status is not None)
    result, _ = post_cli(action, _ADD | {"DtStart": "29-02-2028", "DtEnd": None}, pages=[_plan_page(3)] * 2)
    assert result["readback_diff"]["status_plan_before"] == 3


@pytest.mark.parametrize("action,payload", [
    ("MainSave", {"Key": "year"}), ("MainSaveAll", {"Key": "fall"}), ("MainSaveAll_Plan", {}),
    ("MainSaveAllResult", {"Key": "fall"}), ("MainSaveResult_A", {"Key": "missing"}),
    ("MainSaveResult_B", {"Key": "Exam"}), ("MainSaveResult_B", _RESULT_B | {"Semestr": 2}),
    ("MainSaveResult_B", _RESULT_B | {"Key": "spring"}),
    ("SaveTable", {"Table": 3, "Key": "task", "Oper": "edit"}),
    ("SaveTable", {"Table": 2, "Oper": "edit"}), ("SaveTable", {"Table": 2, "Key": "other", "Oper": "del"}),
])
def test_plan_key_bound_to_specific_selector_even_with_override(post_cli, action, payload):
    post_cli("Teacher/PersonalPlan" + action, payload, "--allow-locked-plan", pages=[_plan_page()], blocked=True)


@pytest.mark.parametrize("action,payload,field,old,new", [
    ("MainSaveResult_A", _RESULT_A, "Result", "2", "4"),
    ("MainSaveResult_B", _RESULT_B, "value", "2", "4"),
    ("MainSaveAllResult", {"Key": "year", "ValueResult": 4}, "ValueResult", 2, 4),
    ("MainSave", {"Key": "spring", "Exam": "4,0"}, "Exam", 2, 4),
])
def test_plan_edits_observe_the_actual_target(post_cli, action, payload, field, old, new):
    route = "Teacher/PersonalPlan" + action
    reporting = action != "MainSave"
    post_cli(route, payload, pages=[_plan_page(0 if reporting else 2)], blocked=True)
    for status in ((2, 6) if reporting else (0, 3)):
        before = _plan_page(status)
        for applied in (False, True):
            # Only the requested cell changes; all nearby report fields stay at 2.
            selector = {"Result": 'class="zone-result"', "value": 'kv="Exam"'}.get(field, f'class="{field}"')
            after = before.replace(selector + ">2<", selector + ">4<") if applied else before
            result, _ = post_cli(route, payload, pages=[before, after])
            diff = result["readback_diff"]
            assert diff["target_key"] == payload["Key"]
            assert diff["matched"] is applied and diff["baseline_available"] is True
            assert diff["changed_fields"] == ({field: {"before": old, "after": new}} if applied else {})
            if action in ("MainSaveResult_A", "MainSaveResult_B"):
                assert diff["semestr"] == 1
            assert diff["row_counts"] == {
                "tbl_0": 1, "tbl_10": 1, "tbl_20": 1, "tbl_2": 1, "tbl_3": 0, "tbl_4": 0, "tbl_5": 0,
            }
            assert diff["row_deltas"] == dict.fromkeys(diff["row_counts"], 0)


def test_partial_plan_edit_and_exact_text_comparison(post_cli):
    before = _plan_page(0)
    after = before.replace(">Draft<", ">Edited<")
    payload = {"Table": 2, "Oper": "edit", "Key": "task", "Text": "Edited", "DtStart": "02-09-2026"}
    result, _ = post_cli("Teacher/PersonalPlanSaveTable", payload, pages=[before, after])
    diff = result["readback_diff"]
    assert diff["matched"] is False  # The date edit was silently ignored.
    assert diff["changed_fields"] == {"Text": {"before": "Draft", "after": "Edited"}}
    result, _ = post_cli("Teacher/PersonalPlanSaveTable", payload | {"Text": "edited", "DtStart": "01-09-2026"},
                         pages=[before, after])
    assert result["readback_diff"]["matched"] is False


def test_ambiguous_or_unobserved_report_is_not_verified(post_cli):
    page = _plan_page()
    duplicate = page.replace('key="fall"', 'key="spring"')
    route = "Teacher/PersonalPlanMainSaveResult_A"
    post_cli(route, _RESULT_A, "--allow-locked-plan", pages=[duplicate], blocked=True)
    result, _ = post_cli(route, _RESULT_A, pages=[page, duplicate])
    assert result["readback_diff"]["matched"] is None
    for op, payload, missing in (
        ("MainSaveResult_A", _RESULT_A, duplicate),
        ("MainSaveResult_A", _RESULT_A, page.replace('class="zone-result"', 'class="other"')),
        ("MainSaveResult_B", _RESULT_B, page.replace('kv="Exam">2', 'kv="Other">2')),
        ("MainSaveResult_B", {"Key": "Exam", "Result": 4}, page),
        ("MainSaveAllResult", {"Key": "year", "ValueResult": 0}, page.replace('class="ValueResult"', 'class="other"')),
        ("MainSave", {"Key": "spring", "Exam": 0}, page.replace('class="Exam">2', 'class="Exam">')),
        ("MainSaveResult_B", _RESULT_B, page.replace('kv="Exam">2', 'kv="Exam">unknown')),
        ("MainSave", {"Key": "spring", "Unknown": "X"}, page),
    ):
        result, _ = post_cli("Teacher/PersonalPlan" + op, payload, "--no-preflight", pages=[missing])
        diff = result["readback_diff"]
        assert diff["matched"] is None and not diff["baseline_available"]
        assert "changed_fields" not in diff and "row_deltas" not in diff
    result, _ = post_cli(route, _RESULT_A, "--no-preflight", pages=[_plan_page(value="4.00")])
    assert result["readback_diff"]["matched"] is True
    assert "changed_fields" not in result["readback_diff"]
