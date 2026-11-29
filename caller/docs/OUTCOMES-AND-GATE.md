# Outcomes, faults and the gate

What a result from the caller means, and what it takes to claim a pass rate. Written after the validity audit of 25 November 2026.

## Outcomes

Every call that was placed ends as one of five outcomes. None is dropped.

| Outcome | Meaning | Fault | In "of graded" | In "of attempted" |
|---|---|---|---|---|
| `passed` | Every check held, the call reached its end, nothing was unknown | none | yes | yes |
| `failed` | A check did not hold | `agent` | yes | yes |
| `failed` | The call died before its end leaving no trace, or ran to the time limit, after the agent had spoken | `unknown` | yes | yes |
| `not_reached` | The call never connected, or ended with the agent never having spoken | none | no | no |
| `unscripted` | The agent asked something the scenario has no answer to (its exact words are stored) | `scenario` | yes | yes |
| `void` | The test rig spoiled the call: it had no answer to a question, or it broke | `rig` | no | yes |
| `ungradeable` | The call cannot be judged as the scenario stands (see below) | none | no | yes |
| `ungraded` | No trace could be read, or the scenario asks nothing | none | no | yes |

A call the rig decided not to place (mutation guard, name budget, unchecked clips, failed reset) is "not run". It is listed separately and is in neither count.

The report prints the pass rate twice, "of graded" and "of attempted", and lists every call left out of "of graded" with its reason. A `void` call should be re-run. A void rate above a few percent is a defect in the scenarios, not a property of the agent.

### When a call is `ungradeable`

- The scenario's `mutates` is `books` or `moves` and it states nothing about what the appointment should be (`expect.booking`, a tool expectation with `arguments`, or `expect.read_back`).
- A stated part of the booking cannot be found in the read-back or in any tool call.
- A tool expectation depends on a result the platform withheld, or on a field the tool's reply does not carry.

### When a call does not reach its declared outcome

A scenario may say which outcome it proves (`proves`: `booked`, `moved`, `cancelled`, `registered`, `transferred`, or `none`). The outcome is seen only on evidence, never from the call merely ending:

- `booked`, `moved`, `cancelled`, `registered`: the commit tool, named by its WHOLE name (`proves_tool`, or `expect.booking.tool`), had its LAST call succeed, or the read-back matched `expect.read_back`. A call succeeds only when the platform flag is true, the reply is non-empty, and the reply carries no `success: false`, `error`, `status`/`state`/`result` of error, failed, failure, fail, rejected, denied, declined, unavailable, conflict or not_found (any case), and no `status_code`/`statusCode` of 400 or above. Free text such as "Sorry, that slot is taken" is not read: a target whose tools answer in prose needs a `tool_outcomes` rule (a `tool_outcomes` rule for the tool decides instead). A prepare or options tool is not the write; a fragment of a name matches nothing and is refused at load when it is part of a longer tool name the scenario or target profile gives. A good booking followed by a failed retry is not seen. A `proves` its `mutates` level cannot produce (`booked` with `mutates: none`) is refused at load, and so is `proves: none` on a scenario that writes (`registers`, `books`, `moves`). Keep `none` for read-only scenarios.
- `transferred`: only a declared tool counts (`transfer_tool` on the scenario, or in the target profile). `transfer_to_agent` (the sub-agent hand-off) and look-ups such as `get_transfer_policy` are not a call transfer. The last declared call must have succeeded, and on a phone leg the agent then ended the call. A failed attempt is a failed attempt, but a failed transfer followed by a successful retry of the declared tool passes. `transferred` needs `mutates` of `none` or `unknown`. The ElevenLabs reader still hides `transfer_to_agent`, as before.

When the outcome was not seen, the call is classified by how it ended:

- The agent ended the call, or the time limit hit: `failed`, fault "ended before its declared outcome", with the last caller step and agent flow step reached. These stay in the denominator of "of graded".
- The script reached its end, or the rig or caller stopped: `ungraded` (`NOT CHECKED`), "the scenario stops before its declared outcome".
- The line dropped with no known side: `ungraded`, counted in attempted, not in graded.

