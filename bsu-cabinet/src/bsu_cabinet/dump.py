"""bsu-dump — parse BSU cabinet HTML pages/tables and Excel workbooks to compact JSON."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
_TOTAL_CLASS = re.compile(r"for-sum-(?:all|\d+)")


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
        self._rating_b: str | None = None
        self._rating_value: tuple[tuple[bool, bool], int, str] | None = None
        self._tbl: dict[str, Any] | None = None
        self._row: dict[str, Any] | None = None
        self._cell: dict[str, Any] | None = None
        self._cell_parts: list[str] = []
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
        cls = attrs.get("class", "")
        classes = cls.split()
        self.rating.start(tag, attrs, classes)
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
        if tag == "select":
            sid = attrs.get("id") or attrs.get("name") or f"select_{len(self.selects)}"
            self._select_id = sid
            self.selects.setdefault(sid, [])
        elif tag == "option" and self._select_id is not None:
            self._opt = {"value": attrs.get("value", ""), "selected": "selected" in attrs}
            self._opt_parts = []
        elif tag == "table" and self._tbl is None:
            self._tbl = {"id": attrs.get("id", ""), "class": cls, "headers": [], "rows": []}
            self._tbl.update({k: attrs[k] for k in ("a", "b") if k in attrs})
            if "table-pts" in classes:
                self.rating.id_emp = self.rating.id_emp or attrs.get("a")
                self._rating_b = attrs.get("b", "")
                self.rating.items.setdefault(self._rating_b, [])
        elif tag == "tr" and self._tbl is not None:
            self._rating_value = None
            self._row = {
                "key": attrs.get("key", ""),
                "vl": attrs.get("vl", ""),
                "class": cls,
                "cells": [],
            }
        elif tag in ("td", "th") and self._row is not None:
            self._cell = {"tag": tag, "class": cls, "vl": attrs.get("vl", ""), "checked": None}
            self._cell.update({k: attrs[k] for k in ("key", "unit", "price", "special") if k in attrs})
            if self._rating_b is not None:
                # A points or annotation cell can also have pp-no-edit.
                priority = (bool(attrs.get("key")), "pp-edit" in classes or "pp-no-edit" in classes)
                if any(priority) and (self._rating_value is None or priority > self._rating_value[0]):
                    self._rating_value = (priority, len(self._row["cells"]), attrs.get("tt", ""))
            self._cell_parts = []
        elif self._cell is not None:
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
        if self._cell is not None:
            self._cell_parts.append(data)
        if self._opt is not None:
            self._opt_parts.append(data)
        if self._tree_item is not None:
            self._tree_parts.append(data)
        if self._link is not None:
            self._link_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        self.rating.end(tag)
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
        if tag == "option" and self._opt is not None and self._select_id is not None:
            self._opt["text"] = " ".join("".join(self._opt_parts).split())
            self.selects[self._select_id].append(self._opt)
            self._opt = None
        elif tag == "select":
            self._select_id = None
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._cell["text"] = " ".join("".join(self._cell_parts).split())
            self._row["cells"].append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None and self._tbl is not None:
            cells = self._row["cells"]
            if cells and all(c["tag"] == "th" for c in cells) and not self._tbl["headers"]:
                self._tbl["headers"] = [c["text"] for c in cells]
            elif cells:
                self._tbl["rows"].append(self._row)
                if self._rating_b is not None and self._rating_value is not None:
                    _, index, title = self._rating_value
                    self.rating.add_row(self._rating_b, cells, index, title)
            self._row = None
        elif tag == "table" and self._tbl is not None:
            self.tables.append(self._tbl)
            self._tbl = None
            self._rating_b = None


def parse_html(html: str) -> dict[str, Any]:
    parser = _TableParser()
    parser.feed(html)
    status_m = re.search(r"\bStatusPlan\s*=\s*(-?\d+)", html)
    title_m = re.search(r"<title>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    scripts = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html, re.IGNORECASE)
    return {
        "title": " ".join(title_m.group(1).split()) if title_m else "",
        "status_plan": int(status_m.group(1)) if status_m else None,
        "scripts": scripts,
        "selects": parser.selects,
        "tree": parser.tree,
        "tables": parser.tables,
        "links": parser.links,
        "rating": parser.rating.summary(),
    }


class _SheetNotFoundError(KeyError):
    pass


def dump_xlsx(path: Path, sheet_name: str | None = None) -> dict[str, Any]:
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        if sheet_name and sheet_name not in wb.sheetnames:
            raise _SheetNotFoundError(sheet_name)
        names = [sheet_name] if sheet_name else list(wb.sheetnames)
        sheets: dict[str, list[dict[str, Any]]] = {}
        for name in names:
            ws = wb[name]
            rows = []
            for idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                vals = ["" if v is None else v for v in row]
                if any(v != "" for v in vals):
                    while vals and vals[-1] == "":
                        vals.pop()
                    rows.append({"row": idx, "values": vals})
            sheets[name] = rows
        return {"file": path.name, "sheets": sheets}
    finally:
        wb.close()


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

        import zipfile
        from xml.etree import ElementTree as ET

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
