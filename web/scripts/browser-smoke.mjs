import { expect, test } from "@playwright/test";

test("reader signs in, clarifies the model and opens the source in chat and history", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: /文档读者/ }).click();
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await expect(page.getByRole("heading", { name: "想从文档里查什么？" })).toBeVisible();
  await page.getByRole("button", { name: /我的长期记忆/ }).click();
  await expect(page.getByRole("heading", { name: "我的长期记忆" })).toBeVisible();
  await page.getByRole("button", { name: "×", exact: true }).click();

  const input = page.getByPlaceholder("输入关于文档的问题…");
  await input.fill("随机附带的电池是什么型号？");
  await input.press("Enter");
  const clarification = page.getByRole("article").filter({ hasText: "请问设备型号是什么？" });
  await expect(clarification).toContainText("需要补充信息");
  await expect(clarification.locator("details")).toHaveCount(0);

  await input.fill("Demo-A10");
  await input.press("Enter");
  const answer = page.getByRole("article").filter({ hasText: "原文摘录 · 未经模型校验" });
  await expect(answer).toContainText("Cell-28");
  await expect(answer).not.toContainText("Cell-14");
  await answer.locator("summary").click();
  await expect(answer.locator("details[open] p")).toHaveText(/随机附带的电池型号是 Cell-28/);

  await page.getByRole("button", { name: "开启新会话" }).click();
  await page.getByText("随机附带的电池是什么型号？", { exact: true }).click();
  await expect(answer).toContainText("Cell-28");
  await answer.locator("summary").click();
  await expect(answer.locator("details[open] p")).toContainText("Cell-28");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2)).toBeTruthy();
});


test("login form remains available when the server disables demo accounts", async ({ page }) => {
  await page.route("**/api/v1/auth/options", route => route.fulfill({
    json: { code: 0, message: "ok", data: { demo_accounts: false } },
  }));
  const options = page.waitForResponse(response => response.url().endsWith("/api/v1/auth/options"));
  await page.goto("/");
  await options;
  await expect(page.getByPlaceholder("请输入账号")).toBeVisible();
  await expect(page.getByPlaceholder("请输入密码")).toBeVisible();
  await expect(page.getByRole("button", { name: "登录", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /文档读者|部门管理员|超级管理员/ })).toHaveCount(0);
});
