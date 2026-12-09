"""Talking to devices: FRR through vtysh (per namespace), nftables through `nft`. Same calls a real deployment would make
over SSH/NETCONF; here they're local because each router is a namespace on this machine."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .lab import ETC, ns_of

FRR_RELOAD = os.environ.get("FRR_RELOAD", "/usr/lib/frr/frr-reload.py")
RELOAD_PY = os.environ.get("FRR_RELOAD_PYTHON", "/usr/bin/python3")


class DeviceError(RuntimeError):
    pass


class Router:
    def __init__(self, name: str):
        self.name = name
        self.ns = ns_of(name)

    # ------------------------------------------------------------------ read
    def vtysh(self, *cmds: str, timeout: float = 15) -> str:
        args = ["vtysh", "-N", self.name]
        for c in cmds:
            args += ["-c", c]
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            raise DeviceError(f"{self.name}: {p.stderr.strip() or p.stdout.strip()}")
        return p.stdout

    def show_json(self, cmd: str) -> dict:
        out = self.vtysh(cmd + " json")
        try:
            return json.loads(out or "{}")
        except json.JSONDecodeError as e:
            raise DeviceError(f"{self.name}: bad JSON from '{cmd}': {e}") from e

    def running_config(self) -> str:
        return self.vtysh("show running-config")

    def bgp_peers(self) -> dict[str, dict]:
        data = self.show_json("show bgp ipv4 unicast summary")
        return {
            ip: {
                "state": p.get("state"),
                "asn": p.get("remoteAs"),
                "pfx_rcvd": p.get("pfxRcd", 0),
                "uptime": p.get("peerUptime"),
                "desc": p.get("desc", ""),
            }
            for ip, p in (data.get("peers") or {}).items()
        }

    def ospf_neighbors(self) -> list[dict]:
        data = self.show_json("show ip ospf neighbor")
        out = []
        for rid, entries in (data.get("neighbors") or {}).items():
            for e in entries if isinstance(entries, list) else [entries]:
                out.append(
                    {
                        "router_id": rid,
                        "state": (e.get("nbrState") or e.get("state", "")).split("/")[0],
                        "iface": (e.get("ifaceName") or "").split(":")[0],
                        "address": e.get("ifaceAddress"),
                    }
                )
        return out

    def route(self, dst: str) -> dict | None:
        data = self.show_json(f"show ip route {dst}")
        best = None
        for pfx, entries in data.items():
            for e in entries:
                if e.get("selected"):
                    best = {
                        "prefix": pfx,
                        "protocol": e.get("protocol"),
                        "nexthops": [
                            {"ip": n.get("ip"), "iface": n.get("interfaceName"), "directly": n.get("directlyConnected", False)}
                            for n in e.get("nexthops", [])
                            if n.get("active", True)
                        ],
                    }
        return best

    def route_count(self) -> dict[str, int]:
        data = self.show_json("show ip route summary")
        return {r["type"]: r.get("fib", 0) for r in data.get("routes", [])}

    # ------------------------------------------------------------------ write
    def _reload(self, text: str, mode: str) -> str:
        """frr-reload.py works out the minimal set of commands between running config and the new file."""
        fd, path = tempfile.mkstemp(prefix=f"{self.name}-", suffix=".conf")
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(path, 0o644)
        try:
            p = subprocess.run(
                [RELOAD_PY, FRR_RELOAD, mode, "--pathspace", self.name, "--stdout", path], capture_output=True, text=True, timeout=60
            )
        finally:
            os.unlink(path)
        if p.returncode != 0:
            raise DeviceError(f"{self.name}: frr-reload failed: {(p.stderr or p.stdout).strip()[-600:]}")
        return p.stdout

    def delta(self, text: str) -> list[str]:
        """Commands that would change the running config to match `text` (empty list = in sync)."""
        out = self._reload(text, "--test")
        lines = [ln for ln in out.splitlines() if ln.strip()]
        if "Lines To Delete" in out or "Lines To Add" in out:
            keep, section = [], None
            for ln in lines:
                if ln.startswith("Lines To Delete"):
                    section = "-"
                elif ln.startswith("Lines To Add"):
                    section = "+"
                elif ln.startswith("===") or section is None:
                    continue
                elif re.match(r"\s*no hostname ", ln) and ln.split()[-1] != self.name:
                    continue  # vtysh's own default hostname, not part of the router config
                else:
                    keep.append(f"{section} {ln}")
            return keep
        return []

    def apply(self, text: str) -> list[str]:
        changes = self.delta(text)
        if changes:
            self._reload(text, "--reload")
        conf = ETC / self.name / "frr.conf"
        conf.write_text(text)
        shutil.chown(conf, "frr", "frr")
        return changes

    # ------------------------------------------------------------------ firewall
    def nft(self, *args: str, stdin: str | None = None) -> str:
        p = subprocess.run(["ip", "netns", "exec", self.ns, "nft", *args], input=stdin, capture_output=True, text=True, timeout=15)
        if p.returncode != 0:
            raise DeviceError(f"{self.name}: nft {' '.join(args)}: {p.stderr.strip()}")
        return p.stdout

    def apply_firewall(self, text: str | None) -> None:
        if text is None:
            self.nft("flush", "ruleset")
            return
        self.nft("-c", "-f", "-", stdin=text)  # syntax check first, nothing applied if it fails
        self.nft("-f", "-", stdin=text)  # one atomic transaction

    def firewall_ruleset(self) -> str:
        return normalise_nft(self.nft("list", "ruleset"))

    def firewall_counters(self) -> dict[str, dict]:
        try:
            data = json.loads(self.nft("-j", "list", "counters"))
        except DeviceError:
            return {}
        out = {}
        for item in data.get("nftables", []):
            c = item.get("counter")
            if c:
                out[c["name"]] = {"packets": c.get("packets", 0), "bytes": c.get("bytes", 0)}
        return out


def normalise_nft(text: str) -> str:
    text = re.sub(r"packets \d+ bytes \d+", "", text)
    return "\n".join(ln.rstrip() for ln in text.splitlines() if ln.strip())


def host_exec(host: str, *args: str, timeout: float = 10) -> subprocess.CompletedProcess:
    return subprocess.run(["ip", "netns", "exec", ns_of(host), *args], capture_output=True, text=True, timeout=timeout)


def ping(src: str, dst_ip: str, count: int = 1, wait: float = 1) -> bool:
    return host_exec(src, "ping", "-n", "-q", "-c", str(count), "-W", str(wait), dst_ip).returncode == 0


def tcp_connect(src: str, dst_ip: str, port: int, timeout: float = 1.5) -> bool:
    code = f"import socket;s=socket.create_connection(('{dst_ip}',{port}),timeout={timeout});s.settimeout(1);s.recv(64);s.close()"
    return host_exec(src, "python3", "-c", code, timeout=timeout + 3).returncode == 0


def config_diff(old: str, new: str, name: str) -> str:
    import difflib

    return "".join(
        difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True), f"{name} (running)", f"{name} (intended)", n=2)
    )


def read_file(path: Path) -> str:
    return path.read_text() if path.exists() else ""
