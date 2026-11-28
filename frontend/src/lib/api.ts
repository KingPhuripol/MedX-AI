import type { components, paths } from './schema';

export type Schema<K extends keyof components['schemas']> = components['schemas'][K];
export type Timeline = paths['/patients/{patient_id}/timeline']['get']['responses'][200]['content']['application/json'];
export type Language = 'th' | 'en';
export type Translate = (en: string, th: string) => string;

export class ApiError extends Error {
  constructor(public status: number, public code: string, detail: string) {
    super(detail);
    this.name = 'ApiError';
  }
}

async function request(path: string, options: RequestInit = {}) {
  let response: Response;
  try {
    response = await fetch(path, { ...options, cache: 'no-store', credentials: 'same-origin' });
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    throw new ApiError(0, 'network_error', 'Unable to connect. Check your connection and try again.');
  }
  if (!response.ok) {
    const problem = await response.json().catch(() => ({})) as { code?: string; detail?: unknown };
    if (response.status === 401 && path.startsWith('/api/medx/')) window.dispatchEvent(new Event('medx-session-expired'));
    throw new ApiError(response.status, problem.code || 'request_failed', typeof problem.detail === 'string'
      ? problem.detail : response.status === 422 ? 'Check the values in the form.' : `The request failed (${response.status}).`);
  }
  return response;
}

function mutation(body: unknown): RequestInit {
  return body instanceof FormData ? { method: 'POST', body } : {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
  };
}

export const api = {
  async get<T>(path: string, signal?: AbortSignal): Promise<T> {
    return (await request(`/api/medx${path}`, { signal })).json();
  },
  async post<T>(path: string, body: unknown): Promise<T> {
    return (await request(`/api/medx${path}`, mutation(body))).json();
  },
  async blob(path: string): Promise<Blob> {
    return (await request(`/api/medx${path}`)).blob();
  },
  async login(body: Schema<'LoginRequest'>): Promise<Schema<'User'>> {
    return (await request('/api/session', mutation(body))).json();
  },
  async currentUser(): Promise<Schema<'User'>> {
    return (await request('/api/session')).json();
  },
  async logout() {
    await request('/api/session', { method: 'DELETE' });
  },
};

export function errorMessage(error: unknown, t: Translate) {
  if (!(error instanceof ApiError)) return t('Something went wrong. Try again.', 'เกิดข้อผิดพลาด โปรดลองใหม่');
  if (error.status === 401) return t('Sign in to continue.', 'กรุณาเข้าสู่ระบบ');
  if (error.status === 403) return t('This action is unavailable for your role or assignment.', 'บทบาทหรืองานที่ได้รับมอบหมายไม่อนุญาตให้ทำรายการนี้');
  if (error.status === 404) return t('This record is unavailable or processing.', 'ไม่พบข้อมูลหรือกำลังประมวลผล');
  if (error.status === 409 && ['stale_work_item', 'stale_checkpoint', 'stale_encounter', 'stale_pharmacy_review'].includes(error.code)) {
    return t('This visit changed. Review the refreshed case before trying again.', 'ข้อมูลเปลี่ยนแปลง โปรดตรวจสอบเคสล่าสุดก่อนลองใหม่');
  }
  if (error.code === 'stale_medication_evidence') return t('A newer assessment was saved. Load it before submitting.', 'มีการบันทึกการประเมินใหม่ โปรดโหลดข้อมูลล่าสุดก่อนบันทึก');
  if (error.status === 0 || error.status === 503) return t('The service could not be reached. Try again.', 'ไม่สามารถเชื่อมต่อบริการได้ โปรดลองใหม่');
  return error.message;
}

export const key = encodeURIComponent;

export function notifySessionChange() {
  if (typeof BroadcastChannel === 'undefined') return;
  const channel = new BroadcastChannel('medx-staff-session');
  channel.postMessage('changed');
  channel.close();
}
