"""One causal PAPER cycle at a time. No network is imported here; collectors are injected."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, localcontext
import json
import sqlite3
import time

from ..market_data.models import MarketDataError
from ..market_data.freshness import evaluate, wall_us
from .config import Settings
from .fees import STATUS as FEE_STATUS, fee_evidence, reserve_per_share
from .proxy import assess
from .store import ARITHMETIC, SAFETY_STOPS, ZERO, MvpStore

UP, DOWN = 'UP', 'DOWN'


@dataclass(frozen=True)
class StepResult:
    status: str
    market_id: str | None = None
    slot_index: int | None = None
    action: str = 'HOLD'
    reason: str = ''


def _us(moment) -> int:
    return wall_us(moment)


class PaperEngine:
    """Deterministic state machine over injected snapshots.

    Invariants: at most one hypothetical position; an order is queued by exactly one decision;
    a PENDING order is executed against the first fresh slot strictly after its decision slot;
    nothing is ever settled or inferred.
    """

    def __init__(self, store: MvpStore, collector, settings: Settings, *, run_id: str,
                 now_us=None, monotonic_ns=None, proxy_feed=None):
        self.proxy_feed = proxy_feed
        self.store = store
        self.collector = collector
        self.settings = settings
        self.run_id = run_id
        self.bot_id = settings.bot_id
        self.now_us = now_us or (lambda: time.time_ns() // 1000)
        self.monotonic_ns = monotonic_ns or time.monotonic_ns
        self.consecutive_errors = 0
        self.cycles = 0
        self.freshness_event_id = None
        self._loss_event_day = None

    # -- cycle ---------------------------------------------------------------
    def step(self) -> StepResult:
        self.freshness_event_id = None
        at = self.now_us()
        self.cycles += 1
        heartbeat = self.store.safety_state(self.bot_id) or {}
        if heartbeat.get('status') in SAFETY_STOPS:
            return StepResult(heartbeat['status'], reason=heartbeat.get('last_error') or heartbeat['status'])

        if self.settings.stop_path.exists():
            if heartbeat.get('status') != 'STOPPED':
                self.store.event(self.bot_id, self.run_id, at_us=at, kind='emergency_stop',
                                 detail=str(self.settings.stop_path))
                self._beat(at, heartbeat.get('market_id'), 'STOPPED', None)
            return StepResult('STOPPED', reason='EMERGENCY_STOP')

        self._reconcile_settlements(at)
        at = self.now_us()
        if self.settings.stop_path.exists():
            self._beat(at, heartbeat.get('market_id'), 'STOPPED', None)
            return StepResult('STOPPED', reason='EMERGENCY_STOP')
        day_start = (at // 86_400_000_000) * 86_400_000_000
        if self.store.realized(self.bot_id, since_us=day_start) <= -self.settings.max_daily_loss:
            day = at // 86_400_000_000
            if self._loss_event_day != day:
                self.store.event(self.bot_id, self.run_id, at_us=at, kind='daily_loss_limit',
                                 detail=str(self.settings.max_daily_loss))
                self._loss_event_day = day
            self._beat(at, heartbeat.get('market_id'), 'RISK_STOPPED', 'DAILY_LOSS_LIMIT')
            return StepResult('RISK_STOPPED', reason='DAILY_LOSS_LIMIT')

        self.store.reconcile(self.bot_id)
        try:
            snapshot = self.collector.collect()
        except MarketDataError as exc:
            self.consecutive_errors += 1
            self.store.event(self.bot_id, self.run_id, at_us=at, kind='data_error',
                             detail=f'{exc.reason}: {str(exc)[:300]}')
            status = 'FAILED_STOP' if self.consecutive_errors >= self.settings.max_consecutive_errors else 'ERROR'
            self._beat(at, heartbeat.get('market_id'), status, exc.reason)
            return StepResult(status, reason=exc.reason)
        self.consecutive_errors = 0
        at = self.now_us()
        decision_mono = self.monotonic_ns()
        freshness = evaluate(snapshot, decision_mono_ns=decision_mono,
                             max_age_seconds=self.settings.max_source_age_seconds,
                             sample_seconds=self.settings.sample_seconds)
        details = dict(market_id=snapshot.market.market_id, cycle=self.cycles,
                       slot_index=freshness.get('slot_index'), freshness=freshness)
        if self.proxy_feed is not None and freshness.get('window_valid') and hasattr(self.proxy_feed, 'summary'):
            details['proxy_feed'] = self.proxy_feed.summary(snapshot.market, at)
        self.freshness_event_id = self.store.event(
            self.bot_id, self.run_id, at_us=at, kind='freshness_evaluated',
            detail=json.dumps(details, sort_keys=True, allow_nan=False))
        if self.settings.stop_path.exists():
            self._beat(at, heartbeat.get('market_id'), 'STOPPED', None)
            return StepResult('STOPPED', reason='EMERGENCY_STOP')

        market = snapshot.market
        persisted = self.store.window(self.bot_id, market.market_id)
        identities = self.store.observations_for_market(self.bot_id, market.market_id)
        expected_tokens = {'UP': market.up.token_id, 'DOWN': market.down.token_id}
        if (persisted is not None and (persisted['condition_id'] != market.condition_id
                or persisted['start_us'] != _us(market.window_start)
                or persisted['end_us'] != _us(market.window_end)
                or persisted['event_id'] != market.event_id)
                or any(expected_tokens.get(row['outcome']) != row['token_id'] for row in identities)):
            self._beat(at, market.market_id, 'FAILED_STOP', 'IDENTITY_CONFLICT')
            return StepResult('FAILED_STOP', market.market_id, reason='IDENTITY_CONFLICT')
        start_us, end_us = _us(market.window_start), _us(market.window_end)
        active = self.store.active_window(self.bot_id)
        if not freshness['valid']:
            self._beat(at, market.market_id, 'RUNNING', 'TIMING_INVALID')
            return StepResult('TIMING_INVALID', market.market_id, reason='TIMING_INVALID')
        validated = _us(snapshot.validated_at)
        if (active is not None and active['market_id'] == market.market_id
                and freshness['server_lower_us'] >= active['end_us']):
            self._abandon(active, at, 'ABORTED', 'window ended while active', 'window_expired')
            self._beat(at, market.market_id, 'RUNNING', None)
            return StepResult('WINDOW_EXPIRED', market.market_id, reason='WINDOW_EXPIRED')

        if not freshness['window_valid'] or not freshness['slot_valid']:
            reason = 'OUT_OF_WINDOW' if not freshness['window_valid'] else 'SLOT_UNCERTAIN'
            self._beat(at, market.market_id, 'RUNNING', reason)
            return StepResult(reason, market.market_id, reason=reason)

        if active is None:
            if self.store.ensure_window(self.bot_id, self.run_id, market_id=market.market_id,
                                        condition_id=market.condition_id, event_id=market.event_id,
                                        start_us=start_us, end_us=end_us, at_us=at):
                self.store.event(self.bot_id, self.run_id, at_us=at, kind='window_start',
                                 detail=market.market_id)
            else:
                existing = self.store.window(self.bot_id, market.market_id)
                if existing is not None and existing['status'] != 'ACTIVE':
                    self._beat(at, market.market_id, 'RUNNING', 'WINDOW_ABANDONED')
                    return StepResult('WINDOW_ABANDONED', market.market_id, reason='WINDOW_ABANDONED')
        elif active['market_id'] != market.market_id:
            self._abandon(active, at, 'UNKNOWN_SETTLEMENT', f'rollover to {market.market_id}', 'rollover')
            self._reject_pending_of(active['market_id'], at)
            self.store.ensure_window(self.bot_id, self.run_id, market_id=market.market_id,
                                     condition_id=market.condition_id, event_id=market.event_id,
                                     start_us=start_us, end_us=end_us, at_us=at)

        if not start_us <= validated < end_us:
            self.store.event(self.bot_id, self.run_id, at_us=at, kind='out_of_window',
                             detail=f'{validated} not in [{start_us},{end_us})')
            self._beat(at, market.market_id, 'RUNNING', 'OUT_OF_WINDOW')
            return StepResult('OUT_OF_WINDOW', market.market_id, reason='OUT_OF_WINDOW')

        slot_index = int((validated - start_us) // (self.settings.sample_seconds * 1_000_000))
        slot_id = f'{market.market_id}:{slot_index}'
        fees = fee_evidence(market, observed_us=validated)
        fees['observed_us'] = at
        fees['snapshot_validated_us'] = validated
        fresh = {}
        stale = False
        one_sided = False
        for outcome, observation in ((UP, snapshot.up), (DOWN, snapshot.down)):
            book = observation.book
            timing = freshness['outcomes'][outcome]
            if 'source_us' in timing:
                self.store.observe(
                    self.bot_id, self.run_id, market.market_id, slot_index, outcome,
                    observation.outcome.token_id, book.best_bid, book.best_ask, book.midpoint,
                    timing['source_us'], timing['receipt_wall_us'])
            complete = (book.best_bid is not None and book.best_ask is not None
                        and book.best_bid > 0 and book.best_ask > 0)
            if not complete:
                one_sided = True
            elif not timing['fresh']:
                stale = True
            else:
                fresh[outcome] = book

        if any(item['reason'] == 'TIMING_INVALID' for item in freshness['outcomes'].values()):
            fresh.clear()
        self._execute_pending(market.market_id, slot_index, fresh, at, fees, market=market,
                              freshness=freshness, decision_mono=decision_mono)
        day_start = (at // 86_400_000_000) * 86_400_000_000
        if self.store.realized(self.bot_id, since_us=day_start) <= -self.settings.max_daily_loss:
            self._mark(market.market_id, fresh, at)
            self._beat(at, market.market_id, 'RISK_STOPPED', 'DAILY_LOSS_LIMIT')
            return StepResult('RISK_STOPPED', market.market_id, reason='DAILY_LOSS_LIMIT')

        if self.store.decision(self.bot_id, market.market_id, slot_id) is not None:
            self._mark(market.market_id, fresh, at)
            self._beat(at, market.market_id, 'RUNNING', None)
            return StepResult('DUPLICATE_SLOT', market.market_id, slot_index, reason='SLOT_ALREADY_DECIDED')

        reason = 'ONE_SIDED_BOOK' if one_sided else 'STALE_PAIR' if stale else ''
        result = self._decide(market, snapshot, slot_index, slot_id, fresh, reason, at, fees, freshness,
                              decision_mono)
        self._mark(market.market_id, fresh, at)
        self._beat(at, market.market_id, 'RUNNING', None)
        return StepResult('OK', market.market_id, slot_index, result[0], result[1])

    # -- decisions -----------------------------------------------------------
    def _decide(self, market, snapshot, slot_index, slot_id, fresh, stale_reason, at, fees, freshness,
                decision_mono):
        positions = self.store.positions(self.bot_id, market.market_id)
        open_positions = self.store.open_positions(self.bot_id)
        total_exposure = sum((p['cost_basis'] for p in open_positions), ZERO)
        owned = next((outcome for outcome, position in positions.items() if position['quantity'] > 0), None)
        other_open = any(p['market_id'] != market.market_id for p in open_positions)
        cash = self.store.cash(self.bot_id)
        decision = dict(bot_id=self.bot_id, run_id=self.run_id, market_id=market.market_id,
                        slot_index=slot_index, slot_id=slot_id, action='HOLD', reason='HOLD',
                        signal='HOLD', momentum=None, mid_up=None, cash=cash, exposure=total_exposure,
                        inputs={}, at_us=at)
        order = None

        if stale_reason:
            decision['reason'] = stale_reason
            decision['inputs'] = {'fresh': sorted(fresh), 'slot': slot_id}
        elif self.settings.strategy == 'PROXY_SNIPER':
            signal, reason, evidence = self._proxy_assess(market, at, fresh, fees, freshness, decision_mono)
            decision['inputs']['proxy'] = evidence
            decision.update(signal=signal, reason=reason)
            if owned is not None:
                decision['reason'] = 'PROXY_HOLD_TO_RESOLUTION'
            elif other_open:
                decision['reason'] = 'POSITION_LIMIT'
            elif self.store.pending_order(self.bot_id) is not None:
                decision['reason'] = 'PENDING_EXECUTION'
            elif fees['status'] != FEE_STATUS:
                decision['reason'] = 'FEE_UNVERIFIED'
            elif signal != 'HOLD':
                cap = Decimal(evidence['entry_cap'])
                ceiling = cap + Decimal(fees['rate']) / 4
                quantity = (self.settings.max_order / ceiling).quantize(Decimal('.01'), rounding=ROUND_FLOOR)
                reserve = ceiling * quantity
                if self.store.trade_count(self.bot_id, market.market_id) >= self.settings.max_trades_per_window:
                    decision['reason'] = 'WINDOW_TRADE_LIMIT'
                elif quantity <= 0:
                    decision['reason'] = 'ZERO_QUANTITY'
                elif reserve > cash:
                    decision['reason'] = 'INSUFFICIENT_CASH_RESERVE'
                elif total_exposure + reserve > self.settings.max_exposure:
                    decision['reason'] = 'EXPOSURE_LIMIT'
                else:
                    decision['action'] = 'BUY ' + signal
                    order = dict(outcome=signal, side='BUY', quantity=quantity, reason='PROXY_EDGE')
        else:
            mid_up = (fresh[UP].best_bid + fresh[UP].best_ask) / 2
            recent = self.store.recent_decisions(self.bot_id, market.market_id,
                                                 self.settings.lookback - 1)
            history = [Decimal(row['mid_up']) for row in recent if row['mid_up'] not in (None, '')]
            history = (history + [mid_up])[-self.settings.lookback:]
            decision['mid_up'] = mid_up
            decision['inputs'] = {'lookback': len(history), 'slot': slot_id,
                                  'mid_down': (fresh[DOWN].best_bid + fresh[DOWN].best_ask) / 2}
            signal = 'HOLD'
            momentum = None
            if len(history) < self.settings.lookback:
                decision['reason'] = 'WARMUP'
            else:
                momentum = history[-1] - history[0]
                signal = ('UP' if momentum >= self.settings.threshold else
                          'DOWN' if momentum <= -self.settings.threshold else 'HOLD')
            decision.update(signal=signal, momentum=momentum)

            pending = self.store.pending_order(self.bot_id)
            if pending is not None:
                decision['reason'] = 'PENDING_EXECUTION'
            elif fees['status'] != FEE_STATUS:
                decision['reason'] = 'FEE_UNVERIFIED'
            elif owned is not None:
                entry = self.store.entry_order(self.bot_id, market.market_id, owned)
                held_age = self._held_age(market.market_id, entry)
                if held_age >= self.settings.holding_period or decision['signal'] not in ('HOLD', owned):
                    decision['reason'] = ('HOLDING_PERIOD' if held_age >= self.settings.holding_period
                                          else 'REVERSAL')
                    decision['action'] = 'SELL'
                    order = dict(outcome=owned, side='SELL', quantity=positions[owned]['quantity'],
                                 reason=decision['reason'])
            elif other_open:
                decision['reason'] = 'POSITION_LIMIT'
            elif signal != 'HOLD':
                ceiling = reserve_per_share(fees)
                quantity = ((self.settings.max_order / ceiling)
                            / Decimal('0.01')).to_integral_value(rounding=ROUND_FLOOR) * Decimal('0.01')
                reserve = quantity * ceiling
                if self.store.trade_count(self.bot_id, market.market_id) >= self.settings.max_trades_per_window:
                    decision['reason'] = 'WINDOW_TRADE_LIMIT'
                elif quantity <= 0:
                    decision['reason'] = 'ZERO_QUANTITY'
                elif reserve > cash:
                    decision['reason'] = 'INSUFFICIENT_CASH_RESERVE'
                elif total_exposure + reserve > self.settings.max_exposure:
                    decision['reason'] = 'EXPOSURE_LIMIT'
                else:
                    decision['action'] = 'BUY ' + signal
                    order = dict(outcome=signal, side='BUY', quantity=quantity, reason='SIGNAL_' + signal)

        decision['inputs']['fee_evidence'] = fees
        decision['inputs']['freshness'] = freshness
        with self.store.transaction():
            self.store.require_safe(self.bot_id)
            inserted = self.store.decide(**decision)
            if inserted and order is not None:
                token_id = market.up.token_id if order['outcome'] == UP else market.down.token_id
                order_id = f'{self.bot_id}:{market.market_id}:{slot_index}:{order["side"]}:{order["outcome"]}'
                self.store.queue_order(order_id, self.bot_id, self.run_id, market.market_id, token_id,
                                       order['outcome'], order['side'], order['quantity'], slot_id,
                                       order['reason'], at, fee_evidence=fees)
        return decision['action'], decision['reason']

    def _proxy_assess(self, market, at, fresh, fees, freshness, decision_mono, *, asks=None):
        inputs = (None, None, ()) if self.proxy_feed is None else self.proxy_feed.inputs(market, at)
        return assess(*inputs, start_us=_us(market.window_start), end_us=_us(market.window_end), at_us=at,
                      max_age_us=self.settings.max_source_age_seconds * 1_000_000,
                      asks={outcome: book.best_ask for outcome, book in fresh.items()} if asks is None else asks,
                      rate=Decimal(fees['rate']) if fees['status'] == FEE_STATUS else None,
                      server_bounds=(freshness['server_lower_us'], freshness['server_upper_us']),
                      decision_mono_ns=decision_mono)

    def _held_age(self, market_id: str, entry: dict | None) -> int:
        if entry is None:
            return 0
        entry_slot = self._slot_of(entry['decision_slot_id'])
        if entry_slot is None:
            return 0
        return sum(1 for row in self.store.decisions_for_market(self.bot_id, market_id)
                   if row['slot_index'] > entry_slot)

    # -- execution / marks ---------------------------------------------------
    def _execute_pending(self, market_id: str, slot_index: int, fresh: dict, at: int, fees: dict,
                         *, market=None, freshness=None, decision_mono=None) -> None:
        pending = self.store.pending_order(self.bot_id)
        if pending is None:
            return
        if pending['market_id'] != market_id:
            self._reject(pending, 'WINDOW_CLOSED', at, current_market=False)
            return
        decision_slot = self._slot_of(pending['decision_slot_id'])
        if decision_slot is None or slot_index <= decision_slot:
            return
        if slot_index > decision_slot + 1:
            self._reject(pending, 'EXPIRED_EXECUTION_WINDOW', at, slot_index=slot_index)
            return
        if pending['outcome'] not in fresh:
            return
        if pending['reason'] == 'PROXY_EDGE':
            if market is None or freshness is None or self.settings.strategy != 'PROXY_SNIPER':
                self._reject(pending, 'PROXY_MODE_MISMATCH', at, slot_index=slot_index)
                return
            if len(fresh) != 2 or any(t['source_us'] <= pending['created_us']
                                      for t in freshness['outcomes'].values()):
                self._reject(pending, 'PROXY_EXECUTION_BOOK_NOT_FRESH', at, slot_index=slot_index)
                return
            if fees['status'] == FEE_STATUS:
                decision = self.store.decision(self.bot_id, market_id, pending['decision_slot_id'])
                # Recheck causal eligibility against frozen ask, never reprice the order.
                try:
                    cap = Decimal(json.loads(decision['inputs_json'])['proxy']['entry_cap'])
                except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
                    raise sqlite3.IntegrityError('invalid proxy entry cap') from exc
                if not cap.is_finite():
                    raise sqlite3.IntegrityError('invalid proxy entry cap')
                signal, reason, evidence = self._proxy_assess(
                    market, at, fresh, fees, freshness, decision_mono, asks={pending['outcome']: cap})
                self.store.event(self.bot_id, self.run_id, at_us=at, kind='proxy_execution_check',
                                 detail=json.dumps(dict(order_id=pending['order_id'], signal=signal,
                                                        reason=reason, proxy=evidence), default=str, sort_keys=True))
                if signal != pending['outcome']:
                    self._reject(pending, reason, at, slot_index=slot_index)
                    return
        result = self.store.execute_pending(self.bot_id, fresh, fees, at_us=at,
                                            freshness_event_id=self.freshness_event_id, slot_index=slot_index,
                                            depth_captured=True)
        if result is not None:
            detail = {k: str(v) for k, v in result.items()}
            detail.update(signal_to_terminal_us=at - pending['created_us'],
                          latency_kind='PAPER_DECISION_TO_TERMINAL_WALL_CLOCK',
                          freshness_event_id=self.freshness_event_id)
            self.store.event(self.bot_id, self.run_id, at_us=at, kind='order_executed',
                             detail=json.dumps(detail, sort_keys=True))

    def _reject_pending_of(self, market_id: str, at: int) -> None:
        pending = self.store.pending_order(self.bot_id)
        if pending is not None and pending['market_id'] == market_id:
            self._reject(pending, 'WINDOW_CLOSED', at, current_market=False)

    def _reject(self, pending: dict, reason: str, at: int, *, slot_index=None, current_market=True) -> None:
        if self.store.reject_order(pending['order_id'], reason, at_us=at,
                                   freshness_event_id=self.freshness_event_id if current_market else None,
                                   slot_index=slot_index):
            self.store.event(self.bot_id, self.run_id, at_us=at, kind='order_expired',
                             detail=f'{pending["order_id"]}:{reason}')

    def _mark(self, market_id: str, fresh: dict, at: int) -> None:
        with localcontext(ARITHMETIC):
            positions = self.store.open_positions(self.bot_id)
            exposure = sum((position['cost_basis'] for position in positions), ZERO)
            unrealized = ZERO
            missing = 0
            for position in positions:
                if position['quantity'] <= 0:
                    continue
                book = fresh.get(position['outcome']) if position['market_id'] == market_id else None
                if book is None or book.best_bid is None:
                    missing += 1
                    continue
                unrealized += position['quantity'] * book.best_bid - position['cost_basis']
            equity_id = self.store.equity(self.bot_id, self.run_id, at_us=at, market_id=market_id,
                              cash=self.store.cash(self.bot_id), exposure=exposure,
                              realized=self.store.realized(self.bot_id),
                              unrealized=None if missing else unrealized, missing_marks=missing)
            self.store.event(self.bot_id, self.run_id, at_us=at, kind='equity_marked',
                             detail=json.dumps(dict(equity_id=equity_id,
                                                    freshness_event_id=self.freshness_event_id),
                                               sort_keys=True))

    def _abandon(self, window: dict, at: int, status: str, note: str, kind: str) -> None:
        self.store.close_window(self.bot_id, window['market_id'], status, at_us=at, note=note)
        self.store.event(self.bot_id, self.run_id, at_us=at, kind=kind,
                         detail=f'{window["market_id"]}:{note}')

    def _reconcile_settlements(self, at: int) -> None:
        if not hasattr(self.collector, 'get_resolution'):
            return
        for window in self.store.unsettled_windows(self.bot_id, at_us=at):
            if window['status'] == 'ACTIVE':
                self._abandon(window, at, 'UNKNOWN_SETTLEMENT', 'expired before collection', 'window_expired')
                self._reject_pending_of(window['market_id'], at)
            try:
                evidence = self.collector.get_resolution(window) or {}
            except MarketDataError as exc:
                evidence = {'error': str(exc)}
            self.store.settle_window(self.bot_id, window['market_id'], evidence=evidence, at_us=self.now_us())

    def _beat(self, at: int, market_id: str | None, status: str, error: str | None) -> None:
        self.store.heartbeat(self.bot_id, self.run_id, at_us=at, market_id=market_id,
                             status=status, cycles=self.cycles, last_error=error)

    @staticmethod
    def _slot_of(slot_id: str | None) -> int | None:
        if not slot_id:
            return None
        suffix = str(slot_id).rsplit(':', 1)[-1]
        return int(suffix) if suffix.isdigit() else None
