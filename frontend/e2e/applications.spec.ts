import { expect, test, type Page } from "@playwright/test";
import { apiKey, application, CONTEXT_DEFAULTS, contextDefaults, kb, security } from "./support/admin-fixtures";
import { stubApi, type ApiStub } from "./support/api-stub";
import { captureAll } from "./support/screenshots";

const NO_CONTENT = { status: 204, headers: { "access-control-allow-origin": "*" } };

async function openAdmin(page: Page, path: string, setup?: (api: ApiStub) => void) {
  const api = await stubApi(page, "admin");
  api.respond("GET", "/api/v1/applications", [application(), application({ id: "app-empty", name: "Scratchpad", slug: "scratchpad", knowledge_bases: [] })]);
  api.respond("GET", "/api/v1/applications/:id", application());
  api.respond("GET", "/api/v1/applications/:id/api-keys", [apiKey()]);
  api.respond("GET", "/api/v1/knowledge-bases", [kb(), kb({ id: "kb-fin", name: "Finance rules", slug: "finance-rules", document_count: 5, chunk_count: 210 })]);
  api.respond("GET", "/api/v1/providers", []);
  api.respond("GET", "/api/v1/system/security", security());
  api.respond("GET", "/api/v1/applications/context-defaults", contextDefaults());
  setup?.(api);
  await page.goto(path);
  return api;
}

