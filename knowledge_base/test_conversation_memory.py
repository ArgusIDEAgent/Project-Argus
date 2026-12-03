from pathlib import Path
import hashlib
import tempfile
import unittest

from knowledge_base.conversation_memory import ConversationMemory, ChatWindow
from knowledge_base.identity import repository_id
from knowledge_base.personal_preferences import PersonalPreferences


class ConversationMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'repo'
        self.root.mkdir()
        self.memory = ConversationMemory(self.root, repository_id(self.root))

    def test_session_questions_and_isolation(self):
        first = self.memory.session()
        second = self.memory.session()
        self.memory.record(first, 'Where is login?', 'answered')
        self.memory.record(first, 'Where is login?', 'answered')
        self.assertEqual(len(self.memory.context(first)['recent']), 2)
        self.assertEqual(self.memory.context(second)['recent'], [])
        self.assertEqual(self.memory.overview()['repeatedQuestions'][0]['count'], 2)
        self.memory.delete('sessions', first)
        with self.assertRaises(ValueError):
            self.memory.context(first)
        self.assertTrue((self.root / '.codemind' / '.gitignore').is_file())

    def test_fact_revalidates_source_and_preference_is_outside_repo(self):
        source = self.root / 'auth.py'
        source.write_text('def login(): pass\n')
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        self.memory.put_fact('login is defined here', 'auth.py', digest)
        self.assertTrue(self.memory.facts()[0]['current'])
        source.write_text('def login(user): pass\n')
        self.assertFalse(self.memory.facts()[0]['current'])
        with self.assertRaises(ValueError):
            self.memory.put_fact('unsafe', '../outside', digest)
        personal = PersonalPreferences(Path(self.temp.name) / 'user')
        personal.add('Prefer concise answers')
        self.assertEqual(personal.list()[0]['text'], 'Prefer concise answers')
        self.assertFalse((self.root / '.codemind' / 'preferences.db').exists())

    def test_open_panel_context_is_isolated_bounded_and_source_checked(self):
        source = self.root / 'auth.py'
        source.write_text('def login(): pass\n')
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        repo = repository_id(self.root)
        first = ChatWindow.open(repo)
        second = ChatWindow.open(repo)
        ChatWindow.record(repo, first, question='Where is login?', answer='login is in auth.py',
                          redact=lambda value: value,
                          snapshot_id='a' * 32, sources=[{'path': 'auth.py', 'sourceHash': digest}],
                          target={'name': 'login', 'path': 'auth.py'})
        self.assertEqual(ChatWindow.context(repo, second, self.root)['status'], 'not_needed')
        self.assertEqual(ChatWindow.context(repo, first, self.root, 'a' * 32)['status'], 'used')
        self.assertEqual(ChatWindow.context(repo, first, self.root, 'b' * 32)['status'], 'stale')
        source.write_text('def login(user): pass\n')
        self.assertEqual(ChatWindow.context(repo, first, self.root, 'a' * 32)['status'], 'stale')
        ChatWindow.close(repo, first)
        self.assertEqual(ChatWindow.context(repo, first, self.root)['status'], 'unavailable')
        self.assertFalse((self.root / '.codemind' / 'conversation_memory.db').exists())
