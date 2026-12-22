"""Dedicated single-writer thread for the ride SQLite database (log.db)."""

from concurrent.futures import Future, InvalidStateError
from queue import Empty, SimpleQueue
import sqlite3
from threading import RLock, Thread
import time

import numpy as np

from modules.app_logger import app_logger


class LogDBWriter:
    """Serialize log.db writes and periodic commits off the asyncio event loop."""

    _CLOSE_BUSY_RETRY_S = 1.0
    _CLOSE_BUSY_SLEEP_S = 0.02

    def __init__(
        self,
        path,
        commit_interval,
        *,
        on_commit=None,
        perf_window=30,
        connection_factory=sqlite3.connect,
    ):
        self.path = str(path)
        self.commit_interval = float(commit_interval)
        self._on_commit = on_commit
        self._perf_window = max(1, int(perf_window))
        self._connection_factory = connection_factory
        self._commands = SimpleQueue()
        self._lock = RLock()
        self._thread = None
        self._closed = False
        self._close_future = None
        self._fatal_error = None
        self._pending_inserts = 0
        self._init_perf_metrics()

    def _init_perf_metrics(self):
        self._perf_calls = 0
        self._perf_wait_ms = []
        self._perf_exec_ms = []
        self._perf_commit_calls = 0
        self._perf_commit_max_ms = 0.0

    @staticmethod
    def _safe_stat(values, func, *args):
        if not values:
            return float("nan")
        return float(func(values, *args))

    def _record_insert_perf(self, wait_ms, exec_ms):
        self._perf_calls += 1
        self._perf_wait_ms.append(wait_ms)
        self._perf_exec_ms.append(exec_ms)
        if self._perf_calls < self._perf_window:
            return

        wait_avg_ms = self._safe_stat(self._perf_wait_ms, np.mean)
        wait_p95_ms = self._safe_stat(self._perf_wait_ms, np.percentile, 95)
        exec_avg_ms = self._safe_stat(self._perf_exec_ms, np.mean)
        exec_p95_ms = self._safe_stat(self._perf_exec_ms, np.percentile, 95)
        exec_max_ms = max(
            self._safe_stat(self._perf_exec_ms, np.max),
            self._perf_commit_max_ms,
        )
        app_logger.debug(
            "[PERF_LOGGER_SQL] "
            f"win={self._perf_window} "
            f"calls={self._perf_calls} "
            f"wait_avg_ms={wait_avg_ms:.3f} "
            f"wait_p95_ms={wait_p95_ms:.3f} "
            f"exec_avg_ms={exec_avg_ms:.3f} "
            f"exec_p95_ms={exec_p95_ms:.3f} "
            f"exec_max_ms={exec_max_ms:.3f} "
            f"commit_calls={self._perf_commit_calls} "
            f"commit_max_ms={self._perf_commit_max_ms:.3f} "
            f"queue_size={self.pending_size}"
        )
        self._init_perf_metrics()

    def _record_commit_perf(self, commit_ms):
        self._perf_commit_calls += 1
        if commit_ms > self._perf_commit_max_ms:
            self._perf_commit_max_ms = commit_ms

    @property
    def pending_size(self):
        with self._lock:
            return self._pending_inserts

    @property
    def is_alive(self):
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def _closed_error(self):
        if self._fatal_error is not None:
            return self._fatal_error
        return RuntimeError("LogDBWriter is closed")

    def start(self):
        with self._lock:
            if self._closed:
                raise self._closed_error()
            if self._thread is None:
                thread = Thread(target=self._run, name="log-db", daemon=True)
                thread.start()
                self._thread = thread

    def execute(self, sql_text, sql_values):
        with self._lock:
            if self._closed:
                raise self._closed_error()
            if self._thread is None:
                self.start()
            self._pending_inserts += 1
            self._commands.put(("execute", (sql_text, sql_values, time.perf_counter())))

    def execute_fn(self, fn):
        with self._lock:
            if self._closed:
                raise self._closed_error()
            if self._thread is None:
                self.start()
            self._pending_inserts += 1
            self._commands.put(("execute_fn", (fn, time.perf_counter())))

    def _terminal_future(self):
        if self._fatal_error is not None:
            done = Future()
            self._complete_future(done, error=self._fatal_error)
            return done
        if self._close_future is not None:
            return self._close_future
        done = Future()
        self._complete_future(done)
        return done

    def _barrier(self, command):
        with self._lock:
            if self._closed or self._thread is None:
                return self._terminal_future()
            done = Future()
            self._commands.put((command, done))
            return done

    def flush(self):
        return self._barrier("flush")

    def close_connection(self):
        return self._barrier("close_connection")

    def close(self):
        with self._lock:
            if self._closed:
                return self._terminal_future()
            self._closed = True
            done = Future()
            self._close_future = done
            if self._thread is None:
                self._complete_future(done)
                return done
            self._commands.put(("close", done))
        return done

    def join(self, timeout=None):
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            if not thread.is_alive():
                with self._lock:
                    if self._thread is thread:
                        self._thread = None

    @staticmethod
    def _complete_future(future, *, error=None):
        if future is None:
            return
        try:
            if error is None:
                future.set_result(True)
            else:
                future.set_exception(error)
        except InvalidStateError:
            pass

    @staticmethod
    def _is_retryable_busy(exc):
        if not isinstance(exc, sqlite3.OperationalError):
            return False
        code = getattr(exc, "sqlite_errorcode", None)
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return True
        text = str(exc).lower()
        return "locked" in text or "busy" in text

    @staticmethod
    def _safe_rollback(con):
        if con is None:
            return
        try:
            con.rollback()
        except Exception:
            app_logger.exception("Could not rollback log DB")

    @staticmethod
    def _safe_close(cur, con):
        close_error = None
        if cur is not None:
            try:
                cur.close()
            except Exception as exc:
                app_logger.exception("Could not close log DB cursor")
                close_error = exc
        if con is not None:
            try:
                con.close()
            except Exception as exc:
                app_logger.exception("Could not close log DB connection")
                if close_error is None:
                    close_error = exc
        return close_error

    def _notify_commit(self):
        if self._on_commit is None:
            return
        try:
            self._on_commit()
        except Exception:
            app_logger.exception("on_commit callback failed after log DB commit")

    def _commit_if_dirty(self, con, dirty):
        if con is None or not dirty:
            return False
        commit_start = time.perf_counter()
        con.commit()
        self._record_commit_perf((time.perf_counter() - commit_start) * 1000.0)
        # Keep DB commit success independent from diagnostic flush notifications.
        self._notify_commit()
        return True

    def _fail_queued_futures(self, error, current_future=None):
        self._complete_future(current_future, error=error)
        while True:
            try:
                command, payload = self._commands.get_nowait()
            except Empty:
                break
            if command in ("execute", "execute_fn"):
                with self._lock:
                    self._pending_inserts = max(0, self._pending_inserts - 1)
            elif command in ("flush", "close_connection", "close"):
                self._complete_future(payload, error=error)

    def _commit_with_close_retry(self, con, dirty):
        if con is None or not dirty:
            return False
        deadline = time.monotonic() + self._CLOSE_BUSY_RETRY_S
        while True:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            try:
                con.execute(f"PRAGMA busy_timeout = {remaining_ms}")
            except sqlite3.Error:
                pass
            try:
                return self._commit_if_dirty(con, dirty)
            except (sqlite3.Error, OSError) as exc:
                remaining_s = deadline - time.monotonic()
                if self._is_retryable_busy(exc) and remaining_s > 0:
                    time.sleep(min(self._CLOSE_BUSY_SLEEP_S, remaining_s))
                    continue
                raise

    @staticmethod
    def _execute_atomic(cur, fn):
        # Keep preceding inserts and leave commit timing to the writer.
        if not cur.connection.in_transaction:
            cur.execute("BEGIN")
        cur.execute("SAVEPOINT log_operation")
        try:
            fn(cur)
        except BaseException:
            cur.execute("ROLLBACK TO log_operation")
            raise
        finally:
            cur.execute("RELEASE log_operation")

    def _run(self):
        con = None
        cur = None
        dirty = False
        deadline = None
        # Latched until DB rotation (close_connection) so background STOP/LAP flushes
        # cannot silently consume a confirmed data-loss error before save or quit.
        latched_error = None
        current_future = None
        fatal_error = None
        try:
            while True:
                current_future = None
                timeout = (
                    None if deadline is None else max(0.0, deadline - time.monotonic())
                )
                try:
                    if timeout == 0.0:
                        raise Empty
                    command, payload = self._commands.get(timeout=timeout)
                except Empty:
                    try:
                        self._commit_if_dirty(con, dirty)
                        dirty = False
                        deadline = None
                    except (sqlite3.Error, OSError) as exc:
                        app_logger.exception("Could not commit log DB on timer")
                        if self._is_retryable_busy(exc):
                            deadline = time.monotonic() + self.commit_interval
                        else:
                            if latched_error is None:
                                latched_error = exc
                            self._safe_rollback(con)
                            dirty = False
                            deadline = None
                    continue

                if command in ("execute", "execute_fn"):
                    with self._lock:
                        self._pending_inserts = max(0, self._pending_inserts - 1)
                    if command == "execute":
                        sql_text, sql_values, enqueued_at = payload
                    else:
                        fn, enqueued_at = payload
                    exec_start = time.perf_counter()
                    wait_ms = (exec_start - enqueued_at) * 1000.0
                    try:
                        if con is None:
                            con = self._connection_factory(self.path)
                            cur = con.cursor()
                        if command == "execute":
                            cur.execute(sql_text, sql_values)
                        else:
                            self._execute_atomic(cur, fn)
                        dirty = True
                        now = time.monotonic()
                        if deadline is None:
                            deadline = now + self.commit_interval
                        elif now >= deadline:
                            try:
                                self._commit_if_dirty(con, dirty)
                                dirty = False
                                deadline = None
                            except (sqlite3.Error, OSError) as exc:
                                app_logger.exception("Could not commit log DB")
                                if self._is_retryable_busy(exc):
                                    deadline = now + self.commit_interval
                                else:
                                    if latched_error is None:
                                        latched_error = exc
                                    self._safe_rollback(con)
                                    dirty = False
                                    deadline = None
                    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
                        # Do not roll back earlier valid rows in the open transaction.
                        app_logger.exception("Could not write log DB row")
                        if latched_error is None:
                            latched_error = exc
                    finally:
                        exec_ms = (time.perf_counter() - exec_start) * 1000.0
                        self._record_insert_perf(wait_ms, exec_ms)
                    continue

                if command in ("flush", "close_connection"):
                    current_future = payload
                    closing_connection = command == "close_connection"
                    commit_error = None
                    retry_busy = False
                    try:
                        self._commit_if_dirty(con, dirty)
                        dirty = False
                        deadline = None
                    except (sqlite3.Error, OSError) as exc:
                        app_logger.exception(
                            "Could not flush log DB%s",
                            " before closing connection" if closing_connection else "",
                        )
                        commit_error = exc
                        retry_busy = self._is_retryable_busy(exc)
                        if retry_busy:
                            # Keep the transaction and connection open for retry.
                            deadline = time.monotonic() + self.commit_interval
                        else:
                            if latched_error is None:
                                latched_error = exc
                            self._safe_rollback(con)
                            dirty = False
                            deadline = None
                    if closing_connection and not retry_busy:
                        close_error = self._safe_close(cur, con)
                        cur = con = None
                        error = commit_error or latched_error or close_error
                    else:
                        error = (
                            commit_error if commit_error is not None else latched_error
                        )
                    self._complete_future(current_future, error=error)
                    current_future = None
                    continue

                if command == "close":
                    current_future = payload
                    commit_error = None
                    try:
                        self._commit_with_close_retry(con, dirty)
                    except (sqlite3.Error, OSError) as exc:
                        app_logger.exception("Could not flush log DB before close")
                        self._safe_rollback(con)
                        commit_error = exc
                    dirty = False
                    deadline = None
                    close_error = self._safe_close(cur, con)
                    cur = None
                    con = None
                    error = commit_error or latched_error or close_error
                    self._complete_future(current_future, error=error)
                    current_future = None
                    return
        except BaseException as exc:
            fatal_error = exc
            app_logger.exception("Log DB writer terminated unexpectedly")
        finally:
            self._safe_close(cur, con)
            if fatal_error is not None:
                with self._lock:
                    self._closed = True
                    self._fatal_error = fatal_error
                self._fail_queued_futures(fatal_error, current_future=current_future)
                with self._lock:
                    close_future = self._close_future
                self._complete_future(close_future, error=fatal_error)
