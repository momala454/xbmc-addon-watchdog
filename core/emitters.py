# -*- coding: utf-8 -*-
#
# Copyright (C) 2014 Thomas Amland
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.



import os
import threading
from watchdog.observers.api import BaseObserver
from watchdog.observers.api import ObservedWatch
from .polling_local import LocalPoller
from .polling_xbmc import VFSPoller
from .utils import is_url


try:
    from watchdog.observers.inotify import InotifyEmitter as NativeEmitter
except:
    try:
        from watchdog.observers.kqueue import KqueueEmitter as NativeEmitter
    except:
        try:
            from watchdog.observers.read_directory_changes import WindowsApiEmitter as NativeEmitter
        except:
            NativeEmitter = LocalPoller

try:
    from watchdog.observers.read_directory_changes import WindowsApiEmitter
    from watchdog.observers.winapi import close_directory_handle
except Exception:
    WindowsApiEmitter = None


if WindowsApiEmitter is not None and NativeEmitter is WindowsApiEmitter:
    class SafeWindowsApiEmitter(WindowsApiEmitter):
        """WindowsApiEmitter that closes its directory handle only once.

        BaseThread.stop() calls on_thread_stop() every time it is called, and
        WindowsApiEmitter.on_thread_stop() closes self._handle without clearing
        it. The emitter stops itself when ReadDirectoryChangesW fails (for
        example error 64 when a network share goes away), so stopping it again
        later (unschedule, observer shutdown) would close the same handle value
        twice, and the second close could hit an unrelated handle that reused
        the value. self._handle is left untouched: the emitter thread may still
        be reading it.
        """

        def __init__(self, *args, **kwargs):
            WindowsApiEmitter.__init__(self, *args, **kwargs)
            self._close_lock = threading.Lock()
            self._closed = False

        def on_thread_stop(self):
            with self._close_lock:
                if self._closed or not self._handle:
                    return
                self._closed = True
            close_directory_handle(self._handle)

    NativeEmitter = SafeWindowsApiEmitter


class MultiEmitterObserver(BaseObserver):
    def __init__(self):
        BaseObserver.__init__(self, None)

    @property
    def paths(self):
        return [w.path for w in self._watches]

    def schedule(self, event_handler, path, emitter_cls=None):
        """Starts an emitter for path and returns its watch, or None if the
        observer stopped in the meantime."""
        watch = ObservedWatch(path, True)
        emitter = emitter_cls(self.event_queue, watch, self.timeout)
        # Started outside the lock: opening a directory on a network share can
        # block for seconds, and the lock is also needed to dispatch events and
        # to stop the observer.
        if self.is_alive():
            emitter.start()
        with self._lock:
            if not self.should_keep_running():
                # stop() sets the stop flag before it takes the lock to stop
                # the emitters it knows: this one would be left running.
                emitter.stop()
                return None
            self._add_handler_for_watch(event_handler, watch)
            self._add_emitter(emitter)
            self._watches.add(watch)
            return watch


def select_emitter(path):
    import xbmcvfs
    from . import settings
    from .utils import log

    if is_url(path) and xbmcvfs.exists(path):
        return VFSPoller

    if os.path.exists(path):
        if settings.POLLING:
            return LocalPoller
        if _is_remote_filesystem(path):
            log("select_observer: path <%s> identified as remote filesystem" % path)
            return LocalPoller
        return NativeEmitter

    raise IOError("No such directory: '%s'" % path)


def _is_remote_filesystem(path):
    from .utils import log
    from watchdog.utils import platform
    if not platform.is_linux():
        return False

    remote_fs_types = ['cifs', 'smbfs', 'nfs', 'nfs4']
    escaped_path = path.rstrip('/').replace(' ', '\\040')
    try:
        with open('/proc/mounts', 'r') as f:
            for line in f:
                _, mount_point, fstype = line.split()[:3]
                if mount_point == escaped_path:
                    log("[fstype] type is \"%s\" '%s' " % (fstype, path))
                    return fstype in remote_fs_types
        log("[fstype] path not in /proc/mounts '%s' " % escaped_path)
        return False

    except (IOError, ValueError) as e:
        log("[fstype] failed to read /proc/mounts. %s, %s" % (type(e), e))
        return False