"""Tests for bsu-dump HTML and XLSX parsers."""

from __future__ import annotations

import io
import json
import re
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest

from bsu_cabinet import dump
from bsu_cabinet.dump import dump_xlsx, parse_html
from bsu_cabinet.eval_runner import _extract_id_emp
from bsu_cabinet.simulator import BsuSimulatorServer


def test_html_pipe_is_utf8(monkeypatch):
    html = "<td>план занятий</td>"
    for suffix in (b"", b"\xff"):
        raw = io.BytesIO(html.encode() + suffix)
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(raw, encoding="cp1252"))
        assert dump._read_input("-") == html + suffix.decode(errors="replace")
    monkeypatch.setattr(sys, "stdin", io.StringIO(html))
    assert dump._read_input("-") == html


def test_windows_output_handles_custom_streams(monkeypatch):
    monkeypatch.setattr(dump, "os", SimpleNamespace(name="nt"))
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(dump, "sys", SimpleNamespace(stdout=out, stderr=err))
    dump.configure_cli_output()
    assert out.encoding == err.encoding == "utf-8"
    dump.sys.stdout = io.StringIO()
    err.close()
    dump.configure_cli_output()


def test_parse_html_extracts_tables_status_selects_and_checkboxes():
    sample = """
    <html><head><title>Личный кабинет</title><script src="/Views/Teacher/PersonalPlan.js"></script></head>
    <body>
      <script>var StatusPlan = 0;</script>
      <select id="IdEmpStaff"><option value="42" selected>Доцент</option></select>
      <div class="main-tree"><div vl="k1">Дисциплина А</div></div>
      <table id="tbl-2">
        <thead><tr><th>Текст</th><th>Выполнено</th></tr></thead>
        <tbody>
          <tr key="row1" vl="k1">
            <td>Пункт 1</td>
            <td class="a-ready"><span class="checkbox-on"></span></td>
          </tr>
        </tbody>
      </table>
    </body></html>
    """
    out = parse_html(sample)
    assert out["status_plan"] == 0
    assert out["selects"]["IdEmpStaff"] == [{"value": "42", "selected": True, "text": "Доцент"}]
    assert out["tree"][0]["vl"] == "k1"
    assert out["tables"][0]["id"] == "tbl-2"
    row = out["tables"][0]["rows"][0]
    assert row["key"] == "row1"
    assert row["cells"][0]["text"] == "Пункт 1"
    assert row["cells"][1]["checked"] is True


