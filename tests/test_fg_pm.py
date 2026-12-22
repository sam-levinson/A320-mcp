"""Complete mock test suite for the fg_pm.py MCP tools.

Run from the repo root:

    .venv/bin/python tests/test_fg_pm.py

Uses tests/mock_fg.py (a mock FlightGear with real FCS-derivation and
pause semantics) and calls the tool functions directly over HTTP — no
MCP client needed. Exits non-zero if any test fails.

POLICY (Bob's rule, 2026-12-14): this suite is part of every change.
When you add a tool, improve one, or fix a bug — especially a bug found
live in the simulator — extend or update these tests in the same change.
A tool change that lands without its mock test is incomplete.
"""

import asyncio
import base64
import sys
import traceback
import warnings
from pathlib import Path

# httpx/anyio leave an un-awaited connect coroutine behind when the target
# port is refused (exercised by test_unreachable_flightgear_error); the
# warning is a known artifact, not a defect in the tools under test.
warnings.filterwarnings(
    "ignore", message="coroutine 'connect_tcp.*' was never awaited"
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fg_pm  # noqa: E402
from fastmcp.exceptions import ToolError  # noqa: E402
from mock_fg import MockFG, PNG_1PX  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def expect_tool_error(coro, snippet, note=""):
    """Assert the coroutine raises ToolError containing snippet."""
    try:
        await coro
    except ToolError as exc:
        msg = str(exc)
        assert snippet in msg, (
            f"expected {snippet!r} in error, got: {msg}"
        )
        return msg
    raise AssertionError(f"expected ToolError containing {snippet!r} {note}")


def airborne(mock):
    """Put the mock aircraft in the air (all weight-on-wheels flags)."""
    mock.set_prop("/fdm/jsbsim/position/wow", False)
    mock.set_prop("/gear/gear[0]/wow", False)
    mock.set_prop("/fdm/jsbsim/gear/unit[1]/WOW", False)
    mock.set_prop("/fdm/jsbsim/gear/unit[2]/WOW", False)


# ---------------------------------------------------------------------------
# get_state
# ---------------------------------------------------------------------------


async def test_get_state_shape(mock):
    s = await fg_pm.get_state()
    assert s["sim"]["aircraft"] == "A320neo-PW"
    assert s["sim"]["fcu_working"] is True
    assert s["sim"]["paused"] is False
    assert s["sim"]["elapsed_sec"] == 100.0
    # The sim clock: flight time, not wall time (freezes while paused,
    # scales with the sim rate). Native FG property names.
    t = s["sim"]["time"]
    assert t["gmt"] == "2026-12-14T21:10:50"
    assert t["gmt_string"] == "21:10:50"
    assert t["speed_up"] == 1
    f = s["flight"]
    assert f["on_ground"] is True
    # Heading reads the live magnetic property (ND/FMGC source), never
    # the frozen generic heading-indicator (mock seeds it at 98.739103).
    assert f["heading_deg"] == 280.0
    assert f["heading_true_deg"] == 270.5
    assert f["flaps"]["config_label"] == "0"
    assert f["gear"]["legs_state"] == "down and locked"
    assert f["gear"]["lever_label"] == "DOWN"
    sit = s["situation"]
    assert sit["fuel"]["total_lbs"] == 8500
    assert len(sit["fuel"]["tanks_lbs"]) == 5
    assert sit["baro"]["hPa"] == 1013
    assert sit["baro"]["unit_left"] == "hPa"
    assert sit["baro"]["unit_right"] == "hPa"
    assert sit["qnh_sea_level_hPa"] == 1013
    assert sit["wind"]["speed_kt"] == 5.0
    assert sit["route"]["active"] is True
    assert sit["route"]["distance_remaining_nm"] == 42.0
    assert sit["route"]["to_waypoint"]["id"] == "ESELL"
    assert sit["route"]["to_waypoint"]["distance_nm"] == 2.25
    assert sit["route"]["to_waypoint"]["bearing_deg"] == 267.3
    assert sit["route"]["next_waypoint"]["id"] == "KRDU-23L"
    assert sit["parking_brake"] is False
    efis = s["efis"]
    assert efis["left"]["mode"] == "NAV"
    assert efis["left"]["mode_name"] == "ROSE NAV"
    assert efis["left"]["range_nm"] == 20
    assert efis["right"]["overlays"]["CSTR"] is False
    assert efis["right"]["navaid1_label"] == "OFF"
    assert efis["right"]["navaid2_label"] == "OFF"
    assert s["fcu"]["speed"]["mode"] == "managed"
    # On the ground the aircraft forces lat/vert modes to 9 (none) —
    # verified live at the gate on 2026-12-10.
    assert s["fcu"]["heading"]["lat_engaged_label"] == "OFF"
    assert s["fcu"]["vertical"]["vert_engaged_label"] == "OFF"
    assert s["radios"]["com1_mhz"] == 118.5
    assert s["radios"]["ls1_course"] == 90.0
    assert s["radios"]["vor1_course"] == 90.0
    assert s["radios"]["transponder_mode"] == "STANDBY"
    assert s["situation"]["autobrake"]["mode"] == "OFF"
    assert s["situation"]["autobrake"]["active"] is False


async def test_get_state_reports_paused(mock):
    mock.set_prop("/sim/freeze/master", True)
    s = await fg_pm.get_state()
    assert s["sim"]["paused"] is True


# ---------------------------------------------------------------------------
# set_speed
# ---------------------------------------------------------------------------


async def test_set_speed_selected_from_managed(mock):
    r = await fg_pm.set_speed(knots=260, mode="selected")
    spd = r["fcu"]["speed"]
    assert spd["mode"] == "selected"
    assert spd["kts"] == 260
    assert spd["value_shown"] is True


async def test_set_speed_mach(mock):
    r = await fg_pm.set_speed(mach=0.8, mode="selected")
    spd = r["fcu"]["speed"]
    assert spd["unit"] == "mach"
    assert abs(spd["mach"] - 0.8) < 0.0011


async def test_set_speed_managed(mock):
    mock.set_prop("/it-autoflight/input/spd-managed", False)
    r = await fg_pm.set_speed(mode="managed")
    assert r["fcu"]["speed"]["mode"] == "managed"


async def test_set_speed_managed_unavailable(mock):
    mock.set_prop("/it-autoflight/input/spd-managed", False)
    mock.set_prop("/mock/crz-set", False)
    await expect_tool_error(
        fg_pm.set_speed(mode="managed"), "managed speed unavailable"
    )


async def test_set_speed_errors(mock):
    await expect_tool_error(
        fg_pm.set_speed(knots=250, mode="managed"),
        "managed speed comes from the FMGC",
    )
    await expect_tool_error(
        fg_pm.set_speed(mode="selected"), "provide exactly one of"
    )
    await expect_tool_error(
        fg_pm.set_speed(knots=50, mode="selected"),
        "must be between 100 and 399",
    )


# ---------------------------------------------------------------------------
# set_heading
# ---------------------------------------------------------------------------


async def test_set_heading_selected(mock):
    airborne(mock)
    mock.set_prop("/orientation/heading-magnetic-deg", 280.0)
    r = await fg_pm.set_heading(degrees=90, mode="selected")
    h = r["fcu"]["heading"]
    assert h["deg"] == 90
    # From the dashed window (managed), HDGPull selects HDG_HLD
    # (input lat 3), engaged as HDG — found live by the flash PM on
    # orbit entry, 2026-12-15.
    assert h["lat_mode"] == 3
    assert h["lat_engaged"] == 0
    assert r["fcu"]["fma"]["lat"] == "HDG"


async def test_set_heading_selected_from_showing_window_is_hdgsel(mock):
    # The other HDGPull branch (FCU.nas): engaged in a non-HDG mode with
    # the window showing a value (e.g. the managed preview) selects
    # HDG (input lat 0).
    airborne(mock)
    mock.set_prop("/orientation/heading-magnetic-deg", 280.0)
    mock.set_prop("/it-autoflight/input/lat", 1)  # NAV engaged
    mock.set_prop("/it-autoflight/custom/show-hdg", True)
    r = await fg_pm.set_heading(degrees=100, mode="selected")
    h = r["fcu"]["heading"]
    assert h["deg"] == 100
    assert h["lat_mode"] == 0
    assert h["lat_engaged"] == 0
    assert r["fcu"]["fma"]["lat"] == "HDG"


async def test_set_heading_managed(mock):
    r = await fg_pm.set_heading(degrees=90, mode="managed")
    assert r["fcu"]["heading"]["lat_mode"] == 1


async def test_set_heading_managed_unavailable(mock):
    mock.set_prop("/it-autoflight/input/lat", 0)
    mock.set_prop("/mock/wp-valid", False)
    await expect_tool_error(
        fg_pm.set_heading(degrees=90, mode="managed"),
        "managed heading unavailable",
    )


# ---------------------------------------------------------------------------
# set_altitude
# ---------------------------------------------------------------------------


async def test_set_altitude_rounds_and_clamps(mock):
    r = await fg_pm.set_altitude(24150)
    assert r["fcu"]["altitude_ft"] == 24200
    r = await fg_pm.set_altitude(60000)
    assert r["fcu"]["altitude_ft"] == 49000
    r = await fg_pm.set_altitude(0)
    assert r["fcu"]["altitude_ft"] == 100


# ---------------------------------------------------------------------------
# tune_radio
# ---------------------------------------------------------------------------


async def test_tune_radio(mock):
    r = await fg_pm.tune_radio(kind="com", radio=1, mhz=121.8)
    assert abs(r["radios"]["com1_mhz"] - 121.8) < 0.001
    r = await fg_pm.tune_radio(kind="nav", radio=1, mhz=111.7)
    assert abs(r["radios"]["nav1_mhz"] - 111.7) < 0.001


async def test_tune_radio_errors(mock):
    await expect_tool_error(
        fg_pm.tune_radio(kind="com", radio=4, mhz=121.8), "COM radio must be"
    )
    await expect_tool_error(
        fg_pm.tune_radio(kind="com", radio=1, mhz=137.0),
        "must be between 118.0 and 136.975",
    )


# ---------------------------------------------------------------------------
# set_transponder
# ---------------------------------------------------------------------------


async def test_set_transponder_ground_auto_mode(mock):
    r = await fg_pm.set_transponder(code="4271", mode="ALTITUDE")
    assert r["radios"]["transponder_code"] == "4271"
    assert r["radios"]["transponder_id_code"] == 4271
    # On the ground the aircraft forces GROUND for ON/ALTITUDE
    assert r["radios"]["transponder_mode"] == "GROUND"


async def test_set_transponder_airborne_altitude(mock):
    airborne(mock)
    r = await fg_pm.set_transponder(mode="ALTITUDE")
    assert r["radios"]["transponder_mode"] == "ALTITUDE"


async def test_set_transponder_errors(mock):
    await expect_tool_error(fg_pm.set_transponder(), "provide code=")
    await expect_tool_error(
        fg_pm.set_transponder(code="8210"), "four octal digits"
    )


# ---------------------------------------------------------------------------
# set_flaps
# ---------------------------------------------------------------------------


async def test_set_flaps_1f_when_slow(mock):
    # Parked at 0 kt: selecting 1 arms the 1+F flip-flop
    r = await fg_pm.set_flaps(position=1)
    fl = r["flaps"]
    assert fl["config_label"] == "1+F"
    assert fl["flap_cmd_deg"] == 10
    assert fl["slat_cmd_deg"] == 18
    assert fl["lever"] == 1


async def test_set_flaps_conf_1_when_fast(mock):
    mock.set_prop(
        "/instrumentation/airspeed-indicator/indicated-speed-kt", 150.0
    )
    r = await fg_pm.set_flaps(position=1)
    assert r["flaps"]["config_label"] == "1"
    assert r["flaps"]["flap_cmd_deg"] == 0


async def test_set_flaps_detents(mock):
    r = await fg_pm.set_flaps(position=2)
    assert r["flaps"]["config"] == 3
    assert r["flaps"]["flap_cmd_deg"] == 15
    assert r["flaps"]["slat_cmd_deg"] == 22
    r = await fg_pm.set_flaps(position=3)
    assert r["flaps"]["config"] == 4
    assert r["flaps"]["flap_cmd_deg"] == 20
    r = await fg_pm.set_flaps(position="FULL")
    assert r["flaps"]["config"] == 5
    assert r["flaps"]["slat_cmd_deg"] == 27
    assert r["flaps"]["flap_cmd_deg"] == 35  # clipped by /options/maxflap
    r = await fg_pm.set_flaps(position=0)
    assert r["flaps"]["config"] == 0


async def test_set_flaps_1f_auto_retract_at_210kt(mock):
    await fg_pm.set_flaps(position=1)
    assert (await fg_pm.get_state())["flight"]["flaps"]["config_label"] == "1+F"
    mock.set_prop(
        "/instrumentation/airspeed-indicator/indicated-speed-kt", 220.0
    )
    s = await fg_pm.get_state()
    assert s["flight"]["flaps"]["config_label"] == "1"


async def test_set_flaps_invalid_position(mock):
    await expect_tool_error(
        fg_pm.set_flaps(position="UP"), "must be 0, 1, 2, 3"
    )


async def test_set_flaps_paused_is_queued_action(mock):
    mock.set_prop("/sim/freeze/master", True)
    await expect_tool_error(fg_pm.set_flaps(position=1), "paused")
    # The raw lever latched; the derived FCS chain stayed frozen
    assert mock.get_prop("/controls/flight/flaps") == 0.2
    assert mock.get_prop("/controls/flight/flaps-input") == 0


# ---------------------------------------------------------------------------
# set_gear
# ---------------------------------------------------------------------------


async def test_set_gear_up_refused_on_ground(mock):
    before = await fg_pm._gear_snapshot()
    await expect_tool_error(fg_pm.set_gear(command="up"), "Unable gear up")
    after = await fg_pm._gear_snapshot()
    assert after["lever_label"] == before["lever_label"] == "DOWN"
    assert after["legs_state"] == "down and locked"


async def test_set_gear_down_on_ground_goes_to_gate(mock):
    r = await fg_pm.set_gear(command="down")
    g = r["gear"]
    assert g["command"] == "down"
    assert g["lever_cockpit"] == 2  # down-side gate, not latched 3


async def test_set_gear_airborne_cycle(mock):
    airborne(mock)
    r = await fg_pm.set_gear(command="up")
    assert r["gear"]["lever_cockpit"] == 0
    r = await fg_pm.set_gear(command="down")
    assert r["gear"]["lever_cockpit"] == 3


async def test_set_gear_paused_is_queued_action(mock):
    airborne(mock)
    mock.set_prop("/sim/freeze/master", True)
    await expect_tool_error(fg_pm.set_gear(command="up"), "paused")
    assert mock.get_prop("/controls/gear/lever-cockpit") == 0  # latched
    assert mock.get_prop("/controls/gear/lever") == 1  # frozen (cached)


# ---------------------------------------------------------------------------
# press_fcu_button
# ---------------------------------------------------------------------------


async def test_press_fcu_button_spd_mach(mock):
    r = await fg_pm.press_fcu_button(button="SPD/MACH")
    assert r["fcu"]["speed"]["unit"] == "mach"


async def test_press_fcu_button_hdg_trk(mock):
    r = await fg_pm.press_fcu_button(button="HDG/TRK")
    assert r["fcu"]["heading"]["trk_fpa"] is True


async def test_press_fcu_button_unit_toggles_work_paused(mock):
    # Input/custom-level writes settle instantly, even while paused
    mock.set_prop("/sim/freeze/master", True)
    r = await fg_pm.press_fcu_button(button="SPD/MACH")
    assert r["fcu"]["speed"]["unit"] == "mach"


async def test_press_fcu_button_appr_arms(mock):
    airborne(mock)
    r = await fg_pm.press_fcu_button(button="APPR")
    ap = r["fcu"]["autopilot"]
    assert ap["gs_armed"] is True
    assert ap["loc_armed"] is True


async def test_press_fcu_button_appr_disarms(mock):
    airborne(mock)
    await fg_pm.press_fcu_button(button="APPR")
    r = await fg_pm.press_fcu_button(button="APPR")
    ap = r["fcu"]["autopilot"]
    assert ap["gs_armed"] is False
    assert ap["loc_armed"] is False


async def test_press_fcu_button_loc_silent_noop_on_ground(mock):
    await expect_tool_error(fg_pm.press_fcu_button(button="LOC"), "airborne")


async def test_press_fcu_button_appr_paused(mock):
    airborne(mock)
    mock.set_prop("/sim/freeze/master", True)
    await expect_tool_error(
        fg_pm.press_fcu_button(button="APPR"), "paused"
    )


async def test_press_fcu_button_invalid(mock):
    await expect_tool_error(fg_pm.press_fcu_button(button="EXPED"), "button must be")


# ---------------------------------------------------------------------------
# set_autopilot
# ---------------------------------------------------------------------------


async def test_set_autopilot_engage(mock):
    r = await fg_pm.set_autopilot(ap1=True, athr=True)
    ap = r["fcu"]["autopilot"]
    assert ap["ap1"] is True
    assert ap["athr"] is True


async def test_set_autopilot_skip_and_disengage(mock):
    await fg_pm.set_autopilot(ap1=True)
    r = await fg_pm.set_autopilot(ap1=True)  # already engaged: skip
    assert r["fcu"]["autopilot"]["ap1"] is True
    r = await fg_pm.set_autopilot(ap1=False)  # active disconnect
    assert r["fcu"]["autopilot"]["ap1"] is False


async def test_set_autopilot_blocked_engage(mock):
    mock.set_prop("/mock/fbw-ok", False)
    await expect_tool_error(fg_pm.set_autopilot(ap1=True), "did not match")


async def test_set_autopilot_paused(mock):
    mock.set_prop("/sim/freeze/master", True)
    await expect_tool_error(fg_pm.set_autopilot(ap2=True), "paused")


async def test_set_autopilot_requires_an_argument(mock):
    await expect_tool_error(fg_pm.set_autopilot(), "provide at least one")


# ---------------------------------------------------------------------------
# set_baro
# ---------------------------------------------------------------------------


async def test_set_baro_inhg(mock):
    r = await fg_pm.set_baro(inhg=29.91)
    b = r["baro"]
    assert abs(b["inHg"] - 29.91) < 0.005
    assert b["hPa"] == 1013
    assert b["std"] is False
    assert abs(b["iesi_inHg"] - 29.91) < 0.005
    assert b["iesi_std"] is False


async def test_set_baro_hpa(mock):
    r = await fg_pm.set_baro(hpa=1013)
    assert abs(r["baro"]["inHg"] - 1013 / 33.8639) < 0.005
    assert r["baro"]["hPa"] == 1013


async def test_set_baro_std(mock):
    await fg_pm.set_baro(inhg=29.91)  # oldqnh will capture this
    r = await fg_pm.set_baro(std=True)
    b = r["baro"]
    assert b["std"] is True
    assert b["inHg"] == 29.92
    assert b["iesi_std"] is True
    # The aircraft's toggle saved the previous QNH for restore
    assert mock.get_prop("/instrumentation/altimeter[0]/oldqnh") == 29.91
    assert mock.get_prop("/instrumentation/altimeter[6]/oldqnh") == 29.91


async def test_set_baro_errors(mock):
    await expect_tool_error(fg_pm.set_baro(), "provide exactly one")
    await expect_tool_error(fg_pm.set_baro(inhg=29.9, hpa=1013), "exactly one")
    await expect_tool_error(
        fg_pm.set_baro(std=True, inhg=29.9), "not both"
    )
    await expect_tool_error(
        fg_pm.set_baro(inhg=25.0), "must be between 27.5 and 31.5"
    )


# ---------------------------------------------------------------------------
# set_course
# ---------------------------------------------------------------------------


async def test_set_course(mock):
    r = await fg_pm.set_course(unit="ls1", degrees=225)
    assert abs(r["courses"]["ls1"] - 225) < 0.5


async def test_set_course_wraps_360(mock):
    r = await fg_pm.set_course(unit="vor1", degrees=370)
    assert abs(r["courses"]["vor1"] - 10) < 0.5


async def test_set_course_invalid_unit(mock):
    await expect_tool_error(fg_pm.set_course(unit="ils", degrees=90), "unit must be")


# ---------------------------------------------------------------------------
# set_autobrake
# ---------------------------------------------------------------------------


async def test_set_autobrake_airborne_lo_med(mock):
    airborne(mock)
    r = await fg_pm.set_autobrake(mode="lo")
    assert r["autobrake"]["mode"] == "LO"
    assert r["autobrake"]["deceleration"] == 2.0
    r = await fg_pm.set_autobrake(mode="med")
    assert r["autobrake"]["mode"] == "MED"
    assert r["autobrake"]["deceleration"] == 3.0


async def test_set_autobrake_max_is_ground_rto(mock):
    # Parked at 0 kt: MAX arms (the RTO case)
    r = await fg_pm.set_autobrake(mode="max")
    assert r["autobrake"]["mode"] == "MAX (RTO)"
    assert r["autobrake"]["deceleration"] == 6.0


async def test_set_autobrake_precondition_errors(mock):
    # LO on the ground: silent no-op in the aircraft -> tool raises
    await expect_tool_error(fg_pm.set_autobrake(mode="lo"), "did not arm")
    # MAX airborne: also a no-op
    airborne(mock)
    await expect_tool_error(fg_pm.set_autobrake(mode="max"), "did not arm")


async def test_set_autobrake_off(mock):
    airborne(mock)
    await fg_pm.set_autobrake(mode="lo")
    r = await fg_pm.set_autobrake(mode="off")
    assert r["autobrake"]["mode"] == "OFF"
    assert r["autobrake"]["deceleration"] == 0.0


# ---------------------------------------------------------------------------
# set_parking_brake
# ---------------------------------------------------------------------------


async def test_set_parking_brake(mock):
    r = await fg_pm.set_parking_brake(on=True)
    assert r["parking_brake"] is True
    assert mock.get_prop("/controls/gear/brake-parking") is True
    r = await fg_pm.set_parking_brake(on=False)
    assert r["parking_brake"] is False


async def test_set_parking_brake_airborne_challenge(mock):
    airborne(mock)
    await expect_tool_error(
        fg_pm.set_parking_brake(on=True), "Unable parking brake ON while airborne"
    )
    # Releasing is always allowed
    r = await fg_pm.set_parking_brake(on=False)
    assert r["parking_brake"] is False


# ---------------------------------------------------------------------------
# set_vertical_speed / set_fpa
# ---------------------------------------------------------------------------


async def test_set_vs_engages_and_targets(mock):
    airborne(mock)
    r = await fg_pm.set_vertical_speed(fpm=-700)
    v = r["fcu"]["vertical"]
    assert v["mode"] == 1
    assert v["vert_engaged"] == 1
    assert v["vert_engaged_label"] == "VS"
    assert v["vs_fpm"] == -700
    # The FCU window string, exactly as VSAdjust formats it
    assert v["display_string"] == "-07"
    assert r["fcu"]["heading"]["trk_fpa"] is False


async def test_set_vs_switches_display_from_fpa(mock):
    airborne(mock)
    mock.set_prop("/it-autoflight/custom/trk-fpa", True)
    r = await fg_pm.set_vertical_speed(fpm=500)
    assert r["fcu"]["heading"]["trk_fpa"] is False
    assert r["fcu"]["vertical"]["mode"] == 1
    assert r["fcu"]["vertical"]["display_string"] == "+05"


async def test_set_vs_clamps_and_rounds_like_the_knob(mock):
    airborne(mock)
    r = await fg_pm.set_vertical_speed(fpm=-9000)
    assert r["fcu"]["vertical"]["vs_fpm"] == -6000
    r = await fg_pm.set_vertical_speed(fpm=333)
    assert r["fcu"]["vertical"]["vs_fpm"] == 300


async def test_set_vs_refused_on_ground(mock):
    await expect_tool_error(
        fg_pm.set_vertical_speed(fpm=-700), "Unable while weight-on-wheels"
    )


async def test_set_vs_paused_is_queued(mock):
    airborne(mock)
    mock.set_prop("/sim/freeze/master", True)
    await expect_tool_error(fg_pm.set_vertical_speed(fpm=-700), "paused")
    # The mode latched in the input; the engaged state stayed frozen
    assert mock.get_prop("/it-autoflight/input/vert") == 1
    assert mock.get_prop("/it-autoflight/output/vert") == 9


async def test_set_fpa_engages_and_targets(mock):
    airborne(mock)
    r = await fg_pm.set_fpa(degrees=-3.0)
    v = r["fcu"]["vertical"]
    assert v["mode"] == 5
    assert v["vert_engaged"] == 5
    assert v["vert_engaged_label"] == "FPA"
    assert abs(v["fpa_deg"] + 3.0) < 0.05
    assert r["fcu"]["heading"]["trk_fpa"] is True


async def test_set_fpa_switches_display_from_vs(mock):
    airborne(mock)
    r = await fg_pm.set_fpa(degrees=-2.5)
    assert r["fcu"]["heading"]["trk_fpa"] is True
    assert r["fcu"]["vertical"]["mode"] == 5


async def test_set_fpa_clamps_and_rounds_like_the_knob(mock):
    airborne(mock)
    r = await fg_pm.set_fpa(degrees=12.0)
    assert abs(r["fcu"]["vertical"]["fpa_deg"] - 9.9) < 0.05
    r = await fg_pm.set_fpa(degrees=3.14)
    assert abs(r["fcu"]["vertical"]["fpa_deg"] - 3.1) < 0.05


async def test_set_fpa_refused_on_ground(mock):
    await expect_tool_error(
        fg_pm.set_fpa(degrees=-3.0), "Unable while weight-on-wheels"
    )


# ---------------------------------------------------------------------------
# set_speedbrake
# ---------------------------------------------------------------------------


async def test_set_speedbrake_arm(mock):
    r = await fg_pm.set_speedbrake(position="arm")
    sb = r["speedbrake"]
    assert sb["armed"] is True
    assert sb["lever"] == 0.0
    assert sb["lever_input"] == 0.0
    # Thrust levers not at idle: nothing deploys
    assert sb["auto_deployed"] == 0.0


async def test_set_speedbrake_extend_cancels_arm(mock):
    await fg_pm.set_speedbrake(position="arm")
    r = await fg_pm.set_speedbrake(position="half")
    assert r["speedbrake"]["armed"] is False
    assert r["speedbrake"]["lever_input"] == 0.5


async def test_set_speedbrake_flight_deflection_limited(mock):
    airborne(mock)
    r = await fg_pm.set_speedbrake(position="full")
    assert r["speedbrake"]["lever_input"] == 1.0
    # In flight the aircraft clips deployment to 0.4 (max-spoiler)
    assert abs(r["speedbrake"]["deployment"] - 0.4) < 0.001
    r = await fg_pm.set_speedbrake(position="half")
    assert r["speedbrake"]["lever_input"] == 0.5
    assert abs(r["speedbrake"]["deployment"] - 0.4) < 0.001  # also clipped
    # On the ground there is no flight clip
    mock.set_prop("/fdm/jsbsim/position/wow", True)
    mock.set_prop("/fdm/jsbsim/gear/unit[1]/WOW", True)
    mock.set_prop("/fdm/jsbsim/gear/unit[2]/WOW", True)
    r = await fg_pm.set_speedbrake(position="half")
    assert abs(r["speedbrake"]["deployment"] - 0.625) < 0.001


async def test_speedbrake_auto_deploy_on_touchdown(mock):
    airborne(mock)
    mock.set_prop("/systems/fadec/control-1/detent", 0)  # thrust idle
    mock.set_prop("/systems/fadec/control-2/detent", 0)
    mock.set_prop("/velocities/groundspeed-kt", 80.0)
    await fg_pm.set_speedbrake(position="arm")
    sb = await fg_pm._speedbrake_snapshot()
    assert sb["auto_deployed"] == 0.0  # still airborne

    # One main compresses: partial lift dump (0.2 = 10 degrees)
    mock.set_prop("/fdm/jsbsim/gear/unit[1]/WOW", True)
    sb = await fg_pm._speedbrake_snapshot()
    assert sb["auto_deployed"] == 0.2

    # Both mains: full ground spoilers
    mock.set_prop("/fdm/jsbsim/gear/unit[2]/WOW", True)
    sb = await fg_pm._speedbrake_snapshot()
    assert sb["auto_deployed"] == 1.0
    assert abs(sb["deployment"] - 1.0) < 0.001  # no flight clip on ground

    # Thrust application stows them
    mock.set_prop("/systems/fadec/control-1/detent", 1)
    sb = await fg_pm._speedbrake_snapshot()
    assert sb["auto_deployed"] == 0.0


async def test_set_speedbrake_down(mock):
    await fg_pm.set_speedbrake(position="half")
    r = await fg_pm.set_speedbrake(position="down")
    sb = r["speedbrake"]
    assert sb["lever"] == 0.0
    assert sb["armed"] is False
    assert sb["deployment"] == 0.0


async def test_set_speedbrake_paused_is_queued(mock):
    mock.set_prop("/sim/freeze/master", True)
    await expect_tool_error(fg_pm.set_speedbrake(position="half"), "paused")
    assert mock.get_prop("/controls/flight/speedbrake") == 0.5  # latched


async def test_set_speedbrake_invalid(mock):
    await expect_tool_error(fg_pm.set_speedbrake(position="up"), "must be")


# ---------------------------------------------------------------------------
# EFIS / ND panel and ND screen capture
# ---------------------------------------------------------------------------


async def test_set_efis_nd_mode_and_range(mock):
    result = await fg_pm.set_efis_nd(side="right", mode="ARC", range_nm=40)
    r = result["efis"]["right"]
    assert r["mode"] == "ARC"
    assert r["mode_name"] == "ARC"
    assert r["range_nm"] == 40
    # The Captain's panel is untouched
    assert result["efis"]["left"]["mode"] == "NAV"
    assert result["efis"]["left"]["range_nm"] == 20


async def test_set_efis_nd_airbus_mode_names(mock):
    result = await fg_pm.set_efis_nd(side="left", mode="ILS")
    assert result["efis"]["left"]["mode"] == "ILS"
    assert result["efis"]["left"]["mode_name"] == "ROSE LS"
    assert result["efis"]["right"]["mode"] == "NAV"  # FO side untouched


async def test_set_efis_nd_all_overlays(mock):
    result = await fg_pm.set_efis_nd(
        side="right",
        overlays={
            "CSTR": True,
            "WPT": True,
            "VOR.D": True,
            "NDB": True,
            "ARPT": True,
            "TFC": True,
            "DME": True,
        },
    )
    assert result["efis"]["right"]["overlays"] == {
        "CSTR": True,
        "WPT": True,
        "VOR.D": True,
        "NDB": True,
        "ARPT": True,
        "TFC": True,
        "DME": True,
    }


async def test_set_efis_nd_overlays_partial_and_case_tolerant(mock):
    # One overlay on; the others stay untouched; the key matching is
    # case- and dot-tolerant ("vord" matches the VOR.D switch).
    result = await fg_pm.set_efis_nd(side="right", overlays={"vord": True})
    ov = result["efis"]["right"]["overlays"]
    assert ov["VOR.D"] is True
    assert ov["CSTR"] is False
    assert ov["WPT"] is False


async def test_set_efis_nd_navaids(mock):
    result = await fg_pm.set_efis_nd(
        side="right", navaid1="VOR", navaid2="ADF"
    )
    r = result["efis"]["right"]
    assert r["navaid1"] == 1
    assert r["navaid1_label"] == "VOR"
    assert r["navaid2"] == -1
    assert r["navaid2_label"] == "ADF"


async def test_set_efis_nd_navaid_off(mock):
    mock.set_prop("/instrumentation/efis[1]/input/lh-vor-adf", 1)
    result = await fg_pm.set_efis_nd(side="right", navaid1="OFF")
    assert result["efis"]["right"]["navaid1"] == 0
    assert result["efis"]["right"]["navaid1_label"] == "OFF"


async def test_set_efis_nd_works_while_paused(mock):
    # EFIS writes are direct panel properties with no FCS rules behind
    # them: they take and verify while paused (verified live 2026-12-15).
    mock.set_prop("/sim/freeze/master", True)
    result = await fg_pm.set_efis_nd(
        side="right", mode="PLAN", range_nm=160, overlays={"WPT": True}
    )
    r = result["efis"]["right"]
    assert r["mode"] == "PLAN"
    assert r["range_nm"] == 160
    assert r["overlays"]["WPT"] is True


async def test_set_efis_nd_errors(mock):
    await expect_tool_error(fg_pm.set_efis_nd(side="right"), "at least one")
    await expect_tool_error(fg_pm.set_efis_nd(mode="SPLAT"), "mode must be")
    await expect_tool_error(
        fg_pm.set_efis_nd(range_nm=30), "range must be one of"
    )
    await expect_tool_error(
        fg_pm.set_efis_nd(overlays={"BAD": True}), "unknown overlay"
    )
    await expect_tool_error(
        fg_pm.set_efis_nd(overlays={"CSTR": "yes"}), "must be true or false"
    )
    await expect_tool_error(fg_pm.set_efis_nd(navaid1="GPS"), "must be OFF, VOR, or ADF")
    await expect_tool_error(
        fg_pm.set_efis_nd(side="center", mode="ARC"),
        'side must be "left" or "right"',
    )


async def test_set_efis_nd_bad_request_not_half_applied(mock):
    # The whole request is validated before any write: the good mode
    # must not have been applied when the bad overlay is rejected.
    await expect_tool_error(
        fg_pm.set_efis_nd(mode="ARC", overlays={"BOGUS": True}),
        "unknown overlay",
    )
    s = await fg_pm.get_state()
    assert s["efis"]["right"]["mode"] == "NAV"


async def test_get_nd_image_returns_image_and_telemetry(mock):
    result = await fg_pm.get_nd_image("right")
    assert isinstance(result, list) and len(result) == 2
    image, telemetry = result
    assert isinstance(image, fg_pm.Image)
    assert image.data == PNG_1PX
    content = image.to_image_content()
    assert content.type == "image"
    assert content.mime_type == "image/png"
    assert base64.b64decode(content.data) == PNG_1PX
    # FO side: canvasindex 10 (Captain is 9)
    assert mock.last_canvasindex == "10"
    assert telemetry["side"] == "right"
    assert telemetry["efis"]["mode"] == "NAV"
    assert telemetry["efis"]["overlays"]["CSTR"] is False
    assert telemetry["route"]["to_waypoint"]["id"] == "ESELL"
    assert telemetry["route"]["to_waypoint"]["distance_nm"] == 2.25
    assert telemetry["route"]["next_waypoint"]["id"] == "KRDU-23L"


async def test_get_nd_image_left_is_captain_canvas(mock):
    result = await fg_pm.get_nd_image(side="left")
    assert mock.last_canvasindex == "9"
    assert result[1]["side"] == "left"
    assert result[1]["efis"]["mode"] == "NAV"


async def test_get_nd_image_serializes_to_image_and_text_blocks(mock):
    # The MCP wire contract: the list becomes one ImageContent block for
    # vision-capable clients plus one TextContent block with the JSON
    # telemetry. Verified through the real FastMCP client path.
    import json as _json

    from fastmcp import Client

    try:
        async with Client(fg_pm.mcp) as client:
            result = await client.call_tool("get_nd_image", {"side": "right"})
    finally:
        # The in-memory client runs the server lifespan, whose cleanup
        # closes the module's FG link; restore a fresh one for the tests
        # that follow.
        fg_pm.FG = fg_pm.FgLink(mock.url)
    blocks = result.content
    assert [b.type for b in blocks] == ["image", "text"]
    assert blocks[0].mime_type == "image/png"
    assert base64.b64decode(blocks[0].data) == PNG_1PX
    telemetry = _json.loads(blocks[1].text)
    assert telemetry["side"] == "right"
    assert telemetry["route"]["to_waypoint"]["id"] == "ESELL"


async def test_get_nd_image_invalid_side(mock):
    await expect_tool_error(
        fg_pm.get_nd_image("center"), 'side must be "left" or "right"'
    )


async def test_screenshot_bad_canvas_index(mock):
    await expect_tool_error(fg_pm.FG.screenshot(999), "no canvas index 999")


# ---------------------------------------------------------------------------
# get_pfd_image / get_ecam_image
# ---------------------------------------------------------------------------


async def test_get_pfd_image_right(mock):
    result = await fg_pm.get_pfd_image("right")
    image, telemetry = result
    assert isinstance(image, fg_pm.Image)
    assert image.data == PNG_1PX
    content = image.to_image_content()
    assert content.type == "image"
    assert content.mime_type == "image/png"
    assert mock.last_canvasindex == "12"  # PFD1 = FO
    assert telemetry["side"] == "right"
    p = telemetry["pfd"]
    assert p["ias_kt"] == 0.0
    assert p["heading_deg"] == 280.0
    assert p["autopilot"] == {"ap1": False, "ap2": False, "athr": False}
    assert p["baro"]["inHg"] == 29.92
    assert p["baro"]["hPa"] == 1013
    assert p["baro"]["std"] is False
    assert p["baro"]["unit"] == "hPa"


async def test_get_pfd_image_left(mock):
    result = await fg_pm.get_pfd_image(side="left")
    image, telemetry = result
    assert mock.last_canvasindex == "11"  # PFD0 = Captain
    assert telemetry["side"] == "left"
    assert telemetry["pfd"]["altitude_ft"] == 40.0


async def test_get_ecam_image_upper_default(mock):
    result = await fg_pm.get_ecam_image()
    image, telemetry = result
    assert isinstance(image, fg_pm.Image)
    assert mock.last_canvasindex == "13"  # upperECAM = E/WD
    assert telemetry["display"] == "upper"
    e = telemetry["ecam"]
    assert e["master_warning"] is False
    assert e["master_caution"] is False
    assert e["fuel_total_lbs"] == 8500


async def test_get_ecam_image_lower(mock):
    result = await fg_pm.get_ecam_image("lower")
    image, telemetry = result
    assert mock.last_canvasindex == "5"  # lowerECAM = SD
    assert telemetry["display"] == "lower"


async def test_get_pfd_ecam_image_errors(mock):
    await expect_tool_error(
        fg_pm.get_pfd_image("center"), 'side must be "left" or "right"'
    )
    await expect_tool_error(
        fg_pm.get_ecam_image("middle"), 'display must be "upper" or "lower"'
    )


async def test_get_ecam_image_warning_anchors(mock):
    mock.set_prop("/ECAM/warnings/master-caution-light", True)
    mock.set_prop("/consumables/fuel/tank[2]/level-lbs", None)
    result = await fg_pm.get_ecam_image("upper")
    telemetry = result[1]
    assert telemetry["ecam"]["master_caution"] is True
    assert telemetry["ecam"]["master_warning"] is False
    assert telemetry["ecam"]["fuel_total_lbs"] == 8000  # center tank missing


# ---------------------------------------------------------------------------
# wait_for_state
# ---------------------------------------------------------------------------


async def test_wait_for_state_met_immediately(mock):
    r = await fg_pm.wait_for_state(
        conditions=[
            "/instrumentation/airspeed-indicator/indicated-speed-kt >= 0"
        ],
        timeout_s=5,
    )
    assert r["met"] is True
    assert r["elapsed_s"] < 2
    assert r["paused"] is False
    assert r["match"] == "all"
    c = r["conditions"][0]
    assert c["met"] is True
    assert c["actual"] == 0.0
    assert c["value"] == 0.0


async def test_wait_for_state_met_after_delay(mock):
    mock.set_prop("/engines/engine[1]/n1", 5.0)

    async def spool_up():
        await asyncio.sleep(0.3)
        mock.set_prop("/engines/engine[1]/n1", 25.0)

    task = asyncio.create_task(spool_up())
    r = await fg_pm.wait_for_state(
        conditions=["/engines/engine[1]/n1 >= 19"],
        timeout_s=10,
    )
    await task
    assert r["met"] is True
    assert r["elapsed_s"] >= 0.25  # at least one poll cycle
    assert r["conditions"][0]["actual"] == 25.0


async def test_wait_for_state_timeout(mock):
    r = await fg_pm.wait_for_state(
        conditions=[
            "/instrumentation/airspeed-indicator/indicated-speed-kt > 10000"
        ],
        timeout_s=1,
    )
    assert r["met"] is False
    assert r["elapsed_s"] >= 1.0
    assert r["conditions"][0]["met"] is False
    assert r["conditions"][0]["actual"] == 0.0


async def test_wait_for_state_match_any_and_all(mock):
    mock.set_prop("/engines/engine[0]/n1", 5.0)
    mock.set_prop("/engines/engine[1]/n2", 70.0)
    conditions = [
        "/engines/engine[0]/n1 >= 19",  # unmet
        "/engines/engine[1]/n2 > 50",  # met
    ]
    r_any = await fg_pm.wait_for_state(
        conditions=conditions, match="any", timeout_s=1
    )
    assert r_any["met"] is True
    r_all = await fg_pm.wait_for_state(
        conditions=conditions, match="all", timeout_s=1
    )
    assert r_all["met"] is False


async def test_wait_for_state_bool_conditions(mock):
    r = await fg_pm.wait_for_state(
        conditions=["/gear/gear[0]/wow == true"], timeout_s=2
    )
    assert r["met"] is True
    r = await fg_pm.wait_for_state(
        conditions=["/gear/gear[0]/wow == false"], timeout_s=1
    )
    assert r["met"] is False


async def test_wait_for_state_paused_flag(mock):
    mock.set_prop("/sim/freeze/master", True)
    r = await fg_pm.wait_for_state(
        conditions=["/gear/gear[0]/wow == true"], timeout_s=1
    )
    assert r["paused"] is True
    assert r["met"] is True


async def test_wait_for_state_errors(mock):
    await expect_tool_error(
        fg_pm.wait_for_state(conditions=[]), "at least one condition"
    )
    await expect_tool_error(
        fg_pm.wait_for_state(conditions=["nonsense"]), "does not parse"
    )
    await expect_tool_error(
        fg_pm.wait_for_state(conditions=["/no/such/property >= 1"]),
        "property not found",
    )
    await expect_tool_error(
        fg_pm.wait_for_state(conditions=["/it-autoflight/text/lat == 1"]),
        "not numeric or boolean",
    )
    await expect_tool_error(
        fg_pm.wait_for_state(
            conditions=["/gear/gear[0]/wow == true"] * 9
        ),
        "at most 8",
    )
    await expect_tool_error(
        fg_pm.wait_for_state(
            conditions=["/gear/gear[0]/wow == true"], match="majority"
        ),
        'match must be "all" or "any"',
    )


async def test_route_telemetry_tolerates_missing_route(mock):
    for p in (
        "/autopilot/route-manager/wp[0]/id",
        "/autopilot/route-manager/wp[0]/dist",
        "/autopilot/route-manager/wp[0]/bearing-deg",
        "/autopilot/route-manager/wp[0]/true-bearing-deg",
        "/autopilot/route-manager/wp[0]/eta",
        "/autopilot/route-manager/wp[1]/id",
        "/autopilot/route-manager/wp[1]/dist",
        "/autopilot/route-manager/wp[1]/bearing-deg",
        "/autopilot/route-manager/wp[1]/true-bearing-deg",
    ):
        mock.set_prop(p, None)
    mock.set_prop("/autopilot/route-manager/active", False)
    s = await fg_pm.get_state()
    route = s["situation"]["route"]
    assert route["active"] is False
    assert route["to_waypoint"]["id"] is None
    assert route["to_waypoint"]["distance_nm"] is None
    assert route["next_waypoint"]["id"] is None


# ---------------------------------------------------------------------------
# set_clock
# ---------------------------------------------------------------------------


async def test_set_clock_chrono_start_stop_reset(mock):
    r = await fg_pm.set_clock(chrono="start")
    assert mock.get_prop("/instrumentation/efis[1]/inputs/CHRONO") == 1
    assert r["chrono"]["elapsed_sec"] == 0
    assert r["utc"] == "21:10:50"

    r = await fg_pm.set_clock(chrono="stop")
    assert mock.get_prop("/instrumentation/efis[1]/inputs/CHRONO") == 2

    r = await fg_pm.set_clock(chrono="reset")
    assert mock.get_prop("/instrumentation/efis[1]/inputs/CHRONO") == 0


async def test_set_clock_elapsed_time(mock):
    r = await fg_pm.set_clock(elapsed_time="run")
    assert mock.get_prop("/instrumentation/clock/et/et-selector") == 0

    r = await fg_pm.set_clock(elapsed_time="stop")
    assert mock.get_prop("/instrumentation/clock/et/et-selector") == 1

    r = await fg_pm.set_clock(elapsed_time="reset")
    assert mock.get_prop("/instrumentation/clock/et/et-selector") == 2


async def test_set_clock_both(mock):
    r = await fg_pm.set_clock(chrono="start", elapsed_time="run")
    assert mock.get_prop("/instrumentation/efis[1]/inputs/CHRONO") == 1
    assert mock.get_prop("/instrumentation/clock/et/et-selector") == 0
    assert "chrono" in r and "elapsed_time" in r and "utc" in r


async def test_set_clock_errors(mock):
    await expect_tool_error(fg_pm.set_clock(), "provide chrono=, elapsed_time=")
    await expect_tool_error(fg_pm.set_clock(chrono="toggle"), 'must be "start"')
    await expect_tool_error(fg_pm.set_clock(elapsed_time="pause"), 'must be "run"')


async def test_get_state_includes_nd_chrono(mock):
    s = await fg_pm.get_state()
    assert s["sim"]["nd_chrono_sec"] == 0


# ---------------------------------------------------------------------------
# get_airport_info
# ---------------------------------------------------------------------------


async def test_get_airport_info_krdu(mock):
    r = await fg_pm.get_airport_info("KRDU")
    a = r["airport"]
    assert a["id"] == "KRDU"
    assert a["name"] == "Raleigh Durham Intl"
    assert a["elevation_ft"] == 435  # 132.588 m * 3.28084 ≈ 435 ft
    assert len(a["runways"]) == 4
    rw05l = next(rw for rw in a["runways"] if rw["id"] == "05L")
    assert rw05l["length_ft"] == 9997  # 3047 m * 3.28084
    assert rw05l["heading_deg"] == 45.144561
    assert rw05l["surface"] == "concrete"
    # Comm organized by role
    comm = a["comm"]
    assert sorted(comm["TWR"]) == [119.3, 127.45]
    assert sorted(comm["GND"]) == [121.7, 121.9]
    assert comm["ATIS"] == [123.8]
    assert 128.3 in comm["APP"]
    # ILS approaches with runway matching
    ils = r["ils"]
    assert len(ils) == 2
    igkk = next(i for i in ils if i["id"] == "IGKK")
    assert igkk["name"] == "KRDU 05L ILS-cat-I"
    assert igkk["frequency_mhz"] == 109.1
    assert igkk["course_deg"] == 45.03
    assert igkk["runway"] == "05L"  # matched by name
    ilei = next(i for i in ils if i["id"] == "ILEI")
    assert ilei["runway"] == "23L"  # matched by name


async def test_get_airport_info_no_ils(mock):
    r = await fg_pm.get_airport_info("KRDU", include_ils=False)
    assert "ils" not in r
    assert r["airport"]["id"] == "KRDU"


async def test_get_airport_info_case_insensitive(mock):
    r = await fg_pm.get_airport_info("krdu")
    assert r["airport"]["id"] == "KRDU"


async def test_get_airport_info_errors(mock):
    await expect_tool_error(
        fg_pm.get_airport_info("ZZZZ"),
        "not found",
    )
    await expect_tool_error(
        fg_pm.get_airport_info("K"),
        "3-4 character ICAO",
    )
    await expect_tool_error(
        fg_pm.get_airport_info("KRDU!"),
        "3-4 character ICAO",
    )


# ---------------------------------------------------------------------------
# get_mcdu_text
# ---------------------------------------------------------------------------


async def test_get_mcdu_text_init_page(mock):
    r = await fg_pm.get_mcdu_text(side="left")
    assert r["title"] == "INIT"
    assert r["flight_number"] is None
    assert r["page"] is None
    assert r["page_total"] is None
    assert r["arrows"] == {
        "left": True, "right": True, "up": False, "down": False,
    }
    assert "temporary" not in r
    assert r["scratchpad"] == ""
    lines = r["lines"]
    assert [line["index"] for line in lines] == [1, 2, 3, 4, 5, 6]
    assert lines[0]["left"] == {
        "lsk": "LSK1L", "label": "CO RTE", "value": "NONE", "color": "cyan",
    }
    assert lines[0]["right"]["value"] == "KPHL/KRDU"
    assert lines[0]["right"]["color"] == "cyan"
    assert lines[2]["right"]["value"] == "IRS INIT"
    # Row 4 left is empty (the blank line Bob verified by eye)
    assert lines[3]["left"] == {
        "lsk": "LSK4L", "label": "", "value": "", "color": None,
    }
    assert lines[3]["right"]["value"] == "WIND"
    assert lines[5]["left"]["value"] == "FL340/-49°"
    assert all("center" not in line for line in lines)
    # 14 x 24 text block
    text = r["text"].split("\n")
    assert len(text) == 14
    assert all(len(line) == 24 for line in text)
    assert text[0].strip() == "INIT" or "INIT" in text[0]  # centered, tabs at right
    assert text[0].rstrip().endswith("<->")
    assert text[1].startswith("CO RTE")
    assert text[2].startswith("NONE")
    assert text[7].strip() == ""  # row 4 label line is blank
    assert "WIND" in text[8]
    assert text[13].strip() == ""


async def test_get_mcdu_text_menu_page_right_side(mock):
    r = await fg_pm.get_mcdu_text()  # default side: right (MCDU2)
    assert r["title"] == "MCDU MENU"
    assert r["arrows"] == {
        "left": False, "right": False, "up": False, "down": False,
    }
    # Leading spaces are the authentic submenu-prompt indentation
    assert r["lines"][0]["left"]["value"].strip() == "FMGC"
    assert r["lines"][1]["left"]["value"].strip() == "ATSU"
    assert r["lines"][2]["left"]["value"].strip() == "AIDS"
    assert r["lines"][3]["left"]["value"].strip() == "CFDS"


async def test_get_mcdu_text_glyphs_and_placeholders(mock):
    # A PERF-TO-like page: composed center line, placeholder brackets
    # with stroke-drawn children, revision star, submenu arrows.
    elements = [
        {"id": "Simple_Title", "t": "TAKE OFF", "vis": 1, "fill": "rgb(255,255,255)", "x": 517.0, "y": 44.0},
        {"id": "Simple_L1S", "t": "V1", "vis": 1, "fill": "rgb(255,255,255)", "x": 93.0, "y": 109.0},
        {"id": "PERFTO_V1", "vis": 1, "x": 75.0, "y": 166.0,
         "path": "/canvas/by-index/texture[18]/group/group[9]/group[1]"},
        {"id": "rect4343", "vis": 1, "x": 948.7, "y": 166.0, "fill": "none",
         "stroke": "rgb(187,97,0)",
         "path": "/canvas/by-index/texture[18]/group/group[9]/group[1]/path"},
        {"id": "Simple_C1S", "t": "FLP RETR", "vis": 1, "fill": "rgb(255,255,255)", "x": 516.0, "y": 109.0},
        {"id": "PERFTO_F", "t": "F", "vis": 1, "fill": "#ffffff", "x": 408.0, "y": 173.0},
        {"id": "PERFTO_FE", "t": "=", "vis": 1, "fill": "#ffffff", "x": 445.0, "y": 173.0},
        {"id": "Simple_C1", "t": "146", "vis": 1, "fill": "rgb(13,192,75)", "x": 517.0, "y": 173.0},
        {"id": "Simple_R2S", "t": "TO SHIFT ", "vis": 1, "fill": "rgb(255,255,255)", "x": 932.0, "y": 227.0},
        {"id": "Simple_R2", "t": "[M][ ]  ", "vis": 1, "fill": "rgb(22,153,182)", "x": 914.0, "y": 278.0},
        {"id": "PERFTO_TOSHIFT", "vis": 1, "x": 988.0, "y": 284.0},
        {"id": "Simple_L6S", "t": "UPLINK", "vis": 1, "fill": "rgb(255,255,255)", "x": 93.0, "y": 700.0},
        {"id": "Simple_L6", "t": " TO DATA", "vis": 1, "fill": "rgb(255,255,255)", "x": 111.0, "y": 758.0},
        {"id": "Simple_L6_Arrow", "vis": 1, "x": 33.0, "y": 758.0},
        {"id": "Simple_R6S", "t": "NEXT", "vis": 1, "fill": "rgb(255,255,255)", "x": 932.0, "y": 700.0},
        {"id": "Simple_R6", "t": "PHASE ", "vis": 1, "fill": "rgb(255,255,255)", "x": 914.0, "y": 758.0},
        {"id": "Simple_R6_Arrow", "vis": 1, "x": 991.0, "y": 758.0},
        {"id": "Scratchpad", "t": "AOC ACT F-PLN UPLINK", "vis": 1,
         "fill": "rgb(255,255,255)", "x": 213.0, "y": 821.0},
    ]
    mock.seed_mcdu_mirror("left", elements)
    r = await fg_pm.get_mcdu_text("left")
    assert r["title"] == "TAKE OFF"
    # Placeholder bracket synthesis with amber from the rect strokes
    l1l = r["lines"][0]["left"]
    assert l1l["label"] == "V1"
    assert l1l["value"] == "[ ]"
    assert l1l["entry_box"] is True
    assert l1l["color"] == "amber"
    # Composed center line: three text elements join into "F=146"
    center = r["lines"][0]["center"]
    assert center["label"] == "FLP RETR"
    assert center["value"] == "F=146"
    assert center["color"] == "green"  # rightmost element (146) colors it
    # Revision star appended to the TO SHIFT field
    l2r = r["lines"][1]["right"]
    assert l2r["label"] == "TO SHIFT"
    assert l2r["value"] == "[M][ ]*"
    assert l2r["rev_active"] is True
    # Submenu arrows with FCOM "page" semantics
    l6l = r["lines"][5]["left"]
    assert l6l["value"] == "<TO DATA"
    assert l6l["action"] == "page"
    l6r = r["lines"][5]["right"]
    assert l6r["value"] == "PHASE>"
    assert l6r["action"] == "page"
    assert r["scratchpad"] == "AOC ACT F-PLN UPLINK"
    # No raw element ids leak into the text block
    assert "PERFTO" not in r["text"]
    assert "Simple" not in r["text"]


async def test_get_mcdu_text_tmpy_and_overfly(mock):
    elements = [
        {"id": "FPLN_FROM", "t": "FROM", "vis": 1, "fill": "#ffffff", "x": 176.0, "y": 48.0},
        {"id": "FPLN_TMPY", "t": "TMPY", "vis": 1, "fill": "#ffff00", "x": 348.0, "y": 55.0},
        {"id": "FPLN_Callsign", "t": "3333", "vis": 1, "fill": "#ffffff", "x": 744.0, "y": 47.0},
        {"id": "ArrowLeft", "vis": 1, "x": 936.0, "y": 47.0},
        {"id": "ArrowRight", "vis": 1, "x": 975.0, "y": 47.0},
        {"id": "Simple_L3", "t": "TEBEE@", "vis": 1, "fill": "rgb(237,237,0)", "x": 111.0, "y": 397.0},
        {"id": "Simple_C3S", "t": "TRK200°", "vis": 1, "fill": "rgb(255,255,255)", "x": 516.0, "y": 345.0},
        {"id": "text3627", "t": "TMPY", "vis": 1, "fill": "#bb6100", "x": 142.0, "y": 700.0},
        {"id": "text3623", "t": "ERASE", "vis": 1, "fill": "#bb6100", "x": 180.0, "y": 758.0},
        {"id": "text3729", "t": "TMPY", "vis": 1, "fill": "#bb6100", "x": 882.0, "y": 700.0},
        {"id": "text3725", "t": "INSERT", "vis": 1, "fill": "#bb6100", "x": 821.0, "y": 758.0},
        {"id": "FPLN_TMPY_group", "vis": 1, "x": 514.0, "y": 402.0},
        {"id": "Scratchpad", "vis": 1, "fill": "rgb(255,255,255)", "x": 213.0, "y": 821.0},
    ]
    mock.seed_mcdu_mirror("left", elements)
    r = await fg_pm.get_mcdu_text("left")
    assert r["temporary"] is True
    assert r["title"] == "FROM TMPY"
    assert r["flight_number"] == "3333"
    assert r["arrows"]["left"] is True
    assert r["arrows"]["right"] is True
    # The @ character is the font-mapped overfly triangle
    l3 = r["lines"][2]["left"]
    assert l3["value"] == "TEBEEΔ"
    assert l3["waypoint"] == {"ident": "TEBEE", "overfly": True}
    assert l3["color"] == "yellow"
    # TMPY revision prompts (unnamed glyphs, synthesized by state)
    l6l = r["lines"][5]["left"]
    assert l6l["value"] == "←ERASE"
    assert l6l["action"] == "erase"
    assert l6l["label"] == "TMPY"
    l6r = r["lines"][5]["right"]
    assert l6r["value"] == "INSERT*"
    assert l6r["action"] == "insert"
    assert "←ERASE" in r["text"]
    assert "INSERT*" in r["text"]
    assert "FROM TMPY" in r["text"].split("\n")[0]  # centered title line


async def test_get_mcdu_text_entry_box_composition(mock):
    # The unfilled INIT pattern (live-verified 2026-12-16): named
    # PAGE_Field groups with stroke-drawn rect children. FROM/TO has a
    # parent group with origin/destination sub-clusters flanking the
    # slash text; the assembler must dedup ancestors and interleave.
    elements = [
        {"id": "Simple_Title", "t": "INIT", "vis": 1, "fill": "rgb(255,255,255)", "x": 517.0, "y": 44.0},
        {"id": "Simple_L1S", "t": "CO RTE", "vis": 1, "fill": "rgb(255,255,255)", "x": 93.0, "y": 109.0},
        {"id": "INITA_CoRoute", "vis": 1, "x": 213.0, "y": 166.0,
         "path": "/canvas/by-index/texture[18]/group/group[4]/group[3]"},
        {"id": "rect4302", "vis": 1, "x": 870.0, "y": 166.0, "fill": "none",
         "stroke": "#bb6100",
         "path": "/canvas/by-index/texture[18]/group/group[4]/group[3]/path"},
        {"id": "Simple_R1S", "t": "FROM/TO", "vis": 1, "fill": "rgb(255,255,255)", "x": 932.0, "y": 109.0},
        {"id": "Simple_R1", "t": "/", "vis": 1, "fill": "#bb6100", "x": 914.0, "y": 160.0},
        {"id": "INITA_FromTo", "vis": 1, "x": 821.0, "y": 160.0,
         "path": "/canvas/by-index/texture[18]/group/group[4]/group[2]"},
        {"id": "g4310", "vis": 1, "x": 713.0, "y": 166.0,
         "path": "/canvas/by-index/texture[18]/group/group[4]/group[2]/group[1]"},
        {"id": "rect4312", "vis": 1, "x": 988.0, "y": 166.0, "fill": "none",
         "stroke": "#bb6100",
         "path": "/canvas/by-index/texture[18]/group/group[4]/group[2]/group[1]/path"},
        {"id": "g4304", "vis": 1, "x": 929.0, "y": 166.0,
         "path": "/canvas/by-index/texture[18]/group/group[4]/group[2]/group"},
        {"id": "rect4288", "vis": 1, "x": 988.0, "y": 166.0, "fill": "none",
         "stroke": "#bb6100",
         "path": "/canvas/by-index/texture[18]/group/group[4]/group[2]/group/path"},
        {"id": "Simple_L3S", "t": "FLT NBR", "vis": 1, "fill": "rgb(255,255,255)", "x": 93.0, "y": 345.0},
        {"id": "INITA_FltNbr", "vis": 1, "x": 174.0, "y": 403.0,
         "path": "/canvas/by-index/texture[18]/group/group[4]/group[4]"},
        {"id": "rect4375", "vis": 1, "x": 988.0, "y": 166.0, "fill": "none",
         "stroke": "#bb6100",
         "path": "/canvas/by-index/texture[18]/group/group[4]/group[4]/path"},
        {"id": "Scratchpad", "t": "GPS PRIMARY", "vis": 1,
         "fill": "rgb(255,255,255)", "x": 213.0, "y": 821.0},
    ]
    mock.seed_mcdu_mirror("left", elements)
    r = await fg_pm.get_mcdu_text("left")
    # Single box field (CO RTE): plain placeholder, amber from strokes
    l1l = r["lines"][0]["left"]
    assert l1l["value"] == "[ ]"
    assert l1l["entry_box"] is True
    assert l1l["color"] == "amber"
    # FROM/TO: slash text interleaved between the two box clusters
    # (ancestor groups deduped -- exactly two boxes plus the slash)
    l1r = r["lines"][0]["right"]
    assert l1r["value"] == "[ ]/[ ]"
    assert l1r["entry_box"] is True
    assert l1r["color"] == "amber"
    # FLT NBR: another single box
    l3l = r["lines"][2]["left"]
    assert l3l["value"] == "[ ]"
    assert l3l["entry_box"] is True
    assert "[ ]/[ ]" in r["text"]


async def test_get_mcdu_text_errors(mock):
    await expect_tool_error(
        fg_pm.get_mcdu_text("center"), 'side must be "left" or "right"'
    )
    # Walk died mid-way: the mirror status never reached "done"
    mock.set_prop("/pm/mcdu/readback/left/status", "walking")
    await expect_tool_error(
        fg_pm.get_mcdu_text("left"), "did not complete"
    )
    # Canvas present but empty
    mock.seed_mcdu_mirror("right", [])
    await expect_tool_error(fg_pm.get_mcdu_text("right"), "no MCDU elements")
    # Mirror missing entirely (walk never ran)
    for k in [k for k in mock._props if k.startswith("/pm/mcdu/readback/left/")]:
        del mock._props[k]
    await expect_tool_error(fg_pm.get_mcdu_text("left"), "mirror is missing")


# ---------------------------------------------------------------------------
# press_mcdu_keys
# ---------------------------------------------------------------------------


async def test_press_mcdu_keys_expansion_and_routing(mock):
    r = await fg_pm.press_mcdu_keys(
        keys=["INIT", "KPHL/KRDU", "LSK1R", "138", "LSK1L"],
        side="left",
        inter_key_ms=0,
        settle_ms=0,
    )
    assert mock.mcdu_keys_pressed == [
        ("pagebutton", "init", 0),
        ("button", "K", 0), ("button", "P", 0), ("button", "H", 0),
        ("button", "L", 0), ("button", "SLASH", 0), ("button", "K", 0),
        ("button", "R", 0), ("button", "D", 0), ("button", "U", 0),
        ("rskbutton", "1", 0),
        ("button", "1", 0), ("button", "3", 0), ("button", "8", 0),
        ("lskbutton", "1", 0),
    ]
    # Canonical names echoed; text expanded character by character
    assert r["pressed"] == [
        "INIT", "K", "P", "H", "L", "/", "K", "R", "D", "U",
        "LSK1R", "1", "3", "8", "LSK1L",
    ]
    # The settled screen comes back in the get_mcdu_text format
    assert r["title"] == "INIT"
    assert r["lines"][0]["left"]["label"] == "CO RTE"


async def test_press_mcdu_keys_special_characters(mock):
    r = await fg_pm.press_mcdu_keys(
        keys=["fl340/-49"], side="left", inter_key_ms=0, settle_ms=0
    )
    # Lowercase upper-cased; '-' becomes PLUSMINUS; '/' becomes SLASH
    assert [arg for _, arg, _ in mock.mcdu_keys_pressed] == [
        "F", "L", "3", "4", "0", "SLASH", "PLUSMINUS", "4", "9",
    ]
    assert r["pressed"] == [
        "F", "L", "3", "4", "0", "/", "PLUS_MINUS", "4", "9",
    ]


async def test_press_mcdu_keys_clr_and_ovfy(mock):
    await fg_pm.press_mcdu_keys(
        keys=["OVFY", "CLR", "CLR_ALL", "SP"],
        side="left",
        inter_key_ms=0,
        settle_ms=0,
    )
    assert mock.mcdu_keys_pressed == [
        ("button", "OVFY", 0),
        ("button", "CLR", 0),
        ("button", "LONGCLR", 0),
        ("button", "SP", 0),
    ]


async def test_press_mcdu_keys_slew_and_right_side(mock):
    await fg_pm.press_mcdu_keys(
        keys=["PREV_PAGE", "NEXT_PAGE", "UP", "DOWN", "F-PLN"],
        side="right",
        inter_key_ms=0,
        settle_ms=0,
    )
    assert mock.mcdu_keys_pressed == [
        ("arrowbutton", "left", 1),
        ("arrowbutton", "right", 1),
        ("arrowbutton", "up", 1),
        ("arrowbutton", "down", 1),
        ("pagebutton", "f-pln", 1),
    ]


async def test_press_mcdu_keys_menu_page_guard(mock):
    mock.set_prop("/MCDU[1]/page", "MCDU")
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=["INIT"], side="right"),
        "MENU page",
    )
    assert mock.mcdu_keys_pressed == []  # nothing pressed on refusal
    # LSK-first sequences proceed (LSK1L selects a system off the menu)
    r = await fg_pm.press_mcdu_keys(
        keys=["LSK1L", "INIT"], side="right", inter_key_ms=0, settle_ms=0
    )
    assert ("lskbutton", "1", 1) in mock.mcdu_keys_pressed
    assert r["title"] == "MCDU MENU"  # seeded right-unit fixture
    assert r["pressed"][0] == "LSK1L"


