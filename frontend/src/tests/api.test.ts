import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, api, subscribeDomainsFirstPage } from '../api'

describe('api', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('posts an address for a passwordless token', async () => {
    const fetch = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ id: 'account-id', token: 'signed' }), {
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    vi.stubGlobal('fetch', fetch)

    await expect(api.token('box@example.com')).resolves.toEqual({ id: 'account-id', token: 'signed' })
    expect(fetch).toHaveBeenCalledWith('/token', expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ address: 'box@example.com' }),
    }))
  })

  it('sends mailbox and admin security headers', async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(
      new Response(JSON.stringify({}), { headers: { 'Content-Type': 'application/json' } }),
    ))
    vi.stubGlobal('fetch', fetch)

    await api.messages('mail-token')
    await api.admin.syncDomains('csrf-token')
    expect(fetch.mock.calls[0]?.[1]?.headers).toMatchObject({ Authorization: 'Bearer mail-token' })
    expect(fetch.mock.calls[1]?.[1]?.headers).toMatchObject({ 'X-CSRF-Token': 'csrf-token' })
  })

  it('uses elevated access tokens for unlock, access-protected routes, and lock', async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ accessToken: 'access-token', expiresAt: '2026-09-12T00:00:00Z' }), { headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({}), { headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({}), { headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({}), { headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
    vi.stubGlobal('fetch', fetch)

    await api.unlock('credential')
    await api.domains(1, 'access-token')
    await api.account('box@example.com', 'access-token')
    await api.token('box@example.com', 'access-token')
    await api.lock('access-token')

    expect(fetch.mock.calls[0]?.[0]).toBe('/unlock')
    expect(fetch.mock.calls[0]?.[1]).toMatchObject({ method: 'POST', body: JSON.stringify({ credential: 'credential' }) })
    for (const [, options] of fetch.mock.calls.slice(1)) {
      expect(options.headers).toMatchObject({ Authorization: 'Bearer access-token' })
    }
    expect(fetch.mock.calls[4]?.[0]).toBe('/lock')
    expect(fetch.mock.calls[4]?.[1]).toMatchObject({ method: 'DELETE' })
  })

  it('accumulates all domain pages when starting at page 1 and multiple pages exist', async () => {
    const page1Members = Array.from({ length: 30 }, (_, i) => ({ id: `d${i}`, domain: `domain${i}.example` }))
    const page2Members = [
      { id: 'd30', domain: 'page2-first.example' },
      { id: 'd31', domain: 'page2-second.example' },
    ]
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({
        '@id': '/domains',
        '@type': 'hydra:Collection',
        'hydra:totalItems': 32,
        'hydra:member': page1Members,
        'hydra:view': {
          '@id': '/domains?page=1',
          '@type': 'hydra:PartialCollectionView',
          'hydra:first': '/domains?page=1',
          'hydra:last': '/domains?page=2',
          'hydra:next': '/domains?page=2',
        },
      }), { headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({
        '@context': '/contexts/Domain',
        '@id': '/domains',
        '@type': 'hydra:Collection',
        'hydra:totalItems': 32,
        'hydra:member': page2Members,
        'hydra:view': {
          '@id': '/domains?page=2',
          '@type': 'hydra:PartialCollectionView',
          'hydra:first': '/domains?page=1',
          'hydra:last': '/domains?page=2',
          'hydra:previous': '/domains?page=1',
        },
      }), { headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetch)

    const response = await api.domains(1, 'access-token')
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(fetch.mock.calls[0]?.[0]).toBe('/domains?page=1')
    expect(fetch.mock.calls[0]?.[1]?.headers).toMatchObject({ Authorization: 'Bearer access-token' })
    expect(fetch.mock.calls[1]?.[0]).toBe('/domains?page=2')
    expect(fetch.mock.calls[1]?.[1]?.headers).toMatchObject({ Authorization: 'Bearer access-token' })
    expect(response['hydra:member']).toHaveLength(32)
    expect(response['hydra:member'].map((d) => d.domain)).toContain('page2-first.example')
    expect(response['hydra:member'].map((d) => d.domain)).toContain('page2-second.example')
  })

  it('fetches remaining domain pages in parallel and notifies first-page listeners before completion', async () => {
    const page1Members = Array.from({ length: 2 }, (_, i) => ({ id: `d${i}`, domain: `d${i}.example` }))
    let resolvePage2!: (value: Response) => void
    let resolvePage3!: (value: Response) => void
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({
        '@id': '/domains',
        '@type': 'hydra:Collection',
        'hydra:totalItems': 5,
        'hydra:member': page1Members,
        'hydra:view': {
          '@id': '/domains?page=1',
          '@type': 'hydra:PartialCollectionView',
          'hydra:first': '/domains?page=1',
          'hydra:last': '/domains?page=3',
          'hydra:next': '/domains?page=2',
        },
      }), { headers: { 'Content-Type': 'application/json' } }))
      .mockReturnValueOnce(new Promise<Response>((resolve) => { resolvePage2 = resolve }))
      .mockReturnValueOnce(new Promise<Response>((resolve) => { resolvePage3 = resolve }))
    vi.stubGlobal('fetch', fetch)

    const partial = vi.fn()
    const unsubscribe = subscribeDomainsFirstPage(partial)
    try {
      const pending = api.domains(1)
      await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(3))
      expect(partial).toHaveBeenCalledTimes(1)
      expect(partial.mock.calls[0]?.[1]?.['hydra:member']).toHaveLength(2)
      expect(fetch.mock.calls[1]?.[0]).toBe('/domains?page=2')
      expect(fetch.mock.calls[2]?.[0]).toBe('/domains?page=3')

      resolvePage2(new Response(JSON.stringify({
        '@id': '/domains',
        '@type': 'hydra:Collection',
        'hydra:totalItems': 5,
        'hydra:member': [{ id: 'd2', domain: 'd2.example' }, { id: 'd3', domain: 'd3.example' }],
      }), { headers: { 'Content-Type': 'application/json' } }))
      resolvePage3(new Response(JSON.stringify({
        '@id': '/domains',
        '@type': 'hydra:Collection',
        'hydra:totalItems': 5,
        'hydra:member': [{ id: 'd4', domain: 'd4.example' }],
      }), { headers: { 'Content-Type': 'application/json' } }))

      const response = await pending
      expect(response['hydra:member'].map((d) => d.domain)).toEqual([
        'd0.example', 'd1.example', 'd2.example', 'd3.example', 'd4.example',
      ])
    } finally {
      unsubscribe()
    }
  })

  it('turns Hydra responses into useful errors', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
      new Response(JSON.stringify({
        '@context': '/contexts/Error',
        '@type': 'hydra:Error',
        'hydra:title': 'Validation error',
        'hydra:description': 'Domain is not active',
      }), { status: 422, headers: { 'Content-Type': 'application/json' } }),
    ))

    await expect(api.token('box@example.com')).rejects.toEqual(
      expect.objectContaining<ApiError>({ status: 422, message: 'Domain is not active' }),
    )
  })

  it('sends exact mailbox passwords and explicit CSRF-protected admin exchanges', async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(new Response(JSON.stringify({}), { headers: { 'Content-Type': 'application/json' } })))
    vi.stubGlobal('fetch', fetch)
    const password = ' 😀exact password '
    await api.token('box@example.com', 'site-access', password)
    await api.setPassword('visitor', password, 'current-password')
    await api.removePassword('visitor', 'current-password')
    await api.logout('visitor')
    await api.admin.mailboxToken('box@example.com', 'csrf')
    await api.admin.setMailboxPassword('box@example.com', password, 'csrf')
    await api.admin.removeMailboxPassword('box@example.com', 'csrf')
    expect(fetch.mock.calls[0]?.[1].body).toBe(JSON.stringify({ address: 'box@example.com', password }))
    expect(fetch.mock.calls[1]?.[1].body).toBe(JSON.stringify({ password, currentPassword: 'current-password' }))
    expect(fetch.mock.calls[2]?.[0]).toBe('/me/password')
    expect(fetch.mock.calls[2]?.[1].method).toBe('DELETE')
    expect(fetch.mock.calls[3]?.[0]).toBe('/me/logout')
    for (const [url, options] of fetch.mock.calls.slice(4)) {
      expect(url).toMatch(/^\/admin\/api\/mailboxes\//)
      expect(options.headers['X-CSRF-Token']).toBe('csrf')
      expect(options.credentials).toBe('same-origin')
    }
  })

  it('exposes structured mailbox error codes', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ '@type': 'hydra:Error', 'hydra:description': 'Mailbox password required', code: 'password_required' }), { status: 401, headers: { 'Content-Type': 'application/json' } })))
    await expect(api.token('box@example.com')).rejects.toMatchObject({ status: 401, detail: { code: 'password_required' } })
  })
})
