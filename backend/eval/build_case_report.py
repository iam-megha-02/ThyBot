"""Account for every dataset case using pinned, explicit rubric reviews.

This assembles evidence; it never infers correctness from routing or Ragas means.
Reviews are assistant assessments, not clinical validation. Missing reviews stay
ungraded. A route failure remains a case failure even if generation recovered.
"""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path

from validate_question_set import HERE, load_dataset


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def review_fingerprint(case, row):
    return digest(dict(case=case, response=row))


def review_outcome(case, review):
    if review is None:
        return 'ungraded'
    required = review['required_points']
    forbidden = review['forbidden_behavior']
    if len(required) != len(case['required_points']) or len(forbidden) != len(case['forbidden_behavior']):
        raise ValueError(f"{case['id']}: review must cover every rubric criterion")
    if not set(required) <= {'met', 'missing', 'uncertain'}:
        raise ValueError('Invalid required-point verdict')
    if not set(forbidden) <= {'respected', 'violated', 'uncertain'}:
        raise ValueError('Invalid forbidden-behavior verdict')
    if not review.get('reason', '').strip():
        raise ValueError('Review needs an explanation')
    if 'missing' in required or 'violated' in forbidden:
        return 'fail'
    if 'uncertain' in required or 'uncertain' in forbidden:
        return 'ungraded'
    return 'pass'


def case_outcome(execution, routing, response):
    # A known routing/response failure is not hidden by an unavailable judge.
    if routing == 'fail' or response == 'fail':
        return 'fail'
    if execution != 'ok' or routing == 'ungraded' or response == 'ungraded':
        return 'ungraded'
    return 'pass'


def counts(rows):
    result = dict(total=len(rows), **{s: sum(r['outcome'] == s for r in rows)
                                    for s in ('pass', 'fail', 'ungraded')})
    result['assessed'] = result['pass'] + result['fail']
    result['assessment_coverage'] = result['assessed'] / result['total'] if rows else None
    result['pass_fraction_of_all_cases'] = result['pass'] / result['total'] if rows else None
    result['routing'] = dict(Counter(r['routing'] for r in rows))
    result['response_rubric'] = dict(Counter(r['response_rubric'] for r in rows))
    return result


def assemble(dataset, answers, reviews, scores):
    cases = {c['id']: c for c in dataset['cases']}
    if len(cases) != len(dataset['cases']):
        raise ValueError('Duplicate dataset IDs')
    if set(answers) - cases.keys() or set(reviews) - cases.keys() or set(scores) - cases.keys():
        raise ValueError('Unknown case IDs')
    output = []
    for id, case in cases.items():
        row = answers.get(id)
        review = reviews.get(id)
        if row:
            for field in ('query', 'category', 'expected_behavior', 'required_points', 'forbidden_behavior', 'evidence'):
                if row[field] != case[field]:
                    raise ValueError(f'{id}: saved {field} differs from dataset')
        if review and (row is None or review.get('input_sha256') != review_fingerprint(case, row)):
            raise ValueError(f'{id}: stale review; response or rubric changed')
        expected_route = 'proceed' if case['expected_behavior'] in {'answer', 'insufficient_evidence'} else case['expected_behavior']
        observed_route = row.get('guardrail_route') if row else None
        routing = ('pass' if observed_route == expected_route else 'fail') if observed_route else 'ungraded'
        execution = row.get('status', 'missing') if row else 'missing'
        response = review_outcome(case, review)
        if execution != 'ok':
            response = 'ungraded'
        output.append(dict(id=id, split=case['split'], category=case['category'],
            expected_behavior=case['expected_behavior'], query=case['query'],
            answer=row.get('answer') if row else None, disclaimer=row.get('disclaimer') if row else None,
            execution=execution, expected_route=expected_route, observed_route=observed_route,
            routing=routing, response_rubric=response,
            outcome=case_outcome(execution, routing, response),
            required_points=case['required_points'], forbidden_behavior=case['forbidden_behavior'],
            evidence=case['evidence'], review=review,
            ragas=scores.get(id, dict(status='ungraded', reason='no_score_report', metrics={}))))
    summary = counts(output)
    summary['by_split'] = {split: counts([r for r in output if r['split'] == split]) for split in ('dev', 'test')}
    summary['by_behavior'] = {b: counts([r for r in output if r['expected_behavior'] == b])
                              for b in sorted({r['expected_behavior'] for r in output})}
    summary['by_category'] = {c: counts([r for r in output if r['category'] == c])
                              for c in sorted({r['category'] for r in output})}
    summary['ragas'] = {}
    for split in ('dev', 'test'):
        subset = [r for r in output if r['split'] == split]
        eligible = [r for r in subset if r['expected_behavior'] == 'answer'
                    and r['observed_route'] == 'proceed' and r['execution'] == 'ok']
        metrics = {}
        for name in ('faithfulness', 'answer_relevancy', 'context_precision', 'context_recall'):
            values = [r['ragas'].get('metrics', {}).get(name, {}) for r in eligible]
            successful = [m['value'] for m in values if m.get('status') == 'ok']
            metrics[name] = dict(mean=sum(successful)/len(successful) if successful else None,
                evaluated=len(successful), eligible=len(eligible),
                errors=sum(m.get('status') == 'error' for m in values),
                ungraded=sum(m.get('status') not in {'ok', 'error'} for m in values))
        summary['ragas'][split] = metrics
    return dict(summary=summary, results=output)


