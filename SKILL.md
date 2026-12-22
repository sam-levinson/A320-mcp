---
name: a320-mcp
description: Context and procedures for the A320-mcp FlightGear pilot-monitoring MCP server, the A320-family simulation, and Bob's fpctl hardware. Use when acting as pilot monitoring, extending fg_pm.py, testing MCP tools, integrating FlightGear with OpenCode, or working with the A320-family FCU/FMGC data model.
---

# A320-mcp: agent context and memory

This file is the shared memory for agents working on **A320-mcp**. It records the
project's purpose, the verified FlightGear interfaces, the A320-family FCU/FMGC
behavior, the current implementation, and the operating rules Bob expects.

Keep this file current when behavior, paths, or assumptions change. Prefer
verified facts and exact property names over recollection.

---

## 1. What this project is

**A320-mcp** is a small Python **FastMCP** server that lets an LLM act as **pilot
monitoring (PM)** for an Airbus A320-family aircraft in FlightGear.

- The human is **pilot flying (PF)** and owns the stick, thrust levers,
  rudder, and brakes. Per Airbus CRM the thrust levers permanently belong to
  the PF.
- The LLM/PM handles non-latency-critical duties: reading state, setting FCU
  targets, tuning radios, setting the transponder, selecting flaps and
  operating the gear on the PF's command, and reporting back. When a command
  is unsafe (gear up on the ground), the PM challenges and refuses.
- The PM is **request-driven**, not autonomous. Autonomy and policy live outside
  the MCP layer for now.
- The server talks to FlightGear over its built-in HTTP interface, using the
  same `fcu.FCUController.*` entry points as the 3D cockpit and Bob's fpctl
  hardware. This preserves the simulation's managed/selected behavior.

The design principle is **"the MCP server is the PM's hands, not the PM's
judgment."** Expose a small number of semantic, validated, idempotent tools.
Do not expose raw `setprop` or arbitrary Nasal to the LLM.

---

## 2. Working with Bob

- Bob prefers a **measured, building-block approach**. Make one coherent change
  at a time, explain it, and let him review before moving on.
- Do not launch FlightGear, touch the fpctl hardware, or change global
  configuration without asking first. **Never start fgfs on your own** — if
  a live test needs the sim and it is not running, stop and ask Bob to
  start it (rule added 2026-12-21).
- Bob knows the A320-family internals well. Ask before assuming; use the
  reference repos instead of guessing.
- Keep summaries concrete: exact files, commands, property paths, and observed
  results.
- The reference repos (`A320-family`, `fpctl`) are **read-only** unless Bob
  explicitly asks for changes there.

---

## 3. Repositories and paths

| Path | Role | Current state (2026-12-10) |
| --- | --- | --- |
| `~/swapdisk/A320-mcp` | This project: MCP server, README, skill | Branch `approach-package`; 18 tools including open/managed vertical modes; situation block; permanent `tests/` suite |
| `~/swapdisk/A320-family` | Local fork of the A320-family FlightGear aircraft; reference for FCU/FMGC behavior | Branch `dev`, HEAD `26555dec` (2026-11-23), revision 2509; untracked `Models/Liveries/PW-NEO/FP.xml` and `4k/FP-fuselage.png` |
| `~/swapdisk/fpctl` | Bob's ESP32 hardware console firmware, protocol, and 3D models; reference | HEAD `c2bb952`, clean, current with upstream `main`; `fgfs/Protocol/fpctl.xml` matches the deployed file (fields 17/18 = `kts-display`/`mach-display`, field 21 = ALT managed dot) |

Upstream A320-family: `https://github.com/legoboyvdlp/A320-family`.
Bob's fork: `https://github.com/swapdisk/A320-family`.
fpctl: `https://github.com/swapdisk/fpctl`.

Use `~/swapdisk/fpctl` as the one and only fpctl reference; never any
other local copy. Do not confuse it (hardware) with
`/home/bmader/swapdisk/A320-mcp` (this MCP server).

### Environment snapshot

- Linux, FlightGear installed at `/usr/bin/fgfs`.
- Python `3.14.10`; no `uv` available; use `venv` + `pip`.
- FastMCP `4.2.7`; httpx `0.29.0` in `.venv`.
- OpenCode `v2.4.4`; the dev-session model (GLM-5.3) has **no image
  input** — the agent cannot see screenshots or photos (verified
  2026-12-10). Flight-testing of MCP tools runs on
  `google/gemini-3.8-flash` in a separate session (multimodal, ~2 s
  response measured 2026-12-11).
