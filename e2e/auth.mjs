import { expect } from "@playwright/test";
import {
  authEnabledBaseURL,
  bootstrapToken,
} from "../playwright.config.mjs";

// All specs share a disposable server. Only its first account can use the
// bootstrap token, so each spec signs in with the same original admin.
export const OWNER = {
  password: "E2e-owner-a-password-2026!",
  role: "admin",
  username: "e2e-offline-owner-a",
};

export function responsePath(response) {
  return new URL(response.url()).pathname;
}

export async function responseData(response) {
  return (await response.json()).data;
}

export async function registerOrLogin(apiRequest, account) {
  const login = await apiRequest.post(`${authEnabledBaseURL}/auth/login`, {
    data: {
      password: account.password,
      username: account.username,
    },
  });
  if (login.ok()) {
    return responseData(login);
  }

  const registration = await apiRequest.post(`${authEnabledBaseURL}/auth/register`, {
    data: {
      bootstrap_token: account.role === "admin" ? bootstrapToken : undefined,
      password: account.password,
      role: account.role,
      username: account.username,
    },
  });
  expect(registration.status()).toBe(201);
  return responseData(registration);
}

export function waitForPost(page, path) {
  return page.waitForResponse(
    response => responsePath(response) === path && response.request().method() === "POST"
  );
}

export async function signIn(page, account) {
  await expect(page.getByRole("heading", { name: "Sign In" })).toBeVisible();
  await page.getByLabel("Username").fill(account.username);
  await page.getByLabel("Password").fill(account.password);
  const loginResponse = waitForPost(page, "/auth/login");
  await page.getByRole("button", { name: "Sign in" }).click();
  const response = await loginResponse;
  expect(response.status()).toBe(200);
  const login = await responseData(response);
  await expect(page.getByRole("banner").getByText(account.username, { exact: true })).toBeVisible();
  return login;
}

// Set up records without signing the browser in as the owner. The person
// using the browser may be a new invitee or a project member.
export async function ownerApi(request) {
  const owner = await registerOrLogin(request, OWNER);
  const headers = { Authorization: `Bearer ${owner.access_token}` };
  return {
    async get(resource) {
      const response = await request.get(authEnabledBaseURL + resource, { headers });
      await expect(response).toBeOK();
      return responseData(response);
    },
    async download(resource) {
      const response = await request.get(authEnabledBaseURL + resource, {
        headers: { ...headers, Accept: "application/octet-stream" },
      });
      await expect(response).toBeOK();
      return response;
    },
    async create(resource, data) {
      const response = await request.post(authEnabledBaseURL + resource, { data, headers });
      await expect(response).toBeOK();
      return responseData(response);
    },
    async update(resource, data) {
      const response = await request.patch(authEnabledBaseURL + resource, { data, headers });
      await expect(response).toBeOK();
      return responseData(response);
    },
    async upload(resource, file) {
      const response = await request.post(authEnabledBaseURL + resource, {
        headers, multipart: { file },
      });
      await expect(response).toBeOK();
      return responseData(response);
    },
  };
}

export async function ownerSession(page, request, path = "/app/") {
  const api = await ownerApi(request);
  await page.goto(authEnabledBaseURL + path);
  await signIn(page, OWNER);
  return api;
}
