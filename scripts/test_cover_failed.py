# -*- coding: utf-8 -*-
"""表紙が取れない本を毎回開き直していたのを直した件の検証。

今までは「jpgが在るか」だけを見ていたので、表紙が取り出せない本（壊れた書庫、
unrar無し、画像が無い書庫、1ページ目が壊れたPDF）を起動ごとに開き直していた。
取れなかったことを控えるようにしたが、book_id() は md5(パス) なので、鍵に
更新日時とサイズを入れないと、本を差し替えて直しても永久に飛ばし続けてしまう。

漫画の表紙は白紙や単色が正しい絵になり得るので、MovieServerの塗り潰し判定を
移していないことも併せて確かめる。

    python scripts/test_cover_failed.py
"""
import os, sys, io, json, time, tempfile, shutil, importlib.util
from pathlib import Path

os.environ.pop("KEIRI_PYTHON", None)
os.environ["ARCHIVE_APP_DIR"] = tempfile.mkdtemp(prefix="cvfail_app_")
os.environ["ARCHIVE_IPC_PORT"] = "18794"
os.environ["ARCHIVE_STARTUP_DIR"] = tempfile.mkdtemp(prefix="cvfail_su_")
sys.stdout.reconfigure(encoding="utf-8")

SRC = os.environ.get("MSS_SRC") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "manga_server_app.py")
spec = importlib.util.spec_from_file_location("mss", SRC)
mod = importlib.util.module_from_spec(spec)
sys.modules["mss"] = mod
spec.loader.exec_module(mod)

NG = 0
def check(label, ok, detail=""):
    global NG
    if not ok:
        NG += 1
    print(("  OK   " if ok else "  NG   ") + label + (("  " + str(detail)) if not ok else ""))

# ── 作り物のライブラリ ────────────────────────────────────────────────────────
LIB = Path(tempfile.mkdtemp(prefix="cvfail_lib_"))
CACHE = Path(tempfile.mkdtemp(prefix="cvfail_cache_"))
mod.CACHE_DIR = CACHE
mod.COVER_FAILED_PATH = CACHE / "cover_failed.json"
mod._bg_wait_while_active = lambda: None

def jpeg(color):
    buf = io.BytesIO()
    mod.Image.new("RGB", (120, 180), color).save(buf, "JPEG", quality=90)
    return buf.getvalue()

GOOD = jpeg((30, 90, 200))
WHITE = jpeg((255, 255, 255))   # 白紙の表紙。漫画では正しい絵

class FakeQueue:
    def __init__(self):
        self.screen = []
        self.file = []
    def put(self, item):
        self.screen.append(item)
        self.file.append(item)
    def put_file_only(self, item):
        self.file.append(item)
mod._log_queue = FakeQueue()

# mode: ok / raise_pages / no_pages / raise_read / white
SPECS = {}

def make_file(name, size):
    p = LIB / name
    p.write_bytes(b"x" * size)
    return p

def make_dir(name, n):
    d = LIB / name
    d.mkdir(exist_ok=True)
    for i in range(n):
        (d / ("%02d.jpg" % i)).write_bytes(b"x" * 10)
    return d

def _pages(path):
    SPECS[str(path)]["pages_calls"] += 1
    sp = SPECS[str(path)]
    if sp["mode"] == "raise_pages":
        raise RuntimeError("書庫を開けない（unrar無し等）")
    return [] if sp["mode"] == "no_pages" else ["001.jpg"]

def _read(path, name):
    SPECS[str(path)]["read_calls"] += 1
    sp = SPECS[str(path)]
    if sp["mode"] == "raise_read":
        raise RuntimeError("1ページ目が壊れている")
    return WHITE if sp["mode"] == "white" else GOOD

mod.get_page_list = _pages
mod.read_raw_image = _read

def register(path, mode):
    SPECS[str(path)] = {"mode": mode, "pages_calls": 0, "read_calls": 0, "path": path}
    return mod.book_id(path)

