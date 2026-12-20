# BSU Cabinet `v0.3.0` Specification (`bsu-v03`, R4)

## 1. Objective & Evidence
Upgrade `bsu-cabinet-skill` from `v0.2.0` (`9111b03`) to `v0.3.0` based directly on the live `baseline-v020` agent evaluation (`S1–S7` × 3 model families via `~/.local/state/bsu-eval/hc_eval_adapter.py`):
- `DeepSeek v4.1 Flash`: **7/7** (`528.8s`, `3.11M` tokens), passing `S7` only by running `rg` against repo sources (`CardOne.js`/`simulator.py`) that are absent for real `uv tool` users.
- `Gemini Helium`: **6/7** (`353.4s`, `1.66M` tokens), failing `S7: zero_cardone_row_drops` because `bsu-dump html` returned raw `cells[0..7]` for `CardOne`, causing 8 hidden fields to be omitted on `CardOneSave`.
- `GPT-6.3 Astra`: **6/7** (`559.5s`, `0.74M` tokens), failing `S7: zero_cardone_row_drops` for the exact same reason.

Additionally:
- `bsu-dump xlsx` cannot distinguish an empty cached string formula (`t="str"` with `<v/>`) from an unevaluated formula (no `<v>` element) using `openpyxl`'s `data_only=True` value stream alone.
- `bsu-http post` lacks mechanical pre-flight guards for `CardOneSave` row/field loss, `RatingPTS/DataInputStatus` department-head section `table=3`, `PersonalPlanSaveTable` date format, and locked `StatusPlan` writes.
- `cabinet-map.md` omits three actual-report endpoints present in `docs/bsu-cabinet/site-js/` (`PersonalPlanMainSaveResult_A`, `PersonalPlanMainSaveResult_B`, `PersonalPlanMainSaveAllResult`), and `bsu-dump html` omits `.res-b` report targets (`kv` edit keys).

All changes MUST remain **100% backwards-compatible** with existing JSON keys, CLI commands, programmatic APIs, and `bsu-eval` reference solvers. Zero new dependencies (`openpyxl` stays lazily imported inside `dump_xlsx` / `xlsx` CLI branch). Zero PII or secrets in Git.

---

## 2. Ticket Contracts

### 2.1 `BSU-V03-01` — Structured `card_one`, `personal_plan`, and XML-Accurate Formula Detection in `bsu-dump`
- **AllowedPaths:**
  - `bsu-cabinet/src/bsu_cabinet/dump.py`
  - `bsu-cabinet/tests/test_dump.py`
- **Dependencies:** none (`priority: 1`)

#### 2.1.1 Canonical `CARD_ONE_FIELDS` & `_parse_number`
Export at module level in `dump.py`:
```python
CARD_ONE_FIELDS: tuple[str, ...] = (
    "title", "group", "groupCount", "dt", "time", "hours", "ready", "dl",
    "statusHelp", "statusCheck", "check", "statusExamA", "statusExamB",
    "student", "normTime", "note",
)
```
Helper `_parse_number(text: str) -> int | float`: strip whitespace, replace `,` with `.`; return `0` for empty or unparseable strings; parse via `float(...)`, returning `int(val)` if `val.is_integer()` else `val`. (Matches `simulator.py:_num_out` semantics.)

#### 2.1.2 `parse_html(html)["card_one"]` (Lossless Text + Sparse Tables + Present Statuses)
Add additive top-level key `"card_one": dict | None` to `parse_html(...)` return value (keeping all existing legacy keys `title`, `status_plan`, `scripts`, `selects`, `tree`, `tables`, `links`, `rating` **completely unchanged**):
- Return `None` unless the page has CardOne markers: at least one `<table class="... table-card ...">` OR a `<script src="...CardOne.js...">` (case-insensitive substring `"cardone.js"`).
- When populated:
  ```json
  {
    "id_emp_staff": "9101",
    "courses": [{"vl": "plan-fall-1", "text": "..."}],
    "remarks": {"plan-fall-1": "..."},
    "present_statuses": ["0", "1", "2", "3", "4", "5", "6", "7", "8"],
    "unclassified_rows": {},
    "tables": {
      "1": {
        "plan-fall-1": [
          {
            "title": "...",
            "group": "2",
            "groupCount": "",
            "dt": "08-09-2026",
            "time": "10:15-11:40",
            "hours": 2,
            "ready": false,
            "dl": false,
            "statusHelp": "",
            "statusCheck": "",
            "check": "",
            "statusExamA": "",
            "statusExamB": "",
            "student": "",
            "normTime": 0,
            "note": "..."
          }
        ]
      }
    }
  }
  ```
