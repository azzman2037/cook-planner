"""Runtime state for one Cook Planner entry: inputs, plan, live tracking, log."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    AFTER_AT_TIME,
    AFTER_HOLD_OPTIONS,
    AFTER_REST_END,
    CONF_PIT_ENTITY,
    CONF_PROBE_1,
    CONF_PROBE_2,
    DOMAIN,
    EVENT_PROMPT,
    HOLD_REARM_C,
    HOLD_SAFE_C,
    KEEP_WARM_DEFAULT_C,
    KEEP_WARM_MAX_H,
    KEEP_WARM_MAX_C,
    KEEP_WARM_MIN_C,
    LOG_KEEP,
    LOGGER,
    NOTIFY_PREFIXES,
    PREP_PROMPT_WINDOW_MIN,
    RATE_MIN_SPAN_MIN,
    RATE_WINDOW_MIN,
    SAMPLE_KEEP_MIN,
    STAGE_COOKING,
    STAGE_HOLD,
    STAGE_IDLE,
    STAGE_PLANNED,
    STAGE_PREHEAT,
    STAGE_REST,
    STORAGE_VERSION,
    UPDATE_INTERVAL_S,
)
from .planner import (
    Forecast,
    Plan,
    Profiles,
    RecipeEvent,
    RecipeRun,
    build_plan,
    forecast,
    load_profiles,
    next_action,
    planned_pit,
    recipe_forecast,
    recipe_tick,
)

from .shutdown import ShutdownWatch

PROFILES_PATH = Path(__file__).parent / "profiles.json"
# Readings outside this window are treated as "no probe" (e.g. an empty socket
# reporting 316C on some GMG firmwares).
PROBE_VALID_C = (-20.0, 290.0)


def _read_temp_c(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """Read a temperature in degC from a sensor state or a climate's current temp."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    if state.domain == "climate":
        raw = state.attributes.get("current_temperature")
        unit = hass.config.units.temperature_unit
    else:
        raw = state.state
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, hass.config.units.temperature_unit)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if unit and unit != "°C":
        value = TemperatureConverter.convert(value, unit, "°C")
    return value


