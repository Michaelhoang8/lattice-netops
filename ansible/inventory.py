#!/usr/bin/env python3
"""Dynamic Ansible inventory generated from the Lattice intent: every router becomes a host whose vars are the
fully derived design (interfaces, IPs, BGP neighbours, firewall policy). The playbook renders the same templates."""

import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lattice.changes import Store  # noqa: E402
from lattice.model import build, load_yaml  # noqa: E402
from lattice.render import firewall_config  # noqa: E402


def main() -> None:
    state = Path(os.environ.get("LATTICE_STATE", "state")) / "current.yaml"
    intent = Store(state.parent).current() if state.exists() else load_yaml(os.environ.get("LATTICE_INTENT", "intent/network.yaml"))
    d = build(intent)
    hostvars = {}
    groups: dict[str, list[str]] = {}
    for name, r in d.routers.items():
        rd = asdict(r)
        rd["router_id"] = r.router_id
        hostvars[name] = {"router": rd, "public_prefix": intent["public_prefix"], "lattice_role": r.role,
                          "lattice_firewall": firewall_config(d, r)}
        groups.setdefault(r.role, []).append(name)
    inv = {"_meta": {"hostvars": hostvars}, "routers": {"children": list(groups)}}
    for g, hosts in groups.items():
        inv[g] = {"hosts": hosts}
    json.dump(inv, sys.stdout, indent=1 if "--list" in sys.argv else None)


if __name__ == "__main__":
    if "--host" in sys.argv:
        print("{}")
    else:
        main()
