import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// The Genie dev server proxies /api to the Twiggy backend so the browser can
// call the REST + SSE endpoints with relative URLs (no CORS, no hardcoded
// localhost in browser code).
export default defineConfig({
  plugins: [react()],
  server: {
    host: '0.0.0.0',
    port: 5173,
    // Allow the platform's preview host (dynamic port + sandbox id).
    allowedHosts: true,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
})
