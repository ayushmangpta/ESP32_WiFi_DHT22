"""
IR Air Conditioner Service (Galanz GZ-1002B-E3 via ESP32 GPIO 14).

Manages the command queue, ESP32 polling & acknowledgement handshake,
persistent SQLite AC state tracking, and integration with smart_plug_state /
smart_plug_history so dashboard charts and logs track every IR transition.
"""

import asyncio
from datetime import datetime
from typing import Optional, Dict, Any

from config import get_device
from database import (
    get_ac_ir_state,
    update_ac_ir_state,
    touch_esp32_ir_heartbeat,
    enqueue_ac_ir_command,
    get_pending_ac_ir_command_record,
    get_ac_ir_command_by_id,
    mark_ac_ir_command_result,
    upsert_plug_state,
    get_plug_state_record,
    insert_plug_history,
    get_latest_reading,
)

VALID_AC_MODES = {"cool", "dry", "fan", "off"}

# Serialize AC IR transitions cleanly
_AC_IR_LOCK = asyncio.Lock()
_PENDING_EVENTS: Dict[int, asyncio.Event] = {}


def _build_action_label(power: bool, mode: str, temp: int, fan: str) -> str:
    """Format a concise human-readable action string for logs and UI."""
    if not power or mode.lower() == "off":
        return "OFF"
    m = mode.upper()
    if m == "FAN":
        return f"FAN ({fan.upper()})"
    return f"{m} {temp}°C ({fan.upper()})"


async def get_pending_command_for_esp32(touch_heartbeat: bool = True) -> Dict[str, Any]:
    """
    Return the latest pending IR command (if any) for the ESP32.
    Optionally updates the ESP32 IR heartbeat timestamp.
    """
    if touch_heartbeat:
        await touch_esp32_ir_heartbeat()

    cmd = await get_pending_ac_ir_command_record()
    if not cmd:
        return {"has_command": False}

    return {
        "has_command": True,
        "command_id": cmd["id"],
        "power": cmd["power"],
        "mode": cmd["mode"],
        "temp": cmd["target_temp"],
        "fan": cmd["fan_speed"],
    }


async def ack_ac_ir_command(
    command_id: int,
    success: bool = True,
    error_message: Optional[str] = None
) -> Dict[str, Any]:
    """Called by the ESP32 right after blasting the IR signal on GPIO 14."""
    await touch_esp32_ir_heartbeat()

    cmd = await get_ac_ir_command_by_id(command_id)
    if not cmd:
        return {"status": "not_found", "command_id": command_id}

    if cmd["status"] == "pending":
        new_status = "acked" if success else "failed"
        await mark_ac_ir_command_result(command_id, new_status, error_message)

    ev = _PENDING_EVENTS.get(command_id)
    if ev and not ev.is_set():
        ev.set()

    return {
        "status": "ok",
        "command_id": command_id,
        "acknowledged": True,
    }