A transfer cannot happen on a web-socket (direct) leg. A `transferred` scenario there is graded on the attempt only: a separate check that the agent called the declared transfer tool passes or fails, and the outcome stays `NOT CHECKED` ("transfer needs a phone leg; graded on the attempt only"). `synthiq-caller validate` warns about a scenario with no `proves`, and `--strict` makes that an error.

### When a call is `not_reached`

The call never connected (nobody answered, the dial failed: cause "never connected"), or it connected, ended other than at the scenario's end, and a trace that WAS read shows no agent line, no tool call and no flow step while the rig heard nothing from the agent (cause "agent never spoke"). Any tool call or step means the agent was reached. With no trace, a silent agent cannot be told from a trace that could not be read, so such a call is graded as before (an early end with no trace is `failed`/`unknown`), never `not_reached`. Nothing about the agent was tested. A not-reached call is not a failure, not a void (re-running is for the rig; here you need to find out why) and not `ungraded` (which is a call that was reached but could not be judged, and which `NOT CHECKED` describes).

Not-reached calls are in no pass count and not in the "of graded" denominator. Every summary (report, scorecard, `gate`, `acceptance`, `compare`, the upload) shows four numbers: attempted, reached, graded, passed, and the not-reached count with its causes. Eight passed, two not reached and none failed reads "8 of 8 graded, 10 attempted, 2 not reached", and the gate arithmetic uses 8.

The gate and acceptance always say what they did about them: "the claim is about the N calls that were reached". A batch where none was reached is NOT ENOUGH CALLS and the claim is never met. `report --fail-under` prints the same warning beside its threshold line; its exit code is the threshold's alone. A gate with only void and not-reached calls says "NOT ENOUGH CALLS" and claims no failure count. Above 20% of the calls attempted, they warn (`warning:`) and say to find out why before trusting the rest; a warning does not fail the gate, and it is never silent. Old run files, graded before this class existed, keep the outcome they were stored with until they are regraded.

### When a call is `unscripted`

The agent asked a question that no step matched and the scenario has no `fallback`. The call is charged to the scenario (fault `scenario`), is never a pass even when every check held, and is not rerunnable. It never hides what the agent did wrong: a tool called with other values, a forbidden call, a wrong statement or stored value makes the call `failed`/agent, with the words still listed. Absences (an expected tool never called, a field never stored, an expected phrase never said, the outcome not reached) that come after the first unanswered question are the question's doing, and the call is `unscripted`. An absence due before that question stays `failed`: a field the caller had said before the question, or every scripted answer already given when it came. When the question has no time on it, the order cannot be established, and the call is `failed` with a reason that says so: running it again asks the same question. The agent's exact words (the last 600 characters of what it said, `record.unanswered`) are kept in the grade (`unscripted`) and listed per scenario in the report, scorecard and acceptance page under "fix the scenario": add a step with a matching `when` pattern, or a `fallback`. It counts in the denominator and in the "not judged" share. A line the scenario forbids (`agent_never_says`) is still charged to the agent.

A transcriber that drops question marks hides this case. On the phone leg, check the transcriber punctuates.

A transcriber that drops question marks hides this case. On the phone leg, check the transcriber punctuates.

## Booking expectations

A booking tool that answers "success" says only that something was booked.

```json
"expect": {
  "tools": [{"name": "example_v2_book"}],
  "booking": {
    "weekdays": ["wednesday"],
    "time_from": "10:00", "time_to": "10:00",
    "type": "mri",
    "clinician": "",
    "start_keys": ["bookedDisplayTime"]
  }
}
```

Each stated part is compared with the appointment as the system holds it: the read-back first (`readback.py`), then the last successful tool call that carried the value, in its arguments or its reply. Lists inside a reply are not searched, because a list is a set of candidates, not the choice. The check says where the value came from.

A start time is read from an ISO date-time (converted to `timezone`, default `Europe/London`) or from words: a day name and a clock time such as "at half past four in the afternoon". An hour with no morning or afternoon is not guessed.

Other parts: `date_from` / `date_to` (ISO dates), `status` (for a cancellation), and `type_keys`, `clinician_keys`, `status_keys` when the defaults do not fit.

## Tool outcomes

A tool can answer at the transport level and still have refused: an identity check that ran and did not match is a successful request.

