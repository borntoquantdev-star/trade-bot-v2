/* เทสด่านรหัสของแดชบอร์ด
 *
 * ด่านนี้คือสิ่งเดียวที่กั้นระหว่างทุนในบัญชีกับอินเทอร์เน็ต เทสชุดนี้จึงไม่ได้ถาม
 * ว่า "ใส่รหัสถูกแล้วเข้าได้ไหม" เท่านั้น แต่ถามว่าทางอ้อมทุกทางที่คิดออกถูกปิดแล้ว
 * นาฬิกาถูกส่งเข้าไปทุกครั้งเพื่อให้เรื่องวันหมดอายุทดสอบได้โดยไม่ต้องรอ 12 ชั่วโมง
 */

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");

const Auth = require("../lib/auth.js");

const PASSWORD = "เปิดด้วยรหัสนี้ 42";
const HASH = Auth.hashPassword(PASSWORD);
const SECRET = "ความลับของเซิร์ฟเวอร์";

function req(cookie) {
  return { headers: cookie ? { cookie } : {} };
}

function gate(now) {
  return Auth.createGate({ hash: HASH, secret: SECRET, now: () => now });
}

test("รหัสถูกผ่าน รหัสผิดไม่ผ่าน", () => {
  assert.equal(Auth.verifyPassword(PASSWORD, HASH), true);
  assert.equal(Auth.verifyPassword(PASSWORD + " ", HASH), false);
  assert.equal(Auth.verifyPassword("", HASH), false);
});

test("hash ต้องไม่มี $ เลย เพราะ docker compose จะกินมัน", () => {
  // นี่คือบั๊กที่เสียเวลาไปครึ่งชั่วโมงบน VPS: รูปแบบมาตรฐานของ scrypt คั่นด้วย $
  // compose อ่าน `$XNVfxde...` ในไฟล์ env เป็นชื่อตัวแปร แทนค่าว่างให้
  // คอนเทนเนอร์จึงได้ hash พิการ แล้ว "ทุกรหัสใส่ไม่ผ่าน" โดยไม่มีอะไรฟ้อง
  // เทสนี้ไม่ได้เรื่องความสวยงาม มันกันอาการที่วินิจฉัยยากที่สุดของด่านนี้
  for (let i = 0; i < 20; i += 1) {
    assert.ok(!Auth.hashPassword("รหัสอะไรก็ได้ 1234").includes("$"));
  }
});

test("hash แบบเก่าที่คั่นด้วย $ ยังอ่านได้ ไฟล์ที่เขียนไว้แล้วจะไม่พัง", () => {
  const salt = Buffer.from("saltของเดิม16");
  const key = require("node:crypto")
    .scryptSync("รหัสเดิมนะ", salt, 32, { N: 16384, r: 8, p: 1 })
    .toString("base64");
  const legacy = `scrypt$16384$8$1$${salt.toString("base64")}$${key}`;
  assert.equal(Auth.verifyPassword("รหัสเดิมนะ", legacy), true);
  assert.equal(Auth.verifyPassword("รหัสอื่น", legacy), false);
});

test("hash ที่ถูกกินไปบางส่วนถูกจับได้ ไม่ใช่กลายเป็นรหัสที่ไม่มีใครใส่ผ่าน", () => {
  const good = Auth.hashPassword("รหัสที่ดีพอ 1234");
  assert.equal(Auth.looksLikeHash(good), true);
  // รูปร่างจริงที่ compose ทำไว้: salt หายไปทั้งก้อน
  assert.equal(Auth.looksLikeHash("scrypt$16384$8$1==/hTq0qvQ8Yk="), false);
  for (const bad of ["", "scrypt:16384:8:1::", "scrypt:16384:8:1:c2FsdA==:sั้น", null]) {
    assert.equal(Auth.looksLikeHash(bad), false, `${bad}`);
  }
});

test("hash ของรหัสเดียวกันสองครั้งไม่เหมือนกัน เพราะเกลือคนละตัว", () => {
  assert.notEqual(Auth.hashPassword(PASSWORD), Auth.hashPassword(PASSWORD));
  // แต่ทั้งคู่ต้องยืนยันรหัสเดิมได้
  assert.equal(Auth.verifyPassword(PASSWORD, Auth.hashPassword(PASSWORD)), true);
});

test("hash ที่อ่านไม่ออกไม่ใช่ประตูเปิด", () => {
  for (const bad of ["", "x", "scrypt:1:2:3", "md5:1:8:1:aaa:bbb", null, undefined, 42]) {
    assert.equal(Auth.verifyPassword(PASSWORD, bad), false, `${bad}`);
  }
});

