"""Rego6xxHeatPumpDriver: Rego 6xx heat pump (IVT/Bosch/Carrier etc.) via the Home Assistant integration
regoheatpump-ha (https://github.com/crnjan/regoheatpump-ha), read and controlled through the integration's own entities.

The driver needs no custom additions (template sensors, helpers, etc.) in Home Assistant: the integration's
standard entities are used as they are.

Entity IDs and the entity prefix
    Home Assistant builds entity IDs as <domain>.<room>_<device name>_<entity name>, e.g.
    binary_sensor.roomname_heat_pump_additional_heat_3kw. The driver only knows the <entity name> part and
    finds the prefix ("roomname_heat_pump_") in one of these ways, in this order:
      1. cfg "entity_prefix": explicit prefix, e.g. "roomname_heat_pump_" (the trailing "_" is optional)
      2. auto-detection: the prefix shared by the Rego-specific entities heat_curve_fine_adj and
         curve_infl_by_in_temp among the known HA entities. Refuses to guess if several units match
         (then set entity_prefix) or if the entities are not found in the state cache.
    Individual entities can always be overridden with a full ID in the "entities" dict (an empty string disables
    an entity). Entities are never matched by name alone (only through the shared prefix), so the driver cannot
    end up writing to an unrelated entity from another device.

Entity names (Rego register in parentheses, see rago600.sourceforge.io):
    indoor_temp            sensor.<prefix>indoor                        room sensor GT5
    outdoor_temp           sensor.<prefix>outdoor                       outdoor sensor GT2
    forward_temp           sensor.<prefix>radiator_forward              supply line GT4
    return_temp            sensor.<prefix>radiator_return               return line GT1
    water_temp             sensor.<prefix>hot_water                     hot water GT3
    compressor             binary_sensor.<prefix>compressor             compressor running (device class RUNNING)
    room_target            number.<prefix>indoor_temp_setting           desired indoor temperature (0021)
    curve_offset           number.<prefix>heat_curve_fine_adj           heat curve fine adjustment = offset (0001)
    curve_infl             number.<prefix>curve_infl_by_in_temp         room sensor influence on the curve (0022)
    hot_water_target       number.<prefix>hot_water_target              hot water target value (GT3 target)
    hot_water_hysteresis   number.<prefix>hot_water_target_hysteresis   hot water hysteresis
    heating_start          number.<prefix>radiator_return_on            return temp for heating start (GT1 on, 006F);
                                                                        currently unused (read-only in the integration)
    additional_heat_3kw    binary_sensor.<prefix>additional_heat_3kw    additional heat, 3 kW stage running
    additional_heat_6kw    binary_sensor.<prefix>additional_heat_6kw    additional heat, 6 kW stage running
    add_heat_power_percent sensor|number.<prefix>add_heat_power_percent additional heat power in % (optional)

Rego has no degree-minutes counter, so degree_minutes is always None.

Estimated electrical power (_power_w, W): pumps_w (always) + compressor_w (compressor running) + additional
heat (3 kW and/or 6 kW stage) scaled by add_heat_power_percent (100% if that entity is unavailable) and by max allowed power (33%,67% or 100%). None if neither
pumps_w nor compressor_w is configured, or if a state is unknown.

REQUIRED:
    offset_normal - must be present in cfg (the house's normal fine adjustment, e.g. 0.0 or +1.5) and be a number; no
                    default value, since a wrong value gives the wrong indoor temperature in every mode
    pumps_w - consumption of the cold and warm pumps (necessary if power calculation is desired)
    compressor_w - consumption of the compressor (necessary if power calculation is desired)

The curve offset is not controlled from set_room_temp but through _write_curve_offset (called by the parent class):
    set_room_temp only writes room_target, and only when that has an effect: if curve_infl (Rego 0022, the room
    sensor's influence on the curve) is lower than curve_infl_min (default 1), or unknown, the room target would be
    ineffective, so set_room_temp honestly returns False without writing.

Hot water and heating:
    set_water_stop_temp(T)    -> hot_water_target = T - hot_water_hysteresis/2, limited to hw_min..hw_max
                                 (False if the hysteresis cannot be read)
    set_water_start_temp, set_heating_start_temp, set_operating_mode -> False (not supported)

cfg keys: offset_normal (required), entity_prefix, curve_infl_min (1), offset_min (-10), offset_max (10),
hw_min (35), hw_max (54), pumps_w, compressor_w.
"""

from drivers.host import homeassistant
from drivers.heatpump import HeatPumpDriver