```json
"tool_outcomes": {
  "example_v2_verify_identity": {"path": "verified", "success": ["true"]},
  "example_v2_book": {"path": "bookOutcome", "success": ["BOOKED"]},
  "example_v2_register_patient": {"path": "newPatientRegistered", "success": ["true"]}
}
```

With a rule, a tool "succeeds" only when it reported one of the `success` values at `path` (`*` accepts any value). The value is looked for in what the engine recorded the tool as reporting (`ToolCall.outputs`, see `TRACE-CHECKS-SCORECARD.md`) and then in the tool's reply. When neither carries the path the check is unknown and the call `ungradeable`. A tool with no rule is read by the platform's own success flag.

A tool expectation's `outputs` (`{"status": "not_found"}`) is checked the same way: when the tool ran and the trace does not carry that name at all, the check is unknown, not failed.

## Prerequisites

Given a checker (`--check-requires-command` or `--check-requires-url`, as for `validate`), a batch asks it about each scenario or chain that has a `requires`. An answer of unmet holds the scenario back as "not run: prerequisite unmet". An error, or no checker, lets it run: the report cannot then tell a fixture gap from an agent fault.

A tool expectation can name a tool exactly with `name`, or by fragment with `name_contains`.

## Said, heard, stored

- "Stored correctly" is counted only when the value was read back from the system under test.
- A right value seen only in a tool's arguments is "sent correctly, not confirmed stored".
- A row is marked "labels unverified" when the clip's label has not been confirmed by a person, and "synthetic voice" when the clip is a synthetic stand-in.

## Clip labels and provenance

A clip's label starts as a recogniser's transcript. A scenario fact written from a wrong label makes a correct agent fail and an agent that makes the same mistake pass.

- A person confirms a clip by filling `checked_by_human` in the bank's `manifest.csv`.
- A batch refuses a scenario that plays an unconfirmed clip. `--allow-unverified-clips` runs it and marks every affected field.
- `--clips-extra <dir>` adds a further bank. A manifest's `provenance` column says `real` (the default) or starts with `synthetic`. A synthetic clip's label is known, since it was made from its text. Each run file lists the synthetic clips it played, and the report counts the calls.

## One turn, two questions

When the step that matches an agent turn carries a persona fact, every other unused step that carries a different fact and also matches the turn is answered too, in the order the turn names them. Steps that carry no fact are never added, so a read-back that mentions the date of birth gets one "yes".

## Identity budget

`identity_budget` on a scenario is how many identity checks its target allows per caller in one window; `identity_attempts` is how many one call spends. The batch refuses a call that would go over, or waits with `--space-names`. `--name-budget-file` keeps the spending in a file so batches run one after another share it. The default budget is 2.

## The gate

`synthiq-caller gate runs/ --rate 0.95 --confidence 0.95` says whether a batch demonstrates a pass rate.

| Claim: true rate of at least 95%, at 95% confidence | Calls needed |
|---|---|
| No failures | 59 |
| One failure | 93 |
| Two failures | 124 |

58 of 60 shows a true rate of about 90%, not 95%.

Two readings are printed. By call, every placed call that is not void counts, and anything not passed counts against. By scenario, a scenario counts once and passes only if every one of its calls passed. Repeats of one scenario replay the same audio and are not independent calls, so the by-scenario reading is the one to quote. The command exits 0 only when the by-scenario reading is met and the directory is what was planned (see [COMPLETENESS.md](COMPLETENESS.md)): a batch that was stopped, or a run file that was removed or edited, is exit 1 however good the remaining numbers are. A planned call the rig held back did not run, so it is not met either, unless `--allow-held-back`. Runs of different versions of one scenario file are refused (`--allow-mixed-scenarios`). Runs made before plans were recorded print `completeness unknown` and are judged on what is there; `--require-complete` makes that exit 1. The gate prints the same consent, provenance and unverified-label warnings acceptance does; they do not change its verdict.

## Not verified

Everything on this page is tested against the scripted agent only. No live call and no phone line.

## Versions and the gate

`gate` and `acceptance` do not pool calls across agent versions. If the graded calls
span more than one (provider, agent_id, version, branch) group, including an unknown
one, they print `ERROR: ...` naming the versions to stderr and exit 2. With
`--allow-mixed-versions` each version is judged alone and the result is met only if
every version is met. Runs stored before the version block existed count as one
unknown group.
