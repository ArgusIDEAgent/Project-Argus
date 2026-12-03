"""One measured model policy for both answering paths; no unqualified fast routes."""
import json
import os
import re
import threading
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

POLICY_VERSION = 'measured-local-v1'
DEFAULT_MODEL = 'qwen3.5:9b'
# Serial generation bounds GPU contention across legacy and hybrid chat.
GENERATION_LOCK = threading.Lock()
_WARM_LOCK = threading.Lock()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('Local model redirect refused')


def local_opener():
    return build_opener(ProxyHandler({}), _NoRedirect())


def selected_model():
    model = os.environ.get('CODEMIND_LOCAL_MODEL', DEFAULT_MODEL).strip()
    if model and (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:-]{0,127}', model)
                  or 'cloud' in model.lower() or '//' in model):
        raise ValueError('Unapproved local model')
    return model


def runtime_options(model):
    return {'keep_alive': '10m', **({'think': False} if model.startswith('qwen3.') else {})}


def model_digest(model):
    """Recheck mutable tags for every cache lookup; failure means no cache reuse."""
    try:
        opener = local_opener()
        with opener.open('http://127.0.0.1:11434/api/tags', timeout=2) as reply:
            if reply.geturl() != 'http://127.0.0.1:11434/api/tags':
                return None
            models = json.loads(reply.read(100_000)).get('models', [])
        names = {model, model + ':latest'} if ':' not in model else {model}
        return next((row['digest'] for row in models if row.get('name') in names
                     and re.fullmatch(r'[a-f0-9]{64}', str(row.get('digest', '')))), None)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def schedule_warmup():
    """No source content; skip rather than interfere with active generation."""
    if not _WARM_LOCK.acquire(blocking=False):
        return
    def work():
        acquired = False
        try:
            model = selected_model()
            if not model:
                return
            acquired = GENERATION_LOCK.acquire(blocking=False)
            if not acquired:
                return
            payload = {'model': model, 'messages': [], 'stream': False,
                       'options': {'num_ctx': 8192}, **runtime_options(model)}
            request = Request('http://127.0.0.1:11434/api/chat',
                              data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
            with local_opener().open(request, timeout=30) as reply:
                reply.read(100_000)
        except (OSError, ValueError):
            pass  # Optional warmup never breaks opening chat.
        finally:
            if acquired:
                GENERATION_LOCK.release()
            _WARM_LOCK.release()
    threading.Thread(target=work, name='answer-warmup', daemon=True).start()
