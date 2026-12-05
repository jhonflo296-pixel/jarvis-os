import argparse
import urllib.parse
from pathlib import Path
import webview

BASE_DIR = Path(__file__).parent.resolve()
HTML_FILE = BASE_DIR / "static" / "hologram.html"


class HoloApi:
    def __init__(self) -> None:
        self.win = None

    def close_window(self) -> None:
        if self.win:
            self.win.destroy()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--preset", default="atom")
    parser.add_argument("--title", default="PROYECCIÓN HOLOGRÁFICA 3D")
    parser.add_argument("--subtitle", default="")
    parser.add_argument("--z", type=int, default=6)
    parser.add_argument("--nodes", default="")
    args = parser.parse_args()

    query = urllib.parse.urlencode(
        {
            "preset": args.preset,
            "title": args.title,
            "subtitle": args.subtitle,
            "z": args.z,
            "nodes": args.nodes,
        }
    )
    url = f"{HTML_FILE.as_uri()}?{query}"

    api = HoloApi()
    win = webview.create_window(
        "J.A.R.V.I.S. Holograma 3D",
        url,
        width=580,
        height=490,
        frameless=True,
        on_top=True,
        easy_drag=False,
        background_color="#020812",
        js_api=api,
    )
    api.win = win
    webview.start()


if __name__ == "__main__":
    main()
