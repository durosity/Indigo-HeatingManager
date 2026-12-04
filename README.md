Heating Manager Plugin for Indigo
This plugin manages home heating through three device types: a dual-fuel Hot Water Tank, a Heating Zone (TRVs plus a boiler-call relay), and Room Climate (a native Indigo thermostat built from your own heating/cooling devices).
Hot Water Tank

Two temperature sensors (top/bottom), two heat sources (gas/electric) with scheduled availability
Boost mode, presence-triggered heating, Sleep/Wake pause actions
Self-calibrating fault detection: learns each fuel's normal heat-up rate on your tank and only faults on a genuine drop below it, with guards for hot water draws, tank saturation, stratification, solar input, and heat-source internal thermostat cutoffs (e.g. an immersion heater that cuts out on its own thermostat)
Heat-loss rate learning, Legionella cycle tracking, optional colour-mapped temperature fields for dashboards

Heating Zone
Combines any number of TRVs/thermostats with a single boiler-call relay. Works across manufacturers (tested with Qubino and Netatmo) since it reads standard Indigo states rather than anything manufacturer-specific. Includes stuck-on protection and Sleep/Wake pause actions.
Room Climate
Composes your own heating and cooling devices (TRVs, relays, AC units) into one native Indigo thermostat device, so it works with control pages and HomeKit bridges. Supports window/door sensors with configurable auto-pause, optional humidity and outdoor temperature sensors, and backs off automatically if you adjust a TRV by hand.
Setup

Install the plugin by double-clicking the .indigoPlugin file
Create a new device of the type you need (Hot Water Tank / Heating Zone / Room Climate) under the Heating Manager plugin
Follow the device's own config dialog - sensor/relay pickers, schedules, and thresholds are all set per device

All numeric fields accept a plain number or an Indigo variable substitution (%%v:variableID%%).
Diagnostics
Plugins -> Heating Manager -> Start Diagnostic Window turns on verbose logging for a set period. Dump Recent Errors to Log (same menu) writes the last 50 errors, each with a full state snapshot, to the log - useful for reporting an issue.
