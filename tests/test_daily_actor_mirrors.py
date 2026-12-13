"""Exercise public feed settings with synthetic source responses. Network and billing are disabled."""
import ast
import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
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
