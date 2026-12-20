# BSU Cabinet `bsu-dump` CLI Hardening Spec (`bsu-pilot-dump-v1`)

## 1. Goal & Scope
Harden the `bsu-dump` CLI entrypoint in `bsu-cabinet/src/bsu_cabinet/dump.py` so shell/agent callers receive deterministic JSON error payloads (exit code `2` on `stderr`, empty `stdout`) instead of raw Python tracebacks on invalid file/path/workbook inputs, and support optional `--compact` single-line JSON output for pipelines.

- **Single atomic ticket (`BSU-PILOT-01`):**
  - `allowed_paths`: `["bsu-cabinet/src/bsu_cabinet/dump.py", "bsu-cabinet/tests/test_dump.py"]`
  - Zero new dependencies; keep module top-level imports stdlib-only (`openpyxl` remains lazily imported inside `dump_xlsx` and the `xlsx` CLI branch so `bsu-dump html` never requires `openpyxl`).
  - Programmatic APIs (`parse_html`, `dump_xlsx`, `_read_input`, `configure_cli_output`, `read_stdin_utf8`) keep their exact signatures and exception behavior unchanged (in particular, missing sheet in `dump_xlsx` still raises a `KeyError` subclass, and missing `.xlsx` still raises `FileNotFoundError`).

---

## 2. Detailed Contract

### 2.1 `--compact` Flag
- Add `--compact` (`action="store_true"`, default `False`) to both the `html` and `xlsx` subparsers in `main(argv)`.
- When `--compact` is `False` (default): preserve existing `json.dumps(obj, ensure_ascii=False, indent=2)` formatting on `stdout`.
- When `--compact` is `True`: emit single-line JSON via `json.dumps(obj, ensure_ascii=False, separators=(",", ":"))` on `stdout`.

### 2.2 Structured JSON Error Handling in `main(argv)`
- Define helper `_emit_error(code: str, message: str) -> int`:
  - Writes a single JSON line `json.dumps({"ok": False, "error": code, "message": message}, ensure_ascii=False)` to `sys.stderr`.
  - Writes nothing to `sys.stdout`.
  - Returns exit code `2`.
- Define private exception `class _SheetNotFoundError(KeyError): pass` inside `dump.py`. In `dump_xlsx(path, sheet_name)`, after `openpyxl.load_workbook(...)` opens the workbook, preserve the existing truthy selector check (`names = [sheet_name] if sheet_name else list(wb.sheetnames)`) and raise `_SheetNotFoundError(sheet_name)` ONLY when `sheet_name` is non-empty (`if sheet_name and sheet_name not in wb.sheetnames`). Because `_SheetNotFoundError` subclasses `KeyError` and an empty `sheet_name=""` still returns all sheets just like `sheet_name=None`, programmatic callers keep identical behavior, while `main()` can unambiguously distinguish an absent requested sheet in a readable workbook from internal `KeyError` raised by `openpyxl` on malformed `.xlsx` ZIP archives (e.g. missing `[Content_Types].xml`).
- **`html` subcommand (cross-platform directory precedence, without altering `_read_input` or probing `"-"` as a path):**
  - Inside `try / except`:
    - If `args.source != "-"`, probe `if Path(args.source).is_dir(): return _emit_error("is_directory", f"Path is a directory: {args.source}")` before calling `_read_input(args.source)` (so directories return `"is_directory"` consistently on both Linux and Windows, where `Path.read_text` on a directory can raise `PermissionError`; never call `Path("-").is_dir()` when `args.source == "-"`).
    - Call `raw = _read_input(args.source)`.
  - Handle exceptions from both the path probe and `_read_input`:
    - `IsADirectoryError` -> `_emit_error("is_directory", ...)`
    - `FileNotFoundError` -> `_emit_error("file_not_found", ...)`
    - `PermissionError`: if `args.source != "-"` and a guarded `Path(args.source).is_dir()` check is true -> `_emit_error("is_directory", ...)`; otherwise -> `_emit_error("permission_denied", ...)`
    - other `OSError` -> `_emit_error("io_error", ...)`
- **`xlsx` subcommand (two-phase preflight + workbook parse error classification):**
  - **Phase 1 — Filesystem preflight (wrapped in `try / except`):**
    - `path = Path(args.path)`
    - If `path.is_dir()` -> `_emit_error("is_directory", f"Path is a directory: {path}")`
    - Open the file read-only (`with path.open("rb"): pass`) to verify existence, readability, and non-directory status before handing off to `openpyxl`.
    - Catch probe/open errors:
      - `IsADirectoryError` -> `_emit_error("is_directory", ...)`
      - `FileNotFoundError` -> `_emit_error("file_not_found", ...)`
      - `PermissionError` -> `_emit_error("permission_denied", ...)`
      - other `OSError` (e.g. `ENAMETOOLONG` from `is_dir()` or `open()`) -> `_emit_error("io_error", ...)`
  - **Phase 2 — Workbook parse (only reached after Phase 1 proves the file exists and is readable):**
    - Lazily import `InvalidFileException` from `openpyxl.utils.exceptions` alongside stdlib `zipfile.BadZipFile` and `xml.etree.ElementTree.ParseError`.
    - Wrap `dump_xlsx(path, args.sheet)`:
      - `_SheetNotFoundError` -> `_emit_error("sheet_not_found", ...)` (ONLY when the workbook opened cleanly and the requested `--sheet` is absent from `wb.sheetnames`)
      - `FileNotFoundError` -> `_emit_error("file_not_found", ...)`
      - `IsADirectoryError` -> `_emit_error("is_directory", ...)`
      - `PermissionError` -> `_emit_error("permission_denied", ...)`
      - `(InvalidFileException, zipfile.BadZipFile, EOFError, ET.ParseError, KeyError, IndexError, ValueError, OSError)` -> `_emit_error("invalid_xlsx", ...)` (covers bad ZIP bytes, wrong file extension, empty `.xlsx` ZIP missing `[Content_Types].xml`, manifest missing a workbook part raising `OSError`, and dangling shared-string index raising `IndexError` during iteration — both with and without `--sheet`).
