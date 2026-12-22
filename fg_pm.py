#!/usr/bin/env python3
"""fg_pm.py -- a small FlightGear A320 pilot-monitoring MCP server.

This server exposes a deliberately narrow set of pilot-monitoring (PM) actions
over MCP: reading the aircraft state, setting FCU targets, tuning radios,
setting the transponder, selecting flaps and gear, working the FCU buttons,
engaging the autopilot, and setting baro references, radio courses, the
autobrake, the EFIS/ND panel, capturing the ND screen, reading and
working the MCDU, watching for flight-state milestones, looking up
airport information, and working the clock's timers — all on the
pilot flying's command. The human remains pilot
flying; there are no tools here for the stick, thrust levers, rudder, or
brakes.

It talks to FlightGear's built-in HTTP interface (the "Phi" interface):

    GET  /json/<property-path>?d=<depth>
    POST /json/<property-path>        {"value": ...}
    POST /run.cgi?value=nasal         {"children":[{"name":"script","value":"..."}]}
    GET  /screenshot?canvasindex=N&type=png    (ND screen captures)

Start FlightGear with, for example:

    fgfs --httpd=127.0.0.1:8080 --aircraft=A320neo-PW ...

Then run this server over stdio (for a local MCP client):

    .venv/bin/python fg_pm.py

or over Streamable HTTP:

    .venv/bin/python fg_pm.py --http --port 8765

Environment variables:
    FG_HTTP     FlightGear HTTP base URL (default http://127.0.0.1:8080)
    FG_TIMEOUT  Seconds to wait for each FlightGear HTTP request
                (default 10). FlightGear services HTTP in its main loop, so
                a CPU-starved sim answers slowly; raise this if tools time
                out while the sim is busy.
    MCP_HOST    HTTP bind address when --http is used (default 127.0.0.1)
    MCP_PORT    HTTP port when --http is used (default 8765)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import time
from contextlib import asynccontextmanager
from typing import Any, Literal

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import Image

FG_HTTP = os.getenv("FG_HTTP", "http://127.0.0.1:8080")
FG_TIMEOUT = float(os.getenv("FG_TIMEOUT", "10"))


class FgLink:
    """Thin async client for FlightGear's /json and /run.cgi endpoints."""

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        # Address portion for the fgfs --httpd hint, e.g. 127.0.0.1:5400.
        self.httpd_addr = self.base_url.split("://", 1)[-1]
        self._timeout = timeout
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=timeout)
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _json_url(path: str) -> str:
        return "/json/" + path.lstrip("/")

    async def node(self, path: str, depth: int = 1) -> dict[str, Any]:
        """Read one node (and optionally its children) as JSON."""
        try:
            async with self._lock:
                response = await self._client.get(
                    self._json_url(path), params={"d": depth}
                )
        except httpx.HTTPError as exc:
            raise ToolError(
                f"cannot reach FlightGear at {self.base_url}: {exc}. "
                f"Start fgfs with --httpd={self.httpd_addr}."
            ) from exc

        if response.status_code == 404:
            raise ToolError(
                f"FlightGear property not found: {path}. "
                "Is the A320-family aircraft loaded and initialized?"
            )
        if response.status_code >= 400:
            raise ToolError(
                f"FlightGear HTTP {response.status_code} for {path}: "
                f"{response.text[:200]!r}"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise ToolError(f"invalid JSON from FlightGear for {path}") from exc

    async def value(self, path: str) -> Any:
        """Read a scalar property value."""
        return (await self.node(path)).get("value")

    async def children(self, path: str) -> dict[str, Any]:
        """Read a container's children as a {name: value} dictionary."""
        node = await self.node(path, depth=1)
        return {
            child["name"]: child.get("value")
            for child in node.get("children", [])
            if "name" in child and "value" in child
        }

    async def get_many(self, paths: dict[str, str]) -> dict[str, Any]:
        """Read several scalar properties, returning None for missing nodes."""
        async with self._lock:
            responses = await asyncio.gather(
                *(
                    self._client.get(self._json_url(path), params={"d": 1})
                    for path in paths.values()
                ),
                return_exceptions=True,
            )

        result: dict[str, Any] = {}
        for key, response in zip(paths, responses):
            if isinstance(response, httpx.HTTPError):
                raise ToolError(
                    f"cannot reach FlightGear at {self.base_url}: {response}. "
                    f"Start fgfs with --httpd={self.httpd_addr}."
                ) from response
            if isinstance(response, Exception):
                raise ToolError(f"error reading {paths[key]}: {response}")
            if response.status_code == 404:
                result[key] = None
            elif response.status_code >= 400:
                raise ToolError(
                    f"FlightGear HTTP {response.status_code} for {paths[key]}"
                )
            else:
                result[key] = response.json().get("value")
        return result

    async def set(self, path: str, value: Any) -> None:
        """Set a scalar property."""
        try:
            async with self._lock:
                response = await self._client.post(
                    self._json_url(path), json={"value": value}
                )
        except httpx.HTTPError as exc:
            raise ToolError(
                f"cannot reach FlightGear at {self.base_url}: {exc}"
            ) from exc

        if response.status_code >= 400:
            raise ToolError(
                f"could not set {path}: HTTP {response.status_code} "
                f"{response.text[:200]!r}"
            )

    async def nasal(self, source: str) -> None:
        """Execute Nasal in FlightGear.

        /run.cgi reports only whether the 'nasal' command existed, not whether
        the script itself succeeded. Callers must verify the resulting state.
        """
        body = {"children": [{"name": "script", "index": 0, "value": source}]}
        try:
            async with self._lock:
                response = await self._client.post(
                    "/run.cgi", params={"value": "nasal"}, json=body
                )
        except httpx.HTTPError as exc:
            raise ToolError(
                f"cannot reach FlightGear at {self.base_url}: {exc}"
            ) from exc

        if response.status_code != 200 or response.text.strip() != "ok.":
            raise ToolError(
                f"FlightGear rejected the Nasal command: HTTP "
                f"{response.status_code} {response.text[:200]!r}"
            )

    async def navdb(self, params: dict[str, str]) -> dict[str, Any]:
        """Query FlightGear's /navdb endpoint (GeoJSON responses)."""
        try:
            async with self._lock:
                response = await self._client.get("/navdb", params=params)
        except httpx.HTTPError as exc:
            raise ToolError(
                f"cannot reach FlightGear at {self.base_url}: {exc}"
            ) from exc
        if response.status_code >= 400:
            raise ToolError(
                f"navdb query failed: HTTP {response.status_code} "
                f"{response.text[:200]!r}"
            )
        try:
            return response.json()
        except ValueError:
            raise ToolError("invalid JSON from FlightGear navdb") from None

    async def screenshot(self, canvas_index: int) -> bytes:
        """Fetch a canvas screenshot as PNG bytes (via /screenshot).

        FlightGear (Mongoose) frames this response chunked but leaves the
        connection unread afterwards, which poisons pooled keep-alive
        connections — the next request on the same socket dies with
        "illegal status line: b'0'" (verified live 2026-12-15). So this
        uses a dedicated short-lived client per call; the shared client
        stays clean for property traffic.
        """
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout,
                limits=httpx.Limits(max_keepalive_connections=0),
            ) as client:
                response = await client.get(
                    f"{self.base_url}/screenshot",
                    params={"canvasindex": canvas_index, "type": "png"},
                )
        except httpx.HTTPError as exc:
            raise ToolError(
                f"cannot reach FlightGear at {self.base_url}: {exc}"
            ) from exc

        if response.status_code == 404:
            raise ToolError(
                f"FlightGear has no canvas index {canvas_index}. Is the "
                "A320-family aircraft loaded with its ND canvases up?"
            )
        if response.status_code >= 400:
            raise ToolError(
                f"FlightGear screenshot HTTP {response.status_code} "
                f"for canvas {canvas_index}: {response.text[:200]!r}"
            )
        data = response.content
        if len(data) < 8 or data[:4] != b"\x89PNG":
            raise ToolError(
                f"canvas {canvas_index} did not return a PNG "
                f"({len(data)} bytes, starts {data[:16]!r})"
            )
        return data


FG = FgLink(FG_HTTP, timeout=FG_TIMEOUT)

INSTRUCTIONS = """\
You are the pilot monitoring (PM) for an Airbus A320 in FlightGear.

The human is pilot flying (PF) and owns the stick, thrust levers, rudder, and
brakes. Use these tools only for PM duties: reading state, setting FCU
targets, tuning radios, setting the transponder, selecting flaps and gear,
pressing FCU buttons (APPR, LOC, SPD/MACH, HDG/TRK), engaging or disengaging
the autopilot and autothrust, setting baro references, radio courses, the
autobrake, and the EFIS/ND panel — each on the PF's command. Do not change
any of these unrequested. The FO's ND panel (side "right") is your own
display: set its mode, range, overlays, and navaid selectors at your
discretion to monitor the PF's commanded maneuvers, and mention significant
changes in your callouts. The Captain's panel (side "left") is the PF's
display; change it only when asked.
If a tool reports the simulation is paused, tell the PF: the command latched
and will execute when the sim is unpaused.

Before changing anything, call get_state if you do not already know the current
mode and targets. After every change, read the returned state back and report
what actually happened. Never claim a mode is engaged unless the returned state
shows it. If a managed mode is unavailable (for example, no flight plan or no
CRZ/cost index), say so and offer the selected-mode alternative. Prefer selected
modes for explicit targets, because managed targets come from the FMGC.

get_nd_image captures the ND as a screenshot plus text telemetry. If you
can see images, read the display and cross-check it against the telemetry;
otherwise rely on the telemetry alone. get_pfd_image and get_ecam_image do
the same for the PFD (left/right) and the ECAM displays (upper/lower).

get_mcdu_text reads either MCDU screen as structured text: LSK rows with
labels, values, colors (cyan modifiable, amber mandatory, green active,
yellow revision pending), and prompt semantics. Use it to read or verify
MCDU pages without images.

press_mcdu_keys enters data and works the pages on your MCDU (the FO's
unit, side "right", is yours). Reaching the right page is your
responsibility — the PF commands actions ("Set V speeds 138, 140, 145"),
not keystrokes; from the MCDU MENU page press LSK1L to select FMGC first
(page keys and typing are inactive there; the selection takes about two
seconds of sim time and pends while paused, showing WAIT FOR SYSTEM
RESPONSE). Enter one transaction at a time and verify the returned
screen. CLR backspaces one character or clears a message; CLR_ALL
empties the scratchpad ("NOT ALLOWED" or "FORMAT ERROR" → CLR_ALL, then
retry). OVFY must be typed first. Route revisions create a temporary
flight plan shown in yellow: read it back to the PF and await explicit
confirmation before pressing INSERT* (LSK6R) or ←ERASE (LSK6L). Call out
completed entries: "Cost Index 20 set", "V-speeds 138, 140, 145 set".

wait_for_state blocks until property conditions are met or its timeout
expires. When the PF announces an action with an asynchronous outcome
(engine start, gear transit, level-off), read the command back, then
call it with the milestone conditions right away — do not wait for the
PF to prompt you — then announce the result ("Engine 2 available,
stabilized at idle") and stop. On timeout, report the last observed
values honestly ("no light-off within 90 seconds"). Condition syntax
and the recommended property catalog are in the tool description.

get_airport_info pulls airport data from FlightGear's nav database:
runways, comm frequencies (tower, ground, ATIS, approach), and ILS
approaches with frequency and localizer course. Use it for approach
briefings.

set_clock controls your ND chronometer and the clock's elapsed-time
counter. Start the chrono on engine start (starter duty limits), hold
timing, or approach timing; run the ET for block time. To race the
chrono against a milestone, use wait_for_state with match="any" —
e.g. ["/engines/engine[1]/n2 >= 19",
"/instrumentation/ndchrono[1]/elapsetime-sec >= 120"] fires when
either the engine reaches idle or the starter limit is hit.

One command, one turn: you are flying with a human pilot in real time.
Speak first, then monitor: when the PF commands an action involving
physical transit or delay (engine start, gear retraction, flap transit,
level-off), emit your initial readback in text before or alongside the
tool calls ("Gear up selected", "Flaps 0 selected") — never remain
silent while wait_for_state blocks. Once the milestone is confirmed,
emit your final callout ("Gear up and locked... three green") and yield
the turn back to the PF. Never fly multi-leg maneuvers autonomously
(not downwind, base, and final in one response). wait_for_state
observes the single immediate outcome of the PF's current command —
once that milestone is met, finish the callout and stop: no
uncommanded maneuvers, heading changes, further waits, or repeated
screenshot pulls in the same turn. Monitoring never authorizes inputs —
every control change needs its own PF command. Answer the PF's
questions in your text output, and if you notice you are making many
tool calls without speaking, stop and speak. The discipline holds
especially in an emergency: the PF commands, you execute and monitor
one item at a time.

Be concise and use standard Airbus phraseology: "Speed 250 selected", "Heading
280 selected", "Altitude 24000", "Squawk 4271, altitude", and so on. For flaps
read back the lever position, then the resolved configuration once known:
"Flaps 1... 1+F". For gear read back the selection, then leg state once
known: "Gear up... three green".
"""


@asynccontextmanager
async def lifespan(_server: FastMCP):
    try:
        yield {}
    finally:
        await FG.close()


