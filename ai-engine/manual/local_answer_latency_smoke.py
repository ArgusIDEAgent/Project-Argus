"""Real cached BGE + FAISS + loopback API + Ollama, in a temporary repository.

Run from the checkout with .venv/bin/python; never downloads a model or changes
the user's running engine. Reports exact answers and timings to stdout.
"""
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(PROJECT/'ai-engine'), str(PROJECT)]
import api
import config
import indexer
from fastembed import TextEmbedding
import httpx
import uvicorn
from knowledge_base.graph import build_graph
from knowledge_base.storage import RepositoryStorage
from knowledge_base.synchronization import SnapshotStore


def main():
    model = TextEmbedding(model_name=config.EMBEDDING_MODEL_NAME,
        cache_dir=str(Path(config.DEFAULT_DATA_DIR)/'models'), local_files_only=True, threads=2)
    with tempfile.TemporaryDirectory(prefix='cm-latency-live-') as directory:
        root = Path(directory).resolve()
        shutil.copyfile(PROJECT/'ai-engine/sample_code/auth_service.py', root/'auth_service.py')
        repo = config.make_repo_id(str(root))
        with patch.dict(os.environ, {'CODEMIND_AUTO_SYNC': '0', 'CODEMIND_LOCAL_MODEL': 'qwen3.5:9b', 'CODEMIND_ANSWER_CACHE': '1'}), \
             patch.object(api, 'DEFAULT_DATA_DIR', None), patch.object(api, '_issue_session_token', return_value='isolated-smoke'), \
             patch.object(config, 'get_embedding_model', return_value=model), \
             patch.object(indexer, 'get_embedding_model', return_value=model), \
             patch.dict(api._REGISTERED_REPOS, {repo: {'rootPath': str(root)}}, clear=True):
            with RepositoryStorage(root).scope():
                store = SnapshotStore(root, repo)
                store.publish(client=config.get_qdrant_client(), collection=config.COLLECTION_NAME,
                              index_directory=indexer.index_directory, build_graph=build_graph)
            assert store.view()['fresh']
            sock = socket.socket(); sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(api.app, log_level='error', access_log=False))
            worker = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
            worker.start()
            deadline = time.monotonic()+20
            while not server.started:
                if not worker.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError('Isolated API did not start')
                time.sleep(0.05)
            try:
                with httpx.Client(base_url=f'http://127.0.0.1:{port}',
                                  headers={'x-codemind-session': 'isolated-smoke'}, timeout=180, trust_env=False) as client:
                    for question in (
                        'In auth_service.py, how does verify_token handle an expired JWT differently from another invalid JWT, and which claims are required?',
                        'In auth_service.py, what happens if generate_token is called when ARGUS_DEMO_JWT_SECRET has fewer than 32 characters? Can it return a signed token?',
                    ):
                        for label in ('first', 'repeat', 'cache_disabled'):
                            with patch.dict(os.environ, {'CODEMIND_ANSWER_CACHE': '0' if label=='cache_disabled' else '1'}):
                                started = time.perf_counter(); first_evidence = None; events = []
                                with client.stream('POST', '/ask/stream', json={'repoId':repo, 'query':question, 'limit':5}) as response:
                                    response.raise_for_status()
                                    for line in response.iter_lines():
                                        event = json.loads(line); events.append(event)
                                        if event['type']=='verified_evidence': first_evidence = time.perf_counter()-started
                                elapsed = time.perf_counter()-started
                                assert events[-1]['type']=='final', events
                                result = events[-1]['response']
                                print(json.dumps({'question':question,'cohort':label,'seconds':elapsed,
                                    'first_evidence_seconds':first_evidence,'answerMode':result.get('answerMode'),
                                    'answer':result.get('answer'),'warning':result.get('warning'),
                                    'diagnostics':result.get('diagnostics'), 'sources': result.get('citations')}), flush=True)
            finally:
                server.should_exit = True
                worker.join(timeout=10)
                sock.close()
                if worker.is_alive(): raise RuntimeError('Isolated API failed to stop')


if __name__ == '__main__':
    main()
