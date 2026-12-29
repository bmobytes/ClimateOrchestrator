"""Behavioral relay-handoff tests (LAB-531, Codex review B2/B3).

Runs the real scripts.yaml / switches.yaml / climate.yaml through the small
interpreter in esphome_sim.py and checks relay timing at the passthrough -> climate
handoff:

  * a heat call within 10 s of passthrough off starts W1 only after the resync has
    finished and at least 10 s after the relay's actual stop (B2);
  * the resync keeps an Ecobee-started relay on until its minimum runtime, for W1
    and for a W2-only call (B3);
  * passthrough coming back during the hold aborts the resync without writes;
  * invariant, checked after every test from the write log: no relay write by
    anything but the resync itself or the passthrough mirror while the resync
    is running (resync state is captured at each write, not after advancing).

Run: python -m unittest discover -s tests   (needs PyYAML)
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from esphome_sim import load_sim  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..", "thermostat-config", "packages")
MIN_RUN_S = 5 * 60  # min_heat_run_minutes initial_value
MIN_OFF_S = 10


HVAC_RELAYS = ("heat_stage1_relay", "heat_stage2_relay", "cool_relay", "fan_relay")
RESYNC_OWNERS = ("passthrough_resync", "update_passthrough_relays", None)  # None: test-driven


def assert_no_writes_during_resync(tc, sim):
    bad = [w for w in sim.writes_during("passthrough_resync", exempt=RESYNC_OWNERS) if w[1] in HVAC_RELAYS]
    tc.assertEqual(bad, [], "relay written by another owner while passthrough_resync was running")


class Handoff(unittest.TestCase):
    def setUp(self):
        self.sim = load_sim(ROOT, numbers={"min_heat_run_minutes": 5, "min_cool_run_minutes": 5},
                            globals_={"boot_lockout": False})
        s = self.sim
        s.G["passthrough_mode_active"] = True
        s.state["ecobee_passthrough_mode"] = True

    def tearDown(self):
        assert_no_writes_during_resync(self, self.sim)

    def ecobee(self, relay, on):
        # Ecobee output changes; the passthrough mirror script drives the relay.
        inp = {"heat_stage1_relay": "ecobee_w1_input", "heat_stage2_relay": "ecobee_w2_input"}[relay]
        self.sim.G[inp] = on
        self.sim.execute("update_passthrough_relays")
        self.assertEqual(self.sim.state[relay], on)

    def passthrough_off(self):
        self.sim._writer = None
        self.sim.switch("ecobee_passthrough_mode", False)
        self.t_off = self.sim.t

    def heat_call(self):
        self.sim.G["__action"] = "HEATING"
        self.sim.trigger(self.sim.climate["heat_action"], "heat_action")

    def after(self, times, t0):
        return [t for t in times if t >= t0 - 1e-9]

    def assert_heat_restart_ok(self, stop_relay, earliest_stop):
        s = self.sim
        stops = self.after(s.writes(stop_relay, False, "passthrough_resync"), self.t_off)
        self.assertTrue(stops, "resync never turned the Ecobee relay off")
        t_stop = stops[0]
        self.assertGreaterEqual(t_stop, earliest_stop - 1e-9, "relay dropped before minimum runtime")
        self.assertEqual(s.G["last_heat_stop_time"], int(round(t_stop * 1000)))
        ons = self.after(s.writes("heat_stage1_relay", True), self.t_off)
        self.assertTrue(ons, "heat never restarted after handoff")
        self.assertEqual(s.writes("heat_stage1_relay", True)[-len(ons):][0], ons[0])
        self.assertGreaterEqual(ons[0], t_stop + MIN_OFF_S - 1e-9, "W1 restarted inside minimum off time")
        on_writes = [w for w in s.log if w[1] == "heat_stage1_relay" and w[2] and w[0] == ons[0]]
        self.assertNotIn("passthrough_resync", on_writes[0][4], "W1 restarted while resync still running")
        self.assertTrue(s.state["heat_stage1_relay"])
        return t_stop, ons[0]

    def test_heat_call_within_10s_of_passthrough_off(self):
        # B2: W1 has run long enough, so resync drops it at once; heat_action
        # fires 1 s later and must wait for the resync and the 10 s off time.
        self.ecobee("heat_stage1_relay", True)
        self.sim.advance(20 * 60)
        self.sim.G["__action"] = "HEATING"
        self.passthrough_off()
        self.sim.advance(1)
        self.heat_call()
        while self.sim.t < self.t_off + MIN_OFF_S - 0.05:
            self.assertFalse([t for t in self.after(self.sim.writes("heat_stage1_relay", True), self.t_off)],
                             f"W1 on at {self.sim.t - self.t_off:.1f}s")
            self.sim.advance(0.1)
        self.sim.advance(10)
        _, t_on = self.assert_heat_restart_ok("heat_stage1_relay", self.t_off)
        self.assertLess(t_on - self.t_off, 15)

    def test_heat_call_while_resync_holds_for_min_runtime(self):
        # B2 + B3: W1 started by the Ecobee 1 min ago; resync holds it for the
        # minimum runtime, then off, then heat back on >= 10 s later.
        self.ecobee("heat_stage1_relay", True)
        t_start = self.sim.t
        self.sim.advance(60)
        self.passthrough_off()
        self.sim.advance(1)
        self.heat_call()
        self.sim.advance(MIN_RUN_S + 30)
        self.assert_heat_restart_ok("heat_stage1_relay", t_start + MIN_RUN_S)

    def test_w2_only_call_keeps_min_runtime(self):
        # B3: passthrough mirrors W2 independently; a W2-only call 30 s old
        # must not be dropped before its minimum runtime.
        self.ecobee("heat_stage2_relay", True)
        t_start = self.sim.t
        self.sim.advance(30)
        self.passthrough_off()
        self.sim.advance(MIN_RUN_S)
        stops = self.after(self.sim.writes("heat_stage2_relay", False), self.t_off)
        self.assertTrue(stops)
        self.assertGreaterEqual(stops[0], t_start + MIN_RUN_S - 1e-9)
        self.assertFalse(self.after(self.sim.writes("heat_stage1_relay", True), self.t_off))

    def test_w2_only_then_heat_call_respects_min_off(self):
        self.ecobee("heat_stage2_relay", True)
        t_start = self.sim.t
        self.sim.advance(30)
        self.passthrough_off()
        self.sim.advance(2)
        self.heat_call()
        self.sim.advance(MIN_RUN_S + 30)
        self.assert_heat_restart_ok("heat_stage2_relay", t_start + MIN_RUN_S)

    def test_passthrough_back_on_during_hold_aborts_resync(self):
        self.ecobee("heat_stage1_relay", True)
        self.sim.advance(60)
        self.passthrough_off()
        self.sim.advance(1)
        self.heat_call()
        self.sim.advance(30)
        self.sim.switch("ecobee_passthrough_mode", True)
        self.sim.advance(MIN_RUN_S)
        climate_writes = [w for w in self.sim.log if w[3] in ("passthrough_resync", "run_heat_cycle")
                          and w[1] in ("heat_stage1_relay", "heat_stage2_relay", "cool_relay")]
        self.assertEqual(climate_writes, [])
        self.assertTrue(self.sim.state["heat_stage1_relay"])


class ClimateShortCycle(unittest.TestCase):
    """The heat cycle's own minimum off gate, without passthrough or resync."""

    def test_heat_call_soon_after_idle_waits_min_off(self):
        sim = load_sim(ROOT, numbers={"min_heat_run_minutes": 5, "min_cool_run_minutes": 5},
                       globals_={"boot_lockout": False})
        sim.G["__action"] = "HEATING"
        sim.trigger(sim.climate["heat_action"], "heat_action")
        self.assertTrue(sim.state["heat_stage1_relay"])
        sim.advance(6 * 60)
        sim.G["__action"] = "IDLE"
        sim.trigger(sim.climate["idle_action"], "idle_action")
        sim.advance(1)
        self.assertFalse(sim.state["heat_stage1_relay"])
        t_stop = sim.writes("heat_stage1_relay", False)[-1]
        sim.advance(1)
        sim.G["__action"] = "HEATING"
        sim.trigger(sim.climate["heat_action"], "heat_action")
        sim.advance(15)
        ons = [t for t in sim.writes("heat_stage1_relay", True) if t > t_stop]
        self.assertTrue(ons)
        self.assertGreaterEqual(ons[0], t_stop + MIN_OFF_S - 1e-9)
        assert_no_writes_during_resync(self, sim)


if __name__ == "__main__":
    unittest.main()
