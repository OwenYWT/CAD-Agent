import { lazy, Suspense, useEffect, useState } from "react";
import type { AuthSession, AuthUser } from "./auth";
import { clearAuthSession, fetchAuthConfig, fetchCurrentUser, getAuthToken, getAuthUser, LOCAL_DEV_USER, logoutAuthSession, onSessionCleared } from "./auth";
import ErrorBoundary from "./components/ErrorBoundary";
import { LoginPage } from "./components/LoginPage";
import { BrandMark } from "./components/common/BrandMark";
import { LanguageSwitch } from "./i18n/LanguageSwitch";
import { useSessionStore } from "./stores/sessionStore";

const EngineeringWorkspace = lazy(() => import("./components/workspace/EngineeringWorkspace"));
const SharedDocumentWorkspace = lazy(() => import("./components/workspace/SharedDocumentWorkspace"));

function WorkspaceStatus({message,retry}: {message:string;retry?:()=>void}) {
  return <main aria-busy={!retry} className="ww-auth-shell">
    <LanguageSwitch className="workspace-button ww-auth-language"/>
    <section className="ww-auth-status-card">
      <BrandMark nameAs="h1" size="login"/>
      {!retry && <span aria-hidden className="ww-auth-spinner"/>}
      <p role={retry ? "alert" : "status"}>{message}</p>
      {retry && <button type="button" className="workspace-button" onClick={retry}>重新连接</button>}
    </section>
  </main>;
}

function App() {
  const [authUser, setAuthUser] = useState<AuthUser | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [attempt,retry] = useState(0);
  const [logoutPending,setLogoutPending] = useState(false);
  const [authIssue,setAuthIssue] = useState("");
  const [authDisabled, setAuthDisabled] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const bootstrapAuth = async () => {
      const config = await fetchAuthConfig();
      if (cancelled) return;
      if (!config || typeof config.auth_disabled !== "boolean") {
        setAuthIssue("暂时无法确认登录方式，请检查网络后重试");
        return;
      }
      const disabled = config.auth_disabled;
      setAuthDisabled(disabled);
      if (disabled) {
        if (getAuthToken() || getAuthUser()) clearAuthSession();
        setAuthUser(LOCAL_DEV_USER);
      } else if (getAuthUser()) {
        const user = await fetchCurrentUser();
        if (cancelled) return;
        if (!user && getAuthToken()) {
          setAuthIssue("暂时无法恢复登录状态，请检查连接后重试");
          return;
        }
        setAuthUser(user);
      }
      if (!cancelled) setAuthChecked(true);
    };
    void bootstrapAuth();
    return () => { cancelled = true; };
  }, [attempt]);

  useEffect(
    () => onSessionCleared(() => {
      if (!authDisabled) useSessionStore.getState().bindOwner(null);
      setAuthUser(authDisabled ? LOCAL_DEV_USER : null);
    }, authDisabled ? undefined : authUser?.id),
    [authDisabled, authUser?.id],
  );

  const handleLogout = async () => {
    if (authDisabled) {
      setAuthUser(LOCAL_DEV_USER);
      return;
    }
    if (!authUser) return;
    const confirmed = await logoutAuthSession(authUser.id);
    if (!getAuthToken()) {
      setLogoutPending(!confirmed);
      setAuthUser(null);
    }
  };

  if (authIssue) return <WorkspaceStatus message={authIssue} retry={()=>{setAuthIssue("");retry(n=>n+1);}}/>;
  if (!authChecked && !authUser) return <WorkspaceStatus message="正在检查登录状态…"/>;

  if (!authUser) {
    return <LoginPage logoutPending={logoutPending} onLogin={(session: AuthSession) => {
      setLogoutPending(false);
      setAuthUser(session.user);
    }} />;
  }

  return <ErrorBoundary><Suspense fallback={<WorkspaceStatus message="正在加载工作区…"/>}>
    {new URLSearchParams(window.location.search).has("document")
      ? <SharedDocumentWorkspace />
      : <EngineeringWorkspace onLogout={handleLogout} onUserUpdate={setAuthUser} user={authUser} />}
  </Suspense></ErrorBoundary>;
}

export default App;
