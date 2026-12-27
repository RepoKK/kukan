"""A cached lookup that only one visitor at a time makes.

The bus page is public and the whole site has four threads. When Toei's servers
hang, everyone who found the cache empty would otherwise wait for the timeout.
"""
import threading

from django.core.cache import cache

# How long the last answer still serves those who come during the next lookup.
GRACE = 60

_locks = {}


def shared_lookup(key, seconds, lookup):
    """The cached answer of `lookup`, which must not return None."""
    answer = cache.get(key)
    if answer is not None:
        return answer
    previous = cache.get(f'{key}:previous')
    lock = _locks.setdefault(key, threading.Lock())
    # Only the very first visitors have no previous answer, and wait.
    if not lock.acquire(blocking=previous is None):
        return previous
    try:
        answer = cache.get(key)
        if answer is None:
            answer = lookup()
            cache.set(key, answer, seconds)
            cache.set(f'{key}:previous', answer, seconds + GRACE)
        return answer
    finally:
        lock.release()
