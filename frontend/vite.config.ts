import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: {
          includeDependenciesRecursively: false,
          groups: [
            { name: 'three-core', test: '/three/build/three.core.js' },
            { name: 'three-webgl', test: '/three/build/three.module.js' },
          ],
        },
      },
    },
  },
  server: {
    proxy: {
      '/api': { target: process.env.CAD_API_TARGET || 'http://localhost:8000', ws: true },
      '/ws': { target: process.env.CAD_API_TARGET || 'http://localhost:8000', ws: true },
    }
  }
})
