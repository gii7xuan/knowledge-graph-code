const pendingGets = new Map();

export function api(path, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  if (method !== 'GET') {
    pendingGets.clear();
    return request(path, options).finally(() => pendingGets.clear());
  }
  if (Object.keys(options).length) return request(path, options);
  if (!pendingGets.has(path)) {
    const promise = request(path, options).finally(() => {
      if (pendingGets.get(path) === promise) pendingGets.delete(path);
    });
    pendingGets.set(path, promise);
  }
  return pendingGets.get(path);
}

async function request(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      ...(options.body && !(options.body instanceof FormData) ? { 'Content-Type': 'application/json' } : {}),
      ...options.headers
    }
  });
  let data;
  try { data = await response.json(); }
  catch {
    if (response.ok && response.status !== 204) {
      const error = new Error(`接口未返回有效 JSON，请检查后端服务或代理配置：${path.split('?')[0]}`);
      error.status = response.status;
      throw error;
    }
    data = {};
  }
  data ??= {};
  if (!response.ok) {
    const error = new Error(data.error || data.message || `请求失败 (${response.status})：${path.split('?')[0]}`);
    error.status = response.status;
    error.data = data;
    error.reasonCodes = data.reason_codes || [];
    throw error;
  }
  return data;
}

export function post(path, data) {
  return api(path, { method: 'POST', body: JSON.stringify(data) });
}

export function uploadFile(file) {
  const body = new FormData();
  body.append('file', file);
  return api('/api/books/upload', { method: 'POST', body });
}

export function previewBookImport(files) {
  const body = new FormData();
  for (const file of files) body.append('file', file);
  return api('/api/books/import-preview', { method: 'POST', body });
}

export function uploadBookImport(files, { title, order, joinMode }) {
  const body = new FormData();
  for (const file of files) body.append('file', file);
  body.append('merge', '1');
  body.append('title', title);
  body.append('order', JSON.stringify(order));
  body.append('join_mode', joinMode);
  return api('/api/books/upload', { method: 'POST', body });
}