# key -> (candidate domains, entity name). Full entity ID = <domain>.<prefix><entity name>.
ENTITY_NAMES = {
    "indoor_temp": (("sensor",), "indoor"),
    "outdoor_temp": (("sensor",), "outdoor"),
    "forward_temp": (("sensor",), "radiator_forward"),
    "return_temp": (("sensor",), "radiator_return"),
    "water_temp": (("sensor",), "hot_water"),
    "compressor": (("binary_sensor",), "compressor"),
    "room_target": (("number",), "indoor_temp_setting"),
    "curve_offset": (("number",), "heat_curve_fine_adj"),
    "curve_infl": (("number",), "curve_infl_by_in_temp"),
    "hot_water_target": (("number",), "hot_water_target"),
    "hot_water_hysteresis": (("number",), "hot_water_target_hysteresis"),
    "heating_start": (("number",), "radiator_return_on"),
    "additional_heat_3kw": (("binary_sensor",), "additional_heat_3kw"),
    "additional_heat_6kw": (("binary_sensor",), "additional_heat_6kw"),
    "add_heat_power_percent": (("sensor", "number"), "add_heat_power_percent"),
}

# Rego-specific entities used to auto-detect the prefix (must all share the same prefix)
_ANCHORS = ("curve_offset", "curve_infl")

_READ = ("indoor_temp", "outdoor_temp", "forward_temp", "return_temp", "water_temp")

_ADD_HEAT_3KW_W = 3000.0
_ADD_HEAT_6KW_W = 6000.0


def _binary_state(raw) -> bool | None:
    """HA binary_sensor states are exactly 'on'/'off'. Anything else (unavailable, unknown, missing)
    returns None, so an unreadable sensor is never treated as 'compressor stopped'."""
    s = str(raw).strip().lower() if raw is not None else ""
    return True if s == "on" else False if s == "off" else None


def _normalize_prefix(prefix: str) -> str:
    p = prefix.strip().lower()
    return p if p.endswith("_") else p + "_"


