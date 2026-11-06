# Message Chart — Custom Time Window (key `5`)

**Status:** Implemented (2026-11-06)
**Depends on:** nothing — independent of the supervision rewrite.

## Goal

In the message chart (engine_graph) window, pressing `5` lets the operator type
a custom time window (e.g. `2`, `15m`, `3h`, `2w`, `all`) instead of being
limited to the fixed `1`-`4` presets.

## Current state

- `chart.rs:handle_key` maps `1`-`4` to fixed windows (5m / 1h / 6h / 24h), `[`/
  `]` cycle the preset ladder, `W` pops out.
- `parse_chart_time` (`db.rs:336`) already accepts the full unit grammar (`s`,
  `min`, `h`, `d`, `w`, `mo`, `y`, bare = hours, `all`/`all-time`), and is
  already used by the `chart_window` config key (`supervisor.rs:542`).
- A `chart_time` change is picked up automatically: `poll_set_for`
  (`main.rs:742`) rebuilds the poll set from `stats.chart_time`, and the main
  loop resyncs on any change.

## Work

1. Add an input buffer to `ChartWindow` (e.g. `input: Option<String>`), entered
   by `5`.
2. In `handle_key`: while in input mode, capture printable chars + backspace;
   `Enter` runs `parse_chart_time` (on success set `stats.chart_time`, on
   failure show an error and stay in input mode); `Esc` cancels.
3. Render the inline prompt in the chart toolbar (below the platform bar),
   showing the buffer + a hint like `window: `.
4. Add `5` (label `custom`) to the chart hotkey hints (`chart.rs:279`); for
   configurability/label parity, optionally add a `TimeWindowCustom` action
   bound to `5` in `chart_actions` (`hotkeys.rs:716`).

## Notes

- Session-only, matching the existing `1`-`4`/`[`/`]` behaviour (not persisted
  across restarts). Persistence already exists via the `chart_window` config
  string if it is wanted later.
- Low risk and additive; no protocol or engine change.