test("ไม่ได้ตั้งรหัสไว้ = ไม่มีด่าน (การรันในเครื่องต้องไม่ต้องตั้งอะไร)", () => {
  const open = Auth.createGate({});
  assert.equal(open.required, false);
  assert.equal(open.allows(req()), true);
});

test("ตั้งรหัสแล้วคำขอที่ไม่มีคุกกี้เข้าไม่ได้", () => {
  const g = gate(1000);
  assert.equal(g.required, true);
  assert.equal(g.allows(req(), 1000), false);
  assert.equal(g.allows(req("other=1"), 1000), false);
});

test("ตั๋วที่ออกให้เข้าได้ ตั๋วที่ถูกแก้เข้าไม่ได้", () => {
  const g = gate(1000);
  const token = g.login(PASSWORD, "1.1.1.1", 1000);
  assert.ok(token);
  assert.equal(g.allows(req(`tradebot_dash=${token}`), 1000), true);
  // แก้เวลาในตั๋วให้ใหม่กว่า โดยไม่มีกุญแจเซ็นใหม่
  const faked = `${2000}.${token.split(".")[1]}`;
  assert.equal(g.allows(req(`tradebot_dash=${faked}`), 2000), false);
});

test("ตั๋วหมดอายุหลัง 12 ชั่วโมง", () => {
  const g = gate(0);
  const token = g.login(PASSWORD, "1.1.1.1", 0);
  assert.equal(g.allows(req(`tradebot_dash=${token}`), Auth.SESSION_TTL_MS - 1), true);
  assert.equal(g.allows(req(`tradebot_dash=${token}`), Auth.SESSION_TTL_MS), false);
});

test("ตั๋วที่ลงวันที่ในอนาคตใช้ไม่ได้", () => {
  const g = gate(0);
  const token = Auth.signSession(SECRET, 10_000);
  assert.equal(g.allows(req(`tradebot_dash=${token}`), 5_000), false);
});

test("กุญแจเซ็นคนละตัวอ่านตั๋วของกันไม่ได้", () => {
  const mine = Auth.createGate({ hash: HASH, secret: "ก", now: () => 0 });
  const theirs = Auth.createGate({ hash: HASH, secret: "ข", now: () => 0 });
  const token = theirs.login(PASSWORD, "1.1.1.1", 0);
  assert.equal(mine.allows(req(`tradebot_dash=${token}`), 0), false);
});

test("สามครั้งแรกไม่ต้องรอ แล้วเวลารอเพิ่มเป็นเท่าตัว ชนเพดานหนึ่งนาที", () => {
  const g = gate(0);
  const waits = [];
  for (let i = 0; i < 10; i += 1) {
    assert.equal(g.login("ผิด", "9.9.9.9", 0), null);
    waits.push(g.waitFor("9.9.9.9", 0));
  }
  assert.deepEqual(waits.slice(0, 3), [0, 0, 0], "มนุษย์พิมพ์ผิดสองสามทีเป็นเรื่องปกติ");
  assert.deepEqual(waits.slice(3, 8), [2000, 4000, 8000, 16000, 32000]);
  assert.deepEqual(waits.slice(8), [Auth.MAX_DELAY_MS, Auth.MAX_DELAY_MS]);
});

test("รหัสที่ถูกเข้าได้เสมอ ไม่ว่าก่อนหน้านี้จะผิดมากี่ครั้ง", () => {
  // นี่คือสิ่งที่ของเดิมทำพลาด: มันล็อกเจ้าของออกจากของตัวเอง
  // โดยไม่ได้กันคนเดารหัสเพิ่มเลย เพราะคนเดาไม่ได้ถือรหัสที่ถูกอยู่แล้ว
  const g = gate(0);
  for (let i = 0; i < 20; i += 1) g.login("ผิด", "9.9.9.9", 0);
  assert.ok(g.login(PASSWORD, "9.9.9.9", 0));
});

test("การเดาของที่มาหนึ่งไม่ถ่วงคำตอบของที่มาอื่น", () => {
  const g = gate(0);
  for (let i = 0; i < 10; i += 1) g.login("ผิด", "9.9.9.9", 0);
  assert.equal(g.waitFor("8.8.8.8", 0), 0);
  assert.ok(g.login(PASSWORD, "8.8.8.8", 0));
});

