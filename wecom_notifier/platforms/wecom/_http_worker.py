"""独立 HTTP 入口：不导入调用方脚本，stdin 消失时也不等待 DNS。"""
import json
import os
import signal
import sys
import threading
from queue import Queue

if __name__ == "__main__" and sys.platform == "linux":
    import ctypes

    prctl = ctypes.CDLL(None, use_errno=True).prctl
    if prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), "PR_SET_PDEATHSIG failed")
    # 父进程也可能在解释器启动时、注册信号之前退出。
    if os.getppid() != int(sys.argv[1]):
        os._exit(1)

if __name__ == "__main__" and os.name == "posix" and os.getsid(0) != os.getpid():
    # 在子进程中脱离调用方进程组，避免 Popen(start_new_session=True) 禁用 posix_spawn。
    os.setsid()

import requests

from .sender import _http_environment, _post


def _read_requests(lines):
    for line in sys.stdin.buffer:
        lines.put(line)
    # 请求线程可能卡在系统解析器中，不能等待它退出。
    os._exit(1)


def main():
    lines = Queue()
    threading.Thread(target=_read_requests, args=(lines,), daemon=True).start()
    while True:
        url, data, timeout, environment = json.loads(lines.get())
        for name in _http_environment().keys() - environment.keys():
            del os.environ[name]
        os.environ.update(environment)
        # 独立会话：不复用按旧 CA 或旧代理建立的连接，也不保留 Cookie。
        print(json.dumps(_post(requests.post, url, data, timeout)), flush=True)


if __name__ == "__main__":
    main()