def test_dump_xlsx_skips_blank_rows_and_trailing_empty_cells(tmp_path: Path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Load"
    ws.append(["Дисциплина", "Часы", None])
    ws.append([None, None, None])
    ws.append(["МО", 36, None])
    xlsx = tmp_path / "load.xlsx"
    wb.save(xlsx)

    out = dump_xlsx(xlsx)
    assert out["file"] == "load.xlsx"
    assert out["sheets"]["Load"] == [
        {"row": 1, "values": ["Дисциплина", "Часы"]},
        {"row": 3, "values": ["МО", 36]},
    ]


def test_rating_simulator_summary_and_editable_submit_target():
    with BsuSimulatorServer() as sim:
        out = parse_html(sim._render_rating_html())

    table = out["tables"][2]
    assert (table["a"], table["b"]) == ("9001", "2")
    cell = table["rows"][0]["cells"][4]
    assert (cell["key"], cell["unit"], cell["price"], cell["special"]) == (
        "3.1.1", "Да/Нет", "10", "bool",
    )
    assert "special" not in table["rows"][1]["cells"][4]

    rating = out["rating"]
    assert rating["id_emp"] == "9001"
    assert rating["rate_uch_year"] == "0.50"
    assert rating["rate_status"] == "0"
    assert rating["grand_total"] == "18"
    assert rating["section_totals"] == {"0": "0", "1": "15", "2": "3", "4": "0", "3": "0"}
    sections = rating["sections"]
    assert [section["b"] for section in sections] == ["0", "1", "2", "4", "3"]
    assert sections[0]["section_status"] == "0"
    assert sections[0]["submit"] == {"table": "0", "status": "1", "user": "teacher"}
    assert sections[0]["locked"] is False
    assert sections[1]["items"][0] == {
        "code": "1.1", "key": "2.1.1", "title": "Статьи в рецензируемых научных журналах",
        "unit": "Кол-во публикаций", "price": "15", "special": "", "editable": True,
        "value": "1", "points": "15", "anno": "Demo Journal 2026",
    }
    assert sections[2]["items"][0]["special"] == "bool"


def test_rating_simulator_submission_locks_only_its_section():
    with BsuSimulatorServer() as sim:
        assert sim._handle_rating_status({"table": "0", "status": "1", "user": "teacher"})["Status"] == "OK"
        rating = parse_html(sim._render_rating_html())["rating"]

    assert rating["rate_status"] == "1"
    locked, editable = rating["sections"][:2]
    assert locked["section_status"] == "1"
    assert locked["status_text"] == "На утверждении (статус 1)"
    assert locked["submit"] is None
    assert locked["locked"] is True
    assert len(locked["items"]) == 5
    assert all(item["editable"] is False for item in locked["items"])
    assert editable["locked"] is False
    assert editable["submit"] == {"table": "1", "status": "1", "user": "teacher"}


def test_rating_portal_without_outer_status_matches_events_by_section():
    html = """
    <div class="pts-event" b="4">
      <div class="text"><span st="yellow"></span> На <b>утверждении</b></div>
      <div class="pts-event-list"><span table="4">History</span></div>
      <div class="pts-event-tabs"><span table="4" status="1">History</span></div>
    </div>
    <div b="0" class="pts-event">
      <div class="pts-event-list"><span user="teacher" status="1" table="0">Submit</span></div>
    </div>
    <table a='demo' b='0' class='grid table-pts'><tr>
      <td key="label">4.3</td><td>Short title</td>
      <td class="value pp-edit" key="1.4.3" tt="Full title" unit="programs" price="20">2</td>
      <td tt="Points">40</td><td><pre>A &amp; B</pre></td>
    </tr></table>
    <table a="demo" b="4" class="table-pts"><tr>
      <td>15</td><td>Events</td><td class="pp-no-edit" key="4.15.1">1</td><td>5</td><td></td>
    </tr></table>
    """
    assert _extract_id_emp(html) == "demo"
    editable, locked = parse_html(html)["rating"]["sections"]
    assert editable["b"] == "0" and editable["section_status"] is None
    assert editable["submit"] == {"table": "0", "status": "1", "user": "teacher"}
    assert editable["locked"] is False
    assert editable["items"] == [{
        "code": "4.3", "key": "1.4.3", "title": "Full title", "unit": "programs",
        "price": "20", "special": "", "editable": True, "value": "2", "points": "40",
        "anno": "A & B",
    }]
    assert locked["b"] == "4" and locked["section_status"] is None
    assert locked["submit"] is None
    assert locked["status_text"] == "На утверждении"
    assert locked["locked"] is True
    assert locked["items"][0]["editable"] is False


@pytest.mark.parametrize("editable, submit, locked", [
    (True, False, False),
    (False, True, False),
    (False, False, True),
])
def test_rating_lock_depends_on_any_editable_item_or_submit(editable, submit, locked):
    value_class = "pp-edit" if editable else "pp-no-edit"
    control = '<span table="2" status="1" user="teacher">Submit</span>' if submit else ""
    html = f"""
    <table class="table-pts" b="2">
      <tr><td class="pp-no-edit" key="3.1.1">1</td></tr>
      <tr><td class="{value_class}" key="3.2.1">0</td></tr>
    </table>
    <div class="pts-event" b="2" status="0"><div class="pts-event-list">{control}</div></div>
    """
    section = parse_html(html)["rating"]["sections"][0]
    assert [item["editable"] for item in section["items"]] == [False, editable]
    assert (section["submit"] is not None) is submit
    assert section["locked"] is locked


def test_rating_rate_only_page_has_no_employee_id():
    html = '<span id="RateUchYear" status="0">0.25</span>'
    rating = parse_html(html)["rating"]
    assert rating["rate_uch_year"] == "0.25"
    assert rating["sections"] == []
    with pytest.raises(RuntimeError, match="Could not locate IdEmp"):
        _extract_id_emp(html)


def test_non_rating_pages_and_optional_attributes():
    with BsuSimulatorServer() as sim:
        assert parse_html(sim._render_personal_plan_html("9101"))["rating"] is None
        assert parse_html(sim._render_card_one_html("9101"))["rating"] is None
    out = parse_html('<table><tr><th key="x" unit="" price="2" special="bool">Label</th><td>1</td></tr></table>')
    assert out["rating"] is None
    table = out["tables"][0]
    assert "a" not in table and "b" not in table
    header, value = table["rows"][0]["cells"]
    assert (header["key"], header["unit"], header["price"], header["special"]) == ("x", "", "2", "bool")
    assert "key" not in value


@pytest.mark.parametrize("value_class", ["pp-edit", "pp-no-edit", ""])
def test_rating_keyed_value_survives_unkeyed_noneditable_points(value_class):
    html = f"""
    <table class="table-pts" b="0"><tr>
      <td>4.3</td><td>Program</td><td class="pp-no-edit">units</td>
      <td class="{value_class}" key="1.4.3" tt="Syllabus" price="20">2</td>
      <td class="pp-no-edit">40</td><td class="pp-no-edit">Demo</td>
    </tr></table>
    """
    section, = parse_html(html)["rating"]["sections"]
    item, = section["items"]
    assert (item["key"], item["value"], item["points"], item["anno"]) == ("1.4.3", "2", "40", "Demo")
    assert item["editable"] == (value_class == "pp-edit")
    assert item["title"] == "Syllabus" and item["price"] == "20"

def _save_workbook(path: Path, *sheet_names: str) -> Path:
    wb = openpyxl.Workbook()
    names = sheet_names or ("Sheet1",)
    ws = wb.active
    ws.title = names[0]
    ws.append(["Header", 1])
    for name in names[1:]:
        wb.create_sheet(name).append([name, 2])
    wb.save(path)
    wb.close()
    return path


def _make_dangling_shared_string_xlsx(path: Path, tmp_path: Path) -> Path:
    base = _save_workbook(tmp_path / "dangling_base.xlsx")
    with zipfile.ZipFile(base) as zin, zipfile.ZipFile(path, "w") as zout:
        for item in zin.infolist():
            if item.filename == "xl/sharedStrings.xml":
                continue
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                text = data.decode("utf-8")
                text = text.replace(
                    "</Types>",
                    '<Override PartName="/xl/sharedStrings.xml" '
                    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml" />'
                    "</Types>",
                )
                data = text.encode("utf-8")
            elif item.filename == "xl/_rels/workbook.xml.rels":
                text = data.decode("utf-8")
                text = text.replace(
                    "</Relationships>",
                    '<Relationship Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
                    'Target="sharedStrings.xml" Id="rId99" />'
                    "</Relationships>",
                )
                data = text.encode("utf-8")
            elif item.filename == "xl/worksheets/sheet1.xml":
                text, replaced = re.subn(
                    r'<c r="A1"[^>]*>.*?</c>',
                    '<c r="A1" t="s"><v>99</v></c>',
                    data.decode("utf-8"),
                    count=1,
                )
                assert replaced == 1
                data = text.encode("utf-8")
            zout.writestr(item, data)
        zout.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="1" uniqueCount="1">'
            "<si><t>hello</t></si></sst>",
        )
    return path


