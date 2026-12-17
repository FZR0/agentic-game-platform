"""真人對戰：用 Cloudflare 臨時通道讓別台電腦連進來（tools/launch.py 呼叫；2026-11-05，docs/交接.md 4.10）。
2026-11-07 起兩個啟動檔（本機 AI、學校 VPN）都走這裡，不再有只在本機玩的啟動檔（使用者決定）。

- ensure_cloudflared：沒有 tools/cloudflared/cloudflared.exe 時問一次，從 Cloudflare 在 GitHub 的官方發行版下載，
  比對大小與 SHA-256（不符就刪掉）。
- wait_for_vpn（VPN 版）：連不上研究用伺服器時，等使用者自己打開 FortiClient 連好學校的 VPN（按 S 不等、按 Q 結束）。
  不替使用者打開 FortiClient（使用者決定，2026-11-08）。
- run：以公開模式（GAME_PUBLIC=1：DEBUG 關閉、只接受通道網址，見 config/settings.py）啟動網站，只聽 127.0.0.1，
  別台電腦只能經過通道連進來。臨時網址通過連線測試才用它開啟瀏覽器，否則開本機網址。

網站和 cloudflared 放進同一個 Windows 工作物件（tools/local_ollama.KillOnExit）：按 Enter、關閉視窗
或被強制結束時一起停止，不會留下一個對外公開的網站。每次啟動網址都不一樣；臨時通道沒有穩定性保證，只適合測試。
"""
import collections
import msvcrt
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.setup_engines import download  # noqa: E402  比對大小與 SHA-256 的下載，和引擎共用
from tools.local_ollama import wait_until  # noqa: E402
from config import local  # noqa: E402  AI 伺服器位址的來源和網站相同（環境變數 → private/settings.json → config/local.json）

# 2026.10.3（2026-10-21 發布）：刻意不用最新版，選發布超過兩週的版本。大小與 SHA-256 是 GitHub 發行版公布的值（2026-11-05 查）
CLOUDFLARED = ("https://github.com/cloudflare/cloudflared/releases/download/2026.10.3/cloudflared-windows-amd64.exe",
               55329336, "76b2805253d0d6ffacb092a7acfbee99e7af6917835c0c5410e23f3ef5052da2")
CLOUDFLARED_EXE = ROOT / "tools" / "cloudflared" / "cloudflared.exe"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
TUNNEL_TRIES = 3  # cloudflared 沒拿到網址就結束時重開的總次數
TUNNEL_WAIT = 60  # 每次最多等幾秒拿網址（平常 3–5 秒）
RETRY_WAIT = 5  # 重試前等幾秒
# Cloudflare 回 429（申請臨時通道太頻繁，被暫時限制）時，隔 5 秒重試只會再被擋（2026-12-02 連著 VPN 實際遇到，三次都是 429），
# 所以改等這麼多秒乘上第幾次（30、60 秒）。連著 VPN 時對外 IP 可能和很多人共用，比較容易遇到
RATE_LIMIT_WAIT = 30


def ai_server_reachable():
    """連得上 AI 伺服器的埠嗎（只連 TCP，3 秒）。位址不印出來：研究用伺服器的位址不能公開。"""
    url = urllib.parse.urlsplit(local.get("OLLAMA_URL", "http://127.0.0.1:11434"))
    try:
        with socket.create_connection((url.hostname, url.port or 11434), timeout=3):
            return True
    except OSError:
        return False


def wait_for_vpn():
    """VPN 版（啟動對戰平台-VPN.bat）：連不上研究用伺服器時，等使用者自己連好 VPN 再啟動網站。
    帳號密碼由使用者自己在 FortiClient 輸入，這裡不經手。回傳 False 表示使用者選擇結束。"""
    if ai_server_reachable():
        print("研究用伺服器連得上。")
        return True
    print("連不上研究用伺服器：在校外要先連學校的 VPN，請自己打開 FortiClient 連線。")
    print("連上後會自動繼續。按 S 不等了直接啟動（AI 會改用原本的程式），按 Q 結束。")
    while True:
        for _ in range(30):  # 每 3 秒檢查一次連線，中間每 0.1 秒看一次按鍵
            while msvcrt.kbhit():
                key = msvcrt.getwch().lower()
                if key == "s":
                    print("不等 VPN，直接啟動。")
                    return True
                if key == "q":
                    return False
            time.sleep(0.1)
        if ai_server_reachable():
            print("研究用伺服器連得上了。")
            return True


def ensure_cloudflared():
    if CLOUDFLARED_EXE.exists():
        return True
    url, size, sha256 = CLOUDFLARED
    print(f"需要 Cloudflare 的 cloudflared（官方發行版 2026.10.3，{size / 1e6:.1f} MB），用來開臨時通道。")
    if input("要現在下載嗎？(Y/N) ").strip().lower() not in ("y", "yes"):
        print("沒有下載，無法開通道。")
        return False
    CLOUDFLARED_EXE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        part = Path(tmp) / "cloudflared.exe"
        try:
            download(url, size, sha256, part)
        except (OSError, ValueError) as exc:
            print(f"下載失敗：{exc}")
            return False
        part.replace(CLOUDFLARED_EXE)
    return True


