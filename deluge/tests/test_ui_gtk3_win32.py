#
# This file is part of Deluge and is licensed under GNU General Public License 3.0, or later, with
# the additional special exception to link portions of this program with the OpenSSL library.
# See LICENSE for more details.
#

import ctypes
import time
from ctypes import wintypes
from unittest import mock

import pytest
from twisted.internet import defer

import deluge.component as component
from deluge.common import windows_check
from deluge.conftest import BaseTestCase

pytestmark = pytest.mark.skipif(not windows_check(), reason='Windows only')

if windows_check():
    import win32api
    import win32con
    import win32gui

    from deluge.ui.gtk3 import win32

    user32 = ctypes.WinDLL('user32')
    user32.ShutdownBlockReasonQuery.argtypes = (
        wintypes.HWND,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    )
    user32.ShutdownBlockReasonQuery.restype = wintypes.BOOL

ENDSESSION_LOGOFF = 0x80000000


def get_block_reason(hwnd):
    """Returns the window's shutdown block reason, or None if not blocking shutdown."""
    size = wintypes.DWORD(256)
    reason = ctypes.create_unicode_buffer(size.value)
    if not user32.ShutdownBlockReasonQuery(hwnd, reason, ctypes.byref(size)):
        return None
    return reason.value


def get_wndproc(hwnd):
    # Unlike win32gui.GetWindowLong, this returns the full pointer on 64-bit Windows.
    return win32api.GetWindowLong(hwnd, win32con.GWL_WNDPROC)


def query_end_session(hwnd):
    return win32gui.SendMessage(hwnd, win32con.WM_QUERYENDSESSION, 0, ENDSESSION_LOGOFF)


def end_session(hwnd, ending):
    return win32gui.SendMessage(
        hwnd, win32con.WM_ENDSESSION, int(ending), ENDSESSION_LOGOFF
    )


@pytest.fixture
def hwnd():
    """A hidden top-level window of the built-in STATIC class."""
    hwnd = win32gui.CreateWindow(
        'STATIC', 'Deluge', win32con.WS_OVERLAPPEDWINDOW, 0, 0, 100, 100, 0, 0, 0, None
    )
    yield hwnd
    win32gui.DestroyWindow(hwnd)


@pytest.fixture
def on_session_end():
    """Mock closing Deluge, the test fires the returned Deferred."""
    return mock.Mock(return_value=defer.Deferred())


@pytest.fixture
def handler(hwnd, on_session_end):
    handler = win32.Win32SessionEnd(hwnd, on_session_end)
    yield handler
    handler.shutdown()


