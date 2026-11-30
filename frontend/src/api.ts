import type {
  AccountResource,
  AccessCredential,
  AdminSettings,
  AdminSettingsUpdate,
  DashboardResource,
  DeletedMessageCollection,
  DeletedMessageResource,
  DomainResource,
  HydraCollection,
  HydraError,
  MessageResource,
  MessageSummary,
  MailboxMetadata,
  MxFailuresResource,
  SiteResource,
  SyncStatus,
  TokenResponse,
  UnlockResponse,
} from './types'

interface RequestOptions extends RequestInit {
  token?: string
  csrf?: string
}

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly detail?: HydraError,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { token, csrf, ...init } = options
  const headers: Record<string, string> = Object.fromEntries(new Headers(init.headers).entries())
  if (token) headers.Authorization = `Bearer ${token}`
  if (csrf) headers['X-CSRF-Token'] = csrf
  if (init.body && !(init.body instanceof FormData)) headers['Content-Type'] = 'application/json'

  const response = await fetch(path, { ...init, headers, credentials: 'same-origin' })
  if (response.status === 204) return undefined as T

  const isJson = response.headers.get('content-type')?.includes('json')
  const body: unknown = isJson ? await response.json() : await response.blob()
  if (!response.ok) {
    const error = body as Partial<HydraError> & { detail?: string }
    throw new ApiError(
      response.status,
      error['hydra:description'] ?? error.detail ?? response.statusText ?? 'Request failed',
      error['@type'] === 'hydra:Error' ? error as HydraError : undefined,
    )
  }
  return body as T
}

export async function streamMessages(token: string, onUpdate: () => void, signal: AbortSignal): Promise<void> {
  const response = await fetch('/messages/stream', {
    headers: { Authorization: `Bearer ${token}` },
    credentials: 'same-origin',
    signal,
  })
  if (!response.ok || !response.body) throw new ApiError(response.status, 'Stream failed')

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) return
    buffer += decoder.decode(value, { stream: true })
    const frames = buffer.split('\n\n')
    buffer = frames.pop() ?? ''
    for (const frame of frames) {
      if (frame.startsWith('event: update')) onUpdate()
    }
  }
}

const json = (body: unknown): Pick<RequestInit, 'body'> => ({ body: JSON.stringify(body) })
const ADMIN_HINT_STORAGE_KEY = 'tmail.adminHint'
const MAX_DOMAIN_PAGE_CONCURRENCY = 4

function setAdminHintStorage(): void {
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(ADMIN_HINT_STORAGE_KEY, '1')
  } catch {
    // Ignore storage errors in restricted contexts.
  }
}

function clearAdminHintStorage(): void {
  try {
    if (typeof localStorage !== 'undefined') localStorage.removeItem(ADMIN_HINT_STORAGE_KEY)
  } catch {
    // Ignore storage errors in restricted contexts.
  }
}

type DomainsFirstPageListener = (
  accessToken: string | undefined,
  collection: HydraCollection<DomainResource>,
) => void

const domainsFirstPageListeners = new Set<DomainsFirstPageListener>()

export function subscribeDomainsFirstPage(listener: DomainsFirstPageListener): () => void {
  domainsFirstPageListeners.add(listener)
  return () => {
    domainsFirstPageListeners.delete(listener)
  }
}

