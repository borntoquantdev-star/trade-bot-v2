#!/usr/bin/env node
/* Dashboard ของบอท — เซิร์ฟเวอร์เล็กๆ ที่ไม่มี dependency
 *
 *   node dashboard/server.js                  แล้วเปิด http://127.0.0.1:4317
 *   node dashboard/server.js --port 5000
 *   node dashboard/server.js --logs ./logs --open
 *
 * มันไม่ได้คุยกับตลาดและไม่ได้สั่งอะไรบอททั้งนั้น หน้าที่เดียวคือ
 * "เฝ้าไฟล์ที่บอทเขียน แล้วส่งต่อให้หน้าเว็บแบบ realtime" ผ่าน SSE
 *
 * เหตุผลที่แยกเป็นโปรเซสคนละตัวกับบอท: บอทต้องไม่มีอะไรมาแย่งเวลาในลูปเทรด
 * และ dashboard ล่มต้องไม่ทำให้บอทล่ม
 */

"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { spawn } = require("node:child_process");

const { readNew, readJson } = require("./lib/tail.js");
const Pipeline = require("./lib/pipeline.js");
const Backtest = require("./lib/backtest.js");
const Auth = require("./lib/auth.js");

const ROOT = path.resolve(__dirname);
const PUBLIC = path.join(ROOT, "public");
const PROJECT = path.resolve(ROOT, "..");

/** ไฟล์ตรรกะที่ทั้งเซิร์ฟเวอร์และเบราว์เซอร์ require/โหลดจากที่เดียวกัน */
const SHARED_LIB = new Set(["lib/pipeline.js", "lib/backtest.js"]);

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".ico": "image/x-icon",
};

const HELP = `
Dashboard ของบอท — ดูการทำงานแบบ realtime

  node dashboard/server.js [ตัวเลือก]

  --port <n>     พอร์ต (ค่าตั้งต้น 4317)
  --host <ip>    ค่าตั้งต้น 127.0.0.1 (เปิดเฉพาะในเครื่อง)
  --logs <dir>   โฟลเดอร์ log ของบอท (ค่าตั้งต้น ./logs)
  --backtest-file <f>  ผลการทดสอบย้อนหลัง (ค่าตั้งต้น <logs>/backtest.json)
  --poll <ms>    ความถี่ตรวจไฟล์ (ค่าตั้งต้น 500)
  --open         เปิดเบราว์เซอร์ให้เลย
  --require-password  ไม่มี DASH_PASSWORD_HASH แล้วไม่ยอมสตาร์ท
  --help

เปิดในเครื่องไม่ต้องตั้งรหัส ถ้าจะเอาขึ้นเน็ตต้องตั้งสองตัวแปรนี้
  DASH_PASSWORD_HASH   ได้จาก  node dashboard/password.js
  DASH_SESSION_SECRET  สตริงสุ่มยาว ๆ (เปลี่ยนแล้วทุกคนต้องล็อกอินใหม่)
ตั้ง DASH_PASSWORD_HASH แล้วทุกเส้นทางต้องล็อกอินก่อน ไม่ตั้งก็ไม่มีด่าน

ต้องมีบอทเขียน log ไว้ก่อน ถ้ายังไม่มีอะไรเลยให้ลองรัน
  tradebot --dry-run --iterations 30
`;

function parseArgs(argv) {
  const opts = {
    port: 4317,
    host: "127.0.0.1",
    logs: path.join(PROJECT, "logs"),
    // null = ยังไม่ได้ระบุ แล้วค่อยอิงจาก --logs ที่ parse เสร็จแล้ว
    backtest: null,
    poll: 500,
    open: false,
    help: false,
    // ตั้งไว้แล้วไม่มีรหัส = ไม่ยอมสตาร์ท (ใช้ตอนเอาขึ้นเน็ต)
    requirePassword: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = () => {
      const value = argv[i + 1];
      if (value === undefined) {
        console.error(`ตัวเลือก ${arg} ต้องมีค่าตามหลัง`);
        process.exit(2);
      }
      i += 1;
      return value;
    };
    if (arg === "--help" || arg === "-h") opts.help = true;
    else if (arg === "--open") opts.open = true;
    else if (arg === "--require-password") opts.requirePassword = true;
    else if (arg === "--port") opts.port = Number(next());
    else if (arg === "--host") opts.host = next();
    else if (arg === "--logs") opts.logs = path.resolve(next());
    else if (arg === "--backtest-file") opts.backtest = path.resolve(next());
    else if (arg === "--poll") opts.poll = Math.max(100, Number(next()));
    else {
      console.error(`ไม่รู้จักตัวเลือก ${arg} (ลอง --help)`);
      process.exit(2);
    }
  }
  if (!Number.isFinite(opts.port) || opts.port < 1 || opts.port > 65535) {
    console.error("--port ต้องเป็นเลขพอร์ตที่ใช้ได้");
    process.exit(2);
  }
  if (opts.backtest === null) opts.backtest = path.join(opts.logs, "backtest.json");
  return opts;
}

