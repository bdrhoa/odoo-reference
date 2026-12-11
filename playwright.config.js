module.exports = {
  outputDir: 'test-results/' + (process.env.PORT || 8069), testDir: './tests/e2e', workers: 1, timeout: 90000, expect: { timeout: 15000 },
  use: { baseURL: 'http://127.0.0.1:' + (process.env.PORT || 8069),
    screenshot: 'only-on-failure', actionTimeout: 15000 },
};
