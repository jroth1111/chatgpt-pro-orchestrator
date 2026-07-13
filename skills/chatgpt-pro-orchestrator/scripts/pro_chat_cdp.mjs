#!/usr/bin/env node
/**
 * Drive the authenticated ChatGPT desktop app via CDP + native UI only.
 * Never reimplements chat transport, auth, or Pro inference.
 */
import { access, constants as fsConstants, readFile, writeFile } from 'node:fs/promises';
import { basename, resolve as resolvePath } from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);
const argv = process.argv.slice(2);
const command = argv.shift();
const opts = {};
for (let i = 0; i < argv.length; i += 2) opts[argv[i].replace(/^--/, '')] = argv[i + 1];
const port = Number(opts.port || 9237);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function targets() {
  let last;
  for (let attempt = 0; attempt < 20; attempt++) {
    try {
      const response = await fetch(`http://127.0.0.1:${port}/json/list`, {
        signal: AbortSignal.timeout(2000),
      });
      if (!response.ok) throw new Error(`CDP target list HTTP ${response.status}`);
      return await response.json();
    } catch (error) {
      last = error;
      await sleep(Math.min(1000, 100 + attempt * 100));
    }
  }
  throw new Error(`CDP target discovery failed after retries: ${last?.message}`);
}

async function connect(target) {
  let last;
  for (let attempt = 0; attempt < 12; attempt++) {
    try {
      const ws = new WebSocket(target.webSocketDebuggerUrl);
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error('CDP websocket open timeout')), 2000);
        ws.addEventListener(
          'open',
          () => {
            clearTimeout(timer);
            resolve();
          },
          { once: true },
        );
        ws.addEventListener(
          'error',
          (event) => {
            clearTimeout(timer);
            reject(event.error || new Error('CDP websocket error'));
          },
          { once: true },
        );
      });
      let seq = 0;
      const pending = new Map();
      const eventHandlers = new Map(); // method -> Set<fn>
      ws.addEventListener('message', (e) => {
        const m = JSON.parse(e.data);
        if (m.id != null) {
          const w = pending.get(m.id);
          if (!w) return;
          pending.delete(m.id);
          m.error ? w.reject(new Error(JSON.stringify(m.error))) : w.resolve(m.result);
          return;
        }
        if (m.method) {
          const handlers = eventHandlers.get(m.method);
          if (handlers) for (const fn of handlers) fn(m.params || {});
        }
      });
      ws.addEventListener('close', () => {
        for (const waiter of pending.values()) waiter.reject(new Error('CDP websocket closed'));
        pending.clear();
        eventHandlers.clear();
      });
      return {
        ws,
        on(method, fn) {
          if (!eventHandlers.has(method)) eventHandlers.set(method, new Set());
          eventHandlers.get(method).add(fn);
          return () => eventHandlers.get(method)?.delete(fn);
        },
        call: (method, params = {}) =>
          new Promise((resolve, reject) => {
            if (ws.readyState !== WebSocket.OPEN) return reject(new Error('CDP websocket not open'));
            const id = ++seq;
            pending.set(id, { resolve, reject });
            ws.send(JSON.stringify({ id, method, params }));
          }),
      };
    } catch (error) {
      last = error;
      await sleep(Math.min(1000, 100 + attempt * 100));
      const refreshed = (await targets()).find((x) => x.id === target.id);
      if (refreshed) target = refreshed;
    }
  }
  throw new Error(`CDP target attach failed after retries: ${last?.message}`);
}

/** Absolute readable paths only — Electron CDP setFileInputFiles requires local files. */
async function resolveAttachPaths(rawList) {
  const out = [];
  for (const raw of rawList) {
    if (!raw || !String(raw).trim()) continue;
    const abs = resolvePath(String(raw).trim());
    await access(abs, fsConstants.R_OK);
    out.push(abs);
  }
  return out;
}

/**
 * Attach local files to the ChatGPT composer via the hidden file input / file chooser.
 * Scales better than pasting multi-hundred-KB markdown packs into the prompt.
 */
