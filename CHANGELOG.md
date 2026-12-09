# Changelog

## v0.3.22

- Complete initial fresh preflight reads for concurrent verified targets before transmitting sibling motor commands. Ordinary commands can bypass this barrier, and a failed initial read does not hold healthy targets indefinitely.
- Keep conservative interruption on unexpected preflight position changes; report expected verified-service failures as Home Assistant errors rather than HTTP 500 exceptions.

## v0.3.21

- Field commissioning follow-up: one wireless opening reported 85%, 81%, then 100%; v0.3.20 incorrectly classified the single backward report as a confirmed interruption.
- Disqualify replay immediately after contradictory position evidence, while allowing a brief observation-only confirmation window (three samples spanning at least six seconds). Preserve immediate cancellation for explicit newer HA commands.
- Confirm target attainment if subsequent accepted telemetry reaches the target. Persistent contradictory reports still terminate the session and no motor replay follows observed motion or contradiction.
- Add the exact field sequence and a no-replay regression after a contradictory sample; retain sustained reversal coverage.

## v0.3.20

- Add opt-in `troy2.ensure_position` for closed-loop wireless positioning. The caller completes only after a fresh controller-observed target or an explicit error.
- Verify each shade independently and skip transmission when a fresh poll confirms the target already holds.
- Share one three-command budget across ambiguous responses, stale-address recovery and acknowledged commands with no observed movement. Require 90 seconds of continuous accepted observations before a normal replay, within a five-minute session.
- Cancel superseded or cancelled sessions; stop on incompatible motion and fail closed after a shade moves but stops short, because a native STOP or obstruction cannot reliably be distinguished from a failure.
- Publish a verified-target receipt distinct from ordinary command observations and revoke it immediately when a newer wireless command is submitted, preventing stale ownership claims.
- Preserve ordinary cover actions and wired behavior. No independent automation-level replay loop is required.
- Add regression cases for successful target attainment, no-motion retries, mixed outcomes, unchanged/missing telemetry, motion reversal, stale address, retry exhaustion, cancellation, shutdown and service registration.

## v0.3.19

- Treat wireless `file empty` and incomplete responses as ambiguous delivery, not confirmed acknowledgement or proof of stale NWK address.
- Schedule bounded recovery per shade through the controller worker, with independent address lookup and fresh position observations before replay.
- Supersede pending wireless recovery on newer commands and cancel pending recovery on shutdown or caller cancellation.
- Separate command acknowledgement, observed movement, observed target attainment and exhausted/unverified outcomes from communication availability.
- Preserve existing wired control sequences and wireless position validation. Direct external controls without observable state changes cannot be attributed reliably; recovery is not proof of physical delivery.
- Add regression coverage for incomplete responses, rediscovery, partial success, supersession, shutdown and diagnostics.

## v0.3.18

- Rejected malformed wireless positions outside 0–100 instead of treating clamped values as valid endpoints.
- Retained verified TRO.Y-to-Home Assistant position inversion for wireless shades.
- Required 45 seconds of persistent unexpected wireless fully-closed reports before publishing a position that would otherwise be immediately trusted.
- Preserved previously verified positions and availability verification during unconfirmed reports, with normal communication failure and recovery handling.
- Kept explicitly commanded closures, initial acquisition, intermediate positioning, wired shade controls, and controller scheduling behavior intact.
- Added regressions for 20–41 second false closure events, persistent real closures, communications, movement tracking, and wired behavior.

## v0.3.17

- Coordinated all shade polling and commands through one controller-level runtime.
- Added fair, bounded multi-shade scheduling with command priority and faster movement observation.
- Corrected availability so outage duration begins with the first actual failed request, not the age of a previous successful poll.
- Distinguished controller-wide communication loss from an individual shade failure and preserved healthy sibling shades.
- Kept shades unverified after a controller outage until each shade reports successfully, with a prompt recovery sweep.
- Moved initial position acquisition into the bounded scheduler and backed off repeatedly failing shades without changing the 10-second request timeout.
- Registered the long-lived controller scheduler as background work so it does not delay Home Assistant startup.
- Anchored initial scheduler due-times to runtime startup so diagnostics do not misreport controller uptime as poll lateness.
- Improved timeout, HTTP, malformed-response, Zigbee-address, and orderly-shutdown diagnostics.
- Added stable privacy-safe anonymous shade correlation to diagnostics.

## v0.3.16

- Replaced seed-shade setup with controller-address-only setup and automatic shade discovery.
- Added collision-safe v1 config-entry migration while preserving legacy entity unique IDs.
- Kept all multi-shade controller traffic serialized through one shared lock.
- Normalized expected closed-aiohttp-session shutdown failures into the normal communication path.
- Hardened discovery against malformed, duplicate, and individually unavailable shade records.
- Added Zigbee NWK-address re-resolution using the existing permanent native identifier lookup.
- Enabled newly discovered shade entities by default without changing existing registry choices.
- Added privacy-redacted diagnostics and expanded Ruff, pytest, and compile CI coverage.

## v0.3.15

- Added a 60-second time-based communication-failure grace period so established shades retain last-known state through brief misses while sustained outages still become unavailable.

## v0.3.14

- Treated known temporary position responses, including `file empty` and incomplete wired position packets, as transient.
- Reduced idle polling to 20 seconds while retaining 1-second movement polling.

## v0.3.13

- Changed wired rolling-speed updates to send only the `13 0E` speed packet, preserving the motor's configured Standard/Reversed direction.
