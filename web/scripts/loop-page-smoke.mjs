import { expect, test } from "@playwright/test";

for (const role of ["部门管理员", "超级管理员"]) {
  test(`${role} opens six admin panels with the appropriate controls`, async ({ page }) => {
    const isSuper = role === "超级管理员";
    await page.goto("/");
    await page.getByRole("button", { name: new RegExp(role) }).click();
    await page.getByRole("button", { name: "登录", exact: true }).click();
    await expect(page.getByText(isSuper ? "超级管理空间" : "部门治理空间", { exact: true })).toBeVisible();

    const tabs = [
      ["态势总览", /Loop 渐进退出/], ["知识资产", /部门与文档管理/],
      ["可信审核", /审核中心/], ["进化 Loop", /反馈如何改变下一轮行为/],
      ["记忆与实验", /文档来源/], ["Agent 网络", /部门子 Agent 可视化/],
    ];
    const openTab = name => page.getByRole("navigation").getByRole("button", { name: new RegExp(name) }).click();
    for (const [tab, heading] of tabs) {
      await openTab(tab);
      await expect(page.getByRole("main").getByRole("heading", { name: heading })).toBeVisible();
      if (tab === "知识资产") {
        await expect(page.getByRole("heading", { name: "新建部门" })).toHaveCount(isSuper ? 1 : 0);
      }
      if (tab === "进化 Loop") {
        const trigger = page.getByRole("button", { name: /触发新一轮 Loop/ });
        await expect(trigger).toHaveCount(isSuper ? 1 : 0);
        if (isSuper) {
          const skill = page.getByRole("article").filter({ hasText: "极端天气安全响应" });
          await expect(skill).toContainText("执行工作流");
          await trigger.click();
          await expect(page.getByText(/LOOP JOB ·/)).toBeVisible();
        }
      }
    }
    if (isSuper) {
      await openTab("进化 Loop");
      await expect(page.getByText("最近 Loop 运行记录")).toBeVisible();
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2)).toBeTruthy();
  });
}
