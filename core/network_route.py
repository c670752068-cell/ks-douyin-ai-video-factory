"""Network options for Edge instances owned by this application."""

import os
from typing import Any


def edge_launch_options(*args: str) -> dict[str, Any]:
    options: dict[str, Any] = {"args": list(args)}
    proxy_url = os.environ.get("KS_FACTORY_DIRECT_PROXY")
    if proxy_url:
        options["proxy"] = {"server": proxy_url}
        options["args"].append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    return options