def _make_manifest_without_workbook(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zout:
        zout.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml" />'
            "</Types>",
        )
    return path


def _run_cli_error(capsys, argv: list[str]) -> tuple[int, dict[str, object]]:
    rc = dump.main(argv)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.endswith("\n")
    assert captured.err.count("\n") == 1
    payload = json.loads(captured.err)
    assert set(payload) == {"ok", "error", "message"}
    assert payload["ok"] is False
    assert isinstance(payload["message"], str) and payload["message"]
    return rc, payload


def _assert_cli_json(capsys, argv: list[str], expected: dict[str, object], compact: bool) -> None:
    assert dump.main(argv) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    if compact:
        expected_text = json.dumps(expected, ensure_ascii=False, separators=(",", ":"))
        assert len(captured.out.splitlines()) == 1
    else:
        expected_text = json.dumps(expected, ensure_ascii=False, indent=2)
        assert len(captured.out.splitlines()) > 1
    assert captured.out == expected_text + "\n"
    assert json.loads(captured.out) == expected


def test_cli_html_compact_and_pretty_output(tmp_path: Path, capsys):
    html_file = tmp_path / "page.html"
    html_file.write_text(
        "<html><head><title>Тест</title></head><body>"
        "<table id='tbl'><tr><td>Значение</td></tr></table></body></html>",
        encoding="utf-8",
    )
    expected = parse_html(html_file.read_text(encoding="utf-8"))
    _assert_cli_json(capsys, ["html", str(html_file), "--compact"], expected, compact=True)
    _assert_cli_json(capsys, ["html", str(html_file)], expected, compact=False)


def test_cli_xlsx_compact_and_pretty_output(tmp_path: Path, capsys):
    xlsx_file = _save_workbook(tmp_path / "book.xlsx", "Load")
    expected = dump_xlsx(xlsx_file)
    _assert_cli_json(capsys, ["xlsx", str(xlsx_file), "--compact"], expected, compact=True)
    _assert_cli_json(capsys, ["xlsx", str(xlsx_file)], expected, compact=False)


def test_cli_html_missing_file_reports_json_error(tmp_path: Path, capsys):
    rc, payload = _run_cli_error(capsys, ["html", str(tmp_path / "missing.html")])
    assert rc == 2
    assert payload["error"] == "file_not_found"


