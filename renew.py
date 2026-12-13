import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlparse
from camoufox.sync_api import Camoufox

COOKIE_STR = os.environ.get("COOKIE")
HY2_URI = os.environ.get("HY2_URI", "").strip()

LOCAL_PROXY_HOST = "127.0.0.1"
LOCAL_PROXY_PORT = 10808
SINGBOX_CONFIG_PATH = "singbox_config.json"

if not COOKIE_STR:
    print("❌ 错误: 未在 GitHub Secrets 中设置 COOKIE")
    sys.exit(1)

cookies = []
for item in COOKIE_STR.split(";"):
    if "=" in item:
        name, value = item.strip().split("=", 1)
        cookies.append({
            "name": name,
            "value": value,
            "domain": "fridaydev.fr",
            "path": "/"
        })


def build_singbox_config(hy2_uri: str) -> dict:
    parsed = urlparse(hy2_uri)
    if parsed.scheme not in ("hy2", "hysteria2"):
        raise ValueError(f"不支持的协议: {parsed.scheme}，请提供 hy2:// 或 hysteria2:// 链接")

    server = parsed.hostname
    if not server:
        raise ValueError("HY2 链接中缺少服务器地址")

    port = parsed.port or 443

    if parsed.username and parsed.password:
        password = f"{unquote(parsed.username)}:{unquote(parsed.password)}"
    elif parsed.username:
        password = unquote(parsed.username)
    else:
        password = ""

    params = parse_qs(parsed.query)

    def get_param(key: str, default: str = "") -> str:
        values = params.get(key)
        return values[0].strip() if values else default

    sni = get_param("sni") or server
    insecure_val = (get_param("insecure") or get_param("allowInsecure")).lower()
    insecure = insecure_val in ("1", "true", "yes")

    tls_config = {
        "enabled": True,
        "server_name": sni,
        "insecure": insecure,
    }

    alpn = get_param("alpn")
    if alpn:
        tls_config["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]

    outbound = {
        "type": "hysteria2",
        "tag": "proxy",
        "server": server,
        "password": password,
        "tls": tls_config,
    }

    mport = get_param("mport")
    if mport:
        port_ranges = []
        for seg in mport.split(","):
            seg = seg.strip()
            if "-" in seg:
                port_ranges.append(seg.replace("-", ":"))
            elif seg.isdigit():
                port_ranges.append(f"{seg}:{seg}")
        if port_ranges:
            outbound["server_ports"] = port_ranges
        else:
            outbound["server_port"] = port
    else:
        outbound["server_port"] = port

    obfs_type = get_param("obfs")
    obfs_password = get_param("obfs-password")
    if obfs_type and obfs_type.lower() != "none":
        outbound["obfs"] = {
            "type": obfs_type,
            "password": obfs_password,
        }

    up_mbps = re.sub(r"\D", "", get_param("upmbps"))
    down_mbps = re.sub(r"\D", "", get_param("downmbps"))
    if up_mbps:
        outbound["up_mbps"] = int(up_mbps)
    if down_mbps:
        outbound["down_mbps"] = int(down_mbps)

    return {
        "log": {
            "level": "warn"
        },
        "dns": {
            "servers": [
                {
                    "tag": "local-dns",
                    "type": "local"
                }
            ]
        },
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": LOCAL_PROXY_HOST,
                "listen_port": LOCAL_PROXY_PORT
            }
        ],
        "outbounds": [
            outbound
        ],
        "route": {
            "default_domain_resolver": "local-dns",
            "final": "proxy"
        }
    }


def start_singbox(hy2_uri: str) -> subprocess.Popen:
    config = build_singbox_config(hy2_uri)
    with open(SINGBOX_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)

    print("🌐 正在启动 sing-box (HY2 流量转发)...")
    proc = subprocess.Popen(
        ["sing-box", "run", "-c", SINGBOX_CONFIG_PATH],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )

    for _ in range(20):
        if proc.poll() is not None:
            _, stderr = proc.communicate()
            raise RuntimeError(f"sing-box 启动失败:\n{stderr}")
        try:
            with socket.create_connection((LOCAL_PROXY_HOST, LOCAL_PROXY_PORT), timeout=0.5):
                print(f"✅ sing-box 已就绪，本地代理监听于 {LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}")
                verify_proxy_ip()
                return proc
        except OSError:
            time.sleep(0.5)

    proc.terminate()
    raise TimeoutError("sing-box 启动超时，本地代理端口未就绪")