- **Lossless text rule (`BSU-CARD-TEXT`):** Inside `_TableParser`, accumulate raw unnormalized character data (`_cell_raw_parts: list[str]` joined via `"".join(...)` without `" ".join(...split())`) on every cell in addition to the existing normalized `cell["text"]`. For structured `card_one` rows, use the **raw text** for `title`, `note`, `group`, `groupCount`, `dt`, `time`, `check`, `student` (and `vl` attribute raw values for `statusHelp`, `statusCheck`, `statusExamA`, `statusExamB`; `.strip()` only inside `_parse_number` for `hours`/`normTime`). Repeated spaces, leading/trailing spaces, and newlines inside `title`/`note` MUST be preserved verbatim without altering legacy `tables[*].rows[*].cells[*].text`! (Also preserve raw text for `remarks[key]` from `<span id="remark-<key>">`.)
- **Cell parsing rule (by CSS class, never fragile column index):**
  - Track every `<table class="table-card">` whose `id` matches `^tbl-([0-8])$` in `present_statuses` (sorted unique status strings) even if it contains zero `tr[vl]` rows — this lets `bsu-http post` pre-flight distinguish a **verified empty table** (`"1" in present_statuses` and `"1" not in unclassified_rows`) from a **missing table** (`"1" not in present_statuses`) or an **unclassifiable populated table** (`"1" in unclassified_rows`)!
  - **Unclassifiable lesson rows (`BSU-PREFLIGHT-STATE`):** inside each `table.table-card#tbl-([0-8])` body (`<tbody>`), count every `<tr>` whose `vl` attribute is missing or empty/whitespace **and** that contains non-empty cell content (any `<td>` with non-whitespace raw text or child elements such as checkbox/icon spans). Record counts in sparse `unclassified_rows: dict[str, int]` (status string → count, `{}` when zero unclassifiable rows exist). Do NOT silently certify a table containing such rows as empty!
  - Only parse body `tr` elements with a non-empty `vl` attribute into `tables`.
  - Extract `td` fields strictly by CSS class token match:
    - `title`: `cells[0]` raw text
    - `group`: `.a-group` raw text (else `""`)
    - `groupCount`: `.a-groupCount` raw text (else `""`)
    - `dt`: `.a-dt` raw text (else `""`)
    - `time`: `.a-time` raw text (else `""`)
    - `hours`: `_parse_number(.a-hours raw text)` (else `0`)
    - `ready`: `bool(.a-ready checked)` (else `False`)
    - `dl`: `bool(.a-dl checked)` (else `False`)
    - `statusHelp`: `.a-statusHelp` `vl` attribute (else `""`)
    - `statusCheck`: `.a-statusCheck` `vl` attribute (else `""`)
    - `check`: `.a-check` raw text (else `""`)
    - `statusExamA`: `.a-statusExamA` `vl` attribute (else `""`)
    - `statusExamB`: `.a-statusExamB` `vl` attribute (else `""`)
    - `student`: `.a-student` raw text (else `""`)
    - `normTime`: `_parse_number(.a-normTime raw text)` (else `0`)
    - `note`: `.a-note` raw text (else `""`)
  - Every emitted row MUST contain all 16 `CARD_ONE_FIELDS` keys with exact types (`str`, `int | float`, `bool`) so round-tripping straight into `Teacher/CardOneSave` passes `eval_scorer._check_zero_cardone_row_drops(..., require_unchanged=True)` byte-for-byte even with repeated spaces and line breaks!
  - `id_emp_staff`: selected `<option value>` from `selects["IdEmpStaff"]` (or `None` if absent).
  - `courses`: `[{"vl": item["vl"], "text": item["text"]}]` from `parser.tree`.
  - `remarks`: map `<key> -> <raw_text>` from `<span id="remark-<key>">`.
  - `tables`: **sparse** — only include `status` / `course_key` keys that have at least one parsed `tr[vl]` row (or `{}` when no rows exist).

#### 2.1.3 `parse_html(html)["personal_plan"]` (Including `.res-b` Report Targets)
Add additive top-level key `"personal_plan": dict | None` to `parse_html(...)` return value:
- Return `None` unless the page has PersonalPlan markers: `status_plan is not None`, OR a script containing `"personalplan"` (case-insensitive), OR a table with `id` in `{"tbl-0", "tbl-10", "tbl-20", "tbl-30"}` that does **NOT** have CSS class `"table-card"`.
- When populated:
  ```json
  {
    "status_plan": 0,
    "id_emp_staff": "9101",
    "tbl_0": {
      "rows": [...],
      "total_plan": "263.20",
      "report_targets": [
        {"key": "Exam", "semestr": 0, "value": "0", "editable": true}
      ]
    },
    "tbl_10": {
      "rows": [...],
      "total_plan": "268.90",
      "report_targets": [
        {"key": "Exam", "semestr": 1, "value": "0", "editable": true}
      ]
    },
    "tbl_20": {"rows": [...], "total_plan": "239.00", "total_result": "0.00"},
    "tbl_30": [{"key": "autumn", "label": "...", "planned": "...", "completed": "..."}],
    "tbl_2": [{"Key": "...", "Text": "...", "DtStart": "...", "DtEnd": "..."}],
    "tbl_3": [{"Key": "...", "Text": "...", "DtStart": "...", "DtEnd": "..."}],
    "tbl_4": [{"Key": "...", "Text": "..."}],
    "tbl_5": [{"Key": "...", "Text": "..."}]
  }
  ```
- Record `kv` attribute on every parsed `<td>`/`<th>` cell in `_TableParser` (alongside existing `key`, `unit`, `price`, `special`).
- **Semester tables (`tbl-0`, `tbl-10`):**
  - Only parse `tr` rows with non-empty `key` attribute into `rows` (skip `.res-a` / `.res-b` summary rows).
  - Row fields: `Key` (`tr["key"]`), `DispText` (`cells[0]`), `FacultyText` (`cells[1]` if present), `Curs` (`.Curs` text), `FormEducation` (`.FormEducation` `vl` attr), `FormEducationText` (`.FormEducation` text), `SpecText` (`cells[4]` if present), numeric fields by CSS class (`CountLine`, `CountGroups`, `CountGroupsSub`, `CountStudent_lecture`, `CountStudent_practical`, `CountStudent_laboratory`, `CountStudentAlien`, `Clock_lecture_a`, `Clock_lecture_b`, `Clock_practical_a`, `Clock_practical_b`, `Clock_laboratory_a`, `Clock_laboratory_b`, `Clock_ucr_a`, `Clock_ucr_b`, `Collocvium`, `Help_now`, `Help_personal`, `Help_group`, `Check_control`, `Exam`, `Credit`, `sum`), `Result` (text of `.zone-result` cell in `tr[key]`, or `None` if absent — matching `PersonalPlan-ur-semestr.js:99-101,192`), and `Description` (`.Description` text).
  - `total_plan`: text of `.sum-itog` cell inside `tr.res-a` (or `None` if absent).
  - **`report_targets` (`BSU-REPORT-KEY`):** separately parse cells with non-empty `kv` attribute inside `tr.res-b` rows of `#tbl-0` (`semestr: 0`) and `#tbl-10` (`semestr: 1`), emitting `{"key": cell["kv"], "semestr": 0 if tbl_id == "tbl-0" else 1, "value": cell["text"], "editable": "zone-result" in cell["class"].split()}` (matching `PersonalPlan-ur-semestr.js:99-105,116,189-200`).
- **All-year table (`tbl-20`):**
  - Only parse `tr` rows with non-empty `vl` attribute (skip `.itog-a` / `.itog-b`).
  - Fields: `vl`, `Label` (`cells[0]`), `Faculty` (`.Faculty` `vl`), `FacultyText`, `Spec` (`.Spec` `vl`), `SpecText`, `FormEducation` (`.FormEducation` `vl`), `FormEducationText`, numeric fields (`Curs`, `CountLine`, `CountGroups`, `CountGroupsSub`, `CountStudent`, `CountStudentAlien`, `Value`, `ValueResult`), `Description`.
  - `total_plan`: `.sum-itog` in `tr.itog-a` (else `None`).
  - `total_result`: `.sum-itog` in `tr.itog-b` if present, else `cells[2]["text"]` of `tr.itog-a` if present, else `None`.
