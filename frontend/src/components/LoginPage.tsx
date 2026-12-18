import { useMemo, useState } from "react";
import type { AuthSession } from "../auth";
import { saveAuthSession, validAuthSession } from "../auth";
import { BrandMark } from "./common/BrandMark";
import { Icon } from "./ui/Icon";
import { LanguageSwitch } from "../i18n/LanguageSwitch";

const API_BASE = import.meta.env.VITE_API_BASE || "";
type Screen = "login" | "register";

interface LoginPageProps {
  logoutPending?: boolean;
  onLogin: (session: AuthSession) => void;
}

async function readJsonResponse(res: Response) {
  const text = await res.text();
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return { detail: text };
  }
}

function errorMessage(data: unknown, fallback: string) {
  if (!data || typeof data !== "object") return fallback;
  const detail = (data as { detail?: unknown }).detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => item && typeof item === "object" && "msg" in item ? String((item as { msg: unknown }).msg) : String(item)).join(" / ");
  }
  return detail ? JSON.stringify(detail) : fallback;
}

function isPhoneReady(phone: string) {
  return phone.replace(/[\s-]/g, "").length >= 6;
}

function isAdminAccount(phone: string) {
  return phone.trim().toLowerCase() === "admin";
}

export function LoginPage({ onLogin, logoutPending }: LoginPageProps) {
  const [screen, setScreen] = useState<Screen>("login");
  const [phone, setPhone] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const passwordMismatch = screen === "register" && Boolean(password && confirmPassword && password !== confirmPassword);
  const canSubmit = useMemo(() => {
    if (loading) return false;
    if (screen === "login") return (isAdminAccount(phone) || isPhoneReady(phone)) && password.length > 0;
    return isPhoneReady(phone) && !isAdminAccount(phone) && password.length >= 8 && password === confirmPassword && inviteCode.trim().length > 0;
  }, [confirmPassword, inviteCode, loading, password, phone, screen]);

  const switchScreen = (nextScreen: Screen) => {
    setScreen(nextScreen);
    setError(null);
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!canSubmit) return;
    setLoading(true);
    setError(null);
    try {
      const endpoint = screen === "register" ? "/api/auth/register/invite" : "/api/auth/login/password";
      const body = screen === "register"
        ? { phone: phone.trim(), invite_code: inviteCode.trim(), password }
        : { phone: phone.trim(), password };
      const res = await fetch(`${API_BASE}${endpoint}`, {
        method: "POST", signal: AbortSignal.timeout(20000),
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await readJsonResponse(res);
      if (!res.ok) throw new Error(errorMessage(data, "操作失败，请稍后重试"));
      if (!validAuthSession(data)) throw new TypeError();
      saveAuthSession(data);
      onLogin(data);
    } catch (err) {
      if (err instanceof TypeError || err instanceof DOMException) {
        setError(screen === "register" ? "注册结果未确认，请检查网络后先尝试登录" : "登录未确认，请检查网络后重试");
      } else setError(err instanceof Error ? err.message : "操作失败，请稍后重试");
    } finally {
      setLoading(false);
    }
  };

  return (
    <main className="ww-auth-shell">
      <LanguageSwitch className="workspace-button ww-auth-language" />
      <div className="ww-login-wrap">
        <BrandMark
          className="ww-login-brand"
          description="参数化建模工作台"
          descriptionClassName="type-body text-[var(--muted)]"
          nameAs="h1"
          nameClassName="type-display-heading"
          size="login"
        />

        <form className="ww-login-card" onSubmit={submit}>
          <div>
            <h2 className="type-page-heading text-[var(--ink)]">进入工作台</h2>
            <p className="mt-1 type-body text-[var(--muted)]">登录后生成、检查并导出 CAD 模型。</p>
          </div>

          <div aria-label="账号操作" className="ww-login-tabs" role="tablist">
            <button aria-selected={screen === "login"} className={screen === "login" ? "is-active" : ""} onClick={() => switchScreen("login")} disabled={loading} role="tab" type="button">登录</button>
            <button aria-selected={screen === "register"} className={screen === "register" ? "is-active" : ""} onClick={() => switchScreen("register")} disabled={loading} role="tab" type="button">邀请码注册</button>
          </div>

          {logoutPending && <p role="status">已在本机退出，服务器端的退出状态尚未确认。</p>}
          <fieldset className="space-y-4 min-w-0" disabled={loading}>
            <label className="block" htmlFor="account">
              <span className="ww-field-label">手机号或管理员账号</span>
              <input autoComplete="username" className="ww-field" id="account" inputMode={isAdminAccount(phone) ? "text" : "tel"} name="username" onChange={(event) => setPhone(event.target.value)} placeholder="手机号" required type="text" value={phone} />
            </label>

            <label className="block" htmlFor="password">
              <span className="ww-field-label">{screen === "register" ? "设置密码" : "密码"}</span>
              <span className="relative block">
                <input autoComplete={screen === "register" ? "new-password" : "current-password"} className="ww-field ww-field--suffix" id="password" minLength={screen === "register" ? 8 : undefined} name="password" onChange={(event) => setPassword(event.target.value)} placeholder={screen === "register" ? "至少 8 位" : "输入密码"} required type={showPassword ? "text" : "password"} value={password} />
                <button aria-label={showPassword ? "隐藏密码" : "显示密码"} className="icon-button absolute right-0.5 top-0.5 text-[var(--muted)] hover:text-[var(--ink)]" onClick={() => setShowPassword((value) => !value)} title={showPassword ? "隐藏密码" : "显示密码"} type="button"><Icon name={showPassword ? "eye-off" : "eye"} size={18} /></button>
              </span>
              {screen === "register" && <span className="mt-1 block type-body text-[var(--muted)]">至少 8 位字符。</span>}
            </label>

            {screen === "register" && (
              <>
                <label className="block" htmlFor="confirm-password">
                  <span className="ww-field-label">确认密码</span>
                  <input aria-invalid={passwordMismatch} autoComplete="new-password" aria-describedby={passwordMismatch ? "password-mismatch" : undefined} className="ww-field" id="confirm-password" name="confirm-password" onChange={(event) => setConfirmPassword(event.target.value)} required type={showPassword ? "text" : "password"} value={confirmPassword} />
                  {passwordMismatch && <span id="password-mismatch" className="mt-1 block type-body text-red-600">两次输入的密码不一致。</span>}
                </label>
                <label className="block" htmlFor="invite-code">
                  <span className="ww-field-label">邀请码</span>
                  <input autoComplete="off" className="ww-field uppercase" id="invite-code" name="invite-code" onChange={(event) => setInviteCode(event.target.value)} placeholder="输入已发放的邀请码" required value={inviteCode} />
                </label>
              </>
            )}
          </fieldset>

          <div aria-live="polite">
            {error && <div className="rounded-md border border-red-200 bg-red-50 px-3 py-2 type-body text-red-700" role="alert">{error}</div>}
          </div>

          <button className="workspace-button workspace-button--primary min-h-11 w-full" disabled={!canSubmit} type="submit">
            {loading && <span className="h-4 w-4 animate-spin rounded-full border-2 border-white border-t-transparent" />}
            {loading ? "正在处理" : screen === "register" ? "注册并登录" : "登录"}
          </button>
        </form>
      </div>
    </main>
  );
}
