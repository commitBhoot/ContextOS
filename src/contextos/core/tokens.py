"""Token ESTIMATE (chars/3.5), always labelled estimator 'chars35'.
Measured counts come only from model API usage fields, never from here."""
import math

ESTIMATOR = "chars35"


def estimate_tokens(s: str) -> int:
    return math.ceil(len(s) / 3.5)
