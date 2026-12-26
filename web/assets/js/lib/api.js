// Authenticated API client shared by chat, inspector and dashboard.

export function createApiClient({ getAuth, onUnauthorized } = {}) {
  async function apiFetch(url, opts = {}) {
    const o = { ...opts };
    const headers = new Headers(o.headers || {});
    const auth = getAuth ? getAuth() : null;
    if (auth?.user_id) headers.set('X-User-Id', auth.user_id);
    if (auth?.token) headers.set('Authorization', `Bearer ${auth.token}`);
    o.headers = headers;
    const resp = await fetch(url, o);
    if (resp.status === 401 && onUnauthorized) onUnauthorized(resp);
    return resp;
  }

  async function jget(url, opts = {}) {
    const r = await apiFetch(url, { cache: 'no-store', ...opts });
    if (!r.ok) throw new Error(`${url} · HTTP ${r.status}`);
    return r.json();
  }

  async function jpost(url, body = {}, opts = {}) {
    const r = await apiFetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
      body: JSON.stringify(body),
      ...opts,
    });
    const text = await r.text().catch(() => '');
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { /* non-json */ }
    if (!r.ok) {
      const detail = data?.detail || data?.error || text;
      const err = new Error(`${detail || 'HTTP ' + r.status}`);
      err.status = r.status;
      throw err;
    }
    return data;
  }

  return { apiFetch, jget, jpost };
}
