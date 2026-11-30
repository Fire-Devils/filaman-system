import { api, request } from './api'
import type { SupportStatus, SyncResult, TicketDetail, TicketSummary, VersionInfo } from './support'
import type { ClientError } from './client-errors'

const base = '/support'
const enc = (id: string | number) => encodeURIComponent(String(id))

/** Thin wrappers over the support endpoints; the page receives them as one object so tests can replace it. */
export const supportApi = {
  status: () => api.get<SupportStatus>(`${base}/status`, { cache: 'no-store' }),
  tickets: () => api.get<{ items: TicketSummary[] }>(`${base}/tickets`, { cache: 'no-store' }),
  ticket: (id: string | number) => api.get<TicketDetail>(`${base}/tickets/${enc(id)}`, { cache: 'no-store' }),
  create: (form: FormData) => request<TicketDetail>(`${base}/tickets`, { method: 'POST', body: form }),
  reply: (id: string | number, form: FormData) => request<TicketDetail>(`${base}/tickets/${enc(id)}/messages`, { method: 'POST', body: form }),
  resend: (id: string | number) => api.post<TicketDetail>(`${base}/tickets/${enc(id)}/resend`),
  close: (id: string | number) => api.post<TicketDetail>(`${base}/tickets/${enc(id)}/close`),
  remove: (id: string | number) => api.delete<unknown>(`${base}/tickets/${enc(id)}`),
  removeMessage: (id: string | number, messageId: string | number) => api.delete<unknown>(`${base}/tickets/${enc(id)}/messages/${enc(messageId)}`),
  markRead: (id: string | number) => api.post<unknown>(`${base}/tickets/${enc(id)}/read`),
  sync: () => api.post<SyncResult>(`${base}/sync`),
  logPreview: (browserErrors: ClientError[]) => api.post<{ log: string; size: number }>(`${base}/log-preview`, { browser_errors: browserErrors }),
  resetConnection: () => api.post<unknown>(`${base}/reset-connection`),
  /** Existing version check (24 h cache on the server), the same one the sidebar uses. */
  versionCheck: () => api.get<VersionInfo>('/admin/system/version-check'),
}

export type SupportApi = typeof supportApi