IDS = {}
IDS["ok"]      = register(make_file("ok.zip", 100), "ok")
IDS["white"]   = register(make_file("white.zip", 100), "white")
IDS["broken"]  = register(make_file("broken.zip", 100), "raise_pages")
IDS["empty"]   = register(make_file("empty.zip", 100), "no_pages")
IDS["badpage"] = register(make_file("badpage.zip", 100), "raise_read")
IDS["folder"]  = register(make_dir("folder", 3), "raise_read")
BY_ID = {v: k for k, v in IDS.items()}

def rebuild_books(drop=()):
    """起動し直したつもりで _books を作り直す（info の pages キャッシュも消える）。"""
    mod._books = {}
    for name, bid in IDS.items():
        if name in drop:
            continue
        p = SPECS[[k for k in SPECS if mod.book_id(Path(k)) == bid][0]]["path"]
        mod._books[bid] = {"path": p, "title": p.name, "rel": p.name}
    return list(mod._books.keys())

def reset_calls():
    for sp in SPECS.values():
        sp["pages_calls"] = 0
        sp["read_calls"] = 0

def run(drop=()):
    """1巡させ、(画面の行, ファイルの行, 控えの中身) を返す。"""
    ids = rebuild_books(drop)
    reset_calls()
    mod._log_queue = FakeQueue()
    mod._preloading = True
    mod._preload_covers_bg(ids)
    failed = {}
    if mod.COVER_FAILED_PATH.exists():
        failed = json.loads(mod.COVER_FAILED_PATH.read_text(encoding="utf-8"))
    return mod._log_queue.screen, mod._log_queue.file, failed

def touched(name):
    return SPECS[str(SPECS[[k for k in SPECS if mod.book_id(Path(k)) == IDS[name]][0]]["path"])]

def calls(name):
    sp = touched(name)
    return sp["pages_calls"] + sp["read_calls"]

def cached(name):
    return (CACHE / (IDS[name] + ".jpg")).exists()

# ── 1巡目 ────────────────────────────────────────────────────────────────────
print("1) 1巡目: 取れた本はキャッシュに、取れない本は控えに載る")
screen, filed, failed = run()
check("取れた本の表紙が出来ている", cached("ok"), "ok.jpg 無し")
check("取れなかった4冊が控えに載る",
      sorted(BY_ID[k] for k in failed) == ["badpage", "broken", "empty", "folder"],
      sorted(BY_ID.get(k, k) for k in failed))
check("鍵は '更新日時:サイズ' の形",
      failed[IDS["broken"]] == ("%s:%s" % ((LIB / "broken.zip").stat().st_mtime, 100)),
      failed[IDS["broken"]])
check("本IDの列挙は画面に出さない（ファイルだけ）",
      not any("本ID:" in x for x in screen) and any("本ID:" in x for x in filed),
      str(screen))

print("2) 塗り潰し判定を移していない（白紙の表紙も正しい絵として残す）")
check("白一色でもキャッシュされる", cached("white"), "white.jpg 無し")
check("白一色は控えに載らない", IDS["white"] not in failed)

# ── 2巡目 ────────────────────────────────────────────────────────────────────
print("3) 2巡目: 取れなかった本を開き直さない")
screen, filed, failed = run()
check("壊れた書庫を開き直さない", calls("broken") == 0, calls("broken"))
check("画像が無い書庫を開き直さない", calls("empty") == 0, calls("empty"))
check("1ページ目が壊れた本を開き直さない", calls("badpage") == 0, calls("badpage"))
check("取れた本も開き直さない", calls("ok") == 0, calls("ok"))
check("画面に「前回取れなかったまま」が1行出る",
      sum(1 for x in screen if "前回表紙が取れなかったまま" in x) == 1, str(screen))
