"""Immutable file transport. All adapters use a preconfigured scope root."""
import os
from pathlib import Path
import posixpath
import re
import tempfile
from uuid import uuid4

QUEUES = {"pending","control","receipts","heartbeat","receipts_archive","pending_archive","control_archive","heartbeat_archive","quarantine"}
QUEUES.update({"observation_meta","model_receipts","model_receipts_archive"})
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,120}\.json", re.ASCII)


def entry(queue, name):
    if queue not in QUEUES or not NAME.fullmatch(name):
        raise ValueError("invalid queue entry")
    return queue + "/" + name


def same(old, raw):
    if old != raw:
        raise ValueError("immutable message conflict")


def sync_dir(directory):
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class LocalFiles:
    def __init__(self, root):
        self.root = Path(root)

    def list(self, queue):
        entry(queue, "check.json")
        return sorted(p.name for p in (self.root/queue).iterdir() if NAME.fullmatch(p.name))

    def read(self, queue, name):
        with (self.root / entry(queue,name)).open("rb") as fp:
            return fp.read(4_194_305)

    def publish(self, queue, name, raw):
        path = self.root / entry(queue,name)
        fd, temp = tempfile.mkstemp(prefix=".tmp.", dir=path.parent)
        try:
            with os.fdopen(fd,"wb") as fp:
                fp.write(raw)
                fp.flush()
                if os.name == "posix":
                    os.fchmod(fp.fileno(),0o640)
                os.fsync(fp.fileno())
            try:
                os.link(temp,path)
            except FileExistsError:
                same(self.read(queue,name),raw)
            sync_dir(path.parent)
        finally:
            os.unlink(temp)

    def archive(self, queue, name, raw):
        same(self.read(queue,name),raw)
        self.publish(queue+"_archive",name,raw)
        (self.root / entry(queue,name)).unlink()
        sync_dir(self.root/queue)

    def quarantine(self,queue,name):
        destination=self.root/"quarantine"/(queue+"_"+uuid4().hex+"_"+name)
        os.rename(self.root/entry(queue,name),destination)
        sync_dir(destination.parent)
        sync_dir(self.root/queue)


class SftpFiles:
    """Windows client. Deployment pins host keys in a dedicated known_hosts file."""
    def __init__(self, host, port, user, private_key, known_hosts, root="."):
        import paramiko
        self.client = paramiko.SSHClient()
        self.client.load_host_keys(known_hosts)
        self.client.set_missing_host_key_policy(paramiko.RejectPolicy())
        self.client.connect(host,port=port,username=user,key_filename=private_key,
                            allow_agent=False,look_for_keys=False,timeout=8,banner_timeout=8,auth_timeout=8)
        try:
            self.sftp = self.client.open_sftp()
            self.sftp.get_channel().settimeout(8)
            self.sftp.chdir(root)
        except BaseException:
            self.client.close()
            raise

    def close(self):
        self.client.close()

    def list(self, queue):
        entry(queue,"check.json")
        return sorted(n for n in self.sftp.listdir(queue) if NAME.fullmatch(n))

    def read(self, queue, name):
        with self.sftp.open(entry(queue,name),"rb") as fp:
            return fp.read(4_194_305)

    def publish(self, queue, name, raw):
        if queue not in {"receipts","heartbeat","model_receipts"}:
            raise ValueError("read-only input queue")
        path = entry(queue,name)
        temp = posixpath.join(queue,".tmp."+uuid4().hex)
        try:
            with self.sftp.open(temp,"wx") as fp:
                fp.write(raw)
                fp.flush()
            try:
                self.sftp.rename(temp,path)
            except OSError:
                same(self.read(queue,name),raw)
        finally:
            try:
                self.sftp.remove(temp)
            except FileNotFoundError:
                pass