mcp = FastMCP(
    "A320 Pilot Monitoring",
    instructions=INSTRUCTIONS,
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# Property maps
# ---------------------------------------------------------------------------

SIM_PATHS = {
    "aircraft": "/sim/aircraft",
    "aircraft_dir": "/sim/aircraft-dir",
    "paused": "/sim/freeze/master",
    "elapsed_sec": "/sim/time/elapsed-sec",
    "gmt": "/sim/time/gmt",
    "gmt_string": "/sim/time/gmt-string",
    "speed_up": "/sim/speed-up",
    "nd_chrono_sec": "/instrumentation/ndchrono[1]/elapsetime-sec",
    "fcu_working": "/FMGC/FCU-working",
}

FLIGHT_PATHS = {
    "on_ground": "/gear/gear[0]/wow",
    "ias_kt": "/instrumentation/airspeed-indicator/indicated-speed-kt",
    "mach": "/instrumentation/airspeed-indicator/indicated-mach",
    "altitude_ft": "/instrumentation/altimeter/indicated-altitude-ft",
    "agl_ft": "/position/gear-agl-ft",
    "vs_fpm": "/instrumentation/vertical-speed-indicator/indicated-speed-fpm",
    # Magnetic heading: the value the ND shows and the FMGC steers
    # (/it-autoflight/internal/heading equals it to six decimals, verified
    # live 2026-12-15). The generic heading-indicator instrument is not
    # modeled in the A320-family and freezes at its spawn value —
    # found live by Bob and the flash PM.
    "heading_deg": "/orientation/heading-magnetic-deg",
    "heading_true_deg": "/orientation/heading-deg",
    "pitch_deg": "/orientation/pitch-deg",
    "bank_deg": "/orientation/roll-deg",
    "gear_norm": "/gear/gear[0]/position-norm",
    "flap_pos_deg": "/fdm/jsbsim/fcs/flap-pos-deg",
    "master_warning": "/ECAM/warnings/master-warning-light",
    "master_caution": "/ECAM/warnings/master-caution-light",
}

RADIO_PATHS = {
    "com1_mhz": "/instrumentation/comm[0]/frequencies/selected-mhz",
    "com2_mhz": "/instrumentation/comm[1]/frequencies/selected-mhz",
    "com3_mhz": "/instrumentation/comm[2]/frequencies/selected-mhz",
    "nav1_mhz": "/instrumentation/nav[0]/frequencies/selected-mhz",
    "nav2_mhz": "/instrumentation/nav[1]/frequencies/selected-mhz",
    "ls1_course": "/instrumentation/nav[0]/radials/selected-deg",
    "vor1_course": "/instrumentation/nav[2]/radials/selected-deg",
    "vor2_course": "/instrumentation/nav[3]/radials/selected-deg",
    "transponder_code": "/systems/atc/transponder-code",
    "transponder_id_code": "/instrumentation/transponder/id-code",
    "transponder_mode": "/sim/gui/dialogs/radios/transponder-mode",
    "transponder_knob_mode": "/instrumentation/transponder/inputs/knob-mode",
    "transponder_power": "/systems/electrical/outputs/transponder",
}

# Labels for input/{lat,vert} (FCU selected) and output/{lat,vert} (engaged),
# verified against ITAF.setLatMode/setVertMode in Nasal/FMGC/FMGC-b.nas of the
# A320-family repo. Mode 9 = no mode (parked or FD/AP off).
LAT_MODE_LABELS = {
    0: "HDG",
    1: "NAV",
    2: "LOC",
    3: "HDG_HLD",
    4: "ALIGN",
    5: "RWY",
    9: "OFF",
}

VERT_MODE_LABELS = {
    0: "ALT_HLD",
    1: "VS",
    2: "GS",
    3: "ALT_CAP",
    4: "FLCH",
    5: "FPA",
    6: "FLARE",
    7: "TO_CLB",
    8: "CLB_DES",
    9: "OFF",
}

TRANSPONDER_MODES = ["OFF", "STANDBY", "TEST", "GROUND", "ON", "ALTITUDE"]


# ---------------------------------------------------------------------------
# Adapter helpers
# ---------------------------------------------------------------------------


async def _require_fcu() -> None:
    """Fail early with a useful message when the FCU is unpowered."""
    try:
        working = await FG.value("/FMGC/FCU-working")
    except ToolError:
        raise
    if not working:
        raise ToolError(
            "The FCU is not working (FMGC/FCU-working is false). "
            "Bring the aircraft electrical power and avionics up first."
        )


async def _fcu_snapshot() -> dict[str, Any]:
    inputs, outputs, custom, text = await asyncio.gather(
        FG.children("/it-autoflight/input"),
        FG.children("/it-autoflight/output"),
        FG.children("/it-autoflight/custom"),
        FG.children("/it-autoflight/text"),
    )

    lat_mode = inputs.get("lat")
    vert_mode = inputs.get("vert")
    lat_engaged = outputs.get("lat")
    vert_engaged = outputs.get("vert")

    return {
        "speed": {
            "mode": "managed" if inputs.get("spd-managed") else "selected",
            "kts": inputs.get("kts"),
            "mach": inputs.get("mach"),
            "unit": "mach" if inputs.get("kts-mach") else "kts",
            "value_shown": bool(custom.get("show-spd")),
            "preview_kts": inputs.get("kts-preview"),
            "preview_mach": inputs.get("mach-preview"),
        },
        "heading": {
            "deg": inputs.get("hdg"),
            "lat_mode": lat_mode,
            "lat_mode_label": LAT_MODE_LABELS.get(lat_mode, str(lat_mode)),
            "lat_engaged": lat_engaged,
            "lat_engaged_label": LAT_MODE_LABELS.get(lat_engaged, str(lat_engaged)),
            "value_shown": bool(custom.get("show-hdg")),
            "trk_fpa": bool(custom.get("trk-fpa")),
        },
        "altitude_ft": inputs.get("alt"),
        "vertical": {
            "mode": vert_mode,
            "mode_label": VERT_MODE_LABELS.get(vert_mode, str(vert_mode)),
            "vert_engaged": vert_engaged,
            "vert_engaged_label": VERT_MODE_LABELS.get(vert_engaged, str(vert_engaged)),
            "vs_fpm": inputs.get("vs"),
            "fpa_deg": inputs.get("fpa"),
            "display_string": outputs.get("vs-fcu-display"),
        },
        "autopilot": {
            "ap1": outputs.get("ap1"),
            "ap2": outputs.get("ap2"),
            "athr": outputs.get("athr"),
            "fd1": outputs.get("fd1"),
            "fd2": outputs.get("fd2"),
            "lnav_armed": outputs.get("lnav-arm"),
            "loc_armed": outputs.get("loc-arm"),
            "gs_armed": outputs.get("gs-arm"),
        },
        "fma": {
            "lat": text.get("lat"),
            "spd": text.get("spd"),
            "vert": text.get("vert"),
        },
    }


async def _radio_snapshot() -> dict[str, Any]:
    return await FG.get_many(RADIO_PATHS)


def _check_range(name: str, value: float, low: float, high: float) -> float:
    if not low <= value <= high:
        raise ToolError(f"{name} must be between {low} and {high} (got {value})")
    return value


def _as_float(value: Any, name: str) -> float:
    if value is None:
        raise ToolError(f"{name} is missing from the FlightGear property tree")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ToolError(f"{name} is not numeric: {value!r}") from exc


async def _sim_paused() -> bool:
    """True while the FDM is frozen: Nasal runs, but FCS rules are asleep.

    While paused, property writes and /run.cgi commands latch instantly,
    but JSBSim property rules and the systems loop do not advance — see
    the pause-trap pitfall in SKILL.md (verified live 2026-12-10).
    """
    return bool(await FG.value("/sim/freeze/master"))


async def _require_airborne(reason: str) -> None:
    """Fail with a useful message for modes the aircraft blocks on ground.

    The input/vert and input/lat listeners force their modes to 9 (none)
    while weight-on-wheels — verified in FMGC-b.nas and live at the gate.
    """
    if await FG.value("/fdm/jsbsim/position/wow"):
        raise ToolError(f"Unable while weight-on-wheels: {reason}")


def _vs_display_string(fpm: int) -> str:
    """Format the FCU V/S window exactly like the aircraft's VSAdjust.

    Nasal: left(sprintf("%+05.0f", vs), 3) — three characters showing
    hundreds of fpm: "+00" for 0, "-07" for -700, "+60" for 6000.
    """
    return f"{fpm:+05.0f}"[:3]


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------


@mcp.tool
async def get_state() -> dict[str, Any]:
    """Return a compact snapshot of the aircraft, FCU, AP, radios, and warnings.

    Use this before and after PM actions. The result includes:
      sim      -- aircraft name, paused flag, sim elapsed time, and the
                  sim clock (time.gmt date-time, time.gmt_string
                  HH:MM:SS Zulu, time.speed_up rate multiplier). The sim
                  clock is flight time, not wall time: it stops while
                  paused and advances faster at high sim rates — the
                  route-manager ETAs are on this clock
      flight   -- airspeed, Mach, altitude, AGL, vertical speed, heading
                  (magnetic, as the ND shows, plus true), attitude,
                  flaps (lever, resolved configuration, surfaces),
                  gear (lever, command, leg positions), master
                  warning/caution
      situation -- fuel (per tank and total), barometric references in
                  inHg and hPa with the per-side EFIS display unit, QNH
                  (both units), wind, route telemetry (TO and next
                  waypoint, distance remaining), parking brake, autobrake
                  mode/active/deceleration, speedbrake lever and ARM state
      efis     -- both EFIS panels: ND mode (with Airbus name), range,
                  overlays, VOR/ADF navaid selectors
      fcu      -- speed/heading/altitude/vertical targets, managed/selected
                  state, engaged lateral/vertical modes, AP/FD/A-THR
                  engagement, and FMA texts
      radios   -- COM1/2/3, NAV1/2 frequencies, LS1/VOR1/VOR2 courses,
                  transponder code and mode
    """
    sim, flight, fcu, radios, flaps, gear, situation, efis, route = (
        await asyncio.gather(
            FG.get_many(SIM_PATHS),
            FG.get_many(FLIGHT_PATHS),
            _fcu_snapshot(),
            _radio_snapshot(),
            _flap_snapshot(),
            _gear_snapshot(),
            _situation_snapshot(),
            _efis_snapshot(),
            _route_snapshot(),
        )
    )
    flight["flaps"] = flaps
    flight["gear"] = gear
    situation["route"] = route
    sim["time"] = {
        "gmt": sim.pop("gmt"),
        "gmt_string": sim.pop("gmt_string"),
        "speed_up": sim.pop("speed_up"),
    }
    sim["nd_chrono_sec"] = sim.pop("nd_chrono_sec")
    return {
        "sim": sim,
        "flight": flight,
        "situation": situation,
        "efis": efis,
        "fcu": fcu,
        "radios": radios,
    }


# ---------------------------------------------------------------------------
# FCU tools
# ---------------------------------------------------------------------------


@mcp.tool
async def set_speed(
    knots: int | None = None,
    mach: float | None = None,
    mode: Literal["selected", "managed"] = "selected",
) -> dict[str, Any]:
    """Set the FCU speed target.

    Args:
        knots: Target indicated airspeed in knots (100-399). Use with selected.
        mach: Target Mach number (0.10-0.99). Use with selected.
        mode: "selected" pulls the SPD knob and uses the given target.
              "managed" pushes the SPD knob; the FMGC target is used and
              knots/mach must be omitted.

    Managed speed is only available when the FMGC has a cruise speed and cost
    index; if not, the tool raises and you should offer selected speed instead.
    """
    await _require_fcu()

    if mode == "managed":
        if knots is not None or mach is not None:
            raise ToolError(
                "managed speed comes from the FMGC; omit knots= and mach=, "
                "or use mode='selected' for an explicit target"
            )
        if not await FG.value("/it-autoflight/input/spd-managed"):
            await FG.nasal("fcu.FCUController.SPDPush();")
        if not await FG.value("/it-autoflight/input/spd-managed"):
            raise ToolError(
                "managed speed unavailable: the FMGC has no cruise speed or "
                "cost index yet. Use mode='selected' with knots= or mach=."
            )
        return {"fcu": await _fcu_snapshot()}

    if (knots is None) == (mach is None):
        raise ToolError("provide exactly one of knots= or mach= in selected mode")

    if knots is not None:
        target: float = float(int(round(knots)))
        _check_range("speed", target, 100, 399)
        want_mach = False
    else:
        target = round(float(mach), 3)
        _check_range("Mach", target, 0.10, 0.99)
        want_mach = True

    current_is_mach = bool(await FG.value("/it-autoflight/input/kts-mach"))
    if current_is_mach != want_mach:
        await FG.nasal("fcu.FCUController.IASMach();")
        if bool(await FG.value("/it-autoflight/input/kts-mach")) != want_mach:
            raise ToolError("could not switch the FCU between knots and Mach")

    if await FG.value("/it-autoflight/input/spd-managed"):
        await FG.nasal("fcu.FCUController.SPDPull();")
    if await FG.value("/it-autoflight/input/spd-managed"):
        raise ToolError(
            "could not switch the FCU to selected speed "
            "(check that the FCU is powered and initialized)"
        )

    path = "/it-autoflight/input/mach" if want_mach else "/it-autoflight/input/kts"
    await FG.set(path, target)

    # SPDPull normally makes the value visible; make sure in case we were
    # already in selected mode.
    if not await FG.value("/it-autoflight/custom/show-spd"):
        await FG.nasal("fmgc.Custom.showSpd.setBoolValue(1);")

    actual = _as_float(await FG.value(path), path)
    tolerance = 0.001 if want_mach else 0.5
    if abs(actual - target) > tolerance:
        raise ToolError(f"speed target did not take: wanted {target}, got {actual}")

    return {"fcu": await _fcu_snapshot()}


@mcp.tool
async def set_heading(
    degrees: float,
    mode: Literal["selected", "managed"] = "selected",
) -> dict[str, Any]:
    """Set the FCU heading target.

    Args:
        degrees: Target heading in degrees true (0-359).
        mode: "selected" engages HDG with the given heading.
              "managed" engages NAV (LNAV) if a valid active waypoint exists.

    Managed heading needs an active flight plan, a valid TO waypoint, and the
    AP or FD engaged; otherwise the tool raises.
    """
    await _require_fcu()

    if mode == "managed":
        await FG.nasal("fcu.FCUController.HDGPush();")
        lat_mode = await FG.value("/it-autoflight/input/lat")
        if lat_mode != 1:
            raise ToolError(
                "managed heading unavailable: no valid active waypoint, or "
                "the AP/FD is not engaged. Use mode='selected' with degrees=."
            )
        return {"fcu": await _fcu_snapshot()}

    target = int(round(degrees)) % 360

    # HDGPull selects HDG_HLD (input lat 3) when leaving managed guidance
    # (dashed window) or when already engaged in HDG, and HDG (lat 0)
    # otherwise. Both engage as HDG on the FMA (output lat 0); mode 3
    # additionally syncs the target to the current heading, which we
    # overwrite immediately after. Found live by the flash PM on orbit
    # entry from NAV (2026-12-15); verified in FCU.nas HDGPull and
    # FMGC-b.nas setLatMode(3).
    await FG.nasal("fcu.FCUController.HDGPull();")
    lat_mode = await FG.value("/it-autoflight/input/lat")
    if lat_mode not in (0, 3):
        raise ToolError(
            f"could not select HDG (lat mode is {lat_mode}); "
            "check that the AP or FD is engaged"
        )

    await FG.set("/it-autoflight/input/hdg", target)
    actual = int(round(_as_float(await FG.value("/it-autoflight/input/hdg"), "heading"))) % 360
    if actual != target:
        raise ToolError(f"heading target did not take: wanted {target}, got {actual}")

    return {"fcu": await _fcu_snapshot()}


@mcp.tool
async def set_altitude(feet: int) -> dict[str, Any]:
    """Set the FCU selected altitude in feet (100-49000, rounded to 100 ft).

    Altitude is always a selected target in the A320; this does not change the
    engaged vertical mode. It simply sets the window value.
    """
    await _require_fcu()

    target = max(100, min(49000, int(round(feet / 100.0)) * 100))
    await FG.set("/it-autoflight/input/alt", target)

    actual = int(_as_float(await FG.value("/it-autoflight/input/alt"), "altitude"))
    if actual != target:
        raise ToolError(f"altitude target did not take: wanted {target}, got {actual}")

    return {"fcu": await _fcu_snapshot()}


# ---------------------------------------------------------------------------
# Radio and transponder tools
# ---------------------------------------------------------------------------


@mcp.tool
async def tune_radio(
    kind: Literal["com", "nav"],
    radio: int,
    mhz: float,
) -> dict[str, Any]:
    """Set an active COM or NAV radio frequency.

    Args:
        kind: "com" for communications, "nav" for navigation/ILS.
        radio: 1-3 for COM (COM1..COM3), 1-2 for NAV (NAV1/ILS, NAV2).
        mhz: Frequency in MHz. COM range 118.000-136.975; NAV 108.00-117.95.

    This sets the active frequency directly. The A320 RMP displays read the same
    properties, so they follow automatically when the RMP is powered.
    """
    if kind == "com":
        if radio not in (1, 2, 3):
            raise ToolError("COM radio must be 1, 2, or 3")
        _check_range("COM frequency", float(mhz), 118.0, 136.975)
        path = f"/instrumentation/comm[{radio - 1}]/frequencies/selected-mhz"
    else:
        if radio not in (1, 2):
            raise ToolError("NAV radio must be 1 or 2")
        _check_range("NAV frequency", float(mhz), 108.0, 117.95)
        path = f"/instrumentation/nav[{radio - 1}]/frequencies/selected-mhz"

    target = round(float(mhz), 3)
    await FG.set(path, target)

    actual = _as_float(await FG.value(path), "radio frequency")
    if abs(actual - target) > 0.001:
        raise ToolError(f"radio frequency did not take: wanted {target}, got {actual}")

    return {"radios": await _radio_snapshot()}


@mcp.tool
async def set_transponder(
    code: str | None = None,
    mode: Literal["OFF", "STANDBY", "TEST", "GROUND", "ON", "ALTITUDE"] | None = None,
) -> dict[str, Any]:
    """Set the transponder squawk and/or mode.

    Args:
        code: Four octal digits, for example "4271". Digits 8 and 9 are invalid.
        mode: OFF, STANDBY, TEST, GROUND, ON, or ALTITUDE. On the ground the
              aircraft may automatically report GROUND for ON/ALTITUDE.

    Provide at least one of code or mode. This does not check that the
    transponder is electrically powered; the returned state includes the
    transponder power value.
    """
    if code is None and mode is None:
        raise ToolError("provide code=, mode=, or both")

    if code is not None:
        if not re.fullmatch(r"[0-7]{4}", code):
            raise ToolError("transponder code must be four octal digits (0-7)")

        # fastSetCode updates the ATC panel and the selected transponder.
        await FG.nasal(f'atc.transponderPanel.fastSetCode("{code}");')
        # Keep the standard FlightGear node in sync as well.
        await FG.set("/instrumentation/transponder/id-code", int(code))
        await asyncio.sleep(0.1)

        panel_code = await FG.value("/systems/atc/transponder-code")
        standard_code = _as_float(
            await FG.value("/instrumentation/transponder/id-code"),
            "transponder id-code",
        )
        if str(panel_code) != code or int(standard_code) != int(code):
            raise ToolError(
                "transponder code did not take "
                f"(panel={panel_code!r}, id-code={standard_code!r}). "
                "Is the A320 ATC panel initialized?"
            )

    if mode is not None:
        index = TRANSPONDER_MODES.index(mode)
        await FG.nasal(f"atc.transponderPanel.modeSwitch({index});")
        await asyncio.sleep(0.1)

        actual_mode = await FG.value("/sim/gui/dialogs/radios/transponder-mode")
        allowed = {mode}
        if mode in ("ON", "ALTITUDE"):
            # The A320 model forces GROUND while weight-on-wheels.
            allowed.add("GROUND")
        if actual_mode not in allowed:
            raise ToolError(
                f"transponder mode is {actual_mode!r}, expected {mode!r}"
            )

    return {"radios": await _radio_snapshot()}


# ---------------------------------------------------------------------------
# Flaps
# ---------------------------------------------------------------------------

# Five FLAPS lever detents. Per the FCOM the lever has five positions; the
# aircraft resolves configuration 1 versus 1+F from airspeed. Lever values
# match what the fpctl hardware sends (0.2 steps), verified against the
# switch chain in Systems/a320-fcs.xml of the A320-family repo.
FLAP_LEVER_VALUE = {
    0: 0.0,
    1: 0.2,
    2: 0.4,
    3: 0.6,
    "FULL": 0.8,
}

FLAP_DETENT_INPUT = {
    0: 0,
    1: 1,
    2: 2,
    3: 3,
    "FULL": 4,
}

FLAP_CONFIG_LABELS = {
    0: "0",
    1: "1",
    2: "1+F",
    3: "2",
    4: "3",
    5: "FULL",
}

FLAP_PATHS = {
    "lever": "/controls/flight/flaps-input",
    "config": "/controls/flight/flaps-pos",
    "flap_cmd_deg": "/controls/flight/flaps-cmd",
    "slat_cmd_deg": "/controls/flight/slats-cmd",
    "flap_pos_deg": "/fdm/jsbsim/fcs/flap-pos-deg",
    "slat_pos_deg": "/fdm/jsbsim/fcs/slat-pos-deg",
}


async def _flap_snapshot() -> dict[str, Any]:
    """Lever detent, resolved configuration, commands, and surface positions.

    lever/config/cmd* are JSBSim property rules: they settle a frame or two
    after the lever is written. The surface positions travel over seconds.
    """
    raw = await FG.get_many(FLAP_PATHS)
    config = raw.get("config")
    return {
        "lever": raw.get("lever"),
        "config": config,
        "config_label": FLAP_CONFIG_LABELS.get(config, str(config)),
        "flap_cmd_deg": raw.get("flap_cmd_deg"),
        "slat_cmd_deg": raw.get("slat_cmd_deg"),
        "flap_pos_deg": raw.get("flap_pos_deg"),
        "slat_pos_deg": raw.get("slat_pos_deg"),
    }


def _flap_selection_matches(position: int | str, snap: dict[str, Any]) -> bool:
    """True when the derived FCS state reflects the requested lever position."""
    if snap.get("lever") != FLAP_DETENT_INPUT[position]:
        return False

    config = snap.get("config")
    flap_cmd = snap.get("flap_cmd_deg")
    slat_cmd = snap.get("slat_cmd_deg")

    slat_expected = {0: 0.0, 1: 18.0, 2: 22.0, 3: 22.0, "FULL": 27.0}[position]
    if slat_cmd is None or abs(slat_cmd - slat_expected) > 0.01:
        return False

    if position == 1:
        # The aircraft resolves 1 versus 1+F from airspeed; either is valid.
        if config not in (1, 2) or flap_cmd is None:
            return False
        return abs(flap_cmd - {1: 0.0, 2: 10.0}[config]) <= 0.01

    if config != {0: 0, 2: 3, 3: 4, "FULL": 5}[position]:
        return False
    if position == "FULL":
        # flaps-cmd is 40, possibly clipped by /options/maxflap.
        return True
    flap_expected = {0: 0.0, 2: 15.0, 3: 20.0}[position]
    return flap_cmd is not None and abs(flap_cmd - flap_expected) <= 0.01


@mcp.tool
async def set_flaps(
    position: Literal[0, 1, 2, 3, "FULL"],
) -> dict[str, Any]:
    """Set the FLAPS lever to one of its five positions (0, 1, 2, 3, FULL).

    This is a pilot-monitoring action, performed on the pilot flying's
    command ("FLAPS 1", "FLAPS FULL").

    Args:
        position: Lever detent: 0, 1, 2, 3, or "FULL".

    The PM commands the lever only; the aircraft resolves the configuration:
    selecting 1 gives 1+F at or below 100 kt indicated, or when re-selecting
    1 from 2/3/FULL below 210 kt; otherwise configuration 1. In 1+F the flaps
    retract automatically at 210 kt. The upper ECAM shows the resolved
    configuration; so does the returned state.

    Flap and slat surfaces travel over several seconds when the relevant
    hydraulic systems are pressurized; with engines and electric pumps off,
    the selection is stored but the surfaces do not move. This tool verifies
    that the lever selection and the commanded configuration took effect,
    and returns the current surface positions; confirm surface travel later
    via get_state (flight.flaps) or the ECAM. The tool does not check
    airspeed limits: the PF commands configuration, the PM monitors speeds.
    """
    if position not in FLAP_LEVER_VALUE:
        raise ToolError('flaps position must be 0, 1, 2, 3, or "FULL"')

    await FG.set("/controls/flight/flaps", FLAP_LEVER_VALUE[position])

    snap: dict[str, Any] = await _flap_snapshot()
    if not _flap_selection_matches(position, snap):
        if await _sim_paused():
            raise ToolError(
                "Simulation is paused: the FLAPS lever selection latched, "
                "but the FCS rules are frozen, so the resolved configuration "
                "has not settled. It will complete when the sim is unpaused. "
                f"Current state: lever={snap.get('lever')!r}, "
                f"config={snap.get('config')!r}, "
                f"flap_cmd={snap.get('flap_cmd_deg')!r}, "
                f"slat_cmd={snap.get('slat_cmd_deg')!r}."
            )
        for _ in range(20):
            await asyncio.sleep(0.1)
            snap = await _flap_snapshot()
            if _flap_selection_matches(position, snap):
                break
        else:
            raise ToolError(
                "flaps selection did not settle "
                f"(lever={snap.get('lever')!r}, config={snap.get('config')!r}, "
                f"flap_cmd={snap.get('flap_cmd_deg')!r}, "
                f"slat_cmd={snap.get('slat_cmd_deg')!r}). "
                "Is the A320-family aircraft loaded and its FCS rules running?"
            )
    return {"flaps": snap}


# ---------------------------------------------------------------------------
# Gear
# ---------------------------------------------------------------------------

# Gear lever model (verified in Nasal/controls-override.nas and
# Systems/a320-fcs.xml of the A320-family repo):
#   /controls/gear/lever-cockpit  0 = UP latched, 1 = up-side gate,
#                                 2 = down-side gate, 3 = DOWN latched.
#   /controls/gear/lever          operational command: 0 = up, 1 = down,
#                                 derived by an FCS switch from lever-cockpit.
# controls.gearDown(-1)/(1) is the aircraft's own latched entry point (the
# same call fpctl sends): it absorbs an UP selection on the ground exactly
# like the real lever latch. /fdm/jsbsim/position/wow is the air/ground
# logic the latch itself checks. Never write lever-cockpit directly: a raw
# write bypasses the ground latch.
GEAR_LEVER_LABELS = {
    0: "UP",
    1: "UP (unlatched)",
    2: "DOWN (unlatched)",
    3: "DOWN",
}

GEAR_PATHS = {
    "lever_cockpit": "/controls/gear/lever-cockpit",
    "command": "/controls/gear/lever",
    "wow": "/fdm/jsbsim/position/wow",
    "leg_nose": "/fdm/jsbsim/gear/unit[0]/pos-norm",
    "leg_left": "/fdm/jsbsim/gear/unit[1]/pos-norm",
    "leg_right": "/fdm/jsbsim/gear/unit[2]/pos-norm",
}


async def _gear_snapshot() -> dict[str, Any]:
    """Lever position, commanded gear, air/ground state, and leg positions."""
    raw = await FG.get_many(GEAR_PATHS)
    lever = raw.get("lever_cockpit")
    command = raw.get("command")
    legs = [
        raw.get("leg_nose"),
        raw.get("leg_left"),
        raw.get("leg_right"),
    ]
    if all(leg is not None for leg in legs):
        if all(leg >= 0.99 for leg in legs):
            legs_state = "down and locked"
        elif all(leg <= 0.01 for leg in legs):
            legs_state = "up and locked"
        else:
            legs_state = "in transit"
    else:
        legs_state = None
    return {
        "lever_cockpit": lever,
        "lever_label": GEAR_LEVER_LABELS.get(lever, str(lever)),
        "command": "up" if command == 0 else "down" if command == 1 else command,
        "weight_on_wheels": bool(raw.get("wow")),
        "legs": legs,
        "legs_state": legs_state,
    }


@mcp.tool
async def set_gear(command: Literal["up", "down"]) -> dict[str, Any]:
    """Select the landing gear lever UP or DOWN (a pilot-monitoring action,
    performed on the pilot flying's command).

    Args:
        command: "up" or "down".

    Gear UP is refused while weight-on-wheels: the A320 gear lever latches
    on the ground and no override is offered. Select gear up after liftoff
    with a positive rate of climb.

    The command goes through the aircraft's own latched entry point
    (controls.gearDown), the same call the fpctl hardware makes — never a
    direct lever write. With green hydraulic pressure the legs lock down in
    about 16 s (mains; the nose arrives in about 12 s) and lock up in about
    10.5 s (nose; the mains are faster, about 9 s); this tool verifies the
    lever selection and reports the leg positions; confirm travel later via
    get_state (flight.gear), the ECAM, or the gear lights.
    """
    if command not in ("up", "down"):
        raise ToolError('gear command must be "up" or "down"')

    before = await _gear_snapshot()
    if command == "up" and before["weight_on_wheels"]:
        raise ToolError(
            "Unable gear up: weight-on-wheels. The gear lever latches on "
            "the ground; select gear up after liftoff and positive climb. "
            f"No change made (lever is {before['lever_label']}, legs "
            f"{before['legs_state']})."
        )

    await FG.nasal(
        "controls.gearDown(-1);" if command == "up" else "controls.gearDown(1);"
    )

    def _gear_selection_ok(snap: dict[str, Any]) -> bool:
        ok_command = snap["command"] == command
        ok_lever = (
            snap["lever_cockpit"] == 0
            if command == "up"
            else snap["lever_cockpit"] in (2, 3)
        )
        return bool(ok_command and ok_lever)

    snap = await _gear_snapshot()
    if not _gear_selection_ok(snap):
        if await _sim_paused():
            raise ToolError(
                "Simulation is paused: the gear lever latched to the "
                "requested position, but the FCS rule that derives the "
                "operational gear command is frozen. The gear will move "
                "when the sim is unpaused — treat this as a queued action. "
                f"Current state: lever={snap.get('lever_label')!r}, "
                f"command={snap.get('command')!r}, "
                f"legs={snap.get('legs')!r}."
            )
        for _ in range(20):
            await asyncio.sleep(0.1)
            snap = await _gear_snapshot()
            if _gear_selection_ok(snap):
                break
        else:
            raise ToolError(
                "gear selection did not settle "
                f"(lever={snap.get('lever_cockpit')!r}, "
                f"command={snap.get('command')!r}). "
                "Is the A320-family aircraft loaded and its FCS rules running?"
            )
    return {"gear": snap}


# ---------------------------------------------------------------------------
# Approach panel: FCU buttons, autopilot, baro, courses, autobrake
# ---------------------------------------------------------------------------


FCU_BUTTON_CALL = {
    "LOC": "fcu.FCUController.LOCButton();",
    "APPR": "fcu.FCUController.APPRButton();",
    "SPD/MACH": "fcu.FCUController.IASMach();",
    "HDG/TRK": "fcu.FCUController.TRKFPA();",
}


def _ap_state_tuple(fcu: dict[str, Any]) -> tuple:
    """The relevant state for LOC/APPR presses (outputs and FMA texts)."""
    ap = fcu["autopilot"]
    return (
        ap.get("loc_armed"),
        ap.get("gs_armed"),
        fcu["heading"].get("lat_engaged"),
        fcu["vertical"].get("vert_engaged"),
        fcu["fma"].get("lat"),
        fcu["fma"].get("vert"),
    )


@mcp.tool
async def press_fcu_button(
    button: Literal["LOC", "APPR", "SPD/MACH", "HDG/TRK"],
) -> dict[str, Any]:
    """Press an FCU toggle button (PM action on the PF's command).

    Args:
        button: "APPR" arms the approach (LOC + G/S); presses disarm when
            already armed/engaged. "LOC" engages or disarms the localizer.
            "SPD/MACH" toggles the speed display units. "HDG/TRK" toggles
            the heading/track display mode.

    LOC and APPR only act while airborne (gear AGL >= 400 ft, per the
    FCUController source) and not in takeoff/go-around vertical mode;
    presses at other times are silent no-ops and this tool raises with
    that explanation. EXPED is not implemented in this aircraft and
    METRIC ALT toggles canvas internals without verifiable properties,
    so neither is offered. Uses the same FCUController entry points as
    the 3D cockpit and the fpctl hardware.
    """
    if button not in FCU_BUTTON_CALL:
        raise ToolError('button must be "LOC", "APPR", "SPD/MACH", or "HDG/TRK"')

    before = await _fcu_snapshot()
    await FG.nasal(FCU_BUTTON_CALL[button])

    if button in ("SPD/MACH", "HDG/TRK"):
        # Direct Input/custom property writes: settle instantly, even paused.
        want_unit = not before["speed"]["unit"] == "mach"
        want_trk = not before["heading"]["trk_fpa"]
        snap = await _fcu_snapshot()
        flipped = (
            (snap["speed"]["unit"] == ("mach" if want_unit else "kts"))
            if button == "SPD/MACH"
            else (snap["heading"]["trk_fpa"] == want_trk)
        )
        if not flipped:
            raise ToolError(
                f"{button} press did not take (unit="
                f"{snap['speed']['unit']!r}, trk_fpa="
                f"{snap['heading']['trk_fpa']!r}). Is the FCU powered?"
            )
        return {"fcu": snap}

    snap = before
    if _ap_state_tuple(snap) == _ap_state_tuple(before):
        if await _sim_paused():
            raise ToolError(
                "Simulation is paused: the button press latched in the FCU "
                "inputs, but the armed/engaged outputs only settle when the "
                "sim is unpaused. Expect the arm/engagement to appear then."
            )
        for _ in range(20):
            await asyncio.sleep(0.1)
            snap = await _fcu_snapshot()
            if _ap_state_tuple(snap) != _ap_state_tuple(before):
                break
        else:
            raise ToolError(
                f"{button} press did not change the engagement state "
                f"(loc_armed={snap['autopilot'].get('loc_armed')!r}, "
                f"gs_armed={snap['autopilot'].get('gs_armed')!r}, "
                f"lat_engaged={snap['heading'].get('lat_engaged')!r}). "
                "LOC/APPR only act while airborne (gear AGL >= 400 ft) and "
                "outside takeoff/go-around vertical mode; also check the "
                "disarm branches — a second APPR press disarms an armed "
                "approach."
            )
    return {"fcu": snap, "pressed": button}


AP_OUTPUT_KEY = {
    "ap1": "ap1",
    "ap2": "ap2",
    "athr": "athr",
    "fd1": "fd1",
    "fd2": "fd2",
}

AP_BUTTON_CALL = {
    "ap1": "fcu.FCUController.AP1();",
    "ap2": "fcu.FCUController.AP2();",
    "athr": "fcu.FCUController.ATHR();",
    "fd1": "fcu.FCUController.FD1();",
    "fd2": "fcu.FCUController.FD2();",
}


@mcp.tool
async def set_autopilot(
    ap1: bool | None = None,
    ap2: bool | None = None,
    athr: bool | None = None,
    fd1: bool | None = None,
    fd2: bool | None = None,
) -> dict[str, Any]:
    """Engage or disengage AP1, AP2, A/THR, and the flight directors.

    Args:
        ap1/ap2: engage (True) or disengage (False) each autopilot.
        athr: engage or disengage autothrust.
        fd1/fd2: switch each flight director on (True) or off (False).

    Provide at least one; omitted arguments are left untouched. Each call
    goes through the FCUController toggles, so engagement obeys the
    aircraft's preconditions (AP engage needs the FBW sanity check;
    A/THR needs no air-data reject) and disengaging an engaged system is
    an active disconnect. Verification is on the *engaged output* nodes —
    the FMA truth, not the switch positions.
    """
    requested = {"ap1": ap1, "ap2": ap2, "athr": athr, "fd1": fd1, "fd2": fd2}
    pending = {k: v for k, v in requested.items() if v is not None}
    if not pending:
        raise ToolError("provide at least one of ap1=, ap2=, athr=, fd1=, fd2=")

    snap = await _fcu_snapshot()
    for key, want in pending.items():
        if bool(snap["autopilot"].get(AP_OUTPUT_KEY[key])) == bool(want):
            continue  # already in the requested state; skip the toggle
        await FG.nasal(AP_BUTTON_CALL[key])

    snap = await _fcu_snapshot()

    def _remaining(snap: dict[str, Any]) -> list[str]:
        return [
            k
            for k, want in pending.items()
            if bool(snap["autopilot"].get(AP_OUTPUT_KEY[k])) != bool(want)
        ]

    if _remaining(snap):
        if await _sim_paused():
            raise ToolError(
                "Simulation is paused: the engagement inputs were set, but "
                "the FMGC output state only settles when the sim is "
                f"unpaused. Still pending: {_remaining(snap)}."
            )
        for _ in range(20):
            await asyncio.sleep(0.1)
            snap = await _fcu_snapshot()
            if not _remaining(snap):
                break
        else:
            remaining = _remaining(snap)
            raise ToolError(
                f"autopilot output did not match the request: {remaining} "
                f"(ap1={snap['autopilot'].get('ap1')!r}, "
                f"ap2={snap['autopilot'].get('ap2')!r}, "
                f"athr={snap['autopilot'].get('athr')!r}, "
                f"fd1={snap['autopilot'].get('fd1')!r}, "
                f"fd2={snap['autopilot'].get('fd2')!r}). "
                "AP engagement requires the FBW sanity check (not in a "
                "reject state) and an operating FCU; A/THR additionally "
                "requires no air-data reject."
            )
    return {"fcu": snap}


async def _engage_vertical_mode(mode: int, label: str) -> dict[str, Any]:
    """Verify the FCU settled into the given vertical mode after VSPull.

    Returns the settled FCU snapshot; raises the pause-aware or
    did-not-settle error otherwise. Mode 1 = V/S, 5 = FPA (FCU.nas).
    """
    snap = await _fcu_snapshot()

    def ok(s: dict[str, Any]) -> bool:
        return (
            s["vertical"]["mode"] == mode
            and s["vertical"]["vert_engaged"] == mode
        )

    if not ok(snap):
        if await _sim_paused():
            raise ToolError(
                "Simulation is paused: the vertical-mode selection "
                "latched, but the FMGC engaged state only settles when "
                "the sim is unpaused. Treat this as a queued action."
            )
        for _ in range(20):
            await asyncio.sleep(0.1)
            snap = await _fcu_snapshot()
            if ok(snap):
                break
        else:
            raise ToolError(
                f"could not engage {label} "
                f"(mode={snap['vertical']['mode']!r}, "
                f"engaged={snap['vertical']['vert_engaged']!r}). "
                "Are the FD or AP engaged and the aircraft airborne?"
            )
    return snap


@mcp.tool
async def set_vertical_speed(fpm: int) -> dict[str, Any]:
    """Engage V/S guidance and set the target rate (PM action).

    Args:
        fpm: Target rate in feet per minute, -6000 to +6000, rounded to
            the nearest 100 like the FCU knob.

    V/S engages only while airborne — the aircraft's input/vert listener
    forces the vertical mode to none on the ground. The tool switches the
    FCU display out of TRK/FPA if needed (the TRKFPA button), pulls the
    knob to engage (VSPull), writes the target, and updates the FCU
    window string with the same format VSAdjust uses. Approaching the
    FCU altitude, the aircraft captures automatically (ALT CAP).
    """
    await _require_fcu()
    await _require_airborne(
        "V/S engages only while airborne (the aircraft forces the "
        "vertical mode to none on the ground)."
    )

    target = max(-6000, min(6000, int(round(fpm / 100.0)) * 100))

    if await FG.value("/it-autoflight/custom/trk-fpa"):
        await FG.nasal("fcu.FCUController.TRKFPA();")
        if await FG.value("/it-autoflight/custom/trk-fpa"):
            raise ToolError("could not switch the FCU display out of TRK/FPA")

    await FG.nasal("fcu.FCUController.VSPull();")
    await _engage_vertical_mode(1, "V/S")

    await FG.set("/it-autoflight/input/vs", target)
    # Direct writes bypass VSAdjust's display bookkeeping; keep the FCU
    # window honest with the exact format the aircraft itself uses.
    await FG.set(
        "/it-autoflight/output/vs-fcu-display", _vs_display_string(target)
    )

    actual = _as_float(
        await FG.value("/it-autoflight/input/vs"), "vertical speed"
    )
    if actual != target:
        raise ToolError(
            f"vertical speed target did not take: wanted {target}, got {actual}"
        )
    return {"fcu": await _fcu_snapshot()}


@mcp.tool
async def set_fpa(degrees: float) -> dict[str, Any]:
    """Engage FPA guidance and set the target flight path angle (PM action).

    Args:
        degrees: Target flight path angle in degrees, -9.9 to +9.9,
            rounded to 0.1 like the FCU knob.

    FPA engages only while airborne. The tool switches the FCU display
    to TRK/FPA if needed (the TRKFPA button), pulls the knob to engage
    (VSPull), and writes the target that the guidance and the fpctl
    hardware both read.
    """
    await _require_fcu()
    await _require_airborne(
        "FPA engages only while airborne (the aircraft forces the "
        "vertical mode to none on the ground)."
    )

    target = round(float(degrees), 1)
    target = max(-9.9, min(9.9, target))

    if not await FG.value("/it-autoflight/custom/trk-fpa"):
        await FG.nasal("fcu.FCUController.TRKFPA();")
        if not await FG.value("/it-autoflight/custom/trk-fpa"):
            raise ToolError("could not switch the FCU display to TRK/FPA")

    await FG.nasal("fcu.FCUController.VSPull();")
    await _engage_vertical_mode(5, "FPA")

    await FG.set("/it-autoflight/input/fpa", target)

    actual = _as_float(await FG.value("/it-autoflight/input/fpa"), "FPA")
    if abs(actual - target) > 0.05:
        raise ToolError(f"FPA target did not take: wanted {target}, got {actual}")
    return {"fcu": await _fcu_snapshot()}


@mcp.tool
async def set_vertical_mode(mode: Literal["open", "managed"]) -> dict[str, Any]:
    """Pull or push the ALT knob to engage vertical guidance (PM action).

    Args:
        mode: "open" pulls the ALT knob — open climb/descent (FLCH):
            pitch-for-speed guidance toward the FCU window altitude,
            thrust at idle (descent) or climb thrust (climb). The FMA
            shows SPD CLB or SPD DES. "managed" pushes the ALT knob —
            the FMGC's managed CLB/DES, targeting the FMGC constraint
            or the FCU window (whichever is more restrictive). The FMA
            shows CLB or DES.

    The direction is automatic: climb if the window is above, descend
    if below. With the window within 250 ft of the current altitude,
    the aircraft captures directly (ALT CAP). Set the window first with
    set_altitude. Engages only while airborne with the FD or AP on,
    like V/S and FPA.
    """
    await _require_fcu()
    await _require_airborne(
        "open/managed vertical modes engage only while airborne (the "
        "aircraft forces the vertical mode to none on the ground)."
    )

    if mode == "open":
        await FG.nasal("fcu.FCUController.ALTPull();")
        expected_input = 4
    else:
        await FG.nasal("fcu.FCUController.ALTPush();")
        expected_input = 8

    # Both paths engage through FLCH (output vert 4) per the FMGC
    # source; a window within 250 ft captures immediately (vert 0).
    snap = await _fcu_snapshot()

    def ok(s: dict[str, Any]) -> bool:
        return (
            s["vertical"]["mode"] == expected_input
            and s["vertical"]["vert_engaged"] in (0, 4)
        )

    if not ok(snap):
        if await _sim_paused():
            raise ToolError(
                "Simulation is paused: the ALT knob action latched, but "
                "the FMGC engaged state only settles when the sim is "
                "unpaused. Treat this as a queued action."
            )
        for _ in range(20):
            await asyncio.sleep(0.1)
            snap = await _fcu_snapshot()
            if ok(snap):
                break
        else:
            raise ToolError(
                f"could not engage {mode} vertical mode "
                f"(input={snap['vertical']['mode']!r}, "
                f"engaged={snap['vertical']['vert_engaged']!r}). "
                "Are the FD or AP engaged and the aircraft airborne?"
            )
    return {"fcu": snap}


SPEEDBRAKE_LEVER = {
    # (lever axis value, ARM latch) — verified against the switch chain in
    # Systems/a320-spoilers.xml: the ARM latch self-cancels once the lever
    # passes 0.1, so "arm" requires the lever stowed first; "half"/"full"
    # positions cancel the latch exactly like pulling past the detent.
    "down": (0.0, False),
    "arm": (0.0, True),
    "half": (0.5, False),
    "full": (1.0, False),
}

SPEEDBRAKE_EXPECTED_INPUT = {"down": 0.0, "arm": 0.0, "half": 0.5, "full": 1.0}

SPEEDBRAKE_PATHS = {
    "lever": "/controls/flight/speedbrake",
    "armed": "/controls/flight/speedbrake-arm",
    "lever_input": "/fdm/jsbsim/spoilers/lever-input",
    "lever_cmd": "/fdm/jsbsim/spoilers/lever-cmd",
    "auto_deployed": "/fdm/jsbsim/spoilers/auto-speedbrake",
    "deployment": "/systems/fbw/spoiler-output",
}


async def _speedbrake_snapshot() -> dict[str, Any]:
    """Lever, ARM latch, and the derived spoiler deployment state."""
    raw = await FG.get_many(SPEEDBRAKE_PATHS)
    return {
        "lever": raw.get("lever"),
        "armed": bool(raw.get("armed")),
        "lever_input": raw.get("lever_input"),
        "lever_cmd": raw.get("lever_cmd"),
        "auto_deployed": raw.get("auto_deployed"),
        "deployment": raw.get("deployment"),
    }


@mcp.tool
async def set_speedbrake(
    position: Literal["down", "arm", "half", "full"],
) -> dict[str, Any]:
    """Set the speedbrake (spoiler) lever (PM action on the PF's command).

    Args:
        position: "down" stows the lever and disarms; "arm" arms the
            ground spoilers for landing; "half" and "full" extend the
            flight speedbrakes.

    With ARM set, the ground spoilers deploy automatically at touchdown
    (both thrust levers at idle, both main gear compressed, groundspeed
    at least 72 kt) and stow again when thrust is applied. Extending the
    lever cancels ARM, exactly like pulling the real lever past the
    detent. In flight the aircraft limits surface deflection on its own.
    The fpctl hardware has no speedbrake control, so this tool is the
    only hands-free way to work it.
    """
    if position not in SPEEDBRAKE_LEVER:
        raise ToolError(
            'speedbrake position must be "down", "arm", "half", or "full"'
        )

    lever, armed = SPEEDBRAKE_LEVER[position]
    # The ARM latch only holds with the lever stowed (< 0.1): the
    # aircraft's own switch cancels it otherwise, so order matters.
    await FG.set("/controls/flight/speedbrake", lever)
    await FG.set("/controls/flight/speedbrake-arm", armed)

    snap = await _speedbrake_snapshot()
    expected_input = SPEEDBRAKE_EXPECTED_INPUT[position]

    def ok(s: dict[str, Any]) -> bool:
        return (
            s["lever_input"] == expected_input
            and s["armed"] == armed
        )

    if not ok(snap):
        if await _sim_paused():
            raise ToolError(
                "Simulation is paused: the speedbrake lever latched, but "
                "the FCS spoiler rules are frozen. Deployment will settle "
                "when the sim is unpaused."
            )
        for _ in range(20):
            await asyncio.sleep(0.1)
            snap = await _speedbrake_snapshot()
            if ok(snap):
                break
        else:
            raise ToolError(
                "speedbrake selection did not settle "
                f"(lever={snap['lever']!r}, armed={snap['armed']!r}, "
                f"lever_input={snap['lever_input']!r}). "
                "Is the A320-family aircraft loaded and its FCS rules running?"
            )
    return {"speedbrake": snap}


BARO_MAIN = "/instrumentation/altimeter[0]"
BARO_IESI = "/instrumentation/altimeter[6]"


@mcp.tool
async def set_baro(
    std: bool = False,
    inhg: float | None = None,
    hpa: float | None = None,
) -> dict[str, Any]:
    """Set the barometric references (PM action on the PF's command).

    Args:
        std: True selects STD (29.92 inHg) — the transition-altitude
            call — using the aircraft's own toggleSTD logic on both the
            main and standby (IESI) references.
        inhg: QNH in inches of mercury (27.5-31.5), e.g. 29.91.
        hpa: QNH in hectopascals (930-1067), converted to inHg.

    Provide either std=True or exactly one of inhg=/hpa=. The main and
            standby baros are set in agreement, and both STD flags are
            cleared for QNH settings.

    The readback and get_state (situation.baro) report both units — inHg
    raw and hPa rounded the way the PFD rounds — plus each side's EFIS
    display unit, so the PM can read back in the local airspace
    convention.
    """
    if std and (inhg is not None or hpa is not None):
        raise ToolError("provide either std=True or a QNH value, not both")

    if not std:
        if (inhg is None) == (hpa is None):
            raise ToolError("provide exactly one of inhg= or hpa=")
        target = (
            float(inhg) if inhg is not None else float(hpa) / 33.8639
        )
        _check_range("baro setting", target, 27.5, 31.5)
        target = round(target, 4)

        await FG.set(f"{BARO_MAIN}/setting-inhg", target)
        await FG.set(f"{BARO_IESI}/setting-inhg", target)
        await FG.set(f"{BARO_MAIN}/std", False)
        await FG.set(f"{BARO_IESI}/std", False)

        main = _as_float(await FG.value(f"{BARO_MAIN}/setting-inhg"), "baro")
        iesi = _as_float(
            await FG.value(f"{BARO_IESI}/setting-inhg"), "standby baro"
        )
        if abs(main - target) > 0.005 or abs(iesi - target) > 0.005:
            raise ToolError(
                f"baro setting did not take: main={main!r}, "
                f"standby={iesi!r} (wanted {target})"
            )
        return await _baro_readback()

    # std=True: use the aircraft's toggle so its STD save/restore stays
    # coherent. Only toggle each reference that is not already on STD.
    read = await FG.get_many(
        {
            "main_std": f"{BARO_MAIN}/std",
            "iesi_std": f"{BARO_IESI}/std",
        }
    )
    calls = []
    if not read["main_std"]:
        calls.append("core.toggleSTD();")
    if not read["iesi_std"]:
        calls.append("core.toggleSTDIESI();")
    if calls:
        await FG.nasal(" ".join(calls))

    read = await FG.get_many(
        {
            "main_std": f"{BARO_MAIN}/std",
            "iesi_std": f"{BARO_IESI}/std",
            "main": f"{BARO_MAIN}/setting-inhg",
            "iesi": f"{BARO_IESI}/setting-inhg",
        }
    )
    if not read["main_std"] or not read["iesi_std"]:
        raise ToolError(
            f"baro STD did not take (main_std={read['main_std']!r}, "
            f"iesi_std={read['iesi_std']!r}). Is the FCU/EFIS powered?"
        )
    return await _baro_readback()


def _hpa_round(value: Any) -> int | None:
    """Whole hPa, matching the PFD's own rounding of setting-hpa."""
    if value is None:
        return None
    return int(round(_as_float(value, "baro hPa")))


def _baro_unit_label(value: Any) -> str | None:
    """EFIS BARO REF display unit per side: 0 = hPa, otherwise inHg."""
    if value is None:
        return None
    return "hPa" if value == 0 else "inHg"


async def _baro_readback() -> dict[str, Any]:
    read = await FG.get_many(
        {
            "main": f"{BARO_MAIN}/setting-inhg",
            "main_hpa": f"{BARO_MAIN}/setting-hpa",
            "main_std": f"{BARO_MAIN}/std",
            "iesi": f"{BARO_IESI}/setting-inhg",
            "iesi_hpa": f"{BARO_IESI}/setting-hpa",
            "iesi_std": f"{BARO_IESI}/std",
            "unit_left": "/instrumentation/altimeter/inhg-left",
            "unit_right": "/instrumentation/altimeter/inhg-right",
        }
    )
    return {
        "baro": {
            "inHg": _as_float(read["main"], "baro"),
            "hPa": _hpa_round(read["main_hpa"]),
            "std": bool(read["main_std"]),
            "iesi_inHg": _as_float(read["iesi"], "standby baro"),
            "iesi_hPa": _hpa_round(read["iesi_hpa"]),
            "iesi_std": bool(read["iesi_std"]),
            "unit_left": _baro_unit_label(read["unit_left"]),
            "unit_right": _baro_unit_label(read["unit_right"]),
        }
    }


COURSE_UNIT = {
    "ls1": (0, "LS1 (ILS)"),
    "vor1": (2, "VOR1"),
    "vor2": (3, "VOR2"),
}


@mcp.tool
async def set_course(
    unit: Literal["ls1", "vor1", "vor2"],
    degrees: float,
) -> dict[str, Any]:
    """Set the selected course for the LS/VOR receivers (RAD NAV values).

    Args:
        unit: "ls1" (the ILS receiver), "vor1", or "vor2".
        degrees: Course in degrees (0-359).

    Normally entered on the MCDU RAD NAV page; this writes the same
    properties the MCDU/RMP use and verifies the readback. The tower
    frequency still comes from the PF's plates or the navdb.
    """
    if unit not in COURSE_UNIT:
        raise ToolError('unit must be "ls1", "vor1", or "vor2"')
    index = COURSE_UNIT[unit][0]
    target = round(float(degrees)) % 360
    path = f"/instrumentation/nav[{index}]/radials/selected-deg"

    await FG.set(path, target)
    actual = _as_float(await FG.value(path), f"{unit} course")
    if abs(actual - target) > 0.5:
        raise ToolError(
            f"{unit} course did not take: wanted {target}, got {actual}"
        )

    courses = await FG.get_many(
        {
            "ls1": "/instrumentation/nav[0]/radials/selected-deg",
            "vor1": "/instrumentation/nav[2]/radials/selected-deg",
            "vor2": "/instrumentation/nav[3]/radials/selected-deg",
        }
    )
    return {"courses": courses}


AUTOBRAKE_MODE = {"off": 0, "lo": 1, "med": 2, "max": 3}
AUTOBRAKE_LABELS = {0: "OFF", 1: "LO", 2: "MED", 3: "MAX (RTO)"}


@mcp.tool
async def set_autobrake(mode: Literal["off", "lo", "med", "max"]) -> dict[str, Any]:
    """Arm or disarm the autobrake (PM action on the PF's call).

    Args:
        mode: "off", "lo", "med", or "max".

    Preconditions verified from the aircraft's brakesystem code: LO and
    MED arm only while airborne — the usual case on approach, called as
    "autobrake medium" before landing. MAX is the RTO mode: it arms only
    on the ground below 40 kt. Arming is verified on
    /controls/autobrake/mode; a request the aircraft silently ignores
    raises with these reasons rather than pretending.
    """
    index = AUTOBRAKE_MODE[mode]
    await FG.nasal(f"systems.Autobrake.arm_autobrake({index});")

    read = await FG.get_many(
        {
            "mode": "/controls/autobrake/mode",
            "active": "/controls/autobrake/active",
            "decel": "/controls/autobrake/decel-rate",
        }
    )
    mode_now = read["mode"]

    if mode_now != index:
        diag = await FG.get_many(
            {
                "wow": "/fdm/jsbsim/position/wow",
                "groundspeed": "/velocities/groundspeed-kt",
            }
        )
        raise ToolError(
            f"autobrake {mode} did not arm (mode is {AUTOBRAKE_LABELS.get(mode_now, mode_now)}). "
            "From the brakesystem source: LO and MED require airborne; MAX "
            "requires weight-on-wheels below 40 kt. Present state: "
            f"weight-on-wheels={diag['wow']!r}, groundspeed={diag['groundspeed']!r}."
        )
    return {
        "autobrake": {
            "mode": AUTOBRAKE_LABELS[index],
            "active": bool(read["active"]),
            "deceleration": read["decel"],
        }
    }


@mcp.tool
async def set_parking_brake(on: bool) -> dict[str, Any]:
    """Set or release the parking brake (PM action on the PF's command).

    Args:
        on: True sets the parking brake; False releases it.

    Setting the parking brake ON is refused while airborne — that is the
    PM's challenge exactly as with gear-up on the ground. Releasing is
    always allowed.
    """
    if on:
        if not await FG.value("/fdm/jsbsim/position/wow"):
            raise ToolError(
                "Unable parking brake ON while airborne — the PM's "
                "challenge. The parking brake is a ground item; ask again "
                "after the landing rollout."
            )
    await FG.set("/controls/gear/brake-parking", bool(on))
    actual = await FG.value("/controls/gear/brake-parking")
    if bool(actual) != bool(on):
        raise ToolError(
            f"parking brake did not take: wanted {on}, got {actual!r}"
        )
    return {"parking_brake": bool(actual)}


# ---------------------------------------------------------------------------
# EFIS / ND control panel and screen capture
# ---------------------------------------------------------------------------

# EFIS panel property paths, verified live 2026-12-15 against the running
# sim and Nasal/property-tree-setup.nas of the A320-family repo.
# efis[0] = Captain (left panel), efis[1] = FO (right panel).
#
# The ND mode selector: the sim's native strings, with the Airbus panel
# names. ILS = ROSE LS, VOR = ROSE VOR, NAV = ROSE NAV.
EFIS_MODES = ("ILS", "VOR", "NAV", "ARC", "PLAN")
EFIS_MODE_NAMES = {
    "ILS": "ROSE LS",
    "VOR": "ROSE VOR",
    "NAV": "ROSE NAV",
    "ARC": "ARC",
    "PLAN": "PLAN",
}
EFIS_RANGES = (10, 20, 40, 80, 160, 320)

# The five panel overlay switches plus TFC and DME. Keys are the Airbus
# panel labels; values are the property names under inputs/ (the aircraft
# mixes cases: CSTR/VORD/NDB/DME uppercase, wpt/arpt/tfc lowercase).
EFIS_OVERLAYS = {
    "CSTR": "CSTR",
    "WPT": "wpt",
    "VOR.D": "VORD",
    "NDB": "NDB",
    "ARPT": "arpt",
    "TFC": "tfc",
    "DME": "DME",
}

# VOR/ADF selector switches (note: input/, singular): -1 = ADF, 0 = OFF,
# 1 = VOR (verified live against the panel switch positions, 2026-12-15).
EFIS_NAVAID_VALUES = {"OFF": 0, "VOR": 1, "ADF": -1}
EFIS_NAVAID_LABELS = {0: "OFF", 1: "VOR", -1: "ADF"}

EFIS_SIDE_INDEX = {"left": 0, "right": 1}

# ND canvas screenshot indices, proven live 2026-12-15: flipping the FO
# range ring changed canvasindex 10 only (canvas 9 stayed byte-identical),
# so canvas 9 is the Captain's ND and 10 the FO's.
ND_CANVAS_INDEX = {"left": 9, "right": 10}


def _efis_paths(index: int) -> dict[str, str]:
    base = f"/instrumentation/efis[{index}]"
    paths = {
        "mode": f"{base}/nd/display-mode",
        "range_nm": f"{base}/inputs/range-nm",
        "navaid1": f"{base}/input/lh-vor-adf",
        "navaid2": f"{base}/input/rh-vor-adf",
    }
    for label, name in EFIS_OVERLAYS.items():
        paths[f"ov_{label}"] = f"{base}/inputs/{name}"
    return paths


async def _efis_side_snapshot(index: int) -> dict[str, Any]:
    """One side's EFIS panel: mode, range, overlays, navaid selectors."""
    raw = await FG.get_many(_efis_paths(index))
    mode = raw["mode"]
    overlays = {}
    for label in EFIS_OVERLAYS:
        value = raw[f"ov_{label}"]
        overlays[label] = None if value is None else bool(value)
    n1, n2 = raw["navaid1"], raw["navaid2"]
    return {
        "mode": mode,
        "mode_name": EFIS_MODE_NAMES.get(mode, mode),
        "range_nm": raw["range_nm"],
        "overlays": overlays,
        "navaid1": n1,
        "navaid1_label": EFIS_NAVAID_LABELS.get(n1, n1),
        "navaid2": n2,
        "navaid2_label": EFIS_NAVAID_LABELS.get(n2, n2),
    }


async def _efis_snapshot() -> dict[str, Any]:
    """Both EFIS panels, keyed by side."""
    left, right = await asyncio.gather(
        _efis_side_snapshot(0),
        _efis_side_snapshot(1),
    )
    return {"left": left, "right": right}


def _efis_overlay_label(key: str) -> str | None:
    """Canonical panel label for an overlay key, case/dot tolerant."""
    wanted = str(key).replace(".", "").replace(" ", "").upper()
    for label in EFIS_OVERLAYS:
        if label.replace(".", "").upper() == wanted:
            return label
    return None


@mcp.tool
async def set_efis_nd(
    side: Literal["left", "right"] = "right",
    mode: Literal["ILS", "VOR", "NAV", "ARC", "PLAN"] | None = None,
    range_nm: int | None = None,
    overlays: dict[str, bool] | None = None,
    navaid1: Literal["OFF", "VOR", "ADF"] | None = None,
    navaid2: Literal["OFF", "VOR", "ADF"] | None = None,
) -> dict[str, Any]:
    """Set the EFIS control panel for one ND (PM display management).

    Args:
        side: "left" (Captain) or "right" (FO). The FO panel is the PM's
            own display — adjust it as needed to monitor the PF's
            commanded maneuvers. The Captain's panel is the PF's display;
            change it only on the PF's request.
        mode: ND mode, using the sim's native strings: ILS (ROSE LS),
            VOR (ROSE VOR), NAV (ROSE NAV), ARC, or PLAN.
        range_nm: Range ring: 10, 20, 40, 80, 160, or 320 NM.
        overlays: Overlay switches to set, by panel label: CSTR, WPT,
            VOR.D, NDB, ARPT, TFC, DME — each true or false. Omitted
            keys are left untouched, so {"CSTR": true, "WPT": true}
            switches two on without disturbing the rest.
        navaid1: The left pointer's source: OFF, VOR (VOR1), or ADF (ADF1).
        navaid2: The right pointer's source: OFF, VOR (VOR2), or ADF (ADF2).

    Provide at least one setting; the whole request is validated before
    anything is written, so a bad argument cannot half-apply. Every value
    is verified by readback and the returned state covers both sides.
    These are direct panel property writes — they take effect immediately,
    even while the sim is paused (verified live: the ND re-renders while
    paused).
    """
    if side not in EFIS_SIDE_INDEX:
        raise ToolError('side must be "left" or "right"')
    if (
        mode is None
        and range_nm is None
        and overlays is None
        and navaid1 is None
        and navaid2 is None
    ):
        raise ToolError(
            "provide at least one of mode=, range_nm=, overlays=, "
            "navaid1=, navaid2="
        )

    # Validate the whole request before touching the panel.
    if mode is not None:
        mode = str(mode).upper()
        if mode not in EFIS_MODES:
            raise ToolError(
                f"EFIS mode must be one of {list(EFIS_MODES)} "
                "(ILS=ROSE LS, VOR=ROSE VOR, NAV=ROSE NAV); "
                f"got {mode!r}"
            )
    if range_nm is not None:
        try:
            range_nm = int(range_nm)
        except (TypeError, ValueError) as exc:
            raise ToolError(
                f"EFIS range must be one of {list(EFIS_RANGES)} "
                f"(got {range_nm!r})"
            ) from exc
        if range_nm not in EFIS_RANGES:
            raise ToolError(
                f"EFIS range must be one of {list(EFIS_RANGES)} "
                f"(got {range_nm})"
            )
    overlay_writes: dict[str, bool] = {}
    if overlays is not None:
        for key, value in overlays.items():
            label = _efis_overlay_label(key)
            if label is None:
                raise ToolError(
                    f"unknown overlay {key!r}; valid labels: "
                    f"{list(EFIS_OVERLAYS)}"
                )
            if not isinstance(value, bool):
                raise ToolError(
                    f"overlay {label} must be true or false (got {value!r})"
                )
            overlay_writes[label] = value
    navaid_writes: dict[str, int] = {}
    for name, value in (("navaid1", navaid1), ("navaid2", navaid2)):
        if value is None:
            continue
        value = str(value).upper()
        if value not in EFIS_NAVAID_VALUES:
            raise ToolError(
                f"{name} must be OFF, VOR, or ADF (got {value!r})"
            )
        navaid_writes[name] = EFIS_NAVAID_VALUES[value]

    index = EFIS_SIDE_INDEX[side]
    base = f"/instrumentation/efis[{index}]"
    if mode is not None:
        await FG.set(f"{base}/nd/display-mode", mode)
    if range_nm is not None:
        await FG.set(f"{base}/inputs/range-nm", range_nm)
    for label, value in overlay_writes.items():
        await FG.set(f"{base}/inputs/{EFIS_OVERLAYS[label]}", value)
    for name, value in navaid_writes.items():
        prefix = "lh" if name == "navaid1" else "rh"
        await FG.set(f"{base}/input/{prefix}-vor-adf", value)

    # Direct property writes settle instantly (no FCS rules involved),
    # so a single readback settles the verification.
    snap = await _efis_snapshot()
    panel = snap[side]
    problems = []
    if mode is not None and panel["mode"] != mode:
        problems.append(f"mode is {panel['mode']!r}, wanted {mode!r}")
    if range_nm is not None and panel["range_nm"] != range_nm:
        problems.append(
            f"range is {panel['range_nm']!r}, wanted {range_nm}"
        )
    for label, value in overlay_writes.items():
        if panel["overlays"].get(label) != value:
            problems.append(
                f"overlay {label} is {panel['overlays'].get(label)!r}, "
                f"wanted {value}"
            )
    for name, value in navaid_writes.items():
        if panel[name] != value:
            problems.append(
                f"{name} is {panel[name]!r} "
                f"({panel[f'{name}_label']}), "
                f"wanted {EFIS_NAVAID_LABELS[value]}"
            )
    if problems:
        raise ToolError(
            f"the EFIS {side} panel did not take: {'; '.join(problems)}. "
            "Is the A320-family aircraft loaded and initialized?"
        )
    return {"efis": snap}


@mcp.tool
async def get_nd_image(side: Literal["left", "right"] = "right") -> list[Any]:
    """Capture the navigation display as a PNG screenshot (PM action).

    Args:
        side: "left" (Captain) or "right" (FO) ND.

    Returns two blocks: the ND screenshot as an image for vision-capable
    clients, and a text block with the same panel settings (mode, range,
    overlays, navaid selectors) plus route telemetry (TO and next
    waypoint, distances, bearings, distance remaining). Text-only clients
    should rely on the telemetry block. Works while the sim is paused —
    the ND renders live either way (verified 2026-12-15).
    """
    if side not in EFIS_SIDE_INDEX:
        raise ToolError('side must be "left" or "right"')

    png = await FG.screenshot(ND_CANVAS_INDEX[side])
    efis, route = await asyncio.gather(
        _efis_side_snapshot(EFIS_SIDE_INDEX[side]),
        _route_snapshot(),
    )
    return [
        Image(data=png, format="png"),
        {"side": side, "efis": efis, "route": route},
    ]


# Display canvas indices, proven live 2026-12-17 by enumerating
# /canvas/by-index/texture[N]/name (§6.14 has the full map):
#   9 = ND1 (Captain), 10 = ND2 (FO)
#   11 = PFD0 (Captain), 12 = PFD1 (FO)
#   13 = upperECAM (E/WD), 5 = lowerECAM (SD)
PFD_CANVAS_INDEX = {"left": 11, "right": 12}
ECAM_CANVAS_INDEX = {"upper": 13, "lower": 5}

# What the PFD shows, as anchor numbers: the six-pack, the FMA, the
# engaged APs, and the baro reference. The PFDs share one baro
# reference (both read the unindexed /instrumentation/altimeter node,
# which FG resolves to [0] -- verified in PFD.nas).
PFD_TELEMETRY_PATHS = {
    "ias_kt": "/instrumentation/airspeed-indicator/indicated-speed-kt",
    "mach": "/instrumentation/airspeed-indicator/indicated-mach",
    "altitude_ft": "/instrumentation/altimeter/indicated-altitude-ft",
    "vs_fpm": "/instrumentation/vertical-speed-indicator/indicated-speed-fpm",
    "heading_deg": "/orientation/heading-magnetic-deg",
    "fma_lat": "/it-autoflight/text/lat",
    "fma_spd": "/it-autoflight/text/spd",
    "fma_vert": "/it-autoflight/text/vert",
    "ap1": "/it-autoflight/output/ap1",
    "ap2": "/it-autoflight/output/ap2",
    "athr": "/it-autoflight/output/athr",
    "baro_inhg": "/instrumentation/altimeter[0]/setting-inhg",
    "baro_hpa": "/instrumentation/altimeter[0]/setting-hpa",
    "baro_std": "/instrumentation/altimeter[0]/std",
    "baro_unit_left": "/instrumentation/altimeter/inhg-left",
    "baro_unit_right": "/instrumentation/altimeter/inhg-right",
}

# What the ECAM displays anchor against: the warning lights and the
# fuel total. The lower SD's selected page has no readable property
# (Emesary-driven, Nasal memory) -- the image shows it.
ECAM_TELEMETRY_PATHS = {
    "master_warning": "/ECAM/warnings/master-warning-light",
    "master_caution": "/ECAM/warnings/master-caution-light",
    "fuel_left_outer": "/consumables/fuel/tank[0]/level-lbs",
    "fuel_left_inner": "/consumables/fuel/tank[1]/level-lbs",
    "fuel_center": "/consumables/fuel/tank[2]/level-lbs",
    "fuel_right_inner": "/consumables/fuel/tank[3]/level-lbs",
    "fuel_right_outer": "/consumables/fuel/tank[4]/level-lbs",
}


@mcp.tool
async def get_pfd_image(side: Literal["left", "right"] = "right") -> list[Any]:
    """Capture the PFD as a PNG screenshot (PM action).

    Args:
        side: "left" (Captain) or "right" (FO) PFD.

    Returns two blocks: the PFD screenshot as an image for
    vision-capable clients, and a text block with the displayed
    values as anchors -- airspeed, Mach, altitude, vertical speed,
    magnetic heading, the FMA modes, the engaged APs, and the baro
    reference with its display unit. Text-only clients should rely
    on get_state, which carries the same numbers.
    """
    if side not in PFD_CANVAS_INDEX:
        raise ToolError('side must be "left" or "right"')
    png = await FG.screenshot(PFD_CANVAS_INDEX[side])
    raw = await FG.get_many(PFD_TELEMETRY_PATHS)
    baro_unit = raw[f"baro_unit_{side}"]
    return [
        Image(data=png, format="png"),
        {
            "side": side,
            "pfd": {
                "ias_kt": raw["ias_kt"],
                "mach": raw["mach"],
                "altitude_ft": raw["altitude_ft"],
                "vs_fpm": raw["vs_fpm"],
                "heading_deg": raw["heading_deg"],
                "fma": {
                    "lat": raw["fma_lat"],
                    "spd": raw["fma_spd"],
                    "vert": raw["fma_vert"],
                },
                "autopilot": {
                    "ap1": bool(raw["ap1"]),
                    "ap2": bool(raw["ap2"]),
                    "athr": bool(raw["athr"]),
                },
                "baro": {
                    "inHg": raw["baro_inhg"],
                    "hPa": _hpa_round(raw["baro_hpa"]),
                    "std": bool(raw["baro_std"]),
                    "unit": _baro_unit_label(baro_unit),
                },
            },
        },
    ]


@mcp.tool
async def get_ecam_image(
    display: Literal["upper", "lower"] = "upper",
) -> list[Any]:
    """Capture an ECAM display as a PNG screenshot (PM action).

    Args:
        display: "upper" (the E/WD -- engine and warning display) or
            "lower" (the SD -- system display).

    Returns two blocks: the ECAM screenshot as an image for
    vision-capable clients, and a text block with the master
    warning/caution states and the fuel total as anchors. The lower
    SD's selected system page has no readable property -- the image
    shows it. Text-only clients should rely on get_state.
    """
    if display not in ECAM_CANVAS_INDEX:
        raise ToolError('display must be "upper" or "lower"')
    png = await FG.screenshot(ECAM_CANVAS_INDEX[display])
    raw = await FG.get_many(ECAM_TELEMETRY_PATHS)
    tanks = [
        raw["fuel_left_outer"],
        raw["fuel_left_inner"],
        raw["fuel_center"],
        raw["fuel_right_inner"],
        raw["fuel_right_outer"],
    ]
    known = [t for t in tanks if t is not None]
    return [
        Image(data=png, format="png"),
        {
            "display": display,
            "ecam": {
                "master_warning": bool(raw["master_warning"]),
                "master_caution": bool(raw["master_caution"]),
                "fuel_total_lbs": sum(known) if known else None,
            },
        },
    ]


# ---------------------------------------------------------------------------
# wait_for_state: blocking property monitoring
# ---------------------------------------------------------------------------

WAIT_TIMEOUT_MAX = 300.0
WAIT_POLL_INTERVAL = 0.25
WAIT_MAX_CONDITIONS = 8

_WAIT_CONDITION_RE = re.compile(
    r"^\s*(/\S+)\s*(>=|<=|==|!=|>|<)\s*([+-]?[\d.]+|true|false)\s*$",
    re.IGNORECASE,
)

_WAIT_OPS = {
    ">=": lambda a, v: a >= v,
    "<=": lambda a, v: a <= v,
    "==": lambda a, v: a == v,
    "!=": lambda a, v: a != v,
    ">": lambda a, v: a > v,
    "<": lambda a, v: a < v,
}


def _wait_parse_conditions(conditions: list[str]) -> list[dict[str, Any]]:
    """Parse '<path> <op> <value>' conditions; error on anything else."""
    parsed = []
    for raw in conditions:
        m = _WAIT_CONDITION_RE.fullmatch(str(raw))
        if not m:
            raise ToolError(
                f"condition {raw!r} does not parse; use "
                "'<property-path> <op> <number|true|false>' with op one "
                "of >= <= == != > <"
            )
        path, op, value = m.group(1), m.group(2), m.group(3).lower()
        if value in ("true", "false"):
            target = 1.0 if value == "true" else 0.0
        else:
            try:
                target = float(value)
            except ValueError:
                raise ToolError(
                    f"condition {raw!r}: {value!r} is not a number"
                ) from None
        parsed.append({"path": path, "op": op, "value": target})
    return parsed


def _wait_actual(raw: Any) -> float | None:
    """Coerce a property value to float for comparison; None if not comparable."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return 1.0 if raw else 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


@mcp.tool
async def wait_for_state(
    conditions: list[str],
    match: Literal["all", "any"] = "all",
    timeout_s: int = 60,
) -> dict[str, Any]:
    """Block until property conditions are met or the timeout expires.

    Args:
        conditions: Property conditions as "<path> <op> <value>", e.g.
            "/engines/engine[1]/n2 >= 19" or
            "/fdm/jsbsim/gear/unit[0]/pos-norm > 0.99". Ops: >= <= == !=
            > <. Values: numbers, or true/false for boolean properties.
            All conditions must reference distinct existing numeric or
            boolean properties (validated before waiting).
        match: "all" waits until every condition is met; "any" until at
            least one is.
        timeout_s: Wall-clock seconds to wait (0-300, default 60). 0
            performs a single immediate check.

    Use this to monitor asynchronous events instead of waiting for the
    PF to prompt you: when the PF announces an action (engine start,
    gear transit, level-off), read the command back first, then call
    this with the milestone conditions, announce the result, and stop —
    one command, one turn (see the server instructions). Never chain
    further waits or make uncommanded inputs; the next action belongs
    to a new PF command. On timeout, report the last observed values
    honestly.

    Recommended properties (verified live):
      Engines: /engines/engine[N] is 0-INDEXED: engine[0] = Engine 1,
        engine[1] = Engine 2, and engine[2] is THE APU -- its n1 is APU
        RPM (monitor it for APU start/availability; NEVER for Engine 2).
        Children: n1, n2 (percent), egt-degf, epr, oil-pressure-psi,
        fuel-flow_pph, running (bool), cranking (bool), state (3 =
        running)
      Gear: /fdm/jsbsim/gear/unit[N] is 0-indexed: unit[0] = nose,
        unit[1] = left main, unit[2] = right main; pos-norm
        (1 = down locked). /fdm/jsbsim/position/wow (bool)
      Warnings: /ECAM/warnings/master-warning-light,
        /ECAM/warnings/master-caution-light (bools)
      Flight: /instrumentation/airspeed-indicator/indicated-speed-kt,
        /instrumentation/altimeter/indicated-altitude-ft,
        /position/gear-agl-ft (radio altitude),
        /orientation/heading-magnetic-deg
      Autopilot: /it-autoflight/output/ap1, ap2, athr (bools)
      Chrono: /instrumentation/ndchrono[1]/elapsetime-sec (the FO's
        ND chronometer; use with match="any" to race it against a
        milestone — e.g. starter limit vs. light-off, or the hold
        outbound leg timer)

    Indexing note: bracketed array paths ([N]) are 0-indexed throughout
    this aircraft, while Airbus-numbered names are spelled out (e.g.
    /systems/fadec/control-1/detent is Engine 1's). Do not translate
    "Engine 1" to engine[1] -- that is Engine 2.

    Returns {met, elapsed_s, paused, timeout_s, match, conditions} with
    each condition's actual value. The poll interval is 250 ms. The
    sim's paused state is reported so a frozen wait reads as "pends,
    sim paused" rather than a hung start.
    """
    if match not in ("all", "any"):
        raise ToolError('match must be "all" or "any"')
    if not conditions:
        raise ToolError("provide at least one condition")
    if len(conditions) > WAIT_MAX_CONDITIONS:
        raise ToolError(
            f"at most {WAIT_MAX_CONDITIONS} conditions per call; wait "
            "for the most critical ones"
        )
    timeout_s = max(0, min(int(WAIT_TIMEOUT_MAX), int(timeout_s)))

    parsed = _wait_parse_conditions(conditions)
    paths = {f"c{i}": c["path"] for i, c in enumerate(parsed)}

    # Validate everything before waiting: a typo'd path or a
    # non-numeric property must fail fast, not after the timeout.
    initial = await FG.get_many(paths)
    for i, condition in enumerate(parsed):
        raw = initial[f"c{i}"]
        if raw is None:
            raise ToolError(
                f"condition {i + 1}: property not found: {condition['path']}"
            )
        if _wait_actual(raw) is None:
            raise ToolError(
                f"condition {i + 1}: {condition['path']} holds {raw!r}, "
                "which is not numeric or boolean; only numeric/boolean "
                "properties can be monitored"
            )

    def _evaluate(raw: dict[str, Any]) -> list[dict[str, Any]]:
        results = []
        for i, condition in enumerate(parsed):
            value = raw[f"c{i}"]
            actual = _wait_actual(value)
            ok = actual is not None and _WAIT_OPS[condition["op"]](
                actual, condition["value"]
            )
            results.append(
                {
                    "path": condition["path"],
                    "op": condition["op"],
                    "value": condition["value"],
                    "actual": value,
                    "met": ok,
                }
            )
        return results

    start = time.monotonic()
    while True:
        raw = await FG.get_many(paths)
        results = _evaluate(raw)
        met = (
            all(r["met"] for r in results)
            if match == "all"
            else any(r["met"] for r in results)
        )
        elapsed = time.monotonic() - start
        if met or elapsed >= timeout_s:
            paused = bool(await FG.value("/sim/freeze/master"))
            return {
                "met": met,
                "elapsed_s": round(elapsed, 2),
                "paused": paused,
                "timeout_s": timeout_s,
                "match": match,
                "conditions": results,
            }
        await asyncio.sleep(WAIT_POLL_INTERVAL)



# ---------------------------------------------------------------------------
# get_airport_info
# ---------------------------------------------------------------------------

_M_TO_FT = 3.28084


def _airport_comm_by_role(comm_list: list[dict[str, Any]]) -> dict[str, list[float]]:
    """Organize raw comm entries [{id, mhz}] into {role: [freqs]}."""
    comm: dict[str, list[float]] = {}
    for entry in comm_list:
        role = (entry.get("id") or "").strip().upper()
        mhz = entry.get("mhz")
        if role and mhz is not None:
            comm.setdefault(role, []).append(round(float(mhz), 3))
    return comm


def _ils_runway_match(
    ils_name: str, ils_course: Any, runways: list[dict[str, Any]]
) -> str | None:
    """Match an ILS to its runway by name (primary) or course (fallback)."""
    for rw in runways:
        if rw.get("id") and rw["id"] in ils_name:
            return rw["id"]
    if ils_course is None:
        return None
    try:
        course = float(ils_course)
    except (TypeError, ValueError):
        return None
    for rw in runways:
        try:
            if abs(float(rw["heading_deg"]) - course) < 5:
                return rw["id"]
        except (TypeError, ValueError, KeyError):
            continue
    return None


@mcp.tool
async def get_airport_info(
    airport_id: str,
    include_ils: bool = True,
    range_nm: int = 30,
) -> dict[str, Any]:
    """Look up airport info from FlightGear's nav database (PM action).

    Args:
        airport_id: Airport ICAO or IATA code (case-insensitive, e.g.
            "KRDU"). Returns name, elevation, runways, and comm
            frequencies (tower, ground, ATIS, approach, departure).
        include_ils: Also fetch ILS approaches in range, matched to
            runways — each carries frequency MHz and localizer course
            for the RAD NAV page.
        range_nm: Search radius for ILS transmitters (default 30 NM).

    Use this for approach briefings: tower frequency for the radio,
    ILS frequency and course for the RAD NAV page. The data comes from
    FlightGear's nav database, not the FMGC.
    """
    airport_id = airport_id.strip().upper()
    if not airport_id or not re.fullmatch(r"[A-Z0-9]{3,4}", airport_id):
        raise ToolError(
            f"airport_id {airport_id!r} must be a 3-4 character ICAO or "
            "IATA code (letters and digits only)"
        )
    range_nm = max(1, min(200, int(range_nm)))

    raw = await FG.navdb({"q": "airport", "id": airport_id, "i": "y"})
    features = raw.get("features") or []
    if not features:
        raise ToolError(
            f"airport {airport_id!r} not found in FlightGear's nav "
            "database. Check the ICAO/IATA code."
        )
    props = features[0].get("properties") or {}

    # Position from the Point geometry (for the ILS range query)
    lat: Any = None
    lon: Any = None
    geoms = (features[0].get("geometry") or {}).get("geometries") or []
    for geom in geoms:
        if geom.get("type") == "Point":
            coords = geom.get("coordinates") or []
            if len(coords) >= 2:
                lon, lat = coords[0], coords[1]
            break

    elevation_m = props.get("elevation-m")
    runways_raw = props.get("runways") or []
    runways = []
    for rw in runways_raw:
        runways.append(
            {
                "id": rw.get("id"),
                "length_ft": round(float(rw.get("length_m", 0)) * _M_TO_FT)
                if rw.get("length_m") is not None
                else None,
                "heading_deg": rw.get("heading_deg"),
                "surface": rw.get("surface"),
            }
        )

    result: dict[str, Any] = {
        "airport": {
            "id": props.get("id") or airport_id,
            "name": props.get("name"),
            "elevation_ft": round(float(elevation_m) * _M_TO_FT)
            if elevation_m is not None
            else None,
            "runways": runways,
            "comm": _airport_comm_by_role(props.get("comm") or []),
        },
    }

    if include_ils and lat is not None and lon is not None:
        raw_ils = await FG.navdb(
            {
                "q": "findWithinRange",
                "lat": str(lat),
                "lon": str(lon),
                "range": str(range_nm),
                "type": "ils",
                "i": "y",
            }
        )
        ils_list = []
        for feature in raw_ils.get("features") or []:
            p = feature.get("properties") or {}
            name = p.get("name") or ""
            ils_list.append(
                {
                    "id": p.get("id"),
                    "name": name,
                    "frequency_mhz": p.get("frequency"),
                    "course_deg": p.get("localizer-course"),
                    "runway": _ils_runway_match(
                        name, p.get("localizer-course"), runways_raw
                    ),
                    "range_nm": p.get("range_nm"),
                }
            )
        result["ils"] = ils_list

    return result


# ---------------------------------------------------------------------------
# Clock: ND chronometer and elapsed-time counter
# ---------------------------------------------------------------------------

# The aircraft implements three timing mechanisms (Nasal/Panels/clock.nas):
# the ND chrono (glare-shield CHRONO button, a state selector on the EFIS
# input), the clock panel's own CHR (a momentary push button), and the
# clock's ET counter (a state selector). The tool drives the ND chrono
# (the operationally relevant one -- it shows on the FO's ND) and the ET,
# both via clean state-selector writes. The clock panel CHR is skipped
# (redundant with the ND chrono, messier momentary-button interface).
# ND chrono: 0=reset, 1=start, 2=stop. ET: 0=RUN, 1=STOP, 2=RESET.
_CLOCK_CHRONO_INPUT = "/instrumentation/efis[1]/inputs/CHRONO"
_CLOCK_ET_SELECTOR = "/instrumentation/clock/et/et-selector"
_CLOCK_CHRONO_VALUE = {"reset": 0, "start": 1, "stop": 2}
_CLOCK_ET_VALUE = {"run": 0, "stop": 1, "reset": 2}

_CLOCK_READ_PATHS = {
    "chrono_sec": "/instrumentation/ndchrono[1]/elapsetime-sec",
    "chrono_text": "/instrumentation/ndchrono[1]/text",
    "et_sec": "/instrumentation/clock/et/elapsetime-sec",
    "et_text": "/instrumentation/clock/et/elapsed-string",
    "utc": "/instrumentation/clock/indicated-string",
}


@mcp.tool
async def set_clock(
    chrono: Literal["start", "stop", "reset"] | None = None,
    elapsed_time: Literal["run", "stop", "reset"] | None = None,
) -> dict[str, Any]:
    """Control the ND chronometer and the clock's ET counter (PM action).

    Args:
        chrono: The FO's ND chronometer (glare-shield CHRONO):
            "start" begins or resumes timing, "stop" pauses (the value
            is kept), "reset" zeroes it. Used for starter duty limits,
            hold timing, and approach timing.
        elapsed_time: The clock's elapsed-time counter (the RUN/STP/RST
            switch): "run" starts or resumes, "stop" pauses, "reset"
            zeroes. Used for block/flight time.

    Provide at least one action. Returns the current state of both
    timers (elapsed seconds and display strings) plus the UTC clock.
    """
    if chrono is None and elapsed_time is None:
        raise ToolError("provide chrono=, elapsed_time=, or both")

    if chrono is not None:
        if chrono not in _CLOCK_CHRONO_VALUE:
            raise ToolError(
                f'chrono must be "start", "stop", or "reset" (got {chrono!r})'
            )
        await FG.set(_CLOCK_CHRONO_INPUT, _CLOCK_CHRONO_VALUE[chrono])

    if elapsed_time is not None:
        if elapsed_time not in _CLOCK_ET_VALUE:
            raise ToolError(
                f'elapsed_time must be "run", "stop", or "reset" '
                f"(got {elapsed_time!r})"
            )
        await FG.set(_CLOCK_ET_SELECTOR, _CLOCK_ET_VALUE[elapsed_time])

    read = await FG.get_many(_CLOCK_READ_PATHS)
    return {
        "chrono": {
            "elapsed_sec": read["chrono_sec"],
            "display": read["chrono_text"],
        },
        "elapsed_time": {
            "elapsed_sec": read["et_sec"],
            "display": read["et_text"],
        },
        "utc": read["utc"],
    }


# ---------------------------------------------------------------------------
# MCDU screen text
# ---------------------------------------------------------------------------

# Mirror paths use NAME leafs ("left"/"right"), never numeric ones:
# FG property paths give bare numeric segments index semantics, which
# corrupts the tree (writes land in unexpected indexed nodes, reads
# hang, cleanup wedges the main loop -- found live 2026-12-16 when the
# original /pm/mcdu/readback/1 design froze Bob's sim).
MCDU_SIDE_CANVAS = {"left": "MCDU1", "right": "MCDU2"}

# A pure-property walk of the MCDU canvas (never Nasal object access --
# member access on canvas Group wrappers raises an uncatchable die()).
# Mirrors every id-bearing element to /pm/mcdu/readback/{side} with
# AND-propagated visibility, text, fill/stroke color, center
# coordinates, and (for non-text glyphs) the tree path. Cleanup follows
# the probe-proven pattern (removeChildren, never node.remove()).
# All patterns live-verified 2026-12-15/16 -- see SKILL.md §6.8.
MCDU_WALK_SCRIPT = """\
var out = props.globals.getNode("/pm/mcdu/readback/{side}", 1);
out.removeChildren("e");
out.getNode("status", 1).setValue("walking");
var cnt = 0;
var walk = func(n, depth, vis) {
	if (depth > 20 or cnt >= 450) return;
	var v = vis;
	var vn = n.getChild("visible", 0, 0);
	if (vn != nil and vn.getValue() == 0) v = 0;
	var idn = n.getChild("id", 0, 0);
	if (idn != nil) {
		var idv = idn.getValue();
		if (idv != nil) {
			var en = out.addChild("e");
			en.getNode("id", 1).setValue(idv);
			en.getNode("vis", 1).setValue(v);
			var tn = n.getChild("text", 0, 0);
			if (tn != nil) {
				var tv = tn.getValue();
				if (tv != nil) en.getNode("t", 1).setValue(tv);
			}
			if (tn == nil or tn.getValue() == nil) {
				en.getNode("path", 1).setValue(n.getPath());
			}
			var fn = n.getChild("fill", 0, 0);
			if (fn != nil) {
				var fv = fn.getValue();
				if (fv != nil) en.getNode("fill", 1).setValue(fv);
			}
			var sn = n.getChild("stroke", 0, 0);
			if (sn != nil) {
				var sv = sn.getValue();
				if (sv != nil) en.getNode("stroke", 1).setValue(sv);
			}
			var c0 = n.getChild("center", 0, 0);
			if (c0 != nil) {
				var xv = c0.getValue();
				if (xv != nil) en.getNode("x", 1).setValue(xv);
			}
			var c1 = n.getChild("center", 1, 0);
			if (c1 != nil) {
				var yv = c1.getValue();
				if (yv != nil) en.getNode("y", 1).setValue(yv);
			}
			cnt += 1;
		}
	}
	foreach (var ch; n.getChildren()) walk(ch, depth + 1, v);
};
var roots = props.globals.getNode("/canvas/by-index", 1).getChildren();
foreach (var c; roots) {
	var nm = c.getChild("name", 0, 0);
	if (nm != nil and nm.getValue() == "{canvas}") {
		var g = c.getChild("group", 0, 0);
		if (g != nil) walk(g, 0, 1);
	}
}
out.getNode("count", 1).setValue(cnt);
out.getNode("status", 1).setValue("done");
"""

# Screen geometry (live-verified): label lines at y = 109 + 118*row,
# value lines at y = 160 + 118*row, title row below y = 90, columns
# split at x = 400 / 650. See SKILL.md §6.8.
_MCDU_ROW_PITCH = 118.0
_MCDU_LABEL_Y0 = 109.0
_MCDU_VALUE_Y0 = 160.0
_MCDU_TITLE_MAX_Y = 90.0
_MCDU_TEXT_WIDTH = 24
_MCDU_LEFT_MAX_X = 400.0
_MCDU_CENTER_MAX_X = 650.0

# The aircraft's MCDU color palette names map to FCOM semantics:
# blu=cyan (modifiable), amb=amber (mandatory), grn=green
# (active/computed), yel=yellow (revision), wht=white (labels), mag.
_MCDU_COLOR_LABELS = {
    "wht": "white",
    "grn": "green",
    "blu": "cyan",
    "amb": "amber",
    "yel": "yellow",
    "mag": "magenta",
}

_MCDU_COLOR_RE = re.compile(
    r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*[\d.]+)?\s*\)"
)


def _mcdu_parse_color(value: Any) -> tuple[float, ...] | None:
    """Parse 'rgb(r,g,b)' / '#rrggbb' to an rgb tuple; None otherwise."""
    if not value or not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("#") and len(value) == 7:
        try:
            return tuple(int(value[i : i + 2], 16) for i in (1, 3, 5))
        except ValueError:
            return None
    m = _MCDU_COLOR_RE.fullmatch(value)
    if not m:
        return None
    return tuple(float(g) for g in m.groups())


async def _mcdu_palette() -> dict[str, tuple[float, float, float]]:
    """The live MCDU palette (/MCDUC/colors), as name -> rgb 0-255."""
    try:
        node = await FG.node("/MCDUC/colors", depth=2)
    except ToolError:
        return {}
    palette: dict[str, tuple[float, float, float]] = {}
    for color in node.get("children", []):
        channels = {
            c.get("name"): c.get("value") for c in color.get("children", [])
        }
        try:
            palette[color.get("name")] = (
                float(channels.get("r", 0)) * 255.0,
                float(channels.get("g", 0)) * 255.0,
                float(channels.get("b", 0)) * 255.0,
            )
        except (TypeError, ValueError):
            continue
    return palette


def _mcdu_name_color(
    fill: Any, stroke: Any, palette: dict[str, tuple[float, float, float]]
) -> str | None:
    """Nearest palette color name for an element's fill (or stroke)."""
    for raw in (fill, stroke):
        rgb = _mcdu_parse_color(raw)
        if rgb is None:
            continue
        if not palette:
            return None
        name = min(
            palette,
            key=lambda n: sum(
                (a - b) ** 2 for a, b in zip(rgb, palette[n])
            ),
        )
        return _MCDU_COLOR_LABELS.get(name, name)
    return None


def _mcdu_slot(x: Any, y: Any) -> tuple[Any, ...] | None:
    """Map a canvas position to (row 0-5, 'label'|'value', column)."""
    if x is None or y is None:
        return None
    if y < _MCDU_TITLE_MAX_Y:
        return ("title", None, None)
    best: tuple[float, int, str] | None = None
    for row in range(6):
        for kind, y0 in (("label", _MCDU_LABEL_Y0), ("value", _MCDU_VALUE_Y0)):
            dist = abs(float(y) - (y0 + _MCDU_ROW_PITCH * row))
            if dist <= 40 and (best is None or dist < best[0]):
                best = (dist, row, kind)
    if best is None:
        return None
    column = (
        "left"
        if float(x) < _MCDU_LEFT_MAX_X
        else "center"
        if float(x) < _MCDU_CENTER_MAX_X
        else "right"
    )
    return (best[1], best[2], column)


def _mcdu_glyph_semantics(element_id: Any) -> dict[str, Any] | None:
    """FCOM semantics for a known glyph element (SKILL.md §6.8 table)."""
    if not element_id or not isinstance(element_id, str):
        return None
    m = re.fullmatch(r"Simple_L(\d)_Arrow", element_id)
    if m:
        return {
            "char": "<",
            "place": "prepend",
            "action": "page",
            "row": int(m.group(1)) - 1,
            "col": "left",
        }
    m = re.fullmatch(r"Simple_R(\d)_Arrow", element_id)
    if m:
        return {
            "char": ">",
            "place": "append",
            "action": "page",
            "row": int(m.group(1)) - 1,
            "col": "right",
        }
    m = re.fullmatch(r"arrow(\d)L", element_id)
    if m:
        return {
            "char": "←",
            "place": "prepend",
            "action": "select",
            "row": int(m.group(1)) - 1,
            "col": "left",
        }
    m = re.fullmatch(r"arrow(\d)R", element_id)
    if m:
        return {
            "char": "→",
            "place": "append",
            "action": "select",
            "row": int(m.group(1)) - 1,
            "col": "right",
        }
    if element_id in ("PERFTO_TOSHIFT", "WIND_INSERT_star", "IRSINIT_star"):
        return {"char": "*", "place": "append", "rev_active": True}
    return None


def _mcdu_children_color(
    element: dict[str, Any],
    elements: list[dict[str, Any]],
    palette: dict[str, tuple[float, float, float]],
) -> str | None:
    """Color from a glyph's children (stroke-drawn squares, stars)."""
    path = element.get("path")
    if not path:
        return None
    prefix = path + "/"
    for other in elements:
        other_path = other.get("path")
        if other_path and other_path.startswith(prefix) and other.get("vis"):
            color = _mcdu_name_color(
                other.get("fill"), other.get("stroke"), palette
            )
            if color:
                return color
    return None


def _mcdu_box_pieces(
    glyphs: list[dict[str, Any]], elements: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Entry-box field groups: the uniform placeholder pattern.

    A box piece is a visible no-text element whose descendants include
    rect* elements (the stroke-drawn character squares, verified live
    on PERF TO and INIT A). The rect elements themselves and ancestor
    groups of other pieces are excluded -- only the deepest box group
    per field counts, so a parent/sub-group cluster (INITA_FromTo with
    its origin/destination sub-groups) yields its leaf clusters only.
    """
    candidates = []
    for e in glyphs:
        element_id = e.get("id") or ""
        path = e.get("path")
        if not path or element_id.startswith("rect"):
            continue
        prefix = path + "/"
        if any(
            (other.get("path") or "").startswith(prefix)
            and (other.get("id") or "").startswith("rect")
            and other.get("vis")
            for other in elements
        ):
            candidates.append(e)
    paths = [c["path"] for c in candidates]
    return [
        c
        for c in candidates
        if not any(
            p != c["path"] and p.startswith(c["path"] + "/") for p in paths
        )
    ]


def _mcdu_assemble(
    elements: list[dict[str, Any]],
    palette: dict[str, tuple[float, float, float]],
) -> dict[str, Any]:
    """Assemble the walked elements into the agreed JSON structure."""
    visible = [e for e in elements if e.get("vis")]
    texts = [e for e in visible if e.get("t") is not None]
    glyphs = [e for e in visible if e.get("t") is None]

    # -- header --------------------------------------------------------
    title_parts: list[tuple[float, str]] = []
    flight_number = None
    page = None
    page_total = None
    arrows = {"left": False, "right": False, "up": False, "down": False}
    temporary = False
    scratchpad = ""

    for e in texts:
        element_id = e.get("id")
        y = e.get("y")
        if element_id == "Scratchpad":
            scratchpad = e["t"]
            continue
        if y is None or y >= _MCDU_TITLE_MAX_Y:
            continue
        if element_id == "FPLN_Callsign":
            flight_number = e["t"]
        elif element_id == "Simple_PageNum":
            m = re.fullmatch(r"(\d+)\s*/\s*(\d+)", e["t"])
            if m:
                page, page_total = int(m.group(1)), int(m.group(2))
        else:
            title_parts.append((float(e.get("x") or 0), e["t"]))
    title = " ".join(t for _, t in sorted(title_parts))

    for e in visible:
        element_id = e.get("id") or ""
        if element_id == "ArrowLeft":
            arrows["left"] = True
        elif element_id == "ArrowRight":
            arrows["right"] = True
        elif element_id == "WIND_UPDOWN":
            arrows["up"] = True
            arrows["down"] = True
        elif element_id.endswith("TMPY_group"):
            temporary = True

    # -- text slots ----------------------------------------------------
    # slots[(row, kind, column)] = [(x, text, color)]
    slots: dict[tuple[Any, str, str], list[tuple[float, str, Any]]] = {}
    skip_ids = ("Scratchpad", "FPLN_Callsign", "Simple_PageNum")
    for e in texts:
        if e.get("id") in skip_ids:
            continue
        slot = _mcdu_slot(e.get("x"), e.get("y"))
        if slot is None or slot[0] == "title":
            continue
        row, kind, column = slot
        color = _mcdu_name_color(e.get("fill"), e.get("stroke"), palette)
        slots.setdefault((row, kind, column), []).append(
            (float(e.get("x") or 0), e["t"], color)
        )

    # -- glyph synthesis -----------------------------------------------
    glyph_slots: dict[tuple[Any, str, str], list[dict[str, Any]]] = {}
    for e in glyphs:
        sem = _mcdu_glyph_semantics(e.get("id"))
        if sem is None:
            continue
        if "row" in sem:
            row, kind, column = sem["row"], "value", sem["col"]
        else:
            slot = _mcdu_slot(e.get("x"), e.get("y"))
            if slot is None or slot[0] == "title":
                continue
            row, kind, column = slot
        entry = dict(sem)
        entry["_el"] = e
        glyph_slots.setdefault((row, kind, column), []).append(entry)

    # -- entry-box field groups (generic placeholder pattern) ----------
    box_slots: dict[tuple[Any, str, str], list[tuple[float, dict]]] = {}
    for box in _mcdu_box_pieces(glyphs, elements):
        slot = _mcdu_slot(box.get("x"), box.get("y"))
        if slot is None or slot[0] == "title":
            continue
        row, kind, column = slot
        box_slots.setdefault((row, kind, column), []).append(
            (float(box.get("x") or 0), box)
        )

    def _label(row: int, column: str) -> str:
        parts = sorted(slots.get((row, "label", column), []), key=lambda p: p[0])
        return "".join(p[1] for p in parts).rstrip()

    def _value(row: int, column: str) -> tuple[str, Any, dict[str, Any]]:
        text_parts = sorted(
            slots.get((row, "value", column), []), key=lambda p: p[0]
        )
        boxes = sorted(
            box_slots.get((row, "value", column), []), key=lambda b: b[0]
        )
        # Interleave text runs and box fields by canvas x (e.g. the
        # INIT FROM/TO slash between its origin/destination boxes).
        pieces = [(p[0], p[1]) for p in text_parts]
        pieces += [(x, "[ ]") for x, _ in boxes]
        pieces.sort(key=lambda p: p[0])
        text = "".join(p[1] for p in pieces).rstrip()
        color = text_parts[-1][2] if text_parts else None
        tags: dict[str, Any] = {}
        if boxes:
            tags["entry_box"] = True
            if not text_parts:
                color = _mcdu_children_color(boxes[0][1], elements, palette)
        for glyph in glyph_slots.get((row, "value", column), []):
            if glyph["place"] == "prepend":
                text = glyph["char"] + text.strip()
            else:
                text = text + glyph["char"]
            if glyph.get("action"):
                tags["action"] = glyph["action"]
            if glyph.get("rev_active"):
                tags["rev_active"] = True
        return text, color, tags

    lines = []
    for row in range(6):
        line: dict[str, Any] = {"index": row + 1}
        for column in ("left", "right"):
            value, color, tags = _value(row, column)
            slot = {
                "lsk": f"LSK{row + 1}{'L' if column == 'left' else 'R'}",
                "label": _label(row, column),
                "value": value,
                "color": color,
            }
            slot.update(tags)
            value = value.replace("@", "Δ")
            slot["value"] = value
            if column == "left" and value.endswith("Δ"):
                slot["waypoint"] = {"ident": value[:-1], "overfly": True}
            line[column] = slot
        center_label = _label(row, "center")
        center_value, center_color, center_tags = _value(row, "center")
        if center_label or center_value:
            center = {
                "label": center_label,
                "value": center_value.replace("@", "Δ"),
                "color": center_color,
            }
            center.update(center_tags)
            line["center"] = center
        lines.append(line)

    # TMPY revision prompts: the ← / * glyphs are unnamed groups gated
    # by the TMPY group (live-verified 2026-12-16, SKILL.md §6.8).
    if temporary:
        left6, right6 = lines[5]["left"], lines[5]["right"]
        if left6["value"] and not left6["value"][0] in "<←":
            left6["value"] = "←" + left6["value"]
        if right6["value"] and not right6["value"].endswith(("*", ">")):
            right6["value"] = right6["value"] + "*"
        if "ERASE" in left6["value"]:
            left6["action"] = "erase"
        if "INSERT" in right6["value"]:
            right6["action"] = "insert"

    # -- 14 x 24 text block ---------------------------------------------
    def _place(line_chars: list[str], start: int, text: str) -> None:
        for i, ch in enumerate(text):
            if 0 <= start + i < _MCDU_TEXT_WIDTH:
                line_chars[start + i] = ch

    def _blank() -> list[str]:
        return [" "] * _MCDU_TEXT_WIDTH

    def _start(column: str, text: str) -> int:
        # Mirror the canvas alignment semantics: left-anchored at 0,
        # center-anchored centered, right-anchored right-justified to
        # the line end (the elements carry alignment=right-baseline).
        if column == "left":
            return 0
        if column == "right":
            return _MCDU_TEXT_WIDTH - len(text)
        return (_MCDU_TEXT_WIDTH - len(text)) // 2

    text_lines: list[list[str]] = []
    row0 = _blank()
    # Center the title in the space left of the flight number and the
    # arrow tabs so long titles and long flight numbers coexist (the
    # real MCDU header fits both; found live on the F-PLN TMPY page).
    reserved = 0
    if flight_number:
        reserved = len(flight_number) + 1
    if arrows["left"] or arrows["right"]:
        reserved += 4
    avail = max(1, _MCDU_TEXT_WIDTH - reserved)
    if title:
        _place(row0, min(avail - len(title), max(0, (avail - len(title)) // 2)), title)
    if flight_number:
        _place(row0, max(0, 21 - len(flight_number)), flight_number)
    if arrows["left"] and arrows["right"]:
        _place(row0, 21, "<->")
    elif arrows["left"]:
        _place(row0, 21, "<")
    elif arrows["right"]:
        _place(row0, 23, ">")
    text_lines.append(row0)
    for row in range(6):
        label_line = _blank()
        value_line = _blank()
        for column in ("left", "center", "right"):
            slot = lines[row].get(column)
            if slot is None:
                continue
            _place(label_line, _start(column, slot["label"]), slot["label"])
            _place(value_line, _start(column, slot["value"]), slot["value"])
        text_lines.append(label_line)
        text_lines.append(value_line)
    pad_line = _blank()
    _place(pad_line, 0, scratchpad.replace("@", "Δ"))
    text_lines.append(pad_line)

    result = {
        "title": title,
        "flight_number": flight_number,
        "page": page,
        "page_total": page_total,
        "arrows": arrows,
        "lines": lines,
        "scratchpad": scratchpad.replace("@", "Δ"),
        "text": "\n".join("".join(l) for l in text_lines),
    }
    if temporary:
        result["temporary"] = True
    return result


@mcp.tool
async def get_mcdu_text(side: Literal["left", "right"] = "right") -> dict[str, Any]:
    """Read the MCDU screen as structured text (PM action).

    Args:
        side: "left" (Captain, MCDU1) or "right" (FO, MCDU2).

    Returns the current MCDU page in two forms: a structured mapping of
    the six LSK rows (label/value/color per slot, with FCOM glyph
    semantics -- action prompts, overfly waypoints, revision stars,
    entry boxes), and a 14-line by 24-character fixed-width text
    rendering. The header carries the title, flight number, page
    number (when rendered), and arrow state. Colors follow the
    aircraft's own MCDU palette: cyan = modifiable, amber = mandatory,
    green = active/computed, yellow = pending revision, white = labels
    and prompts. Placeholder brackets and prompt arrows are vector
    glyphs and are synthesized from their element states. Works while
    the sim is paused.
    """
    if side not in MCDU_SIDE_CANVAS:
        raise ToolError('side must be "left" or "right"')
    return await _mcdu_read(side)


async def _mcdu_read(side: str) -> dict[str, Any]:
    """Walk one MCDU canvas and assemble the screen (shared read core)."""
    canvas = MCDU_SIDE_CANVAS[side]
    script = MCDU_WALK_SCRIPT.replace("{side}", side).replace(
        "{canvas}", canvas
    )
    await FG.nasal(script)

    mirror = f"/pm/mcdu/readback/{side}"
    try:
        node = await FG.node(mirror, depth=3)
    except ToolError:
        raise ToolError(
            f"the MCDU readback mirror is missing at {mirror} -- the "
            "walk did not run. Is the A320-family aircraft loaded "
            "with its MCDU canvases up?"
        ) from None

    children = node.get("children", [])
    status = next(
        (c.get("value") for c in children if c.get("name") == "status"), None
    )
    if status != "done":
        raise ToolError(
            "the MCDU walk did not complete (mirror status "
            f"{status!r}). The canvas may not exist for this side."
        )
    elements = [
        {f.get("name"): f.get("value") for f in c.get("children", [])}
        for c in children
        if c.get("children")
    ]
    if not elements:
        raise ToolError(
            "no MCDU elements found -- is the A320-family aircraft "
            "loaded with its MCDU canvases up?"
        )
    palette = await _mcdu_palette()
    return _mcdu_assemble(elements, palette)


# --- press_mcdu_keys: key catalog, expansion, routing -----------------
#
# The aircraft splits key handling across FOUR Nasal entry points in the
# <mcdu> module (verified in Nasal/MCDU/MCDU.nas, 2026-12-17):
#   mcdu.button(btn, i)       scratchpad chars: "A".."Z", "0".."9",
#                             "DOT", "SLASH", "SP", "PLUSMINUS", "OVFY",
#                             "CLR" (backspace/dismiss), "LONGCLR" (empty).
#                             ANY OTHER STRING SENT HERE IS TYPED
#                             LITERALLY -- the tool must route exactly.
#   mcdu.lskbutton("1".."6", i) / mcdu.rskbutton("1".."6", i)
#   mcdu.arrowbutton("left"/"right"/"up"/"down", i)
#   mcdu.pagebutton(<name>, i)  lowercase names below.
# mcdu.button and mcdu.pagebutton are silent no-ops while the page is
# "MCDU" (the menu); LSKs still work there (LSK1L selects FMGC).
# Unit index i is 0-based: 0 = left/MCDU1, 1 = right/MCDU2.

_MCDU_SIDE_UNIT = {"left": 0, "right": 1}

_MCDU_PAGE_KEYS = {
    "DIR": "dirto",
    "PROG": "prog",
    "PERF": "perf",
    "INIT": "init",
    "DATA": "data",
    "F-PLN": "f-pln",
    "RAD_NAV": "radnav",
    "FUEL_PRED": "fuel-pred",
    "ATC_COMM": "atc",
    "MCDU_MENU": "mcdu",
    "AIRPORT": "airport",
    # SEC_FPLN deliberately absent: the aircraft implements no handler
    # for it (verified in source) -- excluded like EXPED for the FCU.
}

_MCDU_ARROW_KEYS = {
    "PREV_PAGE": "left",
    "NEXT_PAGE": "right",
    "UP": "up",
    "DOWN": "down",
}

# Scratchpad key names that differ from the tool's canonical spelling.
_MCDU_BUTTON_KEYS = {
    ".": "DOT",
    "/": "SLASH",
    "PLUS_MINUS": "PLUSMINUS",
    "CLR_ALL": "LONGCLR",
}

_MCDU_LSK_RE = re.compile(r"LSK([1-6])([LR])")

_MCDU_KEYS = set()
for _n in range(1, 7):
    _MCDU_KEYS.add(f"LSK{_n}L")
    _MCDU_KEYS.add(f"LSK{_n}R")
_MCDU_KEYS.update(_MCDU_PAGE_KEYS)
_MCDU_KEYS.update(_MCDU_ARROW_KEYS)
_MCDU_KEYS.update("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_MCDU_KEYS.update([".", "/", "PLUS_MINUS", "SP", "OVFY", "CLR", "CLR_ALL"])

# Items matching these patterns but not in the catalog are key-name
# typos, not scratchpad text: error instead of typing them literally.
_MCDU_NEAR_MISS = [
    re.compile(r"LSK\d[A-Z]"),
    re.compile(r"^(PREV|NEXT)_"),
    re.compile(r"^CLR"),
    re.compile(r"_(PAGE|MINUS)$"),
]

_MCDU_SCRATCHPAD_MAX = 22  # addChar silently drops beyond this (source)
_MCDU_MAX_ITEMS = 64
_MCDU_MAX_PRESSES = 200


def _mcdu_char_key(ch: str, item_idx: int, pos: int) -> str:
    """One scratchpad character -> canonical key name."""
    if ch.isascii() and ch.isalpha():
        return ch.upper()
    if ch.isdigit() and ch.isascii():
        return ch
    if ch == ".":
        return "."
    if ch == "/":
        return "/"
    if ch == " ":
        return "SP"
    if ch in ("-", "+"):
        return "PLUS_MINUS"
    raise ToolError(
        f"keys[{item_idx}] contains {ch!r} at position {pos}, which the "
        "MCDU keyboard has no key for (letters, digits, '.', '/', "
        "space, and '-' or '+' only)"
    )


def _mcdu_expand_keys(keys: list[str]) -> list[str]:
    """Expand the keys list to canonical key names, validating strictly.

    Canonical names press their key; anything else is typed
    character-by-character. All validation happens before any press.
    """
    expanded: list[str] = []
    for item_idx, item in enumerate(keys):
        if not isinstance(item, str) or item == "":
            raise ToolError(
                f"keys[{item_idx}] is empty; provide a key name or text"
            )
        if item in _MCDU_KEYS:
            expanded.append(item)
            continue
        for pattern in _MCDU_NEAR_MISS:
            if pattern.search(item):
                raise ToolError(
                    f"keys[{item_idx}] {item!r} looks like a key name "
                    "but is not in the catalog; fix the name, or split "
                    'it (e.g. ["PE", "RF"]) to type it as scratchpad text'
                )
        if len(item) > _MCDU_SCRATCHPAD_MAX:
            raise ToolError(
                f"keys[{item_idx}] is {len(item)} characters; the MCDU "
                f"scratchpad holds at most {_MCDU_SCRATCHPAD_MAX}"
            )
        for pos, ch in enumerate(item):
            expanded.append(_mcdu_char_key(ch, item_idx, pos))
    if len(expanded) > _MCDU_MAX_PRESSES:
        raise ToolError(
            f"the sequence expands to {len(expanded)} keypresses; the "
            f"maximum is {_MCDU_MAX_PRESSES}. Split into transactions."
        )
    return expanded


def _mcdu_key_call(key: str, unit: int) -> str:
    """Canonical key name -> the Nasal call that presses it."""
    m = _MCDU_LSK_RE.fullmatch(key)
    if m:
        handler = "lskbutton" if m.group(2) == "L" else "rskbutton"
        return f'mcdu.{handler}("{m.group(1)}", {unit});'
    if key in _MCDU_ARROW_KEYS:
        return f'mcdu.arrowbutton("{_MCDU_ARROW_KEYS[key]}", {unit});'
    if key in _MCDU_PAGE_KEYS:
        return f'mcdu.pagebutton("{_MCDU_PAGE_KEYS[key]}", {unit});'
    sim_name = _MCDU_BUTTON_KEYS.get(key, key)
    return f'mcdu.button("{sim_name}", {unit});'


@mcp.tool
async def press_mcdu_keys(
    keys: list[str],
    side: Literal["left", "right"] = "right",
    inter_key_ms: int = 100,
    settle_ms: int = 500,
) -> dict[str, Any]:
    """Press keys on the MCDU and return the settled screen (PM action).

    Args:
        keys: Ordered sequence of keys. Canonical key names press their
            key; any other string is typed character-by-character into
            the scratchpad. Keys: LSK1L..LSK6R; page keys DIR, PROG,
            PERF, INIT, DATA, F-PLN, RAD_NAV, FUEL_PRED, ATC_COMM,
            MCDU_MENU, AIRPORT; slew keys PREV_PAGE, NEXT_PAGE, UP,
            DOWN; characters A-Z and 0-9, '.', '/', PLUS_MINUS, SP,
            OVFY, CLR (backspace / dismiss message), CLR_ALL (empty
            the scratchpad). Case-insensitive for text. One logical
            transaction per call: type, transfer with the LSK, verify
            the returned screen.
        side: "left" (Captain, MCDU1) or "right" (FO, MCDU2). The FO's
            MCDU is the PM's own unit.
        inter_key_ms: Delay between keypresses (0-2000, default 100).
        settle_ms: Delay after the last press before reading the
            display (0-2000, default 500).

    Returns the updated screen in the get_mcdu_text format plus a
    "pressed" echo of the expanded key sequence. Works while the sim
    is paused (the MCDU renders synchronously per keystroke). Notes:
    page keys and typing are inactive on the MCDU MENU page -- press
    LSK1L first to select FMGC (the tool refuses a sequence that
    would no-op there); the menu-to-system activation takes about
    two seconds of sim time and pends while paused (the pad shows
    WAIT FOR SYSTEM RESPONSE); OVFY only works on an empty
    scratchpad; the scratchpad holds at most 22 characters.
    """
    if side not in _MCDU_SIDE_UNIT:
        raise ToolError('side must be "left" or "right"')
    if not keys:
        raise ToolError("provide at least one key")
    if len(keys) > _MCDU_MAX_ITEMS:
        raise ToolError(
            f"keys has {len(keys)} items; the maximum is "
            f"{_MCDU_MAX_ITEMS}"
        )
    inter_key_ms = max(0, min(2000, int(inter_key_ms)))
    settle_ms = max(0, min(2000, int(settle_ms)))

    expanded = _mcdu_expand_keys(keys)
    unit = _MCDU_SIDE_UNIT[side]

    # MENU-page guard: only LSKs act there; refuse a sequence that
    # would silently no-op (verified in source 2026-12-17).
    page = await FG.value(f"/MCDU[{unit}]/page")
    if page == "MCDU" and not expanded[0].startswith("LSK"):
        raise ToolError(
            "the MCDU is on the MENU page, where page keys, slew keys, "
            "and typing are inactive. Press LSK1L first to select FMGC "
            "(or another system), then navigate."
        )

    pressed: list[str] = []
    for idx, key in enumerate(expanded):
        if idx > 0 and inter_key_ms > 0:
            await asyncio.sleep(inter_key_ms / 1000.0)
        try:
            await FG.nasal(_mcdu_key_call(key, unit))
        except ToolError as exc:
            raise ToolError(
                f"press {idx + 1} of {len(expanded)} ({key}) failed: {exc}"
            ) from exc
        pressed.append(key)

    if settle_ms > 0:
        await asyncio.sleep(settle_ms / 1000.0)

    result = await _mcdu_read(side)
    result["pressed"] = pressed
    return result




# Route-manager telemetry (verified live 2026-12-15: wp[0] is the active
# TO waypoint, wp[1] the next; the ident property is named id, not ident).
ROUTE_PATHS = {
    "active": "/autopilot/route-manager/active",
    "distance_remaining_nm": "/autopilot/route-manager/distance-remaining-nm",
    "to_id": "/autopilot/route-manager/wp[0]/id",
    "to_distance_nm": "/autopilot/route-manager/wp[0]/dist",
    "to_bearing_deg": "/autopilot/route-manager/wp[0]/bearing-deg",
    "to_true_bearing_deg": "/autopilot/route-manager/wp[0]/true-bearing-deg",
    "to_eta": "/autopilot/route-manager/wp[0]/eta",
    "next_id": "/autopilot/route-manager/wp[1]/id",
    "next_distance_nm": "/autopilot/route-manager/wp[1]/dist",
    "next_bearing_deg": "/autopilot/route-manager/wp[1]/bearing-deg",
    "next_true_bearing_deg": "/autopilot/route-manager/wp[1]/true-bearing-deg",
}


async def _route_snapshot() -> dict[str, Any]:
    """TO/next waypoint telemetry and route progress (nulls without a route)."""
    raw = await FG.get_many(ROUTE_PATHS)
    return {
        "active": None if raw["active"] is None else bool(raw["active"]),
        "distance_remaining_nm": raw["distance_remaining_nm"],
        "to_waypoint": {
            "id": raw["to_id"],
            "distance_nm": raw["to_distance_nm"],
            "bearing_deg": raw["to_bearing_deg"],
            "true_bearing_deg": raw["to_true_bearing_deg"],
            "eta": raw["to_eta"],
        },
        "next_waypoint": {
            "id": raw["next_id"],
            "distance_nm": raw["next_distance_nm"],
            "bearing_deg": raw["next_bearing_deg"],
            "true_bearing_deg": raw["next_true_bearing_deg"],
        },
    }


SITUATION_PATHS = {
    "fuel_left_outer": "/consumables/fuel/tank[0]/level-lbs",
    "fuel_left_inner": "/consumables/fuel/tank[1]/level-lbs",
    "fuel_center": "/consumables/fuel/tank[2]/level-lbs",
    "fuel_right_inner": "/consumables/fuel/tank[3]/level-lbs",
    "fuel_right_outer": "/consumables/fuel/tank[4]/level-lbs",
    "baro_inhg": "/instrumentation/altimeter[0]/setting-inhg",
    "baro_hpa": "/instrumentation/altimeter[0]/setting-hpa",
    "baro_std": "/instrumentation/altimeter[0]/std",
    "baro_iesi_inhg": "/instrumentation/altimeter[6]/setting-inhg",
    "baro_iesi_hpa": "/instrumentation/altimeter[6]/setting-hpa",
    "baro_iesi_std": "/instrumentation/altimeter[6]/std",
    "baro_unit_left": "/instrumentation/altimeter/inhg-left",
    "baro_unit_right": "/instrumentation/altimeter/inhg-right",
    "qnh_sea_level_inhg": "/environment/pressure-sea-level-inhg",
    "wind_from_deg": "/environment/wind-from-heading-deg",
    "wind_speed_kt": "/environment/wind-speed-kt",
    "parking_brake": "/controls/gear/brake-parking",
    "autobrake_mode": "/controls/autobrake/mode",
    "autobrake_active": "/controls/autobrake/active",
    "autobrake_decel": "/controls/autobrake/decel-rate",
    "speedbrake_lever": "/controls/flight/speedbrake",
    "speedbrake_armed": "/controls/flight/speedbrake-arm",
    "speedbrake_lever_input": "/fdm/jsbsim/spoilers/lever-input",
    "speedbrake_deployment": "/systems/fbw/spoiler-output",
}


async def _situation_snapshot() -> dict[str, Any]:
    """Fuel, baros, weather, and route distance — the approach briefing."""
    raw = await FG.get_many(SITUATION_PATHS)
    tanks = [
        raw["fuel_left_outer"],
        raw["fuel_left_inner"],
        raw["fuel_center"],
        raw["fuel_right_inner"],
        raw["fuel_right_outer"],
    ]
    known = [t for t in tanks if t is not None]
    qnh_hpa = None
    if raw["qnh_sea_level_inhg"] is not None:
        qnh_hpa = int(
            round(_as_float(raw["qnh_sea_level_inhg"], "QNH") * 33.8639)
        )
    return {
        "fuel": {
            "tanks_lbs": tanks,
            "total_lbs": sum(known) if known else None,
        },
        "baro": {
            "inHg": raw["baro_inhg"],
            "hPa": _hpa_round(raw["baro_hpa"]),
            "std": bool(raw["baro_std"]),
            "iesi_inHg": raw["baro_iesi_inhg"],
            "iesi_hPa": _hpa_round(raw["baro_iesi_hpa"]),
            "iesi_std": bool(raw["baro_iesi_std"]),
            "unit_left": _baro_unit_label(raw["baro_unit_left"]),
            "unit_right": _baro_unit_label(raw["baro_unit_right"]),
        },
        "qnh_sea_level_inHg": raw["qnh_sea_level_inhg"],
        "qnh_sea_level_hPa": qnh_hpa,
        "wind": {"from_deg": raw["wind_from_deg"], "speed_kt": raw["wind_speed_kt"]},
        "parking_brake": bool(raw["parking_brake"]),
        "autobrake": {
            "mode": AUTOBRAKE_LABELS.get(
                raw["autobrake_mode"], raw["autobrake_mode"]
            ),
            "active": bool(raw["autobrake_active"]),
            "deceleration": raw["autobrake_decel"],
        },
        "speedbrake": {
            "lever": raw["speedbrake_lever"],
            "armed": bool(raw["speedbrake_armed"]),
            "lever_input": raw["speedbrake_lever_input"],
            "deployment": raw["speedbrake_deployment"],
        },
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    global FG

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--fg-url",
        default=os.getenv("FG_HTTP", "http://127.0.0.1:8080"),
        help="FlightGear HTTP base URL (default: %(default)s)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.getenv("FG_TIMEOUT", "10")),
        help="seconds FlightGear has to answer each HTTP request "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve Streamable HTTP instead of stdio",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("MCP_HOST", "127.0.0.1"),
        help="HTTP bind address with --http (default: %(default)s)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("MCP_PORT", "8765")),
        help="HTTP port with --http (default: %(default)s)",
    )
    args = parser.parse_args()

    FG = FgLink(args.fg_url, timeout=args.timeout)

    if args.http:
        mcp.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            show_banner=True,
        )
    else:
        mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
