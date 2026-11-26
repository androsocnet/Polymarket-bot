"""Experimental PAPER predictor. Neither public reference is a verified strike."""
from collections import deque
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from math import erf, exp, log, sqrt
import json
import re
from threading import Event, Lock, Thread
import time

TOPIC = 'crypto_prices_twap_sixty'
RTDS = 'wss://ws-live-data.polymarket.com'
WEB = 'https://polymarket.com/api/crypto/crypto-price'
MODEL = 'experimental-twap-mixture-v1'
MIN_ASK, MAX_ASK = Decimal('.50'), Decimal('.75')
GROSS, BUFFER = Decimal('.03'), Decimal('.01')
TAIL_WEIGHT, TAIL_SCALE, BETAS, VOL_FLOOR = .25, 2.5, (.83, 1.36), 2e-5


@dataclass(frozen=True)
class Price:
    value: Decimal
    observed_us: int | None
    received_us: int
    received_mono_ns: int | None = None

    def evidence(self):
        return dict(value=str(self.value), observed_us=self.observed_us, received_us=self.received_us,
                    received_mono_ns=self.received_mono_ns)


def parse_twap(raw, received_us, received_mono_ns=None):
    try:
        message = json.loads(raw)
        if message.get('topic') != TOPIC or message.get('type') != 'update':
            return None
        payload = message['payload']
        stamp, value = payload['timestamp'], payload['full_accuracy_value']
        if (payload.get('symbol') != 'btc/usd' or payload.get('window_s') != 60
                or type(stamp) is not int or not 0 < stamp * 1000 <= received_us
                or not isinstance(value, str) or not re.fullmatch(r'[0-9]{19,25}', value)):
            return None
        exact = Decimal(value + 'e-18')
        if exact > 0:
            return Price(exact, stamp * 1000, received_us, received_mono_ns)
    except (ValueError, TypeError, KeyError, AttributeError, DecimalException):
        pass
    return None


def parse_web(raw, received_us, received_mono_ns=None):
    try:
        value = json.loads(raw, parse_float=Decimal).get('openPrice')
        if type(value) not in (int, Decimal, str) or (isinstance(value, str) and len(value) > 64):
            return None
        exact = Decimal(value)
        if exact.is_finite() and Decimal(1) <= exact <= Decimal(10_000_000):
            # Response timestamp isn't documented as observation time for openPrice.
            return Price(exact, None, received_us, received_mono_ns)
    except (ValueError, TypeError, AttributeError, DecimalException):
        pass
    return None


def _sigma(samples):
    # ponytail: smoothed TWAP returns lack calibrated forecast variance; use floor + two EWMAs.
    variance = [VOL_FLOOR ** 2] * 2
    counts = 0
    for a, b in zip(samples, samples[1:]):
        dt = (b.observed_us - a.observed_us) / 1e6
        if not 0 < dt <= 5:
            continue
        increment = log(float(b.value / a.value)) ** 2 / dt
        for n, scale in enumerate((60, 600)):
            decay = exp(-dt / scale)
            variance[n] = decay * variance[n] + (1 - decay) * increment
        counts += 1
    return max(VOL_FLOOR, sqrt(max(variance))), counts


