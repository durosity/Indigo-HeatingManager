# Changelog

## v1.4.1 - 2026-12-04

First public release.

### Device types
- Hot Water Tank: dual-fuel (gas/electric) control with scheduled fuel
  availability, boost, presence-triggered heating, Sleep/Wake pause actions,
  and heat-up ETA estimation learned from observation.
- Heating Zone: combines any number of TRVs/thermostats with a single
  boiler-call relay, manufacturer-agnostic (tested with Qubino and Netatmo).
- Room Climate: composes heating and cooling devices into a native Indigo
  thermostat device, with window/door sensors, manual-override detection,
  and optional humidity/outdoor sensors.

### Fault detection
- Self-calibrating rate threshold: compares actual heat-up rate against a
  percentage of each fuel's own learned rate on that specific tank, with an
  absolute-floor backstop, rather than one fixed number across every
  installation.
- Guards against false positives from hot water draws, tank saturation,
  stratification, solar input, recent fuel transitions, and heat-source
  internal thermostat cutoffs (e.g. an immersion heater's own cutout).

### Other features
- Heat-loss rate learning when the tank is idle.
- Legionella cycle tracking (both sensors above 60C for an hour).
- Optional colour-mapped Int fields per temperature sensor, for dashboards
  and control pages.
- Diagnostic window and a circular error buffer (last 50 errors with full
  state context) dumpable to the log on demand.

### Requirements
- Indigo 2025.2 or later. No external Python dependencies.
