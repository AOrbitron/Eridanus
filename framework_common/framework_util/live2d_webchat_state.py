"""
Shared runtime state holder for Live2D WebChat & Desktop endpoints.
Lives in framework_common so Flask routes and plugin reloads share one instance.
"""

from __future__ import annotations

import threading
from typing import Any, Dict, Optional

_LOCK = threading.Lock()
_STATE: Dict[str, Any] = {
    "runtime": None,
    "model_dir": None,
    "model_entry": None,
    "password": "",
}


def set_runtime(
    runtime: Dict[str, Any],
    model_dir: Optional[str] = None,
    model_entry: Optional[str] = None,
    password: Optional[str] = None,
) -> None:
    with _LOCK:
        _STATE["runtime"] = runtime
        if model_dir is not None:
            _STATE["model_dir"] = model_dir
        if model_entry is not None:
            _STATE["model_entry"] = model_entry
        if password is not None:
            _STATE["password"] = password


def get_state() -> Dict[str, Any]:
    with _LOCK:
        return dict(_STATE)
