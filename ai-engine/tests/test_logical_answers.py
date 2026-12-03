"""Grounding failures must not release the draft as an authoritative answer."""
import hashlib
import json
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from answers import answer_question, rank_failure_evidence, source_quote
from test_semantic_answers import model_reply


class LogicalAnswerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'service.py'
        self.path.write_text('def connect(enabled):\n    if enabled and check():\n        return True\n    return False\n')
        self.item = self.item_for(self.path)
        self.retrieval = {'results': [self.item], 'warning': None}
        self.env = patch.dict('os.environ', {'CODEMIND_LOCAL_MODEL': 'fixture'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def item_for(self, path):
        return {'path': path.relative_to(self.root).as_posix(), 'startLine': 1,
                'endLine': len(path.read_text().splitlines()),
                'sourceHash': hashlib.sha256(path.read_bytes()).hexdigest(), 'reason': 'Source'}

    def review(self, **changes):
        return json.dumps({'addressed': True, 'claims': [{
            'text': 'If enabled is false, check() is skipped and the function returns False.',
            'source': 1, 'quote': '    if enabled and check():\n        return True\n    return False',
            **changes}]})

    def test_logical_answer_requires_source_linked_reasoning(self):
        with patch('answers.urlopen', return_value=model_reply(self.review())) as model:
            result = answer_question(self.root, 'What happens if enabled is false?', self.retrieval)
        self.assertEqual(model.call_count, 1)
        self.assertIn('check() is skipped', result['answer'])
        self.assertNotIn('comparison fails', result['answer'])
        self.assertEqual(result['answerValidation'], 'source-linked-generation')
        self.assertEqual(result['answerSupport'][0]['source'], 1)

    def test_behavior_question_with_explain_suffix_is_not_a_module_outline(self):
        self.item.update(name='service.py', reason='Requested file: service.py')
        with patch('answers.urlopen', return_value=model_reply(self.review())) as model:
            result = answer_question(self.root,
                'In service.py, can connect return True when enabled is false? '
                'Explain which checks run or are skipped and the result.', self.retrieval)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(result['answerMode'], 'local-llm')
        self.assertIn('check() is skipped', result['answer'])

    def test_simple_file_overviews_remain_deterministic(self):
        self.item.update(name='service.py', reason='Requested file: service.py')
        for question in ('Explain service.py', 'What does service.py do?'):
            with self.subTest(question=question), patch('answers.urlopen') as model:
                result = answer_question(self.root, question, self.retrieval)
            model.assert_not_called()
            self.assertEqual(result['answerMode'], 'verified-module-outline')

    def test_default_model_disables_thinking_and_review_receives_plain_source(self):
        with patch.dict(os.environ):
            os.environ.pop('CODEMIND_LOCAL_MODEL', None)
            with patch('answers.urlopen', return_value=model_reply(self.review())) as model:
                answer_question(self.root, 'How does connect work?', self.retrieval)
        sent = [json.loads(call.args[0].data) for call in model.call_args_list]
        self.assertTrue(all(p['model'] == 'qwen3.5:9b' and p['think'] is False for p in sent))
        self.assertNotIn('1: def connect', sent[0]['messages'][1]['content'])

    def test_fabricated_quotes_and_invalid_sources_fail_closed(self):
        for changes in ({'quote': 'return bank.transfer()'}, {'source': 0}, {'source': True}):
            with self.subTest(changes=changes), patch('answers.urlopen', return_value=model_reply(self.review(**changes))):
                result = answer_question(self.root, 'How does connect work?', self.retrieval)
            self.assertEqual(result['answerMode'], 'evidence')
            self.assertNotIn('Unsafe draft', result['answer'])
            self.assertNotIn('answerSupport', result)

    def test_double_escaped_quotes_are_accepted_only_when_they_match_source(self):
        raw = '    if enabled and check():\\n        return True\\n    return False'
        with patch('answers.urlopen', return_value=model_reply(self.review(quote=raw))):
            result = answer_question(self.root, 'What happens if enabled is false?', self.retrieval)
        self.assertEqual(result['answerMode'], 'local-llm')
        self.assertIn('\n', result['answerSupport'][0]['quote'])

    def test_normalization_does_not_make_fabricated_code_valid(self):
        raw = '    if enabled or check():\\n        return True\\n    return False'
        with patch('answers.urlopen', return_value=model_reply(self.review(quote=raw))):
            result = answer_question(self.root, 'What happens if enabled is false?', self.retrieval)
        self.assertEqual(result['answerMode'], 'evidence')

    def test_quote_matching_recovers_source_indentation_but_preserves_literals(self):
        source = '    if ready:\n        return "not  authorized"'
        self.assertEqual(source_quote('if ready:\\nreturn \\"not  authorized\\"', source), source.strip())
        self.assertEqual(source_quote('if ready:\nreturn "not authorized"', source), '')
        self.assertEqual(source_quote('if missing:\nreturn "not  authorized"', source), '')

    def test_duplicate_claims_are_rendered_once(self):
        review = json.loads(self.review())
        review['claims'] *= 3
        with patch('answers.urlopen', return_value=model_reply(json.dumps(review))):
            result = answer_question(self.root, 'What happens if enabled is false?', self.retrieval)
        self.assertEqual(len(result['answerSupport']), 1)
        self.assertEqual(result['answer'].count('check() is skipped'), 1)

    def test_reviewer_insufficient_evidence_never_releases_draft(self):
        with patch('answers.urlopen', return_value=model_reply('{"addressed":false,"claims":[]}')):
            result = answer_question(self.root, 'Can it contact banks?', self.retrieval)
        self.assertEqual(result['answerMode'], 'evidence')
        self.assertNotIn('Invented capability', result['answer'])

    def test_review_outage_returns_evidence_not_unreviewed_draft(self):
        with patch('answers.urlopen', side_effect=TimeoutError()):
            result = answer_question(self.root, 'Why does it fail?', self.retrieval)
        self.assertEqual(result['answerMode'], 'evidence')
        self.assertNotIn('Draft.', result['answer'])

    def test_source_change_during_review_discards_everything(self):
        def changed(*args, **kwargs):
            self.path.write_text('changed\n')
            return model_reply(self.review())
        with patch('answers.urlopen', side_effect=changed):
            result = answer_question(self.root, 'How does connect work?', self.retrieval)
        self.assertEqual(result['citations'], [])
        self.assertEqual(result['results'], [])
        self.assertNotIn('check() is skipped', result['answer'])
        self.assertNotIn('answerSupport', result)

    def test_missing_evidence_does_not_invoke_model(self):
        with patch('answers.urlopen') as model:
            result = answer_question(self.root, 'Does missing.py contact a bank?', {'results': []})
        model.assert_not_called()
        self.assertIn("couldn't find", result['answer'])

    def test_handler_ranking_prefers_implementation_and_rejects_stale_sources(self):
        self.path.write_text('try:\n    remote()\nexcept OSError:\n    fallback()\n')
        handler = self.item_for(self.path)
        docs = self.root / 'settings.json'
        docs.write_text('{"description":"unavailable fallback except"}\n')
        stale = {**handler, 'sourceHash': '0' * 64}
        ranked = rank_failure_evidence(self.root, [self.item_for(docs), stale, handler], 1)
        self.assertEqual(ranked, [handler])
