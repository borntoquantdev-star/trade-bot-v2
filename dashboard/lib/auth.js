/* ด่านรหัสของแดชบอร์ด — มีเมื่อตั้งรหัสไว้ ไม่มีเมื่อไม่ได้ตั้ง
 *
 * แดชบอร์ดนี้ออกแบบมาให้เปิดในเครื่องตัวเองแบบไม่ต้องตั้งอะไรเลย และนั่นยังเป็น
 * ค่าตั้งต้น: ไม่มี DASH_PASSWORD_HASH ก็ไม่มีด่าน เหมือนเดิมทุกอย่าง
 * ด่านนี้มีไว้สำหรับกรณีเดียวคือเอาแดชบอร์ดขึ้นเน็ต ซึ่งหน้านี้แสดงทุนในบัญชี
 * ออเดอร์ และประวัติการตัดสินใจ — ของที่ไม่ควรให้ใครเดินผ่านมาอ่าน
 *
 * สิ่งที่ตั้งใจไม่ทำ: ไม่มีผู้ใช้หลายคน ไม่มีสมัครสมาชิก ไม่มีลืมรหัส
 * รหัสเดียวร่วมกัน เก็บเป็น hash เท่านั้น และไม่มีอะไรในนี้เขียนไฟล์
 *
 * ไม่มี dependency เหมือนทั้งโฟลเดอร์นี้ — scrypt กับ hmac มาจาก node เอง
 */

"use strict";

const crypto = require("node:crypto");

// scrypt ที่พารามิเตอร์แนะนำของ node (N=16384) ใช้เวลาราว 50-100 ms ต่อครั้ง
// ซึ่งคือจุดประสงค์: การเดารหัสแบบยิงรัวแพงขึ้นเป็นหมื่นเท่าเทียบกับ sha256
const SCRYPT = Object.freeze({ N: 16384, r: 8, p: 1, keylen: 32 });
const COOKIE = "tradebot_dash";
const SESSION_TTL_MS = 12 * 60 * 60 * 1000;

// การเดารหัสถูกเบรกด้วย "รอนานขึ้นเรื่อย ๆ" ไม่ใช่ "ล็อกเป็นสิบนาที"
// ของเดิมคือผิด 5 ครั้งแล้วล็อก 15 นาที ซึ่งในการใช้จริงลงโทษเจ้าของเครื่อง
// มากกว่าคนเดา: เจ้าของพิมพ์ผิดห้าทีก็เข้าบ้านตัวเองไม่ได้ครึ่งชั่วโมง
// ขณะที่สคริปต์เดารหัสไม่สนใจว่าจะต้องรอ เพราะมันไม่ได้นั่งรอ
// แบบนี้มนุษย์ที่พิมพ์ผิดเสียเวลาไม่กี่วินาที แต่การยิงรัวตายสนิทเพราะ
// ครั้งที่สิบขึ้นไปได้คำตอบละหนึ่งนาที และ traefik จำกัดความถี่อีกชั้น
const FREE_TRIES = 3;
const DELAY_STEP_MS = 2000;
const MAX_DELAY_MS = 60 * 1000;
// ไม่มีใครลองเลยสิบนาที = ลืมเรื่องเก่าทั้งหมด
const FORGET_MS = 10 * 60 * 1000;

/** เก็บรหัสเป็นข้อความบรรทัดเดียวที่พาพารามิเตอร์ของตัวเองไปด้วย
 *
 * **คั่นด้วย `:` ไม่ใช่ `$` ซึ่งเป็นรูปแบบมาตรฐานของ scrypt** เพราะค่านี้ต้องเดินทาง
 * ผ่าน `env_file` ของ docker compose และ **compose แปลง `$ชื่อ` เป็นค่าตัวแปร**
 * hash ที่มี `$abc...` อยู่กลางจึงถูกกินหายไปเงียบ ๆ เหลือ hash พิการที่ไม่ตรงกับ
 * รหัสอะไรเลย — เจอจริงบน VPS 3 ธ.ค. 2026 เสียเวลาไปครึ่งชั่วโมงกับคำถาม
 * "ตั้งรหัสแล้วทำไมใส่ไม่ผ่าน" และมันฟลุ้คใช้ได้รอบแรกเพราะ salt รอบนั้นขึ้นต้น
 * ด้วยตัวที่ compose ไม่นับเป็นชื่อตัวแปร
 * `:` ไม่มีความหมายกับ compose และ base64 ไม่เคยมี `:` อยู่ในตัวอักษรของมัน
 */
function hashPassword(password, salt) {
  const use = salt || crypto.randomBytes(16);
  const key = crypto.scryptSync(password, use, SCRYPT.keylen, {
    N: SCRYPT.N,
    r: SCRYPT.r,
    p: SCRYPT.p,
  });
  return [
    "scrypt",
    SCRYPT.N,
    SCRYPT.r,
    SCRYPT.p,
    use.toString("base64"),
    key.toString("base64"),
  ].join(":");
}