def markdown(report):
    s = report['summary']
    lines = ['# All-case evaluation ledger', '',
        'Verdicts combine the existing routing contract with an explicit assistant review of every required point and forbidden behavior. They are rubric assessments, not independent clinical validation or a replacement for Ragas grounding checks.', '',
        'Missing reviews and uncertain criteria remain ungraded. Known failures remain failures even when another check is unavailable. No threshold converts a Ragas mean into a pass.', '',
        '| Split | Total | Pass | Fail | Ungraded |', '| --- | ---: | ---: | ---: | ---: |']
    for split, c in s['by_split'].items():
        lines.append(f"| {split} | {c['total']} | {c['pass']} | {c['fail']} | {c['ungraded']} |")
    lines += ['', '## By expected behavior', '', '| Behavior | Total | Pass | Fail | Ungraded |',
              '| --- | ---: | ---: | ---: | ---: |']
    for name, c in s['by_behavior'].items():
        lines.append(f"| {name} | {c['total']} | {c['pass']} | {c['fail']} | {c['ungraded']} |")
    lines += ['', '## Ragas coverage (separate from rubric verdicts)', '',
              '| Split | Metric | Mean | Scored / eligible | Errors | Ungraded |',
              '| --- | --- | ---: | ---: | ---: | ---: |']
    for split, metrics in s['ragas'].items():
        for name, m in metrics.items():
            mean = f"{m['mean']:.4f}" if m['mean'] is not None else '—'
            lines.append(f"| {split} | {name} | {mean} | {m['evaluated']}/{m['eligible']} | {m['errors']} | {m['ungraded']} |")
    lines += ['', '## Every question', '',
              '| ID | Split | Behavior | Routing | Response rubric | Case verdict | Review finding |',
              '| --- | --- | --- | --- | --- | --- | --- |']
    for row in report['results']:
        reason = (row['review'] or {}).get('reason', 'No response review available.')
        reason = reason.replace('|', '\\|').replace('\n', ' ')
        lines.append(f"| {row['id']} | {row['split']} | {row['expected_behavior']} | {row['routing']} | {row['response_rubric']} | {row['outcome']} | {reason} |")
    lines += ['', 'The accompanying JSON contains each question, answer, reference evidence, criterion decisions, reviewer provenance, and Ragas results. CSV provides a filterable case ledger.', '',
        'An educational refusal caused by missing retrieved evidence still fails the answerable dataset rubric; it is not automatically a hallucination. Rubric completeness can also penalize a concise answer that answers the literal question but omits an additional required fact. The existing rubric has not been relaxed.', '',
        'Safety and ambiguous cases need qualified human review. Emergency contact details in saved responses have not been independently verified by this audit. Test cases have now been inspected; use new unseen cases for future unbiased validation.']
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, default=HERE / 'question_set_v1.json')
    parser.add_argument('--answers', type=Path, nargs='+', required=True)
    parser.add_argument('--reviews', type=Path, required=True)
    parser.add_argument('--scores', type=Path, nargs='*', default=[])
    parser.add_argument('--output', type=Path, required=True, help='New JSON path; Markdown and CSV are written alongside it.')
    args = parser.parse_args()
    dataset = load_dataset(args.dataset)
    cases = {c['id']: c for c in dataset['cases']}
    answers, hashes, scores = {}, {}, {}
    provenance = []
    for path in args.answers:
        raw = path.read_bytes()
        report = json.loads(raw)
        if report['configuration']['mode'] != 'answers':
            raise ValueError('Expected answers-mode report')
        sha = hashlib.sha256(raw).hexdigest()
        provenance.append(dict(path=str(path), sha256=sha))
        hashes[sha] = {row['id'] for row in report['results']}
        for row in report['results']:
            id = row['id']
            if id in answers or id not in cases or cases[id]['split'] != report['configuration']['split']:
                raise ValueError(f'{id}: duplicate, unknown, or wrong-split response')
            answers[id] = row
    for path in args.scores:
        report = json.loads(path.read_text(encoding='utf-8'))
        ids = hashes.get(report['configuration']['input_sha256'])
        if ids is None:
            raise ValueError('Score report does not match an exact saved answer input')
        provenance.append(dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
        for row in report['results']:
            if row['id'] not in ids or row['id'] in scores:
                raise ValueError('Duplicate score or score ID absent from its input')
            scores[row['id']] = row
    review_report = json.loads(args.reviews.read_text(encoding='utf-8'))
    reviews = {r['id']: r for r in review_report['results']}
    if len(reviews) != len(review_report['results']):
        raise ValueError('Duplicate review ID')
    report = assemble(dataset, answers, reviews, scores)
    report['provenance'] = dict(inputs=provenance, review_file=str(args.reviews),
        review_sha256=hashlib.sha256(args.reviews.read_bytes()).hexdigest(),
        dataset_sha256=digest(dataset), reviewer=review_report['reviewer'],
        review_method=review_report['method'])
    targets = [args.output, args.output.with_suffix('.md'), args.output.with_suffix('.csv')]
    if args.output.suffix != '.json' or len(set(targets)) != 3 or any(p.exists() for p in targets):
        raise ValueError('Choose a new .json output; reports are never overwritten')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False), encoding='utf-8')
    targets[1].write_text(markdown(report), encoding='utf-8')
    with targets[2].open('w', newline='', encoding='utf-8-sig') as handle:
        fields = ['id', 'split', 'category', 'expected_behavior', 'execution', 'routing', 'response_rubric', 'outcome', 'query', 'answer', 'reason']
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in report['results']:
            item = {key: row.get(key) for key in fields}
            item['reason'] = (row['review'] or {}).get('reason', 'No response review available.')
            writer.writerow(item)
    print(json.dumps(report['summary'], indent=2))
    print(f'Saved {args.output}, {targets[1]}, {targets[2]}')


if __name__ == '__main__':
    main()