def assess(web, opening, samples, *, start_us, end_us, at_us, max_age_us, asks, rate,
           server_bounds=None, decision_mono_ns=None):
    lower, upper = server_bounds or (at_us, at_us)

    def received(sample):
        if not sample or not start_us - 600_000_000 <= sample.received_us <= at_us:
            return False
        return (decision_mono_ns is None or sample.received_mono_ns is None or
                0 <= decision_mono_ns - sample.received_mono_ns and
                abs((at_us - sample.received_us) * 1000 -
                    (decision_mono_ns - sample.received_mono_ns)) <= 100_000_000)

    web = web if received(web) and web.received_us >= start_us else None
    opening = opening if (received(opening) and opening.observed_us == start_us
                          and 0 <= opening.received_us - start_us <= max_age_us) else None
    samples = sorted((s for s in samples if received(s) and s.observed_us is not None
                      and upper - 600_000_000 <= s.observed_us <= min(s.received_us, lower)),
                     key=lambda s: s.observed_us)
    current = samples[-1] if samples else None
    evidence = dict(model=MODEL, calibration='UNCALIBRATED', web_source=WEB, twap_source=RTDS,
                    parameters=dict(tail_weight=TAIL_WEIGHT, tail_scale=TAIL_SCALE, betas=BETAS,
                                    vol_floor=VOL_FLOOR, ewma_seconds=(60, 600), min_returns=10),
                    server_bounds_us=(lower, upper), decision_mono_ns=decision_mono_ns,
                    twap_topic=TOPIC, web=None if web is None else web.evidence(),
                    opening_twap=None if opening is None else opening.evidence(),
                    current_twap=None if current is None else current.evidence(),
                    opening_discrepancy=None if not (web and opening) else str(web.value - opening.value))
    if not web:
        return 'HOLD', 'PROXY_WEB_UNAVAILABLE', evidence
    if not opening:
        return 'HOLD', 'PROXY_OPEN_TWAP_UNAVAILABLE', evidence
    if not current:
        return 'HOLD', 'PROXY_TWAP_UNAVAILABLE', evidence
    if current.observed_us < start_us or upper - current.observed_us > max_age_us:
        return 'HOLD', 'PROXY_TWAP_STALE', evidence
    if not start_us <= at_us < end_us:
        return 'HOLD', 'PROXY_OUT_OF_WINDOW', evidence
    if rate is None:
        return 'HOLD', 'FEE_UNVERIFIED', evidence
    sigma, count = _sigma(samples)
    evidence.update(sigma=sigma, volatility_returns=count)
    if count < 10:
        return 'HOLD', 'PROXY_VOL_WARMUP', evidence
    # Use source age in remaining horizon, not an assumed up-to-the-second price.
    seconds = (end_us - current.observed_us) / 1e6
    if current.value == web.value:
        return 'HOLD', 'PROXY_NO_FAVORITE', evidence
    side = 'UP' if current.value > web.value else 'DOWN'
    sign = 1 if side == 'UP' else -1

    def probability(reference):
        z = sign * log(current.value / reference) / (sigma * sqrt(seconds))
        return Decimal(str(min(.5 + .5 * ((1 - TAIL_WEIGHT) * erf(beta * z / sqrt(2))
                                      + TAIL_WEIGHT * erf(beta * z / (TAIL_SCALE * sqrt(2))))
                               for beta in BETAS)))

    web_probability = probability(web.value)
    opening_probability = probability(opening.value)
    worst = min(web_probability, opening_probability)
    ask = asks.get(side)
    evidence.update(favorite=side, ask=ask, p_web=web_probability, p_opening_twap=opening_probability,
                    p_conservative=worst, horizon_s=seconds,
                    buffer_per_share=BUFFER, fee_bound_per_share=rate / 4)
    if ask is None or not MIN_ASK <= ask <= MAX_ASK:
        return 'HOLD', 'PROXY_ASK_OUTSIDE_RANGE', evidence
    cost = rate / 4 + BUFFER
    evidence.update(gross_edge=worst - ask, net_edge=worst - ask - cost)
    if web_probability - ask < GROSS:
        return 'HOLD', 'PROXY_GROSS_EDGE', evidence
    if web_probability - ask <= cost:
        return 'HOLD', 'PROXY_NET_EDGE', evidence
    if worst - ask < GROSS or worst - ask <= cost:
        return 'HOLD', 'PROXY_OPENING_SENSITIVE', evidence
    evidence['entry_cap'] = str(ask)
    return side, 'PROXY_EDGE', evidence


