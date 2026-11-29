import { defineConfig, loadEnv } from 'vite';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', 'CIELINK_DASHBOARD_');
  const api = env.CIELINK_DASHBOARD_API || 'http://127.0.0.1:8001';
  return {
    server: {
      host: '127.0.0.1',
      proxy: {
        '/api/sessions': env.CIELINK_DASHBOARD_REVIEW_API || api,
        '/api': api,
      },
    },
  };
});
