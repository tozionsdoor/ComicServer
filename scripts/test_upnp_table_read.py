# -*- coding: utf-8 -*-
"""UPnPの転送表／個別照会の読み方の検証（偽ルーターで筋書きを再現する）。

このルーター（NTT系 PR-400NE）は、生きている登録を個別照会で見失ったり、
表の全件列挙を途中でやめたり、行を空で返したりする。それを「転送が消えた」
「他人のものになった」と読むと、覚えている外部ポートを捨てて別のポートへ移り、
伝言板が書き換わって外出先のアプリが経路を取り直しになる。
曖昧な答えで動かないことを確かめるための試験。
転送は無期限（リース0）で一度だけ登録するので、ルーターが「その登録は無い」と
明言しない限り巡回では1文字も書かない。その境目もここで固定している
（リース0そのものの検証は test_upnp_lease.py）。

    python scripts/test_upnp_table_read.py

MSS_SRC に別の manga_server_app.py を指すと、そちらを試験する（修正前との比較用）。
"""
import os, sys, tempfile, importlib.util, re, io

os.environ.pop("KEIRI_PYTHON", None)
APPDIR = tempfile.mkdtemp(prefix="upnp2_app_")
os.environ["ARCHIVE_APP_DIR"] = APPDIR
os.environ["ARCHIVE_IPC_PORT"] = "18797"
os.environ["ARCHIVE_STARTUP_DIR"] = tempfile.mkdtemp(prefix="upnp2_su_")
sys.stdout.reconfigure(encoding="utf-8")

SRC = os.environ.get("MSS_SRC") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "manga_server_app.py")
spec = importlib.util.spec_from_file_location("mss", SRC)
mod = importlib.util.module_from_spec(spec)
sys.modules["mss"] = mod
spec.loader.exec_module(mod)

IP, PORT, PREV = "192.168.0.10", 8765, 51820
MYDESC = f"{mod._UPNP_MAP_DESC}:{PORT}"

def envelope(inner=""):
    return ('<?xml version="1.0"?><s:Envelope '
            'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
            + inner + "</s:Body></s:Envelope>")

def fault(code, desc="x"):
    return envelope("<s:Fault><detail><UPnPError>"
                    f'<errorCode xmlns="">{code}</errorCode>'
                    f"<errorDescription>{desc}</errorDescription>"
                    "</UPnPError></detail></s:Fault>")

def row(ext, client=IP, iport=PORT, desc=None, proto="TCP"):
    desc = MYDESC if desc is None else desc
    return envelope(
        f"<NewExternalPort>{ext}</NewExternalPort><NewProtocol>{proto}</NewProtocol>"
        f"<NewInternalClient>{client}</NewInternalClient>"
        f"<NewInternalPort>{iport}</NewInternalPort><NewEnabled>1</NewEnabled>"
        f"<NewPortMappingDescription>{desc}</NewPortMappingDescription>")

BLANK = envelope("<NewExternalPort></NewExternalPort><NewProtocol></NewProtocol>"
                 "<NewInternalClient></NewInternalClient><NewInternalPort></NewInternalPort>"
                 "<NewEnabled></NewEnabled><NewPortMappingDescription></NewPortMappingDescription>")
OK = envelope("<u:AddPortMappingResponse />")
EXTIP = envelope("<NewExternalIPAddress>118.3.207.166</NewExternalIPAddress>")

# 実機の表を模す: 前にPlexが2行、自分(ArcHive)は3番目
PLEX = [row(32400, "192.168.0.50", 32400, "Plex"), row(32469, "192.168.0.50", 32469, "Plex")]
MINE = row(PREV)


