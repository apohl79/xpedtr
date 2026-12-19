# Xpedtr dispatch verification

Use this workflow when changing or investigating task dispatch, assignment
capacity, worker release, lead notifications, restart behavior, or the
scheduler model. Unrelated changes do not need this check locally.

## Before changing behavior

- State the rule at risk and an event sequence that could break it. For
  example, two dispatchers read the same pending task before either writes.
  A lead notification is not a worker assignment.
- Compare `src/xpedtr/dispatch.py` with `formal/scheduler/Scheduler.tla`.
  `Read` is an unlocked preflight; `Commit` must recheck pending work inside
  the write transaction. See `README.md` → **Verify dispatch** for the model's
  bounds, fairness assumptions and exclusions.
- For a bug, reproduce it against the service and add a focused regression
  test. For an intentional protocol change, update the affected model actions,
  properties in `formal/scheduler/Scheduler.cfg`, and Python expectations in
  `formal/scheduler/test_conformance.py` as needed. Explain any changed assumption.

## Run and interpret the checks

From the repository root, run `sh formal/check.sh` with Java 21+, Python
3.12+, `uv`, `curl` and `shasum` on `PATH`. If Homebrew's JDK is installed
but not on `PATH`, run `PATH="$(brew --prefix openjdk)/bin:$PATH" sh formal/check.sh`.

1. TLC checks `Capacity`, `UniqueAssignment`, `ValidNotifications` and
   `Progress`. On failure, save the property name and counterexample. The
   script stops before Python tests if TLC fails.
2. Hypothesis compares generated traces with the SQLite-backed service.
   The runner also runs `tests/test_dispatch.py` and `tests/test_assignment_queue.py`.
   Preserve any failing example and replay it in isolation, never against a
   live factory.
3. Determine whether the implementation, model, or test expectation disagrees
   with the intended rule. Never weaken a property, narrow the explored states,
   or strengthen assumptions just to pass. Rerun after fixing the cause.

Report TLC and Python results separately, including any skipped or blocked
checks. A passing bounded model is not a proof of the Python implementation.

## Incident investigator

You may propose and test model improvements in an isolated worktree. For
changes under `formal/`, provide the reproduction, service evidence, proposed
change and verification results for operator review. Do not request automatic
release or emit `XPEDTR_RELEASE` for such a candidate.
