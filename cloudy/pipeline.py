"""Bounded scan-ahead and independent upload connections for one locked job."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import copy_context
from queue import Empty, Full, Queue
import threading

from . import transfers
from .load import available_memory_mib
from .replicas import ReplicaWriter


@contextmanager
def analyzed(items, capacity):
    queue = Queue(maxsize=capacity)
    closed = threading.Event()
    end = object()

    def send(value):
        while not closed.is_set():
            try:
                queue.put(value, timeout=.1)
                return
            except Full:
                continue

    def produce():
        try:
            for item in items:
                if closed.is_set():
                    return
                send(item)
        except BaseException as exc:
            send(exc)
        else:
            send(end)

    def consume():
        while True:
            transfers.checkpoint()
            try:
                item = queue.get(timeout=.1)
            except Empty:
                continue
            if item is end:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    thread = threading.Thread(target=copy_context().run, args=(produce,), name="cloudy-scan")
    thread.start()
    try:
        yield consume()
    finally:
        closed.set()
        thread.join()


class UploadPool:
    def __init__(self, state, job):
        self.state, self.targets = state, job["targets"]
        workers = job["max_uploads"]
        self.chunk = job["chunk"] * 1024**2
        # Allow for plaintext, authenticated ciphertext, verification and the
        # additional ciphertext read-backs on the mirror connections.
        try:
            budget_mib = max(1, available_memory_mib() // (4 * (5 + len(self.targets))))
        except (OSError, ValueError):
            budget_mib = 48
        self.part_workers = max(1, min(workers, budget_mib // job["chunk"]))
        self.available_bytes = max(self.chunk, budget_mib * 1024**2)
        self.memory = threading.Condition()
        self.capacity = workers * 2
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cloudy-upload")
        # The file/part executor uploads the first copy. Each additional target
        # has its own workers, so its transfers do not consume another's slots.
        self.mirrors = {name: ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cloudy-replica")
                        for name in self.targets[1:]}
        self.local = threading.local()
        self.connections = []
        self.guard = threading.Lock()

    @contextmanager
    def file_buffers(self, file_size):
        needed = min(self.chunk, file_size)
        with self.memory:
            while self.available_bytes < needed:
                transfers.checkpoint()
                self.memory.wait(.1)
            self.available_bytes -= needed
        try:
            yield
        finally:
            with self.memory:
                self.available_bytes += needed
                self.memory.notify_all()

    def remote(self):
        if not hasattr(self.local, "remote"):
            connections = []
            try:
                for target in self.targets:
                    connections.append((target, transfers.TransferStorage(self.state.target(target))))
            except Exception:
                for _, remote in connections:
                    remote.close()
                raise
            self.local.remote = ReplicaWriter(connections, self.mirrors) if self.mirrors else connections[0][1]
            with self.guard:
                self.connections.append(self.local.remote)
        return self.local.remote

    def results(self, function, items, limit=None):
        """Only the coordinator consumes futures and mutates the job result."""
        waiting = {}
        items = iter(items)
        exhausted = False
        try:
            while waiting or not exhausted:
                while len(waiting) < (limit or self.capacity) and not exhausted:
                    transfers.checkpoint()
                    try:
                        item = next(items)
                    except StopIteration:
                        exhausted = True
                    else:
                        future = self.executor.submit(copy_context().run, function, item)
                        waiting[future] = item
                if waiting:
                    done, _ = wait(waiting, timeout=.1, return_when=FIRST_COMPLETED)
                    transfers.checkpoint()
                    for future in done:
                        yield waiting.pop(future), future
        finally:
            for future in waiting:
                future.cancel()
            if waiting:
                wait(waiting)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.executor.shutdown(wait=True, cancel_futures=True)
        for executor in self.mirrors.values():
            executor.shutdown(wait=True, cancel_futures=True)
        for connection in self.connections:
            connection.close()
