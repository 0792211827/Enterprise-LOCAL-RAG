import { expect, test, type Page, type Response } from "@playwright/test";

// Browser login through bundled Keycloak on a production install (seam (a) of the production-deployment
// spec). deploy/smoke/run.sh supplies the stack's URL and the two accounts; it creates the End user.

const env = (name: string) => {
  const value = process.env[name];
  if (!value) throw new Error(`${name} is not set; run this through deploy/smoke/run.sh`);
  return value;
};

const adminNav = (page: Page) => page.getByRole("navigation", { name: "Main" });

// Every /api response and every failed request the UI makes, so a 401 or a CORS-blocked call is caught
// even when the page happens to render something plausible.
function watchApi(page: Page) {
  const responses: Response[] = [];
  const problems: string[] = [];
  page.on("response", (r) => {
    if (new URL(r.url()).pathname.startsWith("/api/")) {
      responses.push(r);
      if (r.status() === 401 || r.status() === 403) problems.push(`${r.status()} ${r.request().method()} ${r.url()}`);
    }
  });
  page.on("requestfailed", (r) => {
    // Navigations that the app itself abandons (a redirect to the IdP, a client-side route change) are not errors.
    if (r.failure()?.errorText.includes("ERR_ABORTED")) return;
    problems.push(`failed ${r.method()} ${r.url()}: ${r.failure()?.errorText}`);
  });
  page.on("console", (m) => {
    if (m.type() === "error" && /CORS|Access-Control-Allow-Origin/i.test(m.text())) problems.push(`console: ${m.text()}`);
  });
  const me = () => {
    const r = responses.find((r) => new URL(r.url()).pathname === "/api/v1/auth/me" && r.status() === 200);
    expect(r, "an authenticated /api/v1/auth/me answered 200").toBeTruthy();
    return r!;
  };
  return { problems, me };
}

async function keycloakSignIn(page: Page, username: string, password: string) {
  await page.getByRole("button", { name: "Sign in with your company account" }).click();
  await expect(page).toHaveURL(/\/idp\/realms\/rag\/protocol\/openid-connect\/auth/);
  await page.locator("#username").fill(username);
  await page.locator("#password").fill(password);
  await page.locator("#kc-login").click();
}

test.describe.configure({ mode: "serial" });

test("the first Admin signs in through Keycloak and reaches the Admin surface", async ({ page }) => {
  const api = watchApi(page);
  await page.goto("/");
  await keycloakSignIn(page, env("SMOKE_ADMIN_USER"), env("SMOKE_ADMIN_PASSWORD"));

  // The first Admin's password is temporary, so Keycloak asks for a new one.
  await expect(page.locator("#password-new")).toBeVisible();
  await page.locator("#password-new").fill(env("SMOKE_ADMIN_NEW_PASSWORD"));
  await page.locator("#password-confirm").fill(env("SMOKE_ADMIN_NEW_PASSWORD"));
  await page.locator("input[type=submit], button[type=submit]").first().click();

  // Straight back to the app: Keycloak must not also stop at its profile form, which it shows when the user
  // lacks an email or name.
  await expect(page, "no further Keycloak form after the password change").toHaveURL(new URL("/", env("SMOKE_URL")).href);
  await expect(page.getByRole("heading", { name: "Dashboard" })).toBeVisible();
  await expect(adminNav(page)).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();

  expect(await api.me().json()).toMatchObject({ roles: expect.arrayContaining(["admin"]) });

  // An Admin page that loads data from the API, not just the identity call.
  const list = page.waitForResponse(
    (r) => new URL(r.url()).pathname.startsWith("/api/v1/knowledge-bases") && r.request().method() === "GET",
  );
  await adminNav(page).getByRole("link", { name: "Knowledge Bases" }).click();
  expect((await list).status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Knowledge Bases" }).first()).toBeVisible();

  expect(api.problems).toEqual([]);
});

test("an End user signs in, lands on chat and cannot reach the Admin surface", async ({ page }) => {
  const api = watchApi(page);
  await page.goto("/");
  await keycloakSignIn(page, env("SMOKE_USER"), env("SMOKE_USER_PASSWORD"));

  await expect(page).toHaveURL(/\/chat$/);
  await expect(page.getByRole("link", { name: "Enterprise Local RAG chat" })).toBeVisible();
  await expect(adminNav(page)).toHaveCount(0);
  for (const name of ["Dashboard", "Knowledge Bases", "Applications"]) {
    await expect(page.getByRole("link", { name })).toHaveCount(0);
  }
  const me = api.me();
  const roles = (await me.json()).roles as string[];
  expect(roles).toContain("querier");
  expect(roles).not.toContain("admin");

  // The API refuses the Admin surface to this user's own token, whatever the UI shows.
  const authorization = await me.request().headerValue("authorization");
  expect(authorization).toMatch(/^Bearer /);
  const forbidden = await page.request.get("/api/v1/knowledge-bases", { headers: { authorization: authorization! } });
  expect(forbidden.status()).toBe(403);

  // Typing an Admin address: a full page load drops the in-memory session, signing in again reuses the
  // Keycloak session without a password, and the UI sends the End user back to chat.
  await page.goto("/knowledge-bases");
  await page.getByRole("button", { name: "Sign in with your company account" }).click();
  await expect(page).toHaveURL(/\/chat$/);
  await expect(adminNav(page)).toHaveCount(0);
  expect(api.problems).toEqual([]);
});
