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
import time
import traceback
import threading
import xbmc
import xbmcgui
from . import utils
from . import settings
from . import emitters
from . import videolibrary
from .utils import escape_param, log
from itertools import repeat
from watchdog.events import FileSystemEventHandler
from watchdog.utils.compat import Event
from .emitters import MultiEmitterObserver

class XBMCIF(threading.Thread):
    """Wrapper around the builtins to make sure no two commands are executed at
    the same time (xbmc will cancel previous if not finished)
    """

    def __init__(self):
        threading.Thread.__init__(self)
        self._stop_event = Event()
        self._cmd_queue = utils.OrderedSetQueue()

    def stop(self):
        self._stop_event.set()
        self._cmd_queue.put("stop")  # unblock wait

    def queue_scan(self, library, path=None):
        path = escape_param(path) if path else ""
        cmd = "UpdateLibrary(%s,%s,%s)" % (library, path,
                                           settings.SHOW_PROGRESS_DIALOG)
        self._cmd_queue.put(cmd)

    def queue_clean(self, library):
        self._cmd_queue.put("CleanLibrary(%s,%s)"
                            % (library, settings.SHOW_PROGRESS_DIALOG))

    def queue_remove(self, library, path=None):
        if settings.REMOVAL_ENABLED:
            if settings.PER_FILE_REMOVE and path and library == 'video':
                videolibrary.remove_video(path)
            else:
                self._cmd_queue.put("CleanLibrary(%s,%s)"
                                    % (library, settings.SHOW_PROGRESS_DIALOG))

    @staticmethod
    def _library_busy():
        return xbmc.getCondVisibility('Library.IsScanning')

    def run(self):
        player = xbmc.Player()
        while True:
            self._cmd_queue.wait()
            if self._stop_event.wait(settings.SCAN_DELAY):
                return
            # Wait while something plays, and while Kodi is scanning or
            # cleaning a library: UpdateLibrary/CleanLibrary STOP a running
            # scan instead of starting a new one (Kodi LibraryBuiltins), so
            # sending a command now would cancel that scan and scan nothing.
            # Done before get_nowait() so duplicates queued meanwhile are
            # still merged.
            waited = 0
            logged_at = None
            while player.isPlaying() or self._library_busy():
                if self._library_busy() and (logged_at is None or waited - logged_at >= 600):
                    log("[xbmcif] library scan in progress, waiting for it to end",
                        xbmc.LOGINFO)
                    logged_at = waited
                if self._stop_event.wait(1):
                    return
                waited += 1
            if self._stop_event.is_set():
                return

            # Remove item right before it's executed so that any duplicates of
            # this commands gets flushed from the queue.
            cmd = self._cmd_queue.get_nowait()
            log("[xbmcif] executing builtin: '%s'" % cmd)
            xbmc.executebuiltin(cmd)

            # wait for scan to start. we need a timeout or else we a screwed
            # if we missed it.
            # TODO: replace this crap with Monitor callbacks in Helix
            log("[xbmcif] waiting for scan/clean start..")
            timeout = 3000
            while not xbmc.getCondVisibility('Library.IsScanning') \
                    and not self._stop_event.is_set():
                xbmc.sleep(100)
                timeout -= 100
                if timeout <= 0:
                    log("[xbmcif] wait for scan/clean timed out.")
                    break
            log("[xbmcif] scan/clean started.")
            log("[xbmcif] waiting for scan/clean end..")

            # wait for scan to end
            while xbmc.getCondVisibility('Library.IsScanning') \
                    and not self._stop_event.is_set():
                xbmc.sleep(100)
            log("[xbmcif] scan/clean ended.")