test.describe("the Applications list", () => {
  test("shows each Application's Knowledge Bases, model and status", async ({ page }) => {
    await openAdmin(page, "/applications");
    const table = page.getByRole("table", { name: "Applications" });
    const row = table.getByRole("row", { name: /HR policies/ });
    await expect(row).toContainText("HR handbook");
    await expect(row).toContainText("llama3.2:1b");
    await expect(row).toContainText("Active");
    await expect(table.getByRole("row", { name: /Scratchpad/ })).toContainText("No Knowledge Base");
    await captureAll(page, "applications-list");
  });

  test("names the Application in the delete confirmation and deletes it", async ({ page }) => {
    let deleted = "";
    await openAdmin(page, "/applications", (a) =>
      a.intercept("DELETE", "/api/v1/applications/:id", (route, url) => {
        deleted = url.pathname;
        return route.fulfill(NO_CONTENT);
      }),
    );
    await page.getByRole("button", { name: "Delete HR policies" }).click();
    const dialog = page.getByRole("dialog", { name: "Delete HR policies?" });
    await expect(dialog).toContainText("HR policies");
    await dialog.getByRole("button", { name: "Delete Application" }).click();
    await expect.poll(() => deleted).toBe("/api/v1/applications/app-policies");
  });

  test("says so when there are none", async ({ page }) => {
    await openAdmin(page, "/applications", (a) => a.respond("GET", "/api/v1/applications", []));
    await expect(page.getByText("No Applications yet")).toBeVisible();
    await expect(page.getByRole("link", { name: "New Application" }).first()).toBeVisible();
  });

  test("says what failed and offers a retry", async ({ page }) => {
    await openAdmin(page, "/applications", (a) => a.respond("GET", "/api/v1/applications", { detail: "Database is down" }, 500));
    await expect(page.getByRole("alert").filter({ hasText: "Database is down" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();
  });
});

test.describe("creating an Application", () => {
  test("on one page, with a live summary, and lands on its API key", async ({ page }) => {
    let posted: Record<string, unknown> = {};
    const api = await openAdmin(page, "/applications/new");
    api.respondWith(
      "POST",
      "/api/v1/applications",
      (_url, req) => {
        posted = req.body as Record<string, unknown>;
        return { ...application({ id: "app-new", name: "Finance desk", slug: "finance-desk" }), api_key: "rag_live_TESTKEY_once_only" };
      },
      201,
    );
    api.respond("GET", "/api/v1/applications/app-new", application({ id: "app-new", name: "Finance desk", slug: "finance-desk" }));
    api.respond("GET", "/api/v1/applications/app-new/api-keys", [apiKey({ application_id: "app-new" })]);

    const summary = page.getByRole("complementary", { name: "Summary" });
    await expect(summary.getByRole("button", { name: "Create Application" })).toBeDisabled();
    await expect(summary).toContainText("has no Knowledge Base yet");

    await page.getByLabel("Name", { exact: true }).fill("Finance desk");
    await expect(summary).toContainText("finance-desk");
    await page.getByRole("checkbox", { name: /Finance rules/ }).check();
    await expect(summary).toContainText("5 Documents in 1 Knowledge Base");
    await expect(page.getByLabel("Retrieval mode")).toHaveCount(0);
    await expect(page.getByLabel("Passages used (top K)")).toHaveCount(0);
    await page.getByLabel("System prompt (optional)").fill("Answer briefly.");
    await expect(summary).toContainText("Custom");
    await captureAll(page, "applications-new");

    await summary.getByRole("button", { name: "Create Application" }).click();
    await expect(page.getByTestId("new-api-key")).toHaveText("rag_live_TESTKEY_once_only");
    await expect(page.getByText("It is shown only once")).toBeVisible();
    expect(posted).toMatchObject({ name: "Finance desk", knowledge_base_ids: ["kb-fin"], system_prompt: "Answer briefly." });
    expect(posted).not.toHaveProperty("retrieval_mode");
    expect(posted).not.toHaveProperty("top_k");
  });

  test("records the model's Context window when one is given", async ({ page }) => {
    let posted: Record<string, unknown> = {};
    const api = await openAdmin(page, "/applications/new");
    api.respondWith("POST", "/api/v1/applications", (_url, req) => {
      posted = req.body as Record<string, unknown>;
      return application({ id: "app-new" });
    }, 201);
    api.respond("GET", "/api/v1/applications/app-new", application({ id: "app-new" }));

    await page.getByLabel("Name", { exact: true }).fill("Big model");
    await page.getByLabel("Context window (tokens)").fill("131072");
    await page.getByRole("button", { name: "Create Application" }).click();
    await expect.poll(() => posted.context_window).toBe(131072);
  });

  test("refuses a name that is already taken", async ({ page }) => {
    await openAdmin(page, "/applications/new");
    await page.getByLabel("Name", { exact: true }).fill("HR policies");
    await expect(page.getByRole("alert").filter({ hasText: "already exists" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Create Application" })).toBeDisabled();
  });
});

test.describe("an Application's detail page", () => {
  test("has Overview, Knowledge Bases, Test and API access tabs, and no Retrieval tab", async ({ page }) => {
    await openAdmin(page, "/applications/app-policies");
    await expect(page.getByRole("heading", { name: "HR policies" })).toBeVisible();
    for (const name of ["Overview", "Knowledge Bases", "Test", "API access"]) {
      await expect(page.getByRole("tab", { name })).toBeVisible();
    }
    await expect(page.getByRole("heading", { name: "Readiness" })).toBeVisible();
    await captureAll(page, "application-overview");

    await expect(page.getByRole("tab", { name: "Retrieval" })).toHaveCount(0);
    await expect(page.getByText("Hybrid (keyword and meaning)")).toHaveCount(0);
  });

  test("saves a changed name and attached Knowledge Bases", async ({ page }) => {
    const patches: Record<string, unknown>[] = [];
    await openAdmin(page, "/applications/app-policies", (a) =>
      a.respondWith("PATCH", "/api/v1/applications/:id", (_url, req) => {
        patches.push(req.body as Record<string, unknown>);
        return application();
      }),
    );
    await page.getByLabel("Name", { exact: true }).fill("People policies");
    await page.getByRole("button", { name: "Save changes" }).click();
    await expect(page.getByText("Application saved")).toBeVisible();
    expect(patches[0]).toMatchObject({ name: "People policies" });

    await page.getByRole("tab", { name: "Knowledge Bases" }).click();
    await page.getByRole("checkbox", { name: /Finance rules/ }).check();
    await page.getByRole("button", { name: "Save Knowledge Bases" }).click();
    await expect.poll(() => patches.length).toBe(2);
    expect(patches[1]).toEqual({ knowledge_base_ids: ["kb-hr", "kb-fin"] });
  });

  test("saves a changed Context window and clears it when blank", async ({ page }) => {
    const patches: Record<string, unknown>[] = [];
    const recorded = application();
    recorded.model_configuration.context_window = 32768;
    await openAdmin(page, "/applications/app-policies", (a) => {
      a.respond("GET", "/api/v1/applications/:id", recorded);
      a.respondWith("PATCH", "/api/v1/applications/:id", (_url, req) => {
        patches.push(req.body as Record<string, unknown>);
        return recorded;
      });
    });
    const field = page.getByLabel("Context window (tokens)");
    await expect(field).toHaveValue("32768");
    await expect(page.getByText(/Ollama is told it with each request/)).toBeVisible();

    await field.fill("65536");
    await page.getByRole("button", { name: "Save changes" }).click();
    await expect.poll(() => patches[0]?.context_window).toBe(65536);

    await field.fill("");
    await page.getByRole("button", { name: "Save changes" }).click();
    await expect.poll(() => patches.length).toBe(2);
    expect(patches[1].context_window).toBeNull();
  });

  test("shows why a Context window was refused", async ({ page }) => {
    const detail = "The Context window must be between 1 and 262144 tokens (CONTEXT__MAX_WINDOW).";
    await openAdmin(page, "/applications/app-policies", (a) => a.respond("PATCH", "/api/v1/applications/:id", { detail }, 422));
    await page.getByLabel("Context window (tokens)").fill("999999");
    await page.getByRole("button", { name: "Save changes" }).click();
    await expect(page.getByRole("alert").filter({ hasText: "CONTEXT__MAX_WINDOW" })).toBeVisible();
  });

  test("the Test tab answers a question and shows Citations and retrieval detail", async ({ page }) => {
    await openAdmin(page, "/applications/app-policies?tab=test", (a) =>
      a.respond("POST", "/api/v1/applications/:id/ask", {
        query: "How much leave?",
        answer: "You get **25 days** of leave.",
        sources: [{ document_id: "doc-leave", document_title: "Leave policy", chunk_text: "Full-time employees receive 25 days.", score: 0.8123, section_title: "Annual leave" }],
        chunks_used: 1,
      }),
    );
    await page.getByLabel("Test question").fill("How much leave?");
    await page.getByRole("button", { name: "Ask" }).click();
    await expect(page.getByText("25 days", { exact: true })).toBeVisible();
    const detail = page.getByRole("list", { name: "Citations" });
    await expect(detail).toContainText("Leave policy");
    await expect(detail).toContainText("Annual leave");
    await expect(detail).toContainText("score 0.812");
    await expect(page.getByText(/Retrieval detail: 1 source, 1 passage used/)).toBeVisible();
    await captureAll(page, "application-test");
  });

  test("the Test tab shows a plain error when the Application cannot answer", async ({ page }) => {
    await openAdmin(page, "/applications/app-policies?tab=test", (a) => a.respond("POST", "/api/v1/applications/:id/ask", { detail: "The model is not answering." }, 503));
    await page.getByLabel("Test question").fill("Anything");
    await page.getByRole("button", { name: "Ask" }).click();
    await expect(page.getByRole("alert").filter({ hasText: "The model is not answering." })).toBeVisible();
  });

  test("says so when the Application cannot be loaded", async ({ page }) => {
    await openAdmin(page, "/applications/missing", (a) => a.respond("GET", "/api/v1/applications/:id", { detail: "Application not found" }, 404));
    await expect(page.getByRole("alert").filter({ hasText: "Application not found" })).toBeVisible();
  });
});

test.describe("API access", () => {
  test("creates a key, shows it once with a warning and a copy control, then never again", async ({ page, context }) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    let named: unknown;
    await openAdmin(page, "/applications/app-policies?tab=api", (a) =>
      a.respondWith(
        "POST",
        "/api/v1/applications/:id/api-keys",
        (_url, req) => {
          named = req.body;
          return { ...apiKey({ id: "key-2", name: "Wiki bot", key_last4: "77aa" }), key: "rag_live_wikibot_SECRET" };
        },
        201,
      ),
    );
    await expect(page.getByRole("table", { name: "Active API keys" })).toContainText("rag_live_ab…9f2c");

    await page.getByLabel("Key name (optional)").fill("Wiki bot");
    await page.getByRole("button", { name: "Create key" }).click();
    await expect(page.getByTestId("new-api-key")).toHaveText("rag_live_wikibot_SECRET");
    await expect(page.getByText("Copy your new API key now. It is shown only once.")).toBeVisible();
    expect(named).toEqual({ name: "Wiki bot" });

    await page.getByRole("button", { name: "Copy key" }).click();
    await expect(page.getByText("Copied").first()).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("rag_live_wikibot_SECRET");
    await captureAll(page, "application-api-access");

    await page.getByRole("button", { name: "I have saved it" }).click();
    await expect(page.getByText("rag_live_wikibot_SECRET")).toHaveCount(0);
    await page.reload();
    await expect(page.getByText("rag_live_wikibot_SECRET")).toHaveCount(0);
  });

  test("offers code samples for the OpenAI-compatible endpoint", async ({ page }) => {
    await openAdmin(page, "/applications/app-policies?tab=api");
    await expect(page.getByText("/v1/chat/completions").first()).toBeVisible();
    await expect(page.locator("pre").first()).toContainText('"model": "hr-policies"');
    await page.getByRole("tab", { name: "Python" }).click();
    await expect(page.locator("pre").first()).toContainText("from openai import OpenAI");
    await page.getByRole("tab", { name: "TypeScript" }).click();
    await expect(page.locator("pre").first()).toContainText('import OpenAI from "openai"');
  });

  test("rotates a key after confirming, and revokes one", async ({ page }) => {
    let revoked = "";
    await openAdmin(page, "/applications/app-policies?tab=api", (a) => {
      a.respond("POST", "/api/v1/applications/:id/api-keys/:id/rotate", { ...apiKey({ key_last4: "0001" }), key: "rag_live_ROTATED" });
      a.intercept("DELETE", "/api/v1/applications/:id/api-keys/:id", (route, url) => {
        revoked = url.pathname;
        return route.fulfill(NO_CONTENT);
      });
    });
    await page.getByRole("button", { name: /Rotate key rag_live_ab/ }).click();
    await expect(page.getByRole("dialog", { name: "Rotate this key?" })).toContainText("stops working at once");
    await page.getByRole("dialog").getByRole("button", { name: "Rotate key" }).click();
    await expect(page.getByTestId("new-api-key")).toHaveText("rag_live_ROTATED");

    await page.getByRole("button", { name: /Revoke key rag_live_ab/ }).click();
    await page.getByRole("dialog", { name: "Revoke this key?" }).getByRole("button", { name: "Revoke key" }).click();
    await expect.poll(() => revoked).toBe("/api/v1/applications/app-policies/api-keys/key-1");
  });

  test("says so when there are no keys", async ({ page }) => {
    await openAdmin(page, "/applications/app-policies?tab=api", (a) => a.respond("GET", "/api/v1/applications/:id/api-keys", []));
    await expect(page.getByText("No active keys")).toBeVisible();
  });

  test("says what failed when keys cannot be loaded", async ({ page }) => {
    await openAdmin(page, "/applications/app-policies?tab=api", (a) => a.respond("GET", "/api/v1/applications/:id/api-keys", { detail: "Keys unavailable" }, 500));
    await expect(page.getByRole("alert").filter({ hasText: "Keys unavailable" })).toBeVisible();
  });
});

test.describe("the Context section", () => {
  const preview = (page: Page) => page.getByTestId("context-preview");

  test("starts a new Application from the operator's defaults, previews the budget and sends only what was changed", async ({ page }) => {
    let posted: Record<string, unknown> = {};
    const api = await openAdmin(page, "/applications/new");
    api.respondWith("POST", "/api/v1/applications", (_url, req) => {
      posted = req.body as Record<string, unknown>;
      return application({ id: "app-new" });
    }, 201);
    api.respond("GET", "/api/v1/applications/app-new", application({ id: "app-new" }));

    await expect(page.getByLabel("Usable share of the window (%)")).toHaveValue("60");
    await expect(page.getByLabel("Passages (%)")).toHaveValue("50");
    await expect(page.getByLabel("History (%)")).toHaveValue("30");
    await expect(page.getByLabel("Attachments (%)")).toHaveValue("20");
    await expect(page.getByLabel("Minimum passages")).toHaveValue("3");
    await expect(page.getByLabel("History handling")).toHaveValue("summary");
    await expect(page.getByRole("switch", { name: "Rewrite follow-up questions" })).toBeChecked();
    await expect(preview(page)).toContainText("8K window → 4.8K usable → 2.4K passages / 1.4K history / 983 Attachments");

    await page.getByLabel("Context window (tokens)").fill("262144");
    await expect(preview(page)).toContainText("256K window → 154K usable → 77K passages / 46K history / 31K Attachments");

    await page.getByLabel("Name", { exact: true }).fill("Chatty");
    await page.getByLabel("Passages (%)").fill("20");
    await page.getByLabel("History (%)").fill("60");
    await expect(preview(page)).toContainText("154K usable → 31K passages / 92K history / 31K Attachments");
    await page.getByLabel("History handling").selectOption("window");
    await page.getByRole("button", { name: "Create Application" }).click();

    await expect.poll(() => posted.context).toEqual({ passages_share: 20, history_share: 60, history_mode: "window" });
  });

  test("an Application that changes nothing sends no Context settings", async ({ page }) => {
    let posted: Record<string, unknown> = {};
    const api = await openAdmin(page, "/applications/new");
    api.respondWith("POST", "/api/v1/applications", (_url, req) => {
      posted = req.body as Record<string, unknown>;
      return application({ id: "app-new" });
    }, 201);
    api.respond("GET", "/api/v1/applications/app-new", application({ id: "app-new" }));

    await page.getByLabel("Name", { exact: true }).fill("Plain");
    await page.getByRole("button", { name: "Create Application" }).click();
    await expect.poll(() => posted.name).toBe("Plain");
    expect(posted).not.toHaveProperty("context");
  });

  test("an existing Application shows its own settings, saves a change and shows it after a reload", async ({ page }) => {
    let current = application({ context: { ...CONTEXT_DEFAULTS, usable_fraction: 0.5, min_passages: 5, follow_up_rewrite: false } });
    current.model_configuration.context_window = 32768;
    const patches: Record<string, unknown>[] = [];
    await openAdmin(page, "/applications/app-policies", (a) => {
      a.respondWith("GET", "/api/v1/applications/:id", () => current);
      a.respondWith("PATCH", "/api/v1/applications/:id", (_url, req) => {
        const body = req.body as Record<string, unknown>;
        patches.push(body);
        current = { ...current, context: { ...current.context, ...(body.context as object) } };
        return current;
      });
    });

    await expect(page.getByLabel("Usable share of the window (%)")).toHaveValue("50");
    await expect(page.getByLabel("Minimum passages")).toHaveValue("5");
    await expect(page.getByRole("switch", { name: "Rewrite follow-up questions" })).not.toBeChecked();
    await expect(preview(page)).toContainText("32K window → 16K usable → 8K passages / 4.8K history / 3.2K Attachments");

    await page.getByLabel("Context window (tokens)").fill("");
    await expect(preview(page)).toContainText("8K window → 4K usable");
    await page.getByLabel("Context window (tokens)").fill("32768");
    await page.getByLabel("Minimum passages").fill("8");
    await page.getByRole("button", { name: "Save changes" }).click();
    await expect.poll(() => patches[0]?.context).toEqual({ min_passages: 8 });

    await page.reload();
    await expect(page.getByLabel("Minimum passages")).toHaveValue("8");
    await expect(page.getByLabel("Usable share of the window (%)")).toHaveValue("50");
  });

  test("shows the API's message when a value is beyond an operator cap", async ({ page }) => {
    const detail = "The usable fraction must be above 0 and at most 0.9 (CONTEXT__MAX_USABLE_FRACTION).";
    await openAdmin(page, "/applications/app-policies", (a) => a.respond("PATCH", "/api/v1/applications/:id", { detail }, 422));

    await page.getByLabel("Usable share of the window (%)").fill("95");
    await page.getByRole("button", { name: "Save changes" }).click();

    await expect(page.getByRole("alert").filter({ hasText: "CONTEXT__MAX_USABLE_FRACTION" })).toBeVisible();
  });

  test("refuses a split that makes no sense, inline, before anything is sent", async ({ page }) => {
    const api = await openAdmin(page, "/applications/app-policies");
    const save = page.getByRole("button", { name: "Save changes" });

    await page.getByLabel("Passages (%)").fill("-10");
    await expect(page.getByText("Passages, history and Attachments must each be 0–100 and add up to 100.")).toBeVisible();
    await expect(save).toBeDisabled();

    for (const share of ["Passages (%)", "History (%)", "Attachments (%)"]) await page.getByLabel(share).fill("0");
    await expect(page.getByText(/add up to 100/)).toBeVisible();
    await expect(save).toBeDisabled();

    await page.getByLabel("Passages (%)").fill("100");
    await expect(page.getByText(/add up to 100/)).toHaveCount(0);
    await expect(save).toBeEnabled();

    // An empty minimum would quietly save as zero, leaving answers nothing to ground on.
    await page.getByLabel("Minimum passages").fill("");
    await expect(page.getByText("Minimum passages must be a whole number, 0 or more.")).toBeVisible();
    await expect(save).toBeDisabled();
    await page.getByLabel("Minimum passages").fill("2");
    await expect(save).toBeEnabled();
    expect(api.calls.filter((c) => c.startsWith("PATCH"))).toEqual([]);
  });
});
