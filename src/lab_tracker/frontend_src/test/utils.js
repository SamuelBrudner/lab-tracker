import { onTestFinished, vi } from "vitest";

function createResponse(status, payload, extras = {}) {
  const { blob = null, contentType = "application/json", headers = {}, text = "" } = extras;
  return {
    headers: {
      get(name) {
        const normalized = String(name).toLowerCase();
        if (normalized in headers) {
          return headers[normalized];
        }
        if (normalized === "content-type") {
          return contentType;
        }
        return null;
      },
    },
    blob: async () => blob,
    json: async () => payload,
    ok: status >= 200 && status < 300,
    status,
    text: async () => text,
  };
}

function apiResponse(data, status = 200, meta = undefined) {
  const resolvedMeta =
    meta === undefined && Array.isArray(data)
      ? { limit: Math.max(data.length, 1), offset: 0, total: data.length }
      : meta;
  return createResponse(
    status,
    resolvedMeta === null || resolvedMeta === undefined
      ? { data }
      : { data, meta: resolvedMeta }
  );
}

function errorResponse(message, status = 400) {
  return createResponse(status, {
    error: {
      message,
    },
  });
}

function binaryResponse({
  body,
  contentType = "application/octet-stream",
  disposition = "",
  status = 200,
}) {
  const blob = body instanceof Blob ? body : new Blob([body], { type: contentType });
  const headers = {};
  if (disposition) {
    headers["content-disposition"] = disposition;
  }
  return createResponse(status, null, {
    blob,
    contentType,
    headers,
  });
}

function readFileBytes(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(new Uint8Array(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsArrayBuffer(file);
  });
}

function textResponse(body, status = 200, contentType = "text/plain") {
  return createResponse(status, null, {
    contentType,
    text: body,
  });
}

// Match decoded query fields independently of their order. The sort is
// stable, so repeated values for a single field keep their sequence.
function requestKey(url) {
  const start = url.indexOf("?");
  if (start < 0) return url;
  const params = new URLSearchParams(url.slice(start + 1));
  params.sort();
  const query = params.toString();
  return url.slice(0, start) + (query ? `?${query}` : "");
}

function matchesRoute(route, method, url) {
  if ((route.method || "GET").toUpperCase() !== method) {
    return false;
  }
  if (typeof route.match === "string") {
    return route.match === url || requestKey(route.match) === requestKey(url);
  }
  return route.match.test(url);
}

function nextResponse(route, request) {
  if (Array.isArray(route.response)) {
    return route.response.shift();
  }
  if (typeof route.response === "function") {
    return route.response(request);
  }
  return route.response;
}

function offlinePost(match) {
  return { match, method: "POST", response: () => { throw new TypeError("Network unavailable"); } };
}

function installFetchMock(routes) {
  // The app can catch a rejected fetch as an ordinary outage. Report missing
  // fixtures outside the app, after React cleanup, even for replaced mocks.
  const unmatched = new Set();
  onTestFinished(() => {
    if (unmatched.size) throw new Error(Array.from(unmatched).join("\n"));
  });
  const fetchMock = vi.fn(async (input, init = {}) => {
    const url = typeof input === "string" ? input : input.url;
    const method = String(init.method || input.method || "GET").toUpperCase();
    const request = { init, method, url };

    const route = routes.find((candidate) => matchesRoute(candidate, method, url));
    if (!route || (Array.isArray(route.response) && !route.response.length)) {
      const reason = route ? "No mocked responses left for" : "Unexpected fetch:";
      const message = `${reason} ${method} ${url}`;
      unmatched.add(message);
      throw new Error(message);
    }

    return nextResponse(route, request);
  });

  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function installAuthFetchMock(routes) {
  return installFetchMock([
    ...routes,
    {
      match: "/auth/bootstrap-status",
      response: apiResponse({
        bootstrap_admin_configured: false,
        bootstrap_token: null,
        bootstrap_token_warning: null,
        first_admin_available: false,
        has_users: true,
      }),
    },
  ]);
}

function installAppFetchMock(routes) {
  return installAuthFetchMock([
    ...routes,
    { match: "/batches?limit=5&mine=true", response: apiResponse([]) },
  ]);
}

export {
  apiResponse, binaryResponse, errorResponse, installAppFetchMock, installAuthFetchMock,
  installFetchMock, offlinePost, readFileBytes, textResponse,
};
