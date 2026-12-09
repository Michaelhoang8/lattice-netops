<p align="center"><img src="docs/media/banner.png" alt="Lattice: describe the network once, get safe automated changes"></p>

<p align="center">
  <a href="../../actions/workflows/ci.yml"><img src="../../actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/routing-FRR%20%C2%B7%20BGP%20%C2%B7%20OSPF-c6ff3d" alt="FRR">
  <img src="https://img.shields.io/badge/firewall-nftables-31e8c4" alt="nftables">
  <img src="https://img.shields.io/badge/automation-Python%20%C2%B7%20Ansible%20%C2%B7%20Jinja-a98bff" alt="automation">
</p>

## What is this?

A company network is dozens of routers and firewalls, each with hundreds of lines of hand-typed configuration. Most outages start with someone typing a change into one of them.

**Lattice is the "automate it" alternative.** You describe the network once, in one readable file: the offices, the links between them, who may talk to whom. Lattice then:

1. **Writes every router and firewall configuration** from that description, so nobody types configs by hand.
2. **Rolls out changes like a careful engineer would.** It checks the change makes sense, shows exactly what will change on each device, confirms the network is healthy first, applies the change, then **tests that everything still works**. If anything broke, it **puts the old configuration back automatically**.
3. **Notices when someone changes a device by hand** ("drift") and can put it back.

It runs against a **real network**: routers running FRR (the open-source routing suite used in production by large operators), with real BGP and OSPF and real firewalls. Real packets flow, links really fail and routing really heals. The network belongs to a fictional payments company with data centres in Calgary and Toronto, a branch in Edmonton and two internet providers.

### See it run

<p align="center"><img src="docs/media/demo.webp" alt="Demo: path trace, WAN failure and recovery, adding a branch, a bad change rolled back, drift detected and fixed" width="100%"></p>
<p align="center"><sub>Real recording of the running system (sped up 1.7×). <a href="docs/media/demo.mp4">MP4 version</a>.</sub></p>

| Step | What happens |
|---|---|
| 1 | The **live map**: every router, link and BGP/OSPF session, read from the routers every 2 seconds. A **path trace** follows a card payment from an Edmonton store to the Toronto database, hop by hop, using the routers' real forwarding tables |
| 2 | The **main Calgary–Toronto fibre is cut**. The link turns red, routing reconverges in about 2 seconds and the traced path moves to the backup route |
| 3 | A change to **add a Vancouver branch** is proposed. Lattice shows the exact config lines that will change on each of the 3 routers. On approval it runs the pipeline: pre-check, deploy, wait for routing, then **35 post-checks** |
| 4 | The new branch is on the map and its point-of-sale terminal reaches the payments API |
| 5 | A **bad firewall change** (someone rewrote the rules and accidentally removed HTTPS) is applied. Post-checks catch that customers can no longer reach the payments API, and Lattice **rolls it back by itself** |
| 6 | Someone **edits a router by hand** (an OSPF cost, a static route and an opened RDP port). Drift detection flags exactly those lines, and one click puts them back |
| 7 | The generated configuration that Lattice wrote |

<table>
<tr><td><img src="docs/media/wan-failure.png" alt="WAN failure"></td><td><img src="docs/media/change-rollback.png" alt="Automatic rollback"></td></tr>
<tr><td align="center"><sub>Fibre cut: the path reroutes over the Edmonton secondary link</sub></td><td align="center"><sub>Post-checks fail, so the previous config is restored automatically</sub></td></tr>
<tr><td><img src="docs/media/change-plan.png" alt="Change plan"></td><td><img src="docs/media/drift.png" alt="Drift"></td></tr>
<tr><td align="center"><sub>Plan: per-device diffs to review before approving</sub></td><td align="center"><sub>Drift: a hand edit found and ready to reconcile</sub></td></tr>
</table>

## How it works

<p align="center"><img src="docs/media/arch.png" alt="Architecture"></p>

## For network engineers

<details open>
<summary><b>The network</b></summary>

- **AS65100** with the public prefix `203.0.113.0/24`, multihomed to two transit providers (AS64500 and AS64510) over **eBGP**. Each edge announces only the aggregate (prefix-list `OUR-PUBLIC out`), anchored by a Null0 static, and filters bogons and its own space inbound.
- **iBGP** between the edge routers runs over loopbacks with `next-hop-self`. **OSPF area 0** carries loopbacks and internal links: point-to-point, 1 s/4 s timers, passive LANs, and the edges originate a default.
- Two DCs joined by a primary fibre (cost 10) and a backup path through the edges (cost 100). The Edmonton branch is dual-homed (cost 10 / 50).
- **nftables** on both edges: traffic arriving on transit links is matched against the intent's policy (HTTPS to the payments API, ICMP), the default is drop, and there are per-rule counters.
- The IP plan is generated: /31s for every link from a pool and /32 loopbacks. Interface names follow the neighbour (`to-yyz-core`), so adding a link never renumbers anything, and removed links keep their address slot.
</details>

