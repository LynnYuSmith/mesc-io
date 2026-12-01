/* Stack traces scroll like a list, in a real Chrome (1.12.2026): with more ROIs than fit, the trace panel has a
   scrollbar that is always drawn (not a macOS overlay bar that only shows while scrolling), the wheel over it
   scrolls and its thumb drags; the wheel over the ROI-name column scrolls the stack and does NOT zoom; the wheel
   over the plot still zooms time and does NOT scroll.

     python tools/make_synthetic.py
     HOME=<scratch> mesc-io view synthetic_view.mesc --port 8032 --no-browser &
     node tests/view_stack_scroll_real_chrome.js http://127.0.0.1:8032/ <out prefix>  */
const { spawn } = require("node:child_process"); const http = require("node:http");
const URL_ = process.argv[2];
const CHROME = (process.env.CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"); const PORT = 9367;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const getJSON = u => new Promise((res, rej) => http.get(u, r => { let b=""; r.on("data",d=>b+=d); r.on("end",()=>res(JSON.parse(b))); }).on("error", rej));
(async () => {
  const chrome = spawn(CHROME, ["--headless=new","--remote-debugging-port="+PORT,"--no-first-run","--user-data-dir=/tmp/stackscroll_profile","--window-size=1280,800","about:blank"], {stdio:"ignore"});
  process.on("exit", () => { try { chrome.kill(); } catch(_){} });
  let t; for (let i=0;i<30;i++){ try { t = await getJSON(`http://127.0.0.1:${PORT}/json`); break; } catch { await sleep(300);} }
  const ws = new WebSocket(t.find(x=>x.type==="page").webSocketDebuggerUrl); await new Promise(r => ws.onopen = r);
  let id=0; const pend=new Map(); const errors=[];
  ws.onmessage = m => { const d=JSON.parse(m.data); if (d.id && pend.has(d.id)) { pend.get(d.id)(d); pend.delete(d.id); }
    else if (d.method==="Runtime.exceptionThrown") errors.push(d.params.exceptionDetails.exception?.description||d.params.exceptionDetails.text); };
  const send=(m,p={})=>new Promise(r=>{const i=++id;pend.set(i,r);ws.send(JSON.stringify({id:i,method:m,params:p}));});
  const ev=async e=>{const r=await send("Runtime.evaluate",{expression:e,returnByValue:true,awaitPromise:true});
    if(r.result.exceptionDetails) throw new Error(r.result.exceptionDetails.exception?.description||r.result.exceptionDetails.text); return r.result.result.value;};
  const J = async e => JSON.parse(await ev(`JSON.stringify(${e})`));
  const fail = m => { console.log("  FAIL: " + m); chrome.kill(); process.exit(1); };
  const wheel = async (x, y, dy) => { await send("Input.dispatchMouseEvent",{type:"mouseMoved",x,y}); await send("Input.dispatchMouseEvent",{type:"mouseWheel",x,y,deltaX:0,deltaY:dy}); await sleep(400); };
  const state = () => J(`({top: $("traceScroll").scrollTop, zoom: V.traceZoom})`);
  await send("Page.enable"); await send("Runtime.enable");
  await send("Page.navigate",{url:URL_}); await sleep(2500);
  // twelve spots in a row, Stack mode, traces computed
  await ev(`ROIS.length = 0; for (let i = 0; i < 12; i++) { const r = {name: "roi" + (i + 1), kind: "spot", cx: 6 + i * 4, cy: 8 + (i % 4) * 4, r: 2}; regen(r); ROIS.push(r); shown()[r.name] = true; }
            V.traceMode = "stack"; V.traceZoom = null; renderRois(); saveRois(); 'ok'`);
  for (let i = 0; i < 60 && !(await ev("!!TR && TR.traces && TR.traces.length === 12")); i++) await sleep(250);
  if (!(await ev("!!TR && TR.traces.length === 12"))) fail("the traces of 12 ROIs never came");
  await ev("plotTraces(); 'ok'"); await sleep(400);
  const g = await J(`(() => { const s = $("traceScroll"), r = s.getBoundingClientRect(), c = $("trace").getBoundingClientRect();
                      return {sh: s.scrollHeight, ch: s.clientHeight, bar: s.offsetWidth - s.clientWidth,
                              left: c.left, right: r.right, top: r.top, h: r.height, plotX: c.left + c.width / 2}; })()`);
  if (g.sh <= g.ch + 20) fail(`the stack does not overflow (scrollHeight ${g.sh}, clientHeight ${g.ch}) — the check cannot test scrolling`);
  if (g.bar < 8) fail(`no scrollbar drawn beside the traces (width ${g.bar} px)`);
  const y = g.top + g.h / 2;
  // 1. wheel over the ROI-name column: scrolls, does not zoom
  let s0 = await state(); await wheel(g.left + 20, y, 240); let s1 = await state();
  if (!(s1.top > s0.top)) fail(`wheel over the name column did not scroll (${s0.top} → ${s1.top})`);
  if (s1.zoom) fail("wheel over the name column zoomed time");
  // 2. wheel over the plot: zooms, does not scroll
  s0 = await state(); await wheel(g.plotX, y, -120); s1 = await state();
  if (!s1.zoom) fail("wheel over the plot no longer zooms");
  if (s1.top !== s0.top) fail(`wheel over the plot scrolled the stack (${s0.top} → ${s1.top})`);
  await ev("V.traceZoom = null; plotTraces(); $('traceScroll').scrollTop = 0; 'ok'"); await sleep(300);
  // 3. wheel over the scrollbar: scrolls, does not zoom
  s0 = await state(); await wheel(g.right - 5, y, 240); s1 = await state();
  if (!(s1.top > s0.top)) fail(`wheel over the scrollbar did not scroll (${s0.top} → ${s1.top})`);
  if (s1.zoom) fail("wheel over the scrollbar zoomed time");
  // 4. drag the thumb down
  await ev("$('traceScroll').scrollTop = 0; 'ok'"); await sleep(200);
  const thumbY = g.top + 12;
  await send("Input.dispatchMouseEvent",{type:"mouseMoved",x:g.right - 6,y:thumbY});
  await send("Input.dispatchMouseEvent",{type:"mousePressed",x:g.right - 6,y:thumbY,button:"left",clickCount:1});
  for (let k = 1; k <= 6; k++) { await send("Input.dispatchMouseEvent",{type:"mouseMoved",x:g.right - 6,y:thumbY + k * 12,button:"left",buttons:1}); await sleep(40); }
  await send("Input.dispatchMouseEvent",{type:"mouseReleased",x:g.right - 6,y:thumbY + 72,button:"left",clickCount:1}); await sleep(300);
  const dragged = (await state()).top;
  if (!(dragged > 0)) fail("dragging the scrollbar thumb did not scroll");
  console.log(`  stack scroll: bar ${g.bar} px, overflow ${g.sh}/${g.ch}; name column scrolls, plot zooms, bar wheel scrolls, thumb drag → ${dragged}px; console errors: ${errors.length}`, errors.slice(0, 3));
  if (errors.length) fail("console errors");
  chrome.kill(); process.exit(0);
})();
