"""独立 HTTP 入口：不导入调用方脚本，stdin 消失时也不等待 DNS。"""
import ctypes
import json
import os
import signal
import sys
import threading
from queue import Queue

import requests

from .sender import _post


def _read_requests(lines):
    for line in sys.stdin.buffer:
        lines.put(line)
    # 请求线程可能卡在系统解析器中，不能等待它退出。
    os._exit(1)


def main():
    if sys.platform == "linux":
        parent_pid = int(sys.argv[1])
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            errno = ctypes.get_errno()
            raise OSError(errno, os.strerror(errno))
        if os.getppid() != parent_pid:  # 父进程可能在 prctl 前已退出。
            sys.exit(1)

    lines = Queue()
    threading.Thread(target=_read_requests, args=(lines,), daemon=True).start()
    with requests.Session() as session:
        while True:
            url, data, timeout = json.loads(lines.get())
            session.cookies.clear()  # 不跨 webhook 保留 Cookie。
            print(json.dumps(_post(session.post, url, data, timeout)), flush=True)


if __name__ == "__main__":
    main()