def verify_proxy_ip():
    proxy_url = f"http://{LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )
    try:
        with opener.open("https://api.ipify.org", timeout=10) as resp:
            exit_ip = resp.read().decode("utf-8").strip()
            print(f"🌍 当前 HY2 代理出口 IP: {exit_ip}")
    except Exception as e:
        print(f"⚠️ 代理出口 IP 检测失败（将继续尝试访问目标站点）: {e}")


def stop_singbox(proc: subprocess.Popen | None):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        print("🛑 sing-box 已停止")

    if os.path.exists(SINGBOX_CONFIG_PATH):
        try:
            os.remove(SINGBOX_CONFIG_PATH)
        except OSError:
            pass


def extract_dates(page) -> list[str]:
    try:
        text = page.inner_text("body")
        return re.findall(r"\b\d{2}/\d{2}/\d{4}\b", text)
    except Exception:
        return []


def parse_max_date(dates: list[str]) -> datetime | None:
    parsed = []
    for d in dates:
        try:
            parsed.append(datetime.strptime(d, "%d/%m/%Y"))
        except ValueError:
            continue
    return max(parsed) if parsed else None


def run():
    singbox_proc = None
    proxy_settings = None

    if HY2_URI:
        try:
            singbox_proc = start_singbox(HY2_URI)
            proxy_settings = {"server": f"http://{LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}"}
        except Exception as e:
            print(f"❌ HY2 代理初始化失败: {e}")
            stop_singbox(singbox_proc)
            sys.exit(1)
    else:
        print("ℹ️ 未设置 HY2_URI，将使用直连模式运行。")

    try:
        print("🚀 启动浏览器 (Camoufox)...")
        camoufox_kwargs = {
            "headless": False,
            "humanize": True,
            "os": "windows",
            "geoip": True,
            "window": (1920, 1080),
        }
        if proxy_settings:
            camoufox_kwargs["proxy"] = proxy_settings

        with Camoufox(**camoufox_kwargs) as browser:
            context = browser.new_context()
            context.add_cookies(cookies)
            page = context.new_page()

            print("1. 正在访问服务页面...")
            page.goto("https://fridaydev.fr/services/", wait_until="domcontentloaded", timeout=60000)
            time.sleep(5)

            page_text = page.inner_text("body")
            if "Mes services" not in page_text and "axxxs" not in page_text and "wabiss" not in page_text:
                print("❌ Cookie 已失效，请更新 Secrets 中的 COOKIE")
                page.screenshot(path="result.png", full_page=True)
                sys.exit(1)

            print("✅ Cookie 有效，进入服务列表！")

            try:
                accept_cookie_btn = page.locator("button:has-text('Accepter')")
                if accept_cookie_btn.count() > 0 and accept_cookie_btn.first.is_visible():
                    accept_cookie_btn.first.click()
                    print("🍪 已关闭底部 Cookie 提示条")
                    time.sleep(1)
            except Exception:
                pass

            old_dates = extract_dates(page)
            old_max_date = parse_max_date(old_dates)
            print(f"📅 续期前页面日期: {old_dates}")

            print("2. 正在定位续期按钮...")
            renew_btn = page.locator("button, a").filter(
                has_text=re.compile(r"Renouvelable\s+dans|Renouveler\s+gratuitement|^Renouveler$", re.I)
            ).filter(
                has_not_text="À renouveler"
            )

            if renew_btn.count() == 0 or not renew_btn.first.is_visible():
                print("❌ 未找到可点击的续期按钮，请查看截图排查。")
                page.screenshot(path="result.png", full_page=True)
                sys.exit(1)

            target_btn = renew_btn.first
            target_text = target_btn.inner_text().strip()
            print(f"🎯 锁定续期按钮: 【{target_text}】")

            if target_btn.is_disabled() or re.search(r"Renouvelable\s+dans", target_text, re.I):
                print(f"🔒 暂不可续期（冷却中）: 【{target_text}】")
                page.screenshot(path="result.png", full_page=True)
                return

            target_btn.click()
            print("🖱️ 已点击续期按钮，等待 Cloudflare 验证弹窗并自动通过...")

            keep_free_btn = page.locator("button, a").filter(
                has_text=re.compile(r"Rester\s+en\s+gratuit|Garder\s+mon\s+offre\s+gratuite", re.I)
            )
            success_title = page.locator("text=Votre offre gratuite est renouvelée")
            cf_seen = False
            cf_passed = False

            for i in range(60):
                if (keep_free_btn.count() > 0 and keep_free_btn.first.is_visible()) or (
                    success_title.count() > 0 and success_title.first.is_visible()
                ):
                    print("✅ Cloudflare 验证已通过，已出现【Votre offre gratuite est renouvelée】弹窗！")
                    cf_passed = True
                    break

                if not cf_seen:
                    cf_modal = page.locator("text=Vérification rapide")
                    if cf_modal.count() > 0 and cf_modal.first.is_visible():
                        print("🛡️ 检测到 Cloudflare 验证弹窗 (Vérification rapide)，静默等待自动验证...")
                        cf_seen = True

                if cf_seen and i in (20, 35, 50):
                    try:
                        cf_el = page.locator("iframe[src*='challenges.cloudflare.com'], div.cf-turnstile").first
                        if cf_el.count() > 0:
                            box = cf_el.bounding_box()
                            if box and box["width"] > 0 and box["height"] > 0:
                                x = box["x"] + 30
                                y = box["y"] + box["height"] / 2
                                page.mouse.move(x, y, steps=12)
                                page.mouse.click(x, y)
                                print(f"🖱️ 第 {i} 秒兜底点击 Cloudflare 验证框 ({int(x)}, {int(y)})...")
                    except Exception:
                        pass

                time.sleep(1)

            if not cf_passed:
                print("❌ 等待 Cloudflare 验证超时（60秒），未出现续期成功弹窗。")
                page.screenshot(path="result.png", full_page=True)
                sys.exit(1)

            if keep_free_btn.count() > 0 and keep_free_btn.first.is_visible():
                btn_label = keep_free_btn.first.inner_text().strip()
                print(f"🖱️ 正在点击【{btn_label}】...")
                keep_free_btn.first.click()

            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            time.sleep(5)

            if "/services" not in page.url:
                print(f"🔄 页面已跳转至 {page.url}，正在返回服务列表核对日期...")
                page.goto("https://fridaydev.fr/services/", wait_until="domcontentloaded", timeout=60000)
            else:
                print("🔄 正在刷新服务页面核对最新日期...")
                page.reload(wait_until="domcontentloaded", timeout=60000)

            time.sleep(5)

            new_dates = extract_dates(page)
            new_max_date = parse_max_date(new_dates)
            print(f"📅 续期后页面日期: {new_dates}")

            page.screenshot(path="result.png", full_page=True)
            print("📸 最终截图已保存至 result.png")

            if old_max_date and new_max_date:
                if new_max_date > old_max_date:
                    print(f"🎉🎉 续期成功！到期时间已从 {old_max_date.strftime('%d/%m/%Y')} 延后至 {new_max_date.strftime('%d/%m/%Y')}！")
                else:
                    print(f"❌ 续期验证失败！到期时间未延后（续期前: {old_max_date.strftime('%d/%m/%Y')}，续期后: {new_max_date.strftime('%d/%m/%Y')}）。")
                    sys.exit(1)
            elif new_dates != old_dates and new_dates:
                print(f"🎉🎉 续期成功！页面日期已更新: {old_dates} -> {new_dates}")
            else:
                print("❌ 续期验证失败！页面日期无变化，请查看 result.png 确认。")
                sys.exit(1)
    finally:
        stop_singbox(singbox_proc)


if __name__ == "__main__":
    run()
