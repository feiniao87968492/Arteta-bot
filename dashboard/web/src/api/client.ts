import type { ApiResponse } from './types';

const TOKEN_KEY = 'arteta_dashboard_token';
const DASHBOARD_UNAUTHORIZED_EVENT = 'arteta-dashboard-unauthorized';

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) || '';
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token);
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY);
  window.dispatchEvent(new Event(DASHBOARD_UNAUTHORIZED_EVENT));
}

export function subscribeToUnauthorized(handler: () => void): () => void {
  window.addEventListener(DASHBOARD_UNAUTHORIZED_EVENT, handler);
  return () => window.removeEventListener(DASHBOARD_UNAUTHORIZED_EVENT, handler);
}

async function readApiResponse<T>(response: Response): Promise<T> {
  if (response.status === 401) {
    clearToken();
    throw new ApiError(401, 'UNAUTHORIZED');
  }
  let body: ApiResponse<T>;
  try {
    body = (await response.json()) as ApiResponse<T>;
  } catch (error) {
    if (!response.ok) throw new ApiError(response.status, 'HTTP ' + response.status);
    throw error;
  }
  if (!response.ok) throw new ApiError(response.status, body.error?.message || 'HTTP ' + response.status);
  if (!body.ok) {
    throw new ApiError(response.status, body.error?.message || 'API error');
  }
  return body.data as T;
}

export async function apiGet<T>(path: string, headers: Record<string, string> = {}): Promise<T> {
  const response = await fetch(path, {
    headers: { Authorization: `Bearer ${getToken()}`, ...headers }
  });
  return readApiResponse<T>(response);
}

export async function apiGetWithHeaders<T>(path: string, headers: Record<string, string> = {}): Promise<{ data: T; headers: Headers }> {
  const response = await fetch(path, {
    headers: { Authorization: `Bearer ${getToken()}`, ...headers }
  });
  return { data: await readApiResponse<T>(response), headers: response.headers };
}

export async function apiPost<T>(path: string, payload: unknown, headers: Record<string, string> = {}): Promise<T> {
  const response = await fetch(path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${getToken()}`,
      ...headers
    },
    body: JSON.stringify(payload)
  });
  return readApiResponse<T>(response);
}

export async function apiPut<T>(path: string, payload: unknown, headers: Record<string, string> = {}): Promise<T> {
  const response = await fetch(path, {
    method: 'PUT',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${getToken()}`,
      ...headers
    },
    body: JSON.stringify(payload)
  });
  return readApiResponse<T>(response);
}

export async function apiDelete<T>(path: string, payload?: unknown, headers: Record<string, string> = {}): Promise<T> {
  const response = await fetch(path, {
    method: 'DELETE',
    headers: {
      ...(payload === undefined ? {} : { 'Content-Type': 'application/json' }),
      Authorization: `Bearer ${getToken()}`,
      ...headers
    },
    body: payload === undefined ? undefined : JSON.stringify(payload)
  });
  return readApiResponse<T>(response);
}