class Rego6xxHeatPumpDriver(HeatPumpDriver):
    def __init__(self, entities: dict | None = None, cfg: dict | None = None):
        entities = entities or {}
        self._cfg = cfg or {}
        self._warned = set()
        # Explicit full IDs win over the prefix; an empty value disables an entity. (HA entity IDs are lowercase.)
        self._explicit = {k: v.strip().lower() for k, v in entities.items() if isinstance(v, str) and "." in v}
        self._disabled = {k for k, v in entities.items() if k in ENTITY_NAMES and not v}
        prefix = self._cfg.get("entity_prefix")
        self._prefix = _normalize_prefix(prefix) if isinstance(prefix, str) and prefix.strip() else None
        self._e = dict(self._explicit)  # key -> entity ID; completed lazily by _ensure_resolved()
        self._resolved = False

        try:
            self._offset_normal = float(self._cfg["offset_normal"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("Rego6xxHeatPumpDriver: offset_normal is mandatory and must be a number. Check the current value for 'fine adjust' (TBC) in the heat pump integration ") from None

    # --- entity resolution -----------------------------------------------------------------------------------

    @staticmethod
    def _known_entity_ids() -> set:
        cache = getattr(homeassistant, "_states_cache", None)
        return set(cache.keys()) if isinstance(cache, dict) else set()

    def _detect_prefix(self, known: set):
        """Finds the prefix shared by all anchor entities. None if not found or ambiguous."""
        common = None
        for key in _ANCHORS:
            domains, name = ENTITY_NAMES[key]
            found = set()
            for eid in known:
                for d in domains:
                    head = d + "."
                    if eid.startswith(head) and eid.endswith(name):
                        pre = eid[len(head):len(eid) - len(name)]
                        if pre == "" or pre.endswith("_"):
                            found.add(pre)
            common = found if common is None else common & found
        if common and len(common) == 1:
            return next(iter(common))
        if common:
            self._warn_once("prefix_multi", f"ℹ️ Heatpump (Rego): several heat pump units found ({sorted(common)}) - "
                                            "set 'entity_prefix' in the heat pump config.")
        return None

    def _ensure_resolved(self):
        """Builds the key -> entity ID map once Home Assistant's states are available (retried until then)."""
        if self._resolved:
            return
        known = self._known_entity_ids()
        prefix = self._prefix if self._prefix is not None else self._detect_prefix(known)
        if prefix is None:
            self._warn_once("prefix", "ℹ️ Heatpump (Rego): could not determine the entity prefix (e.g. "
                                      "'roomname_heat_pump_') - set 'entity_prefix' in the heat pump config.")
            return
        e = {}
        for key, (domains, name) in ENTITY_NAMES.items():
            if key in self._explicit or key in self._disabled:
                continue
            candidates = [f"{d}.{prefix}{name}" for d in domains]
            e[key] = next((c for c in candidates if c in known), candidates[0])
        self._e = {**e, **self._explicit}
        self._resolved = bool(known)  # keep retrying until the state cache is populated

    # --- helpers ---------------------------------------------------------------------------------------------

    def _num(self, key):
        self._ensure_resolved()
        ent = self._e.get(key)
        if not ent:
            return None
        v = homeassistant._get_numeric_state(ent)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else None

    def _state(self, key):
        """Boolean state (True/False/None) of a binary_sensor entity, None if unknown or not configured."""
        self._ensure_resolved()
        ent = self._e.get(key)
        return _binary_state(homeassistant._get_raw_state(ent)) if ent else None

    def _cfg_num(self, key, default):
        try:
            return float(self._cfg.get(key, default))
        except (TypeError, ValueError):
            return default

    def _warn_once(self, key, msg):
        if key not in self._warned:
            print(msg)
            self._warned.add(key)

    def _write(self, key, value, label) -> bool:
        """Writes a number value (or logs it in shadow mode). False if the entity is missing."""
        self._ensure_resolved()
        ent = self._e.get(key)
        if not ent:
            return False
        from drivers.host import shadow
        if shadow.active():
            shadow.record(label, f"{ent}={value}")
            return True
        return homeassistant.set_number(ent, value)

    # --- reading ---------------------------------------------------------------------------------------------

    def read_room_target(self):
        """The room target: the state of the room_target number entity."""
        self._ensure_resolved()
        ent = self._e.get("room_target")
        if not ent:
            return None
        v = homeassistant._get_numeric_state(ent)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else None

    def read_sensors(self) -> dict:
        out = {k: self._num(k) for k in _READ}
        out["degree_minutes"] = None  # does not exist in Rego
        out["compressor_running"] = self._state("compressor")
        out["compressor_power_kw"] = None
        out["compressor_power_w"] = self._power_w()
        from drivers.host import temperature
        raw = homeassistant._states_cache.get(self._e.get("water_temp")) or {}
        out["water_temp_observation"] = temperature(
            out.get("water_temp"), raw.get("last_reported") or raw.get("last_updated"), "ha_report")
        return out

    def _power_w(self):
        """Estimated electrical power in W: pumps_w (always) + compressor_w (compressor running)
        + additional heater (3 kW and/or 6 kW stage) scaled by add_heat_power_percent (100% if unavailable).
        Returns None if neither pumps_w nor compressor_w is configured, or if a state is unknown."""
        if "pumps_w" not in self._cfg and "compressor_w" not in self._cfg:
            return None
        comp = self._state("compressor")
        h3 = self._state("additional_heat_3kw") if "additional_heat_3kw" in self._e else False
        h6 = self._state("additional_heat_6kw") if "additional_heat_6kw" in self._e else False
        if comp is None or h3 is None or h6 is None:
            return None
        total = self._cfg_num("pumps_w", 0.0)
        if comp:
            total += self._cfg_num("compressor_w", 0.0)
        heater_w = (_ADD_HEAT_3KW_W if h3 else 0.0) + (_ADD_HEAT_6KW_W if h6 else 0.0)
        if heater_w:
            pct = self._num("add_heat_power_percent")
            if pct is None:
                pct = 100.0
            total += heater_w * min(max(pct, 0.0), 100.0) / 100.0
        return round(total, 1)

    # --- control ---------------------------------------------------------------------------------------------

    def set_room_temp(self, target_c: float) -> bool:
        """Writes the room target, but only when the room sensor actually influences the curve
        (curve_infl >= curve_infl_min). Otherwise the write would be ineffective: returns False without writing
        (the curve is controlled via _write_curve_offset)."""
        self._ensure_resolved()
        if not self._e.get("room_target"):
            return False
        infl = self._num("curve_infl")
        if infl is None:
            self._warn_once("infl", "ℹ️ Heatpump (Rego): room sensor's influence on the curve (curve_infl_by_in_temp) "
                                    "could not be read - target temp not written.")
            return False
        if infl < self._cfg_num("curve_infl_min", 1):
            self._warn_once("infl_low", "ℹ️ Heatpump (Rego): room sensor doesn't affect the curve "
                                        "(curve_infl_by_in_temp below limit) - target temp not written.")
            return False
        v = round(min(max(float(target_c), 5.0), 30.0), 1)
        return self._write("room_target", v, "Heatpump (Rego)")

    def _write_curve_offset(self, offset: float) -> bool:
        """Writes the heat curve offset (curve_offset = heat_curve_fine_adj), limited to offset_min..offset_max."""
        try:
            steps = float(offset)
        except (TypeError, ValueError):
            return False
        if steps != steps:
            return False
        off = round(min(max(steps, self._cfg_num("offset_min", -10.0)), self._cfg_num("offset_max", 10.0)), 1)
        return self._write("curve_offset", off, "Heatpump (Rego, curve)")

    def set_water_stop_temp(self, stop_c: float) -> bool:
        """Stop temp = target + hysteresis/2, i.e. target = stop temp - hysteresis/2."""
        try:
            stop = float(stop_c)
        except (TypeError, ValueError):
            return False
        if stop != stop:
            return False
        hyst = self._num("hot_water_hysteresis")
        if hyst is None:
            self._warn_once("hyst", "ℹ️ Heatpump (Rego): Hotwater hysteresis could not be read - stop temp not written.")
            return False
        target = min(max(stop - hyst / 2.0, self._cfg_num("hw_min", 35.0)), self._cfg_num("hw_max", 54.0))
        return self._write("hot_water_target", round(target, 1), "Heatpump (Rego, hotwater)")

    def set_water_start_temp(self, target_c: float) -> bool:
        return False

    def set_heating_start_temp(self, target_c: float) -> bool:
        return False

    def set_operating_mode(self, mode) -> bool:
        return False