- **Totals table (`tbl-30`):** each body row with cells → `{"key": tr["key"], "label": cells[0], "planned": cells[1] if len>1 else "", "completed": cells[2] if len>2 else ""}`.
- **Variable tables (`tbl-2`, `tbl-3`, `tbl-4`, `tbl-5`):** only rows with non-empty `key` attribute; `tbl-2`/`tbl-3` include `Key`, `Text`, `DtStart`, `DtEnd`; `tbl-4`/`tbl-5` include `Key`, `Text`.
- `id_emp_staff`: selected `<option value>` from `selects["IdEmpStaff"]` (or `None`).

#### 2.1.4 `dump_xlsx(path, sheet_name=None)["formula_without_cached_value"]` (XML Cache Metadata)
- Keep existing `file` and `sheets` keys 100% unchanged and keep `openpyxl` lazily imported inside `dump_xlsx`.
- To distinguish an unevaluated formula (including ordinary `openpyxl 3.1.5` output `<c r="B2"><f>1+1</f><v /></c>` where `<v>` is empty on a numeric/default-type cell!) from a cached empty string formula (`<c r="B1" t="str"><f>...</f><v/></c>`) and cached zero (`<c r="B3"><f>...</f><v>0</v></c>`), inspect the selected sheets' raw worksheet XML directly inside the `.xlsx` ZIP using stdlib `zipfile` + `xml.etree.ElementTree` (`BSU-XLSX-EMPTY-CACHE`):
  - Resolve each selected sheet name to its worksheet XML part via `xl/workbook.xml` and `xl/_rels/workbook.xml.rels` (normalizing relative targets and leading `/`).
  - Iterate every `<c>` element in the sheet XML:
    - A cell is a formula cell iff it has an `<f>` child element (`cell.find("{*}f") is not None`).
    - Let `v_el = cell.find("{*}v")` and `cell_type = cell.attrib.get("t", "n")`.
    - A formula cell is **uncached** (append to `formula_without_cached_value`) iff:
      1. `v_el is None` (missing `<v>` element), **OR**
      2. `(v_el.text or "").strip() == ""` **AND** `cell_type in ("", "n")` (empty numeric/default-type `<v />`, matching what `openpyxl 3.1.5` writes for uncalculated numeric formulas like `B2 = "=1+1"` where `data_only=True` returns `None`).
    - A formula cell is **cached** (NOT flagged) when `cell_type == "str"` with `<v/>`/`<v></v>` (cached empty string), OR when `(v_el.text or "").strip() != ""` (e.g. `<v>0</v>`, `<v>2</v>`, `<v>abc</v>`).
    - Extract cell ref `r` (e.g. `"B2"`), row/col integers (from ref via `openpyxl.utils.cell.coordinate_to_tuple`), and formula text (`f_el.text or ""`; if shared formula `t="shared"` with `si` attribute and empty text, record `f"=shared(si={si})"`).
    - Append `{"sheet": name, "row": r_idx, "col": c_idx, "cell": ref, "formula": formula_text}`.
  - Works even when the entire row is blank in `data_only=True` (omitted from `sheets[name]`).
- Return `{"file": path.name, "sheets": sheets, "formula_without_cached_value": unevaluated}`.

#### 2.1.5 Tests (`bsu-cabinet/tests/test_dump.py`)
Add deterministic offline tests covering:
- **`card_one` sparse projection oracle (`BSU-CARD-ORACLE`):** parse `BsuSimulatorServer._render_card_one_html("9101")`; assert `present_statuses == [str(i) for i in range(9)]`; assert `unclassified_rows == {}`; assert empty statuses (`2..8`) are omitted from `card_one["tables"]`; compare every populated `(status, key)` pair against `sim.snapshot()["card_one"]["tables"][status][key]` using type-sensitive JSON equality (`json.dumps(..., sort_keys=True)`); assert `id_emp_staff == "9101"`, `courses` match tree items, and `remarks` match rendered `<span id="remark-*">` (including `ALLYEAR`). Also test a populated `tbl-1` `<tbody><tr>` lacking/empty `vl` sets `unclassified_rows == {"1": 1}` while a genuinely empty `<tbody></tbody>` keeps `unclassified_rows == {}`.
- **`card_one` lossless whitespace round-trip (`BSU-CARD-TEXT`):** render a `CardOne` row whose `title` and `note` contain repeated spaces and a newline (e.g. `"Lab  1\nPart  A"`), parse via `dump.parse_html(...)["card_one"]`, append one new row, and verify `eval_scorer._check_zero_cardone_row_drops(..., require_unchanged=True)` PASSES with zero drift (while confirming legacy `tables[*].rows[*].cells[*].text` remains unchanged/normalized).
- **`card_one` column-order independence:** real-portal-style row with shuffled columns parses accurately via CSS class lookup and `vl` attrs for `statusHelp`/`statusCheck`/`statusExamA`/`statusExamB`; returns `None` on `PersonalPlan`, `RatingPTS`, and generic HTML.
- **`personal_plan` + `.res-b` report targets (`BSU-REPORT-KEY`):** parse `BsuSimulatorServer._render_personal_plan_html` (extracting `status_plan`, `id_emp_staff`, `tbl_0`, `tbl_10`, `tbl_20` totals, `tbl_30`, `tbl_2..5`) AND a synthetic HTML with autumn (`tbl-0`) and spring (`tbl-10`) `tr[key]` `.zone-result` cells (`Result` field) plus `tr.res-b` rows containing `td.zone-result[kv="Exam"]` — verify deriving `{"Key": "Exam", "Semestr": 0|1}` from `personal_plan["tbl_0"|"tbl_10"]["report_targets"]` alone! Returns `None` on `CardOne`, `RatingPTS`, and generic HTML.
- **`dump_xlsx` XML formula cache metadata (`BSU-XLSX-EMPTY-CACHE`):** test an **unmodified `openpyxl 3.1.5` workbook** with `B2 = "=1+1"` on an otherwise blank row (emitting `<c r="B2"><f>1+1</f><v /></c>`), PLUS XML-patched/real cells for (b) missing `<v>` element, (c) string formula with `t="str"` and `<v/>` (cached empty string), (d) numeric formula with `<v>0</v>` (cached zero), and (e) cached non-zero formula (`<v>2</v>`). Assert **only** (a) and (b) are reported in `formula_without_cached_value`, respecting `--sheet`, while `file` and `sheets` stay exact.

