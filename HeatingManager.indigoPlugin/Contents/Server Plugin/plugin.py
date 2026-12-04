#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Heating Manager - Indigo Plugin
===============================
Manages home heating systems for Indigo.

Currently supports:
  - Hot Water Tank: dual-fuel (gas + electric) hot water tank with two
    temperature sensors, scheduled fuel availability, boost mode, target/
    minimum temperature control, heat-up ETA estimation, presence-triggered
    heating, and fault detection with automatic fuel fallback.

Planned:
  - House Heating: central heating control.

Author: Durosity
License: MIT
"""

import indigo
import collections
import json
import re
import time
from datetime import datetime, timedelta

################################################################################
# Constants
################################################################################

LOG_NONE = 0
LOG_BASIC = 1
LOG_DETAILED = 2
LOG_DEBUG = 3

LOG_LEVEL_NAMES = {
    "none": LOG_NONE,
    "basic": LOG_BASIC,
    "detailed": LOG_DETAILED,
    "debug": LOG_DEBUG,
}

# Rolling buffer max age for heat rate samples (seconds)
SAMPLE_BUFFER_MAX_AGE = 1800  # 30 minutes
# Min samples in rolling window before we trust a rate
MIN_SAMPLES_FOR_RATE = 3
# Min seconds between samples
SAMPLE_INTERVAL = 60
# EMA smoothing factor for stored heat rates
EMA_ALPHA = 0.2
# Settle time after fuel change before recording samples (seconds)
FUEL_CHANGE_SETTLE_SECS = 60
# Draw event detection: temp drop in degrees over window
DRAW_EVENT_DROP = 2.0
DRAW_EVENT_WINDOW_SECS = 120
DRAW_EVENT_SUPPRESS_ETA_SECS = 300
# Fault must persist this many consecutive ticks to clear
FAULT_CLEAR_TICKS = 5
# Sensor disagreement must persist this many minutes to fault
SENSOR_DISAGREE_PERSIST_MINS = 10


################################################################################
# Plugin
################################################################################

class Plugin(indigo.PluginBase):

    def __init__(self, plugin_id, plugin_display_name, plugin_version, plugin_prefs):
        super().__init__(plugin_id, plugin_display_name, plugin_version, plugin_prefs)
        self.global_debug = plugin_prefs.get("globalDebug", False)
        # Per-device runtime state, keyed by dev.id
        self.tanks = {}
        self.zones = {}
        self.rooms = {}
        # Diagnostic window state - when set, forces verbose logging and snapshot lines
        self.diagnostic_window_until = None  # epoch seconds or None
        # Circular error buffer - last 50 errors with context
        self.error_buffer = collections.deque(maxlen=50)

    # ---------- lifecycle ----------

    def startup(self):
        self.logger.info("Heating Manager starting up")
        indigo.devices.subscribeToChanges()
        indigo.variables.subscribeToChanges()

    def shutdown(self):
        self.logger.info("Heating Manager shutting down")

    def closedPrefsConfigUi(self, values_dict, user_cancelled):
        if not user_cancelled:
            self.global_debug = values_dict.get("globalDebug", False)
            self.logger.info(f"Plugin debug logging {'enabled' if self.global_debug else 'disabled'}")

    # ---------- learned rates persistence ----------

    def _loadLearnedRates(self, dev_id):
        """Load learned heat rates for a device from pluginPrefs.

        Stored as a JSON string under key 'learnedRates_<dev_id>' so that
        per-device runtime data survives plugin restarts WITHOUT having to
        write to pluginProps (which triggers a device restart on every write).
        """
        key = f"learnedRates_{dev_id}"
        raw = self.pluginPrefs.get(key, "")
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except (ValueError, TypeError) as e:
            self.logger.error(f"Could not parse learnedRates for device {dev_id}: {e}")
            return {}

    def _saveLearnedRates(self, dev_id, learned):
        """Save learned heat rates for a device to pluginPrefs."""
        key = f"learnedRates_{dev_id}"
        try:
            self.pluginPrefs[key] = json.dumps(learned)
        except (ValueError, TypeError) as e:
            self.logger.error(f"Could not save learnedRates for device {dev_id}: {e}")

    # ---------- device lifecycle ----------

    def deviceStartComm(self, dev):
        if dev.deviceTypeId == "hotWaterTank":
            self._tankStartComm(dev)
        elif dev.deviceTypeId == "heatingZone":
            self._zoneStartComm(dev)
        elif dev.deviceTypeId == "roomClimate":
            self._roomStartComm(dev)
        else:
            self.logger.warning(f"Unknown device type: {dev.deviceTypeId} for {dev.name}")

    def deviceStopComm(self, dev):
        if dev.deviceTypeId == "hotWaterTank":
            self._tankStopComm(dev)
        elif dev.deviceTypeId == "heatingZone":
            self._zoneStopComm(dev)
        elif dev.deviceTypeId == "roomClimate":
            self._roomStopComm(dev)

    def _tankStartComm(self, dev):
        self.logger.info(f"Starting Hot Water Tank device: {dev.name}")
        # Load any previously-saved learned heat rates from pluginPrefs.
        # Stored as a JSON string keyed by device id so they survive plugin restarts
        # without needing to write to pluginProps (which triggers device restarts).
        learned = self._loadLearnedRates(dev.id)
        self.tanks[dev.id] = {
            "samples": [],  # list of (timestamp, avg_temp, fuel)
            "boost_ends_at": None,
            "boost_duration_secs": 0,
            "forced_fuel": None,
            "forced_fuel_ends_at": None,
            "fault_active": False,
            "fault_reason": "",
            "faulted_fuel": "",
            "fault_excluded_fuels": set(),
            "fault_consecutive_clear_ticks": 0,
            "fault_observation_started_at": None,
            "heat_started_at": None,
            "current_fuel": "none",
            "previous_fuel": "none",
            "previous_scheduled_fuel": "none",
            "fuel_changed_at": 0,
            "presence_active": False,
            "presence_started_at": None,
            "presence_target_reached": False,
            "below_min_triggered": False,
            "target_reached_triggered": False,
            "last_avg": None,
            "draw_event_until": 0,
            "sensor_value_history": {"top": [], "bottom": [], "feed": []},
            # Each entry: list of (timestamp, value)
            "last_temp_history": [],  # for draw event detection: (ts, avg)
            "stuck_on_triggered": False,
            "last_tick": 0,
            "device_was_on": dev.onState,
            "gas_on_since": None,  # for feed-sensor fault settle time
            "feed_at_gas_on": None,  # feed temp captured when gas turned on
            "feed_observation_started_at": None,  # when settle period elapsed and we started observing
            "feed_peak_during_call": None,  # highest feed temp seen during current gas-on
            "saving_session_was_active": False,  # edge detection for start/end triggers
            "learned": learned,  # {"heatRateGas": float, "heatRateGasSamples": int, ...}
            "learned_last_saved": 0,  # for periodic flush to pluginPrefs
            # Draw event detection
            "draw_active": False,
            "draw_event_until": 0,  # suspend fault checks while non-zero
            "draw_last_at": None,
            # Solar
            "solar_active": False,
            # Heat-loss rate learning (when no fuel on, no draw)
            "loss_samples_buffer": [],  # list of (timestamp, avg_temp)
            "loss_observation_started_at": None,
            # Legionella cycle tracking
            "legionella_cycle_start": None,  # timestamp when temp first hit threshold
            "legionella_in_progress": False,
            "legionella_last_at": learned.get("legionellaLastAt"),  # ISO string or None
            # Sleep state - pause one or both fuels for a period
            "sleep_source": None,  # "gas" / "electric" / "both" / None
            "sleep_until": None,  # epoch seconds or None
            "sleep_allow_fallback": False,  # if pausing one fuel, can the other take over?
        }
        # Make sure default states exist
        self._init_states(dev)
        # Set the initial on/off UI label
        self._update_on_off_ui(dev)

    def _tankStopComm(self, dev):
        self.logger.info(f"Stopping Hot Water Tank device: {dev.name}")
        # Save learned rates before tearing down
        if dev.id in self.tanks:
            try:
                self._saveLearnedRates(dev.id, self.tanks[dev.id].get("learned", {}))
            except Exception as e:
                self.logger.error(f"Error saving learned rates on stop: {e}")
        # Safety: turn off both relays when stopping
        try:
            self._apply_relays(dev, gas_on=False, electric_on=False, reason="device stopping")
        except Exception as e:
            self.logger.error(f"Error turning off relays on stop: {e}")
        if dev.id in self.tanks:
            del self.tanks[dev.id]

    def _zoneStartComm(self, dev):
        self.logger.info(f"Starting Heating Zone device: {dev.name}")
        self.zones[dev.id] = {
            "calling_trv_ids": set(),  # which TRVs were calling on last tick (for hysteresis + change detection)
            "heat_started_at": None,
            "heat_call_started_at": None,  # for feed fault settle
            "forced_state": None,  # "on" / "off" / None
            "forced_ends_at": None,
            "fault_active": False,
            "fault_reason": "",
            "fault_consecutive_clear_ticks": 0,
            "stuck_on_triggered": False,
            "sleep_until": None,  # epoch seconds or None
            "sleep_indefinite": False,
            "last_tick": 0,
        }
        self._initZoneStates(dev)
        self._update_zone_on_off_ui(dev)

    def _zoneStopComm(self, dev):
        self.logger.info(f"Stopping Heating Zone device: {dev.name}")
        try:
            self._applyZoneRelay(dev, on=False, reason="device stopping")
        except Exception as e:
            self.logger.error(f"Error turning off zone relay on stop: {e}")
        if dev.id in self.zones:
            del self.zones[dev.id]

    def _initZoneStates(self, dev):
        """Default states for a fresh zone device."""
        defaults = {
            "callingForHeatCount": 0,
            "totalTrvCount": 0,
            "activeTrvCount": 0,
            "callingTrvs": "",
            "coldestTrvName": "",
            "coldestTrvDelta": 0.0,
            "heatingActive": False,
            "heatingState": "disabled",
            "heatingReason": "Initialising",
            "lastHeatingStarted": "",
            "lastHeatingStopped": "",
            "feedTemp": 0.0,
            "faultActive": False,
            "faultReason": "",
            "forcedState": "",
            "forcedEndsAt": "",
            "statusDisplay": "Starting...",
        }
        updates = [{"key": k, "value": v} for k, v in defaults.items()]
        try:
            dev.updateStatesOnServer(updates)
        except Exception as e:
            self.logger.error(f"Error initialising zone states: {e}")

    def _init_states(self, dev):
        """Ensure all custom states have sensible defaults on first start."""
        updates = []
        defaults = {
            "topTemp": 0.0,
            "bottomTemp": 0.0,
            "averageTemp": 0.0,
            "feedTemp": 0.0,
            "feedHeatingDetected": False,
            "activeFuel": "none",
            "scheduledFuel": "none",
            "heatingState": "disabled",
            "heatingReason": "Initialising",
            "boostActive": False,
            "boostEndsAt": "",
            "boostRemainingSecs": 0,
            "estimatedMinsToTarget": -1,
            "estimatedTargetTime": "",
            "heatRateGasSamples": 0,
            "heatRateElectricSamples": 0,
            "heatRateBothSamples": 0,
            "faultActive": False,
            "faultReason": "",
            "faultedFuel": "",
            "drawEventDetected": False,
            "forcedFuel": "",
            "forcedFuelEndsAt": "",
            "presenceActive": False,
            "savingSessionActive": False,
            "savingSessionMode": "",
            "statusDisplay": "Starting...",
        }
        # Load learned rates from the runtime dict (populated by _tankStartComm
        # from pluginPrefs). Also migrate legacy values stored in ownerProps if
        # they exist, so users upgrading from earlier versions don't lose learning.
        t = self.tanks.get(dev.id, {})
        learned = t.get("learned", {})
        if not learned:
            # Migrate from old pluginProps storage if present
            owner = dev.ownerProps
            for k in ("heatRateGas", "heatRateElectric", "heatRateBoth"):
                v = owner.get(f"learned{k[0].upper()}{k[1:]}", None)
                if v is not None:
                    try:
                        learned[k] = float(v)
                    except (ValueError, TypeError):
                        pass
            for k in ("heatRateGasSamples", "heatRateElectricSamples", "heatRateBothSamples"):
                v = owner.get(f"learned{k[0].upper()}{k[1:]}", None)
                if v is not None:
                    try:
                        learned[k] = int(v)
                    except (ValueError, TypeError):
                        pass
            if learned:
                self.logger.info(f"[{dev.name}] Migrated learned rates from legacy storage: {learned}")
                t["learned"] = learned
                self._saveLearnedRates(dev.id, learned)
        defaults["heatRateGas"] = float(learned.get("heatRateGas", 0.0))
        defaults["heatRateElectric"] = float(learned.get("heatRateElectric", 0.0))
        defaults["heatRateBoth"] = float(learned.get("heatRateBoth", 0.0))
        defaults["heatRateGasSamples"] = int(learned.get("heatRateGasSamples", 0))
        defaults["heatRateElectricSamples"] = int(learned.get("heatRateElectricSamples", 0))
        defaults["heatRateBothSamples"] = int(learned.get("heatRateBothSamples", 0))

        for k, v in defaults.items():
            updates.append({"key": k, "value": v})
        try:
            dev.updateStatesOnServer(updates)
        except Exception as e:
            self.logger.error(f"Error initialising states: {e}")

    # ---------- ConfigUI validation ----------

    def validateDeviceConfigUi(self, values_dict, type_id, dev_id):
        if type_id == "heatingZone":
            return self._validateZoneConfigUi(values_dict, dev_id)
        if type_id == "roomClimate":
            return self._validateRoomConfigUi(values_dict, dev_id)
        # Default: hot water tank validation
        errors = indigo.Dict()

        # Sensors required
        if not values_dict.get("topSensorDevice"):
            errors["topSensorDevice"] = "Required"
        if not values_dict.get("bottomSensorDevice"):
            errors["bottomSensorDevice"] = "Required"
        if not values_dict.get("topSensorState"):
            errors["topSensorState"] = "Required"
        if not values_dict.get("bottomSensorState"):
            errors["bottomSensorState"] = "Required"

        # Weights must sum to 100
        try:
            wt = float(values_dict.get("avgWeightTop", "40"))
            wb = float(values_dict.get("avgWeightBottom", "60"))
            if abs((wt + wb) - 100.0) > 0.01:
                errors["avgWeightTop"] = "Top + Bottom weight must equal 100"
                errors["avgWeightBottom"] = "Top + Bottom weight must equal 100"
            if wt < 0 or wb < 0:
                errors["avgWeightTop"] = "Weights must be non-negative"
        except ValueError:
            errors["avgWeightTop"] = "Must be a number"

        # At least one fuel enabled
        gas_en = values_dict.get("gasEnabled", False)
        ele_en = values_dict.get("electricEnabled", False)
        if not gas_en and not ele_en:
            errors["gasEnabled"] = "At least one fuel must be enabled"
            errors["electricEnabled"] = "At least one fuel must be enabled"

        # If enabled, relay device required
        if gas_en and not values_dict.get("gasRelayDevice"):
            errors["gasRelayDevice"] = "Required when gas heating is enabled"
        if ele_en and not values_dict.get("electricRelayDevice"):
            errors["electricRelayDevice"] = "Required when electric heating is enabled"

        # Validate availability strings
        gas_windows = None
        ele_windows = None
        if gas_en:
            gas_str = values_dict.get("gasAvailability", "").strip()
            ok, parsed, msg = self._parse_availability(gas_str)
            if not ok:
                errors["gasAvailability"] = msg
            else:
                gas_windows = parsed
        if ele_en:
            ele_str = values_dict.get("electricAvailability", "").strip()
            ok, parsed, msg = self._parse_availability(ele_str)
            if not ok:
                errors["electricAvailability"] = msg
            else:
                ele_windows = parsed

        # Coverage check: union of enabled fuels must cover 0..1440 with no gap
        if not errors and (gas_windows is not None or ele_windows is not None):
            combined = []
            if gas_windows:
                combined.extend(gas_windows)
            if ele_windows:
                combined.extend(ele_windows)
            gap_msg = self._find_coverage_gap(combined)
            if gap_msg:
                if gas_en:
                    errors["gasAvailability"] = gap_msg
                if ele_en:
                    errors["electricAvailability"] = gap_msg

        # Validate numeric fields (those not allowed to be variables)
        for fld, label in [
            ("hysteresis", "Hysteresis"),
            ("sensorMaxStaleMins", "Sensor stale threshold"),
            ("sensorValueStuckMins", "Sensor value stuck threshold"),
            ("boostMaxDuration", "Boost max duration"),
            ("faultMinExpectedRate", "Absolute floor heat rate"),
            ("faultRateThresholdPct", "Fault rate threshold percentage"),
            ("faultDetectionWindow", "Fault detection window"),
            ("feedSettleMins", "Feed settle time"),
            ("feedMinHotTemp", "Min feed temp when boiler firing"),
            ("feedMinRise", "Min feed temp rise"),
            ("tickIntervalSecs", "Evaluation interval"),
            ("maxContinuousHeatMins", "Max continuous heat time"),
            ("stratificationThreshold", "Stratification threshold"),
            ("saturationGap", "Saturation gap"),
            ("drawCoolingRate", "Draw cooling rate"),
            ("drawSuspendMins", "Draw suspend duration"),
            ("topSensorHeightPct", "Top sensor position"),
            ("bottomSensorHeightPct", "Bottom sensor position"),
        ]:
            try:
                float(values_dict.get(fld, "0"))
            except ValueError:
                errors[fld] = f"{label} must be a number"

        # Validate optional fields - allow empty OR a positive number
        for fld, label in [
            ("tankCapacityLitres", "Tank capacity"),
            ("boilerPowerKw", "Boiler power"),
            ("immersionPowerKw", "Immersion heater power"),
            ("solarActiveMinTemp", "Solar active threshold"),
            ("gasCutoffTemp", "Gas heat source cutoff"),
            ("electricCutoffTemp", "Electric heat source cutoff"),
        ]:
            raw = values_dict.get(fld, "")
            if isinstance(raw, str):
                raw = raw.strip()
            if raw == "" or raw is None:
                continue  # blank is fine
            try:
                v = float(raw)
                if v <= 0:
                    errors[fld] = f"{label} must be a positive number (or leave blank)"
            except (ValueError, TypeError):
                errors[fld] = f"{label} must be a number (or leave blank)"

        # Sensor heights must be 0-100
        for fld, label in [
            ("topSensorHeightPct", "Top sensor position"),
            ("bottomSensorHeightPct", "Bottom sensor position"),
        ]:
            try:
                v = float(values_dict.get(fld, "50"))
                if v < 0 or v > 100:
                    errors[fld] = f"{label} must be between 0 and 100"
            except (ValueError, TypeError):
                pass  # caught by the numeric check above

        # Tick interval bounds
        try:
            tick = float(values_dict.get("tickIntervalSecs", "30"))
            if tick < 5:
                errors["tickIntervalSecs"] = "Must be at least 5 seconds"
        except ValueError:
            pass

        if errors:
            return (False, values_dict, errors)
        return (True, values_dict)

    # ---------- ConfigUI dynamic list callbacks ----------

    def getSensorDevices(self, filter="", values_dict=None, type_id="", target_id=0):
        """Return devices likely to provide a temperature reading.

        Includes:
          - devices with supportsSensorValue == True (typical Z-Wave/Insteon sensors)
          - devices with any state name containing 'temp' (case-insensitive)
          - devices with a 'sensorValue' state
        """
        result = []
        seen = set()
        for d in indigo.devices:
            try:
                # Check supportsSensorValue (Z-Wave value sensors etc.)
                if getattr(d, "supportsSensorValue", False):
                    if d.id not in seen:
                        result.append((str(d.id), d.name))
                        seen.add(d.id)
                        continue
                # Check state names
                states = getattr(d, "states", None)
                if states is None:
                    continue
                for k in states:
                    lk = k.lower()
                    if "temp" in lk or lk == "sensorvalue":
                        if d.id not in seen:
                            result.append((str(d.id), d.name))
                            seen.add(d.id)
                        break
            except Exception:
                continue
        return sorted(result, key=lambda x: x[1].lower())

    def getDeviceStates(self, filter="", values_dict=None, type_id="", target_id=0):
        """Return numeric states for the device referenced by the filter field."""
        result = []
        if not values_dict:
            return result
        dev_id_str = values_dict.get(filter, "")
        if not dev_id_str:
            return result
        try:
            dev_id = int(dev_id_str)
            d = indigo.devices[dev_id]
            for k in d.states:
                val = d.states[k]
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    result.append((k, k))
        except Exception:
            return result
        return sorted(result, key=lambda x: x[1].lower())

    def getPresenceDeviceList(self, filter="", values_dict=None, type_id="", target_id=0):
        """All on/off-capable devices for presence selection."""
        result = []
        for d in indigo.devices:
            if hasattr(d, "onState") and d.onState is not None:
                result.append((str(d.id), d.name))
        return sorted(result, key=lambda x: x[1].lower())

    def _validateZoneConfigUi(self, values_dict, dev_id):
        """Validation for Heating Zone devices."""
        errors = indigo.Dict()

        # TRVs required
        trvs = values_dict.get("trvDevices", [])
        if not trvs or (isinstance(trvs, list) and len(trvs) == 0):
            errors["trvDevices"] = "Pick at least one TRV"

        # Heating relay required
        if not values_dict.get("heatingRelayDevice"):
            errors["heatingRelayDevice"] = "Required"

        # If a feed sensor device is picked, state must also be picked
        feed_dev = values_dict.get("feedSensorDevice", "")
        feed_state = values_dict.get("feedSensorState", "")
        if feed_dev and not feed_state:
            errors["feedSensorState"] = "Required when a feed sensor device is selected"
        if feed_state and not feed_dev:
            errors["feedSensorDevice"] = "Required when a feed sensor state is selected"

        # Numeric validation
        for fld, label in [
            ("trvHysteresis", "TRV hysteresis"),
            ("feedSettleMins", "Feed settle time"),
            ("feedMinHotTemp", "Min feed temp"),
            ("tickIntervalSecs", "Evaluation interval"),
            ("maxContinuousHeatMins", "Max continuous heat time"),
        ]:
            try:
                float(values_dict.get(fld, "0"))
            except ValueError:
                errors[fld] = f"{label} must be a number"

        # Tick interval lower bound
        try:
            tick = float(values_dict.get("tickIntervalSecs", "30"))
            if tick < 5:
                errors["tickIntervalSecs"] = "Must be at least 5 seconds"
        except ValueError:
            pass

        if errors:
            self.logger.error(f"Zone validator REJECTED save. Errors: {dict(errors)}")
            return (False, values_dict, errors)
        return (True, values_dict)

    def getThermostatDevices(self, filter="", values_dict=None, type_id="", target_id=0):
        """Thermostat / TRV devices for zone monitoring.

        Includes devices that expose hvacOperationMode + setpointHeat states,
        which is the universal signature regardless of manufacturer.
        """
        result = []
        for d in indigo.devices:
            try:
                states = getattr(d, "states", None)
                if states is None:
                    continue
                if "hvacOperationMode" in states and "setpointHeat" in states:
                    result.append((str(d.id), d.name))
            except Exception:
                continue
        return sorted(result, key=lambda x: x[1].lower())

    def getOnOffDevices(self, filter="", values_dict=None, type_id="", target_id=0):
        """Devices with a meaningful onState - used for window/door sensor pickers."""
        result = []
        for d in indigo.devices:
            try:
                if hasattr(d, "onState") and d.onState is not None:
                    result.append((str(d.id), d.name))
            except Exception:
                continue
        return sorted(result, key=lambda x: x[1].lower())

    def getBooleanStateDevices(self, filter="", values_dict=None, type_id="", target_id=0):
        """Devices that have at least one boolean state - for saving session signal."""
        result = []
        seen = set()
        for d in indigo.devices:
            try:
                states = getattr(d, "states", None)
                if states is None:
                    continue
                for k in states:
                    val = states[k]
                    if isinstance(val, bool):
                        if d.id not in seen:
                            result.append((str(d.id), d.name))
                            seen.add(d.id)
                        break
            except Exception:
                continue
        return sorted(result, key=lambda x: x[1].lower())

    def getBooleanStates(self, filter="", values_dict=None, type_id="", target_id=0):
        """Boolean states on the device referenced by the filter field."""
        result = []
        if not values_dict:
            return result
        dev_id_str = values_dict.get(filter, "")
        if not dev_id_str:
            return result
        try:
            dev_id = int(dev_id_str)
            d = indigo.devices[dev_id]
            for k in d.states:
                if isinstance(d.states[k], bool):
                    result.append((k, k))
        except Exception:
            return result
        return sorted(result, key=lambda x: x[1].lower())

    def onSensorDeviceChanged(self, values_dict, type_id, dev_id):
        """Clear the state field when the device is changed so the user re-picks."""
        # Indigo's dynamic list re-evaluates the state list automatically; we just
        # ensure stale values don't survive.
        # We don't know which sensor field triggered this generically, so leave both
        # state fields untouched. The UI's dynamicReload handles repopulation.
        return values_dict

    # ---------- relay device action handlers (on/off the tank itself) ----------

    def actionControlDevice(self, action, dev):
        """Handle on/off/toggle on the device (enables/disables auto mode)."""
        if dev.deviceTypeId == "heatingZone":
            self._zoneControlDevice(action, dev)
            return
        # Default: hot water tank behaviour
        if action.deviceAction == indigo.kDeviceAction.TurnOn:
            self._log(dev, LOG_BASIC, "Auto mode enabled")
            dev.updateStateOnServer("onOffState", True)
            self._update_on_off_ui(dev)
            self._tick_one(dev)
        elif action.deviceAction == indigo.kDeviceAction.TurnOff:
            self._log(dev, LOG_BASIC, "Auto mode disabled - turning off all heating")
            dev.updateStateOnServer("onOffState", False)
            self._update_on_off_ui(dev)
            self._apply_relays(dev, gas_on=False, electric_on=False, reason="auto mode disabled")
            # Clear ephemeral states
            t = self.tanks.get(dev.id)
            if t:
                t["boost_ends_at"] = None
                t["forced_fuel"] = None
                t["forced_fuel_ends_at"] = None
                t["heat_started_at"] = None
                t["presence_active"] = False
            dev.updateStatesOnServer([
                {"key": "activeFuel", "value": "none"},
                {"key": "boostActive", "value": False},
                {"key": "boostRemainingSecs", "value": 0},
                {"key": "boostEndsAt", "value": ""},
                {"key": "estimatedMinsToTarget", "value": -1},
                {"key": "estimatedTargetTime", "value": ""},
                {"key": "presenceActive", "value": False},
            ])
            # Tick to refresh sensor / scheduled-fuel / setpoint info while off
            self._tick_one(dev)
        elif action.deviceAction == indigo.kDeviceAction.Toggle:
            if dev.onState:
                action.deviceAction = indigo.kDeviceAction.TurnOff
            else:
                action.deviceAction = indigo.kDeviceAction.TurnOn
            self.actionControlDevice(action, dev)

    def _zoneControlDevice(self, action, dev):
        """On/off/toggle handler for heating zone devices."""
        if action.deviceAction == indigo.kDeviceAction.TurnOn:
            self._log(dev, LOG_BASIC, "Zone auto mode enabled")
            dev.updateStateOnServer("onOffState", True)
            self._update_zone_on_off_ui(dev)
            self._zoneTick(dev)
        elif action.deviceAction == indigo.kDeviceAction.TurnOff:
            self._log(dev, LOG_BASIC, "Zone auto mode disabled - turning off heating")
            dev.updateStateOnServer("onOffState", False)
            self._update_zone_on_off_ui(dev)
            self._applyZoneRelay(dev, on=False, reason="auto mode disabled")
            z = self.zones.get(dev.id)
            if z:
                z["forced_state"] = None
                z["forced_ends_at"] = None
                z["heat_started_at"] = None
                z["calling_trv_ids"] = set()
            dev.updateStatesOnServer([
                {"key": "heatingActive", "value": False},
                {"key": "forcedState", "value": ""},
                {"key": "forcedEndsAt", "value": ""},
            ])
            self._zoneTick(dev)
        elif action.deviceAction == indigo.kDeviceAction.Toggle:
            if dev.onState:
                action.deviceAction = indigo.kDeviceAction.TurnOff
            else:
                action.deviceAction = indigo.kDeviceAction.TurnOn
            self._zoneControlDevice(action, dev)

    # ---------- custom actions ----------

    def actionBoostNow(self, action, dev):
        if not dev.onState:
            self._log(dev, LOG_BASIC, "Boost ignored - auto mode is off")
            return
        t = self.tanks.get(dev.id)
        if not t:
            return
        # Resolve duration: action value or device default
        action_dur = action.props.get("duration", "").strip()
        if action_dur:
            duration_mins = self._resolve_number(dev, action_dur, default=None)
        else:
            duration_mins = self._resolve_number(dev, dev.ownerProps.get("boostDuration", "60"), default=60.0)
        if duration_mins is None or duration_mins <= 0:
            self.logger.error(f"[{dev.name}] Boost duration invalid")
            return
        # Cap to max
        try:
            cap = float(dev.ownerProps.get("boostMaxDuration", "360"))
        except ValueError:
            cap = 360.0
        if duration_mins > cap:
            self._log(dev, LOG_BASIC, f"Boost duration {duration_mins} capped to max {cap} mins")
            duration_mins = cap

        t["boost_ends_at"] = time.time() + (duration_mins * 60)
        t["boost_duration_secs"] = int(duration_mins * 60)
        self._log(dev, LOG_BASIC, f"Boost started for {duration_mins:.0f} mins")
        self._trigger("boostStarted", dev)
        self._tick_one(dev)

    def actionCancelBoost(self, action, dev):
        t = self.tanks.get(dev.id)
        if not t or not t.get("boost_ends_at"):
            return
        t["boost_ends_at"] = None
        t["boost_duration_secs"] = 0
        self._log(dev, LOG_BASIC, "Boost cancelled")
        self._trigger("boostEnded", dev)
        self._tick_one(dev)

    def actionSetTargetTemp(self, action, dev):
        value = action.props.get("value", "").strip()
        if not value:
            return
        # Persist so it survives restarts
        props = dev.ownerProps
        props["targetTemp"] = value
        dev.replacePluginPropsOnServer(props)
        self._log(dev, LOG_BASIC, f"Target temperature set to '{value}'")
        self._tick_one(dev)

    def actionSetMinimumUpperTemp(self, action, dev):
        value = action.props.get("value", "").strip()
        if not value:
            return
        props = dev.ownerProps
        props["minimumUpperTemp"] = value
        dev.replacePluginPropsOnServer(props)
        self._log(dev, LOG_BASIC, f"Minimum upper temperature set to '{value}'")
        self._tick_one(dev)

    def actionSetMinimumLowerTemp(self, action, dev):
        value = action.props.get("value", "").strip()
        if not value:
            return
        props = dev.ownerProps
        props["minimumLowerTemp"] = value
        dev.replacePluginPropsOnServer(props)
        self._log(dev, LOG_BASIC, f"Minimum lower temperature set to '{value}'")
        self._tick_one(dev)

    def actionForceFuel(self, action, dev):
        fuel = action.props.get("fuel", "auto")
        duration_str = action.props.get("duration", "").strip()
        t = self.tanks.get(dev.id)
        if not t:
            return
        if fuel == "auto":
            t["forced_fuel"] = None
            t["forced_fuel_ends_at"] = None
            self._log(dev, LOG_BASIC, "Forced fuel cleared")
        else:
            t["forced_fuel"] = fuel
            if duration_str:
                mins = self._resolve_number(dev, duration_str, default=None)
                t["forced_fuel_ends_at"] = time.time() + mins * 60 if mins else None
            else:
                t["forced_fuel_ends_at"] = None
            self._log(dev, LOG_BASIC, f"Forced fuel set to {fuel}" + (f" for {duration_str} mins" if duration_str else " indefinitely"))
        self._tick_one(dev)

    def actionClearForceFuel(self, action, dev):
        t = self.tanks.get(dev.id)
        if not t:
            return
        t["forced_fuel"] = None
        t["forced_fuel_ends_at"] = None
        self._log(dev, LOG_BASIC, "Forced fuel cleared")
        self._tick_one(dev)

    def actionSleepHeating(self, action, dev):
        """Pause one or both fuels for a configurable duration."""
        t = self.tanks.get(dev.id)
        if not t:
            return
        source = action.props.get("source", "both")
        if source not in ("gas", "electric", "both"):
            self.logger.error(f"[{dev.name}] Invalid sleep source: {source}")
            return
        duration_raw = action.props.get("duration", "")
        if isinstance(duration_raw, str):
            duration_raw = duration_raw.strip()
        ends_at = None
        if duration_raw:
            mins = self._resolve_number(dev, duration_raw, default=None)
            if mins is not None and mins > 0:
                ends_at = time.time() + (mins * 60)
            else:
                self._log(dev, LOG_BASIC, f"Sleep ignored - invalid duration: {duration_raw}")
                return
        allow_fallback = bool(action.props.get("allowFallback", False)) and source != "both"
        t["sleep_source"] = source
        t["sleep_until"] = ends_at
        t["sleep_allow_fallback"] = allow_fallback
        if ends_at:
            ends_str = datetime.fromtimestamp(ends_at).strftime("%H:%M:%S")
            fallback_note = " (other fuel may take over)" if allow_fallback else ""
            self._log(dev, LOG_BASIC,
                      f"Sleeping {source} until {ends_str}{fallback_note}")
        else:
            fallback_note = " (other fuel may take over)" if allow_fallback else ""
            self._log(dev, LOG_BASIC, f"Sleeping {source} indefinitely{fallback_note}")
        self._trigger("heatingSleepStarted", dev)
        self._tick_one(dev)

    def actionWakeHeating(self, action, dev):
        """End any active sleep early."""
        t = self.tanks.get(dev.id)
        if not t:
            return
        if t.get("sleep_source") is None:
            self._log(dev, LOG_BASIC, "Wake ignored - heating is not sleeping")
            return
        self._log(dev, LOG_BASIC, "Heating sleep ended manually")
        t["sleep_source"] = None
        t["sleep_until"] = None
        t["sleep_allow_fallback"] = False
        self._trigger("heatingSleepEnded", dev)
        self._tick_one(dev)

    def actionClearFault(self, action, dev):
        t = self.tanks.get(dev.id)
        if not t:
            return
        if t["fault_active"]:
            self._log(dev, LOG_BASIC, f"Fault manually cleared (was: {t['fault_reason']})")
            t["fault_active"] = False
            t["fault_reason"] = ""
            t["faulted_fuel"] = ""
            t["fault_excluded_fuels"] = set()
            t["fault_consecutive_clear_ticks"] = 0
            t["fault_observation_started_at"] = None
            dev.updateStatesOnServer([
                {"key": "faultActive", "value": False},
                {"key": "faultReason", "value": ""},
                {"key": "faultedFuel", "value": ""},
            ])
            self._trigger("faultCleared", dev)
            self._tick_one(dev)

    def actionResetLearning(self, action, dev):
        fuel = action.props.get("fuel", "all")
        t = self.tanks.get(dev.id)
        if not t:
            return
        learned = t.get("learned", {})
        targets = []
        if fuel in ("gas", "all"):
            targets.append(("heatRateGas", "heatRateGasSamples"))
        if fuel in ("electric", "all"):
            targets.append(("heatRateElectric", "heatRateElectricSamples"))
        if fuel in ("both", "all"):
            targets.append(("heatRateBoth", "heatRateBothSamples"))
        updates = []
        for rate_key, sample_key in targets:
            learned[rate_key] = 0.0
            learned[sample_key] = 0
            updates.append({"key": rate_key, "value": 0.0})
            updates.append({"key": sample_key, "value": 0})
        self._saveLearnedRates(dev.id, learned)
        dev.updateStatesOnServer(updates)
        self._log(dev, LOG_BASIC, f"Heat rate learning reset: {fuel}")

    def actionRecalculateEta(self, action, dev):
        self._recalculate_eta(dev, force=True)

    # ---------- menu callbacks ----------

    def menuToggleDebug(self):
        self.global_debug = not self.global_debug
        self.pluginPrefs["globalDebug"] = self.global_debug
        self.logger.info(f"Plugin debug logging {'enabled' if self.global_debug else 'disabled'}")

    # ---------- diagnostic window ----------

    def _isDiagnosticActive(self):
        """Return True if a diagnostic window is currently active."""
        if self.diagnostic_window_until is None:
            return False
        if time.time() >= self.diagnostic_window_until:
            # Expired - clear automatically
            self.diagnostic_window_until = None
            self.logger.info("Diagnostic window expired - returning to normal logging")
            return False
        return True

    def menuStartDiagnosticWindow(self, values_dict, type_id):
        errors = indigo.Dict()
        try:
            duration = float(values_dict.get("durationMins", "60"))
            if duration <= 0:
                errors["durationMins"] = "Must be a positive number"
        except ValueError:
            errors["durationMins"] = "Must be a number"
        if errors:
            return (False, values_dict, errors)
        self.diagnostic_window_until = time.time() + (duration * 60)
        ends_at = datetime.fromtimestamp(self.diagnostic_window_until).strftime("%H:%M:%S")
        self.logger.info("=" * 70)
        self.logger.info(f"DIAGNOSTIC WINDOW STARTED for {duration:.0f} mins (until {ends_at})")
        self.logger.info("All devices will produce verbose output and STATE snapshot lines.")
        self.logger.info("Use 'Stop Diagnostic Window' to end early.")
        self.logger.info("=" * 70)
        return (True, values_dict)

    def menuStopDiagnosticWindow(self):
        if self.diagnostic_window_until is None:
            self.logger.info("No diagnostic window is currently active")
            return
        self.diagnostic_window_until = None
        self.logger.info("Diagnostic window stopped manually")

    # ---------- error buffer ----------

    def _recordError(self, dev, error_msg, context=None):
        """Add an error to the circular buffer with full context.

        Called from anywhere in the plugin that generates a meaningful error
        condition. Captured items remain in memory until the buffer is full
        (rolls oldest off) or until cleared.

        context: dict of extra state to capture - typically a snapshot of the
                 device's runtime state at the moment of the error.
        """
        entry = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "device_name": dev.name if dev else "(plugin)",
            "device_id": dev.id if dev else 0,
            "device_type": dev.deviceTypeId if dev else "",
            "error": error_msg,
            "context": context or {},
        }
        self.error_buffer.append(entry)

    def menuDumpErrorBuffer(self):
        if not self.error_buffer:
            self.logger.info("Error buffer is empty.")
            return
        self.logger.info("=" * 70)
        self.logger.info(f"DUMPING ERROR BUFFER ({len(self.error_buffer)} entries, newest first)")
        self.logger.info("=" * 70)
        # Newest first
        for i, entry in enumerate(reversed(self.error_buffer), 1):
            self.logger.info(f"[{i}] {entry['timestamp']} - {entry['device_name']} ({entry['device_type']})")
            self.logger.info(f"     {entry['error']}")
            if entry["context"]:
                # Format compactly - one line per piece
                try:
                    formatted = json.dumps(entry["context"], default=str, indent=None)
                    if len(formatted) > 200:
                        # Multi-line for readability
                        for k, v in entry["context"].items():
                            self.logger.info(f"       {k}: {v}")
                    else:
                        self.logger.info(f"     context: {formatted}")
                except (ValueError, TypeError):
                    self.logger.info(f"     context: {entry['context']}")
        self.logger.info("=" * 70)
        self.logger.info("End of error buffer")
        self.logger.info("=" * 70)

    def menuClearErrorBuffer(self):
        n = len(self.error_buffer)
        self.error_buffer.clear()
        self.logger.info(f"Error buffer cleared ({n} entries removed)")

    def _buildTankSnapshot(self, dev, t):
        """Build a compact dict snapshot of a tank's runtime + visible state.

        Used by both the diagnostic window snapshot lines and as error context.
        """
        try:
            return {
                "avgTemp": dev.states.get("averageTemp"),
                "topTemp": dev.states.get("topTemp"),
                "bottomTemp": dev.states.get("bottomTemp"),
                "feedTemp": dev.states.get("feedTemp"),
                "activeFuel": dev.states.get("activeFuel"),
                "scheduledFuel": dev.states.get("scheduledFuel"),
                "currentFuel": t.get("current_fuel"),
                "previousFuel": t.get("previous_fuel"),
                "fuelChangedAgo": int(time.time() - t.get("fuel_changed_at", 0)) if t.get("fuel_changed_at") else None,
                "boostActive": dev.states.get("boostActive"),
                "boostRemainingSecs": dev.states.get("boostRemainingSecs"),
                "presenceActive": dev.states.get("presenceActive"),
                "faultActive": t.get("fault_active"),
                "faultReason": t.get("fault_reason"),
                "faultExcludedFuels": list(t.get("fault_excluded_fuels", set())),
                "deviceOn": dev.onState,
                "estimatedMinsToTarget": dev.states.get("estimatedMinsToTarget"),
                "heatRateGas": dev.states.get("heatRateGas"),
                "heatRateElectric": dev.states.get("heatRateElectric"),
                "samplesInBuffer": len(t.get("samples", [])),
            }
        except Exception as e:
            return {"snapshot_error": str(e)}

    def _emitTankSnapshot(self, dev, t):
        """Write a STATE snapshot line if diagnostic window is active or log level is Detailed+."""
        if not self._isDiagnosticActive():
            # Only emit at Detailed log level or higher
            level = LOG_LEVEL_NAMES.get(dev.ownerProps.get("logLevel", "basic"), LOG_BASIC)
            if level < LOG_DETAILED:
                return
        snap = self._buildTankSnapshot(dev, t)
        # Build a compact one-liner
        parts = []
        for key in ("activeFuel", "avgTemp", "topTemp", "bottomTemp", "feedTemp",
                    "boostActive", "presenceActive", "faultActive"):
            v = snap.get(key)
            if v is not None and v != "":
                parts.append(f"{key}={v}")
        self.logger.info(f"[{dev.name}] STATE: " + " ".join(parts))

    def menuResetAllLearning(self, values_dict, type_id):
        if not values_dict.get("confirm"):
            errors = indigo.Dict()
            errors["confirm"] = "You must tick the confirm checkbox to proceed"
            return (False, values_dict, errors)
        count = 0
        for dev in indigo.devices.iter("self.hotWaterTank"):
            t = self.tanks.get(dev.id)
            if t is None:
                continue
            t["learned"] = {
                "heatRateGas": 0.0,
                "heatRateElectric": 0.0,
                "heatRateBoth": 0.0,
                "heatRateGasSamples": 0,
                "heatRateElectricSamples": 0,
                "heatRateBothSamples": 0,
            }
            self._saveLearnedRates(dev.id, t["learned"])
            dev.updateStatesOnServer([
                {"key": "heatRateGas", "value": 0.0},
                {"key": "heatRateElectric", "value": 0.0},
                {"key": "heatRateBoth", "value": 0.0},
                {"key": "heatRateGasSamples", "value": 0},
                {"key": "heatRateElectricSamples", "value": 0},
                {"key": "heatRateBothSamples", "value": 0},
            ])
            count += 1
        self.logger.info(f"Reset heat rate learning for {count} tank(s)")
        return (True, values_dict)

    # ---------- subscriptions ----------

    def deviceUpdated(self, orig_dev, new_dev):
        super().deviceUpdated(orig_dev, new_dev)
        # If a presence-monitored device changed state, re-evaluate matching tanks
        for tank_dev in indigo.devices.iter("self.hotWaterTank"):
            if not tank_dev.enabled:
                continue
            if not tank_dev.ownerProps.get("presenceEnabled", False):
                continue
            presence_ids = self._get_presence_ids(tank_dev)
            if new_dev.id in presence_ids:
                if orig_dev.onState != new_dev.onState:
                    self._log(tank_dev, LOG_DETAILED,
                              f"Presence device '{new_dev.name}' changed to {'on' if new_dev.onState else 'off'}")
                    self._tick_one(tank_dev)
        # If a zone's TRV changed (setpoint, mode, or temp), re-evaluate the zone
        # (we don't gate on what changed - the zone tick will figure it out)
        for zone_dev in indigo.devices.iter("self.heatingZone"):
            if not zone_dev.enabled:
                continue
            trv_ids = self._get_zone_trv_ids(zone_dev)
            if new_dev.id in trv_ids:
                # Only react to meaningful state changes (mode/setpoint/temp)
                meaningful = False
                for key in ("hvacOperationMode", "setpointHeat", "temperatureInput1"):
                    if key in orig_dev.states and key in new_dev.states:
                        if orig_dev.states[key] != new_dev.states[key]:
                            meaningful = True
                            break
                if meaningful:
                    self._log(zone_dev, LOG_DETAILED,
                              f"TRV '{new_dev.name}' state changed - re-evaluating zone")
                    try:
                        self._zoneTick(zone_dev)
                    except Exception as e:
                        self.logger.error(f"[{zone_dev.name}] Error in zone tick on TRV update: {e}", exc_info=True)
        # If a Room Climate's component or sensor changed, re-evaluate the room
        for room_dev in indigo.devices.iter("self.roomClimate"):
            if not room_dev.enabled:
                continue
            component_ids = self._get_room_component_ids(room_dev)
            window_ids = set(self._get_room_list(room_dev, "windowSensors"))
            door_ids = set(self._get_room_list(room_dev, "doorSensors"))
            sensor_id = room_dev.ownerProps.get("roomSensorDevice", "")
            humidity_id = room_dev.ownerProps.get("humiditySensorDevice", "")
            outdoor_id = room_dev.ownerProps.get("outdoorSensorDevice", "")
            relevant = False
            if str(new_dev.id) in (str(sensor_id), str(humidity_id), str(outdoor_id)):
                relevant = True
            elif new_dev.id in window_ids or new_dev.id in door_ids:
                # React to onState changes on window/door sensors
                if orig_dev.onState != new_dev.onState:
                    relevant = True
            elif new_dev.id in component_ids:
                # Only react to meaningful component state changes
                for key in ("hvacOperationMode", "setpointHeat", "setpointCool", "onOffState"):
                    if key in orig_dev.states and key in new_dev.states:
                        if orig_dev.states[key] != new_dev.states[key]:
                            relevant = True
                            break
            if relevant:
                try:
                    self._roomTick(room_dev)
                except Exception as e:
                    self.logger.error(f"[{room_dev.name}] Error in room tick on component update: {e}", exc_info=True)

    def variableUpdated(self, orig_var, new_var):
        super().variableUpdated(orig_var, new_var)
        # We re-evaluate on every tick anyway, so no special handling needed here.
        # But if you want immediate response to a variable change driving a setpoint,
        # we can scan tanks. For now keep it simple.

    # ---------- main run loop ----------

    def runConcurrentThread(self):
        try:
            self.logger.debug("runConcurrentThread starting")
            while not self.stopThread:
                try:
                    now = time.time()
                    # Tanks
                    for dev in indigo.devices.iter("self.hotWaterTank"):
                        if not dev.enabled:
                            continue
                        if dev.id not in self.tanks:
                            continue
                        t = self.tanks[dev.id]
                        try:
                            interval = max(5, int(float(dev.ownerProps.get("tickIntervalSecs", "30"))))
                        except ValueError:
                            interval = 30
                        if now - t.get("last_tick", 0) >= interval:
                            try:
                                self._tick_one(dev)
                            except Exception as e:
                                self.logger.error(f"[{dev.name}] Error in tick: {e}", exc_info=True)
                                self._recordError(dev, f"Error in tick: {e}", self._buildTankSnapshot(dev, t))
                            t["last_tick"] = now
                    # Zones
                    for dev in indigo.devices.iter("self.heatingZone"):
                        if not dev.enabled:
                            continue
                        if dev.id not in self.zones:
                            continue
                        z = self.zones[dev.id]
                        try:
                            interval = max(5, int(float(dev.ownerProps.get("tickIntervalSecs", "30"))))
                        except ValueError:
                            interval = 30
                        if now - z.get("last_tick", 0) >= interval:
                            try:
                                self._zoneTick(dev)
                            except Exception as e:
                                self.logger.error(f"[{dev.name}] Error in zone tick: {e}", exc_info=True)
                                self._recordError(dev, f"Error in zone tick: {e}", {
                                    "callingCount": dev.states.get("callingForHeatCount"),
                                    "heatingActive": dev.states.get("heatingActive"),
                                    "faultActive": z.get("fault_active"),
                                    "forcedState": z.get("forced_state"),
                                })
                            z["last_tick"] = now
                    # Rooms
                    for dev in indigo.devices.iter("self.roomClimate"):
                        if not dev.enabled:
                            continue
                        if dev.id not in self.rooms:
                            continue
                        r = self.rooms[dev.id]
                        try:
                            interval = max(5, int(float(dev.ownerProps.get("tickIntervalSecs", "30"))))
                        except ValueError:
                            interval = 30
                        if now - r.get("last_tick", 0) >= interval:
                            try:
                                self._roomTick(dev)
                            except Exception as e:
                                self.logger.error(f"[{dev.name}] Error in room tick: {e}", exc_info=True)
                                self._recordError(dev, f"Error in room tick: {e}", {
                                    "effectiveMode": dev.states.get("effectiveMode"),
                                    "manualOverrideActive": r.get("manual_override_until") is not None,
                                })
                            r["last_tick"] = now
                except Exception as e:
                    self.logger.error(f"Error in run loop: {e}", exc_info=True)
                self.sleep(2)
        except self.StopThread:
            pass

    # ---------- the tick (the brains) ----------

    def _tick_one(self, dev):
        """Evaluate one tank device and apply heating decisions."""
        t = self.tanks.get(dev.id)
        if t is None:
            return

        props = dev.ownerProps
        now = time.time()
        now_dt = datetime.now()

        # ===== 1. Read sensors (always, even when auto mode is off) =====
        ok_top, top_temp, top_age = self._read_sensor(props.get("topSensorDevice"), props.get("topSensorState"))
        ok_bot, bot_temp, bot_age = self._read_sensor(props.get("bottomSensorDevice"), props.get("bottomSensorState"))
        # Feed sensor is optional - only used if configured
        feed_dev_id = props.get("feedSensorDevice", "")
        feed_state = props.get("feedSensorState", "")
        feed_configured = bool(feed_dev_id and feed_state)
        if feed_configured:
            ok_feed, feed_temp, feed_age = self._read_sensor(feed_dev_id, feed_state)
        else:
            ok_feed, feed_temp, feed_age = False, 0.0, 0

        try:
            stale_thresh = float(props.get("sensorMaxStaleMins", "30")) * 60
        except ValueError:
            stale_thresh = 1800

        # ===== 2. Compute weighted average =====
        try:
            wt = float(props.get("avgWeightTop", "40"))
            wb = float(props.get("avgWeightBottom", "60"))
            wsum = wt + wb
            if wsum <= 0:
                wt, wb, wsum = 40.0, 60.0, 100.0
        except ValueError:
            wt, wb, wsum = 40.0, 60.0, 100.0
        if ok_top and ok_bot:
            avg_temp = ((top_temp * wt) + (bot_temp * wb)) / wsum
        else:
            avg_temp = 0.0

        # ===== 3. Resolve dynamic setpoints =====
        target = self._resolve_number(dev, props.get("targetTemp", "65"), default=65.0)
        min_upper = self._resolve_number(dev, props.get("minimumUpperTemp", "50"), default=50.0)
        min_lower = self._resolve_number(dev, props.get("minimumLowerTemp", "30"), default=30.0)
        max_safety = self._resolve_number(dev, props.get("maxSafetyTemp", "80"), default=80.0)
        # Clamp - minimums can't exceed safety cap
        if min_upper > max_safety:
            min_upper = max_safety
        if min_lower > max_safety:
            min_lower = max_safety
        if target > max_safety:
            target = max_safety

        # ===== 4. Determine fuel availability windows (informational) =====
        gas_en = props.get("gasEnabled", False)
        ele_en = props.get("electricEnabled", False)
        gas_avail = gas_en and self._is_now_in_windows(props.get("gasAvailability", ""), now_dt)
        ele_avail = ele_en and self._is_now_in_windows(props.get("electricAvailability", ""), now_dt)

        if gas_avail and ele_avail:
            scheduled_fuel = "both_available"
        elif gas_avail:
            scheduled_fuel = "gas"
        elif ele_avail:
            scheduled_fuel = "electric"
        else:
            scheduled_fuel = "none"

        # ===== 5. If auto mode off, update informational states and stop =====
        if not dev.onState:
            # Make sure relays are off (defensive - they should already be)
            self._apply_relays(dev, gas_on=False, electric_on=False, reason="auto mode off")
            info_updates = [
                {"key": "topTemp", "value": round(top_temp, 2) if ok_top else 0.0},
                {"key": "bottomTemp", "value": round(bot_temp, 2) if ok_bot else 0.0},
                {"key": "averageTemp", "value": round(avg_temp, 2)},
                {"key": "feedTemp", "value": round(feed_temp, 2) if feed_configured and ok_feed else 0.0},
                {"key": "feedHeatingDetected", "value": False},
                {"key": "scheduledFuel", "value": scheduled_fuel},
                {"key": "resolvedTargetTemp", "value": round(target, 2)},
                {"key": "resolvedMinimumUpperTemp", "value": round(min_upper, 2)},
                {"key": "resolvedMinimumLowerTemp", "value": round(min_lower, 2)},
                {"key": "resolvedMaxSafetyTemp", "value": round(max_safety, 2)},
                {"key": "heatingState", "value": "disabled"},
                {"key": "heatingReason", "value": "Auto mode off"},
                {"key": "activeFuel", "value": "none"},
            ]
            info_updates += self._tank_colour_updates(dev, props, {
                "top": (top_temp, ok_top),
                "bottom": (bot_temp, ok_bot),
                "average": (avg_temp, ok_top and ok_bot),
                "feed": (feed_temp, feed_configured and ok_feed),
            })
            try:
                dev.updateStatesOnServer(info_updates)
            except Exception as e:
                self.logger.error(f"[{dev.name}] Error updating informational states: {e}")
            self._update_display(dev)
            return

        # ===== 6. Sensor fault checks (only when auto mode is on) =====
        sensor_fault = None
        if not ok_top:
            sensor_fault = "Top sensor unreadable"
        elif not ok_bot:
            sensor_fault = "Bottom sensor unreadable"
        elif top_age > stale_thresh:
            sensor_fault = f"Top sensor stale ({int(top_age/60)} mins)"
        elif bot_age > stale_thresh:
            sensor_fault = f"Bottom sensor stale ({int(bot_age/60)} mins)"

        if sensor_fault:
            self._raise_fault(dev, sensor_fault, faulted_fuel="")
            self._apply_relays(dev, gas_on=False, electric_on=False, reason=sensor_fault)
            fault_updates = [
                {"key": "topTemp", "value": round(top_temp, 2) if ok_top else 0.0},
                {"key": "bottomTemp", "value": round(bot_temp, 2) if ok_bot else 0.0},
                {"key": "averageTemp", "value": round(avg_temp, 2)},
                {"key": "feedTemp", "value": round(feed_temp, 2) if feed_configured and ok_feed else 0.0},
                {"key": "scheduledFuel", "value": scheduled_fuel},
                {"key": "resolvedTargetTemp", "value": round(target, 2)},
                {"key": "resolvedMinimumUpperTemp", "value": round(min_upper, 2)},
                {"key": "resolvedMinimumLowerTemp", "value": round(min_lower, 2)},
                {"key": "resolvedMaxSafetyTemp", "value": round(max_safety, 2)},
                {"key": "heatingState", "value": "fault"},
                {"key": "heatingReason", "value": sensor_fault},
                {"key": "activeFuel", "value": "none"},
            ]
            fault_updates += self._tank_colour_updates(dev, props, {
                "top": (top_temp, ok_top),
                "bottom": (bot_temp, ok_bot),
                "average": (avg_temp, ok_top and ok_bot),
                "feed": (feed_temp, feed_configured and ok_feed),
            })
            dev.updateStatesOnServer(fault_updates)
            self._update_display(dev)
            return

        # Value-stuck check: each sensor's value should change at least slightly over the window
        self._check_value_stuck(dev, t, "top", top_temp, now)
        self._check_value_stuck(dev, t, "bottom", bot_temp, now)
        if feed_configured and ok_feed:
            self._check_value_stuck(dev, t, "feed", feed_temp, now)

        # ===== 7. Draw event detection =====
        # Keep rolling temp history for window
        t["last_temp_history"].append((now, avg_temp))
        # Trim to window
        cutoff = now - DRAW_EVENT_WINDOW_SECS
        t["last_temp_history"] = [(ts, v) for (ts, v) in t["last_temp_history"] if ts >= cutoff]
        draw_event = False
        if len(t["last_temp_history"]) >= 2 and t["current_fuel"] == "none":
            oldest = t["last_temp_history"][0][1]
            if oldest - avg_temp >= DRAW_EVENT_DROP:
                draw_event = True
                t["draw_event_until"] = now + DRAW_EVENT_SUPPRESS_ETA_SECS
                self._log(dev, LOG_DETAILED, f"Draw event detected: temp dropped {oldest - avg_temp:.1f}°")
                self._trigger("drawEventDetected", dev)

        # ===== 7b. Resolve boost / forced fuel expiry =====
        if t["boost_ends_at"] and now >= t["boost_ends_at"]:
            t["boost_ends_at"] = None
            t["boost_duration_secs"] = 0
            self._log(dev, LOG_BASIC, "Boost completed")
            self._trigger("boostEnded", dev)
        if t["forced_fuel_ends_at"] and now >= t["forced_fuel_ends_at"]:
            t["forced_fuel"] = None
            t["forced_fuel_ends_at"] = None
            self._log(dev, LOG_BASIC, "Forced fuel duration expired")

        # ===== 8. Presence trigger evaluation =====
        # Presence heats to the normal target temp (same behaviour as a scheduled heat cycle).
        # The only difference is what triggered it.
        presence_condition_met = False
        if props.get("presenceEnabled", False):
            presence_condition_met = self._evaluate_presence(dev)
        was_presence = t["presence_active"]
        if presence_condition_met:
            if not was_presence:
                # Just triggered - engage if top below target
                if top_temp < target:
                    t["presence_active"] = True
                    t["presence_started_at"] = now
                    t["presence_target_reached"] = False
                    self._log(dev, LOG_BASIC, f"Presence heating triggered (top {top_temp:.1f}° < target {target:.1f}°)")
                    self._trigger("presenceHeatingTriggered", dev)
            else:
                # Currently active - check if target reached on top sensor
                if top_temp >= target:
                    t["presence_target_reached"] = True
                    t["presence_active"] = False
                    self._log(dev, LOG_BASIC, f"Presence heating target reached at top {top_temp:.1f}°")
                    self._trigger("presenceHeatingEnded", dev)
        else:
            if was_presence and props.get("presenceAutoStopOnReturn", True):
                t["presence_active"] = False
                self._log(dev, LOG_BASIC, "Presence heating ended (condition cleared)")
                self._trigger("presenceHeatingEnded", dev)

        # ===== 8b. Saving session evaluation =====
        saving_session_active = False
        saving_session_mode = ""
        if props.get("savingSessionEnabled", False):
            ss_dev_id = props.get("savingSessionDevice", "")
            ss_state = props.get("savingSessionState", "")
            if ss_dev_id and ss_state:
                try:
                    ss_dev = indigo.devices[int(ss_dev_id)]
                    if ss_state in ss_dev.states:
                        val = ss_dev.states[ss_state]
                        saving_session_active = bool(val)
                        saving_session_mode = props.get("savingSessionMode", "supplement")
                    else:
                        self._log(dev, LOG_DETAILED, f"Saving session state '{ss_state}' not found on device")
                except (KeyError, ValueError) as e:
                    self._log(dev, LOG_DETAILED, f"Saving session device unreachable: {e}")

        # Edge detection for triggers
        if saving_session_active and not t["saving_session_was_active"]:
            self._log(dev, LOG_BASIC, f"Saving session started (mode: {saving_session_mode})")
            self._trigger("savingSessionStarted", dev)
        elif not saving_session_active and t["saving_session_was_active"]:
            self._log(dev, LOG_BASIC, "Saving session ended - resuming normal schedule")
            self._trigger("savingSessionEnded", dev)
        t["saving_session_was_active"] = saving_session_active

        # ===== 9. Compute demand =====
        boost_active = t["boost_ends_at"] is not None
        # Hysteresis: if heating, keep going till target; if not heating, only start when below threshold
        currently_heating = (t["current_fuel"] not in ("none",))
        try:
            hyst = float(props.get("hysteresis", "2"))
        except ValueError:
            hyst = 2.0

        # ===== Safety cap check (applies to ALL modes including boost/presence/saving) =====
        # If either sensor exceeds max safety, no heating regardless of why we'd otherwise heat.
        safety_exceeded = (top_temp >= max_safety or bot_temp >= max_safety)

        demand = False
        heating_state = "idle"
        heating_reason = "At target"

        if safety_exceeded:
            demand = False
            heating_state = "idle"
            which = "top" if top_temp >= max_safety else "bottom"
            offending = top_temp if top_temp >= max_safety else bot_temp
            heating_reason = f"Safety cap reached ({which} {offending:.1f}° ≥ {max_safety:.1f}°)"
            t["below_min_triggered"] = False
        elif saving_session_active:
            # Heat until either sensor hits the cap, then stop with hysteresis
            highest_sensor = max(top_temp, bot_temp)
            if currently_heating or highest_sensor < (max_safety - hyst):
                demand = True
            else:
                demand = False
            heating_state = "saving_session"
            if demand:
                heating_reason = f"Saving session active ({saving_session_mode}) - heating to safety cap {max_safety:.1f}°"
            else:
                heating_reason = "Saving session active - tank full at safety cap"
        elif boost_active:
            demand = True
            heating_state = "boosting"
            remaining = int(t["boost_ends_at"] - now)
            heating_reason = f"Boost active ({remaining // 60}m {remaining % 60}s remaining)"
        elif t["presence_active"]:
            # Heat to normal target temp (using top sensor as proxy - tank's "usable hot water" indicator)
            if top_temp < target:
                demand = True
                heating_state = "presence_heating"
                heating_reason = f"Presence trigger - heating top to target {target:.1f}°"
            else:
                heating_state = "idle"
                heating_reason = "Presence target reached"
        else:
            # ===== Scheduled heating: dual-minimum logic =====
            # Start: top < min_upper OR bottom < min_lower
            # Continue (with hysteresis): if currently heating, keep going until
            #   the specifically-breached minimum(s) are satisfied
            upper_breached = top_temp < min_upper
            lower_breached = bot_temp < min_lower

            if upper_breached or lower_breached:
                demand = True
                heating_state = "heating"
                reasons = []
                if upper_breached:
                    reasons.append(f"top {top_temp:.1f}° < {min_upper:.1f}°")
                if lower_breached:
                    reasons.append(f"bottom {bot_temp:.1f}° < {min_lower:.1f}°")
                heating_reason = "Below minimum: " + " and ".join(reasons)
                if not t["below_min_triggered"]:
                    self._trigger("fellBelowMin", dev)
                    t["below_min_triggered"] = True
                t["target_reached_triggered"] = False
            elif currently_heating:
                # Both minimums satisfied now - but check hysteresis to prevent short-cycling
                # Keep heating until top >= min_upper + hyst AND bottom >= min_lower + hyst
                if top_temp < (min_upper + hyst) or bot_temp < (min_lower + hyst):
                    demand = True
                    heating_state = "heating"
                    heating_reason = f"Heating past minimums with hysteresis (top {top_temp:.1f}°, bottom {bot_temp:.1f}°)"
                else:
                    demand = False
                    heating_state = "idle"
                    heating_reason = f"Both minimums satisfied (top {top_temp:.1f}° ≥ {min_upper:.1f}°, bottom {bot_temp:.1f}° ≥ {min_lower:.1f}°)"
                    if not t["target_reached_triggered"]:
                        self._trigger("targetReached", dev)
                        t["target_reached_triggered"] = True
                    t["below_min_triggered"] = False
            else:
                # Idle and both minimums satisfied - normal resting state
                demand = False
                heating_state = "idle"
                heating_reason = f"Idle - both minimums satisfied (top {top_temp:.1f}°, bottom {bot_temp:.1f}°)"
                t["below_min_triggered"] = False

        # ===== 10. Pick fuel =====
        gas_on = False
        electric_on = False
        active_fuel = "none"
        no_fuel_warning = False

        if demand:
            # Forced fuel wins (unless faulted)
            if t["forced_fuel"]:
                if t["forced_fuel"] == "gas" and "gas" not in t["fault_excluded_fuels"] and gas_en:
                    gas_on = True
                    active_fuel = "gas"
                elif t["forced_fuel"] == "electric" and "electric" not in t["fault_excluded_fuels"] and ele_en:
                    electric_on = True
                    active_fuel = "electric"
                elif t["forced_fuel"] == "both":
                    if "gas" not in t["fault_excluded_fuels"] and gas_en:
                        gas_on = True
                    if "electric" not in t["fault_excluded_fuels"] and ele_en:
                        electric_on = True
                    if gas_on and electric_on:
                        active_fuel = "both"
                    elif gas_on:
                        active_fuel = "gas"
                    elif electric_on:
                        active_fuel = "electric"
            elif saving_session_active:
                # Mode 1 (supplement): electric forced on, gas follows normal schedule
                # Mode 2 (replace): electric forced on, gas forced off
                electric_ok = ele_en and "electric" not in t["fault_excluded_fuels"]
                if electric_ok:
                    electric_on = True
                if saving_session_mode == "supplement":
                    gas_ok = gas_en and gas_avail and "gas" not in t["fault_excluded_fuels"]
                    if gas_ok:
                        gas_on = True
                # Mode "replace" leaves gas_on as False
                if gas_on and electric_on:
                    active_fuel = "both"
                elif gas_on:
                    active_fuel = "gas"
                elif electric_on:
                    active_fuel = "electric"
                # If electric is faulted/disabled during a session, fall back to schedule
                if active_fuel == "none":
                    self._log(dev, LOG_BASIC, "Saving session active but electric unavailable - using normal schedule")
                    gas_on, electric_on, active_fuel = self._pick_scheduled_fuel(
                        t, gas_en, ele_en, gas_avail, ele_avail, scheduled_fuel
                    )
            elif boost_active:
                # Boost: use both if configured (and not faulted)
                if props.get("boostUseBothFuels", True):
                    if gas_en and "gas" not in t["fault_excluded_fuels"]:
                        gas_on = True
                    if ele_en and "electric" not in t["fault_excluded_fuels"]:
                        electric_on = True
                    if gas_on and electric_on:
                        active_fuel = "both"
                    elif gas_on:
                        active_fuel = "gas"
                    elif electric_on:
                        active_fuel = "electric"
                else:
                    # Boost on single fuel - use whatever is scheduled / available
                    gas_on, electric_on, active_fuel = self._pick_scheduled_fuel(
                        t, gas_en, ele_en, gas_avail, ele_avail, scheduled_fuel
                    )
            else:
                # Normal demand - schedule-driven
                gas_on, electric_on, active_fuel = self._pick_scheduled_fuel(
                    t, gas_en, ele_en, gas_avail, ele_avail, scheduled_fuel
                )

            if active_fuel == "none":
                no_fuel_warning = True
                heating_state = "disabled"
                heating_reason = "Heat demanded but no fuel available"
                self._log(dev, LOG_BASIC, heating_reason)
                self._trigger("noFuelAvailable", dev)

        # ===== 11. Stuck-on protection =====
        try:
            max_heat_secs = float(props.get("maxContinuousHeatMins", "240")) * 60
        except ValueError:
            max_heat_secs = 14400
        # 0 or negative means disabled - heating can run indefinitely
        if max_heat_secs > 0 and t["heat_started_at"] and (gas_on or electric_on):
            if now - t["heat_started_at"] > max_heat_secs:
                self._log(dev, LOG_BASIC, f"Stuck-on protection triggered after {max_heat_secs/60:.0f} mins")
                gas_on = False
                electric_on = False
                active_fuel = "none"
                heating_state = "fault"
                heating_reason = "Stuck-on protection triggered"
                if not t["stuck_on_triggered"]:
                    self._trigger("stuckOnProtection", dev)
                    t["stuck_on_triggered"] = True
                self._raise_fault(dev, "Stuck-on protection", faulted_fuel="")

        if not (gas_on or electric_on):
            t["stuck_on_triggered"] = False

        # ===== 12. Apply relays =====
        fuel_changed = (active_fuel != t["current_fuel"])
        if fuel_changed:
            if t["current_fuel"] != "none" and active_fuel != "none":
                self._log(dev, LOG_BASIC, f"Fuel switched: {t['current_fuel']} → {active_fuel}")
                self._trigger("fuelSwitched", dev)
            t["previous_fuel"] = t["current_fuel"]
            t["current_fuel"] = active_fuel
            t["fuel_changed_at"] = now
            # Reset rolling sample buffer on fuel change
            t["samples"] = []
            # Reset fault observation window on fuel change
            t["fault_observation_started_at"] = None

        # Track heat start time
        if (gas_on or electric_on) and t["heat_started_at"] is None:
            t["heat_started_at"] = now
            self._log(dev, LOG_BASIC, f"Heating started ({active_fuel})")
            dev.updateStateOnServer("lastHeatStarted", datetime.now().isoformat())
        elif not (gas_on or electric_on) and t["heat_started_at"] is not None:
            t["heat_started_at"] = None
            self._log(dev, LOG_BASIC, "Heating stopped")
            dev.updateStateOnServer("lastHeatStopped", datetime.now().isoformat())

        # ===== 12b. Sleep gating =====
        # Sleep can suspend one or both fuels. Check expiry first.
        if t.get("sleep_until") and now >= t["sleep_until"]:
            self._log(dev, LOG_BASIC, "Heating sleep expired - resuming")
            t["sleep_source"] = None
            t["sleep_until"] = None
            t["sleep_allow_fallback"] = False
            self._trigger("heatingSleepEnded", dev)

        sleep_src = t.get("sleep_source")
        if sleep_src:
            if sleep_src == "both":
                if gas_on or electric_on:
                    self._log(dev, LOG_DETAILED, "Sleep: blocking all heating (both fuels paused)")
                gas_on = False
                electric_on = False
                active_fuel = "none"
                heating_reason = "Heating paused (sleeping)"
            elif sleep_src == "gas" and gas_on:
                gas_on = False
                if t.get("sleep_allow_fallback") and ele_en and "electric" not in t["fault_excluded_fuels"]:
                    electric_on = True
                    active_fuel = "electric"
                    heating_reason = "Gas paused - using electric instead"
                    self._log(dev, LOG_DETAILED, "Sleep: gas paused, electric taking over")
                else:
                    if electric_on:
                        active_fuel = "electric"
                    else:
                        active_fuel = "none"
                        heating_reason = "Gas paused (sleeping)"
                    self._log(dev, LOG_DETAILED, "Sleep: gas paused, no fallback")
            elif sleep_src == "electric" and electric_on:
                electric_on = False
                if t.get("sleep_allow_fallback") and gas_en and "gas" not in t["fault_excluded_fuels"]:
                    gas_on = True
                    active_fuel = "gas"
                    heating_reason = "Electric paused - using gas instead"
                    self._log(dev, LOG_DETAILED, "Sleep: electric paused, gas taking over")
                else:
                    if gas_on:
                        active_fuel = "gas"
                    else:
                        active_fuel = "none"
                        heating_reason = "Electric paused (sleeping)"
                    self._log(dev, LOG_DETAILED, "Sleep: electric paused, no fallback")

        self._apply_relays(dev, gas_on=gas_on, electric_on=electric_on, reason=heating_reason)

        # ===== 13. Record heat rate sample =====
        if (gas_on or electric_on) and (now - t["fuel_changed_at"] >= FUEL_CHANGE_SETTLE_SECS):
            # Append a sample
            if not t["samples"] or (now - t["samples"][-1][0] >= SAMPLE_INTERVAL):
                t["samples"].append((now, avg_temp, active_fuel))
                # Trim old samples
                t["samples"] = [s for s in t["samples"] if now - s[0] <= SAMPLE_BUFFER_MAX_AGE]
                self._update_heat_rate(dev, t)
                self._log(dev, LOG_DEBUG, f"Heat sample: avg={avg_temp:.2f} fuel={active_fuel} samples_in_buffer={len(t['samples'])}")

        # Periodic flush of learned rates to pluginPrefs (every 5 minutes)
        if now - t.get("learned_last_saved", 0) >= 300:
            self._saveLearnedRates(dev.id, t.get("learned", {}))
            t["learned_last_saved"] = now

        # ===== 13a. Solar status (needed before fault checks) =====
        solar_ok, solar_temp_val = self._update_solar_state(dev, t, top_temp, now)

        # ===== 13b. Draw event detection =====
        self._check_draw_event(dev, t, top_temp, bot_temp, feed_temp, ok_feed,
                                 gas_on, electric_on, now)

        # ===== 13c. Heat-loss rate learning (idle tank) =====
        self._update_heat_loss(dev, t, top_temp, bot_temp, gas_on, electric_on, now)

        # ===== 13d. Legionella cycle tracking =====
        self._update_legionella(dev, t, top_temp, bot_temp, now)

        # ===== 14. Fault detection (heat rate) =====
        self._check_heat_rate_fault(dev, t, gas_on, electric_on, now,
                                     top_temp, bot_temp, target)

        # ===== 14b. Feed sensor fault check (fast gas fault detection) =====
        self._check_feed_fault(dev, t, gas_on, top_temp, feed_configured, ok_feed, feed_temp, feed_age, stale_thresh, now)

        # ===== 15. ETA =====
        eta_mins, eta_time = self._compute_eta(dev, t, avg_temp, target, active_fuel, now)

        # ===== 16. Update all states =====
        boost_remaining = max(0, int(t["boost_ends_at"] - now)) if t["boost_ends_at"] else 0
        boost_ends_str = datetime.fromtimestamp(t["boost_ends_at"]).isoformat() if t["boost_ends_at"] else ""
        forced_ends_str = datetime.fromtimestamp(t["forced_fuel_ends_at"]).isoformat() if t["forced_fuel_ends_at"] else ""

        # If we got here without a sensor fault and a fault was previously sensor-only, see if it can clear
        self._maybe_clear_fault(dev, t)

        updates = [
            {"key": "topTemp", "value": round(top_temp, 2)},
            {"key": "bottomTemp", "value": round(bot_temp, 2)},
            {"key": "averageTemp", "value": round(avg_temp, 2)},
            {"key": "feedTemp", "value": round(feed_temp, 2) if feed_configured and ok_feed else 0.0},
            {"key": "feedHeatingDetected", "value": (feed_configured and ok_feed and gas_on and feed_temp > top_temp)},
            {"key": "activeFuel", "value": active_fuel},
            {"key": "scheduledFuel", "value": scheduled_fuel},
            {"key": "heatingState", "value": heating_state if not t["fault_active"] else "fault"},
            {"key": "heatingReason", "value": heating_reason if not t["fault_active"] else f"FAULT: {t['fault_reason']}"},
            {"key": "boostActive", "value": boost_active},
            {"key": "boostEndsAt", "value": boost_ends_str},
            {"key": "boostRemainingSecs", "value": boost_remaining},
            {"key": "estimatedMinsToTarget", "value": eta_mins},
            {"key": "estimatedTargetTime", "value": eta_time},
            {"key": "resolvedTargetTemp", "value": round(target, 2)},
            {"key": "resolvedMinimumUpperTemp", "value": round(min_upper, 2)},
            {"key": "resolvedMinimumLowerTemp", "value": round(min_lower, 2)},
            {"key": "resolvedMaxSafetyTemp", "value": round(max_safety, 2)},
            {"key": "drawEventDetected", "value": draw_event},
            {"key": "forcedFuel", "value": t["forced_fuel"] or ""},
            {"key": "forcedFuelEndsAt", "value": forced_ends_str},
            {"key": "presenceActive", "value": t["presence_active"]},
            {"key": "savingSessionActive", "value": saving_session_active},
            {"key": "savingSessionMode", "value": saving_session_mode if saving_session_active else ""},
            {"key": "solarActive", "value": t.get("solar_active", False)},
            {"key": "solarTemp", "value": round(solar_temp_val, 2) if solar_ok else 0.0},
            {"key": "drawEventActive", "value": t.get("draw_active", False)},
            {"key": "drawEventLastAt", "value": t.get("draw_last_at") or ""},
            {"key": "sleepActive", "value": t.get("sleep_source") is not None},
            {"key": "sleepSource", "value": t.get("sleep_source") or ""},
            {"key": "sleepEndsAt",
             "value": datetime.fromtimestamp(t["sleep_until"]).isoformat() if t.get("sleep_until") else ""},
        ]
        updates += self._tank_colour_updates(dev, props, {
            "top": (top_temp, True),
            "bottom": (bot_temp, True),
            "average": (avg_temp, True),
            "feed": (feed_temp, feed_configured and ok_feed),
            "solar": (solar_temp_val, solar_ok),
        })
        try:
            dev.updateStatesOnServer(updates)
        except Exception as e:
            self.logger.error(f"[{dev.name}] Error updating states: {e}")
            self._recordError(dev, f"Error updating states: {e}", self._buildTankSnapshot(dev, t))

        self._update_display(dev)
        self._emitTankSnapshot(dev, t)
        self._log(dev, LOG_DEBUG, f"Tick: top={top_temp:.2f} bot={bot_temp:.2f} minU={min_upper:.1f} minL={min_lower:.1f} target={target:.1f} maxSafe={max_safety:.1f} demand={demand} fuel={active_fuel} state={heating_state}")

    # ---------- helpers ----------

    def _pick_scheduled_fuel(self, t, gas_en, ele_en, gas_avail, ele_avail, scheduled_fuel):
        """Decide gas/electric on flags based on schedule, fault exclusion, and fallback."""
        gas_excluded = "gas" in t["fault_excluded_fuels"]
        ele_excluded = "electric" in t["fault_excluded_fuels"]

        # Available and not excluded
        gas_ok = gas_en and gas_avail and not gas_excluded
        ele_ok = ele_en and ele_avail and not ele_excluded

        if gas_ok and ele_ok:
            # Both available simultaneously - pick most recent transition.
            # Simplification: if scheduled_fuel is "both_available", prefer electric (cheap-rate assumption).
            # But user said no default - so honour whichever just became available. Approximation:
            # If we're already on one and both still available, keep going. Otherwise pick electric.
            if t["current_fuel"] == "gas" and gas_ok:
                return True, False, "gas"
            if t["current_fuel"] == "electric" and ele_ok:
                return False, True, "electric"
            # Tie-breaker: electric
            return False, True, "electric"
        if gas_ok:
            return True, False, "gas"
        if ele_ok:
            return False, True, "electric"

        # Nothing available in-schedule. Fallback (if fault excluded one) - we use the other regardless of schedule
        if gas_excluded and ele_en and not ele_excluded:
            return False, True, "electric"
        if ele_excluded and gas_en and not gas_excluded:
            return True, False, "gas"

        return False, False, "none"

    def _read_sensor(self, dev_id_str, state_id):
        """Return (ok, value, age_secs)."""
        if not dev_id_str or not state_id:
            return False, 0.0, 0
        try:
            dev_id = int(dev_id_str)
            d = indigo.devices[dev_id]
            if state_id not in d.states:
                return False, 0.0, 0
            val = d.states[state_id]
            if not isinstance(val, (int, float)):
                try:
                    val = float(val)
                except (ValueError, TypeError):
                    return False, 0.0, 0
            # Age from lastChanged
            age = 0
            try:
                if d.lastChanged:
                    age = (datetime.now() - d.lastChanged).total_seconds()
            except Exception:
                age = 0
            return True, float(val), age
        except (KeyError, ValueError):
            return False, 0.0, 0

    def _resolve_number(self, dev, value_str, default=None):
        """Resolve a number from a string that may contain a %%v:N%% substitution."""
        if not value_str:
            return default
        try:
            substituted = self.substitute(value_str)
            return float(substituted)
        except (ValueError, TypeError) as e:
            self.logger.error(f"[{dev.name}] Could not resolve '{value_str}' to a number: {e}")
            return default

    def _parse_availability(self, s):
        """Parse 'HH:MM-HH:MM,HH:MM-HH:MM' into list of (start_min, end_min) tuples.

        Times are 24h, 00:00 to 23:59. A window where the end is before the start
        is treated as wrapping past midnight and is normalised into two tuples:
        e.g. '05:30-00:30' becomes [(330, 1440), (0, 30)].

        Returns (ok, list, errmsg).
        """
        if not s:
            return True, [], ""
        windows = []
        parts = [p.strip() for p in s.split(",") if p.strip()]
        for p in parts:
            if "-" not in p:
                return False, [], f"Invalid window '{p}' - must be HH:MM-HH:MM"
            start_s, end_s = p.split("-", 1)
            sm = self._hhmm_to_mins(start_s.strip())
            em = self._hhmm_to_mins(end_s.strip())
            if sm is None or em is None:
                return False, [], f"Invalid time in '{p}' - use 00:00 to 23:59"
            if em == sm:
                return False, [], f"Start and end are the same in '{p}'"
            if em < sm:
                # Wrap past midnight: split into [start..1440) and [0..end)
                windows.append((sm, 1440))
                if em > 0:
                    windows.append((0, em))
            else:
                windows.append((sm, em))
        windows.sort()
        # Overlap check within same fuel
        for i in range(1, len(windows)):
            if windows[i][0] < windows[i-1][1]:
                return False, [], "Windows overlap within the same fuel"
        return True, windows, ""

    def _hhmm_to_mins(self, s):
        try:
            parts = s.split(":")
            if len(parts) != 2:
                return None
            h = int(parts[0])
            m = int(parts[1])
            if h < 0 or h > 23 or m < 0 or m > 59:
                return None
            return h * 60 + m
        except ValueError:
            return None

    def _find_coverage_gap(self, windows):
        """Given a list of (start, end) in minutes-of-day, find any gap in 0..1440."""
        if not windows:
            return "No availability windows defined - tank will never heat"
        # Sort by start
        sorted_w = sorted(windows)
        # Merge overlapping
        merged = [list(sorted_w[0])]
        for s, e in sorted_w[1:]:
            if s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        # Check coverage 0..1440
        if merged[0][0] > 0:
            return f"Gap in coverage: 00:00 to {self._mins_to_hhmm(merged[0][0])} has no fuel available"
        for i in range(1, len(merged)):
            if merged[i][0] > merged[i-1][1]:
                return (f"Gap in coverage: {self._mins_to_hhmm(merged[i-1][1])} to "
                        f"{self._mins_to_hhmm(merged[i][0])} has no fuel available")
        if merged[-1][1] < 1440:
            return f"Gap in coverage: {self._mins_to_hhmm(merged[-1][1])} to 24:00 has no fuel available"
        return None

    def _mins_to_hhmm(self, m):
        if m == 1440:
            return "24:00"
        return f"{m // 60:02d}:{m % 60:02d}"

    def _is_now_in_windows(self, s, now_dt):
        """Is now_dt inside any of the windows in availability string s?"""
        ok, windows, _ = self._parse_availability(s)
        if not ok or not windows:
            return False
        mins = now_dt.hour * 60 + now_dt.minute
        for sm, em in windows:
            if sm <= mins < em:
                return True
        return False

    def _get_presence_ids(self, dev):
        """Return list of int device IDs for presence monitoring."""
        raw = dev.ownerProps.get("presenceDevices", [])
        ids = []
        # raw can be a Python list, an indigo.List, or a comma-separated string
        if isinstance(raw, str):
            if raw:
                for x in raw.split(","):
                    try:
                        ids.append(int(x.strip()))
                    except ValueError:
                        pass
        else:
            try:
                for x in raw:
                    try:
                        ids.append(int(x))
                    except (ValueError, TypeError):
                        pass
            except TypeError:
                pass
        return ids

    def _evaluate_presence(self, dev):
        """Return True if presence trigger condition is met."""
        ids = self._get_presence_ids(dev)
        if not ids:
            return False
        logic = dev.ownerProps.get("presenceLogic", "any")
        off_states = []
        for did in ids:
            try:
                d = indigo.devices[did]
                off_states.append(not d.onState)
            except KeyError:
                self._log(dev, LOG_DETAILED, f"Presence device id {did} not found")
        if not off_states:
            return False
        if logic == "all":
            return all(off_states)
        return any(off_states)

    def _apply_relays(self, dev, gas_on, electric_on, reason=""):
        """Set relay states, only if changed (avoid log spam)."""
        props = dev.ownerProps
        gas_en = props.get("gasEnabled", False)
        ele_en = props.get("electricEnabled", False)

        if gas_en:
            gas_relay_id = props.get("gasRelayDevice")
            if gas_relay_id:
                try:
                    gd = indigo.devices[int(gas_relay_id)]
                    if gas_on and not gd.onState:
                        indigo.device.turnOn(gd.id)
                        self._log(dev, LOG_BASIC, f"Gas relay ON ({reason})")
                    elif not gas_on and gd.onState:
                        indigo.device.turnOff(gd.id)
                        self._log(dev, LOG_BASIC, f"Gas relay OFF ({reason})")
                except (KeyError, ValueError) as e:
                    self.logger.error(f"[{dev.name}] Gas relay device error: {e}")

        if ele_en:
            ele_relay_id = props.get("electricRelayDevice")
            if ele_relay_id:
                try:
                    ed = indigo.devices[int(ele_relay_id)]
                    if electric_on and not ed.onState:
                        indigo.device.turnOn(ed.id)
                        self._log(dev, LOG_BASIC, f"Electric relay ON ({reason})")
                    elif not electric_on and ed.onState:
                        indigo.device.turnOff(ed.id)
                        self._log(dev, LOG_BASIC, f"Electric relay OFF ({reason})")
                except (KeyError, ValueError) as e:
                    self.logger.error(f"[{dev.name}] Electric relay device error: {e}")

    def _update_heat_rate(self, dev, t):
        """Compute °C/min over rolling window for current fuel, update EMA in runtime state.

        IMPORTANT: We write learned rates to the runtime dict only, not pluginProps,
        because every replacePluginPropsOnServer call causes Indigo to restart the
        device (Stop/Start cycle) which would bounce the relays. The runtime data
        is periodically flushed to pluginPrefs (a separate Indigo storage that
        doesn't trigger restarts) so it survives plugin reloads.
        """
        if len(t["samples"]) < 2:
            return
        # Filter to current fuel only
        same_fuel = [s for s in t["samples"] if s[2] == t["current_fuel"]]
        if len(same_fuel) < 2:
            return
        # Time span and temp delta
        ts_first, v_first, _ = same_fuel[0]
        ts_last, v_last, _ = same_fuel[-1]
        dt_mins = (ts_last - ts_first) / 60.0
        dv = v_last - v_first
        if dt_mins < 1.0:
            return
        if dv <= 0:
            # Negative or flat - discard (probably draw event)
            return
        rate = dv / dt_mins  # °C/min over the window

        # Update EMA
        fuel = t["current_fuel"]
        if fuel == "gas":
            rate_key, samples_key = "heatRateGas", "heatRateGasSamples"
        elif fuel == "electric":
            rate_key, samples_key = "heatRateElectric", "heatRateElectricSamples"
        elif fuel == "both":
            rate_key, samples_key = "heatRateBoth", "heatRateBothSamples"
        else:
            return

        learned = t["learned"]
        old_rate = float(learned.get(rate_key, 0.0))
        old_samples = int(learned.get(samples_key, 0))

        if old_samples == 0:
            new_rate = rate
        else:
            new_rate = (EMA_ALPHA * rate) + ((1 - EMA_ALPHA) * old_rate)
        new_samples = old_samples + 1

        learned[rate_key] = new_rate
        learned[samples_key] = new_samples
        # Update visible states (informational only - safe to write)
        dev.updateStatesOnServer([
            {"key": rate_key, "value": round(new_rate, 3)},
            {"key": samples_key, "value": new_samples},
        ])

        # Heat rate learned trigger - first time we reach MIN_SAMPLES_FOR_RATE
        if old_samples < MIN_SAMPLES_FOR_RATE <= new_samples:
            self._log(dev, LOG_BASIC, f"Heat rate learned for {fuel}: {new_rate:.3f}°/min")
            self._trigger("heatRateLearned", dev)

    def _check_heat_rate_fault(self, dev, t, gas_on, electric_on, now,
                                 top_temp, bot_temp, target):
        """Detect if current heating is underperforming.

        The threshold is self-calibrating rather than one fixed number for
        every installation: a fuel faults when its actual heat-up rate drops
        below faultRateThresholdPct% of what THIS fuel has actually achieved
        on THIS tank (its learned rate). A tiny absolute floor backstops this
        so a learned rate that has itself drifted very low can't silently
        disable the check.

        Robust to:
        - Hot water draws (suspended for drawSuspendMins after detection)
        - Saturation (skipped when relevant sensor is within saturationGap of target)
        - Stratification (skipped when |top - bottom| > stratificationThreshold)
        - Solar input (if solar is active, fault thresholds loosen)
        - Recent fuel transition (skip for first window after switching)
        - Heat-source internal thermostat cutoffs (if user declared gasCutoffTemp
          / electricCutoffTemp, skip when sensor near the heat source reaches it)

        Also measures rate against the correct sensor for the active fuel:
        - Gas heats from bottom (typical) -> measure bottom sensor
        - Electric heats from middle -> measure averaged temp
        - "Top" heat source -> measure top sensor
        - "Throughout" -> measure averaged temp
        """
        if not dev.ownerProps.get("faultDetectionEnabled", True):
            return
        if not (gas_on or electric_on):
            t["fault_observation_started_at"] = None
            return

        fuel = t["current_fuel"]
        if fuel == "none":
            return
        learned = t.get("learned", {})

        # Need an established rate baseline
        if fuel == "gas":
            samples = int(learned.get("heatRateGasSamples", 0))
        elif fuel == "electric":
            samples = int(learned.get("heatRateElectricSamples", 0))
        elif fuel == "both":
            samples = int(learned.get("heatRateBothSamples", 0))
        else:
            return
        if samples < MIN_SAMPLES_FOR_RATE:
            return

        # Guard: skip during/after a draw event
        if t.get("draw_event_until", 0) > now:
            self._log(dev, LOG_DETAILED,
                      f"Skipping rate fault check - draw event suspending until "
                      f"{int((t['draw_event_until'] - now))}s remain")
            t["fault_observation_started_at"] = None
            return

        # Guard: skip if solar is contributing (interpretation hard)
        if t.get("solar_active", False):
            self._log(dev, LOG_DETAILED, "Skipping rate fault check - solar input active")
            t["fault_observation_started_at"] = None
            return

        # Guard: skip if recent fuel transition (give the new fuel time to take effect)
        try:
            settle_secs = float(dev.ownerProps.get("faultDetectionWindow", "15")) * 60
        except (ValueError, TypeError):
            settle_secs = 900
        if now - t.get("fuel_changed_at", 0) < settle_secs:
            return

        # Determine which sensor matters for the active fuel
        if fuel == "gas":
            heats_from = dev.ownerProps.get("gasHeatsFrom", "bottom")
        elif fuel == "electric":
            heats_from = dev.ownerProps.get("electricHeatsFrom", "middle")
        else:  # both
            heats_from = "throughout"

        # Pick the right sensor reading and "approach to target" measurement
        if heats_from == "bottom":
            relevant_temp = bot_temp
            sensor_label = "bottom"
        elif heats_from == "top":
            relevant_temp = top_temp
            sensor_label = "top"
        elif heats_from == "middle":
            # Middle is best approximated by averaging the two sensors
            relevant_temp = (top_temp + bot_temp) / 2.0
            sensor_label = "average"
        else:  # throughout
            relevant_temp = (top_temp + bot_temp) / 2.0
            sensor_label = "average"

        # Guard: heat source internal thermostat cutoff - if the user has declared
        # a cutoff temperature, check the sensor closest to the heat source against
        # it. If that sensor is at or above the cutoff, the heat source is likely
        # shut off internally even though we're calling for it - skip the fault.
        cutoff_field = "gasCutoffTemp" if fuel == "gas" else "electricCutoffTemp" if fuel == "electric" else None
        if cutoff_field:
            cutoff_raw = dev.ownerProps.get(cutoff_field, "")
            if isinstance(cutoff_raw, str):
                cutoff_raw = cutoff_raw.strip()
            if cutoff_raw != "" and cutoff_raw is not None:
                try:
                    cutoff_temp = float(cutoff_raw)
                except (ValueError, TypeError):
                    cutoff_temp = None
                if cutoff_temp is not None:
                    # The cutoff is best detected at the sensor nearest the heat source
                    if heats_from == "bottom":
                        cutoff_sensor_temp = bot_temp
                        cutoff_sensor_label = "bottom"
                    elif heats_from == "top":
                        cutoff_sensor_temp = top_temp
                        cutoff_sensor_label = "top"
                    elif heats_from == "middle":
                        # Element protrudes into mid-upper water, top sensor sees the localised heat first
                        cutoff_sensor_temp = top_temp
                        cutoff_sensor_label = "top"
                    else:  # throughout
                        cutoff_sensor_temp = max(top_temp, bot_temp)
                        cutoff_sensor_label = "max"
                    if cutoff_sensor_temp >= cutoff_temp:
                        self._log(dev, LOG_DETAILED,
                                  f"Skipping rate fault check - {cutoff_sensor_label} sensor "
                                  f"{cutoff_sensor_temp:.1f}° at/above declared {fuel} cutoff "
                                  f"{cutoff_temp:.1f}° (heat source likely shut off internally)")
                        t["fault_observation_started_at"] = None
                        return

        # Guard: saturation - if the relevant sensor is near target, rate naturally low
        try:
            sat_gap = float(dev.ownerProps.get("saturationGap", "3"))
        except (ValueError, TypeError):
            sat_gap = 3.0
        if relevant_temp >= target - sat_gap:
            self._log(dev, LOG_DETAILED,
                      f"Skipping rate fault check - {sensor_label} {relevant_temp:.1f}° "
                      f"within {sat_gap:.1f}° of target {target:.1f}° (saturation phase)")
            t["fault_observation_started_at"] = None
            return

        # Guard: stratification - rate measurements unreliable in transient state
        try:
            strat_thresh = float(dev.ownerProps.get("stratificationThreshold", "15"))
        except (ValueError, TypeError):
            strat_thresh = 15.0
        if abs(top_temp - bot_temp) > strat_thresh:
            # Stratification is OK if the relevant sensor is the leading one
            # (i.e. heating from there). Otherwise the trailing sensor's rate is unreliable.
            if heats_from == "bottom" and bot_temp < top_temp - strat_thresh:
                # Bottom is lagging behind top (boiler heating from below, top is already hot)
                # The bottom WILL be slow because all heat going in is mixing with cold mass
                self._log(dev, LOG_DETAILED,
                          f"Skipping rate fault check - tank stratified "
                          f"(top {top_temp:.1f}° vs bottom {bot_temp:.1f}°)")
                t["fault_observation_started_at"] = None
                return
            if heats_from == "top" and top_temp < bot_temp - strat_thresh:
                self._log(dev, LOG_DETAILED,
                          f"Skipping rate fault check - top sensor lagging")
                t["fault_observation_started_at"] = None
                return

        # Self-calibrating threshold: fault when actual rate falls below a
        # percentage of what THIS fuel has actually achieved on THIS tank,
        # rather than one fixed number that may not suit every tank's physical
        # heat-up performance (a 65L cylinder and a 300L cylinder don't heat
        # at remotely similar rates). The absolute floor is a backstop so a
        # learned rate that has itself drifted very low can't silently
        # disable the check.
        if fuel == "gas":
            learned_rate = float(learned.get("heatRateGas", 0.0))
        elif fuel == "electric":
            learned_rate = float(learned.get("heatRateElectric", 0.0))
        else:  # both
            learned_rate = float(learned.get("heatRateBoth", 0.0))

        try:
            abs_floor = float(dev.ownerProps.get("faultMinExpectedRate", "0.01"))
        except (ValueError, TypeError):
            abs_floor = 0.01
        try:
            pct_threshold = float(dev.ownerProps.get("faultRateThresholdPct", "30"))
        except (ValueError, TypeError):
            pct_threshold = 30.0
        if pct_threshold < 0:
            pct_threshold = 0.0

        relative_threshold = (learned_rate * pct_threshold / 100.0) if learned_rate > 0 else 0.0
        min_rate = max(abs_floor, relative_threshold)

        try:
            window_mins = float(dev.ownerProps.get("faultDetectionWindow", "15"))
        except ValueError:
            window_mins = 15

        if t["fault_observation_started_at"] is None:
            t["fault_observation_started_at"] = now
            return

        if now - t["fault_observation_started_at"] < window_mins * 60:
            return  # Still observing

        # Window elapsed - compute actual rate against the relevant sensor.
        # Walk back through sample history finding samples for this fuel,
        # within the window. The "rate" is the slope of the relevant sensor.
        # Our samples store (timestamp, avg_temp, fuel) but we need the sensor
        # value. We'll re-build that from the rolling sensor histories.
        cutoff = now - (window_mins * 60)
        # Pick the sensor history that matches our heats_from
        if heats_from == "bottom":
            history = t["sensor_value_history"].get("bottom", [])
        elif heats_from == "top":
            history = t["sensor_value_history"].get("top", [])
        else:
            # For middle/throughout, build a synthetic average history from
            # whichever timestamps are common to both sensors
            top_hist = {ts: v for ts, v in t["sensor_value_history"].get("top", [])}
            bot_hist = t["sensor_value_history"].get("bottom", [])
            history = []
            for ts, v in bot_hist:
                if ts in top_hist:
                    history.append((ts, (v + top_hist[ts]) / 2.0))

        recent = [(ts, v) for ts, v in history if ts >= cutoff]
        if len(recent) < 2:
            return

        ts_first, v_first = recent[0]
        ts_last, v_last = recent[-1]
        dt = (ts_last - ts_first) / 60.0
        if dt < 1.0:
            return
        actual_rate = (v_last - v_first) / dt

        if actual_rate < min_rate:
            self._raise_fault(
                dev,
                f"{fuel.capitalize()} heating below expected rate "
                f"({actual_rate:.3f} < {min_rate:.3f}°/min on {sensor_label} sensor - "
                f"{pct_threshold:.0f}% of learned {learned_rate:.3f}°/min, floor {abs_floor:.3f})",
                faulted_fuel=fuel)
            t["fault_excluded_fuels"].add(fuel)
            if dev.ownerProps.get("faultFallbackEnabled", True):
                self._log(dev, LOG_BASIC, f"Activating fuel fallback (excluding {fuel})")
                self._trigger("fuelFallbackActivated", dev)
            t["fault_observation_started_at"] = None

    def _check_draw_event(self, dev, t, top_temp, bot_temp, feed_temp, ok_feed,
                            gas_on, electric_on, now):
        """Detect when hot water is being drawn off.

        Signature: rapid cooling of one or more sensors despite either no fuel
        being on, or fuel being on but the tank dropping in temp anyway. The
        feed sensor (mixed flow) is the most diagnostic - it cools fast when
        cold water replaces hot at the tap inlet.

        When a draw is detected:
        - Sets t["draw_active"] = True
        - Sets t["draw_event_until"] = now + drawSuspendMins * 60 (rate-fault check
          is suspended while this is in the future)
        - Updates timestamps for trigger firing
        """
        if not dev.ownerProps.get("drawDetectionEnabled", True):
            return
        try:
            cool_rate = float(dev.ownerProps.get("drawCoolingRate", "0.3"))
        except (ValueError, TypeError):
            cool_rate = 0.3
        try:
            suspend_mins = float(dev.ownerProps.get("drawSuspendMins", "10"))
        except (ValueError, TypeError):
            suspend_mins = 10.0

        # Use top+avg sensor histories to compute recent rate over last ~60s
        WINDOW_SECS = 90
        cutoff = now - WINDOW_SECS

        # The most reliable signal is rapid cooling of any sensor;
        # we test top, bottom, and feed (if available).
        sensors_to_check = []
        for name in ("top", "bottom", "feed"):
            hist = t["sensor_value_history"].get(name, [])
            recent = [(ts, v) for ts, v in hist if ts >= cutoff]
            if len(recent) >= 2:
                sensors_to_check.append((name, recent))

        any_dropping = False
        worst_drop_name = ""
        worst_drop_rate = 0.0
        for name, recent in sensors_to_check:
            ts_first, v_first = recent[0]
            ts_last, v_last = recent[-1]
            dt = (ts_last - ts_first) / 60.0
            if dt < 0.3:
                continue
            rate = (v_last - v_first) / dt  # negative if cooling
            if rate < -cool_rate:
                any_dropping = True
                if rate < worst_drop_rate:
                    worst_drop_rate = rate
                    worst_drop_name = name

        was_active = t.get("draw_active", False)
        if any_dropping:
            if not was_active:
                self._log(dev, LOG_BASIC,
                          f"Hot water draw detected ({worst_drop_name} cooling at "
                          f"{worst_drop_rate:.2f}°/min) - suspending fault check for "
                          f"{suspend_mins:.0f} min")
                t["draw_active"] = True
                t["draw_last_at"] = datetime.now().isoformat()
                self._trigger("drawEventStarted", dev)
            # Refresh the suspend window with each observation of drop
            t["draw_event_until"] = now + suspend_mins * 60
        else:
            # Not currently dropping - but draw_event_until may still be in future
            if was_active and now >= t.get("draw_event_until", 0):
                # Suspend window has elapsed
                t["draw_active"] = False
                self._log(dev, LOG_BASIC, "Hot water draw ended - rate fault check resumes")
                self._trigger("drawEventEnded", dev)

    # Matches "min-max:colour" or "min-max=colour", tolerant of spacing and
    # negative numbers (e.g. "-10 - -5 : verycold").
    _COLOUR_RANGE_RE = re.compile(
        r'^\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*[:=]\s*(.+?)\s*$'
    )

    def _parse_colour_ranges(self, ranges_str):
        """Parse a 'min-max:colour' per line (or comma-separated) config string
        into a list of (lo, hi, colour) tuples. Invalid lines are skipped
        silently - this is a soft config field, not worth failing a tick over.
        """
        ranges = []
        if not ranges_str:
            return ranges
        for raw_line in ranges_str.replace(",", "\n").split("\n"):
            line = raw_line.strip()
            if not line:
                continue
            m = self._COLOUR_RANGE_RE.match(line)
            if not m:
                continue
            try:
                lo = float(m.group(1))
                hi = float(m.group(2))
            except (ValueError, TypeError):
                continue
            colour = m.group(3).strip()
            if not colour:
                continue
            if lo > hi:
                lo, hi = hi, lo
            ranges.append((lo, hi, colour))
        return ranges

    def _colour_for_value(self, value, ranges):
        """Return the colour for value given parsed (lo, hi, colour) ranges.
        A value inside a range returns that range's colour. A value outside
        every range clamps to the colour of the nearest range (by distance
        to its nearest edge) rather than returning blank.
        """
        if not ranges:
            return ""
        best_colour = ""
        best_dist = None
        for lo, hi, colour in ranges:
            if lo <= value <= hi:
                return colour
            dist = (lo - value) if value < lo else (value - hi)
            if best_dist is None or dist < best_dist:
                best_dist = dist
                best_colour = colour
        return best_colour

    def _tank_colour_updates(self, dev, props, sensor_values):
        """Build Int + colour state updates for the tank's temperature sensors.

        sensor_values: dict of name -> (value, available), e.g.
          {"top": (62.3, True), "bottom": (28.0, True), "feed": (0.0, False)}
        name must be one of: top, bottom, average, feed, solar - matching both
        the <name>ColourRanges config field and the <name>TempInt / <name>BgColour
        states.
        """
        updates = []
        for name, (value, available) in sensor_values.items():
            int_key = f"{name}TempInt"
            colour_key = f"{name}BgColour"
            if not available:
                updates.append({"key": int_key, "value": 0})
                updates.append({"key": colour_key, "value": ""})
                continue
            int_val = int(round(value))
            ranges = self._parse_colour_ranges(props.get(f"{name}ColourRanges", ""))
            colour = self._colour_for_value(int_val, ranges)
            updates.append({"key": int_key, "value": int_val})
            updates.append({"key": colour_key, "value": colour})
        return updates

    def _update_solar_state(self, dev, t, top_temp, now):
        """Determine if solar is currently contributing heat.

        If solarEnabled is off, solar_active is always False.
        Otherwise:
        - If a solar sensor is configured, "active" when sensor > solarActiveMinTemp
        - If no sensor, fall back to "we don't know" but err on the side of yes
          when the tank is rising without any fuel on (caller still decides
          how to use it).
        """
        if not dev.ownerProps.get("solarEnabled", False):
            t["solar_active"] = False
            return False, 0.0
        sensor_dev = dev.ownerProps.get("solarSensorDevice")
        sensor_state = dev.ownerProps.get("solarSensorState")
        try:
            min_active = float(dev.ownerProps.get("solarActiveMinTemp", "40"))
        except (ValueError, TypeError):
            min_active = 40.0

        if sensor_dev and sensor_state:
            ok, val, _ = self._read_sensor(sensor_dev, sensor_state)
            if ok:
                t["solar_active"] = (val >= min_active)
                return True, val
        # No sensor configured but solar enabled - we can't be certain.
        # Be conservative: assume not active so we still fault check.
        t["solar_active"] = False
        return False, 0.0

    def _update_heat_loss(self, dev, t, top_temp, bot_temp, gas_on, electric_on, now):
        """Learn heat-loss rate when tank is idle (no fuel, no draw, no solar).

        Stored in the learned dict under heatRateLoss / heatRateLossSamples.
        Samples are collected over rolling windows when conditions are right.
        """
        # Only learn when truly idle
        if gas_on or electric_on:
            t["loss_samples_buffer"] = []
            t["loss_observation_started_at"] = None
            return
        if t.get("draw_event_until", 0) > now:
            t["loss_samples_buffer"] = []
            t["loss_observation_started_at"] = None
            return
        if t.get("solar_active", False):
            t["loss_samples_buffer"] = []
            t["loss_observation_started_at"] = None
            return

        avg_temp = (top_temp + bot_temp) / 2.0
        t["loss_samples_buffer"].append((now, avg_temp))
        # Trim to last 30 minutes
        cutoff = now - 1800
        t["loss_samples_buffer"] = [(ts, v) for ts, v in t["loss_samples_buffer"] if ts >= cutoff]

        # Need at least 10 mins of data
        if len(t["loss_samples_buffer"]) < 4:
            return
        ts_first, v_first = t["loss_samples_buffer"][0]
        ts_last, v_last = t["loss_samples_buffer"][-1]
        dt = (ts_last - ts_first) / 60.0
        if dt < 10.0:
            return

        # Compute loss rate (should be negative or zero)
        rate = (v_last - v_first) / dt
        if rate >= 0:
            # Tank is warming without fuel - shouldn't happen unless solar
            # we didn't detect. Discard this sample.
            return

        loss_rate = abs(rate)  # store as positive number

        learned = t["learned"]
        old_rate = float(learned.get("heatRateLoss", 0.0))
        old_samples = int(learned.get("heatRateLossSamples", 0))
        if old_samples == 0:
            new_rate = loss_rate
        else:
            new_rate = (EMA_ALPHA * loss_rate) + ((1 - EMA_ALPHA) * old_rate)
        learned["heatRateLoss"] = new_rate
        learned["heatRateLossSamples"] = old_samples + 1
        dev.updateStatesOnServer([
            {"key": "heatRateLoss", "value": round(new_rate, 4)},
            {"key": "heatRateLossSamples", "value": old_samples + 1},
        ])
        # Reset buffer to start a fresh window
        t["loss_samples_buffer"] = []

    def _update_legionella(self, dev, t, top_temp, bot_temp, now):
        """Track when the tank has had a full Legionella cycle.

        Definition: BOTH sensors above 60°C continuously for at least 1 hour.
        This kills Legionella throughout the tank.
        """
        LEGIONELLA_TEMP = 60.0
        LEGIONELLA_DURATION = 3600.0  # 1 hour

        both_hot = (top_temp >= LEGIONELLA_TEMP and bot_temp >= LEGIONELLA_TEMP)
        if both_hot:
            if t["legionella_cycle_start"] is None:
                t["legionella_cycle_start"] = now
                t["legionella_in_progress"] = True
                dev.updateStateOnServer("legionellaCycleInProgress", True)
            elif now - t["legionella_cycle_start"] >= LEGIONELLA_DURATION:
                # Cycle completed
                if t["legionella_in_progress"]:
                    ts_iso = datetime.now().isoformat()
                    t["legionella_last_at"] = ts_iso
                    t["legionella_in_progress"] = False
                    t["learned"]["legionellaLastAt"] = ts_iso
                    self._saveLearnedRates(dev.id, t["learned"])
                    dev.updateStatesOnServer([
                        {"key": "legionellaLastAt", "value": ts_iso},
                        {"key": "legionellaDaysSince", "value": 0},
                        {"key": "legionellaCycleInProgress", "value": False},
                    ])
                    self._log(dev, LOG_BASIC, "Legionella cycle completed (both sensors >60° for 1 hour)")
                    self._trigger("legionellaCycleCompleted", dev)
        else:
            # Not both hot - reset cycle tracking
            if t["legionella_in_progress"]:
                t["legionella_in_progress"] = False
                dev.updateStateOnServer("legionellaCycleInProgress", False)
            t["legionella_cycle_start"] = None

        # Update days-since
        last_at = t.get("legionella_last_at")
        if last_at:
            try:
                last_dt = datetime.fromisoformat(last_at)
                days_since = (datetime.now() - last_dt).days
                dev.updateStateOnServer("legionellaDaysSince", days_since)
                # Trigger if overdue (>7 days since)
                if days_since > 7 and not t.get("_legionella_overdue_fired"):
                    self._trigger("legionellaOverdue", dev)
                    t["_legionella_overdue_fired"] = True
                elif days_since <= 7:
                    t["_legionella_overdue_fired"] = False
            except (ValueError, TypeError):
                pass

    def _check_feed_fault(self, dev, t, gas_on, top_temp, feed_configured, ok_feed, feed_temp, feed_age, stale_thresh, now):
        """Fast gas fault detection using the feed sensor.

        Rise-based logic: when gas comes on, capture the baseline feed temp.
        While gas is on, track the peak feed temp seen. After the settle period,
        check that the feed has risen by at least `feedMinRise` degrees. If it
        has, the boiler is clearly firing (even if it hasn't reached the
        absolute hot threshold yet) - no fault. If it hasn't, the boiler
        probably isn't firing - fault.

        The boiler is also declared "definitely firing" any time feed exceeds
        feedMinHotTemp during the call, at which point no further check is done.
        """
        # Track gas-on duration and baseline
        if gas_on:
            if t["gas_on_since"] is None:
                t["gas_on_since"] = now
                t["feed_at_gas_on"] = feed_temp if ok_feed else None
                t["feed_peak_during_call"] = feed_temp if ok_feed else None
                t["feed_observation_started_at"] = None
                self._log(dev, LOG_DETAILED,
                          f"Gas on - feed baseline {feed_temp:.1f}°" if ok_feed else "Gas on - feed sensor unreadable")
        else:
            t["gas_on_since"] = None
            t["feed_at_gas_on"] = None
            t["feed_peak_during_call"] = None
            t["feed_observation_started_at"] = None
            return

        if not dev.ownerProps.get("faultDetectionEnabled", True):
            return
        if not dev.ownerProps.get("feedFaultEnabled", True):
            return
        if not feed_configured:
            return  # User hasn't configured a feed sensor - nothing to check
        if "gas" in t["fault_excluded_fuels"]:
            return  # Already faulted

        # Feed sensor must be readable and fresh
        if not ok_feed:
            self._log(dev, LOG_DETAILED, "Feed sensor unreadable - skipping feed fault check")
            return
        if feed_age > stale_thresh:
            self._log(dev, LOG_DETAILED, f"Feed sensor stale ({int(feed_age/60)} mins) - skipping feed fault check")
            return

        # Update peak tracking
        if t["feed_peak_during_call"] is None or feed_temp > t["feed_peak_during_call"]:
            t["feed_peak_during_call"] = feed_temp

        try:
            settle_mins = float(dev.ownerProps.get("feedSettleMins", "3"))
        except ValueError:
            settle_mins = 3.0
        try:
            min_hot = float(dev.ownerProps.get("feedMinHotTemp", "40"))
        except ValueError:
            min_hot = 40.0
        try:
            min_rise = float(dev.ownerProps.get("feedMinRise", "10"))
        except ValueError:
            min_rise = 10.0

        # If feed has reached the hot threshold at any point, boiler is clearly
        # firing - no fault possible for this call
        if t["feed_peak_during_call"] is not None and t["feed_peak_during_call"] >= min_hot:
            return

        # Wait for settle time before evaluating
        if now - t["gas_on_since"] < settle_mins * 60:
            return

        # Past settle time - check the rise
        baseline = t.get("feed_at_gas_on")
        if baseline is None:
            # Couldn't capture baseline (sensor was unreadable at gas-on); use peak so far
            # to be defensive. Without a baseline we fall back to absolute check.
            if feed_temp < min_hot:
                reason = (f"Gas boiler not firing - feed {feed_temp:.1f}° below hot threshold "
                          f"{min_hot:.1f}° (no baseline captured)")
                self._raise_fault(dev, reason, faulted_fuel="gas")
                t["fault_excluded_fuels"].add("gas")
                if dev.ownerProps.get("faultFallbackEnabled", True):
                    self._log(dev, LOG_BASIC, "Activating fuel fallback to electric (gas boiler not firing)")
                    self._trigger("fuelFallbackActivated", dev)
                t["gas_on_since"] = None
            return

        rise = t["feed_peak_during_call"] - baseline

        # Sufficient rise = boiler is firing, even if temp isn't fully up yet
        if rise >= min_rise:
            # All good - boiler firing
            self._log(dev, LOG_DETAILED,
                      f"Feed risen {rise:.1f}° from baseline {baseline:.1f}° to {t['feed_peak_during_call']:.1f}° "
                      f"(min rise {min_rise:.1f}°) - boiler firing")
            return

        # Start (or continue) an observation window
        if t["feed_observation_started_at"] is None:
            t["feed_observation_started_at"] = now
            self._log(dev, LOG_BASIC,
                      f"Feed has only risen {rise:.1f}° (baseline {baseline:.1f}° → peak "
                      f"{t['feed_peak_during_call']:.1f}°) after {settle_mins:.0f} min settle - "
                      f"observing for further rise")
            return

        # Allow another minute of observation per tick before faulting
        observation_secs = now - t["feed_observation_started_at"]
        # Re-check rise on each tick during observation
        if observation_secs < 60:
            return  # keep waiting

        # Observation window has passed and rise still insufficient
        reason = (f"Gas boiler not firing - feed only risen {rise:.1f}° from baseline "
                  f"{baseline:.1f}° (peak {t['feed_peak_during_call']:.1f}°) after "
                  f"{settle_mins:.0f} min settle + {observation_secs/60:.0f} min observation. "
                  f"Expected at least {min_rise:.1f}° rise.")
        self._raise_fault(dev, reason, faulted_fuel="gas")
        t["fault_excluded_fuels"].add("gas")
        if dev.ownerProps.get("faultFallbackEnabled", True):
            self._log(dev, LOG_BASIC, "Activating fuel fallback to electric (gas boiler not firing)")
            self._trigger("fuelFallbackActivated", dev)
        t["gas_on_since"] = None

    def _check_value_stuck(self, dev, t, sensor_name, value, now):
        """Detect a sensor whose value hasn't changed at all over the window.

        Indigo's lastChanged timestamp can keep updating even if the value
        repeats - this catches a different failure mode from the staleness
        check (which uses lastChanged).
        """
        try:
            window_mins = float(dev.ownerProps.get("sensorValueStuckMins", "60"))
        except ValueError:
            window_mins = 60.0
        if window_mins <= 0:
            return  # Disabled

        history = t["sensor_value_history"].get(sensor_name, [])
        history.append((now, value))
        # Trim to window
        cutoff = now - (window_mins * 60)
        history = [(ts, v) for (ts, v) in history if ts >= cutoff]
        t["sensor_value_history"][sensor_name] = history

        # Need enough span to make a judgement
        if len(history) < 2:
            return
        span_secs = history[-1][0] - history[0][0]
        if span_secs < window_mins * 60:
            return  # Not yet enough history

        # Check if any change at all across the window
        values = [v for (_, v) in history]
        if max(values) == min(values):
            reason = f"{sensor_name.capitalize()} sensor value stuck at {value:.2f}° for {window_mins:.0f}+ mins"
            self._raise_fault(dev, reason, faulted_fuel="")
            # Reset history so we don't repeatedly raise the same fault if it's
            # already raised. The fault clear logic will handle recovery.
            t["sensor_value_history"][sensor_name] = []

    def _raise_fault(self, dev, reason, faulted_fuel=""):
        t = self.tanks.get(dev.id)
        if not t:
            return
        if t["fault_active"] and t["fault_reason"] == reason:
            return  # Already in this fault state
        t["fault_active"] = True
        t["fault_reason"] = reason
        t["faulted_fuel"] = faulted_fuel
        t["fault_consecutive_clear_ticks"] = 0
        dev.updateStatesOnServer([
            {"key": "faultActive", "value": True},
            {"key": "faultReason", "value": reason},
            {"key": "faultedFuel", "value": faulted_fuel},
        ])
        self.logger.error(f"[{dev.name}] FAULT: {reason}")
        self._recordError(dev, f"FAULT: {reason}", self._buildTankSnapshot(dev, t))
        self._trigger("faultDetected", dev)

    def _maybe_clear_fault(self, dev, t):
        """Auto-clear faults that have resolved for N consecutive ticks.

        Sensor unreadable / stale / stuck-on faults auto-clear once the
        underlying condition resolves. Heat rate faults and value-stuck
        faults need manual clearing (the latter because we wipe history
        when raising it, so there's no fresh signal to detect recovery).
        """
        if not t["fault_active"]:
            return
        sensor_faults = ("Top sensor unreadable", "Bottom sensor unreadable",
                         "Feed sensor unreadable", "Top sensor stale",
                         "Bottom sensor stale", "Feed sensor stale",
                         "Stuck-on")
        is_auto_clearable = any(t["fault_reason"].startswith(p) for p in sensor_faults)
        if is_auto_clearable:
            t["fault_consecutive_clear_ticks"] += 1
            if t["fault_consecutive_clear_ticks"] >= FAULT_CLEAR_TICKS:
                self._log(dev, LOG_BASIC, f"Fault auto-cleared: {t['fault_reason']}")
                t["fault_active"] = False
                t["fault_reason"] = ""
                t["faulted_fuel"] = ""
                t["fault_consecutive_clear_ticks"] = 0
                dev.updateStatesOnServer([
                    {"key": "faultActive", "value": False},
                    {"key": "faultReason", "value": ""},
                    {"key": "faultedFuel", "value": ""},
                ])
                self._trigger("faultCleared", dev)

    def _compute_eta(self, dev, t, avg_temp, target, fuel, now):
        if fuel == "none":
            return -1, ""
        if avg_temp >= target:
            return 0, ""
        if now < t.get("draw_event_until", 0):
            return -1, ""
        # Get rate for current fuel from runtime learned dict
        learned = t.get("learned", {})
        if fuel == "gas":
            rate = float(learned.get("heatRateGas", 0.0))
            samples = int(learned.get("heatRateGasSamples", 0))
        elif fuel == "electric":
            rate = float(learned.get("heatRateElectric", 0.0))
            samples = int(learned.get("heatRateElectricSamples", 0))
        elif fuel == "both":
            rate = float(learned.get("heatRateBoth", 0.0))
            samples = int(learned.get("heatRateBothSamples", 0))
        else:
            return -1, ""
        if samples < MIN_SAMPLES_FOR_RATE or rate <= 0:
            return -1, ""
        mins = (target - avg_temp) / rate
        if mins < 0 or mins > 1440:
            return -1, ""
        target_dt = datetime.now() + timedelta(minutes=mins)
        return int(round(mins)), target_dt.isoformat()

    def _recalculate_eta(self, dev, force=False):
        t = self.tanks.get(dev.id)
        if not t:
            return
        avg = dev.states.get("averageTemp", 0)
        target = dev.states.get("resolvedTargetTemp", 55)
        fuel = t["current_fuel"]
        mins, target_time = self._compute_eta(dev, t, avg, target, fuel, time.time())
        dev.updateStatesOnServer([
            {"key": "estimatedMinsToTarget", "value": mins},
            {"key": "estimatedTargetTime", "value": target_time},
        ])
        self._log(dev, LOG_DETAILED, f"ETA recalculated: {mins} mins")

    def _update_display(self, dev):
        """Update the device's UI display state."""
        try:
            avg = dev.states.get("averageTemp", 0)
            state = dev.states.get("heatingState", "idle")
            fuel = dev.states.get("activeFuel", "none")
            units = dev.ownerProps.get("tempUnits", "C")
            unit_sym = "°C" if units == "C" else "°F"
            if state == "idle":
                display = f"{avg:.1f}{unit_sym} - idle"
            elif state == "disabled":
                display = "Auto off"
            elif state == "fault":
                display = f"{avg:.1f}{unit_sym} - FAULT"
            else:
                state_label = {
                    "heating": "heating",
                    "boosting": "boost",
                    "presence_heating": "presence",
                    "saving_session": "session",
                }.get(state, state)
                if fuel == "none":
                    display = f"{avg:.1f}{unit_sym} - {state_label}"
                else:
                    display = f"{avg:.1f}{unit_sym} - {state_label} ({fuel})"
            dev.updateStateOnServer("statusDisplay", display, uiValue=display)
            # Also update the on/off UI label - shows in Indigo's main device list
            self._update_on_off_ui(dev)
        except Exception as e:
            self.logger.error(f"[{dev.name}] Error updating display: {e}")

    def _update_on_off_ui(self, dev):
        """Override the default 'on'/'off' label on a relay-type tank device with
        the user-facing semantics:
          - 'Manual' if auto mode is off (dev.onState == False)
          - 'Auto / On' if auto mode is on AND a fuel is actively heating
          - 'Auto / Off' if auto mode is on but nothing is heating right now
        """
        try:
            if not dev.onState:
                ui = "Manual"
            else:
                # In auto mode - check whether any fuel is currently on
                active_fuel = dev.states.get("activeFuel", "none")
                # activeFuel can be "gas", "electric", "both", or "none"
                if active_fuel and active_fuel != "none":
                    ui = "Auto / On"
                else:
                    ui = "Auto / Off"
            dev.updateStateOnServer("onOffState", dev.onState, uiValue=ui)
        except Exception as e:
            self.logger.error(f"[{dev.name}] Error updating on/off UI: {e}")

    def _trigger(self, event_type, dev):
        """Fire an Indigo trigger for this device + event."""
        try:
            for trigger in indigo.triggers.iter("self"):
                if trigger.pluginTypeId != event_type:
                    continue
                if not trigger.enabled:
                    continue
                trig_dev_id = trigger.pluginProps.get("deviceId", "")
                if trig_dev_id and str(dev.id) != str(trig_dev_id):
                    continue
                indigo.trigger.execute(trigger)
        except Exception as e:
            self.logger.error(f"Error firing trigger '{event_type}': {e}")

    # =========================================================================
    # ZONE LOGIC
    # =========================================================================

    def _get_zone_trv_ids(self, dev):
        """Return list of int TRV device IDs configured for this zone."""
        raw = dev.ownerProps.get("trvDevices", [])
        ids = []
        # raw can be a Python list, an indigo.List, or a comma-separated string.
        # All except string are iterable, so try iteration first; fall back to string parsing.
        if isinstance(raw, str):
            if raw:
                for x in raw.split(","):
                    try:
                        ids.append(int(x.strip()))
                    except ValueError:
                        pass
        else:
            try:
                for x in raw:
                    try:
                        ids.append(int(x))
                    except (ValueError, TypeError):
                        pass
            except TypeError:
                pass  # not iterable
        return ids

    def _evaluate_trv(self, trv, hysteresis, was_calling):
        """Determine if a single TRV is calling for heat.

        Returns (is_calling, setpoint_minus_temp, reason_string).

        Calling logic:
          - TRV must be enabled
          - hvacOperationMode must not be Off, Cool, or ProgramCool
          - Must have valid setpointHeat and temperatureInput1
          - is_calling: temp < setpoint - hysteresis (start) or temp < setpoint (continue)
        """
        if not trv.enabled:
            return False, 0.0, "disabled"

        states = trv.states
        if "hvacOperationMode" not in states:
            return False, 0.0, "no hvacOperationMode"
        if "setpointHeat" not in states:
            return False, 0.0, "no setpointHeat"
        if "temperatureInput1" not in states:
            return False, 0.0, "no temperatureInput1"

        mode = states["hvacOperationMode"]
        # Indigo mode values:
        # 0=Off, 1=Heat, 2=Cool, 3=Auto, 4=ProgramHeat, 5=ProgramCool, 6=ProgramAuto
        if mode in (0, 2, 5):
            return False, 0.0, "mode not heating"

        try:
            setpoint = float(states["setpointHeat"])
            current = float(states["temperatureInput1"])
        except (ValueError, TypeError):
            return False, 0.0, "invalid temp values"

        delta = setpoint - current  # positive means wants heat
        # Hysteresis: only start calling when meaningfully below setpoint;
        # keep calling until we hit setpoint
        if was_calling:
            is_calling = current < setpoint
        else:
            is_calling = current < (setpoint - hysteresis)

        return is_calling, delta, f"setpoint {setpoint:.1f} vs temp {current:.1f}"

    def _zoneTick(self, dev):
        """Evaluate one heating zone and apply the relay decision."""
        z = self.zones.get(dev.id)
        if z is None:
            return

        props = dev.ownerProps
        now = time.time()
        now_dt = datetime.now()

        # ===== Resolve hysteresis =====
        try:
            hysteresis = float(props.get("trvHysteresis", "0.5"))
        except ValueError:
            hysteresis = 0.5

        # ===== Read all TRVs =====
        trv_ids = self._get_zone_trv_ids(dev)
        total_trvs = len(trv_ids)
        active_trvs = 0  # enabled + in a heating mode
        new_calling_ids = set()
        calling_names = []
        coldest_name = ""
        coldest_delta = -999.0

        for trv_id in trv_ids:
            try:
                trv = indigo.devices[trv_id]
            except KeyError:
                self._log(dev, LOG_DETAILED, f"TRV id {trv_id} not found - skipping")
                continue

            was_calling = trv_id in z["calling_trv_ids"]
            is_calling, delta, reason = self._evaluate_trv(trv, hysteresis, was_calling)

            # Track active count (enabled and in a heating-capable mode)
            if trv.enabled and reason not in ("disabled", "mode not heating", "no hvacOperationMode"):
                active_trvs += 1

            if is_calling:
                new_calling_ids.add(trv_id)
                calling_names.append(trv.name)
                if delta > coldest_delta:
                    coldest_delta = delta
                    coldest_name = trv.name

            # Detect change for triggers
            if is_calling and not was_calling:
                self._log(dev, LOG_DETAILED, f"TRV '{trv.name}' started calling for heat ({reason})")
                self._trigger("zoneTrvStartedCalling", dev)
            elif not is_calling and was_calling:
                self._log(dev, LOG_DETAILED, f"TRV '{trv.name}' stopped calling for heat ({reason})")
                self._trigger("zoneTrvStoppedCalling", dev)

        z["calling_trv_ids"] = new_calling_ids
        calling_count = len(new_calling_ids)

        # ===== Read feed sensor (informational + fault check) =====
        feed_configured = bool(props.get("feedSensorDevice") and props.get("feedSensorState"))
        feed_temp = 0.0
        ok_feed = False
        feed_age = 0
        if feed_configured:
            ok_feed, feed_temp, feed_age = self._read_sensor(
                props.get("feedSensorDevice"), props.get("feedSensorState"))

        # ===== Handle forced state expiry =====
        if z["forced_ends_at"] and now >= z["forced_ends_at"]:
            self._log(dev, LOG_BASIC, "Forced state duration expired")
            z["forced_state"] = None
            z["forced_ends_at"] = None

        # ===== Build informational state updates =====
        common_updates = [
            {"key": "totalTrvCount", "value": total_trvs},
            {"key": "activeTrvCount", "value": active_trvs},
            {"key": "callingForHeatCount", "value": calling_count},
            {"key": "callingTrvs", "value": ", ".join(calling_names)},
            {"key": "coldestTrvName", "value": coldest_name if calling_count > 0 else ""},
            {"key": "coldestTrvDelta", "value": round(coldest_delta, 2) if calling_count > 0 else 0.0},
            {"key": "feedTemp", "value": round(feed_temp, 2) if feed_configured and ok_feed else 0.0},
            {"key": "forcedState", "value": z["forced_state"] or ""},
            {"key": "forcedEndsAt",
             "value": datetime.fromtimestamp(z["forced_ends_at"]).isoformat() if z["forced_ends_at"] else ""},
            {"key": "sleepActive",
             "value": (z.get("sleep_until") is not None) or z.get("sleep_indefinite", False)},
            {"key": "sleepEndsAt",
             "value": datetime.fromtimestamp(z["sleep_until"]).isoformat() if z.get("sleep_until") else ""},
        ]

        # ===== If auto mode off, write informational + stop =====
        if not dev.onState:
            self._applyZoneRelay(dev, on=False, reason="auto mode off")
            updates = common_updates + [
                {"key": "heatingActive", "value": False},
                {"key": "heatingState", "value": "disabled"},
                {"key": "heatingReason", "value": "Auto mode off"},
            ]
            try:
                dev.updateStatesOnServer(updates)
            except Exception as e:
                self.logger.error(f"[{dev.name}] Error updating states: {e}")
            self._updateZoneDisplay(dev)
            return

        # ===== Sleep expiry check =====
        if z.get("sleep_until") and now >= z["sleep_until"]:
            self._log(dev, LOG_BASIC, "Zone sleep expired - resuming")
            z["sleep_until"] = None
            self._trigger("zoneSleepEnded", dev)

        # ===== Determine relay decision =====
        # Priority: forced_on > sleep > forced_off > demand
        relay_on = False
        heating_state = "idle"
        heating_reason = ""

        sleep_active = z.get("sleep_until") is not None or z.get("sleep_indefinite", False)
        if z["forced_state"] == "on":
            relay_on = True
            heating_state = "forced_on"
            if z["forced_ends_at"]:
                remaining = int(z["forced_ends_at"] - now)
                heating_reason = f"Forced on ({remaining // 60}m {remaining % 60}s remaining)"
            else:
                heating_reason = "Forced on (indefinite)"
        elif sleep_active:
            relay_on = False
            heating_state = "idle"
            if z.get("sleep_until"):
                remaining = int(z["sleep_until"] - now)
                heating_reason = f"Sleeping ({remaining // 60}m {remaining % 60}s remaining)"
            else:
                heating_reason = "Sleeping (indefinite)"
        elif z["forced_state"] == "off":
            relay_on = False
            heating_state = "forced_off"
            if z["forced_ends_at"]:
                remaining = int(z["forced_ends_at"] - now)
                heating_reason = f"Forced off ({remaining // 60}m {remaining % 60}s remaining)"
            else:
                heating_reason = "Forced off (indefinite)"
        elif calling_count > 0:
            relay_on = True
            heating_state = "heating"
            heating_reason = f"{calling_count} TRV(s) calling: {', '.join(calling_names)}"
        else:
            relay_on = False
            heating_state = "idle"
            heating_reason = f"No TRVs calling for heat (0/{active_trvs})"

        # ===== Stuck-on protection =====
        try:
            max_heat_secs = float(props.get("maxContinuousHeatMins", "240")) * 60
        except ValueError:
            max_heat_secs = 14400
        # 0 or negative means disabled - heating can run indefinitely
        if max_heat_secs > 0 and relay_on and z["heat_started_at"] and (now - z["heat_started_at"]) > max_heat_secs:
            self._log(dev, LOG_BASIC, f"Stuck-on protection triggered after {max_heat_secs/60:.0f} mins")
            relay_on = False
            heating_state = "fault"
            heating_reason = "Stuck-on protection triggered"
            if not z["stuck_on_triggered"]:
                self._trigger("zoneStuckOnProtection", dev)
                z["stuck_on_triggered"] = True
            self._raiseZoneFault(dev, "Stuck-on protection")
        if not relay_on:
            z["stuck_on_triggered"] = False

        # ===== Track call-started time for feed-fault settle =====
        if relay_on and z["heat_call_started_at"] is None:
            z["heat_call_started_at"] = now
        elif not relay_on:
            z["heat_call_started_at"] = None

        # ===== Feed fault detection =====
        self._checkZoneFeedFault(dev, z, relay_on, feed_configured, ok_feed, feed_temp, now)

        # ===== Heat start/stop time tracking =====
        was_heating = z["heat_started_at"] is not None
        if relay_on and not was_heating:
            z["heat_started_at"] = now
            self._log(dev, LOG_BASIC, f"Zone heating started ({heating_reason})")
            common_updates.append({"key": "lastHeatingStarted", "value": datetime.now().isoformat()})
            self._trigger("zoneHeatingStarted", dev)
        elif not relay_on and was_heating:
            z["heat_started_at"] = None
            self._log(dev, LOG_BASIC, "Zone heating stopped")
            common_updates.append({"key": "lastHeatingStopped", "value": datetime.now().isoformat()})
            self._trigger("zoneHeatingStopped", dev)

        # ===== Apply relay =====
        self._applyZoneRelay(dev, on=relay_on, reason=heating_reason)

        # ===== Final state update =====
        # If a fault is active, override the heating state for display
        if z["fault_active"]:
            heating_state = "fault"
            heating_reason = f"FAULT: {z['fault_reason']}"

        final_updates = common_updates + [
            {"key": "heatingActive", "value": relay_on},
            {"key": "heatingState", "value": heating_state},
            {"key": "heatingReason", "value": heating_reason},
            {"key": "faultActive", "value": z["fault_active"]},
            {"key": "faultReason", "value": z["fault_reason"]},
        ]
        try:
            dev.updateStatesOnServer(final_updates)
        except Exception as e:
            self.logger.error(f"[{dev.name}] Error updating states: {e}")

        self._updateZoneDisplay(dev)
        self._log(dev, LOG_DEBUG,
                  f"Zone tick: calling={calling_count}/{active_trvs} relay_on={relay_on} state={heating_state}")

    def _applyZoneRelay(self, dev, on, reason=""):
        """Set the zone's relay state, only if it needs changing."""
        relay_id = dev.ownerProps.get("heatingRelayDevice")
        if not relay_id:
            return
        try:
            relay = indigo.devices[int(relay_id)]
            if on and not relay.onState:
                indigo.device.turnOn(relay.id)
                self._log(dev, LOG_BASIC, f"Heating relay ON ({reason})")
            elif not on and relay.onState:
                indigo.device.turnOff(relay.id)
                self._log(dev, LOG_BASIC, f"Heating relay OFF ({reason})")
        except (KeyError, ValueError) as e:
            self.logger.error(f"[{dev.name}] Heating relay device error: {e}")

    def _checkZoneFeedFault(self, dev, z, relay_on, feed_configured, ok_feed, feed_temp, now):
        """If relay has been on for settle time and feed isn't hot enough, fault."""
        if not dev.ownerProps.get("faultDetectionEnabled", True):
            return
        if not feed_configured or not ok_feed:
            return
        if not relay_on or z["heat_call_started_at"] is None:
            return
        if z["fault_active"]:
            return  # don't pile on
        try:
            settle_mins = float(dev.ownerProps.get("feedSettleMins", "5"))
        except ValueError:
            settle_mins = 5.0
        try:
            min_hot = float(dev.ownerProps.get("feedMinHotTemp", "40"))
        except ValueError:
            min_hot = 40.0
        # Wait for settle time
        if now - z["heat_call_started_at"] < settle_mins * 60:
            return
        if feed_temp < min_hot:
            reason = (f"Boiler not firing - feed {feed_temp:.1f}° below expected "
                      f"hot threshold {min_hot:.1f}° after {settle_mins:.0f} min settle")
            self._raiseZoneFault(dev, reason)

    def _raiseZoneFault(self, dev, reason):
        z = self.zones.get(dev.id)
        if not z:
            return
        if z["fault_active"] and z["fault_reason"] == reason:
            return
        z["fault_active"] = True
        z["fault_reason"] = reason
        z["fault_consecutive_clear_ticks"] = 0
        dev.updateStatesOnServer([
            {"key": "faultActive", "value": True},
            {"key": "faultReason", "value": reason},
        ])
        self.logger.error(f"[{dev.name}] FAULT: {reason}")
        self._recordError(dev, f"ZONE FAULT: {reason}", {
            "callingForHeatCount": dev.states.get("callingForHeatCount"),
            "totalTrvCount": dev.states.get("totalTrvCount"),
            "heatingActive": dev.states.get("heatingActive"),
            "feedTemp": dev.states.get("feedTemp"),
            "forcedState": z.get("forced_state"),
        })
        self._trigger("zoneFaultDetected", dev)

    def _updateZoneDisplay(self, dev):
        try:
            z = self.zones.get(dev.id)
            calling = dev.states.get("callingForHeatCount", 0)
            total = dev.states.get("activeTrvCount", 0)
            state = dev.states.get("heatingState", "idle")
            sleeping = z and (z.get("sleep_until") is not None or z.get("sleep_indefinite", False))
            if state == "disabled":
                display = "Auto off"
            elif state == "fault":
                display = f"FAULT ({calling}/{total})"
            elif state == "forced_on":
                display = f"Forced on ({calling}/{total} calling)"
            elif state == "forced_off":
                display = f"Forced off ({calling}/{total} calling)"
            elif sleeping:
                display = f"Sleeping ({calling}/{total} calling)"
            elif state == "heating":
                display = f"Heating ({calling}/{total})"
            else:
                display = f"Idle ({calling}/{total})"
            dev.updateStateOnServer("statusDisplay", display, uiValue=display)
            self._update_zone_on_off_ui(dev)
        except Exception as e:
            self.logger.error(f"[{dev.name}] Error updating zone display: {e}")

    def _update_zone_on_off_ui(self, dev):
        """Override the default 'on'/'off' label on the zone device:
          - 'Manual' if auto mode is off
          - 'Auto / Sleeping' if sleeping
          - 'Auto / On' if the heating relay is currently driven on
          - 'Auto / Off' otherwise
        """
        try:
            if not dev.onState:
                ui = "Manual"
            else:
                z = self.zones.get(dev.id)
                if z and (z.get("sleep_until") is not None or z.get("sleep_indefinite", False)):
                    ui = "Auto / Sleeping"
                elif dev.states.get("heatingActive", False):
                    ui = "Auto / On"
                else:
                    ui = "Auto / Off"
            dev.updateStateOnServer("onOffState", dev.onState, uiValue=ui)
        except Exception as e:
            self.logger.error(f"[{dev.name}] Error updating zone on/off UI: {e}")

    # ---------- zone actions ----------

    def actionZoneForceOn(self, action, dev):
        z = self.zones.get(dev.id)
        if not z:
            return
        if not dev.onState:
            self._log(dev, LOG_BASIC, "Force ignored - auto mode is off")
            return
        duration_str = action.props.get("duration", "").strip()
        z["forced_state"] = "on"
        if duration_str:
            mins = self._resolve_number(dev, duration_str, default=None)
            z["forced_ends_at"] = time.time() + mins * 60 if mins else None
            self._log(dev, LOG_BASIC, f"Force heating on for {duration_str} mins")
        else:
            z["forced_ends_at"] = None
            self._log(dev, LOG_BASIC, "Force heating on (indefinite)")
        self._zoneTick(dev)

    def actionZoneForceOff(self, action, dev):
        z = self.zones.get(dev.id)
        if not z:
            return
        if not dev.onState:
            self._log(dev, LOG_BASIC, "Force ignored - auto mode is off")
            return
        duration_str = action.props.get("duration", "").strip()
        z["forced_state"] = "off"
        if duration_str:
            mins = self._resolve_number(dev, duration_str, default=None)
            z["forced_ends_at"] = time.time() + mins * 60 if mins else None
            self._log(dev, LOG_BASIC, f"Force heating off for {duration_str} mins")
        else:
            z["forced_ends_at"] = None
            self._log(dev, LOG_BASIC, "Force heating off (indefinite)")
        self._zoneTick(dev)

    def actionZoneClearForce(self, action, dev):
        z = self.zones.get(dev.id)
        if not z:
            return
        z["forced_state"] = None
        z["forced_ends_at"] = None
        self._log(dev, LOG_BASIC, "Force cleared")
        self._zoneTick(dev)

    def actionZoneSleep(self, action, dev):
        """Pause the zone's heat call for a duration."""
        z = self.zones.get(dev.id)
        if not z:
            return
        duration_raw = action.props.get("duration", "")
        if isinstance(duration_raw, str):
            duration_raw = duration_raw.strip()
        ends_at = None
        if duration_raw:
            mins = self._resolve_number(dev, duration_raw, default=None)
            if mins is not None and mins > 0:
                ends_at = time.time() + (mins * 60)
            else:
                self._log(dev, LOG_BASIC, f"Sleep ignored - invalid duration: {duration_raw}")
                return
        z["sleep_until"] = ends_at
        z["sleep_indefinite"] = ends_at is None
        if ends_at:
            ends_str = datetime.fromtimestamp(ends_at).strftime("%H:%M:%S")
            self._log(dev, LOG_BASIC, f"Zone sleeping until {ends_str}")
        else:
            self._log(dev, LOG_BASIC, "Zone sleeping indefinitely")
        self._trigger("zoneSleepStarted", dev)
        self._zoneTick(dev)

    def actionZoneWake(self, action, dev):
        """End any active zone sleep early."""
        z = self.zones.get(dev.id)
        if not z:
            return
        if z.get("sleep_until") is None and not z.get("sleep_indefinite", False):
            self._log(dev, LOG_BASIC, "Wake ignored - zone is not sleeping")
            return
        self._log(dev, LOG_BASIC, "Zone sleep ended manually")
        z["sleep_until"] = None
        z["sleep_indefinite"] = False
        self._trigger("zoneSleepEnded", dev)
        self._zoneTick(dev)

    def actionZoneClearFault(self, action, dev):
        z = self.zones.get(dev.id)
        if not z:
            return
        if z["fault_active"]:
            self._log(dev, LOG_BASIC, f"Zone fault manually cleared (was: {z['fault_reason']})")
            z["fault_active"] = False
            z["fault_reason"] = ""
            z["fault_consecutive_clear_ticks"] = 0
            dev.updateStatesOnServer([
                {"key": "faultActive", "value": False},
                {"key": "faultReason", "value": ""},
            ])
            self._trigger("zoneFaultCleared", dev)
            self._zoneTick(dev)

    # =========================================================================
    # ROOM CLIMATE LOGIC
    # =========================================================================

    # Indigo HVAC operation mode integer values
    HVAC_OFF = 0
    HVAC_HEAT = 1
    HVAC_COOL = 2
    HVAC_AUTO = 3
    HVAC_PROGRAM_HEAT = 4
    HVAC_PROGRAM_COOL = 5
    HVAC_PROGRAM_AUTO = 6

    def _validateRoomConfigUi(self, values_dict, dev_id):
        """Validation for Room Climate devices."""
        errors = indigo.Dict()

        # Room sensor required
        if not values_dict.get("roomSensorDevice"):
            errors["roomSensorDevice"] = "Required"
        if not values_dict.get("roomSensorState"):
            errors["roomSensorState"] = "Required"

        # At least one component
        h_therm = values_dict.get("heatingThermostats", []) or []
        h_relay = values_dict.get("heatingRelays", []) or []
        c_therm = values_dict.get("coolingThermostats", []) or []
        c_relay = values_dict.get("coolingRelays", []) or []
        def _count(x):
            try:
                return len(list(x))
            except TypeError:
                return 0
        total = _count(h_therm) + _count(h_relay) + _count(c_therm) + _count(c_relay)
        if total == 0:
            errors["heatingThermostats"] = "Pick at least one heating or cooling component"
            errors["heatingRelays"] = "Pick at least one heating or cooling component"
            errors["coolingThermostats"] = "Pick at least one heating or cooling component"
            errors["coolingRelays"] = "Pick at least one heating or cooling component"

        # Numeric fields
        for fld, label in [
            ("heatSetpointDefault", "Default heat setpoint"),
            ("coolSetpointDefault", "Default cool setpoint"),
            ("setpointDeadband", "Setpoint deadband"),
            ("hysteresis", "Hysteresis"),
            ("trvForceMaxSetpoint", "Force-drive max setpoint"),
            ("trvForceMinSetpoint", "Force-drive min setpoint"),
            ("manualOverrideDurationMins", "Manual override duration"),
            ("tickIntervalSecs", "Evaluation interval"),
        ]:
            try:
                float(values_dict.get(fld, "0"))
            except ValueError:
                errors[fld] = f"{label} must be a number"

        # Deadband check
        try:
            h_sp = float(values_dict.get("heatSetpointDefault", "20"))
            c_sp = float(values_dict.get("coolSetpointDefault", "24"))
            band = float(values_dict.get("setpointDeadband", "2"))
            if c_sp < h_sp + band:
                errors["coolSetpointDefault"] = (
                    f"Cool setpoint must be at least {band}° above heat setpoint")
        except ValueError:
            pass

        # Force-drive sanity
        try:
            max_sp = float(values_dict.get("trvForceMaxSetpoint", "28"))
            min_sp = float(values_dict.get("trvForceMinSetpoint", "5"))
            if max_sp <= min_sp:
                errors["trvForceMaxSetpoint"] = "Force-drive max must be above min"
        except ValueError:
            pass

        # Tick interval bounds
        try:
            tick = float(values_dict.get("tickIntervalSecs", "30"))
            if tick < 5:
                errors["tickIntervalSecs"] = "Must be at least 5 seconds"
        except ValueError:
            pass

        if errors:
            return (False, values_dict, errors)
        return (True, values_dict)

    def _get_room_component_ids(self, dev):
        """Return all underlying component device IDs as a set of ints."""
        ids = set()
        for key in ("heatingThermostats", "heatingRelays",
                    "coolingThermostats", "coolingRelays"):
            raw = dev.ownerProps.get(key, [])
            if isinstance(raw, str):
                if raw:
                    for x in raw.split(","):
                        try:
                            ids.add(int(x.strip()))
                        except ValueError:
                            pass
            else:
                try:
                    for x in raw:
                        try:
                            ids.add(int(x))
                        except (ValueError, TypeError):
                            pass
                except TypeError:
                    pass
        return ids

    def _get_room_list(self, dev, key):
        """Helper to get a multi-select list as list of int IDs."""
        ids = []
        raw = dev.ownerProps.get(key, [])
        if isinstance(raw, str):
            if raw:
                for x in raw.split(","):
                    try:
                        ids.append(int(x.strip()))
                    except ValueError:
                        pass
        else:
            try:
                for x in raw:
                    try:
                        ids.append(int(x))
                    except (ValueError, TypeError):
                        pass
            except TypeError:
                pass
        return ids

    def _evaluateRoomOpenings(self, dev, r, now, kind):
        """Read window or door sensors and decide if any are open.

        kind: "window" or "door" - controls which sensor list and delay setting
        to use, and which tracking key in the runtime dict.

        Returns (any_open: bool, open_count: int, open_names: comma-separated str).
        """
        if kind == "window":
            list_key = "windowSensors"
            delay_key = "windowOpenDelaySecs"
            track_key = "window_open_since"
            default_delay = 30.0
        else:
            list_key = "doorSensors"
            delay_key = "doorOpenDelaySecs"
            track_key = "door_open_since"
            default_delay = 60.0

        try:
            delay_secs = float(dev.ownerProps.get(delay_key, str(default_delay)))
        except (ValueError, TypeError):
            delay_secs = default_delay

        sensor_ids = self._get_room_list(dev, list_key)
        open_count = 0
        open_names = []

        current_open = set()
        track = r.setdefault(track_key, {})
        for sid in sensor_ids:
            try:
                s = indigo.devices[sid]
            except KeyError:
                continue
            try:
                is_on = bool(s.onState)
            except AttributeError:
                continue
            if is_on:
                current_open.add(sid)
                if sid not in track:
                    track[sid] = now
                if now - track[sid] >= delay_secs:
                    open_count += 1
                    open_names.append(s.name)
            else:
                if sid in track:
                    del track[sid]

        for sid in list(track.keys()):
            if sid not in current_open:
                del track[sid]

        any_open = open_count > 0
        return any_open, open_count, ", ".join(open_names)

    def _roomStartComm(self, dev):
        self.logger.info(f"Starting Room Climate device: {dev.name}")
        # Load persisted setpoints/mode from pluginPrefs (same pattern as
        # learned heat rates - avoids device-restart churn on every setpoint change).
        persisted = self._loadRoomState(dev.id)
        self.rooms[dev.id] = {
            "component_last_known": {},  # dev_id -> {state_key: value}
            "component_last_pushed": {},  # dev_id -> {state_key: (timestamp, value)}
            "manual_override_until": persisted.get("manual_override_until"),
            "manual_override_reason": persisted.get("manual_override_reason", ""),
            "heating_started_at": None,
            "cooling_started_at": None,
            "previous_effective_mode": "off",
            "last_remembered_mode": persisted.get("last_remembered_mode", "heat"),
            "last_tick": 0,
            "state_last_saved": 0,
            # Window sensor tracking: per sensor_id, the timestamp it was first
            # observed as open (or None when closed). Used for the open-delay check.
            "window_open_since": {},
            "any_window_open": False,
            "door_open_since": {},
            "any_door_open": False,
        }
        self._initRoomStates(dev, persisted)

    def _roomStopComm(self, dev):
        self.logger.info(f"Stopping Room Climate device: {dev.name}")
        if dev.id in self.rooms:
            try:
                self._saveRoomState(dev)
            except Exception as e:
                self.logger.error(f"Error saving room state on stop: {e}")
            del self.rooms[dev.id]

    def _initRoomStates(self, dev, persisted):
        """Initialise visible states on first start."""
        # Restore setpoints/mode from persisted state if present, else use defaults
        heat_sp = persisted.get("setpointHeat")
        cool_sp = persisted.get("setpointCool")
        mode = persisted.get("hvacOperationMode")
        if heat_sp is None:
            try:
                heat_sp = float(dev.ownerProps.get("heatSetpointDefault", "20"))
            except (ValueError, TypeError):
                heat_sp = 20.0
        if cool_sp is None:
            try:
                cool_sp = float(dev.ownerProps.get("coolSetpointDefault", "24"))
            except (ValueError, TypeError):
                cool_sp = 24.0
        if mode is None:
            mode = self.HVAC_OFF
        defaults = {
            "setpointHeat": heat_sp,
            "setpointCool": cool_sp,
            "hvacOperationMode": int(mode),
            "componentHeatingCount": 0,
            "componentCoolingCount": 0,
            "totalComponents": len(self._get_room_component_ids(dev)),
            "manualOverrideActive": False,
            "manualOverrideUntil": "",
            "manualOverrideReason": "",
            "roomTempLastRead": "",
            "effectiveMode": "off",
            "effectiveReason": "Initialising",
            "statusDisplay": "Starting...",
        }
        updates = [{"key": k, "value": v} for k, v in defaults.items()]
        try:
            dev.updateStatesOnServer(updates)
        except Exception as e:
            self.logger.error(f"Error initialising room states: {e}")

    def _loadRoomState(self, dev_id):
        """Load setpoints/mode/override from pluginPrefs."""
        key = f"roomState_{dev_id}"
        raw = self.pluginPrefs.get(key, "")
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except (ValueError, TypeError) as e:
            self.logger.error(f"Could not parse room state for {dev_id}: {e}")
            return {}

    def _saveRoomState(self, dev):
        """Persist room state to pluginPrefs."""
        if dev.id not in self.rooms:
            return
        r = self.rooms[dev.id]
        try:
            payload = {
                "setpointHeat": float(dev.states.get("setpointHeat", 20)),
                "setpointCool": float(dev.states.get("setpointCool", 24)),
                "hvacOperationMode": int(dev.states.get("hvacOperationMode", 0)),
                "last_remembered_mode": r.get("last_remembered_mode", "heat"),
                "manual_override_until": r.get("manual_override_until"),
                "manual_override_reason": r.get("manual_override_reason", ""),
            }
            key = f"roomState_{dev.id}"
            self.pluginPrefs[key] = json.dumps(payload)
        except Exception as e:
            self.logger.error(f"Could not save room state for {dev.id}: {e}")

    def _roomTick(self, dev):
        """Evaluate one Room Climate device and orchestrate components."""
        r = self.rooms.get(dev.id)
        if r is None:
            return
        props = dev.ownerProps
        now = time.time()

        # ===== Read room temperature =====
        ok_temp, room_temp, temp_age = self._read_sensor(
            props.get("roomSensorDevice"), props.get("roomSensorState"))
        try:
            stale_thresh = 1800  # 30 mins
            stale = (temp_age > stale_thresh) if ok_temp else True
        except Exception:
            stale = True

        # ===== Read humidity sensor (optional, read-only) =====
        ok_hum, hum_val, _ = self._read_sensor(
            props.get("humiditySensorDevice"), props.get("humiditySensorState"))

        # ===== Read outdoor temperature sensor (optional, read-only) =====
        ok_out, outdoor_temp, _ = self._read_sensor(
            props.get("outdoorSensorDevice"), props.get("outdoorSensorState"))

        # ===== Check window and door sensors =====
        window_open, window_count, window_names = self._evaluateRoomOpenings(dev, r, now, "window")
        door_open, door_count, door_names = self._evaluateRoomOpenings(dev, r, now, "door")

        # ===== Read current setpoints and mode (from native thermostat states) =====
        try:
            heat_sp = float(dev.states.get("setpointHeat", 20))
        except (ValueError, TypeError):
            heat_sp = 20.0
        try:
            cool_sp = float(dev.states.get("setpointCool", 24))
        except (ValueError, TypeError):
            cool_sp = 24.0
        mode = int(dev.states.get("hvacOperationMode", self.HVAC_OFF))
        try:
            hyst = float(props.get("hysteresis", "0.5"))
        except (ValueError, TypeError):
            hyst = 0.5

        # ===== Check manual override expiry =====
        if r["manual_override_until"] and now >= r["manual_override_until"]:
            self._log(dev, LOG_BASIC, "Manual override expired - resuming orchestration")
            r["manual_override_until"] = None
            r["manual_override_reason"] = ""
            self._trigger("roomManualOverrideEnded", dev)

        # ===== Detect manual override (component setpoint/mode changed externally) =====
        if props.get("respectManualChanges", True):
            self._detectRoomManualOverride(dev, r, now)

        # ===== Update temperature input =====
        if ok_temp:
            dev.updateStatesOnServer([
                {"key": "temperatureInput1", "value": round(room_temp, 2)},
                {"key": "roomTempLastRead", "value": datetime.now().isoformat()},
            ])
        elif stale:
            self._log(dev, LOG_DETAILED, "Room sensor stale or unreadable - skipping control")
            self._trigger("roomTempStale", dev)
            # Update other states but don't drive components
            self._updateRoomDisplayAndStates(dev, r, ok_temp, room_temp, "off",
                                              "Room sensor unreadable", 0, 0,
                                              ok_hum, hum_val,
                                              ok_out, outdoor_temp,
                                              window_open, window_count, window_names,
                                              door_open, door_count, door_names)
            return

        # ===== Count current component activity (informational) =====
        heat_count, cool_count = self._countActiveRoomComponents(dev)

        # ===== Determine demand =====
        wants_heat = False
        wants_cool = False
        effective_reason = ""

        if mode == self.HVAC_OFF:
            effective_reason = "Off"
        elif mode == self.HVAC_HEAT or mode == self.HVAC_PROGRAM_HEAT:
            # Heat mode: call for heat if below setpoint (with hysteresis)
            if room_temp < heat_sp - hyst:
                wants_heat = True
                effective_reason = f"Heat: room {room_temp:.1f}° < target {heat_sp:.1f}°"
            elif room_temp < heat_sp:
                # Within hysteresis band - keep heating if already heating, else idle
                if r["previous_effective_mode"] == "heating":
                    wants_heat = True
                    effective_reason = f"Heat (continue): room {room_temp:.1f}° < target {heat_sp:.1f}°"
                else:
                    effective_reason = f"Heat idle (within hysteresis): {room_temp:.1f}° / {heat_sp:.1f}°"
            else:
                effective_reason = f"Heat at target: {room_temp:.1f}° ≥ {heat_sp:.1f}°"
        elif mode == self.HVAC_COOL or mode == self.HVAC_PROGRAM_COOL:
            if room_temp > cool_sp + hyst:
                wants_cool = True
                effective_reason = f"Cool: room {room_temp:.1f}° > target {cool_sp:.1f}°"
            elif room_temp > cool_sp:
                if r["previous_effective_mode"] == "cooling":
                    wants_cool = True
                    effective_reason = f"Cool (continue): room {room_temp:.1f}° > target {cool_sp:.1f}°"
                else:
                    effective_reason = f"Cool idle (within hysteresis): {room_temp:.1f}° / {cool_sp:.1f}°"
            else:
                effective_reason = f"Cool at target: {room_temp:.1f}° ≤ {cool_sp:.1f}°"
        elif mode in (self.HVAC_AUTO, self.HVAC_PROGRAM_AUTO):
            # Auto: pick heat or cool based on current temp
            if room_temp < heat_sp - hyst:
                wants_heat = True
                effective_reason = f"Auto heat: room {room_temp:.1f}° < {heat_sp:.1f}°"
            elif room_temp > cool_sp + hyst:
                wants_cool = True
                effective_reason = f"Auto cool: room {room_temp:.1f}° > {cool_sp:.1f}°"
            elif r["previous_effective_mode"] == "heating" and room_temp < heat_sp:
                wants_heat = True
                effective_reason = f"Auto heat (continue): {room_temp:.1f}° / {heat_sp:.1f}°"
            elif r["previous_effective_mode"] == "cooling" and room_temp > cool_sp:
                wants_cool = True
                effective_reason = f"Auto cool (continue): {room_temp:.1f}° / {cool_sp:.1f}°"
            else:
                effective_reason = f"Auto idle: {room_temp:.1f}° in deadband [{heat_sp:.1f}, {cool_sp:.1f}]"

        # ===== Window/door-open gating =====
        pause_heat_on_window = props.get("pauseHeatOnOpenWindow", True)
        pause_cool_on_window = props.get("pauseCoolOnOpenWindow", False)
        pause_heat_on_door = props.get("pauseHeatOnOpenDoor", False)
        pause_cool_on_door = props.get("pauseCoolOnOpenDoor", False)

        window_pauses_heat = window_open and pause_heat_on_window
        window_pauses_cool = window_open and pause_cool_on_window
        door_pauses_heat = door_open and pause_heat_on_door
        door_pauses_cool = door_open and pause_cool_on_door

        opening_pauses_action = (
            (wants_heat and (window_pauses_heat or door_pauses_heat)) or
            (wants_cool and (window_pauses_cool or door_pauses_cool))
        )
        if opening_pauses_action:
            pause_reasons = []
            if wants_heat and window_pauses_heat:
                pause_reasons.append(f"window(s) open: {window_names}")
                wants_heat = False
            if wants_heat and door_pauses_heat:
                pause_reasons.append(f"door(s) open: {door_names}")
                wants_heat = False
            if wants_cool and window_pauses_cool:
                pause_reasons.append(f"window(s) open: {window_names}")
                wants_cool = False
            if wants_cool and door_pauses_cool:
                pause_reasons.append(f"door(s) open: {door_names}")
                wants_cool = False
            if pause_reasons:
                effective_reason = "Paused - " + "; ".join(pause_reasons)

        # Fire window/door state-change triggers
        prev_window_open = r.get("any_window_open", False)
        r["any_window_open"] = window_open
        if window_open and not prev_window_open:
            self._log(dev, LOG_BASIC, f"Window opened: {window_names}")
            self._trigger("roomWindowOpened", dev)
        elif not window_open and prev_window_open:
            self._log(dev, LOG_BASIC, "All windows closed")
            self._trigger("roomAllWindowsClosed", dev)

        prev_door_open = r.get("any_door_open", False)
        r["any_door_open"] = door_open
        if door_open and not prev_door_open:
            self._log(dev, LOG_BASIC, f"Door opened: {door_names}")
            self._trigger("roomDoorOpened", dev)
        elif not door_open and prev_door_open:
            self._log(dev, LOG_BASIC, "All doors closed")
            self._trigger("roomAllDoorsClosed", dev)

        # ===== Manual override gating =====
        override_active = bool(r["manual_override_until"]) and props.get("respectManualChanges", True)
        if override_active:
            effective_mode = "manual_override"
            effective_reason = f"Manual override: {r['manual_override_reason']}"
        elif wants_heat:
            effective_mode = "heating"
        elif wants_cool:
            effective_mode = "cooling"
        elif opening_pauses_action:
            effective_mode = "idle"  # paused due to window or door
        elif mode == self.HVAC_OFF:
            effective_mode = "off"
        else:
            effective_mode = "idle"

        # ===== Apply to components (unless override) =====
        if not override_active:
            self._applyRoomComponents(dev, r, wants_heat, wants_cool, heat_sp, cool_sp, room_temp, now)

        # ===== Track heating/cooling start/stop =====
        prev = r["previous_effective_mode"]
        if effective_mode == "heating" and prev != "heating":
            r["heating_started_at"] = now
            self._log(dev, LOG_BASIC, f"Heating started ({effective_reason})")
            self._trigger("roomHeatingStarted", dev)
        elif effective_mode != "heating" and prev == "heating":
            r["heating_started_at"] = None
            self._log(dev, LOG_BASIC, "Heating stopped")
            self._trigger("roomHeatingStopped", dev)
        if effective_mode == "cooling" and prev != "cooling":
            r["cooling_started_at"] = now
            self._log(dev, LOG_BASIC, f"Cooling started ({effective_reason})")
            self._trigger("roomCoolingStarted", dev)
        elif effective_mode != "cooling" and prev == "cooling":
            r["cooling_started_at"] = None
            self._log(dev, LOG_BASIC, "Cooling stopped")
            self._trigger("roomCoolingStopped", dev)
        r["previous_effective_mode"] = effective_mode

        # ===== Update visible state =====
        self._updateRoomDisplayAndStates(dev, r, ok_temp, room_temp,
                                          effective_mode, effective_reason,
                                          heat_count, cool_count,
                                          ok_hum, hum_val,
                                          ok_out, outdoor_temp,
                                          window_open, window_count, window_names,
                                          door_open, door_count, door_names)

        # ===== Periodic state flush =====
        if now - r.get("state_last_saved", 0) >= 300:
            self._saveRoomState(dev)
            r["state_last_saved"] = now

        self._log(dev, LOG_DEBUG,
                  f"Room tick: temp={room_temp:.1f} h_sp={heat_sp:.1f} c_sp={cool_sp:.1f} "
                  f"mode={mode} effective={effective_mode} wants_heat={wants_heat} wants_cool={wants_cool}")

    def _countActiveRoomComponents(self, dev):
        """Count how many heating and cooling components are currently 'on'.

        For thermostats: 'on' means hvacOperationMode is a heating/cooling mode.
        For relays: 'on' means onState == True.
        """
        heat_count = 0
        cool_count = 0
        for trv_id in self._get_room_list(dev, "heatingThermostats"):
            try:
                t = indigo.devices[trv_id]
                mode = t.states.get("hvacOperationMode", 0)
                if mode in (self.HVAC_HEAT, self.HVAC_AUTO, self.HVAC_PROGRAM_HEAT, self.HVAC_PROGRAM_AUTO):
                    heat_count += 1
            except (KeyError, AttributeError):
                pass
        for relay_id in self._get_room_list(dev, "heatingRelays"):
            try:
                t = indigo.devices[relay_id]
                if getattr(t, "onState", False):
                    heat_count += 1
            except (KeyError, AttributeError):
                pass
        for trv_id in self._get_room_list(dev, "coolingThermostats"):
            try:
                t = indigo.devices[trv_id]
                mode = t.states.get("hvacOperationMode", 0)
                if mode in (self.HVAC_COOL, self.HVAC_AUTO, self.HVAC_PROGRAM_COOL, self.HVAC_PROGRAM_AUTO):
                    cool_count += 1
            except (KeyError, AttributeError):
                pass
        for relay_id in self._get_room_list(dev, "coolingRelays"):
            try:
                t = indigo.devices[relay_id]
                if getattr(t, "onState", False):
                    cool_count += 1
            except (KeyError, AttributeError):
                pass
        return heat_count, cool_count

    def _applyRoomComponents(self, dev, r, wants_heat, wants_cool, heat_sp, cool_sp, room_temp, now):
        """Drive all underlying components to match the desired state."""
        props = dev.ownerProps
        force_opposite_off = props.get("forceOppositeOff", True)
        trv_mode = props.get("trvControlMode", "passthrough")
        try:
            trv_force_max = float(props.get("trvForceMaxSetpoint", "28"))
        except (ValueError, TypeError):
            trv_force_max = 28.0
        try:
            trv_force_min = float(props.get("trvForceMinSetpoint", "5"))
        except (ValueError, TypeError):
            trv_force_min = 5.0

        # Heating thermostats
        for trv_id in self._get_room_list(dev, "heatingThermostats"):
            try:
                trv = indigo.devices[trv_id]
            except KeyError:
                continue
            if wants_heat:
                # Set to Heat mode
                self._setComponentMode(dev, r, trv, self.HVAC_HEAT, now)
                # Set setpoint
                if trv_mode == "forcedrive":
                    self._setComponentHeatSetpoint(dev, r, trv, trv_force_max, now)
                else:
                    self._setComponentHeatSetpoint(dev, r, trv, heat_sp, now)
            else:
                if trv_mode == "forcedrive":
                    # Push setpoint low so TRV stops calling
                    self._setComponentHeatSetpoint(dev, r, trv, trv_force_min, now)
                else:
                    # Pass-through with no heat demand: still pass our setpoint
                    # (lets the TRV use its own thermostat to manage)
                    self._setComponentHeatSetpoint(dev, r, trv, heat_sp, now)
                # If we're cooling and force-opposite is on, ensure mode != heat
                if wants_cool and force_opposite_off:
                    self._setComponentMode(dev, r, trv, self.HVAC_OFF, now)

        # Heating relays
        for relay_id in self._get_room_list(dev, "heatingRelays"):
            try:
                relay = indigo.devices[relay_id]
            except KeyError:
                continue
            target_on = wants_heat
            if not target_on and wants_cool and force_opposite_off:
                target_on = False
            self._setRelayState(dev, relay, target_on, "heat" if target_on else "off")

        # Cooling thermostats
        for trv_id in self._get_room_list(dev, "coolingThermostats"):
            try:
                trv = indigo.devices[trv_id]
            except KeyError:
                continue
            if wants_cool:
                self._setComponentMode(dev, r, trv, self.HVAC_COOL, now)
                self._setComponentCoolSetpoint(dev, r, trv, cool_sp, now)
            else:
                if wants_heat and force_opposite_off:
                    self._setComponentMode(dev, r, trv, self.HVAC_OFF, now)
                else:
                    # Leave setpoint at our value but don't force mode
                    self._setComponentCoolSetpoint(dev, r, trv, cool_sp, now)

        # Cooling relays
        for relay_id in self._get_room_list(dev, "coolingRelays"):
            try:
                relay = indigo.devices[relay_id]
            except KeyError:
                continue
            target_on = wants_cool
            if not target_on and wants_heat and force_opposite_off:
                target_on = False
            self._setRelayState(dev, relay, target_on, "cool" if target_on else "off")

    def _setComponentMode(self, dev, r, comp, target_mode, now):
        """Set a thermostat component's hvacOperationMode if it differs."""
        try:
            current = int(comp.states.get("hvacOperationMode", 0))
        except (ValueError, TypeError):
            current = 0
        if current == target_mode:
            return
        try:
            indigo.thermostat.setHvacMode(comp.id, value=target_mode)
            self._recordRoomPush(r, comp.id, "hvacOperationMode", target_mode, now)
            self._log(dev, LOG_DETAILED, f"Set '{comp.name}' mode to {target_mode}")
        except Exception as e:
            self.logger.error(f"[{dev.name}] Failed to set mode on '{comp.name}': {e}")

    def _setComponentHeatSetpoint(self, dev, r, comp, value, now):
        """Set a thermostat's heat setpoint if it differs by more than 0.1°."""
        try:
            current = float(comp.states.get("setpointHeat", 0))
        except (ValueError, TypeError):
            current = 0.0
        if abs(current - value) < 0.1:
            return
        try:
            indigo.thermostat.setHeatSetpoint(comp.id, value=value)
            self._recordRoomPush(r, comp.id, "setpointHeat", value, now)
            self._log(dev, LOG_DETAILED, f"Set '{comp.name}' heat setpoint to {value:.1f}°")
        except Exception as e:
            self.logger.error(f"[{dev.name}] Failed to set heat setpoint on '{comp.name}': {e}")

    def _setComponentCoolSetpoint(self, dev, r, comp, value, now):
        try:
            current = float(comp.states.get("setpointCool", 0))
        except (ValueError, TypeError):
            current = 0.0
        if abs(current - value) < 0.1:
            return
        try:
            indigo.thermostat.setCoolSetpoint(comp.id, value=value)
            self._recordRoomPush(r, comp.id, "setpointCool", value, now)
            self._log(dev, LOG_DETAILED, f"Set '{comp.name}' cool setpoint to {value:.1f}°")
        except Exception as e:
            self.logger.error(f"[{dev.name}] Failed to set cool setpoint on '{comp.name}': {e}")

    def _setRelayState(self, dev, relay, target_on, reason):
        try:
            if target_on and not relay.onState:
                indigo.device.turnOn(relay.id)
                self._log(dev, LOG_BASIC, f"Relay '{relay.name}' ON ({reason})")
            elif not target_on and relay.onState:
                indigo.device.turnOff(relay.id)
                self._log(dev, LOG_BASIC, f"Relay '{relay.name}' OFF ({reason})")
        except Exception as e:
            self.logger.error(f"[{dev.name}] Relay '{relay.name}' error: {e}")

    def _recordRoomPush(self, r, comp_id, state_key, value, now):
        """Record that we just pushed a value to a component, so the manual
        override detector knows that subsequent matching value is from us."""
        if comp_id not in r["component_last_pushed"]:
            r["component_last_pushed"][comp_id] = {}
        r["component_last_pushed"][comp_id][state_key] = (now, value)

    def _detectRoomManualOverride(self, dev, r, now):
        """Detect if any component setpoint/mode was changed externally.

        For each tracked component state, compare current value to last known.
        If they differ AND we didn't recently push that value, it's manual.
        """
        # Settling period - within this window after pushing a value, ignore
        # detection on that field to allow round-trip
        SETTLE_SECS = 60
        TOLERANCE = 0.1

        component_ids = self._get_room_component_ids(dev)
        triggered = False
        trigger_reason = ""

        for comp_id in component_ids:
            try:
                comp = indigo.devices[comp_id]
            except KeyError:
                continue
            last_known = r["component_last_known"].get(comp_id, {})
            last_pushed = r["component_last_pushed"].get(comp_id, {})
            current_state = {}
            for key in ("hvacOperationMode", "setpointHeat", "setpointCool", "onOffState"):
                if key in comp.states or (key == "onOffState" and hasattr(comp, "onState")):
                    if key == "onOffState":
                        current_state[key] = comp.onState
                    else:
                        current_state[key] = comp.states[key]
            # Compare with previous tick's known state
            for key, current_val in current_state.items():
                if key not in last_known:
                    continue  # First reading, nothing to compare
                prev_val = last_known[key]
                if prev_val == current_val:
                    continue  # No change
                # Value changed. Was it us?
                push_record = last_pushed.get(key)
                if push_record:
                    push_ts, push_val = push_record
                    if now - push_ts < SETTLE_SECS:
                        # Within settle window - assume it's our change settling
                        continue
                    # Check if current value matches what we pushed
                    try:
                        if abs(float(current_val) - float(push_val)) < TOLERANCE:
                            continue  # Matches our push, not manual
                    except (ValueError, TypeError):
                        if current_val == push_val:
                            continue
                # Genuine manual change
                triggered = True
                trigger_reason = f"'{comp.name}' {key} changed from {prev_val} to {current_val}"
                break
            r["component_last_known"][comp_id] = current_state
            if triggered:
                break

        if triggered:
            try:
                dur_mins = float(dev.ownerProps.get("manualOverrideDurationMins", "30"))
            except (ValueError, TypeError):
                dur_mins = 30.0
            r["manual_override_until"] = now + dur_mins * 60
            r["manual_override_reason"] = trigger_reason
            self._log(dev, LOG_BASIC, f"Manual override detected: {trigger_reason}")
            self._trigger("roomManualOverrideDetected", dev)

    def _updateRoomDisplayAndStates(self, dev, r, ok_temp, room_temp, effective_mode,
                                     effective_reason, heat_count, cool_count,
                                     ok_hum=False, hum_val=0.0,
                                     ok_out=False, outdoor_temp=0.0,
                                     window_open=False, window_count=0, window_names="",
                                     door_open=False, door_count=0, door_names=""):
        """Update room device states and the UI display string."""
        override_until_str = ""
        if r["manual_override_until"]:
            override_until_str = datetime.fromtimestamp(r["manual_override_until"]).isoformat()
        updates = [
            {"key": "componentHeatingCount", "value": heat_count},
            {"key": "componentCoolingCount", "value": cool_count},
            {"key": "totalComponents", "value": len(self._get_room_component_ids(dev))},
            {"key": "manualOverrideActive", "value": bool(r["manual_override_until"])},
            {"key": "manualOverrideUntil", "value": override_until_str},
            {"key": "manualOverrideReason", "value": r["manual_override_reason"]},
            {"key": "effectiveMode", "value": effective_mode},
            {"key": "effectiveReason", "value": effective_reason},
            {"key": "windowOpen", "value": window_open},
            {"key": "windowOpenCount", "value": window_count},
            {"key": "windowOpenNames", "value": window_names},
            {"key": "doorOpen", "value": door_open},
            {"key": "doorOpenCount", "value": door_count},
            {"key": "doorOpenNames", "value": door_names},
            {"key": "humidity", "value": round(hum_val, 1) if ok_hum else 0.0},
            {"key": "outdoorTemp", "value": round(outdoor_temp, 1) if ok_out else 0.0},
        ]
        # Build status display
        units = "°C"
        if not ok_temp:
            display = "No sensor"
        elif effective_mode == "idle" and dev.states.get("hvacOperationMode", 0) != self.HVAC_OFF and (window_open or door_open):
            # Distinguish "paused by opening" from generic idle
            paused_by = []
            if window_open:
                paused_by.append("window")
            if door_open:
                paused_by.append("door")
            display = f"{room_temp:.1f}{units} - paused ({'/'.join(paused_by)})"
        elif effective_mode == "off":
            display = f"{room_temp:.1f}{units} - off"
        elif effective_mode == "heating":
            heat_sp = dev.states.get("setpointHeat", 20)
            display = f"{room_temp:.1f}{units} → {heat_sp}{units} heat"
        elif effective_mode == "cooling":
            cool_sp = dev.states.get("setpointCool", 24)
            display = f"{room_temp:.1f}{units} → {cool_sp}{units} cool"
        elif effective_mode == "manual_override":
            display = f"{room_temp:.1f}{units} - manual"
        else:
            display = f"{room_temp:.1f}{units} - idle"
        updates.append({"key": "statusDisplay", "value": display})
        try:
            dev.updateStateOnServer("statusDisplay", display, uiValue=display)
            dev.updateStatesOnServer(updates)
        except Exception as e:
            self.logger.error(f"[{dev.name}] Error updating states: {e}")

    # ---------- room action handlers ----------

    def actionControlThermostat(self, action, dev):
        """Handle native thermostat actions (set setpoint, set mode) from Indigo UI.

        Indigo routes its built-in thermostat actions through this method when
        someone clicks the thermostat UI or runs a thermostat action group.
        """
        if dev.deviceTypeId != "roomClimate":
            return
        r = self.rooms.get(dev.id)
        if r is None:
            return
        now = time.time()
        try:
            atype = action.thermostatAction
            if atype == indigo.kThermostatAction.SetHeatSetpoint:
                value = float(action.actionValue)
                dev.updateStateOnServer("setpointHeat", value)
                self._log(dev, LOG_BASIC, f"Heat setpoint set to {value:.1f}°")
                self._roomTick(dev)
            elif atype == indigo.kThermostatAction.SetCoolSetpoint:
                value = float(action.actionValue)
                dev.updateStateOnServer("setpointCool", value)
                self._log(dev, LOG_BASIC, f"Cool setpoint set to {value:.1f}°")
                self._roomTick(dev)
            elif atype == indigo.kThermostatAction.SetHvacMode:
                mode = int(action.actionMode)
                dev.updateStateOnServer("hvacOperationMode", mode)
                if mode != self.HVAC_OFF:
                    r["last_remembered_mode"] = self._modeIntToString(mode)
                mode_name = self._modeIntToString(mode)
                self._log(dev, LOG_BASIC, f"Mode set to {mode_name}")
                self._roomTick(dev)
            elif atype == indigo.kThermostatAction.RequestStatusAll:
                self._roomTick(dev)
        except Exception as e:
            self.logger.error(f"[{dev.name}] Error handling thermostat action: {e}", exc_info=True)

    def _modeIntToString(self, mode):
        return {
            self.HVAC_OFF: "off",
            self.HVAC_HEAT: "heat",
            self.HVAC_COOL: "cool",
            self.HVAC_AUTO: "auto",
            self.HVAC_PROGRAM_HEAT: "program_heat",
            self.HVAC_PROGRAM_COOL: "program_cool",
            self.HVAC_PROGRAM_AUTO: "program_auto",
        }.get(mode, "unknown")

    def _modeStringToInt(self, mode_str):
        return {
            "off": self.HVAC_OFF,
            "heat": self.HVAC_HEAT,
            "cool": self.HVAC_COOL,
            "auto": self.HVAC_AUTO,
        }.get(mode_str, self.HVAC_OFF)

    def actionRoomSetHeatSetpoint(self, action, dev):
        value = action.props.get("value", "").strip()
        if not value:
            return
        resolved = self._resolve_number(dev, value, default=None)
        if resolved is None:
            return
        dev.updateStateOnServer("setpointHeat", resolved)
        self._log(dev, LOG_BASIC, f"Heat setpoint set to {resolved:.1f}°")
        self._roomTick(dev)

    def actionRoomSetCoolSetpoint(self, action, dev):
        value = action.props.get("value", "").strip()
        if not value:
            return
        resolved = self._resolve_number(dev, value, default=None)
        if resolved is None:
            return
        dev.updateStateOnServer("setpointCool", resolved)
        self._log(dev, LOG_BASIC, f"Cool setpoint set to {resolved:.1f}°")
        self._roomTick(dev)

    def actionRoomSetMode(self, action, dev):
        mode_str = action.props.get("mode", "off")
        mode_int = self._modeStringToInt(mode_str)
        dev.updateStateOnServer("hvacOperationMode", mode_int)
        r = self.rooms.get(dev.id)
        if r and mode_int != self.HVAC_OFF:
            r["last_remembered_mode"] = mode_str
        self._log(dev, LOG_BASIC, f"Mode set to {mode_str}")
        self._roomTick(dev)

    def actionRoomClearManualOverride(self, action, dev):
        r = self.rooms.get(dev.id)
        if not r:
            return
        if r["manual_override_until"]:
            self._log(dev, LOG_BASIC, "Manual override manually cleared")
            r["manual_override_until"] = None
            r["manual_override_reason"] = ""
            self._trigger("roomManualOverrideEnded", dev)
            self._roomTick(dev)

    def actionRoomSyncComponents(self, action, dev):
        r = self.rooms.get(dev.id)
        if not r:
            return
        self._log(dev, LOG_BASIC, "Force-syncing all components to current room state")
        # Clear last_pushed so the sync re-pushes everything
        r["component_last_pushed"] = {}
        self._roomTick(dev)

    # ---------- per-device logging ----------

    def _log(self, dev, level, msg):
        """Log msg if device's level allows it (or plugin global debug is on)."""
        # Diagnostic window forces everything to visible info level
        if self._isDiagnosticActive():
            self.logger.info(f"[{dev.name}] [diag] {msg}")
            return
        if self.global_debug:
            self.logger.debug(f"[{dev.name}] {msg}")
            return
        dev_level_str = dev.ownerProps.get("logLevel", "basic")
        dev_level = LOG_LEVEL_NAMES.get(dev_level_str, LOG_BASIC)
        if level > dev_level:
            return
        if level == LOG_BASIC:
            self.logger.info(f"[{dev.name}] {msg}")
        elif level == LOG_DETAILED:
            self.logger.info(f"[{dev.name}] [detail] {msg}")
        elif level == LOG_DEBUG:
            self.logger.debug(f"[{dev.name}] {msg}")
