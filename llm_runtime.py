"""Shared bounded scheduling, request limits and durable extraction checkpoints."""
from __future__ import annotations

import hashlib
import json
import os
import random
import ssl
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from uuid import uuid4


def atomic_write_json(path, payload, *, replace_attempts=8):
    """Publish JSON atomically, tolerating brief Windows reader/file-indexer locks."""
    if replace_attempts < 1:
        raise ValueError('replace_attempts must be positive')
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(replace_attempts):
            try:
                os.replace(temporary, target)
                return
            except PermissionError:
                if attempt + 1 == replace_attempts:
                    raise
                time.sleep(min(0.05 * 2 ** attempt, 1.0))
    finally:
        temporary.unlink(missing_ok=True)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def boolean(value):
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
        raise ValueError("expected a boolean")
    return text in {"true", "1", "yes", "on"}


def performance_options(values=None, *, prefix="EXTRACTION", environ=None):
    values = values or {}
    env = os.environ if environ is None else environ
    result = {}
    for key, variable, default in (
        ("max_workers", prefix + "_MAX_WORKERS", 8),
        ("rpm_limit", "KG_LLM_RPM_LIMIT", 0),
        ("tpm_limit", "KG_LLM_TPM_LIMIT", 0),
    ):
        raw = values.get(key, values.get(prefix.lower() + "_max_workers") if key == "max_workers" else None)
        result[key] = int(env.get(variable, default) if raw is None else raw)
        if result[key] < (1 if key == "max_workers" else 0):
            raise ValueError(f"{key} is out of range")
    result["resume_from_checkpoint"] = boolean(values.get(
        "resume_from_checkpoint", env.get("KG_RESUME_FROM_CHECKPOINT", "true")))
    return result


