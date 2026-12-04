"""Identical encrypted objects on independently verified storage targets."""
from concurrent.futures import wait
from contextvars import copy_context

from . import transfers


def target_fields(job):
    return {"target": job["target"], "targets": job["targets"]} if len(job["targets"]) > 1 else {"target": job["target"]}


class ReplicaWriter:
    def __init__(self, connections, executors):
        self.connections = connections
        self.executors = executors

    def put(self, name, data):
        first, *copies = self.connections

        def upload(target, remote, verify):
            try:
                remote.put(name, data)
                if verify:
                    try:
                        if remote.get(name, len(data)) != data:
                            raise ValueError("分块回读校验失败")
                    except (OSError, ValueError) as invalid:
                        try:
                            remote.remove_object(name)
                        except OSError as cleanup:
                            raise OSError(f"{invalid}；清理副本失败：{cleanup}") from invalid
                        raise
            except (OSError, ValueError) as exc:
                raise OSError(f"{target} · {exc}") from exc

        futures = [self.executors[target].submit(copy_context().run, upload, target, remote, True)
                   for target, remote in copies]
        completed = []
        try:
            try:
                upload(*first, False)
                completed.append(first)
            finally:
                wait(futures)
                completed.extend(copy for copy, future in zip(copies, futures) if not future.exception())
            for future in futures:
                future.result()
        except transfers.Cancelled:
            raise
        except Exception as exc:
            errors = []
            for target, remote in completed:
                try:
                    remote.remove_object(name)
                except OSError as cleanup:
                    errors.append(f"{target} · {cleanup}")
            if errors:
                raise OSError(f"{exc}；清理副本失败：{'，'.join(errors)}") from exc
            raise

    def get(self, name, limit):
        target, remote = self.connections[0]
        try:
            return remote.get(name, limit)
        except (ValueError, OSError) as exc:
            raise OSError(f"{target} · {exc}") from exc

    def remove_object(self, name):
        errors = []
        for target, remote in self.connections:
            try:
                remote.remove_object(name)
            except OSError as exc:
                errors.append(f"{target} · {exc}")
        if errors:
            raise OSError("，".join(errors))

    def close(self):
        for _, remote in self.connections:
            remote.close()


class ReplicaReader:
    def __init__(self, targets, source):
        self.targets = list(targets)
        self.source = source

    def verified(self, name, limit, decode):
        errors = []
        for target in self.targets:
            transfers.checkpoint()
            try:
                value = decode(self.source(target).get(name, limit))
            except (OSError, ValueError) as exc:
                errors.append(f"{target} · {exc}")
                continue
            # Try the healthy copy first for the remaining chunks of this archive.
            self.targets.remove(target)
            self.targets.insert(0, target)
            return value
        raise OSError(f"所有副本均无法恢复 {name}：{'，'.join(errors)}")


def verified_read(remote, name, limit, decode):
    if isinstance(remote, ReplicaReader):
        return remote.verified(name, limit, decode)
    return decode(remote.get(name, limit))
