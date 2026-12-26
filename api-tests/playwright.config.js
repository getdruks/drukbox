// @ts-check
const { defineConfig } = require("@playwright/test");

const { positiveNumberEnv } = require("./tests/helpers/env");

const timeout = positiveNumberEnv("API_TIMEOUT_MS", 30_000);

module.exports = defineConfig({
  testDir: "./tests",
  fullyParallel: false,
  workers: 1,
  timeout,
  expect: {
    timeout: 10_000,
  },
  reporter: [["list"], ["html", { open: "never" }]],
});
