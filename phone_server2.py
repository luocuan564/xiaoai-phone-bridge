#!/usr/bin/env python3
"""手机音频测试 — WS接收手机音频 → Bridge API 推音箱播放"""

import asyncio, json, os, struct, wave, base64, subprocess
from pathlib import Path
import websockets
from websockets.asyncio.server import serve

_ROOT = Path(__file__).resolve().parent
PORT = 8767
HTTP_PORT = 8768
SOUNDS = str(_ROOT / "sounds" / "nekomono")
WAKE_WAV = f"{SOUNDS}/wake/wake-01.wav"
EXIT_WAV = f"{SOUNDS}/exit/bye-01.wav"
HTML_PATH = str(_ROOT / "phone.html")
BRIDGE_API = "http://192.168.x.x:9092"

audio_buf = bytearray()

def play_on_speaker(wav_path):
    """通过 Bridge API 在音箱上播放 WAV 文件"""
    r = subprocess.run(
        ["curl", "-s", "-X", "POST", f"{BRIDGE_API}/api/play/file?blocking=true",
         "-F", f"file=@{wav_path}"],
        timeout=30, capture_output=True, text=True
    )
    ok = r.returncode == 0
    print(f"  🔊 音箱: {'OK' if ok else 'FAIL'} {r.stdout[:80] if ok else r.stderr[:80]}")
    return ok

async def handle_ws(ws):
    global audio_buf
    print(f"📱 手机已连接")
    try:
        async for msg in ws:
            data = json.loads(msg) if isinstance(msg, str) else {}
            t = data.get("type", "")

            if t == "wake":
                print("🔥 唤醒!")
                play_on_speaker(WAKE_WAV)
                audio_buf.clear()
                # 通知手机可以开始录音了
                await ws.send(json.dumps({"type": "play_done"}))

            elif t == "audio":
                audio_buf.extend(base64.b64decode(data["data"]))

            elif t == "audio_done":
                if len(audio_buf) > 0:
                    pcm = "/tmp/phone_recording.wav"
                    with wave.open(pcm, 'wb') as wf:
                        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
                        wf.writeframes(audio_buf)
                    print(f"💾 录音保存: {pcm} ({len(audio_buf)}B PCM, ~{len(audio_buf)/32000:.1f}s)")
                    audio_buf.clear()
                else:
                    print("⚠️ 录音为空")

            elif t == "bye":
                print("👋 再见!")
                play_on_speaker(EXIT_WAV)

    except Exception as e:
        print(f"❌ {e}")

async def handle_http(reader, writer):
    req = (await reader.read(4096)).decode(errors='ignore')
    path = req.split(' ')[1] if ' ' in req else '/'
    if path in ('/', '/index.html'):
        body = open(HTML_PATH, 'rb').read()
        r = f'HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {len(body)}\r\n\r\n'
        writer.write(r.encode() + body)
    elif path == '/manifest.json':
        body = json.dumps({"name":"Neko","start_url":"/","display":"standalone","theme_color":"#ff69b4"}).encode()
        r = f'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n'
        writer.write(r.encode() + body)
    else:
        writer.write(b'HTTP/1.1 404\r\n\r\n')
    await writer.drain()
    writer.close()

async def main():
    ws_server = await serve(handle_ws, "0.0.0.0", PORT)
    http_server = await asyncio.start_server(handle_http, "0.0.0.0", HTTP_PORT)
    print(f"🌐 HTTP: http://0.0.0.0:{HTTP_PORT}")
    print(f"🔌 WS:   ws://0.0.0.0:{PORT}")
    print(f"🎵 wake: {os.path.basename(WAKE_WAV)}")
    print(f"👋 exit: {os.path.basename(EXIT_WAV)}")
    await asyncio.gather(ws_server.serve_forever(), http_server.serve_forever())

asyncio.run(main())
