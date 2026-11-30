import assert from 'node:assert/strict'
import { after, before, describe, it } from 'node:test'
import { startE2EEnvironment } from './helpers/harness.mjs'

describe('Public inbox E2E journey', () => {
  let env

  before(async () => {
    env = await startE2EEnvironment()
  })

  after(async () => {
    await env?.close()
  })

  it('creates an address, reads a verification-code message, and persists deletion across reload', async () => {
    const { context, page, pageErrors } = await env.newIsolatedPage()
    try {
      await page.goto(`${env.baseUrl}/`)

      // Create a mailbox on the active domain from the home form.
      await page.locator('#local-part').fill('e2e.inbox')
      await page.locator('.address-form button.primary-button[type="submit"]').click()
      await page.locator('.inbox-view').waitFor()
      assert.equal(decodeURIComponent(new URL(page.url()).pathname), '/e2e.inbox@example.com')

      // Verify all three fixture messages render in the inbox list.
      await page.locator('.message-row').first().waitFor()
      assert.equal(await page.locator('.message-row').count(), 3)

      // Open the verification-code message and verify extracted code + sandboxed HTML body.
      await page.locator('.message-row').filter({ hasText: 'Verify your login' }).click()
      const codeBanner = page.locator('.verification-code')
      await codeBanner.waitFor()
      assert.match(await codeBanner.innerText(), /849\s*201/)

      const sandboxFrame = page.frameLocator('iframe[src^="/message-sandbox"]')
      await sandboxFrame.locator('strong').waitFor()
      assert.equal(await sandboxFrame.locator('strong').innerText(), '849201')

      // Delete the message (confirming the browser dialog) and verify removal persists after reload.
      page.once('dialog', (dialog) => {
        void dialog.accept()
      })
      await page.locator('[data-action="delete"]').click()
      await page.locator('.message-row').filter({ hasText: 'Verify your login' }).waitFor({ state: 'detached' })
      assert.equal(await page.locator('.message-row').count(), 2)

      await page.reload()
      await page.locator('.inbox-view').waitFor()
      await page.locator('.message-row').first().waitFor()
      assert.equal(await page.locator('.message-row').count(), 2)
      assert.equal(await page.locator('.message-row').filter({ hasText: 'Verify your login' }).count(), 0)

      assert.deepEqual(pageErrors, [])
    } finally {
      await context.close()
    }
  })

  it('validates quick-access mode and normalizes uppercase/padded addresses', async () => {
    const { context, page, pageErrors } = await env.newIsolatedPage()
    try {
      await page.goto(`${env.baseUrl}/`)
      await page.locator('.mode-switch [data-mode="existing"]').click()

      await page.locator('#quick-email').fill('not-a-valid-email')
      await page.locator('.quick-access button[type="submit"]').click()
      assert.equal(
        await page.locator('#quick-email').evaluate((el) => el.validity.typeMismatch),
        true,
      )
      assert.equal(new URL(page.url()).pathname, '/')

      await page.locator('#quick-email').fill('  QUICK.USER@EXAMPLE.COM  ')
      await page.locator('#quick-email').press('Enter')
      await page.locator('.inbox-view').waitFor()
      assert.equal(decodeURIComponent(new URL(page.url()).pathname), '/quick.user@example.com')

      assert.deepEqual(pageErrors, [])
    } finally {
      await context.close()
    }
  })

  it('bounds a long mailbox list to an internally scrollable pane and resets scroll across pages', async () => {
    const { context, page, pageErrors } = await env.newIsolatedPage({
      viewport: { width: 1440, height: 900 },
    })
    try {
      const makePage = (pg, count, hasNext) => ({
        '@context': '/contexts/Message',
        '@id': `/messages?page=${pg}`,
        '@type': 'hydra:Collection',
        'hydra:totalItems': 22,
        'hydra:member': Array.from({ length: count }, (_, idx) => {
          const num = (pg - 1) * 12 + idx + 1
          const id = `scroll-${num}`
          return {
            '@context': '/contexts/Message',
            '@id': `/messages/${id}`,
            '@type': 'Message',
            id,
            accountId: 'acc-scroll',
            msgid: id,
            from: { name: 'Service Security', address: 'security@example.net' },
            to: [{ name: '', address: 'scroll.user@example.com' }],
            subject: `Security notice #${num}`,
            intro: `Preview text for security notice #${num}.`,
            seen: num > 3,
            isDeleted: false,
            hasAttachments: false,
            size: 512,
            downloadUrl: `/sources/${id}`,
            createdAt: new Date(Date.UTC(2026, 10, 30, 16, 40 - idx)).toISOString(),
            updatedAt: new Date(Date.UTC(2026, 10, 30, 16, 40 - idx)).toISOString(),
          }
        }),
        'hydra:view': {
          '@id': `/messages?page=${pg}`,
          '@type': 'hydra:PartialCollectionView',
          'hydra:first': '/messages?page=1',
          'hydra:last': '/messages?page=2',
          ...(hasNext ? { 'hydra:next': `/messages?page=${pg + 1}` } : {}),
          ...(pg > 1 ? { 'hydra:previous': `/messages?page=${pg - 1}` } : {}),
        },
      })

      await page.route('**/messages?page=*', async (route) => {
        const pg = Number(new URL(route.request().url()).searchParams.get('page') || '1')
        const body = pg === 1 ? makePage(1, 12, true) : makePage(2, 10, false)
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
      })
      await page.route('**/messages/scroll-*', async (route) => {
        const id = route.request().url().split('/').pop()
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            '@context': '/contexts/Message',
            '@id': `/messages/${id}`,
            '@type': 'Message',
            id,
            accountId: 'acc-scroll',
            msgid: id,
            from: { name: 'Service Security', address: 'security@example.net' },
            to: [{ name: '', address: 'scroll.user@example.com' }],
            cc: [],
            bcc: [],
            subject: `Security notice ${id}`,
            intro: 'Preview',
            seen: true,
            flagged: false,
            isDeleted: false,
            verifications: [],
            retention: false,
            retentionDate: null,
            text: 'Plain message body.',
            html: [],
            hasAttachments: false,
            attachments: [],
            size: 512,
            downloadUrl: `/sources/${id}`,
            createdAt: '2026-11-30T16:40:00Z',
            updatedAt: '2026-11-30T16:40:00Z',
          }),
        })
      })

      await page.goto(`${env.baseUrl}/scroll.user@example.com`)
      await page.locator('.message-row').first().waitFor()

      const metrics = await page.evaluate(() => {
        const rows = document.querySelector('.message-rows')
        const pagination = document.querySelector('.pagination')
        return {
          docScrollHeight: document.documentElement.scrollHeight,
          viewportHeight: window.innerHeight,
          rowsOverflowY: rows ? getComputedStyle(rows).overflowY : null,
          rowsScrollable: rows ? rows.scrollHeight > rows.clientHeight : false,
          paginationVisible: pagination ? pagination.getBoundingClientRect().bottom <= window.innerHeight : false,
        }
      })

      assert.equal(metrics.rowsOverflowY, 'auto')
      assert.equal(metrics.rowsScrollable, true)
      assert.equal(metrics.paginationVisible, true)
      assert.ok(
        metrics.docScrollHeight <= metrics.viewportHeight,
        `Expected page height (${metrics.docScrollHeight}) <= viewport (${metrics.viewportHeight})`,
      )

      // Open a message and verify the reader pane matches list height without stretching the page.
      await page.locator('.message-row').first().click()
      await page.locator('.reader-scroll').waitFor()
      const readerMetrics = await page.evaluate(() => {
        const list = document.querySelector('.message-list')
        const reader = document.querySelector('.message-reader')
        const scroll = document.querySelector('.reader-scroll')
        return {
          docScrollHeight: document.documentElement.scrollHeight,
          viewportHeight: window.innerHeight,
          listHeight: list ? Math.round(list.getBoundingClientRect().height) : 0,
          readerHeight: reader ? Math.round(reader.getBoundingClientRect().height) : 0,
          readerOverflowY: scroll ? getComputedStyle(scroll).overflowY : null,
        }
      })
      assert.equal(readerMetrics.readerOverflowY, 'auto')
      assert.equal(readerMetrics.readerHeight, readerMetrics.listHeight)
      assert.ok(
        readerMetrics.docScrollHeight <= readerMetrics.viewportHeight,
        `Expected reader view page height (${readerMetrics.docScrollHeight}) <= viewport (${readerMetrics.viewportHeight})`,
      )

      // Scroll down inside the message list, then move to page 2 and verify scrollTop resets to 0.
      const scrolled = await page.evaluate(() => {
        const rows = document.querySelector('.message-rows')
        rows.scrollTop = 200
        return rows.scrollTop
      })
      assert.ok(scrolled > 0, 'Expected .message-rows to be scrollable')

      await page.locator('.pagination button:last-child').click()
      await page.locator('.message-row').filter({ hasText: 'Security notice #13' }).waitFor()
      const afterNext = await page.evaluate(() => document.querySelector('.message-rows')?.scrollTop ?? -1)
      assert.equal(afterNext, 0)

      assert.deepEqual(pageErrors, [])
    } finally {
      await context.close()
    }
  })
})
