"""bsu-dump — parse BSU cabinet HTML pages/tables and Excel workbooks to compact JSON."""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import posixpath
import re
import sys
import zipfile
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
_TOTAL_CLASS = re.compile(r"for-sum-(?:all|\d+)")

CARD_ONE_FIELDS: tuple[str, ...] = (
    "title", "group", "groupCount", "dt", "time", "hours", "ready", "dl",
    "statusHelp", "statusCheck", "check", "statusExamA", "statusExamB",
    "student", "normTime", "note",
)
_PLAN_MAIN_TABLES = {"tbl-0", "tbl-10", "tbl-20", "tbl-30"}
_SEMESTER_NUMBERS = (
    "CountLine", "CountGroups", "CountGroupsSub", "CountStudent_lecture",
    "CountStudent_practical", "CountStudent_laboratory", "CountStudentAlien",
    "Clock_lecture_a", "Clock_lecture_b", "Clock_practical_a", "Clock_practical_b",
    "Clock_laboratory_a", "Clock_laboratory_b", "Clock_ucr_a", "Clock_ucr_b",
    "Collocvium", "Help_now", "Help_personal", "Help_group", "Check_control", "Exam", "Credit", "sum",
)
_YEAR_NUMBERS = (
    "Curs", "CountLine", "CountGroups", "CountGroupsSub", "CountStudent",
    "CountStudentAlien", "Value", "ValueResult",
)


def _parse_number(text: str) -> int | float:
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError:
        return 0
    if not math.isfinite(value):
        return 0
    return int(value) if value.is_integer() else value


