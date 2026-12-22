"""Mock FlightGear HTTP server for the fg_pm.py test suite.

Models enough of the A320-family property tree and Nasal entry points to
exercise every MCP tool offline:

- A raw property store (what Nasal and direct POSTs write)
- "FCS rule" derived properties that only refresh while the sim is
  unpaused — the pause-trap semantics verified live on 2026-12-10:
  Nasal executes and raw writes latch while paused, but derived chains
  stay frozen until unpause
- A Nasal interpreter for the fixed commands fg_pm.py emits, including
  the gear lever latch (controls.gearDown), the flap 1+F flip-flop
  edges, the APPR/LOC arm/disarm branches, the autopilot FBW gate, and
  the autobrake arming preconditions

Mock precondition knobs (not real aircraft properties) let tests exercise
failure paths: /mock/wp-valid, /mock/crz-set, /mock/cost-index-set,
/mock/fbw-ok.

POLICY: keep this mock and tests/test_fg_pm.py current with every tool
change — new tools, improvements, and especially bug fixes get their
tests in the same change. A tool change that lands without its mock test
is incomplete.
"""

import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, unquote

INHG_TO_HPA = 33.8639  # the constant FMGC-b.nas itself uses

GUI_MODES = ["OFF", "STANDBY", "TEST", "GROUND", "ON", "ALTITUDE"]

# A valid 1x1 transparent PNG: what the mock /screenshot endpoint serves.
# The real FlightGear returns ~55 KB ND renders from the same call.
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

# MCDU mirror fixtures (the walk's output contract; field keys match
# what the Nasal walk writes: id, t, vis, fill, stroke, x, y, path).
# Unit 1: the INIT A page as live-verified 2026-12-16 (V-speeds empty).
MCDU_INIT_FIXTURE = [
    {"id": "Simple_Title", "t": "INIT", "vis": 1, "fill": "rgb(255,255,255)", "x": 517.0, "y": 44.0},
    {"id": "ArrowLeft", "vis": 1, "x": 936.0, "y": 47.0},
    {"id": "ArrowRight", "vis": 1, "x": 975.0, "y": 47.0},
    {"id": "Simple_L1S", "t": "CO RTE", "vis": 1, "fill": "rgb(255,255,255)", "x": 93.0, "y": 109.0},
    {"id": "Simple_R1S", "t": "FROM/TO", "vis": 1, "fill": "rgb(255,255,255)", "x": 932.0, "y": 109.0},
    {"id": "Simple_L1", "t": "NONE", "vis": 1, "fill": "rgb(22,153,182)", "x": 111.0, "y": 160.0},
    {"id": "Simple_R1", "t": "KPHL/KRDU", "vis": 1, "fill": "rgb(22,153,182)", "x": 914.0, "y": 160.0},
    {"id": "Simple_L2S", "t": "ALTN/CO RTE", "vis": 1, "fill": "rgb(255,255,255)", "x": 93.0, "y": 227.0},
    {"id": "Simple_L2", "t": "KGSO", "vis": 1, "fill": "rgb(22,153,182)", "x": 111.0, "y": 278.0},
    {"id": "Simple_L3S", "t": "FLT NBR", "vis": 1, "fill": "rgb(255,255,255)", "x": 93.0, "y": 345.0},
    {"id": "Simple_L3", "t": "14", "vis": 1, "fill": "rgb(22,153,182)", "x": 111.0, "y": 397.0},
    {"id": "Simple_R3", "t": "IRS INIT ", "vis": 1, "fill": "rgb(255,255,255)", "x": 914.0, "y": 397.0},
    {"id": "Simple_R4", "t": "WIND ", "vis": 1, "fill": "rgb(255,255,255)", "x": 914.0, "y": 515.0},
    {"id": "Simple_L5S", "t": "COST INDEX", "vis": 1, "fill": "rgb(255,255,255)", "x": 93.0, "y": 582.0},
    {"id": "Simple_R5S", "t": "TROPO", "vis": 1, "fill": "rgb(255,255,255)", "x": 932.0, "y": 582.0},
    {"id": "Simple_L5", "t": "20", "vis": 1, "fill": "rgb(22,153,182)", "x": 111.0, "y": 633.0},
    {"id": "Simple_R5", "t": "43590", "vis": 1, "fill": "rgb(22,153,182)", "x": 914.0, "y": 633.0},
    {"id": "Simple_L6S", "t": "CRZ FL/TEMP", "vis": 1, "fill": "rgb(255,255,255)", "x": 93.0, "y": 700.0},
    {"id": "Simple_R6S", "t": "GND TEMP", "vis": 1, "fill": "rgb(255,255,255)", "x": 932.0, "y": 700.0},
    {"id": "Simple_L6", "t": "FL340/-49°", "vis": 1, "fill": "rgb(22,153,182)", "x": 111.0, "y": 758.0},
    {"id": "Simple_R6", "t": "15°", "vis": 1, "fill": "rgb(22,153,182)", "x": 914.0, "y": 758.0},
    {"id": "Scratchpad", "vis": 1, "fill": "rgb(255,255,255)", "x": 213.0, "y": 821.0},
]

# Unit 2: the MCDU MENU page (live-verified 2026-12-15).
MCDU_MENU_FIXTURE = [
    {"id": "Simple_Title", "t": "MCDU MENU", "vis": 1, "fill": "rgb(255,255,255)", "x": 517.0, "y": 44.0},
    {"id": "Simple_L1", "t": " FMGC", "vis": 1, "fill": "rgb(255,255,255)", "x": 111.0, "y": 160.0},
    {"id": "Simple_L2", "t": " ATSU", "vis": 1, "fill": "rgb(255,255,255)", "x": 111.0, "y": 278.0},
    {"id": "Simple_L3", "t": " AIDS", "vis": 1, "fill": "rgb(255,255,255)", "x": 111.0, "y": 397.0},
    {"id": "Simple_L4", "t": " CFDS", "vis": 1, "fill": "rgb(255,255,255)", "x": 111.0, "y": 515.0},
    {"id": "Scratchpad", "vis": 1, "fill": "rgb(255,255,255)", "x": 213.0, "y": 821.0},
]


