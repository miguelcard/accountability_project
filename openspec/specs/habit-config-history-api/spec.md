# habit-config-history-api Specification

## Purpose
Expose each habit's configuration history and apply it to streaks and time-frame changes, so past periods are judged by the target in effect then.
## Requirements
### Requirement: config_history field in habit API response
The habit API response (for all endpoints that return `RecurrentHabit` objects, including `/api/habits/`, `/api/spaces/<id>/`, and `/api/habits/<id>/`) SHALL include a `config_history` field on each habit object.

`config_history` SHALL be a list of objects sorted ascending by `effective_from`, each containing:
- `effective_from` (ISO 8601 date string): the date from which this configuration became active
- `times` (integer): the completions-per-period target active from this date
- `time_frame` (string `"W"` or `"M"`): the period type active from this date

The list SHALL include all `RecurrentHabitConfigHistory` rows for the habit. It SHALL NOT be paginated. It MAY be an empty list if no history rows exist (pre-feature data).

The field SHALL be populated using a prefetched queryset to avoid N+1 database queries.

#### Scenario: Habit with multiple config changes
- **WHEN** a habit has been changed from `times=3` to `times=1` on a specific date
- **THEN** `config_history` SHALL contain at least two entries: one for the original config and one for the update, sorted by `effective_from` ascending

#### Scenario: Habit with no config history
- **WHEN** a habit has no `RecurrentHabitConfigHistory` rows
- **THEN** `config_history` SHALL be an empty list `[]`

#### Scenario: config_history included in space habits response
- **WHEN** a client fetches a space's details including its habits
- **THEN** each habit in the response SHALL include a `config_history` field following the above format

#### Scenario: config_history included in single habit response
- **WHEN** a client fetches a single habit by ID
- **THEN** the response SHALL include a `config_history` field following the above format

### Requirement: Streak computed against historical targets
The `streak` field returned on each habit object SHALL reflect the number of consecutive past periods in which the user met their habit goal as measured against the target (`times`) that was in effect during each respective period.

The backend SHALL use `RecurrentHabitConfigHistory` to resolve the correct `(times, time_frame)` for each period walked during streak computation, identically to how `_config_for_period` is used in XP calculation.

A change to the current `times` value MUST NOT alter the streak count for any period that was already evaluated under a different target.

#### Scenario: Target increased after under-performing weeks
- **WHEN** a habit had `times=3`, the user completed it 1×/week for 2 weeks, and then changed `times` to `1`
- **THEN** the returned `streak.count` SHALL be `0` (those weeks did not meet the goal of 3 in effect at the time)

#### Scenario: Target decreased after fully-meeting weeks
- **WHEN** a habit had `times=1`, the user completed it 1×/week for 3 consecutive weeks, and then changed `times` to `3`
- **THEN** the returned `streak.count` SHALL be `3` (those weeks met the goal of 1 in effect at the time)

#### Scenario: Streak unaffected for periods before any config change
- **WHEN** a habit has never had its target changed and the user has met the goal for 5 consecutive weeks
- **THEN** the returned `streak.count` SHALL be `5`

### Requirement: effective_from set to next clean period boundary for time_frame changes
When a `RecurrentHabit`'s `time_frame` is changed, the system SHALL write a new `RecurrentHabitConfigHistory` row with `effective_from` set to the **first day of the next full period under the new `time_frame`**, not today.

The formula SHALL be:
- **W → M**: `effective_from` = the 1st of the following month (e.g. changing on any day in May → June 1)
- **M → W**: `effective_from` = the Monday of the following week (e.g. changing on May 23 → May 25)

If today is already the first day of the new period (e.g. W→M on June 1, or M→W on a Monday), the system SHALL defer by one additional full period (e.g. W→M on June 1 → July 1; M→W on Monday May 25 → Monday June 1).

The old config rule SHALL continue to govern XP evaluation for all periods between today and `effective_from`. The existing `settle_habit_xp_before_config_change` call MUST still be made before saving the new config row.

Changes where only `times` changes (no `time_frame` change) SHALL continue to backdate `effective_from` to the start of the current period (existing behaviour, unchanged).

#### Scenario: W→M change mid-month eliminates dead zone
- **WHEN** a user changes a weekly habit to monthly on May 23
- **THEN** a `RecurrentHabitConfigHistory` row SHALL be written with `effective_from = 2026-06-01`
- **AND** the week of May 25–31 SHALL still be evaluatable as a weekly XP period under the old config

#### Scenario: W→M change on first day of month defers a full extra month
- **WHEN** a user changes a weekly habit to monthly on June 1
- **THEN** a `RecurrentHabitConfigHistory` row SHALL be written with `effective_from = 2026-07-01`
- **AND** all weeks in June SHALL still be evaluatable as weekly XP periods under the old config

#### Scenario: M→W change defers to next Monday
- **WHEN** a user changes a monthly habit to weekly on May 23 (a Saturday)
- **THEN** a `RecurrentHabitConfigHistory` row SHALL be written with `effective_from = 2026-05-25` (the following Monday)
- **AND** the month of May SHALL still be evaluatable as a monthly XP period under the old config when May closes

#### Scenario: M→W change on a Monday defers by one full week
- **WHEN** a user changes a monthly habit to weekly on Monday May 25
- **THEN** a `RecurrentHabitConfigHistory` row SHALL be written with `effective_from = 2026-06-01` (the following Monday)

#### Scenario: times-only change behaviour is unchanged
- **WHEN** a user changes `times` from 3 to 1 without changing `time_frame`
- **THEN** `effective_from` SHALL be set to the start of the current period (Monday of current week for W, 1st of current month for M), unchanged from existing behaviour

### Requirement: config_transition field in time_frame change PATCH response
When a PATCH request to a `RecurrentHabit` endpoint results in a `time_frame` change, the response SHALL include a top-level `config_transition` object alongside the serialized habit data.

`config_transition` SHALL contain:
- `old_time_frame` (string `"W"` or `"M"`): the time_frame before the change
- `new_time_frame` (string `"W"` or `"M"`): the time_frame after the change
- `new_effective_from` (ISO 8601 date string): the date the new config takes effect (matching the `effective_from` written to `RecurrentHabitConfigHistory`)

The field SHALL be **absent** (not `null`) when the PATCH does not change `time_frame`.

#### Scenario: W→M PATCH response includes config_transition
- **WHEN** a PATCH request changes a habit's `time_frame` from `"W"` to `"M"` on May 23
- **THEN** the response SHALL include `"config_transition": {"old_time_frame": "W", "new_time_frame": "M", "new_effective_from": "2026-06-01"}`

#### Scenario: M→W PATCH response includes config_transition
- **WHEN** a PATCH request changes a habit's `time_frame` from `"M"` to `"W"` on May 23
- **THEN** the response SHALL include `"config_transition": {"old_time_frame": "M", "new_time_frame": "W", "new_effective_from": "2026-05-25"}`

#### Scenario: PATCH with no time_frame change omits config_transition
- **WHEN** a PATCH request changes only `times` (not `time_frame`)
- **THEN** the response SHALL NOT include a `config_transition` field

#### Scenario: PATCH with no config change omits config_transition
- **WHEN** a PATCH request changes only `description` or `title`
- **THEN** the response SHALL NOT include a `config_transition` field

