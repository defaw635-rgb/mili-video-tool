from __future__ import annotations

import socket
import sys
import ipaddress
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn

from app.config import ServerConfig


def local_ipv4() -> str:
    # Prefer an active physical Ethernet/Wi-Fi adapter. Desktop AI tools,
    # VMware, WSL and VPN software often install virtual routes that can win
    # a UDP routing probe but are not reachable by coworkers on the LAN.
    try:
        import psutil

        excluded = ("vmware", "virtual", "vethernet", "wsl", "loopback", "meta", "tailscale", "zerotier")
        physical: list[str] = []
        stats = psutil.net_if_stats()
        for adapter, addresses in psutil.net_if_addrs().items():
            if not stats.get(adapter) or not stats[adapter].isup:
                continue
            if any(token in adapter.casefold() for token in excluded):
                continue
            for address in addresses:
                if address.family != socket.AF_INET:
                    continue
                try:
                    value = ipaddress.ip_address(address.address)
                except ValueError:
                    continue
                if value.is_loopback or value.is_link_local or not value.is_private:
                    continue
                physical.append(address.address)
        if physical:
            return physical[0]
    except Exception:
        pass

    candidates: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
            connection.connect(("8.8.8.8", 80))
            candidates.append(connection.getsockname()[0])
    except OSError:
        pass
    try:
        candidates.extend(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    excluded_networks = (
        ipaddress.ip_network("198.18.0.0/15"),
        ipaddress.ip_network("169.254.0.0/16"),
    )
    for item in candidates:
        try:
            address = ipaddress.ip_address(item)
        except ValueError:
            continue
        if address.version == 4 and not address.is_loopback and not any(address in network for network in excluded_networks):
            return item
    return "请运行 ipconfig 查看"


def main() -> None:
    config = ServerConfig.load(ROOT)
    print("\n============================================================")
    print("  内容部批量混剪服务器已启动")
    print("============================================================")
    print(f"  本机访问：http://127.0.0.1:{config.port}")
    print(f"  公司内网访问：http://{local_ipv4()}:{config.port}")
    print("\n  服务正在 Windows 后台运行，不依赖 Codex 或浏览器。")
    print("============================================================\n")
    uvicorn.run("app.main:app", host=config.host, port=config.port, log_level="info", access_log=True)


if __name__ == "__main__":
    main()
