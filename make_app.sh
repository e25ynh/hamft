#!/bin/bash
# Creates "hamft.app" on the Desktop: double-click = start hamft in the background + open the web page + a small pop-up.
# Double-click again while it is running = pop-up with "Stop hamft".
# usage: bash ~/hamft/make_app.sh
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/Desktop/hamft.app"
TMP="$(mktemp -d)"
cat > "$TMP/hamft.applescript" <<AS
on run
	set theURL to "http://127.0.0.1:8737/"
	set isUp to false
	try
		do shell script "/usr/bin/curl -s -m 2 -o /dev/null " & theURL & "api/state"
		set isUp to true
	end try
	if isUp then
		set r to button returned of (display dialog "hamft กำลังทำงานอยู่" & return & theURL buttons {"Stop hamft", "เปิดหน้าเว็บ"} default button "เปิดหน้าเว็บ" with title "hamft")
		if r is "Stop hamft" then
			do shell script "/usr/bin/pkill -f '$DIR/[h]amft.py' || true"
			display notification "hamft หยุดแล้ว" with title "hamft"
		else
			open location theURL
		end if
	else
		do shell script "export PATH=/opt/homebrew/bin:/usr/local/bin:\$PATH; nohup python3 '$DIR/hamft.py' --no-browser >/dev/null 2>&1 &"
		delay 2
		open location theURL
		display dialog "hamft เริ่มทำงานแล้ว" & return & "หน้าเว็บ: " & theURL & return & return & "เปิดแอปนี้อีกครั้งเพื่อหยุดโปรแกรม" buttons {"OK"} default button "OK" with title "hamft" giving up after 20
	end if
end run
AS
rm -rf "$APP"
osacompile -o "$APP" "$TMP/hamft.applescript"
rm -rf "$TMP"
echo "สร้างแล้ว: $APP"
echo "ดับเบิลคลิก hamft บน Desktop เพื่อเริ่มใช้งาน (ลากไปวางที่ Dock ได้)"
