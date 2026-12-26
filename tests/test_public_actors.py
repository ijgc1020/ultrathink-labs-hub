"""Consumer regression checks. No network, SDK installation, credentials or billing needed."""
from datetime import datetime, timedelta, timezone
import asyncio
import gzip
import importlib.util
import io
from email.message import Message
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
ACTORS = ROOT / 'actors' if (ROOT/'actors').exists() else ROOT.parent / 'apify_actors'


def load(slug):
    path = ACTORS/slug/'src/main.py'
    spec = importlib.util.spec_from_file_location(slug.replace('-', '_'), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Offline(unittest.TestCase):
    def setUp(self):
        for name in ('socket.create_connection', 'socket.getaddrinfo', 'urllib.request.urlopen'):
            blocker = patch(name, side_effect=AssertionError('Unexpected network operation'))
            blocker.start()
            self.addCleanup(blocker.stop)


class RecallCases(Offline):
    actor = load('eu-ctis-global-recalls-radar')
    code = '4335619209497'

    def check_feed(self, results, gtin=code):
        with patch.object(self.actor, '_get', return_value={'results':results}) as request:
            rows = self.actor.collect_records(dict(mode='GLOBAL_RECALLS',gtin=gtin,keyword='ignored'))
        self.assertEqual(request.call_count,1)
        where = parse_qs(urlsplit(request.call_args.args[0]).query)['where']
        self.assertEqual(where,[f'search(identification_produits,"{gtin}")'])
        return rows

    def test_code_before_dollar_with_multiple_entries(self):
        row={'numero_fiche':'x', 'identification_produits':['01234567$lot 1',f' {self.code} $B$2025',self.code]}
        rows=self.check_feed([row,row])
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['gtins'],['01234567',self.code])
        self.assertEqual(rows[0]['gtin_or_status'],self.code)
        self.assertEqual(rows[0]['record_id'],'x')

    def test_ignore_substrings_and_lot_numbers(self):
        self.assertEqual(self.check_feed([{'identification_produits':[f'01234567-{self.code}',
                        f'9{self.code}$batch','01234567$'+self.code]}]),[])

    def test_code_lengths(self):
        for code in ('00000001','000000000001','0000000000001','00000000000001'):
            with self.subTest(code=code):
                self.assertEqual(self.check_feed([{'identification_produits':code+'$X'}],code)[0]['gtins'],[code])

    def test_legacy_single_gtin(self):
        self.assertEqual(self.check_feed([{'gtin':self.code}])[0]['gtins'],[self.code])

    def test_reject_partial_codes_before_network(self):
        for code in ('1234','12345ABC678','123456789','123456789012345'):
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.actor.collect_records(dict(mode='GLOBAL_RECALLS',gtin=code))

    def test_unavailable_source_not_reported_as_no_match(self):
        with patch.object(self.actor,'_get',side_effect=OSError()), self.assertRaises(RuntimeError):
            self.actor.collect_records(dict(mode='GLOBAL_RECALLS',gtin=self.code))

    def test_ctis_pagination_dedup_schema_and_outage(self):
        page1 = [{'ctNumber': f'2026-5000{i:02d}-00', 'ctTitle': f'Trial {i}', 'sponsor': 'EU Lab', 'conditions': 'Oncology', 'ctStatus': 4, 'startDateEU': '2026-12-01'} for i in range(30)]
        page2 = [page1[0], {'ctNumber': '2026-500099-00', 'ctTitle': 'Trial 99', 'sponsor': 'EU Lab', 'conditions': 'Oncology', 'ctStatus': 4, 'startDateEU': '2026-12-02'}]
        with patch.object(self.actor, '_get', side_effect=[{'data': page1}, {'data': page2}]) as req:
            rows = self.actor.collect_records(dict(mode='EU_CTIS_TRIALS', keyword='oncology', maxRecords=35))
        self.assertEqual(len(rows), 31)
        self.assertEqual([c.args[1]['pagination'] for c in req.call_args_list], [{'page': 1, 'size': 30}, {'page': 2, 'size': 30}])
        for field in ('timestamp_utc', 'record_id', 'entity_or_brand', 'published_or_start', 'details'):
            self.assertIn(field, rows[0])
        self.assertEqual(rows[-1]['record_id'], '2026-500099-00')
        with patch.object(self.actor, '_get', side_effect=OSError()), self.assertRaises(RuntimeError):
            self.actor.collect_records(dict(mode='EU_CTIS_TRIALS', keyword='oncology'))

    def test_rasff_xml_bomb_and_doctype_rejected(self):
        payloads = [
            '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><rss><channel></channel></rss>',
            '<!doctype html><html></html>',
            '<!ENTITY xxe SYSTEM "file:///etc/passwd"><rss><channel></channel></rss>',
            '<!  entity test "boom"><rss><channel></channel></rss>',
        ]
        for bad_xml in payloads:
            with self.subTest(xml=bad_xml[:40]), self.assertRaises(ValueError):
                self.actor._rasff_records(bad_xml, '', '2026-12-21T00:00:00Z')

        valid_rss = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0"><channel><item>'
            '<title><![CDATA[Recall alert: Organic spice mix]]></title>'
            '<link>https://webgate.ec.europa.eu/rasff-window/screen/notification/123456</link>'
            '<pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate>'
            '</item></channel></rss>'
        )
        rows = self.actor._rasff_records(valid_rss, 'spice', '2026-12-21T12:00:00Z')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['reference'], '123456')

    def test_all_actors_reject_non_https_urls_before_network(self):
        import urllib.request
        actor_callers = [
            ('ats-direct-jobs-api', lambda m, u: m.get_json(u)),
            ('biotech-fda-catalyst-radar', lambda m, u: m._request(u)),
            ('defi-liquidation-radar', lambda m, u: m.request_text(u)),
            ('eu-ctis-global-recalls-radar', lambda m, u: m._get(u)),
            ('eu-latam-kyb-company-registry', lambda m, u: m._request(u)),
            ('eu-ted-procurement-tenders', lambda m, u: m._fetch(urllib.request.Request(u))),
            ('kalshi-lip-intelligence', lambda m, u: m.request_text(u)),
            ('openfda-drug-device-recalls', lambda m, u: m._request(u)),
            ('taiwan-semiconductor-monthly-revenue', lambda m, u: m.request_text(u)),
        ]
        bad_urls = [
            'file:///etc/passwd',
            'http://example.com/data.json',
            'ftp://example.com/a',
            'https://',
            'https://user:pass@example.com/data.json',
            'https://localhost/secret',
            'https://service.local/secret',
            'https://metadata.google.internal/computeMetadata/v1/',
            'https://metadata.azure.com/metadata/instance',
            'https://service.intranet/secret',
            'https://internal.corp/secret',
            'https://127.0.0.1/admin',
            'https://10.0.0.1/internal',
            'https://172.16.0.1/internal',
            'https://192.168.1.1/internal',
            'https://169.254.169.254/latest/meta-data',
            'https://[::1]/admin',
            'https://[fc00::1]/internal',
            'https://[fe80::1]/link',
            'https://[2606:4700::1%25eth0]/zone-id',
            'https://metadata/',
            'https://metadata./',
            'https://intranet/secret',
            'https://redis/',
        ]
        for slug, invoke in actor_callers:
            mod = load(slug)
            for bad_url in bad_urls:
                with self.subTest(actor=slug, url=bad_url), self.assertRaises(ValueError):
                    invoke(mod, bad_url)

    def test_all_actors_assert_https_rejects_single_label_hosts(self):
        slugs = [
            'ats-direct-jobs-api',
            'biotech-fda-catalyst-radar',
            'defi-liquidation-radar',
            'eu-ctis-global-recalls-radar',
            'eu-latam-kyb-company-registry',
            'eu-ted-procurement-tenders',
            'kalshi-lip-intelligence',
            'openfda-drug-device-recalls',
            'taiwan-semiconductor-monthly-revenue',
        ]
        for slug in slugs:
            mod = load(slug)
            for url in ('https://metadata/', 'https://metadata./', 'https://intranet/secret', 'https://redis/'):
                with self.subTest(actor=slug, url=url), self.assertRaisesRegex(ValueError, 'single-label'):
                    mod._assert_https(url, allowed_hosts=None)

    def test_all_actors_assert_https_rejects_cloud_and_corporate_denylist_hosts(self):
        slugs = [
            'ats-direct-jobs-api',
            'biotech-fda-catalyst-radar',
            'defi-liquidation-radar',
            'eu-ctis-global-recalls-radar',
            'eu-latam-kyb-company-registry',
            'eu-ted-procurement-tenders',
            'kalshi-lip-intelligence',
            'openfda-drug-device-recalls',
            'taiwan-semiconductor-monthly-revenue',
        ]
        for slug in slugs:
            mod = load(slug)
            for url in (
                'https://metadata.azure.com/metadata/instance',
                'https://service.intranet/secret',
                'https://internal.corp/secret',
            ):
                with self.subTest(actor=slug, url=url), self.assertRaisesRegex(ValueError, 'Blocked disallowed host'):
                    mod._assert_https(url, allowed_hosts=None)

    def test_all_actors_block_unsafe_redirects_before_second_socket_open(self):
        import urllib.request
        import urllib.response

        actor_callers = [
            ('ats-direct-jobs-api', lambda m, u: m.get_json(u)),
            ('biotech-fda-catalyst-radar', lambda m, u: m._request(u)),
            ('defi-liquidation-radar', lambda m, u: m.request_text(u)),
            ('eu-ctis-global-recalls-radar', lambda m, u: m._get(u)),
            ('eu-latam-kyb-company-registry', lambda m, u: m._request(u)),
            ('eu-ted-procurement-tenders', lambda m, u: m._fetch(urllib.request.Request(u))),
            ('kalshi-lip-intelligence', lambda m, u: m.request_text(u)),
            ('openfda-drug-device-recalls', lambda m, u: m._request(u)),
            ('taiwan-semiconductor-monthly-revenue', lambda m, u: m.request_text(u)),
        ]
        redirect_targets = [
            'http://169.254.169.254/latest/meta-data',
            'http://127.0.0.1/',
            'https://169.254.169.254/latest/meta-data',
            'https://127.0.0.1/',
            'https://metadata.google.internal/computeMetadata/v1/',
            'https://metadata.azure.com/metadata/instance',
            'https://service.intranet/secret',
            'https://internal.corp/secret',
            'https://[::1]/',
            'https://user:pass@example.com/secret',
            'https://127.0.0.1.nip.io/',
            'https://169.254.169.254.sslip.io/',
            'https://localtest.me/',
            'https://app.lvh.me/',
            'https://x.vcap.me/',
            'https://127.0.0.1.traefik.me/',
            'https://app.localho.st/',
            'https://example.com:8443/internal',
            'https://evil.example/steal',
            'https://127.0.0.1.traefik.me/',
            'https://localho.st/',
            'https://127.0.0.1\\foo/',
            'https://example.com:/x',
        ]
        for slug, invoke in actor_callers:
            mod = load(slug)
            start_url = f'https://{sorted(mod.ALLOWED_HOSTS)[0]}/api/data'
            for location in redirect_targets:
                with self.subTest(actor=slug, location=location):
                    opened_urls = []
                    closed_streams = []

                    def fake_https_open(handler_self, req, _loc=location, _opened=opened_urls, _closed=closed_streams):
                        _opened.append(req.full_url)
                        hdrs = Message()
                        hdrs['Location'] = _loc
                        stream = io.BytesIO(b'')
                        _closed.append(stream)
                        resp = urllib.response.addinfourl(stream, hdrs, req.full_url, code=302)
                        resp.msg = 'Found'
                        return resp

                    def forbid_http_open(handler_self, req, _opened=opened_urls):
                        _opened.append(req.full_url)
                        raise AssertionError(f'Redirect followed over HTTP to {req.full_url}')

                    with patch.object(urllib.request.HTTPSHandler, 'https_open', fake_https_open), \
                         patch.object(urllib.request.HTTPHandler, 'http_open', forbid_http_open):
                        with self.assertRaises(ValueError):
                            invoke(mod, start_url)
                    self.assertEqual(len(opened_urls), 1, f'{slug} opened a second socket for {location}: {opened_urls}')
                    self.assertTrue(closed_streams[0].closed, f'{slug} leaked 302 stream for {location}')

    def test_all_actors_enforce_200_reject_content_range_and_close_httperror(self):
        import urllib.error
        import urllib.request

        actor_specs = [
            ('ats-direct-jobs-api', lambda m, u: m.get_json(u), ValueError),
            ('biotech-fda-catalyst-radar', lambda m, u: m._request(u), RuntimeError),
            ('defi-liquidation-radar', lambda m, u: m.request_text(u), RuntimeError),
            ('eu-ctis-global-recalls-radar', lambda m, u: m._get(u), ValueError),
            ('eu-latam-kyb-company-registry', lambda m, u: m._request(u), RuntimeError),
            ('eu-ted-procurement-tenders', lambda m, u: m._fetch(urllib.request.Request(u)), ValueError),
            ('kalshi-lip-intelligence', lambda m, u: m.request_text(u), RuntimeError),
            ('openfda-drug-device-recalls', lambda m, u: m._request(u), RuntimeError),
            ('taiwan-semiconductor-monthly-revenue', lambda m, u: m.request_text(u), RuntimeError),
        ]

        def make_resp(url, status=200, body=b'{}', headers=None):
            hdrs = Message()
            for k, v in (headers or {}).items():
                hdrs[k] = v
            resp = Mock()
            resp.status = status
            resp.getcode = Mock(return_value=status)
            resp.geturl = Mock(return_value=url)
            resp.headers = hdrs
            resp.read.side_effect = io.BytesIO(body).read
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=False)
            return resp

        bomb = gzip.compress(b'0' * (12_000_000 + 4096))
        self.assertLess(len(bomb), 150_000)
        empty_member = gzip.compress(b'')
        many_members = empty_member * 65

        for slug, invoke, exc_type in actor_specs:
            mod = load(slug)
            start_url = f'https://{sorted(mod.ALLOWED_HOSTS)[0]}/api/data'
            with self.subTest(actor=slug, case='204'):
                with patch.object(urllib.request.OpenerDirector, 'open', return_value=make_resp(start_url, status=204, body=b'')):
                    with self.assertRaises(exc_type):
                        invoke(mod, start_url)
            with self.subTest(actor=slug, case='206-content-range'):
                with patch.object(
                    urllib.request.OpenerDirector,
                    'open',
                    return_value=make_resp(start_url, status=206, body=b'{}', headers={'Content-Range': 'bytes 0-1/10'}),
                ):
                    with self.assertRaises(exc_type):
                        invoke(mod, start_url)
            with self.subTest(actor=slug, case='200-content-range'):
                with patch.object(
                    urllib.request.OpenerDirector,
                    'open',
                    return_value=make_resp(start_url, status=200, body=b'{}', headers={'Content-Range': 'bytes 0-1/10'}),
                ):
                    with self.assertRaises(exc_type):
                        invoke(mod, start_url)
            with self.subTest(actor=slug, case='httperror-closed'):
                fp = io.BytesIO(b'error')
                http_err = urllib.error.HTTPError(start_url, 400, 'Bad Request', Message(), fp)
                with patch.object(urllib.request.OpenerDirector, 'open', side_effect=http_err):
                    with self.assertRaises((urllib.error.HTTPError, RuntimeError)):
                        invoke(mod, start_url)
                self.assertTrue(fp.closed, f'{slug} did not close HTTPError body stream')
            with self.subTest(actor=slug, case='gzip-bomb-and-empty-and-member-cap'):
                with self.assertRaises((ValueError, RuntimeError)):
                    mod._gunzip_bounded(b'', 1024)
                with self.assertRaises((ValueError, RuntimeError)):
                    mod._gunzip_bounded(many_members, 1024)
                with patch.object(
                    urllib.request.OpenerDirector,
                    'open',
                    return_value=make_resp(start_url, status=200, body=bomb, headers={'Content-Encoding': 'gzip'}),
                ):
                    with self.assertRaises((ValueError, RuntimeError)):
                        invoke(mod, start_url)

    def test_all_actors_gunzip_bounded_enforces_limit_member_cap_and_eof(self):
        actor_specs = [
            ('ats-direct-jobs-api', ValueError, ValueError, ValueError),
            ('biotech-fda-catalyst-radar', 'SourceError', 'SourceError', 'SourceError'),
            ('defi-liquidation-radar', RuntimeError, ValueError, RuntimeError),
            ('eu-ctis-global-recalls-radar', ValueError, ValueError, ValueError),
            ('eu-latam-kyb-company-registry', 'SourceError', 'SourceError', 'SourceError'),
            ('openfda-drug-device-recalls', 'SourceError', 'SourceError', 'SourceError'),
            ('taiwan-semiconductor-monthly-revenue', RuntimeError, ValueError, RuntimeError),
            ('eu-ted-procurement-tenders', ValueError, ValueError, ValueError),
            ('kalshi-lip-intelligence', RuntimeError, ValueError, RuntimeError),
        ]
        discovered = sorted(p.parent.parent.name for p in ACTORS.glob('*/src/main.py'))
        self.assertEqual(discovered, sorted(slug for slug, *_ in actor_specs))

        bomb_10mb = gzip.compress(b'\x00' * (10 * 1024 * 1024))
        self.assertLess(len(bomb_10mb), 20_000)
        exact_limit = gzip.compress(b'A' * 1024)
        over_by_one = gzip.compress(b'A' * 1025)
        members_64 = gzip.compress(b'') * 64
        members_65 = gzip.compress(b'') * 65
        truncated = gzip.compress(b'{"ok":true}')[:-6]
        part1 = b'{"member":1,"ok":true}\n'
        part2 = b'{"member":2,"ok":true}\n'
        multi_member = gzip.compress(part1) + gzip.compress(part2)

        def resolve_exc(mod, spec):
            return getattr(mod, spec) if isinstance(spec, str) else spec

        for slug, bomb_spec, member_spec, trunc_spec in actor_specs:
            mod = load(slug)
            gunzip = mod._gunzip_bounded
            bomb_exc = resolve_exc(mod, bomb_spec)
            member_exc = resolve_exc(mod, member_spec)
            trunc_exc = resolve_exc(mod, trunc_spec)

            with self.subTest(actor=slug, case='10mb-gzip-bomb'):
                with self.assertRaisesRegex(bomb_exc, r'(?i)exceed'):
                    gunzip(bomb_10mb, 1024)
            with self.subTest(actor=slug, case='limit-boundary'):
                self.assertEqual(gunzip(exact_limit, 1024), b'A' * 1024)
                with self.assertRaisesRegex(bomb_exc, r'(?i)exceed'):
                    gunzip(over_by_one, 1024)
            with self.subTest(actor=slug, case='65-gzip-members'):
                self.assertEqual(gunzip(members_64, 1024), b'')
                with self.assertRaisesRegex(member_exc, r'member limit'):
                    gunzip(members_65, 1024)
            with self.subTest(actor=slug, case='truncated-gzip-stream'):
                with self.assertRaisesRegex(trunc_exc, r'(?i)truncated'):
                    gunzip(truncated, 1024)
            with self.subTest(actor=slug, case='valid-multi-member-positive-control'):
                self.assertEqual(gunzip(multi_member, 1024), part1 + part2)

    def test_all_actors_handle_non_ascii_unicode_digit_content_length(self):
        import urllib.request

        self.assertTrue('\u00b2'.isdigit())
        actor_specs = [
            ('ats-direct-jobs-api', lambda m, u: m.get_json(u), {'ok': True}, ValueError),
            ('biotech-fda-catalyst-radar', lambda m, u: m._request(u), {'ok': True}, RuntimeError),
            ('defi-liquidation-radar', lambda m, u: m.request_text(u), '{"ok":true}', RuntimeError),
            ('eu-ctis-global-recalls-radar', lambda m, u: m._get(u), {'ok': True}, ValueError),
            ('eu-latam-kyb-company-registry', lambda m, u: m._request(u), {'ok': True}, RuntimeError),
            ('eu-ted-procurement-tenders', lambda m, u: m._fetch(urllib.request.Request(u)), {'ok': True}, ValueError),
            ('kalshi-lip-intelligence', lambda m, u: m.request_text(u), '{"ok":true}', RuntimeError),
            ('openfda-drug-device-recalls', lambda m, u: m._request(u), {'ok': True}, RuntimeError),
        ]

        def make_resp(url, content_length, body=b'{"ok":true}'):
            hdrs = Message()
            hdrs['Content-Length'] = content_length
            resp = Mock()
            resp.status = 200
            resp.getcode = Mock(return_value=200)
            resp.geturl = Mock(return_value=url)
            resp.headers = hdrs
            resp.read.side_effect = io.BytesIO(body).read
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=False)
            return resp

        for slug, invoke, _expected, limit_exc in actor_specs:
            mod = load(slug)
            start_url = f'https://{sorted(mod.ALLOWED_HOSTS)[0]}/api/data'
            # RFC 9110 §8.6 / §6.3: non-ASCII Content-Length (e.g. U+00B2) MUST be rejected fail-closed before reading.
            with self.subTest(actor=slug, case='superscript-2-rejected-before-read'):
                resp = make_resp(start_url, '\u00b2')
                with patch.object(urllib.request.OpenerDirector, 'open', return_value=resp):
                    with self.assertRaises(limit_exc):
                        invoke(mod, start_url)
                resp.read.assert_not_called()
            with self.subTest(actor=slug, case='ascii-oversize-rejected-before-read'):
                resp = make_resp(start_url, '999999999')
                with patch.object(urllib.request.OpenerDirector, 'open', return_value=resp):
                    with self.assertRaises(limit_exc):
                        invoke(mod, start_url)
                resp.read.assert_not_called()

        twse = load('taiwan-semiconductor-monthly-revenue')
        twse_url = f'https://{sorted(twse.ALLOWED_HOSTS)[0]}/api/data'
        with self.subTest(actor='taiwan-semiconductor-monthly-revenue', case='superscript-2-rejected-before-read'):
            resp = make_resp(twse_url, '\u00b2')
            with patch.object(urllib.request.OpenerDirector, 'open', return_value=resp):
                with self.assertRaisesRegex(RuntimeError, 'unexpected response length'):
                    twse.request_text(twse_url)
            resp.read.assert_not_called()


