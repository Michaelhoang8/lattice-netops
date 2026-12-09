"""Intent model: load the source of truth, apply change sets, validate it and derive the full design (IP plan,
interfaces, routing adjacencies, firewall zones) that the templates render."""

from __future__ import annotations

import copy
import ipaddress
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROLES = ("isp", "edge", "core", "branch")
APPEND_KEYS = ("links", "segments")  # change sets add to these lists; everything else deep-merges


class IntentError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def load_yaml(path: str | Path) -> dict:
    return yaml.safe_load(Path(path).read_text())


def link_id(link: dict) -> str:
    return link.get("name") or f"{link['a']}--{link['b']}"


def apply_change(intent: dict, change: dict) -> dict:
    """Merge a change set into a copy of the intent.

    - mappings deep-merge (so `routers: {x: {...}}` adds or edits a router)
    - `links` and `segments` are appended; `remove_links: [name]` retires links (their address slot is kept)
    - `tests.reachability` / `tests.firewall` are appended
    - any other list is replaced
    - `link_overrides: {link name: {cost: ...}}` edits existing links
    """
    out = copy.deepcopy(intent)
    patch = change.get("patch", {})

    def merge(dst: dict, src: dict, path: str = "") -> None:
        for k, v in src.items():
            key = f"{path}.{k}" if path else k
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                merge(dst[k], v, key)
            elif isinstance(v, list) and (key in APPEND_KEYS or key.startswith("tests.")) and isinstance(dst.get(k), list):
                dst[k] = dst[k] + copy.deepcopy(v)
            elif v is None:
                dst.pop(k, None)
            else:
                dst[k] = copy.deepcopy(v)

    merge(out, patch)
    for lk in out.get("links", []):
        lk.update(copy.deepcopy((change.get("link_overrides") or {}).get(link_id(lk), {})))
    gone = set(change.get("remove_links", []))
    for lk in out.get("links", []):
        if link_id(lk) in gone:
            lk["retired"] = True
    return out


@dataclass
class Interface:
    name: str
    ip: str  # with prefix length
    peer: str | None = None
    peer_ip: str | None = None
    peer_if: str | None = None
    link: str | None = None
    cost: int = 10
    kind: str = "p2p"  # p2p | lan | loopback
    ospf: bool = False
    zone: str = "inside"  # inside | internet | dmz

    @property
    def address(self) -> str:
        return self.ip.split("/")[0]


@dataclass
class Neighbor:
    ip: str
    asn: int
    name: str
    ibgp: bool = False
    description: str = ""


@dataclass
class Router:
    name: str
    role: str
    site: str
    asn: int
    loopback: str
    interfaces: list[Interface] = field(default_factory=list)
    neighbors: list[Neighbor] = field(default_factory=list)
    networks: list[str] = field(default_factory=list)
    statics: list[tuple[str, str]] = field(default_factory=list)
    firewall: str | None = None

    @property
    def router_id(self) -> str:
        return self.loopback.split("/")[0]

    def iface(self, name: str) -> Interface:
        return next(i for i in self.interfaces if i.name == name)


@dataclass
class Host:
    name: str
    ip: str  # with prefix length
    gateway: str
    router: str
    router_if: str
    segment: str


@dataclass
class Design:
    intent: dict
    routers: dict[str, Router]
    hosts: dict[str, Host]
    links: list[dict]  # enriched: a, b, a_if, b_if, a_ip, b_ip, name, cost, subnet

    def to_dict(self) -> dict:
        return {
            "org": self.intent["org"],
            "asn": self.intent["asn"],
            "sites": self.intent["sites"],
            "routers": {
                n: {
                    "role": r.role,
                    "site": r.site,
                    "asn": r.asn,
                    "loopback": r.loopback,
                    "firewall": r.firewall,
                    "interfaces": [i.__dict__ for i in r.interfaces],
                }
                for n, r in self.routers.items()
            },
            "hosts": {n: h.__dict__ for n, h in self.hosts.items()},
            "links": self.links,
        }