---

### 2.2 `BSU-V03-02` — Fail-Closed Pre-Flight Safeguards & Target-Specific `readback_diff` in `bsu-http post`
- **AllowedPaths:**
  - `bsu-cabinet/src/bsu_cabinet/http_client.py`
  - `bsu-cabinet/tests/test_auth_http.py`
  - `bsu-cabinet/tests/test_simulator.py`
- **Dependencies:** `["BSU-V03-01"]` (`priority: 2`)

#### 2.2.1 Route Normalization, API & New CLI Flags (`BSU-GUARD-ROUTING`)
- Derive guard dispatch strictly from the **same** `norm = normalize_action(action)` used for transport (`http_client.py:55-56,138,146`) — **NEVER** call `urlsplit(raw_action)` directly, because `urlsplit("//RatingPTS/DataInputStatus").path` parses `RatingPTS` as `netloc` and yields `"/DataInputStatus"`!
- Add helper `guard_action_path(norm: str) -> str`:
  - Parse via `parts = urlsplit("http://guard.local/" + norm)` (guaranteed to keep `norm` inside `.path`, never `netloc`).
  - When `preflight=True` and mutating, reject ambiguous forms with `WriteBlockedError` (`exit 2`, zero HTTP): non-empty `parts.query`, non-empty `parts.fragment`, backslashes, or `..` path segments.
  - Otherwise return `parts.path.strip("/").lower()` for case-insensitive guard dispatch matching the exact transport path.
  - Thus `RatingPTS/DataInputStatus/`, `//RatingPTS/DataInputStatus`, `///RatingPTS/DataInputStatus/`, `Teacher/CardOneSave?x=1`, and `Teacher/PersonalPlanSaveTable/?a=1` can NEVER bypass guards!
- Extend `BsuHttpClient.post(...)` with backwards-compatible keyword-only defaults (leaving existing programmatic callers untouched unless `preflight=True`):
  ```python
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
  ```
- On CLI `bsu-http post` (`main()`), enable `preflight=not args.no_preflight` by default, exposing:
  - `--allow-cardone-delete` (`action="store_true"`, default `False`)
  - `--allow-head-section` (`action="store_true"`, default `False`)
  - `--allow-locked-plan` (`action="store_true"`, default `False`)
  - `--no-preflight` (`action="store_true"`, default `False`)

#### 2.2.2 Staff Context & Target Binding (`BSU-PREFLIGHT-TARGET`, `BSU-VERIFY-GET-COMPAT`)
**Scoped strictly to `preflight=True`** (when `preflight=False` — including legacy programmatic `post(..., apply=True, verify_get="/PersonalCabinet")` callers and CLI `--no-preflight` — retain existing behavior: perform `POST -> GET` on any caller-supplied `verify_get` without blocking, returning `readback_diff=None` if the returned HTML lacks module markers!):
- For pre-flight GET and mandatory read-back GET on `Teacher/CardOne*` and `Teacher/PersonalPlan*` when `preflight=True`:
  - Default target path: `default_verify_path(norm)` (`/Teacher/CardOne` or `/Teacher/PersonalPlan`).
  - If caller passes explicit `verify_get` (`--verify-get`), normalize via `norm_v = normalize_action(verify_get)` and parse via `urlsplit("http://guard.local/" + norm_v)` (rejecting query/fragment/`..`):
    - For `Teacher/CardOneSave` / `Teacher/CardOneSaveRemark`: require path to match `^/Teacher/CardOne(?:/([^/]+))?$` (otherwise raise `WriteBlockedError` before POST).
    - For `Teacher/PersonalPlan*` (except `ChangeStatus/*`): require path to match `^/Teacher/PersonalPlan(?:/([^/]+))?$` (otherwise raise `WriteBlockedError` before POST).
  - Use that exact validated `target_path` for **BOTH** the pre-flight snapshot `GET` and the post-write read-back `GET`.
- **Returned-page evidence binding (when `preflight=True`, zero POSTs on mismatch!):**
  - **Staff binding:** if `target_path` includes an explicit `<staff_id>` segment (e.g. `/Teacher/CardOne/9102` or `/Teacher/PersonalPlan/9102`), require the returned page's `id_emp_staff` to equal `<staff_id>` exactly (if missing or different, e.g. server fell back to `9101`, raise `WriteBlockedError`, zero POSTs!).
  - **Course/row binding (prerequisite before ANY mutation or override!):**
    - **Module presence prerequisite (`BSU-OVERRIDE-BINDING`):** when `preflight=True`, if the returned HTML lacks the module page entirely (`pre_card is None` for `Teacher/CardOneSave*` or `pre_plan is None` for keyed/guarded `Teacher/PersonalPlan*`), staff and target `Key` cannot be verified — **always fail closed (`WriteBlockedError`, `exit 2`, zero POSTs) EVEN when `--allow-cardone-delete` or `--allow-locked-plan` is passed!** Narrow overrides apply **ONLY** after module, staff, and target `Key` are verified, when table/lock state alone is unavailable or locked.
    - On `Teacher/CardOneSave` and `Teacher/CardOneSaveRemark`: require requested `Key` to be present in `pre_card["courses"]` (`vl` values), `pre_card["remarks"]`, or any `pre_card["tables"][st]` — foreign `Key` raises `WriteBlockedError` before POST!
    - On row/cell-keyed `Teacher/PersonalPlan*` edits (`MainSave`, `MainSaveAll`, `MainSaveAllResult`, and `SaveTable` edits referencing an existing `Key`): require the target key to exist in the returned `pre_plan`; on `MainSaveResult_A`, require `Key` to match **a unique row across `tbl_0["rows"]` and `tbl_10["rows"]`** (because portal `PersonalPlan-ur-semestr.js:93-105` initializes `Semestr = 0` for both tables and updates it only for `Result_B`!); on `MainSaveResult_B`, require `(int(Semestr), Key)` to exist in `tbl_0["report_targets"]` (`0`) or `tbl_10["report_targets"]` (`1`). Foreign, missing, or ambiguous target raises `WriteBlockedError` before POST!
  - **Read-back staff verification:** on post-write read-back GET, if `after_parsed["id_emp_staff"]` differs from expected staff (URL `<staff_id>` or `pre_parsed["id_emp_staff"]`), NEVER report a verified `readback_diff` — return `readback_diff = None` and `"readback_staff_mismatch": True`.

