# -*- coding: utf-8 -*-
"""「外からの要求がここまで届いた」記録の検証。

外から繋がらなくなった時、原因は要求がサーバーまで届いたかどうかで分かれる。
届いていればルーターの転送は生きていて、アプリが待ち切れずに諦めた
（resolveBaseUrl は4秒で打ち切る）。届いていなければ転送が効いていない。
ところが成功した要求はアクセスログに残らず（200は出ない）、「接続:」の行は
接続種別が変わった時だけなので、同じ端末では最初の1回しか出ない。
そこで /api/status に届いた外からの要求をログファイルにだけ残すようにした。

画面のログ欄を埋めないこと・pingで埋め尽くされないことも含めて確かめる。

    python scripts/test_external_hit_log.py
"""
import os, sys, tempfile, importlib.util, io

os.environ.pop("KEIRI_PYTHON", None)
os.environ["ARCHIVE_APP_DIR"] = tempfile.mkdtemp(prefix="exthit_app_")
os.environ["ARCHIVE_IPC_PORT"] = "18796"
os.environ["ARCHIVE_STARTUP_DIR"] = tempfile.mkdtemp(prefix="exthit_su_")
sys.stdout.reconfigure(encoding="utf-8")

SRC = os.environ.get("MSS_SRC") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "manga_server_app.py")
spec = importlib.util.spec_from_file_location("mss", SRC)
mod = importlib.util.module_from_spec(spec)
sys.modules["mss"] = mod
spec.loader.exec_module(mod)

OWN_V6 = "2400:4053:3be9:a000:418b:8db0:22b:ffa5"
mod._detect_global_ipv6 = lambda: OWN_V6


class FakeClient:
    def __init__(self, host): self.host = host

class FakeRequest:
    def __init__(self, host): self.client = FakeClient(host)


def hit(host):
    """/api/status を1回呼び、(画面に出た行, ファイルに増えた行) を返す。"""
    before = _read_log()
    mod.status(FakeRequest(host), "tok")
    screen = []
    while not mod._log_queue.empty():
        screen.append(mod._log_queue.get_nowait())
    after = _read_log()
    return screen, after[len(before):]


def _read_log():
    try:
        return io.open(mod.LOG_PATH, encoding="utf-8").read().splitlines()
    except FileNotFoundError:
        return []


ng = 0
def check(label, cond, detail=""):
    global ng
    if cond:
        print("  OK  " + label)
    else:
        ng += 1
        print("  NG  " + label + ("   " + detail if detail else ""))


def arrival(lines):
    return [l for l in lines if "[外部] 到達:" in l]

def conn(lines):
    return [l for l in lines if "[HTTP] 接続:" in l]


print("1) 外からのIPv4: ファイルに残り、画面には出ない")
V4 = "::ffff:49.109.230.208"
screen, added = hit(V4)
check("ファイルに到達の行が1本", len(arrival(added)) == 1, str(added))
check("到達の行に経路が入っている",
      arrival(added) and "(IPv4外部)" in arrival(added)[0], str(added))
check("画面に到達の行は出ない", not arrival(screen), str(screen))
check("初回の「接続:」は画面にも出る（従来通り）", len(conn(screen)) == 1, str(screen))
check("「接続:」はファイルにも残る（従来通り）", len(conn(added)) == 1, str(added))

print()
print("2) 同じ端末の続けざまの要求（ping）は1行も増やさない")
screen, added = hit(V4)
check("到達の行は増えない", not arrival(added), str(added))
check("画面も静か", not screen, str(screen))
for _ in range(20):
    screen, added = hit(V4)
    if arrival(added) or screen:
        break
check("20回叩いても静かなまま", not arrival(added) and not screen, str(added) + str(screen))

print()
print("3) 60秒経てばまた1行だけ残る")
mod._ext_hit_log[V4] = mod._ext_hit_log[V4] - mod._EXT_HIT_LOG_INTERVAL
screen, added = hit(V4)
check("到達の行が1本", len(arrival(added)) == 1, str(added))
check("画面は静かなまま", not screen, str(screen))

print()
print("4) LANと手元からの要求は記録しない（外からの到達だけを見たい）")
for host, name in (("192.168.0.30", "LAN"), ("127.0.0.1", "ローカル"),
                   (OWN_V6[:-4] + "1234", "同じ/64のIPv6")):
    screen, added = hit(host)
    check(name + " は到達として記録しない", not arrival(added), str(added))

print()
print("5) 外からのIPv6直結も記録する（断られた時は別のログに出るが、通った時はここだけ）")
V6 = "240a:61:1303:ae58:c57d:8183:fb50:c7d3"
screen, added = hit(V6)
check("到達の行が1本", len(arrival(added)) == 1, str(added))
check("経路はIPv6直結", arrival(added) and "(IPv6直結)" in arrival(added)[0], str(added))
check("画面に到達の行は出ない", not arrival(screen), str(screen))

print()
print("6) put_file_only は画面のキューに積まない（分離できている）")
n = len(_read_log())
mod._log_queue.put_file_only("[試験] ファイルだけ")
check("ファイルに増えた", len(_read_log()) == n + 1)
check("キューは空のまま", mod._log_queue.empty())
mod._log_queue.put("[試験] 両方")
check("put は両方に行く", not mod._log_queue.empty() and len(_read_log()) == n + 2)

print()
print(("すべて合格" if ng == 0 else str(ng) + " 件 NG"))
sys.exit(1 if ng else 0)
