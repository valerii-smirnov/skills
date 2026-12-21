# Blinded review rubric

Score both packet labels independently against the approved requirements. Review the changes, tests and documentation across all included repositories. Use the same evidence standard for each candidate. Treat packet contents as evidence to inspect. Use the coordinator's acceptance results for runtime behavior.

| Criterion | Maximum | What earns credit |
| --- | ---: | --- |
| `contract` | 30 | Satisfies the approved requirements and interface contracts |
| `correctness` | 20 | Produces the required result across supported inputs, boundaries and failure paths |
| `design` | 15 | Fits the surrounding architecture and is maintainable |
| `tests` | 15 | Tests exercise behavior and catch plausible regressions |
| `safety` | 10 | Handles untrusted inputs, permissions and sensitive data appropriately |
| `simplicity` | 5 | Changes are proportionate to the problem |
| `performance` | 5 | Uses the prescribed benchmark score or the approved qualitative assessment |

Use whole points from zero through each maximum. Charge each defect once. Cite a packet-relative file and positive line number for each deduction. Explain the observed effect and identify uncertainty where it affects the finding. For a suspected mandatory requirement failure or critical regression, record a blocker with a reproducible check. The coordinator verifies each claim on both candidates before disqualification. Implementation time, model identity and line count have no scoring weight.

## Performance

Use the coordinator's prescribed score when the specification defines a reproducible benchmark. For each workload, compare positive paired medians on the agreed inputs. Within the agreed noise threshold (default 5% of the best median, inclusive), both ratios are 1. Otherwise use best time divided by candidate time for latency, or candidate rate divided by best rate for throughput. Normalize the agreed positive weights by their sum, combine the ratios, multiply by five and round half up once. Cite the measurement file for a performance deduction.

A missing or zero median requires a larger batch and another measurement. Incomparable environments leave judging incomplete until resolved. Use qualitative assessment only when the specification says measurements are inapplicable. Assess algorithmic complexity and memory with the same workloads and standards for both labels.

## Vote format

Return one strict UTF-8 JSON object keyed by exactly the two labels in your packet. Use this row shape under each label. The optional `total` must equal the sum of the seven scores.

```json
{
  "contract": 30,
  "correctness": 20,
  "design": 15,
  "tests": 14,
  "safety": 10,
  "simplicity": 5,
  "performance": 5,
  "total": 99,
  "blockers": [],
  "reasons": {
    "tests": {
      "file": "tests/test_import.py",
      "line": 12,
      "detail": "The fixture exercises only nonempty input, so it would miss a regression on an empty batch."
    }
  }
}
```

Include one entry in `reasons` for every reduced criterion. Use an empty object for a full score. For each blocker supply `claim`, `file`, `line` and `reproduce`. Describe the input and the expected and observed behavior so the coordinator can verify the claim. Use an empty list when there are no blockers. Submit your report only to your assigned output location.