class Router:
    """個別照会と全件列挙の答え方を筋書きごとに差し替える偽ルーター。"""
    def __init__(self, specific, generic, add=lambda p: OK):
        self.specific, self.generic, self.add_fn = specific, generic, add
        self.calls = []

    def soap(self, url, stype, action, body=""):
        self.calls.append((action, body))
        if action == "GetExternalIPAddress":
            return EXTIP
        if action == "GetSpecificPortMappingEntry":
            p = int(re.search(r"<NewExternalPort>(\d+)<", body).group(1))
            return self.specific(p)
        if action == "GetGenericPortMappingEntry":
            i = int(re.search(r"<NewPortMappingIndex>(\d+)<", body).group(1))
            return self.generic(i)
        if action == "AddPortMapping":
            p = int(re.search(r"<NewExternalPort>(\d+)<", body).group(1))
            return self.add_fn(p)
        if action == "DeletePortMapping":
            return OK
        return OK

    def added(self):
        return [int(re.search(r"<NewExternalPort>(\d+)<", b).group(1))
                for a, b in self.calls if a == "AddPortMapping"]

    def deleted(self):
        return [int(re.search(r"<NewExternalPort>(\d+)<", b).group(1))
                for a, b in self.calls if a == "DeletePortMapping"]


def run(r, prev=PREV):
    """1巡回ぶん走らせ、(戻り値, 選ばれた外部ポート, ログ) を返す。"""
    mod._upnp_soap = r.soap
    mod._upnp_v4.clear(); mod._upnp_v4.update({"url": "http://r/ctl", "stype": "urn:svc"})
    mod._upnp_abandoned.clear()
    mod._upnp_lease_only = False   # 無期限を受け付けるルーターとして
    mod._upnp_lease_fixed = True   # 起動後1回の書き換えは済んだものとして
    mod._upnp_fail_streak = 0
    mod._upnp_ever_opened = True
    mod._upnp_last_conflict_note = ""
    mod._upnp_last_fail_note = ""
    mod._external_ipv4, mod._external_ipv4_port = "118.3.207.166", prev
    mod._config["upnp_ipv4_open"] = True
    mod._config["upnp_external_port"] = prev
    mod._support_state["blocked"] = False
    mod.save_config = lambda c: None
    while not mod._log_queue.empty():
        mod._log_queue.get()
    ret = mod._upnp_open_ipv4(IP, PORT)
    logs = []
    while not mod._log_queue.empty():
        logs.append(str(mod._log_queue.get()))
    return ret, mod._external_ipv4_port, logs


NG = 0
def check(name, cond, extra=""):
    global NG
    if cond:
        print(f"  OK   {name}")
    else:
        NG += 1
        print(f"  NG   {name}  {extra}")


print("1) 列挙が途中で切れた表 ＋ 個別照会は中身が空の正常応答")
# 自分の行(idx 2)を読む前にルーターが黙る。従来は「表は読めた・自分の登録は無い」と誤解した。
r = Router(specific=lambda p: BLANK,
           generic=lambda i: PLEX[i] if i < 2 else "")
ret, chosen, logs = run(r)
check("前回ポートを維持する", chosen == PREV, f"chosen={chosen}")
check("外部IPv4を広告し続ける", ret == "118.3.207.166", f"ret={ret!r}")
check("見捨てない", PREV not in mod._upnp_abandoned, str(mod._upnp_abandoned))
check("占有ログを出さない", not any("使用中" in x for x in logs), str(logs))
check("何も書かない（曖昧な答えで書くと表が揺れる）", r.added() == [], str(r.added()))
check("削除しない", r.deleted() == [], str(r.deleted()))

print("2) 自分の行だけ空行で返り、後ろは正常に713で終端")
r = Router(specific=lambda p: BLANK,
           generic=lambda i: (PLEX[i] if i < 2 else BLANK if i == 2
                              else row(40000 + i, "192.168.0.60", 80, "Other") if i == 3
                              else fault(713)))
ret, chosen, logs = run(r)
check("前回ポートを維持する", chosen == PREV, f"chosen={chosen}")
check("見捨てない", PREV not in mod._upnp_abandoned, str(mod._upnp_abandoned))
check("占有ログを出さない", not any("使用中" in x for x in logs), str(logs))
check("何も書かない（曖昧な答えで書くと表が揺れる）", r.added() == [], str(r.added()))

print("3) フォルト終端の直前に空行が1行（終端の印か抜けか区別できない）")
r = Router(specific=lambda p: BLANK,
           generic=lambda i: PLEX[i] if i < 2 else BLANK if i == 2 else fault(713))
ret, chosen, logs = run(r)
check("前回ポートを維持する", chosen == PREV, f"chosen={chosen}")
check("見捨てない", PREV not in mod._upnp_abandoned, str(mod._upnp_abandoned))

