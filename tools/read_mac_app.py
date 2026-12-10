"""从 Mac 上的官方龙湖 App 容器里读出登录凭据与设备指纹，并可选一键同步到看板。

新账号默认可通过网页手机号登录生成虚拟指纹；若在部分环境下遭遇 8040012
滑块风控或会话互踢，推荐使用本工具直接复用 Apple Silicon Mac 官方龙湖 App
的真实 token 与设备指纹（详见 docs/mac-app-sync.md）。

App 跑在 Mac 上时（Apple 芯片装的 iOS 版），token 存在 NSUserDefaults 的
SALoginData 里，设备指纹存在 App 内 WebView 的 localStorage 里，都能直接读。

用法：
    python tools/read_mac_app.py
    python tools/read_mac_app.py --mask
    python tools/read_mac_app.py --sync-url http://127.0.0.1:8000
    python tools/read_mac_app.py --sync-url http://127.0.0.1:8000 --account-id 1
"""
import argparse
import glob
import json
import os
import plistlib
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

PREFS = os.path.expanduser(
    "~/Library/Containers/*/Data/Library/Preferences/com.longfor.supera.plist"
)
DX_KEY = "_dx_app_d1a43734fc59aeae9f1562dbd70fdf54"


def _mask(value: str | None) -> str:
    """对 token / 指纹做脱敏显示，避免明文暴露在终端输出中。"""
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) > 12:
        return f"{text[:6]}...{text[-4:]}"
    return "****"


def _fda_hint() -> str:
    return (
        "没有权限读取 Mac 龙湖 App 容器目录。\n"
        "请前往「系统设置 → 隐私与安全性 → 完全磁盘访问权限」，"
        "为当前使用的终端（Terminal / iTerm2）开启权限并重启终端后重试。"
    )


def read_login(plist_path: str) -> dict:
    with open(plist_path, "rb") as fh:
        data = plistlib.load(fh)
    raw = data.get("SALoginData")
    if not raw:
        return {}
    text = raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
    out = {}
    for key in ("token", "lmId"):
        m = re.search(rf'"{key}"\s*:\s*"?([\w-]+)"?', text)
        if m:
            out[key] = m.group(1)
    return out


def read_dx(container: str) -> str:
    pattern = os.path.join(
        container, "Data/Library/WebKit/WebsiteData/Default/*/*/LocalStorage/localstorage.sqlite3"
    )
    for db in glob.glob(pattern):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            row = con.execute("select value from ItemTable where key = ?", (DX_KEY,)).fetchone()
            con.close()
        except Exception:
            continue
        if not row:
            continue
        value = row[0]
        return value.decode("utf-16-le", "replace") if isinstance(value, bytes) else str(value)
    return ""


def read_identity_keys(plist_path: str) -> dict:
    """顶象设备身份真正落脚的地方。

    WebKit 里的 _dx_app_ 只是缓存：删掉它 SDK 会重新算出一个一模一样的值，
    因为源头在这里（App 自己的容器 NSUserDefaults）——或者更外层的 IDFV。
    所以「重装后指纹变不变」等价于「重装有没有重建这个容器」。
    """
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
    except Exception:
        return {}
    out = {}
    for key in ("DxriskAppID:appId", "MAUserDeviceIdKey"):
        if key in data:
            val = data[key]
            text = val if isinstance(val, str) else repr(val)
            out[key] = text
    return out


def container_birth(path: str) -> str:
    try:
        st = os.stat(path)
        return datetime.fromtimestamp(st.st_birthtime).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "?"


def scan_containers(prefs_glob: str = PREFS) -> list[tuple[str, str, dict]]:
    """扫描已登录的龙湖 App 容器。遇到 macOS 沙盒拦截时抛出 PermissionError。"""
    found = []
    for plist_path in sorted(glob.glob(prefs_glob)):
        container = plist_path.split("/Library/Containers/")[1].split("/")[0]
        container = os.path.expanduser(f"~/Library/Containers/{container}")
        login = read_login(plist_path)
        if not login.get("token"):
            continue
        found.append((container, plist_path, login))
    return found


