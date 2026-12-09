"""Against the real lab: FRR in network namespaces, nftables, real packets. Needs root, FRR and iproute2."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from lattice import checks as chk
from lattice.changes import ChangeManager, Store, bootstrap
from lattice.device import Router, tcp_connect
from lattice.lab import Lab, namespaces

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    os.geteuid() != 0 or not shutil.which("vtysh") or not shutil.which("ip"), reason="needs root, FRR and iproute2"
)


@pytest.fixture(scope="module")
def cm(tmp_path_factory):
    state = tmp_path_factory.mktemp("state")
    store = Store(state)
    bootstrap(store, ROOT / "intent/network.yaml")
    m = ChangeManager(store)
    Lab(m.design()).down()
    for ns in namespaces():
        if ns.startswith("lt-"):
            subprocess.run(["ip", "netns", "del", ns])
    m.deploy_all()
    ok, checks, _ = chk.wait_converged(m.design(), timeout=60)
    assert ok, [c for c in checks if not c.ok]
    yield m
    Lab(m.design()).down()


def change(name):
    return yaml.safe_load((ROOT / "changes" / name).read_text())


def test_everything_the_intent_promises_is_true(cm):
    bad = [c for c in chk.all_checks(cm.design()) if not c.ok]
    assert bad == []


def test_isps_never_learn_private_space_and_edge_firewall_holds(cm):
    assert Router("isp-a").route("10.30.0.10") is None
    assert tcp_connect("web-client", "203.0.113.10", 443)
    assert not tcp_connect("web-client", "203.0.113.10", 22)
    counters = Router("yyc-edge").firewall_counters()
    assert counters["internet_dropped"]["packets"] > 0


def test_wan_failure_reroutes_and_recovers(cm):
    d = cm.design()
    path = [h["node"] for h in chk.trace(d, "pos-yeg", "db-yyz")["hops"]]
    assert path == ["pos-yeg", "branch-yeg", "yyc-core", "yyz-core", "db-yyz"]
    lab = Lab(d)
    lab.set_link("WAN-1 fibre", False)
    try:
        ok, _, secs = chk.wait_converged(d)
        assert ok and secs < 20
        path = [h["node"] for h in chk.trace(d, "pos-yeg", "db-yyz")["hops"]]
        assert path == ["pos-yeg", "branch-yeg", "yyz-core", "db-yyz"]  # YEG secondary takes over
        assert all(c.ok for c in chk.reachability_checks(d))
    finally:
        lab.set_link("WAN-1 fibre", True)
        chk.wait_converged(d)


def test_drift_is_detected_and_reconciled(cm):
    assert not any(x["drifted"] for x in cm.drift())
    Router("yyz-core").vtysh("configure terminal", "interface to-yyc-core", "ip ospf cost 77")
    Router("yyz-edge").nft("insert", "rule", "inet", "lattice", "from_internet", "tcp", "dport", "3389", "accept")
    report = {x["device"]: x for x in cm.drift()}
    assert report["yyz-core"]["drifted"] and any("ip ospf cost 10" in ln for ln in report["yyz-core"]["frr"])
    assert report["yyz-edge"]["firewall"] and "3389" in report["yyz-edge"]["firewall"]
    assert {n for n, x in report.items() if x["drifted"]} == {"yyz-edge", "yyz-core"}  # nothing else flagged
    assert set(cm.reconcile()) == {"yyz-core", "yyz-edge"}
    assert not any(x["drifted"] for x in cm.drift())


def test_invalid_change_touches_nothing(cm):
    rec = cm.submit(change("bad-overlap.yaml"))
    assert rec["status"] == "rejected" and rec["plan"] is None


def test_broken_firewall_change_is_rolled_back(cm):
    rec = cm.submit(change("tighten-edge-policy.yaml"))
    assert {p["device"] for p in rec["plan"]} == {"yyc-edge", "yyz-edge"}
    rec = cm.apply(rec["id"])
    assert rec["status"] == "rolled-back"
    failed = [c for c in rec["checks"]["post"] if not c["ok"]]
    assert [c["name"] for c in failed] == ["web-client → pay-api:443"]
    assert all(c["ok"] for c in rec["checks"]["after_rollback"])
    assert tcp_connect("web-client", "203.0.113.10", 443)  # customers never noticed for long
    assert not any(x["drifted"] for x in cm.drift())


def test_new_branch_is_built_end_to_end(cm):
    rec = cm.submit(change("add-vancouver-branch.yaml"))
    assert [p["device"] for p in rec["plan"]] == ["branch-yvr", "yyc-core", "yyz-core"]
    rec = cm.apply(rec["id"])
    assert rec["status"] == "completed", rec["steps"]
    d = cm.design()
    assert "branch-yvr" in d.routers
    assert [h["node"] for h in chk.trace(d, "pos-yvr", "pay-api")["hops"]][:3] == ["pos-yvr", "branch-yvr", "yyc-core"]
    assert not any(x["drifted"] for x in cm.drift())


def test_ansible_playbook_agrees_with_lattice(cm):
    if not shutil.which("ansible-playbook"):
        pytest.skip("ansible not installed")
    env = {**os.environ, "LATTICE_STATE": str(cm.store.root), "ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg")}
    p = subprocess.run(
        ["ansible-playbook", "deploy.yml", "--check"], cwd=ROOT / "ansible", env=env, capture_output=True, text=True, timeout=300
    )
    assert p.returncode == 0, p.stdout[-2000:]
    p = subprocess.run(["ansible-playbook", "deploy.yml"], cwd=ROOT / "ansible", env=env, capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stdout[-2000:]
    assert not any(x["drifted"] for x in cm.drift())
