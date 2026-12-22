# A320-mcp

A small, deliberately narrow [FastMCP](https://gofastmcp.com/) server that lets
an LLM act as **pilot monitoring (PM)** for an Airbus A320-family aircraft in
FlightGear. The human remains pilot flying and owns the stick, thrust levers,
rudder, and brakes: this server has no tools for them. Flaps are a
pilot-monitoring action performed on the PF's command, as in a real Airbus
crew.

It talks to FlightGear's built-in HTTP interface ("Phi"):

- `GET /json/<property-path>?d=<depth>` — typed property reads
- `POST /json/<property-path>` with `{"value": ...}` — property writes
- `POST /run.cgi?value=nasal` — calls the aircraft's own Nasal entry points,
  such as `fcu.FCUController.SPDPull()`
- `GET /screenshot?canvasindex=N&type=png` — ND screen captures

That means the PM uses the **same FCU code path** as the 3D cockpit and the
[fpctl](https://github.com/swapdisk/fpctl) hardware, rather than writing
`/it-autoflight/...` properties behind the simulation's back.

## Scope

| Tool | Purpose |
| --- | --- |
| `get_state` | Flight, sim clock (Zulu time + sim rate — flight time, not wall time), EFIS panels (both sides), FCU, AP/FMA, radios (freqs + courses), transponder, situation (fuel, baro, wind, route telemetry, brakes), and warnings — every setting tool's state visible |
| `set_speed` | Selected speed (kt or Mach), or managed speed |
| `set_heading` | Selected heading, or managed heading / NAV |
| `set_altitude` | Selected altitude window |
| `tune_radio` | COM1–3 or NAV1–2 active frequency |
| `set_transponder` | Squawk code and/or mode |
| `set_flaps` | FLAPS lever detent (0, 1, 2, 3, FULL); the aircraft resolves 1 vs 1+F |
| `set_gear` | Gear lever UP/DOWN; refuses UP while weight-on-wheels, like the real lever latch |
| `press_fcu_button` | LOC, APPR, SPD/MACH, HDG/TRK — FCU toggles with no-op detection |
| `set_autopilot` | AP1/AP2, A/THR, FD1/FD2 — verified on the engaged output state |
| `set_vertical_speed` | Engage V/S and set the target rate (airborne only, knob-rounded) |
| `set_fpa` | Engage FPA and set the target angle (airborne only, TRK/FPA handled) |
| `set_vertical_mode` | ALT knob pull (open climb/descent, FLCH) or push (managed CLB/DES) |
| `set_speedbrake` | Lever DOWN/ARM/HALF/FULL; ARM auto-deploys ground spoilers at touchdown (fpctl has no speedbrake control) |
| `set_baro` | QNH (inHg or hPa) or STD; main and standby in agreement |
| `set_course` | LS1 / VOR1 / VOR2 selected course (the RAD NAV values) |
| `set_autobrake` | OFF/LO/MED/MAX with the aircraft's arming preconditions enforced |
| `set_parking_brake` | Set or release; ON refused while airborne |
| `set_efis_nd` | One side's EFIS panel: ND mode (ROSE LS/VOR/NAV, ARC, PLAN), range ring, overlays (CSTR, WPT, VOR.D, NDB, ARPT, TFC, DME), VOR/ADF navaid selectors. The FO side is the PM's own display (PM's discretion); the Captain's side only on the PF's request |
| `get_nd_image` | ND screenshot as an image (for vision-capable models) plus text telemetry — TO/next waypoint, distances, bearings |
| `get_mcdu_text` | Either MCDU as structured text: LSK rows with labels, values, colors (cyan modifiable, amber mandatory, green active, yellow revision), FCOM prompt semantics, overfly waypoints — plus a 14×24 text rendering. The FO's MCDU is the PM's unit |
| `press_mcdu_keys` | Types and presses on the MCDU (page keys, LSKs, slew keys, scratchpad text) and returns the settled screen. Navigation is the PM's responsibility; entered data stays PF-commanded. Route revisions require explicit PF confirmation before INSERT/ERASE |
| `get_pfd_image` | PFD screenshot (left/right) as an image plus text anchors: IAS, Mach, altitude, V/S, heading, FMA modes, engaged APs, baro reference |
| `get_ecam_image` | ECAM screenshot (upper = engine/warning, lower = system display) as an image plus text anchors: master warning/caution states and fuel total |
| `wait_for_state` | Blocks until property conditions are met or the timeout expires — the PM monitors async events (engine spool, gear transit, level-off) and announces milestones without waiting for a prompt. One command, one turn: the PM watches the single commanded outcome, calls it, and yields back |
| `get_airport_info` | Airport data from FlightGear's nav database: name, elevation, runways, comm frequencies (tower, ground, ATIS, approach), and ILS approaches with frequency and course matched to runways — the approach-briefing data source |
| `set_clock` | Controls the FO's ND chronometer (start/stop/reset) and the clock's elapsed-time counter (run/stop/reset). Returns both timers plus the UTC clock — for starter limits, hold timing, and block time |

Deliberately not implemented: the stick, thrust levers, rudder, and brakes —
per Airbus CRM the thrust levers permanently belong to the PF. Also not yet:
MCDU entry and checklists. EXPED (not implemented by the aircraft) and
METRIC ALT (canvas-only, unverifiable) are excluded from the FCU-button
tool.

## Install

```sh
cd ~/swapdisk/A320-mcp
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Run FlightGear with the HTTP interface

Add `--httpd` to your normal command line:

```sh
fgfs --httpd=127.0.0.1:5400 \
     --aircraft=A320neo-PW \
     ...your usual options...
```

Bind to `127.0.0.1`, not `0.0.0.0`. `/run.cgi` can execute arbitrary Nasal and
has no authentication. If you also run fpctl, keep its existing
`--telnet=5401 --allow-nasal-from-sockets` options and `bin/nasalx.sh`; this
server does not need them.

Verify the interface before involving MCP:

```sh
curl -s 'http://127.0.0.1:5400/json/sim/aircraft?d=1'
curl -s 'http://127.0.0.1:5400/json/it-autoflight/input?d=1'
```

## Run the MCP server

For a local MCP client, stdio is enough:

```sh
.venv/bin/python fg_pm.py
```

Or serve Streamable HTTP:

```sh
.venv/bin/python fg_pm.py --http --host 127.0.0.1 --port 8765
```

Configuration:

| Variable / flag | Default | Meaning |
| --- | --- | --- |
| `FG_HTTP` / `--fg-url` | `http://127.0.0.1:8080` | FlightGear HTTP base URL |
| `FG_TIMEOUT` / `--timeout` | `10` | Seconds FlightGear has to answer each HTTP request; raise it when the sim runs under heavy CPU load |
| `MCP_HOST` / `--host` | `127.0.0.1` | MCP HTTP bind address (with `--http`) |
| `MCP_PORT` / `--port` | `8765` | MCP HTTP port (with `--http`) |

### OpenCode

Add a local server under `mcp.servers`. Use absolute paths so it works from any
project directory:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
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

Check it with `opencode mcp list`, or `/mcps` inside OpenCode. Under Code Mode
the tools appear as `tools.a320_pm.get_state(...)`, etc.

A running MCP process does not pick up code changes. To reload after editing
`fg_pm.py`, add `"disabled": true,` to the `a320-pm` entry in the config
file, save, then remove the same line and save again — a fresh process
spawns with the new code. (Re-running `opencode mcp add` with identical
content may not restart it.)

Other MCP clients: point them at `.venv/bin/python /full/path/fg_pm.py` over
stdio, or at `http://127.0.0.1:8765/mcp` when running with `--http`.

## Ground test

1. Start FlightGear in the A320, on the ground, with the aircraft powered
   (EXT PWR or APU) and avionics on. The FCU needs AC power; on battery only,
   the tools will report `FMGC/FCU-working is false`.
2. Ask the PM to run `get_state`.
3. Try, in order:

```text
set_altitude(feet=24000)
set_speed(knots=250, mode="selected")
set_heading(degrees=280, mode="selected")   # needs AP or FD engaged
set_flaps(position=1)                       # parked: ECAM shows 1+F
set_gear(command="up")                      # refused: lever latches on ground
set_gear(command="down")                    # already down: benign verify
set_baro(std=True)                          # both baro refs to STD
set_course(unit="ls1", degrees=225)         # RAD NAV course
set_parking_brake(on=True)                  # then on=False to release
tune_radio(kind="com", radio=1, mhz=121.8)
set_transponder(code="4271", mode="ALTITUDE")
set_efis_nd(mode="ARC", range_nm=10)        # watch the FO ND change
get_nd_image(side="right")                  # vision models see the ND
get_state()
```

Notes:

- `set_efis_nd` defaults to the FO (right) panel — the PM's own display,
  which the PM adjusts at discretion; the Captain's display is only
  touched when you ask (`side="left"`). It changes the panel immediately
  — even while the sim is paused, the ND re-renders. `get_nd_image`
  returns the ND as a PNG (for vision-capable models) plus text telemetry
  with the TO/next waypoint; with no flight plan the telemetry fields are
  null.
- `set_heading` needs the AP or FD engaged; otherwise it raises.
- `set_flaps(1)` while parked selects configuration 1+F (indicated speed is
  below the 100 kt threshold); the surfaces take a few seconds to travel.
  If you fly with fpctl, note its flap lever is an absolute-position control:
  after an MCP flaps change the physical lever will not match the sim until
  you move it again.
- `set_gear("up")` is refused while weight-on-wheels, matching the
  aircraft's own lever latch (it refuses exactly like the PM should). The
  transit itself is tested after liftoff: the legs lock down in about 16 s
  (mains; nose about 12 s) and lock up in about 10.5 s (nose; mains about
  9 s).
- `press_fcu_button("APPR")` and `("LOC")` raise on the ground — they act
  only while airborne (gear AGL ≥ 400 ft, per the FCUController source);
  test them in flight. `set_autobrake("lo"/"med")` is likewise
  airborne-only; `"max"` is the ground RTO mode (below 40 kt).
  `set_vertical_speed` and `set_fpa` also refuse on the ground: the
  aircraft's input/vert listener forces the vertical mode to none while
  weight-on-wheels. `set_speedbrake` works anywhere — the aircraft's own
  interlocks govern deployment (ARM auto-deploys ground spoilers at
  touchdown with thrust idle and groundspeed ≥ 72 kt).
- Managed speed needs a cruise speed and cost index in the FMGC. On a cold
  aircraft, use `mode="selected"`.
- Managed heading needs an active flight plan with a valid TO waypoint, plus
  AP/FD. Otherwise use selected heading.
- On the ground the A320 model automatically reports transponder mode `GROUND`
  for `ON` or `ALTITUDE`; the tool accepts that.
- The A320's FCU displays use `show-spd`/`show-hdg` for the timed managed-mode
  preview. These tools use the FCU controller entry points, so that behavior is
  preserved.

## Tests

A complete offline suite lives in `tests/`:

```sh
.venv/bin/python tests/test_fg_pm.py
```

`tests/mock_fg.py` is a mock FlightGear — a property store, the
FCS-derived chains (with real pause semantics), and the Nasal entry points
the tools call, including the gear lever latch, the 1+F flip-flop, the
APPR/LOC arm/disarm branches, the autopilot FBW gate, and the autobrake
arming preconditions. It also seeds the EFIS panels and route waypoints,
and serves `/screenshot` for the ND capture tests. `tests/test_fg_pm.py`
exercises all 27 tools: happy paths, every guard and precondition error,
the pause-aware queued-action behaviors, and the ND image contract
(image + telemetry blocks through the real FastMCP client). No simulator,
no MCP client, exits non-zero on any failure.

**Policy: the suite is part of every change.** When you add a tool,
improve one, or fix a bug — especially a bug found live in the simulator
— extend or update the tests in the same change. A tool change that lands
without its mock test is incomplete.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `cannot reach FlightGear at ...` | `--httpd` not enabled, wrong host/port, or FG not running; also a busy sim starving its HTTP server — raise `FG_TIMEOUT` |
| `FlightGear property not found` | Wrong aircraft loaded, or A320 systems not initialized yet |
| `The FCU is not working` | Aircraft unpowered, avionics off, or FCU not yet initialized |
| `managed speed unavailable` | No CRZ speed / cost index in the FMGC; use selected |
| `managed heading unavailable` | No active waypoint, or AP/FD off; use selected |
| `transponder code did not take` | ATC panel not initialized, or wrong aircraft |
| `flaps selection did not settle` | A320-family FCS rules not running, or another writer moved the lever |
| `Unable gear up: weight-on-wheels` | Working as designed — the gear lever latches on the ground; test transit airborne |
| `LOC/APPR press did not change the engagement state` | LOC and APPR act only while airborne (gear AGL ≥ 400 ft); a second APPR press disarms an armed approach |
| `autobrake ... did not arm` | LO/MED require airborne; MAX (RTO) requires weight-on-wheels below 40 kt |
| `still pending` from `set_autopilot` while paused` | Expected while frozen — engagement settles on unpause |
| `FlightGear has no canvas index 9/10` | ND canvases not up — is the A320-family aircraft fully loaded and powered? |
| `the EFIS ... panel did not take` | A320-family aircraft not loaded or initialized |

## Security

FlightGear's HTTP interface has **no authentication**, and `/run.cgi` can run
arbitrary Nasal. Keep it bound to `127.0.0.1`, keep the MCP server local, and do
not expose either port to a show or venue network.
