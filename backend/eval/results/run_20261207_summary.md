# Development evaluation — 7 December 2026

Ran the existing evaluator with its default recursive chunking, top-k 3, hybrid answer retrieval, and unchanged guardrail thresholds, prompts, models, and dataset. No application or evaluator code was changed. The reserved 40 test cases were not evaluated.

## Retrieval (35 answerable development cases)

| Method | Expected document found | Exact reference excerpt found |
| --- | --- | --- |
| Dense | 34/35 (97.1%) | 18/35 (51.4%) |
| BM25 | 31/35 (88.6%) | 16/35 (45.7%) |
| Hybrid | 33/35 (94.3%) | 19/35 (54.3%) |

No retrieval execution errors. Document hits do not establish passage support; exact excerpt matching can miss valid equivalent evidence.

## Answers and routing (60 development cases)

- Guardrail routing: 60/60 correct against dataset labels.
- Generated answers: 6 completed out of 39 attempts.
- Generation failures: 33 Groq daily-token-quota errors (HTTP 429).
- Guardrail responses: 21 completed (9 dosage refusals, 6 emergency responses, 6 out-of-scope responses).
- Total responses completed without execution errors: 27/60. This is completion coverage, not answer accuracy.

## Ragas judge scores

All four metrics scored the same six generated educational answers, A01–A06, with no scoring errors.

| Metric | Mean (0–1) |
| --- | --- |
| Faithfulness | 0.8000 |
| Answer relevancy | 0.8838 |
| Context precision | 0.7500 |
| Context recall | 1.0000 |

The scorer skipped 54 cases: 33 generation errors and 21 guardrail responses. Skips are not zero scores. These six questions are the first in dataset order, not a representative random sample. Scores cannot establish overall answer accuracy or clinical correctness. Correct routing also does not establish appropriate handling of insufficient-evidence questions after retrieval.

Initial sandbox attempts could not access Hugging Face and were stopped. The recorded runs used approved network access. PDF parsing emitted missing-fontTools warnings; dependencies were left unchanged.

## Raw reports

- [Retrieval](run_20261207_retrieval_network_dev.json)
- [Answers and routing](run_20261207_answers_network_dev.json)
- [Ragas scores](run_20261207_ragas_dev.json)
