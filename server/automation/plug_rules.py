"""
Smart Plug & IR AC Automation Rules Module.

Evaluates moving averages of the most recent valid sensor readings
from the SQLite database and enforces automated control decisions:

  1. Humidifier (Tapo Smart Plug):
     - Turn ON if average humidity < 93% (tweakable).
     - Turn OFF if average humidity > 96% (tweakable).

  2. Air Conditioner (ESP32 GPIO 14 IR Blaster — Galanz GZ-1002B-E3, Fan always High):
     - Priority 1 (Temperature):
       * If avg_temp > 26.0°C (tweakable): Turn ON COOL mode at 20°C (tweakable), Fan High.
       * When avg_temp <= 23.0°C (tweakable): Turn AC OFF if not off already.
       * Between 23°C and 26°C while in COOL mode: maintain COOL until <= 23°C.
     - Priority 2 (Humidity — evaluated when P1 COOL is not active):
       * If avg_humid > 92.0% (tweakable): Turn ON DRY mode at 25°C (tweakable), Fan High.
       * Stay ON in DRY mode until avg_humid <= 89.0% (tweakable), then turn OFF.
     - Priority 3 (Consecutive OFF Fan Circulation — handled by AutomationScheduler):
       * If AC has been OFF consecutively for 4 hours (tweakable), turn ON FAN mode (High) for 15 mins.
       * P1 or P2 immediately preempts P3 Fan if triggered.

  3. Space Heater (Tapo Smart Plug):
     - Turn ON if average temperature < 22°C (tweakable).
     - Stays ON until average temperature >= 26°C (tweakable), then turns OFF.

  4. Exhaust Fan (Tapo Smart Plug - Humidity Trigger):
     - Turn ON for 3 minutes (tweakable) whenever average humidity exceeds 96% (tweakable).

  5. Safety Interlocks:
     - Mutual exclusion between AC (IR) and Space Heater (never run simultaneously).
"""

import asyncio
from datetime import datetime
from typing import Dict, Any, List, Optional, Tuple

from config import get_automation_settings, get_device_registry
from database import get_recent_readings_for_automation, get_plug_state_record, get_ac_ir_state
from services.smart_plug_service import control_plug
from services.ir_ac_service import send_ac_ir_command
from automation.scheduler import scheduler

# Concurrency lock to prevent simultaneous automation evaluations
_EVALUATION_LOCK = asyncio.Lock()


def evaluate_humidifier_rule(
    avg_humid: float,
    current_state: str,
    settings: dict
) -> tuple[Optional[str], str]:
    """Evaluate Humidifier Tapo smart plug rule."""
    low_h = settings.get("humidifier_humid_low", 93.0)
    high_h = settings.get("humidifier_humid_high", 96.0)

    if avg_humid < low_h:
        if current_state != "ON":
            return ("ON", f"Low humidity ({avg_humid:.1f}% < {low_h:.1f}% threshold) - Humidifier turned ON")
        return (None, f"Humidity is low ({avg_humid:.1f}%), Humidifier already ON")

    if avg_humid > high_h:
        if current_state != "OFF":
            return ("OFF", f"High humidity reached ({avg_humid:.1f}% > {high_h:.1f}% threshold) - Humidifier turned OFF")
        return (None, f"Humidity is sufficient ({avg_humid:.1f}%), Humidifier already OFF")

    return (None, f"Humidity ({avg_humid:.1f}%) within optimal deadband [{low_h:.1f}% - {high_h:.1f}%]")


def evaluate_heater_rule(
    avg_temp: float,
    current_state: str,
    settings: dict
) -> tuple[Optional[str], str]:
    """Evaluate Space Heater Tapo smart plug rule."""
    low = settings.get("heater_temp_low", 22.0)
    high = settings.get("heater_temp_high", 26.0)

    if avg_temp < low:
        if current_state != "ON":
            return ("ON", f"Low temp ({avg_temp:.1f}°C < {low:.1f}°C threshold) - Heater turned ON until {high:.1f}°C")
        return (None, f"Temp is low ({avg_temp:.1f}°C), Heater already ON")

    if avg_temp >= high:
        if current_state != "OFF":
            return ("OFF", f"Target temp reached ({avg_temp:.1f}°C >= {high:.1f}°C threshold) - Heater turned OFF")
        return (None, f"Temp is warm ({avg_temp:.1f}°C), Heater already OFF")

    if current_state == "ON":
        return (None, f"Heater active ({avg_temp:.1f}°C) heating up to target {high:.1f}°C")

    return (None, f"Temp ({avg_temp:.1f}°C) in deadband [{low:.1f}°C - {high:.1f}°C], Heater idle")