class RecallBillingCases(Offline):
    actor=load('eu-ctis-global-recalls-radar')

    def sdk(self, remaining):
        sdk = Mock()
        budget = sdk.get_charging_manager.return_value
        budget.calculate_max_event_charge_count_within_limit.return_value = remaining
        sdk.push_data = AsyncMock(return_value=SimpleNamespace(charged_count=remaining,
                                                               event_charge_limit_reached=True))
        sdk.charge = AsyncMock(side_effect=AssertionError('No separate charge is allowed'))
        return sdk

    def test_final_paid_event_is_written_once(self):
        sdk = self.sdk(1)
        rows = [{'reference':'A'},{'reference':'B'}]
        self.assertEqual(asyncio.run(self.actor._publish(sdk, rows)), (1,True))
        sdk.push_data.assert_awaited_once_with(rows[:1], charged_event_name='regulatory-alert')
        sdk.charge.assert_not_awaited()
        self.assertEqual(self.actor.FREE_CAP,20)

    def test_dataset_error_never_falls_back_to_an_unbilled_write(self):
        sdk = self.sdk(1)
        sdk.push_data.side_effect = OSError('Simulated write failed')
        with self.assertRaises(OSError):
            asyncio.run(self.actor._publish(sdk, [{'reference':'A'}]))
        sdk.push_data.assert_awaited_once()
        sdk.charge.assert_not_awaited()

    def test_zero_budget_never_writes_or_charges(self):
        sdk = self.sdk(0)
        self.assertEqual(asyncio.run(self.actor._publish(sdk, [{'reference':'A'}])), (0,True))
        sdk.push_data.assert_not_awaited()
        sdk.charge.assert_not_awaited()

    def test_unexpected_count_aborts_before_more_publication(self):
        sdk = self.sdk(5)
        sdk.push_data.return_value = SimpleNamespace(charged_count=0, event_charge_limit_reached=False)
        with self.assertRaises(RuntimeError):
            asyncio.run(self.actor._publish(sdk, [{'reference':'A'}]*10))
        sdk.push_data.assert_awaited_once()
        sdk.charge.assert_not_awaited()


