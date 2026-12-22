import { defineConfig } from 'vite'

// `npm run build` writes into the Python package (served by `xflow web`);
// `npm run build:demo` writes a read-only demo that reads public/demo.json instead of the API.
export default defineConfig(({ mode }) => ({
  base: './',
  oxc: { jsx: { runtime: 'automatic', importSource: 'preact' } },
  publicDir: mode === 'demo' ? 'demo' : false,
  build: {
    outDir: mode === 'demo' ? 'dist-demo' : '../pycrossflow/webui',
    emptyOutDir: true,
    chunkSizeWarningLimit: 600,
    // The MIT notices of what the bundle contains (Preact; dagre, which inlines graphlib)
    license: { fileName: 'THIRD_PARTY_LICENSES.md' },
  },
  server: { proxy: { '/api': 'http://127.0.0.1:8765' } },
}))
