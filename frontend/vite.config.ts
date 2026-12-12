import { defineConfig, type Plugin } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'
import path from 'path'
import fs from 'node:fs'

const DOCS_IMAGES = path.resolve(import.meta.dirname, '../backend/docs/images')
const PUBLIC_IMAGES = path.resolve(import.meta.dirname, 'public/images')
// Docker builds only copy frontend/ into the builder stage and then populate
// public/images from backend/docs/images. Native checkouts have the source dir.
const HAS_DOCS_IMAGES = fs.existsSync(DOCS_IMAGES)

/** POSIX checkouts materialise public/images as a symlink to backend/docs/images;
 *  Windows checkouts do not. Fall back to the single source so `/images/*` still
 *  works in dev and lands in dist on build. */
function docsImagesFallback(): Plugin {
  let needsFallback = true
  try {
    needsFallback = !fs.statSync(PUBLIC_IMAGES).isDirectory()
  } catch {
    needsFallback = true
  }
  const mime: Record<string, string> = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.svg': 'image/svg+xml', '.webp': 'image/webp', '.gif': 'image/gif',
  }
  return {
    name: 'astra-docs-images-fallback',
    configureServer(server) {
      if (!needsFallback) return
      server.middlewares.use('/images', (req: any, res: any, next: any) => {
        const name = path.basename(String(req.url || '').split('?')[0])
        const file = path.join(DOCS_IMAGES, name)
        if (!name || !fs.existsSync(file) || !fs.statSync(file).isFile()) return next()
        res.setHeader('Content-Type', mime[path.extname(name).toLowerCase()] || 'application/octet-stream')
        fs.createReadStream(file).pipe(res)
      })
    },
    closeBundle() {
      if (!needsFallback) return
      const dest = path.resolve(import.meta.dirname, 'dist/images')
      fs.rmSync(dest, { recursive: true, force: true })
      fs.cpSync(DOCS_IMAGES, dest, { recursive: true })
    },
  }
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [
    vue(),
    tailwindcss(),
    ...(HAS_DOCS_IMAGES ? [docsImagesFallback()] : []),
  ],
  resolve: {
    alias: [
      // Repository keeps docs screenshots in backend/docs/images (symlinked from
      // public/ on POSIX). Windows checkouts don't materialise git symlinks, so
      // resolve absolute /images/... imports straight to the single source.
      // Docker images take the public/images path instead (source dir absent).
      ...(HAS_DOCS_IMAGES ? [{
        find: /^\/images\//,
        replacement: DOCS_IMAGES + '/',
      }] : []),
      { find: '@', replacement: path.resolve(import.meta.dirname, './src') },
    ],
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: process.env.VITE_API_PROXY || 'http://127.0.0.1:8080',
        changeOrigin: true,
        secure: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    assetsDir: 'assets',
    cssCodeSplit: false,
    chunkSizeWarningLimit: 1000,
    // 构建前清空 dist，避免残留历史哈希构建产物
    emptyOutDir: true,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules')) {
            if (id.includes('klinecharts')) {
              return 'vendor-klinecharts'
            }
            if (id.includes('lucide-vue-next')) {
              return 'vendor-icons'
            }
            if (id.includes('vue') || id.includes('pinia')) {
              return 'vendor-framework'
            }
          }
        },
      },
    },
  },
})
