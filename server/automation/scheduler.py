"""
Background Scheduler for Timed and Periodic Smart Plug & IR AC Automation.

Handles:
  1. Water Sprinkler (Tapo): Scheduled for 5 mins ON once every 2 hours.
  2. Fan (Tapo - Scheduled): Scheduled for 5 mins ON once every 4 hours.
  3. Fan (Tapo - Humidity Trigger): Timed 3 mins ON when humidity exceeds threshold (> 96%).
  4. AC Priority 3 (IR GPIO 14 - Galanz GZ-1002B-E3):
     If AC is OFF consecutively for 4 hours (tweakable), turn ON AC in FAN-only mode
     (Fan High) for 15 mins (tweakable), then turn AC OFF.

Features:
  - Non-blocking async loop integrated with FastAPI lifespan.
  - Dynamically reads thresholds and intervals from SQLite settings so UI tweaks apply immediately.
  - Clean preemption support if Priority 1 (Cool) or Priority 2 (Dry) triggers during P3 Fan cycle.
  - Exposes real-time status (next run time, remaining duration, active timers).
"""

import asyncio
from datetime import datetime, timedelta
from typing import Optional, Dict, Any

from config import get_automation_settings
from database import (
    get_ac_ir_state,
    update_ac_ir_state,
    get_plug_state_record,
    get_recent_readings_for_automation,
)
from services.smart_plug_service import control_plug
from services.ir_ac_service import send_ac_ir_command


