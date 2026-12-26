const { request } = require("@playwright/test");
const { settings } = require("./env");

function jsonHeaders(token) {
  const headers = {
    Accept: "application/json",
  };

  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  return headers;
}

async function newContext(token) {
  const config = settings();

  return request.newContext({
    baseURL: config.baseURL,
    extraHTTPHeaders: jsonHeaders(token),
    ignoreHTTPSErrors: true,
    timeout: config.requestTimeoutMs,
  });
}

module.exports = { newContext };
