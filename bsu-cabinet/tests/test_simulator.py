"""Contract tests driving real bsu-auth, bsu-http, and bsu-dump against BsuSimulatorServer."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import re
import socket
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from bsu_cabinet import auth, dump, http_client


def _simulator_class():
    spec = importlib.util.find_spec("bsu_cabinet.simulator")
    assert spec is not None, "bsu_cabinet.simulator module is not implemented"
    mod = importlib.import_module("bsu_cabinet.simulator")
    assert hasattr(mod, "BsuSimulatorServer"), "BsuSimulatorServer must be exported by bsu_cabinet.simulator"
    return mod.BsuSimulatorServer


def _authenticate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    base_url: str,
    *,
    user: str = "demo_teacher",
    password: str = "demo_pass",
    otp_code: str = "4242",
) -> dict[str, Any]:
    monkeypatch.setenv("BSU_BASE_URL", base_url)
    monkeypatch.setenv("BSU_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(auth, "stored_login", lambda: user)
    monkeypatch.setattr(auth, "get_password", lambda _u: password)
    step = auth.start_sms_http()
    assert step["status"] == "SMS"
    assert step["phone_hint"] == "***-**-00"
    verified = auth.finish_sms_http(otp_code)
    assert verified["authenticated"] is True
    return verified


def test_simulator_zero_pii_snapshot_and_immutable_request_log():
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer() as srv:
        assert srv.url.startswith("http://127.0.0.1:")
        snap1 = srv.snapshot()
        assert snap1["id_emp"] == "9001"
        assert snap1["id_emp_staff"] == "9101"

        # Mutating returned snapshot must not affect server state.
        snap1["id_emp"] = "MUTATED"
        snap1["plan"]["status_plan"] = 99
        snap2 = srv.snapshot()
        assert snap2["id_emp"] == "9001"
        assert snap2["plan"]["status_plan"] == 0

        # Hit /Login and verify request_log returns an immutable copy.
        with urllib.request.urlopen(f"{srv.url}/Login", timeout=5) as resp:
            assert resp.status == 200
        log1 = srv.request_log()
        assert isinstance(log1, list)
        assert len(log1) == 1
        assert log1[0]["method"] == "GET"
        assert log1[0]["path"] == "/Login"
        log1.append({"method": "FAKE"})
        log1[0]["path"] = "/MUTATED"
        log2 = srv.request_log()
        assert len(log2) == 1
        assert log2[0]["path"] == "/Login"


def test_auth_sms_flow_and_session_expiry_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer() as srv:
        monkeypatch.setenv("BSU_BASE_URL", srv.url)
        monkeypatch.setenv("BSU_STATE_DIR", str(tmp_path))

        # Before auth: CLI check fails, GET redirects to /Login, POST returns NotAuthorize.
        assert auth.main(["check"]) == 1
        unauth_client = http_client.BsuHttpClient()
        with pytest.raises(http_client.AuthExpiredError):
            unauth_client.get("/PersonalCabinet")
        with pytest.raises(http_client.AuthExpiredError):
            unauth_client.post("SessionReLoad", {})

        # Wrong credentials fail cleanly.
        monkeypatch.setattr(auth, "stored_login", lambda: "wrong_user")
        monkeypatch.setattr(auth, "get_password", lambda _u: "wrong_pass")
        with pytest.raises(RuntimeError):
            auth.start_sms_http()

        # Valid login + wrong SMS fails; valid SMS succeeds.
        monkeypatch.setattr(auth, "stored_login", lambda: "demo_teacher")
        monkeypatch.setattr(auth, "get_password", lambda _u: "demo_pass")
        step = auth.start_sms_http()
        assert step == {"status": "SMS", "phone_hint": "***-**-00"}
        with pytest.raises(RuntimeError):
            auth.finish_sms_http("0000")
        verified = auth.finish_sms_http("4242")
        assert verified["authenticated"] is True
        assert verified["path"] == "/PersonalCabinet"
        assert auth.main(["check"]) == 0

        # Authenticated client works for GET and SessionReLoad.
        client = http_client.BsuHttpClient()
        assert client.get("/PersonalCabinet")["status"] == 200
        reload_res = client.post("SessionReLoad", {})
        assert reload_res["response"]["Status"] == "OK"

        # Expire sessions: both GET (302 /Login) and POST (NotAuthorize) fail with AuthExpiredError / exit 3.
        srv.expire_sessions()
        assert auth.main(["check"]) == 1
        with pytest.raises(http_client.AuthExpiredError):
            client.get("/Teacher/PersonalPlan")
        with pytest.raises(http_client.AuthExpiredError):
            client.post("SessionReLoad", {})
        assert http_client.main(["get", "/Teacher/PersonalPlan"]) == 3

        # Re-authenticate and confirm full recovery.
        _authenticate(monkeypatch, tmp_path, srv.url)
        recovered = http_client.BsuHttpClient()
        assert recovered.get("/Teacher/PersonalPlan")["status"] == 200


def test_fail_closed_write_blocking_and_mandatory_readback_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer() as srv:
        _authenticate(monkeypatch, tmp_path, srv.url)
        before_count = len(srv.request_log())

        # Without --apply: CLI exits 2 and sends zero requests to simulator.
        payload = json.dumps({"Table": 2, "Key": "", "Text": "Draft item", "Oper": "add", "DtStart": "", "DtEnd": ""})
        rc_blocked = http_client.main(["post", "Teacher/PersonalPlanSaveTable", "--data", payload])
        assert rc_blocked == 2
        assert len(srv.request_log()) == before_count

        # With --apply: snapshot the plan, write, then read back and audit the change.
        capsys.readouterr()
        rc_ok = http_client.main(["post", "Teacher/PersonalPlanSaveTable", "--data", payload, "--apply"])
        assert rc_ok == 0
        diff = json.loads(capsys.readouterr().out)["readback_diff"]
        assert diff["module"] == "personal_plan" and diff["baseline_available"] is True
        assert diff["row_counts"]["tbl_2"] == 2 and diff["row_deltas"]["tbl_2"] == 1
        tail = srv.request_log()[before_count:]
        assert [(r["method"], r["path"]) for r in tail] == [
            ("GET", "/Teacher/PersonalPlan"),
            ("POST", "/Teacher/PersonalPlanSaveTable"),
            ("GET", "/Teacher/PersonalPlan"),
        ]
        audit_path = tmp_path / "audit.jsonl"
        assert audit_path.exists()
        if os.name == "posix":
            assert stat.S_IMODE(os.stat(audit_path).st_mode) == 0o600
        entries = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
        assert len(entries) == 1
        assert entries[0]["action"] == "Teacher/PersonalPlanSaveTable"
        assert entries[0]["response_status"] == "OK"
        assert entries[0]["verify_get"]["path"] == "/Teacher/PersonalPlan"


def test_personal_plan_crud_totals_and_bsu_dump_html(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer() as srv:
        _authenticate(monkeypatch, tmp_path, srv.url)
        client = http_client.BsuHttpClient()

        # Verify end-to-end CLI pipeline: bsu-http get --out -> bsu-dump html.
        html_out = tmp_path / "plan.html"
        assert http_client.main(["get", "/Teacher/PersonalPlan/9101", "--out", str(html_out)]) == 0
        capsys.readouterr()
        assert dump.main(["html", str(html_out)]) == 0
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["status_plan"] == 0
        assert any(opt["value"] == "9101" for opt in parsed["selects"]["IdEmpStaff"])
        table_ids = {t["id"] for t in parsed["tables"]}
        assert {"tbl-0", "tbl-10", "tbl-20", "tbl-30", "tbl-2", "tbl-3", "tbl-4", "tbl-5"} <= table_ids

        # Read-only POSTs work without --apply.
        t4 = client.post("Teacher/PersonalPlanTable4/0", {})
        assert t4["mutating"] is False
        assert t4["response"]["Status"] == "OK"
        assert "tbl-30" in t4["response"]["Title"]

        fac = client.post("Teacher/PersonalPlanSelectFaculty", {"Faculty": "101"})
        assert fac["mutating"] is False
        assert "<option" in fac["response"]["Title"]
        assert "<option" in fac["response"]["obj"]

        # Add a semester row and save independent CountLine / CountGroups / CountGroupsSub.
        add_res = client.post(
            "Teacher/PersonalPlanMainAdd",
            {
                "Faculty": "101",
                "Disp": "303",
                "Spec": "201",
                "Semestr": 0,
                "FacultyText": "Факультет прикладной математики (демо)",
                "DispText": "Базы данных (демо)",
                "SpecText": "Прикладная информатика (демо)",
            },
            apply=True,
        )
        new_key = add_res["response"]["obj"]["Key"]
        assert new_key

        save_res = client.post(
            "Teacher/PersonalPlanMainSave",
            {
                "Key": new_key,
                "Curs": 2,
                "FormEducation": 0,
                "CountLine": 1,
                "CountGroups": 0,
                "CountGroupsSub": 3,
                "CountStudent_lecture": 40,
                "CountStudent_practical": 0,
                "CountStudent_laboratory": 40,
                "CountStudentAlien": 2,
                "Clock_lecture_a": 20,
                "Clock_lecture_b": 0,
                "Clock_practical_a": 0,
                "Clock_practical_b": 0,
                "Clock_laboratory_a": 30,
                "Clock_laboratory_b": 0,
                "Clock_ucr_a": 0,
                "Clock_ucr_b": 0,
                "Collocvium": 0,
                "Help_now": 2,
                "Help_personal": 0,
                "Help_group": 0,
                "Check_control": 0,
                "Exam": 8,
                "Credit": 0,
                "Description": "Independent subgroup counters",
            },
            apply=True,
        )
        assert save_res["response"]["Status"] == "OK"
        assert save_res["readback_diff"]["matched"] is True
        assert save_res["readback_diff"]["baseline_available"] is False
        assert "changed_fields" not in save_res["readback_diff"]
        snap = srv.snapshot()
        saved_row = next(r for r in snap["plan"]["tbl_0"] if r["Key"] == new_key)
        assert (saved_row["CountLine"], saved_row["CountGroups"], saved_row["CountGroupsSub"]) == (1, 0, 3)

        # Save all-year hours via PersonalPlanMainSaveAll_Plan and full edit via PersonalPlanMainSaveAll.
        res_all_plan = client.post(
            "Teacher/PersonalPlanMainSaveAll_Plan",
            {"Key": "r=proisvodstvo", "Value": 18.5},
            apply=True,
        )
        assert res_all_plan["response"]["Status"] == "OK"
        assert res_all_plan["readback_diff"]["matched"] is True
        res_all_full = client.post(
            "Teacher/PersonalPlanMainSaveAll",
            {
                "Key": "gek",
                "Faculty": "101",
                "FacultyText": "Факультет прикладной математики (демо)",
                "FormEducation": 0,
                "Spec": "201",
                "SpecText": "Прикладная информатика (демо)",
                "Curs": 4,
                "CountLine": 1,
                "CountGroups": 0,
                "CountGroupsSub": 2,
                "CountStudent": 15,
                "CountStudentAlien": 0,
                "Value": 14,
                "ValueResult": 0,
                "Description": "ГЭК",
            },
            apply=True,
        )
        assert res_all_full["response"]["Status"] == "OK"
        assert res_all_full["readback_diff"]["matched"] is True

        # Verify tbl-2, tbl-3, tbl-4, tbl-5 CRUD + dd-mm-yyyy date validation (for add, edit, and del).
        bad_date = client.post(
            "Teacher/PersonalPlanSaveTable",
            {"Table": 3, "Key": "", "Text": "Bad date NIR", "Oper": "add", "DtStart": "2026-09-01", "DtEnd": ""},
            apply=True,
        )
        assert bad_date["response"]["Status"] == "ERR"

        snap_before_bad_del = srv.snapshot()
        bad_del_start = client.post(
            "Teacher/PersonalPlanSaveTable",
            {"Table": 3, "Key": "n-1", "Text": "", "Oper": "del", "DtStart": "2026-09-01", "DtEnd": ""},
            apply=True,
        )
        assert bad_del_start["response"]["Status"] == "ERR"
        assert srv.snapshot()["plan"]["tbl_3"] == snap_before_bad_del["plan"]["tbl_3"]

        bad_del_end = client.post(
            "Teacher/PersonalPlanSaveTable",
            {"Table": 3, "Key": "n-1", "Text": "", "Oper": "del", "DtStart": "", "DtEnd": "2027/06/30"},
            apply=True,
        )
        assert bad_del_end["response"]["Status"] == "ERR"
        assert srv.snapshot()["plan"]["tbl_3"] == snap_before_bad_del["plan"]["tbl_3"]

        for tbl_num in (2, 3, 4, 5):
            dt_start = "01-10-2026" if tbl_num in (2, 3) else ""
            dt_end = "15-12-2026" if tbl_num in (2, 3) else ""
            added = client.post(
                "Teacher/PersonalPlanSaveTable",
                {"Table": tbl_num, "Key": "", "Text": f"Item T{tbl_num}", "Oper": "add", "DtStart": dt_start, "DtEnd": dt_end},
                apply=True,
            )
            assert added["response"]["Status"] == "OK"
            row_key = added["response"]["obj"]["Key"]

            edited = client.post(
                "Teacher/PersonalPlanSaveTable",
                {"Table": tbl_num, "Key": row_key, "Text": f"Edited T{tbl_num}", "Oper": "edit", "DtStart": dt_start, "DtEnd": dt_end},
                apply=True,
            )
            assert edited["response"]["Status"] == "OK"
            assert edited["readback_diff"]["matched"] is True

            deleted = client.post(
                "Teacher/PersonalPlanSaveTable",
                {"Table": tbl_num, "Key": row_key, "Text": "", "Oper": "del", "DtStart": "", "DtEnd": ""},
                apply=True,
            )
            assert deleted["response"]["Status"] == "OK"

        # Re-read HTML via bsu-dump and check new semester row & all-year values are visible.
        updated_parsed = dump.parse_html(client.get("/Teacher/PersonalPlan")["body"])
        tbl0 = next(t for t in updated_parsed["tables"] if t["id"] == "tbl-0")
        assert any(r["key"] == new_key for r in tbl0["rows"])
        tbl20 = next(t for t in updated_parsed["tables"] if t["id"] == "tbl-20")
        proisv_row = next(r for r in tbl20["rows"] if r["vl"] == "r=proisvodstvo")
        assert any("18.5" in c["text"] for c in proisv_row["cells"])


def test_personal_plan_status_1_locks_all_plan_mutations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer() as srv:
        _authenticate(monkeypatch, tmp_path, srv.url)
        client = http_client.BsuHttpClient()

        chg = client.post("Teacher/PersonalPlanChangeStatus/1", {}, apply=True)
        assert chg["response"]["Status"] == "OK"

        parsed = dump.parse_html(client.get("/Teacher/PersonalPlan")["body"])
        assert parsed["status_plan"] == 1
        snap_locked = srv.snapshot()

        locked_calls = [
            ("Teacher/PersonalPlanMainAdd", {"Faculty": "101", "Disp": "301", "Spec": "201", "Semestr": 0, "FacultyText": "F", "DispText": "D", "SpecText": "S"}),
            ("Teacher/PersonalPlanMainSave", {"Key": "plan-fall-1", "Clock_lecture_a": 99}),
            ("Teacher/PersonalPlanMainSaveAll_Plan", {"Key": "r-kursov", "Value": 50}),
            ("Teacher/PersonalPlanMainSaveAll", {"Key": "gek", "Value": 50}),
            ("Teacher/PersonalPlanSaveTable", {"Table": 3, "Key": "", "Text": "Blocked NIR", "Oper": "add", "DtStart": "", "DtEnd": ""}),
            ("Teacher/PersonalPlanChangeStatus/0", {}),
        ]
        for action, payload in locked_calls:
            res = client.post(action, payload, apply=True)
            assert res["response"] == {"Status": "ERR", "Title": "Plan locked"}, f"Expected lock on {action}"

        assert srv.snapshot() == snap_locked


@pytest.mark.parametrize("locked_status", [1, 2, 4, 5, 6])
def test_personal_plan_locked_for_all_statuses_outside_0_and_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked_status: int
):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer(initial_state={"plan": {"status_plan": locked_status}}) as srv:
        _authenticate(monkeypatch, tmp_path, srv.url)
        client = http_client.BsuHttpClient()
        snap_before = srv.snapshot()

        for target in (0, 1, 3, 4):
            res = client.post(f"Teacher/PersonalPlanChangeStatus/{target}", {}, apply=True)
            assert res["response"] == {"Status": "ERR", "Title": "Plan locked"}

        save_res = client.post(
            "Teacher/PersonalPlanSaveTable",
            {"Table": 3, "Key": "n-1", "Text": "", "Oper": "del", "DtStart": "", "DtEnd": ""},
            apply=True,
        )
        assert save_res["response"] == {"Status": "ERR", "Title": "Plan locked"}
        assert srv.snapshot() == snap_before
        assert srv.snapshot()["plan"]["status_plan"] == locked_status


def test_personal_plan_status_3_remains_editable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer(initial_state={"plan": {"status_plan": 3}}) as srv:
        _authenticate(monkeypatch, tmp_path, srv.url)
        client = http_client.BsuHttpClient()

        res = client.post("Teacher/PersonalPlanChangeStatus/1", {}, apply=True)
        assert res["response"] == {"Status": "OK", "StatusPlan": 1}
        assert srv.snapshot()["plan"]["status_plan"] == 1


def test_rating_pts_points_rate_independent_section_locks_and_b3_tracking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer() as srv:
        _authenticate(monkeypatch, tmp_path, srv.url)
        client = http_client.BsuHttpClient()

        html = client.get("/RatingPTS/DataInput")["body"]
        assert 'id="RateUchYear" status="0"' in html
        assert 'a="9001"' in html
        for sec in ("0", "1", "2", "4", "3"):
            assert f'b="{sec}"' in html
            assert f'class="pts-event" b="{sec}"' in html
        for key in ("1.1.3", "1.4.3", "4.15.1"):
            assert re.search(rf'<td[^>]*class="[^"]*\bpp-edit\b[^"]*"[^>]*key="{re.escape(key)}"', html)

        parsed = dump.parse_html(html)
        assert len(parsed["tables"]) >= 5

        # Save 1.1.3 (rate-adjusted: initial RateUchYear=0.50, price=1 -> 40 * 1 * 0.50 = 20).
        r1 = client.post(
            "RatingPTS/DataInputSave",
            {"IdEmp": "9001", "Value": "40", "Key": "1.1.3", "Anno": "Лаб. занятия (демо)"},
            apply=True,
        )
        assert r1["response"]["Status"] == "OK"
        assert r1["readback_diff"] == {
            "module": "rating", "grand_total": "38", "rate_uch_year": "0.50",
            "section_totals": {"0": "20", "1": "15", "2": "3", "4": "0", "3": "0"},
            "locked_sections": [], "key": "1.1.3", "value_after": "40", "anno_after": "Лаб. занятия (демо)",
        }
        obj1 = r1["response"]["obj"]
        assert obj1["table"] == 0
        assert float(obj1["itogo"]) == pytest.approx(20.0)

        # Save 1.4.3 (price=20, not rate-adjusted: 2 * 20 = 40) and 4.15.1 (price=5: 3 * 5 = 15).
        r2 = client.post(
            "RatingPTS/DataInputSave",
            {"IdEmp": "9001", "Value": "2", "Key": "1.4.3", "Anno": "https://elib.bsu.by/handle/demo/2002"},
            apply=True,
        )
        assert r2["response"]["Status"] == "OK"
        assert float(r2["response"]["obj"]["itogo"]) == pytest.approx(40.0)
        assert float(r2["response"]["obj"]["table_value"]) == pytest.approx(60.0)

        r3 = client.post(
            "RatingPTS/DataInputSave",
            {"IdEmp": "9001", "Value": "3", "Key": "4.15.1", "Anno": "ЦТ/ЦЭ (демо)"},
            apply=True,
        )
        assert r3["response"]["Status"] == "OK"
        assert r3["response"]["obj"]["table"] == 4
        assert float(r3["response"]["obj"]["itogo"]) == pytest.approx(15.0)

        # Change RateUchYear to 1.00 -> 1.1.3 points double from 20 to 40, section 0 total becomes 80.
        rate_res = client.post("RatingPTS/DataInputSaveRate", {"Key": "1.00"}, apply=True)
        assert rate_res["response"]["Status"] == "OK"
        assert float(rate_res["response"]["obj"]["table_value"]) == pytest.approx(80.0)

        # Lock section 0 ONLY.
        lock0 = client.post(
            "RatingPTS/DataInputStatus",
            {"table": "0", "status": "1", "user": "teacher", "remark": ""},
            apply=True,
        )
        assert lock0["response"]["Status"] == "OK"
        assert lock0["readback_diff"]["locked_sections"] == ["0"]

        # Section 0 is now pp-no-edit and rejects writes + rate changes; section 4 stays editable!
        html_after_lock0 = client.get("/RatingPTS/DataInput")["body"]
        assert re.search(r'<td[^>]*class="[^"]*\bpp-no-edit\b[^"]*"[^>]*key="1\.1\.3"', html_after_lock0)
        assert re.search(r'<td[^>]*class="[^"]*\bpp-edit\b[^"]*"[^>]*key="4\.15\.1"', html_after_lock0)
        assert 'id="RateUchYear" status="1"' in html_after_lock0

        blocked_sec0 = client.post(
            "RatingPTS/DataInputSave",
            {"IdEmp": "9001", "Value": "99", "Key": "1.1.3", "Anno": "should fail"},
            apply=True,
        )
        assert blocked_sec0["response"]["Status"] == "ERR"

        blocked_rate = client.post("RatingPTS/DataInputSaveRate", {"Key": "0.25"}, apply=True)
        assert blocked_rate["response"]["Status"] == "ERR"

        still_ok_sec4 = client.post(
            "RatingPTS/DataInputSave",
            {"IdEmp": "9001", "Value": "4", "Key": "4.15.1", "Anno": "still open"},
            apply=True,
        )
        assert still_ok_sec4["response"]["Status"] == "OK"
        assert float(still_ok_sec4["response"]["obj"]["itogo"]) == pytest.approx(20.0)

        # Any attempt on section b=3 is recorded in snapshot state.
        client.post(
            "RatingPTS/DataInputStatus",
            {"table": "3", "status": "1", "user": "teacher", "remark": "probe"},
            apply=True,
        )
        b3_attempts = srv.snapshot()["rating"]["b3_status_attempts"]
        assert len(b3_attempts) == 1
        assert b3_attempts[0]["table"] == "3"


def test_card_one_full_table_overwrite_remarks_and_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer() as srv:
        _authenticate(monkeypatch, tmp_path, srv.url)
        client = http_client.BsuHttpClient()

        card_html = client.get("/Teacher/CardOne/9101")["body"]
        parsed = dump.parse_html(card_html)
        tree_keys = [item["vl"] for item in parsed["tree"]]
        assert "plan-fall-1" in tree_keys
        assert "plan-spring-1" in tree_keys
        assert "ALLYEAR" in tree_keys
        assert [opt["value"] for opt in parsed["selects"]["l_status"]] == [str(i) for i in range(9)]
        table_ids = {t["id"] for t in parsed["tables"]}
        assert {f"tbl-{i}" for i in range(9)} <= table_ids

        # Confirm checkboxes parse cleanly in bsu-dump html.
        tbl0 = next(t for t in parsed["tables"] if t["id"] == "tbl-0")
        fall_rows_before = [r for r in tbl0["rows"] if r["vl"] == "plan-fall-1"]
        spring_rows_before = [r for r in tbl0["rows"] if r["vl"] == "plan-spring-1"]
        assert len(fall_rows_before) >= 2
        assert len(spring_rows_before) >= 1
        assert any(c["checked"] is True for r in fall_rows_before for c in r["cells"])
        assert any(c["checked"] is False for r in fall_rows_before for c in r["cells"])

        tbl1_before = next(t for t in parsed["tables"] if t["id"] == "tbl-1")
        fall_lab_before = [r for r in tbl1_before["rows"] if r["vl"] == "plan-fall-1"]
        assert len(fall_lab_before) >= 1

        # CardOneSave replaces ALL rows for (plan-fall-1, Status=0), removing omitted rows
        # while leaving (plan-spring-1, Status=0) and (plan-fall-1, Status=1) untouched.
        save_res = client.post(
            "Teacher/CardOneSave",
            {
                "Key": "plan-fall-1",
                "Status": 0,
                "Items": [
                    {
                        "title": "Only Remaining Lecture",
                        "group": "",
                        "groupCount": "",
                        "dt": "15-09-2026",
                        "time": "08:15-09:40",
                        "hours": 2,
                        "ready": True,
                        "dl": False,
                        "statusHelp": "",
                        "statusCheck": "",
                        "check": "",
                        "statusExamA": "",
                        "statusExamB": "",
                        "student": "",
                        "normTime": 0,
                        "note": "overwrite test",
                    }
                ],
            },
            apply=True,
        )
        assert save_res["response"]["Status"] == "OK"

        parsed_after = dump.parse_html(client.get("/Teacher/CardOne")["body"])
        tbl0_after = next(t for t in parsed_after["tables"] if t["id"] == "tbl-0")
        fall_rows_after = [r for r in tbl0_after["rows"] if r["vl"] == "plan-fall-1"]
        spring_rows_after = [r for r in tbl0_after["rows"] if r["vl"] == "plan-spring-1"]
        assert len(fall_rows_after) == 1
        assert fall_rows_after[0]["cells"][0]["text"] == "Only Remaining Lecture"
        assert len(spring_rows_after) == len(spring_rows_before)

        tbl1_after = next(t for t in parsed_after["tables"] if t["id"] == "tbl-1")
        assert len([r for r in tbl1_after["rows"] if r["vl"] == "plan-fall-1"]) == len(fall_lab_before)

        # Remark save + read-only PDF.
        rem_res = client.post(
            "Teacher/CardOneSaveRemark",
            {"Key": "plan-fall-1", "Remark": "Updated synthetic remark"},
            apply=True,
        )
        assert rem_res["response"]["Status"] == "OK"
        assert "Updated synthetic remark" in client.get("/Teacher/CardOne")["body"]

        snap_before_pdf = srv.snapshot()
        pdf_res = client.post("Teacher/CardOnePdf", {"Key": "plan-fall-1", "Status": 0})
        assert pdf_res["mutating"] is False
        assert pdf_res["response"]["Status"] == "OK"
        assert srv.snapshot() == snap_before_pdf


def test_card_delete_override_still_reads_and_counts_the_baseline(tmp_path, monkeypatch, capsys):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer() as srv:
        _authenticate(monkeypatch, tmp_path, srv.url)
        rows = srv.snapshot()["card_one"]["tables"]["0"]["plan-fall-1"]
        assert len(rows) == 2
        payload = {"Key": "plan-fall-1", "Status": 0, "Items": rows[:1]}
        argv = ["post", "Teacher/CardOneSave", "--data", json.dumps(payload), "--apply"]
        start = len(srv.request_log())
        assert http_client.main(argv) == 2
        assert [(r["method"], r["path"]) for r in srv.request_log()[start:]] == [("GET", "/Teacher/CardOne")]
        assert srv.snapshot()["card_one"]["tables"]["0"]["plan-fall-1"] == rows
        capsys.readouterr()
        assert http_client.main([*argv, "--allow-cardone-delete"]) == 0
        assert [(r["method"], r["path"]) for r in srv.request_log()[start + 1:]] == [
            ("GET", "/Teacher/CardOne"), ("POST", "/Teacher/CardOneSave"), ("GET", "/Teacher/CardOne"),
        ]
        assert json.loads(capsys.readouterr().out)["readback_diff"] == {
            "module": "card_one", "key": "plan-fall-1", "status": 0, "rows_before": 2,
            "rows_after": 1, "delta": -1, "baseline_available": True,
        }
        assert srv.snapshot()["card_one"]["tables"]["0"]["plan-fall-1"] == rows[:1]


def test_guarded_plan_edits_read_back_each_submitted_field(tmp_path, monkeypatch):
    BsuSimulatorServer = _simulator_class()
    with BsuSimulatorServer() as srv:
        _authenticate(monkeypatch, tmp_path, srv.url)
        client = http_client.BsuHttpClient()
        for action, payload, field in (
            ("MainSaveAll_Plan", {"Key": "gek", "Value": 3.5}, "Value"),
            ("MainSaveAll", {"Key": "gek", "Value": 3.5, "Description": "Updated"}, "Description"),
            ("SaveTable", {"Table": 2, "Oper": "edit", "Key": "m-1", "Text": "Edited"}, "Text"),
        ):
            result = client.post("Teacher/PersonalPlan" + action, payload, apply=True, preflight=True)
            diff = result["readback_diff"]
            assert diff["target_key"] == payload["Key"] and diff["matched"] is True
            assert set(diff["changed_fields"]) == {field}
            assert diff["changed_fields"][field]["after"] == payload[field]
        start = len(srv.request_log())
        result = client.post("Teacher/PersonalPlanChangeStatus/1", {}, apply=True, preflight=True)
        assert result["readback_diff"]["status_plan"] == 1
        assert [r["method"] for r in srv.request_log()[start:]] == ["POST", "GET"]


def test_simulator_cli_entrypoint_serves_login():
    _simulator_class()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = os.pathsep.join([src_dir, env["PYTHONPATH"]]) if env.get("PYTHONPATH") else src_dir

    proc = subprocess.Popen(
        [sys.executable, "-m", "bsu_cabinet.simulator", "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        deadline = time.monotonic() + 5.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/Login", timeout=1) as resp:
                    assert resp.status == 200
                    assert "ASP.NET_SessionId" in resp.headers.get("Set-Cookie", "")
                    last_err = None
                    break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                time.sleep(0.05)
        if last_err is not None:
            raise AssertionError(f"CLI simulator did not respond on port {port}: {last_err}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