print("4) 本物の消滅（個別照会714・表は終端まで読めて自分の行が無い）")
r = Router(specific=lambda p: fault(714, "NoSuchEntryInArray"),
           generic=lambda i: PLEX[i] if i < 2 else fault(713))
ret, chosen, logs = run(r)
check("同じポートで入れ直す（替えない）", chosen == PREV, f"chosen={chosen}")
check("登録したのは前回ポートだけ", r.added() == [PREV], str(r.added()))
check("削除しない", r.deleted() == [], str(r.deleted()))

print("5) 本物の消滅で表も読めない（714だけが頼り）")
r = Router(specific=lambda p: fault(714), generic=lambda i: "")
ret, chosen, logs = run(r)
check("同じポートで入れ直す", chosen == PREV, f"chosen={chosen}")
check("登録したのは前回ポートだけ", r.added() == [PREV], str(r.added()))

print("6) 空行3つで終端する表に自分の行がある（この機種の正常な終端）")
r = Router(specific=lambda p: BLANK,
           generic=lambda i: (PLEX + [MINE])[i] if i < 3 else BLANK)
ret, chosen, logs = run(r)
check("前回ポートを維持する", chosen == PREV, f"chosen={chosen}")
check("見捨てない", PREV not in mod._upnp_abandoned, str(mod._upnp_abandoned))
check("64往復しない", len([1 for a, b in r.calls if a == "GetGenericPortMappingEntry"]) <= 12,
      str(len([1 for a, b in r.calls if a == "GetGenericPortMappingEntry"])))

print("7) 本当に他人が使っている（個別照会がちゃんと他人の中身を返す）")
r = Router(specific=lambda p: (row(p, "192.168.0.60", 80, "Other") if p == PREV
                               else fault(714)),
           generic=lambda i: PLEX[i] if i < 2 else fault(713))
ret, chosen, logs = run(r)
check("前回ポートは見捨てる", PREV in mod._upnp_abandoned, str(mod._upnp_abandoned))
check("占有ログを出す", any("使用中" in x for x in logs), str(logs))
check("別のポートへ移る", chosen not in (0, PREV), f"chosen={chosen}")

print("8) 表に自分の行が他人の転送先で載っている（奪わない）")
r = Router(specific=lambda p: BLANK,
           generic=lambda i: (PLEX + [row(PREV, "192.168.0.60", 80, "Other")])[i]
                             if i < 3 else fault(713))
ret, chosen, logs = run(r)
check("前回ポートは見捨てる", PREV in mod._upnp_abandoned, str(mod._upnp_abandoned))
check("別のポートへ移る", chosen not in (0, PREV), f"chosen={chosen}")

print("9) 自分の古い登録（desc完全一致・内部ポートが違う）は作り直す")
r = Router(specific=lambda p: row(p, IP, 9999, MYDESC),
           generic=lambda i: PLEX[i] if i < 2 else fault(713))
ret, chosen, logs = run(r)
check("同じポートを使う", chosen == PREV, f"chosen={chosen}")
check("消さずに上書きAddで直す", r.deleted() == [] and r.added() == [PREV],
      f"del={r.deleted()} add={r.added()}")

print("10) 審査用(8786)の登録を自分のものと誤認しない（desc前方一致にしない）")
r = Router(specific=lambda p: row(p, IP, 8786, f"{mod._UPNP_MAP_DESC}:8786"),
           generic=lambda i: PLEX[i] if i < 2 else fault(713))
ret, chosen, logs = run(r)
check("相手の登録を消さない", r.deleted() == [], str(r.deleted()))
check("奪わずに別ポートへ", PREV in mod._upnp_abandoned and chosen != PREV,
      f"{mod._upnp_abandoned} chosen={chosen}")

print("11) ルーターが何も答えない（個別照会も表も無応答）")
r = Router(specific=lambda p: "", generic=lambda i: "")
ret, chosen, logs = run(r)
check("前回ポートを維持する", chosen == PREV, f"chosen={chosen}")
check("見捨てない", PREV not in mod._upnp_abandoned, str(mod._upnp_abandoned))

print()
print("NG count =", NG)
sys.exit(1 if NG else 0)
