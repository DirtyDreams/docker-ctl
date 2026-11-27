"""Hook zgody: mutacje eskalują, odczyt nie. Sprawdzane na prawdziwym dispatcherze."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("hermes_plugin_docker_ctl", _HERE.parent / "__init__.py")
plug = importlib.util.module_from_spec(_spec)
import sys
sys.modules["hermes_plugin_docker_ctl"] = plug
_spec.loader.exec_module(plug)


def test_mutation_requests_approval_with_per_action_rule():
    d = plug._gate_mutations("docker_action", {"container": "redis", "action": "stop"})
    assert d["action"] == "approve"
    assert "redis" in d["message"] and "stop" in d["message"]
    assert d["rule_key"] == "docker_action:stop"


def test_start_and_stop_have_separate_rules():
    a = plug._gate_mutations("docker_action", {"container": "x", "action": "start"})
    b = plug._gate_mutations("docker_action", {"container": "x", "action": "stop"})
    assert a["rule_key"] != b["rule_key"]


@pytest.mark.parametrize("tool", ["docker_status", "docker_containers", "docker_logs",
                                 "docker_health", "docker_images"])
def test_reads_are_not_gated(tool):
    assert plug._gate_mutations(tool, {"container": "redis"}) is None


def test_gate_survives_missing_args():
    d = plug._gate_mutations("docker_action", None)
    assert d["action"] == "approve" and "?" in d["message"]


def test_scope_includes_cli_parity_tools():
    """Zakres rozszerzony świadomie (decyzja z wywiadu): run/create/rm/prune + compose.

    Bramka musi więc obejmować KAŻDĄ z nowych mutacji, a odczyty compose zostać wolne.
    """
    mutating = {"docker_run", "docker_create", "docker_rm", "docker_prune",
                "docker_compose_up", "docker_compose_down", "docker_pull"}
    assert mutating <= set(plug.MUTATING_TOOLS), "mutacja poza bramką"
    for tool in mutating:
        directive = plug._gate_mutations(tool, {"path": "/x/docker-compose.yml", "image": "alpine",
                                               "ref": "alpine", "target": "containers"})
        assert directive and directive["action"] == "approve", tool
    for tool in ("docker_compose_ps", "docker_compose_logs", "docker_compose_config",
                 "docker_pull_status"):
        assert plug._gate_mutations(tool, {"path": "/x"}) is None, tool


def test_prune_message_carries_counted_summary(monkeypatch):
    """Człowiek zatwierdza liczbę i rozmiar, nie słowo „prune"."""
    monkeypatch.setattr(plug.dc, "prune_summary",
                        lambda t: {"target": t, "count": 3, "size_mb": 412.5})
    d = plug._gate_mutations("docker_prune", {"target": "images"})
    assert "3 szt." in d["message"] and "412.5 MB" in d["message"]
    assert "prune images" in d["rule_key"]


def test_new_read_tools_are_not_gated():
    for tool in ("docker_volumes", "docker_networks", "docker_usage", "docker_inspect"):
        assert plug._gate_mutations(tool, {"container": "redis"}) is None, tool


def test_exec_is_gated_per_command():
    """Zgoda na `ls` nie może przepuścić `rm` — rule_key musi nieść polecenie."""
    ls = plug._gate_mutations("docker_exec", {"container": "c1", "cmd": ["ls", "-la"]})
    rm = plug._gate_mutations("docker_exec", {"container": "c1", "cmd": ["rm", "-rf", "/"]})
    assert ls["action"] == "approve" and rm["action"] == "approve"
    assert ls["rule_key"] != rm["rule_key"]
    assert "ls" in ls["rule_key"] and "rm" in rm["rule_key"]


def test_exec_rule_key_carries_full_argv():
    """Przy `cmd[:2]` dwa różne `sh -c ...` miały ten sam rule_key — jedna zgoda
    „always" otwierała wszystkie późniejsze polecenia shella."""
    a = plug._gate_mutations("docker_exec", {"container": "c", "cmd": ["sh", "-c", "rm -rf /data"]})
    b = plug._gate_mutations("docker_exec", {"container": "c", "cmd": ["sh", "-c", "ls /tmp"]})
    assert a["rule_key"] != b["rule_key"]
    assert "rm -rf /data" in a["rule_key"]
    assert "rm -rf /data" in a["message"], "człowiek musi widzieć, co zatwierdza"


def test_exec_message_shows_the_whole_command():
    long = plug._gate_mutations(
        "docker_exec", {"container": "c", "cmd": ["cat", "/etc/hostname", "and-more-tail"]})
    assert "and-more-tail" in long["message"]


def test_all_declared_tools_registered_with_schema():
    registered = []

    class Ctx:
        def register_tool(self, **kw):
            registered.append(kw["name"])

        def register_hook(self, *a, **k):
            pass

    plug.register(Ctx())
    assert registered, "brak zarejestrowanych narzędzi"
    # każdy zarejestrowany ma schemat i handler
    for name in registered:
        assert name in plug.SCHEMAS, name
        assert callable(getattr(plug, name, None)), name
    assert set(registered) == set(plug.SCHEMAS), "schemat i rejestracja się rozjechały"


def test_mutating_tools_cover_every_destructive_path():
    assert {"docker_action", "docker_exec", "docker_run", "docker_create",
            "docker_rm", "docker_prune", "docker_pull",
            "docker_compose_up", "docker_compose_down"} == set(plug.MUTATING_TOOLS)


def test_raw_inspect_is_gated_but_redacted_is_not():
    """`?raw=true` oddaje sekrety, więc musi przejść tę samą bramkę co mutacje."""
    assert plug._gate_mutations("docker_inspect", {"container": "camofox"}) is None
    d = plug._gate_mutations("docker_inspect", {"container": "camofox", "raw": True})
    assert d["action"] == "approve"
    assert d["rule_key"] == "docker_inspect:raw inspect"
    assert "camofox" in d["message"]