def error_chain(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or error.__context__


class ModelServiceError(RuntimeError):
    abort_source_dispatch = True

    def __init__(self, reason_code, message, http_status=None):
        super().__init__(message)
        self.failure = {'reason_code': reason_code, 'message': message, 'http_status': http_status}


def model_service_error(error):
    if any(isinstance(cause, ssl.SSLCertVerificationError) for cause in error_chain(error)):
        return ModelServiceError('MODEL_TLS_CERTIFICATE', '模型服务的 TLS 证书校验失败。请选择证书有效的服务地址，或配置已核验的证书。')
    status = getattr(error, 'status_code', None)
    failures = {
        401: ('MODEL_AUTHENTICATION', '模型鉴权失败。请检查所选模型的 API Key。'),
        402: ('MODEL_INSUFFICIENT_BALANCE', '模型账户余额不足。请处理余额或选择其他模型。'),
        403: ('MODEL_ACCESS_DENIED', '所选账户没有调用该模型的权限。请检查权限或选择其他模型。'),
    }
    if status in failures:
        reason, message = failures[status]
        return ModelServiceError(reason, message, status)
    return None


def retryable_error(error):
    status = getattr(error, "status_code", None)
    if status is not None:
        return status == 429 or 500 <= status <= 599
    name = type(error).__name__.lower()
    text = str(error).lower()
    return (isinstance(error, (TimeoutError, ConnectionError))
            or name in {'remoteprotocolerror', 'apiconnectionerror', 'readerror', 'writeerror'}
            or "timeout" in name or "connection" in name
            or any(marker in text for marker in ("timed out", "timeout", "429", "502", "503", "504",
                'incomplete chunked read', 'peer closed connection')))


def retry_delay(attempt):
    return min(30.0, 2 ** max(0, attempt - 1)) + random.uniform(0, 0.5)


class CallBudget:
    def __init__(self, limit):
        self.limit = int(limit)
        if self.limit < 0:
            raise ValueError("max_model_calls cannot be negative")
        self.used = 0
        self.lock = threading.Lock()

    def reserve(self):
        with self.lock:
            if self.used >= self.limit:
                return False
            self.used += 1
            return True

    def refund(self):
        with self.lock:
            self.used -= 1


class RequestGate:
    """Cap in-flight calls, space RPM starts and bound estimated TPM in 60s."""
    def __init__(self, max_workers=8, rpm_limit=0, tpm_limit=0):
        if max_workers < 1 or rpm_limit < 0 or tpm_limit < 0:
            raise ValueError("invalid request limits")
        self.slots = threading.BoundedSemaphore(max_workers)
        self.rpm_limit, self.tpm_limit = rpm_limit, tpm_limit
        self.lock = threading.Lock()
        self.next_start = 0.0
        self.tokens = deque()
        self.calls = 0
        self.usage_tokens = 0

    def _wait_for_rate(self, tokens):
        if self.tpm_limit and tokens > self.tpm_limit:
            raise ValueError("estimated request tokens exceed tpm_limit")
        while True:
            with self.lock:
                now = time.monotonic()
                while self.tokens and self.tokens[0][0] <= now - 60:
                    self.tokens.popleft()
                delay = max(0, self.next_start - now) if self.rpm_limit else 0
                if self.tpm_limit and sum(n for _, n in self.tokens) + tokens > self.tpm_limit:
                    delay = max(delay, self.tokens[0][0] + 60 - now)
                if delay <= 0:
                    if self.rpm_limit:
                        self.next_start = now + 60.0 / self.rpm_limit
                    if self.tpm_limit:
                        self.tokens.append((now, tokens))
                    return
            time.sleep(min(delay, 1.0))

    def call(self, function, **kwargs):
        # Conservative estimate: one token per character plus the output budget.
        tokens = len(json.dumps(kwargs.get("messages", kwargs.get("input", [])), ensure_ascii=False)) + int(kwargs.get("max_tokens", 0))
        with self.slots:
            self._wait_for_rate(tokens)
            with self.lock:
                self.calls += 1
            response = function(**kwargs)
            usage = getattr(response, "usage", None)
            with self.lock:
                total = getattr(usage, "total_tokens", 0)
                self.usage_tokens += total if isinstance(total, int) else 0
            return response


class JsonCheckpoint:
    """One atomically replaced, content-bound record per scope/chunk."""
    def __init__(self, directory, resume=True):
        self.directory = Path(directory)
        self.resume = resume
        self.directory.mkdir(parents=True, exist_ok=True)

    def get(self, key):
        if not self.resume:
            return None
        try:
            record = json.loads((self.directory / (key + ".json")).read_text(encoding="utf-8"))
            if record["key"] == key and record["payload_hash"] == fingerprint(record["payload"]):
                return record["payload"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def put(self, key, payload):
        target = self.directory / (key + ".json")
        temporary = target.with_suffix("." + uuid4().hex + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump({"key": key, "payload_hash": fingerprint(payload), "payload": payload}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def bounded_results(function, items, max_workers=8):
    """Yield (input ordinal, result) as ready, with at most N queued tasks."""
    iterator = iter(enumerate(items))
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="kg-extract") as pool:
        pending = {}
        for _ in range(max_workers):
            item = next(iterator, None)
            if item is not None:
                ordinal, value = item
                pending[pool.submit(function, value)] = ordinal
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                ordinal = pending.pop(future)
                yield ordinal, future.result()
                item = next(iterator, None)
                if item is not None:
                    ordinal, value = item
                    pending[pool.submit(function, value)] = ordinal


class SplitPool:
    """Nonblocking submission: recursive work runs inline when no slot is free.

    Every submitted job owns a slot until it returns, so workers never queue
    descendants behind a pool full of waiting parents.
    """
    def __init__(self, max_workers):
        self.pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="kg-split")
        self.slots = threading.BoundedSemaphore(max_workers)

    def map(self, function, items):
        jobs = []
        def run(value):
            try:
                return function(value)
            finally:
                self.slots.release()
        for item in items:
            if self.slots.acquire(blocking=False):
                jobs.append((True, self.pool.submit(run, item)))
            else:
                jobs.append((False, function(item)))
        return [value.result() if future else value for future, value in jobs]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.pool.shutdown(wait=True, cancel_futures=True)
