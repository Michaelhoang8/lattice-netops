"""lattice CLI: validate, render, lab, deploy, plan/apply changes, drift, checks, trace, serve."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import checks as chk
from .changes import ChangeManager, Store, bootstrap
from .lab import Lab
from .model import IntentError, apply_change, load_yaml, validate
from .render import render_all, write

GREEN, RED, DIM, RESET = "\033[92m", "\033[91m", "\033[2m", "\033[0m"


def _store(args) -> tuple[Store, ChangeManager]:
    store = Store(Path(args.state))
    bootstrap(store, args.intent)
    return store, ChangeManager(store)


def _print_checks(cs) -> bool:
    for c in cs:
        print(f"  {GREEN + 'PASS' if c.ok else RED + 'FAIL'}{RESET} {c.kind:12} {c.name}  {DIM}{c.detail}{RESET}")
    ok = all(c.ok for c in cs)
    print(f"{GREEN if ok else RED}{sum(c.ok for c in cs)}/{len(cs)} checks passing{RESET}")
    return ok


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="lattice", description=__doc__)
    p.add_argument("--intent", default=os.environ.get("LATTICE_INTENT", "intent/network.yaml"))
    p.add_argument("--state", default=os.environ.get("LATTICE_STATE", "state"))
    sub = p.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="check an intent file (optionally with a change applied)")
    v.add_argument("change", nargs="?")
    r = sub.add_parser("render", help="write every device config to a directory")
    r.add_argument("--out", default="build/configs")
    lab = sub.add_parser("lab", help="build or tear down the namespace lab")
    lab.add_argument("action", choices=["up", "down"])
    sub.add_parser("deploy", help="push the current intent to every device")
    pl = sub.add_parser("plan", help="validate a change set and show per-device diffs")
    pl.add_argument("change")
    ap = sub.add_parser("apply", help="plan + apply a change set with checks and automatic rollback")
    ap.add_argument("change")
    sub.add_parser("drift", help="compare running config with intent")
    sub.add_parser("reconcile", help="push intent to every drifted device")
    sub.add_parser("check", help="run protocol, reachability and firewall checks")
    t = sub.add_parser("trace", help="follow the live forwarding path between two hosts")
    t.add_argument("src")
    t.add_argument("dst")
    sub.add_parser("serve", help="start the dashboard")
    a = p.parse_args(argv)

    if a.cmd == "validate":
        intent = load_yaml(a.intent)
        if a.change:
            intent = apply_change(intent, load_yaml(a.change))
        problems = validate(intent)
        for pr in problems:
            print(f"{RED}x{RESET} {pr}")
        print(f"{GREEN}intent is valid{RESET}" if not problems else f"{RED}{len(problems)} problems{RESET}")
        return 1 if problems else 0
    if a.cmd == "render":
        from .model import build

        try:
            paths = write(render_all(build(load_yaml(a.intent))), a.out)
        except IntentError as e:
            print("\n".join(e.problems))
            return 1
        print("\n".join(str(x) for x in paths))
        return 0
    store, cm = _store(a)
    if a.cmd == "lab":
        lab_ = Lab(cm.design())
        lab_.up() if a.action == "up" else lab_.down()
        return 0
    if a.cmd == "deploy":
        for dev, n in cm.deploy_all().items():
            print(f"{dev:12} {n} commands")
        ok, _, secs = chk.wait_converged(cm.design())
        print(f"{'converged' if ok else 'NOT converged'} in {secs:.1f}s")
        return 0 if ok else 1
    if a.cmd in ("plan", "apply"):
        rec = cm.submit(load_yaml(a.change))
        print(f"{rec['id']}: {rec['title']} [{rec['status']}]")
        for pr in rec["problems"] or []:
            print(f"  {RED}x{RESET} {pr}")
        for d in rec["plan"] or []:
            print(f"\n== {d['device']} (+{d['added']} -{d['removed']})")
            for ln in (d["frr_diff"] + d["nft_diff"]).splitlines():
                col = GREEN if ln.startswith("+") else RED if ln.startswith("-") else DIM
                print(col + ln + RESET)
        if a.cmd == "plan" or rec["status"] != "planned":
            return 0 if rec["status"] in ("planned", "no-op") else 1
        rec = cm.apply(rec["id"])
        for s in rec["steps"]:
            col = GREEN if s["status"] == "done" else RED
            print(f"  {col}{s['status']:7}{RESET} {s['step']:11} {s['detail']}")
        print(f"\n{rec['id']} {rec['status']}")
        return 0 if rec["status"] == "completed" else 2
    if a.cmd == "drift":
        report = cm.drift()
        for d in report:
            print(f"{RED + 'DRIFT' if d['drifted'] else GREEN + 'ok   '}{RESET} {d['device']}")
            for ln in d["frr"]:
                print(f"        {ln}")
            if d["firewall"]:
                print("        firewall differs")
        return 1 if any(d["drifted"] for d in report) else 0
    if a.cmd == "reconcile":
        print("reconciled:", ", ".join(cm.reconcile()) or "nothing")
        return 0
    if a.cmd == "check":
        return 0 if _print_checks(chk.all_checks(cm.design())) else 1
    if a.cmd == "trace":
        res = chk.trace(cm.design(), a.src, a.dst)
        print(" -> ".join(h["node"] + (f" [{h['link']}]" if h.get("link") else "") for h in res["hops"]))
        print(GREEN + "delivered" + RESET if res["ok"] else RED + res["reason"] + RESET)
        return 0 if res["ok"] else 1
    if a.cmd == "serve":
        from .app import main as serve

        serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
