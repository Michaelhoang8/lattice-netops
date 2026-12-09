"""Render device configurations from the design."""

from __future__ import annotations

import ipaddress
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .model import Design, Router

TEMPLATES = Path(__file__).with_name("templates")


def _env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES), undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True
    )
    env.filters["network"] = lambda ip: str(ipaddress.ip_interface(ip).network)
    return env


ENV = _env()


def frr_config(design: Design, router: Router) -> str:
    return ENV.get_template("frr.conf.j2").render(router=router, public_prefix=design.intent["public_prefix"])


def firewall_config(design: Design, router: Router) -> str | None:
    if not router.firewall:
        return None
    raw = design.intent["policies"][router.firewall]
    rules = []
    for n, r in enumerate(raw.get("rules", []), 1):
        parts = []
        if r.get("proto"):
            parts.append(f"meta l4proto {r['proto']}")
        if r.get("src"):
            parts.append(f"ip saddr {r['src']}")
        if r.get("dst"):
            parts.append(f"ip daddr {r['dst']}")
        if r.get("port"):
            parts.append(f"th dport {r['port']}")
        parts += [f"counter name rule_{n}", r["action"], f'comment "{r["name"]}"']
        rules.append({**r, "text": " ".join(parts)})
    policy = {"description": raw.get("description", ""), "default": raw.get("default", "drop"), "rules": rules}
    internet_ifs = [i.name for i in router.interfaces if i.zone == "internet"]
    return ENV.get_template("nftables.j2").render(router=router, policy=policy, policy_name=router.firewall, internet_ifs=internet_ifs)


def render_all(design: Design) -> dict[str, dict[str, str]]:
    """{router: {"frr": text, "nft": text?}}"""
    out = {}
    for name, r in design.routers.items():
        out[name] = {"frr": frr_config(design, r)}
        fw = firewall_config(design, r)
        if fw:
            out[name]["nft"] = fw
    return out


def write(configs: dict[str, dict[str, str]], directory: str | Path) -> list[Path]:
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, files in configs.items():
        for kind, text in files.items():
            p = d / f"{name}.{'conf' if kind == 'frr' else 'nft'}"
            p.write_text(text)
            paths.append(p)
    return paths
