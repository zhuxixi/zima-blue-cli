"""Unit tests for canonical PID liveness checks used by daemon commands."""

from unittest.mock import MagicMock, patch

from zima.commands import daemon as daemon_cmd
from zima.execution.history import _is_pid_alive


class TestDaemonUsesCanonicalPidCheck:
    """Ensure daemon command reuses history._is_pid_alive with no duplicate helper."""

    def test_daemon_imports_history_is_pid_alive(self):
        assert daemon_cmd._is_pid_alive is _is_pid_alive
        assert not hasattr(daemon_cmd, "_is_process_alive")


class TestIsPidAliveWindows:
    """Test canonical _is_pid_alive on Windows (including STILL_ACTIVE check)."""

    @patch("sys.platform", "win32")
    def test_alive_process_still_active(self):
        """Returns True when OpenProcess succeeds and exit code is STILL_ACTIVE (259)."""
        fake_ulong = MagicMock()
        fake_ulong.value = 259

        mock_ctypes = MagicMock()
        mock_handle = MagicMock()
        mock_ctypes.c_ulong.return_value = fake_ulong
        mock_ctypes.windll.kernel32.OpenProcess.return_value = mock_handle

        with patch.dict("sys.modules", {"ctypes": mock_ctypes}):
            assert _is_pid_alive(1234) is True
            mock_ctypes.windll.kernel32.OpenProcess.assert_called_once_with(0x1000, False, 1234)
            mock_ctypes.windll.kernel32.GetExitCodeProcess.assert_called_once()
            mock_ctypes.windll.kernel32.CloseHandle.assert_called_once_with(mock_handle)

    @patch("sys.platform", "win32")
    def test_exited_process_with_open_handle_returns_false(self):
        """Returns False when handle opens but exit code is not STILL_ACTIVE (259)."""
        fake_ulong = MagicMock()
        fake_ulong.value = 0  # exited cleanly, handle still held by parent/debugger

        mock_ctypes = MagicMock()
        mock_handle = MagicMock()
        mock_ctypes.c_ulong.return_value = fake_ulong
        mock_ctypes.windll.kernel32.OpenProcess.return_value = mock_handle

        with patch.dict("sys.modules", {"ctypes": mock_ctypes}):
            assert _is_pid_alive(1234) is False
            mock_ctypes.windll.kernel32.CloseHandle.assert_called_once_with(mock_handle)

    @patch("sys.platform", "win32")
    def test_dead_process_none_handle(self):
        """Returns False when OpenProcess returns None."""
        mock_ctypes = MagicMock()
        mock_ctypes.windll.kernel32.OpenProcess.return_value = None

        with patch.dict("sys.modules", {"ctypes": mock_ctypes}):
            assert _is_pid_alive(1234) is False
            mock_ctypes.windll.kernel32.CloseHandle.assert_not_called()

    @patch("sys.platform", "win32")
    def test_zero_handle(self):
        """Returns False when OpenProcess returns 0."""
        mock_ctypes = MagicMock()
        mock_ctypes.windll.kernel32.OpenProcess.return_value = 0

        with patch.dict("sys.modules", {"ctypes": mock_ctypes}):
            assert _is_pid_alive(1234) is False
            mock_ctypes.windll.kernel32.CloseHandle.assert_not_called()


class TestIsPidAliveUnix:
    """Test canonical _is_pid_alive on Unix."""

    def test_none_pid_returns_false(self):
        assert _is_pid_alive(None) is False

    @patch("sys.platform", "linux")
    def test_alive_process(self):
        """Returns True when os.kill(pid, 0) succeeds."""
        with patch("zima.execution.history.os.kill") as mock_kill:
            assert _is_pid_alive(1234) is True
            mock_kill.assert_called_once_with(1234, 0)

    @patch("sys.platform", "linux")
    def test_dead_process(self):
        """Returns False when os.kill raises ProcessLookupError."""
        with patch("zima.execution.history.os.kill", side_effect=ProcessLookupError) as mock_kill:
            assert _is_pid_alive(1234) is False
            mock_kill.assert_called_once_with(1234, 0)

    @patch("sys.platform", "linux")
    def test_permission_denied_returns_alive(self):
        """Returns True when os.kill raises PermissionError (process exists)."""
        with patch("zima.execution.history.os.kill", side_effect=PermissionError) as mock_kill:
            assert _is_pid_alive(1234) is True
            mock_kill.assert_called_once_with(1234, 0)