class CookManager:
    """Owns the cook inputs, plan and live tracking for one config entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str, options: dict[str, Any]) -> None:
        """Initialise; call :meth:`async_setup` before use."""
        self.hass = hass
        self.entry_id = entry_id
        self.pit_entity: str | None = options.get(CONF_PIT_ENTITY)
        self.probe_1_entity: str = options[CONF_PROBE_1]
        self.probe_2_entity: str | None = options.get(CONF_PROBE_2)
        self.profiles: Profiles
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}")
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._samples: deque[tuple[datetime, float]] = deque()

        # Inputs
        self.meat: str = ""
        self.cut: str = ""
        self.weight_kg: float = 3.0
        self.thickness_cm: float = 0.0
        self.wrap: str = ""
        self.serve_by: datetime = dt_util.now()
        self.keep_warm_c: float = KEEP_WARM_DEFAULT_C
        self.after_hold: str = AFTER_REST_END
        self.hold_until: datetime = dt_util.now() + timedelta(hours=1)
        # Session
        self.stage: str = STAGE_IDLE
        self.plan: Plan | None = None
        self.plan_inputs: dict[str, Any] | None = None
        self.started_at: datetime | None = None
        self.meat_on: datetime | None = None
        self.wrapped_at: datetime | None = None
        self.pulled_at: datetime | None = None
        self.hold_since: datetime | None = None
        self.rest_done: bool = False  # "rest done" sent for this hold
        # Meat-cooling alert: armed once the meat is at 62C+, sent once per drop below 60C.
        # Meat warming up from cold in a stand-alone hold never arms it.
        self.hold_armed: bool = False
        self.hold_peak_c: float | None = None
        self.shutdown = ShutdownWatch()
        self._pending_shutdown: bool = False  # keep-warm has ended: shut down next
        self._shutdown_scheduled: bool = False
        self.log: list[dict[str, Any]] = []
        # Derived each refresh
        self.probe_1_c: float | None = None
        self.probe_2_c: float | None = None
        self.pit_c: float | None = None
        self.rate_c_per_h: float | None = None
        self.forecast: Forecast | None = None
        self.advice: str = "Choose a meat, cut, weight and serve time, then Generate plan"
        self.advice_title: str | None = None
        self.advice_icon: str | None = None
        self.step: int | None = None
        self.steps: int | None = None
        self.step_remaining_min: float | None = None
        self.recommended_pit_c: float | None = None
        # Recipes and automation
        self.run: RecipeRun | None = None
        self.auto_pit: bool = True
        self._last_auto_pit: float | None = None
        self._last_notify_key: str | None = None
        self._primed = False
        self._prep_fired: set[str] = set()

    # ------------------------------------------------------------------ setup

    async def async_setup(self) -> None:
        """Load profiles and any persisted session, start listening."""
        self.profiles = await self.hass.async_add_executor_job(load_profiles, PROFILES_PATH)
        first_meat = next(iter(self.profiles.cuts))
        self.meat = first_meat
        self.cut = next(iter(self.profiles.cuts[first_meat]))
        self.wrap = self.cut_profile.wrap_default
        self.serve_by = self._default_serve_by()
        await self._async_restore()

        tracked = [e for e in (self.pit_entity, self.probe_1_entity, self.probe_2_entity) if e]
        self._unsubs.append(async_track_state_change_event(self.hass, tracked, self._on_state))
        self._unsubs.append(async_track_time_interval(self.hass, self._on_tick, timedelta(seconds=UPDATE_INTERVAL_S)))
        self._refresh()

    async def async_unload(self) -> None:
        """Stop listening and flush state."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        await self._store.async_save(self._as_store())

    def _default_serve_by(self) -> datetime:
        now = dt_util.now()
        serve = now.replace(hour=18, minute=0, second=0, microsecond=0)
        return serve if serve > now + timedelta(hours=1) else serve + timedelta(days=1)

    # -------------------------------------------------------------- listeners

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> CALLBACK_TYPE:
        """Register an entity update callback."""
        self._listeners.append(update)

        @callback
        def _remove() -> None:
            self._listeners.remove(update)

        return _remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    @callback
    def _on_state(self, _event: Event[EventStateChangedData]) -> None:
        self._refresh()

    @callback
    def _on_tick(self, _now: datetime) -> None:
        self._refresh()

    # ----------------------------------------------------------------- inputs

    @property
    def cut_profile(self):
        """Currently selected cut profile."""
        return self.profiles.cut(self.meat, self.cut)

    def cut_options(self) -> dict[str, str]:
        """Cut key -> name for the selected meat."""
        return {k: c.name for k, c in self.profiles.cuts[self.meat].items()}

    @callback
    def set_meat(self, meat: str) -> None:
        """Select a meat; resets the cut and wrap to that meat's defaults."""
        if meat not in self.profiles.cuts:
            raise HomeAssistantError(f"Unknown meat {meat}")
        self.meat = meat
        self.cut = next(iter(self.profiles.cuts[meat]))
        self.wrap = self.cut_profile.wrap_default
        self._input_changed()

    @callback
    def set_cut(self, cut: str) -> None:
        """Select a cut of the current meat."""
        if cut not in self.profiles.cuts[self.meat]:
            raise HomeAssistantError(f"Unknown cut {cut} for {self.meat}")
        self.cut = cut
        self.wrap = self.cut_profile.wrap_default
        self._input_changed()

    @callback
    def set_input(self, name: str, value: Any) -> None:
        """Set weight_kg, thickness_cm, wrap or serve_by."""
        if name == "wrap" and value not in self.profiles.wrap_methods:
            raise HomeAssistantError(f"Unknown wrap method {value}")
        if name == "keep_warm_c":
            value = min(max(float(value), KEEP_WARM_MIN_C), KEEP_WARM_MAX_C)
        if name == "after_hold" and value not in AFTER_HOLD_OPTIONS:
            raise HomeAssistantError(f"Unknown keep-warm ending {value}")
        setattr(self, name, value)
        self._input_changed()

    @callback
    def _input_changed(self) -> None:
        if self.stage == STAGE_PLANNED:
            # The shown plan no longer matches the inputs: rebuild it.
            self._build_plan()
        self._save()
        self._refresh()

    # ---------------------------------------------------------------- actions

    @callback
    def generate_plan(self) -> None:
        """Build a plan from the current inputs."""
        if self.stage in (STAGE_PREHEAT, STAGE_COOKING, STAGE_REST, STAGE_HOLD):
            raise HomeAssistantError("A cook is in progress: end it before planning a new one")
        self._roll_stale_serve_by()
        self._build_plan()
        self.stage = STAGE_PLANNED
        self._save()
        self._refresh()

    def _roll_stale_serve_by(self) -> None:
        """A serve time left over from a past cook moves to the same time today.

        If that time has also passed it moves to tomorrow, so a forgotten date
        never produces a plan that is days "late".
        """
        now = dt_util.now()
        if self.serve_by > now:
            return
        local = dt_util.as_local(self.serve_by)
        today = now.replace(hour=local.hour, minute=local.minute, second=0, microsecond=0)
        self.serve_by = today if today > now else today + timedelta(days=1)

    def _build_plan(self) -> None:
        self.plan_inputs = {
            "meat": self.meat,
            "cut": self.cut,
            "weight_kg": self.weight_kg,
            "thickness_cm": self.thickness_cm or None,
            "wrap": self.wrap,
            "serve_by": self.serve_by.isoformat(),
        }
        self.plan = self._plan_from_inputs(self.plan_inputs, dt_util.now())

    def _plan_from_inputs(self, inputs: dict[str, Any], now: datetime) -> Plan:
        return build_plan(
            self.profiles,
            self.profiles.cut(inputs["meat"], inputs["cut"]),
            weight_kg=float(inputs["weight_kg"]),
            thickness_cm=inputs.get("thickness_cm"),
            wrap=inputs.get("wrap"),
            serve_by=dt_util.parse_datetime(inputs["serve_by"]) or self.serve_by,
            now=now,
        )

    @callback
    def start(self) -> None:
        """Start the cook (preheat). Ignition itself stays with the user."""
        if self.plan is None:
            self.generate_plan()
        if self.stage not in (STAGE_PLANNED,):
            raise HomeAssistantError(f"Cannot start from stage {self.stage}")
        self.stage = STAGE_PREHEAT
        self.started_at = dt_util.now()
        self._last_auto_pit = None
        self._save()
        self._refresh()

    @callback
    def mark_meat_on(self) -> None:
        """Meat is on: the cook clock starts. Re-anchors the plan to now."""
        if self.stage not in (STAGE_PLANNED, STAGE_PREHEAT):
            raise HomeAssistantError(f"Cannot put meat on from stage {self.stage}")
        self.started_at = self.started_at or dt_util.now()
        self.meat_on = dt_util.now()
        self.stage = STAGE_COOKING
        self.run = RecipeRun() if self.plan is not None and self.plan.profile.is_recipe else None
        self._samples.clear()
        self._save()
        self._refresh()

    @callback
    def mark_wrapped(self) -> None:
        """Record the wrap."""
        if self.stage != STAGE_COOKING:
            raise HomeAssistantError("Wrap only applies while cooking")
        self.wrapped_at = dt_util.now()
        self._save()
        self._refresh()

    @callback
    def next_step(self) -> None:
        """Move a recipe on to its next step now (e.g. the bend test passed early)."""
        if self.stage != STAGE_COOKING or self.run is None or self.plan is None:
            raise HomeAssistantError("Next step only applies while cooking a recipe")
        self._refresh(advance=True)
        self._save()

    @callback
    def set_auto_pit(self, on: bool) -> None:
        """Let the planner change the pit setpoint at each planned step."""
        self.auto_pit = on
        self._last_auto_pit = None
        self._save()
        self._refresh()

    @callback
    def mark_pulled(self) -> None:
        """Meat is off: start the rest."""
        if self.stage != STAGE_COOKING:
            raise HomeAssistantError("Pull only applies while cooking")
        self.pulled_at = dt_util.now()
        self.stage = STAGE_REST
        self._save()
        self._refresh()

    @callback
    def keep_warm(self) -> None:
        """Hold the smoker at the keep-warm temperature and keep watching the probes.

        From cooking this is "pull and rest in the smoker"; from resting it moves the
        rest onto the grill; from idle or planned it is a keep-warm session on its own
        (e.g. after End cook shut the grill down). Ignition stays with the cook.
        """
        if self.stage == STAGE_HOLD:
            return
        now = dt_util.now()
        if self.stage == STAGE_COOKING:
            self.pulled_at = now
        elif self.stage != STAGE_REST:
            self.pulled_at = None  # a stand-alone hold: no rest timer
        self.stage = STAGE_HOLD
        self.hold_since = now
        self.rest_done = False
        self.hold_armed = False
        self.hold_peak_c = None
        if self.hold_until <= now:
            self.hold_until = now + timedelta(hours=1)
        self._last_auto_pit = None
        self._save()
        self._refresh()

    @callback
    def shut_down(self) -> None:
        """End anything in progress (saving the cook) and power the grill off.

        The grill firmware runs its own fan cool-down; the shutdown watch reports
        whether it did. Power-off is only sent while the grill is heating.
        """
        if self.stage != STAGE_IDLE:
            self.end()
        if self._grill_heating() and self.pit_entity and self.pit_entity.startswith("climate."):
            self.hass.async_create_task(self._async_power_off())

    @callback
    def _auto_shut_down(self) -> None:
        self._pending_shutdown = self._shutdown_scheduled = False
        if self.stage == STAGE_HOLD:
            self.shut_down()

    async def _async_power_off(self) -> None:
        try:
            await self.hass.services.async_call(
                "climate", "turn_off", {"entity_id": self.pit_entity}, blocking=True
            )
        except HomeAssistantError as err:
            LOGGER.warning("Could not power the grill off: %s", err)
            self.hass.bus.async_fire(
                EVENT_PROMPT,
                {
                    "key": f"shutdown_failed@{dt_util.now().isoformat()}",
                    "kind": "prompt",
                    "title": "Shutdown failed",
                    "message": f"The grill did not take the power-off ({err}). Turn it off at the grill.",
                },
            )

    @property
    def rest_ends(self) -> datetime | None:
        """When the planned rest finishes, for a hold that follows a cook."""
        if self.plan is None or self.pulled_at is None or not self.plan.profile.rest_min:
            return None
        return self.pulled_at + timedelta(minutes=self.plan.profile.rest_min)

    @callback
    def end(self) -> None:
        """Finish (or abandon) the cook and write it to the log."""
        if self.plan is not None and self.meat_on is not None:
            self.log.append(self._log_entry())
            self.log = self.log[-LOG_KEEP:]
        self.stage = STAGE_IDLE
        self.plan = None
        self.plan_inputs = None
        self.started_at = self.meat_on = self.wrapped_at = self.pulled_at = None
        self.hold_since = None
        self.rest_done = self.hold_armed = False
        self.hold_peak_c = None
        self.run = None
        self._samples.clear()
        self._save()
        self._refresh()

    def _log_entry(self) -> dict[str, Any]:
        assert self.plan is not None
        assert self.meat_on is not None
        end = self.pulled_at or dt_util.now()
        actual_h = (end - self.meat_on).total_seconds() / 3600
        return {
            "ended": dt_util.now().isoformat(),
            **(self.plan_inputs or {}),
            "planned_cook_h": round(self.plan.cook_hours, 2),
            "actual_cook_h": round(actual_h, 2),
            "ratio_actual_to_plan": round(actual_h / self.plan.cook_hours, 3) if self.plan.cook_hours else None,
            "meat_on": self.meat_on.isoformat(),
            "wrapped_at": self.wrapped_at.isoformat() if self.wrapped_at else None,
            "pulled_at": self.pulled_at.isoformat() if self.pulled_at else None,
            "pulled": self.pulled_at is not None,
            "held_in_smoker_min": (
                round((dt_util.now() - self.hold_since).total_seconds() / 60) if self.hold_since else None
            ),
            "keep_warm_c": self.keep_warm_c if self.hold_since else None,
            "final_probe_1_c": self.probe_1_c,
            "recipe": self.plan.profile.recipe if self.plan.profile.is_recipe else None,
            "step_reached": self.run.index + 1 if self.run else None,
        }

    # ---------------------------------------------------------------- refresh

    @callback
    def _refresh(self, advance: bool = False) -> None:
        now = dt_util.now()
        self.pit_c = _read_temp_c(self.hass, self.pit_entity)
        self.probe_1_c = self._probe(self.probe_1_entity)
        self.probe_2_c = self._probe(self.probe_2_entity)
        self._sample(now)

        self.forecast = None
        plan = self.plan
        elapsed = (now - self.meat_on).total_seconds() / 60 if self.meat_on else None
        if (
            plan is not None
            and not plan.profile.is_recipe
            and self.stage == STAGE_COOKING
            and self.meat_on
            and self.probe_1_c is not None
        ):
            self.forecast = forecast(
                plan, now=now, meat_on=self.meat_on, probe_c=self.probe_1_c, rate_c_per_h=self.rate_c_per_h
            )
        self.advice_title = self.advice_icon = None
        self.step = self.steps = self.step_remaining_min = None
        events: list[RecipeEvent] = []
        if self.stage == STAGE_HOLD:
            self._hold_tick(now, events)
        elif plan is None:
            self.advice = "Choose a meat, cut, weight and serve time, then Generate plan"
            self.recommended_pit_c = None
        elif self.stage == STAGE_COOKING and self.run is not None and self.meat_on is not None:
            was_index = self.run.index
            status = recipe_tick(
                plan,
                self.run,
                now=now,
                probe_c=self.probe_1_c,
                probe2_c=self.probe_2_c,
                pit_c=self.pit_c,
                advance=advance,
                rate_c_per_h=self.rate_c_per_h,
            )
            events.extend(status.events)
            self.advice, self.recommended_pit_c = status.advice, status.pit_c
            self.advice_title, self.advice_icon = status.title, status.icon
            self.step, self.steps, self.step_remaining_min = status.step, status.steps, status.remaining_min
            if plan.profile.stages[self.run.index].wrap and self.wrapped_at is None:
                self.wrapped_at = now
            self.forecast = recipe_forecast(
                plan, self.run, now=now, meat_on=self.meat_on, probe_c=self.probe_1_c, rate_c_per_h=self.rate_c_per_h
            )
            if events or self.run.index != was_index:
                self._save()
        else:
            self.advice, self.recommended_pit_c = next_action(
                plan,
                stage=self.stage,
                probe_c=self.probe_1_c,
                pit_c=self.pit_c,
                wrapped=self.wrapped_at is not None,
                fc=self.forecast,
                elapsed_min=elapsed,
                now=now,
            )
            if self.stage == STAGE_PLANNED:
                events.extend(self._prep_events(plan, now))
        events.extend(self._watch_shutdown(now))
        self._notify_events(events)
        if self._pending_shutdown:
            if not self._shutdown_scheduled:
                self._shutdown_scheduled = True
                self.hass.loop.call_soon(self._auto_shut_down)
        elif self.stage == STAGE_HOLD:
            # Asked for explicitly, so it applies whatever the auto-pit switch says.
            self._apply_auto_pit(self.keep_warm_c, force=True)
        elif plan is not None:
            self._apply_auto_pit(
                planned_pit(plan, stage=self.stage, probe_c=self.probe_1_c, elapsed_min=elapsed, run=self.run)
            )
        self._notify()

    def _hold_tick(self, now: datetime, events: list[RecipeEvent]) -> None:
        """Advice and alerts while keeping warm."""
        kw = self.keep_warm_c
        self.recommended_pit_c = kw
        self.advice_title, self.advice_icon = "Keeping warm", "hold"
        meats = [t for t in (self.probe_1_c, self.probe_2_c) if t is not None]
        coolest = min(meats) if meats else None
        if coolest is not None and (self.hold_peak_c is None or coolest > self.hold_peak_c):
            self.hold_peak_c = coolest
        if coolest is not None and coolest >= HOLD_REARM_C and not self.hold_armed:
            self.hold_armed = True
            self._save()
        elif coolest is not None and coolest < HOLD_SAFE_C and self.hold_armed:
            self.hold_armed = False
            self._save()
            events.append(
                RecipeEvent(
                    f"cold@{now.isoformat()}",
                    "prompt",
                    "Meat cooling",
                    f"Probe at {coolest:.0f}C, below {HOLD_SAFE_C:g}C. Serve now, or raise keep warm"
                    + (" and check the grill is lit." if not self._grill_heating() else "."),
                )
            )
        ends = self.rest_ends
        if ends is not None:
            left = (ends - now).total_seconds() / 60
            self.step_remaining_min = max(left, 0)
            if left <= 0 and not self.rest_done:
                self.rest_done = True
                self._save()
                stopping = self.after_hold == AFTER_REST_END
                events.append(
                    RecipeEvent(
                        "rest_done",
                        "ready",
                        "Rest done",
                        "Ready to serve"
                        + (f", meat {coolest:.0f}C" if coolest is not None else "")
                        + (". Shutting the grill down now." if stopping else f". Still holding at {kw:g}C."),
                    )
                )
                if stopping:
                    self._pending_shutdown = True
        if self.after_hold == AFTER_AT_TIME and now >= self.hold_until and not self._pending_shutdown:
            self._pending_shutdown = True
            events.append(
                RecipeEvent(
                    f"hold_until@{self.hold_until.isoformat()}",
                    "ready",
                    "Keep warm finished",
                    f"Held until {dt_util.as_local(self.hold_until):%H:%M} as planned. Shutting the grill down now."
                    + (f" Meat {coolest:.0f}C." if coolest is not None else ""),
                )
            )
        if (
            self.hold_since is not None
            and now - self.hold_since >= timedelta(hours=KEEP_WARM_MAX_H)
            and not self._pending_shutdown
        ):
            self._pending_shutdown = True
            events.append(
                RecipeEvent(
                    f"hold_cap@{self.hold_since.isoformat()}",
                    "prompt",
                    "Keep warm limit reached",
                    f"Kept warm for {KEEP_WARM_MAX_H} h, the most it holds. Shutting the grill down now."
                    + (f" Meat {coolest:.0f}C." if coolest is not None else ""),
                )
            )
        if not self._grill_heating():
            self.advice = f"Grill is off: tap Ignite and it will hold {kw:g}C"
        elif ends is not None and now < ends:
            self.advice = f"Resting in the smoker at {kw:g}C, {(ends - now).total_seconds() / 60:.0f} min to go"
        elif ends is not None:
            self.advice = f"Rest done: ready to serve. Holding {kw:g}C"
        else:
            held = (now - self.hold_since).total_seconds() / 60 if self.hold_since else 0
            self.advice = f"Keeping warm at {kw:g}C for {held:.0f} min"
        if self.after_hold == AFTER_AT_TIME:
            self.advice += f". Shuts down at {dt_util.as_local(self.hold_until):%H:%M}"
        elif self.after_hold == AFTER_REST_END and ends is not None and now < ends:
            self.advice += ", then shuts down"
        if coolest is not None and coolest < HOLD_SAFE_C:
            if (self.hold_peak_c or 0) >= HOLD_REARM_C:
                self.advice = f"Meat at {coolest:.0f}C, below {HOLD_SAFE_C:g}C: serve now. " + self.advice
            else:
                self.advice += f", meat {coolest:.0f}C and warming"

    def _watch_shutdown(self, now: datetime) -> list[RecipeEvent]:
        """Feed the pit climate's state to the shutdown watch."""
        if not self.pit_entity or not self.pit_entity.startswith("climate."):
            return []
        state = self.hass.states.get(self.pit_entity)
        mode = None if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE) else state.state
        before = (self.shutdown.state, self.shutdown.was_heating)
        events = self.shutdown.update(
            now, mode=mode, action=state.attributes.get("hvac_action") if state else None, pit_c=self.pit_c
        )
        if (self.shutdown.state, self.shutdown.was_heating) != before:
            self._save()
        return events

    def _grill_heating(self) -> bool:
        if not self.pit_entity or not self.pit_entity.startswith("climate."):
            return True  # a plain sensor: assume the cook runs the heat
        state = self.hass.states.get(self.pit_entity)
        return state is not None and state.state == "heat"

    def _prep_events(self, plan: Plan, now: datetime) -> list[RecipeEvent]:
        """One prompt as each prep step starts (cure, rinse, dry...).

        Only inside the first PREP_PROMPT_WINDOW_MIN of a step, so a plan made
        part-way through prep, or a restart, does not replay old steps.
        """
        current, upcoming = plan.prep_step_at(now)
        if current is None:
            return []
        key = f"prep_{current.key}@{current.start.isoformat()}"
        if key in self._prep_fired or (now - current.start).total_seconds() > PREP_PROMPT_WINDOW_MIN * 60:
            return []
        self._prep_fired.add(key)
        then = f" Next: {upcoming.name.lower()} at {upcoming.start:%a %H:%M}." if upcoming else ""
        return [RecipeEvent(key, "prompt", current.name, f"{current.action} ({current.exit}).{then}")]

    def _notify_events(self, events: list[RecipeEvent]) -> None:
        """Fire cook_planner_prompt for recipe events and for legacy advice changes."""
        for ev in events:
            self.hass.bus.async_fire(
                EVENT_PROMPT, {"key": ev.key, "kind": ev.kind, "title": ev.title, "message": ev.message}
            )
        recipe_cooking = self.run is not None and self.stage == STAGE_COOKING
        legacy = not recipe_cooking and self.stage != STAGE_HOLD
        key = self.advice[:8] if self.advice[:8] in NOTIFY_PREFIXES and legacy else None
        if self._primed and key and key != self._last_notify_key:
            self.hass.bus.async_fire(
                EVENT_PROMPT, {"key": key, "kind": "advice", "title": NOTIFY_PREFIXES[key], "message": self.advice}
            )
        self._last_notify_key = key
        self._primed = True

    def _apply_auto_pit(self, target: float | None, force: bool = False) -> None:
        """Set the grill to the planned pit temperature when the plan's step changes it.

        Only acts on a change of plan target, so a manual tweak sticks until the
        next step; never powers the grill on (ignition stays with the cook).
        """
        if not (self.auto_pit or force) or target is None or target == self._last_auto_pit:
            return
        if not self.pit_entity or not self.pit_entity.startswith("climate."):
            return
        state = self.hass.states.get(self.pit_entity)
        if state is None or state.state != "heat":
            return  # off, cooling down or offline: nothing to set yet
        temp = target
        if self.hass.config.units.temperature_unit != "°C":
            temp = TemperatureConverter.convert(target, "°C", self.hass.config.units.temperature_unit)
        self._last_auto_pit = target
        self._save()
        self.hass.async_create_task(self._async_set_pit(round(temp)))

    async def _async_set_pit(self, temp: float) -> None:
        try:
            await self.hass.services.async_call(
                "climate", "set_temperature", {"entity_id": self.pit_entity, "temperature": temp}, blocking=True
            )
        except HomeAssistantError as err:
            self._last_auto_pit = None  # try again on the next refresh
            LOGGER.warning("Could not set the pit to %s: %s", temp, err)

    def _probe(self, entity_id: str | None) -> float | None:
        value = _read_temp_c(self.hass, entity_id)
        if value is None or not PROBE_VALID_C[0] <= value <= PROBE_VALID_C[1]:
            return None
        return value

    def _sample(self, now: datetime) -> None:
        if self.probe_1_c is None:
            return
        if not self._samples or (now - self._samples[-1][0]).total_seconds() >= 20:
            self._samples.append((now, self.probe_1_c))
        cutoff = now - timedelta(minutes=SAMPLE_KEEP_MIN)
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()
        self.rate_c_per_h = rate_from_samples(list(self._samples), now)

    # ------------------------------------------------------------ persistence

    def _as_store(self) -> dict[str, Any]:
        def iso(d: datetime | None) -> str | None:
            return d.isoformat() if d else None

        return {
            "inputs": {
                "meat": self.meat,
                "cut": self.cut,
                "weight_kg": self.weight_kg,
                "thickness_cm": self.thickness_cm,
                "wrap": self.wrap,
                "serve_by": self.serve_by.isoformat(),
                "auto_pit": self.auto_pit,
                "keep_warm_c": self.keep_warm_c,
                "after_hold": self.after_hold,
                "hold_until": self.hold_until.isoformat(),
            },
            "session": {
                "stage": self.stage,
                "plan_inputs": self.plan_inputs,
                "plan_created": iso(self.plan.created) if self.plan else None,
                "started_at": iso(self.started_at),
                "meat_on": iso(self.meat_on),
                "wrapped_at": iso(self.wrapped_at),
                "pulled_at": iso(self.pulled_at),
                "hold_since": iso(self.hold_since),
                "rest_done": self.rest_done,
                "hold_armed": self.hold_armed,
                "hold_peak_c": self.hold_peak_c,
                "shutdown": self.shutdown.as_dict(),
                "recipe_run": self.run.as_dict() if self.run else None,
                "auto_pit_last": self._last_auto_pit,
            },
            "log": self.log,
        }

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(self._as_store, 5)

    async def _async_restore(self) -> None:
        data = await self._store.async_load()
        if not data:
            return
        inputs = data.get("inputs", {})
        if inputs.get("meat") in self.profiles.cuts and inputs.get("cut") in self.profiles.cuts[inputs["meat"]]:
            self.meat, self.cut = inputs["meat"], inputs["cut"]
        self.weight_kg = float(inputs.get("weight_kg", self.weight_kg))
        self.thickness_cm = float(inputs.get("thickness_cm") or 0)
        if inputs.get("wrap") in self.profiles.wrap_methods:
            self.wrap = inputs["wrap"]
        serve = dt_util.parse_datetime(inputs.get("serve_by") or "")
        if serve is not None:
            self.serve_by = serve
        self.log = list(data.get("log", []))
        self.auto_pit = bool(inputs.get("auto_pit", True))
        self.keep_warm_c = float(inputs.get("keep_warm_c") or KEEP_WARM_DEFAULT_C)
        if inputs.get("after_hold") in AFTER_HOLD_OPTIONS:
            self.after_hold = inputs["after_hold"]
        until = dt_util.parse_datetime(inputs.get("hold_until") or "")
        if until is not None:
            self.hold_until = until

        session = data.get("session") or {}
        try:
            self.shutdown = ShutdownWatch.from_dict(session.get("shutdown") or {})
        except (TypeError, ValueError) as err:
            LOGGER.warning("Discarding unreadable shutdown watch: %s", err)
        try:
            if session.get("plan_inputs"):
                created = dt_util.parse_datetime(session.get("plan_created") or "") or dt_util.now()
                self.plan_inputs = session["plan_inputs"]
                self.plan = self._plan_from_inputs(self.plan_inputs, created)
                self.stage = session.get("stage", STAGE_PLANNED)
            elif session.get("stage") == STAGE_HOLD:
                self.stage = STAGE_HOLD  # a stand-alone keep-warm has no plan
            self.rest_done = bool(session.get("rest_done"))
            self.hold_armed = bool(session.get("hold_armed"))
            self.hold_peak_c = session.get("hold_peak_c")
            for key in ("started_at", "meat_on", "wrapped_at", "pulled_at", "hold_since"):
                setattr(self, key, dt_util.parse_datetime(session.get(key) or ""))
            self._last_auto_pit = session.get("auto_pit_last")
            if session.get("recipe_run") and self.plan is not None and self.plan.profile.is_recipe:
                self.run = RecipeRun.from_dict(session["recipe_run"])
        except (KeyError, ValueError) as err:
            LOGGER.warning("Discarding unreadable saved cook session: %s", err)
            self.stage, self.plan, self.plan_inputs = STAGE_IDLE, None, None


def rate_from_samples(samples: list[tuple[datetime, float]], now: datetime) -> float | None:
    """Least-squares slope (degC/h) over the last RATE_WINDOW_MIN minutes."""
    window = [(t, v) for t, v in samples if t >= now - timedelta(minutes=RATE_WINDOW_MIN)]
    if len(window) < 3:
        return None
    span = (window[-1][0] - window[0][0]).total_seconds() / 60
    if span < RATE_MIN_SPAN_MIN:
        return None
    t0 = window[0][0]
    xs = [(t - t0).total_seconds() / 3600 for t, _ in window]
    ys = [v for _, v in window]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return None
    return round(sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / den, 1)