class HiringCases(Offline):
    actor=load('ats-direct-jobs-api')

    def test_remote_flags(self):
        for location in ('Hybrid / Remote','Non-remote','on-site (remote possible)','Not remote','Remoteville'):
            self.assertFalse(self.actor._remote(location))
        self.assertTrue(self.actor._remote('Remote (Europe)'))
        self.assertFalse(self.actor._remote('Remote','hybrid'))

    def test_companies_unique_proper_case_and_matching(self):
        jobs=[{'id':'1','title':'Manager'}, {'id':'2','title':'Data Engineer','isRemote':False,'location':'Remote'},
              {'id':'3','title':'Senior Engineer','isRemote':True},{'id':'3','title':'Senior Engineer','isRemote':True}]
        with patch.object(self.actor,'get_json', return_value={'jobs':jobs}) as request:
            rows=self.actor.collect_records({'companies':['ashby:ACorp','ashby:ACorp'],'remoteOnly':True,
                                             'titleKeywords':['engineer']})
        request.assert_called_once()
        self.assertTrue(request.call_args.args[0].endswith('/ACorp'))
        self.assertEqual([row['job_id'] for row in rows],['3'])

    def test_source_precedence_and_malformed_timestamp(self):
        with patch.object(self.actor,'get_json', return_value=[{'id':1,'createdAt':'invalid'}]):
            self.assertEqual(self.actor.fetch_lever('company','now')[0]['published_at'],'')
        with patch.object(self.actor,'get_json', return_value={'jobs':[{'id':2,'first_published':'first','updated_at':'next'}]}):
            self.assertEqual(self.actor.fetch_greenhouse('company','now')[0]['published_at'],'first')

    def test_invalid_provider_and_empty_boards(self):
        for companies in (['badprefix:example'],['https://example.com'],[]):
            with self.assertRaises(ValueError):
                self.actor.collect_records({'companies':companies})

    def test_gzip_and_corrupt_gzip_degradation(self):
        def fake_resp(body: bytes, encoding: str = 'gzip'):
            hdrs = Message()
            if encoding:
                hdrs['Content-Encoding'] = encoding
            resp = Mock()
            resp.status = 200
            resp.getcode = Mock(return_value=200)
            resp.geturl = Mock(return_value='https://boards-api.greenhouse.io/v1/boards/acme/jobs')
            resp.headers = hdrs
            resp.read.side_effect = io.BytesIO(body).read
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=False)
            return resp

        valid_gz = gzip.compress(json.dumps({'jobs': [{'id': 'g1', 'title': 'Staff Engineer', 'location': {'name': 'Remote'}}]}).encode())
        with patch('urllib.request.OpenerDirector.open', return_value=fake_resp(valid_gz)):
            rows = self.actor.collect_records({'companies': ['greenhouse:acme']})
        self.assertEqual([r['job_id'] for r in rows], ['g1'])

        with patch('urllib.request.OpenerDirector.open', return_value=fake_resp(b'not-a-valid-gzip-stream')):
            with self.assertRaisesRegex(ValueError, 'invalid gzip stream'):
                self.actor.get_json('https://boards-api.greenhouse.io/v1/boards/acme/jobs')
            self.assertEqual(self.actor.collect_records({'companies': ['greenhouse:acme']}), [])


