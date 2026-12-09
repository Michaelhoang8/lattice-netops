"""Change management: a change set is validated and planned (per-device diffs), then applied with pre-checks,
convergence wait, post-checks and automatic rollback. Every step is recorded."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import yaml

from . import checks as chk
from .device import DeviceError, Router, config_diff, normalise_nft
from .lab import Lab
from .model import Design, IntentError, apply_change, build, validate
from .render import render_all

STATE = Path(os.environ.get("LATTICE_STATE", "state"))
APPLY_ORDER = {"branch": 0, "core": 1, "edge": 2, "isp": 3}  # inside-out, so we never cut the path we're working over


def _now() -> float:
    return time.time()


class Store:
    def __init__(self, root: Path = STATE):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "firewall").mkdir(exist_ok=True)
        self.db = sqlite3.connect(self.root / "changes.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.execute("""CREATE TABLE IF NOT EXISTS changes (id TEXT PRIMARY KEY, title TEXT, description TEXT, author TEXT,
            created REAL, updated REAL, status TEXT, change_yaml TEXT, plan TEXT, steps TEXT, checks TEXT, problems TEXT)""")
        self.db.commit()

    # current intended state
    @property
    def current_path(self) -> Path:
        return self.root / "current.yaml"

    def current(self) -> dict:
        return yaml.safe_load(self.current_path.read_text())

    def set_current(self, intent: dict) -> None:
        tmp = self.current_path.with_suffix(".tmp")
        tmp.write_text(yaml.safe_dump(intent, sort_keys=False))
        tmp.replace(self.current_path)

    def next_id(self) -> str:
        with self.lock:
            n = self.db.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
        return f"CHG-{1041 + n}"

    def save(self, rec: dict) -> None:
        cols = (
            "id",
            "title",
            "description",
            "author",
            "created",
            "updated",
            "status",
            "change_yaml",
            "plan",
            "steps",
            "checks",
            "problems",
        )
        vals = [json.dumps(rec[c]) if c in ("plan", "steps", "checks", "problems") else rec[c] for c in cols]
        with self.lock:
            self.db.execute(f"INSERT OR REPLACE INTO changes ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
            self.db.commit()

    def get(self, cid: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM changes WHERE id=?", (cid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        for k in ("plan", "steps", "checks", "problems"):
            d[k] = json.loads(d[k]) if d[k] else None
        return d

    def list(self) -> list[dict]:
        with self.lock:
            ids = [r[0] for r in self.db.execute("SELECT id FROM changes ORDER BY created DESC")]
        return [self.get(i) for i in ids]


class ChangeManager:
    def __init__(self, store: Store, on_event=lambda: None):
        self.store = store
        self.on_event = on_event
        self.busy = threading.Lock()

    def design(self) -> Design:
        return build(self.store.current())

    # ------------------------------------------------------------------ plan
    def submit(self, change: dict, author: str = "netops") -> dict:
        base = self.store.current()
        new = apply_change(base, change)
        rec = {
            "id": self.store.next_id(),
            "title": change.get("title", "Untitled change"),
            "description": change.get("description", ""),
            "author": change.get("author", author),
            "created": _now(),
            "updated": _now(),
            "status": "planned",
            "change_yaml": yaml.safe_dump(change, sort_keys=False),
            "plan": None,
            "steps": [],
            "checks": None,
            "problems": None,
        }
        problems = validate(new)
        if problems:
            rec.update(status="rejected", problems=problems)
            rec["steps"] = [{"step": "validate", "status": "failed", "ts": _now(), "detail": f"{len(problems)} problems in the intent"}]
            self.store.save(rec)
            self.on_event()
            return rec
        old_cfg, new_cfg = render_all(build(base)), render_all(build(new))
        plan = []
        new_design = build(new)
        for name in sorted(set(old_cfg) | set(new_cfg), key=lambda n: (APPLY_ORDER[new_design.routers[n].role] if n in new_cfg else 9, n)):
            o, n = old_cfg.get(name, {}), new_cfg.get(name, {})
            frr_diff = config_diff(o.get("frr", ""), n.get("frr", ""), f"{name}/frr.conf")
            nft_diff = config_diff(o.get("nft", ""), n.get("nft", ""), f"{name}/nftables.conf")
            if frr_diff or nft_diff:
                plan.append(
                    {
                        "device": name,
                        "new": name not in old_cfg,
                        "frr_diff": frr_diff,
                        "nft_diff": nft_diff,
                        "added": sum(1 for ln in (frr_diff + nft_diff).splitlines() if ln.startswith("+") and not ln.startswith("+++")),
                        "removed": sum(1 for ln in (frr_diff + nft_diff).splitlines() if ln.startswith("-") and not ln.startswith("---")),
                    }
                )
        rec["plan"] = plan
        rec["steps"] = [
            {"step": "validate", "status": "done", "ts": _now(), "detail": "intent is consistent"},
            {"step": "plan", "status": "done", "ts": _now(), "detail": f"{len(plan)} devices change"},
        ]
        if not plan:
            rec["status"] = "no-op"
        self.store.save(rec)
        self.on_event()
        return rec

    # ------------------------------------------------------------------ apply
    def apply_async(self, cid: str) -> None:
        threading.Thread(target=self.apply, args=(cid,), daemon=True).start()

    def apply(self, cid: str) -> dict:
        rec = self.store.get(cid)
        if not rec or rec["status"] != "planned":
            raise ValueError(f"{cid} is not waiting to be applied")
        if not self.busy.acquire(blocking=False):
            raise RuntimeError("another change is being applied")
        try:
            return self._apply(rec)
        finally:
            self.busy.release()

    def _step(self, rec: dict, step: str, status: str, detail: str = "") -> None:
        existing = next((s for s in rec["steps"] if s["step"] == step), None)
        if existing:
            existing.update(status=status, detail=detail, ts=_now())
        else:
            rec["steps"].append({"step": step, "status": status, "detail": detail, "ts": _now()})
        rec["updated"] = _now()
        self.store.save(rec)
        self.on_event()

    def _apply(self, rec: dict) -> dict:
        base = self.store.current()
        old_design = build(base)
        new_intent = apply_change(base, yaml.safe_load(rec["change_yaml"]))
        new_design = build(new_intent)
        rec["status"] = "applying"
        # 1. pre-checks: don't change a network that's already broken
        self._step(rec, "pre-check", "running")
        chk.wait_converged(old_design, timeout=20, settle=1)  # let any recent event (a flap, a reboot) settle first
        pre = self._checks_with_grace(old_design)
        bad = [c for c in pre if not c.ok]
        if bad:
            self._step(rec, "pre-check", "failed", f"{len(bad)} checks failing before the change; aborting")
            rec["status"] = "aborted"
            rec["checks"] = {"pre": [c.to_dict() for c in pre]}
            self.store.save(rec)
            self.on_event()
            return rec
        self._step(rec, "pre-check", "done", f"{len(pre)}/{len(pre)} checks passing")
        # 2. physical layer for any new devices or links (in a real network: the cabling ticket is already done)
        Lab(new_design).up()
        # 3. push configs, inside-out, remembering what was running for rollback
        self._step(rec, "deploy", "running")
        new_cfg = render_all(new_design)
        backup: dict[str, dict] = {}
        touched = [p["device"] for p in rec["plan"]]
        try:
            for name in touched:
                dev = Router(name)
                backup[name] = {"frr": dev.running_config() if name in old_design.routers else None}
                cmds = dev.apply(new_cfg[name]["frr"])
                if "nft" in new_cfg[name]:
                    dev.apply_firewall(new_cfg[name]["nft"])
                    self._remember_firewall(name, dev)
                self._step(rec, "deploy", "running", f"{name}: {len(cmds)} commands")
        except DeviceError as e:
            self._step(rec, "deploy", "failed", str(e))
            return self._rollback(rec, old_design, backup, f"deploy failed: {e}")
        self._step(rec, "deploy", "done", f"{len(touched)} devices updated")
        # 4. wait for routing to converge, then 5. verify everything the new intent promises
        self._step(rec, "converge", "running")
        ok, _, secs = chk.wait_converged(new_design, timeout=float(os.environ.get("LATTICE_CONVERGE_TIMEOUT", "40")))
        self._step(rec, "converge", "done" if ok else "failed", f"{'converged' if ok else 'not converged'} after {secs:.1f}s")
        self._step(rec, "post-check", "running")
        post = self._checks_with_grace(new_design, rec, "post-check")
        rec["checks"] = {"pre": [c.to_dict() for c in pre], "post": [c.to_dict() for c in post]}
        failed = [c for c in post if not c.ok]
        if failed:
            self._step(rec, "post-check", "failed", f"{len(failed)} failing: " + "; ".join(f"{c.name} ({c.detail})" for c in failed[:4]))
            return self._rollback(rec, old_design, backup, f"{len(failed)} post-checks failed")
        self._step(rec, "post-check", "done", f"{len(post)}/{len(post)} checks passing")
        self.store.set_current(new_intent)
        rec["status"] = "completed"
        self._step(rec, "commit", "done", "intent updated; this is now the source of truth")
        return rec

    def _checks_with_grace(self, design: Design, rec: dict | None = None, step: str = "") -> list:
        """Run every check; failures get re-tested for a few seconds (new adjacencies take a moment to fill every FIB)."""
        result = chk.all_checks(design)
        deadline = time.time() + float(os.environ.get("LATTICE_CHECK_GRACE", "10"))
        while not all(c.ok for c in result) and time.time() < deadline:
            if rec:
                self._step(rec, step, "running", f"{sum(not c.ok for c in result)} not passing yet, re-testing")
            time.sleep(3)
            result = chk.all_checks(design)
        return result

    def _rollback(self, rec: dict, old_design: Design, backup: dict, why: str) -> dict:
        self._step(rec, "rollback", "running", why)
        old_cfg = render_all(old_design)
        for name in backup:
            dev = Router(name)
            if name in old_cfg:
                dev.apply(old_cfg[name]["frr"])
                if "nft" in old_cfg[name]:
                    dev.apply_firewall(old_cfg[name]["nft"])
                    self._remember_firewall(name, dev)
            else:  # a device the change introduced: wipe it
                dev.apply(f"hostname {name}\nservice integrated-vtysh-config\n")
        ok, _, secs = chk.wait_converged(old_design)
        restored = chk.all_checks(old_design)
        rec.setdefault("checks", {})
        rec["checks"] = {**(rec["checks"] or {}), "after_rollback": [c.to_dict() for c in restored]}
        good = all(c.ok for c in restored)
        rec["status"] = "rolled-back"
        self._step(
            rec,
            "rollback",
            "done" if good else "failed",
            f"previous configuration restored on {len(backup)} devices; {sum(c.ok for c in restored)}/{len(restored)} checks passing",
        )
        return rec

    # ------------------------------------------------------------------ drift
    def _remember_firewall(self, name: str, dev: Router) -> None:
        (self.store.root / "firewall" / f"{name}.nft").write_text(dev.firewall_ruleset())

    def deploy_all(self) -> dict[str, int]:
        """Push the current intent to every device (initial build / full reconcile)."""
        design = self.design()
        Lab(design).up()
        out = {}
        for name, files in sorted(render_all(design).items(), key=lambda kv: APPLY_ORDER[design.routers[kv[0]].role]):
            dev = Router(name)
            out[name] = len(dev.apply(files["frr"]))
            if "nft" in files:
                dev.apply_firewall(files["nft"])
                self._remember_firewall(name, dev)
        self.on_event()
        return out

    def drift(self) -> list[dict]:
        design = self.design()
        cfg = render_all(design)
        report = []
        for name in design.routers:
            dev = Router(name)
            entry = {"device": name, "frr": [], "firewall": None}
            try:
                entry["frr"] = dev.delta(cfg[name]["frr"])
                if "nft" in cfg[name]:
                    want_file = self.store.root / "firewall" / f"{name}.nft"
                    want = want_file.read_text() if want_file.exists() else ""
                    have = dev.firewall_ruleset()
                    if normalise_nft(want) != normalise_nft(have):
                        entry["firewall"] = config_diff(want + "\n", have + "\n", f"{name}/nftables").replace("(running)", "(intended)", 1)
            except DeviceError as e:
                entry["error"] = str(e)
            entry["drifted"] = bool(entry["frr"] or entry["firewall"] or entry.get("error"))
            report.append(entry)
        return report

    def reconcile(self, devices: list[str] | None = None) -> list[str]:
        design = self.design()
        cfg = render_all(design)
        fixed = []
        for d in self.drift():
            if d["drifted"] and (devices is None or d["device"] in devices):
                dev = Router(d["device"])
                dev.apply(cfg[d["device"]]["frr"])
                if "nft" in cfg[d["device"]]:
                    dev.apply_firewall(cfg[d["device"]]["nft"])
                    self._remember_firewall(d["device"], dev)
                fixed.append(d["device"])
        self.on_event()
        return fixed


def bootstrap(store: Store, intent_path: str | Path) -> None:
    """First run: the repository's intent becomes the current state."""
    if not store.current_path.exists():
        intent = yaml.safe_load(Path(intent_path).read_text())
        problems = validate(intent)
        if problems:
            raise IntentError(problems)
        store.set_current(intent)