def _open_tunnel(group, cmd):
    """開一次臨時通道（放進 group）。拿到網址回傳 (網址, [])；cloudflared 提早結束或 TUNNEL_WAIT 秒內沒有網址時
    停掉它，回傳 (None, 它最後幾行輸出)。
    2026-12-02 連著 VPN 時 cloudflared 一啟動就自己結束，原本的程式把輸出全丟掉、乾等 60 秒，看不出原因；
    同一台電腦隨後重開就正常（臨時通道服務偶爾申請失敗），所以要顯示原因並重試。"""
    # stdout 和 stderr 合在一起讀：網址和連線狀態在 stderr，但參數錯誤之類的訊息印在 stdout
    tunnel = group.start(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    last_lines = collections.deque(maxlen=8)
    found = []
    settled = threading.Event()

    def read_tunnel_output():
        # cloudflared 把網址印在一個框框裡；其餘輸出（連線狀態）不顯示，免得蓋掉網址。
        # 拿到網址後也要一直讀到結束，不然管線塞滿，cloudflared 會卡住
        for line in tunnel.stdout:
            last_lines.append(line.rstrip())
            m = URL_RE.search(line)
            if m and not found:
                found.append(m.group(0))
                settled.set()
        settled.set()  # 輸出關了：cloudflared 已經結束

    threading.Thread(target=read_tunnel_output, daemon=True).start()
    settled.wait(TUNNEL_WAIT)
    if found:
        return found[0], []
    tunnel.kill()
    return None, list(last_lines) or ["（沒有任何輸出）"]


def run(group, port, open_browser=True, over_tcp=False):
    """以公開模式啟動網站並開通道（都放進 group），等使用者按 Enter；回傳結束碼。
    over_tcp：通道改走 TCP（http2）。連著學校 VPN 時 cloudflared 預設的 QUIC（UDP）一直斷線重連、從沒註冊成功，
    對外網址只有 Cloudflare 的 Error 1033；TCP 7844 則是通的（2026-11-10 在 momin 上實測）。VPN 版才用，本機 AI 版維持 QUIC（使用者決定）。"""
    site_check = f"http://127.0.0.1:{port}/static/arena/style.css"  # 不經過 AI 助理（每個頁面都會叫模型）
    print("正在以公開模式啟動網站...")
    # --insecure：DEBUG 關閉時 runserver 預設不提供靜態檔（CSS、JS），測試用的網站由它直接提供
    group.start([sys.executable, "manage.py", "runserver", "--insecure", f"127.0.0.1:{port}"], cwd=ROOT,
                env=dict(os.environ, GAME_PUBLIC="1"))
    if not wait_until(site_check, 30):
        print("網站沒有在 30 秒內啟動，請看上面的錯誤訊息。")
        return 1

    local_url = f"http://localhost:{port}/"
    print(f"本機網址（這台電腦可以直接開啟）：{local_url}", flush=True)
    protocol = ["--protocol", "http2"] if over_tcp else []
    cmd = [str(CLOUDFLARED_EXE), "tunnel", "--no-autoupdate", *protocol, "--url", f"http://127.0.0.1:{port}"]
    url = None
    for attempt in range(1, TUNNEL_TRIES + 1):
        print("正在開 Cloudflare 臨時通道..." if attempt == 1 else f"再試一次（第 {attempt} 次）...")
        url, last_lines = _open_tunnel(group, cmd)
        if url:
            break
        print("沒有拿到通道網址。cloudflared 最後的訊息：")
        for line in last_lines:
            print("  " + line)
        rate_limited = any(re.search(r"\b429\b", line) for line in last_lines)
        if rate_limited:
            print("Cloudflare 暫時限制申請臨時通道的次數（429：申請太頻繁）。連著 VPN 時對外的 IP 可能和很多人共用，比較容易遇到。")
        if attempt < TUNNEL_TRIES:
            wait = RATE_LIMIT_WAIT * attempt if rate_limited else RETRY_WAIT
            if rate_limited:
                print(f"等 {wait} 秒再試...")
            time.sleep(wait)
    browser_url = local_url
    if url:
        # cloudflared 印出網址時，DNS 或通道可能還沒就緒。測試靜態檔，避免觸發 AI。
        print("正在確認對外網址能否連回網站...", flush=True)
        available = wait_until(f"{url}/static/arena/style.css", 5)
        print("\n" + "=" * 60)
        print(f"  對外網址：{url}")
        if available:
            browser_url = url
            print("  對外連線成功，可把對外網址傳給朋友，再用房間編號加入。")
        else:
            print("  本機暫時連不上對外網址，可能是 DNS 或通道尚未就緒。")
            print("  通道仍在執行，網站仍可能對外公開。請稍後確認對外網址可用再分享。")
        # 後台只能在這台電腦打開（arena.accounts.PublicSiteMiddleware；2026-11-09）
        print(f"  管理員後台（登入紀錄、線上訪客，只能在這台電腦打開）：http://localhost:{port}/admin/")
        print("=" * 60)
        print("關掉網站：按 Enter，或直接關閉這個視窗，網站和通道會一起停止。")
    else:
        reason = ("Cloudflare 還在限制申請次數，過幾分鐘再開一次啟動器" if rate_limited
                  else "可能連不上 Cloudflare")
        print(f"試了 {TUNNEL_TRIES} 次都沒有拿到通道網址，{reason}。網站仍在本機執行（http://localhost:{port}/）；按 Enter 結束。")
    if open_browser:
        print(f"正在開啟 {browser_url}", flush=True)
        webbrowser.open(browser_url)
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        pass
    return 0
