"""Relay ownership and timing invariants for the thermostat firmware (LAB-531).

Static checks on the ESPHome YAML. ESPHome has no simulator for this board, so
these tests pin the structure that keeps the relays safe:

  * climate actions never queue behind passthrough (no wait_until on it) and
    never write a relay directly outside a passthrough/handoff guard;
  * every HVAC relay write in the cycle scripts sits in the `else` branch of a
    guard that checks passthrough_mode_active AND passthrough_resync;
  * heat/cool starts also recheck the climate action (demand) at the guard;
  * the heat cycle holds for the minimum off time from the relay's real stop;
  * passthrough_resync honours the physical minimum runtime before it turns
    relays off, and the passthrough switch stops every cycle script.

Run: python -m unittest discover -s tests   (needs PyYAML)
"""

import os
import unittest

import yaml

ROOT = os.path.join(os.path.dirname(__file__), "..", "thermostat-config", "packages")
HVAC_RELAYS = {"heat_stage1_relay", "heat_stage2_relay", "cool_relay", "fan_relay"}
CYCLE_SCRIPTS = ("run_heat_cycle", "run_cool_cycle", "run_idle_cycle")


class _Loader(yaml.SafeLoader):
    pass


def _tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_Loader.add_multi_constructor("!", _tag)


def load(name):
    with open(os.path.join(ROOT, name)) as f:
        return yaml.load(f, Loader=_Loader)


def cond_text(cond):
    return yaml.safe_dump(cond) if not isinstance(cond, str) else cond


def relay_writes(actions, guards=()):
    """Yield (action, relay, guards) for every switch.turn_on/off of an HVAC relay.

    guards is a tuple of (condition_text, branch) for every enclosing `if`.
    """
    for act in actions or []:
        if not isinstance(act, dict):
            continue
        for key, val in act.items():
            if key in ("switch.turn_on", "switch.turn_off"):
                relay = val if isinstance(val, str) else (val or {}).get("id")
                if relay in HVAC_RELAYS:
                    yield key, relay, guards
            elif key == "if":
                c = cond_text(val.get("condition"))
                yield from relay_writes(val.get("then"), guards + ((c, "then"),))
                yield from relay_writes(val.get("else"), guards + ((c, "else"),))
            elif key in ("then", "else"):
                yield from relay_writes(val, guards)


def owned_by_climate(guards, extra=()):
    for c, branch in guards:
        if branch == "else" and "passthrough_mode_active" in c and "passthrough_resync).is_running()" in c:
            if all(e in c for e in extra):
                return True
    return False


def waits_on_passthrough(actions):
    for act in actions or []:
        if isinstance(act, dict) and "wait_until" in act:
            if "passthrough_mode_active" in cond_text(act["wait_until"]) and "is_running" not in cond_text(act["wait_until"]):
                return True
    return False


class RelayOwnership(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scripts = {s["id"]: s for s in load("scripts.yaml")["script"]}
        cls.climate = load("climate.yaml")["climate"][0]
        cls.switches = {s.get("id"): s for s in load("switches.yaml")["switch"]}

    def test_climate_actions_do_not_queue_behind_passthrough(self):
        # B1: a pending idle/fan action resumed after passthrough and cut Ecobee outputs.
        for name, actions in self.climate.items():
            if name.endswith("_action"):
                self.assertFalse(waits_on_passthrough(actions), f"{name} waits on passthrough")

    def test_climate_action_relay_writes_are_guarded(self):
        for name, actions in self.climate.items():
            if not name.endswith("_action"):
                continue
            for key, relay, guards in relay_writes(actions):
                self.assertTrue(owned_by_climate(guards), f"{name}: {key} {relay} unguarded")

    def test_idle_relays_live_in_a_stoppable_script(self):
        idle = self.climate["idle_action"]
        self.assertFalse(list(relay_writes(idle)), "idle_action writes relays directly")
        self.assertIn({"script.execute": "run_idle_cycle"}, idle)

    def test_cycle_script_relay_writes_are_guarded(self):
        demand = {
            "run_heat_cycle": ("CLIMATE_ACTION_HEATING",),
            "run_cool_cycle": ("CLIMATE_ACTION_COOLING",),
            "run_idle_cycle": (),
        }
        for sid in CYCLE_SCRIPTS:
            writes = list(relay_writes(self.scripts[sid]["then"]))
            self.assertTrue(writes, f"{sid} has no relay writes")
            for key, relay, guards in writes:
                self.assertTrue(owned_by_climate(guards, demand[sid]),
                                f"{sid}: {key} {relay} lacks ownership/demand guard")

    def test_idle_rechecks_ownership_after_each_wait(self):
        # B1: every relay write in run_idle_cycle is guarded by an `if` placed after the waits.
        then = self.scripts["run_idle_cycle"]["then"]
        for key, relay, guards in relay_writes(then):
            self.assertGreaterEqual(len([g for g in guards if g[1] == "else"]), 2, f"{key} {relay}")

    def test_heat_holds_for_handoff_and_min_off_time(self):
        # B2: heat_action right after passthrough off restarted heat immediately.
        text = yaml.safe_dump(self.scripts["run_heat_cycle"])
        self.assertIn("passthrough_resync).is_running()", text)
        self.assertIn("last_heat_stop_time", text)
        off = yaml.safe_dump(self.switches["heat_stage1_relay"]["on_turn_off"])
        self.assertIn("last_heat_stop_time) = millis()", off)

    def test_cool_holds_for_handoff_and_compressor_lockout(self):
        text = yaml.safe_dump(self.scripts["run_cool_cycle"])
        self.assertIn("passthrough_resync).is_running()", text)
        self.assertIn("last_compressor_stop_time", text)

    def test_resync_honours_min_runtime_before_relays_off(self):
        # B3: resync dropped an Ecobee-started relay before its minimum runtime.
        then = self.scripts["passthrough_resync"]["then"]
        first_write = next(i for i, a in enumerate(then) if list(relay_writes([a])))
        waits = [a for a in then[:first_write] if isinstance(a, dict) and "wait_until" in a]
        self.assertTrue(waits, "no wait before relays off")
        w = cond_text(waits[0]["wait_until"])
        self.assertIn("min_heat_run_minutes", w)
        self.assertIn("min_cool_run_minutes", w)
        self.assertIn("heat_stage1_start_time", w)

    def test_resync_stops_cycle_scripts(self):
        then = self.scripts["passthrough_resync"]["then"]
        for sid in CYCLE_SCRIPTS:
            self.assertIn({"script.stop": sid}, then)

    def test_passthrough_on_stops_every_climate_writer(self):
        on = self.switches["ecobee_passthrough_mode"]["on_turn_on"] if "ecobee_passthrough_mode" in self.switches else None
        if on is None:
            on = next(s for s in self.switches.values() if s.get("name") == "Ecobee Passthrough Mode")["on_turn_on"]
        for sid in CYCLE_SCRIPTS + ("passthrough_resync",):
            self.assertIn({"script.stop": sid}, on)


if __name__ == "__main__":
    unittest.main()
