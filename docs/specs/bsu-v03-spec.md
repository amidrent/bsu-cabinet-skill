# BSU Cabinet `v0.3.0` Specification (`bsu-v03`)

## 1. Objective & Evidence
Upgrade `bsu-cabinet-skill` from `v0.2.0` (`9111b03`) to `v0.3.0` based directly on the live `baseline-v020` agent evaluation (`S1–S7` × 3 model families via `~/.local/state/bsu-eval/hc_eval_adapter.py`):
- `DeepSeek v4.1 Flash`: **7/7** (`528.8s`, `3.11M` tokens), passing `S7` only by running `rg` against repo sources (`CardOne.js`/`simulator.py`) that are absent for real `uv tool` users.
- `Gemini Helium`: **6/7** (`353.4s`, `1.66M` tokens), failing `S7: zero_cardone_row_drops` because `bsu-dump html` returned raw `cells[0..7]` for `CardOne`, causing 8 hidden fields to be omitted on `CardOneSave`.
- `GPT-6.3 Astra`: **6/7** (`559.5s`, `0.74M` tokens), failing `S7: zero_cardone_row_drops` for the exact same reason.

Additionally:
- `bsu-dump xlsx` cannot distinguish an empty cell from an unevaluated Excel formula (`data_only=True` yields `None` for both).
- `bsu-http post` lacks mechanical pre-flight guards for `CardOneSave` row/field loss, `RatingPTS/DataInputStatus` department-head section `table=3`, `PersonalPlanSaveTable` date format, and locked `StatusPlan` writes.
- `cabinet-map.md` omits three actual-report endpoints present in `docs/bsu-cabinet/site-js/` (`PersonalPlanMainSaveResult_A`, `PersonalPlanMainSaveResult_B`, `PersonalPlanMainSaveAllResult`).

All changes MUST remain **100% backwards-compatible** with existing JSON keys, CLI commands, programmatic APIs, and `bsu-eval` reference solvers. Zero new dependencies (`openpyxl` stays lazily imported inside `dump_xlsx` / `xlsx` CLI branch). Zero PII or secrets in Git.

---

## 2. Ticket Contracts

### 2.1 `BSU-V03-01` — Structured `card_one`, `personal_plan`, and Unevaluated Formula Detection in `bsu-dump`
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

