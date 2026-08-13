"""MyStream 偏移读：clear / stop 后必须能立刻读到新音频。"""

from core.services.audio.stream import MyStream


def _make_input_stream() -> MyStream:
    return MyStream(
        rate=16000,
        channels=1,
        format=8,  # paInt16 placeholder
        input=True,
        output=False,
        frames_per_buffer=512,
        start=True,
    )


def test_clear_input_resets_offset():
    stream = _make_input_stream()
    frame = b"\x01\x00" * 512  # 1024 bytes

    # 推进 offset
    for _ in range(10):
        stream.input(frame)
    assert stream.read(512) == frame
    assert stream._read_offset == 1024

    # 只 clear bytearray 的旧 bug 路径：模拟后应自愈或 clear_input 正确
    stream.clear_input()
    assert stream._read_offset == 0
    assert len(stream.input_bytes) == 0

    stream.input(frame)
    got = stream.read(512)
    assert got == frame
    stream.close()


def test_stop_stream_resets_offset():
    stream = _make_input_stream()
    frame = b"\x02\x00" * 512

    for _ in range(5):
        stream.input(frame)
    assert stream.read(512) == frame
    assert stream._read_offset > 0

    stream.stop_stream()
    assert stream._read_offset == 0
    assert len(stream.input_bytes) == 0

    stream.start_stream()
    stream.input(frame)
    assert stream.read(512) == frame
    stream.close()


def test_stale_offset_self_heals_after_external_clear():
    """VAD.resume 旧代码只 clear bytearray：read 应自愈而非假死。"""
    stream = _make_input_stream()
    frame = b"\x03\x00" * 512

    for _ in range(20):
        stream.input(frame)
    # 读掉一部分，留下较大 offset
    for _ in range(10):
        stream.read(512)
    stale_offset = stream._read_offset
    assert stale_offset > 0

    # 错误地只清 buffer（历史 bug）
    stream.input_bytes.clear()
    assert stream._read_offset == stale_offset

    # 新数据到达：自愈后第一帧即可读到
    stream.input(frame)
    got = stream.read(512)
    assert got == frame
    stream.close()


def test_read_all_clears_offset():
    stream = _make_input_stream()
    frame = b"\x04\x00" * 512
    stream.input(frame)
    stream.read(512)
    data = stream.read()  # num_frames is None
    assert data == b""
    assert stream._read_offset == 0
    stream.close()


def test_input_bytes_hard_cap():
    """消费端不读时 input_bytes 不得超过 MAX_INPUT_BYTES。"""
    stream = _make_input_stream()
    chunk = b"\x05\x00" * 512  # 1024 bytes
    target = MyStream.MAX_INPUT_BYTES + 50_000
    written = 0
    while written < target:
        stream.input(chunk)
        written += len(chunk)

    assert len(stream.input_bytes) <= MyStream.MAX_INPUT_BYTES
    # 仍可读到最新数据窗口内的一帧
    got = stream.read(512)
    assert len(got) == 1024
    stream.close()


def test_input_cap_adjusts_read_offset():
    stream = _make_input_stream()
    frame = b"\x06\x00" * 512
    # 先写入并读一部分，制造非零 offset
    for _ in range(10):
        stream.input(frame)
    assert stream.read(512) == frame
    assert stream._read_offset > 0

    # 继续灌满超过上限
    while len(stream.input_bytes) < MyStream.MAX_INPUT_BYTES:
        stream.input(frame)
    stream.input(frame * 100)

    assert len(stream.input_bytes) <= MyStream.MAX_INPUT_BYTES
    assert stream._read_offset <= len(stream.input_bytes)
    stream.close()