/** เก็บสถานะล่าสุดไว้ในหน่วยความจำ แล้วส่ง diff ให้ client ที่ต่ออยู่ */
function createWatcher(opts) {
  const auditFile = path.join(opts.logs, "audit.jsonl");
  const stateFile = path.join(opts.logs, "state.json");
  const MAX_ROWS = 2000; // พอสำหรับกราฟและ log ไม่กินหน่วยความจำ

  let rows = [];
  let cursor = { offset: 0, partial: "" };
  let state = null;
  let stateStamp = "";
  let backtest = Backtest.derive(null);
  let backtestStamp = "";
  const clients = new Set();

  function snapshot() {
    return Pipeline.derive({ rows, state });
  }

  /** ผลการทดสอบย้อนหลัง ย่อจุดเรียบร้อยแล้ว
   *
   * ย่อที่นี่ไม่ใช่ที่เบราว์เซอร์ เพราะไฟล์ดิบของการทดสอบ 400 วันบน 5m
   * ใหญ่ราว 11 MB — ส่งทั้งก้อนผ่าน SSE ทุกครั้งที่ไฟล์เปลี่ยนไม่ไหว
   */
  function backtestView() {
    return backtest;
  }

  function send(client, event, data) {
    client.write(`event: ${event}\n`);
    client.write(`data: ${JSON.stringify(data)}\n\n`);
  }

  function broadcast(event, data) {
    for (const client of clients) {
      try {
        send(client, event, data);
      } catch {
        clients.delete(client);
      }
    }
  }

  function poll() {
    let changed = false;

    const result = readNew(auditFile, cursor);
    cursor = result.cursor;
    if (result.reset) {
      rows = [];
      changed = true;
    }
    if (result.rows.length) {
      rows = rows.concat(result.rows);
      if (rows.length > MAX_ROWS) rows = rows.slice(-MAX_ROWS);
      changed = true;
    }

    try {
      const stamp = String(fs.statSync(stateFile).mtimeMs);
      if (stamp !== stateStamp) {
        stateStamp = stamp;
        state = readJson(stateFile);
        changed = true;
      }
    } catch {
      if (state !== null) {
        state = null;
        stateStamp = "";
        changed = true;
      }
    }

    if (changed) broadcast("snapshot", snapshot());
    if (pollBacktest()) broadcast("backtest", backtest);
  }

  /** ไฟล์ผลการทดสอบเปลี่ยนไหม  true = เปลี่ยนแล้ว อ่านใหม่เสร็จแล้ว */
  function pollBacktest() {
    let stamp;
    try {
      stamp = String(fs.statSync(opts.backtest).mtimeMs);
    } catch {
      // ไฟล์หายหรือยังไม่เคยมี
      if (backtestStamp === "" && !backtest.present) return false;
      backtest = Backtest.derive(null);
      backtestStamp = "";
      return true;
    }
    if (stamp === backtestStamp) return false;
    const raw = readJson(opts.backtest);
    if (raw === null) {
      // น่าจะอ่านตอนไฟล์ยังเขียนไม่จบ อย่าทับของเดิมที่ใช้ได้ด้วยคำว่า "ไม่มี"
      // ไม่จำ stamp ไว้ รอบหน้าจะลองอ่านอีกครั้งเอง
      return false;
    }
    backtestStamp = stamp;
    backtest = Backtest.derive(raw);
    return true;
  }

  function addClient(res) {
    clients.add(res);
    send(res, "snapshot", snapshot());
    send(res, "backtest", backtest);
    send(res, "hello", {
      logs: opts.logs,
      auditFile,
      stateFile,
      backtestFile: opts.backtest,
    });
  }

  return {
    poll,
    addClient,
    removeClient: (res) => clients.delete(res),
    snapshot,
    backtestView,
    clients,
  };
}