async def test_press_mcdu_keys_guards(mock):
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=[]), "at least one key"
    )
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=["LSK7L"]), "looks like a key name"
    )
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=["CLR_ALL2"]), "looks like a key name"
    )
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=["PREV_PAGES"]), "looks like a key name"
    )
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=["138°"]), "no key for"
    )
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=["X" * 23], side="left"), "scratchpad"
    )
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=["A"] * 65, side="left"), "maximum is 64"
    )
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=["INIT"], side="center"),
        'side must be "left" or "right"',
    )
    # Validation errors press nothing
    assert mock.mcdu_keys_pressed == []


async def test_press_mcdu_keys_sequence_cap(mock):
    # Ten legal 22-char items expand past the 200-press sequence cap
    long_items = ["ABCDEFGHIJKLMNOPQRSTUV"] * 10
    await expect_tool_error(
        fg_pm.press_mcdu_keys(keys=long_items, side="left"),
        "200",
    )
    assert mock.mcdu_keys_pressed == []


async def test_press_mcdu_keys_split_string_workaround(mock):
    # Typing literal text that collides with a canonical key name:
    # split it so each part is text, not a key
    await fg_pm.press_mcdu_keys(
        keys=["PE", "RF"], side="left", inter_key_ms=0, settle_ms=0
    )
    assert mock.mcdu_keys_pressed == [
        ("button", "P", 0), ("button", "E", 0),
        ("button", "R", 0), ("button", "F", 0),
    ]


