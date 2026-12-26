import test from 'node:test';
import assert from 'node:assert/strict';
import { auditProgressLabel, duration, percent, extractionMetrics, queryString } from '../src/workbench.js';
import { api, post, uploadFile, previewBookImport, uploadBookImport } from '../src/api.js';

test('progress and ETA handle zero throughput, real zero ETA and finished jobs', () => {
  assert.equal(percent(8, 0), 0);
  assert.equal(percent(12, 10), 100);
  assert.equal(extractionMetrics({}, 0).eta, null);
  const progress = extractionMetrics({ progress: { chunks_done: 20, chunks_total: 100 } }, 120);
  assert.equal(progress.rate, 10);
  assert.equal(progress.eta, 480);
  assert.equal(extractionMetrics({ eta_sec: 0, progress: { chunks_done: 10, chunks_total: 10 } }, 60).eta, 0);
  const experiment = extractionMetrics({ running: true, progress: { completed_chunks: 20, total_chunks: 80, candidate_count: 120 } }, 90);
  assert.equal(experiment.percent, 25);
  assert.equal(experiment.avg_triplets_per_chunk, '6.0');
  assert.equal(duration(null), '—');
  assert.equal(duration(3661), '01:01:01');
});

test('audit progress identifies revision and recheck inside the running batch', () => {
  assert.equal(auditProgressLabel({ status: 'running', progress: { phase: 'auto_revision' } }), '正在自动修订候选');
  const progress = { phase: 'candidate_review', auto_revised_requeued: 2 };
  assert.equal(auditProgressLabel({ status: 'running', progress }), '正在复审修订版本');
  assert.equal(auditProgressLabel({ status: 'completed', progress }), '已完成');
});

test('book import sends all parts with the reviewed title and order as one request', async () => {
  const originalFetch = globalThis.fetch;
  const files = [new File(['second'], 'part2.md'), new File(['first'], 'part1.md')];
  const requests = [];
  try {
    globalThis.fetch = async (path, options) => {
      requests.push({ path, body: options.body, headers: options.headers });
      return new Response(JSON.stringify(path.endsWith('preview') ? { title: 'Book', files: [] } : { books: [{ title: 'Book' }] }), { status: 200 });
    };
    await previewBookImport(files);
    await uploadBookImport(files, { title: 'Reviewed Book', order: ['hash1', 'hash2'], joinMode: 'paragraph' });
    assert.equal(requests[0].path, '/api/books/import-preview');
    assert.deepEqual(requests[0].body.getAll('file').map(file => file.name), ['part2.md', 'part1.md']);
    assert.equal(requests[1].body.get('merge'), '1');
    assert.equal(requests[1].body.get('title'), 'Reviewed Book');
    assert.deepEqual(JSON.parse(requests[1].body.get('order')), ['hash1', 'hash2']);
    assert.equal(requests[1].body.get('join_mode'), 'paragraph');
    assert.equal(requests[1].headers['Content-Type'], undefined);
  } finally { globalThis.fetch = originalFetch; }
});

test('filters preserve Unicode book IDs and omit absent selections', () => {
  const query = new URLSearchParams(queryString({ book_id: '网络 / 第二章', run_id: '', page: 2, optional: null }));
  assert.equal(query.get('book_id'), '网络 / 第二章');
  assert.equal(query.has('run_id'), false);
  assert.equal(query.get('page'), '2');
});

test('concurrent GET consumers share a request and a failed GET can be retried', async () => {
  const originalFetch = globalThis.fetch;
  try {
    let resolveFetch, calls = 0;
    globalThis.fetch = () => { calls++; return new Promise(resolve => { resolveFetch = resolve; }); };
    const one = api('/performance/counts'), two = api('/performance/counts');
    assert.equal(calls, 1);
    resolveFetch(new Response(JSON.stringify({ pending: 2 })));
    assert.deepEqual(await one, await two);
    globalThis.fetch = async () => { calls++; return new Response('{}', { status: 500 }); };
    await assert.rejects(api('/performance/counts'));
    globalThis.fetch = async () => { calls++; return new Response(JSON.stringify({ pending: 3 })); };
    assert.equal((await api('/performance/counts')).pending, 3);
    assert.equal(calls, 3);
  } finally { globalThis.fetch = originalFetch; }
});

test('decisions are never deduplicated and refreshes do not reuse a pre-decision request', async () => {
  const originalFetch = globalThis.fetch;
  try {
    const gets = []; let posts = 0;
    globalThis.fetch = (path, options) => {
      if (options.method === 'POST') { posts++; return Promise.resolve(new Response('{}')); }
      return new Promise(resolve => gets.push(resolve));
    };
    const old = api('/performance/refresh');
    await Promise.all([post('/performance/decision', { id: 1 }), post('/performance/decision', { id: 2 })]);
    const fresh = api('/performance/refresh');
    assert.equal(posts, 2);
    assert.equal(gets.length, 2);
    gets[0](new Response(JSON.stringify({ pending: 2 })));
    gets[1](new Response(JSON.stringify({ pending: 0 })));
    assert.equal((await old).pending, 2);
    assert.equal((await fresh).pending, 0);
  } finally { globalThis.fetch = originalFetch; }
});

test('multipart upload leaves the browser to supply the boundary and retains errors', async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async (path, options) => {
      assert.equal(path, '/api/books/upload');
      assert.equal(options.headers['Content-Type'], undefined);
      assert.equal(options.body.get('file').name, 'chapter.md');
      return new Response(JSON.stringify({ book: { book_id: 'chapter' } }), { status: 201 });
    };
    assert.equal((await uploadFile(new File(['# 内容'], 'chapter.md'))).book.book_id, 'chapter');
    globalThis.fetch = async () => new Response(JSON.stringify({ error: '同名文件冲突', reason_codes: ['CONFLICT'] }), { status: 409 });
    await assert.rejects(api('/api/books'), e => e.status === 409 && e.reasonCodes[0] === 'CONFLICT' && e.message === '同名文件冲突');
  } finally { globalThis.fetch = originalFetch; }
});
