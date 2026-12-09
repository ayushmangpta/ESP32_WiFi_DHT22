"""
Pydantic models for request/response validation.
"""

from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any


class SensorReading(BaseModel):
    """
    Model for incoming sensor data from the ESP32.
    The ESP32 sends JSON like: {"temperature": 25.30, "humidity": 48.50}
    """
    temperature: float = Field(..., description="Temperature in Celsius", ge=-40, le=80)
    humidity: float = Field(..., description="Relative humidity percentage", ge=0, le=100)


class SensorReadingResponse(BaseModel):
    """Model for the API response after storing a reading."""
    id: int
    temperature: float
    humidity: float
    timestamp: str
    status: str = "ok"
    ir_command: Optional[Dict[str, Any]] = None


class LatestReadingResponse(BaseModel):
    """Model for the latest reading API endpoint."""
    id: Optional[int] = None
    temperature: Optional[float] = None
    humidity: Optional[float] = None
    timestamp: Optional[str] = None
    total_readings: int = 0
    status: str = "ok"


class ClearHistoryRequest(BaseModel):
    """Request model for clearing history."""
    clear_all: bool = False
    hours: Optional[float] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None


class ClearHistoryResponse(BaseModel):
    """Response model after clearing history."""
    status: str = "ok"
    deleted_count: int
    remaining_count: int
    message: str


# ─── Smart Plug Models ───

class PlugControlResponse(BaseModel):
    """Response model for POST /api/plugs/{plug_name}/on or off."""
    plug: str
    requested_action: str
    success: bool
    message: str
    resulting_state: Optional[str] = None
    is_verified: bool = False


class PlugStateInfo(BaseModel):
    """Model representing current status of a smart plug or IR device."""
    plug_name: str
    display_name: str
    ip: Optional[str] = None
    control_type: str = "tapo"
    current_state: str = "UNKNOWN"
    is_verified: bool = False
    last_successful_check: Optional[str] = None
    last_attempted_action: Optional[str] = None
    last_action_result: Optional[str] = None
    icon: str = "🔌"
    role_description: str = ""
    updated_at: Optional[str] = None


# ─── AC IR Control Models ───

class AcIrControlRequest(BaseModel):
    """Request model for manual/API IR control of the Galanz GZ-1002B-E3 AC."""
    power: bool = True
    mode: str = Field("cool", description="AC mode: 'cool', 'dry', 'fan', or 'off'")
    temp: int = Field(20, ge=16, le=31, description="Target temperature in Celsius (16-31)")
    fan: str = Field("high", description="Fan speed (default 'high')")
    reason: Optional[str] = None


class AcIrAckRequest(BaseModel):
    """Acknowledgement sent by ESP32 after transmitting IR command on GPIO 14."""
    command_id: int
    success: bool = True
    mode: Optional[str] = None
    temp: Optional[int] = None
    fan: Optional[str] = None
    error_message: Optional[str] = None


class AutomationStatusResponse(BaseModel):
    """Status report of recent automation evaluation."""
    enabled: bool
    window_size: int
    available_readings: int
    avg_temperature: Optional[float] = None
    avg_humidity: Optional[float] = None
    actions_taken: List[dict] = []
    message: str
    timestamp: str


# ─── Automation Settings & Scheduler Models ───

class AutomationSettingsUpdate(BaseModel):
    """Model for updating automation thresholds and schedules via API."""
    enabled: Optional[bool] = None
    window_size: Optional[int] = Field(None, ge=1, le=200)

    # Humidifier thresholds
    humidifier_humid_low: Optional[float] = Field(None, ge=0.0, le=100.0)
    humidifier_humid_high: Optional[float] = Field(None, ge=0.0, le=100.0)

    # AC IR thresholds & modes (P1 Cool, P2 Dry, P3 Off-time Fan)
    ac_temp_high: Optional[float] = Field(None, ge=-20.0, le=60.0)
    ac_temp_low: Optional[float] = Field(None, ge=-20.0, le=60.0)
    ac_cool_target_temp: Optional[int] = Field(None, ge=16, le=31)
    ac_dry_humid_high: Optional[float] = Field(None, ge=0.0, le=100.0)
    ac_dry_humid_low: Optional[float] = Field(None, ge=0.0, le=100.0)
    ac_dry_target_temp: Optional[int] = Field(None, ge=16, le=31)
    ac_fan_off_interval_hours: Optional[float] = Field(None, ge=0.1, le=168.0)
    ac_fan_duration_mins: Optional[float] = Field(None, ge=0.1, le=1440.0)
    ac_fan_speed: Optional[str] = None

    # Heater thresholds
    heater_temp_low: Optional[float] = Field(None, ge=-20.0, le=60.0)
    heater_temp_high: Optional[float] = Field(None, ge=-20.0, le=60.0)

    # Fan humidity trigger
    fan_humid_trigger_threshold: Optional[float] = Field(None, ge=0.0, le=100.0)
    fan_humidity_trigger_duration_mins: Optional[float] = Field(None, ge=0.1, le=1440.0)

    # Fan scheduled cycle
    fan_schedule_interval_hours: Optional[float] = Field(None, ge=0.1, le=168.0)
    fan_schedule_duration_mins: Optional[float] = Field(None, ge=0.1, le=1440.0)

    # Sprinkler scheduled cycle
    sprinkler_schedule_interval_hours: Optional[float] = Field(None, ge=0.1, le=168.0)
    sprinkler_schedule_duration_mins: Optional[float] = Field(None, ge=0.1, le=1440.0)
