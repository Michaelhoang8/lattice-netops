"""Network verification: routing protocol health, reachability, firewall behaviour, and path tracing from the live FIB."""

from __future__ import annotations

import ipaddress
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass

from .device import DeviceError, Router, ping, tcp_connect
from .lab import Lab
from .model import Design


@dataclass
class Check:
    kind: str  # bgp | ospf | reachability | firewall
    name: str
    ok: bool
    detail: str = ""
    device: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def protocol_checks(design: Design, link_up: dict[str, bool] | None = None) -> list[Check]:
    """Every BGP session the design expects is Established; every OSPF adjacency on an up link is Full."""
    link_up = link_up if link_up is not None else Lab(design).link_state()

    def one(name: str) -> list[Check]:
        r = design.routers[name]
        dev = Router(name)
        out = []
        try:
            peers = dev.bgp_peers() if r.neighbors else {}
            nbrs = dev.ospf_neighbors() if r.role != "isp" else []
        except DeviceError as e:
            return [Check("bgp", f"{name} reachable", False, str(e), name)]
        for n in r.neighbors:
            p = peers.get(n.ip)
            transit_link = next((i.link for i in r.interfaces if i.peer_ip == n.ip), None)
            expected = link_up.get(transit_link, True) if transit_link else True
            state = p["state"] if p else "missing"
            if expected:
                out.append(
                    Check(
                        "bgp",
                        f"{name} ↔ {n.name} BGP",
                        state == "Established",
                        f"{state}, {p['pfx_rcvd'] if p else 0} prefixes" if p else "session not configured",
                        name,
                    )
                )
        full = {x["iface"] for x in nbrs if x["state"] == "Full"}
        for i in r.interfaces:
            if i.ospf and i.kind == "p2p" and link_up.get(i.link, True):
                out.append(
                    Check("ospf", f"{name}:{i.name} ↔ {i.peer} OSPF", i.name in full, "Full" if i.name in full else "no adjacency", name)
                )
        return out

    with ThreadPoolExecutor(8) as ex:
        return [c for chunk in ex.map(one, list(design.routers)) for c in chunk]


def _host_ip(design: Design, host: str) -> str:
    return design.hosts[host].ip.split("/")[0]


def reachability_checks(design: Design) -> list[Check]:
    tests = (design.intent.get("tests") or {}).get("reachability", [])

    def one(t: dict) -> Check:
        got = ping(t["src"], _host_ip(design, t["dst"]), count=2, wait=1)
        want = bool(t["expect"])
        verb = "reaches" if got else "cannot reach"
        return Check("reachability", f"{t['src']} → {t['dst']}", got == want, f"{verb} ({'expected' if got == want else 'NOT expected'})")

    with ThreadPoolExecutor(8) as ex:
        return list(ex.map(one, tests))


def firewall_checks(design: Design) -> list[Check]:
    tests = (design.intent.get("tests") or {}).get("firewall", [])

    def one(t: dict) -> Check:
        got = tcp_connect(t["src"], _host_ip(design, t["dst"]), int(t["port"]))
        want = t["expect"] == "allow"
        return Check(
            "firewall",
            f"{t['src']} → {t['dst']}:{t['port']}",
            got == want,
            f"{'allowed' if got else 'blocked'} (policy says {t['expect']})",
        )

    with ThreadPoolExecutor(8) as ex:
        return list(ex.map(one, tests))


def all_checks(design: Design) -> list[Check]:
    return protocol_checks(design) + reachability_checks(design) + firewall_checks(design)


def wait_converged(design: Design, timeout: float = 45, settle: float = 2.0) -> tuple[bool, list[Check], float]:
    """Poll the control plane until every expected adjacency is up (or timeout). Returns (ok, last checks, seconds)."""
    t0 = time.time()
    while True:
        checks = protocol_checks(design)
        if all(c.ok for c in checks):
            time.sleep(settle)  # let routes propagate into the FIB
            return True, checks, time.time() - t0
        if time.time() - t0 > timeout:
            return False, checks, time.time() - t0
        time.sleep(1)


def owner_of(design: Design) -> dict[str, tuple[str, str]]:
    """ip -> (router, interface)"""
    out = {}
    for r in design.routers.values():
        for i in r.interfaces:
            out[i.address] = (r.name, i.name)
    return out


def trace(design: Design, src: str, dst: str, max_hops: int = 16) -> dict:
    """Follow the live forwarding tables hop by hop from src host to dst host (a control-plane traceroute)."""
    if src not in design.hosts or dst not in design.hosts:
        raise KeyError("unknown host")
    dst_ip = _host_ip(design, dst)
    owners = owner_of(design)
    hops = [{"node": src, "kind": "host"}]
    r = design.hosts[src].router
    seen = set()
    for _ in range(max_hops):
        if r in seen:
            return {"ok": False, "hops": hops, "reason": f"routing loop at {r}"}
        seen.add(r)
        rt = Router(r).route(dst_ip)
        hops.append({"node": r, "kind": "router", "prefix": rt and rt["prefix"], "protocol": rt and rt["protocol"]})
        if not rt or not rt["nexthops"]:
            return {"ok": False, "hops": hops, "reason": f"{r} has no route to {dst_ip}"}
        nh = rt["nexthops"][0]
        if rt["protocol"] == "connected" or nh.get("directly") and not nh.get("ip"):
            lan = ipaddress.ip_network(rt["prefix"])
            if ipaddress.ip_address(dst_ip) in lan:
                hops.append({"node": dst, "kind": "host"})
                return {"ok": True, "hops": hops}
        if rt["protocol"] == "static" and not nh.get("ip"):
            return {"ok": False, "hops": hops, "reason": f"{r} drops it (Null0 aggregate)"}
        nxt = owners.get(nh.get("ip") or "")
        if not nxt:
            return {"ok": False, "hops": hops, "reason": f"{r} forwards to unknown next hop {nh.get('ip')}"}
        hops[-1]["out"] = nh.get("iface")
        link = next((i.link for i in design.routers[r].interfaces if i.name == nh.get("iface")), None)
        hops[-1]["link"] = link
        r = nxt[0]
    return {"ok": False, "hops": hops, "reason": "too many hops"}
