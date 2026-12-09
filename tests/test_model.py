"""Intent, IP plan, change sets and rendering. No root needed."""

import copy
from pathlib import Path

import pytest
import yaml

from lattice.model import apply_change, build, load_yaml, validate
from lattice.render import render_all

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def intent():
    return load_yaml(ROOT / "intent/network.yaml")


def change(name):
    return yaml.safe_load((ROOT / "changes" / name).read_text())


def test_repository_intent_is_valid(intent):
    assert validate(intent) == []


def test_ip_plan_is_deterministic_and_non_overlapping(intent):
    d1, d2 = build(intent), build(copy.deepcopy(intent))
    assert [lk["subnet"] for lk in d1.links] == [lk["subnet"] for lk in d2.links]
    subnets = [lk["subnet"] for lk in d1.links]
    assert len(set(subnets)) == len(subnets)
    loops = [r.loopback for r in d1.routers.values()]
    assert len(set(loops)) == len(loops)
    a = next(lk for lk in d1.links if lk["name"] == "WAN-1 fibre")
    assert (a["a_if"], a["b_if"]) == ("to-yyz-core", "to-yyc-core")


def test_adding_a_link_never_renumbers_existing_interfaces(intent):
    before = build(intent)
    after = build(apply_change(intent, change("add-vancouver-branch.yaml")))
    for name, r in before.routers.items():
        old = {i.name: i.ip for i in r.interfaces}
        new = {i.name: i.ip for i in after.routers[name].interfaces}
        assert all(new[k] == v for k, v in old.items()), name


def test_removed_links_keep_their_address_slot(intent):
    after = build(apply_change(intent, {"remove_links": ["WAN-2 backup"]}))
    before = build(intent)
    assert "WAN-2 backup" not in [lk["name"] for lk in after.links]
    keep = {lk["name"]: lk["subnet"] for lk in before.links if lk["name"] != "WAN-2 backup"}
    assert {lk["name"]: lk["subnet"] for lk in after.links} == keep


def test_change_merge_rules(intent):
    out = apply_change(intent, change("add-vancouver-branch.yaml"))
    assert "branch-yvr" in out["routers"] and len(out["links"]) == len(intent["links"]) + 2
    assert len(out["tests"]["reachability"]) == len(intent["tests"]["reachability"]) + 3
    drained = apply_change(intent, change("drain-wan-1.yaml"))
    assert next(lk for lk in drained["links"] if lk["name"] == "WAN-1 fibre")["cost"] == 1000
    assert intent["links"][5].get("cost") == 10  # original untouched


@pytest.mark.parametrize(
    "patch,expect",
    [
        ({"routers": {"yyc-core": {"role": "spine", "site": "yyc"}}}, "role must be one of"),
        ({"routers": {"x": {"role": "core", "site": "nowhere"}}}, "unknown site"),
        ({"links": [{"a": "yyc-core", "b": "ghost"}]}, "unknown router"),
        ({"links": [{"a": "yyc-core", "b": "yyz-core", "name": "dup"}]}, "duplicate link"),
        ({"segments": [{"router": "yyc-core", "name": "x", "prefix": "10.0.0.0/25", "hosts": {}}]}, "overlaps loopback_pool"),
        ({"segments": [{"router": "yyc-core", "name": "x", "prefix": "10.40.0.0/24", "hosts": {"h": "10.40.0.1"}}]}, "not the gateway"),
        ({"routers": {"isp-a": {"asn": 65100}}}, "must differ from our asn"),
        ({"routers": {"yyz-edge": {"firewall": "nope"}}}, "unknown firewall policy"),
    ],
)
def test_validation_catches_mistakes(intent, patch, expect):
    problems = validate(apply_change(intent, {"patch": patch}))
    assert any(expect in p for p in problems), problems


def test_repository_bad_change_is_rejected(intent):
    assert any("overlaps p2p_pool" in p for p in validate(apply_change(intent, change("bad-overlap.yaml"))))


def test_rendered_configs(intent):
    cfg = render_all(build(intent))
    edge, isp, core = cfg["yyc-edge"]["frr"], cfg["isp-a"]["frr"], cfg["yyc-core"]["frr"]
    assert "neighbor 10.0.0.4 update-source lo" in edge  # iBGP over loopbacks
    assert "prefix-list OUR-PUBLIC out" in edge and "ip route 203.0.113.0/24 Null0" in edge
    assert "router ospf" not in isp and "router bgp 64500" in isp
    assert "ip ospf cost 10" in core and "router bgp" not in core
    assert "default-information originate" in edge and "default-information originate" not in core
    nft = cfg["yyc-edge"]["nft"]
    assert 'iifname "to-isp-a" jump from_internet' in nft
    assert "ip daddr 203.0.113.10 th dport 443" in nft and "drop" in nft
    assert "nft" not in cfg["yyc-core"]