class EventHandler(FileSystemEventHandler):
    """
    Handles raw incoming events for single root path and library,
    and queues scan/clean commands to the xbmcif singleton.
    """

    def __init__(self, library, path, xbmcif):
        FileSystemEventHandler.__init__(self)
        self.library = library
        self.path = path
        self.xbmcif = xbmcif
        self.supported_media = '|' + xbmc.getSupportedMedia(library) + '|'

    def on_created(self, event):
        if not event.is_directory and not self._can_skip(event, event.src_path):
            # TODO: remove this hack when fixed in xbmc
            if settings.FORCE_GLOBAL_SCAN and self.library == 'video':
                self.xbmcif.queue_scan(self.library)
            else:
                self.xbmcif.queue_scan(self.library, self.path)

    def on_deleted(self, event):
        if not event.is_directory and not self._can_skip(event, event.src_path):
            self.xbmcif.queue_remove(self.library, event.src_path)

    def on_moved(self, event):
        self.on_deleted(event)
        if not self._can_skip(event, event.dest_path):
            # TODO: remove this hack when fixed in xbmc
            if settings.FORCE_GLOBAL_SCAN and self.library == 'video':
                self.xbmcif.queue_scan(self.library)
            else:
                self.xbmcif.queue_scan(self.library, self.path)

    def on_any_event(self, event):
        log("[event] <%s> <%r>" % (event.event_type, event.src_path))

    def _is_hidden(self, path):
        sep = '/' if utils.is_url(self.path) else os.sep
        relpath = path[len(self.path):] if path.startswith(self.path) else path
        for part in relpath.split(sep):
            if part.startswith('.') or part.startswith('_UNPACK'):
                return True
        return False

    def _can_skip(self, event, path):
        if not path:
            return False
        if self._is_hidden(path):
            log("[event] skipping <%s> <%r>" % (event.event_type, path))
            return True
        if not event.is_directory:
            _, ext = os.path.splitext(path)
            ext = ext.lower()
            if self.supported_media.find('|%s|' % ext) == -1:
                log("[event] skipping <%s> <%r>" % (event.event_type, path))
                return True
        return False


class WatchedSource(object):
    """A library source and its current watch (None when not watched)."""

    def __init__(self, libtype, path, event_handler):
        self.libtype = libtype
        self.path = path
        self.event_handler = event_handler
        self.watch = None
        self.reported_down = False
        self.reported_failure = False


class WatchGuard(threading.Thread):
    """Restarts the watch of a source whose emitter stopped, once its path
    answers again, and queues a scan of that source to catch files added in
    the meantime.

    On Windows, when a network share goes away (NAS reboot, session lost after
    sleep), ReadDirectoryChangesW fails with error 64; watchdog 0.10.2 takes
    this for a deleted root and stops the emitter silently, so the source is
    never watched again. Pollers also end silently on errors. Sources missing
    at startup are picked up the same way.

    While every watch runs, a pass only checks emitter threads: no filesystem
    access. Paths are probed only for sources that are down, once per drive
    per pass. Runs in its own thread so a slow network probe can never delay
    the add-on shutdown.
    """

    INTERVAL = 30

    def __init__(self, observer, sources, xbmcif, monitor):
        threading.Thread.__init__(self, name="WatchGuard")
        self.daemon = True
        self._observer = observer
        self._sources = sources
        self._xbmcif = xbmcif
        self._monitor = monitor
        self._stop_event = Event()

    def stop(self):
        self._stop_event.set()

    def _stopping(self):
        return self._stop_event.is_set() or self._monitor.abortRequested()

    def run(self):
        while not self._stopping():
            if self._monitor.waitForAbort(self.INTERVAL) or self._stopping():
                return
            try:
                self._check()
            except Exception:
                log("[guard] unexpected error: %s" % traceback.format_exc(), xbmc.LOGERROR)

    def _is_running(self, source):
        if source.watch is None:
            return False
        with self._observer._lock:
            emitter = self._observer._emitter_for_watch.get(source.watch)
        return emitter is not None and emitter.is_alive()

    def _check(self):
        drives = {}
        for source in self._sources:
            if self._stopping():
                return
            if self._is_running(source):
                continue
            if not source.reported_down:
                log("[guard] watch of <%s> is down, will restart it when it answers"
                    % source.path, xbmc.LOGINFO)
                source.reported_down = True
            root = _drive_root(source.path)
            if root not in drives:
                drives[root] = _answers(root)
            if drives[root] and _answers(source.path):
                self._restart(source)

    def _restart(self, source):
        with self._observer._lock:
            if source.watch is not None and \
                    self._observer._emitter_for_watch.get(source.watch) is not None:
                try:
                    self._observer.unschedule(source.watch)
                except Exception:
                    log("[guard] failed to unschedule <%s>: %s"
                        % (source.path, traceback.format_exc()), xbmc.LOGWARNING)
            source.watch = None
        # Outside the lock: schedule() opens the directory, which can block on
        # a network share, and registers the emitter only if the observer is
        # not stopping.
        if self._stopping():
            return
        try:
            emitter_cls = emitters.select_emitter(source.path)
            source.watch = self._observer.schedule(
                source.event_handler, path=source.path, emitter_cls=emitter_cls)
        except Exception as e:
            # Logged once: the guard retries every pass.
            level = xbmc.LOGDEBUG if source.reported_failure else xbmc.LOGWARNING
            log("[guard] failed to restart watch of <%s>: %s" % (source.path, e), level)
            source.reported_failure = True
            return
        if source.watch is None:
            return  # observer stopping
        log("[guard] watch of <%s> restarted using %s" % (source.path, emitter_cls),
            xbmc.LOGINFO)
        source.reported_down = False
        source.reported_failure = False
        if settings.FORCE_GLOBAL_SCAN and source.libtype == 'video':
            self._xbmcif.queue_scan(source.libtype)
        else:
            self._xbmcif.queue_scan(source.libtype, source.path)


