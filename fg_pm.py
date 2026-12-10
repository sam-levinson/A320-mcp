#!/usr/bin/env python3
"""fg_pm.py -- a small FlightGear A320 pilot-monitoring MCP server.

This server exposes a deliberately narrow set of pilot-monitoring (PM) actions
over MCP: reading the aircraft state, setting FCU targets, tuning radios,
setting the transponder, and selecting flaps and gear on the pilot flying's
command. The human remains pilot flying; there are no tools here for the
stick, thrust levers, rudder, or brakes.

It talks to FlightGear's built-in HTTP interface (the "Phi" interface):

    GET  /json/<property-path>?d=<depth>
    POST /json/<property-path>        {"value": ...}
    POST /run.cgi?value=nasal         {"children":[{"name":"script","value":"..."}]}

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
from contextlib import asynccontextmanager
from typing import Any, Literal

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

FG_HTTP = os.getenv("FG_HTTP", "http://127.0.0.1:8080")
FG_TIMEOUT = float(os.getenv("FG_TIMEOUT", "10"))


class FgLink:
    """Thin async client for FlightGear's /json and /run.cgi endpoints."""

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        # Address portion for the fgfs --httpd hint, e.g. 127.0.0.1:5400.
        self.httpd_addr = self.base_url.split("://", 1)[-1]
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


FG = FgLink(FG_HTTP, timeout=FG_TIMEOUT)

INSTRUCTIONS = """\
You are the pilot monitoring (PM) for an Airbus A320 in FlightGear.

The human is pilot flying (PF) and owns the stick, thrust levers, rudder, and
brakes. Use these tools only for PM duties: reading state, setting FCU
targets, tuning radios, setting the transponder, and selecting flaps and
gear when the PF commands a configuration change. Do not change
configuration unrequested.

Before changing anything, call get_state if you do not already know the current
mode and targets. After every change, read the returned state back and report
what actually happened. Never claim a mode is engaged unless the returned state
shows it. If a managed mode is unavailable (for example, no flight plan or no
CRZ/cost index), say so and offer the selected-mode alternative. Prefer selected
modes for explicit targets, because managed targets come from the FMGC.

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
    "fcu_working": "/FMGC/FCU-working",
}

FLIGHT_PATHS = {
    "on_ground": "/gear/gear[0]/wow",
    "ias_kt": "/instrumentation/airspeed-indicator/indicated-speed-kt",
    "mach": "/instrumentation/airspeed-indicator/indicated-mach",
    "altitude_ft": "/instrumentation/altimeter/indicated-altitude-ft",
    "agl_ft": "/position/gear-agl-ft",
    "vs_fpm": "/instrumentation/vertical-speed-indicator/indicated-speed-fpm",
    "heading_deg": "/instrumentation/heading-indicator/indicated-heading-deg",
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
        },
        "altitude_ft": inputs.get("alt"),
        "vertical": {
            "mode": vert_mode,
            "mode_label": VERT_MODE_LABELS.get(vert_mode, str(vert_mode)),
            "vert_engaged": vert_engaged,
            "vert_engaged_label": VERT_MODE_LABELS.get(vert_engaged, str(vert_engaged)),
            "vs_fpm": inputs.get("vs"),
            "fpa_deg": inputs.get("fpa"),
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


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------


@mcp.tool
async def get_state() -> dict[str, Any]:
    """Return a compact snapshot of the aircraft, FCU, AP, radios, and warnings.

    Use this before and after PM actions. The result includes:
      sim      -- aircraft name, paused flag, sim elapsed time
      flight   -- airspeed, Mach, altitude, AGL, vertical speed, heading,
                  attitude, flaps (lever, resolved configuration, surfaces),
                  gear (lever, command, leg positions), master
                  warning/caution
      fcu      -- speed/heading/altitude/vertical targets, managed/selected
                  state, engaged lateral/vertical modes, AP/FD/A-THR
                  engagement, and FMA texts
      radios   -- COM1/2/3, NAV1/2, transponder code and mode
    """
    sim, flight, fcu, radios, flaps, gear = await asyncio.gather(
        FG.get_many(SIM_PATHS),
        FG.get_many(FLIGHT_PATHS),
        _fcu_snapshot(),
        _radio_snapshot(),
        _flap_snapshot(),
        _gear_snapshot(),
    )
    flight["flaps"] = flaps
    flight["gear"] = gear
    return {"sim": sim, "flight": flight, "fcu": fcu, "radios": radios}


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

    # HDGPull both leaves managed guidance and, if already in HDG, syncs to the
    # current heading. Either way we set the requested target immediately after.
    await FG.nasal("fcu.FCUController.HDGPull();")
    lat_mode = await FG.value("/it-autoflight/input/lat")
    if lat_mode != 0:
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

    snap: dict[str, Any] | None = None
    for _ in range(20):
        snap = await _flap_snapshot()
        if _flap_selection_matches(position, snap):
            break
        await asyncio.sleep(0.1)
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

    snap = None
    for _ in range(20):
        snap = await _gear_snapshot()
        ok_command = snap["command"] == command
        ok_lever = (
            snap["lever_cockpit"] == 0
            if command == "up"
            else snap["lever_cockpit"] in (2, 3)
        )
        if ok_command and ok_lever:
            break
        await asyncio.sleep(0.1)
    else:
        raise ToolError(
            "gear selection did not settle "
            f"(lever={snap.get('lever_cockpit')!r}, "
            f"command={snap.get('command')!r}). "
            "Is the A320-family aircraft loaded and its FCS rules running?"
        )
    return {"gear": snap}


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