# ---------------------------------------------------------------------------
# set_vertical_mode (ALT knob open/managed)
# ---------------------------------------------------------------------------


async def test_set_vertical_mode_open_descent(mock):
    airborne(mock)
    mock.set_prop("/instrumentation/altimeter/indicated-altitude-ft", 3000.0)
    mock.set_prop("/it-autoflight/input/alt", 2000)  # window below
    r = await fg_pm.set_vertical_mode(mode="open")
    v = r["fcu"]["vertical"]
    assert v["mode"] == 4
    assert v["mode_label"] == "FLCH"
    assert v["vert_engaged"] == 4
    assert r["fcu"]["fma"]["vert"] == "SPD DES"


async def test_set_vertical_mode_open_climb(mock):
    airborne(mock)
    mock.set_prop("/instrumentation/altimeter/indicated-altitude-ft", 3000.0)
    mock.set_prop("/it-autoflight/input/alt", 5000)  # window above
    r = await fg_pm.set_vertical_mode(mode="open")
    assert r["fcu"]["vertical"]["vert_engaged"] == 4
    assert r["fcu"]["fma"]["vert"] == "SPD CLB"


async def test_set_vertical_mode_managed_descent(mock):
    airborne(mock)
    mock.set_prop("/instrumentation/altimeter/indicated-altitude-ft", 3000.0)
    mock.set_prop("/it-autoflight/input/alt", 2000)
    r = await fg_pm.set_vertical_mode(mode="managed")
    v = r["fcu"]["vertical"]
    assert v["mode"] == 8  # input/vert = 8 (CLB/DES)
    assert v["vert_engaged"] == 4  # engages through FLCH per FMGC source
    assert r["fcu"]["fma"]["vert"] == "DES"


