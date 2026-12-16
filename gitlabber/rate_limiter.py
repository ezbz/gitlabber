"""Rate limiting utilities for API calls."""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from requests.adapters import HTTPAdapter

log = logging.getLogger(__name__)


class RateLimitedExecutor:
    """Thread-safe rate limiter for API calls.
    
    This class implements a simple rate limiting mechanism that tracks
    the number of requests made within a time window (1 hour by default).
    It ensures that concurrent API calls from multiple threads respect
    the rate limit.
    
    Example:
        >>> limiter = RateLimitedExecutor(max_requests_per_hour=2000)
        >>> limiter.acquire()  # Blocks if limit reached
        >>> # Make API call
    """

    def __init__(self, max_requests_per_hour: Optional[int] = 2000):
        """Initialize the rate limiter.
        
        Args:
            max_requests_per_hour: Maximum number of requests allowed per hour.
                None or 0 disables limiting (acquire() never blocks).
        """
        self.max_requests = max_requests_per_hour
        self._warned = False
        self.requests: list[float] = []
        self.lock = threading.Lock()
        self.window_seconds = 3600  # 1 hour
        # Use monotonic time for better accuracy and to avoid clock adjustments
        self._time_func = time.monotonic

    def acquire(self) -> None:
        """Acquire permission to make an API call.
        
        This method blocks if the rate limit has been reached, waiting
        until enough time has passed for the oldest request to expire.
        
        Thread-safe: Multiple threads can call this concurrently.
        """
        if not self.max_requests:
            return
        with self.lock:
            now = self._time_func()
            
            # Remove requests older than the time window (use deque for O(1) popleft)
            cutoff_time = now - self.window_seconds
            # Keep only recent requests
            self.requests = [req_time for req_time in self.requests if req_time > cutoff_time]
            
            # Wait if limit reached
            while len(self.requests) >= self.max_requests:
                # Calculate wait time until oldest request expires
                oldest_request = self.requests[0]
                wait_time = self.window_seconds - (now - oldest_request)
                
                if wait_time > 0:
                    if not self._warned:
                        self._warned = True
                        log.warning(
                            "API rate limit of %d requests/hour reached; waiting up to %.0fs "
                            "before the next request (adjust with --api-rate-limit)",
                            self.max_requests,
                            wait_time,
                        )
                    # Release lock while waiting to allow other threads to proceed
                    # when their requests expire
                    self.lock.release()
                    try:
                        time.sleep(min(wait_time, 1.0))  # Sleep in small increments
                    finally:
                        self.lock.acquire()
                    
                    # Recalculate after sleep
                    now = self._time_func()
                    cutoff_time = now - self.window_seconds
                    self.requests = [req_time for req_time in self.requests if req_time > cutoff_time]
                else:
                    # Oldest request should have expired, recalculate
                    cutoff_time = now - self.window_seconds
                    self.requests = [req_time for req_time in self.requests if req_time > cutoff_time]
            
            # Record this request
            self.requests.append(now)
            if len(self.requests) < self.max_requests:
                self._warned = False

    def __call__(self, func):
        """Decorator for rate-limited API calls.
        
        Args:
            func: Function to wrap with rate limiting
            
        Returns:
            Wrapped function that acquires rate limit before calling func
        """
        def wrapper(*args, **kwargs):
            self.acquire()
            return func(*args, **kwargs)
        return wrapper



class RateLimitedHTTPAdapter(HTTPAdapter):
    """requests adapter that acquires the rate limiter before every request.

    Mounting it on the GitLab session counts every HTTP request, including
    the extra pages fetched by paginated list calls.
    """

    def __init__(self, rate_limiter: Optional[RateLimitedExecutor] = None, **kwargs):
        self.rate_limiter = rate_limiter
        super().__init__(**kwargs)

    def send(self, request, *args, **kwargs):
        if self.rate_limiter is not None:
            self.rate_limiter.acquire()
        return super().send(request, *args, **kwargs)
