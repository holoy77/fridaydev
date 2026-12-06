import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from urllib.parse import parse_qs, unquote, urlparse
from playwright.sync_api import sync_playwright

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
    """解析 hy2:// 或 hysteria2:// 链接并生成 sing-box 配置（兼容 sing-box 1.12+）"""
    parsed = urlparse(hy2_uri)
    if parsed.scheme not in ("hy2", "hysteria2"):
        raise ValueError(f"不支持的协议: {parsed.scheme}，请提供 hy2:// 或 hysteria2:// 链接")

    server = parsed.hostname
    if not server:
        raise ValueError("HY2 链接中缺少服务器地址")

    port = parsed.port or 443

    # 兼容 hy2://password@host:port 以及 hy2://user:pass@host:port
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

    # 支持端口跳跃 (mport=20000-30000 或多段逗号分隔)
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

    # 支持 Salamander 混淆
    obfs_type = get_param("obfs")
    obfs_password = get_param("obfs-password")
    if obfs_type and obfs_type.lower() != "none":
        outbound["obfs"] = {
            "type": obfs_type,
            "password": obfs_password,
        }

    # 可选带宽参数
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
    """生成配置并启动 sing-box，等待本地代理端口就绪"""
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

    # 等待本地端口监听就绪（最多 10 秒）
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
    """验证代理出口 IP（非致命，仅用于日志确认）"""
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
    """关闭 sing-box 进程并清理包含敏感信息的临时配置文件"""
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


def extract_dates(page):
    """提取页面上的所有日期 (DD/MM/YYYY)"""
    try:
        text = page.inner_text("body")
        dates = re.findall(r"\b\d{2}/\d{2}/\d{4}\b", text)
        return dates
    except Exception:
        return []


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
        with sync_playwright() as p:
            print("🚀 启动无头浏览器...")
            launch_kwargs = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-blink-features=AutomationControlled"
                ]
            }
            if proxy_settings:
                launch_kwargs["proxy"] = proxy_settings

            browser = p.chromium.launch(**launch_kwargs)
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080}
            )

            context.add_cookies(cookies)
            page = context.new_page()

            print("1. 正在访问服务页面...")
            page.goto("https://fridaydev.fr/services/", wait_until="domcontentloaded", timeout=60000)
            time.sleep(5)

            page_text = page.inner_text("body")
            if "Mes services" not in page_text and "wabiss" not in page_text:
                print("❌ Cookie 已失效，请更新 Secrets 中的 COOKIE")
                page.screenshot(path="result.png", full_page=True)
                browser.close()
                sys.exit(1)

            print("✅ Cookie 有效，进入服务列表！")

            # 自动点击底部 Cookie 授权按钮（如果有）
            try:
                accept_cookie_btn = page.locator("button:has-text('Accepter')")
                if accept_cookie_btn.count() > 0 and accept_cookie_btn.first.is_visible():
                    accept_cookie_btn.first.click()
                    print("🍪 已关闭底部 Cookie 提示条")
                    time.sleep(1)
            except Exception:
                pass

            old_dates = extract_dates(page)
            print(f"📅 当前页面检测到日期: {old_dates}")

            print("2. 正在精确定位卡片中的续期按钮...")

            # 1. 优先匹配 "Renouveler gratuitement"（免费续期）
            # 2. 其次匹配纯 "Renouveler" 按钮
            # 3. 坚决排除 "À renouveler" (顶部标签) 和 "Renouvelable dans" (倒计时)
            renew_btn = page.locator("button, a").filter(
                has_text=re.compile(r"Renouveler\s+gratuitement|^Renouveler$", re.I)
            ).filter(
                has_not_text="À renouveler"
            ).filter(
                has_not_text="Renouvelable dans"
            )

            not_yet_btn = page.locator("text=/Renouvelable dans \\d+ jour/i")

            if renew_btn.count() > 0 and renew_btn.first.is_visible():
                target_text = renew_btn.first.inner_text().strip()
                print(f"🎉【成功锁定续期按钮】: 【{target_text}】，正在执行点击！")

                # 点击续费按钮
                renew_btn.first.click()
                time.sleep(4)

                # 确认弹窗处理（如果有）
                try:
                    modal_confirm = page.locator(
                        ".modal.show button, .modal.active button, .swal2-confirm, button:has-text('Confirmer'), button:has-text('Valider')"
                    ).filter(has_not_text="suppression").filter(has_not_text="Résilier")
                    if modal_confirm.count() > 0 and modal_confirm.first.is_visible():
                        modal_confirm.first.click(timeout=3000)
                        print("✅ 已点击确认弹窗")
                        time.sleep(3)
                except Exception:
                    pass

                # 刷新页面验证结果
                print("3. 正在刷新页面验证结果...")
                page.reload(wait_until="domcontentloaded")
                time.sleep(5)

                new_dates = extract_dates(page)
                new_page_text = page.inner_text("body")

                print(f"📅 刷新后页面日期: {new_dates}")

                if "Actif" in new_page_text and "Suspendu" not in new_page_text:
                    print("🎉🎉 成功！服务状态已由暂停恢复为 【Actif (正常运行)】！")
                elif "Renouvelable dans" in new_page_text:
                    print("🎉🎉 续期成功！按钮已进入下一次续期倒计时状态。")
                else:
                    print("✅ 续期流程已完成，请查看最终截图确认。")

            elif not_yet_btn.count() > 0:
                status_text = not_yet_btn.first.inner_text().strip()
                print(f"🔒【暂不可续期】倒计时状态: 【{status_text}】")
            else:
                print("ℹ️ 未发现续期按钮，当前可能已成功续期。")

            page.screenshot(path="result.png", full_page=True)
            print("📸 最终截图已保存至 result.png")
            browser.close()
    finally:
        stop_singbox(singbox_proc)


if __name__ == "__main__":
    run()
