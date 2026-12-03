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

test("hash ของรหัสเดียวกันสองครั้งไม่เหมือนกัน เพราะเกลือคนละตัว", () => {
  assert.notEqual(Auth.hashPassword(PASSWORD), Auth.hashPassword(PASSWORD));
  // แต่ทั้งคู่ต้องยืนยันรหัสเดิมได้
  assert.equal(Auth.verifyPassword(PASSWORD, Auth.hashPassword(PASSWORD)), true);
});

test("hash ที่อ่านไม่ออกไม่ใช่ประตูเปิด", () => {
  for (const bad of ["", "x", "scrypt$1$2$3", "md5$1$8$1$aaa$bbb", null, undefined, 42]) {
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

test("รหัสผิดห้าครั้งแล้วล็อก และล็อกแม้รหัสจะถูกในครั้งที่หก", () => {
  const g = gate(0);
  for (let i = 0; i < Auth.MAX_TRIES; i += 1) {
    assert.equal(g.login("ผิด", "9.9.9.9", 0), null);
  }
  assert.equal(g.locked("9.9.9.9", 0), true);
  assert.equal(g.login(PASSWORD, "9.9.9.9", 0), null, "ล็อกแล้วรหัสถูกก็ยังไม่ให้เข้า");
  // ที่อื่นไม่ถูกล็อกไปด้วย
  assert.equal(g.locked("8.8.8.8", 0), false);
  assert.ok(g.login(PASSWORD, "8.8.8.8", 0));
});

test("ล็อกแล้วรอครบเวลาก็ลองใหม่ได้", () => {
  const g = gate(0);
  for (let i = 0; i < Auth.MAX_TRIES; i += 1) g.login("ผิด", "9.9.9.9", 0);
  assert.equal(g.locked("9.9.9.9", Auth.LOCKOUT_MS), false);
  assert.ok(g.login(PASSWORD, "9.9.9.9", Auth.LOCKOUT_MS + 1));
});

test("เข้าได้แล้วตัวนับการเดารหัสถูกล้าง", () => {
  const g = gate(0);
  g.login("ผิด", "7.7.7.7", 0);
  g.login("ผิด", "7.7.7.7", 0);
  assert.ok(g.login(PASSWORD, "7.7.7.7", 0));
  for (let i = 0; i < Auth.MAX_TRIES - 1; i += 1) g.login("ผิด", "7.7.7.7", 0);
  assert.equal(g.locked("7.7.7.7", 0), false, "ถ้าตัวนับไม่ถูกล้างตรงนี้จะล็อกแล้ว");
});

test("คุกกี้ปิด javascript และข้ามเว็บไซต์เสมอ และใส่ Secure เฉพาะบน https", () => {
  const g = gate(0);
  const onHttps = g.cookie("t", true);
  const onHttp = g.cookie("t", false);
  for (const c of [onHttps, onHttp]) {
    assert.match(c, /HttpOnly/);
    assert.match(c, /SameSite=Strict/);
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
  assert.match(Auth.loginPage({ locked: true }), /15 นาที/);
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