test("เข้าได้แล้วตัวนับการเดารหัสถูกล้าง", () => {
  const g = gate(0);
  for (let i = 0; i < 6; i += 1) g.login("ผิด", "7.7.7.7", 0);
  assert.ok(g.waitFor("7.7.7.7", 0) > 0);
  assert.ok(g.login(PASSWORD, "7.7.7.7", 0));
  assert.equal(g.waitFor("7.7.7.7", 0), 0, "ถ้าตัวนับไม่ถูกล้างตรงนี้จะยังถ่วงอยู่");
});

test("เงียบไปสิบนาทีแล้วเริ่มนับใหม่", () => {
  const g = gate(0);
  for (let i = 0; i < 10; i += 1) g.login("ผิด", "9.9.9.9", 0);
  assert.equal(g.waitFor("9.9.9.9", Auth.FORGET_MS), 0);
});

test("คุกกี้ปิด javascript และข้ามเว็บไซต์เสมอ และใส่ Secure เฉพาะบน https", () => {
  const g = gate(0);
  const onHttps = g.cookie("t", true);
  const onHttp = g.cookie("t", false);
  for (const c of [onHttps, onHttp]) {
    assert.match(c, /HttpOnly/);
    assert.match(c, /SameSite=Lax/);
  assert.doesNotMatch(c, /SameSite=Strict/);
    assert.match(c, /Path=\//);
  }
  assert.match(onHttps, /Secure/);
  assert.doesNotMatch(onHttp, /Secure/);
});

test("หน้าใส่รหัสไม่บอกอะไรกับคนที่ยังไม่ได้เข้า", () => {
  const page = Auth.loginPage();
  assert.match(page, /<form method="post" action="\/login">/);
  assert.match(page, /noindex/);
  // CSS มีตัวเลขของตัวเอง (360px) ที่ห้ามมีคือข้อมูลบัญชี
  assert.doesNotMatch(page, /equity|ทุน|halt|BTC|USDT|[0-9]+\.[0-9]+/i);
  assert.match(Auth.loginPage({ failed: true }), /รหัสไม่ถูกต้อง/);
  // บอกตรง ๆ ว่าช้าลงเท่าไหร่ ไม่ใช่ปิดประตูแล้วไม่บอกว่าเมื่อไหร่จะเปิด
  assert.match(Auth.loginPage({ failed: true, wait: 8000 }), /8 วินาที/);
});

test("อ่านคุกกี้ที่มีหลายตัวและมีเครื่องหมายเท่ากับในค่าได้", () => {
  const got = Auth.parseCookies("a=1; tradebot_dash=9.ab=cd; b=2");
  assert.equal(got.tradebot_dash, "9.ab=cd");
  assert.equal(got.a, "1");
  assert.deepEqual(Auth.parseCookies(undefined), {});
});

test("--require-password ถูกอ่านเป็นค่าตั้งต้นว่าไม่บังคับ และเปิดได้", () => {
  const Server = require("../server.js");
  assert.equal(Server.parseArgs([]).requirePassword, false);
  assert.equal(Server.parseArgs(["--require-password"]).requirePassword, true);
});

test("ด่านให้คนอื่นยืมใช้ได้: /api/auth-check ตอบ 204 เมื่อมีตั๋ว 401 เมื่อไม่มี", async () => {
  // เส้นทางนี้คือสิ่งที่ board (โปรแกรม Rust ที่ไม่มีด่านของตัวเอง) ใช้ผ่าน
  // forwardauth ของ traefik · ถ้ามันตอบ 204 ให้คนที่ไม่มีตั๋ว ทั้ง board ก็เปิดโล่ง
  const { spawn } = require("node:child_process");
  const path = require("node:path");
  const root = path.join(__dirname, "..", "..");
  const hash = Auth.hashPassword("รหัสสำหรับเทส 1234");
  const server = spawn(
    process.execPath,
    ["dashboard/server.js", "--logs", "dashboard/test", "--port", "4399"],
    { cwd: root, env: { ...process.env, DASH_PASSWORD_HASH: hash, DASH_SESSION_SECRET: "s" } },
  );
  try {
    for (let i = 0; i < 60; i += 1) {
      try {
        await fetch("http://127.0.0.1:4399/api/auth-check");
        break;
      } catch {
        await new Promise((r) => setTimeout(r, 100));
      }
    }
    const no = await fetch("http://127.0.0.1:4399/api/auth-check", { redirect: "manual" });
    assert.equal(no.status, 401);
    assert.match(await no.text(), /ต้องใส่รหัสก่อน/);

    const ticket = Auth.signSession("s", Date.now());
    const yes = await fetch("http://127.0.0.1:4399/api/auth-check", {
      headers: { cookie: `tradebot_dash=${ticket}` },
    });
    assert.equal(yes.status, 204);
  } finally {
    server.kill();
  }
});
