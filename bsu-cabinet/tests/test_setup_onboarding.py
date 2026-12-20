"""Offline setup, installer, and public source guide checks."""

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import tomllib
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import unquote, urlencode

import pytest

from bsu_cabinet import auth, creds, onboarding
from bsu_cabinet.simulator import BsuSimulatorServer

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs/bsu-cabinet"
SKILL = ROOT / ".agents/skills/bsu-cabinet"
GUIDES = ("cabinet-map.md", "public-sources.md", "individual-plan-guide.md", "lesson-card-guide.md")
LOGIN = {"login": "demo_teacher", "password": "demo_pass"}


@pytest.fixture
def wizard(tmp_path, monkeypatch):
    monkeypatch.setenv("BSU_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(creds, "STATE_DIR", tmp_path)
    monkeypatch.setattr(creds, "LOGIN_FILE", tmp_path / "login")
    backend = Mock()
    backend.get_password.return_value = LOGIN["password"]
    monkeypatch.setattr(creds, "_system_keyring", lambda: backend)
    with BsuSimulatorServer() as portal, onboarding.SetupServer() as server:
        monkeypatch.setenv("BSU_BASE_URL", portal.url)
        assert server.server_address == ("127.0.0.1", server.server_port)
        thread = threading.Thread(target=server.serve)
        thread.start()

        def request(data=None, host=None, status=200):
            conn = HTTPConnection(*server.server_address, timeout=5)
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            if host is not None:
                headers["Host"] = host
            try:
                conn.request(
                    "GET" if data is None else "POST",
                    "/",
                    None if data is None else urlencode(data),
                    headers,
                )
                response = conn.getresponse()
                body = response.read().decode()
                assert response.status == status
                if status == 200:
                    assert response.getheader("Cache-Control") == "no-store"
                    assert "frame-ancestors 'none'" in response.getheader(
                        "Content-Security-Policy"
                    )
                assert all(value not in body for value in LOGIN.values())
                return body
            finally:
                conn.close()

        try:
            yield request, server, backend, portal, thread
        finally:
            if thread.is_alive():
                server.done = True
                with socket.create_connection(server.server_address):
                    pass
                thread.join(5)


def token(body):
    return re.search(r'name="csrf" value="([\w-]{43})"', body)[1]


def test_host_and_csrf(wizard):
    request, server, backend, portal, _ = wizard
    page = request(host=f"localhost:{server.server_port}")
    assert "http://" not in page and "https://" not in page
    valid = token(page)
    for host in ("", "localhost", "127.0.0.1:0", f"evil.test:{server.server_port}"):
        request(host=host, status=403)
        request(dict(LOGIN, csrf=valid), host=host, status=403)
    request(LOGIN, status=403)
    request(dict(LOGIN, csrf="invalid"), status=403)
    backend.set_password.assert_not_called()
    assert not portal.request_log()


def test_sms_login_and_replay(wizard, capsys):
    request, _, backend, portal, thread = wizard
    creds.LOGIN_FILE.write_text("old", encoding="utf-8")
    creds.LOGIN_FILE.chmod(0o644)
    initial = dict(LOGIN, csrf=token(request()))
    sms = request(initial)
    backend.set_password.assert_called_once_with(
        creds.SERVICE, LOGIN["login"], LOGIN["password"]
    )
    assert creds.stored_login() == LOGIN["login"]
    if os.name == "posix":
        assert stat.S_IMODE(creds.LOGIN_FILE.stat().st_mode) == 0o600
    assert "Код из SMS" in sms
    request(initial, status=403)
    request({"code": "4242"}, status=403)
    error = request({"csrf": token(sms), "code": "１２３４"})
    assert "ровно четыре" in error
    assert [r["path"] for r in portal.request_log()] == ["/Login", "/Login"]
    retry = request({"csrf": token(error), "code": "0000"})
    assert "0000" not in retry and "не подтверждён" in retry
    success = request({"csrf": token(retry), "code": "4242"})
    assert (
        "Сессия активна!" in success
        and "4242" not in success
        and "<form" not in success
    )
    thread.join(2)
    assert not thread.is_alive()
    assert auth.check_session()["authenticated"]
    assert not any(capsys.readouterr())


def test_save_credentials_non_posix_and_symlink_guard(tmp_path, monkeypatch):
    backend = Mock()
    login = tmp_path / "state/login"
    monkeypatch.setattr(creds, "STATE_DIR", login.parent)
    monkeypatch.setattr(creds, "LOGIN_FILE", login)
    monkeypatch.setattr(creds, "_system_keyring", lambda: backend)
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.delattr(os, "fchmod", raising=False)
    creds.save_credentials("тест", LOGIN["password"])
    backend.set_password.assert_called_once_with(creds.SERVICE, "тест", LOGIN["password"])
    assert login.read_text(encoding="utf-8") == "тест\n"
    assert creds.stored_login() == "тест"

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", Mock(side_effect=OSError))
        with pytest.raises(creds.CredentialError):
            creds.save_credentials("other", LOGIN["password"])
        assert not list(login.parent.glob(".login.*.tmp"))
        assert creds.stored_login() == "тест"

    backend.reset_mock()
    target = login.rename(tmp_path / "target")
    try:
        login.symlink_to(target)
    except OSError:
        if os.name == "posix":
            raise
        return  # The non-POSIX write checks above still apply without symlink privilege.
    with pytest.raises(creds.CredentialError):
        creds.save_credentials("other", LOGIN["password"])
    backend.set_password.assert_not_called()
    assert target.read_text(encoding="utf-8") == "тест\n"


def test_redacts_errors(wizard, monkeypatch):
    request, _, backend, portal, _ = wizard
    backend.set_password.side_effect = RuntimeError(LOGIN)
    error = request(dict(LOGIN, csrf=token(request())))
    assert "хранилище" in error
    assert not portal.request_log()
    backend.set_password.side_effect = None
    monkeypatch.setattr(auth, "start_sms_http", Mock(side_effect=RuntimeError(LOGIN)))
    error = request(dict(LOGIN, csrf=token(error)))
    assert "Не удалось войти" in error
    monkeypatch.setattr(
        auth, "start_sms_http", lambda: {"status": "GO", "authenticated": False}
    )
    assert "Не удалось войти" in request(dict(LOGIN, csrf=token(error)))


def test_cli_timeout(monkeypatch, capsys):
    monkeypatch.setattr(onboarding, "IDLE_SECONDS", 0.05)
    browser = Mock()
    monkeypatch.setattr(onboarding.webbrowser, "open", browser)
    assert auth.main(["setup", "--port", "0", "--no-browser"]) == 1
    browser.assert_not_called()
    out = capsys.readouterr().out
    assert re.search(r"http://127\.0\.0\.1:[1-9]\d+/", out)
    assert "истекло" in out


def test_terminal_creds(monkeypatch):
    assert "bsu-" + "browser setup" not in Path(creds.__file__).read_text(encoding="utf-8")
    save = Mock()
    monkeypatch.setattr(creds, "save_credentials", save)
    monkeypatch.setattr(creds.getpass, "getpass", lambda _: LOGIN["password"])
    assert auth.main(["creds", LOGIN["login"]]) == 0
    save.assert_called_once_with(LOGIN["login"], LOGIN["password"])


@pytest.fixture
def installer(tmp_path):
    script = tmp_path / "install.sh"
    script.write_bytes((ROOT / "install.sh").read_bytes())
    script.chmod(0o755)
    subprocess.run(["bash", "-n", script], check=True)
    home = tmp_path / "test home"
    source = tmp_path / ".agents/skills/bsu-cabinet"
    for path in (home, source, tmp_path / "bsu-cabinet"):
        path.mkdir(parents=True)
    uv = tmp_path / "uv"
    uv.write_text("""#!/bin/bash
set -eu
if [[ $1 == tool && $2 == dir ]]; then echo "${HOME%/}/tools/"; exit 0; fi
[[ $1 == sync && $PWD == */bsu-cabinet ]]
mkdir -p .venv/bin
printf '%s\\n' '#!/bin/bash' '[[ $1 == check ]] && exit "$CHECK"' > .venv/bin/bsu-auth
chmod +x .venv/bin/bsu-auth
touch .venv/bin/bsu-{http,dump,public}
case "${SYNC_CONFLICT:-}" in
    file) printf keep > "$HOME/.local/bin/bsu-public" ;;
    dir) mkdir "$HOME/.claude/skills/bsu-cabinet" ;;
    uv) ln -s "$HOME/tools/custom/bin/bsu-public" "$HOME/.local/bin/bsu-public" ;;
esac
""", encoding="utf-8")
    uv.chmod(0o755)
    env = dict(os.environ, HOME=str(home), PATH=f"{tmp_path}:/usr/bin:/bin", CHECK="1")
    return script, home, source, env


def _assert_skill_links(home, source):
    for parent in (".agents", ".claude"):
        link = home / parent / "skills/bsu-cabinet"
        assert os.readlink(link) == str(source)
        assert link.resolve(strict=True) == source


@pytest.mark.skipif(os.name != "posix", reason="install.sh requires POSIX bash and symlinks")
def test_installer(tmp_path, installer):
    script, home, source, env = installer
    bin_dir = home / ".local/bin"
    skills = home / ".agents/skills"
    login = home / ".bsu-cabinet/login"
    for path in (bin_dir, skills, login.parent):
        path.mkdir(parents=True)
    login.write_text("unchanged", encoding="utf-8")
    legacy = [bin_dir / ("bsu-" + name) for name in ("browser", "cabinet")]
    legacy.extend(
        skills / ("bsu-cabinet-" + name)
        for name in ("login", "individual-plan", "lesson-card")
    )
    for path in legacy:
        path.symlink_to(login)
    (skills / "bsu-cabinet").symlink_to("/nonexistent")
    (bin_dir / "bsu-public").symlink_to(tmp_path / "other/bsu-cabinet/.venv/bin/bsu-public")

    assert (
        subprocess.check_output([script], env=env, text=True)
        .strip()
        .endswith("bsu-auth setup")
    )
    assert all(not path.is_symlink() for path in legacy)
    _assert_skill_links(home, source)
    legacy[0].write_text("keep", encoding="utf-8")
    legacy[2].mkdir()
    env["CHECK"] = "0"
    assert "Сессия активна!" in subprocess.check_output([script], env=env, text=True)
    assert login.read_text(encoding="utf-8") == "unchanged"
    assert legacy[0].read_text(encoding="utf-8") == "keep" and legacy[2].is_dir()
    _assert_skill_links(home, source)
    for name in ("bsu-auth", "bsu-dump", "bsu-http", "bsu-public"):
        link = bin_dir / name
        assert link.is_symlink()
        assert link.resolve(strict=True) == tmp_path / "bsu-cabinet/.venv/bin" / name


@pytest.mark.skipif(os.name != "posix", reason="install.sh requires POSIX bash and symlinks")
@pytest.mark.parametrize("kind", ["file", "dir", "uv"])
def test_installer_rechecks_conflicts_after_sync(installer, kind):
    script, home, _, env = installer
    env["SYNC_CONFLICT"] = kind
    result = subprocess.run([script], check=False, env=env, capture_output=True, text=True)
    dest = home / (".claude/skills/bsu-cabinet" if kind == "dir" else ".local/bin/bsu-public")
    assert result.returncode == 1 and str(dest) in result.stderr
    assert (script.parent / "bsu-cabinet/.venv/bin/bsu-auth").exists()
    assert not os.path.lexists(home / ".local/bin/bsu-auth")  # No partial publication.
    if kind == "dir":
        assert not dest.is_symlink() and list(dest.iterdir()) == []
    elif kind == "file":
        assert not dest.is_symlink() and dest.read_text(encoding="utf-8") == "keep"
    else:
        assert os.readlink(dest) == str(home / "tools/custom/bin/bsu-public")
        assert "uv tool uninstall mo-bsu-cabinet" in result.stderr


@pytest.mark.skipif(os.name != "posix", reason="install.sh requires POSIX bash and symlinks")
def test_installer_rechecks_each_link_during_publication(installer):
    script, home, _, env = installer
    # Insert a competing tool link after the batch check and first publication.
    wrapper = script.parent / "ln"
    wrapper.write_text("""#!/bin/bash
set -eu
/bin/ln "$@"
if [[ $3 == "$HOME/.local/bin/bsu-auth" ]]; then
    /bin/ln -s "$HOME/tools/custom/bin/bsu-http" "$HOME/.local/bin/bsu-http"
fi
""", encoding="utf-8")
    wrapper.chmod(0o755)
    result = subprocess.run([script], check=False, env=env, capture_output=True, text=True)
    dest = home / ".local/bin/bsu-http"
    assert result.returncode == 1 and str(dest) in result.stderr
    assert "uv tool uninstall mo-bsu-cabinet" in result.stderr
    assert os.readlink(dest) == str(home / "tools/custom/bin/bsu-http")


@pytest.mark.skipif(os.name != "posix", reason="install.sh requires POSIX bash and symlinks")
@pytest.mark.parametrize("alias", ["../.agents/skills", "../.agents/./skills", "absolute"])
@pytest.mark.parametrize("trailing_slash", [False, True])
def test_installer_forward_alias(installer, alias, trailing_slash):
    script, home, source, env = installer
    if trailing_slash:
        env["HOME"] += "/"
    (home / ".claude").mkdir()
    skills = home / ".agents/skills"
    if alias == "absolute":
        skills.parent.mkdir()  # Only the last component is missing.
    parent = home / ".claude/skills"
    parent.symlink_to(skills if alias == "absolute" else alias)
    assert not skills.exists()
    for _ in range(2):
        output = subprocess.check_output([script], env=env, text=True)
        assert 'export PATH="$HOME/.local/bin:$PATH"' in output
        assert parent.is_symlink() and parent.resolve(strict=True) == skills
        _assert_skill_links(home, source)


@pytest.mark.skipif(os.name != "posix", reason="install.sh requires POSIX bash and symlinks")
@pytest.mark.parametrize("location,kind", [
    (".claude/skills/bsu-cabinet", "file"),
    (".claude/skills/bsu-cabinet", "dir"),
    (".agents/skills/bsu-cabinet", "dir"),
    (".local/bin/bsu-public", "file"),
    (".local/bin/bsu-public", "dir"),
    (".claude", "file"),
    (".claude/skills", "dangling"),
    (".claude/skills", "dotfiles"),
    (".claude/skills", "missing-intermediate"),
    (".agents/skills", "dangling"),
    (".local/bin/bsu-public", "uv"),
    (".local/bin/bsu-eval", "uv"),
    (".local/bin/bsu-eval", "uv-custom"),
    (".local/bin/bsu-auth", "uv-all"),
])
def test_installer_preflight_no_mutation(installer, location, kind):
    script, home, _, env = installer
    dest = home / location
    if kind == "dotfiles":
        other = home / "dotfiles/.claude"
        other.mkdir(parents=True)
        dest.parent.symlink_to(other, target_is_directory=True)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
    if kind not in ("dotfiles", "missing-intermediate"):
        legacy = home / ".local/bin/bsu-browser"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.symlink_to("legacy")
    if kind == "dotfiles":
        dest.symlink_to("../.agents/skills")
    elif kind == "missing-intermediate":
        dest.symlink_to("../missing/../.agents/skills")
    elif kind == "dir":
        dest.mkdir()
    elif kind == "file":
        dest.write_text("keep", encoding="utf-8")
    elif kind == "dangling":
        dest.symlink_to("../absent")
    elif kind == "uv-custom":
        dest.symlink_to(home / "tools/custom/bin/bsu-eval")
    else:
        names = ["bsu-auth", "bsu-http", "bsu-dump", "bsu-public", "bsu-eval"]
        for name in names if kind == "uv-all" else [dest.name]:
            target = home / "other/tools/mo-bsu-cabinet/bin" / name
            if kind == "uv-all":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
            (dest.parent / name).symlink_to(target)

    def snapshot():
        return {
            p: (p.lstat().st_ino, os.readlink(p) if p.is_symlink() else p.lstat().st_mtime_ns)
            for p in home.rglob("*")
        }

    before = snapshot()
    result = subprocess.run([script], check=False, env=env, capture_output=True, text=True)
    assert result.returncode == 1 and str(dest) in result.stderr
    if kind.startswith("uv"):
        assert "uv tool uninstall mo-bsu-cabinet" in result.stderr
    if dest.name == "bsu-cabinet":
        assert "npx skills remove bsu-cabinet -g" in result.stderr
    assert snapshot() == before
    assert not (script.parent / "bsu-cabinet/.venv").exists()


@pytest.mark.parametrize("filename", GUIDES)
def test_skill_mirrors(filename):
    guide = (DOCS / filename).read_bytes()
    assert guide and guide == (SKILL / filename).read_bytes()
    assert all(p.is_file() and not p.is_symlink() for p in SKILL.iterdir())


def test_shared_markdown_mirrors():
    for path in SKILL.glob("*.md"):
        mirror = DOCS / path.name
        if path.name != "SKILL.md" and mirror.is_file():
            assert path.read_bytes() == mirror.read_bytes(), path.name


@pytest.mark.parametrize("filename", ("SKILL.md", "cabinet-map.md"))
def test_structured_dumps_and_write_guards(filename):
    text = (SKILL / filename).read_text(encoding="utf-8")
    for term in (
        "bsu-dump html", "card_one", "personal_plan", "report_targets", "`rating`",
        "bsu-dump xlsx", "formula_without_cached_value", "bsu-http post",
        "readback_diff", "--verify-get", "--allow-cardone-delete",
        "--allow-head-section", "--allow-locked-plan", "--no-preflight",
    ):
        assert term in text


@pytest.mark.parametrize("filename", ("cabinet-map.md", "individual-plan-guide.md"))
def test_plan_report_endpoints(filename):
    text = (SKILL / filename).read_text(encoding="utf-8")
    for term in (
        "Teacher/PersonalPlanMainSaveResult_A", "Teacher/PersonalPlanMainSaveResult_B",
        "Teacher/PersonalPlanMainSaveAllResult", "personal_plan", "report_targets",
        "formula_without_cached_value", "StatusPlan", "dd-mm-yyyy",
        "--verify-get", "--allow-locked-plan", "readback_diff",
    ):
        assert term in text


@pytest.mark.parametrize("filename", ("SKILL.md", "cabinet-map.md", "lesson-card-guide.md"))
def test_card_one_round_trip_guidance(filename):
    text = (SKILL / filename).read_text(encoding="utf-8")
    for term in (
        "card_one.tables[status][key]", "CardOneSave.Items", "present_statuses",
        "unclassified_rows", "--verify-get", "--allow-cardone-delete", "readback_diff",
    ):
        assert term in text


def _markdown_link_targets(text):
    """Read inline destinations after balanced labels, including nested brackets."""
    depth = 0
    for token in re.finditer(r"\\.|[\[\]]", text):
        if token[0] == "[":
            depth += 1
        elif token[0] == "]" and depth:
            depth -= 1
            if not text.startswith("(", token.end()):
                continue
            tail = text[token.end() + 1:].lstrip()
            if tail.startswith("<"):
                yield tail[1:].partition(">")[0]
                continue
            # A bare destination ends at whitespace (optional title) or the outer ')'.
            parens = 0
            for i, char in enumerate(tail):
                if char.isspace() or (char == ")" and not parens):
                    yield tail[:i]
                    break
                if char == "(":
                    parens += 1
                elif char == ")":
                    parens -= 1


def _assert_local_links(text, directory):
    for target in _markdown_link_targets(text):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        relative = unquote(target.partition("#")[0])
        assert not relative.startswith("/") and "\\" not in relative
        assert ".." not in Path(relative).parts, f"escaping link: {target}"
        resolved = (directory / relative).resolve(strict=True)
        assert resolved.is_relative_to(SKILL) and resolved.is_file()


@pytest.mark.parametrize("link", ["[guide [EN]](../outside.md)", "[guide [EN]](<../outside.md>)"])
def test_nested_label_cannot_hide_escaping_link(link):
    assert list(_markdown_link_targets(link)) == ["../outside.md"]
    with pytest.raises(AssertionError, match="escaping link"):
        _assert_local_links(link, SKILL)


def test_skill_self_contained():
    assert [p for p in ROOT.rglob("SKILL.md") if not {".venv", ".git"}.intersection(p.parts)] == [SKILL / "SKILL.md"]
    assert {p.name for p in SKILL.iterdir()} == {"SKILL.md", *GUIDES}
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    header, end, _ = text.partition("\n---\n")
    assert end and header == (
        '---\nname: bsu-cabinet\ndescription: "Кабинет преподавателя БГУ (teacher-cabinet.bsu.by), '
        'вход по SMS, индивидуальный план (учебная нагрузка, НИР, методработа), рейтинг ППС, '
        'карточки занятий / КАР, расписание ФПМИ и поиск программ и публикаций в ЭБ БГУ."'
    )
    for path in SKILL.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        assert "docs/bsu-cabinet/" not in text
        _assert_local_links(text, path.parent)


def test_claude_plugin_manifests():
    directory = ROOT / ".claude-plugin"
    plugin = json.loads((directory / "plugin.json").read_text(encoding="utf-8"))
    marketplace = json.loads((directory / "marketplace.json").read_text(encoding="utf-8"))
    assert marketplace["name"] == "bsu-cabinet-skill"
    (entry,) = marketplace["plugins"]
    assert entry["name"] == plugin["name"] == "bsu-cabinet"
    assert entry["source"] == "./"
    assert not {"strict", "skills", "version"}.intersection(entry)
    project = tomllib.loads((ROOT / "bsu-cabinet/pyproject.toml").read_text(encoding="utf-8"))
    assert plugin["version"] == project["project"]["version"]
    assert marketplace["metadata"]["version"] == plugin["version"]
    lock = tomllib.loads((ROOT / "bsu-cabinet/uv.lock").read_text(encoding="utf-8"))
    (package,) = [p for p in lock["package"] if p["name"] == project["project"]["name"]]
    assert package["version"] == plugin["version"]
    assert plugin["skills"] == ["./.agents/skills/bsu-cabinet"]
    (relative,) = plugin["skills"]
    assert ".." not in relative and "\\" not in relative
    directory = (ROOT / relative).resolve(strict=True)
    assert directory == SKILL and directory.is_relative_to(ROOT)
    assert (directory / "SKILL.md").is_file()
    for profile in (marketplace["owner"], plugin["author"]):
        assert profile["name"] == "amidrent" and "@" not in json.dumps(profile)


def test_no_retired_workflows():
    retired = re.compile(rb"mo-cabinet\s+card-plan|row_to_plan_fields", re.IGNORECASE)
    for tree in (ROOT / "docs", ROOT / ".agents"):
        for path in tree.rglob("*"):
            if path.is_file():
                assert not retired.search(path.read_bytes()), path.relative_to(ROOT)
    lessons = (DOCS / "lesson-card-guide.md").read_text(encoding="utf-8")
    for term in (
        "bsu-public schedule-index",
        "bsu-public schedule-find",
        "explicitDates",
        "--exceptions",
        "exception-collision",
        "ordinal",
    ):
        assert term in lessons
    assert "bsu-dump xlsx" in (DOCS / "individual-plan-guide.md").read_text(encoding="utf-8")


def test_documented_entry_points():
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for text in (skill, (DOCS / "runbook.md").read_text(encoding="utf-8"), readme):
        for name in (
            'uv tool install "git+https://github.com/amidrent/bsu-cabinet-skill.git#subdirectory=bsu-cabinet"',
            "uv tool update-shell",
            "uv tool dir --bin",
            "uv tool upgrade mo-bsu-cabinet",
            "bsu-auth",
            "bsu-http",
            "bsu-dump",
            "bsu-public",
            "public-sources.md",
        ):
            assert name in text
    for guide in GUIDES:
        assert f"({guide})" in skill
    for command in (
        "npx skills add amidrent/bsu-cabinet-skill -g",
        "/plugin marketplace add amidrent/bsu-cabinet-skill",
        "/plugin install bsu-cabinet@bsu-cabinet-skill",
    ):
        assert command in readme
    assert "Никогда не запускай `./install.sh` из кэша плагина" in skill
    assert "plugins/cache" in skill
    for term in ("BSU_STATE_DIR", "cache/public/", "Git", "--no-cache"):
        assert term in skill


@pytest.fixture(scope="module")
def inventory():
    cli = shutil.which("bsu-public", path=str(Path(sys.executable).parent))
    assert cli is not None
    doc = json.loads(subprocess.check_output([cli, "sources"]))
    assert doc["schema"] == "bsu.sources/1" and doc["status"] == "ok"
    data = doc["data"]
    sources = {entry["id"]: entry for entry in data["sources"]}
    assert len(sources) == len(data["sources"])
    assert {entry["category"] for entry in sources.values()} == {
        "schedules",
        "elib",
        "curricula",
        "calendar",
        "regulations",
        "departments",
    }
    guide = (DOCS / "public-sources.md").read_text(encoding="utf-8")
    for entry in sources.values():
        for field in ("url", "access", "verified_on"):
            assert entry[field] and entry[field] in guide
        assert (
            entry["id"]
            and entry["title"]
            and entry["command_hint"]
            and entry["disposition"]
        )
    return guide, sources, data["departments"]


def check_details(guide, entry, *terms):
    details = " ".join((entry["title"], entry["command_hint"], entry["disposition"]))
    for term in terms:
        assert term in guide
        assert term in details, entry["id"]


def test_schedules_and_browser_routes(inventory):
    guide, sources, _ = inventory
    drive = sources["drive"]
    assert drive["category"] == "schedules" and drive["access"] == "cli_automated"
    assert (
        drive["url"]
        == "https://drive.google.com/drive/folders/1VBpxem-8KE3CBgEG5l0AI9PGAuojAl_P"
    )
    check_details(
        guide,
        drive,
        "1–4",
        "HTTP 200",
        "bsu-public schedule-index",
        "bsu-public schedule-find",
    )

    routes = {
        "bells": ("schedules", "main/students/schedules"),
        "courses": ("curricula", "main/students/content"),
        "semester": ("calendar", "main/education/process"),
        "directory": ("departments", "departments"),
    }
    for key, (category, path) in routes.items():
        entry = sources[key]
        assert entry["category"] == category and entry["access"] == "browser_only_tls"
        assert entry["url"] == f"https://fpmi.bsu.by/ru/{path}"
        for term in ("GlobalSign RSA OV SSL CA 2018", "AIA", "TLS", "браузер"):
            assert term in guide and term in entry["disposition"]

    check_details(
        guide,
        sources["bells"],
        "Магистратура",
        "рус./англ.",
        "звонки",
        "2026–2027",
        "08:15–09:40",
        "09:50–11:15",
        "11:25–12:50",
        "13:15–14:40",
        "14:50–16:15",
        "16:25–17:50",
        "18:10–19:35",
        "19:45–21:10",
    )


def test_elib_communities_and_curricula(inventory):
    guide, sources, _ = inventory
    elib = sources["elib"]
    assert elib["category"] == "elib" and elib["access"] == "cli_automated"
    assert elib["url"] == "https://elib.bsu.by"
    check_details(
        guide,
        elib,
        "DSpace 6 JSPUI",
        "Keep-Alive",
        "1,5 с",
        "кэш",
        "bsu-public elib-search",
        "--author",
        "--year",
        "--type",
        "bsu-public elib-item",
        "--extract-pdf",
    )

    communities = {
        "fpmi": 84,
        "fpmi-edu": 6627,
        "fpmi-pub": 6614,
        "fpmi-mag": 151317,
        "fpmi-practice": 326654,
        "fpmi-gek": 327855,
        "niippmi": 18851,
    }
    specialties = {
        "6639": "Прикладная математика",
        "6640": "Информатика",
        "6644": "Прикладная информатика",
        "6645": "Кибербезопасность",
    }
    for key in (*communities, *specialties):
        entry = sources[key]
        handle = f"123456789/{communities.get(key, key)}"
        url = f"https://elib.bsu.by/handle/{handle}"
        assert entry["url"] == url and entry["access"] == "cli_automated"
        assert "HTTP 200" in entry["disposition"]
        (row,) = [line for line in guide.splitlines() if f"({url})" in line]
        assert entry["title"] in row
        if key in communities:
            assert entry["category"] == "elib" and f"`{key}`" in row
            assert (
                f"bsu-public elib-search --community {key} --query"
                in entry["command_hint"]
            )
        else:
            assert (
                entry["category"] == "curricula" and entry["title"] == specialties[key]
            )
            assert (
                f"bsu-public elib-search --community {handle} --query"
                in entry["command_hint"]
            )
            assert entry["command_hint"] in row


def test_calendar_and_regulations(inventory):
    guide, sources, _ = inventory
    check_details(
        guide,
        sources["semester"],
        "Кураторский час 01.09.2026",
        "не определяет границы семестра или чётность недели",
        "сессий и каникул",
        "одним вопросом",
        "--from",
        "--to",
        "--even-week-start",
    )

    rules = sources["rules"]
    assert (
        rules["category"] == "regulations" and rules["access"] == "manual_disposition"
    )
    assert rules["url"] == "https://bsu.by/" and rules["verified_on"] == "2026-12-16"
    check_details(
        guide,
        rules,
        "https://bsu.by/employee/",
        "https://elib.bsu.by/handle/123456789/208133",
        'bsu-public elib-search --query "индивидуальный план преподавателя"',
        "ШТ",
        "cabinet-map.md",
        "individual-plan-guide.md",
        "price/unit",
        "/RatingPTS/DataInput",
        "bsu-dump html",
        "HTTP 200",
        "HTTP 404",
        "приказ ректора",
        "на портале БГУ",
        "запросите PDF у преподавателя",
    )
    for path in ("main.aspx?guid=3491", "upload/infocenter/99-od_28022025.pdf"):
        url = f"https://bsu.by/{path}"
        assert url in rules["disposition"]
        assert any(url in line and "HTTP 404" in line for line in guide.splitlines())


def test_department_navigation_and_freetext(inventory):
    guide, sources, departments = inventory
    for term in (
        "https://bsu.by/structure/faculties/",
        "https://edufpmi.bsu.by",
        "Moodle",
    ):
        assert term in guide and term in sources["directory"]["disposition"]
    assert (
        "полнотекстовый поиск" in guide and "нет отдельного фасета `publisher`" in guide
    )
    assert "поле `publisher` через `bsu-public elib-item <handle>`" in guide
    expected = {
        "БМИ": "биомедицинской информатики",
        "ВМ": "вычислительной математики",
        "ДМА": "дискретной математики и алгоритмики",
        "ИСУ": "информационных систем управления",
        "КТС": "компьютерных технологий и систем",
        "ММАД": "математического моделирования и анализа данных",
        "МОУ": "математических основ управления",
        "МСС": "многопроцессорных систем и сетей",
        "ТВиМС": "теории вероятностей и математической статистики",
        "ТП": "технологий программирования",
        "ФМиИС": "фундаментальной математики и интеллектуальных систем",
    }
    directory = "https://fpmi.bsu.by/ru/departments"
    assert len(departments) == len({d["id"] for d in departments}) == 11
    assert {d["short_code"] for d in departments} == expected.keys()
    for dept in departments:
        code = dept["short_code"]
        name = f"Кафедра {expected[code]}"
        query = f'bsu-public elib-search --community fpmi --query "{name}"'
        assert dept["name"] == name and dept["directory_url"] == directory
        assert (
            dept["access"] == "browser_only_tls" and dept["elib_freetext_hint"] == query
        )
        steps = " ".join(dept["navigation_steps"])
        assert directory in steps and "браузере" in steps and name in steps
        for term in (
            "AIA",
            "TLS",
            "Поиск по тексту",
            "фильтра publisher нет",
            "Сверьте publisher через bsu-public elib-item",
        ):
            assert term in dept["disposition"]
        (row,) = [line for line in guide.splitlines() if line.startswith(f"| {code} |")]
        assert f"[{name}]({directory})" in row and query in row