function serveStatic(req, res) {
  const rel = req.url === "/" ? "index.html" : decodeURIComponent(req.url.split("?")[0]).slice(1);
  // หน้าเว็บกับเซิร์ฟเวอร์ใช้ไฟล์ใน lib/ ร่วมกัน ไม่คัดลอกให้ซ้ำ
  if (SHARED_LIB.has(rel)) {
    fs.readFile(path.join(ROOT, rel), (err, data) => {
      if (err) { res.writeHead(404).end("ไม่พบไฟล์"); return; }
      res.writeHead(200, { "content-type": MIME[".js"], "cache-control": "no-store" });
      res.end(data);
    });
    return;
  }
  const target = path.join(PUBLIC, rel);
  // กันการขอไฟล์ออกนอกโฟลเดอร์ public
  if (!target.startsWith(PUBLIC + path.sep) && target !== PUBLIC) {
    res.writeHead(403).end("forbidden");
    return;
  }
  fs.readFile(target, (err, data) => {
    if (err) {
      res.writeHead(404, { "content-type": "text/plain; charset=utf-8" }).end("ไม่พบไฟล์");
      return;
    }
    res.writeHead(200, {
      "content-type": MIME[path.extname(target)] || "application/octet-stream",
      "cache-control": "no-store",
    });
    res.end(data);
  });
}

/** จัดการทุกอย่างที่เกี่ยวกับการล็อกอิน
 *  คืน true เมื่อตอบคำขอนี้ไปแล้ว (เซิร์ฟเวอร์ไม่ต้องทำอะไรต่อ)
 *  คืน false เมื่อคำขอนี้ผ่านด่านแล้ว ให้เดินทางปกติต่อไป
 */
function guard(req, res, gate) {
  // อยู่หลัง traefik ที่ถอด https ออกแล้ว จึงต้องถามว่า "ขามาเป็น https ไหม"
  const secure = String(req.headers["x-forwarded-proto"] || "").split(",")[0].trim() === "https";
  // ที่มาของคำขอ ใช้นับการเดารหัส · ไม่ได้อยู่หลัง proxy ก็ใช้ ip ตรง ๆ
  const who = String(req.headers["x-forwarded-for"] || "").split(",")[0].trim()
    || req.socket.remoteAddress
    || "unknown";
  const path = req.url.split("?")[0];

  if (req.method === "POST" && path === "/login") {
    let body = "";
    req.on("data", (chunk) => {
      body += chunk;
      // ช่องรหัสยาวไม่เกินนี้ ใครส่งมากกว่านี้ไม่ได้มาล็อกอิน
      if (body.length > 4096) req.destroy();
    });
    req.on("end", () => {
      const password = new URLSearchParams(body).get("password") || "";
      const token = gate.login(password, who);
      // จดว่ามีใครพยายามเข้า ไม่จดว่าพิมพ์อะไรเข้ามา — บรรทัดนี้มีไว้ตอบคำถาม
      // "ผมกดไปแล้วมันถึงเซิร์ฟเวอร์ไหม" ซึ่งถ้าไม่จดก็เดาได้แต่ตอบไม่ได้
      console.log(`[login] ${token ? "เข้าแล้ว" : "ปฏิเสธ"} จาก ${who}`);
      if (!token) {
        // ถ่วงคำตอบ ไม่ปฏิเสธการลอง · การยิงรัวจึงช้าลงเรื่อย ๆ
        // ขณะที่คนที่พิมพ์ผิดรอไม่กี่วินาทีแล้วลองต่อได้
        const wait = gate.waitFor(who);
        setTimeout(() => {
          // 401 ไม่ใช่ 200 เพราะ log ของ proxy ควรเห็นว่ามีคนใส่รหัสผิด
          res.writeHead(401, {
            "content-type": MIME[".html"],
            "cache-control": "no-store",
          });
          res.end(Auth.loginPage({ failed: true, wait }));
        }, wait).unref?.();
        return;
      }
      res.writeHead(303, {
        location: "/",
        "set-cookie": gate.cookie(token, secure),
        "cache-control": "no-store",
      });
      res.end();
    });
    return true;
  }

  // ด่านให้บริการอื่นยืมใช้ · traefik ถามที่นี่ก่อนปล่อยคำขอผ่านไปหา board
  // (forwardauth) ทำให้ board ซึ่งเป็นโปรแกรม Rust ที่ไม่มีด่านรหัสของตัวเอง
  // ใช้ด่านเดียวกัน หน้าล็อกอินเดียวกัน และรหัสเดียวกันกับแดชบอร์ดนี้
  //
  // 204 = ผ่าน · 401 = ยังไม่ได้ล็อกอิน แล้ว traefik ส่งหน้านี้กลับไปให้คนขอ
  // หน้าล็อกอินใช้ action="/login" แบบไม่มีโดเมน จึงยิงกลับมาที่โฮสต์เดิม
  // และคุกกี้ที่ได้ก็เป็นของโฮสต์นั้นเท่านั้น ไม่ได้แจกให้โดเมนพี่น้อง
  if (path === "/api/auth-check") {
    if (gate.allows(req)) {
      res.writeHead(204).end();
      return true;
    }
    res.writeHead(401, { "content-type": MIME[".html"], "cache-control": "no-store" });
    res.end(Auth.loginPage());
    return true;
  }

  if (path === "/logout") {
    res.writeHead(303, { location: "/", "set-cookie": gate.clearCookie() });
    res.end();
    return true;
  }

  if (gate.allows(req)) return false;

  // ยังไม่ได้ล็อกอิน: ทุกอย่างได้หน้าใส่รหัสเหมือนกันหมด ไม่มีเส้นทางไหนบอกว่า
  // "มีอยู่จริงแต่ห้ามดู" เพราะนั่นก็เป็นข้อมูลอย่างหนึ่ง
  res.writeHead(401, { "content-type": MIME[".html"], "cache-control": "no-store" });
  res.end(Auth.loginPage());
  return true;
}

