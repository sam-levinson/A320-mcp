#!/usr/bin/env python3
"""fg_pm.py -- a small FlightGear A320 pilot-monitoring MCP server.

This server exposes a deliberately narrow set of pilot-monitoring (PM) actions
over MCP: reading the aircraft state, setting FCU targets, tuning radios, and
setting the transponder. The human remains pilot flying; there are no tools
here for stick, throttles, rudder, brakes, gear, or flaps.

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


class FgLink:
    """Thin async client for FlightGear's /json and /run.cgi endpoints."""

    def __init__(self, base_url: str, timeout: float = 2.0) -> None:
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


FG = FgLink(FG_HTTP)

INSTRUCTIONS = """\
You are the pilot monitoring (PM) for an Airbus A320 in FlightGear.

The human is pilot flying (PF) and owns the stick, throttles, rudder, brakes,
gear, and flaps. Use these tools only for PM duties: reading state, setting FCU
targets, tuning radios, and setting the transponder.

Before changing anything, call get_state if you do not already know the current
mode and targets. After every change, read the returned state back and report
what actually happened. Never claim a mode is engaged unless the returned state
shows it. If a managed mode is unavailable (for example, no flight plan or no
CRZ/cost index), say so and offer the selected-mode alternative. Prefer selected
modes for explicit targets, because managed targets come from the FMGC.

Be concise and use standard Airbus phraseology: "Speed 250 selected", "Heading
280 selected", "Altitude 24000", "Squawk 4271, altitude", and so on.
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
    "flap_norm": "/surface-positions/flap-pos-norm",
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
                  attitude, gear/flap position, master warning/caution
      fcu      -- speed/heading/altitude/vertical targets, managed/selected
                  state, engaged lateral/vertical modes, AP/FD/A-THR
                  engagement, and FMA texts
      radios   -- COM1/2/3, NAV1/2, transponder code and mode
    """
    sim, flight, fcu, radios = await asyncio.gather(
        FG.get_many(SIM_PATHS),
        FG.get_many(FLIGHT_PATHS),
        _fcu_snapshot(),
        _radio_snapshot(),
    )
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

    FG = FgLink(args.fg_url)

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
