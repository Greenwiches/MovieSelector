"""广州 IMAX 选厅助手本地 Web 应用（Flask）。

启动方式：
    python app.py
    python app.py --port 5178 --no-browser
"""

from __future__ import annotations

import argparse
import io
import logging
import os
import socket
import threading
import webbrowser
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

from flask import Flask, jsonify, request, send_file, send_from_directory

from app_service import ImaxAppService
from maoyan_crawler import RiskControlError

PROJECT_DIR = Path(__file__).resolve().parent
STATIC_DIR = PROJECT_DIR / "static"


def create_app(service: ImaxAppService | None = None) -> Flask:
    flask_app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
    flask_app.config["JSON_AS_ASCII"] = False
    svc = service or ImaxAppService()
    flask_app.config["IMAX_SERVICE"] = svc

    @flask_app.get("/")
    def index():
        return send_from_directory(str(STATIC_DIR), "index.html")

    @flask_app.get("/api/bootstrap")
    def api_bootstrap():
        try:
            return jsonify(svc.get_bootstrap())
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @flask_app.get("/api/movies")
    def api_movies():
        kw = request.args.get("kw", "")
        refresh = request.args.get("refresh", "0") == "1"
        try:
            movies = svc.get_movies(keyword=kw, refresh=refresh)
            return jsonify({"movies": movies})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 502

    @flask_app.get("/api/board")
    def api_board():
        movie_id = request.args.get("movie_id")
        date = request.args.get("date", "")
        try:
            return jsonify(svc.build_board(movie_id=movie_id, date=date))
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @flask_app.post("/api/crawl-prices")
    def api_crawl_prices():
        data = request.get_json(silent=True) or {}
        movie_id = data.get("movie_id")
        movie_name = str(data.get("movie_name") or "").strip()
        date = str(data.get("date") or "").strip()
        if not movie_id or not date:
            return jsonify({"error": "缺少 movie_id 或 date"}), 400
        try:
            task = svc.start_price_crawl_task(int(movie_id), movie_name or f"影片{movie_id}", date)
            return jsonify({"task": task})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @flask_app.post("/api/crawl-cinema")
    def api_crawl_cinema():
        data = request.get_json(silent=True) or {}
        shp_name = str(data.get("shp_name") or "").strip()
        movie_id = data.get("movie_id")
        movie_name = str(data.get("movie_name") or "").strip()
        date = str(data.get("date") or "").strip()
        if not shp_name or not movie_id or not date:
            return jsonify({"error": "缺少 shp_name、movie_id 或 date"}), 400
        try:
            res = svc.crawl_single_cinema_price(
                shp_name=shp_name,
                movie_id=int(movie_id),
                movie_name=movie_name or f"影片{movie_id}",
                date=date,
            )
            return jsonify({"ok": True, "result": res})
        except RiskControlError as exc:
            return jsonify({"error": str(exc)}), 429
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"error": str(exc)}), 502

    @flask_app.post("/api/fetch-transit")
    def api_fetch_transit():
        data = request.get_json(silent=True) or {}
        mode = str(data.get("mode") or "missing").strip()
        if mode not in ("missing", "all"):
            return jsonify({"error": "mode 仅支持 missing 或 all"}), 400
        try:
            task = svc.start_transit_fetch_task(mode=mode)
            return jsonify({"task": task})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @flask_app.get("/api/tasks/<task_id>")
    def api_task_status(task_id: str):
        task = svc.tasks.get(task_id)
        if not task:
            return jsonify({"error": "任务不存在"}), 404
        return jsonify({"task": task})

    @flask_app.post("/api/settings")
    def api_settings():
        data = request.get_json(silent=True) or {}
        try:
            return jsonify(svc.update_config(data))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @flask_app.post("/api/test-map-api")
    def api_test_map_api():
        try:
            return jsonify(svc.test_map_api())
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"error": str(exc)}), 502

    @flask_app.post("/api/specs")
    def api_specs():
        data = request.get_json(silent=True) or {}
        try:
            saved = svc.update_spec(data)
            return jsonify({"ok": True, "spec": saved})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @flask_app.get("/api/export")
    def api_export():
        movie_id = request.args.get("movie_id")
        date = request.args.get("date", "")
        fmt = request.args.get("format", "xlsx")
        try:
            raw, mimetype, filename = svc.export_report(movie_id=movie_id, date=date, fmt=fmt)
            resp = send_file(
                io.BytesIO(raw),
                mimetype=mimetype,
                as_attachment=True,
                download_name=filename,
            )
            resp.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
            return resp
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    return flask_app


def _is_port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex((host, port)) == 0


def _is_imax_app_running(url: str) -> bool:
    try:
        with urlopen(f"{url}/api/bootstrap", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    parser = argparse.ArgumentParser(description="广州 IMAX 选厅助手本地 Web 应用")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=5178, help="监听端口（默认 5178）")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    no_browser = args.no_browser or os.environ.get("IMAX_NO_BROWSER") == "1"
    url = f"http://{args.host}:{args.port}"

    if _is_port_in_use(args.host, args.port):
        if _is_imax_app_running(url):
            print(f"\n广州 IMAX 选厅助手已在运行：{url}")
            if not no_browser:
                print("正在为您打开浏览器...")
                webbrowser.open(url)
            return
        print(f"\n[错误] 端口 {args.port} 已被其他程序占用，请尝试: python app.py --port 5188")
        raise SystemExit(1)

    print(f"\n广州 IMAX 选厅助手已启动：{url}")
    print("请保持此窗口开启；关闭窗口或按 Ctrl+C 可停止服务。\n")

    if not no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    flask_app = create_app()
    flask_app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