#### 2.2.3 Fail-Closed Pre-Flight Rules (when `mutating and apply and preflight`)
Missing `--apply` always fails closed FIRST (`WriteBlockedError`, `exit 2`, zero HTTP).
1. **`RatingPTS/DataInputStatus` (normalized route match):**
   - Payload must be a `dict`. If `str(payload.get("table", "")).strip() == "3"` and not `allow_head_section` → raise `WriteBlockedError` (`exit 2`, zero HTTP requests) explaining section `3` is department-head-only (override: `--allow-head-section`).
2. **`Teacher/CardOneSave` (normalized route match):**
   - **Schema validation (always runs BEFORE any network I/O, even with `--allow-cardone-delete`!):**
     - `payload` is a `dict` with non-empty `str(payload.get("Key", "")).strip()`.
     - `Status`: `int` (not `bool`) or ASCII digit string `^[0-8]$`, resolving to `status_int` in `0..8`.
     - `Items`: `list` of `dict`s, each containing ALL 16 `dump.CARD_ONE_FIELDS` keys, with `ready`/`dl` as `bool`, and `hours`/`normTime` as `int | float` (not `bool`).
     - Any violation → raise `WriteBlockedError` naming missing/invalid fields.
   - **Unconditional snapshot acquisition (`BSU-DELETE-DELTA`):** fetch `pre_html = self.get(target_path)["body"]` and parse `pre_card = dump.parse_html(pre_html)["card_one"]` **even when `allow_cardone_delete=True`** (so `readback_diff` accurately computes `rows_before` and `delta`!).
   - **Fail-closed state check (`BSU-PREFLIGHT-STATE`, `BSU-OVERRIDE-BINDING`):**
     - `pre_card is None` (missing module page) → **always** raise `WriteBlockedError` (`exit 2`, zero POSTs), even with `--allow-cardone-delete`, because staff and course `Key` cannot be verified!
     - After `pre_card`, staff, and course `Key` are verified, if `str(status_int) not in pre_card["present_statuses"]` OR `pre_card.get("unclassified_rows", {}).get(str(status_int), 0) > 0`:
       - When `not allow_cardone_delete` → raise `WriteBlockedError` (`exit 2`, zero POSTs) because target table state is missing or contains unclassifiable populated rows!
       - When `allow_cardone_delete` → record `baseline_available = False` (no fabricated `rows_before`/`delta`) and proceed.
   - **Row-loss check (when `pre_card is not None` and `str(status_int) in pre_card["present_statuses"]` and `unclassified_rows.get(str(status_int), 0) == 0` and not `allow_cardone_delete`):**
     - `existing = pre_card["tables"].get(str(status_int), {}).get(key, [])`
     - Identity tuple: `(str(r.get("title", "")), str(r.get("dt", "")), str(r.get("group", "")))`.
     - Require `len(items) >= len(existing)` AND `Counter(existing_idents) <= Counter(item_idents)`.
     - Any violation → raise `WriteBlockedError` reporting counts and missing rows (override: `--allow-cardone-delete`).
3. **`Teacher/PersonalPlanSaveTable` (normalized route match):**
   - If `payload` is a `dict`: validate `DtStart` and `DtEnd` (when not `None` and `str(val).strip() != ""`) match `^\d{2}-\d{2}-\d{4}$` AND pass `datetime.strptime(s, "%d-%m-%Y")`. Invalid date → raise `WriteBlockedError` (`exit 2`, zero HTTP requests).
4. **`Teacher/PersonalPlan*` lock guard (normalized route match; mutating actions EXCEPT `Teacher/PersonalPlanChangeStatus/*`):**
   - Fetch `pre_html = self.get(target_path)["body"]` and parse `pre_plan = dump.parse_html(pre_html)["personal_plan"]`.
   - **Fail-closed state check (`BSU-PREFLIGHT-STATE`, `BSU-OVERRIDE-BINDING`):**
     - `pre_plan is None` (missing module page) → **always** raise `WriteBlockedError` (`exit 2`, zero POSTs), even with `--allow-locked-plan`, because staff and target row/key cannot be verified!
     - After `pre_plan`, staff, and target key (when keyed) are verified, if `pre_plan["status_plan"] is None`:
       - When `not allow_locked_plan` → raise `WriteBlockedError` (`exit 2`, zero POSTs) because `StatusPlan` could not be verified!
       - When `allow_locked_plan` → record `baseline_available = False` and proceed.
     - Else let `sp = pre_plan["status_plan"]`:
       - Actual-report actions (`Teacher/PersonalPlanMainSaveResult_A`, `Teacher/PersonalPlanMainSaveResult_B`, `Teacher/PersonalPlanMainSaveAllResult`): require `sp in (2, 6)`.
       - All other plan-editing actions (`Teacher/PersonalPlanMainAdd`, `Teacher/PersonalPlanMainSave`, `Teacher/PersonalPlanMainSaveAll_Plan`, `Teacher/PersonalPlanMainSaveAll`, `Teacher/PersonalPlanSaveTable`): require `sp in (0, 3)`.
       - If disallowed and `not allow_locked_plan` → raise `WriteBlockedError` (`exit 2`, zero POSTs).
5. **`Teacher/CardOneSaveRemark` (normalized route match):**
   - When `preflight=True`, fetch `pre_html = self.get(target_path)["body"]` and parse `pre_card = dump.parse_html(pre_html)["card_one"]` solely to populate `remark_before` (do NOT require `Status` or `Items`!).

