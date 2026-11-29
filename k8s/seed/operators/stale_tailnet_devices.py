import json
from typing import Callable

from k8s.seed.pipeline import Operator


_K8S_TAG = "tag:k8s"
_ADMIN_MACHINES_URL = "https://login.tailscale.com/admin/machines"

_PeerFilter = Callable[[dict], bool]


class StaleTailnetDevices(Operator):
    def setup(self, deps: dict) -> None:
        _wait_until_removed(deps["connection"], _is_offline_cluster_device)

    def teardown(self, deps: dict) -> None:
        _wait_until_removed(deps["connection"], _is_cluster_device)


def _is_cluster_device(peer: dict) -> bool:
    tags = peer.get("Tags") or []
    return _K8S_TAG in tags


def _is_offline_cluster_device(peer: dict) -> bool:
    cluster_device = _is_cluster_device(peer)
    online = peer.get("Online", False)
    return cluster_device and not online


def _wait_until_removed(connection, is_stale: _PeerFilter) -> None:
    devices = _stale_devices(connection, is_stale)
    while devices:
        device_list = ", ".join(devices)
        input(
            f"\nThe tailnet still holds devices of a previous cluster: {device_list}.\n"
            f"The next cluster's devices would collide with them and come up as *-1 copies.\n"
            f"  1. Open {_ADMIN_MACHINES_URL}\n"
            f"  2. Delete those machines. Keep robolab-head and your own machines.\n"
            f"Press Enter when done to check again... "
        )
        devices = _stale_devices(connection, is_stale)


def _stale_devices(connection, is_stale: _PeerFilter) -> list[str]:
    result = connection.sudo("tailscale status --json", hide=True)
    status = json.loads(result.stdout)
    peers_by_id = status.get("Peer") or {}
    peers = peers_by_id.values()
    names = [_machine_name(peer) for peer in peers if is_stale(peer)]
    sorted_names = sorted(names)
    return sorted_names


def _machine_name(peer: dict) -> str:
    dns_name = peer.get("DNSName") or ""
    labels = dns_name.split(".", 1)
    host_name = peer.get("HostName") or ""
    machine_name = labels[0] or host_name
    return machine_name