/** แยกส่วนของ hash · รับทั้งแบบคั่น `:` (ของเรา) และ `$` (ที่เคยเขียนไว้)
 *  คืน null เมื่ออ่านไม่ออก ซึ่งรวมถึง hash ที่ถูก compose กินไปบางส่วน */
function parseHash(stored) {
  if (typeof stored !== "string") return null;
  const parts = stored.trim().split(stored.startsWith("scrypt:") ? ":" : "$");
  if (parts.length !== 6 || parts[0] !== "scrypt") return null;
  const [, n, r, p, salt, key] = parts;
  if (![n, r, p].every((x) => /^[0-9]+$/.test(x))) return null;
  // ของที่ถูกกินไปมักเหลือช่องว่าง ๆ หรือ base64 ที่สั้นผิดปกติ
  if (!salt || !key || key.length < 40) return null;
  return { n: Number(n), r: Number(r), p: Number(p), salt, key };
}

/** จริงเมื่อค่านี้เป็น hash ที่ใช้ได้ · ให้เซิร์ฟเวอร์ล้มตอนสตาร์ทได้แทนที่จะ
 *  ปฏิเสธรหัสที่ถูกไปทั้งวันโดยไม่มีใครรู้ว่าทำไม */
function looksLikeHash(stored) {
  return parseHash(stored) !== null;
}

/** จริงเมื่อรหัสตรง · false เมื่อไม่ตรงหรือ hash อ่านไม่ออก ไม่โยน */
function verifyPassword(password, stored) {
  const parsed = parseHash(stored);
  if (!parsed) return false;
  const { n, r, p, salt, key: expected } = parsed;
  let key;
  try {
    key = crypto.scryptSync(String(password), Buffer.from(salt, "base64"), SCRYPT.keylen, {
      N: n,
      r,
      p,
    });
  } catch {
    return false;
  }
  const want = Buffer.from(expected, "base64");
  // ความยาวต่างกันทำให้ timingSafeEqual โยน จึงเทียบความยาวก่อน
  if (want.length !== key.length) return false;
  return crypto.timingSafeEqual(want, key);
}

/** ตั๋วเข้าใช้: เวลาออกตั๋ว + ลายเซ็น ไม่มีอะไรให้แก้ฝั่งเบราว์เซอร์ */
function signSession(secret, issuedAt) {
  const stamp = String(issuedAt);
  const mac = crypto.createHmac("sha256", secret).update(stamp).digest("base64url");
  return `${stamp}.${mac}`;
}

function readSession(secret, token, now, ttl = SESSION_TTL_MS) {
  if (typeof token !== "string" || !token.includes(".")) return false;
  const [stamp, mac] = token.split(".", 2);
  const issued = Number(stamp);
  if (!Number.isFinite(issued)) return false;
  const want = Buffer.from(signSession(secret, issued).split(".")[1], "base64url");
  const got = Buffer.from(mac, "base64url");
  if (want.length !== got.length || !crypto.timingSafeEqual(want, got)) return false;
  // ตั๋วที่ลงวันที่ในอนาคตถือว่าใช้ไม่ได้ ไม่ใช่ใช้ได้นานเป็นพิเศษ
  return issued <= now && now - issued < ttl;
}

function parseCookies(header) {
  const out = {};
  for (const piece of String(header || "").split(";")) {
    const at = piece.indexOf("=");
    if (at < 0) continue;
    out[piece.slice(0, at).trim()] = piece.slice(at + 1).trim();
  }
  return out;
}

/** หน้าใส่รหัส · ไม่มีชื่อบัญชี ไม่มีตัวเลข ไม่มีอะไรที่ยังไม่ได้ล็อกอินก็อ่านได้ */
function loginPage({ failed = false, wait = 0 } = {}) {
  const seconds = Math.ceil(wait / 1000);
  const message = failed
    ? seconds > 0
      ? `รหัสไม่ถูกต้อง · คำตอบนี้ถูกถ่วงไว้ ${seconds} วินาที ผิดอีกจะช้าขึ้นอีก`
      : "รหัสไม่ถูกต้อง"
    : "";
  return `<!doctype html>
<html lang="th"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Trade Bot</title>
<style>
  :root { color-scheme: dark }
  body { margin:0; min-height:100vh; display:grid; place-items:center;
         background:#14110e; color:#f1e9dd;
         font-family:system-ui,-apple-system,"Segoe UI",sans-serif }
  form { background:#1d1915; border:1px solid #2e2823; border-radius:18px;
         padding:32px; width:min(360px,calc(100vw - 32px)) }
  h1 { margin:0 0 4px; font-size:17px; letter-spacing:.02em }
  p.sub { margin:0 0 20px; color:#9a9088; font-size:13px }
  label { display:block; font-size:12px; color:#9a9088; margin-bottom:6px }
  input { width:100%; box-sizing:border-box; padding:11px 12px; border-radius:11px;
          border:1px solid #3a332c; background:#14110e; color:#f1e9dd; font-size:15px }
  input:focus { outline:2px solid #ff6b3d; outline-offset:1px; border-color:#ff6b3d }
  button { margin-top:16px; width:100%; padding:11px; border:0; border-radius:11px;
           background:#ff6b3d; color:#14110e; font-size:15px; font-weight:600; cursor:pointer }
  .msg { margin-top:14px; font-size:13px; color:#ff8f6b; min-height:1em }
</style></head>
<body><form method="post" action="/login">
  <h1>Trade Bot</h1>
  <p class="sub">หน้านี้ต้องใส่รหัสก่อน</p>
  <label for="p">รหัส</label>
  <input id="p" name="password" type="password" autocomplete="current-password" autofocus required>
  <button type="submit">เข้าดู</button>
  <div class="msg">${message}</div>
</form></body></html>`;
}

