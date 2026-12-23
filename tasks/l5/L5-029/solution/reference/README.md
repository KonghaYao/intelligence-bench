# annotation-dispatch

A deterministic, standard-library-only task dispatcher for annotation work and
optional QA review.

## Usage

Run the CLI from the project root:

```bash
python -m annotation_dispatch.cli dispatch \
  --annotators data/annotators.json \
  --qa-reviewers data/qa_reviewers.json \
  --tasks data/tasks.json \
  --policy data/policy.json \
  --out plan.json
```

The Python API exports `dispatch(annotators, qa_reviewers, tasks, policy)` from
the `annotation_dispatch` package.

## Behavior

- Tasks are processed by ascending priority and then by input order.
- Annotators are filtered by activity, language, domain, quality threshold, and
  remaining capacity.
- Candidate annotators are selected by current load, quality, cost, and ID.
- Annotation and QA budgets are enforced cumulatively for the batch.
- Per-annotator fairness caps limit newly assigned tasks in the batch.
- QA is triggered by explicit requirement, required-domain policy, deterministic
  sampling, and minimum batch coverage.
- QA reviewers are filtered by activity, language, domain (including `*`),
  quality, capacity, and QA budget.
- Input objects are never modified, and repeated calls with equal input produce
  identical plans.
- Invalid configurations raise `ValueError`; the CLI reports them with exit code
  2.

## Tests

```bash
pytest -q tests
```