def validate(intent: dict) -> list[str]:
    problems: list[str] = []
    routers = intent.get("routers") or {}
    sites = intent.get("sites") or {}
    for name, r in routers.items():
        if r.get("role") not in ROLES:
            problems.append(f"router {name}: role must be one of {', '.join(ROLES)}")
        if r.get("site") not in sites:
            problems.append(f"router {name}: unknown site {r.get('site')!r}")
        if r.get("role") == "isp" and not isinstance(r.get("asn"), int):
            problems.append(f"router {name}: an ISP needs its own asn")
        if r.get("role") == "isp" and r.get("asn") == intent.get("asn"):
            problems.append(f"router {name}: ISP asn must differ from our asn {intent.get('asn')}")
        if r.get("firewall") and r["firewall"] not in (intent.get("policies") or {}):
            problems.append(f"router {name}: unknown firewall policy {r['firewall']!r}")
        if len(name) > 12:
            problems.append(f"router {name}: names are limited to 12 characters")
    seen = set()
    for lk in intent.get("links", []):
        if lk.get("retired"):
            continue
        lid = link_id(lk)
        for end in ("a", "b"):
            if lk.get(end) not in routers:
                problems.append(f"link {lid}: unknown router {lk.get(end)!r}")
        if lk.get("a") == lk.get("b"):
            problems.append(f"link {lid}: connects a router to itself")
        pair = frozenset((lk.get("a"), lk.get("b")))
        if pair in seen:
            problems.append(f"link {lid}: duplicate link between {lk.get('a')} and {lk.get('b')}")
        seen.add(pair)
        if not 1 <= int(lk.get("cost", 10)) <= 65535:
            problems.append(f"link {lid}: cost must be 1-65535")
    nets: list[tuple[str, ipaddress.IPv4Network]] = []
    for key in ("loopback_pool", "p2p_pool", "public_prefix"):
        try:
            nets.append((key, ipaddress.ip_network(intent[key])))
        except (KeyError, ValueError) as e:
            problems.append(f"{key}: {e}")
    hostnames = set()
    for seg in intent.get("segments", []):
        try:
            net = ipaddress.ip_network(seg["prefix"])
        except ValueError as e:
            problems.append(f"segment {seg.get('name')}: {e}")
            continue
        if seg.get("router") not in routers:
            problems.append(f"segment {seg.get('name')}: unknown router {seg.get('router')!r}")
        for other_name, other in nets:
            if net.overlaps(other) and not (other_name == "public_prefix" and net.subnet_of(other)):
                problems.append(f"segment {seg.get('name')} {net} overlaps {other_name} {other}")
        nets.append((f"segment {seg.get('name')}", net))
        for h, ip in (seg.get("hosts") or {}).items():
            if h in hostnames or h in routers:
                problems.append(f"host {h}: name already used")
            hostnames.add(h)
            if ipaddress.ip_address(ip) not in net or ipaddress.ip_address(ip) == next(net.hosts()):
                problems.append(f"host {h}: {ip} must be inside {net} and not the gateway address")
    n_links = len(intent.get("links", []))
    try:
        if n_links * 2 > ipaddress.ip_network(intent["p2p_pool"]).num_addresses:
            problems.append(f"p2p_pool too small for {n_links} links")
    except (KeyError, ValueError):
        pass
    for kind in ("reachability", "firewall"):
        for t in (intent.get("tests") or {}).get(kind, []):
            for end in ("src", "dst"):
                if t.get(end) not in hostnames:
                    problems.append(f"{kind} test {t.get('src')}->{t.get('dst')}: unknown host {t.get(end)!r}")
    if not any(r.get("role") == "edge" for r in routers.values()):
        problems.append("at least one edge router is required")
    return problems


