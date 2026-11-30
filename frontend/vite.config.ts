import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'

const proxy = {
  target: 'http://127.0.0.1:8000',
}

function preloadPrimaryFont(): Plugin {
  return {
    name: 'tmail-preload-primary-font',
    transformIndexHtml: {
      order: 'post',
      handler(_html, ctx) {
        if (!ctx.bundle) return []
        const latinSans = Object.keys(ctx.bundle).find(
          (file) => file.startsWith('assets/roboto-flex-latin-wght-normal-') && file.endsWith('.woff2'),
        )
        if (!latinSans) return []
        return [
          {
            tag: 'link',
            attrs: {
              rel: 'preload',
              href: `/${latinSans}`,
              as: 'font',
              type: 'font/woff2',
              crossorigin: '',
            },
            injectTo: 'head',
          },
        ]
      },
    },
  }
}

export default defineConfig({
  plugins: [react(), preloadPrimaryFont()],
  server: {
    proxy: {
      '/domains': proxy,
      '/accounts': proxy,
      '/token': proxy,
      '/unlock': proxy,
      '/lock': proxy,
      '/me': proxy,
      '/messages': proxy,
      '/sources': proxy,
      '/site': proxy,
      '/admin/api': proxy,
      '/sandbox': proxy,
      '/message-sandbox': proxy,
    },
  },
  build: {
    outDir: 'dist',
    // Never inline assets as data: URIs: the production CSP is `default-src 'self'` with no
    // font-src override, so a data:font/... woff2 falls back to default-src and is blocked.
    // Keeping every asset a same-origin file (the default Vite behavior above 0 bytes would
    // otherwise inline small @fontsource woff2 subsets) is required, not just a size tradeoff.
    assetsInlineLimit: 0,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes('/node_modules/')) return undefined
          if (
            id.includes('/node_modules/react-dom/') ||
            id.includes('/node_modules/react/') ||
            id.includes('/node_modules/scheduler/')
          ) {
            return 'vendor-react'
          }
          return undefined
        },
      },
    },
  },
})
