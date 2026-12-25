#pragma once
/* Board map for the iFLO Pro main board QAT1P1_V1.1 (PCB variant 3), from documentation/HARDWARE_MAP.md.
 * [BENCH] = confirmed on real hardware with the bring-up probe, 2026-12-24/25. ASSUMPTION = still unverified.
 * Change it here only. */

/* Inputs (internal pull-up on). */
#define PIN_USER_BTN    6    /* [BENCH] GPIO6 = main-board center button (wake/dispense) */
#define PIN_RESET_BTN   17   /* [BENCH] GPIO17 = power-board SW1 (reset/factory reset) */
#define PIN_BOTTLE      13   /* [BENCH] blue connector */
#define PIN_FLOAT       7
#define PIN_EXT_POWER   16

/* Logical meaning of the pin level. */
#define LVL_USER_PRESSED     0   /* [BENCH] active-low */
#define LVL_RESET_PRESSED    0   /* [BENCH] active-low */
#define LVL_BOTTLE_PRESENT   0   /* [BENCH] LOW = bottle present */
#define LVL_FLOAT_FLOODED    0   /* ASSUMPTION: LOW = flooded; not yet tested with a float */
#define LVL_EXT_POWER        1   /* ASSUMPTION: HIGH = adapter present; not yet tested with 24 VAC */

/* Debounce (ms), from the stock timings. */
#define DEBOUNCE_USER_MS     50
#define DEBOUNCE_RESET_MS    50
#define DEBOUNCE_BOTTLE_MS   3000
#define DEBOUNCE_FLOAT_MS    2000
#define DEBOUNCE_POWER_MS    1000

/* Outputs (active-high, [BENCH] ledwalk). LED order: LED1..LED4. */
#define PIN_LED1 40          /* [BENCH] blue  */
#define PIN_LED2 39          /* [BENCH] green */
#define PIN_LED3 41          /* [BENCH] amber/yellow */
#define PIN_LED4 42          /* [BENCH] red */
#define PIN_DRV_A 9          /* INA1 */
#define PIN_DRV_B 10         /* INB1 */

/* Actuator: a small DC motor + cam in a plastic manifold, not a plain pump [BENCH]. 500 ms pulses in each
 * direction confirmed on the bench: A pulls the plunger to an end stop and holds (stock firmware calls this
 * "Open"); B runs a full stroke with several audible clicks (stock firmware calls this "Close"). Which plunger
 * position is actually open could not be shown with air alone (the bottle's weight is part of the seal), so we
 * follow the stock firmware's own labels until the final assembled-with-a-bottle test confirms them. */
#define ACT_PULSE_MS 500
#define ACT_ABS_MAX_SECONDS 60   /* hard cap no config can exceed */

/* Battery sense: GPIO8 = ADC1 channel 7. [BENCH] pin read 1052 mV while the meter read 3.12 V at the pack
 * (two readings gave 2.97 and 2.99); pack mV = pin mV * 2.98, not the stock firmware's 2.37. */
#define PIN_BATT_ADC 8
#define BATT_ADC_CHANNEL 7
#define BATT_FACTOR_X100 298