async function attachFilesToComposer(c, filePaths) {
  const files = await resolveAttachPaths(filePaths);
  if (!files.length) return { attached: [], method: 'none' };

  await c.call('Page.enable').catch(() => {});
  await c.call('DOM.enable').catch(() => {});
  await c.call('Runtime.enable').catch(() => {});

  // Prefer intercepting the native file chooser after clicking "Add files and more".
  let chooserNodeId = null;
  let chooserBackendNodeId = null;
  const off = c.on('Page.fileChooserOpened', (params) => {
    chooserNodeId = params.nodeId ?? null;
    chooserBackendNodeId = params.backendNodeId ?? null;
  });
  try {
    await c.call('Page.setInterceptFileChooserDialog', { enabled: true });
  } catch {
    /* older shells may not support intercept; fall through to direct set */
  }

  const clickAttach = await evaluate(
    c,
    `(()=>{
      const visible=x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0;};
      const lab=x=>((x.getAttribute('aria-label')||'')+' '+(x.textContent||'')+' '+(x.getAttribute('title')||'')).trim();
      const buttons=[...document.querySelectorAll('button,[role="button"]')].filter(visible);
      const preferred=buttons.filter(x=>/add files and more/i.test(lab(x)));
      const alt=buttons.filter(x=>/attach|upload files|add photos|paperclip/i.test(lab(x)));
      const pool=preferred.length?preferred:alt;
      if(!pool.length)return {count:0};
      // Prefer the one nearest the composer (largest y among matches).
      pool.sort((a,b)=>b.getBoundingClientRect().y-a.getBoundingClientRect().y);
      const r=pool[0].getBoundingClientRect();
      return {count:pool.length,aria:lab(pool[0]).slice(0,80),x:r.x+r.width/2,y:r.y+r.height/2};
    })()`,
  );

  let method = 'dom-set-file-input';
  if (clickAttach && clickAttach.x != null) {
    await click(c, clickAttach);
    await sleep(250);
    // Menu may expose "Upload from computer" / "Add photos & files"
    const menuItem = await evaluate(
      c,
      `(()=>{
        const visible=x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0;};
        const lab=x=>((x.getAttribute('aria-label')||'')+' '+(x.textContent||'')).trim();
        const items=[...document.querySelectorAll('[role="menuitem"],[role="option"],button,[role="button"]')].filter(visible);
        const hit=items.find(x=>/upload (from )?(computer|device)|add photos|upload files|from computer|local file/i.test(lab(x)));
        if(!hit)return null;
        const r=hit.getBoundingClientRect();
        return {x:r.x+r.width/2,y:r.y+r.height/2,label:lab(hit).slice(0,80)};
      })()`,
    );
    if (menuItem && menuItem.x != null) {
      await click(c, menuItem);
      await sleep(200);
    }
  }

  // Wait briefly for file chooser intercept.
  for (let i = 0; i < 15 && chooserNodeId == null && chooserBackendNodeId == null; i++) {
    await sleep(100);
  }

  const setOnNode = async (params) => {
    await c.call('DOM.setFileInputFiles', { files, ...params });
  };

  if (chooserBackendNodeId != null) {
    method = 'file-chooser-backend';
    await setOnNode({ backendNodeId: chooserBackendNodeId });
  } else if (chooserNodeId != null) {
    method = 'file-chooser-node';
    await setOnNode({ nodeId: chooserNodeId });
  } else {
    // Direct hidden input (ChatGPT keeps input[type=file].hidden).
    const doc = await c.call('DOM.getDocument', { depth: 0 });
    const q = await c.call('DOM.querySelector', {
      nodeId: doc.root.nodeId,
      selector: 'input[type="file"]',
    });
    if (!q.nodeId) {
      off();
      throw new Error('composer file input not found; cannot attach');
    }
    // Disabled while generating; when idle setFileInputFiles usually still works.
    await setOnNode({ nodeId: q.nodeId });
    method = 'dom-set-file-input';
  }

  off();
  try {
    await c.call('Page.setInterceptFileChooserDialog', { enabled: false });
  } catch {
    /* ignore */
  }

  // Dismiss attach popover if still open so it doesn't steal focus from Send.
  await c.call('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
  await c.call('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
  await sleep(100);

  // Wait until attachment is present AND finished uploading (Send re-enables).
  const names = files.map((f) => basename(f));
  let confirmed = false;
  let ready = false;
  let confirmDetail = null;
  for (let i = 0; i < 120; i++) {
    confirmDetail = await evaluate(
      c,
      `(()=>{
        const names=${JSON.stringify(names)};
        const body=(document.body&&document.body.innerText)||'';
        const hits=names.filter(n=>body.includes(n));
        // Composer-near labels mentioning the filename (chips)
        const chips=[...document.querySelectorAll('button,span,div,[role="button"]')]
          .filter(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0;})
          .map(x=>((x.getAttribute('aria-label')||'')+' '+(x.textContent||'')).trim().replace(/\\s+/g,' '))
          .filter(t=>names.some(n=>t.includes(n)) && t.length<120);
        const uploading=chips.some(t=>/upload(ing)?/i.test(t)) || /\\bUploading\\b/.test(body) && names.some(n=>body.includes(n+'Uploading')||body.includes(n+'\\nUploading'));
        const send=document.querySelector('[aria-label="Send"]');
        const sendEnabled=Boolean(send&&!send.disabled&&(()=>{const r=send.getBoundingClientRect();return r.width>0&&r.height>0;})());
        const fileInput=document.querySelector('input[type="file"]');
        const inputFiles=fileInput&&fileInput.files?fileInput.files.length:0;
        return {
          hits,
          chips:chips.slice(0,10),
          inputFiles,
          names,
          uploading,
          sendEnabled,
          ready: hits.length>=names.length && !uploading
        };
      })()`,
    );
    if (confirmDetail && (confirmDetail.hits?.length >= names.length || confirmDetail.chips?.length > 0 || confirmDetail.inputFiles >= files.length)) {
      confirmed = true;
    }
    if (confirmDetail && confirmDetail.ready) {
      ready = true;
      confirmed = true;
      break;
    }
    // Even if chip text is flaky, Send becoming enabled after we saw the name is good enough.
    if (confirmed && confirmDetail && confirmDetail.sendEnabled && !confirmDetail.uploading) {
      ready = true;
      break;
    }
    await sleep(250);
  }

  return {
    attached: files,
    names,
    method,
    confirmed,
    ready,
    confirm: confirmDetail,
  };
}

async function targetById(id) {
  for (let attempt = 0; attempt < 20; attempt++) {
    const t = (await targets()).find((x) => x.id === id);
    if (t) return t;
    await sleep(150);
  }
  throw new Error(`target not found after retries: ${id}`);
}

async function evaluate(c, expression) {
  const r = await c.call('Runtime.evaluate', {
    expression,
    returnByValue: true,
    awaitPromise: true,
  });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.text || 'renderer evaluation failed');
  return r.result.value;
}

async function click(c, p, button = 'left') {
  await c.call('Input.dispatchMouseEvent', {
    type: 'mousePressed',
    x: p.x,
    y: p.y,
    button,
    clickCount: 1,
  });
  await c.call('Input.dispatchMouseEvent', {
    type: 'mouseReleased',
    x: p.x,
    y: p.y,
    button,
    clickCount: 1,
  });
}

async function describe(t) {
  // Read-only completion/status probe. Does not click, type, or bringToFront.
  // Primary generation signal: visible Stop control (see references/completion-signals.md).
  const c = await connect(t);
  try {
    return await evaluate(
      c,
      `(()=>{
        const visible=x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0;};
        const stopNodes=[...document.querySelectorAll('[aria-label="Stop"],[aria-label*="stop" i],button')].filter(x=>{
          const lab=((x.getAttribute('aria-label')||'')+' '+(x.textContent||'')).trim();
          return /\\bstop\\b/i.test(lab) && visible(x);
        });
        const send=document.querySelector('[aria-label="Send"]');
        const generating=stopNodes.length>0;
        return {
          url:location.href,
          title:document.title,
          bridge:Boolean(globalThis.electronBridge),
          windowType:globalThis.electronBridge?.windowType||null,
          dialog:Boolean(document.querySelector('section[role="dialog"]')),
          editor:Boolean(document.querySelector('[contenteditable="true"],textarea')),
          // Completion signal model (empirical, ChatGPT desktop shell):
          // generating === Stop visible. Title/toasts/dock badge are NOT reliable.
          generating,
          stop_count:stopNodes.length,
          send_present:Boolean(send),
          send_disabled:Boolean(send&&send.disabled),
          notification_permission:(typeof Notification!=='undefined')?Notification.permission:'n/a',
          visibility:document.visibilityState,
          // Do not treat title as a completion signal (often stuck on "Codex").
          completion_signal:'stop_control',
        };
      })()`,
    );
  } finally {
    c.ws.close();
  }
}

async function openNativeWorkerWindow() {
  // Drive the real desktop shell only. Prefer native window creation paths.
  // Current ChatGPT/Codex shell often has no File>New Window; Cmd+Shift+N works.
  if (process.platform !== 'darwin') {
    throw new Error('native worker-window creation currently requires macOS');
  }
  const script = `
tell application "System Events"
  tell process "ChatGPT"
    set frontmost to true
    delay 0.2
    set fileNames to name of every menu item of menu 1 of menu bar item "File" of menu bar 1
    if fileNames contains "New Window" then
      click menu bar item "File" of menu bar 1
      delay 0.15
      click menu item "New Window" of menu 1 of menu bar item "File" of menu bar 1
      return "file-new-window"
    end if
    keystroke "n" using {command down, shift down}
    return "shortcut-cmd-shift-n"
  end tell
end tell`;
  const { stdout } = await execFileAsync('/usr/bin/osascript', ['-e', script], { timeout: 8000 });
  return (stdout || '').trim() || 'unknown';
}

if (command === 'targets') {
  const out = [];
  for (const t of await targets()) {
    if (t.type !== 'page') continue;
    let state;
    try {
      state = await describe(t);
    } catch (e) {
      state = { error: e.message };
    }
    out.push({ id: t.id, url: t.url, title: t.title, state });
  }
  console.log(JSON.stringify(out, null, 2));
  process.exit(0);
}

if (command === 'health') {
  const t = await targetById(opts['target-id']);
  console.log(JSON.stringify(await describe(t)));
  process.exit(0);
}

if (command === 'inspect-ui') {
  const t = await targetById(opts['target-id']);
  const c = await connect(t);
  try {
    console.log(
      JSON.stringify(
        await evaluate(
          c,
          `(()=>[...document.querySelectorAll('button,a,[role="button"],[role="tab"],[role="menuitem"],[role="switch"]')].filter(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0}).map(x=>({tag:x.tagName,role:x.getAttribute('role'),aria:x.getAttribute('aria-label'),text:(x.textContent||'').trim().replace(/\\s+/g,' ').slice(0,120)})).filter(x=>x.aria||x.text).slice(0,200))()`,
        ),
        null,
        2,
      ),
    );
  } finally {
    c.ws.close();
  }
  process.exit(0);
}

if (command === 'click-control') {
  const t = await targetById(opts['target-id']);
  const label = opts.aria;
  if (!label) throw new Error('aria required');
  const c = await connect(t);
  try {
    await c.call('Page.bringToFront');
    const found = await evaluate(
      c,
      `(()=>{const xs=[...document.querySelectorAll('[aria-label=${JSON.stringify(label)}]')].filter(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0;});if(xs.length!==1)return{count:xs.length};const r=xs[0].getBoundingClientRect();return{count:1,x:r.x+r.width/2,y:r.y+r.height/2};})()`,
    );
    if (found.count !== 1) throw new Error(`expected one visible control labelled ${label}, found ${found.count}`);
    await click(c, found);
    console.log(JSON.stringify({ clicked: true, aria: label, target_id: t.id }));
  } finally {
    c.ws.close();
  }
  process.exit(0);
}

if (command === 'open-worker') {
  const before = new Set((await targets()).map((x) => x.id));
  const windowCreation = await openNativeWorkerWindow();
  for (let i = 0; i < 48; i++) {
    await sleep(250);
    const created = (await targets()).find((x) => x.type === 'page' && !before.has(x.id));
    if (!created) continue;
    const worker = await connect(created);
    try {
      await worker.call('Page.bringToFront');
      await sleep(200);

      // Admit Chat mode through the visible sidebar/control. Never invent chat via API.
      let chatClicked = false;
      let chatClickDetail = 'not-attempted';
      for (let attempt = 0; attempt < 24 && !chatClicked; attempt++) {
        const clickState = await evaluate(
          worker,
          `(()=>{
            const labelOf=x=>((x.getAttribute('aria-label')||'')+' '+(x.textContent||'')).trim();
            const visible=x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0;};
            const controls=[...document.querySelectorAll('button,a,[role="button"],[role="tab"]')]
              .filter(x=>/^Chat(?:$|\\s|⌥|⌘)/i.test(labelOf(x)) || /^Chat$/i.test((x.getAttribute('aria-label')||'').trim()))
              .filter(visible);
            if(controls.length===1){controls[0].click();return {ok:true,via:'sidebar-chat',label:labelOf(controls[0]).slice(0,80)};}
            if(controls.length>1)return {ok:false,via:'ambiguous-chat',count:controls.length};
            const mode=[...document.querySelectorAll('button,[role="button"]')].filter(x=>/switch mode|current mode:\\s*codex/i.test(labelOf(x))).filter(visible);
            if(mode.length===1){mode[0].click();return {ok:false,via:'mode-switch-clicked',label:labelOf(mode[0]).slice(0,80)};}
            return {ok:false,via:'chat-control-missing',count:0};
          })()`,
        );
        chatClickDetail = JSON.stringify(clickState);
        if (clickState.ok) {
          chatClicked = true;
          break;
        }
        await sleep(250);
      }

      let chatReady = false;
      let readyDetail = null;
      for (let attempt = 0; attempt < 28 && !chatReady; attempt++) {
        readyDetail = await evaluate(
          worker,
          `(()=>{
            const model=document.querySelector('[aria-label="Select ChatGPT model"]');
            const dialogEditor=document.querySelector('section[role="dialog"] [contenteditable="true"]');
            const dialog=document.querySelector('section[role="dialog"]');
            return {
              model:Boolean(model),
              dialog:Boolean(dialog),
              dialogEditor:Boolean(dialogEditor),
              ready:Boolean(model || dialogEditor)
            };
          })()`,
        );
        chatReady = Boolean(readyDetail?.ready);
        if (!chatReady) await sleep(250);
      }
      if (!chatReady) {
        throw new Error(
          `Chat surface did not become ready after admission (click=${chatClickDetail} ready=${JSON.stringify(readyDetail)})`,
        );
      }

      const newChat = await evaluate(
        worker,
        `(()=>{const b=document.querySelector('section[role="dialog"] [aria-label="New chat"],[aria-label="New chat"]');if(!b)return null;const r=b.getBoundingClientRect();if(!(r.width>0&&r.height>0))return null;return{x:r.x+r.width/2,y:r.y+r.height/2};})()`,
      );
      if (newChat) {
        await click(worker, newChat);
        await sleep(250);
      }

      const temporary = await evaluate(
        worker,
        `(()=>{const controls=[...document.querySelectorAll('button,[role="button"],[role="switch"],[role="menuitem"]')].filter(x=>/temporary chat/i.test((x.getAttribute('aria-label')||'')+' '+(x.textContent||''))).filter(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0;});if(!controls.length){return {found:false,count:0};}if(controls.length!==1){return {found:true,count:controls.length};}const b=controls[0];const active=b.getAttribute('aria-pressed')==='true'||b.getAttribute('aria-checked')==='true'||['on','checked','active'].includes(b.getAttribute('data-state'))||/temporary chat (is )?on/i.test((b.getAttribute('aria-label')||'')+' '+(b.textContent||''));const r=b.getBoundingClientRect();return{found:true,count:1,active,x:r.x+r.width/2,y:r.y+r.height/2};})()`,
      );
      let temporaryChat = {
        enabled: false,
        detected: false,
        count: temporary.count || 0,
        reason: 'not-found',
      };
      let chatMode = 'visible-chat-fallback';
      if (temporary.found === false) {
        temporaryChat.reason = 'not-found';
      } else {
        temporaryChat.detected = true;
        temporaryChat.count = temporary.count;
        if (temporary.count !== 1) {
          temporaryChat.enabled = false;
          temporaryChat.reason = `ambiguous:${temporary.count}`;
        } else if (temporary.active) {
          temporaryChat.enabled = true;
          temporaryChat.reason = 'already-active';
          chatMode = 'temporary-chat';
        } else {
          temporaryChat.reason = 'toggle-attempt';
          await click(worker, { x: temporary.x, y: temporary.y });
          await sleep(250);
          const confirmed = await evaluate(
            worker,
            `(()=>{const b=[...document.querySelectorAll('button,[role="button"],[role="switch"],[role="menuitem"]')].find(x=>/temporary chat/i.test((x.getAttribute('aria-label')||'')+' '+(x.textContent||'')));return Boolean(b&&(b.getAttribute('aria-pressed')==='true'||b.getAttribute('aria-checked')==='true'||['on','checked','active'].includes(b.getAttribute('data-state'))||/temporary chat (is )?on/i.test((b.getAttribute('aria-label')||'')+' '+(b.textContent||'')));})()`,
          );
          temporaryChat.enabled = Boolean(confirmed);
          temporaryChat.reason = confirmed ? 'enabled' : 'activation-failed';
          if (confirmed) chatMode = 'temporary-chat';
          if (!confirmed) {
            console.error(
              'Temporary Chat control found but could not be confirmed active; proceeding with visible chat.',
            );
          }
        }
      }

      console.log(
        JSON.stringify({
          target_id: created.id,
          url: created.url,
          temporary_chat: temporaryChat.enabled,
          temporary_chat_state: temporaryChat,
          chat_mode: chatMode,
          window_creation: windowCreation,
          chat_admission: chatClickDetail,
          drive_only: true,
        }),
      );
      process.exit(0);
    } catch (error) {
      if (opts['keep-on-failure'] !== 'true') {
        await worker.call('Target.closeTarget', { targetId: created.id }).catch(() => {});
      }
      throw error;
    } finally {
      worker.ws.close();
    }
  }
  throw new Error('worker target did not appear after native window open');
}

function parseAttachList(opts) {
  // --attach a.zip --attach b.zip  OR  --attach a.zip,b.zip  OR --attach-files a,b
  const raw = [];
  if (opts.attach) raw.push(...String(opts.attach).split(','));
  if (opts['attach-files']) raw.push(...String(opts['attach-files']).split(','));
  // Also accept repeated keys collapsed by our simple argv parser (last wins) —
  // orchestrator passes a single comma-joined --attach list.
  return raw.map((s) => s.trim()).filter(Boolean);
}

if (command === 'attach-files') {
  const t = await targetById(opts['target-id']);
  const files = parseAttachList(opts);
  if (!files.length) throw new Error('attach-files requires --attach path[,path...]');
  const c = await connect(t);
  try {
    const busy = await evaluate(
      c,
      `[...document.querySelectorAll('[aria-label="Stop"],[aria-label*="stop" i]')].some(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0})`,
    );
    if (busy) throw new Error('worker is generating; cannot attach');
    const result = await attachFilesToComposer(c, files);
    console.log(JSON.stringify({ ...result, target_id: t.id, drive_only: true }));
  } finally {
    c.ws.close();
  }
  process.exit(0);
}

if (command === 'dispatch') {
  const t = await targetById(opts['target-id']);
  const prompt = await readFile(opts['prompt-file'], 'utf8');
  const model = opts.model || 'Pro';
  const attachList = parseAttachList(opts);
  const allowLargePaste = opts['allow-large-paste'] === 'true';
  // Soft paste budget: large packs must ride as attachments so size scales.
  // Keep in sync with pro_orchestrator.PASTE_*_BYTES
  const PASTE_SOFT = 80_000;
  const PASTE_HARD = 450_000;
  if (prompt.length > PASTE_HARD && !allowLargePaste) {
    throw new Error(
      `prompt is ${prompt.length} bytes (>${PASTE_HARD}); refuse paste-only dispatch. ` +
        `Pack codebase as zip and pass --attach, or set --allow-large-paste true for an explicit override.`,
    );
  }
  if (prompt.length > PASTE_SOFT && attachList.length === 0) {
    console.error(
      JSON.stringify({
        warning: 'large_paste_without_attach',
        prompt_bytes: prompt.length,
        soft_limit: PASTE_SOFT,
        advice: 'Prefer pack-codebase --format zip + dispatch --attach for scalable codebase context',
      }),
    );
  }
  const c = await connect(t);
  try {
    const busy = await evaluate(
      c,
      `[...document.querySelectorAll('[aria-label="Stop"],[aria-label*="stop" i]')].some(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0})`,
    );
    if (busy) throw new Error('worker is generating');
    // Prefer a clean composer: New chat if present and editor not empty.
    const newChat = await evaluate(
      c,
      `(()=>{const e=document.querySelector('section[role="dialog"] [contenteditable="true"],[contenteditable="true"]');const dirty=Boolean(e&&e.textContent&&e.textContent.trim());const b=document.querySelector('section[role="dialog"] [aria-label="New chat"],[aria-label="New chat"]');if(!dirty||!b)return null;const r=b.getBoundingClientRect();if(!(r.width>0&&r.height>0))return null;return{x:r.x+r.width/2,y:r.y+r.height/2};})()`,
    );
    if (newChat) {
      await click(c, newChat);
      await sleep(300);
    }
    const modelState = await evaluate(
      c,
      `(()=>{
        const wanted=${JSON.stringify(model)}.trim().toLowerCase();
        const b=document.querySelector('[aria-label="Select ChatGPT model"]');
        if(!b)return {ok:false,reason:'selector-missing'};
        const current=((b.textContent||'')+' '+(b.getAttribute('aria-label')||'')).trim().replace(/\\s+/g,' ');
        const currentNorm=current.toLowerCase();
        // Already on the requested model (e.g. button text is "Pro").
        if(currentNorm===wanted || new RegExp('(^|\\\\b)'+wanted+'(\\\\b|$)').test(currentNorm) || currentNorm.endsWith(wanted)){
          const r=b.getBoundingClientRect();
          return {ok:true,already:true,label:current.slice(0,80),x:r.x+r.width/2,y:r.y+r.height/2};
        }
        const r=b.getBoundingClientRect();
        return {ok:true,already:false,label:current.slice(0,80),x:r.x+r.width/2,y:r.y+r.height/2};
      })()`,
    );
    if (!modelState.ok) throw new Error('model selector missing');
    let selectedLabel = modelState.label;
    if (!modelState.already) {
      await click(c, { x: modelState.x, y: modelState.y });
      await sleep(300);
      const option = await evaluate(
        c,
        `(()=>{
          const wanted=${JSON.stringify(model)}.trim().toLowerCase();
          // Only real menu options — never sidebar buttons.
          const items=[...document.querySelectorAll('[role="menuitem"],[role="option"]')].filter(x=>{
            const r=x.getBoundingClientRect();
            return r.width>0&&r.height>0;
          });
          const labelOf=x=>((x.getAttribute('aria-label')||'')+' '+(x.textContent||'')).trim().replace(/\\s+/g,' ');
          const exact=items.filter(x=>labelOf(x).toLowerCase()===wanted || (x.textContent||'').trim().toLowerCase()===wanted);
          const fuzzy=items.filter(x=>{
            const t=labelOf(x).toLowerCase();
            return t===wanted || t.split(/\\s+/).includes(wanted) || /(^|\\s)pro(\\s|$)/i.test(t) && wanted==='pro';
          });
          const pool=exact.length?exact:fuzzy;
          if(pool.length!==1){
            return {count:pool.length,labels:items.map(labelOf).map(s=>s.slice(0,60)).slice(0,20)};
          }
          const chosen=pool[0];
          const r=chosen.getBoundingClientRect();
          return {x:r.x+r.width/2,y:r.y+r.height/2,label:labelOf(chosen).slice(0,80)};
        })()`,
      );
      if (option == null || option.x == null) {
        throw new Error(`unique visible model option missing: ${model} details=${JSON.stringify(option)}`);
      }
      await click(c, option);
      selectedLabel = option.label;
      await sleep(150);
    }
    const editor = await evaluate(
      c,
      `(()=>{const e=document.querySelector('section[role="dialog"] [contenteditable="true"],main [contenteditable="true"],[contenteditable="true"]');if(!e)return null;if(e.textContent?.trim())return {empty:false};e.focus();return {empty:true};})()`,
    );
    if (!editor) throw new Error('worker editor missing');
    if (!editor.empty) throw new Error('worker editor not empty after New chat attempt');

    // Attach first (zip/source packs), then type the short assignment into the composer.
    let attachResult = null;
    if (attachList.length) {
      attachResult = await attachFilesToComposer(c, attachList);
      if (!attachResult.confirmed && opts['require-attach-confirm'] === 'true') {
        throw new Error(`attach not confirmed in UI: ${JSON.stringify(attachResult)}`);
      }
      if (!attachResult.ready && opts['require-attach-confirm'] === 'true') {
        throw new Error(`attach still uploading or not ready: ${JSON.stringify(attachResult)}`);
      }
      // Re-focus editor after file chooser / attach chrome.
      await evaluate(
        c,
        `(()=>{const e=document.querySelector('section[role="dialog"] [contenteditable="true"],main [contenteditable="true"],[contenteditable="true"]');if(e)e.focus();return Boolean(e);})()`,
      );
      await sleep(150);
    }

    await c.call('Input.insertText', { text: prompt });
    await sleep(100);
    // After attach, Send can stay disabled until upload finishes — wait for enable.
    let send = null;
    for (let i = 0; i < 80; i++) {
      send = await evaluate(
        c,
        `(()=>{const b=document.querySelector('[aria-label="Send"]');if(!b||b.disabled)return null;const r=b.getBoundingClientRect();if(!(r.width>0&&r.height>0))return null;return{x:r.x+r.width/2,y:r.y+r.height/2};})()`,
      );
      if (send) break;
      await sleep(250);
    }
    if (!send) throw new Error('enabled Send missing (after attach wait)');
    await click(c, send);
    // Confirm the UI accepted the send (Stop appears or Send disables).
    let accepted = false;
    for (let i = 0; i < 20 && !accepted; i++) {
      await sleep(150);
      accepted = await evaluate(
        c,
        `(()=>{
          const stop=[...document.querySelectorAll('[aria-label="Stop"],[aria-label*="stop" i]')].some(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0});
          const send=document.querySelector('[aria-label="Send"]');
          return stop || Boolean(send&&send.disabled);
        })()`,
      );
    }
    console.log(
      JSON.stringify({
        dispatched: true,
        target_id: t.id,
        model,
        model_label: selectedLabel,
        model_already_selected: Boolean(modelState.already),
        accepted_by_ui: accepted,
        prompt_bytes: prompt.length,
        attachments: attachResult,
        drive_only: true,
      }),
    );
  } finally {
    c.ws.close();
  }
  process.exit(0);
}

if (command === 'collect') {
  // Scrape the live Chat UI only. Never accept the prompt template envelope as a result.
  const t = await targetById(opts['target-id']);
  const shard = opts['shard-id'];
  if (!shard) throw new Error('shard-id required');
  const settleMs = Number(opts['settle-ms'] || 0);
  const c = await connect(t);
  try {
    const snapshotExpr = `(()=>{
        const start=${JSON.stringify('<<<CODEX_SHARD_RESULT:')} + ${JSON.stringify(shard)} + '>>>';
        const end=${JSON.stringify('<<<END_CODEX_SHARD_RESULT:')} + ${JSON.stringify(shard)} + '>>>';
        const generating=[...document.querySelectorAll('[aria-label="Stop"],[aria-label*="stop" i]')].some(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0});
        // Prefer chat dialog text (visible transcript), fall back to body.
        const dialog=document.querySelector('section[role="dialog"]');
        const text=((dialog&&dialog.innerText)||document.body.innerText||'');
        const envelopes=[];
        let from=0;
        while(true){
          const a=text.indexOf(start,from);
          if(a<0)break;
          const b=text.indexOf(end,a+start.length);
          if(b<0)break;
          const body=text.slice(a,b+end.length);
          const inner=text.slice(a+start.length,b);
          const placeholder=/status:\\s*complete\\|partial\\|blocked/.test(inner)
            || /summary:\\s*\\.\\.\\./.test(inner)
            || /evidence:\\s*[\\r\\n]+\\s*-\\s*\\.\\.\\./.test(inner)
            || /recommendations:\\s*[\\r\\n]+\\s*-\\s*\\.\\.\\./.test(inner)
            || !/status:\\s*(complete|partial|blocked)\\b/.test(inner);
          const summaryMatch=inner.match(/summary:\\s*([^\\n]+)/);
          const summaryLen=summaryMatch?summaryMatch[1].trim().length:0;
          envelopes.push({body,placeholder,index:a,summaryLen});
          from=b+end.length;
        }
        const filled=[...envelopes].reverse().find(x=>!x.placeholder && x.summaryLen>=12);
        return {
          generating,
          scoped:Boolean(dialog),
          envelope_count:envelopes.length,
          placeholder_count:envelopes.filter(x=>x.placeholder).length,
          result:filled?filled.body:null
        };
      })()`;

    let snapshot = await evaluate(c, snapshotExpr);
    if (snapshot.generating) {
      console.error('not ready: worker still generating');
      process.exitCode = 10;
    } else {
      // Brief settle after Stop disappears so the final envelope can paint.
      if (settleMs > 0) {
        await sleep(settleMs);
        snapshot = await evaluate(c, snapshotExpr);
      }
      if (snapshot.generating) {
        console.error('not ready: worker still generating after settle');
        process.exitCode = 10;
      } else if (!snapshot.result) {
        console.error(
          snapshot.envelope_count
            ? `not ready: ${snapshot.placeholder_count}/${snapshot.envelope_count} envelope(s) are still prompt templates or incomplete`
            : 'not ready: result envelope missing',
        );
        process.exitCode = 10;
      } else {
        await writeFile(opts.output, snapshot.result + '\n', 'utf8');
        console.log(
          JSON.stringify({
            collected: true,
            target_id: t.id,
            output: opts.output,
            envelope_count: snapshot.envelope_count,
            placeholder_count: snapshot.placeholder_count,
            scoped: snapshot.scoped,
            settle_ms: settleMs,
            drive_only: true,
          }),
        );
      }
    }
  } finally {
    c.ws.close();
  }
  process.exit();
}

if (command === 'stop') {
  const t = await targetById(opts['target-id']);
  const c = await connect(t);
  try {
    await c.call('Page.bringToFront');
    // Prefer exact aria-label Stop inside chat dialog; tolerate duplicate Stop nodes.
    const stop = await evaluate(
      c,
      `(()=>{
        const visible=x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0;};
        const dialog=document.querySelector('section[role="dialog"]')||document.body;
        const score=x=>{
          const aria=(x.getAttribute('aria-label')||'').trim();
          const text=(x.textContent||'').trim();
          const lab=(aria+' '+text).toLowerCase();
          if(!/\\bstop\\b/.test(lab))return -1;
          let s=0;
          if(aria.toLowerCase()==='stop')s+=50;
          else if(/^stop\\b/i.test(aria))s+=30;
          if(dialog.contains(x))s+=20;
          const r=x.getBoundingClientRect();
          s+=Math.min(r.width,r.height);
          return s;
        };
        const xs=[...document.querySelectorAll('button,[role="button"],[aria-label*="stop" i]')]
          .filter(visible)
          .map(x=>({el:x,s:score(x)}))
          .filter(o=>o.s>=0)
          .sort((a,b)=>b.s-a.s);
        if(!xs.length)return {count:0};
        const best=xs[0].el;
        const r=best.getBoundingClientRect();
        return {count:xs.length,chosen_score:xs[0].s,aria:best.getAttribute('aria-label'),x:r.x+r.width/2,y:r.y+r.height/2};
      })()`,
    );
    if (!stop || stop.count < 1 || stop.x == null) {
      throw new Error(`Stop control not found (count=${stop?.count ?? 0})`);
    }
    await click(c, stop);
    let still = true;
    for (let i = 0; i < 10 && still; i++) {
      await sleep(150);
      still = await evaluate(
        c,
        `[...document.querySelectorAll('[aria-label="Stop"],[aria-label*="stop" i]')].some(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0&&/\\bstop\\b/i.test((x.getAttribute('aria-label')||'')+' '+(x.textContent||''))})`,
      );
    }
    console.log(
      JSON.stringify({
        stopped: true,
        target_id: t.id,
        stop_candidates: stop.count,
        still_generating: still,
        drive_only: true,
      }),
    );
  } finally {
    c.ws.close();
  }
  process.exit(0);
}

if (command === 'follow-up') {
  // Same UI path as dispatch: type into the live editor and press Send. No API.
  const t = await targetById(opts['target-id']);
  const prompt = opts['prompt-file']
    ? await readFile(opts['prompt-file'], 'utf8')
    : opts.prompt || '';
  if (!prompt.trim()) throw new Error('prompt or prompt-file required');
  const c = await connect(t);
  try {
    const busy = await evaluate(
      c,
      `[...document.querySelectorAll('[aria-label="Stop"],[aria-label*="stop" i]')].some(x=>{const r=x.getBoundingClientRect();return r.width>0&&r.height>0})`,
    );
    if (busy) throw new Error('worker is generating');
    const editor = await evaluate(
      c,
      `(()=>{const e=document.querySelector('section[role="dialog"] [contenteditable="true"],main [contenteditable="true"],[contenteditable="true"]');if(!e)return null;e.focus();return true;})()`,
    );
    if (!editor) throw new Error('worker editor missing');
    await c.call('Input.insertText', { text: prompt });
    await sleep(100);
    const send = await evaluate(
      c,
      `(()=>{const b=document.querySelector('[aria-label="Send"]');if(!b||b.disabled)return null;const r=b.getBoundingClientRect();return{x:r.x+r.width/2,y:r.y+r.height/2};})()`,
    );
    if (!send) throw new Error('enabled Send missing');
    await click(c, send);
    console.log(JSON.stringify({ followed_up: true, target_id: t.id, drive_only: true }));
  } finally {
    c.ws.close();
  }
  process.exit(0);
}

if (command === 'close-target') {
  const all = await targets();
  const pages = all.filter((x) => x.type === 'page');
  const victim = pages.find((x) => x.id === opts['target-id']);
  if (!victim) {
    console.log(JSON.stringify({ success: false, reason: 'target-already-gone', target_id: opts['target-id'] }));
    process.exit(0);
  }
  // Prefer a different page as controller; if this is the only page, close via itself.
  const host = pages.find((x) => x.id !== opts['target-id']) || victim;
  const c = await connect(host);
  try {
    const r = await c.call('Target.closeTarget', { targetId: opts['target-id'] });
    console.log(JSON.stringify({ ...r, closed_via: host.id === opts['target-id'] ? 'self' : 'peer' }));
  } finally {
    try {
      c.ws.close();
    } catch {
      /* page may already be gone */
    }
  }
  process.exit(0);
}

throw new Error(`unknown command: ${command}`);