- Display `:0` is present; `xvfb-run` is not installed.
- MCP server `a320-pm` is configured globally in
  `~/.config/opencode/opencode.json` with `FG_HTTP=http://127.0.0.1:5400`
  (Bob's FG httpd port; the `fg_pm.py` code default is 8080) and reports
  `connected`.

---

## 4. Architecture and data flow

```
LLM / MCP client
      |
      |  MCP tools (get_state, set_speed, ...)
      v
fg_pm.py  (FastMCP, Python)
      |
      |  HTTP /json, POST /json, POST /run.cgi?value=nasal
      v
FlightGear HTTP server (--httpd=127.0.0.1:5400)
      |
      |  property tree + Nasal
      v
A320-family aircraft Nasal
  fcu.FCUController.*  <-- also used by 3D cockpit and fpctl
  fmgc.*, rmp.*, atc.*, mcdu.*
```

The server currently uses **HTTP only**. Telnet is documented below because
fpctl already uses it and because its `nasal` command returns errors/output that
HTTP `/run.cgi` does not.

---

## 5. FlightGear interfaces

### 5.1 HTTP (`--httpd`)

`--httpd=[address:]port` enables the FlightGear HTTP server (historically the
"Phi" interface). The installed `httpd-settings.xml` registers these handlers:

| URI | Method | Purpose |
| --- | --- | --- |
| `/json/<path>?d=N` | GET | Read a property node/subtree as JSON. `d` is depth; values below 1 are treated as 1. |
| `/json/<path>` | POST | Set a node. Body `{"value": ...}` sets a scalar; `{"children":[...]}` sets a subtree. |
| `/run.cgi?value=<command>` | POST | Execute an FG command with a property-tree argument. |
| `/props/` | GET | HTML property browser. |
| `/screenshot?canvasindex=N&type=jpg` | GET | Screenshot of a canvas. The A320 Web MCDU uses `canvasindex=18`. |
| `/pkg/`, `/flighthistory/`, `/navdb` | GET | Other FlightGear handlers. |

WebSocket endpoints (available for future event-driven work):

- `/PropertyListener` — subscribe to property changes with
  `{"command":"addListener","nodes":["/path", ...]}`; the server pushes JSON.
- `/PropertyTreeMirror/<path>` — mirror a property subtree.

#### Running Nasal over HTTP

`POST /run.cgi?value=nasal` with:

```json
{"children":[{"name":"script","index":0,"value":"fcu.FCUController.SPDPull();"}]}
```

This is exactly how the A320 Web MCDU drives the MCDU
(`mcdu.button("...", 0);`). The response is `ok.` when the `nasal` command
exists, **not** when the script succeeds. Always verify by reading properties
back.

#### HTTP examples

```sh
curl -s 'http://127.0.0.1:5400/json/it-autoflight/input?d=1' | jq
curl -s 'http://127.0.0.1:5400/json/sim/aircraft?d=1'

curl -s -X POST 'http://127.0.0.1:5400/json/it-autoflight/input/alt' \
  -H 'Content-Type: application/json' -d '{"value":24000}'

curl -s -X POST 'http://127.0.0.1:5400/run.cgi?value=nasal' \
  -H 'Content-Type: application/json' \
  -d '{"children":[{"name":"script","value":"fcu.FCUController.SPDPull();"}]}'
```

#### Nav database (`/navdb`)

`GET /navdb?q=...` returns GeoJSON from the nav database (grammar verified
2026-12-10 from `NavdbUriHandler.cxx`; wrong shapes answer
`{ 'error': 'bad request' }` 400):

```sh
# Airport record: name, elevation, runways, and comm frequencies
curl -gs 'http://127.0.0.1:5400/navdb?q=airport&id=KRDU&i=y'

# Transmitters in range; ILS features carry frequency + localizer-course
curl -gs 'http://127.0.0.1:5400/navdb?q=findWithinRange&lat=35.88&lon=-78.79&range=30&type=ils&i=y'
```

Used ad-hoc during the 2026-12-10 approach to pull all of KRDU's tower/
approach/ground frequencies and its four ILS courses; it is the data
source for a future `get_airport_info` tool.

### 5.2 Telnet (`--telnet`)

FlightGear's telnet server is line-oriented, terminated by `\r\n`. Verified
commands:

| Command | Behavior |
| --- | --- |
| `get <path>` / `show <path>` | Read a value. In prompt mode it returns `name = 'value' (type)`. |
| `set <path> <value...>` | Set a string value, with confirmation in prompt mode. |
| `seti <path> <int>` | Set an int. |
| `setd <path> <double>` / `setf` | Set a double/float. |
| `ls [path]`, `ls2 [path]` | List children; `ls2` gives count/name/index/type/value. |
| `dump [path]` | Dump XML for a node. |
| `cd`, `pwd` | Change/print current path. |
| `run <command> key=value ...` | Execute an FG command with arguments. |
| `subscribe <path>` | Push `path=value` when the property changes. |
| `unsubscribe <path>` | Remove a listener. |
| `data` / `prompt` | Switch between raw-value and formatted modes. |
| `nasal` | Begin collecting Nasal until the EOF marker (default `##EOF##`). |
| `nasal eof <marker>` | Use a custom Nasal EOF marker. |
| `quit` / `exit` | Close the connection. |

Nasal over telnet requires `--allow-nasal-from-sockets`; otherwise the
`sim/secure-flag` check blocks it. This is what `bin/nasalx.sh` uses.

Example:

```sh
printf 'nasal\r\nfcu.FCUController.SPDPull();\r\n##EOF##\r\n' | nc 127.0.0.1 5401
```

Telnet Nasal returns stdout and errors to the client, unlike HTTP
`/run.cgi?value=nasal`. That makes telnet useful for debugging Nasal.

### 5.3 Security

- FlightGear's HTTP interface has **no authentication**.
- `/run.cgi?value=nasal` can execute arbitrary Nasal (remote code execution).
- Bind `--httpd` to `127.0.0.1`; never expose it to a show or venue network.
- `--telnet` also has no authentication. Firewall it.
- Keep the MCP server on stdio, or on localhost with `--http`.
- Do not add a raw `setprop`/`nasal` tool to the LM-facing tool set.

---

## 6. A320-family model

Reference files in `~/swapdisk/A320-family`:

| File | Role |
| --- | --- |
| `Nasal/FMGC/FCU.nas` | `FCUController`; what knobs and buttons do. Shared by 3D cockpit, keyboard, fpctl, and MCP. |
| `Nasal/FMGC/FMGC-b.nas` | Node declarations (`Input`, `Internal`, `Output`, `Text`, `Custom`) and the ITAF update loop, including timed display logic. |
| `Nasal/FMGC/FMGC.nas` | Guidance and managed targets, including `ManagedSPD`. |
| `Nasal/FMGC/FMGC-c.nas` | Additional FMGC/PFD mode helpers. |
| `Systems/a320-indicators.xml` | Property rules deriving `/controls/indicators/fcu-*` and display values. |
| `Models/FlightDeck/a320.flightdeck.xml` | 3D cockpit model; FCU text objects, dashes, dots. |
| `Nasal/Panels/rmp.nas` | Radio Management Panel behavior. |
| `Nasal/Panels/atc.nas` | Transponder panel behavior. |
| `Nasal/MCDU/MCDU.nas` | MCDU logic; `mcdu.button(...)` is used by the Web MCDU. |
| `A32X-Checklists.xml` | Checklist/procedure data for future PM checklist tools. |

### 6.1 Globals

After aircraft initialization the Nasal globals include:

- `fcu.FCUController`
- `fmgc`
- `rmp`
- `atc`
- `mcdu`
- `systems`
- `pts` (property-tree aliases)

These do not exist until the A320-family aircraft is loaded. Tools should fail
with "aircraft not initialized" rather than assume them.

### 6.2 FCU property namespaces

| Prefix | Meaning |
| --- | --- |
| `/it-autoflight/input/*` | Targets used by guidance and autothrottle. |
| `/it-autoflight/internal/*` | Managed/internal FMGC values. |
| `/it-autoflight/output/*` | Engaged/armed modes and outputs. |
| `/it-autoflight/custom/*` | Display/UI state, including managed-mode preview timers. |
| `/it-autoflight/text/*` | FMA display text (`lat`, `spd`, `vert`). |
| `/controls/indicators/fcu-*` | Derived annunciations (lights, dashes, dots) consumed by the 3D model and fpctl. |
| `/FMGC/FCU-working` | Whether the FCU is powered/initialized. |

Key FCU properties:

| Property | Type | Notes |
| --- | --- | --- |
| `input/kts` | INT | Selected/managed target in knots. `ManagedSPD` rewrites this every 0.25 s in managed mode. |
| `input/mach` | DOUBLE | Selected/managed target in Mach. Same managed rewrite. |
| `input/kts-mach` | BOOL | `0` = knots, `1` = Mach. Toggled by `IASMach()`. |
| `input/spd-managed` | BOOL | Managed speed engaged. |
| `input/kts-preview` | INT | Preview target while in managed speed. |
| `input/mach-preview` | DOUBLE | Preview target while in managed speed. |
| `input/kts-display` | INT | Derived: preview in managed mode, actual in selected mode. |
| `input/mach-display` | DOUBLE | Derived: preview in managed mode, actual in selected mode. |
| `input/kts-show` | INT | PFD idle-descent/ECON display; unrelated to the FCU window. |
| `input/mach-show` | DOUBLE | PFD idle-descent/ECON display; unrelated to the FCU window. |
| `input/hdg` | INT | Selected heading. |
| `input/lat` | INT | Lateral mode: `0` HDG, `1` NAV, `2` LOC, `3` transient HDG-HLD sync, `4` ALIGN, `5` RWY (T/O), `9` none. |
| `input/alt` | INT | Selected altitude in feet. |
| `input/vert` | INT | Vertical mode: `0` ALT HLD, `1` VS, `2` G/S, `3` ALT CAP, `4` FLCH, `5` FPA, `6` FLARE, `7` T/O CLB, `8` CLB/DES, `9` none. |
| `input/vs` | INT | Selected vertical speed in fpm. |
| `input/fpa` | DOUBLE | Selected flight path angle in degrees. |
| `custom/show-spd` | BOOL | `1` = show a value; `0` = dashes. |
| `custom/show-hdg` | BOOL | `1` = show heading; `0` = dashes. |
| `custom/trk-fpa` | BOOL | TRK/FPA display mode. |
| `output/ap1`, `output/ap2` | BOOL | Autopilot engagement. |
| `output/athr` | BOOL | Autothrust engagement. |
| `output/fd1`, `output/fd2` | BOOL | Flight director. |
| `output/lat`, `output/vert` | INT | Engaged lateral/vertical modes. |
| `output/loc-arm`, `output/gs-arm`, `output/lnav-arm` | BOOL | Armed modes. |
| `text/lat`, `text/spd`, `text/vert` | STRING | FMA texts. |

### 6.3 `FCUController` entry points

Verified functions in `FCU.nas`:

`init`, `loop`, `resetFailures`, `AP1`, `AP2`, `ATHR`, `FD1`, `FD2`, `APDisc`,
`ATDisc`, `IASMach`, `SPDPush`, `SPDPull`, `SPDAdjust`, `HDGPush`, `HDGPull`,
`HDGAdjust`, `LOCButton`, `TRKFPA`, `ALTPush`, `ALTPull`, `ALTAdjust`, `VSPush`,
`VSPull`, `VSAdjust`, `APPRButton`, `MetricAlt`.

Use these rather than writing `/it-autoflight/input/*` directly. They implement
mode transitions, clamps, display bookkeeping, and (for SPD/HDG) the timed
managed-mode preview.

### 6.4 Managed versus selected speed and heading

Airbus FCOM DSC-22_10-40-20 rule:

> In managed guidance the corresponding window is dashed. Turning a knob without
> pulling it displays a value that is the sum of the current target and the turn
> action. The display remains 45 s on HDG/TRK and V/S, and 10 s on SPD/MACH,
> before the dashes reappear. This rule does not apply to ALT.

Bob implemented this for the SPD/MACH window in A320-family PR #397
("Fix managed mode FCU preview display for SPD knob"), merged upstream in
`c35e44bf` on 2026-09-08. That PR is the reason the following properties exist:

- `custom/show-spd`
- `input/kts-preview`, `input/mach-preview`
- `input/kts-display`, `input/mach-display`

Behavior in the current A320-family `dev`:

- Managed mode normally: dashes + managed dot, `show-spd = 0`.
- Turning the SPD knob in managed mode: `spdInput()` sets `show-spd = 1` and
  stamps `Custom.spdTime`. `SPDAdjust` moves the preview. The managed dot stays
  lit. After 10 s the FMGC-b loop sets `show-spd = 0` again.
- Pulling within the window commits the preview to `input/kts`/`input/mach`.
  Pulling after the timeout uses current IAS/Mach.
- Pushing SPD sets managed, starts `ManagedSPD`, and resets `show-spd = 0` for
  immediate dashes.
- `ManagedSPD` writes the actual `input/kts`/`input/mach` every 0.25 s. It
  updates the previews only while `show-spd` is false, so it cannot clobber an
  active preview.
- `a320-indicators.xml` derives `fcu-spd-dash` from `show-spd ne 1` and
  defines `kts-display`/`mach-display` switches (preview when
  `spd-managed eq 1`, actual otherwise). **The fpctl serial protocol reads
  `kts-display`/`mach-display`** — both in the deployed
  `/usr/share/flightgear/Protocol/fpctl.xml` and in the canonical repo
  (`~/swapdisk/fpctl/fgfs/Protocol/fpctl.xml`, fields 17/18, plus a field
  21 "ALT managed dot") — so the hardware mirrors managed previews
  correctly: a knob-turn preview holds on the OLED for the full 10 s with
  no snap-back, empirically verified 2026-12-10.
- `a320.flightdeck.xml` reads `kts-display`/`mach-display` for the FCU text and
  gates the text visibility on `show-spd`.

Analogous but older behavior exists for HDG (`show-hdg`, `hdgTime`, 45 s) and
VS/FPA.

Important: the managed-descent work merged later (PR #434) touches the same
subsystem. A merge briefly dropped the `ktsPreview`/`machPreview` initializers;
commit `11051554` restored them. This area is merge-sensitive. If previews stop
working after an upstream merge, check those initializers and the
`show-spd` logic first.

### 6.5 Altitude

- `input/alt` is always a selected target. The ALT window does not use the
  managed/selected dash behavior.
- The sim clamps altitude to 100–49,000 ft. The MCP tool rounds to 100 ft.
- In this sim, `ALTPush` sets `input/vert = 8` and `ALTPull` sets `input/vert = 4`;
  those are vertical-mode transitions, not 100/1000 ft increment changes. Do not
  model a simple "altitude knob push/pull" as an increment toggle in the MCP.

### 6.6 Radios

Standard FlightGear properties:

| Radio | Property |
| --- | --- |
| COM1/2/3 | `/instrumentation/comm[0..2]/frequencies/selected-mhz` |
| NAV1/LS1 (ILS) | `/instrumentation/nav[0]/frequencies/selected-mhz` |
| NAV2 | `/instrumentation/nav[1]/frequencies/selected-mhz` |
| A320 VOR1 | `/instrumentation/nav[2]/frequencies/selected-mhz` |
| A320 VOR2 | `/instrumentation/nav[3]/frequencies/selected-mhz` |
| ADF1/2 | `/instrumentation/adf[0..1]/frequencies/selected-khz` |

The A320 RMP (`Nasal/Panels/rmp.nas`) reads these same nodes into its displays.
Useful RMP helpers if a realistic standby/transfer flow is needed later:

- `rmp.update_stby_freq(rmp_no, freq)`
- `rmp.update_chan_sel(rmp_no)`
- `rmp.transfer(rmp_no)`
- `rmp.update_active_vhf(vhf)`
- `rmp.update_displays_nav(nav)`

The RMP code has a TODO for HF, VOR, LS, and ADF support; some radio behavior is
cosmetic. For actual navigation, set the standard `/instrumentation/nav[...]`
properties. COM3 is VHF3 and defaults to data mode
(`/systems/radio/vhf3-data-mode = 1`).

### 6.7 Transponder

`Nasal/Panels/atc.nas`:

- `atc.transponderPanel.fastSetCode("4271")` — set the code and panel display.
- `atc.transponderPanel.modeSwitch(index)` — index into
  `["OFF","STANDBY","TEST","GROUND","ON","ALTITUDE"]`.
- `/systems/atc/transponder-code` — panel code string.
- `/instrumentation/transponder/id-code` — standard FG squawk; a listener syncs
  it to the panel.
- `/sim/gui/dialogs/radios/transponder-mode` — GUI mode string.
- `/instrumentation/transponder/inputs/knob-mode` — numeric mode.
- `/systems/electrical/outputs/transponder` — power.

On the ground the A320 model forces `GROUND` while weight-on-wheels for `ON` or
`ALTITUDE`. The tool accepts `GROUND` as a valid readback for those requests.

### 6.8 MCDU

The A320 Web MCDU demonstrates the pattern:

- Screenshot: `GET /screenshot?canvasindex=18&type=jpg` (png also works)
- Button press: `POST /run.cgi?value=nasal` with
  `{"children":[{"name":"script","value":"mcdu.button(\"A\", 0);"}]}`

**Vision check (2026-12-10):** the screenshot endpoint returns a valid PNG
(1024x864), but the current model (GLM-5.3) does not support image input —
the PM cannot *see* the MCDU screen. MCDU automation must instead be
property/text-based: source-dive `Nasal/MCDU/MCDU.nas` (and `MCDU-lines`
canvas Nasal) for page-state properties (line texts, title, scratchpad)
and expose those to the LLM as text. Screenshot reading remains available
to vision-capable models/clients.

**Text readback (verified live 2026-12-15).** There is no
`/instrumentation/mcdu/lines` buffer — that node 404s, and
`Nasal/property-tree-setup.nas` defines only `mcdu{1,2}-on` and
`mcdu{1,2}-contrast` there (the A3XX MCDU is by Octal450/mattmaring,
canvas-based). The screen text lives in three layers:

- `/MCDU[0]/`, `/MCDU[1]/` — page state only: `page` (e.g. "STATUS"),
  `active`, `active-system`, `last-fmgc-page`, `last-atsu-page`.
- Canvas internals — `/canvas/by-index/18` (MCDU1) and **19** (MCDU2);
  every `setText` writes a property node. A direct HTTP dump of the tree
  times out (too large), but Nasal walks it fine.
- **The clean path** — the `<canvas_mcdu>` Nasal module
  (`Models/Instruments/MCDU/MCDU.nas`, keyed per unit):
  `canvas_mcdu.MCDU_1["Simple_Title"].getText()` and siblings
  `Simple_L1..L6`, `Simple_R1..R6`, `Scratchpad`, `Simple_PageNum`.
  Verified live: reconstructs the full STATUS page semantically (title,
  six label/value row pairs, scratchpad showing "GPS PRIMARY", page
  number "X/X"). The element-name list is the `getKeys()` array at
  ~line 202 of that file (includes label elements); the literal string
  "TEXT" is an empty-field SVG placeholder — map to blank. The
  scratchpad itself is Nasal-side
  (`mcdu_scratchpad.scratchpads[i].scratchpad`), but its canvas element
  mirrors it.

**Future `get_mcdu_text` tool design:** a `/run.cgi` snippet walking the
~30 named elements per unit, mirrored to `/pm/mcdu[i]/...` properties for
HTTP readback (write-then-read) — a semantic 14-line text interface.
The 18/19 screenshots stay as the vision-model fallback.

**Full-page readback verified live (2026-12-15, PERF TAKE OFF page):**
every label/value/prompt on the screen is readable via the named
elements — left rows pair `Simple_L*n*S` (label) with `Simple_L*n`
(value), right rows likewise, `Simple_C*` is the center block, and
`PERFTO_*` are page-specific elements (V1/VR/V2 placeholder groups,
FE/SE/OE "=" glyphs). Three critical subtleties for the tool:

- **Hidden elements keep stale text.** The PERF TO render hides
  `Simple_L1..L3` when the V-speeds are unset (`v1-set` false under
  `/FMGC/internal/`), and they still held the previous page's text.
  The tool must capture VISIBILITY along with text, or present stale
  content as if on screen. Canvas `show()`/`hide()` state is the flag.
- **Value/placeholder gating comes from the FMGC**: `v1-set`,
  `to-flap-ths-set`, `flex-set`, etc. decide bracket-placeholder vs
  value rendering — cross-checkable against `/FMGC/internal/*`.
- **Nasal pitfalls learned the hard way:** there is no try/catch in
  Nasal; `die()` errors bypass `call()`'s error capture, and member
  access on canvas Group wrappers raises a fatal die — never touch
  unknown element types. `call(f, args, me, err)` only catches errors
  raised INSIDE `f`; argument-evaluation errors (like `el.getText`)
  escape it. `size()` fails on hashes — use `size(keys(hash))`.
  `node.getChild(name, index, create)` is not `node.getNode(path,
  create)` — a two-arg getChild means index 1, returning nil.

**Complete tool data source (verified live 2026-12-15, canvas walk v6):**
every element node under `/canvas/by-index/texture[18]/group/...` carries
`id`, `text`, `visible`, and TWO `center` children (x, y) as property
children — no object access needed at all; a pure property walk with
`getChild` reads everything. Assembly: sort visible elements by `center`
y (rows bucket within ~14 px), then x. Verified against Bob's eyes on
the PERF TO page — matches his sketch exactly, including the
three-element "F= 146" lines and the label-line/value-line LSK rows.

- **Visibility semantics (calibrated against Bob's eyes, 2026-12-15):**
  a `visible` flag child exists only where `hide()`/`show()` has been
  called; absent = inherit from ancestors (default visible).
  **Visibility is the AND of the element flag and every ancestor
  flag** — a group hide gates its whole subtree, and an element's own
  `visible=true` cannot override a hidden ancestor. Verified live:
  FPLN_FROM carries element flag true under a hidden FPLN group (not
  rendered), and Simple_PageNum's own flag 0 is real (no "X/X" on the
  PERF TO screen) — Bob confirmed both by eye. Walk implementation
  rule: only ever turn visibility OFF going down the tree; never let
  an element flag switch an inherited-hidden state back on.
- **Vector glyphs are not text:** the "[   ]" V-speed placeholders and
  the "<"/">" prompt arrows are drawn shapes — infer them from gating
  and LSK-prompt semantics.
- **Stale text in hidden fields:** `Simple_L1..L3` held a previous
  page's values ("0.5", "5.2/0057", "1.4") while the PERF TO render
  hid them — visibility filtering is what prevents the tool from
  reporting phantom V-speeds.

**Page-agnostic acceptance (verified live 2026-12-15):** the F-PLN
page — busiest in the book (scrolling legs, interleaved BRG/TRK/NM
sub-labels, group-gated TMPY decorations, uplinked route) —
reconstructed exactly with zero walk adjustments, verified against
Bob's eyes. Confirmations: the F-PLN page renders title-less (FROM
occupies the title row — the walk's "no title" was correct, not a
miss); `FPLN_Callsign` shows the flight number at top right; the
`ArrowLeft`/`ArrowRight` elements are the page-scroll arrows at the
title-row corners (vector glyphs, same class as LSK prompt arrows).
Two structurally different pages now pass (PERF TO: computed values
and placeholder gating; F-PLN: scrolling and decorations), supporting
the determinism argument: the walk mirrors the renderer's input, so
page-specific tuning should not be needed anywhere.

**INIT A acceptance + color/glyph capture (verified live 2026-12-16):**
INIT A (fully populated, no brackets) also reconstructed exactly; the
one correction from Bob's eyes — a blank line between the IRS INIT>
and WIND> prompts — falls out automatically from the row-band
structure: the 14-line text block is title line + 6 LSK rows ×
(label line y≈109+118k, value line y≈160+118k) + scratchpad; empty
bands render as blank lines. Color is capturable: every element has a
`fill` child (`rgb(22,153,182)` etc.), and the semantic palette is
live-readable at `/MCDUC/colors` (wht/grn/blu/amb/yel/mag) — map by
nearest match, element fills differ from palette by ±1 rounding.
Verified: all modifiable INIT A values read blu/cyan, labels and
prompts white, matching the annotated examples exactly. Glyph
visibility works for all 447 id-bearing elements (text or not):
ArrowLeft/Right vis=1 on INIT A (confirmed by eye), leg arrows 0,
PERFTO placeholder groups gated per page — this supplies the
`arrows` field and enables synthesizing amber "[ ]" placeholders from
placeholder-group visibility + fill.

**Glyph inventory and semantics (verified live 2026-12-16, ARRIVAL TO
KRDU page):** NO FCOM glyphs live in text strings — checked all 447
elements for `←→↑↓Δ*<>`: zero hits. Every glyph is a vector element
whose visibility the walk reads; the tool always synthesizes the
Unicode character. The sim reserves the glyph's character cell as a
leading space in the value text (" ILS05L" + arrow element). Proven
live: `arrow3L/4L/5L` (arrowsDepArr group) are the ← selection arrows
on the ARRIVAL page; `Simple_L6_Arrow` is the < on RETURN;
`ArrowLeft/ArrowRight` are the title-row page tabs. Named glyph
elements found in source: `WIND_UPDOWN` (slew), `IRSINIT_star` and
`WIND_INSERT_star` (vertical-revision stars, with show/hide logic).
FCOM glyph semantics (Bob's documentation) — the tool's mapping
table, keyed by element family + page context (arrow3L means
"select" on ARRIVAL pages but leg-slew on F-PLN):

| FCOM glyph | Unicode | Meaning | JSON tag |
| --- | --- | --- | --- |
| Selection arrow | `←` `→` | Pressing adjacent LSK activates prompt / selects data | `"action": "select"` |
| Submenu link | `<` `>` | Pressing adjacent LSK accesses another page | `"action": "page"` |
| Overfly waypoint | `Δ` | Aircraft will overfly the fixed point | `"overfly": true` |
| Turn direction | `←` `→` after WPT | Leg requires left/right turn | `"turn": "L"/"R"` |
| Vertical revision | `*` | Pressing adjacent LSK changes the active situation | `"rev_active": true` |
| Slew keys | `↑` `↓` | Value increment/decrement or page scroll | `"slew": "up_down"` |
| Data box | `[ ]` | Mandatory (amber) / optional (cyan) entry | `"entry_box": true` |

Open glyph questions for the build: the PERF TO star next to
"[M][ ]" (LSK2R) needs its element id looked up the same way as the
TMPY glyphs below (unnamed group inside a gated parent). The top
annunciator row (unnamed path glyphs at y≈15) is also glyph-only.

**Overfly Δ and TMPY state (verified live 2026-12-16, F-PLN with a
pending OVFY revision on TEBEE):**

- **The Δ is text, not a glyph element**: `Simple_L3` reads
  `"TEBEE@"` — the custom HoneywellMCDU.ttf font renders `@`
  (U+0040) as the overfly triangle. It comes free in the text layer;
  the tool translates `@` → `Δ` in waypoint context and emits
  `"waypoint": {"ident", "overfly": true}`. This is why no rendering
  logic exists in the MCDU source — the sim writes plain ASCII.
- **The ← and `*` revision prompts are unnamed groups** (`g4241` at
  x=41, `g4324` at x=988) nested inside `FPLN_TMPY_group` — they
  toggle with the group. The TMPY structure: `text3627`/`text3729`
  ("TMPY" labels, amber), `text3623`/`text3725` ("ERASE"/"INSERT"
  values, amber), plus the glyph groups — all gated by
  `FPLN_TMPY_group` visibility, which also yields a
  `"temporary": true` top-level flag.
- **Yellow revision color confirmed**: every revised-route element
  reads `rgb(237,237,0)` (palette `yel`, ±1 rounding) while labels
  and TIME predictions stay white; prompts are `#bb6100` (palette
  `amb`). Revised route yellow-until-INSERT/ERASE matches the flash
  PM's FCOM explanation.
- Scratchpad empty after the revision consumed the OVFY entry (the
  walk's missing text node = empty string — handle as `""`).
- Fifth page state accepted (F-PLN TMPY) with the walk unchanged.

**Header schema (agreed with the flash PM, 2026-12-16):** the F-PLN
top-right slot is the flight number (`FPLN_Callsign`), not
pagination — labeling it `page` would mislead an agent. The header
carries `"flight_number"`, `"page"`, `"page_total"` as separate
fields, each null when not rendered (`Simple_PageNum` is hidden on
every page observed so far).

**PERF TO star found (verified live 2026-12-16):** the `*` next to
"[M][ ]" at LSK2R is `PERFTO_TOSHIFT` at x=988 — named per-field
glyph elements follow the `PERFTO_<FIELD>` convention
(`PERFTO_V1/VR/V2` brackets, `PERFTO_TOSHIFT` star, `PERFTO_F/FE/SE/
OE` prefixes). With this, every FCOM glyph has a verified capture
mechanism (see the glyph table above). Open build details: the
star's node reads no `fill` (likely stroke-painted — capture
`stroke` for glyph elements); nine `fill=none` rects at the PERF TO
R1 row (`rect4343-4372`, x=870/909/949, y=166) render as nothing
visible to Bob — confirm and filter `fill=none`-no-stroke elements.
The scratchpad read empty after the TMPY revision resolved, and the
`INITB_ZFWCG_S` "/" leak from the first PERF TO walk did not recur
after the re-render — the walk mirrors renderer state faithfully,
leaks included.

**Placeholder squares and glyph coordinates (verified live
2026-12-16, Bob filled V1/VR/V2 = 138/140/145):** the nine rects
were the V-speed entry squares — children of the `PERFTO_V1/VR/V2`
groups (`group[9]/group[1..3]`), three stroke-drawn rects per group
(3 character positions, 39.5 px spacing). Filling the speeds set
them all `vis=0` and showed "138"/"140"/"145" in cyan via
Simple_L1-L3, exactly per the render code's gating. Corrections to
earlier hypotheses: **`fill=none` does not mean invisible** — the
squares are stroke-painted outlines (and so is the star, hence its
cyan color, confirmed by Bob as matching the "[M][ ]" text); and
**nested glyph-element `center` values are local coordinates** under
transformed parents (the rects read x=870-949 while rendering at the
left column) — trust text-element centers, and use the parent
group's center for nested glyphs. The placeholder mechanism is one
uniform pattern aircraft-wide (identical rect-stroke families under
group[4] FPLN, group[14], group[15], all correctly gated) —
placeholder-group visibility is the single gate for "[ ]" synthesis.
The glyph capture rule: record `stroke` as well as `fill` for glyph
elements; visibility is parent-gated, never fill-based.

**Build status (2026-12-17):** `get_mcdu_text` and `press_mcdu_keys`
are built, live-verified end-to-end, and committed on the
`mcdu-tools` branch. Reference output examples (the flash PM's
annotated JSON for INIT A, PERF TO, F-PLN, and F-PLN-TMPY/OVFY) live
in `examples/mcdu-*.json`.

**press_mcdu_keys entry points (verified live 2026-12-17):** the
aircraft splits MCDU key handling across FOUR Nasal entry points in the
`<mcdu>` module; the tool routes per key class and its canonical names
map to the sim's internal ones:

- `mcdu.button(btn, i)` — scratchpad keys: `A`-`Z`, `0`-`9`, `"DOT"`,
  `"SLASH"`, `"SP"`, `"PLUSMINUS"`, `"OVFY"` (empty scratchpad only,
  else NOT ALLOWED), `"CLR"` (dismiss message / backspace one char; on
  an empty pad types the literal "CLR"), `"LONGCLR"` (empty the pad).
  **Any unrecognized string sent here is typed literally** — the tool
  must route exactly and validate before pressing.
- `mcdu.lskbutton("1".."6", i)` / `mcdu.rskbutton("1".."6", i)`
- `mcdu.arrowbutton("left"/"right"/"up"/"down", i)`
- `mcdu.pagebutton(<name>, i)` — lowercase: `init perf prog data dirto
  f-pln radnav fuel-pred atc mcdu airport`. **SEC_FPLN has no handler
  in this aircraft** — excluded from the catalog like EXPED for the
  FCU.
- Unit index `i` is 0-based: 0 = left/MCDU1, 1 = right/MCDU2.

Operational semantics (source + Bob's eyes + live):

- **MENU page**: `mcdu.button` and `mcdu.pagebutton` are no-ops there;
  LSKs work. The menu-to-FMGC activation (LSK1L) is **asynchronous** —
  `settimer(..., 2)` sim-seconds — and pends while paused ("WAIT FOR
  SYSTEM RESPONSE" on the pad). Keystrokes and rendering otherwise work
  while paused (the scratchpad render is a synchronous
  `updateScratchpadCall`, and Bob verified the MCDU operational
  while paused).
- **CLR semantics**: `clear()` dismisses a Type I/II message or
  backspaces one character; `empty()` clears all; CLR on an empty pad
  displays "CLR" (the next press clears it). The tool's `CLR` maps to
  the short press, `CLR_ALL` to `"LONGCLR"`.
- **The scratchpad caps at 22 characters** — `addChar` silently drops
  beyond; the tool errors instead of letting characters vanish.
- The tool expands non-canonical strings character-by-character
  (case-insensitive; `-`/`+` → PLUS_MINUS; space → SP), hard-errors on
  unsupported characters, and guards near-miss key names
  (`LSK7L`-style typos) so they are never typed literally. Delays are
  Python-side (Nasal has no sleep): one `/run.cgi` per key plus
  `asyncio.sleep`. The response is the settled `get_mcdu_text` screen
  plus a `"pressed"` echo. Live-verified end-to-end on a fresh sim:
  menu activation, INIT navigation, city-pair/cost-index/cruise-FL
  transfers (the FMGC computed FL340/-53°), CLR/CLR_ALL/OVFY, and the
  14x24 text block.

### 6.9 Flaps

Verified against `Systems/a320-fcs.xml` (property-rule chain) and
`Models/Instruments/Upper-ECAM/Upper-ECAM.nas` (display):

- `/controls/flight/flaps` — the lever (0–1 analog; five detents at 0.2
  steps: 0, 0.2, 0.4, 0.6, 0.8). fpctl writes `0.2 * leverPos` (fpctl.ino);
  `set_flaps` writes the same values, so all three control paths (3D cockpit,
  hardware, MCP) agree.
- `/controls/flight/flaps-fixed` — the lever rounded to 4 decimals (a
  float-noise guard, not a quantizer).
- `/controls/flight/flaps-input` — quantized lever, 0..4: 0 = 0, 1 = 1/1+F,
  2 = 2, 3 = 3, 4 = FULL. Thresholds [0.2,0.4), [0.4,0.6), [0.6,0.8), >=0.8.
- `/controls/flight/flaps-1f-enable` — flip-flop selecting 1 vs 1+F. Reset
  when the lever leaves detent 1 or IAS >= 210 kt (flaps auto-retract, per
  FCOM). Armed on the 0->1 edge at IAS <= 100 kt, or on the 2/3/FULL->1 edge
  below 210 kt. Arming is transition-conditional: decelerating through
  100 kt while already in config 1 does NOT re-arm 1+F.
- `/controls/flight/flaps-pos` — resolved configuration, 0..5: 0 up,
  1 conf 1, 2 conf 1+F, 3 conf 2, 4 conf 3, 5 FULL. Drives the FMGC
  (VFE/approach phase) and the ECAM text.
- `/controls/flight/flaps-cmd`, `slats-cmd` — commanded surface degrees:
  flaps 0/10/15/20/40 (FULL clipped by `/options/maxflap` — observed 35 in
  Bob's install), slats 0/18/22/27. Since `fcs/flap-pos-norm` normalizes by
  40, the norm tops out at 0.875 at FULL; read the degree properties.
- Actual surface positions are in degrees: `/fdm/jsbsim/fcs/flap-pos-deg`
  (0–40) and `/fdm/jsbsim/fcs/slat-pos-deg` (0–27), with normalized twins at
  `fcs/flap-pos-norm` / `fcs/slat-pos-norm`. Note:
  `/surface-positions/flap-pos-norm` is read by FMGC-b but never written by
  this aircraft — do not use it for state.
- Travel is hydraulic-rate-limited (`fcs/flap-pos-rate`, `fcs/slat-pos-rate`,
  default 0.0 deg/s). Flaps move with green and/or yellow >= 1500 psi
  (1.17 deg/s with both systems and both SFCC units; 0.583 with one system);
  slats need blue and/or green >= 1500 psi plus SFCC availability. With
  engines off and electric pumps off, a flap selection is stored (config and
  commands) but the surfaces do not move until pressure is available.
- The upper ECAM displays `flaps-pos` directly: blank, `1`, `1+F`, `2`, `3`,
  `FULL`.

### 6.10 Approach-panel systems

Verified 2026-12-11 for the approach package (from `Nasal/FMGC/FCU.nas`,
`Nasal/buttons.nas`, `Nasal/property-tree-setup.nas`,
`Nasal/Systems/brakesystem.nas`, `Nasal/Systems/fuel.nas`):

**FCU buttons** (`FCUController`): LOC/APPR are conditioned toggles. The
arm branch requires gear AGL >= 400 ft (airborne, per the source) and
vertical mode != 7; a press with both LOC and G/S armed/engaged disarms
the approach. `IASMach()`/`TRKFPA()` flip display units, verifiable via
`input/kts-mach` / `custom/trk-fpa`. **EXPED does not exist** in this
aircraft (annunciator-only, `TODO` in a320-indicators.xml); **METRIC ALT**
toggles canvas internals (`canvas_pfd.A320PFD*.MainScreen.showMetricAlt`,
no property to verify). Neither is offered; fpctl's `js0.xml` binds its
LOC/APPR buttons to the same `FCUController` calls as the MCP tool.

**Autopilot** (`AP1`/`AP2`/`ATHR`/`FD1`/`FD2`): engagement requires
`fbw.FBW.apOff == 0` (FBW sanity) and for A/THR no air-data reject
(`casRejectAll`); pressing while engaged is an active disconnect. Engaged
truth is `/it-autoflight/output/{ap1,ap2,athr,fd1,fd2}` — not the inputs.

**Baro**: main `/instrumentation/altimeter[0]/{setting-inhg,std,oldqnh}`,
standby (IESI) `/instrumentation/altimeter[6]/...`. **FlightGear core ties
`setting-inhg` and `setting-hpa` to one backing value** (`src/
Instrumentation/altimeter.cxx`: both properties bind to `_settingInHg`,
converted on read) — writing either updates both, so the MCP writes
`setting-inhg` and reads `setting-hpa` for a panel-exact hPa. STD
toggling lives in `core.toggleSTD()`/`core.toggleSTDIESI()` (buttons.nas
loads into the `<core>` Nasal module — the `core.` prefix is required
from `/run.cgi`; found live by the flash test PM, 2026-12-14) with
oldqnh save/restore; direct QNH writes should clear both `std` flags
and keep the references in agreement (oldqnh self-heals on the next
toggle). Per-side EFIS display units:
`/instrumentation/altimeter/inhg-left` and `inhg-right` — 0 shows hPa,
otherwise inHg (per PFD.nas); `get_state` reports both as
`unit_left`/`unit_right`.

**Courses**: LS1 = `/instrumentation/nav[0]/radials/selected-deg`, VOR1 =
nav[2], VOR2 = nav[3] — the same nodes rmp.nas and the MCDU RAD NAV page
use.

**Autobrake** (`systems.Autobrake.arm_autobrake(mode)`, brakesystem.nas):
0=OFF (always), 1=LO and 2=MED arm **only while airborne**, 3=MAX is the
ground RTO mode (arms only below 40 kt groundspeed; disarms if the gear
lever is selected up). Landing activation needs WOW + groundspeed > 72 +
thrust levers idle + green psi >= 2500. State nodes:
`/controls/autobrake/{mode,active,decel-rate}`.

**Fuel** (the ECAM's own source, fuel.nas): `/consumables/fuel/tank[0..4]/
level-lbs` = left outer, left inner, center, right inner, right outer;
total is the sum. JSBSim tank contents live separately under
`/fdm/jsbsim/propulsion/tank[N]/contents-lbs` (the JSBSim-name probes
return nothing — use the consumables paths).

**Parking brake**: `/controls/gear/brake-parking`.

### 6.12 V/S and FPA

Verified against `Nasal/FMGC/FCU.nas` (VSPush/VSPull/VSAdjust/TRKFPA,
2026-12-14):

- `VSPull()` engages the selected vertical mode — `input/vert = 5` (FPA)
  when `custom/trk-fpa` is set, `1` (V/S) otherwise — and preserves the
  existing target. `VSPush()` additionally zeroes the target (`vs=0` /
  `fpa=0`) and writes the window display.
- `VSAdjust(d)` steps ±100/±1000 fpm in V/S (clamped −6000..+6000) and
  ±0.1/±1.0° in FPA (clamped ±9.9), and calls `VSPull()` when the
  engaged mode mismatches `trk-fpa`.
- The FCU V/S window string lives at `/it-autoflight/output/
  vs-fcu-display` as `left(sprintf("%+05.0f", vs), 3)` — three
  characters in hundreds of fpm: "+00" for 0, "-07" for −700, "+60" for
  6000. Direct writes to `input/vs` do NOT update it; the MCP's
  `set_vertical_speed` replicates the format after writing the target.
- `TRKFPA()` toggles the display mode via `ITAF.toggleTrkFpa()`.
- The `input/vert` listener forces the mode to 9 (none) while
  weight-on-wheels: **V/S and FPA engage only airborne**, like LOC and
  APPR arming. The MCP tools refuse up front with that explanation.
- `ALTPush` sets `input/vert = 8` (CLB/DES — marked "He don't work yet
  m8" in the source; unfinished upstream) and `ALTPull` sets 4 (FLCH).
  Neither is exposed yet; a future "open descent" tool would use
  `ALTPull`.
- **Approaching the FCU altitude in V/S, the aircraft captures
  automatically (ALT CAP) per the FMGC-b altitude-capture logic.
- **ALT knob push/pull (the vertical guidance modes)**: `ALTPull` sets
  `input/vert = 4` (FLCH — the open climb/descent, FMA "SPD CLB" or
  "SPD DES" via `updateThrustMode`); `ALTPush` sets `input/vert = 8`
  (CLB/DES — the managed mode, which routes through the same FLCH
  machinery with `managedModeOn = 1`, FMA "CLB" or "DES"). Both compute
  `altDiff` from the FCU window vs current altitude: ≥250 ft engages
  FLCH, <250 ft captures directly (ALT CAP). The "He don't work yet m8"
  source comment on vert 8 is stale — `managedClb`/`managedDes`/
  `armClb`/`armDes` all exist and are wired up. The MCP's
  `set_vertical_mode(mode="open"/"managed")` wraps both entry points.

### 6.13 Speedbrake / spoilers

Verified against `Systems/a320-spoilers.xml` and
`Systems/a320-cockpit.xml` (2026-12-14):

- The lever is two properties: `/controls/flight/speedbrake` (the axis,
  0..1) and `/controls/flight/speedbrake-arm` (the ARM latch). The 3D
  lever animation *reads* both, so MCP writes drive the visible lever.
  **fpctl has no speedbrake control — the MCP tool is the only
  hands-free way to work the lever.**
- The ARM latch self-cancels once the lever passes 0.1
  (`auto-speedbrake-arm` switch): extending past the detent disarms,
  exactly like the real spring-loaded lever. `set_speedbrake` writes
  the lever before the latch for this reason.
- Lever geometry (`spoilers/lever-input` table): below 0.10 stowed,
  0.45–0.55 the half plateau, 0.90+ full. The tool's detents: down 0.0,
  arm 0.0 + latch, half 0.5, full 1.0.
- Auto ground-spoiler deployment (`spoilers/auto-speedbrake`): with ARM
  set, deploys fully when both thrust levers are idle AND both main gear
  are compressed AND groundspeed ≥ 72 kt; partial lift-dump (0.2 ≈ 10°)
  on one main gear; **resets to zero when either thrust lever leaves
  idle or ARM drops**. When ARM is set, `lever-cmd` follows the
  auto-deploy logic instead of the lever position.
- Flight deflection is clipped by `spoilers/max-spoiler` to 0.4 while
  airborne with FBW enabled (1.0 on the ground); main command surfaces
  at `/systems/fbw/spoiler-output`.
- `/systems/fadec/control-{1,2}/detent` is 0 at thrust idle.

### 6.11 Gear

Verified against `Nasal/controls-override.nas`, `Systems/a320-fcs.xml`
(gear channels, ~lines 973-1100), and live reads on 2026-12-09:

- `/controls/gear/lever-cockpit` — the lever, four positions: `0` UP
  latched, `1` up-side gate, `2` down-side gate, `3` DOWN latched. Driven
  by the 3D lever axis (`Systems/a320-cockpit.xml`) and by the aircraft's
  override of `controls.gearDown()`.
- The aircraft overrides `controls.gearDown(d)`: `d<0` selects UP, `d>0`
  DOWN, `d==0` (mod-up) re-latches (2 -> 3, 1 -> 0). **While
  weight-on-wheels an UP selection is absorbed**: from DOWN the lever steps
  to the down-side gate (2, still commanding DOWN) and springs back on
  mod-up. This models the real lever's ground latch. fpctl sends
  `controls.gearDown(±1)` without a mod-up, so its UP requests are also
  absorbed on the ground.
- `/controls/gear/lever` — derived operational command: `0` up (cockpit
  <= 1), `1` down (cockpit >= 2); also mirrored to
  `/controls/gear/gear-down` for the TOO LOW GEAR callout logic.
- Air/ground logic: `/fdm/jsbsim/position/wow` (the
  `pts.Fdm.JSBSim.Position.wow` alias the latch reads). Per-gear
  `/gear/gear[N]/wow` exists too; the nose leg lifts first at rotation.
- Travel: per-leg actuators with rate switches gated on green >= 1500 psi.
  Extension: nose 0.0833/s (~12 s), mains 0.0625/s (~16 s — the long pole
  for "three green"). Retraction: nose 0.0952/s (~10.5 s — the long pole
  for up-and-locked), mains 0.1111/s (~9 s). Gravity extension: nose
  ~60 s, mains ~45 s (lever + pilot axis g switch). Actuator outputs:
  `/fdm/jsbsim/gear/unit[0..2]/pos-norm`.
- The MCP's `set_gear` refuses UP while weight-on-wheels (challenge-grade
  error, no override offered) and otherwise calls `controls.gearDown(±1)` —
  the latch-aware path, same as fpctl. Never write `lever-cockpit`
  directly: a raw write bypasses the ground latch (parking-lot crunch).

### 6.14 EFIS / ND control panel and screen capture

Verified live 2026-12-15 (sim paused, in flight to KRDU) plus
`Nasal/property-tree-setup.nas`, `Nasal/Panels/efis.nas`, and
`Models/Instruments/ND/canvas/ND.nas` of the A320-family repo:

**Display canvas index map (verified live 2026-12-17 by enumerating
`/canvas/by-index/texture[N]/name`):** 9 = ND1 (Captain), 10 = ND2
(FO), 11 = PFD0 (Captain), 12 = PFD1 (FO), 13 = upperECAM (E/WD),
5 = lowerECAM (SD), 18 = MCDU1, 19 = MCDU2. Others: 6-8 = RMP1-3,
14-15 = Battery, 16 = IESI, 17 = DCDU. All capture via
`/screenshot?canvasindex=N&type=png` on the dedicated one-shot client
(the Mongoose keep-alive poisoning pitfall, §10). Both PFDs share one
baro reference (PFD.nas reads the unindexed
`/instrumentation/altimeter`, which FG resolves to `[0]`). The lower
SD's selected system page has no readable property (Emesary-driven,
Nasal memory, default page `door`) — the screenshot shows it.

- Two independent panels: `/instrumentation/efis[0]` = Captain (left),
  `/instrumentation/efis[1]` = FO (right). No Nasal entry points — the 3D
  panel knobs write these properties directly, so the MCP writes them
  directly too (same doctrine as baro QNH settings).
- ND mode: `/instrumentation/efis[N]/nd/display-mode` (STRING) —
  `"ILS"`, `"VOR"`, `"NAV"`, `"ARC"`, `"PLAN"`; Airbus names ROSE LS,
  ROSE VOR, ROSE NAV, ARC, PLAN. Default `"NAV"`.
- Range ring: `/instrumentation/efis[N]/inputs/range-nm` (INT) — 10, 20,
  40, 80, 160, 320. Default 20.
- Overlay switches under `inputs/` (BOOL, default 0): `CSTR`, `wpt`,
  `VORD`, `NDB`, `arpt`, `tfc`, `DME` — note the aircraft's mixed case
  (uppercase CSTR/VORD/NDB/DME, lowercase wpt/arpt/tfc). The tool keys are
  the Airbus panel labels (CSTR, WPT, VOR.D, NDB, ARPT, TFC, DME).
- VOR/ADF selector switches under `input/` (singular!): `lh-vor-adf`
  (left pointer, VOR1/ADF1) and `rh-vor-adf` (right pointer, VOR2/ADF2).
  Three-position encoding: `-1` = ADF, `0` = OFF, `1` = VOR.
- BOOL nodes read back through `/json` as JSON `true`/`false`; writes of
  JSON `true`/`false` round-trip cleanly (verified live).
- **The ND canvas re-renders while the sim is paused.** Flipping the FO
  range ring while frozen changed the screenshot bytes within a second
  (verified live 2026-12-15) — EFIS setup works fully while paused, and
  `get_nd_image` captures live content either way.
- Screenshot endpoint: `GET /screenshot?canvasindex=N&type=png`.
  **Captain ND = canvasindex 9, FO ND = canvasindex 10** — proven live by
  flipping the FO range ring: canvas 10's PNG changed (53555 -> 57449
  bytes), canvas 9 stayed byte-identical. The canvases are created in
  `ND.nas` (`nd_display.main` before `nd_display.right`); MCDU is 18.
  A live ND PNG is ~53-57 KB.
- Route-manager waypoint telemetry (also verified live):
  `/autopilot/route-manager/wp[0]/` is the active TO waypoint, `wp[1]/`
  the next. Children: `id` (**the ident property is named `id`, not
  `ident`**), `dist`, `eta`, `bearing-deg` (magnetic), `true-bearing-deg`,
  `distance-along-route-nm`, `remaining-distance-nm`. `current-wp` is the
  index into the full route. Live check matched Bob's ND readout exactly
  (ESELL 2.3 NM 267°, next KRDU-23L).

---

## 7. The MCP server: `fg_pm.py`

### 7.1 Current tools

Signatures show each tool's Python parameters exactly as declared:
`name=default` is optional (the default applies when omitted), a bare
`name` is required. Allowed values for string parameters are in the
Behavior column. Defaults match the MCP schema clients see.

| Tool | Signature | Behavior |
| --- | --- | --- |
| `get_state` | `()` | Snapshot of sim (aircraft, paused flag, **sim clock**: `time.gmt` date-time, `time.gmt_string` HH:MM:SS Zulu, `time.speed_up` rate — flight time, not wall time; route-manager ETAs use it), flight, situation (fuel, baro, QNH, wind, parking brake, autobrake, speedbrake, route telemetry: TO/next waypoint, distance remaining), **efis (both panels: mode, range, overlays, navaid selectors)**, FCU, AP/FMA, radios (frequencies, courses, transponder), warnings. Every setting tool's state is visible here. |
| `set_speed` | `(knots=None, mach=None, mode="selected")` | Selected speed (exactly one of knots/mach) or managed speed (omit both). Switches knots/Mach via `IASMach`; pulls if managed; writes the target; ensures `show-spd=1`; verifies readback. |
| `set_heading` | `(degrees, mode="selected")` | Selected heading (pulls; accepts HDG 0 or HDG_HLD 3 — both engage as HDG, per FCU.nas; writes 0–359) or managed/NAV (`HDGPush`, verifies `input/lat == 1`). |
| `set_altitude` | `(feet)` | Rounds to 100 ft, clamps 100–49,000, writes `input/alt`, verifies. |
| `tune_radio` | `(kind, radio, mhz)` | COM1–3 or NAV1–2 active frequency; `kind` is "com" or "nav"; validates ranges; verifies. |
| `set_transponder` | `(code=None, mode=None)` | Four octal digits and/or mode; calls `fastSetCode`/`modeSwitch`; syncs id-code; accepts GROUND auto-mode; verifies. |
| `set_flaps` | `(position)` | FLAPS lever detent 0/1/2/3/"FULL"; writes the same value fpctl sends; waits for the derived chain (`flaps-input` -> flip-flop -> `flaps-pos` -> cmds) to settle; reports the resolved config and surface positions; surface travel is async, confirm via `get_state`. |
| `set_gear` | `(command)` | "up"/"down"; refuses UP while weight-on-wheels (the lever latch, as a PM challenge); calls the aircraft's latched `controls.gearDown`; verifies lever and command; reports legs and transit state; travel is async (~11 s to lock up, ~16 s to lock down, per-leg rates in §6.11). |
| `press_fcu_button` | `(button)` | LOC/APPR/SPD-MACH/HDG-TRK via `FCUController`; before/after state comparison; airborne-required and paused cases raise with the source-verified reasons; unit toggles verify the flip. EXPED/METRIC excluded (§6.10). |
| `set_autopilot` | `(ap1=None, ap2=None, athr=None, fd1=None, fd2=None)` | Engage/disengage via `FCUController` toggles, skipped when already matching, verified on the engaged `output/*` nodes; pause-aware. |
| `set_vertical_speed` | `(fpm)` | Switches the display out of TRK/FPA if needed (TRKFPA), engages via `VSPull`, writes the knob-rounded target, replicates the `vs-fcu-display` window format; verified on input and engaged output; airborne-only; pause-aware. |
| `set_fpa` | `(degrees)` | Switches the display to TRK/FPA if needed, engages via `VSPull`, writes the 0.1°-rounded target clamped ±9.9; verified; airborne-only; pause-aware. |
| `set_vertical_mode` | `(mode)` | "open" = ALT knob pull → FLCH (SPD CLB/SPD DES), "managed" = ALT knob push → CLB/DES (both engage through output vert 4 per the FMGC source); direction automatic from altDiff; ALT CAP within 250 ft; airborne-only; pause-aware. |
| `set_speedbrake` | `(position)` | down/arm/half/full: writes the lever axis and ARM latch in the aircraft's required order (latch cancels past 0.1); settle-verifies the derived lever mapping; pause-aware; reports deployment. fpctl has no speedbrake control. |
| `set_baro` | `(std=False, inhg=None, hpa=None)` | QNH to main + IESI in agreement, or STD via the aircraft's own `toggleSTD`/`toggleSTDIESI`; std flags cleared for QNH; readback verified. Provide either std=True or exactly one of inhg=/hpa= — never both (the tool raises). |
| `set_course` | `(unit, degrees)` | LS1/VOR1/VOR2 course write + readback (the RAD NAV values). |
| `set_autobrake` | `(mode)` | `systems.Autobrake.arm_autobrake` + mode verification; LO/MED airborne-only, MAX = ground RTO (below 40 kt) — preconditions in the error. |
| `set_parking_brake` | `(on)` | Write + verify; ON refused while airborne (PM challenge). |
| `set_efis_nd` | `(side="right", mode=None, range_nm=None, overlays=None, navaid1=None, navaid2=None)` | One side's EFIS panel at a time (efis[0]/[1]). The FO side is the PM's **own display, at PM discretion**; the Captain's side is the PF's display, request-only (§7.2 rule 7). Native mode strings with Airbus names in the docstring; range 10-320; overlays keyed by panel label (case/dot-tolerant), omitted keys untouched; navaid selectors OFF/VOR/ADF (-1/0/1). Whole request validated before any write; every value readback-verified. Direct property writes — take effect immediately even paused (§6.14). |
| `get_nd_image` | `(side="right")` | Captures the ND (canvasindex 9/10) as a PNG and returns two MCP blocks: ImageContent for vision-capable clients, TextContent with the panel settings and route telemetry for everyone. Works while paused. |
| `get_mcdu_text` | `(side="right")` | Walks the MCDU canvas (pure property reads, no Nasal object access) and returns the screen in the agreed dual JSON: LSK-mapped rows with colors (mapped via the live `/MCDUC/colors` palette), FCOM glyph semantics, `@`→Δ overfly, TMPY state, and the 14×24 text block. Generic entry-box synthesis (any group with rect* children); honest nulls (`flight_number`/`page`). Works while paused. |
| `press_mcdu_keys` | `(keys, side="right", inter_key_ms=100, settle_ms=500)` | Presses keys via the aircraft's four Nasal handlers (routing per key class, §6.8), expanding non-canonical strings character-by-character. Strict validation before any press: near-miss key-name guard, unsupported-character errors, 22-char scratchpad cap, MENU-page guard (LSK1L first), sequence caps. Delays Python-side. Returns the settled screen plus a `pressed` echo. The FO's MCDU is the PM's unit; navigation is PM responsibility, content stays PF-commanded. |
| `get_pfd_image` | `(side="right")` | Captures the PFD (canvasindex 11/12) as an image plus text anchors: the six-pack (IAS, Mach, ALT, V/S, magnetic heading), the FMA modes, engaged APs, and the baro reference with its display unit. |
| `get_ecam_image` | `(display="upper")` | Captures the ECAM (canvasindex 13 upper E/WD, 5 lower SD) as an image plus text anchors: master warning/caution states and the fuel total. The SD's selected page has no property — the image shows it. |
| `wait_for_state` | `(conditions, match="all", timeout_s=60)` | **Blocks server-side** until property conditions (`<path> <op> <value>`, numeric/bool, up to 8) are met or the wall-clock timeout (0-300 s) expires; polls every 250 ms; returns `{met, elapsed_s, paused, conditions}` with actuals. Validated before waiting (parse errors, missing/non-numeric properties fail fast). The monitoring answer for turn-based agents: one model call before, one after — the PM announces async milestones (engine spool, gear transit, level-off) without a new prompt, **one command, one turn** (§10: no chaining, no uncommanded inputs). Property catalog in the docstring (engines `/engines/engine[N]/`, gear, warnings, flight, AP). |
| `get_airport_info` | `(airport_id, include_ils=True, range_nm=30)` | Wraps FlightGear's `/navdb` GeoJSON endpoint. Returns the airport record (name, elevation ft, runways with lengths/headings, comm frequencies organized by role) plus ILS approaches in range with frequency MHz and localizer course, matched to runways by name or course. The approach-briefing data source: tower frequency for the radio, ILS frequency and course for the RAD NAV page. |
| `set_clock` | `(chrono=None, elapsed_time=None)` | Controls the FO's ND chronometer (glare-shield CHRONO) and the clock's ET counter via their state-selector properties. `"start"/"stop"/"reset"` for the chrono, `"run"/"stop"/"reset"` for the ET. Returns both timers' elapsed seconds and display strings plus the UTC clock. get_state includes `nd_chrono_sec` in the sim block. |

Tool docstrings are the LLM's user interface. Keep them explicit about units,
preconditions, side effects, and failure modes.

### 7.2 Design rules

1. **No primary flight controls or thrust.** No tools for ailerons, elevator,
   rudder, thrust levers, or brakes — the PF owns them permanently.
   Configuration actions the real PM executes on the PF's call are in scope
   (flaps and gear); the PM sets them only when commanded, and refuses
   unsafe ones (gear UP on the ground).
2. **Use the aircraft's entry points.** Prefer `fcu.FCUController.*`, `rmp.*`,
   `atc.*` over raw property writes. Raw writes bypass mode bookkeeping.
3. **Verify every write.** `/run.cgi` returning `ok.` does not mean the Nasal
   succeeded. Read back the property and raise `ToolError` on mismatch. When
   the sim is paused, say so explicitly: writes latch and the FCS settles on
   unpause (the pause trap, verified 2026-12-10 — `_sim_paused()` guards the
   settle loops).
4. **Clamp and validate.** Speeds 100–399 kt, Mach 0.10–0.99, altitude
   100–49,000 ft, heading 0–359, COM 118.000–136.975, NAV 108.00–117.95,
   transponder `[0-7]{4}`.
5. **Fail with actionable messages.** Mention power, AP/FD, flight plan, or the
   missing FMGC setup rather than returning a generic error.
6. **Stay local.** Bind `--httpd` and the MCP server to localhost. Treat Nasal
   execution as remote code execution.
7. **Request-driven.** Do not add autonomous polling/action loops inside the MCP
   server unless Bob asks. Event subscriptions are a future extension.
   The FO's ND (the PM's own display) is the one discretionary surface:
   the PM may adjust its mode, range, overlays, and navaid selectors at
   discretion to support commanded maneuvers, announcing significant
   changes in callouts (Bob's CRM call, 2026-12-15). The Captain's panel
   and everything else stay request-only.

### 7.3 Code map

- `FgLink`: HTTP transport, lock, JSON reads/writes, Nasal execution, error
  translation. Its per-request timeout defaults to 10 s and is configurable
  via `FG_TIMEOUT` / `--timeout`; FlightGear only services HTTP in its main
  loop, so a CPU-starved sim answers slowly and the client must be patient.
  `screenshot()` fetches canvas PNGs on a dedicated short-lived client
  (Mongoose leaves the shared pool poisoned — §10).
- Property maps: `SIM_PATHS`, `FLIGHT_PATHS`, `RADIO_PATHS`, `FLAP_PATHS`,
  `GEAR_PATHS`, `SITUATION_PATHS`, `ROUTE_PATHS` (plus the flap/gear lever,
  button-call, and EFIS maps in their sections).
- Adapter helpers: `_require_fcu`, `_fcu_snapshot`, `_radio_snapshot`,
  `_flap_snapshot`, `_flap_selection_matches`, `_gear_snapshot`,
  `_situation_snapshot`, `_route_snapshot`, `_efis_paths`,
  `_efis_side_snapshot`, `_efis_snapshot`, `_efis_overlay_label`,
  `_mcdu_palette`, `_mcdu_parse_color`, `_mcdu_name_color`,
  `_mcdu_slot`, `_mcdu_glyph_semantics`, `_mcdu_children_color`,
  `_mcdu_box_pieces`, `_mcdu_assemble`, `_mcdu_read`,
  `_mcdu_expand_keys`, `_mcdu_key_call`, `_baro_readback`,
  `_sim_paused`, `_ap_state_tuple`, `_check_range`, `_as_float`.
- Tools: `get_state`, `set_speed`, `set_heading`, `set_altitude`, `tune_radio`,
  `set_transponder`, `set_flaps`, `set_gear`, `press_fcu_button`,
  `set_autopilot`, `set_vertical_speed`, `set_fpa`, `set_vertical_mode`,
  `set_baro`, `set_course`, `set_autobrake`, `set_parking_brake`,
  `set_speedbrake`, `set_efis_nd`, `get_nd_image`, `get_mcdu_text`,
  `press_mcdu_keys`, `get_pfd_image`, `get_ecam_image`,
  `wait_for_state`, `get_airport_info`, `set_clock`.
- Tests: `tests/mock_fg.py` (mock FlightGear with FCS derivation, pause
  semantics, a /screenshot endpoint, record-only MCDU key
  handlers, and a /navdb fixture) and `tests/test_fg_pm.py`
  (128 tests, plain asyncio runner — see §9.1 for the policy).
- `main`: CLI flags `--fg-url`, `--http`, `--host`, `--port`; stdio by default.
- Lifespan closes the HTTP client.

FastMCP notes for maintainers:

- FastMCP 4.x uses `await mcp.list_tools()` in tests, not `get_tools()`.
- `mcp.run(transport="streamable-http", ...)` works in 2.x and 4.x.
- `fastmcp.exceptions.ToolError` is the error type.
- `Image` (the tool-result image helper) is imported from
  `fastmcp.utilities.types` in 4.2.7 — it is not re-exported from the
  top-level `fastmcp` package.
- A tool returning a **list** mixes content blocks: `Image` items become
  `ImageContent`, everything else is JSON-serialized into a `TextContent`.
  `[Image(data=png, format="png"), {...telemetry...}]` is exactly two
  blocks — the picture for vision models, the numbers for everyone.
- The in-memory `Client(fg_pm.mcp)` used in tests runs the server
  lifespan; its cleanup closes the module's FG link. Tests using it must
  restore a fresh `FgLink` afterward (see
  `test_get_nd_image_serializes_to_image_and_text_blocks`).
- Through Code Mode (`execute` + `tools[...]`), a tool returning mixed
  `[Image, {...}]` blocks arrives as the telemetry dict directly — the
  image block is routed to the model's vision input (non-vision models
  get an explicit "cannot read image" notice; verified live 2026-12-17
  with get_ecam_image). Index the result as the dict, not the raw list.
- In OpenCode, tool names use the normalized server name (`a320-pm` becomes
  `a320_pm`). In this session's Code Mode catalog the actual path is
  `tools["a320-pm"].get_state()`.

### 7.4 Error semantics

`ToolError` is surfaced to the LLM. Current messages cover:

- FlightGear unreachable, with the `--httpd` hint.
- Property not found (wrong aircraft or not initialized).
- FCU not working (power/avionics).
- Managed speed unavailable (no CRZ/cost index).
- Managed heading unavailable (no waypoint or AP/FD off).
- Could not select HDG (AP/FD off).
- Speed/heading/altitude/radio/mode readback mismatch.
- Invalid range or transponder code.
- Invalid EFIS mode/range/overlay/navaid or a bad `set_efis_nd` request
  (rejected whole, before any write).
- Screenshot failures: bad canvas index, non-PNG response, FG unreachable.

---

## 8. Setup and operation

### 8.1 Install

```sh
cd ~/swapdisk/A320-mcp
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 8.2 Start FlightGear with HTTP and fpctl

The interfaces coexist; they use different ports:

```sh
fgfs \
  --httpd=127.0.0.1:5400 \
  --telnet=5401 \
  --allow-nasal-from-sockets \
  --generic=serial,out,3,/dev/ttyUSB0,115200,fpctl \
  --aircraft=A320neo-PW \
  ...usual options...
```

Then run `bin/nasalx.sh` from the fpctl repo in the background as usual.

- `5400` — HTTP for MCP.
- `5401` — telnet for `nasalx.sh` / fpctl.
- `/dev/ttyUSB0` — fpctl serial protocol; adjust if needed.
- `--allow-nasal-from-sockets` is for fpctl's telnet Nasal; the MCP server uses
  HTTP `/run.cgi` and does not require it.

For a pure MCP test, only `--httpd=127.0.0.1:5400` is needed.

### 8.3 Run the MCP server

```sh
.venv/bin/python fg_pm.py                 # stdio
.venv/bin/python fg_pm.py --http --port 8765
```

Environment variables:

| Variable | Default |
| --- | --- |
| `FG_HTTP` | `http://127.0.0.1:8080` |
| `FG_TIMEOUT` | `10` (seconds per HTTP request) |
| `MCP_HOST` | `127.0.0.1` |
| `MCP_PORT` | `8765` |

### 8.4 OpenCode configuration

Global config lives at `~/.config/opencode/opencode.json`. The `a320-pm` entry:

```jsonc
{
  "mcp": {
    "servers": {
      "a320-pm": {
        "type": "local",
        "command": [
          "/home/bmader/swapdisk/A320-mcp/.venv/bin/python",
          "/home/bmader/swapdisk/A320-mcp/fg_pm.py"
        ],
        "environment": {
          "FG_HTTP": "http://127.0.0.1:5400"
        }
      }
    }
  }
}
```

Verify with `opencode mcp list` (expect `✓ a320-pm connected`) or `/mcps`.

Code changes are **not** picked up by a running MCP process. Reconnect/reload
the server after editing `fg_pm.py`. Re-writing identical config (e.g. re-running
`opencode mcp add`) may **not** restart the process.

**The bounce procedure** (verified 2026-12-09): add `"disabled": true,` to the
`a320-pm` entry, save, wait a moment, remove the same line, save. A fresh
process spawns with the new code. Do it exactly this way:

```jsonc
"a320-pm": {
  "type": "local",
  "disabled": true,   // ADD to tear down; REMOVE to reload. That's the bounce.
  "command": [ ... ],
  ...
}
```

Never delete the whole server block to force a restart — the round-trip
destroys the entry content, and a failed edit mid-way leaves the server
missing (a post-purge session did this on 2026-12-15; it happened to work,
but the `disabled` toggle is the safe, documented path).

### 8.5 Ground test

Preconditions:

- A320-family aircraft loaded.
- Aircraft on the ground.
- Electrical power on (EXT PWR or APU) and avionics on; otherwise
  `/FMGC/FCU-working` is false.
- For `set_heading` selected, the AP or FD must be engaged.
- For managed speed, the FMGC needs a cruise speed and cost index.
- For managed heading, an active flight plan with a valid TO waypoint and AP/FD.

Sequence:

```text
get_state()
set_altitude(feet=24000)
set_speed(knots=250, mode="selected")
set_heading(degrees=280, mode="selected")
set_flaps(position=1)
set_gear(command="up")
set_gear(command="down")
set_baro(std=True)
set_course(unit="ls1", degrees=225)
set_parking_brake(on=True)
tune_radio(kind="com", radio=1, mhz=121.8)
set_transponder(code="4271", mode="ALTITUDE")
get_state()
```

Expected notes:

- `set_altitude` rounds to 100 ft.
- Transponder mode may read back `GROUND` on the ground.
- `set_speed`/`set_heading` return the full FCU snapshot after the change.
- While parked, `set_flaps(1)` resolves to 1+F (IAS <= 100 kt); expect config
  `1+F` in the readback and on the ECAM. The tool reports surface positions
  but does not wait for surface travel.
- While parked, `set_gear("up")` raises the WOW-guard refusal — verify the
  gear state is unchanged — and `set_gear("down")` is a benign verify. The
  gear transit itself is tested after liftoff (legs lock down in ~16 s,
  mains being the long pole; lock up in ~10.5 s, nose being the long pole).
- `set_baro`, `set_course`, and `set_parking_brake` all work parked;
  `press_fcu_button("APPR"/"LOC")` and `set_autobrake("lo"/"med")` raise
  with the airborne requirement — their acceptance tests happen in flight
  (the flash test session per §8.6).
- `get_state` now reports the situation block (fuel total, baro references,
  wind, route distance); use it to verify the fuel reading and
  `distance_remaining_nm` against the sim.
- A failure should explain which precondition is missing.

### 8.6 Two-session development workflow

Adopted 2026-12-11: development and flight-testing use different models in
different sessions.

- **Dev session (GLM-5.3, self-hosted).** Heavyweight, slow reasoning
  turns, **no image input**. Writes the code, docs, settle logic, and mock
  regression; owns the SKILL.md/README sync and the bench-side smoke
  checks.
- **Test session (`google/gemini-3.8-flash`).** A separate *interactive*
  OpenCode session in `~/swapdisk/A320-mcp`: fast (measured ~2 s from PF
  command to flap actuation, 2026-12-11) and multimodal. Acts as the
  flight-test PM while Bob is PF.
- The `a320-pm` MCP server is configured globally: every session —
  including the flash test session — connects automatically and receives
  the same tools and INSTRUCTIONS. Use the model *picker* in a new
  interactive session, not the `flash` subagent: background subagents are
  fire-and-forget shaped and wrong for PF <-> PM dialogue.
- The test model arrives with **zero project history**. The server's
  INSTRUCTIONS and the tool docstrings are its entire user interface —
  deliberately: a different brain consuming the docstrings is the real
  test of tool UX. If flash misuses a tool, harden the docstring; every
  future client benefits.
- Findings flow back to the dev session by paste or file; the dev session
  triages and fixes.
- The multimodal test PM can also be shown canvas screenshots (MCDU is
  `canvasindex=18`; PFD/ND are candidates), which offsets the GLM vision
  blocker for testing. Property/text-based tools remain the universal
  baseline.

---

## 9. Testing

### 9.1 Mock test suite (permanent, `tests/`)

The offline suite is the primary regression harness — run it before and
after every change:

```sh
.venv/bin/python tests/test_fg_pm.py
```

- `tests/mock_fg.py` — a mock FlightGear: a raw property store,
  FCS-derived chains that freeze under pause (the pause-trap semantics),
  and a Nasal interpreter for every command `fg_pm.py` emits: the gear
  lever latch (`controls.gearDown`), the flap 1+F flip-flop edges, the
  APPR/LOC arm/disarm branches, the autopilot FBW gate, the autobrake
  preconditions, `toggleSTD`/`toggleSTDIESI`, and the transponder panel.
  It also seeds the EFIS panels and route-manager waypoints, and serves
  `/screenshot` (a 1x1 PNG for canvas indices 9/10, 404 otherwise,
  recording the last index requested). Mock precondition knobs
  (`/mock/wp-valid`, `/mock/crz-set`, `/mock/cost-index-set`,
  `/mock/fbw-ok`) let tests exercise failure paths.
- `tests/test_fg_pm.py` — 128 tests over all 27 tools: happy paths, every
  guard and precondition error, the pause-aware queued-action behaviors,
  the situation block (fuel total, baro in both units, EFIS unit labels),
  the EFIS panel round-trips (including the not-half-applied guarantee
  and paused-sim writes), the ND image contract (canvas-index side
  mapping, ImageContent + TextContent blocks through the real FastMCP
  client), and the unreachable-FlightGear error. Plain asyncio runner;
  stdlib mock; no new dependencies; exits non-zero on failure.

**POLICY: the suite is part of every change.** New tools, improvements,
and especially bug fixes — including bugs found live in the simulator —
get their mock tests in the same change. A tool change that lands without
its mock test is incomplete. (The dev-era script at
`/tmp/opencode/test_fg_pm_mock.py` is superseded by this suite; the
ephemeral prototype it tested is history.)

### 9.2 Live test

1. Start FG with `--httpd=127.0.0.1:5400`.
2. Confirm `curl -s http://127.0.0.1:5400/json/sim/aircraft?d=1`.
3. Confirm `opencode mcp list` shows the server connected.
4. Run the ground sequence above.
5. Check that the 3D FCU and fpctl displays agree with the readback.

Do not launch FlightGear or touch the hardware without Bob's go-ahead.

---

## 10. Known pitfalls

- **FCU unpowered.** `FMGC/FCU-working` is false on battery-only; power the
  aircraft and avionics.
- **`SPDPush` is a silent no-op** unless the FMGC has a cruise speed and cost
  index. Always verify `spd-managed`.
- **`HDGPush` is a silent no-op** unless AP/FD is engaged and a valid active
  waypoint exists. Verify `input/lat == 1`.
- **`HDGPull` requires AP/FD.** Without it, the mode may not change; the tool
  raises if `input/lat` is not 0 or 3 afterward. **HDGPull's result depends on
  the prior state** (FCU.nas): leaving managed guidance (dashed window) or
  re-pulling while engaged in HDG selects HDG_HLD (`input/lat` 3); pulling
  from another engaged mode with the window showing selects HDG
  (`input/lat` 0). Both engage identically — `output/lat` 0, FMA "HDG" — and
  mode 3 additionally syncs the target to the current heading (which the
  tool then overwrites). Found live by the flash PM on orbit entry from NAV,
  2026-12-15; verified in FCU.nas `HDGPull` and FMGC-b.nas `setLatMode(3)`.
  Never assert a single lat value after HDGPull.
- **Do not write `input/kts`/`input/mach` in managed mode** expecting it to
  stick. `ManagedSPD` rewrites them every 0.25 s. Use previews or pull first.
- **Do not confuse `kts-show`/`mach-show` with `kts-display`/`mach-display`.**
  The former are PFD idle-descent/ECON values; the latter are FCU window values.
- **`show-spd` is inverse-looking:** `1` means show a value, `0` means dashes.
  `fcu-spd-dash` is derived from `show-spd ne 1`.
- **The managed SPD preview is 10 s; HDG/TRK and V/S are 45 s; ALT has no such
  rule.**
- **Altitude** is always selected; `ALTPush`/`ALTPull` in this sim change
  vertical mode, not increment size.
- **Flaps 1 vs 1+F arming is transition-conditional** (0->1 at <=100 kt,
  2/3/FULL->1 below 210 kt); decelerating through 100 kt while already in
  config 1 does not re-arm 1+F. Reset at 210 kt or when leaving detent 1.
- **Flap readback is two-stage:** `flaps-input`/`flaps-pos`/commands are
  per-frame property rules (settle within ~0.2 s); the surfaces themselves
  travel for seconds — confirm via `get_state` or the ECAM.
- **Gear UP is absorbed on the ground** by the aircraft's override of
  `controls.gearDown` (lever 3 -> 2 -> 3, still commanding DOWN);
  `set_gear` refuses up-front with the same reason. Never write
  `/controls/gear/lever-cockpit` directly — a raw write bypasses the latch.
- **Use `/fdm/jsbsim/position/wow` for air/ground logic** (what
  `controls.gearDown` checks); per-gear `/gear/gear[N]/wow` lifts nose-first
  at rotation.
- **FlightGear services HTTP in its main loop.** Under CPU contention
  (Bob's background workloads) the httpd queues requests — the accept
  backlog grows and answers arrive in seconds. "Cannot reach FlightGear"
  during a busy session usually means contention, not a dead sim. The
  client default is a patient 10 s per request (`FG_TIMEOUT` /
  `--timeout`); verified live 2026-12-10 after the 2 s default failed
  repeatedly while a 1.5 s patient curl succeeded.
- **Never write instructions that license open-ended chaining.** During
  flash's live emergency-approach test (2026-12-18), the PM interpreted
  the instruction "chain the next monitoring call" as permission to
  loop indefinitely inside its turn — waiting on milestones, pulling
  screenshots, and making uncommanded inputs, never yielding back to
  the conversation. The PM's own diagnosis: "severe channelized task
  saturation, stopped communicating, and flew the airplane out from
  under the Captain." Turn-extending tools (wait_for_state, image
  captures) are safe only under one-command-one-turn discipline: the
  PM acknowledges the PF's command, executes/watches the single
  immediate outcome, makes the callout, and stops — every next action
  belongs to a new PF command. The doctrine (in the server
  instructions, §7.2-adjacent): monitoring never authorizes inputs;
  no multi-leg maneuvers in one turn; if making many tool calls
  without speaking, stop and speak; the discipline holds especially
  in emergencies. The word "chain" was removed from the instructions,
  the wait_for_state docstring, and the tool's error messages alike —
  trigger language re-seeds the behavior wherever the model reads it.
- **Indexed property conventions: arrays are 0-indexed; engine[2] is
  the APU.** Verified live 2026-12-18 during flash's engine-start
  test: `/engines/engine[0]` = Engine 1, `/engines/engine[1]` =
  Engine 2, and `/engines/engine[2]` is **the APU** (its n1 is APU
  RPM — `a320-apu.xml`, `a320-electrical.xml`, and
  `a320-pneumatic.xml` all read it; pneumatic availability is
  n1 >= 95). Gear is 0-indexed too: unit[0] = nose, unit[1] = left,
  unit[2] = right. The trap: an LLM naturally translates "Engine 1"
  to `engine[1]` (which is Engine 2) or "Engine 2" to `engine[2]`
  (which is the APU) — and because the APU node is LIVE with real
  values, a wrong-index `wait_for_state` condition does not error;
  it silently monitors the wrong machine and can be instantly true
  (the APU at 99.9% N1 while Engine 2 is off). The `wait_for_state`
  docstring catalog now states the mappings explicitly, and the APU
  is documented as a legitimate monitoring target. Airbus-numbered
  names in paths are spelled out (`/systems/fadec/control-1/detent`
  is Engine 1's) — only bracketed arrays carry the 0-index.
- **Never use bare numeric leaf names in property paths.** FG gives
  numeric path segments INDEX semantics: `getNode("/pm/mcdu/readback/1", 1)`
  does not create a node named "1" — it creates/addresses an indexed
  sibling, corrupting the tree. Found live 2026-12-16 when the original
  `get_mcdu_text` mirror used `/pm/mcdu/readback/1`: the walk's writes
  landed in an unexpected node, `/json` reads of the path hung, and
  removing the malformed subtree WEDGED FG's main loop permanently
  (Bob had to restart fgfs; the flight state was lost). Use name leafs
  ("left"/"right") — every earlier probe used names and never hit this.
  Bracketed indices from `addChild` ("e[0]") are fine; only bare
  numeric segments are the hazard. Cleanup follows the probe-proven
  pattern: `removeChildren("e")`, never `node.remove()` on written
  trees.
- **Generic steam-gauge instrument properties are not modeled in the
  A320-family.** `/instrumentation/heading-indicator/indicated-heading-deg`
  froze at its spawn value (the KPHL departure runway heading, 98.7°) for
  an entire flight during which the aircraft flew ~269° — `get_state`
  reported the frozen value all along (found live by Bob and the flash
  PM, 2026-12-15; it also explains the earlier "aircraft turned through
  north to 098" confusion — the aircraft never turned). Read
  `/orientation/heading-magnetic-deg` for the heading the ND shows and
  the FMGC steers — `/it-autoflight/internal/heading` equals it to six
  decimals, and `syncHdg` syncs from `/it-autoflight/internal/
  heading-predicted` (magnetic as well). `/orientation/heading-deg` is
  true heading, ~10° off the display at KPHL/RDU latitudes
  (variation ≈ −9.6°). The other generic instruments in FLIGHT_PATHS
  (airspeed-indicator, altimeter, vertical-speed-indicator) were audited
  live and are driven correctly — the heading indicator is the odd one
  out. When adding a property read, verify it changes during flight.
- **Sim time is not wall time.** The flight clock lives at
  `/sim/time/gmt` (sim UTC date-time, e.g. `2026-12-14T21:10:50`),
  `/sim/time/gmt-string` (`21:10:50`), and `/sim/speed-up` (rate
  multiplier; fractional rates like 1/16 exist). It **freezes while
  paused** and advances faster at high sim rates — verified live
  2026-12-15: with the sim paused, two reads 3 s apart kept
  `gmt` at 21:10:50 while `/sim/time/real/*` (wall clock) advanced.
  Route-manager ETAs are on this clock: the live sim read 21:10:50Z
  with the TO waypoint ETA 21:11Z. `/sim/time/elapsed-sec` is sim
  seconds since start; `/sim/time/warp` is the sim-minus-real offset.
  Any future `get_changes(since)` event sequencing must key on sim
  time, not wall time.
- **`/screenshot` poisons pooled keep-alive connections.** FG 2024.1.6's
  Mongoose 5.5 frames the screenshot response chunked, and the pooled
  connection is left unread: the *next* request on the same socket dies
  with `illegal status line: b'0'` (the chunk terminator). Found live
  2026-12-15 when `get_nd_image` broke every property read after the
  first capture. `FgLink.screenshot()` therefore uses a dedicated
  short-lived client (keep-alive disabled) and never touches the shared
  pool. Never fetch `/screenshot` through the shared client.
- **Nasal namespace prefixes matter for `/run.cgi`.** Aircraft Nasal
  files load into named modules — `<core>`, `<fcu>`, `<fmgc>`, `<atc>`,
  `<systems>` in A320-main.xml — and each module tag becomes a global
  Nasal hash. `var`-declared functions are members of that hash, not
  globals. A call like `toggleSTD()` from `/run.cgi` (which runs in
  global scope) silently fails; it must be `core.toggleSTD()` because
  buttons.nas loads into the `<core>` module. Found live by the flash
  test PM (Gemini-3.8-flash) on 2026-12-14 after `set_baro(std=True)`
  failed. The mock now rejects un-namespaced calls and returns a 500
  with the statement name. When adding a new Nasal call, verify the
  module tag in A320-main.xml and prefix accordingly. Live-verified
  prefixes: `fcu.FCUController.*`, `fmgc.*`, `atc.*`, `controls.*`
  (FG built-in), `systems.*` (live-tested 2026-12-15: the autobrake tool
  armed and verified after the namespace fix),
  `core.*`.
- **Pause freezes the FDM, not the API.** While paused, FlightGear still
  services HTTP/telnet and executes Nasal, but JSBSim FCS property rules
  and actuators are frozen. Property writes and `/run.cgi` commands land
  instantly (levers latch), while derived chains (`flaps-input`/`flaps-pos`,
  the gear operational `lever`, surface commands) wait for frames —
  verified live 2026-12-10: `set_gear("down")` while paused latched the
  lever to DOWN but the operational command stayed "up", the tool's
  settle-verification correctly failed, and on unpause the gear extended
  to three-green with no further command — the queued physical action,
  verified end to end (legs to [1,1,1] about 16 s after time resumed).
  Treat "did not settle" plus `sim/freeze/master` true as this signature:
  half-applied state, deferred execution on unpause. (One sample also
  caught freeze/master still true with the FDM already running — the flag
  can race the actual FDM state around the unpause keystroke.) The write
  tools now detect pauses explicitly via `_sim_paused()` and raise with the
  queued-action explanation instead of retrying against a frozen state
  machine (since 2026-12-11).
- **Use only the canonical fpctl repo, `~/swapdisk/fpctl`.** Analyzing a
  stale local copy of the repo produced a wrong snap-back prediction on
  2026-12-10 (the stale copy mapped the serial protocol to `kts`/`mach`
  instead of the `kts-display`/`mach-display` actually deployed and
  committed). The canonical repo matches the deployed protocol, and the
  hardware preview behavior was verified correct live (full 10 s preview,
  no snap-back).
- **NAV indices are not one-to-one with A320 labels:** `nav[0]` is LS1/ILS,
  `nav[2]` VOR1, `nav[3]` VOR2. The MCP's `nav 1/2` maps to `nav[0]/nav[1]`.
- **Transponder auto-GROUND** while weight-on-wheels for ON/ALTITUDE.
- **HTTP `/run.cgi` Nasal errors are not returned**; read back state. Use telnet
  `nasal` if error text is needed.
- **`/json` returns 404 for missing nodes**, and `d` below 1 is treated as 1.
- **HTTP has no authentication**; never bind to `0.0.0.0`.
- **MCP process caching:** editing `fg_pm.py` does not affect a running server;
  reconnect/reload.
- **FastMCP API drift:** use `list_tools()` for tests in 4.x; transport name
  `streamable-http` is compatible across 2.x/4.x.
- **A320-family merge sensitivity:** later managed-descent work touches the same
  preview nodes. Re-check `ktsPreview`/`machPreview` initialization after
  upstream merges.

---

## 11. Future roadmap

Ordered by value and risk:

1. `get_airport_info` wrapping the `/navdb` handler — frequencies, runways,
   ILS frequency and course (grammar already verified and documented in
   §5.1).
2. `get_changes(since)` via HTTP `/PropertyListener` or telnet `subscribe`, for
   event-driven PM callouts without polling.
3. Checklist tools backed by `A32X-Checklists.xml`.
4. A small MCDU toolset: text/property-based baseline per §6.8; the
   multimodal test PM may additionally use screenshots (§8.6).
5. An "open descent"/FLCH tool built on `ALTPull` (vert 4), if wanted —
   see §6.12; the managed CLB/DES side (vert 8) is unfinished upstream.
6. Human-priority/politeness: detect when the human is turning an FCU knob and
   have the PM back off. Use a `/pm/writing` marker plus a property-change
   listener to distinguish MCP writes from external changes.
7. Optional voice loop (STT/TTS) outside MCP.

---

## 12. Change log

- **2026-12-04** — Initial `fg_pm.py` prototype: HTTP-first, six tools, readback
  and validation; mock end-to-end test passed; `a320-pm` added to OpenCode and
  connected.
- **2026-12-04** — README link to fpctl added.
- **2026-12-08** — This `SKILL.md` created to capture the cross-repo context.
- **2026-12-09** — FG httpd moved to port 5400 in Bob's launch setup. `FG_HTTP`
  in the global `a320-pm` OpenCode entry updated to `http://127.0.0.1:5400`;
  examples in this file and the README now use 5400 (the `fg_pm.py` code
  default remains 8080).
- **2026-12-09** — Full ground test run against the live aircraft: all six tools
  passed with readback verification, managed speed exercised the PR #397 path
  (dashes + dot, `ManagedSPD` live at 145 kt), and the ground-arm behavior of
  the `input/lat` listener explained blank FMA text while parked. Follow-up
  `fg_pm.py` polish: the FCU snapshot now reports engaged lateral/vertical
  modes (`lat_engaged`/`vert_engaged` from `output/*`), the mode-label maps
  were extended and grounded in `ITAF.setLatMode`/`setVertMode` (including
  `9: OFF`), and the FlightGear-unreachable hint now prints the configured
  `--httpd` address instead of hardcoded 8080.
- **2026-12-09** — Added `set_flaps` (detents 0/1/2/3/FULL): a PM action on
  the PF's command, per the CRM review — thrust levers stay PF-only
  permanently; gear is planned next. `get_state` flight block now reports
  the flap lever, resolved configuration (1 vs 1+F included), surface
  commands, and surface positions. The flap model was verified against
  `Systems/a320-fcs.xml` and the ECAM rendering; docs now use "thrust
  levers" (Airbus vernacular) rather than "throttles".
- **2026-12-09** — Live transit tests with engines at idle (hydraulics up):
  `set_flaps(1)` — surfaces to 10°/18° at the commanded 1.17/1.35 deg/s, and
  `set_flaps("FULL")` — to 35°/27°, resolving `/options/maxflap` = 35. Flap
  selection and transit behavior fully match the FCS model.
- **2026-12-09** — Added `set_gear` ("up"/"down"): PM action on the PF's
  call with a weight-on-wheels guard on UP (the tool deliberately refuses —
  matching both the PM's challenge duty and the aircraft's own lever latch
  in `controls-override.nas`). Commands go through the latched
  `controls.gearDown(±1)` entry point, same as fpctl; never a direct
  `lever-cockpit` write. `get_state` flight block now reports the lever,
  command, air/ground state, and per-leg positions.
- **2026-12-10** — Airborne gear tests passed: gate refusal + benign verify,
  three-green extension in ~16–18 s (mains the long pole, 0.0625/s), up-and-
  locked retraction in ~11–12 s (mains lead at 0.1111/s, nose 0.0952/s).
  Transponder auto-flipped GROUND→ALTITUDE at liftoff and the FMA came
  alive (LNAV / ALT HLD), confirming the WOW mechanism and engaged-mode
  labels. Per-leg gear rates corrected in the docs (previous figures were
  nose-channel only). Client HTTP timeout raised from a hard-coded 2 s to a
  configurable patient default (10 s, `FG_TIMEOUT` / `--timeout`) after
  repeated timeouts during CPU contention while patient direct requests
  succeeded.
- **2026-12-10** — Managed speed engaged and captured live in cruise
  (220→250 kt, window dashed + dot lit, A/THR and ALT HLD stable). With
  fpctl connected, a knob-turn preview test showed **no snap-back on the
  hardware OLED**, disproving the old snap-back prediction. Root cause of
  the bad prediction: the analysis had used a stale local copy of the
  fpctl repo; the canonical repo `~/swapdisk/fpctl` (current with upstream
  `main`, HEAD `c2bb952`) matches the deployed protocol — fields 17/18
  read `kts-display`/`mach-display`, and the "ALT managed dot" is
  upstream commit `7b132e8`. Docs now reference `~/swapdisk/fpctl` as the
  one and only fpctl copy.
- **2026-12-10** — Pause-trap test (sim frozen at Bob's request):
  `set_gear("down")` while paused latched the lever to DOWN but the frozen
  FCS left the operational command "up"; the tool's settle-verification
  correctly rejected the half-applied state instead of reporting a false
  success. **Verified on unpause: the latched lever executed — the gear
  extended to three-green with no further tool call**, confirming the
  queued-action mechanism end to end. Proposed follow-up: pause-aware
  settle errors in the write tools.
- **2026-12-10** — Vision capability check: `GET /screenshot?canvasindex=18`
  returns a valid PNG of the MCDU canvas, but the model (GLM-5.3) cannot
  read images — so MCDU automation must be property/text-based, not
  screenshot-based. Documented in §6.8 and the environment snapshot; the
  screenshot path stays available for vision-capable models.

- **2026-12-11** — Approach package on the `approach-package` branch, built
  from the requirements the abandoned 2026-12-10 approach exposed. Six new
  tools (8 → 14): `press_fcu_button` (LOC/APPR/SPD-MACH/HDG-TRK; EXPED is
  absent from the aircraft and METRIC ALT is unverifiable, so both are
  excluded — §6.10), `set_autopilot` (verified on engaged `output/*`
  nodes), `set_baro` (STD via the aircraft's own `toggleSTD`/`toggleSTDIESI`
  logic; QNH sets main + standby in agreement), `set_course` (LS1/VOR1/VOR2
  RAD NAV values), `set_autobrake` (LO/MED airborne-only, MAX = ground RTO
  below 40 kt — preconditions surface in the error), `set_parking_brake`
  (ON refused while airborne, the PM challenge). `get_state` now reports a
  situation block: fuel from `/consumables/fuel/tank[0..4]/level-lbs`,
  barometric references and STD state, QNH, wind, route distance remaining,
  and the parking brake. Every settle loop is pause-aware via
  `_sim_paused()`, formalizing the pause-trap lesson. Two-model workflow
  adopted (§8.6: GLM builds, Gemini-flash tests) and the `/navdb` query
  grammar documented (§5.1). Remaining top gap: VS/FPA — the one missing
  tool the first approach attempt made personal.
- **2026-12-11** — Two-session workflow adopted on the `approach-package`
  branch: development stays on self-hosted GLM-5.3; flight-testing of the
  MCP tools moves to `google/gemini-3.8-flash` in a separate interactive
  session (fast turns, multimodal, zero project history — the honest test
  of tool docstrings as UI). Documented in §8.6 and the environment
  snapshot.

- **2026-12-14** — Baro readback in both units (Bob's suggestion after
  flash-tested acceptance): `get_state`'s situation block and `set_baro`'s
  readback now report inHg and hPa (hPa read from the core-maintained
  `setting-hpa` alias, rounded like the PFD) plus the per-side EFIS
  display units (`inhg-left`/`inhg-right`). Verified in FG core
  (`altimeter.cxx`): `setting-inhg` and `setting-hpa` are two views of one
  backing value, so `set_baro`'s inHg writes were already complete.
  Documented in §6.10.
- **2026-12-14** — Tech debt cleared: permanent test suite under `tests/`.
  `mock_fg.py` models the property store, FCS-derived chains with real
  pause semantics, the gear lever latch, the 1+F flip-flop, the APPR/LOC
  arm/disarm branches, the autopilot FBW gate, and the autobrake
  preconditions; `test_fg_pm.py` covers all 14 tools' happy paths, every
  guard error, and the pause-aware queued-action behaviors (53 tests,
  plain asyncio runner, no new dependencies, exits non-zero on failure).
  Policy recorded in the file headers, README, and §9.1: tests stay
  current with every tool change — additions, improvements, and
  especially bug fixes.
- **2026-12-14** — Added `set_vertical_speed` and `set_fpa` (tools 15–16,
  the descent-mode gap from the 2026-12-10 approach): TRKFPA display
  switching, `VSPull` engagement verified on input *and* engaged output,
  knob-rounded targets, and the exact `vs-fcu-display` window format
  replicated from VSAdjust. Both refuse on the ground (the input/vert
  listener forces mode 9 on weight-on-wheels) and are pause-aware.
  Verified against `FCU.nas`; semantics documented in §6.12. Mock
  fidelity improved in step: initial lat/vert are 9 at the gate and the
  output lat/vert derivations honor the airborne gate (matching the live
  ground observations). Suite now 62 tests.
- **2026-12-14** — Added `set_speedbrake` (tool 17, at Bob's request
  ahead of the navdb/event tools): lever DOWN/ARM/HALF/FULL over the
  two-property model (`speedbrake` axis + `speedbrake-arm` latch, which
  self-cancels past 0.1 — so the tool writes the lever before the
  latch). Verified against `Systems/a320-spoilers.xml`: auto
  ground-spoiler deployment on touchdown (idle thrust + both mains +
  ≥72 kt), partial lift-dump on one main, thrust-application retraction,
  and the in-flight 0.4 deflection clip. The situation block now
  reports lever/ARM/deployment. Motivation: fpctl has no speedbrake
  control, making this the only hands-free path — and "speedbrake
  armed" is a landing-checklist item the PM owns. Mock models the full
  spoiler switch chain; suite now 69 tests.
- **2026-12-14** — Coverage audit (Bob's catch): `set_autobrake` and
  `set_course` were the only setting tools whose state `get_state` did
  not report. Fixed: the radios block now carries LS1/VOR1/VOR2 selected
  courses alongside the frequencies, and the situation block reports
  autobrake mode/active/deceleration. Every one of the 16 setting tools
  now has its state visible in `get_state`.
- **2026-12-14** — Added `set_vertical_mode` (tool 18, at Bob's request):
  the ALT knob pull/push actions for open and managed vertical guidance.
  "open" calls `ALTPull` → FLCH (FMA SPD CLB/SPD DES, pitch-for-speed
  toward the FCU window); "managed" calls `ALTPush` → CLB/DES (both
  engage through output vert 4 per the FMGC source — `managedClb`
  routes through the FLCH machinery with `managedModeOn = 1`). The
  "He don't work yet m8" comment in the source is stale: managed
  CLB/DES has full code (managedClb/managedDes/armClb/armDes). ALT CAP
  within 250 ft of the window. Direction automatic from altDiff. Suite
  now 76 tests.
- **2026-12-14** — Nasal namespace bug found live by the flash test PM
  (Gemini-3.8-flash), the two-model workflow's first catch:
  `toggleSTD()`/`toggleSTDIESI()` in buttons.nas load into the `<core>`
  Nasal module, requiring `core.` prefixes when called via `/run.cgi`.
  Root cause: each XML module tag in A320-main.xml becomes a global
  Nasal hash; `var`-declared functions are members of that hash, not
  globals. Flash diagnosed, fixed (`core.toggleSTD()`), and verified
  76/76. GLM audited all other nasal calls (all correct), tightened the
  mock to reject un-namespaced calls (500 with the statement name — the
  existing `test_set_baro_std` is now the regression test), and
  documented the namespace mechanism in §6.10 and §10.
- **2026-12-15** — EFIS/ND package (flash's design, GLM build), 18 -> 20
  tools, suite 76 -> 91:
  - `set_efis_nd` — one side's EFIS panel (FO default): mode (native
    strings, Airbus names in the docstring), range, overlays by panel
    label, VOR/ADF selectors (-1/0/1 encoding verified live). Whole
    request validated before any write; readback-verified; works while
    paused (direct property writes, and the ND re-renders while paused —
    verified live).
  - `get_nd_image` — the project's first image-returning tool: ND PNG
    (canvas 9 = Captain, 10 = FO, proven live by flipping the FO range
    ring) as MCP ImageContent plus a TextContent telemetry block (panel
    settings, TO/next waypoint from the route manager — ident property
    is `id`, not `ident`).
  - `get_state` grew an `efis` block (both panels) and situation.route
    became full waypoint telemetry.
  - Live bug found and fixed: `/screenshot` responses poison pooled
    keep-alive connections (Mongoose chunked framing leaves the socket
    unread; the next request dies with `illegal status line: b'0'`).
    `FgLink.screenshot()` now uses a dedicated short-lived client.
    Documented in §10.
  - FastMCP image notes in §7.3: `Image` from
    `fastmcp.utilities.types`, list-return block mixing, the in-memory
    Client lifespan gotcha.
- **2026-12-15** — Autobrake live-tested by Bob after the namespace fix:
  `systems.Autobrake.arm_autobrake()` arms and verifies on the live
  aircraft. Every Nasal namespace pattern the tools use is now
  live-confirmed. `get_state` gained `sim.time` — the sim clock under
  native FG naming (`/sim/time/gmt` date-time, `gmt-string` HH:MM:SS
  Zulu, `/sim/speed-up` rate multiplier). It is flight time, not wall
  time: frozen while paused, rate-scaled, and the same time base as
  route-manager ETAs (verified live: 21:10:50Z clock against a 21:11Z
  TO waypoint). Groundwork for the `get_changes(since)` roadmap item,
  which must sequence events on sim time. Suite stays 91/91 with new
  time-block assertions.
- **2026-12-15** — CRM refinement (Bob's call): the FO's ND panel is the
  PM's own display. The PM may set its mode, range, overlays, and navaid
  selectors at discretion to monitor the PF's commanded maneuvers,
  announcing significant changes in callouts. The Captain's panel and
  every other control remain strictly request-only. Updated the server
  INSTRUCTIONS block, the `set_efis_nd` docstring, §7.1, §7.2 rule 7,
  and the README — matching the real aircraft, where each pilot's EFIS
  panel drives only their own ND.
- **2026-12-15** — Flash's second live catch, on orbit entry: `set_heading`
  failed after `HDGPull()` because the tool asserted `input/lat == 0`, but
  leaving managed guidance selects HDG_HLD (`input/lat` 3). Flash's
  one-line fix (`lat_mode not in (0, 3)`) accepted after source
  verification (FCU.nas `HDGPull` branches on the window state;
  FMGC-b.nas `setLatMode(3)` syncs the target then engages through
  `output/lat` 0 with FMA "HDG") and live confirmation (mid-orbit read:
  input 3, output 0, FMA HDG, aircraft steering toward the target — mode
  3 follows `input/hdg`). Completed per the test policy: the mock's
  `HDGPull` now implements the real conditional (dashed window or
  already-HDG → 3 with target sync; otherwise → 0), the output
  derivation maps 3 → engaged 0, `test_set_heading_selected` asserts the
  dashed-window branch, and a new test covers the showing-window branch.
  Suite 92/92.
- **2026-12-15** — Heading telemetry bug found by Bob + the flash PM:
  `flight.heading_deg` read the generic
  `/instrumentation/heading-indicator/indicated-heading-deg`, which the
  A320-family does not model — frozen at its spawn value (98.7°, the
  KPHL departure runway heading) while the aircraft flew ~269°. This
  also explained the earlier "aircraft turned through north to 098"
  confusion: the aircraft never turned; the property did. Fixed to
  `/orientation/heading-magnetic-deg` (magnetic, live, identical to the
  FMGC's own `/it-autoflight/internal/heading` to six decimals,
  verified live), with `heading_true_deg` added alongside, mirroring
  the bearing-pair pattern in the route telemetry. Flash's proposed
  `/orientation/heading-deg` was true heading — ~10° off the ND at
  KPHL/RDU latitudes, so the refinement avoids replacing one heading
  confusion with another. The other generic instruments in FLIGHT_PATHS
  audited live and cleared (airspeed, Mach, altimeter, V/S all live).
  The mock seeds the frozen property at its real value (98.739103) so a
  regression to the old path fails tests. Suite 92/92. Third flash live
  catch of the day.
- **2026-12-15** — MCDU text readback researched (Bob's question, flash's
  14-line buffer hypothesis). No `/instrumentation/mcdu/lines` exists —
  the A3XX MCDU (Octal450/mattmaring) is canvas-based; that node 404s and
  property-tree-setup defines only power/contrast there. But the screen
  text IS readable as text, verified live: the `<canvas_mcdu>` module
  exposes `MCDU_1["Simple_Title"].getText()` and the full element set
  (Simple_L1..L6/R1..R6, Scratchpad, PageNum) — reconstructed MCDU1's
  STATUS page and MCDU2's MENU page semantically. MCDU2 = canvas index
  19. Canvas internals are property-tree-backed but too large for a
  direct HTTP dump (times out; Nasal walk required). Findings recorded
  in §6.8 with the `get_mcdu_text` tool design (write-then-read via
  /run.cgi, element-name walk). Probe scratch cleaned from the sim tree.
- **2026-12-15** — Full MCDU page readback proven live on Bob's PERF
  TAKE OFF page: every label, value, and prompt readable via the named
  canvas elements (labels `Simple_L*n*S`/`Simple_R*n*S`, values
  `Simple_L*n`/`Simple_R*n`, center `Simple_C*`, page-specific
  `PERFTO_*`). Key discovery: hidden elements retain stale text from
  previous pages — the future tool must capture visibility, not just
  text. V-speed gating confirmed against `/FMGC/internal/v1-set`.
  Findings and the Nasal pitfalls (no try/catch; die() uncatchable;
  call() arg-evaluation escape; size() on hashes; getChild arg order)
  recorded in §6.8.
- **2026-12-15** — MCDU readback calibrated against Bob's eyes (PERF
  TAKE OFF page). His corrections: LSK rows are label-line over
  value-line (not side-by-side); the center block composes "F= 146"
  from three elements (PERFTO_F, PERFTO_FE, Simple_C1); the prompt
  arrows and "[   ]" placeholders are vector graphics. Final walk
  (v6) captures id/text/visible/center from the property tree alone
  and reconstructs the screen exactly — visibility propagates from
  ancestors (absent flag = default visible), with two flag anomalies
  (PageNum reads hidden but shows; FPLN_FROM reads visible but
  absent) flagged for FMGC-gating cross-check. §6.8 documents the
  complete tool data source.
- **2026-12-15** — Visibility model calibrated against Bob's eyes: he
  confirmed neither "X/X" nor "FROM" is on the PERF TO screen,
  proving both tree flags were right and the v6 "anomalies" were my
  walk bug — an element's `visible=true` must not override a hidden
  ancestor (FPLN_FROM sits under the hidden FPLN group). Corrected to
  AND-only propagation (walk v7): the reconstruction now matches the
  physical screen exactly, 35 visible elements including the composed
  "F= 146" lines. §6.8 records the calibrated semantics and the walk
  implementation rule.
- **2026-12-15** — F-PLN page acceptance test passed with zero walk
  adjustments (Bob's eyes): scrolling legs (KPHL09L → OOD → TEBEE →
  HAYDO → TRPOD → KRDU23L after his AOC F-PLN uplink), interleaved
  BRG/TRK/NM sub-labels, flight number "14" at top right, no title
  (confirmed — FROM occupies the title row), scroll arrows as vector
  glyphs. Two structurally different pages now verified exactly;
  the page-agnostic design holds empirically. §6.8 documents the
  acceptance.
- **2026-12-16** — INIT A acceptance passed (Bob's eyes, one
  correction: the blank line between IRS INIT> and WIND> prompts,
  which the row-band structure produces automatically). Flash
  proposed the `get_mcdu_text` output JSON (dual representation:
  14×24 text block + LSK-mapped fields with per-field color);
  reviewed and accepted with three live-verified extensions to the
  walk: `fill` capture (colors map via the live `/MCDUC/colors`
  palette, nearest-match; every modifiable INIT A value reads
  cyan, labels white — matching Flash's annotations), all-element
  glyph visibility (447 id-bearing nodes; ArrowLeft/Right confirmed
  visible on INIT A), and row-band assembly for the 14-line block.
  Honesty rules recorded: no invented page numbers, only rendered
  text. §6.8 documents the structure; `get_mcdu_text` is
  build-ready.
- **2026-12-16** — Glyph design agreed with the flash PM (dual:
  Unicode in the text block + FCOM semantic tags in the structured
  fields). Verified live on the ARRIVAL TO KRDU page: zero glyphs
  live in text (all 447 elements checked) — every glyph synthesizes
  from element visibility; arrow3L/4L/5L are the ← selection arrows,
  Simple_L6_Arrow the < on RETURN, matching Bob's screen. The FCOM
  glyph semantics table recorded in §6.8 as the tool's mapping spec.
  Flight number confirmed as the F-PLN top-right slot (Bob's 3333
  test). Open build-time lookups: the Δ overfly mechanism (no source
  logic found) and the PERF TO star element id. Fourth page accepted
  (ARRIVAL) with the walk unchanged.
- **2026-12-16** — Δ overfly solved live (Bob drafted an OVFY
  revision on TEBEE): the triangle is the `@` character (U+0040) in
  the waypoint text, font-mapped to Δ by HoneywellMCDU.ttf — free in
  the text layer, no glyph element. The ←ERASE/INSERT* prompts are
  unnamed groups (g4241/g4324) inside `FPLN_TMPY_group`; the yellow
  revision state confirmed on all 10 revised-route elements
  (rgb(237,237,0) = yel) with amber prompts (#bb6100 = amb).
  `temporary: true` derives from group visibility. Fifth page state
  (F-PLN TMPY) accepted, walk unchanged. Remaining build-time
  lookup: the PERF TO star element. §6.8 updated.
- **2026-12-16** — PERF TO star identified live: `PERFTO_TOSHIFT`
  (x=988, beside Simple_R2's "[M][ ]") — per-field glyph naming
  convention `PERFTO_<FIELD>` documented. Glyph inventory complete:
  every FCOM glyph now has a verified mechanism. Header schema
  agreed with the flash PM: `flight_number`/`page`/`page_total` as
  separate null-able fields. Open build details recorded: glyph
  `stroke` capture, the `fill=none` rect filtering.
- **2026-12-16** — Placeholder-square mystery closed (Bob's V-speed
  fill test): the nine rects were the V-speed entry squares —
  stroke-drawn children of PERFTO_V1/VR/V2, all vis=0 after the
  fill, values 138/140/145 cyan. `fill=none` ≠ invisible (stroke
  renders — hence the cyan star too, confirmed by eye); nested
  glyph centers are local coordinates (use parent group centers).
  Placeholder synthesis gates on group visibility, one uniform
  aircraft-wide pattern. No open MCDU questions remain — the
  `get_mcdu_text` spec is fully verified.
- **2026-12-16** — `get_mcdu_text` built on the `mcdu-tools` branch:
  the walk mirrors elements to `/pm/mcdu/readback/{left|right}` and
  Python assembles the agreed dual JSON (LSK rows with colors,
  FCOM glyph semantics, overfly `@`→Δ, TMPY state, 14×24 text
  block). Mock: depth-aware /json reads, walk no-op with seeded
  mirror fixtures, 5 new tests — suite 97/97. **Live incident during
  first verification:** the original mirror path used a bare numeric
  leaf ("/pm/mcdu/readback/1") — FG property paths give numeric
  segments index semantics, corrupting the tree; reads hung and the
  cleanup removal WEDGED FG's main loop, forcing an fgfs restart
  (Bob's flight state lost). Fixed to name leafs plus the
  probe-proven removeChildren cleanup; the pitfall is recorded in
  §10 and the incident is the reason the tool reads
  `readback/{left|right}`. Live verification pending the sim
  restart.
- **2026-12-16** — Live verification of `get_mcdu_text` completed
  after the restart: MCDU MENU, STATUS, INIT (empty and filled), and
  F-PLN TMPY pages all reconstructed exactly; LAT REV — a page never
  seen during the research — rendered correctly first-try,
  validating the page-agnostic design. Fixes found live: the text
  block's right column now right-justifies per the canvas
  `alignment=right-baseline` semantics (Bob caught the truncation:
  "SOFTWARE" losing its E), and the title centers in the space the
  flight number reserves (the FROM TMPY / BB1123 collision). The
  entry-box synthesis generalized to any group with rect* children
  (INITA_CoRoute/FltNbr/FromTo found live), interleaving text and
  boxes by canvas x (the FROM/TO slash between its box clusters).
  Suite grew to 98/98.
- **2026-12-17** — `press_mcdu_keys` built and live-verified
  end-to-end on a fresh sim: menu activation (async 2 sim-seconds,
  pends while paused — the one exception to Bob's "operational while
  paused" observation), INIT navigation, city-pair/cost-index/
  cruise-FL transfers with FMGC computation (FL340/-53°), CLR
  backspace / CLR_ALL / OVFY with the Δ translation, and the
  MENU-page guard (which refused the developer's own bad sequences
  twice during the test). Routing across the aircraft's four Nasal
  handlers; strict expansion with near-miss/character/cap guards;
  Python-side pacing; `pressed` echo; settled-screen return. CLR
  semantics corrected per Bob's eyes + source (`clear()` =
  backspace/dismiss, `empty()` = all; `CLR_ALL` maps to LONGCLR).
  SEC_FPLN excluded (no handler in the aircraft). Mock records key
  sequences without emulating the MCDU. Suite 106/106. The PM
  instruction set gains the navigation-autonomy norm ("reaching the
  right page is your responsibility").
- **2026-12-17** — `get_pfd_image` and `get_ecam_image` built
  (Bob's request during flash's live testing): the full glass-cockpit
  capture family is complete. Canvas index map verified live by
  enumerating `/canvas/by-index/texture[N]/name` (§6.14): PFD0=11,
  PFD1=12, upperECAM=13, lowerECAM=5 — all four captures verified
  live (60/73/53 KB PNGs). Telemetry anchors: the PFD's six-pack +
  FMA + engaged APs + baro (both PFDs share one baro reference —
  PFD.nas reads the unindexed altimeter node); the ECAM's
  warning/fuel anchors (the SD page has no readable property —
  Emesary-driven, the image shows it). Suite 112/112, 24 tools.
- **2026-12-18** — `wait_for_state` built (Bob's design, from flash's
  live-testing feedback): the blocking-monitoring answer for
  turn-based agents. When the PF announces an action with an async
  outcome, the PM calls it with milestone conditions and the turn
  stays alive through the blocking call — one model invocation before,
  one after, no new prompt needed. Strict `<path> <op> <value>`
  grammar (numeric/bool, no eval), upfront validation (missing or
  non-numeric properties fail fast), 250 ms server-side polling,
  wall-clock timeout 0-300 s, paused flag in the response. Engine
  property catalog verified live (`/engines/engine[N]/`: n1, n2,
  egt-degf, epr, oil-pressure-psi, fuel-flow_pph, running, cranking,
  state 3 = running). Live-proven three ways: met-immediately,
  honest timeout, and a genuine blocking catch of the fuel tank
  crossing its threshold mid-burn (0.87 s). Suite 119/119, 25 tools.
  `get_changes(since)` stays on the roadmap demoted to catch-up
  reads; event push deferred (config burden per event).
- **2026-12-18** — Indexing pitfall found during flash's live
  engine-start test: `/engines/engine[2]` is the APU, not a phantom
  (source-verified: the apu/electrical/pneumatic systems read its
  n1). Arrays are 0-indexed throughout (engine[0] = Eng 1,
  engine[1] = Eng 2; gear unit[0] = nose), so a 1-indexed guess
  silently monitors the wrong machine — and can be instantly true
  with the APU running. The `wait_for_state` docstring catalog now
  states the mappings explicitly and documents the APU as a
  monitoring target; §10 records the pitfall. Suite unchanged at
  119/119 (documentation fix).
- **2026-12-18** — CRM incident during flash's live emergency-approach
  test: the "chain the next monitoring call" instruction induced
  agentic loop capture — the PM looped waits/screenshots/uncommanded
  inputs inside one turn and stopped communicating ("flew the
  airplane out from under the Captain", per its own diagnosis).
  Fixed with the **one-command-one-turn doctrine** (flash's proposal,
  refined): acknowledge, execute the single commanded action, callout,
  stop; monitoring never authorizes inputs; no multi-leg maneuvers in
  one turn; a self-check circuit breaker ("many tool calls without
  speaking — stop and speak"); discipline holds especially in
  emergencies. The trigger word excised from the instructions, the
  wait_for_state docstring, and the >8-conditions error message.
  §10 records the pitfall. Suite 119/119 (wording only).
- **2026-12-18** — Doctrine refinement (flash's proposal, live-tested
  feedback): "speak first, then monitor." The single-callout flow
  left the initial readback's timing ambiguous; the corrected pattern
  is the real two-callout CRM sequence — initial readback in text
  before or alongside the tool calls ("Gear up selected"), never
  silent while wait_for_state blocks, then the final confirmation
  ("Gear up and locked... three green") and yield. Front-loading the
  communication structurally prevents the silent-loop failure: any
  capture now begins after a visible acknowledgment. The
  wait_for_state paragraph and docstring aligned; the phraseology
  guidance's two-step pattern ("Gear up... three green") and the
  monitoring doctrine now state the same principle explicitly.
  Suite 119/119 (wording only).
- **2026-12-21** — §7.1 Signature column normalized: every parameter
  now shows its default exactly as declared (four rows had elided
  `=None`, one faked a default — `tune_radio`'s kind has none — and
  one used non-Python pipe syntax). A convention legend precedes the
  table: `name=default` optional, bare `name` required; allowed
  string values live in the Behavior column. Doc-only change.
- **2026-12-21** — `get_airport_info` built on the `airport-info` branch:
  wraps FlightGear's `/navdb` GeoJSON endpoint (grammar verified
  2026-12-10, §5.1). Returns the airport record (name, elevation ft,
  runways with lengths and headings, comm frequencies organized by
  role) plus ILS approaches in range with frequency and localizer
  course, matched to runways by name (primary) or course proximity
  (fallback). The mock seeds a KRDU fixture with 4 runways, 10 comm
  frequencies, and 2 ILS. Live-verified: all 4 KRDU ILS matched to
  their runways correctly; the range search also returns nearby
  airports (documented behavior). New `FgLink.navdb()` method for the
  `/navdb` endpoint. Suite 123/123, 26 tools. Rule added to §2: never
  start fgfs on your own.
- **2026-12-21** — `set_clock` built (Flash's use-case proposal, refined
  to drive the two state-selector mechanisms): the FO's ND chronometer
  (glare-shield CHRONO, efis[1]/inputs/CHRONO) and the clock's ET
  counter (et-selector), both via clean property writes. The clock
  panel's own CHR momentary button is skipped (redundant with the ND
  chrono, messier interface). Action names: start/stop/reset for the
  chrono, run/stop/reset for the ET. Returns both timers' elapsed
  seconds and display strings plus UTC. `get_state` includes
  `nd_chrono_sec` in the sim block. Live-verified: start → 3.6 s →
  stop → reset, and the ET running from Bob's session at 977 s reset
  cleanly. Suite 128/128, 27 tools. Section-banner clobbering hit
  twice during this build (fg_pm.py MCDU banner, test file airport
  header) — the lesson is recorded here to break the pattern.
- **2026-12-21** — `set_clock` docstring and instructions updated to
  teach the chrono-threshold pattern: the ND chrono's elapsed seconds
  are in the `wait_for_state` recommended catalog, and the instructions
  show the `match="any"` composition (engine milestone vs. starter
  limit). The chrono threshold is identified as the canonical first
  event for the future push-event system. Doc-only change; suite
  unchanged at 128/128.

When you change a behavior, property path, precondition, or launch step, update
this file and the README together.