export const api = {
  site: () => request<SiteResource>('/site'),
  domains: async (page = 1, accessToken?: string): Promise<HydraCollection<DomainResource>> => {
    const first = await request<HydraCollection<DomainResource>>(`/domains?page=${page}`, { token: accessToken })
    if (page !== 1 || !first?.['hydra:view']?.['hydra:next']) return first

    for (const listener of domainsFirstPageListeners) {
      try {
        listener(accessToken, first)
      } catch {
        // Listener errors must never abort pagination.
      }
    }

    const firstMembers = first['hydra:member'] ?? []
    const seen = new Set<string>(firstMembers.map((d) => d.domain))
    const all = [...firstMembers]
    const total = first['hydra:totalItems'] ?? all.length
    const pageSize = firstMembers.length

    if (pageSize > 0 && total > all.length) {
      const lastPage = Math.ceil(total / pageSize)
      const pageNumbers = Array.from({ length: lastPage - 1 }, (_, index) => index + 2)
      const pages: HydraCollection<DomainResource>[] = new Array(pageNumbers.length)
      let cursor = 0
      const workers = Array.from(
        { length: Math.min(MAX_DOMAIN_PAGE_CONCURRENCY, pageNumbers.length) },
        async () => {
          while (cursor < pageNumbers.length) {
            const idx = cursor++
            const pageNum = pageNumbers[idx]!
            pages[idx] = await request<HydraCollection<DomainResource>>(`/domains?page=${pageNum}`, {
              token: accessToken,
            })
          }
        },
      )
      await Promise.all(workers)
      for (const current of pages) {
        const members = current?.['hydra:member'] ?? []
        for (const item of members) {
          if (!seen.has(item.domain)) {
            seen.add(item.domain)
            all.push(item)
          }
        }
      }
    }
    return {
      ...first,
      'hydra:member': all,
    }
  },
  domain: (id: string) => request<DomainResource>(`/domains/${encodeURIComponent(id)}`),
  account: (address: string, accessToken?: string) =>
    request<AccountResource>('/accounts', { method: 'POST', token: accessToken, ...json({ address }) }),
  token: (address: string, accessToken?: string, password?: string) =>
    request<TokenResponse>('/token', { method: 'POST', token: accessToken, ...json({ address, password }) }),
  setPassword: (token: string, password: string, currentPassword?: string) =>
    request<TokenResponse>('/me/password', { method: 'PUT', token, ...json({ password, currentPassword }) }),
  removePassword: (token: string, currentPassword: string) =>
    request<TokenResponse>('/me/password', { method: 'DELETE', token, ...json({ currentPassword }) }),
  logout: (token: string) => request<void>('/me/logout', { method: 'POST', token }),
  unlock: (credential: string) =>
    request<UnlockResponse>('/unlock', { method: 'POST', ...json({ credential }) }),
  lock: (accessToken: string) =>
    request<void>('/lock', { method: 'DELETE', token: accessToken }),
  me: (token: string) => request<AccountResource>('/me', { token }),
  messages: (token: string, page = 1) =>
    request<HydraCollection<MessageSummary>>(`/messages?page=${page}`, { token }),
  message: (token: string, id: string) =>
    request<MessageResource>(`/messages/${encodeURIComponent(id)}`, { token }),
  setSeen: (token: string, id: string, seen: boolean) =>
    request<{ seen: boolean }>(`/messages/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      token,
      ...json({ seen }),
    }),
  deleteMessage: (token: string, id: string) =>
    request<void>(`/messages/${encodeURIComponent(id)}`, { method: 'DELETE', token }),
  attachment: (token: string, messageId: string, blobId: string) =>
    request<Blob>(
      `/messages/${encodeURIComponent(messageId)}/attachments/${encodeURIComponent(blobId)}`,
      { token },
    ),
  source: (token: string, messageId: string) =>
    request<Blob>(`/sources/${encodeURIComponent(messageId)}`, { token }),
  admin: {
    mailboxToken: (address: string, csrf: string) =>
      request<TokenResponse>('/admin/api/mailboxes/token', { method: 'POST', csrf, ...json({ address }) }),
    setMailboxPassword: (address: string, password: string, csrf: string) =>
      request<MailboxMetadata>('/admin/api/mailboxes/password', { method: 'PUT', csrf, ...json({ address, password }) }),
    removeMailboxPassword: (address: string, csrf: string) =>
      request<MailboxMetadata>('/admin/api/mailboxes/password', { method: 'DELETE', csrf, ...json({ address }) }),
    login: async (password: string) => {
      const result = await request<{ csrfToken: string }>('/admin/api/login', { method: 'POST', ...json({ password }) })
      setAdminHintStorage()
      return result
    },
    session: async () => {
      try {
        const result = await request<{ csrfToken: string }>('/admin/api/session')
        setAdminHintStorage()
        return result
      } catch (cause) {
        if (cause instanceof ApiError && (cause.status === 401 || cause.status === 403)) {
          clearAdminHintStorage()
        }
        throw cause
      }
    },
    logout: async (csrf: string) => {
      try {
        await request<void>('/admin/api/logout', { method: 'POST', csrf })
        clearAdminHintStorage()
      } catch (cause) {
        if (cause instanceof ApiError && (cause.status === 401 || cause.status === 403)) {
          clearAdminHintStorage()
        }
        throw cause
      }
    },
    settings: () => request<AdminSettings>('/admin/api/settings'),
    updateSettings: (values: AdminSettingsUpdate, csrf: string) =>
      request<AdminSettings>('/admin/api/settings', { method: 'PUT', csrf, ...json(values) }),
    syncDomains: (csrf: string) =>
      request<{ domains: string[]; lastSync: SyncStatus }>('/admin/api/sync-domains', {
        method: 'POST',
        csrf,
      }),
    testMail: (csrf: string) =>
      request<{ ok: boolean; domainCount: number; messages: DashboardResource['messages'] }>(
        '/admin/api/test-mail',
        { method: 'POST', csrf },
      ),
    accessCredentials: {
      list: () => request<{ credentials: AccessCredential[] }>('/admin/api/access-credentials'),
      create: (body: { kind: 'password'; label: string; password: string } | { kind: 'token'; label: string }, csrf: string) =>
        request<AccessCredential & { secret?: string }>('/admin/api/access-credentials', { method: 'POST', csrf, ...json(body) }),
      remove: (id: string, csrf: string) =>
        request<void>(`/admin/api/access-credentials/${encodeURIComponent(id)}`, { method: 'DELETE', csrf }),
    },
    dashboard: () => request<DashboardResource>('/admin/api/dashboard'),
    mxFailures: () => request<MxFailuresResource>('/admin/api/mx-failures'),
    deletedMessages: {
      list: (page = 1, q = '', limit = 20) => {
        const params = new URLSearchParams({ page: String(page), limit: String(limit) })
        if (q.trim()) params.set('q', q.trim())
        return request<DeletedMessageCollection>(`/admin/api/deleted-messages?${params.toString()}`)
      },
      get: (id: string) =>
        request<DeletedMessageResource>(`/admin/api/deleted-messages/${encodeURIComponent(id)}`),
      source: (id: string) =>
        request<Blob>(`/admin/api/deleted-messages/${encodeURIComponent(id)}/source`),
      remove: (id: string, csrf: string) =>
        request<void>(`/admin/api/deleted-messages/${encodeURIComponent(id)}`, { method: 'DELETE', csrf }),
    },
  },
}
