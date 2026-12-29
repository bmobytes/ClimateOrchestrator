# Fix Plan for Stage 2 Delay & Thermal Model Issues
**Date**: February 16, 2026

## Overview
This document outlines the fixes to be applied based on issues identified in `CRITICAL_ISSUES_2026.md`.

---

## Fix 1: Correct Stage 2 Delay Calculation (CRITICAL)

### Priority: CRITICAL
### File: `packages/climate-supporting-entities/thermal-model.yaml`
### Lines: 449-498

### Current Formula (WRONG)
```yaml
{% set optimal = target_cycle - predicted_both_stages %}
```

### New Formula (CORRECT)
The delay should be calculated based on "how much time on stage 1 only" vs "time on both stages" to hit the target cycle time.

**Approach**: Use a physics-based calculation:
1. Calculate temp rise needed: `temp_needed = setpoint - current_temp`
2. Calculate time with stage 1 only: `t1 = temp_needed / net_stage1_rate`
3. Calculate time with both stages: `t_both = temp_needed / net_both_rate`
4. If `t1 <= target_cycle`: Use long delay (30 min) - stage 2 not needed
5. If `t_both >= target_cycle`: Use short delay (1 min) - need stage 2 immediately
6. Otherwise, solve for delay to hit target:
   ```
   delay = (target_cycle - t_both) * (net_both_rate / (net_both_rate - net_stage1_rate))
   ```

### Implementation
Replace lines 466-486 with corrected physics-based calculation.

---

## Fix 2: Set Correct House Parameters (CRITICAL)

### Priority: CRITICAL
### File: `packages/climate-supporting-entities/thermal-model.yaml`
### Lines: 227-245

### Changes
```yaml
thermostat_house_square_feet:
  initial: 850  # Changed from 2000

thermostat_house_year_built:
  initial: 1920  # Changed from 1980
```

### Impact
- Auto-calculated target cycle time: 25 min → 16 min
- Better aligned with actual house thermal characteristics

---

## Fix 3: Import stage2_should_engage into ESPHome (HIGH)

### Priority: HIGH
### Files:
1. `thermostat-config/packages/sensors.yaml` - Import sensor
2. `thermostat-config/packages/climate.yaml` - Use in heat action

### Changes

#### Step 3a: Import sensor (sensors.yaml)
Add after line 792:
```yaml
  - platform: homeassistant
    name: "Stage 2 Should Engage"
    id: stage2_should_engage_ha
    entity_id: binary_sensor.stage2_should_engage
    internal: false
```

#### Step 3b: Use in climate.yaml heat action
Replace lines 104-127 with:
```yaml
      # STAGE 2: Wait for delay, but check HA's stage2_should_engage
      - lambda: |-
          id(force_stage_2_requested) = false;
          ESP_LOGI("hvac", "Stage 2 delay started: %.0f min", id(stage2_delay_minutes).state);
      - wait_until:
          timeout: !lambda "return id(stage2_delay_minutes).state * 60 * 1000;"
          condition:
            lambda: |-
              // Abort wait if:
              // 1. Heating stopped
              // 2. User forced stage 2
              // 3. HA says stage 2 should engage (handles inhibit logic)
              if (!id(heat_stage1_relay).state) return true;
              if (id(force_stage_2_requested)) return true;
              if (id(stage2_should_engage_ha).state) return true;
              return false;
      # If heating still active and HA approves, engage stage 2
      - if:
          condition:
            lambda: |-
              return id(heat_stage1_relay).state && 
                     !id(heat_stage2_relay).state && 
                     id(stage2_should_engage_ha).state;
          then:
            - lambda: |-
                if (id(force_stage_2_requested)) {
                   ESP_LOGI("hvac", "Stage 2 engaging (Forced by user)");
                } else if ((millis() - id(heat_stage1_start_time)) >= (id(stage2_delay_minutes).state * 60 * 1000)) {
                   ESP_LOGI("hvac", "Stage 2 engaging (Delay elapsed, HA approved)");
                } else {
                   ESP_LOGI("hvac", "Stage 2 engaging (HA early approval - large delta or other trigger)");
                }
            - switch.turn_on: heat_stage2_relay
          else:
            - lambda: |-
                if (!id(stage2_should_engage_ha).state) {
                  ESP_LOGI("hvac", "Stage 2 NOT engaging - HA inhibit active (near setpoint or disabled)");
                } else {
                  ESP_LOGI("hvac", "Stage 2 delay finished but conditions not met");
                }
```

---

## Fix 4: Improve Delay Application Automation (MEDIUM)

### Priority: MEDIUM
### File: `packages/climate-automations/thermal-model-learning.yaml`
### Lines: 499-589

### Changes

#### Option A: Add immediate preset change trigger (simpler)
Add new automation that runs immediately on preset change:
```yaml
- id: thermal_model_preset_changed_immediate
  alias: "Thermal Model: Preset Changed - Update Delay Immediately"
  mode: restart
  trigger:
    - platform: state
      entity_id: sensor.active_preset_mode
  action:
    - service: number.set_value
      target:
        entity_id: number.smart_thermostat_stage_2_delay
      data:
        value: "{{ states('sensor.optimal_stage_2_delay') | int(5) }}"
    - service: logbook.log
      data:
        name: "Thermal Model"
        message: "Preset changed to {{ trigger.to_state.state }}, updated delay to {{ states('sensor.optimal_stage_2_delay') }} min"
```

#### Option B: Relax existing automation conditions (more complex)
Remove the heating/cooling state conditions and rely on ESPHome's stage2_should_engage logic to handle mid-cycle changes safely.

**Recommendation**: Use Option A for safety and simplicity.

---

## Fix 5: Handle Invalid Prediction Values (MEDIUM)

