from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from k8s.seed.operators.stale_tailnet_devices import StaleTailnetDevices


def _peer(machine_name: str, tags: list[str] | None, online: bool) -> dict:
    host_name = machine_name.removesuffix("-1")
    return {
        "HostName": host_name,
        "DNSName": f"{machine_name}.tailnet.ts.net.",
        "Tags": tags,
        "Online": online,
    }


def _status(*peers: dict) -> str:
    peers_by_id = {f"key-{index}": peer for index, peer in enumerate(peers)}
    status = {"Self": {"HostName": "robolab-head"}, "Peer": peers_by_id}
    payload = json.dumps(status)
    return payload


class _ScriptedConnection:
    def __init__(self, *status_payloads: str):
        self._status_payloads = list(status_payloads)
        self.status_reads = 0
        self.commands: list[tuple[str, bool]] = []

    def sudo(self, cmd: str, hide: bool = False) -> SimpleNamespace:
        self.commands.append((cmd, hide))
        last_index = len(self._status_payloads) - 1
        index = min(self.status_reads, last_index)
        payload = self._status_payloads[index]
        self.status_reads += 1
        return SimpleNamespace(stdout=payload)


_OWN_MACHINES = (
    _peer("robolab-head", None, online=True),
    _peer("spark-40f4", None, online=True),
    _peer("someones-laptop", [], online=False),
)
_PREVIOUS_CLUSTER = (
    _peer("ray", ["tag:k8s"], online=False),
    _peer("tailscale-operator", ["tag:k8s"], online=False),
)
_RUNNING_CLUSTER = (
    _peer("ray-1", ["tag:k8s"], online=True),
    _peer("tailscale-operator-1", ["tag:k8s"], online=True),
)


class TestStaleTailnetDevicesSetup(unittest.TestCase):
    def test_continues_without_pausing_when_the_tailnet_is_clean(self) -> None:
        connection = _ScriptedConnection(_status(*_OWN_MACHINES))
        with mock.patch("builtins.input") as prompt:
            StaleTailnetDevices().setup({"connection": connection})
        prompt.assert_not_called()
        self.assertEqual(connection.commands, [("tailscale status --json", True)])

    def test_pauses_until_the_previous_clusters_devices_are_deleted(self) -> None:
        connection = _ScriptedConnection(
            _status(*_OWN_MACHINES, *_PREVIOUS_CLUSTER),
            _status(*_OWN_MACHINES, *_PREVIOUS_CLUSTER[:1]),
            _status(*_OWN_MACHINES),
        )
        with mock.patch("builtins.input") as prompt:
            StaleTailnetDevices().setup({"connection": connection})
        self.assertEqual(prompt.call_count, 2)
        first_prompt = prompt.call_args_list[0].args[0]
        self.assertIn("ray, tailscale-operator.", first_prompt)
        self.assertIn("https://login.tailscale.com/admin/machines", first_prompt)
        self.assertEqual(connection.status_reads, 3)

    def test_leaves_a_running_clusters_online_devices_alone(self) -> None:
        connection = _ScriptedConnection(_status(*_OWN_MACHINES, *_RUNNING_CLUSTER))
        with mock.patch("builtins.input") as prompt:
            StaleTailnetDevices().setup({"connection": connection})
        prompt.assert_not_called()

    def test_names_only_the_offline_devices_next_to_a_running_cluster(self) -> None:
        connection = _ScriptedConnection(
            _status(*_OWN_MACHINES, *_PREVIOUS_CLUSTER, *_RUNNING_CLUSTER),
            _status(*_OWN_MACHINES, *_RUNNING_CLUSTER),
        )
        with mock.patch("builtins.input") as prompt:
            StaleTailnetDevices().setup({"connection": connection})
        first_prompt = prompt.call_args_list[0].args[0]
        self.assertIn("ray, tailscale-operator.", first_prompt)
        prompt_lines = first_prompt.split("\n")
        device_line = prompt_lines[1]
        self.assertNotIn("-1", device_line)


class TestStaleTailnetDevicesTeardown(unittest.TestCase):
    def test_pauses_until_every_cluster_device_is_deleted_online_or_not(self) -> None:
        connection = _ScriptedConnection(
            _status(*_OWN_MACHINES, *_RUNNING_CLUSTER),
            _status(*_OWN_MACHINES),
        )
        with mock.patch("builtins.input") as prompt:
            StaleTailnetDevices().teardown({"connection": connection})
        self.assertEqual(prompt.call_count, 1)
        first_prompt = prompt.call_args_list[0].args[0]
        self.assertIn("ray-1, tailscale-operator-1.", first_prompt)

    def test_continues_without_pausing_when_the_tailnet_is_clean(self) -> None:
        connection = _ScriptedConnection(_status(*_OWN_MACHINES))
        with mock.patch("builtins.input") as prompt:
            StaleTailnetDevices().teardown({"connection": connection})
        prompt.assert_not_called()


if __name__ == "__main__":
    unittest.main()
