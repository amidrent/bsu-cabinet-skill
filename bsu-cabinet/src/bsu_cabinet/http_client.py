"""bsu-http — lightweight authenticated HTTP/JSON client with fail-closed write guard."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import dump
from .auth import (
    USER_AGENT,
    cookies_path,
    jar_to_list,
    load_cookie_jar,
    save_cookies,
    state_dir,
)
from .auth import (
    base_url as resolve_base_url,
)
from .dump import configure_cli_output, read_stdin_utf8

# Explicit read-only POST endpoints (every other POST is treated as mutating and blocked without --apply).
READONLY_POST_ALLOWLIST = {
    "SessionReLoad",
    "Teacher/PersonalPlanTable4/0",
    "Teacher/PersonalPlanSelectFaculty",
    "Teacher/PersonalPlanExcel/0",
    "Teacher/CardOnePdf",
    "RatingPTS/DataInputExcel/0",
}

WRITE_NAME_RE = re.compile(
    r"(Save|Add|Del|Delete|Remove|ChangeStatus|Update|Edit|Create|Insert|Copy|Set|Submit|Approve|Reject)",
    re.IGNORECASE,
)


_CARD_SAVE = "teacher/cardonesave"
_CARD_REMARK = "teacher/cardonesaveremark"
_PLAN = "teacher/personalplan"
_REPORTS = {"mainsaveresult_a", "mainsaveresult_b", "mainsaveallresult"}
_YEAR_EDITS = {"mainsaveall", "mainsaveall_plan", "mainsaveallresult"}
_SEMESTERS = ("tbl_0", "tbl_10")
_VARIABLE_TABLES = ("tbl_2", "tbl_3", "tbl_4", "tbl_5")


class AuthExpiredError(PermissionError):
    """Cabinet returned NotAuthorize or redirected to /Login."""


class WriteBlockedError(PermissionError):
    """Mutating request blocked before POST by the apply or pre-flight guard."""


def normalize_action(path: str) -> str:
    return path.strip().lstrip("/")


def is_readonly_post(path: str) -> bool:
    action = normalize_action(path)
    if WRITE_NAME_RE.search(action):
        return False
    return action in READONLY_POST_ALLOWLIST


def default_verify_path(action: str) -> str:
    norm = normalize_action(action).lower()
    if norm.startswith(_PLAN):
        return "/Teacher/PersonalPlan"
    if norm.startswith("teacher/cardone"):
        return "/Teacher/CardOne"
    if norm.startswith("ratingpts/"):
        return "/RatingPTS/DataInput"
    return "/PersonalCabinet"


def _checked_path(norm: str) -> str:
    # Anchor the transport's normalized path so that a controller cannot become a netloc.
    parts = urlsplit("http://guard.local/" + norm)
    if parts.query or parts.fragment or "\\" in norm or ".." in parts.path.split("/"):
        raise WriteBlockedError("Ambiguous path: queries, fragments, backslashes and '..' are not allowed")
    return parts.path


def guard_action_path(norm: str) -> str:
    return _checked_path(norm).strip("/").lower()


def _key(data: dict[str, Any]) -> str:
    value = data.get("Key")
    return str(value).strip() if value is not None else ""


def _card_status(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 8:
        return value
    if isinstance(value, str) and re.fullmatch("[0-8]", value):
        return int(value)
    return None


def _validate_card(data: dict[str, Any]) -> None:
    if _card_status(data.get("Status")) is None:
        raise WriteBlockedError("CardOneSave Status must be a single digit from 0 to 8")
    items = data.get("Items")
    if not isinstance(items, list):
        raise WriteBlockedError("CardOneSave Items must be a list")
    for index, row in enumerate(items):
        if not isinstance(row, dict):
            raise WriteBlockedError(f"Items[{index}] must be an object")
        invalid = set(dump.CARD_ONE_FIELDS) - row.keys()
        invalid.update(k for k in ("ready", "dl") if not isinstance(row.get(k), bool))
        invalid.update(k for k in ("hours", "normTime") if type(row.get(k)) not in (int, float))
        if invalid:
            raise WriteBlockedError(f"Items[{index}] missing or invalid fields: {', '.join(sorted(invalid))}")


def _card_rows(card: dict[str, Any], data: dict[str, Any]) -> list[dict[str, Any]] | None:
    status = str(_card_status(data.get("Status")))
    if status not in card["present_statuses"] or card.get("unclassified_rows", {}).get(status, 0):
        return None  # An unobserved or partly unclassified table is not an empty one.
    return card["tables"].get(status, {}).get(_key(data), [])


def _identities(rows: list[dict[str, Any]]) -> Counter:
    return Counter(tuple(str(row.get(k, "")) for k in ("title", "dt", "group")) for row in rows)


def _check_card(card: dict[str, Any], data: dict[str, Any], route: str, allow_delete: bool) -> bool:
    """Check course binding before any override. Return whether the baseline is known."""
    key = _key(data)
    bound = (
        key in card["remarks"]
        or any(c["vl"] == key for c in card["courses"])
        or any(key in table for table in card["tables"].values())
    )
    if not bound:
        raise WriteBlockedError("CardOne course Key not found for selected staff")
    if route == _CARD_REMARK:
        return key in card["remarks"]
    existing = _card_rows(card, data)
    if existing is None:
        if not allow_delete:
            raise WriteBlockedError("CardOne table missing or contains unclassified rows; check --allow-cardone-delete")
        return False
    if not allow_delete:
        items = data["Items"]
        missing = _identities(existing) - _identities(items)
        if len(items) < len(existing) or missing:
            raise WriteBlockedError(
                f"CardOneSave {len(existing)} -> {len(items)} rows; missing rows: {dict(missing)} "
                "(requires --allow-cardone-delete)"
            )
    return True


def _card_diff(route: str, data: dict[str, Any], after: dict[str, Any], before: dict[str, Any] | None) -> dict | None:
    key = _key(data)
    if not key:
        return None
    diff = {"key": key, "baseline_available": before is not None}
    if route == _CARD_REMARK:
        remark = after["remarks"].get(key)
        diff.update(module="card_one_remark", remark_after=remark)
        if before is not None:
            old = before["remarks"][key]
            diff.update(remark_before=old, changed=old != remark)
        return diff
    rows = _card_rows(after, data)
    if rows is None:
        return None
    diff.update(module="card_one", status=_card_status(data.get("Status")), rows_after=len(rows))
    if before is not None:
        count = len(before["tables"].get(str(diff["status"]), {}).get(key, []))
        diff.update(rows_before=count, delta=len(rows) - count)
    return diff


def _validate_dates(data: dict[str, Any]) -> None:
    for field in ("DtStart", "DtEnd"):
        value = data.get(field)
        if value is None or not str(value).strip():
            continue
        text = str(value)
        try:
            if not re.fullmatch(r"\d{2}-\d{2}-\d{4}", text):
                raise ValueError
            datetime.strptime(text, "%d-%m-%Y")
        except ValueError as exc:
            raise WriteBlockedError(f"Invalid {field}: expected a calendar date in dd-mm-yyyy format") from exc


def _keyed_plan_edit(op: str, data: dict[str, Any]) -> bool:
    if op == "savetable":
        oper = str(data.get("Oper", "")).strip().lower()
        return oper != "add" and bool(oper or _key(data))
    return op in _REPORTS or op in _YEAR_EDITS or op == "mainsave"


def _plan_rows(plan: dict[str, Any], table: str) -> list[dict[str, Any]]:
    return plan[table] if table in _VARIABLE_TABLES else plan[table]["rows"]


def _plan_counts(plan: dict[str, Any]) -> dict[str, int]:
    return {name: len(_plan_rows(plan, name)) for name in (*_SEMESTERS, "tbl_20", *_VARIABLE_TABLES)}


def _plan_target(plan: dict[str, Any], op: str, data: dict[str, Any]) -> tuple[str | None, dict | None]:
    """Use the same unique selector for binding before the write and verifying after it."""
    key = _key(data)
    if op == "mainsaveresult_b":
        selector = str(data.get("Semestr", "")).strip()
        if selector not in ("0", "1"):
            return None, None
        semester = int(selector)
        table = _SEMESTERS[semester]
        cells = [c for c in plan[table]["report_targets"] if c["semestr"] == semester and c["key"] == key]
        return table, cells[0] if len(cells) == 1 else None
    if op == "savetable":
        table = f"tbl_{data.get('Table')}"
        tables = (table,) if table in _VARIABLE_TABLES else ()
    elif op in _YEAR_EDITS:
        tables = ("tbl_20",)
    else:
        # The portal sends Semestr=0 even for a spring Result_A. Only Key identifies the row.
        tables = _SEMESTERS
    attr = "vl" if op in _YEAR_EDITS else "Key"
    matches = [(t, r) for t in tables for r in _plan_rows(plan, t) if r[attr] == key]
    return matches[0] if len(matches) == 1 else (None, None)


def _check_plan(plan: dict[str, Any], data: dict[str, Any], op: str, allow_locked: bool) -> bool:
    if _keyed_plan_edit(op, data) and _plan_target(plan, op, data)[1] is None:
        raise WriteBlockedError("PersonalPlan target Key missing, foreign or ambiguous for selected staff/table")
    status = plan["status_plan"]
    allowed = (2, 6) if op in _REPORTS else (0, 3)
    if status not in allowed and not allow_locked:
        raise WriteBlockedError(f"StatusPlan={status} unavailable or locked; expected {allowed} (see --allow-locked-plan)")
    return status is not None


def _number(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value).replace(",", "."))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _observed_fields(name: str, cells: list[dict], row: dict) -> set[str]:
    """The structured dump fills absent columns with 0/''. Never certify those defaults."""
    if name in _VARIABLE_TABLES:
        return set(("Text", "DtStart", "DtEnd")[:len(cells)])
    columns = {token: cell for cell in cells for token in cell["class"].split()}
    present = {
        k for k, cell in columns.items()
        if not isinstance(row.get(k), (int, float)) or _number(cell["text"]) is not None
    }
    present.update(k + "Text" for k in ("Faculty", "Spec", "FormEducation") if k in columns)
    if "zone-result" in columns:
        present.add("Result")
    if name in _SEMESTERS:
        present.update(("DispText", "FacultyText")[:len(cells)])
        if len(cells) > 4:
            present.add("SpecText")
    elif cells:
        present.add("Label")
    return present


def _observed_target(parsed: dict, op: str, data: dict) -> tuple[str | None, dict | None]:
    name, row = _plan_target(parsed["personal_plan"], op, data)
    if name is None or row is None or op == "mainsaveresult_b":
        return name, row
    attr = "vl" if name == "tbl_20" else "key"
    table_id = name.replace("_", "-")
    key = _key(data)
    cells = next((
        r["cells"] for table in parsed["tables"] if table["id"] == table_id
        for r in table["rows"] if r[attr] == key
    ), [])
    present = _observed_fields(name, cells, row)
    return name, {k: v if k in present else None for k, v in row.items()}


def _requested_fields(op: str, data: dict[str, Any], row: dict) -> dict:
    if op in _REPORTS:
        submitted = "ValueResult" if op == "mainsaveallresult" else "Result"
        observed = "value" if op == "mainsaveresult_b" else submitted
        return {observed: data[submitted]} if submitted in data else {}
    return {k: v for k, v in data.items() if k in row and k not in ("Key", "vl")}


def _matches(field: str, observed: Any, requested: Any) -> bool | None:
    if observed is None or requested is None:
        return None
    if isinstance(observed, (int, float)) or field in ("Result", "value", "Curs", "FormEducation"):
        actual, expected = _number(observed), _number(requested)
        return actual == expected if actual is not None and expected is not None else None
    return str(observed) == str(requested)


def _plan_edit_diff(op: str, data: dict, after: dict, before: dict | None) -> dict:
    table, row = _observed_target(after, op, data)
    diff = {"target_key": _key(data), "matched": None}
    if table in _SEMESTERS and op in ("mainsaveresult_a", "mainsaveresult_b"):
        diff["semestr"] = _SEMESTERS.index(table)
    if before is not None:
        diff["changed_fields"] = {}
    if row is None:
        return diff
    fields = _requested_fields(op, data, row)
    matches = [_matches(k, row.get(k), v) for k, v in fields.items()]
    if False in matches:
        diff["matched"] = False
    elif matches and all(matches):
        diff["matched"] = True
    if before is not None:
        _, old = _observed_target(before, op, data)
        if old is None:
            return diff
        diff["changed_fields"] = {
            k: {"before": old[k], "after": row[k]} for k in fields
            if old.get(k) is not None and row.get(k) is not None and old[k] != row[k]
        }
    return diff


def _plan_diff(op: str, data: dict, after: dict, before: dict | None) -> dict:
    plan = after["personal_plan"]
    counts = _plan_counts(plan)
    diff = {
        "module": "personal_plan", "status_plan": plan["status_plan"],
        "row_counts": counts, "baseline_available": before is not None,
    }
    if before is not None:
        previous = before["personal_plan"]
        diff["status_plan_before"] = previous["status_plan"]
        diff["row_deltas"] = {k: counts[k] - n for k, n in _plan_counts(previous).items()}
    if _keyed_plan_edit(op, data) and not (op == "savetable" and data.get("Oper") == "del"):
        diff.update(_plan_edit_diff(op, data, after, before))
    return diff


def _rating_diff(route: str, data: dict, rating: dict) -> dict:
    diff = {k: rating[k] for k in ("grand_total", "rate_uch_year", "section_totals")}
    diff.update(module="rating", locked_sections=[s["b"] for s in rating["sections"] if s["locked"]])
    if route == "ratingpts/datainputsave" and (key := _key(data)):
        for section in rating["sections"]:
            for item in section["items"]:
                if item["key"] == key:
                    diff.update(key=key, value_after=item["value"], anno_after=item["anno"])
                    return diff
    return diff


@dataclass
class _WriteTarget:
    """Bind both GETs to one path and retain staff evidence even if the baseline is unavailable."""

    route: str
    path: str
    payload: Any
    expected_staff: str | None = None
    before: dict | None = None

    @property
    def data(self) -> dict[str, Any]:
        return self.payload if isinstance(self.payload, dict) else {}

    @property
    def module(self) -> str | None:
        if self.route in (_CARD_SAVE, _CARD_REMARK):
            return "card_one"
        if self.route.startswith(_PLAN):
            return "personal_plan"
        if self.route.startswith("ratingpts/"):
            return "rating"
        return None

    def _validate(self, allow_head_section: bool) -> None:
        if self.route == "ratingpts/datainputstatus":
            if not isinstance(self.payload, dict):
                raise WriteBlockedError("DataInputStatus requires a JSON object")
            if str(self.data.get("table", "")).strip() == "3" and not allow_head_section:
                raise WriteBlockedError("Section 3 is department-head-only (requires --allow-head-section)")
        if self.module == "card_one" and not _key(self.data):
            raise WriteBlockedError("CardOne requires a JSON object with a non-empty Key")
        if self.route == _CARD_SAVE:
            _validate_card(self.data)
        if self.route == _PLAN + "savetable":
            _validate_dates(self.data)

    def check(
        self, client: BsuHttpClient, *, allow_cardone_delete: bool, allow_head_section: bool, allow_locked_plan: bool,
    ) -> None:
        self._validate(allow_head_section)
        module = self.module
        if module not in ("card_one", "personal_plan") or self.route.startswith(_PLAN + "changestatus/"):
            return
        self.path = _checked_path(normalize_action(self.path))
        expected = default_verify_path(self.route)
        match = re.fullmatch(rf"{expected}(?:/([^/]+))?", self.path)
        if not match:
            raise WriteBlockedError(f"--verify-get must target {expected} or {expected}/<staff_id>")
        parsed = dump.parse_html(client.get(self.path)["body"])
        page = parsed[module]
        if page is None:
            raise WriteBlockedError(f"Cannot verify {module}: module missing from pre-flight page")
        self.expected_staff = match[1] or page["id_emp_staff"]
        if self.expected_staff != page["id_emp_staff"]:
            raise WriteBlockedError("Selected staff does not match --verify-get staff_id")
        if module == "card_one":
            available = _check_card(page, self.data, self.route, allow_cardone_delete)
        else:
            available = _check_plan(page, self.data, self.route.removeprefix(_PLAN), allow_locked_plan)
        if available:
            self.before = parsed

    def add_readback(self, result: dict, html: str) -> None:
        result["readback_diff"] = None
        module = self.module
        if module is None:
            return
        after = dump.parse_html(html)
        page = after[module]
        if page is None:
            return
        if self.expected_staff is not None and page["id_emp_staff"] != self.expected_staff:
            result["readback_staff_mismatch"] = True
            return
        if module == "card_one":
            before = self.before[module] if self.before is not None else None
            result["readback_diff"] = _card_diff(self.route, self.data, page, before)
        elif module == "personal_plan":
            result["readback_diff"] = _plan_diff(self.route.removeprefix(_PLAN), self.data, after, self.before)
        else:
            result["readback_diff"] = _rating_diff(self.route, self.data, page)


def _append_audit(entry: dict[str, Any]) -> None:
    target = state_dir() / "audit.jsonl"
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.chmod(target, 0o600)


_AUTH_EXPIRED_PATHS = ("/Login", "/ErrorAccess", "/TimeOut")


def _is_auth_expired_path(path: str) -> bool:
    clean = path.rstrip("/")
    return any(clean == p or clean.startswith(p + "/") for p in _AUTH_EXPIRED_PATHS)


class BsuHttpClient:
    def __init__(self, cookie_file: Path | None = None, base_url: str | None = None, timeout: int = 20):
        self.cookie_file = cookie_file or cookies_path()
        resolved_base = resolve_base_url() if base_url is None else base_url
        self.base_url = resolved_base.rstrip("/")
        self.timeout = timeout
        self.jar = load_cookie_jar(self.cookie_file, default_base_url=self.base_url)
        handlers: list[Any] = []
        if os.environ.get("BSU_USE_PROXY") != "1":
            handlers.append(urllib.request.ProxyHandler({}))
        handlers.append(urllib.request.HTTPCookieProcessor(self.jar))
        self.opener = urllib.request.build_opener(*handlers)

    def _persist_cookies(self) -> None:
        if len(self.jar):
            save_cookies(jar_to_list(self.jar), self.cookie_file)

    def get(self, path: str) -> dict[str, Any]:
        url = f"{self.base_url}/{normalize_action(path)}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with self.opener.open(req, timeout=self.timeout) as resp:
            raw = resp.read()
            final_path = urlsplit(resp.geturl()).path
            if _is_auth_expired_path(final_path):
                raise AuthExpiredError(f"Session expired (redirected to {final_path}). Run bsu-auth.")
            self._persist_cookies()
            text = raw.decode("utf-8", errors="replace")
            return {
                "status": resp.status,
                "url": resp.geturl(),
                "path": final_path,
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "body": text,
            }

    def post(
        self,
        action: str,
        payload: Any | None = None,
        *,
        apply: bool = False,
        verify_get: str | None = None,
        preflight: bool = False,
        allow_cardone_delete: bool = False,
        allow_head_section: bool = False,
        allow_locked_plan: bool = False,
    ) -> dict[str, Any]:
        norm = normalize_action(action)
        mutating = not is_readonly_post(norm)
        if mutating and not apply:
            raise WriteBlockedError(
                f"Blocked mutating POST '/{norm}' without --apply. Preview first and pass --apply after confirmation."
            )
        if mutating:
            route = guard_action_path(norm) if preflight else norm.strip("/").lower()
            path = default_verify_path(norm) if verify_get is None or (not preflight and not verify_get) else verify_get
            target = _WriteTarget(route, path, payload)
            if preflight:
                target.check(
                    self, allow_cardone_delete=allow_cardone_delete, allow_head_section=allow_head_section,
                    allow_locked_plan=allow_locked_plan,
                )
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/{norm}",
            data=body,
            method="POST",
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json; charset=utf-8",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{self.base_url}/PersonalCabinet",
            },
        )
        with self.opener.open(req, timeout=self.timeout) as resp:
            final_path = urlsplit(resp.geturl()).path
            if _is_auth_expired_path(final_path):
                raise AuthExpiredError(f"Session expired (redirected to {final_path}). Run bsu-auth.")
            raw = resp.read().decode("utf-8", errors="replace").strip()
            self._persist_cookies()
        parsed: Any = json.loads(raw) if raw else None
        if parsed == "NotAuthorize":
            raise AuthExpiredError("Session expired (NotAuthorize). Run bsu-auth.")
        result: dict[str, Any] = {"action": norm, "mutating": mutating, "response": parsed}
        if mutating:
            readback = self.get(target.path)
            result["verify_get"] = {k: readback[k] for k in ("status", "path", "bytes", "sha256")}
            _append_audit(
                {
                    "ts": int(time.time()),
                    "action": norm,
                    "payload": payload,
                    "response_status": parsed.get("Status") if isinstance(parsed, dict) else type(parsed).__name__,
                    "verify_get": result["verify_get"],
                }
            )
            target.add_readback(result, readback["body"])
        return result


def _load_payload(data: str | None, data_file: str | None) -> Any | None:
    if data_file:
        text = read_stdin_utf8() if data_file == "-" else Path(data_file).read_text(encoding="utf-8")
        return json.loads(text)
    if data is not None:
        return json.loads(data)
    return None


def main(argv: list[str] | None = None) -> int:
    configure_cli_output()
    p = argparse.ArgumentParser(prog="bsu-http", description="Authenticated HTTP/JSON client for BSU cabinet")
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get", help="HTTP GET path (read-only)")
    g.add_argument("path")
    g.add_argument("--out", help="Write raw response body to file instead of stdout")
    g.add_argument("--meta", action="store_true", help="Print JSON metadata instead of raw body")

    po = sub.add_parser("post", help="HTTP POST JSON to cabinet endpoint")
    po.add_argument("action", help="Endpoint path, e.g. Teacher/PersonalPlanSaveTable")
    po.add_argument("--data", help="JSON payload string")
    po.add_argument("--data-file", help="Path to JSON payload file (or '-' for stdin)")
    po.add_argument("--apply", action="store_true", help="Allow mutating POST (required for writes)")
    po.add_argument("--verify-get", help="Module path for pre-flight and mandatory read-back, optionally with staff ID")
    po.add_argument("--allow-cardone-delete", action="store_true", help="Allow row loss or unknown CardOne table state")
    po.add_argument("--allow-head-section", action="store_true", help="Allow RatingPTS section 3 status changes")
    po.add_argument("--allow-locked-plan", action="store_true", help="Allow locked or unknown PersonalPlan status")
    po.add_argument("--no-preflight", action="store_true", help="Skip pre-flight checks, not --apply or read-back")
    args = p.parse_args(argv)

    client = BsuHttpClient()
    try:
        if args.cmd == "get":
            res = client.get(args.path)
            if args.out:
                Path(args.out).write_text(res["body"], encoding="utf-8")
                print(json.dumps({k: res[k] for k in ("status", "path", "bytes", "sha256")}, ensure_ascii=False))
            elif args.meta:
                print(json.dumps({k: res[k] for k in ("status", "url", "path", "bytes", "sha256")}, ensure_ascii=False))
            else:
                sys.stdout.write(res["body"])
            return 0
        if args.cmd == "post":
            try:
                payload = _load_payload(args.data, args.data_file)
            except (UnicodeDecodeError, json.JSONDecodeError):
                print(json.dumps({"blocked": True, "error": "Expected UTF-8 JSON payload"}), file=sys.stderr)
                return 2
            res = client.post(
                args.action, payload, apply=args.apply, verify_get=args.verify_get, preflight=not args.no_preflight,
                allow_cardone_delete=args.allow_cardone_delete, allow_head_section=args.allow_head_section,
                allow_locked_plan=args.allow_locked_plan,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except WriteBlockedError as exc:
        print(json.dumps({"blocked": True, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except AuthExpiredError as exc:
        print(json.dumps({"auth_expired": True, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 3
    except urllib.error.HTTPError as exc:
        print(json.dumps({"http_error": exc.code, "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
