#
# This file is part of Deluge and is licensed under GNU General Public License 3.0, or later, with
# the additional special exception to link portions of this program with the OpenSSL library.
# See LICENSE for more details.
#
"""Shut down Deluge cleanly when the Windows session ends (logoff, shutdown or restart)."""

import ctypes
import logging
import time
from ctypes import wintypes

import win32api
import win32con
import win32gui
import win32process
from twisted.internet import defer

import deluge.component as component
from deluge.common import windows_check

log = logging.getLogger(__name__)

# Maximum seconds to wait for Deluge to shut down before letting the session end. The
# shutdown block reason makes Windows treat Deluge like an app with a visible window, also
# when minimized to the system tray: the reason is shown after 5 seconds and the user can
# wait or shut down anyway, while a forced shutdown terminates Deluge after 30 seconds.
SESSION_END_TIMEOUT = 30

# Guarded so the module can be imported on other platforms, e.g. by the docs build.
if windows_check():
    # Private user32 instance, so setting argtypes does not affect ctypes.windll users.
    _user32 = ctypes.WinDLL('user32')
    _user32.ShutdownBlockReasonCreate.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
    _user32.ShutdownBlockReasonCreate.restype = wintypes.BOOL
    _user32.ShutdownBlockReasonDestroy.argtypes = (wintypes.HWND,)
    _user32.ShutdownBlockReasonDestroy.restype = wintypes.BOOL


def get_window_handle(gdk_window):
    """Get the native window handle of a GDK window.

    Args:
        gdk_window (Gdk.Window): A realized GDK window.

    Returns:
        int: The window handle (HWND).

    Raises:
        RuntimeError: If the GDK Win32 backend library is not loaded or the window is not
            a native Win32 window.
    """
    # The GDK library name differs between builds (e.g. gvsbuild and MSYS2), so search the
    # loaded modules for the exported function instead.
    process = win32api.GetCurrentProcess()
    for module in win32process.EnumProcessModules(process):
        try:
            address = win32api.GetProcAddress(module, 'gdk_win32_window_get_handle')
        except win32api.error:
            continue
        break
    else:
        raise RuntimeError('Unable to find gdk_win32_window_get_handle in GDK library')

    gdk_win32_window_get_handle = ctypes.CFUNCTYPE(wintypes.HWND, ctypes.c_void_p)(
        address
    )
    capsule_get_pointer = ctypes.PYFUNCTYPE(
        ctypes.c_void_p, ctypes.py_object, ctypes.c_char_p
    )(('PyCapsule_GetPointer', ctypes.pythonapi))
    hwnd = gdk_win32_window_get_handle(
        capsule_get_pointer(gdk_window.__gpointer__, None)
    )
    if not hwnd:
        raise RuntimeError('GDK window is not a native Win32 window')
    return hwnd


def iterate_main_loop(timeout):
    """Run a single iteration of the GLib main loop used by the reactor.

    Args:
        timeout (float): Maximum seconds to wait for an event to dispatch.
    """
    from gi.repository import GLib

    # Wake up the blocking iteration at the timeout if nothing else is dispatched.
    timed_out = []
    source_id = GLib.timeout_add(max(int(timeout * 1000), 1), timed_out.append, True)
    GLib.MainContext.default().iteration(True)
    if not timed_out:
        GLib.source_remove(source_id)


class Win32SessionEnd(component.Component):
    """Handle the WM_QUERYENDSESSION and WM_ENDSESSION Windows messages.

    Windows does not send the console CTRL_LOGOFF_EVENT or CTRL_SHUTDOWN_EVENT to
    processes that load user32.dll, such as GTK apps, so instead subclass the main
    window procedure and close Deluge before the session ends.

    Args:
        hwnd (int): Handle of the application main window.
        on_session_end (callable): Closes the application, may return a Deferred.
    """

    def __init__(self, hwnd, on_session_end):
        self._hwnd = hwnd
        self._on_session_end = on_session_end
        self._shutdown_blocked = False
        self._ending_session = False
        # pywin32 passes the messages not in the map on to the original window procedure.
        self._message_map = {
            win32con.WM_QUERYENDSESSION: self._on_query_end_session,
            win32con.WM_ENDSESSION: self._on_end_session,
        }
        self._prev_wndproc = win32gui.SetWindowLong(
            hwnd, win32con.GWL_WNDPROC, self._message_map
        )
        # Register only once hooked, so a failure leaves no component to shut down.
        component.Component.__init__(self, 'Win32SessionEnd')

    def shutdown(self):
        # Closing Deluge for the session end shuts down this component too, so keep the
        # shutdown block until the WM_ENDSESSION handler has finished waiting.
        if not self._ending_session:
            self._remove_shutdown_block()
        if self._prev_wndproc:
            win32api.SetWindowLong(self._hwnd, win32con.GWL_WNDPROC, self._prev_wndproc)
            self._prev_wndproc = None
        # pywin32 keeps a reference to the message map until the window is destroyed.
        self._message_map.clear()

    def _on_query_end_session(self, hwnd, msg, wparam, lparam):
        """Window procedure for WM_QUERYENDSESSION.

        Args:
            hwnd (int): Handle to the window.
            msg (int): The message identifier.
            wparam (int): Unused.
            lparam (int): The ENDSESSION_* flags.

        Returns:
            int: Always 1 to allow the session to end, shutting down Deluge is deferred
                until WM_ENDSESSION.
        """
        log.debug('Received WM_QUERYENDSESSION (lparam: %#x)', lparam)
        self._create_shutdown_block()
        return 1

    def _on_end_session(self, hwnd, msg, wparam, lparam):
        """Window procedure for WM_ENDSESSION.

        Args:
            hwnd (int): Handle to the window.
            msg (int): The message identifier.
            wparam (int): True if the session is ending, False if it was cancelled.
            lparam (int): The ENDSESSION_* flags.

        Returns:
            int: Always 0 as the message was handled.
        """
        log.debug('Received WM_ENDSESSION (wparam: %s)', wparam)
        if wparam:
            log.info('Windows session is ending, shutting down Deluge')
            self._end_session()
        else:
            log.info('Windows session end cancelled')
        self._remove_shutdown_block()
        return 0

    def _end_session(self):
        """Close Deluge and wait for it to finish.

        Windows can end the session as soon as WM_ENDSESSION returns, so the main loop
        is iterated here until on_session_end completes or times out.
        """
        result = []
        self._ending_session = True
        try:
            d = defer.maybeDeferred(self._on_session_end)
            d.addErrback(
                lambda failure: log.error(
                    'Error shutting down Deluge: %s', failure.getTraceback()
                )
            )
            d.addBoth(result.append)

            deadline = time.monotonic() + SESSION_END_TIMEOUT
            while not result and time.monotonic() < deadline:
                iterate_main_loop(deadline - time.monotonic())
        finally:
            self._ending_session = False

        if not result:
            log.warning('Timed out waiting for Deluge to shut down')

    def _create_shutdown_block(self):
        if self._shutdown_blocked:
            return
        self._shutdown_blocked = bool(
            _user32.ShutdownBlockReasonCreate(self._hwnd, _('Shutting down Deluge...'))
        )
        log.debug('Shutdown block created: %s', self._shutdown_blocked)

    def _remove_shutdown_block(self):
        if not self._shutdown_blocked:
            return
        self._shutdown_blocked = False
        destroyed = _user32.ShutdownBlockReasonDestroy(self._hwnd)
        log.debug('Shutdown block destroyed: %s', bool(destroyed))
