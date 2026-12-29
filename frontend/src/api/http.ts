/**
 * 全局 HTTP 层 —— fetch 封装 + 会话头 + 错误归一
 * 迁移自旧 useApi()，行为保持：401 登出、FastAPI 422 detail 数组转中文提示。
 */
import { useAuthStore } from '../stores/auth';
import { useI18n } from '../composables/useI18n';

export class HttpError extends Error {
  status: number;
  constructor(message: string, status = 0) {
    super(message);
    this.name = 'HttpError';
    this.status = status;
  }
}

/** 把 FastAPI 的 detail（字符串或 422 数组）归一为可读文案（可注入 t 用于纯函数测试）。 */
export function normalizeDetail(data: any, status: number, t?: (key: string) => string): string {
  const tr = t || useI18n().t;
  const detail = data?.detail ?? data?.message;
  if (Array.isArray(detail)) {
    const colon = tr('common.punct.colon');
    const sep = tr('common.punct.semicolon');
    return detail
      .map((x: any) => `${(x.loc || []).slice(1).join('.') || tr('common.requestFailed')}${colon}${x.msg}`)
      .join(sep);
  }
  if (typeof detail === 'string' && detail) return detail;
  return `HTTP ${status}`;
}

export interface HttpRequestOptions extends RequestInit {
  /** Override the default 30s abort timeout (ms) for long-running admin operations. */
  timeoutMs?: number;
}

export async function http<T = any>(path: string, options: HttpRequestOptions = {}): Promise<T> {
  const auth = useAuthStore();
  let resp: Response;
  const { timeoutMs, ...fetchOptions } = options;
  const effectiveTimeout = typeof timeoutMs === 'number' && timeoutMs > 0 ? timeoutMs : 30000;
  const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
  const timer = ac ? setTimeout(() => ac.abort(), effectiveTimeout) : null;
  const signal =
    fetchOptions.signal && ac && typeof AbortSignal !== 'undefined' && typeof (AbortSignal as any).any === 'function'
      ? (AbortSignal as any).any([fetchOptions.signal, ac.signal])
      : (fetchOptions.signal ?? ac?.signal);
  try {
    resp = await fetch(path, {
      ...fetchOptions,
      signal,
      headers: {
        'Content-Type': 'application/json',
        'Accept-Language': useI18n().currentLocale.value,
        ...(auth.token ? { 'X-Astra-Session': auth.token } : {}),
        ...(fetchOptions.headers || {}),
      },
    });
  } catch (e: any) {
    if (fetchOptions.signal?.aborted) throw e;
    throw new HttpError(useI18n().t('common.networkRetry'), 0);
  } finally {
    if (timer) clearTimeout(timer);
  }

  let data: any = null;
  try {
    data = await resp.json();
  } catch {
    /* 空响应体 */
  }

  if (resp.status === 401 && auth.token) {
    auth.logout();
    throw new HttpError(useI18n().t('common.sessionExpired'), 401);
  }
  if (!resp.ok) {
    throw new HttpError(normalizeDetail(data, resp.status), resp.status);
  }
  return data as T;
}

export const get = <T = any>(path: string) => http<T>(path);
export const post = <T = any>(path: string, body?: unknown) =>
  http<T>(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) });
export const put = <T = any>(path: string, body?: unknown) =>
  http<T>(path, { method: 'PUT', body: body === undefined ? undefined : JSON.stringify(body) });
export const patch = <T = any>(path: string, body?: unknown) =>
  http<T>(path, { method: 'PATCH', body: body === undefined ? undefined : JSON.stringify(body) });
export const del = <T = any>(path: string) => http<T>(path, { method: 'DELETE' });

export async function streamGet(
  path: string,
  onEvent: (event: Record<string, any>) => void,
  signal?: AbortSignal,
  idleTimeoutMs = 120_000,
): Promise<void> {
  return _streamRequest(path, { method: 'GET' }, onEvent, signal, idleTimeoutMs);
}

export async function streamPost(
  path: string,
  body: unknown,
  onEvent: (event: Record<string, any>) => void,
  signal?: AbortSignal,
  idleTimeoutMs = 120_000,
): Promise<void> {
  return _streamRequest(
    path,
    { method: 'POST', body: JSON.stringify(body ?? {}) },
    onEvent,
    signal,
    idleTimeoutMs,
  );
}

async function _streamRequest(
  path: string,
  init: { method: 'GET' | 'POST'; body?: string },
  onEvent: (event: Record<string, any>) => void,
  signal?: AbortSignal,
  idleTimeoutMs = 120_000,
): Promise<void> {
  const auth = useAuthStore();
  let resp: Response;
  try {
    resp = await fetch(path, {
      method: init.method,
      signal,
      headers: {
        ...(init.body !== undefined ? { 'Content-Type': 'application/json' } : {}),
        Accept: 'text/event-stream',
        'Accept-Language': useI18n().currentLocale.value,
        ...(auth.token ? { 'X-Astra-Session': auth.token } : {}),
      },
      ...(init.body !== undefined ? { body: init.body } : {}),
    });
  } catch (e: any) {
    if (e?.name === 'AbortError') throw e;
    throw new HttpError(useI18n().t('common.networkRetry'), 0);
  }

  if (resp.status === 401 && auth.token) {
    auth.logout();
    throw new HttpError(useI18n().t('common.sessionExpired'), 401);
  }
  if (!resp.ok) {
    let data: any = null;
    try {
      data = await resp.json();
    } catch {
      /* ignore */
    }
    throw new HttpError(normalizeDetail(data, resp.status), resp.status);
  }

  if (!resp.body) {
    throw new HttpError(useI18n().t('common.networkRetry'), 0);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const dispatchFrame = (frame: string) => {
    const lines = frame.split('\n');
    const dataLines: string[] = [];
    for (const line of lines) {
      if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (!dataLines.length) return;
    const raw = dataLines.join('\n').trim();
    if (!raw) return;
    try {
      onEvent(JSON.parse(raw));
    } catch {
      /* ignore malformed SSE data frame */
    }
  };

  const readWithIdleTimeout = (): Promise<ReadableStreamReadResult<Uint8Array>> => {
    if (!(idleTimeoutMs > 0)) return reader.read();
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        reader.cancel('sse_idle_timeout').catch(() => {});
        reject(new HttpError(useI18n().t('common.networkRetry'), 408));
      }, idleTimeoutMs);
      reader.read().then(
        (res) => { clearTimeout(timer); resolve(res); },
        (err) => { clearTimeout(timer); reject(err); },
      );
    });
  };

  try {
    while (true) {
      const { done, value } = await readWithIdleTimeout();
      if (value) {
        buffer += decoder.decode(value, { stream: !done }).replace(/\r\n/g, '\n');
        let boundary = buffer.indexOf('\n\n');
        while (boundary !== -1) {
          const frame = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          dispatchFrame(frame);
          boundary = buffer.indexOf('\n\n');
        }
      }
      if (done) {
        buffer += decoder.decode().replace(/\r\n/g, '\n');
        if (buffer.trim()) {
          dispatchFrame(buffer);
        }
        break;
      }
    }
  } finally {
    try {
      reader.releaseLock();
    } catch {
      /* ignore */
    }
  }
}


