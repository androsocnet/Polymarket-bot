from contextlib import closing
import json
import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from polymarket_bot.linux_mvp.config import ConfigError, Settings
from polymarket_bot.linux_mvp.engine import PaperEngine
from polymarket_bot.linux_mvp.proxy import Price, ProxyFeed, assess, parse_twap, parse_web
from polymarket_bot.linux_mvp.store import MvpStore
from tests.linux_mvp_support import CONDITION, Collector, START, snapshot, us
from tests.test_linux_mvp_settlement import evidence as resolution_evidence

D = Decimal
START_US = us(START)


def history(current):
    return tuple(Price(current.value, current.observed_us - n * 1_000_000,
                       current.received_us - n * 1_000_000) for n in range(12, -1, -1))


class ProxyTests(unittest.TestCase):
    def test_feed_parsing_and_exact_frame(self):
        raw = '{"topic":"crypto_prices_twap_sixty","type":"update","payload":{"symbol":"btc/usd","window_s":60,"timestamp":%d,"full_accuracy_value":"60632884780127662112768"}}' % (START_US // 1000)
        opening = parse_twap(raw, START_US + 1_000_000)
        self.assertEqual(opening, Price(D('60632.884780127662112768'), START_US, START_US + 1_000_000))
        self.assertIsNone(parse_twap(raw.replace('"window_s":60', '"window_s":30'), START_US + 1_000_000))
        self.assertIsNone(parse_twap(raw, START_US - 1))
        self.assertEqual(parse_web('{"openPrice":60649.197249474506,"timestamp":1795725000000}', START_US + 2_000_000),
                         Price(D('60649.197249474506'), None, START_US + 2_000_000))
        for value in ('null', 'true', 'NaN', '0', '1e999999'):
            self.assertIsNone(parse_web('{"openPrice":' + value + '}', START_US))
        feed = ProxyFeed()
        market = snapshot(slot=0).market
        feed._record(opening)
        web, exact, samples = feed.inputs(market, START_US + 2_000_000)
        self.assertIsNone(web)
        self.assertEqual(exact, opening)
        self.assertEqual(samples, (opening,))
        _, exact, _ = feed.inputs(snapshot(slot=0, start=START + timedelta(minutes=15)).market,
                                  START_US + 902_000_000)
        self.assertIsNone(exact)

    def test_model_causality_discrepancy_and_cost(self):
        now = START_US + 500_000_000
        opening = Price(D('60000'), START_US, START_US + 1_000_000)
        web = Price(D('60010'), None, START_US + 11_000_000)
        current = Price(D('60800'), now - 1_000_000, now)
        def decide(w=web, o=opening, c=current, ask='0.61', rate='0.07', latest_only=False):
            return assess(w, o, (c,) if latest_only else history(c), start_us=START_US, end_us=START_US + 900_000_000,
                          at_us=now, max_age_us=5_000_000, asks={'UP': D(ask), 'DOWN': D('.60')},
                          rate=D(rate))
        side, reason, evidence = decide()
        self.assertEqual((side, reason), ('UP', 'PROXY_EDGE'))
        self.assertEqual(evidence['opening_discrepancy'], '10')
        self.assertEqual(evidence['entry_cap'], '0.61')
        self.assertEqual(decide(w=Price(web.value, None, now + 1))[1], 'PROXY_WEB_UNAVAILABLE')
        self.assertEqual(decide(o=None)[1], 'PROXY_OPEN_TWAP_UNAVAILABLE')
        self.assertEqual(decide(latest_only=True)[1], 'PROXY_VOL_WARMUP')
        common = dict(start_us=START_US, end_us=START_US + 900_000_000, at_us=now,
                      max_age_us=5_000_000, asks={'UP': D('.61')}, rate=D('.07'))
        self.assertEqual(assess(web, opening, history(current), **common,
                                server_bounds=(now, now + 4_100_000))[1], 'PROXY_TWAP_STALE')
        self.assertEqual(assess(web, opening, history(current), **common,
                                server_bounds=(now - 2_000_000, now))[0], 'UP')
        self.assertEqual(decide(c=Price(current.value, now - 6_000_000, now))[1], 'PROXY_TWAP_STALE')
        self.assertEqual(decide(o=Price(D('60810'), START_US, opening.received_us))[1], 'PROXY_OPENING_SENSITIVE')
        self.assertEqual(decide(ask='0.76')[1], 'PROXY_ASK_OUTSIDE_RANGE')
        self.assertEqual(decide(ask='0.75', rate='1')[1], 'PROXY_NET_EDGE')

    def test_proxy_settings_fail_closed(self):
        self.assertEqual(Settings.from_env({}).strategy, 'MOMENTUM')
        settings = Settings.from_env({'MVP_STRATEGY': 'PROXY_SNIPER'})
        self.assertEqual((settings.max_order, settings.max_daily_loss, settings.poll_seconds), (D(2), D(5), 1))
        for change in ({'MODE': 'LIVE'}, {'MVP_MAX_ORDER': '3'}, {'MVP_STRATEGY': 'REVERSE'}):
            with self.assertRaises(ConfigError):
                Settings.from_env({'MVP_STRATEGY': 'PROXY_SNIPER', **change})

    def test_pending_entry_rejects_stale_proxy_at_execution(self):
        with tempfile.TemporaryDirectory() as tmp, closing(MvpStore.open(Path(tmp) / 'paper.sqlite')) as store:
            settings = Settings.from_env({'MVP_STRATEGY': 'PROXY_SNIPER'}, base=Path(tmp))
            now = START_US + 501_200_000
            class Feed:
                def inputs(self, market, at):
                    return (Price(D('60010'), None, START_US + 11_000_000),
                            Price(D('60000'), START_US, START_US + 1_000_000),
                            history(Price(D('60800'), START_US + 497_000_000, START_US + 498_000_000)))
            collector = Collector([snapshot(slot=n, up_bid='0.59', up_ask='0.61') for n in (250, 251)])
            store.start_run('a', 'default', initial_cash=D(100), config=settings.as_dict(), started_us=now)
            engine = PaperEngine(store, collector, settings, run_id='a', now_us=lambda: now, proxy_feed=Feed())
            self.assertEqual(engine.step().action, 'BUY UP')
            now += 2_000_000
            self.assertEqual(engine.step().action, 'HOLD')
            self.assertEqual(store.orders('default')[0]['reason'], 'PROXY_TWAP_STALE')
            self.assertEqual(store.open_positions('default'), [])

    def test_next_slot_cap_restart_and_official_settlement(self):
        from dataclasses import replace
        from polymarket_bot.market_data.models import BookLevel
        with tempfile.TemporaryDirectory() as tmp, closing(MvpStore.open(Path(tmp) / 'paper.sqlite')) as store:
            settings = Settings.from_env({'MVP_STRATEGY': 'PROXY_SNIPER'}, base=Path(tmp))
            start = START_US
            end = start + 900_000_000
            now = start + 501_200_000
            class Feed:
                available = False
                def inputs(self, market, at):
                    if not self.available:
                        return None, None, ()
                    return (Price(D('60010'), None, start + 11_000_000),
                            Price(D('60000'), start, start + 1_000_000),
                            history(Price(D('60800'), at - 1_000_000, at)))
            feed = Feed()
            def sample(slot, ask='0.61', size='100'):
                return snapshot(slot=slot, up_bid='0.59', up_ask=ask, size=size)
            execution = sample(252, size='0.5')
            execution = replace(execution, up=replace(execution.up, book=replace(execution.up.book,
                asks=execution.up.book.asks + (BookLevel(D('.62'), D(100)),))))
            collector = Collector([sample(250), sample(251), execution, sample(253)])
            def engine(run):
                store.start_run(run, 'default', initial_cash=D(100), config=settings.as_dict(), started_us=now)
                return PaperEngine(store, collector, settings, run_id=run, now_us=lambda: now, proxy_feed=feed)
            first = engine('a')
            self.assertEqual(first.step().reason, 'PROXY_WEB_UNAVAILABLE')
            feed.available = True
            now += 2_000_000
            self.assertEqual(first.step().action, 'BUY UP')
            order = store.pending_order('default')
            data = json.loads(store.decision('default', order['market_id'], order['decision_slot_id'])['inputs_json'])
            self.assertEqual(data['proxy']['entry_cap'], '0.61')
            now += 2_000_000
            second = engine('b')
            self.assertEqual(second.step().reason, 'PROXY_HOLD_TO_RESOLUTION')
            fill = store.order(order['order_id'])
            self.assertEqual((fill['status'], fill['filled'], fill['notional']), ('PARTIAL', D('.5'), D('.305')))
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'isolated account'):
                store.start_run('wrong', 'default', initial_cash=D(100), config={}, started_us=now)
            now += 2_000_000
            self.assertEqual(second.step().action, 'HOLD')
            self.assertEqual(len(store.orders('default')), 1)
            now = end + 1
            second._reconcile_settlements(now)
            self.assertEqual(len(store.open_positions('default')), 1)
            collector.resolutions[CONDITION] = resolution_evidence()
            now = end + 61_000_000
            second._reconcile_settlements(now)
            self.assertEqual(store.open_positions('default'), [])
            self.assertEqual(D(store.settlements('default')[0]['payout_total']), D('.5'))