def build(intent: dict) -> Design:
    problems = validate(intent)
    if problems:
        raise IntentError(problems)
    asn = intent["asn"]
    lo_pool = list(ipaddress.ip_network(intent["loopback_pool"]).hosts())
    p2p = ipaddress.ip_network(intent["p2p_pool"])
    routers: dict[str, Router] = {}
    for i, (name, r) in enumerate(intent["routers"].items()):
        routers[name] = Router(
            name=name,
            role=r["role"],
            site=r["site"],
            asn=r["asn"] if r["role"] == "isp" else asn,
            loopback=f"{lo_pool[i]}/32",
            firewall=r.get("firewall"),
        )
        routers[name].interfaces.append(Interface("lo", routers[name].loopback, kind="loopback", ospf=r["role"] != "isp"))
    lans = {n: 0 for n in routers}

    def lan_if(r: str) -> str:
        lans[r] += 1
        return f"lan{lans[r] - 1}"

    links = []
    for idx, lk in enumerate(intent["links"]):
        if lk.get("retired"):
            continue  # keeps its slot so every other link's addressing stays put
        a, b = routers[lk["a"]], routers[lk["b"]]
        sub = ipaddress.ip_network(f"{p2p.network_address + idx * 2}/31")
        a_ip, b_ip = f"{sub[0]}/31", f"{sub[1]}/31"
        # interface names follow the neighbour, so adding a link never renumbers existing ones
        a_if, b_if = f"to-{b.name}", f"to-{a.name}"
        cost = int(lk.get("cost", 10))
        internal = a.role != "isp" and b.role != "isp"
        lid = link_id(lk)
        for me, them, my_if, their_if, my_ip, their_ip in ((a, b, a_if, b_if, a_ip, b_ip), (b, a, b_if, a_if, b_ip, a_ip)):
            zone = "internet" if them.role == "isp" and me.role != "isp" else "inside"
            me.interfaces.append(
                Interface(
                    my_if,
                    my_ip,
                    peer=them.name,
                    peer_ip=their_ip.split("/")[0],
                    peer_if=their_if,
                    link=lid,
                    cost=cost,
                    ospf=internal,
                    zone=zone,
                )
            )
            if not internal:  # eBGP on the transit / internet links
                me.neighbors.append(Neighbor(their_ip.split("/")[0], them.asn, them.name, description=f"{them.name} ({lid})"))
        links.append(
            {
                "id": lid,
                "name": lid,
                "a": a.name,
                "b": b.name,
                "a_if": a_if,
                "b_if": b_if,
                "a_ip": a_ip,
                "b_ip": b_ip,
                "subnet": str(sub),
                "cost": cost,
                "kind": "transit" if not internal else ("wan" if a.site != b.site else "local"),
            }
        )
    # iBGP full mesh between our edge routers over loopbacks (OSPF carries the loopbacks)
    edges = [r for r in routers.values() if r.role == "edge"]
    for r in edges:
        for o in edges:
            if o is not r:
                r.neighbors.append(Neighbor(o.router_id, asn, o.name, ibgp=True, description=f"iBGP {o.name}"))
        r.networks.append(intent["public_prefix"])
        r.statics.append((intent["public_prefix"], "Null0"))  # aggregate anchor for the public prefix
    hosts: dict[str, Host] = {}
    for seg in intent.get("segments", []):
        net = ipaddress.ip_network(seg["prefix"])
        r = routers[seg["router"]]
        gw = next(net.hosts())
        ifn = lan_if(r.name)
        zone = "dmz" if net.subnet_of(ipaddress.ip_network(intent["public_prefix"])) else "inside"
        r.interfaces.append(Interface(ifn, f"{gw}/{net.prefixlen}", kind="lan", link=seg["name"], ospf=r.role != "isp", zone=zone))
        if r.role == "isp":
            r.networks.append(str(net))
        for h, ip in (seg.get("hosts") or {}).items():
            hosts[h] = Host(h, f"{ip}/{net.prefixlen}", str(gw), r.name, ifn, seg["name"])
    for name, r in intent["routers"].items():
        for pfx in r.get("originate", []):
            if pfx not in routers[name].networks:
                routers[name].networks.append(pfx)
                routers[name].statics.append((pfx, "Null0"))
    return Design(intent, routers, hosts, links)


def load(path: str | Path) -> Design:
    return build(load_yaml(path))
