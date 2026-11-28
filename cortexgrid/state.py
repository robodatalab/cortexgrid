from __future__ import annotations

from typing import Any
from urllib.parse import quote

import requests  # type: ignore

from cortexgrid.infra import get_jobs_control_plane_uri


_TIMEOUT_S = 30.0
_session = requests.Session()


def _url(segments: tuple[str, ...]) -> str:
    return "/".join(
        [get_jobs_control_plane_uri().rstrip("/"), *(quote(s, safe="") for s in segments)]
    )


def get(*segments: str, params: dict[str, str] | None = None) -> Any:
    """Read a record from the jobs control plane.

    Args:
        segments: The record's path, one segment per argument.

    Returns:
        The JSON record, or None when there is none.
    """
    response = _session.get(_url(segments), params=params, timeout=_TIMEOUT_S)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def get_bytes(*segments: str) -> bytes | None:
    """Read a binary record from the jobs control plane.

    Args:
        segments: The record's path, one segment per argument.

    Returns:
        Its bytes, or None when there is none.
    """
    response = _session.get(_url(segments), timeout=_TIMEOUT_S)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.content


def put(*segments: str, body: Any, params: dict[str, str] | None = None) -> Any:
    """Write a record to the jobs control plane.

    Args:
        segments: The record's path, one segment per argument.

    Returns:
        The record as the control plane stored it.
    """
    response = _session.put(
        _url(segments), json=body, params=params, timeout=_TIMEOUT_S
    )
    response.raise_for_status()
    return response.json()


def put_bytes(*segments: str, body: bytes) -> None:
    _session.put(
        _url(segments),
        data=body,
        headers={"Content-Type": "application/octet-stream"},
        timeout=_TIMEOUT_S,
    ).raise_for_status()


def patch(*segments: str, body: Any, params: dict[str, str] | None = None) -> bool:
    """Merge `body` into a record of the jobs control plane.

    Args:
        segments: The record's path, one segment per argument.

    Returns:
        False when there is no such record.
    """
    response = _session.patch(
        _url(segments), json=body, params=params, timeout=_TIMEOUT_S
    )
    if response.status_code == 404:
        return False
    response.raise_for_status()
    return True


def post(*segments: str) -> None:
    _session.post(_url(segments), timeout=_TIMEOUT_S).raise_for_status()


def delete(*segments: str, params: dict[str, str] | None = None) -> None:
    """Delete a record of the jobs control plane; a missing one is not an error.

    Args:
        segments: The record's path, one segment per argument.
    """
    _session.delete(_url(segments), params=params, timeout=_TIMEOUT_S).raise_for_status()
