from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from k8s.seed.operators.tailscale_hostname import TailscaleHostname


def _status(self_name: str, peers_by_name: dict[str, dict] | None = None) -> str:
    """Build a tailscale status --json payload with Self.HostName + optional peers."""
    peers = {
        f"key-{i}": {"HostName": name, **info}
        for i, (name, info) in enumerate((peers_by_name or {}).items())
    }
    return json.dumps({"Self": {"HostName": self_name}, "Peer": peers})


class _FakeConnection:
    """Records every sudo() call and returns scripted stdout for tailscale status."""

    def __init__(self, status_payload: str):
        self.host = "test-host"
        self._status_payload = status_payload
        self.sudo_calls: list[str] = []

    def sudo(self, cmd: str, hide: bool = False):
        self.sudo_calls.append(cmd)
        if cmd == "tailscale status --json":
            return SimpleNamespace(stdout=self._status_payload)
        return SimpleNamespace(stdout="")


class TestTailscaleHostnameRename(unittest.TestCase):
    """Renaming this machine to robolab-head only happens when the name is free."""

    def test_renames_when_no_peer_holds_robolab_head(self) -> None:
        """Stock hostname + nobody else owns robolab-head -> rename runs."""
        c = _FakeConnection(_status(self_name="spark-40f4", peers_by_name={
            "piotrs-macbook-pro": {"ID": "1", "OS": "macOS", "Online": True},
        }))
        TailscaleHostname().setup({"connection": c})
        self.assertIn("tailscale set --hostname=robolab-head", c.sudo_calls)

    def test_no_rename_when_self_already_robolab_head(self) -> None:
        """Idempotent: re-running setup on a head already named robolab-head is a no-op."""
        c = _FakeConnection(_status(self_name="robolab-head"))
        TailscaleHostname().setup({"connection": c})
        self.assertNotIn(
            "tailscale set --hostname=robolab-head",
            c.sudo_calls,
            "Must not re-issue the rename when the machine already owns the name.",
        )

    def test_no_rename_when_another_peer_holds_robolab_head(self) -> None:
        """An online stale robolab-head device blocks the rename to avoid -1 suffix."""
        c = _FakeConnection(_status(self_name="spark-40f4", peers_by_name={
            "robolab-head": {"ID": "stale-id", "OS": "linux", "Online": True},
        }))
        TailscaleHostname().setup({"connection": c})
        self.assertNotIn(
            "tailscale set --hostname=robolab-head",
            c.sudo_calls,
            "Must skip rename when a different device already holds robolab-head.",
        )

    def test_no_rename_when_offline_peer_holds_robolab_head(self) -> None:
        """Offline orphan in the admin panel still blocks the rename -- it would auto-suffix."""
        c = _FakeConnection(_status(self_name="spark-40f4", peers_by_name={
            "robolab-head": {"ID": "stale-id", "OS": "linux", "Online": False},
        }))
        TailscaleHostname().setup({"connection": c})
        self.assertNotIn(
            "tailscale set --hostname=robolab-head",
            c.sudo_calls,
            "Offline stale entries also cause auto-suffix; must skip rename.",
        )


class TestTailscaleHostnameLeavesOtherTagsAlone(unittest.TestCase):
    """ray and tailscale-operator tagged devices are out of scope for setup."""

    def test_rename_runs_even_when_ray_peer_exists(self) -> None:
        """A pre-existing ray tag must NOT block the robolab-head rename."""
        c = _FakeConnection(_status(self_name="spark-40f4", peers_by_name={
            "ray": {"ID": "ray-id", "OS": "linux", "Online": False},
        }))
        TailscaleHostname().setup({"connection": c})
        self.assertIn("tailscale set --hostname=robolab-head", c.sudo_calls)

    def test_rename_runs_even_when_tailscale_operator_peer_exists(self) -> None:
        """A pre-existing tailscale-operator tag must NOT block the rename."""
        c = _FakeConnection(_status(self_name="spark-40f4", peers_by_name={
            "tailscale-operator": {"ID": "op-id", "OS": "linux", "Online": False},
        }))
        TailscaleHostname().setup({"connection": c})
        self.assertIn("tailscale set --hostname=robolab-head", c.sudo_calls)

    def test_operator_never_issues_commands_for_ray_or_tailscale_operator(self) -> None:
        """Sanity: only `tailscale status --json` and the single rename ever get sudo'd."""
        c = _FakeConnection(_status(self_name="spark-40f4", peers_by_name={
            "ray": {"ID": "ray-id", "OS": "linux", "Online": False},
            "tailscale-operator": {"ID": "op-id", "OS": "linux", "Online": False},
        }))
        TailscaleHostname().setup({"connection": c})
        self.assertEqual(
            c.sudo_calls,
            ["tailscale status --json", "tailscale set --hostname=robolab-head"],
        )