def evaluate_ac_ir_rule(
    avg_temp: float,
    avg_humid: float,
    ac_ir_state: Dict[str, Any],
    settings: dict,
    ac_fan_cycle_active: bool = False,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Evaluate 3-priority IR AC control rule (fan always High):
      Priority 1: Temp > ac_temp_high (26°C) -> COOL at ac_cool_target_temp (20°C), OFF when <= ac_temp_low (23°C)
      Priority 2: Humid > ac_dry_humid_high (92%) -> DRY at ac_dry_target_temp (25°C), OFF when <= ac_dry_humid_low (89%)
      Priority 3: Scheduled Fan-only circulation (managed by scheduler timer)

    Returns:
      (desired_cmd_dict_or_None, reason_str)
      desired_cmd_dict = {"power": bool, "mode": str, "temp": int, "fan": str, "priority": int}
    """
    cool_high = settings.get("ac_temp_high", 26.0)
    cool_low = settings.get("ac_temp_low", 23.0)
    cool_target = int(settings.get("ac_cool_target_temp", 20))

    dry_high = settings.get("ac_dry_humid_high", 92.0)
    dry_low = settings.get("ac_dry_humid_low", 89.0)
    dry_target = int(settings.get("ac_dry_target_temp", 25))

    fan_speed = "high"

    cur_power = bool(ac_ir_state.get("power", False))
    cur_mode = (ac_ir_state.get("mode") or "OFF").lower()
    cur_temp = int(ac_ir_state.get("target_temp") or cool_target)
    cur_fan = (ac_ir_state.get("fan_speed") or "high").lower()
    cur_verified = bool(ac_ir_state.get("is_verified", False))

    # ── Determine desired state by strict priority ──
    desired: Optional[Dict[str, Any]] = None
    reason = ""

    # Priority 1: High Temperature -> COOL 20°C
    p1_active = False
    if avg_temp > cool_high:
        p1_active = True
        reason = f"[P1] Temp {avg_temp:.1f}°C > {cool_high:.1f}°C -> IR COOL {cool_target}°C (High Fan)"
    elif cur_power and cur_mode == "cool" and avg_temp > cool_low:
        p1_active = True
        reason = f"[P1] Holding COOL {cool_target}°C until temp <= {cool_low:.1f}°C (now {avg_temp:.1f}°C)"

    if p1_active:
        desired = {"power": True, "mode": "cool", "temp": cool_target, "fan": fan_speed, "priority": 1}
    else:
        # Priority 2: High Humidity -> DRY 25°C
        p2_active = False
        if avg_humid > dry_high:
            p2_active = True
            reason = f"[P2] Humidity {avg_humid:.1f}% > {dry_high:.1f}% -> IR DRY {dry_target}°C (High Fan)"
        elif cur_power and cur_mode == "dry" and avg_humid > dry_low:
            p2_active = True
            reason = f"[P2] Holding DRY {dry_target}°C until humidity <= {dry_low:.1f}% (now {avg_humid:.1f}%)"

        if p2_active:
            desired = {"power": True, "mode": "dry", "temp": dry_target, "fan": fan_speed, "priority": 2}
        elif ac_fan_cycle_active:
            # Priority 3 timer currently running -> keep FAN active
            return (None, f"[P3] AC Fan-only circulation active ({avg_temp:.1f}°C, {avg_humid:.1f}%)")
        else:
            # Neither P1, P2, nor P3 active -> ensure AC is OFF
            if cur_power or not cur_verified:
                if cur_mode == "cool":
                    reason = f"[P1] Temp {avg_temp:.1f}°C reached <= {cool_low:.1f}°C -> IR AC OFF"
                elif cur_mode == "dry":
                    reason = f"[P2] Humidity {avg_humid:.1f}% reached <= {dry_low:.1f}% -> IR AC OFF"
                else:
                    reason = f"Conditions normal ({avg_temp:.1f}°C, {avg_humid:.1f}%) -> IR AC OFF"
                desired = {"power": False, "mode": "off", "temp": cool_target, "fan": fan_speed, "priority": 0}
            else:
                return (None, f"AC OFF (Temp {avg_temp:.1f}°C <= {cool_high:.1f}°C, Humid {avg_humid:.1f}% <= {dry_high:.1f}%)")

    # Skip transmission if already verified in identical target state
    if cur_verified and desired["power"] == cur_power and desired["mode"] == cur_mode:
        if not desired["power"]:
            return (None, "AC already verified OFF")
        if desired["temp"] == cur_temp and desired["fan"] == cur_fan:
            return (None, f"AC already verified in {desired['mode'].upper()} {desired['temp']}°C ({desired['fan']})")

    return (desired, reason)


async def evaluate_automation_rules() -> Dict[str, Any]:
    """
    Main entry point for evaluating automated Tapo smart plug & ESP32 IR AC rules.
    """
    settings = get_automation_settings()
    now_iso = datetime.now().isoformat()

    if not settings.get("enabled", True):
        return {
            "enabled": False,
            "window_size": settings.get("window_size", 30),
            "available_readings": 0,
            "avg_temperature": None,
            "avg_humidity": None,
            "actions_taken": [],
            "message": "Automation is globally disabled in configuration.",
            "timestamp": now_iso
        }

    if _EVALUATION_LOCK.locked():
        return {
            "enabled": True,
            "window_size": settings.get("window_size", 30),
            "available_readings": 0,
            "avg_temperature": None,
            "avg_humidity": None,
            "actions_taken": [],
            "message": "Automation evaluation already in progress. Skipping duplicate tick.",
            "timestamp": now_iso
        }

    async with _EVALUATION_LOCK:
        window_size = settings.get("window_size", 30)
        raw_readings = await get_recent_readings_for_automation(limit=window_size)

        valid_readings = [
            r for r in raw_readings
            if r.get("temperature") is not None
            and r.get("humidity") is not None
            and -40.0 <= r["temperature"] <= 80.0
            and 0.0 <= r["humidity"] <= 100.0
        ]

        valid_count = len(valid_readings)

        if valid_count < window_size:
            msg = (
                f"Insufficient sensor data: {valid_count}/{window_size} valid readings available. "
                f"Automation held for safety until {window_size} readings are accumulated."
            )
            return {
                "enabled": True,
                "window_size": window_size,
                "available_readings": valid_count,
                "avg_temperature": None,
                "avg_humidity": None,
                "actions_taken": [],
                "message": msg,
                "timestamp": now_iso
            }

        avg_temp = round(sum(r["temperature"] for r in valid_readings) / valid_count, 2)
        avg_humid = round(sum(r["humidity"] for r in valid_readings) / valid_count, 2)

        registry = get_device_registry()
        actions_taken = []

        plug_states = {}
        for plug_name in registry.keys():
            record = await get_plug_state_record(plug_name)
            plug_states[plug_name] = record["current_state"] if record else "UNKNOWN"

        ac_ir_state = await get_ac_ir_state()

        # ─── 1. Evaluate Humidifier Rule (Tapo Plug) ───
        humidifier_action = None
        humidifier_reason = ""
        if "humidifier" in registry:
            humidifier_action, humidifier_reason = evaluate_humidifier_rule(
                avg_humid=avg_humid,
                current_state=plug_states.get("humidifier", "UNKNOWN"),
                settings=settings
            )

        # ─── 2. Evaluate Space Heater Rule (Tapo Plug) ───
        heater_action = None
        heater_reason = ""
        if "heater" in registry:
            heater_action, heater_reason = evaluate_heater_rule(
                avg_temp=avg_temp,
                current_state=plug_states.get("heater", "UNKNOWN"),
                settings=settings
            )

        # ─── 3. Evaluate AC IR Rule (ESP32 GPIO 14: P1 Cool / P2 Dry / P3 Fan) ───
        ac_desired, ac_reason = evaluate_ac_ir_rule(
            avg_temp=avg_temp,
            avg_humid=avg_humid,
            ac_ir_state=ac_ir_state,
            settings=settings,
            ac_fan_cycle_active=scheduler.ac_fan_active,
        )

        # ─── Safety Interlock: Mutual Exclusion between AC (IR) and Space Heater ───
        ac_wants_on = bool(ac_desired and ac_desired["power"]) or (ac_desired is None and bool(ac_ir_state.get("power")))
        heater_will_be_on = (heater_action == "ON") or (heater_action is None and plug_states.get("heater") == "ON")

        if ac_wants_on and heater_will_be_on:
            if avg_temp > settings.get("ac_temp_high", 26.0):
                # Extreme heat -> AC P1 COOL prioritized, shut off Heater
                heater_action = "OFF"
                heater_reason = "Safety interlock: AC P1 cooling prioritized over Heater"
            else:
                # Cold / Heating latched -> Heater prioritized, keep AC OFF
                if bool(ac_ir_state.get("power")):
                    ac_desired = {
                        "power": False,
                        "mode": "off",
                        "temp": 20,
                        "fan": "high",
                        "priority": 0,
                    }
                    ac_reason = "Safety interlock: Shutting off AC while Space Heater is active"
                else:
                    ac_desired = None
                    ac_reason = "Safety interlock: Holding AC OFF while Space Heater is active"

        # If turning Heater ON while AC is ON, shut AC OFF first
        if heater_action == "ON" and bool(ac_ir_state.get("power")):
            scheduler.cancel_ac_fan_for_preemption()
            ac_off_res = await send_ac_ir_command(
                power=False,
                mode="off",
                temp=20,
                fan="high",
                priority=0,
                trigger_source="automation",
                reason="Safety interlock: Shutting off AC before starting Heater",
                temperature=avg_temp,
                humidity=avg_humid,
                sensor_readings_count=valid_count,
            )
            actions_taken.append({
                "plug": "ac",
                "action": "OFF",
                "reason": "Safety interlock: AC OFF before Heater",
                "success": ac_off_res.get("success", False),
                "message": ac_off_res.get("message", "")
            })
            ac_desired = None

        # If AC P1 COOL wants ON while Heater is ON, shut Heater OFF first
        if ac_desired and ac_desired["power"] and plug_states.get("heater") == "ON":
            h_res = await control_plug(
                plug_name="heater",
                action="OFF",
                trigger_source="automation",
                reason="Safety interlock: Shutting off Heater before starting AC",
                temperature=avg_temp,
                humidity=avg_humid,
                sensor_readings_count=valid_count,
            )
            plug_states["heater"] = "OFF"
            actions_taken.append({
                "plug": "heater",
                "action": "OFF",
                "reason": "Safety interlock: Heater OFF before AC",
                "success": h_res.get("success", False),
                "message": h_res.get("message", "")
            })

        # ─── Execute Tapo Plug Decisions (Humidifier & Heater) ───
        for plug_name, action, reason in [
            ("humidifier", humidifier_action, humidifier_reason),
            ("heater", heater_action, heater_reason),
        ]:
            if plug_name not in registry or action is None:
                continue

            current_s = plug_states.get(plug_name, "UNKNOWN")
            if current_s != action or current_s == "UNKNOWN":
                result = await control_plug(
                    plug_name=plug_name,
                    action=action,
                    trigger_source="automation",
                    reason=reason,
                    temperature=avg_temp,
                    humidity=avg_humid,
                    sensor_readings_count=valid_count,
                )
                actions_taken.append({
                    "plug": plug_name,
                    "action": action,
                    "reason": reason,
                    "success": result.get("success", False),
                    "message": result.get("message", "")
                })

        # ─── Execute AC IR Decision ───
        if ac_desired is not None:
            # If P1 or P2 is taking over from an active P3 Fan cycle, cancel P3 timer cleanly
            if scheduler.ac_fan_active and ac_desired["priority"] in (1, 2):
                scheduler.cancel_ac_fan_for_preemption()

            ac_res = await send_ac_ir_command(
                power=ac_desired["power"],
                mode=ac_desired["mode"],
                temp=ac_desired["temp"],
                fan=ac_desired["fan"],
                priority=ac_desired["priority"],
                trigger_source="automation",
                reason=ac_reason,
                temperature=avg_temp,
                humidity=avg_humid,
                sensor_readings_count=valid_count,
            )
            actions_taken.append({
                "plug": "ac",
                "action": "ON" if ac_desired["power"] else "OFF",
                "ir_mode": ac_desired["mode"].upper(),
                "reason": ac_reason,
                "success": ac_res.get("success", False),
                "message": ac_res.get("message", "")
            })

        # ─── 4. Evaluate Tapo Exhaust Fan Humidity Trigger (> 96% -> ON for 3 mins) ───
        fan_humid_threshold = settings.get("fan_humid_trigger_threshold", 96.0)
        fan_duration = settings.get("fan_humidity_trigger_duration_mins", 3.0)

        if "fan" in registry and avg_humid > fan_humid_threshold:
            triggered = scheduler.trigger_fan_humidity_cycle(
                duration_mins=fan_duration,
                reason=f"High humidity ({avg_humid:.1f}% > {fan_humid_threshold:.1f}% threshold) - {fan_duration:.0f}m exhaust"
            )
            if triggered:
                actions_taken.append({
                    "plug": "fan",
                    "action": "ON",
                    "reason": f"High humidity ({avg_humid:.1f}% > {fan_humid_threshold:.1f}%) - Timer {fan_duration:.0f}m",
                    "success": True,
                    "message": f"Fan turned ON for {fan_duration:.0f} minutes"
                })

        summary_msg = (
            f"Evaluated {valid_count} readings (avg temp: {avg_temp:.1f}°C, avg humid: {avg_humid:.1f}%). "
            f"Actions executed: {len(actions_taken)}."
        )

        return {
            "enabled": True,
            "window_size": window_size,
            "available_readings": valid_count,
            "avg_temperature": avg_temp,
            "avg_humidity": avg_humid,
            "actions_taken": actions_taken,
            "message": summary_msg,
            "timestamp": now_iso
        }
