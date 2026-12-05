import argparse
import socket
import threading
import time
import webbrowser

import uvicorn


def wait_for_port(host: str, port: int, timeout: float = 12.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.2)
    return False


def start_backend(host: str, port: int) -> None:
    uvicorn.run("server:app", host=host, port=port, log_level="warning")


def main() -> None:
    parser = argparse.ArgumentParser(description="Lanzador híbrido J.A.R.V.I.S. Desktop + Web")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--browser", action="store_true", help="Abrir en navegador web en vez de ventana nativa")
    args = parser.parse_args()

    host = "127.0.0.1"
    url = f"http://{host}:{args.port}"

    if not wait_for_port(host, args.port, timeout=0.6):
        server_thread = threading.Thread(target=start_backend, args=(host, args.port), daemon=True)
        server_thread.start()
        if not wait_for_port(host, args.port):
            raise RuntimeError(f"No se pudo iniciar el motor local en {url}")

    if args.browser:
        webbrowser.open(url)
        print(f"J.A.R.V.I.S. activo en {url} (Ctrl+C para cerrar)")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            return

    try:
        import webview

        webview.create_window(
            "J.A.R.V.I.S. // Mark-VII Desktop Agent",
            url,
            width=1280,
            height=800,
            min_size=(960, 620),
            background_color="#030914",
        )
        webview.start()
    except Exception:
        webbrowser.open(url)
        print(f"J.A.R.V.I.S. activo en navegador: {url}")
        while True:
            time.sleep(1)


if __name__ == "__main__":
    main()