<details>
<summary><b>Change pipeline</b></summary>

`validate → plan → pre-check → deploy → converge → post-check → commit | rollback`

- **Validate**: unknown routers or sites, duplicate links, overlapping address space, hosts outside their subnet, ISP ASN collisions, bad policy references. All problems are reported at once, before anything is touched.
- **Plan**: unified diffs of each device's generated config, for review and approval.
- **Pre-check**: refuses to change a network that's already unhealthy.
- **Deploy**: `frr-reload` works out the minimal command set from the running config. nftables is syntax-checked, then loaded in one atomic transaction. Devices are changed inside-out (branch → core → edge) so a change never cuts the path it's being deployed over.
- **Converge**: waits until every expected BGP session is Established and every OSPF adjacency is Full.
- **Post-check**: protocol state, a **reachability matrix** (real pings between hosts) and **firewall tests** (real TCP connections that must be allowed or blocked), all defined in the intent.
- **Rollback**: if any post-check fails, the previous configuration goes back on every touched device and the checks run again to confirm recovery.

Change sets are small YAML files (`changes/`). They can add routers, links, LANs and tests, override link attributes, retire links, or rewrite policies.
</details>

<details>
<summary><b>Ansible</b></summary>

`ansible/` deploys the same intent with Ansible: a **dynamic inventory** built from the design, the **same Jinja templates**, `frr-reload --test` for a dry run in `--check --diff` mode, an atomic nftables load, and a verify play that waits for every BGP session. A test makes the Ansible run and the Lattice engine agree, leaving no drift either way.

```bash
cd ansible && sudo ansible-playbook deploy.yml --check --diff
```
</details>

<details>
<summary><b>CLI</b></summary>

```bash
lattice validate [change.yaml]      # check the intent (with a change applied)
lattice render --out build/configs  # write every config to disk
sudo lattice deploy                 # build the lab and push the intent
sudo lattice plan changes/add-vancouver-branch.yaml
sudo lattice apply changes/drain-wan-1.yaml
sudo lattice check                  # BGP, OSPF, reachability, firewall
sudo lattice trace pos-yeg db-yyz   # follow the live forwarding path
sudo lattice drift && sudo lattice reconcile
sudo lattice serve                  # the dashboard on :8080
```
</details>

## Run it

Lattice needs Linux and root, because each router is a network namespace.

```bash
# Docker: everything in one privileged container
docker build -t lattice . && docker run --rm --privileged -p 8080:8080 lattice
# then open http://localhost:8080

# or directly on Ubuntu 24.04
sudo apt install frr frr-pythontools iproute2 nftables iputils-ping
pip install -e ".[dev]"
sudo lattice serve
```

## Testing

- **23 tests**. 15 are unit tests for validation, the IP plan, change merging and rendering, and need no root. 8 run against the **live lab**: every promise in the intent holds, ISPs never learn private space, the edge firewall holds, a **WAN fibre cut reroutes in under 20 seconds**, drift is detected and reconciled, invalid changes touch nothing, the broken firewall change is **rolled back**, the new branch builds end to end, and **Ansible agrees** with the engine.
- CI (GitHub Actions) installs FRR on the runner and runs the lab tests as root. It drives the CLI end to end (`deploy → check → trace → apply → drift`), builds the container, brings the whole network up inside it and checks every session through the API. It also lints Python, YAML and Ansible and scans with Trivy.

## Honest scope

- The routers are **FRR on Linux**, not Cisco, Juniper or Palo Alto hardware, and they're reached locally (`vtysh` in each namespace) instead of over SSH or NETCONF. The automation patterns are the same ones you'd use against real gear, but the device drivers would differ.
- The ISPs, the company and the traffic are simulated. There's no load balancer, and no Terraform or cloud networking in this project.
- The dashboard has no login. It's a lab tool.

## Why I built it

Network automation roles (in payments, energy and telecom) ask for Python, Ansible, source-of-truth driven configuration, and safe changes to routing and firewall policy. I wanted a project where each of those really runs against real routing protocols.

<details>
<summary>Re-recording the demo</summary>

```bash
sudo LATTICE_STATE=/tmp/fresh lattice serve &
python scripts/record_demo.py --url http://127.0.0.1:8080 --out docs/media
ffmpeg -i docs/media/demo.webm -vf "setpts=PTS/1.7,fps=12,scale=1280:-2" -c:v libwebp_anim -q:v 68 -loop 0 docs/media/demo.webp
```
</details>

MIT licensed.
