#!/usr/bin/env python3
"""nekomomo TTS Server v3 — subprocess 直调 doubao_ws_client.py，无 Node.js 开销"""

import subprocess, tempfile, os, shutil, sys, json
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs

# 改为你自己的桥接服务地址与 TTS 客户端路径
BRIDGE_API = "http://127.0.0.1:9092"
DOUBAO_CLIENT = "<openclaw-workspace>/skills/nekomomo-tts/doubao_ws_client.py"
PYTHON = "<tts-venv-python>"
CONTEXT = "用温柔慵懒的声线，像刚睡醒一样"

# 豆包凭证
APP_ID = ""
ACCESS_KEY = ""
RESOURCE_ID = "seed-icl-2.0"
MODEL = "seed-tts-2.0-expressive"
SPEAKER = "S_<your-clone-voice-id>"

class TTSHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode()
        params = parse_qs(body)
        text = params.get("text", [""])[0]
        context = params.get("context", [CONTEXT])[0]

        if not text:
            self.send_error(400, "Missing text")
            return

        tmpdir = tempfile.mkdtemp(prefix="nkv3-")
        mp3_path = os.path.join(tmpdir, "output.mp3")
        try:
            ctx_json = json.dumps([context])
            r = subprocess.run(
                [PYTHON, DOUBAO_CLIENT,
                 "--appid", APP_ID, "--access-token", ACCESS_KEY,
                 "--resource-id", RESOURCE_ID, "--model", MODEL,
                 "--speaker", SPEAKER, "--text", text,
                 "--context-texts", ctx_json,
                 "--audio-format", "mp3", "--sample-rate", "24000",
                 "--output", mp3_path],
                timeout=60, capture_output=True, text=True
            )
            if r.returncode != 0 or not os.path.exists(mp3_path):
                print(f"❌ TTS失败: {r.stderr[:200]}", flush=True)
                self.send_error(500)
                return

            print(f"✅ TTS: {len(text)}字 → {os.path.getsize(mp3_path)}B MP3", flush=True)

            r2 = subprocess.run(
                ["curl", "-s", "-X", "POST", f"{BRIDGE_API}/api/play/file?blocking=true",
                 "-F", f"file=@{mp3_path}"],
                timeout=60, capture_output=True, text=True
            )
            print(f"📤 {r2.stdout[:80] if r2.returncode==0 else r2.stderr[:80]}", flush=True)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        except Exception as e:
            print(f"❌ {e}", flush=True)
            self.send_error(500)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def log_message(self, f, *a):
        pass

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9876
    HTTPServer(("127.0.0.1", port), TTSHandler).serve_forever()
