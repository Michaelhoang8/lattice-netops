"""The lab: every router and host is a Linux network namespace, cabled with veth pairs, routers run real FRR
(zebra, ospfd, bgpd, staticd). This is the "hardware" the automation deploys to. Needs root."""

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .model import Design

PREFIX = "lt-"
FRR_BIN = Path(os.environ.get("FRR_BIN", "/usr/lib/frr"))
DAEMONS = ("zebra", "staticd", "ospfd", "bgpd")
ETC = Path(os.environ.get("FRR_ETC", "/etc/frr"))
RUN = Path(os.environ.get("FRR_RUN", "/var/run/frr"))
SVC_PORTS = (22, 443)


def sh(*args: str, check: bool = True, ns: str | None = None, timeout: float = 20) -> str:
    cmd = (["ip", "netns", "exec", ns] if ns else []) + list(args)
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout


def ns_of(name: str) -> str:
    return PREFIX + name


def namespaces() -> set[str]:
    out = sh("ip", "netns", "list", check=False)
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def _tmp_if(seed: str) -> str:
    return "v" + hashlib.sha1(seed.encode()).hexdigest()[:10]


class Lab:
    def __init__(self, design: Design):
        self.design = design

    # ------------------------------------------------------------------ build
    def _ensure_ns(self, name: str, router: bool) -> None:
        ns = ns_of(name)
        if ns in namespaces():
            return
        sh("ip", "netns", "add", ns)
        sh("ip", "link", "set", "lo", "up", ns=ns)
        if router:
            for k in ("net.ipv4.ip_forward=1", "net.ipv4.conf.all.rp_filter=0", "net.ipv4.conf.default.rp_filter=0"):
                sh("sysctl", "-qw", k, ns=ns)

    def _has_if(self, ns: str, ifname: str) -> bool:
        return subprocess.run(["ip", "-n", ns, "link", "show", ifname], capture_output=True).returncode == 0

    def _cable(self, a_ns: str, a_if: str, b_ns: str, b_if: str) -> None:
        if self._has_if(a_ns, a_if) and self._has_if(b_ns, b_if):
            return
        ta, tb = _tmp_if(f"{a_ns}{a_if}"), _tmp_if(f"{b_ns}{b_if}")
        sh("ip", "link", "add", ta, "type", "veth", "peer", "name", tb)
        sh("ip", "link", "set", ta, "netns", a_ns)
        sh("ip", "link", "set", tb, "netns", b_ns)
        sh("ip", "-n", a_ns, "link", "set", ta, "name", a_if)
        sh("ip", "-n", b_ns, "link", "set", tb, "name", b_if)
        sh("ip", "-n", a_ns, "link", "set", a_if, "up")
        sh("ip", "-n", b_ns, "link", "set", b_if, "up")

    def _start_frr(self, name: str) -> None:
        etc, run = ETC / name, RUN / name
        etc.mkdir(parents=True, exist_ok=True)
        run.mkdir(parents=True, exist_ok=True)
        conf = etc / "frr.conf"
        if not conf.exists():
            conf.write_text(f"hostname {name}\nservice integrated-vtysh-config\n")
        (etc / "vtysh.conf").write_text("service integrated-vtysh-config\n")
        shutil.chown(etc, "frr", "frr")
        shutil.chown(run, "frr", "frr")
        for f in etc.iterdir():
            shutil.chown(f, "frr", "frr")
        for d in DAEMONS:
            if self._alive(run / f"{d}.pid"):
                continue
            sh(str(FRR_BIN / d), "-d", "-N", name, "-f", str(conf), "-i", str(run / f"{d}.pid"), ns=ns_of(name))
        self._wait_vty(name)

    @staticmethod
    def _alive(pidfile: Path) -> bool:
        try:
            os.kill(int(pidfile.read_text().strip()), 0)
            return True
        except (OSError, ValueError):
            return False

    @staticmethod
    def _wait_vty(name: str, timeout: float = 15) -> None:
        end = time.time() + timeout
        while time.time() < end:
            p = subprocess.run(["vtysh", "-N", name, "-c", "show version"], capture_output=True, text=True)
            if p.returncode == 0:
                return
            time.sleep(0.3)
        raise RuntimeError(f"FRR on {name} did not come up")

    def _start_host(self, name: str) -> None:
        h = self.design.hosts[name]
        ns = ns_of(name)
        addrs = sh("ip", "-n", ns, "-4", "addr", "show", "dev", "eth0", check=False)
        if h.ip.split("/")[0] not in addrs:
            sh("ip", "-n", ns, "addr", "add", h.ip, "dev", "eth0")
        sh("ip", "-n", ns, "route", "replace", "default", "via", h.gateway)
        pidfile = RUN / f"svc-{name}.pid"
        if not self._alive(pidfile):
            p = subprocess.Popen(
                ["ip", "netns", "exec", ns, sys.executable, "-m", "lattice.svc", *map(str, SVC_PORTS)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            )
            RUN.mkdir(parents=True, exist_ok=True)
            pidfile.write_text(str(p.pid))

    def up(self) -> None:
        """Create whatever is missing: namespaces, cables, FRR daemons, hosts. Idempotent."""
        d = self.design
        for name in d.routers:
            self._ensure_ns(name, router=True)
        for name in d.hosts:
            self._ensure_ns(name, router=False)
        for lk in d.links:
            self._cable(ns_of(lk["a"]), lk["a_if"], ns_of(lk["b"]), lk["b_if"])
        for h in d.hosts.values():
            self._cable(ns_of(h.router), h.router_if, ns_of(h.name), "eth0")
        for name in d.routers:
            self._start_frr(name)
        for name in d.hosts:
            self._start_host(name)

    def down(self) -> None:
        for pid in RUN.glob("*/*.pid"):
            self._kill(pid)
        for pid in RUN.glob("svc-*.pid"):
            self._kill(pid)
        for ns in namespaces():
            if ns.startswith(PREFIX):
                sh("ip", "netns", "del", ns, check=False)
                name = ns[len(PREFIX) :]
                shutil.rmtree(ETC / name, ignore_errors=True)
                shutil.rmtree(RUN / name, ignore_errors=True)

    @staticmethod
    def _kill(pidfile: Path) -> None:
        try:
            os.kill(int(pidfile.read_text().strip()), signal.SIGTERM)
        except (OSError, ValueError):
            pass
        pidfile.unlink(missing_ok=True)

    # ------------------------------------------------------------------ physical layer
    def set_link(self, link_name: str, up: bool) -> dict:
        lk = next((x for x in self.design.links if x["name"] == link_name), None)
        if lk is None:
            raise KeyError(link_name)
        for r, i in ((lk["a"], lk["a_if"]), (lk["b"], lk["b_if"])):
            sh("ip", "-n", ns_of(r), "link", "set", i, "up" if up else "down")
        return lk

    def link_state(self) -> dict[str, bool]:
        out = {}
        oper: dict[str, dict[str, bool]] = {}
        for name in self.design.routers:
            ns = ns_of(name)
            oper[name] = {}
            for line in sh("ip", "-n", ns, "-o", "link", "show", check=False).splitlines():
                parts = line.split(":")
                if len(parts) > 2:
                    ifn = parts[1].strip().split("@")[0]
                    oper[name][ifn] = "state UP" in line or ("LOWER_UP" in line and ",UP" in line)
        for lk in self.design.links:
            out[lk["name"]] = oper.get(lk["a"], {}).get(lk["a_if"], False) and oper.get(lk["b"], {}).get(lk["b_if"], False)
        return out
