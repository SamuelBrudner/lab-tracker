import { afterEach, describe, expect, it, vi } from "vitest";

async function loadServiceWorker({ cacheInstall = Promise.resolve() } = {}) {
  const listeners = {};
  const cache = {
    addAll: vi.fn(() => cacheInstall),
  };
  const worker = {
    addEventListener: vi.fn((type, listener) => {
      listeners[type] = listener;
    }),
    clients: {
      claim: vi.fn(async () => {}),
    },
    location: {
      origin: "https://lab.example.org",
    },
    skipWaiting: vi.fn(async () => {}),
  };
  const cacheStorage = {
    delete: vi.fn(async () => true),
    keys: vi.fn(async () => []),
    open: vi.fn(async () => cache),
  };

  vi.stubGlobal("self", worker);
  vi.stubGlobal("caches", cacheStorage);
  vi.resetModules();
  await import("../../frontend/sw.js");

  return { cache, cacheStorage, listeners, worker };
}

function dispatchInstall(listeners) {
  let installPromise;
  listeners.install({
    waitUntil: (promise) => {
      installPromise = promise;
    },
  });
  return installPromise;
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.resetModules();
});

describe("service worker update lifecycle", () => {
  it("auto-activates when no prompt-capable client handshakes", async () => {
    vi.useFakeTimers();
    const { listeners, worker } = await loadServiceWorker();

    const installPromise = dispatchInstall(listeners);
    await vi.advanceTimersByTimeAsync(1500);
    await installPromise;

    expect(worker.skipWaiting).toHaveBeenCalledTimes(1);
  });

  it("waits when a prompt-capable client handshakes before the grace period", async () => {
    vi.useFakeTimers();
    const { listeners, worker } = await loadServiceWorker();

    const installPromise = dispatchInstall(listeners);
    listeners.message({
      data: { type: "UPDATE_PROMPT_SUPPORTED" },
      waitUntil: vi.fn(),
    });
    await vi.advanceTimersByTimeAsync(1500);
    await installPromise;

    expect(worker.skipWaiting).not.toHaveBeenCalled();
  });

  it("honors a handshake received while cache population is still pending", async () => {
    vi.useFakeTimers();
    let finishCaching;
    const cacheInstall = new Promise((resolve) => {
      finishCaching = resolve;
    });
    const { listeners, worker } = await loadServiceWorker({ cacheInstall });

    const installPromise = dispatchInstall(listeners);
    await vi.advanceTimersByTimeAsync(1500);
    listeners.message({
      data: { type: "UPDATE_PROMPT_SUPPORTED" },
      waitUntil: vi.fn(),
    });
    finishCaching();
    await installPromise;

    expect(worker.skipWaiting).not.toHaveBeenCalled();
  });

  it("extends the activation message until skipWaiting settles", async () => {
    vi.useFakeTimers();
    const { listeners, worker } = await loadServiceWorker();
    const activation = Promise.withResolvers();
    worker.skipWaiting.mockReturnValue(activation.promise);
    const settled = vi.fn();
    const pending = [];
    listeners.message({
      data: { type: "SKIP_WAITING" },
      waitUntil: promise => pending.push(promise),
    });

    expect(worker.skipWaiting).toHaveBeenCalledOnce();
    const message = Promise.all(pending).then(settled);
    await vi.advanceTimersByTimeAsync(0);
    expect(settled).not.toHaveBeenCalled();
    activation.resolve();
    await message;
    expect(settled).toHaveBeenCalledOnce();
  });

  it("ignores unknown messages", async () => {
    vi.useFakeTimers();
    const { listeners, worker } = await loadServiceWorker();
    const waitUntil = vi.fn();

    listeners.message({ data: { type: "OTHER" }, waitUntil });

    expect(worker.skipWaiting).not.toHaveBeenCalled();
    expect(waitUntil).not.toHaveBeenCalled();
  });

  it("fails installation instead of activating an incomplete cache", async () => {
    vi.useFakeTimers();
    const cacheError = new Error("cache unavailable");
    const { cache, listeners, worker } = await loadServiceWorker();
    // Reject only when install populates the cache: a rejection created before
    // the worker module loads has no handler across that import, which Node
    // reports as unhandled whenever the import takes more than a microtask.
    cache.addAll.mockRejectedValue(cacheError);

    const installPromise = dispatchInstall(listeners);
    const rejection = expect(installPromise).rejects.toThrow("cache unavailable");
    await vi.advanceTimersByTimeAsync(1500);
    await rejection;

    expect(worker.skipWaiting).not.toHaveBeenCalled();
  });
});

describe("service worker navigation", () => {
  it.each([
    [503, true, 200, "Cached Lab Tracker"],
    [503, false, 503, "Service unavailable"],
    ["offline", true, 200, "Cached Lab Tracker"],
    ["offline", false, 0, ""],
    [404, true, 404, "Page missing"],
    [200, true, 200, "Live Lab Tracker"],
  ])("returns the right page for %s with a cached shell = %s", async (
    network, cached, expectedStatus, expectedBody
  ) => {
    const { cacheStorage, listeners } = await loadServiceWorker();
    cacheStorage.match = async (url) =>
      cached && url === "/app/" ? new Response("Cached Lab Tracker") : undefined;
    vi.stubGlobal("fetch", async () => {
      if (network === "offline") throw new TypeError("Offline");
      const pages = { 200: "Live Lab Tracker", 404: "Page missing", 503: "Service unavailable" };
      return new Response(pages[network], { status: network });
    });

    let result;
    listeners.fetch({
      request: { method: "GET", mode: "navigate", url: "https://lab.example.org/app/capture" },
      respondWith: (response) => { result = response; },
    });
    const page = await result;
    expect(page.status).toBe(expectedStatus);
    expect(await page.text()).toBe(expectedBody);
  });
});
