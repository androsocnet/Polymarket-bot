import zlib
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
