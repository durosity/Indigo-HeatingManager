# Heating Manager — Indigo Plugin

An Indigo plugin for orchestrating home heating systems. Built around three device types that can be used together or independently.

> **Beta.** This is a public beta of a substantial plugin. Some features have been tested against a real-world UK heating system but every home is different — please review your configuration carefully and report issues.

## Device types

### Hot Water Tank
Dual-fuel (gas + electric) hot water tank control with:
- Two temperature sensors (top + bottom) with configurable weighting
- Two heat sources (gas/boiler + electric/immersion), each with availability time windows
- Schedule-driven fuel switching
- Boost mode using one or both fuels
- Target and minimum temperature control with hysteresis and safety cap
- Heat-up ETA estimation, learned per fuel from observation
- Presence-triggered heating
- Robust fault detection with multiple guards against false positives
- Optional automatic fuel fallback on fault
- Hot-water draw detection
- Heat-loss rate learning when idle
- Legionella cycle tracking
- Heat source internal thermostat cutoff awareness
- Solar input awareness (passive heat input handled gracefully)

### Heating Zone
Combines one or more TRVs/thermostats with a heating relay:
- Multi-select of TRV/thermostat devices
- Single output relay (your boiler call-for-heat)
- Universal TRV evaluation that works across manufacturers (Qubino, Netatmo, etc.)
- Hysteresis to prevent short-cycling
- Force on/off actions for manual override
- Stuck-on protection
- Optional feed-sensor fault detection (catches boiler not firing)

### Room Climate
Combines underlying heating and cooling devices into a single thermostat-style abstraction:
- Native Indigo thermostat device — works with control pages, HomeKit bridges, etc.
- Multiple heating components (TRVs, relays) and cooling components (thermostats, relays) per room
- Pluggable room sensor — any temperature-providing device in Indigo
- Pass-through or force-drive TRV control strategies
- Off / Heat / Cool / Auto modes
- Window sensors with optional auto-pause on open
- Door sensors with optional pause behaviour
- Optional humidity sensor (read-only)
- Optional outdoor temperature sensor (read-only)
- Manual override detection — when you adjust a TRV by hand, the plugin backs off rather than fighting

## Installation

1. Download the latest `HeatingManager.indigoPlugin.zip` from the [releases](https://github.com/Durosity/HeatingManager/releases) page
2. Unzip — you should get a `HeatingManager.indigoPlugin` bundle
3. Double-click the bundle (or drag onto Indigo) to install
4. Enable the plugin in Indigo's Plugins menu

The plugin uses Indigo's standard plugin packaging. No external services or accounts required.

## Quick start

### Hot Water Tank

1. Plugins menu → Heating Manager → New Device → Hot Water Tank
2. Pick your top and bottom temperature sensor devices and states
3. Pick your gas and electric relay devices
4. Set availability windows — e.g. gas `05:30-00:30`, electric `00:30-05:30` (one window can wrap past midnight)
5. Set target temperature, minimum temperatures, and max safety cap
6. (Optional) Configure boost defaults, presence switches, feed sensor, solar input, tank specs
7. Save — the plugin validates that fuel availability covers all 24 hours

### Heating Zone

1. New Device → Heating Zone
2. Multi-select the TRVs/thermostats in this zone
3. Pick the heating relay
4. Save and turn on — the relay will follow your TRVs' demand for heat

### Room Climate

1. New Device → Room Climate
2. Pick the room's temperature sensor
3. Pick heating components (TRVs and/or relays) and cooling components
4. Set default heat/cool setpoints
5. (Optional) Configure TRV control strategy, window/door sensors, humidity, outdoor sensor, manual override behaviour
6. Save — the device appears in Indigo as a native thermostat with the standard setpoint and mode controls

## Configuration notes

### Variable substitution

Any numeric field accepts `%%v:VARIABLE_ID%%` where `VARIABLE_ID` is an Indigo variable's numeric ID. Resolution happens live so variable changes take effect on the next tick.

### Heat source geometry (Hot Water Tank)

Tell the plugin where each fuel heats the tank from — Bottom (typical indirect gas), Middle (typical immersion), Top, or Throughout. The plugin uses this to measure heat-up rates against the right sensor and to interpret stratification correctly.

### Heat source cutoff temperatures (Hot Water Tank)

If a heat source has an internal thermostat that cuts out below your target (common with immersion heaters — many UK units cut out at 60-65°C), enter that temperature in the Gas/Electric cutoff field. The plugin won't fault when the heat source has shut itself off internally.

### Fault tolerance (Hot Water Tank)

The plugin guards against false-positive faults with several mechanisms:
- **Draw detection** — rapid cooling indicates somebody using hot water; fault check suspends
- **Saturation guard** — skip rate check when the relevant sensor is near target
- **Stratification guard** — skip when top/bottom temps are wildly different
- **Solar guard** — if solar is active, rate measurements aren't reliable
- **Fuel transition settle time** — give a new fuel time to take effect after switching
- **Heat source cutoff guard** — if internal thermostats have cut out

### Diagnostic mode

For investigating intermittent issues, use **Plugins → Heating Manager → Start Diagnostic Window** to enable verbose logging for a configurable period. **Dump Recent Errors to Log** writes the circular error buffer (last 50 errors with full context snapshots) to the log on demand.

## Status

Active development. Built and tested against a real UK heating system but other configurations may need different defaults. See PENDING_FEATURES.md for upcoming work.

## License

MIT. See LICENSE.

## Acknowledgements

Built using Anthropic's Claude as a collaborative development assistant.
