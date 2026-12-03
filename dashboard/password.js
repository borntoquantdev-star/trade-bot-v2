/* ทำ hash ของรหัสแดชบอร์ด — รับรหัสทาง stdin ไม่รับทาง argument
 *
 *   node dashboard/password.js
 *   (พิมพ์รหัส กด Enter)
 *
 * ทำไมไม่รับเป็น argument: argument ไปอยู่ใน history ของ shell และใน ps ของทั้งเครื่อง
 * สิ่งที่พิมพ์ออกมาคือ hash เอาไปใส่ DASH_PASSWORD_HASH ได้ · ตัวรหัสจริงไม่ถูกเก็บที่ไหน
 * และสคริปต์นี้ไม่เขียนไฟล์ ไม่ส่งอะไรออกเน็ต
 */

"use strict";

const { hashPassword } = require("./lib/auth.js");

let input = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => { input += chunk; });
process.stdin.on("end", () => {
  const password = input.replace(/\r?\n$/, "");
  if (password.length < 8) {
    console.error("รหัสสั้นเกินไป ขอ 8 ตัวขึ้นไป (หน้านี้อยู่บนเน็ต ใครก็ลองเดาได้)");
    process.exit(1);
  }
  console.log(hashPassword(password));
});
