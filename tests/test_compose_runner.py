"""Compose runner: walidacja ścieżki i wywołanie bez shella — bez prawdziwego Dockera.

`subprocess.run` jest podmieniany, więc test nie potrzebuje ani binarki, ani projektu.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("compose_runner", _HERE.parent / "compose_runner.py")
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)


@pytest.fixture()
def project(tmp_path, monkeypatch):
    """Projekt w dozwolonym korzeniu; korzeń podmieniony na tmp_path."""
    root = tmp_path / "Work"
    root.mkdir()
    proj = root / "demo"
    proj.mkdir()
    compose = proj / "docker-compose.yml"
    compose.write_text("services:\n  web:\n    image: nginx\n")
    monkeypatch.setattr(cr, "ALLOWED_ROOTS", (root,))
    return compose


def test_missing_file_is_invalid_path(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "ALLOWED_ROOTS", (tmp_path,))
    with pytest.raises(cr.ComposeError) as err:
        cr.check_project_file(str(tmp_path / "nie-ma.yml"))
    assert err.value.kind == "invalid_path"


def test_wrong_extension_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "ALLOWED_ROOTS", (tmp_path,))
    bad = tmp_path / "compose.txt"
    bad.write_text("x")
    with pytest.raises(cr.ComposeError) as err:
        cr.check_project_file(str(bad))
    assert err.value.kind == "invalid_path"


def test_path_outside_roots_rejected(tmp_path, monkeypatch):
    """`../` nie może wyprowadzić poza dozwolony korzeń — realpath, nie string."""
    root = tmp_path / "Work"
    root.mkdir()
    outside = tmp_path / "tajne"
    outside.mkdir()
    (outside / "docker-compose.yml").write_text("services: {}")
    monkeypatch.setattr(cr, "ALLOWED_ROOTS", (root,))
    with pytest.raises(cr.ComposeError) as err:
        cr.check_project_file(str(outside / "docker-compose.yml"))
    assert err.value.kind == "invalid_path"
    with pytest.raises(cr.ComposeError):
        cr.check_project_file(str(root / ".." / "tajne" / "docker-compose.yml"))


def test_ps_parses_json_lines(project, monkeypatch):
    calls = []

    class Done:
        returncode = 0
        stdout = '{"Service":"web","State":"running"}\n{"Service":"db","State":"exited"}\n'
        stderr = ""

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return Done()

    monkeypatch.setattr(cr.subprocess, "run", fake_run)
    monkeypatch.setattr(cr, "binary", lambda: "/usr/bin/docker")
    rows = cr.ps(str(project))
    assert [r["Service"] for r in rows] == ["web", "db"]
    cmd, kw = calls[0]
    assert cmd[:4] == ["/usr/bin/docker", "compose", "-f", str(project.resolve())]
    assert "shell" not in kw, "shell=True byłby wstrzyknięciem"

def test_failure_carries_stderr_as_message(project, monkeypatch):
    class Done:
        returncode = 1
        stdout = ""
        stderr = "no such service: nope"

    monkeypatch.setattr(cr.subprocess, "run", lambda *a, **k: Done())
    monkeypatch.setattr(cr, "binary", lambda: "/usr/bin/docker")
    with pytest.raises(cr.ComposeError) as err:
        cr.logs(str(project), service="nope")
    assert "no such service" in str(err.value)


def test_missing_binary_says_compose_missing(project, monkeypatch):
    monkeypatch.setattr(cr, "binary", lambda: (_ for _ in ()).throw(
        cr.ComposeError("nie znaleziono binarki docker", "compose_missing", "zainstaluj")))
    with pytest.raises(cr.ComposeError) as err:
        cr.config(str(project))
    assert err.value.kind == "compose_missing"


def test_up_and_down_pass_expected_flags(project, monkeypatch):
    seen = []

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return Done()

    monkeypatch.setattr(cr.subprocess, "run", fake_run)
    monkeypatch.setattr(cr, "binary", lambda: "/usr/bin/docker")
    cr.up(str(project), detach=True)
    cr.down(str(project), volumes=True)
    assert seen[0][-1] == "--detach"
    assert seen[1][-1] == "--volumes"


# ------------------------------------------------------- wykrywanie projektów

@pytest.fixture()
def two_projects(tmp_path):
    root = tmp_path / "Work"
    for name in ("alfa", "beta"):
        d = root / name
        d.mkdir(parents=True)
        (d / "docker-compose.yml").write_text("services: {}\n")
    return root


def test_discover_finds_projects_under_roots(two_projects):
    rows = cr.discover_projects((two_projects,))
    assert [r["name"] for r in rows] == ["alfa", "beta"]
    assert all(r["path"].endswith("docker-compose.yml") for r in rows)
    assert all(Path(r["path"]).is_file() for r in rows)


def test_discover_skips_unreadable_directory(tmp_path, two_projects):
    """Jeden katalog bez prawa odczytu nie może wywrócić całej listy (RF2)."""
    blocked = two_projects / "zablokowany"
    blocked.mkdir()
    (blocked / "docker-compose.yml").write_text("services: {}\n")
    blocked.chmod(0o000)
    try:
        rows = cr.discover_projects((two_projects,))
    finally:
        blocked.chmod(0o755)
    assert [r["name"] for r in rows] == ["alfa", "beta"], "lista ma przetrwać zły katalog"


def test_discover_respects_depth(tmp_path):
    deep = tmp_path / "a" / "b" / "c" / "d"
    deep.mkdir(parents=True)
    (deep / "docker-compose.yml").write_text("services: {}\n")
    assert cr.discover_projects((tmp_path,), depth=2) == []
    assert [r["name"] for r in cr.discover_projects((tmp_path,), depth=6)] == ["d"]


def test_discover_ignores_hidden_and_nested_node_modules(two_projects):
    hidden = two_projects / ".ukryty"
    hidden.mkdir()
    (hidden / "docker-compose.yml").write_text("services: {}\n")
    nm = two_projects / "alfa" / "node_modules"
    nm.mkdir()
    (nm / "docker-compose.yml").write_text("services: {}\n")
    rows = cr.discover_projects((two_projects,))
    assert [r["name"] for r in rows] == ["alfa", "beta"]


def test_projects_uses_cache(monkeypatch, two_projects):
    calls = []
    real = cr.discover_projects
    monkeypatch.setattr(cr, "discover_projects",
                        lambda roots=None, depth=cr.DISCOVERY_DEPTH: calls.append(1) or real(roots, depth))
    monkeypatch.setattr(cr, "_DISCOVERY_CACHE", (0.0, []))
    first = cr.projects((two_projects,))
    second = cr.projects((two_projects,))
    assert first == second and len(calls) == 1, "drugie wołanie ma iść z cache"


def test_variant_files_are_discovered_and_named_apart(tmp_path):
    """`inToTheDarkness` ma `docker-compose.yml` i `.dev.yml` — oba muszą być widoczne
    i mieć różne etykiety, inaczej panel pokazuje dwie identyczne pozycje."""
    d = tmp_path / "inToTheDarkness"
    d.mkdir()
    (d / "docker-compose.yml").write_text("services: {}\n")
    (d / "docker-compose.dev.yml").write_text("services: {}\n")
    (d / "notes.yaml").write_text("nie compose\n")
    rows = cr.discover_projects((tmp_path,))
    names = sorted(r["name"] for r in rows)
    assert names == ["inToTheDarkness", "inToTheDarkness (dev)"], names
