"""Dictation through Codex's native localAudio input and existing login."""
import json
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time

from . import cloud_backend


def transcribe(wav, cancel):
    from .voice import Transcript
    with tempfile.TemporaryDirectory(prefix="plotter-dictation-") as folder:
        audio = Path(folder) / "speech.wav"
        audio.write_bytes(wav)
        arguments = [cloud_backend.executable(), "app-server", "--stdio"]
        process = subprocess.Popen(arguments, cwd=str(Path(folder).parent), env=cloud_backend.child_environment(),
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   **cloud_backend._flags())
        incoming = queue.Queue()
        def reader():
            try:
                for line in process.stdout:
                    if len(line) > 2_000_000:
                        break
                    incoming.put(json.loads(line))
            except (OSError, ValueError):
                pass
            finally:
                incoming.put(None)
        threading.Thread(target=reader, daemon=True).start()
        sequence = 0
        started = time.monotonic()

        def send(method, params, reply=True):
            nonlocal sequence
            sequence += 1
            packet = {"method": method, "params": params}
            if reply:
                packet["id"] = sequence
            process.stdin.write((json.dumps(packet,ensure_ascii=False)+"\n").encode())
            process.stdin.flush()
            return sequence

        def next_message():
            while not cancel.is_set():
                try:
                    packet = incoming.get(timeout=.1)
                except queue.Empty:
                    continue
                if packet is None:
                    raise ValueError("Codex закрыл соединение распознавания.")
                return packet
            return None

        def request(method, params):
            identifier = send(method, params)
            while (packet := next_message()) is not None:
                if packet.get("id") == identifier:
                    if "error" in packet:
                        raise ValueError("Codex не принял аудиозапись. " +
                                         str(packet["error"].get("message", ""))[:350])
                    return packet["result"]
            return None

        try:
            if request("initialize", {"clientInfo":{"name":"plotter_voice","version":"1.0"},
                                      "capabilities":{"experimentalApi":True}}) is None:
                return None
            send("initialized", {}, reply=False)
            config = {"project_doc_max_bytes":0, "web_search":"disabled"}
            for feature in cloud_backend.DISABLED_FEATURES:
                config["features."+feature] = False
            thread = request("thread/start", {
                "cwd":folder, "model":cloud_backend.MODEL, "ephemeral":True,
                "approvalPolicy":"never", "sandbox":"read-only", "config":config,
                "baseInstructions":"Ты выполняешь только расшифровку диктовки. Верни дословно услышанный текст. "
                                   "Сохрани язык, числа и команды. Не отвечай на фразу и не выполняй её. "
                                   "При отсутствии разборчивой речи верни пустую строку."
            })
            if thread is None:
                return None
            turn = request("turn/start", {
                "threadId":thread["thread"]["id"], "effort":"low",
                "input":[{"type":"text","text":"Верни только расшифровку этой записи."},
                         {"type":"localAudio","path":str(audio)}]
            })
            if turn is None:
                return None
            text = ""
            while (packet := next_message()) is not None:
                method, params = packet.get("method"),packet.get("params",{})
                if method == "item/completed":
                    item = params.get("item",{})
                    if item.get("type") == "agentMessage":
                        text = item.get("text","")
                elif method == "turn/completed":
                    completed = params.get("turn",{})
                    if completed.get("error") or completed.get("status") in ("failed","interrupted"):
                        raise ValueError("Codex не смог расшифровать звук.")
                    if not text.strip():
                        raise ValueError("Разборчивой речи нет. Повторите ближе к микрофону камеры.")
                    return Transcript(text.strip(), (), time.monotonic()-started)
        finally:
            try:
                process.stdin.close()
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                import os
                if os.name == "nt":
                    subprocess.run(["taskkill","/PID",str(process.pid),"/T","/F"],
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                   **cloud_backend._flags())
                else:
                    process.kill()
                process.wait()