class AutomationScheduler:
    """Async background scheduler managing periodic and timed smart plug & IR AC actions."""

    def __init__(self):
        self._loop_task: Optional[asyncio.Task] = None
        self._running: bool = False

        # Schedule tracking (timestamps)
        self.last_sprinkler_run: Optional[datetime] = None
        self.last_fan_schedule_run: Optional[datetime] = None

        # Active timed operation states (Sprinkler)
        self.sprinkler_active: bool = False
        self.sprinkler_timer_expires_at: Optional[datetime] = None
        self.sprinkler_reason: str = ""
        self._sprinkler_task: Optional[asyncio.Task] = None

        # Active timed operation states (Tapo Exhaust Fan)
        self.fan_active: bool = False
        self.fan_timer_expires_at: Optional[datetime] = None
        self.fan_reason: str = ""
        self.fan_source: Optional[str] = None  # "scheduled" or "humidity"
        self._fan_task: Optional[asyncio.Task] = None

        # Active timed operation states (AC IR Priority 3: 4h consecutive OFF -> 15m Fan)
        self.ac_fan_active: bool = False
        self.ac_fan_timer_expires_at: Optional[datetime] = None
        self.ac_fan_reason: str = ""
        self._ac_fan_task: Optional[asyncio.Task] = None
        self._ac_fan_preempted: bool = False

    async def start(self):
        """Start the background scheduler loop."""
        if self._running:
            return

        self._running = True
        now = datetime.now()

        if self.last_sprinkler_run is None:
            self.last_sprinkler_run = now
        if self.last_fan_schedule_run is None:
            self.last_fan_schedule_run = now

        # Ensure AC off baseline exists if AC is currently OFF
        try:
            ac_state = await get_ac_ir_state()
            if not ac_state["power"] and not ac_state.get("ac_off_since"):
                await update_ac_ir_state(
                    power=False,
                    mode=ac_state.get("mode", "OFF"),
                    target_temp=ac_state.get("target_temp", 20),
                    fan_speed=ac_state.get("fan_speed", "high"),
                    active_priority=0,
                    ac_off_since=now.isoformat(),
                    is_verified=ac_state.get("is_verified", False),
                    reason=ac_state.get("reason", "Scheduler baseline initialized"),
                )
        except Exception as e:
            print(f"  ⚠️ [Scheduler] AC baseline check warning: {e}")

        self._loop_task = asyncio.create_task(self._scheduler_loop())
        print("  ⏰ Background Automation Scheduler started.")

    async def stop(self):
        """Gracefully stop the background scheduler and active timer tasks."""
        self._running = False
        if self._loop_task:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None

        if self._sprinkler_task and not self._sprinkler_task.done():
            self._sprinkler_task.cancel()
        if self._fan_task and not self._fan_task.done():
            self._fan_task.cancel()
        if self._ac_fan_task and not self._ac_fan_task.done():
            self._ac_fan_preempted = True
            self._ac_fan_task.cancel()

        print("  ⏰ Background Automation Scheduler stopped.")

    async def _is_ac_higher_priority_demanded(self, settings: dict) -> bool:
        """
        Check if AC Priority 1 (Cool), Priority 2 (Dry), or Heater Safety Interlock
        currently prevents Priority 3 (Fan-only circulation) from starting.
        """
        heater_rec = await get_plug_state_record("heater")
        if heater_rec and heater_rec.get("current_state") == "ON":
            return True

        window_size = settings.get("window_size", 30)
        raw = await get_recent_readings_for_automation(limit=window_size)
        valid = [
            r for r in raw
            if r.get("temperature") is not None
            and r.get("humidity") is not None
            and -40.0 <= r["temperature"] <= 80.0
            and 0.0 <= r["humidity"] <= 100.0
        ]
        if len(valid) < window_size:
            return False

        avg_temp = sum(r["temperature"] for r in valid) / len(valid)
        avg_humid = sum(r["humidity"] for r in valid) / len(valid)

        if avg_temp > settings.get("ac_temp_high", 26.0):
            return True
        if avg_temp < settings.get("heater_temp_low", 22.0):
            return True
        if avg_humid > settings.get("ac_dry_humid_high", 92.0):
            return True
        return False

    async def _scheduler_loop(self):
        """Main periodic check loop running every 5 seconds."""
        await asyncio.sleep(5)

        while self._running:
            try:
                settings = get_automation_settings()
                if not settings.get("enabled", True):
                    await asyncio.sleep(5)
                    continue

                now = datetime.now()

                # ─── 1. Check Sprinkler Schedule (e.g. Every 2 hours) ───
                sprinkler_interval_hours = settings.get("sprinkler_schedule_interval_hours", 2.0)
                sprinkler_duration_mins = settings.get("sprinkler_schedule_duration_mins", 5.0)

                if self.last_sprinkler_run:
                    next_sprinkler_time = self.last_sprinkler_run + timedelta(hours=sprinkler_interval_hours)
                    if now >= next_sprinkler_time and not self.sprinkler_active:
                        print(f"  ⏰ [Scheduler] Triggering scheduled Sprinkler cycle ({sprinkler_duration_mins}m every {sprinkler_interval_hours}h)")
                        self.trigger_sprinkler_cycle(
                            duration_mins=sprinkler_duration_mins,
                            reason=f"Scheduled irrigation cycle ({sprinkler_duration_mins:.0f}m every {sprinkler_interval_hours:.0f}h)"
                        )

                # ─── 2. Check Tapo Fan Periodic Schedule (e.g. Every 4 hours) ───
                fan_interval_hours = settings.get("fan_schedule_interval_hours", 4.0)
                fan_duration_mins = settings.get("fan_schedule_duration_mins", 5.0)

                if self.last_fan_schedule_run:
                    next_fan_time = self.last_fan_schedule_run + timedelta(hours=fan_interval_hours)
                    if now >= next_fan_time and not self.fan_active:
                        print(f"  ⏰ [Scheduler] Triggering scheduled Fan ventilation cycle ({fan_duration_mins}m every {fan_interval_hours}h)")
                        self.trigger_fan_cycle(
                            duration_mins=fan_duration_mins,
                            reason=f"Scheduled ventilation cycle ({fan_duration_mins:.0f}m every {fan_interval_hours:.0f}h)",
                            source="scheduled"
                        )

                # ─── 3. Check AC Priority 3 (Consecutive OFF -> 15m Fan Only) ───
                ac_off_hours = settings.get("ac_fan_off_interval_hours", 4.0)
                ac_fan_mins = settings.get("ac_fan_duration_mins", 15.0)
                ac_state = await get_ac_ir_state()

                if not ac_state["power"] and not self.ac_fan_active:
                    off_since_str = ac_state.get("ac_off_since")
                    if not off_since_str:
                        await update_ac_ir_state(
                            power=False,
                            mode="OFF",
                            target_temp=ac_state.get("target_temp", 20),
                            fan_speed=ac_state.get("fan_speed", "high"),
                            active_priority=0,
                            ac_off_since=now.isoformat(),
                            is_verified=ac_state.get("is_verified", False),
                            reason=ac_state.get("reason", "OFF baseline set"),
                        )
                    else:
                        try:
                            off_dt = datetime.fromisoformat(off_since_str)
                            if now >= off_dt + timedelta(hours=ac_off_hours):
                                blocked = await self._is_ac_higher_priority_demanded(settings)
                                if not blocked:
                                    print(f"  ⏰ [Scheduler] AC Priority 3: Off for {ac_off_hours}h -> IR Fan-only for {ac_fan_mins}m")
                                    self.trigger_ac_fan_cycle(
                                        duration_mins=ac_fan_mins,
                                        reason=f"[P3] AC off {ac_off_hours:g}h consecutively -> IR Fan-only (High) for {ac_fan_mins:g}m"
                                    )
                        except Exception as parse_err:
                            print(f"  ⚠️ [Scheduler] Invalid ac_off_since '{off_since_str}': {parse_err}")

            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"  ❌ [Scheduler Loop Error]: {e}")

            await asyncio.sleep(5)

    # ─── Sprinkler Control ─────────────────────────────────────

    def trigger_sprinkler_cycle(self, duration_mins: float, reason: str = "Scheduled irrigation") -> bool:
        """Trigger sprinkler ON for specified minutes, then auto-OFF."""
        if self.sprinkler_active and self._sprinkler_task and not self._sprinkler_task.done():
            new_expiry = datetime.now() + timedelta(minutes=duration_mins)
            if self.sprinkler_timer_expires_at and new_expiry > self.sprinkler_timer_expires_at:
                self.sprinkler_timer_expires_at = new_expiry
                self.sprinkler_reason = reason
            return False

        self.last_sprinkler_run = datetime.now()
        self._sprinkler_task = asyncio.create_task(self._run_sprinkler_task(duration_mins, reason))
        return True

    async def _run_sprinkler_task(self, duration_mins: float, reason: str):
        """Asynchronously turn sprinkler ON, sleep duration, then turn OFF."""
        self.sprinkler_active = True
        self.sprinkler_timer_expires_at = datetime.now() + timedelta(minutes=duration_mins)
        self.sprinkler_reason = reason

        try:
            await control_plug(
                plug_name="sprinkler",
                action="ON",
                trigger_source="automation",
                reason=reason
            )

            while datetime.now() < self.sprinkler_timer_expires_at:
                remaining = (self.sprinkler_timer_expires_at - datetime.now()).total_seconds()
                await asyncio.sleep(min(remaining, 5.0))

        except asyncio.CancelledError:
            pass
        finally:
            self.sprinkler_active = False
            self.sprinkler_timer_expires_at = None
            try:
                await control_plug(
                    plug_name="sprinkler",
                    action="OFF",
                    trigger_source="automation",
                    reason=f"Timer elapsed ({reason})"
                )
            except Exception as e:
                print(f"  ❌ [Scheduler] Error turning off sprinkler: {e}")

    # ─── Tapo Fan Control (Scheduled or Humidity-Triggered) ─────

    def trigger_fan_humidity_cycle(self, duration_mins: float, reason: str) -> bool:
        """Trigger Tapo fan ON for specified minutes due to high humidity."""
        return self.trigger_fan_cycle(duration_mins=duration_mins, reason=reason, source="humidity")

    def trigger_fan_cycle(self, duration_mins: float, reason: str, source: str = "scheduled") -> bool:
        """Trigger Tapo fan ON for specified minutes, then auto-OFF."""
        now = datetime.now()
        new_expiry = now + timedelta(minutes=duration_mins)

        if source == "scheduled":
            self.last_fan_schedule_run = now

        if self.fan_active and self._fan_task and not self._fan_task.done():
            if self.fan_timer_expires_at and new_expiry > self.fan_timer_expires_at:
                self.fan_timer_expires_at = new_expiry
                self.fan_reason = reason
                self.fan_source = source
            return False

        self._fan_task = asyncio.create_task(self._run_fan_task(duration_mins, reason, source))
        return True

    async def _run_fan_task(self, duration_mins: float, reason: str, source: str):
        """Asynchronously turn Tapo fan ON, sleep duration, then turn OFF."""
        self.fan_active = True
        self.fan_timer_expires_at = datetime.now() + timedelta(minutes=duration_mins)
        self.fan_reason = reason
        self.fan_source = source

        try:
            await control_plug(
                plug_name="fan",
                action="ON",
                trigger_source="automation",
                reason=reason
            )

            while datetime.now() < self.fan_timer_expires_at:
                remaining = (self.fan_timer_expires_at - datetime.now()).total_seconds()
                await asyncio.sleep(min(remaining, 5.0))

        except asyncio.CancelledError:
            pass
        finally:
            self.fan_active = False
            self.fan_timer_expires_at = None
            self.fan_source = None
            try:
                await control_plug(
                    plug_name="fan",
                    action="OFF",
                    trigger_source="automation",
                    reason=f"Timer elapsed ({reason})"
                )
            except Exception as e:
                print(f"  ❌ [Scheduler] Error turning off fan: {e}")

    # ─── AC Priority 3 IR Fan-Only Circulation Control ─────────

    def trigger_ac_fan_cycle(self, duration_mins: float, reason: str = "[P3] AC Fan-only circulation") -> bool:
        """Trigger AC IR Fan-only mode (High fan) for specified minutes, then IR OFF."""
        if self.ac_fan_active and self._ac_fan_task and not self._ac_fan_task.done():
            new_expiry = datetime.now() + timedelta(minutes=duration_mins)
            if self.ac_fan_timer_expires_at and new_expiry > self.ac_fan_timer_expires_at:
                self.ac_fan_timer_expires_at = new_expiry
                self.ac_fan_reason = reason
            return False

        self._ac_fan_preempted = False
        self._ac_fan_task = asyncio.create_task(self._run_ac_fan_task(duration_mins, reason))
        return True

    def cancel_ac_fan_for_preemption(self) -> None:
        """Cancel active P3 AC Fan cycle cleanly without sending OFF (P1/P2/Heater took over)."""
        if self.ac_fan_active or (self._ac_fan_task and not self._ac_fan_task.done()):
            self._ac_fan_preempted = True
            self.ac_fan_active = False
            self.ac_fan_timer_expires_at = None
            self.ac_fan_reason = ""
            if self._ac_fan_task and not self._ac_fan_task.done():
                self._ac_fan_task.cancel()

    async def _run_ac_fan_task(self, duration_mins: float, reason: str):
        """Send IR Fan-only ON command, wait duration_mins, then send IR OFF if not preempted."""
        self.ac_fan_active = True
        self.ac_fan_timer_expires_at = datetime.now() + timedelta(minutes=duration_mins)
        self.ac_fan_reason = reason

        try:
            settings = get_automation_settings()
            dry_temp = int(settings.get("ac_dry_target_temp", 25))
            res = await send_ac_ir_command(
                power=True,
                mode="fan",
                temp=dry_temp,
                fan="high",
                priority=3,
                trigger_source="automation",
                reason=reason,
            )

            if not res.get("success"):
                # Don't hold active state if ESP32 failed to transmit IR
                self._ac_fan_preempted = True
                return

            while datetime.now() < self.ac_fan_timer_expires_at:
                if self._ac_fan_preempted:
                    break
                remaining = (self.ac_fan_timer_expires_at - datetime.now()).total_seconds()
                await asyncio.sleep(min(remaining, 2.0))

        except asyncio.CancelledError:
            pass
        finally:
            was_preempted = self._ac_fan_preempted
            self.ac_fan_active = False
            self.ac_fan_timer_expires_at = None
            self.ac_fan_reason = ""

            if not was_preempted:
                try:
                    cur_ir = await get_ac_ir_state()
                    if cur_ir["power"] and cur_ir["mode"].upper() == "FAN":
                        await send_ac_ir_command(
                            power=False,
                            mode="off",
                            temp=20,
                            fan="high",
                            priority=0,
                            trigger_source="automation",
                            reason=f"[P3] Timer elapsed ({reason}) -> AC OFF",
                        )
                except Exception as e:
                    print(f"  ❌ [Scheduler] Error turning off AC Fan cycle: {e}")

    # ─── Status Reporting ──────────────────────────────────────

    async def get_status(self) -> Dict[str, Any]:
        """Return the current scheduler state for the UI and API."""
        now = datetime.now()
        settings = get_automation_settings()

        # Sprinkler calculations
        sprinkler_interval_hours = settings.get("sprinkler_schedule_interval_hours", 2.0)
        sprinkler_duration_mins = settings.get("sprinkler_schedule_duration_mins", 5.0)

        next_sprinkler = None
        sprinkler_countdown_seconds = None
        if self.last_sprinkler_run:
            next_dt = self.last_sprinkler_run + timedelta(hours=sprinkler_interval_hours)
            next_sprinkler = next_dt.isoformat()
            sprinkler_countdown_seconds = max(0, int((next_dt - now).total_seconds()))

        sprinkler_active_remaining = None
        if self.sprinkler_active and self.sprinkler_timer_expires_at:
            sprinkler_active_remaining = max(0, int((self.sprinkler_timer_expires_at - now).total_seconds()))

        # Tapo Fan calculations
        fan_interval_hours = settings.get("fan_schedule_interval_hours", 4.0)
        fan_duration_mins = settings.get("fan_schedule_duration_mins", 5.0)

        next_fan = None
        fan_countdown_seconds = None
        if self.last_fan_schedule_run:
            next_fan_dt = self.last_fan_schedule_run + timedelta(hours=fan_interval_hours)
            next_fan = next_fan_dt.isoformat()
            fan_countdown_seconds = max(0, int((next_fan_dt - now).total_seconds()))

        fan_active_remaining = None
        if self.fan_active and self.fan_timer_expires_at:
            fan_active_remaining = max(0, int((self.fan_timer_expires_at - now).total_seconds()))

        # AC Priority 3 Fan calculations
        ac_off_hours = settings.get("ac_fan_off_interval_hours", 4.0)
        ac_fan_mins = settings.get("ac_fan_duration_mins", 15.0)
        ac_state = await get_ac_ir_state()

        ac_off_duration_seconds = None
        ac_countdown_seconds = None
        if not ac_state["power"] and ac_state.get("ac_off_since"):
            try:
                off_dt = datetime.fromisoformat(ac_state["ac_off_since"])
                ac_off_duration_seconds = max(0, int((now - off_dt).total_seconds()))
                target_dt = off_dt + timedelta(hours=ac_off_hours)
                ac_countdown_seconds = max(0, int((target_dt - now).total_seconds()))
            except Exception:
                pass

        ac_fan_remaining = None
        if self.ac_fan_active and self.ac_fan_timer_expires_at:
            ac_fan_remaining = max(0, int((self.ac_fan_timer_expires_at - now).total_seconds()))

        return {
            "scheduler_running": self._running,
            "current_time": now.isoformat(),
            "sprinkler": {
                "active": self.sprinkler_active,
                "interval_hours": sprinkler_interval_hours,
                "duration_mins": sprinkler_duration_mins,
                "last_run": self.last_sprinkler_run.isoformat() if self.last_sprinkler_run else None,
                "next_run": next_sprinkler,
                "countdown_seconds": sprinkler_countdown_seconds,
                "active_remaining_seconds": sprinkler_active_remaining,
                "active_reason": self.sprinkler_reason if self.sprinkler_active else None
            },
            "fan": {
                "active": self.fan_active,
                "interval_hours": fan_interval_hours,
                "duration_mins": fan_duration_mins,
                "last_schedule_run": self.last_fan_schedule_run.isoformat() if self.last_fan_schedule_run else None,
                "next_schedule_run": next_fan,
                "schedule_countdown_seconds": fan_countdown_seconds,
                "active_remaining_seconds": fan_active_remaining,
                "active_source": self.fan_source,
                "active_reason": self.fan_reason if self.fan_active else None
            },
            "ac_fan": {
                "active": self.ac_fan_active,
                "ac_power": ac_state["power"],
                "ac_mode": ac_state["mode"],
                "off_interval_hours": ac_off_hours,
                "duration_mins": ac_fan_mins,
                "ac_off_since": ac_state.get("ac_off_since"),
                "off_duration_seconds": ac_off_duration_seconds,
                "countdown_seconds": ac_countdown_seconds,
                "active_remaining_seconds": ac_fan_remaining,
                "active_reason": self.ac_fan_reason if self.ac_fan_active else None,
            }
        }


# Global scheduler singleton
scheduler = AutomationScheduler()
