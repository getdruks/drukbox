async function pollUntil(fn, { timeoutMs, intervalMs = 2_000, message }) {
  const deadline = Date.now() + timeoutMs;

  while (Date.now() < deadline) {
    const value = await fn();

    if (value) {
      return value;
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  throw new Error(message);
}

module.exports = { pollUntil };