class ProxyFeed:
    """Bounded memory, public reads only. Neither worker touches store or service state."""
    def __init__(self, *, stop_check=lambda: False):
        self._stop = Event()
        self._stop_check = stop_check
        self._lock = Lock()
        self._target = None
        self._web = None
        self._samples = deque(maxlen=1800)
        self._openings = deque(maxlen=4)
        self._workers = []

    def _stopped(self):
        return self._stop.is_set() or self._stop_check()

    def __enter__(self):
        if self._stopped():
            return self
        for task in (self._read_twap, self._read_web):
            worker = Thread(target=task, daemon=True)
            self._workers.append(worker)
            worker.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        for worker in self._workers:
            worker.join(timeout=.25)

    def inputs(self, market, at_us):
        start = int(market.window_start.timestamp())
        key = (market.market_id, market.condition_id, market.window_start, market.window_end)
        with self._lock:
            if self._target != key:
                self._target, self._web = key, None
            opening = next((p for p in self._openings if p.observed_us == start * 1_000_000), None)
            return self._web, opening, tuple(self._samples)

    def summary(self, market, at_us):
        web, opening, samples = self.inputs(market, at_us)
        current = next((p for p in reversed(samples) if p.received_us <= at_us), None)
        web = web if web is not None and web.received_us <= at_us else None
        opening = opening if opening is not None and opening.received_us <= at_us else None
        return dict(web=None if web is None else web.evidence(),
                    opening_twap=None if opening is None else opening.evidence(),
                    current_twap=None if current is None else current.evidence(),
                    opening_discrepancy=None if not (web and opening) else str(web.value - opening.value))

    def _record(self, sample):
        with self._lock:
            if sample.observed_us % 900_000_000 == 0 and not any(
                    p.observed_us == sample.observed_us for p in self._openings):
                self._openings.append(sample)
            if not self._samples or sample.observed_us > self._samples[-1].observed_us:
                self._samples.append(sample)

    def _read_twap(self):
        from websockets.exceptions import WebSocketException
        from websockets.sync.client import connect

        while not self._stopped():
            try:
                with connect(RTDS, proxy=None, open_timeout=5, close_timeout=1,
                             ping_interval=None, max_size=65536) as ws:
                    ws.send(json.dumps({'action': 'subscribe', 'subscriptions': [
                        {'topic': TOPIC, 'type': 'update', 'filters': '{"symbol":"btc/usd"}'}]}))
                    ping = last_frame = time.monotonic()
                    while not self._stopped():
                        now = time.monotonic()
                        if now - last_frame > 15:
                            break
                        if now >= ping:
                            ws.send('PING')
                            ping = now + 5
                        try:
                            raw = ws.recv(timeout=1)
                        except TimeoutError:
                            continue
                        sample = parse_twap(raw, time.time_ns() // 1000, time.monotonic_ns())
                        if sample is not None:
                            last_frame = time.monotonic()
                            self._record(sample)
            except (OSError, WebSocketException):
                pass
            self._stop.wait(2)

    def _read_web(self):
        import httpx

        with httpx.Client(timeout=4, trust_env=False) as client:
            while not self._stopped():
                with self._lock:
                    key = self._target if self._web is None else None
                if key is not None and key[2].timestamp() <= time.time() < key[3].timestamp():
                    try:
                        params = dict(symbol='BTC', variant='fifteen',
                                      eventStartTime=key[2].isoformat().replace('+00:00', 'Z'),
                                      endDate=key[3].isoformat().replace('+00:00', 'Z'))
                        with client.stream('GET', WEB, params=params) as response:
                            response.raise_for_status()
                            body = bytearray()
                            for chunk in response.iter_bytes(chunk_size=65536):
                                body.extend(chunk)
                                if len(body) > 65536:
                                    break
                            received_us = time.time_ns() // 1000
                            web = parse_web(body, received_us, time.monotonic_ns()) if len(body) <= 65536 else None
                        with self._lock:
                            if self._target == key and web is not None:
                                self._web = web
                    except (httpx.HTTPError, OSError):
                        pass
                self._stop.wait(2 if key else 1)
