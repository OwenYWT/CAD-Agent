import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { refreshAuthSession, validAuthSession, logoutAuthSession, authFetch, deleteAuthAccount, getAuthToken, saveAuthSession, LOCAL_DEV_USER } from "../src/auth.ts";

beforeEach(t => {
  const storage = new Map<string, string>();
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const previousStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "window", {configurable: true, value: {location: {search: ""}}});
  Object.defineProperty(globalThis, "localStorage", {configurable: true, value: {
    getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string,v: string) => storage.set(k,v),
    removeItem: (k: string) => storage.delete(k),
  }});
  t.after(() => {
    if (previousWindow) Object.defineProperty(globalThis, "window", previousWindow); else Reflect.deleteProperty(globalThis, "window");
    if (previousStorage) Object.defineProperty(globalThis, "localStorage", previousStorage); else Reflect.deleteProperty(globalThis, "localStorage");
  });
});

test("a late 401 can only clear the bearer used by that request", async t => {
  let finish!: (response: Response) => void;
  t.mock.method(globalThis, "fetch", () => new Promise<Response>(resolve => { finish = resolve; }));
  saveAuthSession({token: "first", user: LOCAL_DEV_USER});
  const pending = authFetch("/api/auth/me");
  saveAuthSession({token: "refreshed", user: LOCAL_DEV_USER});
  finish(new Response(null, {status: 401}));
  await pending;
  assert.equal(getAuthToken(), "refreshed");
  const rejected = authFetch("/api/auth/me");
  finish(new Response(null, {status: 401}));
  await rejected;
  assert.equal(getAuthToken(), null);
});

test("account deletion keeps a live session and reconciles a lost receipt", async t => {
  saveAuthSession({token: "active", user: LOCAL_DEV_USER});
  const request = t.mock.method(globalThis, "fetch", async () => new Response("Account protected", {status: 400}));
  await assert.rejects(deleteAuthAccount(LOCAL_DEV_USER.id), /Account protected/);
  assert.equal(getAuthToken(), "active");

  let exists = true;
  request.mock.mockImplementation(async (input, init) => {
    if (init?.method === "DELETE") throw new TypeError("Connection lost");
    assert.ok(String(input).endsWith("/api/auth/me"));
    return exists ? Response.json({user: LOCAL_DEV_USER}) : new Response(null, {status: 401});
  });
  await assert.rejects(deleteAuthAccount(LOCAL_DEV_USER.id), /账号仍然有效/);
  assert.equal(getAuthToken(), "active");
  exists = false;
  await deleteAuthAccount(LOCAL_DEV_USER.id);
  assert.equal(getAuthToken(), null);
});

test("invalid or mismatched sign-in receipts cannot replace the active user", async t => {
  saveAuthSession({token:"first",user:LOCAL_DEV_USER});
  for (const value of [null,{}, {token:"  ",user:LOCAL_DEV_USER}, {token:"ok",user:{}}]) {
    assert.equal(validAuthSession(value),false);
  }
  t.mock.method(globalThis,"fetch",async () => Response.json({
    token:"wrong",user:{...LOCAL_DEV_USER,id:"other"},
  }));
  assert.equal(await refreshAuthSession(),null);
  assert.equal(getAuthToken(),"first");
});

test("lost logout receipt clears local credentials without claiming server confirmation", async t => {
  saveAuthSession({token:"first",user:LOCAL_DEV_USER});
  t.mock.method(globalThis,"fetch",async () => {throw new TypeError("offline");});
  assert.equal(await logoutAuthSession(LOCAL_DEV_USER.id),false);
  assert.equal(getAuthToken(),null);
});

test("an old tab cannot delete or sign out the replacement account", async t => {
  const {onSessionCleared} = await import("../src/auth.ts");
  const events = new EventTarget();
  window.addEventListener = events.addEventListener.bind(events);
  window.removeEventListener = events.removeEventListener.bind(events);
  saveAuthSession({token:"first",user:LOCAL_DEV_USER});
  let invalidated = 0;
  const stop = onSessionCleared(()=>invalidated++, LOCAL_DEV_USER.id);
  saveAuthSession({token:"second",user:{...LOCAL_DEV_USER,id:"B"}});
  events.dispatchEvent(Object.assign(new Event("storage"), {storageArea:localStorage,key:"cad_agent_auth_user"}));
  const send = t.mock.method(globalThis, "fetch", async () => new Response(null, {status:204}));
  await assert.rejects(deleteAuthAccount(LOCAL_DEV_USER.id), /账号/);
  assert.equal(await logoutAuthSession(LOCAL_DEV_USER.id),false);
  assert.equal(send.mock.callCount(),0);
  assert.equal(invalidated,1);
  assert.equal(getAuthToken(),"second");
  stop();
});

test("a replacement account between bootstrap and listener registration invalidates the old workspace", async () => {
  const {onSessionCleared} = await import("../src/auth.ts");
  const events = new EventTarget();
  window.addEventListener = events.addEventListener.bind(events);
  window.removeEventListener = events.removeEventListener.bind(events);
  saveAuthSession({token:"replacement",user:{...LOCAL_DEV_USER,id:"B"}});
  let invalidated = 0;
  const stop = onSessionCleared(()=>invalidated++, LOCAL_DEV_USER.id);
  assert.equal(invalidated,1);
  assert.equal(getAuthToken(),"replacement");
  stop();
});

test("a split storage pair cannot revoke a different server subject", async t => {
  saveAuthSession({token:"second", user:LOCAL_DEV_USER});
  const requests: Headers[] = [];
  t.mock.method(globalThis, "fetch", async (_input, init) => {
    requests.push(new Headers(init.headers));
    return new Response(null, {status:409});
  });
  await assert.rejects(deleteAuthAccount(LOCAL_DEV_USER.id), /账号/);
  assert.equal(await logoutAuthSession(LOCAL_DEV_USER.id),false);
  assert.equal(getAuthToken(),"second");
  assert.equal(requests.length,2);
  for (const headers of requests) {
    assert.equal(headers.get("X-Expected-User-Id"), LOCAL_DEV_USER.id);
    assert.equal(headers.get("Authorization"), "Bearer second");
  }
});
