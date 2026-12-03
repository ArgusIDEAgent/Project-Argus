"""Request-local diagnostics and cancellation; never records question/source text."""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event
from time import perf_counter
from uuid import uuid4

_current = ContextVar('answer_run', default=None)


class AnswerCancelled(Exception):
    pass


class AnswerRun:
    def __init__(self, emit=None):
        self.id = uuid4().hex
        self.started = perf_counter()
        self.timings = {}
        self.model_metrics = {}
        self.cancelled = Event()
        self.emit = emit
        self.cache_allowed = True
        self.route = 'deterministic'
        self.model = None
        self.cache = 'not_used'

    def check(self):
        if self.cancelled.is_set():
            raise AnswerCancelled()

    def event(self, kind, **data):
        self.check()
        if self.emit:
            self.emit({'type': kind, **data})

    def diagnostics(self):
        return {'requestId': self.id, 'timingsMs': {**self.timings,
                'total': round((perf_counter()-self.started)*1000, 3)},
                'modelMetrics': self.model_metrics, 'model': self.model,
                'route': self.route, 'cache': self.cache}

    @contextmanager
    def scope(self):
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)


def current_run():
    return _current.get()


def checkpoint():
    run = current_run()
    if run:
        run.check()


@contextmanager
def timed(stage):
    start = perf_counter()
    try:
        yield
    finally:
        run = current_run()
        if run:
            run.timings[stage] = round(run.timings.get(stage, 0) + (perf_counter()-start)*1000, 3)


def model_metrics(payload):
    run = current_run()
    if run:
        run.model_metrics = {key: payload[key] for key in (
            'load_duration', 'total_duration', 'prompt_eval_count',
            'prompt_eval_duration', 'eval_count', 'eval_duration', 'done_reason')
            if isinstance(payload.get(key), (int, float, str))}


@contextmanager
def generation_slot(seconds):
    from query_system.local_model_policy import GENERATION_LOCK
    deadline = perf_counter() + seconds
    with timed('generation_queue'):
        while not GENERATION_LOCK.acquire(timeout=min(0.1, max(0, deadline-perf_counter()))):
            checkpoint()
            if perf_counter() >= deadline:
                raise TimeoutError('Local generation queue deadline')
    try:
        checkpoint()
        remaining = deadline-perf_counter()
        if remaining <= 0:
            raise TimeoutError('Local generation deadline')
        yield remaining
        checkpoint()
    finally:
        GENERATION_LOCK.release()