class TenderCases(Offline):
    actor=load('eu-ted-procurement-tenders')
    now=datetime.now(timezone.utc)

    def test_date_and_keyword_filter_uk(self):
        new={'date':self.now.isoformat(),'id':'1','tender':{'description':'Solar panels'}}
        old={**new,'date':(self.now-timedelta(days=3)).isoformat(),'id':'2'}
        unrelated={**new,'tender':{'title':'Office chairs'},'id':'3'}
        with patch.object(self.actor,'_fetch',side_effect=[{'notices':[]},{'releases':[new,new,old,unrelated]}]):
            rows=self.actor.collect_records({'daysBack':2,'keyword':'solar'})
        self.assertEqual([row['publication_number'] for row in rows],['1'])

    def test_ted_pagination_and_list_titles(self):
        values=[{'publication-number':str(i),'publication-date':self.now.date().isoformat(),
                 'notice-title':[{'eng':['Roof repair']}]} for i in range(51)]
        with patch.object(self.actor,'_fetch',side_effect=[{'notices':values[:50]},{'notices':values[50:]}]) as request:
            rows=self.actor.collect_records({'includeUkFindATender':False,'maxNotices':51})
        self.assertEqual(len(rows),51)
        self.assertEqual(rows[0]['title'],'Roof repair')
        queries=[json.loads(call.args[0].data) for call in request.call_args_list]
        self.assertEqual([(q['page'],q['limit']) for q in queries],[(1,50),(2,50)])

    def test_missing_portal_is_visible(self):
        with patch.object(self.actor,'_fetch',side_effect=[OSError(),{'releases':[{'id':'x','date':self.now.isoformat()}]}]):
            rows=self.actor.collect_records({})
        self.assertEqual(rows[0]['unavailable_sources'],['EU TED'])
        with patch.object(self.actor,'_fetch',side_effect=OSError()),self.assertRaises(RuntimeError):
            self.actor.collect_records({})

    def test_bad_country(self):
        with self.assertRaises(ValueError):
            self.actor.collect_records({'countries':['DE']})

    def test_gzip_and_corrupt_gzip_degradation(self):
        def fake_resp(body: bytes, encoding: str = 'gzip'):
            hdrs = Message()
            if encoding:
                hdrs['Content-Encoding'] = encoding
            resp = Mock()
            resp.status = 200
            resp.getcode = Mock(return_value=200)
            resp.geturl = Mock(return_value='https://api.ted.europa.eu/v3/notices/search')
            resp.headers = hdrs
            resp.read.side_effect = io.BytesIO(body).read
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=False)
            return resp

        uk_gz = gzip.compress(json.dumps({'releases': [{'id': 'uk-1', 'date': self.now.isoformat(), 'tender': {'title': 'Cloud Platform'}}]}).encode())
        with patch('urllib.request.OpenerDirector.open', side_effect=[fake_resp(b'corrupt-gzip-bytes'), fake_resp(uk_gz)]):
            rows = self.actor.collect_records({'daysBack': 2, 'keyword': 'cloud'})
        self.assertEqual([r['publication_number'] for r in rows], ['uk-1'])
        self.assertEqual(rows[0]['unavailable_sources'], ['EU TED'])

        with patch('urllib.request.OpenerDirector.open', side_effect=[fake_resp(b'corrupt'), fake_resp(b'corrupt')]):
            with self.assertRaises(RuntimeError):
                self.actor.collect_records({'daysBack': 2})


