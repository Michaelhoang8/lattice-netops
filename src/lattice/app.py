"""Lattice NOC dashboard + API."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from pathlib import Path

import yaml
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse

from . import checks as chk
from .changes import ChangeManager, Store, bootstrap
from .device import DeviceError, Router
from .lab import Lab
from .render import render_all

log = logging.getLogger("lattice")


class Poller:
    """Collects live control-plane state every couple of seconds for the dashboard."""

    def __init__(self, cm: ChangeManager, interval: float = 2.0):
        self.cm = cm
        self.interval = interval
        self.snapshot: dict = {"ts": 0, "routers": {}, "links": {}, "checks": []}
        self.version = 0
        self.events: list[dict] = []
        self._stop = threading.Event()
        self._last_links: dict[str, bool] = {}
        self._last_bgp: dict[str, str] = {}

    def bump(self) -> None:
        self.version += 1

    def event(self, kind: str, text: str) -> None:
        self.events.append({"ts": time.time(), "kind": kind, "text": text})
        self.events = self.events[-200:]
        self.bump()

    def collect(self) -> dict:
        design = self.cm.design()
        links = Lab(design).link_state()

        def one(name: str) -> tuple[str, dict]:
            r = design.routers[name]
            dev = Router(name)
            try:
                return name, {
                    "up": True,
                    "bgp": dev.bgp_peers() if r.neighbors else {},
                    "ospf": dev.ospf_neighbors() if r.role != "isp" else [],
                    "routes": dev.route_count(),
                    "firewall": dev.firewall_counters() if r.firewall else {},
                }
            except (DeviceError, OSError) as e:
                return name, {"up": False, "error": str(e)}

        with ThreadPoolExecutor(8) as ex:
            routers = dict(ex.map(one, list(design.routers)))
        checks = chk.protocol_checks(design, links)
        # events for things that changed
        for name, up in links.items():
            if name in self._last_links and self._last_links[name] != up:
                self.event("link", f"Link {name} {'restored' if up else 'DOWN'}")
        self._last_links = links
        for name, st in routers.items():
            for ip, p in (st.get("bgp") or {}).items():
                key = f"{name}/{ip}"
                if key in self._last_bgp and self._last_bgp[key] != p["state"]:
                    self.event("bgp", f"{name}: BGP {p['desc'] or ip} {self._last_bgp[key]} → {p['state']}")
                self._last_bgp[key] = p["state"]
        snap = {"ts": time.time(), "routers": routers, "links": links, "checks": [c.to_dict() for c in checks]}
        sig = hashlib.sha1(
            json.dumps(
                {
                    "l": links,
                    "c": snap["checks"],
                    "b": {n: {i: p["state"] for i, p in (s.get("bgp") or {}).items()} for n, s in routers.items()},
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        if sig != getattr(self, "_sig", None):
            self._sig = sig
            self.bump()
        self.snapshot = snap
        return snap

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.collect()
            except Exception:  # noqa: BLE001
                log.exception("poll failed")
            self._stop.wait(self.interval)

    def start(self) -> None:
        threading.Thread(target=self.run, name="poller", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()


def create_app(
    state_dir: str | None = None,
    intent_path: str | None = None,
    changes_dir: str | None = None,
    start_background: bool = True,
    deploy_on_start: bool = True,
) -> FastAPI:
    store = Store(Path(state_dir or os.environ.get("LATTICE_STATE", "state")))
    bootstrap(store, intent_path or os.environ.get("LATTICE_INTENT", "intent/network.yaml"))
    poller: Poller | None = None
    cm = ChangeManager(store, on_event=lambda: poller and poller.bump())
    poller = Poller(cm)
    catalog_dir = Path(changes_dir or os.environ.get("LATTICE_CHANGES", "changes"))
    app = FastAPI(title="Lattice network automation")
    app.state.cm, app.state.poller = cm, poller

    @app.on_event("startup")
    def _startup() -> None:
        if deploy_on_start:
            cm.deploy_all()
        if start_background:
            poller.start()

    @app.on_event("shutdown")
    def _shutdown() -> None:
        poller.stop()

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index():
        return resources.files("lattice").joinpath("static/index.html").read_text()

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "busy": cm.busy.locked()}

    @app.get("/api/topology")
    def topology():
        d = cm.design()
        return {
            **d.to_dict(),
            "policies": d.intent.get("policies", {}),
            "tests": d.intent.get("tests", {}),
            "public_prefix": d.intent["public_prefix"],
        }

    @app.get("/api/state")
    def state():
        if not poller.snapshot["ts"]:
            poller.collect()
        return {**poller.snapshot, "events": poller.events[-60:], "busy": cm.busy.locked()}

    @app.get("/api/stream")
    async def stream(request: Request):
        async def gen():
            last = -1
            while not await request.is_disconnected():
                if poller.version != last:
                    last = poller.version
                    yield f"data: {json.dumps({'v': last})}\n\n"
                await asyncio.sleep(0.4)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/api/path")
    def path(src: str, dst: str):
        try:
            return chk.trace(cm.design(), src, dst)
        except KeyError as e:
            raise HTTPException(404, str(e)) from e

    @app.get("/api/tests")
    def tests():
        d = cm.design()
        out = chk.reachability_checks(d) + chk.firewall_checks(d)
        return [c.to_dict() for c in out]

    @app.post("/api/links/{name}")
    def set_link(name: str, up: bool):
        try:
            Lab(cm.design()).set_link(name, up)
        except KeyError as e:
            raise HTTPException(404, f"no link {name}") from e
        poller.event("chaos", f"{'Restored' if up else 'Failed'} link {name} (lab)")
        threading.Thread(target=poller.collect, daemon=True).start()
        return {"link": name, "up": up}

    # ---------------------------------------------------------------- changes
    @app.get("/api/catalog")
    def catalog():
        out = []
        for f in sorted(catalog_dir.glob("*.yaml")):
            c = yaml.safe_load(f.read_text())
            out.append(
                {
                    "file": f.name,
                    "title": c.get("title"),
                    "description": c.get("description"),
                    "author": c.get("author"),
                    "yaml": f.read_text(),
                }
            )
        return out

    @app.get("/api/changes")
    def changes():
        return [
            {k: v for k, v in c.items() if k not in ("plan", "checks")} | {"devices": [p["device"] for p in c["plan"] or []]}
            for c in store.list()
        ]

    @app.get("/api/changes/{cid}")
    def change(cid: str):
        c = store.get(cid)
        if not c:
            raise HTTPException(404, "no such change")
        return c

    @app.post("/api/changes", status_code=201)
    def submit(body: str = Body(..., media_type="text/plain")):
        try:
            change = yaml.safe_load(body)
            assert isinstance(change, dict)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(422, f"not a YAML mapping: {e}") from e
        rec = cm.submit(change)
        poller.event("change", f"{rec['id']} submitted: {rec['title']} ({rec['status']})")
        return rec

    @app.post("/api/changes/{cid}/apply", status_code=202)
    def apply(cid: str):
        c = store.get(cid)
        if not c or c["status"] != "planned":
            raise HTTPException(409, "change is not waiting to be applied")
        if cm.busy.locked():
            raise HTTPException(409, "another change is being applied")
        poller.event("change", f"{cid} approved and applying")

        def run():
            try:
                r = cm.apply(cid)
                poller.event("change", f"{cid} {r['status']}")
            except Exception as e:  # noqa: BLE001
                log.exception("apply failed")
                poller.event("change", f"{cid} error: {e}")

        threading.Thread(target=run, daemon=True).start()
        return {"id": cid, "status": "applying"}

    # ---------------------------------------------------------------- drift + configs
    @app.get("/api/drift")
    def drift():
        return cm.drift()

    @app.post("/api/drift/reconcile")
    def reconcile(device: str | None = None):
        fixed = cm.reconcile([device] if device else None)
        poller.event("drift", f"Reconciled {', '.join(fixed) or 'nothing'} back to intent")
        return {"fixed": fixed}

    @app.post("/api/devices/{name}/simulate-manual-edit")
    def tamper(name: str):
        """Lab only: pretend someone logged in and changed the box by hand, so drift detection has something to find."""
        d = cm.design()
        if name not in d.routers:
            raise HTTPException(404, "no such device")
        r = d.routers[name]
        dev = Router(name)
        p2p = next((i for i in r.interfaces if i.kind == "p2p" and i.ospf), None)
        cmds = ["configure terminal"]
        what = []
        if p2p:
            cmds += [f"interface {p2p.name}", f"ip ospf cost {p2p.cost + 7}", "exit"]
            what.append(f"OSPF cost on {p2p.name} {p2p.cost} → {p2p.cost + 7}")
        cmds += ["ip route 10.99.99.0/24 Null0"]
        what.append("static route 10.99.99.0/24 added")
        dev.vtysh(*cmds)
        if r.firewall:
            dev.nft("insert", "rule", "inet", "lattice", "from_internet", "tcp", "dport", "3389", "accept")
            what.append("firewall: RDP 3389 opened from the internet")
        poller.event("drift", f"Out-of-band edit on {name}: {'; '.join(what)}")
        return {"device": name, "changed": what}

    @app.get("/api/config/{name}")
    def config(name: str):
        d = cm.design()
        if name not in d.routers:
            raise HTTPException(404, "no such device")
        files = render_all(d)[name]
        dev = Router(name)
        return {"device": name, "intended": files.get("frr"), "firewall": files.get("nft"), "running": dev.running_config()}

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(), host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8080")), log_level="warning")


if __name__ == "__main__":
    main()