def _by_class(cells: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {token: cell for cell in cells for token in cell["class"].split()}


def _text_at(cells: list[dict[str, Any]], index: int) -> str:
    return cells[index]["text"] if index < len(cells) else ""


def _card_item(cells: list[dict[str, Any]]) -> dict[str, Any]:
    """CardOneSave replaces the whole course/status pair, including hidden fields."""
    fields = _by_class(cells)
    item: dict[str, Any] = {"title": _text_at(cells, 0)}
    for name in CARD_ONE_FIELDS[1:]:
        cell = fields.get(f"a-{name}", {})
        if name in ("hours", "normTime"):
            item[name] = _parse_number(cell.get("text", ""))
        elif name in ("ready", "dl"):
            item[name] = bool(cell.get("checked"))
        elif name.startswith("status"):
            item[name] = cell.get("vl", "")
        else:
            item[name] = cell.get("text", "")
    return item


class _CardOne:
    """Keep observed tables separate from the sparse list of saveable rows."""

    def __init__(self) -> None:
        self.found = False
        self.status: str | None = None
        self.present: set[str] = set()
        self.tables: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.unclassified: dict[str, int] = {}
        self.remarks: dict[str, list[str]] = {}
        self._remark: list[str] | None = None
        self._span_depth = 0

    def start(self, tag: str, attrs: dict[str, str], classes: list[str]) -> None:
        if tag == "script" and "cardone.js" in attrs.get("src", "").lower():
            self.found = True
        elif tag == "table" and "table-card" in classes:
            self.found = True
            if match := re.fullmatch(r"tbl-([0-8])", attrs.get("id", "")):
                self.status = match[1]
                self.present.add(self.status)
        elif tag == "span":
            if self._remark is not None:
                self._span_depth += 1
            elif attrs.get("id", "").startswith("remark-"):
                self._remark = []
                self.remarks[attrs["id"].removeprefix("remark-")] = self._remark
                self._span_depth = 1

    def data(self, data: str) -> None:
        if self._remark is not None:
            self._remark.append(data)

    def end(self, tag: str) -> None:
        if tag == "table":
            self.status = None
        elif tag == "span" and self._remark is not None:
            self._span_depth -= 1
            if not self._span_depth:
                self._remark = None

    def add_row(self, key: str, cells: list[dict[str, Any]], has_child: bool) -> None:
        status = self.status
        if status is None:
            return
        if key.strip():
            self.tables.setdefault(status, {}).setdefault(key, []).append(_card_item(cells))
        elif has_child or any(cell["text"].strip() for cell in cells):
            self.unclassified[status] = self.unclassified.get(status, 0) + 1

    def summary(self, staff: str | None, tree: list[dict[str, str]]) -> dict[str, Any] | None:
        if not self.found:
            return None
        return {
            "id_emp_staff": staff,
            "courses": [{"vl": item["vl"], "text": item["text"]} for item in tree],
            "remarks": {key: "".join(parts) for key, parts in self.remarks.items()},
            "present_statuses": sorted(self.present),
            "unclassified_rows": self.unclassified,
            "tables": self.tables,
        }


def _plan_row(row: dict[str, Any], *, all_year: bool) -> dict[str, Any]:
    cells = row["cells"]
    fields = _by_class(cells)
    if all_year:
        item = {"vl": row["vl"], "Label": _text_at(cells, 0)}
        selections = ("Faculty", "Spec", "FormEducation")
        numbers = _YEAR_NUMBERS
    else:
        item = {
            "Key": row["key"], "DispText": _text_at(cells, 0), "FacultyText": _text_at(cells, 1),
            "Curs": fields.get("Curs", {}).get("text", ""), "SpecText": _text_at(cells, 4),
            "Result": fields.get("zone-result", {}).get("text"),
        }
        selections = ("FormEducation",)
        numbers = _SEMESTER_NUMBERS
    for name in selections:
        cell = fields.get(name, {})
        item[name] = cell.get("vl", "")
        item[f"{name}Text"] = cell.get("text", "")
    for name in numbers:
        item[name] = _parse_number(fields.get(name, {}).get("text", ""))
    item["Description"] = fields.get("Description", {}).get("text", "")
    return item


def _semester_table(rows: list[dict[str, Any]], semester: int) -> dict[str, Any]:
    items = []
    total = None
    targets = []
    for row in rows:
        classes = row["class"].split()
        if "res-a" in classes:
            total = _by_class(row["cells"]).get("sum-itog", {}).get("text")
        elif "res-b" in classes:
            targets.extend({
                "key": cell["kv"], "semestr": semester, "value": cell["text"],
                "editable": "zone-result" in cell["class"].split(),
            } for cell in row["cells"] if cell.get("kv", "").strip())
        elif row["key"].strip():
            items.append(_plan_row(row, all_year=False))
    return {"rows": items, "total_plan": total, "report_targets": targets}


def _year_table(rows: list[dict[str, Any]]) -> dict[str, Any]:
    items = []
    plan = result = fallback = None
    for row in rows:
        classes = row["class"].split()
        cells = row["cells"]
        if "itog-a" in classes:
            plan = _by_class(cells).get("sum-itog", {}).get("text")
            fallback = cells[2]["text"] if len(cells) > 2 else None
        elif "itog-b" in classes:
            result = _by_class(cells).get("sum-itog", {}).get("text")
        elif row["vl"].strip():
            items.append(_plan_row(row, all_year=True))
    return {"rows": items, "total_plan": plan, "total_result": result if result is not None else fallback}


def _variable_table(rows: list[dict[str, Any]], *, dated: bool) -> list[dict[str, str]]:
    names = ("Text", "DtStart", "DtEnd") if dated else ("Text",)
    return [
        {"Key": row["key"], **{name: _text_at(row["cells"], i) for i, name in enumerate(names)}}
        for row in rows if row["key"].strip()
    ]


@dataclass
class _RatingEvent:
    status: str | None = None
    submit: dict[str, str] | None = None
    text: list[str] = field(default_factory=list)


@dataclass
class _RatingScope:
    """Context inherited by descendants of a rating control or summary field."""

    tag: str
    event: _RatingEvent | None = None
    in_list: bool = False
    text: list[str] | None = None


class _Rating:
    """Join criteria, status controls and totals by section, regardless of DOM order."""

    def __init__(self) -> None:
        self.id_emp: str | None = None
        self.rate: list[str] | None = None
        self.rate_status: str | None = None
        self.totals: dict[str, list[str]] = {}
        self.items: dict[str, list[dict[str, Any]]] = {}
        self.events: dict[str, _RatingEvent] = {}
        self._scopes: list[_RatingScope] = []

    def start(self, tag: str, attrs: dict[str, str], classes: list[str]) -> None:
        if attrs.get("id") == "RateUchYear":
            self.rate = []
            self.rate_status = attrs.get("status")
            if tag in _VOID_TAGS:
                self.rate.append(attrs.get("value", ""))
                return
            scope = _RatingScope(tag, text=self.rate)
        elif tag in _VOID_TAGS:
            return
        elif "pts-event" in classes and "b" in attrs:
            event = _RatingEvent(status=attrs.get("status"))
            self.events[attrs["b"]] = event
            scope = _RatingScope(tag, event=event)
        elif total := next(filter(_TOTAL_CLASS.fullmatch, classes), None):
            parts: list[str] = []
            self.totals[total.removeprefix("for-sum-")] = parts
            scope = _RatingScope(tag, text=parts)
        elif self._scopes:
            scope = replace(self._scopes[-1], tag=tag)
            event = scope.event
            if event is not None:
                if "text" in classes:
                    scope.text = event.text
                # A submit button describes a target transition.
                if (
                    scope.in_list and tag == "span" and event.submit is None
                    and "table" in attrs and "status" in attrs
                ):
                    event.submit = {k: attrs.get(k, "") for k in ("table", "status", "user")}
                if "pts-event-list" in classes:
                    scope.in_list = True
        else:
            return
        self._scopes.append(scope)

    def data(self, data: str) -> None:
        if self._scopes and self._scopes[-1].text is not None:
            self._scopes[-1].text.append(data)

    def end(self, tag: str) -> None:
        if self._scopes and self._scopes[-1].tag == tag:
            self._scopes.pop()

    def add_row(self, b: str, cells: list[dict[str, Any]], i: int, title: str) -> None:
        if i >= len(cells):
            return  # Incomplete value cell.
        # DataInputBase.js reads points and annotation relative to the value cell.
        # The simulator also renders unit and price columns before that cell.
        cell = cells[i]
        self.items[b].append({
            "code": cells[0]["text"] if i else "",
            "key": cell.get("key", ""),
            "title": title or (cells[1]["text"] if i >= 2 else ""),
            "unit": cell.get("unit", ""),
            "price": cell.get("price", ""),
            "special": cell.get("special", ""),
            "editable": "pp-edit" in cell["class"].split(),
            "value": cell["text"],
            "points": cells[i + 1]["text"] if i + 1 < len(cells) else "",
            "anno": cells[i + 2]["text"] if i + 2 < len(cells) else "",
        })

    def summary(self) -> dict[str, Any] | None:
        if not self.items and self.rate is None:
            return None
        sections = []
        for b, items in self.items.items():
            event = self.events.get(b, _RatingEvent())
            sections.append({
                "b": b,
                "locked": event.submit is None and not any(item["editable"] for item in items),
                "section_status": event.status,
                "status_text": " ".join("".join(event.text).split()),
                "submit": event.submit,
                "items": items,
            })
        totals = {b: "".join(parts).strip() for b, parts in self.totals.items()}
        return {
            "id_emp": self.id_emp,
            "rate_uch_year": "".join(self.rate).strip() if self.rate is not None else None,
            "rate_status": self.rate_status,
            "grand_total": totals.pop("all", None),
            "section_totals": totals,
            "sections": sections,
        }


class _TableParser(HTMLParser):
    """Lightweight HTML table, select, button, and form-input extractor (stdlib only)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[dict[str, Any]] = []
        self.selects: dict[str, list[dict[str, Any]]] = {}
        self.tree: list[dict[str, str]] = []
        self.links: list[dict[str, str]] = []
        self.rating = _Rating()
        self.card = _CardOne()
        self._in_script = False
        self._plan_script = False
        self._plan_tables: dict[str, list[dict[str, Any]]] = {}
        self._section = ""
        self._rating_b: str | None = None
        self._rating_value: tuple[tuple[bool, bool], int, str] | None = None
        self._tbl: dict[str, Any] | None = None
        self._row: dict[str, Any] | None = None
        self._cell: dict[str, Any] | None = None
        self._cell_parts: list[str] = []
        self._cell_raw_parts: list[str] = []
        self._card_cells: list[dict[str, Any]] = []
        self._row_has_child = False
        self._select_id: str | None = None
        self._opt: dict[str, Any] | None = None
        self._opt_parts: list[str] = []
        self._in_tree = 0
        self._tree_item: dict[str, str] | None = None
        self._tree_parts: list[str] = []
        self._link: dict[str, str] | None = None
        self._link_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        attrs = {k: (v or "") for k, v in attrs_list}
        classes = attrs.get("class", "").split()
        self.rating.start(tag, attrs, classes)
        self.card.start(tag, attrs, classes)
        self._start_page_element(tag, attrs, classes)
        if self._cell is not None and self._cell["tag"] == "td":
            self._row_has_child = True
        if tag in ("select", "option"):
            self._start_select_element(tag, attrs)
        elif tag == "table" and self._tbl is None:
            self._start_table(attrs, classes)
        elif self._tbl is not None:
            self._start_table_element(tag, attrs, classes)

    def _start_select_element(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "select":
            sid = attrs.get("id") or attrs.get("name") or f"select_{len(self.selects)}"
            self._select_id = sid
            self.selects.setdefault(sid, [])
        elif self._select_id is not None:
            self._opt = {"value": attrs.get("value", ""), "selected": "selected" in attrs}
            self._opt_parts = []

    def _start_page_element(self, tag: str, attrs: dict[str, str], classes: list[str]) -> None:
        cls = attrs.get("class", "")
        if tag == "script":
            self._in_script = True
            if "personalplan" in attrs.get("src", "").lower():
                self._plan_script = True
        if tag == "a" and attrs.get("href"):
            self._link = {"href": attrs["href"], "class": cls}
            self._link_parts = []
        if tag == "div":
            if "main-tree" in classes:
                self._in_tree = 1
            elif self._in_tree > 0:
                self._in_tree += 1
                if "vl" in attrs:
                    self._tree_item = {"vl": attrs["vl"], "class": cls}
                    self._tree_parts = []

    def _start_table(self, attrs: dict[str, str], classes: list[str]) -> None:
        table_id = attrs.get("id", "")
        self._tbl = {"id": table_id, "class": attrs.get("class", ""), "headers": [], "rows": []}
        self._tbl.update({k: attrs[k] for k in ("a", "b") if k in attrs})
        self._section = ""
        if "table-card" not in classes and table_id.startswith("tbl-"):
            self._plan_tables.setdefault(table_id, [])
        if "table-pts" in classes:
            self.rating.id_emp = self.rating.id_emp or attrs.get("a")
            self._rating_b = attrs.get("b", "")
            self.rating.items.setdefault(self._rating_b, [])

    def _start_table_element(self, tag: str, attrs: dict[str, str], classes: list[str]) -> None:
        if tag in ("thead", "tbody", "tfoot"):
            self._section = tag
        elif tag == "tr":
            self._card_cells = []
            self._row_has_child = False
            self._rating_value = None
            self._row = {
                "key": attrs.get("key", ""),
                "vl": attrs.get("vl", ""),
                "class": attrs.get("class", ""),
                "cells": [],
            }
        elif tag in ("td", "th") and self._row is not None:
            self._start_cell(tag, attrs, classes)
        else:
            self._cell_control(tag, attrs, classes)

    def _start_cell(self, tag: str, attrs: dict[str, str], classes: list[str]) -> None:
        self._cell = {"tag": tag, "class": attrs.get("class", ""), "vl": attrs.get("vl", ""), "checked": None}
        self._cell.update({k: attrs[k] for k in ("key", "unit", "price", "special", "kv") if k in attrs})
        if self._rating_b is not None and self._row is not None:
            # A points or annotation cell can also have pp-no-edit.
            priority = (bool(attrs.get("key")), "pp-edit" in classes or "pp-no-edit" in classes)
            if any(priority) and (self._rating_value is None or priority > self._rating_value[0]):
                self._rating_value = (priority, len(self._row["cells"]), attrs.get("tt", ""))
        self._cell_parts = []
        self._cell_raw_parts = []

    def _cell_control(self, tag: str, attrs: dict[str, str], classes: list[str]) -> None:
        if self._cell is None:
            return
        if "checkbox-on" in classes:
            self._cell["checked"] = True
        elif "checkbox-off" in classes and self._cell["checked"] is None:
            self._cell["checked"] = False
        if tag == "input" and attrs.get("type") in ("text", "number", "hidden", "checkbox", "radio"):
            if attrs.get("type") in ("checkbox", "radio"):
                self._cell["checked"] = "checked" in attrs
            elif attrs.get("value"):
                self._cell_parts.append(attrs["value"])

    def handle_data(self, data: str) -> None:
        self.rating.data(data)
        self.card.data(data)
        if self._in_script and "personalplan" in data.lower():
            self._plan_script = True
        if self._cell is not None:
            self._cell_parts.append(data)
            self._cell_raw_parts.append(data)
        if self._opt is not None:
            self._opt_parts.append(data)
        if self._tree_item is not None:
            self._tree_parts.append(data)
        if self._link is not None:
            self._link_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        self.rating.end(tag)
        self.card.end(tag)
        self._end_page_element(tag)
        if tag == "option" and self._opt is not None and self._select_id is not None:
            self._opt["text"] = " ".join("".join(self._opt_parts).split())
            self.selects[self._select_id].append(self._opt)
            self._opt = None
        elif tag == "select":
            self._select_id = None
        elif self._tbl is not None:
            self._end_table_element(tag, self._tbl)

    def _end_page_element(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False
        if tag == "a" and self._link is not None:
            text = " ".join("".join(self._link_parts).split())
            if text or self._link["href"].startswith("/"):
                self.links.append({"href": self._link["href"], "text": text})
            self._link = None
        if tag == "div" and self._in_tree > 0:
            if self._tree_item is not None:
                self._tree_item["text"] = " ".join("".join(self._tree_parts).split())
                self.tree.append(self._tree_item)
                self._tree_item = None
            self._in_tree -= 1

    def _end_table_element(self, tag: str, table: dict[str, Any]) -> None:
        if tag == self._section:
            self._section = ""
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            if self.card.status is not None and self._cell["tag"] == "td":
                # Keep raw character data (not input values) out of the legacy cell JSON.
                self._card_cells.append({**self._cell, "text": "".join(self._cell_raw_parts)})
            self._cell["text"] = " ".join("".join(self._cell_parts).split())
            self._row["cells"].append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self._finish_row(table, self._row)
            self._row = None
        elif tag == "table":
            self.tables.append(table)
            self._tbl = None
            self._rating_b = None

    def _finish_row(self, table: dict[str, Any], row: dict[str, Any]) -> None:
        cells = row["cells"]
        header = bool(cells) and all(c["tag"] == "th" for c in cells) and not table["headers"]
        self._record_module_row(table, row, header)
        if header:
            table["headers"] = [c["text"] for c in cells]
        elif cells:
            table["rows"].append(row)
            if self._rating_b is not None and self._rating_value is not None:
                _, index, title = self._rating_value
                self.rating.add_row(self._rating_b, cells, index, title)

    def _record_module_row(self, table: dict[str, Any], row: dict[str, Any], header: bool) -> None:
        # HTML allows implicit tbody. Never count explicit heading/footer rows as lessons.
        body = self._section == "tbody" or (not self._section and not header)
        if body:
            self.card.add_row(row["vl"], self._card_cells, self._row_has_child)
        if (
            table["id"] in self._plan_tables and "table-card" not in table["class"].split()
            and (body or table["id"] != "tbl-30")
        ):
            self._plan_tables[table["id"]].append(row)

    def personal_plan(self, status: int | None, staff: str | None) -> dict[str, Any] | None:
        tables = self._plan_tables
        if status is None and not self._plan_script and _PLAN_MAIN_TABLES.isdisjoint(tables):
            return None
        plan = {
            "status_plan": status,
            "id_emp_staff": staff,
            "tbl_0": _semester_table(tables.get("tbl-0", []), 0),
            "tbl_10": _semester_table(tables.get("tbl-10", []), 1),
            "tbl_20": _year_table(tables.get("tbl-20", [])),
            "tbl_30": [{
                "key": row["key"], "label": _text_at(row["cells"], 0),
                "planned": _text_at(row["cells"], 1), "completed": _text_at(row["cells"], 2),
            } for row in tables.get("tbl-30", []) if row["cells"]],
        }
        for n in (2, 3, 4, 5):
            plan[f"tbl_{n}"] = _variable_table(tables.get(f"tbl-{n}", []), dated=n in (2, 3))
        return plan


def parse_html(html: str) -> dict[str, Any]:
    parser = _TableParser()
    parser.feed(html)
    status_m = re.search(r"\bStatusPlan\s*=\s*(-?\d+)", html)
    status = int(status_m.group(1)) if status_m else None
    staff = next((opt["value"] for opt in parser.selects.get("IdEmpStaff", []) if opt["selected"]), None)
    title_m = re.search(r"<title>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    scripts = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html, re.IGNORECASE)
    return {
        "title": " ".join(title_m.group(1).split()) if title_m else "",
        "status_plan": status,
        "scripts": scripts,
        "selects": parser.selects,
        "tree": parser.tree,
        "tables": parser.tables,
        "links": parser.links,
        "rating": parser.rating.summary(),
        "card_one": parser.card.summary(staff, parser.tree),
        "personal_plan": parser.personal_plan(status, staff),
    }


class _SheetNotFoundError(KeyError):
    pass


def _worksheet_parts(archive: zipfile.ZipFile, names: list[str]) -> dict[str, str]:
    workbook = ET.fromstring(archive.read("xl/workbook.xml"))
    rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    targets = {
        rel.attrib["Id"]: posixpath.normpath(posixpath.join("xl", rel.attrib["Target"])).lstrip("/")
        for rel in rels.findall("{*}Relationship") if rel.get("TargetMode") != "External"
    }
    rid = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    return {
        sheet.attrib["name"]: targets[sheet.attrib[rid]]
        for sheet in workbook.findall("{*}sheets/{*}sheet") if sheet.get("name") in names
    }


def _worksheet_cells(archive: zipfile.ZipFile, part: str) -> Iterator[ET.Element]:
    # Keep the XML scan streaming like the read-only openpyxl value pass.
    with archive.open(part) as source:
        for _, element in ET.iterparse(source):
            tag = element.tag.rpartition("}")[2]
            if tag == "c":
                yield element
                element.clear()
            elif tag == "row":
                element.clear()


def _uncached_formula(cell: ET.Element) -> str | None:
    formula = cell.find("{*}f")
    if formula is None:
        return None
    value = cell.find("{*}v")
    if value is not None and ((value.text or "").strip() or cell.get("t", "n") not in ("", "n")):
        return None  # In particular, t="str" with <v/> is a cached empty string.
    if not formula.text and formula.get("t") == "shared" and "si" in formula.attrib:
        return f"=shared(si={formula.attrib['si']})"
    return formula.text or ""


def _normalize_cache_whitespace(archive: zipfile.ZipFile, spaces: dict[str, set[str]]) -> io.BytesIO:
    """openpyxl casts <v>  </v> to int and fails. Normalize just those caches in a private copy."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as out:
        for part in archive.namelist():
            data = archive.read(part)
            if part in spaces:
                root = ET.fromstring(data)
                for cell in root.iterfind(".//{*}c"):
                    if cell.get("r") in spaces[part]:
                        value = cell.find("{*}v")
                        if value is not None and not (value.text or "").strip():
                            value.text = None
                data = ET.tostring(root, encoding="utf-8")
            out.writestr(part, data)
    buffer.seek(0)
    return buffer


def _sheet_values(wb: Any, names: list[str]) -> dict[str, list[dict[str, Any]]]:
    sheets = {}
    for name in names:
        rows = []
        for idx, row in enumerate(wb[name].iter_rows(values_only=True), start=1):
            vals = ["" if v is None else v for v in row]
            if any(v != "" for v in vals):
                while vals and vals[-1] == "":
                    vals.pop()
                rows.append({"row": idx, "values": vals})
        sheets[name] = rows
    return sheets


def dump_xlsx(path: Path, sheet_name: str | None = None) -> dict[str, Any]:
    import openpyxl
    from openpyxl.utils.cell import coordinate_to_tuple

    with (
        closing(openpyxl.load_workbook(path, data_only=True, read_only=True)) as wb,
        zipfile.ZipFile(path) as archive,
    ):
        if sheet_name and sheet_name not in wb.sheetnames:
            raise _SheetNotFoundError(sheet_name)
        names = [sheet_name] if sheet_name else list(wb.sheetnames)
        parts = _worksheet_parts(archive, names)
        unevaluated = []
        spaces: dict[str, set[str]] = {}
        for name in names:
            part = parts[name]
            for cell in _worksheet_cells(archive, part):
                formula = _uncached_formula(cell)
                if formula is None:
                    continue
                ref = cell.attrib["r"]
                row, col = coordinate_to_tuple(ref)
                unevaluated.append({"sheet": name, "row": row, "col": col, "cell": ref, "formula": formula})
                if cell.get("t", "n") == "n" and cell.findtext("{*}v"):
                    spaces.setdefault(part, set()).add(ref)
        if spaces:
            with (
                _normalize_cache_whitespace(archive, spaces) as normalized,
                closing(openpyxl.load_workbook(normalized, data_only=True, read_only=True)) as clean,
            ):
                sheets = _sheet_values(clean, names)
        else:
            sheets = _sheet_values(wb, names)
    return {"file": path.name, "sheets": sheets, "formula_without_cached_value": unevaluated}


def configure_cli_output() -> None:
    """Emit UTF-8 even when Windows selects a legacy code page for pipes."""
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8")
            except (AttributeError, OSError, ValueError):
                pass


def read_stdin_utf8(*, errors: str = "strict") -> str:
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is None:
        return sys.stdin.read()
    return buffer.read().decode("utf-8", errors=errors)


def _read_input(src: str) -> str:
    if src == "-":
        return read_stdin_utf8(errors="replace")
    return Path(src).read_text(encoding="utf-8", errors="replace")


def _emit_error(code: str, message: str) -> int:
    print(
        json.dumps({"ok": False, "error": code, "message": message}, ensure_ascii=False),
        file=sys.stderr,
    )
    return 2


def _write_json(data: Any, compact: bool) -> None:
    if compact:
        print(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    configure_cli_output()
    p = argparse.ArgumentParser(prog="bsu-dump", description="Dump BSU cabinet HTML or Excel to compact JSON")
    sub = p.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("html", help="Parse HTML file (or '-' for stdin) to structured JSON")
    h.add_argument("source", help="HTML file path or '-'")
    h.add_argument("--table-id", help="Filter output to a single table id")
    h.add_argument("--compact", action="store_true", default=False, help="Emit single-line JSON")
    x = sub.add_parser("xlsx", help="Parse Excel workbook (.xlsx) to compact JSON")
    x.add_argument("path")
    x.add_argument("--sheet", default=None)
    x.add_argument("--compact", action="store_true", default=False, help="Emit single-line JSON")
    args = p.parse_args(argv)

    if args.cmd == "html":
        try:
            if args.source != "-" and Path(args.source).is_dir():
                return _emit_error("is_directory", f"Path is a directory: {args.source}")
            raw = _read_input(args.source)
        except IsADirectoryError:
            return _emit_error("is_directory", f"Path is a directory: {args.source}")
        except FileNotFoundError:
            return _emit_error("file_not_found", f"File not found: {args.source}")
        except PermissionError:
            if args.source != "-":
                try:
                    if Path(args.source).is_dir():
                        return _emit_error("is_directory", f"Path is a directory: {args.source}")
                except OSError:
                    pass
            return _emit_error("permission_denied", f"Permission denied: {args.source}")
        except OSError as exc:
            return _emit_error("io_error", f"IO error: {args.source}: {exc}")
        parsed = parse_html(raw)
        if args.table_id:
            parsed["tables"] = [t for t in parsed["tables"] if t.get("id") == args.table_id]
        _write_json(parsed, args.compact)
        return 0
    if args.cmd == "xlsx":
        path = Path(args.path)
        try:
            if path.is_dir():
                return _emit_error("is_directory", f"Path is a directory: {path}")
            with path.open("rb"):
                pass
        except IsADirectoryError:
            return _emit_error("is_directory", f"Path is a directory: {path}")
        except FileNotFoundError:
            return _emit_error("file_not_found", f"File not found: {path}")
        except PermissionError:
            return _emit_error("permission_denied", f"Permission denied: {path}")
        except OSError as exc:
            return _emit_error("io_error", f"IO error: {path}: {exc}")

        from openpyxl.utils.exceptions import InvalidFileException

        try:
            data = dump_xlsx(path, args.sheet)
        except _SheetNotFoundError:
            return _emit_error("sheet_not_found", f"Sheet not found: {args.sheet}")
        except FileNotFoundError:
            return _emit_error("file_not_found", f"File not found: {path}")
        except IsADirectoryError:
            return _emit_error("is_directory", f"Path is a directory: {path}")
        except PermissionError:
            return _emit_error("permission_denied", f"Permission denied: {path}")
        except (InvalidFileException, zipfile.BadZipFile, EOFError, ET.ParseError, KeyError, IndexError, ValueError, OSError) as exc:
            return _emit_error("invalid_xlsx", f"Invalid xlsx file: {path}: {exc}")
        _write_json(data, args.compact)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
