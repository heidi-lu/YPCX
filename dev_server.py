"""Local development launcher: uvicorn reload, but ignore venv changes."""
import os
import sys

from uvicorn.supervisors.watchfilesreload import FileFilter

_original_call = FileFilter.__call__


def _call(self, path):
    text = str(path)
    if "/venv/" in text or "/.venv/" in text or text.endswith("/venv") or text.endswith("/.venv"):
        return False
    return _original_call(self, path)


FileFilter.__call__ = _call


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit("usage: dev_server.py <app> <port>")
    import uvicorn

    # 默认监听局域网（账号登录后同一 Wi-Fi 的电脑可访问）；只允许本机时设 YPCX_HOST=127.0.0.1
    host = os.getenv("YPCX_HOST", "0.0.0.0")
    uvicorn.run(sys.argv[1], host=host, port=int(sys.argv[2]), reload=True)
