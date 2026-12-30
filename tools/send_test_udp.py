#!/usr/bin/env python3
"""Send fake WSJT-X UDP packets (Status, Decodes, Logged ADIF) to hamft so you can test the WSJT-X link
without a radio.   usage: python3 tools/send_test_udp.py [port]     (default 2237)"""
import socket, struct, sys, time, datetime

port = int(sys.argv[1]) if len(sys.argv) > 1 else 2237
MAGIC, SCHEMA = 0xADBCCBDA, 3


def s(t):
    b = t.encode()
    return struct.pack(">I", len(b)) + b


def head(typ):
    return struct.pack(">III", MAGIC, SCHEMA, typ) + s("WSJT-X")


def status():
    return (head(1) + struct.pack(">Q", 14074000) + s("FT8") + s("JA1ABC") + s("-12") + s("FT8") + b"\x00\x00\x01" +
            struct.pack(">II", 1500, 1500) + s("E25YNH") + s("OK02LT") + s("PM95") + b"\x00" + s("") + b"\x00\x00" +
            struct.pack(">II", 50, 15))


def decode(ms, snr, dt, df, msg):
    return head(2) + b"\x01" + struct.pack(">IidI", ms, snr, dt, df) + s("~") + s(msg) + b"\x00\x00"


def logged(call, grid):
    now = datetime.datetime.now(datetime.timezone.utc)
    rec = (f"<call:{len(call)}>{call} <gridsquare:{len(grid)}>{grid} <mode:3>FT8 <rst_sent:3>-10 <rst_rcvd:3>-12 "
           f"<qso_date:8>{now:%Y%m%d} <time_on:6>{now:%H%M%S} <band:3>20m <freq:9>14.074500 <station_callsign:6>E25YNH "
           f"<my_gridsquare:6>OK02LT <eor>")
    return head(12) + s("\n<adif_ver:5>3.1.0\n<programid:6>WSJT-X\n<EOH>\n" + rec)


sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
dst = ("127.0.0.1", port)
now = datetime.datetime.now(datetime.timezone.utc)
ms = ((now.hour * 60 + now.minute) * 60 + now.second) * 1000
sk.sendto(status(), dst)
for snr, dt, df, msg in [(-9, 0.2, 1236, "CQ JA1ABC PM95"), (-15, 0.1, 812, "CQ DX VK2XYZ QF56"),
                         (-4, 0.3, 2105, "E25YNH HS0ZZZ -04"), (-12, 0.0, 1530, "DU1AAA 9V1FFF RR73")]:
    sk.sendto(decode(ms, snr, dt, df, msg), dst)
    time.sleep(0.05)
sk.sendto(logged("ZL1TEST", "RF73"), dst)
print("sent: 1 status, 4 decodes, 1 logged QSO (ZL1TEST) to UDP", port)