function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.help) {
    console.log(HELP);
    return;
  }

  // ล้มดังกว่าเปิดเงียบ: เส้นทางที่เอาขึ้นเน็ตจะส่ง --require-password มาด้วยเสมอ
  // เพราะ compose ที่มี label ของ traefik ทำให้ขึ้นมาแล้วอยู่บนเน็ตทันที
  if (opts.requirePassword && !process.env.DASH_PASSWORD_HASH) {
    console.error("ไม่ยอมสตาร์ท: สั่ง --require-password ไว้แต่ไม่ได้ตั้ง DASH_PASSWORD_HASH");
    console.error("ทำรหัสด้วย  bash tools/set-dash-password.sh");
    process.exit(1);
  }

  // hash ที่อ่านไม่ออกคือ "ไม่มีรหัสไหนใส่ผ่าน" ซึ่งถ้าปล่อยให้สตาร์ทได้
  // อาการจะเหมือนลืมรหัสของตัวเอง และไม่มีอะไรบอกว่าเกิดอะไรขึ้น
  if (process.env.DASH_PASSWORD_HASH && !Auth.looksLikeHash(process.env.DASH_PASSWORD_HASH)) {
    console.error("ไม่ยอมสตาร์ท: DASH_PASSWORD_HASH อ่านไม่ออก (ไม่ใช่ hash ที่สมบูรณ์)");
    console.error("สาเหตุที่พบจริง: docker compose แปลง $ ในไฟล์ env เป็นค่าตัวแปร");
    console.error("แล้วกิน hash แบบเก่าที่คั่นด้วย $ ไปบางส่วน");
    console.error("ทำใหม่ด้วย  bash tools/set-dash-password.sh  จะได้แบบที่คั่นด้วย : ");
    process.exit(1);
  }

  const watcher = createWatcher(opts);
  const timer = setInterval(watcher.poll, opts.poll);
  timer.unref?.();
  watcher.poll();

  const gate = Auth.createGate({
    hash: process.env.DASH_PASSWORD_HASH,
    // ไม่ได้ตั้งกุญแจเซ็น = สุ่มใหม่ทุกครั้งที่สตาร์ท ตั๋วเก่าใช้ไม่ได้
    // ปลอดภัยแต่ไม่สะดวก จึงเตือนไว้ตอนสตาร์ทว่าควรตั้ง
    secret: process.env.DASH_SESSION_SECRET || crypto.randomBytes(32).toString("hex"),
  });

  const server = http.createServer((req, res) => {
    // ด่านอยู่ก่อนทุกเส้นทาง เพราะข้อมูลอยู่ใน /api/* ไม่ใช่ในหน้า html
    // ถ้ากั้นแต่หน้าแรก คนที่รู้ /api/snapshot ก็อ่านทุนในบัญชีได้โดยไม่ต้องมีรหัส
    if (gate.required) {
      const decided = guard(req, res, gate);
      if (decided) return;
    }
    if (req.url.startsWith("/api/stream")) {
      res.writeHead(200, {
        "content-type": "text/event-stream; charset=utf-8",
        "cache-control": "no-store",
        connection: "keep-alive",
      });
      watcher.addClient(res);
      const beat = setInterval(() => res.write(": ping\n\n"), 25000);
      req.on("close", () => {
        clearInterval(beat);
        watcher.removeClient(res);
      });
      return;
    }
    if (req.url.startsWith("/api/backtest")) {
      res.writeHead(200, { "content-type": MIME[".json"], "cache-control": "no-store" });
      res.end(JSON.stringify(watcher.backtestView(), null, 2));
      return;
    }
    if (req.url.startsWith("/api/snapshot")) {
      res.writeHead(200, { "content-type": MIME[".json"], "cache-control": "no-store" });
      res.end(JSON.stringify(watcher.snapshot(), null, 2));
      return;
    }
    serveStatic(req, res);
  });

  server.on("error", (err) => {
    if (err.code === "EADDRINUSE") {
      console.error(`พอร์ต ${opts.port} มีคนใช้อยู่ — ลอง --port ${opts.port + 1}`);
      process.exit(1);
    }
    throw err;
  });

  server.listen(opts.port, opts.host, () => {
    const url = `http://${opts.host}:${opts.port}`;
    if (process.env.DASH_PASSWORD_HASH) {
      console.log("ด่านรหัส: เปิด" + (process.env.DASH_SESSION_SECRET
        ? ""
        : " (ไม่ได้ตั้ง DASH_SESSION_SECRET — รีสตาร์ทแล้วทุกคนต้องล็อกอินใหม่)"));
    } else if (opts.host !== "127.0.0.1" && opts.host !== "localhost") {
      console.log("!! ไม่ได้ตั้ง DASH_PASSWORD_HASH และเปิดพอร์ตนี้ให้เครื่องอื่นเห็น");
      console.log("   ใครเข้าถึง " + url + " ได้ ก็อ่านทุนและออเดอร์ในบัญชีได้ทั้งหมด");
    }
    const exists = fs.existsSync(path.join(opts.logs, "audit.jsonl"));
    const hasBacktest = fs.existsSync(opts.backtest);
    console.log(`
Dashboard พร้อมแล้ว   ${url}
เฝ้าไฟล์ที่            ${opts.logs}
แท็บ backtest         ${hasBacktest ? opts.backtest : "ยังไม่มีไฟล์ — ลองรัน  tradebot --backtest --days 90"}
${exists ? "" : "ยังไม่มี audit.jsonl — ลองรัน  tradebot --dry-run --iterations 30\n"}กด Ctrl+C เพื่อหยุด (ไม่กระทบบอทที่กำลังรันอยู่)
`);
    if (opts.open) {
      const cmd = process.platform === "win32" ? "cmd" : process.platform === "darwin" ? "open" : "xdg-open";
      const args = process.platform === "win32" ? ["/c", "start", "", url] : [url];
      try {
        spawn(cmd, args, { detached: true, stdio: "ignore" }).unref();
      } catch {
        /* เปิดไม่ได้ก็ไม่เป็นไร ผู้ใช้เปิดเองได้ */
      }
    }
  });

  const stop = () => {
    clearInterval(timer);
    server.close(() => process.exit(0));
  };
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
}

if (require.main === module) main();

module.exports = { parseArgs, createWatcher };
