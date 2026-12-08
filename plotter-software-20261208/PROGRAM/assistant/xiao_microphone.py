"""Explicit capture from the Sense PDM microphone over USB or local Wi-Fi."""
from http.client import HTTPException
import io
import json
from pathlib import Path
import secrets
import time
from urllib.parse import urlencode
from urllib.request import Request
import wave

import numpy as np
import serial
from serial.tools import list_ports
from camera_client import urlopen, discover_xiao, saved_xiao_address, xiao_endpoints, endpoint


class CameraUnavailable(ValueError):
    """Capture did not start; another identified camera can be tried."""


def unpack_wav(raw):
    if not isinstance(raw,bytes) or not 44<=len(raw)<=960044:
        raise ValueError('Неверный размер звука XIAO.')
    try:
        with wave.open(io.BytesIO(raw), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                raise ValueError("XIAO прислала неверный формат звука.")
            frames = wav.getnframes()
            pcm = wav.readframes(frames)
    except (wave.Error,EOFError) as exc:
        raise ValueError('XIAO прислала повреждённый WAV.') from exc
    if len(pcm) != frames*2 or not 4000<=frames<=16000*30:
        raise ValueError("Запись с XIAO пришла не полностью.")
    return pcm, 16000, ()


def normalize_recording(pcm: bytes, sample_rate: int) -> bytes:
    """Prepare quiet XIAO audio for recognition after it reaches the PC."""
    if sample_rate != 16000 or not isinstance(pcm, bytes) or len(pcm) % 2:
        return pcm
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if not sample_rate // 4 <= samples.size <= sample_rate * 30:
        return pcm  # The WAV validator reports invalid duration.

    # Leave at least 250 ms of usable audio when removing the PDM startup click.
    startup = min(sample_rate // 8, samples.size - sample_rate // 4)
    samples = samples[startup:]
    radius = sample_rate * 3 // 1000
    window = np.full(2 * radius + 1, 1 / (2 * radius + 1), dtype=np.float32)
    local_mean = np.convolve(np.pad(samples, (radius, radius), mode="edge"), window, mode="valid")
    signal = samples - local_mean
    if np.sqrt(np.mean(signal ** 2)) >= 0.008:
        return pcm

    block_size = sample_rate // 20
    block_count = signal.size // block_size
    blocks = signal[:block_count * block_size].reshape(block_count, block_size)
    levels = np.sqrt(np.mean(blocks ** 2, axis=1))
    noise_floor = np.percentile(levels, 20)
    speech = levels[levels >= max(0.0006, noise_floor * 2.7)]
    if speech.size >= 3:
        speech_level = np.percentile(speech, 75)
        peak_level = np.percentile(np.abs(signal), 99.95)
        gain = max(1.0, min(75.0, 0.085 / speech_level, 0.9 / max(peak_level, speech_level)))
        signal = (signal * gain).clip(-0.97, 0.97)
    return bytes(startup * 2) + np.rint(signal * 32768).clip(-32768, 32767).astype("<i2").tobytes()


def capture(service):
    connection = Path(__file__).resolve().parent.parent / "data" / "camera-connection.json"
    name, address = saved_xiao_address(connection)
    try:
        host, status = discover_xiao(name, address)
    except (OSError,ValueError):
        status=None
    if status is not None:
        if status.get('microphone') is not True:
            raise ValueError('Для микрофона камеры нужна прошивка JD-CAM/3-AF.')
        url = xiao_endpoints(host)[1]
        if status.get("audio_sd_api") == 1 and status.get("scan_sd_ready") is True:
            return card_capture(service, url)
        return wifi_capture(service, url)
    ports=[p.device for p in list_ports.comports() if (p.vid,p.pid)==(0x303a,0x1001)]
    for name in ports:
        try:return usb_capture(service,name)
        except CameraUnavailable:continue
    raise ValueError('Камера XIAO недоступна по Wi-Fi и USB. Проверьте питание и сеть камеры.')


def usb_capture(service,name):
    from .voice import pcm_stats
    port = serial.Serial(baudrate=115200,timeout=.15,write_timeout=1)
    port.port=name
    port.dtr=True
    port.rts=False
    try:
        port.open()
    except OSError as exc:
        raise CameraUnavailable('USB камеры занят.') from exc
    def request(command,prefix):
        port.write(command+b"\n")
        until=time.monotonic()+3
        while time.monotonic()<until:
            line=port.readline(200)
            if line.startswith(b"PLOTTER_MIC_ERROR"):
                raise ValueError("Микрофон XIAO не смог записать звук.")
            if line.startswith(prefix):
                return line.decode("ascii").split()
        raise ValueError("XIAO не ответила. Нужна прошивка с голосовым вводом.")
    with port:
        active=False
        try:
            if service._cancel.is_set():
                return b"",16000,()
            port.write(b'PLOTTER_STATUS?\n')
            until=time.monotonic()+2
            verified=False
            while time.monotonic()<until and not service._cancel.is_set():
                try:
                    identity=json.loads(port.readline(2049))
                    verified=(isinstance(identity,dict) and identity.get('type')=='camera_status'
                              and identity.get('microphone') is True and identity.get('api_version')==3)
                    if verified:break
                except (ValueError,TypeError):pass
            if not verified:raise CameraUnavailable('Порт не подтвердил микрофон камеры XIAO.')
            reply=request(b"PLOTTER_MIC_START",b"PLOTTER_MIC ")
            if len(reply)!=3 or reply[1]!="recording":
                raise ValueError("Микрофон XIAO занят или не запустился.")
            recording_id=int(reply[2])
            active=True
            with service._lock:
                service._recording=True
            service._publish("state","Запись с камеры XIAO · нажми «Закончить запись»")
            until=time.monotonic()+31
            while not service._stop.wait(.1) and time.monotonic()<until:
                reply=request(b"PLOTTER_MIC?",b"PLOTTER_MIC_STATUS ")
                if len(reply)!=5 or int(reply[1])!=recording_id:
                    active=False  # Never cancel another client's recording.
                    raise ValueError("Запись XIAO сменилась. Повтори фразу.")
                service._publish("level",min(1.,int(reply[4])/10000*8))
                if reply[2]=="0":
                    break
            if service._cancel.is_set():
                return b"",16000,()
            reply=request(b"PLOTTER_MIC_STOP",b"PLOTTER_WAV ")
            if len(reply)!=2 or not 44<=int(reply[1])<=960044:
                raise ValueError("Неверный размер записи XIAO.")
            size=int(reply[1])
            data=bytearray()
            until=time.monotonic()+10
            while len(data)<size and time.monotonic()<until and not service._cancel.is_set():
                data.extend(port.read(min(8192,size-len(data))))
            if service._cancel.is_set():
                return b"",16000,()
            if len(data)!=size:
                raise ValueError("USB-запись получена не полностью.")
            active=False
            return unpack_wav(bytes(data))
        finally:
            if active and port.is_open:
                try:
                    request(b"PLOTTER_MIC_CANCEL",b"PLOTTER_MIC ")
                except (OSError,ValueError):
                    pass
            with service._lock:
                service._recording=False


def wifi_capture(service,url):
    def call(path,post=False):
        request=Request(endpoint(url,path),data=b"" if post else None)
        with urlopen(request,timeout=4) as response:
            data=response.read(960045)
            if len(data)>960044:
                raise ValueError("Слишком большая запись XIAO.")
            return data
    started=False
    try:
        if service._cancel.is_set():
            return b"",16000,()
        reply=json.loads(call("/audio/start",True))
        if (not isinstance(reply,dict) or reply.get("recording") is not True or
                type(reply.get('id')) is not int or not 0<reply['id']<2**32):
            raise ValueError("Микрофон XIAO занят или недоступен.")
        recording_id=reply["id"]
        started=True
        with service._lock:
            service._recording=True
        service._publish("state","Запись с камеры XIAO по Wi-Fi")
        deadline=time.monotonic()+32
        while not service._stop.wait(.15) and time.monotonic()<deadline:
            reply=json.loads(call("/audio/status"))
            if not isinstance(reply,dict) or reply.get("id")!=recording_id:
                started=False
                raise ValueError("Запись камеры сменилась.")
            if (type(reply.get('recording')) is not bool or type(reply.get('level')) is not int or
                    not 0<=reply['level']<=10000):
                raise ValueError('Камера прислала неверное состояние записи.')
            service._publish("level",min(1.,reply["level"]/10000*8))
            if not reply["recording"]:
                break
        if service._cancel.is_set():
            return b"",16000,()
        data=call("/audio/stop",True)
        started=False
        return unpack_wav(data)
    finally:
        if started:
            try:
                call("/audio/cancel",True)
            except (OSError,ValueError):
                pass
        with service._lock:
            service._recording=False


class CardMicrophone:
    def __init__(self, url):
        self.url = endpoint(url, "/audio/card")
        self.id = f"{secrets.randbelow(0xffffffff) + 1:08x}"

    def request(self, operation, *, offset=None, timeout=1.6):
        post = operation in {"start", "stop", "cancel"}
        query = {"id": self.id, "op": operation}
        if offset is not None:
            query["offset"] = offset
        return urlopen(Request(self.url + "?" + urlencode(query), data=b"" if post else None), timeout=timeout)

    def state(self, operation="state"):
        with self.request(operation) as response:
            data = response.read(1025)
        if len(data) > 1024:
            raise ValueError("Слишком большой ответ микрофона XIAO.")
        reply = json.loads(data)
        if (not isinstance(reply, dict) or reply.get("id") != self.id or
                type(reply.get("level")) is not int or not 0 <= reply["level"] <= 10000):
            raise ValueError("Камера прислала неверное состояние аудиозаписи.")
        return reply

    def download(self, size, cancelled):
        if type(size) is not int or not 44 <= size <= 960044:
            raise ValueError("Неверный размер WAV на microSD.")
        data = bytearray()
        failures = 0
        until = time.monotonic() + 40
        while len(data) < size and time.monotonic() < until and not cancelled.is_set():
            offset = len(data)
            try:
                with self.request("file", offset=offset, timeout=3) as response:
                    if (response.headers.get("X-Scan-Length") != str(size) or
                            response.headers.get("X-Scan-Offset") != str(offset)):
                        raise ValueError("Камера прислала неверную позицию аудиофайла.")
                    while len(data) < size and time.monotonic() < until and not cancelled.is_set():
                        chunk = response.read1(min(32768, size - len(data)))
                        if not chunk:
                            raise ConnectionError("Передача WAV прервалась.")
                        data.extend(chunk)
            except (OSError, HTTPException):
                failures = 1 if len(data) > offset else failures + 1
                if failures >= 8 or cancelled.wait(min(2, .4 * failures)):
                    break
        if cancelled.is_set():
            return b""
        if len(data) != size:
            raise OSError(f"Не удалось докачать WAV. Запись {self.id}.WAV сохранена на microSD камеры.")
        return bytes(data)


def card_capture(service, url):
    mic = CardMicrophone(url)
    requested = confirmed = False
    try:
        reply = None
        until = time.monotonic() + 8
        while time.monotonic() < until:
            if service._cancel.is_set():
                return b"", 16000, ()
            requested = True
            try:
                reply = mic.state("start")
            except (OSError, HTTPException):
                service._cancel.wait(.25)
                continue
            if reply.get("state") != "busy":
                break
            service._cancel.wait(.35)
        if service._cancel.is_set():
            return b"", 16000, ()
        if reply is None:
            raise OSError("XIAO не подтвердила запуск записи звука на microSD.")
        if reply.get("state") == "no_card":
            raise ValueError("Камера не смогла открыть microSD для записи звука.")
        if reply.get("state") != "recording":
            raise ValueError("Микрофон или microSD заняты. Дождитесь окончания скана и повторите запись.")
        confirmed = True
        with service._lock:
            service._recording = True
        service._publish("state", "Говорите · XIAO сохраняет запись на microSD")
        deadline = time.monotonic() + 31
        while not service._stop.wait(.28) and time.monotonic() < deadline:
            try:
                reply = mic.state()
            except (OSError, HTTPException):
                continue  # Recording continues on the camera while Wi-Fi recovers.
            service._publish("level", min(1., reply["level"] / 10000 * 8))
            if reply.get("state") != "recording":
                break
        if service._cancel.is_set():
            return b"", 16000, ()
        service._publish("state", "Сохраняю WAV и загружаю его с microSD…")
        until = time.monotonic() + 25
        while time.monotonic() < until and not service._cancel.is_set():
            try:
                reply = mic.state("stop")
                state = reply.get("state")
                if state == "ready":
                    raw = mic.download(reply.get("bytes"), service._cancel)
                    return unpack_wav(raw) if raw else (b"", 16000, ())
                if state in {"error", "cancelled", "missing"}:
                    raise ValueError("XIAO не сохранила WAV. Проверьте карту и повторите короткую запись.")
            except (OSError, HTTPException):
                if service._cancel.wait(.4):
                    break
                continue
            service._cancel.wait(.22)
        if service._cancel.is_set():
            return b"", 16000, ()
        raise OSError(f"Связь с XIAO пропала. Если запись завершена, WAV остался на microSD под именем {mic.id}.WAV.")
    finally:
        if requested and (service._cancel.is_set() or not confirmed):
            try:
                mic.state("cancel")
            except (OSError, ValueError, HTTPException):
                pass
        with service._lock:
            service._recording = False
