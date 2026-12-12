"""A moving-average crossover: the worked example of a strategy file.

Copy this file, change the two numbers and the last line, and you have your
own strategy.  Market Replay asks for one function:

    signal(bars, pos) -> 1, -1, 0 or None

`bars` is a dict of numpy arrays -- ts, open, high, low, close, vol -- that
ends at the bar which has just closed.  There is nothing after it, so you
cannot accidentally trade on a price you would not have known.  `pos` is where
you already are: 1 long, -1 short, 0 flat.

Return the position you WANT, not an order: 1 to be long, -1 to be short, 0 to
be flat, or None to leave things exactly as they are.  Market Replay works out
the orders, and fills them at the next bar's open.

Position size, stops, fees and the drawdown limit are not your job -- they go
in the rules box next to the file picker, so you can change them without
touching this file.
"""
FAST, SLOW = 20, 50


def signal(bars, pos):
    close = bars["close"]
    if close.size < SLOW:
        return None                       # not enough history yet
    if close[-FAST:].mean() > close[-SLOW:].mean():
        return 1                          # fast above slow: be long
    return -1                             # below: be short
