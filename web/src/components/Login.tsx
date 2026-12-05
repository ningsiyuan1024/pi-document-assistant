"use client";

import { useEffect, useState } from "react";
import { login, loginOptions, setToken, type User } from "@/lib/api";
import Icon from "./Icon";
import styles from "./Login.module.css";

const DEMOS = [
  { type: "文档读者", user: "student", pass: "student123", desc: "提问、查看来源和历史会话", icon: "chat" as const },
  { type: "部门管理员", user: "jwc_admin", pass: "admin123", desc: "部门文档、审核与局部进化", icon: "building" as const },
  { type: "超级管理员", user: "admin", pass: "admin123", desc: "全局治理、Loop 与策略实验", icon: "shield" as const },
];

export default function Login({ onLogin }: { onLogin: (user: User) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const [demoAccounts, setDemoAccounts] = useState(false);
  useEffect(() => {
    let active = true;
    loginOptions()
      .then(options => { if (active) setDemoAccounts(options.demo_accounts); })
      .catch(() => {});
    return () => { active = false; };
  }, []);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setError(""); setBusy(true);
    try {
      const res = await login(username.trim(), password);
      setToken(res.token); onLogin(res.user);
    } catch (err) { setError(String(err instanceof Error ? err.message : err)); }
    finally { setBusy(false); }
  }

  return (
    <div className={styles.wrap}>
      <div className={styles.ambientOne} /><div className={styles.ambientTwo} />
      <section className={styles.story}>
        <div className={styles.wordmark}><span className={styles.seal}>文</span><span>文枢 WENSHU</span></div>
        <h1>文档助手</h1>
        <p className={styles.lead}>就手册、指南或团队资料提问，查看回答所引用的原文。</p>
      </section>

      <section className={styles.loginSide}>
        <form className={styles.card} onSubmit={submit}>
          <div className={styles.mobileBrand}><span className={styles.seal}>文</span> 文枢</div>
          <div className={styles.cardHead}>
            <span className={styles.kicker}>WELCOME BACK</span>
            <h2>登录工作区</h2>
            <p>系统会依据账号权限进入对应工作台</p>
          </div>
          <label className={styles.field}><span>账号</span><div className={styles.inputWrap}><Icon name="agent" size={17}/><input value={username} onChange={e => setUsername(e.target.value)} placeholder="请输入账号" autoFocus /></div></label>
          <label className={styles.field}><span>密码</span><div className={styles.inputWrap}><Icon name="shield" size={17}/><input type="password" value={password} onChange={e => setPassword(e.target.value)} placeholder="请输入密码" /></div></label>
          {error && <div className={styles.error}>{error}</div>}
          <button className={styles.submit} type="submit" disabled={busy}>{busy ? <><span className={styles.spinner}/>正在验证</> : <>登录 <Icon name="arrow" size={17}/></>}</button>
          {demoAccounts && <>
          <div className={styles.divider}><span>填入演示账号</span></div>
          <div className={styles.demoList}>{DEMOS.map(d => <button key={d.user} type="button" className={styles.demo} onClick={() => { setUsername(d.user); setPassword(d.pass); setError(""); }}>
            <span className={styles.demoIcon}><Icon name={d.icon} size={17}/></span><span><b>{d.type}</b><small>{d.desc}</small></span><code>{d.user}</code>
          </button>)}</div>
          </>}
        </form>
      </section>
    </div>
  );
}
