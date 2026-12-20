# BSU Cabinet `bsu-dump` CLI Hardening Spec (`bsu-pilot-dump-v1`)

## 1. Goal & Scope
Harden the `bsu-dump` CLI entrypoint in `bsu-cabinet/src/bsu_cabinet/dump.py` so shell/agent callers receive deterministic JSON error payloads (exit code `2` on `stderr`, empty `stdout`) instead of raw Python tracebacks on invalid file inputs, and support optional `--compact` single-line JSON output for pipelines.

- **Single atomic ticket (`BSU-PILOT-01`):**
  - `allowed_paths`: `["bsu-cabinet/src/bsu_cabinet/dump.py", "bsu-cabinet/tests/test_dump.py"]`
  - Zero new dependencies; keep module top-level imports stdlib-only (`openpyxl` remains lazily imported inside `dump_xlsx` and the `xlsx` CLI branch so `bsu-dump html` never requires `openpyxl`).
  - Programmatic APIs (`parse_html`, `dump_xlsx`, `_read_input`, `configure_cli_output`, `read_stdin_utf8`) keep their exact signatures and exception behavior unchanged.

---

## 2. Detailed Contract

### 2.1 `--compact` Flag
- Add `--compact` (`action="store_true"`, default `False`) to both the `html` and `xlsx` subparsers in `main(argv)`.
- When `--compact` is `False` (default): preserve existing `json.dumps(obj, ensure_ascii=False, indent=2)` formatting on `stdout`.
- When `--compact` is `True`: emit single-line JSON via `json.dumps(obj, ensure_ascii=False, separators=(",", ":"))` on `stdout`.

### 2.2 Structured JSON Error Handling in `main(argv)`
- Define helper `_emit_error(code: str, message: str) -> int`:
  - Writes `json.dumps({"ok": False, "error": code, "message": message}, ensure_ascii=False)` to `sys.stderr` (single JSON line).
  - Writes nothing to `sys.stdout`.
  - Returns exit code `2`.
- **`html` subcommand:**
  - Wrap `_read_input(args.source)` in structured error handling:
    - `FileNotFoundError` -> `_emit_error("file_not_found", ...)`
    - `IsADirectoryError` -> `_emit_error("is_directory", ...)`
    - `PermissionError` -> `_emit_error("permission_denied", ...)`
    - other `OSError` -> `_emit_error("io_error", ...)`
- **`xlsx` subcommand:**
  - Resolve `path = Path(args.path)`.
  - If `path.is_dir()` -> `_emit_error("is_directory", ...)` (exit `2`).
  - If `not path.exists()` -> `_emit_error("file_not_found", ...)` (exit `2`).
  - Lazily import `openpyxl.utils.exceptions.InvalidFileException` inside the `xlsx` branch (after `path` check or before `dump_xlsx`) alongside stdlib `zipfile.BadZipFile` and `xml.etree.ElementTree.ParseError`.
  - Wrap `dump_xlsx(path, args.sheet)`:
    - `KeyError` -> `_emit_error("sheet_not_found", ...)` (when `--sheet` does not exist in the workbook)
    - `FileNotFoundError` -> `_emit_error("file_not_found", ...)`
    - `IsADirectoryError` -> `_emit_error("is_directory", ...)`
    - `PermissionError` -> `_emit_error("permission_denied", ...)`
    - `(InvalidFileException, zipfile.BadZipFile, EOFError, ET.ParseError, ValueError)` -> `_emit_error("invalid_xlsx", ...)`
    - other `OSError` -> `_emit_error("io_error", ...)`
- Never swallow `KeyboardInterrupt` or `SystemExit`.

### 2.3 Unit Tests (`bsu-cabinet/tests/test_dump.py`)
- Preserve all existing tests and assertions unchanged.
- Add deterministic offline tests using `tmp_path` and `capsys` covering:
  1. `main(["html", str(html_file), "--compact"])` -> exit `0`, single-line valid JSON matching `parse_html`; default without `--compact` stays multi-line indented JSON.
  2. `main(["xlsx", str(xlsx_file), "--compact"])` -> exit `0`, single-line valid JSON matching `dump_xlsx`; default without `--compact` stays multi-line indented JSON.
  3. `main(["html", str(missing)])` -> exit `2`, empty `stdout`, `stderr` JSON `{"ok": false, "error": "file_not_found", "message": ...}`.
  4. `main(["html", str(tmp_path)])` -> exit `2`, empty `stdout`, `stderr` JSON `error == "is_directory"`.
  5. `main(["xlsx", str(missing)])` -> exit `2`, empty `stdout`, `stderr` JSON `error == "file_not_found"`.
  6. `main(["xlsx", str(tmp_path)])` -> exit `2`, empty `stdout`, `stderr` JSON `error == "is_directory"`.
  7. `main(["xlsx", str(corrupt_xlsx)])` (both bad-zip `.xlsx` bytes and unsupported `.txt` extension) -> exit `2`, empty `stdout`, `stderr` JSON `error == "invalid_xlsx"`.
  8. `main(["xlsx", str(xlsx_file), "--sheet", "Missing"])` -> exit `2`, empty `stdout`, `stderr` JSON `error == "sheet_not_found"`.
  9. Direct `dump_xlsx(missing)` still raises `FileNotFoundError` (programmatic behavior unchanged).

---

## 3. Verification & Acceptance
- **L1 Check (Docker sandbox):** `pytest` passes (0 failures, 0 errors).
- **Host Verification (post-merge):** full `.venv/bin/pytest -q` (all tests including `test_setup_onboarding.py`) passes + live `bsu-dump html /nonexistent` returns exit `2` with valid JSON on `stderr` + `dfc hygiene-check` returns `0` hits.
- **L2 Review:** Dual blind cross-family `5A` (`spec_critic`) + `5B` (`critic`) -> `book.Proof`.
- **Integration:** Local fast-forward merge onto `bsu-cabinet-skill` `main` (`local_merge: true`) and Worktree GC cleanup.
