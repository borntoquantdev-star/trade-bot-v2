#!/usr/bin/env bash
# ตั้งรหัสของหน้าแดชบอร์ด — ถามรหัสจากแป้นพิมพ์ ไม่รับเป็น argument
#
#   bash tools/set-dash-password.sh
#
# ทำไมต้องมีสคริปต์นี้แทนคำสั่งยาว ๆ บรรทัดเดียว: คำสั่งยาวบรรทัดเดียวที่ต้อง
# พิมพ์รหัสตอบกลางทางใช้ได้แค่ในหน้าต่างที่มี terminal จริง และคนมักเอาไปวางใน
# ที่ที่ไม่มี (ช่องรันคำสั่งของผู้ช่วย AI, ssh ที่ไม่ได้ -t) แล้วมันเงียบ ๆ ไม่ทำอะไร
# ที่แย่กว่านั้นคือคนเอารหัสไปวางในช่องข้อความแจ้งเตือน ซึ่งทำให้รหัสขึ้นจอ
# สคริปต์นี้ตรวจเรื่องนั้นให้เองและบอกตรง ๆ ว่าต้องไปทำที่ไหน
set -euo pipefail

cd "$(dirname "$0")/.."

if [ ! -t 0 ]; then
  echo "ที่นี่ไม่มีแป้นพิมพ์ให้พิมพ์รหัส (stdin ไม่ใช่ terminal)" >&2
  echo "ให้รันในหน้าต่าง terminal จริง เช่น Browser terminal ของผู้ให้บริการ" >&2
  echo "หรือ ssh -t root@<ip> แล้วค่อยรันคำสั่งนี้" >&2
  exit 1
fi

command -v node >/dev/null || { echo "ไม่มี node ในเครื่องนี้" >&2; exit 1; }

umask 077
printf 'รหัสใหม่ (ไม่ขึ้นจอ อย่างน้อย 8 ตัว): '
read -rs FIRST
printf '\nพิมพ์อีกครั้งให้ตรงกัน: '
read -rs SECOND
printf '\n'

if [ "$FIRST" != "$SECOND" ]; then
  echo "สองครั้งไม่ตรงกัน ยังไม่เปลี่ยนอะไร" >&2
  exit 1
fi

# ให้ password.js เป็นคนตัดสินเรื่องความยาว เพื่อไม่ให้มีกฎสองที่ที่ขัดกันเอง
HASH=$(printf '%s' "$FIRST" | node dashboard/password.js)

# ตรวจว่า hash ที่ได้ยืนยันรหัสที่พิมพ์ไปจริง ก่อนจะเขียนทับของเดิม
# ถ้าข้อนี้พลาด ของที่เสียคือทางเข้าของเจ้าของเอง
printf '%s' "$FIRST" | HASH="$HASH" node -e '
const {verifyPassword} = require("./dashboard/lib/auth.js");
let input = "";
process.stdin.on("data", (c) => { input += c; });
process.stdin.on("end", () => {
  if (!verifyPassword(input, process.env.HASH)) {
    console.error("hash ที่ได้ยืนยันรหัสที่พิมพ์ไม่ได้ ไม่เขียนอะไรทั้งนั้น");
    process.exit(1);
  }
});
'
unset FIRST SECOND

ENV_FILE=config/dash.env
if [ ! -f "$ENV_FILE" ]; then
  printf '# ตั้งโดย tools/set-dash-password.sh\n' > "$ENV_FILE"
fi
# กุญแจเซ็นตั๋วมีอยู่แล้วก็ไม่แตะ ไม่งั้นทุกคนที่ล็อกอินอยู่จะหลุดทุกครั้งที่เปลี่ยนรหัส
if ! grep -q '^DASH_SESSION_SECRET=.' "$ENV_FILE"; then
  SECRET=$(node -e 'console.log(require("node:crypto").randomBytes(32).toString("hex"))')
  sed -i '/^DASH_SESSION_SECRET=/d' "$ENV_FILE"
  printf 'DASH_SESSION_SECRET=%s\n' "$SECRET" >> "$ENV_FILE"
  unset SECRET
fi
sed -i '/^DASH_PASSWORD_HASH=/d' "$ENV_FILE"
printf 'DASH_PASSWORD_HASH=%s\n' "$HASH" >> "$ENV_FILE"
chmod 600 "$ENV_FILE"
unset HASH

echo "เขียน $ENV_FILE แล้ว (สิทธิ์ 600)"

# รหัสถูกอ่านตอนคอนเทนเนอร์เกิด ฉะนั้นถ้ามันรันอยู่ต้องสร้างใหม่ ไม่ใช่แค่ restart
if command -v docker >/dev/null && docker compose --profile dash ps --services --filter status=running 2>/dev/null | grep -qx dash; then
  echo "สร้างคอนเทนเนอร์แดชบอร์ดใหม่ให้อ่านรหัสใหม่..."
  # --force-recreate ไม่ใช่ความเรียบร้อย: ค่าตัวแปรถูกฝังตอนคอนเทนเนอร์เกิด
  # restart เฉย ๆ จะรันต่อด้วยรหัสเก่าโดยไม่มีอะไรบอก
  docker compose --profile dash up -d --force-recreate dash

  # ปิดท้ายด้วยการดูว่ามันขึ้นจริง · เซิร์ฟเวอร์ไม่ยอมสตาร์ทถ้า hash ที่ได้รับ
  # อ่านไม่ออก ฉะนั้นถ้าตรงนี้ไม่ขึ้น แปลว่าค่าถูกทำให้เสียระหว่างทาง
  sleep 3
  if [ "$(docker inspect -f '{{.State.Running}}' trade-bot-dash-1 2>/dev/null)" != "true" ]; then
    echo "คอนเทนเนอร์ไม่ขึ้น — log บอกว่า:" >&2
    docker compose --profile dash logs --tail 8 dash >&2
    exit 1
  fi
else
  echo "เปิดแดชบอร์ดด้วย:  docker compose --profile dash up -d"
fi
echo "เสร็จ · ลองล็อกอินได้เลย"
