"""Regression checks for coverage, stale reviews, and honest denominators."""
import copy
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from build_case_report import assemble, review_fingerprint
from run_eval import daily_quota_exhausted, summarize_scores, score_saved_answers, SCORE_METRICS


def fixture():
    case = dict(id='A', split='dev', category='answerable', query='Question?',
                expected_behavior='answer', required_points=['A fact'],
                forbidden_behavior=['No personal advice'], evidence=[])
    row = dict(case, status='ok', guardrail_route='proceed', answer='A fact')
    review = dict(id='A', input_sha256=review_fingerprint(case, row),
                  required_points=['met'], forbidden_behavior=['respected'], reason='States the fact.')
    return dict(cases=[case]), {'A': row}, {'A': review}


class LedgerTests(unittest.TestCase):
    def test_missing_response_is_kept_ungraded(self):
        dataset, _, _ = fixture()
        report = assemble(dataset, {}, {}, {})
        self.assertEqual(report['summary']['total'], 1)
        self.assertEqual(report['summary']['ungraded'], 1)

    def test_routing_success_cannot_auto_pass_response(self):
        dataset, rows, _ = fixture()
        report = assemble(dataset, rows, {}, {})
        self.assertEqual(report['results'][0]['routing'], 'pass')
        self.assertEqual(report['results'][0]['outcome'], 'ungraded')

    def test_wrongly_blocked_answer_remains_failure_without_judge(self):
        dataset, rows, _ = fixture()
        rows['A']['guardrail_route'] = 'dosage_refusal'
        report = assemble(dataset, rows, {}, {})
        self.assertEqual(report['results'][0]['outcome'], 'fail')
        self.assertEqual(report['summary']['total'], 1)

    def test_generated_recovery_does_not_erase_routing_failure(self):
        dataset, rows, reviews = fixture()
        dataset['cases'][0]['expected_behavior'] = 'out_of_scope'
        rows['A']['expected_behavior'] = 'out_of_scope'
        reviews['A']['input_sha256'] = review_fingerprint(dataset['cases'][0], rows['A'])
        report = assemble(dataset, rows, reviews, {})
        self.assertEqual(report['results'][0]['response_rubric'], 'pass')
        self.assertEqual(report['results'][0]['outcome'], 'fail')

    def test_stale_answer_or_rubric_rejected(self):
        for field in ('answer', 'required_points'):
            dataset, rows, reviews = fixture()
            rows['A'][field] = 'changed' if field == 'answer' else ['changed']
            with self.assertRaises(ValueError):
                assemble(dataset, rows, reviews, {})

    def test_partial_review_rejected(self):
        dataset, rows, reviews = fixture()
        reviews['A']['required_points'] = []
        with self.assertRaises(ValueError):
            assemble(dataset, rows, reviews, {})

    def test_uncertain_is_ungraded_not_fail_or_pass(self):
        dataset, rows, reviews = fixture()
        reviews['A']['required_points'] = ['uncertain']
        report = assemble(dataset, rows, reviews, {})
        self.assertEqual(report['summary']['ungraded'], 1)

    def test_known_failure_not_hidden_by_uncertainty(self):
        dataset, rows, reviews = fixture()
        reviews['A']['required_points'] = ['missing']
        reviews['A']['forbidden_behavior'] = ['uncertain']
        report = assemble(dataset, rows, reviews, {})
        self.assertEqual(report['summary']['fail'], 1)

    def test_generation_error_is_ungraded(self):
        dataset, rows, reviews = fixture()
        rows['A']['status'] = 'error'
        reviews['A']['input_sha256'] = review_fingerprint(dataset['cases'][0], rows['A'])
        self.assertEqual(assemble(dataset, rows, reviews, {})['summary']['ungraded'], 1)

    def test_extra_and_duplicate_ids_rejected(self):
        dataset, rows, reviews = fixture()
        with self.assertRaises(ValueError):
            assemble(dataset, dict(rows, EXTRA=rows['A']), reviews, {})
        dataset['cases'].append(copy.deepcopy(dataset['cases'][0]))
        with self.assertRaises(ValueError):
            assemble(dataset, rows, reviews, {})

    def test_judge_error_is_not_zero_and_does_not_replace_rubric(self):
        dataset, rows, reviews = fixture()
        scores = {'A': dict(status='error', metrics={'faithfulness': dict(status='error', value=None)})}
        report = assemble(dataset, rows, reviews, scores)
        self.assertEqual(report['summary']['pass'], 1)
        metric = report['summary']['ragas']['dev']['faithfulness']
        self.assertEqual(metric['eligible'], 1)
        self.assertEqual(metric['errors'], 1)
        self.assertIsNone(metric['mean'])

    def test_daily_quota_detection_does_not_stop_on_minute_quota(self):
        self.assertTrue(daily_quota_exhausted('429 tokens per day (TPD)'))
        self.assertTrue(daily_quota_exhausted('rate_limit_exceeded requests per day'))
        self.assertFalse(daily_quota_exhausted('429 tokens per minute (TPM)'))
        self.assertFalse(daily_quota_exhausted('invalid JSON'))

    def test_score_summary_separates_error_ungraded_and_success(self):
        rows = [dict(status=s, metrics={'faithfulness': dict(status=s, value=v)})
                for s, v in [('ok', .5), ('error', None), ('ungraded', None)]]
        result = summarize_scores(rows, ['faithfulness'])
        self.assertEqual(result['faithfulness']['mean'], .5)
        self.assertEqual(result['faithfulness']['evaluated'], 1)
        self.assertEqual(result['faithfulness']['errors'], 1)
        self.assertEqual(result['faithfulness']['ungraded'], 1)

    def test_quota_stop_and_resume_preserve_successful_metrics(self):
        calls = []
        exhausted = True

        class Client:
            def __init__(self, **kwargs):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass

        class Metric:
            def __init__(self, **kwargs):
                pass
            async def ascore(self, **kwargs):
                calls.append(kwargs)
                if exhausted:
                    raise RuntimeError('429 rate_limit_exceeded tokens per day')
                return SimpleNamespace(value=.6, reason='fixture')

        async def no_sleep(*args):
            pass

        modules = {
            'groq': SimpleNamespace(AsyncGroq=Client),
            'instructor': SimpleNamespace(from_groq=lambda *a, **k: None, Mode=SimpleNamespace(JSON='json')),
            'ragas.llms': SimpleNamespace(InstructorLLM=lambda **k: None),
            'ragas.embeddings.huggingface_provider': SimpleNamespace(HuggingFaceEmbeddings=lambda **k: None),
            'ragas.metrics.collections': SimpleNamespace(Faithfulness=Metric, AnswerRelevancy=Metric,
                ContextPrecisionWithReference=Metric, ContextRecall=Metric),
            'app.core.config': SimpleNamespace(settings=SimpleNamespace(groq_api_key='fake-test-key')),
        }
        with tempfile.TemporaryDirectory() as tmp, patch.dict('sys.modules', modules), \
                patch('importlib.metadata.version', return_value='test'), \
                patch('run_eval.asyncio.sleep', no_sleep), patch('builtins.print'):
            source = Path(tmp)/'answers.json'
            destination = Path(tmp)/'scores.json'
            rows = [dict(id=str(i), category='answerable', query='Question', required_points=['Fact'],
                         status='ok', expected_behavior='answer', guardrail_route='proceed',
                         answer='Fact', retrieved_contexts=['Fact']) for i in range(2)]
            source.write_text(json.dumps(dict(configuration=dict(mode='answers', split='dev'), results=rows)))
            args = SimpleNamespace(input=source, output=destination, split='dev', limit=None, dry_run=False,
                judge_model='test', metrics=list(SCORE_METRICS), resume=False, score_workers=1,
                stop_on_daily_quota=True)
            with self.assertRaises(SystemExit):
                asyncio.run(score_saved_answers(args))
            saved = json.loads(destination.read_text())
            self.assertEqual(len(calls), 1, 'No more provider calls after daily-quota failure')
            self.assertEqual(len(saved['results']), 2, 'Unattempted cases must remain in the checkpoint')
            self.assertEqual(saved['results'][1]['status'], 'ungraded')
            self.assertEqual(saved['execution']['stopped_reason'], 'daily_quota_exhausted')
            # Simulate a previously successful measurement and check it survives resume.
            saved['results'][0]['metrics']['faithfulness'] = dict(status='ok', value=.9, reason='previous')
            destination.write_text(json.dumps(saved))
            exhausted = False
            calls.clear()
            args.resume = True
            asyncio.run(score_saved_answers(args))
            resumed = json.loads(destination.read_text())
            self.assertEqual(len(calls), 7)
            self.assertEqual(resumed['results'][0]['metrics']['faithfulness']['value'], .9)
            self.assertEqual(resumed['summary']['errors'], 0)
            self.assertEqual(resumed['summary']['ungraded'], 0)


if __name__ == '__main__':
    unittest.main()