async def send_ac_ir_command(
    power: bool,
    mode: str = "cool",
    temp: int = 20,
    fan: str = "high",
    priority: int = 0,
    trigger_source: str = "manual",
    reason: str = "",
    temperature: Optional[float] = None,
    humidity: Optional[float] = None,
    sensor_readings_count: Optional[int] = None,
    wait_ack_seconds: float = 6.0,
) -> Dict[str, Any]:
    """
    Queue an IR command for the ESP32 (Galanz GZ-1002B-E3 on GPIO 14),
    wait briefly for ESP32 execution confirmation, update SQLite state,
    and write an audit record to smart_plug_history.
    """
    mode_clean = (mode or "off").lower().strip()
    if mode_clean not in VALID_AC_MODES:
        return {
            "plug": "ac",
            "requested_action": mode_clean.upper(),
            "success": False,
            "message": f"Invalid AC IR mode '{mode}'. Must be one of {sorted(VALID_AC_MODES)}.",
            "resulting_state": None,
            "is_verified": False,
        }

    if not power or mode_clean == "off":
        power = False
        mode_clean = "off"

    clamped_temp = max(16, min(31, int(temp)))
    fan_clean = (fan or "high").lower().strip()
    if fan_clean not in ("auto", "min", "low", "med", "high"):
        fan_clean = "high"

    desired_state_str = "ON" if power else "OFF"
    action_label = _build_action_label(power, mode_clean, clamped_temp, fan_clean)

    async with _AC_IR_LOCK:
        cur_ir = await get_ac_ir_state()
        prev_plug = await get_plug_state_record("ac")
        previous_state = prev_plug["current_state"] if prev_plug else ("ON" if cur_ir["power"] else "OFF")

        # Skip redundant IR transmission for automation if already in identical verified state
        if (
            trigger_source == "automation"
            and cur_ir.get("is_verified")
            and cur_ir["power"] == power
            and cur_ir["mode"].lower() == mode_clean
            and (not power or mode_clean == "fan" or cur_ir["target_temp"] == clamped_temp)
            and cur_ir["fan_speed"].lower() == fan_clean
        ):
            return {
                "plug": "ac",
                "requested_action": desired_state_str,
                "ir_mode": mode_clean.upper(),
                "target_temp": clamped_temp,
                "fan_speed": fan_clean,
                "success": True,
                "message": f"AC is already in state {action_label}.",
                "resulting_state": desired_state_str,
                "is_verified": True,
            }

        # Populate sensor context if not supplied
        if temperature is None or humidity is None:
            try:
                latest = await get_latest_reading()
                if latest:
                    if temperature is None:
                        temperature = latest.get("temperature")
                    if humidity is None:
                        humidity = latest.get("humidity")
            except Exception:
                pass

        # Enqueue IR command for ESP32
        command_id = await enqueue_ac_ir_command(
            power=power,
            mode=mode_clean,
            target_temp=clamped_temp,
            fan_speed=fan_clean,
            priority=priority,
            trigger_source=trigger_source,
            reason=reason or f"{trigger_source.capitalize()} IR request: {action_label}",
            temperature=temperature,
            humidity=humidity,
            sensor_readings_count=sensor_readings_count,
        )

        ev = asyncio.Event()
        _PENDING_EVENTS[command_id] = ev

        print(f"  📡 [AC IR Queued #{command_id}] {action_label} [{trigger_source}] - Waiting for ESP32 GPIO 14...")

        try:
            await asyncio.wait_for(ev.wait(), timeout=wait_ack_seconds)
        except asyncio.TimeoutError:
            pass
        finally:
            _PENDING_EVENTS.pop(command_id, None)

        cmd_record = await get_ac_ir_command_by_id(command_id)
        now_iso = datetime.now().isoformat()

        if cmd_record and cmd_record["status"] == "acked":
            success = True
            resulting_state = desired_state_str
            is_verified = True
            err_msg = None
            action_result = f"IR: {action_label}"
            succ_check = now_iso
            msg = f"AC IR sent ({action_label}) via ESP32 GPIO 14."

            # Track consecutive OFF baseline: set ac_off_since when entering OFF from ON (or if unset)
            was_on = bool(cur_ir.get("power"))
            off_since = None if power else (now_iso if was_on or not cur_ir.get("ac_off_since") else cur_ir.get("ac_off_since"))

            await update_ac_ir_state(
                power=power,
                mode=mode_clean.upper(),
                target_temp=clamped_temp if power else cur_ir.get("target_temp", 20),
                fan_speed=fan_clean,
                active_priority=priority if power else 0,
                ac_off_since=off_since,
                keep_off_since=(not power and not was_on and bool(cur_ir.get("ac_off_since"))),
                last_ir_sent_at=now_iso,
                is_verified=True,
                reason=reason or action_label,
            )

            print(f"  ❄️ [AC IR Sent #{command_id}] {action_label} -> Verified OK")
        else:
            success = False
            resulting_state = previous_state
            is_verified = False
            if cmd_record and cmd_record.get("error_message"):
                err_msg = cmd_record["error_message"]
            else:
                err_msg = f"ESP32 IR transmitter did not acknowledge within {wait_ack_seconds:.0f}s (check ESP32 Wi-Fi/power)."
                await mark_ac_ir_command_result(command_id, "failed", err_msg)

            action_result = "IR FAILED"
            succ_check = prev_plug.get("last_successful_check") if prev_plug else None
            msg = f"AC IR command ({action_label}) failed: {err_msg}"
            print(f"  ❌ [AC IR Error #{command_id}] {err_msg}")

        # Keep smart_plug_state and smart_plug_history updated for dashboard & charts
        await upsert_plug_state(
            plug_name="ac",
            current_state=resulting_state,
            is_verified=is_verified,
            last_successful_check=succ_check,
            last_attempted_action=action_label,
            last_action_result=action_result,
        )

        await insert_plug_history(
            plug_name="ac",
            plug_ip="ESP32 GPIO 14 (IR)",
            requested_action=desired_state_str,
            previous_state=previous_state,
            resulting_state=resulting_state if success else None,
            success=success,
            trigger_source=trigger_source,
            temperature=temperature,
            humidity=humidity,
            sensor_readings_count=sensor_readings_count,
            reason=reason or f"{trigger_source.capitalize()} IR: {action_label}",
            error_message=err_msg,
        )

        return {
            "plug": "ac",
            "requested_action": desired_state_str,
            "ir_mode": mode_clean.upper(),
            "target_temp": clamped_temp,
            "fan_speed": fan_clean,
            "command_id": command_id,
            "success": success,
            "message": msg,
            "resulting_state": resulting_state,
            "is_verified": is_verified,
        }


