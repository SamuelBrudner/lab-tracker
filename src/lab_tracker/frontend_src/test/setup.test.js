import { describe, expect, it } from "vitest";

import { apiResponse, errorResponse, installFetchMock } from "./utils.js";

// The shared afterEach in setup.js must undo every vi.stubGlobal, or a fetch
// mock installed by one test silently answers requests in the next. The second
// test observes the cleanup after the first, so pin their order even when the
// suite runs with --sequence.shuffle.
describe("shared test setup", { shuffle: false }, () => {
  const originalFetch = globalThis.fetch;
  let stubbedFetch = null;

  it("lets a test stub fetch", () => {
    stubbedFetch = installFetchMock([]);
    expect(globalThis.fetch).toBe(stubbedFetch);
  });

  it("restores the real fetch before the next test", () => {
    expect(stubbedFetch).not.toBeNull();
    expect(globalThis.fetch).not.toBe(stubbedFetch);
    expect(globalThis.fetch).toBe(originalFetch);
  });
});

describe("fetch fixtures", () => {
  it("accepts equivalent query fields but distinguishes filters, repeated values, paths and methods", async () => {
    const expected = "/search?q=lab+notes&tag=one&tag=two&scope=";
    const alternate = "/search?tag=one&scope=&q=lab%20notes&tag=two";
    const alternatives = [
      expected.replace("tag=one&tag=two", "tag=two&tag=one"),
      expected.replace("tag=one&", ""),
      expected.replace("tag=one&", "tag=one&tag=one&"),
      expected.replace("lab+notes", "lab+results"),
      expected.replace("&scope=", ""),
      expected + "&limit=10",
      expected.replace("/search", "/notes"),
    ];
    installFetchMock([
      { match: expected, response: apiResponse(["lab note"]) },
      ...alternatives.map(match => ({ match, response: errorResponse("Invalid query", 400) })),
      { match: expected, method: "POST", response: errorResponse("Read only", 405) },
    ]);

    for (const url of [expected, alternate]) {
      const result = await fetch(url);
      expect(await result.json()).toMatchObject({ data: ["lab note"] });
    }
    for (const url of alternatives) {
      expect((await fetch(url)).status).toBe(400);
    }
    expect((await fetch(alternate, { method: "POST" })).status).toBe(405);
  });
});