class TestWin32SessionEnd(BaseTestCase):
    def test_unhandled_message_passthrough(self, hwnd, handler):
        win32gui.SendMessage(hwnd, win32con.WM_SETTEXT, 0, 'Deluge Passthrough')
        assert win32gui.GetWindowText(hwnd) == 'Deluge Passthrough'

    def test_query_end_session(self, hwnd, handler, on_session_end):
        assert query_end_session(hwnd) == 1
        assert get_block_reason(hwnd) == _('Shutting down Deluge...')
        on_session_end.assert_not_called()

    def test_query_end_session_repeated(self, hwnd, handler):
        assert query_end_session(hwnd) == 1
        assert query_end_session(hwnd) == 1
        assert end_session(hwnd, False) == 0
        assert get_block_reason(hwnd) is None

    def test_end_session_cancelled(self, hwnd, handler, on_session_end):
        query_end_session(hwnd)
        assert end_session(hwnd, False) == 0
        assert get_block_reason(hwnd) is None
        on_session_end.assert_not_called()

    def test_end_session_waits_for_close(
        self, hwnd, handler, on_session_end, monkeypatch
    ):
        block_reasons = []

        def iterate_main_loop(timeout):
            block_reasons.append(get_block_reason(hwnd))
            if len(block_reasons) == 3:
                on_session_end.return_value.callback(None)

        monkeypatch.setattr(win32, 'iterate_main_loop', iterate_main_loop)

        query_end_session(hwnd)
        assert end_session(hwnd, True) == 0
        on_session_end.assert_called_once_with()
        # Shutdown stayed blocked while waiting for Deluge to close.
        assert block_reasons == [_('Shutting down Deluge...')] * 3
        assert get_block_reason(hwnd) is None

    def test_end_session_timeout(self, hwnd, handler, on_session_end, monkeypatch):
        monkeypatch.setattr(win32, 'SESSION_END_TIMEOUT', 0.1)
        monkeypatch.setattr(
            win32, 'iterate_main_loop', lambda timeout: time.sleep(0.01)
        )

        query_end_session(hwnd)
        start = time.monotonic()
        assert end_session(hwnd, True) == 0
        assert 0.1 <= time.monotonic() - start < 2
        on_session_end.assert_called_once_with()
        assert get_block_reason(hwnd) is None

    def test_end_session_error_after_timeout(
        self, hwnd, handler, on_session_end, monkeypatch
    ):
        monkeypatch.setattr(win32, 'SESSION_END_TIMEOUT', 0)
        log = mock.Mock()
        monkeypatch.setattr(win32, 'log', log)

        query_end_session(hwnd)
        assert end_session(hwnd, True) == 0
        log.warning.assert_called_once()
        # Closing fails after the session end stopped waiting.
        on_session_end.return_value.errback(RuntimeError('close failed'))
        log.error.assert_called_once()

    def test_end_session_shutdown_keeps_block(self, hwnd, handler, on_session_end):
        """Closing Deluge shuts down all components, including the handler."""
        block_reasons = []

        def close():
            handler.shutdown()
            block_reasons.append(get_block_reason(hwnd))

        on_session_end.side_effect = close

        query_end_session(hwnd)
        assert end_session(hwnd, True) == 0
        on_session_end.assert_called_once_with()
        assert block_reasons == [_('Shutting down Deluge...')]
        assert get_block_reason(hwnd) is None

    @pytest.mark.parametrize('error', ['raise', 'errback'])
    def test_end_session_close_error(
        self, hwnd, handler, on_session_end, monkeypatch, error
    ):
        if error == 'raise':
            on_session_end.side_effect = RuntimeError('close failed')
        else:
            on_session_end.return_value = defer.fail(RuntimeError('close failed'))
        iterate_main_loop = mock.Mock()
        monkeypatch.setattr(win32, 'iterate_main_loop', iterate_main_loop)

        query_end_session(hwnd)
        assert end_session(hwnd, True) == 0
        iterate_main_loop.assert_not_called()
        assert get_block_reason(hwnd) is None

    def test_shutdown_unhooks(self, hwnd, on_session_end):
        wndproc = get_wndproc(hwnd)
        handler = win32.Win32SessionEnd(hwnd, on_session_end)
        assert get_wndproc(hwnd) != wndproc
        query_end_session(hwnd)

        handler.shutdown()
        assert get_wndproc(hwnd) == wndproc
        assert get_block_reason(hwnd) is None
        # DefWindowProc handles the session end messages again.
        assert query_end_session(hwnd) == 1
        assert get_block_reason(hwnd) is None
        end_session(hwnd, True)
        on_session_end.assert_not_called()

    def test_hook_error_not_registered(self, hwnd, on_session_end, monkeypatch):
        def set_window_long(*args):
            raise win32api.error(1400, 'SetWindowLong', 'Invalid window handle.')

        monkeypatch.setattr(win32.win32gui, 'SetWindowLong', set_window_long)
        with pytest.raises(win32api.error):
            win32.Win32SessionEnd(hwnd, on_session_end)
        # Nothing left to shut down when closing Deluge.
        with pytest.raises(KeyError):
            component.get('Win32SessionEnd')


def test_get_window_handle_gdk_not_loaded(monkeypatch):
    monkeypatch.setattr(
        win32.win32process,
        'EnumProcessModules',
        lambda process: [win32api.GetModuleHandle(None)],
    )
    with pytest.raises(RuntimeError, match='gdk_win32_window_get_handle'):
        win32.get_window_handle(mock.Mock())
