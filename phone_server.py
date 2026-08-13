import asyncio, json, os, struct, wave, base64, hashlib
from pathlib import Path

PORT = 8766
_ROOT = Path(__file__).resolve().parent
SOUNDS = str(_ROOT / "sounds" / "nekomono")
WAKE_WAV = f"{SOUNDS}/wake/wake-01.wav"
EXIT_WAV = f"{SOUNDS}/exit/bye-01.wav"
HTML = str(_ROOT / "phone.html")
audio_buf = bytearray()

async def ws_send(writer, data):
    if isinstance(data, dict): data = json.dumps(data).encode()
    elif isinstance(data, str): data = data.encode()
    frame = bytearray([0x81]); l = len(data)
    if l < 126: frame.append(l)
    elif l < 65536: frame.extend([126, (l>>8)&0xFF, l&0xFF])
    frame.extend(data); writer.write(bytes(frame)); await writer.drain()

async def ws_recv(reader):
    h = await reader.readexactly(2); l = h[1] & 0x7F
    if l == 126: l = struct.unpack('>H', await reader.readexactly(2))[0]
    elif l == 127: l = struct.unpack('>Q', await reader.readexactly(8))[0]
    mk = await reader.readexactly(4); p = await reader.readexactly(l)
    return bytes(b ^ mk[i%4] for i, b in enumerate(p))

async def handle(reader, writer):
    global audio_buf
    # 读HTTP头
    buf = b''
    while b'\r\n\r\n' not in buf: buf += await reader.read(1024)
    req_s = buf.decode(errors='ignore')
    print(f"REQ: {req_s[:200]}")

    if 'Upgrade: websocket' in req_s:
        for line in req_s.split('\r\n'):
            if line.lower().startswith('sec-websocket-key:'):
                key = line.split(':',1)[1].strip()
                break
        acc = base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        r = f'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n'
        writer.write(r.encode()); await writer.drain()
        print(f"📱 WS connected")
        try:
            while True:
                data = await ws_recv(reader)
                msg = json.loads(data.decode())
                t = msg.get("type","")
                if t == "wake":
                    print("🔥 唤醒!"); wav = open(WAKE_WAV,'rb').read()
                    await ws_send(writer, {"type":"play_wav","label":"wake"})
                    f = bytearray([0x82]); l=len(wav)
                    if l<126: f.append(l)
                    elif l<65536: f.extend([126,(l>>8)&0xFF,l&0xFF])
                    f.extend(wav); writer.write(bytes(f)); await writer.drain()
                    audio_buf.clear()
                elif t == "audio":
                    audio_buf.extend(base64.b64decode(msg["data"]))
                elif t == "bye":
                    print("👋 再见!"); wav = open(EXIT_WAV,'rb').read()
                    f = bytearray([0x82]); l=len(wav)
                    if l<126: f.append(l)
                    elif l<65536: f.extend([126,(l>>8)&0xFF,l&0xFF])
                    f.extend(wav); writer.write(bytes(f)); await writer.drain()
                    if len(audio_buf)>0:
                        pcm="/tmp/phone_recording.wav"
                        with wave.open(pcm,'wb') as wf:
                            wf.setnchannels(1);wf.setsampwidth(2);wf.setframerate(16000)
                            wf.writeframes(audio_buf)
                        print(f"💾 {pcm} ({len(audio_buf)}B)")
                        audio_buf.clear()
        except Exception as e: print(f"WS err: {e}")
        finally: writer.close()
    else:
        path = req_s.split(' ')[1]
        if path in ('/','/index.html'):
            body = open(HTML,'rb').read()
            writer.write(f'HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {len(body)}\r\n\r\n'.encode()+body)
        elif path == '/manifest.json':
            body = json.dumps({"name":"Neko","start_url":"/","display":"standalone","theme_color":"#ff69b4"}).encode()
            writer.write(f'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n'.encode()+body)
        else:
            writer.write(b'HTTP/1.1 404\r\n\r\n')
        await writer.drain(); writer.close()

async def main():
    srv = await asyncio.start_server(handle, '0.0.0.0', PORT)
    print(f"🌐 http://0.0.0.0:{PORT}")
    async with srv: await srv.serve_forever()

asyncio.run(main())