- Never swallow `KeyboardInterrupt` or `SystemExit`.

### 2.3 Unit Tests (`bsu-cabinet/tests/test_dump.py`)
- Preserve all existing tests and assertions unchanged.
- Add deterministic offline tests using `tmp_path`, `capsys`, and `monkeypatch` covering:
  1. `main(["html", str(html_file), "--compact"])` -> exit `0`, single-line valid JSON matching `parse_html`; default without `--compact` stays multi-line indented JSON.
  2. `main(["xlsx", str(xlsx_file), "--compact"])` -> exit `0`, single-line valid JSON matching `dump_xlsx`; default without `--compact` stays multi-line indented JSON.
  3. `main(["html", str(missing)])` -> exit `2`, empty `stdout`, single-line `stderr` JSON `{"ok": false, "error": "file_not_found", "message": ...}`.
  4. `main(["html", str(tmp_path)])` (including a simulated Windows `PermissionError` from `Path.read_text` on a directory via `monkeypatch`) -> exit `2`, empty `stdout`, single-line `stderr` JSON `error == "is_directory"`; contrasted with a permission-denied regular HTML file -> exit `2`, empty `stdout`, single-line `stderr` JSON `error == "permission_denied"`.
  5. `main(["xlsx", str(missing)])` -> exit `2`, empty `stdout`, single-line `stderr` JSON `error == "file_not_found"`.
  6. `main(["xlsx", str(tmp_path)])` -> exit `2`, empty `stdout`, single-line `stderr` JSON `error == "is_directory"`.
  7. Preflight probe failures on `xlsx`: deterministic `PermissionError` (e.g. monkeypatched `Path.is_dir` / `Path.open` on inaccessible parent) -> `"permission_denied"` and `OSError` (e.g. `ENAMETOOLONG` 256-char filename or monkeypatched `OSError` on `Path.is_dir`) -> `"io_error"`, each returning exit `2`, empty `stdout`, and one valid JSON line on `stderr`.
  8. Malformed `.xlsx` inputs (both without `--sheet` and with `--sheet Sheet1`):
     - non-zip bytes with `.xlsx` suffix,
     - unsupported `.txt` extension (`InvalidFileException`),
     - empty ZIP archive named `empty.xlsx` (`KeyError` for `[Content_Types].xml`),
     - ZIP archive with `[Content_Types].xml` manifest lacking a workbook part (`OSError` from `openpyxl`),
     - ZIP archive with a worksheet referencing a dangling shared-string index (`IndexError` during iteration).
     All must return exit `2`, empty `stdout`, and one valid JSON line on `stderr` with `error == "invalid_xlsx"`.
  9. `main(["xlsx", str(valid_xlsx), "--sheet", "Missing"])` -> exit `2`, empty `stdout`, single-line `stderr` JSON `error == "sheet_not_found"`.
  10. Direct `dump_xlsx(tmp_path / "missing.xlsx")` still raises `FileNotFoundError`, direct `dump_xlsx(valid_xlsx, "Missing")` still raises `KeyError`, and on a two-sheet workbook `dump_xlsx(two_sheet_xlsx, "")` returns the exact same two sheets as `dump_xlsx(two_sheet_xlsx)` (programmatic behavior unchanged).

---

## 3. Verification & Acceptance (Wave B Live DeepSeek Worker Proof)
- **Docker L1 Check (offline sandbox):** `pytest` in `df3-l1-sandbox:local` runs with `--ignore=tests/test_setup_onboarding.py` (isolated due to `/tmp` `noexec` in Docker L1) and passes with `0` failures and `0` errors.
- **Assigned Live DeepSeek Worker Proof (verified in `book.db`):**
  - `book.db` task/run records tied to `BSU-PILOT-01` and its merged commit SHA MUST show **`provider: "pi"`, `model: "deepseek-v4.1-flash"`, `role: "worker"`** actually implemented the accepted commit (a fallback to Codex/Gemini or critic-only DeepSeek run does NOT count as worker evidence).
  - Dual blind cross-family `5A` (`spec_critic`) + `5B` (`critic`) run on a different model family (`agy/gemini-helium` or `codex`, zero Opus, zero Neon) -> native `book.Proof`.
- **Integration & Post-Merge Host Verification:**
  - Local fast-forward merge onto `bsu-cabinet-skill` `main` (`local_merge: true`) and Worktree GC cleanup under `~/.local/state/df-live/trees/bsu-cabinet-skill/`.
  - Full host `.venv/bin/pytest -q` (ALL tests including `tests/test_setup_onboarding.py`) passes with `0` failures.
  - Live CLI check: `bsu-dump html /nonexistent` returns exit `2`, empty `stdout`, and valid JSON `{"ok": false, "error": "file_not_found", ...}` on `stderr`.
  - `dfc hygiene-check` returns `0` hits.