### Priority: MEDIUM
### File: `packages/climate-supporting-entities/thermal-model.yaml`
### Lines: 449-498 (Optimal Stage 2 Delay sensor)

### Changes
Add validation to reject 999 values from predictions:
```yaml
{% set predicted_stage1_only = states('sensor.predicted_time_to_setpoint_stage_1') | int(30) %}
{% set predicted_both_stages = states('sensor.predicted_time_to_setpoint_stage_1_2') | int(15) %}

{# If predictions are invalid (999), fall back to default #}
{% if predicted_stage1_only >= 999 or predicted_both_stages >= 999 %}
  {{ default_delay }}
{% elif predicted_stage1_only <= target_cycle %}
  ...
```

---

## Fix 6: Adjust Safety Bounds for Small Houses (LOW)

### Priority: LOW
### File: `packages/climate-automations/thermal-model-learning.yaml`
### Lines: 605-609

### Changes
Increase upper bound for stage 2 additional rate:
```yaml
# Stage 2 add: 0.2-8.0 °C/hr (increased from 6.0)
stage2_add > 8.0 or stage2_add < 0.2 or
```

Add comment explaining small house physics:
```yaml
{# Relaxed bounds for small houses (850 sqft can heat very fast!) #}
{# Stage 1: 0.4-8.0 °C/hr, Stage 2 add: 0.2-8.0 °C/hr, Loss coeff: 0.1-2.5 #}
```

---

## Fix 7: Clean Up Unit Consistency (LOW)

### Priority: LOW
### Files: Multiple

### Changes

#### 7a: Remove Fahrenheit backwards compatibility
In `thermal_model_track_cycle_start` (thermal-model-learning.yaml, lines 449-456):
```yaml
# Remove this check - always assume Celsius
temp_delta_c: >
  {% set avg_c = states('sensor.thermostat_average_temperature') | float(21) %}
  {% set sp_c = states('sensor.smart_thermostat_setpoint_celsius_robust') | float(22.2) %}
  {{ (sp_c - avg_c) | round(2) }}
```

#### 7b: Use Celsius tolerance directly
In `thermal_model_learn_from_cycle` condition (line 76):
```yaml
# Use 0.28°C (0.5°F) directly instead of converting
{{ current_c >= (setpoint_c - 0.28) }}
```

---

## Testing Plan

### Phase 1: Validation (Pre-deployment)
1. ✓ Check YAML syntax: `ha core check`
2. ✓ Validate ESPHome config: `esphome config thermostat-config/main.yaml`
3. Review template calculations in Developer Tools

### Phase 2: Initial Deployment
1. Apply Fix 2 (house parameters) - SAFE, immediate
2. Restart Home Assistant
3. Verify recommended cycle time updates to ~16 minutes
4. Monitor for 24 hours - let model start relearning

### Phase 3: Critical Fixes
1. Apply Fix 1 (delay calculation)
2. Apply Fix 5 (handle 999 values)
3. Restart Home Assistant
4. Monitor `sensor.optimal_stage_2_delay` values - should be more reasonable
5. Check logbook for delay updates

### Phase 4: ESPHome Integration
1. Apply Fix 3a (import sensor)
2. Compile and validate ESPHome
3. Flash firmware to thermostat
4. Monitor logs for stage 2 engagement messages
5. Verify near-setpoint inhibit works

### Phase 5: ESPHome Heat Action
1. Apply Fix 3b (use sensor in climate.yaml)
2. Compile and flash
3. Test heating cycle with stage 2
4. Verify HA inhibit logic is respected

### Phase 6: Improvements
1. Apply Fix 4 (preset change automation)
2. Apply Fix 6 (safety bounds)
3. Apply Fix 7 (unit cleanup)

---

## Rollback Plan

If issues occur:
1. **Home Assistant**: Restore previous package files, restart
2. **ESPHome**: Flash previous firmware version via OTA
3. **Data loss**: Learned parameters are preserved in `input_number` entities

---

## Success Criteria

### Short-term (1-3 heating cycles)
- [ ] Stage 2 delay applies correctly from HA to ESPHome
- [ ] Near-setpoint inhibit prevents stage 2 within 1.5°F of target
- [ ] Large delta trigger forces 1-minute delay
- [ ] No error messages in logs

### Medium-term (1-3 days)
- [ ] Optimal delay values are in reasonable range (2-10 minutes for this house)
- [ ] Model confidence increasing per preset
- [ ] Heating cycles completing in 15-20 minutes (close to 16-minute target)
- [ ] Stage 2 usage appropriate (20-30% of total runtime)

### Long-term (1-2 weeks)
- [ ] Model confidence > 60% for primary presets
- [ ] Learned stage 1 rates: 2.5-4.0 °C/hr (higher than default 1.5)
- [ ] Learned heat loss coefficients: 0.8-1.5 (higher than default 0.5)
- [ ] Minimal overshooting of setpoint
- [ ] Heating efficiency score > 80%

---

## Notes

### Small House Considerations
850 sqft houses are fundamentally different from the default 2000 sqft:
- **3x faster temperature response** - small thermal mass
- **Higher heat loss rate** - old construction, more surface area per volume
- **Faster heating rates** - same furnace, smaller volume
- **Shorter optimal cycles** - less thermal inertia

The model will need to learn these characteristics. Initial cycles may overshoot until confidence builds.

### Preset-Specific Learning
Each preset learns independently. For an 850 sqft house:
- **Home** (all rooms): Higher heating rate, moderate loss
- **Away** (minimal sensors): Lower apparent heating rate
- **Sleep** (bedroom only): May appear to heat faster if bedroom sensor responds quickly
- **Boost** (all sensors): Highest heating rate observations

Monitor each preset separately for proper convergence.