/** ตัวนับการเดารหัสต่อหนึ่งที่มา · อยู่ในหน่วยความจำ รีสตาร์ทแล้วเริ่มใหม่ */
function createGate({ hash, secret, now = Date.now } = {}) {
  const tries = new Map();

  function state(who, at) {
    const row = tries.get(who);
    if (!row || at - row.last >= FORGET_MS) return { count: 0, last: 0 };
    return row;
  }

  return {
    /** ไม่ได้ตั้งรหัส = ไม่มีด่าน และนั่นคือค่าตั้งต้นของการรันในเครื่อง */
    required: Boolean(hash),

    /** ต้องถ่วงคำตอบของที่มานี้นานเท่าไหร่ (ms) · 0 = ตอบได้เลย
     *  ไม่มีสถานะ "เข้าไม่ได้" อีกแล้ว มีแต่ "ตอบช้าลง" */
    waitFor(who, at = now()) {
      const { count } = state(who, at);
      if (count <= FREE_TRIES) return 0;
      const steps = count - FREE_TRIES - 1;
      return Math.min(DELAY_STEP_MS * 2 ** steps, MAX_DELAY_MS);
    },

    /** จริงเมื่อคำขอนี้มีตั๋วที่ใช้ได้ */
    allows(req, at = now()) {
      if (!hash) return true;
      return readSession(secret, parseCookies(req.headers?.cookie)[COOKIE], at);
    },

    /** คืนตั๋วเมื่อรหัสถูก · null เมื่อผิด
     *  รหัสถูกเข้าได้เสมอ ไม่ว่าก่อนหน้านี้จะผิดมากี่ครั้ง — การปฏิเสธรหัสที่ถูก
     *  คือการล็อกเจ้าของออกจากของตัวเอง ซึ่งไม่ได้กันคนเดารหัสเพิ่มเลย */
    login(password, who, at = now()) {
      if (!verifyPassword(password, hash)) {
        const row = state(who, at);
        tries.set(who, { count: row.count + 1, last: at });
        return null;
      }
      tries.delete(who);
      return signSession(secret, at);
    },

    /** Secure เฉพาะเมื่อมาทาง https จริง ไม่งั้นเบราว์เซอร์จะไม่ส่งคุกกี้กลับมาเลย
     *  ตอนเปิดในเครื่องผ่าน http และคนใช้จะล็อกอินไม่ได้โดยไม่มีอะไรบอก */
    /* SameSite=Lax ไม่ใช่ Strict · Strict ห้ามเบราว์เธอร์ส่งคุกกี้
     * เมื่อคนกดลิงก์มาจากที่อื่น (แชท อีเมล บุ๊กมาร์กบางแบบ)
     * คนที่ล้อกอินไว้แล้วจึงเจอหน้าใส่รหัสอีกรอบ
     * โดยไม่มีอะไรอธิบาย · Lax ส่งคุกกี้ตอนเปิดหน้าแบบ GET
     * แต่ยังกัน POST ข้ามเว็บ หน้าสั่งงานของ board เป็น POST ทุกตัว */
    cookie(token, secure) {
      const bits = [
        `${COOKIE}=${token}`,
        "Path=/",
        "HttpOnly",
        "SameSite=Lax",
        `Max-Age=${Math.floor(SESSION_TTL_MS / 1000)}`,
      ];
      if (secure) bits.push("Secure");
      return bits.join("; ");
    },

    clearCookie() {
      return `${COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0`;
    },
  };
}

module.exports = {
  COOKIE,
  FORGET_MS,
  FREE_TRIES,
  MAX_DELAY_MS,
  SESSION_TTL_MS,
  createGate,
  hashPassword,
  looksLikeHash,
  loginPage,
  parseCookies,
  readSession,
  signSession,
  verifyPassword,
};