class MockFG:
    """A tiny FlightGear: raw properties, derived FCS rules, Nasal actions."""

    # Paths computed on read (frozen while paused, per the pause trap)
    DERIVED = [
        "/controls/flight/flaps-input",
        "/controls/flight/flaps-pos",
        "/controls/flight/flaps-cmd",
        "/controls/flight/slats-cmd",
        "/controls/gear/lever",
        "/it-autoflight/output/ap1",
        "/it-autoflight/output/ap2",
        "/it-autoflight/output/athr",
        "/it-autoflight/output/fd1",
        "/it-autoflight/output/fd2",
        "/it-autoflight/output/lat",
        "/it-autoflight/output/vert",
        "/it-autoflight/output/loc-arm",
        "/it-autoflight/output/gs-arm",
        "/it-autoflight/output/lnav-arm",
        "/it-autoflight/text/lat",
        "/it-autoflight/text/spd",
        "/it-autoflight/text/vert",
        "/instrumentation/altimeter[0]/setting-hpa",
        "/instrumentation/altimeter[6]/setting-hpa",
        "/sim/gui/dialogs/radios/transponder-mode",
        "/fdm/jsbsim/spoilers/lever-input",
        "/fdm/jsbsim/spoilers/main-gear-or",
        "/fdm/jsbsim/spoilers/main-gear-and",
        "/fdm/jsbsim/spoilers/auto-speedbrake",
        "/fdm/jsbsim/spoilers/lever-cmd",
        "/fdm/jsbsim/spoilers/max-spoiler",
        "/systems/fbw/spoiler-output",
    ]

    def __init__(self) -> None:
        self._props: dict[str, object] = {}
        self._derived_cache: dict[str, object] = {}
        self._server = None
        self._thread = None
        self._flaps_input_last = 0
        self._one_f_enable = 0
        self._auto_sb = 0.0
        self.last_canvasindex = None
        self.mcdu_keys_pressed: list[tuple[str, str, int]] = []

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()
        self.reset()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()

    def reset(self) -> None:
        """Cold-and-dark-but-powered A320, parked."""
        self._props = {
            "/sim/aircraft": "A320neo-PW",
            "/sim/aircraft-dir": "/mock/a320",
            "/sim/freeze/master": False,
            "/sim/time/elapsed-sec": 100.0,
            # Sim clock: frozen while paused, rate-scaled by /sim/speed-up.
            # Values observed live 2026-12-15 (sim in cruise to KRDU).
            "/sim/time/gmt": "2026-12-14T21:10:50",
            "/sim/time/gmt-string": "21:10:50",
            "/sim/speed-up": 1,
            # Clock: ND chrono and ET counter (state-selector interfaces;
            # see Nasal/Panels/clock.nas for the listeners)
            "/instrumentation/efis[1]/inputs/CHRONO": 0,
            "/instrumentation/ndchrono[1]/elapsetime-sec": 0,
            "/instrumentation/ndchrono[1]/text": "00:00",
            "/instrumentation/clock/et/et-selector": 1,
            "/instrumentation/clock/et/elapsetime-sec": 0,
            "/instrumentation/clock/et/elapsed-string": "00:00",
            "/instrumentation/clock/indicated-string": "21:10:50",
            "/FMGC/FCU-working": True,
            # FCU inputs
            "/it-autoflight/input/kts": 250,
            "/it-autoflight/input/mach": 0.78,
            "/it-autoflight/input/kts-mach": False,
            "/it-autoflight/input/spd-managed": True,
            "/it-autoflight/input/kts-preview": 250,
            "/it-autoflight/input/mach-preview": 0.78,
            "/it-autoflight/input/hdg": 280,
            "/it-autoflight/input/lat": 9,
            "/it-autoflight/input/alt": 24000,
            "/it-autoflight/input/vert": 9,
            "/it-autoflight/input/vs": 0,
            "/it-autoflight/input/fpa": 0.0,
            "/it-autoflight/internal/managed-mode-on": False,
            "/it-autoflight/input/ap1": False,
            "/it-autoflight/input/ap2": False,
            "/it-autoflight/input/athr": False,
            "/it-autoflight/input/fd1": True,
            "/it-autoflight/input/fd2": True,
            "/it-autoflight/custom/show-spd": False,
            "/it-autoflight/custom/show-hdg": False,
            "/it-autoflight/custom/trk-fpa": False,
            "/it-autoflight/output/vs-fcu-display": "",
            # Flight
            "/gear/gear[0]/wow": True,
            "/gear/gear[0]/position-norm": 1.0,
            "/instrumentation/airspeed-indicator/indicated-speed-kt": 0.0,
            "/instrumentation/airspeed-indicator/indicated-mach": 0.0,
            "/instrumentation/altimeter/indicated-altitude-ft": 40.0,
            "/position/gear-agl-ft": 40.0,
            "/instrumentation/vertical-speed-indicator/indicated-speed-fpm": 0.0,
            # Live heading sources: magnetic (what the ND shows and the
            # FMGC steers) plus true. The generic heading-indicator
            # instrument is not modeled in the A320-family and would
            # freeze at spawn (found live 2026-12-15).
            "/orientation/heading-magnetic-deg": 280.0,
            "/orientation/heading-deg": 270.5,
            "/instrumentation/heading-indicator/indicated-heading-deg": 98.739103,
            "/orientation/pitch-deg": 0.0,
            "/orientation/roll-deg": 0.0,
            "/surface-positions/flap-pos-norm": 0.0,
            "/ECAM/warnings/master-warning-light": False,
            "/ECAM/warnings/master-caution-light": False,
            # Flaps FCS
            "/controls/flight/flaps": 0.0,
            "/options/maxflap": 35,
            "/fdm/jsbsim/fcs/flap-pos-deg": 0.0,
            "/fdm/jsbsim/fcs/slat-pos-deg": 0.0,
            # Gear
            "/controls/gear/lever-cockpit": 3,
            "/fdm/jsbsim/position/wow": True,
            "/fdm/jsbsim/gear/unit[0]/pos-norm": 1.0,
            "/fdm/jsbsim/gear/unit[1]/pos-norm": 1.0,
            "/fdm/jsbsim/gear/unit[2]/pos-norm": 1.0,
            # Radios
            "/instrumentation/comm[0]/frequencies/selected-mhz": 118.5,
            "/instrumentation/comm[1]/frequencies/selected-mhz": 121.4,
            "/instrumentation/comm[2]/frequencies/selected-mhz": 123.2,
            "/instrumentation/nav[0]/frequencies/selected-mhz": 110.3,
            "/instrumentation/nav[1]/frequencies/selected-mhz": 113.6,
            "/instrumentation/nav[0]/radials/selected-deg": 90.0,
            "/instrumentation/nav[2]/radials/selected-deg": 90.0,
            "/instrumentation/nav[3]/radials/selected-deg": 90.0,
            "/systems/atc/transponder-code": "2000",
            "/instrumentation/transponder/id-code": 2000,
            "/instrumentation/transponder/inputs/knob-mode": 1,
            "/systems/electrical/outputs/transponder": 28.0,
            # Baro (main and IESI standby)
            "/instrumentation/altimeter[0]/setting-inhg": 29.92,
            "/instrumentation/altimeter[0]/std": False,
            "/instrumentation/altimeter[0]/oldqnh": 29.92,
            "/instrumentation/altimeter[6]/setting-inhg": 29.92,
            "/instrumentation/altimeter[6]/std": False,
            "/instrumentation/altimeter[6]/oldqnh": 29.92,
            "/instrumentation/altimeter/inhg-left": 0,
            "/instrumentation/altimeter/inhg-right": 0,
            "/environment/pressure-sea-level-inhg": 29.91,
            "/environment/wind-from-heading-deg": 0.0,
            "/environment/wind-speed-kt": 5.0,
            # Fuel
            "/consumables/fuel/tank[0]/level-lbs": 1000.0,
            "/consumables/fuel/tank[1]/level-lbs": 3000.0,
            "/consumables/fuel/tank[2]/level-lbs": 500.0,
            "/consumables/fuel/tank[3]/level-lbs": 3000.0,
            "/consumables/fuel/tank[4]/level-lbs": 1000.0,
            # Route
            "/autopilot/route-manager/distance-remaining-nm": 42.0,
            # Waypoint telemetry (live-verified shapes: the ident property
            # is named id; wp[0] is the active TO waypoint)
            "/autopilot/route-manager/active": True,
            "/autopilot/route-manager/wp[0]/id": "ESELL",
            "/autopilot/route-manager/wp[0]/dist": 2.25,
            "/autopilot/route-manager/wp[0]/bearing-deg": 267.3,
            "/autopilot/route-manager/wp[0]/true-bearing-deg": 257.6,
            "/autopilot/route-manager/wp[0]/eta": "0:26",
            "/autopilot/route-manager/wp[1]/id": "KRDU-23L",
            "/autopilot/route-manager/wp[1]/dist": 24.6,
            "/autopilot/route-manager/wp[1]/bearing-deg": 239.0,
            "/autopilot/route-manager/wp[1]/true-bearing-deg": 229.5,
            # EFIS control panels (efis[0] = Captain, efis[1] = FO),
            # defaults per property-tree-setup.nas
            "/instrumentation/efis[0]/nd/display-mode": "NAV",
            "/instrumentation/efis[0]/inputs/range-nm": 20,
            "/instrumentation/efis[0]/inputs/CSTR": False,
            "/instrumentation/efis[0]/inputs/wpt": False,
            "/instrumentation/efis[0]/inputs/VORD": False,
            "/instrumentation/efis[0]/inputs/NDB": False,
            "/instrumentation/efis[0]/inputs/arpt": False,
            "/instrumentation/efis[0]/inputs/tfc": False,
            "/instrumentation/efis[0]/inputs/DME": False,
            "/instrumentation/efis[0]/input/lh-vor-adf": 0,
            "/instrumentation/efis[0]/input/rh-vor-adf": 0,
            "/instrumentation/efis[1]/nd/display-mode": "NAV",
            "/instrumentation/efis[1]/inputs/range-nm": 20,
            "/instrumentation/efis[1]/inputs/CSTR": False,
            "/instrumentation/efis[1]/inputs/wpt": False,
            "/instrumentation/efis[1]/inputs/VORD": False,
            "/instrumentation/efis[1]/inputs/NDB": False,
            "/instrumentation/efis[1]/inputs/arpt": False,
            "/instrumentation/efis[1]/inputs/tfc": False,
            "/instrumentation/efis[1]/inputs/DME": False,
            "/instrumentation/efis[1]/input/lh-vor-adf": 0,
            "/instrumentation/efis[1]/input/rh-vor-adf": 0,
            # Autobrake / brakes
            "/controls/autobrake/mode": 0,
            "/controls/autobrake/active": False,
            "/controls/autobrake/decel-rate": 0.0,
            "/controls/gear/brake-parking": False,
            "/velocities/groundspeed-kt": 0.0,
            # Speedbrake / spoilers (a320-spoilers.xml)
            "/controls/flight/speedbrake": 0.0,
            "/controls/flight/speedbrake-arm": False,
            "/systems/fadec/control-1/detent": 1,
            "/systems/fadec/control-2/detent": 1,
            "/systems/fbw/fmgc/enabled": True,
            "/fdm/jsbsim/gear/unit[1]/WOW": True,
            "/fdm/jsbsim/gear/unit[2]/WOW": True,
            # MCDU color palette (mirrors the setprop block in the MCDU Nasal)
            "/MCDUC/colors/wht/r": 1.0, "/MCDUC/colors/wht/g": 1.0, "/MCDUC/colors/wht/b": 1.0,
            "/MCDUC/colors/grn/r": 0.0509, "/MCDUC/colors/grn/g": 0.7529, "/MCDUC/colors/grn/b": 0.2941,
            "/MCDUC/colors/blu/r": 0.0901, "/MCDUC/colors/blu/g": 0.6039, "/MCDUC/colors/blu/b": 0.7176,
            "/MCDUC/colors/amb/r": 0.7333, "/MCDUC/colors/amb/g": 0.3800, "/MCDUC/colors/amb/b": 0.0,
            "/MCDUC/colors/yel/r": 0.9333, "/MCDUC/colors/yel/g": 0.9333, "/MCDUC/colors/yel/b": 0.0,
            "/MCDUC/colors/mag/r": 0.6902, "/MCDUC/colors/mag/g": 0.3333, "/MCDUC/colors/mag/b": 0.7541,
            # MCDU unit state (page property drives the MENU-page guard)
            "/MCDU[0]/page": "INITA",
            "/MCDU[1]/page": "INITA",
            # Mock precondition knobs (not real aircraft properties)
            "/mock/wp-valid": True,
            "/mock/crz-set": True,
            "/mock/cost-index-set": True,
            "/mock/fbw-ok": True,
        }
        self._derived_cache = {}
        self._flaps_input_last = 0
        self._one_f_enable = 0
        self._auto_sb = 0.0
        self.last_canvasindex = None
        self.mcdu_keys_pressed = []
        # Default MCDU mirror fixtures: the walk is no-op'd in the mock,
        # so its output contract is seeded (INIT A on MCDU1, the MENU
        # page on MCDU2 — values match the live-verified walks).
        self.seed_mcdu_mirror("left", MCDU_INIT_FIXTURE)
        self.seed_mcdu_mirror("right", MCDU_MENU_FIXTURE)
        self._derive_all()

    # -- test-side helpers --------------------------------------------------

    def set_prop(self, path: str, value: object) -> None:
        self._props[path] = value

    def get_prop(self, path: str):
        """Resolve like the tools see it: derived paths honor the pause."""
        return self.resolve(path)

    def _children_payload(self, prefix: str, depth: int) -> list:
        """Children of a container, recursively to `depth` levels."""
        known = set(self._props) | set(self.DERIVED)
        names = sorted(
            {k[len(prefix):].split("/")[0] for k in known if k.startswith(prefix)}
        )
        out = []
        for name in names:
            child = {"name": name, "value": self.resolve(prefix + name)}
            if depth > 1:
                sub = self._children_payload(prefix + name + "/", depth - 1)
                if sub:
                    child["children"] = sub
            out.append(child)
        return out

    def seed_mcdu_mirror(self, side: str, elements: list) -> None:
        """Seed /pm/mcdu/readback/{side} as the MCDU walk would write it.

        The mock no-ops the real walk script (it is flight-test-verified
        live, never emulated here); tests seed its output contract
        directly. Elements are dicts of field -> value with keys from
        {id, t, vis, fill, stroke, x, y, path}.
        """
        base = f"/pm/mcdu/readback/{side}"
        for k in [k for k in self._props if k.startswith(base + "/")]:
            del self._props[k]
        self._props[f"{base}/status"] = "done"
        self._props[f"{base}/count"] = len(elements)
        for i, el in enumerate(elements):
            for field, value in el.items():
                if value is not None:
                    self._props[f"{base}/e[{i}]/{field}"] = value

    # -- property resolution -------------------------------------------------

    def resolve(self, path: str):
        if path in self.DERIVED:
            if self._props.get("/sim/freeze/master"):
                return self._derived_cache.get(path)
            value = self._compute(path)
            self._derived_cache[path] = value
            return value
        return self._props.get(path)

    def _derive_all(self) -> None:
        for path in self.DERIVED:
            self._derived_cache[path] = self._compute(path)

    def _compute(self, path: str):
        p = self._props

        if path == "/controls/flight/flaps-input":
            f = float(p["/controls/flight/flaps"])
            if f >= 0.8:
                return 4
            if f >= 0.6:
                return 3
            if f >= 0.4:
                return 2
            if f >= 0.2:
                return 1
            return 0

        if path == "/controls/flight/flaps-pos":
            fi = self._compute("/controls/flight/flaps-input")
            ias = float(
                p["/instrumentation/airspeed-indicator/indicated-speed-kt"]
            )
            if fi == 0:
                self._one_f_enable = 0
                result = 0
            elif fi == 1:
                # The 1+F flip-flop (a320-fcs.xml semantics)
                if ias >= 210:
                    self._one_f_enable = 0
                elif (self._flaps_input_last == 0 and ias <= 100) or (
                    self._flaps_input_last >= 2 and ias < 210
                ):
                    self._one_f_enable = 1
                result = 2 if self._one_f_enable else 1
            else:
                result = {2: 3, 3: 4, 4: 5}[fi]
            self._flaps_input_last = fi
            return result

        if path == "/controls/flight/flaps-cmd":
            pos = self._compute("/controls/flight/flaps-pos")
            degrees = {0: 0.0, 1: 0.0, 2: 10.0, 3: 15.0, 4: 20.0, 5: 40.0}[pos]
            if pos == 5:
                degrees = min(degrees, float(p["/options/maxflap"]))
            return degrees

        if path == "/controls/flight/slats-cmd":
            fi = self._compute("/controls/flight/flaps-input")
            return {0: 0.0, 1: 18.0, 2: 22.0, 3: 22.0, 4: 27.0}[fi]

        if path == "/controls/gear/lever":
            return 0 if int(p["/controls/gear/lever-cockpit"]) <= 1 else 1

        if path.startswith("/it-autoflight/output/"):
            name = path.rsplit("/", 1)[1]
            fbw_ok = bool(p["/mock/fbw-ok"])
            fd_or_ap = bool(p["/it-autoflight/input/fd1"]) or bool(
                p["/it-autoflight/input/fd2"]
            ) or bool(p["/it-autoflight/input/ap1"]) or bool(
                p["/it-autoflight/input/ap2"]
            )
            if name in ("ap1", "ap2", "athr"):
                return bool(p[f"/it-autoflight/input/{name}"]) and fbw_ok
            if name in ("fd1", "fd2"):
                return bool(p[f"/it-autoflight/input/{name}"])
            if name == "lat":
                # The real input/lat listener: engage only airborne with
                # FD/AP; on the ground it runs the arm path instead.
                if not fd_or_ap or bool(p["/fdm/jsbsim/position/wow"]):
                    return 9
                lat_in = int(p["/it-autoflight/input/lat"])
                # setLatMode(3) engages HDG HLD through output 0 with
                # FMA "HDG" (FMGC-b.nas) — identical engagement to mode 0.
                return 0 if lat_in == 3 else lat_in
            if name == "vert":
                # The input/vert listener: engage only airborne with
                # FD/AP; on the ground it runs the arm path instead.
                if not fd_or_ap or bool(p["/fdm/jsbsim/position/wow"]):
                    return 9
                vert_in = int(p["/it-autoflight/input/vert"])
                if vert_in in (4, 8):
                    # Both open (ALTPull) and managed (ALTPush) engage
                    # through the FLCH machinery per FMGC-b.nas; a window
                    # within 250 ft captures immediately (ALT CAP).
                    alt_diff = float(
                        p["/it-autoflight/input/alt"]
                    ) - float(
                        p["/instrumentation/altimeter/indicated-altitude-ft"]
                    )
                    if abs(alt_diff) >= 250:
                        return 4  # FLCH engaged
                    return 0  # ALT CAP
                return vert_in
            if name == "loc-arm":
                lat = int(p["/it-autoflight/input/lat"])
                vert = int(p["/it-autoflight/input/vert"])
                return lat == 2 or vert == 2
            if name == "gs-arm":
                return int(p["/it-autoflight/input/vert"]) == 2
            if name == "lnav-arm":
                return False

        if path.startswith("/it-autoflight/text/"):
            name = path.rsplit("/", 1)[1]
            if name == "lat":
                out_lat = self._compute("/it-autoflight/output/lat")
                return {0: "HDG", 1: "LNAV", 2: "LOC"}.get(out_lat, "")
            if name == "vert":
                out_vert = self._compute("/it-autoflight/output/vert")
                if out_vert == 4:
                    # FLCH: SPD CLB/SPD DES (open) or CLB/DES (managed)
                    alt_diff = float(
                        p["/it-autoflight/input/alt"]
                    ) - float(
                        p["/instrumentation/altimeter/indicated-altitude-ft"]
                    )
                    if bool(p.get("/it-autoflight/internal/managed-mode-on")):
                        return "CLB" if alt_diff >= 0 else "DES"
                    return "SPD CLB" if alt_diff >= 0 else "SPD DES"
                return {0: "ALT HLD", 1: "V/S", 2: "G/S", 5: "FPA"}.get(
                    out_vert, ""
                )
            if name == "spd":
                athr = self._compute("/it-autoflight/output/athr")
                return "THRUST" if athr else ""

        if path.endswith("/setting-hpa"):
            base = path[: -len("setting-hpa")]
            inhg = float(p[f"{base}setting-inhg"])
            return inhg * INHG_TO_HPA

        if path == "/sim/gui/dialogs/radios/transponder-mode":
            knob = int(p["/instrumentation/transponder/inputs/knob-mode"])
            wow = bool(p["/gear/gear[0]/wow"])
            if wow and knob in (4, 5):
                return "GROUND"
            return GUI_MODES[knob]

        if path.startswith("/fdm/jsbsim/spoilers/"):
            name = path.rsplit("/", 1)[1]
            lever = float(p["/controls/flight/speedbrake"])
            fixed = round(lever, 4)
            # The auto-speedbrake-arm switch: the ARM latch cancels once
            # the lever passes 0.1 (the "pull past the detent" motion).
            eff_arm = bool(p["/controls/flight/speedbrake-arm"]) and fixed < 0.1
            or_wow = bool(p["/fdm/jsbsim/gear/unit[1]/WOW"]) or bool(
                p["/fdm/jsbsim/gear/unit[2]/WOW"]
            )
            and_wow = bool(p["/fdm/jsbsim/gear/unit[1]/WOW"]) and bool(
                p["/fdm/jsbsim/gear/unit[2]/WOW"]
            )
            gs = float(p["/velocities/groundspeed-kt"])
            det1 = int(p["/systems/fadec/control-1/detent"])
            det2 = int(p["/systems/fadec/control-2/detent"])

            if name == "lever-input":
                # The a320-spoilers.xml lever table: <0.1 stowed,
                # 0.45-0.55 the half plateau, >=0.9 full.
                if fixed <= 0.10:
                    return 0.0
                if fixed < 0.45:
                    return (fixed - 0.10) / 0.35 * 0.5
                if fixed <= 0.55:
                    return 0.5
                if fixed < 0.90:
                    return 0.5 + (fixed - 0.55) / 0.35 * 0.5
                return 1.0
            if name == "main-gear-or":
                return 1 if or_wow else 0
            if name == "main-gear-and":
                return 1 if and_wow else 0
            if name == "auto-speedbrake":
                # The latching auto-deploy switch: reset on thrust or
                # disarm; EXT on both mains; PLD (0.2) on one main.
                if det1 != 0 or det2 != 0 or not eff_arm:
                    self._auto_sb = 0.0
                elif det1 == 0 and det2 == 0 and and_wow and gs >= 72:
                    self._auto_sb = 1.0
                elif det1 == 0 and det2 == 0 and or_wow and gs >= 72:
                    self._auto_sb = 0.2
                return self._auto_sb
            if name == "lever-cmd":
                if eff_arm:
                    return self._compute("/fdm/jsbsim/spoilers/auto-speedbrake")
                return self._compute("/fdm/jsbsim/spoilers/lever-input")
            if name == "max-spoiler":
                if not or_wow and bool(p["/systems/fbw/fmgc/enabled"]):
                    return 0.4
                return 1.0

        if path == "/systems/fbw/spoiler-output":
            lever_cmd = self._compute("/fdm/jsbsim/spoilers/lever-cmd")
            # main-cmd table: 0 -> 0, 0.5 -> 0.625, 1.0 -> 1.0
            if lever_cmd <= 0.5:
                main_cmd = lever_cmd * 1.25
            else:
                main_cmd = 0.625 + (lever_cmd - 0.5) / 0.5 * 0.375
            max_sp = self._compute("/fdm/jsbsim/spoilers/max-spoiler")
            return max(0.0, min(main_cmd, max_sp))

        raise ValueError(f"mock: unknown derived path {path}")

    # -- nasal ---------------------------------------------------------------

    def run_nasal(self, script: str) -> None:
        # The MCDU walk is flight-test-verified live and never emulated:
        # no-op it and serve the pre-seeded mirror fixture instead.
        if script.startswith('var out = props.globals.getNode("/pm/mcdu/readback'):
            return
        statements = [s.strip() for s in script.split(";") if s.strip()]
        for stmt in statements:
            self._run_statement(stmt)

    def _run_statement(self, stmt: str) -> None:
        p = self._props

        # MCDU key handlers: record the sequence, emulate nothing. The
        # aircraft's own key behavior is live-test territory; the mock
        # exists to verify the tool's routing and expansion.
        m = re.fullmatch(
            r'mcdu\.(lskbutton|rskbutton|arrowbutton|pagebutton|button)'
            r'\("([^"]+)", (\d)\)',
            stmt,
        )
        if m:
            self.mcdu_keys_pressed.append(
                (m.group(1), m.group(2), int(m.group(3)))
            )
            return

        m = re.fullmatch(r"fcu\.FCUController\.(\w+)\(\)", stmt)
        if m:
            self._fcu(m.group(1))
            return

        m = re.fullmatch(r"controls\.gearDown\((-?\d+)\)", stmt)
        if m:
            self._gear_down(int(m.group(1)))
            return

        m = re.fullmatch(r'atc\.transponderPanel\.fastSetCode\("(\d{4})"\)', stmt)
        if m:
            p["/systems/atc/transponder-code"] = m.group(1)
            p["/instrumentation/transponder/id-code"] = int(m.group(1))
            return

        m = re.fullmatch(r"atc\.transponderPanel\.modeSwitch\((\d)\)", stmt)
        if m:
            p["/instrumentation/transponder/inputs/knob-mode"] = int(m.group(1))
            return

        if stmt == "core.toggleSTD()":
            # Namespace-qualified: buttons.nas loads into the <core> Nasal
            # module; the bare toggleSTD() is a namespace error that
            # /run.cgi cannot see (found live by flash, 2026-12-14).
            std = "/instrumentation/altimeter[0]/std"
            setting = "/instrumentation/altimeter[0]/setting-inhg"
            old = "/instrumentation/altimeter[0]/oldqnh"
            if p[std]:
                p[setting] = p[old]
                p[std] = False
            else:
                p[old] = p[setting]
                p[setting] = 29.92
                p[std] = True
            return

        if stmt == "core.toggleSTDIESI()":
            std = "/instrumentation/altimeter[6]/std"
            setting = "/instrumentation/altimeter[6]/setting-inhg"
            old = "/instrumentation/altimeter[6]/oldqnh"
            if p[std]:
                p[setting] = p[old]
                p[std] = False
            else:
                p[old] = p[setting]
                p[setting] = 29.92
                p[std] = True
            return

        m = re.fullmatch(r"systems\.Autobrake\.arm_autobrake\((\d)\)", stmt)
        if m:
            self._arm_autobrake(int(m.group(1)))
            return

        if stmt == "fmgc.Custom.showSpd.setBoolValue(1)":
            p["/it-autoflight/custom/show-spd"] = True
            return

        raise ValueError(f"mock: unsupported nasal statement {stmt!r}")

    def _fcu(self, fn: str) -> None:
        p = self._props

        if fn == "SPDPush":
            if p["/mock/crz-set"] and p["/mock/cost-index-set"]:
                p["/it-autoflight/input/spd-managed"] = True
                p["/it-autoflight/custom/show-spd"] = False
        elif fn == "SPDPull":
            p["/it-autoflight/input/spd-managed"] = False
            p["/it-autoflight/custom/show-spd"] = True
        elif fn == "IASMach":
            p["/it-autoflight/input/kts-mach"] = not bool(
                p["/it-autoflight/input/kts-mach"]
            )
        elif fn == "HDGPush":
            if p["/mock/wp-valid"]:
                p["/it-autoflight/input/lat"] = 1
        elif fn == "HDGPull":
            # FCU.nas HDGPull: HDG_HLD (3) when already engaged in HDG or
            # the heading window is dashed (managed); HDG (0) otherwise.
            # Mode 3 also syncs the target to the current heading
            # (syncHdg in FMGC-b.nas) — the tool overwrites it right
            # after. Found live by the flash PM 2026-12-15.
            out_lat = self.resolve("/it-autoflight/output/lat")
            if out_lat == 0 or not bool(p["/it-autoflight/custom/show-hdg"]):
                p["/it-autoflight/input/lat"] = 3
                # syncHdg syncs the FMGC's heading source (magnetic),
                # which the real implementation reads from
                # /it-autoflight/internal/heading-predicted.
                p["/it-autoflight/input/hdg"] = int(
                    round(float(p["/orientation/heading-magnetic-deg"]))
                ) % 360
            else:
                p["/it-autoflight/input/lat"] = 0
        elif fn == "TRKFPA":
            p["/it-autoflight/custom/trk-fpa"] = not bool(
                p["/it-autoflight/custom/trk-fpa"]
            )
        elif fn == "VSPush":
            if p["/it-autoflight/custom/trk-fpa"]:
                p["/it-autoflight/input/vert"] = 5
                p["/it-autoflight/input/fpa"] = 0.0
            else:
                p["/it-autoflight/input/vert"] = 1
                p["/it-autoflight/input/vs"] = 0
                p["/it-autoflight/output/vs-fcu-display"] = "+00"
        elif fn == "VSPull":
            p["/it-autoflight/input/vert"] = (
                5 if p["/it-autoflight/custom/trk-fpa"] else 1
            )
        elif fn == "ALTPull":
            p["/it-autoflight/input/vert"] = 4
            p["/it-autoflight/internal/managed-mode-on"] = False
        elif fn == "ALTPush":
            p["/it-autoflight/input/vert"] = 8
            p["/it-autoflight/internal/managed-mode-on"] = True
        elif fn in ("LOCButton", "APPRButton"):
            self._appr_button(fn)
        elif fn in ("AP1", "AP2", "ATHR"):
            key = fn.lower()
            if self.resolve(f"/it-autoflight/output/{key}"):
                p[f"/it-autoflight/input/{key}"] = False  # active disconnect
            else:
                p[f"/it-autoflight/input/{key}"] = True  # engage request
        elif fn in ("FD1", "FD2"):
            key = fn.lower()
            p[f"/it-autoflight/input/{key}"] = not bool(
                p[f"/it-autoflight/input/{key}"]
            )
        else:
            raise ValueError(f"mock: unsupported FCU function {fn}")

    def _appr_button(self, fn: str) -> None:
        p = self._props
        lat_in = int(p["/it-autoflight/input/lat"])
        vert_in = int(p["/it-autoflight/input/vert"])
        loc_armed = bool(self._compute("/it-autoflight/output/loc-arm"))
        gs_armed = bool(self._compute("/it-autoflight/output/gs-arm"))
        airborne = not bool(p["/fdm/jsbsim/position/wow"])

        if fn == "LOCButton":
            if (loc_armed or lat_in == 2) and not gs_armed and vert_in not in (
                2,
                6,
            ):
                p["/it-autoflight/input/lat"] = 0  # disarm LOC
            else:
                if airborne and vert_in != 7:
                    p["/it-autoflight/input/lat"] = 2  # engage LOC
        else:  # APPRButton
            if (loc_armed or lat_in == 2) and (gs_armed or vert_in in (2, 6)):
                # disarm the approach
                if lat_in == 2:
                    p["/it-autoflight/input/lat"] = 0
                if vert_in in (2, 6):
                    p["/it-autoflight/input/vert"] = 1
            else:
                if airborne and vert_in != 7:
                    p["/it-autoflight/input/vert"] = 2  # arm G/S

    def _gear_down(self, d: int) -> None:
        p = self._props
        wow = bool(p["/fdm/jsbsim/position/wow"])
        lever = int(p["/controls/gear/lever-cockpit"])
        if d < 0:  # select UP
            if wow:
                if lever == 3:
                    p["/controls/gear/lever-cockpit"] = 2
                elif lever == 0:
                    p["/controls/gear/lever-cockpit"] = 1
            else:
                p["/controls/gear/lever-cockpit"] = 0
        elif d > 0:  # select DOWN
            if wow:
                if lever == 3:
                    p["/controls/gear/lever-cockpit"] = 2
                elif lever == 0:
                    p["/controls/gear/lever-cockpit"] = 1
            else:
                p["/controls/gear/lever-cockpit"] = 3
        else:  # mod-up re-latch
            if lever == 2:
                p["/controls/gear/lever-cockpit"] = 3
            elif lever == 1:
                p["/controls/gear/lever-cockpit"] = 0

    def _arm_autobrake(self, mode: int) -> None:
        p = self._props
        wow = bool(p["/fdm/jsbsim/position/wow"])
        gs = float(p["/velocities/groundspeed-kt"])
        if mode == 0:
            p["/controls/autobrake/mode"] = 0
            p["/controls/autobrake/active"] = False
            p["/controls/autobrake/decel-rate"] = 0.0
        elif mode == 1 and not wow:
            p["/controls/autobrake/mode"] = 1
            p["/controls/autobrake/decel-rate"] = 2.0
        elif mode == 2 and not wow:
            p["/controls/autobrake/mode"] = 2
            p["/controls/autobrake/decel-rate"] = 3.0
        elif mode == 3 and wow and gs < 40:
            p["/controls/autobrake/mode"] = 3
            p["/controls/autobrake/decel-rate"] = 6.0
        # else: silent no-op, exactly like the brakesystem source

    # -- HTTP surface ----------------------------------------------------------

    # /navdb fixture: one airport (KRDU-shape) and its ILS approaches.
    NAVDB_AIRPORT_KRDU = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "GeometryCollection",
                    "geometries": [
                        {
                            "type": "Point",
                            "coordinates": [-78.785598, 35.875863, 132.588],
                        }
                    ],
                },
                "properties": {
                    "name": "Raleigh Durham Intl",
                    "id": "KRDU",
                    "type": "airport",
                    "elevation-m": 132.588,
                    "runways": [
                        {
                            "id": "05L",
                            "length_m": 3047,
                            "width_m": 45.72,
                            "surface": "concrete",
                            "heading_deg": 45.144561,
                            "stopway_m": 60.96,
                        },
                        {
                            "id": "23R",
                            "length_m": 3047,
                            "width_m": 45.72,
                            "surface": "concrete",
                            "heading_deg": 225.158588,
                            "stopway_m": 60.96,
                        },
                        {
                            "id": "05R",
                            "length_m": 2286,
                            "width_m": 45.72,
                            "surface": "asphalt",
                            "heading_deg": 45.131794,
                        },
                        {
                            "id": "23L",
                            "length_m": 2286,
                            "width_m": 45.72,
                            "surface": "asphalt",
                            "heading_deg": 225.142310,
                        },
                    ],
                    "longestRwyLength_m": 3047,
                    "longestRwyHeading_deg": 45.144561,
                    "longestRwySurface": "concrete",
                    "metar": True,
                    "comm": [
                        {"id": "GND", "mhz": 121.9},
                        {"id": "GND", "mhz": 121.7},
                        {"id": "TWR", "mhz": 127.45},
                        {"id": "TWR", "mhz": 119.3},
                        {"id": "ATIS", "mhz": 123.8},
                        {"id": "APP", "mhz": 128.3},
                        {"id": "APP", "mhz": 124.95},
                        {"id": "DEP", "mhz": 125.3},
                        {"id": "CLNC DEL", "mhz": 120.1},
                        {"id": "CTAF/UNICOM", "mhz": 123.05},
                    ],
                },
                "id": "KRDU",
            }
        ],
    }

    NAVDB_ILS_KRDU = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "name": "KRDU 05L ILS-cat-I",
                    "id": "IGKK",
                    "type": "ILS",
                    "frequency": 109.1,
                    "localizer-course": 45.03,
                    "range_nm": 18,
                },
                "id": "IGKK",
            },
            {
                "type": "Feature",
                "properties": {
                    "name": "KRDU 23L ILS-cat-I",
                    "id": "ILEI",
                    "type": "ILS",
                    "frequency": 108.5,
                    "localizer-course": 225.0,
                    "range_nm": 18,
                },
                "id": "ILEI",
            },
        ],
    }

    def _make_handler(self):
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body, ctype="application/json"):
                data = body.encode() if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                parsed = urlsplit(self.path)
                path = unquote(parsed.path)

                # ND/MCDU canvas screenshots. The mock serves a 1x1 PNG
                # for the known ND canvas indices (9 = Captain, 10 = FO,
                # verified live); anything else is a 404 like FlightGear.
                if path == "/screenshot":
                    query = parse_qs(parsed.query)
                    index = query.get("canvasindex", [""])[0]
                    mock.last_canvasindex = index
                    if index in ("5", "9", "10", "11", "12", "13"):
                        return self._send(200, PNG_1PX, "image/png")
                    return self._send(404, "no such canvas", "text/plain")

                # Nav database: serve the seeded fixture
                if path == "/navdb":
                    query = parse_qs(parsed.query)
                    q = query.get("q", [""])[0]
                    if q == "airport":
                        airport_id = query.get("id", [""])[0].upper()
                        if airport_id == "KRDU":
                            return self._send(
                                200, json.dumps(mock.NAVDB_AIRPORT_KRDU)
                            )
                        return self._send(
                            200,
                            json.dumps(
                                {"type": "FeatureCollection", "features": []}
                            ),
                        )
                    if q == "findWithinRange":
                        query_type = query.get("type", [""])[0]
                        if query_type == "ils":
                            return self._send(
                                200, json.dumps(mock.NAVDB_ILS_KRDU)
                            )
                        return self._send(
                            200,
                            json.dumps({"type": "FeatureCollection", "features": []}),
                        )
                    return self._send(
                        400, "{ 'error': 'bad request' }"
                    )

                if not path.startswith("/json/"):
                    return self._send(404, "{}")
                prop = "/" + path[len("/json/"):]
                prop = prop.rstrip("/") or "/"

                known = set(mock._props) | set(mock.DERIVED)
                if prop in known:
                    value = mock.resolve(prop)
                    return self._send(
                        200,
                        json.dumps(
                            {
                                "path": prop,
                                "name": prop.rsplit("/", 1)[-1],
                                "value": value,
                                "index": 0,
                            }
                        ),
                    )
                query = parse_qs(parsed.query)
                try:
                    depth = max(1, int(query.get("d", ["1"])[0]))
                except ValueError:
                    depth = 1
                children = mock._children_payload(prop + "/", depth)
                if children:
                    payload = {
                        "path": prop,
                        "name": prop.rstrip("/").rsplit("/", 1)[-1],
                        "children": children,
                    }
                    return self._send(200, json.dumps(payload))
                return self._send(404, "{}")

            def do_POST(self):
                parsed = urlsplit(self.path)
                path = unquote(parsed.path)
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")

                if path.startswith("/json/"):
                    prop = "/" + path[len("/json/"):]
                    prop = prop.rstrip("/")
                    mock._props[prop] = body.get("value")
                    return self._send(200, "{}")

                if path == "/run.cgi":
                    query = parse_qs(parsed.query)
                    if query.get("value", [""])[0] != "nasal":
                        return self._send(501, "bad command", "text/plain")
                    script = body["children"][0]["value"]
                    try:
                        mock.run_nasal(script)
                    except ValueError as exc:
                        # Unsupported/mistyped nasal: fail loudly with the
                        # statement name, like a real namespace error would
                        return self._send(500, str(exc), "text/plain")
                    return self._send(200, "ok.", "text/plain")

                return self._send(404, "{}")

        return Handler