async def test_set_vertical_mode_managed_climb(mock):
    airborne(mock)
    mock.set_prop("/instrumentation/altimeter/indicated-altitude-ft", 3000.0)
    mock.set_prop("/it-autoflight/input/alt", 5000)
    r = await fg_pm.set_vertical_mode(mode="managed")
    assert r["fcu"]["fma"]["vert"] == "CLB"


async def test_set_vertical_mode_alt_cap_when_close(mock):
    airborne(mock)
    mock.set_prop("/instrumentation/altimeter/indicated-altitude-ft", 3000.0)
    mock.set_prop("/it-autoflight/input/alt", 3100)  # within 250 ft
    r = await fg_pm.set_vertical_mode(mode="open")
    v = r["fcu"]["vertical"]
    assert v["mode"] == 4
    assert v["vert_engaged"] == 0  # ALT CAP, not FLCH


async def test_set_vertical_mode_refused_on_ground(mock):
    await expect_tool_error(
        fg_pm.set_vertical_mode(mode="open"), "Unable while weight-on-wheels"
    )


async def test_set_vertical_mode_paused(mock):
    airborne(mock)
    mock.set_prop("/instrumentation/altimeter/indicated-altitude-ft", 3000.0)
    mock.set_prop("/it-autoflight/input/alt", 2000)
    mock.set_prop("/sim/freeze/master", True)
    await expect_tool_error(fg_pm.set_vertical_mode(mode="open"), "paused")
    assert mock.get_prop("/it-autoflight/input/vert") == 4  # latched


