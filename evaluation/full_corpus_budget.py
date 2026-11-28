"""One durable provider account across corpus building, extraction and both agents."""
from contextlib import contextmanager
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4

from review_agent.llm_clients import LLMResponse, OpenAICompatibleClient


class CorpusBudgetStopped(RuntimeError):
    abort_source_dispatch = True


class OwnerNeedsHuman(RuntimeError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode('utf-8')).hexdigest()


def atomic_json(path, value, *, attempts=8, backoff_seconds=.05):
    """Preserve JSON bytes and retry Windows readers' transient delete-share locks."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('w', encoding='utf-8') as stream:
            stream.write(json.dumps(value, ensure_ascii=False, indent=2, default=str) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(max(1, attempts)):
            try:
                temporary.replace(path)
                return path
            except PermissionError:
                if attempt + 1 >= max(1, attempts):
                    raise
                time.sleep(min(.5, max(0, backoff_seconds) * 2 ** attempt))
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


class CorpusBudget:
    def __init__(self, directory, *, request_limit, token_limit, allowed_destinations):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.database = self.directory / 'provider_account.sqlite3'
        self.lock = threading.RLock()
        self._request_context = threading.local()
        self.request_limit, self.token_limit = int(request_limit), int(token_limit)
        self.allowed = tuple(str(u).rstrip('/') for u in allowed_destinations)
        self.stage, self.owner = 'preflight', 'preflight'
        self.availability = None
        if self.request_limit < 1 or self.token_limit < 1 or not self.allowed:
            raise ValueError('Positive explicit global limits and destinations required')
        with self.connect() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, stage TEXT, owner TEXT,
                model TEXT, destination TEXT, state TEXT, reserved_tokens INTEGER,
                input_tokens INTEGER, output_tokens INTEGER, started REAL, finished REAL,
                request_file TEXT, response_file TEXT, error_type TEXT, http_status INTEGER);
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY,value TEXT);''')
            c.execute('CREATE INDEX IF NOT EXISTS requests_state_owner ON requests(state,owner)')
            c.executescript('''CREATE TABLE IF NOT EXISTS request_recovery_grants (
                grant_id TEXT PRIMARY KEY,request_ids_json TEXT NOT NULL,authorization TEXT NOT NULL,created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS request_recoveries (
                original_request_id TEXT PRIMARY KEY,grant_id TEXT NOT NULL,replacement_request_id TEXT NOT NULL UNIQUE);''')
            settings = {'request_limit': self.request_limit, 'token_limit': self.token_limit, 'destinations': self.allowed}
            saved = c.execute("SELECT value FROM settings WHERE key='limits'").fetchone()
            encoded = json.dumps(settings, sort_keys=True)
            if saved and saved[0] != encoded:
                raise ValueError('Cannot change frozen provider limits on resume')
            c.execute("INSERT OR IGNORE INTO settings VALUES('limits',?)", (encoded,))
            # A dead process cannot establish server completion. Never redispatch.
            c.execute("UPDATE requests SET state='unknown',error_type='process_interrupted' WHERE state='running'")

    @property
    def stage(self):
        return getattr(self._request_context, 'stage', 'preflight')

    @stage.setter
    def stage(self, value):
        self._request_context.stage = value

    @property
    def owner(self):
        return getattr(self._request_context, 'owner', 'preflight')

    @owner.setter
    def owner(self, value):
        self._request_context.owner = value

    @contextmanager
    def request_scope(self, stage, owner):
        """Bind one Agent's calls inside the actual provider worker thread."""
        saved=self.stage,self.owner,getattr(self._request_context,'explicit_owner',None)
        self.stage,self.owner=stage,owner
        self._request_context.explicit_owner=owner
        try:yield
        finally:
            self.stage,self.owner=saved[:2]
            self._request_context.explicit_owner=saved[2]

    @contextmanager
    def connect(self):
        c = sqlite3.connect(self.database, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def write(self, name, value):
        return atomic_json(self.directory / name, value)

    def snapshot(self):
        with self.lock, self.connect() as c:
            totals = c.execute('''SELECT COUNT(*) AS requests,
                COALESCE(SUM(COALESCE(input_tokens,0)+COALESCE(output_tokens,0)),0) AS known,
                COALESCE(SUM(CASE WHEN state IN ('unknown','running','completed_usage_unknown','failed_known')
                    AND (input_tokens IS NULL OR output_tokens IS NULL)
                    THEN MAX(0,reserved_tokens-COALESCE(input_tokens,0)-COALESCE(output_tokens,0)) ELSE 0 END),0) AS held,
                COALESCE(SUM(state='unknown' OR http_status IN (408,504)),0) AS unknown_results,
                COALESCE(SUM(input_tokens IS NULL OR output_tokens IS NULL),0) AS unknown_usage,
                COALESCE(SUM(state='running'),0) AS running FROM requests''').fetchone()
            uncertain = c.execute("SELECT owner,request_file FROM requests WHERE state='unknown' OR http_status IN (408,504)").fetchall()
            quarantined = {r['owner'] for r in uncertain}
            # Older worker-thread planners lacked an explicit scope. Recover
            # the owner from their immutable input without rewriting a request
            # fingerprint or releasing an unresolved provider request.
            for row in uncertain:
                if row['owner']!='preflight':continue
                payload=json.loads(Path(row['request_file']).read_text(encoding='utf-8')).get('payload') or {}
                identity=payload.get('identity') or {}
                if isinstance(identity,dict) and identity.get('candidate_id'):quarantined.add(identity['candidate_id'])
            stop = c.execute("SELECT value FROM settings WHERE key='stop'").fetchone()
        return {'provider_requests': totals['requests'], 'known_total_tokens': totals['known'], 'held_token_reservations': totals['held'],
                'unknown_result_requests': totals['unknown_results'],
                'unknown_usage_requests': totals['unknown_usage'], 'running_requests': totals['running'],
                'quarantined_owners': sorted(quarantined),
                'stop_reason': stop[0] if stop else None, 'request_limit': self.request_limit, 'token_limit': self.token_limit}

    def stop(self, reason):
        with self.lock, self.connect() as c:
            c.execute("INSERT OR IGNORE INTO settings VALUES('stop',?)", (reason,))

    def check(self):
        if (self.directory / 'STOP').exists():
            self.stop('operator_stop_file')
        state = self.snapshot()
        if state['stop_reason']:
            raise CorpusBudgetStopped(state['stop_reason'])
        return state

    def configure_availability(self, options):
        from evaluation.provider_availability import ProviderAvailability
        self.availability = ProviderAvailability(self, options)

    def authorize_explicit_recovery(self, grant_id, request_ids, *, authorization):
        """Call only after an explicit user instruction authorizes uncertain replays."""
        if not authorization.strip() or not request_ids:
            raise ValueError('Explicit authorization and exact original request IDs required')
        identities = sorted(set(request_ids))
        with self.lock, self.connect() as c:
            for identity in identities:
                row = c.execute('SELECT state FROM requests WHERE id=?', (identity,)).fetchone()
                if row is None or row['state'] != 'unknown':
                    raise ValueError('Recovery grant must name retained unknown requests only')
            previous = c.execute('SELECT request_ids_json,authorization FROM request_recovery_grants WHERE grant_id=?', (grant_id,)).fetchone()
            values = (json.dumps(identities), authorization)
            if previous and tuple(previous) != values:
                raise ValueError('Cannot widen an existing recovery grant')
            c.execute('INSERT OR IGNORE INTO request_recovery_grants VALUES(?,?,?,?)', (grant_id, *values, time.time()))

    @contextmanager
    def explicit_recovery(self, original_request_id, grant_id):
        with self.connect() as c:
            grant = c.execute('SELECT request_ids_json FROM request_recovery_grants WHERE grant_id=?', (grant_id,)).fetchone()
            prior = c.execute('SELECT * FROM requests WHERE id=?', (original_request_id,)).fetchone()
        if not grant or not prior or original_request_id not in json.loads(grant['request_ids_json']):
            raise ValueError('No matching explicit recovery authorization')
        if getattr(self._request_context, 'recovery', None):
            raise ValueError('Nested recovery context is not allowed')
        saved = self.stage, self.owner
        self.stage, self.owner = prior['stage'], prior['owner']
        self._request_context.recovery = {'original_request_id': original_request_id, 'grant_id': grant_id,
                                         'original_fingerprint': prior['fingerprint']}
        try:
            yield
        finally:
            self.stage, self.owner = saved
            self._request_context.recovery = None

    def invoke(self, client, original, payload, *, system_prompt='', **kwargs):
        destination = str(client.base_url).rstrip('/')
        if destination not in self.allowed:
            raise CorpusBudgetStopped('unapproved_provider_destination')
        candidate = payload.get('candidate') if isinstance(payload.get('candidate'), dict) else {}
        explicit_owner=None if getattr(self._request_context,'availability_probe',False) else getattr(self._request_context,'explicit_owner',None)
        owner = (explicit_owner or payload.get('candidate_id') or candidate.get('candidate_id')
                 or payload.get('task_id') or self.owner)
        stage = self.stage
        options = {k: v for k, v in kwargs.items() if not callable(v)}
        request = {'model': client.model_id, 'destination': destination, 'stage': stage, 'owner': owner,
                   'system_prompt': system_prompt, 'payload': payload, 'options': options}
        fingerprint = digest(request)
        recovery = getattr(self._request_context, 'recovery', None)
        if recovery:
            if fingerprint != recovery['original_fingerprint']:
                raise ValueError('Explicit recovery must preserve the original model, payload, prompt, stage and options')
            request['explicit_recovery'] = {k: recovery[k] for k in ['original_request_id', 'grant_id']}
            fingerprint = digest(request)
        is_probe = getattr(self._request_context, 'availability_probe', False)
        if self.availability is not None and not is_probe:
            # Check historical requests before any probe or new dispatch.
            with self.lock, self.connect() as c:
                prior = c.execute('SELECT * FROM requests WHERE fingerprint=?', (fingerprint,)).fetchone()
                if prior and prior['state'] in {'completed', 'completed_usage_unknown'}:
                    value = json.loads(Path(prior['response_file']).read_text(encoding='utf-8'))
                    return replace(LLMResponse(**value), cached=True)
                if prior:
                    raise OwnerNeedsHuman('Prior request retained; automatic resend forbidden')
            self.availability.before_call(client, original)
        with self.lock:
            state = self.check()
            with self.connect() as c:
                prior = c.execute('SELECT * FROM requests WHERE fingerprint=?', (fingerprint,)).fetchone()
                if prior:
                    if prior['state'] in {'completed', 'completed_usage_unknown'}:
                        value = json.loads(Path(prior['response_file']).read_text(encoding='utf-8'))
                        return replace(LLMResponse(**value), cached=True)
                    raise OwnerNeedsHuman('Prior request retained; automatic resend forbidden')
                if owner in state['quarantined_owners'] and not recovery:
                    raise OwnerNeedsHuman('Owner has an unknown provider result')
                if recovery and c.execute('SELECT 1 FROM request_recoveries WHERE original_request_id=?',
                                         (recovery['original_request_id'],)).fetchone():
                    raise OwnerNeedsHuman('An explicit replacement attempt already exists; another replay requires reconciliation')
                # UTF-8 bytes plus output allowance is a conservative reservation,
                # not a claim that this is the actual tokenizer count.
                reserved = len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) + len(system_prompt.encode('utf-8')) + int(kwargs.get('max_tokens', 8192)) + 4096
                if state['provider_requests'] >= self.request_limit:
                    self.stop('global_request_limit')
                    raise CorpusBudgetStopped('global_request_limit')
                if state['known_total_tokens'] + state['held_token_reservations'] + reserved > self.token_limit:
                    self.stop('global_token_or_reservation_limit')
                    raise CorpusBudgetStopped('global_token_or_reservation_limit')
                identity = 'request_' + uuid4().hex
                request_file = self.write(identity + '.request.json', request)
                c.execute('INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,NULL,NULL,?,NULL,?,NULL,NULL,NULL)',
                          (identity, fingerprint, stage, owner, client.model_id, destination, 'running', reserved, time.time(), str(request_file)))
                if recovery:
                    c.execute('INSERT INTO request_recoveries VALUES(?,?,?)',
                              (recovery['original_request_id'], recovery['grant_id'], identity))
        try:
            response = original(client, payload, system_prompt=system_prompt, **kwargs)
        except BaseException as exc:
            from review_agent.transport_diagnostics import exception_metadata
            metadata = exception_metadata(exc)
            names = [entry.get('event', '') for entry in (metadata.get('transport_metrics') or {}).get('trace', [])]
            sent = any('.send_request_headers.' in name or '.send_request_body.' in name for name in names)
            not_sent = bool(names) and not sent and any(name in {'connection.connect_tcp.failed', 'connection.start_tls.failed'} for name in names)
            self.write(identity + '.error.json', {'request_id': identity, 'error_type': type(exc).__name__,
                'delivery_proof': 'not_sent_before_headers' if not_sent else 'not_established', **metadata})
            partial = getattr(exc, 'llm_response', None)
            status = getattr(exc, 'status_code', None)
            state_name = 'unknown' if status is None or status in {408,504} else 'failed_known'
            path = self.write(identity + '.partial.json', asdict(partial)) if isinstance(partial, LLMResponse) else None
            with self.lock, self.connect() as c:
                c.execute('UPDATE requests SET state=?,input_tokens=?,output_tokens=?,finished=?,response_file=?,error_type=?,http_status=? WHERE id=?',
                          (state_name, getattr(partial, 'input_tokens', None), getattr(partial, 'output_tokens', None), time.time(),
                           str(path) if path else None, type(exc).__name__, status, identity))
            if status in {401, 402, 403}:
                self.stop('model_account_unavailable')
            if self.availability is not None and not is_probe:
                self.availability.failed(client, exc)
            raise
        path = self.write(identity + '.response.json', asdict(response))
        state_name = 'completed' if response.input_tokens is not None and response.output_tokens is not None else 'completed_usage_unknown'
        with self.lock, self.connect() as c:
            c.execute('UPDATE requests SET state=?,input_tokens=?,output_tokens=?,finished=?,response_file=? WHERE id=?',
                      (state_name, response.input_tokens, response.output_tokens, time.time(), str(path), identity))
        if self.availability is not None and not is_probe:
            self.availability.succeeded(client)
        return response

    @contextmanager
    def installed(self):
        original = OpenAICompatibleClient.complete_json
        budget = self
        def guarded(client, payload, *, system_prompt='', **kwargs):
            return budget.invoke(client, original, payload, system_prompt=system_prompt, **kwargs)
        OpenAICompatibleClient.complete_json = guarded
        try:
            yield self
        finally:
            OpenAICompatibleClient.complete_json = original