def _drive_root(path):
    drive = os.path.splitdrive(path)[0]
    return drive + os.sep if drive else path


def _answers(path):
    """True if the directory exists and can be listed (a dead network share
    fails to list)."""
    try:
        if not os.path.isdir(path):
            return False
        os.listdir(path)
        return True
    except Exception:
        return False


def main():
    monitor = xbmc.Monitor()
    progress = xbmcgui.DialogProgressBG()
    try:
        progress.create("Watchdog starting. Please wait...")
    except:
        progress = None

    if settings.STARTUP_DELAY > 0:
        log("waiting for user delay of %d seconds" % settings.STARTUP_DELAY)
        msg = "Delaying startup by %d seconds."
        if progress:
            progress.update(0, message=msg % settings.STARTUP_DELAY)
        start = time.time()
        while time.time() - start < settings.STARTUP_DELAY:
            xbmc.sleep(100)
            if monitor.abortRequested():
                if progress:
                    progress.close()
                return

    sources = []
    video_sources = settings.VIDEO_SOURCES
    sources.extend(list(zip(repeat('video'), video_sources)))
    log("video sources %s" % video_sources)

    music_sources = settings.MUSIC_SOURCES
    sources.extend(list(zip(repeat('music'), music_sources)))
    log("music sources %s" % music_sources)

    xbmcif = XBMCIF()
    if settings.CLEAN_ON_START:
        if video_sources:
            xbmcif.queue_clean('video')
        if music_sources:
            xbmcif.queue_clean('music')

    if settings.SCAN_ON_START:
        if video_sources:
            xbmcif.queue_scan('video')
        if music_sources:
            xbmcif.queue_scan('video')

    observer = MultiEmitterObserver()
    observer.start()  # start so emitters are started on schedule

    watched = []
    for i, (libtype, path) in enumerate(sources):
        if progress:
            progress.update(int((i+1)/len(sources)*100), message="Setting up %s" % path)
        eh = EventHandler(libtype, path, xbmcif)
        source = WatchedSource(libtype, path, eh)
        if not utils.is_url(path):
            # URL sources (VFS) are not restarted by the guard.
            watched.append(source)
        try:
            emitter_cls = emitters.select_emitter(path)
        except IOError:
            log("not watching <%s>. does not exist" % path)
            continue
        finally:
            if monitor.abortRequested():
                break

        try:
            source.watch = observer.schedule(eh, path=path, emitter_cls=emitter_cls)
            if source.watch is None:
                break  # observer stopping
            log("watching <%s> using %s" % (path, emitter_cls))
        except Exception:
            traceback.print_exc()
            log("failed to watch <%s>" % path)
        finally:
            if monitor.abortRequested():
                break

    xbmcif.start()
    guard = WatchGuard(observer, watched, xbmcif, monitor)
    guard.start()
    if progress:
        progress.close()
    log("initialization done")

    if settings.SHOW_STATUS_DIALOG:
        watching = ["Watching '%s'" % path for _, path in sources
                    if path in observer.paths]
        not_watching = ["Not watching '%s'" % path for _, path in sources
                        if path not in observer.paths]
        dialog = xbmcgui.Dialog()
        try:
            dialog.select('Watchdog status', watching + not_watching)
        except:
            dialog = None

    monitor.waitForAbort()

    log("stopping..")
    guard.stop()
    observer.stop()
    xbmcif.stop()
    observer.join()
    xbmcif.join()
    # The guard returns as soon as abort is requested, except during a slow
    # network probe: bounded wait, it is a daemon thread anyway.
    guard.join(2)

if __name__ == "__main__":
    main()