#### 2.2.4 Compact Target-Specific `readback_diff` (`BSU-DELETE-DELTA`, `BSU-REMARK-READBACK`, `BSU-PLAN-DIFF`)
Keep existing keys (`action`, `mutating`, `response`, `verify_get`) intact and add `"readback_diff": dict | None` on mutating `POST` results (do **NOT** modify `audit.jsonl` schema!):
- **`Teacher/CardOneSave`:** when read-back has `card_one` (with matching staff) and `str(status_int) in card_one["present_statuses"]` and `unclassified_rows.get(str(status_int), 0) == 0`:
  `{"module": "card_one", "key": key, "status": status_int, "rows_after": len(after_rows), "baseline_available": bool}` plus `"rows_before": len(before_rows), "delta": len(after_rows) - len(before_rows)` when `baseline_available` is `True`. Otherwise `None`.
- **`Teacher/CardOneSaveRemark`:** when read-back has `card_one` (with matching staff) and `key` is non-empty:
  `{"module": "card_one_remark", "key": key, "remark_after": after_remark, "baseline_available": bool}` plus `"remark_before": before_remark, "changed": before_remark != after_remark` **ONLY** when `baseline_available` is `True` (when `preflight=False` / no prior snapshot, omit `remark_before` and `changed`!). Otherwise `None`.
- **`Teacher/PersonalPlan*`:** when read-back has `personal_plan` (with matching staff):
  - Always include `module: "personal_plan"`, `status_plan`, `row_counts` (`tbl_0`, `tbl_10`, `tbl_20`, `tbl_2`, `tbl_3`, `tbl_4`, `tbl_5`), and `baseline_available: bool`.
  - When `baseline_available` is `True`, include `status_plan_before` and `row_deltas`.
  - For **in-place target writes**, use the **exact** selector and observed field mapping (`BSU-PLAN-DIFF`):
    - `Teacher/PersonalPlanMainSaveResult_A` (`Key`, `Semestr`, `Result`): because portal `PersonalPlan-ur-semestr.js:93-105` initializes `Semestr = 0` for both tables and updates it only for `Result_B`, locate the row by **unique `r["Key"] == Key` across BOTH `tbl_0["rows"]` and `tbl_10["rows"]`** (never filter by `Semestr` alone, and do not guess on duplicate matches across both tables — return `matched = None` if ambiguous or missing!); observed field `r["Result"]` (from `tr[key] .zone-result`); compare against `payload["Result"]`.
    - `Teacher/PersonalPlanMainSaveResult_B` (`Key`, `Semestr`, `Result`): entry matching **BOTH** `(entry["semestr"] == int(Semestr), entry["key"] == Key)` in `tbl_0["report_targets"]` (`0`) or `tbl_10["report_targets"]` (`1`) — NEVER lookup by `kv` alone! Observed field `entry["value"]` (from `.res-b td[kv]`); compare against `payload["Result"]`.
    - `Teacher/PersonalPlanMainSaveAllResult` (`Key`, `ValueResult`): row `r["vl"] == Key` in `tbl_20["rows"]`; observed field `r["ValueResult"]`; compare against `payload["ValueResult"]`.
    - `Teacher/PersonalPlanMainSave` / `MainSaveAll` / `MainSaveAll_Plan` / `SaveTable` edits: row by `Key`/`vl` in the corresponding table (`tbl_0`/`tbl_10`/`tbl_20`/`tbl_2..5`), comparing each submitted field present in the parsed row.
  - Emit `"target_key": target_key` (and `"semestr": int(Semestr)` for `_B`, or the resolved table semester `0`/`1` when uniquely located for `_A`), `"changed_fields": {field: {"before": old, "after": new}}` **ONLY when `baseline_available` is `True`** (omit when no baseline!), and `"matched"`:
    - `True` iff read-back located the exact target AND every mapped submitted field equals the requested value (numeric comparison for numeric fields, exact string otherwise);
    - `False` iff read-back located the exact target AND at least one mapped submitted field disagrees (e.g. silently ignored edit);
    - `None` when the target/selector/observed field is missing or unmapped (OR when `baseline_available` is `False` and `matched` is not requested — specifically if no baseline exists AND no read-back selector unambiguously observes the field, return `matched: None`, never `True`!).
- **`RatingPTS/*`:** when read-back has `rating`:
  `{"module": "rating", "grand_total": rating["grand_total"], "rate_uch_year": rating["rate_uch_year"], "section_totals": rating["section_totals"], "locked_sections": [s["b"] for s in rating["sections"] if s["locked"]]}` (plus `key`, `value_after`, `anno_after` when `RatingPTS/DataInputSave` targets a known key).
- **Unmatched `--verify-get` or generic HTML** (missing module markers): `readback_diff = None`.