class OmegaV4ActorSecurityTests(unittest.TestCase):
    def test_all_nine_actors_block_trailing_double_dot_and_non_global_ips(self):
        actor_dirs = sorted(ACTORS.glob('*/src/main.py'))
        self.assertEqual(len(actor_dirs), 9)
        for main_py in actor_dirs:
            slug = main_py.parent.parent.name
            mod = load(slug)
            allowed = sorted(mod.ALLOWED_HOSTS)[0]
            # Positive control: standard host and single FQDN trailing dot remain valid.
            self.assertEqual(
                mod._assert_https(f'https://{allowed}/v1', allowed_hosts=mod.ALLOWED_HOSTS),
                f'https://{allowed}/v1',
            )
            self.assertEqual(
                mod._assert_https(f'https://{allowed}./v1', allowed_hosts=mod.ALLOWED_HOSTS),
                f'https://{allowed}./v1',
            )
            for bad, use_allowlist in (
                (f'https://{allowed}../', True),
                (f'https://{allowed}../v1', True),
                (f'https://{allowed}.../v1', True),
                ('https://example.com../', False),
                ('https://example.com../v1', False),
                ('https://./', False),
                ('https://[fec0::1]/', False),
                ('https://[2001:20::1]/', False),
                ('https://192.88.99.1/', False),
            ):
                with self.subTest(actor=slug, bad=bad):
                    with self.assertRaises(ValueError, msg=f'{slug} must block {bad}') as ctx:
                        mod._assert_https(bad, allowed_hosts=mod.ALLOWED_HOSTS if use_allowlist else None)
                    self.assertIsInstance(ctx.exception, mod._BlockedUrlError)

    def test_kalshi_actor_uses_canonical_elections_api_host(self):
        mod = load('kalshi-lip-intelligence')
        self.assertEqual(mod.KALSHI, 'https://api.elections.kalshi.com/trade-api/v2')
        self.assertIn('api.elections.kalshi.com', mod.ALLOWED_HOSTS)
        self.assertIn('external-api.kalshi.com', mod.ALLOWED_HOSTS)
        self.assertEqual(
            mod._assert_https('https://api.elections.kalshi.com/trade-api/v2/incentive_programs', allowed_hosts=mod.ALLOWED_HOSTS),
            'https://api.elections.kalshi.com/trade-api/v2/incentive_programs',
        )

    def test_taiwan_actor_rejects_oversized_content_length_before_reading(self):
        mod = load('taiwan-semiconductor-monthly-revenue')
        hdrs = Message()
        hdrs['Content-Length'] = '50000000'
        resp = Mock()
        resp.status = 200
        resp.getcode = Mock(return_value=200)
        resp.geturl = Mock(return_value='https://openapi.twse.com.tw/v1/opendata/t187ap05_L')
        resp.headers = hdrs
        resp.read = Mock(side_effect=AssertionError('must reject oversized Content-Length before calling read()'))
        resp.__enter__ = Mock(return_value=resp)
        resp.__exit__ = Mock(return_value=False)
        with patch('urllib.request.OpenerDirector.open', return_value=resp):
            with self.assertRaises(RuntimeError):
                mod.request_text('https://openapi.twse.com.tw/v1/opendata/t187ap05_L', limit=1024)
        resp.read.assert_not_called()

    def test_all_nine_actors_reject_conflicting_duplicate_and_truncated_content_length(self):
        import urllib.request
        actor_specs = [
            ('ats-direct-jobs-api', lambda m, u: m.get_json(u), {'ok': True}, ValueError),
            ('biotech-fda-catalyst-radar', lambda m, u: m._request(u), {'ok': True}, RuntimeError),
            ('defi-liquidation-radar', lambda m, u: m.request_text(u), '{"ok":true}', RuntimeError),
            ('eu-ctis-global-recalls-radar', lambda m, u: m._get(u), {'ok': True}, ValueError),
            ('eu-latam-kyb-company-registry', lambda m, u: m._request(u), {'ok': True}, RuntimeError),
            ('eu-ted-procurement-tenders', lambda m, u: m._fetch(urllib.request.Request(u)), {'ok': True}, ValueError),
            ('kalshi-lip-intelligence', lambda m, u: m.request_text(u), '{"ok":true}', RuntimeError),
            ('openfda-drug-device-recalls', lambda m, u: m._request(u), {'ok': True}, RuntimeError),
            ('taiwan-semiconductor-monthly-revenue', lambda m, u: m.request_text(u), '{"ok":true}', RuntimeError),
        ]
        body = b'{"ok":true}'

        def make_multi_cl_resp(url, cl_values, payload=body):
            hdrs = Message()
            for v in cl_values:
                hdrs.add_header('Content-Length', v)
            resp = Mock()
            resp.status = 200
            resp.getcode = Mock(return_value=200)
            resp.geturl = Mock(return_value=url)
            resp.headers = hdrs
            resp.read = Mock(side_effect=io.BytesIO(payload).read)
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=False)
            return resp

        for slug, invoke, expected, err_cls in actor_specs:
            mod = load(slug)
            start_url = f'https://{sorted(mod.ALLOWED_HOSTS)[0]}/api/data'
            # 1) Conflicting duplicate Content-Length headers -> fail closed BEFORE read()
            with self.subTest(actor=slug, case='duplicate-conflicting-cl'):
                resp = make_multi_cl_resp(start_url, ['11', '99999999'])
                with patch.object(urllib.request.OpenerDirector, 'open', return_value=resp):
                    with self.assertRaises(err_cls):
                        invoke(mod, start_url)
                resp.read.assert_not_called()
            # 2) Comma-separated conflicting Content-Length -> fail closed BEFORE read()
            with self.subTest(actor=slug, case='comma-conflicting-cl'):
                resp = make_multi_cl_resp(start_url, ['11, 22'])
                with patch.object(urllib.request.OpenerDirector, 'open', return_value=resp):
                    with self.assertRaises(err_cls):
                        invoke(mod, start_url)
                resp.read.assert_not_called()
            # 2b) Blank / whitespace-only Content-Length (alone or paired with valid CL) -> fail closed BEFORE read()
            for blank_case, blank_hdrs in (
                ('blank-cl-only', ['   ']),
                ('blank-cl-duplicate', ['11', '   ']),
            ):
                with self.subTest(actor=slug, case=blank_case):
                    resp = make_multi_cl_resp(start_url, blank_hdrs)
                    with patch.object(urllib.request.OpenerDirector, 'open', return_value=resp):
                        with self.assertRaises(err_cls):
                            invoke(mod, start_url)
                    resp.read.assert_not_called()
            # 3) Truncated body (fewer bytes than declared Content-Length) -> fail closed
            with self.subTest(actor=slug, case='truncated-body-vs-cl'):
                resp = make_multi_cl_resp(start_url, ['50'])
                with patch.object(urllib.request.OpenerDirector, 'open', return_value=resp):
                    with self.assertRaises(err_cls):
                        invoke(mod, start_url)
            # 4) Positive control: identical duplicate Content-Length matching body length succeeds
            with self.subTest(actor=slug, case='identical-duplicate-cl-ok'):
                resp = make_multi_cl_resp(start_url, ['11', '11'])
                with patch.object(urllib.request.OpenerDirector, 'open', return_value=resp):
                    self.assertEqual(invoke(mod, start_url), expected)

    def test_all_nine_actors_block_rfc9602_rfc9637_and_rbndr_ssrf_targets(self):
        actor_dirs = sorted(ACTORS.glob('*/src/main.py'))
        self.assertEqual(len(actor_dirs), 9)
        for main_py in actor_dirs:
            slug = main_py.parent.parent.name
            mod = load(slug)
            for bad in (
                'https://[5f00::1]/',
                'https://[5f00:abcd::42]/api',
                'https://[3fff::1]/',
                'https://[3fff:fff::1]/api',
                'https://rbndr.us/',
                'https://rbndr.us./',
                'https://7f000001.c0a80001.rbndr.us/secret',
                'https://sub.rbndr.us./secret',
            ):
                with self.subTest(actor=slug, bad=bad):
                    with self.assertRaises(mod._BlockedUrlError, msg=f'{slug} must block {bad}'):
                        mod._assert_https(bad)

    def test_all_nine_actors_reject_non_int_and_out_of_range_charged_count(self):
        actor_dirs = sorted(ACTORS.glob('*/src/main.py'))
        self.assertEqual(len(actor_dirs), 9)
        rows = [{'id': '1', 'source': 'TEST', 'reference': 'ref-1'}, {'id': '2', 'source': 'TEST', 'reference': 'ref-2'}]
        for main_py in actor_dirs:
            slug = main_py.parent.parent.name
            mod = load(slug)
            for bad_count in (True, False, None, 1.0, '2', -1, 3):
                with self.subTest(actor=slug, charged_count=bad_count):
                    sdk = Mock()
                    sdk.get_charging_manager.return_value.calculate_max_event_charge_count_within_limit.return_value = 2
                    sdk.push_data = AsyncMock(return_value=SimpleNamespace(
                        charged_count=bad_count,
                        event_charge_limit_reached=True,
                    ))
                    with self.assertRaises(RuntimeError):
                        asyncio.run(mod._publish(sdk, rows))

    def test_global_recalls_round_robin_interleaving_and_cpsc_null_date_guard(self):
        actor = load('eu-ctis-global-recalls-radar')
        now = datetime.now(timezone.utc)
        recent_iso = (now - timedelta(days=5)).strftime('%Y-%m-%dT00:00:00')
        fr_payload = {
            'total_count': 20,
            'results': [
                {'numero_fiche': f'FR-{i:02d}', 'libelle': f'French Recall {i}', 'date_publication': recent_iso}
                for i in range(20)
            ],
        }
        # Include a None RecallDate, a whitespace RecallDate, and a malformed RecallDate alongside 10 valid CPSC notices.
        cpsc_payload = [
            {'RecallNumber': 'CPSC-NULL', 'Title': 'Recall with null date', 'RecallDate': None},
            {'RecallNumber': 'CPSC-EMPTY', 'Title': 'Recall with empty date', 'RecallDate': '   '},
            {'RecallNumber': 'CPSC-BAD', 'Title': 'Recall with invalid date', 'RecallDate': 'not-a-date'},
        ] + [
            {'RecallNumber': f'CPSC-{i:02d}', 'Title': f'US Recall {i}', 'RecallDate': recent_iso}
            for i in range(10)
        ]
        rasff_items = ''.join(
            f'<item><title>RASFF Alert {i}</title>'
            f'<link>https://webgate.ec.europa.eu/rasff-window/screen/notification/{200000 + i}</link>'
            f'<pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate></item>'
            for i in range(10)
        )
        rasff_xml = f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>{rasff_items}</channel></rss>'

        with patch.object(actor, '_get', side_effect=[fr_payload, cpsc_payload, rasff_xml]):
            rows = actor.collect_records({'mode': 'GLOBAL_RECALLS', 'maxRecords': 20})

        self.assertEqual(len(rows), 20)
        counts = {}
        for row in rows:
            counts[row['source']] = counts.get(row['source'], 0) + 1
        # Balanced round-robin: 7 FR_RAPPELCONSO, 7 US_CPSC, 6 EU_RASFF (not 20/0/0!)
        self.assertEqual(counts, {'FR_RAPPELCONSO': 7, 'US_CPSC': 7, 'EU_RASFF': 6})
        self.assertEqual([r['source'] for r in rows[:6]], [
            'FR_RAPPELCONSO', 'US_CPSC', 'EU_RASFF', 'FR_RAPPELCONSO', 'US_CPSC', 'EU_RASFF',
        ])
        self.assertFalse(rows[0]['partial'])
        self.assertNotIn('CPSC-NULL', [r['reference'] for r in rows])

    def test_ted_explicit_null_countries_defaults_safely(self):
        actor = load('eu-ted-procurement-tenders')
        now = datetime.now(timezone.utc)
        ted_resp = {'notices': [{'publication-number': '100-2026', 'publication-date': now.date().isoformat(),
                                 'notice-title': {'eng': 'Null country default test'}}]}
        with patch.object(actor, '_fetch', return_value=ted_resp) as req:
            rows = actor.collect_records({'countries': None, 'includeUkFindATender': False, 'maxNotices': 5})
        self.assertEqual(len(rows), 1)
        sent_query = json.loads(req.call_args.args[0].data)['query']
        self.assertIn('buyer-country IN (DEU FRA)', sent_query)

        # Positive control: explicit empty list [] still omits buyer-country filter.
        with patch.object(actor, '_fetch', return_value=ted_resp) as req_all:
            rows_all = actor.collect_records({'countries': [], 'includeUkFindATender': False, 'maxNotices': 5})
        self.assertEqual(len(rows_all), 1)
        self.assertNotIn('buyer-country IN', json.loads(req_all.call_args.args[0].data)['query'])


if __name__=='__main__':
    unittest.main()
