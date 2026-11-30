import { ApiError, api } from './api'
import { loadSessions, removeSession } from './session'
import type { AddressSession, TokenResponse } from './types'

export const authorizationFailed = (cause: unknown): cause is ApiError =>
  cause instanceof ApiError && (cause.status === 401 || cause.status === 403)

export const validPassword = (password: string): boolean => {
  const length = [...password].length
  return length >= 12 && length <= 128
}

export function mailboxSession(address: string, response: TokenResponse): AddressSession {
  const { token, protected: protectedMailbox, protectedUntil, accessKind, sessionExpiresAt } = response
  return { address, token, protected: protectedMailbox, protectedUntil, accessKind, sessionExpiresAt }
}

export const ADMIN_HINT_KEY = 'tmail.adminHint'

export function hasAdminSessionHint(): boolean {
  try {
    return typeof localStorage !== 'undefined' && localStorage.getItem(ADMIN_HINT_KEY) === '1'
  } catch {
    return false
  }
}

export function setAdminSessionHint(): void {
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(ADMIN_HINT_KEY, '1')
  } catch {
    // Storage may be unavailable in restricted contexts.
  }
}

export function clearAdminSessionHint(): void {
  try {
    if (typeof localStorage !== 'undefined') localStorage.removeItem(ADMIN_HINT_KEY)
  } catch {
    // Storage may be unavailable in restricted contexts.
  }
}

async function tryAdminExchange(address: string): Promise<AddressSession | null> {
  try {
    const { csrfToken } = await api.admin.session()
    setAdminSessionHint()
    const response = await api.admin.mailboxToken(address, csrfToken)
    return { ...mailboxSession(address, response), accessKind: 'admin', csrf: csrfToken }
  } catch (cause) {
    if (!authorizationFailed(cause)) throw cause
    clearAdminSessionHint()
    return null
  }
}

export async function openMailbox(address: string, accessToken?: string, password?: string): Promise<AddressSession> {
  const adminHint = hasAdminSessionHint()
  if (adminHint) {
    const adminSession = await tryAdminExchange(address)
    if (adminSession) return adminSession
  }
  if (password === undefined) {
    const saved = loadSessions().find((session) => session.address === address)
    if (saved) {
      try {
        const account = await api.me(saved.token)
        if (account.address !== address || account.accessKind === 'admin') throw new ApiError(401, 'Invalid mailbox session')
        return { ...saved, protected: account.protected, protectedUntil: account.protectedUntil,
          accessKind: account.accessKind, sessionExpiresAt: account.sessionExpiresAt }
      } catch (cause) {
        if (!authorizationFailed(cause)) throw cause
        if (loadSessions().find((session) => session.address === address)?.token === saved.token) removeSession(address)
      }
    }
  }
  try {
    const response = password === undefined
      ? await api.token(address, accessToken)
      : await api.token(address, accessToken, password)
    return mailboxSession(address, response)
  } catch (cause) {
    if (password === undefined && !adminHint && authorizationFailed(cause)) {
      const adminSession = await tryAdminExchange(address)
      if (adminSession) return adminSession
    }
    throw cause
  }
}
