"""Exercise public feed settings with synthetic source responses. Network and billing are disabled."""
import ast
import asyncio
from datetime import datetime, timedelta, timezone
from email.message import Message
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import AsyncMock, Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'multi_marketplace/hf_daas_pipeline/build_daily_feeds.py'
FEEDS = next(ast.literal_eval(node.value) for node in ast.parse(SOURCE.read_text('utf8')).body
             if isinstance(node, ast.AnnAssign) and getattr(node.target, 'id', None) == 'FEEDS')
CONFIG = {entry['actor_slug']: entry['cfg'] for entry in FEEDS}


def load(slug):
    file = ROOT / 'apify_actors' / slug / 'src/main.py'
    spec = importlib.util.spec_from_file_location(slug, file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, CONFIG[slug]


class DailyFeedRegression(unittest.TestCase):
    def setUp(self):
        for function in ('socket.getaddrinfo', 'socket.create_connection', 'urllib.request.urlopen'):
            self.enterContext(patch(function, side_effect=AssertionError('Unexpected network call')))
        self.enterContext(patch('time.sleep'))

    def test_trial_precision_and_deduplication(self):
        actor, cfg = load('biotech-fda-catalyst-radar')
        month = (datetime.now(timezone.utc) + timedelta(days=80)).strftime('%Y-%m')
        study = {'protocolSection': {
            'identificationModule': {'nctId': 'NCT12345678', 'briefTitle': 'Fictional test'},
            'designModule': {'phases': ['PHASE3']},
            'statusModule': {'overallStatus': 'RECRUITING', 'primaryCompletionDateStruct': {'date': month}},
            'sponsorCollaboratorsModule': {'leadSponsor': {'class': 'INDUSTRY', 'name': 'Example'}},
        }}
        with patch.object(actor, 'fetch_json', return_value={'studies': [study, study]}):
            row, = actor.collect_records(cfg)
        self.assertEqual((row['date_precision'], row['primary_completion_date']), ('month', month))

    def test_invalid_fda_identifier_fails_closed(self):
        actor, cfg = load('openfda-drug-device-recalls')
        with patch.object(actor, '_request', return_value={'results': [{}]}):
            with self.assertRaises(actor.SourceError):
                actor.collect_records(cfg)

    def test_fda_event_keeps_distinct_products(self):
        actor, cfg = load('openfda-drug-device-recalls')
        item = {'event_id': '7', 'product_description': 'A', 'report_date': '20260215'}
        payload = {'results': [item, item, dict(item, product_description='B')]}
        with patch.object(actor, '_request', return_value=payload):
            rows = actor.collect_records(cfg)
        self.assertEqual([r['product_description'] for r in rows], ['A', 'B'])
        self.assertEqual(rows[0]['event_date_iso'], '2026-02-15')

    def test_only_identified_companies_in_notice(self):
        actor, cfg = load('eu-latam-kyb-company-registry')
        org = {'typePersonne': 'pm', 'denomination': 'Example', 'numeroImmatriculation': {
            'numeroIdentification': '001 234 567'}}
        person = dict(org, typePersonne='pp', denomination='Do not include')
        notice = {'id': 'N1', 'listepersonnes': {'personne': [org, person]}}
        with patch.object(actor, '_lookup', return_value={'results': [notice]}):
            row, = actor.collect_records(cfg)
        self.assertEqual((row['notice_id'], row['entity_id'], row['legal_name']), ('N1', '001234567', 'Example'))
        self.assertNotIn('Do not include', str(row))

    def test_twse_month_and_missing_prior_change(self):
        actor, cfg = load('taiwan-semiconductor-monthly-revenue')
        company = {'公司代號': '2330', '資料年月': '11502', '公司名稱': '測試',
                   '營業收入-當月營收': '12,000', '營業收入-上月比較增減(%)': '-'}
        with patch.object(actor, 'get_json', return_value=[company, company]):
            row, = actor.collect_records(cfg)
        self.assertEqual(row['period_iso'], '2026-02')
        self.assertEqual(row['monthly_revenue_twd_thousands'], 12000)
        self.assertIsNone(row['mom_change_pct'])

    def test_incomplete_positions_are_not_zero_debt(self):
        actor, cfg = load('defi-liquidation-radar')
        with patch.object(actor, 'post_json', return_value={'data': {'marketPositions': {'items': [{}]}}}):
            with self.assertRaises(RuntimeError):
                actor.collect_records(cfg)

    def test_unknown_fees_cannot_be_presented_as_free(self):
        actor, cfg = load('kalshi-lip-intelligence')
        self.assertIs(cfg['onlyZeroMakerFee'], True)
        page = {'incentive_programs': [{'market_ticker': 'SAMPLE-1', 'series_ticker': 'SAMPLE',
                'incentive_type': 'liquidity', 'period_reward': 1_000_000, 'target_size': 100,
                'discount_factor_bps': 5000, 'start_date': (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
                'end_date': (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()}]}
        with patch.object(actor, 'get_json', side_effect=[page, OSError('Unavailable')]) as fetch:
            with self.assertRaises(RuntimeError):
                actor.collect_records(cfg)
        self.assertEqual(fetch.call_count, 2)

    def test_delivery_stop_and_write_failure(self):
        for slug in ('biotech-fda-catalyst-radar', 'openfda-drug-device-recalls',
                     'eu-latam-kyb-company-registry', 'taiwan-semiconductor-monthly-revenue',
                     'defi-liquidation-radar', 'kalshi-lip-intelligence'):
            with self.subTest(actor=slug):
                actor, _ = load(slug)
                sdk = Mock()
                sdk.get_charging_manager.return_value.calculate_max_event_charge_count_within_limit.return_value = 1
                sdk.push_data = AsyncMock(return_value=SimpleNamespace(charged_count=1, event_charge_limit_reached=True))
                rows = [{'row': 0}, {'row': 1}]
                self.assertEqual(asyncio.run(actor._publish(sdk, rows)), (1, True))
                sdk.push_data.assert_awaited_once_with(rows[:1], charged_event_name=actor.EVENT)
                sdk.push_data.side_effect = OSError('Write failed')
                with self.assertRaises(OSError):
                    asyncio.run(actor._publish(sdk, rows))
                sdk.charge.assert_not_called()

    def test_build_daily_feeds_protects_post_fetch_writes_and_respects_hf_namespace(self):
        fake_pd = ModuleType('pandas')
        fake_pq = ModuleType('pyarrow.parquet')
        fake_pa = ModuleType('pyarrow')
        fake_pa.parquet = fake_pq

        class FakeFrame:
            def __init__(self, rows):
                self.rows = rows

            def to_parquet(self, path, **kwargs):
                Path(path).write_bytes(b'PAR1')

        fake_pd.DataFrame = FakeFrame
        fake_pq.read_table = lambda path: SimpleNamespace(num_rows=1, schema=[SimpleNamespace(name='id', type='string')])

        injected = {}
        for mod_name, mod_obj in (('pandas', fake_pd), ('pyarrow', fake_pa), ('pyarrow.parquet', fake_pq)):
            if mod_name not in sys.modules:
                injected[mod_name] = mod_obj

        with patch.dict(sys.modules, injected):
            spec = importlib.util.spec_from_file_location('build_daily_feeds_under_test', SOURCE)
            feeds = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(feeds)

            feed = FEEDS[0]
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('HF_NAMESPACE', None)
                self.assertIn(f'load_dataset("ijgc1020/{feed["dataset_slug"]}"',
                              feeds.render_dataset_card(feed, 1, [('id', 'string')], '2026-12-19T00:00:00Z'))
            with patch.dict(os.environ, {'HF_NAMESPACE': '  custom-org  '}):
                self.assertIn(f'load_dataset("custom-org/{feed["dataset_slug"]}"',
                              feeds.render_dataset_card(feed, 1, [('id', 'string')], '2026-12-19T00:00:00Z'))
            with patch.dict(os.environ, {'HF_NAMESPACE': '   '}):
                self.assertIn(f'load_dataset("ijgc1020/{feed["dataset_slug"]}"',
                              feeds.render_dataset_card(feed, 1, [('id', 'string')], '2026-12-19T00:00:00Z'))

            with tempfile.TemporaryDirectory() as tmp:
                out_dir = Path(tmp)
                # 1. Parquet write failure returns structured ERROR receipt instead of raising.
                bad_frame = Mock()
                bad_frame.to_parquet.side_effect = OSError('disk full')
                with patch.object(feeds, 'OUT_DIR', out_dir), \
                     patch.object(feeds, 'load_actor_module', return_value=SimpleNamespace(collect_records=lambda cfg: [{'id': '1'}])), \
                     patch.object(feeds, 'normalize_for_parquet', return_value=bad_frame), \
                     redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    res = feeds._run_one_feed(feed, '2026-12-19T00:00:00Z')
                self.assertEqual(res['status'], 'ERROR')
                self.assertEqual(res['rows'], 0)
                self.assertIn('disk full', res['error'])

                # 2. NaN value rejected by allow_nan=False returns structured ERROR receipt.
                with patch.object(feeds, 'OUT_DIR', out_dir), \
                     patch.object(feeds, 'load_actor_module', return_value=SimpleNamespace(collect_records=lambda cfg: [{'id': float('nan')}])), \
                     patch.object(feeds, 'normalize_for_parquet', return_value=FakeFrame([{'id': float('nan')}])), \
                     redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    res_nan = feeds._run_one_feed(feed, '2026-12-19T00:00:00Z')
                self.assertEqual(res_nan['status'], 'ERROR')
                self.assertEqual(res_nan['rows'], 0)
                self.assertIn('nan', res_nan['error'].lower())

                # 3. Parquet row-count mismatch returns structured ERROR receipt.
                with patch.object(feeds, 'OUT_DIR', out_dir), \
                     patch.object(feeds, 'load_actor_module', return_value=SimpleNamespace(collect_records=lambda cfg: [{'id': '1'}, {'id': '2'}])), \
                     patch.object(feeds, 'normalize_for_parquet', return_value=FakeFrame([{'id': '1'}, {'id': '2'}])), \
                     patch.object(feeds.pq, 'read_table', return_value=SimpleNamespace(num_rows=1, schema=[SimpleNamespace(name='id', type='string')])), \
                     redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    res_mismatch = feeds._run_one_feed(feed, '2026-12-19T00:00:00Z')
                self.assertEqual(res_mismatch['status'], 'ERROR')
                self.assertEqual(res_mismatch['rows'], 0)
                self.assertIn('Parquet row mismatch', res_mismatch['error'])

    def test_gzip_and_corrupt_gzip_degradation_for_defi_and_kalshi(self):
        def fake_resp(body: bytes, encoding: str = 'gzip'):
            hdrs = Message()
            if encoding:
                hdrs['Content-Encoding'] = encoding
            resp = Mock()
            resp.headers = hdrs
            resp.read.side_effect = io.BytesIO(body).read
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=False)
            return resp

        # 1. defi-liquidation-radar: valid gzip works; corrupt gzip raises ValueError("invalid gzip stream") and degrades to RuntimeError
        defi, defi_cfg = load('defi-liquidation-radar')
        valid_pos = {
            'data': {
                'marketPositions': {
                    'items': [{
                        'healthFactor': 0.95,
                        'user': {'address': '0x' + '1' * 40},
                        'state': {'borrowAssetsUsd': 50000, 'collateralUsd': 48000},
                        'market': {
                            'marketId': '0x' + 'a' * 64,
                            'lltv': str(int(0.86 * 1e18)),
                            'morphoBlue': {'chain': {'id': 8453, 'network': 'base'}},
                            'loanAsset': {'symbol': 'USDC'},
                            'collateralAsset': {'symbol': 'WETH'},
                        },
                    }],
                    'pageInfo': {'countTotal': 1},
                }
            }
        }
        with patch('urllib.request.urlopen', return_value=fake_resp(gzip.compress(json.dumps(valid_pos).encode()))):
            rows = defi.collect_records(defi_cfg)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['chain_id'], 8453)

        with patch('urllib.request.urlopen', return_value=fake_resp(b'corrupt-gzip')):
            with self.assertRaisesRegex(ValueError, 'invalid gzip stream'):
                defi.request_text('https://blue-api.morpho.org/graphql', {'query': '{}'})
            with self.assertRaisesRegex(RuntimeError, 'Morpho request failed'):
                defi.collect_records(defi_cfg)

        # 2. kalshi-lip-intelligence: valid gzip works; corrupt gzip on fee lookup degrades cleanly without zlib.error
        kalshi, kalshi_cfg = load('kalshi-lip-intelligence')
        now = datetime.now(timezone.utc)
        prog_page = {'incentive_programs': [{
            'market_ticker': 'SAMPLE-GZ', 'series_ticker': 'SAMPLEGZ', 'incentive_type': 'liquidity',
            'period_reward': 2_000_000, 'target_size': 100, 'discount_factor_bps': 5000,
            'start_date': (now - timedelta(days=1)).isoformat(), 'end_date': (now + timedelta(days=1)).isoformat(),
        }]}
        series_ok = {'series': {'fee_type': 'quadratic'}}
        book_ok = {'orderbook_fp': {'yes_dollars': [[0.48, 250]], 'no_dollars': [[0.49, 250]]}}
        with patch('urllib.request.urlopen', side_effect=[
            fake_resp(gzip.compress(json.dumps(prog_page).encode())),
            fake_resp(gzip.compress(json.dumps(series_ok).encode())),
            fake_resp(gzip.compress(json.dumps(book_ok).encode())),
        ]):
            krows = kalshi.collect_records(kalshi_cfg)
        self.assertEqual(len(krows), 1)
        self.assertEqual(krows[0]['ticker'], 'SAMPLE-GZ')

        with patch('urllib.request.urlopen', return_value=fake_resp(b'corrupt-gzip')):
            with self.assertRaisesRegex(ValueError, 'invalid gzip stream'):
                kalshi.request_text('https://external-api.kalshi.com/trade-api/v2/series/SAMPLEGZ')

        with patch('urllib.request.urlopen', side_effect=[
            fake_resp(gzip.compress(json.dumps(prog_page).encode())),
            fake_resp(b'corrupt-gzip'),
        ]):
            with self.assertRaisesRegex(RuntimeError, 'Incomplete source coverage'):
                kalshi.collect_records(kalshi_cfg)