check("控えはそのまま残る", len(failed) == 4, sorted(BY_ID.get(k, k) for k in failed))
check("冊数の数え上げが合う（キャッシュ済み2冊）",
      any("2 冊はキャッシュ済み" in x for x in screen), str(screen))

# ── 3巡目: 本を差し替える ────────────────────────────────────────────────────
print("4) 本を差し替えたら取り直す（md5(パス)はIDが変わらないので鍵が頼り）")
time.sleep(0.01)
(LIB / "broken.zip").write_bytes(b"y" * 250)   # サイズも更新日時も変わる
touched("broken")["mode"] = "ok"               # 直った
screen, filed, failed = run()
check("差し替えた本は開き直す", calls("broken") > 0, calls("broken"))
check("直った本の表紙が出来る", cached("broken"), "broken.jpg 無し")
check("直った本は控えから落ちる", IDS["broken"] not in failed,
      sorted(BY_ID.get(k, k) for k in failed))
check("まだ駄目な本は控えに残る", len(failed) == 3, len(failed))

print("5) 画像直置きフォルダの本は、中の枚数が変われば取り直す")
check("フォルダの鍵に枚数が入る", failed[IDS["folder"]].endswith(":d3"), failed[IDS["folder"]])
screen, filed, failed = run()
check("枚数が同じなら開き直さない", calls("folder") == 0, calls("folder"))
(LIB / "folder" / "99.jpg").write_bytes(b"x" * 10)   # 1枚足す
touched("folder")["mode"] = "ok"
screen, filed, failed = run()
check("枚数が変われば開き直す", calls("folder") > 0, calls("folder"))
check("取れたら控えから落ちる", IDS["folder"] not in failed,
      sorted(BY_ID.get(k, k) for k in failed))

# ── 自己掃除 ─────────────────────────────────────────────────────────────────
print("6) 控えは自分で掃除される")
screen, filed, failed = run(drop=("empty",))
check("ライブラリから消えた本は控えから落ちる", IDS["empty"] not in failed,
      sorted(BY_ID.get(k, k) for k in failed))
screen, filed, failed = run()
check("戻ってきた本はもう一度試す", calls("empty") > 0, calls("empty"))
(CACHE / (IDS["badpage"] + ".jpg")).write_bytes(GOOD)   # 別の道で表紙が取れた
screen, filed, failed = run()
check("別の道で表紙が取れた本は控えから落ちる", IDS["badpage"] not in failed,
      sorted(BY_ID.get(k, k) for k in failed))

# ── 控えが読めない/書けない ──────────────────────────────────────────────────
print("7) 控えのファイルが壊れていても止まらない")
mod.COVER_FAILED_PATH.write_text("これはJSONではない", encoding="utf-8")
screen, filed, failed = run()
check("空として扱って一巡を完走する", any("完了 (" in x for x in screen), str(screen))
check("取り直して控えを作り直す", len(failed) >= 1, len(failed))

print("8) 控えが書けなくても一巡は完走する")
mod.COVER_FAILED_PATH = CACHE / "no_such_dir" / "cover_failed.json"
screen, filed, failed = run()
check("転ばずに完走する", any("完了 (" in x for x in screen), str(screen))
mod.COVER_FAILED_PATH = CACHE / "cover_failed.json"

print("9) 1冊保存できなくても残りを続ける")
real_put = mod._cover_put
def boom(bid, data):
    if bid == IDS["ok"]:
        raise OSError("書けない")
    return real_put(bid, data)
mod._cover_put = boom
(CACHE / (IDS["ok"] + ".jpg")).unlink(missing_ok=True)
screen, filed, failed = run()
check("保存できなかった本は控えに載る", IDS["ok"] in failed,
      sorted(BY_ID.get(k, k) for k in failed))
check("一巡は完走する", any("完了 (" in x for x in screen), str(screen))
mod._cover_put = real_put

print()
print("NG count =", NG)
for d in (LIB, CACHE):
    shutil.rmtree(d, ignore_errors=True)
sys.exit(1 if NG else 0)