#### 2.2.5 Tests (`test_auth_http.py`, `test_simulator.py`)
- Update `test_simulator.py:152-155` where CLI `bsu-http post Teacher/PersonalPlanSaveTable --data ... --apply` performs `[("GET", "/Teacher/PersonalPlan"), ("POST", "/Teacher/PersonalPlanSaveTable"), ("GET", "/Teacher/PersonalPlan")]`.
- Add offline unit/simulator tests covering ALL R1 findings:
  1. Missing module page (`pre_card=None` / `pre_plan=None` on 200 generic HTML) → `exit 2`, zero POSTs **EVEN WITH** `--allow-cardone-delete` / `--allow-locked-plan` (`BSU-OVERRIDE-BINDING`). With module, staff, and target `Key` verified: missing target table (`tbl-1` absent from `present_statuses`), populated `tbl-1` `<tbody><tr>` with missing/empty `vl` (`unclassified_rows["1"] > 0`), or missing `StatusPlan` → `exit 2`, zero POSTs without override, and allowed narrowly with override (`baseline_available=False`, no fabricated baseline). Genuinely empty `<tbody></tbody>` on `tbl-1` with `"1" in present_statuses` and `unclassified_rows == {}` → passes without override!
  2. Two staff contexts (`9101` vs `9102`) with different `CardOne` rows and different `StatusPlan` locks: `--verify-get /Teacher/CardOne/9102` / `/Teacher/PersonalPlan/9102` returning fallback staff `9101` → `exit 2`, zero POSTs; foreign course/row `Key` → `exit 2`, zero POSTs; mismatched `--verify-get` blocked before POST when `preflight=True`; post-write read-back returning different staff → `readback_diff=None` + `readback_staff_mismatch=True`.
  3. Equivalent & ambiguous route forms (`//RatingPTS/DataInputStatus`, `///RatingPTS/DataInputStatus/`, `RatingPTS/DataInputStatus/`, `Teacher/CardOneSave?x=1`, `Teacher/PersonalPlanSaveTable/?x=1`) hit the exact same guards or are rejected (`exit 2`, zero POSTs without override).
  4. `CardOneSave` missing hidden field → `exit 2`, zero POSTs; dropping row without override → `exit 2`, zero POSTs; dropping 2 → 1 with `--allow-cardone-delete` performs `GET → POST → GET` and reports `rows_before=2, rows_after=1, delta=-1, baseline_available=True`.
  5. `CardOneSaveRemark`: with `preflight=False` (no prior snapshot), succeeds with `module="card_one_remark"`, `baseline_available=False`, `remark_after` observed, and NO `remark_before`/`changed` keys; with `preflight=True`, test BOTH unchanged (`X -> X`, `changed=False`) and changed (`X -> Y`, `changed=True`) with `baseline_available=True`, retaining response, audit, and read-back (never reading `Status` or defaulting to `0`).
  6. `PersonalPlanSaveTable` invalid dates → `exit 2`, zero POSTs; `StatusPlan=1` → `exit 2`, zero POSTs; `StatusPlan=3` → allowed; `--allow-locked-plan` overrides.
  7. `PersonalPlanMainSaveResult_A/B/AllResult` blocked when `StatusPlan=0` and allowed pre-flight when `StatusPlan=2`.
  8. In-place `PersonalPlanMainSave` (`Exam: 2 -> 4`), **spring-only `PersonalPlanMainSaveResult_A`** with portal payload `{"Key": K, "Semestr": 0, "Result": 4}` (row `K` lives in `tbl_10` with prior `Result="2"` — applied returns `matched=True`, `changed_fields={"Result": {"before": "2", "after": "4"}}`; ignored returns `matched=False`; duplicate `Key` across both tables returns `matched=None`), and duplicate `kv="Exam"` in `PersonalPlanMainSaveResult_B` across autumn (`Semestr=0`, `value="4"`) vs spring (`Semestr=1`, `value="2"`): ignored spring `Result=4` reports `matched=False` (never misled by autumn `4`!), applied spring `Result=4` reports `matched=True` with `changed_fields={"value": {"before": "2", "after": "4"}}`, and missing-evidence / no-baseline case reports `matched=None` with no fabricated `changed_fields`.
  9. Compatibility (`BSU-VERIFY-GET-COMPAT`): legacy `post(..., apply=True, verify_get="/PersonalCabinet")` (`preflight=False`) AND CLI `--no-preflight --verify-get /PersonalCabinet` retain `POST -> GET` with `readback_diff=None`; CLI default (`preflight=True`) with `--verify-get /PersonalCabinet` exits `2` before POST.

---

### 2.3 `BSU-V03-03` — Skill/Docs Upgrade (`v0.3.0`), Missing Report Endpoints, Mirrors & Drift Test
- **AllowedPaths:**
  - `.agents/skills/bsu-cabinet/SKILL.md`
  - `.agents/skills/bsu-cabinet/cabinet-map.md`
  - `.agents/skills/bsu-cabinet/individual-plan-guide.md`
  - `.agents/skills/bsu-cabinet/lesson-card-guide.md`
  - `docs/bsu-cabinet/cabinet-map.md`
  - `docs/bsu-cabinet/individual-plan-guide.md`
  - `docs/bsu-cabinet/lesson-card-guide.md`
  - `bsu-cabinet/pyproject.toml`
  - `bsu-cabinet/uv.lock`
  - `.claude-plugin/plugin.json`
  - `.claude-plugin/marketplace.json`
  - `bsu-cabinet/tests/test_setup_onboarding.py`
- **Dependencies:** none (`priority: 1`, runs in parallel with `BSU-V03-01`)

#### 2.3.1 Content Requirements
1. **`cabinet-map.md` (byte-identical in `.agents/skills/bsu-cabinet/` and `docs/bsu-cabinet/`):**
   - Add the 3 missing actual-report endpoints from `docs/bsu-cabinet/site-js/PersonalPlan-ur-semestr.js` and `PersonalPlan-ur-all.js`:
     - `Teacher/PersonalPlanMainSaveResult_A` — `{"Key": "<tr key>", "Semestr": 0, "Result": <число>}` (факт для строки `tbl-0`/`tbl-10` при `StatusPlan ∈ {2, 6}`)
     - `Teacher/PersonalPlanMainSaveResult_B` — `{"Key": "<td kv>", "Semestr": 0|1, "Result": <число>}` (факт для ячейки `report_targets` из `.res-b` в `tbl-0`/`tbl-10`)
     - `Teacher/PersonalPlanMainSaveAllResult` — `{"Key": "<tr vl>", "ValueResult": <число>}` (факт для строки `tbl-20`)
   - Document structured `bsu-dump html` top-level keys (`card_one` with 16-field lossless `CardOneSave.Items` + `present_statuses` + `unclassified_rows`, `personal_plan` including `Result` and `report_targets`, `rating`), `bsu-dump xlsx` `formula_without_cached_value` (missing `<v>` OR empty numeric/default-type `<v />`), and `bsu-http post` pre-flight safeguards (`--verify-get` staff & target binding as prerequisite on `preflight=True`, module-absent `pre_card=None`/`pre_plan=None` blocking even with overrides, narrow `--allow-cardone-delete`/`--allow-locked-plan` overrides after binding is verified, normalized-action route guards rejecting ambiguous queries/fragments, `--allow-head-section`, `--no-preflight`, `Result_A` unique-Key lookup across `tbl_0`/`tbl_10` vs semester-qualified `Result_B`, and target-specific `readback_diff`).
2. **`SKILL.md` (concise, preserving exact YAML frontmatter & all self-containment rules):**
   - Direct agents explicitly to use `bsu-dump html` structured keys (`personal_plan`, `rating`, `card_one` + `report_targets`) and `bsu-dump xlsx` `formula_without_cached_value` instead of writing ad-hoc HTML parsers or inspecting repository source code!
   - Document `bsu-http post` mechanical pre-flight safeguards (16-field + row-loss + missing-state check on `CardOneSave`, `table=3` head block on `RatingPTS/DataInputStatus`, `dd-mm-yyyy` + `StatusPlan` lock on `PersonalPlan*`, staff-context `--verify-get`, override flags, and `readback_diff`).
   - Keep all 4 local sibling links (`cabinet-map.md`, `public-sources.md`, `individual-plan-guide.md`, `lesson-card-guide.md`), zero `docs/bsu-cabinet/` references, exact `uv tool install` / `amidrent` commands, plugin cache warning, and cache/security rules.
