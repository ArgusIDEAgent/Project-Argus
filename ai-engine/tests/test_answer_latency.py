"""Safety boundaries for measured local answers; no live model required."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import api
import answers
from answer_runtime import AnswerCancelled, AnswerRun
from knowledge_base.retrieval import HybridRetriever
from knowledge_base.storage import RepositoryStorage, current_storage
from query_system.local_model_policy import selected_model
from test_semantic_answers import model_reply


class LatencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / 'service.py'
        self.source.write_text('def connect(enabled):\n    if enabled:\n        return True\n    return False\n')
        self.item = dict(path='service.py', name='connect', startLine=1, endLine=4,
                         sourceHash=hashlib.sha256(self.source.read_bytes()).hexdigest(), reason='Source')
        self.retrieval = dict(results=[self.item], warning=None, knowledgeSnapshotId='a'*32,
                              knowledgeSourceHash='b'*64, synchronization={'fresh': True})
        self.review = {'addressed': True, 'claims': [{'text': 'When enabled is false the function returns False.',
            'source': 1, 'quote': '    if enabled:\n        return True\n    return False'}]}
        self.env = patch.dict(os.environ, {'CODEMIND_LOCAL_MODEL': 'qwen3.5:9b', 'CODEMIND_ANSWER_CACHE': '1',
                                          'CODEMIND_PARALLEL_RETRIEVAL': '1'})
        self.env.start(); self.addCleanup(self.env.stop)

    def ask(self, question='How does connect behave?', preferences=''):
        run = AnswerRun()
        with run.scope():
            result = answers.answer_question(self.root, question, self.retrieval, preferences=preferences)
        return result, run

    def test_cache_reuses_validated_claims_and_rebuilds_current_response(self):
        with patch('answers.model_digest', return_value='c'*64), patch('answers.urlopen',
                side_effect=lambda *a, **kw: model_reply(json.dumps(self.review))) as call:
            first, cold = self.ask()
            second, warm = self.ask()
        self.assertEqual(call.call_count, 1)
        self.assertEqual(first['answer'], second['answer'])
        self.assertEqual(first['citations'], second['citations'])
        self.assertEqual(cold.cache, 'miss'); self.assertEqual(warm.cache, 'hit')
        self.assertEqual(warm.route, 'strong')

    def test_cache_identity_preferences_model_digest_and_policy_invalidate(self):
        with patch('answers.model_digest', return_value='c'*64) as digest, patch('answers.urlopen',
                side_effect=lambda *a, **kw: model_reply(json.dumps(self.review))) as call:
            self.ask()
            self.ask(preferences='brief')
            digest.return_value = 'd'*64
            self.ask()
            with patch('answers.PROMPT_VERSION', 'new'):
                self.ask()
            self.retrieval['knowledgeSnapshotId'] = 'e'*32
            self.ask()
        self.assertEqual(call.call_count, 5)

    def test_followups_stale_snapshot_disable_and_missing_digest_do_not_reuse(self):
        with patch('answers.model_digest', return_value='c'*64), patch('answers.urlopen',
                side_effect=lambda *a, **kw: model_reply(json.dumps(self.review))) as call:
            for _ in range(2): self.ask('How does it behave?')
            with patch.dict(os.environ, {'CODEMIND_ANSWER_CACHE': '0'}):
                for _ in range(2): self.ask()
            self.retrieval['synchronization']['fresh'] = False
            for _ in range(2): self.ask()
            self.retrieval['synchronization']['fresh'] = True
            with patch('answers.model_digest', return_value=None):
                for _ in range(2): self.ask()
        self.assertEqual(call.call_count, 8)

    def test_cache_cannot_release_changed_sources_or_invalid_cached_quotes(self):
        with patch('answers.model_digest', return_value='c'*64), patch('answers.urlopen',
                side_effect=lambda *a, **kw: model_reply(json.dumps(self.review))) as call:
            self.ask()
            with patch('knowledge_base.cache.cache_get', return_value={
                    'addressed': True, 'claims': [{'text': 'Invented', 'source': 1, 'quote': 'return bank.transfer()'}]}):
                result, _ = self.ask()
                self.assertEqual(result['answerMode'], 'local-llm')
            self.source.write_text('changed\n')
            result, _ = self.ask()
            self.assertEqual(result['results'], [])
            self.assertEqual(call.call_count, 2)

    def test_invalid_generation_is_not_cached(self):
        with patch('answers.model_digest', return_value='c'*64), patch('answers.urlopen',
                side_effect=lambda *a, **kw: model_reply('{"addressed":false,"claims":[]}')) as call:
            for _ in range(2): self.assertEqual(self.ask()[0]['answerMode'], 'evidence')
        self.assertEqual(call.call_count, 2)

    def test_cache_storage_rejection_does_not_break_healthy_generation(self):
        with patch('answers.model_digest', return_value='c'*64), \
                patch('knowledge_base.cache.cache_get', side_effect=ValueError('Unsafe cache path')), \
                patch('answers.urlopen', return_value=model_reply(json.dumps(self.review))):
            self.assertEqual(self.ask()[0]['answerMode'], 'local-llm')

    def test_evidence_reads_once_per_file_per_pass_but_final_check_reads_again(self):
        rows = [self.item, {**self.item, 'startLine': 2}]
        original = Path.read_bytes
        reads = []
        def read(path):
            if path == self.source: reads.append(path)
            return original(path)
        with patch.object(Path, 'read_bytes', read):
            answers.evidence_for(self.root, rows)
            self.assertEqual(len(reads), 1)
            answers.evidence_for(self.root, rows)
            self.assertEqual(len(reads), 2)

    def test_cancellation_discards_generated_content_and_releases_model_slot(self):
        from query_system.local_model_policy import GENERATION_LOCK
        run = AnswerRun()
        def response(*args, **kwargs):
            run.cancelled.set()
            return model_reply(json.dumps(self.review))
        with run.scope(), patch('answers.urlopen', side_effect=response):
            with self.assertRaises(AnswerCancelled):
                answers.grounded_answer('qwen3.5:9b', 'How?', answers.evidence_for(self.root, [self.item])[1])
        self.assertTrue(GENERATION_LOCK.acquire(blocking=False)); GENERATION_LOCK.release()

    def test_shared_policy_default_override_disabled_and_cloud_rejection(self):
        with patch.dict(os.environ):
            os.environ.pop('CODEMIND_LOCAL_MODEL', None)
            self.assertEqual(selected_model(), 'qwen3.5:9b')
        for value in ('llama3:latest', ''):
            with patch.dict(os.environ, {'CODEMIND_LOCAL_MODEL': value}): self.assertEqual(selected_model(), value)
        with patch.dict(os.environ, {'CODEMIND_LOCAL_MODEL': 'example:cloud'}):
            with self.assertRaises(ValueError): selected_model()

    def test_parallel_channels_preserve_storage_context_and_sequential_output(self):
        barrier = threading.Barrier(2)
        contexts = []
        def channel(query, filters, limit):
            contexts.append(current_storage().root)
            barrier.wait(timeout=3)
            return {'results': [], 'mode': 'semantic', 'warning': None}
        with RepositoryStorage(self.root).scope():
            parallel = HybridRetriever(self.root, 'repo', self.root, exact_search=lambda *a: [],
                                       keyword_search=channel, semantic_search=channel).retrieve('Where do errors get logged?')
            self.assertEqual(contexts, [self.root, self.root])
            with patch.dict(os.environ, {'CODEMIND_PARALLEL_RETRIEVAL': '0'}):
                sequential = HybridRetriever(self.root, 'repo', self.root, exact_search=lambda *a: [],
                    keyword_search=lambda *a: {'results': [], 'warning': None},
                    semantic_search=lambda *a: {'results': [], 'mode': 'semantic', 'warning': None}).retrieve('Where do errors get logged?')
        self.assertEqual(parallel, sequential)

    def test_stream_auth_errors_events_and_same_final_contract(self):
        repo = api.make_repo_id(str(self.root))
        with patch.dict(api._REGISTERED_REPOS, {repo: {'rootPath': str(self.root)}}, clear=True), \
                patch.object(api, '_SESSION_TOKEN', 'test'), patch.object(api, 'DEFAULT_DATA_DIR', None), \
                patch.object(api, '_issue_session_token', return_value='test'), \
                patch.dict(os.environ, {'CODEMIND_AUTO_SYNC': '0'}), \
                patch('knowledge_base.synchronization.observe_sources', return_value={'digest': 'b'*64}), \
                patch.object(api, 'search_code', return_value=self.retrieval), \
                patch('answers.model_digest', return_value=None), \
                patch('answers.urlopen', side_effect=lambda *a, **kw: model_reply(json.dumps(self.review))), \
                TestClient(api.app, base_url='http://127.0.0.1') as client:
            # Lifespan issues a token; use it without exposing it in output.
            headers = {'x-codemind-session': api._SESSION_TOKEN}
            body = {'repoId': repo, 'query': 'How does connect behave?'}
            self.assertEqual(client.post('/ask/stream', json=body).status_code, 401)
            self.assertEqual(client.post('/ask/stream', json={**body, 'repoId':'f'*24}, headers=headers).status_code, 404)
            reply = client.post('/ask/stream', json=body, headers=headers)
            events = [json.loads(line) for line in reply.text.splitlines()]
            self.assertEqual(events[0]['type'], 'stage')
            self.assertTrue(any(e['type']=='verified_evidence' for e in events))
            self.assertTrue(all('answer' not in e for e in events[:-1]))
            final = events[-1]['response']
            self.assertEqual(events[-1]['type'], 'final')
            self.assertEqual(final['answerMode'], 'local-llm')
            self.assertIn('retrieval', final['diagnostics']['timingsMs'])
            normal = client.post('/ask', json=body, headers=headers).json()
            self.assertEqual(final['answer'], normal['answer'])
            self.assertEqual(final['citations'], normal['citations'])
