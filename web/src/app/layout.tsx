import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "文枢 · 文档助手",
  description: "面向手册、指南和团队资料的文档检索与问答工具",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