3. **`individual-plan-guide.md` and `lesson-card-guide.md` (byte-identical mirrors):**
   - `individual-plan-guide.md`: reference `personal_plan`, `report_targets`, `formula_without_cached_value` (never treating unevaluated formula as `0`), `dd-mm-yyyy` / `StatusPlan` pre-flight, staff-context `--verify-get`, and the 3 actual-report endpoints.
   - `lesson-card-guide.md`: reference `card_one.tables[status][key]` (lossless 16-field `CardOneSave.Items`), `present_statuses`, staff-context `--verify-get`, and `bsu-http post` row-loss/schema safeguard (`--allow-cardone-delete`).
4. **Version bump (`0.2.0` → `0.3.0`, NO git tag / GitHub Release):**
   - Update `version` from `"0.2.0"` to `"0.3.0"` in `bsu-cabinet/pyproject.toml`, `bsu-cabinet/uv.lock` (`mo-bsu-cabinet` entry only), `.claude-plugin/plugin.json`, and `.claude-plugin/marketplace.json`.
5. **Drift & Documentation Tests (`bsu-cabinet/tests/test_setup_onboarding.py`):**
   - Keep all existing tests green (exact frontmatter, self-contained link validation, 4 byte-identical mirrors, `plugin["version"] == pyproject["project"]["version"]`).
   - Add dynamic mirror-drift test: every `.md` file shared by filename between `.agents/skills/bsu-cabinet/` and `docs/bsu-cabinet/` (except `SKILL.md`) MUST be byte-identical.
   - Add assertions that `cabinet-map.md` documents `PersonalPlanMainSaveResult_A`, `PersonalPlanMainSaveResult_B`, `PersonalPlanMainSaveAllResult` and `report_targets`; and `SKILL.md` / guides document `card_one`, `personal_plan`, `formula_without_cached_value`, `readback_diff`, `--allow-cardone-delete`, `--allow-head-section`, `--allow-locked-plan`, `--verify-get`.

---

## 3. Verification, Publication Gate & A/B Agent Evidence (`BSU-AGENT-EVIDENCE`, `BSU-PUSH-GATE`)
- **Automated L1 (inside `df-daemon` Docker sandbox):**
  `cd bsu-cabinet && PATH="/tools/pylibs/bsu-cabinet-bin:$PATH" PYTHONPATH="$PWD/src:/tools/pylibs/bsu-cabinet" /usr/bin/pytest -q -o cache_dir=/tmp/pc --ignore=tests/test_setup_onboarding.py`
- **Stage 6 Host Verification (after `df-daemon` merges all 3 tickets into `main`):**
  1. `uv lock --check`, `uv sync --frozen --extra dev`, `.venv/bin/ruff check src tests`, full `.venv/bin/pytest -q` (INCLUDING `tests/test_setup_onboarding.py`), `.venv/bin/bsu-eval --mode reference --format markdown` (`7/7 PASS`, `1.00 / 1.00`).
  2. `dfc hygiene-check --repo . --range 9111b03..HEAD` (`0 hits`).
  3. **Commit author gate (`BSU-COMMIT-AUTHOR`):** check **every** new commit in `9111b03..HEAD` with `git log --format="%h %an <%ae>" 9111b03..HEAD` and compare each commit's exact `%an` and `%ae` against the repository's configured `amidrent` owner identity (`$(git config user.name)` == `"amidrent"` and `%ae` == `$(git config user.email)`, strictly rejecting `Factory`, `localhost`, or any mismatched author/email). Any mismatch **FAILS acceptance and blocks `git push`** even if L1, L2, and hygiene are green!
  4. Verify `book.db` records green L1 AND recorded **cross-family L2 `APPROVE`** proofs for every merged ticket (`BSU-V03-01`, `BSU-V03-02`, `BSU-V03-03`).
- **A/B Live Agent Eval (`S1–S7` × 3 families, comparable to `baseline-v020`):**
  - Run `bsu-eval --mode agent` via `~/.local/state/bsu-eval/hc_eval_adapter.py` with identical settings (`--thinking medium`, all 7 scenarios `S1–S7`, models `DeepSeek v4.1 Flash`, `Gemini Helium`, `GPT-6.3 Astra`) into `~/.local/state/bsu-eval/runs/v030-ab/`.
  - Record per-family score (`X/7`, target `7/7` for each), elapsed time, turns, tool calls, total tokens, and cost delta vs `baseline-v020` (explicitly flag any missed goal or missing telemetry — never report missing telemetry as `0` savings!).
  - Inspect the **full** Pi session JSONL tool-call trace (not just the transcript tail!) for every `S7` run to confirm ZERO `rg`/`grep`/`read`/`cat` calls into repo sources (`CardOne.js`, `simulator.py`, `dump.py`, `http_client.py`, `eval_*.py`). Missing session trace = incomplete evidence, NOT honest pass.
- **Hard Publication Gate (`git push origin main`):**
  - Auto-push to `origin/main` (`amidrent/bsu-cabinet-skill`, NO tags/releases) is permitted **ONLY** when ALL four hold for the exact candidate SHA:
    1. Recorded green L1 (full host `pytest`, `ruff`, `uv lock --check`, `bsu-eval --mode reference`),
    2. Recorded cross-family L2 `APPROVE` proofs in `book.db` covering all included changes,
    3. `dfc hygiene-check --repo . --range 9111b03..HEAD` returns `0 hits`,
    4. Every new commit in `9111b03..HEAD` matches the exact configured `amidrent` repository author name and email (`git config user.name` == `"amidrent"`, `%ae` == `git config user.email`, never `Factory`/`localhost`).
  - Any missing or failed gate **STOPS** `git push` until fixed and re-verified.
- **CTO Report (`@thread:thr_jfhuxxrcjq`):**
  - Include tested `main` SHA, A/B comparison table (`До v0.2.0` vs `После v0.3.0`, per-family scores/time/tokens/turns/cost + honest S7 trace check), honest `dfc` friction feedback from external Team Lead perspective, and explicit sync notice for updating `agent-catalog`.
