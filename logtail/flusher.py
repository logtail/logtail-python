# coding: utf-8
from __future__ import print_function, unicode_literals

import threading
import time
from typing import Any, Callable, Optional

from .compat import queue

RETRY_SCHEDULE = (1, 10, 60)  # seconds


class TransportFrame(dict[str, Any]):
    """A record logged by a flush worker itself, i.e. urllib3 describing our own upload.

    It rides along with the next batch of regular records but never triggers an upload
    on its own, since that upload would log again and the queue would never drain.
    """


class FlushWorker(threading.Thread):
    def __init__(self, upload: Callable[[list[Any]], Any], pipe: 'queue.Queue[Any]', buffer_capacity: int, flush_interval: float, check_interval: float) -> None:
        threading.Thread.__init__(self)
        self.parent_thread = threading.current_thread()
        self.upload = upload
        self.pipe = pipe
        self.buffer_capacity = buffer_capacity
        self.flush_interval = flush_interval
        self.check_interval = check_interval
        self.should_run = True
        self._flushing = False
        self._clean = True
        self._reported_rejections: set[int] = set()

    def run(self) -> None:
        while self.should_run:
            self.step()

    def _is_parent_alive(self) -> bool:
        try:
            return self.parent_thread.is_alive()
        except RuntimeError:
            # Starting with Python 3.14, calling is_alive() on an
            # already-terminated thread raises a RuntimeError instead of
            # returning False (see the parent thread being torn down during
            # interpreter shutdown). Treat that as "no longer alive".
            return False

    def step(self) -> None:
        last_flush = time.time()
        time_remaining = _initial_time_remaining(self.flush_interval)
        frame: list[Any] = []
        self._clean = True

        # If the parent thread has exited but there are still outstanding
        # events, attempt to send them before exiting.
        shutdown = not self._is_parent_alive()

        # Fill phase: take events out of the queue and group them for sending.
        # Takes up to `buffer_capacity` events out of the queue and groups them
        # for sending; may send fewer than `buffer_capacity` events if
        # `flush_interval` seconds have passed without sending any events.
        while len(frame) < self.buffer_capacity and time_remaining > 0:
            try:
                # Blocks for up to `check_interval` seconds for each item to prevent
                # spinning and burning CPU unnecessarily. Could block for the
                # entire amount of `time_remaining` but then in the case that
                # the parent thread has exited, that entire amount of time
                # would be waited before this child worker thread exits.
                entry = self.pipe.get(block=(not shutdown), timeout=self.check_interval)
                self._clean = False
                frame.append(entry)
                self.pipe.task_done()
            except queue.Empty:
                if shutdown or self._flushing:
                    break
            shutdown = not self._is_parent_alive()
            time_remaining = _calculate_time_remaining(last_flush, self.flush_interval)

        # Send phase: takes the outstanding events (up to `buffer_capacity`
        # count) and sends them to the Better Stack endpoint all at once. If the
        # request fails in a way that can be retried, it is retried with an
        # exponential backoff in between attempts.
        if frame and not all(isinstance(entry, TransportFrame) for entry in frame):
            response: Any = None
            for delay in RETRY_SCHEDULE + (None, ):
                response = self.upload(frame)
                if not _should_retry(response.status_code):
                    break
                if delay is not None:
                    time.sleep(delay)

            # The batch is dropped once the retries run out. A network error
            # surfaces as a Fake500 that carries the `exception`; a 5xx answer
            # from the server is a real `requests.Response` without one, so it
            # is reported by its status code instead.
            if _should_retry(response.status_code):
                reason = getattr(response, 'exception', 'HTTP {}'.format(response.status_code))
                print('Failed to send logs to Better Stack after {} retries: {}'.format(len(RETRY_SCHEDULE), reason))
            elif not 200 <= response.status_code < 300:
                self._report_rejected_batch(len(frame), response)

        self._clean = True
        if shutdown and self.pipe.empty():
            self.should_run = False

    def _report_rejected_batch(self, record_count: int, response: Any) -> None:
        # A batch is flushed every second, so a line per rejected batch would flood the output
        # of an app with a wrong source token.
        if response.status_code in self._reported_rejections:
            return
        self._reported_rejections.add(response.status_code)

        status = 'HTTP {} {}'.format(response.status_code, getattr(response, 'reason', None) or '').strip()
        body = ' '.join(getattr(response, 'text', '')[:200].split())
        print("Better Stack rejected {} log {} with {}{}. Further rejections with this status won't be reported.".format(
            record_count,
            'record' if record_count == 1 else 'records',
            status,
            ': {}'.format(body) if body else '',
        ))

    def flush(self, timeout: Optional[float] = None) -> bool:
        """Block until the worker has drained the queue.

        If ``timeout`` is given (in seconds), return after at most that much
        wall time has elapsed even if the queue is still non-empty. Returns
        ``True`` if the queue was drained, ``False`` if the timeout fired.

        The bound matters when the caller holds the global logging lock, as
        ``logging.config.dictConfig()`` does while it flushes and closes the
        handlers it replaces: if this worker is inside an upload whose urllib3
        ``debug()`` call needs that same lock, an unbounded wait deadlocks the
        process. It also keeps a slow or unreachable endpoint from stalling a
        shutdown forever.
        """
        self._flushing = True
        try:
            deadline = None if timeout is None else time.monotonic() + timeout
            while not self._clean or not self.pipe.empty():
                sleep_for = self.check_interval
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    sleep_for = min(sleep_for, remaining)
                time.sleep(sleep_for)
            return True
        finally:
            self._flushing = False

def in_flush_worker() -> bool:
    return isinstance(threading.current_thread(), FlushWorker)


def _initial_time_remaining(flush_interval: float) -> float:
    return flush_interval


def _calculate_time_remaining(last_flush: float, flush_interval: float) -> float:
    elapsed = time.time() - last_flush
    time_remaining = max(flush_interval - elapsed, 0)
    return time_remaining


def _should_retry(status_code: int) -> bool:
    return 500 <= status_code < 600
