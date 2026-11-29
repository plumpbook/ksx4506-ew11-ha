# Automatic control recovery

## Choosing a recovery path

For a particular endpoint, first use the explicit state check and inspect its
device ID / sub ID, last valid status, and any separate channel-control result.
If valid state responses remain absent, inspect that device and its wallpad
path. A wallpad restart can be considered after this evidence persists; the
diagnostics do not establish that it is necessary or will succeed. EW11 restart
is not the default recommendation for a particular endpoint.

TCP disconnection directs EW11/network checks. A common response outage directs
EW11 serial-side, wallpad and RS485-path checks without assigning the cause.
The existing bounded socket recovery remains distinct from hardware or power
restart. The explicit check does not invoke either recovery action.

Receive activity is not proof that an individual output changed. A failed
command is tracked separately for each controlled device/channel. It clears
only when the latest requested state is observed for that channel, or a new
command replaces that request. This is protocol-state confirmation, not an
independent measurement of the physical lamp or relay.

## Command recovery

- Supported light, switch, fan, and thermostat controls use the shared recovery
  path, including the thermostat target-temperature number entity.
- There are at most three command rounds, separated by 1 and 3 seconds. F7
  rounds use at most three sends and three confirmation queries each, honoring
  a lower configured `max_attempts`. A targeted state query precedes each retry
  so a delayed successful command need not be sent again.
- The entire request, including waiting for the bus, expires after 30 seconds.
- A new request for the same device/channel cancels the older pending request.
  Different channels remain independent. Heating mode and temperature controls
  for the same thermostat zone share a recovery key.
- Gas controls retain their existing safety guard and do not get additional
  recovery rounds. No new gas-open action is introduced.
- Pending controls are discarded during hub recovery, never replayed after a
  restart. New controls during that recovery window return an error; they are
  not silently queued for later.

## Hub monitoring and bounded socket recovery

The watchdog checks every 15 seconds and reports individual device failures in
one HA notification per integration entry. A shared response outage can request
one TCP socket reconnect: at least three known queryable endpoints across two
device addresses must all fail three confirmed state probes, and the condition
must persist for three minutes. At least three endpoints must have produced a
valid response within the preceding 24 hours. An active user transaction and a
disconnected socket block this additional reconnect; native transport reconnect
handles disconnections. The one-shot attempt survives HA restarts and is not
cleared until two distinct device addresses produce valid state responses after
the attempt. Partial device failures never trigger it. No wallpad or EW11 power
cycle is performed.

The EW11 Link sensor and the notification label TCP disconnection, multiple
address response loss, individual address response loss, and unconfirmed control
results separately. These labels describe observed evidence, not the failed
physical component. A partial response failure never requests a hub-wide socket
reconnect. See [device health alerts](device-alerts.md) for the displayed
categories and peer-response evidence.

After three missed probes, the watchdog checks a failed endpoint at most once
every five minutes. The existing EW11 Link sensor exposes the incident start,
attempt and response-verification timestamps. Request traffic alone does not
count as device recovery.

## TCP recovery and partial frames

- A closed connection, failed connection attempt or failed write reconnects the
  socket. Consecutive failures wait 1, 2, 4, 8, 16, 32 and then at most 60 seconds
  between attempts. Merely accepting TCP and closing it again does not reset this
  backoff. An established connection that has received valid frames and lasted
  at least two minutes resets it on the next failure.
- Silence alone never closes a socket. After at least 120 seconds without a valid
  frame, recovery additionally requires discarded input, an expired fragment, or at least
  three exhausted state-query requests since the last valid receive. One-way
  commands do not count as failed response requests. This preserves quiet links
  while allowing noise or unanswered queries to trigger socket recovery.
  A pending fragment defers this decision during its 30-second assembly window;
  a partial TCP read is never itself fault evidence. Confirmed assembly expiry
  cannot be deferred again by a stream of new incomplete headers. Any valid frame
  clears the receive fault evidence.
- Stop and explicit reconnect share a lifecycle lock. A stop requested during
  reconnect cleanup prevents replacement tasks from starting. Unloading the
  integration stops recovery; it cannot silently restart the client.
- F7 and STX payloads may contain header bytes, including a complete nested frame.
  The parser waits for the declared outer length and verifies its checksum before
  interpreting those bytes. It never promotes an embedded payload frame during
  an idle read. An incomplete fragment expires after 30 seconds and is discarded
  in full, with an `assembly_timeout` packet-quality event. A damaged length can
  therefore lose buffered successors until the fragment completes or expires;
  this conservative tradeoff prevents ambiguous data from becoming device state.

These operations reconnect the TCP stream only. They do not reboot EW11 hardware
or restart Home Assistant. An automated hardware reboot needs a documented
interface verified for the installed EW11 model and firmware. No guessed web
endpoint, Telnet command or extra reboot packet is used.

See [device health alerts](device-alerts.md) for thresholds, exclusions, and
manual restart guidance. The previous `recovery_power_switch` option no longer
enables automatic cycling. Existing pending power-on journals are still honored
for the same configured target so an interrupted older cycle can restore power.
Do not use an EW11 outlet or a shared/safety-critical power circuit for a manual
wallpad restart. All connected controls may be interrupted during that restart.

## Monitoring

No additional diagnostic entities are created. Controlled entities expose
`control_status`, `recovery_attempts`, and `control_error`. The existing
**RS485 Device Vitality** sensor exposes `control_problems` and `recovery_state`;
an unresolved channel failure keeps its endpoint unresponsive even when sibling
channels report states. An HA persistent notification also identifies the
diagnostic surface to inspect. A receiving link must not hide that failure.
Connection diagnostics also report the current reconnect delay, consecutive
connection failures, failed response requests since valid receive, and the
evidence used to distinguish silence from a transport fault.

Local tests include real loopback TCP exchanges with a simulated wallpad. These
do not replace a controlled real-EW11 smoke test before a production release.
# Comparing retry opportunities

Download the integration diagnostics and inspect `retry_feedback`. Up to 256
recent command summaries are retained locally per entry across restarts.
No raw packets, credentials, or additional diagnostic queries are needed.
Times in `ms` are offsets from the command start (not physical actuation):
`first_write`, `bundle_end`, first valid `ack`, `candidate` (a nonmatching
status after the first bundle and before ACK), `early_retry`, `next_write`,
and first matching `target`. Missing timestamps mean not observed.

F7 light ON and OFF enable early retry, once, and only on an explicit
opposite power state for the addressed channel. Policies are recorded as
`light_on` and `light_off`. A matching control ACK suppresses acceleration;
it does not prove power or brightness. A fresh matching status stops retries.
Other F7 commands use `observe_only`; a nonmatch is a possible opportunity,
not proof the device was OFF. Exclude mixed connections and guarded or
single-round actions when comparing policies. If a target arrived without
another write, a faster retry might only have added traffic. Compare similar
targets and report failures as well as successes. Independent lux readings
are still needed to establish lighting improvements.