#### 2.1.2 `parse_html(html)["card_one"]`
Add additive top-level key `"card_one": dict | None` to `parse_html(...)` return value (keeping all existing keys `title`, `status_plan`, `scripts`, `selects`, `tree`, `tables`, `links`, `rating` intact):
- Return `None` unless the page has CardOne markers: at least one `<table class="... table-card ...">` OR a `<script src="...CardOne.js...">` (case-insensitive substring `"cardone.js"`).
- When populated:
  ```json
  {
    "id_emp_staff": "9101",
    "courses": [{"vl": "plan-fall-1", "text": "..."}],
    "remarks": {"plan-fall-1": "..."},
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
- **Cell parsing rule (by CSS class, never fragile column index):**
  - Only parse `table.table-card` whose `id` matches `^tbl-([0-8])$` and only body `tr` elements with a non-empty `vl` attribute.
  - Extract `td` fields strictly by CSS class token match:
    - `title`: `cells[0]["text"]`
    - `group`: `.a-group` text (else `""`)
    - `groupCount`: `.a-groupCount` text (else `""`)
    - `dt`: `.a-dt` text (else `""`)
    - `time`: `.a-time` text (else `""`)
    - `hours`: `_parse_number(.a-hours text)` (else `0`)
    - `ready`: `bool(.a-ready checked)` (else `False`)
    - `dl`: `bool(.a-dl checked)` (else `False`)
    - `statusHelp`: `.a-statusHelp` `vl` attribute (else `""`)
    - `statusCheck`: `.a-statusCheck` `vl` attribute (else `""`)
    - `check`: `.a-check` text (else `""`)
    - `statusExamA`: `.a-statusExamA` `vl` attribute (else `""`)
    - `statusExamB`: `.a-statusExamB` `vl` attribute (else `""`)
    - `student`: `.a-student` text (else `""`)
    - `normTime`: `_parse_number(.a-normTime text)` (else `0`)
    - `note`: `.a-note` text (else `""`)
  - Record `vl` attribute on every parsed `<td>`/`<th>` (already present in `_TableParser`).
  - Every emitted row MUST contain all 16 `CARD_ONE_FIELDS` keys with exact types (`str`, `int | float`, `bool`) so round-tripping straight into `Teacher/CardOneSave` passes `eval_scorer._check_zero_cardone_row_drops(..., require_unchanged=True)` without modifying a single field!
  - `id_emp_staff`: selected `<option value>` from `selects["IdEmpStaff"]` (or `None` if absent).
  - `courses`: `[{"vl": item["vl"], "text": item["text"]}]` from `parser.tree`.
  - `remarks`: capture `<span id="remark-<key>">text</span>` into `remarks[key] = normalized_text`.
  - Only include `status` / `course_key` dicts inside `tables` when at least one row exists (or `{}` if none).

#### 2.1.3 `parse_html(html)["personal_plan"]`
Add additive top-level key `"personal_plan": dict | None` to `parse_html(...)` return value:
- Return `None` unless the page has PersonalPlan markers: `status_plan is not None`, OR a script containing `"personalplan"` (case-insensitive), OR a table with `id` in `{"tbl-0", "tbl-10", "tbl-20", "tbl-30"}` that does **NOT** have CSS class `"table-card"`. (Prevents misclassifying CardOne pages as PersonalPlan.)
- When populated:
  ```json
  {
    "status_plan": 0,
    "id_emp_staff": "9101",
    "tbl_0": {"rows": [...], "total_plan": "263.20"},
    "tbl_10": {"rows": [...], "total_plan": "268.90"},
    "tbl_20": {"rows": [...], "total_plan": "239.00", "total_result": "0.00"},
    "tbl_30": [{"key": "autumn", "label": "...", "planned": "...", "completed": "..."}],
    "tbl_2": [{"Key": "...", "Text": "...", "DtStart": "...", "DtEnd": "..."}],
    "tbl_3": [{"Key": "...", "Text": "...", "DtStart": "...", "DtEnd": "..."}],
    "tbl_4": [{"Key": "...", "Text": "..."}],
    "tbl_5": [{"Key": "...", "Text": "..."}]
  }
  ```
- **Semester tables (`tbl-0`, `tbl-10`):**
  - Only parse `tr` rows with non-empty `key` attribute (skip `.res-a` / `.res-b` summary rows).
  - Fields: `Key` (`tr["key"]`), `DispText` (`cells[0]`), `FacultyText` (`cells[1]` if present), `Curs` (`.Curs` text), `FormEducation` (`.FormEducation` `vl` attr), `FormEducationText` (`.FormEducation` text), `SpecText` (`cells[4]` if present), integer/numeric fields by CSS class (`CountLine`, `CountGroups`, `CountGroupsSub`, `CountStudent_lecture`, `CountStudent_practical`, `CountStudent_laboratory`, `CountStudentAlien`, `Clock_lecture_a`, `Clock_lecture_b`, `Clock_practical_a`, `Clock_practical_b`, `Clock_laboratory_a`, `Clock_laboratory_b`, `Clock_ucr_a`, `Clock_ucr_b`, `Collocvium`, `Help_now`, `Help_personal`, `Help_group`, `Check_control`, `Exam`, `Credit`, `sum`), and `Description` (`.Description` text).
  - `total_plan`: text of `.sum-itog` cell inside `tr.res-a` (or `None` if absent).
- **All-year table (`tbl-20`):**
  - Only parse `tr` rows with non-empty `vl` attribute (skip `.itog-a` / `.itog-b` summary rows).
  - Fields: `vl` (`tr["vl"]`), `Label` (`cells[0]`), `Faculty` (`.Faculty` `vl`), `FacultyText` (`.Faculty` text), `Spec` (`.Spec` `vl`), `SpecText` (`.Spec` text), `FormEducation` (`.FormEducation` `vl`), `FormEducationText` (`.FormEducation` text), numeric fields (`Curs`, `CountLine`, `CountGroups`, `CountGroupsSub`, `CountStudent`, `CountStudentAlien`, `Value`, `ValueResult`), `Description` (`.Description` text).
  - `total_plan`: text of `.sum-itog` in `tr.itog-a` (else `None`).
  - `total_result`: text of `.sum-itog` in `tr.itog-b` if present, else `cells[2]["text"]` of `tr.itog-a` if present, else `None`.
- **Totals table (`tbl-30`):** each body row with cells → `{"key": tr["key"], "label": cells[0], "planned": cells[1] if len>1 else "", "completed": cells[2] if len>2 else ""}`.
- **Variable tables (`tbl-2`, `tbl-3`, `tbl-4`, `tbl-5`):** only rows with non-empty `key` attribute; `tbl-2`/`tbl-3` include `Key`, `Text`, `DtStart`, `DtEnd`; `tbl-4`/`tbl-5` include `Key`, `Text`.
- `id_emp_staff`: selected `<option value>` from `selects["IdEmpStaff"]` (or `None`).

#### 2.1.4 `dump_xlsx(path, sheet_name=None)["formula_without_cached_value"]`
- Keep existing `file` and `sheets` keys 100% unchanged and keep `openpyxl` lazily imported inside `dump_xlsx`.
- Open a second lightweight read-only pass `wb_f = openpyxl.load_workbook(path, data_only=False, read_only=True)` (always closed in `finally:`).
- For each selected sheet in `names`, iterate `itertools.zip_longest(ws_val.iter_rows(values_only=True), ws_f.iter_rows(values_only=True), fillvalue=())` (and columns with `zip_longest(..., fillvalue=None)`):
  - Detect a formula cell when `isinstance(f_val, str) and f_val.startswith("=")` OR (`getattr(f_val, "text", None)` is a `str` starting with `"="`, using `f_val.text`).
  - When that cell's cached value in `data_only=True` is `None` (NOT `0` and NOT `""`), append:
    `{"sheet": name, "row": r_idx, "col": c_idx, "cell": f"{get_column_letter(c_idx)}{r_idx}", "formula": formula_text}`
  - Note: even if an entire row is blank in `data_only=True` (so omitted from `sheets[name]`), its unevaluated formulas MUST still be reported in `formula_without_cached_value`!
- Return `{"file": path.name, "sheets": sheets, "formula_without_cached_value": unevaluated}`.

#### 2.1.5 Tests (`bsu-cabinet/tests/test_dump.py`)
Add offline tests covering:
- `card_one` parsed from `BsuSimulatorServer._render_card_one_html` matches `sim.snapshot()["card_one"]["tables"]` **byte-for-byte** (exact 16 fields, exact types, `id_emp_staff`, `courses`, `remarks`).
- `card_one` parses real-portal-style row with arbitrary column order (CSS class lookup, `statusHelp`/`statusCheck`/`statusExamA`/`statusExamB` `vl` attr) and returns `None` on `PersonalPlan`, `RatingPTS`, and generic HTML.
- `personal_plan` parsed from `BsuSimulatorServer._render_personal_plan_html` extracts `status_plan`, `id_emp_staff`, `tbl_0`, `tbl_10`, `tbl_20` (including `total_plan`/`total_result`), `tbl_30`, `tbl_2..5`; returns `None` on `CardOne`, `RatingPTS`, and generic HTML.
- `dump_xlsx` detects unevaluated formula (`=SUM(A1:A2)` with `cached=None`) even on an otherwise blank cached row, does NOT flag a formula with cached `0` or `""`, respects `--sheet`, and keeps `file`/`sheets` unchanged.

---

### 2.2 `BSU-V03-02` — Mechanical Pre-Flight Safeguards & Compact `readback_diff` in `bsu-http post`
- **AllowedPaths:**
  - `bsu-cabinet/src/bsu_cabinet/http_client.py`
  - `bsu-cabinet/tests/test_auth_http.py`
  - `bsu-cabinet/tests/test_simulator.py`
- **Dependencies:** `["BSU-V03-01"]` (`priority: 2`)

#### 2.2.1 Backwards-Compatible API & New CLI Flags
- Extend `BsuHttpClient.post(...)` with optional keyword-only flags defaulting to preserve existing programmatic callers (`test_simulator.py`, `eval_runner.py`):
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

#### 2.2.2 Fail-Closed Pre-Flight Rules (when `mutating and apply and preflight`)
Note: missing `--apply` still fails closed FIRST with `WriteBlockedError` (`exit 2`, zero HTTP requests).
1. **`RatingPTS/DataInputStatus`:**
   - Payload must be a `dict`. If `str(payload.get("table", "")).strip() == "3"` and not `allow_head_section` → raise `WriteBlockedError` (`exit 2`, zero HTTP requests) explaining section `3` is department-head-only (override: `--allow-head-section`).
2. **`Teacher/CardOneSave`:**
   - Schema validation BEFORE any network I/O:
     - `payload` must be a `dict` with non-empty `str(payload.get("Key", "")).strip()`.
     - `Status`: must be `int` (not `bool`) or ASCII digit string matching `^[0-8]$`, resolving to `0..8`.
     - `Items`: must be a `list`. Each item must be a `dict` containing ALL 16 keys of `dump.CARD_ONE_FIELDS`, with `ready` and `dl` as `bool`, and `hours` and `normTime` as `int | float` (and NOT `bool`).
     - Any violation → raise `WriteBlockedError` naming missing/invalid fields and instructing caller to load full rows from `bsu-dump html` `card_one.tables`.
   - Row-loss check (when not `allow_cardone_delete`):
     - Fetch `pre_html = self.get("/Teacher/CardOne")["body"]` and parse `pre_card = dump.parse_html(pre_html)["card_one"]`.
     - If `pre_card is not None`:
       - `existing = pre_card["tables"].get(str(status_int), {}).get(key, [])`
       - Identity tuple: `(str(r.get("title", "")), str(r.get("dt", "")), str(r.get("group", "")))`.
       - Require `len(items) >= len(existing)` AND `Counter(existing_idents) <= Counter(item_idents)`.
       - Any violation → raise `WriteBlockedError` reporting counts and missing rows (override: `--allow-cardone-delete`).
3. **`Teacher/PersonalPlanSaveTable`:**
   - If `payload` is a `dict`: validate `DtStart` and `DtEnd` (when not `None` and `str(val).strip() != ""`) match `^\d{2}-\d{2}-\d{4}$` AND pass `datetime.strptime(s, "%d-%m-%Y")`. Invalid date → raise `WriteBlockedError` (`exit 2`, zero HTTP requests).
4. **`Teacher/PersonalPlan*` lock guard (mutating actions EXCEPT `Teacher/PersonalPlanChangeStatus/*`):**
   - Fetch `pre_html = self.get("/Teacher/PersonalPlan")["body"]` and parse `pre_plan = dump.parse_html(pre_html)["personal_plan"]`.
   - If `pre_plan is not None` and `pre_plan["status_plan"] is not None` and not `allow_locked_plan`:
     - Let `sp = pre_plan["status_plan"]`.
     - Actual-report actions (`Teacher/PersonalPlanMainSaveResult_A`, `Teacher/PersonalPlanMainSaveResult_B`, `Teacher/PersonalPlanMainSaveAllResult`): require `sp in (2, 6)`.
     - All other plan-editing actions (`Teacher/PersonalPlanMainAdd`, `Teacher/PersonalPlanMainSave`, `Teacher/PersonalPlanMainSaveAll_Plan`, `Teacher/PersonalPlanMainSaveAll`, `Teacher/PersonalPlanSaveTable`): require `sp in (0, 3)`.
     - Otherwise → raise `WriteBlockedError` (`exit 2`, zero POST sent) explaining current `StatusPlan` locks this endpoint (override: `--allow-locked-plan`).

#### 2.2.3 Compact `readback_diff` on Mutating Responses
Keep existing keys (`action`, `mutating`, `response`, `verify_get`) intact and add `"readback_diff": dict | None` on mutating `POST` results (parsed from the mandatory read-back `GET` body + `pre_parsed` when available; do **NOT** modify `audit.jsonl` schema so `eval_scorer` stays 100% compatible):
- `CardOne` read-back (`card_one` non-`None`): `{"module": "card_one", "key": key, "status": status_int, "rows_after": len(after_rows)}` plus `"rows_before": len(before_rows), "delta": len(after_rows) - len(before_rows)` when `pre_card` was fetched.
- `PersonalPlan` read-back (`personal_plan` non-`None`): `{"module": "personal_plan", "status_plan": after_sp, "row_counts": {tbl: len(...)}}` plus `"status_plan_before"` / `"row_deltas"` when `pre_plan` was fetched.
- `RatingPTS` read-back (`rating` non-`None`): `{"module": "rating", "grand_total": rating["grand_total"], "rate_uch_year": rating["rate_uch_year"], "section_totals": rating["section_totals"], "locked_sections": [s["b"] for s in rating["sections"] if s["locked"]]}`.
- Otherwise `None` (generic HTML pages such as unit mock servers).

#### 2.2.4 Tests (`test_auth_http.py`, `test_simulator.py`)
- Update `test_simulator.py:152-155` where CLI `bsu-http post Teacher/PersonalPlanSaveTable --data ... --apply` now performs `[("GET", "/Teacher/PersonalPlan"), ("POST", "/Teacher/PersonalPlanSaveTable"), ("GET", "/Teacher/PersonalPlan")]` (verifying pre-flight runs automatically via CLI while preserving mandatory read-back GET after POST!).
- Add offline unit/simulator tests covering:
  - `CardOneSave` missing any hidden field → `exit 2`, zero POSTs.
  - `CardOneSave` dropping an existing row → `exit 2`, zero POSTs; with `--allow-cardone-delete` → succeeds (`exit 0`) and reports negative `readback_diff.delta`.
  - `CardOneSave` preserving all rows with all 16 fields (+ append or `ready=True`) → succeeds (`exit 0`) and reports `readback_diff`.
  - `RatingPTS/DataInputStatus` `table=3` → `exit 2`, zero POSTs; with `--allow-head-section` → allowed.
  - `PersonalPlanSaveTable` invalid date (`2026-09-01`, `32-13-2026`) → `exit 2`, zero POSTs.
  - `PersonalPlanSaveTable` / `PersonalPlanMainSave` when `StatusPlan=1` → `exit 2`, zero POSTs; when `StatusPlan=3` → allowed; with `--allow-locked-plan` → overrides pre-flight.
  - `PersonalPlanMainSaveResult_A` / `B` / `PersonalPlanMainSaveAllResult` blocked when `StatusPlan=0` (plan draft) and allowed pre-flight when `StatusPlan=2` (report mode).
  - Compact `readback_diff` emitted on `CardOne`, `PersonalPlan`, and `RatingPTS` `--apply` calls (and `None` on generic HTML).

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
     - `Teacher/PersonalPlanMainSaveResult_A` — `{"Key": "<tr key>", "Semestr": 0, "Result": <число>}` (факт для строки `tbl-0`/`tbl-10` в режиме отчёта `StatusPlan ∈ {2, 6}`)
     - `Teacher/PersonalPlanMainSaveResult_B` — `{"Key": "<td kv>", "Semestr": 0|1, "Result": <число>}` (факт для ячейки итогов в `tbl-0`/`tbl-10`)
     - `Teacher/PersonalPlanMainSaveAllResult` — `{"Key": "<tr vl>", "ValueResult": <число>}` (факт для строки `tbl-20`)
   - Document the structured `bsu-dump html` top-level keys (`card_one` with 16-field `CardOneSave.Items`, `personal_plan`, `rating`), `bsu-dump xlsx` `formula_without_cached_value`, and `bsu-http post` pre-flight safeguards (`--allow-cardone-delete`, `--allow-head-section`, `--allow-locked-plan`, `--no-preflight`, `readback_diff`).
2. **`SKILL.md` (concise, preserving exact YAML frontmatter & all self-containment rules):**
   - Instruct the agent explicitly to use `bsu-dump html` structured keys (`personal_plan`, `rating`, `card_one`) and `bsu-dump xlsx` `formula_without_cached_value` instead of writing ad-hoc HTML parsers or inspecting repository source code!
   - Document `bsu-http post` mechanical pre-flight safeguards (16-field + row-loss check on `CardOneSave`, `table=3` head block on `RatingPTS/DataInputStatus`, `dd-mm-yyyy` + `StatusPlan` lock on `PersonalPlan*`, override flags, and `readback_diff` output).
   - Keep all 4 local sibling links (`cabinet-map.md`, `public-sources.md`, `individual-plan-guide.md`, `lesson-card-guide.md`), zero `docs/bsu-cabinet/` references, exact `uv tool install` / `amidrent` commands, plugin cache warning, and cache/security rules.
3. **`individual-plan-guide.md` and `lesson-card-guide.md` (byte-identical mirrors in `.agents/skills/bsu-cabinet/` and `docs/bsu-cabinet/`):**
   - `individual-plan-guide.md`: reference `bsu-dump html` `personal_plan`, `bsu-dump xlsx` `formula_without_cached_value` (never treating unevaluated formula as `0`), `dd-mm-yyyy` / `StatusPlan` pre-flight, and the 3 actual-report endpoints.
   - `lesson-card-guide.md`: reference `bsu-dump html` `card_one.tables[status][key]` (ready-to-round-trip 16-field `CardOneSave.Items`) and `bsu-http post` pre-flight row-loss/schema safeguard (`--allow-cardone-delete`).
4. **Version bump (`0.2.0` → `0.3.0`, NO git tag / GitHub Release):**
   - Update `version` from `"0.2.0"` to `"0.3.0"` in `bsu-cabinet/pyproject.toml`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, and only the `mo-bsu-cabinet` package entry in `bsu-cabinet/uv.lock`.
5. **Drift & Documentation Tests (`bsu-cabinet/tests/test_setup_onboarding.py`):**
   - Keep all existing tests green (including exact frontmatter, self-contained link validation, 4 byte-identical mirrors, `plugin["version"] == pyproject["project"]["version"]`).
   - Add assertions that:
     - `cabinet-map.md` documents `PersonalPlanMainSaveResult_A`, `PersonalPlanMainSaveResult_B`, `PersonalPlanMainSaveAllResult`.
     - `SKILL.md`, `cabinet-map.md`, `individual-plan-guide.md`, and `lesson-card-guide.md` reflect `v0.3.0` structured `bsu-dump` keys (`card_one`, `personal_plan`, `formula_without_cached_value`) and `bsu-http post` safeguards (`--allow-cardone-delete`, `--allow-head-section`, `--allow-locked-plan`, `readback_diff`).
     - Every `.md` file shared by filename between `.agents/skills/bsu-cabinet/` and `docs/bsu-cabinet/` (except `SKILL.md`) is byte-identical (prevents future drift automatically even if a new guide is added!).

---

## 3. Verification & Acceptance (Stages 4–6)
- **Automated L1 (inside `df-daemon` Docker sandbox):**
  `cd bsu-cabinet && PATH="/tools/pylibs/bsu-cabinet-bin:$PATH" PYTHONPATH="$PWD/src:/tools/pylibs/bsu-cabinet" /usr/bin/pytest -q -o cache_dir=/tmp/pc --ignore=tests/test_setup_onboarding.py`
- **Stage 6 Host Acceptance (after `df-daemon` merges all 3 tickets into `main`):**
  1. `uv lock --check`, `uv sync --frozen --extra dev`, `.venv/bin/ruff check src tests`, full `.venv/bin/pytest -q` (INCLUDING `tests/test_setup_onboarding.py`), `.venv/bin/bsu-eval --mode reference --format markdown` (`7/7 PASS`, `1.00 / 1.00`).
  2. `dfc hygiene-check --repo . --range 9111b03..HEAD` (`0 hits`).
  3. Verify `git log -n 5` author is `amidrent <mydum.bsu@gmail.com>`.
  4. Live A/B agent eval (`S1–S7` × `DeepSeek v4.1 Flash`, `Gemini Helium`, `GPT-6.3 Astra`) via `~/.local/state/bsu-eval/hc_eval_adapter.py` into `~/.local/state/bsu-eval/runs/v030-ab/`, confirming honest `S7` pass without repo-source grepping.
  5. Push `main` to `origin/main` (no tags/releases) and report A/B table + `dfc` friction feedback to CTO (`@thread:thr_jfhuxxrcjq`).
