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
             if isinstance(node, ast.AnnAssign) and getattr(node.target, 'id', None) == 'FEEDS' and node.value is not None)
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

                # 2. NaN/Inf scalar rejected by allow_nan=False BEFORE writing Parquet to disk.
                pq_file = out_dir / feed['dataset_slug'] / 'data' / 'train-00000-of-00001.parquet'
                if pq_file.exists():
                    pq_file.unlink()
                for bad_val in (float('nan'), float('inf')):
                    with patch.object(feeds, 'OUT_DIR', out_dir), \
                         patch.object(feeds, 'load_actor_module', return_value=SimpleNamespace(collect_records=lambda cfg, v=bad_val: [{'id': v}])), \
                         patch.object(feeds, 'normalize_for_parquet', return_value=FakeFrame([{'id': bad_val}])), \
                         redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                        res_nan = feeds._run_one_feed(feed, '2026-12-19T00:00:00Z')
                    self.assertEqual(res_nan['status'], 'ERROR')
                    self.assertEqual(res_nan['rows'], 0)
                    self.assertFalse(pq_file.exists(), 'Parquet file must not be written before NaN/Inf validation')
                self.assertIn('out of range', res_nan['error'].lower())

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

                # 4. Under --allow-partial, 0/9 live feeds passing MUST exit non-zero even if static benchmark passes!
                bench_ok = {
                    'dataset_slug': feeds.BENCHMARK_SLUG,
                    'actor_slug': 'global-ucp-a2a-benchmark',
                    'kind': 'benchmark',
                    'rows': 100,
                    'complete_count': 100,
                    'status': 'PASS',
                }
                with patch.object(feeds, 'OUT_DIR', out_dir), \
                     patch.object(feeds, 'load_actor_module', side_effect=RuntimeError('all live sources down')), \
                     patch.object(feeds, 'build_benchmark', return_value=dict(bench_ok)), \
                     redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), \
                     self.assertRaises(SystemExit) as err_all_down:
                    feeds.main(['--allow-partial'])
                self.assertEqual(err_all_down.exception.code, 1)
                manifest_down = json.loads((out_dir / 'manifest.json').read_text('utf-8'))
                self.assertEqual(manifest_down['live_passed'], 0)
                self.assertEqual(manifest_down['live_total'], len(FEEDS))
                self.assertEqual(manifest_down['benchmark_status'], 'PASS')

                # 5. Under --allow-partial (default min 7), 6/9 live feeds fails, while 7/9 live feeds succeeds.
                passing_slugs_6 = {f['actor_slug'] for f in FEEDS[:6]}
                passing_slugs_7 = {f['actor_slug'] for f in FEEDS[:7]}

                def make_loader(ok_slugs):
                    def _load(slug):
                        if slug in ok_slugs:
                            return SimpleNamespace(collect_records=lambda cfg: [{'id': slug}])
                        raise RuntimeError(f'{slug} outage')
                    return _load

                with patch.object(feeds, 'OUT_DIR', out_dir), \
                     patch.object(feeds, 'load_actor_module', side_effect=make_loader(passing_slugs_6)), \
                     patch.object(feeds, 'normalize_for_parquet', side_effect=lambda rows: FakeFrame(rows)), \
                     patch.object(feeds.pq, 'read_table', return_value=SimpleNamespace(num_rows=1, schema=[SimpleNamespace(name='id', type='string')])), \
                     patch.object(feeds, 'build_benchmark', return_value=dict(bench_ok)), \
                     redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), \
                     self.assertRaises(SystemExit) as err_six:
                    feeds.main(['--allow-partial'])
                self.assertEqual(err_six.exception.code, 1)

                with patch.object(feeds, 'OUT_DIR', out_dir), \
                     patch.object(feeds, 'load_actor_module', side_effect=make_loader(passing_slugs_7)), \
                     patch.object(feeds, 'normalize_for_parquet', side_effect=lambda rows: FakeFrame(rows)), \
                     patch.object(feeds.pq, 'read_table', return_value=SimpleNamespace(num_rows=1, schema=[SimpleNamespace(name='id', type='string')])), \
                     patch.object(feeds, 'build_benchmark', return_value=dict(bench_ok)), \
                     redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    feeds.main(['--allow-partial'])
                manifest_seven = json.loads((out_dir / 'manifest.json').read_text('utf-8'))
                self.assertEqual(manifest_seven['live_passed'], 7)

    def test_gzip_and_corrupt_gzip_degradation_for_defi_and_kalshi(self):
        def fake_resp(body: bytes, encoding: str = 'gzip', url: str = 'https://api.morpho.org/graphql'):
            hdrs = Message()
            if encoding:
                hdrs['Content-Encoding'] = encoding
            resp = Mock()
            resp.status = 200
            resp.getcode = Mock(return_value=200)
            resp.geturl = Mock(return_value=url)
            resp.headers = hdrs
            resp.read.side_effect = io.BytesIO(body).read
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=False)
            return resp

        # 1. defi-liquidation-radar: migrated to api.morpho.org/graphql (live probe 2026-12-25 verified
        #    identical schema to blue-api.morpho.org/graphql); valid gzip works; corrupt gzip degrades cleanly.
        defi, defi_cfg = load('defi-liquidation-radar')
        self.assertEqual(defi.MORPHO, 'https://api.morpho.org/graphql')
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
        with patch('urllib.request.OpenerDirector.open', return_value=fake_resp(gzip.compress(json.dumps(valid_pos).encode()))):
            rows = defi.collect_records(defi_cfg)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['chain_id'], 8453)

        with patch('urllib.request.OpenerDirector.open', return_value=fake_resp(b'corrupt-gzip')):
            with self.assertRaisesRegex(ValueError, 'invalid gzip stream'):
                defi.request_text('https://api.morpho.org/graphql', {'query': '{}'})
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
        kalshi_url = 'https://external-api.kalshi.com/trade-api/v2/series/SAMPLEGZ'
        with patch('urllib.request.OpenerDirector.open', side_effect=[
            fake_resp(gzip.compress(json.dumps(prog_page).encode()), url=kalshi_url),
            fake_resp(gzip.compress(json.dumps(series_ok).encode()), url=kalshi_url),
            fake_resp(gzip.compress(json.dumps(book_ok).encode()), url=kalshi_url),
        ]):
            krows = kalshi.collect_records(kalshi_cfg)
        self.assertEqual(len(krows), 1)
        self.assertEqual(krows[0]['ticker'], 'SAMPLE-GZ')

        with patch('urllib.request.OpenerDirector.open', return_value=fake_resp(b'corrupt-gzip', url=kalshi_url)):
            with self.assertRaisesRegex(ValueError, 'invalid gzip stream'):
                kalshi.request_text(kalshi_url)

        with patch('urllib.request.OpenerDirector.open', side_effect=[
            fake_resp(gzip.compress(json.dumps(prog_page).encode()), url=kalshi_url),
            fake_resp(b'corrupt-gzip', url=kalshi_url),
        ]):
            with self.assertRaisesRegex(RuntimeError, 'Incomplete source coverage'):
                kalshi.collect_records(kalshi_cfg)

    def test_openfda_not_yet_assigned_recall_number_falls_back_to_event_id(self):
        actor, cfg = load('openfda-drug-device-recalls')
        item_fallback = {
            'recall_number': 'Not Yet Assigned',
            'event_id': '98765',
            'product_description': 'Sterile Saline',
            'recalling_firm': 'Example Pharma',
            'report_date': '20261220',
        }
        item_valid = {
            'recall_number': 'D-0123-2026',
            'event_id': '98766',
            'product_description': 'Tablets',
            'recalling_firm': 'Acme Pharma',
            'report_date': '20261221',
        }
        with patch.object(actor, '_request', return_value={'results': [item_fallback, item_valid]}):
            rows = actor.collect_records(cfg)
        self.assertEqual([(r['id_type'], r['record_id']) for r in rows], [
            ('event_id', '98765'),
            ('recall_number', 'D-0123-2026'),
        ])
        # Still fails closed if recall_number is "Not Yet Assigned" AND event_id is missing/invalid.
        with patch.object(actor, '_request', return_value={'results': [{'recall_number': 'Not Yet Assigned'}]}):
            with self.assertRaises(actor.SourceError):
                actor.collect_records(cfg)
        with patch.object(actor, '_request', return_value={'results': [{'recall_number': 'Not Yet Assigned', 'event_id': 'bad id!'}]}):
            with self.assertRaises(actor.SourceError):
                actor.collect_records(cfg)

    def test_kyb_pagination_shrinking_total_breaks_cleanly_while_page1_fails_closed(self):
        actor, _ = load('eu-latam-kyb-company-registry')

        # 1. FR_INSEE: page 1 has 25 companies (total_results=30, total_pages=2), page 2 shrinks to [] with total_results=25 -> keep page 1 rows!
        insee_page1 = [
            {'siren': f'{100000000 + i}', 'nature_juridique': '5710', 'nom_raison_sociale': f'Corp {i}'}
            for i in range(25)
        ]
        with patch.object(actor, '_lookup', side_effect=[
            {'results': insee_page1, 'total_results': 30, 'total_pages': 2},
            {'results': [], 'total_results': 25, 'total_pages': 1},
        ]):
            rows = actor.collect_records({'registry': 'FR_INSEE', 'query': 'corp', 'maxRecords': 40})
        self.assertEqual(len(rows), 25)
        self.assertEqual(rows[0]['entity_id'], '100000000')

        # Initial page (page == 1) with total_results > 0 and empty results MUST still fail closed!
        with patch.object(actor, '_lookup', return_value={'results': [], 'total_results': 10, 'total_pages': 1}):
            with self.assertRaises(actor.SourceError):
                actor.collect_records({'registry': 'FR_INSEE', 'query': 'corp', 'maxRecords': 20})

        # 2. FR_BODACC: offset 0 has 50 notices (20 corporate 'pm' + 30 individual 'pp', total_count=75) so it must paginate to offset 50;
        # offset 50 shrinks to [] with total_count=50 -> break cleanly keeping the 20 corporate rows!
        bodacc_page1 = [
            {
                'id': f'B-{i}',
                'listepersonnes': {'personne': [{
                    'typePersonne': 'pm' if i < 20 else 'pp',
                    'denomination': f'Firm {i}',
                    'numeroImmatriculation': {'numeroIdentification': f'{200000000 + i}'},
                }]},
            }
            for i in range(50)
        ]
        with patch.object(actor, '_lookup', side_effect=[
            {'results': bodacc_page1, 'total_count': 75},
            {'results': [], 'total_count': 50},
        ]) as bodacc_lookup:
            b_rows = actor.collect_records({'registry': 'FR_BODACC', 'query': 'firm', 'maxRecords': 40})
        self.assertEqual(bodacc_lookup.call_count, 2)
        self.assertEqual(len(b_rows), 20)

        # Initial offset (offset == 0) with total_count > 0 and empty results MUST still fail closed!
        with patch.object(actor, '_lookup', return_value={'results': [], 'total_count': 5}):
            with self.assertRaises(actor.SourceError):
                actor.collect_records({'registry': 'FR_BODACC', 'query': 'firm', 'maxRecords': 20})

    def test_kalshi_rejects_double_dot_tickers_and_series(self):
        actor, cfg = load('kalshi-lip-intelligence')
        now = datetime.now(timezone.utc)
        base = {
            'incentive_type': 'liquidity',
            'period_reward': 2_000_000,
            'target_size': 100,
            'discount_factor_bps': 5000,
            'start_date': (now - timedelta(days=1)).isoformat(),
            'end_date': (now + timedelta(days=1)).isoformat(),
        }
        for bad_ticker, bad_series in (
            ('KX..BTC', 'KXBTC'),
            ('KXBTC..', 'KXBTC'),
            ('KXBTC-1', 'KX..SER'),
            ('KXBTC-1', 'SER..'),
            ('..', 'KXBTC'),
        ):
            with self.subTest(ticker=bad_ticker, series=bad_series):
                self.assertIsNone(actor.program_data({**base, 'market_ticker': bad_ticker, 'series_ticker': bad_series}, now))
                self.assertFalse(actor._valid_kalshi_id(bad_ticker if '..' in bad_ticker else bad_series))
        # Positive control: single dot remains allowed.
        ok = actor.program_data({**base, 'market_ticker': 'KX.BTC-1', 'series_ticker': 'KX.BTC'}, now)
        self.assertIsNotNone(ok)
        self.assertEqual(ok['ticker'], 'KX.BTC-1')

        # Defense-in-depth in collect_records: even if discover() were injected with '..' ids, no HTTP request is made.
        bad_row = {
            'ticker': 'BAD..TICKER', 'series': 'BAD..SERIES', 'program_id': '1',
            'daily_pool_usd': 50.0, 'hours_remaining': 24.0, 'period_reward_usd': 50.0,
            'end_date': (now + timedelta(days=1)).isoformat(), 'target_size': 100.0,
            'discount_factor': 0.5, 'account_cap_period_usd': None,
        }
        with patch.object(actor, 'discover', return_value=([bad_row], False)), \
             patch.object(actor, 'get_json', side_effect=AssertionError('must not fetch double-dot Kalshi id')):
            with self.assertRaises(RuntimeError):
                actor.collect_records({**cfg, 'onlyZeroMakerFee': False})

    def test_twse_lowercased_company_code_matches_parse_symbols(self):
        actor, _ = load('taiwan-semiconductor-monthly-revenue')
        company_lower = {
            '公司代號': '2881a',
            '資料年月': '11502',
            '公司名稱': '富邦特',
            '營業收入-當月營收': '25,000',
            '營業收入-上月比較增減(%)': '5.5',
        }
        with patch.object(actor, 'get_json', return_value=[company_lower]):
            rows = actor.collect_records({'symbols': ['2881a'], 'maxRecords': 10})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['company_code'], '2881A')
        self.assertEqual(rows[0]['ticker'], '2881A.TW')
        self.assertEqual(rows[0]['monthly_revenue_twd_thousands'], 25000)
