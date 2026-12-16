Feature: Example sidecar behavior
  As a maintainer keeping specs out of a shared repository
  I want behavioral scenarios validated inside the sidecar vault
  So application code stays decoupled from harness artifacts

  @example-tag
  # Scenario 1
  Scenario: Valid input preserves the domain invariant
    Given a configured example policy in the sidecar vault
    When valid input is submitted through the adapter boundary
    Then the domain outcome matches the expected exact value
