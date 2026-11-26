import zlib
import base64
import hashlib
import os
import json
import sqlite3
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/receipt_verifier.py'
DB = pathlib.Path('/home/ubuntu/receipt-isolated-audit-20261126/s3-correction/s3/receipt-quality.closed-copy.sqlite3')

class VerifierCLI(unittest.TestCase):
    def run_verifier(self, db, report, ledger, optimized=False):
        cmd = [sys.executable, '-B'] + (['-O'] if optimized else []) + [str(SCRIPT), '--closed-snapshot', '--db', str(db), '--output', str(report), '--ledger', str(ledger)]
        return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})

    def test_rejects_invalid_fetch_request_market(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                row = c.execute("select event_id, detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%' limit 1").fetchone()
                event = json.loads(row[1]); event['request_attempts'][0]['market_id'] = 'other'
                c.execute('update recorder_events set detail_json=? where event_id=?', (json.dumps(event), row[0]))
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0, r.stdout)
            self.assertFalse((p/'report.json').exists())

    def test_rejects_duplicate_raw_event(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                columns = [r[1] for r in c.execute('pragma table_info(recorder_events)') if r[1] != 'event_id']
                names = ','.join(columns)
                c.execute(f"insert into recorder_events ({names}) select {names} from recorder_events where detail_json like '%APPROXIMATE_RAW_RESPONSE%' limit 1")
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0, r.stdout)
            self.assertIn('duplicate raw', r.stderr.lower())

    def test_rejects_mixed_run_and_market(self):
        for column in ('run_id', 'market_id'):
            with self.subTest(column=column), tempfile.TemporaryDirectory() as d:
                p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
                with sqlite3.connect(db) as c:
                    table, key = ('recording_runs', 'run_id') if column == 'run_id' else ('markets', 'market_id')
                    record = dict(zip([x[1] for x in c.execute(f'pragma table_info({table})')], c.execute(f'select * from {table} limit 1').fetchone()))
                    record[key] = 'other'
                    if column == 'market_id':
                        record['condition_id'] = 'other-condition'
                    c.execute(f"insert into {table} ({','.join(record)}) values ({','.join('?' for _ in record)})", tuple(record.values()))
                    c.execute(f"update sample_slots set {column}='other' where slot_id=(select min(slot_id) from sample_slots)")
                    self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
                r = self.run_verifier(db, p/'report.json', p/'ledger.json')
                self.assertNotEqual(r.returncode, 0)
                self.assertIn('mixed run or market', r.stderr)
                self.assertFalse((p/'report.json').exists())
                self.assertFalse((p/'ledger.json').exists())

    def test_rejects_duplicate_fetch_event(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                columns = [r[1] for r in c.execute('pragma table_info(recorder_events)') if r[1] != 'event_id']
                names = ','.join(columns)
                c.execute(f"insert into recorder_events ({names}) select {names} from recorder_events where detail_json like '%APPROXIMATE_FETCH%' limit 1")
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('duplicate fetch', r.stderr.lower())

    def test_rejects_duplicate_attempt(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                row = c.execute("select event_id, detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%' limit 1").fetchone()
                event = json.loads(row[1]); event['request_attempts'].append(event['request_attempts'][0])
                c.execute('update recorder_events set detail_json=? where event_id=?', (json.dumps(event), row[0]))
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('duplicate final attempt', r.stderr.lower())

    def test_rejects_database_as_output(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            before = db.read_bytes()
            r = self.run_verifier(db, db, p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(before, db.read_bytes())
            self.assertFalse((p/'ledger.json').exists())

    def test_non_59_candidate_count(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                sid = c.execute("select max(slot_id) from book_observations where status='VALID'").fetchone()[0]
                removed_slots = {x[0] for x in c.execute('select slot_id from sample_slots where slot_id>=?', (sid,))}
                for event_id, detail in c.execute("select event_id,detail_json from recorder_events").fetchall():
                    event = json.loads(detail)
                    if event.get('type') == 'APPROXIMATE_FETCH' and event['slot_id'] in removed_slots:
                        ids = event['observation_ids']
                        for oid in ids:
                            for raw_id, raw_detail in c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_RAW_RESPONSE%'").fetchall():
                                if json.loads(raw_detail)['observation_id'] == oid:
                                    c.execute('delete from recorder_events where event_id=?', (raw_id,))
                            c.execute('delete from approximate_observations where observation_id=?', (oid,))
                        c.execute('delete from recorder_events where event_id=?', (event_id,))
                c.execute('delete from book_observations where slot_id>=?', (sid,))
                c.execute('delete from request_attempts where slot_id>=?', (sid,))
                c.execute('delete from reference_associations where slot_id>=?', (sid,))
                c.execute('delete from sample_slots where slot_id>=?', (sid,))
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads((p/'report.json').read_text())['summary']['candidate_rows'], 58)

    def test_missing_whole_book_pair_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                c.execute("delete from book_observations where slot_id=(select max(slot_id) from book_observations where status='VALID')")
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('book request/observation mismatch', r.stderr)
            self.assertFalse((p/'report.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_request_wall_sampling_delay_is_diagnostic_only(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            baseline=self.run_verifier(db,p/'baseline.json',p/'baseline-ledger.json')
            self.assertEqual(baseline.returncode,0,baseline.stderr)
            with sqlite3.connect(db) as c:
                c.execute("update request_attempts set ended_wall_us=ended_wall_us+2000 where request_id=(select min(request_id) from request_attempts)")
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertEqual(r.returncode,0,r.stderr)
            before=json.loads((p/'baseline.json').read_text()); after=json.loads((p/'report.json').read_text())
            self.assertGreaterEqual(after['request_wall_minus_mono_duration_us_range'][1],2000)
            for key in ('database_sha256_before','database_sha256_after','request_wall_minus_mono_duration_us_range'):
                before.pop(key); after.pop(key)
            self.assertEqual(before,after)
            self.assertEqual((p/'baseline-ledger.json').read_text(),(p/'ledger.json').read_text())

    def test_request_wall_reversal_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                c.execute("update request_attempts set ended_wall_us=started_wall_us-1 where request_id=(select min(request_id) from request_attempts)")
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('request wall monotonic contradiction',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_receipt_sampling_delay_is_diagnostic_only(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            baseline = self.run_verifier(db, p/'baseline.json', p/'baseline-ledger.json')
            self.assertEqual(baseline.returncode, 0, baseline.stderr)
            with sqlite3.connect(db) as c:
                oid = c.execute("select observation_id from approximate_observations where provider='coinbase' and result='success' order by receipt_mono_ns limit 1 offset 1").fetchone()[0]
                c.execute('update approximate_observations set receipt_wall_us=receipt_wall_us-2000 where observation_id=?', (oid,))
                for event_id, detail in c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%'").fetchall():
                    event = json.loads(detail)
                    if oid in event['observation_ids']:
                        attempt = max((a for a in event['request_attempts'] if a['provider'] == 'coinbase'), key=lambda a: a['attempt'])
                        self.assertGreater(attempt['ended_mono_ns'] - attempt['started_mono_ns'], 2_000_000)
                        attempt['ended_mono_ns'] -= 2_000_000
                        c.execute('update recorder_events set detail_json=? where event_id=?', (json.dumps(event), event_id))
                for event_id, detail in c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_RAW_RESPONSE%'").fetchall():
                    event = json.loads(detail)
                    if event['observation_id'] == oid:
                        event['receipt_wall_us'] -= 2000
                        c.execute('update recorder_events set detail_json=? where event_id=?', (json.dumps(event), event_id))
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertEqual(r.returncode, 0, r.stderr)
            before = json.loads((p/'baseline.json').read_text()); after = json.loads((p/'report.json').read_text())
            before_range = before['summary'].pop('successive_coinbase_wall_minus_mono_delta_us_range')
            after_range = after['summary'].pop('successive_coinbase_wall_minus_mono_delta_us_range')
            self.assertLess(max(map(abs, before_range)), 1000)
            self.assertGreaterEqual(max(map(abs, after_range)), 2000)
            for key in ('database_sha256_before', 'database_sha256_after'):
                before.pop(key); after.pop(key)
            self.assertEqual(before, after)
            self.assertEqual(json.loads((p/'baseline-ledger.json').read_text()), json.loads((p/'ledger.json').read_text()))

    def test_overlapping_final_attempt_wall_reversal_fails(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                previous,later=c.execute("select observation_id,receipt_wall_us,receipt_mono_ns from approximate_observations where provider='coinbase' and result='success' order by receipt_mono_ns limit 2").fetchall()
                for event_id,detail in c.execute("select event_id,detail_json from recorder_events").fetchall():
                    event=json.loads(detail)
                    if event.get('type')=='APPROXIMATE_FETCH' and later[0] in event['observation_ids']:
                        a=max((x for x in event['request_attempts'] if x['provider']=='coinbase'),key=lambda x:x['attempt'])
                        self.assertLess(previous[2],a['ended_mono_ns'])
                        a['started_mono_ns']=previous[2]-1
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                    if event.get('type')=='APPROXIMATE_RAW_RESPONSE' and event['observation_id']==later[0]:
                        event['receipt_wall_us']=previous[1]-1
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                c.execute('update approximate_observations set receipt_wall_us=? where observation_id=?',(previous[1]-1,later[0]))
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0); self.assertIn('receipt wall monotonic contradiction',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_provider_to_book_wall_reversal_fails(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                wall,mono=c.execute('select receipt_wall_us,receipt_mono_ns from approximate_observations where observation_id=35').fetchone()
                start_wall,start_mono,end_mono=c.execute('select started_wall_us,start_mono_ns,end_mono_ns from request_attempts where request_id=21').fetchone()
                self.assertLess(start_mono,mono)
                self.assertLess(mono,end_mono)
                self.assertLessEqual(start_wall,wall-1)
                c.execute('update request_attempts set ended_wall_us=? where request_id=21',(wall-1,))
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('receipt wall monotonic contradiction',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_cross_provider_wall_reversal_fails(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                observations=c.execute("select observation_id,provider,receipt_wall_us,receipt_mono_ns from approximate_observations where provider in ('coinbase','kraken') and result='success' order by receipt_mono_ns").fetchall()
                prior,later=next((a,b) for a,b in zip(observations,observations[1:]) if a[1]=='coinbase' and b[1]=='kraken')
                for event_id,detail in c.execute('select event_id,detail_json from recorder_events').fetchall():
                    event=json.loads(detail)
                    if event.get('type')=='APPROXIMATE_FETCH' and later[0] in event['observation_ids']:
                        attempt=max((a for a in event['request_attempts'] if a['provider']=='kraken'),key=lambda x:x['attempt'])
                        self.assertLess(prior[3],attempt['ended_mono_ns'])
                    if event.get('type')=='APPROXIMATE_RAW_RESPONSE' and event['observation_id']==later[0]:
                        event['receipt_wall_us']=prior[2]-1
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                c.execute('update approximate_observations set receipt_wall_us=? where observation_id=?',(prior[2]-1,later[0]))
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0); self.assertIn('receipt wall monotonic contradiction',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_invalid_retry_chronology_fails(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                event_id,detail=c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%' limit 1").fetchone()
                event=json.loads(detail); final=next(a for a in event['request_attempts'] if a['provider']=='coinbase')
                final['attempt']=2
                previous=dict(final,attempt=1,started_mono_ns=final['started_mono_ns'],ended_mono_ns=final['started_mono_ns']+1)
                event['request_attempts'].append(previous)
                c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0); self.assertIn('attempt chronology invalid',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_successful_attempt_cannot_be_retried_to_rescue_stale_data(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                for event_id,detail in c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%'"):
                    event=json.loads(detail)
                    if 31 not in event['observation_ids']: continue
                    attempts=[a for a in event['request_attempts'] if a['provider']=='coinbase']
                    self.assertEqual(len(attempts),1)
                    first=attempts[0]
                    self.assertEqual((first['attempt'],first['http_status'],first['error_code']),(1,200,None))
                    second=dict(first,attempt=2)
                    first.update(started_mono_ns=second['started_mono_ns']-6_000_000_000,
                                 ended_mono_ns=second['started_mono_ns']-1)
                    c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                    break
                else: self.fail('missing fixture attempt')
            r=self.run_verifier(db,p/'stale.json',p/'stale-ledger.json')
            self.assertEqual(r.returncode,0,r.stderr)
            stale=json.loads((p/'stale.json').read_text())
            self.assertEqual(stale['summary']['both_qualified'],23)
            self.assertTrue(any(x.get('observation_id')==31 and 'STALE_RESPONSE' in x['reasons'] for x in stale['timing_checks']))
            with sqlite3.connect(db) as c:
                event['request_attempts'].append(second)
                c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('invalid retry trigger',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_caught_timeout_receipt_wall_reversal_fails(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                later=c.execute('select observation_id,receipt_mono_ns,error_code from approximate_observations where observation_id=120').fetchone()
                self.assertEqual(later[2], 'TRANSPORT_TIMEOUT')
                prior=c.execute('select observation_id,receipt_wall_us,receipt_mono_ns from approximate_observations where observation_id=119').fetchone()
                for event_id,detail in c.execute('select event_id,detail_json from recorder_events').fetchall():
                    event=json.loads(detail)
                    if event.get('type')=='APPROXIMATE_FETCH' and later[0] in event['observation_ids']:
                        a=max((a for a in event['request_attempts'] if a['provider']=='kraken'),key=lambda a:a['attempt'])
                        self.assertEqual(a['error_code'],'TRANSPORT_TIMEOUT')
                        self.assertLess(prior[2],a['ended_mono_ns'])
                    if event.get('type')=='APPROXIMATE_RAW_RESPONSE' and event['observation_id']==later[0]:
                        self.assertIs(event['raw_complete'],False)
                        event['receipt_wall_us']=prior[1]-1
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                c.execute('update approximate_observations set receipt_wall_us=? where observation_id=?',(prior[1]-1,later[0]))
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0); self.assertIn('receipt wall monotonic contradiction',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_coinbase_failed_bodies_are_excluded_and_reported(self):
        for mode in ('no_body','partial','non_json','nested_json','nested_object'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
                data={'no_body':b'', 'partial':b'{"price":', 'non_json':b'service unavailable',
                      'nested_json':b'['*1500+b'0'+b']'*1500,
                      'nested_object':b'{"message":{"details":"unavailable"}}'}[mode]
                status={'no_body':None, 'partial':200}.get(mode,503)
                error='HTTP_ERROR' if status==503 else 'TRANSPORT_TIMEOUT'
                digest=hashlib.sha256(data).hexdigest()
                with sqlite3.connect(db) as c:
                    oid=c.execute("select observation_id from approximate_observations where provider='coinbase' and result='success' order by receipt_mono_ns limit 1 offset 20").fetchone()[0]
                    c.execute("update approximate_observations set result='error',error_code=?,price_text=null,bid_price_text=null,ask_price_text=null,source_timestamp_us=null,http_status=?,raw_payload_hash=?,raw_payload_size=? where observation_id=?",(error,status,digest,len(data),oid))
                    for event_id,detail in c.execute('select event_id,detail_json from recorder_events').fetchall():
                        event=json.loads(detail); changed=False
                        if event.get('type')=='APPROXIMATE_FETCH':
                            if oid in event['observation_ids']:
                                final=max((a for a in event['request_attempts'] if a['provider']=='coinbase'),key=lambda a:a['attempt'])
                                final.update(error_code=error,http_status=status); changed=True
                            for outcome in event['evidence']['request_outcomes']:
                                if outcome[2]==oid: outcome[4]='error'; changed=True
                        if event.get('type')=='APPROXIMATE_RAW_RESPONSE' and event['observation_id']==oid:
                            event.update(source_timestamp_us=None,http_status=status,raw_payload_hash=digest,raw_payload_size=len(data),raw_complete=status==503,codec_version=None if mode=='no_body' else 1,raw_z_base64=None if mode=='no_body' else base64.b64encode(zlib.compress(data)).decode()); changed=True
                        if changed: c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                r=self.run_verifier(db,p/'report.json',p/'ledger.json')
                self.assertEqual(r.returncode,0,r.stderr)
                report=json.loads((p/'report.json').read_text())
                failures=[e for e in report['summary']['coinbase_errors'] if e['observation_id']==oid]
                self.assertEqual([(e['error'],e['payload'],e['raw_sha256']) for e in failures],[(error,None,digest)])
                self.assertEqual([e['error_code'] for e in report.get('excluded_provider_errors',[]) if e['observation_id']==oid],[error])
                self.assertNotIn(oid,[x.get('observation_id') for x in report['timing_checks']])

    def test_kraken_partial_body_is_checked_and_reported(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            data=b'partial'; digest=hashlib.sha256(data).hexdigest()
            with sqlite3.connect(db) as c:
                c.execute('update approximate_observations set http_status=200,raw_payload_hash=?,raw_payload_size=? where observation_id=120',(digest,len(data)))
                for event_id,detail in c.execute('select event_id,detail_json from recorder_events').fetchall():
                    event=json.loads(detail)
                    if event.get('type')=='APPROXIMATE_FETCH' and 120 in event['observation_ids']:
                        max((a for a in event['request_attempts'] if a['provider']=='kraken'),key=lambda a:a['attempt'])['http_status']=200
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                    if event.get('type')=='APPROXIMATE_RAW_RESPONSE' and event['observation_id']==120:
                        event.update(http_status=200,raw_payload_hash=digest,raw_payload_size=len(data),codec_version=1,raw_z_base64=base64.b64encode(zlib.compress(data)).decode())
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertEqual(r.returncode,0,r.stderr)
            excluded=json.loads((p/'report.json').read_text())['excluded_provider_errors']
            self.assertEqual([(e['provider'],e['raw_complete'],e['raw_size']) for e in excluded if e['observation_id']==120],[('kraken',False,7)])

    def test_rejected_latest_coinbase_has_no_older_rescue(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            baseline=self.run_verifier(db,p/'baseline.json',p/'baseline-ledger.json')
            self.assertEqual(baseline.returncode,0,baseline.stderr)
            report=json.loads((p/'baseline.json').read_text())
            candidate=next(x for x in report['timing_checks'] if 'observation_id' in x and x['eligible'])
            oid=candidate['observation_id']
            with sqlite3.connect(db) as c:
                for event_id,detail in c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%'").fetchall():
                    event=json.loads(detail)
                    if oid in event['observation_ids']:
                        attempts=[a for a in event['request_attempts'] if a['provider']=='coinbase']
                        self.assertEqual(len(attempts),1)
                        attempts[0]['started_mono_ns']-=6_000_000_000
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id)); break
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertEqual(r.returncode,0,r.stderr)
            after=json.loads((p/'report.json').read_text())
            checks=[x for x in after['timing_checks'] if x.get('observation_id')==oid]
            self.assertTrue(checks)
            self.assertTrue(all(not x['eligible'] and 'STALE_RESPONSE' in x['reasons'] for x in checks))
            selected=0
            for before_row,after_row in zip(report['rows'],after['rows']):
                for key in ('current_coinbase','past_coinbase'):
                    if before_row[key] and before_row[key]['observation_id']==oid:
                        selected+=1
                        self.assertEqual(after_row[key]['observation_id'],oid)
                        self.assertFalse(after_row['feature_qualified'])
            self.assertGreater(selected,0)

    def test_success_coinbase_with_failed_final_attempt_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                oid=c.execute("select observation_id from approximate_observations where provider='coinbase' and result='success' limit 1").fetchone()[0]
                for event_id,detail in c.execute('select event_id,detail_json from recorder_events').fetchall():
                    event=json.loads(detail)
                    if event.get('type')=='APPROXIMATE_FETCH' and oid in event['observation_ids']:
                        final=max((a for a in event['request_attempts'] if a['provider']=='coinbase'),key=lambda a:a['attempt'])
                        final['http_status']=503; final['error_code']='HTTP_ERROR'
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id)); break
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('successful coinbase attempt mismatch',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def provider_failure_fixture(self, db, mode, reverse_wall=False):
        import httpx
        from polymarket_bot.recorder.free_reference import KrakenRestProvider, AcquisitionContext, ClockAnchor
        now=[{'clock':119_950_000_000, 'stream_clock':119_900_000_000}.get(mode,10_000_000_000)]
        deadline={'clock':120.05,'stream_clock':120.01}.get(mode,10.2)
        context=AcquisitionContext(2,'test',ClockAnchor(1,0,0,0,0,0,1000000,1000000,'VALID'),1,0,None)
        class Stream(httpx.SyncByteStream):
            def __iter__(self):
                yield b'partial'
                now[0]=int(deadline*1_000_000_000)+10_000_000
                yield b'later'
        def send(request):
            if mode.startswith('stream'): return httpx.Response(200,stream=Stream())
            if mode.startswith('oversize'):
                return httpx.Response(429 if mode=='oversize_429' else 200,content=b'a'*1_048_577)
            if mode=='clock': now[0]=120_010_000_000
            raise httpx.ReadTimeout('synthetic')
        with httpx.Client(transport=httpx.MockTransport(send)) as client:
            provider=KrakenRestProvider(client,monotonic_ns=lambda:now[0],wall_us=lambda:123,
                sleep=lambda _:now.__setitem__(0,10_210_000_000))
            observation=provider.fetch_ticker(context=context,deadline=deadline)
        attempt=provider.request_attempts[-1]
        expected={'clock':('TRANSPORT_TIMEOUT','CLOCK_CONTEXT_UNAVAILABLE'),
                  'deadline':('TRANSPORT_TIMEOUT','DEADLINE_EXPIRED'),
                  'stream':('DEADLINE_EXPIRED','DEADLINE_EXPIRED'),
                  'stream_clock':('DEADLINE_EXPIRED','CLOCK_CONTEXT_UNAVAILABLE'),
                  'oversize':('PAYLOAD_TOO_LARGE','PAYLOAD_TOO_LARGE'),
                  'oversize_429':('PAYLOAD_TOO_LARGE','DEADLINE_EXPIRED')}[mode]
        self.assertEqual((attempt['error_code'],observation.error_code),expected)
        if mode.startswith('stream'): self.assertEqual(observation.raw_response,b'partial')
        if mode.startswith('oversize'): self.assertEqual(len(observation.raw_response),1_048_576)
        with sqlite3.connect(db) as c:
            receipt,wall=c.execute('select receipt_mono_ns,receipt_wall_us from approximate_observations where observation_id=120').fetchone()
            prior_wall,prior_mono=c.execute('select receipt_wall_us,receipt_mono_ns from approximate_observations where observation_id=118').fetchone()
            wall=prior_wall-1 if reverse_wall else wall
            if reverse_wall: self.assertLess(prior_mono,receipt-(observation.receipt_mono_ns-attempt['ended_mono_ns']))
            raw=observation.raw_response
            c.execute('update approximate_observations set error_code=?,http_status=?,receipt_wall_us=?,raw_payload_hash=?,raw_payload_size=? where observation_id=120',
                      (observation.error_code,observation.http_status,wall,observation.raw_payload_hash,observation.raw_payload_size))
            for event_id,detail in c.execute('select event_id,detail_json from recorder_events').fetchall():
                event=json.loads(detail)
                if event.get('type')=='APPROXIMATE_FETCH' and 120 in event['observation_ids']:
                    final=max((a for a in event['request_attempts'] if a['provider']=='kraken'),key=lambda a:a['attempt'])
                    final.update(error_code=attempt['error_code'],http_status=attempt['http_status'],
                                 started_mono_ns=receipt-(observation.receipt_mono_ns-attempt['started_mono_ns']),
                                 ended_mono_ns=receipt-(observation.receipt_mono_ns-attempt['ended_mono_ns']))
                    c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                if event.get('type')=='APPROXIMATE_RAW_RESPONSE' and event['observation_id']==120:
                    event.update(http_status=observation.http_status,receipt_wall_us=wall,raw_payload_hash=observation.raw_payload_hash,
                                 raw_payload_size=observation.raw_payload_size,raw_complete=observation.raw_complete,
                                 codec_version=None if raw is None else 1,raw_z_base64=None if raw is None else base64.b64encode(zlib.compress(raw)).decode())
                    c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))

    def test_provider_timeout_overrides_excluded_without_aborting(self):
        for mode in ('clock','deadline'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
                baseline=self.run_verifier(db,p/'baseline.json',p/'baseline-ledger.json')
                self.assertEqual(baseline.returncode,0,baseline.stderr)
                self.provider_failure_fixture(db,mode)
                r=self.run_verifier(db,p/'report.json',p/'ledger.json')
                self.assertEqual(r.returncode,0,r.stderr)
                report=json.loads((p/'report.json').read_text()); reference=json.loads((p/'baseline.json').read_text())
                for key in ('summary','anchors','rows','timing_checks','example'):
                    self.assertEqual(report[key],reference[key],key)
                self.assertEqual((p/'ledger.json').read_text(),(p/'baseline-ledger.json').read_text())
                self.assertEqual([x['error_code'] for x in report['excluded_provider_errors'] if x['observation_id']==120],
                                 [{'clock':'CLOCK_CONTEXT_UNAVAILABLE','deadline':'DEADLINE_EXPIRED'}[mode]])
                self.assertEqual(report['summary']['both_qualified'],25)

    def test_provider_timeout_override_wall_reversal_rejected(self):
        for mode in ('clock','deadline'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
                self.provider_failure_fixture(db,mode,reverse_wall=True)
                r=self.run_verifier(db,p/'report.json',p/'ledger.json')
                self.assertNotEqual(r.returncode,0)
                self.assertIn('receipt wall monotonic contradiction',r.stderr)
                self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_provider_deadline_partial_without_reversal_is_excluded(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            self.provider_failure_fixture(db,'stream')
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertEqual(r.returncode,0,r.stderr)
            report=json.loads((p/'report.json').read_text())
            self.assertEqual([x['error_code'] for x in report['excluded_provider_errors'] if x['observation_id']==120],['DEADLINE_EXPIRED'])

    def test_provider_partial_wall_reversal_rejected(self):
        for mode in ('stream','stream_clock','oversize','oversize_429'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
                self.provider_failure_fixture(db,mode,reverse_wall=True)
                r=self.run_verifier(db,p/'report.json',p/'ledger.json')
                self.assertNotEqual(r.returncode,0)
                self.assertIn('receipt wall monotonic contradiction',r.stderr)
                self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_complete_transport_attempt_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                c.execute("update approximate_observations set error_code='TRANSPORT_ERROR',http_status=200 where observation_id=120")
                for event_id,detail in c.execute('select event_id,detail_json from recorder_events').fetchall():
                    event=json.loads(detail)
                    if event.get('type')=='APPROXIMATE_FETCH' and 120 in event['observation_ids']:
                        max((a for a in event['request_attempts'] if a['provider']=='kraken'),key=lambda a:a['attempt'])['http_status']=200
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                    if event.get('type')=='APPROXIMATE_RAW_RESPONSE' and event['observation_id']==120:
                        event.update(http_status=200,raw_complete=True,codec_version=1,raw_z_base64=base64.b64encode(zlib.compress(b'')).decode())
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('unproven timeout clock path',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_timeout_attempt_mismatched_observation_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                c.execute("update approximate_observations set error_code='TRANSPORT_ERROR' where observation_id=120")
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('unproven timeout clock path',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_caught_transport_error_wall_reversal_fails(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                prior=c.execute('select receipt_wall_us,receipt_mono_ns from approximate_observations where observation_id=119').fetchone()
                c.execute("update approximate_observations set error_code='TRANSPORT_ERROR',receipt_wall_us=? where observation_id=120",(prior[0]-1,))
                for event_id,detail in c.execute('select event_id,detail_json from recorder_events').fetchall():
                    event=json.loads(detail)
                    if event.get('type')=='APPROXIMATE_FETCH' and 120 in event['observation_ids']:
                        final=max((a for a in event['request_attempts'] if a['provider']=='kraken'),key=lambda a:a['attempt'])
                        self.assertLess(prior[1],final['ended_mono_ns']); final['error_code']='TRANSPORT_ERROR'
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
                    if event.get('type')=='APPROXIMATE_RAW_RESPONSE' and event['observation_id']==120:
                        event['receipt_wall_us']=prior[0]-1
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id))
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('receipt wall monotonic contradiction',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_unproven_timeout_path_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d); db=p/'input.sqlite3'; shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                for event_id,detail in c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%'").fetchall():
                    event=json.loads(detail)
                    if 120 in event['observation_ids']:
                        next(a for a in event['request_attempts'] if a['provider']=='kraken')['error_code']='TRANSPORT_ERROR'
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id)); break
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0); self.assertIn('unproven timeout clock path',r.stderr)
            self.assertFalse((p/'report.json').exists()); self.assertFalse((p/'ledger.json').exists())

    def test_receipt_wall_monotonic_contradiction_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                previous, later = c.execute("select observation_id, receipt_wall_us, receipt_mono_ns from approximate_observations where provider='coinbase' and result='success' order by receipt_mono_ns limit 2").fetchall()
                oid = later[0]
                fetch = next(json.loads(detail) for (detail,) in c.execute("select detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%'") if oid in json.loads(detail)['observation_ids'])
                attempt = max((a for a in fetch['request_attempts'] if a['provider'] == 'coinbase'), key=lambda a: a['attempt'])
                self.assertLess(previous[2], attempt['started_mono_ns'])
                self.assertLess(later[1]-60000000, previous[1])
                c.execute('update approximate_observations set receipt_wall_us=receipt_wall_us-60000000 where observation_id=?', (oid,))
                for event_id, detail in c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_RAW_RESPONSE%'").fetchall():
                    event=json.loads(detail)
                    if event['observation_id']==oid:
                        event['receipt_wall_us']-=60000000
                        c.execute('update recorder_events set detail_json=? where event_id=?', (json.dumps(event),event_id))
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('receipt wall monotonic contradiction',r.stderr)
            self.assertFalse((p/'report.json').exists());self.assertFalse((p/'ledger.json').exists())

    def test_partial_books_captured_missing_pair_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d);db=p/'input.sqlite3';shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                rid=c.execute('select request_id from book_observations where slot_id=215 limit 1').fetchone()[0]
                c.execute('delete from book_observations where slot_id=215')
                c.execute('delete from request_attempts where request_id=?',(rid,))
                c.execute("update sample_slots set status='PARTIAL',reason='BOOKS_CAPTURED' where slot_id=215")
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(),[])
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('recorded book slot missing book request',r.stderr)
            self.assertFalse((p/'report.json').exists());self.assertFalse((p/'ledger.json').exists())

    def test_coordinated_historical_outcome_omission_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d);db=p/'input.sqlite3';shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                row=c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%' order by event_id limit 1 offset 1").fetchone()
                event=json.loads(row[1]); evidence=event['evidence']; removed=evidence['request_outcomes'][0]
                evidence['request_outcomes'].remove(removed)
                evidence['observation_ids'].remove(removed[2])
                evidence['expected_requests'].remove(removed[:2])
                c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),row[0]))
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(),[])
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('fetch evidence outcome inventory mismatch',r.stderr)
            self.assertFalse((p/'report.json').exists());self.assertFalse((p/'ledger.json').exists())

    def test_extra_request_outcome_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d);db=p/'input.sqlite3';shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                row=c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%' order by event_id limit 1").fetchone()
                event=json.loads(row[1]); event['evidence']['request_outcomes'].append([event['opportunity_id'],'ghost',999999,123,'success'])
                c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),row[0]))
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(),[])
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('fetch evidence outcome inventory mismatch',r.stderr)
            self.assertFalse((p/'report.json').exists());self.assertFalse((p/'ledger.json').exists())

    def test_non_coinbase_raw_corruption_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d);db=p/'input.sqlite3';shutil.copyfile(DB,db)
            with sqlite3.connect(db) as c:
                for event_id,detail in c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_RAW_RESPONSE%'").fetchall():
                    event=json.loads(detail)
                    if event['provider']=='kraken':
                        event['raw_z_base64']='AAAA'
                        c.execute('update recorder_events set detail_json=? where event_id=?',(json.dumps(event),event_id));break
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(),[])
            r=self.run_verifier(db,p/'report.json',p/'ledger.json')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('raw inventory invalid',r.stderr)
            self.assertFalse((p/'report.json').exists());self.assertFalse((p/'ledger.json').exists())

    def test_failed_slot_missing_request_and_pair_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                rid = c.execute("select request_id from book_observations where slot_id=215 limit 1").fetchone()[0]
                c.execute('delete from book_observations where request_id=?', (rid,))
                c.execute('delete from request_attempts where request_id=?', (rid,))
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('recorded book slot missing book request', r.stderr)
            self.assertFalse((p/'report.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_completed_slot_missing_request_and_pair_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                rid = c.execute("select request_id from book_observations where status='VALID' limit 1").fetchone()[0]
                c.execute('delete from book_observations where request_id=?', (rid,))
                c.execute('delete from request_attempts where request_id=?', (rid,))
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('completed slot missing book request', r.stderr)
            self.assertFalse((p/'report.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_requires_closed_snapshot_attestation(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d)
            r = subprocess.run([sys.executable, '-B', str(SCRIPT), '--db', str(DB), '--output', str(p/'report.json'), '--ledger', str(p/'ledger.json')], capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('closed-snapshot', r.stderr)
            self.assertFalse((p/'report.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_plain_python_does_not_create_bytecode(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); project = p/'project'; (project/'scripts').mkdir(parents=True)
            shutil.copyfile(SCRIPT, project/'scripts/receipt_verifier.py')
            shutil.copytree(ROOT/'src', project/'src', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            (project/'.git').write_text((ROOT/'.git').read_text())
            (project/'docs/research').mkdir(parents=True)
            shutil.copyfile(ROOT/'docs/research/receipt-time-spot-protocol-v1.md', project/'docs/research/receipt-time-spot-protocol-v1.md')
            env = dict(os.environ); env.pop('PYTHONDONTWRITEBYTECODE', None); env.pop('PYTHONPYCACHEPREFIX', None)
            cmd = [sys.executable, str(project/'scripts/receipt_verifier.py'), '--closed-snapshot', '--db', str(DB), '--output', str(p/'report.json'), '--ledger', str(p/'ledger.json')]
            r = subprocess.run(cmd, cwd=project, capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(list(project.rglob('*.pyc')), [])
            self.assertEqual(list(project.rglob('__pycache__')), [])

    def test_missing_raw_or_fetch_link_fails_closed(self):
        for event_type in ('APPROXIMATE_RAW_RESPONSE', 'APPROXIMATE_FETCH'):
            with self.subTest(event_type=event_type), tempfile.TemporaryDirectory() as d:
                p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
                with sqlite3.connect(db) as c:
                    c.execute('delete from recorder_events where event_id=(select event_id from recorder_events where detail_json like ? limit 1)', ('%'+event_type+'%',))
                    self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
                r = self.run_verifier(db, p/'report.json', p/'ledger.json')
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse((p/'report.json').exists())
                self.assertFalse((p/'ledger.json').exists())

    def test_rejects_orphan_raw_or_fetch_link(self):
        for kind in ('APPROXIMATE_RAW_RESPONSE', 'APPROXIMATE_FETCH'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as d:
                p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
                with sqlite3.connect(db) as c:
                    row = c.execute('select event_id, detail_json from recorder_events where detail_json like ? limit 1', ('%'+kind+'%',)).fetchone()
                    event = json.loads(row[1])
                    if kind == 'APPROXIMATE_RAW_RESPONSE':
                        event['observation_id'] = 999999999
                    else:
                        event['observation_ids'].append(999999999)
                    c.execute('update recorder_events set detail_json=? where event_id=?', (json.dumps(event), row[0]))
                    self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
                r = self.run_verifier(db, p/'report.json', p/'ledger.json')
                self.assertNotEqual(r.returncode, 0)
                self.assertIn('observation linkage mismatch', r.stderr)
                self.assertFalse((p/'report.json').exists())
                self.assertFalse((p/'ledger.json').exists())

    def test_refuses_existing_report(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); (p/'report.json').write_text('preserve')
            r = self.run_verifier(DB, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual((p/'report.json').read_text(), 'preserve')
            self.assertFalse((p/'ledger.json').exists())

    def test_scientific_reference_parity(self):
        base = pathlib.Path('/home/ubuntu/receipt-isolated-audit-20261126')
        cases = [('prior', base/'prior/receipt-quality.closed-copy.sqlite3', base/'prior-reference.json'),
                 ('s2', base/'s2/receipt-quality.closed-copy.sqlite3', base/'s2/audit/independent_receipt_reconstruction.json'),
                 ('s3', DB, base/'s3-correction/s3/audit/independent_receipt_reconstruction.json')]
        for name, db, reference in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as d:
                p = pathlib.Path(d)
                r = self.run_verifier(db, p/'report.json', p/'ledger.json')
                self.assertEqual(r.returncode, 0, r.stderr)
                actual = json.loads((p/'report.json').read_text())
                expected = json.loads(reference.read_text())
                for key in ('summary', 'anchors', 'rows', 'timing_checks', 'example'):
                    self.assertEqual(actual[key], expected[key], key)
                expected_ledger = base/'s3-correction/s3/audit/rejected_book_slots.json'
                self.assertEqual(json.loads((p/'ledger.json').read_text()), json.loads(expected_ledger.read_text()) if name == 's3' else [])

    def test_mutated_fixture_scientific_parity(self):
        base = pathlib.Path('/home/ubuntu/receipt-isolated-audit-20261126/s3-correction')
        for name in ('failed', 'no-rescue', 'boundary-29999999999', 'boundary-30000000000', 'boundary-32000000000', 'boundary-32000000001'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as d:
                p = pathlib.Path(d); fixture = base/('test-'+name)
                r = self.run_verifier(fixture/'receipt-quality.closed-copy.sqlite3', p/'report.json', p/'ledger.json')
                self.assertEqual(r.returncode, 0, r.stderr)
                actual = json.loads((p/'report.json').read_text())
                expected = json.loads((fixture/'audit/independent_receipt_reconstruction.json').read_text())
                for key in ('summary', 'anchors', 'rows', 'timing_checks', 'example'):
                    self.assertEqual(actual[key], expected[key], key)
                self.assertEqual(json.loads((p/'ledger.json').read_text()), json.loads((fixture/'audit/rejected_book_slots.json').read_text()))

    def test_valid_incomplete_pair_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                c.execute("update book_observations set status='VALID' where slot_id=215")
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse((p/'report.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_observation_without_provider_attempt_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                c.execute("update approximate_observations set provider='unknown' where observation_id=(select observation_id from approximate_observations where provider='kraken' limit 1)")
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('fetch provider mismatch', r.stderr)
            self.assertFalse((p/'report.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_other_provider_attempt_outcome_linkage_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                row = c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%' limit 1").fetchone()
                event = json.loads(row[1])
                next(x for x in event['evidence']['request_outcomes'] if x[1]=='kraken')[2] = 999999
                c.execute('update recorder_events set detail_json=? where event_id=?', (json.dumps(event),row[0]))
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('attempt outcome mismatch', r.stderr)
            self.assertFalse((p/'report.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_reused_final_attempt_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                records = c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%' order by event_id limit 2").fetchall()
                first, second = (json.loads(x[1]) for x in records)
                second['opportunity_id'] = first['opportunity_id']
                for attempt in second['request_attempts']:
                    attempt['opportunity_id'] = second['opportunity_id']
                c.execute('update recorder_events set detail_json=? where event_id=?', (json.dumps(second), records[1][0]))
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('final attempt reused', r.stderr)
            self.assertFalse((p/'report.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_slot_revision_run_identity_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
            with sqlite3.connect(db) as c:
                columns = [r[1] for r in c.execute('pragma table_info(recording_runs)')]
                record = dict(zip(columns, c.execute('select * from recording_runs limit 1').fetchone()))
                record['run_id'] = 'other'
                c.execute(f"insert into recording_runs ({','.join(record)}) values ({','.join('?' for _ in record)})", tuple(record.values()))
                c.execute('update market_revisions set run_id=? where revision_id=(select metadata_revision_id from sample_slots where status=\'COMPLETE\' limit 1)', ('other',))
                self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('slot revision identity mismatch', r.stderr)
            self.assertFalse((p/'report.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_attempt_slot_metadata_rejected(self):
        for key in ('slot_index','scheduled_us'):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as d:
                p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
                with sqlite3.connect(db) as c:
                    row = c.execute("select event_id,detail_json from recorder_events where detail_json like '%APPROXIMATE_FETCH%' limit 1").fetchone()
                    event = json.loads(row[1]); event['request_attempts'][0][key] += 1
                    c.execute('update recorder_events set detail_json=? where event_id=?', (json.dumps(event),row[0]))
                    self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
                r = self.run_verifier(db, p/'report.json', p/'ledger.json')
                self.assertNotEqual(r.returncode, 0)
                self.assertIn('attempt slot metadata mismatch', r.stderr)
                self.assertFalse((p/'report.json').exists())
                self.assertFalse((p/'ledger.json').exists())

    def test_book_payload_and_request_guards(self):
        for mode in ('failed_request', 'duplicate_token', 'bad_other_size'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
                with sqlite3.connect(db) as c:
                    rid, blob = c.execute("select request_id,response_raw_z from request_attempts where operation='BOOK_BATCH' and result='success' limit 1").fetchone()
                    if mode == 'failed_request':
                        c.execute("update request_attempts set result='failure' where request_id=?", (rid,))
                    else:
                        payload = json.loads(zlib.decompress(blob))
                        if mode == 'duplicate_token': payload.append(payload[0])
                        else: payload[0]['bids'].append({'price':'0.00001','size':'-1'})
                        raw = json.dumps(payload).encode()
                        c.execute('update request_attempts set response_raw_z=?,raw_size_bytes=? where request_id=?', (zlib.compress(raw),len(raw),rid))
                    self.assertEqual(c.execute('pragma foreign_key_check').fetchall(), [])
                r = self.run_verifier(db, p/'report.json', p/'ledger.json')
                self.assertNotEqual(r.returncode, 0)
                self.assertIn({'failed_request':'valid book request failed', 'duplicate_token':'book raw token mismatch', 'bad_other_size':'invalid book level'}[mode], r.stderr)
                self.assertFalse((p/'report.json').exists())
                self.assertFalse((p/'ledger.json').exists())

    def test_refuses_evidence_aliases(self):
        for mode in ('hardlink','symlink'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as d:
                p = pathlib.Path(d); db = p/'input.sqlite3'; shutil.copyfile(DB, db)
                before = db.read_bytes()
                if mode == 'hardlink': os.link(db, p/'report.json')
                else: (p/'report.json').symlink_to(db)
                r = self.run_verifier(db, p/'report.json', p/'ledger.json')
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(db.read_bytes(), before)
                self.assertFalse((p/'ledger.json').exists())

    def test_refuses_dangling_output_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d); (p/'report.json').symlink_to(p/'unexpected.json')
            r = self.run_verifier(DB, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('symlink', r.stderr)
            self.assertFalse((p/'unexpected.json').exists())
            self.assertFalse((p/'ledger.json').exists())

    def test_refuses_optimized_python(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d)
            r = self.run_verifier(DB, p/'report.json', p/'ledger.json', True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('optimized', r.stderr.lower())
            self.assertFalse((p/'report.json').exists())

    def test_refuses_existing_ledger_before_report_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d)
            (p/'ledger.json').write_text('preserve')
            r = self.run_verifier(DB, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual((p/'ledger.json').read_text(), 'preserve')
            self.assertFalse((p/'report.json').exists())

    def test_refuses_sidecar(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d)
            db = p/'input.sqlite3'
            shutil.copyfile(DB, db)
            (p/'input.sqlite3-wal').touch()
            r = self.run_verifier(db, p/'report.json', p/'ledger.json')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('sidecar', r.stderr.lower())
            self.assertFalse((p/'report.json').exists())

if __name__ == '__main__':
    unittest.main()
