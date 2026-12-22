"""Only expose complete browser links for explicitly configured, known case routes."""

from __future__ import annotations

import re
from ipaddress import IPv4Address, IPv6Address


def public_origin(value: str) -> str:
    """Parse a bare origin once at startup. Never infer it from proxy headers."""
    if value == "":
        return ""
    error = "BONUS_PUBLIC_WEB_URL 只允许 http 或 https 网站地址，可带端口，不能包含账号、路径、查询或锚点。"
    match = re.fullmatch(
        r"(https?)://(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([0-9]{1,5}))?/?",
        value,
        re.ASCII | re.IGNORECASE,
    )
    if not match:
        raise ValueError(error)
    scheme, host, port = match.groups()
    host = host.lower()
    if port and not 1 <= int(port) <= 65535:
        raise ValueError(error)
    try:
        if host.startswith("["):
            IPv6Address(host[1:-1])
        elif re.fullmatch(r"(?:[0-9]+|0x[a-f0-9]*)", host.split(".")[-1]):
            # Reject abbreviated or octal-like hostnames interpreted differently by browsers.
            IPv4Address(host)
        elif len(host) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")
        ):
            raise ValueError(error)
    except ValueError:
        raise ValueError(error) from None
    return f"{scheme.lower()}://{host}" + (f":{int(port)}" if port else "")


def add_case_links(result: dict, origin: str, cid: str, export_version: str = "") -> None:
    """Run after redaction. Never traverse maps keyed by arbitrary business names."""
    if not origin or not isinstance(cid, str) or not re.fullmatch(r"[a-f0-9]{12}", cid):
        return
    if result.get("case_id", cid) != cid:
        return
    path = f"/cases/{cid}"
    if result.get("web_url") in (path, path + "#questions"):
        result["web_link"] = origin + result["web_url"]
    # A review copy is never a release link. Rebuild the path solely from
    # this case and version and require an exact match after redaction.
    delivery = result.get("delivery")
    if (result.get("status") == "OK" and isinstance(delivery, dict)
            and delivery.get("status") == "UNVERIFIED"
            and delivery.get("reason") in ("missing", "read_error", "access_denied", "in_use")
            and isinstance(delivery.get("archive"), dict)):
        review = delivery["archive"]
        n, digest, version = review.get("round"), review.get("sha256"), result.get("version")
        if (type(n) is int and n > 0 and n == result.get("round")
                and all(isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v) for v in (version, digest))):
            link = f"{path}/archives/{version}/{n}/{digest}/result.xlsx"
            if review.get("review_url") == link:
                review["review_link"] = origin + link
    if isinstance(delivery, dict) and delivery.get("status") == "UNVERIFIED":
        return
    if not export_version or result.get("version") != export_version or result.get("status") != "OK":
        return
    digest = result.get("sha256")
    if not all(isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v) for v in (export_version, digest)):
        return
    download = f"{path}/exports/{export_version}/{digest}/result.xlsx"
    if result.get("download_url") == download:
        result["download_link"] = origin + download