# ---------------------------------------------------------------------------
# FgLink itself
# ---------------------------------------------------------------------------


async def test_unreachable_flightgear_error(mock):
    dead = fg_pm.FgLink("http://127.0.0.1:1")  # nothing listens here
    original = fg_pm.FG
    fg_pm.FG = dead
    try:
        await expect_tool_error(fg_pm.get_state(), "cannot reach FlightGear")
        await expect_tool_error(
            fg_pm.get_nd_image("right"), "cannot reach FlightGear"
        )
    finally:
        await dead.close()
        fg_pm.FG = original


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

TESTS = [
    test_get_state_shape,
    test_get_state_reports_paused,
    test_set_speed_selected_from_managed,
    test_set_speed_mach,
    test_set_speed_managed,
    test_set_speed_managed_unavailable,
    test_set_speed_errors,
    test_set_heading_selected,
    test_set_heading_selected_from_showing_window_is_hdgsel,
    test_set_heading_managed,
    test_set_heading_managed_unavailable,
    test_set_altitude_rounds_and_clamps,
    test_tune_radio,
    test_tune_radio_errors,
    test_set_transponder_ground_auto_mode,
    test_set_transponder_airborne_altitude,
    test_set_transponder_errors,
    test_set_flaps_1f_when_slow,
    test_set_flaps_conf_1_when_fast,
    test_set_flaps_detents,
    test_set_flaps_1f_auto_retract_at_210kt,
    test_set_flaps_invalid_position,
    test_set_flaps_paused_is_queued_action,
    test_set_gear_up_refused_on_ground,
    test_set_gear_down_on_ground_goes_to_gate,
    test_set_gear_airborne_cycle,
    test_set_gear_paused_is_queued_action,
    test_press_fcu_button_spd_mach,
    test_press_fcu_button_hdg_trk,
    test_press_fcu_button_unit_toggles_work_paused,
    test_press_fcu_button_appr_arms,
    test_press_fcu_button_appr_disarms,
    test_press_fcu_button_loc_silent_noop_on_ground,
    test_press_fcu_button_appr_paused,
    test_press_fcu_button_invalid,
    test_set_autopilot_engage,
    test_set_autopilot_skip_and_disengage,
    test_set_autopilot_blocked_engage,
    test_set_autopilot_paused,
    test_set_autopilot_requires_an_argument,
    test_set_baro_inhg,
    test_set_baro_hpa,
    test_set_baro_std,
    test_set_baro_errors,
    test_set_course,
    test_set_course_wraps_360,
    test_set_course_invalid_unit,
    test_set_autobrake_airborne_lo_med,
    test_set_autobrake_max_is_ground_rto,
    test_set_autobrake_precondition_errors,
    test_set_autobrake_off,
    test_set_parking_brake,
    test_set_parking_brake_airborne_challenge,
    test_set_vs_engages_and_targets,
    test_set_vs_switches_display_from_fpa,
    test_set_vs_clamps_and_rounds_like_the_knob,
    test_set_vs_refused_on_ground,
    test_set_vs_paused_is_queued,
    test_set_fpa_engages_and_targets,
    test_set_fpa_switches_display_from_vs,
    test_set_fpa_clamps_and_rounds_like_the_knob,
    test_set_fpa_refused_on_ground,
    test_set_speedbrake_arm,
    test_set_speedbrake_extend_cancels_arm,
    test_set_speedbrake_flight_deflection_limited,
    test_speedbrake_auto_deploy_on_touchdown,
    test_set_speedbrake_down,
    test_set_speedbrake_paused_is_queued,
    test_set_speedbrake_invalid,
    test_set_efis_nd_mode_and_range,
    test_set_efis_nd_airbus_mode_names,
    test_set_efis_nd_all_overlays,
    test_set_efis_nd_overlays_partial_and_case_tolerant,
    test_set_efis_nd_navaids,
    test_set_efis_nd_navaid_off,
    test_set_efis_nd_works_while_paused,
    test_set_efis_nd_errors,
    test_set_efis_nd_bad_request_not_half_applied,
    test_get_nd_image_returns_image_and_telemetry,
    test_get_nd_image_left_is_captain_canvas,
    test_get_nd_image_serializes_to_image_and_text_blocks,
    test_get_nd_image_invalid_side,
    test_screenshot_bad_canvas_index,
    test_get_pfd_image_right,
    test_get_pfd_image_left,
    test_get_ecam_image_upper_default,
    test_get_ecam_image_lower,
    test_get_pfd_ecam_image_errors,
    test_get_ecam_image_warning_anchors,
    test_wait_for_state_met_immediately,
    test_wait_for_state_met_after_delay,
    test_wait_for_state_timeout,
    test_wait_for_state_match_any_and_all,
    test_wait_for_state_bool_conditions,
    test_wait_for_state_paused_flag,
    test_wait_for_state_errors,
    test_get_airport_info_krdu,
    test_get_airport_info_no_ils,
    test_get_airport_info_case_insensitive,
    test_get_airport_info_errors,
    test_set_clock_chrono_start_stop_reset,
    test_set_clock_elapsed_time,
    test_set_clock_both,
    test_set_clock_errors,
    test_get_state_includes_nd_chrono,
    test_route_telemetry_tolerates_missing_route,
    test_get_mcdu_text_init_page,
    test_get_mcdu_text_menu_page_right_side,
    test_get_mcdu_text_glyphs_and_placeholders,
    test_get_mcdu_text_tmpy_and_overfly,
    test_get_mcdu_text_entry_box_composition,
    test_get_mcdu_text_errors,
    test_press_mcdu_keys_expansion_and_routing,
    test_press_mcdu_keys_special_characters,
    test_press_mcdu_keys_clr_and_ovfy,
    test_press_mcdu_keys_slew_and_right_side,
    test_press_mcdu_keys_menu_page_guard,
    test_press_mcdu_keys_guards,
    test_press_mcdu_keys_sequence_cap,
    test_press_mcdu_keys_split_string_workaround,
    test_set_vertical_mode_open_descent,
    test_set_vertical_mode_open_climb,
    test_set_vertical_mode_managed_descent,
    test_set_vertical_mode_managed_climb,
    test_set_vertical_mode_alt_cap_when_close,
    test_set_vertical_mode_refused_on_ground,
    test_set_vertical_mode_paused,
    test_unreachable_flightgear_error,
]


async def main() -> int:
    mock = MockFG()
    mock.start()
    fg_pm.FG = fg_pm.FgLink(mock.url)
    failures = 0
    try:
        for test in TESTS:
            mock.reset()
            try:
                await test(mock)
                print(f"PASS  {test.__name__}")
            except Exception:
                failures += 1
                print(f"FAIL  {test.__name__}")
                print("      " + traceback.format_exc().replace("\n", "\n      "))
    finally:
        await fg_pm.FG.close()
        mock.stop()

    print()
    print(f"{len(TESTS) - failures}/{len(TESTS)} tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