def sync_to_panel(
    sync_url: str,
    token: str,
    dx_token: str,
    account_id: int | None = None,
    name: str = "",
    sync_today_slots: bool = True,
) -> dict:
    """将读取到的 token 与指纹同步到运行中的本地看板，忽略系统代理环境变量。"""
    base = sync_url.rstrip("/")
    if account_id is not None:
        endpoint = f"{base}/api/accounts/{int(account_id)}/credentials"
        fields = {
            "token": token,
            "dx_token": dx_token,
            "sync_today_slots": "true" if sync_today_slots else "false",
        }
    else:
        endpoint = f"{base}/api/accounts/bind"
        fields = {
            "mode": "token",
            "payload": token,
            "dx_token": dx_token,
            "name": name,
        }

    encoded = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(endpoint, data=encoded, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            err_json = json.loads(detail)
            detail = err_json.get("detail") or err_json.get("message") or detail
        except Exception:
            pass
        raise RuntimeError(f"看板返回错误 HTTP {exc.code}：{detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接看板 {base}：{exc.reason}") from exc


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="读取 Mac 官方龙湖 App 凭据与指纹，或直接同步到看板")
    ap.add_argument("--mask", action="store_true", help="对输出中的 token 与指纹做脱敏处理")
    ap.add_argument("--container", default="", help="多容器时指定容器目录名（如 com.longfor.supera）")
    ap.add_argument("--sync-url", default="", help="运行中的看板地址（如 http://127.0.0.1:8000）")
    ap.add_argument("--account-id", type=int, default=None, help="同步更新指定看板账号 ID（不填则新建导入）")
    ap.add_argument("--name", default="", help="新建导入时使用的备注名")
    ap.add_argument("--no-sync-today-slots", action="store_true", help="更新凭据时不核对同步当日签到日历状态")
    ap.add_argument("--allow-empty-dx", action="store_true", help="允许在未读到设备指纹时仍同步 token")
    ap.add_argument("--show-secret", action="store_true", help="使用 --sync-url 时同时打印明文凭据")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        found = scan_containers()
    except PermissionError:
        print(_fda_hint(), file=sys.stderr)
        return 1

    if args.container:
        found = [item for item in found if os.path.basename(item[0]) == args.container]

    if not found:
        print("没找到已登录的龙湖 App。确认 App 在本机登录过，路径：", PREFS)
        return 1

    if args.sync_url:
        if len(found) > 1:
            names = ", ".join(os.path.basename(item[0]) for item in found)
            print(f"发现多个已登录容器（{names}），请使用 --container 指定其中一个后再同步。", file=sys.stderr)
            return 1
        container, _plist_path, login = found[0]
        dx = read_dx(container)
        if not dx and not args.allow_empty_dx:
            print(
                "未读取到设备指纹（_dx_app_*）。请先在 Mac 官方龙湖 App 打开一次签到页，"
                "或显式传入 --allow-empty-dx 仅同步 token。",
                file=sys.stderr,
            )
            return 1

        try:
            res = sync_to_panel(
                sync_url=args.sync_url,
                token=login["token"],
                dx_token=dx,
                account_id=args.account_id,
                name=args.name,
                sync_today_slots=not args.no_sync_today_slots,
            )
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        shown_token = login["token"] if args.show_secret else _mask(login["token"])
        shown_dx = dx if args.show_secret else _mask(dx)
        print(
            json.dumps(
                {
                    "ok": res.get("ok", True),
                    "id": res.get("id"),
                    "name": res.get("name"),
                    "token": shown_token,
                    "dx_token": shown_dx or None,
                    "signed_today": res.get("signed_today"),
                    "profile": res.get("profile"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if len(found) > 1:
        print(f"⚠️  发现 {len(found)} 个已登录容器。说明系统里残留了旧的 App 数据，")
        print("    看板里填的指纹可能不是 App 当前真正在用的那一个。")
        print()

    for container, plist_path, login in found:
        dx = read_dx(container)
        ident = read_identity_keys(plist_path)
        shown_token = _mask(login["token"]) if args.mask else login["token"]
        shown_dx = (_mask(dx) if args.mask else dx) if dx else ""
        print("=" * 64)
        print(f"容器      {os.path.basename(container)}")
        print(f"容器创建  {container_birth(container)}   ← 重装后这个时间没变，就说明容器被复用了")
        print(f"lmId      {login.get('lmId', '?')}")
        print(f"token     {shown_token}")
        print(f"指纹      {shown_dx or '（没读到，App 里打开一次签到页再试）'}")
        if ident:
            for key, val in ident.items():
                shown = val if key == "MAUserDeviceIdKey" else f"{val[:16]}…（已加密）"
                print(f"身份源    {key} = {shown}")
        else:
            print("身份源    （plist 里没有顶象键，指纹可能来自更外层的 IDFV）")
        print()
        print("填进看板的信息：")
        print(json.dumps({"token": shown_token, "lmId": login.get("lmId"), "dx_token": shown_dx},
                         ensure_ascii=False, indent=2))
        print()

    print("注意：每个账号必须用不同的指纹，共用同一指纹会触发风控。")
    print("      也可以直接一键同步到运行中的看板：")
    print("        python tools/read_mac_app.py --sync-url http://127.0.0.1:8000 [--account-id ID]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
