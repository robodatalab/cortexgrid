"""TailscaleHostname -- manages this cluster's identities on the tailnet.

Setup: names the head's Tailscale machine robolab-head.
    The terraform/tailnet-dns module CNAMEs every public subdomain
    (argo, mlflow, cortexgrid, ...) at robolab-head.<tailnet>, so any
    head joining the tailnet must register under that name for DNS to
    resolve. AWS EC2 sets it via cloud-init; on-prem boxes default to
    their machine hostname.

    If some other device in the tailnet already holds the name (typically
    a previous head whose admin-panel entry wasn't cleaned up), the
    rename is skipped -- Tailscale would otherwise auto-suffix this
    machine to robolab-head-1 and break the DNS CNAMEs. The user has to
    resolve the conflict manually before re-running setup.

Teardown: nothing. robolab-head is the head's only tailnet entry point and
    the user reaches the host through it. The cluster's own tag:k8s devices
    are handled by the StaleTailnetDevices step.

Required deps (setup): connection.
Required deps (teardown): (none).
"""

import json
import logging

from k8s.seed import util
from k8s.seed.pipeline import Operator


log = logging.getLogger("k8s.seed.operators.tailscale_hostname")


_HOSTNAME = util.HEAD_TAILNET_HOSTNAME


class TailscaleHostname(Operator):
    def setup(self, deps: dict) -> None:
        c = deps["connection"]
        status = json.loads(c.sudo("tailscale status --json", hide=True).stdout)

        self_name = status["Self"]["HostName"]
        if self_name == _HOSTNAME:
            log.info(f"Tailscale hostname is already {_HOSTNAME} on {c.host}.")
            return

        for peer in (status.get("Peer") or {}).values():
            if peer.get("HostName") == _HOSTNAME:
                log.warning(
                    f"Tailscale name '{_HOSTNAME}' is already held by another "
                    f"device (id={peer.get('ID')}, OS={peer.get('OS')}, "
                    f"online={peer.get('Online')}). Leaving this machine as "
                    f"'{self_name}' so we don't get auto-suffixed to "
                    f"{_HOSTNAME}-1. Remove the stale entry in the Tailscale "
                    f"admin panel and re-run setup."
                )
                return

        log.info(f"Setting Tailscale hostname to {_HOSTNAME} on {c.host}...")
        c.sudo(f"tailscale set --hostname={_HOSTNAME}", hide=True)

    def teardown(self, deps: dict) -> None:
        pass