def test_cli_html_directory_and_permission_errors(tmp_path: Path, capsys, monkeypatch):
    rc, payload = _run_cli_error(capsys, ["html", str(tmp_path)])
    assert rc == 2
    assert payload["error"] == "is_directory"

    calls = {"is_dir": 0}
    real_is_dir = Path.is_dir

    def windows_is_dir(self: Path) -> bool:
        calls["is_dir"] += 1
        if calls["is_dir"] == 1:
            return False
        return real_is_dir(self)

    def deny_read_text(self: Path, *args, **kwargs) -> str:
        raise PermissionError("denied")

    with monkeypatch.context() as m:
        m.setattr(Path, "is_dir", windows_is_dir)
        m.setattr(Path, "read_text", deny_read_text)
        rc, payload = _run_cli_error(capsys, ["html", str(tmp_path)])
    assert rc == 2
    assert payload["error"] == "is_directory"
    assert calls["is_dir"] >= 2

    html_file = tmp_path / "page.html"
    html_file.write_text("<html></html>", encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", deny_read_text)
        rc, payload = _run_cli_error(capsys, ["html", str(html_file)])
    assert rc == 2
    assert payload["error"] == "permission_denied"


def test_cli_xlsx_missing_file_and_directory_errors(tmp_path: Path, capsys):
    rc, payload = _run_cli_error(capsys, ["xlsx", str(tmp_path / "missing.xlsx")])
    assert rc == 2
    assert payload["error"] == "file_not_found"

    rc, payload = _run_cli_error(capsys, ["xlsx", str(tmp_path)])
    assert rc == 2
    assert payload["error"] == "is_directory"


def test_cli_xlsx_preflight_permission_and_io_errors(tmp_path: Path, capsys, monkeypatch):
    target = tmp_path / "book.xlsx"
    target.write_bytes(b"not relevant")

    def deny_is_dir(self: Path) -> bool:
        raise PermissionError("denied")

    with monkeypatch.context() as m:
        m.setattr(Path, "is_dir", deny_is_dir)
        rc, payload = _run_cli_error(capsys, ["xlsx", str(target)])
    assert rc == 2
    assert payload["error"] == "permission_denied"

    def deny_open(self: Path, *args, **kwargs):
        raise PermissionError("denied")

    with monkeypatch.context() as m:
        m.setattr(Path, "open", deny_open)
        rc, payload = _run_cli_error(capsys, ["xlsx", str(target)])
    assert rc == 2
    assert payload["error"] == "permission_denied"

    def raise_io_error(self: Path) -> bool:
        raise OSError("name too long")

    with monkeypatch.context() as m:
        m.setattr(Path, "is_dir", raise_io_error)
        rc, payload = _run_cli_error(capsys, ["xlsx", str(target)])
    assert rc == 2
    assert payload["error"] == "io_error"


@pytest.mark.parametrize("sheet_args", [[], ["--sheet", "Sheet1"]])
def test_cli_xlsx_malformed_packages_report_invalid_xlsx(
    tmp_path: Path, capsys, sheet_args: list[str]
):
    non_zip = tmp_path / "nonzip.xlsx"
    non_zip.write_bytes(b"not a zip archive")

    unsupported = tmp_path / "notes.txt"
    unsupported.write_text("not excel", encoding="utf-8")

    empty_zip = tmp_path / "empty.xlsx"
    with zipfile.ZipFile(empty_zip, "w"):
        pass

    no_workbook = _make_manifest_without_workbook(tmp_path / "noworkbook.xlsx")
    dangling = _make_dangling_shared_string_xlsx(tmp_path / "dangling.xlsx", tmp_path)

    for path in (non_zip, unsupported, empty_zip, no_workbook, dangling):
        rc, payload = _run_cli_error(capsys, ["xlsx", str(path), *sheet_args])
        assert rc == 2, path.name
        assert payload["error"] == "invalid_xlsx", path.name


def test_cli_xlsx_missing_sheet_reports_sheet_not_found(tmp_path: Path, capsys):
    valid = _save_workbook(tmp_path / "valid.xlsx")
    rc, payload = _run_cli_error(capsys, ["xlsx", str(valid), "--sheet", "Missing"])
    assert rc == 2
    assert payload["error"] == "sheet_not_found"


def test_dump_xlsx_programmatic_api_behavior_unchanged(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        dump_xlsx(tmp_path / "missing.xlsx")

    valid = _save_workbook(tmp_path / "valid.xlsx")
    with pytest.raises(KeyError):
        dump_xlsx(valid, "Missing")

    two_sheets = _save_workbook(tmp_path / "two.xlsx", "First", "Second")
    expected = dump_xlsx(two_sheets)
    assert set(expected["sheets"]) == {"First", "Second"}
    assert dump_xlsx(two_sheets, "") == expected
