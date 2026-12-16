# 01 — Example Subsystem

## Responsibility

Describe the subsystem's single owner boundary and invariant in two or three clear
sentences. Name what it owns and what it explicitly refuses to own.

## Structure

`<package>/` splits into `core/` and `shell/`. `core/` holds pure domain types
and rules and imports nothing from `shell/`. `shell/` holds adapters and I/O
wiring and depends inward on `core/`.

## Classes

- `ExamplePolicy` (`<package>/core/policy.py`): validates domain invariants cleanly.
- `ExampleAdapter` (`<package>/shell/adapter.py`): translates external I/O to core commands.

## Flow

1. Caller passes input to `ExampleAdapter`.
2. `ExampleAdapter` delegates validation and decision to `ExamplePolicy`.
3. `ExampleAdapter` executes side effects only on accepted core outcomes.

## Design rules

- Pure core modules never import I/O, environment variables, or framework types.
- Crossing subsystems go through narrow protocols or value objects.

## Rejected

- Putting network or filesystem calls directly inside `ExamplePolicy` (breaks pure core isolation).

Behavior: `features/example_behavior.feature`
