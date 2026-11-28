"""Shared model-channel backoff; probes are metered and never replay source data."""
import json
import threading
import time
from uuid import uuid4


class ProviderAvailability:
    def __init__(self, budget, options):
        self.budget = budget
        self.threshold = int(options.get('failure_threshold', 2))
        self.initial = float(options.get('initial_backoff_seconds', 30))
        self.maximum = float(options.get('max_backoff_seconds', 300))
        self.required = int(options.get('successful_probes_required', 2))
        if self.threshold < 1 or self.initial < 0 or self.maximum < self.initial or self.required < 1:
            raise ValueError('Invalid provider availability policy')
        self.condition = threading.Condition(threading.RLock())
        self.probing = set()
        with budget.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS service_circuits(service_key TEXT PRIMARY KEY,state_json TEXT NOT NULL)')

    def key(self, client):
        return str(client.base_url).rstrip('/') + '|' + client.model_id

    def state(self, key):
        with self.budget.connect() as c:
            row = c.execute('SELECT state_json FROM service_circuits WHERE service_key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else {'status': 'available', 'failures': 0, 'successful_probes': 0}

    def save(self, key, state):
        state = {**state, 'updated_at_epoch': time.time()}
        with self.budget.connect() as c:
            c.execute('INSERT INTO service_circuits VALUES(?,?) ON CONFLICT(service_key) DO UPDATE SET state_json=excluded.state_json',
                      (key, json.dumps(state)))
        self.budget.write('provider_health.json', {'service_key': key, **state})
        self.condition.notify_all()

    def failed(self, client, error):
        status = getattr(error, 'status_code', None)
        transport = type(error).__name__ in {'TimeoutError', 'ConnectionError', 'APITimeoutError',
            'APIConnectionError', 'ConnectTimeout', 'ReadTimeout', 'WriteTimeout', 'PoolTimeout',
            'ConnectError', 'ReadError', 'WriteError', 'RemoteProtocolError'}
        if not transport and status not in {408, 429, 500, 502, 503, 504}:
            return
        with self.condition:
            key = self.key(client)
            state = self.state(key)
            state.update(failures=state['failures'] + 1, last_error_type=type(error).__name__)
            if state['failures'] >= self.threshold:
                state.update(status='waiting_for_service', successful_probes=0,
                             next_probe_at_epoch=time.time() + self.initial,
                             backoff_seconds=self.initial)
            self.save(key, state)

    def succeeded(self, client):
        with self.condition:
            key = self.key(client)
            state = self.state(key)
            # A late in-flight response must not override an open circuit.
            if state['status'] == 'available' and state['failures']:
                state.update(failures=0)
                self.save(key, state)

    def before_call(self, client, original):
        key = self.key(client)
        while True:
            self.budget.check()
            with self.condition:
                state = self.state(key)
                if state['status'] == 'available':
                    return
                remaining = state.get('next_probe_at_epoch', 0) - time.time()
                if key in self.probing or remaining > 0:
                    self.condition.wait(timeout=min(1.0, max(.01, remaining)) if remaining > 0 else 1.0)
                    continue
                self.probing.add(key)
            saved_stage, saved_owner = self.budget.stage, self.budget.owner
            saved_recovery = getattr(self.budget._request_context, 'recovery', None)
            passed, error_type = False, None
            try:
                self.budget.stage, self.budget.owner = 'service_availability_probe', 'probe_' + uuid4().hex
                self.budget._request_context.recovery = None
                self.budget._request_context.availability_probe = True
                response = self.budget.invoke(client, original,
                    {'task_type': 'service_availability_probe', 'instruction': 'Return {"ok":true}.'},
                    system_prompt='Service availability check.', max_tokens=32, temperature=0,
                    timeout_seconds=30)
                value = json.loads(response.content) if isinstance(response.content, str) else response.content
                passed = response.finish_reason not in {'length', 'incomplete', 'max_tokens'} and value == {'ok': True}
            except Exception as exc:
                from evaluation.full_corpus_budget import CorpusBudgetStopped
                if isinstance(exc, CorpusBudgetStopped):
                    raise
                error_type = type(exc).__name__
            finally:
                self.budget.stage, self.budget.owner = saved_stage, saved_owner
                self.budget._request_context.recovery = saved_recovery
                self.budget._request_context.availability_probe = False
                with self.condition:
                    state = self.state(key)
                    if passed:
                        count = state.get('successful_probes', 0) + 1
                        state.update(successful_probes=count)
                        if count >= self.required:
                            state.update(status='available', failures=0, next_probe_at_epoch=0)
                        else:
                            state['next_probe_at_epoch'] = time.time() + min(2, self.initial)
                    else:
                        backoff = min(self.maximum, max(self.initial, state.get('backoff_seconds', self.initial) * 2))
                        state.update(status='waiting_for_service', successful_probes=0,
                            backoff_seconds=backoff, next_probe_at_epoch=time.time() + backoff,
                            last_probe_error_type=error_type or 'invalid_probe_response')
                    self.probing.remove(key)
                    self.save(key, state)
