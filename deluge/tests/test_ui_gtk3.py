#
# This file is part of Deluge and is licensed under GNU General Public License 3.0, or later, with
# the additional special exception to link portions of this program with the OpenSSL library.
# See LICENSE for more details.
#

import sys
from unittest import mock

import pytest
from twisted.internet import defer

from deluge.common import windows_check


@pytest.mark.gtkui
class TestGTK3Common:
    @pytest.fixture(autouse=True)
    def mock_gi(self, monkeypatch):
        for mod in (
            'gi',
            'gi.repository',
            'gi.repository.Gdk',
            'gi.repository.GdkPixbuf',
            'gi.repository.GLib',
            'gi.repository.Gtk',
        ):
            monkeypatch.setitem(sys.modules, mod, mock.MagicMock())

    def test_cmp(self):
        from deluge.ui.gtk3.common import cmp

        assert cmp(None, None) == 0
        assert cmp(1, None) == 1
        assert cmp(0, None) == 1
        assert cmp(None, 7) == -1
        assert cmp(None, 'bar') == -1
        assert cmp('foo', None) == 1
        assert cmp('', None) == 1


@pytest.mark.gtkui
class TestGtkUIClose:
    @pytest.fixture
    def gtkui(self, monkeypatch):
        try:
            from deluge.ui.gtk3 import gtkui
        except (ImportError, ValueError):
            pytest.skip('GTKUI dependencies not available')
        monkeypatch.setattr(gtkui, 'client', mock.Mock())
        monkeypatch.setattr(gtkui, 'component', mock.Mock())
        gtkui.component.get.return_value.restart = False
        monkeypatch.setattr(gtkui, 'reactor', mock.Mock())
        return gtkui

    @pytest.fixture
    def ui(self, gtkui):
        """A GtkUI with only the attributes used to close it."""
        ui = object.__new__(gtkui.GtkUI)
        ui.closing = False
        ui._close_lock = defer.DeferredLock()
        ui._in_close_step = False
        ui.config = mock.Mock()
        ui.torrentview = mock.Mock()
        ui.mainwindow = mock.Mock()
        return ui

    def test_close_reentered_in_close_step(self, gtkui, ui):
        """A Windows message dispatched in a close step, e.g. by the system tray."""
        stopped = defer.Deferred()
        reentered = []

        def stop():
            reentered.append(ui.close())
            return stopped

        def shutdown():
            reentered.append(ui.close())
            return defer.succeed(None)

        gtkui.component.stop.side_effect = stop
        gtkui.component.shutdown.side_effect = shutdown

        results = []
        ui.close().addBoth(results.append)
        assert len(reentered) == 1
        assert reentered[0].called
        assert not results

        # Components shut down once an async stop, such as the core's, completes.
        stopped.callback(None)
        assert len(reentered) == 2
        assert reentered[1].called
        assert results == [None]
        assert not ui._in_close_step
        ui.mainwindow.window.destroy.assert_called_once_with()
        gtkui.reactor.callFromThread.assert_called_once_with(gtkui.reactor.stop)

    def test_close_waits_for_running_close(self, gtkui, ui):
        stopped = defer.Deferred()
        gtkui.component.stop.return_value = stopped
        gtkui.component.shutdown.return_value = defer.succeed(None)

        results = []
        ui.close().addBoth(results.append)
        ui.close().addBoth(results.append)
        assert not results

        stopped.callback(None)
        assert results == [None, None]
        gtkui.component.stop.assert_called_once_with()
        gtkui.component.shutdown.assert_called_once_with()

    @pytest.mark.skipif(not windows_check(), reason='Windows only')
    def test_setup_session_end_error(self, gtkui, ui, monkeypatch):
        import win32api

        from deluge.ui.gtk3 import win32

        def get_window_handle(gdk_window):
            raise win32api.error(299, 'EnumProcessModules', 'Partial copy.')

        monkeypatch.setattr(win32, 'get_window_handle', get_window_handle)
        log = mock.Mock()
        monkeypatch.setattr(gtkui, 'log', log)

        ui._setup_session_end()
        ui.mainwindow.window.realize.assert_called_once_with()
        log.warning.assert_called_once()