async def control_ac_via_plug_api(
    action: str,
    trigger_source: str = "manual",
    reason: str = "",
    temperature: Optional[float] = None,
    humidity: Optional[float] = None,
    sensor_readings_count: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Bridge for generic /api/plugs/ac/on and /api/plugs/ac/off calls.
    ON -> Cool 20°C (High fan); OFF -> IR Power OFF.
    """
    from config import get_automation_settings
    settings = get_automation_settings()
    act = action.upper().strip()

    if act == "ON":
        cool_temp = int(settings.get("ac_cool_target_temp", 20))
        return await send_ac_ir_command(
            power=True,
            mode="cool",
            temp=cool_temp,
            fan="high",
            priority=1 if trigger_source == "automation" else 0,
            trigger_source=trigger_source,
            reason=reason or f"AC Cool {cool_temp}°C (High Fan)",
            temperature=temperature,
            humidity=humidity,
            sensor_readings_count=sensor_readings_count,
        )
    else:
        return await send_ac_ir_command(
            power=False,
            mode="off",
            temp=20,
            fan="high",
            priority=0,
            trigger_source=trigger_source,
            reason=reason or "AC IR Power OFF",
            temperature=temperature,
            humidity=humidity,
            sensor_readings_count=sensor_readings_count,
        )


async def get_ac_ir_full_status() -> Dict[str, Any]:
    """Return comprehensive IR AC state, ESP32 heartbeat status, and off-time metrics."""
    ir_state = await get_ac_ir_state()
    plug_rec = await get_plug_state_record("ac")
    dev = get_device("ac")

    now = datetime.now()
    esp32_online = False
    if ir_state.get("last_esp32_seen_at"):
        try:
            seen_dt = datetime.fromisoformat(ir_state["last_esp32_seen_at"])
            esp32_online = (now - seen_dt).total_seconds() <= 15.0
        except Exception:
            pass

    off_duration_seconds = None
    if not ir_state["power"] and ir_state.get("ac_off_since"):
        try:
            off_dt = datetime.fromisoformat(ir_state["ac_off_since"])
            off_duration_seconds = max(0, int((now - off_dt).total_seconds()))
        except Exception:
            pass

    return {
        "plug_name": "ac",
        "display_name": dev.display_name if dev else "Air Conditioner (IR)",
        "ip": "ESP32 GPIO 14 (IR)",
        "control_type": "ir",
        "current_state": "ON" if ir_state["power"] else "OFF",
        "power": ir_state["power"],
        "mode": ir_state["mode"],
        "target_temp": ir_state["target_temp"],
        "fan_speed": ir_state["fan_speed"],
        "active_priority": ir_state["active_priority"],
        "ac_off_since": ir_state["ac_off_since"],
        "off_duration_seconds": off_duration_seconds,
        "last_ir_sent_at": ir_state["last_ir_sent_at"],
        "last_esp32_seen_at": ir_state["last_esp32_seen_at"],
        "esp32_online": esp32_online,
        "is_verified": ir_state["is_verified"],
        "last_successful_check": ir_state["last_ir_sent_at"],
        "last_attempted_action": plug_rec["last_attempted_action"] if plug_rec else None,
        "last_action_result": plug_rec["last_action_result"] if plug_rec else None,
        "reason": ir_state["reason"],
        "icon": dev.icon if dev else "❄️",
        "role_description": dev.role_description if dev else "IR Blaster (Galanz GZ-1002B-E3)",
        "updated_at": ir_state["updated_at"],
    }
