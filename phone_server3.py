#!/usr/bin/env python3
"""手机音频测试 — WSS:8766 + HTTPS:8767 + sherpa-onnx KWS"""

import asyncio, json, os, ssl, wave, base64, subprocess
from pathlib import Path
import numpy as np, sherpa_onnx, websockets
from websockets.asyncio.server import serve

_ROOT = Path(__file__).resolve().parent
WSS, HTTPS = 8766, 8767
SOUNDS = str(_ROOT / "sounds" / "nekomono")
MODEL = str(_ROOT / "core" / "models")
HTML = str(_ROOT / "phone.html")
BRIDGE = "http://192.168.x.x:9092"
CERT, KEY = "/tmp/cert.pem", "/tmp/key.pem"

audio_buf = bytearray()
spotter = sherpa_onnx.KeywordSpotter(provider="cpu", num_threads=1, max_active_paths=8, keywords_score=2.0, keywords_threshold=0.2, num_trailing_blanks=0, keywords_file=f"{MODEL}/keywords.txt", tokens=f"{MODEL}/tokens.txt", encoder=f"{MODEL}/encoder.onnx", decoder=f"{MODEL}/decoder.onnx", joiner=f"{MODEL}/joiner.onnx")
kws_stream = spotter.create_stream()

def feed_kws(pcm):
    global kws_stream
    s = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    kws_stream.accept_waveform(16000, s)
    while spotter.is_ready(kws_stream):
        spotter.decode_stream(kws_stream)
        r = spotter.get_result(kws_stream)
        if r: spotter.reset_stream(kws_stream); return r.lower()
    return None

def play_spk(path):
    r = subprocess.run(["curl","-s","-X","POST",f"{BRIDGE}/api/play/file?blocking=true","-F",f"file=@{path}"], timeout=30, capture_output=True, text=True)
    print(f"  🔊 {'OK' if r.returncode==0 else 'FAIL'}")

async def handle_ws(ws):
    global audio_buf, kws_stream
    print("📱 已连接")
    try:
        async for msg in ws:
            d = json.loads(msg); t = d.get("type","")
            if t == "kws_audio":
                kw = feed_kws(base64.b64decode(d["data"]))
                if kw:
                    print(f"🔥 KWS: {kw}")
                    await ws.send(json.dumps({"type":"kws_detect","text":kw}))
                    if "小秘书" in kw or "小助手" in kw:
                        print("🔥 自动唤醒!"); play_spk(f"{SOUNDS}/wake/wake-01.wav"); audio_buf.clear()
                        await ws.send(json.dumps({"type":"play_done"}))
                    elif "再见" in kw or "退出" in kw:
                        print("👋 KWS再见!"); play_spk(f"{SOUNDS}/exit/bye-01.wav")
                        await ws.send(json.dumps({"type":"bye_done"}))
            elif t == "wake":
                print("🔥 手动唤醒!"); play_spk(f"{SOUNDS}/wake/wake-01.wav"); audio_buf.clear()
                await ws.send(json.dumps({"type":"play_done"}))
            elif t == "audio":
                audio_buf.extend(base64.b64decode(d["data"]))
            elif t == "audio_done":
                if len(audio_buf) > 0:
                    p = "/tmp/phone_recording.wav"
                    with wave.open(p,'wb') as wf:
                        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
                        wf.writeframes(audio_buf)
                    print(f"💾 {p} ({len(audio_buf)}B)")
                    audio_buf.clear(); kws_stream = spotter.create_stream()
            elif t == "bye":
                print("👋 手动再见!"); play_spk(f"{SOUNDS}/exit/bye-01.wav")
                kws_stream = spotter.create_stream()
                await ws.send(json.dumps({"type":"bye_done"}))
    except Exception as e: print(f"❌ {e}")

async def handle_http(r, w):
    req = (await r.read(4096)).decode(errors='ignore')
    path = req.split(' ')[1] if ' ' in req else '/'
    if path in ('/','/index.html'):
        body = open(HTML,'rb').read()
        hdr = f'HTTP/1.1 200 OK\r\nCache-Control: no-cache\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {len(body)}\r\n\r\n'
        w.write(hdr.encode()+body)
    else: w.write(b'HTTP/1.1 404\r\n\r\n')
    await w.drain(); w.close()

async def main():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(CERT, KEY)
    a = await serve(handle_ws, "0.0.0.0", WSS, ssl=ctx)
    b = await asyncio.start_server(handle_http, "0.0.0.0", HTTPS, ssl=ctx)
    print(f"🔒 https://0.0.0.0:{HTTPS} | wss://0.0.0.0:{WSS}")
    await asyncio.gather(a.serve_forever(), b.serve_forever())

asyncio.run(main())
